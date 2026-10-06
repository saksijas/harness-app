"""M5 Task 6: `switchboard backup --config <dir> --out <dir>` (spec §9.1).

Failure modes, written before the code:

1. A backup of Core's database while another connection writes events in a
   loop is torn: it does not open, or fails `PRAGMA integrity_check`.
2. Core's database is copied before the graph saves file, so the saves can
   be newer than Core in the backup (`order` in the manifest).
3. The backup dir or a file in it is readable by others (S8: it holds Core's
   install secret and run messages): the dir must be 0700, files 0600.
4. A second backup in the same second overwrites or merges into the first.
5. (S6) Something outside the allowlist (`switchboard.db`, the graph saves
   file, `publication/`, `repos.yaml`) is copied: `gh/`, `linear/`, `git/`,
   `hooks/`, `validation/`, `repo-add.lock`; or a symlink in `publication/`
   is followed to a secret.
6. The backup writes to the live state: a live file's bytes or mtime change,
   or a missing saves file is created.
7. (S8) `--out` lands where an agent can read it: under `worktree_root`, a
   repo, an account dir, the gh or Linear dir (also through a symlink); or
   its parent is group- or world-writable. Refused with exit 2, one line,
   nothing written.
8. (S4) Run by a user who does not own the state dir (root would leave
   root-owned `-wal`/`-shm` files): exit 2 with the `sudo -u` line, no
   database opened, nothing written.
9. A missing saves file fails the backup instead of being recorded `absent`;
   a missing Core database is backed up as nothing instead of refused.
10. The manifest lies: a sha256 or size that does not match the copy, a
    schema version that is not the copy's, the wrong pins.
"""

import hashlib
import json
import os
import sqlite3
import stat
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from switchboard import backup_cli
from switchboard.cli import main
from switchboard.core import migrations
from switchboard.core.store import INSTALL_SECRET_KEY, connect
from switchboard.workflow.graph import deps
from switchboard.workflow.graph.saves import SaveStore
from tests.test_graph_saves import CFG, _graph
from tests.test_worktrees import make_repo

GH_TOKEN = "gho_SECRET_GH_TOKEN_never_in_a_backup"
LINEAR_KEY = "lin_api_SECRET_LINEAR_KEY_never_in_a_backup"
FIXED = datetime(2026, 10, 6, 12, 0, 0, tzinfo=UTC)
STAMP = "switchboard-backup-20261006T120000Z"


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path
        self.state = tmp_path / "state"
        self.state.mkdir(mode=0o700)
        self.state.chmod(0o700)
        self.db = self.state / "switchboard.db"
        self.saves = self.state / "graph-saves.sqlite"
        self.cfg = tmp_path / "cfg"
        self.cfg.mkdir()
        self.wt = tmp_path / "wt"
        self.repo = tmp_path / "repo"
        self.account = tmp_path / "ca"
        self.gh = self.state / "gh"
        self.linear = self.state / "linear"
        make_repo(self.repo)
        self.wt.mkdir()
        self.account.mkdir()
        (self.cfg / "switchboard.yaml").write_text(
            yaml.safe_dump(
                {
                    "db_path": str(self.db),
                    "worktree_root": str(self.wt),
                    "tailscale_login": "me@example.com",
                    "repos_file": str(self.state / "repos.yaml"),
                    "gh_config_dir": str(self.gh),
                    "linear_config_dir": str(self.linear),
                }
            )
        )
        (self.cfg / "accounts.yaml").write_text(
            yaml.safe_dump(
                {
                    "accounts": [
                        {
                            "alias": "claude-a",
                            "provider": "claude",
                            "config_dir": str(self.account),
                        }
                    ]
                }
            )
        )
        (self.state / "repos.yaml").write_text(
            yaml.safe_dump({"repos": [{"alias": "app", "path": str(self.repo)}]})
        )
        conn = connect(self.db)
        conn.execute(
            "INSERT INTO events (at, subject_type, subject_id, kind, data_json)"
            " VALUES ('2026-10-06T12:00:00+00:00', 'task', 't1', 'created', '{}')"
        )
        conn.close()
        pub = self.state / "publication"
        pub.mkdir(mode=0o700)
        (pub / "op_1.md").write_text("PR body for op_1\n")
        # S6: none of these may reach a backup.
        self.planted = {
            "gh/hosts.yml": f"github.com:\n  oauth_token: {GH_TOKEN}\n",
            "linear/key": LINEAR_KEY + "\n",
            "git/remote.gitconfig": "[credential]\n  helper = store\n",
            "hooks/x.log": "hook output\n",
            "validation/x.log": "validation output\n",
            "repo-add.lock": "",
        }
        for name, text in self.planted.items():
            path = self.state / name
            path.parent.mkdir(mode=0o700, exist_ok=True)
            path.write_text(text)
        # A symlink in publication/ to the gh token is never followed.
        (pub / "leak.md").symlink_to(self.gh / "hosts.yml")
        self.out = tmp_path / "backups"

    async def add_saves(self) -> SaveStore:
        store = await SaveStore.open(self.saves)
        await _graph(store.saver).ainvoke({"n": 0}, CFG, durability="sync")
        return store

    def backup(self, out: Path | None = None) -> int:
        target = self.out if out is None else out
        return main(["backup", "--config", str(self.cfg), "--out", str(target)])


