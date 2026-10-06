# switchboard/tests/e2e/test_m5_capacity.py (stub; Task 14 replaces the body)
"""Capacity waits under LangGraph (spec §5.3, §11.2 scenario 5; E8).

Failure modes: a graph save written on every 10-second queue tick while the
review waits for a cooling Codex account; an event written for the waiting
step; a waiting reason that differs from M4's; the review substituted onto
another account or runtime; the review not starting when the cooldown ends; a
second review run."""

import pytest

ARTIFACT_KEYS = (
    "m5_capacity",
    ("waiting", "saves", "events", "steps", "verdicts"),
)


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 14")
def test_m5_capacity_wait_writes_no_save(tmp_path, monkeypatch):
    # World(executor="langgraph"); the review step waits on a cooling Codex account
    # advance the clock three simulated hours in ten-minute ticks, queue pump running
    #   (test_m4_capacity's _ticks and _footprint)
    # assert the graph save count does not change across the ticks
    # assert no event is written for the step
    # assert waiting_reason is M4's capacity text, naming the account and reset time
    # the cooldown ends: the review starts on codex-a; exactly one review run
    # assert diverged == 0; outbound connections == []
    pytest.fail("not built yet")
