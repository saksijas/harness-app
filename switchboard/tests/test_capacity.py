from datetime import timedelta

import pytest

from switchboard.config import AccountConfig
from switchboard.core import account_state as st
from switchboard.core import capacity
from switchboard.core.service import Core
from switchboard.core.store import connect


@pytest.fixture
def core(tmp_path, config):
    c = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(c, config.accounts)
    return c


def busy(core, account):
    t = core.create_task("T", "app")
    return core.create_run(t.id, "claude", "build", account, "/wt", "b")


def test_pick_free_account_in_alias_order(core):
    assert capacity.pick_account(core, "claude") == "claude-a"
    busy(core, "claude-a")
    assert capacity.pick_account(core, "claude") == "claude-b"
    busy(core, "claude-b")
    assert capacity.pick_account(core, "claude") is None
    assert capacity.pick_account(core, "codex") is None


def test_idle_run_frees_account(core):
    run = busy(core, "claude-a")
    core.set_run_status(run.id, "idle")
    assert capacity.pick_account(core, "claude") == "claude-a"


def test_cooldown_and_unusable_skip(core):
    capacity.set_cooldown(core, "claude-a", core.clock() + timedelta(minutes=5))
    capacity.mark_unusable(core, "claude-b")
    assert capacity.pick_account(core, "claude") is None


def test_expired_cooldown_is_usable_again(core):
    capacity.set_cooldown(core, "claude-a", core.clock() - timedelta(minutes=1))
    assert capacity.pick_account(core, "claude") == "claude-a"


def test_sync_keeps_usable_and_cooldown(core, config):
    capacity.mark_unusable(core, "claude-a")
    capacity.set_cooldown(core, "claude-b", core.clock() + timedelta(minutes=5))
    capacity.sync_accounts(core, config.accounts)
    assert capacity.pick_account(core, "claude") is None
    n = core.conn.execute("SELECT COUNT(*) AS n FROM accounts").fetchone()["n"]
    assert n == len(config.accounts)


def test_state_changes_write_events(core):
    capacity.set_cooldown(core, "claude-a", core.clock() + timedelta(minutes=5))
    capacity.mark_unusable(core, "claude-b")
    rows = core.conn.execute(
        "SELECT subject_id, kind FROM events WHERE subject_type = 'account'"
        " ORDER BY id"
    ).fetchall()
    assert [(r["subject_id"], r["kind"]) for r in rows] == [
        ("claude-a", "account.cooldown"),
        ("claude-b", "account.unusable"),
    ]


def test_global_slot(core):
    assert capacity.has_global_slot(core, 1)
    busy(core, "claude-a")
    assert not capacity.has_global_slot(core, 1)


def test_next_queued_by_position(core):
    assert capacity.next_queued_task(core) is None
    core.create_task("draft", "app")
    a = core.create_task("A", "app", queued=True)
    b = core.create_task("B", "app", queued=True)
    core.reorder_queue([b.id, a.id])
    assert capacity.next_queued_task(core).id == b.id


def test_enable_account_clears_unusable_and_cooldown(core):
    capacity.mark_unusable(core, "claude-a")
    capacity.set_cooldown(core, "claude-b", core.clock() + timedelta(minutes=5))
    assert capacity.pick_account(core, "claude") is None
    capacity.enable_account(core, "claude-b")
    assert capacity.pick_account(core, "claude") == "claude-b"
    capacity.enable_account(core, "claude-a")
    assert capacity.pick_account(core, "claude") == "claude-a"
    kinds = [e["kind"] for e in core.events_for("account", "claude-a")]
    assert kinds[-1] == "account.enabled"
    with pytest.raises(KeyError):
        capacity.enable_account(core, "nope")


def test_sync_disables_aliases_removed_from_config(core, config):
    kept = [a for a in config.accounts if a.alias != "claude-a"]
    capacity.sync_accounts(core, kept)
    capacity.sync_accounts(core, kept)  # idempotent: one event, not two
    assert capacity.pick_account(core, "claude") == "claude-b"
    busy(core, "claude-b")
    assert capacity.pick_account(core, "claude") is None
    events = core.events_for("account", "claude-a")
    assert [e["kind"] for e in events] == ["account.unusable"]
    assert events[0]["reason"] == "not in config"


# --- M3c Task 5: usage-aware selection with recorded refusal reasons --------
#
# Failure modes, written before the code:
#  1. a 93%-weekly account is picked while a 20% one is free;
#  2. a usage window that has already reset still blocks the account;
#  3. a stale reading (older than 6 hours) still blocks the account;
#  4. a disabled / duplicate / drift / logged-out account is picked;
#  5. a persona's preferred account is forced although it is refused;
#  6. every account is over the usage limit and nothing ever starts (usage is
#     a preference, not a refusal: the least used one still runs);
#  7. another provider's accounts appear in the refusals;
#  8. `exclude` (Task 7) writes a refusal row for the excluded alias;
#  9. has_usable_account / waiting_note disagree with select_account (a
#     "starts when a slot frees" note while no account can be picked);
# 10. a weekly cooldown days away reads as a time of day ("until 14:00Z");
# 11. a malformed stored time crashes selection for every account.


