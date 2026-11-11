"""Which Switchboard account each review model call runs on (077 D2, D3).

A rewrite of Harness ``pr_review/accounts.py``: the behaviour is kept (a
role's own provider first, a usage limit or a dead login moves the call to
the next login, any other failure is the call's own), the mechanism is
Switchboard's:

* **Logins** are the accounts in ``accounts.yaml``. ``accounts.claude`` /
  ``accounts.codex`` in ``pr-review.yaml`` name them in the order tried;
  ``auto`` is every account of that provider in ``accounts.yaml`` order. A
  Claude account runs a review only on its review token (D4,
  ``switchboard account review-token``); one without is skipped.
* **Order (D3):** the role's provider first, then the other provider when
  ``accounts.fallback: any``. ``same_provider`` keeps to the role's own;
  ``none`` is no failover at all (the role's first login only).
* **Holds are the fleet's** (``capacity.review_hold``): an account cooling
  down, disabled, logged out or with a flagged login is skipped. A review
  call never takes a builder run slot, so ``max_runs`` is not checked.
* **A usage limit** is written through ``cooldowns.apply_limit``, so a
  builder avoids the account too. The CLI's reset time is read by
  ``cooldowns.parse_limit_text``; with none, the account is held 1 hour.
* **A dead login** (``CredentialProblem``) on a Codex account -- its
  ``auth.json`` is the account's own login -- is recorded as health
  ``auth``, the value the health monitor records for a logged-out account.
  A Claude ``CredentialProblem`` is about the review token only, so the
  account's builder login is left alone.
* **Threads:** the engine runs in a worker thread, and ``Core`` (one
  SQLite connection, ``BEGIN IMMEDIATE`` on it) is used on the event loop
  only. A :class:`Fleet` is the session's whole view of the accounts:
  :class:`CoreFleet` calls Core directly (same thread), and
  :class:`LoopFleet` runs each of its calls on the daemon's loop.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, TypeVar

from switchboard.config import AccountConfig, Config
from switchboard.core import account_state as st
from switchboard.core import capacity, cooldowns
from switchboard.core.capacity import Hold
from switchboard.core.service import Core
from switchboard.pr_review.config import (
    BUILTIN_PROFILES,
    ExecutionProfile,
    PrReviewConfig,
    RoleProfile,
)
from switchboard.pr_review.sessions import (
    ClaudeSession,
    CodexSession,
    CredentialProblem,
    Session,
    SessionInput,
    SessionOutput,
    Usage,
    UsageLimited,
    review_token,
)

#: How long an account at its usage limit is held when the CLI named no
#: reset time (constraints: "Unknown reset").
DEFAULT_LIMIT_HOLD = timedelta(hours=1)
#: How long a worker thread waits for the loop to run one fleet call.
FLEET_TIMEOUT_S = 30.0
NO_REVIEW_TOKEN = "no review token"

T = TypeVar("T")


# -- the fleet -----------------------------------------------------------------


class Fleet(Protocol):
    """What failover reads and writes about Switchboard accounts."""

    def hold(self, alias: str) -> Hold | None: ...

    def record_limit(self, alias: str, error: UsageLimited) -> datetime: ...

    def record_login_problem(self, alias: str, detail: str) -> None: ...


def limit_of(error: UsageLimited, now: datetime) -> cooldowns.Limit:
    """The cooldown a session's usage limit asks for: its kind and reset
    time as ``cooldowns.parse_limit_text`` reads the CLI's words, or
    :data:`DEFAULT_LIMIT_HOLD` from ``now`` when it names no time."""

    text = str(error)
    if error.reset and error.reset not in text:
        text = f"{text} · resets {error.reset}"
    limit = cooldowns.parse_limit_text(text, now)
    if limit.until is None:
        limit = cooldowns.Limit(limit.kind, now + DEFAULT_LIMIT_HOLD, limit.reason)
    return limit


@dataclass
class CoreFleet:
    """The fleet on ``core`` directly: for code already on Core's thread
    (the event loop, a CLI, tests). It is bound to the thread that built
    it; a call from any other thread raises instead of touching Core."""

    core: Core
    _thread: int = field(default_factory=threading.get_ident, init=False)

    def _check(self) -> None:
        if threading.get_ident() != self._thread:
            raise RuntimeError("CoreFleet used off its thread; wrap it in LoopFleet")

    def hold(self, alias: str) -> Hold | None:
        self._check()
        return capacity.review_hold(self.core, alias)

    def record_limit(self, alias: str, error: UsageLimited) -> datetime:
        self._check()
        return cooldowns.apply_limit(
            self.core, alias, limit_of(error, self.core.clock())
        )

    def record_login_problem(self, alias: str, detail: str) -> None:
        self._check()
        st.record_health(self.core, alias, "auth", detail)


@dataclass
class LoopFleet:
    """A fleet whose every call runs on ``loop`` (where Core lives), for a
    review engine running in a worker thread. Called on the loop's own
    thread it runs inline (waiting there would deadlock)."""

    inner: Fleet
    loop: asyncio.AbstractEventLoop
    timeout_s: float = FLEET_TIMEOUT_S

    def _on_loop(self, call: Callable[[], T]) -> T:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            return call()

        async def run() -> T:
            return call()

        return asyncio.run_coroutine_threadsafe(run(), self.loop).result(self.timeout_s)

    def hold(self, alias: str) -> Hold | None:
        return self._on_loop(lambda: self.inner.hold(alias))

    def record_limit(self, alias: str, error: UsageLimited) -> datetime:
        return self._on_loop(lambda: self.inner.record_limit(alias, error))

    def record_login_problem(self, alias: str, detail: str) -> None:
        self._on_loop(lambda: self.inner.record_login_problem(alias, detail))


def _fleet(core: Core | Fleet) -> Fleet:
    return CoreFleet(core) if isinstance(core, Core) else core


# -- one role's session ----------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    """One login a role may run on. ``session`` is None when the login
    cannot run a review at all (``skip`` says why)."""

    provider: str
    account: str
    model: str
    effort: str
    session: Session | None
    skip: str | None = None


@dataclass(frozen=True)
class LoginAttempt:
    """One attempt: ``outcome`` is ``ok``, ``skipped`` (held, or no
    review token), ``usage_limited``, ``credential_problem`` or ``failed``
    (the call's own error, raised)."""

    provider: str
    account: str
    model: str
    outcome: str
    usage: Usage | None
    seconds: float
    detail: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "account": self.account,
            "model": self.model,
            "outcome": self.outcome,
            "usage": self.usage.to_json() if self.usage is not None else None,
            "seconds": round(self.seconds, 3),
            "detail": self.detail,
        }


