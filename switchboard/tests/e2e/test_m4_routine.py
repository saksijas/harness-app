# switchboard/tests/e2e/test_m4_routine.py (Task 23)
"""Routine questions (spec §17 scenario 10; D9, §10).

Failure modes: a routine question that never reaches the orchestrator, or
whose answer never reaches the run; the orchestrator answering a permission
or workflow question; an escalated question not reaching Telegram (or an
un-escalated one reaching it); an unanswered one never auto-escalated; a
Codex reviewer getting the dynamic tool while `delivery.codex_routine_tool` is
off (M4 final security review M2: a reviewer never gets it), or the tool
round trip failing when it is on (a Codex planner); Codex without
`experimentalApi` not falling back (plan review I7).

Also: a routine question queued together with another informational event
is still answered (M4S final fix C: in a wake and a fresh session of its
own, never merged into an `[events]` wake; `World.brain_wakes`);
an escalated question is posted to Telegram exactly once, also after more
ticks; the orchestrator being off escalates at once, without a clock
advance.

One artifact, `m4_routine`, written by `test_m4_routine`: the Claude world,
then (one daemon at a time) the orchestrator-off world and the three Codex
worlds, each recorded by its own transcript under its own key."""

import asyncio
import json
import time
from datetime import timedelta

from switchboard.runtimes import worker_tools
from switchboard.runtimes.codex import ROUTINE_OFF_NOTE
from switchboard.workflow import routine
from switchboard.workflow.prompting import ROUTINE_OFF, ROUTINE_ON
from tests.e2e.m4_harness import (
    QUEUE_FILES,
    Agents,
    World,
    asked,
    codex_received,
    codex_reply,
    codex_script,
    operator_reply,
    run_questions,
    task_result,
    telegram_lines,
    to_build_gated,
    verdict_write,
)

ARTIFACT_KEYS = (
    "m4_routine",
    (
        "questions",
        "codex",
        "steps",
        "candidates",
        "validations",
        "verdicts",
        "ops",
        "prs",
        "telegram",
        "cycles",
    ),
)

SNAPSHOT_KEYS = (
    "steps",
    "candidates",
    "validations",
    "verdicts",
    "ops",
    "prs",
    "telegram",
    "cycles",
)

Q_E2E = "which command runs the e2e tests?"
A_E2E = "uv run pytest tests/e2e -q"
Q_API = "may I rename the public queue_status function?"
Q_TERM = "what does 'runtime-locked' mean in the brief?"
Q_DOWN = "where do the queue tests live?"
Q_MERGED = "which module holds the queue route?"
A_MERGED = "core/queue.py"


def _q(w: World, qid: str) -> dict:
    q = w.call(w.core.get_question, qid)
    return {
        "id": q.id,
        "kind": q.kind,
        "status": q.status,
        "answered_by": q.answered_by,
        "answered_via": q.answered_via,
        "answer": q.answer,
        "escalated": q.body.get("escalated") is True,
        "escalated_by": q.body.get("escalated_by"),
        "note": q.body.get("note"),
    }


def _ticks(w: World, n: int = 6) -> None:
    """Let the daemon's tick (patched to 0.05 s) run a few times."""
    time.sleep(0.05 * n)
    w.settle()


def _distinct(values) -> list:
    """Distinct values in first-seen order: how many `codex` processes
    initialised (a health probe may add one) is not part of the facts."""
    out: list = []
    for v in values:
        if v not in out:
            out.append(v)
    return out


def _routine_wake_for(w: World, qid: str) -> bool:
    return any(qid in ids for _, ids in getattr(w, "brain_wakes", []))


