"""M4 Task 11b: agent steps (plan, build, review), the plan gate and the app
wiring, over the shared `world` fixture (real Core + RunManager + engine,
FakeRuntime workers, a real git repo behind a bare "GitHub" remote).

Failure modes pinned here, written down before the code (plan Task 11b):
(1) an idle run with no file, a summary that says "done", or a `run_idle`
    delivered twice advances a step (only an accepted file may, and the
    second read must find the step closed);
(2) a crash between `start_step` creating the run and the step's CAS: on
    restart a second run is started instead of adopting the first;
(3) a rejected output gets more (or fewer) than `output_retries` follow-ups,
    the follow-up lacks the exact problems and expected path, or it never
    ends in a failure question;
(4) a correction build whose `addressed` misses, repeats or invents a packet
    ref is accepted, or the problem does not name the refs;
(5) blockers do not fail the step, or the question lacks the blockers text;
(6) the plan gate is raised twice for one version; approve does not store the
    plan id or start the build at the start SHA; request_changes starts a
    fresh Planner instead of resuming its session in the same checkout; an
    approve of an older version is accepted;
(7) the reviewer lands on an account a build run used; with no other
    account it starts there instead of waiting;
(8) the review checklist is read with git on the event loop;
(9) a `retry_step` raised here (start refused, rejected output, blockers)
    cannot be answered, or does not reopen the same step kind with the note;
(10) a Codex step's prompt mentions ask_orchestrator while
    `delivery.codex_routine_tool` is off;
(11) a correction build does not put the persona's accounts first and the
    previous build run's account after them; a correction on another account
    resumes a session that account lacks (must hand off);
(12) the app builds no engine, never sets the guard or the listener, awaits
    `advance` at startup, or leaves kicked work running at shutdown.
"""

import asyncio
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.config import ReviewConfig
from switchboard.core import capacity, persona_store
from switchboard.core.runs import StepLaunch
from switchboard.runtimes.fake import FakeRuntime
from switchboard.workflow import engine as e
from switchboard.workflow import gitops, prompting, records, transitions
from switchboard.workflow import questions as wq
from switchboard.workflow.agent_steps import AgentSteps
from tests import workflow_fixtures
from tests.test_worktrees import git, make_repo

world = workflow_fixtures.world  # the shared fixture (Task 11b)
NOTE = "use the staging db"
P1, P2 = "vd_aaaaaaaaaaaa/p1", "vd_aaaaaaaaaaaa/p2"


class Recorder:
    def __init__(self):
        self.calls: list[str] = []

    async def run(self, view, step):
        self.calls.append(step.id)


async def planned(world):
    d = world.deliver()
    await world.advance(d.wf_id)
    world.agent.write_plan(d.first_step_id)
    await world.agent.finish(d.first_step_id)
    return d


async def approved(world, **kw):
    d = world.deliver(**kw)
    await world.advance(d.wf_id)
    world.agent.write_plan(d.first_step_id)
    await world.agent.finish(d.first_step_id)
    await world.answer(world.question(d.wf_id).id, {"action": "approve"})
    build = world.open_step(d.wf_id)
    assert build.kind == "build" and build.state == "running"
    return d, build


async def to_review(world, **kw):
    d, build = await approved(world, **kw)
    fakes = world.fake_core_steps()
    world.agent.commit(build.id, "src/health.py", "OK = 200\n", "feat: health")
    world.agent.write_build(build.id)
    await world.agent.finish(build.id)
    review = world.open_step(d.wf_id)
    assert review.kind == "review", review
    return d, build, review, fakes


# --- (6) the plan round trip and the gate -----------------------------------


