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

import pytest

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
