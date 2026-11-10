"""031 Task 8: the per-task turn cap, the end-of-turn rule and budgets for
composed tasks (`compose/caps.py`; B-R13 to B-R15, B-R24, F11, F12, F13c,
Review Focus 5).

Failure modes, written down before the code:
1. a 41st worker-wake turn acts (spawns, messages, pushes) freely;
2. the 40th turn is refused (off by one: turns are counted at a wake's
   start, so the 40th is already counted while it runs);
3. a wake counted twice: an attempt that failed and was retried, or a kept
   wake replayed after the orchestrator recovered;
4. an operator wake counted, or refused at the cap;
5. Extend does not renew the cap, or renews it without waking the task;
6. a second cap or idle interrupt while one is open;
7. a cap or idle question while the plan approval or an ask is open (that
   question is already the task's one interrupt, F13c);
8. a turn that leaves live agents with nothing armed;
9. a task with no agent, no wait and no question left silent;
10. an idle question for a paused or finished task;
11. a composed child's spend not rolled up into the parent's budget (F12);
12. a child raising its own cap question (F11), or the parent's budget
    question raised twice, or lost while another question was open;
13. the budget cap interrupting or stopping agents in flight (068 Task 4:
    new work from a worker wake is refused, test_compose_why);
14. Stop leaving agents live;
15. the P2c helper roll-up changed (its artifacts stay byte-identical);
16. an agent count refused (B-R24: there is none);
17. a turn that leaves only idle agents arms a wait that is already met and
    never fires (031 Task 8 fix).

`test_every_task_ends_moving_or_as_one_interrupt` writes
`compose_caps.e2e.json`: each Review Focus 5 script's end state.
"""

import json
from datetime import timedelta

import pytest

from switchboard.compose import caps as compose_caps
from switchboard.compose import records
from switchboard.core import usage
from switchboard.core.store import iso
from switchboard.orchestrator import push_ci
from switchboard.orchestrator.agent import WakeEvent
from switchboard.workflow import records as wrecords
from tests.e2e.compose_harness import (
    ComposeWorld,
    Rule,
    approved_task,
    burn_turns,
    fail_next_asks,
    fresh_task,
    kinds,
    open_ask,
    settle_orchestrator,
    state,
    task_spend,
    task_wake,
    tick_budgets,
)

TASK_WAKE = "task_event"


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
    # room for every scenario's agents to run (none waits queued)
    world.config_capacity(
        max_concurrent_runs=16,
        accounts={
            "claude": [("claude-a", 8), ("claude-b", 8)],
            "codex": [("codex-a", 4)],
        },
    )
    world.start()
    yield world
    world.stop()


@pytest.fixture
def a(w):
    return w.agents


def keep_acting(w: ComposeWorld, t: str, agent: str) -> Rule:
    """The orchestrator's script for a runaway: every worker wake about `t`
    messages its agent."""
    rule = Rule(
        lambda v: v.kind == TASK_WAKE and t in v.task_ids,
        [("message_agent", {"agent_id": agent, "text": "keep going"})],
    )
    w.compose_script.append(rule)
    return rule


def core_lines(w: ComposeWorld, t: str) -> list[str]:
    rows = w.rows(
        "SELECT text FROM notebook_entries WHERE task_id = ? AND author = 'core'"
        " ORDER BY seq",
        t,
    )
    return [r["text"] for r in rows]


def armed_rows(w: ComposeWorld, t: str) -> list[dict]:
    return w.rows(
        "SELECT until, armed_by, fired_why FROM compose_waits WHERE task_id = ?"
        " ORDER BY rowid",
        t,
    )


def refusals(calls: list[dict]) -> list[str]:
    return [c["tool"] for c in calls if "turn cap reached" in str(c["result"])]


# --- Review Focus 5 ------------------------------------------------------------------


def runaway_41_turns(w: ComposeWorld, a, t: str, agent: str) -> dict:
    rule = keep_acting(w, t, agent)
    try:
        burn_turns(w, t, 40)
        assert refusals(w.brain_calls[-40:]) == []
        burn_turns(w, t, 1)
        last = w.brain_calls[-1]
        assert last["is_error"] and "turn cap reached" in last["result"], last
    finally:
        w.compose_script.remove(rule)
    return {"41st call": [last["tool"], last["result"]]}


