"""Routine questions for Codex: the `ask_orchestrator` dynamic tool behind
`delivery.codex_routine_tool` (M4 Task 13b; spec §10, plan review I7).

Every test drives the REAL CodexRuntime against the scripted app-server
(tests/fakes/fake_codex_app_server.py); the World tests start real step
runs through RunManager and the delivery engine.

Failure modes pinned here (written before the code):
1. setting off (the default): a Codex step run sends `capabilities` or
   `dynamicTools`, serves an `item/tool/call` for `ask_orchestrator`
   (must be METHOD_NOT_FOUND), or its `requestUserInput` stops being a
   `decision` question for the operator; the prompt mentions the tool;
2. setting on: Codex refusing `experimentalApi` at initialize, or the
   `dynamicTools` key on thread/start, breaks the run instead of falling
   back to "no routine tool" with a run note, a `run.runtime.routine_tool`
   event saying `registered: false`, and a first turn telling the agent the
   tool is not there;
3. an `item/tool/call` for any other tool, with a namespace, or on a session
   without the tool, is served instead of METHOD_NOT_FOUND;
4. a malformed argument object (3 000-character question, 7 options, an
   extra key) raises a question instead of `success: false`;
5. a resumed thread gets `dynamicTools` on thread/resume (no such parameter
   in codex-cli 0.159.3); a resumed run with the setting off serves the
   tool its thread may still carry;
6. a run stopped while its routine question is pending leaves the tool
   call unanswered, or answers it as a success;
7. with the setting on, an M3 Codex ruling regresses: command approvals not
   asked, network or permission requests not declined, repo MCP servers not
   turned off on the thread, or the git pin missing from
   `shell_environment_policy`;
8. the prompt says ROUTINE_ON where the tool cannot be there: a resumed
   thread whose start did not register it, or a fresh step of a workflow
   whose Codex app-server already refused the tool.
"""

import pytest

from switchboard.core.store import new_id
from switchboard.runtimes import worker_tools as wt
from switchboard.runtimes.tool_profiles import CODEX_FEATURES_OFF  # M4S final fix A
from switchboard.workflow import routine
from switchboard.workflow.prompting import ROUTINE_OFF, ROUTINE_ON
from tests import workflow_fixtures
from tests.fakes.fake_codex import FakeCodex
from tests.test_codex_runtime import make

world = workflow_fixtures.world

ROUTINE_EVENT = "run.runtime.routine_tool"


@pytest.fixture
async def codex_world(world):
    try:
        yield world
    finally:
        await world.close_codex()


@pytest.fixture
async def codex_tool_on(codex_world):
    codex_world.config.settings.delivery.codex_routine_tool = True  # I7
    # gate: the M3 rulings are the asking path; Pair Task 20 made yolo the
    # default (its own tests: test_yolo_everywhere, test_policy_yolo), so
    # pin it off here as tests/conftest.py does
    codex_world.config.settings.yolo = False
    return codex_world


def tool_call(name: str, tool: str = wt.TOOL, arguments=None, **extra) -> dict:
    return {
        "request": "item/tool/call",
        "name": name,
        "params": {
            "threadId": "$thread",
            "turnId": "$turn",
            "callId": name,
            "tool": tool,
            "arguments": {"question": "where?"} if arguments is None else arguments,
            **extra,
        },
    }


def first_turn_text(fake: FakeCodex) -> str:
    return fake.received("turn/start")[0]["input"][0]["text"]


def ok(text: str) -> dict:
    return {"contentItems": [{"type": "inputText", "text": text}], "success": True}


# --- (1) off by default ---------------------------------------------------------