def _snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    """Every regular file under root: its bytes and mtime."""
    found = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        found[str(path.relative_to(root))] = (
            path.read_bytes(),
            path.stat().st_mtime_ns,
        )
    return found


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def _only_backup(world: World) -> Path:
    (backup,) = list(world.out.iterdir())
    return backup


def _manifest(backup: Path) -> dict:
    return json.loads((backup / "manifest.json").read_text())


@pytest.fixture
def fixed_clock(monkeypatch):
    monkeypatch.setattr(backup_cli, "_now", lambda: FIXED)


# M5 final fix A
RESTORE_LINE = "to restore: see switchboard backup --help"


@pytest.fixture(autouse=True)
def laptop_home(tmp_path, monkeypatch) -> Path:
    """Laptop mode (no worker_user) refuses an --out outside $HOME, which
    sandboxed agents can read: $HOME is the test's tmp dir, so every World
    path is under it and `<tmp>/backups` is outside every sandbox allow."""
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


# end M5 final fix A


# --- 1, 2, 10: a consistent online copy, saves first, an honest manifest ----


async def test_backup_while_core_is_written_opens_and_passes_integrity_check(
    tmp_path, capsys, fixed_clock
):
    world = World(tmp_path)
    store = await world.add_saves()  # the daemon's saver stays open
    stop = threading.Event()
    written = []

    def writer() -> None:
        conn = sqlite3.connect(world.db, isolation_level=None, timeout=5)
        i = 0
        while not stop.is_set():
            conn.execute(
                "INSERT INTO events (at, subject_type, subject_id, kind, data_json)"
                " VALUES ('2026-10-06T12:00:00+00:00', 'task', ?, 'tick', '{}')",
                (f"t{i}",),
            )
            i += 1
            written.append(i)
        conn.close()

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        while len(written) < 200:  # the writer is really running
            threading.Event().wait(0.01)
        committed = len(written)  # before the backup; much of it still in the WAL
        assert world.backup() == 0
    finally:
        stop.set()
        thread.join()
        await store.close()
    backup = _only_backup(world)
    assert backup.name == STAMP
    copy = sqlite3.connect(backup / "switchboard.db")
    assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    # never `cp`: the rows still in the WAL are in the copy
    assert copy.execute("SELECT count(*) FROM events").fetchone()[0] > committed
    secret = copy.execute(
        "SELECT value FROM kv WHERE key = ?", (INSTALL_SECRET_KEY,)
    ).fetchone()
    assert secret is not None  # why a backup is a secret (S8)
    copy.close()
    saves = sqlite3.connect(backup / "graph-saves.sqlite")
    assert saves.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert saves.execute("SELECT count(*) FROM checkpoints").fetchone()[0] > 0
    saves.close()

    manifest = _manifest(backup)
    files = {f["name"]: f for f in manifest["files"]}
    assert files["graph-saves.sqlite"]["order"] == 1
    assert files["switchboard.db"]["order"] == 2
    assert [f["order"] for f in manifest["files"]] == list(
        range(1, len(manifest["files"]) + 1)
    )
    out = capsys.readouterr().out.splitlines()
    assert out[0] == str(backup)
    # M5 final fix A: one more line at the end, the restore pointer (was
    # `1 + len(...)`).
    assert len(out) == 2 + len(manifest["files"])
    assert out[-1] == RESTORE_LINE
    # end M5 final fix A