def turn_with_nothing_armed(w: ComposeWorld, a, t: str, agent: str | None) -> dict:
    calls = task_wake(w, t, [("note", {"task": t, "text": "looked at it"})])
    assert not calls[-1]["is_error"], calls
    return {}


def agents_live_no_wait(w: ComposeWorld, a, t: str, agent: str) -> dict:
    task_wake(w, t, [("note", {"task": t, "text": "agents are on it"})])
    return {"core lines": core_lines(w, t)[-1:]}


def spawn_then_forget(w: ComposeWorld, a, t: str, agent: str | None) -> dict:
    spawn = {"task": t, "brief": "build it", "runtime": "claude",
             "capability": "build"}  # fmt: skip
    calls = task_wake(w, t, [("spawn_agent", spawn)])
    assert not calls[-1]["is_error"], calls
    made = json.loads(calls[-1]["result"])["agent_id"]
    w.add_ref("agents", made)
    a.idle(made, "built it")  # the Core-armed all_idle wait is met
    settle_orchestrator(w)
    return {"waits": armed_rows(w, t), "wakes": kinds(w, t)}


def cap_extend_then_runaway_again(w: ComposeWorld, a, t: str, agent: str) -> dict:
    rule = keep_acting(w, t, agent)
    try:
        burn_turns(w, t, 41)
        assert state(w, t).open_kinds == ["compose.cap"]
        assert w.tap_label(t, "Extend") == "✓ Extend"
        settle_orchestrator(w)
        after_extend = state(w, t)
        assert after_extend.turn_cap == 80 and after_extend.turns == 42
        assert not w.brain_calls[-1]["is_error"], w.brain_calls[-1]  # it acts
        burn_turns(w, t, 39)
    finally:
        w.compose_script.remove(rule)
    return {"after extend": [after_extend.turns, after_extend.turn_cap]}


SCRIPTS = (
    (runaway_41_turns, 1),
    (turn_with_nothing_armed, 0),
    (agents_live_no_wait, 1),
    (spawn_then_forget, 0),
    (cap_extend_then_runaway_again, 1),
)


def test_every_task_ends_moving_or_as_one_interrupt(w, a):
    for script, n_agents in SCRIPTS:
        t, agents = fresh_task(w, n_agents)
        facts = script(w, a, t, agents[0] if agents else None)
        settle_orchestrator(w)
        s = state(w, t)
        assert s.armed_wait or s.open_interrupts == 1 or s.finished, (
            script.__name__,
            s,
        )
        assert s.open_interrupts <= 1, (script.__name__, s)
        w.record(
            f"{script.__name__}: the task's end state",
            task=t,
            turns=s.turns,
            turn_cap=s.turn_cap,
            armed_wait=s.armed_wait,
            open_interrupts=s.open_kinds,
            interrupts=[i["event_kind"] for i in w.interrupts(t)],
            finished=s.finished,
            **facts,
        )
    # what each script must end as, not only "moving or one interrupt"
    ends = {step["step"].split(":")[0]: step for step in w.transcript.steps}
    assert ends["runaway_41_turns"]["open_interrupts"] == ["compose.cap"]
    assert ends["turn_with_nothing_armed"]["open_interrupts"] == ["compose.idle"]
    assert ends["agents_live_no_wait"]["armed_wait"] == "core"
    assert ends["agents_live_no_wait"]["open_interrupts"] == []
    # 031 Task 8 fix, a deliberate change: its agent is idle, so the end of
    # the met wait's turn raises the one idle interrupt (no dead Core wait)
    assert ends["spawn_then_forget"]["open_interrupts"] == ["compose.idle"]
    assert ends["cap_extend_then_runaway_again"]["open_interrupts"] == ["compose.cap"]
    assert ends["cap_extend_then_runaway_again"]["interrupts"] == [
        "compose.cap",
        "compose.cap",
    ]
    w.write_artifact("compose_caps")


# --- the cap -------------------------------------------------------------------------

YES_NO = ["Yes", "No"]
ACTING_AT_CAP = (
    "spawn_agent",
    "message_agent",
    "stop_agent",
    "wait_for",
    "open_pr",
    "request_plan_approval",
    "push_branch",
)


