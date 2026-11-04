"""057: what a composed task's wake costs (spec 2026-11-04-057), replayed
from 2026-11-04's live patterns with the fake brain and fake runtimes.

Ways it can fail, written down before the code:
1. a usage limit still wakes the orchestrator (agent_waiting), or closing
   the session for the wait reads as a crash: crash.first, a resume on
   the limited account, a second "crash" that ends the agent (01:54:21-24);
2. the waiting agent is never resumed at the reset, or the card calls the
   limit a failure;
3. (Task 3+) healthy turn-ends, an all_idle flap, a burst of events each
   wake the orchestrator; an operator answer is delayed; the prompt is big.
"""

from datetime import timedelta
from itertools import pairwise

import pytest

from tests.e2e.compose_harness import open_ask, task_with_n_agents
from tests.e2e.wakecost_harness import WakeCostWorld

H = timedelta(hours=1)


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = WakeCostWorld(tmp_path, monkeypatch)
    world.start()
    yield world
    world.stop()


def test_a_limit_is_quiet_never_a_crash_and_resumes_at_the_reset(w):
    t = w.open_composed("Limit world", "Limit world, tested")
    agent = w.pinned_agent(t)
    run_id = w.hit_limit(agent, H)
    # the close of the session for the wait reports itself (live: the SDK's
    # ClosedResourceError): ignored
    w.call(w.manager.failed, run_id, "crash", "ClosedResourceError()")
    w.settle()
    assert w.wake_events(t) == []
    assert w.events(kind="crash.first") == []
    assert w.call(w.core.get_run, run_id).status == "running"
    assert w.state_of(agent) == "waiting"
    assert "hit its account's usage limit" in w.notebook(t)
    card = w.api("GET", f"/api/tasks/{t}/situation").json()
    assert card["why_stopped"]["kind"] == "limit", card
    assert "reset" in card["why_stopped"]["text"]
    assert "waiting for its account's usage limit" in card["doing_now"]
    # at the reset Core resumes it by itself: still no wake
    w.tick(minutes=61)
    assert w.call(w.core.get_run, run_id).status == "running"
    assert w.state_of(agent) == "running"
    assert [p["how"] for p in w.prompts_for({"id": run_id})][-1] == "resume"
    assert w.wake_events(t) == []
    assert w.call(w.app.state.compose_waker._quiet.get, t), "kept for a real wake"


# --- Task 3: coalesce (D1) ---------------------------------------------------------


def _wake(w: WakeCostWorld, t: str, kind: str, line: str) -> None:
    w.call(w.app.state.compose_waker.wake, (t,), kind, line)


def test_a_burst_is_one_wake_with_every_line(w):
    t = w.open_composed("Burst", "Burst, tested")
    _wake(w, t, "compose.agent_waiting", "A waits")
    _wake(w, t, "compose.wait_met", "the wait for agent:A is met")
    _wake(w, t, "compose.agent_failed", "A failed: crash")
    assert w.wake_events(t) == []  # held for the settle
    w.tick(seconds=10)
    [ev] = w.wake_events(t)
    assert ev["wake_kind"] == "compose.agent_failed" and ev["merged"] == 3
    assert len(w.events(kind="compose.wake_coalesced")) == 2
    w.settle_wakes()
    [got] = w.model_wakes(t)
    for line in ("A waits", "agent:A is met", "A failed: crash"):
        assert line in got["prompt"], line


def test_one_routine_wake_per_window(w):
    t = w.open_composed("Window", "Window, tested")
    _wake(w, t, "compose.wait_met", "first")
    w.tick(seconds=10)
    assert len(w.wake_events(t)) == 1
    w.settle_wakes()
    w.tick(seconds=30)
    _wake(w, t, "compose.wait_timeout", "second")
    w.tick(seconds=40)  # 80 s since the first wake
    assert len(w.wake_events(t)) == 1
    w.tick(seconds=30)  # past 90 s
    assert len(w.wake_events(t)) == 2


