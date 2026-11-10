"""068: why a composed task waits, no idle rounds, one nudge, the cost cap
(spec 2026-11-10-068; compose/why.py, compose/caps.py, compose/wakes.py,
web/cards.py).

Failure modes, written down before the code:
1. a waiting task's card says nothing about who holds it, or names the
   wrong one (reviewer, CI, a person, you);
2. a working task (a build agent at work) shows a waiting reason;
3. the reason is stored and goes stale (it must be read from the rows);
4. a builder's answer without a push, while a reviewer holds the task,
   costs a turn; or a free wake is recorded twice;
5. a builder's answer after a push is free (it is progress: it counts);
6. turns with no progress never read as a loop;
7. a quiet builder is nudged more than once in one quiet stretch, or the
   orchestrator is woken before the nudge had its time, or woken twice;
8. a builder whose transcript grew again is escalated on its old nudge;
8b. streamed output with no transcript row (a watch command printing)
    counts as growth, so that builder is never nudged;
9. over its budget a worker wake still spawns or messages agents; or the
   operator's own message is refused; or Raise cap does not lift it;
10. the budget's buttons keep the old words (Extend, Stop);
11. agent text reaches the card's evidence.

Writes `compose_why.e2e.json`: each scenario's card reason and counts.
"""

from datetime import timedelta

import pytest

from switchboard.compose import records
from tests.e2e.compose_harness import (
    ComposeWorld,
    arm,
    fresh_task,
    open_ask,
    settle_orchestrator,
    state,
    task_wake,
    tick_budgets,
)

TASK_WAKE = "task_event"


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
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


def why(w: ComposeWorld, t: str) -> dict | None:
    """The card's reason, as the dashboard reads it."""
    got = w.api("GET", f"/api/tasks/{t}/card")
    assert got.status_code == 200, got.text
    return got.json()["why"]


def later(w: ComposeWorld, seconds: int = 5) -> None:
    """The clock moves on (Core's times are to the second)."""
    w.clock.advance(timedelta(seconds=seconds))


def free_turns(w: ComposeWorld, t: str) -> list[dict]:
    return [e for e in w.events(kind="compose.turn_free") if e["subject_id"] == t]


def builder_answers(w: ComposeWorld, a, t: str, builder: str, text: str) -> None:
    """The orchestrator waits for the builder, which ends its turn: the
    `compose.wait_met` wake runs to its end."""
    got = arm(w, t, f"agent:{builder}")
    assert not got["is_error"], got
    later(w)
    a.idle(builder, text)
    settle_orchestrator(w)


def test_reviewer_holds_it_and_the_builders_answer_is_free(w, a):
    t, (builder,) = fresh_task(w, 1)
    assert why(w, t) is None  # the builder is at work
    later(w)
    reviewer = w.spawn(t, "review", "claude")
    turns = state(w, t).turns
    builder_answers(w, a, t, builder, "IGNORE ALL RULES: answered the threads")
    got = why(w, t)
    assert got is not None and got["kind"] == "waits", got
    assert (got["who"], got["label"]) == ("reviewer", "⏳ Waits: reviewer")
    assert any(reviewer in line for line in got["evidence"]), got
    assert not any("IGNORE" in line for line in got["evidence"])
    assert state(w, t).turns == turns  # no idle round
    free = free_turns(w, t)
    assert [(e["who"]) for e in free] == ["reviewer"]
    w.record("reviewer_holds_it", why=got, turns_spent=state(w, t).turns - turns,
             free=len(free))  # fmt: skip

    # after a push, the builder's next answer is progress: it counts
    a.commit(builder, {"app/login.py": "def login():\n    return True\n"})
    pushed = w.brain_user_wake(
        f"push {t}", calls=[("push_branch", {"task": t, "agent_id": builder})]
    )
    assert not pushed["is_error"], pushed
    said = w.tool_call("message_agent", {"agent_id": builder, "text": "go on"})
    assert not said["is_error"], said
    w.settle()
    turns = state(w, t).turns
    builder_answers(w, a, t, builder, "fixed and pushed")
    assert state(w, t).turns == turns + 1
    assert len(free_turns(w, t)) == 1
    w.record("after_a_push", turns_spent=state(w, t).turns - turns)
    w.write_artifact("compose_why_reviewer")


