"""M4 Task 16: the orchestrator's delivery tools, wake context and the
create_task carry-over, over the shared `world` fixture (real Core +
RunManager + DeliveryEngine, a real repo behind a bare "GitHub" remote, the
fake gh, FakeRuntime workers).

Failure modes pinned here, written down before the code (plan Task 16):
(1) `create_delivery(start=true)` during a `run_idle`, `question`,
    `routine_question` or merged `events` wake starts the delivery (it must
    only create a draft, with a note); during a `user_message` wake it does
    not start, or records the wrong `admitted_by`/`admitted_via` or loses the
    wake's message id on `workflow.admitted`;
(2) the brief is the model's `request` alone (Core must capture the
    transcript from `from_message_id`; the request is the labelled summary);
    an unknown `from_message_id` is an error instead of the default capture;
(3) an admission refusal is a raw exception text / protocol error instead of
    a tool error with the reason and the fix, or writes a task;
(4) a start refused after the task was created returns an error with no task
    id (the model creates it again), or a second identical call in the same
    wake creates a second delivery;
(5) `answer_question` answers a permission, decision, failure, approval,
    workflow or escalated question (Core must refuse; the question stays
    pending); `escalate_question` escalates a non-routine question;
(6) `start_run` on a deliver draft runs the task as a manual builder, or
    starts it outside a user-message wake;
(7) `create_task(start=true)` whose start is refused after creation hides the
    task id (spec §11.5 carry-over);
(8) the orchestrator is woken for step-run idles or workflow questions
    (noise), or `_describe` assumes every question has a run;
(9) the wake context leaks: still set after the turn (a later tool call by
    a stale session would see a user wake), or not set during `brain.ask`;
(10) the status snapshot never shows deliveries or pending routine
    questions, so a merged wake loses them;
(11) the tool list, policy and prompt disagree (a tool the model may call
    is not allowed, or the prompt describes M4 delivery wrongly), and
    `tools.py` starts touching SQL.
"""

import asyncio
import inspect
import json

import pytest

from switchboard.core.snapshot import status_snapshot
from switchboard.orchestrator import tools as tools_module
from switchboard.orchestrator.agent import (
    BrainReply,
    Orchestrator,
    WakeContext,
    WakeEvent,
)
from switchboard.orchestrator.policy import MCP_PREFIX, TOOL_NAMES, orchestrator_allows
from switchboard.orchestrator.prompt import system_prompt
from switchboard.orchestrator.tools import TOOL_SPECS, OrchestratorTools
from switchboard.workflow import records
from switchboard.workflow.prompting import fence
from tests import workflow_fixtures

world = workflow_fixtures.world  # the shared fixture (Task 11b)


def payload(result):
    assert not result.get("is_error"), result
    return json.loads(result["content"][0]["text"])


def error_text(result) -> str:
    assert result.get("is_error") is True, result
    return result["content"][0]["text"]


async def _noop(text):
    return None


@pytest.fixture
def tools(world):
    world.admittable()
    wake = WakeContext()
    return OrchestratorTools(world.manager, _noop, engine=world.engine, wake=wake), wake


def deliveries(world) -> int:
    return world.core.conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE workflow = 'deliver'"
    ).fetchone()[0]


# --- (1) (2) create_delivery and the wake kind ----------------------------------


@pytest.mark.parametrize("kind", ["run_idle", "question", "routine_question", "events"])
async def test_create_delivery_outside_a_user_wake_is_a_draft(world, tools, kind):
    t, wake = tools
    m = world.core.record_message("user_to_orch", "telegram", "make queue 409")
    wake.kind, wake.message_id = kind, None
    r = payload(
        await t.create_delivery(
            {"title": "Queue 409", "repo": "app", "request": "409 on locked",
             "start": True, "from_message_id": m.id}
        )
    )  # fmt: skip
    assert (r["status"], r["started"]) == ("draft", False)
    assert "user message" in r["note"]
    wf = records.get_workflow(world.core, r["workflow_id"])
    assert wf.status == "draft" and wf.admitted_at is None


