"""M4b Task 2: workflow kinds on M4's delivery engine (the seam, the action
filter, the recovery hook, the publication and start guards), over the
shared `world` fixture (real Core, RunManager, DeliveryEngine, AgentSteps,
a real repo behind a bare "GitHub" remote, the fake gh, FakeRuntime).

Failure modes, written down before the code (plan Task 2 plus the drift
audit's controller rulings):
(1) a `deliver` workflow leaves M4's path: `kind_for(engine, "deliver")` is
    not None, or the engine's decide differs from M4's `decide` for it
    (every `m4_*` E2E artifact must stay byte-identical);
(2) a kind whose module is not in the daemon (or an unknown kind name)
    raises out of `advance` (which would fail the step), raises a failure
    question, or leaves no waiting reason; `waiting_reason` reports
    "unknown step kind" from M4's decide instead of the kind's own reason;
(3) a closed task whose workflow is of another kind is never closed
    (M4's `TaskClosed` row is the kind's too, built or not);
(4) routing: StartAgentStep / ReadOutput / RaiseGate / Finish do not reach
    the kind with the open step; StepRunEnded / RaiseFailure do not fall
    through to M4's failure questions; RunCoreStep does something instead
    of failing the step with an internal failure question;
(5) a kind's agent start bypasses `_start_agent_step`: a busy workspace
    becomes an "internal" failure instead of a busy wait, a missing runtime
    or an unregistered repo is not an answerable `start_failed` question;
(6) a stack review's failure question offers "take over manually" (from
    `fail_step`, `AgentSteps.reject`'s `_failure`, or `_raise_failure`), its
    plan keeps an entry for an action it does not offer, or an empty
    intersection offers nothing; a delivery's actions change at all;
(7) the persona of a stack step is not found (`PERSONA_SLOT` has no
    `review_pr`), so `queued_runtime` is None, `_still_waiting` says "try
    it" and every pump flips the step `waiting_capacity -> pending ->
    waiting_capacity` (one event per pump, M4 final product I2), and the
    capacity reason reads "Review_pr";
(8) `recover()` awaits (it is sync, plan review I11) or a kind's recovery
    that raises breaks the daemon start; a daemon with no kind workflows
    spawns anything (M4 recovery must be unchanged);
(9) `questions.validate` refuses the `stack_config` gate or accepts an
    action it does not offer, or lets the orchestrator answer it;
(10) a `review_stack` workflow reaches publication (an op row, a gh call);
(11) `start-delivery` (API) or the orchestrator's `start_run` on a stack
    review draft runs delivery admission (a 500 from `fetch_target`, or a
    `plan` step), instead of a clear refusal;
(12) a stack review step run gets `ask_orchestrator` (M4 final M2 extended
    to every review kind, ruling S4): `runs._routine_allowed` or
    `AgentSteps.routine` checks `kind == "review"` only.
"""

import json
import logging

import httpx
import pytest
from fastapi import FastAPI

from switchboard.core.runs import RuntimeLocked, RuntimeUnavailable, WorkspaceBusy
from switchboard.orchestrator.agent import WakeContext
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.web.api import api_router, install_error_handlers
from switchboard.workflow import intake, kinds, questions, records, transitions
from switchboard.workflow.agent_steps import AgentSteps
from switchboard.workflow.engine import (
    DEFAULT_FAILURE_ACTIONS,
    Finish,
    RaiseFailure,
    RaiseGate,
    ReadOutput,
    RunCoreStep,
    StartAgentStep,
    StepRunEnded,
    Wait,
    decide,
    failure_body,
)
from switchboard.workflow.records import OPEN_STATES
from tests import workflow_fixtures

world = workflow_fixtures.world  # the shared fixture (Task 11b)

FAKE = "tests.test_workflow_kinds:FakeKind"
MISSING = "switchboard.workflow.stack.not_here:StackKind"
H = {"Tailscale-User-Login": "me@example.com"}


class FakeSteps:
    def __init__(self, kind: "FakeKind") -> None:
        self.kind = kind
        self.raise_on_start: Exception | None = None

    async def start(self, view, step):
        self.kind.calls.append(("start", step.kind))
        if self.raise_on_start is not None:
            raise self.raise_on_start

    async def read(self, view, step):
        self.kind.calls.append(("read", step.kind))


