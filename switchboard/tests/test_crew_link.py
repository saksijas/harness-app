"""052 Task 2: core/crew_link.py, the policy over the adapter.

Ways it can fail, written before the code:
1. crew down reads as "all clear" at a gate (it must refuse, fail closed);
2. a stop that cannot be sent is lost (it must be retried by the sweep);
3. a run's stop gets the wrong code (050's by/reason, error_kind);
4. the lane's WIP is read per session (always 0) or counts other lanes;
5. stop-all from the operator's shell interrupts on every tick, or never;
6. a control fails silently.
"""

import pytest

from switchboard.core import crew_link
from switchboard.core.crew_link import CrewLink, reason_code
from tests.crew_fixtures import fake_crew

TS = "2026-11-03T20:00:00+00:00"


@pytest.fixture
def fake(tmp_path):
    return fake_crew(tmp_path / "crew")


@pytest.fixture
def link(harness, fake):
    return CrewLink(harness.core, fake.settings)


async def started(harness, title="T"):
    task = harness.core.create_task(title, "app")
    return await harness.manager.start_task(task.id)


@pytest.mark.parametrize(
    ("status", "data", "code"),
    [
        ("done", {"reason": "output accepted"}, "done"),
        ("stopped", {"by": "core", "reason": "rotate:context"}, "rotate:context"),
        ("failed", {"error_kind": "stalled"}, "stale"),
        ("stopped", {"error_kind": "stalled", "reason": "stalled"}, "stale"),
        ("failed", {"error_kind": "rate_limit"}, "limit"),
        ("stopped", {"by": "operator"}, "manual"),
        ("stopped", {"by": "orchestrator", "reason": "close"}, "manual"),
        ("stopped", {"by": "core", "reason": "close"}, "done"),
        ("stopped", {"by": "core"}, "done"),
        ("stopped", {"reason": "step closed"}, "done"),
        ("failed", {"error_kind": "crash"}, "error:crash"),
        ("failed", {"error_kind": "auth"}, "error:auth"),
        ("stopped", {"by": "core", "error_kind": "budget"}, "error:budget"),
        ("stopped", {"reason": "crash_restart"}, "error:crash_restart"),
        ("stopped", {"reason": "output rejected"}, "error:output rejected"),
        ("failed", {}, "error:failed"),
    ],
)
def test_reason_codes(status, data, code):
    assert reason_code(status, data)[0] == code


def test_roles():
    assert crew_link.role_of("build") == "builder"
    assert crew_link.role_of("read_only") == "reviewer"
    assert crew_link.role_of("review") == "reviewer"


async def test_gate_order_and_texts(fake, link):
    assert await link.refusal() is None
    fake.set(drain={"by": "saksijas", "at": TS, "reason": "night"})
    got = await link.check()
    assert got.text == f"drain is on (by saksijas at {TS}: night): nothing new starts"
    assert got.hold_all
    fake.set(stop_all={"by": "saksijas", "at": TS, "reason": ""})
    assert (await link.refusal()).startswith("stop-all is on (by saksijas at")
    assert link.stop_all_on


async def test_lane_wip_sums_live_sessions_of_the_lane(fake, link):
    sess = [
        {"id": "builder-1", "role": "builder", "account": "main", "wip": 1},
        {"id": "builder-2", "role": "builder", "account": "main", "wip": 1},
        {"id": "builder-3", "role": "builder", "account": "alt", "wip": 1},
        {"id": "reviewer-1", "role": "reviewer", "account": "main", "wip": 0},
        {"id": "builder-4", "role": "builder", "account": "main", "wip": 5,
         "state": "stopped"},
    ]  # fmt: skip
    fake.set(sessions=sess)
    got = await link.check("builder", "main")
    assert got.text == (
        "WIP cap: 2 PRs waiting (builder on main, cap 2): review or restack one"
    )
    assert not got.hold_all
    assert await link.refusal("builder", "alt") is None
    assert await link.refusal("reviewer", "main") is None


async def test_unavailable_fails_closed(fake, link):
    fake.set(broken=True)
    got = await link.check("builder", "main")
    assert got.hold_all
    assert got.text.startswith("crew unavailable (crew status failed (exit 1)")
    assert "nothing starts while crew.enabled is on" in got.text


async def test_join_records_and_stop_sends_the_code(harness, fake, link):
    run = await started(harness)
    task = harness.core.get_task(run.task_id)
    sid = await link.join_and_claim(task, "builder", "claude-a", run.branch, "o/app")
    link.record_join(run.id, sid, "builder", "claude-a")
    assert [r["session_id"] for r in link.live_rows()] == [sid]
    await harness.manager.stop(run.id, by="operator")
    assert await link.stopped(run.id) is True
    assert fake.stops() == [{"session": sid, "reason": "manual", "note": None}]
    row = link.row(run.id)
    assert row["stop_code"] == "manual" and row["stopped_at"]
    kinds = [e["kind"] for e in harness.core.events_for("run", run.id)]
    assert "crew.joined" in kinds and "crew.stopped" in kinds
    # once: a second call sends nothing
    assert await link.stopped(run.id) is False
    assert len(fake.stops()) == 1


