"""052 Task 7, the E2E world (spec 2026-11-03-052 Tests): Switchboard runs
under crew, on the real daemon (ComposeWorld), with the fake crew binary
(tests/fakes/fake_crew.py) as `crew.bin` and a temp CREW_HOME. Never the
real crew or ~/.crew.

Failure modes, written before the code (AGENTS.md):
1. under drain a composed task still spawns an agent (or records one);
2. stop-all leaves a live run's turn going;
3. an agent's stop reaches crew without its reason code (or not at all);
4. crew's WIP cap refusal reaches the orchestrator as a crash, not text;
5. with crew disabled anything calls crew or anything changes.
"""

import json

import pytest

from tests.crew_fixtures import fake_crew
from tests.e2e.compose_harness import ComposeWorld
from tests.e2e.m4_harness import write_world_artifact

ARTIFACT = "crew"
TS = "2026-11-03T20:00:00+00:00"


@pytest.fixture
def fake(tmp_path):
    return fake_crew(tmp_path / "crew")


@pytest.fixture
def w(tmp_path, monkeypatch, fake):
    world = ComposeWorld(tmp_path, monkeypatch)
    world.edit_settings(crew=fake.config)
    world.start()
    yield world
    world.stop()


def stop_codes(w):
    rows = w.rows("SELECT run_id, stop_code FROM crew_sessions ORDER BY joined_at")
    return [r["stop_code"] for r in rows]


def test_crew_world(w, fake):
    t = w.open_composed("Add login", "Add login, tested")
    accounts = [a.alias for a in w.config.accounts if a.provider == "claude"]

    # 1 drain blocks a compose spawn: plain text, no agent
    fake.set(drain={"by": "saksijas", "at": TS, "reason": "night"})
    got = w.spawn_raw(t, "build", "claude")
    assert got["is_error"], got
    assert got["result"].startswith("no agent spawned: drain is on (by saksijas")
    assert w.rows("SELECT * FROM compose_agents WHERE task_id = ?", t) == []
    w.record("1 drain blocks a spawn", result=got["result"])

    # 2 undrained, two agents start, each joined as its own crew session
    fake.set(drain=None)
    a1 = w.spawn(t, "build", "claude")
    a2 = w.spawn(t, "review", "claude")
    runs = [w.agent(a).run_id for a in (a1, a2)]
    joins = [c["argv"] for c in fake.calls() if c["argv"][0] == "join"]
    roles = [j[j.index("--role") + 1] for j in joins]
    assert roles == ["builder", "reviewer"]
    assert len(w.rows("SELECT * FROM crew_sessions WHERE stopped_at IS NULL")) == 2
    w.record("2 two agents joined crew", roles=roles)

    # 3 stop-all (the operator's own message) interrupts every live run
    got = w.brain_user_wake("stop everything now", [("crew_stop_all", {})])
    assert not got["is_error"], got
    assert w.interrupted_runs() == {a1, a2}
    w.record("3 stop-all interrupts", interrupted=sorted(w.interrupted_runs()))
    fake.set(stop_all=None)
    w.call(w.manager.crew_tick)

    # 4 a stop records its reason code (the orchestrator stops an agent)
    got = w.tool_call("stop_agent", {"agent_id": a2})
    assert not got["is_error"], got
    w.settle()
    assert fake.stops()[-1]["reason"] == "manual"
    row = w.rows("SELECT * FROM crew_sessions WHERE run_id = ?", runs[1])[0]
    assert row["stop_code"] == "manual"
    w.record("4 a stop carries its code", code=row["stop_code"])

    # 5 the WIP cap refusal reaches the orchestrator as text
    lane = [{"id": f"builder-x{n}", "role": "builder", "account": a, "wip": 2}
            for n, a in enumerate(accounts)]  # fmt: skip
    fake.set(sessions=fake.state["sessions"] + lane)
    got = w.spawn_raw(t, "build", "claude")
    assert got["is_error"], got
    assert "WIP cap: 2 PRs waiting (builder on " in got["result"]
    assert "review or restack one" in got["result"]
    w.record("5 the WIP cap refusal is text", result=got["result"])

    # Home's view of it, through the API
    fake.set(captain=[{"number": 45, "repo": "octo/app", "reason": "migration: m.py"}])
    view = w.api("GET", "/api/crew").json()
    assert view["available"] and view["captain"][0]["number"] == 45
    w.record("6 the captain queue on Home", captain=view["captain"])
    write_world_artifact(w, ARTIFACT, "crew_on")


def test_crew_disabled_changes_nothing(tmp_path, monkeypatch, fake):
    w = ComposeWorld(tmp_path, monkeypatch)
    w.start()
    try:
        assert w.manager.crew is None
        t = w.open_composed("Add login", "Add login, tested")
        a = w.spawn(t, "build", "claude")
        assert w.agent(a).run_id is not None
        got = w.brain_user_wake("drain the fleet", [("crew_drain", {})])
        assert got["is_error"] and "crew is off" in got["result"]
        assert w.api("GET", "/api/crew").json()["enabled"] is False
        w.call(w.manager.crew_tick)
        assert fake.calls() == []
        assert w.rows("SELECT * FROM crew_sessions") == []
        w.record("crew off: nothing calls crew", agent_running=True)
        write_world_artifact(w, ARTIFACT, "crew_off")
    finally:
        w.stop()


def test_artifact_is_json():
    from tests.e2e.m4_harness import ARTIFACTS

    data = json.loads((ARTIFACTS / f"{ARTIFACT}.e2e.json").read_text())
    assert set(data["worlds"]) == {"crew_on", "crew_off"}