async def test_plan_round_trip(world):
    d = world.deliver()
    await world.advance(d.wf_id)
    step = world.step(d.first_step_id)
    run = world.run_of(step.id)
    assert step.state == "running" and step.run_id == run.id
    expected = world.config.settings.worktree_root / "app" / f"{d.task_id}.plan"
    assert run.worktree == str(expected) and run.runtime == "claude"
    assert world.manager.snapshot_of(run).mode == "plan"
    assert len(world.claude.started) == 1
    prompt = world.claude.started[0][1]
    assert "You are the Planner" in prompt and step.id in prompt
    assert step.input["template"] == "plan-v1"
    assert step.input["template_sha256"] == prompting.load("plan-v1").sha256
    ws = records.get_workspace(world.core, step.workspace_id)
    assert (ws.kind, ws.sha) == ("plan", world.view(d.wf_id).workflow.start_sha)
    # A summary that says "done" with no file moves nothing (failure mode 1):
    # the agent gets a follow-up instead.
    world.agent.write_plan(step.id)
    await world.agent.finish(step.id, "done")
    step = world.step(step.id)
    assert step.state == "succeeded"
    assert world.core.get_run(run.id).status == "done"
    assert world.core.held_reservation(d.task_id) is None
    gate = world.open_step(d.wf_id)
    assert (gate.kind, gate.state) == ("plan_gate", "running")
    q = world.question(d.wf_id)
    plan = records.latest_plan(world.core, d.wf_id)
    assert q.kind == "approval" and q.body["gate"] == "plan"
    assert q.body["plan_output_id"] == plan.id and q.body["version"] == 1
    assert q.body["acceptance_criteria"] == ["GET /health answers 200"]
    assert q.body["plan_url"].endswith(f"/app/tasks/{d.task_id}/plan")
    assert q.body["actions"] == list(wq.GATE_ACTIONS)
    assert plan.text.startswith("# Plan") and plan.version == 1
    assert world.view(d.wf_id).workflow.status == "waiting_operator"
    assert world.kinds().count("workflow_question") == 1
    # Raised once per version: advancing again changes nothing.
    await world.advance(d.wf_id)
    assert world.kinds().count("workflow_question") == 1
    assert len(records.steps_of(world.core, d.wf_id)) == 2


async def test_a_missing_output_is_a_follow_up_not_progress(world):
    d = world.deliver()
    await world.advance(d.wf_id)
    await world.agent.finish(d.first_step_id, "done, the plan is ready")
    step = world.step(d.first_step_id)
    assert step.state == "running" and step.output_retries == 1
    run_id, text, _ = world.claude.sent[-1]
    assert run_id == step.run_id
    assert f".switchboard/out/{step.id}/plan.json" in text
    assert world.open_step(d.wf_id).id == step.id


async def test_request_changes_resumes_the_planner_session(world):
    d = await planned(world)
    first_run = world.run_of(d.first_step_id)
    q1 = world.question(d.wf_id)
    v1 = q1.body["plan_output_id"]
    await world.answer(q1.id, {"action": "request_changes", "feedback": "use FastAPI"})
    rev = world.open_step(d.wf_id)
    assert (rev.kind, rev.purpose, rev.state) == ("plan", "revision", "running")
    run = world.run_of(rev.id)
    assert run.worktree == first_run.worktree  # the same plan checkout
    assert run.account == first_run.account
    ((spec, prompt),) = world.claude.resumed
    assert spec.run_id == run.id and spec.session_id == first_run.session_id
    assert "use FastAPI" in prompt and rev.input["template"] == "revision-v1"
    assert rev.workspace_id == world.step(d.first_step_id).workspace_id
    world.agent.write_plan(rev.id, summary="Now with FastAPI.")
    await world.agent.finish(rev.id)
    q2 = world.question(d.wf_id)
    assert q2.body["version"] == 2 and q2.body["plan_output_id"] != v1
    with pytest.raises(wq.StaleAnswer):
        await world.answer(q2.id, {"action": "approve", "plan_output_id": v1})
    assert world.question(d.wf_id).id == q2.id