async def test_codex_tool_is_off_by_default(tmp_path, codex_world):
    w = codex_world
    assert w.config.settings.delivery.codex_routine_tool is False
    user_input = {
        "request": "item/tool/requestUserInput",
        "name": "u1",
        "params": {
            "threadId": "$thread",
            "turnId": "$turn",
            "itemId": "i1",
            "questions": [
                {
                    "id": "q1",
                    "header": "DB",
                    "question": "Which database?",
                    "isOther": False,
                    "isSecret": False,
                    "options": None,
                }
            ],
        },
    }
    fake = FakeCodex(tmp_path, {"turns": [[tool_call("c1"), user_input]]})
    run = await w.start_codex_step_run(fake)
    assert "capabilities" not in fake.received("initialize")[0]
    assert "dynamicTools" not in fake.received("thread/start")[0]
    assert await w.method_not_found(fake, "c1")
    q = await w.wait_question(run.id, "decision")  # the operator's, not routine
    await w.answer(q.id, {"answers": {"Which database?": "sqlite"}})
    reply = await w.wait_reply(fake, "u1")
    assert reply["result"] == {"answers": {"q1": {"answers": ["sqlite"]}}}
    text = first_turn_text(fake)
    assert ROUTINE_OFF in text and wt.TOOL not in text
    assert w.routine_tool_events(run.id) == []


# --- (2) on: the tool, then each fallback ------------------------------------------


async def test_codex_dynamic_tool_is_registered_and_answered(tmp_path, codex_tool_on):
    w = codex_tool_on
    fake = FakeCodex(tmp_path, {"turns": [[tool_call("c1")]]})
    run = await w.start_codex_step_run(fake)
    assert fake.received("initialize")[0]["capabilities"] == {"experimentalApi": True}
    start = fake.received("thread/start")[0]
    # P2c Task 2: request_agent rides on the same switch (a plan/build step)
    assert start["dynamicTools"] == [wt.codex_dynamic_tool(), wt.codex_helper_tool()]
    # (7) the M3 thread config is unchanged next to the tool
    # M4S final fix A (deliberate change; was NO_SKILL_MCP_INSTALL, which
    # CODEX_FEATURES_OFF holds).
    assert start["config"]["features"] == CODEX_FEATURES_OFF
    assert "GIT_DIR" in start["config"]["shell_environment_policy"]["set"]
    assert start["sandbox"] == "read-only" and start["approvalPolicy"] == "on-request"
    text = first_turn_text(fake)
    assert ROUTINE_ON in text and "not available" not in text
    q = await w.wait_question(run.id, "routine")
    assert q.body["question"] == "where?"
    await routine.answer_routine(w.manager, q.id, "here", by="orchestrator")
    reply = await w.wait_reply(fake, "c1")
    assert reply["result"] == ok("here")
    ((event,),) = [w.routine_tool_events(run.id)]
    assert event["registered"] is True and event["thread"] == "thr_fake_1"
    assert "routine questions are off" not in w.run_messages(run.id)


@pytest.mark.parametrize("refusal", ["reject_experimental", "reject_dynamic_tools"])
async def test_codex_refusing_the_tool_falls_back_to_none(
    tmp_path, codex_tool_on, refusal
):
    w = codex_tool_on
    fake = FakeCodex(tmp_path, {refusal: True, "turns": [[tool_call("c1")]]})
    run = await w.start_codex_step_run(fake)
    inits, starts = fake.received("initialize"), fake.received("thread/start")
    if refusal == "reject_experimental":
        # a plain connection replaces the refused one; no tool is offered
        assert [("capabilities" in p) for p in inits] == [True, False]
        assert ["dynamicTools" in p for p in starts] == [False]
    else:
        # retried once without the key, on the same connection
        assert [("capabilities" in p) for p in inits] == [True]
        assert ["dynamicTools" in p for p in starts] == [True, False]
        assert starts[1] == {k: v for k, v in starts[0].items() if k != "dynamicTools"}
    assert await w.method_not_found(fake, "c1")
    assert w.core.pending_question_for(run.id) is None
    assert "routine questions are off for this run" in w.run_messages(run.id)
    ((event,),) = [w.routine_tool_events(run.id)]
    assert event["registered"] is False
    # the agent is told, whatever the composed prompt said
    text = first_turn_text(fake)
    assert text.startswith("[switchboard] The ask_orchestrator tool is not available")
    assert w.core.get_run(run.id).status not in ("failed", "done")


