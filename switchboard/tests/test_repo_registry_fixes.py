"""M3c Task 9 review fixes: repo registration under a live daemon.

Ways it can fail, written down before the code:

1. An operator renames or removes an alias in repos.yaml while tasks use it:
   the tick's reload drops it, then `pump_queue` (KeyError in `_start`),
   `_spec` and `close_task` raise for every later tick: the whole queue
   stalls. Expected: the reload is additive (an alias an open task uses is
   kept, unchanged, logged once); a queued task whose repo is unknown anyway
   (a restart) is parked, the rest of the queue goes on; `close_task` closes
   a task whose repo vanished.
2. A hand edit adds a repo at $HOME (laptop mode): the reload accepts it, and
   every later run fails `home_confinement` (or the confinement is undone).
   Expected: the candidate list is checked first; on failure the old list
   stays, logged like invalid YAML.
3. Server layout: /etc/switchboard is root-owned 0640, so `repo add` cannot
   write <config_dir>/repos.yaml. Expected: `repos_file` (absolute) moves the
   list to a daemon-owned file; startup, reload, add, list and doctor use
   it; unset, nothing changes.
4. Server mode on Linux: a new repo goes live before root ran `chattr +i` on
   .git/config and .git/hooks. Expected: no task starts on it (parked with
   the two commands); `lsattr` runs in a thread, cached per repo for a short
   TTL; `repo add` says so; doctor fails `repo permissions`; macOS and laptop
   mode unchanged (no lsattr at all).
5. CRLF repos.yaml is rewritten with LF; the backup is a text rewrite.
   Expected: the bytes before the new entry are kept, the new lines use the
   file's line ending, the backup is a byte copy under a fresh name.
6. A UTF-8 BOM or `repos: ~` gets "must be the last top-level key".
   Expected: BOM kept and ignored for matching; `repos: ~` is like `repos: []`.
7. A crash while hardening leaves a half-hardened clone at the alias path.
   Expected: harden runs on the staging dir, then rename, then append.
8. Ctrl-C in `repo add` prints a traceback. Expected: "interrupted; clone
   kept at ...", exit 130.
9. A valid repo name too long for an alias, or starting with `_`, gets the
   generic alias refusal. Expected: a refusal that suggests --alias.
10. Codex accounts exist: the new repo is untrusted by Codex and nobody says
    so. Expected: `repo add` prints the `switchboard codex-trust` hint.
    M4S Task 19: untrusted is the design; the hint says no entry is needed.
"""

import asyncio
import logging
import os
import signal
import threading
from pathlib import Path

import pytest
import yaml

from switchboard import doctor, repo_cli
from switchboard.cli import main
from switchboard.config import RepoConfig, load_config
from switchboard.core import capacity, repo_guard, repo_registry
from switchboard.core.github import CmdResult
from switchboard.core.repo_registry import RepoError, add_repo, append_repo_yaml
from switchboard.core.runs import RunManager, RuntimeUnavailable
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from switchboard.runtimes.home_confine import home_confinement
from tests.test_repo_registry import auth_for, no_process, server, world
from tests.test_worktrees import make_repo

NEW = RepoConfig(alias="b", path=Path("/srv/b"), default_branch="main")


def _accounts(tmp_path, n=3):
    return {
        "accounts": [
            {
                "alias": f"claude-{c}",
                "provider": "claude",
                "config_dir": str(tmp_path / f"c{c}"),
            }
            for c in "abc"[:n]
        ]
    }


def _two_repos(tmp_path, monkeypatch, **settings):
    make_repo(tmp_path / "r1")
    make_repo(tmp_path / "r2")
    text = yaml.safe_dump(
        {
            "repos": [
                {"alias": "one", "path": str(tmp_path / "r1")},
                {"alias": "two", "path": str(tmp_path / "r2")},
            ]
        }
    )
    return world(
        tmp_path,
        monkeypatch,
        text,
        _accounts=_accounts(tmp_path),
        max_concurrent_runs=5,
        **settings,
    )


def _manager(tmp_path, config):
    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})
    fake.callbacks = manager
    return core, manager


# 1. rename under a live queue ---------------------------------------------------


