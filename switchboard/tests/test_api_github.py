"""M3c Task 10: the GitHub repo picker, `POST /api/repos` and its status.

Ways it can fail, written down before the code:

1. `gh` times out, exits non-zero (bad credentials, printing a token
   fragment on stderr) or prints something that is not JSON, or JSON of the
   wrong shape: a 500, a hang, or stderr / a token reaching the browser.
   Expected: a short, readable 502 within a bounded time, never stderr.
2. One organisation's listing fails: the whole picker fails. Expected: that
   org is skipped, the rest are returned.
3. Two picker requests at once run `gh` twice; the cache never expires, or
   `refresh=true` is ignored. Expected: one `gh` run for both, the cache
   reused, `refresh=true` re-runs.
4. A hostile name from GitHub (`../evil`, an org login starting with `-`
   that gh would read as a flag) reaches the browser or a gh argv; fields
   other than slug, visibility and default branch reach the browser.
   Expected: dropped; only the four documented fields per row.
5. A hostile or mistyped slug, alias or branch, or an unknown body field:
   a clone starts or a directory appears. Expected: 422 (trimmed by the
   app's handler), nothing created, nothing started.
6. Two `POST /api/repos` for one repo at once: two clones. Expected: one
   202, one 409; after it is added, another POST is a 409.
7. The route waits for the clone (the request hangs for minutes). Expected:
   202 at once; the clone reports through `repo.*` events and the status
   endpoint.
8. A failed clone leaves the status at "cloning" forever, or touches the
   registry; a new attempt after an old failure reads as failed. Expected:
   `failed` with the reason, repos.yaml untouched; an attempt in flight
   reads `cloning` whatever an older event says.
9. GitHub not set up: a 500. Expected: a clear 409 with a `fix:`.
10. A cross-site POST, or a request without the Tailscale login header, is
    accepted. Expected: 403 from the existing guards.
"""

import concurrent.futures as cf
import stat
import sys
import time

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.core.github import github_auth
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web import github_api
from switchboard.web.api import api_router, install_error_handlers
from tests.test_repo_registry import world

H = {"Tailscale-User-Login": "me@example.com"}

# gh at the external boundary. GH_CONFIG_DIR/mode picks the behaviour; every
# call that gets past the mode switch is logged to GH_CONFIG_DIR/calls.
FAKE_GH = """#!{py}
import json, os, sys, time
a = sys.argv[1:]
d = os.environ["GH_CONFIG_DIR"]
mode = open(os.path.join(d, "mode")).read().strip()
if a[:1] == ["auth"]:
    sys.exit(1)  # never answers a credential (clones use file:// remotes)
if mode == "hang":
    time.sleep(30)
if mode == "fail":
    sys.stderr.write("HTTP 401 Bad credentials ghp_SECRET")
    sys.exit(1)
if mode == "garbage":
    print("<html>ghp_SECRET")
    sys.exit(0)
if mode == "shape":
    print(json.dumps({{"message": "ghp_SECRET"}}))
    sys.exit(0)
open(os.path.join(d, "calls"), "a").write(" ".join(a) + "\\n")
time.sleep(0.3)
if a[:2] == ["api", "user/orgs"]:
    orgs = [{{"login": "acme"}}, {{"login": "broken"}}, {{"login": "--evil"}}]
    print(json.dumps(orgs))
elif a[:2] == ["repo", "list"] and len(a) > 2 and a[2] == "broken":
    sys.exit(1)
elif a[:2] == ["repo", "list"]:
    org = a[2] if not a[2].startswith("-") else None
    if org:
        rows = [{{"nameWithOwner": "acme/api", "visibility": "PRIVATE",
                 "defaultBranchRef": {{"name": "trunk"}}, "isArchived": False,
                 "description": "secret plans", "url": "https://x"}}]
    else:
        rows = [
            {{"nameWithOwner": "octo/app", "visibility": "PUBLIC",
             "defaultBranchRef": {{"name": "main"}}, "isArchived": False}},
            {{"nameWithOwner": "octo/old", "visibility": "PUBLIC",
             "defaultBranchRef": {{"name": "main"}}, "isArchived": True}},
            {{"nameWithOwner": "../evil", "visibility": "PUBLIC",
             "defaultBranchRef": None, "isArchived": False}},
            {{"nameWithOwner": "Octo/Zed", "visibility": "WEIRD",
             "defaultBranchRef": None, "isArchived": False}},
            "not a row",
        ]
    print(json.dumps(rows))
else:
    sys.exit(2)
"""


