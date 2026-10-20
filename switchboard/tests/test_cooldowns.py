"""Cooldowns from provider reset times, weekly vs 5-hour (M3c Task 4).

Failure modes, written before the code:
1. A weekly limit whose reset reads like a short one ("resets 9am", which is
   tomorrow) is filed as a 5-hour limit: the account is hammered every hour.
2. "resets 3pm" after 3pm is read as today (a past time) instead of
   tomorrow; a "(Europe/Berlin)" zone is ignored; a reset with no zone is
   read as UTC instead of the operator's local zone; a DST change between
   now and the reset shifts it by an hour.
3. An epoch of 0, a year-2100 epoch, "Feb 30", "99pm" or an unknown zone
   raises, or produces a past cooldown (hammering) or one of years (lockout).
   Each falls back by class instead: weekly 7 days, session 1 hour, other
   30 minutes; a usable provider time is clamped to 1 minute .. 8 days.
4. A shorter limit (a session 429, a probe of a fresh window, a plain 429
   through the M1 path) arriving while a weekly cooldown stands shortens
   it. Every cooldown write goes through the extend-only path.
5. Both Codex windows exhausted: the earlier reset is used and the account
   is retried while the weekly window is still full.
6. A probe that hangs during `failed()` blocks the failure question, or
   loses the cooldown (it must fall back to the text, then 30 minutes).
7. A login that expired is treated as a rate limit (cooldown, then retried
   forever) instead of `auth`: a run's rate-limit failure whose probe says
   "not logged in", or whose text says to log in again, sets no cooldown.
8. A naive (offset-less) time reaches the table.
9. A cooldown that expires leaves the tasks queued behind it waiting; or
   the queue loses FIFO per runtime while one runtime is cooling.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from switchboard.config import AccountConfig
from switchboard.core import account_state as st
from switchboard.core import capacity
from switchboard.core.account_state import ProbeResult, UsageWindow
from switchboard.core.cooldowns import (
    Limit,
    apply_limit,
    limit_from_probe,
    parse_limit_text,
    resolve_until,
)
from switchboard.core.health_monitor import HealthMonitor
from switchboard.core.runs import RunManager
from switchboard.runtimes.fake import FakeRuntime
from tests.test_health_monitor import FakeProber
from tests.test_persona_resolution import duo  # noqa: F401

NOW = datetime(2026, 10, 2, 16, 0, tzinfo=UTC)  # a Friday; 18:00 in Berlin
UTC_ZONE = ZoneInfo("UTC")


# --- classification ------------------------------------------------------


@pytest.mark.parametrize(
    "text,kind",
    [
        ("5-hour limit reached ∙ resets 3pm", "session"),
        ("Weekly limit reached ∙ resets Oct 9, 9am", "weekly"),
        ("Weekly limit reached ∙ resets 9am", "weekly"),  # tomorrow, still weekly
        ("You've hit your 7-day limit", "weekly"),
        ("Opus weekly limit reached", "weekly"),
        ("Session limit reached ∙ resets 3pm", "session"),
        ("Claude AI usage limit reached|1790964000", "session"),  # legacy = 5-hour
        ("429 Too Many Requests", "other"),
        ("", "other"),
    ],
)
def test_kind(text, kind):
    assert parse_limit_text(text, NOW, UTC_ZONE).kind == kind


# --- provider times --------------------------------------------------------


def test_clock_time_already_past_today_means_tomorrow():
    lim = parse_limit_text("5-hour limit reached ∙ resets 3pm (UTC)", NOW)
    assert lim.until == datetime(2026, 10, 3, 15, 0, tzinfo=UTC)


def test_clock_time_later_today_with_a_zone():
    lim = parse_limit_text("5-hour limit reached ∙ resets 7:30pm (Europe/Berlin)", NOW)
    assert lim.until == datetime(2026, 10, 2, 17, 30, tzinfo=UTC)  # CEST = UTC+2


def test_no_zone_means_the_operators_local_zone():
    ny = ZoneInfo("America/New_York")  # 12:00 local: 3pm is later today
    lim = parse_limit_text("5-hour limit reached ∙ resets 3pm", NOW, ny)
    assert lim.until == datetime(2026, 10, 2, 19, 0, tzinfo=UTC)
    berlin = ZoneInfo("Europe/Berlin")  # 18:00 local: 3pm is tomorrow
    lim = parse_limit_text("5-hour limit reached ∙ resets 3pm", NOW, berlin)
    assert lim.until == datetime(2026, 10, 3, 13, 0, tzinfo=UTC)


def test_default_local_zone_follows_tz(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Tokyo")  # 01:00 on Oct 3 local
    lim = parse_limit_text("5-hour limit reached ∙ resets 3pm", NOW)
    assert lim.until == datetime(2026, 10, 3, 6, 0, tzinfo=UTC)


def test_dst_change_before_the_reset_is_honoured():
    # Berlin leaves CEST at 03:00 on Oct 25; 9am that day is 08:00 UTC.
    now = datetime(2026, 10, 24, 22, 0, tzinfo=UTC)  # 00:00 CEST Oct 25
    lim = parse_limit_text("resets 9am (Europe/Berlin)", now)
    assert lim.until == datetime(2026, 10, 25, 8, 0, tzinfo=UTC)


def test_month_day_form_and_year_rollover():
    lim = parse_limit_text("Weekly limit reached ∙ resets Oct 9, 9am (UTC)", NOW)
    assert lim.until == datetime(2026, 10, 9, 9, 0, tzinfo=UTC)
    lim = parse_limit_text("Weekly limit reached ∙ resets Oct 9 at 9am (UTC)", NOW)
    assert lim.until == datetime(2026, 10, 9, 9, 0, tzinfo=UTC)
    lim = parse_limit_text("Weekly limit ∙ resets Jan 2, 9am (UTC)", NOW)
    assert lim.until == datetime(2027, 1, 2, 9, 0, tzinfo=UTC)


def test_a_month_day_just_past_is_not_next_year():
    lim = parse_limit_text("Weekly limit ∙ resets Oct 1, 9am (UTC)", NOW)
    assert lim.until is None
    assert resolve_until(lim, NOW) == NOW + timedelta(days=7)


def test_epoch_form():
    lim = parse_limit_text("Claude AI usage limit reached|1790964000", NOW)
    assert lim.until == datetime(2026, 10, 2, 18, 0, tzinfo=UTC)
    assert resolve_until(lim, NOW) == lim.until


@pytest.mark.parametrize(
    "text,fallback",
    [
        ("Claude AI usage limit reached|0000000000", timedelta(hours=1)),
        ("Claude AI usage limit reached|1790000000", timedelta(hours=1)),  # past
        ("limit reached|4102444800", timedelta(hours=1)),  # year 2100
        ("Weekly limit reached|4102444800", timedelta(days=7)),
        ("Weekly limit reached ∙ resets Feb 30, 9am (UTC)", timedelta(days=7)),
        ("5-hour limit ∙ resets 99pm", timedelta(hours=1)),
        ("5-hour limit ∙ resets 3:75pm", timedelta(hours=1)),
        ("Weekly limit ∙ resets 9am (Not/AZone)", timedelta(days=7)),
        ("rate limited ∙ resets 0am", timedelta(minutes=30)),
        ("rate limited|99999999999", timedelta(hours=1)),  # epoch form = 5-hour
    ],
)
def test_garbage_never_raises_and_falls_back_by_class(text, fallback):
    assert resolve_until(parse_limit_text(text, NOW, UTC_ZONE), NOW) == NOW + fallback


def test_provider_times_are_clamped_to_one_minute_through_eight_days():
    soon = Limit("session", NOW + timedelta(seconds=5), "")
    assert resolve_until(soon, NOW) == NOW + timedelta(minutes=1)
    far = Limit("weekly", NOW + timedelta(days=12), "")
    assert resolve_until(far, NOW) == NOW + timedelta(days=8)
    lim = parse_limit_text("Weekly limit ∙ resets Jan 2, 9am (UTC)", NOW)
    until = resolve_until(lim, NOW)  # months out: absurd, the weekly fallback
    assert until == NOW + timedelta(days=7)


def test_fallbacks_by_kind():
    assert resolve_until(Limit("weekly", None, ""), NOW) == NOW + timedelta(days=7)
    assert resolve_until(Limit("session", None, ""), NOW) == NOW + timedelta(hours=1)
    assert resolve_until(Limit("other", None, ""), NOW) == NOW + timedelta(minutes=30)


def test_naive_now_or_provider_time_is_refused():
    with pytest.raises(ValueError):
        parse_limit_text("resets 3pm", NOW.replace(tzinfo=None))
    with pytest.raises(ValueError):
        resolve_until(Limit("other", NOW.replace(tzinfo=None), ""), NOW)


# --- probes ----------------------------------------------------------------


def _probe(*windows, reached=False):
    return ProbeResult("ok", "x", windows=tuple(windows), limit_reached=reached)


def test_limit_from_probe_picks_the_exhausted_window():
    sess = UsageWindow("session", 100, NOW + timedelta(hours=2))
    week = UsageWindow("weekly", 91, NOW + timedelta(days=3))
    lim = limit_from_probe(_probe(sess, week), NOW)
    assert (lim.kind, lim.until) == ("session", sess.resets_at)


def test_both_exhausted_later_reset_wins_and_is_weekly():
    sess = UsageWindow("session", 100, NOW + timedelta(hours=2))
    week = UsageWindow("weekly", 100, NOW + timedelta(days=3))
    lim = limit_from_probe(_probe(sess, week), NOW)
    assert (lim.kind, lim.until) == ("weekly", week.resets_at)
    lim = limit_from_probe(_probe(week, sess), NOW)  # order does not matter
    assert (lim.kind, lim.until) == ("weekly", week.resets_at)


def test_exhausted_weekly_without_a_reset_time_outranks_a_timed_session():
    sess = UsageWindow("session", 100, NOW + timedelta(hours=2))
    week = UsageWindow("weekly", 100, None)
    lim = limit_from_probe(_probe(sess, week), NOW)
    assert resolve_until(lim, NOW) == NOW + timedelta(days=7)


def test_probe_without_an_exhausted_window_is_not_a_limit():
    assert limit_from_probe(_probe(UsageWindow("weekly", 99, NOW)), NOW) is None
    assert limit_from_probe(_probe(), NOW) is None
    assert limit_from_probe(ProbeResult("auth", "not logged in"), NOW) is None
    errored = ProbeResult("error", "timed out", limit_reached=True)
    assert limit_from_probe(errored, NOW) is None


def test_reached_flag_without_windows_is_other():
    assert limit_from_probe(_probe(reached=True), NOW) == Limit(
        "other", None, "provider reports the limit is reached"
    )


# --- extend-only writes --------------------------------------------------


# P1 Task 6: these tests read the failure question a limit raises.
@pytest.fixture(autouse=True)
def _ask_on_limit(config):
    config.settings.auto_move_on_limit = False


# end P1 Task 6


def _at(core, when):
    core.clock = lambda: when


def test_apply_limit_extends_but_never_shortens(core, config):
    capacity.sync_accounts(core, config.accounts)
    _at(core, NOW)
    week = apply_limit(core, "claude-a", Limit("weekly", NOW + timedelta(days=3), "w"))
    short = Limit("session", NOW + timedelta(hours=2), "5h")
    got = apply_limit(core, "claude-a", short)
    assert got == week
    got = apply_limit(core, "claude-a", Limit("other", None, "429"))
    assert got == week
    s = st.get_state(core, "claude-a")
    assert (s.cooldown_kind, s.cooldown_reason) == ("weekly", "w")
    assert s.cooldown_until == st.utc_iso(week)
    # A longer one does replace it.
    longer = Limit("weekly", NOW + timedelta(days=5), "w2")
    later = apply_limit(core, "claude-a", longer)
    assert st.get_state(core, "claude-a").cooldown_until == st.utc_iso(later)


def test_apply_limit_replaces_an_expired_cooldown(core, config):
    capacity.sync_accounts(core, config.accounts)
    _at(core, NOW - timedelta(days=10))
    apply_limit(core, "claude-a", Limit("weekly", None, "old"))
    _at(core, NOW)
    got = apply_limit(core, "claude-a", Limit("session", None, "new"))
    assert got == NOW + timedelta(hours=1)
    assert st.get_state(core, "claude-a").cooldown_kind == "session"


def test_apply_limit_reads_a_legacy_naive_standing_cooldown_as_utc(core, config):
    capacity.sync_accounts(core, config.accounts)
    _at(core, NOW)
    core.conn.execute(
        "UPDATE accounts SET cooldown_until = ? WHERE alias = 'claude-a'",
        ((NOW + timedelta(days=2)).replace(tzinfo=None).isoformat(),),
    )
    got = apply_limit(core, "claude-a", Limit("other", None, "429"))
    assert got == NOW + timedelta(days=2)


def test_stored_times_are_utc(core, config):
    capacity.sync_accounts(core, config.accounts)
    _at(core, NOW)
    berlin = datetime(2026, 10, 3, 9, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    apply_limit(core, "claude-a", Limit("weekly", berlin, "w"))
    assert st.get_state(core, "claude-a").cooldown_until == "2026-10-03T07:00:00+00:00"


# --- the health monitor's probes ----------------------------------------


async def test_a_tick_probe_with_an_exhausted_window_sets_an_extend_only_cooldown(
    core, config
):
    _at(core, NOW)
    capacity.sync_accounts(core, config.accounts)
    week = UsageWindow("weekly", 100, NOW + timedelta(days=4))
    sess = UsageWindow("session", 100, NOW + timedelta(hours=1))
    results = {
        "claude-a": ProbeResult("ok", "logged in", windows=(week,)),
        "claude-b": ProbeResult(
            "ok", "logged in", windows=(UsageWindow("weekly", 80, None),)
        ),
    }
    m = HealthMonitor(core, config.accounts, FakeProber(results))
    await m.check()
    a, b = st.get_state(core, "claude-a"), st.get_state(core, "claude-b")
    assert (a.cooldown_kind, a.cooldown_until) == ("weekly", st.utc_iso(week.resets_at))
    assert b.cooldown_until is None  # 80% is not a limit
    # A later probe that sees only the session window full, or nothing full,
    # never shortens the weekly cooldown.
    results["claude-a"] = ProbeResult("ok", "logged in", windows=(sess,))
    await m.check()
    results["claude-a"] = ProbeResult("ok", "logged in")
    await m.check()
    a = st.get_state(core, "claude-a")
    assert (a.cooldown_kind, a.cooldown_until) == ("weekly", st.utc_iso(week.resets_at))
    assert capacity.pick_account(core, "claude") == "claude-b"


async def test_a_failing_probe_sets_no_cooldown(core, config):
    _at(core, NOW)
    capacity.sync_accounts(core, config.accounts)
    results = {
        "claude-a": ProbeResult("error", "garbage", limit_reached=True),
        "claude-b": ProbeResult("auth", "not logged in", limit_reached=True),
    }
    await HealthMonitor(core, config.accounts, FakeProber(results)).check()
    assert st.get_state(core, "claude-a").cooldown_until is None
    assert st.get_state(core, "claude-b").cooldown_until is None


# --- RunManager.failed ---------------------------------------------------


def _clocked(harness, when=NOW):
    _at(harness.core, when)
    return harness.core, harness.manager


async def test_claude_weekly_429_sets_a_weekly_cooldown_and_the_question_says_so(
    harness,
):
    core, manager = _clocked(harness)
    a = await manager.start_task(core.create_task("A", "app").id)
    text = "Weekly limit reached ∙ resets Oct 9, 9am (UTC)"
    await manager.failed(a.id, "rate_limit", text)
    s = st.get_state(core, a.account)
    assert s.cooldown_kind == "weekly"
    assert s.cooldown_until == "2026-10-09T09:00:00+00:00"
    body = core.pending_question_for(a.id).body
    assert body["limit"] == {"kind": "weekly", "until": "2026-10-09T09:00:00+00:00"}
    # M3c Task 7 adds retry_other_account (claude-b can take the run).
    assert body["actions"] == ["retry", "requeue", "stop", "retry_other_account"]
    b = await manager.start_task(core.create_task("B", "app").id)
    assert b.account != a.account  # the weekly-limited account is not picked


async def test_plain_429_keeps_the_30_minute_cooldown_and_auth_sets_none(harness):
    core, manager = _clocked(harness)
    a = await manager.start_task(core.create_task("A", "app").id)
    await manager.failed(a.id, "rate_limit", "429")
    s = st.get_state(core, a.account)
    assert s.cooldown_kind == "other"
    assert s.cooldown_until == st.utc_iso(NOW + timedelta(minutes=30))
    b = await manager.start_task(core.create_task("B", "app").id)
    await manager.failed(b.id, "auth", "401")
    s = st.get_state(core, b.account)
    assert s.cooldown_until is None and not s.usable


async def test_a_session_429_never_shortens_a_standing_weekly_cooldown(harness):
    """The M1 path replaced any cooldown with now+30min."""
    core, manager = _clocked(harness)
    week = apply_limit(core, "claude-a", Limit("weekly", NOW + timedelta(days=3), "w"))
    # A run that was already on claude-a when the weekly limit was recorded.
    a = await manager.start_task(core.create_task("A", "app").id)
    assert a.account == "claude-b"  # claude-a is cooling
    core.conn.execute("UPDATE runs SET account = 'claude-a' WHERE id = ?", (a.id,))
    for text in ("429", "5-hour limit reached ∙ resets 7pm (UTC)"):
        await manager.failed(a.id, "rate_limit", text)
        s = st.get_state(core, "claude-a")
        assert (s.cooldown_kind, s.cooldown_until) == ("weekly", st.utc_iso(week))
        assert core.pending_question_for(a.id).body["limit"] == {
            "kind": "weekly",
            "until": st.utc_iso(week),
        }
        core.set_run_status(a.id, "running")


@pytest.mark.parametrize(
    "text",
    [
        "Your login has expired. Please run /login",
        "OAuth token has expired",
        "Invalid API key · Please run /login",
    ],
)
async def test_a_rate_limit_that_reads_as_a_login_problem_is_auth(harness, text):
    core, manager = _clocked(harness)
    a = await manager.start_task(core.create_task("A", "app").id)
    await manager.failed(a.id, "rate_limit", text)
    s = st.get_state(core, a.account)
    assert s.cooldown_until is None and not s.usable
    body = core.pending_question_for(a.id).body
    assert body["error_kind"] == "auth" and "limit" not in body


def _with_monitor(harness, config, results, cap=5.0, runtime="claude", tmp_path=None):
    """The harness manager with a health monitor on a fake prober (the
    provider CLIs are the external boundary)."""
    core = harness.core
    runtimes = {"claude": harness.fake}
    if runtime == "codex":
        config.accounts.append(
            AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "xa")
        )
        capacity.sync_accounts(core, config.accounts)
        runtimes["codex"] = FakeRuntime()
    manager = RunManager(core, config, runtimes)
    for rt in runtimes.values():
        rt.callbacks = manager
    prober = FakeProber(results)
    pumps = []

    async def on_recovered():
        pumps.append(1)
        return await manager.pump_queue()

    manager.health = HealthMonitor(
        core, config.accounts, prober, cap=cap, on_recovered=on_recovered
    )
    _at(core, NOW)
    return core, manager, prober


async def test_codex_rate_limit_takes_the_reset_from_a_fresh_probe(
    harness, config, tmp_path
):
    reset = NOW + timedelta(days=3, seconds=0.4)
    results = {
        "codex-a": ProbeResult(
            "ok",
            "logged in",
            windows=(
                UsageWindow("session", 100, NOW + timedelta(hours=2)),
                UsageWindow("weekly", 100, reset),
            ),
            limit_reached=True,
        )
    }
    core, manager, prober = _with_monitor(
        harness, config, results, runtime="codex", tmp_path=tmp_path
    )
    run = await manager.start_task(core.create_task("A", "app").id, runtime="codex")
    await manager.failed(run.id, "rate_limit", "You've hit your usage limit")
    assert prober.calls == ["codex-a"]
    s = st.get_state(core, "codex-a")
    assert s.cooldown_kind == "weekly"
    assert s.cooldown_until == "2026-10-05T16:00:00+00:00"
    # gate: since Pair Task 11 a known reset with no other account is a quiet
    # wait until that reset (the probe's), not a question
    assert core.pending_question_for(run.id) is None
    events = core.events_for("run", run.id)
    [wait] = [e for e in events if e["kind"] == "run.limit_wait"]
    assert (wait["account"], wait["until"]) == ("codex-a", s.cooldown_until)


async def test_a_probe_that_hangs_during_failed_falls_back_and_still_asks(
    harness, config, tmp_path
):
    async def hang():
        await asyncio.sleep(30)

    core, manager, _ = _with_monitor(
        harness, config, {"codex-a": hang}, cap=0.2, runtime="codex", tmp_path=tmp_path
    )
    run = await manager.start_task(core.create_task("A", "app").id, runtime="codex")
    await asyncio.wait_for(
        manager.failed(run.id, "rate_limit", "usage limit reached"), timeout=5
    )
    s = st.get_state(core, "codex-a")
    assert s.cooldown_kind == "other"
    assert s.cooldown_until == st.utc_iso(NOW + timedelta(minutes=30))
    assert core.pending_question_for(run.id).body["error_kind"] == "rate_limit"


async def test_a_probe_that_says_logged_out_turns_a_rate_limit_into_auth(
    harness, config
):
    core, manager, prober = _with_monitor(
        harness,
        config,
        {"claude-a": ProbeResult("auth", "not logged in")},
    )
    a = await manager.start_task(core.create_task("A", "app").id)
    assert a.account == "claude-a"
    await manager.failed(a.id, "rate_limit", "5-hour limit reached ∙ resets 7pm")
    assert prober.calls == ["claude-a"]
    s = st.get_state(core, "claude-a")
    assert s.cooldown_until is None
    assert (s.usable, s.health) == (False, "auth")
    body = core.pending_question_for(a.id).body
    assert body["error_kind"] == "auth" and "limit" not in body
    # The monitor's switch-off reason stays, so a re-login brings it back.
    from switchboard.core.health_monitor import LOGGED_OUT

    assert st.last_unusable_reason(core, "claude-a") == LOGGED_OUT


async def test_a_claude_probe_that_says_ok_keeps_the_text_limit(harness, config):
    core, manager, _ = _with_monitor(
        harness, config, {"claude-a": ProbeResult("ok", "logged in")}
    )
    a = await manager.start_task(core.create_task("A", "app").id)
    await manager.failed(a.id, "rate_limit", "5-hour limit reached ∙ resets 7pm (UTC)")
    s = st.get_state(core, "claude-a")
    assert (s.cooldown_kind, s.cooldown_until) == (
        "session",
        "2026-10-02T19:00:00+00:00",
    )


async def test_failed_inside_a_queue_pump_does_not_deadlock(harness, config):
    """A runtime may report a rate limit while `pump_queue` is starting it;
    a probe that recovers the account must not re-enter the pump's lock."""
    from switchboard.core.health_monitor import LOGGED_OUT

    core, manager, _ = _with_monitor(
        harness, config, {"claude-a": ProbeResult("ok", "logged in")}
    )
    capacity.mark_unusable(core, "claude-b")
    original = harness.fake.start

    async def start_then_rate_limited(spec, prompt):
        await original(spec, prompt)
        # The monitor saw it logged out meanwhile; the probe now says ok, so
        # the account counts as recovered (which pumps the queue).
        st.set_usable(core, "claude-a", False, LOGGED_OUT)
        await manager.failed(spec.run_id, "rate_limit", "429")

    harness.fake.start = start_then_rate_limited
    task = core.create_task("A", "app", queued=True)
    await asyncio.wait_for(manager.pump_queue(), timeout=5)
    [run] = core.list_runs(task_id=task.id)
    assert core.pending_question_for(run.id).body["error_kind"] == "rate_limit"
    assert st.get_state(core, "claude-a").usable