async def test_renaming_an_alias_under_a_live_queue_keeps_it_working(
    tmp_path, monkeypatch, caplog
):
    """The reviewer's probe: alias `one` renamed to `uno` by hand while a task
    runs on it and another waits for it."""
    config, cfg = _two_repos(tmp_path, monkeypatch)
    core, manager = _manager(tmp_path, config)
    active = core.create_task("Active", "one")
    await manager.start_task(active.id)
    q1 = core.create_task("Q1", "one", queued=True)
    q2 = core.create_task("Q2", "two", queued=True)
    (cfg / "repos.yaml").write_text(
        yaml.safe_dump(
            {
                "repos": [
                    {"alias": "uno", "path": str(tmp_path / "r1")},
                    {"alias": "two", "path": str(tmp_path / "r2")},
                ]
            }
        )
    )
    caplog.set_level(logging.WARNING)
    assert config.reload_repos(in_use=repo_registry.aliases_in_use(core)) is True
    # Added, and the one in use kept, unchanged.
    assert sorted(r.alias for r in config.repos) == ["one", "two", "uno"]
    assert config.repo("one").path == tmp_path / "r1"
    assert sum("one" in r.message and "restart" in r.message for r in caplog.records)
    caplog.clear()
    # Logged once, not on every tick.
    config.reload_repos(force=True, in_use=repo_registry.aliases_in_use(core))
    assert not [r for r in caplog.records if "restart" in r.message]

    started = await manager.pump_queue()
    assert {r.task_id for r in started} == {q1.id, q2.id}
    closed = await manager.close_task(active.id, "done")
    assert closed.status == "done"
    # A new task can use the new alias.
    q3 = core.create_task("Q3", "uno", queued=True)
    assert [r.task_id for r in await manager.pump_queue()] == [q3.id]


async def test_a_changed_entry_in_use_is_kept_and_a_free_one_updated(
    tmp_path, monkeypatch
):
    config, cfg = _two_repos(tmp_path, monkeypatch)
    core, _ = _manager(tmp_path, config)
    core.create_task("Busy", "one", queued=True)
    (cfg / "repos.yaml").write_text(
        yaml.safe_dump(
            {
                "repos": [
                    {"alias": "one", "path": str(tmp_path / "r2"), "allow_mcp": True},
                    {"alias": "two", "path": str(tmp_path / "r2"), "allow_mcp": True},
                ]
            }
        )
    )
    config.reload_repos(in_use=repo_registry.aliases_in_use(core))
    assert config.repo("one").path == tmp_path / "r1"
    assert config.repo("one").allow_mcp is False
    assert config.repo("two").allow_mcp is True
    # Removing a free alias works.
    (cfg / "repos.yaml").write_text(
        yaml.safe_dump({"repos": [{"alias": "one", "path": str(tmp_path / "r1")}]})
    )
    config.reload_repos(in_use=repo_registry.aliases_in_use(core))
    assert [r.alias for r in config.repos] == ["one"]


def test_the_daemon_tick_keeps_an_alias_a_task_uses(tmp_path, monkeypatch):
    import time

    from fastapi.testclient import TestClient

    from switchboard import app as app_module

    config, cfg = _two_repos(tmp_path, monkeypatch)
    monkeypatch.setattr(app_module, "TICK_SECONDS", 0.05)
    fake = FakeRuntime()
    app, manager = app_module.build(config, runtimes={"claude": fake})
    fake.callbacks = manager
    with TestClient(app, headers={"Tailscale-User-Login": "me@example.com"}) as client:
        manager.core.create_task("Draft on one", "one")
        (cfg / "repos.yaml").write_text(
            yaml.safe_dump({"repos": [{"alias": "uno", "path": str(tmp_path / "r1")}]})
        )
        for _ in range(100):
            if "uno" in [r["alias"] for r in client.get("/api/repos").json()]:
                break
            time.sleep(0.05)
        aliases = sorted(r["alias"] for r in client.get("/api/repos").json())
    assert aliases == ["one", "uno"]  # `two` was free: dropped


async def test_after_a_restart_an_unknown_repo_parks_and_close_still_works(
    tmp_path, monkeypatch
):
    config, cfg = _two_repos(tmp_path, monkeypatch)
    core, manager = _manager(tmp_path, config)
    active = core.create_task("Active", "one")
    await manager.start_task(active.id)
    q1 = core.create_task("Q1", "one", queued=True)
    q2 = core.create_task("Q2", "two", queued=True)
    # The daemon restarts with `one` gone from repos.yaml.
    (cfg / "repos.yaml").write_text(
        yaml.safe_dump({"repos": [{"alias": "two", "path": str(tmp_path / "r2")}]})
    )
    manager.config = config = load_config(cfg)
    started = await manager.pump_queue()
    assert [r.task_id for r in started] == [q2.id]
    parked = core.get_task(q1.id)
    assert parked.status == "draft"
    events = [
        e
        for e in core.conn.execute(
            "SELECT kind, data_json FROM events WHERE subject_id = ?", (q1.id,)
        )
    ]
    assert any(
        k == "task.start_failed" and "one" in d and "repos" in d for k, d in events
    )
    assert (await manager.close_task(active.id, "done")).status == "done"