def make_gh(tmp_path):
    gh = tmp_path / "fakegh"
    gh.write_text(FAKE_GH.format(py=sys.executable))
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
    ghcfg = tmp_path / "ghcfg"
    ghcfg.mkdir()
    (ghcfg / "mode").write_text("ok")
    return gh, ghcfg


@pytest.fixture
def api(tmp_path, monkeypatch):
    gh, ghcfg = make_gh(tmp_path)
    config, cfg = world(tmp_path, monkeypatch, gh_cli=str(gh), gh_config_dir=str(ghcfg))
    core = Core(connect(tmp_path / "sb.db"))
    manager = RunManager(core, config, {"claude": FakeRuntime()})
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(api_router(manager, github=github_auth(config)), prefix="/api")
    # One event loop for the whole test: background clones need it.
    with TestClient(app) as client:
        yield client, config, core, ghcfg, cfg


def calls(ghcfg) -> list[str]:
    path = ghcfg / "calls"
    return path.read_text().splitlines() if path.exists() else []


def wait_state(client, alias: str) -> dict:
    for _ in range(200):
        s = client.get(f"/api/repos/{alias}/add-status", headers=H).json()
        if s["state"] != "cloning":
            return s
        time.sleep(0.05)
    raise AssertionError(f"{alias} still cloning: {s}")


# --- picker ------------------------------------------------------------------


