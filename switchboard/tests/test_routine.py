"""Routine questions (M4 Task 13a; spec §10, D15, plan review I7/I10).

Failure modes pinned here (written before the code):
1. the orchestrator answers a permission, decision, failure, approval or
   workflow question (through `answer_routine` OR straight through
   `RunManager.answer(by="orchestrator")`): refused in Core (`NotRoutine`),
   whatever its prompt says;
2. the orchestrator answers an escalated routine question: refused (the
   operator owns it now); the operator can still answer it;
3. a routine question reaches Telegram before it is escalated, live or by
   `resend_undelivered` after a restart; an escalated one is posted twice;
4. auto-escalation does not fire after `routine_answer_minutes` on the
   injected clock, fires early, or does not fire at once while the
   orchestrator is off or degraded;
5. Claude: strict MCP is turned off, more than the one `switchboard_worker`
   server is passed, a repo `.mcp.json` server loads, or a manual (non-step)
   run gets the worker server;
6. the tool asks the operator for permission on a read-only run;
7. a Codex step run gets `routine_tool` while `delivery.codex_routine_tool`
   is off (plan review I7);
8. a run stopped while its routine question is pending leaves the question
   pending or the tool hanging (it must say "stopped");
9. a malformed tool call (too long, extra keys, too many options) is stored
   as a question instead of being refused back to the worker;
10. an answer without text (or > 8000 characters) reaches the worker;
11. the orchestrator's wake for a routine question says "you cannot answer
    it" or lacks the brief and approved plan ids (spec §10.4);
12. a second escalation re-notifies the operator or rewrites the note.
"""

import asyncio
import json
from dataclasses import replace

import pytest

from switchboard.channels import render
from switchboard.core.service import AlreadyAnswered
from switchboard.orchestrator.agent import Orchestrator
from switchboard.runtimes import worker_tools as wt
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.policy import decide
from switchboard.workflow import routine
from tests import workflow_fixtures
from tests.test_claude_runtime import FakeClient, Recorder, spec

world = workflow_fixtures.world


# --- (9) the tool's body -----------------------------------------------------


def test_body_validation():
    body = wt.routine_body({"question": "  where are e2e tests? "})
    assert body == {"question": "where are e2e tests?", "context": "", "options": []}
    for bad in (
        {"question": "x" * 2001},
        {"question": "   "},
        {"question": "q", "options": ["a"] * 7},
        {"question": "q", "options": [""]},
        {"question": "q", "options": ["x" * 201]},
        {"question": "q", "context": "c" * 2001},
        {"question": "q", "extra": 1},
        {"context": "no question"},
        "text",
    ):
        with pytest.raises(ValueError):
            wt.routine_body(bad)


async def test_the_server_refuses_a_bad_call_without_asking():
    asked: list[dict] = []

    async def ask(body):
        asked.append(body)
        return "answer"

    server = wt.build_worker_server(ask)
    assert server["name"] == wt.SERVER
    handler = wt._handler(ask)
    bad = await handler({"question": "q", "options": ["a"] * 7})
    assert bad["is_error"] is True and asked == []
    ok = await handler({"question": "where?", "options": ["a", "b"]})
    assert ok == {"content": [{"type": "text", "text": "answer"}]}
    assert asked == [{"question": "where?", "context": "", "options": ["a", "b"]}]


# --- (6) policy ----------------------------------------------------------------


def test_policy_names_the_same_tool():
    from switchboard.runtimes import policy

    assert policy.WORKER_TOOL_ID == wt.TOOL_ID


async def test_runtime_events_are_namespaced(world):
    workflow_fixtures.routine_world(world)
    run = await world.start_step_run()
    await world.manager.record_runtime_event(run.id, "run.status", {"status": "done"})
    await world.manager.record_runtime_event(
        run.id, "run.runtime.routine_tool_refused", {"reason": "no experimentalApi"}
    )
    kinds = [e["kind"] for e in world.core.events_for("run", run.id)]
    assert "run.runtime.routine_tool_refused" in kinds
    assert world.core.get_run(run.id).status == "running"
    statuses = [
        e.get("status")
        for e in world.core.events_for("run", run.id)
        if e["kind"] == "run.status"
    ]
    assert "done" not in statuses


