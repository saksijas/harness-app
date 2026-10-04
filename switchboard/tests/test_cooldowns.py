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
    lim = limit_from_probe(_probe(sess, week))
    assert (lim.kind, lim.until) == ("session", sess.resets_at)


def test_both_exhausted_later_reset_wins_and_is_weekly():
    sess = UsageWindow("session", 100, NOW + timedelta(hours=2))
    week = UsageWindow("weekly", 100, NOW + timedelta(days=3))
    lim = limit_from_probe(_probe(sess, week))
    assert (lim.kind, lim.until) == ("weekly", week.resets_at)
    lim = limit_from_probe(_probe(week, sess))  # order does not matter
    assert (lim.kind, lim.until) == ("weekly", week.resets_at)


def test_exhausted_weekly_without_a_reset_time_outranks_a_timed_session():
    sess = UsageWindow("session", 100, NOW + timedelta(hours=2))
    week = UsageWindow("weekly", 100, None)
    lim = limit_from_probe(_probe(sess, week))
    assert resolve_until(lim, NOW) == NOW + timedelta(days=7)


def test_probe_without_an_exhausted_window_is_not_a_limit():
    assert limit_from_probe(_probe(UsageWindow("weekly", 99, NOW))) is None
    assert limit_from_probe(_probe()) is None
    assert limit_from_probe(ProbeResult("auth", "not logged in")) is None
    errored = ProbeResult("error", "timed out", limit_reached=True)
    assert limit_from_probe(errored) is None


def test_reached_flag_without_windows_is_other():
    assert limit_from_probe(_probe(reached=True)) == Limit(
        "other", None, "provider reports the limit is reached"
    )


# --- extend-only writes --------------------------------------------------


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
    assert core.pending_question_for(run.id).body["limit"]["kind"] == "weekly"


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
