# switchboard/tests/e2e/test_m4_capacity.py (stub; Task 23 replaces the body)
"""Capacity (spec §17 scenario 11; D3, D15, §13.3).

Failure modes: the review substituted onto a Claude account while the only
Codex account cools; a waiting reason that does not name the account and its
reset time; a Telegram message for a capacity wait; the review not starting
when the cooldown ends; a manual Codex task overtaking the waiting review, or
a Claude task held behind it."""

import pytest

ARTIFACT_KEYS = (
    "m4_capacity",
    (
        "waiting",
        "queue",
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


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 23")
def test_m4_capacity(tmp_path, monkeypatch):
    # after validation the only Codex account is set cooling
    #   (account_state.set_typed_cooldown(... weekly ...) until T+3h)
    # review step waiting_capacity; task detail shows the reason with the
    #   account and reset time; no run on a Claude account; no Telegram message
    # clock past the reset + tick -> the review starts on codex-a
    # a manual Codex task queued behind it waits its turn (FIFO per runtime)
    # a Claude manual task queued after it starts at once
    # write_artifact('m4_capacity')
    pytest.fail("not built yet")