# 2. hand edits go through the confinement check --------------------------------


async def test_a_hand_added_repo_at_home_is_not_loaded_in_laptop_mode(
    tmp_path, monkeypatch, caplog
):
    config, cfg = _two_repos(tmp_path, monkeypatch)
    home = Path(os.environ["HOME"])
    before = list(config.repos)
    text = (cfg / "repos.yaml").read_text()
    (cfg / "repos.yaml").write_text(text + f"- alias: home\n  path: {home}\n")
    caplog.set_level(logging.WARNING)
    assert config.reload_repos() is False
    assert config.repos == before
    assert any("$HOME" in r.message for r in caplog.records)
    home_confinement(config)  # runs keep working: no ValueError per run
    core, manager = _manager(tmp_path, config)
    task = core.create_task("Still runs", "one")
    assert (await manager.start_task(task.id)) is not None


def test_the_read_allow_hook_sees_new_and_changed_repos_only(tmp_path, monkeypatch):
    from switchboard import config as config_module

    config, cfg = _two_repos(tmp_path, monkeypatch)
    seen = []
    monkeypatch.setattr(
        config_module,
        "check_new_repo_paths",
        lambda candidate, repos: seen.append([r.alias for r in repos]),
    )
    (cfg / "repos.yaml").write_text(
        yaml.safe_dump(
            {
                "repos": [
                    {"alias": "one", "path": str(tmp_path / "r1")},
                    {"alias": "two", "path": str(tmp_path / "r1")},
                    {"alias": "three", "path": str(tmp_path / "r2")},
                ]
            }
        )
    )
    assert config.reload_repos() is True
    assert seen == [["two", "three"]]


def test_a_refusing_read_allow_hook_keeps_the_old_list(tmp_path, monkeypatch):
    from switchboard import config as config_module

    config, cfg = _two_repos(tmp_path, monkeypatch)

    def refuse(candidate, repos):
        raise ValueError("not allowed")

    monkeypatch.setattr(config_module, "check_new_repo_paths", refuse)
    (cfg / "repos.yaml").write_text(
        yaml.safe_dump({"repos": [{"alias": "x", "path": str(tmp_path / "r1")}]})
    )
    assert config.reload_repos() is False
    assert [r.alias for r in config.repos] == ["one", "two"]


# 3. repos_file ---------------------------------------------------------------------


def test_repos_file_is_used_by_startup_reload_add_list_and_doctor(
    tmp_path, monkeypatch, capsys
):
    state = tmp_path / "var"
    state.mkdir()
    repos_file = state / "repos.yaml"
    config, cfg = world(tmp_path, monkeypatch, repos_file=str(repos_file))
    # The documented server layout: /etc/switchboard read-only to the daemon.
    etc_text = (cfg / "repos.yaml").read_bytes()
    cfg.chmod(0o555)
    try:
        assert config.repos == [] and config.repos_path == repos_file
        assert main(["repo", "add", "octo/app", "--config", str(cfg)]) == 0
        assert (cfg / "repos.yaml").read_bytes() == etc_text
        on_disk = yaml.safe_load(repos_file.read_text())["repos"]
        assert [r["alias"] for r in on_disk] == ["app"]
        # Startup reads it.
        fresh = load_config(cfg)
        assert [r.alias for r in fresh.repos] == ["app"]
        # A running daemon's reload follows it.
        assert config.reload_repos() is True
        assert [r.alias for r in config.repos] == ["app"]
        capsys.readouterr()
        assert main(["repo", "list", "--config", str(cfg)]) == 0
        assert "app" in capsys.readouterr().out
        check = doctor.repos_file_check(fresh)
        assert check.ok and str(repos_file) in check.detail, check.detail
    finally:
        cfg.chmod(0o755)