def _claude(w: World) -> None:
    """The Claude builder's routine questions (records into `w`)."""
    a = Agents(w)
    w.brain_script["routine"] = {
        Q_E2E: ("answer", A_E2E),
        Q_MERGED: ("answer", A_MERGED),
        Q_API: ("escalate", "renaming a public function changes scope"),
    }

    def refuse_gate(gate: dict) -> dict:
        # The plan gate (a workflow question) is not the orchestrator's.
        out = w.call(
            w.brain.call,
            "answer_question",
            {"question_id": gate["id"], "text": "approve"},
        )
        assert out["is_error"] is True
        assert w.question()["status"] == "pending"
        return out

    f = to_build_gated(w, a, on_gate=refuse_gate)
    tid, gate, brun = f["task"], f["gate"], f["build_run"]
    spec, prompt = w.fake("claude").started[-1]
    assert spec.run_id == brun["id"] and spec.routine_tool is True
    assert ROUTINE_ON in prompt and worker_tools.TOOL in prompt
    w.record(
        "0 the plan gate refused to the orchestrator, then approved",
        task=tid,
        gate=gate["id"],
        answer_refused=f["on_gate"]["content"][0]["text"],
        build_run=brun["id"],
        build_routine_tool=spec.routine_tool,
    )

    # 1. a routine question -> routine_question wake -> answer_question ->
    #    the run gets the text and goes on (running again).
    t1, q1 = asked(w, brun["id"], "routine", {"question": Q_E2E})
    got = task_result(w, t1, "the routine answer")
    assert got == {"text": A_E2E}
    assert _routine_wake_for(w, q1)
    wake = next(p for p in w.brain_prompts if q1 in p.split("Status snapshot")[0])
    assert Q_E2E in wake and brun["id"] in wake
    assert w.call(w.core.get_run, brun["id"]).status == "running"
    one = _q(w, q1)
    assert one["answered_by"] == "orchestrator" == one["answered_via"]
    assert len(w.telegram.sent) == 1  # the gate only: answers are not posted
    w.record(
        "1 routine question answered by the orchestrator",
        question=one,
        run_got=got,
        run_status=w.call(w.core.get_run, brun["id"]).status,
        brain_calls=[[c["tool"], c["args"], c["is_error"]] for c in w.brain_calls],
        telegram_count=len(w.telegram.sent),
    )

    # 1b. a routine question merged with another informational event: the
    #     brain is held in a chat wake while a manual run goes idle and the
    #     builder asks; the two queue up together (M4S final fix C: and are
    #     handled in two wakes; the question's own is answered).
    orch = w.app.state.orchestrator
    w.__dict__["brain_hold"] = w.call(asyncio.Event)
    r = w.api("POST", "/api/chat", json={"text": "how is it going?"})
    assert r.status_code == 202, r.text
    w.wait(lambda: w.__dict__.get("brain_held"), "the brain held in the chat wake")
    side = w.api(
        "POST", "/api/tasks", json={"title": "Side task", "repo": "app", "start": True}
    ).json()
    side_run = w.wait(
        lambda: w.api("GET", f"/api/tasks/{side['id']}").json()["runs"],
        "the side task's run",
    )[0]
    t1b, q1b = asked(w, brun["id"], "routine", {"question": Q_MERGED})
    w.call(w.manager.turn_finished, side_run["id"], "side task done")
    w.wait(lambda: w.call(orch.queue.qsize) == 2, "two events queued")
    w.call(w.__dict__["brain_hold"].set)
    got1b = task_result(w, t1b, "the merged wake's answer")
    assert got1b == {"text": A_MERGED}
    # M4S final fix C, a deliberate change: queued together, the question
    # still gets a wake (a fresh session) of its own and the idle run
    # another; no `[events]` wake holds a routine question (was: one
    # `[events]` wake holding q1b, `merged == [[q1b]]`).
    merged = [ids for kind, ids in w.brain_wakes if kind == "events" and ids]
    assert merged == [], w.brain_wakes
    own = w.brain_wakes[-2:]
    assert own == [["routine_question", [q1b]], ["run_idle", []]], w.brain_wakes
    # end M4S final fix C
    assert _q(w, q1b)["answered_by"] == "orchestrator"
    w.record(
        "1b a routine question queued with another event gets its own wake",
        question=_q(w, q1b),
        run_got=got1b,
        merged_wakes=merged,
        own_wakes=own,
        side_task=side["id"],
    )

    # 2. a permission question of the same run: the orchestrator's
    #    answer_question (and escalate_question) is a tool error and it stays
    #    pending; the operator answers it.
    t2, q2 = asked(
        w,
        brun["id"],
        "permission",
        {"tool": "Bash", "input": {"command": "make e2e"}, "title": "Run make e2e"},
    )
    w.wait(lambda: len(w.telegram.sent) == 2, "the permission question on Telegram")
    refused = w.call(
        w.brain.call, "answer_question", {"question_id": q2, "text": "yes"}
    )
    assert refused["is_error"] is True
    assert _q(w, q2)["status"] == "pending"
    escalate_refused = w.call(
        w.brain.call, "escalate_question", {"question_id": q2, "note": "x"}
    )
    assert escalate_refused["is_error"] is True
    r = w.answer(q2, {"allow": True, "message": ""})
    assert r.status_code == 200, r.text
    assert task_result(w, t2, "the permission answer")["allow"] is True
    w.record(
        "2 permission question refused to the orchestrator",
        question=_q(w, q2),
        answer_refused=refused["content"][0]["text"],
        escalate_refused=escalate_refused["content"][0]["text"],
        telegram=telegram_lines(w, 1),
    )

    # 3. a routine question the orchestrator escalates -> one Telegram
    #    message; the operator answers by replying to it.
    before = len(w.telegram.sent)
    t3, q3 = asked(w, brun["id"], "routine", {"question": Q_API})
    w.wait(lambda: len(w.telegram.sent) == before + 1, "the escalation on Telegram")
    assert _q(w, q3)["escalated_by"] == "orchestrator"
    # an escalated question is the operator's now
    late = w.call(w.brain.call, "answer_question", {"question_id": q3, "text": "sure"})
    assert late["is_error"] is True
    operator_reply(w, w.telegram.sent[before]["message_id"], "No, keep the name.")
    got3 = task_result(w, t3, "the operator's reply")
    assert got3 == {"text": "No, keep the name."}
    three = _q(w, q3)
    assert (three["answered_by"], three["answered_via"]) == ("user", "telegram")
    _ticks(w)
    assert len(w.telegram.sent) == before + 1  # posted once
    w.record(
        "3 escalated by the orchestrator, answered by a Telegram reply",
        question=three,
        late_answer_refused=late["is_error"],
        run_got=got3,
        telegram=telegram_lines(w, before),
        edits=len(w.telegram.edits),
    )

    # 4. a routine question nobody answers: nothing reaches Telegram until
    #    routine_answer_minutes pass on the clock; then Core escalates it
    #    ("the orchestrator did not answer"), posted exactly once.
    before = len(w.telegram.sent)
    t4, q4 = asked(w, brun["id"], "routine", {"question": Q_TERM})
    w.wait(lambda: _routine_wake_for(w, q4), "the orchestrator's wake for it")
    _ticks(w)
    assert _q(w, q4)["escalated"] is False
    assert len(w.telegram.sent) == before
    minutes = w.config.settings.delivery.routine_answer_minutes
    assert minutes == 10
    w.clock.advance(timedelta(minutes=minutes - 1))
    _ticks(w)
    assert _q(w, q4)["escalated"] is False
    w.clock.advance(timedelta(minutes=1, seconds=1))
    w.wait(lambda: _q(w, q4)["escalated"], "the auto-escalation")
    w.wait(lambda: len(w.telegram.sent) == before + 1, "the escalation on Telegram")
    _ticks(w, 10)
    assert len(w.telegram.sent) == before + 1  # exactly once
    four = _q(w, q4)
    assert four["note"] == routine.NOT_ANSWERED and four["escalated_by"] == "core"
    r = w.answer(q4, {"text": "A task whose worktree another runtime holds."})
    assert r.status_code == 200, r.text
    got4 = task_result(w, t4, "the operator's answer")
    w.record(
        "4 unanswered -> auto-escalated after routine_answer_minutes",
        minutes=minutes,
        question=_q(w, q4),
        run_got=got4,
        telegram=telegram_lines(w, before),
    )

    # the build finishes; validation; the (Fake) Codex review approves.
    a.build(brun, files=QUEUE_FILES, message="queue: 409 for a runtime-locked task")
    a.finish(brun)
    review = w.wait(lambda: w.step("review", "running"), "the review run", 60)
    rrun = w.wait(lambda: w.run_of(review), "the review run row")
    a.review(rrun, verdict="approved")
    a.finish(rrun)
    w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
    w.settle()
    snap = w.snapshot()
    wakes = getattr(w, "brain_wakes", [])
    w.record(
        "5 delivered",
        questions=[
            [q["kind"], q["status"], q["answered_by"], q["escalated"]]
            for q in (_q(w, x) for x in (q1, q1b, q2, q3, q4))
        ],
        routine_wakes_seen=all(
            any(x in ids for _, ids in wakes) for x in (q1, q1b, q3, q4)
        ),
        **{k: snap[k] for k in SNAPSHOT_KEYS},
    )


