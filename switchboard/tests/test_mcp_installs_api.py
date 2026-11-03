"""049 Task 6: /api/mcp-installs.

Failure modes, written before the code:
1. a stored value comes back through the list or an answer;
2. a key the server did not declare is stored;
3. approve works on a row that is not ready (no 409);
4. the routes are mounted without the login or the same-origin guard.
"""

import time

import pytest
from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.core import mcp_installs as mi
from switchboard.core import mcp_pins
from switchboard.core.mcp_install_draft import Draft
from switchboard.core.mcp_pins import ServerDef
from switchboard.runtimes.fake import FakeRuntime

H = {"Tailscale-User-Login": "me@example.com"}
SECRET = "sk-live-abcdef123"


@pytest.fixture
def api(config, tmp_path):
    app, manager = build(config, runtimes={"claude": FakeRuntime()})
    installer = manager.mcp_installer

    async def prober(d):
        return [
            {"name": "search", "read_only": True},
            {"name": "write", "read_only": False},
        ]

    installer._prober = prober
    installer._roots = (tmp_path / "worktrees",)
    with TestClient(app) as client:
        yield client, installer


def draft(installer, name="sentry"):
    d = ServerDef(
        name,
        "http",
        None,
        (),
        "https://mcp.sentry.dev/mcp",
        {},
        None,
        {"Authorization": ""},
    )
    return installer.start(
        Draft(name, "@orchestrator", mcp_pins.canonical(d), None, False), "m1"
    )


def wait_state(client, install_id, state):
    for _ in range(200):
        rows = client.get("/api/mcp-installs?state=all", headers=H).json()["installs"]
        row = next(r for r in rows if r["id"] == install_id)
        if row["state"] == state:
            return row
        time.sleep(0.01)
    raise AssertionError(row)


def test_list_has_no_values(api):
    client, installer = api
    row = draft(installer)
    r = client.post(f"/api/mcp-installs/{row.id}/secrets", headers=H,
                    json={"values": {"Authorization": f"Bearer {SECRET}"}})  # fmt: skip
    assert r.status_code == 200, r.text
    assert SECRET not in r.text
    got = wait_state(client, row.id, "ready")
    assert got["filled_keys"] == ["Authorization"] and got["header_keys"] == [
        "Authorization"
    ]
    assert got["tools"] == [
        {"name": "search", "read_only": True},
        {"name": "write", "read_only": False},
    ]
    assert (
        got["scope_label"] == "the orchestrator"
        and got["url"] == "https://mcp.sentry.dev/mcp"
    )
    listed = client.get("/api/mcp-installs", headers=H)
    assert SECRET not in listed.text and [
        x["id"] for x in listed.json()["installs"]
    ] == [row.id]
    r = client.post(f"/api/mcp-installs/{row.id}/approve", headers=H)
    assert (
        r.status_code == 200 and r.json()["state"] == "active" and SECRET not in r.text
    )
    assert client.get("/api/mcp-installs", headers=H).json()["installs"] == []
    active = client.get("/api/mcp-installs?state=active", headers=H).json()["installs"]
    assert [x["name"] for x in active] == ["sentry"]


def test_secrets_unknown_key_400(api):
    client, installer = api
    row = draft(installer)
    r = client.post(
        f"/api/mcp-installs/{row.id}/secrets",
        headers=H,
        json={"values": {"OTHER": "x"}},
    )
    assert r.status_code == 400 and "not a key" in r.text
    r = client.post(
        f"/api/mcp-installs/{row.id}/secrets",
        headers=H,
        json={"values": {"Authorization": "a\nb"}},
    )
    assert r.status_code == 400
    assert mi.read_secrets(installer.config, row.id) == {}
    assert (
        client.post(
            "/api/mcp-installs/mi_000/secrets", headers=H, json={"values": {"a": "b"}}
        ).status_code
        == 404
    )


def test_approve_409_when_not_ready(api):
    client, installer = api
    row = draft(installer)
    r = client.post(f"/api/mcp-installs/{row.id}/approve", headers=H)
    assert r.status_code == 409
    assert (
        client.post(f"/api/mcp-installs/{row.id}/deny", headers=H).json()["state"]
        == "denied"
    )
    assert (
        client.post(f"/api/mcp-installs/{row.id}/retry", headers=H).status_code == 409
    )
    assert client.post("/api/mcp-installs/mi_000/approve", headers=H).status_code == 404
    other = draft(installer, "two")
    assert (
        client.post(f"/api/mcp-installs/{other.id}/discard", headers=H).json()["state"]
        == "discarded"
    )


def test_routes_need_login_and_same_origin(api):
    client, installer = api
    row = draft(installer)
    assert client.get("/api/mcp-installs").status_code == 403
    assert (
        client.get(
            "/api/mcp-installs", headers={"Tailscale-User-Login": "x@y"}
        ).status_code
        == 403
    )
    cross = {**H, "Sec-Fetch-Site": "cross-site"}
    for action in ("approve", "deny", "retry", "discard"):
        assert (
            client.post(
                f"/api/mcp-installs/{row.id}/{action}", headers=cross
            ).status_code
            == 403
        )
    r = client.post(
        f"/api/mcp-installs/{row.id}/secrets",
        headers=cross,
        json={"values": {"Authorization": "x"}},
    )
    assert r.status_code == 403
    assert mi.get(installer.core, row.id).state == "needs_secrets"
