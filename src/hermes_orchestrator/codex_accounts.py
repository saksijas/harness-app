"""Health and capacity for ``provider: codex`` profile slots.

A Codex slot in ``config/profiles.yaml`` names a ``CODEX_HOME`` holding
one ChatGPT account's own ``codex login``. :class:`CodexProfileProbe` is
the Codex counterpart of ``profiles.ClaudeProfileProbe``: one bounded
``codex app-server`` session per slot, launched with that slot's
``CODEX_HOME``, reads ``account/read`` (is it logged in to ChatGPT?) and
``account/rateLimits/read`` (how much of the rate-limit window is used,
and when does it reset?).

Health feeds ``ProfilePool.record_health`` exactly like a Claude probe
(:func:`seed_codex_profiles`, at daemon start). Capacity is recorded by
the usage census -- the one command that records account capacity
(INFRA-602) -- as a durable ``profile_capacity_observations`` row under
the ``codex`` dimension (:data:`CODEX_CAPACITY_MODEL`) through
:func:`record_codex_capacity`. That is the dimension ``ProfilePool``
admits a Codex slot on, so a Codex slot is seated only on fresh,
uncapped rate-limit evidence, the same bar a Claude slot meets on its
``fable`` dimension.

Identity is never persisted: only the account TYPE is compared, and only
percentages and reset times are recorded.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sqlite3
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from hermes_orchestrator.codex_rpc import (
    CODEX_BINARY,
    CodexRpcClient,
    app_server_command,
)
from hermes_orchestrator.profiles import (
    NOT_LOGGED_IN_REASON,
    PROBE_FAILED_REASON,
    ProfileHealth,
    ProfilePool,
    ProfileRegistry,
    capacity_model_for_provider,
)

_LOGGER = logging.getLogger(__name__)

#: The capacity dimension a Codex slot is admitted on.
CODEX_CAPACITY_MODEL = capacity_model_for_provider("codex")

#: A live login that is not a ChatGPT subscription (an API key): it has
#: no rate-limit window to schedule against and is never seated.
NOT_CHATGPT_SUBSCRIPTION_REASON = "not_chatgpt_subscription"

_PROBE_TIMEOUT_SECONDS = 20.0


def resolve_codex_executable() -> str | None:
    """The absolute NATIVE ``codex`` binary: the desktop app's bundled
    one when installed, else the CLI on ``PATH``.

    An npm install puts a ``#!/usr/bin/env node`` script on ``PATH``;
    under the daemon's minimal environment ``node`` may not resolve
    (exit 127), and a seat's process-identity proof expects the native
    binary anyway. So a script resolves to the platform binary its
    package ships (``node_modules/@openai/codex-*/vendor/*/bin/codex``).
    """

    if Path(CODEX_BINARY).exists():
        return CODEX_BINARY
    found = shutil.which("codex")
    if found is None:
        return None
    resolved = Path(os.path.realpath(found))
    if not _is_script(resolved):
        return str(resolved)
    package_root = resolved.parent.parent
    for candidate in sorted(
        package_root.glob("node_modules/@openai/codex-*/vendor/*/bin/codex")
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return os.path.realpath(candidate)
    return None


def _is_script(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(2) == b"#!"
    except OSError:
        return False


@dataclass(frozen=True, slots=True)
class CodexCapacity:
    """One slot's rate-limit reading, redacted to what scheduling needs."""

    capped: bool
    used_percent: float | None
    resets_at: datetime | None


@dataclass(frozen=True, slots=True)
class CodexAccountReading:
    """What one probe of one Codex slot saw."""

    health: ProfileHealth
    capacity: CodexCapacity | None


def parse_codex_capacity(result: Mapping[str, Any]) -> CodexCapacity | None:
    """Reduce an ``account/rateLimits/read`` result to a capacity verdict.

    Capped when the server names a reached limit or any window reads
    100%; the horizon is then the latest reset among the full windows
    (the budget is back only once every exhausted window has cycled).
    Available otherwise, carrying the highest window's percentage.
    ``None`` when the result carries no window at all.
    """

    snapshot = result.get("rateLimits")
    if not isinstance(snapshot, Mapping):
        return None
    windows = [
        window
        for window in (snapshot.get("primary"), snapshot.get("secondary"))
        if isinstance(window, Mapping)
    ]
    if not windows:
        return None
    percents = [
        float(window["usedPercent"])
        for window in windows
        if isinstance(window.get("usedPercent"), int | float)
    ]
    used = max(percents) if percents else None
    reached = snapshot.get("rateLimitReachedType") is not None
    full = [
        window
        for window in windows
        if isinstance(window.get("usedPercent"), int | float)
        and window["usedPercent"] >= 100
    ]
    capped = reached or bool(full)
    # Only a cap has a horizon worth recording: the exhausted windows'
    # when any window reads full, every window's when the server names a
    # reached limit without saying which.
    exhausted = full if full else windows
    horizons = (
        [
            datetime.fromtimestamp(int(window["resetsAt"]), UTC)
            for window in exhausted
            if isinstance(window.get("resetsAt"), int | float)
        ]
        if capped
        else []
    )
    return CodexCapacity(
        capped=capped,
        used_percent=None if used is None else min(max(used, 0.0), 100.0),
        resets_at=max(horizons) if horizons else None,
    )


class CodexAccountReader(Protocol):
    """Reads one ``CODEX_HOME``'s account and rate limits. The production
    reader runs a bounded ``codex app-server``; tests inject a double."""

    def read(
        self, environment: Mapping[str, str]
    ) -> tuple[Mapping[str, Any], Mapping[str, Any]]: ...


class AppServerAccountReader:
    """:class:`CodexAccountReader` over one short-lived stdio App Server.

    ``check`` is called from synchronous composition (``open_runtime``)
    that may itself be running under an event loop, so the async client
    always runs on its own thread with its own loop.
    """

    def __init__(
        self, executable: str | None = None, *, timeout: float = _PROBE_TIMEOUT_SECONDS
    ) -> None:
        self._executable = executable
        self._timeout = timeout

    def read(
        self, environment: Mapping[str, str]
    ) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
        executable = self._executable or resolve_codex_executable()
        if executable is None:
            raise FileNotFoundError("no codex executable is installed")
        outcome: dict[str, Any] = {}

        async def _read() -> None:
            client = CodexRpcClient(
                app_server_command(executable),
                base_env=environment,
                handshake_timeout=self._timeout,
            )
            await client.start()
            try:
                outcome["account"] = await client.request(
                    "account/read", {"refreshToken": False}, self._timeout
                )
                outcome["limits"] = await client.request(
                    "account/rateLimits/read", None, self._timeout
                )
            finally:
                await client.close()

        def _run() -> None:
            try:
                asyncio.run(asyncio.wait_for(_read(), self._timeout * 3))
            except BaseException as error:  # re-raised on the caller's thread
                outcome["error"] = error

        worker = threading.Thread(target=_run, name="codex-account-probe")
        worker.start()
        worker.join()
        if "error" in outcome:
            raise outcome["error"]
        return outcome["account"], outcome["limits"]


class CodexProfileProbe:
    """Probe ``provider: codex`` slots: health plus rate-limit capacity."""

    def __init__(
        self,
        registry: ProfileRegistry,
        *,
        base_env: Mapping[str, str],
        reader: CodexAccountReader | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._registry = registry
        self._base_env = base_env
        self._reader = reader or AppServerAccountReader()
        self._now = now or (lambda: datetime.now(UTC))

    def read(self, alias: str) -> CodexAccountReading:
        """Probe one Codex slot. Every failure is THIS slot's ineligible
        outcome, never an exception -- one broken ``CODEX_HOME`` must not
        stop the others from being probed."""

        profile = self._registry.get(alias)
        if profile.provider != "codex":
            raise ValueError(f"profile {alias!r} is not a codex profile")
        checked_at = self._now()
        environment = self._registry.launch_env(alias, self._base_env)
        try:
            account_result, limits_result = self._reader.read(environment)
        except Exception as error:
            # Redacted: the exception's TYPE only; a message can carry
            # account identity.
            _LOGGER.warning(
                "codex profile %s: probe failed (%s); treating as unavailable",
                alias,
                type(error).__name__,
            )
            return CodexAccountReading(
                ProfileHealth(alias, False, PROBE_FAILED_REASON, checked_at), None
            )
        account = account_result.get("account")
        if not isinstance(account, Mapping):
            reason = NOT_LOGGED_IN_REASON
        elif account.get("type") != "chatgpt":
            reason = NOT_CHATGPT_SUBSCRIPTION_REASON
        else:
            reason = "eligible"
        eligible = reason == "eligible"
        return CodexAccountReading(
            ProfileHealth(alias, eligible, reason, checked_at),
            parse_codex_capacity(limits_result) if eligible else None,
        )

    def check(self, alias: str) -> ProfileHealth:
        """``ClaudeProfileProbe.check``'s shape: health only."""

        return self.read(alias).health


def record_codex_capacity(
    connection: sqlite3.Connection,
    *,
    profile_alias: str,
    capacity: CodexCapacity,
    observed_at: datetime,
) -> None:
    """Append one durable ``codex``-dimension capacity observation.

    A capped reading with no reset horizon is recorded as capped with
    ``resets_at`` NULL, which only a newer observation clears -- the
    same fail-closed rule the ``fable`` dimension follows.
    """

    connection.execute(
        "INSERT INTO profile_capacity_observations("
        "profile_alias, model, state, source, observed_at, resets_at, "
        "detail, account_alias, used_percent) VALUES "
        "(?, ?, ?, 'provider_limit', ?, ?, ?, ?, ?)",
        (
            profile_alias,
            CODEX_CAPACITY_MODEL,
            "capped" if capacity.capped else "available",
            observed_at.isoformat(),
            None if capacity.resets_at is None else capacity.resets_at.isoformat(),
            "codex account/rateLimits/read",
            profile_alias,
            capacity.used_percent,
        ),
    )


def seed_codex_profiles(
    pool: ProfilePool,
    registry: ProfileRegistry,
    *,
    base_env: Mapping[str, str],
    probe: CodexProfileProbe | None = None,
) -> tuple[ProfileHealth, ...]:
    """Probe every Codex slot and record its HEALTH on ``pool``. With no
    Codex slot configured this spawns nothing and returns ``()`` -- a
    Claude-only registry is untouched.

    Capacity is deliberately not recorded here: the usage census is the
    one command that records account capacity (INFRA-602), and it
    records Codex slots through :meth:`CodexProfileProbe.read` plus
    :func:`record_codex_capacity`. Until it has, a Codex slot has no
    ``codex`` capacity evidence and the pool does not seat it.
    """

    codex_profiles = registry.profiles_for("codex")
    if not codex_profiles:
        return ()
    probe = probe or CodexProfileProbe(registry, base_env=base_env)
    checked: list[ProfileHealth] = []
    for profile in codex_profiles:
        reading = probe.read(profile.alias)
        pool.record_health(reading.health)
        checked.append(reading.health)
    return tuple(checked)


def codex_aware_auth_probe(
    registry: ProfileRegistry,
    claude_probe: object,
    *,
    base_env: Mapping[str, str],
    codex_probe: CodexProfileProbe | None = None,
) -> Callable[[str], bool]:
    """The seater's pre-launch ``auth_probe``: a Codex slot is checked
    with :class:`CodexProfileProbe`, every other slot with the Claude
    probe exactly as before (``claude_probe.check(alias).eligible``)."""

    codex = codex_probe or CodexProfileProbe(registry, base_env=base_env)

    def probe(alias: str) -> bool:
        if registry.get(alias).provider == "codex":
            return codex.check(alias).eligible
        return bool(claude_probe.check(alias).eligible)  # type: ignore[attr-defined]

    return probe