def test_picker_merges_orgs_drops_archived_and_hostile_and_reduces_fields(api):
    client, _, _, ghcfg, _ = api
    r = client.get("/api/github/repos", headers=H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [x["slug"] for x in body["repos"]] == ["acme/api", "octo/app", "Octo/Zed"]
    acme, _, zed = body["repos"]
    assert (acme["visibility"], acme["default_branch"], acme["registered"]) == (
        "private",
        "trunk",
        False,
    )
    assert (zed["visibility"], zed["default_branch"]) == ("unknown", None)
    assert all(
        set(x) == {"slug", "visibility", "default_branch", "registered", "alias"}
        for x in body["repos"]
    )
    assert "secret plans" not in r.text and "https://x" not in r.text
    assert body["stale"] is False and body["cached_at"]
    # The hostile org login never reached gh's argv; the broken one was tried.
    assert not [c for c in calls(ghcfg) if "--evil" in c]
    assert [c for c in calls(ghcfg) if c.startswith("repo list broken")]


def test_picker_is_cached_and_refresh_bypasses(api):
    client, _, _, ghcfg, _ = api
    client.get("/api/github/repos", headers=H)
    n = len(calls(ghcfg))
    assert client.get("/api/github/repos", headers=H).status_code == 200
    assert len(calls(ghcfg)) == n
    assert client.get("/api/github/repos?refresh=true", headers=H).status_code == 200
    assert len(calls(ghcfg)) > n


def test_picker_cache_expires(api, monkeypatch):
    client, _, _, ghcfg, _ = api
    client.get("/api/github/repos", headers=H)
    n = len(calls(ghcfg))
    monkeypatch.setattr(github_api, "CACHE_SECONDS", 0.0)
    client.get("/api/github/repos", headers=H)
    # M3c Task 10 fixes: the refresh runs in the background (stale-while-
    # revalidate), so wait for it rather than for the response.
    for _ in range(100):
        if len(calls(ghcfg)) > n:
            break
        time.sleep(0.05)
    assert len(calls(ghcfg)) > n


@pytest.mark.parametrize("mode", ["fail", "garbage", "shape"])
def test_picker_gh_failures_are_502_and_never_leak(api, mode):
    client, _, _, ghcfg, _ = api
    (ghcfg / "mode").write_text(mode)
    r = client.get("/api/github/repos", headers=H)
    assert r.status_code == 502, r.text
    detail = r.json()["detail"]
    assert "ghp_SECRET" not in r.text and "Bad credentials" not in r.text
    assert len(detail) <= 300 and "fix:" in detail


def test_picker_hang_is_bounded(api, monkeypatch):
    client, _, _, ghcfg, _ = api
    (ghcfg / "mode").write_text("hang")
    monkeypatch.setattr(github_api, "GH_TIMEOUT", 0.5)
    start = time.monotonic()
    r = client.get("/api/github/repos", headers=H)
    assert r.status_code == 502 and "timed out" in r.json()["detail"]
    assert time.monotonic() - start < 8


def test_a_failed_refresh_serves_the_old_list_as_stale(api, monkeypatch):
    client, _, _, ghcfg, _ = api
    first = client.get("/api/github/repos", headers=H).json()
    (ghcfg / "mode").write_text("fail")
    monkeypatch.setattr(github_api, "CACHE_SECONDS", 0.0)
    again = client.get("/api/github/repos", headers=H)
    assert again.status_code == 200
    assert again.json()["stale"] is True
    assert again.json()["repos"] == first["repos"]
    # An explicit refresh says it failed.
    assert client.get("/api/github/repos?refresh=true", headers=H).status_code == 502


def test_two_simultaneous_picker_requests_run_gh_once(api, monkeypatch):
    client, _, _, ghcfg, _ = api
    # No cache: only the shared in-flight listing can make this one gh run.
    monkeypatch.setattr(github_api, "CACHE_SECONDS", 0.0)
    with cf.ThreadPoolExecutor(3) as pool:
        rs = list(
            pool.map(lambda _: client.get("/api/github/repos", headers=H), range(3))
        )
    assert all(r.status_code == 200 for r in rs)
    assert len([c for c in calls(ghcfg) if c.startswith("api user/orgs")]) == 1


def test_github_unset_is_409_with_a_fix(tmp_path, monkeypatch):
    config, _ = world(tmp_path, monkeypatch)
    config.settings.gh_config_dir = None
    manager = RunManager(
        Core(connect(tmp_path / "sb.db")), config, {"claude": FakeRuntime()}
    )
    app = FastAPI()
    app.include_router(api_router(manager, github=github_auth(config)), prefix="/api")
    c = TestClient(app)
    r = c.get("/api/github/repos", headers=H)
    assert r.status_code == 409 and "fix:" in r.json()["detail"]
    assert c.post("/api/repos", headers=H, json={"slug": "octo/app"}).status_code == 409
    assert not any(config.settings.repos_root.iterdir())


def test_routes_need_the_tailscale_login(api):
    client, *_ = api
    assert client.get("/api/github/repos").status_code == 403
    assert client.post("/api/repos", json={"slug": "octo/app"}).status_code == 403
    assert client.get("/api/repos/app/add-status").status_code == 403


# --- POST /api/repos -----------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"slug": "../x"},
        {"slug": "a/b;c"},
        {"slug": "-x/y"},
        {"slug": "octo/.."},
        {"slug": "octo/app", "alias": "a b"},
        {"slug": "octo/app", "alias": "../up"},
        {"slug": "octo/app", "default_branch": "x..y"},
        {"slug": "octo/app", "extra": 1},
        {"slug": "x" * 5000},
    ],
)
def test_post_validates_before_starting_anything(api, body):
    client, config, _, ghcfg, cfg = api
    before = (cfg / "repos.yaml").read_bytes()
    r = client.post("/api/repos", headers=H, json=body)
    assert r.status_code == 422, r.text
    assert len(r.text) < 2000  # the trimmed handler: no echo of a huge input
    assert not any(config.settings.repos_root.iterdir())
    assert (cfg / "repos.yaml").read_bytes() == before
    assert calls(ghcfg) == []


