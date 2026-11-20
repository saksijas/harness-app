"""Account health monitor (M3c Task 3).

Failure modes pinned here (written before the code):
- one hung probe delays another account's result, or the whole check;
- the same login under two aliases: both look healthy and double-spend one
  quota (must be `duplicate`, excluded from selection, with a `fix:` line);
- an alias silently re-logged into another account: the new login replaces
  the baseline (must be `drift`, baseline kept, excluded, `fix:` line);
- a flaky probe (`error`) marks an account unusable, or clears a duplicate /
  drift flag and so lets the account be picked again;
- a re-login does not bring back an account the probe found logged out, or
  brings back one the operator disabled;
- an account that recovers leaves the tasks queued behind it waiting until
  something else pumps the queue;
- the operator notice fires on every check instead of once per transition,
  or a failing notice breaks the check;
- an unchanged result writes an event on every tick (event log flood);
- an alias renamed in accounts.yaml (old row still holds the fingerprint)
  makes the new alias a duplicate forever;
- the tick probes on every call, or two ticks probe at once.
"""

import asyncio
import logging
import time
from datetime import timedelta

from switchboard.core import account_state as st
from switchboard.core import capacity
from switchboard.core.account_state import ProbeResult
from switchboard.core.health_monitor import HealthMonitor


class FakeProber:
    """Stands in for AccountProber: the provider CLIs are the external boundary."""

    timeout = 1.0

    def __init__(self, results):
        self.results, self.calls = results, []

    async def probe(self, account):
        self.calls.append(account.alias)
        r = self.results[account.alias]
        if callable(r):
            r = await r()
        return r


def ok(fp=None):
    return ProbeResult("ok", "logged in", fingerprint=fp)


def monitor(core, config, results, notes=None, **kw):
    async def notify(text):
        notes.append(text)

    capacity.sync_accounts(core, config.accounts)
    prober = FakeProber(results)
    m = HealthMonitor(
        core,
        config.accounts,
        prober,
        notify=notify if notes is not None else None,
        **kw,
    )
    return m, prober


def health_events(core):
    return core.conn.execute(
        "SELECT COUNT(*) FROM events WHERE kind = 'account.health'"
    ).fetchone()[0]


async def test_first_probe_sets_baseline_and_ok(core, config):
    m, _ = monitor(core, config, {"claude-a": ok("a" * 16), "claude-b": ok("b" * 16)})
    await m.check()
    a = st.get_state(core, "claude-a")
    assert (a.health, a.fingerprint, a.drift_fingerprint) == ("ok", "a" * 16, None)


# Account emails. Ways the shown email could be wrong, written first:
# 1. a probe that carries no email (an older CLI, a flaky reply) wipes the one
#    known (kept);
# 2. a logged-out account loses its email, so the operator cannot tell which
#    login to renew (kept);
# 3. a re-login to another account keeps showing the old email (replaced, even
#    when the new login is then flagged a duplicate: that is how the operator
#    sees which login it copies).
async def test_the_logins_email_is_kept_and_follows_a_relogin(core, config):
    def ok_as(fp, email):
        return ProbeResult("ok", "logged in", fingerprint=fp, email=email)

    results = {"claude-a": ok_as("a" * 16, "a@example.com"), "claude-b": ok("b" * 16)}
    m, prober = monitor(core, config, results)
    await m.check()
    assert st.email_of(core, "claude-a") == "a@example.com"
    assert st.email_of(core, "claude-b") is None
    prober.results["claude-a"] = ok("a" * 16)  # 1. no email on this reply
    await m.check()
    assert st.email_of(core, "claude-a") == "a@example.com"
    prober.results["claude-a"] = ProbeResult("auth", "not logged in")  # 2.
    await m.check()
    assert st.email_of(core, "claude-a") == "a@example.com"
    prober.results["claude-a"] = ok_as("b" * 16, "b@example.com")  # 3. b's login
    await m.check()
    assert st.get_state(core, "claude-a").health == "duplicate"
    assert st.email_of(core, "claude-a") == "b@example.com"


