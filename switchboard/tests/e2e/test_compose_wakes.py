"""031 Task 7: wake routing for composed tasks (`compose/wakes.py`):
`wait_for`, answers, invariant events and pause, each a fresh orchestrator
turn whose prompt holds only its tasks' notebooks; a chat message that names
a composed task opens a fresh user session (B-R9 to B-R12, B-R16, B-R29, F6,
F11, F15, F29).

Failure modes, written down before the code:
1. one task's worker text reaches another task's turn (Review Focus 4): a
   resumed session carries task A's summary into task B's wake; a merged
   events wake; the user wake's snapshot `worker_notes`; a render with
   another task's lines;
2. a met condition never wakes, or one that is not met wakes;
3. two wakes for one event (two idles in one tick, an invariant twice);
4. a timeout that never fires, or fires on every later tick;
5. a quiet account move wakes (B-R10), or an idle with no wait armed wakes
   (B-R9);
6. a composed agent's double failure or could-not-move raises a failure
   question or an interrupt instead of waking the orchestrator (B-R11,
   F11); an agent's own denied push wakes nothing (F29);
7. the fresh user session drops `message_id` or the connectors, stores its
   session id over the chat's, or a later unnamed message does not resume
   the chat session (F6, B-R12);
8. `wait_for` takes a timeout outside 60 s..4 h silently, an agent of
   another task, or leaves two waits armed;
9. a paused task wakes, its agents are not interrupted, a spawn goes
   through, or the resume loses the held wake or delivers two.

`test_wake_prompt_holds_only_its_tasks_notebooks` writes
`compose_wakes.e2e.json`: each wake's kind, task ids (aliased), the DATA
fence labels in its prompt and whether its session was fresh.
"""

import json

import pytest

from switchboard.compose import records
from switchboard.compose.agents import PAUSED
from switchboard.orchestrator.agent import SESSION_KEY, Orchestrator, WakeEvent
from switchboard.orchestrator.policy import MCP_PREFIX  # plan-approval wake tools
from switchboard.workflow import control
from tests.e2e.compose_harness import (
    ComposeWorld,
    agent_of,
    arm,
    crash_twice,
    deny_push,
    kinds,
    no_account_to_move,
    quiet_move,
    stall_twice,
    task_wakes,
    task_with_n_agents,
    task_with_two_agents,
    two_composed_tasks_with_agents,
)
from tests.e2e.m4r_harness import fence_labels


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
    world.start()
    yield world
    world.stop()


def entries(w: ComposeWorld, t: str, kind: str) -> list[str]:
    rows = w.rows(
        "SELECT text FROM notebook_entries WHERE task_id = ? AND kind = ?"
        " ORDER BY seq",
        t,
        kind,
    )
    return [r["text"] for r in rows]


def armed(w: ComposeWorld, t: str) -> list[dict]:
    return w.rows("SELECT * FROM compose_waits WHERE task_id = ? ORDER BY rowid", t)


# --- Review Focus 4 ----------------------------------------------------------------


def test_wake_prompt_holds_only_its_tasks_notebooks(w):
    a = w.agents
    w.chat("hello")  # the operator's chat session exists before anything
    t1, t2 = two_composed_tasks_with_agents(w, a)
    a.report(agent_of(w, t2), "T2-SECRET-SUMMARY")
    got = arm(w, t1, "all_idle")
    assert not got["is_error"], got
    a.idle(agent_of(w, t1), "T1 summary")
    w.settle_wakes()
    wake = w.brain_wakes()[-1]
    assert wake["kind"] == "task_event" and wake["reason"] == "compose.wait_met"
    assert wake["task_ids"] == [t1]
    assert "T1 summary" in wake["prompt"]
    assert "T2-SECRET-SUMMARY" not in wake["prompt"] and t2 not in wake["prompt"]
    assert "Status snapshot" not in wake["prompt"]
    assert "worker_notes" not in wake["prompt"]
    assert wake["fresh_session"] is True
    session = w.call(w.core.get_kv, SESSION_KEY)
    # a message that names t1: a fresh user session with its notebook only
    w.chat(f"how is {t1}?")
    uw = w.brain_wakes()[-1]
    assert uw["kind"] == "user_message" and uw["fresh_session"] is True
    assert uw["message_id"] is not None and uw["connectors_on"] is True  # F6
    assert f"how is {t1}?" in uw["prompt"] and "T1 summary" in uw["prompt"]
    assert t2 in uw["prompt"]  # its index line only, no notebook
    assert "T2-SECRET-SUMMARY" not in uw["prompt"]
    assert "Status snapshot" not in uw["prompt"]
    assert "worker_notes" not in uw["prompt"]
    assert "chat_tail" in fence_labels(uw["prompt"])
    assert "hello" in uw["prompt"]  # the chat tail, fenced
    assert w.call(w.core.get_kv, SESSION_KEY) == session  # never stored
    # a message that names no composed task: the chat session, resumed
    w.chat("what's the weather in the queue?")
    assert w.brain_wakes()[-1]["fresh_session"] is False  # B-R12
    assert "Status snapshot" in w.brain_wakes()[-1]["prompt"]
    w.chat("and the one after?")
    assert w.brain_wakes()[-1]["fresh_session"] is False
    assert w.call(w.core.get_kv, SESSION_KEY) == session
    w.record(
        "1 each wake's kind, task ids, fences and session",
        wakes=[
            {
                "kind": x["reason"] or x["kind"],
                "task_ids": x["task_ids"],
                "fences": fence_labels(x["prompt"]),
                "fresh_session": x["fresh_session"],
            }
            for x in w.brain_wakes()
        ],
    )
    w.write_artifact("compose_wakes")