async def test_manifest_records_versions_pins_sizes_and_hashes(
    tmp_path, capsys, fixed_clock
):
    world = World(tmp_path)
    store = await world.add_saves()
    await store.close()
    assert world.backup() == 0
    backup = _only_backup(world)
    manifest = _manifest(backup)
    assert manifest["switchboard_version"]
    assert manifest["schema_version"] == migrations.LATEST_VERSION
    assert manifest["langgraph_pins"] == deps.PINS
    assert manifest["taken_at"] == "2026-10-06T12:00:00Z"
    assert manifest["daemon_user"]
    names = [f["name"] for f in manifest["files"]]
    assert names == [
        "graph-saves.sqlite",
        "switchboard.db",
        "publication/op_1.md",
        "repos.yaml",
    ]
    for entry in manifest["files"]:
        data = (backup / entry["name"]).read_bytes()
        assert entry["status"] == "copied"
        assert entry["bytes"] == len(data)
        assert entry["sha256"] == hashlib.sha256(data).hexdigest()
    lines = capsys.readouterr().out.splitlines()
    # M5 final fix A: the file lines end before the restore pointer (was
    # `lines[1:]`).
    for entry, line in zip(manifest["files"], lines[1:-1], strict=True):
        assert entry["name"] in line
    assert lines[-1] == RESTORE_LINE
    # end M5 final fix A


# --- 3: secrets at rest ------------------------------------------------------


async def test_backup_dir_is_0700_and_every_file_0600(tmp_path, fixed_clock):
    world = World(tmp_path)
    store = await world.add_saves()
    await store.close()
    old = os.umask(0o002)  # a loose umask does not loosen a backup
    try:
        assert world.backup() == 0
    finally:
        os.umask(old)
    backup = _only_backup(world)
    assert stat.S_IMODE(backup.stat().st_mode) == 0o700
    paths = list(backup.rglob("*"))
    assert paths
    for path in paths:
        mode = stat.S_IMODE(path.lstat().st_mode)
        assert mode == (0o700 if path.is_dir() else 0o600), path


# --- 4: never overwritten ----------------------------------------------------


async def test_second_backup_in_the_same_second_gets_a_suffix(tmp_path, fixed_clock):
    world = World(tmp_path)
    store = await world.add_saves()
    await store.close()
    assert world.backup() == 0
    first = world.out / STAMP
    before = _snapshot(first)
    (world.state / "publication" / "op_2.md").write_text("PR body for op_2\n")
    assert world.backup() == 0
    second = world.out / f"{STAMP}-2"
    assert sorted(p.name for p in world.out.iterdir()) == [STAMP, f"{STAMP}-2"]
    assert _snapshot(first) == before
    assert (second / "publication" / "op_2.md").exists()
    assert not (first / "publication" / "op_2.md").exists()
    assert world.backup() == 0
    assert (world.out / f"{STAMP}-3").is_dir()


# --- 5, 6: the allowlist and a read-only source -------------------------------


async def test_only_the_allowlist_is_copied_and_the_live_state_is_untouched(
    tmp_path, fixed_clock
):
    world = World(tmp_path)
    store = await world.add_saves()
    await store.close()
    live = _snapshot(world.state)
    assert world.backup() == 0
    backup = _only_backup(world)
    assert _tree(backup) == [
        "graph-saves.sqlite",
        "manifest.json",
        "publication",
        "publication/op_1.md",
        "repos.yaml",
        "switchboard.db",
    ]
    for path in backup.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            assert GH_TOKEN.encode() not in data and LINEAR_KEY.encode() not in data
    # 6: every live file's bytes and mtime are as before (SQLite may add its
    # own -wal/-shm side files next to a database it reads; they are the
    # owner's, S4).
    after = _snapshot(world.state)
    for name, (data, mtime) in live.items():
        assert after[name] == (data, mtime), name


async def test_a_missing_saves_file_is_recorded_absent_and_not_created(
    tmp_path, fixed_clock
):
    world = World(tmp_path)
    assert world.backup() == 0
    backup = _only_backup(world)
    files = {f["name"]: f for f in _manifest(backup)["files"]}
    assert files["graph-saves.sqlite"]["status"] == "absent"
    assert files["graph-saves.sqlite"]["order"] == 1
    assert files["switchboard.db"]["order"] == 2
    assert not (backup / "graph-saves.sqlite").exists()
    assert not world.saves.exists()