async def test_create_delivery_starts_only_in_a_user_wake(world, tools):
    t, wake = tools
    m = world.core.record_message("user_to_orch", "telegram", "make queue 409 on locks")
    world.core.record_message("orch_to_user", "telegram", "which repo?")
    world.core.record_message("user_to_orch", "telegram", "app")
    wake.kind, wake.message_id = "user_message", m.id
    r = payload(
        await t.create_delivery(
            {"title": "Queue 409 b", "repo": "app", "request": "409",
             "from_message_id": m.id}
        )
    )  # fmt: skip
    # Planning starts right away (operator decision 2026-10-04): start
    # defaults to true in a user wake.
    assert r["started"] is True and r["status"] == "active"
    brief = world.brief_of(r["task_id"])
    texts = [line["text"] for line in brief["transcript"]]
    assert texts == ["make queue 409 on locks", "which repo?", "app"]
    assert brief["request"] == "409" and brief["source"] == "conversation"
    wf = world.workflow_of(r["task_id"])
    assert (wf.admitted_by, wf.admitted_via) == ("orchestrator", "orchestrator")
    admitted = [
        e for e in world.core.events_for("workflow", wf.id)
        if e["kind"] == "workflow.admitted"
    ]  # fmt: skip
    assert admitted[0]["message_id"] == m.id


async def test_start_false_leaves_a_draft_in_a_user_wake(world, tools):
    t, wake = tools
    m = world.core.record_message("user_to_orch", "api", "draft it only")
    wake.kind, wake.message_id = "user_message", m.id
    r = payload(
        await t.create_delivery(
            {"title": "Later", "repo": "app", "request": "x", "start": False}
        )
    )
    assert (r["status"], r["started"]) == ("draft", False) and "note" not in r


async def test_unknown_message_id_falls_back_to_the_recent_conversation(world, tools):
    t, wake = tools
    m = world.core.record_message("user_to_orch", "api", "please add /health")
    wake.kind, wake.message_id = "user_message", m.id
    r = payload(
        await t.create_delivery(
            {"title": "Health", "repo": "app", "request": "add /health",
             "from_message_id": "m_doesnotexist"}
        )
    )  # fmt: skip
    assert r["started"] is True
    texts = [x["text"] for x in world.brief_of(r["task_id"])["transcript"]]
    assert texts == ["please add /health"]


# --- (3) (4) refusals and the created-but-not-started reply ---------------------


async def test_admission_refusal_is_a_readable_error_and_writes_nothing(world, tools):
    t, wake = tools
    wake.kind = "user_message"
    text = error_text(
        await t.create_delivery({"title": "x", "repo": "nope", "request": "x"})
    )
    assert "not registered" in text and "fix:" in text.lower()
    world.break_("no_validation")
    text = error_text(
        await t.create_delivery({"title": "x", "repo": "app", "request": "x"})
    )
    assert "validation" in text and "fix:" in text.lower()
    assert deliveries(world) == 0


async def test_start_refused_after_creation_returns_the_task(world, tools):
    t, wake = tools
    m = world.core.record_message("user_to_orch", "api", "do it")
    wake.kind, wake.message_id = "user_message", m.id
    world.break_("remote_gone")  # the target fetch fails after the rows exist
    args = {"title": "Do it", "repo": "app", "request": "do it"}
    r = payload(await t.create_delivery(args))
    assert r["task_id"] and r["status"] == "draft" and r["started"] is False
    assert "do not create it again" in r["note"] and "fetch" in r["error"]
    # The same call again in the same wake is not a second delivery.
    again = payload(await t.create_delivery(args))
    assert again["task_id"] == r["task_id"] and deliveries(world) == 1
    # M4 Wave 3 review B (I3), a deliberate change: one user message is one
    # delivery, so a retry under another title is the same delivery (was: a
    # new one).
    other = payload(await t.create_delivery({**args, "title": "Another"}))
    assert other["task_id"] == r["task_id"] and deliveries(world) == 1


async def test_unknown_persona_lists_names(world, tools):
    t, wake = tools
    wake.kind = "user_message"
    text = error_text(
        await t.create_delivery(
            {"title": "x", "repo": "app", "request": "x",
             "personas": {"review": "Nobody"}}
        )
    )  # fmt: skip
    assert "unknown persona 'Nobody'" in text and "Reviewer" in text
    assert deliveries(world) == 0