class AllLoginsHeld(UsageLimited):
    """No login could take the call. ``earliest_reset``: the soonest end of
    a held login's cooldown (None when none frees itself, e.g. all logged
    out). ``detail``: one line per login passed over. A ``UsageLimited``
    with ``skipped``, as the ported pipeline reads an unavailable review."""

    def __init__(
        self,
        earliest_reset: datetime | None,
        detail: list[str],
        *,
        role: str = "",
        skipped: tuple[tuple[str, str, str, str], ...] = (),
        usage: Usage | None = None,
    ) -> None:
        who = f"no {role} login" if role else "no login"
        super().__init__(
            f"{who} is usable now: {'; '.join(detail) or 'none configured'}",
            reset=earliest_reset.isoformat() if earliest_reset else None,
            usage=usage,
        )
        self.earliest_reset = earliest_reset
        self.detail = detail
        self.skipped = skipped


@dataclass
class FailoverSession:
    """One role's session over several logins: the first one the fleet
    does not hold takes the call; a usage limit or a dead login moves the
    call to the next. Any other failure is the call's own and is raised.
    Safe to call from several threads at once (verifiers run in parallel)."""

    role: str
    candidates: Sequence[Candidate]
    core: Core | Fleet
    calls: list[LoginAttempt] = field(default_factory=list, init=False)
    provider: str = field(init=False)
    account: str | None = field(init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def __post_init__(self) -> None:
        self.fleet = _fleet(self.core)
        first = self.candidates[0] if self.candidates else None
        self.provider = first.provider if first else ""
        self.account = first.account if first else None

    def _record(self, record: LoginAttempt) -> None:
        with self._lock:
            self.calls.append(record)

    def __call__(self, request: SessionInput) -> SessionOutput:
        skipped: list[tuple[str, str, str, str]] = []
        detail: list[str] = []
        resets: list[datetime] = []
        last_usage: Usage | None = None

        def pass_over(
            c: Candidate, outcome: str, why: str, usage: Usage | None, took: float
        ) -> None:
            self._record(
                LoginAttempt(c.provider, c.account, c.model, outcome, usage, took, why)
            )
            skipped.append((c.provider, c.account, c.model, why))
            detail.append(f"{c.account} {why}")

        def fleet_failed(
            c: Candidate, error: Exception, usage: Usage | None, took: float
        ) -> None:
            self._record(
                LoginAttempt(
                    c.provider,
                    c.account,
                    c.model,
                    "failed",
                    usage,
                    took,
                    f"account state unavailable: {type(error).__name__}: {error}"[:300],
                )
            )

        for c in self.candidates:
            if c.session is None:
                pass_over(c, "skipped", c.skip or "cannot run", None, 0.0)
                continue
            try:
                hold = self.fleet.hold(c.account)
            except Exception as error:  # a LoopFleet timeout, a thread misuse
                fleet_failed(c, error, None, 0.0)
                raise
            if hold is not None:
                if hold.until is not None:
                    resets.append(hold.until)
                pass_over(c, "skipped", hold.reason, None, 0.0)
                continue
            started = time.monotonic()
            try:
                output = c.session(replace(request, model=c.model, effort=c.effort))
            except UsageLimited as error:
                took = time.monotonic() - started
                try:
                    until = self.fleet.record_limit(c.account, error)
                except Exception as fleet_error:
                    fleet_failed(c, fleet_error, error.usage, took)
                    raise
                resets.append(until)
                last_usage = error.usage or last_usage
                why = f"hit its usage limit (held until {until.isoformat()})"
                pass_over(c, "usage_limited", why, error.usage, took)
                continue
            except CredentialProblem as error:
                took = time.monotonic() - started
                text = str(error)[:200]
                # Claude's credential here is the review token, never the
                # account's own login (and a missing token is skipped before
                # this), so only Codex marks the fleet's health.
                if c.provider == "codex":
                    try:
                        self.fleet.record_login_problem(c.account, text)
                    except Exception as fleet_error:
                        fleet_failed(c, fleet_error, error.usage, took)
                        raise
                last_usage = error.usage or last_usage
                pass_over(c, "credential_problem", text, error.usage, took)
                continue
            except Exception as error:
                self._record(
                    LoginAttempt(
                        c.provider,
                        c.account,
                        c.model,
                        "failed",
                        getattr(error, "usage", None),
                        time.monotonic() - started,
                        str(error)[:300],
                    )
                )
                raise
            self._record(
                LoginAttempt(
                    c.provider,
                    c.account,
                    c.model,
                    "ok",
                    output.usage,
                    time.monotonic() - started,
                )
            )
            return replace(
                output,
                account=output.account or c.account,
                provider=c.provider,
                model=c.model,
                skipped=tuple(skipped),
            )
        raise AllLoginsHeld(
            min(resets) if resets else None,
            detail,
            role=self.role,
            skipped=tuple(skipped),
            usage=last_usage,
        )


# -- building the sessions -------------------------------------------------------


def _model_for(
    provider: str, role: RoleProfile, profile: ExecutionProfile
) -> tuple[str, str]:
    """The model a role uses on ``provider``: its own when that is its
    provider, else the profile's other role's, else the built-in one."""

    if role.provider == provider:
        return role.model, role.effort
    for other in (profile.reviewer, profile.verifier):
        if other.provider == provider:
            return other.model, other.effort
    builtin = BUILTIN_PROFILES["mixed"]
    pick = builtin.reviewer if provider == "claude" else builtin.verifier
    return pick.model, pick.effort


def provider_accounts(
    cfg: PrReviewConfig, config: Config, provider: str
) -> list[tuple[str, AccountConfig | None]]:
    """The provider's logins in the order tried: ``auto`` is every account
    of that provider in ``accounts.yaml`` order; a list is its own order.
    A listed alias that is not such an account comes with None."""

    of_provider = [a for a in config.accounts if a.provider == provider]
    wanted = (
        cfg.accounts.claude_aliases()
        if provider == "claude"
        else cfg.accounts.codex_aliases()
    )
    if wanted is None:
        return [(a.alias, a) for a in of_provider]
    by_alias = {a.alias: a for a in of_provider}
    return [(alias, by_alias.get(alias)) for alias in wanted]


def session_factory(
    profile: ExecutionProfile,
    cfg: PrReviewConfig,
    config: Config,
    core: Core | Fleet,
    *,
    token_for: Callable[[str], str | None] = review_token,
    sandbox_home: Path | None | bool = True,
) -> Callable[[str], FailoverSession]:
    """``build(role)``: a :class:`FailoverSession` over every login the
    role may use, in D3 order. ``core`` is a Core (same thread) or a
    :class:`Fleet` (a :class:`LoopFleet` from a worker thread).
    ``sandbox_home`` True: the home directory unless
    ``isolation.sandbox: off``."""

    fleet = _fleet(core)
    home: Path | None
    if sandbox_home is True:
        home = None if cfg.isolation.sandbox == "off" else Path.home()
    else:
        home = sandbox_home or None
    claude_bin = str(config.settings.claude_cli or "claude")
    codex_bin = str(config.settings.codex_cli or "codex")
    fallback = cfg.accounts.fallback

    def candidate(
        provider: str,
        alias: str,
        account: AccountConfig | None,
        model: str,
        effort: str,
    ) -> Candidate:
        if account is None:
            return Candidate(
                provider,
                alias,
                model,
                effort,
                None,
                f"not a {provider} account in accounts.yaml",
            )
        if provider == "codex":
            return Candidate(
                provider,
                alias,
                model,
                effort,
                CodexSession(
                    account.config_dir,
                    account=alias,
                    binary=codex_bin,
                    sandbox_home=home,
                ),
            )
        token = token_for(alias)
        if not token:
            return Candidate(provider, alias, model, effort, None, NO_REVIEW_TOKEN)
        return Candidate(
            provider,
            alias,
            model,
            effort,
            ClaudeSession(token, account=alias, binary=claude_bin, sandbox_home=home),
        )

    def build(role: str) -> FailoverSession:
        role_profile = profile.reviewer if role == "reviewer" else profile.verifier
        own = role_profile.provider
        other = "codex" if own == "claude" else "claude"
        providers = [own] + ([other] if fallback == "any" else [])
        candidates = [
            candidate(
                provider, alias, account, *_model_for(provider, role_profile, profile)
            )
            for provider in providers
            for alias, account in provider_accounts(cfg, config, provider)
        ]
        if fallback == "none":
            # No failover: the role's first login that can run a review at
            # all (a token-less or unknown alias is not that login).
            # With none usable, every login stays (each is passed over), so
            # AllLoginsHeld says why: "no review token" (077 F17).
            usable = [c for c in candidates if c.session is not None][:1]
            candidates = usable or candidates
        return FailoverSession(role, candidates, fleet)

    return build
