"""057 Task 7 (D7): Home's Spend card counts the orchestrator's task wakes.

Ways it can fail: another day's wake or another label counts; the average
divides by zero or counts the chat; coalesced and skipped events are not
the day's."""

from datetime import timedelta

from switchboard.core import spend
from tests.test_spend import T0, Clock, session

WAKE = "Orchestrator wake: task_event"


def test_wake_stats_counts_todays_task_wakes(core):
    core.clock = Clock()
    session(core, "orchestrator", WAKE, cost=0.2)
    session(core, "orchestrator", WAKE, cost=0.1)
    session(core, "orchestrator", "Orchestrator chat", cost=5.0)
    session(core, "orchestrator", WAKE, cost=9.0, when=T0 - timedelta(days=1))
    t = core.create_task("Wakes", "app").id
    core.record_task_event(t, "compose.wake_coalesced", wake_kind="w")
    core.record_task_event(t, "compose.wake_skipped", why="routine")
    core.record_task_event(t, "compose.wake_skipped", why="limit")
    got = spend.wake_stats(core, T0)
    assert got["count"] == 2
    assert abs(got["avg_usd"] - 0.15) < 1e-9
    assert (got["coalesced"], got["skipped"]) == (1, 2)


def test_no_wake_has_no_average(core):
    core.clock = Clock()
    assert spend.wake_stats(core, T0) == {
        "count": 0, "avg_usd": None, "coalesced": 0, "skipped": 0,
    }  # fmt: skip
