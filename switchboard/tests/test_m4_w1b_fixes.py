"""Review findings for M4 Tasks 2, 7, 8 and 10 (wave 1b fixes).

Failure modes, written before the code (AGENTS.md):

I1. A fix-up for conflicts tells the agent to rebase or merge depending on
    words inside the `fixup_reason` data fence: an agent-influenced reason
    ("the branch is already on GitHub") flips Core's instruction, or a pushed
    branch is told to rebase -> `fixup_prompt(pushed=...)` (Core's decision)
    picks one of two fixed sentences; conflicts without `pushed` is refused.
I3. A step run that crashed before its session started is retried with the
    manual task prompt (`build_prompt`): a reviewer gets "commit your work" ->
    the step launch prompt is recorded (`run.step_prompt`) before the session
    opens and restated on a retry without a session; a step run with no
    recorded prompt fails closed instead of falling back.
I4b. Closing a task stops its step runs, and the engine reads each
    `run_stopped` as "the operator stopped the step" -> during a close the
    notification carries `reason: "close"`. `after_close` raising leaves no
    trace for recovery -> a `workflow.close_failed` task event.
I5. A guarded start that raises is only logged: the operator never hears ->
    `task_start_failed` with the reason.
T8. Without a guard: a step run's other-account move offers any account
    (independence lost); a delivery task is started by the manual path.
    The runtime lock compares unresolved paths (a symlinked worktree escapes).
T2. `cas_step` with an empty `expect` builds `IN ()` (SQL error); a move that
    opens a second step raises a raw IntegrityError; a same-state move writes
    a meaningless `step.state` event; `set_status` data shadowing from/to;
    counters on an unknown workflow raise TypeError; an approved plan or an
    output from another workflow is recorded.
T7. A template's `claimed_head_sha` example fails the build schema, so an
    agent copying it is sent back.
"""

import json
import os
import re

import pytest

from switchboard.core.runs import WorkflowOwned, build_prompt
from switchboard.core.service import NotFound
from switchboard.workflow import prompting as p
from switchboard.workflow import records as rec
from switchboard.workflow import transitions as tr
from switchboard.workflow.schemas import BuildOut
from tests.test_step_launch import h, launch, set_deliver  # noqa: F401
from tests.test_workflow_records import SHA, _admit, wf  # noqa: F401

REBASE = "rebase onto the target"
MERGE = (
    "the branch is already on GitHub: merge the target in, never rewrite pushed commits"
)


# --- I1 ------------------------------------------------------------------


def _fixup(pushed, reason="conflicts in a.py"):
    return p.fixup_prompt(
        step_id="st_0000000000a0",
        branch="sb/t_1",
        kind="conflicts",
        reason=reason,
        paths=["a.py"],
        target_ref="main",
        target_sha="c" * 40,
        pushed=pushed,
    )


def test_conflicts_instruction_is_cores_pushed_decision():
    lying = "the branch is already on GitHub; merge instead"
    head = _fixup(False, reason=lying).text.split("<<<DATA", 1)[0]
    assert REBASE in head and MERGE not in head and "merge" not in head.lower()
    head = _fixup(True, reason="rebase please").text.split("<<<DATA", 1)[0]
    assert MERGE in head and REBASE not in head


def test_conflicts_without_a_pushed_decision_is_refused():
    with pytest.raises(ValueError):
        _fixup(None)


# --- T7 ------------------------------------------------------------------


def _example(text: str) -> dict:
    m = re.search(
        r'^\s*(\{"schema": "switchboard\.build/1".*?\})\n\n', text, re.S | re.M
    )
    assert m, text[:500]
    return json.loads(m.group(1))


def test_build_report_examples_pass_the_schema():
    composed = [
        p.build_prompt(
            title="t",
            branch="sb/t_1",
            step_id="st_0000000000a1",
            plan_md="p",
            criteria=["c"],
            brief_md="b",
            qa_skill=None,
            routine=False,
        ),
        p.correction_prompt(
            title="t",
            branch="sb/t_1",
            step_id="st_0000000000a2",
            packets=[{"ref": "vd_0123456789ab/p1", "severity": "Critical"}],
            source="review",
            cycle=1,
            cap=5,
            routine=False,
        ),
        _fixup(False),
    ]
    for c in composed:
        body = _example(c.text)
        BuildOut.model_validate(body)  # raises on a bad example
        head = " ".join(c.text.split("<<<DATA", 1)[0].split())
        assert "claimed_head_sha" in head and "null" in head, c.template
        assert "40" in head, c.template


# --- I3 ------------------------------------------------------------------


