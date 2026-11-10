"""052 Task 4: GET /api/crew and POST /api/crew/{action}.

Ways it can fail: crew off still calls crew or shows controls; crew down is
a 500 (reads must fail open); a control is recorded as anyone but the
operator via the web; stop-all does not interrupt; a cross-site POST acts."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.web.api import api_router
from tests.crew_fixtures import fake_crew
from tests.test_stream import H

TS = "2026-11-03T20:00:00+00:00"


@pytest.fixture
def fake(tmp_path):
    return fake_crew(tmp_path / "crew")


def client_for(manager) -> TestClient:
    app = FastAPI()
    app.include_router(api_router(manager), prefix="/api")
    return TestClient(app)


@pytest.fixture
def world(request, config, fake):
    config.settings.crew = fake.settings
    h = request.getfixturevalue("harness")
    return client_for(h.manager), h


def test_off_is_enabled_false_and_409(harness, fake):
    client = client_for(harness.manager)
    assert client.get("/api/crew", headers=H).json() == {
        "enabled": False, "available": False, "error": None, "drain": None,
        "stop_all": None, "captain": [], "note": None,
    }  # fmt: skip
    assert client.post("/api/crew/drain", json={}, headers=H).status_code == 409
    assert fake.calls() == []


def test_view_flags_and_captain(world, fake):
    client, _ = world
    item = {"number": 45, "repo": "o/r", "reason": "migration: m.py"}
    fake.set(drain={"by": "saksijas", "at": TS, "reason": "night"}, captain=[item])
    got = client.get("/api/crew", headers=H).json()
    assert got["enabled"] and got["available"]
    assert got["drain"] == {"by": "saksijas", "at": TS, "reason": "night"}
    assert got["stop_all"] is None
    assert got["captain"] == [
        {"position": 1, "number": 45, "repo": "o/r", "reason": "migration: m.py"}
    ]


def test_crew_down_fails_open(world, fake):
    client, _ = world
    fake.set(broken=True)
    r = client.get("/api/crew", headers=H)
    assert r.status_code == 200
    assert r.json()["available"] is False and "exit 1" in r.json()["error"]
    r = client.post("/api/crew/drain", json={}, headers=H)
    assert r.status_code == 503 and "crew unavailable" in r.json()["detail"]


async def test_controls_as_the_operator(world, fake):
    client, h = world
    run = await h.manager.start_task(h.core.create_task("T", "app").id)
    r = client.post("/api/crew/drain", json={"reason": "night"}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["drain"]["reason"] == "night"
    assert r.json()["note"] == "drain is on: no new claims"
    client.post("/api/crew/undrain", headers=H)
    r = client.post("/api/crew/stop-all", headers=H)
    assert r.json()["stop_all"] is not None
    assert h.fake.interrupted == [run.id]
    r = client.post("/api/crew/stop-all-off", headers=H)
    assert r.json()["stop_all"] is None
    ev = h.core.events_for("crew", "fleet")
    assert {(e["by"], e["via"]) for e in ev} == {("operator", "web")}
    assert client.post("/api/crew/merge", headers=H).status_code == 404


def test_cross_site_post_refused(world, fake):
    client, _ = world
    r = client.post("/api/crew/drain", headers={**H, "Origin": "https://evil.example"})
    assert r.status_code == 403
    assert fake.state.get("drain") is None
