"""P1 Task 7: `window_open`, a pure function, as a table written before it.

Ways it can fail: a window far from reset counts as open; the usage cap is
exclusive; the lead is exclusive; stale data is trusted; a reset in the past
counts; a missing input counts as open.
"""

from datetime import UTC, datetime, timedelta

import pytest

from switchboard.jobs.spare_quota import window_open

NOW = datetime(2026, 10, 13, 12, 0, tzinfo=UTC)
H = timedelta(hours=1)
FRESH = timedelta(minutes=1)


@pytest.mark.parametrize(
    ("reset_at", "used", "age", "want"),
    [
        (NOW + 48 * H, 10.0, FRESH, False),  # far from reset
        (NOW + 20 * H, 86.0, FRESH, False),  # too used
        (NOW + 24 * H, 85.0, FRESH, True),  # both limits exactly
        (NOW + 24 * H + timedelta(seconds=1), 60.0, FRESH, False),
        (NOW + 20 * H, 85.1, FRESH, False),
        (NOW + 20 * H, 60.0, 6 * H, True),  # exactly the max age
        (NOW + 20 * H, 60.0, 6 * H + timedelta(seconds=1), False),  # stale
        (NOW - timedelta(seconds=1), 60.0, FRESH, False),  # reset passed
        (NOW, 60.0, FRESH, True),  # resetting now
        (None, 60.0, FRESH, False),
        (NOW + 20 * H, None, FRESH, False),
        (NOW + 20 * H, 60.0, None, False),
    ],
)
def test_window_open_table(reset_at, used, age, want):
    assert window_open(NOW, reset_at, used, age) is want
