"""One status label and one `fix:` command per account (M3c Task 6).

Failure modes pinned here (written before the code):
- an operator-disabled account reads as anything but "disabled" (its fix
  must be `account enable`, whatever else is wrong with it);
- a logged-out account, a duplicate or a drifted login reads as "ready", or
  its fix names a command the health monitor's notices do not
  (`account login`, `account check <alias> --accept-login`);
- an expired cooldown still reads as cooling; a naive stored time crashes;
- the `--config` hint is lost, so a copied fix line fails on the server.
"""

from datetime import UTC, datetime, timedelta

import pytest

from switchboard.core import account_state as st
from switchboard.core.account_status import account_status

NOW = datetime(2026, 10, 2, 16, 0, tzinfo=UTC)


def state(**kw):
    base = dict(alias="claude-a", provider="claude", config_dir="/x",
                max_runs=1, usable=True, disabled=False, health="ok",
                health_detail="logged in", health_at=None, fingerprint=None,
                drift_fingerprint=None, cooldown_until=None, cooldown_kind=None,
                cooldown_reason=None, usage=(), usage_at=None)  # fmt: skip
    return st.AccountState(**{**base, **kw})


IN_2D = (NOW + timedelta(days=2)).isoformat()
IN_1H = (NOW + timedelta(hours=1)).isoformat()
AGO_1H = (NOW - timedelta(hours=1)).isoformat()
ENABLE = "account enable claude-a"
LOGIN = "account login claude-a"


@pytest.mark.parametrize("kw,label,fix_has", [
    ({}, "ready", None),
    ({"disabled": True}, "disabled", ENABLE),
    ({"usable": False, "health": "auth"}, "needs login", LOGIN),
    ({"health": "auth"}, "needs login", LOGIN),
    ({"health": "duplicate", "health_detail": "same login as claude-b; fix: x"},
     "duplicate login", LOGIN),
    # M3c Task 6 fixes: --accept-login only with a pending login to accept
    # (this row had no drift_fingerprint); without one, `account check`.
    ({"health": "drift", "drift_fingerprint": "d" * 16},
     "login changed", "account check claude-a --accept-login"),
    ({"health": "drift"}, "login changed", "account check claude-a"),
    ({"cooldown_until": IN_2D, "cooldown_kind": "weekly"},
     "cooling (weekly) until Oct 04 16:00Z", ENABLE),
    ({"cooldown_until": IN_1H}, "cooling (other) until Oct 02 17:00Z", ENABLE),
    ({"cooldown_until": "2026-10-02T18:00:00"},
     "cooling (other) until Oct 02 18:00Z", ENABLE),
    ({"health": "error", "health_detail": "timed out"},
     "probe error", "account check claude-a"),
    ({"cooldown_until": AGO_1H, "cooldown_kind": "weekly"}, "ready", None),
    # Fix accounts-live: never probed is not "ready" (was ("ready", None)).
    ({"health": "unknown"}, "not checked", "account check claude-a"),
])  # fmt: skip
def test_status_and_fix(kw, label, fix_has):
    s = account_status(state(**kw), NOW)
    assert s.label == label
    assert (fix_has in s.fix) if fix_has else s.fix is None


def test_fix_lines_match_the_health_monitor_notices():
    # M3c Task 6 fixes: a drift the monitor records always has its pending
    # login (drift_fingerprint); this state had none.
    drift = account_status(state(health="drift", drift_fingerprint="d" * 16), NOW)
    assert drift.fix == "switchboard account check claude-a --accept-login"
    dup = account_status(state(health="duplicate"), NOW)
    assert dup.fix == "switchboard account login claude-a"


def test_disabled_beats_everything_and_config_hint_is_appended():
    s = account_status(
        state(disabled=True, usable=False, health="auth"), NOW, "/etc/switchboard"
    )
    assert s.label == "disabled" and s.fix.endswith("--config /etc/switchboard")


def test_needs_login_beats_a_flagged_login_and_a_cooldown():
    s = account_status(
        state(
            usable=False,
            health="drift",
            cooldown_until=(NOW + timedelta(days=1)).isoformat(),
        ),
        NOW,
    )
    assert s.label == "needs login"


# M3c Task 6 fixes: failure modes: a cooling account's line reads as a fix
# to run (clearing early hits the limit again: a weekly one for days); a
# drift with no pending login offers --accept-login (which can only fail); a
# config dir with a space or `;` makes the copied fix line run something else.
def test_cooling_offers_an_override_with_a_warning():
    s = account_status(
        state(cooldown_until=IN_2D, cooldown_kind="weekly"), NOW, "/etc/switchboard"
    )
    assert s.fix == (
        "switchboard account enable claude-a --clear-cooldown --config /etc/switchboard"
    )
    assert s.warning is not None and "weekly limit" in s.warning
    for kw in ({}, {"disabled": True}, {"health": "auth"}, {"health": "drift"}):
        assert account_status(state(**kw), NOW).warning is None


def test_drift_without_a_pending_login_says_check():
    s = account_status(state(health="drift"), NOW)
    assert s.fix == "switchboard account check claude-a"


def test_config_hint_is_shell_quoted():
    s = account_status(state(disabled=True), NOW, "/etc/sb dir;x")
    assert s.fix == "switchboard account enable claude-a --config '/etc/sb dir;x'"
