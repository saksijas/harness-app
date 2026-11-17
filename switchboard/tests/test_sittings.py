"""088 T7: the protocol's sittings and quiet hours, in New York time."""

from datetime import UTC, datetime

from switchboard.core import sittings

ET = sittings.ET


def et(y, m, d, h, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=ET)


def test_next_sitting_weekday_and_weekend():
    # Fri 2026-11-13 18:00 ET: Saturday 10:00 ET
    assert sittings.next_sitting(et(2026, 11, 13, 18)) == et(2026, 11, 14, 10)
    assert sittings.next_sitting(et(2026, 11, 16, 11)) == et(2026, 11, 16, 17)
    assert sittings.last_sitting(et(2026, 11, 16, 11)) == et(2026, 11, 16, 10)
    # Saturday has one sitting; Sunday evening waits for Monday 10:00
    assert sittings.next_sitting(et(2026, 11, 14, 11)) == et(2026, 11, 15, 10)
    assert sittings.next_sitting(et(2026, 11, 15, 12)) == et(2026, 11, 16, 10)


def test_sittings_across_dst_end():
    # DST ends Sun 2026-11-01 02:00 ET: Sunday 10:00 is EST, 15:00Z
    nxt = sittings.next_sitting(et(2026, 10, 31, 18))
    assert nxt == datetime(2026, 11, 1, 15, 0, tzinfo=UTC)
    assert nxt.tzinfo == UTC


def test_quiet_hours():
    assert sittings.quiet(et(2026, 11, 17, 23))
    assert sittings.quiet(et(2026, 11, 17, 2))
    assert sittings.quiet(et(2026, 11, 17, 5, 59))
    assert not sittings.quiet(et(2026, 11, 17, 6))
    assert not sittings.quiet(et(2026, 11, 17, 22, 59))
