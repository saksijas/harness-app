"""Account usage census (INFRA-586, reworked by INFRA-602): which account
each seat is logged into right now, which live session runs on it, and
every account's fresh usage meters. No native ``claude`` process runs
anywhere in the census.

The shape follows :mod:`hermes_orchestrator.token_census`: pure
functions, ports for every external effect, and :func:`run` for the
CLI's ``usage-census`` subcommand. The state database is opened
``mode=ro``; the capacity sink (:class:`CapacityObservationSink`) is its
only database write.

One pass:

1. **Live processes.** The ``CLAUDE_CONFIG_DIR`` of every running
   ``claude`` process, from the process list
   (:func:`process_list_live_claude`, an injectable port), united with
   the seats an active ``project_cells`` / ``worker_bindings`` row runs
   (:func:`live_sessions`). A seat with no project cell (the
   Coordinator) is live when a process runs in it. When the process list
   cannot be read no canonical store is refreshed.
2. **Seat attribution.** Each ``profiles.yaml`` seat is attributed by
   its stored login: ``.claude.json`` ``oauthAccount.emailAddress``
   (:func:`stored_login_email` -- the ONE read the census makes inside a
   seat directory, live or not), matched case-insensitively to the
   e-mail stored in each ``accounts.yaml`` account's canonical
   ``.claude.json``. A ``/login`` in a seat therefore shows on the next
   run.
3. **Usage, per account, in configuration order, every run.**

   - An account enrolled with ``credential enroll`` (INFRA-587): one
     ``GET /api/oauth/usage`` with its setup token
     (:class:`OAuthAccountUsageRead`).
   - Every other account: :class:`CanonicalAccessRead`. Its canonical
     store's credential is read, and an ACCESS-ONLY copy of it (every
     refresh-grant field stripped, held in memory, never written
     anywhere) is all the usage GET ever uses; a read with a valid
     access token cannot rotate or revoke anything. Only when that
     access token is expired (or expires within
     :data:`REFRESH_MARGIN`) is the canonical refresh grant used, and
     only after proving no other store holds it: the sha256 of the
     canonical refresh token is compared with that of every seat store,
     every other canonical store, every live process's store (under its
     raw ``CLAUDE_CONFIG_DIR`` spelling and its resolved forms) and the
     default login's. A match refuses ``grant_shared`` and nothing is
     refreshed; a store read that fails for any reason but definite
     absence (``security`` exit 44) refuses ``refresh_unproven``.
     Immediately before the request, an open ``credential_renewal``
     claim or unsettled trigger intent on the canonical grant
     (:func:`renewal_claim_check`) refuses ``renewal_claim_open``, and a
     grant that changed since the first read refuses
     ``canonical_grant_changed``; neither sends anything. A proven-safe
     refresh writes the canonical store only, in one compare-and-set
     replace of its Keychain item confirmed by a read-back.

One pass runs at a time per output directory (:data:`CENSUS_LOCK_NAME`,
a non-blocking ``flock``); a second refuses ``census_running``.

Every account row carries one typed :class:`CensusStatus` and, when it
is not ``ok``, the one command that fixes it. Every seat row carries its
account's usage status and freshness, or its own attribution reason and
fix. A previous run's row is never replayed as fresh data: only its
``last_ok_at`` carries forward.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

import yaml

from hermes_orchestrator import credential_renewal
from hermes_orchestrator.account_credentials import (
    AccountCredentialStore,
    KeychainAccountCredentials,
)
from hermes_orchestrator.account_switch import (
    _REFRESH_ONLY_FIELDS,
    CANONICAL_PROBE_MINIMUM_VALIDITY,
    TRANSCRIPT_PROOF_CLIENT_VERSIONS,
    CredentialGrantChanged,
    CredentialGrantUnreadable,
    CredentialPayloadNotStdinSafe,
    CredentialReplaceRefused,
    CredentialWriteUnconfirmed,
    SecurityCommandCredentialStore,
    _config_dir_fingerprint,
    _expires_at_datetime,
    invocation_fence_active,
)
from hermes_orchestrator.account_switch import (
    DEFAULT_LOGIN_SERVICE as DEFAULT_LOGIN_SERVICE,  # re-exported
)
from hermes_orchestrator.dashboard_sources import (
    _ACTIVE_CELL_STATES,
    UsageWindows,
    usage_windows_from_cache,
)
from hermes_orchestrator.keychain import KeychainReadError
from hermes_orchestrator.profiles import (
    SESSION_LIMIT_KIND,
    AccountRegistry,
    ProfileRegistry,
    capacity_model_for_limit_kind,
    load_launch_profiles,
)

DEFAULT_BUDGET_SECONDS = 600.0
#: One HTTP call (a usage GET or a token refresh); never a native process.
DEFAULT_READ_TIMEOUT_SECONDS = 15.0
#: INFRA-602 acceptance: a seat's usage row is fresh when younger than this.
FRESH_WITHIN = timedelta(minutes=15)
#: ``latest.md`` marks a meter at or above this percentage, and an
#: account at or above it on a weekly meter with a live seat is warned.
WARN_PERCENT = 90

#: ``profile_capacity_observations.source`` for every census row.
CAPACITY_SOURCE = "usage_census"

#: INFRA-586 D7: the OAuth usage endpoint.
OAUTH_USAGE_ENDPOINT = "https://api.anthropic.com/api/oauth/usage"
_OAUTH_USAGE_BETA = "oauth-2025-04-20"
#: INFRA-602: the OAuth token endpoint and public client id the native
#: client refreshes a stored login with (``grant_type=refresh_token``).
#: Used only for a proven-safe refresh of a canonical store.
OAUTH_TOKEN_ENDPOINT = "https://console.anthropic.com/v1/oauth/token"
OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
#: An access token expiring within this is treated as expired (the same
#: margin the canonical identity probe uses).
REFRESH_MARGIN = CANONICAL_PROBE_MINIMUM_VALIDITY
#: The endpoint has no client-version signal of its own; this reuses the
#: newest version this codebase already trusts for a bundle's read
#: behaviour (``account_switch.TRANSCRIPT_PROOF_CLIENT_VERSIONS``),
#: compared numerically (``"2.1.1000"`` is newer than ``"2.1.999"``).
_OAUTH_USAGE_CLIENT_VERSION = max(
    TRANSCRIPT_PROOF_CLIENT_VERSIONS,
    key=lambda version: tuple(int(part) for part in version.split(".")),
)
_OAUTH_USAGE_USER_AGENT = f"claude-code/{_OAUTH_USAGE_CLIENT_VERSION}"


class CensusStatus(StrEnum):
    """What the census knows about one account this run."""

    #: A reading fetched this run.
    OK = "ok"
    #: A reading that parsed but carries no usage meter at all (a plan
    #: without meters). No numbers, no capacity rows.
    NO_METERS = "no_meters"
    BUDGET_EXHAUSTED = "budget_exhausted"
    #: The canonical access token is expired and an active credential
    #: invocation fence names the canonical store: no refresh.
    FENCED_SKIPPED = "fenced_skipped"
    #: The endpoint refused the token (401 or 403).
    OAUTH_UNAUTHORIZED = "oauth_unauthorized"
    #: HTTP 429 (usage or token endpoint). Not retried in the run.
    OAUTH_RATE_LIMITED = "oauth_rate_limited"
    #: A non-2xx status other than 401/403/429 (a redirect included -- it
    #: is never followed), a transport or protocol failure, or a response
    #: this module cannot make sense of.
    OAUTH_READ_FAILED = "oauth_read_failed"
    OAUTH_READ_TIMEOUT = "oauth_read_timeout"
    #: The canonical store holds no readable login.
    CREDENTIAL_UNAVAILABLE = "credential_unavailable"
    #: The canonical access token is expired and holds no refresh grant.
    TOKEN_EXPIRED = "token_expired"
    #: The canonical access token is expired and another store (a seat's
    #: ``account-switch`` copy, another canonical store, a live process's
    #: store) holds the SAME refresh grant: refreshing would revoke that
    #: holder, so nothing is refreshed.
    GRANT_SHARED = "grant_shared"
    #: The canonical access token is expired and a store that could hold
    #: its grant could not be read, or the process list could not: the
    #: refresh cannot be proven safe, so nothing is refreshed.
    REFRESH_UNPROVEN = "refresh_unproven"
    #: The canonical access token is expired and a running ``claude``
    #: process uses the canonical directory: nothing is refreshed.
    CANONICAL_STORE_LIVE = "canonical_store_live"
    #: The canonical access token is expired and its Keychain item cannot
    #: be rewritten verbatim through ``security -i`` (a backslash or a
    #: single quote in the serialized item): nothing is refreshed.
    REFRESH_UNSAVABLE = "refresh_unsavable"
    #: The token endpoint refused the refresh grant (400, 401 or 403).
    GRANT_REVOKED = "grant_revoked"
    #: The refresh timed out, failed in transport or got a non-2xx status
    #: other than 400/401/403/429. The canonical store is unchanged.
    REFRESH_FAILED = "refresh_failed"
    #: The token endpoint answered 2xx -- so the grant has probably been
    #: rotated -- but the new login was not saved: the body was unusable,
    #: the store's grant changed since it was read (compare-and-set), or
    #: the write failed or did not read back. The store may still hold
    #: the rotated-away grant.
    REFRESH_NOT_SAVED = "refresh_not_saved"
    #: This account's read raised something no port classified; the
    #: detail is the exception's type name only. The pass continues.
    READ_ERROR = "read_error"


#: Statuses whose row carries meter numbers.
_WITH_NUMBERS = frozenset({CensusStatus.OK})

_ENROLL_FIX = "hermes-orchestrator credential enroll --account {alias}"
_RERUN_FIX = "hermes-orchestrator usage-census"
_STOP_LIVE_FIX = (
    "stop the claude process whose CLAUDE_CONFIG_DIR is live directory "
    "{fingerprints} (it does not resolve to a directory), then rerun "
    "hermes-orchestrator usage-census"
)

#: ``refresh_unproven`` details that are a state of THIS run, not of the
#: canonical store: enrolment does not clear them.
PROCESS_LIST_UNAVAILABLE = "process_list_unavailable"
LIVE_CONFIG_DIR_UNRESOLVED = "live_config_dir_unresolved"
#: A ``credential_renewal`` claim or unsettled trigger intent holds the
#: canonical grant (INFRA-388's one refresh owner per source store).
RENEWAL_CLAIM_OPEN = "renewal_claim_open"
#: The renewal journal could not be read on the census's connection.
RENEWAL_CLAIM_UNREADABLE = "renewal_claim_unreadable"
#: The canonical grant changed between the first read and the
#: pre-request re-read: another refresher rotated it; nothing was sent.
CANONICAL_GRANT_CHANGED = "canonical_grant_changed"
#: The fix for a ``refresh_unproven`` detail that enrolment does not
#: clear. Every other ``refresh_unproven`` (an unreadable peer store)
#: keeps the status's own fix.
_FIX_BY_UNPROVEN_DETAIL: Mapping[str, str] = {
    PROCESS_LIST_UNAVAILABLE: _RERUN_FIX,
    LIVE_CONFIG_DIR_UNRESOLVED: _STOP_LIVE_FIX,
    RENEWAL_CLAIM_OPEN: _RERUN_FIX,
    RENEWAL_CLAIM_UNREADABLE: _RERUN_FIX,
    CANONICAL_GRANT_CHANGED: _RERUN_FIX,
}
#: The one command that clears each non-``ok`` status. An enrolled
#: account is read with its own setup token and never through its
#: canonical store, so enrolment clears every canonical-store problem;
#: the ``refresh_unproven`` details in :data:`_FIX_BY_UNPROVEN_DETAIL`
#: are not canonical-store problems and carry their own fix.
_FIX_BY_STATUS: Mapping[CensusStatus, str | None] = {
    CensusStatus.OK: None,
    CensusStatus.NO_METERS: None,
    CensusStatus.BUDGET_EXHAUSTED: _RERUN_FIX,
    CensusStatus.FENCED_SKIPPED: _RERUN_FIX,
    CensusStatus.OAUTH_UNAUTHORIZED: _ENROLL_FIX,
    CensusStatus.OAUTH_RATE_LIMITED: _RERUN_FIX,
    CensusStatus.OAUTH_READ_FAILED: _RERUN_FIX,
    CensusStatus.OAUTH_READ_TIMEOUT: _RERUN_FIX,
    CensusStatus.CREDENTIAL_UNAVAILABLE: _ENROLL_FIX,
    CensusStatus.TOKEN_EXPIRED: _ENROLL_FIX,
    CensusStatus.GRANT_SHARED: _ENROLL_FIX,
    CensusStatus.REFRESH_UNPROVEN: _ENROLL_FIX,
    CensusStatus.CANONICAL_STORE_LIVE: _ENROLL_FIX,
    CensusStatus.REFRESH_UNSAVABLE: _ENROLL_FIX,
    CensusStatus.GRANT_REVOKED: _ENROLL_FIX,
    CensusStatus.REFRESH_FAILED: _RERUN_FIX,
    CensusStatus.REFRESH_NOT_SAVED: _ENROLL_FIX,
    CensusStatus.READ_ERROR: _RERUN_FIX,
}


def fix_command(
    status: CensusStatus,
    alias: str,
    detail: str | None = None,
    *,
    live_unresolved: Sequence[str] = (),
) -> str | None:
    """The one command that clears ``status`` (with ``detail``).
    ``live_unresolved``: the fingerprints of the live directories that
    did not resolve, named by the ``live_config_dir_unresolved`` fix."""

    template = _FIX_BY_STATUS[status]
    if status is CensusStatus.REFRESH_UNPROVEN and detail in _FIX_BY_UNPROVEN_DETAIL:
        template = _FIX_BY_UNPROVEN_DETAIL[detail]
    if template is None:
        return None
    return template.format(
        alias=alias, fingerprints=", ".join(live_unresolved) or "(unknown)"
    )


class SeatAttribution(StrEnum):
    """How a seat's stored login mapped to an account."""

    ATTRIBUTED = "attributed"
    #: The seat's ``.claude.json`` names no ``oauthAccount.emailAddress``.
    NO_STORED_LOGIN = "no_stored_login"
    #: The stored e-mail matches no account's canonical login.
    UNKNOWN_ACCOUNT = "unknown_account"
    #: The stored e-mail matches more than one account's canonical login.
    EMAIL_AMBIGUOUS = "email_ambiguous"
    #: A running ``claude`` process uses a config directory that is in
    #: neither ``profiles.yaml`` nor ``accounts.yaml``. Nothing inside it
    #: is read.
    UNREGISTERED_LIVE_DIR = "unregistered_live_dir"