async def test_approve_starts_the_build_on_the_start_sha(world):
    d, build = await approved(world)
    wf = world.view(d.wf_id).workflow
    plan = records.latest_plan(world.core, d.wf_id)
    assert wf.approved_plan_id == plan.id
    assert build.input["plan_output_id"] == plan.id
    run = world.run_of(build.id)
    path = world.config.settings.worktree_root / "app" / d.task_id
    assert run.worktree == str(path) and run.branch == f"sb/{d.task_id}"
    assert git("rev-parse", "HEAD", cwd=path) == wf.start_sha
    assert git("branch", "--show-current", cwd=path) == f"sb/{d.task_id}"
    assert world.core.get_task(d.task_id).worktree == str(path)
    assert world.manager.snapshot_of(run).mode == "code"
    prompt = world.agent.prompt(build.id)
    assert "1. Add the route." in prompt and "GET /health answers 200" in prompt
    assert build.input["template"] == "build-v1"


# --- (1)/(3) outputs ---------------------------------------------------------


async def test_invalid_output_retries_then_fails(world):
    d, build = await approved(world)
    sent_before = len(world.claude.sent)
    for n in (1, 2):
        world.agent.write(build.id, "build.json", {"schema": "nope"})
        await world.agent.finish(build.id)
        assert world.step(build.id).state == "running"
        assert len(world.claude.sent) == sent_before + n
        text = world.claude.sent[-1][1]
        assert f".switchboard/out/{build.id}/build.json" in text
        assert "schema" in text
    world.agent.write(build.id, "build.json", {"schema": "nope"})
    await world.agent.finish(build.id)
    assert len(world.claude.sent) == sent_before + 2  # no third follow-up
    step = world.step(build.id)
    assert step.state == "failed"
    assert world.core.get_run(step.run_id).status == "stopped"
    q = world.question(d.wf_id)
    assert q.kind == "failure" and q.body["error_kind"] == "invalid_output"
    assert q.body["actions"] == ["retry_step", "manual", "cancel"]
    rejected = world.core.conn.execute(
        "SELECT COUNT(*) FROM step_outputs WHERE step_id = ? AND status = 'rejected'",
        (build.id,),
    ).fetchone()[0]
    assert rejected == 3
    await world.answer(q.id, {"action": "retry_step"})
    retry = world.open_step(d.wf_id)
    assert (retry.kind, retry.purpose, retry.state) == ("build", "retry", "running")


async def test_duplicate_idle_does_not_double_advance(world):
    d = world.deliver()
    await world.advance(d.wf_id)
    world.agent.write_plan(d.first_step_id)
    run = world.run_of(d.first_step_id)
    await world.manager.turn_finished(run.id, "done")
    await world.manager._notify("run_idle", {"run_id": run.id})
    await world.settle()
    assert len(records.accepted_plans(world.core, d.wf_id)) == 1
    kinds = [s.kind for s in world.steps(d.wf_id)]
    assert kinds == ["plan", "plan_gate"]
    assert world.kinds().count("workflow_question") == 1


# --- (2) adoption ------------------------------------------------------------


async def test_adopts_a_run_started_before_a_crash(world, tmp_path):
    # Task 11b review C1: the real order (workspace_for registered the plan
    # checkout, the run started in it, the crash came before the step's
    # CAS); the adopted run must then hand over its output. An adopted run
    # in a checkout that is no live workspace is pinned in
    # test_agent_steps_review_fixes.
    d = world.deliver()
    view = world.view(d.wf_id)
    step = world.step(d.first_step_id)
    steps = world.engine.agent_steps
    ws_id, path = await steps.workspace_for(view, step)
    launch, _composed = steps.launch_for(view, step, path)
    assert isinstance(launch, StepLaunch)
    run = await world.manager.start_step(d.task_id, launch)  # no CAS: "crash"
    await world.advance(d.wf_id)
    step = world.step(d.first_step_id)
    assert (step.state, step.run_id) == ("running", run.id)
    assert step.workspace_id == ws_id
    assert step.input["template"] and step.input["template_sha256"]
    assert len(world.claude.started) == 1
    world.agent.write_plan(d.first_step_id)
    await world.agent.finish(d.first_step_id)
    assert world.step(d.first_step_id).state == "succeeded"
    assert world.open_step(d.wf_id).kind == "plan_gate"
    assert world.question(d.wf_id).kind == "approval"


