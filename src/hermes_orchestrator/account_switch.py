"""INFRA-370: switch a Builder seat's Claude account in place, by durably
preserving its stored credentials and mirroring a destination account's,
while a running session continues uninterrupted.

Investigation (``/Users/josystem/Work/pr2-harness-graph-2026-09-15/
auth-investigation/{findings.md,result.json,keychain-result.json}``)
proved, twice (a file-backed store and the production macOS-Keychain
backend), that a live ``claude`` process re-reads its profile's stored
OAuth credentials after its cache TTL (~35s observed) and continues the
SAME session/conversation on whichever account the store now names --
without any restart.

NATIVE-INTERFACE CONSTRAINT (stated plainly, per operator steering): an
unchanged running Claude process reads EXACTLY ONE credential store --
the macOS Keychain generic-password item keyed to its own launch-time
``CLAUDE_CONFIG_DIR`` (``'Claude Code-credentials-' +
sha256(str(config_dir))[:8]``) -- and no native Claude Code interface
ever redirects a live process to a different store. There is no
supported "switch this running process to another account" command;
the ONLY lever is replacing what that one keychain item contains and
waiting for the process's own cache to expire and re-read it. Every
mechanism below follows from that one fact.

Consequently this operation never overwrites the seat profile's
credential store and discards the original: it PRESERVES the seat's
original credential (the complete JSON, refresh grant included) under a
durable item keyed by that account's own identity (never by switch_id,
so it survives and is reusable across attempts), THEN writes an
access-only mirror of the destination account into the seat's own
store. The destination profile's own store is never modified. Rollback
moves the preserved item back into the seat's store exactly.

This module is the one durable, replayable, phase-based domain
operation that performs that swap: :class:`AccountSwitch`. Every phase
is journaled as an ``events`` row (``aggregate_type='account_switch'``,
``aggregate_id=switch_id``) -- no new table -- so a crash between any
two phases converges through :meth:`AccountSwitch.resume` alone, from
durable state. No credential material and no raw account-identity value
(an access token, a refresh token, an email, an organization id, or
anything derived from one other than its 16-hex ``sha256`` fingerprint)
is ever written to an event payload, a receipt, a log line, or an
exception message.

This module is deliberately a LEAF: it imports only ``db``, ``events``,
``profiles``, ``provider_routes`` (the route-key scrub list, itself a
leaf) and (for pane-reference typing only) ``cmux``. It never
imports ``cells`` or ``lead_rotation`` -- both of those import FROM
here instead (``open_switch_for_cell``), and importing either back
would create a cycle. The one rotation-queue mutation the ``bind``
phase performs is therefore done through an injected
:class:`RotationQueuePort` rather than a raw ``DELETE`` -- the owned
primitive lives in ``lead_rotation.remove_cell_from_queue_in`` and is
wired in by whatever composes a production :class:`AccountSwitch`.

IDENTITY PROBE CONTRACT (INFRA-388, live verification 2026-09-19 --
``infra388-v0-native-refresh-evidence.md``, CORRECTION + Final
conclusion): ``claude auth status --json`` is PASSIVE. It derives
``loggedIn`` from the stored credential, never refreshes that
credential and never rewrites the login artifact (``.claude.json``
``oauthAccount.profileFetchedAt``/mtime unchanged) -- so it can never
produce the CAUSAL identity evidence correction 71a462c7 packet 1
requires. One bounded minimal native turn (:data:`IDENTITY_TURN_ARGV`:
``claude -p "Reply with exactly RENEWAL_OK and nothing else." --model
haiku --max-turns 1 --output-format json --no-session-persistence``)
rotates an expired access token, and re-fetches the server profile
(``profileFetchedAt`` advanced) -- INFRA-433 correction: only when the
cached profile is missing its stamp or older than the client's own 24h
freshness window (the 2026-09-19 evidence ran on a 25h-old profile;
``docs/infra-433-diagnosis.md``). A freshly logged-in store's turn
therefore leaves the artifact untouched, and :meth:`AccountSwitch.
_prove_by_forced_refetch` then runs one more turn in a Harness-owned
scratch copy whose ``.claude.json`` has ``profileFetchedAt`` removed
(so the client always re-fetches) beside an ACCESS-ONLY mirror of the
credential -- the re-fetch is the only step that maps the stored token
to an ``accountUuid``, and it must equal the artifact's. Therefore
:meth:`AccountSwitch._probe_verified` runs THAT turn (:class:`ClaudePromptTurnIdentity`,
the :class:`IdentityTurnPort`) between its two artifact snapshots and
keeps ``auth status`` only for the passive reads: ``orgId``/``email``
(:class:`ClaudeAuthStatusIdentity.resolve`), ``configDirectory`` and
``loggedIn`` (login-expiry detection). The turn runs under the real
binary with the daemon's environment minus every ``CLAUDE*`` variable
and every provider-route key, plus ``CLAUDE_CONFIG_DIR=<dir>`` -- never
a login shell (the seat shell defines a ``claude`` FUNCTION that
rewrites ``CLAUDE_CONFIG_DIR`` by cwd) and never ``env -i`` (the
Keychain is unreadable under an emptied environment). COST: one minimal
model turn on the probed account per verification, so a verification
runs only at enrolment (``verify-account``), switch and renewal
boundaries -- never per maintenance tick.

INFRA-434 S1 (invariant I1, one refresh holder per grant): a store the
registry classifies as CANONICAL never gets a native turn in place --
a turn there could refresh the canonical grant outside renewal's claim
and fence. Its turn always runs in the access-only scratch copy
(:meth:`AccountSwitch._probe_canonical_off_store`); only seat stores
are probed in place.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import hashlib
import inspect
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import (
    AggregateRevisionConflict,
    EventInput,
    EventRecord,
    EventStore,
)
from hermes_orchestrator.profiles import (
    ACCOUNTS_CONFIG_INVALID,
    SESSION_LIMIT_KIND,
    AccountRegistry,
    CapacityObservation,
    JsonCommand,
    ProbeFailed,
    ProfileRegistry,
    StoreKind,
    SubprocessJsonCommand,
    capacity_model_for_limit_kind,
    load_launch_profiles,
    monthly_spend_refusal,
    pinned_channel_entry_finding,
    session_capacity_refusal,
    store_kind_of,
    stored_login_config_finding,
)
from hermes_orchestrator.provider_routes import MAX_ROUTE_SCRUBBED_KEYS

if TYPE_CHECKING:  # pragma: no cover - typing only
    # ``cmux_surfaces`` imports FROM this leaf module at its own top
    # level (``sleep_wait_for_cache``/``AuthStatus``), so the runtime
    # import of ``Deadline`` is deferred into :func:`_new_deadline`.
    from hermes_orchestrator.cmux_surfaces import Deadline

__all__ = [
    "CLIENT_VERSION_ARGV",
    "DEFAULT_IDENTITY_TURN_TIMEOUT_SECONDS",
    "HANDED_BACK_EVENT",
    "IDENTITY_REFETCH_SCRATCH_PREFIX",
    "IDENTITY_TURN_ARGV",
    "AccountIdentity",
    "AccountIdentityPort",
    "AccountSwitch",
    "AccountSwitchFactory",
    "AccountSwitchOutcome",
    "AccountSwitchRefused",
    "AdoptionBarrierPort",
    "AliasVerification",
    "AuthStatus",
    "ClaudeAuthStatusIdentity",
    "ClaudeJsonUsageCache",
    "ClaudePromptTurnIdentity",
    "ClaudeUsageRead",
    "CredentialStorePort",
    "FilesystemLoginArtifactCopier",
    "IdentityEvidencePort",
    "IdentityTurn",
    "IdentityTurnPort",
    "IdentityUnverified",
    "LoginArtifactCopier",
    "LoginArtifactSnapshot",
    "OpenAccountSwitch",
    "ProfileCapacityEvidence",
    "ProfileFetchedAtEvidence",
    "RotationQueuePort",
    "SeatLinkage",
    "SeatUsageReadPort",
    "SecurityCommandCredentialStore",
    "StoreAudit",
    "SwitchEvidence",
    "SwitchIdentity",
    "UsageCachePort",
    "hand_back_event_for_seat",
    "identity_turn_environment",
    "main",
    "open_switch_for_cell",
    "open_switch_for_cell_in",
    "open_switch_identity_in",
    "prove_seat_linkage_in",
]

#: Observed, proven Keychain-backend cache TTL
#: (``keychain-probe.py``/``keychain-result.json``): a live process only
#: reliably re-reads a replaced credential once this much wall time has
#: passed since the write. This is a POLL INTERVAL now, not a one-shot
#: wait: "35s is an observed sufficient wait, not a TTL" (operator
#: steering) -- the barrier polls in increments of this size, bounded by
#: :data:`DEFAULT_ADOPTION_POLL_DEADLINE_SECONDS`, rather than sleeping
#: it once and assuming success.
DEFAULT_ADOPTION_CACHE_TTL_SECONDS = 35.0

#: The bounded upper deadline the adoption barrier polls within. Generous
#: margin over the observed-sufficient interval above, for a live
#: process whose own refresh cycle runs slower than observed.
DEFAULT_ADOPTION_POLL_DEADLINE_SECONDS = 180.0

#: A mirrored access token this close to expiry (or closer) refuses
#: ``bind`` -- ``token_expiring_soon`` -- rather than complete a switch
#: onto a credential that is about to stop working.
DEFAULT_MINIMUM_MIRROR_VALIDITY = timedelta(hours=2)

#: INFRA-434 S1 (invariant I1): a CANONICAL store's access token this
#: close to expiry (or closer) refuses ``token_expiring_soon`` before
#: any identity probe runs. The probe runs only on an ACCESS-ONLY
#: scratch copy (:meth:`AccountSwitch._probe_canonical_off_store`),
#: which cannot refresh, and a probe never refreshes a canonical store
#: itself -- that is renewal's job, under its fence.
CANONICAL_PROBE_MINIMUM_VALIDITY = timedelta(minutes=5)


class AccountSwitchRefused(ValueError):
    """A typed, zero-mutation-beyond-the-fence refusal.

    ``reason`` is one of: ``identity_mismatch``, ``stale_generation``,
    ``rotation_in_progress``, ``switch_in_progress``,
    ``same_alias``, ``destination_unknown_alias``,
    ``destination_capped`` (INFRA-510: the destination account's all-
    models weekly or session meter is exhausted),
    ``destination_store_unavailable``, ``account_identity_unavailable``,
    ``identity_probe_mismatch``, ``same_account``,
    ``preserved_credential_conflict``, ``barrier_failed``,
    ``token_expiring_soon``, ``cell_state_changed``, ``not_adopted``,
    ``destination_account_changed``, ``already_completed``,
    ``abandon_restore_failed``, ``stale_identity`` (Sol correction
    da84180a packet 2: any durable seat-linkage field beyond session/
    profile/generation drifted -- worker->cmux binding, cmux surface/
    generation/project/lane, lease identity or lane), ``stale_phase``
    (packet 2: the switch's own journaled aggregate moved between the
    phase's read and its write transaction), ``store_in_use`` (packet
    1c: another in-flight switch is adopting/restoring a credential
    store this switch would also write or read), and -- Sol correction
    da84180a packet 3 -- ``source_account_changed`` (the seat's live
    store, or the profile holding its full credential, no longer
    carries the exact credential version/account this switch
    verified), ``source_credential_unavailable`` (a seat running an
    access-only mirror has no complete credential to preserve
    anywhere), ``seat_store_changed`` (the live seat store holds
    neither the mirror this switch wrote nor its preserved original;
    nothing is restored, bound or closed until an operator reconciles
    it), ``rollback_pending`` (a journaled rollback intent has no
    verified receipt yet; resume/abandon reconcile it first) and
    ``rollback_restore_failed`` (the external restore raised or did
    not read back; the intent stays durable and is retried by resume/
    abandon -- this supersedes the former ``abandon_restore_failed``),
    ``superseded_by_hand_back`` (INFRA-466: the operator handed the
    seat back to its own account -- ``seat-store reseed --alias X
    --replace-login`` -- AFTER this switch wrote its mirror, so the
    INFRA-406 seed owns the seat store again and nothing this switch
    did can be continued or rolled back; zero writes, and ``abandon``
    is the named clearing command: it journals the pending rollback as
    superseded, touching no store, and closes the switch),
    and ``deadline_exhausted`` (pre-submission critique F1: the
    attempt's ONE shared ``Deadline`` ran out while an identity probe
    or a credential store READ was in flight off the event loop;
    nothing was written and the switch stays at its last durable phase
    -- ``resume`` continues it). Sol correction f53b8ff7 packet 3 adds
    ``credential_write_outcome_unknown`` (a MUTATING credential-store
    call -- ``write_access_only``, ``restore_preserved`` or
    ``preserve`` -- outlived the shared deadline; its worker thread
    cannot be cancelled and may still complete the write, so this
    refusal never claims zero writes: the write-ahead intent stays
    journaled, a typed ``credential_write_outcome_unknown`` marker is
    appended, and the next ``resume``/``abandon``/``refresh_mirror``
    reconciles the LIVE store against that intent before any later
    transition); and packet 2 adds ``adoption_uncertain`` (the pane
    probe is unavailable at this boundary -- no exclusive pane-input
    ownership exists -- and the incumbent's own post-switch usage-cache
    evidence did not arrive within the budget: the switch stays OPEN at
    ``store_adopted`` with a durable ``adoption_uncertain`` event,
    nothing is rolled back and nothing is bound; an operator resumes it
    once the evidence exists, or abandons it -- never a blind success).
    Sol correction 034ca33a packet 3 adds ``credential_write_pending``
    (a PRIOR mutating call for this exact durable intent -- adoption,
    mirror-refresh or rollback -- is, as of this instant, still running
    in its worker thread; zero writes, zero new events, not even this
    call's own transaction: retry once that call's outcome settles).

    INFRA-388 adds: ``canonical_store_protected`` (a store WRITE
    resolved to a registered canonical account directory, or to a
    directory that is not a registered seat -- zero writes, always);
    ``account_identity_unverified`` (the login artifact's
    ``oauthAccount.accountUuid`` was not refreshed by this operation's
    own bounded native turn -- the artifact did not change or its stamp
    did not advance, or the turn itself failed or reported the
    directory not logged in on an incomplete store -- so it is not
    trusted -- zero writes);
    ``alias_reassigned`` (a fresh verification resolved a DIFFERENT
    account UUID for a bound canonical alias -- zero writes until an
    operator reassigns it with a journaled reason); ``grant_revoked``
    (the named store reads with empty access and refresh tokens, or a
    complete store's fresh probe reports it logged out -- reported for
    that one store, zero writes and zero deletes anywhere); and
    ``seat_store_changed_by_login`` (the live seat store holds a
    COMPLETE credential this switch never wrote -- a manual login: the
    stale intent is superseded, the switch abandoned (``terminal=
    "abandoned"``), the seat alias rebound to the verified login, and
    the store left exactly as found). The INFRA-388 pre-submission
    critique adds ``source_credential_rotated`` (F5: the live seat
    store holds a complete credential of an unexpected version whose
    fresh verified UUID is the seat's OWN frozen account, on a switch
    that has not adopted the store yet -- the seat's own native token
    rotation, not a login: the stale write is refused with zero writes,
    nothing is rebound or abandoned; abandon closes the switch without
    a restore and a new switch verifies the fresh version) and
    ``alias_unbound`` (F6: a canonical destination alias that no
    ``verify-account --kind canonical`` ever bound -- zero writes; a
    switch never binds a canonical alias implicitly).

    INFRA-587 adds ``cell_has_grant``: the cell has an account grant
    (``grant``), which names the account its next launch runs as; a
    switch would put its stored login on a second account the grant
    record does not say. Refused before the fence with zero writes,
    whichever account is granted; there is no revoke, so it clears
    only when the usage limit resets or the operator grants a
    different account and relaunches the seat. A switch already open
    for the cell still finishes: ``resume`` does not check the grant.

    INFRA-535 part B narrows ``preserved_credential_conflict``: a vault
    item PROVEN stale (no refresh grant, or superseded by a later login
    per the journal) is retired under an ``account_preservation.
    retired`` receipt instead; the refusal remains, zero-write, for an
    item nothing proves stale -- naming ``account-switch retire-
    preserved --alias A --by WHO --reason WHY`` as the clearing command
    -- and for an item an open switch journaled as its rollback source
    (naming that switch's ``resume``/``abandon``).

    ``terminal`` (critique F3) names the TERMINAL state the switch
    reached in the SAME operation that refused -- ``"abandoned"`` for a
    ``barrier_failed``/``same_account`` refusal whose rollback verified
    -- so a caller such as the response watchdog attributes the new
    ``abandoned:<switch_id>`` epoch instead of resuming a switch that no
    longer exists; ``switch_id`` names the switch when the raising path
    knows it. Both are ``None`` for a refusal that leaves the switch
    open (or never began one).

    ``origin`` (Sol correction b1781394 packet 5) is the STRUCTURED
    store role a store-scoped refusal is about -- one of
    :data:`REFUSAL_ORIGINS`: ``"seat"`` (the seat's own store),
    ``"destination"`` (the store being switched onto / mirrored from)
    or ``"source"`` (the profile or canonical store holding the seat's
    account's complete credential -- the full-credential source probe,
    a canonical alias under ``verify-account``, the canonical store a
    rollback re-mirrors). Set at every raise site of ``grant_revoked``
    and the other store-scoped reasons (``destination_store_unavailable``,
    ``canonical_credential_incomplete``, ``credential_changed_since_probe``,
    ``account_identity_unavailable``, ``account_identity_unverified``,
    ``identity_probe_mismatch``, ``source_credential_unavailable``,
    ``source_account_changed``, ``destination_account_changed``); the
    inherently seat-scoped reasons (``seat_store_changed``,
    ``seat_store_changed_by_login``, ``source_credential_rotated``)
    default to ``"seat"``. ``None`` for a refusal about no store (the
    fence, the aggregate, capacity, the deadline). Callers route on THIS
    field, never on the wording of ``detail``; :meth:`as_payload` /
    :meth:`from_payload` carry it through any journaled refusal.
    """

    def __init__(
        self,
        reason: str,
        detail: str,
        *,
        switch_id: str | None = None,
        terminal: str | None = None,
        origin: str | None = None,
    ) -> None:
        super().__init__(detail)
        if origin is None and reason in _SEAT_SCOPED_REASONS:
            origin = "seat"
        if origin is not None and origin not in REFUSAL_ORIGINS:
            raise ValueError(f"unknown refusal origin {origin!r}")
        self.reason = reason
        self.switch_id = switch_id
        self.terminal = terminal
        self.origin = origin

    def as_payload(self) -> dict[str, Any]:
        """The non-secret, journalable shape of this refusal -- exactly
        the typed fields (``reason``, ``detail``, ``switch_id``,
        ``terminal``, ``origin``); :meth:`from_payload` restores it."""

        return {
            "reason": self.reason,
            "detail": str(self),
            "switch_id": self.switch_id,
            "terminal": self.terminal,
            "origin": self.origin,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> AccountSwitchRefused:
        """Replay a journaled refusal (:meth:`as_payload`) with its
        structured origin intact; a payload journaled before packet 5
        (no ``origin`` key) replays with ``origin`` ``None`` or the
        seat-scoped default -- never guessed from ``detail``."""

        raw_origin = payload.get("origin")
        return cls(
            str(payload["reason"]),
            str(payload.get("detail") or ""),
            switch_id=(
                str(payload["switch_id"]) if payload.get("switch_id") else None
            ),
            terminal=str(payload["terminal"]) if payload.get("terminal") else None,
            origin=str(raw_origin) if raw_origin else None,
        )


#: Sol correction b1781394 packet 5: the structured store roles an
#: :class:`AccountSwitchRefused` may be scoped to.
REFUSAL_ORIGINS = ("seat", "destination", "source")

#: Refusal reasons that are about the seat's own store by definition.
_SEAT_SCOPED_REASONS = frozenset(
    {"seat_store_changed", "seat_store_changed_by_login", "source_credential_rotated"}
)


def _origin_of_role(role: str) -> str | None:
    """The refusal ``origin`` of a probe ``role`` label: ``"seat"``,
    ``"destination"``, and ``"source"`` for the full-credential source
    and for a canonical store (a credential source this module never
    writes; INFRA-433 I2: the one runtime write a canonical store ever
    receives is credential renewal's same-grant, same-account adoption of
    its own rotated credential, ``CredentialRenewal._finish_trigger``)."""

    if role == "seat":
        return "seat"
    if role == "destination":
        return "destination"
    if role in ("source", "full-credential source", "canonical"):
        return "source"
    return None


#: The exact ``project_cells.state`` values an account switch accepts a
#: seat in. Not part of the frozen linkage (``bind`` itself moves a
#: ``handoff_required`` seat back to ``active``) but proven to still be
#: one of these inside every write transaction.
_SWITCHABLE_CELL_STATES = ("active", "handoff_required")


@dataclass(frozen=True, slots=True)
class SeatLinkage:
    """The exact durable seat linkage one switch is bound to (Sol
    correction da84180a packet 2) -- every column that ties the cell,
    its session, its profile, its lease, its worker generation, and its
    cmux surface together. Journaled verbatim on ``account_switch.begun``
    and proven again, field by field, INSIDE every write transaction
    of the switch (:func:`prove_seat_linkage_in`).

    ``cell_state`` is deliberately absent: it is proven to be one of
    :data:`_SWITCHABLE_CELL_STATES` rather than frozen, because ``bind``
    legitimately moves ``handoff_required`` to ``active``.
    """

    cell_id: str
    session_id: str
    profile_alias: str
    project_key: str
    lane_role: str
    lease_project_key: str
    lease_lane_role: str
    lease_state: str
    lease_acquired_at: str
    worker_binding_id: str
    worker_generation: int
    worker_cmux_surface_uuid: str | None
    cmux_binding_id: str
    cmux_generation: int
    cmux_project_key: str
    cmux_lane_role: str
    workspace_uuid: str
    surface_uuid: str

    def as_payload(self) -> dict[str, Any]:
        return {
            "cell_id": self.cell_id,
            "session_id": self.session_id,
            "profile_alias": self.profile_alias,
            "project_key": self.project_key,
            "lane_role": self.lane_role,
            "lease_project_key": self.lease_project_key,
            "lease_lane_role": self.lease_lane_role,
            "lease_state": self.lease_state,
            "lease_acquired_at": self.lease_acquired_at,
            "worker_binding_id": self.worker_binding_id,
            "worker_generation": self.worker_generation,
            "worker_cmux_surface_uuid": self.worker_cmux_surface_uuid,
            "cmux_binding_id": self.cmux_binding_id,
            "cmux_generation": self.cmux_generation,
            "cmux_project_key": self.cmux_project_key,
            "cmux_lane_role": self.cmux_lane_role,
            "workspace_uuid": self.workspace_uuid,
            "surface_uuid": self.surface_uuid,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> SeatLinkage:
        surface = payload.get("worker_cmux_surface_uuid")
        return cls(
            cell_id=str(payload["cell_id"]),
            session_id=str(payload["session_id"]),
            profile_alias=str(payload["profile_alias"]),
            project_key=str(payload["project_key"]),
            lane_role=str(payload["lane_role"]),
            lease_project_key=str(payload["lease_project_key"]),
            lease_lane_role=str(payload["lease_lane_role"]),
            lease_state=str(payload["lease_state"]),
            lease_acquired_at=str(payload["lease_acquired_at"]),
            worker_binding_id=str(payload["worker_binding_id"]),
            worker_generation=int(payload["worker_generation"]),
            worker_cmux_surface_uuid=None if surface is None else str(surface),
            cmux_binding_id=str(payload["cmux_binding_id"]),
            cmux_generation=int(payload["cmux_generation"]),
            cmux_project_key=str(payload["cmux_project_key"]),
            cmux_lane_role=str(payload["cmux_lane_role"]),
            workspace_uuid=str(payload["workspace_uuid"]),
            surface_uuid=str(payload["surface_uuid"]),
        )


@dataclass(frozen=True, slots=True)
class SwitchIdentity:
    """The frozen identity one switch attempt was minted against,
    including the exact :class:`SeatLinkage` proven at ``begin``."""

    cell_id: str
    session_id: str
    worker_generation: int
    source_alias: str
    destination_alias: str
    linkage: SeatLinkage
    #: INFRA-388: which store family ``destination_alias`` names
    #: (``"seat"`` for every pre-388 switch, which journaled no kind).
    destination_kind: str = "seat"


@dataclass(frozen=True, slots=True)
class OpenAccountSwitch:
    """The exact identity of one unfinished switch, for a caller that
    must refuse WITH that identity (the activation guards in
    ``cells.py``/``lead_rotation.py``): the switch id plus the seat it
    was begun against, read from its own ``account_switch.begun``."""

    switch_id: str
    cell_id: str
    session_id: str
    worker_generation: int
    source_alias: str
    destination_alias: str
    destination_kind: str = "seat"

    @property
    def detail(self) -> str:
        return (
            f"account switch {self.switch_id} (INFRA-370) is in progress for "
            f"cell {self.cell_id!r} (session {self.session_id}, worker "
            f"generation {self.worker_generation}, {self.source_alias!r} -> "
            f"{self.destination_alias!r}); new work is not admitted until it "
            "completes or is abandoned"
        )


@dataclass(frozen=True, slots=True)
class SwitchEvidence:
    """Non-secret account/credential evidence proven for one switch.

    ``*_account_fingerprint`` identifies the underlying ACCOUNT (from
    :class:`AccountIdentity`, INFRA-370 steering point 2) and is what
    ``same_account`` detection and the durable alias->account grouping
    (``cells.ProfileCapacityEvidence.linked_aliases``) key on.
    ``*_credential_version`` is a plain token-hash fingerprint used only
    as a credential-VERSION marker (has this exact token already been
    written here?) -- never as an identity signal.

    ``destination_account_uuid_fingerprint`` (packet 4d) is the
    fingerprint of the destination's AUTHORITATIVE login identity --
    ``.claude.json``'s ``oauthAccount.accountUuid``, written by the
    legitimate login, never by a usage-cache refresh -- which the
    adoption barrier requires the seat's own fresh post-switch usage
    cache to name. ``seat_credential_complete`` is False when the seat
    store holds one of this module's access-only mirrors (packet 3c);
    ``full_credential_source_alias`` then names the profile whose store
    is the fallback source of that account's COMPLETE credential (the
    destination of the seat's newest completed switch).
    """

    seat_account_fingerprint: str
    destination_account_fingerprint: str
    seat_credential_version: str
    destination_credential_version: str
    destination_expires_at: datetime | None
    capacity_resets_at: datetime | None
    destination_account_uuid_fingerprint: str
    seat_credential_complete: bool
    full_credential_source_alias: str | None
    #: INFRA-388: the seat's own account UUID fingerprint -- server-
    #: verified for a complete seat credential, the newest ``bound``
    #: row's for an access-only mirror, ``None`` when neither exists.
    seat_account_uuid_fingerprint: str | None = None
    #: INFRA-388: the store family of ``full_credential_source_alias``.
    full_credential_source_kind: str = "seat"
    #: Correction 2f9d56fb packet 2, corrected by the critique of
    #: ``6c3a5d3d`` (F11): for a :data:`STORED_LOGIN_SOURCE_KIND`
    #: source, the stored-login DIRECTORY the seat's newest
    #: ``seat_store.seeded`` named -- resolved ONCE, when the source
    #: alias itself was resolved, and carried from here. Rule 3b used to
    #: re-read the same event and refuse if it had changed, which could
    #: only mean the slot's account alias moved in ``profiles.yaml``
    #: between two phases of one switch -- reconfiguration everywhere
    #: else in this module, and a refusal naming no clearing command.
    #: A path, never a credential; journaled with the verification so a
    #: resumed switch resolves the same one.
    full_credential_source_dir: str | None = None


@dataclass(frozen=True, slots=True)
class AccountSwitchOutcome:
    """The result of a completed (or already-completed) switch."""

    ok: bool
    switch_id: str
    phase: str
    seat_alias: str
    destination_alias: str
    cell_id: str
    replay: bool
    detail: str


def _credential_version(access_token: str) -> str:
    """A credential-VERSION marker, labelled as such: identifies whether
    a specific token has already been written somewhere, never an
    account's identity. Non-secret, non-reversible, never the token
    itself."""

    return hashlib.sha256(access_token.encode("utf-8")).hexdigest()[:16]


def _identity_fingerprint(value: str) -> str:
    """A non-reversible 16-hex fingerprint of one raw account-identity
    value (the login artifact's ``accountUuid``) -- what is journaled
    and compared in place of the value itself, which never leaves the
    process (module docstring)."""

    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def identity_groups(
    fingerprinted: Iterable[tuple[str, str | None]],
) -> tuple[tuple[str, ...], ...]:
    """Group alias names by identity fingerprint: the ONE definition of
    "these aliases are one account".

    Takes ``(alias, fingerprint)`` pairs -- a fingerprint of
    :func:`_identity_fingerprint`'s shape, or ``None``/``""`` for an
    alias with no readable identity -- and answers every group of more
    than one DISTINCT alias whose fingerprint is equal, each group
    sorted, the groups ordered by fingerprint. An alias with no
    fingerprint is simply not compared, and the fingerprint itself
    never appears in the answer.

    Pure: no I/O, no database, no credential store. Shared by
    :meth:`AccountSwitch.audit_stores` (per store kind) and
    ``identity_notice.scan_identities`` (over the stored logins), so
    the two detectors can never disagree about the same fact.
    """

    groups: dict[str, set[str]] = {}
    for alias, fingerprint in fingerprinted:
        if not fingerprint:
            continue
        groups.setdefault(fingerprint, set()).add(alias)
    return tuple(
        tuple(sorted(aliases))
        for _fingerprint, aliases in sorted(groups.items())
        if len(aliases) > 1
    )


def _credential_complete(credential: Mapping[str, Any] | None) -> bool:
    """True when ``credential`` carries a refresh grant -- a COMPLETE
    stored credential rather than one of this module's access-only
    mirrors (packet 3c)."""

    return bool(credential) and bool(credential.get("refreshToken"))


def _live_version(credential: Mapping[str, Any] | None) -> str | None:
    """The credential-VERSION marker of a store read, or ``None`` when
    the store carries no usable access token."""

    if not credential or not credential.get("accessToken"):
        return None
    return _credential_version(str(credential["accessToken"]))


def _grant_version(credential: Mapping[str, Any] | None) -> str | None:
    """Sol correction b1781394 packet 1: the digest of the COMPARED
    STATE of a store read -- the access-token version, whether a
    refresh grant is present, and the refresh grant's own digest:
    ``sha256(access_version | refresh_present | refresh_digest)[:16]``.
    A refresh token removed or replaced while the access token stays
    the same therefore changes this digest even though
    :func:`_live_version` (the mirror version -- an access-only mirror
    never carries the grant) does not. ``None`` without an access token.
    Non-secret, non-reversible, never the token itself."""

    if not credential or not credential.get("accessToken"):
        return None
    refresh = credential.get("refreshToken")
    refresh_digest = (
        hashlib.sha256(str(refresh).encode("utf-8")).hexdigest()[:16] if refresh else ""
    )
    material = "|".join(
        (
            _credential_version(str(credential["accessToken"])),
            "1" if refresh else "0",
            refresh_digest,
        )
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _normalized_path(value: str) -> str:
    """``os.path.realpath`` on both sides of a ``configDirectory``
    comparison (defect 6): resolves symlinks and ``..``/``.`` segments
    so a canonically-identical config dir never false-positives an
    ``identity_probe_mismatch`` refusal over a merely differently-
    spelled path."""

    return os.path.realpath(value)


def _expires_at_datetime(credential: Mapping[str, Any]) -> datetime | None:
    """``credential['expiresAt']`` (epoch milliseconds, per
    ``probe.py``/``keychain-probe.py``) as an aware ``datetime``, or
    ``None`` when absent/unparseable."""

    raw = credential.get("expiresAt")
    if raw is None:
        return None
    try:
        return datetime.fromtimestamp(float(raw) / 1000.0, tz=UTC)
    except (TypeError, ValueError, OSError):
        return None


def _revoked_shape(credential: Mapping[str, Any] | None) -> bool:
    """INFRA-388 B5: the on-disk shape of a revoked/blanked grant -- a
    store item that exists but carries NEITHER an access token NOR a
    refresh token (both keys empty or absent). Distinct from an
    unreadable store (``None``)."""

    return credential is not None and not (
        credential.get("accessToken") or credential.get("refreshToken")
    )


def _config_dir_fingerprint(config_dir: Path) -> str:
    """A non-reversible 16-hex fingerprint of a store directory path,
    journaled on alias bindings in place of the path itself."""

    return hashlib.sha256(str(config_dir).encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class LoginAccount:
    """The login artifact's identity fields (``.claude.json``
    ``oauthAccount``), held transiently: ``account_uuid`` is never
    journaled raw (only :func:`_identity_fingerprint` of it);
    ``fetched_at`` is when the native client last wrote it
    (``profileFetchedAt``), ``None`` when the artifact carries no such
    stamp -- which INFRA-388 treats as UNVERIFIED."""

    account_uuid: str
    fetched_at: datetime | None


#: INFRA-388 correction 71a462c7 packet 1: how far past the operation's
#: own clock a login artifact's ``profileFetchedAt`` may lie before the
#: artifact is implausible. A future-dated stale artifact never verifies.
DEFAULT_IDENTITY_ARTIFACT_SKEW = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class LoginArtifactSnapshot:
    """The observable state of one directory's login artifact at one
    instant: its identity fields (:class:`LoginAccount`) plus the
    file's own change markers (``.claude.json`` mtime and size). Two
    snapshots taken by the SAME operation around its own native probe
    are the CAUSAL identity evidence (correction 71a462c7 packet 1):
    the artifact is trusted only when the probe provably rewrote it
    (see :class:`ProfileFetchedAtEvidence`). Held transiently; never
    journaled."""

    login: LoginAccount | None
    mtime_ns: int | None
    size: int | None


class IdentityUnverified(Exception):
    """Raised by an :class:`IdentityEvidencePort` when the login
    artifact is NOT proven refreshed by this operation's own probe. Its
    text is fixed, non-secret diagnostic wording; the caller maps it to
    the typed ``account_identity_unverified`` refusal."""


class IdentityEvidencePort(Protocol):
    """INFRA-388 correction 71a462c7 packet 1: the injectable causal
    identity check. :meth:`snapshot` is taken BEFORE and AFTER the
    operation's own bounded native prompt turn (:class:`IdentityTurnPort`
    -- ``claude auth status`` is passive and never rewrites the artifact,
    live verification 2026-09-19) under the directory;
    :meth:`verified_account_uuid` then decides whether the
    after-artifact was refreshed BY that turn and returns its
    ``accountUuid`` (raw, held transiently; the caller fingerprints it)
    or ``None`` when the directory has no login artifact at all.

    The default, :class:`ProfileFetchedAtEvidence`, proves causality by
    change detection on the native artifact (there is no nonce in it).
    A stronger check -- a live server round trip that echoes a nonce or
    version -- plugs in here without touching any caller (K2/K5)."""

    def snapshot(self, config_dir: Path) -> LoginArtifactSnapshot | None: ...

    def verified_account_uuid(
        self,
        before: LoginArtifactSnapshot | None,
        after: LoginArtifactSnapshot | None,
        *,
        probe_started_at: datetime,
        now: datetime,
    ) -> str | None: ...


class ProfileFetchedAtEvidence:
    """Default :class:`IdentityEvidencePort`: causal change detection on
    ``.claude.json``'s ``oauthAccount``.

    Rule, exactly: the artifact read AFTER the probe counts only when
    ALL of these hold --

    - it carries a parseable ``profileFetchedAt`` stamp;
    - the stamp is not in the future beyond ``max_skew`` of the
      operation's own clock (an implausible, future-dated artifact is
      stale, whatever it claims);
    - the stamp is not older than the probe's start truncated to the
      second (the native client stamps at second/millisecond
      resolution; a stamp from before the probe began cannot be this
      probe's);
    - and the artifact CHANGED relative to the snapshot taken before
      the probe: the whole snapshot differs, and when the pre-probe
      artifact already carried a stamp the new stamp is STRICTLY
      greater than it. A stale artifact from the very same second as
      the probe start, or any artifact the probe left untouched, is
      therefore refused -- the timestamp alone is never proof.

    Why this is the causal check: the native artifact carries no nonce
    the runtime could plant, so the probe run itself is the causal
    event -- this operation took the before-snapshot, ran its bounded
    native turn under this directory, and only a rewrite that landed
    between its two snapshots (with an advanced stamp) can satisfy the
    rule. It fails closed when the probe does not rewrite the artifact
    -- which is exactly what a passive ``auth status`` run does (live
    verification 2026-09-19), so only the turn can satisfy it."""

    def __init__(
        self,
        read_login_account: Callable[[Path], LoginAccount | None],
        *,
        max_skew: timedelta = DEFAULT_IDENTITY_ARTIFACT_SKEW,
    ) -> None:
        self._read_login_account = read_login_account
        self._max_skew = max_skew

    def snapshot(self, config_dir: Path) -> LoginArtifactSnapshot | None:
        login = self._read_login_account(config_dir)
        try:
            stat = os.stat(config_dir / ".claude.json")
        except OSError:
            if login is None:
                return None
            return LoginArtifactSnapshot(login=login, mtime_ns=None, size=None)
        return LoginArtifactSnapshot(
            login=login, mtime_ns=int(stat.st_mtime_ns), size=int(stat.st_size)
        )

    def verified_account_uuid(
        self,
        before: LoginArtifactSnapshot | None,
        after: LoginArtifactSnapshot | None,
        *,
        probe_started_at: datetime,
        now: datetime,
    ) -> str | None:
        if after is None or after.login is None:
            return None
        stamp = after.login.fetched_at
        if stamp is None:
            raise IdentityUnverified(
                "oauthAccount.profileFetchedAt is missing or unparseable"
            )
        if stamp > now + self._max_skew:
            raise IdentityUnverified(
                "oauthAccount.profileFetchedAt is future-dated beyond the "
                "allowed skew; the artifact is implausible"
            )
        if stamp < probe_started_at.replace(microsecond=0):
            raise IdentityUnverified(
                "oauthAccount.profileFetchedAt predates this operation's probe"
            )
        if before is not None:
            if before == after:
                raise IdentityUnverified(
                    "the login artifact did not change across this operation's "
                    "probe (same contents, mtime and size)"
                )
            prior = before.login.fetched_at if before.login is not None else None
            if prior is not None and stamp <= prior:
                raise IdentityUnverified(
                    "oauthAccount.profileFetchedAt did not advance past the "
                    "value read before this operation's probe"
                )
        return after.login.account_uuid


def _profile_not_refetched(
    before: LoginArtifactSnapshot | None, after: LoginArtifactSnapshot | None
) -> bool:
    """INFRA-433: the probe turn completed but left ``oauthAccount``
    exactly as it found it (same ``accountUuid`` and ``profileFetchedAt``)
    -- the native client skipped its profile re-fetch because the cached
    profile was fresher than its own 24h window (a fresh ``/login``). The
    artifact then says nothing about which account the stored credential
    belongs to; :meth:`AccountSwitch._prove_by_forced_refetch` decides."""

    return (
        before is not None
        and before.login is not None
        and after is not None
        and after.login is not None
        and before.login == after.login
    )


#: The directory-name prefix of every forced re-fetch scratch copy
#: (:meth:`AccountSwitch._prove_by_forced_refetch`). The production
#: credential store deletes a LIVE keychain item only for a directory
#: carrying it (:meth:`SecurityCommandCredentialStore.delete_scratch`).
IDENTITY_REFETCH_SCRATCH_PREFIX = "identity-refetch-"

#: The ``oauthAccount`` key a Harness-owned copy of a login artifact
#: never carries: without it the native client always re-fetches the
#: server profile at start (INFRA-433), so the copy's next turn writes
#: the account the credential beside it belongs to.
_PROFILE_STAMP_KEY = "profileFetchedAt"


class LoginArtifactCopier(Protocol):
    """Copies a directory's login artifact (``.claude.json``) into a
    Harness-owned directory (a credential-renewal snapshot, correction
    e522c4c1 packet 1, or a forced re-fetch scratch copy, INFRA-433) and
    discards that directory once done. The copy never carries
    ``oauthAccount.profileFetchedAt``: the native client then always
    re-fetches the profile there, so the causal rule
    (:class:`ProfileFetchedAtEvidence`) holds whatever the source's
    stamp age (INFRA-433 critique I1). The source is only READ."""

    def copy(self, source_dir: Path, destination_dir: Path) -> None: ...

    def discard(self, config_dir: Path) -> None: ...


class FilesystemLoginArtifactCopier:
    """Production :class:`LoginArtifactCopier`: ``<source_dir>/.claude.json``
    into ``<destination_dir>/.claude.json`` (owner-only), with
    ``oauthAccount.profileFetchedAt`` removed. A source with no login
    artifact is not an error -- the destination then carries none either
    (the existing ``login_artifact_missing`` refusals apply); an
    unparseable one is copied as it is (it reads as no login anyway)."""

    _ARTIFACT_NAME = ".claude.json"

    def copy(self, source_dir: Path, destination_dir: Path) -> None:
        # Owner-only, like the file (INFRA-433 re-critique M5).
        destination_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        source = source_dir / self._ARTIFACT_NAME
        try:
            raw = source.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        try:
            document = json.loads(raw)
        except ValueError:
            document = None
        if isinstance(document, dict):
            account = document.get("oauthAccount")
            if isinstance(account, dict):
                account.pop(_PROFILE_STAMP_KEY, None)
            raw = json.dumps(document)
        target = destination_dir / self._ARTIFACT_NAME
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(raw)

    def discard(self, config_dir: Path) -> None:
        shutil.rmtree(config_dir, ignore_errors=True)


@dataclass(frozen=True, slots=True)
class ProbedCredential:
    """INFRA-388 correction 71a462c7 packet 2: the result of ONE
    read -> causal probe -> re-read of a destination store, the
    expected-version protocol every dependent write compares against.
    ``credential`` is the POST-probe live credential (what a write may
    copy; secret, held transiently, ``repr`` hidden) and
    ``version_after`` its version -- a probe that rotated the store
    (the native client renewing a near-expiry token) shows as
    ``version_before != version_after`` and only the post-probe
    credential is ever written. ``verified_uuid_fingerprint`` is the
    account the probe causally verified; ``account_fingerprint`` the
    probe's own ``orgId|email`` digest."""

    credential: dict[str, Any] = dataclass_field(repr=False)
    version_before: str
    version_after: str
    verified_uuid_fingerprint: str
    account_fingerprint: str
    expires_at: datetime | None
    probe_started_at: datetime


def _timestamp_datetime(value: object) -> datetime | None:
    """A ``.claude.json`` timestamp (epoch milliseconds, epoch seconds,
    or ISO-8601 text) as an aware ``datetime``; ``None`` otherwise."""

    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        seconds = float(value) / 1000.0 if float(value) > 1e11 else float(value)
        try:
            return datetime.fromtimestamp(seconds, tz=UTC)
        except (ValueError, OSError, OverflowError):
            return None
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


def _switch_id_for(
    *,
    cell_id: str,
    session_id: str,
    worker_generation: int,
    source_alias: str,
    destination_alias: str,
    nonce: str,
) -> str:
    material = json.dumps(
        [
            cell_id,
            session_id,
            worker_generation,
            source_alias,
            destination_alias,
            nonce,
        ],
        sort_keys=False,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _open_switches_on(
    executor: Any, cell_id: str | None
) -> list[OpenAccountSwitch]:
    """Every unfinished switch (newest first) -- for one cell when
    ``cell_id`` is given, host-wide otherwise. THE one query behind
    :func:`open_switch_for_cell`, :func:`open_switch_for_cell_in`,
    :func:`open_switch_identity_in`, ``AccountSwitch._begin``'s
    concurrent-open-switch guard and its same-store guard (packet 1c);
    ``executor`` is a ``Database`` or a raw ``sqlite3.Connection`` (any
    ``.execute(sql, params)`` -> cursor shape)."""

    sql = (
        "SELECT begun.aggregate_id AS switch_id, begun.payload_json AS "
        "payload_json FROM events AS begun "
        "WHERE begun.event_type = 'account_switch.begun' "
    )
    params: tuple[Any, ...] = ()
    if cell_id is not None:
        sql += "AND json_extract(begun.payload_json, '$.cell_id') = ? "
        params = (cell_id,)
    sql += (
        "AND NOT EXISTS ("
        "SELECT 1 FROM events AS done "
        "WHERE done.aggregate_type = 'account_switch' "
        "AND done.aggregate_id = begun.aggregate_id "
        "AND done.event_type IN "
        "('account_switch.completed', 'account_switch.abandoned') "
        "AND done.sequence > begun.sequence"
        ") ORDER BY begun.sequence DESC"
    )
    result: list[OpenAccountSwitch] = []
    for row in executor.execute(sql, params).fetchall():
        payload = json.loads(str(row["payload_json"]))
        result.append(
            OpenAccountSwitch(
                switch_id=str(row["switch_id"]),
                cell_id=str(payload.get("cell_id") or ""),
                session_id=str(payload.get("session_id") or ""),
                worker_generation=int(payload.get("worker_generation") or 0),
                source_alias=str(payload.get("source_alias") or ""),
                destination_alias=str(payload.get("destination_alias") or ""),
                destination_kind=str(payload.get("destination_kind") or "seat"),
            )
        )
    return result


def _open_switch_for_cell_on(executor: Any, cell_id: str) -> str | None:
    """Shared core for :func:`open_switch_for_cell` (a ``Database``) and
    :func:`open_switch_for_cell_in` (a raw ``sqlite3.Connection``)."""

    found = _open_switches_on(executor, cell_id)
    return None if not found else found[0].switch_id


def open_switch_identity_in(connection: Any, cell_id: str) -> OpenAccountSwitch | None:
    """The EXACT identity of ``cell_id``'s unfinished switch, read on the
    caller's own open transaction, else ``None`` -- what the activation
    guards (``cells._activate_issue_body``, ``lead_rotation.
    _claim_attempt``) refuse WITH (packet 2: a typed
    ``account_switch_in_progress`` naming the switch, re-proven inside
    the activation transaction, never a generic failure)."""

    found = _open_switches_on(connection, cell_id)
    return None if not found else found[0]


def open_switch_for_cell(database: Database, cell_id: str) -> str | None:
    """The ``switch_id`` of an unfinished account switch for ``cell_id``,
    else ``None``.

    "Unfinished" means a journaled ``account_switch.begun`` naming this
    cell with no LATER ``account_switch.completed`` or
    ``account_switch.abandoned`` for that same ``switch_id`` -- an
    abandoned switch (security-critique fix, defect 3) closes the fence
    exactly like a completed one. This is the read-only check
    ``cells.py``'s dispatch admission gate (a coarse, informative pre-
    check outside any transaction), ``cells.py``'s OWN activation-
    transaction commit-time backstop (:func:`open_switch_for_cell_in`,
    security-critique fix defect 7 -- mirrors the ``execution_allowed``
    system-hold backstop already there), ``lead_rotation.py``'s
    rotation-claim gate, and ``AccountSwitch._begin``'s own concurrent-
    open-switch guard all call (INFRA-370) so a cell mid-switch admits
    no new work, starts no new rotation attempt, and begins no SECOND
    concurrent switch -- without importing this leaf module's phase
    machinery, only this one pure read.
    """

    return _open_switch_for_cell_on(database, cell_id)


def open_switch_for_cell_in(connection: Any, cell_id: str) -> str | None:
    """Connection-scoped mirror of :func:`open_switch_for_cell`, for a
    caller composing this read into its OWN already-open transaction
    (e.g. ``cells._activate_issue_body``'s commit-time backstop) rather
    than opening a second one."""

    return _open_switch_for_cell_on(connection, cell_id)


class ProfileCapacityEvidence:
    """Durable capacity-evidence port backed by the orchestrator database.

    Reads satisfy the ``CapacityEvidencePort`` protocol consumed by
    ``ProfilePool``; the newest observation per (profile_alias, model)
    is the current evidence. Lives in this leaf module (Sol correction
    da84180a packet 1: ONE durable account identity and ONE capacity
    predicate for every path) so that :class:`AccountSwitch` and
    ``ProfilePool`` read the very same rows through the very same port;
    ``cells.py`` re-exports it under the same name for every existing
    composition site.

    ``model`` is an opaque durable-dimension key, not necessarily a
    literal model name: INFRA-382 (Sol correction 64d8dfec packet 2)
    gives the native session-cap family its own key
    (``profiles.capacity_model_for_limit_kind``, e.g. ``"fable:session"``)
    distinct from the weekly-Fable/monthly-spend family's plain
    ``"fable"`` -- this method itself needs no change to serve either;
    it just reads whichever ``model`` key its caller names.
    """

    def __init__(self, database: Database) -> None:
        self._database = database

    def latest(
        self,
        profile_alias: str,
        model: str,
    ) -> CapacityObservation | None:
        row = self._database.execute(
            "SELECT profile_alias, model, state, source, observed_at, "
            "resets_at, detail, limit_kind FROM profile_capacity_observations "
            "WHERE profile_alias = ? AND model = ? "
            "ORDER BY observation_id DESC LIMIT 1",
            (profile_alias, model),
        ).fetchone()
        if row is None:
            return None
        resets_at = row["resets_at"]
        return CapacityObservation(
            profile_alias=str(row["profile_alias"]),
            model=str(row["model"]),
            state=str(row["state"]),
            source=str(row["source"]),
            observed_at=datetime.fromisoformat(str(row["observed_at"])),
            resets_at=(
                datetime.fromisoformat(str(resets_at)) if resets_at else None
            ),
            detail=str(row["detail"]) if row["detail"] else None,
            limit_kind=str(row["limit_kind"]) if row["limit_kind"] else None,
        )

    def account_fingerprint(self, profile_alias: str) -> str | None:
        """``profile_alias``'s current real-account fingerprint (INFRA-
        370), from the newest ``account_switch.bound`` event naming it
        as either side. ``None`` when no switch has ever bound it --
        an alias that never ran a switch has no durably recorded
        account identity here."""

        alias_fingerprints = self._latest_account_fingerprints()
        return alias_fingerprints.get(profile_alias)

    def account_uuid_fingerprint(self, profile_alias: str) -> str | None:
        """INFRA-388: ``profile_alias``'s current server-verified account
        UUID fingerprint, from the newest seat binding that carries one
        (``account_switch.bound`` or a seat ``account_alias.bound``);
        ``None`` when its newest binding predates UUID binding."""

        return self._latest_account_fingerprints(prefer_uuid=True).get(
            profile_alias
        )

    def linked_aliases(self, profile_alias: str) -> frozenset[str]:
        """Every OTHER alias currently sharing ``profile_alias``'s real-
        account fingerprint (INFRA-370), i.e. every alias whose own
        NEWEST ``account_switch.bound`` link names the same account.
        Empty when ``profile_alias`` has no recorded link, or nothing
        else currently shares it.

        A completed :class:`AccountSwitch` journals
        ``account_switch.bound`` with ``{seat_alias, destination_alias,
        account_fingerprint}`` -- the seat now runs the SAME account as
        its destination alias. ``profiles.capacity_admission_refusal``
        duck-types this method so a capacity observation on EITHER
        alias caps every alias sharing that account. Grouped by each
        alias's OWN newest link -- an alias that later switched onto a
        DIFFERENT account is correctly excluded from a stale group.
        """

        alias_fingerprints = self._latest_account_fingerprints(prefer_uuid=True)
        fingerprint = alias_fingerprints.get(profile_alias)
        if fingerprint is None:
            return frozenset()
        return frozenset(
            alias
            for alias, alias_fingerprint in alias_fingerprints.items()
            if alias_fingerprint == fingerprint and alias != profile_alias
        )

    def _latest_account_fingerprints(
        self, *, prefer_uuid: bool = False
    ) -> dict[str, str]:
        """Every SEAT alias's newest account binding, keyed by alias
        (sequence-ascending scan, so a later row always wins over an
        earlier one for the same alias).

        Sources, merged in journal order: ``account_switch.bound``
        (the seat and -- for a seat-kind destination only -- the
        destination alias; a canonical destination is not a seat alias
        and holds no capacity evidence, so it never enters this map) and
        INFRA-388's seat ``account_alias.bound`` (a rebind after a
        verified manual login). With ``prefer_uuid`` the row's
        ``account_uuid_fingerprint`` is used when present and its
        ``account_fingerprint`` otherwise, so rows that predate UUID
        binding keep grouping among themselves; without it the
        ``orgId|email`` fingerprint is always used (the value a fresh
        ``claude auth status`` probe is comparable with).
        """

        rows = self._database.execute(
            "SELECT sequence, event_type, payload_json FROM events "
            "WHERE event_type IN ('account_switch.bound', 'account_alias.bound') "
            "ORDER BY sequence"
        ).fetchall()
        latest: dict[str, str] = {}
        for row in rows:
            payload = json.loads(str(row["payload_json"]))
            fingerprint = payload.get("account_fingerprint")
            if prefer_uuid and payload.get("account_uuid_fingerprint"):
                fingerprint = payload.get("account_uuid_fingerprint")
            if not fingerprint:
                continue
            if str(row["event_type"]) == "account_alias.bound":
                if payload.get("kind") != "seat" or not payload.get("alias"):
                    continue
                latest[str(payload["alias"])] = str(fingerprint)
                continue
            alias_keys = ["seat_alias"]
            if str(payload.get("destination_kind") or "seat") == "seat":
                alias_keys.append("destination_alias")
            for alias_key in alias_keys:
                alias = payload.get(alias_key)
                if alias:
                    latest[str(alias)] = str(fingerprint)
        return latest


# --------------------------------------------------------------------------
# Account identity (INFRA-370 steering point 2)
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AccountIdentity:
    """Raw account-identity fields read from ``claude auth status
    --json`` -- held only transiently in memory, NEVER journaled,
    logged, or placed in an exception; only :meth:`fingerprint` (a
    16-hex, non-reversible digest) ever leaves this object's callers.

    ``config_directory`` is not identity material (it is a filesystem
    path, not an account secret) -- it exists solely so a caller can
    verify the probe actually ran against the profile it was launched
    for (the exact ``configDirectory`` key confirmed live in 2.1.274),
    catching a stale or misrouted probe before it ever informs
    ``same_account``.
    """

    org_id: str
    email: str
    config_directory: str | None
    #: INFRA-388 B5: ``False`` when the probe itself reported the login
    #: as gone (``loggedIn`` false) -- ``org_id``/``email`` are then
    #: empty and :meth:`fingerprint` must not be used.
    logged_in: bool = True

    def fingerprint(self) -> str:
        """A stable, non-reversible identity fingerprint: sha256 over
        the canonical ``orgId|email`` (the exact confirmed 2.1.274
        keys), truncated to 16 hex. Never the raw ``org_id``/``email``
        themselves."""

        material = f"{self.org_id}|{self.email}"
        return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


class AccountIdentityPort(Protocol):
    """Resolves the real underlying account behind a profile's live
    credentials -- the INFRA-370 identity used for ``same_account``
    detection, the preserved-credential item's key, and the durable
    alias->account grouping. Never a token hash."""

    def resolve(self, profile_env: Mapping[str, str]) -> AccountIdentity | None:
        """The account behind whatever profile ``profile_env`` launches
        as (``CLAUDE_CONFIG_DIR`` set), or ``None`` when it cannot be
        resolved (not logged in, or ``orgId``/``email`` is missing)."""
        ...


class ClaudeAuthStatusIdentity:
    """Production :class:`AccountIdentityPort` over ``claude auth status
    --json`` -- the SAME command ``profiles.ClaudeProfileProbe`` and
    :class:`AdoptionBarrierPort` production implementations already
    run, reading fields those callers discard. This read is PASSIVE
    (live verification 2026-09-19: no artifact rewrite, no credential
    refresh) -- it supplies ``orgId``/``email``, ``configDirectory`` and
    ``loggedIn`` (login-expiry detection), never causal evidence. The
    causal probe is :meth:`turn`: the composed
    :class:`ClaudePromptTurnIdentity` (so every production composition
    that names this class as its ``account_identity`` also carries the
    :class:`IdentityTurnPort`). An INJECTED ``command`` runner is shared
    by both -- a composition test's one fake ``claude`` -- while the
    default builds the turn its own bounded runner.

    Schema confirmed live on 2.1.274 (read-only capture, key names
    only, no values, on the operator's own profile): ``{loggedIn: bool,
    authMethod: str, apiProvider: str, analyticsDisabled: bool,
    projectsDirectory: str, configDirectory: str, email: str, orgId:
    str, orgName: str, subscriptionType: str}``. This reads exactly
    ``orgId`` and ``email`` -- no candidate-key guessing -- and refuses
    (returns ``None``, which the caller turns into
    ``account_identity_unavailable``) when either is missing or not
    logged in.
    """

    def __init__(
        self,
        command: JsonCommand | None = None,
        *,
        turn: IdentityTurnPort | None = None,
    ) -> None:
        self._command = command or SubprocessJsonCommand()
        self._turn: IdentityTurnPort = (
            turn if turn is not None else ClaudePromptTurnIdentity(command)
        )

    def turn(self, profile_env: Mapping[str, str]) -> IdentityTurn:
        """The causal probe: one bounded native turn (see
        :class:`ClaudePromptTurnIdentity`)."""

        return self._turn.turn(profile_env)

    def client_version(self, profile_env: Mapping[str, str]) -> str | None:
        """The composed turn's client-version read (INFRA-433 I4)."""

        reader = getattr(self._turn, "client_version", None)
        return reader(profile_env) if callable(reader) else None

    def resolve(self, profile_env: Mapping[str, str]) -> AccountIdentity | None:
        result = self._command.run_json(
            ["claude", "auth", "status", "--json"], dict(profile_env)
        )
        if result.get("loggedIn") is False:
            # INFRA-388 B5: an explicit logged-out answer is reported as
            # such (``grant_revoked`` on a complete store), never
            # folded into "identity unavailable".
            config_directory = result.get("configDirectory")
            return AccountIdentity(
                org_id="",
                email="",
                config_directory=(
                    config_directory if isinstance(config_directory, str) else None
                ),
                logged_in=False,
            )
        if result.get("loggedIn") is not True:
            return None
        org_id = result.get("orgId")
        email = result.get("email")
        if not isinstance(org_id, str) or not org_id:
            return None
        if not isinstance(email, str) or not email:
            return None
        config_directory = result.get("configDirectory")
        return AccountIdentity(
            org_id=org_id,
            email=email,
            config_directory=(
                config_directory if isinstance(config_directory, str) else None
            ),
        )


# --------------------------------------------------------------------------
# INFRA-388: the causal identity probe -- ONE bounded native prompt turn
# --------------------------------------------------------------------------

#: THE identity probe that produces causal evidence (live verification
#: 2026-09-19, ``infra388-v0-native-refresh-evidence.md`` CORRECTION +
#: Final conclusion): exactly this argv, exec'd directly (a list, never
#: a shell string). ``claude auth status --json`` is PASSIVE -- it never
#: rewrites the login artifact and never refreshes the credential -- so
#: it cannot be the causal probe; one minimal ``-p`` turn re-fetches
#: the server profile (``profileFetchedAt`` advanced, the artifact
#: rewritten) and rotates an expired access token.
IDENTITY_TURN_ARGV: tuple[str, ...] = (
    "claude",
    "-p",
    "Reply with exactly RENEWAL_OK and nothing else.",
    "--model",
    "haiku",
    "--max-turns",
    "1",
    "--output-format",
    "json",
    "--no-session-persistence",
)

#: The turn's own subprocess bound (``SubprocessJsonCommand`` kills the
#: child on expiry, carrying none of its output). Observed live: ~8 s
#: including the token rotation. Generous for a slow model round trip,
#: still well inside the attempt's shared deadline
#: (``DEFAULT_ADOPTION_POLL_DEADLINE_SECONDS``, 180 s), which cuts the
#: probe off first when the attempt is already short of budget.
DEFAULT_IDENTITY_TURN_TIMEOUT_SECONDS = 60.0

#: INFRA-433 (security critique I4): the passive client-version read,
#: run once per ``verify-account`` and journaled on the binding event
#: (``client_version``) -- the version whose profile behaviour the
#: verification relied on. No token material; never causal evidence.
CLIENT_VERSION_ARGV: tuple[str, ...] = ("claude", "--version")
DEFAULT_CLIENT_VERSION_TIMEOUT_SECONDS = 10.0
_CLIENT_VERSION_PATTERN = re.compile(r"\b(\d+\.\d+\.\d+)\b")


def _run_version_command(argv: list[str], env: dict[str, str]) -> str | None:
    try:
        result = subprocess.run(
            argv,
            env=env,
            capture_output=True,
            text=True,
            timeout=DEFAULT_CLIENT_VERSION_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


#: The CLI's structured ``result`` text for a directory without a
#: usable login (``is_error`` true, exit status 1). Matched case-
#: insensitively on the structured field only; the text never travels.
_NOT_LOGGED_IN_MARKER = "not logged in"


@dataclass(frozen=True, slots=True)
class IdentityTurn:
    """The structured outcome of ONE bounded native prompt turn, the
    only thing the :class:`IdentityTurnPort` reports. ``logged_in`` is
    ``True`` when the turn completed under the directory's login
    (``is_error`` false -- the artifact was rewritten and the credential
    refreshed if it was due), ``False`` when the turn reported the
    directory NOT logged in (``is_error`` true with the CLI's "Not
    logged in" result, whatever the exit status), and ``None`` when the
    turn failed for any other reason -- ``failure`` then names a fixed,
    non-secret class: ``turn_error`` (``is_error`` true, another
    result), ``probe_timed_out`` (the runner killed the child),
    ``process_failed`` (non-zero exit without a JSON result),
    ``spawn_failed`` (the binary could not be started) or
    ``malformed_output`` (no JSON object). The turn's text never leaves
    the port."""

    logged_in: bool | None
    failure: str | None = None

    @property
    def completed(self) -> bool:
        return self.logged_in is True


class IdentityTurnPort(Protocol):
    """The causal identity probe: run ONE bounded native turn under the
    launch environment ``profile_env`` (``CLAUDE_CONFIG_DIR`` set) and
    report its structured outcome. :meth:`AccountSwitch._probe_verified`
    snapshots the login artifact before and after this call and lets the
    :class:`IdentityEvidencePort` decide. COST: one minimal model turn
    on the probed account -- callers run it only at enrolment, switch
    and renewal boundaries, never per maintenance tick."""

    def turn(self, profile_env: Mapping[str, str]) -> IdentityTurn: ...


def identity_turn_environment(profile_env: Mapping[str, str]) -> dict[str, str]:
    """The exact environment the identity turn runs under (the live
    verification's environment rule): the launch environment (the
    daemon's own ``os.environ`` plus ``CLAUDE_CONFIG_DIR`` in production)
    with EVERY ``CLAUDE*`` variable removed -- a daemon started from a
    Claude session carries ``CLAUDECODE``/``CLAUDE_CODE_*``/
    ``CLAUDE_PID``/... markers that make the child believe it is nested
    or route it elsewhere -- and every provider-route key scrubbed
    (:data:`~hermes_orchestrator.provider_routes.MAX_ROUTE_SCRUBBED_KEYS`:
    an API key or proxy would answer for the account under test), then
    ``CLAUDE_CONFIG_DIR`` set to exactly the probed directory -- the ONE
    config-dir source. Everything else (``HOME``, ``PATH``, the Keychain
    session) is kept: never ``env -i`` (the Keychain is unreadable under
    an emptied environment on the operator's host) and never a login
    shell (the seat shell defines a ``claude`` FUNCTION that rewrites
    ``CLAUDE_CONFIG_DIR`` by cwd) -- the argv is exec'd directly."""

    config_dir = profile_env.get("CLAUDE_CONFIG_DIR")
    if not config_dir:
        raise ValueError(
            "the identity turn requires CLAUDE_CONFIG_DIR in the launch environment"
        )
    environment = {
        key: value
        for key, value in profile_env.items()
        if not key.startswith("CLAUDE") and key not in MAX_ROUTE_SCRUBBED_KEYS
    }
    environment["CLAUDE_CONFIG_DIR"] = config_dir
    return environment


def _classify_turn_result(result: Mapping[str, Any]) -> IdentityTurn:
    """Only the structured fields decide (``is_error``, and the fixed
    "Not logged in" marker in ``result``); the text itself never
    travels further than this function."""

    is_error = result.get("is_error")
    if is_error is False:
        return IdentityTurn(logged_in=True)
    text = result.get("result")
    if (
        is_error is True
        and isinstance(text, str)
        and _NOT_LOGGED_IN_MARKER in text.lower()
    ):
        return IdentityTurn(logged_in=False, failure="not_logged_in")
    return IdentityTurn(
        logged_in=None,
        failure="turn_error" if is_error is True else "malformed_output",
    )


class ClaudePromptTurnIdentity:
    """Production :class:`IdentityTurnPort`: ONE bounded ``claude -p``
    turn -- :data:`IDENTITY_TURN_ARGV` exactly, under
    :func:`identity_turn_environment`, through a bounded
    :class:`~hermes_orchestrator.profiles.SubprocessJsonCommand`
    (``timeout_seconds``; an injected runner keeps its own bound). This
    is the probe the live verification demonstrated to re-fetch the
    profile (``profileFetchedAt`` advanced) and rotate an expired access
    token; ``auth status`` demonstrably does neither. The CLI exits 1
    for "Not logged in" while still printing its JSON result, so a
    non-zero exit is classified from that structured output (never its
    text); a killed child is ``probe_timed_out``."""

    def __init__(
        self,
        command: JsonCommand | None = None,
        *,
        timeout_seconds: float = DEFAULT_IDENTITY_TURN_TIMEOUT_SECONDS,
        version_command: Callable[[list[str], dict[str, str]], str | None]
        | None = None,
    ) -> None:
        self._command: JsonCommand = (
            command
            if command is not None
            else SubprocessJsonCommand(timeout_seconds=timeout_seconds)
        )
        self._version_command = version_command or _run_version_command

    def client_version(self, profile_env: Mapping[str, str]) -> str | None:
        """INFRA-433 (I4): ``claude --version`` under the identity turn's
        own environment, reduced to its ``X.Y.Z`` -- ``None`` when it
        cannot be read (never a refusal)."""

        output = self._version_command(
            list(CLIENT_VERSION_ARGV), identity_turn_environment(profile_env)
        )
        match = _CLIENT_VERSION_PATTERN.search(output or "")
        return match.group(1) if match else None

    @staticmethod
    def command_line() -> list[str]:
        return list(IDENTITY_TURN_ARGV)

    def turn(self, profile_env: Mapping[str, str]) -> IdentityTurn:
        environment = identity_turn_environment(profile_env)
        try:
            result = self._command.run_json(self.command_line(), environment)
        except ProbeFailed as error:
            # Sol correction c506a423 packet 1: the production runner
            # (``profiles.SubprocessJsonCommand``) raises exactly this
            # type for all three of the untyped exceptions the branches
            # below used to classify -- a missing executable, a
            # non-zero exit with no parseable JSON body, and a
            # zero-exit body that is not a JSON object -- so
            # ``error.kind`` (one of ``spawn_failed``/``process_failed``/
            # ``malformed_output``, the SAME names those branches
            # already produced) IS the outcome; there is no body left
            # to reclassify, and the message is never read (it may
            # carry stderr/account identity).
            return IdentityTurn(logged_in=None, failure=error.kind)
        except TimeoutError:
            # ``profiles.ProbeTimedOut``: the child was killed and none
            # of its output travels with the exception.
            return IdentityTurn(logged_in=None, failure="probe_timed_out")
        except OSError:
            # The production runner never raises this directly any more
            # (it is wrapped as ``ProbeFailed`` above) -- kept only for
            # an injected ``JsonCommand`` test double that raises a bare
            # ``OSError`` itself, as existing doubles in
            # ``test_account_switch.py`` do.
            return IdentityTurn(logged_in=None, failure="spawn_failed")
        except ValueError:
            # Same reasoning as the ``OSError`` branch above, for a
            # double that raises a bare ``ValueError`` directly instead
            # of going through ``SubprocessJsonCommand``.
            return IdentityTurn(logged_in=None, failure="malformed_output")
        return _classify_turn_result(result)


# --------------------------------------------------------------------------
# Ports
# --------------------------------------------------------------------------


class CredentialStorePort(Protocol):
    """The seat credential-store boundary -- never logs, never returns a
    refresh token from a write path, never persists one on a write
    path either.

    ``preserve``/``read_preserved``/``restore_preserved``/
    ``delete_preserved`` are keyed by ``account_key`` (an
    :class:`AccountIdentity` fingerprint), NOT by ``switch_id``: the
    preserved item is a durable, reusable vault for that ACCOUNT's own
    credentials (refresh grant included), addressable by identity so a
    later switch of any seat back onto this same account -- or a retry
    of this one -- finds it. It is deliberately never auto-deleted on a
    successful ``bind`` (see :meth:`AccountSwitch._bind`'s docstring).

    Sol correction 034ca33a packet 3: the four MUTATING methods below
    (``write_access_only``/``preserve``/``restore_preserved``/
    ``delete_preserved``) may be implemented as either a plain sync
    callable or a coroutine function -- :func:`_mutate_under_budget`
    (every caller's only entry point to them) detects which and runs it
    accordingly, natively on the event loop when it is a coroutine
    function (genuinely cancellable: see
    :class:`SecurityCommandCredentialStore`), off it on a dedicated
    thread otherwise (every in-memory test double). ``read``/
    ``read_preserved`` stay plain sync callables either way -- they run
    through :func:`_under_budget`, whose ``deadline_exhausted`` refusal
    is exact ("nothing was written") only because nothing here mutates.
    """

    def read(self, config_dir: Path) -> dict[str, Any] | None:
        """The stored ``claudeAiOauth`` object for ``config_dir``, or
        ``None`` when the store carries nothing readable."""
        ...

    def write_access_only(
        self, config_dir: Path, credential: Mapping[str, Any]
    ) -> None | Awaitable[None]:
        """Persist an ACCESS-ONLY mirror of ``credential`` at
        ``config_dir``: ``refreshToken``/``refreshTokenExpiresAt`` are
        stripped before anything is written; ``accessToken`` and
        ``expiresAt`` (and any other non-refresh field) are kept."""
        ...

    def preserve(self, config_dir: Path, account_key: str) -> None | Awaitable[None]:
        """COPY ``config_dir``'s CURRENT credential (complete, refresh
        grant included) into the durable item keyed by ``account_key``:
        the source is READ, never modified, moved or emptied (critique
        of ``6c3a5d3d``, F10 -- both implementations copy, and the
        documented MOVE would have a conforming implementation empty a
        store this runtime must never write).

        Idempotent when an existing preserved item under ``account_key``
        already holds the SAME content (no-op). Raises when it holds
        DIFFERING content -- a preserved identity is never silently
        overwritten. Raises when ``config_dir`` has no live credential
        to preserve.
        """
        ...

    def read_preserved(self, account_key: str) -> dict[str, Any] | None:
        """The preserved credential under ``account_key``, or ``None``."""
        ...

    def restore_preserved(
        self, config_dir: Path, account_key: str
    ) -> None | Awaitable[None]:
        """Write the preserved item under ``account_key`` back into
        ``config_dir``'s live store, exactly. Raises when no such
        preserved item exists."""
        ...

    def delete_preserved(self, account_key: str) -> None | Awaitable[None]:
        """Remove a preserved item that is no longer needed. Idempotent:
        a missing one is not an error. Never called automatically by
        :class:`AccountSwitch` -- see the class docstring above -- except
        (INFRA-535 part B) to retire a PROVEN-stale item, write-ahead
        receipted, immediately before ``preserve`` replaces it with a
        complete credential of the same account."""
        ...

    def delete_scratch(self, config_dir: Path) -> None | Awaitable[None]:
        """INFRA-433: remove the LIVE item of a Harness-owned directory
        -- a forced re-fetch scratch copy or a credential-renewal
        snapshot (:func:`is_harness_scratch_dir`; any other directory
        raises and nothing is deleted). Idempotent: an absent item is a
        confirmed delete. Raises when the delete is not confirmed."""
        ...


#: The exact fields ``keychain-probe.py``/``probe.py`` proved must never
#: leave a source profile's own store: a refresh grant is never copied
#: into an access-only mirror.
_REFRESH_ONLY_FIELDS = ("refreshToken", "refreshTokenExpiresAt")

#: ``security delete-generic-password``'s exit status for "the item
#: could not be found": a delete of an absent item is already done.
_SECURITY_ITEM_NOT_FOUND = 44

#: The native client's Keychain service for the default login (no
#: ``CLAUDE_CONFIG_DIR``).
DEFAULT_LOGIN_SERVICE = "Claude Code-credentials"


class CredentialItemUnreadable(RuntimeError):
    """A ``security`` read failed for a reason other than definite
    absence (exit 44): never evidence that the item is absent."""


class CredentialReplaceRefused(RuntimeError):
    """:meth:`SecurityCommandCredentialStore.replace_oauth` refused
    BEFORE running any write: the item is unchanged. Internal to the
    store's callers (``usage-census`` reports it as a status detail);
    the subclass says why, and no message carries item content."""


class CredentialItemAbsent(CredentialReplaceRefused):
    """The item to replace does not exist (exit 44)."""


class CredentialGrantChanged(CredentialReplaceRefused):
    """Compare-and-set: the stored refresh grant is not the expected one."""


class CredentialPayloadNotStdinSafe(CredentialReplaceRefused):
    """The write line fails :func:`security_add_line` (too long, or an
    account/service outside the plain-word form)."""


class CredentialGrantUnreadable(CredentialReplaceRefused):
    """The compare-and-set read of the stored grant failed for a reason
    other than definite absence: nothing was written."""


class CredentialWriteUnconfirmed(RuntimeError):
    """The write ran but reading the item back did not show exactly what
    was written (or the write's exit status was not 0)."""


#: INFRA-602: the longest ``security -i`` stdin line (newline included)
#: this module sends. ``security -i`` reads one command per line into a
#: fixed buffer (believed to be 4096 bytes; not measured against the real
#: binary, which no test runs), so a longer line could be cut and its tail
#: run as another command. Kept below that with a margin.
SECURITY_STDIN_MAX_LINE = 4000

#: Room left for a refresh to grow ``claudeAiOauth`` (new tokens, a new
#: ``expiresAt``): the pre-POST check proves the CURRENT item fits with
#: this many bytes of hex to spare, so the refreshed one still fits.
SECURITY_REFRESH_HEADROOM = 1024

#: INFRA-434 S1 (``keychain._BARE_WORD``): the only words ``security -i``
#: passes through verbatim.
_SECURITY_BARE_WORD = re.compile(r"[A-Za-z0-9._~-]+")

#: A Keychain service the native client names ``Claude Code-credentials-
#: <sha8>`` holds a space, so it is sent single-quoted -- the form
#: ``_write`` has always sent and ``keychain-probe.py`` proved live -- and
#: only with plain-word characters and spaces inside the quotes (no quote,
#: no backslash: nothing ``security -i`` could read differently).
_SECURITY_QUOTED_SERVICE = re.compile(r"[A-Za-z0-9._~ -]+")


def security_add_line(
    account: str, service: str, payload: str, *, headroom: int = 0
) -> str | None:
    """INFRA-602 (INFRA-434 S1 pattern): the ONE ``security -i`` stdin
    line that stores ``payload`` under ``service`` with
    ``add-generic-password -U``, or ``None`` when it cannot be proven to
    reach the Keychain verbatim.

    ``security -i`` splits its line with its own rules, not POSIX quoting,
    so no JSON is ever quoted: the payload goes as ``-X`` hex (a plain
    word whatever the item holds), the account must be a plain word, and
    the service a single-quoted run of plain-word characters and spaces.
    The line, newline included, must be at most
    :data:`SECURITY_STDIN_MAX_LINE` bytes less ``headroom``."""

    if not _SECURITY_BARE_WORD.fullmatch(account):
        return None
    if not _SECURITY_QUOTED_SERVICE.fullmatch(service):
        return None
    words = [
        "add-generic-password",
        "-U",
        "-a",
        account,
        "-s",
        f"'{service}'" if " " in service else service,
        "-X",
        payload.encode("utf-8").hex(),
    ]
    line = " ".join(words) + "\n"
    if len(line.encode("utf-8")) > SECURITY_STDIN_MAX_LINE - headroom:
        return None
    return line


#: :meth:`SecurityCommandCredentialStore.read_item`'s marker for an item
#: that did not decode as JSON.
_UNDECODABLE = object()

#: The parent directory name every forced re-fetch scratch copy lives
#: under (``<state_dir>/account_switch/identity-refetch``).
IDENTITY_REFETCH_ROOT_NAME = "identity-refetch"


def is_harness_scratch_dir(config_dir: Path) -> bool:
    """INFRA-433 (re-critique M1 and the renewal snapshot follow-up): the
    ONLY directories whose LIVE keychain item this runtime ever deletes.
    ``config_dir`` must be absolute and be either

    - a forced re-fetch scratch copy: named ``identity-refetch-*`` directly
      under a directory named ``identity-refetch``; or
    - a credential-renewal snapshot: directly under ``credential_renewal/
      snapshots`` (its ``.owner`` marker is not required: a successor's
      recovery removes it before the snapshot is discarded).

    A canonical or seat directory is never either shape."""

    if not config_dir.is_absolute():
        return False
    parent = config_dir.parent
    if parent.name == IDENTITY_REFETCH_ROOT_NAME:
        return config_dir.name.startswith(IDENTITY_REFETCH_SCRATCH_PREFIX)
    return parent.name == "snapshots" and parent.parent.name == "credential_renewal"


async def discard_harness_scratch(
    config_dir: Path,
    *,
    deletes: Sequence[Callable[[], Any]],
    discard: Callable[[Path], None],
) -> bool:
    """INFRA-433 re-critique I1: THE cleanup of a Harness-owned directory
    that locates keychain items (a forced re-fetch scratch copy, a
    renewal snapshot). Each of ``deletes`` (sync or async) must be
    CONFIRMED before the directory is removed: a failed delete keeps the
    directory as the tombstone the next sweep finds it by (the
    directory is the only thing that recomputes the item's service).

    A cancellation or interrupt (any ``BaseException``) while a delete
    runs does not skip cleanup: that delete is retried once, the
    directory step still runs, and the interruption is re-raised after.
    Every other failure is swallowed -- cleanup never hides a verdict.
    Returns whether the directory was removed."""

    interrupted: BaseException | None = None
    confirmed = True
    for delete in deletes:
        done = False
        for _attempt in range(2):
            try:
                result = delete()
                if inspect.isawaitable(result):
                    await result
                done = True
                break
            except Exception:
                break
            except BaseException as error:  # re-raised below, after cleanup
                interrupted = interrupted or error
        confirmed = confirmed and done
    if confirmed:
        with suppress(Exception):
            discard(config_dir)
        shutil.rmtree(config_dir, ignore_errors=True)
    if interrupted is not None:
        raise interrupted
    return confirmed


class SecurityCommandCredentialStore:
    """Production :class:`CredentialStorePort` over the macOS ``security``
    CLI -- exactly the shape proven live in ``keychain-probe.py``:
    ``find-generic-password`` to read, ``security -i`` fed
    ``add-generic-password -U`` on stdin to write (the password argument
    never rides argv, matching the proven probe and INFRA-185's own
    ``cmux.py`` precedent of never putting a secret in argv or an
    exception), and ``delete-generic-password`` to remove a preserved
    item. Every value stays out of logs and exceptions: a failed
    subprocess call raises with its returncode only, never captured
    stdout/stderr (which could carry the credential JSON).

    Sol correction f53b8ff7 packet 3: every ``security`` call is a
    bounded subprocess boundary -- a hung ``security`` never outlives
    the call indefinitely. READS run through the synchronous ``_run``
    (``subprocess.run(..., timeout=timeout_seconds)``, off the event
    loop via :func:`_under_budget`); its own bound is generous, and the
    caller's ``deadline_exhausted`` refusal on expiry is exact ("nothing
    was written") because nothing here mutates.

    Sol correction 034ca33a packet 3: the MUTATING calls
    (``write_access_only``/``preserve``/``restore_preserved``/
    ``delete_preserved``) are ``async def`` and run their ``security``
    subprocess natively on the event loop via
    ``asyncio.create_subprocess_exec`` (:meth:`_run_async`) instead of a
    worker thread -- so cancelling the awaiting call (either this
    class's own ``timeout_seconds`` bound, or the switch attempt's
    shared deadline through :func:`_mutate_under_budget`) genuinely
    kills the child and awaits its exit BEFORE propagating: a
    DEFINITIVE terminal result (a returncode, or confirmed killed)
    rather than an unkillable thread whose outcome stays unknown until
    it happens to finish on its own. :class:`AccountSwitch` still never
    ASSUMES which one occurred from a bare timeout -- it raises
    ``credential_write_outcome_unknown`` and reconciles the live store
    against the write-ahead intent either way, since even a confirmed
    kill does not prove which side of the keychain commit it landed on.
    """

    #: Upper bound on one ``security`` subprocess, after which it is
    #: killed and the call raises. Generous for a Keychain round trip.
    DEFAULT_TIMEOUT_SECONDS = 30.0

    def __init__(
        self,
        *,
        account: str | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        runner: Callable[..., Any] | None = None,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("credential store timeout must be positive")
        self._account = account or os.environ.get("USER", "")
        self._timeout_seconds = timeout_seconds
        #: The synchronous ``subprocess.run`` stand-in (tests pass a fake
        #: ``security``); ``None`` resolves ``subprocess.run`` per call.
        self._runner = runner

    def _run(self, argv: list[str], *, input_text: str | None = None) -> Any:
        """One bounded ``security`` subprocess; killed on timeout. Raises
        ``RuntimeError`` by class only -- never output."""

        try:
            return (self._runner or subprocess.run)(
                argv,
                input=input_text,
                capture_output=True,
                text=True,
                timeout=self._timeout_seconds,
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(
                "credential store call timed out (the security subprocess "
                "was killed; its outcome is unknown)"
            ) from error

    @staticmethod
    def _service(config_dir: Path) -> str:
        return (
            "Claude Code-credentials-"
            + hashlib.sha256(str(config_dir).encode("utf-8")).hexdigest()[:8]
        )

    @staticmethod
    def _preserved_service(account_key: str) -> str:
        # account_key is already a 16-hex, non-reversible fingerprint --
        # safe to place directly in a keychain service name.
        return "Claude Code-credentials-preserved-" + account_key

    def _find_argv(self, service: str) -> list[str]:
        return [
            "security",
            "find-generic-password",
            "-a",
            self._account,
            "-w",
            "-s",
            service,
        ]

    def _find(self, service: str) -> dict[str, Any] | None:
        return self._decode_found(self._run(self._find_argv(service)))

    async def _find_async(self, service: str) -> dict[str, Any] | None:
        """The read half of a MUTATING method (``preserve``,
        ``restore_preserved``), run through :meth:`_run_async` like the
        write half. INFRA-388 (review of abce355): those methods run
        INSIDE the caller's open ``BEGIN IMMEDIATE`` (the fence check and
        the store write share one transaction), so every ``security``
        call they make has to be cancellable by the switch's shared
        deadline -- a synchronous :meth:`_find` there blocked the event
        loop AND held SQLite's write lock for up to this store's own
        ``timeout_seconds`` per call, whatever the deadline said."""

        return self._decode_found(await self._run_async(self._find_argv(service)))

    @staticmethod
    def _decode_found(result: Any) -> dict[str, Any] | None:
        if result.returncode != 0:
            return None
        try:
            value = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise RuntimeError(
                "credential store item did not decode as JSON"
            ) from error
        oauth = value.get("claudeAiOauth") if isinstance(value, dict) else None
        return dict(oauth) if isinstance(oauth, dict) else None

    async def _run_async(
        self, argv: list[str], *, input_text: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        """The MUTATING counterpart to :meth:`_run` (Sol correction
        034ca33a packet 3): runs ``argv`` via
        ``asyncio.create_subprocess_exec``, entirely on the event loop --
        no worker thread. Cancelling the awaiting task (this method's own
        ``timeout_seconds`` bound below, or an outer caller cancelling
        the coroutine directly, e.g. :func:`_mutate_under_budget` timing
        out the shared deadline) kills the child and awaits its exit
        before the cancellation completes or this raises: the caller
        always gets a DEFINITIVE result, never a subprocess left running
        past its own knowledge of it. Raises ``RuntimeError`` by class
        only -- never output, exactly like :meth:`_run`."""

        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE if input_text is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdin_bytes = input_text.encode("utf-8") if input_text is not None else None
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(stdin_bytes), timeout=self._timeout_seconds
            )
        except TimeoutError as error:
            process.kill()
            await process.wait()
            raise RuntimeError(
                "credential store call timed out (the security subprocess "
                "was killed; its outcome is unknown)"
            ) from error
        except asyncio.CancelledError:
            # An outer caller (the switch attempt's shared deadline)
            # cancelled this call directly: kill the child, await its
            # exit -- a DEFINITIVE "did not complete" -- THEN propagate
            # the cancellation, never swallow it.
            process.kill()
            await process.wait()
            raise
        return subprocess.CompletedProcess(
            argv,
            process.returncode if process.returncode is not None else -1,
            stdout.decode("utf-8") if stdout else "",
            stderr.decode("utf-8") if stderr else "",
        )

    def _write(self, service: str, credential: Mapping[str, Any]) -> None:
        payload = json.dumps({"claudeAiOauth": dict(credential)})
        command = [
            "add-generic-password",
            "-U",
            "-a",
            self._account,
            "-s",
            service,
            "-w",
            payload,
        ]
        result = self._run(["security", "-i"], input_text=shlex.join(command) + "\n")
        if result.returncode != 0:
            raise RuntimeError("credential store write failed")

    async def _write_async(self, service: str, credential: Mapping[str, Any]) -> None:
        payload = json.dumps({"claudeAiOauth": dict(credential)})
        command = [
            "add-generic-password",
            "-U",
            "-a",
            self._account,
            "-s",
            service,
            "-w",
            payload,
        ]
        result = await self._run_async(
            ["security", "-i"], input_text=shlex.join(command) + "\n"
        )
        if result.returncode != 0:
            raise RuntimeError("credential store write failed")

    async def _delete_async(self, service: str) -> None:
        """Delete one item and CONFIRM it (INFRA-433 re-critique I1a):
        exit 0 (deleted) or :data:`_SECURITY_ITEM_NOT_FOUND` (already
        gone) is a confirmed delete; anything else raises by class only,
        so a caller keeps the directory that locates the item."""

        result = await self._run_async(
            ["security", "delete-generic-password", "-a", self._account, "-s", service]
        )
        if result.returncode not in (0, _SECURITY_ITEM_NOT_FOUND):
            raise RuntimeError("credential store delete failed")

    def read(self, config_dir: Path) -> dict[str, Any] | None:
        return self._find(self._service(config_dir))

    def read_item(self, config_dir: Path | str | None) -> dict[str, Any] | None:
        """INFRA-602: the WHOLE Keychain item of ``config_dir`` (``None``:
        the default login), decoded. Unlike :meth:`read`, only exit 44
        (errSecItemNotFound) reads as absent (``None``); every other
        failure raises :class:`CredentialItemUnreadable`. A ``str`` is
        hashed verbatim -- the native client names the item after its
        ``CLAUDE_CONFIG_DIR`` string, so a caller that has the raw
        environment value passes it unchanged."""

        service = (
            DEFAULT_LOGIN_SERVICE if config_dir is None else self._service(config_dir)
        )
        result = self._run(self._find_argv(service))
        if result.returncode == _SECURITY_ITEM_NOT_FOUND:
            return None
        if result.returncode != 0:
            raise CredentialItemUnreadable("credential store read failed")
        try:
            value = json.loads(result.stdout)
        except ValueError:
            value = _UNDECODABLE
        # Raised OUTSIDE the ``except``: the decode error (whose ``doc`` is
        # the whole item, tokens included) is never chained as context.
        if value is _UNDECODABLE:
            raise CredentialItemUnreadable("credential store item did not decode")
        if not isinstance(value, dict):
            raise CredentialItemUnreadable("credential store item is not an object")
        return value

    def rewritable(self, config_dir: Path) -> bool:
        """INFRA-602: whether ``config_dir``'s item, as stored, fits one
        :func:`security_add_line` with :data:`SECURITY_REFRESH_HEADROOM`
        to spare -- checked BEFORE a refresh, so a grant is never rotated
        into an item that could not be saved. Raises when the item cannot
        be read (:meth:`read_item`); an absent item is not rewritable."""

        item = self.read_item(config_dir)
        return (
            item is not None
            and security_add_line(
                self._account,
                self._service(config_dir),
                json.dumps(item),
                headroom=SECURITY_REFRESH_HEADROOM,
            )
            is not None
        )

    def replace_oauth(
        self,
        config_dir: Path,
        credential: Mapping[str, Any],
        *,
        expected_refresh_sha256: str,
    ) -> None:
        """INFRA-602: replace ``config_dir``'s ``claudeAiOauth`` in one
        ``security -i`` ``add-generic-password -U`` (stdin, never argv;
        the item as ``-X`` hex, :func:`security_add_line`), keeping the
        item's other keys, and CONFIRM it.

        Refused with a :class:`CredentialReplaceRefused` -- no write run
        -- when the item cannot be read (:class:`CredentialGrantUnreadable`),
        is absent (:class:`CredentialItemAbsent`), when its stored refresh
        grant's sha256 is not ``expected_refresh_sha256``
        (:class:`CredentialGrantChanged`: compare-and-set against a
        concurrent writer), or when the line cannot be sent verbatim
        (:class:`CredentialPayloadNotStdinSafe`). After the write the item
        is read back; a non-zero exit, a failed read-back or an item that
        is not exactly the one written raises
        :class:`CredentialWriteUnconfirmed`."""

        try:
            item = self.read_item(config_dir)
            unreadable = False
        except Exception:  # never the store's text
            item, unreadable = None, True
        if unreadable:
            raise CredentialGrantUnreadable("stored refresh grant unreadable")
        if item is None:
            raise CredentialItemAbsent("credential store item is absent")
        stored = item.get("claudeAiOauth")
        grant = stored.get("refreshToken") if isinstance(stored, dict) else None
        if (
            not isinstance(grant, str)
            or hashlib.sha256(grant.encode("utf-8")).hexdigest()
            != expected_refresh_sha256
        ):
            raise CredentialGrantChanged("stored refresh grant changed")
        written = {**item, "claudeAiOauth": dict(credential)}
        line = security_add_line(
            self._account, self._service(config_dir), json.dumps(written)
        )
        if line is None:
            raise CredentialPayloadNotStdinSafe("payload is not security -i safe")
        result = self._run(["security", "-i"], input_text=line)
        if result.returncode != 0:
            raise CredentialWriteUnconfirmed("credential store write failed")
        try:
            after = self.read_item(config_dir)
        except Exception:  # never the store's text
            after = None
        if after != written:
            raise CredentialWriteUnconfirmed("credential store write not confirmed")

    async def write_access_only(
        self, config_dir: Path, credential: Mapping[str, Any]
    ) -> None:
        access_only = {
            key: value
            for key, value in credential.items()
            if key not in _REFRESH_ONLY_FIELDS
        }
        await self._write_async(self._service(config_dir), access_only)

    async def preserve(self, config_dir: Path, account_key: str) -> None:
        current = await self._find_async(self._service(config_dir))
        if current is None:
            raise RuntimeError("no live credential to preserve")
        existing = await self._find_async(self._preserved_service(account_key))
        if existing is not None:
            if existing != current:
                raise RuntimeError(
                    "a differing preserved credential already exists for "
                    "this account; refusing to overwrite a preserved "
                    "identity"
                )
            return  # already preserved, identical content -- no-op
        await self._write_async(self._preserved_service(account_key), current)

    def read_preserved(self, account_key: str) -> dict[str, Any] | None:
        return self._find(self._preserved_service(account_key))

    async def restore_preserved(self, config_dir: Path, account_key: str) -> None:
        saved = await self._find_async(self._preserved_service(account_key))
        if saved is None:
            raise RuntimeError("no preserved credential to restore")
        await self._write_async(self._service(config_dir), saved)

    async def delete_preserved(self, account_key: str) -> None:
        await self._delete_async(self._preserved_service(account_key))

    async def delete_scratch(self, config_dir: Path) -> None:
        if not is_harness_scratch_dir(config_dir):
            raise RuntimeError(
                "refusing to delete the live credential of a directory that "
                "is not a Harness-owned scratch copy"
            )
        await self._delete_async(self._service(config_dir))


@dataclass(frozen=True, slots=True)
class AuthStatus:
    """Redacted ``claude auth status --json`` fields -- identity fields
    (account email, org, etc.) are never read into this shape, exactly
    like ``profiles.ClaudeProfileProbe.check``'s own discard. Kept as a
    SUPPLEMENTARY signal only (INFRA-370 steering point 3): the
    barrier's primary adoption proof is the seat's own
    ``cachedUsageUtilization`` (see :class:`UsageCachePort`)."""

    logged_in: bool
    auth_method: str | None
    api_provider: str | None
    subscription_type: str | None

    @property
    def healthy(self) -> bool:
        return (
            self.logged_in is True
            and self.auth_method == "claude.ai"
            and self.api_provider == "firstParty"
            and self.subscription_type == "max"
        )


#: What :meth:`AdoptionBarrierPort.bounded_inference` may answer. Never
#: derived from quoted/echoed text -- only from the closed
#: ``seat_capacity.parse_seat_capacity_screen`` classification.
#: ``"probe_unavailable"`` (Sol correction f53b8ff7 packet 2): the
#: barrier holds no exclusive pane-input ownership, so it sent nothing
#: and read nothing -- no pane evidence either way; adoption then rests
#: on the non-probe evidence alone (see ``AccountSwitch._run_barrier``).
AdoptionOutcome = Literal["healthy", "capped", "ambiguous", "probe_unavailable"]


class AdoptionBarrierPort(Protocol):
    """The supplementary, pane-observed half of adoption proof.

    Packet 4e (Sol correction da84180a): the port no longer owns any
    wait. :class:`AccountSwitch` polls with ONE ``cmux_surfaces.
    Deadline`` per switch attempt -- its cache sleeps are
    ``await``ed through that deadline's injectable async sleep, and
    the SAME deadline is passed to :meth:`bounded_inference` so every
    cmux read/send and poll sleep draws down the one end-to-end
    budget. ``cmux_surfaces.CmuxAdoptionBarrier`` still carries a
    legacy ``wait_for_cache`` method; nothing here calls it.
    """

    def auth_status(self, profile_env: Mapping[str, str]) -> AuthStatus:
        """The seat's freshly probed auth status under ``profile_env``.
        Supplementary only -- see :class:`AuthStatus`'s docstring."""
        ...

    async def bounded_inference(
        self, pane_ref: CmuxSurfaceRef, *, deadline: Deadline | None = None
    ) -> AdoptionOutcome:
        """Classify the seat's live pane as healthy/capped/ambiguous,
        drawing every read, send and poll sleep from ``deadline`` when
        one is given."""
        ...


class UsageCachePort(Protocol):
    """Reads the two ``.claude.json`` facts adoption proof is built from
    (INFRA-370 steering point 3, split by packet 4d):

    - :meth:`read_login_account_uuid` -- the profile's AUTHORITATIVE
      account identity, ``oauthAccount.accountUuid``, written by the
      legitimate login (a freshly authorized profile has this and
      nothing else);
    - :meth:`read` -- the running process's own ``cachedUsageUtilization``
      object, ADOPTION evidence: the live process itself rewrites it
      (``accountUuid`` + ``fetchedAtMs``) once it has actually re-read
      and adopted a new credential. Never an identity source: it may
      be absent (fresh profile) or stale (from before a re-login).

    Read-only; never writes ``.claude.json`` (that file's writes are
    owned by ``profiles.ProfileBootstrap``)."""

    def read(self, config_dir: Path) -> Mapping[str, Any] | None: ...

    def read_login_account_uuid(self, config_dir: Path) -> str | None: ...

    def read_login_account(self, config_dir: Path) -> LoginAccount | None:
        """INFRA-388: ``oauthAccount.accountUuid`` together with the
        native client's own ``profileFetchedAt`` stamp, the evidence
        the verified-identity rule compares against a probe start."""
        ...


class ClaudeJsonUsageCache:
    """Production :class:`UsageCachePort`: plain, read-only file I/O
    over ``<config_dir>/.claude.json``'s ``cachedUsageUtilization`` key.

    Schema confirmed live on 2.1.274 (read-only capture, key names
    only, no values): ``cachedUsageUtilization: {accountUuid: str,
    fetchedAtMs: int, utilization: {five_hour: {utilization: int,
    resets_at: str, ...}, seven_day: {utilization: int, resets_at: str,
    ...}, spend: {percent: int, severity: str, enabled: bool, used:
    {amount_minor: int, currency: str, exponent: int}, ...},
    extra_usage: {spend_limit_reached: bool, ...}, limits: list, ...}}``.

    ``accountUuid`` and ``fetchedAtMs`` are this module's DEFINITIVE
    running-process adoption proof (see :meth:`AccountSwitch.
    _run_barrier`): ``accountUuid`` identifies which account the live
    process is CURRENTLY running as, and ``fetchedAtMs`` proves that
    identification is fresh (written by the process itself after it
    re-read the swapped credential), never a value this module invents.

    FOLLOW-ON REQUIREMENT (documented here, not implemented -- no
    capacity POLICY is added by this packet): a future capacity/
    occupancy reader can additionally use, from this same object,
    ``utilization.five_hour.utilization``/``.resets_at``,
    ``utilization.seven_day.utilization``/``.resets_at``,
    ``utilization.spend.percent``/``.severity``/``.enabled``, and
    ``utilization.extra_usage.spend_limit_reached`` -- the live
    process's own observed capacity signals, as an alternative or a
    supplement to today's provider.limit-terminal-text-derived
    ``profile_capacity_observations`` rows.
    """

    @staticmethod
    def _document(config_dir: Path) -> dict[str, Any] | None:
        path = config_dir / ".claude.json"
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            return None
        try:
            document = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return document if isinstance(document, dict) else None

    def read(self, config_dir: Path) -> Mapping[str, Any] | None:
        document = self._document(config_dir)
        if document is None:
            return None
        value = document.get("cachedUsageUtilization")
        return value if isinstance(value, dict) else None

    def read_login_account_uuid(self, config_dir: Path) -> str | None:
        """``oauthAccount.accountUuid`` -- the login artifact's own
        account identity (packet 4d), or ``None`` when the profile has
        no login artifact. Held transiently; only its fingerprint is
        ever journaled."""

        document = self._document(config_dir)
        if document is None:
            return None
        account = document.get("oauthAccount")
        if not isinstance(account, dict):
            return None
        value = account.get("accountUuid")
        return value if isinstance(value, str) and value else None

    def read_login_identity(
        self, config_dir: Path
    ) -> tuple[str | None, str | None] | None:
        """INFRA-608: ``(oauthAccount.emailAddress, oauthAccount.accountUuid)``
        from ONE read of the document, so a second ``/login`` landing
        between two reads can never pair one login's e-mail with another's
        account. ``None`` when the document is unreadable; either value is
        ``None`` when absent or not a non-empty string."""

        document = self._document(config_dir)
        if document is None:
            return None
        account = document.get("oauthAccount")
        if not isinstance(account, dict):
            return (None, None)
        email = account.get("emailAddress")
        uuid = account.get("accountUuid")
        return (
            email if isinstance(email, str) and email else None,
            uuid if isinstance(uuid, str) and uuid else None,
        )

    def read_login_account(self, config_dir: Path) -> LoginAccount | None:
        """``oauthAccount.accountUuid`` plus its ``profileFetchedAt``
        stamp (INFRA-388 B2). The stamp is the ONLY freshness evidence
        accepted: the native client writes it when it (re)fetches the
        account profile under this ``CLAUDE_CONFIG_DIR``; a missing or
        unparseable stamp reads as ``fetched_at=None`` (unverified)."""

        document = self._document(config_dir)
        if document is None:
            return None
        account = document.get("oauthAccount")
        if not isinstance(account, dict):
            return None
        value = account.get("accountUuid")
        if not isinstance(value, str) or not value:
            return None
        return LoginAccount(
            account_uuid=value,
            fetched_at=_timestamp_datetime(account.get("profileFetchedAt")),
        )


#: INFRA-510: the seat's live usage read -- the native ``/usage`` command,
#: exactly the read the operator usage census runs, exec'd directly
#: (a list, never a shell string) under the seat's own config dir. The
#: client answers it by fetching the account's meters with the store's
#: current credential and rewrites the directory's
#: ``cachedUsageUtilization``; its printed text is discarded.
SEAT_USAGE_READ_ARGV: tuple[str, ...] = ("claude", "-p", "/usage")
DEFAULT_SEAT_USAGE_READ_TIMEOUT_SECONDS = 60.0


class SeatUsageReadPort(Protocol):
    """INFRA-510: refresh the seat directory's own usage meters by one
    native usage read under ``profile_env`` (``CLAUDE_CONFIG_DIR`` = the
    SEAT directory, never a canonical store -- INFRA-434 S1). Reports
    only whether the read completed; nothing it prints travels."""

    def refresh(
        self, profile_env: Mapping[str, str], *, timeout_seconds: float
    ) -> bool: ...


class ClaudeUsageRead:
    """Production :class:`SeatUsageReadPort`: :data:`SEAT_USAGE_READ_ARGV`
    under :func:`identity_turn_environment`, bounded by
    ``timeout_seconds``, output captured and dropped. ``/usage`` is a
    local command (no model turn). The seat store it runs against holds
    the switch's access-only mirror, which carries no refresh grant, so
    the client can never rotate or rewrite a credential through it."""

    def __init__(
        self,
        *,
        timeout_seconds: float = DEFAULT_SEAT_USAGE_READ_TIMEOUT_SECONDS,
        run: Callable[..., Any] | None = None,
    ) -> None:
        self._timeout_seconds = timeout_seconds
        self._run = run or subprocess.run

    def refresh(
        self, profile_env: Mapping[str, str], *, timeout_seconds: float
    ) -> bool:
        """``timeout_seconds`` is the caller's remaining budget: the child
        is killed at ``min(own bound, remaining budget)``, so it never
        outlives the attempt that started it."""

        timeout = min(self._timeout_seconds, timeout_seconds)
        if timeout <= 0:
            return False
        try:
            result = self._run(
                list(SEAT_USAGE_READ_ARGV),
                env=identity_turn_environment(profile_env),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return getattr(result, "returncode", 1) == 0


#: INFRA-535 A1: how far past ``store_adopted`` a model request must have
#: STARTED before it proves the running process read the destination
#: mirror. The native client re-reads its credential store on every
#: request through an in-process cache that lives 30 s (client bundles
#: 2.1.281 and 2.1.282), so this margin sits just above that window.
RUNNING_PROCESS_ADOPTION_MARGIN = timedelta(seconds=DEFAULT_ADOPTION_CACHE_TTL_SECONDS)

#: The transcript tail read per file. Only requests newer than the switch
#: can prove anything, and those sit at the end of the transcript.
_TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024

_SESSION_ID_SHAPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,127}")

#: INFRA-535 critique item 1: the client versions whose credential-read
#: behaviour :data:`RUNNING_PROCESS_ADOPTION_MARGIN` was derived from.
#: The transcript proof assumes the client re-reads its credential store
#: on every request through a cache of at most 30 s. That was read from
#: each admitted bundle (correction 0aff0246 packet 1: 2.1.281, which
#: the live seats max-a/b/c/e run, holds the same 30000 ms keychain
#: read cache as 2.1.282; see docs/infra-535-candidate-notes.md).
#: INFRA-587: 2.1.283's bundle was read the same way: its keychain
#: ``read()`` returns the cached value while ``Date.now()-cachedAt`` is
#: under 30000 ms and backs off 1000 ms after a failed read, the same
#: pair as 2.1.282 (see docs/infra-587-grant.md). A turn from any other
#: (or an unrecorded) version proves nothing until its bundle is
#: checked and the version added here.
TRANSCRIPT_PROOF_CLIENT_VERSIONS: frozenset[str] = frozenset(
    {"2.1.281", "2.1.282", "2.1.283"}
)

#: Only a plain dotted version string from a transcript entry is kept;
#: anything else is treated as unrecorded (never journaled verbatim).
_CLIENT_VERSION_SHAPE = re.compile(r"[0-9]{1,4}(?:\.[0-9]{1,6}){1,3}")


def _client_version(entry: Mapping[str, Any]) -> str | None:
    value = entry.get("version")
    if isinstance(value, str) and _CLIENT_VERSION_SHAPE.fullmatch(value):
        return value
    return None


def _known_good_client_version(versions: Sequence[str | None]) -> str | None:
    """The newest-recorded qualifying response's client version that is
    in :data:`TRANSCRIPT_PROOF_CLIENT_VERSIONS`, else ``None`` (the
    transcript proves nothing)."""

    for version in reversed(versions):
        if version in TRANSCRIPT_PROOF_CLIENT_VERSIONS:
            return version
    return None


def _client_versions_summary(versions: Sequence[str | None]) -> list[str]:
    return sorted({"unrecorded" if v is None else v for v in versions})


class SessionTranscriptPort(Protocol):
    """INFRA-535 A1: reads the seat session's own transcript under the
    seat's config dir. Returns one item per model response in session
    ``session_id`` that succeeded on a request started strictly after
    ``after``: the client version that entry records (``None`` when it
    records none). It needs no pane input or pane ownership."""

    def turn_client_versions_after(
        self, config_dir: Path, session_id: str, after: datetime
    ) -> tuple[str | None, ...]: ...


class ClaudeSessionTranscripts:
    """Production :class:`SessionTranscriptPort`: read-only, bounded tail
    reads of ``<config_dir>/projects/*/<session_id>.jsonl`` and that
    session's ``<session_id>/subagents/*.jsonl`` (the children run in
    the same process, with the same credential).

    A response counts only when all of these hold:

    - it is an ``assistant`` entry of this ``sessionId``;
    - it is not an API error and not a client-synthesized message;
    - its parent entry is the ``user`` entry (a prompt or a tool result)
      that triggered the request, and that parent's timestamp is later
      than ``after``. The client records the parent before it sends the
      request, so the request itself started after ``after``. A long
      streamed response that began earlier never counts.

    Nothing from the transcript leaves this method except, per counted
    response, its entry's client ``version`` (a plain dotted version
    string, else ``None``)."""

    def turns_started_after(
        self, config_dir: Path, session_id: str, after: datetime
    ) -> int:
        return len(self.turn_client_versions_after(config_dir, session_id, after))

    def turn_client_versions_after(
        self, config_dir: Path, session_id: str, after: datetime
    ) -> tuple[str | None, ...]:
        if not _SESSION_ID_SHAPE.fullmatch(session_id):
            return ()
        projects = Path(config_dir) / "projects"
        paths = [
            *projects.glob(f"*/{session_id}.jsonl"),
            *projects.glob(f"*/{session_id}/subagents/*.jsonl"),
        ]
        versions: list[str | None] = []
        for path in sorted(set(paths)):
            versions.extend(self._versions(path, session_id, after))
        return tuple(versions)

    @staticmethod
    def _versions(
        path: Path, session_id: str, after: datetime
    ) -> list[str | None]:
        try:
            with path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                start = max(0, size - _TRANSCRIPT_TAIL_BYTES)
                handle.seek(start)
                raw = handle.read()
        except OSError:
            return []
        lines = raw.decode("utf-8", errors="replace").splitlines()
        if start > 0 and lines:
            lines = lines[1:]  # the first line may be cut mid-record
        entries: dict[str, dict[str, Any]] = {}
        ordered: list[dict[str, Any]] = []
        for line in lines:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            uuid = entry.get("uuid")
            if isinstance(uuid, str):
                entries[uuid] = entry
            ordered.append(entry)
        versions: list[str | None] = []
        for entry in ordered:
            if entry.get("type") != "assistant":
                continue
            if entry.get("sessionId") != session_id:
                continue
            if entry.get("isApiErrorMessage"):
                continue
            message = entry.get("message")
            if not isinstance(message, dict):
                continue
            if message.get("model") in (None, "", "<synthetic>"):
                continue
            parent_uuid = entry.get("parentUuid")
            parent = entries.get(parent_uuid) if isinstance(parent_uuid, str) else None
            if parent is None or parent.get("type") != "user":
                continue
            started = _timestamp_datetime(parent.get("timestamp"))
            if started is not None and started > after:
                versions.append(_client_version(entry))
        return versions


def _completion_detail(events: list[EventRecord]) -> str:
    """The completed outcome's operator-facing text. A store-level meter
    proof (INFRA-510) says so plainly: the seat STORE bills the
    destination; the running session adopts it on its next credential
    read, and ``/status`` keeps showing the seat's original login."""

    adopted = next(
        (e for e in reversed(events) if e.event_type == "account_switch.adopted"),
        None,
    )
    completed = next(
        (e for e in reversed(events) if e.event_type == "account_switch.completed"),
        None,
    )
    if completed is not None and completed.payload.get("settled_by") == "manual_login":
        return (
            "account switch completed by an out-of-band login: the seat's "
            "store holds a verified login of the destination account, which "
            "was kept as found (nothing restored, no mirror written); the "
            "seat alias is rebound to it"
        )
    if adopted is not None and adopted.payload.get("adoption_scope") == "seat_store":
        return (
            "account switch completed: the seat's credential store is proven "
            "to bill the destination account (its own usage read); the "
            "running session adopts it on its next credential read or "
            "restart -- /status keeps showing the seat's original login email"
        )
    return "account switch completed"


def _account_uuid(usage: Mapping[str, Any] | None) -> str | None:
    if usage is None:
        return None
    value = usage.get("accountUuid")
    return value if isinstance(value, str) and value else None


def _fetched_at_ms(usage: Mapping[str, Any] | None) -> float | None:
    if usage is None:
        return None
    value = usage.get("fetchedAtMs")
    if isinstance(value, int | float):
        return float(value)
    return None


def _usage_reflects_destination(
    current: Mapping[str, Any] | None,
    destination: Mapping[str, Any] | None,
    pre_switch: Mapping[str, Any] | None,
) -> bool:
    """SUPPLEMENTARY evidence only (steering point 2 demoted this from
    the definitive proof to a secondary signal): True when the seat's
    CURRENT cached usage looks like the destination account's own and
    differs from what the seat showed BEFORE the switch. Schema-
    agnostic (opaque dict comparison) -- never gates barrier success on
    its own; see ``accountUuid``/``fetchedAtMs`` in
    :meth:`AccountSwitch._run_barrier` for the definitive check."""

    if current is None:
        return False
    if current == pre_switch:
        return False  # unchanged since before the switch -- still stale
    if destination is None:
        # No baseline to compare against: a changed-from-pre-switch
        # reading is the best available evidence.
        return True
    return current == destination


# --------------------------------------------------------------------------
# INFRA-510: the all-models meters (destination admission + adoption proof)
# --------------------------------------------------------------------------

#: The two meters the operator usage census reads ("Current session" and
#: "Current week (all models)"), as the native client caches them in
#: ``cachedUsageUtilization.utilization``. The fleet runs on Opus, so
#: these -- never the Fable-scoped weekly limit -- decide whether a
#: destination account has room.
ALL_MODELS_METERS: tuple[tuple[str, str], ...] = (
    ("seven_day", "all-models weekly"),
    ("five_hour", "session"),
)

#: How far apart two weekly reset instants may be and still name the same
#: account's week. Each account's weekly window resets at its own
#: instant (live 2026-09-23: max-a Sep 26 21:59Z, max-c Sep 28), so a
#: seat whose post-switch meters reset at the destination's instant --
#: and not at the source's -- is running the destination's account.
WEEKLY_RESET_MATCH_TOLERANCE = timedelta(seconds=60)


def _meter(
    usage: Mapping[str, Any] | None, key: str
) -> tuple[float | None, datetime | None]:
    """``(utilization percent, resets_at)`` of one ``cachedUsageUtilization``
    window, each ``None`` when absent or malformed."""

    if usage is None:
        return None, None
    utilization = usage.get("utilization")
    window = utilization.get(key) if isinstance(utilization, Mapping) else None
    if not isinstance(window, Mapping):
        return None, None
    value = window.get("utilization")
    percent = (
        float(value)
        if isinstance(value, int | float) and not isinstance(value, bool)
        else None
    )
    return percent, _timestamp_datetime(window.get("resets_at"))


def exhausted_meter(
    usage: Mapping[str, Any] | None, now: datetime
) -> tuple[str, datetime | None] | None:
    """The first all-models meter of ``usage`` that is exhausted at
    ``now`` -- ``(label, resets_at)`` -- or ``None``. A meter at 100% or
    more is exhausted until its own reset; with no readable reset it
    stays exhausted until a newer read supersedes it. A meter with no
    reading is not a refusal (INFRA-510: refuse only on exhaustion)."""

    for key, label in ALL_MODELS_METERS:
        percent, resets_at = _meter(usage, key)
        if percent is None or percent < 100:
            continue
        if resets_at is None or resets_at > now:
            return label, resets_at
    return None


def weekly_reset(usage: Mapping[str, Any] | None) -> datetime | None:
    """The all-models weekly window's reset instant of ``usage``."""

    return _meter(usage, "seven_day")[1]


def _same_week(left: datetime | None, right: datetime | None) -> bool:
    return (
        left is not None
        and right is not None
        and abs(left - right) <= WEEKLY_RESET_MATCH_TOLERANCE
    )


def usage_shows_destination(
    current: Mapping[str, Any] | None,
    destination: Mapping[str, Any] | None,
    *,
    source_reset: datetime | None,
    adopted_at_ms: float,
) -> bool:
    """INFRA-510 adoption proof from the seat's own live meters.

    True when the seat's ``cachedUsageUtilization`` was fetched AFTER the
    mirror was adopted and its all-models weekly window resets at the
    destination account's instant (``destination``: the destination
    account's newest attributed read) and NOT at the source account's
    (``source_reset``, journaled on ``destination_verified`` before the
    credential write). An unknown source reset, or one that coincides
    with the destination's, cannot tell the two accounts apart: nothing
    is proven.

    Not the cache's ``accountUuid``: the native client stamps that from
    the directory's ``oauthAccount`` (the seat's original login, which a
    switch never rewrites), so after a switch it keeps naming the
    source account even though the meters are the destination's."""

    if source_reset is None:
        return False
    fetched_at = _fetched_at_ms(current)
    if fetched_at is None or fetched_at <= adopted_at_ms:
        return False
    destination_reset = weekly_reset(destination)
    if not _same_week(weekly_reset(current), destination_reset):
        return False
    return not _same_week(source_reset, destination_reset)


#: The one ``lead_rotation``-owned primitive ``bind`` uses to clear a
#: completed switch's rotation-queue row -- never a raw ``DELETE``
#: outside that module (see the module docstring). A plain callable so
#: ``lead_rotation.remove_cell_from_queue_in`` itself satisfies it with
#: no adapter.
RotationQueuePort = Callable[[Any, str], None]


# --------------------------------------------------------------------------
# Identity proof (phase 1: prove) -- pure reads, zero writes on refusal.
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _SeatRows:
    """The four durable rows one seat's linkage is read from, in one
    consistent read (all on the caller's executor -- inside its own
    transaction when the caller holds one)."""

    cell: Any
    worker: Any
    lead: Any
    lease: Any


#: INFRA-537: the cell-id namespace of Reviewer seats, duplicated (not
#: imported -- this module is a leaf) from
#: ``reviewer_seats.REVIEWER_SEAT_CELL_PREFIX``; a test pins the two
#: equal. No ``project_cells`` row ever carries such an id.
_REVIEWER_SEAT_CELL_PREFIX = "reviewer-seat:"


def _reviewer_seat_cell_view(worker_row: Any, cell_id: str) -> dict[str, str]:
    """INFRA-537: the ``project_cells``-shaped view of a Reviewer seat,
    which by design has no cell row (``reviewer_seats``' docstring).

    Its identity is the deterministic cell id
    (``reviewer-seat:<project_key>``) and its ACTIVE ``worker_bindings``
    row -- the one durable fact every Reviewer-seat path already keys
    on. The view's session and profile ARE that row's, so the cell
    checks in :func:`_prove_seat` / :func:`prove_seat_linkage_in`
    reduce to the worker-binding checks, and every other linkage column
    (lead pane binding, lease) is proven exactly as for a Builder. A
    seat with an active binding is ``active``: it has no
    ``handoff_required`` state, so ``bind`` never writes a cell row."""

    return {
        "project_key": cell_id[len(_REVIEWER_SEAT_CELL_PREFIX) :],
        "state": "active",
        "profile_alias": str(worker_row["profile_alias"]),
        "session_id": str(worker_row["session_id"]),
        "lane_role": "review",
    }


def _read_seat_rows(executor: Any, cell_id: str) -> _SeatRows:
    cell_row = executor.execute(
        "SELECT project_key, state, profile_alias, session_id, lane_role "
        "FROM project_cells WHERE cell_id = ?",
        (cell_id,),
    ).fetchone()
    worker_row = executor.execute(
        "SELECT binding_id, generation, session_id, profile_alias, "
        "cmux_surface_uuid FROM worker_bindings "
        "WHERE cell_id = ? AND state = 'active'",
        (cell_id,),
    ).fetchone()
    if cell_row is None and cell_id.startswith(_REVIEWER_SEAT_CELL_PREFIX):
        if worker_row is None:
            raise AccountSwitchRefused(
                "identity_mismatch",
                f"reviewer seat {cell_id!r} has no active worker binding",
            )
        cell_row = _reviewer_seat_cell_view(worker_row, cell_id)
    if cell_row is None:
        raise AccountSwitchRefused(
            "identity_mismatch", f"no project cell {cell_id!r} exists"
        )
    lead_row = executor.execute(
        "SELECT binding_id, session_id, profile_alias, workspace_uuid, "
        "surface_uuid, generation, project_key, lane_role "
        "FROM cmux_surface_bindings "
        "WHERE role = 'lead' AND cell_id = ? AND state = 'active'",
        (cell_id,),
    ).fetchone()
    lease_row = executor.execute(
        "SELECT project_key, lane_role, state, acquired_at FROM profile_leases "
        "WHERE profile_alias = ?",
        (str(cell_row["profile_alias"] or ""),),
    ).fetchone()
    return _SeatRows(cell=cell_row, worker=worker_row, lead=lead_row, lease=lease_row)


def _linkage_from_rows(cell_id: str, rows: _SeatRows) -> SeatLinkage:
    surface = rows.worker["cmux_surface_uuid"]
    return SeatLinkage(
        cell_id=cell_id,
        session_id=str(rows.cell["session_id"]),
        profile_alias=str(rows.cell["profile_alias"]),
        project_key=str(rows.cell["project_key"]),
        lane_role=str(rows.cell["lane_role"]),
        lease_project_key=str(rows.lease["project_key"]),
        lease_lane_role=str(rows.lease["lane_role"]),
        lease_state=str(rows.lease["state"]),
        lease_acquired_at=str(rows.lease["acquired_at"]),
        worker_binding_id=str(rows.worker["binding_id"]),
        worker_generation=int(rows.worker["generation"]),
        worker_cmux_surface_uuid=None if surface is None else str(surface),
        cmux_binding_id=str(rows.lead["binding_id"]),
        cmux_generation=int(rows.lead["generation"]),
        cmux_project_key=str(rows.lead["project_key"]),
        cmux_lane_role=str(rows.lead["lane_role"]),
        workspace_uuid=str(rows.lead["workspace_uuid"]),
        surface_uuid=str(rows.lead["surface_uuid"]),
    )


def _prove_seat(
    executor: Any,
    *,
    cell_id: str,
    session_id: str,
    worker_generation: int,
    source_alias: str,
) -> SeatLinkage:
    """The INITIAL seat proof (``execute``, before ``begin``): fresh
    against ``project_cells``, the active ``worker_bindings`` row, the
    active lead ``cmux_surface_bindings`` row, and ``profile_leases``.
    Zero writes; raises :class:`AccountSwitchRefused`
    (``identity_mismatch`` or ``stale_generation``) on any mismatch with
    the REQUESTED identity, and returns the exact :class:`SeatLinkage`
    every later transition re-proves through
    :func:`prove_seat_linkage_in`."""

    rows = _read_seat_rows(executor, cell_id)
    cell_row = rows.cell
    if (
        str(cell_row["session_id"]) != session_id
        or str(cell_row["profile_alias"]) != source_alias
    ):
        raise AccountSwitchRefused(
            "identity_mismatch",
            f"cell {cell_id!r}'s durable session/profile no longer match "
            "the requested switch identity",
        )
    if str(cell_row["state"]) not in _SWITCHABLE_CELL_STATES:
        raise AccountSwitchRefused(
            "identity_mismatch",
            f"cell {cell_id!r} is {cell_row['state']!r}; an account switch "
            "is only accepted for an active or handoff_required seat",
        )
    worker_row = rows.worker
    if worker_row is None:
        raise AccountSwitchRefused(
            "identity_mismatch", f"cell {cell_id!r} has no active worker binding"
        )
    if (
        str(worker_row["session_id"]) != session_id
        or str(worker_row["profile_alias"]) != source_alias
    ):
        raise AccountSwitchRefused(
            "identity_mismatch",
            f"cell {cell_id!r}'s active worker binding no longer matches "
            "the requested switch identity",
        )
    if int(worker_row["generation"]) != worker_generation:
        raise AccountSwitchRefused(
            "stale_generation",
            f"cell {cell_id!r}'s worker generation is "
            f"{worker_row['generation']}, not the requested {worker_generation}",
        )
    lead_row = rows.lead
    if lead_row is None:
        raise AccountSwitchRefused(
            "identity_mismatch", f"cell {cell_id!r} has no active lead pane binding"
        )
    if (
        str(lead_row["session_id"]) != session_id
        or str(lead_row["profile_alias"]) != source_alias
    ):
        raise AccountSwitchRefused(
            "identity_mismatch",
            f"cell {cell_id!r}'s active lead pane binding no longer matches "
            "the requested switch identity",
        )
    lease_row = rows.lease
    if lease_row is None or str(lease_row["project_key"]) != str(
        cell_row["project_key"]
    ):
        raise AccountSwitchRefused(
            "identity_mismatch",
            f"profile {source_alias!r} is not leased to cell {cell_id!r}'s project",
        )
    return _linkage_from_rows(cell_id, rows)


#: The :class:`SeatLinkage` fields compared exactly, in report order,
#: AFTER the session/profile/generation checks that keep their historical
#: ``identity_mismatch``/``stale_generation`` reasons; any drift here is
#: ``stale_identity``.
_LINKAGE_EXACT_FIELDS = (
    "project_key",
    "lane_role",
    "lease_project_key",
    "lease_lane_role",
    "lease_state",
    "lease_acquired_at",
    "worker_binding_id",
    "worker_cmux_surface_uuid",
    "cmux_binding_id",
    "cmux_generation",
    "cmux_project_key",
    "cmux_lane_role",
    "workspace_uuid",
    "surface_uuid",
)


def prove_seat_linkage_in(
    connection: Any,
    expected: SeatLinkage,
    *,
    state_reason: str = "identity_mismatch",
) -> str:
    """THE one exact seat-linkage proof (Sol correction da84180a packet
    2), shared by ``_begin``, ``resume``/every phase write, ``_bind``,
    ``abandon``, ``refresh_mirror`` and available to the activation
    guards: re-read the seat's four durable rows on ``connection`` (the
    caller's own ``BEGIN IMMEDIATE`` when it holds one) and compare them
    field by field with ``expected``. Zero writes. Returns the cell's
    current state (one of :data:`_SWITCHABLE_CELL_STATES`).

    Reasons: a missing row, or a cell/worker/cmux session or profile
    that no longer matches -> ``identity_mismatch``; a cell state
    outside the switchable set -> ``state_reason`` (``bind`` passes
    ``cell_state_changed``); a worker generation drift ->
    ``stale_generation``; ANY other field (lease identity/lane, worker->
    cmux binding, cmux binding/generation/project/lane/surface, cell
    project/lane) -> ``stale_identity`` naming the field.
    """

    cell_id = expected.cell_id
    rows = _read_seat_rows(connection, cell_id)
    cell_row = rows.cell
    if (
        str(cell_row["session_id"]) != expected.session_id
        or str(cell_row["profile_alias"]) != expected.profile_alias
    ):
        raise AccountSwitchRefused(
            "identity_mismatch",
            f"cell {cell_id!r}'s durable session/profile no longer match "
            "this switch's identity; nothing was written",
        )
    current_state = str(cell_row["state"])
    if current_state not in _SWITCHABLE_CELL_STATES:
        raise AccountSwitchRefused(
            state_reason,
            f"cell {cell_id!r} is {current_state!r}, no longer active or "
            "handoff_required; nothing was written",
        )
    if rows.worker is None:
        raise AccountSwitchRefused(
            "identity_mismatch", f"cell {cell_id!r} has no active worker binding"
        )
    if (
        str(rows.worker["session_id"]) != expected.session_id
        or str(rows.worker["profile_alias"]) != expected.profile_alias
    ):
        raise AccountSwitchRefused(
            "identity_mismatch",
            f"cell {cell_id!r}'s active worker binding no longer matches "
            "this switch's identity; nothing was written",
        )
    if int(rows.worker["generation"]) != expected.worker_generation:
        raise AccountSwitchRefused(
            "stale_generation",
            f"cell {cell_id!r}'s worker generation is "
            f"{rows.worker['generation']}, not this switch's "
            f"{expected.worker_generation}; nothing was written",
        )
    if rows.lead is None:
        raise AccountSwitchRefused(
            "identity_mismatch", f"cell {cell_id!r} has no active lead pane binding"
        )
    if (
        str(rows.lead["session_id"]) != expected.session_id
        or str(rows.lead["profile_alias"]) != expected.profile_alias
    ):
        raise AccountSwitchRefused(
            "identity_mismatch",
            f"cell {cell_id!r}'s active lead pane binding no longer matches "
            "this switch's identity; nothing was written",
        )
    if rows.lease is None:
        raise AccountSwitchRefused(
            "identity_mismatch",
            f"profile {expected.profile_alias!r} holds no lease any more; "
            "nothing was written",
        )
    current = _linkage_from_rows(cell_id, rows)
    for field in _LINKAGE_EXACT_FIELDS:
        if getattr(current, field) != getattr(expected, field):
            raise AccountSwitchRefused(
                "stale_identity",
                f"cell {cell_id!r}'s durable seat linkage changed: {field} is "
                f"now {getattr(current, field)!r}, this switch was begun "
                f"against {getattr(expected, field)!r}; nothing was written",
            )
    return current_state


def _rotation_owner_in(connection: Any, cell_id: str) -> str | None:
    """Self-contained mirror of ``lead_rotation.live_rotation_owner_in``
    (duplicated, not imported -- see the module docstring): the cell_id
    that owns the host-wide rotation claim/recovery slot right now, or
    ``None``. A cell merely PARKED in ``rotation_queue`` with no open
    ownership event never owns anything."""

    row = connection.execute(
        "SELECT cell_id, handoff_id FROM rotation_queue WHERE cell_id = ?",
        (cell_id,),
    ).fetchone()
    if row is None or row["handoff_id"] is None:
        return None
    handoff_id = str(row["handoff_id"])
    owner = connection.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type IN ('lead_rotation.attempt', 'lead_rotation.takeover') "
        "AND aggregate_id = ? AND NOT EXISTS ("
        "SELECT 1 FROM events AS closed "
        "WHERE closed.event_type IN "
        "('lead_rotation.completed', 'lead_rotation.abandoned') "
        "AND closed.aggregate_id = ? AND closed.sequence > events.sequence) "
        "ORDER BY sequence DESC LIMIT 1",
        (handoff_id, handoff_id),
    ).fetchone()
    if owner is None:
        return None
    return cell_id


def _store_currently_adopted(events: list[EventRecord]) -> bool:
    """True when the newest of ``store_adopted``/``rolled_back`` among
    ``events`` is a ``store_adopted`` -- i.e. adoption is durably in
    effect right now. ``events`` is sequence-ordered, so a reverse scan
    finds whichever of the two happened LAST."""

    for event in reversed(events):
        if event.event_type == "account_switch.store_adopted":
            return True
        if event.event_type == "account_switch.rolled_back":
            return False
    return False


def _pending_adopt_intent(events: list[EventRecord]) -> EventRecord | None:
    """Security-critique fix (defect 3): the newest
    ``account_switch.store_adopt_intended`` with no LATER
    ``store_adopted`` or ``rolled_back`` -- i.e. a crash-interrupted
    external credential write still needing resolution. ``None`` when
    there is no such pending intent (either none was ever journaled, or
    whichever WAS journaled has already been resolved one way or the
    other)."""

    for event in reversed(events):
        if event.event_type in (
            "account_switch.store_adopted",
            "account_switch.rolled_back",
            _SUPERSEDED_BY_LOGIN,
        ):
            return None
        if event.event_type == "account_switch.store_adopt_intended":
            return event
    return None


def _pending_rollback(events: list[EventRecord]) -> EventRecord | None:
    """Packet 3b: the newest ``account_switch.rollback_intended`` with no
    LATER ``rolled_back`` receipt -- a restore that was never attempted,
    crashed after the external restore, or journaled
    ``rollback_restore_failed``. ``None`` once the verified receipt
    exists, or when nothing was intended since the newest adoption.
    While one is pending the switch never adopts again, refreshes,
    binds or closes; ``resume``/``abandon`` reconcile the LIVE store."""

    for event in reversed(events):
        if event.event_type in (
            "account_switch.rolled_back",
            "account_switch.store_adopted",
            _SUPERSEDED_BY_LOGIN,
        ):
            return None
        if event.event_type == "account_switch.rollback_intended":
            return event
    return None


def _pending_mirror_refresh_intent(events: list[EventRecord]) -> EventRecord | None:
    """Sol correction f53b8ff7 packet 3: the newest
    ``account_switch.mirror_refresh_intended`` with no LATER
    ``mirror_refreshed`` receipt (and no later ``rolled_back``, which
    moots any refresh). ``None`` once the receipt exists or nothing was
    intended. While one is pending the live seat store is reconciled
    against it (``AccountSwitch._reconcile_mirror_refresh``) before any
    later transition."""

    for event in reversed(events):
        if event.event_type in (
            "account_switch.mirror_refreshed",
            _MIRROR_RESTORED,
            "account_switch.rolled_back",
            _SUPERSEDED_BY_LOGIN,
        ):
            return None
        if event.event_type == "account_switch.mirror_refresh_intended":
            return event
    return None


#: INFRA-413 correction 1d541f3b packet 2: the documented hand-back of a
#: switched seat (``seat-store reseed --alias X --replace-login``, and
#: any other seed write over a seat a completed switch bound) journals
#: this, and it TERMINATES that binding for every reader that asks "which
#: completed switch owns this seat's mirror" (:func:`_latest_bound_event_
#: for_seat`, and through it :func:`_latest_bound_for_seat`,
#: :meth:`AccountSwitch._mirror_owner_for` and INFRA-406's own seed
#: ownership rule). It is a fact about that switch, so it is journaled on
#: the switch's own aggregate -- never a terminal event, never a phase.
#: Payload: the seat alias, the superseded ``account_switch.bound``
#: event id, and the ``seat_store.seeded`` event that replaced the
#: mirror. No new table and no new column.
#:
#: Was: ``--replace-login`` reseeded the seat with its own login while
#: the newest ``bound`` row still named the destination, so every later
#: switch away from that seat refused ``source_account_changed`` -- and
#: the hand-back the operations table sanctions was the only path into
#: that dead end.
HANDED_BACK_EVENT = "account_switch.handed_back"


def _latest_bound_event_for_seat(
    executor: Any, seat_alias: str
) -> tuple[str, dict[str, Any], str] | None:
    """``(switch_id, payload, event_id)`` of the newest
    ``account_switch.bound`` whose ``seat_alias`` is ``seat_alias`` -- the
    switch that currently OWNS the seat's access-only mirror (its
    ``refresh_mirror`` is what slice C's renewal drives), and the durable
    record of which account (``account_fingerprint``) and which
    destination (``destination_kind`` / ``destination_alias``) that mirror
    came from (packet 3c). ``None`` when the seat never completed a
    switch -- or when the binding was HANDED BACK since
    (:data:`HANDED_BACK_EVENT`, correction 1d541f3b packet 2): the newest
    of the two event kinds wins, so a hand-back ends the binding for
    every reader of this lookup and a later switch re-binds the seat by
    journaling a newer ``bound`` row."""

    row = executor.execute(
        "SELECT event_id, event_type, aggregate_id, payload_json FROM events "
        "WHERE event_type IN (?, ?) "
        "AND json_extract(payload_json, '$.seat_alias') = ? "
        "ORDER BY sequence DESC LIMIT 1",
        ("account_switch.bound", HANDED_BACK_EVENT, seat_alias),
    ).fetchone()
    if row is None or str(row["event_type"]) == HANDED_BACK_EVENT:
        return None
    payload = json.loads(str(row["payload_json"]))
    if not isinstance(payload, dict):
        return None
    return str(row["aggregate_id"]), payload, str(row["event_id"])


def _latest_bound_for_seat(executor: Any, seat_alias: str) -> dict[str, Any] | None:
    """The payload half of :func:`_latest_bound_event_for_seat`."""

    found = _latest_bound_event_for_seat(executor, seat_alias)
    return None if found is None else found[1]


def hand_back_event_for_seat(
    executor: Any,
    seat_alias: str,
    *,
    account_alias: str,
    seed_event_id: str | None,
    now: datetime,
) -> EventInput | None:
    """The :data:`HANDED_BACK_EVENT` that ends the binding a completed
    switch holds on ``seat_alias``, or ``None`` when nothing binds it
    (never bound, or already handed back -- so appending this is
    idempotent).

    INFRA-406's seed composes it when it writes ``account_alias``'s own
    mirror over a seat a completed switch bound -- the documented
    hand-back, ``seat-store reseed --alias X --replace-login``. The seed
    OWNS the store again from that write on, so the binding that named
    the seat's previous account must not outlive it: it is what
    ``_verify_destination`` reads to decide where the seat's complete
    credential lives, what ``_mirror_owner_for`` reads to decide who owns
    the mirror, and what the seed's own ownership rule reads to decide
    whether it may write at all.

    This module owns the event's shape; ``seat_store`` appends it inside
    the same transaction as the ``seat_store.seeded`` it belongs to (the
    import direction is one-way: ``seat_store`` imports this module)."""

    found = _latest_bound_event_for_seat(executor, seat_alias)
    if found is None:
        return None
    switch_id, bound, bound_event_id = found
    return EventInput(
        event_type=HANDED_BACK_EVENT,
        aggregate_type="account_switch",
        aggregate_id=switch_id,
        occurred_at=now.isoformat(),
        payload={
            "seat_alias": seat_alias,
            # The account whose stored login the seat mirrors again.
            "account_alias": account_alias,
            "destination_alias": bound.get("destination_alias"),
            "destination_kind": str(bound.get("destination_kind") or "seat"),
            "superseded_bound_event_id": bound_event_id,
            "seed_event_id": seed_event_id,
            "reason": "seat_store_reseeded",
        },
    )


#: INFRA-466: the ONE reason an OPEN switch refuses -- and the ONE
#: ``reason`` its ``rolled_back`` receipt records -- when
#: :func:`_hand_back_superseding` answers: the operator's documented
#: hand-back (``seat-store reseed --alias X --replace-login``) replaced
#: the mirror this switch wrote, so the seed owns the seat store again.
#: ``abandon`` is the clearing command and it never writes a store.
_SUPERSEDED_BY_HAND_BACK = "superseded_by_hand_back"

#: The events by which a switch records the mirror IT last wrote into the
#: seat store -- what every pending intent of that switch expects the
#: store to still hold (:func:`_hand_back_superseding`'s anchor).
_SEAT_MIRROR_WRITES = (
    "account_switch.store_adopted",
    "account_switch.mirror_refreshed",
)


def _hand_back_superseding(
    executor: Any, seat_alias: str, events: list[EventRecord]
) -> tuple[str, dict[str, Any]] | None:
    """INFRA-466: ``(event_id, payload)`` of an
    :data:`HANDED_BACK_EVENT` for ``seat_alias`` journaled AFTER the
    newest mirror THIS switch wrote into the seat store (``events`` is
    the switch's own sequence-ordered aggregate); ``None`` otherwise.

    THE one predicate ``resume``, ``abandon`` and
    :meth:`AccountSwitch._complete_rollback` ask. The hand-back is
    journaled by the INFRA-406 seed in the same transaction as the
    ``seat_store.seeded`` that wrote the SLOT'S OWN stored-login mirror
    over the seat store (only ``replace_login=True`` reaches it), so
    once one is newer than this switch's own write, the store provably
    no longer holds this switch's mirror: its adoption cannot be
    continued and its rollback has nothing to restore. Both are
    superseded -- with zero writes to any store, because the operator's
    hand-back is the authority on what that seat runs.

    Was (INFRA-413 delta review, probe ``test_probe_413d5b``): a
    hand-back over a switch with a PENDING ROLLBACK stranded the cell --
    ``abandon`` and ``resume`` both refused ``rollback_restore_failed``
    on every retry (the rollback's own proof resolved the seat's slot,
    which the hand-back had just pointed back at its own account), and
    every new switch on the cell was refused ``switch_in_progress``.
    There was no clearing command."""

    written = next(
        (
            event
            for event in reversed(events)
            if event.event_type in _SEAT_MIRROR_WRITES
        ),
        None,
    )
    if written is None:
        return None
    row = executor.execute(
        "SELECT event_id, payload_json FROM events "
        "WHERE event_type = ? "
        "AND json_extract(payload_json, '$.seat_alias') = ? "
        "AND sequence > ? "
        "ORDER BY sequence DESC LIMIT 1",
        (HANDED_BACK_EVENT, seat_alias, written.sequence),
    ).fetchone()
    if row is None:
        return None
    payload = json.loads(str(row["payload_json"]))
    return str(row["event_id"]), payload if isinstance(payload, dict) else {}


#: INFRA-406's seed journals this for every seat store it writes
#: (``seat_store.SEEDED_EVENT``; named by its literal here because
#: ``seat_store`` imports THIS module, never the other way round --
#: ``tests/test_seat_store.py`` asserts the two strings are the same).
#: Its payload names the account the mirror was copied from and the
#: directory holding that account's STORED login.
_SEAT_STORE_SEEDED = "seat_store.seeded"
_SEAT_STORE_AGGREGATE = "seat_store"

#: INFRA-413 correction 2f9d56fb packet 2: the store family of a
#: full-credential source that is an account's STORED LOGIN directory
#: (``config/seats.yaml``'s ``stored_logins``), as recorded by the seed
#: rather than by a completed switch. Never a writable seat store.
STORED_LOGIN_SOURCE_KIND = "stored_login"


def _latest_seed_for_seat(executor: Any, seat_alias: str) -> dict[str, Any] | None:
    """The payload of the newest ``seat_store.seeded`` for ``seat_alias``
    -- the durable record that the seat's access-only store is a mirror
    of ``account_alias``'s stored login, taken from ``stored_login_dir``.

    ``None`` when no seed ever wrote that seat (the pre-INFRA-406 shape,
    and any seat whose store somebody else filled). Correction 2f9d56fb
    packet 2: without this, a switch AWAY from a seeded seat refused
    ``source_credential_unavailable`` -- only a completed switch could
    name where the account's complete credential lives, so the very
    first switch of a seat-private slot was impossible.
    """

    row = executor.execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND aggregate_type = ? AND aggregate_id = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (_SEAT_STORE_SEEDED, _SEAT_STORE_AGGREGATE, seat_alias),
    ).fetchone()
    if row is None:
        return None
    payload = json.loads(str(row["payload_json"]))
    return payload if isinstance(payload, dict) else None


def _stored_login_slot_for_seat(executor: Any, seat_alias: str) -> str:
    """Correction 1d541f3b packet 1: the SLOT whose ``seat_store.seeded``
    record names the stored login holding the COMPLETE credential of the
    account ``seat_alias`` currently runs.

    A seat runs its own account until a switch moves it: then it runs the
    destination's, and the destination is itself a seat-private slot
    whose store is an access-only mirror the seed wrote -- so the
    complete credential lives in the DESTINATION slot's stored login, not
    in this seat's. One rule, derived from the same newest-``bound``
    lookup everywhere it is needed (verification, a rollback's re-mirror
    source, and that rollback's positive proof), so all three resolve the
    same directory at different times. A handed-back seat
    (:data:`HANDED_BACK_EVENT`) is bound by nothing again and answers its
    own slot."""

    prior = _latest_bound_for_seat(executor, seat_alias)
    if prior is None:
        return seat_alias
    alias = str(prior.get("destination_alias") or "")
    kind = str(prior.get("destination_kind") or "seat")
    return alias if kind == "seat" and alias else seat_alias


def _stored_login_seed_for_seat(
    executor: Any, seat_alias: str
) -> dict[str, Any] | None:
    """:func:`_latest_seed_for_seat` of :func:`_stored_login_slot_for_seat`
    -- the seed record that names where the complete credential of the
    account ``seat_alias`` runs is stored."""

    return _latest_seed_for_seat(
        executor, _stored_login_slot_for_seat(executor, seat_alias)
    )


#: INFRA-388 critique F2: journaled on the COMPLETED switch that owns a
#: seat's canonical access-only mirror when a LATER switch on that seat
#: rolls back by re-mirroring the same canonical store (``restore_source``
#: ``canonical:<alias>``). It records the exact version the rollback wrote
#: so the owner's ``_latest_mirror_state`` -- what ``refresh_mirror``
#: compares the live seat store against -- stays true, and it closes any
#: pending mirror-refresh intent of the owner (whose expected ``before``
#: the seat store provably no longer holds). Never journaled on the
#: rolled-back switch itself: that switch is abandoned and owns nothing.
_MIRROR_RESTORED = "account_switch.mirror_restored"


#: Sol correction b1781394 packet 6: journaled on the rolled-back switch,
#: AFTER ``rollback_intended`` and BEFORE the external restore write, when
#: the canonical store a rollback re-mirrors has rotated since the version
#: the intent (or a previous advance) recorded -- it advances the durable
#: expected restore version to the exact post-read version that WILL be
#: written, so a crash after that write leaves a receipt the replay
#: recognizes. Never a terminator for ``_pending_rollback``.
_ROLLBACK_RESTORE_ADVANCED = "account_switch.rollback_restore_advanced"


def _rollback_restore_receipts(
    events: list[EventRecord], intent: EventRecord
) -> dict[str, tuple[str | None, str | None]]:
    """Packet 6: every restore version this rollback durably committed
    to -- the intent's recorded ``restore_credential_version`` first,
    then each ``rollback_restore_advanced`` journaled for that intent --
    mapped to ``(restore_expires_at, advance_event_id)``; ordered oldest
    to newest (the last key is the current expected restore version).
    Each is a crash receipt: a seat store holding exactly one of them
    after an unreceipted restore is the landed restore."""

    receipts: dict[str, tuple[str | None, str | None]] = {}
    recorded = intent.payload.get("restore_credential_version")
    if recorded:
        receipts[str(recorded)] = (intent.payload.get("restore_expires_at"), None)
    for event in events:
        if event.sequence <= intent.sequence:
            continue
        if event.event_type != _ROLLBACK_RESTORE_ADVANCED or (
            event.payload.get("rollback_intent_event_id") != intent.event_id
        ):
            continue
        version = event.payload.get("restore_credential_version")
        if not version:
            continue
        receipts.pop(str(version), None)
        receipts[str(version)] = (
            event.payload.get("restore_expires_at"),
            event.event_id,
        )
    return receipts


#: INFRA-388: the durable marker that a pending write-ahead intent
#: (adoption, rollback or mirror refresh) was SUPERSEDED because the live
#: seat store was found holding a complete credential this switch never
#: wrote -- a manual login. Every ``_pending_*`` scanner stops at it.
_SUPERSEDED_BY_LOGIN = "account_switch.superseded_by_login"
#: INFRA-535 A1: the barrier's pane-free running-process proof.
_PROOF_RUNNING_PROCESS_TURN = "running_process_turn_after_store_ttl"

#: INFRA-388 B3: alias -> verified account UUID bindings, one aggregate
#: per ``(kind, alias)``: ``account_alias:<kind>:<alias>``.
_ALIAS_AGGREGATE_TYPE = "account_alias"
_ALIAS_BOUND = "account_alias.bound"


def _alias_aggregate_id(kind: str, alias: str) -> str:
    return f"{_ALIAS_AGGREGATE_TYPE}:{kind}:{alias}"


#: Sol correction c7fe139d packet 1: the durable invocation-fence table's
#: name, kept in sync with ``hermes_orchestrator.migrations.
#: 0125_credential_invocation_fences`` and
#: ``hermes_orchestrator.credential_renewal`` by LITERAL duplication --
#: never an import: ``credential_renewal.py`` already imports THIS
#: module (for ``AccountSwitch``, its outcomes and its refusal type), so
#: an import the other way would cycle. This is the same
#: cross-module-constant idiom ``native_supervisor.py`` already uses for
#: ``SNAPSHOT_OWNER_FILE``/``_OWNER_MARKER_NAME``.
_INVOCATION_FENCE_TABLE = "credential_invocation_fences"


def invocation_fence_active(
    executor: Any,
    *,
    alias_kind: str,
    alias: str,
    config_dir_fingerprint: str,
    now: datetime,
) -> bool:
    """THE invocation-fence predicate: an ACTIVE, unexpired
    ``credential_invocation_fences`` row naming this exact ``(alias_kind,
    alias)`` or this configuration directory's fingerprint. A pure read
    on ``executor``; :func:`_refuse_if_invocation_fenced` runs it inside
    its caller's write transaction, and the usage census (INFRA-586) on
    its read-only connection."""

    fenced = executor.execute(
        f"SELECT 1 FROM {_INVOCATION_FENCE_TABLE} WHERE state = 'active' "
        "AND expires_at > ? "
        "AND (alias_kind = ? AND alias = ? "
        "OR source_config_dir_fingerprint = ?) LIMIT 1",
        (now.isoformat(), alias_kind, alias, config_dir_fingerprint),
    ).fetchone()
    return fenced is not None


def _refuse_if_invocation_fenced(
    connection: Any,
    *,
    alias_kind: str,
    alias: str,
    config_dir_fingerprint: str,
    now: datetime,
    switch_id: str | None = None,
    origin: str | None = None,
) -> None:
    """Sol correction c7fe139d packet 1: THE fence check every writer
    that can reassign a bound identity fact -- ``_journal_alias_binding``
    (the one ``account_alias.bound`` writer: bind, ``verify_alias`` and
    the manual-login-supersede path) and ``AccountSwitch.
    _assert_writable_seat_store`` (the one predicate every credential-
    store WRITE passes immediately before its mutating call: adoption,
    mirror refresh, a rollback restore) -- runs on ITS OWN connection,
    inside ITS OWN ``BEGIN IMMEDIATE``, immediately before its write.

    An ACTIVE row in ``credential_invocation_fences`` (written by
    ``CredentialRenewal._fence_invocation`` in the SAME transaction that
    journals the durable native-invocation start, ``trigger_started``)
    whose ``expires_at`` has not yet passed and that names either this
    exact ``(alias_kind, alias)`` or this exact configuration directory's
    fingerprint refuses the caller's write with the typed, zero-write
    ``renewal_in_progress`` -- BEFORE any event is appended on this
    connection. Because the check and the write it guards share one
    SQLite connection under one ``BEGIN IMMEDIATE``, and the fence's own
    writer commits under that SAME single-writer serialization, a
    Hermes-side reassignment of the facts a fenced invocation was bound
    to is atomically impossible while the fence is active -- not merely
    unlikely under timing. An EXPIRED fence never blocks: the
    invocation's own durable window (``invocation_window_ends_at``, the
    same instant this row's ``expires_at`` copies) is over by then too,
    so a crashed owner's unreleased row is never mistaken for a live
    invocation.

    This "one connection, one ``BEGIN IMMEDIATE``" claim holds for
    EVERY caller, without exception: it was briefly narrower than
    advertised for ``_assert_writable_seat_store``'s two ``preserve``
    call sites (they used to run this check in a short transaction that
    committed before ``preserve`` ran on a separate, un-transacted call
    -- an independent reviewer's deferred finding), closed by holding
    that same connection's transaction open across ``preserve`` itself;
    see :meth:`AccountSwitch._assert_writable_seat_store`'s docstring.

    A crash between this check and the write it guards leaves nothing
    to recover: the check and the write share the one open transaction,
    so a process dying anywhere in that section (including in
    ``preserve``, which never re-enters this connection) simply never
    commits it -- SQLite discards the uncommitted ``BEGIN IMMEDIATE`` on
    connection close exactly like any other aborted write, and the next
    caller's own check-then-write proceeds against the last durably
    committed state, never blocked by a stuck marker or a held lock.

    ``now`` is always the CALLER's own injected clock (``self._now()``
    on the ``AccountSwitch`` instance, exactly like every other
    freshness comparison in this class) -- never a raw ``datetime.
    now(UTC)`` read here: a renewal owner composed over a fake/frozen
    clock in a test journals ``expires_at`` from THAT clock, and
    comparing it against a DIFFERENT, real wall clock here would make
    an otherwise-active fence look expired (or a genuinely expired one
    look active) purely from the two callers' clocks disagreeing."""

    if not invocation_fence_active(
        connection,
        alias_kind=alias_kind,
        alias=alias,
        config_dir_fingerprint=config_dir_fingerprint,
        now=now,
    ):
        return
    raise AccountSwitchRefused(
        "renewal_in_progress",
        f"a credential-renewal invocation fence is active for the "
        f"{alias_kind} account {alias!r} (or its configuration "
        "directory); a native refresh may still be running against the "
        "exact identity facts this write would reassign -- nothing was "
        "written; retry once the renewal settles or its window expires",
        switch_id=switch_id,
        origin=origin,
    )


def _switch_account_alias(executor: Any, identity: SwitchIdentity) -> str | None:
    """INFRA-587: the ``accounts.yaml`` alias a switch bind names. A
    canonical destination IS that alias; a seat destination carries
    over the alias its own newest seat binding names (``None`` when it
    names none, e.g. a pre-INFRA-587 row). Descriptive only."""

    if identity.destination_kind == "canonical":
        return identity.destination_alias
    donor = _latest_alias_binding(executor, "seat", identity.destination_alias)
    if donor is None:
        return None
    value = donor.payload.get("account_alias")
    return value if isinstance(value, str) and value else None


def _latest_alias_binding(executor: Any, kind: str, alias: str) -> EventRecord | None:
    """The newest ``account_alias.bound`` for ``(kind, alias)`` -- the
    durable account UUID this alias is bound to -- read on ``executor``
    (the caller's own transaction when it holds one)."""

    row = executor.execute(
        "SELECT sequence, event_id, occurred_at, event_type, aggregate_type, "
        "aggregate_id, correlation_id, actor, payload_json FROM events "
        "WHERE event_type = ? AND aggregate_type = ? AND aggregate_id = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (_ALIAS_BOUND, _ALIAS_AGGREGATE_TYPE, _alias_aggregate_id(kind, alias)),
    ).fetchone()
    if row is None:
        return None
    return EventRecord(
        sequence=int(row["sequence"]),
        event_id=str(row["event_id"]),
        occurred_at=str(row["occurred_at"]),
        event_type=str(row["event_type"]),
        aggregate_type=str(row["aggregate_type"]),
        aggregate_id=str(row["aggregate_id"]),
        correlation_id=row["correlation_id"],
        actor=str(row["actor"]),
        payload=json.loads(str(row["payload_json"])),
    )


#: INFRA-535 part B: the durable receipt that the seat-preservation
#: vault item under one account key (``preserve``'s ``account_key``) was
#: RETIRED as stale and replaced by a complete credential of the same
#: account. One aggregate per account key, the vault's own key, so the
#: receipt never moves a switch aggregate's revision (the adoption CAS
#: reads that revision before the preservation runs). Journaled
#: write-ahead, BEFORE the vault write: a crash after the write is
#: still receipted, and a replay finds the receipt and writes nothing
#: new. The payload carries versions, digests and sequences only.
_PRESERVATION_AGGREGATE_TYPE = "account_preservation"
_PRESERVED_RETIRED = "account_preservation.retired"


def _preservation_aggregate_id(account_key: str) -> str:
    return f"{_PRESERVATION_AGGREGATE_TYPE}:{account_key}"


#: INFRA-535 part B: where the journal records the exact credential
#: VERSION a SEAT store held when an event committed (payload
#: ``seat_alias`` names the store). ``account_alias.bound`` for kind
#: ``seat`` (``credential_version``) and a seat-kind destination's
#: ``destination_verified`` (``destination_credential_version``) are
#: read beside these in :func:`_store_held_other_since`.
_SEAT_STORE_VERSION_FIELDS = {
    "account_switch.destination_verified": "seat_credential_version",
    "account_switch.store_adopted": "after_credential_version",
    "account_switch.mirror_refreshed": "destination_credential_version",
    _MIRROR_RESTORED: "destination_credential_version",
    "account_switch.rolled_back": "restored_credential_version",
    "account_switch.bound": "credential_version",
    _SUPERSEDED_BY_LOGIN: "live_credential_version",
}


def _preserved_provenance_sequence(
    executor: Any, account_key: str, version: str | None
) -> int | None:
    """INFRA-535 part B: the newest journal sequence recording
    ``version`` as the vault item under ``account_key`` -- a switch's
    ``store_adopt_intended``/``store_adopted`` ``preserved_credential_
    version`` or a retirement receipt's ``replacement_credential_
    version``. The item existed (so was minted) no later than that
    sequence. ``None`` when the journal never recorded it."""

    if not version:
        return None
    row = executor.execute(
        "SELECT max(sequence) FROM events WHERE ("
        "aggregate_type = 'account_switch' AND event_type IN "
        "('account_switch.store_adopt_intended', 'account_switch.store_adopted') "
        "AND json_extract(payload_json, '$.account_key') = ? "
        "AND json_extract(payload_json, '$.preserved_credential_version') = ?"
        ") OR (aggregate_type = ? AND aggregate_id = ? AND event_type = ? "
        "AND json_extract(payload_json, '$.replacement_credential_version') = ?)",
        (
            account_key,
            version,
            _PRESERVATION_AGGREGATE_TYPE,
            _preservation_aggregate_id(account_key),
            _PRESERVED_RETIRED,
            version,
        ),
    ).fetchone()
    return None if row is None or row[0] is None else int(row[0])


def _store_held_other_since(
    executor: Any, alias: str, current_version: str | None, since: int
) -> int | None:
    """INFRA-535 part B: the newest journal sequence ``>= since`` at
    which seat store ``alias`` is recorded holding a credential version
    OTHER than ``current_version``, else ``None``. A store holds one
    credential at a time, so a store recorded holding something else at
    or after ``since`` received its current credential after ``since``."""

    rows = executor.execute(
        "SELECT sequence, event_type, payload_json FROM events "
        "WHERE sequence >= ? AND ((aggregate_type = 'account_switch' AND ("
        "json_extract(payload_json, '$.seat_alias') = ? OR "
        "json_extract(payload_json, '$.destination_alias') = ?)) "
        "OR (aggregate_type = ? AND aggregate_id = ? AND event_type = ?)) "
        "ORDER BY sequence DESC",
        (
            since,
            alias,
            alias,
            _ALIAS_AGGREGATE_TYPE,
            _alias_aggregate_id("seat", alias),
            _ALIAS_BOUND,
        ),
    ).fetchall()
    for row in rows:
        event_type = str(row["event_type"])
        payload = json.loads(str(row["payload_json"]))
        held: list[Any] = []
        if event_type == _ALIAS_BOUND:
            held.append(payload.get("credential_version"))
        if payload.get("seat_alias") == alias and event_type in (
            _SEAT_STORE_VERSION_FIELDS
        ):
            held.append(payload.get(_SEAT_STORE_VERSION_FIELDS[event_type]))
        if (
            event_type == "account_switch.destination_verified"
            and payload.get("destination_alias") == alias
            and (payload.get("destination_kind") or "seat") == "seat"
        ):
            held.append(payload.get("destination_credential_version"))
        if any(version and version != current_version for version in held):
            return int(row["sequence"])
    return None


def _open_switch_holding_preserved(
    executor: Any, account_key: str, *, excluding: str | None
) -> str | None:
    """INFRA-535 part B: an unfinished switch (other than ``excluding``)
    that journaled a vault item under ``account_key`` as its rollback
    source -- its rollback restores that exact item, so it is never
    retired under it. ``None`` when there is none."""

    for switch in _open_switches_on(executor, None):
        if switch.switch_id == excluding:
            continue
        for event in _switch_events_on(executor, switch.switch_id):
            if (
                event.event_type == "account_switch.store_adopt_intended"
                and event.payload.get("account_key") == account_key
                and event.payload.get("preserved_credential_version")
            ):
                return switch.switch_id
    return None


def _retire_preserved_command(source_alias: str, switch_id: str | None) -> str:
    """The supported clearing command an unproven-stale refusal names:
    ``retire-preserved`` re-verifies ``source_alias``'s account with a
    fresh causal turn and retires the item under an operator receipt."""

    command = (
        "Clear it from source-of-truth evidence with `hermes-orchestrator "
        f"account-switch retire-preserved --alias {source_alias} --by <who> "
        "--reason <why>` (fresh causal verification of that store's account, "
        "then a durable retirement receipt)"
    )
    if switch_id is not None:
        command += (
            ", then `hermes-orchestrator account-switch resume --switch-id "
            f"{switch_id}`"
        )
    return command


def _retirement_retry_command(source_alias: str, switch_id: str | None) -> str:
    """INFRA-535 part B: the supported command that retries (and so
    re-verifies and re-decides) a retirement that refused mid-way."""

    if switch_id is not None:
        return (
            "Run `hermes-orchestrator account-switch resume --switch-id "
            f"{switch_id}` (it re-verifies the store and re-decides), or give "
            "it up with `hermes-orchestrator account-switch abandon "
            f"--switch-id {switch_id} --by <who> --reason <why>`"
        )
    return (
        "Re-run `hermes-orchestrator account-switch retire-preserved --alias "
        f"{source_alias} --by <who> --reason <why>` (it re-verifies the store)"
    )


def _retirement_receipt(
    executor: Any,
    account_key: str,
    retired_grant_version: str | None,
    replacement_grant_version: str | None,
) -> EventRecord | None:
    """INFRA-535 part B: the journaled retirement of exactly this vault
    item (``retired_grant_version``) in favour of exactly this
    replacement, if one exists -- the replay key: a second attempt
    reuses it and never journals a duplicate. ``retired_grant_version``
    ``None`` matches any retired item (the vault is already empty: an
    attempt interrupted between its delete and its preserve)."""

    row = executor.execute(
        "SELECT sequence, event_id, occurred_at, event_type, aggregate_type, "
        "aggregate_id, correlation_id, actor, payload_json FROM events "
        "WHERE aggregate_type = ? "
        "AND aggregate_id = ? AND event_type = ? "
        "AND (? IS NULL OR "
        "json_extract(payload_json, '$.retired_grant_version') = ?) "
        "AND json_extract(payload_json, '$.replacement_grant_version') = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (
            _PRESERVATION_AGGREGATE_TYPE,
            _preservation_aggregate_id(account_key),
            _PRESERVED_RETIRED,
            retired_grant_version,
            retired_grant_version,
            replacement_grant_version,
        ),
    ).fetchone()
    if row is None:
        return None
    return EventRecord(
        sequence=int(row["sequence"]),
        event_id=str(row["event_id"]),
        occurred_at=str(row["occurred_at"]),
        event_type=str(row["event_type"]),
        aggregate_type=str(row["aggregate_type"]),
        aggregate_id=str(row["aggregate_id"]),
        correlation_id=row["correlation_id"],
        actor=str(row["actor"]),
        payload=json.loads(str(row["payload_json"])),
    )


def _canonical_aliases_bound_to(
    executor: Any, account_uuid_fingerprint: str
) -> list[str]:
    """Correction 71a462c7 packet 1: every CANONICAL alias whose NEWEST
    ``account_alias.bound`` row names ``account_uuid_fingerprint`` --
    read on ``executor`` (the caller's write transaction), so two
    concurrent verifications serialize on the write lock. Sorted alias
    text; empty when no canonical alias is bound to that account."""

    return sorted(_canonical_holders_of(executor, account_uuid_fingerprint))


def _canonical_holders_of(
    executor: Any, account_uuid_fingerprint: str
) -> dict[str, str | None]:
    """Sol correction b1781394 packet 1: every CANONICAL alias whose
    NEWEST ``account_alias.bound`` row names ``account_uuid_fingerprint``,
    mapped to the sharing contract that row journals (``shared_with``:
    the other canonical alias the operator explicitly shared the account
    with, or ``None``). Read on ``executor`` (the caller's write
    transaction)."""

    rows = executor.execute(
        "SELECT payload_json FROM events AS newest "
        "WHERE event_type = ? AND aggregate_type = ? "
        "AND aggregate_id LIKE ? "
        "AND sequence = (SELECT max(sequence) FROM events "
        "WHERE event_type = newest.event_type "
        "AND aggregate_type = newest.aggregate_type "
        "AND aggregate_id = newest.aggregate_id)",
        (_ALIAS_BOUND, _ALIAS_AGGREGATE_TYPE, f"{_ALIAS_AGGREGATE_TYPE}:canonical:%"),
    ).fetchall()
    holders: dict[str, str | None] = {}
    for row in rows:
        payload = json.loads(str(row["payload_json"]))
        if not isinstance(payload, dict):
            continue
        bound_to = str(payload.get("account_uuid_fingerprint") or "")
        if bound_to != account_uuid_fingerprint:
            continue
        alias = payload.get("alias")
        if isinstance(alias, str) and alias:
            contract = payload.get("shared_with")
            holders[alias] = str(contract) if contract else None
    return holders


class _LoginDetected(Exception):
    """Internal, never escapes :class:`AccountSwitch`: a live seat store
    read (inside or outside a write transaction) found a COMPLETE
    credential whose version is none the pending intent or frozen
    evidence expects -- the shape of a manual native login, which the
    runtime never writes into a seat store. Raised out of the enclosing
    transaction (which therefore rolls back with zero writes); the
    public entry point then runs :meth:`AccountSwitch._supersede_by_login`
    in its own transaction."""

    def __init__(self, live: Mapping[str, Any], *, context: str) -> None:
        super().__init__(f"seat store changed by a login ({context})")
        self.live = dict(live)
        self.context = context


class _UnverifiedLoginRefused(AccountSwitchRefused):
    """Correction 0aff0246 packet 3: the ``seat_store_changed`` refusal
    :meth:`AccountSwitch._supersede_by_login` raises when the seat store
    holds a complete credential this switch never wrote and the seat
    probe cannot verify its account. Callers see an ordinary
    :class:`AccountSwitchRefused`; ``abandon`` recognises this type and
    closes the switch over that login instead of re-raising it.
    ``probe_reason`` is the probe's own refusal reason."""

    def __init__(self, detail: str, *, switch_id: str, probe_reason: str) -> None:
        super().__init__("seat_store_changed", detail, switch_id=switch_id)
        self.probe_reason = probe_reason


def _new_deadline(budget_seconds: float, clock: Callable[[], float]) -> Deadline:
    """ONE ``cmux_surfaces.Deadline`` per switch attempt (packet 4e).
    Imported here, not at module top level: ``cmux_surfaces`` imports
    FROM this leaf module."""

    from hermes_orchestrator.cmux_surfaces import Deadline

    return Deadline(budget_seconds, clock=clock)


async def _under_budget[T](
    budget: Deadline, function: Callable[..., T], *args: Any
) -> T:
    """Run ONE blocking READ-ONLY port call -- an identity probe (the
    bounded ``claude -p`` turn or a ``claude auth status`` read) or a
    credential store READ
    (``security find-generic-password``) -- off the event loop and cut
    off at the attempt's ONE shared budget (pre-submission critique F1).

    The call runs in a worker thread (``asyncio.to_thread``) awaited
    through :meth:`Deadline.run`, so a stalled subprocess neither
    freezes sibling tasks (the daemon heartbeat, other watchdog cells)
    nor stretches the attempt past ``adoption_poll_deadline_seconds``.
    Exhaustion maps to the typed ``deadline_exhausted`` refusal: the
    caller's open write transaction (if any) rolls back with it, so
    nothing is journaled, and the switch stays at its last durable phase
    for ``resume``. Because only reads and probes run through here, the
    refusal's "nothing was written" is exact. MUTATING calls never use
    this helper: they run through :func:`_mutate_under_budget`, whose
    expiry is an UNKNOWN outcome, never a zero-write claim (Sol
    correction f53b8ff7 packet 3).
    """

    from hermes_orchestrator.cmux_surfaces import DeadlineExpired

    try:
        return await budget.run(lambda: asyncio.to_thread(function, *args))
    except DeadlineExpired as error:
        raise AccountSwitchRefused(
            "deadline_exhausted",
            "the switch attempt's shared deadline ran out while an identity "
            "probe or credential store read was in flight; nothing was "
            "written and the switch stays at its last durable phase -- "
            "resume continues it",
        ) from error


class _CredentialWriteOutcomeUnknown(Exception):
    """Internal: a MUTATING credential-store call outlived the shared
    deadline. Its worker thread cannot be cancelled and may still
    complete the write, so the outcome is unknown until the live store
    is reconciled against the write-ahead intent. ``operation`` names
    the port call. ``still_pending`` (Sol correction 034ca33a packet 3)
    is set when the caller never even attempted a new mutation: a PRIOR
    call for this exact durable intent (``key``) was already found
    still running."""

    def __init__(self, operation: str, *, still_pending: bool = False) -> None:
        super().__init__(f"credential store {operation} outcome unknown")
        self.operation = operation
        self.still_pending = still_pending


#: Sol correction 034ca33a packet 3: a synchronous MUTATING call (the
#: in-memory test doubles; any legacy sync ``CredentialStorePort``) runs
#: in a worker thread that cannot be cancelled once started. Its REAL
#: ``concurrent.futures.Future`` -- never the ``asyncio`` wrapper, whose
#: own "done" state only updates via a loop callback and so can lag the
#: thread's actual completion -- is kept here, keyed by the durable
#: intent's event id, so a LATER call for the exact same intent (even
#: from a different ``AccountSwitch`` wrapping the same store, in this
#: process) finds it still running and refuses rather than starting a
#: second mutation, and can settle it, once it finishes, from the live
#: store alone -- never by re-running the mutation blind.
_PENDING_MUTATIONS: dict[str, concurrent.futures.Future[Any]] = {}

#: Dedicated so a stalled ``security``/keychain call never starves the
#: default executor other ``asyncio.to_thread`` callers (probes, reads)
#: share.
_MUTATION_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=8, thread_name_prefix="credential-mutation"
)


def _mutation_still_pending(key: str | None) -> bool:
    """True when a PRIOR mutating call registered under ``key`` is, as
    of this instant, still running in its worker thread (Sol correction
    034ca33a packet 3). Checking the raw ``concurrent.futures.Future``
    -- rather than anything ``asyncio`` -- means this is exact the
    moment the thread actually returns, never delayed by the event
    loop's own callback scheduling."""

    if key is None:
        return False
    pending = _PENDING_MUTATIONS.get(key)
    return pending is not None and not pending.done()


async def _mutate_under_budget[T](
    budget: Deadline,
    function: Callable[..., T] | Callable[..., Awaitable[T]],
    *args: Any,
    key: str | None = None,
) -> T:
    """Run ONE MUTATING credential-store call (``write_access_only``,
    ``restore_preserved``, ``preserve``) under the shared budget (Sol
    correction f53b8ff7 packet 3; boundary hardened by Sol correction
    034ca33a packet 3).

    ``function`` may be a native coroutine function -- the production
    :class:`SecurityCommandCredentialStore`'s mutating methods run their
    ``security`` subprocess via ``asyncio.create_subprocess_exec``,
    entirely on the event loop -- in which case cancelling the awaiting
    task on timeout genuinely kills the child and awaits its exit
    BEFORE this raises: a DEFINITIVE terminal result (it completed with
    a returncode, or it was killed), never a lingering unkillable
    worker.

    A plain synchronous ``function`` (every in-memory test double; any
    legacy sync store) instead runs on a dedicated thread pool.
    Cancelling that wait does not stop the thread: a write that
    outlives the deadline may still land afterwards. So expiry here is
    NOT ``deadline_exhausted`` and never claims zero writes -- it
    raises :class:`_CredentialWriteOutcomeUnknown` and the caller
    journals a typed ``credential_write_outcome_unknown`` marker for
    its write-ahead intent, refuses with that reason, and leaves the
    intent pending for live-store reconciliation (``store_adopt_intended``
    / ``rollback_intended`` / ``mirror_refresh_intended`` are each
    reconciled from the LIVE store before any later transition).

    ``key`` -- the durable intent's own event id -- is how a caller
    protects against the exact defect this packet corrects: reissuing
    the SAME mutation a second time while a first, still-running
    attempt for it might yet land. When ``key`` names an ALREADY
    running synchronous mutation, this raises immediately
    (``still_pending=True``) without starting a second one at all --
    the caller is expected to check :func:`_mutation_still_pending`
    itself, BEFORE journaling anything, whenever it is about to
    complete or supersede a pending intent, so a bare replay never even
    opens a transaction; this raise is the backstop for a caller that
    does not. The production store additionally kills its subprocess
    after its own bound (``SecurityCommandCredentialStore``), so even a
    lost race there settles within a finite window -- but still
    unknown until observed, hence reconciled, never assumed.
    """

    operation_name = getattr(function, "__name__", "mutation")

    if key is not None and _mutation_still_pending(key):
        raise _CredentialWriteOutcomeUnknown(operation_name, still_pending=True)

    remaining = budget.remaining()
    if remaining <= 0.0:
        raise _CredentialWriteOutcomeUnknown(operation_name)

    if asyncio.iscoroutinefunction(function):
        # A native async boundary is genuinely cancellable: timing out
        # cancels the task, which the store's own coroutine catches to
        # kill its child subprocess and await its exit before the
        # cancellation completes -- a DEFINITIVE result, so nothing
        # needs tracking under ``key`` here at all.
        task: asyncio.Task[T] = asyncio.ensure_future(function(*args))
        try:
            return await asyncio.wait_for(task, timeout=remaining)
        except TimeoutError as error:
            raise _CredentialWriteOutcomeUnknown(operation_name) from error

    # A synchronous boundary's worker thread cannot be cancelled once
    # started. Its REAL ``concurrent.futures.Future`` is tracked under
    # ``key`` (when given) so a later call for this exact intent finds
    # it rather than starting a second mutation.
    raw_future: concurrent.futures.Future[T] = _MUTATION_EXECUTOR.submit(
        function, *args
    )
    if key is not None:
        _PENDING_MUTATIONS[key] = raw_future
    try:
        return await asyncio.to_thread(raw_future.result, remaining)
    except concurrent.futures.TimeoutError as error:
        raise _CredentialWriteOutcomeUnknown(operation_name) from error
    finally:
        if key is not None and raw_future.done():
            _PENDING_MUTATIONS.pop(key, None)


class _RestoreUnverified(Exception):
    """Internal: the preserved item or the seat store did not read back
    as the rollback intent recorded, so the restore is not verified.
    Journaled as ``rollback_restore_failed`` by ``_complete_rollback``."""


def _latest_mirror_state(
    events: list[EventRecord],
) -> tuple[str | None, datetime | None]:
    """(credential_version, expires_at) from the newest of
    ``store_adopted``/``mirror_refreshed``/``mirror_restored`` in
    ``events`` (already sequence-ordered)."""

    version: str | None = None
    expires_at: datetime | None = None
    for event in events:
        if event.event_type == "account_switch.store_adopted":
            value = event.payload.get("after_credential_version")
            version = str(value) if value is not None else None
            raw = event.payload.get("destination_expires_at")
            expires_at = datetime.fromisoformat(str(raw)) if raw else None
        elif event.event_type in ("account_switch.mirror_refreshed", _MIRROR_RESTORED):
            value = event.payload.get("destination_credential_version")
            version = str(value) if value is not None else None
            raw = event.payload.get("destination_expires_at")
            expires_at = datetime.fromisoformat(str(raw)) if raw else None
    return version, expires_at


# --------------------------------------------------------------------------
# Aggregate phase/revision compare-and-set (packet 2)
# --------------------------------------------------------------------------


def _switch_events_on(executor: Any, switch_id: str) -> list[EventRecord]:
    """Every journaled event of ``switch_id``'s aggregate, sequence-
    ordered -- read on ``executor`` (the caller's own transaction when
    it holds one). One-line wrapper over the shared per-aggregate
    reader (INFRA-376 slice B; :meth:`EventStore.for_aggregate`)."""

    return EventStore.for_aggregate(executor, "account_switch", switch_id)


def _switch_revision(events: list[EventRecord]) -> int:
    """The aggregate's revision: the ``events.sequence`` of its newest
    journaled event (``0`` for a switch with no events yet). The switch
    has no durable row of its own -- its journal IS the aggregate -- so
    this is what every write transaction compares-and-sets on."""

    return EventStore.revision(events)


def _switch_phase(events: list[EventRecord]) -> str:
    return events[-1].event_type.removeprefix("account_switch.") if events else "none"


def _terminal_event(events: list[EventRecord]) -> str | None:
    for event in events:
        if event.event_type in (
            "account_switch.completed",
            "account_switch.abandoned",
        ):
            return event.event_type.removeprefix("account_switch.")
    return None


class _SwitchSettled(Exception):
    """Internal, never escapes :class:`AccountSwitch`: a transition's
    CAS found the aggregate already TERMINAL (completed or abandoned by
    a competing transition). ``events`` is the fresh aggregate read
    inside the losing transaction, which wrote nothing."""

    def __init__(self, events: list[EventRecord]) -> None:
        super().__init__("account switch already settled")
        self.events = events


def _cas_switch_revision(
    connection: Any, switch_id: str, expected: list[EventRecord]
) -> list[EventRecord]:
    """The transactional phase/revision compare-and-set (packet 2):
    INSIDE the caller's ``BEGIN IMMEDIATE`` and before its first write,
    re-read the aggregate and require its revision to equal the one the
    caller derived its decision from (``expected``, the events it read).
    Equal -> returns the (identical) current events. Moved to a terminal
    event -> :class:`_SwitchSettled` (the loser of two terminal
    transitions, or a duplicate resume, writes nothing). Moved
    otherwise -> ``stale_phase``, zero writes.

    INFRA-376 slice B: the re-read and comparison are
    :meth:`EventStore.require_revision`; only the mapping from its
    :class:`AggregateRevisionConflict` to this module's two typed
    outcomes is local."""

    try:
        return EventStore.require_revision(
            connection, "account_switch", switch_id, _switch_revision(expected)
        )
    except AggregateRevisionConflict as conflict:
        current = conflict.current
        if _terminal_event(current) is not None:
            raise _SwitchSettled(current) from None
        raise AccountSwitchRefused(
            "stale_phase",
            f"account switch {switch_id} moved from phase "
            f"{_switch_phase(expected)!r} (revision {_switch_revision(expected)}) "
            f"to {_switch_phase(current)!r} (revision {_switch_revision(current)}) "
            "underneath this transition; nothing was written -- resume to "
            "continue from durable state",
        ) from None


# --------------------------------------------------------------------------
# AccountSwitch
# --------------------------------------------------------------------------


class AccountSwitch:
    """The durable, replayable INFRA-370 account-switch operation."""

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore,
        registry: ProfileRegistry,
        credential_store: CredentialStorePort,
        barrier: AdoptionBarrierPort,
        account_identity: AccountIdentityPort,
        rotation_queue: RotationQueuePort,
        usage_cache: UsageCachePort | None = None,
        usage_read: SeatUsageReadPort | None = None,
        session_transcripts: SessionTranscriptPort | None = None,
        base_env: Mapping[str, str] | None = None,
        poll_interval_seconds: float = DEFAULT_ADOPTION_CACHE_TTL_SECONDS,
        adoption_poll_deadline_seconds: float = DEFAULT_ADOPTION_POLL_DEADLINE_SECONDS,
        minimum_mirror_validity: timedelta = DEFAULT_MINIMUM_MIRROR_VALIDITY,
        now: Callable[[], datetime] | None = None,
        nonce_factory: Callable[[], str] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        monotonic: Callable[[], float] | None = None,
        accounts: AccountRegistry | None = None,
        identity_evidence: IdentityEvidencePort | None = None,
        identity_turn: IdentityTurnPort | None = None,
        login_artifacts: LoginArtifactCopier | None = None,
        refetch_scratch_root: Path | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._registry = registry
        # INFRA-388: the canonical account stores (read-only sources).
        # Without a registry wired, no directory is canonical and only a
        # registered seat directory is ever writable.
        self._accounts = (
            accounts
            if accounts is not None
            else AccountRegistry((), seats=registry)
        )
        self._credential_store = credential_store
        self._barrier = barrier
        self._account_identity = account_identity
        self._rotation_queue = rotation_queue
        self._usage_cache = usage_cache or ClaudeJsonUsageCache()
        # INFRA-510: the barrier's active seat usage read. ``None`` (every
        # composition that does not pass one) leaves the barrier waiting
        # on the incumbent's own cache refresh, as before; the CLI's
        # production factory wires :class:`ClaudeUsageRead`.
        self._usage_read = usage_read
        # INFRA-535 A1: the running seat session's own transcript, the
        # barrier's pane-free running-process proof (read-only files).
        self._session_transcripts: SessionTranscriptPort = (
            session_transcripts
            if session_transcripts is not None
            else ClaudeSessionTranscripts()
        )
        self._base_env = dict(base_env) if base_env is not None else dict(os.environ)
        self._poll_interval_seconds = poll_interval_seconds
        self._adoption_poll_deadline_seconds = adoption_poll_deadline_seconds
        self._minimum_mirror_validity = minimum_mirror_validity
        self._now = now or (lambda: datetime.now(UTC))
        self._nonce_factory = nonce_factory or (lambda: os.urandom(16).hex())
        # Packet 4e: the async sleep primitive every cache wait awaits
        # (never ``time.sleep``) and the monotonic clock the per-attempt
        # ``Deadline`` reads -- both injectable so a test proves a
        # bounded total elapsed time deterministically.
        self._sleep = sleep or asyncio.sleep
        self._monotonic = monotonic or time.monotonic
        # Correction 71a462c7 packet 1: the causal identity check, an
        # injectable port (default: change detection on the native
        # login artifact around this operation's own probe).
        self._identity_evidence: IdentityEvidencePort = (
            identity_evidence
            if identity_evidence is not None
            else ProfileFetchedAtEvidence(self._read_login_account)
        )
        # Live verification 2026-09-19: the causal probe is the bounded
        # native turn, a separate port. By default the account-identity
        # port carries it (``ClaudeAuthStatusIdentity.turn`` composes a
        # ``ClaudePromptTurnIdentity``), so every existing composition
        # keeps working; an explicit ``identity_turn`` overrides it.
        if identity_turn is None:
            if not callable(getattr(account_identity, "turn", None)):
                raise TypeError(
                    "AccountSwitch requires an identity turn port: pass "
                    "identity_turn=... or an account_identity that provides turn()"
                )
            identity_turn = account_identity  # type: ignore[assignment]
        self._identity_turn: IdentityTurnPort = identity_turn
        # INFRA-433: the forced re-fetch's scratch copies -- the same
        # copier credential renewal snapshots with, under a Harness-owned
        # root beside the database (``<state_dir>/account_switch/
        # identity-refetch``), one short-lived directory per proof.
        self._login_artifacts: LoginArtifactCopier = (
            login_artifacts
            if login_artifacts is not None
            else FilesystemLoginArtifactCopier()
        )
        self._refetch_scratch_root = (
            Path(refetch_scratch_root)
            if refetch_scratch_root is not None
            else Path(database.path).resolve().parent
            / "account_switch"
            / "identity-refetch"
        )

    # -- INFRA-388: store families, the write guard, verified identity --

    def _config_dir(self, kind: str, alias: str) -> Path:
        """The store directory of ``(kind, alias)``; a seat alias always
        resolves through the seat :class:`ProfileRegistry`."""

        if kind == "seat":
            return self._registry.get(alias).config_dir
        return self._accounts.config_dir(store_kind_of(kind), alias)

    def _launch_env(self, kind: str, alias: str) -> dict[str, str]:
        if kind == "seat":
            return self._registry.launch_env(alias, self._base_env)
        return self._accounts.launch_env(store_kind_of(kind), alias, self._base_env)

    def _probe_env(self, kind: str, alias: str) -> dict[str, str]:
        """Sol correction b1781394 packet 3: THE environment every native
        identity command of ``(kind, alias)`` runs under -- the bounded
        turn AND the passive ``auth status`` reads alike: the launch
        environment with every ``CLAUDE*`` variable and every provider-
        route key removed and ``CLAUDE_CONFIG_DIR`` set to exactly the
        probed directory (:func:`identity_turn_environment`). Never the
        raw launch environment: a daemon started from a Claude session
        would otherwise hand ``CLAUDECODE``/``CLAUDE_CODE_*`` to the
        passive probe and it could answer for the wrong directory."""

        return identity_turn_environment(self._launch_env(kind, alias))

    def _destination_config(self, identity: SwitchIdentity) -> Path:
        return self._config_dir(identity.destination_kind, identity.destination_alias)

    def _store_kind(self, config_dir: Path) -> StoreKind | None:
        """``"canonical"`` for a registered canonical directory (or one
        nested in it), ``"seat"`` for exactly a registered seat
        directory, ``None`` for anything else. The seat registry the
        switch itself runs on is consulted even when the account
        registry was composed against another one."""

        kind = self._accounts.kind_of(config_dir)
        if kind is not None:
            return kind
        target = _normalized_path(str(config_dir))
        for profile in self._registry.profiles:
            if _normalized_path(str(profile.config_dir)) == target:
                return "seat"
        return None

    def _assert_writable_seat_store(
        self, config_dir: Path, connection: Any | None = None
    ) -> None:
        """INFRA-388 B1 -- THE one predicate every credential-store WRITE
        (``write_access_only`` for adoption and mirror refresh,
        ``preserve``'s source, ``restore_preserved`` for a rollback)
        passes immediately before the mutating call: the target must be
        exactly a registered SEAT directory. Rule 3b
        (:meth:`_stored_login_source`) is deliberately not a caller and
        is not an exception to this (critique F9): it only READS a
        stored login and writes nothing anywhere, so there is no
        mutating call for this predicate -- or an invocation fence -- to
        guard. A registered canonical
        directory (or anything inside one) and any unregistered
        directory refuse ``canonical_store_protected`` -- zero writes.
        Canonical stores are read-only sources; their own native
        same-account renewal is performed by their own ``claude``
        process, never by this runtime.

        The ONE exception (INFRA-433 re-critique M2): the forced
        re-fetch's ACCESS-ONLY mirror into a Harness-owned scratch copy
        (:meth:`_prove_by_forced_refetch`) writes a directory that is by
        construction neither a canonical nor a seat store; it asserts
        exactly that (``_store_kind(scratch) is None`` and
        :func:`is_harness_scratch_dir`) instead, before anything is
        written.

        Sol correction c7fe139d packet 1: every mutating call site holds
        ``connection`` (adoption's and mirror refresh's
        ``write_access_only``, a rollback's ``restore_preserved``, the
        pre-write guard ``begin`` itself before opening a switch, and
        both of :meth:`_preserve_seat_credential`'s ``preserve`` calls --
        the rule-1 backup of the seat's own current credential and the
        rule-3 backup of the profile-mirrored source's) so THE SAME
        predicate also checks for an active credential-renewal
        invocation fence over this exact directory or seat alias,
        refusing the typed, zero-write ``renewal_in_progress`` before it
        mutates a store a fenced native invocation was validated
        against. This is correction c7fe139d packet 2: the two
        ``preserve`` call sites read the live config dir a renewal's
        fence protects and write the account-keyed vault, so they are
        fenced exactly like every other writer -- the vault write itself
        never reassigns what account ``config_dir`` is bound to, but the
        fence still has to run BEFORE it, not after. Closed (the
        independent reviewer's deferred finding on the correction that
        introduced this call: the two ``preserve`` call sites used to
        run this check in a SEPARATE, short transaction that committed
        before ``preserve`` ran, so a renewal's fence could still land
        in the gap): both call sites now hold ``connection``'s ``BEGIN
        IMMEDIATE`` open across the ``preserve`` call itself -- check,
        then ``preserve`` (bounded by the switch's own budget, exactly
        like every other mutating store call), then commit -- so the
        check and the write it guards share the SAME atomic section
        every other fenced writer already gets, and a renewal's own
        fence insertion (its own ``BEGIN IMMEDIATE`` on a different
        connection) is serialized after this transaction commits, never
        interleaved between the check and the write.
        :meth:`CredentialRenewal._create_snapshot`'s own ``preserve``
        call is unaffected: it calls ``CredentialStorePort.preserve``
        directly, never through ``AccountSwitch``, so it is never fenced
        against itself."""

        kind = self._store_kind(config_dir)
        if kind == "seat":
            if connection is not None:
                alias = None
                target = _normalized_path(str(config_dir))
                for profile in self._registry.profiles:
                    if _normalized_path(str(profile.config_dir)) == target:
                        alias = profile.alias
                        break
                _refuse_if_invocation_fenced(
                    connection,
                    alias_kind="seat",
                    alias=alias or "",
                    config_dir_fingerprint=_config_dir_fingerprint(config_dir),
                    now=self._now(),
                    origin="seat",
                )
            return
        if kind == "canonical":
            alias = self._accounts.alias_of("canonical", config_dir)
            raise AccountSwitchRefused(
                "canonical_store_protected",
                f"the credential store of canonical account {alias!r} is "
                "never written by an account switch (INFRA-388); nothing "
                "was written",
            )
        raise AccountSwitchRefused(
            "canonical_store_protected",
            "the credential store targeted for a write is not a registered "
            "seat directory; only a seat store is ever written -- nothing "
            "was written",
        )

    def _read_login_account(self, config_dir: Path) -> LoginAccount | None:
        reader = getattr(self._usage_cache, "read_login_account", None)
        if reader is not None:
            return reader(config_dir)
        uuid = self._usage_cache.read_login_account_uuid(config_dir)
        return None if uuid is None else LoginAccount(uuid, None)

    async def _probe_verified(
        self,
        kind: str,
        alias: str,
        *,
        budget: Deadline,
        role: str,
        require: bool,
    ) -> tuple[AccountIdentity, str | None]:
        """INFRA-388 B2 as corrected by 71a462c7 packet 1 and aligned
        with the live verification of 2026-09-19 -- THE causal identity
        verification: snapshot ``(kind, alias)``'s login artifact, run
        THIS operation's own bounded native turn under that directory
        (:class:`IdentityTurnPort` -- ``claude -p`` one turn, the only
        native run proven to rewrite the artifact and refresh the
        credential; ``auth status`` is passive and cannot), read the
        passive ``auth status`` identity (:meth:`_probe_account`:
        ``orgId``/``email``, ``configDirectory``, ``loggedIn``),
        snapshot the artifact again, and let the
        :class:`IdentityEvidencePort` decide whether the after-artifact
        was refreshed BY that turn (default rule:
        :class:`ProfileFetchedAtEvidence` -- a strictly advanced,
        non-future ``profileFetchedAt`` on a changed artifact; a stale
        artifact from the same second, a future-dated one, or one the
        turn left untouched is refused). Returns the passive probe's
        :class:`AccountIdentity` and the verified ``accountUuid``
        fingerprint. A turn that reports the directory NOT logged in
        refuses ``grant_revoked`` when the store holds a complete
        credential and ``account_identity_unverified`` otherwise; a turn
        that fails (error, timeout, no result) refuses
        ``account_identity_unverified``. No artifact at all returns
        ``None`` for the fingerprint when ``require`` is false (a seat
        with no login artifact) and refuses
        ``account_identity_unavailable`` otherwise; an unproven artifact
        refuses ``account_identity_unverified``. Zero writes either way.
        COST: one minimal model turn on the probed account -- this runs
        only at enrolment, switch and renewal boundaries, never per
        tick."""

        try:
            config_dir = self._config_dir(kind, alias)
        except ValueError as error:
            raise AccountSwitchRefused(
                "destination_unknown_alias", str(error)
            ) from error
        if kind == "canonical" or self._store_kind(config_dir) == "canonical":
            # INFRA-434 S1 (I1): never a native turn in a canonical store.
            return await self._probe_canonical_off_store(
                kind, alias, config_dir, budget=budget, role=role, require=require
            )
        before = await _under_budget(
            budget, self._identity_evidence.snapshot, config_dir
        )
        probe_started_at = self._now()
        turn = await _under_budget(
            budget, self._identity_turn.turn, self._probe_env(kind, alias)
        )
        origin = _origin_of_role(role)
        if turn.logged_in is False:
            stored = await _under_budget(
                budget, self._credential_store.read, config_dir
            )
            if _credential_complete(stored):
                raise AccountSwitchRefused(
                    "grant_revoked",
                    f"the {role}'s store ({kind} {alias!r}) holds a complete "
                    "credential but this operation's own bounded native turn "
                    "reports it not logged in: its grant is revoked; nothing "
                    "was written or deleted",
                    origin=origin,
                )
            raise AccountSwitchRefused(
                "account_identity_unverified",
                f"this operation's own bounded native turn under {kind} "
                f"{alias!r} reported the directory not logged in; the "
                f"{role}'s login artifact was not refreshed and its "
                "accountUuid is not trusted -- nothing was written",
                origin=origin,
            )
        if turn.logged_in is not True:
            raise AccountSwitchRefused(
                "account_identity_unverified",
                f"this operation's own bounded native turn under {kind} "
                f"{alias!r} did not complete ({turn.failure}); the {role}'s "
                "login artifact was not proven refreshed and its accountUuid "
                "is not trusted -- nothing was written",
                origin=origin,
            )
        resolved = await self._probe_account(alias, budget=budget, role=role, kind=kind)
        after = await _under_budget(
            budget, self._identity_evidence.snapshot, config_dir
        )
        if _profile_not_refetched(before, after):
            assert after is not None and after.login is not None
            account_uuid: str | None = await self._prove_by_forced_refetch(
                kind,
                alias,
                config_dir,
                after.login.account_uuid,
                budget=budget,
                role=role,
                origin=origin,
            )
            return resolved, _identity_fingerprint(account_uuid)
        try:
            account_uuid = self._identity_evidence.verified_account_uuid(
                before, after, probe_started_at=probe_started_at, now=self._now()
            )
        except IdentityUnverified as unverified:
            raise AccountSwitchRefused(
                "account_identity_unverified",
                f"the {role}'s login artifact ({kind} {alias!r}) was not "
                "proven refreshed by this operation's own bounded native turn "
                f"({unverified}); its accountUuid is not trusted -- nothing "
                "was written. To clear: log in again under that directory "
                f"(config-dir fingerprint {_config_dir_fingerprint(config_dir)}) "
                "and rerun `hermes-orchestrator account-switch "
                f"verify-account --kind {kind} --alias {alias}`",
                origin=origin,
            ) from None
        if account_uuid is None:
            if not require:
                return resolved, None
            raise AccountSwitchRefused(
                "account_identity_unavailable",
                f"the {role}'s login artifact ({kind} {alias!r}) names no "
                "account (.claude.json oauthAccount.accountUuid); a switch "
                "never fabricates an identity -- nothing was written",
                origin=origin,
            )
        return resolved, _identity_fingerprint(account_uuid)

    async def _probe_canonical_off_store(
        self,
        kind: str,
        alias: str,
        config_dir: Path,
        *,
        budget: Deadline,
        role: str,
        require: bool,
    ) -> tuple[AccountIdentity, str | None]:
        """INFRA-434 S1 -- invariant I1 (one refresh holder per grant):
        :meth:`_probe_verified` for a store the registry classifies as
        CANONICAL. No native turn ever runs under the canonical
        directory: a turn there refreshes an expired access token and
        writes the canonical Keychain item outside renewal's claim and
        fence. Instead:

        1. a stored access token that expires within
           :data:`CANONICAL_PROBE_MINIMUM_VALIDITY` refuses
           ``token_expiring_soon`` before ANY native command (the passive
           ``auth status`` included) -- the access-only copy below could
           not refresh it, and this probe must not;
        2. the canonical login artifact is read PASSIVELY; no artifact,
           or one naming no account, refuses
           ``account_identity_unavailable`` (``require``) exactly as the
           in-place rule did, or (``require`` false) answers the passive
           identity with no fingerprint;
        3. :meth:`_prove_by_forced_refetch` runs the ONE bounded turn in
           a Harness-owned scratch copy holding an ACCESS-ONLY mirror
           (no refresh grant: nothing can rotate) and the artifact with
           ``profileFetchedAt`` removed, so the client re-fetches and
           maps the stored token to its ``accountUuid``, which must equal
           the canonical artifact's. A scratch turn that reports the
           unexpired access token not logged in refuses ``grant_revoked``
           (the store holds a complete credential), exactly as the
           in-place turn did;
        4. the passive ``auth status`` read (:meth:`_probe_account`)
           gives the account identity, as before, after the turn.

        Zero writes to the canonical store and zero journal writes on
        every path; the scratch copy is always removed."""

        origin = _origin_of_role(role)
        # Critique 2: the expiry pre-check comes FIRST -- before any native
        # command at all, the passive ``auth status`` read included.
        stored = await _under_budget(budget, self._credential_store.read, config_dir)
        expires_at = _expires_at_datetime(stored) if stored else None
        if (
            expires_at is not None
            and expires_at - self._now() < CANONICAL_PROBE_MINIMUM_VALIDITY
        ):
            raise AccountSwitchRefused(
                "token_expiring_soon",
                f"the {role}'s canonical access token ({kind} {alias!r}) "
                "is expired or expires within "
                f"{CANONICAL_PROBE_MINIMUM_VALIDITY}; an identity probe never "
                "refreshes a canonical store (INFRA-434 I1) -- nothing was "
                "written. To clear: refresh it natively (credential renewal "
                "of a seat bound to it, or one operator-attended `claude` "
                "session under that directory, config-dir fingerprint "
                f"{_config_dir_fingerprint(config_dir)}), then rerun",
                origin=origin,
            )
        before = await _under_budget(
            budget, self._identity_evidence.snapshot, config_dir
        )
        artifact_uuid = (
            before.login.account_uuid
            if before is not None and before.login is not None
            else None
        )
        if not artifact_uuid:
            if not require:
                resolved = await self._probe_account(
                    alias, budget=budget, role=role, kind=kind
                )
                return resolved, None
            raise AccountSwitchRefused(
                "account_identity_unavailable",
                f"the {role}'s login artifact ({kind} {alias!r}) names no "
                "account (.claude.json oauthAccount.accountUuid); a switch "
                "never fabricates an identity -- nothing was written",
                origin=origin,
            )
        account_uuid = await self._prove_by_forced_refetch(
            kind,
            alias,
            config_dir,
            artifact_uuid,
            budget=budget,
            role=role,
            origin=origin,
            in_place_turn=False,
        )
        resolved = await self._probe_account(alias, budget=budget, role=role, kind=kind)
        return resolved, _identity_fingerprint(account_uuid)

    async def _prove_by_forced_refetch(
        self,
        kind: str,
        alias: str,
        config_dir: Path,
        artifact_account_uuid: str,
        *,
        budget: Deadline,
        role: str,
        origin: str | None,
        in_place_turn: bool = True,
    ) -> str:
        """INFRA-433 (security critique B1 of 9d63a29a): the store's turn
        completed but the native client did not re-fetch its profile (a
        fresh login's stamp is inside the client's 24h window), so the
        artifact's ``accountUuid`` was never mapped from the stored
        credential. This forces that mapping without touching the store:

        1. a Harness-owned scratch directory
           (``<refetch_scratch_root>/identity-refetch-<random>``) gets the
           store's ``.claude.json`` with ``profileFetchedAt`` removed
           (:class:`LoginArtifactCopier` -- the copier credential renewal
           snapshots with), so the client always re-fetches there, and an
           ACCESS-ONLY mirror of the store's post-turn credential (no
           refresh grant: nothing can rotate, so INFRA-388's one holder
           per refresh grant is untouched). A scratch keychain item that
           already holds anything is never written or deleted;
        2. ONE bounded turn runs under the scratch directory;
        3. the causal rule (:class:`ProfileFetchedAtEvidence`) must hold
           on the scratch copy and the re-fetched ``accountUuid`` must
           equal the store's artifact's, else ``account_identity_
           unverified``;
        4. in ``finally``, on success and every failure: the scratch
           directory's keychain item (only when this call wrote it) is
           deleted and, only once that delete is CONFIRMED, the directory
           itself (:func:`discard_harness_scratch`) -- a leftover
           directory is always the tombstone of its item.

        Re-critique I1: every proof first sweeps leftovers older than the
        verification budget (:meth:`_sweep_refetch_leftovers`), so
        rerunning ``verify-account`` is the clearing command for a copy a
        crash, a double cancel or a failed delete left behind.

        Returns the verified ``accountUuid``. Zero journal writes. COST:
        one extra minimal turn, only on this branch."""

        fingerprint = _config_dir_fingerprint(config_dir)

        lead = (
            "was not re-fetched by this operation's turn (a fresh profile), "
            "and"
            if in_place_turn
            else "is proven only off the canonical store (INFRA-434 I1), and"
        )

        def _refuse(detail: str) -> AccountSwitchRefused:
            return AccountSwitchRefused(
                "account_identity_unverified",
                f"the {role}'s login artifact ({kind} {alias!r}) {lead} "
                f"the forced profile re-fetch in a scratch copy {detail} -- "
                "nothing was written",
                origin=origin,
            )

        await self._sweep_refetch_leftovers()

        credential = await _under_budget(
            budget, self._credential_store.read, config_dir
        )
        if not credential or not credential.get("accessToken"):
            raise _refuse("had no credential to mirror: the store is unreadable")
        scratch = self._refetch_scratch_root.resolve() / (
            IDENTITY_REFETCH_SCRATCH_PREFIX + os.urandom(8).hex()
        )
        # Re-critique M2: the scratch write is the ONE credential-store
        # write that does not pass ``_assert_writable_seat_store`` -- so
        # it is never inside a canonical or a seat store.
        if self._store_kind(scratch) is not None or not is_harness_scratch_dir(
            scratch
        ):
            raise _refuse(
                "could not start: the scratch root lies inside a canonical "
                f"or seat store (config-dir fingerprint {fingerprint}); fix "
                "the state directory and rerun verify-account"
            )
        mirrored = False
        try:
            try:
                occupied = await _under_budget(
                    budget, self._credential_store.read, scratch
                )
                if not occupied:
                    self._refetch_scratch_root.mkdir(
                        parents=True, exist_ok=True, mode=0o700
                    )
                    await _under_budget(
                        budget, self._login_artifacts.copy, config_dir, scratch
                    )
            except AccountSwitchRefused:
                raise
            except (OSError, RuntimeError, ValueError):
                # Re-critique M3: typed, and the fingerprint -- never a path.
                raise _refuse(
                    "could not prepare the scratch copy (config-dir "
                    f"fingerprint {fingerprint}); rerun verify-account"
                ) from None
            if occupied:
                raise _refuse(
                    "could not start: the scratch directory's keychain item "
                    "already holds a credential (left untouched); rerun "
                    "verify-account"
                )
            scratch_before = await _under_budget(
                budget, self._identity_evidence.snapshot, scratch
            )
            mirrored = True
            try:
                await _mutate_under_budget(
                    budget,
                    self._credential_store.write_access_only,
                    scratch,
                    credential,
                )
            except (_CredentialWriteOutcomeUnknown, RuntimeError, OSError):
                raise _refuse(
                    "could not mirror the credential into the scratch copy; "
                    "rerun verify-account"
                ) from None
            started_at = self._now()
            scratch_env = {
                **self._probe_env(kind, alias),
                "CLAUDE_CONFIG_DIR": str(scratch),
            }
            turn = await _under_budget(budget, self._identity_turn.turn, scratch_env)
            if (
                not in_place_turn
                and turn.logged_in is False
                and _credential_complete(credential)
            ):
                # INFRA-434 S1: the canonical store's own (unexpired)
                # access token is refused by the server -- what the
                # in-place turn reported as ``grant_revoked``.
                raise AccountSwitchRefused(
                    "grant_revoked",
                    f"the {role}'s store ({kind} {alias!r}) holds a complete "
                    "credential but this operation's own bounded native turn "
                    "(on its access-only scratch copy) reports it not logged "
                    "in: its grant is revoked; nothing was written or deleted",
                    origin=origin,
                )
            if not turn.completed:
                raise _refuse(
                    f"did not complete ({turn.failure or 'not_logged_in'}); "
                    "rerun verify-account"
                )
            scratch_after = await _under_budget(
                budget, self._identity_evidence.snapshot, scratch
            )
            try:
                refetched = self._identity_evidence.verified_account_uuid(
                    scratch_before,
                    scratch_after,
                    probe_started_at=started_at,
                    now=self._now(),
                )
            except IdentityUnverified as unverified:
                raise _refuse(
                    f"was not re-fetched either ({unverified}): the native "
                    "client no longer re-fetches a profile without "
                    "profileFetchedAt, so logging in again will not clear "
                    "this -- the INFRA-433 rule needs updating for this "
                    "client version (claude --version)"
                ) from None
            if refetched != artifact_account_uuid:
                raise _refuse(
                    "shows the stored credential belongs to a different "
                    "account than the login artifact names; its accountUuid "
                    "is not trusted. To clear: log in again under that "
                    f"directory (config-dir fingerprint {fingerprint}) and "
                    "rerun `hermes-orchestrator account-switch "
                    f"verify-account --kind {kind} --alias {alias}`"
                )
            return refetched
        finally:
            # Re-critique I1(a)/(c): the directory goes only after a
            # confirmed delete; a cancel during cleanup cannot skip it.
            await discard_harness_scratch(
                scratch,
                deletes=(
                    (lambda: self._credential_store.delete_scratch(scratch),)
                    if mirrored
                    else ()
                ),
                discard=self._login_artifacts.discard,
            )

    async def _sweep_refetch_leftovers(self) -> None:
        """INFRA-433 re-critique I1(b): the clearing command for a forced
        re-fetch scratch copy a SIGKILL, a double cancel or a failed
        keychain delete left behind is simply rerunning
        ``verify-account``: every proof first removes each
        ``identity-refetch-*`` directory older than the longest
        verification budget (no live proof can still own it) -- its
        keychain item first, then, once that delete is confirmed, the
        directory. Failures are left for the next run; never a refusal."""

        root = self._refetch_scratch_root.resolve()
        cutoff = time.time() - self._adoption_poll_deadline_seconds
        try:
            entries = [
                entry
                for entry in root.iterdir()
                if entry.name.startswith(IDENTITY_REFETCH_SCRATCH_PREFIX)
                and entry.is_dir()
                and not entry.is_symlink()
                and entry.stat().st_mtime < cutoff
            ]
        except OSError:
            return
        for entry in entries:
            if self._store_kind(entry) is not None or not is_harness_scratch_dir(entry):
                continue
            await discard_harness_scratch(
                entry,
                deletes=(
                    lambda entry=entry: self._credential_store.delete_scratch(entry),
                ),
                discard=self._login_artifacts.discard,
            )

    async def _client_version(
        self, kind: str, alias: str, budget: Deadline
    ) -> str | None:
        """INFRA-433 (security critique I4): the native client version,
        read once per verification through the identity turn port's
        optional ``client_version`` (``claude --version``, passive) and
        journaled on the binding event. ``None`` when the port has no
        such read or it fails -- never a refusal of its own."""

        reader = getattr(self._identity_turn, "client_version", None)
        if not callable(reader):
            return None
        try:
            value = await _under_budget(budget, reader, self._probe_env(kind, alias))
        except AccountSwitchRefused:
            raise
        except Exception:  # a version read never decides a verification
            return None
        return value if isinstance(value, str) and value else None

    @staticmethod
    def _require_canonical_complete(
        kind: str,
        credential: Mapping[str, Any] | None,
        label: str,
        *,
        origin: str | None = "destination",
    ) -> None:
        """Correction 71a462c7 packet 1: a CANONICAL store is verified or
        used as a source only while it holds a COMPLETE credential (a
        refresh grant beside the access token): an access-only canonical
        store is a mirror of something else, never an enrolled account.
        Refuses ``canonical_credential_incomplete`` with zero writes for
        a readable, non-revoked canonical store without a refresh grant;
        unreadable/revoked shapes are the caller's own refusals."""

        if kind != "canonical" or credential is None or _revoked_shape(credential):
            return
        if not _credential_complete(credential):
            raise AccountSwitchRefused(
                "canonical_credential_incomplete",
                f"{label}'s credential store holds an access token but no "
                "refresh grant; a canonical account must hold a complete, "
                "natively renewable credential -- nothing was written",
                origin=origin,
            )

    def _journal_alias_binding(
        self,
        connection: Any,
        *,
        kind: str,
        alias: str,
        account_uuid_fingerprint: str,
        account_fingerprint: str | None,
        reason: str,
        previous_account_uuid_fingerprint: str | None = None,
        extra: Mapping[str, Any] | None = None,
        account_alias: str | None = None,
        cell_id: str | None = None,
        session_id: str | None = None,
    ) -> None:
        """INFRA-388 B3: THE one ``account_alias.bound`` writer, inside
        the caller's transaction.

        INFRA-587 S587-A: the payload also names the ``accounts.yaml``
        alias the bound identity belongs to (``account_alias``) and, for
        a switch bind, the ``cell_id``/``session_id`` it was granted on.
        They are additive and descriptive (``None`` when unknown, and
        absent on rows written before INFRA-587): identity is still the
        UUID/credential/directory fingerprints alone.

        Sol correction c7fe139d packet 1: refuses the typed, zero-write
        ``renewal_in_progress`` FIRST, on this SAME ``connection``, when
        an active credential-renewal invocation fence covers this alias
        or the directory it is bound to -- this is the exact writer
        Sol's repro appended an ``account_alias.bound`` row through
        (a bind/verify/manual-login-supersede landing after the
        renewal's last fresh read but before its native invocation)."""

        _refuse_if_invocation_fenced(
            connection,
            alias_kind=kind,
            alias=alias,
            now=self._now(),
            config_dir_fingerprint=_config_dir_fingerprint(
                self._config_dir(kind, alias)
            ),
        )
        self._events.append(
            connection,
            EventInput(
                event_type=_ALIAS_BOUND,
                aggregate_type=_ALIAS_AGGREGATE_TYPE,
                aggregate_id=_alias_aggregate_id(kind, alias),
                payload={
                    "kind": kind,
                    "alias": alias,
                    "account_uuid_fingerprint": account_uuid_fingerprint,
                    "account_fingerprint": account_fingerprint,
                    "config_dir_fingerprint": _config_dir_fingerprint(
                        self._config_dir(kind, alias)
                    ),
                    "reason": reason,
                    "previous_account_uuid_fingerprint": (
                        previous_account_uuid_fingerprint
                    ),
                    "account_alias": account_alias,
                    "cell_id": cell_id,
                    "session_id": session_id,
                    **dict(extra or {}),
                },
            ),
        )

    def _check_canonical_alias_binding(
        self, connection: Any, alias: str, account_uuid_fingerprint: str
    ) -> None:
        """Inside the caller's write transaction: compare the verified
        UUID of canonical ``alias`` with its durable binding. Bound to
        the same account -> returns (nothing to journal); never bound ->
        ``alias_unbound`` (critique F6: a switch never binds a canonical
        alias implicitly -- only an explicit ``verify-account --kind
        canonical`` does, so a wrongly enrolled directory can never be
        adopted from silently; zero writes); bound to a DIFFERENT
        account -> ``alias_reassigned`` (zero writes)."""

        existing = _latest_alias_binding(connection, "canonical", alias)
        if existing is None:
            raise AccountSwitchRefused(
                "alias_unbound",
                f"canonical account {alias!r} has never been verified; run "
                "verify-account --kind canonical --alias "
                f"{alias} before switching onto it -- nothing was written",
            )
        recorded = str(existing.payload.get("account_uuid_fingerprint") or "")
        if recorded == account_uuid_fingerprint:
            return
        raise AccountSwitchRefused(
            "alias_reassigned",
            f"canonical account {alias!r} is bound to a different account "
            "than its store now verifies as; nothing was written -- an "
            "operator must reassign it explicitly with a journaled reason "
            "(verify-account --reassign --reason ...)",
        )

    async def _expect_seat_store(
        self,
        identity: SwitchIdentity,
        expected_versions: Sequence[str | None],
        *,
        budget: Deadline,
        context: str,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """THE uniform live-store reconciliation every pending write runs
        before it writes (INFRA-388, operator requirement 2): read the
        LIVE seat store and return ``(credential, version)`` when its
        version is one of ``expected_versions``. Otherwise, when the
        store holds a COMPLETE credential (a refresh grant -- something
        this runtime never writes into a seat store; the shape of a
        manual native login), raise :class:`_LoginDetected` so the
        enclosing transaction rolls back with zero writes and the entry
        point supersedes the stale intent. Any other mismatch is left to
        the caller's own typed refusal (``seat_store_changed`` etc.)."""

        seat_config = self._registry.get(identity.source_alias).config_dir
        live = await _under_budget(budget, self._credential_store.read, seat_config)
        version = _live_version(live)
        if version in expected_versions:
            return live, version
        if live is not None and _credential_complete(live):
            raise _LoginDetected(live, context=context)
        return live, version

    async def _require_written_seat_version(
        self,
        identity: SwitchIdentity,
        written_version: str | None,
        *,
        budget: Deadline,
        context: str,
        switch_id: str | None = None,
    ) -> None:
        """Sol correction b1781394 packet 2 -- THE post-effect read of a
        seat-store write, run after the external write and BEFORE its
        receipt is journaled (same short transaction): the live seat
        store must read back as exactly ``written_version``. A COMPLETE
        credential there is a login that landed over the write --
        :class:`_LoginDetected` (the transaction rolls back with no
        receipt; the pending intent is superseded by the login); any
        other content refuses ``seat_store_changed`` with no receipt --
        the intent stays pending and the next transition reconciles the
        LIVE store against it. A receipt is therefore never journaled
        for a version that is not actually there."""

        _live, live_version = await self._expect_seat_store(
            identity, [written_version], budget=budget, context=context
        )
        if live_version != written_version:
            raise AccountSwitchRefused(
                "seat_store_changed",
                "the seat's live credential store did not read back as the "
                "credential this step just wrote (a third-party write landed "
                "on top of it); no receipt was journaled -- the write-ahead "
                "intent stays pending and the next resume, abandon or "
                "refresh_mirror reconciles the live store against it",
                switch_id=switch_id,
            )

    async def _require_seat_store_version(
        self,
        identity: SwitchIdentity,
        expected_version: str | None,
        *,
        budget: Deadline,
        context: str,
        detail: str,
    ) -> None:
        """:meth:`_expect_seat_store` for exactly one expected version,
        refusing ``seat_store_changed`` (``detail``) on any other
        non-login contents. Critique F4: called immediately before each
        ``write_access_only`` -- AFTER the native probe subprocess that
        precedes the write -- so a login landing inside that 1-3 s probe
        window is caught (``_LoginDetected``) instead of overwritten."""

        _live, live_version = await self._expect_seat_store(
            identity, [expected_version], budget=budget, context=context
        )
        if live_version != expected_version:
            raise AccountSwitchRefused("seat_store_changed", detail)

    @staticmethod
    def _frozen_seat_login(events: list[EventRecord]) -> str | None:
        """The seat's own server-verified account UUID fingerprint frozen
        at ``destination_verified`` -- only when the seat held a COMPLETE
        credential of its own there (an access-only mirror's identity is
        a ``bound`` row's, and a complete credential appearing over a
        mirror is always a login). ``None`` otherwise."""

        verified = next(
            (
                e
                for e in events
                if e.event_type == "account_switch.destination_verified"
            ),
            None,
        )
        if verified is None or not verified.payload.get("seat_credential_complete"):
            return None
        return str(verified.payload.get("seat_account_uuid_fingerprint") or "") or None

    async def _supersede_by_login(
        self, switch_id: str, identity: SwitchIdentity, detected: _LoginDetected
    ) -> AccountSwitchOutcome:
        """INFRA-388 (operator requirements 1-4): honour a verified manual
        seat login found by :meth:`_expect_seat_store`.

        The seat's identity is proven FRESH (a native probe under the
        seat directory plus the verified-UUID rule) -- an unverifiable
        login is NOT superseded: the typed ``seat_store_changed`` refusal
        stands, the intent stays pending, and nothing is written. When
        verified, ONE transaction (linkage proof + revision CAS) journals
        ``account_switch.superseded_by_login`` (which closes every
        pending intent), a seat ``account_alias.bound`` rebind to the
        verified account (kind ``seat`` only -- a canonical alias is
        never rebound by a seat login), and ``account_switch.abandoned``
        -- so the seat keeps working on its new login with the dispatch
        fence lifted. The seat store is never written; no canonical store
        is touched. An account with no canonical enrolment is bound all
        the same (verified-but-unknown is fine; nothing is auto-enrolled).
        Raises the typed ``seat_store_changed_by_login`` refusal with
        ``terminal="abandoned"``.

        Critique F5 -- NOT every complete credential of an unexpected
        version is a login. When the fresh verified UUID equals the
        seat's OWN account frozen at ``destination_verified`` (the seat
        held a complete credential of its own there) and the switch has
        not adopted the store yet, the seat's own running ``claude``
        process rotated its token natively: the stale write is refused
        ``source_credential_rotated`` with ZERO writes -- no supersede
        row, no ``manual_login`` rebind, no abandonment; the switch
        stays open (abandon closes it with nothing to restore; a new
        switch verifies the fresh version). Once the store IS adopted a
        complete credential can only come from the native client's
        login flow (the runtime never writes a refresh grant into a
        seat), so the login path stands whatever the UUID; a DIFFERENT
        verified UUID is always a login."""

        budget = _new_deadline(self._adoption_poll_deadline_seconds, self._monotonic)
        seat_config = self._registry.get(identity.source_alias).config_dir
        detected_version = _live_version(detected.live)
        detected_grant_version = _grant_version(detected.live)
        try:
            seat_identity, verified = await self._probe_verified(
                "seat", identity.source_alias, budget=budget, role="seat", require=True
            )
        except AccountSwitchRefused as unverified:
            raise _UnverifiedLoginRefused(
                "the seat's live credential store holds a complete credential "
                "this switch never wrote, but its identity could not be "
                f"verified ({unverified.reason}); nothing was written and the "
                "switch stays open. To clear: once the seat's login works, "
                "run `hermes-orchestrator account-switch resume "
                f"--switch-id {switch_id}` again (a verified login settles "
                "the switch); or close it over that login with "
                "`hermes-orchestrator account-switch abandon --switch-id "
                f"{switch_id} --by <you> --reason <why>` (it restores "
                "nothing over the login and rebinds nothing)",
                switch_id=switch_id,
                probe_reason=unverified.reason,
            ) from unverified
        assert verified is not None
        uuid_fingerprint = verified
        # Correction 71a462c7 packet 2: the evidence is re-read AFTER the
        # probe (which may itself mutate a store) -- the login this
        # supersede journals must be exactly the credential detected AND
        # the one the probe verified; a store that moved again refuses
        # with zero writes and the pending intent stays for the next
        # resume to detect the newer login.
        self._require_seat_login_unchanged(
            seat_config,
            await _under_budget(budget, self._credential_store.read, seat_config),
            expected_version=detected_version,
            expected_uuid_fingerprint=uuid_fingerprint,
            switch_id=switch_id,
            expected_grant_version=detected_grant_version,
        )
        events = self._switch_events(switch_id)
        settled_as = _terminal_event(events)
        if (
            settled_as is None
            and not _store_currently_adopted(events)
            and self._frozen_seat_login(events) == uuid_fingerprint
        ):
            raise AccountSwitchRefused(
                "source_credential_rotated",
                "the seat's live credential store holds a complete credential "
                "of its OWN verified account at a version this switch never "
                f"froze ({detected.context}): the seat rotated its token "
                "natively, not a login -- the stale write was refused with "
                "zero writes and the switch stays open; abandon it (nothing "
                "was adopted, nothing is restored) with `hermes-orchestrator "
                "account-switch abandon --switch-id "
                f"{switch_id} --by <you> --reason <why>` and begin a new "
                "switch against the rotated credential",
                switch_id=switch_id,
            )
        previous = _latest_alias_binding(self._database, "seat", identity.source_alias)
        previous_uuid = (
            str(previous.payload.get("account_uuid_fingerprint") or "") or None
            if previous is not None
            else None
        )
        pending = (
            _pending_adopt_intent(events) is not None
            or _pending_rollback(events) is not None
            or _pending_mirror_refresh_intent(events) is not None
        )
        already_bound = previous_uuid == uuid_fingerprint
        if settled_as is None and uuid_fingerprint == self._frozen_destination_login(
            events
        ):
            # INFRA-535 A2: the login IS the destination account frozen at
            # ``destination_verified`` -- the seat now runs exactly what
            # this switch set out to give it, so the switch settles as
            # completed instead of being abandoned.
            return await self._complete_by_login(
                switch_id,
                identity,
                events,
                detected=detected,
                uuid_fingerprint=uuid_fingerprint,
                account_fingerprint=seat_identity.fingerprint(),
                previous_uuid=previous_uuid,
                rebind=not already_bound,
                expected_version=detected_version,
                expected_grant_version=detected_grant_version,
                budget=budget,
            )
        if settled_as == "abandoned" or (
            settled_as == "completed" and not pending and already_bound
        ):
            # Already settled and nothing left to close or rebind (an
            # abandoned switch -- this very supersede replayed -- or a
            # completed one whose seat is already bound to this login):
            # a zero-write replay, never a second journal.
            raise AccountSwitchRefused(
                "seat_store_changed_by_login",
                "the seat's live credential store holds a complete credential "
                f"written by a manual login and the switch is already "
                f"{settled_as}; nothing was written",
                switch_id=switch_id,
                terminal=settled_as,
            )
        try:
            with self._database.transaction() as connection:
                prove_seat_linkage_in(connection, identity.linkage)
                _cas_switch_revision(connection, switch_id, events)
                # Correction 71a462c7 packet 2: the exact version and
                # verified UUID are compared once more IMMEDIATELY before
                # the dependent journal rows, under the write lock.
                self._require_seat_login_unchanged(
                    seat_config,
                    await _under_budget(
                        budget, self._credential_store.read, seat_config
                    ),
                    expected_version=detected_version,
                    expected_uuid_fingerprint=uuid_fingerprint,
                    switch_id=switch_id,
                    expected_grant_version=detected_grant_version,
                )
                # A COMPLETED switch is never abandoned: its pending
                # mirror-refresh intent is closed and the seat rebound;
                # an OPEN switch is additionally abandoned.
                self._journal_superseded_by_login(
                    connection,
                    switch_id,
                    identity,
                    detected=detected,
                    uuid_fingerprint=uuid_fingerprint,
                    account_fingerprint=seat_identity.fingerprint(),
                    previous_uuid=previous_uuid,
                    rebind=not already_bound,
                    abandon=settled_as is None,
                )
                # Correction b1781394 packet 2 -- the post-effect read:
                # the rows above are this supersede's effect; the seat
                # store is read ONCE MORE before they commit, so a login
                # landing after the pre-effect comparison rolls them back
                # (zero rows) instead of committing a stale rebind.
                self._require_seat_login_unchanged(
                    seat_config,
                    await _under_budget(
                        budget, self._credential_store.read, seat_config
                    ),
                    expected_version=detected_version,
                    expected_uuid_fingerprint=uuid_fingerprint,
                    switch_id=switch_id,
                    expected_grant_version=detected_grant_version,
                )
        except _SwitchSettled as settled:
            terminal = _terminal_event(settled.events)
            raise AccountSwitchRefused(
                "seat_store_changed_by_login",
                "the seat's live credential store holds a complete credential "
                "written by a manual login; a competing transition settled the "
                f"switch ({terminal}) first and nothing was written",
                switch_id=switch_id,
                terminal=terminal,
            ) from None
        raise AccountSwitchRefused(
            "seat_store_changed_by_login",
            "the seat's live credential store holds a complete credential "
            "written by a manual login, not by this switch; the pending "
            "intent was superseded, the seat alias rebound to the verified "
            "login"
            + (
                " (a different account than this switch's destination) and "
                "the switch abandoned"
                if settled_as is None
                else " (the switch stays completed)"
            )
            + " -- the store was left exactly as found, nothing was restored "
            "over the login and no canonical store was touched. The switch is "
            "settled; nothing further is needed",
            switch_id=switch_id,
            terminal=settled_as or "abandoned",
        )

    @staticmethod
    def _frozen_destination_login(events: list[EventRecord]) -> str | None:
        """The destination's server-verified account UUID fingerprint
        frozen at ``destination_verified``; ``None`` before it."""

        verified = next(
            (
                e
                for e in events
                if e.event_type == "account_switch.destination_verified"
            ),
            None,
        )
        if verified is None:
            return None
        value = verified.payload.get("destination_account_uuid_fingerprint")
        return str(value) if value else None

    async def _complete_by_login(
        self,
        switch_id: str,
        identity: SwitchIdentity,
        events: list[EventRecord],
        *,
        detected: _LoginDetected,
        uuid_fingerprint: str,
        account_fingerprint: str,
        previous_uuid: str | None,
        rebind: bool,
        expected_version: str | None,
        expected_grant_version: str | None,
        budget: Deadline,
    ) -> AccountSwitchOutcome:
        """INFRA-535 A2: settle an OPEN switch as completed because a
        verified out-of-band login put the destination account (the
        exact UUID fingerprint frozen at ``destination_verified``) into
        the seat store.

        ONE transaction, under the exact seat-linkage proof and the
        revision CAS, with the live login re-compared before and after
        the rows (as :meth:`_supersede_by_login` does): the
        ``superseded_by_login`` marker (closes every pending intent;
        ``switch_outcome: completed``), the seat alias rebind
        (``manual_login``), the ``handoff_required`` -> ``active`` cell
        CAS, the rotation-queue clear, and ``account_switch.completed``
        (``settled_by: manual_login``). The seat store is never written
        and no canonical store is touched. No ``account_switch.bound``
        row: the seat holds its own login now, not a mirror, and the
        alias rebind records which account it runs.

        A competing terminal transition that won the CAS first makes
        this a zero-write replay of that settled state."""

        seat_config = self._registry.get(identity.source_alias).config_dir
        now = self._now()

        async def _login_still_there() -> None:
            self._require_seat_login_unchanged(
                seat_config,
                await _under_budget(budget, self._credential_store.read, seat_config),
                expected_version=expected_version,
                expected_uuid_fingerprint=uuid_fingerprint,
                switch_id=switch_id,
                expected_grant_version=expected_grant_version,
            )

        try:
            with self._database.transaction() as connection:
                current_cell_state = prove_seat_linkage_in(
                    connection, identity.linkage, state_reason="cell_state_changed"
                )
                _cas_switch_revision(connection, switch_id, events)
                await _login_still_there()
                self._journal_superseded_by_login(
                    connection,
                    switch_id,
                    identity,
                    detected=detected,
                    uuid_fingerprint=uuid_fingerprint,
                    account_fingerprint=account_fingerprint,
                    previous_uuid=previous_uuid,
                    rebind=rebind,
                    abandon=False,
                    switch_outcome="completed",
                )
                if current_cell_state == "handoff_required":
                    # The linkage proof above read this row inside the
                    # same BEGIN IMMEDIATE, so this update always lands.
                    connection.execute(
                        "UPDATE project_cells SET state = 'active', "
                        "updated_at = ? WHERE cell_id = ? AND session_id = ? "
                        "AND profile_alias = ? AND state = 'handoff_required'",
                        (
                            now.isoformat(),
                            identity.cell_id,
                            identity.session_id,
                            identity.source_alias,
                        ),
                    )
                self._rotation_queue(connection, identity.cell_id)
                self._events.append(
                    connection,
                    EventInput(
                        event_type="account_switch.completed",
                        aggregate_type="account_switch",
                        aggregate_id=switch_id,
                        payload={
                            "seat_alias": identity.source_alias,
                            "destination_alias": identity.destination_alias,
                            "cell_id": identity.cell_id,
                            "settled_by": "manual_login",
                            "account_uuid_fingerprint": uuid_fingerprint,
                            "live_credential_version": expected_version,
                        },
                    ),
                )
                await _login_still_there()
        except _SwitchSettled as settled:
            outcome = self._settled_outcome(switch_id, identity, settled.events)
            assert outcome is not None
            return outcome
        return AccountSwitchOutcome(
            ok=True,
            switch_id=switch_id,
            phase="completed",
            seat_alias=identity.source_alias,
            destination_alias=identity.destination_alias,
            cell_id=identity.cell_id,
            replay=False,
            detail=_completion_detail(self._switch_events(switch_id)),
        )

    def _require_seat_login_unchanged(
        self,
        config_dir: Path,
        live: Mapping[str, Any] | None,
        *,
        expected_version: str | None,
        expected_uuid_fingerprint: str,
        switch_id: str,
        expected_grant_version: str | None = None,
    ) -> None:
        """Correction 71a462c7 packet 2, the login-supersede half of the
        expected-version protocol: the live seat store must still be a
        COMPLETE credential of exactly ``expected_version`` (the one
        detected; correction b1781394 packet 1: and exactly its grant
        shape, ``expected_grant_version``) and its login artifact must
        still name the account the probe verified; otherwise
        ``credential_changed_since_probe`` (origin ``seat``) with zero
        writes (the pending intent stays; the next resume detects the
        newer contents)."""

        self._require_store_unchanged_since_probe(
            config_dir,
            live,
            expected_version=expected_version,
            expected_uuid_fingerprint=expected_uuid_fingerprint,
            require_complete=True,
            expected_grant_version=expected_grant_version,
            origin="seat",
            detail=(
                "the seat's live credential store or login artifact changed "
                "again between the detection of a manual login and its "
                "verification; nothing was written, no alias was rebound and "
                "the pending intent stays journaled -- resume re-detects the "
                "current contents"
            ),
            switch_id=switch_id,
        )

    def _require_store_unchanged_since_probe(
        self,
        config_dir: Path,
        live: Mapping[str, Any] | None,
        *,
        expected_version: str | None,
        expected_uuid_fingerprint: str,
        require_complete: bool,
        detail: str,
        switch_id: str | None = None,
        expected_grant_version: str | None = None,
        origin: str | None = None,
    ) -> None:
        """Correction 71a462c7 packet 2: the live store ``live`` (read by
        the caller at its commit boundary) must hold exactly
        ``expected_version`` (complete when ``require_complete``) and
        ``config_dir``'s login artifact must still name
        ``expected_uuid_fingerprint``; otherwise the typed
        ``credential_changed_since_probe`` refusal, zero writes.
        Correction b1781394 packet 1: with ``expected_grant_version``
        the compared state includes the refresh-grant shape
        (:func:`_grant_version`) -- a refresh grant removed or replaced
        beside an unchanged access token is drift too."""

        login = self._read_login_account(config_dir)
        if (
            live is None
            or (require_complete and not _credential_complete(live))
            or _live_version(live) != expected_version
            or (
                expected_grant_version is not None
                and _grant_version(live) != expected_grant_version
            )
            or login is None
            or _identity_fingerprint(login.account_uuid) != expected_uuid_fingerprint
        ):
            raise AccountSwitchRefused(
                "credential_changed_since_probe",
                detail,
                switch_id=switch_id,
                origin=origin,
            )

    def _journal_superseded_by_login(
        self,
        connection: Any,
        switch_id: str,
        identity: SwitchIdentity,
        *,
        detected: _LoginDetected,
        uuid_fingerprint: str,
        account_fingerprint: str,
        previous_uuid: str | None,
        rebind: bool,
        abandon: bool,
        switch_outcome: str | None = None,
    ) -> None:
        """The coupled rows of a login supersede, on the caller's
        transaction: the supersede marker (closes every pending intent),
        the seat alias rebind (``rebind``) and, for an open switch, the
        abandonment (``abandon``). ``switch_outcome`` (INFRA-535) records
        how the marker settled the switch: ``abandoned``, ``completed``
        (the login is the destination) or ``unchanged`` (it was already
        completed)."""

        if switch_outcome is None:
            switch_outcome = "abandoned" if abandon else "unchanged"

        self._events.append(
            connection,
            EventInput(
                event_type=_SUPERSEDED_BY_LOGIN,
                aggregate_type="account_switch",
                aggregate_id=switch_id,
                payload={
                    "seat_alias": identity.source_alias,
                    "destination_alias": identity.destination_alias,
                    "destination_kind": identity.destination_kind,
                    "context": detected.context,
                    "live_credential_version": _live_version(detected.live),
                    "account_uuid_fingerprint": uuid_fingerprint,
                    "account_fingerprint": account_fingerprint,
                    "switch_outcome": switch_outcome,
                },
            ),
        )
        if rebind:
            self._journal_alias_binding(
                connection,
                kind="seat",
                alias=identity.source_alias,
                account_uuid_fingerprint=uuid_fingerprint,
                account_fingerprint=account_fingerprint,
                reason="manual_login",
                previous_account_uuid_fingerprint=previous_uuid,
                extra={"superseded_switch_id": switch_id},
                # A manual login's account is whatever was logged into:
                # no accounts.yaml alias is known, so none is claimed.
                cell_id=identity.cell_id,
                session_id=identity.session_id,
            )
        if abandon:
            self._journal_abandoned(
                connection,
                switch_id,
                identity,
                by="account_switch",
                reason="seat_store_changed_by_login",
            )

    # -- public entry points -----------------------------------------

    def _refuse_granted_cell(self, cell_id: str) -> None:
        """INFRA-587: a granted cell is never switched (zero writes).

        Any grant refuses, whichever account it names, and there is no
        revoke: the refusal clears only when the usage limit resets or
        the operator grants a different account and relaunches the seat.
        Only :meth:`execute` calls this: a switch already open for the
        cell finishes through :meth:`resume`, which never does."""

        # Lazy: ``account_credentials`` is a leaf this module need not
        # load for an ungranted fleet.
        from hermes_orchestrator.account_credentials import (
            current_grant,
            granted_cell_switch_detail,
        )

        grant = current_grant(self._database, cell_id)
        if grant is None:
            return
        raise AccountSwitchRefused("cell_has_grant", granted_cell_switch_detail(grant))

    async def execute(
        self,
        *,
        cell_id: str,
        session_id: str,
        worker_generation: int,
        source_alias: str,
        destination_alias: str,
        destination_kind: str = "seat",
    ) -> AccountSwitchOutcome:
        """Begin (or, for an identical live identity, continue) a switch.

        Phase 1 (prove) and the identity pre-conditions of phase 2
        (fence) run before any write; a refusal there leaves the
        database byte-identical to how it was found.

        Critique F4: the seat's real account is probed (off the event
        loop, under this attempt's one ``Deadline``) BEFORE the fence,
        so :meth:`_begin` refuses ``store_in_use`` for a second seat of
        an account another open switch is preserving/restoring with
        zero writes -- no ``begun`` row, no fenced cell, dispatch and
        rotation untouched.
        """

        linkage = _prove_seat(
            self._database,
            cell_id=cell_id,
            session_id=session_id,
            worker_generation=worker_generation,
            source_alias=source_alias,
        )
        self._refuse_granted_cell(cell_id)
        # Packet 4e / critique F1: ONE end-to-end deadline for this
        # attempt, from this first identity probe through bind.
        budget = _new_deadline(self._adoption_poll_deadline_seconds, self._monotonic)
        store_kind_of(destination_kind)
        if destination_kind == "canonical":
            # INFRA-388 B3, read-only pre-check before the fence: a
            # canonical alias whose login artifact already names a
            # DIFFERENT account than its durable binding can only ever
            # refuse ``alias_reassigned`` at verification -- refuse it
            # here with zero writes (no ``begun`` row, no fenced cell).
            # The verified comparison runs again in ``_verify_destination``.
            binding = _latest_alias_binding(
                self._database, "canonical", destination_alias
            )
            try:
                login = self._read_login_account(
                    self._config_dir("canonical", destination_alias)
                )
            except ValueError as error:
                raise AccountSwitchRefused(
                    "destination_unknown_alias", str(error)
                ) from error
            if binding is None:
                # Critique F6: a canonical alias is bound ONLY by an
                # explicit ``verify-account --kind canonical``; a switch
                # never binds one implicitly (a wrongly enrolled directory
                # would otherwise be adopted from silently). Zero writes.
                raise AccountSwitchRefused(
                    "alias_unbound",
                    f"canonical account {destination_alias!r} has never been "
                    "verified; run verify-account --kind canonical --alias "
                    f"{destination_alias} before switching onto it -- nothing "
                    "was written",
                )
            if (
                login is not None
                and str(binding.payload.get("account_uuid_fingerprint") or "")
                != _identity_fingerprint(login.account_uuid)
            ):
                raise AccountSwitchRefused(
                    "alias_reassigned",
                    f"canonical account {destination_alias!r}'s login artifact "
                    "names a different account than the alias is bound to; "
                    "nothing was written -- an operator must reassign it "
                    "explicitly with a journaled reason",
                )
            # Correction 71a462c7 packet 1: an access-only canonical store
            # is refused before the fence (zero events); verification
            # proves it again after the fence.
            self._require_canonical_complete(
                "canonical",
                await _under_budget(
                    budget,
                    self._credential_store.read,
                    self._config_dir("canonical", destination_alias),
                ),
                f"canonical account {destination_alias!r}",
            )
        # INFRA-388 B2: the seat's causally verified UUID, when it holds a
        # complete credential of its own (a mirror's identity is the
        # durable ``bound`` row's; a seat with no login artifact has none).
        seat_account, seat_uuid_fingerprint = await self._probe_seat(
            source_alias, budget=budget
        )
        nonce = self._nonce_factory()
        switch_id = _switch_id_for(
            cell_id=cell_id,
            session_id=session_id,
            worker_generation=worker_generation,
            source_alias=source_alias,
            destination_alias=destination_alias,
            nonce=nonce,
        )
        self._begin(
            switch_id,
            cell_id=cell_id,
            session_id=session_id,
            worker_generation=worker_generation,
            source_alias=source_alias,
            destination_alias=destination_alias,
            nonce=nonce,
            linkage=linkage,
            seat_account_fingerprint=seat_account.fingerprint(),
            seat_account_uuid_fingerprint=seat_uuid_fingerprint,
            destination_kind=destination_kind,
        )
        return await self._advance_honouring_logins(switch_id, budget=budget)

    async def _probe_seat(
        self, seat_alias: str, *, budget: Deadline
    ) -> tuple[AccountIdentity, str | None]:
        """The seat's fresh probe identity and its account UUID
        fingerprint: causally verified from its login artifact around
        THIS operation's probe when the seat store holds a complete
        credential (INFRA-388 B2, correction 71a462c7 packet 1); the
        newest ``bound`` row's (UUID preferred) when it holds one of
        this module's access-only mirrors; ``None`` when neither source
        names one."""

        seat_config = self._registry.get(seat_alias).config_dir
        live = await _under_budget(budget, self._credential_store.read, seat_config)
        if _credential_complete(live):
            return await self._probe_verified(
                "seat", seat_alias, budget=budget, role="seat", require=False
            )
        resolved = await self._probe_account(seat_alias, budget=budget, role="seat")
        prior = _latest_bound_for_seat(self._database, seat_alias)
        if prior is None:
            return resolved, None
        value = prior.get("account_uuid_fingerprint")
        return resolved, (str(value) if value else None)

    async def _advance_honouring_logins(
        self, switch_id: str, *, budget: Deadline | None = None
    ) -> AccountSwitchOutcome:
        """:meth:`_advance`, with a :class:`_LoginDetected` raised by any
        phase's live-store reconciliation turned into the durable
        supersede (INFRA-388)."""

        try:
            return await self._advance(switch_id, budget=budget)
        except _LoginDetected as detected:
            identity = self._identity_from_events(self._switch_events(switch_id))
            return await self._supersede_by_login(switch_id, identity, detected)

    async def resume(self, switch_id: str) -> AccountSwitchOutcome:
        """Re-prove identity and continue ``switch_id`` from whatever it
        last durably completed. A switch with no ``account_switch.begun``
        row raises :class:`ValueError` -- there is nothing to resume.

        Critique F5: two resumes racing on one switch serialize on each
        phase's revision CAS. At a NON-terminal phase
        (``destination_verified`` / ``store_adopted`` /
        ``adoption_uncertain`` / ``adopted``) the
        loser refuses ``stale_phase`` with zero writes -- there,
        ``stale_phase`` means exactly "another resume is driving this
        switch": the caller waits for it (or resumes again later from
        durable state) rather than treating the switch as broken. At a
        terminal phase the loser reports the settled state as a replay
        instead."""

        events = self._switch_events(switch_id)
        if not events:
            raise ValueError(f"unknown account switch {switch_id!r}")
        return await self._advance_honouring_logins(switch_id)

    async def refresh_mirror(self, switch_id: str) -> AccountSwitchOutcome:
        """See :meth:`_refresh_mirror`; INFRA-388 wraps it so a manual
        login found by the live-store reconciliation supersedes the
        pending refresh instead of leaving it stuck."""

        try:
            return await self._refresh_mirror(switch_id)
        except _LoginDetected as detected:
            identity = self._identity_from_events(self._switch_events(switch_id))
            return await self._supersede_by_login(switch_id, identity, detected)

    async def _refresh_mirror(self, switch_id: str) -> AccountSwitchOutcome:
        """Re-mirror the seat's store from the destination store's
        CURRENT credential, when it is newer than what was last
        adopted/mirrored (INFRA-370 steering point 4).

        Post-adoption maintenance -- security-critique fix (defect 1),
        RELAXED by the residual follow-up: this refuses ``not_adopted``
        (zero writes) unless the switch's newest store event is a
        ``store_adopted`` (the newest of ``store_adopted``/
        ``rolled_back``) AND the switch has EITHER ``bind``ed
        (``account_switch.bound``) OR at least passed the adoption
        barrier (``account_switch.adopted``). A switch that only
        reached ``begun`` (or ``store_adopt_intended`` with no
        ``store_adopted`` yet) has NEVER preserved the seat's original
        credential -- writing the destination mirror over it here would
        be an unrecoverable loss with no preserved backup to restore
        from; a rolled-back switch is likewise refused (the seat is
        already back on its original account). A switch with a pending
        rollback intent (packet 3b) refuses ``rollback_pending``.

        This is the RESCUE PATH for a switch stuck at ``bind``'s
        ``token_expiring_soon`` refusal (``adopted`` but not yet
        ``bound``): re-mirroring here with a fresher destination token
        lets a following :meth:`resume` proceed straight to ``bind``.

        Packet 3a (Sol correction da84180a): the overwrite is decided
        from a fresh read of BOTH stores inside the write transaction.
        The live seat store must hold exactly the mirror version this
        switch last wrote (the newest of ``store_adopted``/
        ``mirror_refreshed``) -- any unexpected third-party contents
        refuse ``seat_store_changed`` with zero writes. The live
        destination credential's account must still be the one this
        switch is bound, or about to bind, to: its login artifact's
        ``accountUuid`` fingerprint frozen at ``destination_verified``
        AND its fresh auth-status fingerprint against
        ``account_switch.bound``'s ``account_fingerprint`` when bind
        already ran, else ``destination_verified``'s -- refusing
        ``destination_account_changed`` otherwise.

        Sol correction f53b8ff7 packet 3 -- the same write-ahead intent
        and live-store reconciliation adoption and rollback use:

        1. ``account_switch.mirror_refresh_intended`` is journaled
           BEFORE the external write, carrying the exact expected
           ``before_credential_version`` (the newest mirror this switch
           wrote), the exact ``after_credential_version`` it will write
           (the destination's live version, re-proven against the frozen
           login identity and a fresh auth-status probe), and the
           account identity fingerprints;
        2. inside the write transaction, the live seat store is re-read
           (must equal ``before``), the destination is re-read and must
           still hold exactly ``after`` (``destination_account_changed``
           otherwise, zero writes), then ``write_access_only`` runs
           through :func:`_mutate_under_budget`;
        3. ``account_switch.mirror_refreshed`` (the receipt, naming its
           ``intent_event_id``) is journaled with the write.

        A crash between 2 and 3 -- or a write that outlives the shared
        deadline and lands afterwards (journaled as
        ``credential_write_outcome_unknown``, refused with that reason,
        never as a zero-write ``deadline_exhausted``) -- leaves the
        intent pending. :meth:`_reconcile_mirror_refresh` then runs
        FIRST, here and in ``resume``/``abandon``: live == ``after`` ->
        exactly one receipt (``reconciled: true``) with NO second
        write; live == ``before`` -> still pending (the write never
        landed): this method completes that same intent when the
        destination still holds ``after``, or supersedes it with a
        fresh intent when the destination moved on; anything else ->
        the typed ``seat_store_changed`` drift refusal, zero writes,
        the intent stays journaled for an operator.

        Does not re-run the fence, verify, or barrier phases -- this is
        a same-account credential refresh, not a new switch. A no-op
        (zero writes) when the destination's current credential is
        already what the seat carries."""

        events = self._switch_events(switch_id)
        if not events:
            raise ValueError(f"unknown account switch {switch_id!r}")
        identity = self._identity_from_events(events)
        if _pending_rollback(events) is not None:
            raise AccountSwitchRefused(
                "rollback_pending",
                "this switch has a journaled rollback intent without a "
                "verified receipt; resume or abandon reconciles the seat "
                "store first -- nothing was written",
            )
        if _terminal_event(events) == "abandoned":
            # INFRA-388: an abandoned switch (including one superseded by
            # a manual login, which never rolls back) owns no mirror to
            # refresh -- refused before any store is read.
            raise AccountSwitchRefused(
                "not_adopted",
                "this switch was abandoned; refresh_mirror only re-mirrors "
                "an open or completed switch",
            )
        if not _store_currently_adopted(events):
            raise AccountSwitchRefused(
                "not_adopted",
                "this switch never durably adopted the destination "
                "credential (or was rolled back) -- refresh_mirror only "
                "re-mirrors an already-adopted switch",
            )
        bound_event = next(
            (e for e in events if e.event_type == "account_switch.bound"), None
        )
        adopted_event = next(
            (e for e in events if e.event_type == "account_switch.adopted"), None
        )
        if bound_event is None and adopted_event is None:
            raise AccountSwitchRefused(
                "not_adopted",
                "this switch has not passed the adoption barrier yet -- "
                "refresh_mirror only re-mirrors an already-adopted switch",
            )
        destination_verified_event = next(
            (
                e
                for e in events
                if e.event_type == "account_switch.destination_verified"
            ),
            None,
        )
        if destination_verified_event is None:
            # Cannot happen through the ordinary phase sequence
            # (``adopted`` implies ``verify_destination`` already ran and
            # journaled this) -- fails closed rather than trusting an
            # unverified destination.
            raise AccountSwitchRefused(
                "not_adopted",
                "no destination_verified evidence exists for this "
                "switch; refusing to trust an unverified destination",
            )
        frozen_uuid_fingerprint = destination_verified_event.payload.get(
            "destination_account_uuid_fingerprint"
        )
        if not frozen_uuid_fingerprint:
            raise AccountSwitchRefused(
                "destination_account_changed",
                "this switch froze no destination login identity at "
                "verification; refusing to mirror an unproven account's "
                "credential onto the seat",
            )
        if bound_event is not None:
            recorded_fingerprint = str(bound_event.payload["account_fingerprint"])
        else:
            recorded_fingerprint = str(
                destination_verified_event.payload["destination_account_fingerprint"]
            )
        prove_seat_linkage_in(self._database, identity.linkage)
        seat_config = self._registry.get(identity.source_alias).config_dir
        destination_config = self._destination_config(identity)
        # Critique F1: every store read/write and identity probe below runs
        # off the event loop under ONE budget for this refresh.
        budget = _new_deadline(self._adoption_poll_deadline_seconds, self._monotonic)

        def _current() -> AccountSwitchOutcome:
            return AccountSwitchOutcome(
                ok=True,
                switch_id=switch_id,
                phase="mirror_current",
                seat_alias=identity.source_alias,
                destination_alias=identity.destination_alias,
                cell_id=identity.cell_id,
                replay=True,
                detail="the seat's mirror already carries the destination's "
                "current credential; nothing to refresh",
            )

        # Packet 3 (f53b8ff7): a pending write-ahead intent is reconciled
        # against the LIVE store before anything else is decided.
        reconciled = await self._reconcile_mirror_refresh(
            switch_id, identity, budget=budget
        )
        if reconciled is not None:
            return reconciled
        events = self._switch_events(switch_id)
        latest_version, _ = _latest_mirror_state(events)
        pending = _pending_mirror_refresh_intent(events)

        # Zero-write fast path, outside any lock: nothing newer to mirror.
        peek_version = _live_version(
            await _under_budget(budget, self._credential_store.read, destination_config)
        )
        if peek_version is None:
            raise AccountSwitchRefused(
                "destination_store_unavailable",
                "the destination credential is unreadable; nothing to "
                "refresh the mirror from",
                origin="destination",
            )
        if pending is not None and (
            str(pending.payload["after_credential_version"]) == peek_version
        ):
            # The unapplied intent (live store still at ``before``) is
            # still exactly what the destination holds: complete THAT
            # intent -- no second intent, one receipt.
            intent = pending
        else:
            if peek_version == latest_version:
                return _current()
            # Packet 3a: the live seat store must hold exactly the mirror
            # this switch last wrote -- proven here BEFORE any intent is
            # journaled (third-party contents refuse with ZERO writes),
            # and proven again inside the write transaction below.
            # INFRA-388: a complete credential here is a manual login and
            # supersedes this refresh instead (``_expect_seat_store``).
            _live, seat_version_now = await self._expect_seat_store(
                identity, [latest_version], budget=budget, context="refresh_mirror"
            )
            if seat_version_now != latest_version:
                raise AccountSwitchRefused(
                    "seat_store_changed",
                    "the seat's live credential store no longer holds the "
                    "mirror this switch last wrote (unexpected third-party "
                    "contents); nothing was written",
                )
            # Packet 3a: the live destination is re-read and its account
            # proven (login artifact + fresh auth-status probe) BEFORE the
            # intent names its exact version.
            # Correction 71a462c7 packet 2: the intent names the POST-probe
            # version -- a probe that renewed the destination is mirrored
            # as the new token, never the obsolete pre-probe one.
            probed = await self._read_destination_for_write(
                identity,
                expected_account_fingerprint=recorded_fingerprint,
                expected_uuid_fingerprint=str(frozen_uuid_fingerprint),
                expected_version=None,
                budget=budget,
                switch_id=switch_id,
            )
            new_version = probed.version_after
            expires_at = probed.expires_at
            if new_version == latest_version:
                return _current()
            with self._database.transaction() as connection:
                prove_seat_linkage_in(connection, identity.linkage)
                try:
                    _cas_switch_revision(connection, switch_id, events)
                except _SwitchSettled as settled:
                    raise AccountSwitchRefused(
                        "stale_phase",
                        f"account switch {switch_id} was "
                        f"{_terminal_event(settled.events)} underneath this "
                        "refresh; nothing was written",
                    ) from None
                intent = self._events.append(
                    connection,
                    EventInput(
                        event_type="account_switch.mirror_refresh_intended",
                        aggregate_type="account_switch",
                        aggregate_id=switch_id,
                        payload={
                            "seat_alias": identity.source_alias,
                            "destination_alias": identity.destination_alias,
                            "account_fingerprint": recorded_fingerprint,
                            "destination_account_uuid_fingerprint": str(
                                frozen_uuid_fingerprint
                            ),
                            "before_credential_version": latest_version,
                            "after_credential_version": new_version,
                            "destination_expires_at": (
                                expires_at.isoformat() if expires_at else None
                            ),
                            # An unapplied earlier intent whose destination
                            # moved on is superseded, never silently lost.
                            "supersedes_intent_event_id": (
                                pending.event_id if pending is not None else None
                            ),
                        },
                    ),
                )
            events = self._switch_events(switch_id)
        before_version = intent.payload.get("before_credential_version")
        after_version = str(intent.payload["after_credential_version"])
        # The live seat store must hold exactly the version the intent
        # expects before its write.
        seat_drift = (
            "the seat's live credential store no longer holds the "
            "mirror this switch last wrote (unexpected third-party "
            "contents); nothing was written -- the journaled "
            "refresh intent stays pending for reconciliation"
        )
        # Sol correction b1781394 packet 2 -- the EFFECT step. The seat
        # pre-check and the destination re-proof (a bounded native turn,
        # seconds long) run HERE, outside any write transaction: the
        # database writer lock is never held across a model turn. Only
        # the short pre-write comparison, the external write, its
        # post-effect read-back and the receipt share one lock below.
        await self._require_seat_store_version(
            identity,
            before_version,
            budget=budget,
            context="refresh_mirror_write",
            detail=seat_drift,
        )
        # The credential written is exactly the intent's version,
        # re-read and re-proven in THIS step.
        probed = await self._read_destination_for_write(
            identity,
            expected_account_fingerprint=recorded_fingerprint,
            expected_uuid_fingerprint=str(frozen_uuid_fingerprint),
            expected_version=after_version,
            budget=budget,
            switch_id=switch_id,
        )
        try:
            with self._database.transaction() as connection:
                # The short durable transition: linkage proof and the
                # revision CAS, then store READS only before the write.
                prove_seat_linkage_in(connection, identity.linkage)
                try:
                    _cas_switch_revision(connection, switch_id, events)
                except _SwitchSettled as settled:
                    raise AccountSwitchRefused(
                        "stale_phase",
                        f"account switch {switch_id} was "
                        f"{_terminal_event(settled.events)} underneath this "
                        "refresh; nothing was written",
                    ) from None
                # Critique F4: the destination re-proof above ran a native
                # turn -- the seat store is read ONCE MORE immediately
                # before the mutating call so a login inside that window
                # supersedes the refresh instead of being overwritten.
                await self._require_seat_store_version(
                    identity,
                    before_version,
                    budget=budget,
                    context="refresh_mirror_write_final",
                    detail=seat_drift,
                )
                # Correction 71a462c7 packet 2: the destination is compared
                # once more immediately before the write (version, grant
                # shape, verified UUID); the credential written is exactly
                # this final re-read.
                destination_credential = await self._require_destination_unchanged(
                    identity, probed, budget=budget, switch_id=switch_id
                )
                written_version = probed.version_after
                expires_at = probed.expires_at
                # INFRA-388 B1: the one write guard, immediately before
                # the mutating call.
                self._assert_writable_seat_store(seat_config, connection)
                await _mutate_under_budget(
                    budget,
                    self._credential_store.write_access_only,
                    seat_config,
                    destination_credential,
                    key=intent.event_id,
                )
                # Packet 2 (b1781394): the post-effect read -- the receipt
                # names only a version that is actually in the store.
                await self._require_written_seat_version(
                    identity,
                    written_version,
                    budget=budget,
                    context="refresh_mirror_write_receipt",
                    switch_id=switch_id,
                )
                self._events.append(
                    connection,
                    EventInput(
                        event_type="account_switch.mirror_refreshed",
                        aggregate_type="account_switch",
                        aggregate_id=switch_id,
                        payload={
                            "seat_alias": identity.source_alias,
                            "destination_alias": identity.destination_alias,
                            "before_credential_version": before_version,
                            "destination_credential_version": written_version,
                            "destination_expires_at": (
                                expires_at.isoformat() if expires_at else None
                            ),
                            "intent_event_id": intent.event_id,
                            "reconciled": False,
                        },
                    ),
                )
        except _CredentialWriteOutcomeUnknown as error:
            await self._refuse_unknown_write(
                switch_id,
                identity,
                operation=error.operation,
                intent_event_id=intent.event_id,
                error=error,
            )
        return AccountSwitchOutcome(
            ok=True,
            switch_id=switch_id,
            phase="mirror_refreshed",
            seat_alias=identity.source_alias,
            destination_alias=identity.destination_alias,
            cell_id=identity.cell_id,
            replay=False,
            detail="the seat's mirror was refreshed from the destination's "
            "current credential",
        )

    async def _reconcile_mirror_refresh(
        self, switch_id: str, identity: SwitchIdentity, *, budget: Deadline
    ) -> AccountSwitchOutcome | None:
        """Sol correction f53b8ff7 packet 3: THE reconciliation of a
        pending ``mirror_refresh_intended`` against the LIVE seat store,
        run before any later transition (``refresh_mirror``, ``resume``,
        ``abandon``):

        - live == the intent's ``after_credential_version`` (the write
          landed but its receipt never committed -- a crash, or a write
          that outlived the deadline and finished afterwards): journal
          exactly ONE ``mirror_refreshed`` receipt (``reconciled:
          true``, naming the intent) and perform NO second write;
        - live == its ``before_credential_version``: the write never
          landed (as of this read) -- still pending; returns ``None`` and
          the caller may complete or supersede it;
        - anything else: the typed ``seat_store_changed`` drift refusal,
          zero writes, the intent stays journaled for an operator.

        Sol correction 034ca33a packet 3: BEFORE any of that, when a
        PRIOR ``write_access_only`` for this exact intent is still
        running in its worker thread (it timed out here once already
        and was never cancelled), this refuses the typed
        ``credential_write_pending`` -- zero writes, zero events, not
        even this method's own transaction -- rather than reading the
        live store and possibly reissuing the same write a second time
        while the first might still land.

        No-op (``None``) with nothing pending."""

        events = self._switch_events(switch_id)
        intent = _pending_mirror_refresh_intent(events)
        if intent is None:
            return None
        if _mutation_still_pending(intent.event_id):
            raise AccountSwitchRefused(
                "credential_write_pending",
                "a previous credential-store write for this switch's "
                "pending mirror-refresh intent is still running in its "
                "worker thread (it cannot be cancelled); nothing new was "
                "written -- retry once it finishes",
                switch_id=switch_id,
            )
        before_version = intent.payload.get("before_credential_version")
        after_version = str(intent.payload["after_credential_version"])
        # INFRA-388: a complete credential that is neither side of the
        # intent is a manual login -- the intent is superseded, never
        # completed or re-applied over it.
        _live, live_version = await self._expect_seat_store(
            identity,
            [after_version, before_version],
            budget=budget,
            context="mirror_refresh_reconcile",
        )
        if live_version == after_version:
            with self._database.transaction() as connection:
                prove_seat_linkage_in(connection, identity.linkage)
                _cas_switch_revision(connection, switch_id, events)
                self._events.append(
                    connection,
                    EventInput(
                        event_type="account_switch.mirror_refreshed",
                        aggregate_type="account_switch",
                        aggregate_id=switch_id,
                        payload={
                            "seat_alias": identity.source_alias,
                            "destination_alias": identity.destination_alias,
                            "before_credential_version": before_version,
                            "destination_credential_version": after_version,
                            "destination_expires_at": intent.payload.get(
                                "destination_expires_at"
                            ),
                            "intent_event_id": intent.event_id,
                            "reconciled": True,
                        },
                    ),
                )
            return AccountSwitchOutcome(
                ok=True,
                switch_id=switch_id,
                phase="mirror_refreshed",
                seat_alias=identity.source_alias,
                destination_alias=identity.destination_alias,
                cell_id=identity.cell_id,
                replay=True,
                detail="the seat store already held the version the pending "
                "refresh intent named (the earlier write landed without its "
                "receipt); one receipt was appended and nothing was written",
            )
        if live_version == before_version:
            return None
        raise AccountSwitchRefused(
            "seat_store_changed",
            "the seat's live credential store holds neither the version the "
            "pending mirror-refresh intent expected before its write nor the "
            "version it intended to write (drift); nothing was written and "
            "the intent stays journaled until the store is reconciled",
            switch_id=switch_id,
        )

    async def _refuse_unknown_write(
        self,
        switch_id: str,
        identity: SwitchIdentity,
        *,
        operation: str,
        intent_event_id: str | None,
        error: BaseException,
    ) -> None:
        """Sol correction f53b8ff7 packet 3: a mutating credential-store
        call outlived the shared deadline. Journal the typed, pending
        ``account_switch.credential_write_outcome_unknown`` marker for
        ``intent_event_id`` (``None`` for a ``preserve``, which has no
        intent of its own and is idempotent and re-verified by content
        on the next attempt) and refuse ``credential_write_outcome_unknown``
        -- NEVER a claim that nothing was written. The marker is
        diagnostic: recovery is driven by reconciling the LIVE store
        against the pending intent, which every later transition does
        first. If the aggregate moved underneath (a competing transition
        won its CAS), the marker is skipped; the refusal still stands."""

        events = self._switch_events(switch_id)
        with (
            suppress(AccountSwitchRefused, _SwitchSettled),
            self._database.transaction() as connection,
        ):
            prove_seat_linkage_in(connection, identity.linkage)
            _cas_switch_revision(connection, switch_id, events)
            self._events.append(
                connection,
                EventInput(
                    event_type="account_switch.credential_write_outcome_unknown",
                    aggregate_type="account_switch",
                    aggregate_id=switch_id,
                    payload={
                        "seat_alias": identity.source_alias,
                        "destination_alias": identity.destination_alias,
                        "operation": operation,
                        "intent_event_id": intent_event_id,
                    },
                ),
            )
        raise AccountSwitchRefused(
            "credential_write_outcome_unknown",
            f"the credential store {operation} outlived the switch attempt's "
            "shared deadline and its worker cannot be cancelled: the write "
            "MAY have landed or may still land. Nothing is assumed either "
            "way -- the write-ahead intent stays pending and the next "
            "resume, abandon or refresh_mirror reconciles the live store "
            "against it before any later transition",
            switch_id=switch_id,
        ) from error

    async def abandon(
        self, switch_id: str, *, by: str, reason: str
    ) -> AccountSwitchOutcome:
        """Explicitly give up on ``switch_id`` and release the dispatch/
        rotation fence (security-critique fix, defect 3; RELAXED by the
        residual follow-up).

        Allowed at any point before ``bind`` durably ran -- including
        AFTER the switch passed the adoption barrier
        (``account_switch.adopted``) but before ``account_switch.bound``
        -- which is exactly the rescue path for a switch stuck at
        ``bind``'s ``token_expiring_soon`` refusal when the operator
        chooses to give up rather than call :meth:`refresh_mirror`. A
        BOUND (and therefore, in the same transaction, COMPLETED)
        switch refuses ``already_completed`` -- that transition is
        final. Idempotent: abandoning an already-abandoned switch is a
        zero-write replay.

        If the seat store currently holds the mirrored credential
        (``store_adopted`` durably in effect -- true for every
        abandonable state past ``adopt_store``), the preserved original
        is restored FIRST, under packet 3b's durable rollback sequence:
        ``rollback_intended`` (with the exact live version the seat store
        is expected to hold and the exact preserved version to restore)
        -> the external restore, under the write lock that records it ->
        ``rolled_back`` only once the store reads back as the preserved
        version. A pending intent left by an earlier crash or a failed
        restore is reconciled against the LIVE store here (already
        restored -> receipt only; still the mirror -> restore again;
        anything else -> ``seat_store_changed``, nothing written, the
        switch stays open). ``account_switch.abandoned`` is journaled
        only after the verified receipt, so a cell abandoned mid-switch
        is left exactly as it was found (durably: still
        ``handoff_required`` if it was), never stranded on the
        destination's mirror. ``open_switch_for_cell`` treats an
        abandoned switch as closed, exactly like a completed one.

        A seat store found holding a complete credential this switch
        never wrote is a login: a verified one settles the switch
        (:meth:`_supersede_by_login`); one whose account the seat probe
        cannot verify is kept as found and the switch is closed around
        it (:meth:`_abandon_over_unverified_login`, correction 0aff0246
        packet 3). The store is read only when this switch's own state
        needs it (a pending rollback or mirror-refresh intent, or the
        store still adopted and not handed back).

        RESIDUAL (documented, not enforced by this method): restoring
        the credential STORE does not retroactively un-adopt a live
        process that already passed its own cache TTL and is currently
        RUNNING as the destination account -- that process reverts to
        the seat's original account only once its own cache window
        elapses again and it re-reads the now-restored store. Abandon
        is a durable-state operation; it cannot reach into a live
        process's in-memory session.
        """

        events = self._switch_events(switch_id)
        if not events:
            raise ValueError(f"unknown account switch {switch_id!r}")
        identity = self._identity_from_events(events)
        if any(e.event_type == "account_switch.completed" for e in events):
            raise AccountSwitchRefused(
                "already_completed", "a completed switch cannot be abandoned"
            )
        if any(e.event_type == "account_switch.abandoned" for e in events):
            return self._abandon_settled(switch_id, identity, events)
        try:
            return await self._abandon_open(
                switch_id, identity, events, by=by, reason=reason
            )
        except _LoginDetected as detected:
            # INFRA-388: the operator asked for exactly this outcome --
            # the switch closes, the seat keeps its manual login and
            # nothing is restored over it. INFRA-535 A2: when that login
            # is the destination account the switch closes COMPLETED
            # instead, and abandon reports that settled outcome.
            try:
                return await self._supersede_by_login(switch_id, identity, detected)
            except _UnverifiedLoginRefused as unverified:
                # Correction 0aff0246 packet 3: the login cannot be
                # verified, so it is neither superseded nor restored over;
                # the operator's abandon closes the switch around it.
                return await self._abandon_over_unverified_login(
                    switch_id,
                    identity,
                    detected,
                    probe_reason=unverified.probe_reason,
                    by=by,
                    reason=reason,
                )
            except AccountSwitchRefused as refused:
                if refused.terminal != "abandoned":
                    raise
            return AccountSwitchOutcome(
                ok=True,
                switch_id=switch_id,
                phase="abandoned",
                seat_alias=identity.source_alias,
                destination_alias=identity.destination_alias,
                cell_id=identity.cell_id,
                replay=False,
                detail="account switch abandoned; the seat store held a "
                "verified manual login, which was kept -- nothing was restored",
            )

    async def _abandon_over_unverified_login(
        self,
        switch_id: str,
        identity: SwitchIdentity,
        detected: _LoginDetected,
        *,
        probe_reason: str,
        by: str,
        reason: str,
    ) -> AccountSwitchOutcome:
        """Correction 0aff0246 packet 3: ``abandon`` of an open switch
        whose seat store holds a complete credential the seat probe could
        not verify (the ``seat_store_changed`` refusal of
        :meth:`_supersede_by_login`).

        Nothing is restored over that credential (it may be a real
        login) and no alias is rebound (its account is unproven). ONE
        transaction, under the exact seat-linkage proof and the revision
        CAS, re-reads the seat store: it must still hold exactly the
        detected complete credential (version and grant), otherwise
        ``seat_store_changed`` with zero writes and ``abandon`` can be
        run again. Then ``account_switch.abandoned`` is journaled
        (``by``/``reason`` the operator's, ``closed_over:
        unverified_login``, and the ids of any intent it leaves
        unreceipted), which lifts the dispatch fence. This includes a
        pending rollback that found the login: it is closed, never
        retried over it. The preserved original stays in the vault. A competing terminal
        transition that won the CAS makes this a zero-write replay."""

        budget = _new_deadline(self._adoption_poll_deadline_seconds, self._monotonic)
        seat_config = self._registry.get(identity.source_alias).config_dir
        detected_version = _live_version(detected.live)
        detected_grant_version = _grant_version(detected.live)
        events = self._switch_events(switch_id)
        if _terminal_event(events) is not None:
            return self._abandon_settled(switch_id, identity, events)
        with self._database.transaction() as connection:
            prove_seat_linkage_in(connection, identity.linkage)
            try:
                _cas_switch_revision(connection, switch_id, events)
            except _SwitchSettled as settled:
                return self._abandon_settled(switch_id, identity, settled.events)
            live = await _under_budget(
                budget, self._credential_store.read, seat_config
            )
            if (
                not _credential_complete(live)
                or _live_version(live) != detected_version
                or _grant_version(live) != detected_grant_version
            ):
                raise AccountSwitchRefused(
                    "seat_store_changed",
                    "the seat's live credential store changed again while "
                    "the switch was being abandoned over an unverified "
                    "login; nothing was written and the switch stays open. "
                    "Run `hermes-orchestrator account-switch abandon "
                    f"--switch-id {switch_id} --by <you> --reason <why>` "
                    "again",
                    switch_id=switch_id,
                )
            # An intent still pending here (a rollback that found this
            # login, say) is closed by this terminal row, never retried:
            # it would restore over, or expect, a store the login owns.
            left_pending = [
                pending.event_id
                for pending in (
                    _pending_adopt_intent(events),
                    _pending_rollback(events),
                    _pending_mirror_refresh_intent(events),
                )
                if pending is not None
            ]
            self._journal_abandoned(
                connection,
                switch_id,
                identity,
                by=by,
                reason=reason,
                extra={
                    "closed_over": "unverified_login",
                    "unverified_login_probe_reason": probe_reason,
                    "live_credential_version": detected_version,
                    "login_context": detected.context,
                    "closed_pending_intent_event_ids": left_pending,
                },
            )
        return AccountSwitchOutcome(
            ok=True,
            switch_id=switch_id,
            phase="abandoned",
            seat_alias=identity.source_alias,
            destination_alias=identity.destination_alias,
            cell_id=identity.cell_id,
            replay=False,
            detail="account switch abandoned; the seat store holds a complete "
            "credential whose account could not be verified -- it was kept, "
            "nothing was restored over it and no alias was rebound",
        )

    async def _abandon_open(
        self,
        switch_id: str,
        identity: SwitchIdentity,
        events: list[EventRecord],
        *,
        by: str,
        reason: str,
    ) -> AccountSwitchOutcome:
        budget = _new_deadline(self._adoption_poll_deadline_seconds, self._monotonic)
        # INFRA-466: the ONE predicate (the same one ``resume`` and
        # :meth:`_complete_rollback` ask). A hand-back newer than this
        # switch's own mirror write means the operator handed the seat
        # back to its own account and the seed owns the store again --
        # so nothing here reads or writes that store: no live
        # reconciliation can succeed against it, a rollback intent
        # journaled now would expect a version it provably no longer
        # holds, and a PENDING rollback is journaled as superseded
        # (below, through ``closing=True``) instead of retried for ever.
        superseded = _hand_back_superseding(
            self._database, identity.source_alias, events
        )
        abandon_extra: dict[str, Any] | None = None
        if superseded is None:
            # Packet 3 (f53b8ff7): a pending mirror-refresh intent is
            # reconciled against the live store BEFORE the rollback intent
            # records what it expects that store to hold.
            if await self._reconcile_mirror_refresh(switch_id, identity, budget=budget):
                events = self._switch_events(switch_id)
            if _pending_rollback(events) is None and _store_currently_adopted(events):
                try:
                    await self._journal_rollback_intent(
                        switch_id, identity, events, reason="abandoned", budget=budget
                    )
                except _SwitchSettled as settled:
                    return self._abandon_settled(switch_id, identity, settled.events)
                events = self._switch_events(switch_id)
        elif _pending_rollback(events) is None and _store_currently_adopted(events):
            # Adoption is durably in effect and no rollback was ever
            # intended: there is no receipt to write it on, so the
            # abandonment itself records why the mirror this switch wrote
            # was neither restored nor found.
            abandon_extra = {
                "rollback_superseded_by_hand_back_event_id": superseded[0]
            }
        if _pending_rollback(events) is not None:
            try:
                await self._complete_rollback(
                    switch_id, identity, budget=budget, closing=True
                )
            except _SwitchSettled as settled:
                return self._abandon_settled(switch_id, identity, settled.events)
            events = self._switch_events(switch_id)
        with self._database.transaction() as connection:
            # Packet 2: abandon is a terminal transition -- it proves the
            # exact seat linkage and wins the aggregate's revision CAS
            # INSIDE this write transaction; of two racing terminal
            # transitions exactly one writes.
            prove_seat_linkage_in(connection, identity.linkage)
            try:
                _cas_switch_revision(connection, switch_id, events)
            except _SwitchSettled as settled:
                return self._abandon_settled(switch_id, identity, settled.events)
            self._journal_abandoned(
                connection,
                switch_id,
                identity,
                by=by,
                reason=reason,
                extra=abandon_extra,
            )
        return AccountSwitchOutcome(
            ok=True,
            switch_id=switch_id,
            phase="abandoned",
            seat_alias=identity.source_alias,
            destination_alias=identity.destination_alias,
            cell_id=identity.cell_id,
            replay=False,
            detail="account switch abandoned",
        )

    def _journal_abandoned(
        self,
        connection: Any,
        switch_id: str,
        identity: SwitchIdentity,
        *,
        by: str,
        reason: str,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        """THE one ``account_switch.abandoned`` writer -- inside the
        caller's transaction, after its linkage proof and revision CAS
        -- shared by :meth:`abandon` and the barrier's own close after a
        verified rollback (critique F3)."""

        self._events.append(
            connection,
            EventInput(
                event_type="account_switch.abandoned",
                aggregate_type="account_switch",
                aggregate_id=switch_id,
                payload={
                    "cell_id": identity.cell_id,
                    "seat_alias": identity.source_alias,
                    "destination_alias": identity.destination_alias,
                    "by": by,
                    "reason": reason,
                    **dict(extra or {}),
                },
            ),
        )

    async def _abandon_after_rollback(
        self,
        switch_id: str,
        identity: SwitchIdentity,
        *,
        reason: str,
        barrier_reason: str,
    ) -> None:
        """Critique F3: a barrier failure whose rollback VERIFIED
        (``rolled_back`` journaled) closes the switch in the SAME
        operation -- ``account_switch.abandoned`` (``by``
        ``account_switch``, ``reason`` the refusal's own, plus the
        barrier's detail) journaled after the rollback receipt, under the
        linkage proof and the revision CAS -- so the dispatch/rotation
        fence lifts and ``open_switch_for_cell`` returns ``None`` instead
        of the watchdog resuming it forever (re-adopt, barrier, roll
        back). Never reached when the restore failed: ``_complete_
        rollback`` raised ``rollback_restore_failed`` first and that
        pending state stays open and recoverable. A competing terminal
        transition that won meanwhile raises :class:`_SwitchSettled`
        (this writes nothing)."""

        events = self._switch_events(switch_id)
        with self._database.transaction() as connection:
            prove_seat_linkage_in(connection, identity.linkage)
            _cas_switch_revision(connection, switch_id, events)
            self._journal_abandoned(
                connection,
                switch_id,
                identity,
                by="account_switch",
                reason=reason,
                extra={"barrier_reason": barrier_reason},
            )

    @staticmethod
    def _abandon_settled(
        switch_id: str, identity: SwitchIdentity, events: list[EventRecord]
    ) -> AccountSwitchOutcome:
        """The zero-write result of an abandon that found the aggregate
        already terminal: ``already_completed`` for a completed switch, a
        replay outcome for an already-abandoned one."""

        if _terminal_event(events) == "completed":
            raise AccountSwitchRefused(
                "already_completed", "a completed switch cannot be abandoned"
            )
        return AccountSwitchOutcome(
            ok=True,
            switch_id=switch_id,
            phase="abandoned",
            seat_alias=identity.source_alias,
            destination_alias=identity.destination_alias,
            cell_id=identity.cell_id,
            replay=True,
            detail="this switch was already abandoned; no writes",
        )

    # -- packet 3b: durable rollback (intent -> restore -> receipt) --------

    async def _journal_rollback_intent(
        self,
        switch_id: str,
        identity: SwitchIdentity,
        events: list[EventRecord],
        *,
        reason: str,
        budget: Deadline,
    ) -> None:
        """Step 1 of a rollback: journal ``account_switch.rollback_intended``
        BEFORE any restore, carrying the exact durable expectation the
        restore is verified against -- ``expected_live_credential_version``
        (the newest mirror this switch wrote into the seat store) and
        ``restore_credential_version`` (the version of the preserved item
        under the switch's account key right now). Under the linkage
        proof and the revision CAS; a crash after this commit leaves
        ``store_adopted`` authoritative and the intent pending, which
        :meth:`_complete_rollback` reconciles from the LIVE store."""

        adopted_event = next(
            e
            for e in reversed(events)
            if e.event_type == "account_switch.store_adopted"
        )
        account_key = str(adopted_event.payload["account_key"])
        expected_live_version, _ = _latest_mirror_state(events)
        # INFRA-535 A2: a verified login found in the seat store settles
        # the switch before any rollback intent is journaled -- a restore
        # is never even planned over an out-of-band login.
        await self._expect_seat_store(
            identity,
            [expected_live_version],
            budget=budget,
            context="rollback_intent",
        )
        # INFRA-388 B4: an ACCESS-ONLY seat whose newest completed switch
        # mirrors a complete canonical store preserved nothing
        # (``full_credential_source`` = ``canonical:<alias>``); its
        # rollback re-mirrors that canonical store (access-only -- the
        # grant stays where it is) on behalf of that completed switch,
        # the mirror's OWNER (critique F2: the rollback journals
        # ``mirror_restored`` there, so its ``refresh_mirror`` -- what
        # slice C's renewal drives -- keeps agreeing with the seat store).
        # Critique of 6c3a5d3d, F4: rule 3b (``stored_login:<alias>``)
        # preserves nothing either, and its rollback re-mirrors the
        # STORED LOGIN the seed recorded, the same way and through the
        # same code -- with no owner switch, because the SEED wrote that
        # mirror, not a switch.
        # Every other source restores the preserved complete credential.
        full_source = str(adopted_event.payload.get("full_credential_source") or "")
        restore_source = "preserved"
        restore_source_dir: str | None = None
        mirror_owner_switch_id: str | None = None
        restore_expires_at: str | None = None
        source_dir = self._read_only_restore_source_dir(identity, full_source)
        if source_dir is not None:
            restore_source = full_source
            restore_source_dir = str(source_dir)
            source_now = await _under_budget(
                budget, self._credential_store.read, source_dir
            )
            restore_version = _live_version(source_now)
            # Correction 71a462c7 packet 7: the recorded restore version
            # is the crash receipt; its expiry travels with it so a
            # replay can journal the landed restore exactly.
            if source_now:
                landed_expiry = _expires_at_datetime(source_now)
                restore_expires_at = (
                    landed_expiry.isoformat() if landed_expiry else None
                )
            if full_source.startswith("canonical:"):
                mirror_owner_switch_id = self._mirror_owner_for(
                    self._database,
                    identity.source_alias,
                    full_source.removeprefix("canonical:"),
                )
        else:
            restore_version = _live_version(
                await _under_budget(
                    budget, self._credential_store.read_preserved, account_key
                )
            )
        verified_event = next(
            (
                e
                for e in events
                if e.event_type == "account_switch.destination_verified"
            ),
            None,
        )
        seat_uuid_fp = (
            verified_event.payload.get("seat_account_uuid_fingerprint")
            if verified_event is not None
            else None
        )
        with self._database.transaction() as connection:
            prove_seat_linkage_in(connection, identity.linkage)
            _cas_switch_revision(connection, switch_id, events)
            self._events.append(
                connection,
                EventInput(
                    event_type="account_switch.rollback_intended",
                    aggregate_type="account_switch",
                    aggregate_id=switch_id,
                    payload={
                        "seat_alias": identity.source_alias,
                        "destination_alias": identity.destination_alias,
                        "account_key": account_key,
                        "account_uuid_fingerprint": seat_uuid_fp,
                        "reason": reason,
                        "restore_source": restore_source,
                        # Critique F4: the READ-ONLY store the rollback
                        # re-mirrors access-only from -- a canonical
                        # account's, or (rule 3b) the stored login the
                        # INFRA-406 seed named. A path, never a
                        # credential.
                        "restore_source_dir": restore_source_dir,
                        "expected_live_credential_version": expected_live_version,
                        "restore_credential_version": restore_version,
                        "restore_expires_at": restore_expires_at,
                        "mirror_owner_switch_id": mirror_owner_switch_id,
                    },
                ),
            )

    def _read_only_restore_source_dir(
        self, identity: SwitchIdentity, full_source: str
    ) -> Path | None:
        """The READ-ONLY store a rollback of this switch re-mirrors
        ACCESS-ONLY from, or ``None`` when the rollback restores the
        preserved complete credential instead.

        Two sources qualify, and neither ever had its grant copied: a
        bound CANONICAL account (INFRA-388 B4, rule 2) and -- since the
        critique of ``6c3a5d3d`` (F4) -- the STORED LOGIN the INFRA-406
        seed mirrored this seat from (rule 3b). They differ in WHERE the
        directory comes from: a canonical alias resolves through the
        account registry, while a stored login is whatever directory the
        seed recorded, which under ``stored_logins: profiles`` is NOT
        the canonical directory of the same alias. Resolving both as
        ``canonical:<alias>`` would re-mirror the wrong store."""

        kind, _, alias = full_source.partition(":")
        if kind == "canonical":
            return self._config_dir("canonical", alias)
        if kind != STORED_LOGIN_SOURCE_KIND:
            return None
        # Correction 1d541f3b packet 1: the seed record that names this
        # stored login belongs to the slot whose mirror the seat carries
        # -- its own before any switch, the DESTINATION slot's after one
        # (:func:`_stored_login_slot_for_seat`). It must still name the
        # very alias this switch resolved its source from: a record that
        # names another account would re-mirror the WRONG store into the
        # seat, which is the one thing this directory decides.
        slot = _stored_login_slot_for_seat(self._database, identity.source_alias)
        seeded = _latest_seed_for_seat(self._database, slot)
        recorded = str((seeded or {}).get("stored_login_dir") or "")
        if not recorded or str((seeded or {}).get("account_alias") or "") != alias:
            raise AccountSwitchRefused(
                "source_credential_unavailable",
                f"no seat-store seed of {slot!r} names the "
                f"stored login of {alias!r} any more, so this switch's "
                "rollback has nothing to re-mirror the seat from; clears "
                "with: hermes-orchestrator seat-store reseed --alias "
                f"{slot}",
                origin="source",
            )
        return Path(recorded)

    @staticmethod
    def _mirror_owner_for(
        executor: Any, seat_alias: str, canonical_alias: str
    ) -> str | None:
        """Critique F2: the COMPLETED switch that owns ``seat_alias``'s
        canonical access-only mirror -- its newest ``account_switch.bound``
        row, when that row names destination ``(canonical,
        canonical_alias)``; ``None`` when the newest bound row names
        anything else (then no switch owns a mirror of that store and a
        canonical re-mirror is never verified)."""

        found = _latest_bound_event_for_seat(executor, seat_alias)
        if found is None:
            return None
        owner_id, bound, _bound_event_id = found
        if (
            str(bound.get("destination_kind") or "seat") != "canonical"
            or str(bound.get("destination_alias") or "") != canonical_alias
        ):
            return None
        return owner_id

    async def _complete_rollback(
        self,
        switch_id: str,
        identity: SwitchIdentity,
        *,
        budget: Deadline,
        closing: bool = False,
    ) -> None:
        """Steps 2+3 of a rollback, and THE reconciliation every resume and
        abandon runs first: with a ``rollback_intended`` pending, read the
        LIVE seat store inside the write transaction and compare it with
        the intent's durable expectation --

        - already the preserved version (a crash landed after the external
          restore but before its receipt): journal ``rolled_back`` only;
        - correction 71a462c7 packet 7, canonical sources only: already
          the ``restore_credential_version`` the intent RECORDED (the
          restore landed, the process died before the receipt, and the
          canonical store has renewed since -- its current version is
          neither what the seat holds nor what the switch wrote): the
          recorded version is the crash receipt. ``rolled_back`` names
          it as the landed restore (``landed_from_intent_receipt``),
          and ``mirror_restored`` on the owner records exactly that
          version (with the intent's recorded expiry) so the owner's
          ``refresh_mirror`` -- the renewal path -- advances the mirror
          from it to the current canonical version under its own
          intent/receipt protocol; nothing is written here. Sol
          correction b1781394 packet 6: the same recognition covers
          every ``rollback_restore_advanced`` version journaled for the
          intent -- the exact post-read version a restore write was
          about to land is always committed BEFORE that write
          (:meth:`_complete_canonical_rollback`), so a crash after a
          write that followed a canonical rotation leaves a receipt too;
        - still the mirror this switch wrote: restore the preserved item
          under this same write lock, read the store back, and journal
          ``rolled_back`` only when it reads back as the preserved
          version;
        - anything else: ``seat_store_changed`` -- zero writes, the intent
          stays pending, and the switch is never bound or closed until
          the store is reconciled. A COMPLETE credential of any other
          version is a manual login (``_LoginDetected``) and is never
          written over, whatever the recorded receipt says.

        A restore that raises, or does not read back, journals
        ``account_switch.rollback_restore_failed`` (the intent stays
        pending and recoverable) and refuses ``rollback_restore_failed``;
        the next resume/abandon retries it. No-op with nothing pending.

        Critique F1: every store call runs off the event loop under
        ``budget``; its exhaustion is the typed ``deadline_exhausted``
        refusal with zero writes (the intent stays pending for the next
        resume/abandon), never a journaled restore failure.

        Sol correction 034ca33a packet 3: when a PRIOR
        ``restore_preserved`` for this exact rollback intent is still
        running in its worker thread, this refuses the typed
        ``credential_write_pending`` -- zero writes, not even this
        method's own transaction -- rather than reissuing the restore
        while the first attempt might still land.

        INFRA-466: when :func:`_hand_back_superseding` answers -- the
        operator handed the seat back to its own account after this
        switch wrote its mirror -- there is nothing to restore and
        nothing to verify: the seed owns the seat store again. ``abandon``
        (``closing=True``) journals the intent's ``rolled_back`` receipt
        with reason :data:`_SUPERSEDED_BY_HAND_BACK` and ZERO store calls,
        so the switch closes and a new switch on the cell is accepted;
        every other caller refuses ``superseded_by_hand_back`` naming
        ``abandon`` as the clearing command, because continuing this
        switch (re-adopting, binding) over the hand-back would undo it."""

        events = self._switch_events(switch_id)
        intent = _pending_rollback(events)
        if intent is None:
            return
        if _mutation_still_pending(intent.event_id):
            raise AccountSwitchRefused(
                "credential_write_pending",
                "a previous credential-store restore for this switch's "
                "pending rollback intent is still running in its worker "
                "thread (it cannot be cancelled); nothing new was written "
                "-- retry once it finishes",
                switch_id=switch_id,
            )
        superseded = _hand_back_superseding(
            self._database, identity.source_alias, events
        )
        if superseded is not None:
            if not closing:
                raise self._superseded_by_hand_back(switch_id, identity, superseded)
            self._journal_rollback_superseded(
                switch_id, identity, events, intent, superseded
            )
            return
        account_key = str(intent.payload["account_key"])
        restore_source = str(intent.payload.get("restore_source") or "preserved")
        try:
            if restore_source.startswith(
                ("canonical:", f"{STORED_LOGIN_SOURCE_KIND}:")
            ):
                await self._complete_canonical_rollback(
                    switch_id, identity, intent, events, budget=budget
                )
            else:
                await self._complete_preserved_rollback(
                    switch_id, identity, intent, events, budget=budget
                )
        except (AccountSwitchRefused, _SwitchSettled, _LoginDetected):
            raise
        except _CredentialWriteOutcomeUnknown as error:
            # Packet 3 (f53b8ff7): the restore outlived the deadline --
            # its outcome is UNKNOWN, not a failed restore: the rollback
            # intent stays pending and the next resume/abandon reconciles
            # the live store (already preserved -> receipt only).
            await self._refuse_unknown_write(
                switch_id,
                identity,
                operation=error.operation,
                intent_event_id=intent.event_id,
                error=error,
            )
        except Exception as error:
            # Never the store's own message (it could describe credential
            # material): the failure class only, or this module's own
            # fixed verification text.
            failure = (
                str(error)
                if isinstance(error, _RestoreUnverified)
                else type(error).__name__
            )
            events = self._switch_events(switch_id)
            with self._database.transaction() as connection:
                prove_seat_linkage_in(connection, identity.linkage)
                _cas_switch_revision(connection, switch_id, events)
                self._events.append(
                    connection,
                    EventInput(
                        event_type="account_switch.rollback_restore_failed",
                        aggregate_type="account_switch",
                        aggregate_id=switch_id,
                        payload={
                            "seat_alias": identity.source_alias,
                            "destination_alias": identity.destination_alias,
                            "account_key": account_key,
                            "failure": failure,
                        },
                    ),
                )
            raise AccountSwitchRefused(
                "rollback_restore_failed",
                f"the preserved credential could not be restored ({failure}); "
                "the rollback intent stays durable and the next resume or "
                "abandon retries it",
            ) from error

    @staticmethod
    def _superseded_by_hand_back(
        switch_id: str,
        identity: SwitchIdentity,
        superseded: tuple[str, dict[str, Any]],
    ) -> AccountSwitchRefused:
        """INFRA-466: THE refusal for a switch whose mirror the operator's
        documented hand-back replaced (:func:`_hand_back_superseding`).
        Zero writes, and it names the ONE command that clears the cell --
        ``abandon``, which journals the pending rollback as superseded
        without touching any store."""

        _event_id, hand_back = superseded
        account = str(hand_back.get("account_alias") or identity.source_alias)
        return AccountSwitchRefused(
            _SUPERSEDED_BY_HAND_BACK,
            f"seat {identity.source_alias!r} was handed back to account "
            f"{account!r} (hermes-orchestrator seat-store reseed --alias "
            f"{identity.source_alias} --replace-login) after this switch "
            "wrote its mirror into the seat store, so the seat-store seed "
            "owns that store again: this switch can neither be continued "
            "nor rolled back, and nothing was written. Clears with: "
            f"hermes-orchestrator account-switch abandon --switch-id "
            f"{switch_id} -- it journals the pending rollback as superseded "
            "with zero store writes and closes the switch, so a new switch "
            "on the cell is accepted",
            switch_id=switch_id,
        )

    def _journal_rollback_superseded(
        self,
        switch_id: str,
        identity: SwitchIdentity,
        events: list[EventRecord],
        intent: EventRecord,
        superseded: tuple[str, dict[str, Any]],
    ) -> None:
        """INFRA-466: end a pending rollback that the operator's hand-back
        superseded -- ONE transaction (the linkage proof and the revision
        CAS every terminal transition takes), ONE ``rolled_back`` receipt
        naming the hand-back it yields to, and NOT ONE credential-store
        call: the store this rollback would have written is the one the
        seed re-wrote, and re-mirroring the account the seat no longer
        runs is exactly what the hand-back countermanded."""

        event_id, hand_back = superseded
        with self._database.transaction() as connection:
            prove_seat_linkage_in(connection, identity.linkage)
            _cas_switch_revision(connection, switch_id, events)
            self._journal_rolled_back(
                connection,
                switch_id,
                identity,
                intent,
                restored_version=None,
                already_restored=False,
                landed_from_receipt=False,
                advanced_event_id=None,
                reason=_SUPERSEDED_BY_HAND_BACK,
                extra={
                    "superseding_hand_back_event_id": event_id,
                    "hand_back_account_alias": hand_back.get("account_alias"),
                    "hand_back_seed_event_id": hand_back.get("seed_event_id"),
                },
            )

    _SEAT_STORE_CHANGED_ON_ROLLBACK = (
        "the seat's live credential store holds neither the "
        "mirror this switch wrote nor its preserved original; "
        "nothing was written and the switch stays open -- the "
        "store must be reconciled before it can be restored, "
        "bound or closed"
    )

    async def _complete_preserved_rollback(
        self,
        switch_id: str,
        identity: SwitchIdentity,
        intent: EventRecord,
        events: list[EventRecord],
        *,
        budget: Deadline,
    ) -> None:
        """The ``preserved`` restore source: the preserved item under the
        switch's account key is stable (keyed by the account, never
        rotated by anyone), so one short transaction reads it, compares
        the live seat store, restores, reads back and journals the
        receipt -- store calls only, no native turn under the lock."""

        account_key = str(intent.payload["account_key"])
        expected_live_version = intent.payload.get("expected_live_credential_version")
        restore_version = intent.payload.get("restore_credential_version")
        seat_config = self._registry.get(identity.source_alias).config_dir
        with self._database.transaction() as connection:
            prove_seat_linkage_in(connection, identity.linkage)
            _cas_switch_revision(connection, switch_id, events)
            preserved_version = _live_version(
                await _under_budget(
                    budget, self._credential_store.read_preserved, account_key
                )
            )
            if preserved_version is None or (
                restore_version is not None and preserved_version != restore_version
            ):
                raise _RestoreUnverified(
                    "the preserved credential under this switch's account "
                    "key is missing or no longer the version the rollback "
                    "intent recorded"
                )
            # INFRA-388: a complete credential that is neither the mirror
            # nor the restore target is a manual login -- the rollback is
            # superseded, never written over it.
            _live, live_version = await self._expect_seat_store(
                identity,
                [preserved_version, expected_live_version],
                budget=budget,
                context="rollback",
            )
            if live_version == preserved_version:
                already_restored = True
            elif live_version == expected_live_version:
                # INFRA-388 B1: the one write guard, immediately before
                # the mutating call.
                self._assert_writable_seat_store(seat_config, connection)
                await _mutate_under_budget(
                    budget,
                    self._credential_store.restore_preserved,
                    seat_config,
                    account_key,
                    key=intent.event_id,
                )
                read_back = _live_version(
                    await _under_budget(
                        budget, self._credential_store.read, seat_config
                    )
                )
                if read_back != preserved_version:
                    raise _RestoreUnverified(
                        "the seat store did not read back as the preserved "
                        "credential after the restore"
                    )
                already_restored = False
            else:
                raise AccountSwitchRefused(
                    "seat_store_changed", self._SEAT_STORE_CHANGED_ON_ROLLBACK
                )
            self._journal_rolled_back(
                connection,
                switch_id,
                identity,
                intent,
                restored_version=preserved_version,
                already_restored=already_restored,
                landed_from_receipt=False,
                advanced_event_id=None,
            )

    async def _complete_canonical_rollback(
        self,
        switch_id: str,
        identity: SwitchIdentity,
        intent: EventRecord,
        events: list[EventRecord],
        *,
        budget: Deadline,
    ) -> None:
        """INFRA-388 B4 as corrected by b1781394 packet 6: re-mirror the
        bound canonical store (read-only source) on behalf of the
        completed switch that OWNS the seat's mirror, in an intent /
        effect / receipt sequence whose durable expected restore version
        is always the exact version about to be written:

        - transaction A (short, revision CAS): prove the owner and the
          binding, read the canonical store (its CURRENT version is what
          gets mirrored -- the store renews natively; an exact-version
          pin would wedge) and the live seat store. Already the current
          canonical version -> receipt only. Exactly one of the versions
          this rollback durably committed to (the intent's recorded
          ``restore_credential_version`` or any later
          ``rollback_restore_advanced``, :func:`_rollback_restore_receipts`)
          -> the restore LANDED before a crash: receipt only, naming that
          version and its recorded expiry (``landed_from_intent_receipt``).
          Still the mirror this switch wrote -> a write is needed: when
          the canonical version differs from the newest committed restore
          version, journal ``rollback_restore_advanced`` (the exact
          post-read version and expiry that WILL be written) and commit.
          Anything else -> ``seat_store_changed``, zero writes; a COMPLETE
          credential of another version is a login (``_LoginDetected``).
        - transaction B (short, fresh revision CAS): re-prove the owner,
          re-read the canonical store -- it must still be exactly the
          advanced version (another rotation in between refuses
          ``credential_changed_since_probe``, origin ``source``, zero
          writes; the intent and its advance stay pending and the next
          resume/abandon advances again), re-read the seat (still the
          mirror; a login supersedes), write, read back, then journal
          ``mirror_restored`` on the owner and ``rolled_back``.

        Store reads and the bounded external write only -- no native
        turn under either lock.

        Critique of ``6c3a5d3d`` (F4): rule 3b's ``stored_login:<alias>``
        takes this same path. It differs in exactly two ways, both
        parameters rather than branches: the source DIRECTORY comes from
        the intent (``restore_source_dir``, resolved from the seed's own
        record) instead of the account registry, and there is no owner
        switch and no canonical binding to prove -- see
        :meth:`_prove_canonical_mirror_owner`. Everything else, including
        the advance-then-write receipt sequence, is shared."""

        restore_source = str(intent.payload.get("restore_source") or "")
        stored_login = restore_source.startswith(f"{STORED_LOGIN_SOURCE_KIND}:")
        canonical_alias = restore_source.partition(":")[2]
        recorded_dir = intent.payload.get("restore_source_dir")
        source_dir = (
            Path(str(recorded_dir))
            if recorded_dir
            else self._read_only_restore_source_dir(identity, restore_source)
        )
        assert source_dir is not None
        expected_live_version = intent.payload.get("expected_live_credential_version")
        seat_config = self._registry.get(identity.source_alias).config_dir
        receipts = _rollback_restore_receipts(events, intent)
        expected_restore = next(reversed(receipts)) if receipts else None
        advanced_event_id: str | None = (
            receipts[expected_restore][1] if expected_restore is not None else None
        )
        with self._database.transaction() as connection:
            prove_seat_linkage_in(connection, identity.linkage)
            _cas_switch_revision(connection, switch_id, events)
            owner_id, owner_events = self._prove_canonical_mirror_owner(
                connection,
                identity,
                intent,
                canonical_alias,
                stored_login=stored_login,
            )
            canonical_credential = await self._read_complete_canonical(
                source_dir, budget=budget
            )
            current_version = _live_version(canonical_credential)
            current_expiry = _expires_at_datetime(canonical_credential)
            acceptable: list[str | None] = [
                current_version,
                *receipts,
                expected_live_version,
            ]
            _live, live_version = await self._expect_seat_store(
                identity, acceptable, budget=budget, context="rollback"
            )
            if live_version == current_version:
                self._journal_canonical_rollback_receipts(
                    connection,
                    switch_id,
                    identity,
                    intent,
                    owner_id=owner_id,
                    owner_events=owner_events,
                    canonical_alias=canonical_alias,
                    restored_version=str(current_version),
                    expires_at=current_expiry,
                    already_restored=True,
                    landed_from_receipt=False,
                    advanced_event_id=None,
                )
                return
            if live_version is not None and live_version in receipts:
                # The restore this rollback committed to LANDED and the
                # process died before the receipt; the canonical store
                # has renewed since. The committed version -- recorded by
                # the intent or advanced before the write -- is the crash
                # receipt: nothing is written and the owner's renewal
                # advances the mirror from it.
                raw_expiry, landed_advance_id = receipts[live_version]
                self._journal_canonical_rollback_receipts(
                    connection,
                    switch_id,
                    identity,
                    intent,
                    owner_id=owner_id,
                    owner_events=owner_events,
                    canonical_alias=canonical_alias,
                    restored_version=live_version,
                    expires_at=(
                        datetime.fromisoformat(str(raw_expiry)) if raw_expiry else None
                    ),
                    already_restored=True,
                    landed_from_receipt=True,
                    advanced_event_id=landed_advance_id,
                )
                return
            if live_version != expected_live_version:
                raise AccountSwitchRefused(
                    "seat_store_changed", self._SEAT_STORE_CHANGED_ON_ROLLBACK
                )
            if current_version != expected_restore:
                # Packet 6: BEFORE the external restore write, advance the
                # durable expected restore version to the exact post-read
                # version that will be written -- under the owner and
                # revision checks above -- so a crash after the write
                # leaves a receipt the replay recognizes.
                advance = self._events.append(
                    connection,
                    EventInput(
                        event_type=_ROLLBACK_RESTORE_ADVANCED,
                        aggregate_type="account_switch",
                        aggregate_id=switch_id,
                        payload={
                            "seat_alias": identity.source_alias,
                            "destination_alias": identity.destination_alias,
                            "account_key": str(intent.payload["account_key"]),
                            "restore_source": restore_source,
                            "restore_source_dir": str(source_dir),
                            "rollback_intent_event_id": intent.event_id,
                            "previous_restore_credential_version": expected_restore,
                            "restore_credential_version": current_version,
                            "restore_expires_at": (
                                current_expiry.isoformat() if current_expiry else None
                            ),
                            "mirror_owner_switch_id": owner_id,
                        },
                    ),
                )
                advanced_event_id = advance.event_id
        # Transaction B: the effect and its receipt, under a fresh CAS.
        events = self._switch_events(switch_id)
        with self._database.transaction() as connection:
            prove_seat_linkage_in(connection, identity.linkage)
            _cas_switch_revision(connection, switch_id, events)
            owner_id, owner_events = self._prove_canonical_mirror_owner(
                connection,
                identity,
                intent,
                canonical_alias,
                stored_login=stored_login,
            )
            canonical_credential = await self._read_complete_canonical(
                source_dir, budget=budget
            )
            if _live_version(canonical_credential) != current_version:
                raise AccountSwitchRefused(
                    "credential_changed_since_probe",
                    "the canonical store this rollback re-mirrors rotated again "
                    "between the journaled restore version and the write; "
                    "nothing was written -- the rollback intent and its advanced "
                    "restore version stay pending and the next resume or abandon "
                    "advances to the current version and restores from it",
                    switch_id=switch_id,
                    origin="source",
                )
            # Immediately before the write the seat must still hold the
            # mirror (a login in between supersedes; anything else drifts).
            await self._require_seat_store_version(
                identity,
                expected_live_version,
                budget=budget,
                context="rollback_write_final",
                detail=self._SEAT_STORE_CHANGED_ON_ROLLBACK,
            )
            # INFRA-388 B1: the one write guard, immediately before the
            # mutating call.
            self._assert_writable_seat_store(seat_config, connection)
            await _mutate_under_budget(
                budget,
                self._credential_store.write_access_only,
                seat_config,
                canonical_credential,
                key=intent.event_id,
            )
            read_back = _live_version(
                await _under_budget(budget, self._credential_store.read, seat_config)
            )
            if read_back != current_version:
                raise _RestoreUnverified(
                    "the seat store did not read back as the preserved "
                    "credential after the restore"
                )
            self._journal_canonical_rollback_receipts(
                connection,
                switch_id,
                identity,
                intent,
                owner_id=owner_id,
                owner_events=owner_events,
                canonical_alias=canonical_alias,
                restored_version=str(current_version),
                expires_at=current_expiry,
                already_restored=False,
                landed_from_receipt=False,
                advanced_event_id=advanced_event_id,
            )

    def _prove_canonical_mirror_owner(
        self,
        connection: Any,
        identity: SwitchIdentity,
        intent: EventRecord,
        canonical_alias: str,
        *,
        stored_login: bool = False,
    ) -> tuple[str | None, list[EventRecord]]:
        """Inside a rollback's write transaction: the canonical alias must
        still be bound to the seat's account and a completed, adopted
        switch must still OWN the seat's mirror of it (critique F2: the
        re-mirror is performed on that owner's behalf and its
        ``mirror_restored`` receipt is written under this same lock; a
        competing ``refresh_mirror`` on the owner that read its journal
        earlier then loses its own revision CAS). ``_RestoreUnverified``
        otherwise.

        ``stored_login`` is rule 3b's source (critique of ``6c3a5d3d``,
        F4), and it has NEITHER of those two proofs by construction: the
        seat's access-only mirror was written by the INFRA-406 SEED, so
        no completed switch owns it, and nobody ever ran
        ``verify-account --kind canonical`` on the stored login's alias.
        Its positive proof is the seed's OWN newest record -- the very
        lookup this switch resolved the source from -- and the answer is
        ``(None, [])``: there is no owner to journal a ``mirror_restored``
        receipt on, because the mirror's owner is the seed, which
        re-derives everything it needs from the store itself."""

        if stored_login:
            # Correction 1d541f3b packet 1: the same slot rule the source
            # was resolved through (:func:`_stored_login_seed_for_seat`)
            # -- the seat's own seed before any switch, the destination
            # slot's seed after one.
            seeded = _stored_login_seed_for_seat(connection, identity.source_alias)
            if seeded is None or str(seeded.get("account_alias") or "") != (
                canonical_alias
            ):
                raise _RestoreUnverified(
                    "no seat-store seed names the stored login this rollback "
                    "re-mirrors as the account the seat mirrors"
                )
            return None, []
        binding = _latest_alias_binding(connection, "canonical", canonical_alias)
        expected_uuid = intent.payload.get("account_uuid_fingerprint")
        if binding is None or (
            str(binding.payload.get("account_uuid_fingerprint") or "")
            != str(expected_uuid or "")
        ):
            raise _RestoreUnverified(
                "the canonical account this rollback re-mirrors is no "
                "longer bound to the seat's account"
            )
        owner_id = self._mirror_owner_for(
            connection, identity.source_alias, canonical_alias
        )
        # An intent journaled before this receipt existed carries no
        # owner; one that does must still name it.
        recorded_owner = intent.payload.get("mirror_owner_switch_id")
        if owner_id is None or (
            recorded_owner is not None and owner_id != recorded_owner
        ):
            raise _RestoreUnverified(
                "no completed switch owns the seat's mirror of the "
                "canonical account this rollback re-mirrors"
            )
        owner_events = _switch_events_on(connection, owner_id)
        if _terminal_event(owner_events) != "completed" or (
            not _store_currently_adopted(owner_events)
        ):
            raise _RestoreUnverified(
                "the switch that owns the seat's canonical mirror is "
                "not a completed, adopted switch"
            )
        return owner_id, owner_events

    async def _read_complete_canonical(
        self, source_dir: Path, *, budget: Deadline
    ) -> dict[str, Any]:
        """The READ-ONLY store a rollback re-mirrors (a canonical
        account's, or rule 3b's stored login), which must still hold a
        COMPLETE credential (``_RestoreUnverified`` otherwise)."""

        canonical_credential = await _under_budget(
            budget,
            self._credential_store.read,
            source_dir,
        )
        if not _credential_complete(canonical_credential):
            raise _RestoreUnverified(
                "the canonical account store this rollback re-mirrors "
                "no longer holds a complete credential"
            )
        assert canonical_credential is not None
        return dict(canonical_credential)

    def _journal_canonical_rollback_receipts(
        self,
        connection: Any,
        switch_id: str,
        identity: SwitchIdentity,
        intent: EventRecord,
        *,
        owner_id: str | None,
        owner_events: list[EventRecord],
        canonical_alias: str,
        restored_version: str,
        expires_at: datetime | None,
        already_restored: bool,
        landed_from_receipt: bool,
        advanced_event_id: str | None,
    ) -> None:
        # ``owner_id`` is ``None`` only for rule 3b's stored-login source
        # (critique F4): no completed switch owns that mirror, so there
        # is no owner aggregate to write the ``mirror_restored`` receipt
        # on -- the seed re-derives the mirror it owns from the store.
        if owner_id is not None:
            self._journal_mirror_restored(
                connection,
                owner_id,
                owner_events,
                identity=identity,
                canonical_alias=canonical_alias,
                restored_version=restored_version,
                expires_at=expires_at,
                rolled_back_switch_id=switch_id,
                rollback_intent_event_id=intent.event_id,
            )
        self._journal_rolled_back(
            connection,
            switch_id,
            identity,
            intent,
            restored_version=restored_version,
            already_restored=already_restored,
            landed_from_receipt=landed_from_receipt,
            advanced_event_id=advanced_event_id,
        )

    def _journal_rolled_back(
        self,
        connection: Any,
        switch_id: str,
        identity: SwitchIdentity,
        intent: EventRecord,
        *,
        restored_version: str | None,
        already_restored: bool,
        landed_from_receipt: bool,
        advanced_event_id: str | None,
        reason: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        """The ``account_switch.rolled_back`` receipt. Packet 6:
        ``restore_advanced_event_id`` names the ``rollback_restore_advanced``
        whose version this receipt records (``None`` when the version is
        the intent's own or the current canonical one).

        ``reason`` defaults to the intent's own; INFRA-466's superseded
        receipt (:meth:`_journal_rollback_superseded`) names
        :data:`_SUPERSEDED_BY_HAND_BACK` instead and carries the
        hand-back it yields to in ``extra``."""

        self._events.append(
            connection,
            EventInput(
                event_type="account_switch.rolled_back",
                aggregate_type="account_switch",
                aggregate_id=switch_id,
                payload={
                    "seat_alias": identity.source_alias,
                    "destination_alias": identity.destination_alias,
                    "account_key": str(intent.payload["account_key"]),
                    "reason": (
                        reason
                        if reason is not None
                        else str(intent.payload.get("reason") or "")
                    ),
                    "restore_source": str(
                        intent.payload.get("restore_source") or "preserved"
                    ),
                    "restored_credential_version": restored_version,
                    "already_restored": already_restored,
                    "landed_from_intent_receipt": landed_from_receipt,
                    "restore_advanced_event_id": advanced_event_id,
                    **dict(extra or {}),
                },
            ),
        )

    def _journal_mirror_restored(
        self,
        connection: Any,
        owner_id: str,
        owner_events: list[EventRecord],
        *,
        identity: SwitchIdentity,
        canonical_alias: str,
        restored_version: str,
        expires_at: datetime | None,
        rolled_back_switch_id: str,
        rollback_intent_event_id: str,
    ) -> None:
        """Critique F2: the ``account_switch.mirror_restored`` receipt on
        the mirror's OWNER (the seat's newest completed switch), in the
        rollback's own write transaction, when the version the rollback
        re-mirrored differs from the owner's newest mirror state (a
        replayed rollback whose owner already records it appends
        nothing). ``_latest_mirror_state`` reads it, so the owner's
        ``refresh_mirror`` compares the live seat store against the
        version actually there; any pending mirror-refresh intent of the
        owner is closed by it (its expected ``before`` was provably
        overwritten by the rolled-back switch's mirror)."""

        owner_version, _ = _latest_mirror_state(owner_events)
        if owner_version == restored_version:
            return
        pending = _pending_mirror_refresh_intent(owner_events)
        self._events.append(
            connection,
            EventInput(
                event_type=_MIRROR_RESTORED,
                aggregate_type="account_switch",
                aggregate_id=owner_id,
                payload={
                    "seat_alias": identity.source_alias,
                    "destination_alias": canonical_alias,
                    "destination_kind": "canonical",
                    "before_credential_version": owner_version,
                    "destination_credential_version": restored_version,
                    "destination_expires_at": (
                        expires_at.isoformat() if expires_at else None
                    ),
                    "rolled_back_switch_id": rolled_back_switch_id,
                    "rollback_intent_event_id": rollback_intent_event_id,
                    "supersedes_intent_event_id": (
                        pending.event_id if pending is not None else None
                    ),
                },
            ),
        )

    async def _roll_back(
        self,
        switch_id: str,
        identity: SwitchIdentity,
        events: list[EventRecord],
        reason: str,
    ) -> None:
        """The barrier's rollback: intent, then restore + verified receipt.

        Draws a FRESH recovery budget of the configured size rather than
        the attempt's own ``Deadline``: by construction the barrier
        fails most often because that budget is exhausted, and the step
        that returns the seat to its original credential must never be
        starved by the very exhaustion that triggered it. It is still
        bounded and still never blocks the event loop (critique F1)."""

        budget = _new_deadline(self._adoption_poll_deadline_seconds, self._monotonic)
        await self._journal_rollback_intent(
            switch_id, identity, events, reason=reason, budget=budget
        )
        await self._complete_rollback(switch_id, identity, budget=budget)

    # -- phase 2 (fence): read-only pre-conditions, then the durable
    #    dispatch-fence write ------------------------------------------

    def _begin(
        self,
        switch_id: str,
        *,
        cell_id: str,
        session_id: str,
        worker_generation: int,
        source_alias: str,
        destination_alias: str,
        nonce: str,
        linkage: SeatLinkage | None = None,
        seat_account_fingerprint: str | None = None,
        seat_account_uuid_fingerprint: str | None = None,
        destination_kind: str = "seat",
    ) -> None:
        """Phase 2 (fence): every pre-condition is re-proven INSIDE the
        one ``BEGIN IMMEDIATE`` that writes ``account_switch.begun``, and
        a refusal anywhere in it leaves zero writes and no open fence:

        - the exact :class:`SeatLinkage` ``execute`` proved just before
          (``linkage``; proven fresh here when a caller omits it) --
          packet 2's shared :func:`prove_seat_linkage_in`;
        - the aggregate's revision CAS (a brand-new switch id has no
          events; packet 2);
        - no OTHER open switch on this cell (security-critique defect 2:
          the write lock serializes a concurrent ``_begin``);
        - no live rotation claim (INFRA-510: live helper children no
          longer refuse -- they share the seat's credential store);
        - the destination pre-checks a resume's ``verify_destination``
          re-proves later -- alias differs and is known, and the
          destination account's all-models meters are not exhausted
          (INFRA-510) -- so a capacity refusal through ``execute``/the
          CLI writes nothing;
        - packet 1c: no other in-flight switch is adopting/restoring a
          credential store this switch would write or read;
        - critique F4, account level: with ``seat_account_fingerprint``
          (the seat's freshly probed real account, ``execute`` supplies
          it) no other open switch is preserving/restoring that SAME
          account's credential -- journaled on ``begun`` so a later
          switch can compare against it before either verifies. The
          same check runs again inside ``_verify_destination``'s write
          transaction as defense in depth.
        """

        with self._database.transaction() as connection:
            expected = linkage
            if expected is None:
                expected = _prove_seat(
                    connection,
                    cell_id=cell_id,
                    session_id=session_id,
                    worker_generation=worker_generation,
                    source_alias=source_alias,
                )
            else:
                prove_seat_linkage_in(connection, expected)
            try:
                _cas_switch_revision(connection, switch_id, [])
            except _SwitchSettled as settled:
                raise AccountSwitchRefused(
                    "stale_phase",
                    f"account switch {switch_id} already exists and is "
                    f"{_terminal_event(settled.events)}; nothing was written",
                ) from None
            already_open = open_switch_for_cell_in(connection, cell_id)
            if already_open is not None:
                raise AccountSwitchRefused(
                    "switch_in_progress",
                    f"cell {cell_id!r} already has an open account switch "
                    f"{already_open}; only one account switch runs on a "
                    "cell at a time",
                )
            # INFRA-510: no live-children refusal. A helper runs in the
            # seat's own process tree against the same credential store,
            # so it switches with the session rather than blocking it.
            if _rotation_owner_in(connection, cell_id) is not None:
                raise AccountSwitchRefused(
                    "rotation_in_progress",
                    f"cell {cell_id!r} has a live rotation attempt claim; "
                    "an account switch never runs alongside one",
                )
            self._check_destination_admissible(
                source_alias, destination_alias, destination_kind
            )
            # INFRA-388 B1: a switch can only ever adopt INTO a writable
            # seat store -- refused here, before the fence, with zero
            # writes, rather than at the first store write.
            self._assert_writable_seat_store(
                self._registry.get(source_alias).config_dir, connection
            )
            self._check_store_not_in_use(
                connection,
                switch_id=switch_id,
                source_alias=source_alias,
                destination_alias=destination_alias,
                destination_kind=destination_kind,
            )
            if seat_account_fingerprint is not None:
                self._check_account_not_in_use(
                    connection,
                    switch_id=switch_id,
                    seat_account_fingerprint=seat_account_fingerprint,
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="account_switch.begun",
                    aggregate_type="account_switch",
                    aggregate_id=switch_id,
                    payload={
                        "cell_id": cell_id,
                        "session_id": session_id,
                        "worker_generation": worker_generation,
                        "source_alias": source_alias,
                        "destination_alias": destination_alias,
                        "destination_kind": destination_kind,
                        "nonce": nonce,
                        "linkage": expected.as_payload(),
                        "seat_account_fingerprint": seat_account_fingerprint,
                        "seat_account_uuid_fingerprint": (
                            seat_account_uuid_fingerprint
                        ),
                    },
                ),
            )

    def _check_destination_admissible(
        self, source_alias: str, destination_alias: str, destination_kind: str = "seat"
    ) -> datetime | None:
        """The read-only destination pre-conditions shared by ``_begin``
        (zero-write refusal) and ``_verify_destination`` (re-proof on
        resume): ``same_alias`` (seat destinations only -- a canonical
        alias is a different namespace, so seat ``max-a`` -> canonical
        ``max-a`` is a legitimate request and ``same_account`` decides
        it), ``destination_unknown_alias``, and the destination
        account's capacity.

        INFRA-510: capacity is judged on the all-models meters the usage
        census reads (weekly and session, :data:`ALL_MODELS_METERS`),
        never on the Fable-scoped week -- the fleet runs on Opus. It
        refuses ``destination_capped`` only when one of them is
        exhausted: in the destination account's newest attributed usage
        read (:meth:`_destination_account_usage`), or through a live
        durable session cap on a seat alias running that account. A live
        monthly-spend cap (a hard account-level cap, not a usage meter)
        on any of those aliases also refuses. No reading at all is not a
        refusal. Returns the all-models weekly
        reset instant of that read (journaled as ``capacity_resets_at``)."""

        try:
            store_kind_of(destination_kind)
        except ValueError as error:
            raise AccountSwitchRefused(
                "destination_unknown_alias", str(error)
            ) from error
        if destination_kind == "seat" and destination_alias == source_alias:
            raise AccountSwitchRefused(
                "same_alias",
                "the destination alias must differ from the seat's current alias",
            )
        try:
            self._config_dir(destination_kind, destination_alias)
            self._registry.get(source_alias)
        except ValueError as error:
            raise AccountSwitchRefused(
                "destination_unknown_alias", str(error)
            ) from error
        now = self._now()
        label = f"{destination_kind} {destination_alias!r}"
        usage, account_aliases = self._destination_account_usage(
            destination_kind, destination_alias, exclude_alias=source_alias
        )
        exhausted = exhausted_meter(usage, now)
        if exhausted is not None:
            meter, resets_at = exhausted
            until = (
                f"until {resets_at.isoformat()}"
                if resets_at is not None
                else "with no reset horizon"
            )
            raise AccountSwitchRefused(
                "destination_capped",
                f"{label}: the account's {meter} limit is exhausted {until}; "
                "nothing was written",
            )
        evidence = ProfileCapacityEvidence(self._database)
        for alias in account_aliases:
            # Merger 11276617 P3: a live monthly-spend cap is a hard,
            # account-level cap with no reset -- not one of the usage
            # meters -- so it keeps refusing, exactly as the shared
            # predicate always did.
            refusal = monthly_spend_refusal(alias, evidence) or (
                session_capacity_refusal(alias, now, evidence)
            )
            if refusal is not None:
                via = (
                    ""
                    if alias == destination_alias and destination_kind == "seat"
                    else f"linked account {alias!r} (same account): "
                )
                raise AccountSwitchRefused(
                    "destination_capped", f"{label}: {via}{refusal.text}"
                )
        return weekly_reset(usage)

    def _source_weekly_reset(self, seat_alias: str) -> datetime | None:
        """INFRA-510: the seat's CURRENT account's all-models weekly reset,
        from the seat's own cache, or ``None`` when it cannot be trusted:
        no reading, a week that already reset, or a cache fetched no later
        than the seat's newest account (re)binding or hand-back (it may
        describe the account the seat ran before)."""

        seat_config = self._registry.get(seat_alias).config_dir
        usage = self._usage_cache.read(seat_config)
        reset = weekly_reset(usage)
        fetched_at = _fetched_at_ms(usage)
        if reset is None or fetched_at is None or reset <= self._now():
            return None
        row = self._database.execute(
            "SELECT occurred_at FROM events WHERE ("
            "event_type IN ('account_switch.bound', ?) "
            "AND json_extract(payload_json, '$.seat_alias') = ?) OR ("
            "event_type = 'account_alias.bound' "
            "AND json_extract(payload_json, '$.kind') = 'seat' "
            "AND json_extract(payload_json, '$.alias') = ?) "
            "ORDER BY sequence DESC LIMIT 1",
            (HANDED_BACK_EVENT, seat_alias, seat_alias),
        ).fetchone()
        if row is not None:
            rebound_at = datetime.fromisoformat(str(row["occurred_at"]))
            if fetched_at <= rebound_at.timestamp() * 1000.0:
                return None
        return reset

    def _destination_account_uuid_fingerprint(
        self, kind: str, alias: str
    ) -> str | None:
        """The account ``(kind, alias)``'s store runs: its newest durable
        binding's UUID fingerprint, else its login artifact's."""

        if kind == "canonical":
            binding = _latest_alias_binding(self._database, "canonical", alias)
            bound = (
                str(binding.payload.get("account_uuid_fingerprint") or "")
                if binding is not None
                else ""
            )
        else:
            bound = (
                ProfileCapacityEvidence(self._database).account_uuid_fingerprint(
                    alias
                )
                or ""
            )
        if bound:
            return bound
        login = self._read_login_account(self._config_dir(kind, alias))
        return _identity_fingerprint(login.account_uuid) if login else None

    def _destination_account_usage(
        self, kind: str, alias: str, *, exclude_alias: str
    ) -> tuple[Mapping[str, Any] | None, list[str]]:
        """INFRA-510: the destination account's newest usage read and the
        seat aliases currently running that account.

        Reuses the existing readers, no new meter store: each candidate
        directory's ``cachedUsageUtilization`` through the
        :class:`UsageCachePort`, and each seat's account through its
        newest binding (``ProfileCapacityEvidence``) or, unbound, its
        login artifact. Candidates are the destination's own directory
        and every seat directory running the same account, never
        ``exclude_alias`` (the switching seat). The newest read by
        ``fetchedAtMs`` wins. Attribution is by directory, not by the
        cache's own ``accountUuid``, which names the directory's
        original login even after a switch (see
        :func:`usage_shows_destination`)."""

        fingerprint = self._destination_account_uuid_fingerprint(kind, alias)
        directories: list[Path] = [self._config_dir(kind, alias)]
        aliases: list[str] = [alias] if kind == "seat" else []
        if fingerprint is not None:
            bound = ProfileCapacityEvidence(
                self._database
            )._latest_account_fingerprints(prefer_uuid=True)
            for profile in self._registry.profiles:
                if profile.alias in (exclude_alias, alias):
                    continue
                current = bound.get(profile.alias)
                if current is None:
                    login = self._read_login_account(profile.config_dir)
                    current = (
                        _identity_fingerprint(login.account_uuid) if login else None
                    )
                if current == fingerprint:
                    directories.append(profile.config_dir)
                    aliases.append(profile.alias)
        newest: Mapping[str, Any] | None = None
        for directory in directories:
            usage = self._usage_cache.read(directory)
            fetched_at = _fetched_at_ms(usage)
            if fetched_at is None:
                continue
            if newest is None or fetched_at > (_fetched_at_ms(newest) or 0.0):
                newest = usage
        return newest, aliases

    def _check_store_not_in_use(
        self,
        connection: Any,
        *,
        switch_id: str,
        source_alias: str,
        destination_alias: str,
        destination_kind: str = "seat",
    ) -> None:
        """Packet 1c: refuse ``store_in_use`` (zero writes) when another
        in-flight switch is MUTATING (adopting a mirror into, or
        restoring the preserved original into) a credential store this
        switch would write (its own seat store) or read (its destination
        store), or would read the store THIS switch mutates. A store is
        identified by its ``config_dir`` real path. Shared READ-ONLY use
        -- two open switches mirroring FROM the same destination, or
        another lane simply running on the destination's account -- is
        never refused: the hazard is two writers on one store, not
        shared subscriptions."""

        try:
            own_source = _normalized_path(
                str(self._registry.get(source_alias).config_dir)
            )
            own_destination = _normalized_path(
                str(self._config_dir(destination_kind, destination_alias))
            )
        except ValueError:
            return  # an unknown alias is refused as destination_unknown_alias
        for other in _open_switches_on(connection, None):
            if other.switch_id == switch_id:
                continue
            try:
                other_source = _normalized_path(
                    str(self._registry.get(other.source_alias).config_dir)
                )
            except ValueError:
                continue
            try:
                other_destination: str | None = _normalized_path(
                    str(
                        self._config_dir(
                            other.destination_kind, other.destination_alias
                        )
                    )
                )
            except ValueError:
                other_destination = None
            if other_source in (own_source, own_destination):
                raise AccountSwitchRefused(
                    "store_in_use",
                    f"the credential store of profile {other.source_alias!r} is "
                    f"being adopted or restored by open account switch "
                    f"{other.switch_id} (cell {other.cell_id!r}); this switch "
                    "would write or read that same store, so it is refused "
                    "until that switch completes or is abandoned",
                )
            if other_destination is not None and other_destination == own_source:
                raise AccountSwitchRefused(
                    "store_in_use",
                    f"open account switch {other.switch_id} (cell "
                    f"{other.cell_id!r}) is mirroring from the credential "
                    f"store of profile {source_alias!r}, which this switch "
                    "would overwrite; refused until that switch completes "
                    "or is abandoned",
                )

    def _check_account_not_in_use(
        self,
        connection: Any,
        *,
        switch_id: str,
        seat_account_fingerprint: str,
    ) -> None:
        """Packet 1c, account level (critique F4: now inside ``_begin``'s
        transaction too): the preserved-credential vault is keyed by the
        SEAT's account fingerprint, so another in-flight switch whose
        seat runs the same account -- journaled on its ``begun`` (F4) or
        proven at its ``destination_verified`` -- is (or is about to be)
        preserving/restoring that very item. Refuses ``store_in_use``,
        zero writes; read on the caller's write connection so two
        concurrent begins/verifications serialize on the write lock."""

        for other in _open_switches_on(connection, None):
            if other.switch_id == switch_id:
                continue
            for event in _switch_events_on(connection, other.switch_id):
                if event.event_type not in (
                    "account_switch.begun",
                    "account_switch.destination_verified",
                ):
                    continue
                recorded = event.payload.get("seat_account_fingerprint")
                if recorded is not None and str(recorded) == seat_account_fingerprint:
                    raise AccountSwitchRefused(
                        "store_in_use",
                        f"open account switch {other.switch_id} (cell "
                        f"{other.cell_id!r}) is preserving or restoring the "
                        "credentials of the same underlying account this "
                        "seat runs; refused until it completes or is "
                        "abandoned -- nothing was written",
                    )

    async def _probe_account(
        self, alias: str, *, budget: Deadline, role: str, kind: str = "seat"
    ) -> AccountIdentity:
        """THE fresh ``claude auth status`` read of ``(kind, alias)``'s
        real account (INFRA-370 steering point 2), run off the event
        loop under the attempt's one ``Deadline`` (critique F1). PASSIVE
        (live verification 2026-09-19): it reads ``orgId``/``email``,
        ``configDirectory`` and ``loggedIn`` from the stored credential
        and never rewrites the artifact -- causal identity evidence
        comes only from the bounded turn in :meth:`_probe_verified`.
        Refuses
        ``account_identity_unavailable`` when nothing resolves,
        ``grant_revoked`` (INFRA-388 B5) when the probe reports the
        store LOGGED OUT while the store still holds a complete
        credential, and ``identity_probe_mismatch`` when the probe's OWN
        ``configDirectory`` disagrees with the profile it was launched
        against (a stale or misrouted probe; both sides normalized with
        ``os.path.realpath``, defect 6). A double that leaves
        ``config_directory`` unset is not checked."""

        try:
            config_dir = self._config_dir(kind, alias)
        except ValueError as error:
            raise AccountSwitchRefused(
                "destination_unknown_alias", str(error)
            ) from error
        # Correction b1781394 packet 3: the passive probe runs under the
        # documented scrubbed environment, never the raw launch env.
        env = self._probe_env(kind, alias)
        origin = _origin_of_role(role)
        resolved = await _under_budget(budget, self._account_identity.resolve, env)
        if resolved is not None and not resolved.logged_in:
            stored = await _under_budget(
                budget, self._credential_store.read, config_dir
            )
            if _credential_complete(stored):
                raise AccountSwitchRefused(
                    "grant_revoked",
                    f"the {role}'s store ({kind} {alias!r}) holds a complete "
                    "credential but a fresh native probe reports it logged "
                    "out: its grant is revoked; nothing was written or deleted",
                    origin=origin,
                )
            resolved = None
        if resolved is None:
            raise AccountSwitchRefused(
                "account_identity_unavailable",
                f"the {role}'s real account identity (orgId and email) could "
                f"not be resolved from a fresh probe of {kind} {alias!r}; "
                "nothing was written",
                origin=origin,
            )
        if resolved.config_directory is not None and _normalized_path(
            resolved.config_directory
        ) != _normalized_path(str(config_dir)):
            raise AccountSwitchRefused(
                "identity_probe_mismatch",
                f"the {role} identity probe's own configDirectory disagreed "
                f"with profile {alias!r}'s config_dir",
                origin=origin,
            )
        return resolved

    # -- durable replay/resume core ------------------------------------

    def _switch_events(self, switch_id: str) -> list[EventRecord]:
        return _switch_events_on(self._database, switch_id)

    @staticmethod
    def _identity_from_events(events: list[EventRecord]) -> SwitchIdentity:
        begun = next(e for e in events if e.event_type == "account_switch.begun")
        payload = begun.payload
        raw_linkage = payload.get("linkage")
        if not isinstance(raw_linkage, Mapping):
            raise AccountSwitchRefused(
                "identity_mismatch",
                f"account switch {begun.aggregate_id} journaled no seat "
                "linkage at begin; it cannot be proven against the seat and "
                "is refused",
            )
        return SwitchIdentity(
            cell_id=str(payload["cell_id"]),
            session_id=str(payload["session_id"]),
            worker_generation=int(payload["worker_generation"]),
            source_alias=str(payload["source_alias"]),
            destination_alias=str(payload["destination_alias"]),
            linkage=SeatLinkage.from_payload(raw_linkage),
            destination_kind=str(payload.get("destination_kind") or "seat"),
        )

    @staticmethod
    def _settled_outcome(
        switch_id: str, identity: SwitchIdentity, events: list[EventRecord]
    ) -> AccountSwitchOutcome | None:
        """The zero-write replay outcome for an already-terminal switch,
        or ``None`` while it is still open."""

        terminal = _terminal_event(events)
        if terminal == "completed":
            return AccountSwitchOutcome(
                ok=True,
                switch_id=switch_id,
                phase="completed",
                seat_alias=identity.source_alias,
                destination_alias=identity.destination_alias,
                cell_id=identity.cell_id,
                replay=True,
                detail="account switch already completed; no writes",
            )
        if terminal == "abandoned":
            return AccountSwitchOutcome(
                ok=True,
                switch_id=switch_id,
                phase="abandoned",
                seat_alias=identity.source_alias,
                destination_alias=identity.destination_alias,
                cell_id=identity.cell_id,
                replay=True,
                detail="this switch was abandoned; no writes",
            )
        return None

    async def _advance(
        self, switch_id: str, *, budget: Deadline | None = None
    ) -> AccountSwitchOutcome:
        events = self._switch_events(switch_id)
        identity = self._identity_from_events(events)
        settled = self._settled_outcome(switch_id, identity, events)
        if settled is not None:
            return settled
        # Resume re-proves the exact seat linkage fresh (read-only);
        # every phase below proves it AGAIN inside its own write
        # transaction, so this only fails fast before any external call.
        prove_seat_linkage_in(self._database, identity.linkage)
        # Packet 4e / critique F1: ONE end-to-end deadline for this
        # attempt (``execute`` minted it before its seat probe), shared
        # by every identity probe, credential store call, cache sleep,
        # cmux read/send and inference poll of every phase below.
        deadline = (
            budget
            if budget is not None
            else _new_deadline(self._adoption_poll_deadline_seconds, self._monotonic)
        )
        try:
            # INFRA-466: the ONE predicate, asked before either
            # reconciliation. A hand-back newer than this switch's own
            # mirror write means the seed owns the seat store again:
            # neither a pending mirror refresh nor a pending rollback can
            # be reconciled against it and no phase below may continue.
            # The refusal NAMES ``abandon`` -- the clearing command,
            # which supersedes the rollback with zero store writes --
            # instead of the old ``rollback_restore_failed`` retry loop
            # with no exit.
            superseded = _hand_back_superseding(
                self._database, identity.source_alias, events
            )
            if superseded is not None:
                raise self._superseded_by_hand_back(switch_id, identity, superseded)
            # Packet 3 (f53b8ff7): a pending mirror-refresh intent is
            # reconciled from the LIVE store first (receipt only, or the
            # typed drift refusal) -- never a second write here.
            await self._reconcile_mirror_refresh(switch_id, identity, budget=deadline)
            # Packet 3b: reconcile the LIVE seat store against a pending
            # rollback intent BEFORE deciding which phase comes next.
            await self._complete_rollback(switch_id, identity, budget=deadline)
            evidence = await self._verify_destination(
                switch_id, identity, events, budget=deadline
            )
            await self._adopt_store(
                switch_id, identity, evidence, events, budget=deadline
            )
            await self._run_barrier(switch_id, identity, events, deadline=deadline)
            return await self._bind(
                switch_id, identity, evidence, events, budget=deadline
            )
        except _SwitchSettled as settled_now:
            # A competing terminal transition (abandon, or a duplicate
            # resume's own bind) won its CAS first; this resume wrote
            # nothing and reports the settled state as a replay.
            outcome = self._settled_outcome(switch_id, identity, settled_now.events)
            assert outcome is not None
            return outcome

    # -- phase 3: verify_destination -----------------------------------

    async def _verify_destination(
        self,
        switch_id: str,
        identity: SwitchIdentity,
        events: list[EventRecord],
        *,
        budget: Deadline | None = None,
    ) -> SwitchEvidence:
        """Phase 3: freeze the exact account/version this switch will
        adopt. Packet 4d: the destination's account IDENTITY is read from
        its legitimate login artifact (``oauthAccount.accountUuid``,
        fingerprinted) -- never from a usage cache, which a freshly
        authorized profile does not have and a re-logged one has stale.
        Packet 3c: records whether the seat store holds a complete
        credential or one of this module's access-only mirrors and, for
        a mirror, the profile whose store is the fallback source of that
        account's complete credential."""

        # Every phase derives its decision from its OWN fresh read of the
        # aggregate and CASes on exactly that revision inside its write
        # transaction (packet 2); a caller's older list is never trusted.
        events = self._switch_events(switch_id)
        if budget is None:
            budget = _new_deadline(
                self._adoption_poll_deadline_seconds, self._monotonic
            )
        existing = next(
            (
                e
                for e in events
                if e.event_type == "account_switch.destination_verified"
            ),
            None,
        )
        if existing is not None:
            payload = existing.payload
            resets_at = payload.get("capacity_resets_at")
            expires_at = payload.get("destination_expires_at")
            uuid_fingerprint = payload.get("destination_account_uuid_fingerprint")
            if not uuid_fingerprint:
                raise AccountSwitchRefused(
                    "destination_account_changed",
                    f"account switch {switch_id} froze no destination login "
                    "identity at verification; it can never prove adoption "
                    "and is refused -- abandon it and begin a new switch",
                )
            source_alias = payload.get("full_credential_source_alias")
            source_dir = payload.get("full_credential_source_dir")
            seat_uuid = payload.get("seat_account_uuid_fingerprint")
            return SwitchEvidence(
                seat_account_fingerprint=str(payload["seat_account_fingerprint"]),
                destination_account_fingerprint=str(
                    payload["destination_account_fingerprint"]
                ),
                seat_credential_version=str(payload["seat_credential_version"]),
                destination_credential_version=str(
                    payload["destination_credential_version"]
                ),
                destination_expires_at=(
                    datetime.fromisoformat(str(expires_at)) if expires_at else None
                ),
                capacity_resets_at=(
                    datetime.fromisoformat(str(resets_at)) if resets_at else None
                ),
                destination_account_uuid_fingerprint=str(uuid_fingerprint),
                seat_credential_complete=bool(
                    payload.get("seat_credential_complete", True)
                ),
                full_credential_source_alias=(
                    str(source_alias) if source_alias else None
                ),
                seat_account_uuid_fingerprint=str(seat_uuid) if seat_uuid else None,
                full_credential_source_kind=str(
                    payload.get("full_credential_source_kind") or "seat"
                ),
                full_credential_source_dir=(
                    str(source_dir) if source_dir else None
                ),
            )
        # The same read-only pre-conditions ``_begin`` already proved with
        # zero writes (same_alias / unknown alias / the all-models meters,
        # INFRA-510), re-proven on a resume.
        capacity_resets_at = self._check_destination_admissible(
            identity.source_alias, identity.destination_alias, identity.destination_kind
        )
        destination_config = self._destination_config(identity)
        seat_config = self._registry.get(identity.source_alias).config_dir
        source_weekly_reset = self._source_weekly_reset(identity.source_alias)
        destination_label = (
            f"{identity.destination_kind} {identity.destination_alias!r}"
        )

        # Critique F1: store reads and identity probes run off the event
        # loop under the attempt's one budget.
        destination_credential = await _under_budget(
            budget, self._credential_store.read, destination_config
        )
        # INFRA-388 B5: a blanked/revoked grant is reported as such, for
        # that one store, before any "unreadable" mapping.
        if _revoked_shape(destination_credential):
            raise AccountSwitchRefused(
                "grant_revoked",
                f"destination {destination_label}'s credential store holds "
                "neither an access nor a refresh token (a revoked or blanked "
                "grant); nothing was written or deleted",
                origin="destination",
            )
        if not destination_credential or not destination_credential.get("accessToken"):
            raise AccountSwitchRefused(
                "destination_store_unavailable",
                f"destination {destination_label}'s credential store is unreadable",
                origin="destination",
            )
        seat_credential = await _under_budget(
            budget, self._credential_store.read, seat_config
        )
        if _revoked_shape(seat_credential):
            raise AccountSwitchRefused(
                "grant_revoked",
                f"seat profile {identity.source_alias!r}'s credential store "
                "holds neither an access nor a refresh token (a revoked or "
                "blanked grant); nothing was written or deleted",
                origin="seat",
            )
        if not seat_credential or not seat_credential.get("accessToken"):
            raise AccountSwitchRefused(
                "destination_store_unavailable",
                f"seat profile {identity.source_alias!r}'s credential "
                "store is unreadable",
                origin="seat",
            )

        # Correction 71a462c7 packet 1: a canonical destination must hold
        # a complete, natively renewable credential to be adopted from.
        self._require_canonical_complete(
            identity.destination_kind,
            destination_credential,
            f"destination {destination_label}",
        )

        # Steering point 2's extra identity check (the probe's OWN
        # ``configDirectory`` must agree with the profile it was launched
        # against) lives in ``_probe_account`` -- caught before it ever
        # informs ``same_account``. INFRA-388 B2 / correction 71a462c7
        # packet 1: each login artifact counts only when THIS operation's
        # own probe provably rewrote it (``_probe_verified``).
        # Packet 3c: a seat store without a refresh grant is one of this
        # module's own access-only mirrors -- its login artifact then
        # still describes the account that LOGGED IN, not the one it runs,
        # so it informs ``same_account`` only for a complete credential.
        seat_complete = _credential_complete(seat_credential)
        seat_uuid_fp: str | None = None
        if seat_complete:
            seat_identity, seat_uuid_fp = await self._probe_verified(
                "seat", identity.source_alias, budget=budget, role="seat", require=False
            )
        else:
            seat_identity = await self._probe_account(
                identity.source_alias, budget=budget, role="seat"
            )
        # Packet 4d / INFRA-388 B2: the destination's authoritative login
        # identity, causally verified by this operation's own probe. A
        # profile without an artifact cannot be adopted provably, so it
        # is refused here with zero writes rather than fabricated later;
        # an unproven artifact is ``account_identity_unverified``.
        destination_identity, destination_uuid_fp = await self._probe_verified(
            identity.destination_kind,
            identity.destination_alias,
            budget=budget,
            role="destination",
            require=True,
        )
        assert destination_uuid_fp is not None
        seat_account_fp = seat_identity.fingerprint()
        destination_account_fp = destination_identity.fingerprint()
        if seat_account_fp == destination_account_fp:
            raise AccountSwitchRefused(
                "same_account",
                "the destination profile is the same underlying account "
                "as the seat's current one",
            )
        if seat_complete and seat_uuid_fp == destination_uuid_fp:
            raise AccountSwitchRefused(
                "same_account",
                "the seat's and the destination's login artifacts name "
                "the same account",
            )
        full_credential_source_alias: str | None = None
        full_credential_source_kind = "seat"
        full_credential_source_dir: str | None = None
        if not seat_complete:
            prior = _latest_bound_for_seat(self._database, identity.source_alias)
            if prior is None:
                # Correction 2f9d56fb packet 2: a seat whose access-only
                # store the INFRA-406 SEED wrote has no completed switch
                # -- the seed is what put the mirror there, and its
                # ``seat_store.seeded`` event is the durable record of
                # which account it mirrors and where that account's
                # complete credential lives. Same lookup, same refusals
                # afterwards as a seat populated by hand; only the
                # directory the source is read from differs.
                seeded = _latest_seed_for_seat(
                    self._database, identity.source_alias
                )
                if seeded is None or not seeded.get("stored_login_dir"):
                    raise AccountSwitchRefused(
                        "source_credential_unavailable",
                        f"seat profile {identity.source_alias!r}'s store holds "
                        "an access-only mirror but neither a completed switch "
                        "nor a seat-store seed records which account it "
                        "mirrors; there is no complete credential to preserve. "
                        "Clears with: hermes-orchestrator seat-store reseed "
                        f"--alias {identity.source_alias} "
                        "[--replace-login] -- a seed ADOPTS an access-only "
                        "store no completed switch claims and journals which "
                        "account it mirrors, and the maintenance tick does "
                        "the same by itself within "
                        "SEAT_STORE_SEED_INTERVAL_SECONDS; --replace-login is "
                        "the escalation for a store the seed may not adopt "
                        "(a human login, or a completed switch's mirror)",
                    )
                full_credential_source_alias = (
                    str(seeded.get("account_alias") or "") or None
                )
                full_credential_source_kind = STORED_LOGIN_SOURCE_KIND
                # Critique F11: resolved ONCE, here, and carried through
                # the evidence instead of re-read in rule 3b.
                full_credential_source_dir = str(seeded["stored_login_dir"])
                if full_credential_source_alias is None:
                    raise AccountSwitchRefused(
                        "source_credential_unavailable",
                        f"the newest seat-store seed of {identity.source_alias!r} "
                        "names no account whose stored login holds the complete "
                        "credential of the account this seat runs",
                    )
            else:
                if str(prior.get("account_fingerprint") or "") != seat_account_fp:
                    raise AccountSwitchRefused(
                        "source_account_changed",
                        f"seat profile {identity.source_alias!r} runs a "
                        "different account than its newest completed switch "
                        "bound it to; nothing was written",
                    )
                seat_uuid_fp = (
                    str(prior.get("account_uuid_fingerprint") or "") or None
                )
                full_credential_source_alias = (
                    str(prior.get("destination_alias") or "") or None
                )
                full_credential_source_kind = str(
                    prior.get("destination_kind") or "seat"
                )
                if full_credential_source_alias is None:
                    raise AccountSwitchRefused(
                        "source_credential_unavailable",
                        f"seat profile {identity.source_alias!r}'s newest "
                        "completed switch names no destination profile to "
                        "preserve the mirrored account's complete credential "
                        "from",
                    )
                if full_credential_source_kind == "seat":
                    (
                        full_credential_source_alias,
                        full_credential_source_kind,
                        full_credential_source_dir,
                    ) = await self._resolve_mirrored_seat_source(
                        identity,
                        full_credential_source_alias,
                        budget=budget,
                    )

        destination_version = _credential_version(
            str(destination_credential["accessToken"])
        )
        seat_version = _credential_version(str(seat_credential["accessToken"]))
        expires_at = _expires_at_datetime(destination_credential)
        with self._database.transaction() as connection:
            prove_seat_linkage_in(connection, identity.linkage)
            _cas_switch_revision(connection, switch_id, events)
            # Packet 1c, account level -- defense in depth behind
            # ``_begin``'s own check (critique F4), re-read inside this
            # write transaction so two concurrent verifications
            # serialize on the write lock.
            self._check_account_not_in_use(
                connection,
                switch_id=switch_id,
                seat_account_fingerprint=seat_account_fp,
            )
            # INFRA-388 B3 / critique F6: a canonical destination's alias
            # binding is PROVEN here, inside the transaction the
            # verification rests on -- ``alias_unbound`` when no explicit
            # ``verify-account --kind canonical`` ever bound it (a switch
            # never binds one implicitly), ``alias_reassigned`` on a
            # different account; zero writes either way.
            if identity.destination_kind == "canonical":
                self._check_canonical_alias_binding(
                    connection, identity.destination_alias, destination_uuid_fp
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="account_switch.destination_verified",
                    aggregate_type="account_switch",
                    aggregate_id=switch_id,
                    payload={
                        "seat_alias": identity.source_alias,
                        "destination_alias": identity.destination_alias,
                        "destination_kind": identity.destination_kind,
                        "seat_account_fingerprint": seat_account_fp,
                        "seat_account_uuid_fingerprint": seat_uuid_fp,
                        "destination_account_fingerprint": destination_account_fp,
                        "destination_account_uuid_fingerprint": destination_uuid_fp,
                        "seat_credential_version": seat_version,
                        "destination_credential_version": destination_version,
                        "seat_credential_complete": seat_complete,
                        # INFRA-510: the SOURCE account's current weekly
                        # reset, read from the seat's own cache BEFORE the
                        # credential write -- the adoption meter proof
                        # compares against this durable value, never a
                        # later re-read of the (by then rewritten) cache.
                        "source_weekly_reset": (
                            source_weekly_reset.isoformat()
                            if source_weekly_reset is not None
                            else None
                        ),
                        "full_credential_source_alias": full_credential_source_alias,
                        "full_credential_source_kind": full_credential_source_kind,
                        "full_credential_source_dir": full_credential_source_dir,
                        "destination_expires_at": (
                            expires_at.isoformat() if expires_at else None
                        ),
                        "capacity_resets_at": (
                            capacity_resets_at.isoformat()
                            if capacity_resets_at is not None
                            else None
                        ),
                    },
                ),
            )
        return SwitchEvidence(
            seat_account_fingerprint=seat_account_fp,
            destination_account_fingerprint=destination_account_fp,
            seat_credential_version=seat_version,
            destination_credential_version=destination_version,
            destination_expires_at=expires_at,
            capacity_resets_at=capacity_resets_at,
            destination_account_uuid_fingerprint=destination_uuid_fp,
            seat_credential_complete=seat_complete,
            full_credential_source_alias=full_credential_source_alias,
            seat_account_uuid_fingerprint=seat_uuid_fp,
            full_credential_source_kind=full_credential_source_kind,
            full_credential_source_dir=full_credential_source_dir,
        )

    async def _resolve_mirrored_seat_source(
        self,
        identity: SwitchIdentity,
        source_alias: str,
        *,
        budget: Deadline,
    ) -> tuple[str | None, str, str | None]:
        """Correction 1d541f3b packet 1: where the COMPLETE credential of
        the account this seat runs lives, when the seat's newest completed
        switch mirrored another SEAT profile (``destination_kind ==
        "seat"``). Returns ``(alias, kind, stored_login_dir)`` for the
        evidence; zero writes on every path.

        Two shapes, decided by ONE read of that profile's store:

        - it holds a COMPLETE credential (a human ``/login`` in that
          pane, and every hand-populated test world): unchanged -- rule 3
          preserves from that profile store (``seat`` / no directory);
        - it holds an ACCESS-ONLY mirror, which is the only shape the
          INFRA-406 seed ever produces: the complete credential is in the
          stored login that slot's newest ``seat_store.seeded`` names, so
          this answers exactly what the seeded-source rule answers for a
          seat with no completed switch, and
          :meth:`_preserve_seat_credential` takes rule 3b -- the same one
          helper, :meth:`_stored_login_source`, not a second spelling.

        Was: with a ``bound`` row present the source was always the
        destination profile's STORE, so a seat the seed populated could
        be switched away from exactly ONCE (a -> b completed, b -> c
        refused ``source_credential_unavailable`` naming no clearing
        command) -- while a hand-populated seat switched again and again.

        A destination alias the registry no longer knows, and a store
        that is neither complete nor named by a seed, keep their previous
        behaviour: the first falls through to rule 3's own typed refusal,
        the second refuses here with the command that clears it."""

        try:
            source_config = self._registry.get(source_alias).config_dir
        except ValueError:
            # An alias the registry dropped: rule 3 raises the typed
            # ``source_credential_unavailable`` for it, with its message.
            return source_alias, "seat", None
        source_credential = await _under_budget(
            budget, self._credential_store.read, source_config
        )
        if _credential_complete(source_credential):
            return source_alias, "seat", None
        # ``_stored_login_slot_for_seat(self._database, identity.source_
        # alias)`` is this same ``source_alias`` by construction (both
        # read the seat's newest ``bound`` row); the rollback resolves it
        # through that helper at ITS time.
        seeded = _latest_seed_for_seat(self._database, source_alias)
        account_alias = str((seeded or {}).get("account_alias") or "") or None
        stored_login_dir = str((seeded or {}).get("stored_login_dir") or "")
        if account_alias is None or not stored_login_dir:
            raise AccountSwitchRefused(
                "source_credential_unavailable",
                f"seat profile {identity.source_alias!r} runs the account "
                f"its completed switch to {source_alias!r} mirrored, but "
                f"{source_alias!r}'s own store holds only an access-only "
                "mirror and no seat-store seed records which account it "
                "mirrors or where that account's complete credential is "
                "stored; nothing was written. Clears with: "
                f"hermes-orchestrator seat-store reseed --alias "
                f"{source_alias} -- a seed ADOPTS an access-only store no "
                "completed switch claims and journals which account it "
                "mirrors, and the maintenance tick does the same by itself "
                "within SEAT_STORE_SEED_INTERVAL_SECONDS; --replace-login "
                "is the escalation for a store the seed may not adopt",
                origin="source",
            )
        return account_alias, STORED_LOGIN_SOURCE_KIND, stored_login_dir

    # -- phase 4: adopt_store --------------------------------------------

    async def _read_destination_for_write(
        self,
        identity: SwitchIdentity,
        *,
        expected_account_fingerprint: str,
        expected_uuid_fingerprint: str,
        expected_version: str | None,
        budget: Deadline,
        switch_id: str | None = None,
    ) -> ProbedCredential:
        """Packet 3a, corrected by 71a462c7 packet 2: THE read -> causal
        probe -> re-read protocol performed at every external credential
        write that copies the destination's credential (``_adopt_store``'s
        mirror write, ``refresh_mirror``'s overwrite), in the same step as
        that write. In order: the LIVE destination store is read and its
        version compared against ``expected_version`` (when given --
        adoption writes exactly the version frozen at
        ``destination_verified``: ``destination_account_changed``
        otherwise); THIS step's own native probe causally verifies the
        login artifact (:meth:`_probe_verified`) whose ``accountUuid``
        fingerprint must equal the frozen ``expected_uuid_fingerprint``
        and whose auth-status fingerprint must equal
        ``expected_account_fingerprint`` (``destination_account_changed``
        otherwise); then -- because the native probe may itself rotate
        the store (the client renewing a near-expiry token) -- the store
        is read AGAIN and only that post-probe credential is returned.
        With ``expected_version`` given, a post-probe version that no
        longer equals it refuses ``credential_changed_since_probe``
        (zero writes; the intent that named the old version stays for
        reconciliation, never a write of an obsolete token); without it,
        the post-probe version is what the caller's intent names. An
        unreadable store refuses ``destination_store_unavailable``, a
        blanked one ``grant_revoked``, an access-only canonical one
        ``canonical_credential_incomplete``. The caller compares the
        returned :class:`ProbedCredential` once more immediately before
        its write (:meth:`_require_destination_unchanged`)."""

        destination_config = self._destination_config(identity)
        label = (
            f"destination {identity.destination_kind} {identity.destination_alias!r}"
        )
        credential_before = await _under_budget(
            budget, self._credential_store.read, destination_config
        )
        version_before = self._usable_destination_version(credential_before, label)
        if expected_version is not None and version_before != expected_version:
            raise AccountSwitchRefused(
                "destination_account_changed",
                "the destination credential is no longer the exact version "
                "this switch verified (a rotation or reauthentication landed "
                "between phases); nothing was written -- abandon and begin a "
                "new switch against the current credential",
                origin="destination",
            )
        # INFRA-388 B2 / correction 71a462c7 packet 1: the login artifact
        # is causally re-VERIFIED by this step's own probe (never a
        # stale value) before it is compared.
        probe_started_at = self._now()
        resolved, login_uuid_fp = await self._probe_verified(
            identity.destination_kind,
            identity.destination_alias,
            budget=budget,
            role="destination",
            require=True,
        )
        assert login_uuid_fp is not None
        if login_uuid_fp != expected_uuid_fingerprint:
            raise AccountSwitchRefused(
                "destination_account_changed",
                "the destination profile's login artifact names a different "
                "account than this switch verified; nothing was written",
                origin="destination",
            )
        if resolved.fingerprint() != expected_account_fingerprint:
            raise AccountSwitchRefused(
                "destination_account_changed",
                "the destination alias no longer names the same real "
                "account this switch verified -- refusing to write a "
                "different account's credential onto the seat",
                origin="destination",
            )
        # Correction 71a462c7 packet 2: the probe may have rotated the
        # store -- re-read it; only the post-probe credential is ever
        # written.
        credential_after = await _under_budget(
            budget, self._credential_store.read, destination_config
        )
        version_after = self._usable_destination_version(credential_after, label)
        self._require_canonical_complete(
            identity.destination_kind, credential_after, label
        )
        if expected_version is not None and version_after != expected_version:
            raise AccountSwitchRefused(
                "credential_changed_since_probe",
                "the destination credential rotated during this step's own "
                "identity probe (the native client renewed it); the version "
                "this write was to copy no longer exists -- nothing was "
                "written; the journaled intent stays for reconciliation and "
                "only the destination's current credential can be mirrored",
                switch_id=switch_id,
                origin="destination",
            )
        assert credential_after is not None
        return ProbedCredential(
            credential=dict(credential_after),
            version_before=version_before,
            version_after=version_after,
            verified_uuid_fingerprint=login_uuid_fp,
            account_fingerprint=resolved.fingerprint(),
            expires_at=_expires_at_datetime(credential_after),
            probe_started_at=probe_started_at,
        )

    @staticmethod
    def _usable_destination_version(
        credential: Mapping[str, Any] | None, label: str
    ) -> str:
        """The version of a readable, non-revoked destination credential;
        ``grant_revoked`` / ``destination_store_unavailable`` otherwise."""

        if _revoked_shape(credential):
            raise AccountSwitchRefused(
                "grant_revoked",
                f"{label}'s credential store holds neither an access nor a "
                "refresh token (a revoked or blanked grant); nothing was "
                "written or deleted",
                origin="destination",
            )
        version = _live_version(credential)
        if credential is None or version is None:
            raise AccountSwitchRefused(
                "destination_store_unavailable",
                f"{label}'s credential store is unreadable; nothing was written",
                origin="destination",
            )
        return version

    async def _require_destination_unchanged(
        self,
        identity: SwitchIdentity,
        probed: ProbedCredential,
        *,
        budget: Deadline,
        switch_id: str | None = None,
    ) -> dict[str, Any]:
        """Correction 71a462c7 packet 2, the final comparison IMMEDIATELY
        before a dependent ``write_access_only`` (after any seat probe
        that ran in between, under the write lock): the live destination
        store must still hold exactly ``probed.version_after`` and its
        login artifact must still name ``probed.verified_uuid_fingerprint``.
        Returns the live credential that is written; any drift refuses
        ``credential_changed_since_probe`` with zero writes."""

        destination_config = self._destination_config(identity)
        live = await _under_budget(
            budget, self._credential_store.read, destination_config
        )
        login = await _under_budget(
            budget, self._read_login_account, destination_config
        )
        if (
            live is None
            or _live_version(live) != probed.version_after
            # Correction b1781394 packet 1: the grant shape is part of
            # the compared state -- the credential written is exactly
            # the one the probe left behind, refresh grant included.
            or _grant_version(live) != _grant_version(probed.credential)
            or login is None
            or _identity_fingerprint(login.account_uuid)
            != probed.verified_uuid_fingerprint
        ):
            raise AccountSwitchRefused(
                "credential_changed_since_probe",
                "the destination credential or its login artifact changed "
                "between this step's verified probe and the write; nothing "
                "was written -- the journaled intent stays for reconciliation",
                switch_id=switch_id,
                origin="destination",
            )
        return dict(live)

    async def _prove_seat_store_unchanged(
        self, identity: SwitchIdentity, evidence: SwitchEvidence, *, budget: Deadline
    ) -> dict[str, Any]:
        """Packet 3a, source side: before the seat's credential is
        preserved or overwritten, the LIVE seat store must still hold the
        exact credential version frozen at ``destination_verified`` and a
        fresh auth-status probe of the seat must still resolve to the
        frozen seat account; otherwise ``source_account_changed`` with
        zero writes (a third-party write, a tampered store or a rotation
        between phases -- abandon and begin a new switch)."""

        # INFRA-388: a complete credential of another version is a manual
        # login -- superseded (``_LoginDetected``), never "changed".
        current, version = await self._expect_seat_store(
            identity,
            [evidence.seat_credential_version],
            budget=budget,
            context="adopt_proof",
        )
        if current is None or version is None:
            raise AccountSwitchRefused(
                "destination_store_unavailable",
                f"seat profile {identity.source_alias!r}'s credential store "
                "is unreadable; nothing was written",
                origin="seat",
            )
        if version != evidence.seat_credential_version:
            raise AccountSwitchRefused(
                "source_account_changed",
                "the seat's live credential is no longer the exact version "
                "this switch verified; nothing was written -- abandon and "
                "begin a new switch",
                origin="seat",
            )
        resolved = await self._probe_account(
            identity.source_alias, budget=budget, role="seat"
        )
        if resolved.fingerprint() != evidence.seat_account_fingerprint:
            raise AccountSwitchRefused(
                "source_account_changed",
                "the seat no longer runs the account this switch verified; "
                "nothing was written",
                origin="seat",
            )
        return dict(current)

    async def _retire_stale_preserved(
        self,
        source_config: Path,
        source_alias: str,
        account_key: str,
        *,
        expected_version: str | None,
        budget: Deadline,
        switch_id: str | None,
        origin: str,
        operator: Mapping[str, Any] | None = None,
    ) -> EventRecord | None:
        """INFRA-535 part B: when the vault item under ``account_key``
        differs from the COMPLETE credential in ``source_alias``'s store
        (the credential ``preserve`` is about to copy, whose account the
        caller has already proven is ``account_key``), retire the item
        and replace it with that credential under a durable
        ``account_preservation.retired`` receipt -- but only when the item
        is PROVEN stale. Returns the receipt, or ``None`` when there is
        nothing to retire (no item, or it already equals the source).

        Stale is decided from durable, comparable evidence -- journal
        sequences and credential versions, never a clock:

        * ``no_refresh_grant`` -- the item has no refresh token, so it
          can never be the account's complete credential;
        * ``superseded_by_later_login`` -- the journal recorded the item's
          exact version as the vault item at sequence ``p`` (a switch's
          ``store_adopt_intended``/``store_adopted`` or an earlier
          receipt), and recorded ``source_alias``'s store holding a
          version OTHER than the source's current one at a sequence
          ``>= p``: the source's credential entered that store after the
          item was preserved;
        * ``operator_verified`` -- ``retire-preserved`` supplied an
          operator, a reason and a fresh causal verification.

        Anything else refuses ``preserved_credential_conflict`` with zero
        writes and names ``retire-preserved``. An item an OPEN switch
        journaled as its rollback source is never retired (that switch
        is named: resume or abandon it first). The account never loses
        its only complete credential: the replacement is complete, of
        the same account, and stays in its own store as well.

        The replacement is bound to the caller's verification by ONE
        check: ``expected_version`` is the exact credential version whose
        account the caller proved is ``account_key`` (rule 1: the
        switch's verified seat version; rule 3: the source store read
        before its probe; ``retire-preserved``: the post-probe read). A
        store now holding any other version -- e.g. a login to another
        account during the probes -- refuses ``source_account_changed``
        with zero writes before anything is retired.

        Write-ahead: the receipt commits BEFORE ``delete_preserved`` +
        ``preserve``; a replay finds the same receipt (same retired and
        replacement grant versions) and journals nothing new, and a vault
        left empty by a crash between the delete and the preserve is
        finished from the receipt. The vault write runs under the same
        fenced ``BEGIN IMMEDIATE`` as every other ``preserve``."""

        retired = await _under_budget(
            budget, self._credential_store.read_preserved, account_key
        )
        replacement = await _under_budget(
            budget, self._credential_store.read, source_config
        )
        if replacement is None or retired == replacement:
            return None
        replacement_grant = _grant_version(replacement)
        pending: EventRecord | None = None
        if retired is None:
            # Only an interrupted retirement (its delete landed, its
            # preserve did not) is finished here; an empty vault
            # otherwise is the caller's ordinary ``preserve``.
            pending = _retirement_receipt(
                self._database, account_key, None, replacement_grant
            )
            if pending is None:
                return None
        if _live_version(replacement) != expected_version:
            raise AccountSwitchRefused(
                "source_account_changed",
                f"profile {source_alias!r}'s store no longer holds the exact "
                "credential version whose account was verified for this "
                "account key; nothing was retired or written. "
                + _retirement_retry_command(source_alias, switch_id),
                switch_id=switch_id,
                origin=origin,
            )
        clear = _retire_preserved_command(source_alias, switch_id)
        if not _credential_complete(replacement):
            raise AccountSwitchRefused(
                "preserved_credential_conflict",
                f"profile {source_alias!r}'s store holds no refresh grant, so "
                "the preserved item under the account key may be the "
                "account's only complete credential; nothing is retired. "
                + clear,
                switch_id=switch_id,
            )
        retired_grant = _grant_version(retired)
        replacement_version = _live_version(replacement)
        if pending is not None:
            await self._apply_retirement(
                source_config,
                source_alias,
                account_key,
                pending,
                budget=budget,
                switch_id=switch_id,
            )
            return pending
        assert retired is not None
        with self._database.transaction() as connection:
            holder = _open_switch_holding_preserved(
                connection, account_key, excluding=switch_id
            )
            if holder is not None:
                raise AccountSwitchRefused(
                    "preserved_credential_conflict",
                    f"open switch {holder} journaled the preserved item "
                    "under this account key as its rollback source; it is "
                    "never retired under that switch. Run `hermes-"
                    "orchestrator account-switch resume --switch-id "
                    f"{holder}` or `hermes-orchestrator account-switch "
                    f"abandon --switch-id {holder} --by <who> --reason "
                    "<why>` first, then retry",
                    switch_id=switch_id,
                )
            receipt = _retirement_receipt(
                connection, account_key, retired_grant, replacement_grant
            )
            if receipt is None:
                retired_version = _live_version(retired)
                provenance = _preserved_provenance_sequence(
                    connection, account_key, retired_version
                )
                lineage = (
                    None
                    if provenance is None
                    else _store_held_other_since(
                        connection, source_alias, replacement_version, provenance
                    )
                )
                if not _credential_complete(retired):
                    cause = "no_refresh_grant"
                elif lineage is not None:
                    cause = "superseded_by_later_login"
                elif operator is not None:
                    cause = "operator_verified"
                else:
                    raise AccountSwitchRefused(
                        "preserved_credential_conflict",
                        "a differing COMPLETE credential is preserved under "
                        "this account key and nothing durable proves it "
                        "stale (the journal never recorded "
                        f"{source_alias!r}'s store receiving its current "
                        "credential after that item was preserved); it may "
                        "be the account's only complete credential, so it is "
                        "never overwritten. Zero writes. " + clear,
                        switch_id=switch_id,
                    )
                retired_expiry = _expires_at_datetime(retired)
                replacement_expiry = _expires_at_datetime(replacement)
                operator = operator or {}
                receipt = self._events.append(
                    connection,
                    EventInput(
                        event_type=_PRESERVED_RETIRED,
                        aggregate_type=_PRESERVATION_AGGREGATE_TYPE,
                        aggregate_id=_preservation_aggregate_id(account_key),
                        payload={
                            "account_key": account_key,
                            "cause": cause,
                            "source_alias": source_alias,
                            "switch_id": switch_id,
                            "retired_credential_version": retired_version,
                            "retired_grant_version": retired_grant,
                            "retired_credential_complete": _credential_complete(
                                retired
                            ),
                            "retired_expires_at": (
                                retired_expiry.isoformat()
                                if retired_expiry
                                else None
                            ),
                            "replacement_credential_version": replacement_version,
                            "replacement_grant_version": replacement_grant,
                            "replacement_expires_at": (
                                replacement_expiry.isoformat()
                                if replacement_expiry
                                else None
                            ),
                            "retired_provenance_sequence": provenance,
                            "source_lineage_sequence": lineage,
                            "by": operator.get("by"),
                            "reason": operator.get("reason"),
                            "account_uuid_fingerprint": operator.get(
                                "account_uuid_fingerprint"
                            ),
                        },
                        correlation_id=switch_id,
                    ),
                )
        await self._apply_retirement(
            source_config,
            source_alias,
            account_key,
            receipt,
            budget=budget,
            switch_id=switch_id,
        )
        return receipt

    async def _apply_retirement(
        self,
        source_config: Path,
        source_alias: str,
        account_key: str,
        receipt: EventRecord,
        *,
        budget: Deadline,
        switch_id: str | None,
    ) -> None:
        """The vault write a journaled retirement ``receipt`` intends:
        ``delete_preserved`` then ``preserve`` from ``source_config``,
        under the fenced ``BEGIN IMMEDIATE`` every ``preserve`` uses.
        Converges from any interrupted state: a vault already holding
        exactly the source's credential (the whole object) is left
        alone, an empty vault is only preserved into, and a vault
        holding anything but the retired item or the replacement -- or
        a source no longer holding the replacement -- refuses
        ``preserved_credential_conflict`` without writing
        (retry re-decides from the live stores). ``RuntimeError`` and
        :class:`_CredentialWriteOutcomeUnknown` propagate to the caller,
        exactly like its own ``preserve``."""

        retired_grant = receipt.payload.get("retired_grant_version")
        replacement_grant = receipt.payload.get("replacement_grant_version")
        retry = _retirement_retry_command(source_alias, switch_id)
        with self._database.transaction() as connection:
            self._assert_writable_seat_store(source_config, connection)
            source = await _under_budget(
                budget, self._credential_store.read, source_config
            )
            if _grant_version(source) != replacement_grant:
                raise AccountSwitchRefused(
                    "preserved_credential_conflict",
                    "the source store changed after the preserved item's "
                    f"retirement was journaled ({receipt.event_id}); nothing "
                    "was written. " + retry,
                    switch_id=switch_id,
                )
            current = await _under_budget(
                budget, self._credential_store.read_preserved, account_key
            )
            # Correction 0aff0246 packet 4: only a vault item equal to the
            # source IN FULL is done -- ``preserve`` compares the whole
            # object, so an item with the same grant but other metadata
            # (subscriptionType, rateLimitTier, scopes) is still replaced.
            if current is not None and current == source:
                return
            if current is not None:
                if _grant_version(current) != retired_grant:
                    raise AccountSwitchRefused(
                        "preserved_credential_conflict",
                        "the preserved item under this account key changed "
                        "after its retirement was journaled "
                        f"({receipt.event_id}); nothing was written. " + retry,
                        switch_id=switch_id,
                    )
                await _mutate_under_budget(
                    budget,
                    self._credential_store.delete_preserved,
                    account_key,
                    key=f"{receipt.event_id}:delete_preserved",
                )
            await _mutate_under_budget(
                budget,
                self._credential_store.preserve,
                source_config,
                account_key,
                key=f"{receipt.event_id}:preserve",
            )

    async def _preserve_seat_credential(
        self,
        switch_id: str,
        identity: SwitchIdentity,
        evidence: SwitchEvidence,
        *,
        budget: Deadline,
    ) -> tuple[str | None, str]:
        """Packet 3c: make the seat's account's COMPLETE credential
        (refresh grant included) durable under the seat's account key,
        idempotently, and return ``(preserved_version, source)``.

        The authoritative full-credential source rule (INFRA-388
        critique F2: rule 1 ALWAYS precedes the canonical rule):

        1. a seat store holding a complete credential (its own login)
           is preserved from the seat store itself (``"seat_store"``)
           -- even when that account is also enrolled canonically: the
           seat keeps its own refresh grant, restored on rollback;
        2. a seat store holding an access-only mirror never becomes the
           preserved item (that would lose the refresh grant): when its
           newest completed switch mirrors a CANONICAL account whose
           store still reads complete and is still bound to the seat's
           account, nothing is preserved (``"canonical:<alias>"``; a
           rollback re-mirrors that store on the owner's behalf);
           otherwise an EXISTING complete preservation under the account
           key is reused as-is (``"preserved"``) -- never overwritten,
           never duplicated; a pre-existing preservation WITHOUT a
           refresh grant falls through to rule 3, which retires it
           (INFRA-535 part B);
        3. failing that, the complete credential is preserved from the
           store of the SEAT profile the seat's newest completed switch
           mirrored (``"profile:<alias>"``), after that profile's fresh
           auth-status probe proves it still resolves to the seat's
           account (``source_account_changed`` otherwise); a store there
           without a refresh grant, or a canonical source that is no
           longer complete, is ``source_credential_unavailable``.

        INFRA-535 part B: before rule 1's and rule 3's ``preserve``, a
        DIFFERING vault item under the account key is retired and
        replaced by the source's complete credential when it is proven
        stale (:meth:`_retire_stale_preserved`: no refresh grant, or the
        journal shows the source store received its credential after
        the item was preserved), under a durable
        ``account_preservation.retired`` receipt; an unproven one still
        refuses ``preserved_credential_conflict``, with zero writes,
        naming ``account-switch retire-preserved``.
        3b. a seat whose access-only mirror the INFRA-406 SEED wrote --
           no completed switch at all, or (correction 1d541f3b packet 1)
           one whose destination SEAT profile itself holds only a seeded
           access-only mirror, so that slot's stored login is where the
           account's complete credential is -- preserves NOTHING
           (``"stored_login:<alias>"``): the STORED LOGIN that seed
           recorded keeps the account's one refresh grant, proven to be
           the seat's own account by holding the exact credential version
           the seat store holds, and a rollback re-mirrors it
           ACCESS-ONLY exactly as rule 2 re-mirrors a canonical account
           (correction 2f9d56fb packet 2, corrected by the critique of
           ``6c3a5d3d`` F4; see :meth:`_stored_login_source`).
        """

        account_key = evidence.seat_account_fingerprint
        seat_config = self._registry.get(identity.source_alias).config_dir
        if evidence.seat_credential_complete:
            # Rule 1 comes FIRST, always (critique F2): a seat holding its
            # own complete credential keeps its own refresh grant durable
            # under its account key before any overwrite -- even when
            # that account is also enrolled canonically. ``preserve`` is
            # idempotent, keyed by the account, and its source here is
            # the seat store (never a canonical directory), so a later
            # rollback restores THIS grant and the seat keeps renewing
            # natively.
            # Sol correction c7fe139d packet 2, closed by the reviewer's
            # deferred finding: the fence check and the vault write it
            # guards now share ONE ``BEGIN IMMEDIATE`` -- check, then
            # ``preserve`` (bounded by ``budget`` exactly like every
            # other mutating store call), then commit -- so a renewal's
            # own fence insertion (which also opens its own ``BEGIN
            # IMMEDIATE``) is serialized after this transaction commits,
            # never interleaved between the check and the write. This
            # is the SAME already-shipped pattern ``refresh_mirror``
            # uses for ``write_access_only`` (a single held transaction
            # spanning the mutating await); the production credential
            # store's ``preserve`` never re-enters this connection (it
            # shells out to ``security``, never touches ``self.
            # _database``), so holding the lock across it introduces no
            # new re-entrancy risk beyond what that established pattern
            # already carries. The ``try``/``except`` wraps the WHOLE
            # transaction (never nests inside it): ``_refuse_unknown_
            # write`` below opens ITS OWN fresh transaction on this same
            # connection, which would itself deadlock if attempted while
            # this one were still open.
            # INFRA-535 part B: a PROVEN-stale vault item (no refresh
            # grant, or superseded by this seat's later login) is
            # retired under a durable receipt first, so ``preserve``
            # below copies the seat's own grant instead of refusing.
            try:
                await self._retire_stale_preserved(
                    seat_config,
                    identity.source_alias,
                    account_key,
                    expected_version=evidence.seat_credential_version,
                    budget=budget,
                    switch_id=switch_id,
                    origin="seat",
                )
                with self._database.transaction() as connection:
                    self._assert_writable_seat_store(seat_config, connection)
                    await _mutate_under_budget(
                        budget,
                        self._credential_store.preserve,
                        seat_config,
                        account_key,
                    )
            except RuntimeError as error:
                raise AccountSwitchRefused(
                    "preserved_credential_conflict", str(error), switch_id=switch_id
                ) from error
            except _CredentialWriteOutcomeUnknown as error:
                await self._refuse_unknown_write(
                    switch_id,
                    identity,
                    operation=error.operation,
                    intent_event_id=None,
                    error=error,
                )
            source = "seat_store"
        else:
            # INFRA-388 B4 (critique F2: ONLY for a seat that is already
            # access-only): when the seat's newest completed switch
            # mirrors a CANONICAL account whose store still reads
            # complete and is still bound to the seat's account, the
            # canonical store already holds the renewable grant -- nothing
            # is preserved, moved or copied: zero writes.
            canonical_alias = await self._canonical_holder(evidence, budget=budget)
            if canonical_alias is not None:
                return None, f"canonical:{canonical_alias}"
            existing = await _under_budget(
                budget, self._credential_store.read_preserved, account_key
            )
            if existing is not None and _credential_complete(existing):
                source = "preserved"
            else:
                # INFRA-535 part B: a vault item WITHOUT a refresh grant
                # is never the account's authoritative source; rule 3
                # below retires it (receipted) in favour of the source
                # profile's complete credential, or refuses as before.
                source_alias = evidence.full_credential_source_alias
                if source_alias is None:
                    raise AccountSwitchRefused(
                        "source_credential_unavailable",
                        "no complete credential for the seat's account is "
                        "preserved and no source profile is recorded",
                    )
                if evidence.full_credential_source_kind == STORED_LOGIN_SOURCE_KIND:
                    # Rule 3b (correction 2f9d56fb packet 2, corrected
                    # by the critique of ``6c3a5d3d``, F4): the seat's
                    # access-only mirror came from the SEED, so the
                    # account's complete credential is in its STORED
                    # LOGIN, which the INFRA-406/388 rule says is read
                    # and never written. It takes the RULE-2 shape:
                    # prove the version, write NOTHING, and leave the
                    # grant where it is. The candidate copied it into
                    # the account-keyed preserved item instead, and a
                    # rollback then wrote that COMPLETE credential into
                    # the seat store -- so the account's refresh grant
                    # existed in two stores, the seat renewed natively
                    # and could rotate the stored login the operator
                    # rule protects, and the seat was LOGIN_PRESENT to
                    # the seed for good. INFRA-388's rule is one holder
                    # per grant; no canonical grant is ever duplicated.
                    return await self._stored_login_source(
                        switch_id,
                        identity,
                        evidence,
                        source_alias,
                        budget=budget,
                    )
                if evidence.full_credential_source_kind != "seat":
                    # A canonical source is never "preserved" (copied):
                    # rule 0 above covers a bound canonical holder, and
                    # one that is no longer complete cannot be a source.
                    raise AccountSwitchRefused(
                        "source_credential_unavailable",
                        f"canonical account {source_alias!r} no longer holds "
                        "a complete credential for the seat's account and "
                        "none is preserved",
                        origin="source",
                    )
                try:
                    source_config = self._registry.get(source_alias).config_dir
                except ValueError as error:
                    raise AccountSwitchRefused(
                        "source_credential_unavailable", str(error)
                    ) from error
                source_credential = await _under_budget(
                    budget, self._credential_store.read, source_config
                )
                if not _credential_complete(source_credential):
                    raise AccountSwitchRefused(
                        "source_credential_unavailable",
                        f"profile {source_alias!r}'s store no longer holds a "
                        "complete credential for the seat's account and none "
                        "is preserved",
                        origin="source",
                    )
                resolved = await self._probe_account(
                    source_alias, budget=budget, role="full-credential source"
                )
                if resolved.fingerprint() != account_key:
                    raise AccountSwitchRefused(
                        "source_account_changed",
                        f"profile {source_alias!r} no longer runs the account "
                        "the seat mirrors; its credential is not preserved as "
                        "the seat's",
                        origin="source",
                    )
                # Sol correction c7fe139d packet 2, closed by the
                # reviewer's deferred finding: the rule-3 source may
                # belong to a DIFFERENT alias with its own active fence
                # -- fenced exactly like the rule-1 backup above, and
                # (same closure) the check and the vault write now share
                # ONE ``BEGIN IMMEDIATE`` so a renewal's own fence
                # insertion is serialized after this transaction
                # commits, never interleaved between them. See the
                # rule-1 backup's comment above for why holding this
                # lock across ``preserve`` is safe (bounded by
                # ``budget``; the production store never re-enters this
                # connection) and why the ``try``/``except`` wraps the
                # whole transaction rather than nesting inside it.
                try:
                    await self._retire_stale_preserved(
                        source_config,
                        source_alias,
                        account_key,
                        expected_version=_live_version(source_credential),
                        budget=budget,
                        switch_id=switch_id,
                        origin="source",
                    )
                    with self._database.transaction() as connection:
                        self._assert_writable_seat_store(source_config, connection)
                        await _mutate_under_budget(
                            budget,
                            self._credential_store.preserve,
                            source_config,
                            account_key,
                        )
                except RuntimeError as error:
                    raise AccountSwitchRefused(
                        "preserved_credential_conflict",
                        str(error),
                        switch_id=switch_id,
                    ) from error
                except _CredentialWriteOutcomeUnknown as error:
                    await self._refuse_unknown_write(
                        switch_id,
                        identity,
                        operation=error.operation,
                        intent_event_id=None,
                        error=error,
                    )
                source = f"profile:{source_alias}"
        preserved = await _under_budget(
            budget, self._credential_store.read_preserved, account_key
        )
        return _live_version(preserved), source

    async def _stored_login_source(
        self,
        switch_id: str,
        identity: SwitchIdentity,
        evidence: SwitchEvidence,
        source_alias: str,
        *,
        budget: Deadline,
    ) -> tuple[str | None, str]:
        """Rule 3b: PROVE that ``source_alias``'s STORED LOGIN still holds
        the complete credential of the account this seat runs, write
        nothing anywhere, and return ``(None,
        "stored_login:<alias>")`` -- the rule-2 shape (critique of
        ``6c3a5d3d``, F4).

        The directory is the one the seed itself recorded
        (``seat_store.seeded``'s ``stored_login_dir``), resolved with the
        source alias and carried on the evidence (F11).

        Identity is proven by the CREDENTIAL, not by another native
        probe: the seat's account fingerprint was probed live for this
        switch, and the stored login's live access token must still hash
        to exactly the version the seat store holds
        (``seat_credential_version``), so the stored login provably holds
        the very credential the seat is running. A stored login that has
        rotated since the seat was last seeded is
        ``source_credential_unavailable`` with zero writes.

        NOTHING is preserved, so the account's refresh grant stays in
        exactly one store (INFRA-388: one holder per grant). A rollback
        of this switch therefore re-mirrors ACCESS-ONLY from the stored
        login, exactly as a rule-2 rollback re-mirrors a canonical one
        (:meth:`_complete_canonical_rollback`), and the seat ends holding
        an access-only mirror the seed owns again -- not a complete
        credential that would pin it ``LOGIN_PRESENT`` for good.

        This method is a pure READ of the stored login: ``read`` and
        nothing else. It is therefore not a call site of
        :meth:`_assert_writable_seat_store` and needs no invocation
        fence -- a fence guards a WRITE against a native renewal, and
        there is no write here to guard.
        """

        recorded = evidence.full_credential_source_dir or ""
        if not recorded:
            raise AccountSwitchRefused(
                "source_credential_unavailable",
                f"the verification of this switch recorded no stored-login "
                f"directory for {source_alias!r}; clears with: "
                f"hermes-orchestrator seat-store reseed --alias "
                f"{identity.source_alias}",
                origin="source",
            )
        directory = Path(recorded)
        stored = await _under_budget(
            budget, self._credential_store.read, directory
        )
        if not _credential_complete(stored):
            raise AccountSwitchRefused(
                "source_credential_unavailable",
                f"the stored login of {source_alias!r} holds no complete "
                "credential for the seat's account and none is preserved; log "
                f"that account in natively on {directory}, then switch",
                origin="source",
            )
        if _live_version(stored) != evidence.seat_credential_version:
            raise AccountSwitchRefused(
                "source_credential_unavailable",
                f"the stored login of {source_alias!r} has rotated since this "
                f"seat was seeded, so it no longer proves which account "
                f"{identity.source_alias!r}'s mirror belongs to; clears "
                f"with: {self._rotated_stored_login_clearing(identity, switch_id)}",
                origin="source",
            )
        return None, f"{STORED_LOGIN_SOURCE_KIND}:{source_alias}"

    def _rotated_stored_login_clearing(
        self, identity: SwitchIdentity, switch_id: str
    ) -> str:
        """INFRA-466: the command sequence that actually clears a rotated
        stored login, which differs by WHOSE stored login rotated.

        The seat's OWN slot (nothing binds the seat): one seed pass
        re-mirrors it, so ``seat-store reseed --alias <seat>`` clears it,
        with ``--replace-login`` as the escalation for a store the seed
        may not adopt (the F5b text).

        A bound DESTINATION's slot -- the seat runs that account because
        a completed switch moved it there, and the destination's stored
        login rotated before the seat's mirror was refreshed: no reseed
        of the seat can clear it. A plain reseed answers ``switched``
        (the completed switch owns that store) and ``--replace-login``
        would hand the seat back to its own account instead of
        refreshing the mirror -- it ENDS the switch rather than clearing
        this refusal. The owner's own ``refresh-mirror`` is what
        re-mirrors the seat from the current credential; this switch,
        which froze the pre-rotation version at its verification, is
        then abandoned and begun again."""

        found = _latest_bound_event_for_seat(self._database, identity.source_alias)
        owner_id = None if found is None else found[0]
        if owner_id is None:
            return (
                f"hermes-orchestrator seat-store reseed --alias "
                f"{identity.source_alias} -- and, when that reseed answers "
                "switched or login_present (a store the seed may not adopt), "
                "hermes-orchestrator seat-store reseed --alias "
                f"{identity.source_alias} --replace-login"
            )
        return (
            "hermes-orchestrator account-switch refresh-mirror --switch-id "
            f"{owner_id} (the completed switch that OWNS this seat's mirror; "
            "it re-mirrors the seat from the destination's current "
            "credential), then hermes-orchestrator account-switch abandon "
            f"--switch-id {switch_id} and begin a new switch -- this one "
            "froze the pre-rotation version at its own verification"
        )

    async def _canonical_holder(
        self, evidence: SwitchEvidence, *, budget: Deadline
    ) -> str | None:
        """INFRA-388 B4: for an access-only seat, the canonical alias its
        newest completed switch mirrored (``full_credential_source_kind``
        ``canonical``) when that alias is still durably bound
        (``account_alias.bound``, kind ``canonical``) to the seat's
        account UUID and its store currently reads as a COMPLETE
        credential -- else ``None``. Only the verified binding counts: a
        canonical directory's own (possibly stale) login artifact is
        never consulted here. Using the bound row's own destination
        (rather than any alias bound to the UUID) keeps the rollback's
        re-mirror and the owner switch's ``refresh_mirror`` on ONE
        canonical store."""

        alias = evidence.full_credential_source_alias
        if (
            evidence.seat_credential_complete
            or evidence.full_credential_source_kind != "canonical"
            or alias is None
            or evidence.seat_account_uuid_fingerprint is None
        ):
            return None
        binding = _latest_alias_binding(self._database, "canonical", alias)
        if binding is None or (
            str(binding.payload.get("account_uuid_fingerprint") or "")
            != evidence.seat_account_uuid_fingerprint
        ):
            return None
        try:
            config_dir = self._config_dir("canonical", alias)
        except ValueError:
            return None
        stored = await _under_budget(budget, self._credential_store.read, config_dir)
        return alias if _credential_complete(stored) else None

    async def _adopt_store(
        self,
        switch_id: str,
        identity: SwitchIdentity,
        evidence: SwitchEvidence,
        events: list[EventRecord],
        *,
        budget: Deadline | None = None,
    ) -> None:
        """Phase 4: preserve the seat's complete credential, then write
        the destination's access-only mirror into the seat store --
        under ``store_adopt_intended`` (before the external write) and
        ``store_adopted`` (with it, under one write lock).

        Packet 3a: the credential actually written is exactly the
        account/version frozen at ``destination_verified``: the live
        destination is re-read and compared (version, login identity,
        auth-status identity) INSIDE the write transaction, immediately
        before ``write_access_only`` -- and once more, together with the
        seat store's own version/identity, before the preservation, so
        a mismatch writes nothing at all (``destination_account_changed``
        / ``source_account_changed``) and the switch stays open for
        abandon.

        Critique F2: the write transaction re-reads the LIVE seat store
        too, immediately before ``write_access_only`` -- its credential
        version must still be the one frozen at ``destination_verified``
        (``seat_store_changed`` otherwise) and a fresh probe must still
        resolve to the frozen seat account (``source_account_changed``
        otherwise); either refusal writes nothing, leaves the preserved
        item untouched and the switch open for abandon. Critique F1:
        every store call and probe runs off the event loop under
        ``budget``."""

        events = self._switch_events(switch_id)
        if budget is None:
            budget = _new_deadline(
                self._adoption_poll_deadline_seconds, self._monotonic
            )
        if _pending_rollback(events) is not None:
            raise AccountSwitchRefused(
                "rollback_pending",
                "this switch has a journaled rollback intent without a "
                "verified receipt; resume or abandon reconciles the seat "
                "store before anything is adopted again",
            )
        if _store_currently_adopted(events):
            # Idempotent replay: adoption is durably in effect (the
            # newest of store_adopted/rolled_back for this switch is a
            # store_adopted) -- only :meth:`refresh_mirror` may touch
            # the mirror further from here. Comparing the seat's LIVE
            # credential version against ``evidence`` (frozen at the
            # first ``verify_destination``) would go stale the moment a
            # refresh_mirror updates the mirror to a NEWER version than
            # ``evidence`` ever recorded, wrongly re-triggering adoption
            # (and a spurious ``preserved_credential_conflict`` against
            # the account's own already-preserved item).
            return
        seat_config = self._registry.get(identity.source_alias).config_dir
        destination_config = self._destination_config(identity)

        pending_intent = _pending_adopt_intent(events)
        if pending_intent is not None:
            # Sol correction 034ca33a packet 3: a PRIOR
            # ``write_access_only`` for this exact adoption intent may
            # still be running in its worker thread (it cannot be
            # cancelled) -- refuse rather than falling through to redo
            # the write (or re-preserve and journal a SECOND intent)
            # while the first attempt might still land.
            if _mutation_still_pending(pending_intent.event_id):
                raise AccountSwitchRefused(
                    "credential_write_pending",
                    "a previous credential-store write for this switch's "
                    "pending adoption intent is still running in its "
                    "worker thread (it cannot be cancelled); nothing new "
                    "was written -- retry once it finishes",
                    switch_id=switch_id,
                )
            # Security-critique fix (defect 3): resume after a crash
            # between the external ``write_access_only`` call and the
            # ``store_adopted`` commit. If the seat store's CURRENT
            # version already equals what the intent recorded as the
            # destination's, the external write already happened --
            # complete ONLY the durable commit. Calling ``preserve()``
            # again here would compare the account's already-preserved
            # ORIGINAL against the NOW-mirrored live credential and
            # wrongly raise ``preserved_credential_conflict`` forever
            # (the exact deadlock this fix closes) -- so it is never
            # called on this path.
            recorded_destination_version = str(
                pending_intent.payload["destination_credential_version"]
            )
            recorded_account_key = str(pending_intent.payload["account_key"])
            # INFRA-388: the live store must be one of the two versions
            # this intent knows; a complete credential of any other
            # version is a manual login that supersedes the intent.
            _live, current_version = await self._expect_seat_store(
                identity,
                [
                    recorded_destination_version,
                    pending_intent.payload.get("before_credential_version"),
                ],
                budget=budget,
                context="adopt_pending_intent",
            )
            if current_version == recorded_destination_version:
                destination_credential = await _under_budget(
                    budget, self._credential_store.read, destination_config
                )
                expires_at = (
                    _expires_at_datetime(destination_credential)
                    if destination_credential
                    else None
                )
                with self._database.transaction() as connection:
                    prove_seat_linkage_in(connection, identity.linkage)
                    _cas_switch_revision(connection, switch_id, events)
                    self._events.append(
                        connection,
                        EventInput(
                            event_type="account_switch.store_adopted",
                            aggregate_type="account_switch",
                            aggregate_id=switch_id,
                            payload={
                                "seat_alias": identity.source_alias,
                                "destination_alias": identity.destination_alias,
                                "account_key": recorded_account_key,
                                "before_credential_version": (
                                    pending_intent.payload.get(
                                        "before_credential_version"
                                    )
                                ),
                                "after_credential_version": (
                                    recorded_destination_version
                                ),
                                "preserved_credential_version": (
                                    pending_intent.payload.get(
                                        "preserved_credential_version"
                                    )
                                ),
                                "full_credential_source": (
                                    pending_intent.payload.get(
                                        "full_credential_source"
                                    )
                                ),
                                "destination_expires_at": (
                                    expires_at.isoformat() if expires_at else None
                                ),
                            },
                        ),
                    )
                return
            # Else: the external write never happened before the crash
            # (it landed between ``preserve()`` and the intent journal,
            # or between the intent journal and the write itself) --
            # fall through and redo normally. ``preserve()`` below is
            # naturally idempotent when the preserved item's content
            # still matches the seat's CURRENT (untouched) credential.

        # Packet 3a: BEFORE any credential write (the preservation
        # included) both live stores must still be exactly what this
        # switch verified.
        current = await self._prove_seat_store_unchanged(
            identity, evidence, budget=budget
        )
        current_version = _live_version(current)
        await self._read_destination_for_write(
            identity,
            expected_account_fingerprint=evidence.destination_account_fingerprint,
            expected_uuid_fingerprint=evidence.destination_account_uuid_fingerprint,
            expected_version=evidence.destination_credential_version,
            budget=budget,
            switch_id=switch_id,
        )
        # Packet 3c: the seat's account's COMPLETE credential, durable.
        preserved_version, full_credential_source = (
            await self._preserve_seat_credential(
                switch_id, identity, evidence, budget=budget
            )
        )
        # Journal the intent BEFORE the external write (defect 3): a
        # crash after this point but before ``store_adopted`` commits
        # resumes into the branch above instead of deadlocking.
        with self._database.transaction() as connection:
            prove_seat_linkage_in(connection, identity.linkage)
            _cas_switch_revision(connection, switch_id, events)
            self._events.append(
                connection,
                EventInput(
                    event_type="account_switch.store_adopt_intended",
                    aggregate_type="account_switch",
                    aggregate_id=switch_id,
                    payload={
                        "seat_alias": identity.source_alias,
                        "destination_alias": identity.destination_alias,
                        "account_key": evidence.seat_account_fingerprint,
                        "before_credential_version": current_version,
                        "preserved_credential_version": preserved_version,
                        "destination_credential_version": (
                            evidence.destination_credential_version
                        ),
                        "full_credential_source": full_credential_source,
                    },
                ),
            )
        events = self._switch_events(switch_id)
        intent_event_id = events[-1].event_id
        # Sol correction b1781394 packet 2 -- the EFFECT step's native
        # probes run OUTSIDE any write transaction (the destination
        # re-proof is a bounded native turn; the seat probe a native
        # subprocess): the database writer lock is never held across
        # them. Packet 3a: the credential written is the one re-read and
        # proven in THIS step -- exactly the frozen account/version.
        probed = await self._read_destination_for_write(
            identity,
            expected_account_fingerprint=evidence.destination_account_fingerprint,
            expected_uuid_fingerprint=evidence.destination_account_uuid_fingerprint,
            expected_version=evidence.destination_credential_version,
            budget=budget,
            switch_id=switch_id,
        )
        # Critique F2: the SEAT side is re-read in this same step -- the
        # live seat store must still hold exactly the version frozen at
        # ``destination_verified`` (and proven again just before the
        # preservation), and a fresh probe must still resolve to the
        # frozen seat account, before the mirror overwrites it. Drift
        # refuses with zero writes; the preserved item stays.
        _live, live_seat_version = await self._expect_seat_store(
            identity,
            [evidence.seat_credential_version],
            budget=budget,
            context="adopt_write",
        )
        if live_seat_version != evidence.seat_credential_version:
            raise AccountSwitchRefused(
                "seat_store_changed",
                "the seat's live credential store no longer holds the "
                "exact credential version this switch verified and "
                "preserved (it changed between the proof and the write); "
                "nothing was written and the preserved original is "
                "untouched -- abandon and begin a new switch",
            )
        live_seat_account = await self._probe_account(
            identity.source_alias, budget=budget, role="seat"
        )
        if live_seat_account.fingerprint() != evidence.seat_account_fingerprint:
            raise AccountSwitchRefused(
                "source_account_changed",
                "the seat no longer runs the account this switch verified "
                "(it changed between the proof and the write); nothing "
                "was written and the preserved original is untouched -- "
                "abandon and begin a new switch",
                origin="seat",
            )
        try:
            with self._database.transaction() as connection:
                # The short durable transition: the linkage proof and the
                # revision CAS -- so a competing abandon (which restores
                # under this same lock) can never interleave between the
                # write below and its record -- then store READS only
                # before the write. A crash between the write and the
                # commit still resumes through the pending-intent branch
                # above (the post-effect read-back makes the receipt exact).
                prove_seat_linkage_in(connection, identity.linkage)
                _cas_switch_revision(connection, switch_id, events)
                # Critique F4: the probes above are native subprocesses --
                # the seat store is read ONCE MORE immediately before the
                # mutating call so a login inside that window is caught
                # (superseded), never overwritten by the mirror.
                await self._require_seat_store_version(
                    identity,
                    evidence.seat_credential_version,
                    budget=budget,
                    context="adopt_write_final",
                    detail=(
                        "the seat's live credential store no longer holds the "
                        "exact credential version this switch verified and "
                        "preserved (it changed during the seat probe, right "
                        "before the write); nothing was written and the "
                        "preserved original is untouched -- abandon and begin "
                        "a new switch"
                    ),
                )
                # Correction 71a462c7 packet 2: the destination is compared
                # once more immediately before the write (version, grant
                # shape, verified UUID); the credential written is exactly
                # this final re-read.
                destination_credential = await self._require_destination_unchanged(
                    identity, probed, budget=budget, switch_id=switch_id
                )
                written_version = probed.version_after
                expires_at = probed.expires_at
                # INFRA-388 B1: the one write guard, immediately before
                # the mutating call.
                self._assert_writable_seat_store(seat_config, connection)
                await _mutate_under_budget(
                    budget,
                    self._credential_store.write_access_only,
                    seat_config,
                    destination_credential,
                    key=intent_event_id,
                )
                # Packet 2 (b1781394): the post-effect read -- the receipt
                # names only a version that is actually in the store.
                await self._require_written_seat_version(
                    identity,
                    written_version,
                    budget=budget,
                    context="adopt_write_receipt",
                    switch_id=switch_id,
                )
                self._events.append(
                    connection,
                    EventInput(
                        event_type="account_switch.store_adopted",
                        aggregate_type="account_switch",
                        aggregate_id=switch_id,
                        payload={
                            "seat_alias": identity.source_alias,
                            "destination_alias": identity.destination_alias,
                            "account_key": evidence.seat_account_fingerprint,
                            "before_credential_version": current_version,
                            "after_credential_version": written_version,
                            "preserved_credential_version": preserved_version,
                            "full_credential_source": full_credential_source,
                            "destination_expires_at": (
                                expires_at.isoformat() if expires_at else None
                            ),
                        },
                    ),
                )
        except _CredentialWriteOutcomeUnknown as error:
            # Packet 3 (f53b8ff7): the mirror write outlived the deadline
            # (the transaction above rolled back with it). Its outcome is
            # unknown; the ``store_adopt_intended`` journaled above stays
            # pending and resume reconciles the live store (already the
            # destination version -> commit only, else redo).
            await self._refuse_unknown_write(
                switch_id,
                identity,
                operation=error.operation,
                intent_event_id=intent_event_id,
                error=error,
            )

    # -- phase 5: barrier -------------------------------------------------

    async def _run_barrier(
        self,
        switch_id: str,
        identity: SwitchIdentity,
        events: list[EventRecord],
        *,
        deadline: Deadline | None = None,
    ) -> None:
        """The DEFINITIVE running-process adoption proof (INFRA-370
        steering point 3, split by packet 4d into IDENTITY and
        ADOPTION EVIDENCE):

        - identity: the destination's login-artifact ``accountUuid``
          fingerprint frozen at ``destination_verified`` (the legitimate
          login's own record -- never a usage cache, which a freshly
          authorized profile lacks and a re-logged one has stale);
        - adoption evidence: the seat's own ``cachedUsageUtilization``
          names that identity AND its ``fetchedAtMs`` is STRICTLY GREATER
          than this switch's newest ``store_adopted`` timestamp (the
          incumbent process itself refreshed its cache AFTER the mirror
          was adopted), together with a fresh, nonce-correlated, non-
          capped pane reply from ``bounded_inference`` -- OR, when the
          barrier answers ``"probe_unavailable"`` (Sol correction
          f53b8ff7 packet 2: no exclusive pane-input ownership exists at
          the cmux boundary, so the probe is never sent), that same
          cache evidence on its own, still closed by the healthy
          auth-status probe below. An ``"ambiguous"``/``"capped"`` pane
          answer (a probe WAS attempted under ownership and did not
          positively reply) keeps its existing barrier-failure
          semantics.

        Sol correction f53b8ff7 packet 2 -- ``adoption_uncertain``:
        with the probe unavailable and the cache evidence not arriving
        within the budget, this switch is neither proven nor disproven.
        It is NOT completed (never a blind success) and NOT rolled back
        either: one durable ``account_switch.adoption_uncertain`` event
        is journaled (idempotent -- a repeat attempt appends no second
        one) and the typed ``adoption_uncertain`` refusal leaves the
        switch OPEN at ``store_adopted`` (the cell stays fenced), for an
        operator's own ``resume`` -- which re-runs this barrier against
        fresh evidence -- or ``abandon`` (the durable rollback).

        INFRA-510 -- the seat's live meters: the cache's ``accountUuid``
        names the seat's ORIGINAL login (the client stamps it from
        ``oauthAccount``, which a switch never rewrites), so after a
        switch it never names the destination and the proof above can
        not arrive. The seat's own meters can: once the seat's cache was
        fetched after ``store_adopted`` and its all-models weekly window
        resets at the destination account's instant and not the
        source's (:func:`usage_shows_destination`), the barrier passes
        with proof ``seat_store_meters_match_destination`` and
        ``adoption_scope: "seat_store"``, with a healthy pane reply or
        with the probe unavailable. When the probe is unavailable and a
        :class:`SeatUsageReadPort` is wired, the barrier runs ONE native
        ``/usage`` read under the seat's config dir
        (:meth:`_refresh_seat_usage`) so the meters are fresh; it never
        runs in a canonical store, and only while the seat store still
        holds exactly this switch's access-only mirror.

        What this proves -- and does not: that read authenticates with
        the seat STORE's credential, i.e. the one this switch wrote, so
        it proves the seat STORE bills the destination account. It does
        NOT prove the running session has already re-read its
        credential; that session adopts the destination on its next
        credential read (token re-read or restart). The issue's boundary
        accepts exactly this store-level proof (INFRA-510). The
        ``accountUuid`` + healthy-pane proof above stays the only
        running-process proof (``adoption_scope: "running_process"``).
        Meters that still show the source keep the switch
        ``adoption_uncertain``.

        The pre-existing utilization/resets-based comparison
        (:func:`_usage_reflects_destination`) is kept as SUPPLEMENTARY
        evidence only -- recorded, never gating. A pre-switch seat cache
        that already names the destination identity is the process's
        OWN same-account evidence (``same_account``, rolled back).

        Packet 4e: ``deadline`` is the ONE end-to-end budget of this
        attempt -- every poll sleep is ``await``ed through it (never
        ``time.sleep``), the same object is passed to
        ``bounded_inference`` so cmux reads/sends and its own polling
        draw it down, and the closing auth-status probe runs under it
        too; total elapsed can never exceed the configured deadline and
        the event loop is never blocked. Exhaustion is a barrier failure
        (rolled back), never a completion on unverified evidence.

        Critique F3: a barrier failure whose rollback VERIFIED closes the
        switch in the same operation (``abandoned``, journaled after the
        ``rolled_back`` receipt under the revision CAS) and the refusal
        carries ``terminal="abandoned"`` and ``switch_id``; a rollback
        whose restore failed leaves the recoverable
        ``rollback_restore_failed`` state open exactly as before.
        """

        from hermes_orchestrator.cmux_surfaces import DeadlineExpired

        events = self._switch_events(switch_id)
        if any(e.event_type == "account_switch.adopted" for e in events):
            return  # already proven; a crash before bind resumes at bind.
        if _pending_rollback(events) is not None:
            raise AccountSwitchRefused(
                "rollback_pending",
                "this switch has a journaled rollback intent without a "
                "verified receipt; resume or abandon reconciles the seat "
                "store before the barrier runs again",
            )

        adopted_event = next(
            e
            for e in reversed(events)
            if e.event_type == "account_switch.store_adopted"
        )
        account_key = str(adopted_event.payload["account_key"])
        store_adopted_at_ms = (
            datetime.fromisoformat(adopted_event.occurred_at).timestamp() * 1000.0
        )
        verified_event = next(
            e for e in events if e.event_type == "account_switch.destination_verified"
        )
        frozen_uuid_fingerprint = verified_event.payload.get(
            "destination_account_uuid_fingerprint"
        )
        seat_config = self._registry.get(identity.source_alias).config_dir
        destination_config = self._destination_config(identity)
        budget = (
            deadline
            if deadline is not None
            else _new_deadline(self._adoption_poll_deadline_seconds, self._monotonic)
        )
        # INFRA-535 A2: an out-of-band ``/login`` in the seat while this
        # switch waits at the barrier. A complete credential over the
        # mirror raises :class:`_LoginDetected` here, before any rollback
        # could restore the old credential over it; the entry point
        # settles the switch from the verified login (completed when it
        # is the destination account, superseded otherwise). Not
        # redundant with the rollback-intent and bind checks (critique
        # item 4, verified): when adoption is never proven (pane probe
        # unavailable, no meters) the barrier refuses
        # ``adoption_uncertain`` WITHOUT rolling back or binding, so
        # neither later check runs and a login made while the switch
        # waits would never settle it
        # (test_destination_login_settles_a_store_adopted_switch_as_completed).
        await self._expect_seat_store(
            identity,
            [_latest_mirror_state(events)[0]],
            budget=budget,
            context="barrier",
        )
        if not frozen_uuid_fingerprint:
            await self._roll_back(
                switch_id, identity, events, "no_frozen_destination_identity"
            )
            await self._abandon_after_rollback(
                switch_id,
                identity,
                reason="barrier_failed",
                barrier_reason="no_frozen_destination_identity",
            )
            raise AccountSwitchRefused(
                "barrier_failed",
                "this switch froze no destination login identity at "
                "verification, so adoption can never be proven; the seat's "
                "preserved credential was restored and the switch abandoned",
                switch_id=switch_id,
                terminal="abandoned",
            )

        # Read BEFORE polling: the store swap already happened (adopt_store
        # ran before this phase), but the live process has not re-read it
        # yet -- this is genuinely the pre-switch (still-old-account) cache
        # state, the baseline INFRA-370 steering point 3 asks for. Packet 2
        # (f53b8ff7): this phase can now run MORE THAN ONCE for the same
        # switch (an ``adoption_uncertain`` refusal leaves the switch open
        # for a later ``resume``, which re-enters here), so a cache entry
        # whose own ``fetchedAtMs`` already postdates ``store_adopted`` is
        # NOT a pre-switch snapshot -- it is exactly the incumbent's fresh
        # post-switch evidence a resumed barrier is looking for, and must
        # fall through to the definitive-evidence check below rather than
        # being mistaken for "never left the destination account".
        pre_switch_usage = self._usage_cache.read(seat_config)
        destination_usage = self._usage_cache.read(destination_config)  # supplementary
        pre_switch_account_uuid = _account_uuid(pre_switch_usage)
        pre_switch_fetched_at_ms = _fetched_at_ms(pre_switch_usage)
        pre_switch_is_stale = (
            pre_switch_fetched_at_ms is None
            or pre_switch_fetched_at_ms <= store_adopted_at_ms
        )
        if (
            pre_switch_is_stale
            and pre_switch_account_uuid is not None
            and _identity_fingerprint(pre_switch_account_uuid)
            == frozen_uuid_fingerprint
        ):
            await self._roll_back(
                switch_id, identity, events, "same_account_usage_cache_uuid_match"
            )
            await self._abandon_after_rollback(
                switch_id,
                identity,
                reason="same_account",
                barrier_reason="same_account_usage_cache_uuid_match",
            )
            raise AccountSwitchRefused(
                "same_account",
                "the seat's own pre-switch usage cache already named the "
                "destination's account -- the same underlying account, "
                "confirmed by the running process's own written record; the "
                "seat's preserved credential was restored and the switch "
                "abandoned",
                switch_id=switch_id,
                terminal="abandoned",
            )

        profile_env = self._registry.launch_env(identity.source_alias, self._base_env)
        # INFRA-510: the destination account's meters (the same attributed
        # read destination admission uses, never the switching seat's own)
        # and the source account's weekly reset -- known only while the
        # seat's cache still predates the mirror write.
        destination_meters, _aliases = self._destination_account_usage(
            identity.destination_kind,
            identity.destination_alias,
            exclude_alias=identity.source_alias,
        )
        recorded_source = verified_event.payload.get("source_weekly_reset")
        source_reset = _timestamp_datetime(recorded_source) if recorded_source else None
        # F3: a destination reading whose week already reset describes a
        # past week and can never match the seat's current one.
        destination_reset = weekly_reset(destination_meters)
        if destination_meters is None or destination_reset is None:
            destination_meter_state = "none"
        elif destination_reset <= self._now():
            destination_meter_state = "past_week"
            destination_meters = None
        else:
            destination_meter_state = "current"
        meter_capped: str | None = None
        proven = False
        proof = "usage_cache_accountuuid_and_fetchedatms"
        supplementary_match = False
        last_inference: AdoptionOutcome = "ambiguous"
        definitive = False
        meters_match = False
        usage_read_ran = False
        usage_read_state = "not_run"
        polls = 0
        # INFRA-535 A1: the running process's own successful model
        # request, started after the client's credential cache expired
        # on the mirror (see :meth:`_running_process_turn_proof`). Asked
        # once before the first sleep, so a resume whose seat already
        # answered completes at once, and again on every poll.
        turn_after = (
            datetime.fromisoformat(adopted_event.occurred_at)
            + RUNNING_PROCESS_ADOPTION_MARGIN
        )
        turn_versions = await self._running_process_turn_proof(
            switch_id, identity, turn_after, budget
        )
        turn_client_version = _known_good_client_version(turn_versions)
        turn_evidence = turn_client_version is not None
        if turn_evidence:
            proven = True
            proof = _PROOF_RUNNING_PROCESS_TURN
        while not proven and not budget.expired:
            await budget.sleep(self._poll_interval_seconds, sleep=self._sleep)
            polls += 1
            pane_ref = self._pane_ref(identity.cell_id)
            last_inference = "ambiguous"
            if pane_ref is not None:
                last_inference = await self._barrier.bounded_inference(
                    pane_ref, deadline=budget
                )
            if last_inference == "capped":
                continue
            turn_versions = await self._running_process_turn_proof(
                switch_id, identity, turn_after, budget
            )
            turn_client_version = _known_good_client_version(turn_versions)
            turn_evidence = turn_client_version is not None
            if turn_evidence:
                proven = True
                proof = _PROOF_RUNNING_PROCESS_TURN
                break
            if (
                last_inference == "probe_unavailable"
                and not usage_read_ran
                and self._usage_read is not None
            ):
                usage_read_ran = True
                try:
                    usage_read_state = await self._refresh_seat_usage(
                        switch_id, identity, budget
                    )
                except DeadlineExpired:
                    break
            current_usage = self._usage_cache.read(seat_config)
            current_account_uuid = _account_uuid(current_usage)
            current_fetched_at_ms = _fetched_at_ms(current_usage)
            definitive = (
                current_account_uuid is not None
                and _identity_fingerprint(current_account_uuid)
                == frozen_uuid_fingerprint
                and current_fetched_at_ms is not None
                and current_fetched_at_ms > store_adopted_at_ms
            )
            supplementary_match = _usage_reflects_destination(
                current_usage, destination_usage, pre_switch_usage
            )
            meters_match = usage_shows_destination(
                current_usage,
                destination_meters,
                source_reset=source_reset,
                adopted_at_ms=store_adopted_at_ms,
            )
            # Sol correction 034ca33a packet 2: ``probe_unavailable`` is
            # an ABSENCE of pane evidence, not a healthy one -- fresh
            # cache identity plus an unrelated auth-status subprocess is
            # never a correlated inference from the incumbent pane/
            # process. Only an actual "healthy" reply here proves
            # adoption; ``probe_unavailable`` alone (however fresh the
            # cache) falls through to the typed, recoverable
            # ``adoption_uncertain`` refusal below instead of completing.
            if definitive and last_inference == "healthy":
                proven = True
                break
            # INFRA-510: the seat's own live meters, read under the seat's
            # config dir after the mirror write, resetting at the
            # destination account's weekly instant (and not the source's)
            # prove the seat runs the destination account -- with a
            # healthy pane reply or with no pane probe possible at all.
            if meters_match and last_inference in ("healthy", "probe_unavailable"):
                # The seat now runs the destination account -- but a fresh
                # read showing that account exhausted is a capped
                # adoption: rolled back, never bound.
                exhausted = exhausted_meter(current_usage, self._now())
                if exhausted is not None:
                    meter_capped = exhausted[0]
                    break
                proven = True
                proof = "seat_store_meters_match_destination"
                break
        if (
            not proven
            and meter_capped is None
            and last_inference == "probe_unavailable"
        ):
            # Packet 2 (f53b8ff7): no probe evidence can exist at this
            # boundary and the incumbent's own cache evidence did not
            # arrive in budget -- uncertain, typed, durable; never a
            # completion and never an automatic rollback.
            events = self._switch_events(switch_id)
            if events[-1].event_type != "account_switch.adoption_uncertain":
                with self._database.transaction() as connection:
                    prove_seat_linkage_in(connection, identity.linkage)
                    _cas_switch_revision(connection, switch_id, events)
                    self._events.append(
                        connection,
                        EventInput(
                            event_type="account_switch.adoption_uncertain",
                            aggregate_type="account_switch",
                            aggregate_id=switch_id,
                            payload={
                                "seat_alias": identity.source_alias,
                                "destination_alias": identity.destination_alias,
                                "account_key": account_key,
                                "probe": "unavailable",
                                "polls": polls,
                                "usage_cache_evidence": definitive,
                                "usage_meter_evidence": meters_match,
                                "running_process_turn_evidence": turn_evidence,
                                # Critique item 1: turns seen from client
                                # versions the proof does not cover.
                                "running_process_turn_client_versions": (
                                    _client_versions_summary(turn_versions)
                                ),
                                "seat_usage_read": usage_read_state == "ran",
                                "seat_usage_read_state": usage_read_state,
                                "source_weekly_reset_known": source_reset is not None,
                                "destination_meters": destination_meter_state,
                                "supplementary_utilization_match": (
                                    supplementary_match
                                ),
                            },
                        ),
                    )
            raise AccountSwitchRefused(
                "adoption_uncertain",
                "the pane probe is unavailable at this boundary (no exclusive "
                "pane-input ownership exists, so it is never sent) and the "
                "seat's own usage meters did not show the destination account "
                f"within the budget (source week "
                f"{'known' if source_reset is not None else 'unknown'}, "
                f"destination meters {destination_meter_state}); the switch "
                "stays "
                "open at store_adopted -- nothing was completed and nothing "
                "was rolled back. To clear: let the seat answer one more "
                "prompt (its successful turn is the proof), then run "
                "`hermes-orchestrator account-switch resume "
                f"--switch-id {switch_id}`; or give it up with "
                "`hermes-orchestrator account-switch abandon "
                f"--switch-id {switch_id} --by <you> --reason <why>`",
                switch_id=switch_id,
            )
        status_healthy = False
        deadline_exhausted = False
        if proven:
            # Supplementary only -- but it is a subprocess, so it runs off
            # the event loop and under the same shared budget.
            try:
                status = await budget.run(
                    lambda: asyncio.to_thread(self._barrier.auth_status, profile_env)
                )
            except DeadlineExpired:
                deadline_exhausted = True
            else:
                status_healthy = status.healthy

        if not proven or not status_healthy:
            if meter_capped is not None:
                reason = "destination_" + meter_capped.replace(" ", "_").replace(
                    "-", "_"
                ) + "_exhausted"
            elif not proven:
                reason = (
                    "usage_cache_accountuuid_or_fetchedatms_not_proven"
                    if last_inference == "healthy"
                    else f"inference_{last_inference}"
                )
            elif deadline_exhausted:
                reason = "deadline_exhausted_before_auth_status"
            else:
                reason = "auth_status_unhealthy"
            await self._roll_back(switch_id, identity, events, reason)
            await self._abandon_after_rollback(
                switch_id, identity, reason="barrier_failed", barrier_reason=reason
            )
            raise AccountSwitchRefused(
                "barrier_failed",
                "the adoption barrier did not observe the running process's "
                "own usage cache (accountUuid + a post-adoption fetchedAtMs) "
                "proving it adopted the destination account, with a fresh, "
                "non-capped pane reply; the seat's preserved credential was "
                "restored and the switch abandoned",
                switch_id=switch_id,
                terminal="abandoned",
            )
        with self._database.transaction() as connection:
            prove_seat_linkage_in(connection, identity.linkage)
            _cas_switch_revision(connection, switch_id, events)
            self._events.append(
                connection,
                EventInput(
                    event_type="account_switch.adopted",
                    aggregate_type="account_switch",
                    aggregate_id=switch_id,
                    payload={
                        "seat_alias": identity.source_alias,
                        "destination_alias": identity.destination_alias,
                        "account_key": account_key,
                        "proof": proof,
                        # INFRA-510 / Merger 11276617 P1: the meter proof
                        # is STORE-level (the seat store bills the
                        # destination; the running session adopts on its
                        # next credential read), never a live-process one.
                        "adoption_scope": (
                            "seat_store"
                            if proof == "seat_store_meters_match_destination"
                            else "running_process"
                        ),
                        # Sol correction 034ca33a packet 2 still holds for
                        # the accountUuid proof (only with a "healthy" pane
                        # reply); INFRA-510's meter proof is accepted with
                        # the probe unavailable too, recorded as such.
                        "probe": (
                            "healthy" if last_inference == "healthy" else "unavailable"
                        ),
                        "running_process_turn_evidence": turn_evidence,
                        # Critique item 1: the seat's client version, read
                        # from the proving transcript entry (only a
                        # known-good version proves adoption).
                        "running_process_client_version": turn_client_version,
                        "seat_usage_read": usage_read_state == "ran",
                        "seat_usage_read_state": usage_read_state,
                        "supplementary_utilization_match": supplementary_match,
                        "polls": polls,
                    },
                ),
            )

    async def _refresh_seat_usage(
        self, switch_id: str, identity: SwitchIdentity, budget: Deadline
    ) -> str:
        """INFRA-510: one native usage read under the SEAT's config dir,
        off the event loop, under the attempt's budget. Returns what
        happened: ``ran``, ``skipped_not_seat_store`` or
        ``skipped_store_changed``.

        Two gates run immediately before the spawn, both read-only:

        - the directory is re-classified: the read runs only in a
          registered seat store, never in a canonical one (INFRA-434 S1:
          no native turn in a canonical store);
        - Merger 11276617 P2: the live seat store must still hold exactly
          the access-only mirror this switch wrote (the newest
          ``store_adopted``/``mirror_refreshed``/``mirror_restored``
          version) and NO refresh token. A resume of an
          ``adoption_uncertain`` switch reaches here without re-running
          adoption, so a full credential written back by the live
          process or an operator ``/login`` would otherwise make this
          read a second refresh holder (INFRA-434 I1). On any mismatch
          nothing is spawned; ``bind``'s existing ``seat_store_changed``
          check (and the login-supersede handling) owns that state."""

        assert self._usage_read is not None
        seat_config = self._registry.get(identity.source_alias).config_dir
        if self._store_kind(seat_config) != "seat":
            return "skipped_not_seat_store"
        if not await self._seat_store_holds_mirror(switch_id, identity, budget):
            return "skipped_store_changed"
        profile_env = self._probe_env("seat", identity.source_alias)
        usage_read = self._usage_read
        remaining = budget.remaining()
        await budget.run(
            lambda: asyncio.to_thread(
                usage_read.refresh, profile_env, timeout_seconds=remaining
            )
        )
        return "ran"

    async def _seat_store_holds_mirror(
        self, switch_id: str, identity: SwitchIdentity, budget: Deadline
    ) -> bool:
        """True only while the live seat store holds exactly the newest
        access-only mirror this switch wrote (the newest
        ``store_adopted``/``mirror_refreshed``/``mirror_restored``
        version) and no refresh token (Merger 11276617 P2)."""

        seat_config = self._registry.get(identity.source_alias).config_dir
        expected_version, _expires = _latest_mirror_state(
            self._switch_events(switch_id)
        )
        live = await _under_budget(budget, self._credential_store.read, seat_config)
        return not (
            live is None
            or live.get("refreshToken")
            or expected_version is None
            or _live_version(live) != expected_version
        )

    async def _running_process_turn_proof(
        self,
        switch_id: str,
        identity: SwitchIdentity,
        turn_after: datetime,
        budget: Deadline,
    ) -> tuple[str | None, ...]:
        """INFRA-535 A1 -- the pane-free running-process proof. Returns
        the client versions of the qualifying responses (empty: no
        proof) when both hold, read in this order:

        - the seat store still holds exactly this switch's newest
          access-only mirror (:meth:`_seat_store_holds_mirror`). No other
          credential can have been there since ``store_adopted``: any
          other write is a login (a complete credential, caught by the
          barrier first) or a journaled write of this switch;
        - the seat session's own transcript (``identity.session_id``,
          the exact session this switch's linkage proved) shows a
          successful model response to a request that started after
          ``turn_after`` (``store_adopted`` plus
          :data:`RUNNING_PROCESS_ADOPTION_MARGIN`).

        The client re-reads its credential store for every request
        through a 30 s cache, so such a request authenticated with the
        mirror, which is the destination token verified at
        ``destination_verified``. That cache bound was read from one
        client bundle, so the caller accepts only a response whose
        recorded client version is in
        :data:`TRANSCRIPT_PROOF_CLIENT_VERSIONS`
        (:func:`_known_good_client_version`). The proof reads files
        only: no pane input, no pane ownership, no subprocess."""

        if budget.expired:
            return ()
        seat_config = self._registry.get(identity.source_alias).config_dir
        try:
            if not await self._seat_store_holds_mirror(switch_id, identity, budget):
                return ()
            versions = await _under_budget(
                budget,
                self._session_transcripts.turn_client_versions_after,
                seat_config,
                identity.session_id,
                turn_after,
            )
        except AccountSwitchRefused as refused:
            # A read cut off by the shared budget is simply no proof;
            # the barrier's own budget handling decides what follows.
            if refused.reason != "deadline_exhausted":
                raise
            return ()
        return tuple(versions)

    def _pane_ref(self, cell_id: str) -> CmuxSurfaceRef | None:
        row = self._database.execute(
            "SELECT workspace_uuid, surface_uuid FROM cmux_surface_bindings "
            "WHERE role = 'lead' AND cell_id = ? AND state = 'active'",
            (cell_id,),
        ).fetchone()
        if row is None:
            return None
        return CmuxSurfaceRef(
            workspace_uuid=str(row["workspace_uuid"]),
            surface_uuid=str(row["surface_uuid"]),
        )

    # -- phase 6: bind ------------------------------------------------

    async def _bind(
        self,
        switch_id: str,
        identity: SwitchIdentity,
        evidence: SwitchEvidence,
        events: list[EventRecord],
        *,
        budget: Deadline | None = None,
    ) -> AccountSwitchOutcome:
        """CAS the cell active, clear the rotation-queue row, journal the
        alias->account link, and complete -- UNLESS the currently-
        mirrored access token expires too soon (INFRA-370 steering point
        4), in which case this refuses ``token_expiring_soon`` with zero
        further writes; :meth:`refresh_mirror` then
        :meth:`resume`/:meth:`_bind` again once refreshed.

        The preserved credential item is deliberately NEVER deleted
        here: it is keyed by the account's own identity, not this
        switch, and stays a durable, reusable vault for that account's
        credentials (refresh grant included) -- for a future switch back
        onto it, or any other seat that later runs it. Reclaiming it is
        a separate, explicit operation this module does not perform
        automatically.

        INFRA-382 correction 423324f1 packet 3: this transaction also
        rebinds ``identity.source_alias``'s independent native
        session-cap dimension (``profiles.capacity_model_for_limit_kind``
        packet 2) onto the new account epoch with a fresh ``available``
        observation, keyed to ``now`` -- session capacity must be
        account-stable across a switch. Without it, a still-live
        pre-switch session cap on the alias outlives the switch and
        (through the ``account_switch.bound`` link this same transaction
        journals) wrongly caps the destination alias too.
        """

        events = self._switch_events(switch_id)
        if budget is None:
            budget = _new_deadline(
                self._adoption_poll_deadline_seconds, self._monotonic
            )
        if _pending_rollback(events) is not None:
            raise AccountSwitchRefused(
                "rollback_pending",
                "this switch has a journaled rollback intent without a "
                "verified receipt; it is never bound until resume or abandon "
                "reconciles the seat store",
            )
        latest_version, latest_expires_at = _latest_mirror_state(events)
        now = self._now()
        if latest_expires_at is not None:
            remaining = latest_expires_at - now
            if remaining < self._minimum_mirror_validity:
                if identity.destination_kind == "canonical":
                    # INFRA-434 S1 critique 3: a canonical destination is
                    # never freshened by a probe any more, so
                    # ``refresh_mirror`` alone cannot clear this.
                    fingerprint = _config_dir_fingerprint(
                        self._destination_config(identity)
                    )
                    clearing = (
                        "refresh the canonical store natively (one "
                        "operator-attended `claude` session under that "
                        f"directory, config-dir fingerprint {fingerprint}), "
                        "then run `hermes-orchestrator account-switch "
                        f"refresh-mirror --switch-id {switch_id}` and "
                        "`hermes-orchestrator account-switch resume "
                        f"--switch-id {switch_id}`; or give the switch up with "
                        "`hermes-orchestrator account-switch abandon "
                        f"--switch-id {switch_id} --by <you> --reason <why>`"
                    )
                else:
                    clearing = (
                        "run `hermes-orchestrator account-switch "
                        f"refresh-mirror --switch-id {switch_id}` once the "
                        "destination seat's own process has renewed it, then "
                        "`hermes-orchestrator account-switch resume "
                        f"--switch-id {switch_id}`"
                    )
                raise AccountSwitchRefused(
                    "token_expiring_soon",
                    f"the mirrored destination token expires in {remaining} "
                    f"(minimum {self._minimum_mirror_validity} required); "
                    f"nothing was written. To clear: {clearing}",
                    switch_id=switch_id,
                )
        with self._database.transaction() as connection:
            # Security-critique fix (defect 4), generalized by packet 2:
            # the ONE exact seat-linkage proof and the aggregate's
            # revision CAS both run INSIDE this same transaction, before
            # any write -- a seat mutated between the barrier and bind
            # refuses cleanly (typed, zero writes), and of two racing
            # terminal transitions exactly one wins: a duplicate resume
            # finds ``completed`` here and reports a replay without a
            # second bound/completed event or capacity row.
            current_cell_state = prove_seat_linkage_in(
                connection, identity.linkage, state_reason="cell_state_changed"
            )
            _cas_switch_revision(connection, switch_id, events)
            # Packet 3b: never bind while the live seat store disagrees
            # with the durable expectation (the newest mirror this switch
            # wrote) -- read in the same step as the binding writes.
            # INFRA-388: a complete credential here is a manual login and
            # supersedes the switch instead of being bound over.
            _live, live_version = await self._expect_seat_store(
                identity, [latest_version], budget=budget, context="bind"
            )
            if live_version != latest_version:
                raise AccountSwitchRefused(
                    "seat_store_changed",
                    "the seat's live credential store no longer holds the "
                    "mirror this switch wrote; nothing was bound",
                )
            bound_account_alias = (
                identity.destination_alias
                if identity.destination_kind == "canonical"
                else None
            )
            connection.execute(
                "INSERT INTO profile_capacity_observations("
                "profile_alias, model, state, source, observed_at, "
                "resets_at, detail, limit_kind, account_alias) "
                "VALUES (?, 'fable', 'available', 'operator_attestation', "
                "?, ?, ?, NULL, ?)",
                (
                    identity.source_alias,
                    now.isoformat(),
                    evidence.capacity_resets_at.isoformat()
                    if evidence.capacity_resets_at
                    else None,
                    f"account switch {switch_id} mirrors "
                    f"{identity.destination_alias}'s available observation",
                    # INFRA-586 migration 0139: the account this
                    # observation is about -- only a canonical
                    # destination's alias names an account; a seat
                    # destination's alias is a seat profile (NULL).
                    bound_account_alias,
                ),
            )
            # INFRA-382 correction 423324f1 packet 3: the write above
            # only ever refreshes the plain "fable" (weekly-Fable/
            # monthly-spend) dimension. Left alone, ``identity.
            # source_alias``'s OWN native session-cap row (its
            # independent ``f"{model}:session"`` slot -- packet 2)
            # keeps naming whatever account it observed BEFORE this
            # switch: the seat now runs ``identity.destination_alias``'s
            # account, but a still-live pre-switch session cap on the
            # alias would (a) keep refusing the seat itself under its
            # own account epoch and (b) propagate as "linked
            # source_alias session-capped" to every alias the fresh
            # ``account_switch.bound`` event below now links it to --
            # including the destination alias, which never earned that
            # refusal. Rebind the session dimension HERE, atomically
            # with the very same bind: a fresh ``available`` observation
            # for ``source_alias``'s session slot, keyed to ``now`` (the
            # new account epoch -- strictly newer than any pre-switch
            # session row, so it is the new evidence under the
            # dimension's own newest-observation-wins contract). This
            # never fabricates an ``available`` verdict for the
            # DESTINATION account: a genuine destination-account session
            # cap lives on ``destination_alias``'s own session row and
            # keeps refusing every alias linked to it (destination and
            # source alike) through the unmodified, shared
            # ``capacity_admission_refusal`` link-following exactly like
            # a live weekly-Fable/monthly-spend cap always has.
            connection.execute(
                "INSERT INTO profile_capacity_observations("
                "profile_alias, model, state, source, observed_at, "
                "resets_at, detail, limit_kind, account_alias) "
                "VALUES (?, ?, 'available', 'operator_attestation', "
                "?, NULL, ?, NULL, ?)",
                (
                    identity.source_alias,
                    capacity_model_for_limit_kind("fable", SESSION_LIMIT_KIND),
                    now.isoformat(),
                    f"account switch {switch_id} rebinds "
                    f"{identity.source_alias}'s session-capacity "
                    f"dimension onto {identity.destination_alias}'s "
                    "account epoch; a genuine destination-account "
                    "session cap still propagates through the durable "
                    "alias->account link",
                    # INFRA-586 migration 0139: as the weekly-Fable
                    # rebind above.
                    bound_account_alias,
                ),
            )
            if current_cell_state == "handoff_required":
                cas = connection.execute(
                    "UPDATE project_cells SET state = 'active', "
                    "updated_at = ? WHERE cell_id = ? AND session_id = ? "
                    "AND profile_alias = ? AND state = 'handoff_required'",
                    (
                        now.isoformat(),
                        identity.cell_id,
                        identity.session_id,
                        identity.source_alias,
                    ),
                )
                # Defense in depth, not a reachable race: the SELECT just
                # above and this UPDATE run on the SAME connection inside
                # ONE ``BEGIN IMMEDIATE`` transaction, so nothing else can
                # write ``project_cells`` in between -- a 0 rowcount here
                # can only happen if this predicate ever drifted from the
                # SELECT's own (identity, state) proof above. Covered by
                # a fake-connection test
                # (``test_bind_cell_state_changed_rowcount_guard_fires``)
                # that forces exactly this branch without any real
                # inconsistency.
                if cas.rowcount == 0:
                    raise AccountSwitchRefused(
                        "cell_state_changed",
                        f"cell {identity.cell_id!r} changed underneath the "
                        "CAS; nothing was bound",
                    )
            self._rotation_queue(connection, identity.cell_id)
            self._events.append(
                connection,
                EventInput(
                    event_type="account_switch.bound",
                    aggregate_type="account_switch",
                    aggregate_id=switch_id,
                    payload={
                        "seat_alias": identity.source_alias,
                        "destination_alias": identity.destination_alias,
                        "destination_kind": identity.destination_kind,
                        # Both aliases now identify the SAME underlying
                        # account: the destination's own fingerprint --
                        # readers group by this, never by alias pairing.
                        "account_fingerprint": (
                            evidence.destination_account_fingerprint
                        ),
                        # INFRA-388 B2: the server-verified account UUID
                        # fingerprint; readers prefer it when present.
                        "account_uuid_fingerprint": (
                            evidence.destination_account_uuid_fingerprint
                        ),
                        # The credential VERSION now mirrored on the seat
                        # (a version marker, never an identity signal).
                        "credential_version": (
                            latest_version or evidence.destination_credential_version
                        ),
                    },
                ),
            )
            # INFRA-388 B3: the SEAT alias is rebound to the account it
            # now runs, in the same transaction (kind ``seat`` only).
            previous = _latest_alias_binding(connection, "seat", identity.source_alias)
            self._journal_alias_binding(
                connection,
                kind="seat",
                alias=identity.source_alias,
                account_uuid_fingerprint=evidence.destination_account_uuid_fingerprint,
                account_fingerprint=evidence.destination_account_fingerprint,
                reason="account_switch",
                previous_account_uuid_fingerprint=(
                    str(previous.payload.get("account_uuid_fingerprint") or "") or None
                    if previous is not None
                    else None
                ),
                extra={"switch_id": switch_id},
                account_alias=_switch_account_alias(connection, identity),
                cell_id=identity.cell_id,
                session_id=identity.session_id,
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="account_switch.completed",
                    aggregate_type="account_switch",
                    aggregate_id=switch_id,
                    payload={
                        "seat_alias": identity.source_alias,
                        "destination_alias": identity.destination_alias,
                        "cell_id": identity.cell_id,
                    },
                ),
            )
        return AccountSwitchOutcome(
            ok=True,
            switch_id=switch_id,
            phase="completed",
            seat_alias=identity.source_alias,
            destination_alias=identity.destination_alias,
            cell_id=identity.cell_id,
            replay=False,
            detail=_completion_detail(self._switch_events(switch_id)),
        )


    # -- INFRA-388: alias verification / enrolment and store audit -------

    async def verify_alias(
        self,
        kind: str,
        alias: str,
        *,
        reassign_reason: str | None = None,
        by: str = "operator",
        share_with: str | None = None,
        share_reason: str | None = None,
    ) -> AliasVerification:
        """INFRA-388 B3 -- bind ``(kind, alias)`` to its server-verified
        account UUID, or prove the existing binding.

        Entry point: ``python -m hermes_orchestrator.account_switch
        verify-account --kind K --alias A [--reassign --reason R]
        [--share-with OTHER --reason R]``.
        Evidence: the store is read (a revoked shape refuses
        ``grant_revoked`` for that store; nothing readable refuses
        ``destination_store_unavailable``; correction 71a462c7 packet 1:
        a canonical store without a refresh grant refuses
        ``canonical_credential_incomplete``), THIS operation's own
        native probe causally verifies the login artifact
        (:meth:`_probe_verified`), and the store is re-read after the
        probe. State change, in ONE transaction after re-reading the
        newest binding AND (packet 2) re-reading the live store and
        artifact -- which must still hold exactly the post-probe version
        and the verified UUID, else ``credential_changed_since_probe``
        with zero writes: none when the binding already names this UUID
        (a zero-write replay); a first ``account_alias.bound``
        (``first_verification``) when the alias was never bound; for a
        SEAT alias a rebind (``verified_login`` -- a seat legitimately
        changes account, and a verified manual login is honoured); for a
        CANONICAL alias bound to a DIFFERENT UUID the typed
        ``alias_reassigned`` refusal with zero writes, unless
        ``reassign_reason`` is given, in which case the rebind is
        journaled with that reason and the previous UUID. Packet 1: a
        canonical binding is refused ``canonical_uuid_already_bound``
        (zero writes, naming the other alias) when ANOTHER canonical
        alias's newest binding already names this UUID -- two canonical
        aliases never silently enrol one account -- unless the operator
        states the sharing contract explicitly (``share_with`` naming
        that alias plus ``share_reason``), which is journaled on the
        binding (``shared_with``/``share_reason``). A seat store is never
        copied into a canonical alias and nothing is auto-enrolled: this
        binds a directory's OWN verified login, nothing else.

        Sol correction b1781394 packet 1: the final expected-version
        check requires canonical COMPLETENESS and compares the grant
        shape too (:func:`_grant_version`), and the canonical UUID
        uniqueness rule runs BEFORE both the first-bind and the
        ``already_bound`` replay returns -- a pre-existing unshared
        duplicate binding is refused ``canonical_uuid_already_bound``
        on replay instead of being silently accepted; only an explicitly
        journaled sharing contract (this alias's binding naming the
        holder, the holder's binding naming this alias, or
        ``share_with`` now) passes. Packet 2: the binding row is this
        operation's effect -- after it is appended, and before it
        commits, the store and artifact are read ONCE MORE and any drift
        rolls the row back (``credential_changed_since_probe``, zero
        rows); native turns never run inside the transaction."""

        store_kind_of(kind)
        if kind == "canonical" and reassign_reason is not None and not reassign_reason:
            raise AccountSwitchRefused(
                "alias_reassigned", "an explicit reassignment requires a reason"
            )
        if kind == "canonical" and share_with is not None and not share_reason:
            raise AccountSwitchRefused(
                "canonical_uuid_already_bound",
                "an explicit sharing contract (share_with) requires a reason",
            )
        try:
            config_dir = self._config_dir(kind, alias)
        except ValueError as error:
            raise AccountSwitchRefused(
                "destination_unknown_alias", str(error)
            ) from error
        store_origin = _origin_of_role(kind)
        budget = _new_deadline(self._adoption_poll_deadline_seconds, self._monotonic)
        label = f"{kind} {alias!r}"
        stored = await _under_budget(budget, self._credential_store.read, config_dir)
        if _revoked_shape(stored):
            raise AccountSwitchRefused(
                "grant_revoked",
                f"{label}'s credential store holds neither an access "
                "nor a refresh token (a revoked or blanked grant); nothing was "
                "written or deleted",
                origin=store_origin,
            )
        if not stored or not stored.get("accessToken"):
            raise AccountSwitchRefused(
                "destination_store_unavailable",
                f"{label}'s credential store is unreadable; nothing was written",
                origin=store_origin,
            )
        self._require_canonical_complete(kind, stored, label, origin=store_origin)
        # The native turn runs here, OUTSIDE any write transaction.
        identity, verified = await self._probe_verified(
            kind, alias, budget=budget, role=kind, require=True
        )
        assert verified is not None
        uuid_fingerprint = verified
        # Correction 71a462c7 packet 2: the probe may have rotated the
        # store -- the binding describes the POST-probe credential.
        probed = await _under_budget(budget, self._credential_store.read, config_dir)
        probed_version = _live_version(probed)
        if probed_version is None:
            raise AccountSwitchRefused(
                "destination_store_unavailable",
                f"{label}'s credential store is unreadable after the probe; "
                "nothing was written",
                origin=store_origin,
            )
        self._require_canonical_complete(kind, probed, label, origin=store_origin)
        credential_complete = _credential_complete(probed)
        probed_grant_version = _grant_version(probed)
        client_version = await self._client_version(kind, alias, budget)
        drift = (
            f"{label}'s credential store or login artifact changed between "
            "this verification's probe and its commit; nothing was written "
            "and no alias was bound -- run verify-account again against the "
            "current contents"
        )

        async def _require_unchanged() -> None:
            # Correction b1781394 packet 1: the compared state is the
            # exact access version, the grant shape (refresh grant
            # present and identical) and the verified UUID -- and a
            # CANONICAL store must still be COMPLETE at the boundary.
            self._require_store_unchanged_since_probe(
                config_dir,
                await _under_budget(budget, self._credential_store.read, config_dir),
                expected_version=probed_version,
                expected_uuid_fingerprint=uuid_fingerprint,
                require_complete=kind == "canonical",
                expected_grant_version=probed_grant_version,
                detail=drift,
                origin=store_origin,
            )

        with self._database.transaction() as connection:
            # Packet 2: the exact version, grant shape and verified UUID
            # are compared once more at the commit boundary, before ANY
            # decision -- even a "replay" is never reported from stale
            # evidence. Store reads only: no native turn under the lock.
            await _require_unchanged()
            existing = _latest_alias_binding(connection, kind, alias)
            previous_uuid = (
                str(existing.payload.get("account_uuid_fingerprint") or "") or None
                if existing is not None
                else None
            )
            if (
                existing is not None
                and previous_uuid != uuid_fingerprint
                and kind == "canonical"
                and reassign_reason is None
            ):
                raise AccountSwitchRefused(
                    "alias_reassigned",
                    f"canonical account {alias!r} is bound to a different "
                    "account than its store now verifies as; nothing was "
                    "written -- reassign explicitly with a journaled reason",
                )
            shared_with: str | None = None
            contract_journaled = True
            if kind == "canonical":
                # Correction b1781394 packet 1: one verified account, one
                # canonical alias -- validated BEFORE the replay return
                # and before the first bind alike, so a pre-existing
                # unshared duplicate binding is never silently accepted.
                shared_with, contract_journaled = self._require_canonical_uuid_unshared(
                    connection,
                    alias,
                    uuid_fingerprint,
                    share_with=share_with,
                    registered={a.alias for a in self._accounts.accounts},
                )
            if previous_uuid == uuid_fingerprint and (
                contract_journaled or shared_with is None
            ):
                return AliasVerification(
                    kind=kind,
                    alias=alias,
                    account_uuid_fingerprint=uuid_fingerprint,
                    credential_complete=credential_complete,
                    replay=True,
                    reason="already_bound",
                )
            if previous_uuid == uuid_fingerprint:
                # Already bound to this account; the sharing contract the
                # operator states NOW is what passes the uniqueness rule,
                # so it is journaled (same UUID) rather than left implicit.
                reason = "sharing_contract"
            elif existing is None:
                reason = "first_verification"
            elif kind == "canonical":
                reason = "operator_reassign"
            else:
                reason = "verified_login"
            self._journal_alias_binding(
                connection,
                kind=kind,
                alias=alias,
                account_uuid_fingerprint=uuid_fingerprint,
                account_fingerprint=identity.fingerprint(),
                reason=reason,
                previous_account_uuid_fingerprint=previous_uuid,
                extra={
                    "by": by,
                    "reassign_reason": reassign_reason,
                    "credential_complete": credential_complete,
                    "credential_version": probed_version,
                    "credential_grant_version": probed_grant_version,
                    "shared_with": shared_with,
                    "share_reason": share_reason if shared_with else None,
                    "client_version": client_version,
                },
                account_alias=alias if kind == "canonical" else None,
            )
            # Correction b1781394 packet 2 -- the post-effect read: the
            # binding row above is this operation's effect. The store and
            # artifact are read ONCE MORE after it is appended and before
            # it commits; a login that landed after the pre-effect
            # comparison rolls the row back (zero rows committed) instead
            # of committing stale identity/version evidence.
            await _require_unchanged()
        return AliasVerification(
            kind=kind,
            alias=alias,
            account_uuid_fingerprint=uuid_fingerprint,
            credential_complete=credential_complete,
            replay=False,
            reason=reason,
        )

    @staticmethod
    def _require_canonical_uuid_unshared(
        connection: Any,
        alias: str,
        account_uuid_fingerprint: str,
        *,
        share_with: str | None,
        registered: set[str],
    ) -> tuple[str | None, bool]:
        """Correction 71a462c7 packet 1 as corrected by b1781394 packet 1:
        inside the binding transaction, every OTHER canonical alias whose
        newest binding names ``account_uuid_fingerprint`` must be covered
        by an explicit sharing contract -- ``share_with`` naming it now,
        THIS alias's own newest binding journaling ``shared_with`` = that
        alias, or that alias's binding journaling ``shared_with`` = this
        alias. Anything else refuses ``canonical_uuid_already_bound``
        (zero writes) naming the unshared holder(s); a ``share_with`` that
        names a non-holder is refused too. Returns ``(shared_with,
        journaled)``: the alias to journal as ``shared_with`` on a new
        binding (``None`` with no other holder) and whether every other
        holder was already covered by a JOURNALED contract (``False``
        when only the ``share_with`` given now covers one -- a replay
        then journals that contract instead of returning zero-write)."""

        # INFRA-406: only aliases in the CURRENT accounts.yaml hold an
        # account -- a renamed or removed alias's old binding never blocks.
        holders = {
            holder: contract
            for holder, contract in _canonical_holders_of(
                connection, account_uuid_fingerprint
            ).items()
            if holder in registered
        }
        own_contract = holders.get(alias)
        others = {
            other: contract for other, contract in holders.items() if other != alias
        }
        if not others:
            return None, True
        journaled = all(
            own_contract == other or contract == alias
            for other, contract in others.items()
        )
        unshared = sorted(
            other
            for other, contract in others.items()
            if other != share_with and own_contract != other and contract != alias
        )
        if unshared or (share_with is not None and share_with not in others):
            raise AccountSwitchRefused(
                "canonical_uuid_already_bound",
                f"the account canonical {alias!r} verifies as is "
                "already bound to canonical alias(es) "
                f"{', '.join(repr(o) for o in (unshared or sorted(others)))}; "
                "two canonical aliases never silently enrol one "
                "account -- nothing was written (an explicit "
                "sharing contract needs verify-account --share-with "
                "<alias> --reason ...)",
            )
        if share_with is not None:
            return share_with, journaled
        if own_contract is not None:
            return own_contract, journaled
        return (
            next(
                other
                for other, contract in sorted(others.items())
                if contract == alias
            ),
            journaled,
        )

    async def retire_preserved(
        self, alias: str, *, by: str, reason: str
    ) -> PreservedRetirement:
        """INFRA-535 part B -- the clearing command a
        ``preserved_credential_conflict`` refusal names: retire the vault
        item under seat ``alias``'s account key and replace it with the
        seat store's own COMPLETE credential, from source-of-truth
        evidence.

        Entry point: ``python -m hermes_orchestrator.account_switch
        retire-preserved --alias A --by WHO --reason WHY`` (also
        ``hermes-orchestrator account-switch retire-preserved``).
        Evidence: the seat store must hold a complete credential; THIS
        operation's own bounded native turn causally verifies the
        store's account (:meth:`_probe_verified`, exactly as
        ``verify-account``); the store is re-read after the probe and
        must still be complete. The account key is the verified
        identity's fingerprint -- the key ``preserve`` uses -- so only
        that account's item is ever touched. State change: one
        ``account_preservation.retired`` receipt (cause
        ``no_refresh_grant``/``superseded_by_later_login`` when the
        journal proves it, else ``operator_verified`` carrying ``by``,
        ``reason`` and the verified UUID fingerprint), then the fenced
        vault write (:meth:`_retire_stale_preserved`). The account keeps
        a complete credential throughout: the replacement stays in the
        seat store. Replay (the vault already holds the store's
        credential, or nothing is preserved) writes nothing. Refusals,
        all zero-write: ``destination_unknown_alias``,
        ``source_credential_unavailable`` (the store holds no complete
        credential), the probe's own refusals,
        ``source_account_changed`` (the login artifact re-snapshotted
        after the post-probe read names another account, or the store no
        longer holds the post-probe version when the retirement is
        decided), and
        ``preserved_credential_conflict`` naming an open switch whose
        rollback source the item is."""

        try:
            config_dir = self._config_dir("seat", alias)
        except ValueError as error:
            raise AccountSwitchRefused(
                "destination_unknown_alias", str(error)
            ) from error
        budget = _new_deadline(self._adoption_poll_deadline_seconds, self._monotonic)
        unavailable = (
            f"seat {alias!r}'s store holds no complete credential (no refresh "
            "grant), so nothing can replace the preserved item; nothing was "
            "written"
        )
        stored = await _under_budget(budget, self._credential_store.read, config_dir)
        if not _credential_complete(stored):
            raise AccountSwitchRefused(
                "source_credential_unavailable", unavailable, origin="seat"
            )
        identity, verified = await self._probe_verified(
            "seat", alias, budget=budget, role="seat", require=True
        )
        probed = await _under_budget(budget, self._credential_store.read, config_dir)
        if not _credential_complete(probed):
            raise AccountSwitchRefused(
                "source_credential_unavailable", unavailable, origin="seat"
            )
        # Correction 0aff0246 packet 2: ``probed`` pins the replacement,
        # but the probe verified the store BEFORE this read. The login
        # artifact the probe proved is snapshotted again AFTER it, so a
        # login to another account landing in between is refused here,
        # before any receipt or vault write.
        after_read = await _under_budget(
            budget, self._identity_evidence.snapshot, config_dir
        )
        after_uuid = (
            after_read.login.account_uuid
            if after_read is not None and after_read.login is not None
            else None
        )
        if after_uuid is None or _identity_fingerprint(after_uuid) != verified:
            raise AccountSwitchRefused(
                "source_account_changed",
                f"seat {alias!r}'s login artifact no longer names the account "
                "this operation's own probe verified, so the credential read "
                "after the probe cannot be proven to be that account's; "
                "nothing was retired or written. Retry once the seat's login "
                "is settled: `hermes-orchestrator account-switch "
                f"retire-preserved --alias {alias} --by <you> --reason <why>`",
                origin="seat",
            )
        account_key = identity.fingerprint()
        before = await _under_budget(
            budget, self._credential_store.read_preserved, account_key
        )
        try:
            receipt = await self._retire_stale_preserved(
                config_dir,
                alias,
                account_key,
                expected_version=_live_version(probed),
                budget=budget,
                switch_id=None,
                origin="seat",
                operator={
                    "by": by,
                    "reason": reason,
                    "account_uuid_fingerprint": verified,
                },
            )
        except RuntimeError as error:
            raise AccountSwitchRefused(
                "preserved_credential_conflict", str(error)
            ) from error
        except _CredentialWriteOutcomeUnknown as error:
            raise AccountSwitchRefused(
                "credential_write_outcome_unknown",
                f"the credential store {error.operation} outlived the shared "
                "deadline and may still land; the retirement receipt is "
                "journaled -- run retire-preserved again once it settles",
            ) from error
        after = await _under_budget(
            budget, self._credential_store.read_preserved, account_key
        )
        replaced = receipt is not None and after != before
        return PreservedRetirement(
            alias=alias,
            account_fingerprint=account_key,
            replaced=replaced,
            replay=not replaced,
            cause=None if receipt is None else str(receipt.payload.get("cause")),
            receipt_event_id=None if receipt is None else receipt.event_id,
        )

    async def audit_stores(
        self, kinds: Sequence[str] = ("canonical", "seat")
    ) -> list[StoreAudit]:
        """INFRA-388 B5 -- report every registered store's grant state,
        per store, with ZERO writes and zero deletes anywhere: ``unreadable``
        (nothing stored), ``grant_revoked`` (empty access+refresh tokens,
        or a complete store whose fresh probe reports it logged out),
        ``not_logged_in`` (an access-only store reporting logged out --
        its mirror source is what needs renewal), else ``ok``. The
        ``account_uuid_fingerprint`` reported is the login artifact's as
        found (labelled unverified) beside the alias's durable binding.

        INFRA-430 (lead decision, 2026-09-22): the same pass reports the
        store's ``pinned_channel_entry`` finding -- a ``harness-control``
        MCP entry frozen into that store's own ``.claude.json`` with
        another seat's session identity, which makes every session
        started under it host a sidecar the hub refuses. It is READ
        here, exactly like the login artifact, and never touched:
        Harness does not rewrite a live profile config, so this listing
        (with the profile probe's warning) is how the entry is found,
        and removing it is a hand step."""

        budget = _new_deadline(self._adoption_poll_deadline_seconds, self._monotonic)
        entries: list[tuple[str, str, Path]] = []
        for kind in kinds:
            store_kind_of(kind)
            if kind == "canonical":
                entries.extend(
                    ("canonical", account.alias, account.config_dir)
                    for account in self._accounts.accounts
                )
            else:
                entries.extend(
                    ("seat", profile.alias, profile.config_dir)
                    for profile in self._registry.profiles
                )
        report: list[StoreAudit] = []
        for kind, alias, config_dir in entries:
            binding = _latest_alias_binding(self._database, kind, alias)
            bound_uuid = (
                str(binding.payload.get("account_uuid_fingerprint") or "") or None
                if binding is not None
                else None
            )
            login = self._read_login_account(config_dir)
            pinned_entry = pinned_channel_entry_finding(config_dir)
            artifact_uuid = (
                _identity_fingerprint(login.account_uuid) if login is not None else None
            )
            stored = await _under_budget(
                budget, self._credential_store.read, config_dir
            )
            complete = _credential_complete(stored)
            expires = _expires_at_datetime(stored) if stored else None
            if stored is None:
                status = "unreadable"
            elif _revoked_shape(stored):
                status = "grant_revoked"
            else:
                # Correction b1781394 packet 3: the scrubbed probe env.
                env = self._probe_env(kind, alias)
                try:
                    resolved = await _under_budget(
                        budget, self._account_identity.resolve, env
                    )
                except AccountSwitchRefused:
                    resolved = None
                    status = "probe_unavailable"
                else:
                    if resolved is not None and not resolved.logged_in:
                        status = "grant_revoked" if complete else "not_logged_in"
                    elif resolved is None:
                        status = "identity_unavailable"
                    else:
                        status = "ok"
            report.append(
                StoreAudit(
                    kind=kind,
                    alias=alias,
                    status=status,
                    credential_complete=complete,
                    expires_at=expires.isoformat() if expires else None,
                    artifact_account_uuid_fingerprint=artifact_uuid,
                    bound_account_uuid_fingerprint=bound_uuid,
                    pinned_channel_entry=pinned_entry,
                )
            )
        # INFRA-406: name the stores that are logged in as one account
        # (equality of the artifact fingerprint only), WITHIN one store
        # kind -- a canonical store and a seat store are two directories
        # of the same alias, never two subscriptions. Correction
        # 3875c832 packet 3: this compared only stores whose kind is
        # ``canonical``, so with no config/accounts.yaml (every store
        # kind ``seat``) it answered [] for every alias and the detector
        # was dead in exactly the live configuration it is for.
        shared: dict[tuple[str, str], tuple[str, ...]] = {}
        for kind in dict.fromkeys(audit.kind for audit in report):
            for group in identity_groups(
                (audit.alias, audit.artifact_account_uuid_fingerprint)
                for audit in report
                if audit.kind == kind
            ):
                for alias in group:
                    shared[kind, alias] = tuple(
                        other for other in group if other != alias
                    )
        return [
            replace(audit, shares_identity_with=shared[audit.kind, audit.alias])
            if (audit.kind, audit.alias) in shared
            else audit
            for audit in report
        ]


@dataclass(frozen=True, slots=True)
class AliasVerification:
    """The non-secret result of :meth:`AccountSwitch.verify_alias`."""

    kind: str
    alias: str
    account_uuid_fingerprint: str
    credential_complete: bool
    replay: bool
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "kind": self.kind,
            "alias": self.alias,
            "account_uuid_fingerprint": self.account_uuid_fingerprint,
            "credential_complete": self.credential_complete,
            "replay": self.replay,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class PreservedRetirement:
    """The non-secret result of :meth:`AccountSwitch.retire_preserved`
    (INFRA-535 part B): fingerprints, a cause and an event id only."""

    alias: str
    account_fingerprint: str
    replaced: bool
    replay: bool
    cause: str | None
    receipt_event_id: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "alias": self.alias,
            "account_fingerprint": self.account_fingerprint,
            "replaced": self.replaced,
            "replay": self.replay,
            "cause": self.cause,
            "receipt_event_id": self.receipt_event_id,
        }


@dataclass(frozen=True, slots=True)
class StoreAudit:
    """One store's grant state from :meth:`AccountSwitch.audit_stores`
    (non-secret: fingerprints and an expiry only)."""

    kind: str
    alias: str
    status: str
    credential_complete: bool
    expires_at: str | None
    artifact_account_uuid_fingerprint: str | None
    bound_account_uuid_fingerprint: str | None
    shares_identity_with: tuple[str, ...] = ()
    #: INFRA-430: this store's ``.claude.json`` finding, or ``None`` --
    #: ``profiles.pinned_channel_entry_finding``, read-only, never a
    #: value the entry carried.
    pinned_channel_entry: dict[str, str] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "alias": self.alias,
            "status": self.status,
            "shares_identity_with": list(self.shares_identity_with),
            "credential_complete": self.credential_complete,
            "expires_at": self.expires_at,
            "artifact_account_uuid_fingerprint_unverified": (
                self.artifact_account_uuid_fingerprint
            ),
            "bound_account_uuid_fingerprint": self.bound_account_uuid_fingerprint,
            "pinned_channel_entry": self.pinned_channel_entry,
        }


def sleep_wait_for_cache(seconds: float) -> None:
    """Blocking wall-time wait, retained ONLY because ``cmux_surfaces.
    CmuxAdoptionBarrier.wait_for_cache`` still imports it (packet 4e):
    :class:`AccountSwitch` no longer calls any barrier wait -- its poll
    sleeps are ``await``ed through the per-attempt ``Deadline`` and its
    injectable async sleep, so the daemon event loop never blocks."""

    time.sleep(seconds)


# --------------------------------------------------------------------------
# Production entry point (security-critique fix, defect 5)
# --------------------------------------------------------------------------

#: Builds a ready-to-use :class:`AccountSwitch` from the parsed CLI
#: arguments. The default, :func:`_default_factory`, composes the real
#: production ports; a caller (a test, a future daemon composition)
#: passes its own to inject fakes -- it owns its OWN database/registry
#: lifecycle entirely, so ``main`` never opens or closes one on a
#: caller-supplied factory's behalf.
AccountSwitchFactory = Callable[[argparse.Namespace], "AccountSwitch"]


def _default_factory(args: argparse.Namespace) -> AccountSwitch:
    """Compose the real production :class:`AccountSwitch`.

    Loads settings and the profile registry exactly the way the rest of
    this codebase's CLI commands do -- ``config.load_settings`` plus
    ``profiles.ProfileRegistry.load(settings.repo_root / "config" /
    "profiles.yaml")``, the SAME public loaders and path
    ``cli._open_merge_flow`` and its siblings use (found by reading
    ``cli.py`` read-only; this module never imports it) -- and composes
    a ``CmuxCliAdapter`` the same way ``cli.py`` does (``settings.cmux.
    cli`` argv, ``runtime.cmux_password_source(keychain.Keychain())``).
    Every import here is deferred into this function body so this
    module's own top level stays a leaf (see the module docstring): none
    of ``config``, ``runtime``, ``keychain``, or ``cmux``/
    ``cmux_surfaces`` is ever imported unless a production
    :class:`AccountSwitch` is actually being built.
    """

    from hermes_orchestrator.cmux import CmuxCliAdapter
    from hermes_orchestrator.cmux_surfaces import CmuxAdoptionBarrier
    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.keychain import Keychain
    from hermes_orchestrator.lead_rotation import remove_cell_from_queue_in
    from hermes_orchestrator.runtime import cmux_password_source

    settings = load_settings(args.repo_root, args.state_dir)
    profile_path = settings.repo_root / "config" / "profiles.yaml"
    # INFRA-406: the seat directories as config/seats.yaml defines them,
    # so a switch writes exactly the directory a seat launches from.
    registry = load_launch_profiles(profile_path).registry
    # INFRA-388: the optional canonical account registry, proven disjoint
    # from the seat directories at load.
    accounts = AccountRegistry.load_optional(
        settings.repo_root / "config" / "accounts.yaml", seats=registry
    )
    database = Database.open(settings.state_dir / "state.db")
    base_env = dict(os.environ)
    cmux_port = CmuxCliAdapter(
        settings.cmux.cli,
        base_env=base_env,
        password_source=cmux_password_source(Keychain()),
    )
    return AccountSwitch(
        database,
        events=EventStore(database),
        registry=registry,
        credential_store=SecurityCommandCredentialStore(),
        barrier=CmuxAdoptionBarrier(cmux_port),
        account_identity=ClaudeAuthStatusIdentity(turn=ClaudePromptTurnIdentity()),
        rotation_queue=remove_cell_from_queue_in,
        usage_cache=ClaudeJsonUsageCache(),
        usage_read=ClaudeUsageRead(),
        session_transcripts=ClaudeSessionTranscripts(),
        base_env=base_env,
        accounts=accounts,
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m hermes_orchestrator.account_switch",
        description="INFRA-370: switch a Builder seat's Claude account in place.",
    )
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--state-dir", type=Path, default=None)
    subparsers = parser.add_subparsers(dest="command", required=True)

    begin = subparsers.add_parser(
        "begin", help="prove identity, fence, and begin a new switch"
    )
    begin.add_argument("--cell-id", required=True)
    begin.add_argument("--session-id", required=True)
    begin.add_argument("--worker-generation", type=int, required=True)
    begin.add_argument("--source-alias", required=True)
    begin.add_argument("--destination-alias", required=True)
    begin.add_argument(
        "--destination-kind",
        choices=("seat", "canonical"),
        default="seat",
        help="INFRA-388: which store family --destination-alias names",
    )

    verify = subparsers.add_parser(
        "verify-account",
        help="INFRA-388: bind (or prove) an alias's server-verified account UUID",
    )
    verify.add_argument("--kind", choices=("seat", "canonical"), required=True)
    verify.add_argument("--alias", required=True)
    verify.add_argument(
        "--reassign",
        action="store_true",
        help="rebind a canonical alias to a different account (needs --reason)",
    )
    verify.add_argument("--reason", default=None)
    verify.add_argument(
        "--share-with",
        default=None,
        help="INFRA-388: bind a canonical alias to an account another canonical "
        "alias already holds, as an explicit journaled sharing contract "
        "(needs --reason)",
    )
    verify.add_argument("--by", default="operator")

    audit = subparsers.add_parser(
        "audit-stores",
        help="INFRA-388: report every registered store's grant state, and "
        "(INFRA-430) any session-pinning control-channel MCP entry frozen into "
        "its .claude.json, which Harness reports but never removes (zero writes)",
    )
    audit.add_argument(
        "--kind", choices=("seat", "canonical"), action="append", default=None
    )

    resume = subparsers.add_parser(
        "resume", help="continue an in-flight switch from durable state"
    )
    resume.add_argument("--switch-id", required=True)

    refresh = subparsers.add_parser(
        "refresh-mirror", help="re-mirror an already-bound switch's token"
    )
    refresh.add_argument("--switch-id", required=True)

    abandon = subparsers.add_parser(
        "abandon", help="give up on a not-yet-adopted (or rolled-back) switch"
    )
    abandon.add_argument("--switch-id", required=True)
    abandon.add_argument("--by", required=True)
    abandon.add_argument("--reason", required=True)

    retire = subparsers.add_parser(
        "retire-preserved",
        help="INFRA-535: verify a seat's account and retire the stale preserved "
        "credential under its account key, replacing it with the seat's own "
        "complete credential (journaled receipt)",
    )
    retire.add_argument("--alias", required=True)
    retire.add_argument("--by", required=True)
    retire.add_argument("--reason", required=True)

    return parser


def _receipt(outcome: AccountSwitchOutcome) -> dict[str, Any]:
    """The non-secret fields of an outcome, and nothing else -- never a
    credential, never a raw account-identity value."""

    return {
        "ok": outcome.ok,
        "switch_id": outcome.switch_id,
        "phase": outcome.phase,
        "seat_alias": outcome.seat_alias,
        "destination_alias": outcome.destination_alias,
        "cell_id": outcome.cell_id,
        "replay": outcome.replay,
        "detail": outcome.detail,
    }


def main(
    argv: Sequence[str] | None = None,
    *,
    factory: AccountSwitchFactory | None = None,
) -> int:
    """The ``python -m hermes_orchestrator.account_switch`` entry point
    (security-critique fix, defect 5): ``begin``/``resume``/
    ``refresh-mirror``/``abandon`` subcommands over one composed
    :class:`AccountSwitch`. Prints ONE JSON receipt line -- never
    credential material or a raw account-identity value, only the
    already-redacted :class:`AccountSwitchOutcome` fields -- and exits
    ``1`` with the typed refusal reason on any :class:`AccountSwitchRefused`.
    ``factory`` lets a caller inject fakes (or a test database) in place
    of :func:`_default_factory`'s real production composition.

    Security re-critique (item 4): ``resume``/``refresh-mirror``/
    ``abandon`` raise a plain :class:`ValueError` (never
    :class:`AccountSwitchRefused`) for an unrecognized ``switch_id`` --
    caught here and mapped to the SAME typed JSON refusal receipt shape
    under reason ``unknown_switch``, exit ``1``, so an unknown id is
    reported exactly like any other refusal and never surfaces as a raw
    Python traceback (which could otherwise leak the exception's own
    repr of the CLI arguments)."""

    args = _build_arg_parser().parse_args(argv)
    build = factory or _default_factory
    # INFRA-406: the one stored-login configuration diagnostic. An
    # accounts.yaml that does not load would make the composition below
    # raise, so EVERY subcommand reports it here instead, as a receipt.
    config_finding = stored_login_config_finding(
        args.repo_root.expanduser().resolve(strict=False) / "config"
    )
    if (
        config_finding is not None
        and config_finding["finding"] == ACCOUNTS_CONFIG_INVALID
    ):
        print(json.dumps({"ok": False, "config_finding": config_finding}))
        return 1
    switch = build(args)

    try:
        if args.command == "begin":
            outcome = asyncio.run(
                switch.execute(
                    cell_id=args.cell_id,
                    session_id=args.session_id,
                    worker_generation=args.worker_generation,
                    source_alias=args.source_alias,
                    destination_alias=args.destination_alias,
                    destination_kind=args.destination_kind,
                )
            )
        elif args.command == "verify-account":
            if args.reassign and not args.reason:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "reason": "alias_reassigned",
                            "detail": "--reassign requires --reason",
                        }
                    )
                )
                return 1
            if args.share_with and not args.reason:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "reason": "canonical_uuid_already_bound",
                            "detail": "--share-with requires --reason",
                        }
                    )
                )
                return 1
            verification = asyncio.run(
                switch.verify_alias(
                    args.kind,
                    args.alias,
                    reassign_reason=args.reason if args.reassign else None,
                    by=args.by,
                    share_with=args.share_with,
                    share_reason=args.reason if args.share_with else None,
                )
            )
            print(json.dumps(verification.as_dict()))
            return 0
        elif args.command == "audit-stores":
            audits = asyncio.run(
                switch.audit_stores(tuple(args.kind or ("canonical", "seat")))
            )
            print(
                json.dumps(
                    {
                        "ok": True,
                        "stores": [a.as_dict() for a in audits],
                        "config_finding": config_finding,
                    }
                )
            )
            return 0
        elif args.command == "retire-preserved":
            retirement = asyncio.run(
                switch.retire_preserved(args.alias, by=args.by, reason=args.reason)
            )
            print(json.dumps(retirement.as_dict()))
            return 0
        elif args.command == "resume":
            outcome = asyncio.run(switch.resume(args.switch_id))
        elif args.command == "refresh-mirror":
            outcome = asyncio.run(switch.refresh_mirror(args.switch_id))
        elif args.command == "abandon":
            outcome = asyncio.run(
                switch.abandon(args.switch_id, by=args.by, reason=args.reason)
            )
        else:  # pragma: no cover - argparse ``required=True`` prevents this
            print(json.dumps({"ok": False, "reason": "unknown_command"}))
            return 1
    except AccountSwitchRefused as error:
        print(json.dumps({"ok": False, **error.as_payload()}))
        return 1
    except ValueError as error:
        # The one bare ValueError this module's own public methods
        # raise: "unknown account switch <id>" from resume/refresh_
        # mirror/abandon. Mapped to a typed receipt, never a traceback.
        print(
            json.dumps({"ok": False, "reason": "unknown_switch", "detail": str(error)})
        )
        return 1

    print(json.dumps(_receipt(outcome)))
    return 0


if __name__ == "__main__":
    import sys

    raise SystemExit(main(sys.argv[1:]))