def _usage(core, alias, pct, kind="weekly", resets_in=timedelta(days=2)):
    st.record_usage(core, alias, [st.UsageWindow(kind, pct, core.clock() + resets_in)])


def _reasons(sel):
    return [(r.alias, r.reason) for r in sel.refusals]


def test_disabled_and_unhealthy_accounts_are_refused_with_reasons(core):
    st.set_disabled(core, "claude-a", True)
    sel = capacity.select_account(core, "claude")
    assert sel.alias == "claude-b"
    assert _reasons(sel) == [("claude-a", "disabled by operator")]
    st.set_disabled(core, "claude-a", False)
    for health, word in (("duplicate", "same login"), ("drift", "changed")):
        st.record_health(core, "claude-b", health, f"{word} ...; fix: x")
        sel = capacity.select_account(core, "claude")
        assert sel.alias == "claude-a"
        assert _reasons(sel) == [("claude-b", f"{word} ...; fix: x")]


def test_logged_out_and_removed_accounts_say_why(core, config):
    st.record_health(core, "claude-a", "auth", "not logged in")
    st.set_usable(core, "claude-a", False, "logged out")
    capacity.sync_accounts(core, [a for a in config.accounts if a.alias != "claude-b"])
    sel = capacity.select_account(core, "claude")
    assert sel.alias is None
    assert _reasons(sel) == [
        ("claude-a", "needs login: not logged in"),
        ("claude-b", "unusable: not in config"),
    ]


def test_cooldown_reason_names_the_kind_and_the_day(core):
    now = core.clock()
    st.set_typed_cooldown(core, "claude-a", now + timedelta(days=2), "weekly", "w")
    capacity.set_cooldown(core, "claude-b", now + timedelta(minutes=5))
    sel = capacity.select_account(core, "claude")
    assert sel.alias is None
    weekly, rate = (r.reason for r in sel.refusals)
    day = (now + timedelta(days=2)).astimezone(st.UTC)
    assert weekly == f"weekly cooldown until {day:%Y-%m-%d %H:%M}Z"
    assert rate.startswith("rate cooldown until ") and rate.endswith("Z")


def test_busy_account_is_refused_with_its_count(core):
    busy(core, "claude-a")
    sel = capacity.select_account(core, "claude")
    assert sel.alias == "claude-b" and _reasons(sel) == [("claude-a", "busy 1/1")]


def test_high_usage_is_skipped_and_least_used_wins(core):
    _usage(core, "claude-a", 93)
    _usage(core, "claude-b", 20)
    sel = capacity.select_account(core, "claude")
    assert sel.alias == "claude-b"
    assert _reasons(sel) == [("claude-a", "weekly usage 93% (limit 90%)")]
    _usage(core, "claude-a", 60)
    assert capacity.select_account(core, "claude").alias == "claude-b"  # 20 < 60
    _usage(core, "claude-a", 10)
    assert capacity.select_account(core, "claude").alias == "claude-a"
    assert capacity.select_account(core, "claude", skip_percent=5).alias == "claude-a"


def test_a_reset_window_and_stale_usage_do_not_block(core):
    _usage(core, "claude-a", 99, resets_in=timedelta(hours=1))
    _usage(core, "claude-b", 99, resets_in=timedelta(hours=9))
    start = core.clock()
    now = [start]
    core.clock = lambda: now[0]
    now[0] = start + timedelta(hours=2)  # a's window reset; b's reading still counts
    sel = capacity.select_account(core, "claude")
    assert sel.alias == "claude-a"
    assert _reasons(sel) == [("claude-b", "weekly usage 99% (limit 90%)")]
    now[0] = start + timedelta(hours=7)  # both readings are 7 h old: ignored
    sel = capacity.select_account(core, "claude")
    assert sel.alias == "claude-a" and sel.refusals == () and sel.over_limit == ()


def test_every_account_over_the_limit_still_runs_on_the_least_used(core):
    _usage(core, "claude-a", 97)
    _usage(core, "claude-b", 95, kind="session")
    sel = capacity.select_account(core, "claude")
    assert sel.alias == "claude-b" and sel.refusals == ()
    assert sel.eligible == ("claude-b", "claude-a")
    assert [(r.alias, r.reason) for r in sel.over_limit] == [
        ("claude-b", "session usage 95% (limit 90%)"),
        ("claude-a", "weekly usage 97% (limit 90%)"),
    ]
    # a hard refusal stays a refusal; the hot one still runs
    st.set_disabled(core, "claude-b", True)
    sel = capacity.select_account(core, "claude")
    assert sel.alias == "claude-a"
    assert _reasons(sel) == [("claude-b", "disabled by operator")]
    # and a cool account always beats the hot ones
    st.set_disabled(core, "claude-b", False)
    _usage(core, "claude-b", 40)
    sel = capacity.select_account(core, "claude")
    assert sel.alias == "claude-b" and sel.over_limit == ()
    assert sel.eligible == ("claude-b",)