# --- (4)/(5) build outputs -----------------------------------------------------


def correction_step(world, d):
    packets = [
        {"ref": P1, "severity": "Critical", "file": "a.py", "summary_plain": "x"},
        {"ref": P2, "severity": "Important", "file": "b.py", "summary_plain": "y"},
    ]
    return transitions.close_and_next(
        world.core,
        d.first_step_id,
        "succeeded",
        "build",
        purpose="correction",
        input={
            "correction_set": {
                "source": "review",
                "source_id": "vd_aaaaaaaaaaaa",
                "packets": packets,
            }
        },
    )


async def test_correction_addressed_must_name_each_packet_once(world):
    d = world.deliver()
    sid = correction_step(world, d)
    world.engine.runners["freeze"] = Recorder()
    await world.advance(d.wf_id)
    prompt = world.agent.prompt(sid)
    assert P1 in prompt and P2 in prompt
    assert world.step(sid).input["template"] == "correction-v1"
    bad = [
        {"packet_id": P1, "status": "fixed", "note": ""},
        {"packet_id": P1, "status": "fixed", "note": ""},
        {"packet_id": "vd_aaaaaaaaaaaa/p9", "status": "disputed", "note": ""},
    ]
    world.agent.write_build(sid, addressed=bad)
    await world.agent.finish(sid)
    text = world.claude.sent[-1][1]
    assert world.step(sid).state == "running"
    assert P2 in text  # missing
    assert "duplicate" in text and P1 in text
    assert "vd_aaaaaaaaaaaa/p9" in text  # unknown
    good = [
        {"packet_id": P1, "status": "fixed", "note": ""},
        {"packet_id": P2, "status": "disputed", "note": "b.py is generated"},
    ]
    world.agent.write_build(sid, addressed=good)
    await world.agent.finish(sid)
    assert world.step(sid).state == "succeeded"
    assert world.open_step(d.wf_id).kind == "freeze"


async def test_disputed_packet_needs_a_note(world):
    d = world.deliver()
    sid = correction_step(world, d)
    await world.advance(d.wf_id)
    world.agent.write_build(
        sid,
        addressed=[
            {"packet_id": P1, "status": "fixed", "note": ""},
            {"packet_id": P2, "status": "disputed", "note": " "},
        ],
    )
    await world.agent.finish(sid)
    assert world.step(sid).state == "running"
    assert "disputed" in world.claude.sent[-1][1]


# --- (9) retry_step at each raising site ----------------------------------------


@pytest.mark.parametrize("site", ["start_failed", "rejected", "blockers"])
async def test_retry_step_at_each_raising_site(world, site):
    if site == "start_failed":
        codex_planner = world.persona(
            "CP", role="plan", runtime="codex", capability="read_only"
        )
        d = world.deliver(personas={**world.personas, "plan": codex_planner})
        codex = world.manager.runtimes.pop("codex")
        await world.advance(d.wf_id)
        failed, kind = world.step(d.first_step_id), "plan"
        q = world.question(d.wf_id)
        assert q.body["error_kind"] == "start_failed"
        world.manager.runtimes["codex"] = codex
    elif site == "rejected":
        d = world.deliver()
        await world.advance(d.wf_id)
        for _ in range(3):
            world.agent.write(d.first_step_id, "plan.json", "{not json")
            await world.agent.finish(d.first_step_id)
        failed, kind = world.step(d.first_step_id), "plan"
        q = world.question(d.wf_id)
        assert q.body["error_kind"] == "invalid_output"
    else:
        d, build = await approved(world)
        world.agent.write_build(build.id, blockers=["the staging db is down"])
        await world.agent.finish(build.id)
        failed, kind = world.step(build.id), "build"
        q = world.question(d.wf_id)
        assert q.body["error_kind"] == "blockers"
        assert "the staging db is down" in q.body["detail"]
        assert world.core.get_run(failed.run_id).status == "done"
    assert failed.state == "failed" and "retry_step" in q.body["actions"]
    await world.answer(q.id, {"action": "retry_step", "note": NOTE})
    retry = world.open_step(d.wf_id)
    assert (retry.kind, retry.purpose, retry.state) == (kind, "retry", "running")
    assert retry.input["operator_note"] == NOTE
    prompt = world.agent.prompt(retry.id)
    assert "<<<DATA operator_note" in prompt and NOTE in prompt
    if site == "blockers":  # a build retry resumes the builder's session
        first = world.run_of(failed.id)
        resumed = [s for s, _ in world.claude.resumed if s.run_id == retry.run_id]
        assert resumed and resumed[0].session_id == first.session_id


