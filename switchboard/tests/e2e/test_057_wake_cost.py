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