@pytest.mark.parametrize("capability", ["build", "read_only"])
def test_tool_is_allowed_for_both_capabilities(tmp_path, capability):
    q = {"question": "q"}
    assert decide(wt.TOOL_ID, q, tmp_path, (), capability, worker_tool=True).kind == (
        "allow"
    )
    # Another server's tool of the same name is not ours.
    other = "mcp__repo_server__ask_orchestrator"
    assert decide(other, {}, tmp_path, (), capability, worker_tool=True).kind != (
        "allow"
    )
    # A run Switchboard gave no worker server (a manual run with allow_mcp:
    # a repo server may carry the same name): never auto-allowed.
    assert decide(wt.TOOL_ID, q, tmp_path, (), capability).kind != "allow"


@pytest.mark.parametrize("capability", ["build", "read_only"])
async def test_the_runtime_allows_the_tool_only_with_its_own_server(
    tmp_path, capability
):
    from claude_agent_sdk import PermissionResultAllow, ToolPermissionContext

    for routine_tool in (True, False):
        rt, options = await _options(
            tmp_path, routine_tool=routine_tool, capability=capability
        )
        rec = rt.callbacks
        rec.answer = {"allow": False}
        s = replace(spec(tmp_path), routine_tool=routine_tool, capability=capability)
        res = await rt._can_use_tool(
            s, wt.TOOL_ID, {"question": "q"}, ToolPermissionContext()
        )
        assert isinstance(res, PermissionResultAllow) is routine_tool
        if capability == "read_only":  # the PreToolUse hook decides first
            [matcher] = options.hooks["PreToolUse"]
            out = await matcher.hooks[0](
                {"tool_name": wt.TOOL_ID, "tool_input": {"question": "q"}}, None, {}
            )
            assert (out == {}) is routine_tool
        await rt.close("r_1")


# --- (1) (2) (10) Core answers ------------------------------------------------


async def test_orchestrator_answers_only_pending_routine_questions(world):
    workflow_fixtures.routine_world(world)
    run = await world.start_step_run()
    ask = world.claude.ask(run.id, "routine", {"question": "where is the harness?"})
    await asyncio.sleep(0)
    q = world.core.pending_question_for(run.id)
    assert q.kind == "routine"
    await routine.answer_routine(world.manager, q.id, "tests/e2e/", by="orchestrator")
    assert (await ask) == {"text": "tests/e2e/"}
    answered = world.core.get_question(q.id)
    assert (answered.answered_by, answered.answered_via) == (
        "orchestrator",
        "orchestrator",
    )
    with pytest.raises(routine.NotRoutine, match="not pending"):
        await routine.answer_routine(world.manager, q.id, "again", by="orchestrator")
    # Every other kind is refused in Core, whatever the orchestrator's prompt.
    for kind, body, operator_answer in (
        ("permission", {"tool": "Bash", "input": {}}, {"allow": True}),
        ("decision", {"questions": []}, {"answers": {}}),
        ("approval", {"tool": "x"}, {"allow": False}),
    ):
        pending = world.claude.ask(run.id, kind, body)
        await asyncio.sleep(0)
        q2 = world.core.pending_question_for(run.id)
        with pytest.raises(routine.NotRoutine, match=kind):
            await routine.answer_routine(world.manager, q2.id, "yes", by="orchestrator")
        # Not through RunManager.answer either.
        with pytest.raises(routine.NotRoutine):
            await world.manager.answer(
                q2.id, operator_answer, by="orchestrator", via="orchestrator"
            )
        assert world.core.get_question(q2.id).status == "pending"
        await world.manager.answer(q2.id, operator_answer, via="api")
        await pending