def test_post_clones_in_the_background_and_reports_through_events(api):
    client, _, core, _, cfg = api
    r = client.post("/api/repos", headers=H, json={"slug": "octo/app"})
    assert r.status_code == 202 and r.json() == {"status": "accepted", "alias": "app"}
    s = wait_state(client, "app")
    assert s == {"alias": "app", "state": "added", "reason": None, "root_steps": []}
    assert "app" in [x["alias"] for x in client.get("/api/repos", headers=H).json()]
    assert (
        yaml.safe_load((cfg / "repos.yaml").read_text())["repos"][0]["alias"] == "app"
    )
    kinds = [e["kind"] for e in core.events_for("repo", "app")]
    assert kinds == ["repo.add_requested", "repo.clone_started", "repo.added"]
    # Registered now: the picker says so, and adding it again is a 409.
    picked = client.get("/api/github/repos", headers=H).json()["repos"]
    assert {x["slug"]: x["alias"] for x in picked}["octo/app"] == "app"
    again = client.post("/api/repos", headers=H, json={"slug": "octo/app"})
    assert again.status_code == 409 and "already registered" in again.json()["detail"]


def test_two_simultaneous_posts_one_wins(api):
    client, _, core, _, _ = api
    with cf.ThreadPoolExecutor(2) as pool:
        rs = list(
            pool.map(
                lambda _: client.post(
                    "/api/repos", headers=H, json={"slug": "octo/app"}
                ),
                range(2),
            )
        )
    assert sorted(r.status_code for r in rs) == [202, 409]
    assert wait_state(client, "app")["state"] == "added"
    kinds = [e["kind"] for e in core.events_for("repo", "app")]
    assert kinds.count("repo.clone_started") == 1


def test_same_repo_under_another_alias_while_in_flight_is_409(api):
    client, *_ = api
    a = client.post("/api/repos", headers=H, json={"slug": "octo/app"})
    b = client.post("/api/repos", headers=H, json={"slug": "octo/app", "alias": "app2"})
    assert a.status_code == 202
    assert b.status_code == 409 and "already being added" in b.json()["detail"]
    wait_state(client, "app")


def test_failed_clone_reports_the_reason_and_leaves_the_registry(api):
    client, config, _, _, cfg = api
    before = (cfg / "repos.yaml").read_bytes()
    assert (
        client.post("/api/repos", headers=H, json={"slug": "octo/missing"}).status_code
        == 202
    )
    s = wait_state(client, "missing")
    assert s["state"] == "failed" and "clone failed" in s["reason"]
    assert (cfg / "repos.yaml").read_bytes() == before
    assert "missing" not in [r.alias for r in config.repos]
    assert not (config.settings.repos_root / "missing").exists()


def test_a_failure_inside_the_lock_is_recorded_once(api, monkeypatch):
    client, _, core, _, _ = api
    from switchboard.core import repo_registry

    real = repo_registry._preflight
    seen = []

    # 041, a deliberate change: _preflight takes add_repo's keys too
    def second_fails(config, alias, **keys):
        seen.append(alias)
        if len(seen) >= 3:  # preflight(), add_repo before the lock, then in it
            raise repo_registry.RepoError("repos_root vanished")
        return real(config, alias, **keys)

    monkeypatch.setattr(repo_registry, "_preflight", second_fails)
    assert (
        client.post("/api/repos", headers=H, json={"slug": "octo/app"}).status_code
        == 202
    )
    s = wait_state(client, "app")
    assert s == {
        "alias": "app",
        "state": "failed",
        "reason": "repos_root vanished",
        "root_steps": [],
    }
    kinds = [e["kind"] for e in core.events_for("repo", "app")]
    assert kinds == ["repo.add_requested", "repo.add_failed"]


