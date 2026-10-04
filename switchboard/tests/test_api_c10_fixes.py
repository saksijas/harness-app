"""M3c Task 10 review fixes: accounts, repo adds and the picker over HTTP.

Ways it can fail, written down before the code:

1. A dashboard `fix:` line has no `--config <dir>`: copied on a host whose
   config is not the default, it acts on the wrong config. Expected: the
   same hint as the CLI and the health monitor (the built app passes it).
2. `--clear-cooldown` shows as a plain fix: the operator clears a weekly
   limit and it hits again at once. Expected: `fix_warning` carries the
   account_status warning.
3. A repo added through the API in server mode on Linux reads "added" while
   no task can start on it (RepoGuard waits for root's `chattr +i`), and the
   two commands are only printed by the CLI. Expected: `root_steps` on the
   `repo.added` event and in add-status; state `needs_root` while RepoGuard
   would refuse, `added` once root ran them (and on macOS / laptop mode).
4. Another process (the CLI) registers the alias while the API's add waits
   for the lock: the API's refusal is written as `repo.add_failed` and the
   added repo reads "failed". Expected: `repo.add_refused`; add-status says
   `added` for an alias in the repo list.
5. The same repo under a second alias after it was added: a second clone.
   Expected: 409 from the preflight.
6. The picker blocks every request for up to a minute when the cache has
   expired, and a failing gh is asked again on every request. Expected:
   cached rows at once (`stale: true`) with one background refresh; a
   failure is remembered for FAIL_SECONDS (refresh=true still asks).
7. "Check now" clicked repeatedly probes the provider every time.
   Expected: a probe younger than CHECK_MIN_INTERVAL is answered from the
   row, no probe.
8. Shutdown leaves "Check now" probes and the picker's listing running.
   Expected: both cancelled by `RepoAdds.stop()`.
9. A clone killed with SIGKILL reads "cloning" forever. Expected: `failed`
   ("interrupted") when nothing in this process runs it and nobody holds the
   registry lock; `cloning` while another process holds it; the lock is
   released again at once.
10. A slug whose name is not a valid alias gets the generic alias refusal.
    Expected: the refusal that suggests `--alias`.
11. A preflight 422 is a string, while every other 422 is a list.
    Expected: `[{"loc", "msg", "type"}]`.
12. A hand-added repo at ~/.config (laptop mode) is loaded. Expected: the
    reload's hook refuses it (`check_read_allow`), the old list stays.
"""

import asyncio
import contextlib
import fcntl
import os
import shlex
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.config import RepoConfig, check_new_repo_paths
from switchboard.core import account_state as st
from switchboard.core import capacity, repo_guard, repo_registry
from switchboard.core.account_state import ProbeResult
from switchboard.core.account_status import COOLING_WARNING
from switchboard.core.github import github_auth
from switchboard.core.health_monitor import HealthMonitor
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web import api as api_module
from switchboard.web import github_api
from switchboard.web.api import api_router, install_error_handlers
from switchboard.web.github_api import RepoAdds
from tests.test_api_accounts import by_alias
from tests.test_api_accounts import client as accounts_client
from tests.test_api_github import H, api, calls, make_gh, wait_state  # noqa: F401
from tests.test_health_monitor import FakeProber
from tests.test_repo_registry import server, world
from tests.test_repo_registry_fixes import FakeLsattr, _two_repos


@pytest.fixture
def gapi(api):  # noqa: F811 - test_api_github's fixture, reused
    return api


# 1. fix lines name the config dir ------------------------------------------------


def test_the_built_app_fix_lines_name_the_config_dir(tmp_path, monkeypatch):
    from switchboard import app as app_module

    accounts = {
        "accounts": [
            {
                "alias": "claude-a",
                "provider": "claude",
                "config_dir": str(tmp_path / "ca"),
            }
        ]
    }
    config, cfg = world(tmp_path, monkeypatch, _accounts=accounts)
    prober = FakeProber({"claude-a": ProbeResult("auth", "not logged in")})
    app, _ = app_module.build(
        config, runtimes={"claude": FakeRuntime()}, prober=prober, environ={}
    )
    flag = f"--config {shlex.quote(os.path.abspath(cfg))}"
    with TestClient(app) as client:
        a = client.post("/api/accounts/claude-a/check", headers=H).json()
        assert a["status"] == "needs login"
        assert a["fix"] == f"switchboard account login claude-a {flag}"
        listed = by_alias(client.get("/api/accounts", headers=H).json())["claude-a"]
        assert listed["fix"] == a["fix"]


# 2. an override carries its warning ----------------------------------------------