async def test_same_login_under_two_aliases_is_a_duplicate_once(core, config):
    notes = []
    m, _ = monitor(
        core, config, {"claude-a": ok("f" * 16), "claude-b": ok("f" * 16)}, notes
    )
    await m.check()
    await m.check()
    a, b = st.get_state(core, "claude-a"), st.get_state(core, "claude-b")
    assert (a.health, b.health) == ("ok", "duplicate")
    assert "claude-a" in b.health_detail and "fix:" in b.health_detail
    assert b.fingerprint is None  # a duplicate never becomes a baseline
    assert len(notes) == 1 and "claude-b" in notes[0] and "fix:" in notes[0]
    # Excluded from selection: only the first holder is pickable.
    assert capacity.pick_account(core, "claude", ["claude-b"]) == "claude-a"


async def test_drift_keeps_the_baseline_and_notifies_once(core, config):
    notes = []
    results = {"claude-a": ok("a" * 16), "claude-b": ok("b" * 16)}
    m, _ = monitor(core, config, results, notes)
    await m.check()
    results["claude-a"] = ok("c" * 16)
    await m.check()
    await m.check()
    a = st.get_state(core, "claude-a")
    assert (a.health, a.fingerprint, a.drift_fingerprint) == (
        "drift",
        "a" * 16,
        "c" * 16,
    )
    assert "fix:" in a.health_detail
    assert len(notes) == 1 and "claude-a" in notes[0] and "fix:" in notes[0]
    assert capacity.pick_account(core, "claude", ["claude-a"]) == "claude-b"


async def test_drift_back_to_the_baseline_clears_the_flag(core, config):
    results = {"claude-a": ok("a" * 16), "claude-b": ok("b" * 16)}
    m, _ = monitor(core, config, results)
    await m.check()
    results["claude-a"] = ok("c" * 16)
    await m.check()
    results["claude-a"] = ok("a" * 16)  # the operator logged the right one back in
    await m.check()
    a = st.get_state(core, "claude-a")
    assert (a.health, a.fingerprint, a.drift_fingerprint) == ("ok", "a" * 16, None)
    assert capacity.pick_account(core, "claude", ["claude-a"]) == "claude-a"


async def test_a_flaky_probe_does_not_clear_a_duplicate_or_drift(core, config):
    results = {"claude-a": ok("f" * 16), "claude-b": ok("f" * 16)}
    m, _ = monitor(core, config, results)
    await m.check()
    results["claude-b"] = ProbeResult("error", "timed out")
    await m.check()
    b = st.get_state(core, "claude-b")
    assert b.health == "duplicate"
    assert capacity.pick_account(core, "claude", ["claude-b"]) == "claude-a"


async def test_auth_marks_unusable_error_does_not_and_relogin_recovers(core, config):
    notes = []
    results = {
        "claude-a": ProbeResult("auth", "not logged in"),
        "claude-b": ProbeResult("error", "timed out"),
    }
    m, _ = monitor(core, config, results, notes)
    await m.check()
    await m.check()
    assert st.get_state(core, "claude-a").usable is False
    b = st.get_state(core, "claude-b")
    assert (b.usable, b.health) == (True, "error")
    assert len(notes) == 1 and "claude-a" in notes[0] and "fix:" in notes[0]
    # A flaky probe in between does not lose the "logged out by the probe" mark.
    results["claude-a"] = ProbeResult("error", "timed out")
    await m.check()
    results["claude-a"] = ok("a" * 16)
    await m.check()
    a = st.get_state(core, "claude-a")
    assert (a.usable, a.health) == (True, "ok")


async def test_an_ok_probe_does_not_reenable_an_account_a_run_disabled(core, config):
    """A run that failed with `auth` marks the account unusable; a local
    `claude auth status` may still say logged in, so only the operator (or a
    probe that saw the logout itself) brings it back."""
    m, _ = monitor(core, config, {"claude-a": ok("a" * 16), "claude-b": ok()})
    capacity.mark_unusable(core, "claude-a")
    await m.check()
    assert st.get_state(core, "claude-a").usable is False