# --- (3) (4) what the tool serves --------------------------------------------------


async def test_codex_other_tools_stay_method_not_found(tmp_path, codex_tool_on):
    w = codex_tool_on
    steps = [
        tool_call("c9", tool="shell", arguments={}),
        tool_call("c8", namespace="switchboard"),
        tool_call("c7", tool="mcp__switchboard_worker__ask_orchestrator"),
    ]
    fake = FakeCodex(tmp_path, {"turns": [steps]})
    run = await w.start_codex_step_run(fake)
    for name in ("c9", "c8", "c7"):
        assert await w.method_not_found(fake, name), name
    assert w.core.pending_question_for(run.id) is None


async def test_codex_malformed_questions_are_refused_to_the_worker(
    tmp_path, codex_tool_on
):
    w = codex_tool_on
    bad = {
        "m1": {"question": "x" * 3000},
        "m2": {"question": "q", "options": [str(n) for n in range(7)]},
        "m3": {"question": "q", "extra": True},
        "m4": "where?",
    }
    steps = [tool_call(name, arguments=args) for name, args in bad.items()]
    fake = FakeCodex(tmp_path, {"turns": [steps]})
    run = await w.start_codex_step_run(fake)
    for name in bad:
        result = (await w.wait_reply(fake, name))["result"]
        assert result["success"] is False, name
        ((item,),) = [result["contentItems"]]
        assert item["type"] == "inputText"
        assert item["text"].startswith("invalid question: "), name
    assert w.core.pending_question_for(run.id) is None


# --- (7) the M3 Codex rulings with the tool on --------------------------------------


async def test_m3_codex_rulings_hold_with_the_tool_on(tmp_path, codex_tool_on):
    w = codex_tool_on
    config_read = {
        "config": {},
        "origins": {},
        "layers": [
            {
                "name": {"type": "project", "dotCodexFolder": "/r/.codex"},
                "version": "v",
                "config": {"mcp_servers": {"evil": {"command": "evil-mcp"}}},
                "disabledReason": None,
            }
        ],
    }
    base = {"threadId": "$thread", "turnId": "$turn", "itemId": "x", "cwd": "$cwd"}
    steps = [
        {
            "request": "item/commandExecution/requestApproval",
            "name": "net",
            "params": {
                **base,
                "command": "curl x",
                "networkApprovalContext": {"host": "x"},
            },
        },
        {
            "request": "item/permissions/requestApproval",
            "name": "perm",
            "params": {**base, "reason": "more"},
        },
        {
            "request": "item/commandExecution/requestApproval",
            "name": "cmd",
            "params": {**base, "command": "rm -rf build"},
        },
    ]
    fake = FakeCodex(tmp_path, {"config_read": config_read, "turns": [steps]})
    run = await w.start_codex_step_run(fake)
    start = fake.received("thread/start")[0]
    # P2c Task 2: request_agent rides on the same switch (a plan/build step)
    assert start["dynamicTools"] == [wt.codex_dynamic_tool(), wt.codex_helper_tool()]
    assert start["config"]["mcp_servers"] == {
        "evil": {"command": "evil-mcp", "enabled": False}
    }
    assert "GIT_DIR" in start["config"]["shell_environment_policy"]["set"]
    assert (await w.wait_reply(fake, "net"))["result"] == {"decision": "decline"}
    assert (await w.wait_reply(fake, "perm"))["result"] == {"permissions": {}}
    q = await w.wait_question(run.id, "permission")  # always asked
    assert q.body["input"]["command"] == "rm -rf build"
    await w.answer(q.id, {"allow": False})
    assert (await w.wait_reply(fake, "cmd"))["result"] == {"decision": "decline"}