class FakeKind:
    """A test kind: records what reaches it; `action(step)` scripts decide."""

    name = "review_stack"

    def __init__(self, engine) -> None:
        self.engine = engine
        self.calls: list[tuple] = []
        self.steps = FakeSteps(self)
        self.recover_error: Exception | None = None
        self.action = lambda s: (
            StartAgentStep(s.id) if s.state == "pending" else Wait("fake waiting")
        )

    def decide(self, view):
        if view.question is not None:
            return Wait("waiting for the operator")
        s = view.open_step
        if s is None:
            last = view.last_step
            if last is not None and last.state == "failed":
                return RaiseFailure(last.id)
            return Finish("completed")
        return self.action(s)

    async def raise_gate(self, view, step):
        self.calls.append(("gate", step.kind))

    async def finish(self, view, status):
        self.calls.append(("finish", status))
        transitions.set_status(
            self.engine.core, view.workflow.id, status, expect=("active",)
        )

    async def recover(self):
        self.calls.append(("recover",))
        if self.recover_error is not None:
            raise self.recover_error


@pytest.fixture
def fake(world, monkeypatch) -> FakeKind:
    monkeypatch.setitem(kinds.KINDS, "review_stack", FAKE)
    kind = kinds.kind_for(world.engine, "review_stack")
    assert isinstance(kind, FakeKind)
    return kind


def stack_wf(world, *, first_step: str | None = "review_pr", title: str = "stack"):
    """A `review_stack` task and workflow; admitted with `first_step` (None:
    left a draft). Returns (task_id, wf_id, first step id or None)."""
    core = world.core
    task = core.create_task(title, "app", mode="review", workflow="review_stack")
    reviewer = world.personas["review"]
    wf = transitions.create_workflow(
        core,
        task_id=task.id,
        personas={"pr": reviewer, "stack": reviewer},
        cycle_cap=0,
        branch="",
        base_ref="",
        repo_slug="octo/app",
        kind="review_stack",
    )
    if first_step is None:
        return task.id, wf, None
    step = transitions.admit(
        core,
        wf,
        by="operator",
        via="api",
        start_sha=world.remote_main(),
        message_id=None,
        first_step=first_step,
        first_input={"position": 1, "count": 2},
    )
    return task.id, wf, step


def gh_calls(world) -> list:
    return list(world.gh_state().get("calls", []))


# --- (1) deliveries take M4's path -------------------------------------------


async def test_deliver_is_not_a_kind_and_decides_as_m4(world):
    assert kinds.kind_for(world.engine, "deliver") is None
    d = world.deliver()
    view = world.view(d.wf_id)
    assert world.engine._decide(view) == decide(view) == StartAgentStep(d.first_step_id)
    await world.advance(d.wf_id)
    assert world.run_of(d.first_step_id) is not None  # the planner started


# --- (2) a kind that is not built --------------------------------------------


async def test_an_unbuilt_kind_waits_with_a_reason(world, monkeypatch, caplog):
    monkeypatch.setitem(kinds.KINDS, "review_stack", MISSING)
    with pytest.raises(kinds.KindNotBuilt, match="not built in this daemon"):
        kinds.kind_for(world.engine, "review_stack")
    with pytest.raises(kinds.KindNotBuilt, match="unknown workflow kind"):
        kinds.kind_for(world.engine, "mystery")
    _, wf, step = stack_wf(world)
    with caplog.at_level(logging.ERROR):
        await world.advance(wf)  # never raises
    assert world.step(step).state == "pending"
    assert world.question(wf) is None
    reason = world.engine.waiting_reason(wf)
    assert reason is not None and "not built in this daemon" in reason
    assert "review_stack" in reason
    assert any("not built" in r.getMessage() for r in caplog.records)


async def test_waiting_reason_asks_the_kind(world, fake):
    _, wf, _ = stack_wf(world)
    fake.action = lambda s: Wait("fake reason")
    assert world.engine.waiting_reason(wf) == "fake reason"


# --- (3) a closed task closes the workflow of any kind ------------------------