def test_a_missing_core_database_is_refused_with_nothing_written(
    tmp_path, capsys, fixed_clock
):
    world = World(tmp_path)
    world.db.rename(world.state / "moved-aside.db")
    assert world.backup() == 2
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and "switchboard.db" in err[0]
    assert not world.out.exists()


# --- 7: an --out an agent could read ----------------------------------------


@pytest.mark.parametrize(
    "where",
    ["worktree", "repo", "account", "gh", "linear", "symlink_to_worktree"],
)
def test_out_in_an_agent_reachable_place_is_refused(
    tmp_path, capsys, fixed_clock, where
):
    world = World(tmp_path)
    targets = {
        "worktree": world.wt / "wf_1" / "backups",
        "repo": world.repo / "backups",
        "account": world.account / "backups",
        "gh": world.gh / "backups",
        "linear": world.linear / "backups",
    }
    if where == "symlink_to_worktree":
        (tmp_path / "innocent").symlink_to(world.wt)
        out = tmp_path / "innocent" / "backups"
    else:
        out = targets[where]
        out.parent.mkdir(parents=True, exist_ok=True)
    before = _tree(tmp_path)
    assert world.backup(out) == 2
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and "agent" in err[0]
    assert not out.exists()
    assert _tree(tmp_path) == before


@pytest.mark.parametrize("mode", [0o777, 0o775, 0o757])
def test_out_with_a_group_or_world_writable_parent_is_refused(
    tmp_path, capsys, fixed_clock, mode
):
    world = World(tmp_path)
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(mode)
    out = shared / "backups"
    before = _tree(tmp_path)
    assert world.backup(out) == 2
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and "writable" in err[0]
    assert _tree(tmp_path) == before


def test_out_that_is_itself_group_or_world_writable_is_refused(
    tmp_path, capsys, fixed_clock
):
    world = World(tmp_path)
    world.out.mkdir()
    world.out.chmod(0o777)
    assert world.backup() == 2
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and "writable" in err[0]
    assert list(world.out.iterdir()) == []


# --- 8: only the state dir's owner ------------------------------------------


def test_a_user_who_does_not_own_the_state_dir_is_refused_before_opening_anything(
    tmp_path, capsys, monkeypatch, fixed_clock
):
    world = World(tmp_path)
    owner = world.state.stat().st_uid
    before = _tree(tmp_path)
    monkeypatch.setattr(os, "geteuid", lambda: owner + 1)

    def no_open(*args, **kwargs):
        raise AssertionError("a database was opened")

    monkeypatch.setattr(backup_cli.sqlite3, "connect", no_open)
    assert world.backup() == 2
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1
    assert "run it as the daemon user: sudo -u " in err[0]
    assert " switchboard backup " in err[0]
    assert _tree(tmp_path) == before


# M5 final fix A ---------------------------------------------------------------
# Failure modes (final security review M2-M4, product review P1-2), written
# before the code:
#
# 11. (S8, laptop) --out lands where sandboxed Bash can read it: inside the
#     sandbox's read allowlist (a `home_read_allow` entry, a default toolchain
#     dir such as ~/.cargo, worktree_root, a repo; also through a symlink or
#     a differently-cased spelling on a case-insensitive volume), in
#     `plugin_dir`, or anywhere outside $HOME (only $HOME is denied). Exit 2,
#     one line with a fix, nothing written; still refused with
#     `home_confinement: off` (the place must be private once it is on). A
#     server (worker_user: the OS user is the boundary) may still back up
#     outside $HOME; a laptop --out under $HOME outside every allow is taken.
# 12. A backup copies itself: --out inside the state dir (`publication/`
#     included, or through a symlink) puts the backup in what it walks, so
#     `publication/bk/switchboard-backup-.../switchboard.db` lands in the
#     backup. Exit 2, nothing written; and the walk never enters --out or the
#     backup's own root, even when a check is bypassed (no nested copy, no
#     older backup copied into a newer one).
# 13. (S8) --out or its parent belongs to another (non-root) user, who can
#     swap entries or read the backup: refused, exit 2. A root-owned parent
#     is fine.
# 14. (S8) --out is swapped for a symlink between the check and the mkdir
#     (missing at the check, or moved aside after it): the backup follows it
#     into an agent-readable place. Exit 2, nothing written through the link.
# 15. (P1-2) `switchboard backup --help` does not say how to restore (stop
#     the daemon; move aside, never delete, both databases with their
#     -wal/-shm; copy both back 0600 owned by the daemon user; start; run
#     doctor), does not name the deploy README section "Restoring from a
#     backup (M5)", or does not explain the manifest's `order`; a successful
#     backup does not end with the restore pointer line.