def test_turn_40_refuses_acting_tools_except_ask_finish_note(w):
    t, (agent,) = fresh_task(w, 1)
    spawn = {"task": t, "brief": "review it", "runtime": "claude",
             "capability": "review"}  # fmt: skip
    burn_turns(w, t, 39)
    fortieth = task_wake(w, t, [("spawn_agent", spawn)])
    assert not fortieth[-1]["is_error"], fortieth  # turn 40 acts (R8-1)
    assert state(w, t).turns == 40
    calls = [
        ("spawn_agent", spawn),
        ("message_agent", {"agent_id": agent, "text": "go on"}),
        ("stop_agent", {"agent_id": agent}),
        ("wait_for", {"task": t, "until": "all_idle"}),
        ("open_pr", {"task": t, "title": "Login", "body": "b"}),
        ("request_plan_approval", {"task": t, "plan_ref": f"{agent}:docs/p.md"}),
        ("push_branch", {"task": t, "agent_id": agent}),
        ("note", {"task": t, "text": "asking the operator"}),
        ("notebook_read", {"task": t}),
        (
            "ask_operator",
            {"task": t, "question": "More turns?", "options": YES_NO,
             "why": "money", "recommendation": "yes"},
        ),
    ]
    got = task_wake(w, t, calls)
    assert [c["tool"] for c in got] == [n for n, _ in calls]
    assert refusals(got) == list(ACTING_AT_CAP), got
    for c in got[len(ACTING_AT_CAP) :]:
        assert not c["is_error"], c
    s = state(w, t)
    assert s.turns == 41 and s.open_kinds == ["compose.ask"]  # no cap question
    assert w.call(records.agent, w.core, agent).state != "stopped"
    # finish is allowed at the cap too
    t2, _ = fresh_task(w, 1)
    burn_turns(w, t2, 40)
    done = task_wake(w, t2, [("finish", {"task": t2, "outcome": "cancelled"})])
    assert not done[-1]["is_error"], done
    s2 = state(w, t2)
    assert s2.finished and s2.turns == 41 and s2.open_interrupts == 0


def test_extend_renews_by_40(w):
    t, (agent,) = fresh_task(w, 1)
    rule = keep_acting(w, t, agent)
    try:
        burn_turns(w, t, 41)
        assert state(w, t).open_kinds == ["compose.cap"]
        burn_turns(w, t, 1)  # a second over-cap turn: no second interrupt
        assert [i["event_kind"] for i in w.interrupts(t)] == ["compose.cap"]
        assert refusals(w.brain_calls[-1:]) == ["message_agent"]
        assert w.tap_label(t, "Extend") == "✓ Extend"
        settle_orchestrator(w)
    finally:
        w.compose_script.remove(rule)
    s = state(w, t)
    assert s.turn_cap == 80 and s.turns == 43 and s.open_interrupts == 0
    assert kinds(w, t)[-1] == "compose.answered"
    assert not w.brain_calls[-1]["is_error"], w.brain_calls[-1]  # it acts again
    renewed = w.events(kind=compose_caps.RENEW_EVENT)
    assert [(e["subject_id"], e["turn_cap"]) for e in renewed] == [(t, 80)]


def test_cap_stop_cancels_the_task_and_stops_its_agents(w):
    t, agents = fresh_task(w, 2)
    rule = keep_acting(w, t, agents[0])
    try:
        burn_turns(w, t, 41)
    finally:
        w.compose_script.remove(rule)
    assert w.tap_label(t, "Stop") == "✓ Stop"
    settle_orchestrator(w)
    assert w.task(t)["status"] == "cancelled"
    assert records.get(w.core, t).finished_outcome == "cancelled"
    assert {w.agent(x).state for x in agents} == {"stopped"}
    assert state(w, t).open_interrupts == 0