# ---------------------------------------------------------------------
# Ports
# ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LiveProcesses:
    """What the process list says runs right now."""

    #: Every running ``claude`` process's ``CLAUDE_CONFIG_DIR`` exactly
    #: as its environment spells it. The native client names its
    #: Keychain item after this string, so it is looked up verbatim;
    #: ``os.path.realpath`` is applied only to compare it with a
    #: registered directory.
    config_dirs: frozenset[str] = frozenset()


class OAuthCredentialStorePort(Protocol):
    """The native client's stored OAuth login (``claudeAiOauth``) for a
    config directory. Reads and one replace; never a delete."""

    def read(self, config_dir: Path | str | None) -> dict[str, Any] | None:
        """The stored ``claudeAiOauth`` object for ``config_dir`` (``None``:
        the default login; a ``str`` is used verbatim), or ``None`` ONLY
        when the item is definitely absent. Any other failure raises."""
        ...

    def rewritable(self, config_dir: Path) -> bool:
        """Whether ``config_dir``'s item can be rewritten verbatim (it fits
        one ``account_switch.security_add_line`` with room for a refresh
        to grow it). Raises when the item cannot be read."""
        ...

    def replace(
        self,
        config_dir: Path,
        credential: Mapping[str, Any],
        *,
        expected_refresh_sha256: str,
    ) -> None:
        """Replace ``config_dir``'s stored ``claudeAiOauth`` in ONE write,
        keeping the item's other keys, only while its stored refresh
        grant's sha256 is ``expected_refresh_sha256``. Raises
        ``account_switch.CredentialReplaceRefused`` (its subclass says
        why) when nothing was written and any
        other exception when the write is not confirmed by a read-back."""
        ...


@dataclass(frozen=True, slots=True)
class PeerStore:
    """A store that could hold a canonical account's refresh grant."""

    #: ``seat max-b``, ``account max-c``, ``live <fingerprint>`` or
    #: ``default login`` -- never a path.
    label: str
    #: ``None``: the default login. A ``str`` is a live process's raw
    #: ``CLAUDE_CONFIG_DIR``, looked up verbatim.
    config_dir: Path | str | None


@dataclass(frozen=True, slots=True)
class OAuthUsageOutcome:
    status: CensusStatus
    #: ``http_<code>``, a transport exception's type name, a parse reason
    #: or a peer store's label -- never anything read from a response
    #: body or a request (a token is never in scope here).
    detail: str | None = None
    #: Set only when ``status`` is OK.
    reading: Reading | None = None
    #: The canonical store was refreshed (and saved) this run.
    refreshed: bool = False


class OAuthUsagePort(Protocol):
    def read(self, alias: str, *, timeout_seconds: float) -> OAuthUsageOutcome:
        """One GET of enrolled account ``alias``'s OAuth usage endpoint.

        The port resolves and holds ``alias``'s own stored token itself;
        nothing here ever takes a token in or hands one back out."""
        ...


class CanonicalUsagePort(Protocol):
    def read(
        self,
        config_dir: Path,
        *,
        peers: Sequence[PeerStore],
        refresh_blocked: tuple[CensusStatus, str] | None,
        timeout_seconds: float,
        renewal_blocked: Callable[[], tuple[CensusStatus, str] | None] = (lambda: None),
    ) -> OAuthUsageOutcome:
        """One access-only usage read of the canonical store at
        ``config_dir``, refreshing it first only when its access token is
        expired, ``refresh_blocked`` is ``None``, no ``peers`` store
        holds its refresh grant, ``renewal_blocked()`` -- called
        immediately before the request -- is ``None`` and the store
        still holds the grant it was read with."""
        ...


@dataclass(frozen=True, slots=True)
class CapacityRow:
    profile_alias: str
    model: str
    state: str
    observed_at: datetime
    resets_at: datetime | None
    limit_kind: str | None
    account_alias: str
    used_percent: int
    source: str = CAPACITY_SOURCE


@dataclass(frozen=True, slots=True)
class SinkResult:
    written: int
    refused: str | None = None
    #: Rows not written because they would weaken a live authoritative
    #: cap (:func:`_weakens_authoritative_cap`).
    preserved: int = 0
    #: Rows not written because they repeat their slot's newest census
    #: row (same ``observed_at`` and ``state``;
    #: :func:`_repeats_newest_census_row`).
    unchanged: int = 0


class CapacityObservationSink(Protocol):
    def write(self, rows: Sequence[CapacityRow]) -> SinkResult: ...


class GrantAdoptionPort(Protocol):
    """INFRA-608: :class:`~hermes_orchestrator.seat_login_adoption.
    DatabaseGrantAdoption`. Returns an ``AdoptionReport`` (``rows``,
    ``refused``)."""

    def adopt(
        self,
        document: Mapping[str, Any],
        seats: ProfileRegistry,
        oauth_enrolled: Callable[[str], bool],
    ) -> Any: ...