def test_a_cooldown_override_carries_its_warning(core, config):
    c = accounts_client(core, config)
    until = datetime.now(UTC) + timedelta(hours=3)
    st.set_typed_cooldown(core, "claude-a", until, "weekly", "weekly limit")
    st.set_disabled(core, "claude-b", True, "operator")
    accts = by_alias(c.get("/api/accounts", headers=H).json())
    a, b = accts["claude-a"], accts["claude-b"]
    assert "--clear-cooldown" in a["fix"] and a["fix_warning"] == COOLING_WARNING
    assert b["fix"] and b["fix_warning"] is None


# 3. root steps and needs_root ----------------------------------------------------


def _server_api(tmp_path, monkeypatch, platform):
    gh, ghcfg = make_gh(tmp_path)
    config, _cfg = world(
        tmp_path,
        monkeypatch,
        gh_cli=str(gh),
        gh_config_dir=str(ghcfg),
        **server(tmp_path),
    )
    monkeypatch.setattr(repo_guard, "PLATFORM", platform)
    core = Core(connect(tmp_path / "sb.db"))
    manager = RunManager(core, config, {"claude": FakeRuntime()})
    lsattr = FakeLsattr()
    manager.repo_guard = repo_guard.RepoGuard(
        config, runner=lsattr, platform=platform, ttl=0
    )
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(api_router(manager, github=github_auth(config)), prefix="/api")
    return app, config, core, lsattr


def test_server_mode_on_linux_reads_needs_root_until_root_ran_the_steps(
    tmp_path, monkeypatch
):
    app, config, core, lsattr = _server_api(tmp_path, monkeypatch, "linux")
    with TestClient(app) as client:
        r = client.post("/api/repos", headers=H, json={"slug": "octo/app"})
        assert r.status_code == 202, r.text
        s = wait_state(client, "app")
        repo = config.repo("app").path
        steps = [f"chattr +i {repo}/.git/config", f"chattr +i {repo}/.git/hooks"]
        assert s["state"] == "needs_root" and s["root_steps"] == steps
        (added,) = [
            e for e in core.events_for("repo", "app") if e["kind"] == "repo.added"
        ]
        assert added["root_steps"] == steps
        assert lsattr.calls  # RepoGuard decided, not a guess
        lsattr.immutable = {f"{repo}/.git/config", f"{repo}/.git/hooks"}
        s = client.get("/api/repos/app/add-status", headers=H).json()
        assert s["state"] == "added" and s["root_steps"] == steps


def test_server_mode_on_macos_is_added_with_its_steps(tmp_path, monkeypatch):
    app, _config, _core, lsattr = _server_api(tmp_path, monkeypatch, "darwin")
    with TestClient(app) as client:
        client.post("/api/repos", headers=H, json={"slug": "octo/app"})
        s = wait_state(client, "app")
        assert s["state"] == "added" and len(s["root_steps"]) == 2
        assert lsattr.calls == []


def test_laptop_mode_has_no_root_steps(gapi):
    client, *_ = gapi
    client.post("/api/repos", headers=H, json={"slug": "octo/app"})
    s = wait_state(client, "app")
    assert (s["state"], s["root_steps"]) == ("added", [])


# 4. a conflict inside the lock never overwrites an add ---------------------------


def test_a_conflict_inside_the_lock_keeps_the_added_alias_added(gapi, monkeypatch):
    client, config, core, _, _ = gapi
    real = github_api.add_repo

    async def cli_wins(config_, auth, slug, **k):
        # Another process (the CLI) registers the same alias first.
        await real(config_, auth, slug, alias=k["alias"], core=core)
        return await real(config_, auth, slug, **k)

    monkeypatch.setattr(github_api, "add_repo", cli_wins)
    assert (
        client.post("/api/repos", headers=H, json={"slug": "octo/app"}).status_code
        == 202
    )
    s = wait_state(client, "app")
    assert s["state"] == "added" and s["reason"] is None
    kinds = [e["kind"] for e in core.events_for("repo", "app")]
    assert kinds[-1] == "repo.add_refused" and "repo.add_failed" not in kinds
    assert [r.alias for r in config.repos] == ["app"]


def test_an_alias_in_the_repo_list_reads_added_whatever_the_last_event(gapi, tmp_path):
    client, config, core, *_ = gapi
    config.repos.append(RepoConfig(alias="byhand", path=tmp_path / "byhand"))
    core.record_event("repo", "byhand", "repo.add_failed", slug="o/b", reason="old")
    s = client.get("/api/repos/byhand/add-status", headers=H).json()
    assert (s["state"], s["reason"], s["root_steps"]) == ("added", None, [])


# 5. the same repo under a second alias --------------------------------------------