@pytest.mark.parametrize("built", [True, False])
async def test_a_closed_task_closes_a_kind_workflow(world, monkeypatch, built):
    monkeypatch.setitem(kinds.KINDS, "review_stack", FAKE if built else MISSING)
    task_id, wf, step = stack_wf(world)
    world.core.set_task_status(task_id, "cancelled")
    await world.advance(wf)
    assert records.get_workflow(world.core, wf).status == "cancelled"
    assert world.step(step).state == "cancelled"


# --- (4) routing --------------------------------------------------------------


async def test_start_read_gate_and_finish_reach_the_kind(world, fake):
    _, wf, step = stack_wf(world)
    await world.advance(wf)
    assert fake.calls == [("start", "review_pr")]
    fake.action = lambda s: ReadOutput(s.id)
    await world.advance(wf)
    assert fake.calls[-1] == ("read", "review_pr")
    fake.action = lambda s: RaiseGate(s.id)
    await world.advance(wf)
    assert fake.calls[-1] == ("gate", "review_pr")
    transitions.cas_step(world.core, step, OPEN_STATES, "succeeded")
    await world.advance(wf)
    assert fake.calls[-1] == ("finish", "completed")
    assert records.get_workflow(world.core, wf).status == "completed"
    assert world.question(wf) is None


async def test_a_stopped_run_falls_through_to_m4(world, fake):
    _, wf, step = stack_wf(world)
    fake.action = lambda s: StepRunEnded(s.id, "stopped")
    await world.advance(wf)
    q = world.question(wf)
    assert q is not None and q.kind == "failure"
    assert q.body["error_kind"] == "run_stopped"
    assert q.body["actions"] == ["retry_step", "cancel"]
    assert world.step(step).state == "failed"


async def test_a_core_step_in_a_kind_fails_the_step(world, fake):
    _, wf, step = stack_wf(world)
    fake.action = lambda s: RunCoreStep(s.id, "freeze")
    await world.advance(wf)
    q = world.question(wf)
    assert q is not None and q.body["error_kind"] == "internal"
    assert "no core step" in q.body["detail"]
    assert q.body["actions"] == ["retry_step", "cancel"]
    assert world.step(step).state == "failed"


async def test_a_failed_step_is_asked_again_and_retried(world, fake):
    _, wf, step = stack_wf(world)
    transitions.cas_step(world.core, step, OPEN_STATES, "failed", error="boom")
    await world.advance(wf)  # RaiseFailure -> M4's _raise_failure
    q = world.question(wf)
    assert q is not None and q.body["actions"] == ["retry_step", "cancel"]
    assert set(q.body["plan"]) == {"retry_step"}
    with pytest.raises(ValueError):
        world.engine.validate_answer(q, {"action": "manual"})
    await world.answer(q.id, {"action": "retry_step"})
    retry = world.open_step(wf)
    assert retry is not None and retry.kind == "review_pr"
    assert retry.purpose == "retry" and retry.input["retry_of"] == step
    assert fake.calls[-1] == ("start", "review_pr")


# --- (5) a kind's start goes through _start_agent_step ------------------------


async def test_a_busy_workspace_waits_instead_of_failing(world, fake):
    _, wf, step = stack_wf(world)
    fake.steps.raise_on_start = WorkspaceBusy("t", "r_holder")
    await world.advance(wf)
    assert world.question(wf) is None
    assert world.step(step).state == "pending"
    assert "workspace busy" in (world.engine.waiting_reason(wf) or "")
    assert wf in world.engine._busy_timers


@pytest.mark.parametrize(
    ("exc", "actions"),
    [
        (RuntimeUnavailable("codex is not registered"), ["retry_step", "cancel"]),
        (RuntimeLocked("the worktree is claude's"), ["cancel"]),
    ],
)
async def test_start_refusals_are_answerable_questions(world, fake, exc, actions):
    _, wf, _ = stack_wf(world)
    fake.steps.raise_on_start = exc
    await world.advance(wf)
    q = world.question(wf)
    assert q is not None and q.body["actions"] == actions
    assert q.body["error_kind"] in ("start_failed", "runtime_locked")