def test_a_retry_after_a_failure_reads_cloning_not_failed(api, monkeypatch):
    client, _, core, _, _ = api
    core.record_event("repo", "app", "repo.add_failed", slug="octo/app", reason="old")
    gate = {"open": False}
    from switchboard.core import repo_registry

    real_add = repo_registry.add_repo

    async def slow_add(*a, **k):
        import asyncio

        while not gate["open"]:
            await asyncio.sleep(0.02)
        return await real_add(*a, **k)

    monkeypatch.setattr(github_api, "add_repo", slow_add)
    assert (
        client.post("/api/repos", headers=H, json={"slug": "octo/app"}).status_code
        == 202
    )
    assert (
        client.get("/api/repos/app/add-status", headers=H).json()["state"] == "cloning"
    )
    gate["open"] = True
    assert wait_state(client, "app")["state"] == "added"


def test_status_of_unknown_and_hand_registered_aliases(api, tmp_path):
    client, config, *_ = api
    s = client.get("/api/repos/nothing/add-status", headers=H).json()
    assert s == {
        "alias": "nothing",
        "state": "unknown",
        "reason": None,
        "root_steps": [],
    }
    from switchboard.config import RepoConfig

    config.repos.append(RepoConfig(alias="byhand", path=tmp_path / "byhand"))
    assert (
        client.get("/api/repos/byhand/add-status", headers=H).json()["state"] == "added"
    )


def test_repos_root_unset_is_422(api):
    client, config, *_ = api
    config.settings.repos_root = None
    r = client.post("/api/repos", headers=H, json={"slug": "octo/app"})
    # M3c Task 10 fixes: the app handler's list shape.
    assert r.status_code == 422 and "repos_root" in r.json()["detail"][0]["msg"]


def test_cross_site_post_is_refused(api):
    client, config, *_ = api
    r = client.post(
        "/api/repos",
        headers={**H, "Origin": "https://evil.example"},
        json={"slug": "octo/app"},
    )
    assert r.status_code == 403
    r = client.post(
        "/api/repos",
        headers={**H, "Sec-Fetch-Site": "cross-site"},
        json={"slug": "octo/app"},
    )
    assert r.status_code == 403
    assert not any(config.settings.repos_root.iterdir())


# --- the real app: build() wires the monitor, GitHub and the 422 handler ------


def test_the_built_app_serves_all_of_it(tmp_path, monkeypatch):
    from switchboard import app as app_module
    from switchboard.core.account_state import ProbeResult
    from tests.test_health_monitor import FakeProber

    gh, ghcfg = make_gh(tmp_path)
    accounts = {
        "accounts": [
            {
                "alias": "claude-a",
                "provider": "claude",
                "config_dir": str(tmp_path / "ca"),
            }
        ]
    }
    config, cfg = world(
        tmp_path,
        monkeypatch,
        gh_cli=str(gh),
        gh_config_dir=str(ghcfg),
        _accounts=accounts,
    )
    prober = FakeProber({"claude-a": ProbeResult("auth", "not logged in")})
    app, _ = app_module.build(
        config, runtimes={"claude": FakeRuntime()}, prober=prober, environ={}
    )
    with TestClient(app) as client:
        a = client.post("/api/accounts/claude-a/check", headers=H)
        assert a.status_code == 200 and a.json()["status"] == "needs login"
        picked = client.get("/api/github/repos", headers=H)
        assert [x["slug"] for x in picked.json()["repos"]][:2] == [
            "acme/api",
            "octo/app",
        ]
        bad = client.post(
            "/api/repos", headers=H, json={"slug": "octo/app", "x": "y" * 9000}
        )
        assert bad.status_code == 422 and len(bad.text) < 2000  # trimmed handler
        assert (
            client.post("/api/repos", headers=H, json={"slug": "octo/app"}).status_code
            == 202
        )
        assert wait_state(client, "app")["state"] == "added"
        assert "app" in [r["alias"] for r in client.get("/api/repos", headers=H).json()]
    assert (
        yaml.safe_load((cfg / "repos.yaml").read_text())["repos"][0]["alias"] == "app"
    )