def test_the_same_repo_under_a_second_alias_after_it_was_added_is_409(gapi):
    client, config, *_ = gapi
    assert (
        client.post("/api/repos", headers=H, json={"slug": "octo/app"}).status_code
        == 202
    )
    assert wait_state(client, "app")["state"] == "added"
    r = client.post("/api/repos", headers=H, json={"slug": "Octo/App", "alias": "app2"})
    assert r.status_code == 409, r.text
    assert "already registered" in r.json()["detail"] and "'app'" in r.json()["detail"]
    assert not (config.settings.repos_root / "app2").exists()
    assert [x.alias for x in config.repos] == ["app"]


# 6. the picker: stale-while-revalidate, failures remembered ------------------------


def _count_fetches(monkeypatch) -> list[int]:
    n = [0]
    real = github_api._Picker._fetch

    async def counted(self):
        n[0] += 1
        return await real(self)

    monkeypatch.setattr(github_api._Picker, "_fetch", counted)
    return n


def test_an_expired_listing_is_served_at_once_and_refreshed_once(gapi, monkeypatch):
    client, _, _, ghcfg, _ = gapi
    first = client.get("/api/github/repos", headers=H).json()
    n = _count_fetches(monkeypatch)
    monkeypatch.setattr(github_api, "CACHE_SECONDS", 0.0)
    (ghcfg / "mode").write_text("hang")  # the refresh takes long
    start = time.monotonic()
    rs = [client.get("/api/github/repos", headers=H) for _ in range(3)]
    assert time.monotonic() - start < 3
    assert all(r.status_code == 200 and r.json()["stale"] is True for r in rs)
    assert all(r.json()["repos"] == first["repos"] for r in rs)
    assert n[0] == 1  # one background refresh for all three


def test_a_failure_is_remembered_and_refresh_asks_again(gapi, monkeypatch):
    client, _, _, ghcfg, _ = gapi
    (ghcfg / "mode").write_text("fail")
    assert client.get("/api/github/repos", headers=H).status_code == 502
    (ghcfg / "mode").write_text("ok")
    again = client.get("/api/github/repos", headers=H)
    assert again.status_code == 502 and calls(ghcfg) == []  # gh not asked again
    assert client.get("/api/github/repos?refresh=true", headers=H).status_code == 200
    monkeypatch.setattr(github_api, "FAIL_SECONDS", 0.0)
    (ghcfg / "mode").write_text("fail")
    client.get("/api/github/repos?refresh=true", headers=H)
    (ghcfg / "mode").write_text("ok")
    # Expired cache, forgotten failure: a background refresh runs again.
    monkeypatch.setattr(github_api, "CACHE_SECONDS", 0.0)
    n = len(calls(ghcfg))
    assert client.get("/api/github/repos", headers=H).json()["stale"] is True
    for _ in range(100):
        if len(calls(ghcfg)) > n:
            break
        time.sleep(0.05)
    assert len(calls(ghcfg)) > n


def test_a_failing_background_refresh_is_not_retried_on_every_request(
    gapi, monkeypatch
):
    client, _, _, ghcfg, _ = gapi
    client.get("/api/github/repos", headers=H)
    monkeypatch.setattr(github_api, "CACHE_SECONDS", 0.0)
    (ghcfg / "mode").write_text("fail")
    n = _count_fetches(monkeypatch)
    assert client.get("/api/github/repos", headers=H).json()["stale"] is True
    time.sleep(0.8)  # the failing background refresh has finished
    assert n[0] == 1
    for _ in range(3):
        r = client.get("/api/github/repos", headers=H)
        assert r.status_code == 200 and r.json()["stale"] is True
    assert n[0] == 1


# 7. "Check now" has a minimum interval ---------------------------------------------


def test_check_now_right_after_a_probe_answers_from_the_row(core, config, monkeypatch):
    prober = FakeProber(
        {"claude-a": ProbeResult("ok", "x"), "claude-b": ProbeResult("ok", "x")}
    )
    monitor = HealthMonitor(core, config.accounts, prober)
    c = accounts_client(core, config, monitor)
    st.record_health(core, "claude-a", "auth", "not logged in")
    r = c.post("/api/accounts/claude-a/check", headers=H)
    assert r.status_code == 200 and r.json()["health"] == "auth"
    assert prober.calls == []
    monkeypatch.setattr(api_module, "CHECK_MIN_INTERVAL", 0.0)
    assert c.post("/api/accounts/claude-a/check", headers=H).json()["health"] == "ok"
    assert prober.calls == ["claude-a"]


# 8. shutdown cancels probes and the listing -----------------------------------------