def test_operator_wakes_never_count_and_are_never_refused_at_the_cap(w):
    t, _ = fresh_task(w, 1)
    burn_turns(w, t, 40)
    assert state(w, t).turns == 40
    spawn = {"task": t, "brief": "review it", "runtime": "claude",
             "capability": "review"}  # fmt: skip
    w.chat(f"spawn a reviewer on {t}", brain_calls=[("spawn_agent", spawn)])
    settle_orchestrator(w)
    assert w.brain_calls[-1]["is_error"] is False, w.brain_calls[-1]
    s = state(w, t)
    assert s.turns == 40 and s.turn_cap == 80  # the named task's cap renewed
    # another message naming it: the task is no longer at its cap
    w.chat(f"how is {t}?")
    settle_orchestrator(w)
    s = state(w, t)
    assert s.turns == 40 and s.turn_cap == 80


def runaway_then_named(w: ComposeWorld) -> tuple[str, str]:
    """A runaway past the cap (its compose.cap question open), then the
    operator's message names the task: (task, agent)."""
    t, (agent,) = fresh_task(w, 1)
    rule = keep_acting(w, t, agent)
    try:
        burn_turns(w, t, 41)
    finally:
        w.compose_script.remove(rule)
    assert state(w, t).open_kinds == ["compose.cap"]
    w.chat(f"keep going on {t}")
    settle_orchestrator(w)
    return t, agent


def test_an_operator_message_closes_the_open_cap_question(w):
    t, _ = runaway_then_named(w)
    s = state(w, t)
    assert s.turn_cap == 80 and s.turns == 41 and s.open_kinds == []
    renewed = w.events(kind=compose_caps.RENEW_EVENT)
    assert [(e["subject_id"], e["turn_cap"]) for e in renewed] == [(t, 80)]
    ask = {"task": t, "question": "Which login?", "options": YES_NO,
           "why": "taste", "recommendation": "yes"}  # fmt: skip
    got = task_wake(w, t, [("ask_operator", ask)])
    assert not got[-1]["is_error"], got
    s = state(w, t)
    assert s.open_kinds == ["compose.ask"] and s.turn_cap == 80


def test_a_budget_crossing_after_the_message_is_asked(w, a):
    w.config.settings.budget.max_task_cost_usd = 1.0
    t, agent = runaway_then_named(w)
    a.spend(agent, usd=1.1)
    tick_budgets(w)
    tick_budgets(w)
    kinds_of_t = [i["event_kind"] for i in w.interrupts(t)]
    assert kinds_of_t == ["compose.cap", "budget.cap"]
    assert state(w, t).open_kinds == ["budget.cap"]


def test_an_ask_answered_at_the_cap_renews_it(w):
    t, _ = fresh_task(w, 1)
    burn_turns(w, t, 40)
    ask = {"task": t, "question": "Keep going?", "options": YES_NO,
           "why": "money", "recommendation": "yes"}  # fmt: skip
    got = task_wake(w, t, [("ask_operator", ask)])
    assert not got[-1]["is_error"], got
    assert state(w, t).open_kinds == ["compose.ask"]  # no cap question
    assert w.tap_label(t, "Yes") == "✓ Yes"
    settle_orchestrator(w)
    s = state(w, t)
    assert s.turn_cap == 80 and s.turns == 42 and s.open_interrupts == 0


def test_turns_count_once_per_wake(w):
    t, _ = fresh_task(w, 1)
    # a wake whose first attempt fails is retried: one turn
    fail_next_asks(w, 1)
    burn_turns(w, t, 1)
    assert state(w, t).turns == 1
    # a compose wake that cannot run is kept, then replayed: one turn
    orch = w.app.state.orchestrator
    fail_next_asks(w, 3)
    kept = WakeEvent(
        TASK_WAKE, f"compose.wait_timeout: task {t}: timed out", task_ids=(t,),
        reason="compose.wait_timeout",
    )  # fmt: skip
    w.call(orch.submit, kept)
    settle_orchestrator(w)
    assert len(w.call(lambda: orch._kept)) == 1
    assert state(w, t).turns == 2
    w.chat("hello again")  # the operator's message: recovered, replayed
    settle_orchestrator(w)
    assert w.call(lambda: orch._kept) == []
    replays = [x for x in w.brain_wakes() if x["kind"] == TASK_WAKE]
    assert replays[-1]["reason"] == "compose.wait_timeout"
    assert state(w, t).turns == 2  # the replay counted nothing
    turns = w.events(kind=compose_caps.TURN_EVENT)
    assert [e["turn"] for e in turns] == [1, 2]
    assert len({e["wake_id"] for e in turns}) == 2