# --- the queue after a cooldown ------------------------------------------


async def test_a_task_queued_behind_a_cooldown_starts_when_it_expires(duo):  # noqa: F811
    _at(duo.core, NOW)
    apply_limit(duo.core, "codex-a", Limit("session", NOW + timedelta(hours=2), "5h"))
    c1 = duo.core.create_task("C1", "app", runtime="codex", queued=True).id
    l1 = duo.core.create_task("L1", "app", runtime="claude", queued=True).id
    c2 = duo.core.create_task("C2", "app", runtime="codex", queued=True).id
    started = await duo.manager.pump_queue()
    assert [r.task_id for r in started] == [l1]  # Claude goes on, Codex waits
    assert [t.id for t in duo.core.list_tasks(("queued",))] == [c1, c2]
    _at(duo.core, NOW + timedelta(hours=2))  # the reset moment itself
    started = await duo.manager.pump_queue()
    assert [r.task_id for r in started] == [c1]  # FIFO: the earlier one first
    assert duo.core.get_task(c2).status == "queued"  # codex-a has max_runs 1


def test_the_m1_set_cooldown_stays_available():
    assert "UNUSED" in (capacity.set_cooldown.__doc__ or "")


# --- M3c Task 4 fixes ----------------------------------------------------
#
# Failure modes, written before the code:
# 10. A session limit locks an account for a day or more: "resets 3pm" read
#     a few seconds after 3pm becomes tomorrow (23 h), and a session text
#     with a month-day ("resets Oct 20, 3pm") becomes the 8-day maximum.
# 11. A probe window whose reset time already passed is still "exhausted"
#     and sets the kind's fallback (7 days for weekly); a session window
#     with an absurd reset outranks a real weekly one on the raw time.
# 12. The text alone turns a rate limit into `auth`: a 429 that mentions
#     /login ("if you switched plans") switches the account off for good,
#     although a probe says it is logged in; and a text-only `auth` is
#     recorded without the monitor's reason, so a re-login never brings
#     the account back.
# 13. A message naming both windows ("5-hour limit reached · weekly usage
#     80%") is filed under the wrong one.
# 14. Common reset formats (a date with no time, a weekday, a zone
#     abbreviation, a millisecond epoch) fall back instead of being read.
# 15. An account that hits its limit again right after a cooldown ended is
#     retried at the same short interval forever.
# 16. The probe in `failed()` queues behind a running full check and times
#     out (or probes twice).
# 17. A second `failed()`, a stop or a retry while the probe runs is
#     overwritten: the restarted run is failed again.
# 18. A standing cooldown with no stored kind (M1) is labelled with the new
#     limit's kind.