def _orchestrator_off(tmp_path, monkeypatch) -> list[dict]:
    """The orchestrator is off: a routine question goes to the operator at
    once (no clock advance), posted once, and the operator's answer reaches
    the run. Returns this world's transcript."""
    tmp_path.mkdir()
    w = World(tmp_path, monkeypatch, orchestrator=False)
    w.start()
    try:
        a = Agents(w)
        brun = to_build_gated(w, a)["build_run"]
        before = len(w.telegram.sent)
        t, qid = asked(w, brun["id"], "routine", {"question": Q_DOWN})
        w.wait(lambda: _q(w, qid)["escalated"], "the immediate escalation")
        w.wait(lambda: len(w.telegram.sent) == before + 1, "it on Telegram")
        _ticks(w, 10)
        assert len(w.telegram.sent) == before + 1  # exactly once
        assert w.brain is None and w.brain_prompts == []
        q = _q(w, qid)
        assert q["escalated_by"] == "core" and q["note"] == routine.NOT_ANSWERED
        operator_reply(w, w.telegram.sent[before]["message_id"], "tests/test_queue.py")
        got = task_result(w, t, "the operator's reply")
        assert got == {"text": "tests/test_queue.py"}
        w.record(
            "orchestrator off: escalated at once",
            clock_advanced=False,
            question=_q(w, qid),
            run_got=got,
            telegram=telegram_lines(w, before),
        )
        return w.transcript.steps
    finally:
        w.stop()