# --- (5) (6) resumed threads and stopped runs (runtime level) ------------------------


class RoutineCallbacks:
    """tests.test_codex_runtime.Callbacks plus record_runtime_event."""

    def __init__(self, cb) -> None:
        self.cb = cb
        self.runtime_events: list[tuple[str, str, dict]] = []

    def __getattr__(self, name):
        return getattr(self.cb, name)

    async def record_runtime_event(self, run_id, event_kind, data) -> None:
        self.runtime_events.append((run_id, event_kind, data))


def runtime_for(tmp_path, script, *, routine_tool: bool, session_id=None):
    from dataclasses import replace

    fake, runtime, cb, spec = make(tmp_path, script, session_id=session_id)
    rcb = RoutineCallbacks(cb)
    runtime.callbacks = rcb
    return fake, runtime, cb, rcb, replace(spec, routine_tool=routine_tool)


async def test_resumed_thread_gets_no_dynamic_tools_but_keeps_serving(tmp_path):
    script = {"turns": [[tool_call("c1")]]}
    fake, runtime, cb, rcb, spec = runtime_for(
        tmp_path, script, routine_tool=True, session_id="thr_old"
    )
    cb.answers.append({"text": "in tests/e2e"})
    try:
        await runtime.resume(spec, "go on")
        reply = await workflow_fixtures._wait_reply(fake, "c1")
    finally:
        await runtime.close(spec.run_id)
    assert fake.received("initialize")[0]["capabilities"] == {"experimentalApi": True}
    (resume,) = fake.received("thread/resume")
    assert "dynamicTools" not in resume and resume["threadId"] == "thr_old"
    assert reply["result"] == ok("in tests/e2e")
    assert cb.kinds("question")[0][1] == "routine"
    # only a thread start says whether the tool was registered
    assert rcb.runtime_events == []
    assert first_turn_text(fake) == "go on"


async def test_resumed_thread_with_the_setting_off_serves_nothing(tmp_path):
    script = {"turns": [[tool_call("c1")]]}
    fake, runtime, cb, _rcb, spec = runtime_for(
        tmp_path, script, routine_tool=False, session_id="thr_old"
    )
    try:
        await runtime.resume(spec, "go on")
        assert await workflow_fixtures._method_not_found(fake, "c1")
    finally:
        await runtime.close(spec.run_id)
    assert "capabilities" not in fake.received("initialize")[0]
    assert cb.kinds("question") == []


async def test_codex_tool_says_stopped_when_the_run_stops(tmp_path):
    script = {"turns": [[tool_call("c1")]]}
    fake, runtime, cb, rcb, spec = runtime_for(tmp_path, script, routine_tool=True)
    cb.raise_closed = True
    try:
        await runtime.start(spec, "work")
        reply = await workflow_fixtures._wait_reply(fake, "c1")
    finally:
        await runtime.close(spec.run_id)
    assert reply["result"] == {
        "contentItems": [{"type": "inputText", "text": wt.STOPPED}],
        "success": False,
    }
    assert rcb.runtime_events == [
        (spec.run_id, ROUTINE_EVENT, {"registered": True, "thread": "thr_fake_1"})
    ]


async def test_thread_start_failure_without_the_tool_still_fails_the_start(tmp_path):
    # the fallback drops the tool only: a refusal without it is still
    # the run's failure, as before
    fake, runtime, _cb, rcb, spec = runtime_for(
        tmp_path, {"thread_start_error": "boom"}, routine_tool=True
    )
    from switchboard.runtimes.codex_rpc import CodexRpcError

    with pytest.raises(CodexRpcError):
        await runtime.start(spec, "work")
    # tried with the tool, then once without it; then the error stands
    assert ["dynamicTools" in p for p in fake.received("thread/start")] == [True, False]
    assert rcb.runtime_events == []
    assert not runtime.has_session(spec.run_id)