def test_no_agent_count_is_ever_refused(w):
    t, _ = fresh_task(w, 10)
    live = w.call(records.agents, w.core, t, live_only=True)
    assert len(live) == 10
    spawn = {"task": t, "brief": "one more", "runtime": "claude",
             "capability": "read"}  # fmt: skip
    got = task_wake(w, t, [("spawn_agent", spawn)])
    assert not got[-1]["is_error"], got
    assert len(w.call(records.agents, w.core, t, live_only=True)) == 11


# --- the end-of-turn rule -------------------------------------------------------------


def test_a_turn_leaving_live_agents_arms_cores_wait(w):
    t, _ = fresh_task(w, 1)
    task_wake(w, t, [("note", {"task": t, "text": "watching"})])
    wait = w.call(records.armed_wait, w.core, t)
    assert wait is not None and wait.until == "all_idle" and wait.armed_by == "core"
    assert wait.deadline == iso(w.clock.now + timedelta(seconds=1800))
    assert any("Core armed" in line for line in core_lines(w, t))
    assert state(w, t).open_interrupts == 0
    # the next turn finds it armed: nothing more
    task_wake(w, t, [("note", {"task": t, "text": "still watching"})])
    assert len(armed_rows(w, t)) == 1


# 031 Task 8 fix
def test_a_turn_leaving_only_idle_agents_raises_one_idle_interrupt(w, a):
    t, (agent,) = fresh_task(w, 1)
    a.idle(agent, "done")
    task_wake(w, t, [("note", {"task": t, "text": "the agent is done"})])
    s = state(w, t)
    assert s.open_kinds == ["compose.idle"] and s.armed_wait is None
    assert [r for r in armed_rows(w, t) if r["armed_by"] == "core"] == []
    assert core_lines(w, t)[-1] == compose_caps.IDLE_LINE
    task_wake(w, t, [("note", {"task": t, "text": "still done"})])
    assert [i["event_kind"] for i in w.interrupts(t)] == ["compose.idle"]
    assert [r for r in armed_rows(w, t) if r["armed_by"] == "core"] == []


def test_a_turn_with_one_busy_and_one_idle_agent_arms_cores_wait(w, a):
    t, (busy, done) = fresh_task(w, 2)
    a.idle(done, "done")
    task_wake(w, t, [("note", {"task": t, "text": "one is still at work"})])
    wait = w.call(records.armed_wait, w.core, t)
    assert wait is not None and wait.until == "all_idle" and wait.armed_by == "core"
    assert core_lines(w, t)[-1] == compose_caps.WAIT_LINE.format(n=1, s=1800)
    assert "1 live agent(s)" in core_lines(w, t)[-1]
    assert state(w, t).open_interrupts == 0
    a.idle(busy, "done too")
    settle_orchestrator(w)
    assert kinds(w, t)[-1] == "compose.wait_met"


# end 031 Task 8 fix


def test_no_cap_or_idle_interrupt_while_a_question_is_open(w):
    t, _ = fresh_task(w, 0)
    open_ask(w, t)
    settle_orchestrator(w)
    burn_turns(w, t, 41)  # over the cap, no agent, no wait: the ask is open
    s = state(w, t)
    assert s.turns == 41 and s.open_kinds == ["compose.ask"]
    assert [i["event_kind"] for i in w.interrupts(t)] == ["compose.ask"]


def test_no_cap_or_idle_interrupt_while_a_ci_question_is_open(w, a):
    t, agent = approved_task(w, a)
    a.commit(agent, {".github/workflows/ci.yml": "on: push\njobs: {}\n"})
    got = task_wake(w, t, [("push_branch", {"task": t, "agent_id": agent})])
    assert json.loads(got[-1]["result"])["status"] == "asked", got
    stopped = w.tool_call("stop_agent", {"agent_id": agent})
    assert not stopped["is_error"], stopped
    settle_orchestrator(w)
    burn_turns(w, t, 41)  # no agent, nothing armed, over the cap
    s = state(w, t)
    assert s.turns > s.turn_cap and s.armed_wait is None
    assert s.open_kinds == [push_ci.GATE_KIND]