def test_a_wall_clock_reset_just_past_is_a_minute_not_tomorrow():
    now = datetime(2026, 10, 2, 15, 0, 20, tzinfo=UTC)
    lim = parse_limit_text("5-hour limit reached ∙ resets 3pm (UTC)", now)
    assert resolve_until(lim, now) == now + timedelta(minutes=1)
    lim = parse_limit_text("5-hour limit reached ∙ resets 3pm", now, UTC_ZONE)
    assert resolve_until(lim, now) == now + timedelta(minutes=1)
    # Well past (more than a few minutes): still the next day's 3pm.
    later = datetime(2026, 10, 2, 15, 30, tzinfo=UTC)
    lim = parse_limit_text("Weekly limit reached ∙ resets 3pm (UTC)", later)
    assert lim.until == datetime(2026, 10, 3, 15, 0, tzinfo=UTC)


def test_a_session_limit_never_locks_for_more_than_five_hours():
    lim = parse_limit_text("Session limit reached ∙ resets Oct 20, 3pm (UTC)", NOW)
    assert lim.kind == "session"
    assert resolve_until(lim, NOW) == NOW + timedelta(hours=5)
    lim = parse_limit_text("5-hour limit reached ∙ resets 3pm (UTC)", NOW)  # 23 h
    assert resolve_until(lim, NOW) == NOW + timedelta(hours=5)
    # A little over 5 hours is not skew: kept.
    near = Limit("session", NOW + timedelta(hours=5, minutes=5), "")
    assert resolve_until(near, NOW) == near.until
    # Weekly keeps the 8-day maximum.
    far = Limit("weekly", NOW + timedelta(days=12), "")
    assert resolve_until(far, NOW) == NOW + timedelta(days=8)