async def test_an_unregistered_repo_is_named(world, fake):
    _, wf, _ = stack_wf(world)
    world.config.repos[:] = []
    await world.advance(wf)
    q = world.question(wf)
    assert q is not None and q.body["error_kind"] == "start_failed"
    assert "not registered" in q.body["detail"]
    assert fake.calls == []


# --- (6) the action filter ----------------------------------------------------


async def test_failure_bodies_of_a_stack_step_never_offer_manual(world):
    _, _, step_id = stack_wf(world)
    step = world.step(step_id)
    body = failure_body(
        step,
        error_kind="x",
        detail="d",
        actions=list(DEFAULT_FAILURE_ACTIONS),
        plan={"manual": {"next": None}, "retry_step": {"next": "review_pr"}},
    )
    assert body["actions"] == ["retry_step", "cancel"]
    assert set(body["plan"]) == {"retry_step"}
    only_manual = failure_body(step, error_kind="x", detail="d", actions=["manual"])
    assert only_manual["actions"] == ["cancel"] and only_manual["plan"] == {}
    # AgentSteps.reject's question body comes from the same function.
    rejected = AgentSteps(world.engine)._failure(step, "invalid_output", "bad")
    assert rejected["actions"] == ["retry_step", "cancel"]


async def test_a_delivery_keeps_every_failure_action(world):
    d = world.deliver()
    step = world.step(d.first_step_id)
    body = failure_body(
        step, error_kind="x", detail="d", actions=list(DEFAULT_FAILURE_ACTIONS)
    )
    assert body["actions"] == DEFAULT_FAILURE_ACTIONS
    assert set(body["plan"]) == {"retry_step"}


# --- (7) personas and capacity of stack steps --------------------------------


async def test_a_waiting_stack_step_names_its_persona_and_stays_put(world, fake):
    task_id, wf, step = stack_wf(world)
    assert transitions.cas_step(world.core, step, ("pending",), "waiting_capacity")
    task = world.core.get_task(task_id)
    assert world.engine.queued_runtime(task) == "codex"
    world.config.settings.max_concurrent_runs = 0
    events = len(world.core.events_for("workflow", wf))
    for _ in range(3):
        waited = await world.engine.start_waiting_step(task)
        assert waited is not None and waited.runtime == "codex"
    assert world.step(step).state == "waiting_capacity"
    assert len(world.core.events_for("workflow", wf)) == events  # no churn
    assert fake.calls == []
    reason = world.engine.waiting_reason(wf) or ""
    assert reason.startswith("PR review waiting for a codex account"), reason


# --- (8) recovery -------------------------------------------------------------


async def test_recover_spawns_each_kind_recovery_once(world, fake):
    stack_wf(world)
    assert world.engine.recover() is None  # sync: never awaits
    await world.settle()
    assert fake.calls.count(("recover",)) == 1


async def test_a_failing_kind_recovery_is_logged(world, fake, caplog):
    stack_wf(world)
    fake.recover_error = RuntimeError("kaput")
    with caplog.at_level(logging.ERROR):
        world.engine.recover()
        await world.settle()
    assert ("recover",) in fake.calls
    assert any("recovery of workflow kind" in r.getMessage() for r in caplog.records)


async def test_an_unbuilt_kind_recovery_only_warns(world, monkeypatch, caplog):
    monkeypatch.setitem(kinds.KINDS, "review_stack", MISSING)
    stack_wf(world)
    with caplog.at_level(logging.WARNING):
        world.engine.recover()
        await world.settle()
    assert any("not built" in r.getMessage() for r in caplog.records)


async def test_a_delivery_only_daemon_recovers_as_m4(world, monkeypatch):
    monkeypatch.setitem(kinds.KINDS, "review_stack", FAKE)
    world.deliver()  # a draft-free active delivery: kicked as before
    world.engine.recover()
    spawned = len(world.engine._tasks)
    await world.settle()
    assert spawned == 1  # the delivery's kick only
    assert "review_stack" not in world.engine._kinds  # never resolved


# --- (9) the stack_config gate ------------------------------------------------