def test_repos_file_must_be_absolute(tmp_path, monkeypatch):
    with pytest.raises(Exception, match="repos_file"):
        world(tmp_path, monkeypatch, repos_file="relative/repos.yaml")


def test_doctor_flags_entries_left_in_the_config_dir(tmp_path, monkeypatch):
    repos_file = tmp_path / "var-repos.yaml"
    repos_file.write_text("repos: []\n")
    config, _cfg = world(
        tmp_path,
        monkeypatch,
        "repos:\n  - alias: old\n    path: /srv/old\n",
        repos_file=str(repos_file),
    )
    assert config.repos == []
    check = doctor.repos_file_check(config)
    assert not check.ok and "old" in check.detail and str(repos_file) in check.detail


def test_without_repos_file_nothing_changes(tmp_path, monkeypatch, capsys):
    config, cfg = world(tmp_path, monkeypatch)
    assert config.repos_path == cfg / "repos.yaml"
    assert main(["repo", "add", "octo/app", "--config", str(cfg)]) == 0
    assert [
        r["alias"] for r in yaml.safe_load((cfg / "repos.yaml").read_text())["repos"]
    ] == ["app"]
    capsys.readouterr()
    assert main(["repo", "list", "--config", str(cfg)]) == 0
    assert "app" in capsys.readouterr().out
    check = doctor.repos_file_check(load_config(cfg))
    assert check.ok and str(cfg / "repos.yaml") in check.detail


# 4. server mode on Linux: no start before chattr +i --------------------------------


class FakeLsattr:
    """lsattr at the boundary: immutable once root 'ran' the printed steps."""

    def __init__(self) -> None:
        self.immutable: set[str] = set()
        self.calls: list[list[str]] = []
        self.threads: set[bool] = set()

    def __call__(self, argv):
        self.calls.append(argv)
        self.threads.add(threading.current_thread() is threading.main_thread())
        flags = "----i---------e----" if argv[-1] in self.immutable else "-" * 19
        return doctor.CommandResult(0, f"{flags} {argv[-1]}\n", "")


async def test_server_mode_on_linux_starts_nothing_before_chattr(
    tmp_path, monkeypatch, capsys
):
    config, cfg = world(
        tmp_path, monkeypatch, _accounts=_accounts(tmp_path), **server(tmp_path)
    )
    monkeypatch.setattr(repo_guard, "PLATFORM", "linux")
    args = ["repo", "add", "octo/app", "--config", str(cfg)]
    assert await asyncio.to_thread(main, args) == 0  # the CLI runs its own loop
    out = capsys.readouterr().out
    assert "chattr +i" in out and "will not start" in out
    config.reload_repos()
    repo = config.repo("app").path
    lsattr = FakeLsattr()
    clock = [0.0]
    core, manager = _manager(tmp_path, config)
    manager.repo_guard = repo_guard.RepoGuard(
        config, runner=lsattr, platform="linux", clock=lambda: clock[0]
    )
    # Direct start: refused (the API answers 409), no worktree, no run.
    task = core.create_task("T", "app")
    with pytest.raises(RuntimeUnavailable) as info:
        await manager.start_task(task.id)
    msg = str(info.value)
    assert f"chattr +i {repo}/.git/config" in msg
    assert f"chattr +i {repo}/.git/hooks" in msg
    assert core.list_runs(task_id=task.id) == []
    assert lsattr.threads == {False}  # never on the event loop thread
    # Cached: a second refusal within the TTL runs no lsattr.
    n = len(lsattr.calls)
    queued = core.create_task("Q", "app", queued=True)
    assert await manager.pump_queue() == []
    assert len(lsattr.calls) == n
    assert core.get_task(queued.id).status == "draft"  # parked with the fix
    # Doctor agrees.
    check = doctor._repo_permissions(config, lsattr, "linux", os.getuid() + 1)
    assert not check.ok and "chattr +i" in check.detail
    # Root runs the steps; after the TTL a start works.
    lsattr.immutable = {f"{repo}/.git/config", f"{repo}/.git/hooks"}
    assert doctor._repo_permissions(config, lsattr, "linux", os.getuid() + 1).ok
    clock[0] += repo_guard.TTL + 1
    assert (await manager.start_task(task.id)) is not None


