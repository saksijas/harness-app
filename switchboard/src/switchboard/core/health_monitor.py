"""Run account probes at startup and on the tick; apply the results to Core (M3c).

Every probe runs concurrently under its own cap, and each result is applied
as soon as it arrives, so one hung or slow account never delays another's
record. A probe result is applied with these rules:

- `auth` (a definite "not logged in"): health `auth`, the account is made
  unusable with the reason LOGGED_OUT (also over a run's auth switch-off,
  whose reason is empty; never over "not in config", which needs `account
  enable`), and the operator hears it once per transition.
- `error` (timeout, garbage, missing binary, crash): health `error` only. It
  never changes `usable` and never replaces `auth`, `duplicate` or `drift`,
  so a flaky probe neither drains capacity, un-flags a login, nor repeats
  the login notice when probes alternate auth / error.
- `ok` without a fingerprint on a `duplicate` / `drift` account: the flag is
  kept (nothing to verify the login against); only `health_at`, usage and a
  limit cooldown are recorded, and the queue is not pumped.
- `ok` with a fingerprint: another configured account of the same provider
  whose baseline is that fingerprint (or the reply's legacy one) makes this
  one `duplicate` (the baseline holder wins; it never becomes a baseline
  itself). Else no baseline, or a baseline equal to `legacy_fingerprint`
  (the old Codex derivation of the same reply): it becomes the baseline,
  silently. Else a different one: `drift` (baseline kept, the new value in
  `drift_fingerprint`). Else it matches: `ok`, and a pending drift value is
  cleared. `duplicate` and `drift` are excluded from selection
  (`capacity.FLAGGED_HEALTH`) until fixed, and the operator hears it once.
- `ok` without a fingerprint on an account that has one to verify against
  (a baseline, a pending drift, or a duplicate / drift verdict that a later
  `auth` replaced; `needs_fingerprint`), M3c final fixes: never recorded as
  `ok` over `auth` (health stays `auth`, detail LOGIN_NOT_VERIFIED) and
  never re-enables; only `health_at`, usage and a limit cooldown are
  recorded. `account login` follows the same rule.
- `ok` re-enables an account only when a probe confirmed its logout (the
  reason is LOGGED_OUT): the re-login is the verification. That is the one
  rule (M3c integration fixes). A run's login failure decided without a
  probe saying `auth` (an `auth` run failure, or a rate limit whose text
  reads as a logout while the probe errored or hung) is a run switch-off
  (reason ""), and an `ok` probe alone never re-enables it, because a local
  status check still says "logged in" on a revoked token; it stays off
  until the operator acts (`account login` / enable) or a later probe sees
  the logout itself. An operator `disabled` flag is never touched.

When an account becomes pickable again, `on_recovered` (the run manager's
queue pump) runs, so tasks queued behind it start without the operator.
"""

import asyncio
import logging
import shlex  # M3c Task 6 fixes
from collections.abc import Awaitable, Callable, Collection, Sequence
from datetime import datetime, timedelta
from typing import Any, Protocol

from switchboard.config import AccountConfig
from switchboard.core import account_state as st
from switchboard.core import cooldowns
from switchboard.core.account_state import ProbeResult
from switchboard.core.capacity import FLAGGED_HEALTH
from switchboard.core.service import Core

log = logging.getLogger(__name__)

LOGGED_OUT = "login check: not logged in"
DEFAULT_INTERVAL = timedelta(minutes=30)


class Prober(Protocol):
    timeout: float

    async def probe(self, account: AccountConfig) -> ProbeResult: ...


# M3c Task 6 fixes: `--config <dir>` when known, so the line runs as written.
def _config_flag(config_hint: str | None) -> str:
    return f" --config {shlex.quote(config_hint)}" if config_hint else ""


def _login_fix(alias: str, config_hint: str | None = None) -> str:
    return f"fix: switchboard account login {alias}{_config_flag(config_hint)}"


# M3c final fixes
LOGIN_NOT_VERIFIED = (
    "login not verified: the check returned no account id to compare with "
    "the verified login"
)


def needs_fingerprint(core: Core, s: st.AccountState) -> bool:
    """Whether a login check of `s` must carry a fingerprint before the
    account is trusted again: it has a baseline or a pending drift, or it
    is (or was, before a logout replaced the health) flagged duplicate /
    drift."""
    return (
        s.fingerprint is not None
        or s.drift_fingerprint is not None
        or s.health in FLAGGED_HEALTH
        or st.pending_flag(core, s.alias) is not None
    )