# --- wait_for ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "until,events,wakes",
    [
        ("any_idle", ["a1"], 1),
        ("all_idle", ["a1"], 0),
        ("all_idle", ["a1", "a2"], 1),
        ("agent:a2", ["a1"], 0),
        ("agent:a2", ["a2"], 1),
    ],
)
def test_wait_conditions(w, until, events, wakes):
    a = w.agents
    t, (a1, a2) = task_with_two_agents(w, a)
    ids = {"a1": a1, "a2": a2}
    got = arm(w, t, until.replace("a2", a2))
    assert not got["is_error"], got
    for name in events:
        a.idle(ids[name], f"{name} done")
    w.settle_wakes()
    assert kinds(w, t) == ["compose.wait_met"] * wakes
    # 031 Task 8: the orchestrator's wait (a met one's turn ends with Core's)
    mine = [r for r in armed(w, t) if r["armed_by"] == "orchestrator"]
    # end 031 Task 8
    if wakes:
        assert w.brain_wakes()[-1]["task_ids"] == [t]
        assert mine[-1]["fired_why"] == "met"
    else:
        assert mine[-1]["fired_at"] is None


def test_timeout_wakes_once(w):
    t, _ = task_with_two_agents(w, w.agents)
    got = arm(w, t, "all_idle", 600)
    assert not got["is_error"], got
    w.tick(seconds=599)
    assert kinds(w, t) == []
    w.tick(seconds=2)
    assert kinds(w, t) == ["compose.wait_timeout"]
    w.settle_wakes()
    assert "timed out" in w.brain_wakes()[-1]["prompt"]
    # 031 Task 8: the orchestrator's wait (its turn ends with Core's)
    mine = [r for r in armed(w, t) if r["armed_by"] == "orchestrator"]
    assert mine[-1]["fired_why"] == "timeout"
    # end 031 Task 8
    w.tick(seconds=120)
    assert kinds(w, t) == ["compose.wait_timeout"]


def test_wait_for_bounds_and_scope(w):
    t, (a1, _) = task_with_two_agents(w, w.agents)
    b1 = w.seed_agent(w.open_composed("Other task", "Other, tested"))
    low = arm(w, t, "all_idle", 10)
    assert not low["is_error"] and "60" in low["result"], low
    assert "clamped" in low["result"], low
    high = arm(w, t, "all_idle", 99999)
    assert not high["is_error"] and "14400" in high["result"], high
    assert "clamped" in high["result"], high
    default = arm(w, t, "any_idle")
    assert not default["is_error"] and "1800" in default["result"], default
    assert "clamped" not in default["result"], default
    # one armed row: each wait_for replaced the one before
    rows = armed(w, t)
    assert [r["fired_why"] for r in rows] == ["cancelled", "cancelled", None]
    for bad in (f"agent:{b1}", "agent:t_000000000000", "some_idle", "agent:"):
        got = arm(w, t, bad)
        assert got["is_error"], (bad, got)
    assert len(armed(w, t)) == 3  # a refused wait_for writes nothing
    # an agent of this task: armed
    mine = arm(w, t, f"agent:{a1}")
    assert not mine["is_error"], mine