async def test_the_stack_config_gate_is_answerable(world, fake):
    _, wf, gate = stack_wf(world, first_step="stack_gate")
    view = world.view(wf)
    body = {
        "gate": "stack_config",
        "actions": ["allow", "cancel"],
        "plan": {"allow": {"next": "review_pr", "purpose": "initial", "input": {}}},
    }
    qid = await world.engine.raise_question(view, world.step(gate), "approval", body)
    q = world.core.get_question(qid)
    core = world.core
    assert questions.validate(core, q, {"action": "allow"}, by="user") == {
        "action": "allow"
    }
    with pytest.raises(ValueError):
        questions.validate(core, q, {"action": "deny"}, by="user")
    with pytest.raises(ValueError, match="only the operator"):
        questions.validate(core, q, {"action": "allow"}, by="orchestrator")
    await world.answer(qid, {"action": "allow"})
    assert world.step(gate).state == "succeeded"
    nxt = world.open_step(wf)
    assert nxt is not None and nxt.kind == "review_pr"


# --- (10) no publication for another kind -------------------------------------


async def test_a_stack_workflow_never_publishes(world):
    from switchboard.workflow.publication import PublishStep

    _, wf, step = stack_wf(world)
    publish = transitions.close_and_next(world.core, step, "succeeded", "publish")
    before = gh_calls(world)
    await PublishStep(world.engine).run(world.view(wf), world.step(publish))
    assert world.step(publish).state == "failed"
    q = world.question(wf)
    assert q is not None and q.body["error_kind"] == "internal"
    assert q.body["actions"] == ["cancel"]
    assert "never publishes" in q.body["detail"]
    assert records.ops_of(world.core, wf) == []
    assert gh_calls(world) == before


# --- (11) delivery starts refuse a stack review -------------------------------


async def test_start_delivery_refuses_a_stack_review(world):
    world.admittable()
    task_id, wf, _ = stack_wf(world, first_step=None)
    before = gh_calls(world)
    with pytest.raises(intake.AdmissionRefused) as exc:
        await intake.start_delivery(world.engine, task_id, by="operator", via="api")
    assert "stack review" in exc.value.reason
    assert records.get_workflow(world.core, wf).status == "draft"
    assert world.steps(wf) == []
    assert gh_calls(world) == before


async def test_the_start_delivery_route_refuses_a_stack_review(world):
    world.admittable()
    task_id, wf, _ = stack_wf(world, first_step=None)
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(api_router(world.manager, engine=world.engine), prefix="/api")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://sb", headers=H
    ) as api:
        r = await api.post(f"/api/tasks/{task_id}/start-delivery")
    assert r.status_code == 422, r.text
    assert "stack review" in json.dumps(r.json())
    assert records.get_workflow(world.core, wf).status == "draft"
    assert world.steps(wf) == []


@pytest.mark.parametrize("admitted", [False, True])
async def test_start_run_refuses_a_stack_review(world, admitted):
    async def noop(text):
        return None

    world.admittable()
    task_id, wf, _ = stack_wf(world, first_step="review_pr" if admitted else None)
    tools = OrchestratorTools(
        world.manager, noop, engine=world.engine, wake=WakeContext()
    )
    m = world.core.record_message("user_to_orch", "api", "start it")
    with tools.in_wake("user_message", m.id):
        result = await tools.start_run({"task_id": task_id})
    assert result.get("is_error") is True, result
    assert "stack review" in result["content"][0]["text"]
    assert world.core.list_runs(task_id=task_id) == []
    status = "active" if admitted else "draft"
    assert records.get_workflow(world.core, wf).status == status


# --- (12) no ask_orchestrator on any review step -------------------------------


@pytest.mark.parametrize("kind", ["review", "review_pr", "review_combined"])
async def test_review_kinds_get_no_routine_tool(world, kind):
    run = await world.start_step_run()
    assert world.manager._spec(run).routine_tool is True  # a plan step: yes
    with world.core.tx():
        world.core.conn.execute(
            "UPDATE workflow_steps SET kind = ? WHERE id = ?", (kind, run.step_id)
        )
    assert world.manager._spec(run).routine_tool is False

    class Step:
        pass

    Step.kind = kind
    assert AgentSteps.routine(object(), None, Step(), "claude") is False  # type: ignore[arg-type]
    assert AgentSteps.routine(object(), None, Step(), "codex") is False  # type: ignore[arg-type]