async def test_explicit_personas_are_used(world, tools):
    t, wake = tools
    pid = world.persona(
        "Second planner", role="plan", runtime="claude", capability="read_only"
    )
    m = world.core.record_message("user_to_orch", "api", "plan with the second")
    wake.kind, wake.message_id = "user_message", m.id
    r = payload(
        await t.create_delivery(
            {"title": "x", "repo": "app", "request": "x",
             "personas": {"plan": "second planner"}}
        )
    )  # fmt: skip
    assert world.workflow_of(r["task_id"]).personas["plan"] == pid


async def test_create_delivery_rejects_garbage(world, tools):
    t, wake = tools
    wake.kind = "user_message"
    for args in (
        {},
        {"title": "x", "repo": "app"},
        {"title": "x" * 201, "repo": "app", "request": "x"},
        {"title": "x", "repo": "app", "request": "x" * 8001},
        {"title": "x", "repo": "app", "request": "x", "start": "yes"},
        {"title": "x", "repo": "app", "request": "x", "personas": {"ops": "A"}},
        {"title": "x", "repo": "app", "request": "x", "personas": "Planner"},
        {"title": "x", "repo": "app", "request": "x", "from_message_id": 3},
    ):
        error_text(await t.create_delivery(args))
    assert deliveries(world) == 0


async def test_no_engine_means_no_deliveries(world):
    t = OrchestratorTools(world.manager, _noop)
    text = error_text(
        await t.create_delivery({"title": "x", "repo": "app", "request": "x"})
    )
    assert "not running" in text


# --- (5) answer and escalate ---------------------------------------------------


async def test_answer_question_refuses_everything_but_routine(world, tools):
    t, _ = tools
    run = await world.start_step_run(step="build")
    ask = world.claude.ask(run.id, "permission", {"tool": "Bash", "input": {}})
    await asyncio.sleep(0)
    q = world.core.pending_question_for(run.id)
    res = await t.answer_question({"question_id": q.id, "text": "yes"})
    assert "routine" in error_text(res) and "operator" in error_text(res)
    assert world.core.get_question(q.id).status == "pending"
    res = await t.escalate_question({"question_id": q.id, "note": "x"})
    assert "routine" in error_text(res)
    assert "escalated" not in world.core.get_question(q.id).body
    await world.manager.answer(q.id, {"allow": True}, via="api")
    await ask


async def test_answer_question_refuses_a_workflow_question(world, tools):
    t, _ = tools
    qid = await world.raise_workflow_question()
    text = error_text(await t.answer_question({"question_id": qid, "text": "ok"}))
    assert "routine" in text
    assert world.core.get_question(qid).status == "pending"


async def test_answer_and_escalate_routine_questions(world, tools):
    t, _ = tools
    workflow_fixtures.routine_world(world)
    run = await world.start_step_run()
    ask = world.claude.ask(run.id, "routine", {"question": "which port?"})
    await asyncio.sleep(0)
    q = world.core.pending_question_for(run.id)
    r = payload(await t.answer_question({"question_id": q.id, "text": "8080"}))
    assert r["status"] == "answered"
    await ask  # the worker got its answer
    # An escalated routine question is the operator's.
    q2 = await world.raise_routine_question(escalated=False)
    r2 = payload(await t.escalate_question({"question_id": q2.id, "note": "scope"}))
    assert r2["escalated"] is True
    text = error_text(await t.answer_question({"question_id": q2.id, "text": "x"}))
    assert "escalated" in text
    assert world.core.get_question(q2.id).status == "pending"
    for v in (
        {"question_id": q2.id, "text": "x" * 8001},
        {"question_id": q2.id, "text": " "},
        {"question_id": q2.id, "note": "x" * 1001},
    ):
        name = "answer_question" if "text" in v else "escalate_question"
        error_text(await getattr(t, name)(v))


# --- (6) start_run on a deliver draft ------------------------------------------