def test_wait_for_refused_while_compose_is_off(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch, enabled=False)
    w.start()
    try:
        got = w.tool_call("wait_for", {"task": "t_000000000000", "until": "any_idle"})
        assert got["is_error"] and "compose is off" in got["result"], got
    finally:
        w.stop()


# --- answers and invariant events ---------------------------------------------------


def test_answer_wakes_the_task(w):
    from tests.e2e.compose_harness import approved_task, open_ask

    t, _ = approved_task(w, w.agents)  # the plan approval, tapped
    w.settle_wakes()
    assert kinds(w, t) == ["compose.answered"]
    open_ask(w, t)
    assert w.tap_label(t, "OAuth") == "✓ OAuth"
    w.settle_wakes()
    assert kinds(w, t) == ["compose.answered", "compose.answered"]
    wake = w.brain_wakes()[-1]
    assert wake["task_ids"] == [t] and wake["reason"] == "compose.answered"
    assert "answer" in wake["prompt"]


def test_invariant_events_wake(w):
    a = w.agents
    t, agent = w.composed_with_build_agent(a)
    children = [agent]
    deny_push(w, a, agent)
    children.append(crash_twice(w, t))
    children.append(stall_twice(w, t))
    children.append(no_account_to_move(w, t))
    # 031 Task 8: Core's wait, armed when a turn ends with agents live and
    # nothing armed, wakes too (every live agent idle, or 30 min later)
    core_wait = ("compose.wait_met", "compose.wait_timeout")
    assert [k for k in kinds(w, t) if k not in core_wait] == [
        "compose.push_denied",
        "compose.agent_failed",
        "compose.agent_failed",
        "compose.agent_waiting",
    ]
    # end 031 Task 8
    # 031 Task 8 fix: B-R11, the orchestrator decides: no invariant event
    # interrupts. The one interrupt is Core's end of turn (B-R15): this
    # orchestrator does nothing, and a passive turn that leaves only the idle
    # agent raises one compose.idle (an agent steered here would stall in
    # the stall scenario's ticks).
    assert [i["event_kind"] for i in w.interrupts(t)] == ["compose.idle"]
    idle_q = w.pending_question(t)
    assert idle_q.body["compose"] == "idle"
    # end 031 Task 8 fix
    for child in children:
        assert w.interrupts(child) == []
    runs = [r["id"] for c in children for r in w.rows(
        "SELECT id FROM runs WHERE task_id = ?", c)]  # fmt: skip
    marks = ",".join("?" * len(runs))
    failures = w.rows(
        f"SELECT id FROM questions WHERE kind = 'failure' AND run_id IN ({marks})",
        *runs,
    )
    assert failures == []  # F11: agents never ask the operator
    lines = entries(w, t, "core")
    for needle in ("push", "crash", "stall", "could not move"):
        assert any(needle in line for line in lines), (needle, lines)
    states = [w.agent(c).state for c in children]
    assert states == ["idle", "stopped", "stopped", "waiting"]
    w.settle_wakes()
    reasons = [x["reason"] for x in w.brain_wakes() if x["reason"]]
    assert reasons == kinds(w, t)


def test_quiet_move_and_unarmed_idle_wake_nothing(w):
    a = w.agents
    t, (a1,) = task_with_n_agents(w, 1)
    quiet_move(w, a1)
    moved = w.rows(
        "SELECT decision FROM attention_items WHERE event_kind = 'run.account_moved'"
    )
    assert moved == [{"decision": "unread"}]
    a.idle(a1, "UNARMED-SUMMARY")  # no wait armed (B-R9)
    w.settle()
    assert kinds(w, t) == [] and task_wakes(w, t) == 0
    assert "UNARMED-SUMMARY" in w.notebook(t)


def test_one_wake_per_event(w):
    a = w.agents
    t, (a1, a2) = task_with_two_agents(w, a)
    arm(w, t, "any_idle")
    r1, r2 = w.agent(a1).run_id, w.agent(a2).run_id

    async def both_idle() -> None:
        await w.manager.turn_finished(r1, "one")
        await w.manager.turn_finished(r2, "two")

    w.call(both_idle)
    w.settle_wakes()
    assert kinds(w, t) == ["compose.wait_met"]
    waker = w.app.state.compose_waker

    def twice() -> None:
        waker.invariant(t, "compose.agent_failed", "agent x failed: crash")
        waker.invariant(t, "compose.agent_failed", "agent x failed: crash")

    w.call(twice)
    assert kinds(w, t) == ["compose.wait_met", "compose.agent_failed"]
    w.settle_wakes()
    # the wake started: the next one goes through again
    w.call(waker.invariant, t, "compose.agent_failed", "agent y failed: stall")
    assert kinds(w, t) == ["compose.wait_met"] + ["compose.agent_failed"] * 2