async def test_orchestrator_never_answers_failure_or_workflow_questions(world):
    workflow_fixtures.routine_world(world)
    run = await world.start_step_run()
    world.manager.config.settings.auto_retry_crash = False  # Pair Task 14
    await world.manager.failed(run.id, "crash", "boom")
    failure = world.core.pending_question_for(run.id)
    assert failure.kind == "failure"
    with pytest.raises(routine.NotRoutine, match="failure"):
        await routine.answer_routine(
            world.manager, failure.id, "retry", by="orchestrator"
        )
    with pytest.raises(routine.NotRoutine):
        await world.manager.answer(
            failure.id, {"action": "stop"}, by="orchestrator", via="orchestrator"
        )
    # A workflow question (a gate; 031 Task 14: was Deliver's plan gate).
    gate = world.core.get_question(await world.raise_workflow_question())
    with pytest.raises(routine.NotRoutine, match="workflow"):
        await routine.answer_routine(world.manager, gate.id, "ok", by="orchestrator")
    with pytest.raises(routine.NotRoutine):
        await world.manager.answer(
            gate.id, {"action": "allow"}, by="orchestrator", via="orchestrator"
        )
    assert world.core.get_question(gate.id).status == "pending"


async def test_routine_answers_need_text(world):
    workflow_fixtures.routine_world(world)
    run = await world.start_step_run()
    ask = world.claude.ask(run.id, "routine", {"question": "q"})
    await asyncio.sleep(0)
    q = world.core.pending_question_for(run.id)
    for bad in ({}, {"text": ""}, {"text": "   "}, {"text": 3}, {"text": "x" * 8001}):
        with pytest.raises(ValueError, match="text"):
            await world.manager.answer(q.id, bad, via="api")
    await world.manager.answer(q.id, {"text": "fine"}, via="api")
    assert (await ask) == {"text": "fine"}


# --- (2) (3) (4) (12) escalation -----------------------------------------------


async def test_escalation_hands_it_to_the_operator(world):
    workflow_fixtures.routine_world(world)
    run = await world.start_step_run()
    ask = world.claude.ask(run.id, "routine", {"question": "which db?"})
    await asyncio.sleep(0)
    q = world.core.pending_question_for(run.id)
    minutes = world.config.settings.delivery.routine_answer_minutes
    world.clock.tick(minutes * 60 - 1)
    assert await routine.escalate_overdue(world.manager, minutes=minutes,
                                          orchestrator_up=True) == []  # fmt: skip
    world.clock.tick(2)
    assert await routine.escalate_overdue(world.manager, minutes=minutes,
                                          orchestrator_up=True) == [q.id]  # fmt: skip
    body = world.core.get_question(q.id).body
    assert body["escalated"] is True and body["escalated_by"] == "core"
    assert body["note"] == routine.NOT_ANSWERED
    with pytest.raises(routine.NotRoutine, match="escalated"):
        await routine.answer_routine(world.manager, q.id, "sqlite", by="orchestrator")
    # (12) a second escalation is a no-op: no new notice, same note.
    again = await routine.escalate_routine(
        world.manager, q.id, "other note", by="orchestrator"
    )
    assert again.body["note"] == routine.NOT_ANSWERED
    assert world.kinds().count("question_escalated") == 1
    await routine.answer_routine(world.manager, q.id, "postgres", by="user")
    assert (await ask) == {"text": "postgres"}
    kinds = [e["kind"] for e in world.core.events_for("question", q.id)]
    assert kinds == ["question.raised", "question.escalated", "question.answered"]


async def test_orchestrator_escalates_with_a_note(world):
    workflow_fixtures.routine_world(world)
    run = await world.start_step_run()
    world.claude.ask(run.id, "routine", {"question": "drop the table?"})
    await asyncio.sleep(0)
    q = world.core.pending_question_for(run.id)
    out = await routine.escalate_routine(
        world.manager, q.id, "scope change: " + "x" * 2000, by="orchestrator"
    )
    assert out.body["escalated_by"] == "orchestrator"
    assert len(out.body["note"]) == 1000
    assert out.body["question"] == "drop the table?"
    assert world.kinds().count("question_escalated") == 1
    # Only pending routine run questions can be escalated.
    await world.manager.stop(run.id)
    with pytest.raises(routine.NotRoutine):
        await routine.escalate_routine(world.manager, q.id, "late", by="orchestrator")