def test_shutdown_cancels_check_now_and_the_picker_listing(tmp_path, monkeypatch):
    gh, ghcfg = make_gh(tmp_path)
    config, _ = world(
        tmp_path,
        monkeypatch,
        gh_cli=str(gh),
        gh_config_dir=str(ghcfg),
        _accounts={
            "accounts": [
                {
                    "alias": "claude-a",
                    "provider": "claude",
                    "config_dir": str(tmp_path / "ca"),
                }
            ]
        },
    )
    core = Core(connect(tmp_path / "sb.db"))
    capacity.sync_accounts(core, config.accounts)
    cancelled = []

    async def forever():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append("probe")
            raise

    monitor = HealthMonitor(core, config.accounts, FakeProber({"claude-a": forever}))
    monkeypatch.setattr(api_module, "CHECK_WAIT", 0.2)
    monkeypatch.setattr(github_api, "GH_TIMEOUT", 20.0)
    adds = RepoAdds()
    tracked: list[asyncio.Task] = []
    real_track = RepoAdds.track

    def track(self, task):
        tracked.append(task)
        return real_track(self, task)

    monkeypatch.setattr(RepoAdds, "track", track)

    @contextlib.asynccontextmanager
    async def lifespan(_):
        yield
        await adds.stop()

    app = FastAPI(lifespan=lifespan)
    app.include_router(
        api_router(
            RunManager(core, config, {"claude": FakeRuntime()}),
            health=monitor,
            github=github_auth(config),
            repo_adds=adds,
        ),
        prefix="/api",
    )
    with TestClient(app) as client:
        assert client.post("/api/accounts/claude-a/check", headers=H).json()["checking"]
        assert client.get("/api/github/repos", headers=H).status_code == 200
        monkeypatch.setattr(github_api, "CACHE_SECONDS", 0.0)
        (ghcfg / "mode").write_text("hang")
        assert client.get("/api/github/repos", headers=H).json()["stale"] is True
        assert len([t for t in tracked if not t.done()]) == 2
        start = time.monotonic()
    assert time.monotonic() - start < 10
    assert cancelled == ["probe"]
    assert all(t.done() for t in tracked)
    assert sum(t.cancelled() for t in tracked) >= 2


# 9. a clone stuck after SIGKILL ------------------------------------------------------


def test_a_clone_nobody_runs_reads_interrupted(gapi):
    client, config, core, *_ = gapi
    core.record_event("repo", "ghost", "repo.clone_started", slug="octo/ghost")
    lp = repo_registry.lock_path(config)
    fd = os.open(lp, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # another process clones
        s = client.get("/api/repos/ghost/add-status", headers=H).json()
        assert s["state"] == "cloning"
    finally:
        os.close(fd)
    s = client.get("/api/repos/ghost/add-status", headers=H).json()
    assert s["state"] == "failed" and "interrupted" in s["reason"]
    # The probe released the lock at once.
    fd = os.open(lp, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


# 10./11. preflight: the --alias hint, the 422 shape ---------------------------------


def test_a_name_that_is_no_alias_gets_the_alias_hint_as_a_list(gapi):
    client, config, _, ghcfg, _ = gapi
    r = client.post("/api/repos", headers=H, json={"slug": "octo/_app"})
    assert r.status_code == 422, r.text
    (item,) = r.json()["detail"]
    assert set(item) == {"loc", "msg", "type"}
    assert "--alias app" in item["msg"]
    assert calls(ghcfg) == [] and not any(config.settings.repos_root.iterdir())


def test_a_preflight_422_has_the_app_shape(gapi):
    client, config, *_ = gapi
    config.settings.repos_root = None
    r = client.post("/api/repos", headers=H, json={"slug": "octo/app"})
    assert r.status_code == 422
    (item,) = r.json()["detail"]
    assert item["loc"] == ["body"] and item["type"] == "value_error"
    assert "repos_root" in item["msg"]


# 12. the reload hook ----------------------------------------------------------------


def test_a_hand_added_repo_at_dot_config_is_not_loaded(tmp_path, monkeypatch):
    config, cfg = _two_repos(tmp_path, monkeypatch)
    home = Path(os.environ["HOME"])
    (home / ".config").mkdir(exist_ok=True)
    dot = RepoConfig(alias="dot", path=home / ".config")
    candidate = config.model_copy(update={"repos": [*config.repos, dot]})
    with pytest.raises(ValueError, match="credential location"):
        check_new_repo_paths(candidate, [dot])
    before = list(config.repos)
    text = (cfg / "repos.yaml").read_text()
    (cfg / "repos.yaml").write_text(
        text + f"- alias: dot\n  path: {home / '.config'}\n"
    )
    assert config.reload_repos() is False and config.repos == before
    # Server mode confines nothing here: the hook lets it through.
    srv = candidate.model_copy(
        update={
            "settings": candidate.settings.model_copy(
                update={"worker_user": "sbw", "worker_cli": Path("/usr/bin/true")}
            )
        }
    )
    check_new_repo_paths(srv, [dot])