# --- pause and resume (B-R29) -------------------------------------------------------


def test_pause_holds_wakes_and_resume_delivers_one(w):
    a = w.agents
    t, (a1, a2) = task_with_two_agents(w, a)
    arm(w, t, "any_idle")
    before = task_wakes(w, t)
    w.chat(f"pause {t}", brain_calls=[("pause_delivery", {"task_id": t})])
    paused = w.brain_calls[-1]
    assert not paused["is_error"], paused
    wf = w.call(records.get, w.core, t).workflow_id
    assert w.call(control.is_paused, w.core, wf)
    assert w.interrupted_runs() == {a1, a2}
    a.idle(a1, "x")
    a.idle(a2, "y")
    w.call(w.app.state.compose_waker.invariant, t, "compose.agent_failed", "z")
    assert task_wakes(w, t) == before
    held = w.call(w.core.get_kv, f"compose.held_wake.{t}")
    assert held is not None and json.loads(held)["count"] == 2
    spawn = w.spawn_raw(t, "read", "claude")
    assert spawn["is_error"] and spawn["result"] == PAUSED.format(id=t), spawn
    w.chat(f"resume {t}", brain_calls=[("resume_delivery", {"task_id": t})])
    resumed = w.brain_calls[-1]
    assert not resumed["is_error"], resumed
    assert w.sent_texts(a1)[-1] == control.RESUME_TEXT
    assert w.sent_texts(a2)[-1] == control.RESUME_TEXT
    assert task_wakes(w, t) == before + 1
    assert w.call(w.core.get_kv, f"compose.held_wake.{t}") is None
    assert not w.call(control.is_paused, w.core, wf)
    w.settle_wakes()
    assert w.brain_wakes()[-1]["task_ids"] == [t]


def test_task_event_never_merged():
    task = WakeEvent("task_event", "compose.wait_met: x", task_ids=("t_a",))
    one = WakeEvent("run_idle", "idle 1")
    two = WakeEvent("run_idle", "idle 2")
    got = Orchestrator.wakes([one, task, two])
    assert got[0] == task and got[0].task_ids == ("t_a",)
    assert [e.kind for e in got] == ["task_event", "events"]
    assert got[1].task_ids == ()


# --- 031 Task 7 correction 1 ---------------------------------------------------------


def test_pause_leaves_an_agent_waiting_for_its_limit_alone(w):
    """vd_5690f278a6a4/p1: only the agents the pause interrupts are told to
    carry on; one waiting for its account's reset keeps waiting."""
    from switchboard.core import run_recovery

    t, (runner,) = task_with_n_agents(w, 1)
    waiting = no_account_to_move(w, t)
    wait_run = w.agent(waiting).run_id
    assert w.agent(waiting).state == "waiting"
    assert w.call(run_recovery.waiting, w.manager, wait_run)
    w.chat(f"pause {t}", brain_calls=[("pause_delivery", {"task_id": t})])
    assert not w.brain_calls[-1]["is_error"], w.brain_calls[-1]
    wf = w.call(records.get, w.core, t).workflow_id
    record = w.call(control.paused, w.core, wf)
    assert record["interrupted_agents"] == [w.agent(runner).run_id]
    assert w.interrupted_runs() == {runner}
    w.chat(f"resume {t}", brain_calls=[("resume_delivery", {"task_id": t})])
    assert not w.brain_calls[-1]["is_error"], w.brain_calls[-1]
    assert w.sent_texts(runner)[-1] == control.RESUME_TEXT
    assert control.RESUME_TEXT not in w.sent_texts(waiting)
    assert w.agent(waiting).state == "waiting"
    assert w.call(run_recovery.waiting, w.manager, wait_run)
    assert w.run_events(wait_run, run_recovery.WAIT_ENDED) == []