def stored_login_email(config_dir: Path) -> str | None:
    """THE one read the census makes inside a seat directory, live or
    not: ``.claude.json`` ``oauthAccount.emailAddress``. Nothing else of
    the document is kept, and no other file there is opened."""

    try:
        document = json.loads((config_dir / ".claude.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None
    account = document.get("oauthAccount") if isinstance(document, dict) else None
    email = account.get("emailAddress") if isinstance(account, dict) else None
    return email if isinstance(email, str) and email else None


@dataclass(slots=True)
class CensusPorts:
    #: Accounts not enrolled: the canonical store's access-only read.
    canonical_usage: CanonicalUsagePort
    #: INFRA-586 D7: the enrolled-account read, and which accounts are
    #: enrolled for it.
    oauth_usage: OAuthUsagePort
    oauth_enrolled: Callable[[str], bool]
    #: The process list; ``None`` when it could not be read.
    live_processes: Callable[[], LiveProcesses | None]
    sink: CapacityObservationSink
    read_email: Callable[[Path], str | None] = stored_login_email
    #: INFRA-608: adopts a manual ``/login`` as the seat's grant
    #: (:class:`~hermes_orchestrator.seat_login_adoption.
    #: DatabaseGrantAdoption`), from this pass's seat rows. ``None``
    #: adopts nothing.
    grant_adoption: GrantAdoptionPort | None = None
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    monotonic: Callable[[], float] = field(default=time.monotonic)


# ---------------------------------------------------------------------
# Readings and rows (pure)
# ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Reading:
    windows: UsageWindows
    fetched_at: datetime


def reading_from_cache(cache: Mapping[str, Any] | None) -> Reading | None:
    windows = usage_windows_from_cache(cache)
    fetched_at = _parse_time(windows.fetched_at)
    if fetched_at is None:
        return None
    return Reading(windows=_clamped(windows), fetched_at=fetched_at)


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") if value is not None else None


def _clamp_percent(value: int | None) -> int | None:
    """Every meter percentage the census produces lies in 0..100 (the
    ``used_percent`` CHECK): out-of-range values are clamped, so 150
    reads as 100 (capped), never as unknown."""

    return None if value is None else max(0, min(100, value))


def _clamped(windows: UsageWindows) -> UsageWindows:
    return replace(
        windows,
        five_hour_used=_clamp_percent(windows.five_hour_used),
        seven_day_used=_clamp_percent(windows.seven_day_used),
        fable_used=_clamp_percent(windows.fable_used),
    )


def _has_meters(reading: Reading) -> bool:
    windows = reading.windows
    return any(
        value is not None
        for value in (
            windows.five_hour_used,
            windows.seven_day_used,
            windows.fable_used,
        )
    )


def oauth_reading(body: Mapping[str, Any], *, fetched_at: datetime) -> Reading | None:
    """One OAuth usage-endpoint body as a :class:`Reading`, through the
    one cache parser (:func:`reading_from_cache`): the body is read as
    the ``utilization`` object of a ``cachedUsageUtilization`` fetched
    at ``fetched_at`` (the cache and the body share the same top-level
    keys; the Fable meter is ``limits[]`` ``weekly_scoped``)."""

    return reading_from_cache(
        {"fetchedAtMs": int(fetched_at.timestamp() * 1000), "utilization": body}
    )


def capacity_rows(
    *,
    account_alias: str,
    seat_aliases: Sequence[str],
    reading: Reading,
    now: datetime,
) -> list[CapacityRow]:
    """The capacity rows one fresh reading supports, one set per seat
    logged into the account. Two dimensions, as ``capacity_model_for_
    limit_kind`` keys them: the session slot from the five-hour meter,
    and the plain ``fable`` slot from the larger of the seven-day and
    weekly Fable meters. Capped iff at or above 100 with a future
    reset."""

    windows = reading.windows
    dimensions: list[tuple[str | None, int, str | None]] = []
    if windows.five_hour_used is not None:
        dimensions.append(
            (SESSION_LIMIT_KIND, windows.five_hour_used, windows.five_hour_resets_at)
        )
    weekly = [
        (used, resets)
        for used, resets in (
            (windows.seven_day_used, windows.seven_day_resets_at),
            (windows.fable_used, windows.fable_resets_at),
        )
        if used is not None
    ]
    if weekly:
        used, resets = max(weekly, key=lambda item: item[0])
        dimensions.append((None, used, resets))
    rows: list[CapacityRow] = []
    for limit_kind, used, resets in dimensions:
        resets_at = _parse_time(resets)
        capped = used >= 100 and resets_at is not None and resets_at > now
        for seat_alias in seat_aliases:
            rows.append(
                CapacityRow(
                    profile_alias=seat_alias,
                    model=capacity_model_for_limit_kind("fable", limit_kind),
                    state="capped" if capped else "available",
                    observed_at=reading.fetched_at,
                    resets_at=resets_at if capped else None,
                    limit_kind=limit_kind,
                    account_alias=account_alias,
                    used_percent=used,
                )
            )
    return rows


# ---------------------------------------------------------------------
# The census pass
# ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CensusSettings:
    budget_seconds: float = DEFAULT_BUDGET_SECONDS
    read_timeout_seconds: float = DEFAULT_READ_TIMEOUT_SECONDS


@dataclass(frozen=True, slots=True)
class CensusInputs:
    accounts: AccountRegistry
    seats: ProfileRegistry
    #: ``(kind, alias, config_dir) -> True`` while an active invocation
    #: fence names that store.
    fenced: Callable[[str, str, Path], bool]
    #: ``(kind, alias, config_dir) -> True`` while a ``credential_renewal``
    #: claim or unsettled trigger intent holds that store's grant
    #: (:func:`renewal_claim_check`). Asked immediately before a refresh
    #: request, never earlier; raising refuses the refresh.
    renewal_claim_open: Callable[[str, str, Path], bool] = lambda *_args: False
    #: Seat alias -> its live sessions (:func:`live_sessions`).
    sessions: Mapping[str, Sequence[Mapping[str, str | None]]] = field(
        default_factory=dict
    )
    #: The previous run's rows by account alias (``last_ok_at`` only).
    previous: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CensusResult:
    document: dict[str, Any]
    capacity_rows: tuple[CapacityRow, ...]


def _real(path: Path) -> str:
    return os.path.realpath(path)


def _grant_digest(refresh_token: str) -> str:
    """sha256 of a refresh grant: compared, never printed or kept."""

    return hashlib.sha256(refresh_token.encode("utf-8")).hexdigest()


def _account_email_index(
    logins: Mapping[str, Mapping[str, str | None]],
) -> dict[str, list[str]]:
    index: dict[str, list[str]] = {}
    for alias, login in logins.items():
        email = login.get("email")
        if email:
            index.setdefault(email.casefold(), []).append(alias)
    return index


def run_census_pass(
    inputs: CensusInputs, ports: CensusPorts, settings: CensusSettings
) -> CensusResult:
    started = ports.monotonic()
    now = ports.now()
    live = ports.live_processes()
    live_raw = sorted(live.config_dirs) if live is not None else []
    #: realpath -> every raw spelling a live process uses for it.
    live_spellings: dict[str, list[str]] = {}
    for raw in live_raw:
        live_spellings.setdefault(os.path.realpath(raw), []).append(raw)
    live_dirs = frozenset(live_spellings)
    # A parsed value that is not an existing directory (a path with a
    # space, cut short by the ``ps`` parse) may hide a live canonical
    # directory or name the wrong item: no refresh this run.
    unresolved_live = sorted(
        {
            _config_dir_fingerprint(Path(os.path.realpath(raw)))
            for raw in live_raw
            if not os.path.isdir(raw)
        }
    )

    def remaining() -> float:
        return settings.budget_seconds - (ports.monotonic() - started)

    accounts = list(inputs.accounts.accounts)
    logins = {
        account.alias: _login_display(
            account.config_dir, email_only=_real(account.config_dir) in live_dirs
        )
        for account in accounts
    }
    by_email = _account_email_index(logins)

    # Seat attribution by stored login e-mail.
    seats: list[dict[str, Any]] = []
    attributed: dict[str, list[str]] = {}
    for profile in inputs.seats.profiles:
        try:
            email = ports.read_email(profile.config_dir)
        except Exception:  # an unreadable seat login is a typed reason
            email = None
        matches = by_email.get(email.casefold(), []) if email else []
        if email is None:
            attribution = SeatAttribution.NO_STORED_LOGIN
        elif not matches:
            attribution = SeatAttribution.UNKNOWN_ACCOUNT
        elif len(matches) > 1:
            attribution = SeatAttribution.EMAIL_AMBIGUOUS
        else:
            attribution = SeatAttribution.ATTRIBUTED
            attributed.setdefault(matches[0], []).append(profile.alias)
        process_live = _real(profile.config_dir) in live_dirs
        sessions = [dict(session) for session in inputs.sessions.get(profile.alias, ())]
        seats.append(
            {
                "seat": profile.alias,
                "email": email,
                "account": (
                    matches[0] if attribution is SeatAttribution.ATTRIBUTED else None
                ),
                "attribution": str(attribution),
                "live": process_live or bool(sessions),
                "process_live": process_live,
                "sessions": sessions,
            }
        )
    # Every store that could hold a canonical account's refresh grant.
    registered = [
        *(
            PeerStore(f"seat {profile.alias}", profile.config_dir)
            for profile in inputs.seats.profiles
        ),
        *(
            PeerStore(f"account {account.alias}", account.config_dir)
            for account in accounts
        ),
    ]
    known_labels: dict[str, str] = {}
    for peer in registered:
        assert peer.config_dir is not None
        known_labels.setdefault(_real(peer.config_dir), peer.label)
    looked_up = {str(peer.config_dir) for peer in registered}
    peers = list(registered)
    for real, spellings in sorted(live_spellings.items()):
        label = known_labels.get(real)
        label = (
            f"{label} (live path)"
            if label is not None
            else f"live {_config_dir_fingerprint(Path(real))}"
        )
        # The item is named after the process's own spelling; its
        # normalized and resolved forms are compared too.
        for spelling in dict.fromkeys(
            form for raw in spellings for form in (raw, str(Path(raw)), real)
        ):
            if spelling not in looked_up:
                looked_up.add(spelling)
                peers.append(PeerStore(label, spelling))
        if real not in known_labels:
            # A live directory in neither registry gets a seat row, and
            # nothing inside it is read.
            seats.append(
                {
                    "seat": f"live {_config_dir_fingerprint(Path(real))}",
                    "config_dir": real,
                    "email": None,
                    "account": None,
                    "attribution": str(SeatAttribution.UNREGISTERED_LIVE_DIR),
                    "live": True,
                    "process_live": True,
                    "sessions": [],
                }
            )
    peers.append(PeerStore("default login", None))
    seat_by_alias = {seat["seat"]: seat for seat in seats}

    def census_account(account: Any) -> tuple[dict[str, Any], list[CapacityRow]]:
        alias = account.alias
        own_seats = attributed.get(alias, [])
        last_ok_at = _parse_time(inputs.previous.get(alias, {}).get("last_ok_at"))
        canonical = _real(account.config_dir)
        blocked: tuple[CensusStatus, str] | None = None
        if live is None:
            blocked = (CensusStatus.REFRESH_UNPROVEN, PROCESS_LIST_UNAVAILABLE)
        elif canonical in live_dirs:
            blocked = (
                CensusStatus.CANONICAL_STORE_LIVE,
                "a running claude process uses the canonical store",
            )
        elif unresolved_live:
            blocked = (CensusStatus.REFRESH_UNPROVEN, LIVE_CONFIG_DIR_UNRESOLVED)
        elif inputs.fenced("canonical", alias, account.config_dir):
            blocked = (
                CensusStatus.FENCED_SKIPPED,
                "active credential invocation fence on the canonical store",
            )

        def renewal_blocked() -> tuple[CensusStatus, str] | None:
            # Packet 3: INFRA-388's renewal owner is the one refresher
            # per source store; its claim is read at the last moment.
            try:
                held = inputs.renewal_claim_open("canonical", alias, account.config_dir)
            except Exception:  # an unreadable journal proves nothing
                return (CensusStatus.REFRESH_UNPROVEN, RENEWAL_CLAIM_UNREADABLE)
            return (CensusStatus.REFRESH_UNPROVEN, RENEWAL_CLAIM_OPEN) if held else None

        outcome: OAuthUsageOutcome
        source: str
        if ports.oauth_enrolled(alias):
            source = "oauth_usage"
            if remaining() <= 0:
                outcome = OAuthUsageOutcome(CensusStatus.BUDGET_EXHAUSTED)
            else:
                outcome = ports.oauth_usage.read(
                    alias,
                    timeout_seconds=min(settings.read_timeout_seconds, remaining()),
                )
        else:
            source = "canonical_access"
            if remaining() <= 0:
                outcome = OAuthUsageOutcome(CensusStatus.BUDGET_EXHAUSTED)
            else:
                outcome = ports.canonical_usage.read(
                    account.config_dir,
                    peers=[
                        peer
                        for peer in peers
                        # Only the canonical item itself is skipped: an item is
                        # named after the exact path string, so a symlink or
                        # another spelling of this directory is its own item
                        # and is compared.
                        if peer.config_dir is None
                        or str(peer.config_dir) != str(account.config_dir)
                    ],
                    refresh_blocked=blocked,
                    # A refresh and a GET at most.
                    timeout_seconds=min(2 * settings.read_timeout_seconds, remaining()),
                    renewal_blocked=renewal_blocked,
                )

        status, detail, reading = outcome.status, outcome.detail, outcome.reading
        if status is CensusStatus.OK and (reading is None or not _has_meters(reading)):
            status, detail, reading = CensusStatus.NO_METERS, f"source {source}", None
        account_capacity: list[CapacityRow] = []
        if status is CensusStatus.OK and reading is not None:
            last_ok_at = max(filter(None, (last_ok_at, reading.fetched_at)))
            account_capacity.extend(
                capacity_rows(
                    account_alias=alias,
                    seat_aliases=own_seats,
                    reading=reading,
                    now=now,
                )
            )
        return (
            _account_row(
                alias=alias,
                login=logins[alias],
                status=status,
                detail=detail,
                reading=reading if status in _WITH_NUMBERS else None,
                source=source if status in _WITH_NUMBERS else None,
                refreshed=outcome.refreshed,
                last_ok_at=last_ok_at,
                live_unresolved=unresolved_live,
                seats=[
                    {
                        "seat": seat,
                        "live": seat_by_alias[seat]["live"],
                        "sessions": seat_by_alias[seat]["sessions"],
                    }
                    for seat in own_seats
                ],
            ),
            account_capacity,
        )

    rows: list[dict[str, Any]] = []
    capacity: list[CapacityRow] = []
    for account in accounts:
        try:
            row, account_capacity = census_account(account)
        except Exception as error:  # one account never ends the run
            # Only the exception's type name is kept: its text could
            # carry anything the failing read had in scope.
            row = _account_row(
                alias=account.alias,
                login=logins.get(account.alias, {"email": None, "tier": None}),
                status=CensusStatus.READ_ERROR,
                detail=type(error).__name__,
                reading=None,
                source=None,
                refreshed=False,
                last_ok_at=_parse_time(
                    inputs.previous.get(account.alias, {}).get("last_ok_at")
                ),
                seats=[],
            )
            account_capacity = []
        rows.append(row)
        capacity.extend(account_capacity)

    by_alias = {row["alias"]: row for row in rows}
    for seat in seats:
        _settle_seat(seat, by_alias.get(seat["account"] or ""), now)
    document = {
        "at": _iso(now),
        "process_list": "ok" if live is not None else "unavailable",
        "seats": seats,
        "accounts": rows,
        "warnings": _warnings(rows, seat_by_alias),
    }
    return CensusResult(document=document, capacity_rows=tuple(capacity))


def _settle_seat(
    seat: dict[str, Any], account_row: Mapping[str, Any] | None, now: datetime
) -> None:
    """A seat's usage: its account's row when fresh, else the reason and
    the one command that fixes it."""

    if seat["attribution"] == SeatAttribution.UNREGISTERED_LIVE_DIR:
        seat.update(
            usage_status=None,
            fetched_at=None,
            fresh=False,
            reason=seat["attribution"],
            fix="add this config_dir as a seat in profiles.yaml",
        )
        return
    if seat["attribution"] != SeatAttribution.ATTRIBUTED or account_row is None:
        seat.update(
            usage_status=None,
            fetched_at=None,
            fresh=False,
            reason=seat["attribution"],
            fix="run /login in seat "
            f"{seat['seat']} with the account listed in accounts.yaml",
        )
        return
    fetched = _parse_time(account_row["fetched_at"])
    fresh = (
        account_row["status"] == CensusStatus.OK
        and fetched is not None
        and now - fetched < FRESH_WITHIN
    )
    seat.update(
        usage_status=account_row["status"],
        fetched_at=account_row["fetched_at"],
        fresh=fresh,
        reason=None if fresh else account_row["status"],
        fix=None if fresh else account_row["fix"],
    )


def _warnings(
    rows: Sequence[Mapping[str, Any]], seats: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Every account at or above :data:`WARN_PERCENT` of a weekly meter
    that carries a live seat."""

    warnings: list[dict[str, Any]] = []
    for row in rows:
        weekly = [
            value
            for value in (row["week_all"], row["week_fable"])
            if isinstance(value, int)
        ]
        live = [seat["seat"] for seat in row["seats"] if seats[seat["seat"]]["live"]]
        if weekly and max(weekly) >= WARN_PERCENT and live:
            warnings.append(
                {
                    "account": row["alias"],
                    "week_all": row["week_all"],
                    "week_fable": row["week_fable"],
                    "live_seats": live,
                }
            )
    return warnings


def _account_row(
    *,
    alias: str,
    login: Mapping[str, str | None],
    status: CensusStatus,
    detail: str | None,
    reading: Reading | None,
    source: str | None,
    refreshed: bool,
    last_ok_at: datetime | None,
    seats: list[dict[str, Any]],
    live_unresolved: Sequence[str] = (),
) -> dict[str, Any]:
    windows = reading.windows if reading is not None else None
    return {
        "alias": alias,
        "email": login.get("email"),
        "tier": login.get("tier"),
        "status": str(status),
        "status_detail": detail,
        "fix": fix_command(status, alias, detail, live_unresolved=live_unresolved),
        "session": windows.five_hour_used if windows else None,
        "session_resets": windows.five_hour_resets_at if windows else None,
        "week_all": windows.seven_day_used if windows else None,
        "week_all_resets": windows.seven_day_resets_at if windows else None,
        "week_fable": windows.fable_used if windows else None,
        "week_fable_resets": windows.fable_resets_at if windows else None,
        "fetched_at": _iso(reading.fetched_at) if reading else None,
        "source": source,
        "refreshed": refreshed,
        "last_ok_at": _iso(last_ok_at),
        "seats": seats,
    }


def _login_display(config_dir: Path, *, email_only: bool) -> dict[str, str | None]:
    """The canonical login artifact's e-mail (what seats are matched
    to) and tier (display only). ``email_only`` (a running ``claude``
    process uses the canonical directory): the one field the census may
    read inside a live directory, so no tier."""

    try:
        document = json.loads((config_dir / ".claude.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {"email": None, "tier": None}
    account = document.get("oauthAccount") if isinstance(document, dict) else None
    if not isinstance(account, dict):
        return {"email": None, "tier": None}
    email = account.get("emailAddress")
    tier = account.get("organizationRateLimitTier")
    if isinstance(tier, str) and "_" in tier:
        tier = tier.rsplit("_", 1)[1]
    return {
        "email": email if isinstance(email, str) and email else None,
        "tier": tier if isinstance(tier, str) and not email_only else None,
    }


def _session_text(sessions: Sequence[Mapping[str, Any]], live: bool) -> str:
    if sessions:
        return ", ".join(
            "/".join(
                str(part)
                for part in (
                    session.get("role"),
                    session.get("project"),
                    session.get("session"),
                )
                if part
            )
            for session in sessions
        )
    return "live (no project cell)" if live else "idle"


def render_markdown(document: Mapping[str, Any]) -> str:
    def cell(value: object) -> str:
        if not isinstance(value, int):
            return "?"
        return f"{value}%" + (" ⚠" if value >= WARN_PERCENT else "")

    lines = [f"# Account usage — {document['at']}", ""]
    if document.get("process_list") == "unavailable":
        lines += ["**process list unavailable: no canonical store refreshed**", ""]
    for warning in document.get("warnings", []):
        lines.append(
            f"⚠ **{warning['account']}** is at "
            f"{max(v for v in (warning['week_all'], warning['week_fable']) if v)}% "
            f"of its week with live seat(s) {', '.join(warning['live_seats'])}"
        )
    if document.get("warnings"):
        lines.append("")
    lines += [
        "| seat | account | stored login | live session | usage | fix |",
        "|---|---|---|---|---|---|",
    ]
    for seat in document.get("seats", []):
        usage = (
            f"ok ({seat['fetched_at']})"
            if seat.get("fresh")
            else f"**{seat.get('reason')}**"
        )
        lines.append(
            f"| {seat['seat']} | {seat['account'] or '—'} | {seat['email'] or '—'} "
            f"| {_session_text(seat['sessions'], seat['process_live'])} "
            f"| {usage} | {seat.get('fix') or ''} |"
        )
    adoptions = (document.get("grant_adoptions") or {}).get("rows") or []
    adopted = [row for row in adoptions if row.get("outcome") == "adopted"]
    if adopted:
        lines.append("")
    for row in adopted:
        broken = row.get("separation_violations") or []
        lines.append(
            f"**login adopted**: seat {row['seat']} {row['project']} "
            f"{row['role']} grant {row['from']} -> {row['to']}"
            + (
                " (separation rule broken: "
                + ", ".join(item["role"] for item in broken)
                + ")"
                if broken
                else ""
            )
        )
    lines += [
        "",
        "| account | tier | status | session | session resets | week (all) "
        "| week resets | week (Fable) | Fable resets | seats | fix |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in document["accounts"]:
        seats = ", ".join(seat["seat"] for seat in row["seats"]) or "—"
        status = row["status"]
        if row["status_detail"]:
            status = f"{status} ({row['status_detail']})"
        if row.get("refreshed"):
            status = f"{status}, refreshed"
        if row["status"] not in _WITH_NUMBERS:
            last = row["last_ok_at"] or "never"
            lines.append(
                f"| {row['alias']} | {row['tier'] or '?'} | **{status}** "
                f"| | | | | | last ok {last} | {seats} | {row['fix'] or ''} |"
            )
            continue
        lines.append(
            f"| {row['alias']} | {row['tier'] or '?'} | {status} "
            f"| {cell(row['session'])} | {row['session_resets'] or '—'} "
            f"| {cell(row['week_all'])} | {row['week_all_resets'] or '—'} "
            f"| {cell(row['week_fable'])} | {row['week_fable_resets'] or '—'} "
            f"| {seats} | |"
        )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------


def _write_text_atomic(path: Path, text: str) -> None:
    """Write-then-rename (the ``native_supervisor._write_json_atomic``
    pattern): a crash leaves the previous file or the new one, never a
    truncated one. The temporary file is removed on any failure."""

    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def write_outputs(out_dir: Path, document: Mapping[str, Any]) -> None:
    """``latest.json`` and ``latest.md`` are replaced atomically;
    ``history.jsonl`` is appended to."""

    out_dir.mkdir(parents=True, exist_ok=True)
    _write_text_atomic(out_dir / "latest.json", json.dumps(document, indent=1))
    with (out_dir / "history.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(document) + "\n")
    _write_text_atomic(out_dir / "latest.md", render_markdown(document))


def load_previous(out_dir: Path) -> dict[str, Mapping[str, Any]]:
    """The previous run's rows by alias. Only their ``last_ok_at`` is
    read; no number is ever carried forward."""

    try:
        document = json.loads((out_dir / "latest.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    accounts = document.get("accounts") if isinstance(document, dict) else None
    if not isinstance(accounts, list):
        return {}
    return {
        str(row["alias"]): row
        for row in accounts
        if isinstance(row, dict) and isinstance(row.get("alias"), str)
    }


# ---------------------------------------------------------------------
# Read-only database facts
# ---------------------------------------------------------------------


def fence_check(database: Any, now: datetime) -> Callable[[str, str, Path], bool]:
    """The census's read of ``credential_invocation_fences``: THE
    predicate ``account_switch._refuse_if_invocation_fenced`` runs
    (:func:`account_switch.invocation_fence_active`), on the census's
    read-only connection."""

    def fenced(kind: str, alias: str, config_dir: Path) -> bool:
        return invocation_fence_active(
            database,
            alias_kind=kind,
            alias=alias,
            config_dir_fingerprint=_config_dir_fingerprint(config_dir),
            now=now,
        )

    return fenced


def renewal_claim_check(
    database: Any, now: Callable[[], datetime]
) -> Callable[[str, str, Path], bool]:
    """The census's read of INFRA-388's renewal journal, on its read-only
    connection: whether ``credential_renewal`` holds the grant of store
    ``(kind, alias, config_dir)`` right now. The aggregate id is
    credential_renewal's own (:func:`credential_renewal._aggregate_id`),
    and the two reads are its own queries:

    - an unsettled ``trigger_intended`` (no ``trigger_landed`` /
      ``trigger_abandoned`` names it) holds the grant whatever its
      deadline -- an invocation may still begin or land;
    - the newest open ownership event (``claimed`` / ``takeover`` /
      ``renewed`` not closed by a later ``released``; a ``completed``
      or a typed refusal is always journaled with its ``released``)
      holds it while its ``expires_at`` is ahead of ``now()``, or when
      that is unparseable (fail closed)."""

    def held(kind: str, alias: str, config_dir: Path) -> bool:
        aggregate_id = credential_renewal._aggregate_id(kind, alias, config_dir)
        pending = credential_renewal._pending_trigger_intent(database, aggregate_id)
        if pending is not None:
            return True
        owner = credential_renewal._newest_open_claim(database, aggregate_id)
        if owner is None:
            return False
        payload = credential_renewal._payload(owner["payload_json"])
        expires = _parse_time(payload.get("expires_at"))
        return expires is None or now() < expires

    return held


_REVIEWER_CELL_PREFIX = "reviewer-seat:"


def live_sessions(database: Any) -> dict[str, list[dict[str, str | None]]]:
    """Seat alias -> the live sessions the harness records in it: each
    ``project_cells`` row in ``dashboard_sources._ACTIVE_CELL_STATES``
    that names a seat (role: its ``lane_role``), united with each
    ``state = 'active'`` ``worker_bindings`` row (a reviewer seat,
    ``reviewer-seat:<project>``, has only the latter). A seat with a
    running ``claude`` process and none of these rows (the Coordinator)
    is still live -- that comes from the process list, not from here."""

    placeholders = ", ".join("?" for _ in _ACTIVE_CELL_STATES)
    cells = {
        str(row["cell_id"]): row
        for row in database.execute(
            "SELECT cell_id, project_key, lane_role, profile_alias, session_id "
            f"FROM project_cells WHERE state IN ({placeholders})",
            tuple(_ACTIVE_CELL_STATES),
        ).fetchall()
    }
    found: dict[tuple[str, str], dict[str, str | None]] = {}

    def add(
        seat: object, cell_id: str, session: object, project: object, role: object
    ) -> None:
        if seat is None:
            return
        key = (str(seat), cell_id)
        entry = found.setdefault(
            key,
            {
                "session": None,
                "project": None if project is None else str(project),
                "role": None if role is None else str(role),
                "cell_id": cell_id,
            },
        )
        if entry["session"] is None and session is not None:
            entry["session"] = str(session)[:8]

    for cell_id, row in cells.items():
        add(
            row["profile_alias"],
            cell_id,
            row["session_id"],
            row["project_key"],
            row["lane_role"],
        )
    for row in database.execute(
        "SELECT cell_id, profile_alias, session_id FROM worker_bindings "
        "WHERE state = 'active'"
    ).fetchall():
        cell_id = str(row["cell_id"])
        cell = cells.get(cell_id)
        if cell is not None:
            project, role = cell["project_key"], cell["lane_role"]
        elif cell_id.startswith(_REVIEWER_CELL_PREFIX):
            project, role = cell_id[len(_REVIEWER_CELL_PREFIX) :], "reviewer"
        else:
            project, role = None, None
        add(row["profile_alias"], cell_id, row["session_id"], project, role)
    sessions: dict[str, list[dict[str, str | None]]] = {}
    for (seat, _cell), entry in sorted(found.items()):
        sessions.setdefault(seat, []).append(entry)
    return sessions


# ---------------------------------------------------------------------
# Default port implementations
# ---------------------------------------------------------------------

_CONFIG_DIR_IN_ENV = re.compile(r"(?:^|\s)CLAUDE_CONFIG_DIR=(\S+)")


def process_list_live_claude(
    *, run: Callable[..., Any] = subprocess.run, timeout_seconds: float = 10.0
) -> LiveProcesses | None:
    """Default ``live_processes`` port: one ``ps -E -ww -axo command=``
    (each process's argv followed by its environment), keeping every
    process whose argv[0] basename is ``claude`` and its
    ``CLAUDE_CONFIG_DIR``. Every match on a line counts (a stray one in
    argv only makes one more directory live, which only blocks a
    refresh). ``None`` when ``ps`` fails. The output is parsed in memory
    and never logged or kept: a process environment can hold secrets."""

    try:
        result = run(
            ["ps", "-E", "-ww", "-axo", "command="],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return live_claude_from_ps(result.stdout)


def live_claude_from_ps(text: str) -> LiveProcesses:
    """Every ``CLAUDE_CONFIG_DIR`` of a ``claude`` process, verbatim (see
    :attr:`LiveProcesses.config_dirs`). A ``claude`` process with none
    uses the default login, which is always a refresh peer anyway."""

    dirs: set[str] = set()
    for line in text.splitlines():
        words = line.split(None, 1)
        if not words or os.path.basename(words[0]) != "claude":
            continue
        dirs.update(_CONFIG_DIR_IN_ENV.findall(line))
    return LiveProcesses(config_dirs=frozenset(dirs))


class KeychainOAuthCredentials:
    """Default :class:`OAuthCredentialStorePort` over
    :class:`account_switch.SecurityCommandCredentialStore`'s public
    ``read_item`` (only exit 44 is absence) and ``replace_oauth`` (one
    ``security -i`` write on stdin, compare-and-set on the stored grant,
    confirmed by a read-back)."""

    def __init__(self, store: SecurityCommandCredentialStore | None = None) -> None:
        self._store = store or SecurityCommandCredentialStore()

    def read(self, config_dir: Path | str | None) -> dict[str, Any] | None:
        item = self._store.read_item(config_dir)
        oauth = item.get("claudeAiOauth") if item is not None else None
        return dict(oauth) if isinstance(oauth, dict) else None

    def rewritable(self, config_dir: Path) -> bool:
        return self._store.rewritable(config_dir)

    def replace(
        self,
        config_dir: Path,
        credential: Mapping[str, Any],
        *,
        expected_refresh_sha256: str,
    ) -> None:
        self._store.replace_oauth(
            config_dir, credential, expected_refresh_sha256=expected_refresh_sha256
        )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: following one would re-send the bearer
    token (or a refresh grant) to wherever the ``Location`` points. A
    3xx then surfaces as an :class:`urllib.error.HTTPError`."""

    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def _no_redirect_urlopen(request: urllib.request.Request, *, timeout: float) -> Any:
    return urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout)


def _is_timeout(error: BaseException) -> bool:
    if isinstance(error, TimeoutError):
        return True
    return isinstance(error, urllib.error.URLError) and isinstance(
        error.reason, TimeoutError
    )


def _json_body(raw: object) -> dict[str, Any] | None:
    try:
        body = json.loads(raw)  # type: ignore[arg-type]
    except (ValueError, TypeError, UnicodeDecodeError):
        return None
    return body if isinstance(body, dict) else None


class OAuthAccountUsageRead:
    """Default :class:`OAuthUsagePort` (INFRA-586 D7): one sequential,
    no-retry GET of :data:`OAUTH_USAGE_ENDPOINT` per call, bearing the
    account's own stored setup token (:class:`AccountCredentialStore`,
    INFRA-587). :meth:`read_with_token` is the same GET for a token the
    caller holds (:class:`CanonicalAccessRead`'s access-only copy).

    The token is never assigned anywhere but the request -- not to
    ``self``, not into an exception, not into the outcome. A failure
    reports only an HTTP status or a typed reason; the response body is
    parsed defensively and any shape this module cannot make sense of is
    a typed refusal, never a raised exception. No exception's text is
    ever kept (``http.client`` puts a rejected header value -- the token
    -- into its ``ValueError``). A redirect is never followed
    (:class:`_NoRedirect`). ``timeout_seconds`` is urllib's
    per-blocking-socket-operation timeout."""

    def __init__(
        self,
        credentials: AccountCredentialStore | None = None,
        *,
        urlopen: Callable[..., Any] = _no_redirect_urlopen,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._credentials = credentials
        self._urlopen = urlopen
        self._now = now

    def read(self, alias: str, *, timeout_seconds: float) -> OAuthUsageOutcome:
        try:
            assert self._credentials is not None
            token = self._credentials.read(alias)
        except Exception:  # never the store's text; it may name the item
            return OAuthUsageOutcome(
                CensusStatus.CREDENTIAL_UNAVAILABLE, "enrolled_token_unreadable"
            )
        return self.read_with_token(token, timeout_seconds=timeout_seconds)

    def read_with_token(
        self, token: str, *, timeout_seconds: float
    ) -> OAuthUsageOutcome:
        if timeout_seconds <= 0:
            return OAuthUsageOutcome(CensusStatus.OAUTH_READ_TIMEOUT, "no_time_left")
        request = urllib.request.Request(
            OAUTH_USAGE_ENDPOINT,
            headers={
                "Authorization": f"Bearer {token}",
                "anthropic-beta": _OAUTH_USAGE_BETA,
                "User-Agent": _OAUTH_USAGE_USER_AGENT,
            },
        )
        try:
            with self._urlopen(request, timeout=timeout_seconds) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            code = error.code
            with contextlib.suppress(Exception):  # closing is best effort
                error.close()
            if code in (401, 403):
                status = CensusStatus.OAUTH_UNAUTHORIZED
            elif code == 429:
                status = CensusStatus.OAUTH_RATE_LIMITED
            else:
                status = CensusStatus.OAUTH_READ_FAILED
            return OAuthUsageOutcome(status, f"http_{code}")
        except Exception as error:  # one account never ends the run
            # Only the type is classified; the exception's own text is
            # never inspected or kept -- it can embed the request.
            if _is_timeout(error):
                return OAuthUsageOutcome(CensusStatus.OAUTH_READ_TIMEOUT, "timeout")
            return OAuthUsageOutcome(
                CensusStatus.OAUTH_READ_FAILED, f"transport_{type(error).__name__}"
            )
        try:
            body = json.loads(raw)
        except (ValueError, TypeError, UnicodeDecodeError):
            return OAuthUsageOutcome(CensusStatus.OAUTH_READ_FAILED, "malformed_json")
        if not isinstance(body, dict):
            return OAuthUsageOutcome(CensusStatus.OAUTH_READ_FAILED, "malformed_body")
        reading = oauth_reading(body, fetched_at=self._now())
        if reading is None:
            return OAuthUsageOutcome(CensusStatus.OAUTH_READ_FAILED, "malformed_body")
        if not _has_meters(reading):
            return OAuthUsageOutcome(CensusStatus.NO_METERS, "no_usage_meters")
        return OAuthUsageOutcome(CensusStatus.OK, reading=reading)


@dataclass(frozen=True, slots=True)
class RefreshOutcome:
    status: CensusStatus
    detail: str | None = None
    #: The refreshed ``claudeAiOauth`` object; set only when OK. Never
    #: printed (``repr=False``).
    credential: dict[str, Any] | None = field(default=None, repr=False)


class OAuthTokenRefresh:
    """One ``grant_type=refresh_token`` POST to
    :data:`OAUTH_TOKEN_ENDPOINT`, never retried, never redirected. It
    returns the refreshed credential (the old one's fields, with the new
    access token, the new refresh grant when one is issued, and the new
    expiry) and nothing about the exchange but an HTTP status or a typed
    reason. Neither grant is ever kept anywhere but the returned value."""

    def __init__(
        self,
        *,
        urlopen: Callable[..., Any] = _no_redirect_urlopen,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._urlopen = urlopen
        self._now = now

    def refresh(
        self, credential: Mapping[str, Any], *, timeout_seconds: float
    ) -> RefreshOutcome:
        if timeout_seconds <= 0:
            return RefreshOutcome(CensusStatus.REFRESH_FAILED, "no_time_left")
        request = urllib.request.Request(
            OAUTH_TOKEN_ENDPOINT,
            data=json.dumps(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": credential["refreshToken"],
                    "client_id": OAUTH_CLIENT_ID,
                }
            ).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "User-Agent": _OAUTH_USAGE_USER_AGENT,
            },
            method="POST",
        )
        try:
            with self._urlopen(request, timeout=timeout_seconds) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            code = error.code
            with contextlib.suppress(Exception):
                error.close()
            if code in (400, 401, 403):
                return RefreshOutcome(CensusStatus.GRANT_REVOKED, f"http_{code}")
            if code == 429:
                return RefreshOutcome(CensusStatus.OAUTH_RATE_LIMITED, f"http_{code}")
            return RefreshOutcome(CensusStatus.REFRESH_FAILED, f"http_{code}")
        except Exception as error:
            if _is_timeout(error):
                return RefreshOutcome(CensusStatus.REFRESH_FAILED, "timeout")
            return RefreshOutcome(
                CensusStatus.REFRESH_FAILED, f"transport_{type(error).__name__}"
            )
        body = _json_body(raw)
        access = body.get("access_token") if body else None
        expires_in = body.get("expires_in") if body else None
        if (
            not isinstance(access, str)
            or not access
            or isinstance(expires_in, bool)
            or not isinstance(expires_in, int | float)
            or expires_in <= 0
        ):
            # A 2xx: the server has probably rotated the grant already.
            return RefreshOutcome(CensusStatus.REFRESH_NOT_SAVED, "malformed_body")
        assert body is not None
        refreshed = dict(credential)
        refreshed["accessToken"] = access
        grant = body.get("refresh_token")
        if isinstance(grant, str) and grant:
            refreshed["refreshToken"] = grant
        refreshed["expiresAt"] = int(
            (self._now() + timedelta(seconds=float(expires_in))).timestamp() * 1000
        )
        scope = body.get("scope")
        if isinstance(scope, str) and scope:
            refreshed["scopes"] = scope.split()
        return RefreshOutcome(CensusStatus.OK, credential=refreshed)


def access_only(credential: Mapping[str, Any]) -> dict[str, Any]:
    """The access-only copy of a stored login: every refresh-grant field
    (``account_switch._REFRESH_ONLY_FIELDS``) stripped. It lives in
    memory only; nothing ever writes it."""

    return {
        key: value
        for key, value in credential.items()
        if key not in _REFRESH_ONLY_FIELDS
    }


class CanonicalAccessRead:
    """Default :class:`CanonicalUsagePort` (INFRA-602): every account not
    enrolled is read the same way, through an access-only copy of its
    canonical store (:func:`access_only`) -- a usage GET bearing a valid
    access token cannot rotate or revoke anything.

    When the access token is expired (or expires within
    :data:`REFRESH_MARGIN`) and the caller has not blocked a refresh,
    the canonical refresh grant is refreshed only after its sha256 has
    been compared with every ``peers`` store's (any peer read that fails
    for a reason other than definite absence refuses
    ``refresh_unproven``; a match refuses ``grant_shared`` and names the
    peer), and the canonical item has been shown to survive a verbatim
    ``security -i`` rewrite (else ``refresh_unsavable``). A proven-safe
    refresh is written to the canonical store alone, in one replace that
    compares the stored grant first and reads the item back after, BEFORE
    the refreshed access token is used; any failure there is
    ``refresh_not_saved``. A refusal writes nothing."""

    def __init__(
        self,
        store: OAuthCredentialStorePort,
        *,
        usage: OAuthAccountUsageRead,
        refresh: OAuthTokenRefresh,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._store = store
        self._usage = usage
        self._refresh = refresh
        self._now = now

    def _fresh(self, credential: Mapping[str, Any]) -> bool:
        if credential.get("expiresAt") is None:
            return True
        expires_at = _expires_at_datetime(credential)
        return expires_at is not None and expires_at - self._now() >= REFRESH_MARGIN

    def read(
        self,
        config_dir: Path,
        *,
        peers: Sequence[PeerStore],
        refresh_blocked: tuple[CensusStatus, str] | None,
        timeout_seconds: float,
        renewal_blocked: Callable[[], tuple[CensusStatus, str] | None] = (lambda: None),
    ) -> OAuthUsageOutcome:
        try:
            credential = self._store.read(config_dir)
        except Exception:  # never the store's text
            return OAuthUsageOutcome(
                CensusStatus.CREDENTIAL_UNAVAILABLE, "canonical_store_unreadable"
            )
        access = access_only(credential) if credential else {}
        token = access.get("accessToken")
        if not isinstance(token, str) or not token:
            return OAuthUsageOutcome(
                CensusStatus.CREDENTIAL_UNAVAILABLE, "no_access_token"
            )
        if self._fresh(access):
            return self._usage.read_with_token(token, timeout_seconds=timeout_seconds)
        assert credential is not None
        if refresh_blocked is not None:
            return OAuthUsageOutcome(*refresh_blocked)
        grant = credential.get("refreshToken")
        if not isinstance(grant, str) or not grant:
            return OAuthUsageOutcome(CensusStatus.TOKEN_EXPIRED, "no_refresh_grant")
        digest = _grant_digest(grant)
        for peer in peers:
            try:
                # ``None`` only on definite absence; any other failure
                # raises (never read as "does not hold it").
                held = self._store.read(peer.config_dir)
            except Exception:
                return OAuthUsageOutcome(
                    CensusStatus.REFRESH_UNPROVEN, f"{peer.label} unreadable"
                )
            peer_grant = held.get("refreshToken") if held else None
            if isinstance(peer_grant, str) and _grant_digest(peer_grant) == digest:
                return OAuthUsageOutcome(CensusStatus.GRANT_SHARED, peer.label)
        try:
            rewritable = self._store.rewritable(config_dir)
        except Exception:
            return OAuthUsageOutcome(
                CensusStatus.CREDENTIAL_UNAVAILABLE, "canonical_store_unreadable"
            )
        if not rewritable:
            # Refused BEFORE the POST: the grant is never rotated into a
            # store that could not be saved verbatim.
            return OAuthUsageOutcome(
                CensusStatus.REFRESH_UNSAVABLE, "item_not_stdin_safe"
            )
        # Immediately before the request: the renewal owner's claim
        # (packet 3), then the canonical grant itself (packet 1). A
        # concurrent refresher that rotated the grant since the first
        # read is caught here, so the rotated-away grant is never sent.
        renewal = renewal_blocked()
        if renewal is not None:
            return OAuthUsageOutcome(*renewal)
        try:
            current = self._store.read(config_dir)
        except Exception:
            return OAuthUsageOutcome(
                CensusStatus.CREDENTIAL_UNAVAILABLE, "canonical_store_unreadable"
            )
        current_grant = current.get("refreshToken") if current else None
        if not isinstance(current_grant, str) or _grant_digest(current_grant) != digest:
            return OAuthUsageOutcome(
                CensusStatus.REFRESH_UNPROVEN, CANONICAL_GRANT_CHANGED
            )
        outcome = self._refresh.refresh(credential, timeout_seconds=timeout_seconds / 2)
        if outcome.status is not CensusStatus.OK or outcome.credential is None:
            return OAuthUsageOutcome(outcome.status, outcome.detail)
        try:
            self._store.replace(
                config_dir, outcome.credential, expected_refresh_sha256=digest
            )
        except CredentialGrantChanged:
            return OAuthUsageOutcome(
                CensusStatus.REFRESH_NOT_SAVED, CANONICAL_GRANT_CHANGED
            )
        except CredentialGrantUnreadable:
            return OAuthUsageOutcome(
                CensusStatus.REFRESH_NOT_SAVED, "canonical_grant_unreadable"
            )
        except CredentialPayloadNotStdinSafe:
            return OAuthUsageOutcome(
                CensusStatus.REFRESH_NOT_SAVED, "refreshed_item_not_stdin_safe"
            )
        except CredentialReplaceRefused:
            return OAuthUsageOutcome(
                CensusStatus.REFRESH_NOT_SAVED, "canonical_item_absent"
            )
        except CredentialWriteUnconfirmed:
            return OAuthUsageOutcome(
                CensusStatus.REFRESH_NOT_SAVED, "canonical_store_write_unconfirmed"
            )
        except Exception:
            return OAuthUsageOutcome(
                CensusStatus.REFRESH_NOT_SAVED, "canonical_store_write_failed"
            )
        read = self._usage.read_with_token(
            outcome.credential["accessToken"], timeout_seconds=timeout_seconds / 2
        )
        return replace(read, refreshed=True)


def _oauth_enrolled(store: AccountCredentialStore) -> Callable[[str], bool]:
    """:class:`CensusPorts`'s ``oauth_enrolled`` for the production
    composition: whether ``alias`` has an enrolled OAuth credential,
    probed WITHOUT ever reading the credential itself. A probe failure
    reads as "not enrolled" -- the account is then read through its
    canonical store rather than the pass failing."""

    def enrolled(alias: str) -> bool:
        try:
            return bool(store.exists(alias))
        except (KeychainReadError, OSError):
            return False

    return enrolled


def _weakens_authoritative_cap(
    connection: sqlite3.Connection, row: CapacityRow, now: datetime
) -> bool:
    """True when census ``row`` must not be written. The capacity reader
    is newest-row-wins per ``(profile_alias, model)``
    (``ProfileCapacityEvidence.latest``), so the census row is judged
    against the slot's newest NON-census row (a provider, watchdog,
    switch or operator observation), never against an earlier census
    row that may itself sit on top of a live cap. It is not written when
    that row:

    - was observed after the census reading was fetched, whatever its
      state (a newer observation is never superseded by older data);
    - is a ``monthly_spend`` or horizonless cap (only a newer
      authoritative observation clears those);
    - is a cap whose ``resets_at`` is still ahead -- unless the census
      row is itself ``capped`` reaching at least as far (it
      strengthens, never weakens).

    Read in the SAME ``BEGIN IMMEDIATE`` as the insert, so no row can
    land in between."""

    newest = connection.execute(
        "SELECT state, observed_at, resets_at, limit_kind "
        "FROM profile_capacity_observations "
        "WHERE profile_alias = ? AND model = ? AND source != ? "
        "ORDER BY observation_id DESC LIMIT 1",
        (row.profile_alias, row.model, CAPACITY_SOURCE),
    ).fetchone()
    if newest is None:
        return False
    state, observed_raw, resets_raw, limit_kind = tuple(newest)
    observed = _parse_time(observed_raw)
    if observed is not None and observed > row.observed_at:
        return True
    if state != "capped":
        return False
    cap_resets = _parse_time(resets_raw)
    if limit_kind == "monthly_spend" or cap_resets is None:
        return True
    if (
        row.state == "capped"
        and row.resets_at is not None
        and row.resets_at >= cap_resets
    ):
        return False
    return cap_resets > now


def _repeats_newest_census_row(
    connection: sqlite3.Connection, row: CapacityRow
) -> bool:
    """True when the slot's newest census row already records this
    reading: the same ``observed_at`` and ``state`` (INFRA-586 decision
    13). A replayed cache reading then adds no row, so the table grows
    only when a reading changes."""

    newest = connection.execute(
        "SELECT state, observed_at FROM profile_capacity_observations "
        "WHERE profile_alias = ? AND model = ? AND source = ? "
        "ORDER BY observation_id DESC LIMIT 1",
        (row.profile_alias, row.model, CAPACITY_SOURCE),
    ).fetchone()
    return (
        newest is not None
        and str(newest[0]) == row.state
        and _parse_time(newest[1]) == row.observed_at
    )


def _insert_capacity_row(connection: sqlite3.Connection, row: CapacityRow) -> None:
    """THE one spot a census capacity row is written (migration 0139
    columns ``account_alias`` and ``used_percent``)."""

    connection.execute(
        "INSERT INTO profile_capacity_observations("
        "profile_alias, model, state, source, observed_at, resets_at, "
        "limit_kind, account_alias, used_percent) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            row.profile_alias,
            row.model,
            row.state,
            row.source,
            row.observed_at.isoformat(),
            row.resets_at.isoformat() if row.resets_at else None,
            row.limit_kind,
            row.account_alias,
            row.used_percent,
        ),
    )


class DatabaseCapacitySink:
    """Default :class:`CapacityObservationSink`: every row of one run in
    one ``BEGIN IMMEDIATE`` through ``Database.open`` (so the live-
    database guard applies), skipping any row that repeats its slot's
    newest census row (:func:`_repeats_newest_census_row`) and any row
    that would weaken a live authoritative cap
    (:func:`_weakens_authoritative_cap`). A schema that
    refuses a row (a CHECK constraint) or a busy/locked database rolls
    the whole run back and is reported, not raised."""

    def __init__(
        self, db_path: Path, *, now: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self._db_path = db_path
        self._now = now

    def write(self, rows: Sequence[CapacityRow]) -> SinkResult:
        if not rows:
            return SinkResult(written=0)
        from hermes_orchestrator.db import Database, MigrationBlocked

        now = self._now()
        written = preserved = unchanged = 0
        database: Database | None = None
        try:
            database = Database.open(self._db_path)
            with database.transaction() as connection:
                for row in rows:
                    if _repeats_newest_census_row(connection, row):
                        unchanged += 1
                        continue
                    if _weakens_authoritative_cap(connection, row, now):
                        preserved += 1
                        continue
                    _insert_capacity_row(connection, row)
                    written += 1
        except sqlite3.IntegrityError as error:
            return SinkResult(written=0, refused=f"capacity_schema_refused: {error}")
        except (sqlite3.OperationalError, MigrationBlocked) as error:
            # Busy/locked past the busy timeout: this run's rows are
            # dropped (the next pass writes fresh ones), the outputs
            # are still written.
            return SinkResult(
                written=0, refused=f"capacity_db_unavailable: {type(error).__name__}"
            )
        finally:
            if database is not None:
                database.close()
        return SinkResult(written=written, preserved=preserved, unchanged=unchanged)


def build_ports(
    *,
    db_path: Path,
    seats: ProfileRegistry,
    accounts: AccountRegistry,
    read_timeout_seconds: float,
) -> CensusPorts:
    """The production composition. Tests replace this function. Nothing
    here runs a native ``claude``: the only subprocesses are ``ps`` (the
    process list) and ``security`` (Keychain reads, and the one replace
    of a proven-safe refresh)."""

    del seats, accounts, read_timeout_seconds  # carried by the inputs
    from hermes_orchestrator.seat_login_adoption import DatabaseGrantAdoption

    credentials = KeychainAccountCredentials()
    usage = OAuthAccountUsageRead(credentials)
    return CensusPorts(
        canonical_usage=CanonicalAccessRead(
            KeychainOAuthCredentials(), usage=usage, refresh=OAuthTokenRefresh()
        ),
        oauth_usage=usage,
        oauth_enrolled=_oauth_enrolled(credentials),
        live_processes=process_list_live_claude,
        sink=DatabaseCapacitySink(db_path),
        grant_adoption=DatabaseGrantAdoption(db_path),
    )


def build_parser(*, add_help: bool = True) -> argparse.ArgumentParser:
    """The census arguments; the launcher's ``usage-census`` subcommand
    reuses them as a parent (like ``token-census``)."""

    parser = argparse.ArgumentParser(
        prog="usage-census",
        add_help=add_help,
        description=(
            "INFRA-602: each seat's stored-login account and live session, "
            "and every account's usage read through an access-only copy of "
            "its canonical store. Never runs claude."
        ),
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="output directory (default: <state-dir>/usage)",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="state db, read-only except capacity rows (default: <state-dir>/state.db)",
    )
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=None,
        help="holds accounts.yaml and profiles.yaml (default: <repo-root>/config)",
    )
    parser.add_argument("--budget", type=float, default=DEFAULT_BUDGET_SECONDS)
    parser.add_argument(
        "--read-timeout", type=float, default=DEFAULT_READ_TIMEOUT_SECONDS
    )
    return parser


#: One census pass at a time per ``out_dir``: the scheduled job and a
#: hand run must never both refresh one grant (the second POST would be
#: a replay of a grant the first rotated).
CENSUS_LOCK_NAME = ".census.lock"


def _default_state_dir() -> Path:
    return Path.home() / ".local" / "share" / "hermes-orchestrator"


def run(args: argparse.Namespace) -> int:
    state_dir = args.state_dir or _default_state_dir()
    out_dir = args.out_dir or state_dir / "usage"
    db_path = args.db or state_dir / "state.db"
    if not db_path.is_file():
        # A missing state db is a typed refusal, never a traceback, and
        # the previous outputs stay as they are (nothing is written).
        print(
            json.dumps(
                {"ok": False, "reason": "state_db_missing", "detail": str(db_path)}
            )
        )
        return 1
    if args.config_dir is None and args.repo_root is None:
        # INFRA-582: _main leaves an unresolved config root as None and
        # only a command that reads configuration refuses.
        resolved = getattr(args, "resolved_paths", None)
        reason = getattr(resolved, "unresolved_reason", None) or "no config root"
        print(
            json.dumps(
                {"ok": False, "reason": "config_root_unresolved", "detail": reason}
            )
        )
        return 1
    config_dir = args.config_dir or args.repo_root / "config"
    # The flock idiom of ``deploy.lifecycle.install_harness_launcher``:
    # one non-blocking exclusive lock, held for the whole pass (reads,
    # refreshes, the sink and the outputs) and released when the handle
    # closes, so a crashed pass never leaves it held.
    out_dir.mkdir(parents=True, exist_ok=True)
    with open(out_dir / CENSUS_LOCK_NAME, "a", encoding="utf-8") as lock_handle:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"ok": False, "reason": "census_running"}))
            return 1
        return _run_locked(
            args, out_dir=out_dir, db_path=db_path, config_dir=config_dir
        )


