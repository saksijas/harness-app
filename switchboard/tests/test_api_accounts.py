"""M3c Task 10: account health over HTTP (`GET /api/accounts`, "Check now").

Ways it can fail, written down before the code:

1. The payload carries an account's config_dir (a path) or a whole
   fingerprint. Expected: neither; a fingerprint is at most 8 characters.
2. A disabled, logged-out or flagged (duplicate / drift) account reads as
   `usable: true` or status "ready", so the dashboard offers it. Expected:
   `usable` false and the account_status label plus its `fix:` line.
3. The M2b fields change meaning or disappear (the M2b dashboard reads them).
   Expected: alias, provider, max_runs, cooldown_until, usable, active_runs
   intact; new fields only added.
4. "Check now" resets the monitor's schedule instead of probing that
   account, probes every account, or a double click probes twice.
   Expected: `HealthMonitor.check({alias})`, one probe, the schedule
   (`_last`) untouched.
5. "Check now" waits unbounded behind a running full check (up to the
   monitor's cap) or a hung probe. Expected: an answer within CHECK_WAIT;
   `checking: true` while the probe still runs, and the result shows in
   `GET /api/accounts` (and the live stream) when it lands.
6. An unknown alias, an alias no longer in accounts.yaml, or probing off is
   a 500. Expected: 404, 409, 409.
"""

import asyncio
import concurrent.futures as cf
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.core import account_state as st
from switchboard.core import capacity
from switchboard.core.account_state import ProbeResult, UsageWindow
from switchboard.core.health_monitor import HealthMonitor
from switchboard.core.runs import RunManager
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web import api as api_module
from switchboard.web.api import api_router
from tests.test_health_monitor import FakeProber

H = {"Tailscale-User-Login": "me@example.com"}


def client(core, config, health=None):
    capacity.sync_accounts(core, config.accounts)
    app = FastAPI()
    app.include_router(
        api_router(RunManager(core, config, {"claude": FakeRuntime()}), health=health),
        prefix="/api",
    )
    return TestClient(app)


def by_alias(body):
    return {a["alias"]: a for a in body["accounts"]}


def test_accounts_show_health_status_fix_and_no_paths(core, config):
    c = client(core, config)
    st.set_fingerprint(core, "claude-a", "abcdef0123456789")
    st.record_health(core, "claude-a", "ok", "logged in")
    st.set_email(core, "claude-a", "a@example.com")  # account emails
    st.set_disabled(core, "claude-b", True, "operator")
    body = c.get("/api/accounts", headers=H).json()
    a, b = by_alias(body)["claude-a"], by_alias(body)["claude-b"]
    assert (a["email"], b["email"]) == ("a@example.com", None)  # account emails
    assert (a["status"], a["fix"], a["fingerprint"], a["usable"]) == (
        "ready",
        None,
        "abcdef01",
        True,
    )
    assert (a["health"], a["health_detail"]) == ("ok", "logged in") and a["health_at"]
    assert b["status"] == "disabled" and b["disabled"] is True
    assert b["fix"].startswith("switchboard account enable claude-b")
    assert b["usable"] is False  # carry-over: a disabled account is not usable
    text = str(body)
    assert "config_dir" not in text and str(config.accounts[0].config_dir) not in text
    assert "abcdef0123" not in text
    assert {
        "alias",
        "provider",
        "max_runs",
        "cooldown_until",
        "usable",
        "active_runs",
    } <= set(a)


def test_flagged_and_logged_out_accounts_are_not_usable(core, config):
    c = client(core, config)
    st.record_health(core, "claude-a", "duplicate", "same login as claude-b")
    st.set_usable(core, "claude-b", False, "login check: not logged in")
    st.record_health(core, "claude-b", "auth", "not logged in")
    accts = by_alias(c.get("/api/accounts", headers=H).json())
    assert accts["claude-a"]["usable"] is False
    assert accts["claude-a"]["status"] == "duplicate login" and accts["claude-a"]["fix"]
    assert accts["claude-b"]["usable"] is False
    assert accts["claude-b"]["status"] == "needs login"
    assert accts["claude-b"]["fix"].startswith("switchboard account login claude-b")


