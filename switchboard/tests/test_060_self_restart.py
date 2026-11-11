"""060 self-restart: `switchboard restart`, POST /api/admin/restart and the
self-update tick (core/self_update.py) on top of core/restart.Restarter.

Ways it could fail, written down before the code:
1. a self restart waits for running agents (it never happens on a busy
   laptop), or goes while a run is `starting` or a push is in flight;
2. a blocker that never clears holds the restart forever;
3. an invalid config is applied (the daemon would not come back), or its
   attention item repeats every tick;
4. the tick pulls a dirty tree, another branch, or a diverged checkout;
5. a dependency change restarts without `uv sync`, or after a failed one;
6. the operator's restart line does not say what changed;
7. the CLI's request or the API restart never reaches the restarter.
"""

import asyncio
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard import attention_store
from switchboard import config as config_module
from switchboard.cli import main
from switchboard.config import Settings, self_update_enabled
from switchboard.core import restart, self_update
from switchboard.core.runs import RunManager
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.api import api_router

H = {"Tailscale-User-Login": "me@example.com"}


@pytest.fixture(autouse=True)
def no_exit(monkeypatch):
    stops: list[object] = []
    monkeypatch.setattr(restart, "STOP", lambda r: stops.append(r))
    monkeypatch.setattr(restart, "DELAY_SECONDS", 0)
    return stops


def restarter(core, config):
    manager = SimpleNamespace(core=core, config=config, _moving=set(), _opening={})
    return restart.Restarter(core, config, manager, hosts=SimpleNamespace(running=None))


def run_with(core, status):
    task = core.create_task("t", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    core.set_run_status(run.id, status)
    return run


# --- settings ---------------------------------------------------------------


def test_self_update_default_follows_the_laptop(monkeypatch) -> None:
    base = dict(db_path="/x/db", worktree_root="/x/w", tailscale_login="a@b")
    monkeypatch.setattr(config_module, "MACOS", True)
    assert self_update_enabled(Settings(**base))
    server = Settings(**base).model_copy(update={"worker_user": "sbworker"})
    assert not self_update_enabled(server)
    off = Settings(**base, self_update={"enabled": False})
    assert not self_update_enabled(off)
    monkeypatch.setattr(config_module, "MACOS", False)
    assert not self_update_enabled(Settings(**base))
    s = Settings(**base, self_update={"enabled": True, "poll_seconds": 30})
    assert self_update_enabled(s) and s.self_update.poll_seconds == 30


# --- the restart's safety -----------------------------------------------------


async def test_running_agents_do_not_hold_a_self_restart(core, config, no_exit):
    r = restarter(core, config)
    run_with(core, "running")
    got = r.request_self("rq1", "repos.yaml changed", wait_seconds=600)
    assert got["status"] == "restarting"
    await asyncio.sleep(0.01)
    assert no_exit == [r]


async def test_a_starting_run_or_a_push_holds_it_until_clear(core, config, no_exit):
    r = restarter(core, config)
    run = run_with(core, "starting")
    got = r.request_self("rq1", "x", wait_seconds=600)
    assert got["status"] == "pending" and any(run.id in b for b in got["busy"])
    core.set_run_status(run.id, "running")
    with restart.in_flight("Core pushing sb/t"):
        assert r.blocking() == ["Core pushing sb/t"]
    assert r.blocking() == []
    assert no_exit == []


async def test_after_the_wait_it_restarts_anyway(core, config, no_exit):
    r = restarter(core, config)
    run_with(core, "starting")
    assert r.request_self("rq1", "x", wait_seconds=600)["status"] == "pending"
    r.deadline = time.monotonic() - 1
    assert r.blocking() == []


async def test_the_orchestrator_restart_still_waits_for_running(core, config):
    r = restarter(core, config)
    run_with(core, "running")
    assert r.request("rq1")["status"] == "pending"


async def test_the_restart_line_says_what_changed(core, config, no_exit):
    r = restarter(core, config)
    r.request_self("rq1", "pulled main a1b2c3d..e4f5a6b, 2 commits", wait_seconds=0)
    assert restart.on_start(core, config) == "rq1"
    assert restart.restarted_text(core) == (
        "Restarted (pulled main a1b2c3d..e4f5a6b, 2 commits)."
    )


# --- the CLI and the API ---------------------------------------------------------


def config_dir(tmp_path: Path, repos: str = "repos: []\n") -> Path:
    d = tmp_path / "cfg"
    d.mkdir(exist_ok=True)
    (d / "switchboard.yaml").write_text(
        f"db_path: {tmp_path}/state/sb.db\nworktree_root: {tmp_path}/w\n"
        "tailscale_login: me@example.com\n"
    )
    (d / "accounts.yaml").write_text("accounts: []\n")
    (d / "repos.yaml").write_text(repos)
    return d


async def test_the_cli_request_reaches_the_watcher(tmp_path, core, config, no_exit):
    d = config_dir(tmp_path)
    assert main(["restart", "--config", str(d)]) == 0
    assert (tmp_path / "state" / restart.REQUEST_FILE).is_file()
    config.settings.db_path = tmp_path / "state" / "sb.db"
    r = restarter(core, config)
    assert r.take_cli_request()
    await asyncio.sleep(0.01)
    assert no_exit == [r] and r.reason == "asked from the CLI"
    assert not (tmp_path / "state" / restart.REQUEST_FILE).exists()


def test_the_api_restart_asks_the_restarter(core, config) -> None:
    manager = RunManager(core, config, {"claude": FakeRuntime()})
    asked: list[tuple[str, int]] = []
    manager.restarter = SimpleNamespace(
        request_self=lambda rid, reason, wait_seconds: (
            asked.append((reason, wait_seconds))
            or {"status": "pending", "request_id": rid, "busy": ["run r1 (starting)"]}
        )
    )
    app = FastAPI()
    app.include_router(api_router(manager), prefix="/api")
    c = TestClient(app)
    assert c.post("/api/admin/restart").status_code == 403  # no login
    got = c.post("/api/admin/restart", headers=H)
    assert got.status_code == 200 and got.json()["status"] == "pending"
    assert asked == [("asked from the dashboard", 600)]


# --- the self-update tick ------------------------------------------------------


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(repo: Path, path: str, text: str) -> str:
    f = repo / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", path)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def checkout(tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    commit(seed, "switchboard/pyproject.toml", "a\n")
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(tmp_path / "origin.git"))
    git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(tmp_path / "co"))
    return SimpleNamespace(seed=seed, co=tmp_path / "co")