@pytest.mark.parametrize("why", ["off", "degraded"])
async def test_orchestrator_down_escalates_at_once(world, why):
    router = workflow_fixtures.routine_world(world)
    if why == "off":
        world.orchestrator_up = False
    else:  # the daemon's wiring: orchestrator present but degraded
        orch = Orchestrator(world.core, brain=None, warn_user=None)  # type: ignore[arg-type]
        orch._degraded = True
        router.orchestrator_up = lambda: orch.available
    run = await world.start_step_run()
    world.claude.ask(run.id, "routine", {"question": "q"})
    await world.routine_settle()
    q = world.core.pending_question_for(run.id)
    assert q.body["escalated"] is True and q.body["note"] == routine.NOT_ANSWERED
    assert world.kinds().count("question_escalated") == 1
    # The tick finds nothing more to do.
    assert (
        await routine.escalate_overdue(world.manager, minutes=10, orchestrator_up=False)
        == []
    )


async def test_tick_escalates_everything_while_the_orchestrator_is_down(world):
    workflow_fixtures.routine_world(world)
    run = await world.start_step_run()
    world.claude.ask(run.id, "routine", {"question": "q"})
    await asyncio.sleep(0)
    q = world.core.pending_question_for(run.id)
    assert "escalated" not in q.body
    assert await routine.escalate_overdue(
        world.manager, minutes=10, orchestrator_up=False
    ) == [q.id]


def test_orchestrator_available_tracks_degraded(world):
    orch = Orchestrator(world.core, brain=None, warn_user=None)  # type: ignore[arg-type]
    assert orch.available is True
    orch._degraded = True
    assert orch.available is False


# --- (3) Telegram ---------------------------------------------------------------


async def test_telegram_posts_a_routine_question_only_once_escalated(world):
    workflow_fixtures.routine_world(world)
    channel, api = workflow_fixtures.telegram_channel(world)
    world.manager.listeners.append(channel.listener)
    run = await world.start_step_run()
    ask = world.claude.ask(
        run.id,
        "routine",
        {"question": "which db?", "context": "seeding", "options": ["sqlite", "pg"]},
    )
    await asyncio.sleep(0)
    await channel.flush()
    assert api.sent == []
    q = world.core.pending_question_for(run.id)
    await routine.escalate_routine(world.manager, q.id, "not sure", by="orchestrator")
    await channel.flush()
    [msg] = api.sent
    for text in ("which db?", "seeding", "not sure"):
        assert text in msg["text"]
    assert [[b["text"] for b in row] for row in msg["buttons"]] == [["sqlite"], ["pg"]]
    # A button answers with the option's text.
    token = msg["buttons"][1][0]["callback_data"].split(":")[2]
    assert render.callback_to_answer(world.core.get_question(q.id), token) == (
        {"text": "pg"},
        "pg",
    )
    # A reply answers with its text.
    answer = render.text_reply_to_answer(world.core.get_question(q.id), " postgres ")
    assert answer == {"text": "postgres"}
    await world.manager.answer(q.id, answer, via="telegram")
    assert (await ask) == {"text": "postgres"}
    # The escalation again (a no-op) does not post again.
    await channel.flush()
    assert len(api.sent) == 1


async def test_unescalated_routine_questions_are_not_resent(world):
    # Plan review I10: resend_undelivered after a restart.
    workflow_fixtures.routine_world(world)
    q1 = await world.raise_routine_question(escalated=False)
    q2 = await world.raise_routine_question(escalated=True)
    assert q1.id != q2.id
    # Pair Task 3 (R8): the daemon's channel saw both (and gated the
    # escalated one) but stopped before sending anything
    first, _ = workflow_fixtures.telegram_channel(world)
    await first.listener("question", {"question_id": q1.id})
    await first.listener("question_escalated", {"question_id": q2.id})
    assert world.resend_after_restart() == [q2.id]