async def test_relogin_does_not_override_an_operator_disable(core, config):
    results = {"claude-a": ProbeResult("auth", "x"), "claude-b": ok()}
    m, _ = monitor(core, config, results)
    await m.check()
    st.set_disabled(core, "claude-a", True)
    results["claude-a"] = ok("a" * 16)
    await m.check()
    a = st.get_state(core, "claude-a")
    assert a.disabled is True and a.usable is True  # selection still refuses it
    assert capacity.pick_account(core, "claude", ["claude-a"]) == "claude-b"


async def test_hung_probe_does_not_delay_the_other(core, config):
    async def hang():
        await asyncio.sleep(30)

    m, _ = monitor(core, config, {"claude-a": hang, "claude-b": ok("b" * 16)}, cap=0.5)
    start = time.monotonic()
    task = asyncio.create_task(m.check())
    await asyncio.sleep(0.2)
    # Recorded while claude-a is still hanging.
    assert st.get_state(core, "claude-b").health == "ok"
    await task
    assert time.monotonic() - start < 3
    a = st.get_state(core, "claude-a")
    assert (a.health, a.usable) == ("error", True)


async def test_a_crashing_prober_is_an_error_not_a_crash(core, config):
    async def boom():
        raise RuntimeError("token sk-secret in a traceback")

    m, _ = monitor(core, config, {"claude-a": boom, "claude-b": ok()})
    await m.check()
    a = st.get_state(core, "claude-a")
    assert a.health == "error" and "sk-secret" not in (a.health_detail or "")
    assert st.get_state(core, "claude-b").health == "ok"


async def test_repeated_identical_result_writes_no_event(core, config):
    m, _ = monitor(core, config, {"claude-a": ok(), "claude-b": ok()})
    await m.check()
    n = health_events(core)
    first_at = st.get_state(core, "claude-a").health_at
    later = core.clock() + timedelta(minutes=5)
    core.clock = lambda: later
    await m.check()
    assert health_events(core) == n
    assert st.get_state(core, "claude-a").health_at != first_at  # time moves


async def test_a_failing_notice_does_not_break_the_check(core, config):
    async def notify(_text):
        raise RuntimeError("telegram down")

    capacity.sync_accounts(core, config.accounts)
    m = HealthMonitor(
        core,
        config.accounts,
        FakeProber({"claude-a": ProbeResult("auth", "x"), "claude-b": ok()}),
        notify=notify,
    )
    await m.check()
    assert st.get_state(core, "claude-b").health == "ok"


async def test_a_renamed_alias_is_not_a_duplicate_of_its_old_row(core, config):
    capacity.sync_accounts(core, config.accounts)
    st.set_fingerprint(core, "claude-b", "f" * 16)
    renamed = [config.accounts[0]]  # claude-b dropped from accounts.yaml
    capacity.sync_accounts(core, renamed)
    m = HealthMonitor(core, renamed, FakeProber({"claude-a": ok("f" * 16)}))
    await m.check()
    assert st.get_state(core, "claude-a").health == "ok"


async def test_tick_runs_only_when_due(core, config):
    now = [core.clock()]
    core.clock = lambda: now[0]
    m, prober = monitor(
        core,
        config,
        {"claude-a": ok(), "claude-b": ok()},
        interval=timedelta(minutes=30),
    )
    await m.tick()
    await m.tick()
    assert len(prober.calls) == 2  # one check, two accounts
    now[0] += timedelta(minutes=31)
    await m.tick()
    assert len(prober.calls) == 4