def test_an_operator_answer_is_never_held_and_carries_the_held(w):
    t = w.open_composed("Answer", "Answer, tested")
    _wake(w, t, "compose.wait_met", "first")
    w.tick(seconds=10)
    w.settle_wakes()
    _wake(w, t, "compose.wait_met", "held one")
    _wake(w, t, "compose.answered", "the operator answered the plan approval")
    [_, ev] = w.wake_events(t)  # at once: no tick in between
    assert ev["wake_kind"] == "compose.answered" and ev["merged"] == 2
    w.settle_wakes()
    assert "held one" in w.model_wakes(t)[-1]["prompt"]


# --- Task 4: skip routine wait_met (D2) --------------------------------------------


def _arm(w: WakeCostWorld, t: str, until: str, **flags: bool) -> dict:
    got = w.tool_call("wait_for", {"task": t, "until": until, **flags})
    assert not got["is_error"], got
    return got


def _armed(w: WakeCostWorld, t: str) -> dict | None:
    rows = w.rows("SELECT * FROM compose_waits WHERE task_id = ? AND fired_at"
                  " IS NULL", t)  # fmt: skip
    return dict(rows[0]) if rows else None


def test_a_healthy_turn_end_with_others_at_work_wakes_nothing(w):
    t, (a1, a2) = task_with_n_agents(w, 2)
    _arm(w, t, f"agent:{a1}")
    deadline = _armed(w, t)["deadline"]
    w.agents.idle(a1, "built step one")
    w.tick(seconds=100)
    assert w.wake_events(t) == []
    again = _armed(w, t)
    assert again["until"] == "all_idle" and again["deadline"] == deadline
    assert [e["why"] for e in w.events(kind="compose.wake_skipped")] == ["routine"]
    assert "Core keeps waiting" in w.notebook(t)
    # the round is over: a decision, so a wake
    w.agents.idle(a2, "reviewed")
    w.tick(seconds=10)
    assert [e["wake_kind"] for e in w.wake_events(t)] == ["compose.wait_met"]


def test_continue_resumes_the_agent_without_a_model_call(w):
    t, (a1, _) = task_with_n_agents(w, 2)
    _arm(w, t, f"agent:{a1}", **{"continue": True})
    for n in range(3):
        w.agents.idle(a1, f"turn {n} done")
        w.settle()
        assert w.state_of(a1) == "running", n
        assert _armed(w, t)["until"] == f"agent:{a1}"
    w.tick(seconds=100)
    assert w.wake_events(t) == []
    assert sum("Continue" in x for x in w.sent_texts(a1)) == 3


def test_wake_true_still_wakes(w):
    t, (a1, _) = task_with_n_agents(w, 2)
    _arm(w, t, f"agent:{a1}", wake=True)
    w.agents.idle(a1, "done")
    w.tick(seconds=10)
    assert len(w.wake_events(t)) == 1


def test_an_empty_turn_still_wakes(w):
    t, (a1, _) = task_with_n_agents(w, 2)
    _arm(w, t, f"agent:{a1}")
    w.agents.idle(a1, "")  # an interrupted turn: no summary
    w.tick(seconds=10)
    assert len(w.wake_events(t)) == 1


def test_continue_failure_wakes(w, monkeypatch):
    from switchboard.compose import agents as compose_agents

    async def refused(*args, **kw):
        raise ValueError("agent stopped")

    t, (a1, _) = task_with_n_agents(w, 2)
    _arm(w, t, f"agent:{a1}", **{"continue": True})
    monkeypatch.setattr(compose_agents, "message", refused)
    w.agents.idle(a1, "done a turn")
    w.tick(seconds=10)
    [ev] = w.wake_events(t)
    assert "could not continue" in ev["line"]


def test_until_timeout_waits_for_time_alone(w):
    t, (a1,) = task_with_n_agents(w, 1)
    w.agents.idle(a1, "done")
    _arm(w, t, "timeout", timeout=300)
    w.tick(seconds=290)
    assert w.wake_events(t) == []
    w.tick(seconds=30)
    w.tick(seconds=10)  # the settle
    assert [e["wake_kind"] for e in w.wake_events(t)] == ["compose.wait_timeout"]


# --- Task 5: loop guard (D4) -------------------------------------------------------