@pytest.mark.parametrize("mode", ["darwin-server", "linux-laptop"])
async def test_macos_and_laptop_mode_never_run_lsattr(tmp_path, monkeypatch, mode):
    extra = server(tmp_path) if mode == "darwin-server" else {}
    platform = "darwin" if mode == "darwin-server" else "linux"
    make_repo(tmp_path / "r1")
    config, _ = world(
        tmp_path,
        monkeypatch,
        f"repos:\n- alias: one\n  path: {tmp_path / 'r1'}\n",
        _accounts=_accounts(tmp_path),
        **extra,
    )
    core, manager = _manager(tmp_path, config)
    lsattr = FakeLsattr()
    manager.repo_guard = repo_guard.RepoGuard(config, runner=lsattr, platform=platform)
    task = core.create_task("T", "one")
    assert (await manager.start_task(task.id)) is not None
    assert lsattr.calls == []


def test_repo_add_on_macos_server_mode_keeps_its_output(tmp_path, monkeypatch, capsys):
    _config, cfg = world(tmp_path, monkeypatch, **server(tmp_path))
    monkeypatch.setattr(repo_guard, "PLATFORM", "darwin")
    assert main(["repo", "add", "octo/app", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "chattr +i" in out and "will not start" not in out


# 5. CRLF and the backup ---------------------------------------------------------


def test_crlf_file_keeps_its_bytes_and_line_ending(tmp_path):
    f = tmp_path / "repos.yaml"
    original = b"# mine\r\nrepos:\r\n  - alias: a\r\n    path: /a\r\n"
    f.write_bytes(original)
    append_repo_yaml(f, NEW)
    new = f.read_bytes()
    assert new.startswith(original)
    tail = new[len(original) :]
    assert tail.count(b"\r\n") == tail.count(b"\n") == 3
    assert [r["alias"] for r in yaml.safe_load(new)["repos"]] == ["a", "b"]
    (backup,) = tmp_path.glob("repos.yaml.bak-*")
    assert backup.read_bytes() == original


def test_crlf_empty_flow_list(tmp_path):
    f = tmp_path / "repos.yaml"
    f.write_bytes(b"# c\r\nrepos: []\r\n")
    append_repo_yaml(f, NEW)
    new = f.read_bytes()
    assert new.startswith(b"# c\r\nrepos:")
    assert b"\n" not in new.replace(b"\r\n", b"")
    assert yaml.safe_load(new)["repos"][0]["alias"] == "b"


def test_mixed_line_endings_are_refused_untouched(tmp_path):
    f = tmp_path / "repos.yaml"
    original = b"repos:\r\n  - alias: a\n    path: /a\r\n"
    f.write_bytes(original)
    with pytest.raises(RepoError, match="line endings"):
        append_repo_yaml(f, NEW)
    assert f.read_bytes() == original


def test_backup_never_overwrites_an_existing_file(tmp_path, monkeypatch):
    f = tmp_path / "repos.yaml"
    f.write_text("repos: []\n")
    monkeypatch.setattr(repo_registry, "_stamp", lambda: "STAMP")
    (tmp_path / "repos.yaml.bak-STAMP").write_text("someone else's\n")
    append_repo_yaml(f, NEW)
    assert (tmp_path / "repos.yaml.bak-STAMP").read_text() == "someone else's\n"
    assert (tmp_path / "repos.yaml.bak-STAMP.1").read_text() == "repos: []\n"


# 6. BOM and `repos: ~` -------------------------------------------------------------


def test_bom_is_kept_and_ignored(tmp_path):
    f = tmp_path / "repos.yaml"
    original = "﻿repos:\n  - alias: a\n    path: /a\n".encode()
    f.write_bytes(original)
    append_repo_yaml(f, NEW)
    new = f.read_bytes()
    assert new.startswith(original)
    assert [r["alias"] for r in yaml.safe_load(new.decode("utf-8-sig"))["repos"]] == [
        "a",
        "b",
    ]


@pytest.mark.parametrize("null", ["~", "null", "~  # none yet"])
def test_repos_null_is_like_an_empty_list(tmp_path, null):
    f = tmp_path / "repos.yaml"
    f.write_text(f"# head\nrepos: {null}\n")
    append_repo_yaml(f, NEW)
    text = f.read_text()
    assert text.startswith("# head\nrepos:")
    assert yaml.safe_load(text)["repos"] == [
        {"alias": "b", "path": "/srv/b", "default_branch": "main"}
    ]
    if "#" in null:
        assert "# none yet" in text


# 7. harden before the alias path exists ------------------------------------------


async def test_harden_runs_on_the_staging_dir_before_the_rename(tmp_path, monkeypatch):
    config, _cfg = world(tmp_path, monkeypatch, **server(tmp_path))
    target = tmp_path / "repos" / "app"
    seen = {}
    real = repo_registry.harden

    def spy(path, group):
        seen.update(path=path, alias_exists=os.path.lexists(target))
        return real(path, group)

    monkeypatch.setattr(repo_registry, "harden", spy)
    result = await add_repo(config, auth_for(tmp_path), "octo/app")
    assert seen["path"] != target and seen["path"].parent == target.parent
    assert seen["alias_exists"] is False
    assert result.root_steps == (
        f"chattr +i {target}/.git/config",
        f"chattr +i {target}/.git/hooks",
    )
    assert (target / ".git").is_dir()

    # A crash in harden never leaves anything at the alias path.
    def crash(path, group):
        raise RuntimeError("boom")

    monkeypatch.setattr(repo_registry, "harden", crash)
    with pytest.raises(RepoError):
        await add_repo(config, auth_for(tmp_path), "octo/app", alias="app2")
    assert not os.path.lexists(tmp_path / "repos" / "app2")


# 8. Ctrl-C ------------------------------------------------------------------------


def _foreground_tty() -> bool:
    """M4 final product: the process has a controlling terminal and its
    process group is that terminal's foreground group (a foreground run).
    A background or detached suite run can hang on the SIGINT this test
    sends itself, so it runs only in the foreground. /dev/tty, not fd 0:
    pytest's capture replaces stdin."""
    try:
        fd = os.open("/dev/tty", os.O_RDONLY | os.O_NOCTTY)
    except OSError:
        return False
    try:
        return os.tcgetpgrp(fd) == os.getpgrp()
    except OSError:
        return False
    finally:
        os.close(fd)


@pytest.mark.skipif(
    not _foreground_tty(),
    reason="sends itself SIGINT: runs only in a foreground terminal (stdin a "
    "TTY owned by this process group), so background suite runs cannot hang",
)
def test_ctrl_c_in_repo_add_keeps_the_clone_and_exits_130(
    tmp_path, monkeypatch, capsys
):
    _config, cfg = world(tmp_path, monkeypatch)
    before = (cfg / "repos.yaml").read_bytes()

    async def runner(argv, env, timeout):
        Path(argv[-1]).mkdir()
        os.kill(os.getpid(), signal.SIGINT)
        await asyncio.sleep(10)
        return CmdResult(0, "", "")

    real = repo_cli.add_repo
    monkeypatch.setattr(
        repo_cli, "add_repo", lambda *a, **k: real(*a, runner=runner, **k)
    )
    assert main(["repo", "add", "octo/app", "--config", str(cfg)]) == 130
    err = capsys.readouterr().err
    (kept,) = (tmp_path / "repos").iterdir()
    assert kept.name.startswith("app.failed-")
    assert f"interrupted; clone kept at {kept}" in err
    assert "Traceback" not in err
    assert (cfg / "repos.yaml").read_bytes() == before


# 9. names that need --alias ---------------------------------------------------------


@pytest.mark.parametrize("name", ["n" * 65, "_private"])
async def test_a_repo_name_unusable_as_alias_suggests_alias(
    tmp_path, monkeypatch, name
):
    config, _ = world(tmp_path, monkeypatch)
    with pytest.raises(RepoError, match="--alias"):
        await add_repo(config, auth_for(tmp_path), f"octo/{name}", runner=no_process)


# 10. Codex trust hint --------------------------------------------------------------


def test_repo_add_prints_the_codex_trust_hint(tmp_path, monkeypatch, capsys):
    accounts = {
        "accounts": [
            {"alias": "cx", "provider": "codex", "config_dir": str(tmp_path / "cx")}
        ]
    }
    _, cfg = world(tmp_path, monkeypatch, _accounts=accounts)
    assert main(["repo", "add", "octo/app", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    # M4S Task 19 (deliberate change; was: the `switchboard codex-trust`
    # hint): untrusted is the design, so the hint says no entry is needed.
    assert "no trust entry is needed" in out and "untrusted" in out
    assert str(tmp_path / "repos" / "app") in out and "codex-trust" not in out


def test_no_codex_hint_without_codex_accounts(tmp_path, monkeypatch, capsys):
    _, cfg = world(tmp_path, monkeypatch)
    assert main(["repo", "add", "octo/app", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "codex-trust" not in out and "Codex accounts" not in out
