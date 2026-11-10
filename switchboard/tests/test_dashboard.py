"""Serving the built dashboard on the daemon's origin.

Failure modes pinned here:
1. The app shell or a build file is served without the Tailscale header (the
   one lock: no sign-in, user decision), or a build file is refused with it
   (the PWA manifest and scripts must load for install to work).
2. Path traversal or a symlink in dist serves files outside it.
3. A missing script is answered with index.html (the browser runs HTML as
   JavaScript and the page dies with a syntax error) instead of a 404.
4. Unhashed files (index.html, sw.js) are cached for a year, so updates never
   reach the phone; hashed assets are not cached at all.
5. `/` keeps showing the M1 inbox after the dashboard is built, or the M1
   pages disappear (the phone fallback).
6. (075 Task 2) The build id file (version.json) is cached or answered with
   the shell, so an open page never learns that a newer build is deployed.
"""

import pytest
from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.runtimes.fake import FakeRuntime

H = {"Tailscale-User-Login": "me@example.com"}


@pytest.fixture
def dist(tmp_path):
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("<!doctype html><title>shell</title>")
    (root / "assets" / "index-abc123.js").write_text("console.log(1)")
    (root / "sw.js").write_text("self.addEventListener('fetch', () => {})")
    (root / "manifest.webmanifest").write_text("{}")
    (root / "version.json").write_text('{"build": "b1"}\n')  # 075 Task 2
    (tmp_path / "secret.txt").write_text("database password")
    (root / "leak.txt").symlink_to(tmp_path / "secret.txt")
    return root


def app_with(config, dist):
    config.settings.dashboard_dir = dist
    return build(config, runtimes={"claude": FakeRuntime()}, environ={})


def test_shell_and_build_files_need_the_tailscale_header(config, dist):
    app, manager = app_with(config, dist)
    client = TestClient(app)
    for path in ("/app/", "/app/runs/r_1?tab=files", "/app/questions/q_1"):
        page = client.get(path, headers=H)
        assert page.status_code == 200, path
        assert "<title>shell</title>" in page.text
        assert page.headers["cache-control"] == "no-cache"
        assert client.get(path).status_code == 403, path
        wrong = {"Tailscale-User-Login": "other@example.com"}
        assert client.get(path, headers=wrong).status_code == 403, path
    for path in ("/app/assets/index-abc123.js", "/app/manifest.webmanifest",
                 "/app/sw.js"):  # fmt: skip
        assert client.get(path, headers=H).status_code == 200, path
        assert client.get(path).status_code == 403, path
    assert client.get("/app", follow_redirects=False).status_code == 403
    manager.core.conn.close()


def test_files_outside_dist_and_missing_files_are_404(config, dist):
    app, manager = app_with(config, dist)
    client = TestClient(app)
    for path in ("/app/leak.txt", "/app/%2e%2e/secret.txt",
                 "/app/assets/%2e%2e/%2e%2e/secret.txt", "/app/assets/missing.js",
                 "/app/favicon.ico", "/app/%00", "/app/assets/%00.js",
                 "/app/runs/%00x"):  # fmt: skip
        r = client.get(path, headers=H)
        assert r.status_code == 404, path
        assert "database password" not in r.text
    manager.core.conn.close()


def test_api_docs_are_not_served(config, dist):
    # The schema is exported offline (switchboard openapi); the daemon does
    # not publish it or the interactive docs, with or without the header.
    app, manager = app_with(config, dist)
    client = TestClient(app)
    for path in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
        assert client.get(path).status_code == 404, path
        assert client.get(path, headers=H).status_code == 404, path
    assert "/api/overview" in app.openapi()["paths"]
    manager.core.conn.close()


def test_cache_headers(config, dist):
    app, manager = app_with(config, dist)
    client = TestClient(app)
    asset = client.get("/app/assets/index-abc123.js", headers=H)
    assert asset.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert client.get("/app/sw.js", headers=H).headers["cache-control"] == "no-cache"
    # 075 Task 2: the open page reads the deployed build's id every time
    version = client.get("/app/version.json", headers=H)
    assert version.headers["cache-control"] == "no-cache"
    assert version.json() == {"build": "b1"}
    assert client.get("/app/version.json").status_code == 403
    # end 075 Task 2
    bare = client.get("/app", headers=H, follow_redirects=False)
    assert bare.status_code == 308 and bare.headers["location"] == "/app/"
    manager.core.conn.close()


def test_root_opens_the_dashboard_and_m1_pages_stay(config, dist):
    app, manager = app_with(config, dist)
    client = TestClient(app)
    root = client.get("/", headers=H, follow_redirects=False)
    assert root.status_code == 303 and root.headers["location"] == "/app/"
    inbox = client.get("/inbox", headers=H)
    assert inbox.status_code == 200 and "Waiting on you" in inbox.text
    assert app.state.dashboard is True
    manager.core.conn.close()


def test_without_a_build_root_is_the_m1_inbox(config, tmp_path):
    app, manager = app_with(config, tmp_path / "missing")
    client = TestClient(app)
    root = client.get("/", headers=H)
    assert root.status_code == 200 and "Waiting on you" in root.text
    assert client.get("/inbox", headers=H).status_code == 200
    assert client.get("/app/", headers=H).status_code == 404
    assert app.state.dashboard is False
    manager.core.conn.close()