def test_probe_ranks_windows_by_the_resolved_end():
    sess = UsageWindow("session", 100, datetime(2100, 1, 1, tzinfo=UTC))
    week = UsageWindow("weekly", 100, NOW + timedelta(days=5))
    for order in ((sess, week), (week, sess)):
        lim = limit_from_probe(_probe(*order), NOW)
        assert (lim.kind, lim.until) == ("weekly", week.resets_at)


def test_a_probe_window_that_already_reset_is_not_exhausted():
    gone = UsageWindow("weekly", 100, NOW - timedelta(minutes=5))
    assert limit_from_probe(_probe(gone), NOW) is None
    sess = UsageWindow("session", 100, NOW + timedelta(hours=2))
    lim = limit_from_probe(_probe(gone, sess), NOW)
    assert (lim.kind, lim.until) == ("session", sess.resets_at)


async def test_a_tick_probe_with_a_window_that_reset_sets_no_cooldown(core, config):
    _at(core, NOW)
    capacity.sync_accounts(core, config.accounts)
    gone = UsageWindow("weekly", 100, NOW - timedelta(minutes=5))
    results = {
        "claude-a": ProbeResult("ok", "logged in", windows=(gone,)),
        "claude-b": ProbeResult("ok", "logged in"),
    }
    await HealthMonitor(core, config.accounts, FakeProber(results)).check()
    assert st.get_state(core, "claude-a").cooldown_until is None


