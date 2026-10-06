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
    assert len(out) == 1 + len(manifest["files"])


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
    for entry, line in zip(manifest["files"], lines[1:], strict=True):
        assert entry["name"] in line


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