def push_change(ck, path: str, text: str = "b\n") -> str:
    sha = commit(ck.seed, path, text)
    git(ck.seed, "push", "-q", str(ck.seed.parent / "origin.git"), "main")
    return sha


def updater(tmp_path, core, config, ck, *, synced=None, sync_ok=True):
    d = config_dir(tmp_path)
    config.settings.db_path = tmp_path / "state" / "sb.db"
    (tmp_path / "state").mkdir(exist_ok=True)
    r = restarter(core, config)
    calls: list[Path] = [] if synced is None else synced

    def sync(pkg: Path) -> str | None:
        calls.append(pkg)
        return None if sync_ok else "uv sync failed: lock mismatch"

    u = self_update.SelfUpdate(
        core, config, r, config_dir=d,
        checkout=ck.co if ck else None,
        package_dir=(ck.co / "switchboard") if ck else None,
        sync=sync,
    )  # fmt: skip
    return u, r, d


async def test_a_valid_config_change_restarts(tmp_path, core, config, no_exit):
    u, r, d = updater(tmp_path, core, config, None)
    await u.tick()
    assert no_exit == []
    (d / "repos.yaml").write_text("repos:\n  - {alias: app, path: /srv/app}\n")
    await u.tick()
    await asyncio.sleep(0.01)
    assert no_exit == [r] and r.reason == "repos.yaml changed"


async def test_an_invalid_config_is_not_applied_and_asks_once(
    tmp_path, core, config, no_exit
):
    u, r, d = updater(tmp_path, core, config, None)
    (d / "switchboard.yaml").write_text("db_path: 3\nno_such_key: 1\n")
    await u.tick()
    await u.tick()
    await asyncio.sleep(0.01)
    assert no_exit == [] and r.pending is None
    items = core.conn.execute(
        "SELECT key FROM attention_items WHERE key LIKE 'self_update:%'"
    ).fetchall()
    assert len(items) == 1
    assert attention_store.item_for_key(core, items[0][0]).kind == "core.notice"


async def test_a_moved_origin_is_pulled_and_restarts(
    tmp_path, core, config, no_exit, checkout
):
    u, r, _ = updater(tmp_path, core, config, checkout)
    old = git(checkout.co, "rev-parse", "HEAD")
    await u.tick()
    assert no_exit == []
    new = push_change(checkout, "switchboard/src/x.py")
    await u.tick()
    await asyncio.sleep(0.01)
    assert git(checkout.co, "rev-parse", "HEAD") == new
    assert no_exit == [r]
    assert r.reason == f"pulled main {old[:7]}..{new[:7]}, 1 commit"