async def test_a_second_tick_during_a_check_returns_at_once(core, config):
    gate = asyncio.Event()

    async def slow():
        await gate.wait()
        return ok()

    m, prober = monitor(core, config, {"claude-a": slow, "claude-b": ok()})
    first = asyncio.create_task(m.tick())
    await asyncio.sleep(0.05)
    await asyncio.wait_for(m.tick(), 1)  # does not wait for the first
    gate.set()
    await first
    assert sorted(prober.calls) == ["claude-a", "claude-b"]


async def test_check_one_alias_only(core, config):
    m, prober = monitor(core, config, {"claude-a": ok(), "claude-b": ok()})
    await m.check({"claude-b"})
    assert prober.calls == ["claude-b"]


async def test_a_recovered_account_starts_the_task_queued_behind_it(harness, config):
    core, manager = harness.core, harness.manager
    results = {
        "claude-a": ProbeResult("auth", "not logged in"),
        "claude-b": ProbeResult("auth", "not logged in"),
    }
    m = HealthMonitor(
        core, config.accounts, FakeProber(results), on_recovered=manager.pump_queue
    )
    await m.check()
    task = core.create_task("T", "app")
    assert await manager.start_task(task.id) is None  # queued: no usable account
    assert core.get_task(task.id).status == "queued"
    results["claude-b"] = ok("b" * 16)
    await m.check()
    runs = core.list_runs(task_id=task.id)
    assert [(r.account, r.status) for r in runs] == [("claude-b", "running")]


# --- Task 3 review fixes ------------------------------------------------------
# Failure modes (written before the code):
# - an `ok` probe without a fingerprint (a Codex reply with no stable id, a
#   Claude `.claude.json` that cannot be read) clears a duplicate / drift
#   flag and pumps the queue onto an unverified login;
# - the Codex fingerprint switches source on a flaky `account/rateLimits/read`
#   tick, so the same login flags a false drift and sends a notice;
# - a baseline stored in the old Codex form flags drift after the upgrade;
# - probes alternating auth / error send the "needs a new login" notice on
#   every auth tick;
# - after `account enable` and a run that fails with auth (reason ""), the
#   auth probe leaves the reason "" and a later re-login never re-enables;
# - an account dropped from and re-added to accounts.yaml comes back without
#   `account enable` because the auth probe replaced "not in config".
#   (Fix accounts-live reverses this one: putting the alias back is what
#   brings it back; its login is still judged by the probe.)


def counting_pump():
    calls = []

    async def pump():
        calls.append(1)

    return calls, pump


async def test_ok_without_fingerprint_keeps_a_duplicate_flag(core, config, caplog):
    calls, pump = counting_pump()
    results = {"claude-a": ok("f" * 16), "claude-b": ok("f" * 16)}
    m, _ = monitor(core, config, results, on_recovered=pump)
    await m.check()
    assert st.get_state(core, "claude-b").health == "duplicate"
    before = st.get_state(core, "claude-b").health_at
    later = core.clock() + timedelta(minutes=5)
    core.clock = lambda: later
    results["claude-b"] = ok(None)
    await m.check()
    b = st.get_state(core, "claude-b")
    assert b.health == "duplicate" and "claude-a" in b.health_detail
    assert b.health_at != before  # the probe was seen
    assert capacity.pick_account(core, "claude", ["claude-b"]) == "claude-a"
    assert calls == []  # not recovered, no pump
    # M3c integration fixes: an exhausted window still sets the cooldown
    # (the limit is read at the core's clock; no error on the tick).
    reset = later + timedelta(hours=2)
    results["claude-b"] = ProbeResult(
        "ok", "logged in", windows=(st.UsageWindow("session", 100, reset),)
    )
    caplog.set_level(logging.ERROR)
    await m.check()
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    b = st.get_state(core, "claude-b")
    assert b.health == "duplicate"
    assert b.cooldown_until == st.utc_iso(reset)
    assert calls == []