def test_idle_resume_wakes_compose_resume(w):
    t, _ = fresh_task(w, 0)
    task_wake(w, t, [("note", {"task": t, "text": "nothing to do yet"})])
    assert state(w, t).open_kinds == ["compose.idle"]
    task_wake(w, t, [("note", {"task": t, "text": "still nothing"})])
    assert [i["event_kind"] for i in w.interrupts(t)] == ["compose.idle"]
    spawn = {"task": t, "brief": "build it", "runtime": "claude",
             "capability": "build"}  # fmt: skip
    resume = Rule(
        lambda v: (
            v.kind == TASK_WAKE and t in v.task_ids and "compose.resume" in v.text
        ),
        [("spawn_agent", spawn)],
    )
    w.compose_script.append(resume)
    try:
        assert w.tap_label(t, "Resume") == "✓ Resume"
        settle_orchestrator(w)
    finally:
        w.compose_script.remove(resume)
    assert kinds(w, t)[-1] == "compose.resume"
    assert not w.brain_calls[-1]["is_error"], w.brain_calls[-1]
    s = state(w, t)
    assert s.open_interrupts == 0 and s.armed_wait == "core"


def test_idle_stop_cancels_the_task(w):
    t, _ = fresh_task(w, 0)
    task_wake(w, t, [("note", {"task": t, "text": "nothing to do"})])
    assert w.tap_label(t, "Stop") == "✓ Stop"
    settle_orchestrator(w)
    assert w.task(t)["status"] == "cancelled"
    assert state(w, t).open_interrupts == 0


def test_idle_not_raised_when_paused_or_finished(w):
    paused, _ = fresh_task(w, 0)
    w.chat(f"pause {paused}", brain_calls=[("pause_delivery", {"task_id": paused})])
    settle_orchestrator(w)
    task_wake(w, paused, [("note", {"task": paused, "text": "paused"})])
    assert state(w, paused).open_interrupts == 0
    finished, _ = fresh_task(w, 0)
    task_wake(w, finished, [("finish", {"task": finished, "outcome": "cancelled"})])
    s = state(w, finished)
    assert s.finished and s.open_interrupts == 0


# --- budgets -------------------------------------------------------------------------


def test_child_spend_counts_against_the_parent_budget(w, a):
    w.config.settings.budget.max_task_cost_usd = 1.0
    t, agents = fresh_task(w, 3)
    for ag in agents:
        a.spend(ag, usd=0.4)
    assert task_spend(w, t) == pytest.approx(1.2)
    assert [task_spend(w, ag) for ag in agents] == [0.4, 0.4, 0.4]  # own rows
    tick_budgets(w)
    tick_budgets(w)  # raised once
    got = w.interrupts()
    assert [i["event_kind"] for i in got] == ["budget.cap"]
    assert all(i["task_id"] == t for i in got)
    # agents keep running; the operator's own spawn and message are not
    # refused (068 Task 4: a worker wake's are, test_compose_why)
    for ag in agents:
        assert w.call(w.core.get_run, w.agent(ag).run_id).status == "running"
    more = w.spawn_raw(t, "read", "claude")
    assert not more["is_error"], more
    said = w.tool_call("message_agent", {"agent_id": agents[0], "text": "go on"})
    assert not said["is_error"], said
    # Raise cap (068 Task 4: was Extend): the budget grows by extend_percent
    assert w.tap_label(t, "Raise cap +50%") == "✓ Raise cap +50%"
    settle_orchestrator(w)
    b = w.call(usage.budget, w.core, t, w.config.settings.budget)
    assert b.cap_cost_usd == pytest.approx(1.5)
    assert [e["subject_id"] for e in w.events(kind="budget.extended")] == [t]
    tick_budgets(w)
    assert len(w.interrupts()) == 1
    # one child alone past the per-task cap raises nothing of its own (F11);
    # the parent's crossing of the extended cap asks again, once
    a.spend(agents[0], usd=0.8)
    assert task_spend(w, agents[0]) == pytest.approx(1.2)
    tick_budgets(w)
    tick_budgets(w)
    got = w.interrupts()
    assert [i["event_kind"] for i in got] == ["budget.cap", "budget.cap"]
    assert all(i["task_id"] == t for i in got)
    child_questions = w.rows(
        "SELECT q.id FROM questions q JOIN runs r ON r.id = q.run_id"
        " WHERE r.task_id IN (SELECT agent_id FROM compose_agents WHERE task_id = ?)",
        t,
    )
    assert child_questions == []
    # Drop (068 Task 4: was Stop): cancelled, every agent stopped
    assert w.tap_label(t, "Drop") == "✓ Drop"
    settle_orchestrator(w)
    assert w.task(t)["status"] == "cancelled"
    every = w.call(records.agents, w.core, t)
    assert {x.state for x in every} == {"stopped"}