def _run_locked(
    args: argparse.Namespace, *, out_dir: Path, db_path: Path, config_dir: Path
) -> int:
    """:func:`run`'s pass, under the census lock."""

    try:
        seats = load_launch_profiles(config_dir / "profiles.yaml").registry
        # config/accounts.yaml is optional everywhere else (no file: no
        # stored logins); without it the census reads no Claude account
        # but still records Codex accounts' capacity.
        accounts = AccountRegistry.load_optional(
            config_dir / "accounts.yaml", seats=seats
        )
    except (OSError, ValueError, yaml.YAMLError) as error:
        print(
            json.dumps(
                {"ok": False, "reason": "census_config_unusable", "detail": str(error)}
            )
        )
        return 1
    settings = CensusSettings(
        budget_seconds=args.budget, read_timeout_seconds=args.read_timeout
    )
    # The census reads through the dashboard's read-only surface: one
    # ``mode=ro`` connection, no migrations, no writes.
    from hermes_orchestrator.cli import _ReadOnlyDashboardDatabase

    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    database = _ReadOnlyDashboardDatabase(connection)
    try:
        ports = build_ports(
            db_path=db_path,
            seats=seats,
            accounts=accounts,
            read_timeout_seconds=args.read_timeout,
        )
        inputs = CensusInputs(
            accounts=accounts,
            seats=seats,
            fenced=fence_check(database, ports.now()),
            renewal_claim_open=renewal_claim_check(database, ports.now),
            sessions=live_sessions(database),
            previous=load_previous(out_dir),
        )
        result = run_census_pass(inputs, ports, settings)
    finally:
        connection.close()
    sink = ports.sink.write(result.capacity_rows)
    document = {
        **result.document,
        "capacity_rows": {
            "written": sink.written,
            "refused": sink.refused,
            "preserved": sink.preserved,
            "unchanged": sink.unchanged,
        },
    }
    if ports.grant_adoption is not None:
        # INFRA-608: a manual /login this pass found is adopted as the
        # seat's grant (seat_login_adoption), from the seat rows above.
        adoption = ports.grant_adoption.adopt(
            result.document, seats, ports.oauth_enrolled
        )
        document["grant_adoptions"] = {
            "rows": adoption.rows,
            "refused": adoption.refused,
        }
    codex = census_codex_accounts(seats, db_path=db_path, base_env=os.environ)
    if codex:
        document["codex_accounts"] = codex
    write_outputs(out_dir, document)
    if args.json:
        print(json.dumps(document))
    else:
        print(render_markdown(document), end="")
        if codex:
            print("\n## Codex accounts\n")
            print("| account | status | used % | capped | resets at |")
            print("|---|---|---|---|---|")
            for row in codex:
                cells = [
                    row["account"],
                    row["status"],
                    row["used_percent"],
                    row["capped"],
                    row["resets_at"],
                ]
                text = " | ".join("-" if c is None else str(c) for c in cells)
                print(f"| {text} |")
    return 0