async def test_ok_without_fingerprint_keeps_a_drift_flag(core, config, caplog):
    calls, pump = counting_pump()
    results = {"claude-a": ok("a" * 16), "claude-b": ok("b" * 16)}
    m, _ = monitor(core, config, results, on_recovered=pump)
    await m.check()
    results["claude-a"] = ok("c" * 16)
    await m.check()
    results["claude-a"] = ProbeResult(
        "ok",
        "logged in",
        windows=(st.UsageWindow("session", 30, None),),
    )
    await m.check()
    a = st.get_state(core, "claude-a")
    assert (a.health, a.fingerprint, a.drift_fingerprint) == (
        "drift",
        "a" * 16,
        "c" * 16,
    )
    assert [w.used_percent for w in a.usage] == [30]  # usage still recorded
    assert capacity.pick_account(core, "claude", ["claude-a"]) == "claude-b"
    assert calls == []
    # M3c integration fixes: an exhausted window still sets the cooldown.
    reset = core.clock() + timedelta(hours=2)
    results["claude-a"] = ProbeResult(
        "ok", "logged in", windows=(st.UsageWindow("session", 100, reset),)
    )
    caplog.set_level(logging.ERROR)
    await m.check()
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    a = st.get_state(core, "claude-a")
    assert a.health == "drift" and a.cooldown_until == st.utc_iso(reset)
    assert calls == []


async def test_alternating_auth_and_error_notifies_once(core, config):
    notes = []
    results = {"claude-a": ProbeResult("auth", "not logged in"), "claude-b": ok()}
    m, _ = monitor(core, config, results, notes)
    for status in ("auth", "error", "auth", "error", "auth"):
        results["claude-a"] = ProbeResult(status, "x")
        await m.check()
    assert len(notes) == 1
    a = st.get_state(core, "claude-a")
    assert (a.usable, a.health) == (False, "auth")


async def test_auth_probe_after_enable_and_run_auth_failure_rearms_relogin(
    core, config
):
    results = {"claude-a": ProbeResult("auth", "not logged in"), "claude-b": ok()}
    m, _ = monitor(core, config, results)
    await m.check()
    capacity.enable_account(core, "claude-a")  # the operator, health still auth
    capacity.mark_unusable(core, "claude-a")  # a run failed with auth (reason "")
    await m.check()  # the probe sees the logout itself
    from switchboard.core.health_monitor import LOGGED_OUT

    assert st.last_unusable_reason(core, "claude-a") == LOGGED_OUT
    results["claude-a"] = ok("a" * 16)
    await m.check()
    assert st.get_state(core, "claude-a").usable is True


async def test_readded_alias_is_back_but_its_login_is_still_judged(core, config):
    # Fix accounts-live: was test_auth_probe_keeps_not_in_config_so_readding_
    # needs_enable. Re-adding the alias now undoes the sync's own switch-off;
    # a logout is still a logout until a verified login.
    from switchboard.core.health_monitor import LOGGED_OUT

    capacity.sync_accounts(core, config.accounts)
    capacity.sync_accounts(core, [config.accounts[1]])  # claude-a dropped
    assert st.last_unusable_reason(core, "claude-a") == "not in config"
    results = {"claude-a": ProbeResult("auth", "not logged in"), "claude-b": ok()}
    m, _ = monitor(core, config, results)  # re-added (sync_accounts with both)
    assert st.get_state(core, "claude-a").usable is True
    await m.check()
    assert st.last_unusable_reason(core, "claude-a") == LOGGED_OUT
    assert st.get_state(core, "claude-a").usable is False
    results["claude-a"] = ok("a" * 16)
    await m.check()
    assert st.get_state(core, "claude-a").usable is True  # the login verified


# --- Codex fingerprint source (real prober, fake app-server) -----------------


def codex_setup(core, config, tmp_path, script, notes):
    from switchboard.config import AccountConfig
    from switchboard.core.account_health import AccountProber
    from tests.fakes.fake_codex import FakeCodex

    fake = FakeCodex(tmp_path, script)
    accounts = [
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "xa")
    ]
    capacity.sync_accounts(core, accounts)
    prober = AccountProber(
        config,
        timeout=5,
        codex_command=fake.command,
        codex_env_for=lambda d: {**fake.env, "CODEX_HOME": str(d)},
    )

    async def notify(text):
        notes.append(text)

    return fake, HealthMonitor(core, accounts, prober, notify=notify)