def _set(world: World, **extra) -> None:
    path = world.cfg / "switchboard.yaml"
    data = yaml.safe_load(path.read_text())
    data.update(extra)
    path.write_text(yaml.safe_dump(data))


def _one_line(text: str) -> str:
    lines = text.strip().splitlines()
    assert len(lines) == 1, text
    return lines[0]


def _fake_owner(monkeypatch, path: Path, uid: int) -> None:
    """os.stat reports `uid` as the owner of `path` (that path only): a
    directory another user owns, which a test cannot chown."""
    real_stat = os.stat
    target = os.path.realpath(path)

    def fake(p, *args, **kwargs):
        st = real_stat(p, *args, **kwargs)
        if isinstance(p, str | os.PathLike) and os.path.realpath(p) == target:
            fields = list(st)
            fields[4] = uid
            return os.stat_result(fields)
        return st

    monkeypatch.setattr(os, "stat", fake)


# --- 11: on a laptop, never where sandboxed Bash reads ------------------------


LAPTOP_CASES = [
    "home_read_allow",
    "home_read_allow_via_symlink",
    "default_toolchain",
    "plugin_dir",
    "outside_home",
    "outside_home_confinement_off",
    "worktree_other_case",
]


@pytest.mark.parametrize("where", LAPTOP_CASES)
def test_laptop_out_the_sandbox_can_read_is_refused(
    tmp_path, capsys, monkeypatch, fixed_clock, where
):
    world = World(tmp_path)
    allowed = tmp_path / "toolchain"
    allowed.mkdir(mode=0o755)
    plugins = tmp_path / "plugins"
    plugins.mkdir(mode=0o700)
    (tmp_path / ".cargo").mkdir(mode=0o755)
    _set(world, home_read_allow=[str(allowed)], plugin_dir=str(plugins))
    if where == "home_read_allow":
        out = allowed / "backups"
    elif where == "home_read_allow_via_symlink":
        (tmp_path / "innocent").symlink_to(allowed)
        out = tmp_path / "innocent" / "backups"
    elif where == "default_toolchain":
        out = tmp_path / ".cargo" / "backups"
    elif where == "plugin_dir":
        out = plugins / "backups"
    elif where == "worktree_other_case":
        from switchboard.runtimes.home_confine import case_insensitive

        if not case_insensitive(tmp_path):
            pytest.skip("a case-sensitive volume: WT is not wt")
        out = tmp_path / "WT" / "backups"
    else:
        home = tmp_path / "home"
        home.mkdir(mode=0o700)
        monkeypatch.setenv("HOME", str(home))
        if where == "outside_home_confinement_off":
            _set(world, home_confinement="off")
        out = world.out  # <tmp>/backups: outside <tmp>/home
    before = _tree(tmp_path)
    assert world.backup(out) == 2
    printed = capsys.readouterr()
    assert printed.out == ""
    err = _one_line(printed.err)
    assert "agent" in err and "fix:" in err, err
    assert _tree(tmp_path) == before


def test_laptop_out_under_home_outside_every_allow_is_taken(tmp_path, fixed_clock):
    world = World(tmp_path)
    allowed = tmp_path / "toolchain"
    allowed.mkdir(mode=0o755)
    plugins = tmp_path / "plugins"
    plugins.mkdir(mode=0o700)
    (tmp_path / ".cargo").mkdir(mode=0o755)
    _set(world, home_read_allow=[str(allowed)], plugin_dir=str(plugins))
    assert world.backup() == 0
    assert _only_backup(world).name == STAMP


def test_server_mode_may_back_up_outside_home(tmp_path, monkeypatch, fixed_clock):
    world = World(tmp_path)
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    _set(world, worker_user="sbworker", worker_cli="/usr/bin/true")
    assert world.backup() == 0  # the worker OS user is the read boundary
    assert _only_backup(world).name == STAMP


# --- 12: a backup never copies itself -----------------------------------------