def _rearms_all_idle(w: WakeCostWorld, t: str) -> None:
    """Today's t_db4bad6d4f62: every wake about `t` arms all_idle again
    while every agent is idle (the live loop)."""
    from tests.e2e.compose_harness import Rule

    w.compose_script.append(
        Rule(
            lambda v: v.kind == "task_event" and t in v.task_ids,
            [("wait_for", {"task": t, "until": "all_idle"})],
        )
    )


def _wake_times(w: WakeCostWorld, t: str) -> list[float]:
    rows = w.rows(
        "SELECT at FROM events WHERE subject_id = ? AND kind = 'compose.wake'"
        " ORDER BY id",
        t,
    )
    from datetime import datetime

    return [datetime.fromisoformat(r["at"]).timestamp() for r in rows]


def test_an_all_idle_flap_wakes_once_a_minute_at_most_then_asks_once(w):
    t, (a1,) = task_with_n_agents(w, 1)
    w.agents.idle(a1, "done")
    _rearms_all_idle(w, t)
    _arm(w, t, "all_idle")
    for _ in range(12 * 6):  # 12 minutes in 10 s steps
        w.tick(seconds=10)
        w.settle_wakes()
    times = _wake_times(w, t)
    assert all(b - a >= 60 for a, b in pairwise(times)), times
    assert len(times) == 6  # the cap
    qs = w.rows(
        "SELECT body_json FROM workflow_questions WHERE status = 'pending'"
        " AND json_extract(body_json, '$.compose') = 'wakes'"
    )
    assert len(qs) == 1
    assert "keeps waking the orchestrator" in qs[0]["body_json"]
    held = len(w.events(kind="compose.wake_skipped"))
    assert held >= 1
    w.tick(seconds=300)
    assert len(_wake_times(w, t)) == 6  # nothing until it is answered


def test_continue_on_the_cap_question_delivers_the_held_once(w):
    t, (a1,) = task_with_n_agents(w, 1)
    w.agents.idle(a1, "done")
    _rearms_all_idle(w, t)
    _arm(w, t, "all_idle")
    for _ in range(12 * 6):
        w.tick(seconds=10)
        w.settle_wakes()
    w.compose_script.clear()
    assert len(_wake_times(w, t)) == 6
    w.tap_label(t, "Continue")
    w.settle_wakes()
    assert len(_wake_times(w, t)) == 7
    assert w.events(kind="compose.wake_cap_cleared")


def test_pause_on_the_cap_question_pauses_and_wakes_nothing(w):
    from switchboard.workflow import control

    t, (a1,) = task_with_n_agents(w, 1)
    w.agents.idle(a1, "done")
    _rearms_all_idle(w, t)
    _arm(w, t, "all_idle")
    for _ in range(12 * 6):
        w.tick(seconds=10)
        w.settle_wakes()
    w.tap_label(t, "Pause")
    w.settle()
    wf = w.call(lambda: w.core.conn.execute(
        "SELECT workflow_id FROM composed_tasks WHERE task_id = ?", (t,)
    ).fetchone()[0])  # fmt: skip
    assert w.call(control.is_paused, w.core, wf)
    w.tick(seconds=300)
    assert len(_wake_times(w, t)) == 6


# --- Task 6: a smaller, cheaper wake (D5, D6) --------------------------------------


def test_a_routine_wake_is_slim_and_on_the_wake_model(w):
    import json

    from tests.e2e.compose_harness import Rule

    t1, _ = task_with_n_agents(w, 1)
    t2 = w.open_composed("Other secret task", "Other, tested")
    w.compose_script.append(
        Rule(lambda v: v.kind == "task_event" and t1 in v.task_ids,
             [("status", {})])
    )  # fmt: skip
    _wake(w, t1, "compose.wait_met", "the wait for all_idle is met")
    w.tick(seconds=10)
    w.settle_wakes()
    wake = w.model_wakes(t1)[-1]
    assert wake["slim"] is True and wake["model"] == "claude-sonnet-5-5"
    got = json.loads(w.brain_calls[-1]["result"])
    assert [x["task_id"] for x in got["tasks"]] == [t1]
    assert t2 not in w.brain_calls[-1]["result"]
    assert {"runs_open_total", "queue_total", "questions_pending_total"} <= set(got)
    # an operator answer keeps the orchestrator's model (slim too)
    _wake(w, t1, "compose.answered", "the operator answered a question")
    w.settle_wakes()
    last = w.model_wakes(t1)[-1]
    assert last["slim"] is True and last["model"] is None