def census_codex_accounts(
    seats: Any,
    *,
    db_path: Path,
    base_env: Mapping[str, str],
    probe: Any = None,
) -> list[dict[str, Any]]:
    """Codex seats: the census's pass over ``provider: codex`` accounts.

    The census is the one command that records account capacity. Each
    Codex account is read through ``codex_accounts.CodexProfileProbe``
    (a bounded ``codex app-server`` under that account's CODEX_HOME) and
    its rate-limit window is recorded as a ``codex``-dimension capacity
    observation -- the evidence the profile pool admits a Codex account
    on. With no Codex account this reads and writes nothing.
    """

    from hermes_orchestrator.codex_accounts import (
        CodexProfileProbe,
        record_codex_capacity,
    )
    from hermes_orchestrator.db import Database

    codex_profiles = seats.profiles_for("codex")
    if not codex_profiles:
        return []
    probe = probe or CodexProfileProbe(seats, base_env=base_env)
    rows: list[dict[str, Any]] = []
    readings = [(profile, probe.read(profile.alias)) for profile in codex_profiles]
    database = Database.open(db_path)
    try:
        for profile, reading in readings:
            capacity = reading.capacity
            if capacity is not None:
                with database.transaction() as connection:
                    record_codex_capacity(
                        connection,
                        profile_alias=profile.alias,
                        capacity=capacity,
                        observed_at=reading.health.last_checked_at,
                    )
            rows.append(
                {
                    "account": profile.alias,
                    "status": reading.health.reason,
                    "capped": None if capacity is None else capacity.capped,
                    "used_percent": None if capacity is None else capacity.used_percent,
                    "resets_at": (
                        None
                        if capacity is None or capacity.resets_at is None
                        else capacity.resets_at.isoformat()
                    ),
                    "recorded": capacity is not None,
                }
            )
    finally:
        database.close()
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--state-dir", type=Path, default=None)
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