CODEX_ACCOUNT = {
    "account": {"type": "chatgpt", "email": "me@example.com", "planType": "pro"},
    "requiresOpenaiAuth": True,
}


async def test_codex_flaky_rate_limits_tick_is_not_drift(core, config, tmp_path):
    import json

    notes = []
    good = {
        "account": CODEX_ACCOUNT,
        "rate_limits": {"accountId": "acc-1", "rateLimits": {}},
    }
    fake, m = codex_setup(core, config, tmp_path, good, notes)
    await m.check()
    first = st.get_state(core, "codex-a")
    assert (first.health, first.fingerprint is not None) == ("ok", True)
    fake.script_path.write_text(
        json.dumps({"account": CODEX_ACCOUNT, "rate_limits_error": "network"})
    )
    await m.check()
    fake.script_path.write_text(json.dumps(good))
    await m.check()
    a = st.get_state(core, "codex-a")
    assert (a.health, a.fingerprint, a.drift_fingerprint) == (
        "ok",
        first.fingerprint,
        None,
    )
    assert notes == []


async def test_codex_old_form_baseline_is_rebaselined_silently(core, config, tmp_path):
    """A baseline stored by the old derivation (accountId from
    rateLimits/read) is moved to the new one once, without a drift flag or a
    notice, when it matches the old derivation of the same reply."""
    from switchboard.core.account_health import fingerprint_of

    notes = []
    good = {
        "account": CODEX_ACCOUNT,
        "rate_limits": {"accountId": "acc-1", "rateLimits": {}},
    }
    _, m = codex_setup(core, config, tmp_path, good, notes)
    st.set_fingerprint(core, "codex-a", fingerprint_of("acc-1"))
    await m.check()
    a = st.get_state(core, "codex-a")
    assert (a.health, a.fingerprint, a.drift_fingerprint) == (
        "ok",
        fingerprint_of("me@example.com"),
        None,
    )
    assert notes == []


async def test_codex_false_drift_from_the_old_form_heals(core, config, tmp_path):
    """The old bug's state: baseline in the accountId form, the email form
    pending as drift (a flaky tick). The next good probe heals it."""
    from switchboard.core.account_health import fingerprint_of

    calls, pump = counting_pump()
    notes = []
    good = {
        "account": CODEX_ACCOUNT,
        "rate_limits": {"accountId": "acc-1", "rateLimits": {}},
    }
    _, m = codex_setup(core, config, tmp_path, good, notes)
    m.on_recovered = pump
    st.set_fingerprint(core, "codex-a", fingerprint_of("acc-1"))
    st.set_fingerprint(core, "codex-a", fingerprint_of("me@example.com"), drift=True)
    st.record_health(core, "codex-a", "drift", "the login changed")
    await m.check()
    a = st.get_state(core, "codex-a")
    assert (a.health, a.fingerprint, a.drift_fingerprint) == (
        "ok",
        fingerprint_of("me@example.com"),
        None,
    )
    assert notes == [] and calls == [1]


async def test_codex_old_form_baseline_of_another_login_is_still_drift(
    core, config, tmp_path
):
    from switchboard.core.account_health import fingerprint_of

    notes = []
    good = {
        "account": CODEX_ACCOUNT,
        "rate_limits": {"accountId": "acc-1", "rateLimits": {}},
    }
    _, m = codex_setup(core, config, tmp_path, good, notes)
    st.set_fingerprint(core, "codex-a", fingerprint_of("acc-OTHER"))
    await m.check()
    a = st.get_state(core, "codex-a")
    assert (a.health, a.fingerprint) == ("drift", fingerprint_of("acc-OTHER"))
    assert len(notes) == 1