@pytest.mark.parametrize(
    "text,kind",
    [
        ("5-hour limit reached ∙ resets 3pm · weekly usage 80%", "session"),
        ("Weekly limit reached ∙ resets Oct 9 · 5-hour usage 40%", "weekly"),
        ("weekly usage 80% · 5-hour limit reached", "session"),
    ],
)
def test_mixed_messages_take_the_kind_nearest_the_limit(text, kind):
    assert parse_limit_text(text, NOW, UTC_ZONE).kind == kind


def test_reset_on_a_date_with_no_time():
    lim = parse_limit_text("Weekly limit reached ∙ resets on Oct 9", NOW, UTC_ZONE)
    assert lim.until == datetime(2026, 10, 9, 0, 0, tzinfo=UTC)
    lim = parse_limit_text("Weekly limit reached ∙ resets on Oct 9, 9am (UTC)", NOW)
    assert lim.until == datetime(2026, 10, 9, 9, 0, tzinfo=UTC)


def test_reset_on_a_weekday():
    # NOW is Friday Oct 2, 16:00 UTC.
    lim = parse_limit_text("Weekly limit reached ∙ resets Thu 9am", NOW, UTC_ZONE)
    assert lim.until == datetime(2026, 10, 8, 9, 0, tzinfo=UTC)
    lim = parse_limit_text("Weekly limit ∙ resets Friday 6pm (UTC)", NOW)
    assert lim.until == datetime(2026, 10, 2, 18, 0, tzinfo=UTC)  # later today
    lim = parse_limit_text("Weekly limit ∙ resets Fri 9am (UTC)", NOW)
    assert lim.until == datetime(2026, 10, 9, 9, 0, tzinfo=UTC)  # past: next week