# --- (7)/(8)/(10) review ----------------------------------------------------------


@pytest.mark.parametrize("claude_b", [True, False])
async def test_review_excludes_builder_accounts(world, claude_b):
    builder = world.persona(
        "B-a",
        role="build",
        runtime="claude",
        capability="build",
        preferred_accounts=("claude-a",),
    )
    reviewer = world.persona(
        "Claude reviewer", role="review", runtime="claude", capability="read_only"
    )
    personas = {**world.personas, "build": builder, "review": reviewer}
    if not claude_b:
        world.config.accounts[:] = [
            a for a in world.config.accounts if a.alias != "claude-b"
        ]
        capacity.sync_accounts(world.core, world.config.accounts)
    d, build, review, _ = await to_review(world, personas=personas)
    assert world.run_of(build.id).account == "claude-a"
    if claude_b:
        run = world.run_of(review.id)
        assert run.account == "claude-b" and review.state == "running"
        assert world.manager.snapshot_of(run).mode == "review"
        ws = records.get_workspace(world.core, review.workspace_id)
        cand = records.get_candidate(world.core, review.input["candidate_id"])
        assert ws.kind == "review" and ws.sha == cand.head_sha
        assert Path(ws.path).name == f"{d.task_id}.c1.review"
        assert git("rev-parse", "HEAD", cwd=Path(ws.path)) == cand.head_sha
    else:
        assert review.state == "waiting_capacity"
        assert world.run_of(review.id) is None
        reason = world.engine.waiting_reason(d.wf_id)
        assert "claude-a: built this delivery" in reason


async def test_review_checklist_is_read_off_the_loop(world, monkeypatch):
    world.push_upstream("docs/review.md", "- check the 409 races\n", "checklist")
    world.config.repos[0] = world.repo.model_copy(
        update={"review": ReviewConfig(checklist="docs/review.md")}
    )
    real = gitops.show_at
    threads: list[threading.Thread] = []

    def spy(*args, **kw):
        threads.append(threading.current_thread())
        return real(*args, **kw)

    monkeypatch.setattr(gitops, "show_at", spy)
    _d, _build, review, _ = await to_review(world)
    assert threads and all(t is not threading.main_thread() for t in threads)
    prompt = world.agent.prompt(review.id)
    assert "check the 409 races" in prompt and "<<<DATA checklist" in prompt


async def test_codex_steps_say_routine_off_by_default(world):
    _d, _build, review, _ = await to_review(world)
    run = world.run_of(review.id)
    assert run.runtime == "codex" and run.account == "codex-a"
    prompt = world.agent.prompt(review.id)
    assert "ask_orchestrator" not in prompt and prompting.ROUTINE_OFF in prompt
    assert review.input["binding"]["reviewed_sha"] in prompt
    assert review.id in prompt
    # The Claude Planner's prompt does mention it.
    assert "ask_orchestrator" in world.claude.started[0][1]


# --- (11) account order -----------------------------------------------------------