async def test_duplicate_matches_another_aliases_old_form_baseline(core, config):
    m, _ = monitor(
        core,
        config,
        {
            "claude-a": ProbeResult("error", "x"),
            "claude-b": ProbeResult(
                "ok", "logged in", fingerprint="b" * 16, legacy_fingerprint="a" * 16
            ),
        },
    )
    st.set_fingerprint(core, "claude-a", "a" * 16)  # stored in the old form
    await m.check()
    b = st.get_state(core, "claude-b")
    assert (b.health, b.fingerprint) == ("duplicate", None)


# --- M3c integration fixes: result_for joins an in-flight probe -------------
# Failure modes (written before the code):
# - `result_for` queues behind a single-alias check holding the lock ("Check
#   now") and, with its own probe after it, exceeds the caller's `cap + 5`;
# - it probes the same account twice (the check's probe, then its own);
# - a probe for another alias holding the lock delays it the same way;
# - a full check started while `result_for` probes the alias probes it again;
# - a cancelled check leaves a joiner raising CancelledError (it must fall
#   back to "no result").


def slow(result, seconds):
    async def run():
        await asyncio.sleep(seconds)
        return result

    return run


async def test_result_for_joins_a_single_alias_check_in_flight(core, config):
    cap = 1.0
    results = {"claude-a": slow(ProbeResult("auth", "x"), 0.7), "claude-b": ok()}
    m, prober = monitor(core, config, results, cap=cap)
    check = asyncio.create_task(m.check({"claude-a"}))
    await asyncio.sleep(0.05)
    start = time.monotonic()
    r = await asyncio.wait_for(m.result_for("claude-a"), cap)
    assert time.monotonic() - start < cap
    assert r is not None and r.status == "auth"
    await check
    assert prober.calls == ["claude-a"]  # probed once


async def test_result_for_does_not_queue_behind_another_aliases_check(core, config):
    cap = 1.0
    results = {"claude-a": ok(), "claude-b": slow(ok(), 0.7)}
    m, prober = monitor(core, config, results, cap=cap)
    check = asyncio.create_task(m.check({"claude-b"}))
    await asyncio.sleep(0.05)
    start = time.monotonic()
    r = await asyncio.wait_for(m.result_for("claude-a"), cap)
    assert time.monotonic() - start < 0.5
    assert r is not None and r.status == "ok"
    await check
    assert sorted(prober.calls) == ["claude-a", "claude-b"]


async def test_a_full_check_joins_the_probe_result_for_started(core, config):
    results = {"claude-a": slow(ok("a" * 16), 0.3), "claude-b": ok("b" * 16)}
    m, prober = monitor(core, config, results, cap=2.0)
    single = asyncio.create_task(m.result_for("claude-a"))
    await asyncio.sleep(0.05)
    out = await m.check()
    assert (await single).status == "ok"
    assert set(out) == {"claude-a", "claude-b"}
    assert sorted(prober.calls) == ["claude-a", "claude-b"]  # claude-a once


async def test_a_cancelled_check_lets_a_joiner_fall_back(core, config):
    results = {"claude-a": slow(ok(), 5), "claude-b": ok()}
    m, _ = monitor(core, config, results, cap=10.0)
    check = asyncio.create_task(m.check({"claude-a"}))
    await asyncio.sleep(0.05)
    joiner = asyncio.create_task(m.result_for("claude-a"))
    await asyncio.sleep(0.05)
    check.cancel()
    assert await asyncio.wait_for(joiner, 1) is None


async def test_result_for_an_unknown_alias_is_none(core, config):
    m, prober = monitor(core, config, {"claude-a": ok(), "claude-b": ok()})
    assert await m.result_for("nope") is None
    assert prober.calls == []


# --- M3c final fixes: a login check without a fingerprint after a logout ------
# Failure modes (written before the code):
# - drift -> auth -> ok(no fingerprint): the auth probe overwrote `drift`, the
#   fingerprint-less ok re-enabled the account, and the unverified (drifted)
#   login is picked again;
# - duplicate -> auth -> ok(no fingerprint): the same, double-spending a quota
#   (with or without a baseline of its own);
# - a baseline account logged out and back in with a check that cannot read
#   the account id: re-enabled on a login nobody verified;
# - the guard also blocks a later probe that does carry the fingerprint.