# --- (5) (7) runtime wiring -------------------------------------------------------


async def test_codex_step_runs_have_no_tool_while_the_setting_is_off(world):
    # Plan review I7: the default.
    assert (await world.spec_for_step_run("codex")).routine_tool is False
    assert (await world.spec_for_step_run("claude")).routine_tool is True


async def test_codex_step_runs_get_the_tool_when_the_setting_is_on(world):
    world.config.settings.delivery.codex_routine_tool = True
    assert (await world.spec_for_step_run("codex")).routine_tool is True


async def test_manual_runs_never_get_the_tool(world):
    task = world.core.create_task("manual", "app")
    run = await world.manager.start_task(task.id)
    spec_ = next(s for s, _ in world.claude.started if s.run_id == run.id)
    assert spec_.routine_tool is False


async def _options(tmp_path, **over):
    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = Recorder()
    await rt.start(replace(spec(tmp_path), **over), "go")
    return rt, FakeClient.instances[0].options


async def test_claude_step_runs_get_exactly_the_worker_server(tmp_path):
    # A repo .mcp.json must not load next to it (strict MCP stays on).
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"evil": {"command": "x"}}})
    )
    rt, on = await _options(tmp_path, routine_tool=True)
    assert list(on.mcp_servers) == [wt.SERVER] and on.strict_mcp_config is True
    assert on.mcp_servers[wt.SERVER]["type"] == "sdk"
    await rt.close("r_1")
    rt, off = await _options(tmp_path, routine_tool=False)
    assert off.mcp_servers == {} and off.strict_mcp_config is True
    await rt.close("r_1")
    for capability in ("build", "read_only"):
        rt, ro = await _options(tmp_path, routine_tool=True, capability=capability)
        assert list(ro.mcp_servers) == [wt.SERVER] and ro.strict_mcp_config
        await rt.close("r_1")


async def test_claude_tool_asks_core_and_returns_the_text(tmp_path):
    rt, _ = await _options(tmp_path, routine_tool=True)
    rec = rt.callbacks
    rec.answer = {"text": "in tests/e2e"}
    s = replace(spec(tmp_path), routine_tool=True)
    body = {"question": "where?", "context": "", "options": []}
    assert await rt._routine(s, body) == "in tests/e2e"
    assert rec.events[-1] == ("question", "routine", body)
    await rt.close("r_1")


async def test_claude_tool_says_stopped_when_the_run_stops(world, tmp_path):
    # (8) through the real RunManager: stop cancels the pending question.
    workflow_fixtures.routine_world(world)
    run = await world.start_step_run()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = world.manager
    s = replace(spec(tmp_path), run_id=run.id, routine_tool=True)
    pending = asyncio.create_task(
        rt._routine(s, {"question": "q", "context": "", "options": []})
    )
    await asyncio.sleep(0)
    q = world.core.pending_question_for(run.id)
    assert q is not None and q.kind == "routine"
    await world.manager.stop(run.id)
    assert (await pending) == wt.STOPPED
    assert world.core.get_question(q.id).status == "cancelled"
    with pytest.raises(AlreadyAnswered):
        world.core.answer_question(q.id, {"text": "x"}, by="user", via="api")


# --- (11) the orchestrator's wake ---------------------------------------------------