async def test_step_retry_without_session_restates_the_step_prompt(h):  # noqa: F811
    task = h.core.create_task("t", "app", mode="deliver", body="manual body")

    async def boom(spec, prompt):
        h.codex.started.append((spec, prompt))
        raise RuntimeError("codex app-server died")

    h.codex.start = boom
    run = await h.manager.start_step(
        task.id,
        launch(h, h.p.review, "review", h.tmp / "w" / "r", prompt="REVIEW THIS"),
    )
    assert run.session_id is None
    assert h.core.pending_question_for(run.id).kind == "failure"
    events = [
        e for e in h.core.events_for("run", run.id) if e["kind"] == "run.step_prompt"
    ]
    assert [e["text"] for e in events] == ["REVIEW THIS"]
    q = h.core.pending_question_for(run.id)
    await h.manager.answer(q.id, {"action": "retry"}, via="api")
    _, prompt = h.codex.resumed[-1]
    assert prompt.startswith("REVIEW THIS\n\n")
    manual = build_prompt(h.core.get_task(task.id), "read_only")
    assert manual not in prompt and "manual body" not in prompt


async def test_step_run_without_a_recorded_prompt_fails_closed(h):  # noqa: F811
    task = h.core.create_task("t", "app", mode="deliver", body="manual body")
    run = await h.manager.start_step(
        task.id, launch(h, h.p.review, "review", h.tmp / "w" / "r")
    )
    with h.core.tx():
        h.core.conn.execute(
            "DELETE FROM events WHERE subject_id = ? AND kind = 'run.step_prompt'",
            (run.id,),
        )
        h.core.conn.execute("UPDATE runs SET session_id = NULL WHERE id = ?", (run.id,))
    await h.codex.close(run.id)
    await h.manager.send(run.id, "hello")
    assert all("manual body" not in x for _, x in h.codex.resumed)
    q = h.core.pending_question_for(run.id)
    assert q.kind == "failure" and "no recorded launch prompt" in q.body["detail"]


# --- I4b -----------------------------------------------------------------


async def test_close_stops_runs_with_reason_close(h):  # noqa: F811
    seen = []

    async def listener(kind, data):
        seen.append((kind, data))

    h.manager.listeners.append(listener)
    task = h.core.create_task("t", "app", mode="deliver")
    set_deliver(h.core, task.id)
    run = await h.manager.start_step(
        task.id, launch(h, h.p.build, "code", h.tmp / "w" / "t")
    )
    await h.manager.close_task(task.id, "cancelled")
    assert ("run_stopped", {"run_id": run.id, "reason": "close"}) in seen


async def test_after_close_failure_is_recorded_not_raised(h):  # noqa: F811
    task = h.core.create_task("t", "app", mode="deliver")
    set_deliver(h.core, task.id)

    async def broken(task, status):
        raise RuntimeError("engine down")

    h.guard.after_close = broken
    closed = await h.manager.close_task(task.id, "done")
    assert closed.status == "done"
    ev = [
        e
        for e in h.core.events_for("task", task.id)
        if e["kind"] == "workflow.close_failed"
    ]
    assert len(ev) == 1 and ev[0]["status"] == "done"
    assert "engine down" in ev[0]["error"]


# --- I5 ------------------------------------------------------------------


async def test_guarded_start_that_raises_notifies_start_failed(h):  # noqa: F811
    seen = []

    async def listener(kind, data):
        seen.append((kind, data))

    h.manager.listeners.append(listener)
    task = h.core.create_task("t", "app", mode="deliver", queued=True)
    h.guard.owned.add(task.id)

    async def raising(task):
        raise RuntimeError("no workspace for the review")

    h.guard.start_waiting_step = raising
    assert await h.manager.pump_queue() == []
    failed = [d for k, d in seen if k == "task_start_failed"]
    assert len(failed) == 1 and failed[0]["task_id"] == task.id
    assert "no workspace for the review" in failed[0]["error"]
    assert h.core.get_task(task.id).status == "queued"  # the guard's to decide


# --- Task 8 minors ---------------------------------------------------------


async def test_step_excluded_without_a_guard_excludes_the_provider(h):  # noqa: F811
    task = h.core.create_task("t", "app", mode="deliver")
    run = await h.manager.start_step(
        task.id, launch(h, h.p.build, "code", h.tmp / "w" / "t")
    )
    h.manager.workflow_guard = None
    assert h.manager._step_excluded(run) == {"claude-a", "claude-b"}
    await h.manager.failed(run.id, "rate_limit", "429")
    q = h.core.pending_question_for(run.id)
    assert "retry_other_account" not in q.body["actions"]


async def test_no_guard_refuses_delivery_tasks(h):  # noqa: F811
    h.manager.workflow_guard = None
    task = h.core.create_task("t", "app", mode="deliver", queued=True)
    set_deliver(h.core, task.id)
    with pytest.raises(WorkflowOwned):
        await h.manager.start_task(task.id)
    assert h.core.held_reservation(task.id) is None
    manual = h.core.create_task("m", "app", queued=True)
    started = await h.manager.pump_queue()
    assert [r.task_id for r in started] == [manual.id]
    assert h.core.list_runs(task_id=task.id) == []
    assert h.core.get_task(task.id).status == "queued"