@pytest.mark.parametrize(
    "abbr,zone",
    [
        ("CEST", "Europe/Berlin"),
        ("CET", "Europe/Berlin"),
        ("PST", "America/Los_Angeles"),
        ("PDT", "America/Los_Angeles"),
        ("EST", "America/New_York"),
        ("EDT", "America/New_York"),
        ("UTC", "UTC"),
        ("GMT", "UTC"),
        ("BST", "Europe/London"),
    ],
)
def test_reset_with_a_zone_abbreviation(abbr, zone):
    tz = ZoneInfo(zone)
    here = NOW.astimezone(tz)
    want = datetime(here.year, here.month, here.day, 23, 0, tzinfo=tz)
    if want <= here:
        want += timedelta(days=1)
    for text in (
        f"Weekly limit ∙ resets 11pm ({abbr})",
        f"Weekly limit ∙ resets 11pm {abbr}",
    ):
        assert parse_limit_text(text, NOW, ZoneInfo("Asia/Tokyo")).until == want


def test_millisecond_epoch():
    lim = parse_limit_text("Claude AI usage limit reached|1790964000000", NOW)
    assert lim.until == datetime(2026, 10, 2, 18, 0, tzinfo=UTC)


def test_a_limit_right_after_a_cooldown_ended_doubles_it(core, config):
    capacity.sync_accounts(core, config.accounts)
    _at(core, NOW)
    first = apply_limit(core, "claude-a", Limit("session", None, "429"))
    assert first == NOW + timedelta(hours=1)
    t = first + timedelta(minutes=30)  # ended 30 minutes ago
    _at(core, t)
    second = apply_limit(core, "claude-a", Limit("session", None, "429"))
    assert second == t + timedelta(hours=2)
    t = second + timedelta(minutes=10)
    _at(core, t)
    third = apply_limit(core, "claude-a", Limit("session", None, "429"))
    assert third == t + timedelta(hours=4)
    t = third + timedelta(minutes=10)
    _at(core, t)
    capped = apply_limit(core, "claude-a", Limit("session", None, "429"))
    assert capped == t + timedelta(hours=5)  # the session maximum
    # More than an hour after it ended: the plain fallback again.
    t = capped + timedelta(hours=2)
    _at(core, t)
    plain = apply_limit(core, "claude-a", Limit("session", None, "429"))
    assert plain == t + timedelta(hours=1)
    # A parsed provider time is never escalated.
    t = plain + timedelta(minutes=10)
    _at(core, t)
    timed = Limit("session", t + timedelta(minutes=20), "5h")
    assert apply_limit(core, "claude-a", timed) == timed.until