# end M3c final fixes


# Fix accounts-live: duplicates are judged by the logins accounts hold now.
def holds(s: st.AccountState, login: str) -> bool:
    """Whether `s` holds `login` now: it is its verified baseline and its
    latest check did not see another login (no different pending one). An
    alias whose login moved elsewhere (a swap) holds nothing old."""
    return s.fingerprint == login and s.drift_fingerprint in (None, login)


def _holder(
    core: Core,
    cur: st.AccountState,
    logins: Sequence[str | None],
    configured: Collection[str],
) -> st.AccountState | None:
    """Another configured account of `cur`'s provider holding one of
    `logins` now (the baseline holder wins: `cur` never holds it too)."""
    wanted = {x for x in logins if x}
    return next(
        (
            s
            for s in st.list_states(core)
            if s.alias != cur.alias
            and s.alias in configured
            and s.provider == cur.provider
            and any(holds(s, x) for x in wanted)
        ),
        None,
    )


def _duplicate_detail(alias: str, holder: str, config_hint: str | None) -> str:
    return (
        f"same login as {holder}; "
        f"{_login_fix(alias, config_hint)} with a "  # M3c Task 6 fixes
        "different account"
    )


def _drift_detail(alias: str, config_hint: str | None) -> str:
    return (
        "the login changed since it was verified; fix: if this is "
        f"still your account run switchboard account check {alias} "
        f"--accept-login{_config_flag(config_hint)}, else "
        f"{_login_fix(alias, config_hint)}"  # M3c Task 6 fixes
    )


# end Fix accounts-live