def test_everything_hard_refused_returns_none_with_every_reason(core):
    _usage(core, "claude-a", 95)
    capacity.set_cooldown(core, "claude-a", core.clock() + timedelta(minutes=5))
    st.set_disabled(core, "claude-b", True)
    sel = capacity.select_account(core, "claude")
    assert (sel.alias, sel.eligible) == (None, ())
    assert {r.alias for r in sel.refusals} == {"claude-a", "claude-b"}


def test_preferred_is_honoured_only_when_eligible(core):
    _usage(core, "claude-a", 50)
    assert capacity.select_account(core, "claude", ["claude-a"]).alias == "claude-a"
    assert capacity.select_account(core, "claude").alias == "claude-b"
    assert capacity.select_account(core, "claude", ["nope", "claude-a"]).eligible == (
        "claude-a",
        "claude-b",
    )
    _usage(core, "claude-a", 92)  # over the limit while b is free: skipped
    assert capacity.select_account(core, "claude", ["claude-a"]).alias == "claude-b"
    st.set_disabled(core, "claude-a", True)
    assert capacity.select_account(core, "claude", ["claude-a"]).alias == "claude-b"


def test_preferred_wins_among_accounts_all_over_the_limit(core):
    _usage(core, "claude-a", 99)
    _usage(core, "claude-b", 91)
    assert capacity.select_account(core, "claude", ["claude-a"]).alias == "claude-a"
    assert capacity.select_account(core, "claude").alias == "claude-b"


def test_exclude_skips_without_a_refusal_row(core):
    sel = capacity.select_account(core, "claude", exclude=["claude-a"])
    assert (sel.alias, sel.refusals, sel.eligible) == ("claude-b", (), ("claude-b",))
    st.set_disabled(core, "claude-b", True)
    sel = capacity.select_account(core, "claude", ["claude-a"], exclude=["claude-a"])
    assert sel.alias is None and _reasons(sel) == [("claude-b", "disabled by operator")]


def test_other_providers_do_not_appear(core, config, tmp_path):
    config.accounts.append(
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "x")
    )
    capacity.sync_accounts(core, config.accounts)
    st.set_disabled(core, "codex-a", True)
    sel = capacity.select_account(core, "claude")
    assert sel.alias == "claude-a" and sel.refusals == ()
    assert _reasons(capacity.select_account(core, "codex")) == [
        ("codex-a", "disabled by operator")
    ]
    assert capacity.select_account(core, "gemini") == capacity.Selection(None, ())


def test_malformed_stored_times_are_ignored_not_fatal(core):
    core.conn.execute(
        "UPDATE accounts SET usage_json = ?, usage_at = 'garbage' WHERE alias = ?",
        ('[{"kind": "weekly", "used_percent": 99, "resets_at": null}]', "claude-a"),
    )
    core.conn.execute(
        "UPDATE accounts SET cooldown_until = '9999-garbage' WHERE alias = 'claude-b'"
    )
    sel = capacity.select_account(core, "claude")
    assert sel.alias == "claude-a"
    # an unreadable cooldown still refuses, as the M1 string comparison did
    assert _reasons(sel) == [("claude-b", "rate cooldown until 9999-garbage")]


def test_pick_account_is_still_the_alias(core):
    assert capacity.pick_account(core, "claude") == "claude-a"
    assert capacity.pick_account(core, "claude", ["claude-b"]) == "claude-b"
    _usage(core, "claude-a", 99)
    assert capacity.pick_account(core, "claude") == "claude-b"


def test_waiting_note_agrees_with_select_account(core):
    """has_usable_account is False exactly when every account is hard-off
    (disabled, logged out, flagged); usage never makes the note say "wait"."""

    def view():
        sel = capacity.select_account(core, "claude")
        return sel.alias is not None, capacity.has_usable_account(core, "claude")

    _usage(core, "claude-a", 99)
    _usage(core, "claude-b", 99)
    assert view() == (True, True)
    assert capacity.waiting_note(core, "claude").startswith("no free capacity")
    capacity.set_cooldown(core, "claude-a", core.clock() + timedelta(minutes=5))
    busy(core, "claude-b")
    assert view() == (False, True)
    assert "cooling down or busy" in capacity.waiting_note(core, "claude")
    st.set_disabled(core, "claude-a", True)
    st.record_health(core, "claude-b", "drift", "changed; fix: x")
    assert view() == (False, False)
    assert "disabled, logged out" in capacity.waiting_note(core, "claude")