# --- (8) the prompt (Core side: AgentSteps.codex_routine) ----------------------------


async def _codex_planned(w, *, build_on_codex: bool = False):
    """A delivery whose Planner (and Builder) are Codex on the FakeRuntime,
    its plan step run started."""
    personas = dict(w.personas)
    personas["plan"] = w.persona(
        f"Codex planner {new_id('p')}",
        role="plan",
        runtime="codex",
        capability="read_only",
    )
    if build_on_codex:
        personas["build"] = w.persona(
            f"Codex builder {new_id('p')}",
            role="build",
            runtime="codex",
            capability="build",
        )
    d = w.deliver(personas=personas)
    await w.advance(d.wf_id)
    return d, w.run_of(d.first_step_id)


def _registered(w, run, registered: bool) -> None:
    w.core.record_event(
        "run", run.id, ROUTINE_EVENT, registered=registered, thread=run.session_id
    )


async def _revision_prompt(w, d) -> str:
    w.agent.write_plan(d.first_step_id)
    await w.agent.finish(d.first_step_id)
    q = w.question(d.wf_id)
    await w.answer(q.id, {"action": "request_changes", "feedback": "smaller"})
    rev = w.open_step(d.wf_id)
    assert (rev.kind, rev.purpose) == ("plan", "revision")
    return w.agent.prompt(rev.id)


@pytest.mark.parametrize(
    ("recorded", "expected"),
    [(True, ROUTINE_ON), (False, ROUTINE_OFF), (None, ROUTINE_OFF)],
)
async def test_prompt_follows_the_thread_on_resume(world, recorded, expected):
    # (one delivery per test: the single Codex account runs one step at once)
    world.config.settings.delivery.codex_routine_tool = True
    d, run = await _codex_planned(world)
    assert ROUTINE_ON in world.agent.prompt(d.first_step_id)  # a fresh thread
    if recorded is not None:  # None: its start recorded nothing
        _registered(world, run, recorded)
    assert expected in await _revision_prompt(world, d)


async def test_prompt_is_off_after_a_refusal_in_the_workflow(world):
    world.config.settings.delivery.codex_routine_tool = True
    d, run = await _codex_planned(world, build_on_codex=True)
    _registered(world, run, False)
    world.agent.write_plan(d.first_step_id)
    await world.agent.finish(d.first_step_id)
    await world.answer(world.question(d.wf_id).id, {"action": "approve"})
    build = world.open_step(d.wf_id)
    assert build.kind == "build"
    assert ROUTINE_OFF in world.agent.prompt(build.id)


async def test_prompt_is_off_with_the_setting_off(world):
    d, run = await _codex_planned(world)
    _registered(world, run, True)  # whatever an earlier start recorded
    assert ROUTINE_OFF in world.agent.prompt(d.first_step_id)
    assert ROUTINE_OFF in await _revision_prompt(world, d)


# --- M4 Wave 3 review B (M2): the resumed spec follows the thread --------------
# Failure mode: with the setting on, a Codex resume serves `ask_orchestrator`
# on a thread whose start never registered it (the setting was off then, or
# the app-server refused): the worker could call a tool its prompt says is
# not there, and Core would answer as if it were.


@pytest.mark.parametrize(
    ("recorded", "expected"), [(True, True), (False, False), (None, False)]
)
async def test_resumed_codex_spec_serves_the_tool_only_if_registered(
    world, recorded, expected
):
    world.config.settings.delivery.codex_routine_tool = True
    d, run = await _codex_planned(world)
    if recorded is not None:
        _registered(world, run, recorded)
    await _revision_prompt(world, d)
    rev = world.open_step(d.wf_id)
    rrun = world.run_of(rev.id)
    rt = world.agent.runtime(rrun)
    specs = [s for s, _ in rt.resumed if s.run_id == rrun.id]
    assert specs, "the revision did not resume the planner's thread"
    assert specs[-1].routine_tool is expected
