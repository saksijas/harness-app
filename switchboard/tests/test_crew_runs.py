"""052 Task 3: RunManager under crew (the fake crew; FakeRuntime workers).

Ways it can fail, written before the code:
1. a run starts without a crew session, or with the wrong role or account;
2. a refused start leaves a run, a claimed worktree or a parked task behind;
3. a start that joined crew and then aborts leaves a live session (WIP);
4. drain parks queued tasks (it must hold them, untouched);
5. a stop or failure is not reported with its code;
6. under stop-all a compose wake's message restarts an interrupted run;
7. a helper request under drain starts a child;
8. with crew off anything calls crew.
"""

import pytest

from switchboard.core.crew_link import CrewRefused, StopAllOn
from tests.crew_fixtures import fake_crew

TS = "2026-11-03T20:00:00+00:00"


@pytest.fixture
def fake(tmp_path):
    return fake_crew(tmp_path / "crew")


@pytest.fixture
def h(request, config, fake):
    config.settings.crew = fake.settings
    return request.getfixturevalue("harness")


def sessions(h):
    return h.core.conn.execute("SELECT * FROM crew_sessions").fetchall()


async def test_start_joins_with_role_and_account(h, fake):
    task = h.core.create_task("T", "app")
    run = await h.manager.start_task(task.id)
    assert run is not None and run.status == "running"
    join = next(c["argv"] for c in fake.calls() if c["argv"][0] == "join")
    assert join[join.index("--role") + 1] == "builder"
    assert join[join.index("--account") + 1] == run.account
    rows = sessions(h)
    assert [(r["run_id"], r["role"], r["account"]) for r in rows] == [
        (run.id, "builder", run.account)
    ]
    # no issue: no claim
    assert not [c for c in fake.calls() if c["argv"][0] == "claim"]


async def test_issue_task_claims_on_the_run_branch(h, fake):
    task = h.core.create_task("T", "app")
    h.core.conn.execute(
        "UPDATE tasks SET github_issue = 'octo/app#12' WHERE id = ?", (task.id,)
    )
    run = await h.manager.start_task(task.id)
    claim = next(c["argv"] for c in fake.calls() if c["argv"][0] == "claim")
    assert claim == [
        "claim",
        "12",
        "--repo",
        "octo/app",
        "--branch",
        run.branch,
        "--json",
    ]


async def test_refused_start_leaves_nothing(h, fake):
    fake.set(drain={"by": "saksijas", "at": TS, "reason": "night"})
    task = h.core.create_task("T", "app")
    with pytest.raises(CrewRefused, match=r"drain is on: nothing new starts"):
        await h.manager.start_task(task.id)
    assert h.core.list_runs(task_id=task.id) == []
    assert h.core.held_reservation(task.id) is None
    assert sessions(h) == []
    assert not [c for c in fake.calls() if c["argv"][0] == "join"]


async def test_wip_refusal_names_the_lane(h, fake):
    task = h.core.create_task("T", "app")
    fake.set(sessions=[
        {"id": "builder-a", "role": "builder", "account": "claude-a", "wip": 2},
        {"id": "builder-b", "role": "builder", "account": "claude-b", "wip": 2},
    ])  # fmt: skip
    with pytest.raises(
        CrewRefused, match="WIP cap: 2 PRs waiting in lane builder@claude-"
    ):
        await h.manager.start_task(task.id)
    check = [c["argv"] for c in fake.calls() if c["argv"][0] == "check"][-1]
    assert check[:2] == ["check", "--role"]  # crew counts the lane (v1.1)


async def test_aborted_start_stops_session(h, fake, monkeypatch):
    def broken(*a, **kw):
        raise RuntimeError("disk full")

    monkeypatch.setattr(h.core, "create_run", broken)
    task = h.core.create_task("T", "app")
    with pytest.raises(RuntimeError, match="disk full"):
        await h.manager.start_task(task.id)
    assert fake.stops() == [
        {"session": "builder-000001", "reason": "error:start aborted", "note": None}
    ]


async def test_drain_holds_the_queue(h, fake):
    fake.set(drain={"by": "saksijas", "at": TS, "reason": ""})
    task = h.core.create_task("T", "app", queued=True)
    assert await h.manager.pump_queue() == []
    assert h.core.get_task(task.id).status == "queued"
    kinds = [e["kind"] for e in h.core.events_for("task", task.id)]
    assert "task.start_failed" not in kinds
    fake.set(drain=None)
    started = await h.manager.pump_queue()
    assert [r.task_id for r in started] == [task.id]


async def test_stop_and_failure_send_their_codes(h, fake):
    run1 = await h.manager.start_task(h.core.create_task("A", "app").id)
    await h.manager.stop(run1.id, by="operator")
    run2 = await h.manager.start_task(h.core.create_task("B", "app").id)
    await h.manager.failed(run2.id, "crash", "the CLI died")
    assert [s["reason"] for s in fake.stops()] == ["manual", "error:crash"]
    codes = {r["run_id"]: r["stop_code"] for r in sessions(h)}
    assert codes == {run1.id: "manual", run2.id: "error:crash"}


async def test_stop_all_refuses_messages_not_the_operators(h, fake):
    run = await h.manager.start_task(h.core.create_task("T", "app").id)
    await h.manager.crew.control("stop_all", by="operator", via="web",
                                 manager=h.manager)  # fmt: skip
    assert h.fake.interrupted == [run.id]
    with pytest.raises(StopAllOn, match="stop-all is on"):
        await h.manager.send(run.id, "carry on", source="orchestrator")
    await h.manager.send(run.id, "a word from me", source="operator")
    await h.manager.crew.control("stop_all_off", by="operator", via="web")
    await h.manager.send(run.id, "carry on", source="orchestrator")


async def test_helper_request_under_drain(h, fake, monkeypatch):
    run = await h.manager.start_task(h.core.create_task("T", "app").id)
    monkeypatch.setattr(h.manager, "_helper_allowed", lambda r: True)
    fake.set(drain={"by": "saksijas", "at": TS, "reason": ""})
    got = await h.manager.request_agent(run.id, "test", "write a test for x")
    assert got.startswith("No helper started: drain is on")
    assert h.core.get_run(run.id).status == "running"


async def test_tick_sends_a_stop_written_elsewhere(h, fake):
    run = await h.manager.start_task(h.core.create_task("T", "app").id)
    # a path that writes the status itself (as stall_stop or a step close)
    h.core.set_run_status(run.id, "stopped", reason="step closed")
    assert fake.stops() == []
    await h.manager.crew_tick()
    assert fake.stops()[0]["reason"] == "done"


async def test_crew_off_calls_nothing(harness, fake):
    assert harness.manager.crew is None
    run = await harness.manager.start_task(harness.core.create_task("T", "app").id)
    await harness.manager.stop(run.id, by="operator")
    await harness.manager.crew_tick()
    assert fake.calls() == []
    n = harness.core.conn.execute("SELECT COUNT(*) FROM crew_sessions").fetchone()
    assert n[0] == 0
