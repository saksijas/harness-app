"""Account state storage (M3c Task 1): migration 3 and the Core account API.

Failure modes, written before the code:
1. a pre-M3c database (version 2, accounts with rows, a cooldown set) loses a
   row or a value when migrated, or gets a health other than "unknown";
2. `sync_accounts` (run at every daemon start and `account enable`) resets
   fingerprint, health, disabled or usage;
3. an account removed from accounts.yaml is deleted or becomes usable again;
4. `set_fingerprint(drift=True)` overwrites the accepted baseline;
5. a setter writes its state without its event (or the reverse) when the
   second statement fails;
6. an event carries a fingerprint longer than 16 hex characters, or a token
   handed in where a fingerprint was expected;
7. an operator-disabled account is still picked, or counts as "usable" so the
   waiting note hides why the task waits;
8. disabling every account refuses "start now" instead of queueing (the M3b
   rule: disabled or cooling is capacity), or re-enabling does not start the
   waiting task;
9. the M1 `set_cooldown` leaves a stale typed kind behind (a 30-minute
   cooldown that reads as "weekly").
"""

import json
import sqlite3
from datetime import timedelta

import pytest

from switchboard.core import account_state as st
from switchboard.core import capacity
from switchboard.core.migrations import MIGRATIONS, migrate, schema_version
from switchboard.core.store import SCHEMA