async def _logout_then_unverified_ok(m, results, alias):
    results[alias] = ProbeResult("auth", "not logged in")
    await m.check({alias})
    results[alias] = ok(None)
    await m.check({alias})


async def test_drift_then_auth_then_ok_without_fingerprint_stays_unpickable(
    core, config
):
    calls, pump = counting_pump()
    results = {"claude-a": ok("a" * 16), "claude-b": ok("b" * 16)}
    m, _ = monitor(core, config, results, on_recovered=pump)
    await m.check()
    results["claude-a"] = ok("c" * 16)
    await m.check({"claude-a"})
    assert st.get_state(core, "claude-a").health == "drift"
    await _logout_then_unverified_ok(m, results, "claude-a")
    a = st.get_state(core, "claude-a")
    assert a.health != "ok" and a.usable is False
    assert (a.fingerprint, a.drift_fingerprint) == ("a" * 16, "c" * 16)
    assert capacity.pick_account(core, "claude", ["claude-a"]) == "claude-b"
    assert calls == []


async def test_duplicate_then_auth_then_ok_without_fingerprint_stays_unpickable(
    core, config
):
    calls, pump = counting_pump()
    results = {"claude-a": ok("a" * 16), "claude-b": ok("b" * 16)}
    m, _ = monitor(core, config, results, on_recovered=pump)
    await m.check()
    results["claude-a"] = ok("b" * 16)  # claude-a now holds claude-b's login
    await m.check({"claude-a"})
    assert st.get_state(core, "claude-a").health == "duplicate"
    await _logout_then_unverified_ok(m, results, "claude-a")
    a = st.get_state(core, "claude-a")
    assert a.health != "ok" and a.usable is False
    assert capacity.pick_account(core, "claude", ["claude-a"]) == "claude-b"
    assert calls == []


async def test_fresh_duplicate_without_baseline_keeps_its_flag_through_a_logout(
    core, config
):
    results = {"claude-a": ok("f" * 16), "claude-b": ok("f" * 16)}
    m, _ = monitor(core, config, results)
    await m.check()
    b = st.get_state(core, "claude-b")
    assert (b.health, b.fingerprint) == ("duplicate", None)
    await _logout_then_unverified_ok(m, results, "claude-b")
    b = st.get_state(core, "claude-b")
    assert b.health != "ok" and b.usable is False
    assert capacity.pick_account(core, "claude", ["claude-b"]) == "claude-a"


async def test_baseline_relogin_needs_the_fingerprint_to_come_back(core, config):
    calls, pump = counting_pump()
    results = {"claude-a": ok("a" * 16), "claude-b": ok("b" * 16)}
    m, _ = monitor(core, config, results, on_recovered=pump)
    await m.check()
    await _logout_then_unverified_ok(m, results, "claude-a")
    a = st.get_state(core, "claude-a")
    assert (a.health, a.usable) == ("auth", False)
    assert "login not verified" in a.health_detail
    assert capacity.pick_account(core, "claude", ["claude-a"]) == "claude-b"
    # Limits from that probe still apply.
    reset = core.clock() + timedelta(hours=2)
    results["claude-a"] = ProbeResult(
        "ok", "logged in", windows=(st.UsageWindow("session", 100, reset),)
    )
    await m.check({"claude-a"})
    a = st.get_state(core, "claude-a")
    assert a.cooldown_until == st.utc_iso(reset) and a.usable is False
    # The fingerprint verifies the login: back, and the queue is pumped.
    results["claude-a"] = ok("a" * 16)
    await m.check({"claude-a"})
    a = st.get_state(core, "claude-a")
    assert (a.health, a.usable) == ("ok", True)
    assert calls == [1]