def _decision_input(question: str) -> dict:
    return {
        "request": "item/tool/requestUserInput",
        "name": "u1",
        "params": {
            "threadId": "$thread",
            "turnId": "$turn",
            "itemId": "i1",
            "questions": [
                {
                    "id": "q1",
                    "header": "Scope",
                    "question": question,
                    "isOther": False,
                    "isSecret": False,
                    "options": [
                        {"label": "yes", "description": ""},
                        {"label": "no", "description": ""},
                    ],
                }
            ],
        },
    }


def _tool_call(question: str) -> dict:
    return {
        "request": "item/tool/call",
        "name": "c1",
        "params": {
            "threadId": "$thread",
            "turnId": "$turn",
            "callId": "c1",
            "tool": worker_tools.TOOL,
            "arguments": {"question": question},
        },
    }


Q_REVIEW = "Should the review also cover the README?"


def _review_with_run(w: World) -> dict | None:
    """The latest review step that has started (running or finished) and
    has a run row, or None."""
    for state in ("running", "succeeded"):
        step = w.step("review", state)
        if step is not None and w.run_of(step) is not None:
            return step
    return None


def _codex_review(w: World, a: Agents) -> dict:
    """Admission -> plan gate -> build (Fake Claude) -> freeze -> validate ->
    the review run on the real CodexRuntime. Returns {task, review_run}."""
    f = to_build_gated(w, a)
    tg_before = len(w.telegram.sent)
    assert tg_before == 1  # the plan gate
    a.build(f["build_run"], files=QUEUE_FILES, message="queue: 409 for a locked task")
    a.finish(f["build_run"])
    # The fake app-server can finish the review turn before this thread
    # polls, so `running` alone races (it failed every time on a fast
    # machine): wait for the review step that has its run row, whether it
    # is still running or already done.
    review = w.wait(lambda: _review_with_run(w), "the review run", 60)
    rrun = w.run_of(review)
    assert rrun["runtime"] == "codex" and rrun["account"] == "codex-a"
    return {
        "task": f["task"],
        "review_run": rrun,
        "review_step": review,
        "tg_before": tg_before,
    }