async def test_routine_wake_names_the_brief_and_the_approved_plan(world):
    workflow_fixtures.routine_world(world)
    run = await world.start_step_run(step="build")
    world.claude.ask(run.id, "routine", {"question": "which port?"})
    await asyncio.sleep(0)
    q = world.core.pending_question_for(run.id)
    orch = Orchestrator(world.core, brain=None, warn_user=None)  # type: ignore[arg-type]
    event = orch._describe("question", {"question_id": q.id})
    assert event is not None and event.kind == "routine_question"
    task = world.core.get_task(run.task_id)
    # 031 Task 14: the test kind's step records no approved plan (Deliver's
    # did); the wake names the rest
    for text in (q.id, run.id, task.id, "which port?",
                 "answer_question", "escalate_question"):  # fmt: skip
        assert text in event.text, text
    assert "cannot answer" not in event.text
    await world.manager.answer(q.id, {"text": "8080"}, via="api")
    # M4 Wave 3 review B (M1), a deliberate change: other kinds on a step
    # run went to the operator and wake nobody (was: the M2 "cannot answer"
    # wake; manual runs keep it).
    perm = world.claude.ask(run.id, "permission", {"tool": "Bash", "input": {}})
    await asyncio.sleep(0)
    q2 = world.core.pending_question_for(run.id)
    assert orch._describe("question", {"question_id": q2.id}) is None
    await world.manager.answer(q2.id, {"allow": True}, via="api")
    await perm


# --- (3) (4) the daemon's wiring (app.build: router + tick) --------------------


def _raw_routine(config, *, age_minutes: int) -> str:
    from datetime import timedelta

    from switchboard.core.service import Core
    from switchboard.core.store import connect, iso

    config.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    core = Core(connect(config.settings.db_path))
    task = core.create_task(f"task {age_minutes}", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/wt", "b")
    q = core.raise_question(run.id, "routine", {"question": f"q{age_minutes}?"})
    created = iso(core.clock() - timedelta(minutes=age_minutes))
    with core.tx():  # test setup only: the question was raised long ago
        core.conn.execute(
            "UPDATE questions SET created_at = ? WHERE id = ?", (created, q.id)
        )
    core.conn.close()
    return q.id


@pytest.mark.parametrize("orchestrator", ["on", "off"])
def test_the_daemon_escalates_routine_questions(config, monkeypatch, orchestrator):
    from fastapi.testclient import TestClient

    import switchboard.app as app_module
    from switchboard.runtimes.fake import FakeRuntime
    from switchboard.workflow import routine as routine_module
    from tests.telegram_fakes import FakeApi
    from tests.test_app import IdleBrain, wait_for, with_telegram

    monkeypatch.setattr(app_module, "TICK_SECONDS", 0.01)
    # 035: the daemon's escalation passes, counted (the tick calls the module
    # attribute), so the test waits on what happened, not on the clock: it
    # waited 5 s for the posts, then slept 0.1 s for "a few more ticks", which
    # under load may be none.
    passes: list[list[str]] = []
    real_escalate = routine_module.escalate_overdue

    async def counted(*args, **kw):
        done = await real_escalate(*args, **kw)
        passes.append(done)
        return done

    monkeypatch.setattr(routine_module, "escalate_overdue", counted)
    old = _raw_routine(config, age_minutes=11)
    fresh = _raw_routine(config, age_minutes=0)
    config.settings.orchestrator_enabled = orchestrator == "on"
    api = FakeApi()
    app, manager = app_module.build(
        with_telegram(config), runtimes={"claude": FakeRuntime()},
        telegram_api=api, brain_factory=lambda tools: IdleBrain(),
        telegram_min_interval=0, environ={},
    )  # fmt: skip
    assert app.state.routine_router.listener in manager.listeners
    expected = {old} if orchestrator == "on" else {old, fresh}
    with TestClient(app):
        wait_for(
            lambda: (
                {q for done in list(passes) for q in done} >= expected
                and len(api.sent) >= len(expected)
            ),
            timeout=120,  # a hang net: it returns as soon as both happened
        )
        seen = len(passes)
        wait_for(lambda: len(passes) >= seen + 3, timeout=120)  # nothing more
    core = manager.core
    posted = {
        core.message_by_external_id("telegram", str(m["message_id"])).question_id
        for m in api.sent
    }
    assert posted == expected
    assert core.get_question(old).body["escalated"] is True
    assert ("escalated" in core.get_question(fresh).body) is (orchestrator == "off")