def test_a_wake_the_orchestrator_cannot_run_yet_is_kept(w):
    """vd_5690f278a6a4/p2: no Claude account is ready for the orchestrator
    when a wait is met: the wake is kept, then delivered exactly once when
    an account is ready again."""
    from datetime import timedelta

    from switchboard.core import account_state

    a = w.agents
    t, (a1, _) = task_with_two_agents(w, a)
    arm(w, t, "any_idle")
    until = w.clock.now + timedelta(seconds=1)
    for acct in w.config.accounts:
        if acct.provider == "claude":
            w.call(
                account_state.set_typed_cooldown, w.core, acct.alias, until,
                "session", "session limit reached",
            )  # fmt: skip
    before = len(w.brain_wakes())
    a.idle(a1, "done")
    assert kinds(w, t) == ["compose.wait_met"]
    orch = w.app.state.orchestrator
    w.wait(lambda: any(e.reason == "compose.wait_met" for e in orch._kept), "kept")
    assert len(w.brain_wakes()) == before  # nothing ran
    # a repeat while it is kept folds into it (no second wake)
    w.call(w.app.state.compose_waker.wake, (t,), "compose.wait_met", "again")
    assert kinds(w, t) == ["compose.wait_met"]
    w.clock.advance(timedelta(seconds=5))  # the accounts are ready again
    w.wait(
        lambda: any(x["reason"] == "compose.wait_met" for x in w.brain_wakes()),
        "the kept wake",
        seconds=15,
    )
    w.settle()
    met = [x for x in w.brain_wakes() if x["reason"] == "compose.wait_met"]
    assert len(met) == 1 and met[0]["task_ids"] == [t]
    assert met[0]["kind"] == "task_event"
    assert orch._kept == [] and kinds(w, t) == ["compose.wait_met"]


# --- plan-approval wake tools (task t_db4bad6d4f62) ----------------------------------


def test_plan_approval_wake_tools_from_the_first_turn(w):
    """The Approve tap wakes the orchestrator in a task-event session that is
    shown every composed-task tool, and that wake's first turn calls
    message_agent, note and wait_for, all of which run (the jo-loans
    incident: each got `No such tool available`). Writes
    `compose_plan_approval_tools.e2e.json`, with the tools' real
    (mcp__switchboard__) names."""
    from tests.e2e.compose_harness import (
        APPROVED_TEXT,
        PLAN,
        PLAN_PATH,
        Rule,
        WakeView,
        settle_orchestrator,
    )

    a = w.agents
    t, agent = w.composed_with_build_agent(a)
    a.commit_plan(agent, PLAN_PATH, PLAN)
    got = w.brain_user_wake(
        f"plan of {t}",
        calls=[
            ("request_plan_approval", {"task": t, "plan_ref": f"{agent}:{PLAN_PATH}"})
        ],
    )
    assert not got["is_error"], got

    def answered(v: WakeView) -> bool:
        return v.kind == "task_event" and "compose.answered" in v.text.split("\n", 1)[0]

    calls = [
        ("message_agent", {"agent_id": agent, "text": APPROVED_TEXT}),
        ("note", {"task": t, "text": "Plan approved; the build agent builds it."}),
        ("wait_for", {"task": t, "until": "all_idle"}),
    ]
    w.compose_script.append(Rule(answered, calls))
    sessions, wakes = len(w.brain_sessions), len(w.brain_wakes())
    before = len(w.brain_calls)
    assert w.tap_label(t, "Approve") == "✓ Approve"
    w.wait(lambda: len(w.brain_calls) >= before + len(calls), "the Approve calls")
    settle_orchestrator(w)

    wake = w.brain_wakes()[wakes]
    assert wake["kind"] == "task_event" and wake["reason"] == "compose.answered"
    assert wake["task_ids"] == [t] and wake["fresh_session"] is True
    session = w.brain_sessions[sessions]
    assert session["kind"] == "task_event"  # its own session, as in production
    composed = {
        "spawn_agent", "message_agent", "stop_agent", "wait_for", "note",
        "request_plan_approval", "ask_operator", "push_branch", "open_pr", "finish",
        "status", "progress", "notebook_read", "github_read", "linear_read",
    }  # fmt: skip
    assert composed <= set(session["shown"]), composed - set(session["shown"])
    made = w.brain_calls[before : before + len(calls)]
    assert [c["tool"] for c in made] == ["message_agent", "note", "wait_for"]
    assert [c["is_error"] for c in made] == [False, False, False], made
    assert any(APPROVED_TEXT in x for x in w.sent_texts(agent))  # it got the message
    w.record(
        "1 the Approve wake: its session, the tools it is shown, its calls",
        wake={k: wake[k] for k in ("kind", "reason", "task_ids")},
        session={
            "kind": session["kind"],
            "shown": [MCP_PREFIX + n for n in session["shown"]],
        },
        calls=[
            {"tool": MCP_PREFIX + c["tool"], "is_error": c["is_error"]} for c in made
        ],
    )
    w.write_artifact("compose_plan_approval_tools")