async def test_issue_task_claims_with_the_branch(harness, fake, link):
    task = harness.core.create_task("T", "app")
    harness.core.conn.execute(
        "UPDATE tasks SET github_issue = 'octo/app#12' WHERE id = ?", (task.id,)
    )
    task = harness.core.get_task(task.id)
    sid = await link.join_and_claim(task, "builder", "claude-a", "sb/x", "octo/app")
    claim = next(c for c in fake.calls() if c["argv"][0] == "claim")
    assert claim["argv"] == ["claim", "12", "--repo", "octo/app", "--branch", "sb/x"]
    assert claim["session"] == sid
    # a refused claim stops the session it joined and says why
    fake.set(refuse={"claim": "#13 is claimed by session builder-9"})
    with pytest.raises(crew_link.CrewRefused) as got:
        await link.join_and_claim(task, "builder", "claude-a", "sb/x", "octo/app")
    assert "crew refused the claim of octo/app#12: #13 is claimed" in str(got.value)
    assert fake.stops()[-1]["reason"] == "off"


async def test_stop_retried_by_sweep(harness, fake, link):
    run = await started(harness)
    sid = await link.join_and_claim(
        harness.core.get_task(run.task_id), "builder", "claude-a", run.branch, None
    )
    link.record_join(run.id, sid, "builder", "claude-a")
    await harness.manager.failed(run.id, "crash", "the CLI died")
    fake.set(broken=True)
    assert await link.stopped(run.id) is False  # fails open: no raise
    assert link.row(run.id)["stopped_at"] is None
    fake.set(broken=False)
    await link.sweep(harness.manager)
    assert fake.stops()[-1] == {"session": sid, "reason": "error:crash", "note": None}
    assert link.row(run.id)["stop_code"] == "error:crash"
    # the failed run waits on its failure question: still the failure's code
    assert harness.core.get_run(run.id).status == "waiting"


async def test_external_stop_all_interrupts_once(harness, fake, link):
    run = await started(harness)
    assert harness.core.get_run(run.id).status == "running"
    await link.sweep(harness.manager)
    assert harness.fake.interrupted == []
    fake.set(stop_all={"by": "saksijas", "at": TS, "reason": ""})
    await link.sweep(harness.manager)
    await link.sweep(harness.manager)
    assert harness.fake.interrupted == [run.id]
    # lifted and on again: a new episode interrupts again
    fake.set(stop_all=None)
    await link.sweep(harness.manager)
    assert not link.stop_all_on
    fake.set(stop_all={"by": "saksijas", "at": "2026-11-03T21:00:00+00:00"})
    await link.sweep(harness.manager)
    assert harness.fake.interrupted == [run.id, run.id]


async def test_controls(harness, fake, link):
    run = await started(harness)
    text = await link.control("drain", by="operator", via="web", reason="night")
    assert text == "drain is on: no new claims"
    assert fake.state["drain"]["reason"] == "night"
    await link.control("undrain", by="operator", via="telegram")
    assert fake.state["drain"] is None
    await link.control("stop_all", by="orchestrator", via="chat",
                       manager=harness.manager)  # fmt: skip
    assert harness.fake.interrupted == [run.id] and link.stop_all_on
    await link.sweep(harness.manager)  # the same episode: no second interrupt
    assert harness.fake.interrupted == [run.id]
    await link.control("stop_all_off", by="operator", via="web")
    assert fake.state["stop_all"] is None and not link.stop_all_on
    ev = harness.core.events_for("crew", "fleet")
    assert [(e["action"], e["by"], e["via"]) for e in ev] == [
        ("drain", "operator", "web"),
        ("undrain", "operator", "telegram"),
        ("stop_all", "orchestrator", "chat"),
        ("stop_all_off", "operator", "web"),
    ]
    assert ev[2]["interrupted"] == [run.id]
    fake.set(broken=True)
    with pytest.raises(crew_link.CrewControlError, match="crew unavailable"):
        await link.control("drain", by="operator", via="web")


async def test_view_fails_open(fake, link):
    fake.set(captain=[{"number": 45, "repo": "o/r", "reason": "migration: m.py"}])
    v = await link.view()
    assert v["available"] and v["drain"] is None
    assert v["captain"] == [
        {"position": 1, "number": 45, "repo": "o/r", "reason": "migration: m.py"}
    ]
    fake.set(broken=True)
    v = await link.view()
    assert v["available"] is False and "exit 1" in v["error"]
    assert v["captain"] == []


async def test_ready_uses_the_task_session(harness, fake, link):
    run = await started(harness)
    task = harness.core.get_task(run.task_id)
    assert "no crew session" in await link.ready(task.id, 7, "o/app", "sb/x")
    sid = await link.join_and_claim(task, "builder", "claude-a", run.branch, None)
    link.record_join(run.id, sid, "builder", "claude-a")
    assert await link.ready(task.id, 7, "o/app", run.branch) == "#7 is ready for review"
    assert fake.calls()[-1]["session"] == sid
    fake.set(refuse={"ready": "claim first: `crew claim <issue>`"})
    got = await link.ready(task.id, 7, "o/app", run.branch)
    assert got == "crew ready refused: claim first: `crew claim <issue>`"


def test_off_is_none(harness):
    assert crew_link.for_config(harness.core, harness.manager.config) is None
