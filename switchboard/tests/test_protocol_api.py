"""054 Task 5: GET /api/scorecard, GET /api/knobs, POST /api/knobs/{key}/pin.

Ways it can fail: the scorecard is not Core's (`scorecard.compute`); crew
off still pins or calls crew; a pin does not reach crew's bounds at once,
or crew down turns a pin into an error; a key that is not a knob (a
security setting) can be pinned; a cross-site POST acts."""

import pytest

from switchboard.core import gate, knobs
from tests.crew_fixtures import fake_crew
from tests.test_crew_api import client_for
from tests.test_stream import H

PR = "https://github.com/octo/app/pull/7"


@pytest.fixture
def fake(tmp_path):
    return fake_crew(tmp_path / "crew")


@pytest.fixture
def world(request, config, fake):
    config.settings.crew = fake.settings
    h = request.getfixturevalue("harness")
    return client_for(h.manager), h


def test_off(harness, fake):
    client = client_for(harness.manager)
    gate.record(harness.core, "G1", "pass", evidence_url=PR, by="operator", via="web")
    card = client.get("/api/scorecard", headers=H).json()
    assert card["enabled"] is False and (card["gate_passed"], card["gate_total"]) == (
        1,
        8,
    )
    assert card["fix_rounds"] is None and card["reported_day"] is None
    got = client.get("/api/knobs", headers=H).json()
    assert got["enabled"] is False
    assert {k["state"] for k in got["knobs"]} == {"crew off"}
    r = client.post(
        "/api/knobs/tasks.retry_limit/pin", json={"pinned": True}, headers=H
    )
    assert r.status_code == 409
    assert fake.calls() == []


def test_knobs_and_pin(world, fake):
    client, _ = world
    got = client.get("/api/knobs", headers=H).json()
    assert got["enabled"] is True
    retry = next(k for k in got["knobs"] if k["key"] == "tasks.retry_limit")
    assert (retry["default"], retry["effective"], retry["min"], retry["max"]) == (
        3,
        3,
        1,
        5,
    )
    assert retry["state"] == "not synced"
    r = client.post(
        "/api/knobs/tasks.retry_limit/pin", json={"pinned": True}, headers=H
    )
    assert r.status_code == 200, r.text
    retry = next(k for k in r.json()["knobs"] if k["key"] == "tasks.retry_limit")
    assert retry["pinned"] is True and retry["state"] == "pinned"
    assert retry["trial"] is None
    reg = fake.knobs()["switchboard.tasks.retry_limit"]
    assert (reg["min"], reg["max"]) == (1, 5)  # crew v1.2's pin: real bounds
    assert set(fake.pins()) == {"switchboard.tasks.retry_limit"}
    assert set(fake.knobs()) == {"switchboard.tasks.retry_limit"}  # only that knob
    assert client.post("/api/knobs/worker_user/pin", json={"pinned": True},
                       headers=H).status_code == 404  # fmt: skip
    choices = next(k for k in got["knobs"] if k["key"] == "pr_watch.judge_model")
    assert choices["choices"] == ["claude-haiku-5-5", "claude-sonnet-5-5"]


def test_knobs_show_crews_trial(world, fake):
    client, _ = world
    client.post("/api/knobs/tasks.retry_limit/pin", json={"pinned": False}, headers=H)
    fake.trial("switchboard.tasks.retry_limit", -1)
    client.post("/api/knobs/tasks.retry_limit/pin", json={"pinned": False}, headers=H)
    retry = next(k for k in client.get("/api/knobs", headers=H).json()["knobs"]
                 if k["key"] == "tasks.retry_limit")  # fmt: skip
    assert retry["state"] == "on trial" and retry["effective"] == 2
    t = retry["trial"]
    assert (t["outcome"], t["old_value"], t["new_value"]) == ("running", 3, 2)
    assert t["trial_until"] == "2026-11-04T23:00:00+00:00" and t["numbers"] is None


def test_pin_with_crew_down_is_saved_with_a_note(world, fake):
    client, h = world
    fake.set(unavailable=True)
    r = client.post(
        "/api/knobs/max_concurrent_runs/pin", json={"pinned": True}, headers=H
    )
    assert r.status_code == 200
    assert "next sync" in r.json()["note"]
    assert knobs.pinned(h.core, "max_concurrent_runs")


def test_cross_site_pin_is_refused(world):
    client, _ = world
    r = client.post("/api/knobs/tasks.retry_limit/pin", json={"pinned": True},
                    headers={**H, "Origin": "https://evil.example"})  # fmt: skip
    assert r.status_code == 403