async def test_dirty_or_other_branch_is_not_pulled(
    tmp_path, core, config, no_exit, checkout
):
    u, r, _ = updater(tmp_path, core, config, checkout)
    old = git(checkout.co, "rev-parse", "HEAD")
    push_change(checkout, "switchboard/src/x.py")
    (checkout.co / "switchboard" / "pyproject.toml").write_text("dirty\n")
    await u.tick()
    assert git(checkout.co, "rev-parse", "HEAD") == old
    git(checkout.co, "checkout", "-q", "--", ".")
    (checkout.co / "untracked.txt").write_text("fine\n")
    git(checkout.co, "checkout", "-q", "-b", "side")
    await u.tick()
    assert git(checkout.co, "rev-parse", "HEAD") == old and no_exit == []
    git(checkout.co, "checkout", "-q", "main")
    await u.tick()  # untracked files do not count
    await asyncio.sleep(0.01)
    assert no_exit == [r]


async def test_a_dependency_change_syncs_first(
    tmp_path, core, config, no_exit, checkout
):
    synced: list[Path] = []
    u, r, _ = updater(tmp_path, core, config, checkout, synced=synced)
    push_change(checkout, "switchboard/uv.lock")
    await u.tick()
    await asyncio.sleep(0.01)
    assert synced == [checkout.co / "switchboard"] and no_exit == [r]


async def test_a_failed_sync_does_not_restart(
    tmp_path, core, config, no_exit, checkout
):
    u, r, _ = updater(tmp_path, core, config, checkout, sync_ok=False)
    push_change(checkout, "switchboard/pyproject.toml")
    await u.tick()
    await asyncio.sleep(0.01)
    assert no_exit == [] and r.pending is None
    row = core.conn.execute(
        "SELECT key FROM attention_items WHERE key LIKE 'self_update:sync:%'"
    ).fetchone()
    assert row is not None


async def test_web_sources_with_a_built_dist_say_rebuild(
    tmp_path, core, config, no_exit, checkout
):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html></html>")
    config.settings.dashboard_dir = dist
    u, r, _ = updater(tmp_path, core, config, checkout)
    push_change(checkout, "switchboard/web-ui/src/App.tsx")
    await u.tick()
    await asyncio.sleep(0.01)
    assert no_exit == [r] and "pnpm run build" in r.reason


VALID_PR_REVIEW = "enabled: true\nrepos: [o/r]\n"


async def test_a_pr_review_yaml_edit_restarts(tmp_path, core, config, no_exit):
    """077 F5: cutover and rollback edit pr-review.yaml; that restarts."""
    off = "enabled: false\nrepos: [o/r]\n"
    (config_dir(tmp_path) / "pr-review.yaml").write_text(off)
    u, r, d = updater(tmp_path, core, config, None)
    await u.tick()
    assert no_exit == []
    (d / "pr-review.yaml").write_text(VALID_PR_REVIEW)
    await u.tick()
    await asyncio.sleep(0.01)
    assert no_exit == [r] and r.reason == "pr-review.yaml changed"


async def test_a_pr_review_yaml_that_appears_restarts(tmp_path, core, config, no_exit):
    u, r, d = updater(tmp_path, core, config, None)
    assert not (d / "pr-review.yaml").exists()
    await u.tick()
    assert no_exit == []
    (d / "pr-review.yaml").write_text(VALID_PR_REVIEW)
    await u.tick()
    await asyncio.sleep(0.01)
    assert no_exit == [r] and r.reason == "pr-review.yaml changed"


async def test_a_malformed_pr_review_yaml_is_not_applied(
    tmp_path, core, config, no_exit, caplog
):
    """077 (e): a pr-review.yaml that does not load keeps the daemon running
    on the config it started with (no restart into a disabled reviewer)."""
    (config_dir(tmp_path) / "pr-review.yaml").write_text(VALID_PR_REVIEW)
    u, r, d = updater(tmp_path, core, config, None)
    await u.tick()
    (d / "pr-review.yaml").write_text("enabled: true\nno_such_key: 1\n")
    await u.tick()
    await u.tick()
    await asyncio.sleep(0.01)
    assert no_exit == [] and r.pending is None
    items = core.conn.execute(
        "SELECT key FROM attention_items WHERE key LIKE 'self_update:config:%'"
    ).fetchall()
    assert len(items) == 1
    assert attention_store.item_for_key(core, items[0][0]).kind == "core.notice"
    assert "pr-review.yaml: 1 validation error" in caplog.text
    (d / "pr-review.yaml").write_text("enabled: false\nrepos: [o/r]\n")
    await u.tick()
    await asyncio.sleep(0.01)
    assert no_exit == [r] and r.reason == "pr-review.yaml changed"