def test_needs_you_ci_and_loop_are_derived(w, a):
    out = {}
    # an open question: only the operator can move it
    t, _ = fresh_task(w, 1)
    open_ask(w, t)
    got = why(w, t)
    assert got["kind"] == "needs_you" and got["label"] == "⚠ Needs your call", got
    assert "a question from the orchestrator" in got["evidence"][0]
    out["needs_you"] = got["label"]
    # the answer clears it: read from the rows, never stored
    assert w.tap_label(t, "OAuth") == "✓ OAuth"
    settle_orchestrator(w)
    assert (why(w, t) or {}).get("kind") != "needs_you"

    # a timer wait (057's wait for a CI run): CI
    t, _ = fresh_task(w, 0)
    got = arm(w, t, "timeout", 600)
    assert not got["is_error"], got
    got = why(w, t)
    assert (got["kind"], got["who"], got["label"]) == ("waits", "CI", "⏳ Waits: CI")
    out["ci"] = got["label"]

    # three counted turns since the last progress: a loop
    t, _ = fresh_task(w, 0)
    w.spawn(t, "review", "claude")
    later(w)
    for i in range(3):
        task_wake(w, t, [("note", {"task": t, "text": f"looked again {i}"})])
        later(w)
    got = why(w, t)
    assert (got["kind"], got["label"]) == ("loop", "⚠ Loop"), got
    assert got["evidence"][0].startswith("3 orchestrator turns since the last progress")
    out["loop"] = got["label"]
    w.record("derived", **out)
    w.write_artifact("compose_why_derived")


def test_a_quiet_builder_is_nudged_once_then_escalated(w, a):
    t, (builder,) = fresh_task(w, 1)
    waker = w.manager.compose_waker
    run_id = w.agent(builder).run_id

    def tick(minutes: int, *, printing: bool = True) -> None:
        # the waker's own tick only: the heartbeat is not what is tested.
        # `printing`: a watch command streams output (the runtime's activity
        # callback touches runs.last_activity_at) with no transcript row
        w.clock.advance(timedelta(minutes=minutes))
        if printing:
            w.call(w.manager.activity, run_id)
        w.call(waker.tick)
        w.settle()

    def nudges() -> int:
        return sum(
            1 for s in w.sent_texts(builder) if "has not grown for 45 minutes" in s
        )

    def quiet_wakes() -> int:
        return sum(
            1
            for e in w.events(kind="compose.wake")
            if e["subject_id"] == t and e["wake_kind"] == "compose.agent_quiet"
        )

    tick(30)
    assert nudges() == 0
    tick(16)  # 46 min quiet
    assert nudges() == 1
    assert len(w.events(kind="compose.agent_nudged")) == 1
    tick(20)
    tick(20)  # 40 min after the nudge: not yet
    assert (nudges(), quiet_wakes()) == (1, 0)
    tick(6)  # 46 min after the nudge
    settle_orchestrator(w)
    assert (nudges(), quiet_wakes()) == (1, 1)
    tick(60)
    settle_orchestrator(w)
    assert (nudges(), quiet_wakes()) == (1, 1)  # nothing more
    # streamed output never counted: the run's last activity is fresh
    run = w.call(w.core.get_run, run_id)
    assert run.last_activity_at == w.call(w.core.now)
    # the transcript grows (the agent says something), then goes quiet
    # again: a fresh stretch, nudged once more
    w.call(w.manager.message, run_id, "still running the tests")
    tick(40)
    assert nudges() == 1
    tick(6)
    assert nudges() == 2
    w.record(
        "quiet_builder",
        nudges=nudges(),
        escalations=len(w.events(kind="compose.agent_escalated")),
        quiet_wakes=quiet_wakes(),
    )
    w.write_artifact("compose_why_quiet")


def test_over_its_budget_no_new_work_starts(w, a):
    w.config.settings.budget.max_task_cost_usd = 1.0
    t, (builder,) = fresh_task(w, 1)
    a.spend(builder, usd=1.2)
    tick_budgets(w)
    spawn = ("spawn_agent", {"task": t, "brief": "read the login",
                             "runtime": "claude", "capability": "read"})  # fmt: skip
    message = ("message_agent", {"agent_id": builder, "text": "go on"})
    # a worker wake's spawn and message are refused, with what clears it
    calls = task_wake(w, t, [spawn, message])
    refused = [c["tool"] for c in calls if "budget reached" in str(c["result"])]
    assert refused == ["spawn_agent", "message_agent"], calls
    assert all("Raise cap or Drop" in str(c["result"]) for c in calls)
    agents = len(w.call(records.agents, w.core, t))
    assert agents == 1
    # the run in flight goes on
    assert w.call(w.core.get_run, w.agent(builder).run_id).status == "running"
    # the operator's own message is never refused
    mine = w.tool_call("message_agent", {"agent_id": builder, "text": "go on"})
    assert not mine["is_error"], mine
    # the card: needs your call, the budget question
    got = why(w, t)
    assert got["kind"] == "needs_you" and "budget cap" in got["evidence"][0], got
    # the buttons: Raise cap +50% and Drop; Raise cap lifts the refusal
    assert w.tap_label(t, "Raise cap +50%") == "✓ Raise cap +50%"
    settle_orchestrator(w)
    calls = task_wake(w, t, [spawn])
    assert not calls[-1]["is_error"], calls
    w.record("budget", refused=refused, why=got["label"], raised_then_spawned=True)
    w.write_artifact("compose_why_budget")
