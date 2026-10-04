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