class HealthMonitor:
    def __init__(
        self,
        core: Core,
        accounts: Sequence[AccountConfig],
        prober: Prober,
        *,
        interval: timedelta | None = None,
        cap: float | None = None,
        notify: Callable[[str], Awaitable[None]] | None = None,
        on_recovered: Callable[[], Awaitable[Any]] | None = None,
        config_hint: str | None = None,  # M3c Task 6 fixes
    ) -> None:
        self.core, self.accounts, self.prober = core, list(accounts), prober
        self.config_hint = config_hint  # M3c Task 6 fixes
        self.interval = interval or DEFAULT_INTERVAL
        self.cap = cap if cap is not None else prober.timeout + 10
        self.notify = notify
        self.on_recovered = on_recovered
        self._lock = asyncio.Lock()
        self._last: datetime | None = None
        # M3c integration fixes: each alias's probe now in flight (from a
        # full check, a single-alias check or result_for), so result_for and
        # a later check join it instead of queueing or probing twice.
        self._inflight: dict[
            str, asyncio.Future[tuple[str, ProbeResult, bool] | None]
        ] = {}

    # --- running ----------------------------------------------------------

    async def check(
        self, aliases: Collection[str] | None = None, *, pump: bool = True
    ) -> dict[str, ProbeResult]:
        """Probe the configured accounts (or only `aliases`) concurrently and
        apply each result as it arrives. Bounded by `cap`; never raises
        except CancelledError (shutdown kills the probes' process groups).
        pump=False skips `on_recovered` (M3c Task 4: a run failure may be
        reported while the queue pump holds its lock; the tick pumps)."""
        targets = sorted(
            (a for a in self.accounts if aliases is None or a.alias in aliases),
            key=lambda a: a.alias,
        )
        async with self._lock:
            # M3c integration fixes: each alias's probe is published while
            # in flight (`_run_one`), so result_for joins it.
            done = await asyncio.gather(*(self._run_one(a) for a in targets))
            if aliases is None:
                self._last = self.core.clock()
        pairs = [p for p in done if p is not None]
        out = {alias: result for alias, result, _ in pairs}
        recovered = any(r for _, _, r in pairs)
        if pump and recovered and self.on_recovered:
            try:
                await self.on_recovered()
            except Exception:
                log.exception("pumping the queue after an account recovered failed")
        return out

    # M3c Task 4 fixes: a run's rate-limit probe must not queue behind a
    # running full check's lock (and time out, or probe the account twice).
    # M3c integration fixes: nor behind a single-alias check ("Check now").
    async def result_for(self, alias: str) -> ProbeResult | None:
        """`alias`'s result from its probe now in flight (a full or a
        single-alias check), else from a fresh probe of it alone, never
        queued behind the check lock (no queue pump). Bounded by about one
        `cap`. None: no result for it (not configured, or the probe it
        joined was cancelled)."""
        account = next((a for a in self.accounts if a.alias == alias), None)
        if account is None:
            return None
        done = await self._run_one(account)
        return done[1] if done is not None else None

    # end M3c Task 4 fixes

    async def _run_one(
        self, account: AccountConfig
    ) -> tuple[str, ProbeResult, bool] | None:
        """M3c integration fixes: probe and apply `account`, or join its
        probe already in flight, so one account is never probed twice at
        once. None when the probe was cancelled (joiners fall back)."""
        alias = account.alias
        running = self._inflight.get(alias)
        if running is not None and not running.done():
            return await asyncio.shield(running)
        fut: asyncio.Future[tuple[str, ProbeResult, bool] | None]
        fut = asyncio.get_running_loop().create_future()
        self._inflight[alias] = fut
        try:
            out = await self._probe_and_apply(account)
        except BaseException:
            fut.set_result(None)  # cancelled: joiners get "no result"
            raise
        finally:
            if self._inflight.get(alias) is fut:
                del self._inflight[alias]
        fut.set_result(out)
        return out

    async def tick(self) -> None:
        """Run a full check when `interval` has passed since the last one (at
        once the first time). A tick while a check runs returns at once."""
        if self._lock.locked():
            return
        if self._last is not None and self.core.clock() - self._last < self.interval:
            return
        await self.check()

    async def _probe_and_apply(
        self, account: AccountConfig
    ) -> tuple[str, ProbeResult, bool]:
        try:
            result = await asyncio.wait_for(self.prober.probe(account), self.cap)
        except TimeoutError:
            result = ProbeResult("error", f"probe did not finish in {self.cap:g}s")
        except Exception as exc:  # AccountProber never raises; a fake might
            # Never the message: it could carry CLI output.
            result = ProbeResult("error", f"probe crashed ({type(exc).__name__})")
        try:
            recovered = await self._apply(account, result)
        except Exception:
            log.exception("applying the probe of %s failed", account.alias)
            recovered = False
        # Fix accounts-live: this result may end another alias's collision.
        try:
            recovered = bool(self.reconcile(skip=account.alias)) or recovered
        except Exception:
            log.exception("re-judging duplicate logins failed")
        return account.alias, result, recovered

    def _configured(self) -> set[str]:
        return {a.alias for a in self.accounts}

    def reconcile(self, skip: str | None = None) -> list[str]:
        """Fix accounts-live: re-judge every `duplicate` from the current
        logins of all configured accounts. One whose login nobody else
        holds any more is no duplicate: `ok` when that login is its
        baseline (or it has none yet, which then becomes it), else `drift`
        (the login changed; `--accept-login` takes it). Synchronous (no
        await), so it never interleaves with an apply. Returns the aliases
        that became pickable again. `skip`: the alias whose own probe was
        just applied (its verdict is fresh and saw the whole reply, a legacy
        fingerprint included)."""
        core, configured, back = self.core, self._configured(), []
        for s in st.list_states(core):
            if s.alias in (skip,) or s.alias not in configured:
                continue
            if s.health != "duplicate":
                continue
            login = s.drift_fingerprint or s.fingerprint
            if login is None or _holder(core, s, (login,), configured):
                continue
            if s.fingerprint is None or s.fingerprint == login:
                st.set_fingerprint(core, s.alias, login)
                st.record_health(core, s.alias, "ok", "logged in")
                if s.usable:
                    back.append(s.alias)
            else:
                st.record_health(
                    core, s.alias, "drift", _drift_detail(s.alias, self.config_hint)
                )
        return back

    async def _say(self, text: str) -> None:
        if self.notify is None:
            return
        try:
            await self.notify(text)
        except Exception:
            log.exception("account notice failed")

    # --- rules ------------------------------------------------------------

    async def _apply(self, account: AccountConfig, r: ProbeResult) -> bool:
        """Apply one result; True when the account became pickable again.
        Every Core write happens before the first await, so results applied
        concurrently never interleave inside one account's update."""
        core, alias = self.core, account.alias
        cur = st.get_state(core, alias)
        if r.status == "auth":
            reason = None if cur.usable else st.last_unusable_reason(core, alias)
            st.record_health(core, alias, "auth", r.detail)
            # Record LOGGED_OUT over a usable account and over a run's auth
            # switch-off (reason "" or none), so a re-login brings it back.
            # Any other reason ("not in config") is kept: that one needs the
            # operator's `account enable`. The `disabled` flag is separate.
            if cur.usable or not reason:
                st.set_usable(core, alias, False, LOGGED_OUT)
            if cur.usable or cur.health != "auth":
                fix = _login_fix(alias, self.config_hint)  # M3c Task 6 fixes
                await self._say(f"{alias} needs a new login. {fix}")
            return False
        if r.status != "ok":  # "error"
            if cur.health in FLAGGED_HEALTH or cur.health == "auth":
                # A flaky probe must not un-flag a login, nor hide a definite
                # logout (so auth/error/auth does not repeat the notice).
                return False
            st.record_health(core, alias, "error", r.detail)
            return False
        if r.fingerprint is None and cur.health in FLAGGED_HEALTH:
            # Nothing to verify the login against: keep the flag, note the
            # probe and its usage; not recovered, so no pump.
            st.record_health(core, alias, cur.health, cur.health_detail or "")
            if r.windows:
                st.record_usage(core, alias, r.windows)
            # M3c integration fixes: at the core's clock, like the rule below.
            if (limit := cooldowns.limit_from_probe(r, core.clock())) is not None:
                cooldowns.apply_limit(core, alias, limit)
            return False
        # M3c final fixes: nothing verifies a re-login of an account that has
        # a login to compare with: never `ok` over `auth`, never re-enabled.
        unverified = r.fingerprint is None and needs_fingerprint(core, cur)
        if unverified and cur.health == "auth":
            fix = _login_fix(alias, self.config_hint)
            st.record_health(core, alias, "auth", f"{LOGIN_NOT_VERIFIED}; {fix}")
            if r.windows:
                st.record_usage(core, alias, r.windows)
            if (limit := cooldowns.limit_from_probe(r, core.clock())) is not None:
                cooldowns.apply_limit(core, alias, limit)
            return False
        # end M3c final fixes

        health, detail = "ok", r.detail
        fp = r.fingerprint
        if fp:
            # Fix accounts-live: the holder is judged by current logins
            # (`holds`), so a swap is never a stale duplicate.
            holder = _holder(core, cur, (fp, r.legacy_fingerprint), self._configured())
            if holder is not None:
                health = "duplicate"
                detail = _duplicate_detail(alias, holder.alias, self.config_hint)
                # Fix accounts-live: the new login is recorded as pending, so
                # this alias stops holding its old baseline (a swap clears)
                # and `--accept-login` has it once nobody else holds it.
                if cur.fingerprint != fp and cur.drift_fingerprint != fp:
                    st.set_fingerprint(core, alias, fp, drift=True)
            elif cur.fingerprint is None or (
                r.legacy_fingerprint is not None
                and cur.fingerprint == r.legacy_fingerprint
            ):
                # No baseline, or one stored by the old derivation of this
                # same reply: (re-)baseline silently (clears a pending drift).
                st.set_fingerprint(core, alias, fp)
            elif cur.fingerprint != fp:
                health = "drift"
                detail = _drift_detail(alias, self.config_hint)
                if cur.drift_fingerprint != fp:
                    st.set_fingerprint(core, alias, fp, drift=True)
            elif cur.drift_fingerprint is not None:
                st.set_fingerprint(core, alias, fp)  # back on the baseline
        st.record_health(core, alias, health, detail)
        if r.windows:
            st.record_usage(core, alias, r.windows)
        # M3c Task 4: an exhausted window is a cooldown, through the same
        # extend-only path as a run's rate limit (never shortens one).
        # M3c Task 4 fixes: at the core's clock (a window already reset is
        # not exhausted).
        if (limit := cooldowns.limit_from_probe(r, core.clock())) is not None:
            cooldowns.apply_limit(core, alias, limit)
        recovered = False
        if health == "ok" and not unverified:  # M3c final fixes: `unverified`
            why = st.last_unusable_reason(core, alias)
            # 084 fix round 1: the orchestrator's login switch-off ends only
            # when a real request worked (a live probe), never on a status.
            proven = r.live and why == st.ORCH_LOGIN_REFUSED
            if not cur.usable and (why == LOGGED_OUT or proven):
                st.set_usable(core, alias, True, "login verified")
                recovered = True
            elif cur.health in FLAGGED_HEALTH and cur.usable:
                recovered = True
        if health in FLAGGED_HEALTH and cur.health != health:
            await self._say(f"{alias}: {detail}")
        return recovered