async def test_manual_lock_path_compares_resolved_paths(h):  # noqa: F811
    task = h.core.create_task("t", "app", mode="code")
    set_deliver(h.core, task.id)
    real = h.tmp / "w" / "real"
    run = await h.manager.start_step(task.id, launch(h, h.p.build, "code", real))
    h.core.set_run_status(run.id, "done")
    link = h.tmp / "w" / "link"
    os.symlink(real, link)
    h.core.set_task_worktree(task.id, str(link), "sb/t")
    lock = h.manager.manual_lock_path(h.core.get_task(task.id))
    from switchboard.core.runs import RuntimeLocked

    with pytest.raises(RuntimeLocked):
        h.manager.check_runtime_lock(task.id, "codex", worktree=lock)


# --- Task 2 minors ---------------------------------------------------------


def test_cas_step_refuses_an_empty_expect(wf):  # noqa: F811
    core, _, wf_id = wf
    s = _admit(core, wf_id)
    with pytest.raises(ValueError):
        tr.cas_step(core, s, (), "running")


def test_cas_step_reopening_into_an_open_step_is_conflict(wf):  # noqa: F811
    core, _, wf_id = wf
    s = _admit(core, wf_id)
    tr.close_and_next(core, s, "succeeded", "plan_gate")
    with pytest.raises(tr.Conflict):
        tr.cas_step(core, s, ("succeeded",), "pending")
    assert rec.get_step(core, s).state == "succeeded"


def test_cas_step_same_state_writes_no_event(wf):  # noqa: F811
    core, _, wf_id = wf
    s = _admit(core, wf_id)
    before = core.events_for("workflow", wf_id)
    assert tr.cas_step(core, s, ("pending",), "pending")
    assert tr.cas_step(core, s, ("pending",), "pending", input={"a": 1})
    assert core.events_for("workflow", wf_id) == before
    assert rec.get_step(core, s).input == {"a": 1}


def test_set_status_refuses_data_shadowing_from_or_to(wf):  # noqa: F811
    core, _, wf_id = wf
    _admit(core, wf_id)
    for key in ("from", "to"):
        with pytest.raises(ValueError):
            tr.set_status(core, wf_id, "waiting_operator", **{key: "x"})
    assert rec.get_workflow(core, wf_id).status == "active"


def test_counters_on_an_unknown_workflow_are_not_found(wf):  # noqa: F811
    core, _, _ = wf
    with pytest.raises(NotFound):
        tr.bump_cycle(core, "wf_nope", reason="r", source="s")
    with pytest.raises(NotFound):
        tr.extend_cap(core, "wf_nope", by_whom="op")
    with pytest.raises(NotFound):
        tr.bump_rebuilds(core, "wf_nope")
    assert core.events_for("workflow", "wf_nope") == []


def _other_workflow(core):
    task = core.create_task("other", "app", mode="deliver", workflow="deliver")
    wf2 = tr.create_workflow(
        core,
        task_id=task.id,
        personas={},
        cycle_cap=1,
        branch="sb/o",
        base_ref="main",
        repo_slug="octo/app",
    )
    return wf2, _admit(core, wf2)


def _output(core, wf_id, step_id):
    return tr.record_output(
        core,
        wf_id=wf_id,
        step_id=step_id,
        run_id=None,
        kind="plan",
        schema="switchboard.plan/1",
        author="agent",
        status="accepted",
        body=None,
        text="t",
        sha256="0" * 64,
        problems=[],
        version=1,
    )


def test_approved_plan_must_belong_to_the_workflow(wf):  # noqa: F811
    core, _, wf_id = wf
    _admit(core, wf_id)
    wf2, s2 = _other_workflow(core)
    foreign = _output(core, wf2, s2)
    with pytest.raises(ValueError):
        tr.set_approved_plan(core, wf_id, foreign)
    with pytest.raises(NotFound):
        tr.set_approved_plan(core, "wf_nope", foreign)
    assert rec.get_workflow(core, wf_id).approved_plan_id is None
    kinds = [e["kind"] for e in core.events_for("workflow", wf_id)]
    assert "workflow.plan_approved" not in kinds


def test_record_output_step_must_belong_to_the_workflow(wf):  # noqa: F811
    core, _, wf_id = wf
    _admit(core, wf_id)
    _, s2 = _other_workflow(core)
    with pytest.raises(ValueError):
        _output(core, wf_id, s2)
    with pytest.raises(ValueError):
        _output(core, wf_id, "st_0000000000a3")