@pytest.mark.parametrize(
    "where", ["state", "state_subdir", "publication", "symlink_to_state"]
)
def test_out_inside_the_state_dir_is_refused(tmp_path, capsys, fixed_clock, where):
    world = World(tmp_path)
    targets = {
        "state": world.state,
        "state_subdir": world.state / "backups",
        "publication": world.state / "publication" / "bk",
    }
    if where == "symlink_to_state":
        (tmp_path / "innocent").symlink_to(world.state)
        out = tmp_path / "innocent" / "bk"
    else:
        out = targets[where]
    before = _tree(tmp_path)
    assert world.backup(out) == 2
    err = _one_line(capsys.readouterr().err)
    assert "state dir" in err and "fix:" in err, err
    assert _tree(tmp_path) == before


async def test_the_walk_never_enters_out_or_the_backup_itself(
    tmp_path, monkeypatch, fixed_clock
):
    world = World(tmp_path)
    out = world.state / "publication" / "bk"
    # Defence in depth: the state-dir refusal bypassed (as if the check lost
    # a race), the walk still skips --out and the backup's own root.
    monkeypatch.setattr(
        backup_cli, "_check_out", lambda config, out: Path(os.path.realpath(out))
    )
    assert world.backup(out) == 0
    assert world.backup(out) == 0  # the second must not copy the first
    for backup in out.iterdir():
        rels = [p.relative_to(backup) for p in backup.rglob("*")]
        assert not [r for r in rels if "bk" in r.parts], rels
        names = [f["name"] for f in _manifest(backup)["files"]]
        assert "publication/op_1.md" in names
        assert not [n for n in names if n.startswith("publication/bk")], names


# --- 13: owners ----------------------------------------------------------------


@pytest.mark.parametrize("which", ["parent", "out"])
def test_out_or_its_parent_owned_by_another_user_is_refused(
    tmp_path, capsys, monkeypatch, fixed_clock, which
):
    world = World(tmp_path)
    world.out.mkdir(mode=0o700)
    other = os.geteuid() + 1
    _fake_owner(monkeypatch, tmp_path if which == "parent" else world.out, other)
    before = _tree(tmp_path)
    assert world.backup() == 2
    err = _one_line(capsys.readouterr().err)
    assert "belongs to" in err and "fix:" in err, err
    assert _tree(tmp_path) == before


def test_a_root_owned_parent_is_accepted(tmp_path, monkeypatch, fixed_clock):
    world = World(tmp_path)
    _fake_owner(monkeypatch, tmp_path, 0)
    assert world.backup() == 0
    assert _only_backup(world).name == STAMP


# --- 14: the symlink race ------------------------------------------------------


@pytest.mark.parametrize("case", ["missing", "existing"])
def test_out_swapped_for_a_symlink_after_the_check_is_refused(
    tmp_path, capsys, monkeypatch, fixed_clock, case
):
    world = World(tmp_path)
    bait = world.wt  # where every agent reads
    if case == "existing":
        world.out.mkdir(mode=0o700)
    real_check = backup_cli._check_out

    def racing_check(*args, **kwargs):
        target = real_check(*args, **kwargs)
        if case == "existing":
            target.rename(tmp_path / "out-moved-aside")  # never deleted
        target.symlink_to(bait)
        return target

    monkeypatch.setattr(backup_cli, "_check_out", racing_check)
    before = _tree(bait)
    assert world.backup() == 2
    err = _one_line(capsys.readouterr().err)
    assert "not a real directory" in err, err
    assert _tree(bait) == before
    if case == "existing":
        assert list((tmp_path / "out-moved-aside").iterdir()) == []


# --- 15: how to restore ----------------------------------------------------------


def test_backup_help_says_how_to_restore(capsys):
    with pytest.raises(SystemExit) as exited:
        main(["backup", "--help"])
    assert exited.value.code == 0
    flat = " ".join(capsys.readouterr().out.split())
    steps = [
        "stop the daemon",
        "move aside",
        "never delete",
        "copy both databases back",
        "0600",
        "owned by the daemon user",
        "start the daemon",
        "switchboard doctor",
    ]
    # in this order, each after the one before (from the restore heading on)
    pos = flat.find("to restore")
    assert pos != -1, flat
    for step in steps:
        pos = flat.find(step, pos)
        assert pos != -1, (step, flat)
    for name in (
        "switchboard.db",
        "switchboard.db-wal",
        "switchboard.db-shm",
        "graph-saves.sqlite",
        "graph-saves.sqlite-wal",
        "graph-saves.sqlite-shm",
    ):
        assert name in flat, name
    assert 'deploy/README.md, "Restoring from a backup (M5)"' in flat
    assert "order 1 is the graph saves file, 2 is Core's database" in flat


# end M5 final fix A