def _turn_text(log) -> str:
    starts = codex_received(log, "turn/start")
    assert len(starts) == 1, starts
    return "".join(i.get("text", "") for i in starts[0]["input"])


def _routine_events(w: World, run_id: str) -> list[dict]:
    return [
        {"registered": e.get("registered")}
        for e in w.call(w.core.events_for, "run", run_id)
        if e["kind"] == "run.runtime.routine_tool"
    ]


def _run_messages(w: World, run_id: str) -> list[str]:
    return [
        e["text"]
        for e in w.call(w.core.events_for, "run", run_id)
        if e["kind"] == "run.message"
    ]


def _delivered(w: World) -> dict:
    w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
    w.settle()
    snap = w.snapshot()
    return {k: snap[k] for k in SNAPSHOT_KEYS}


def _codex_tool_off(tmp_path, monkeypatch) -> list[dict]:
    """`delivery.codex_routine_tool` off (the default): no experimentalApi,
    no dynamic tool, no ask_orchestrator in the prompt, an `item/tool/call`
    for it is METHOD_NOT_FOUND, and the reviewer's requestUserInput is a
    `decision` question for the operator (Telegram), never the
    orchestrator's."""
    tmp_path.mkdir()
    w = World(tmp_path, monkeypatch, codex_runtime="app_server")
    log = codex_script(
        w,
        {
            "turns": [
                [
                    _tool_call(Q_E2E),
                    _decision_input(Q_REVIEW),
                    verdict_write("approved"),
                    {"complete": {}},
                ]
            ]
        },
    )
    w.start()
    try:
        assert w.config.settings.delivery.codex_routine_tool is False
        a = Agents(w)
        w.brain_script["routine"] = {Q_E2E: ("answer", A_E2E)}
        f = _codex_review(w, a)
        rid = f["review_run"]["id"]
        before = f["tg_before"]
        qid = w.wait(lambda: run_questions(w, rid), "the reviewer's question")[0]
        w.wait(lambda: len(w.telegram.sent) == before + 1, "it on Telegram")
        q = _q(w, qid)
        assert q["kind"] == "decision"
        refused = w.call(
            w.brain.call, "answer_question", {"question_id": qid, "text": "yes"}
        )
        assert refused["is_error"] is True and _q(w, qid)["status"] == "pending"
        r = w.answer(qid, {"answers": {Q_REVIEW: "no"}})
        assert r.status_code == 200, r.text
        facts = _delivered(w)
        inits = codex_received(log, "initialize")
        starts = codex_received(log, "thread/start")
        assert inits and all("capabilities" not in p for p in inits)
        assert len(starts) == 1 and "dynamicTools" not in starts[0]
        text = _turn_text(log)
        assert ROUTINE_OFF in text and worker_tools.TOOL not in text
        c1 = codex_reply(log, "c1")
        assert c1 is not None and c1["error"]["code"] == -32601
        u1 = codex_reply(log, "u1")
        assert u1["result"] == {"answers": {"q1": {"answers": ["no"]}}}
        assert _routine_events(w, rid) == []
        assert not any(
            c["tool"] == "answer_question" and not c["is_error"] for c in w.brain_calls
        )
        w.record(
            "codex, routine tool off",
            codex={
                "initialize_capabilities": _distinct(
                    p.get("capabilities") for p in inits
                ),
                "thread_start_dynamic_tools": ["dynamicTools" in p for p in starts],
                "prompt_routine_off": ROUTINE_OFF in text,
                "prompt_mentions_tool": worker_tools.TOOL in text,
                "tool_call_reply": c1["error"],
                "user_input_reply": u1["result"],
                "routine_tool_events": _routine_events(w, rid),
            },
            questions=[_q(w, qid)],
            answer_refused=refused["content"][0]["text"],
            telegram_question=telegram_lines(w, before)[0],
            **facts,
        )
        return w.transcript.steps
    finally:
        w.stop()


