"""INFRA-388 (slice C): single-owner automatic renewal of access-only
seat mirrors, before the mirrored access token expires.

Background (``docs/infra-388-credential-renewal.md``): after an
``account_switch`` completes, the seat's own credential store carries an
ACCESS-ONLY mirror of the destination account's credential -- no refresh
grant -- so the running seat process cannot renew it natively. The
complete credential (refresh grant included) lives in the destination
profile's own store, and the native ``claude`` client refreshes a store
only when a process is running on it. A store no process runs on
therefore expires silently, and with it every seat mirroring it.

This module is the daemon-side owner that closes that gap, composed of
the EXISTING public surface only:

- selection reads the newest ``account_switch.bound`` per seat alias and
  keeps seats whose LIVE store is access-only (no ``refreshToken``) and
  whose access token expires within ``lead_seconds``. A seat holding a
  COMPLETE credential is never selected: its own process refreshes
  natively, and two refreshers on one grant is the refresh-token
  rotation hazard the issue names;
- one owner per SOURCE STORE (Sol correction 71a462c7 packet 4): the
  grant identity is the source store itself -- ``credential_grant:
  <kind>:<alias>:<config-dir fingerprint>`` -- never the historical
  account-fingerprint representation a ``bound`` row happens to carry,
  so a legacy ``account_fingerprint`` row and a newer
  ``account_uuid_fingerprint`` row for one source form ONE claim and
  provoke ONE trigger. A write-ahead ``credential_renewal.claimed`` is
  taken by a compare-and-set that reads the newest open claim inside the
  same ``BEGIN IMMEDIATE`` transaction and proceeds only when none is
  live (the ``lead_rotation._claim_attempt`` newest-owner/TTL-takeover
  idiom, copied exactly). A losing contender writes nothing and reports
  ``claim_held``;
- every external effect is FENCED by current ownership (packet 4):
  immediately before the native trigger and EACH ``refresh_mirror``,
  :meth:`CredentialRenewal._fence` re-asserts inside one ``BEGIN
  IMMEDIATE`` that this owner's ``claim_token`` is still the newest
  open ownership event and its lease is unexpired; when the lease has
  less time left than the effect's own bound (the trigger's subprocess
  timeout, the switch's adoption deadline for a mirror) the lease is
  renewed in the same transaction (``credential_renewal.renewed``, a
  new ``expires_at`` under the same token) -- an EXPIRED owner never
  renews, never invokes and never continues an effect: it reports
  ``claim_lost`` with zero writes;
- the trigger is a DURABLE, RECOVERABLE EFFECT STATE (Sol correction
  b1781394 packet 4): the fence transaction immediately before the
  invocation journals ``credential_renewal.trigger_intended`` (the
  expected source version and an ``invocation_deadline`` = now +
  trigger timeout + margin); the invocation fence
  (:meth:`CredentialRenewal._fence_invocation` -- ownership, lease,
  THIS intent still pending, and a full trigger run still fitting
  before its deadline) is the LAST statement before the subprocess
  runner is entered, so a paused owner that resumes after a takeover
  refuses ``claim_lost`` without invoking; after the run the source is
  re-read and the intent is SETTLED by its owner
  (``credential_renewal.trigger_landed`` when the version advanced,
  ``credential_renewal.trigger_abandoned`` otherwise). A takeover is
  REFUSED (``claim_held``, cause ``trigger_pending``) while an
  unsettled intent's deadline has not passed -- an invocation may
  still begin or land under it; after the deadline the successor
  settles it FIRST from the live source version (advanced -> landed
  on the predecessor's behalf and its own trigger skipped; unchanged
  -> abandoned and its own trigger proceeds), so one grant is
  refreshed exactly once across pauses, TTL expiry, takeover and
  restart;
- the intent is BOUND to the source exactly as validated (Sol
  correction 92bae938 packet 1): ``expected_source_grant_version``
  (``account_switch._grant_version`` -- access version, refresh-grant
  presence and digest), ``source_account_uuid_fingerprint`` (the
  passive login artifact) and ``source_binding_sequence`` (the durable
  ``account_alias.bound`` row). Correction e522c4c1 packet 1 closes the
  read-to-fence residual 92bae938 honestly documented but left open:
  immediately before the invocation fence the owner takes
  :meth:`CredentialRenewal._create_snapshot` -- a private, intent-scoped
  COPY of the source's complete credential and login artifact, real on
  disk -- and THIS COPY is the fresh re-read (there is no longer a
  separate "read the live source again" step for the fence to miss).
  The fence compares the snapshot's own grant version and artifact
  fingerprint, and the alias binding re-read on its own connection,
  with the intent inside its ``BEGIN IMMEDIATE``: any drift settles the
  intent ``trigger_abandoned`` (cause ``source_drift_before_trigger``,
  ``origin`` = ``alias_binding`` / ``credential`` / ``login_artifact``)
  in that same transaction, discards the snapshot, and refuses the
  typed ``source_identity_changed`` -- nothing is invoked, no store is
  written, no mirror is touched. A reassigned account whose re-login
  landed before the snapshot's own copy is therefore refused BEFORE the
  native turn can start; one landing AFTER the copy cannot affect the
  live source at all, because the native turn never runs against it --
  it runs against the snapshot only, and adopting the snapshot's
  rotation back into the live source is itself a separate, fenced
  compare-and-set (below) that refuses under exactly that drift;
- the invocation START is durable (packet 2 of the same correction):
  when the fence finds no drift it journals
  ``credential_renewal.trigger_started`` (claim token, intent id,
  ``invocation_epoch``, expected versions, ``started_at``,
  ``invocation_window_ends_at = started_at + trigger timeout +
  margin``) in the SAME ``BEGIN IMMEDIATE`` as its final checks, at
  most once per intent. A takeover of a STARTED intent is REFUSED
  (``claim_held``, cause ``trigger_started``) until that window has
  elapsed -- the intent deadline passing never proves an invocation
  that passed its final fence cannot still begin -- and the successor
  then settles it from the LIVE source before deciding anything:
  advanced -> ``trigger_landed`` on the predecessor's behalf (no second
  trigger; the seats mirror that version), unchanged ->
  ``trigger_abandoned`` (cause ``predecessor_start_abandoned``) and
  only then its own intent. A predecessor returning late from the
  external call finds itself superseded at the settlement CAS and
  writes nothing -- never a mirror. The runner HONOURS that window
  (second pass of the same packet): the trigger is handed the absolute
  deadline ``invocation_window_ends_at - margin`` (= ``started_at +
  trigger timeout``), reads the owner's clock immediately before
  spawning, refuses to spawn once it has passed (``claim_lost``: no
  settlement write by that owner) and otherwise kills its child by
  that deadline (``timeout = min(trigger timeout, deadline - now)``),
  so no predecessor child is alive once a successor's ``now <
  invocation_window_ends_at`` check flips -- the margin covers the
  kill latency;
- the source is VALIDATED PASSIVELY before any native invocation
  (packet 3 of the same correction): the current credential version
  and complete refresh capability are read from the live store, the
  login artifact (``.claude.json`` ``oauthAccount.accountUuid``) is
  read through the composed
  :class:`~hermes_orchestrator.account_switch.IdentityEvidencePort`,
  and both are compared with the durable ``account_alias.bound``
  binding (UUID fingerprint, ``config_dir_fingerprint``) and with what
  each seat's ``bound`` row recorded (``account_uuid_fingerprint``, or
  for a legacy row the ``account_fingerprint`` the binding pairs with
  that UUID). Any drift is the typed ``source_identity_changed``
  (unprovable: ``source_identity_unverified``; no refresh grant:
  ``source_credential_incomplete``), journaled, released, zero store
  writes and ZERO native invocations -- a reassigned account is never
  mutated before refusal. ``AccountSwitch.verify_alias`` (which runs
  its own paid, credential-refreshing turn) is never called here;
- then exactly ONE causally measured native refresh runs (the
  configured trigger, under the scrubbed environment): the artifact is
  snapshotted before and after that single turn and the SAME account
  is proven from the artifact the turn itself rewrote
  (``profileFetchedAt`` advanced, ``accountUuid`` unchanged --
  ``ProfileFetchedAtEvidence``) beside the new credential version --
  no second paid turn before mirroring. A rotation that landed but
  cannot be attributed to this turn is ``source_identity_unverified``
  (cause ``unproven_after_trigger``); a turn after which the artifact
  names another account is ``source_identity_changed`` (cause
  ``changed_after_trigger``) -- either way no seat receives the token;
- under the claim, the native refresh trigger (:class:`NativeRefreshTrigger`,
  injectable and BOUNDED: the production triggers compose
  :class:`~hermes_orchestrator.profiles.SupervisedJsonCommand` -- packet
  2 of correction e522c4c1, below) runs against the SNAPSHOT, the
  snapshot is re-read, and a new credential version with a later expiry
  is required -- else the typed ``grant_refresh_failed`` (or
  ``grant_revoked`` for an empty store / not-logged-in trigger) is
  journaled for THAT grant only, with zero writes to any store. A killed
  trigger (``ProbeTimedOut``) is ``grant_refresh_failed`` with cause
  ``probe_timed_out``: the claim is released in the same transaction and
  the next tick retries. A genuine rotation is then adopted back into
  the LIVE source only under its own fenced compare-and-set (packet
  1(e)): a fresh live-source read must still equal the pre-trigger
  expected version, or the rotation -- real on the snapshot -- is
  discarded (``trigger_effect_discarded``, digest only) and the intent
  abandoned (cause ``changed_after_trigger``) rather than written;
- the OS child the trigger spawns is supervised INDEPENDENTLY of this
  owner (correction e522c4c1 packet 2): ``SupervisedJsonCommand`` hands
  the command to a SEPARATE process, the
  :mod:`~hermes_orchestrator.native_supervisor` script run by file path
  (its own session; ONE durably recorded process group for the native
  child, written to ``spawn.json`` beside the snapshot before go; that
  group killed AT the absolute deadline by the supervisor and,
  independently, by its watchdog), so the child is bounded even across
  a pause between this owner's deadline check and the actual spawn, or
  this owner's own death right after asking for it. A successor proves
  the predecessor effect cannot begin or land BEFORE deciding anything
  of its own (:meth:`_recover_predecessor_effect`: kill the recorded
  process group and prove it dead, remove the snapshot's ``.owner``
  fence under the lock so even a very late resume refuses to spawn;
  the snapshot is discarded once the settlement has committed);
- every seat mirroring the grant is re-mirrored through the existing
  :meth:`AccountSwitch.refresh_mirror` (its own intent/receipt/reconcile
  handles a crash and an unknown write); a cell with an open switch is
  skipped with the typed ``switch_open``;
- ``credential_renewal.completed`` (per-seat outcomes, source version
  before/after) and ``credential_renewal.released`` commit in ONE
  transaction, under an ownership CAS (``claim_lost`` otherwise).

Restart mid-claim: the next owner takes the claim over once its TTL
expires AND any pending trigger intent's deadline has passed; it
settles that intent from the live source version, re-reads the source
and, seeing it already fresh, SKIPS the trigger, so a grant is
refreshed exactly once; ``refresh_mirror``'s own replay converges each
seat.

Login expiry is never a usage-limit signal: this module never reads or
writes ``profile_capacity_observations``; a not-logged-in trigger result
is ``grant_revoked``, never a capacity event.

INFRA-388 slice D (critique F1/F7 of slice C): a ``bound`` row carries
``destination_kind`` -- ``seat`` (the source is another seat's store,
resolved through :class:`~hermes_orchestrator.profiles.ProfileRegistry`)
or ``canonical`` (an enrolled account store, resolved through
:class:`~hermes_orchestrator.profiles.AccountRegistry`; the same alias
text may name DIFFERENT accounts in the two families, so the kind is
never dropped). A canonical source is never written with anything but
ITS OWN login (INFRA-406): the trigger runs on a private snapshot of the
source's grant, and the one write the source ever receives from this
runtime is :meth:`CredentialRenewal._finish_trigger`'s adoption of the
COMPLETE credential that same account's own native refresh produced --
only while the live store still holds exactly the grant that was copied
and its login artifact still names the account UUID the alias is bound
to. Never another identity, never an access-only mirror. No seat whose
directory the account registry classifies as canonical is ever handed to
``refresh_mirror`` (typed ``canonical_store_protected`` per seat, zero
writes). A SEAT-kind
source is triggered only when no live cell runs on it (a live seat's own
process refreshes natively, and two refreshers on one grant is the
rotation hazard): otherwise the grant is skipped ``source_seat_live``.
A verified manual seat login found by ``refresh_mirror``'s live-store
reconciliation surfaces as the per-seat ``seat_store_changed_by_login``
outcome -- recorded, never retried here, the claim released as usual.

The production trigger is selected by configuration (packet 5,
corrected against the LIVE evidence of 2026-09-19 20:32-20:36 UTC --
``docs/infra-388-credential-renewal.md``, "Verified behaviour"):
``refresh_trigger: prompt_turn`` (:class:`ClaudePromptTurnRefreshTrigger`,
the DEFAULT -- the only DEMONSTRATED native trigger: one bounded
``claude -p`` turn under the source directory rotated an expired access
token (+8h), kept the refresh grant and rewrote the login artifact),
``auth_status`` (:class:`ClaudeAuthStatusRefreshTrigger`, selectable but
demonstrated PASSIVE: it never refreshes anything), or ``none`` (never
invokes anything; the typed ``native_refresh_unavailable`` grant outcome,
claim released, zero store writes -- a natively-fresh source still
re-mirrors). The two invoking triggers run through the same
:class:`~hermes_orchestrator.profiles.JsonCommand` runner, and the SAME
re-read-and-compare verifier judges either.

SECURITY: no token value is ever journaled, logged, printed, or placed
in an exception. Payloads carry only 16-hex credential VERSION markers
(``account_switch._credential_version``), account fingerprints, ISO
expiry timestamps, aliases, switch ids, and fixed reason codes. A
trigger's free-form output and an exception's message are never
journaled -- only the exception class name.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import socket
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import psutil
import yaml

from hermes_orchestrator.account_switch import (
    DEFAULT_ADOPTION_POLL_DEADLINE_SECONDS,
    AccountSwitchOutcome,
    AccountSwitchRefused,
    ClaudeJsonUsageCache,
    CredentialStorePort,
    FilesystemLoginArtifactCopier,
    IdentityEvidencePort,
    IdentityUnverified,
    LoginArtifactCopier,
    LoginArtifactSnapshot,
    ProfileFetchedAtEvidence,
    _config_dir_fingerprint,
    _credential_complete,
    _expires_at_datetime,
    _grant_version,
    _identity_fingerprint,
    _latest_alias_binding,
    _live_version,
    discard_harness_scratch,
    open_switch_for_cell,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventRecord, EventStore
from hermes_orchestrator.profiles import (
    SNAPSHOT_OWNER_FILE,
    AccountRegistry,
    DeadlineEnforcementUnproven,
    InvocationDeadlinePassed,
    JsonCommand,
    PredecessorEnforcementUnproven,
    PredecessorEvidenceMalformed,
    PredecessorLockHeld,
    PredecessorStillAlive,
    ProbeTimedOut,
    ProfileRegistry,
    SnapshotFenced,
    SourceDriftAtLaunch,
    SubprocessJsonCommand,
    SupervisedJsonCommand,
    recover_predecessor_launch,
    store_kind_of,
)
from hermes_orchestrator.provider_routes import MAX_ROUTE_SCRUBBED_KEYS
from hermes_orchestrator.reviewer_seats import reviewer_seat_cell_id

__all__ = [
    "AGGREGATE_TYPE",
    "CANONICAL_STORE_PROTECTED",
    "CLAIM_LOST",
    "DEFAULT_CLAIM_TTL_SECONDS",
    "DEFAULT_EFFECT_BUDGET_SECONDS",
    "DEFAULT_REFRESH_TRIGGER",
    "DEFAULT_RENEWAL_LEAD_SECONDS",
    "DEFAULT_TRIGGER_INTENT_MARGIN_SECONDS",
    "DEFAULT_TRIGGER_TIMEOUT_SECONDS",
    "NATIVE_REFRESH_UNAVAILABLE",
    "PREDECESSOR_ENFORCEMENT_UNPROVEN",
    "PREDECESSOR_LAUNCH_UNPROVEN",
    "PREDECESSOR_LOCK_HELD",
    "PREDECESSOR_RECOVERY_FAILED",
    "PREDECESSOR_STILL_ALIVE",
    "REFRESH_TRIGGER_AUTH_STATUS",
    "REFRESH_TRIGGER_CHOICES",
    "REFRESH_TRIGGER_NONE",
    "REFRESH_TRIGGER_PROMPT_TURN",
    "SOURCE_CREDENTIAL_INCOMPLETE",
    "SOURCE_DRIFT_BEFORE_TRIGGER",
    "SOURCE_IDENTITY_CHANGED",
    "SOURCE_IDENTITY_UNVERIFIED",
    "SOURCE_SEAT_LIVE",
    "TRIGGER_PENDING",
    "TRIGGER_STARTED",
    "ClaudeAuthStatusRefreshTrigger",
    "ClaudePromptTurnRefreshTrigger",
    "CredentialRenewal",
    "GrantOutcome",
    "InvocationDeadlinePassed",
    "MirrorRefresher",
    "NativeRefreshTrigger",
    "NoRefreshTrigger",
    "RenewalReport",
    "SeatOutcome",
    "TriggerResult",
    "build_credential_renewal",
    "build_refresh_trigger",
    "load_refresh_trigger_choice",
]

#: Renew a mirror whose access token expires within this many seconds.
#: Access tokens live ~8h; the bind-time ``token_expiring_soon`` floor
#: is 2h, so 3h keeps a renewed mirror comfortably above it.
DEFAULT_RENEWAL_LEAD_SECONDS = 3 * 3600

#: A ``credential_renewal.claimed`` older than this (by its own journaled
#: ``expires_at``) is taken over by the next contender. One renewal is a
#: handful of bounded subprocess calls, so ten minutes is generous.
DEFAULT_CLAIM_TTL_SECONDS = 600

#: Packet 6: the native trigger subprocess is killed after this many
#: seconds (``SubprocessJsonCommand(timeout_seconds=...)``). One
#: ``claude auth status`` is seconds; one ``claude -p`` turn under a
#: minute. Well below the claim TTL, which the constructor enforces.
DEFAULT_TRIGGER_TIMEOUT_SECONDS = 120.0

#: Correction b1781394 packet 4: a journaled trigger intent's
#: ``invocation_deadline`` is ``now + trigger timeout + this margin``.
#: The margin bounds the scheduling gap tolerated between the intent's
#: fence transaction and the invocation fence that is the last
#: statement before the subprocess (milliseconds in practice); a
#: successor may take the grant over only once the deadline has passed,
#: after which no invocation begun under the intent can still land.
#:
#: Correction 92bae938 (packet 2, second pass): the same margin is the
#: tail of the durable invocation window -- ``invocation_window_ends_at
#: = started_at + trigger timeout + margin`` -- and the native call must
#: have RETURNED by ``invocation_window_ends_at - margin`` (the absolute
#: ``deadline`` the runner is handed): a child still running at that
#: deadline is killed there (``subprocess.run(timeout=...)`` ->
#: ``ProbeTimedOut``). The margin therefore has to cover, and does by
#: orders of magnitude, (a) the hop between the runner reading the
#: clock and ``execve`` and (b) the kill latency -- ``SIGKILL`` plus the
#: ``wait`` ``subprocess.run`` performs before raising, sub-second in
#: practice -- so that no child of a predecessor can be alive once a
#: successor's ``now < invocation_window_ends_at`` check flips.
DEFAULT_TRIGGER_INTENT_MARGIN_SECONDS = 30.0

#: Packet 4: the bound of every OTHER external effect this owner runs --
#: one ``refresh_mirror`` (the switch's adoption deadline). The lease is
#: renewed before an effect whenever less than this remains on it.
DEFAULT_EFFECT_BUDGET_SECONDS = DEFAULT_ADOPTION_POLL_DEADLINE_SECONDS

#: Packet 5: the production trigger choices (``config/credential_renewal.yaml``
#: ``refresh_trigger:``). Corrected against the live evidence of
#: 2026-09-19 (``docs/infra-388-credential-renewal.md``, "Verified
#: behaviour"): ``prompt_turn`` is the only DEMONSTRATED native trigger
#: and is therefore the default; ``auth_status`` remains selectable but
#: is demonstrated PASSIVE (never refreshes); ``none`` never invokes
#: anything.
REFRESH_TRIGGER_AUTH_STATUS = "auth_status"
REFRESH_TRIGGER_PROMPT_TURN = "prompt_turn"
REFRESH_TRIGGER_NONE = "none"
REFRESH_TRIGGER_CHOICES = (
    REFRESH_TRIGGER_PROMPT_TURN,
    REFRESH_TRIGGER_AUTH_STATUS,
    REFRESH_TRIGGER_NONE,
)
DEFAULT_REFRESH_TRIGGER = REFRESH_TRIGGER_PROMPT_TURN

#: The one aggregate type this module journals under. Aggregate ids are
#: ``credential_grant:<kind>:<alias>:<source config-dir fingerprint>``
#: (packet 4: the SOURCE STORE identity, never an account fingerprint).
AGGREGATE_TYPE = "credential_renewal"

_CLAIMED = "credential_renewal.claimed"
_TAKEOVER = "credential_renewal.takeover"
_RENEWED = "credential_renewal.renewed"
_RELEASED = "credential_renewal.released"
_COMPLETED = "credential_renewal.completed"
#: Correction b1781394 packet 4: the durable trigger effect state --
#: ``intended`` (journaled in the fence transaction immediately before
#: the invocation) is settled by exactly one ``landed`` or ``abandoned``
#: row naming its ``intent_event_id`` (by its owner after the run, or by
#: a successor after the intent's deadline).
_TRIGGER_INTENDED = "credential_renewal.trigger_intended"
#: Correction 92bae938 packet 2: the durable invocation START -- written
#: by the invocation fence in the same ``BEGIN IMMEDIATE`` as its final
#: checks, at most once per intent (``intent_event_id``); it carries the
#: ``invocation_window_ends_at`` a takeover must wait for.
_TRIGGER_STARTED = "credential_renewal.trigger_started"
_TRIGGER_LANDED = "credential_renewal.trigger_landed"
_TRIGGER_ABANDONED = "credential_renewal.trigger_abandoned"
_TRIGGER_SETTLED_TYPES = (_TRIGGER_LANDED, _TRIGGER_ABANDONED)
#: Correction e522c4c1 packet 1(e): a snapshot DID rotate (a real,
#: provider-side effect) but the live source changed underneath it
#: between the snapshot's own copy and the adoption compare-and-set, so
#: it is discarded rather than adopted -- journaled by digest only so
#: that rotation stays explainable. Never itself a settlement type
#: (the intent is separately settled ``trigger_abandoned`` alongside
#: this, cause ``changed_after_trigger``).
_TRIGGER_EFFECT_DISCARDED = "credential_renewal.trigger_effect_discarded"
#: Sol correction c7fe139d packet 2(iii): a best-effort, never-gating
#: diagnostic naming exactly which durable launch record(s)
#: (``launch.json``/``supervisor.json``/``spawn.json``) a successor's
#: recovery pass found malformed (existed, but failed to parse or
#: validate) -- journaled whether that recovery pass went on to
#: converge (nothing named by any remaining evidence was still alive)
#: or refused (:data:`PREDECESSOR_EVIDENCE_MALFORMED`).
_PREDECESSOR_EVIDENCE_MALFORMED_DIAGNOSED = (
    "credential_renewal.predecessor_evidence_malformed_diagnosed"
)
#: Every event that names the CURRENT owner and its lease; a ``renewed``
#: row carries the same ``claim_token`` with a later ``expires_at``.
_OWNERSHIP_EVENT_TYPES = (_CLAIMED, _TAKEOVER, _RENEWED)
_OWNERSHIP_PLACEHOLDERS = ",".join("?" for _ in _OWNERSHIP_EVENT_TYPES)

#: Typed grant refusals journaled (as ``credential_renewal.<reason>``)
#: for the ONE grant they concern, each released in the same transaction.
GRANT_REVOKED = "grant_revoked"
GRANT_REFRESH_FAILED = "grant_refresh_failed"
SOURCE_STORE_UNAVAILABLE = "source_store_unavailable"
#: INFRA-388 slice D (critique F7): a SEAT-kind source that a live cell
#: runs on is never triggered -- its own process refreshes natively.
SOURCE_SEAT_LIVE = "source_seat_live"
#: Packet 3: the source store's verified account is not the one the
#: mirrors were bound to (or its alias binding no longer names this
#: store) -- nothing is triggered, nothing is mirrored.
SOURCE_IDENTITY_CHANGED = "source_identity_changed"
#: Packet 3: the source's identity could not be PROVEN (an unbound
#: alias, no login artifact, a binding without a UUID, or a rotation the
#: one trigger turn cannot be shown to have caused) -- fail closed, zero
#: writes.
SOURCE_IDENTITY_UNVERIFIED = "source_identity_unverified"
#: Packet 3: the source holds no refresh grant, so nothing native could
#: renew it -- the trigger is never invoked on an access-only store.
SOURCE_CREDENTIAL_INCOMPLETE = "source_credential_incomplete"
#: Correction 92bae938 packet 1: the ``cause`` of a ``source_identity_changed``
#: refusal decided AT THE INVOCATION FENCE -- the fresh passive re-read
#: of the source no longer matches what the intent was bound to. The
#: refusal (and the ``trigger_abandoned`` row settling the intent) names
#: the first drifted ``origin`` in this fixed order.
SOURCE_DRIFT_BEFORE_TRIGGER = "source_drift_before_trigger"
DRIFT_ORIGIN_ALIAS_BINDING = "alias_binding"
DRIFT_ORIGIN_CREDENTIAL = "credential"
DRIFT_ORIGIN_LOGIN_ARTIFACT = "login_artifact"
#: Packet 5 (live evidence 2026-09-19): ``refresh_trigger: none`` -- the
#: operator has configured no native trigger at all. Recognized BEFORE
#: any effect (packet 4) so nothing is invoked, nothing is proven, the
#: claim is released and zero stores are written; a natively-fresh
#: source (its own live process, or a prior owner's renewal) still
#: re-mirrors through the unrelated "already fresh" path below.
NATIVE_REFRESH_UNAVAILABLE = "native_refresh_unavailable"

#: Ownership outcomes (never journaled by the loser: it is not the owner).
CLAIM_HELD = "claim_held"
CLAIM_LOST = "claim_lost"
#: Packet 4 (b1781394): the ``claim_held`` cause while a journaled trigger
#: intent is unsettled and its invocation deadline has not passed -- an
#: invocation may still begin or land under it, so nobody takes over.
TRIGGER_PENDING = "trigger_pending"
#: Correction 92bae938 packet 2: the ``claim_held`` cause while a
#: journaled intent has a ``trigger_started`` row whose
#: ``invocation_window_ends_at`` has not passed -- the predecessor passed
#: its final fence and may still be inside (or about to enter) the
#: external call, so nobody takes over.
TRIGGER_STARTED = "trigger_started"
#: Sol correction 7d27115f packet 2: a successor found NO launch
#: evidence at all (no ``launch.json``/``supervisor.json``/``spawn.json``)
#: for a pending intent's ``trigger_started`` row, and the journaled
#: owner (from that row's own ``owner`` field, the only evidence left)
#: cannot be shown dead -- fail closed: the grant is skipped THIS tick,
#: the claim released, the intent left unsettled for the next successor
#: to re-check. Never "no record means no effect".
PREDECESSOR_LAUNCH_UNPROVEN = "predecessor_launch_unproven"
#: Sol correction 7d27115f, post-submission fix (CRITICAL 2): the
#: bounded lock wait inside ``profiles.recover_predecessor_launch``
#: (an initial ``LOCK_NB`` poll, a verified kill of whatever
#: ``supervisor.json`` names as the holder, then one short retry poll)
#: was exhausted and ``.owner.lock`` is still held by something this
#: successor could not dislodge -- the SAME fail-closed treatment as
#: ``PREDECESSOR_LAUNCH_UNPROVEN``: the grant is skipped THIS tick, the
#: claim released, the intent left unsettled for the next successor to
#: re-check. Never an unbounded wait, and never journaled as "landed"
#: or "abandoned" on a lock this successor never actually held.
PREDECESSOR_LOCK_HELD = "predecessor_lock_held"
#: Sol correction c7fe139d packet 2(iii): at least one of a pending
#: STARTED intent's durable launch records existed but failed to parse
#: or validate -- a fundamentally different case from "no record at
#: all" (:data:`PREDECESSOR_LAUNCH_UNPROVEN`): missing evidence is
#: honestly ambiguous about whether a predecessor ever reached the
#: launcher, but a MALFORMED one is proof that it did, corrupted in a
#: way this successor cannot trust. ``profiles.
#: recover_predecessor_launch`` kills every pgid it CAN parse (from the
#: other, valid records, and from ``.owner.lock``'s own single-line pgid
#: content) before raising this; the owner-fence marker is RETAINED
#: (never removed) on this refusal -- fail closed exactly like an
#: unparseable deadline elsewhere in this module, never "malformed
#: means gone".
PREDECESSOR_EVIDENCE_MALFORMED = "predecessor_evidence_malformed"
#: Correction 0f0fd0fc, second pass (critique C3): something a
#: WELL-FORMED launch record names -- the supervisor, the ONE recorded
#: spawn group, the watchdog -- survived ``profiles.
#: recover_predecessor_launch``'s verified kill and bounded wait. A
#: successor is never authorized while a predecessor process that could
#: still produce the effect may be alive: the grant is skipped THIS
#: tick, the claim released, the intent left unsettled, the owner-fence
#: marker and every record RETAINED for the next pass.
PREDECESSOR_STILL_ALIVE = "predecessor_still_alive"
#: Critique C3: the durable ``unenforced.json`` marker says the
#: predecessor's deadline may NOT have been enforced, and recovery has
#: no usable identity to prove the spawned group dead from (or its
#: recorded deadline has not passed). Stays refused -- pass after pass,
#: marker and evidence retained -- until the proof can be produced or an
#: operator resolves it (``docs/infra-388-credential-renewal.md``).
PREDECESSOR_ENFORCEMENT_UNPROVEN = "predecessor_enforcement_unproven"
#: Critique minor: the recovery pass itself failed (an ``OSError`` or a
#: ``psutil`` error reading or signalling what the records name).
#: Formerly swallowed by a bare ``except Exception: pass`` that then
#: fell through to the owner-pid fallback and the snapshot discard; now
#: a typed, fail-closed refusal naming the error class -- nothing
#: discarded, nothing settled.
PREDECESSOR_RECOVERY_FAILED = "predecessor_recovery_failed"

#: Per-seat outcomes that are this module's own (every other value is an
#: ``AccountSwitchRefused.reason`` or ``AccountSwitchOutcome.phase``).
SWITCH_OPEN = "switch_open"
UNKNOWN_SWITCH = "unknown_switch"
PLANNED = "planned"
#: INFRA-388: a seat whose directory the account registry classifies as
#: canonical is never written (this module's own guard, before
#: ``refresh_mirror`` and its identical guard are ever reached).
CANONICAL_STORE_PROTECTED = "canonical_store_protected"

#: ``project_cells.state`` values under which a seat is LIVE -- the same
#: set ``account_switch._SWITCHABLE_CELL_STATES`` names a running seat by.
_LIVE_CELL_STATES = ("active", "handoff_required")

# --------------------------------------------------------------------------
# Ports
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TriggerResult:
    """The redacted result of one native refresh trigger run.

    ``logged_in`` is ``False`` when the native client reported the grant
    as not logged in (-> ``grant_revoked``), ``True`` when it reported a
    live login, ``None`` when it said nothing either way. ``detail`` is
    the trigger's own short description -- reported to the caller, NEVER
    journaled (it may echo native output)."""

    invoked: bool
    logged_in: bool | None
    detail: str = ""


#: Correction e522c4c1 packet 2: :class:`InvocationDeadlinePassed` is
#: now DEFINED in :mod:`hermes_orchestrator.profiles` (imported above)
#: and merely re-exported here, so it is the SAME exception whether the
#: deadline was enforced by the in-process check below
#: (:meth:`_JsonCommandTrigger._run_bounded`) or reported back by
#: :class:`~hermes_orchestrator.profiles.SupervisedJsonCommand` after
#: the native supervisor killed a child at the caller's absolute
#: deadline (packet 2's independent, cross-process enforcement).


class NativeRefreshTrigger(Protocol):
    """Runs the native supported path that makes the ``claude`` client
    refresh the credential stored for ``config_dir`` in place. Must
    never return or log a token value, and MUST be bounded well below
    the renewal claim TTL (packet 4/6): the owner fences the call on a
    lease with at least ``trigger_timeout_seconds`` left.

    Correction 92bae938 (the durable invocation window): ``deadline`` is
    the absolute instant by which the native call must have RETURNED --
    the owner's journaled ``invocation_window_ends_at`` minus its margin.
    An implementation reads the clock it shares with the owner
    immediately before spawning: at or past ``deadline`` it raises
    :class:`InvocationDeadlinePassed` without spawning; otherwise it
    runs bounded by ``min(its own timeout, deadline - now)`` and kills
    the child on expiry (:class:`~hermes_orchestrator.profiles.ProbeTimedOut`),
    so no child can outlive the window a successor waits for.

    Sol correction 7d27115f packet 1: ``source_config_dir``,
    ``expect_grant_version`` and ``expect_account_fingerprint`` -- when
    given -- are the LIVE source directory and the intent-bound identity
    digests a :class:`~hermes_orchestrator.profiles.SupervisedJsonCommand`-
    backed implementation hands through to the native supervisor so it
    can re-read the LIVE source's identity immediately before go
    and refuse (:class:`~hermes_orchestrator.profiles.SourceDriftAtLaunch`)
    on a mismatch. An implementation that composes a plain
    :class:`~hermes_orchestrator.profiles.JsonCommand` (no
    ``run_json_until``) simply has no such check to make and ignores
    them; the caller's own in-process re-check (:meth:`CredentialRenewal.
    _invoke_trigger`) is the fence for that case."""

    def refresh(
        self,
        config_dir: Path,
        *,
        deadline: datetime,
        source_config_dir: Path | None = None,
        expect_grant_version: str | None = None,
        expect_account_fingerprint: str | None = None,
    ) -> TriggerResult: ...


class MirrorRefresher(Protocol):
    """The one :class:`~hermes_orchestrator.account_switch.AccountSwitch`
    WRITE method this module composes."""

    def refresh_mirror(self, switch_id: str) -> Awaitable[AccountSwitchOutcome]: ...


class _JsonCommandTrigger:
    """Shared base of the production triggers: one bounded
    :class:`~hermes_orchestrator.profiles.JsonCommand` run under
    ``CLAUDE_CONFIG_DIR=<config_dir>``, with every non-subscription
    provider key AND every existing ``CLAUDE*`` variable scrubbed from
    the environment first.

    The env rule is the live evidence of 2026-09-19
    (``docs/infra-388-credential-renewal.md``, "Verified behaviour"):
    the seat's login SHELL defines a ``claude`` FUNCTION that rewrites
    ``CLAUDE_CONFIG_DIR`` by ``$PWD``, so a probe/trigger must exec the
    real binary directly (PATH-resolved is acceptable; never through a
    login shell) with the caller's OWN environment minus every
    ``CLAUDE*`` key (``CLAUDE_CONFIG_DIR`` itself, ``CLAUDECODE``,
    ``CLAUDE_CODE_*``, ``CLAUDE_PID``, ``CLAUDE_EFFORT``, ...) plus the
    existing route-scrub keys, then exactly one ``CLAUDE_CONFIG_DIR``
    set to the source directory -- NEVER ``env -i``: under a fully
    emptied environment the Keychain is unreadable and the native
    client reports not-logged-in even for a fresh store."""

    def __init__(
        self,
        command: JsonCommand | None = None,
        *,
        base_env: Mapping[str, str] | None = None,
        executable: str = "claude",
        timeout_seconds: float = DEFAULT_TRIGGER_TIMEOUT_SECONDS,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("trigger timeout must be positive")
        # Correction e522c4c1 packet 2: the production default is now
        # ``SupervisedJsonCommand`` -- the OS child is spawned by the
        # independent ``native_supervisor`` process, never a plain
        # grandchild of this one, so it obeys the durable invocation
        # window even across a pause or the death of this process.
        self._command = (
            command
            if command is not None
            else SupervisedJsonCommand(timeout_seconds=timeout_seconds)
        )
        self._timeout_seconds = float(timeout_seconds)
        self._base_env = dict(base_env) if base_env is not None else dict(os.environ)
        self._executable = executable
        # Correction 92bae938: the clock the owner injects (the SAME
        # clock its durable window was journaled from), read immediately
        # before the spawn to honour the absolute ``deadline``.
        self._now = now or (lambda: datetime.now(UTC))

    @property
    def timeout_seconds(self) -> float:
        return self._timeout_seconds

    def _run_bounded(
        self,
        command: list[str],
        config_dir: Path,
        deadline: datetime,
        *,
        source_config_dir: Path | None = None,
        expect_grant_version: str | None = None,
        expect_account_fingerprint: str | None = None,
    ) -> dict[str, object]:
        """The LAST statement before the subprocess: read the shared
        clock; at or past ``deadline`` raise
        :class:`InvocationDeadlinePassed` (nothing spawned); otherwise
        run bounded by ``min(timeout_seconds, deadline - now)`` so the
        child is killed by ``deadline`` at the latest.

        Correction e522c4c1 packet 2: when the composed command exposes
        ``run_json_until`` (:class:`~hermes_orchestrator.profiles.
        SupervisedJsonCommand`), the ABSOLUTE ``deadline`` object is
        handed straight through -- never recomputed as a relative
        ``timeout_seconds`` from a second, possibly-much-later clock
        read, which would silently reopen the pause window this
        correction closes. Sol correction 7d27115f packet 1: the same
        call also carries ``source_config_dir``/``expect_grant_version``/
        ``expect_account_fingerprint`` through, when given, so that
        implementation can re-check the LIVE source's identity
        immediately before it spawns anything. A plain :class:`JsonCommand`
        (every existing fake, and :class:`~hermes_orchestrator.profiles.
        SubprocessJsonCommand`) keeps the previous relative-timeout call
        (with no such check to make) so no unrelated caller of either
        class is affected."""

        now = self._now()
        if now >= deadline:
            raise InvocationDeadlinePassed()
        run_until = getattr(self._command, "run_json_until", None)
        if run_until is not None:
            return run_until(
                command,
                self._environment(config_dir),
                deadline=deadline,
                source_config_dir=source_config_dir,
                expect_grant_version=expect_grant_version,
                expect_account_fingerprint=expect_account_fingerprint,
            )
        remaining = (deadline - now).total_seconds()
        return self._command.run_json(
            command,
            self._environment(config_dir),
            timeout_seconds=min(self._timeout_seconds, remaining),
        )

    def _environment(self, config_dir: Path) -> dict[str, str]:
        environment = {
            key: value
            for key, value in self._base_env.items()
            if key not in MAX_ROUTE_SCRUBBED_KEYS and not key.startswith("CLAUDE")
        }
        environment["CLAUDE_CONFIG_DIR"] = str(config_dir)
        return environment


class ClaudeAuthStatusRefreshTrigger(_JsonCommandTrigger):
    """A selectable, but demonstrated PASSIVE, :class:`NativeRefreshTrigger`:
    runs ``claude auth status --json`` under
    ``CLAUDE_CONFIG_DIR=<config_dir>`` through the existing
    :class:`~hermes_orchestrator.profiles.JsonCommand` subprocess idiom
    and reports only its ``loggedIn`` flag.

    Verified live 2026-09-19 (``docs/infra-388-credential-renewal.md``,
    "Verified behaviour"): under the correct environment (the seat's own
    environment with every ``CLAUDE*`` key scrubbed, never ``env -i``),
    ``claude auth status --json`` NEVER refreshes the credential and
    NEVER rewrites the login artifact -- it is a pure read of the
    store's current state, expired access token and all. It is kept
    selectable (``refresh_trigger: auth_status``) only because it is a
    valid, harmless composition choice for a deployment that wants no
    native invocation with side effects; it can only ever produce the
    typed ``grant_refresh_failed`` here, since the SAME re-read-and-
    compare verifier :class:`CredentialRenewal` runs after every trigger
    never observes a new credential version from it.

    Every value the command prints stays inside :meth:`refresh`: only
    ``loggedIn`` is read, and a failing subprocess surfaces as its
    exception CLASS (the caller journals the class name only). Packet 6:
    the subprocess is killed after ``timeout_seconds``
    (:class:`~hermes_orchestrator.profiles.ProbeTimedOut`).
    """

    def refresh(
        self,
        config_dir: Path,
        *,
        deadline: datetime,
        source_config_dir: Path | None = None,
        expect_grant_version: str | None = None,
        expect_account_fingerprint: str | None = None,
    ) -> TriggerResult:
        result = self._run_bounded(
            [self._executable, "auth", "status", "--json"],
            config_dir,
            deadline,
            source_config_dir=source_config_dir,
            expect_grant_version=expect_grant_version,
            expect_account_fingerprint=expect_account_fingerprint,
        )
        logged_in = result.get("loggedIn")
        return TriggerResult(
            invoked=True,
            logged_in=logged_in if isinstance(logged_in, bool) else None,
            detail="claude auth status --json (passive: does not refresh)",
        )


#: The one-line prompt of the ``prompt_turn`` trigger: no tool use, one
#: turn, a fixed reply -- the request itself is what makes the native
#: client refresh a near-expiry credential before sending it.
_PROMPT_TURN_TEXT = "Reply with exactly RENEWAL_OK and nothing else."


class ClaudePromptTurnRefreshTrigger(_JsonCommandTrigger):
    """The DEFAULT production :class:`NativeRefreshTrigger` (packet 5,
    ``refresh_trigger: prompt_turn``): one bounded ``claude -p`` turn
    under ``CLAUDE_CONFIG_DIR=<config_dir>`` -- the same idiom the
    ``provider-probe --fable-capacity`` bounded inference uses (one
    turn, no session persistence, JSON output through the same
    :class:`~hermes_orchestrator.profiles.JsonCommand` runner).

    DEMONSTRATED live 2026-09-19 (``docs/infra-388-credential-renewal.md``,
    "Verified behaviour"): under the correct environment, this exact
    invocation rotated an EXPIRED access token (a new version, +8h
    expiry), kept the refresh grant, and rewrote the login artifact
    (``profileFetchedAt`` advanced -- the turn re-fetched the server
    profile). This is the ONLY native trigger this module has
    demonstrated to refresh a store no process is running on, which is
    why it is the default. A real request forces the native client
    through its own token refresh path before it is sent. Only the
    structured ``is_error`` flag is read; the turn's text never leaves
    :meth:`refresh`."""

    def __init__(
        self,
        command: JsonCommand | None = None,
        *,
        base_env: Mapping[str, str] | None = None,
        executable: str = "claude",
        timeout_seconds: float = DEFAULT_TRIGGER_TIMEOUT_SECONDS,
        model: str = "haiku",
        now: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__(
            command,
            base_env=base_env,
            executable=executable,
            timeout_seconds=timeout_seconds,
            now=now,
        )
        self._model = model

    def command_line(self) -> list[str]:
        return [
            self._executable,
            "-p",
            _PROMPT_TURN_TEXT,
            "--model",
            self._model,
            "--max-turns",
            "1",
            "--output-format",
            "json",
            "--no-session-persistence",
        ]

    def refresh(
        self,
        config_dir: Path,
        *,
        deadline: datetime,
        source_config_dir: Path | None = None,
        expect_grant_version: str | None = None,
        expect_account_fingerprint: str | None = None,
    ) -> TriggerResult:
        result = self._run_bounded(
            self.command_line(),
            config_dir,
            deadline,
            source_config_dir=source_config_dir,
            expect_grant_version=expect_grant_version,
            expect_account_fingerprint=expect_account_fingerprint,
        )
        is_error = result.get("is_error")
        return TriggerResult(
            invoked=True,
            # A prompt turn says nothing structured about the login; the
            # owner's re-read of the store decides. An explicit error
            # is reported in ``detail`` only (never journaled).
            logged_in=None,
            detail=(
                "claude -p one-turn (prompt_turn trigger)"
                + (" reported is_error" if is_error is True else "")
            ),
        )


class NoRefreshTrigger:
    """The ``refresh_trigger: none`` composition: a
    :class:`NativeRefreshTrigger` that must never be invoked.
    :class:`CredentialRenewal` recognizes this sentinel BEFORE any
    effect is attempted (packet 4 -- an effect is fenced under the
    claim) and refuses the typed ``native_refresh_unavailable``
    (claim released, zero store writes) without ever calling
    :meth:`refresh`; a natively-fresh source (a seat's own live
    process, or a prior owner's renewal) still re-mirrors, since that
    path never reaches a trigger at all.

    Exists for a deployment that must never spend the one bounded
    model turn ``prompt_turn`` costs per renewal (live evidence
    2026-09-19, ``docs/infra-388-credential-renewal.md``): with
    ``none`` configured, a mirror whose source has no live process on
    it simply expires, typed and journaled, rather than renewed."""

    def refresh(  # pragma: no cover
        self,
        config_dir: Path,
        *,
        deadline: datetime,
        source_config_dir: Path | None = None,
        expect_grant_version: str | None = None,
        expect_account_fingerprint: str | None = None,
    ) -> TriggerResult:
        raise AssertionError(
            "NoRefreshTrigger.refresh must never be invoked -- "
            "CredentialRenewal recognizes refresh_trigger: none before "
            "any effect and refuses native_refresh_unavailable instead"
        )


def build_refresh_trigger(
    choice: str,
    *,
    command: JsonCommand | None = None,
    base_env: Mapping[str, str] | None = None,
    executable: str = "claude",
    timeout_seconds: float = DEFAULT_TRIGGER_TIMEOUT_SECONDS,
    now: Callable[[], datetime] | None = None,
) -> NativeRefreshTrigger:
    """The production trigger for ``choice`` (one of
    :data:`REFRESH_TRIGGER_CHOICES`); ``ValueError`` otherwise. ``now``
    is the clock the composing owner runs on (correction 92bae938: the
    trigger honours the owner's absolute deadline on that same clock)."""

    if choice == REFRESH_TRIGGER_NONE:
        return NoRefreshTrigger()
    if choice == REFRESH_TRIGGER_AUTH_STATUS:
        return ClaudeAuthStatusRefreshTrigger(
            command,
            base_env=base_env,
            executable=executable,
            timeout_seconds=timeout_seconds,
            now=now,
        )
    if choice == REFRESH_TRIGGER_PROMPT_TURN:
        return ClaudePromptTurnRefreshTrigger(
            command,
            base_env=base_env,
            executable=executable,
            timeout_seconds=timeout_seconds,
            now=now,
        )
    raise ValueError(
        f"unknown refresh_trigger {choice!r}; expected one of "
        + ", ".join(REFRESH_TRIGGER_CHOICES)
    )


def load_refresh_trigger_choice(path: Path | None) -> str:
    """``refresh_trigger:`` from the optional ``config/credential_renewal.yaml``
    (``{"refresh_trigger": "prompt_turn" | "auth_status" | "none"}``);
    :data:`DEFAULT_REFRESH_TRIGGER` (``prompt_turn`` -- the only
    demonstrated native trigger, live evidence 2026-09-19) when ``path``
    is ``None`` or absent; ``ValueError`` for anything else (an
    unparseable file or an unknown choice never silently falls back to
    a trigger the operator did not choose)."""

    if path is None or not path.exists():
        return DEFAULT_REFRESH_TRIGGER
    with path.open(encoding="utf-8") as stream:
        loaded = yaml.safe_load(stream)
    if loaded is None:
        return DEFAULT_REFRESH_TRIGGER
    if not isinstance(loaded, Mapping):
        raise ValueError(f"credential renewal configuration must be a mapping: {path}")
    choice = loaded.get("refresh_trigger", DEFAULT_REFRESH_TRIGGER)
    if choice not in REFRESH_TRIGGER_CHOICES:
        raise ValueError(
            f"{path}: refresh_trigger must be one of "
            + ", ".join(REFRESH_TRIGGER_CHOICES)
        )
    return str(choice)


# --------------------------------------------------------------------------
# Report shapes (non-secret; safe to print and journal)
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SeatOutcome:
    seat_alias: str
    switch_id: str
    cell_id: str
    destination_alias: str
    account_fingerprint: str
    outcome: str
    replay: bool = False
    destination_kind: str = "seat"

    def as_dict(self) -> dict[str, Any]:
        return {
            "seat_alias": self.seat_alias,
            "switch_id": self.switch_id,
            "cell_id": self.cell_id,
            "destination_alias": self.destination_alias,
            "destination_kind": self.destination_kind,
            "account_fingerprint": self.account_fingerprint,
            "outcome": self.outcome,
            "replay": self.replay,
        }


@dataclass(frozen=True, slots=True)
class GrantOutcome:
    #: A report LABEL: the account fingerprint representation the
    #: grant's bound rows carry (a UUID fingerprint when any row has
    #: one). Never the grant's identity -- that is ``grant_id``.
    account_fingerprint: str
    destination_alias: str
    outcome: str
    source_version_before: str | None = None
    source_version_after: str | None = None
    source_expires_at_before: str | None = None
    source_expires_at_after: str | None = None
    trigger_invoked: bool = False
    error_class: str | None = None
    seats: tuple[SeatOutcome, ...] = ()
    destination_kind: str = "seat"
    #: Packet 4: the durable grant identity (the journal aggregate id).
    grant_id: str = ""
    #: A fixed sub-reason code for a typed refusal (an
    #: ``AccountSwitchRefused.reason``, ``probe_timed_out``, ...).
    cause: str | None = None
    #: Correction 92bae938 packet 1: for cause ``source_drift_before_trigger``,
    #: WHICH bound fact drifted (``alias_binding`` / ``credential`` /
    #: ``login_artifact``).
    origin: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "account_fingerprint": self.account_fingerprint,
            "destination_alias": self.destination_alias,
            "destination_kind": self.destination_kind,
            "grant_id": self.grant_id,
            "outcome": self.outcome,
            "cause": self.cause,
            "origin": self.origin,
            "source_version_before": self.source_version_before,
            "source_version_after": self.source_version_after,
            "source_expires_at_before": self.source_expires_at_before,
            "source_expires_at_after": self.source_expires_at_after,
            "trigger_invoked": self.trigger_invoked,
            "error_class": self.error_class,
            "seats": [seat.as_dict() for seat in self.seats],
        }


@dataclass(frozen=True, slots=True)
class RenewalReport:
    project_key: str | None
    dry_run: bool
    grants: tuple[GrantOutcome, ...] = ()
    excluded: tuple[SeatOutcome, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_key": self.project_key,
            "dry_run": self.dry_run,
            "grants": [grant.as_dict() for grant in self.grants],
            "excluded": [seat.as_dict() for seat in self.excluded],
        }


@dataclass(frozen=True, slots=True)
class _SourceIdentity:
    """The source store's account as VALIDATED (passively, before any
    native invocation) and then PROVEN (from the artifact the one
    trigger turn rewrote): the account UUID fingerprint and the
    ``orgId|email`` fingerprint its durable alias binding pairs with it
    (what a legacy ``bound`` row recorded)."""

    account_uuid_fingerprint: str
    account_fingerprint: str | None
    #: Correction 92bae938 packet 1: the ``sequence`` of the durable
    #: ``account_alias.bound`` row the validation compared against
    #: (``None`` for a seat alias validated against its UUID rows only)
    #: -- bound into the intent and re-checked at the invocation fence.
    binding_sequence: int | None = None


@dataclass(frozen=True, slots=True)
class _Seat:
    seat_alias: str
    switch_id: str
    cell_id: str
    destination_alias: str
    #: The ``bound`` row's server-verified UUID fingerprint (rows written
    #: from INFRA-388 B2 on) -- ``None`` on a legacy row.
    account_uuid_fingerprint: str | None
    #: The ``bound`` row's ``orgId|email`` fingerprint (every row).
    account_fingerprint: str | None
    mirrored_version: str | None
    destination_kind: str = "seat"

    @property
    def fingerprint(self) -> str:
        """The report label: the UUID fingerprint when the row has one."""

        return self.account_uuid_fingerprint or self.account_fingerprint or ""

    @property
    def grant_key(self) -> tuple[str, str]:
        """Packet 4: grants are keyed by the SOURCE STORE ``(kind,
        alias)`` -- never by the fingerprint representation a row
        carries, so legacy and new rows for one source share a claim.
        The kind is never dropped: the same alias text names different
        accounts in the seat and canonical families."""

        return (self.destination_kind, self.destination_alias)

    def bound_to(self, proven: _SourceIdentity) -> bool:
        """Packet 3: does this seat's ``bound`` row name the PROVEN
        source account? A row with a UUID fingerprint compares that; a
        legacy row compares its ``account_fingerprint`` with the one the
        durable alias binding pairs with the verified UUID."""

        if self.account_uuid_fingerprint:
            return self.account_uuid_fingerprint == proven.account_uuid_fingerprint
        return (
            self.account_fingerprint is not None
            and proven.account_fingerprint is not None
            and self.account_fingerprint == proven.account_fingerprint
        )

    def outcome(self, outcome: str, *, replay: bool = False) -> SeatOutcome:
        return SeatOutcome(
            seat_alias=self.seat_alias,
            switch_id=self.switch_id,
            cell_id=self.cell_id,
            destination_alias=self.destination_alias,
            account_fingerprint=self.fingerprint,
            outcome=outcome,
            replay=replay,
            destination_kind=self.destination_kind,
        )


class _GrantRefused(Exception):
    """Internal: a typed, per-grant refusal decided under the claim."""

    def __init__(
        self,
        reason: str,
        *,
        error_class: str | None = None,
        cause: str | None = None,
        origin: str | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.error_class = error_class
        self.cause = cause
        self.origin = origin


@dataclass(frozen=True, slots=True)
class _Snapshot:
    """Correction e522c4c1 packet 1: the private, intent-scoped copy of
    the source's credential and login artifact the native trigger
    actually runs against -- never the live source directory. ``dir``
    is real on disk (its ``.owner`` fence marker and ``spawn.json`` are
    real files even in tests -- see ``SupervisedJsonCommand``);
    ``credential_key`` is the ephemeral vault entry
    (``CredentialStorePort.preserve``/``restore_preserved``) that
    carried the COMPLETE credential (refresh grant included) into it.
    ``grant_version``/``account_uuid_fingerprint`` are what the copy
    ITSELF proves (never a second, separate read of the live source);
    ``before_version``/``before_expires`` are the snapshot's own
    pre-turn access state, compared against its own post-turn state to
    decide whether the trigger actually rotated it."""

    dir: Path
    credential_key: str
    grant_version: str | None
    account_uuid_fingerprint: str | None
    before_version: str | None
    before_expires: datetime | None
    artifact_before: LoginArtifactSnapshot | None


@dataclass(frozen=True, slots=True)
class _Invocation:
    """What :meth:`CredentialRenewal._invoke_trigger` returns: the
    runner's result or its typed failure, the credential snapshot the
    trigger ran against, and the durable ``trigger_started`` record."""

    result: TriggerResult | None
    failure: _GrantRefused | None
    snapshot: _Snapshot
    started: EventRecord


class _ClaimLost(Exception):
    """Internal: the ownership fence found this owner is no longer the
    live owner (taken over, released, or its lease expired). NOTHING is
    journaled by a lost owner -- it is not the owner."""


# --------------------------------------------------------------------------
# The renewal owner
# --------------------------------------------------------------------------


class CredentialRenewal:
    """The daemon's per-tick renewal owner (module docstring)."""

    def __init__(
        self,
        database: Database,
        *,
        store: CredentialStorePort,
        switches: MirrorRefresher,
        profiles: ProfileRegistry,
        refresh_trigger: NativeRefreshTrigger,
        now: Callable[[], datetime] | None = None,
        lead_seconds: float = DEFAULT_RENEWAL_LEAD_SECONDS,
        claim_ttl_seconds: float = DEFAULT_CLAIM_TTL_SECONDS,
        owner_session: str | None = None,
        accounts: AccountRegistry | None = None,
        identity_evidence: IdentityEvidencePort | None = None,
        trigger_timeout_seconds: float = DEFAULT_TRIGGER_TIMEOUT_SECONDS,
        effect_budget_seconds: float = DEFAULT_EFFECT_BUDGET_SECONDS,
        trigger_intent_margin_seconds: float = DEFAULT_TRIGGER_INTENT_MARGIN_SECONDS,
        login_artifacts: LoginArtifactCopier | None = None,
        snapshot_root: Path | None = None,
    ) -> None:
        if lead_seconds <= 0 or claim_ttl_seconds <= 0:
            raise ValueError("renewal lead and claim TTL must be positive")
        if trigger_timeout_seconds <= 0 or effect_budget_seconds <= 0:
            raise ValueError("trigger timeout and effect budget must be positive")
        if trigger_intent_margin_seconds < 0:
            raise ValueError("trigger intent margin must not be negative")
        if max(trigger_timeout_seconds, effect_budget_seconds) >= claim_ttl_seconds:
            # Packet 4: an effect that could outlive a full lease could
            # also outlive a takeover; the fence needs the bound below
            # the TTL so a renewed lease always covers one effect.
            raise ValueError(
                "trigger timeout and effect budget must be below the claim TTL"
            )
        self._database = database
        self._events = EventStore(database)
        self._store = store
        self._switches = switches
        # Correction b1781394 packet 3: the PASSIVE identity source (the
        # login artifact) and the causal rule that proves the one trigger
        # turn rewrote it. Production: change detection on ``.claude.json``
        # -- the same port ``AccountSwitch`` composes by default.
        self._identity_evidence: IdentityEvidencePort = (
            identity_evidence
            if identity_evidence is not None
            else ProfileFetchedAtEvidence(ClaudeJsonUsageCache().read_login_account)
        )
        self._profiles = profiles
        # INFRA-388: the canonical account stores (read-only sources).
        # Without one wired, no canonical alias resolves and no seat
        # directory is ever classified canonical.
        self._accounts = (
            accounts if accounts is not None else AccountRegistry((), seats=profiles)
        )
        self._trigger = refresh_trigger
        self._now = now or (lambda: datetime.now(UTC))
        self._lead = timedelta(seconds=lead_seconds)
        self._claim_ttl = timedelta(seconds=claim_ttl_seconds)
        self._trigger_budget = timedelta(seconds=trigger_timeout_seconds)
        self._effect_budget = timedelta(seconds=effect_budget_seconds)
        self._intent_margin = timedelta(seconds=trigger_intent_margin_seconds)
        self._owner_session = owner_session or uuid.uuid4().hex
        # Correction e522c4c1 packet 1: the injectable login-artifact
        # copier (production: a real ``.claude.json`` file copy).
        self._login_artifacts: LoginArtifactCopier = (
            login_artifacts
            if login_artifacts is not None
            else FilesystemLoginArtifactCopier()
        )
        # The private root every intent's credential snapshot lives
        # under, one subdirectory per ``trigger_intended`` event id.
        # Defaults to a directory beside the database file (exactly the
        # ``<state_dir>/credential_renewal/snapshots`` shape the
        # correction names) so production needs no extra wiring and a
        # test naturally gets one scoped to its own ``tmp_path``.
        self._snapshot_root = (
            Path(snapshot_root)
            if snapshot_root is not None
            else Path(database.path).resolve().parent
            / "credential_renewal"
            / "snapshots"
        )

    # -- entry point --------------------------------------------------

    async def tick(
        self, project_key: str | None = None, *, dry_run: bool = False
    ) -> RenewalReport:
        """One renewal pass. ``dry_run`` performs the selection only:
        no claim, no trigger, no mirror refresh, zero writes."""

        if not dry_run:
            # Packet 1(f): a snapshot is removed on its own settlement;
            # this sweep only ever catches one this owner (or a prior
            # one that crashed before settling anything at all, e.g.
            # before its very first claim) left behind. Its database
            # reads stay synchronous, like every other one this owner
            # makes (only the store deletes are awaited) -- never
            # ``asyncio.to_thread``, which would hand the connection to
            # a different OS thread than the one that opened it.
            await self._sweep_orphaned_snapshots()
        now = self._now()
        due, excluded = await self._select(project_key, now)
        groups: dict[tuple[str, str], list[_Seat]] = {}
        for seat in due:
            groups.setdefault(seat.grant_key, []).append(seat)
        grants: list[GrantOutcome] = []
        for (destination_kind, destination_alias), seats in groups.items():
            if dry_run:
                source_dir = self._source_dir(destination_kind, destination_alias)
                grants.append(
                    GrantOutcome(
                        account_fingerprint=_display_fingerprint(seats),
                        destination_alias=destination_alias,
                        destination_kind=destination_kind,
                        grant_id=_aggregate_id(
                            destination_kind, destination_alias, source_dir
                        ),
                        outcome=PLANNED,
                        seats=tuple(seat.outcome(PLANNED) for seat in seats),
                    )
                )
                continue
            grants.append(
                await self._renew_grant(destination_kind, destination_alias, seats)
            )
        return RenewalReport(
            project_key=project_key,
            dry_run=dry_run,
            grants=tuple(grants),
            excluded=tuple(excluded),
        )

    # -- selection (read snapshot) ------------------------------------

    async def _select(
        self, project_key: str | None, now: datetime
    ) -> tuple[list[_Seat], list[SeatOutcome]]:
        with self._database.read_snapshot() as snapshot:
            candidates = _bound_seats(snapshot, project_key)
        due: list[_Seat] = []
        excluded: list[SeatOutcome] = []
        for seat in candidates:
            try:
                seat_dir = self._profiles.get(seat.seat_alias).config_dir
                self._source_dir(seat.destination_kind, seat.destination_alias)
            except ValueError:
                excluded.append(seat.outcome("unknown_alias"))
                continue
            live = await asyncio.to_thread(self._store.read, seat_dir)
            if _credential_complete(live):
                # Its own process refreshes natively; never a second
                # refresher on one grant.
                excluded.append(seat.outcome("complete_credential"))
                continue
            expires_at = _expires_at_datetime(live) if live else None
            if expires_at is not None and expires_at - now >= self._lead:
                excluded.append(seat.outcome("not_due"))
                continue
            due.append(seat)
        return due, excluded

    def _source_dir(self, destination_kind: str, destination_alias: str) -> Path:
        """INFRA-388: the grant's source store by explicit kind -- a seat
        alias through the seat registry, a canonical alias through the
        account registry; never the other family's directory for the
        same alias text. ``ValueError`` for an unknown kind or alias."""

        kind = store_kind_of(destination_kind)
        if kind == "seat":
            return self._profiles.get(destination_alias).config_dir
        return self._accounts.config_dir(kind, destination_alias)

    def _seat_is_live(self, seat_alias: str) -> bool:
        """INFRA-388 (critique F7): a SEAT-kind source has a live process
        of its own when a ``project_cells`` row seats it in a live state
        -- that process refreshes the store natively, so this owner must
        never trigger it too."""

        placeholders = ",".join("?" for _ in _LIVE_CELL_STATES)
        row = self._database.execute(
            "SELECT 1 FROM project_cells WHERE profile_alias = ? "
            f"AND state IN ({placeholders}) LIMIT 1",
            (seat_alias, *_LIVE_CELL_STATES),
        ).fetchone()
        return row is not None

    # -- credential snapshots (correction e522c4c1 packet 1) ----------

    def _snapshot_dir(self, intent_event_id: str) -> Path:
        return self._snapshot_root / intent_event_id

    @staticmethod
    def _snapshot_credential_key(intent_event_id: str) -> str:
        return f"renewal-snapshot-{intent_event_id}"

    @staticmethod
    def _adoption_credential_key(intent_event_id: str) -> str:
        return f"renewal-adopt-{intent_event_id}"

    async def _call_store_mutator(self, method: Callable[..., Any], *args: Any) -> Any:
        """``CredentialStorePort``'s mutating methods may be a plain sync
        callable or a coroutine function (the port's own contract,
        composed identically by ``AccountSwitch``): run natively on the
        event loop when awaitable, off it otherwise -- never assume
        which a given store composes."""

        result = method(*args)
        if inspect.isawaitable(result):
            return await result
        return result

    async def _create_snapshot(
        self, source_dir: Path, intent: EventRecord
    ) -> _Snapshot:
        """Packet 1(a)/(b): copy the source's CURRENT complete credential
        (``CredentialStorePort.preserve``/``restore_preserved`` -- the
        existing vault mechanism, reused for an ephemeral, intent-scoped
        entry instead of a durable per-account one) and login artifact
        (:class:`LoginArtifactCopier`) into a private directory this
        owner alone controls, real on disk (its ``.owner`` fence marker
        is what a native invocation refuses to run without -- see
        :class:`~hermes_orchestrator.profiles.SupervisedJsonCommand`).

        The verification the correction requires (the copy's own grant
        version and account fingerprint must equal what the intent
        expects) is against THIS copy -- never a second, separate read
        of the live source -- so a reauthentication landing between the
        original validated read and this call is caught HERE (as a
        drift the caller's :meth:`_fence_invocation` call finds), before
        the native trigger is ever invoked; one landing AFTER this call
        cannot affect what was already copied, and is instead caught by
        the post-turn adoption CAS (:meth:`_adopt_snapshot`).

        INFRA-433 (security critique I1): the copied artifact carries no
        ``oauthAccount.profileFetchedAt``, so the native client ALWAYS
        re-fetches the profile in the snapshot and :meth:`_prove_turn`'s
        causal rule holds whatever the source's stamp age -- a source
        logged in less than 24h ago (the client's own profile window) is
        no longer refused ``unproven_after_trigger`` after a real, paid
        rotation."""

        intent_id = intent.event_id
        snapshot_dir = self._snapshot_dir(intent_id)
        credential_key = self._snapshot_credential_key(intent_id)
        snapshot_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        await asyncio.to_thread(
            self._login_artifacts.copy, source_dir, snapshot_dir
        )
        (snapshot_dir / SNAPSHOT_OWNER_FILE).write_text(
            json.dumps({"intent_event_id": intent_id}), encoding="utf-8"
        )
        await self._call_store_mutator(self._store.preserve, source_dir, credential_key)
        credential = await asyncio.to_thread(self._store.read_preserved, credential_key)
        await self._call_store_mutator(
            self._store.restore_preserved, snapshot_dir, credential_key
        )
        artifact_before = await asyncio.to_thread(
            self._identity_evidence.snapshot, snapshot_dir
        )
        login = artifact_before.login if artifact_before is not None else None
        account_uuid_fingerprint = (
            _identity_fingerprint(login.account_uuid)
            if login is not None and login.account_uuid
            else None
        )
        return _Snapshot(
            dir=snapshot_dir,
            credential_key=credential_key,
            grant_version=_grant_version(credential),
            account_uuid_fingerprint=account_uuid_fingerprint,
            before_version=_live_version(credential),
            before_expires=(
                _expires_at_datetime(credential) if credential is not None else None
            ),
            artifact_before=artifact_before,
        )

    async def _discard_snapshot(self, snapshot: _Snapshot) -> None:
        """Packet 1(f): a settled intent's snapshot is removed -- the
        ephemeral vault entries, the snapshot directory's OWN live
        keychain item and, only once every delete is confirmed, the
        directory (cleanup is never allowed to hide the settlement
        decision that already happened).

        INFRA-433: the live item is ``restore_preserved``'s copy of the
        source's complete credential and, after a landed trigger, holds
        the CURRENT (rotated) refresh grant. It used to be left behind --
        a live second holder of a refresh grant, a pre-existing violation
        of INFRA-388's one-holder-per-refresh-grant rule -- and is now
        deleted (``CredentialStorePort.delete_scratch``) before the
        directory goes; a failed delete keeps the directory for the
        orphan sweep."""

        await self._discard_snapshot_dir(snapshot.dir.name)

    async def _discard_snapshot_dir(self, intent_event_id: str) -> None:
        """The one snapshot cleanup, keyed only by intent id -- used for a
        live snapshot, a PREDECESSOR's snapshot (packet 2c/2d) and the
        orphan sweep (packet 1f). Every delete (both vault keys and the
        directory's live item) runs natively when the store is async
        (an un-awaited coroutine deletes nothing) and must be confirmed
        before the directory -- the only locator of the live item -- is
        removed (:func:`discard_harness_scratch`)."""

        snapshot_dir = self._snapshot_dir(intent_event_id)
        keys = (
            self._snapshot_credential_key(intent_event_id),
            self._adoption_credential_key(intent_event_id),
        )
        await discard_harness_scratch(
            snapshot_dir,
            deletes=(
                *(
                    (lambda key=key: self._store.delete_preserved(key))
                    for key in keys
                ),
                lambda: self._store.delete_scratch(snapshot_dir),
            ),
            discard=self._login_artifacts.discard,
        )

    async def _sweep_orphaned_snapshots(self) -> None:
        """Packet 1(f): a snapshot directory whose intent is fully
        settled (or that names no intent at all any more) is cleaned at
        the next tick -- catches a snapshot left behind by a crash
        before its owner ever reached settlement, or by a delete that
        was not confirmed."""

        if not self._snapshot_root.is_dir():
            return
        orphaned: list[str] = []
        for entry in self._snapshot_root.iterdir():
            if not entry.is_dir():
                continue
            intent_id = entry.name
            with self._database.read_snapshot() as connection:
                intended = connection.execute(
                    "SELECT 1 FROM events WHERE event_type = ? "
                    "AND aggregate_type = ? AND event_id = ? LIMIT 1",
                    (_TRIGGER_INTENDED, AGGREGATE_TYPE, intent_id),
                ).fetchone()
                settled = connection.execute(
                    "SELECT 1 FROM events WHERE event_type IN (?, ?) "
                    "AND aggregate_type = ? AND json_extract("
                    "payload_json, '$.intent_event_id') = ? LIMIT 1",
                    (_TRIGGER_LANDED, _TRIGGER_ABANDONED, AGGREGATE_TYPE, intent_id),
                ).fetchone()
            if intended is None or settled is not None:
                orphaned.append(intent_id)
        for intent_id in orphaned:
            await self._discard_snapshot_dir(intent_id)

    def _trigger_uses_supervised_launch(self) -> bool:
        """Sol correction 7d27115f packet 2: ``True`` only when this
        owner's composed trigger will hand its command to something
        exposing ``run_json_until`` (a real
        :class:`~hermes_orchestrator.profiles.SupervisedJsonCommand`, or
        a test double emulating one) -- the ONLY case that ever writes
        durable launch evidence at all. A plain :class:`JsonCommand`
        composition (every unit-test fake, and
        :class:`~hermes_orchestrator.profiles.SubprocessJsonCommand`)
        never spawns a detached OS process, so it has no such evidence
        to leave behind in the first place."""

        command = getattr(self._trigger, "_command", None)
        return command is not None and hasattr(command, "run_json_until")

    async def _recover_predecessor_effect(self, aggregate_id: str, token: str) -> None:
        """Correction e522c4c1 packet 2(c)/(d), corrected by Sol
        correction 7d27115f packet 2, and by Sol correction c7fe139d
        packet 2(iii): before ANY settlement or trigger of its own, a
        successor must prove a predecessor's STARTED invocation can no
        longer begin or land -- fail CLOSED across the complete
        pre-spawn and spawn-before-record intervals, never "no record
        means no effect", and fail closed EQUALLY hard on a record that
        exists but does not parse -- never treated as "no record".

        Sol correction 7d27115f, post-submission fix (CRITICAL 2): this
        method is ``async`` -- but its OWN DB reads just below stay
        direct, synchronous calls on the event loop thread, exactly like
        every other ``self._database`` use elsewhere in this class
        (a ``sqlite3`` connection may only ever be used on the thread
        that created it, so it can NEVER be handed to
        ``asyncio.to_thread``). ONLY the call to
        :func:`~hermes_orchestrator.profiles.recover_predecessor_launch`
        -- the ONE part of this method that can legitimately block for
        several real seconds -- is wrapped in ``await asyncio.
        to_thread(...)``, the same seam this module's other blocking,
        non-database calls already use.

        :func:`~hermes_orchestrator.profiles.recover_predecessor_launch`
        takes the SAME exclusive lock the native supervisor holds from
        before its marker re-check until go is written and, once held,
        KILLS AND PROVES DEAD -- in the ordinary, well-formed path as
        much as in the malformed one (critique C3) -- the recorded
        supervisor and the ONE recorded process group of the gate/native
        child (group-level proof, never leader liveness), then reports
        whether ANY of ``launch.json``/``supervisor.json``/``spawn.json``
        existed at all. Anything named that survives, an ``unenforced``
        marker without the proof it demands, or a failure of the
        recovery pass itself is a typed refusal here
        (``predecessor_still_alive`` / ``predecessor_enforcement_
        unproven`` / ``predecessor_recovery_failed``): the grant is
        skipped, NOTHING is discarded or settled, zero successor
        invocation.

        When NONE of the three exist, this is NOT proof nothing can
        still be spawned: a predecessor may simply be paused between its
        invocation fence committing ``trigger_started`` (in the DB) and
        the launcher's OWN first durable write (``launch.json``, in
        ``SupervisedJsonCommand.run_json_until``). The only evidence left
        in that case is the ``trigger_started`` row's own journaled
        ``owner`` (pid/host/session): a pid this successor cannot verify
        (another host) or one that still exists on THIS host is treated
        as POSSIBLY the predecessor -- :class:`_GrantRefused`
        (``predecessor_launch_unproven``) skips this tick's grant
        entirely (claim released, intent left unsettled) rather than
        settling or triggering; only a pid on this host that is
        verifiably gone lets recovery proceed. ``recover_predecessor_
        launch`` has by then removed the snapshot's ``.owner`` fence
        UNDER THE LOCK, so even a predecessor that never spawned at all
        refuses to spawn should it ever resume. The snapshot DIRECTORY
        -- the launch evidence -- is deliberately NOT discarded here:
        :meth:`_reconcile_pending_trigger` discards it only once its
        settlement has committed. Discarded before that, a settlement
        that then failed to commit (a lost claim, a busy database, a
        crash) left the replay with no evidence and -- whenever the
        journaled owner is a still-live process, the ordinary case after
        an unclassified launch -- refused ``predecessor_launch_unproven``
        until that process exited."""

        with self._database.read_snapshot() as connection:
            pending = _pending_trigger_intent(connection, aggregate_id)
            if pending is None:
                return
            intent_event_id = str(pending["event_id"])
            started = _trigger_start_of(connection, aggregate_id, intent_event_id)
        if started is None:
            return
        snapshot_dir = self._snapshot_dir(intent_event_id)
        evidence_found = False
        malformed_paths: list[str] = []
        try:
            evidence_found = await asyncio.to_thread(
                recover_predecessor_launch,
                snapshot_dir,
                on_malformed_evidence=lambda path: malformed_paths.append(str(path)),
            )
        except PredecessorLockHeld:
            # CRITICAL 2: the bounded lock wait (poll, verified kill,
            # retry poll) was exhausted -- ``.owner.lock`` is still held
            # by something this successor could not dislodge. Fail
            # closed exactly like "no evidence, owner not provably
            # dead": never proceed unsynchronized with whatever still
            # holds that lock.
            raise _GrantRefused(PREDECESSOR_LOCK_HELD) from None
        except PredecessorEvidenceMalformed as malformed:
            # Sol correction c7fe139d packet 2(iii): at least one durable
            # record existed but failed to parse, and -- after killing
            # every pgid ``recover_predecessor_launch`` COULD parse
            # (from the other, valid records, and from ``.owner.lock``'s
            # own pgid content) -- something it could not fully verify
            # dead remains, or nothing was parseable to act on at all.
            # The owner-fence marker was RETAINED (never removed) by
            # that function on this exact path. A durable diagnostic
            # names exactly which record(s); the grant is skipped this
            # tick, zero successor invocation.
            self._journal_malformed_predecessor_evidence(
                aggregate_id,
                token,
                intent_event_id,
                [str(path) for path in malformed.malformed_paths],
            )
            raise _GrantRefused(PREDECESSOR_EVIDENCE_MALFORMED) from None
        except PredecessorStillAlive:
            # Critique C3: a process a WELL-FORMED record names survived
            # the verified kill and the bounded wait. The owner-fence
            # marker and every record were RETAINED by that function;
            # nothing is discarded or settled here. Zero successor
            # invocation while it may be alive.
            raise _GrantRefused(PREDECESSOR_STILL_ALIVE) from None
        except PredecessorEnforcementUnproven:
            # Critique C3: the durable "unenforced" marker is present
            # and the proof it demands (a usable identity for the spawned
            # group, proven dead, after its recorded deadline) could not
            # be produced. Stays refused until it can be, or an operator
            # resolves it.
            raise _GrantRefused(PREDECESSOR_ENFORCEMENT_UNPROVEN) from None
        except (OSError, psutil.Error) as error:
            # Critique minor: the recovery pass ITSELF failed. Never
            # swallowed into "no evidence" (which would fall through to
            # the owner-pid fallback and discard the snapshot): typed,
            # fail closed, the evidence untouched. Anything else is a
            # programming error and propagates -- equally without a
            # discard or a settlement.
            raise _GrantRefused(
                PREDECESSOR_RECOVERY_FAILED, error_class=type(error).__name__
            ) from None
        if malformed_paths:
            # Sol correction c7fe139d packet 2(iii): recovery CONVERGED
            # despite the malformed record(s) -- everything named by any
            # remaining evidence (valid records, ``.owner.lock``'s pgid)
            # was verifiably killed/dead. Still worth a durable
            # diagnostic: an operator should know a record was corrupt
            # even when nothing blocked progress.
            self._journal_malformed_predecessor_evidence(
                aggregate_id, token, intent_event_id, malformed_paths
            )
        if not evidence_found:
            started_payload = _payload(started["payload_json"])
            if bool(started_payload.get("launch_evidence_expected")):
                owner = started_payload.get("owner")
                if not self._predecessor_owner_provably_dead(owner):
                    raise _GrantRefused(PREDECESSOR_LAUNCH_UNPROVEN)
            # else: this intent's trigger never composes a detached OS
            # launcher at all (a plain ``JsonCommand`` fake, or
            # ``SubprocessJsonCommand``) -- "no launch evidence" is
            # exactly "nothing was spawned", as always.

    def _journal_malformed_predecessor_evidence(
        self,
        aggregate_id: str,
        token: str,
        intent_event_id: str,
        malformed_paths: list[str],
    ) -> None:
        """Sol correction c7fe139d packet 2(iii): a best-effort,
        never-gating diagnostic naming exactly which durable launch
        record(s) a recovery pass found malformed -- journaled whether
        that pass went on to converge or to refuse
        (:data:`PREDECESSOR_EVIDENCE_MALFORMED`). A superseded owner
        (:class:`_ClaimLost`) journals nothing here either -- a
        diagnostic is never worth a stale write under a lease this
        caller no longer holds."""

        now = self._now()
        with (
            contextlib.suppress(_ClaimLost),
            self._database.transaction() as connection,
        ):
            self._assert_owner(connection, aggregate_id, token, now)
            self._events.append(
                connection,
                EventInput(
                    event_type=_PREDECESSOR_EVIDENCE_MALFORMED_DIAGNOSED,
                    aggregate_type=AGGREGATE_TYPE,
                    aggregate_id=aggregate_id,
                    payload={
                        "claim_token": token,
                        "intent_event_id": intent_event_id,
                        "malformed_paths": malformed_paths,
                        "owner": self._owner(),
                    },
                ),
            )

    @staticmethod
    def _predecessor_owner_provably_dead(owner: Any) -> bool:
        """Sol correction 7d27115f packet 2: the fail-closed fallback
        when NO launch evidence exists at all for a pending, STARTED
        intent. The journaled ``owner`` (``pid``, ``host``, ``session``)
        of the ``trigger_started`` row is the only evidence left; a pid
        on ANOTHER host can never be checked from here (fails closed
        permanently -- an operator repairs the journal, exactly like an
        unparseable deadline elsewhere in this module) and a pid on THIS
        host that still exists is treated as possibly the predecessor
        (fails closed) -- only a pid on this host verifiably gone lets
        the successor proceed."""

        if not isinstance(owner, Mapping):
            return False
        if owner.get("host") != socket.gethostname():
            return False
        pid = owner.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool):
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            # Exists, owned by someone else, or an unexpected error --
            # never treated as proof of death.
            return False
        return False

    # -- one grant under one claim ------------------------------------

    async def _renew_grant(
        self,
        destination_kind: str,
        destination_alias: str,
        seats: list[_Seat],
    ) -> GrantOutcome:
        source_dir = self._source_dir(destination_kind, destination_alias)
        aggregate_id = _aggregate_id(destination_kind, destination_alias, source_dir)
        label = _display_fingerprint(seats)
        if self._accounts.kind_of(self._snapshot_root) == "canonical":
            # INFRA-434 S1 (I2): the snapshot writes (``_create_snapshot``'s
            # ``restore_preserved`` and login-artifact copy) target
            # ``<snapshot_root>/<intent>``; a root the registry classifies
            # as canonical would put them inside a canonical store.
            # Refused before the claim: zero writes, zero events. Clears
            # by moving the state directory out of every accounts.yaml
            # directory.
            return GrantOutcome(
                account_fingerprint=label,
                destination_alias=destination_alias,
                destination_kind=destination_kind,
                grant_id=aggregate_id,
                outcome=CANONICAL_STORE_PROTECTED,
                cause="snapshot_root_in_canonical_store",
                seats=tuple(seat.outcome(CANONICAL_STORE_PROTECTED) for seat in seats),
            )
        token, held_cause = self._claim(
            aggregate_id,
            label=label,
            destination_kind=destination_kind,
            destination_alias=destination_alias,
            source_dir=source_dir,
            seats=seats,
        )
        if token is None:
            return GrantOutcome(
                account_fingerprint=label,
                destination_alias=destination_alias,
                destination_kind=destination_kind,
                grant_id=aggregate_id,
                outcome=CLAIM_HELD,
                cause=held_cause,
                seats=tuple(seat.outcome(CLAIM_HELD) for seat in seats),
            )
        before_version: str | None = None
        after_version: str | None = None
        before_expires: datetime | None = None
        after_expires: datetime | None = None
        trigger_invoked = False
        proven: _SourceIdentity | None = None
        outcomes: list[SeatOutcome] = []
        try:
            before = await asyncio.to_thread(self._store.read, source_dir)
            if before is None:
                raise _GrantRefused(SOURCE_STORE_UNAVAILABLE)
            if _revoked_shape(before):
                raise _GrantRefused(GRANT_REVOKED)
            before_version = _live_version(before)
            before_expires = _expires_at_datetime(before)
            # Packet 4 (b1781394): a predecessor's unsettled trigger
            # intent is settled FIRST, from the live source version --
            # before this owner decides anything about a trigger of its
            # own. ``landed`` means the predecessor's refresh took effect
            # and this claim never triggers again.
            inherited = await self._reconcile_pending_trigger(
                aggregate_id, token, before_version
            )
            now = self._now()
            due = before_expires is None or before_expires - now < self._lead
            if inherited == "landed":
                due = False
            if due:
                if destination_kind == "seat" and self._seat_is_live(
                    destination_alias
                ):
                    # Critique F7: the seat's own live process renews
                    # this store natively; a second refresher here is
                    # the refresh-token rotation hazard. Skip, typed.
                    raise _GrantRefused(SOURCE_SEAT_LIVE)
                if not _credential_complete(before):
                    # Packet 3: no refresh grant -- nothing native can
                    # renew this store; the trigger is never invoked.
                    raise _GrantRefused(SOURCE_CREDENTIAL_INCOMPLETE)
                if isinstance(self._trigger, NoRefreshTrigger):
                    # Packet 5 (live evidence 2026-09-19): ``none`` is
                    # recognized BEFORE any effect -- no invocation --
                    # exactly like the credential-incomplete guard
                    # above. Zero store writes.
                    raise _GrantRefused(NATIVE_REFRESH_UNAVAILABLE)
                # Packet 3 (b1781394): PASSIVE validation -- the login
                # artifact against the durable binding and the bound
                # rows -- with ZERO native invocations. A reassigned or
                # re-logged-in source is refused before it is touched.
                validated = await self._validate_source(
                    destination_kind, destination_alias, source_dir, seats
                )
                if not any(seat.bound_to(validated) for seat in seats):
                    raise _GrantRefused(SOURCE_IDENTITY_CHANGED)
                # The ONE causally measured refresh: the durable intent
                # -- BOUND to the source as validated (correction
                # 92bae938 packet 1: grant version, account UUID
                # fingerprint, alias-binding row) -- is journaled in the
                # fence transaction; ``_invoke_trigger`` then takes a
                # fresh passive re-read, and the invocation fence (which
                # compares it with the intent and journals the durable
                # start) is the last statement before the subprocess.
                intent = self._fence(
                    aggregate_id,
                    token,
                    self._trigger_budget,
                    intent={
                        "account_fingerprint": label,
                        "destination_kind": destination_kind,
                        "destination_alias": destination_alias,
                        "source_config_dir_fingerprint": _config_dir_fingerprint(
                            source_dir
                        ),
                        "source_account_uuid_fingerprint": (
                            validated.account_uuid_fingerprint
                        ),
                        "source_binding_sequence": validated.binding_sequence,
                        "expected_source_version": before_version,
                        "expected_source_grant_version": _grant_version(before),
                        "source_expires_at_before": _iso(before_expires),
                        "trigger_timeout_seconds": (
                            self._trigger_budget.total_seconds()
                        ),
                    },
                )
                assert intent is not None
                probe_started_at = self._now()
                invocation = await self._invoke_trigger(
                    aggregate_id, token, intent, source_dir
                )
                trigger_invoked = True
                after_version, after_expires, proven = await self._finish_trigger(
                    aggregate_id,
                    token,
                    intent,
                    source_dir,
                    validated,
                    before_version,
                    probe_started_at,
                    invocation,
                )
            else:
                # A previous owner (or the native client itself) already
                # refreshed the source: restart convergence skips the
                # trigger so one grant is refreshed exactly once. The
                # identity is still validated before anything is
                # mirrored (``refresh_mirror`` runs its own causal
                # pre-write proof).
                after_version = before_version
                after_expires = before_expires
                proven = await self._validate_source(
                    destination_kind, destination_alias, source_dir, seats
                )
                if not any(seat.bound_to(proven) for seat in seats):
                    raise _GrantRefused(SOURCE_IDENTITY_CHANGED)

            for seat in seats:
                if not seat.bound_to(proven):
                    # A row bound to another account than the one this
                    # store now verifiably holds: never mirrored from it.
                    outcomes.append(seat.outcome(SOURCE_IDENTITY_CHANGED))
                    continue
                # Packet 4: each mirror write is fenced (and the lease
                # renewed when needed) immediately before it runs.
                self._fence(aggregate_id, token, self._effect_budget)
                outcomes.append(await self._refresh_seat(seat))
        except _ClaimLost:
            return GrantOutcome(
                account_fingerprint=label,
                destination_alias=destination_alias,
                destination_kind=destination_kind,
                grant_id=aggregate_id,
                outcome=CLAIM_LOST,
                source_version_before=before_version,
                source_expires_at_before=_iso(before_expires),
                trigger_invoked=trigger_invoked,
                seats=tuple(
                    outcomes
                    + [seat.outcome(CLAIM_LOST) for seat in seats[len(outcomes) :]]
                ),
            )
        except _GrantRefused as refused:
            released = self._journal_refusal(
                aggregate_id,
                token,
                refused,
                label=label,
                destination_kind=destination_kind,
                destination_alias=destination_alias,
                source_dir=source_dir,
                before_version=before_version,
                before_expires=before_expires,
                trigger_invoked=trigger_invoked,
                proven=proven,
            )
            return GrantOutcome(
                account_fingerprint=label,
                destination_alias=destination_alias,
                destination_kind=destination_kind,
                grant_id=aggregate_id,
                outcome=refused.reason if released else CLAIM_LOST,
                cause=refused.cause,
                origin=refused.origin,
                source_version_before=before_version,
                source_expires_at_before=_iso(before_expires),
                trigger_invoked=trigger_invoked,
                error_class=refused.error_class,
                seats=tuple(seat.outcome(refused.reason) for seat in seats),
            )

        completed = self._journal_completed(
            aggregate_id,
            token,
            label=label,
            destination_kind=destination_kind,
            destination_alias=destination_alias,
            source_dir=source_dir,
            before_version=before_version,
            after_version=after_version,
            before_expires=before_expires,
            after_expires=after_expires,
            trigger_invoked=trigger_invoked,
            proven=proven,
            outcomes=outcomes,
        )
        return GrantOutcome(
            account_fingerprint=label,
            destination_alias=destination_alias,
            destination_kind=destination_kind,
            grant_id=aggregate_id,
            outcome="completed" if completed else CLAIM_LOST,
            source_version_before=before_version,
            source_version_after=after_version,
            source_expires_at_before=_iso(before_expires),
            source_expires_at_after=_iso(after_expires),
            trigger_invoked=trigger_invoked,
            seats=tuple(outcomes),
        )

    async def _validate_source(
        self,
        destination_kind: str,
        destination_alias: str,
        source_dir: Path,
        seats: list[_Seat],
    ) -> _SourceIdentity:
        """Correction b1781394 packet 3 -- the PASSIVE, local validation
        that runs before any native invocation and again before
        mirroring a natively-fresh source. Reads only: the durable
        ``account_alias.bound`` binding of ``(kind, alias)`` and the
        source directory's login artifact (``oauthAccount.accountUuid``
        through the :class:`IdentityEvidencePort` snapshot). Zero native
        processes, zero writes.

        Typed refusals: a canonical alias never bound is
        ``source_identity_unverified`` (cause ``alias_unbound`` --
        renewal never binds one implicitly, critique F6); a seat alias
        never bound is validated against its UUID-carrying ``bound``
        rows only (a legacy row needs the binding: ``alias_unbound``);
        no login artifact is ``source_identity_unverified`` (cause
        ``login_artifact_missing``); a binding without a UUID is
        ``binding_mismatch``; an artifact naming another account than
        the binding is ``source_identity_changed`` (cause
        ``alias_reassigned`` for a canonical alias, ``login_changed``
        for a seat); a binding whose ``config_dir_fingerprint`` no
        longer names this store is ``config_dir_changed``."""

        binding = _latest_alias_binding(
            self._database, destination_kind, destination_alias
        )
        if destination_kind == "canonical" and binding is None:
            raise _GrantRefused(SOURCE_IDENTITY_UNVERIFIED, cause="alias_unbound")
        if binding is None and any(not seat.account_uuid_fingerprint for seat in seats):
            raise _GrantRefused(SOURCE_IDENTITY_UNVERIFIED, cause="alias_unbound")
        snapshot = await asyncio.to_thread(self._identity_evidence.snapshot, source_dir)
        login = snapshot.login if snapshot is not None else None
        if login is None or not login.account_uuid:
            raise _GrantRefused(
                SOURCE_IDENTITY_UNVERIFIED, cause="login_artifact_missing"
            )
        artifact_fingerprint = _identity_fingerprint(login.account_uuid)
        if binding is None:
            if not any(
                seat.account_uuid_fingerprint == artifact_fingerprint for seat in seats
            ):
                raise _GrantRefused(SOURCE_IDENTITY_CHANGED, cause="login_changed")
            return _SourceIdentity(
                account_uuid_fingerprint=artifact_fingerprint,
                account_fingerprint=None,
                binding_sequence=None,
            )
        bound_fingerprint = str(binding.payload.get("account_uuid_fingerprint") or "")
        if not bound_fingerprint:
            raise _GrantRefused(SOURCE_IDENTITY_UNVERIFIED, cause="binding_mismatch")
        if bound_fingerprint != artifact_fingerprint:
            raise _GrantRefused(
                SOURCE_IDENTITY_CHANGED,
                cause=(
                    "alias_reassigned"
                    if destination_kind == "canonical"
                    else "login_changed"
                ),
            )
        if str(binding.payload.get("config_dir_fingerprint") or "") != (
            _config_dir_fingerprint(source_dir)
        ):
            raise _GrantRefused(SOURCE_IDENTITY_CHANGED, cause="config_dir_changed")
        account_fingerprint = binding.payload.get("account_fingerprint")
        return _SourceIdentity(
            account_uuid_fingerprint=artifact_fingerprint,
            account_fingerprint=(
                str(account_fingerprint) if account_fingerprint else None
            ),
            binding_sequence=int(binding.sequence),
        )

    def _prove_turn(
        self,
        validated: _SourceIdentity,
        before: LoginArtifactSnapshot | None,
        after: LoginArtifactSnapshot | None,
        probe_started_at: datetime,
    ) -> _SourceIdentity:
        """Packet 3: the post-refresh proof, from the artifact the ONE
        trigger turn rewrote -- the composed :class:`IdentityEvidencePort`
        rule (``profileFetchedAt`` strictly advanced past the pre-turn
        snapshot, not before the turn started, not future-dated) yields
        the ``accountUuid`` that turn re-fetched; it must fingerprint to
        the validated account. No second native turn is ever run."""

        try:
            account_uuid = self._identity_evidence.verified_account_uuid(
                before, after, probe_started_at=probe_started_at, now=self._now()
            )
        except IdentityUnverified:
            raise _GrantRefused(
                SOURCE_IDENTITY_UNVERIFIED, cause="unproven_after_trigger"
            ) from None
        if account_uuid is None:
            raise _GrantRefused(
                SOURCE_IDENTITY_UNVERIFIED, cause="login_artifact_missing"
            )
        if _identity_fingerprint(account_uuid) != validated.account_uuid_fingerprint:
            raise _GrantRefused(SOURCE_IDENTITY_CHANGED, cause="changed_after_trigger")
        return validated

    async def _live_source_identity_drift(
        self,
        source_dir: Path,
        expected_grant_version: str | None,
        expected_account_fingerprint: str | None,
    ) -> str | None:
        """Sol correction 7d27115f packet 1: a FRESH read of the LIVE
        source directory (never the snapshot) -- the SAME two pure
        comparisons the native supervisor makes on its own clock,
        immediately before go, made here in-process so every
        trigger composition (not only ones that reach a real subprocess
        boundary) is fenced against a reassignment landing after the
        invocation fence returned. Zero writes; ``None`` when nothing
        drifted."""

        live_credential = await asyncio.to_thread(self._store.read, source_dir)
        if _grant_version(live_credential) != expected_grant_version:
            return DRIFT_ORIGIN_CREDENTIAL
        live_snapshot = await asyncio.to_thread(
            self._identity_evidence.snapshot, source_dir
        )
        login = live_snapshot.login if live_snapshot is not None else None
        fingerprint = (
            _identity_fingerprint(login.account_uuid)
            if login is not None and login.account_uuid
            else None
        )
        if fingerprint != expected_account_fingerprint:
            return DRIFT_ORIGIN_LOGIN_ARTIFACT
        return None

    async def _invoke_trigger(
        self,
        aggregate_id: str,
        token: str,
        intent: EventRecord,
        source_dir: Path,
    ) -> _Invocation:
        """Packet 4 (b1781394); correction e522c4c1 packet 1: the runner
        wrapper now runs the native trigger against a PRIVATE CREDENTIAL
        SNAPSHOT (:meth:`_create_snapshot`) -- never ``source_dir``
        itself. The snapshot copy IS the fresh passive re-read (the
        store and the login artifact, zero native calls, zero writes to
        the live source); the invocation fence compares the copy with
        what the intent was bound to inside its own ``BEGIN IMMEDIATE``
        (:meth:`_fence_invocation`), the LAST journal statement before
        the bounded subprocess runner is entered: it raises
        :class:`_ClaimLost` (nothing invoked) when this owner was
        superseded, its lease expired, its intent was settled by someone
        else, its invocation already started, or a full trigger run no
        longer fits before the intent's deadline; it raises the typed
        ``source_identity_changed`` (cause ``source_drift_before_trigger``)
        after settling the intent ``abandoned`` when the SNAPSHOT
        disagrees with what the intent expects -- nothing invoked, the
        live source untouched, the snapshot discarded. Otherwise the
        durable ``trigger_started`` it journaled (packet 2) is carried
        to the settlement. A runner failure is returned as the typed
        refusal (never raised past the intent settlement).

        Closed residual (correction e522c4c1): because the trigger now
        runs against an isolated copy the live source can never be
        acted on regardless of when a competing reauthentication lands
        -- a reauth between the ORIGINAL validated read and this
        snapshot's own copy is caught by the drift check above (the
        copy itself would carry the reassigned grant); one landing AFTER
        the copy cannot affect it at all, and is instead caught by the
        adoption CAS (:meth:`_finish_trigger`) before the live source is
        ever written.

        Packet 2, second pass -- the runner honours the durable window:
        the absolute ``deadline`` handed to the trigger is the journaled
        ``invocation_window_ends_at`` minus the margin (``started_at +
        trigger timeout``): the instant by which the native call must
        have RETURNED. The owner reads its clock immediately before the
        call and refuses (:class:`_ClaimLost`, nothing invoked, no
        settlement write -- a successor's reconciliation of the durable
        start decides the intent) once that deadline has passed; the
        trigger re-reads the SAME clock immediately before spawning
        (:class:`InvocationDeadlinePassed` -> :class:`_ClaimLost`) and
        otherwise bounds the child by ``min(trigger timeout, deadline -
        now)``, killing it on expiry (``ProbeTimedOut``). Correction
        e522c4c1 packet 2: the production trigger's OS child is spawned
        by the independent ``native_supervisor`` process (:class:`
        ~hermes_orchestrator.profiles.SupervisedJsonCommand`), which
        enforces that SAME absolute deadline on its OWN clock -- so a
        predecessor paused for longer than the window after its fence
        never spawns (:class:`~hermes_orchestrator.profiles.
        SnapshotFenced` when its snapshot was already reclaimed, or
        ``InvocationDeadlinePassed`` from the supervisor itself), a
        spawned child is killed by the deadline even if THIS process
        dies first, and one paused for less than the window never has a
        child alive past the deadline -- a margin before any successor
        is admitted.

        Correction 0f0fd0fc (second pass, after the critique of
        72696b8): "a spawned child is killed by the deadline even if
        THIS process dies first" is made true by construction in
        :mod:`~hermes_orchestrator.native_supervisor` -- ONE recorded
        process group, killed unconditionally AT the absolute deadline by
        the supervisor AND by an independent watchdog, its death proven
        at group level before any outcome claims it. What reaches this
        method is therefore one of exactly three kinds of answer:

        * nothing native executed (:class:`InvocationDeadlinePassed`,
          :class:`SnapshotFenced`, :class:`SourceDriftAtLaunch`);
        * it executed and its group is PROVEN dead (a result,
          ``ProbeTimedOut``, or a plain failure) -- this owner settles;
        * UNCLASSIFIED (:class:`~hermes_orchestrator.profiles.
          DeadlineEnforcementUnproven`: the supervisor reported it could
          not prove the group dead, died without a verdict, or never
          answered within this owner's own margin) -- "an effect may
          still land": NO adoption, NO settlement (never
          ``landed=False``), the snapshot and every launch record
          RETAINED together with the durable ``unenforced.json`` marker,
          the intent left for a successor's fail-closed recovery
          (:meth:`_recover_predecessor_effect`), which stays refused
          until the recorded group is proven dead."""

        snapshot = await self._create_snapshot(source_dir, intent)
        try:
            started = self._fence_invocation(aggregate_id, token, intent, snapshot)
        except _GrantRefused:
            await self._discard_snapshot(snapshot)
            raise
        window_end = _parse_iso(started.payload.get("invocation_window_ends_at"))
        assert window_end is not None  # journaled by the fence above
        deadline = window_end - self._intent_margin
        if self._now() >= deadline:
            await self._discard_snapshot(snapshot)
            raise _ClaimLost()

        # Sol correction 7d27115f packet 1 (defense in depth, IN-PROCESS):
        # a reassignment landing in the (small) window between the
        # invocation fence above and this line would otherwise be
        # invisible until the post-adoption CAS -- by which point the
        # native turn has already run against the snapshot. Re-read the
        # LIVE source fresh, right here, and compare with what the
        # intent (and this snapshot) are bound to; the production
        # trigger (``SupervisedJsonCommand``) makes the SAME check again,
        # on its OWN clock, immediately before go -- this one is
        # the always-available backstop, including for compositions that
        # never reach a real subprocess boundary at all.
        payload = intent.payload
        expected_grant_version = payload.get("expected_source_grant_version")
        expected_account_fingerprint = payload.get("source_account_uuid_fingerprint")
        pre_launch_drift = await self._live_source_identity_drift(
            source_dir, expected_grant_version, expected_account_fingerprint
        )
        if pre_launch_drift is not None:
            self._settle_trigger_intent(
                aggregate_id,
                token,
                intent,
                started,
                landed=False,
                after_version=None,
                cause=SOURCE_DRIFT_BEFORE_TRIGGER,
            )
            await self._discard_snapshot(snapshot)
            raise _GrantRefused(
                SOURCE_IDENTITY_CHANGED,
                cause=SOURCE_DRIFT_BEFORE_TRIGGER,
                origin=pre_launch_drift,
            )

        try:
            result = await asyncio.to_thread(
                self._trigger.refresh,
                snapshot.dir,
                deadline=deadline,
                source_config_dir=source_dir,
                expect_grant_version=expected_grant_version,
                expect_account_fingerprint=expected_account_fingerprint,
            )
        except (InvocationDeadlinePassed, SnapshotFenced):
            # Nothing spawned: this owner's window has closed (or a
            # successor already reclaimed the snapshot); whoever takes
            # over after ``invocation_window_ends_at`` settles the
            # durable start from the live source. The snapshot is left
            # for that successor's own recovery pass to discard.
            raise _ClaimLost() from None
        except DeadlineEnforcementUnproven:
            # Critique C2: the OPPOSITE of the case above -- something
            # MAY have been spawned and nothing proves it dead (an
            # ``unenforced`` verdict, a supervisor that died without a
            # verdict, or this owner's own wait expiring). "An effect may
            # still land": NO adoption, NO settlement (``landed=False``
            # would be a lie a later renewal could trigger beside), and
            # the snapshot -- ``spawn.json``, ``unenforced.json``, the
            # owner marker -- is deliberately NOT discarded: it is the
            # evidence a successor's ``_recover_predecessor_effect``
            # needs to kill the recorded group and PROVE it dead before
            # it may do anything else.
            raise _ClaimLost() from None
        except SourceDriftAtLaunch:
            # Packet 1: the native supervisor's OWN re-read, IMMEDIATELY
            # BEFORE go, found the live source no longer matching --
            # the last possible instant before the native effect could
            # begin. Nothing was spawned, the live source untouched.
            # Re-derive the drift origin from the same live facts for the
            # journal (best-effort; a stable digest mismatch is reported
            # as ``credential`` when the race has already self-healed).
            drift = (
                await self._live_source_identity_drift(
                    source_dir, expected_grant_version, expected_account_fingerprint
                )
                or DRIFT_ORIGIN_CREDENTIAL
            )
            self._settle_trigger_intent(
                aggregate_id,
                token,
                intent,
                started,
                landed=False,
                after_version=None,
                cause=SOURCE_DRIFT_BEFORE_TRIGGER,
            )
            await self._discard_snapshot(snapshot)
            raise _GrantRefused(
                SOURCE_IDENTITY_CHANGED,
                cause=SOURCE_DRIFT_BEFORE_TRIGGER,
                origin=drift,
            ) from None
        except ProbeTimedOut as error:
            # Packet 6: the child was killed; the snapshot re-read
            # decides whether anything landed before that.
            failure = _GrantRefused(
                GRANT_REFRESH_FAILED,
                error_class=type(error).__name__,
                cause=error.reason,
            )
            return _Invocation(None, failure, snapshot, started)
        except Exception as error:  # journaled by class name only
            failure = _GrantRefused(
                GRANT_REFRESH_FAILED, error_class=type(error).__name__
            )
            return _Invocation(None, failure, snapshot, started)
        return _Invocation(result, None, snapshot, started)

    async def _finish_trigger(
        self,
        aggregate_id: str,
        token: str,
        intent: EventRecord,
        source_dir: Path,
        validated: _SourceIdentity,
        before_version: str | None,
        probe_started_at: datetime,
        invocation: _Invocation,
    ) -> tuple[str | None, datetime | None, _SourceIdentity]:
        """Correction e522c4c1 packet 1(c)-(f): decide whether the
        snapshot the trigger just ran against genuinely rotated, prove
        it named the expected account, and only THEN -- under a fresh
        compare-and-set against the LIVE source -- adopt it. Every
        failure settles the durable intent (never advancing the live
        source's version, whatever happened to the snapshot) and
        discards the snapshot before re-raising the typed refusal; a
        superseded owner (:class:`_ClaimLost` from
        :meth:`_settle_trigger_intent`) settles and discards nothing --
        exactly a late predecessor writing nothing."""

        snapshot = invocation.snapshot
        settle_cause: str | None = None
        after: dict[str, Any] | None = None
        after_version: str | None = None
        proven: _SourceIdentity
        try:
            if invocation.failure is not None:
                settle_cause = (
                    invocation.failure.cause or invocation.failure.error_class
                )
                raise invocation.failure
            result = invocation.result
            assert result is not None
            if result.logged_in is False:
                raise _GrantRefused(GRANT_REVOKED)
            snapshot_after = await asyncio.to_thread(self._store.read, snapshot.dir)
            if snapshot_after is None:
                raise _GrantRefused(SOURCE_STORE_UNAVAILABLE)
            if _revoked_shape(snapshot_after):
                raise _GrantRefused(GRANT_REVOKED)
            snapshot_after_version = _live_version(snapshot_after)
            snapshot_after_expires = _expires_at_datetime(snapshot_after)
            rotated = (
                snapshot_after_version is not None
                and snapshot_after_version != snapshot.before_version
                and snapshot_after_expires is not None
                and (
                    snapshot.before_expires is None
                    or snapshot_after_expires > snapshot.before_expires
                )
            )
            if not rotated:
                raise _GrantRefused(GRANT_REFRESH_FAILED)
            # Packet 1: the SAME account is proven from the SNAPSHOT'S
            # artifact -- the copy the ONE turn actually rewrote --
            # never a second paid turn, and never the live source's own
            # (untouched) artifact.
            artifact_after = await asyncio.to_thread(
                self._identity_evidence.snapshot, snapshot.dir
            )
            proven = self._prove_turn(
                validated, snapshot.artifact_before, artifact_after, probe_started_at
            )
            # Packet 1(e): CAS-adopt the snapshot's rotated credential
            # back into the live source -- a FRESH read, never the
            # stale ``before`` this attempt started with. A live source
            # that changed in the meantime is untouched; the snapshot
            # (a real, provider-side rotation) is discarded, journaled
            # for forensics, and this claim's intent is abandoned.
            #
            # INFRA-406: this adoption is THE one runtime write a stored
            # login (a canonical source) ever receives, so what it
            # compares is the whole validated source, not the access
            # version alone: the live store must still hold exactly the
            # grant the snapshot copied (refresh grant included) AND its
            # login artifact must still name the account UUID the alias
            # is bound to (:meth:`_live_source_identity_drift`, the same
            # check that fences the invocation). And only a COMPLETE
            # credential is adopted -- the account's own login as its own
            # native refresh left it -- never an access-only mirror.
            if not _credential_complete(snapshot_after):
                settle_cause = "rotated_credential_incomplete"
                raise _GrantRefused(
                    GRANT_REFRESH_FAILED, cause="rotated_credential_incomplete"
                )
            drifted = await self._live_source_identity_drift(
                source_dir, snapshot.grant_version, validated.account_uuid_fingerprint
            )
            if drifted is not None:
                self._journal_trigger_effect_discarded(
                    aggregate_id,
                    token,
                    intent,
                    snapshot,
                    snapshot_after_version,
                    _grant_version(snapshot_after),
                )
                settle_cause = "changed_after_trigger"
                raise _GrantRefused(
                    SOURCE_IDENTITY_CHANGED, cause="changed_after_trigger"
                )
            adopt_key = self._adoption_credential_key(intent.event_id)
            await self._call_store_mutator(
                self._store.preserve, snapshot.dir, adopt_key
            )
            await self._call_store_mutator(
                self._store.restore_preserved, source_dir, adopt_key
            )
            await self._call_store_mutator(self._store.delete_preserved, adopt_key)
            after = await asyncio.to_thread(self._store.read, source_dir)
            after_version = _live_version(after) if after is not None else None
            landed = after_version is not None and after_version != before_version
            if not landed:
                raise _GrantRefused(GRANT_REFRESH_FAILED)
        except _GrantRefused as refused:
            settle_cause = settle_cause or refused.cause or refused.error_class
            self._settle_trigger_intent(
                aggregate_id,
                token,
                intent,
                invocation.started,
                landed=False,
                after_version=after_version,
                cause=settle_cause,
            )
            await self._discard_snapshot(snapshot)
            raise
        self._settle_trigger_intent(
            aggregate_id,
            token,
            intent,
            invocation.started,
            landed=True,
            after_version=after_version,
            cause=None,
        )
        await self._discard_snapshot(snapshot)
        # ``landed`` (checked above, inside the try) is only ever True
        # when ``after`` is a non-``None`` read with an advanced
        # version, so this is never reached with an unusable ``after``.
        assert after is not None
        after_expires = _expires_at_datetime(after)
        return after_version, after_expires, proven

    async def _refresh_seat(self, seat: _Seat) -> SeatOutcome:
        if open_switch_for_cell(self._database, seat.cell_id) is not None:
            return seat.outcome(SWITCH_OPEN)
        # INFRA-388: this module's own assertion that no canonical store
        # is ever written through it -- the one write it delegates
        # targets the SEAT's directory, which must not be (or lie in) a
        # registered canonical directory. Zero writes, typed per seat.
        seat_dir = self._profiles.get(seat.seat_alias).config_dir
        if self._accounts.kind_of(seat_dir) == "canonical":
            return seat.outcome(CANONICAL_STORE_PROTECTED)
        try:
            outcome = await self._switches.refresh_mirror(seat.switch_id)
        except AccountSwitchRefused as refused:
            return seat.outcome(refused.reason)
        except ValueError:
            # ``refresh_mirror``'s one bare ValueError: unknown switch id.
            return seat.outcome(UNKNOWN_SWITCH)
        return seat.outcome(outcome.phase, replay=outcome.replay)

    # -- claim / fence / release (the lead_rotation._claim_attempt idiom)

    def _owner(self) -> dict[str, Any]:
        return {
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "session": self._owner_session,
        }

    def _claim(
        self,
        aggregate_id: str,
        *,
        label: str,
        destination_kind: str,
        destination_alias: str,
        source_dir: Path,
        seats: list[_Seat],
    ) -> tuple[str | None, str | None]:
        """Atomically claim exclusive renewal ownership of one grant.

        Inside ONE ``BEGIN IMMEDIATE`` transaction: an unsettled
        ``trigger_intended`` whose ``invocation_deadline`` has not
        passed refuses EVERY claim and takeover (``(None,
        "trigger_pending")``, zero writes -- packet 4 of b1781394: an
        invocation may still begin or land under it); an unsettled
        intent with a ``trigger_started`` row whose
        ``invocation_window_ends_at`` has not passed likewise refuses
        (``(None, "trigger_started")``, zero writes -- correction
        92bae938 packet 2: the predecessor passed its final fence and
        can still resume into the external call; the deadline passing
        proves nothing about that); then the newest
        OPEN ownership event (``claimed``/``takeover``/``renewed`` not
        closed by a later ``released``) is read; none -> append the
        claim; a LIVE owner (its journaled ``expires_at`` is still ahead
        of now, or unparseable -- fail closed) -> refuse, nothing
        written; an EXPIRED owner -> the takeover CAS (NOT-EXISTS guard
        on a later takeover) appends exactly one takeover among any
        number of concurrent adopters. Returns ``(claim token, None)``
        or ``(None, cause)``."""

        now = self._now()
        token = uuid.uuid4().hex
        payload = {
            "claim_token": token,
            "expires_at": (now + self._claim_ttl).isoformat(),
            "owner": self._owner(),
            "account_fingerprint": label,
            "destination_kind": destination_kind,
            "destination_alias": destination_alias,
            "source_config_dir_fingerprint": _config_dir_fingerprint(source_dir),
            "seat_aliases": [seat.seat_alias for seat in seats],
            "switch_ids": [seat.switch_id for seat in seats],
        }
        with self._database.transaction() as connection:
            pending = _pending_trigger_intent(connection, aggregate_id)
            if pending is not None:
                started = _trigger_start_of(
                    connection, aggregate_id, str(pending["event_id"])
                )
                if started is not None:
                    window_end = _parse_iso(
                        _payload(started["payload_json"]).get(
                            "invocation_window_ends_at"
                        )
                    )
                    if window_end is None or now < window_end:
                        return None, TRIGGER_STARTED
                else:
                    deadline = _parse_iso(
                        _payload(pending["payload_json"]).get("invocation_deadline")
                    )
                    if deadline is None or now < deadline:
                        return None, TRIGGER_PENDING
            owner = _newest_open_claim(connection, aggregate_id)
            if owner is None:
                self._events.append(
                    connection,
                    EventInput(
                        event_type=_CLAIMED,
                        aggregate_type=AGGREGATE_TYPE,
                        aggregate_id=aggregate_id,
                        payload=payload,
                    ),
                )
                return token, None
            owner_sequence = int(owner["sequence"])
            owner_payload = _payload(owner["payload_json"])
            owner_expires = _parse_iso(owner_payload.get("expires_at"))
            if owner_expires is None or now < owner_expires:
                return None, None
            taken = connection.execute(
                "SELECT 1 FROM events WHERE event_type = ? "
                "AND aggregate_type = ? AND aggregate_id = ? "
                "AND sequence > ? LIMIT 1",
                (_TAKEOVER, AGGREGATE_TYPE, aggregate_id, owner_sequence),
            ).fetchone()
            if taken is not None:
                return None, None
            self._events.append(
                connection,
                EventInput(
                    event_type=_TAKEOVER,
                    aggregate_type=AGGREGATE_TYPE,
                    aggregate_id=aggregate_id,
                    payload={
                        **payload,
                        "supersedes_sequence": owner_sequence,
                        "supersedes_token": owner_payload.get("claim_token"),
                    },
                ),
            )
        return token, None

    def _assert_owner(
        self, connection: Any, aggregate_id: str, token: str, now: datetime
    ) -> datetime:
        """The ownership CAS every fence and settlement runs inside the
        caller's ``BEGIN IMMEDIATE``: the newest open ownership event
        must carry THIS ``token`` and an unexpired lease, else
        :class:`_ClaimLost`. Returns the lease expiry."""

        owner = _newest_open_claim(connection, aggregate_id)
        if owner is None:
            raise _ClaimLost()
        payload = _payload(owner["payload_json"])
        if payload.get("claim_token") != token:
            raise _ClaimLost()
        expires = _parse_iso(payload.get("expires_at"))
        if expires is None or now >= expires:
            raise _ClaimLost()
        return expires

    def _fence(
        self,
        aggregate_id: str,
        token: str,
        needed: timedelta,
        *,
        intent: Mapping[str, Any] | None = None,
    ) -> EventRecord | None:
        """Packet 4 -- THE ownership fence every external effect passes
        immediately before it runs. Inside ONE ``BEGIN IMMEDIATE``: the
        newest open ownership event must carry THIS ``token`` and an
        unexpired lease (else :class:`_ClaimLost`: taken over, released,
        or expired -- an expired owner never continues, even when nobody
        has taken over yet). When the lease has less than ``needed``
        (the effect's own bound) left, it is renewed in the same
        transaction: ``credential_renewal.renewed`` with ``expires_at =
        now + TTL`` under the same token, so the effect can never outlive
        the lease that fences it.

        With ``intent`` (the trigger, correction b1781394 packet 4) the
        SAME transaction journals ``credential_renewal.trigger_intended``
        carrying that payload plus ``claim_token``, ``owner`` and the
        ``invocation_deadline`` (``now + needed + margin``); the record
        is returned so the invocation fence and the settlement can name
        it."""

        now = self._now()
        with self._database.transaction() as connection:
            expires = self._assert_owner(connection, aggregate_id, token, now)
            if expires - now < needed:
                self._events.append(
                    connection,
                    EventInput(
                        event_type=_RENEWED,
                        aggregate_type=AGGREGATE_TYPE,
                        aggregate_id=aggregate_id,
                        payload={
                            "claim_token": token,
                            "expires_at": (now + self._claim_ttl).isoformat(),
                            "previous_expires_at": expires.isoformat(),
                            "needed_seconds": needed.total_seconds(),
                            "owner": self._owner(),
                        },
                    ),
                )
            if intent is None:
                return None
            return self._events.append(
                connection,
                EventInput(
                    event_type=_TRIGGER_INTENDED,
                    aggregate_type=AGGREGATE_TYPE,
                    aggregate_id=aggregate_id,
                    payload={
                        **dict(intent),
                        "claim_token": token,
                        "owner": self._owner(),
                        "intended_at": now.isoformat(),
                        "invocation_deadline": (
                            now + needed + self._intent_margin
                        ).isoformat(),
                    },
                ),
            )

    def _fence_invocation(
        self,
        aggregate_id: str,
        token: str,
        intent: EventRecord,
        snapshot: _Snapshot,
    ) -> EventRecord:
        """Packet 4 (b1781394): the LAST statement before the subprocess
        runner. Inside one ``BEGIN IMMEDIATE`` (serialized against any
        concurrent takeover): this owner still holds the claim with an
        unexpired lease, ``intent`` is still THE unsettled trigger
        intent of the grant, no ``trigger_started`` names it yet (an
        invocation starts at most once), and a full trigger run
        (``trigger timeout``) still fits before its
        ``invocation_deadline``. Anything else is :class:`_ClaimLost`
        -- nothing is invoked, nothing written.

        Correction e522c4c1 packet 1: ``snapshot`` -- the private,
        intent-scoped COPY of the source (:meth:`_create_snapshot`) --
        IS the fresh passive re-read: its own grant version and account
        UUID fingerprint are what get compared with what the intent was
        bound to, never a second, separate read of the live source. In
        the same transaction they are compared with the durable
        alias-binding row (re-read here, on this connection), the
        grant version (``_grant_version``: access version, refresh-grant
        presence and digest) and the artifact's account UUID
        fingerprint. The first drift (in that order)
        settles the intent ``trigger_abandoned`` (cause
        ``source_drift_before_trigger``, ``origin``) IN THIS TRANSACTION
        and, once it has committed, raises the typed
        ``source_identity_changed`` refusal: zero native calls, zero
        store writes, zero mirror writes. Closed residual (correction
        e522c4c1): the snapshot's OWN copy -- taken by
        :meth:`_create_snapshot`, immediately before this call -- is
        what gets compared, so there is no longer a separate "live
        source read" whose staleness this fence could fail to see; a
        reauthentication landing between the ORIGINAL validated read
        and the snapshot's copy shows up as drift right here (the copy
        itself would carry the reassigned grant), and one landing AFTER
        the copy cannot affect it at all -- it is instead caught by the
        post-adoption compare-and-set (:meth:`_finish_trigger`), which
        now is what ``changed_after_trigger`` means: drift discovered
        between a snapshot that DID rotate and the live source it is
        about to be adopted into, never a residual gap in this fence.

        Packet 2: when nothing drifted, the SAME transaction journals
        ``credential_renewal.trigger_started`` -- the durable invocation
        start (``invocation_epoch``, ``started_at``,
        ``invocation_window_ends_at = started_at + trigger timeout +
        margin``) that a takeover must wait out -- carrying the
        snapshot's directory and its verified grant-version digest, so
        the effect state is explainable from the journal alone -- and
        returns it."""

        now = self._now()
        drift: str | None = None
        payload = intent.payload
        with self._database.transaction() as connection:
            self._assert_owner(connection, aggregate_id, token, now)
            pending = _pending_trigger_intent(connection, aggregate_id)
            if pending is None or str(pending["event_id"]) != intent.event_id:
                raise _ClaimLost()
            if _trigger_start_of(connection, aggregate_id, intent.event_id) is not None:
                raise _ClaimLost()
            deadline = _parse_iso(
                _payload(pending["payload_json"]).get("invocation_deadline")
            )
            if deadline is None or now + self._trigger_budget > deadline:
                raise _ClaimLost()
            drift = _source_drift(
                connection,
                payload,
                snapshot.grant_version,
                snapshot.account_uuid_fingerprint,
            )
            if drift is not None:
                self._events.append(
                    connection,
                    EventInput(
                        event_type=_TRIGGER_ABANDONED,
                        aggregate_type=AGGREGATE_TYPE,
                        aggregate_id=aggregate_id,
                        payload={
                            "claim_token": token,
                            "intent_event_id": intent.event_id,
                            "intent_claim_token": token,
                            "expected_source_version": payload.get(
                                "expected_source_version"
                            ),
                            "source_credential_version_after": snapshot.before_version,
                            "reconciled": False,
                            "cause": SOURCE_DRIFT_BEFORE_TRIGGER,
                            "origin": drift,
                            "owner": self._owner(),
                        },
                    ),
                )
            else:
                epoch = 1 + _count_trigger_starts(connection, aggregate_id)
                invocation_window_ends_at = (
                    now + self._trigger_budget + self._intent_margin
                )
                started = self._events.append(
                    connection,
                    EventInput(
                        event_type=_TRIGGER_STARTED,
                        aggregate_type=AGGREGATE_TYPE,
                        aggregate_id=aggregate_id,
                        payload={
                            "claim_token": token,
                            "intent_event_id": intent.event_id,
                            "invocation_epoch": epoch,
                            "expected_source_version": payload.get(
                                "expected_source_version"
                            ),
                            "expected_source_grant_version": payload.get(
                                "expected_source_grant_version"
                            ),
                            "source_account_uuid_fingerprint": payload.get(
                                "source_account_uuid_fingerprint"
                            ),
                            "started_at": now.isoformat(),
                            "invocation_window_ends_at": (
                                invocation_window_ends_at.isoformat()
                            ),
                            "trigger_timeout_seconds": (
                                self._trigger_budget.total_seconds()
                            ),
                            # Packet 1(c): the snapshot path (fingerprinted,
                            # never the raw path -- it embeds the state
                            # directory) and its VERIFIED digest, so the
                            # effect state is explainable without a live
                            # filesystem to inspect.
                            "snapshot_directory_fingerprint": (
                                _config_dir_fingerprint(snapshot.dir)
                            ),
                            "snapshot_grant_version": snapshot.grant_version,
                            # Sol correction 7d27115f packet 2: whether
                            # THIS intent's invocation is expected to
                            # leave durable launch evidence at all -- a
                            # trigger whose composed command exposes
                            # ``run_json_until`` (a real
                            # ``SupervisedJsonCommand``-backed launcher)
                            # always writes ``launch.json`` before ANY
                            # OS spawn is even attempted, so a successor
                            # finding none must fail closed on the
                            # journaled owner's liveness; one composing a
                            # plain ``JsonCommand`` (every fake, and
                            # ``SubprocessJsonCommand``) never launches a
                            # separate OS process at all, so "no launch
                            # evidence" there is exactly "nothing was
                            # spawned", as always.
                            "launch_evidence_expected": (
                                self._trigger_uses_supervised_launch()
                            ),
                            "owner": self._owner(),
                        },
                    ),
                )
                # Sol correction c7fe139d packet 1: THE durable
                # invocation fence, inserted in the SAME ``BEGIN
                # IMMEDIATE`` as ``trigger_started`` above -- they commit
                # or roll back together, so a reader can never observe
                # the durable start without the fence that protects it,
                # or the fence without the start it protects. Every
                # OTHER Hermes-side writer that can reassign the alias
                # binding, the grant version, the account fingerprint or
                # the config-directory identity this invocation was just
                # validated against (``account_switch.
                # _journal_alias_binding``, ``AccountSwitch.
                # _assert_writable_seat_store``) checks this row, on its
                # OWN connection inside its OWN transaction, before its
                # own write -- making such a reassignment atomically
                # impossible while this row is ``active`` and unexpired,
                # not merely unlikely under timing.
                connection.execute(
                    "INSERT INTO credential_invocation_fences ("
                    "fence_id, aggregate_id, intent_event_id, alias_kind, "
                    "alias, source_config_dir_fingerprint, "
                    "binding_sequence, expected_grant_version, "
                    "expected_account_fingerprint, claim_token, "
                    "started_at, expires_at, state) VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')",
                    (
                        uuid.uuid4().hex,
                        aggregate_id,
                        intent.event_id,
                        payload.get("destination_kind"),
                        payload.get("destination_alias"),
                        payload.get("source_config_dir_fingerprint"),
                        payload.get("source_binding_sequence"),
                        payload.get("expected_source_grant_version"),
                        payload.get("source_account_uuid_fingerprint"),
                        token,
                        now.isoformat(),
                        invocation_window_ends_at.isoformat(),
                    ),
                )
        if drift is not None:
            raise _GrantRefused(
                SOURCE_IDENTITY_CHANGED, cause=SOURCE_DRIFT_BEFORE_TRIGGER, origin=drift
            )
        return started

    @staticmethod
    def _release_invocation_fence(connection: Any, intent_event_id: str) -> None:
        """Sol correction c7fe139d packet 1: the counterpart of the
        insert in :meth:`_fence_invocation` -- marks this intent's
        durable invocation fence ``released`` in the SAME transaction
        that settles the intent it protected (``trigger_landed`` or
        ``trigger_abandoned``, whether settled by the owner itself in
        :meth:`_settle_trigger_intent` or by a successor reconciling a
        predecessor's leftover start in
        :meth:`_reconcile_pending_trigger`). A no-op (``UPDATE`` matches
        zero rows) when no fence was ever inserted for this intent --
        the drift branch of :meth:`_fence_invocation` settles
        ``trigger_abandoned`` for an intent that never reached the
        fence insert at all."""

        connection.execute(
            "UPDATE credential_invocation_fences SET state = 'released' "
            "WHERE intent_event_id = ? AND state = 'active'",
            (intent_event_id,),
        )

    def _settle_trigger_intent(
        self,
        aggregate_id: str,
        token: str,
        intent: EventRecord,
        started: EventRecord,
        *,
        landed: bool,
        after_version: str | None,
        cause: str | None,
    ) -> None:
        """The owner settles its own intent from the LIVE source
        version, in one ``BEGIN IMMEDIATE`` under the ownership CAS:
        ``trigger_landed`` when the version advanced past the intent's
        expected version (whatever the runner reported), else
        ``trigger_abandoned`` (``cause``: the runner's failure code or
        ``not_rotated``). A superseded owner settles nothing
        (:class:`_ClaimLost`): its successor settles the intent -- and a
        predecessor that returns LATE from the external call (correction
        92bae938 packet 2) is exactly such an owner: it never writes a
        mirror. The row names the ``trigger_started`` it settles."""

        now = self._now()
        with self._database.transaction() as connection:
            self._assert_owner(connection, aggregate_id, token, now)
            self._release_invocation_fence(connection, intent.event_id)
            self._events.append(
                connection,
                EventInput(
                    event_type=_TRIGGER_LANDED if landed else _TRIGGER_ABANDONED,
                    aggregate_type=AGGREGATE_TYPE,
                    aggregate_id=aggregate_id,
                    payload={
                        "claim_token": token,
                        "intent_event_id": intent.event_id,
                        "intent_claim_token": token,
                        "started_event_id": started.event_id,
                        "invocation_epoch": started.payload.get("invocation_epoch"),
                        "expected_source_version": intent.payload.get(
                            "expected_source_version"
                        ),
                        "source_credential_version_after": after_version,
                        "reconciled": False,
                        "cause": cause if landed or cause else "not_rotated",
                        "owner": self._owner(),
                    },
                ),
            )

    def _journal_trigger_effect_discarded(
        self,
        aggregate_id: str,
        token: str,
        intent: EventRecord,
        snapshot: _Snapshot,
        snapshot_after_version: str | None,
        snapshot_after_grant_version: str | None,
    ) -> None:
        """Correction e522c4c1 packet 1(e): the snapshot's turn DID
        rotate a real, provider-side grant, but the live source changed
        between the snapshot's own copy and the adoption
        compare-and-set -- the rotation is never written back. Journaled
        by DIGEST only (:func:`~hermes_orchestrator.account_switch.
        _grant_version`/version markers -- never a token) so the
        provider-side rotation stays explainable from the journal
        alone -- ``snapshot_grant_version_before`` is what the intent
        was bound to, ``snapshot_grant_version_after`` is what the ONE
        turn actually produced on the snapshot. Under the same
        ownership CAS every other effect fact uses; a superseded owner
        journals nothing here either."""

        now = self._now()
        with self._database.transaction() as connection:
            self._assert_owner(connection, aggregate_id, token, now)
            self._events.append(
                connection,
                EventInput(
                    event_type=_TRIGGER_EFFECT_DISCARDED,
                    aggregate_type=AGGREGATE_TYPE,
                    aggregate_id=aggregate_id,
                    payload={
                        "claim_token": token,
                        "intent_event_id": intent.event_id,
                        "snapshot_grant_version_before": snapshot.grant_version,
                        "snapshot_grant_version_after": snapshot_after_grant_version,
                        "snapshot_account_uuid_fingerprint": (
                            snapshot.account_uuid_fingerprint
                        ),
                        "snapshot_credential_version_after": snapshot_after_version,
                        "cause": "changed_after_trigger",
                        "owner": self._owner(),
                    },
                ),
            )

    async def _reconcile_pending_trigger(
        self, aggregate_id: str, token: str, live_version: str | None
    ) -> str | None:
        """A successor settles a predecessor's unsettled intent FIRST
        (its deadline -- or, for a STARTED intent, its invocation
        window -- has passed, or the claim could not have been taken):
        in one ``BEGIN IMMEDIATE`` under the ownership CAS the live
        source version is compared with the intent's expected version
        -- advanced -> ``trigger_landed`` on the predecessor's behalf
        (``reconciled: true``; the caller never triggers again under
        this claim), unchanged -> ``trigger_abandoned`` (cause
        ``predecessor_effect_absent`` for an intent that never started,
        ``predecessor_start_abandoned`` -- correction 92bae938 packet 2
        -- for one whose ``trigger_started`` window elapsed without the
        source advancing). The row names the start it settles. Returns
        ``"landed"``, ``"abandoned"`` or ``None`` (nothing pending).

        Correction e522c4c1 packet 2(c)/(d): before deciding anything,
        prove a predecessor's STARTED invocation can no longer begin or
        land (:meth:`_recover_predecessor_effect` -- kill its recorded
        process group and prove it dead, remove its snapshot's ``.owner``
        fence under the lock so even a very late resume refuses to
        spawn). The snapshot itself is discarded only after the
        settlement below has committed.
        Harmless when nothing is pending or nothing ever started.

        Sol correction 7d27115f, post-submission fix (CRITICAL 2):
        ``_recover_predecessor_effect`` calls ``profiles.
        recover_predecessor_launch``, which can legitimately block for
        several real seconds (a bounded ``LOCK_NB`` poll, a verified
        kill, then a retry poll -- see that function's docstring). Run
        on the event loop unguarded, that multi-second bound would
        freeze every other coroutine the daemon is running for the
        duration. ``_recover_predecessor_effect`` is itself ``async``
        and moves ONLY that call to a worker thread
        (``asyncio.to_thread``) internally -- its own ``self._database``
        reads stay direct, since a ``sqlite3`` connection may only ever
        be used on the thread that created it."""

        await self._recover_predecessor_effect(aggregate_id, token)
        now = self._now()
        with self._database.transaction() as connection:
            self._assert_owner(connection, aggregate_id, token, now)
            pending = _pending_trigger_intent(connection, aggregate_id)
            if pending is None:
                return None
            payload = _payload(pending["payload_json"])
            if payload.get("claim_token") == token:
                return None
            started = _trigger_start_of(
                connection, aggregate_id, str(pending["event_id"])
            )
            started_payload = (
                _payload(started["payload_json"]) if started is not None else {}
            )
            expected = payload.get("expected_source_version")
            landed = live_version is not None and live_version != expected
            if landed:
                cause = "predecessor_effect_landed"
            elif started is not None:
                cause = "predecessor_start_abandoned"
            else:
                cause = "predecessor_effect_absent"
            self._release_invocation_fence(connection, str(pending["event_id"]))
            self._events.append(
                connection,
                EventInput(
                    event_type=_TRIGGER_LANDED if landed else _TRIGGER_ABANDONED,
                    aggregate_type=AGGREGATE_TYPE,
                    aggregate_id=aggregate_id,
                    payload={
                        "claim_token": token,
                        "intent_event_id": str(pending["event_id"]),
                        "intent_claim_token": payload.get("claim_token"),
                        "started_event_id": (
                            str(started["event_id"]) if started is not None else None
                        ),
                        "invocation_epoch": started_payload.get("invocation_epoch"),
                        "expected_source_version": expected,
                        "source_credential_version_after": live_version,
                        "reconciled": True,
                        "cause": cause,
                        "owner": self._owner(),
                    },
                ),
            )
            settled_started_intent = (
                str(pending["event_id"]) if started is not None else None
            )
        if settled_started_intent is not None:
            # Only AFTER the settlement has committed: until then the
            # predecessor's launch evidence must survive a replay (see
            # :meth:`_recover_predecessor_effect`). A crash right here
            # leaves a settled intent's directory to the orphan sweep.
            await self._discard_snapshot_dir(settled_started_intent)
        return "landed" if landed else "abandoned"

    def _journal_completed(
        self,
        aggregate_id: str,
        token: str,
        *,
        label: str,
        destination_kind: str,
        destination_alias: str,
        source_dir: Path,
        before_version: str | None,
        after_version: str | None,
        before_expires: datetime | None,
        after_expires: datetime | None,
        trigger_invoked: bool,
        proven: _SourceIdentity | None,
        outcomes: list[SeatOutcome],
    ) -> bool:
        """``completed`` + ``released`` in one transaction under the
        ownership CAS. ``False`` (zero writes) when the claim was taken
        over underneath this owner."""

        payload = {
            "claim_token": token,
            "account_fingerprint": label,
            "destination_kind": destination_kind,
            "destination_alias": destination_alias,
            "source_config_dir_fingerprint": _config_dir_fingerprint(source_dir),
            "source_account_uuid_fingerprint": (
                proven.account_uuid_fingerprint if proven is not None else None
            ),
            "source_credential_version_before": before_version,
            "source_credential_version_after": after_version,
            "source_expires_at_before": _iso(before_expires),
            "source_expires_at_after": _iso(after_expires),
            "trigger_invoked": trigger_invoked,
            "seats": [
                {
                    "seat_alias": seat.seat_alias,
                    "switch_id": seat.switch_id,
                    "outcome": seat.outcome,
                    "replay": seat.replay,
                }
                for seat in outcomes
            ],
        }
        return self._journal_and_release(aggregate_id, token, _COMPLETED, payload)

    def _journal_refusal(
        self,
        aggregate_id: str,
        token: str,
        refused: _GrantRefused,
        *,
        label: str,
        destination_kind: str,
        destination_alias: str,
        source_dir: Path,
        before_version: str | None,
        before_expires: datetime | None,
        trigger_invoked: bool,
        proven: _SourceIdentity | None,
    ) -> bool:
        payload = {
            "claim_token": token,
            "account_fingerprint": label,
            "destination_kind": destination_kind,
            "destination_alias": destination_alias,
            "source_config_dir_fingerprint": _config_dir_fingerprint(source_dir),
            "source_account_uuid_fingerprint": (
                proven.account_uuid_fingerprint if proven is not None else None
            ),
            "reason": refused.reason,
            "cause": refused.cause,
            "origin": refused.origin,
            "error_class": refused.error_class,
            "source_credential_version_before": before_version,
            "source_expires_at_before": _iso(before_expires),
            "trigger_invoked": trigger_invoked,
        }
        return self._journal_and_release(
            aggregate_id, token, f"credential_renewal.{refused.reason}", payload
        )

    def _journal_and_release(
        self, aggregate_id: str, token: str, event_type: str, payload: dict[str, Any]
    ) -> bool:
        with self._database.transaction() as connection:
            owner = _newest_open_claim(connection, aggregate_id)
            if owner is None or _payload(owner["payload_json"]).get("claim_token") != (
                token
            ):
                return False
            self._events.append(
                connection,
                EventInput(
                    event_type=event_type,
                    aggregate_type=AGGREGATE_TYPE,
                    aggregate_id=aggregate_id,
                    payload=payload,
                ),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type=_RELEASED,
                    aggregate_type=AGGREGATE_TYPE,
                    aggregate_id=aggregate_id,
                    payload={"claim_token": token, "after": event_type},
                ),
            )
        return True


# --------------------------------------------------------------------------
# Pure reads / helpers
# --------------------------------------------------------------------------


def _aggregate_id(
    destination_kind: str, destination_alias: str, source_dir: Path
) -> str:
    """Packet 4: the durable grant identity is the SOURCE STORE --
    ``(kind, alias, config-dir fingerprint)`` -- independent of which
    account-fingerprint representation any ``bound`` row carries."""

    return (
        f"credential_grant:{destination_kind}:{destination_alias}:"
        f"{_config_dir_fingerprint(source_dir)}"
    )


def _display_fingerprint(seats: list[_Seat]) -> str:
    """The report label for a grant: a UUID fingerprint when any of its
    rows carries one, else the legacy representation."""

    for seat in seats:
        if seat.account_uuid_fingerprint:
            return seat.account_uuid_fingerprint
    return seats[0].fingerprint if seats else ""


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _payload(payload_json: object) -> dict[str, Any]:
    try:
        value = json.loads(str(payload_json))
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _revoked_shape(credential: Mapping[str, Any]) -> bool:
    """The blanked shape a native logout/refresh failure leaves behind:
    neither an access nor a refresh token."""

    return not credential.get("accessToken") and not credential.get("refreshToken")


def _newest_open_claim(connection: Any, aggregate_id: str) -> Any:
    """The newest OPEN ownership event for ``aggregate_id`` -- one not
    closed by a LATER ``credential_renewal.released`` -- or ``None``."""

    return connection.execute(
        "SELECT sequence, occurred_at, payload_json FROM events "
        f"WHERE event_type IN ({_OWNERSHIP_PLACEHOLDERS}) "
        "AND aggregate_type = ? AND aggregate_id = ? AND NOT EXISTS ("
        "SELECT 1 FROM events AS closed "
        "WHERE closed.event_type = ? AND closed.aggregate_type = ? "
        "AND closed.aggregate_id = ? AND closed.sequence > events.sequence) "
        "ORDER BY sequence DESC LIMIT 1",
        (
            *_OWNERSHIP_EVENT_TYPES,
            AGGREGATE_TYPE,
            aggregate_id,
            _RELEASED,
            AGGREGATE_TYPE,
            aggregate_id,
        ),
    ).fetchone()


def _pending_trigger_intent(connection: Any, aggregate_id: str) -> Any:
    """Packet 4 (b1781394): the newest ``credential_renewal.trigger_intended``
    for ``aggregate_id`` that no ``trigger_landed``/``trigger_abandoned``
    row names by ``intent_event_id`` -- an invocation that may still
    begin or land -- or ``None``."""

    return connection.execute(
        "SELECT sequence, event_id, payload_json FROM events "
        "WHERE event_type = ? AND aggregate_type = ? AND aggregate_id = ? "
        "AND NOT EXISTS (SELECT 1 FROM events AS settled "
        "WHERE settled.event_type IN (?, ?) AND settled.aggregate_type = ? "
        "AND settled.aggregate_id = ? "
        "AND json_extract(settled.payload_json, '$.intent_event_id') "
        "= events.event_id) "
        "ORDER BY sequence DESC LIMIT 1",
        (
            _TRIGGER_INTENDED,
            AGGREGATE_TYPE,
            aggregate_id,
            *_TRIGGER_SETTLED_TYPES,
            AGGREGATE_TYPE,
            aggregate_id,
        ),
    ).fetchone()


def _trigger_start_of(connection: Any, aggregate_id: str, intent_event_id: str) -> Any:
    """Correction 92bae938 packet 2: the ``credential_renewal.trigger_started``
    row naming ``intent_event_id`` (at most one exists per intent), or
    ``None`` when the intent's invocation never passed its final
    fence."""

    return connection.execute(
        "SELECT sequence, event_id, payload_json FROM events "
        "WHERE event_type = ? AND aggregate_type = ? AND aggregate_id = ? "
        "AND json_extract(payload_json, '$.intent_event_id') = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (_TRIGGER_STARTED, AGGREGATE_TYPE, aggregate_id, intent_event_id),
    ).fetchone()


def _count_trigger_starts(connection: Any, aggregate_id: str) -> int:
    """The number of invocations ever started on ``aggregate_id`` --
    the next start's ``invocation_epoch`` is one more."""

    row = connection.execute(
        "SELECT count(*) FROM events WHERE event_type = ? "
        "AND aggregate_type = ? AND aggregate_id = ?",
        (_TRIGGER_STARTED, AGGREGATE_TYPE, aggregate_id),
    ).fetchone()
    return int(row[0]) if row is not None else 0


def _source_drift(
    connection: Any,
    intent: Mapping[str, Any],
    snapshot_grant_version: str | None,
    snapshot_account_uuid_fingerprint: str | None,
) -> str | None:
    """Correction e522c4c1 packet 1: the first bound fact of ``intent``
    the credential SNAPSHOT (:meth:`CredentialRenewal._create_snapshot`
    -- the fresh passive re-read, now a real copy rather than a second
    separate read of the live source) no longer satisfies, in this
    fixed order -- ``alias_binding`` (the newest ``account_alias.bound``
    row of the source ``(kind, alias)``, read on the fence's own
    connection, is not the row validated), ``credential``
    (``_grant_version`` of the snapshot's own copy differs: token
    rotated or replaced, refresh grant removed or swapped, source
    unreadable at snapshot time), ``login_artifact`` (the snapshot's
    copy of the login artifact names another account, or none) -- or
    ``None`` when the snapshot is exactly as validated."""

    binding = _latest_alias_binding(
        connection,
        str(intent.get("destination_kind")),
        str(intent.get("destination_alias")),
    )
    expected_sequence = intent.get("source_binding_sequence")
    live_sequence = int(binding.sequence) if binding is not None else None
    if live_sequence != (
        int(expected_sequence) if expected_sequence is not None else None
    ):
        return DRIFT_ORIGIN_ALIAS_BINDING
    if snapshot_grant_version != intent.get("expected_source_grant_version"):
        return DRIFT_ORIGIN_CREDENTIAL
    if snapshot_account_uuid_fingerprint != intent.get(
        "source_account_uuid_fingerprint"
    ):
        return DRIFT_ORIGIN_LOGIN_ARTIFACT
    return None


def _bound_seats(executor: Any, project_key: str | None) -> list[_Seat]:
    """Every seat alias's NEWEST ``account_switch.bound`` (sequence-
    ascending scan, later row wins), joined to its switch's ``begun``
    row for the cell, and to ``project_cells`` for the project filter.
    Carries BOTH fingerprint representations a row may hold
    (``account_uuid_fingerprint`` from INFRA-388 B2 on, the legacy
    ``account_fingerprint``); packet 4: neither is the grant identity.
    INFRA-388: carries the row's ``destination_kind`` (``seat`` when
    absent -- every row written before slices A+B is a seat-sourced
    mirror)."""

    rows = executor.execute(
        "SELECT bound.aggregate_id AS switch_id, bound.payload_json AS bound_json, "
        "begun.payload_json AS begun_json FROM events AS bound "
        "JOIN events AS begun ON begun.aggregate_type = 'account_switch' "
        "AND begun.aggregate_id = bound.aggregate_id "
        "AND begun.event_type = 'account_switch.begun' "
        "WHERE bound.event_type = 'account_switch.bound' "
        "ORDER BY bound.sequence"
    ).fetchall()
    latest: dict[str, _Seat] = {}
    for row in rows:
        bound = _payload(row["bound_json"])
        begun = _payload(row["begun_json"])
        seat_alias = bound.get("seat_alias")
        destination_alias = bound.get("destination_alias")
        uuid_fingerprint = bound.get("account_uuid_fingerprint")
        fingerprint = bound.get("account_fingerprint")
        if not seat_alias or not destination_alias:
            continue
        if not uuid_fingerprint and not fingerprint:
            continue
        version = bound.get("credential_version")
        latest[str(seat_alias)] = _Seat(
            seat_alias=str(seat_alias),
            switch_id=str(row["switch_id"]),
            cell_id=str(begun.get("cell_id") or ""),
            destination_alias=str(destination_alias),
            account_uuid_fingerprint=(
                str(uuid_fingerprint) if uuid_fingerprint else None
            ),
            account_fingerprint=str(fingerprint) if fingerprint else None,
            mirrored_version=str(version) if version else None,
            destination_kind=str(bound.get("destination_kind") or "seat"),
        )
    if project_key is None:
        return list(latest.values())
    selected: list[_Seat] = []
    for seat in latest.values():
        # INFRA-537: a Reviewer seat has no cell row; its project is
        # named by its deterministic cell id.
        if seat.cell_id == reviewer_seat_cell_id(project_key):
            selected.append(seat)
            continue
        row = executor.execute(
            "SELECT project_key FROM project_cells WHERE cell_id = ?",
            (seat.cell_id,),
        ).fetchone()
        if row is not None and str(row["project_key"]) == project_key:
            selected.append(seat)
    return selected


# --------------------------------------------------------------------------
# Production composition
# --------------------------------------------------------------------------


def build_credential_renewal(
    database: Database,
    *,
    registry: ProfileRegistry,
    port: Any,
    base_env: Mapping[str, str] | None = None,
    now: Callable[[], datetime] | None = None,
    lead_seconds: float = DEFAULT_RENEWAL_LEAD_SECONDS,
    claim_ttl_seconds: float = DEFAULT_CLAIM_TTL_SECONDS,
    accounts: AccountRegistry | None = None,
    accounts_path: Path | None = None,
    refresh_trigger: str | None = None,
    config_path: Path | None = None,
    trigger_timeout_seconds: float = DEFAULT_TRIGGER_TIMEOUT_SECONDS,
    command: JsonCommand | None = None,
    store: CredentialStorePort | None = None,
    login_artifacts: LoginArtifactCopier | None = None,
    snapshot_root: Path | None = None,
) -> CredentialRenewal:
    """Compose the production owner exactly the way
    ``response_watchdog.build_response_watchdog`` composes its
    :class:`AccountSwitch`: the same production ports, the same
    ``CmuxAdoptionBarrier(port)`` (``refresh_mirror`` never runs the
    barrier, but the switch is composed whole), ONE shared
    :class:`SecurityCommandCredentialStore` for selection and mirroring.
    Every production import is deferred so this module stays a leaf.

    INFRA-388: the canonical account registry -- ``accounts``, or
    ``accounts_path`` loaded with ``AccountRegistry.load_optional(...,
    seats=registry)`` exactly as ``account_switch._default_factory``
    does (``cli._credential_renewal_tick`` passes ``<repo_root>/config/
    accounts.yaml``); neither -> no canonical stores enrolled -- is
    shared by the owner (source resolution, the canonical-seat guard)
    and the composed ``AccountSwitch`` (``refresh_mirror`` of a
    canonical-sourced mirror). Correction b1781394 packet 3: the switch
    is composed for ``refresh_mirror`` ONLY -- its ``verify_alias``
    (a paid, credential-refreshing turn) is never called by the owner;
    the passive login-artifact evidence port is the same
    ``ProfileFetchedAtEvidence`` the switch composes by default.

    Packet 5: the trigger is ``refresh_trigger`` (one of
    :data:`REFRESH_TRIGGER_CHOICES`), else ``refresh_trigger:`` from
    ``config_path`` (``<repo_root>/config/credential_renewal.yaml``),
    else :data:`DEFAULT_REFRESH_TRIGGER` (``prompt_turn`` -- the only
    demonstrated native trigger, live evidence 2026-09-19). ``command``,
    when given, is shared verbatim by the trigger and the identity
    probe (a composition test injects ONE fake standing in for
    ``claude`` for both); left ``None``, each composes its OWN
    production default instead -- the identity probe a bounded
    :class:`~hermes_orchestrator.profiles.SubprocessJsonCommand`
    (``trigger_timeout_seconds`` -- packet 6), the trigger a
    :class:`~hermes_orchestrator.profiles.SupervisedJsonCommand`
    (correction e522c4c1 packet 2: its OS child is spawned by the
    independent ``native_supervisor`` process). ``store`` replaces the
    keychain store for the same reason; production never passes it.
    ``login_artifacts``/``snapshot_root`` are the packet 1 snapshot
    seams -- see :class:`CredentialRenewal`."""

    from hermes_orchestrator.account_switch import (
        AccountSwitch,
        ClaudeAuthStatusIdentity,
        ClaudeJsonUsageCache,
        SecurityCommandCredentialStore,
    )
    from hermes_orchestrator.cmux_surfaces import CmuxAdoptionBarrier
    from hermes_orchestrator.lead_rotation import remove_cell_from_queue_in

    environment = dict(base_env) if base_env is not None else dict(os.environ)
    if accounts is None:
        accounts = (
            AccountRegistry.load_optional(accounts_path, seats=registry)
            if accounts_path is not None
            else AccountRegistry((), seats=registry)
        )
    choice = (
        refresh_trigger
        if refresh_trigger is not None
        else load_refresh_trigger_choice(config_path)
    )
    if choice not in REFRESH_TRIGGER_CHOICES:
        raise ValueError(
            f"unknown refresh_trigger {choice!r}; expected one of "
            + ", ".join(REFRESH_TRIGGER_CHOICES)
        )
    credential_store = store if store is not None else SecurityCommandCredentialStore()
    identity_command = (
        command
        if command is not None
        else SubprocessJsonCommand(timeout_seconds=trigger_timeout_seconds)
    )
    switches = AccountSwitch(
        database,
        events=EventStore(database),
        registry=registry,
        credential_store=credential_store,
        barrier=CmuxAdoptionBarrier(port),
        account_identity=ClaudeAuthStatusIdentity(identity_command),
        rotation_queue=remove_cell_from_queue_in,
        usage_cache=ClaudeJsonUsageCache(),
        base_env=environment,
        now=now,
        accounts=accounts,
    )
    return CredentialRenewal(
        database,
        store=credential_store,
        switches=switches,
        identity_evidence=ProfileFetchedAtEvidence(
            ClaudeJsonUsageCache().read_login_account
        ),
        profiles=registry,
        refresh_trigger=build_refresh_trigger(
            choice,
            command=command,
            base_env=environment,
            timeout_seconds=trigger_timeout_seconds,
            now=now,
        ),
        now=now,
        lead_seconds=lead_seconds,
        claim_ttl_seconds=claim_ttl_seconds,
        accounts=accounts,
        trigger_timeout_seconds=trigger_timeout_seconds,
        login_artifacts=login_artifacts,
        snapshot_root=snapshot_root,
    )