async def test_correction_prefers_persona_accounts_then_the_previous_one(world):
    builder = world.persona(
        "B-pref",
        role="build",
        runtime="claude",
        capability="build",
        preferred_accounts=("claude-a",),
    )
    d, build = await approved(world, personas={**world.personas, "build": builder})
    first = world.run_of(build.id)
    assert first.account == "claude-a"
    world.agent.write_build(build.id)
    world.engine.runners["freeze"] = Recorder()
    await world.agent.finish(build.id)
    freeze = world.open_step(d.wf_id)
    # Task 14 would freeze and get corrections back; here the persona now
    # prefers claude-b and the correction opens directly.
    persona_store.patch_persona(
        world.core, builder, {"preferred_accounts": ["claude-b"]}
    )
    packets = [
        {"ref": P1, "severity": "Critical", "file": "a.py", "summary_plain": "x"}
    ]
    corr = transitions.close_and_next(
        world.core,
        freeze.id,
        "succeeded",
        "build",
        purpose="correction",
        input={
            "correction_set": {
                "source": "review",
                "source_id": "vd_aaaaaaaaaaaa",
                "packets": packets,
            }
        },
    )
    await world.advance(d.wf_id)
    run = world.run_of(corr)
    assert run.account == "claude-b"  # the persona's first, then claude-a
    started = [p for s, p in world.claude.started if s.run_id == run.id]
    assert started and "You are continuing the task" in started[0]
    assert P1 in started[0]
    events = [
        ev
        for ev in world.core.events_for("workflow", d.wf_id)
        if ev["kind"] == "step.builder_session"
    ]
    assert events[-1]["mode"] == "handoff" and events[-1]["account"] == "claude-b"


# --- (12) app wiring -------------------------------------------------------------


def test_app_wires_the_engine(config, monkeypatch):
    make_repo(config.repos[0].path)
    recovered, stopped = [], []
    real_stop = e.DeliveryEngine.stop

    def recover(self):
        recovered.append(self)

    async def stop(self):
        stopped.append(self)
        await real_stop(self)

    monkeypatch.setattr(e.DeliveryEngine, "recover", recover)
    monkeypatch.setattr(e.DeliveryEngine, "stop", stop)
    sentinel = object()

    def mono():
        return 1.0

    app, manager = build(
        config,
        runtimes={"claude": FakeRuntime()},
        check_runner=sentinel,
        monotonic=mono,
    )
    engine = app.state.engine
    assert isinstance(engine, e.DeliveryEngine)
    assert manager.workflow_guard is engine
    assert engine.listener in manager.listeners
    assert engine.check_runner is sentinel and engine.monotonic is mono
    assert isinstance(engine.agent_steps, AgentSteps)
    with TestClient(app):
        assert recovered == [engine]
        assert stopped == []
    assert stopped == [engine]


def test_app_default_check_runner_is_never_unsandboxed(config):
    app, _ = build(config, runtimes={"claude": FakeRuntime()})
    from switchboard.workflow.core_steps import ValidateStep

    # fullaccess, a deliberate change: no runner is injected; the validate
    # step picks per repo (this config pins full_access: false)
    engine = app.state.engine
    assert engine.check_runner is None
    runner = ValidateStep(engine).runner(config.repos[0].alias)
    assert type(runner).__name__ in ("SandboxCheckRunner", "RefusingCheckRunner")
    config.repos[0].full_access = True
    full = ValidateStep(engine).runner(config.repos[0].alias)
    assert type(full).__name__ == "FullAccessCheckRunner"
    # end fullaccess


async def test_engine_recover_kicks_without_awaiting(world):
    d = world.deliver()
    gate = asyncio.Event()

    class Blocking:
        async def start(self, view, step):
            await gate.wait()

    world.engine.agent_steps = Blocking()
    world.engine.recover()  # returns at once: only kicks
    await asyncio.sleep(0)
    assert world.step(d.first_step_id).state == "pending"
    gate.set()
    await world.settle()