def test_every_wake_records_its_measured_prompt_under_60k(w):
    t, (a1,) = task_with_n_agents(w, 1)
    w.notebook_summary(t, a1, "x" * 4000)
    _wake(w, t, "compose.wait_met", "met")
    w.tick(seconds=10)
    w.settle_wakes()
    [ev] = w.wake_events(t)
    assert 1_000 < ev["prompt_tokens"] < 60_000, ev["prompt_tokens"]
    prompt = w.model_wakes(t)[-1]["prompt"]
    from switchboard.compose import wakes

    assert ev["prompt_tokens"] >= wakes.tokens(prompt)


# --- Task 8: today's three patterns, replayed -----------------------------------------


def test_replay_ten_healthy_turn_ends_make_no_model_wake(w):
    """Most of today's 66 wait_met wakes only re-armed a wait or told the
    agent to carry on."""
    t, (a1, a2) = task_with_n_agents(w, 2)
    _arm(w, t, f"agent:{a1}", **{"continue": True})
    before = len(w.model_wakes(t))
    for n in range(10):
        w.agents.idle(a1, f"step {n} built and tested")
        w.tick(seconds=30)
    w.settle_wakes()
    assert len(w.model_wakes(t)) == before == 0
    assert w.wake_events(t) == []
    skipped = [e["why"] for e in w.events(kind="compose.wake_skipped")]
    assert skipped == ["continue"] * 10
    assert w.state_of(a2) == "running"


def test_replay_a_limit_hit_reaches_the_next_real_wake_as_one_line(w):
    t = w.open_composed("Limit line", "Limit line, tested")
    agent = w.pinned_agent(t)
    w.hit_limit(agent, H)
    w.call(w.manager.failed, w.agent(agent).run_id, "crash", "ClosedResourceError()")
    w.settle()
    assert w.model_wakes(t) == []
    qid = open_ask(w, t)
    r = w.answer(qid, {"action": "answer", "choice": "OAuth"})
    assert r.status_code == 200, r.text
    w.settle_wakes()
    [wake] = w.model_wakes(t)
    head = wake["prompt"].split("\n\n## ", 1)[0]
    assert "Since your last wake" in head
    assert head.count("usage limit") == 1


def test_replay_an_operator_answer_wakes_within_5_s(w):
    t, _ = task_with_n_agents(w, 1)
    _wake(w, t, "compose.wait_met", "first")  # a routine wake just went out
    w.tick(seconds=10)
    w.settle_wakes()
    qid = open_ask(w, t)
    at = w.clock.now
    r = w.answer(qid, {"action": "answer", "choice": "OAuth"})
    assert r.status_code == 200, r.text
    w.settle_wakes()  # no tick: the clock has not moved
    ev = w.wake_events(t)[-1]
    assert ev["wake_kind"] == "compose.answered"
    assert (w.clock.now - at).total_seconds() <= 5
    assert w.model_wakes(t)[-1]["reason"] == "compose.answered"


def test_replay_a_measured_wake_prompt_is_under_60k_tokens(w):
    from switchboard.compose import wakes

    t, (a1, a2) = task_with_n_agents(w, 2)
    for n in range(30):  # a long notebook: 30 summaries of 2 KB
        w.notebook_summary(t, a1 if n % 2 else a2, f"turn {n}: " + "y" * 2000)
    _wake(w, t, "compose.wait_met", "met")
    w.tick(seconds=10)
    w.settle_wakes()
    prompt = w.model_wakes(t)[-1]["prompt"]
    measured = wakes.prefix_tokens(w.config.repos) + wakes.tokens(prompt)
    print(f"057 measured wake prompt: {measured} tokens")
    assert measured < 60_000, measured
    assert w.wake_events(t)[-1]["prompt_tokens"] == measured