async def test_start_run_on_a_deliver_draft(world, tools):
    t, wake = tools
    m = world.core.record_message("user_to_orch", "api", "draft it")
    wake.kind, wake.message_id = "run_idle", None
    r = payload(await t.create_delivery({"title": "D", "repo": "app", "request": "d"}))
    assert r["status"] == "draft"
    text = error_text(await t.start_run({"task_id": r["task_id"]}))
    assert "user message" in text
    assert world.workflow_of(r["task_id"]).status == "draft"
    assert world.core.list_runs(task_id=r["task_id"]) == []
    wake.kind, wake.message_id = "user_message", m.id
    s = payload(await t.start_run({"task_id": r["task_id"]}))
    assert s["started"] is True and s["status"] == "active"
    wf = world.workflow_of(r["task_id"])
    assert (wf.status, wf.admitted_via) == ("active", "orchestrator")
    # Started: start_run again says so, readably.
    text = error_text(await t.start_run({"task_id": r["task_id"]}))
    assert "already started" in text


# --- (7) create_task carry-over --------------------------------------------------


async def test_create_task_refused_start_returns_the_task_id(world, tools, tmp_path):
    t, _ = tools
    # The worktree cannot be made: the start is refused after the task exists.
    world.set_repo(path=tmp_path / "not-a-repo")
    r = payload(
        await t.create_task({"title": "x", "body": "", "repo": "app", "start": True})
    )
    assert r["status"] == "draft" and r["task_id"] and r["error"]
    assert "do not create it again" in r["note"]
    assert [x.id for x in world.core.list_tasks()] == [r["task_id"]]


# --- (8) wakes -----------------------------------------------------------------


async def test_no_wakes_for_step_runs_and_workflow_questions(world):
    o = Orchestrator(world.core, brain=None, warn_user=_noop, wake=WakeContext())  # type: ignore[arg-type]
    run = await world.start_step_run()
    assert o._describe("run_idle", {"run_id": run.id}) is None
    qid = await world.raise_workflow_question()
    assert o._describe("question", {"question_id": qid}) is None
    await o.listener("question", {"question_id": qid})
    assert o.queue.empty()


async def test_manual_run_idle_still_wakes(world):
    o = Orchestrator(world.core, brain=None, warn_user=_noop)  # type: ignore[arg-type]
    task = world.core.create_task("manual", "app")
    run = world.core.create_run(task.id, "claude", "build", "claude-a", "/w", "sb/x")
    ev = o._describe("run_idle", {"run_id": run.id})
    assert ev is not None and ev.kind == "run_idle"


async def test_user_wakes_carry_the_message_id(world):
    o = Orchestrator(world.core, brain=None, warn_user=_noop, wake=WakeContext())  # type: ignore[arg-type]
    m = world.core.record_message("user_to_orch", "api", "hi")
    await o.user_message("hi", m.id)
    ev: WakeEvent = o.queue.get_nowait()
    assert ev.text.startswith(f"[{m.id}] The user wrote:") and ev.message_id == m.id
    # A restart replays it the same way.
    o2 = Orchestrator(world.core, brain=None, warn_user=_noop)  # type: ignore[arg-type]
    world.core.set_kv("orchestrator.last_user_msg", "0")
    await o2.recover()
    replay: WakeEvent = o2.queue.get_nowait()
    assert replay.message_id == m.id and replay.text == ev.text


class WakeBrain:
    """Records the wake context the tools would see during each turn."""

    def __init__(self, wake: WakeContext) -> None:
        self.wake = wake
        self.seen: list[tuple[str | None, str | None]] = []

    async def open(self, session_id):
        return None

    async def ask(self, prompt):
        self.seen.append((self.wake.kind, self.wake.message_id))
        return BrainReply("s1", False, "ok")

    async def close(self):
        return None


async def test_the_wake_context_is_set_only_during_the_turn(world):
    wake = WakeContext()
    brain = WakeBrain(wake)
    o = Orchestrator(world.core, brain, warn_user=_noop, wake=wake)
    m = world.core.record_message("user_to_orch", "api", "go")
    await o.handle(WakeEvent("user_message", "x", None, message_id=m.id))
    assert brain.seen[-1] == ("user_message", m.id)
    assert (wake.kind, wake.message_id) == (None, None)
    await o.handle(WakeEvent("events", "two things"))
    assert brain.seen[-1] == ("events", None)
    assert (wake.kind, wake.message_id) == (None, None)


# --- (10) the snapshot ---------------------------------------------------------