async def test_a_429_that_mentions_login_is_a_limit_when_the_probe_says_ok(
    harness, config
):
    core, manager, prober = _with_monitor(
        harness, config, {"claude-a": ProbeResult("ok", "logged in")}
    )
    a = await manager.start_task(core.create_task("A", "app").id)
    assert a.account == "claude-a"
    text = "429 Too Many Requests · Please run /login if you switched plans"
    await manager.failed(a.id, "rate_limit", text)
    assert prober.calls == ["claude-a"]
    body = core.pending_question_for(a.id).body
    assert body["error_kind"] == "rate_limit"
    s = st.get_state(core, "claude-a")
    assert s.usable and s.cooldown_until == st.utc_iso(NOW + timedelta(minutes=30))
    # After the cooldown it is picked again (once its failed run is stopped).
    await manager.stop(a.id)
    capacity.mark_unusable(core, "claude-b")
    assert capacity.pick_account(core, "claude") is None  # still cooling
    _at(core, NOW + timedelta(minutes=31))
    assert capacity.pick_account(core, "claude") == "claude-a"


async def test_login_text_with_a_probe_that_says_ok_is_a_limit(harness, config):
    core, manager, prober = _with_monitor(
        harness, config, {"claude-a": ProbeResult("ok", "logged in")}
    )
    a = await manager.start_task(core.create_task("A", "app").id)
    await manager.failed(
        a.id, "rate_limit", "Your login has expired. Please run /login"
    )
    assert prober.calls == ["claude-a"]
    assert core.pending_question_for(a.id).body["error_kind"] == "rate_limit"
    assert st.get_state(core, "claude-a").usable


async def test_a_429_with_login_text_and_no_monitor_is_a_limit(harness):
    core, manager = _clocked(harness)
    a = await manager.start_task(core.create_task("A", "app").id)
    text = "429 Too Many Requests · Please run /login if you switched plans"
    await manager.failed(a.id, "rate_limit", text)
    assert core.pending_question_for(a.id).body["error_kind"] == "rate_limit"
    assert st.get_state(core, a.account).usable


# M3c integration fixes (ruling): the monitor re-enables a run's login
# failure only when a probe confirmed the logout. Changed deliberately: this
# test used to expect LOGGED_OUT and a re-login recovery from the text alone,
# which loops on a revoked token (the local status check still says "logged
# in", the account is re-enabled, the next run fails the same way).
@pytest.mark.parametrize("probe", ["error", "hang"])
async def test_login_text_when_the_probe_fails_is_auth_and_stays_off(
    harness, config, probe
):
    from switchboard.core.health_monitor import LOGGED_OUT

    async def hang():
        await asyncio.sleep(30)

    results = {
        "claude-a": ProbeResult("error", "garbage") if probe == "error" else hang,
        "claude-b": ProbeResult("ok", "logged in"),
    }
    core, manager, _ = _with_monitor(harness, config, results, cap=0.2)
    a = await manager.start_task(core.create_task("A", "app").id)
    await asyncio.wait_for(
        manager.failed(a.id, "rate_limit", "Your login has expired. Please run /login"),
        timeout=10,
    )
    body = core.pending_question_for(a.id).body
    assert body["error_kind"] == "auth" and "limit" not in body
    s = st.get_state(core, "claude-a")
    assert not s.usable and s.cooldown_until is None
    # The run's switch-off (reason ""), never the monitor's LOGGED_OUT.
    assert st.last_unusable_reason(core, "claude-a") == ""
    # A later probe that says logged in does NOT bring it back, and pumps
    # nothing: a revoked token still reads "logged in" locally.
    pumps = []

    async def pump():
        pumps.append(1)

    manager.health.on_recovered = pump
    await manager.stop(a.id)
    capacity.mark_unusable(core, "claude-b")
    queued = core.create_task("Q", "app", runtime="claude", queued=True)
    results["claude-a"] = ProbeResult("ok", "logged in")
    await manager.health.check()
    assert not st.get_state(core, "claude-a").usable
    assert st.last_unusable_reason(core, "claude-a") != LOGGED_OUT
    assert pumps == []
    assert core.get_task(queued.id).status == "queued"
    # The operator (`account login` / `account enable`) is what brings it back.
    assert "usable" in st.operator_enable(core, "claude-a", logged_out=LOGGED_OUT)
    assert capacity.pick_account(core, "claude") == "claude-a"


