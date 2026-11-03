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

052 v1.1 (crew#6, `--json`), also before the code:
6. a stop-all from the operator's shell (crew's stop-all file) is not
   noticed, or one episode interrupts twice (the watcher and the tick);
7. a PR Core opens is not marked ready in crew, or a PR on the captain list
   does not reach crew's captain queue (and Home).
"""

import json

import pytest

from tests.crew_fixtures import fake_crew
from tests.e2e.compose_harness import ComposeWorld, publish_pr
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


def interrupts(w):
    return sum(len(getattr(rt, "interrupted", [])) for rt in w.runtimes.values())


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
    assert got["result"] == "no agent spawned: drain is on: nothing new starts"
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
    n = interrupts(w)
    w.settle()
    w.call(w.manager.crew_tick)  # the watcher and the tick see the same episode
    assert interrupts(w) == n
    w.record("3 stop-all interrupts", interrupted=sorted(w.interrupted_runs()))
    fake.set(stop_all=None)
    w.call(w.manager.crew_tick)

    # 3b stop-all from the operator's shell: crew writes its stop-all file,
    # and the daemon's watcher (or the tick) interrupts the live runs again
    n = interrupts(w)
    fake.set(
        stop_all={"by": "saksijas", "at": "2026-11-03T21:00:00+00:00", "reason": ""}
    )
    w.wait(lambda: interrupts(w) == n + 2, "the stop-all file interrupt", 5)
    w.settle()
    assert interrupts(w) == n + 2  # once per run for the new episode
    w.record("3b stop-all from the shell interrupts", interrupts=interrupts(w) - n)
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
    assert "WIP cap: 2 PRs waiting in lane builder@" in got["result"]
    assert "review or restack one" in got["result"]
    checks = [c["argv"] for c in fake.calls() if c["argv"][0] == "check"]
    assert checks[-1][1:3] == ["--role", "builder"]  # crew counted the lane
    w.record("5 the WIP cap refusal is text", result=got["result"])
    fake.set(sessions=[x for x in fake.state["sessions"] if x not in lane])

    # 6 the PR Core opens: ready in crew (linked to the lane, no issue) and,
    # on crew's captain list, queued for the captain
    fake.set(captain_rules={"*": ["captain glob app/**: app/login.py"]})
    pr = publish_pr(w, t)
    ready = [c for c in fake.calls() if c["argv"][0] == "ready"]
    assert ready and ready[-1]["argv"][1] == str(pr["number"])
    queued = [q for q in fake.state["captain"] if q["number"] == pr["number"]]
    assert queued and queued[0]["reason"] == "captain glob app/**: app/login.py"
    w.record("6 the PR is ready in crew and queued for the captain",
             number=pr["number"], reason=queued[0]["reason"])  # fmt: skip

    # Home's view of it, through the API
    view = w.api("GET", "/api/crew").json()
    assert view["available"] and view["captain"][-1]["number"] == pr["number"]
    w.record("7 the captain queue on Home", captain=view["captain"])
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