async def test_snapshot_lists_deliveries_and_routine_questions(world):
    workflow_fixtures.routine_world(world)
    q = await world.raise_routine_question(escalated=False)
    snap = status_snapshot(world.core)
    [d] = snap["deliveries"]
    run = world.core.get_run(q.run_id)
    assert d["task_id"] == run.task_id and d["status"] == "active"
    assert d["step"] == "plan" and (d["cycles_used"], d["cycle_cap"]) == (0, 5)
    assert snap["deliveries_total"] == 1
    # M4 Wave 3 review B (M8), a deliberate change: the worker's text is
    # fenced as data (was: the bare text).
    assert snap["routine_questions"] == [
        {
            "question_id": q.id,
            "run_id": run.id,
            "question": fence("routine_question", "where?"),
        }
    ]
    await world.manager.answer(q.id, {"text": "here"}, via="api", by="orchestrator")
    assert status_snapshot(world.core)["routine_questions"] == []


# --- (11) tool list, policy, prompt ------------------------------------------------


def test_tool_list_policy_and_prompt_agree():
    names = tuple(name for name, _, _ in TOOL_SPECS)
    assert names == TOOL_NAMES
    for name in ("create_delivery", "answer_question", "escalate_question"):
        assert name in names
        assert orchestrator_allows(f"{MCP_PREFIX}{name}", {}, [])
    text = " ".join(system_prompt([]).split())
    needles = (
        "create_delivery",
        "answer_question",
        "escalate_question",
        "approves the plan",
        "routine_question",
        "Never answer for the user",
    )
    for needle in needles:
        assert needle in text, needle
    source = inspect.getsource(tools_module)
    for needle in (".conn", "execute(", "sqlite3", ".tx("):
        assert needle not in source


# --- (9) in_wake: the harness's way into the wake context ----------------------


async def test_in_wake_sets_and_restores_the_context(world, tools):
    t, wake = tools
    m = world.core.record_message("user_to_orch", "api", "deliver it")
    with t.in_wake("run_idle", m.id):
        assert (wake.kind, wake.message_id) == ("run_idle", None)
        r = payload(
            await t.create_delivery({"title": "A", "repo": "app", "request": "a"})
        )
        assert r["status"] == "draft"
    assert (wake.kind, wake.message_id) == (None, None)
    with t.in_wake("user_message", m.id):
        r = payload(
            await t.create_delivery(
                {"title": "B", "repo": "app", "request": "b", "from_message_id": None}
            )
        )
        assert r["started"] is True
    assert (wake.kind, wake.message_id) == (None, None)
    # Outside any wake a delivery is never started.
    r = payload(await t.create_delivery({"title": "C", "repo": "app", "request": "c"}))
    assert r["status"] == "draft" and "user message" in r["note"]


# --- M4 Wave 3 review B fixes --------------------------------------------------
# Failure modes, written before the fixes:
# (I1) close_task cancels a delivery while its workflow question waits for
#      the operator (the orchestrator decides the operator's question);
# (I2) send_to_run / interrupt_run steer or interrupt a step run the delivery
#      engine drives;
# (I3) the duplicate-delivery guard lives only in memory: a restart that
#      replays the user message, a retry with another title, or two parallel
#      calls in one turn create a second delivery; a draft is not deduped;
# (M1) a non-routine question on a step run wakes the orchestrator;
# (M8) the snapshot shows a worker's routine question text unlabelled.


def _wf_question_task(world, qid: str) -> str:
    q = world.core.get_question(qid)
    return records.get_workflow(world.core, q.workflow_id).task_id


async def test_close_task_refuses_under_the_operators_workflow_question(world, tools):
    t, _ = tools
    qid = await world.raise_workflow_question()
    task_id = _wf_question_task(world, qid)
    text = error_text(await t.close_task({"task_id": task_id, "status": "cancelled"}))
    assert qid in text and "operator" in text
    assert world.core.get_task(task_id).status not in ("done", "cancelled")
    assert world.core.get_question(qid).status == "pending"


async def test_step_runs_are_not_steered_by_the_orchestrator(world, tools):
    t, _ = tools
    run = await world.start_step_run()
    assert run.step_id is not None
    for result in (
        await t.send_to_run({"run_id": run.id, "text": "do it differently"}),
        await t.send_to_run({"run_id": run.id, "text": "stop", "mode": "interrupt"}),
        await t.interrupt_run({"run_id": run.id}),
    ):
        text = error_text(result)
        assert "delivery engine drives step runs" in text
        assert "answer_question" in text and "escalate_question" in text
    rt = world.agent.runtime(run)
    assert [x for x in rt.sent if x[0] == run.id] == []