def test_migration_3_keeps_a_pre_m3c_database(tmp_path):
    conn = sqlite3.connect(tmp_path / "old.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrate(conn, [m for m in MIGRATIONS if m[0] <= 2])  # a build before M3c
    assert schema_version(conn) == 2
    conn.execute(
        "INSERT INTO accounts (alias, provider, config_dir, max_runs, cooldown_until,"
        " usable) VALUES ('claude-a', 'claude', '/x', 1, '2026-10-02T10:00:00', 1),"
        " ('codex-a', 'codex', '/y', 2, NULL, 0)"
    )
    migrate(conn)  # this build
    assert schema_version(conn) == 3
    rows = conn.execute("SELECT * FROM accounts ORDER BY alias").fetchall()
    a, c = rows
    assert (a["provider"], a["config_dir"], a["max_runs"], a["usable"]) == (
        "claude",
        "/x",
        1,
        1,
    )
    assert a["cooldown_until"] == "2026-10-02T10:00:00"
    assert (c["max_runs"], c["usable"], c["cooldown_until"]) == (2, 0, None)
    for row in rows:
        assert (row["health"], row["disabled"], row["fingerprint"]) == (
            "unknown",
            0,
            None,
        )
        assert row["cooldown_kind"] is None and row["usage_json"] is None


def test_sync_accounts_keeps_m3c_columns(core, config):
    capacity.sync_accounts(core, config.accounts)
    st.set_fingerprint(core, "claude-a", "abcd1234abcd1234")
    st.record_health(core, "claude-a", "ok", "logged in")
    st.set_disabled(core, "claude-a", True, "operator")
    until = core.clock().replace(microsecond=0) + timedelta(days=2)
    st.set_typed_cooldown(core, "claude-b", until, "weekly", "weekly limit")
    st.record_usage(core, "claude-b", [st.UsageWindow("weekly", 100, until)])
    capacity.sync_accounts(core, config.accounts)
    a = st.get_state(core, "claude-a")
    assert (a.fingerprint, a.health, a.health_detail, a.disabled) == (
        "abcd1234abcd1234",
        "ok",
        "logged in",
        True,
    )
    b = st.get_state(core, "claude-b")
    assert (b.cooldown_kind, b.cooldown_reason) == ("weekly", "weekly limit")
    assert b.usage == (st.UsageWindow("weekly", 100, until),)


def test_removed_account_stays_and_is_unusable(core, config):
    capacity.sync_accounts(core, config.accounts)
    st.set_fingerprint(core, "claude-a", "abcd1234abcd1234")
    capacity.sync_accounts(core, [a for a in config.accounts if a.alias != "claude-a"])
    s = st.get_state(core, "claude-a")
    assert (s.usable, s.fingerprint) == (False, "abcd1234abcd1234")
    assert [x.alias for x in st.list_states(core)] == ["claude-a", "claude-b"]


def test_new_account_starts_unknown_and_enabled(core, config):
    capacity.sync_accounts(core, config.accounts)
    s = st.get_state(core, "claude-a")
    assert (s.provider, s.max_runs, s.usable, s.disabled, s.health) == (
        "claude",
        1,
        True,
        False,
        "unknown",
    )
    assert s.config_dir == str(config.accounts[0].config_dir)
    assert (s.fingerprint, s.drift_fingerprint, s.usage, s.usage_at) == (
        None,
        None,
        (),
        None,
    )


def test_drift_does_not_overwrite_baseline(core, config):
    capacity.sync_accounts(core, config.accounts)
    st.set_fingerprint(core, "claude-a", "aaaaaaaaaaaaaaaa")
    st.set_fingerprint(core, "claude-a", "bbbbbbbbbbbbbbbb", drift=True)
    s = st.get_state(core, "claude-a")
    assert (s.fingerprint, s.drift_fingerprint) == (
        "aaaaaaaaaaaaaaaa",
        "bbbbbbbbbbbbbbbb",
    )
    st.set_fingerprint(core, "claude-a", "bbbbbbbbbbbbbbbb")  # operator accepted
    s = st.get_state(core, "claude-a")
    assert (s.fingerprint, s.drift_fingerprint) == ("bbbbbbbbbbbbbbbb", None)


def test_typed_cooldown_and_usage_round_trip(core, config):
    capacity.sync_accounts(core, config.accounts)
    until = core.clock().replace(microsecond=0) + timedelta(days=3)
    st.set_typed_cooldown(core, "claude-a", until, "weekly", "weekly limit")
    w = st.UsageWindow("weekly", 97, until)
    unknown = st.UsageWindow("session", None, None)
    st.record_usage(core, "claude-a", [w, unknown])
    s = st.get_state(core, "claude-a")
    assert (s.cooldown_kind, s.cooldown_reason) == ("weekly", "weekly limit")
    assert s.cooldown_until == until.isoformat()
    assert s.usage == (w, unknown) and s.usage_at == core.now()
    # A typed cooldown is a cooldown: the account is not picked.
    assert capacity.pick_account(core, "claude") == "claude-b"


def test_m1_set_cooldown_reads_as_other(core, config):
    capacity.sync_accounts(core, config.accounts)
    later = core.clock() + timedelta(days=3)
    st.set_typed_cooldown(core, "claude-a", later, "weekly", "weekly limit")
    capacity.set_cooldown(core, "claude-a", core.clock() + timedelta(minutes=30))
    s = st.get_state(core, "claude-a")
    assert (s.cooldown_kind, s.cooldown_reason) == (None, None)


def test_unknown_alias_raises(core):
    with pytest.raises(KeyError):
        st.get_state(core, "nope")
    with pytest.raises(KeyError):
        st.record_health(core, "nope", "ok", "")
    with pytest.raises(KeyError):
        st.record_usage(core, "nope", [])
    with pytest.raises(KeyError):
        st.set_disabled(core, "nope", True)
    assert core.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def test_events_are_in_the_same_transaction_and_carry_no_secrets(core, config):
    capacity.sync_accounts(core, config.accounts)
    st.set_fingerprint(core, "claude-a", "abcd1234abcd1234" + "f" * 48, drift=True)
    rows = core.conn.execute(
        "SELECT kind, data_json FROM events WHERE subject_id = 'claude-a'"
        " AND kind LIKE 'account.%'"
    ).fetchall()
    drift = [json.loads(r["data_json"]) for r in rows if r["kind"] == "account.drift"]
    assert drift and drift[0]["fingerprint"] == "abcd1234abcd1234"
    assert st.get_state(core, "claude-a").drift_fingerprint == "abcd1234abcd1234"


@pytest.mark.parametrize(
    "bad", ["sk-ant-oat01-SECRETSECRETSECRET", "short", "", "ABCD1234ABCD1234 x"]
)
def test_a_non_fingerprint_is_refused_before_any_write(core, config, bad):
    capacity.sync_accounts(core, config.accounts)
    before = core.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    with pytest.raises(ValueError) as err:
        st.set_fingerprint(core, "claude-a", bad)
    assert bad == "" or bad not in str(err.value)  # never echoed back
    assert st.get_state(core, "claude-a").fingerprint is None
    assert core.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == before


def test_a_failing_event_leaves_no_state_change(core, config, monkeypatch):
    capacity.sync_accounts(core, config.accounts)

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(core, "_event", boom)
    for write in (
        lambda: st.record_health(core, "claude-a", "auth", "not logged in"),
        lambda: st.set_disabled(core, "claude-a", True, "operator"),
        lambda: st.set_fingerprint(core, "claude-a", "abcd1234abcd1234"),
        lambda: st.set_typed_cooldown(
            core, "claude-a", core.clock() + timedelta(hours=1), "session", "5h"
        ),
        lambda: capacity.enable_account(core, "claude-a"),
    ):
        with pytest.raises(sqlite3.OperationalError):
            write()
        assert not core.conn.in_transaction
    s = st.get_state(core, "claude-a")
    assert (s.health, s.disabled, s.fingerprint, s.cooldown_until) == (
        "unknown",
        False,
        None,
        None,
    )


def test_setters_write_one_event_each(core, config):
    capacity.sync_accounts(core, config.accounts)
    st.record_health(core, "claude-a", "auth", "x" * 1000)
    st.record_usage(core, "claude-a", [])  # a measurement: no event
    st.set_disabled(core, "claude-a", True, "operator")
    st.set_disabled(core, "claude-a", False)
    st.set_typed_cooldown(
        core, "claude-a", core.clock() + timedelta(hours=1), "session", "5h"
    )
    events = core.events_for("account", "claude-a")
    assert [e["kind"] for e in events] == [
        "account.health",
        "account.disabled",
        "account.undisabled",
        "account.cooldown",
    ]
    assert len(events[0]["detail"]) == 300
    assert st.get_state(core, "claude-a").health_detail == "x" * 300
    assert (events[3]["kind"], events[3]["cooldown_kind"], events[3]["reason"]) == (
        "account.cooldown",
        "session",
        "5h",
    )


def test_enable_clears_disabled_and_typed_cooldown(core, config):
    capacity.sync_accounts(core, config.accounts)
    st.set_disabled(core, "claude-a", True)
    st.set_typed_cooldown(
        core, "claude-a", core.clock() + timedelta(hours=1), "session", "5h"
    )
    capacity.enable_account(core, "claude-a")
    s = st.get_state(core, "claude-a")
    assert (s.disabled, s.cooldown_until, s.cooldown_kind, s.usable) == (
        False,
        None,
        None,
        True,
    )
    assert s.cooldown_reason is None


def test_disabled_account_is_never_picked_and_the_note_says_so(core, config):
    capacity.sync_accounts(core, config.accounts)
    st.set_disabled(core, "claude-a", True, "operator")
    assert capacity.pick_account(core, "claude", ["claude-a"]) == "claude-b"
    assert capacity.has_usable_account(core, "claude")
    st.set_disabled(core, "claude-b", True, "operator")
    assert capacity.pick_account(core, "claude", ["claude-a", "claude-b"]) is None
    assert not capacity.has_usable_account(core, "claude")
    assert "disabled" in capacity.waiting_note(core, "claude")


async def test_disabled_accounts_queue_and_enable_starts_the_task(harness):
    for alias in ("claude-a", "claude-b"):
        st.set_disabled(harness.core, alias, True, "operator")
    draft = harness.core.create_task("D", "app")
    assert await harness.manager.start_task(draft.id) is None  # queued, not refused
    assert harness.core.get_task(draft.id).status == "queued"
    assert await harness.manager.pump_queue() == []
    assert harness.core.list_runs() == []
    capacity.enable_account(harness.core, "claude-b")
    started = await harness.manager.pump_queue()
    assert [(r.task_id, r.account) for r in started] == [(draft.id, "claude-b")]