# M4 final security review (M2), a deliberate change: a review step never
# gets ask_orchestrator any more (the orchestrator must not steer a
# reviewer), so the two "tool on" Codex worlds below run the routine tool on a
# Codex PLANNER (was: the Codex reviewer) and stop at the plan gate. The
# tool-off world keeps its Codex reviewer: its question is the operator's.
def _plan_write(
    summary: str = "Make POST /queue answer 409 for a locked task.",
) -> list:
    """A scripted Codex planner's turn steps: plan.json and plan.md."""
    body = {
        "schema": "switchboard.plan/1",
        "step_id": "@STEP_ID@",
        "plan_file": "plan.md",
        "summary_plain": summary,
        "acceptance_criteria": ["POST /queue answers 409 for a locked task"],
        "risks": [],
        "open_decisions": [],
    }
    out = ".switchboard/out/@STEP_ID@"
    return [
        {"write": {"path": f"{out}/plan.json", "text": json.dumps(body)}},
        {"write": {"path": f"{out}/plan.md", "text": "# Plan\n\n1. Change it.\n"}},
    ]


def _codex_plan(w: World) -> dict:
    """Admission with a Codex planner persona -> the plan run on the real
    CodexRuntime -> the plan gate. Returns {task, plan_run, gate}."""
    from switchboard.core import persona_store
    from switchboard.core.personas import PersonaSpec

    pid = w.call(
        lambda: (
            persona_store.create_persona(
                w.core,
                PersonaSpec(
                    name="Codex planner",
                    role="plan",
                    runtime="codex",
                    capability="read_only",
                ),
            ).id
        )
    )
    tid = w.admit(
        "Queue 409", "Make POST /queue answer 409 for a locked task.", plan=pid
    )
    # M5 Task 12: under LangGraph the scripted plan run (one instant turn) can
    # finish before the admission settles (a graph invocation pauses after
    # its saves; the fake run is quicker): its step is then already succeeded.
    plan = w.wait(
        lambda: w.step("plan", "running") or w.step("plan", "succeeded"),
        "the plan run",
        60,
    )
    # end M5 Task 12
    prun = w.wait(lambda: w.run_of(plan), "the plan run row")
    assert prun["runtime"] == "codex" and prun["account"] == "codex-a"
    gate = w.wait(w.question, "the plan gate", 60)
    w.wait(lambda: w.telegram.sent, "the gate on Telegram")
    w.settle()
    return {"task": tid, "plan_run": prun, "gate": gate}