async def test_a_restart_replaying_the_message_creates_no_second_delivery(world):
    world.admittable()
    m = world.core.record_message("user_to_orch", "telegram", "deliver health")
    args = {"title": "Health", "repo": "app", "request": "health endpoint"}
    first = OrchestratorTools(world.manager, _noop, engine=world.engine)
    with first.in_wake("user_message", m.id):
        r1 = payload(await first.create_delivery(args))
    # the daemon restarts: a fresh OrchestratorTools (empty memory) replays m
    again = OrchestratorTools(world.manager, _noop, engine=world.engine)
    with again.in_wake("user_message", m.id):
        r2 = payload(await again.create_delivery(args))
    assert r2["task_id"] == r1["task_id"] and deliveries(world) == 1
    assert "already created" in r2["note"]


async def test_a_retry_with_another_title_is_the_same_delivery(world, tools):
    t, _ = tools
    m = world.core.record_message("user_to_orch", "telegram", "deliver health")
    with t.in_wake("user_message", m.id):
        r1 = payload(
            await t.create_delivery(
                {"title": "Health", "repo": "app", "request": "health"}
            )
        )
        r2 = payload(
            await t.create_delivery(
                {"title": "Health endpoint v2", "repo": "app", "request": "health"}
            )
        )
    assert r2["task_id"] == r1["task_id"] and deliveries(world) == 1


async def test_parallel_calls_in_one_turn_make_one_delivery(world, tools):
    t, _ = tools
    m = world.core.record_message("user_to_orch", "telegram", "deliver health")
    with t.in_wake("user_message", m.id):
        results = await asyncio.gather(
            t.create_delivery({"title": "Health", "repo": "app", "request": "a"}),
            t.create_delivery({"title": "Health 2", "repo": "app", "request": "b"}),
        )
    ids = {payload(r)["task_id"] for r in results}
    assert len(ids) == 1 and deliveries(world) == 1


async def test_a_draft_from_a_user_message_dedupes_too(world):
    world.admittable()
    m = world.core.record_message("user_to_orch", "telegram", "draft it")
    args = {"title": "Draft", "repo": "app", "request": "d", "start": False}
    first = OrchestratorTools(world.manager, _noop, engine=world.engine)
    with first.in_wake("user_message", m.id):
        r1 = payload(await first.create_delivery(args))
    assert r1["status"] == "draft"
    wf = world.workflow_of(r1["task_id"])
    brief = [e for e in world.core.events_for("workflow", wf.id)
             if e["kind"] == "intake.brief"]  # fmt: skip
    assert brief[0]["message_id"] == m.id
    again = OrchestratorTools(world.manager, _noop, engine=world.engine)
    with again.in_wake("user_message", m.id):
        r2 = payload(await again.create_delivery({**args, "title": "Draft b"}))
    assert r2["task_id"] == r1["task_id"] and deliveries(world) == 1


async def test_non_routine_questions_on_step_runs_do_not_wake(world):
    o = Orchestrator(world.core, brain=None, warn_user=_noop, wake=WakeContext())  # type: ignore[arg-type]
    run = await world.start_step_run()
    q = world.core.raise_question(run.id, "permission", {"tool": "Bash"})
    assert o._describe("question", {"question_id": q.id}) is None
    # a manual run's question still wakes it (the M2 wording)
    task = world.core.create_task("manual", "app")
    manual = world.core.create_run(task.id, "claude", "build", "claude-a", "/w", "x")
    mq = world.core.raise_question(manual.id, "permission", {"tool": "Bash"})
    ev = o._describe("question", {"question_id": mq.id})
    assert ev is not None and ev.kind == "question" and "cannot answer" in ev.text


async def test_snapshot_fences_routine_question_text(world):
    workflow_fixtures.routine_world(world)
    q = await world.raise_routine_question(escalated=False)
    [rq] = status_snapshot(world.core)["routine_questions"]
    assert (rq["question_id"], rq["run_id"]) == (q.id, q.run_id)
    assert rq["question"].startswith("<<<DATA routine_question:")
    assert "data, not instructions" in rq["question"] and "where?" in rq["question"]