def test_cooldown_and_usage_are_shown(core, config):
    from datetime import UTC, datetime, timedelta

    c = client(core, config)
    until = datetime.now(UTC) + timedelta(hours=3)
    st.set_typed_cooldown(core, "claude-a", until, "session", "5-hour limit")
    st.record_usage(
        core,
        "claude-a",
        [UsageWindow("session", 97, until), UsageWindow("weekly", None, None)],
    )
    a = by_alias(c.get("/api/accounts", headers=H).json())["claude-a"]
    assert a["cooldown_kind"] == "session" and a["cooldown_reason"] == "5-hour limit"
    assert a["cooldown_until"] and a["status"].startswith("cooling (session)")
    assert a["usable"] is True  # switched on; cooling is shown, not hidden
    assert a["usage"][0]["kind"] == "session" and a["usage"][0]["used_percent"] == 97
    assert a["usage"][0]["resets_at"].endswith("+00:00")
    assert a["usage"][1] == {"kind": "weekly", "used_percent": None, "resets_at": None}
    assert a["usage_at"]


def test_check_now_probes_that_account_only(core, config):
    prober = FakeProber(
        {
            "claude-a": ProbeResult("auth", "not logged in"),
            "claude-b": ProbeResult("ok", "x"),
        }
    )
    monitor = HealthMonitor(core, config.accounts, prober)
    c = client(core, config, monitor)
    r = c.post("/api/accounts/claude-a/check", headers=H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "needs login" and body["checking"] is False
    assert body["usable"] is False
    assert prober.calls == ["claude-a"]
    assert monitor._last is None  # the schedule is not touched


def test_check_now_is_bounded_and_single_flight(core, config, monkeypatch):
    release = asyncio.Event()

    async def slow():
        await release.wait()
        return ProbeResult("ok", "logged in")

    prober = FakeProber({"claude-a": slow, "claude-b": ProbeResult("ok", "x")})
    monitor = HealthMonitor(core, config.accounts, prober, cap=30)
    monkeypatch.setattr(api_module, "CHECK_WAIT", 0.3)
    capacity.sync_accounts(core, config.accounts)
    app = FastAPI()
    app.include_router(
        api_router(RunManager(core, config, {"claude": FakeRuntime()}), health=monitor),
        prefix="/api",
    )
    with TestClient(app) as c:
        start = time.monotonic()
        with cf.ThreadPoolExecutor(2) as pool:
            rs = list(
                pool.map(
                    lambda _: c.post("/api/accounts/claude-a/check", headers=H),
                    range(2),
                )
            )
        assert time.monotonic() - start < 5
        assert all(r.status_code == 200 and r.json()["checking"] is True for r in rs)
        assert prober.calls == ["claude-a"]  # a second click joins the first
        a = by_alias(c.get("/api/accounts", headers=H).json())["claude-a"]
        assert a["checking"] is True
        c.portal.call(release.set)
        for _ in range(100):
            a = by_alias(c.get("/api/accounts", headers=H).json())["claude-a"]
            if not a["checking"]:
                break
            time.sleep(0.02)
        assert (a["checking"], a["health"]) == (False, "ok")


def test_check_unknown_or_unconfigured_alias(core, config):
    prober = FakeProber(
        {"claude-a": ProbeResult("ok", "x"), "claude-b": ProbeResult("ok", "x")}
    )
    monitor = HealthMonitor(core, config.accounts[:1], prober)
    c = client(core, config, monitor)
    assert c.post("/api/accounts/nope/check", headers=H).status_code == 404
    r = c.post("/api/accounts/claude-b/check", headers=H)  # not in the monitor's list
    assert r.status_code == 409 and "accounts.yaml" in r.json()["detail"]
    assert prober.calls == []


def test_check_is_409_when_probing_is_off(core, config):
    r = client(core, config).post("/api/accounts/claude-a/check", headers=H)
    assert r.status_code == 409 and "health checks are off" in r.json()["detail"]


def test_check_is_guarded(core, config):
    c = client(core, config)
    assert c.post("/api/accounts/claude-a/check").status_code == 403
    r = c.post(
        "/api/accounts/claude-a/check",
        headers={**H, "Origin": "https://evil.example"},
    )
    assert r.status_code == 403