def _codex_tool_on(tmp_path, monkeypatch) -> list[dict]:
    """`delivery.codex_routine_tool` on: initialize carries experimentalApi,
    thread/start the dynamic tool; the planner's `ask_orchestrator` call is
    a routine question the orchestrator answers, and the `item/tool/call`
    reply is `success: true` with that text. Nothing reaches Telegram but
    the gate."""
    tmp_path.mkdir()
    w = World(
        tmp_path,
        monkeypatch,
        codex_runtime="app_server",
        delivery={"codex_routine_tool": True},
    )
    log = codex_script(
        w, {"turns": [[_tool_call(Q_E2E), *_plan_write(), {"complete": {}}]]}
    )
    w.start()
    try:
        w.brain_script["routine"] = {Q_E2E: ("answer", A_E2E)}
        f = _codex_plan(w)
        rid = f["plan_run"]["id"]
        [qid] = run_questions(w, rid)
        q = _q(w, qid)
        assert q["kind"] == "routine" and q["answered_by"] == "orchestrator"
        assert _routine_wake_for(w, qid)
        inits = codex_received(log, "initialize")
        assert {"experimentalApi": True} in [p.get("capabilities") for p in inits]
        starts = codex_received(log, "thread/start")
        assert len(starts) == 1
        # P2c Task 2: request_agent rides on the same switch
        assert starts[0]["dynamicTools"] == [
            worker_tools.codex_dynamic_tool(),
            worker_tools.codex_helper_tool(),
        ]
        text = _turn_text(log)
        assert ROUTINE_ON in text and worker_tools.TOOL in text
        c1 = codex_reply(log, "c1")
        assert c1["result"] == {
            "contentItems": [{"type": "inputText", "text": A_E2E}],
            "success": True,
        }
        assert _routine_events(w, rid) == [{"registered": True}]
        texts = [t[0] for t in telegram_lines(w)]
        assert len(texts) == 1  # the plan gate only
        w.record(
            "codex planner, routine tool on",
            codex={
                "initialize_capabilities": [
                    p.get("capabilities") for p in inits if p.get("capabilities")
                ],
                "thread_start_dynamic_tools": [
                    [t["name"] for t in p.get("dynamicTools", [])] for p in starts
                ],
                "prompt_routine_on": ROUTINE_ON in text,
                "tool_call_reply": c1["result"],
                "routine_tool_events": _routine_events(w, rid),
            },
            questions=[q],
            gate_kind=f["gate"]["kind"],
            telegram=len(texts),
        )
        return w.transcript.steps
    finally:
        w.stop()


def _codex_rejects_experimental(tmp_path, monkeypatch) -> list[dict]:
    """The setting on, but the app-server refuses `experimentalApi`: the run
    falls back to a plain connection without the tool, gets the "routine
    questions are off" note, the agent is told the tool is not there, and
    the plan still completes (a Codex planner, see above)."""
    tmp_path.mkdir()
    w = World(
        tmp_path,
        monkeypatch,
        codex_runtime="app_server",
        delivery={"codex_routine_tool": True},
    )
    log = codex_script(
        w,
        {
            "reject_experimental": True,
            "turns": [[*_plan_write(), {"complete": {}}]],
        },
    )
    w.start()
    try:
        f = _codex_plan(w)
        rid = f["plan_run"]["id"]
        starts = codex_received(log, "thread/start")
        assert len(starts) == 1 and "dynamicTools" not in starts[0]
        note = ROUTINE_OFF_NOTE.format(what="the experimental API")
        assert note in _run_messages(w, rid)
        assert _routine_events(w, rid) == [{"registered": False}]
        text = _turn_text(log)
        told = text.startswith("[switchboard] The ask_orchestrator tool is not")
        assert told
        assert run_questions(w, rid) == []
        w.record(
            "codex planner, routine tool on, experimentalApi refused",
            codex={
                "initialize_capabilities": _distinct(
                    p.get("capabilities") for p in codex_received(log, "initialize")
                ),
                "thread_start_dynamic_tools": ["dynamicTools" in p for p in starts],
                "run_note": note,
                "agent_told_tool_is_off": told,
                "composed_prompt_routine_on": ROUTINE_ON in text,
                "routine_tool_events": _routine_events(w, rid),
            },
            gate_kind=f["gate"]["kind"],
        )
        return w.transcript.steps
    finally:
        w.stop()


def test_m4_routine(tmp_path, monkeypatch):
    """The Claude world (written last into the artifact, with the other
    worlds' transcripts under their own keys)."""
    (tmp_path / "claude").mkdir()
    w = World(tmp_path / "claude", monkeypatch)
    w.start()
    try:
        _claude(w)
    finally:
        w.stop()
    others = {
        "orchestrator_off": _orchestrator_off(tmp_path / "off", monkeypatch),
        "codex_tool_off": _codex_tool_off(tmp_path / "cx_off", monkeypatch),
        "codex_tool_on": _codex_tool_on(tmp_path / "cx_on", monkeypatch),
        "codex_rejects_experimental": _codex_rejects_experimental(
            tmp_path / "cx_reject", monkeypatch
        ),
    }
    w.record("6 the other worlds", **others)
    w.write_artifact("m4_routine")