def test_budget_question_waits_for_an_open_question(w, a):
    w.config.settings.budget.max_task_cost_usd = 1.0
    t, (agent,) = fresh_task(w, 1)
    open_ask(w, t)
    settle_orchestrator(w)
    a.spend(agent, usd=1.1)
    tick_budgets(w)
    assert state(w, t).open_kinds == ["compose.ask"]
    assert w.tap_label(t, "OAuth") == "✓ OAuth"
    settle_orchestrator(w)
    tick_budgets(w)
    tick_budgets(w)
    assert [i["event_kind"] for i in w.interrupts(t)] == ["compose.ask", "budget.cap"]
    assert state(w, t).open_kinds == ["budget.cap"]


# --- the limit questions' plain words (compose limit questions fix) -----------------
# Failure modes: a limit question reaches the dashboard with no sentence (a
# blank card); the sentence lacks the task, the turns and cap, or the spend
# and limit; the old keys (turns, turn_cap, actions, detail) go missing.


def pending_body(w: ComposeWorld, t: str) -> dict:
    """The task's pending question's body, as the API shows it, with its
    Home row's title under `inbox_title`."""
    wf = w.call(records.get, w.core, t).workflow_id
    q = w.call(wrecords.pending_question, w.core, wf)
    assert q is not None, t
    items = w.api("GET", "/api/inbox/items").json()["items"]
    title = next(i["title"] for i in items if i["question_id"] == q.id)
    body = w.api("GET", f"/api/questions/{q.id}").json()["body"]
    return {**body, "inbox_title": title}


def test_limit_questions_carry_a_plain_summary_and_their_task(w, a):
    # idle
    t, (agent,) = fresh_task(w, 1)
    a.idle(agent, "done")
    task_wake(w, t, [("note", {"task": t, "text": "the agent is done"})])
    title = w.task(t)["title"]
    body = pending_body(w, t)
    assert body["compose"] == "idle" and body["actions"] == ["resume", "stop"]
    assert body["inbox_title"] == "A task is idle"
    assert body["task_id"] == t and body["task_title"] == title
    assert body["summary_plain"] == (
        f"Every agent on {title} is idle and nothing is waiting."
        " Resume the task or stop it?"
    )
    # cap
    t, (agent,) = fresh_task(w, 1)
    rule = keep_acting(w, t, agent)
    try:
        burn_turns(w, t, 41)
    finally:
        w.compose_script.remove(rule)
    title = w.task(t)["title"]
    body = pending_body(w, t)
    assert body["compose"] == "cap" and body["actions"] == ["extend", "stop"]
    assert body["inbox_title"] == "A task reached its turn limit"
    assert (body["turns"], body["turn_cap"]) == (41, 40)
    assert body["task_id"] == t and body["task_title"] == title
    assert body["summary_plain"] == (
        f"{title} used 41 of its 40 orchestrator turns."
        " Extend the turn limit or stop the task?"
    )
    # budget
    w.config.settings.budget.max_task_cost_usd = 1.0
    t, (agent,) = fresh_task(w, 1)
    a.spend(agent, usd=1.2)
    tick_budgets(w)
    title = w.task(t)["title"]
    body = pending_body(w, t)
    assert body["compose"] == "budget" and body["actions"] == ["extend", "stop"]
    assert body["inbox_title"] == "Over its budget"
    assert body["detail"] and body["cap"]["kind"] == "cost_usd"
    assert body["task_id"] == t and body["task_title"] == title
    assert body["summary_plain"] == (
        f"{title} spent $1.20 of its $1.00 cost cap."
        " Raise the cap or drop the task?"  # 068 Task 4
    )