async def test_a_probe_confirmed_logout_is_reenabled_by_a_relogin(harness, config):
    from switchboard.core.health_monitor import LOGGED_OUT

    results = {
        "claude-a": ProbeResult("auth", "not logged in"),
        "claude-b": ProbeResult("ok", "logged in"),
    }
    core, manager, _ = _with_monitor(harness, config, results)
    a = await manager.start_task(core.create_task("A", "app").id)
    assert a.account == "claude-a"
    await manager.failed(
        a.id, "rate_limit", "Your login has expired. Please run /login"
    )
    assert core.pending_question_for(a.id).body["error_kind"] == "auth"
    assert st.last_unusable_reason(core, "claude-a") == LOGGED_OUT
    assert not st.get_state(core, "claude-a").usable
    # The operator logs in again; the next probe says ok and re-enables it.
    results["claude-a"] = ProbeResult("ok", "logged in")
    await manager.health.check()
    assert st.get_state(core, "claude-a").usable


async def test_the_probe_in_failed_waits_for_a_running_full_check(harness, config):
    gate = asyncio.Event()

    async def slow_auth():
        await gate.wait()
        return ProbeResult("auth", "not logged in")

    core, manager, prober = _with_monitor(
        harness,
        config,
        {"claude-a": slow_auth, "claude-b": ProbeResult("ok", "logged in")},
        cap=2.0,
    )
    a = await manager.start_task(core.create_task("A", "app").id)
    full = asyncio.create_task(manager.health.check())
    await asyncio.sleep(0.05)  # the full check holds the lock, claude-a pending
    failing = asyncio.create_task(manager.failed(a.id, "rate_limit", "429"))
    await asyncio.sleep(0.05)
    gate.set()
    await asyncio.wait_for(asyncio.gather(full, failing), timeout=10)
    assert sorted(prober.calls) == ["claude-a", "claude-b"]  # probed once
    assert core.pending_question_for(a.id).body["error_kind"] == "auth"


def _questions(core, run_id):
    return core.conn.execute(
        "SELECT COUNT(*) FROM questions WHERE run_id = ?", (run_id,)
    ).fetchone()[0]


async def test_a_stop_during_the_probe_wins(harness, config):
    holder = {}

    async def probe_then_stop():
        await holder["manager"].stop(holder["run"])
        return ProbeResult("ok", "logged in")

    core, manager, _ = _with_monitor(harness, config, {"claude-a": probe_then_stop})
    holder["manager"] = manager
    a = await manager.start_task(core.create_task("A", "app").id)
    holder["run"] = a.id
    await manager.failed(a.id, "rate_limit", "429")
    assert core.get_run(a.id).status == "stopped"
    assert core.pending_question_for(a.id) is None
    assert _questions(core, a.id) == 0


async def test_a_retry_during_the_probe_is_not_failed_again(harness, config):
    holder = {}

    async def probe_while_failed_and_retried():
        m, run_id = holder["manager"], holder["run"]
        await m.failed(run_id, "crash", "boom")  # a second failure report
        q = m.core.pending_question_for(run_id)
        await m.answer(q.id, {"action": "retry"}, via="test")
        return ProbeResult("ok", "logged in")

    core, manager, _ = _with_monitor(
        harness, config, {"claude-a": probe_while_failed_and_retried}
    )
    holder["manager"] = manager
    a = await manager.start_task(core.create_task("A", "app").id)
    holder["run"] = a.id
    await manager.failed(a.id, "rate_limit", "429")
    assert core.get_run(a.id).status == "running"  # the restarted run
    assert core.pending_question_for(a.id) is None
    assert _questions(core, a.id) == 1  # only the crash question


async def test_a_second_failed_during_the_probe_raises_one_question(harness, config):
    holder = {}

    async def probe_while_failed():
        await holder["manager"].failed(holder["run"], "crash", "boom")
        return ProbeResult("ok", "logged in")

    core, manager, _ = _with_monitor(harness, config, {"claude-a": probe_while_failed})
    holder["manager"] = manager
    a = await manager.start_task(core.create_task("A", "app").id)
    holder["run"] = a.id
    await manager.failed(a.id, "rate_limit", "429")
    q = core.pending_question_for(a.id)
    assert q.body["error_kind"] == "crash"
    assert _questions(core, a.id) == 1


async def test_a_standing_cooldown_without_a_kind_is_labelled_other(harness):
    core, manager = _clocked(harness)
    a = await manager.start_task(core.create_task("A", "app").id)
    standing = NOW + timedelta(days=2)
    core.conn.execute(
        "UPDATE accounts SET cooldown_until = ?, cooldown_kind = NULL WHERE alias = ?",
        (st.utc_iso(standing), a.account),
    )
    await manager.failed(a.id, "rate_limit", "5-hour limit reached ∙ resets 7pm (UTC)")
    assert core.pending_question_for(a.id).body["limit"] == {
        "kind": "other",
        "until": st.utc_iso(standing),
    }
