"""Persistent, project-scoped Codex Merger reviewer channels."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
import uuid
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from hermes_orchestrator.attribution_source import (
    ORDINARY_EXPERIMENT_ID,
    ORDINARY_VARIANT_ID,
)
from hermes_orchestrator.codex_ponytail_guard import session_guard_config
from hermes_orchestrator.codex_rpc import (
    CodexRateLimits,
    CodexRequestFailed,
    parse_rate_limits,
)
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore, minted_actor
from hermes_orchestrator.lead_outbox import packet_from_dict, packet_to_dict
from hermes_orchestrator.manifests import (
    ManifestError,
    ManifestSnapshot,
    WakeEvent,
    read_manifest_snapshot,
    wake_status_spellings,
)
from hermes_orchestrator.project_decommission import (
    SOL_TASK_EXTERNAL_CLOSE_KIND,
    ExternalCloseInFlight,
    project_is_decommissioned,
    refuse_if_external_close_pending,
)
from hermes_orchestrator.project_team_names import TeamColumns
from hermes_orchestrator.provider_sessions import ProviderSessionReceipts
from hermes_orchestrator.pull_request_ownership import HarnessOpened
from hermes_orchestrator.role_bindings import RoleBinding
from hermes_orchestrator.role_packages import (
    RolePackageSnapshot,
    RolePackageStore,
    SeatPackageBinding,
)
from hermes_orchestrator.role_packages import policy_hash as _compute_policy_hash
from hermes_orchestrator.role_runtime_adapters import (
    resolve as resolve_role_runtime_adapter,
)
from hermes_orchestrator.system_winddown import system_hold as _durable_system_hold
from hermes_orchestrator.transport_state import (
    WAKE_ADMISSION_IDENTITY_AMBIGUOUS,
    WAKE_DELIVERY_CUSTODY_STATES,
    WAKE_DELIVERY_HOLDS_REVIEWER_IF_UNEXPIRED,
    WAKE_DELIVERY_HOLDS_REVIEWER_UNCONDITIONALLY,
    WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS,
    WAKE_REGISTRATION_RECOVERY_CLAIM_LIVE,
    latched_ambiguous_pending_wake_id,
    next_pending_wake_id,
)
from hermes_orchestrator.verdicts import (
    ADMINISTRATIVE_CONDITIONS,
    CorrectionPacket,
    parse_administrative_condition_reason,
)
from hermes_orchestrator.writer_roles import (
    REVIEWER_WRITER,
    canonical_writer_role,
)

if TYPE_CHECKING:
    # INFRA-339: type-only -- ``project_work_graph`` transitively imports
    # this module (via ``cells`` -> ``seat_packages``), so a real
    # module-level import here would cycle. See the deferred (in-function)
    # runtime imports of ``review_readiness`` in ``register_wake`` and
    # ``admit_wake`` below, which resolve fine once both modules have
    # finished loading.
    # INFRA-340 Sol correction e64b01cc: type-only for the same reason --
    # ``merge`` imports ``review_intake``, which imports THIS module (for
    # ``ReviewerChannel``), so a real module-level import here would
    # cycle. See ``github_administrative_reproof`` below, which imports
    # ``merge`` at call time once both modules have finished loading.
    # INFRA-288, Sol correction b0507ba1 packet 2: ``StackAdmissionBinding``
    # is type-only for the same cycle reason -- ``review_intake`` imports
    # THIS module for ``ReviewerChannel``. ``admitted_stack_binding``
    # imports it at call time, once both modules have finished loading.
    from hermes_orchestrator.manifests import CandidateManifest
    from hermes_orchestrator.merge import MergeClient
    from hermes_orchestrator.project_work_graph import ReviewReadiness
    from hermes_orchestrator.review_intake import StackAdmissionBinding


class _WakeCasMiss(Exception):
    """Internal: roll back the combined delivery transaction on a CAS miss."""


# INFRA-393: this class's own runtime/provider/model identity is now
# read from the registered ``("merger", "codex")`` adapter
# (``role_runtime_adapters.py``) rather than being the primary source of
# those literals itself -- ``MERGER_MODEL``/``MERGER_PROVIDER`` below
# stay exactly the same values, sourced from that one adapter instead of
# duplicated here.
_CODEX_MERGER_ADAPTER = resolve_role_runtime_adapter("merger", "codex")

MERGER_MODEL = _CODEX_MERGER_ADAPTER.identity_policy.required_model
assert MERGER_MODEL is not None

# INFRA-330 (Sol correction, register_wake is the shared authoritative
# boundary): journaled at most once per wake when a durable system hold
# refuses to admit/claim it here. Defined here -- not in ``merger_turns``
# -- because ``merger_turns`` already imports from this module; the
# reverse import would cycle. ``merger_turns`` imports this same
# constant rather than defining its own copy.
MERGER_RELEASE_HELD_EVENT = "merger.release_held_system"

# INFRA-339: journaled at most once per (wake, reason) when the review
# admission graph predicate (``project_work_graph.review_readiness``)
# refuses to claim/adopt a wake -- an undone prerequisite, a cycle, an
# unresolved prerequisite identity, a missing authorization, or a stale
# binding renewal. The wake's own durable row is left exactly as
# registered (``pending``); only the CLAIM (``register_wake``) or the
# ADOPT (``admit_wake``) is refused, so the ordinary release path
# delivers it once the graph condition clears -- no operator redelivery.
MERGER_GRAPH_BLOCKED_EVENT = "wake.graph_blocked"

# Journaled once per wake by ``MergerTurnService._settle_wake`` when an
# APPROVED verdict's admission finds the unresolved merged-candidate window
# full. The wake stays 'delivered' and the verdict 'submitted'; this event
# is the durable signal the periodic re-drive selects on and the one
# ``wake-deliver-administrative --list-pending`` reads to name the wait.
MERGE_WINDOW_WAITING_EVENT = "merger.merge_window_waiting"

# INFRA-380 correction 9f9842ef packet 2: journaled at most once per
# (successor wake, predecessor wake) when ``register_wake`` refuses to
# claim a later candidate because another pending wake of the project
# -- the head of the release order, which is exactly where a latched
# wake sorts -- durably carries the
# ``admission_identity_ambiguous`` admission reason (see
# :func:`_ambiguous_predecessor`). The successor's own durable row is
# left exactly as registered (``pending``, no claim); the predecessor's
# row, receipt and evidence are untouched; neither input is resent or
# discarded. Cleared only by the predecessor's own durable admission
# outcome changing (a fresh admission or a terminal settlement).
MERGER_PREDECESSOR_AMBIGUOUS_EVENT = "wake.predecessor_ambiguous"

# INFRA-380 correction 9f9842ef packet 1: the ONE shared transactional
# fence between owner-snapshot channel recovery and wake admission.
# ``MergerSession._begin_owner_snapshot_attempt`` journals exactly one
# ``CHANNEL_RECOVERY_ATTEMPTING_EVENT`` row (a uniquely identified
# ``claim_id`` for an exact ``project/thread_id/generation``) inside its
# own ``BEGIN IMMEDIATE`` transaction -- after re-checking that no wake
# for the project is ``claimed``/``delivered``/``admitted`` -- and only
# then calls its external opener. ``CodexMerger.register_wake`` reads
# that SAME row, through :func:`live_channel_recovery_claim_in`, inside
# ITS ``BEGIN IMMEDIATE`` transaction immediately before its
# pending-to-claimed compare-and-swap. Both transactions serialize on the
# same database write lock, so exactly one of the two competing mutations
# ever wins: a claim committed first makes admission refuse
# ``recovery_claim_live`` (zero writes); an admission committed first
# makes the recovery claim refuse ``held``. The claim stays authoritative
# until its owner journals a row naming it as ``resolved_claim_id`` or it
# ages past :data:`CHANNEL_RECOVERY_ATTEMPT_LOCK_TTL`.
CHANNEL_RECOVERY_AGGREGATE_TYPE = "merger_session"
CHANNEL_RECOVERY_ATTEMPTING_EVENT = "merger.channel_recovery_attempting"
CHANNEL_RECOVERY_ATTEMPT_LOCK_TTL = timedelta(seconds=120.0)


def channel_recovery_aggregate_id(project_key: str) -> str:
    """The per-project journal aggregate every channel-recovery row
    (attempting/attempted/escalated) is keyed under."""

    return f"merger_channel_recovery:{project_key}"


def channel_recovery_claim_resolved_in(
    connection: sqlite3.Connection, project_key: str, claim_id: str
) -> bool:
    """Whether some channel-recovery journal row for this project
    explicitly names ``claim_id`` as ``resolved_claim_id``
    (``MergerSession._journal_channel_recovery_attempt``) -- the ONLY
    way a claim is ever considered resolved, besides TTL expiry."""

    row = connection.execute(
        "SELECT 1 FROM events WHERE aggregate_type = ? AND aggregate_id = ? "
        "AND json_extract(payload_json, '$.resolved_claim_id') = ? LIMIT 1",
        (
            CHANNEL_RECOVERY_AGGREGATE_TYPE,
            channel_recovery_aggregate_id(project_key),
            claim_id,
        ),
    ).fetchone()
    return row is not None


def live_channel_recovery_claim_in(
    connection: sqlite3.Connection,
    project_key: str,
    *,
    thread_id: str,
    generation: int,
    now: datetime,
) -> str | None:
    """The still-live, unexpired owner-snapshot recovery claim for this
    EXACT channel identity, if any -- its ``claim_id``.

    Looked up by the claim's OWN identity and resolution status, never
    "the newest recovery row of any type": a losing racer's own
    ``attempt_in_progress`` refusal, or any other attempt row, is never
    mistaken for this claim having resolved. Only an explicit resolution
    naming this exact ``claim_id`` (:func:`channel_recovery_claim_
    resolved_in`) or the claim aging past
    :data:`CHANNEL_RECOVERY_ATTEMPT_LOCK_TTL` as of ``now`` frees the
    identity. Read on the CALLER's own open connection/transaction --
    ``MergerSession._begin_owner_snapshot_attempt``'s fenced claim and
    ``CodexMerger.register_wake``'s admission transaction are the two
    callers, each inside its own ``BEGIN IMMEDIATE``.
    """

    rows = connection.execute(
        "SELECT occurred_at, payload_json FROM events "
        "WHERE aggregate_type = ? AND aggregate_id = ? "
        "AND event_type = ? ORDER BY sequence DESC",
        (
            CHANNEL_RECOVERY_AGGREGATE_TYPE,
            channel_recovery_aggregate_id(project_key),
            CHANNEL_RECOVERY_ATTEMPTING_EVENT,
        ),
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if (
            payload.get("thread_id") != thread_id
            or payload.get("generation") != generation
        ):
            continue
        claim_id = payload.get("claim_id")
        if not isinstance(claim_id, str) or not claim_id:
            continue
        try:
            claimed_at = datetime.fromisoformat(str(row["occurred_at"]))
        except ValueError:
            continue
        if (now - claimed_at) >= CHANNEL_RECOVERY_ATTEMPT_LOCK_TTL:
            # Expired -- this, and every OLDER attempting row for this
            # identity, is stale; nothing here is live.
            return None
        if channel_recovery_claim_resolved_in(connection, project_key, claim_id):
            # This exact claim already resolved -- keep scanning strictly
            # older rows rather than assume "newest" settles it.
            continue
        return claim_id
    return None

# INFRA-342 (Sol correction 22cc6aa7): the same shared claim boundary's
# analogous refusal for a durable ``project_pauses`` row, journaled at
# most once per wake. Kept as its own event type (never folded into
# ``MERGER_RELEASE_HELD_EVENT``) so the durable event log names the
# actual cause -- an operator pause, not a system-wide hold.
MERGER_RELEASE_HELD_PROJECT_PAUSED_EVENT = "merger.release_held_project_paused"

# INFRA-340 Sol correction e64b01cc: journaled at most once per fresh
# wake event when ``register_wake`` adopts it onto a same-candidate
# owner row that had already reached ``completed`` -- the durable,
# typed record that this was a RECOVERY (an administrative
# corrections_required return whose specific repaired condition was
# re-proven), never a silent reopening of an ordinary terminal review.
MERGER_FRESH_ATTEMPT_ADOPTED_EVENT = "wake.fresh_attempt_adopted"

# INFRA-200: the versioned forward-implementation-first review contract
# (prompts/codex-merger.md, adapted from Vuk97/forward-implementation-first
# at pinned commit 91fa46a0108ecfc612a55cf587a2086621a31161, MIT license; no
# runtime dependency). Bumping this string is the ONLY signal that forces
# every reviewer channel to redeliver the contract -- a new thread gets it
# at launch, and an existing thread whose ``contract_version`` no longer
# matches adopts it at its next real candidate intake, never from an idle
# wake.
#
# INFRA-304 (Sol correction f522683d, packet 1) moves it fif-1 -> fif-2:
# the resolved Merger package now embeds the operative review contract
# (``prompts/review-contract.md``, see ``seat_packages.py``), so every
# channel still carrying fif-1 -- including one bound to a frozen package
# that predates the asset -- must adopt the NEWLY resolved package
# content at its next real candidate intake. ``_contract_delivery_for``
# is what makes that adoption carry the new body rather than the old
# bound one; nothing here wakes an idle thread or restarts a busy one.
MERGER_CONTRACT_VERSION = "fif-2"

# INFRA-304: journaled at most once per ``(project, thread, generation)``
# the instant a contract adoption is CONFIRMED delivered -- the durable
# record of desired versus actually delivered package/contract identity.
# Never written speculatively, and never on a replay that had nothing to
# adopt.
MERGER_CONTRACT_ADOPTED_EVENT = "merger.contract_adopted"

# INFRA-303 (operator correction "duplicate role replacement"): Reviewer
# and Merger name one and the same Sol role -- never two tasks. A task
# visibly named under either prefix denotes the SAME durable channel for
# the project named after the prefix; ``canonical_sol_task_name`` is the
# one name every such task is renamed to in place (never a new thread)
# once this module touches it, so "Merger: <project>" is strictly a
# historical/bootstrap name recognized on sight and never minted again.
SOL_TASK_NAME_PREFIXES = ("Reviewer: ", "Merger: ")


def canonical_sol_task_name(project_key: str) -> str:
    """The one canonical, visible Sol task name for this project."""

    return f"Reviewer: {project_key}"


def sol_task_project(name: str) -> str | None:
    """The project a visible Sol task name denotes under either prefix.

    ``None`` when ``name`` carries neither :data:`SOL_TASK_NAME_PREFIXES`
    prefix, or carries one with nothing after it.
    """

    for prefix in SOL_TASK_NAME_PREFIXES:
        if name.startswith(prefix):
            project_key = name[len(prefix) :]
            return project_key or None
    return None


_CONTRACT_HEADER_PREFIX = "Hermes Sol Merger contract"
# The App Server exposes two different identities for the same Codex task:
# ``account/read.account.type`` names the authentication source, while
# ``thread/read.thread.modelProvider`` names the model provider.  A task
# authenticated by ChatGPT therefore reports ``chatgpt`` for the former and
# ``openai`` for the latter (codex-cli 0.154.0).  Keep the values separate so
# reviewer-channel identity never compares fields from different domains.
MERGER_ACCOUNT_TYPE = "chatgpt"
MERGER_PROVIDER = _CODEX_MERGER_ADAPTER.identity_policy.required_provider
assert MERGER_PROVIDER is not None

# INFRA-215: the merger's runtime/model identity is now a configured,
# per-project role binding (``role_bindings.RoleBinding``) rather than a
# single hard-coded constant, but the safety constraints this class was
# built around stay explicit -- a safe App Server model identifier.
_MODEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


@dataclass(frozen=True, slots=True)
class _LegacyMergerBinding:
    """The ``merger_binding`` default when a caller supplies none.

    Exactly today's fixed identity (runtime ``codex``, model
    :data:`MERGER_MODEL`), applied uniformly to every project -- so a
    caller that never configures per-project role bindings sees byte-
    for-byte identical behavior.
    """

    runtime: str = "codex"
    model: str = MERGER_MODEL


def _validate_merger_binding(binding: Any) -> tuple[str, str]:
    """Validate one resolved merger role binding, fail closed otherwise.

    Returns ``(model, provider)``. INFRA-215: ``role_bindings.RoleBinding``
    validates its OWN generic constraints (a runtime that declares the
    role's required capabilities, well-formed role inputs); it knows
    nothing about what this specific class can actually drive. The
    constraints here are this class's own, enforced independently: the
    runtime must be ``"codex"`` (the only adapter that authenticates
    through the ChatGPT App Server this class drives), the provider it
    implies must be :data:`MERGER_PROVIDER`, and the model must be a
    safe App Server identifier. ``binding`` is duck-typed rather than
    isinstance-checked -- a genuine :class:`RoleBinding` never carries a
    ``provider`` attribute and always resolves to :data:`MERGER_PROVIDER`
    by construction, but a caller-supplied stand-in (tests, or a future
    binding source) may name one explicitly to exercise the
    ``unsupported_provider`` reason.

    Raises :class:`MergerBindingUnsupported` with ``reason`` one of
    ``unsupported_runtime:<runtime>``, ``unsupported_provider:<provider>``,
    or ``model_invalid`` -- never silently substitutes a default.
    """

    runtime = binding.runtime
    # INFRA-393: this class still only ever drives ITS OWN registered
    # adapter (``role_runtime_adapters.resolve("merger", "codex")``) --
    # the runtime/provider it refuses anything else for now come from
    # that adapter's identity policy rather than a bare literal, but the
    # refusal itself is unchanged: a binding for any other runtime, or
    # naming any other provider, is still unsupported here.
    if runtime != _CODEX_MERGER_ADAPTER.runtime:
        raise MergerBindingUnsupported(f"unsupported_runtime:{runtime}")
    # INFRA-215: ``RoleBinding.provider`` now exists and is ``None`` for
    # every binding that names no explicit provider -- ``None`` means
    # "the runtime's own", which for codex is exactly MERGER_PROVIDER.
    provider = getattr(binding, "provider", None) or MERGER_PROVIDER
    if provider != MERGER_PROVIDER:
        raise MergerBindingUnsupported(f"unsupported_provider:{provider}")
    model = binding.model
    if not isinstance(model, str) or not _MODEL_PATTERN.match(model):
        raise MergerBindingUnsupported("model_invalid")
    return model, provider


# The narrow writable Codex workspace mode (INFRA-194 operator scope):
# the bounded ACCEPT_WITH_REVIEWER_FIX path must be able to write and
# commit inside the project workspace, and nothing beyond it — never
# the dangerous unrestricted mode. Passing the same mode on every
# thread/resume is the recoverable configuration path for a task
# started under an older mode: the next load corrects it without
# waking the thread or duplicating review intake. The session-scoped
# Ponytail review guard (operator correction c3f4aad5) rides the same
# path: the thread config override on every start and resume is the
# only place the guard is bound, so exactly the managed Sol session —
# and no other Codex session — gates git commit and git push on a
# Ponytail review of the current diff.
SANDBOX_MODE = "workspace-write"

# The durable thread goal is deliberately one succinct paragraph: the
# role, its boundaries, and the idle token. Detailed protocol
# mechanics live in the durable contract artifact
# (prompts/codex-merger.md) and in Harness code — never in the goal.
MERGER_GOAL = (
    "You are this project's independent reviewer and final merge "
    "authority: review exactly one immutable candidate at a time from "
    "durable Harness intake; you may make only bounded mechanical, "
    "unambiguous, auditable fixes as a single labeled "
    "ACCEPT_WITH_REVIEWER_FIX commit under the durable repair policy, "
    "and every larger or judgment-bearing Critical or Important "
    "defect returns to the Fable lead as structured corrections; you "
    "complete the exact approved pull-request merge yourself, "
    "exclusively through the guarded Harness settlement helper because "
    "it journals atomically -- a direct integration with no guarded "
    "pull request is never a permitted alternative delivery path; it "
    "is a recovery situation only the operator reconciles afterward, "
    "through the durable integration-reconcile command; CircleCI is "
    "checked optimistically at intake and merge boundaries only; and "
    "when no eligible intake exists you report exactly: Review queue "
    "empty — waiting for the next assignment. Then complete the "
    "turn. The detailed "
    "role contract and protocol mechanics live durably in the versioned "
    "prompts/codex-merger.md contract and in Harness code, never "
    "in this goal."
)
_SERVICE_NAME = "hermes_orchestrator"

# The installed codex-cli 0.149.0-alpha.4.1 schema pins threads by moving them
# into the built-in "Pinned" thread section (threadSection/list +
# thread/section/move); the section id is resolved by name at configuration
# time and never hard-coded. Channel metadata such as the integration branch
# is persisted in the reviewer_channels record.
PINNED_SECTION_NAME = "Pinned"
_SECTION_PAGE_LIMIT = 16

# INFRA-303: bounded ``thread/list`` discovery sweep -- a page cap per
# archived filter so a runaway or misbehaving cursor can never hang
# ``discover_existing_sol_tasks``, and a generous page size since a
# project's Sol tasks are always a small fraction of the account's
# total threads.
_THREAD_LIST_PAGE_CAP = 20
_THREAD_LIST_PAGE_LIMIT = 100

# ThreadGoalStatus value that leaves the durable objective recorded but idle,
# matching the readable idle turn contract: no active goal
# continuation until a validated explicit wake arrives.
IDLE_GOAL_STATUS = "blocked"


def _is_archived_thread_error(error: CodexRequestFailed) -> bool:
    """Report whether ``error`` is the archived-session ``thread/resume``
    rejection (live-observed, codex-cli 0.153.3): ``-32600`` with a
    message naming the session archived and instructing ``codex
    unarchive``. A missing or unrelated message means "unknown reason",
    never "archived" -- callers must not guess.
    """

    return (
        error.code == -32600
        and isinstance(error.message, str)
        and "is archived" in error.message
    )


def _reviewer_is_held(
    connection: sqlite3.Connection,
    project_key: str,
    *,
    except_event_id: str,
    stamp: str,
) -> bool:
    """True iff another candidate currently holds the primary Sol Merger.

    INFRA-221: exactly ONE candidate may be active at the reviewer at a
    time. A candidate holds the reviewer while it is genuinely occupying
    the thread with an unsettled verdict: an unexpired in-flight delivery
    claim (``claimed``), a wake delivered into the thread whose verdict
    has not settled (``delivered``), or the single admitted candidate
    (``admitted``). Every other durable state -- ``pending`` (queued, not
    yet delivered) and the terminal ``completed``/``deferred``/
    ``rejected`` written when a verdict settles -- leaves the reviewer
    free. An EXPIRED claim is an abandoned delivery, not a held reviewer,
    so a crashed deliverer can never wedge the queue past its bounded
    lease -- but every caller must first run
    :func:`_requeue_expired_claims` in the same transaction, so that an
    abandoned claim is INVALIDATED rather than merely ignored before any
    other candidate is allowed out. The row for ``except_event_id`` is
    never counted: a wake never blocks itself (its own reopen and
    re-claim must still work).

    INFRA-280: the state lists this predicate compares against are the
    shared ``transport_state.WAKE_DELIVERY_HOLDS_REVIEWER_*`` constants
    rather than restated literals -- see
    :func:`hermes_orchestrator.transport_state.wake_delivery_holds_reviewer`
    for the equivalent pure-Python predicate exercised directly in
    ``tests/test_transport_state.py``.

    INFRA-380 correction 9f9842ef packet 2: one ``pending`` shape DOES
    still fence the channel -- the next pending wake (release order)
    whose durable
    admission outcome is ``admission_identity_ambiguous`` -- but it is
    a cross-row, journal-derived condition rather than a per-row state,
    so it lives in the companion :func:`_ambiguous_predecessor` (consulted
    by ``register_wake`` before any claim and by
    ``releasable_exact_candidate``), never in this per-row predicate:
    ``next_releasable_candidate`` must still return that head itself so
    its own in-order retry -- the supported resolution -- keeps running.

    INFRA-393: a second ``pending`` shape fences the channel the same
    way, for a seat-routed reviewer only -- a wake whose live seat
    dispatch (receipt on the current channel plus a live ``seat_packets``
    row) is out but not yet admitted. It lives in the companion
    :func:`_seat_dispatch_holder` for the same reason.
    """

    unconditional = tuple(sorted(WAKE_DELIVERY_HOLDS_REVIEWER_UNCONDITIONALLY))
    conditional = tuple(sorted(WAKE_DELIVERY_HOLDS_REVIEWER_IF_UNEXPIRED))
    unconditional_placeholders = ",".join("?" * len(unconditional))
    conditional_placeholders = ",".join("?" * len(conditional))
    row = connection.execute(
        "SELECT 1 FROM wake_deliveries WHERE project_key = ? "
        f"AND event_id != ? AND (state IN ({unconditional_placeholders}) "
        f"OR (state IN ({conditional_placeholders}) AND claim_expires_at IS NOT NULL "
        "AND claim_expires_at > ?)) LIMIT 1",
        (project_key, except_event_id, *unconditional, *conditional, stamp),
    ).fetchone()
    return row is not None


def _ambiguous_predecessor(
    connection: sqlite3.Connection, project_key: str, *, except_event_id: str
) -> str | None:
    """The event id of the project's first ``pending`` wake whose
    ``wake_admission.*`` journal is currently LATCHED on the durable
    ``retry_pending``/``admission_identity_ambiguous`` reason
    (:func:`hermes_orchestrator.transport_state.
    latched_ambiguous_pending_wake_id`), when that wake is a different
    wake than ``except_event_id``; ``None`` otherwise.

    INFRA-380 correction 9f9842ef packet 2: the companion of
    :func:`_reviewer_is_held` for the one durable ``pending`` shape
    that still fences the reviewer channel. ``admission_identity_
    ambiguous`` (``codex_queue``, packet 5) names exact-turn evidence the
    admission path could neither bind nor rule out -- a possibly LIVE
    input already running in the reviewer under the predecessor's
    retained receipt -- and its refusal returns the row to ordinary
    ``pending`` (``CodexQueueDelivery._owner_only_pending``). A later
    candidate claiming past that row would start a second input on top
    of a possibly live one, so while a pending wake durably carries
    this reason no OTHER wake may be claimed; that wake itself
    (``except_event_id``) is never fenced by its own reason, so its own
    ordinary retry -- the fresh admission that is the supported
    resolution -- still runs, in order. INFRA-442: the fence and the
    release order read the ONE definition
    (:func:`hermes_orchestrator.transport_state.
    latched_ambiguous_pending_wake_id`), which puts a latched wake at
    the head of the release order. Both directions matter: a fence
    naming a wake release would not hand back next could never be
    cleared by that wake's own retry (a permanent queue deadlock), and
    a fence that only inspected whatever wake priority and age happened
    to put first went silent the moment an operator reprioritised
    anything (a claim on top of a possibly live input). The journal is
    read on the caller's own transaction, from the same
    ``wake_delivery`` aggregate ``merge_flow.wake_admission_journal``
    appends to, restricted to ``wake_admission.*`` rows so a diagnostic
    journaled on that aggregate by this module never masks the
    admission outcome.

    INFRA-380 correction 04a86433: what "latched" means -- set by the
    ambiguous marker, cleared ONLY by a named positive resolution or
    terminal settlement and by no other event, transient retry reasons
    included -- is defined once, on
    :func:`hermes_orchestrator.transport_state.
    admission_identity_ambiguity_latched`.
    """

    latched_event_id = latched_ambiguous_pending_wake_id(connection, project_key)
    if latched_event_id is None or latched_event_id == except_event_id:
        return None
    return latched_event_id


def _seat_dispatch_holder(
    connection: sqlite3.Connection, project_key: str
) -> str | None:
    """The event id of the ONE ``pending`` wake whose live seat dispatch
    currently occupies the project's reviewer seat, or ``None``.

    INFRA-393 (burst arrival on a seat-routed reviewer): a seat wake is
    DISPATCHED -- its receipt recorded by :meth:`CodexMerger.
    record_wake_dispatch` and its ``seat_packets`` row published -- and
    then released back to ``pending`` (``retry_pending:
    seat_receipt_pending``) until the seat fetches the packet and a later
    redelivery commits the ``channel_receipt`` admission. That
    dispatched-but-unadmitted ``pending`` row was invisible to
    :func:`_reviewer_is_held`, so every candidate that arrived before the
    first fetch was claimed and dispatched as well: several packets out
    at once, the one-review-at-a-time FIFO broken. Like
    :func:`_ambiguous_predecessor` this is a cross-row condition over a
    ``pending`` row, so it lives in a companion consulted next to the
    per-row state predicate (by ``register_wake`` before any claim, by
    ``releasable_exact_candidate`` and ``pending_heartbeat_wakes``)
    rather than inside it: ``next_releasable_candidate`` must RETURN the
    holder itself, so its own in-order redelivery -- the only thing that
    commits its admission, or clears and re-sends a moved receipt --
    keeps running. A wake is never held by its own receipt.

    A wake holds only while ALL of these durable facts are true:

    * it is ``pending`` and carries a dispatch receipt;
    * the receipt is bound to the project's CURRENT reviewer channel --
      exactly ``reviewer_channels.(thread_id, generation)``. A receipt
      left by a dead Codex thread before a flip, or by a rotated seat
      generation, never matches, so it holds nothing: the wake stays the
      ordinary oldest-``pending`` candidate, is claimed, and
      ``ClaudeMergerDelivery.deliver`` clears the moved receipt
      (:meth:`CodexMerger.clear_wake_dispatch`, superseding the orphan
      packet in the same transaction) and dispatches once to the current
      seat;
    * a ``seat_packets`` row exists under that exact ``dispatch_key``
      (same project and seat; ``seat_packets.seat_generation`` is the
      seat's WORKER generation, which after a rotation is independent of
      the channel generation the receipt names, so it is deliberately
      not compared -- the UNIQUE ``dispatch_key`` already binds project,
      event, thread, channel generation and digest) and is still live --
      ``published`` (out, not yet fetched) or ``received`` (fetched, its
      admission not yet committed). A ``superseded`` packet can never be
      fetched or admitted, so it holds nothing.

    The ``seat_packets`` join is what scopes this to the seat route from
    durable data alone. A Codex delivery never writes a ``seat_packets``
    row, so for a Codex-routed project this is always ``None`` and every
    caller behaves byte-for-byte as before. The rule is deliberately NOT
    applied to a bare Codex receipt: Codex keeps a receipt on every
    failed or uncertain attempt (``record_wake_attempt_failed`` resets
    only the claim), its possibly-live case is already fenced precisely
    by the journal-latched :func:`_ambiguous_predecessor`, and nothing
    but a retry of that same wake ever clears a Codex receipt -- so
    holding on it would turn each transient retry state into a
    project-wide hold and would stop ``releasable_exact_candidate``'s
    targeted retry from passing an older pending wake (INFRA-297).

    Deterministic when more than one wake qualifies (only state written
    before this fence existed can): a ``received`` packet -- the one the
    seat is actually reading -- first, then queue order. Exactly one wake
    is ever the holder, so holders never fence each other into a
    deadlock. Absent ``seat_packets`` table (pre-0128 state): ``None``,
    read defensively like :func:`_channel_receipt_binds_to_seat_packet`.
    """

    try:
        row = connection.execute(
            "SELECT wd.event_id FROM wake_deliveries AS wd "
            "JOIN reviewer_channels AS rc ON rc.project_key = wd.project_key "
            "AND rc.thread_id = wd.dispatch_thread_id "
            "AND rc.generation = wd.dispatch_generation "
            "JOIN seat_packets AS sp ON sp.dispatch_key = wd.dispatch_key "
            "AND sp.project_key = wd.project_key "
            "AND sp.seat_id = wd.dispatch_thread_id "
            "WHERE wd.project_key = ? AND wd.state = 'pending' "
            "AND wd.dispatch_key IS NOT NULL "
            "AND sp.state IN ('published', 'received') "
            "ORDER BY (sp.state = 'received') DESC, wd.created_at ASC, "
            "wd.rowid ASC LIMIT 1",
            (project_key,),
        ).fetchone()
    except sqlite3.OperationalError:
        # No ``seat_packets`` table at all -- no seat route, no seat hold.
        return None
    return None if row is None else str(row["event_id"])


def _durable_project_pause(
    connection: sqlite3.Connection, project_key: str
) -> str | None:
    """The live ``project_pauses`` reason for ``project_key``, or ``None``.

    INFRA-342 (Sol correction 22cc6aa7): read on the SAME connection
    ``register_wake``'s claim transaction already holds, immediately
    after the durable system-hold check -- never from a caller's
    earlier snapshot (e.g. ``MergerSession._admission_catchup``'s
    pre-open read, which is an optimization only). A pause committed at
    any point before this read is honored; nothing committed after it
    can be observed here, which is exactly why the pre-open snapshot is
    never the authority.
    """

    row = connection.execute(
        "SELECT reason FROM project_pauses WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    return None if row is None else str(row["reason"])


def _requeue_expired_claims(
    connection: sqlite3.Connection, project_key: str, *, stamp: str
) -> None:
    """Invalidate every lapsed delivery claim, returning it to the queue.

    Sol correction 370eb20c: honouring expiry when deciding whether the
    reviewer is held is what stops a crashed deliverer from wedging the
    queue, but ignoring an expired claim while leaving its token usable
    opened a window in which a LATE success from that abandoned claimant
    could deliver a second candidate. So expiry is applied as a durable
    write, never as a read-time exemption: the lapsed row goes back to
    ``pending`` and its ``claim_token`` is dropped, which both keeps the
    candidate queued (never skipped) and makes the abandoned token
    permanently unusable at :meth:`CodexMerger.record_wake_delivery_success`.

    Callers run this inside the SAME ``BEGIN IMMEDIATE`` transaction as
    the :func:`_reviewer_is_held` check and the release it guards, so no
    late success can slip between the reap and the release.
    """

    connection.execute(
        "UPDATE wake_deliveries SET state = 'pending', claim_token = NULL, "
        "claim_expires_at = NULL, updated_at = ? "
        "WHERE project_key = ? AND state = 'claimed' "
        "AND (claim_expires_at IS NULL OR claim_expires_at <= ?)",
        (stamp, project_key, stamp),
    )


def _requeue_expired_ci_repair_claims(
    connection: sqlite3.Connection, project_key: str, *, stamp: str
) -> None:
    """Invalidate every lapsed CI-repair delivery claim (operator review).

    Same durable-write discipline as :func:`_requeue_expired_claims`: a
    lapsed claim's token is dropped inside the SAME transaction that
    decides the next claim, so a crashed deliverer's wake is redelivered
    after the bounded lease and its abandoned token can never complete
    at :meth:`CodexMerger.mark_ci_repair_delivered` afterwards.

    INFRA-375 correction 183f12dd (Sol packet 2): scoped to a wake whose
    ``ci_merge_ledger`` row is STILL the live ``failed`` item under the
    wake's own exact repository/pr_number/candidate_branch/candidate_sha
    identity. A wake a concurrent successful successor or reviewer
    repair already corrected is no longer actionable, and this durable
    write -- clearing ``claim_token``/``updated_at`` -- must never touch
    it as a side effect of maintaining OTHER wakes in the same project;
    its recovery belongs solely to the named lifecycle operation,
    :meth:`CodexMerger.retire_ci_repair` (the tick's retire pass).
    """

    connection.execute(
        "UPDATE ci_repair_wakes SET claim_token = NULL, "
        "claim_expires_at = NULL, updated_at = ? "
        "WHERE project_key = ? AND state = 'pending' "
        "AND claim_token IS NOT NULL "
        "AND (claim_expires_at IS NULL OR claim_expires_at <= ?) "
        "AND EXISTS (SELECT 1 FROM ci_merge_ledger cml "
        "WHERE cml.project_key = ci_repair_wakes.project_key "
        "AND cml.merge_sha = ci_repair_wakes.merge_sha "
        "AND cml.state = 'failed' "
        "AND cml.repository = ci_repair_wakes.repository "
        "AND cml.pr_number = ci_repair_wakes.pr_number "
        "AND cml.candidate_branch = ci_repair_wakes.candidate_branch "
        "AND cml.candidate_sha = ci_repair_wakes.candidate_sha)",
        (stamp, project_key, stamp),
    )


class RpcRequester(Protocol):
    """The stable request surface the Merger needs from the RPC client."""

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]: ...


class SeatPackageBinderPort(Protocol):
    """The narrow ``SeatPackageBinder`` surface this class needs.

    Duck-typed rather than imported directly: ``seat_packages.py``
    imports :data:`MERGER_GOAL` from this module, so importing
    ``SeatPackageBinder`` here would cycle back.
    """

    def bind_seat(
        self, seat_id: str, generation: int, project_key: str, role: str
    ) -> Any: ...

    def preview_snapshot(self, project_key: str, role: str) -> Any: ...


class MergerThreadUncertain(RuntimeError):
    """Raised when a persisted thread cannot be trusted without an operator."""


class MergerAuthRequired(RuntimeError):
    """Raised when the App Server is not ChatGPT-authenticated."""


class StaleChannelError(RuntimeError):
    """Raised when a compare-and-swap expectation no longer matches."""


class MergerModelMismatch(Exception):
    """Raised when a persisted or proposed model/provider is not Sol.

    Fail closed: raised before any mutating write, so a mismatched
    replacement or a channel proven under a different model never gets
    silently adopted.
    """


class ChannelRecoveryRefused(RuntimeError):
    """Raised when ``uncertain -> ready`` recovery is refused before any write.

    Carries a short machine-readable ``reason`` (e.g. ``not_uncertain``,
    ``identity_drift``, ``model_mismatch``, ``auth_required``,
    ``no_owner``, ``no_owner_probe``, ``reviewer_held``,
    ``verdict_outstanding``, ``queue_lease_inconsistent``, ``cas_drift``)
    so callers can act on the exact refusal without parsing prose.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"channel recovery refused: {reason}")
        self.reason = reason


class OwnerActivityProbe(Protocol):
    """The desktop owner-activity surface :meth:`resolve_uncertain_channel`
    needs -- structurally the same shape as
    :class:`hermes_orchestrator.codex_desktop_ipc.OwnerTurnStarter`."""

    async def thread_activity(self, thread_id: str) -> Any: ...


class MergerBindingUnsupported(RuntimeError):
    """Raised when a resolved merger role binding is not usable.

    INFRA-215: fail closed, mirroring :class:`MergerModelMismatch`'s
    shape but for the CONFIGURED binding itself, before any thread or
    channel exists for it. Raised at construction (for every configured
    project) and again per project at first use, before any RPC.
    ``args[0]`` (and ``.reason``) is one of ``unsupported_runtime:<runtime>``,
    ``unsupported_provider:<provider>``, or ``model_invalid`` -- see
    :func:`_validate_merger_binding`.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class MergerPackageIntegrityLost(RuntimeError):
    """Raised when a seat's role-package binding exists but is untrustworthy.

    INFRA-215 correction: a ``seat_package_bindings`` row is a durable
    PROMISE that this exact seat generation's contract instructions,
    ordered skills, and goal are immutable and resolvable from
    ``role_package_snapshots``. When that row exists but its snapshot
    is missing, its ``canonical_json`` does not parse to the expected
    shape, or its content no longer hashes to the bound
    ``content_hash``, silently falling back to a mutable source file or
    the currently configured binding would violate that promise. This
    fails closed instead: no thread creation, replacement, provider
    message, or channel mutation may proceed past it. Only a GENUINELY
    unbound seat (no row at all) takes the explicit legacy path -- see
    :meth:`CodexMerger._resolve_bound_contract`.

    ``args[0]`` (and ``.reason``) is one of ``snapshot_missing``,
    ``snapshot_unparseable``, or ``hash_mismatch``.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class _ProjectScopedContract:
    """The exact, verified contract content bound to one seat generation.

    INFRA-215 correction: this is the ONLY thing that ever backs a
    bound project's contract turn, goal, and identity -- the source-
    file ``prompts/codex-merger.md`` and the live configured binding
    are read ONLY when a seat is genuinely unbound (see
    :meth:`CodexMerger._resolve_bound_contract`).
    """

    instructions: str
    required_skills: tuple[str, ...]
    optional_skills: tuple[str, ...]
    goal: str
    model: str


def _project_scoped_contract_from_payload(
    payload: Mapping[str, Any],
) -> _ProjectScopedContract:
    """Validate ``payload`` (a bound snapshot's parsed ``canonical_json``)
    against the exact shape :func:`~hermes_orchestrator.role_packages.
    resolve_snapshot` produces, raising :class:`MergerPackageIntegrityLost`
    (``"snapshot_unparseable"``) on any deviation -- a hash match alone
    only proves the bytes are unaltered, not that they still carry the
    fields this class depends on.
    """

    instructions = payload.get("instructions")
    goal = payload.get("goal")
    required_skills = payload.get("required_skills")
    optional_skills = payload.get("optional_skills")
    binding_payload = payload.get("binding")
    model = binding_payload.get("model") if isinstance(binding_payload, dict) else None
    if (
        not isinstance(instructions, str)
        or not instructions
        or not isinstance(goal, str)
        or not goal
        or not isinstance(required_skills, list)
        or not all(isinstance(item, str) for item in required_skills)
        or not isinstance(optional_skills, list)
        or not all(isinstance(item, str) for item in optional_skills)
        or not isinstance(model, str)
        or not model
    ):
        raise MergerPackageIntegrityLost("snapshot_unparseable")
    return _ProjectScopedContract(
        instructions=instructions,
        required_skills=tuple(required_skills),
        optional_skills=tuple(optional_skills),
        goal=goal,
        model=model,
    )


def _render_project_scoped_contract(contract: _ProjectScopedContract) -> str:
    """Render one project-scoped contract's instructions plus its ORDERED
    required/optional skills as the body of a contract turn message.

    Order is significant and preserved verbatim from the bound package
    (a later skill can refine or override an earlier one) -- never
    re-sorted or deduplicated. The goal itself is not repeated here; it
    reaches the provider through ``thread/goal/set`` instead (see
    :meth:`CodexMerger._set_goal`).
    """

    sections = [contract.instructions]
    if contract.required_skills:
        sections.append(
            "Required skills, applied in this exact order: "
            + " -> ".join(contract.required_skills)
        )
    if contract.optional_skills:
        sections.append(
            "Optional skills, applied in this exact order: "
            + " -> ".join(contract.optional_skills)
        )
    return "\n\n".join(sections)


@dataclass(frozen=True, slots=True)
class _ThreadSnapshot:
    """One ``thread/read`` result narrowed to the fields this class proves
    readiness AND identity from (INFRA-303 Sol correction 32d4c11f, C11).

    ``status`` is the existing runtime-status probe (unchanged). ``model``/
    ``provider`` are the THREAD'S OWN persisted identity -- v2 app-server
    schema ``Thread.model`` ("Current configured model when loaded,
    otherwise the latest persisted model. Null when unavailable.") and the
    required ``Thread.modelProvider`` -- never the caller's assumed or
    configured identity. A caller must never treat a readable thread as
    proven Sol without comparing these against the expected identity.
    """

    status: str | None
    model: str | None
    provider: str | None


@dataclass(frozen=True, slots=True)
class MergerThread:
    """One usable project Merger thread."""

    project_key: str
    thread_id: str


@dataclass(frozen=True, slots=True)
class MergerStatus:
    """Summary state for one project channel."""

    project_key: str
    thread_id: str | None
    state: str


@dataclass(frozen=True, slots=True)
class ReviewerChannel:
    """Durable source of truth for one project's Merger reviewer channel."""

    project_key: str
    thread_id: str
    generation: int
    state: str
    integration_branch: str
    prior_thread_id: str | None
    replacement_reason: str | None
    last_delivered_event_id: str | None
    last_delivered_candidate_sha: str | None
    last_delivery_failure_at: str | None
    heartbeat_enabled: bool
    contract_version: str | None
    model: str | None
    provider: str | None
    model_verified_at: str | None
    #: INFRA-303 Sol correction 13d6e8dd (C03, migration 0088): stamped
    #: only once naming/pinning/goal (and, for a freshly created or
    #: startup-adopted thread, package binding) have all already
    #: succeeded, in the SAME transaction that publishes ``ready`` --
    #: never inferred from ``state == 'ready'`` alone. Optional (default
    #: ``None``) so every pre-existing keyword-argument construction of
    #: this dataclass elsewhere in the codebase keeps working unchanged.
    configured_at: str | None = None


@dataclass(frozen=True, slots=True)
class ExistingSolTask:
    """One Codex thread discovered whose visible name denotes a project
    under either :data:`SOL_TASK_NAME_PREFIXES` prefix (INFRA-303).

    Purely a discovery-time snapshot -- never a durable record on its
    own; :meth:`CodexMerger.adopt_existing_task` is what makes one of
    these authoritative.
    """

    thread_id: str
    name: str
    archived: bool
    created_at: str | None
    updated_at: str | None


@dataclass(frozen=True, slots=True)
class ThreadReferences:
    """Durable-binding reference counts for one exact thread (INFRA-303).

    One field per binding kind a later owner-scoped reconcile/retire
    decision must weigh before ever archiving a Sol task -- counts, not
    identities, so this stays cheap to compute and safe to log.

    ``wake_deliveries``/``ci_repair_wakes`` (Sol correction 32d4c11f, C14)
    count EVERY retained row naming this thread in ANY state, terminal
    states included -- retained history protects a task's identity
    regardless of whether it ended accepted, rejected, or otherwise
    terminal; see :meth:`CodexMerger.thread_references`.
    """

    wake_deliveries: int
    ci_repair_wakes: int
    candidate_provenance: int
    submitted_verdicts: int
    merge_settlements: int
    wake_reattestations: int
    project_teams: int
    seat_package_bindings: int
    reviews: int

    @property
    def total(self) -> int:
        """Sum of every counted binding kind."""

        return (
            self.wake_deliveries
            + self.ci_repair_wakes
            + self.candidate_provenance
            + self.submitted_verdicts
            + self.merge_settlements
            + self.wake_reattestations
            + self.project_teams
            + self.seat_package_bindings
            + self.reviews
        )

    @property
    def referenced(self) -> bool:
        """True iff any durable binding still names this thread."""

        return self.total > 0

    @property
    def historical_total(self) -> int:
        """Sum of only the HISTORY binding kinds (INFRA-303): wakes,
        ci-repair wakes, candidate provenance, submitted verdicts, merge
        settlements, wake reattestations, and reviews -- deliberately
        NEVER ``project_teams`` (current team-binding authority, checked
        on its own by a retire/reconcile decision) or
        ``seat_package_bindings`` (permanent attribution/provenance
        metadata every configured thread accumulates, never a bar to
        retiring an otherwise-unreferenced duplicate).
        """

        return (
            self.wake_deliveries
            + self.ci_repair_wakes
            + self.candidate_provenance
            + self.submitted_verdicts
            + self.merge_settlements
            + self.wake_reattestations
            + self.reviews
        )

    @property
    def historical_referenced(self) -> bool:
        """True iff this thread still owns any HISTORY binding (INFRA-303).

        The reconcile decision's authority signal: a thread with real
        history is the authoritative Sol task and must never be treated
        as a retirable duplicate, regardless of whether it happens to be
        the live ``project_teams``/``seat_package_bindings`` target too.
        """

        return self.historical_total > 0


@dataclass(frozen=True, slots=True)
class WakeRegistration:
    """Outcome of one durable wake registration, with the live channel.

    The channel identity is resolved inside the registration transaction —
    callers must never act on their own earlier channel snapshot. A
    ``claim_token`` is present only when this caller atomically acquired
    the exclusive delivery claim and may invoke the queue CLI.

    ``state`` includes, among others: ``"pending"``/``"claimed"``
    (ordinary progress toward delivery), ``"queued"`` (INFRA-221's
    one-candidate-at-a-time gate), ``"system_held"`` (INFRA-330: the
    durable system hold refused the claim; row stays ``pending``),
    ``"project_paused"`` (INFRA-342, Sol correction 22cc6aa7: a durable
    ``project_pauses`` row for this project refused the claim; row
    stays ``pending`` for an explicit ``ProjectPauses.resume``); and,
    as of INFRA-339, ``"graph_blocked"``
    (``project_work_graph.review_readiness`` found a genuine
    prerequisite/structure/authorization defect against the review) --
    in every one of these the durable ``wake_deliveries`` row stays
    exactly as registered/reopened (``pending``) with no claim token,
    for the ordinary release path to retry later.
    """

    state: str
    channel_state: str | None
    thread_id: str | None
    generation: int | None
    claim_token: str | None = None
    #: INFRA-360 (Sol correction a989bb4d): what this registration did
    #: about the issue's durable succession edge -- one of
    #: ``review_holds.SUCCESSION_RECORDED`` (this candidate consumed its
    #: predecessor's successor authority for that replacement epoch),
    #: ``SUCCESSION_REPLAYED`` (the identical registration replayed; the
    #: same edge already names it), ``SUCCESSION_AUTHORITY_CONSUMED``
    #: (another candidate already took that epoch, so this one is
    #: registered with NO edge and can never be reassessed to until it
    #: is itself the head's successor), or
    #: ``SUCCESSION_NO_REPLACED_PREDECESSOR``. ``None`` on every path
    #: that did not reach a fresh durable insert.
    succession: str | None = None
    #: INFRA-380 correction 9f9842ef packet 2: on a
    #: ``transport_state.WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS``
    #: outcome, the event id of the older pending wake whose durable
    #: ``admission_identity_ambiguous`` reason fences this one. ``None``
    #: on every other outcome.
    blocked_by: str | None = None


@dataclass(frozen=True, slots=True)
class CodexAuthHealth:
    """Merge-gate eligibility of the App Server account, identity-free."""

    eligible: bool
    reason: str


#: Durable states a ``ci_repair_wakes`` row can hold (migration 0081).
CI_REPAIR_STATES = frozenset(
    {"pending", "delivered", "repaired", "escalated", "retired"}
)


@dataclass(frozen=True, slots=True)
class CiRepairWake:
    """One durable CI-repair wake for a merged candidate (INFRA-249 A3).

    Mirrors ``ci_repair_wakes`` column-for-column. ``packet`` is the
    stored :class:`~hermes_orchestrator.verdicts.CorrectionPacket`
    naming the concrete CI failure, decoded through the same
    ``lead_outbox.packet_to_dict``/``packet_from_dict`` shape a stored
    correction packet already uses -- no second packet schema.
    """

    project_key: str
    merge_sha: str
    repository: str
    pr_number: int
    candidate_branch: str
    candidate_sha: str
    packet: CorrectionPacket
    state: str
    thread_id: str | None
    generation: int | None
    attempts: int
    reason: str | None
    corrective_merge_sha: str | None
    created_at: str
    updated_at: str
    #: Exclusive delivery claim (operator review): the live deliverer's
    #: token and its bounded expiry, ``None`` when unclaimed.
    claim_token: str | None = None
    claim_expires_at: str | None = None
    #: Dispatch receipt (operator review): the stable idempotency key and
    #: exact thread/generation an external invoke was attempted for,
    #: written BEFORE that invoke; ``None`` when nothing was dispatched.
    dispatch_key: str | None = None
    dispatch_thread_id: str | None = None
    dispatch_generation: int | None = None
    dispatch_attempted_at: str | None = None


def _ci_repair_wake_from_row(row: sqlite3.Row) -> CiRepairWake:
    return CiRepairWake(
        project_key=str(row["project_key"]),
        merge_sha=str(row["merge_sha"]),
        repository=str(row["repository"]),
        pr_number=int(row["pr_number"]),
        candidate_branch=str(row["candidate_branch"]),
        candidate_sha=str(row["candidate_sha"]),
        packet=packet_from_dict(json.loads(row["packet_json"])),
        state=str(row["state"]),
        thread_id=row["thread_id"],
        generation=(
            None if row["generation"] is None else int(row["generation"])
        ),
        attempts=int(row["attempts"]),
        reason=row["reason"],
        corrective_merge_sha=row["corrective_merge_sha"],
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        claim_token=row["claim_token"],
        claim_expires_at=row["claim_expires_at"],
        dispatch_key=row["dispatch_key"],
        dispatch_thread_id=row["dispatch_thread_id"],
        dispatch_generation=(
            None
            if row["dispatch_generation"] is None
            else int(row["dispatch_generation"])
        ),
        dispatch_attempted_at=row["dispatch_attempted_at"],
    )


@dataclass(frozen=True, slots=True)
class StaleCiRepairRegistration:
    """Typed, stable non-write outcome of :meth:`CodexMerger.
    register_ci_repair` when the exact ``ci_merge_ledger`` identity this
    registration would bind is no longer the live ``failed`` row at the
    moment of the compare-and-set (INFRA-375, Sol correction 558fe7f6,
    PACKET 5): a concurrent successful successor
    (``CiWindow._supersede_failed_item``) or reviewer repair
    (``CiWindow.bind_reviewer_repair_in``) already corrected it first.

    Never raised as an exception -- the caller (``CiSettlementTick.
    tick_project``) treats this exactly like "nothing to register" and
    moves on: no wake row, no ``ci_repair.registered`` event, no
    delivery attempt. ``stale`` is always ``True`` so a caller that only
    knows the narrow ``CiRepairPort`` protocol can distinguish this from
    an ordinary :class:`CiRepairWake` with ``getattr(result, "stale",
    False)`` -- a real wake never carries that attribute, so the same
    check returns ``False`` for it without either side importing the
    other's concrete type.
    """

    project_key: str
    merge_sha: str
    reason: str
    stale: bool = True


@dataclass(frozen=True, slots=True)
class StaleCiRepairClaim:
    """Typed, stable non-write outcome of :meth:`CodexMerger.
    claim_ci_repair_delivery` when the exact ``ci_merge_ledger`` identity
    this wake's delivery claim would act on is no longer the live
    ``failed`` row at the moment of the compare-and-set (INFRA-375
    correction 183f12dd, Sol packet 2): a concurrent successful
    successor or reviewer repair already corrected it -- whether before
    this call started or by winning the ``BEGIN IMMEDIATE`` write lock
    first.

    Distinct from ``None`` (an ordinary busy claim held live elsewhere,
    or a wake not currently ``pending``): a caller that conflated the two
    could not tell "retry later" from "this failure is already resolved
    -- never dispatch it, retirement is what closes it now". Never
    raised as an exception. Proven and returned BEFORE
    :func:`_requeue_expired_ci_repair_claims` runs for this call, so a
    stale actionability attempt is zero-write end to end: it never
    invokes -- and therefore never mutates -- the expired-claim sweep as
    a side effect. ``stale`` is always ``True`` so a caller that only
    knows the narrow delivery-claim surface can distinguish this from an
    ordinary token with ``getattr(result, "stale", False)`` -- a real
    ``str`` token and ``None`` alike return ``False`` for that check.
    """

    project_key: str
    merge_sha: str
    reason: str
    stale: bool = True


@dataclass(frozen=True, slots=True)
class WakeDispatch:
    """A durable dispatch receipt for one candidate wake (INFRA-301).

    Mirrors ``ci_repair_wakes``' dispatch receipt shape (migration 0081)
    but for ``wake_deliveries``: written under the live delivery claim
    BEFORE the external invoke, naming the stable idempotency key
    rendered into the envelope, the exact thread/generation it was
    computed against, and the digest of the exact input dispatched. A
    deliverer that crashes after a successful invoke leaves this
    receipt behind so the next claimant reconciles the exact downstream
    task for the key instead of invoking again.
    """

    event_id: str
    dispatch_key: str
    thread_id: str
    generation: int
    dispatched_at: str
    input_digest: str


@dataclass(frozen=True, slots=True)
class AdmissionProof:
    """Durable proof that a dispatched candidate's INPUT actually reached
    the preserved Reviewer task (INFRA-301) -- never merely that the
    transport call carrying it returned success.

    ``kind`` is ``"turn_item"`` when the proof is a durably observed
    turn item inside the exact dispatched thread/generation carrying the
    rendered envelope, ``"queue_receipt"`` when it is a durable receipt
    from the delivery queue naming the exact accepted item, or
    ``"steer_receipt"`` when it is a durable receipt from a steer
    delivered into an already-open turn. The ``dispatch_key``/
    ``dispatched_at`` pair binds this proof to the exact
    :class:`WakeDispatch` receipt it completes; ``observed_at`` is when
    the proof itself was read. The trailing optional fields are
    populated only for the matching ``kind`` -- ``None`` for the others.

    Sol C01/C02 (INFRA-301 correction 1ac287d8): ``input_digest`` is the
    digest of the COMPLETE text actually observed downstream (contract
    prefix included), never a value copied from the request, and
    ``admitted_at`` is the AUTHORITATIVE admission timestamp the
    downstream item/receipt itself carries (a turn item's own
    timestamp, or its turn's creation time when the item carries none;
    a queue item's own timestamp) -- never ``observed_at``. The durable
    commit (:meth:`CodexMerger.record_wake_delivery_success`) refuses a
    proof whose identity does not match the row's receipt and candidate
    exactly, or whose ``admitted_at`` is missing, unparseable, naive, or
    earlier than ``dispatched_at``.
    """

    kind: str
    project_key: str
    event_id: str
    issue_id: str
    candidate_sha: str
    thread_id: str
    generation: int
    input_digest: str
    dispatch_key: str
    dispatched_at: str
    observed_at: str
    turn_id: str | None = None
    item_id: str | None = None
    queue_item_id: str | None = None
    turn_created_at: str | None = None
    turn_status: str | None = None
    admitted_at: str | None = None

    def as_json(self) -> str:
        """Compact, sorted-key JSON -- stable for storage and hashing."""

        return json.dumps(
            {
                "kind": self.kind,
                "project_key": self.project_key,
                "event_id": self.event_id,
                "issue_id": self.issue_id,
                "candidate_sha": self.candidate_sha,
                "thread_id": self.thread_id,
                "generation": self.generation,
                "input_digest": self.input_digest,
                "dispatch_key": self.dispatch_key,
                "dispatched_at": self.dispatched_at,
                "observed_at": self.observed_at,
                "turn_id": self.turn_id,
                "item_id": self.item_id,
                "queue_item_id": self.queue_item_id,
                "turn_created_at": self.turn_created_at,
                "turn_status": self.turn_status,
                "admitted_at": self.admitted_at,
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    @classmethod
    def from_json(cls, text: str) -> AdmissionProof:
        data = json.loads(text)
        return cls(
            kind=str(data["kind"]),
            project_key=str(data["project_key"]),
            event_id=str(data["event_id"]),
            issue_id=str(data["issue_id"]),
            candidate_sha=str(data["candidate_sha"]),
            thread_id=str(data["thread_id"]),
            generation=int(data["generation"]),
            input_digest=str(data["input_digest"]),
            dispatch_key=str(data["dispatch_key"]),
            dispatched_at=str(data["dispatched_at"]),
            observed_at=str(data["observed_at"]),
            turn_id=data.get("turn_id"),
            item_id=data.get("item_id"),
            queue_item_id=data.get("queue_item_id"),
            turn_created_at=data.get("turn_created_at"),
            turn_status=data.get("turn_status"),
            admitted_at=data.get("admitted_at"),
        )


#: The admission-proof kinds a durable commit accepts, each with the
#: downstream identity it MUST carry (Sol C01: fail closed for missing
#: identity, never stamp the request's identity onto unrelated text).
#:
#: INFRA-393 (design section (c) O3): ``"channel_receipt"`` is the seat
#: reviewer's own admission kind -- proof that a durable ``seat_packets``
#: row was fetched, not that a Codex turn/queue item observed the
#: rendered text. It reuses the SAME two existing fields
#: ``queue_receipt``/``turn_item`` already carry rather than growing the
#: proof shape: ``queue_item_id`` holds the packet's ``packet_id`` and
#: ``item_id`` holds its ``receipt_id`` (see
#: :func:`_channel_receipt_binds_to_seat_packet` for the additional,
#: kind-specific transaction check this identity feeds).
_ADMISSION_KIND_IDENTITY: dict[str, tuple[str, ...]] = {
    "turn_item": ("turn_id", "item_id"),
    "steer_receipt": ("turn_id", "item_id"),
    "queue_receipt": ("queue_item_id",),
    "channel_receipt": ("queue_item_id", "item_id"),
}


def parse_admission_moment(value: object) -> datetime | None:
    """An ISO-8601 timestamp as an AWARE ``datetime``, or ``None`` for
    anything missing, unparseable, or naive (Sol C02/C06: a timestamp
    that cannot be interpreted is uncertainty, never evidence)."""

    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment


def admission_proof_defect(
    admission: AdmissionProof,
    *,
    project_key: str,
    event_id: str,
    thread_id: str,
    generation: int,
) -> str | None:
    """The first reason ``admission`` cannot stand on its own as proof
    for exactly this delivery, or ``None`` when it is self-consistent.
    Row-bound identity (the dispatch receipt, candidate, issue) is
    checked separately, inside the commit transaction."""

    if (
        admission.project_key != project_key
        or admission.event_id != event_id
        or admission.thread_id != thread_id
        or admission.generation != generation
    ):
        return "identity_mismatch"
    required = _ADMISSION_KIND_IDENTITY.get(admission.kind)
    if required is None:
        return "unknown_kind"
    for field in required:
        value = getattr(admission, field)
        if not isinstance(value, str) or not value:
            return f"missing_{field}"
    if not admission.dispatch_key or not admission.input_digest:
        return "missing_receipt_binding"
    dispatched = parse_admission_moment(admission.dispatched_at)
    if dispatched is None:
        return "dispatched_at_unparseable"
    admitted = parse_admission_moment(admission.admitted_at)
    if admitted is None:
        return "admitted_at_unparseable"
    if admitted < dispatched:
        return "admitted_before_dispatch"
    return None


#: INFRA-317's durable stall marker; each names the provider turn the
#: strict continuation consumed (see :meth:`CodexMerger.consumed_turn_ids`).
CONSUMED_TURN_MARKER_EVENT = "wake.completed_turn_stalled"


def wake_dispatch_key(
    project_key: str,
    event_id: str,
    thread_id: str,
    generation: int,
    input_digest: str,
) -> str:
    """Deterministic idempotency key for one candidate-wake dispatch
    attempt (INFRA-301): the SHA-256 hex digest of the five binding
    values joined by ``\\n``. Identical inputs always compute the
    identical key, which is what makes a replayed dispatch attempt
    (same project, event, thread, generation, and rendered input)
    recognizable as the SAME attempt rather than a new one.
    """

    payload = "\n".join(
        (project_key, event_id, thread_id, str(generation), input_digest)
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def wake_input_digest(text: str) -> str:
    """SHA-256 hex digest of the exact rendered envelope text dispatched
    (INFRA-301) -- the durable binding between a dispatch receipt and
    the precise input it was computed over."""

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class PendingAdmissionBinding:
    """Everything an owner-scoped pending-wake reconciliation proved with
    zero writes BEFORE it read the owner (Sol a9fc693f C01/C02), carried
    verbatim into :meth:`CodexMerger.record_pending_wake_admission` so the
    final compare-and-set re-proves the same authority against durable
    state as it is at commit time, never a pre-await snapshot.

    ``lease_*``: the exact Sol-owned worktree lease -- id, project, issue,
    submitted candidate, ``writer_role``, the ``writer_ref`` naming the
    exact Reviewer task and generation, and the ``writer_generation`` that
    every writer transfer increments. ``manifest_*``: the registered
    immutable artifact -- path and content digest -- plus the immutable
    event payload (``status``/``base_sha``/``branch``) the row committed;
    the manifest is re-read against them inside the transaction from
    ``manifest_root``. INFRA-411: the stat fields are NOT carried here;
    the content digest is the identity."""

    lease_id: str
    lease_issue_id: str
    lease_candidate_sha: str
    lease_writer_role: str
    lease_writer_ref: str
    lease_writer_generation: int
    manifest_root: Path
    manifest_path: str
    manifest_digest: str
    status: str
    base_sha: str
    branch: str


def _lease_binding_holds(
    connection: Any, project_key: str, binding: PendingAdmissionBinding
) -> bool:
    """Inside the commit transaction: the lease still exists, is live
    (``active``/``checkpointed``), belongs to the project and issue, is
    bound to the candidate, and carries the EXACT Sol writer authority
    (role, task:generation reference, writer generation) that was proven
    before the owner read. A transfer, reclaim, re-issue or candidate
    change since then fails closed."""

    lease = connection.execute(
        "SELECT state, project_key, issue_id, submitted_candidate_sha, "
        "writer_role, writer_ref, writer_generation FROM worktree_leases "
        "WHERE lease_id = ?",
        (binding.lease_id,),
    ).fetchone()
    return (
        lease is not None
        and str(lease["state"]) in ("active", "checkpointed")
        and str(lease["project_key"]) == project_key
        and str(lease["issue_id"]) == binding.lease_issue_id
        and lease["submitted_candidate_sha"] == binding.lease_candidate_sha
        and canonical_writer_role(lease["writer_role"])
        == canonical_writer_role(binding.lease_writer_role)
        and lease["writer_ref"] == binding.lease_writer_ref
        and lease["writer_generation"] == binding.lease_writer_generation
    )


def _manifest_binding_holds(
    connection: Any,
    project_key: str,
    event_id: str,
    binding: PendingAdmissionBinding,
) -> bool:
    """Inside the commit transaction: the row still names the SAME
    registered artifact (path and content digest) and the same immutable
    payload, and the file on disk still reads back as exactly that
    artifact. A rewritten row changes the digest or the payload, and any
    content change fails the digest on the re-read; either fails closed.
    INFRA-411: the stored stat fields are advisory and never compared."""

    row = connection.execute(
        "SELECT manifest_path, manifest_digest, "
        "status, base_sha, branch FROM wake_deliveries "
        "WHERE project_key = ? AND event_id = ?",
        (project_key, event_id),
    ).fetchone()
    if row is None:
        return False
    if (
        str(row["manifest_path"]) != binding.manifest_path
        or str(row["manifest_digest"]) != binding.manifest_digest
        or str(row["status"]) != binding.status
        or str(row["base_sha"]) != binding.base_sha
        or str(row["branch"]) != binding.branch
    ):
        return False
    try:
        snapshot = read_manifest_snapshot(
            Path(binding.manifest_path),
            root=binding.manifest_root,
            expected_digest=binding.manifest_digest,
        )
    except ManifestError:
        return False
    manifest = snapshot.manifest
    return (
        manifest.event_id == event_id
        and manifest.status == binding.status
        and manifest.base_sha == binding.base_sha
        and manifest.branch == binding.branch
    )


@dataclass(frozen=True, slots=True)
class PendingReconciliationRecord:
    """What the ATOMIC pending reconciliation committed, read back from the
    ``wake_admission.committed`` event it wrote in the same transaction as
    the proof and delivery: the lease binding AND the complete proof/receipt
    identity (task, generation, dispatch key, input digest, turn, item).
    Replay is authorized only by a record whose every member matches the
    current proof (Sol 6713bfdd, 1ae19be1)."""

    lease_id: str
    lease_writer_ref: str
    lease_writer_generation: int
    thread_id: str
    generation: int
    dispatch_key: str
    input_digest: str
    turn_id: str | None
    item_id: str | None


def _pending_reconciliation_binding(
    connection: Any, project_key: str, event_id: str
) -> PendingReconciliationRecord | None:
    """The record of the ATOMIC pending reconciliation, taken from the
    NEWEST ``wake_admission.committed`` event of this wake -- and only
    when that newest event is the pending reconciliation's own. A newer
    ordinary admission (a channel replacement followed by normal delivery)
    supersedes the older pending-reconciliation authority: it is never
    skipped to reuse an older lease tuple (Sol 1ae19be1). ``None`` when
    the wake's CURRENT proof was not attached by that transition."""

    row = connection.execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND aggregate_id = ? ORDER BY sequence DESC LIMIT 1",
        ("wake_admission.committed", f"wake:{project_key}:{event_id}"),
    ).fetchone()
    if row is None:
        return None
    payload = json.loads(str(row["payload_json"]))
    if payload.get("pending_reconciled") is not True:
        return None
    lease_id = payload.get("lease_id")
    writer_ref = payload.get("lease_writer_ref")
    writer_generation = payload.get("lease_writer_generation")
    thread_id = payload.get("thread_id")
    generation = payload.get("generation")
    dispatch_key = payload.get("dispatch_key")
    input_digest = payload.get("input_digest")
    turn_id = payload.get("turn_id")
    item_id = payload.get("item_id")
    if not (
        isinstance(lease_id, str)
        and lease_id
        and isinstance(writer_ref, str)
        and isinstance(writer_generation, int)
        and isinstance(thread_id, str)
        and isinstance(generation, int)
        and isinstance(dispatch_key, str)
        and isinstance(input_digest, str)
    ):
        return None
    return PendingReconciliationRecord(
        lease_id=lease_id,
        lease_writer_ref=writer_ref,
        lease_writer_generation=writer_generation,
        thread_id=thread_id,
        generation=generation,
        dispatch_key=dispatch_key,
        input_digest=input_digest,
        turn_id=turn_id if isinstance(turn_id, str) else None,
        item_id=item_id if isinstance(item_id, str) else None,
    )


def _other_custody_exists(connection: Any, project_key: str, *, event_id: str) -> bool:
    """Inside the commit transaction (Sol a9fc693f C03): true iff ANY other
    wake of the project holds custody -- ``delivered``/``admitted``, or
    ``claimed`` whether the claim is live, expired or undated. The bounded
    exact-row repair never settles another row's claim and never treats an
    expired claim as free, so a late success from that claimant cannot race
    this reconciliation into two delivered candidates; the ordinary
    delivery lifecycle settles the conflicting row separately.

    INFRA-280: the custody state list is
    ``transport_state.WAKE_DELIVERY_CUSTODY_STATES`` -- deliberately wider
    than :func:`_reviewer_is_held`'s (any claim counts here, live or
    expired; see that constant's docstring for why the two sets differ)."""

    custody = tuple(sorted(WAKE_DELIVERY_CUSTODY_STATES))
    placeholders = ",".join("?" * len(custody))
    return (
        connection.execute(
            "SELECT 1 FROM wake_deliveries WHERE project_key = ? "
            f"AND event_id != ? AND state IN ({placeholders}) "
            "LIMIT 1",
            (project_key, event_id, *custody),
        ).fetchone()
        is not None
    )


def _admission_binds_to_row(
    connection: Any,
    project_key: str,
    event_id: str,
    admission: AdmissionProof,
    *,
    thread_id: str,
    generation: int,
) -> bool:
    """Inside the commit transaction (Sol C01): the row must carry a
    dispatch receipt and EVERY receipt field, plus the row's own
    candidate and issue, must equal the proof's. A row with no receipt
    has nothing to bind a proof to and fails closed."""

    row = connection.execute(
        "SELECT dispatch_key, dispatch_thread_id, dispatch_generation, "
        "dispatched_at, input_digest, candidate_sha, issue_id "
        "FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
        (project_key, event_id),
    ).fetchone()
    if row is None or row["dispatch_key"] is None:
        return False
    return (
        row["dispatch_key"] == admission.dispatch_key
        and row["dispatch_thread_id"] == thread_id
        and row["dispatch_generation"] == generation
        and row["dispatched_at"] == admission.dispatched_at
        and row["input_digest"] == admission.input_digest
        and row["candidate_sha"] == admission.candidate_sha
        and row["issue_id"] == admission.issue_id
    )


def _channel_receipt_binds_to_seat_packet(
    connection: Any,
    admission: AdmissionProof,
    *,
    thread_id: str,
) -> bool:
    """INFRA-393 design section (c) O3, "Added checks": inside the SAME
    commit transaction as :func:`_admission_binds_to_row`, a
    ``"channel_receipt"`` proof must ALSO bind to a durable
    ``seat_packets`` row that is actually ``received`` under the exact
    dispatch key this delivery dispatched, fetched by the exact session
    that is still this seat's active binding.

    ``admission.queue_item_id`` carries the packet's ``packet_id``,
    ``admission.item_id`` its ``receipt_id`` (see
    :data:`_ADMISSION_KIND_IDENTITY`). Fails closed (``False``, zero
    writes from the caller's transaction) whenever any of the following
    is true, never treating an unreadable or absent fact as proof:

    - the ``seat_packets`` table itself is absent (a deployment that
      has not yet run migration 0128, or a database this proof was
      never meant to run against) -- read DEFENSIVELY, never a crash;
    - no row matches ``packet_id``, or its ``state`` is not
      ``'received'``, or its ``dispatch_key`` does not equal the
      proof's ``dispatch_key``, or its ``receipt_id`` does not equal
      ``admission.item_id``;
    - the channel's own thread (``thread_id``, this seat's ``cell_id``)
      has no ACTIVE ``worker_bindings`` row, or that row's
      ``session_id`` does not equal the packet's own recorded
      ``session_id`` -- the binding may have rotated between the seat
      fetching the packet (``O2``, which itself only accepted a fetch
      from what was THEN the active session) and this later admission
      commit, and a moved binding must never let a stale receipt settle.
    """

    try:
        packet = connection.execute(
            "SELECT state, dispatch_key, receipt_id, session_id "
            "FROM seat_packets WHERE packet_id = ?",
            (admission.queue_item_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        # No ``seat_packets`` table at all -- never proof, never a crash.
        return False
    if (
        packet is None
        or str(packet["state"]) != "received"
        or packet["dispatch_key"] != admission.dispatch_key
        or packet["receipt_id"] != admission.item_id
    ):
        return False
    binding = connection.execute(
        "SELECT session_id FROM worker_bindings "
        "WHERE cell_id = ? AND state = 'active'",
        (thread_id,),
    ).fetchone()
    if binding is None:
        return False
    return str(binding["session_id"]) == str(packet["session_id"])


def github_administrative_reproof(
    *,
    projects: Mapping[str, ProjectConfig],
    github: MergeClient,
    harness_opened: HarnessOpened,
) -> Callable[[str, CandidateManifest], bool]:
    """Build the ``administrative_reproof`` callable
    :class:`CodexMerger` accepts for its ``"missing_pull_request"``
    fresh-attempt recovery (INFRA-340 Sol correction e64b01cc).

    Reuses ``merge.GitHubIntakeGate`` -- the SAME read-only proof the
    ordinary intake boundary already trusts -- to confirm, on a live
    read, that a genuine open pull request now exists at the exact
    candidate head with base equal to the project's integration
    branch. ``GitHubIntakeGate.validate`` alone is not sufficient here:
    it succeeds vacuously when there is NO open pull request at all
    (the ordinary intake case), which is exactly the condition this
    repair must NOT accept -- so this additionally requires that
    exactly one open pull request exists before delegating to it for
    the rest of the identity/state proof (open, non-draft, exact head
    SHA, exact base branch, cleanly mergeable, same-repository).

    Imports ``merge`` lazily (call time, not module load time): ``merge``
    imports ``review_intake``, which imports THIS module for
    ``ReviewerChannel``, so a module-level import here would cycle.
    """

    from hermes_orchestrator.github import GitHubError
    from hermes_orchestrator.merge import (
        CandidateRejected,
        GitHubIntakeGate,
        OpenPullRequestOccupied,
    )
    from hermes_orchestrator.pull_request_ownership import harness_opened_pulls

    # INFRA-532: only pull requests the Harness opened count toward
    # "exactly one open pull request" -- here and in the gate it
    # delegates to.
    gate = GitHubIntakeGate(
        projects=projects, github=github, harness_opened=harness_opened
    )

    def reproof(project_key: str, candidate: CandidateManifest) -> bool:
        project = projects.get(project_key)
        if project is None:
            return False
        try:
            summaries = github.list_open_pulls(
                project.github_repo, base=project.integration_branch
            )
        except GitHubError:
            return False
        summaries = harness_opened_pulls(harness_opened, project_key, summaries)
        if len(summaries) != 1:
            return False
        try:
            gate.validate(project_key, candidate)
        except (CandidateRejected, OpenPullRequestOccupied):
            return False
        return True

    return reproof


def is_seat_runtime_identity(executor: Any, thread_id: str) -> bool:
    """Is ``thread_id`` a seat-runtime CELL id (a ``project_cells`` or
    ``worker_bindings`` cell) rather than a Codex App-Server thread?

    The ONE rule behind "a cell id is never sent to the Codex App
    Server": ``merge_flow._StackRouter`` routes by it, and INFRA-533
    makes ``codex_queue.CodexQueueDelivery.deliver`` refuse by it, so a
    single-runtime Codex stack wired over a Claude seat's channel never
    touches that seat's wake. A pure read.
    """

    row = executor.execute(
        "SELECT EXISTS(SELECT 1 FROM project_cells WHERE cell_id = ?) "
        "OR EXISTS(SELECT 1 FROM worker_bindings WHERE cell_id = ?)",
        (thread_id, thread_id),
    ).fetchone()
    return bool(row is not None and row[0])


class CodexMerger:
    """Create, resume, and interrogate one durable Merger thread per project."""

    def __init__(
        self,
        *,
        rpc: RpcRequester,
        database: Database,
        projects: Mapping[str, ProjectConfig],
        prompt_file: Path,
        now: Callable[[], datetime] | None = None,
        request_timeout: float = 60.0,
        wake_claim_lease_seconds: float = 300.0,
        merger_binding: Callable[[str], RoleBinding] | None = None,
        package_binder: SeatPackageBinderPort | None = None,
        package_store: RolePackageStore | None = None,
        provider_sessions: ProviderSessionReceipts | None = None,
        software_revision: str | None = None,
        cohort: Callable[[str], tuple[str, str] | None] | None = None,
        administrative_reproof: (
            Callable[[str, CandidateManifest], bool] | None
        ) = None,
    ) -> None:
        if request_timeout <= 0:
            raise ValueError("request timeout must be positive")
        if wake_claim_lease_seconds < 0:
            raise ValueError("wake claim lease must not be negative")
        # INFRA-215: the merger's model is now a per-project configured
        # role binding rather than a single constant. ``None`` means the
        # legacy binding equivalent (runtime "codex", model MERGER_MODEL,
        # provider MERGER_PROVIDER), applied uniformly, so a caller that
        # never configures roles sees byte-for-byte identical behavior.
        self._merger_binding: Callable[[str], Any] = merger_binding or (
            lambda project_key: _LegacyMergerBinding()
        )
        self._package_binder = package_binder
        self._package_store = package_store
        # INFRA-215 Slice A: optional so every existing caller/test that
        # does not pass it is byte-compatible -- a merger composed
        # without this collaborator records no provider-session
        # receipt, exactly as before.
        self._provider_sessions = provider_sessions
        # INFRA-215 Slice A (hardening): the immutable, pre-launch
        # software revision this merger was launched under -- passed in
        # by the caller, NEVER sampled from ``runtime_activations`` (or
        # anywhere else) inside this module. ``cohort`` resolves the
        # live experiment/variant a receipt attributes a launch to,
        # keyed by project -- ``None`` (unwired) records the explicit
        # ordinary/no-experiment cohort.
        self._software_revision = software_revision
        self._cohort = cohort
        self._wake_claim_lease_seconds = wake_claim_lease_seconds
        # INFRA-340 Sol correction e64b01cc: optional so every existing
        # caller/test that does not pass it is byte-compatible -- with
        # no reproof wired, a completed same-candidate owner row is
        # never eligible for the fresh-attempt recovery in
        # ``register_wake`` and stays exactly as terminal as it is
        # today. When wired (``github_administrative_reproof`` below,
        # composed by the caller with its own ``MergeClient``), it is
        # invoked with the project key and the fresh event's OWN
        # candidate manifest, and must be side-effect-free and
        # exception-safe from this class's perspective -- any
        # exception it raises is treated as "not re-proven" (fail
        # closed, never adopt on an uncertain read).
        self._administrative_reproof = administrative_reproof
        self._rpc = rpc
        self._database = database
        # INFRA-215 Slice A (hardening per re-review of 858a92b): the
        # events journal this class durably freezes the pre-launch
        # cohort/software-revision under -- an internal implementation
        # detail (no new constructor parameter; ``EventStore`` is a
        # stateless wrapper over ``database``), so a LATER process
        # (crash recovery, a restart) recovers the launch-time values
        # rather than re-resolving its OWN live cohort/revision.
        self._events = EventStore(database)
        self._projects = dict(projects)
        self._contract = prompt_file.read_text(encoding="utf-8")
        self._now = now or (lambda: datetime.now(UTC))
        self._timeout = request_timeout
        # INFRA-187/INFRA-215: fail closed at construction -- every
        # configured project's binding must resolve to a usable identity
        # before any thread or channel exists for ANY of them. Checked
        # again per project at first use (see ``_configured_identity``),
        # so a binding that becomes unsupported later is caught before
        # any RPC or write, not merely at startup.
        for project_key in self._projects:
            self._configured_identity(project_key)

    def _configured_identity(self, project_key: str) -> tuple[str, str]:
        """Resolve and validate this project's CURRENTLY configured merger
        binding, returning ``(model, provider)``.

        INFRA-215: fails closed with :class:`MergerBindingUnsupported`
        rather than ever silently substituting a default -- called at
        construction for every configured project and again here at
        every per-project first use, before any RPC or write.
        """

        binding = self._merger_binding(project_key)
        return _validate_merger_binding(binding)

    def _resolve_bound_contract(
        self, seat_id: str, generation: int
    ) -> _ProjectScopedContract | None:
        """The verified, project-scoped contract bound to this EXACT seat
        generation, or ``None`` when the seat is GENUINELY unbound.

        INFRA-215 correction: a ``seat_package_bindings`` row existing is
        a durable promise that this generation's instructions, ordered
        required/optional skills, goal, and model are immutable and
        resolvable -- so this distinguishes "genuinely never bound"
        (``None``, no row at all: the caller takes the explicit legacy
        source-file path) from "bound but untrustworthy" (raises
        :class:`MergerPackageIntegrityLost` -- a missing snapshot, JSON
        that does not parse to the expected shape, or content whose
        recomputed sha256 no longer equals the bound ``content_hash``).
        The latter NEVER degrades to a default: no thread creation,
        replacement, provider message, or channel mutation may proceed
        past it.

        ``None`` is also returned when no ``package_store`` is wired at
        all -- that is a deployment that never adopted seat-package
        binding, identical to "no row", not a corruption signal.
        """

        if self._package_store is None:
            return None
        binding = self._package_store.bound(seat_id, generation)
        if binding is None:
            return None
        return self._contract_from_binding(binding)

    def _contract_from_binding(
        self, binding: SeatPackageBinding
    ) -> _ProjectScopedContract:
        """Verify one seat-package binding and return its project-scoped
        contract, or raise :class:`MergerPackageIntegrityLost`.

        The single integrity gate shared by
        :meth:`_resolve_bound_contract` (the generation's immutable
        LAUNCH binding, which backs its proven model and durable goal)
        and :meth:`_resolve_operative_contract` (the package it is
        actually operating under, which backs the contract body) -- so
        the two can never disagree about what makes a binding
        trustworthy.
        """

        snapshot = self._package_store.snapshot(binding.content_hash)
        if snapshot is None:
            raise MergerPackageIntegrityLost("snapshot_missing")
        try:
            payload = json.loads(snapshot.canonical_json)
        except ValueError as error:
            raise MergerPackageIntegrityLost("snapshot_unparseable") from error
        if not isinstance(payload, dict):
            raise MergerPackageIntegrityLost("snapshot_unparseable")
        recomputed = hashlib.sha256(
            snapshot.canonical_json.encode("utf-8")
        ).hexdigest()
        if recomputed != binding.content_hash:
            raise MergerPackageIntegrityLost("hash_mismatch")
        return _project_scoped_contract_from_payload(payload)

    def _resolve_operative_contract(
        self, seat_id: str, generation: int
    ) -> _ProjectScopedContract | None:
        """The contract this seat generation is OPERATING under -- the
        package it adopted at its last supported transition, else its
        own immutable launch package, else ``None`` when genuinely
        unbound (INFRA-304, Sol correction ce7bed08).

        This is what :meth:`_contract_delivery_for` renders from, so a
        restart, a resume, or a post-compaction re-render of an
        already-adopted channel reproduces exactly the body that was
        delivered and recorded -- rather than reverting to the
        pre-adoption package while ``reviewer_channels.contract_version``
        claims the new one. Identity and goal deliberately keep reading
        :meth:`_resolve_bound_contract` instead: those describe the
        worker that is actually running, and an adoption must never
        silently restate a busy channel's proven model.

        Same integrity contract as :meth:`_resolve_bound_contract`:
        ``None`` only for a genuinely unbound seat (or an unwired
        package store), never a silent downgrade -- an untrustworthy
        binding raises :class:`MergerPackageIntegrityLost`.
        """

        if self._package_store is None:
            return None
        binding = self._package_store.operative(seat_id, generation)
        if binding is None:
            return None
        return self._contract_from_binding(binding)

    def _channel_identity_for_thread(
        self, thread_id: str, generation: int
    ) -> tuple[str, str | None] | None:
        """``(project_key, contract_version)`` for the live channel this
        exact ``(thread_id, generation)`` names, or ``None``.

        INFRA-304: the contract body a delivery carries depends on
        whether the channel has ALREADY adopted
        :data:`MERGER_CONTRACT_VERSION`, and resolving the desired
        package needs the project key -- but two of the three call sites
        that render a contract prefix
        (``pending_wake_admission``/``completed_turn_stall``, which
        RE-render a previously dispatched message to verify its receipt
        digest) pass only the thread/generation pair. Reading both facts
        here, from the one table that already holds them, keeps all three
        sites rendering byte-identical text without changing any
        caller's signature.

        ``reviewer_channels`` is keyed by ``project_key`` with one row per
        project, so a thread id matches at most one row. This is a plain
        read on the module's single shared connection, so it composes
        safely inside a caller's open transaction (exactly as
        ``_resolve_bound_contract``'s store reads already do).
        """

        row = self._database.execute(
            "SELECT project_key, contract_version FROM reviewer_channels "
            "WHERE thread_id = ? AND generation = ? LIMIT 1",
            (thread_id, generation),
        ).fetchone()
        if row is None:
            return None
        version = row["contract_version"]
        return str(row["project_key"]), (None if version is None else str(version))

    def _resolve_desired_contract(
        self, project_key: str
    ) -> tuple[str, RolePackageSnapshot] | None:
        """The contract body the CURRENT configuration would package for
        this project's merger role, with the snapshot it came from.

        INFRA-304 (Sol correction f522683d): an already-bound channel's
        frozen package predates ``prompts/review-contract.md``, so
        replaying its bound body would adopt nothing. The supported
        package transition therefore renders what
        ``SeatPackageBinder.preview_snapshot`` resolves RIGHT NOW --
        exactly the package a replacement thread would be bound to --
        and the caller records that snapshot's content hash as the
        delivered identity once the delivery is confirmed. The bound
        generation's own immutable binding is never rewritten; package
        history stays append-only.

        ``None`` whenever the desired package cannot be resolved -- no
        binder wired, a binder without this surface, a role with no
        durable prompt file, or any resolution failure -- and the caller
        falls back to the existing bound/source-file body. Resolution is
        attribution-shaped here, exactly as it is in ``seat_packages``:
        it must never be the reason a real candidate intake fails to
        reach the reviewer.
        """

        binder = self._package_binder
        preview = getattr(binder, "preview_snapshot", None)
        if preview is None:
            return None
        try:
            snapshot = preview(project_key, "merger")
            if snapshot is None:
                return None
            payload = json.loads(snapshot.canonical_json)
            if not isinstance(payload, dict):
                return None
            contract = _project_scoped_contract_from_payload(payload)
        except Exception as error:  # never block a real candidate delivery
            print(
                f"merger contract adoption for project {project_key!r} could "
                f"not resolve the desired package: {type(error).__name__}: "
                f"{error}; delivering the bound contract instead",
                file=sys.stderr,
            )
            return None
        return _render_project_scoped_contract(contract), snapshot

    def _resolve_provider_session_origin(
        self, thread_id: str, generation: int
    ) -> tuple[
        str | None,
        str | None,
        tuple[str, ...],
        tuple[str, ...],
        tuple[str, ...],
        str | None,
        str | None,
        str | None,
    ]:
        """The full immutable package origin bound to this exact
        ``(thread_id, generation)``, for the ONE provider-session
        receipt this class ever records (INFRA-215 Slice A, Task 4;
        hardened per independent review of d5d44af -- origin
        resolution is ALL-OR-NOTHING: either the complete, hash-
        verified origin, or an outright refusal to record anything).

        Returns ``(content_hash, package_id, capabilities,
        required_skills, optional_skills, goal_sha256,
        instructions_sha256, policy_hash)`` -- every field ``None``/
        empty ONLY when no ``package_store`` is wired or no binding
        exists at this exact generation (a genuinely unbound seat: a
        truthful receipt of the provider's acknowledgement with no
        package origin, never a fabricated one). Raises
        :class:`MergerPackageIntegrityLost` -- caught by
        :meth:`_record_provider_session`, which omits the receipt
        entirely (fail-open for the launch, logged) -- for a BOUND but
        untrustworthy seat: missing snapshot, a recomputed sha256 that
        does not equal BOTH the binding's and the snapshot's own
        ``content_hash`` (checked BEFORE the bytes are ever parsed as
        JSON, mirroring ``launch_packages.LaunchPackageMaterializer.
        for_seat``), or content that does not parse to the expected
        shape. A package-bound receipt must never claim a content hash
        while carrying incomplete or tampered origin metadata.
        """

        empty = (None, None, (), (), (), None, None, None)
        if self._package_store is None:
            return empty
        binding = self._package_store.bound(thread_id, generation)
        if binding is None:
            return empty
        snapshot = self._package_store.snapshot(binding.content_hash)
        if snapshot is None:
            raise MergerPackageIntegrityLost("snapshot_missing")
        recomputed = hashlib.sha256(
            snapshot.canonical_json.encode("utf-8")
        ).hexdigest()
        if recomputed != binding.content_hash or recomputed != snapshot.content_hash:
            raise MergerPackageIntegrityLost("hash_mismatch")
        try:
            payload = json.loads(snapshot.canonical_json)
        except ValueError as error:
            raise MergerPackageIntegrityLost("snapshot_unparseable") from error
        if not isinstance(payload, dict):
            raise MergerPackageIntegrityLost("snapshot_unparseable")
        package_id_raw = payload.get("package_id")
        package_id = (
            package_id_raw
            if isinstance(package_id_raw, str) and package_id_raw
            else None
        )
        required_skills = tuple(
            str(item) for item in (payload.get("required_skills") or ())
        )
        optional_skills = tuple(
            str(item) for item in (payload.get("optional_skills") or ())
        )
        binding_payload = payload.get("binding")
        capabilities = (
            tuple(str(item) for item in (binding_payload.get("capabilities") or ()))
            if isinstance(binding_payload, dict)
            else ()
        )
        goal_sha256 = hashlib.sha256(
            str(payload.get("goal") or "").encode("utf-8")
        ).hexdigest()
        instructions_sha256 = hashlib.sha256(
            str(payload.get("instructions") or "").encode("utf-8")
        ).hexdigest()
        policy_payload = payload.get("policy")
        resolved_policy_hash = _compute_policy_hash(
            policy_payload if isinstance(policy_payload, dict) else {}
        )
        return (
            binding.content_hash,
            package_id,
            capabilities,
            required_skills,
            optional_skills,
            goal_sha256,
            instructions_sha256,
            resolved_policy_hash,
        )

    def _resolved_cohort(self, project_key: str) -> tuple[str, str]:
        """The live experiment cohort ``project_key`` attributes a
        launch to, resolved through the caller-supplied ``cohort``
        callable -- the SAME source ``attribution_source.
        LiveAttributionSource`` uses -- falling back to the explicit
        ordinary/no-experiment cohort when unwired or reporting none.
        """

        if self._cohort is not None:
            try:
                resolved = self._cohort(project_key)
            except Exception:
                resolved = None
            if resolved is not None:
                return resolved
        return (ORDINARY_EXPERIMENT_ID, ORDINARY_VARIANT_ID)

    def _read_frozen_launch(
        self, thread_id: str
    ) -> tuple[str, str, str | None] | None:
        """The cohort and software revision FROZEN durably (INFRA-215
        Slice A, hardened per re-review of 858a92b) at the TRUE launch
        instant -- immediately after ``thread/start`` returned this
        exact ``thread_id``, in the same transaction as the
        'creating' -> 'configuring' state transition -- or ``None``
        when no such durable record exists.

        This is what :meth:`_finish_configuration` ALWAYS reads for its
        receipt, rather than re-resolving cohort/revision live: even a
        crash-recovery call, running in a DIFFERENT process (its own,
        different live cohort resolver and its own, different
        ``software_revision``) with a stuck ``configuring`` channel it
        did not itself launch, recovers the ORIGINAL launcher's frozen
        values instead of silently substituting its own. ``None`` --
        never guessed at, never defaulted -- means the caller must omit
        the receipt entirely (fail-open): a channel from before this
        durable freeze existed, or one whose freeze record is
        genuinely missing/malformed, must never let a live-resolved
        value be mistaken for the one that was actually frozen before
        launch.
        """

        row = self._database.execute(
            "SELECT payload_json FROM events WHERE "
            "event_type = 'provider_session.launch_frozen' "
            "AND aggregate_type = 'provider_session_launch' "
            "AND aggregate_id = ? ORDER BY sequence LIMIT 1",
            (thread_id,),
        ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload_json"])
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        experiment_id = payload.get("experiment_id")
        variant_id = payload.get("variant_id")
        if (
            not isinstance(experiment_id, str)
            or not experiment_id
            or not isinstance(variant_id, str)
            or not variant_id
        ):
            return None
        software_revision = payload.get("software_revision")
        return (
            experiment_id,
            variant_id,
            software_revision if isinstance(software_revision, str) else None,
        )

    def _record_provider_session(
        self,
        *,
        thread_id: str,
        generation: int,
        model: str,
        provider: str,
        experiment_id: str,
        variant_id: str,
        software_revision: str | None,
    ) -> None:
        """The ONE complete, package-bound provider-session
        acknowledgement this class ever records for a thread -- called
        exactly once, after ``_finish_configuration`` has bound the
        seat (when a ``package_binder``/``package_store`` are wired)
        and the channel's ``ready``-transition transaction has actually
        committed, i.e. the thread is proven (INFRA-215 Slice A, Task
        4; hardened per re-review of 858a92b).

        ``experiment_id``/``variant_id``/``software_revision`` are the
        FROZEN values the caller read back from the durable
        ``provider_session.launch_frozen`` record
        (:meth:`_read_frozen_launch`) -- the exact values captured at
        the TRUE launch instant, before ``thread/start`` -- never
        re-resolved here and never this (possibly different, possibly
        recovering-process) instance's own live cohort/software
        revision.

        Never allowed to fail the caller: a broken or unconfigured
        collaborator, an origin-integrity failure (omits the receipt
        entirely -- fail-open for the launch, logged), a refused
        (malformed/secret-shaped) thread id, or a genuinely failed
        write, is logged to stderr and otherwise swallowed.
        """

        if self._provider_sessions is None:
            return
        try:
            (
                content_hash,
                package_id,
                capabilities,
                required_skills,
                optional_skills,
                goal_sha256,
                instructions_sha256,
                resolved_policy_hash,
            ) = self._resolve_provider_session_origin(thread_id, generation)
        except MergerPackageIntegrityLost as error:
            print(
                "provider_sessions: omitting receipt for merger thread "
                f"{thread_id!r} generation {generation}: origin "
                f"integrity failure ({error.reason})",
                file=sys.stderr,
            )
            return
        try:
            self._provider_sessions.record(
                role="merger",
                seat_id=thread_id,
                generation=generation,
                content_hash=content_hash,
                package_id=package_id,
                capabilities=capabilities,
                required_skills=required_skills,
                optional_skills=optional_skills,
                goal_sha256=goal_sha256,
                instructions_sha256=instructions_sha256,
                policy_hash=resolved_policy_hash,
                runtime="codex",
                provider=provider,
                model=model,
                software_revision=software_revision,
                experiment_id=experiment_id,
                variant_id=variant_id,
                session_ref=thread_id,
                transport="codex_app_server",
            )
        except Exception as error:  # never fail the caller
            print(
                "provider_sessions.record failed for merger thread "
                f"{thread_id!r} generation {generation}: {error}",
                file=sys.stderr,
            )

    def _expected_identity_for_channel(
        self, project_key: str, thread_id: str, generation: int
    ) -> tuple[str, str]:
        """The identity an ACTIVE channel's persisted model/provider must
        match: the immutable package bound to its EXACT (thread_id,
        generation) when one exists -- INFRA-215 immutability, a config
        change after binding must never alter an active channel -- else
        today's currently configured identity. Propagates
        :class:`MergerPackageIntegrityLost` from a bound-but-untrustworthy
        seat rather than ever falling back silently.
        """

        contract = self._resolve_bound_contract(thread_id, generation)
        if contract is not None:
            return contract.model, MERGER_PROVIDER
        return self._configured_identity(project_key)

    async def _prove_adopted_identity(
        self,
        project_key: str,
        thread_id: str,
        generation: int,
        snapshot: _ThreadSnapshot,
    ) -> tuple[str, str]:
        """Prove ``snapshot`` (an already-read thread) actually carries the
        expected Sol model/provider for this seat generation (INFRA-303 Sol
        correction 32d4c11f, C11) -- never assume a readable thread is Sol
        just because it answered ``thread/read``. This is what
        :meth:`adopt_existing_task` (startup adoption) and
        :meth:`configure_adopted_thread` (reconcile-driven adoption) run
        BEFORE either one publishes the thread as ready: proving only
        thread STATUS, then stamping the merely-configured/-requested
        identity as verified, is exactly the gap this closes -- a readable
        task actually running a different model must never be represented
        as a verified Sol task.

        A persisted identity that names a DIFFERENT model or provider
        fails closed with :class:`MergerModelMismatch` immediately -- no
        recovery is attempted for a proven mismatch. The persisted
        ``model`` field is nullable ("Null when unavailable", v2
        ``Thread`` schema; ``modelProvider`` is required but is checked
        the same way defensively); when either is unavailable rather than
        wrong, this configures the thread explicitly through
        ``thread/resume`` carrying the expected model/provider and
        re-reads it to prove the persisted identity now matches, rather
        than ever trusting an assumed value. :class:`MergerModelMismatch`
        is raised if the identity still cannot be proven after that
        recovery attempt -- callers must never stamp ``model_verified_at``
        except with the exact ``(model, provider)`` this returns.
        """

        expected_model, expected_provider = self._expected_identity_for_channel(
            project_key, thread_id, generation
        )
        if snapshot.model is None or snapshot.provider is None:
            await self._rpc.request(
                "thread/resume",
                {
                    "threadId": thread_id,
                    "model": expected_model,
                    "modelProvider": expected_provider,
                    "sandbox": SANDBOX_MODE,
                    "config": session_guard_config(),
                },
                self._timeout,
            )
            snapshot = await self._read_thread(thread_id)
        if snapshot.model != expected_model or snapshot.provider != expected_provider:
            raise MergerModelMismatch(
                f"existing Sol task {thread_id} for {project_key} is "
                f"proven under model={snapshot.model!r} "
                f"provider={snapshot.provider!r}, expected "
                f"{expected_model!r}/{expected_provider!r}"
            )
        return expected_model, expected_provider

    async def _resume_adopted_configuring(
        self, project_key: str, thread_id: str
    ) -> MergerThread:
        """Resume a first-time startup-adoption channel a crash left
        ``configuring`` before :meth:`adopt_existing_task` ever proved
        its identity (INFRA-303 Sol correction 0bbc3600, C05).

        Runs the exact same :meth:`_load_persisted_thread` +
        :meth:`_prove_adopted_identity` proof :meth:`adopt_existing_task`
        itself runs BEFORE ever calling :meth:`_finish_configuration` --
        the generation passed to the proof is always ``1``, matching
        :meth:`adopt_existing_task`'s own call and the generation
        :meth:`_finish_configuration` always finalizes an adopted/created
        thread at (the row is still ``generation = 0`` here; ``1`` is the
        eventual bound seat generation, not what is currently persisted).

        A read failure or a proven mismatch leaves the row exactly
        ``configuring`` -- unchanged, so a later retry (another crash
        replay, or a corrected provider-side task) can still resume it --
        and raises: :class:`MergerThreadUncertain` for the former,
        :class:`MergerModelMismatch` (propagated from
        :meth:`_prove_adopted_identity`) for the latter. Neither ever
        stamps ``model_verified_at`` or ``ready``.
        """

        try:
            snapshot = await self._load_persisted_thread(project_key, thread_id)
        except CodexRequestFailed as error:
            raise MergerThreadUncertain(
                f"existing Sol task {thread_id} for {project_key} could "
                "not be read during adoption replay and requires operator "
                "reconciliation"
            ) from error
        model, provider = await self._prove_adopted_identity(
            project_key, thread_id, 1, snapshot
        )
        return await self._finish_configuration(
            project_key,
            thread_id,
            model=model,
            provider=provider,
            reservation_guard=True,
        )

    async def ensure_thread(self, project_key: str) -> MergerThread:
        """Return a usable persisted thread, creating or resuming as needed."""

        project = self._project(project_key)
        # INFRA-215: fail closed on an unsupported binding before any RPC
        # at all -- no auth check, no channel row.
        self._configured_identity(project_key)
        health = await self.verify_chatgpt_auth()
        if not health.eligible:
            raise MergerAuthRequired(
                "codex merger requires chatgpt authentication before any "
                "thread operation"
            )
        channel = self.read_channel(project_key)
        if channel is None:
            return await self._adopt_or_create(project_key, project)
        if channel.state == "configuring":
            if (
                channel.replacement_reason == "adopted_existing_task"
                and channel.prior_thread_id is None
            ):
                # INFRA-303 Sol correction 0bbc3600 (C05): a crash between
                # adopt_existing_task's reservation INSERT and its own
                # identity proof leaves EXACTLY this shape -- a
                # first-time startup adoption ('adopted_existing_task',
                # no prior channel it replaced) still 'configuring'. Only
                # a CREATED thread (no adoption marker at all) may ever
                # go straight to _finish_configuration, which stamps
                # whatever identity it is TOLD rather than reading the
                # thread -- exactly the gap that let a crash-replayed
                # wrong-model/wrong-provider adoption be finalized
                # unverified. Resume through the SAME real proof a
                # non-crashed attempt runs first.
                return await self._resume_adopted_configuring(
                    project_key, channel.thread_id
                )
            if channel.prior_thread_id is not None:
                # A configuring row WITH a prior thread it replaced was
                # installed by complete_replacement (INFRA-303 Sol
                # correction 0bbc3600, C05) -- the one and only writer of
                # prior_thread_id on a configuring row -- and is
                # finalized ONLY through configure_adopted_thread's real
                # identity proof, never through the created-thread
                # _finish_configuration path, which would fabricate a
                # "verified" identity it never actually read.
                # Operator/reconcile-driven recovery
                # (sol_task_reconcile.configure_adopted_thread) owns
                # resuming it. Checked on prior_thread_id, NOT
                # replacement_reason: migration 0009's legacy
                # 'legacy_merger_threads:*'-tagged upgrade rows also
                # carry a non-NULL replacement_reason but NULL
                # prior_thread_id, and must keep today's
                # _finish_configuration path below unchanged.
                raise MergerThreadUncertain(
                    f"reviewer channel for {project_key} is a pending "
                    "replacement awaiting configure_adopted_thread's "
                    "identity proof and requires operator reconciliation"
                )
            return await self._finish_configuration(
                project_key, channel.thread_id
            )
        if channel.state != "ready":
            raise MergerThreadUncertain(
                f"reviewer channel for {project_key} is {channel.state} and "
                "requires operator reconciliation (an `uncertain` channel is "
                "cleared by `merger-channel-reconcile`, or without a live "
                "owner by `wake-deliver-administrative "
                "--restore-channel-only`)"
            )
        return await self._resume_current(project_key)

    async def _adopt_or_create(
        self, project_key: str, project: ProjectConfig
    ) -> MergerThread:
        """No durable channel exists yet: adopt an authoritative existing
        Sol task rather than mint a replacement, when one is found
        (INFRA-303 -- the incident this closes minted fresh ``Merger:``
        threads while the authoritative ``Reviewer:`` tasks stayed
        live and readable in Codex). Exactly one readable candidate is
        adopted; several are narrowed to the ones carrying the
        canonical ``Reviewer:`` prefix (the authoritative name), and
        adopted only if that narrows to exactly one; any other outcome
        -- several irreducible candidates -- fails closed rather than
        ever creating a THIRD task. Zero candidates is exactly today's
        behavior: :meth:`_create`.
        """

        adoptable = await self.adoptable_sol_task(project_key)
        if adoptable is not None:
            return await self.adopt_existing_task(project_key, adoptable)
        return await self._create(project_key, project)

    async def adoptable_sol_task(self, project_key: str) -> str | None:
        """The ONE existing Sol task this project's reviewer channel must
        adopt, or ``None`` when none exists (INFRA-303 one-visible-task
        rule; shared by :meth:`_adopt_or_create` and the INFRA-579 S11
        runtime switch). Exactly one readable candidate is it; several
        are narrowed to the canonical ``Reviewer:`` name; any other
        outcome raises :class:`MergerThreadUncertain` rather than ever
        admitting a further task. No write of any kind."""

        candidates = await self.discover_readable_sol_candidates(project_key)
        if len(candidates) == 1:
            return candidates[0].thread_id
        if not candidates:
            return None
        reviewer_named = [
            candidate
            for candidate in candidates
            if candidate.name.startswith("Reviewer: ")
        ]
        if len(reviewer_named) == 1:
            return reviewer_named[0].thread_id
        names = ", ".join(
            f"{candidate.name} ({candidate.thread_id})" for candidate in candidates
        )
        raise MergerThreadUncertain(
            f"multiple existing Sol tasks were found for {project_key} "
            f"and could not be narrowed to one: {names}; operator "
            "reconciliation required"
        )

    async def start_replacement_thread(
        self,
        project_key: str,
        *,
        expected_thread_id: str,
        expected_generation: int,
        fence_reason: str,
        write_ahead: Callable[[sqlite3.Connection], None] | None = None,
        on_created: Callable[[sqlite3.Connection, str], None] | None = None,
    ) -> str:
        """Create a new Sol task for a channel already fenced
        ``replacing`` under ``fence_reason`` at the expected identity
        (INFRA-579 S11: a runtime switch with no task to re-adopt).

        The channel row is never written here -- the caller installs the
        returned id with :meth:`complete_replacement`. One transaction
        re-reads the fence (any other row raises
        :class:`StaleChannelError` with nothing sent) and runs
        ``write_ahead`` (the caller's durable record that a
        ``thread/start`` is about to be sent); it commits BEFORE the RPC.
        The returned id is handed to ``on_created`` in the SAME
        transaction that journals the launch cohort (frozen before the
        RPC, exactly as :meth:`_create` does), so a crash or any later
        failure never loses the task. Nothing is named or pinned here:
        the caller's :meth:`configure_adopted_thread` does that for the
        installed task."""

        project = self._project(project_key)
        model, _provider = self._configured_identity(project_key)
        frozen_cohort = self._resolved_cohort(project_key)
        with self._database.transaction() as connection:
            fenced = connection.execute(
                "SELECT 1 FROM reviewer_channels WHERE project_key = ? "
                "AND thread_id = ? AND generation = ? AND state = 'replacing' "
                "AND replacement_reason = ?",
                (project_key, expected_thread_id, expected_generation, fence_reason),
            ).fetchone()
            if fenced is None:
                raise StaleChannelError(
                    f"reviewer channel for {project_key} is not fenced by "
                    f"{fence_reason!r} at the expected thread and generation"
                )
            if write_ahead is not None:
                write_ahead(connection)
        started = await self._rpc.request(
            "thread/start",
            {
                "model": model,
                "cwd": str(project.repo_path),
                "approvalPolicy": "never",
                "sandbox": SANDBOX_MODE,
                "serviceName": _SERVICE_NAME,
                "config": session_guard_config(),
            },
            self._timeout,
        )
        thread = started.get("thread")
        thread_id = thread.get("id") if isinstance(thread, dict) else None
        if not isinstance(thread_id, str) or not thread_id:
            raise MergerThreadUncertain(
                f"thread/start for {project_key} returned no thread id"
            )
        with self._database.transaction() as connection:
            if on_created is not None:
                on_created(connection, thread_id)
            self._events.append(
                connection,
                EventInput(
                    event_type="provider_session.launch_frozen",
                    aggregate_type="provider_session_launch",
                    aggregate_id=thread_id,
                    payload={
                        "experiment_id": frozen_cohort[0],
                        "variant_id": frozen_cohort[1],
                        "software_revision": self._software_revision,
                    },
                    correlation_id=thread_id,
                    actor="provider_sessions",
                ),
            )
        return thread_id

    async def discover_readable_sol_candidates(
        self, project_key: str
    ) -> tuple[ExistingSolTask, ...]:
        """Every discovered Sol task for this project proven usable for
        adoption, EXCLUDING any explicitly retired task identity (INFRA-303
        Sol correction 32d4c11f, C10): a non-archived candidate is proven
        with ``thread/read`` -- a candidate that fails it is never
        silently skipped (C12, below); an archived candidate is trusted as
        discovered -- its own readability (including the archived ->
        unarchive recovery) is proven later, inside
        :meth:`adopt_existing_task` itself, exactly like
        :meth:`_load_persisted_thread`.

        C12: an inconclusive ``thread/read`` failure can never prove a
        listed candidate absent -- ``thread/list`` just confirmed this
        exact thread id exists, so a subsequent read failure is, at best,
        a transient/uncertain condition, never evidence the task is gone.
        No definitive not-found error shape is known from the App Server
        for ``thread/read`` (the only observed distinguishable rejection,
        ``-32600``/"is archived" -- see :func:`_is_archived_thread_error`
        -- is a ``thread/resume`` rejection for an ARCHIVED thread, not a
        read failure for a non-archived, ``thread/list``-confirmed
        candidate); every read failure here therefore fails closed with
        :class:`MergerThreadUncertain` rather than being silently skipped
        -- silently treating the ONLY discovered task as absent is exactly
        what let :meth:`_adopt_or_create` mint a duplicate over a merely
        flaky read.
        """

        discovered = await self.discover_existing_sol_tasks(project_key)
        retired = self._retired_thread_ids(project_key)
        candidates: list[ExistingSolTask] = []
        for task in discovered:
            if task.thread_id in retired:
                continue
            if not task.archived:
                try:
                    await self.thread_status(task.thread_id)
                except CodexRequestFailed as error:
                    raise MergerThreadUncertain(
                        f"existing Sol task {task.thread_id} for "
                        f"{project_key} could not be read during "
                        "discovery and requires operator reconciliation "
                        "(no definitive not-found error is known for "
                        "thread/read, so this read failure is treated as "
                        "inconclusive rather than proof of absence)"
                    ) from error
            candidates.append(task)
        return tuple(candidates)

    def _retired_thread_ids(self, project_key: str) -> frozenset[str]:
        """Thread ids under ``project_key`` explicitly retired via
        ``sol_task_retirements`` (migration 0086) -- these are NEVER
        startup-adoption candidates again (INFRA-303 Sol correction
        32d4c11f, C10).

        Migration 0087 permits only intended, archived, or finalized
        retirements; every recorded identity is excluded from adoption.
        """

        with self._database.transaction() as connection:
            rows = connection.execute(
                "SELECT thread_id FROM sol_task_retirements WHERE "
                "project_key = ? AND state != 'superseded'",
                (project_key,),
            ).fetchall()
        return frozenset(str(row[0]) for row in rows)

    def _reserved_for_retirement_or_reconcile(
        self, connection: Any, project_key: str, thread_id: str
    ) -> bool:
        """True iff ``thread_id`` is currently reserved against startup
        adoption for ``project_key`` (INFRA-303 Sol correction 13d6e8dd,
        C04): either an unfinalized ``sol_task_retirements`` row names
        it, or an open (``phase NOT IN ('completed', 'refused')``)
        ``sol_task_reconciliations`` row names it as its
        ``target_thread_id`` or ``current_thread_id``.

        A local mirror of ``sol_task_reconcile.retirement_reserved`` plus
        its reconciliation-claim counterpart -- ``codex_merger`` cannot
        import ``sol_task_reconcile`` (that module already imports THIS
        one; importing back would cycle). Pure, read-only, and safe
        inside an already-open transaction: :meth:`adopt_existing_task`
        calls it inside its reservation-insert transaction, and
        :meth:`_finish_configuration` calls it again, when
        ``reservation_guard=True``, inside the ready-transition
        transaction immediately before the CAS -- a retirement or
        reconciliation claim landing during the readability/identity
        await between those two points must still be caught before this
        thread is ever published ``ready``.
        """

        retirement = connection.execute(
            "SELECT 1 FROM sol_task_retirements WHERE project_key = ? AND "
            "thread_id = ? AND state NOT IN ('finalized', 'superseded') LIMIT 1",
            (project_key, thread_id),
        ).fetchone()
        if retirement is not None:
            return True
        reconciliation = connection.execute(
            "SELECT 1 FROM sol_task_reconciliations WHERE project_key = ? "
            "AND phase NOT IN ('completed', 'refused') AND "
            "(target_thread_id = ? OR current_thread_id = ?) LIMIT 1",
            (project_key, thread_id, thread_id),
        ).fetchone()
        return reconciliation is not None

    async def ensure_thread_owner_aware(
        self, project_key: str, *, owner_probe: Any
    ) -> ReviewerChannel | MergerThread | None:
        """Ensure a ready channel through its authoritative desktop owner.

        A desktop-owned task can fail a standalone App Server ``thread/read``
        while healthy, so a ready channel is validated from the exact owner's
        snapshot instead. Every startup compares the live thread id, model,
        and provider. A matching, previously proven row needs no write; a
        matching migration-NULL row receives its proof stamp. A bounded retry
        re-proves a replacement that races the snapshot. Channels without an
        owner adapter, and channels that are not initially ready, retain the
        standalone :meth:`ensure_thread` path.

        Every failure fails closed (raises, returns nothing usable). Only
        CONTRADICTING evidence -- a resolved owner that reports another
        thread, model or provider, or a persisted identity that is not the
        expected one -- also moves the row to recoverable ``uncertain``.
        MISSING evidence (no identity probe, the probe raised, no owner
        resolved: the Codex desktop is simply not running) leaves the row
        exactly as it is (INFRA-401). This method starts no turn and sends
        nothing, so there is no ambiguous remote effect for ``uncertain`` to
        protect; the owner-routed delivery that follows needs the same owner
        and records its own typed failure on the wake. Flipping here only
        made every maintenance tick with a pending wake re-break a healthy
        channel while Codex was down (live, 2026-09-20), and the one
        recovery of ``uncertain`` needs that same absent owner.

        What the ``ready`` row costs while the owner stays away, stated
        so the next reader need not re-derive it: :meth:`register_wake`
        no longer refuses ``channel_unavailable``, so every maintenance
        tick CLAIMS the pending wake, publishes its candidate
        (``PullRequestPublisher.ensure`` reads GitHub each tick) and,
        when the turn start fails, ``record_wake_attempt_failed``
        increments ``wake_deliveries.attempts`` -- unbounded, there is no
        cap on that column. Nothing delivers or settles wrongly (every
        send path is gated by its own proof against the same absent
        owner), but ``candidate-withdraw`` stops applying after the first
        tick: its CAS requires ``attempts = 0``. ``--list-pending``
        (``administrative_wake_delivery``) prints that command only while
        it would really apply, and the administrative delivery is the
        path for the rest.
        """

        if owner_probe is None:
            return await self.ensure_thread(project_key)
        attempted_ready = False
        for _ in range(2):
            channel = self.read_channel(project_key)
            if channel is None or channel.state != "ready":
                if attempted_ready:
                    raise StaleChannelError(
                        f"reviewer channel for {project_key} changed while "
                        "proving its owner-routed identity"
                    )
                return await self.ensure_thread(project_key)
            attempted_ready = True
            thread_identity = getattr(owner_probe, "thread_identity", None)
            if not callable(thread_identity):
                raise MergerThreadUncertain(
                    f"reviewer channel for {project_key} has no authoritative "
                    "desktop identity probe"
                )
            try:
                identity = await thread_identity(channel.thread_id)
            except Exception as error:
                raise MergerThreadUncertain(
                    f"desktop owner identity proof for reviewer channel "
                    f"{project_key} is unavailable"
                ) from error
            if identity.owner_client_id is None:
                raise MergerThreadUncertain(
                    f"desktop owner identity proof for reviewer channel "
                    f"{project_key} is inconclusive: no owner is running"
                )
            expected_model, expected_provider = self._expected_identity_for_channel(
                project_key, channel.thread_id, channel.generation
            )
            persisted = (channel.model, channel.provider)
            expected = (expected_model, expected_provider)
            observed = (identity.model, identity.provider)
            observed_complete = all(
                isinstance(value, str) and bool(value) for value in observed
            )
            if (
                identity.thread_id != channel.thread_id
                or persisted not in ((None, None), expected)
                or observed != expected
            ):
                self._mark_uncertain(
                    project_key,
                    thread_id=channel.thread_id,
                    generation=channel.generation,
                )
                if observed_complete and observed != expected:
                    raise MergerModelMismatch(
                        f"desktop-owned Sol task {channel.thread_id} for "
                        f"{project_key} is proven under model="
                        f"{identity.model!r} provider={identity.provider!r}, "
                        f"expected {expected_model!r}/{expected_provider!r}"
                    )
                raise MergerThreadUncertain(
                    f"desktop owner identity proof for reviewer channel "
                    f"{project_key} is inconclusive"
                )
            if channel.model_verified_at is not None:
                if self._channel_is_current(project_key, channel):
                    return channel
                continue
            stamp = self._now().isoformat()
            with self._database.transaction() as connection:
                cursor = connection.execute(
                    "UPDATE reviewer_channels SET model = ?, provider = ?, "
                    "model_verified_at = ?, updated_at = ? WHERE "
                    "project_key = ? AND thread_id = ? AND generation = ? "
                    "AND state = 'ready' AND model_verified_at IS NULL "
                    "AND ((model IS NULL AND provider IS NULL) OR "
                    "(model = ? AND provider = ?))",
                    (
                        expected_model,
                        expected_provider,
                        stamp,
                        stamp,
                        project_key,
                        channel.thread_id,
                        channel.generation,
                        expected_model,
                        expected_provider,
                    ),
                )
            if cursor.rowcount != 1:
                continue
            refreshed = self.read_channel(project_key)
            if (
                refreshed is not None
                and refreshed.thread_id == channel.thread_id
                and refreshed.generation == channel.generation
                and refreshed.state == "ready"
                and self.model_proven(project_key)
            ):
                return refreshed
        raise StaleChannelError(
            f"reviewer channel for {project_key} changed repeatedly while "
            "proving its owner-routed identity"
        )

    def is_seat_runtime_thread(self, thread_id: str) -> bool:
        """INFRA-533: :func:`is_seat_runtime_identity` on this store's
        database -- a pure read."""

        return is_seat_runtime_identity(self._database, thread_id)

    def read_channel(self, project_key: str) -> ReviewerChannel | None:
        """Read the durable reviewer-channel record without provider effects."""

        self._project(project_key)
        # A single SELECT needs no writer reservation and composes with callers
        # that already own a transaction. Other connections may be publishing.
        row = self._database.execute(
            "SELECT thread_id, generation, state, integration_branch, "
            "prior_thread_id, "
            "replacement_reason, last_delivered_event_id, "
            "last_delivered_candidate_sha, last_delivery_failure_at, "
            "heartbeat_enabled, contract_version, model, provider, "
            "model_verified_at, configured_at FROM reviewer_channels "
            "WHERE project_key = ?",
            (project_key,),
        ).fetchone()
        if row is None:
            return None
        return ReviewerChannel(
            project_key=project_key,
            thread_id=str(row["thread_id"]),
            generation=int(row["generation"]),
            state=str(row["state"]),
            integration_branch=str(row["integration_branch"]),
            prior_thread_id=row["prior_thread_id"],
            replacement_reason=row["replacement_reason"],
            last_delivered_event_id=row["last_delivered_event_id"],
            last_delivered_candidate_sha=row["last_delivered_candidate_sha"],
            last_delivery_failure_at=row["last_delivery_failure_at"],
            heartbeat_enabled=bool(row["heartbeat_enabled"]),
            contract_version=row["contract_version"],
            model=row["model"],
            provider=row["provider"],
            model_verified_at=row["model_verified_at"],
            configured_at=row["configured_at"],
        )

    def model_proven(self, project_key: str) -> bool:
        """True only when this channel's model identity is Sol and proven.

        Read-only: a pair coordinator uses this to decide whether a
        channel's model/provider identity has been explicitly validated
        (at creation, or by the recovery-time reconciliation of a legacy
        pre-migration channel) rather than merely assumed.

        INFRA-215: a channel whose bound seat package has lost integrity
        (:class:`MergerPackageIntegrityLost`) is, by definition, no
        longer safely provable -- this reports ``False`` for it rather
        than raising, since callers of this read-only predicate expect a
        plain bool and cannot mutate anything from it anyway; the loud
        failure still happens at every mutating path (``ensure_thread``,
        ``_resume_current``, ``_set_goal``, contract delivery).
        """

        channel = self.read_channel(project_key)
        if channel is None or channel.model_verified_at is None:
            return False
        try:
            expected_model, expected_provider = self._expected_identity_for_channel(
                project_key, channel.thread_id, channel.generation
            )
        except MergerPackageIntegrityLost:
            return False
        return channel.model == expected_model and channel.provider == expected_provider

    def read_status(self, project_key: str) -> MergerStatus:
        """Summarize the persisted channel as missing, ready, or otherwise."""

        channel = self.read_channel(project_key)
        if channel is None:
            return MergerStatus(
                project_key=project_key, thread_id=None, state="missing"
            )
        return MergerStatus(
            project_key=project_key,
            thread_id=channel.thread_id,
            state=channel.state,
        )

    def _id_gen_count(
        self,
        connection: sqlite3.Connection,
        *,
        table: str,
        id_column: str,
        gen_column: str,
        project_key: str | None,
        thread_id: str,
        generation: int | None,
        extra_where: str = "",
    ) -> int:
        """Count rows in ``table`` naming this thread (optionally this
        exact generation too). ``table``/``id_column``/``gen_column``/
        ``extra_where`` are always module-internal constants, never
        caller- or database-supplied text.
        """

        clauses: list[str] = []
        params: list[Any] = []
        if project_key is not None:
            clauses.append("project_key = ?")
            params.append(project_key)
        clauses.append(f"{id_column} = ?")
        params.append(thread_id)
        if generation is not None:
            clauses.append(f"{gen_column} = ?")
            params.append(generation)
        if extra_where:
            clauses.append(extra_where)
        where = " AND ".join(clauses)
        row = connection.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {where}", tuple(params)
        ).fetchone()
        return int(row[0])

    def thread_references(
        self, project_key: str, thread_id: str, generation: int | None = None
    ) -> ThreadReferences:
        """Count every durable binding kind that still names this exact
        thread, optionally narrowed to one exact generation (INFRA-303).

        Purely advisory and read-only -- never called from any create,
        adopt, resume, or archive path in this module. Intended for a
        later owner-scoped reconcile/retire CLI to weigh before ever
        archiving a Sol task: a thread with ``.referenced`` true still
        owns live or historical state and must never be archived out
        from under it.

        INFRA-303 Sol correction 32d4c11f (C14): ``wake_deliveries`` and
        ``ci_repair_wakes`` count EVERY retained row naming this thread
        (any generation OR dispatch-thread role for ci-repair) IN ANY
        STATE, terminal states included -- a task's own delivery/repair
        HISTORY protects its identity regardless of whether that history
        settled as accepted, rejected, or otherwise terminal. Retained
        history that is now terminal is exactly the case a narrower
        "still outstanding" filter would have missed: a rejected
        delivered wake, or a repaired/escalated/retired CI-repair wake,
        still proves this thread was genuinely the authoritative task and
        must still protect it from retirement.
        """

        self._project(project_key)
        with self._database.transaction() as connection:
            wake_deliveries = self._id_gen_count(
                connection,
                table="wake_deliveries",
                id_column="thread_id",
                gen_column="generation",
                project_key=project_key,
                thread_id=thread_id,
                generation=generation,
            )
            if generation is not None:
                ci_repair_wakes = connection.execute(
                    "SELECT COUNT(*) FROM ci_repair_wakes WHERE "
                    "project_key = ? AND "
                    "((thread_id = ? AND generation = ?) OR "
                    "(dispatch_thread_id = ? AND dispatch_generation = ?))",
                    (
                        project_key,
                        thread_id,
                        generation,
                        thread_id,
                        generation,
                    ),
                ).fetchone()[0]
            else:
                ci_repair_wakes = connection.execute(
                    "SELECT COUNT(*) FROM ci_repair_wakes WHERE "
                    "project_key = ? "
                    "AND (thread_id = ? OR dispatch_thread_id = ?)",
                    (project_key, thread_id, thread_id),
                ).fetchone()[0]
            candidate_provenance = self._id_gen_count(
                connection,
                table="candidate_provenance",
                id_column="merger_thread_id",
                gen_column="merger_generation",
                project_key=project_key,
                thread_id=thread_id,
                generation=generation,
            )
            submitted_verdicts = self._id_gen_count(
                connection,
                table="submitted_verdicts",
                id_column="reviewed_thread_id",
                gen_column="reviewed_generation",
                project_key=project_key,
                thread_id=thread_id,
                generation=generation,
            )
            merge_settlements = self._id_gen_count(
                connection,
                table="merge_settlements",
                id_column="thread_id",
                gen_column="thread_generation",
                project_key=project_key,
                thread_id=thread_id,
                generation=generation,
            )
            wake_reattestations = self._id_gen_count(
                connection,
                table="wake_reattestations",
                id_column="thread_id",
                gen_column="generation",
                project_key=project_key,
                thread_id=thread_id,
                generation=generation,
            )
            project_teams = self._id_gen_count(
                connection,
                table="project_teams",
                id_column=TeamColumns.REVIEWER_THREAD_ID,
                gen_column=TeamColumns.REVIEWER_GENERATION,
                project_key=project_key,
                thread_id=thread_id,
                generation=generation,
                extra_where="state NOT IN ('superseded', 'retired')",
            )
            seat_package_bindings = self._id_gen_count(
                connection,
                table="seat_package_bindings",
                id_column="seat_id",
                gen_column="generation",
                project_key=None,
                thread_id=thread_id,
                generation=generation,
            )
            inner_where = "project_key = ? AND thread_id = ?"
            inner_params: list[Any] = [project_key, thread_id]
            if generation is not None:
                inner_where += " AND generation = ?"
                inner_params.append(generation)
            reviews = connection.execute(
                "SELECT COUNT(*) FROM reviews WHERE project_key = ? AND "
                "event_id IN (SELECT event_id FROM wake_deliveries WHERE "
                f"{inner_where})",
                (project_key, *inner_params),
            ).fetchone()[0]
        return ThreadReferences(
            wake_deliveries=wake_deliveries,
            ci_repair_wakes=ci_repair_wakes,
            candidate_provenance=candidate_provenance,
            submitted_verdicts=submitted_verdicts,
            merge_settlements=merge_settlements,
            wake_reattestations=wake_reattestations,
            project_teams=project_teams,
            seat_package_bindings=seat_package_bindings,
            reviews=reviews,
        )

    @staticmethod
    def _refuse_fenced_thread(connection: Any, thread_id: str) -> None:
        """INFRA-331 (Sol correction 34d01be0): a Sol thread whose task
        archive is still executing under a decommission receipt cannot
        be bound or adopted as a reviewer channel; the fence is the
        ``pending`` ``external_effects`` row that close holds."""

        try:
            refuse_if_external_close_pending(
                connection,
                kind=SOL_TASK_EXTERNAL_CLOSE_KIND,
                ref=thread_id,
                what="Sol thread",
            )
        except ExternalCloseInFlight as error:
            raise MergerThreadUncertain(str(error)) from error

    async def archive_task(self, thread_id: str) -> None:
        """Archive one Sol task in Codex (INFRA-303).

        No durable write of any kind -- the caller (a later owner-
        scoped reconcile/retire transition) journals whatever event
        explains why this thread was archived. Never called from any
        ensure/resume path in this module.
        """

        await self._rpc.request(
            "thread/archive", {"threadId": thread_id}, self._timeout
        )

    def begin_replacement(
        self,
        project_key: str,
        *,
        expected_thread_id: str,
        expected_generation: int,
        reason: str,
    ) -> ReviewerChannel:
        """Atomically mark the channel replacing when expectations still hold."""

        self._project(project_key)
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE reviewer_channels SET state = 'replacing', "
                "replacement_reason = ?, updated_at = ? "
                "WHERE project_key = ? AND thread_id = ? AND generation = ? "
                "AND state != 'replacing'",
                (
                    reason,
                    self._now().isoformat(),
                    project_key,
                    expected_thread_id,
                    expected_generation,
                ),
            )
            if cursor.rowcount != 1:
                raise StaleChannelError(
                    f"reviewer channel for {project_key} does not match the "
                    "expected thread and generation"
                )
        channel = self.read_channel(project_key)
        assert channel is not None
        return channel

    def complete_replacement(
        self,
        project_key: str,
        *,
        expected_thread_id: str,
        expected_generation: int,
        new_thread_id: str,
        model: str | None = None,
        provider: str | None = None,
    ) -> ReviewerChannel:
        """Atomically install the new thread and increment the generation.

        INFRA-187/INFRA-215: the replacement's REQUESTED model/provider are
        validated against this project's CURRENTLY configured merger
        binding BEFORE any write -- a mismatched request fails closed and
        the channel stays untouched, exactly like the recovery-time check
        in :meth:`_resume_current`. Omitting ``model``/``provider`` (the
        default) requests exactly the configured identity, matching
        today's behavior when no binding is configured.

        INFRA-303 Sol correction 32d4c11f (C11): this compare-and-swap
        write can only ever record what identity was REQUESTED -- it
        never talks to the provider, so it cannot prove what a remote
        Codex session actually carries. ``model_verified_at`` is
        therefore left NULL here: :meth:`configure_adopted_thread`, the
        only production caller of this method's ``new_thread_id`` path
        (``sol_task_reconcile.py``), is responsible for reading the
        ACTUAL persisted thread identity and stamping ``model_verified_at``
        only once that real proof succeeds. ``model``/``provider`` are
        still persisted immediately (the requested identity, needed by
        callers such as ``sol_task_reconcile`` that assert on them right
        after this call) -- only the VERIFIED-timestamp is deferred. The
        new (thread_id, generation) is bound to its role-package snapshot
        when a ``package_binder`` is wired.

        INFRA-303 Sol correction 0bbc3600 (C05): the installed row lands
        in ``configuring`` (the EXISTING recoverable, non-ready state --
        not a new one, since ``reviewer_channels.state`` carries no CHECK
        constraint and every other reader already treats ``configuring``
        as "not yet usable"), never ``ready`` -- publishing ``ready``
        here, before any identity proof, is exactly what let a detected
        mismatch leave a ready channel with a NULL verification stamp.
        The channel becomes ``ready`` only once
        :meth:`configure_adopted_thread` proves the new thread's ACTUAL
        persisted identity; ``ensure_thread`` never finalizes a
        ``configuring`` row installed by this method on its own (see its
        dispatch for a non-``NULL`` ``replacement_reason``) -- only
        explicit, operator/reconcile-driven recovery does.
        """

        self._project(project_key)
        if not new_thread_id:
            raise ValueError("replacement thread id must not be empty")
        expected_model, expected_provider = self._configured_identity(project_key)
        resolved_model = model if model is not None else expected_model
        resolved_provider = provider if provider is not None else expected_provider
        if resolved_model != expected_model or resolved_provider != expected_provider:
            raise MergerModelMismatch(
                f"replacement for {project_key} requested "
                f"model={resolved_model!r} provider={resolved_provider!r}, "
                f"expected {expected_model!r}/{expected_provider!r}"
            )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            self._refuse_fenced_thread(connection, new_thread_id)
            cursor = connection.execute(
                "UPDATE reviewer_channels SET thread_id = ?, "
                "generation = generation + 1, state = 'configuring', "
                "prior_thread_id = ?, contract_version = NULL, "
                "updated_at = ?, model = ?, provider = ?, "
                "model_verified_at = NULL "
                "WHERE project_key = ? AND thread_id = ? AND generation = ? "
                "AND state = 'replacing'",
                (
                    new_thread_id,
                    expected_thread_id,
                    stamp,
                    resolved_model,
                    resolved_provider,
                    project_key,
                    expected_thread_id,
                    expected_generation,
                ),
            )
            if cursor.rowcount != 1:
                raise StaleChannelError(
                    f"reviewer channel for {project_key} does not match the "
                    "expected replacing thread and generation"
                )
            self._recompute_heartbeat(connection, project_key, stamp)
        if self._package_binder is not None:
            self._package_binder.bind_seat(
                new_thread_id, expected_generation + 1, project_key, "merger"
            )
        channel = self.read_channel(project_key)
        assert channel is not None
        return channel

    async def configure_adopted_thread(
        self,
        project_key: str,
        *,
        expected_thread_id: str | None = None,
        recover_uncertain: bool = False,
    ) -> MergerThread:
        """Finish configuring a channel :meth:`complete_replacement` just
        installed by adopting a prior Sol task (INFRA-303): state
        ``ready``, a fresh generation, ``replacement_reason`` set, no
        ``thread/start`` ever issued for it.

        ``expected_thread_id``, when given, is a compare-and-swap guard:
        the channel's CURRENT thread must equal it exactly, else this
        refuses with :class:`StaleChannelError` before any RPC or write
        -- a caller (``sol_task_reconcile``) resuming a specific
        durably-recorded operation must never silently configure
        whatever channel happens to be sitting there. Omitted, any
        thread is accepted (today's behavior).

        Accepts the channel in ``configuring`` (the state
        :meth:`complete_replacement` installs the replacement in --
        INFRA-303 Sol correction 0bbc3600, C05) and, only when
        ``recover_uncertain=True``, also ``uncertain`` at that same
        thread -- explicit operator/reconcile-driven recovery for a
        replacement a prior attempt already proved unreadable or
        mismatched (see the failure path below) and now wants retried.
        Any other state (missing channel, ``ready``, ``replacing``,
        ``creating``, or ``uncertain`` without ``recover_uncertain``)
        refuses with :class:`MergerThreadUncertain`.

        Mirrors :meth:`_finish_configuration` step for step, EXCEPT the
        provider launch itself (never called -- the thread already
        exists, and ``thread/start`` is NEVER issued here) and the final
        contract delivery (never called -- ``contract_version`` stays
        ``NULL``, exactly as :meth:`complete_replacement` left it; the
        versioned contract is adopted at this thread's next real
        candidate intake, same as any other pre-existing thread):

        1. Prove the thread readable exactly like :meth:`_resume_current`/
           :meth:`_load_persisted_thread` do, including the archived ->
           unarchive recovery; an unreadable thread marks the channel
           ``uncertain`` (INFRA-303 Sol correction 0bbc3600, C05: from
           whichever of ``configuring``/``uncertain`` it was in --
           :meth:`_mark_uncertain` accepts either) and raises
           :class:`MergerThreadUncertain`, never left ``ready``
           half-configured.
        2. Prove the ACTUAL persisted model/provider identity of this
           exact thread (INFRA-303 Sol correction 32d4c11f, C11) --
           :meth:`_prove_adopted_identity`, the SAME real proof
           :meth:`adopt_existing_task` runs for startup adoption -- and
           stamp ``model_verified_at`` here for the first time (
           :meth:`complete_replacement` deliberately leaves it ``NULL``:
           a compare-and-swap DB write can only record a REQUESTED
           identity, never prove what the remote session actually
           carries). A mismatch, or an identity that stays unprovable
           even after configuring it through ``thread/resume``, fails
           closed with :class:`MergerModelMismatch` before any further
           step below -- ``model_verified_at`` stays ``NULL`` and
           (INFRA-303 Sol correction 0bbc3600, C05) the channel is left
           ``uncertain`` rather than ``ready``, since a detected
           mismatch must never leave a ready-but-unverified channel.
        3. Reassert the canonical name and Pinned placement
           (:meth:`_restore_visibility`).
        4. Bind the seat package at the channel's CURRENT generation
           when a ``package_binder`` is wired -- idempotent with the
           bind :meth:`complete_replacement` itself already issued, so
           this is safe whether or not that one is still outstanding
           (e.g. a crash between the two).
        5. Set the goal from that binding (or :data:`MERGER_GOAL`).
        6. ONLY NOW -- after steps 3-5 have all already succeeded for
           this attempt (INFRA-303 Sol correction 13d6e8dd, C03) -- the
           single CAS that publishes ``state = 'ready'`` also stamps
           ``configured_at`` (migration 0088) in the SAME transaction:
           a ``ready`` row therefore always has a non-NULL
           ``configured_at``, and a caller (``SolTaskReconcile._drive``'s
           "already ready" shortcut) can trust ``ready`` as proof
           configuration is COMPLETE, not merely that identity was
           proven. Each of steps 3-5 is independently idempotent, so a
           failure at any one of them before this CAS leaves the
           channel exactly where it was (``configuring``/``uncertain``,
           never half-``ready``) for a retried call to this same method
           to safely repeat.
        7. Record the ONE provider-session receipt this class ever
           records for the thread, read back from the durable
           pre-launch freeze exactly like :meth:`_finish_configuration`
           -- for an adopted thread there is no freeze record (no
           ``thread/start`` was ever issued for it), so this always
           fails open and omits the receipt, logged to stderr.
        """

        channel = self.read_channel(project_key)
        if channel is None:
            raise MergerThreadUncertain(
                f"reviewer channel for {project_key} does not exist and "
                "cannot be configured as an adopted replacement"
            )
        if (
            expected_thread_id is not None
            and channel.thread_id != expected_thread_id
        ):
            raise StaleChannelError(
                f"reviewer channel for {project_key} is at thread "
                f"{channel.thread_id!r}, expected {expected_thread_id!r}"
            )
        allowed_states = {"configuring"}
        if recover_uncertain:
            allowed_states.add("uncertain")
        if channel.state == "ready" and channel.configured_at is None:
            # INFRA-303 Sol correction 13d6e8dd (C03): a ``ready`` row
            # with a NULL ``configured_at`` predates this correction (a
            # legacy row migrated forward, or one an earlier bug left
            # published before naming/pinning/goal ever ran) -- state
            # alone no longer proves configuration is complete. Accept
            # it here too, unconditionally (not gated on
            # ``recover_uncertain``), so ``SolTaskReconcile._drive``'s
            # shortcut can always resume it by re-running every
            # remaining idempotent effect rather than being stuck unable
            # to call this method on an already-``ready`` channel. A
            # ``ready`` row that already carries ``configured_at`` is
            # NOT accepted here -- it is genuinely done, and calling
            # this again would be a caller error, not a recovery.
            allowed_states.add("ready")
        if channel.state not in allowed_states:
            raise MergerThreadUncertain(
                f"reviewer channel for {project_key} is {channel.state!r} "
                "and cannot be configured as an adopted replacement"
            )
        thread_id = channel.thread_id
        generation = channel.generation
        try:
            snapshot = await self._load_persisted_thread(project_key, thread_id)
            if snapshot.status == "notLoaded":
                raise CodexRequestFailed(
                    "thread/goal/set",
                    -32600,
                    "thread is not loaded; role restore refused",
                )
            # INFRA-303 Sol correction 32d4c11f (C11): real proof against
            # the thread's OWN persisted identity, never the tautological
            # "does the just-requested DB value match the just-requested
            # DB value" check this replaced. A mismatch fails closed
            # here, before model_verified_at is ever stamped and before
            # any further configuration step.
            model, provider = await self._prove_adopted_identity(
                project_key, thread_id, generation, snapshot
            )
        except CodexRequestFailed as error:
            self._mark_uncertain(
                project_key, thread_id=thread_id, generation=generation
            )
            raise MergerThreadUncertain(
                f"adopted merger thread for {project_key} could not be "
                "read and requires operator reconciliation"
            ) from error
        except MergerModelMismatch:
            # INFRA-303 Sol correction 0bbc3600 (C05): a proven mismatch
            # must never leave the channel ``ready`` (or stuck
            # ``configuring`` forever) with model_verified_at NULL --
            # mark it uncertain so it reads as non-ready and requires
            # explicit reconciliation, exactly like an unreadable thread.
            self._mark_uncertain(
                project_key, thread_id=thread_id, generation=generation
            )
            raise
        # INFRA-303 Sol correction 13d6e8dd (C03): naming/pinning/goal now
        # run BEFORE the single CAS that publishes ``ready`` -- so
        # ``ready`` implies configured for every adoption path, exactly
        # like :meth:`_finish_configuration` already did for created and
        # startup-adopted threads. Each of these three RPCs is
        # idempotent (safe to repeat on retry); the channel stays
        # ``configuring``/``uncertain`` (never half-``ready``) until all
        # three have succeeded AT LEAST once for THIS attempt, so a
        # failure here always leaves the operation retryable through
        # this same method rather than silently stranding a
        # published-but-unconfigured channel.
        await self._restore_visibility(project_key, thread_id)
        if self._package_binder is not None:
            self._package_binder.bind_seat(thread_id, generation, project_key, "merger")
        await self._set_goal(project_key, thread_id, generation)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE reviewer_channels SET state = 'ready', "
                "model = ?, provider = ?, "
                "model_verified_at = ?, configured_at = ?, updated_at = ? "
                "WHERE project_key = ? AND thread_id = ? AND generation = ? "
                "AND state IN ('configuring', 'uncertain', 'ready')",
                (
                    model,
                    provider,
                    stamp,
                    stamp,
                    stamp,
                    project_key,
                    thread_id,
                    generation,
                ),
            )
            if cursor.rowcount != 1:
                raise StaleChannelError(
                    f"reviewer channel for {project_key} changed while "
                    "configuring the adopted replacement"
                )
        frozen_launch = self._read_frozen_launch(thread_id)
        if frozen_launch is None:
            print(
                "provider_sessions: omitting receipt for adopted merger "
                f"thread {thread_id!r} generation {generation}: no durable "
                "pre-launch cohort/revision record exists for an adopted "
                "thread (no thread/start was ever issued for it)",
                file=sys.stderr,
            )
        else:
            frozen_experiment_id, frozen_variant_id, frozen_revision = frozen_launch
            self._record_provider_session(
                thread_id=thread_id,
                generation=generation,
                model=model,
                provider=provider,
                experiment_id=frozen_experiment_id,
                variant_id=frozen_variant_id,
                software_revision=frozen_revision,
            )
        return MergerThread(project_key=project_key, thread_id=thread_id)

    def record_delivery_success(
        self,
        project_key: str,
        *,
        thread_id: str,
        generation: int,
        event_id: str | None = None,
        candidate_sha: str | None = None,
    ) -> bool:
        """Record a delivery for the exact ready channel that was invoked.

        Returns False on a compare-and-swap miss so a wake delivered to a
        replaced thread is never claimed on the new channel.
        """

        self._project(project_key)
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE reviewer_channels SET "
                "last_delivered_event_id = coalesce(?, last_delivered_event_id), "
                "last_delivered_candidate_sha = "
                "coalesce(?, last_delivered_candidate_sha), "
                "heartbeat_enabled = 0, updated_at = ? "
                "WHERE project_key = ? AND thread_id = ? AND generation = ? "
                "AND state = 'ready'",
                (
                    event_id,
                    candidate_sha,
                    self._now().isoformat(),
                    project_key,
                    thread_id,
                    generation,
                ),
            )
        return cursor.rowcount == 1

    def record_delivery_failure(
        self, project_key: str, *, thread_id: str, generation: int
    ) -> bool:
        """Record a failure for the exact channel identity that was invoked."""

        self._project(project_key)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE reviewer_channels SET last_delivery_failure_at = ?, "
                "heartbeat_enabled = 1, updated_at = ? "
                "WHERE project_key = ? AND thread_id = ? AND generation = ?",
                (stamp, stamp, project_key, thread_id, generation),
            )
        return cursor.rowcount == 1

    def record_contract_delivered(
        self,
        project_key: str,
        *,
        thread_id: str,
        generation: int,
        delivered_package: RolePackageSnapshot | None = None,
    ) -> bool:
        """CAS-record that the versioned contract reached this exact thread.

        INFRA-200: written once a delivery that carried the contract text
        (new-thread launch or an existing thread's next real candidate
        intake) is confirmed, never speculatively. The compare-and-swap on
        the exact ``thread_id``/``generation`` invoked keeps a late write
        from a replaced or stale channel from ever marking the WRONG
        generation adopted -- exactly the discipline every other
        per-generation delivery fact on this table already follows.

        INFRA-304 (Sol correction f522683d): ``delivered_package`` is the
        package whose content the confirmed message actually carried (see
        :meth:`_contract_delivery_for`). When given, it is persisted
        write-once and journaled as
        :data:`MERGER_CONTRACT_ADOPTED_EVENT` in the SAME transaction
        that stamps ``contract_version`` -- so the durable record of
        desired versus actually delivered identity (the desired contract
        version, the delivered contract version, the delivered package
        hash, and the seat's own still-bound package hash) can never
        disagree with the receipt on ``reviewer_channels``. The journal
        entry is deduplicated per ``(project, thread, generation,
        version)``, so a replay records nothing a second time. Omitting
        it keeps the exact pre-INFRA-304 behavior: the channel receipt
        alone.

        INFRA-304 (Sol correction ce7bed08): recording the delivery is
        also what makes the delivered package OPERATIVE. In this same
        transaction the delivered snapshot is appended to the channel
        generation's continuation lineage
        (:meth:`~hermes_orchestrator.role_packages.RolePackageStore.
        adopt_continuation_in`), so every later resolution --
        :meth:`_contract_delivery_for` on a restarted process, a resume,
        and the two receipt re-render paths -- selects exactly this
        snapshot because it IS the channel's bound package now. Nothing
        immutable is rewritten: the generation's own
        ``seat_package_bindings`` row is untouched and stays the record
        of what the running worker was launched with, and the append is
        idempotent, so a replay adds no second row. A stamp that the
        compare-and-swap refused writes neither the journal entry nor
        the binding.
        """

        self._project(project_key)
        bound = (
            None
            if self._package_store is None
            else self._package_store.bound(thread_id, generation)
        )
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE reviewer_channels SET "
                "contract_version = ?, updated_at = ? "
                "WHERE project_key = ? AND thread_id = ? AND generation = ?",
                (
                    MERGER_CONTRACT_VERSION,
                    self._now().isoformat(),
                    project_key,
                    thread_id,
                    generation,
                ),
            )
            recorded = cursor.rowcount == 1
            operative_hash: str | None = None
            if recorded and delivered_package is not None:
                if self._package_store is not None:
                    self._package_store.store_in(connection, delivered_package)
                    # The bounded package transition itself: the confirmed
                    # adopted snapshot becomes this channel generation's
                    # operative package, appended to its continuation
                    # lineage so the old binding's immutable history is
                    # preserved exactly as it was.
                    operative_hash = self._package_store.adopt_continuation_in(
                        connection, thread_id, generation, delivered_package
                    ).content_hash
                self._journal_contract_adopted(
                    connection,
                    project_key,
                    thread_id=thread_id,
                    generation=generation,
                    delivered_package=delivered_package,
                    bound_package_hash=(
                        None if bound is None else bound.content_hash
                    ),
                    operative_package_hash=operative_hash,
                )
        return recorded

    def _journal_contract_adopted(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        *,
        thread_id: str,
        generation: int,
        delivered_package: RolePackageSnapshot,
        bound_package_hash: str | None,
        operative_package_hash: str | None = None,
    ) -> None:
        """Journal :data:`MERGER_CONTRACT_ADOPTED_EVENT` at most once per
        ``(project, thread, generation, contract version)``.

        Runs on the SAME transaction that stamps ``contract_version`` --
        never a separate one -- so the receipt and its desired-versus-
        delivered detail are atomic together, and a redelivery that the
        compare-and-swap already made a no-op journals nothing.
        """

        aggregate_id = (
            f"contract:{project_key}:{thread_id}:{generation}:"
            f"{MERGER_CONTRACT_VERSION}"
        )
        already = connection.execute(
            "SELECT 1 FROM events WHERE event_type = ? AND aggregate_id = ? "
            "LIMIT 1",
            (MERGER_CONTRACT_ADOPTED_EVENT, aggregate_id),
        ).fetchone()
        if already is not None:
            return
        self._events.append(
            connection,
            EventInput(
                event_type=MERGER_CONTRACT_ADOPTED_EVENT,
                aggregate_type="reviewer_channel",
                aggregate_id=aggregate_id,
                actor=minted_actor("reviewer"),
                payload={
                    "project_key": project_key,
                    "thread_id": thread_id,
                    "generation": generation,
                    "desired_contract_version": MERGER_CONTRACT_VERSION,
                    "delivered_contract_version": MERGER_CONTRACT_VERSION,
                    "desired_package_hash": delivered_package.content_hash,
                    "delivered_package_hash": delivered_package.content_hash,
                    "bound_package_hash": bound_package_hash,
                    # INFRA-304 (Sol correction ce7bed08): what the
                    # channel is OPERATING under after this adoption --
                    # the durable selection every later render resolves,
                    # recorded alongside the launch binding it left
                    # untouched. ``None`` only when no package store is
                    # wired to make a selection at all.
                    "operative_package_hash": operative_package_hash,
                },
            ),
        )

    def _retire_bound_correction(
        self,
        connection: sqlite3.Connection,
        *,
        manifest: ManifestSnapshot,
        event: WakeEvent,
        project_key: str,
        now: datetime,
    ) -> str | None:
        """End the ONE correction this replacement candidate names.

        INFRA-358 correction 362ca8b2 P1. The parent is the manifest's
        digest-sealed ``correctionBinding``, written at the submission
        boundary by ``candidate submit ISSUE --correction <id>`` and
        proven there (``lead_outbox.prove_correction_binding``). Nothing
        is inferred: without a binding this retires nothing, and a
        second outstanding correction on the same issue and branch keeps
        its Builder execution slot.

        Runs on the SAME transaction as the ``wake_deliveries`` insert
        that registers the replacement, so the slot is released
        atomically with the handoff to review -- never in a follow-up
        step a crash could skip. Every binding field is compared again
        here against the durable row (correction id, project, issue,
        branch, reviewed sha and the packets' payload digest) plus the
        replacement candidate this wake is for; a mismatch raises and
        unwinds the whole registration. A replay writes and journals
        nothing.
        """

        from hermes_orchestrator.lead_outbox import retire_correction_in

        binding = manifest.manifest.correction_binding
        if binding is None:
            return None
        # The binding is sealed into the manifest digest, but the wake
        # being registered must still BE the replacement it names, and
        # the project it was submitted under must be this one.
        if str(binding["replacementCandidateSha"]) != event.candidate_sha:
            raise ValueError(
                "correction binding names replacement candidate "
                f"{binding['replacementCandidateSha']!r}, not this wake's "
                f"{event.candidate_sha!r}"
            )
        if str(binding["projectKey"]) != project_key:
            raise ValueError(
                f"correction binding names project {binding['projectKey']!r}, "
                f"not {project_key!r}"
            )
        if str(binding["issueId"]) != event.issue_id:
            raise ValueError(
                f"correction binding names issue {binding['issueId']!r}, not "
                f"this wake's {event.issue_id!r}"
            )
        if str(binding["branch"]) != manifest.manifest.branch:
            raise ValueError(
                f"correction binding names branch {binding['branch']!r}, not "
                f"the manifest's {manifest.manifest.branch!r}"
            )
        reservation_event_id = getattr(event, "reservation_event_id", None)
        if reservation_event_id is not None:
            # INFRA-358 correction 07d8cd8b (consolidated boundary): a
            # wake emitted through the corrected-candidate boundary
            # names the exact reservation it was emitted under, and the
            # boundary already handed the worktree's writer lease to Sol
            # for this candidate. Both are re-proven HERE, on the
            # registration's own transaction, before the wake row can
            # become durable: the issue's live lease must still be
            # sol-owned for this exact candidate (a withdrawal that
            # returned custody in between means this handoff is stale),
            # and the retirement below must find that exact reservation
            # epoch active (a later epoch's re-reservation of the same
            # candidate and event is not this emitter's authority).
            lease = connection.execute(
                "SELECT writer_role, submitted_candidate_sha FROM "
                "worktree_leases WHERE project_key = ? AND issue_id = ? "
                "AND state IN ('active', 'checkpointed') "
                "ORDER BY acquired_at DESC, rowid DESC LIMIT 1",
                (project_key, event.issue_id),
            ).fetchone()
            if (
                lease is None
                or canonical_writer_role(lease["writer_role"]) != REVIEWER_WRITER
                or lease["submitted_candidate_sha"] != event.candidate_sha
            ):
                raise ValueError(
                    f"wake {event.event_id!r} names reservation "
                    f"{reservation_event_id!r} but the worktree lease for "
                    f"{event.issue_id!r} is not sol-owned for candidate "
                    f"{event.candidate_sha!r}; custody was returned, so this "
                    "handoff is stale"
                )
        retire_correction_in(
            connection,
            self._events,
            project_key=project_key,
            correction_id=str(binding["correctionId"]),
            issue_id=event.issue_id,
            branch=manifest.manifest.branch,
            reviewed_sha=str(binding["reviewedSha"]),
            payload_sha256=str(binding["payloadSha256"]),
            replacement_candidate_sha=event.candidate_sha,
            replacement_event_id=event.event_id,
            now=now,
            reservation_event_id=reservation_event_id,
        )
        return str(binding["correctionId"])

    def _journal_release_held(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        event: WakeEvent,
        hold_reason: str,
    ) -> None:
        """Journal :data:`MERGER_RELEASE_HELD_EVENT` at most once per wake.

        Runs on the SAME transaction ``register_wake`` is already inside
        -- never a separate one -- so the journal entry and the refusal
        to admit/claim are atomic together. A retried refusal for the
        same wake (a redelivered wake event, a retried release) never
        journals a duplicate.
        """

        aggregate_id = f"wake:{project_key}:{event.event_id}"
        already = connection.execute(
            "SELECT 1 FROM events WHERE event_type = ? AND aggregate_id = ? "
            "LIMIT 1",
            (MERGER_RELEASE_HELD_EVENT, aggregate_id),
        ).fetchone()
        if already is not None:
            return
        self._events.append(
            connection,
            EventInput(
                event_type=MERGER_RELEASE_HELD_EVENT,
                aggregate_type="wake_delivery",
                aggregate_id=aggregate_id,
                correlation_id=event.event_id,
                actor=minted_actor("reviewer"),
                payload={
                    "project_key": project_key,
                    "issue_id": event.issue_id,
                    "system_hold": hold_reason,
                },
            ),
        )

    def _journal_release_held_paused(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        event: WakeEvent,
        pause_reason: str,
    ) -> None:
        """Journal :data:`MERGER_RELEASE_HELD_PROJECT_PAUSED_EVENT` at
        most once per wake.

        Mirrors :meth:`_journal_release_held` exactly (same transaction,
        same dedup-by-aggregate-id shape) for the durable
        ``project_pauses`` refusal (INFRA-342, Sol correction 22cc6aa7).
        """

        aggregate_id = f"wake:{project_key}:{event.event_id}"
        already = connection.execute(
            "SELECT 1 FROM events WHERE event_type = ? AND aggregate_id = ? "
            "LIMIT 1",
            (MERGER_RELEASE_HELD_PROJECT_PAUSED_EVENT, aggregate_id),
        ).fetchone()
        if already is not None:
            return
        self._events.append(
            connection,
            EventInput(
                event_type=MERGER_RELEASE_HELD_PROJECT_PAUSED_EVENT,
                aggregate_type="wake_delivery",
                aggregate_id=aggregate_id,
                correlation_id=event.event_id,
                actor=minted_actor("reviewer"),
                payload={
                    "project_key": project_key,
                    "issue_id": event.issue_id,
                    "project_pause": pause_reason,
                },
            ),
        )

    def review_readiness_renewing_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        event: WakeEvent,
        *,
        now: datetime,
        source: str,
    ) -> ReviewReadiness:
        """The readiness half of :meth:`_readiness_and_renewal_in`."""

        readiness, _refusal = self._readiness_and_renewal_in(
            connection, project_key, event, now=now, source=source
        )
        return readiness

    def _readiness_and_renewal_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        event: WakeEvent,
        *,
        now: datetime,
        source: str,
    ) -> tuple[ReviewReadiness, dict[str, Any] | None]:
        """``project_work_graph.review_readiness`` on the caller's write
        transaction, first curing a stale binding revision (INFRA-563
        part 4).

        When readiness refuses with exactly
        :data:`~hermes_orchestrator.graph_lifecycle.STALE_BINDING_REASON`,
        every stale alias bound to the wake's issue goes through
        :func:`~hermes_orchestrator.graph_lifecycle.
        renew_stale_review_bindings_in` (the ``work-graph bind`` path,
        CAS on the binding revision, one journaled receipt each) and
        readiness is re-read. If it now permits the review, the pending
        ``graph_blocked`` Merger coordinator action filed for THIS wake
        is resolved through the existing
        :func:`~hermes_orchestrator.coordinator_actions.
        resolve_cured_merger_actions_in` on the same transaction. A real
        scope change is refused by the renewal with zero writes and the
        original refusal is returned unchanged -- the hold stays as
        before. Nothing is renewed while the durable system hold is set
        (``system_winddown.system_hold``), whichever caller asks.

        Correction e8be1591 packet 3: the second element is the first
        refusing renewal as ``{node_id, refusal, revision}`` (``revision``
        is the binding's current revision, the CAS token an explicit
        ``work-graph bind`` needs), so ``_journal_graph_blocked`` records
        WHY the automatic renewal did not cure the hold. ``None`` when no
        renewal was attempted or one renewed.
        """

        from hermes_orchestrator.coordinator_actions import (
            resolve_cured_merger_actions_in,
        )
        from hermes_orchestrator.graph_lifecycle import (
            STALE_BINDING_REASON,
            renew_stale_review_bindings_in,
        )
        from hermes_orchestrator.operator_decisions import OperatorDecisions
        from hermes_orchestrator.project_work_graph import review_readiness

        readiness = review_readiness(
            connection, project_key=project_key, issue_id=event.issue_id, now=now
        )
        if readiness.permitted or readiness.reason != STALE_BINDING_REASON:
            return readiness, None
        # Critique N3: never renew while the durable system hold is set --
        # the one check for every caller (``register_wake`` refuses
        # earlier; ``admit_wake`` and the release/settlement passes reach
        # here without their own).
        if _durable_system_hold(connection) is not None:
            return readiness, None
        renewals = renew_stale_review_bindings_in(
            connection,
            project_key=project_key,
            issue_id=event.issue_id,
            now=now,
            trigger={"source": source, "event_id": event.event_id},
        )
        if not any(renewal.renewed for renewal in renewals):
            refused = next(
                (renewal for renewal in renewals if renewal.refusal is not None),
                None,
            )
            return readiness, (
                None
                if refused is None
                else {
                    "node_id": refused.node_id,
                    "refusal": refused.refusal,
                    "revision": refused.from_revision,
                }
            )
        readiness = review_readiness(
            connection, project_key=project_key, issue_id=event.issue_id, now=now
        )
        if readiness.permitted:
            resolve_cured_merger_actions_in(
                connection,
                decisions=OperatorDecisions(self._database),
                events=self._events,
                project_key=project_key,
                blocker_codes=("graph_blocked",),
                cured_by="automatic binding renewal",
                work_ref=event.event_id,
                actor="harness",
            )
        return readiness, None

    def renew_stale_review_bindings(
        self, project_key: str, event: WakeEvent, *, source: str
    ) -> bool:
        """:meth:`review_readiness_renewing_in` in its own transaction,
        for a release-side caller that holds no write transaction.
        A cheap advisory read first, so a wake that is not held on a
        stale binding never opens a write transaction here. ``True``
        when the review is permitted afterwards."""

        from hermes_orchestrator.graph_lifecycle import STALE_BINDING_REASON
        from hermes_orchestrator.project_work_graph import review_readiness

        now = self._now()
        advisory = review_readiness(
            self._database,
            project_key=project_key,
            issue_id=event.issue_id,
            now=now,
        )
        if advisory.permitted or advisory.reason != STALE_BINDING_REASON:
            return advisory.permitted
        with self._database.transaction() as connection:
            readiness = self.review_readiness_renewing_in(
                connection, project_key, event, now=now, source=source
            )
        return bool(readiness.permitted)

    def _journal_graph_blocked(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        event: WakeEvent,
        readiness: ReviewReadiness,
        auto_renewal: dict[str, Any] | None = None,
    ) -> None:
        """Journal :data:`MERGER_GRAPH_BLOCKED_EVENT` at most once per
        (wake, reason).

        ``auto_renewal`` (correction e8be1591 packet 3) is the refusal the
        automatic stale-binding renewal returned, ``{node_id, refusal,
        revision}``; it is added to the payload only when present.

        Runs on the SAME transaction the claim/adopt refusal is already
        inside -- never a separate one -- so the journal entry and the
        zero-write refusal are atomic together. Keyed by ``reason`` (not
        only the wake) so a DIFFERENT blocking reason arriving later for
        the same wake (e.g. a cycle resolves but a fresh prerequisite
        appears) still journals its own event; a retried refusal for the
        identical reason never journals a duplicate.
        """

        aggregate_id = f"wake:{project_key}:{event.event_id}"
        already = connection.execute(
            "SELECT 1 FROM events WHERE event_type = ? AND aggregate_id = ? "
            "AND json_extract(payload_json, '$.reason') = ? LIMIT 1",
            (MERGER_GRAPH_BLOCKED_EVENT, aggregate_id, readiness.reason),
        ).fetchone()
        if already is not None:
            return
        self._events.append(
            connection,
            EventInput(
                event_type=MERGER_GRAPH_BLOCKED_EVENT,
                aggregate_type="wake_delivery",
                aggregate_id=aggregate_id,
                correlation_id=event.event_id,
                actor=minted_actor("reviewer"),
                payload={
                    "project_key": project_key,
                    "issue_id": event.issue_id,
                    "reason": readiness.reason,
                    "node_id": readiness.node_id,
                    **(
                        {}
                        if auto_renewal is None
                        else {"auto_renewal": dict(auto_renewal)}
                    ),
                },
            ),
        )

    def _journal_predecessor_ambiguous(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        event: WakeEvent,
        predecessor_event_id: str,
    ) -> None:
        """Journal :data:`MERGER_PREDECESSOR_AMBIGUOUS_EVENT` at most once
        per (successor wake, predecessor wake).

        INFRA-380 correction 9f9842ef packet 2: runs on the SAME
        transaction the claim refusal is inside, so the diagnostic and
        the zero-claim refusal are atomic together. Keyed by the
        predecessor (not only the successor) so a DIFFERENT ambiguous
        head arriving later still journals its own row, while every
        replayed refusal behind the same head writes nothing more.
        Journaled on the SUCCESSOR's aggregate only -- never on the
        predecessor's, whose latest ``wake_admission.*`` row is the
        durable reason this fence reads.
        """

        aggregate_id = f"wake:{project_key}:{event.event_id}"
        already = connection.execute(
            "SELECT 1 FROM events WHERE event_type = ? AND aggregate_id = ? "
            "AND json_extract(payload_json, '$.predecessor_event_id') = ? "
            "LIMIT 1",
            (MERGER_PREDECESSOR_AMBIGUOUS_EVENT, aggregate_id, predecessor_event_id),
        ).fetchone()
        if already is not None:
            return
        self._events.append(
            connection,
            EventInput(
                event_type=MERGER_PREDECESSOR_AMBIGUOUS_EVENT,
                aggregate_type="wake_delivery",
                aggregate_id=aggregate_id,
                correlation_id=event.event_id,
                actor=minted_actor("reviewer"),
                payload={
                    "project_key": project_key,
                    "issue_id": event.issue_id,
                    "reason": WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS,
                    "predecessor_event_id": predecessor_event_id,
                    "predecessor_reason": WAKE_ADMISSION_IDENTITY_AMBIGUOUS,
                },
            ),
        )

    def _completed_administrative_review(
        self,
        connection: sqlite3.Connection,
        *,
        issue_id: str,
        candidate_sha: str,
    ) -> tuple[str, str] | None:
        """The ``(review_id, condition)`` of the newest review for this
        exact ``(issue_id, candidate_sha)`` IFF it is a completed,
        durably typed administrative ``corrections_required`` return.

        ``None`` for every other case, including a genuinely
        substantive ``corrections_required`` review (INFRA-340 Sol
        correction e64b01cc: those stay terminal, never reopened
        without changed code) -- read on the SAME transaction
        ``register_wake`` is already inside, never a caller snapshot.
        The typed condition is decoded ONLY via
        :func:`~hermes_orchestrator.verdicts.
        parse_administrative_condition_reason` -- an exact match
        against the fixed reason prefix and the closed condition
        vocabulary, never any other inference over the ``reason``
        text.
        """

        row = connection.execute(
            "SELECT review_id, state, reason FROM reviews "
            "WHERE issue_id = ? AND reviewed_sha = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (issue_id, candidate_sha),
        ).fetchone()
        if row is None or str(row["state"]) != "corrections_required":
            return None
        condition = parse_administrative_condition_reason(row["reason"])
        if condition is None:
            return None
        return str(row["review_id"]), condition

    def _reprove_administrative_condition(
        self, project_key: str, manifest: CandidateManifest, condition: str
    ) -> bool:
        """Re-prove ``condition`` is now repaired for ``manifest``.

        Fails closed (``False``) with no exception ever escaping into
        the caller's transaction: an unwired reproof port (the default
        for every existing caller/test), an unknown condition, or any
        exception the injected port itself raises are all treated
        identically -- "not proven", never "proven by default".
        """

        if self._administrative_reproof is None:
            return False
        if condition not in ADMINISTRATIVE_CONDITIONS:
            return False
        try:
            return bool(self._administrative_reproof(project_key, manifest))
        except Exception:
            return False

    def _journal_fresh_attempt_adopted(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        event: WakeEvent,
        *,
        prior_review_id: str,
        condition: str,
    ) -> None:
        """Journal :data:`MERGER_FRESH_ATTEMPT_ADOPTED_EVENT` at most
        once for this fresh wake event.

        Runs on the SAME transaction as the adoption UPDATE below --
        never a separate one -- carrying the prior terminal review's id
        and the exact re-proven condition, so the durable event log
        names precisely which completed review this fresh attempt
        recovered from and why.
        """

        aggregate_id = f"wake:{project_key}:{event.event_id}"
        already = connection.execute(
            "SELECT 1 FROM events WHERE event_type = ? AND aggregate_id = ? "
            "LIMIT 1",
            (MERGER_FRESH_ATTEMPT_ADOPTED_EVENT, aggregate_id),
        ).fetchone()
        if already is not None:
            return
        self._events.append(
            connection,
            EventInput(
                event_type=MERGER_FRESH_ATTEMPT_ADOPTED_EVENT,
                aggregate_type="wake_delivery",
                aggregate_id=aggregate_id,
                correlation_id=event.event_id,
                actor=minted_actor("reviewer"),
                payload={
                    "project_key": project_key,
                    "issue_id": event.issue_id,
                    "candidate_sha": event.candidate_sha,
                    "prior_review_id": prior_review_id,
                    "administrative_condition": condition,
                },
            ),
        )

    def register_wake(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        manifest: ManifestSnapshot,
        pinned_binding: tuple[str, int] | None = None,
    ) -> WakeRegistration:
        """Durably claim one wake for delivery (see ``_register_wake_in``).

        INFRA-360 (Sol correction 560de3ca packet 2): a malformed
        succession chain for this project and issue refuses the WHOLE
        registration. ``review_holds.record_succession_in`` raises out of
        the transaction below, so SQLite rolls it back -- no wake row, no
        event, no claim, no delivery state -- and the caller receives a
        typed ``state = "succession_chain_malformed"`` result rather than
        a registration that silently wrote an unlinked wake. The
        supported recovery is to repair the duplicate/cyclic edges for
        that issue; replaying the identical registration afterwards
        converges with no duplicate wake or edge.
        """

        from hermes_orchestrator.review_holds import (
            SUCCESSION_CHAIN_MALFORMED,
            SuccessionChainMalformed,
        )

        try:
            return self._register_wake_in(
                project_key, event, manifest=manifest, pinned_binding=pinned_binding
            )
        except SuccessionChainMalformed:
            return WakeRegistration(
                state=SUCCESSION_CHAIN_MALFORMED,
                channel_state=None,
                thread_id=None,
                generation=None,
                succession=SUCCESSION_CHAIN_MALFORMED,
            )

    def _register_wake_in(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        manifest: ManifestSnapshot,
        pinned_binding: tuple[str, int] | None = None,
    ) -> WakeRegistration:
        """Durably claim one wake for delivery, binding payload and identity.

        ``pinned_binding`` (INFRA-314, Sol 4e011da4): an identity-scoped
        recovery asserts the exact Reviewer ``(thread_id, generation)`` it
        may act for. Inside this same transaction the live ready channel
        AND the row's own binding (its delivered thread/generation, or
        the receipt's dispatch thread/generation while still pending)
        must equal it; otherwise ``binding_mismatch`` is returned with
        ZERO writes -- the stale-delivery reopen below, which clears a
        receipt and proof to redirect a wake at a replaced channel, is
        never reached for a pinned call.

        The live reviewer channel and the canonical candidate owner are
        resolved inside this transaction, never from a caller snapshot, and
        the transaction-current thread and generation are returned.
        Registration or reopening of a pending wake atomically arms
        heartbeat fallback before any external call. When the channel is
        ready, exactly one caller acquires the exclusive delivery claim and
        receives its token; an unexpired claim held elsewhere returns
        ``in_flight`` without any invoke, and an expired claim is durably
        invalidated and requeued before anything is released, so a crashed
        deliverer recovers after the bounded lease while its abandoned
        token can never complete afterwards. A wake (or
        the canonical owning event of the same candidate identity) that was
        delivered to a stale thread or generation is atomically reopened. A
        payload, digest, or durable file-identity divergence is a conflict
        that changes nothing.

        INFRA-330 (Sol correction): this is THE shared authoritative
        reviewer delivery/claim boundary for every caller (direct or via
        ``CodexQueueDelivery.deliver``/``MergerTurnService.
        release_next_candidate``). By default -- not via an optional
        callback a caller may forget to wire -- the durable system hold
        is evaluated on this same connection immediately before any
        claim (see ``release_or_queue``): a wake's durable ``pending``
        row is still registered/reopened (preserved for explicit
        resume), but it is never claimed/delivered while held, and the
        outcome is ``"system_held"``.

        INFRA-342 (Sol correction 22cc6aa7): immediately after that
        system-hold check, on this SAME connection, a durable
        ``project_pauses`` row for ``project_key`` is honored the same
        way -- the row stays ``pending`` for later ``ProjectPauses.
        resume``, ZERO claim/dispatch writes happen, and the outcome is
        ``"project_paused"``. A pre-open pause snapshot taken by a
        caller (e.g. ``MergerSession._admission_catchup``'s eligibility
        pass) is only ever an optimization to skip pointless work; this
        transaction-local read is the sole authority, so a pause
        committed at any point up to this read is always honored.

        INFRA-339: immediately after that project-pause check (and
        before the one-candidate-at-a-time gate), the same connection
        consults ``project_work_graph.review_readiness`` for the wake's
        issue. When the graph currently records a genuine prerequisite,
        structure, or authorization defect against the review (an
        undone prerequisite, a cycle, an unresolved prerequisite
        identity, a missing authorization, or a stale binding renewal
        requirement), the row is likewise left exactly as
        registered/reopened, nothing is claimed, and the outcome is
        ``"graph_blocked"`` -- a deduplicated ``wake.graph_blocked``
        event is journaled (at most once per wake+reason). The ordinary
        release path re-evaluates readiness the next time it runs, so a
        later prerequisite arrival delivers the wake with no operator
        redelivery.

        INFRA-380 correction 9f9842ef: two more typed, zero-claim
        refusals on this same connection, evaluated after the
        one-candidate-at-a-time gate and immediately BEFORE the
        pending-to-claimed compare-and-swap, so nothing can become
        ``claimed`` past either:

        * ``predecessor_ambiguous`` (packet 2): the head of the
          project's release order is a different pending wake whose
          durable admission outcome is ``admission_identity_ambiguous``
          (:func:`_ambiguous_predecessor`) -- a possibly live input the
          reviewer may already be running. This wake stays ``pending``
          and unclaimed; one deduplicated
          :data:`MERGER_PREDECESSOR_AMBIGUOUS_EVENT` is journaled and
          ``WakeRegistration.blocked_by`` names the predecessor. The
          predecessor's own retry is never fenced by its own reason, so
          the ordinary in-order release resumes as soon as its durable
          outcome changes (a fresh admission or a terminal settlement).
        * ``recovery_claim_live`` (packet 1): the live ready channel's
          exact ``(thread_id, generation)`` carries a live, unexpired
          owner-snapshot recovery claim (:func:`live_channel_recovery_
          claim_in`, the same row ``MergerSession._begin_owner_snapshot_
          attempt`` commits before its external opener). This wake stays
          ``pending`` and unclaimed with ZERO further writes -- no
          diagnostic, no attempt count -- and the ordinary release path
          simply retries once that exact claim resolves or its TTL
          expires. Together with the recovery side's own held check
          (which refuses when any wake is ``claimed``/``delivered``/
          ``admitted``), both ``BEGIN IMMEDIATE`` transactions form ONE
          shared fence: exactly one of a racing recovery action and a
          racing admission ever wins.
        """

        self._project(project_key)
        if (
            event.manifest_digest != manifest.digest
            or event.event_id != manifest.manifest.event_id
            or event.status != manifest.manifest.status
            or event.candidate_sha != manifest.manifest.candidate_sha
            or event.base_sha != manifest.manifest.base_sha
            or event.issue_id not in manifest.manifest.linear_issues
        ):
            return WakeRegistration(
                state="conflict",
                channel_state=None,
                thread_id=None,
                generation=None,
            )
        # INFRA-339: ``review_readiness`` is imported at call time (see
        # the ``TYPE_CHECKING`` note above), now inside
        # :meth:`review_readiness_renewing_in` (INFRA-563 part 4).
        moment = self._now()
        stamp = moment.isoformat()
        lease_deadline = (
            moment + timedelta(seconds=self._wake_claim_lease_seconds)
        ).isoformat()
        identity = manifest.identity
        with self._database.transaction() as connection:
            # Sol correction 370eb20c: invalidate abandoned claims FIRST,
            # in this same transaction, so that any claim this
            # registration is about to treat as expired has already lost
            # its token before another candidate can be released.
            _requeue_expired_claims(connection, project_key, stamp=stamp)
            channel_row = connection.execute(
                "SELECT thread_id, generation, state FROM reviewer_channels "
                "WHERE project_key = ?",
                (project_key,),
            ).fetchone()
            channel_state = (
                str(channel_row["state"]) if channel_row is not None else None
            )
            live_thread = (
                str(channel_row["thread_id"])
                if channel_row is not None
                else None
            )
            live_generation = (
                int(channel_row["generation"])
                if channel_row is not None
                else None
            )

            # INFRA-360 (Sol correction a989bb4d): the succession outcome
            # of THIS registration, reported back on every outcome the
            # fresh-insert path can return.
            succession_outcome: list[str | None] = [None]

            def outcome(
                state: str,
                token: str | None = None,
                *,
                blocked_by: str | None = None,
            ) -> WakeRegistration:
                return WakeRegistration(
                    state=state,
                    channel_state=channel_state,
                    thread_id=live_thread,
                    generation=live_generation,
                    claim_token=token,
                    succession=succession_outcome[0],
                    blocked_by=blocked_by,
                )

            def arm_heartbeat() -> None:
                connection.execute(
                    "UPDATE reviewer_channels SET heartbeat_enabled = 1, "
                    "updated_at = ? WHERE project_key = ?",
                    (stamp, project_key),
                )

            def release_or_queue(event_id: str) -> WakeRegistration:
                """Claim this wake for delivery, or leave it durably queued.

                INFRA-221: the one-candidate-at-a-time gate. While another
                candidate holds the reviewer with an unsettled verdict, this
                wake keeps its durable ``pending`` row -- it IS the queue --
                and no delivery claim is issued, so nothing is rendered into
                the thread. ``MergerTurnService`` releases it through the
                same delivery path once the current verdict settles.

                INFRA-330 (Sol correction): this is the shared authoritative
                admission/claim boundary -- it runs on THIS transaction's
                connection and, by default (no injected callback, no
                test-only seam), refuses to claim while the durable system
                hold (``system_winddown.system_hold``) is set, no matter
                how it got here (a fresh wake, a reopened stale delivery, a
                revived deferred candidate, or a retried release). The
                caller's row was already durably registered/reopened to
                ``pending`` before this runs -- a NEW or REOPENED candidate
                arriving while off still gets/keeps its durable pending row
                (nothing is lost for later resumption); it is only the
                CLAIM -- the state=='claimed' write that actually admits
                delivery -- that never happens. One
                :data:`MERGER_RELEASE_HELD_EVENT` is journaled per wake.
                """

                hold_reason = _durable_system_hold(connection)
                if hold_reason is not None:
                    self._journal_release_held(
                        connection, project_key, event, hold_reason
                    )
                    return outcome("system_held")
                # INFRA-342 (Sol correction 22cc6aa7): the analogous
                # per-project fence, evaluated on this same transaction's
                # connection immediately after the system-hold check.
                # The row was already durably registered/reopened to
                # ``pending`` above -- this only refuses the CLAIM, so an
                # explicit ``ProjectPauses.resume`` lets the ordinary
                # release deliver it later, exactly like ``system_held``.
                pause_reason = _durable_project_pause(connection, project_key)
                if pause_reason is not None:
                    self._journal_release_held_paused(
                        connection, project_key, event, pause_reason
                    )
                    return outcome("project_paused")
                # INFRA-339: review is an executable part of the project
                # dependency graph -- consulted on THIS transaction's
                # connection, after the system hold and project pause
                # (which take precedence over everything) and before the
                # one-candidate-at-a-time gate, so a graph-blocked wake
                # never displaces the currently held reviewer either.
                # The wake's durable ``pending`` row is left exactly as
                # registered/reopened above -- zero further writes here
                # beyond the deduplicated journal event -- so the
                # ordinary release path (recover_outstanding/
                # release_next_candidate) delivers it once the blocking
                # prerequisite resolves, with no operator redelivery.
                # INFRA-563 part 4: a hold whose only cause is a stale
                # binding revision is renewed here, on this transaction,
                # instead of refusing.
                readiness, auto_renewal = self._readiness_and_renewal_in(
                    connection,
                    project_key,
                    event,
                    now=moment,
                    source="register_wake",
                )
                if not readiness.permitted:
                    self._journal_graph_blocked(
                        connection, project_key, event, readiness, auto_renewal
                    )
                    return outcome("graph_blocked")
                if channel_state == "ready" and _reviewer_is_held(
                    connection, project_key, except_event_id=event_id, stamp=stamp
                ):
                    return outcome("queued")
                if channel_state == "ready":
                    # INFRA-393: a seat wake that is dispatched to the
                    # CURRENT seat but not yet admitted is ``pending``,
                    # so the per-row predicate above cannot see it; it
                    # still occupies the seat. Read on THIS transaction,
                    # before the pending-to-claimed CAS, so nothing can
                    # be claimed past it. Never fences itself.
                    seat_holder = _seat_dispatch_holder(connection, project_key)
                    if seat_holder is not None and seat_holder != event_id:
                        return outcome("queued")
                    # INFRA-380 correction 9f9842ef packet 2: the durable
                    # identity-ambiguity fence -- the head of the queue
                    # may be a possibly live input; never claim past it.
                    predecessor = _ambiguous_predecessor(
                        connection, project_key, except_event_id=event_id
                    )
                    if predecessor is not None:
                        self._journal_predecessor_ambiguous(
                            connection, project_key, event, predecessor
                        )
                        return outcome(
                            WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS,
                            blocked_by=predecessor,
                        )
                    # INFRA-380 correction 9f9842ef packet 1: the shared
                    # recovery fence, read on THIS transaction immediately
                    # before the pending-to-claimed CAS -- a live claim
                    # means recovery's external action may be in flight
                    # for this exact channel; zero writes, retry later.
                    if (
                        live_thread is not None
                        and live_generation is not None
                        and live_channel_recovery_claim_in(
                            connection,
                            project_key,
                            thread_id=live_thread,
                            generation=live_generation,
                            now=moment,
                        )
                        is not None
                    ):
                        return outcome(WAKE_REGISTRATION_RECOVERY_CLAIM_LIVE)
                return outcome("pending", claim(event_id))

            def claim(event_id: str) -> str | None:
                if channel_state != "ready":
                    return None
                token = uuid.uuid4().hex
                cursor = connection.execute(
                    "UPDATE wake_deliveries SET state = 'claimed', "
                    "claim_token = ?, claim_expires_at = ?, updated_at = ? "
                    "WHERE project_key = ? AND event_id = ? "
                    "AND state = 'pending'",
                    (token, lease_deadline, stamp, project_key, event_id),
                )
                return token if cursor.rowcount == 1 else None

            def stale_delivery(row: sqlite3.Row) -> bool:
                return (
                    live_generation is not None
                    and channel_state == "ready"
                    and (
                        row["generation"] is None
                        or int(row["generation"]) != live_generation
                        or row["thread_id"] is None
                        or str(row["thread_id"]) != live_thread
                    )
                )

            def payload_conflicts(row: sqlite3.Row) -> bool:
                return (
                    str(row["status"]) != event.status
                    or str(row["issue_id"]) != event.issue_id
                    or str(row["candidate_sha"]) != event.candidate_sha
                    or str(row["base_sha"]) != event.base_sha
                    or str(row["branch"]) != manifest.manifest.branch
                    or str(row["manifest_path"]) != event.manifest_path
                    or str(row["manifest_digest"]) != event.manifest_digest
                    # INFRA-411: the stored stat columns are advisory and
                    # are NOT compared -- a reboot renumbers the device,
                    # and restoring the state dir renumbers the inode and
                    # mtime, on a file whose content never changed.
                )

            row = connection.execute(
                "SELECT status, issue_id, candidate_sha, base_sha, branch, "
                "manifest_path, manifest_digest, manifest_device, "
                "manifest_inode, manifest_size, manifest_mtime_ns, "
                "manifest_mode, state, thread_id, generation, "
                "dispatch_thread_id, dispatch_generation "
                "FROM wake_deliveries "
                "WHERE project_key = ? AND event_id = ?",
                (project_key, event.event_id),
            ).fetchone()
            if pinned_binding is not None:
                pinned_thread, pinned_generation = pinned_binding
                bound_thread = (
                    row["thread_id"] if row is not None and row["thread_id"] else (
                        row["dispatch_thread_id"] if row is not None else None
                    )
                )
                bound_generation = (
                    row["generation"] if row is not None and row["thread_id"] else (
                        row["dispatch_generation"] if row is not None else None
                    )
                )
                if (
                    channel_state != "ready"
                    or live_thread != pinned_thread
                    or live_generation != pinned_generation
                    or (
                        bound_thread is not None
                        and (
                            str(bound_thread) != pinned_thread
                            or bound_generation != pinned_generation
                        )
                    )
                ):
                    return outcome("binding_mismatch")
            if row is not None:
                if payload_conflicts(row):
                    return outcome("conflict")
                state = str(row["state"])
                if state == "delivered" and stale_delivery(row):
                    # INFRA-301: the stale row's dispatch receipt and
                    # admission proof bound the OLD (thread, generation)
                    # -- they name a task that no longer exists, so they
                    # are cleared here, along with the claim, on reopen
                    # for the new binding.
                    connection.execute(
                        "UPDATE wake_deliveries SET state = 'pending', "
                        "claim_token = NULL, claim_expires_at = NULL, "
                        "dispatch_key = NULL, dispatch_thread_id = NULL, "
                        "dispatch_generation = NULL, dispatched_at = NULL, "
                        "input_digest = NULL, admission_kind = NULL, "
                        "admission_proof_json = NULL, admitted_at = NULL, "
                        "updated_at = ? WHERE project_key = ? "
                        "AND event_id = ? AND state = 'delivered'",
                        (stamp, project_key, event.event_id),
                    )
                    arm_heartbeat()
                    return release_or_queue(event.event_id)
                if state == "claimed":
                    # Only an UNEXPIRED claim can still be read here: the
                    # reap above already returned any lapsed claim to
                    # 'pending' and voided its token.
                    arm_heartbeat()
                    return outcome("in_flight")
                if state == "pending":
                    arm_heartbeat()
                    return release_or_queue(event.event_id)
                return outcome(state)
            # INFRA-331: this INSERT is the first durable row of reviewer
            # work for this (project_key, event_id) -- the same authority
            # ``project_is_decommissioned`` fences every other creator
            # (queue admission, work claims, packets, wakes) on. Checked
            # inside this same transaction, immediately before the write,
            # so a decommission that commits first is always visible here,
            # and a decommission racing this transaction waits for this
            # lock and then sees the row ``remaining_work_blockers`` just
            # committed.
            if project_is_decommissioned(connection, project_key):
                return outcome("project_decommissioned")
            registered_fresh = False
            # INFRA-400: ``wake_deliveries_candidate_unique`` is one wake
            # per (project, status, candidate), but a status now has two
            # stored spellings (``FABLE_READY`` / ``CANDIDATE_READY``).
            # The index cannot see across them, so the same candidate
            # identity is read here on every spelling, in this same
            # transaction, and a hit takes exactly the duplicate-wake
            # branch the index would have taken.
            status_spellings = wake_status_spellings(event.status)
            owner_sql = (
                "SELECT event_id, state, thread_id, generation, "
                "issue_id FROM wake_deliveries "
                "WHERE project_key = ? AND status IN ("
                + ", ".join("?" for _ in status_spellings)
                + ") AND candidate_sha = ?"
            )
            owner_parameters = (
                project_key,
                *status_spellings,
                event.candidate_sha,
            )
            try:
                if connection.execute(owner_sql, owner_parameters).fetchone():
                    raise sqlite3.IntegrityError(
                        "wake_deliveries_candidate_unique (either spelling)"
                    )
                connection.execute(
                    "INSERT INTO wake_deliveries("
                    "project_key, event_id, status, issue_id, candidate_sha, "
                    "base_sha, branch, manifest_path, manifest_digest, "
                    "manifest_device, manifest_inode, manifest_size, "
                    "manifest_mtime_ns, manifest_mode, state, attempts, "
                    "created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                    "'pending', 0, ?, ?)",
                    (
                        project_key,
                        event.event_id,
                        event.status,
                        event.issue_id,
                        event.candidate_sha,
                        event.base_sha,
                        manifest.manifest.branch,
                        event.manifest_path,
                        event.manifest_digest,
                        identity.device,
                        identity.inode,
                        identity.size,
                        identity.mtime_ns,
                        identity.mode,
                        stamp,
                        stamp,
                    ),
                )
                registered_fresh = True
            except sqlite3.IntegrityError:
                owner = connection.execute(owner_sql, owner_parameters).fetchone()
                if owner is None:
                    return outcome("conflict")
                state = str(owner["state"])
                if state == "delivered" and stale_delivery(owner):
                    # INFRA-301: same clearing as the direct-row branch
                    # above -- the stale receipt/admission bound the OLD
                    # (thread, generation).
                    connection.execute(
                        "UPDATE wake_deliveries SET state = 'pending', "
                        "claim_token = NULL, claim_expires_at = NULL, "
                        "dispatch_key = NULL, dispatch_thread_id = NULL, "
                        "dispatch_generation = NULL, dispatched_at = NULL, "
                        "input_digest = NULL, admission_kind = NULL, "
                        "admission_proof_json = NULL, admitted_at = NULL, "
                        "updated_at = ? WHERE project_key = ? "
                        "AND event_id = ? AND state = 'delivered'",
                        (stamp, project_key, str(owner["event_id"])),
                    )
                    arm_heartbeat()
                    return outcome("pending_elsewhere")
                if state in ("pending", "claimed"):
                    return outcome("pending_elsewhere")
                if state == "deferred":
                    # The owning wake spent its event-bound reconciliation on
                    # a full window; adopt the fresh event onto the canonical
                    # candidate row so the new boundary reconciles anew.
                    # INFRA-400: ``status`` is adopted with the rest of
                    # the fresh event, so the row keeps naming the sealed
                    # manifest it now points at (the fresh event may carry
                    # the other spelling of the same status).
                    connection.execute(
                        "UPDATE wake_deliveries SET event_id = ?, "
                        "status = ?, "
                        "issue_id = ?, base_sha = ?, branch = ?, "
                        "manifest_path = ?, manifest_digest = ?, "
                        "manifest_device = ?, manifest_inode = ?, "
                        "manifest_size = ?, manifest_mtime_ns = ?, "
                        "manifest_mode = ?, state = 'pending', "
                        "thread_id = NULL, generation = NULL, "
                        "claim_token = NULL, claim_expires_at = NULL, "
                        "updated_at = ? WHERE project_key = ? "
                        "AND event_id = ? AND state = 'deferred'",
                        (
                            event.event_id,
                            event.status,
                            event.issue_id,
                            event.base_sha,
                            manifest.manifest.branch,
                            event.manifest_path,
                            event.manifest_digest,
                            identity.device,
                            identity.inode,
                            identity.size,
                            identity.mtime_ns,
                            identity.mode,
                            stamp,
                            project_key,
                            str(owner["event_id"]),
                        ),
                    )
                    arm_heartbeat()
                    return release_or_queue(event.event_id)
                if state == "completed":
                    # INFRA-340 Sol correction e64b01cc: a fresh event
                    # for the exact unchanged candidate may resume past
                    # a prior COMPLETED corrections_required review
                    # only when that return was administrative and its
                    # specific repaired condition is durably re-proven
                    # right here, on this same transaction -- never a
                    # blanket reopen of every completed candidate, and
                    # never inferred from free-form text (see
                    # ``_completed_administrative_review``). A
                    # substantive corrections_required verdict, or an
                    # administrative one whose condition does not
                    # re-prove, falls through to ``outcome(state)``
                    # below exactly as before this correction --
                    # terminal, zero writes.
                    administrative = self._completed_administrative_review(
                        connection,
                        issue_id=str(owner["issue_id"]),
                        candidate_sha=event.candidate_sha,
                    )
                    if administrative is not None:
                        prior_review_id, condition = administrative
                        if self._reprove_administrative_condition(
                            project_key, manifest.manifest, condition
                        ):
                            connection.execute(
                                "UPDATE wake_deliveries SET event_id = ?, "
                                "status = ?, "
                                "issue_id = ?, base_sha = ?, branch = ?, "
                                "manifest_path = ?, manifest_digest = ?, "
                                "manifest_device = ?, manifest_inode = ?, "
                                "manifest_size = ?, manifest_mtime_ns = ?, "
                                "manifest_mode = ?, state = 'pending', "
                                "thread_id = NULL, generation = NULL, "
                                "claim_token = NULL, claim_expires_at = NULL, "
                                "updated_at = ? WHERE project_key = ? "
                                "AND event_id = ? AND state = 'completed'",
                                (
                                    event.event_id,
                                    event.status,
                                    event.issue_id,
                                    event.base_sha,
                                    manifest.manifest.branch,
                                    event.manifest_path,
                                    event.manifest_digest,
                                    identity.device,
                                    identity.inode,
                                    identity.size,
                                    identity.mtime_ns,
                                    identity.mode,
                                    stamp,
                                    project_key,
                                    str(owner["event_id"]),
                                ),
                            )
                            self._journal_fresh_attempt_adopted(
                                connection,
                                project_key,
                                event,
                                prior_review_id=prior_review_id,
                                condition=condition,
                            )
                            arm_heartbeat()
                            return release_or_queue(event.event_id)
                    return outcome(state)
                return outcome(state)
            if registered_fresh:
                # INFRA-358 correction 362ca8b2 P1: THE
                # correction-completion boundary. The row just inserted
                # is the replacement candidate's durable handoff back to
                # review; in this SAME transaction it ends the ONE
                # correction the manifest's digest-sealed
                # ``correctionBinding`` names -- never a correction
                # inferred from issue, branch or wake history. Every
                # other outstanding correction keeps its Builder
                # execution slot. A refusal raises and rolls this whole
                # registration back, so the wake can never be durable
                # while the correction it completes is not. Deliberately
                # OUTSIDE the insert's own ``except
                # sqlite3.IntegrityError`` (which owns the
                # duplicate-wake branch), so a constraint failure here
                # can never be misread as a duplicate registration.
                self._retire_bound_correction(
                    connection,
                    manifest=manifest,
                    event=event,
                    project_key=project_key,
                    now=moment,
                )
            # INFRA-360 (Sol correction fcc2a4e3 packet 1): this INSERT
            # is the moment a candidate wake comes into existence for its
            # issue, so it is the ONLY moment at which a durable
            # predecessor -> successor edge can honestly be recorded. In
            # this same transaction, and only when the issue's prior
            # candidate is ALREADY durably replaced right now (its own
            # replaced review anchored by its recording receipt, or the
            # complete correlated CandidateWithdrawal receipt pair), one
            # exactly-once ``wake.succession_recorded`` event is journaled
            # binding that predecessor to this successor. A candidate
            # registered while the prior one is still live gets no edge --
            # and review-reassess accepts no successor without one.
            #
            # Deferred import: ``review_holds`` is a small leaf module,
            # but importing it at module scope from here would add an
            # import edge into this already heavily cycled module for a
            # single call site.
            from hermes_orchestrator.review_holds import record_succession_in

            succession_outcome[0] = record_succession_in(
                connection,
                self._events,
                project_key=project_key,
                successor_event=event.event_id,
                issue_id=event.issue_id,
                successor_candidate=event.candidate_sha,
            ).kind
            arm_heartbeat()
            return release_or_queue(event.event_id)

    def record_wake_delivery_success(
        self,
        project_key: str,
        *,
        thread_id: str,
        generation: int,
        event_id: str,
        claim_token: str,
        candidate_sha: str | None = None,
        admission: AdmissionProof | None = None,
    ) -> bool:
        """Atomically record channel evidence and wake delivery together.

        The reviewer-channel compare-and-swap (exact thread and generation),
        the claimed-to-delivered transition bound to the exact claim token,
        and the heartbeat recomputation over all outstanding wakes happen in
        one transaction: a stale token cannot complete, a crash leaves the
        pre-armed fallback intact, and heartbeat is disabled only when no
        pending or claimed wake remains for the project.

        Sol correction 370eb20c: this transition also FAILS CLOSED for a
        LATE success arriving from a claim that has since lapsed or been
        invalidated. State and token alone were not enough — an expired
        claimant kept a usable token, so once another candidate had been
        released its late success could still mark a second row
        ``delivered``. The transition now additionally requires that the
        row's claim has not lapsed as of this instant, and that no OTHER
        candidate holds the reviewer. Both are read inside the same
        ``BEGIN IMMEDIATE`` transaction as the write, so a late success
        cannot slip between the read and the write of a concurrent
        release, and the single-delivered-candidate invariant holds.

        INFRA-301: an optional ``admission`` proof, persisted in the SAME
        transaction as the CAS above. It must bind to exactly this call's
        ``project_key``/``event_id``/``thread_id``/``generation`` and to
        the row's durable dispatch receipt (:meth:`record_wake_dispatch`)
        on EVERY receipt field -- ``dispatch_key``, ``input_digest``,
        ``dispatch_thread_id``, ``dispatch_generation`` and
        ``dispatched_at`` -- plus the row's own ``candidate_sha`` and
        ``issue_id`` (Sol C01: a matching dispatch key alone is never
        trusted, and a row with no receipt has no identity to prove
        against). The proof must also carry the downstream identity its
        kind requires and an authoritative, parseable, aware
        ``admitted_at`` at or after ``dispatched_at`` (Sol C02).
        Otherwise the whole call fails closed with ``False`` and writes
        nothing, the delivery included. Callers that pass no
        ``admission`` see today's behavior byte-for-byte.
        """

        self._project(project_key)
        stamp = self._now().isoformat()
        if admission is not None and (
            admission_proof_defect(
                admission,
                project_key=project_key,
                event_id=event_id,
                thread_id=thread_id,
                generation=generation,
            )
            is not None
        ):
            return False
        try:
            with self._database.transaction() as connection:
                if admission is not None and not _admission_binds_to_row(
                    connection,
                    project_key,
                    event_id,
                    admission,
                    thread_id=thread_id,
                    generation=generation,
                ):
                    raise _WakeCasMiss
                # INFRA-393 O3 "Added checks": a seat's channel-receipt
                # proof must ALSO bind to a durably received
                # ``seat_packets`` row fetched by the still-active
                # binding session, checked in this SAME transaction --
                # see ``_channel_receipt_binds_to_seat_packet``.
                if (
                    admission is not None
                    and admission.kind == "channel_receipt"
                    and not _channel_receipt_binds_to_seat_packet(
                        connection, admission, thread_id=thread_id
                    )
                ):
                    raise _WakeCasMiss
                if _reviewer_is_held(
                    connection,
                    project_key,
                    except_event_id=event_id,
                    stamp=stamp,
                ):
                    raise _WakeCasMiss
                channel = connection.execute(
                    "UPDATE reviewer_channels SET "
                    "last_delivered_event_id = ?, "
                    "last_delivered_candidate_sha = "
                    "coalesce(?, last_delivered_candidate_sha), "
                    "updated_at = ? "
                    "WHERE project_key = ? AND thread_id = ? "
                    "AND generation = ? AND state = 'ready'",
                    (
                        event_id,
                        candidate_sha,
                        stamp,
                        project_key,
                        thread_id,
                        generation,
                    ),
                )
                if channel.rowcount != 1:
                    raise _WakeCasMiss
                # A claim is usable only up to and including its deadline
                # instant; past it the lease has lapsed, and any release
                # that observed the lapse already voided this token via
                # _requeue_expired_claims, so the token test fails too.
                if admission is None:
                    wake = connection.execute(
                        "UPDATE wake_deliveries SET state = 'delivered', "
                        "thread_id = ?, generation = ?, claim_token = NULL, "
                        "claim_expires_at = NULL, "
                        "attempts = attempts + 1, updated_at = ? "
                        "WHERE project_key = ? AND event_id = ? "
                        "AND state = 'claimed' AND claim_token = ? "
                        "AND claim_expires_at IS NOT NULL "
                        "AND claim_expires_at >= ?",
                        (
                            thread_id,
                            generation,
                            stamp,
                            project_key,
                            event_id,
                            claim_token,
                            stamp,
                        ),
                    )
                else:
                    wake = connection.execute(
                        "UPDATE wake_deliveries SET state = 'delivered', "
                        "thread_id = ?, generation = ?, claim_token = NULL, "
                        "claim_expires_at = NULL, "
                        "attempts = attempts + 1, "
                        "admission_kind = ?, admission_proof_json = ?, "
                        "admitted_at = ?, updated_at = ? "
                        "WHERE project_key = ? AND event_id = ? "
                        "AND state = 'claimed' AND claim_token = ? "
                        "AND claim_expires_at IS NOT NULL "
                        "AND claim_expires_at >= ? "
                        "AND dispatch_key = ? AND input_digest = ? "
                        "AND dispatch_thread_id = ? AND dispatch_generation = ? "
                        "AND dispatched_at = ? AND candidate_sha = ? "
                        "AND issue_id = ?",
                        (
                            thread_id,
                            generation,
                            admission.kind,
                            admission.as_json(),
                            admission.admitted_at,
                            stamp,
                            project_key,
                            event_id,
                            claim_token,
                            stamp,
                            admission.dispatch_key,
                            admission.input_digest,
                            thread_id,
                            generation,
                            admission.dispatched_at,
                            admission.candidate_sha,
                            admission.issue_id,
                        ),
                    )
                if wake.rowcount != 1:
                    raise _WakeCasMiss
                self._recompute_heartbeat(connection, project_key, stamp)
                if admission is not None:
                    self._events.append(
                        connection,
                        EventInput(
                            event_type="wake_admission.committed",
                            aggregate_type="wake_delivery",
                            aggregate_id=f"wake:{project_key}:{event_id}",
                            correlation_id=event_id,
                            actor=minted_actor("reviewer"),
                            payload={
                                "project_key": project_key,
                                "event_id": event_id,
                                "thread_id": thread_id,
                                "generation": generation,
                                "admission_kind": admission.kind,
                                "dispatch_key": admission.dispatch_key,
                                "input_digest": admission.input_digest,
                                "admitted_at": admission.admitted_at,
                            },
                        ),
                    )
        except _WakeCasMiss:
            return False
        return True

    def record_pending_wake_admission(
        self,
        project_key: str,
        event_id: str,
        *,
        admission: AdmissionProof,
        candidate_sha: str,
        binding: PendingAdmissionBinding,
    ) -> Literal["committed", "already"] | Literal[False]:
        """INFRA-316: attach a proven :class:`AdmissionProof` to an
        already-admitted ``pending`` wake and move exactly that row
        ``pending -> delivered`` in ONE compare-and-set transaction --
        the owner-scoped counterpart of :meth:`record_wake_delivery_success`
        for a row nobody holds a claim on. Fails closed with ``False`` and
        zero writes unless the proof is self-consistent
        (:func:`admission_proof_defect`), binds to the row's receipt,
        candidate and issue on every field (:func:`_admission_binds_to_row`),
        the row is ``pending`` and unclaimed with no proof, the exact Sol
        writer authority and registered artifact the caller proved still
        hold (:class:`PendingAdmissionBinding`, Sol a9fc693f C01/C02), no
        OTHER wake of the project holds custody -- ``delivered``,
        ``admitted`` or ``claimed`` under a live, expired or undated claim
        (:func:`_other_custody_exists`, C03: this repair settles nothing
        but its own row) -- and the live channel is the proof's exact
        ready thread/generation. Returns ``"committed"`` when THIS call
        wrote the proof, ``"already"`` when the row already carries this
        exact proof AND the lease binding durably recorded in the same
        transaction as that proof (the ``wake_admission.committed``
        event) names this caller's lease (Sol 6713bfdd: a stale or
        different lease never adopts an existing proof), else ``False``.
        Never resends input."""

        self._project(project_key)
        stamp = self._now().isoformat()
        if (
            admission_proof_defect(
                admission,
                project_key=project_key,
                event_id=event_id,
                thread_id=admission.thread_id,
                generation=admission.generation,
            )
            is not None
        ):
            return False
        try:
            with self._database.transaction() as connection:
                if not _admission_binds_to_row(
                    connection,
                    project_key,
                    event_id,
                    admission,
                    thread_id=admission.thread_id,
                    generation=admission.generation,
                ):
                    raise _WakeCasMiss
                row = connection.execute(
                    "SELECT state, claim_token, thread_id, generation, "
                    "admission_proof_json FROM wake_deliveries "
                    "WHERE project_key = ? AND event_id = ?",
                    (project_key, event_id),
                ).fetchone()
                if row is None:
                    raise _WakeCasMiss
                if row["admission_proof_json"] is not None:
                    identical = (
                        str(row["state"]) in ("delivered", "admitted", "completed")
                        and row["thread_id"] == admission.thread_id
                        and row["generation"] == admission.generation
                        and str(row["admission_proof_json"]) == admission.as_json()
                    )
                    if not identical:
                        raise _WakeCasMiss
                    recorded = _pending_reconciliation_binding(
                        connection, project_key, event_id
                    )
                    if recorded is None or recorded != PendingReconciliationRecord(
                        lease_id=binding.lease_id,
                        lease_writer_ref=binding.lease_writer_ref,
                        lease_writer_generation=binding.lease_writer_generation,
                        thread_id=admission.thread_id,
                        generation=admission.generation,
                        dispatch_key=admission.dispatch_key,
                        input_digest=admission.input_digest,
                        turn_id=admission.turn_id,
                        item_id=admission.item_id,
                    ):
                        raise _WakeCasMiss
                    return "already"
                if str(row["state"]) != "pending" or row["claim_token"] is not None:
                    raise _WakeCasMiss
                if binding.lease_issue_id != admission.issue_id or (
                    binding.lease_candidate_sha != candidate_sha
                ):
                    raise _WakeCasMiss
                if not _lease_binding_holds(connection, project_key, binding):
                    raise _WakeCasMiss
                if not _manifest_binding_holds(
                    connection, project_key, event_id, binding
                ):
                    raise _WakeCasMiss
                if _other_custody_exists(connection, project_key, event_id=event_id):
                    raise _WakeCasMiss
                channel = connection.execute(
                    "UPDATE reviewer_channels SET "
                    "last_delivered_event_id = ?, "
                    "last_delivered_candidate_sha = ?, updated_at = ? "
                    "WHERE project_key = ? AND thread_id = ? "
                    "AND generation = ? AND state = 'ready'",
                    (
                        event_id,
                        candidate_sha,
                        stamp,
                        project_key,
                        admission.thread_id,
                        admission.generation,
                    ),
                )
                if channel.rowcount != 1:
                    raise _WakeCasMiss
                wake = connection.execute(
                    "UPDATE wake_deliveries SET state = 'delivered', "
                    "thread_id = ?, generation = ?, claim_token = NULL, "
                    "claim_expires_at = NULL, admission_kind = ?, "
                    "admission_proof_json = ?, admitted_at = ?, updated_at = ? "
                    "WHERE project_key = ? AND event_id = ? "
                    "AND state = 'pending' AND claim_token IS NULL "
                    "AND admission_proof_json IS NULL "
                    "AND dispatch_key = ? AND input_digest = ? "
                    "AND dispatch_thread_id = ? AND dispatch_generation = ? "
                    "AND dispatched_at = ? AND candidate_sha = ? AND issue_id = ? "
                    # INFRA-411: the manifest identity in this CAS is
                    # the CONTENT DIGEST alone. The stat columns are
                    # advisory: a reboot renumbers st_dev and restoring
                    # or relocating the state dir renumbers st_ino and
                    # st_mtime_ns on a file whose bytes never changed,
                    # which would otherwise strand an admissible wake
                    # with no supported clearing command.
                    "AND manifest_path = ? AND manifest_digest = ? "
                    "AND status = ? AND base_sha = ? "
                    "AND branch = ?",
                    (
                        admission.thread_id,
                        admission.generation,
                        admission.kind,
                        admission.as_json(),
                        admission.admitted_at,
                        stamp,
                        project_key,
                        event_id,
                        admission.dispatch_key,
                        admission.input_digest,
                        admission.thread_id,
                        admission.generation,
                        admission.dispatched_at,
                        candidate_sha,
                        admission.issue_id,
                        binding.manifest_path,
                        binding.manifest_digest,
                        binding.status,
                        binding.base_sha,
                        binding.branch,
                    ),
                )
                if wake.rowcount != 1:
                    raise _WakeCasMiss
                self._recompute_heartbeat(connection, project_key, stamp)
                self._events.append(
                    connection,
                    EventInput(
                        event_type="wake_admission.committed",
                        aggregate_type="wake_delivery",
                        aggregate_id=f"wake:{project_key}:{event_id}",
                        correlation_id=event_id,
                        actor=minted_actor("reviewer"),
                        payload={
                            "project_key": project_key,
                            "event_id": event_id,
                            "thread_id": admission.thread_id,
                            "generation": admission.generation,
                            "admission_kind": admission.kind,
                            "dispatch_key": admission.dispatch_key,
                            "input_digest": admission.input_digest,
                            "admitted_at": admission.admitted_at,
                            "turn_id": admission.turn_id,
                            "item_id": admission.item_id,
                            "pending_reconciled": True,
                            "lease_id": binding.lease_id,
                            "lease_writer_ref": binding.lease_writer_ref,
                            "lease_writer_generation": binding.lease_writer_generation,
                        },
                    ),
                )
        except _WakeCasMiss:
            return False
        return "committed"

    def pending_reconciliation_record(
        self, project_key: str, event_id: str
    ) -> PendingReconciliationRecord | None:
        """The ATOMIC pending reconciliation's record for this wake's
        CURRENT proof (see :func:`_pending_reconciliation_binding`), or
        ``None`` when the current proof was not attached by that
        transition or was superseded by an ordinary admission."""

        return _pending_reconciliation_binding(self._database, project_key, event_id)

    def consumed_turn_ids(self, project_key: str, event_id: str) -> frozenset[str]:
        """INFRA-317 (Sol 44fdc2ba C04): the provider turns an explicitly
        authorized strict continuation has already CONSUMED for this
        wake -- the turn each ``wake.completed_turn_stalled`` marker
        retired when it moved the wake to ``stalled`` and cleared the
        receipt that turn had admitted. Ordinary admission reconciliation
        never binds a later receipt to one of them, and an owner-only
        fresh start never counts one as its new turn."""

        rows = self._database.execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "AND aggregate_id = ?",
            (CONSUMED_TURN_MARKER_EVENT, f"wake:{project_key}:{event_id}"),
        ).fetchall()
        consumed: set[str] = set()
        for row in rows:
            payload = json.loads(str(row["payload_json"]))
            turn_id = payload.get("turn_id")
            if isinstance(turn_id, str) and turn_id:
                consumed.add(turn_id)
        return frozenset(consumed)

    def record_wake_attempt_failed(
        self,
        project_key: str,
        event_id: str,
        *,
        claim_token: str,
        attempted: bool = True,
    ) -> None:
        """Release the delivery claim after an explicit failed attempt.

        ``attempted=False`` is the same release for a wake whose turn it
        simply was not yet (the project's one pull-request slot is
        occupied): nothing was tried, so ``attempts`` is left alone and
        the still-queued candidate stays withdrawable
        (``candidate-withdraw`` takes ``attempts = 0`` only)."""

        self._project(project_key)
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE wake_deliveries SET state = 'pending', "
                "claim_token = NULL, claim_expires_at = NULL, "
                "attempts = attempts + ?, updated_at = ? "
                "WHERE project_key = ? AND event_id = ? "
                "AND state = 'claimed' AND claim_token = ?",
                (
                    1 if attempted else 0,
                    self._now().isoformat(),
                    project_key,
                    event_id,
                    claim_token,
                ),
            )

    def record_wake_publication_refused(
        self, project_key: str, event_id: str, *, claim_token: str, reason: str
    ) -> None:
        """INFRA-381 correction e60dcbc8 packet 1: the exact-wake TERMINAL
        transition for a candidate whose pull-request publication is
        DURABLY, PERMANENTLY refused -- distinct from
        :meth:`record_wake_attempt_failed`, which returns a row to the
        ordinary retryable ``'pending'`` FIFO. This frees the wake's own
        delivery claim into ``'publication_refused'`` instead: no
        further redelivery ever picks it up again on its own (it is no
        longer ``'pending'``), yet it never pretends review completed
        either. The only thing that ever moves it again is
        ``MergerTurnService.outstanding_wake``'s descendant-supersession
        scan, once a proven descendant candidate for the same issue
        exists -- exactly like an obsolete unreviewed wake, retired to
        ``'completed'`` (INFRA-218 S2), extended to this state.

        Causally consistent with the journal write that already
        happened before this is ever called
        (``PullPublicationJournal.refuse()``, on a different connection
        than this table): this is the JOURNAL-FIRST idempotent
        follow-on, never the other way around, since a permanent
        publication refusal must be durable before the wake is ever
        told to stop retrying. Replay-safe by the same compare-and-set
        ``record_wake_attempt_failed`` uses -- an exact live claim
        (``state = 'claimed' AND claim_token = ?``): a retry of the
        identical wake identity re-discovers the SAME terminal journal
        row with zero GitHub calls
        (``PullRequestPublisher.ensure``'s own discovery-adopt path)
        and calls back in here, where the CAS is now a no-op (the row
        already left ``'claimed'`` -- either already
        ``'publication_refused'`` from the first call, or reclaimed
        under a fresh token by a distinct caller, which is free to
        retire the row exactly once for itself). Never double-writes
        the ``wake_admission.publication_refused`` event for the same
        claim.
        """

        self._project(project_key)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE wake_deliveries SET state = 'publication_refused', "
                "claim_token = NULL, claim_expires_at = NULL, updated_at = ? "
                "WHERE project_key = ? AND event_id = ? "
                "AND state = 'claimed' AND claim_token = ?",
                (stamp, project_key, event_id, claim_token),
            )
            if cursor.rowcount == 1:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="wake_admission.publication_refused",
                        aggregate_type="wake_delivery",
                        aggregate_id=f"wake:{project_key}:{event_id}",
                        correlation_id=event_id,
                        actor=minted_actor("reviewer"),
                        payload={
                            "project_key": project_key,
                            "event_id": event_id,
                            "reason": reason,
                        },
                    ),
                )

    def record_wake_dispatch(
        self,
        project_key: str,
        event_id: str,
        *,
        claim_token: str,
        thread_id: str,
        generation: int,
        input_digest: str,
        connection: sqlite3.Connection | None = None,
        dispatched_at: str | None = None,
    ) -> WakeDispatch | None:
        """Durably record, under the live claim and BEFORE the external
        invoke, that this exact input digest is about to be dispatched to
        this exact thread/generation (INFRA-301: exactly-once external
        dispatch, mirroring :meth:`record_ci_repair_dispatch`). ``None``
        with no write unless the row is ``claimed`` under exactly
        ``claim_token``. Replaying the identical dispatch (same key) is
        idempotent -- the stored ``dispatched_at`` is left untouched
        rather than advanced, so the receipt keeps naming the FIRST
        attempt at this exact input. A different input digest under the
        same live claim rewrites the receipt (a genuinely new attempt),
        recording a fresh ``dispatched_at``.

        ``connection``: INFRA-393 C2, the same shape as
        :meth:`clear_wake_dispatch`'s. When the caller supplies its OWN
        already-open transaction connection -- the Claude deliverer,
        whose "external invoke" is itself a durable ``seat_packets``
        write, so receipt and packet commit or roll back as ONE
        transaction -- this method writes directly on it and opens no
        transaction of its own. ``None`` (every Codex caller) is
        unchanged: this method opens and commits its own
        ``BEGIN IMMEDIATE``.

        ``dispatched_at``: INFRA-533. When the external dispatch under
        this exact key ALREADY happened (the Claude deliverer's seat
        packet exists, e.g. after a foreign clear dropped its receipt),
        a newly written receipt records that moment instead of now --
        otherwise a packet the seat already received would carry an
        ``admitted_at`` before its own receipt's ``dispatched_at`` and
        could never be admitted. Ignored when the receipt already
        carries this key; ``None`` (every Codex caller) stamps now.
        """

        self._project(project_key)
        stamp = self._now().isoformat()
        key = wake_dispatch_key(
            project_key, event_id, thread_id, generation, input_digest
        )
        with (
            nullcontext(connection)
            if connection is not None
            else self._database.transaction()
        ) as connection:
            row = connection.execute(
                "SELECT dispatch_key, dispatched_at FROM wake_deliveries "
                "WHERE project_key = ? AND event_id = ? "
                "AND state = 'claimed' AND claim_token = ?",
                (project_key, event_id, claim_token),
            ).fetchone()
            if row is None:
                return None
            if row["dispatch_key"] == key:
                dispatched_at = str(row["dispatched_at"])
            else:
                dispatched_at = dispatched_at or stamp
                connection.execute(
                    "UPDATE wake_deliveries SET dispatch_key = ?, "
                    "dispatch_thread_id = ?, dispatch_generation = ?, "
                    "dispatched_at = ?, input_digest = ?, updated_at = ? "
                    "WHERE project_key = ? AND event_id = ? "
                    "AND state = 'claimed' AND claim_token = ?",
                    (
                        key,
                        thread_id,
                        generation,
                        dispatched_at,
                        input_digest,
                        stamp,
                        project_key,
                        event_id,
                        claim_token,
                    ),
                )
                self._events.append(
                    connection,
                    EventInput(
                        event_type="wake_admission.dispatched",
                        aggregate_type="wake_delivery",
                        aggregate_id=f"wake:{project_key}:{event_id}",
                        correlation_id=event_id,
                        actor=minted_actor("reviewer"),
                        payload={
                            "project_key": project_key,
                            "event_id": event_id,
                            "thread_id": thread_id,
                            "generation": generation,
                            "dispatch_key": key,
                            "input_digest": input_digest,
                        },
                    ),
                )
        return WakeDispatch(
            event_id=event_id,
            dispatch_key=key,
            thread_id=thread_id,
            generation=generation,
            dispatched_at=dispatched_at,
            input_digest=input_digest,
        )

    def wake_dispatch(
        self, project_key: str, event_id: str
    ) -> WakeDispatch | None:
        """Read the durable dispatch receipt for one wake, if any."""

        self._project(project_key)
        row = self._database.execute(
            "SELECT dispatch_key, dispatch_thread_id, dispatch_generation, "
            "dispatched_at, input_digest FROM wake_deliveries "
            "WHERE project_key = ? AND event_id = ?",
            (project_key, event_id),
        ).fetchone()
        if row is None or row["dispatch_key"] is None:
            return None
        return WakeDispatch(
            event_id=event_id,
            dispatch_key=str(row["dispatch_key"]),
            thread_id=str(row["dispatch_thread_id"]),
            generation=int(row["dispatch_generation"]),
            dispatched_at=str(row["dispatched_at"]),
            input_digest=str(row["input_digest"]),
        )

    def clear_wake_dispatch(
        self,
        project_key: str,
        event_id: str,
        *,
        claim_token: str,
        connection: sqlite3.Connection | None = None,
    ) -> bool:
        """Drop a dispatch receipt under the live claim, so a fresh
        dispatch may be attempted. ``False`` with no write unless the
        row is ``claimed`` under exactly ``claim_token`` and currently
        carries a receipt.

        ``connection``: INFRA-393 reconciliation. When the caller
        supplies its OWN already-open transaction connection -- so this
        clear commits atomically alongside a Claude seat's orphaned-
        packet supersede (design section (c) O1: "the orphan packet
        moves to superseded in the same transaction") -- this method
        writes directly on it and opens no transaction of its own; the
        caller owns the commit/rollback boundary. ``None`` (every
        existing Codex caller) is unchanged: this method opens and
        commits its own ``BEGIN IMMEDIATE``.
        """

        self._project(project_key)

        def _clear(active: sqlite3.Connection) -> bool:
            cursor = active.execute(
                "UPDATE wake_deliveries SET dispatch_key = NULL, "
                "dispatch_thread_id = NULL, dispatch_generation = NULL, "
                "dispatched_at = NULL, input_digest = NULL, updated_at = ? "
                "WHERE project_key = ? AND event_id = ? "
                "AND state = 'claimed' AND claim_token = ? "
                "AND dispatch_key IS NOT NULL",
                (self._now().isoformat(), project_key, event_id, claim_token),
            )
            if cursor.rowcount == 1:
                self._events.append(
                    active,
                    EventInput(
                        event_type="wake_admission.receipt_cleared",
                        aggregate_type="wake_delivery",
                        aggregate_id=f"wake:{project_key}:{event_id}",
                        correlation_id=event_id,
                        actor=minted_actor("reviewer"),
                        payload={
                            "project_key": project_key,
                            "event_id": event_id,
                        },
                    ),
                )
            return cursor.rowcount == 1

        if connection is not None:
            return _clear(connection)
        with self._database.transaction() as connection:
            return _clear(connection)

    @staticmethod
    def _recompute_heartbeat(
        connection: sqlite3.Connection, project_key: str, stamp: str
    ) -> None:
        outstanding = connection.execute(
            "SELECT EXISTS(SELECT 1 FROM wake_deliveries "
            "WHERE project_key = ? AND state IN ('pending', 'claimed'))",
            (project_key,),
        ).fetchone()
        connection.execute(
            "UPDATE reviewer_channels SET heartbeat_enabled = ?, "
            "updated_at = ? WHERE project_key = ?",
            (1 if outstanding[0] else 0, stamp, project_key),
        )

    def admitted_stack_binding(
        self, project_key: str, event_id: str
    ) -> StackAdmissionBinding | None:
        """The DURABLE aggregate binding written when this wake was admitted.

        Sol correction b0507ba1 packet 2: the single read-back of the
        binding :meth:`admit_wake` committed. ``None`` means no aggregate
        binding was ever recorded for this wake -- for an ordinary
        candidate that is simply the truth, and for a branch-mismatched
        one it is a refusal (see ``merge.consume_admitted_binding``),
        never a licence to re-prove a fresh binding.

        Sol correction 558fe7f6 packet 1 (migration 0118):
        ``stack_aggregate_custody_id`` is read back verbatim onto the
        returned binding's ``custody_id``. A row admitted under a live
        ``ci_repair_custody`` attempt has no matching
        ``aggregate_pull_requests`` row, so ``repository``/``branch`` are
        additionally resolved from the EXACT ``ci_repair_custody`` row
        this ``custody_id`` names -- never merely the pull request number
        alone, which a terminal (abandoned/consumed) row can share with a
        later replacement attempt. A pre-118 row (``stack_aggregate_
        custody_id IS NULL``) keeps byte-for-byte today's behavior: the
        ``ci_repair_custody`` join can never match a NULL id, so
        ``repository``/``branch`` fall back to the ``aggregate_pull_
        requests`` join alone, exactly as before this correction.
        """

        from hermes_orchestrator.review_intake import StackAdmissionBinding

        row = self._database.execute(
            "SELECT w.stack_aggregate_pr_number AS pr, "
            "w.stack_aggregate_revision AS rev, "
            "w.stack_aggregate_head_sha AS head, "
            "w.stack_aggregate_custody_id AS custody_id, "
            "COALESCE(a.repository, c.repository) AS repository, "
            "COALESCE(a.branch, c.branch) AS branch FROM wake_deliveries w "
            "LEFT JOIN aggregate_pull_requests a "
            "ON a.project_key = w.project_key "
            "AND a.pr_number = w.stack_aggregate_pr_number "
            "LEFT JOIN ci_repair_custody c "
            "ON c.project_key = w.project_key "
            "AND c.pr_number = w.stack_aggregate_pr_number "
            "AND c.custody_id = w.stack_aggregate_custody_id "
            "WHERE w.project_key = ? AND w.event_id = ?",
            (project_key, event_id),
        ).fetchone()
        if row is None or row["pr"] is None or row["rev"] is None:
            return None
        return StackAdmissionBinding(
            aggregate_pr_number=int(row["pr"]),
            aggregate_revision=int(row["rev"]),
            aggregate_head_sha=str(row["head"] or ""),
            repository=str(row["repository"] or ""),
            branch=str(row["branch"] or ""),
            custody_id=(
                None if row["custody_id"] is None else str(row["custody_id"])
            ),
        )

    def admit_wake(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        thread_id: str,
        generation: int,
        manifest: ManifestSnapshot,
        stack_binding: StackAdmissionBinding | None = None,
    ) -> bool:
        """Admit one delivered wake exactly once, bound to the durable row.

        Sol correction b0507ba1 packet 2: ``stack_binding`` -- the exact
        aggregate pull request, designation revision and admitted head the
        intake gate proved made a branch-mismatched candidate eligible --
        is written HERE, inside the same compare-and-swap that admits the
        wake, not held in memory until a review row is inserted. A crash
        between admission and review insertion therefore leaves the
        binding durably recorded, and every later consumer reads exactly
        it instead of re-proving the candidate into whichever designation
        happens to be open by then.

        The compare-and-swap transitions only when every immutable identity
        field of the delivered record — status, candidate, base, branch,
        issue, path and digest — matches the validated snapshot, the
        stored delivery thread and generation equal the expected current
        channel, the reviewer channel still
        matches in the same transaction, and no other candidate is
        currently admitted for the project. No mismatch can transition.

        INFRA-339: before that CAS, this same connection re-checks
        ``project_work_graph.review_readiness`` for the wake's issue --
        the ADOPT step must never admit a review the graph currently
        refuses (e.g. a prerequisite regressed, or a binding went stale,
        between delivery and this admission). When refused, this
        returns ``False`` with ZERO writes beyond the same deduplicated
        ``wake.graph_blocked`` journal event ``register_wake`` uses; the
        delivered row is left exactly as it was for a later admission
        attempt once the graph condition clears.

        Sol correction ad0a8238 packet 2 makes the stack write a genuine
        COMPARE-AND-SET rather than a blind persist. The admission UPDATE
        now additionally requires -- in its own WHERE clause, inside this
        one ``BEGIN IMMEDIATE`` transaction -- that an
        ``aggregate_pull_requests`` row for this project is still
        ``'accepting'`` with exactly the binding's pull request,
        designation revision, tracked head, repository and branch. A
        ``release``, ``redesignate`` or ``finalize`` that commits between
        ``CandidateAdmission._run_checks`` and this transaction therefore
        makes the admission LOSE: no state transition, no stack columns
        written, and a typed ``review_intake.StackDesignationChanged``
        refusal that leaves the wake delivered and RETRYABLE instead of
        durably binding an already-obsolete designation.
        """

        # INFRA-339: deferred import -- see the note above
        # ``register_wake``.
        from hermes_orchestrator.merge import custody_target_for_pull
        from hermes_orchestrator.review_intake import StackDesignationChanged

        self._project(project_key)
        # Sol correction ad0a8238 packet 2: the aggregate compare-and-set.
        # ``CandidateAdmission._run_checks`` proved this binding against a
        # designation that was live at PROOF time; the only transaction
        # that may DURABLY admit it is one in which that designation is
        # still live, accepting, and identical in every field. The
        # predicate rides the admission UPDATE's own WHERE clause, so
        # SQLite's serialization -- not the order of two independent
        # reads -- decides the winner against a concurrent ``release``,
        # ``redesignate`` or ``finalize``.
        #
        # INFRA-364: ``stack_binding`` may instead name a live
        # ``ci_repair_custody`` row (see ``StackAdmissionBinding``'s own
        # docstring) -- despite the field names,
        # ``stack_binding.aggregate_pr_number``/``aggregate_revision`` are
        # then the repair row's own ``pr_number``/``custody_revision``. A
        # repair PR can never collide with an aggregate PR number
        # (``CiRepairCustody.begin`` refuses ``CODE_CORRECTIVE_IS_
        # AGGREGATE`` when it would), so the CAS accepts EITHER table
        # holding a live, ``accepting`` row with every field of the
        # binding, never both at once.
        aggregate_cas_sql = (
            "SELECT 1 FROM aggregate_pull_requests a WHERE "
            "a.project_key = ? AND a.state = 'accepting' AND "
            "a.pr_number = ? AND a.designation_revision = ? AND "
            "a.head_sha = ? AND a.repository = ? AND a.branch = ?"
        )
        # Sol correction 558fe7f6 packet 1: when the binding carries a
        # ``custody_id`` (a repair-custody target only --
        # ``merge.binding_for_target``), the repair CAS additionally pins
        # the EXACT custody attempt, not merely its numeric revision --
        # ``ci_repair_custody.custody_revision`` restarts at 1 on every
        # fresh ``CiRepairCustody.begin``, so a revision-only compare
        # could pass against a freshly begun replacement attempt that
        # happens to share the original's revision number. A binding that
        # predates this correction (``custody_id is None``) keeps
        # byte-for-byte the prior revision-only CAS.
        repair_cas_sql = (
            "SELECT 1 FROM ci_repair_custody c WHERE "
            "c.project_key = ? AND c.state = 'accepting' AND "
            "c.pr_number = ? AND c.custody_revision = ? AND "
            "c.head_sha = ? AND c.repository = ? AND c.branch = ?"
            + (
                ""
                if stack_binding is None or stack_binding.custody_id is None
                else " AND c.custody_id = ?"
            )
        )
        aggregate_cas_parameters: tuple[Any, ...] = (
            ()
            if stack_binding is None
            else (
                project_key,
                stack_binding.aggregate_pr_number,
                stack_binding.aggregate_revision,
                stack_binding.aggregate_head_sha,
                stack_binding.repository,
                stack_binding.branch,
            )
        )
        # The repair CAS binds the EXACT SAME (project_key, pr_number,
        # revision, head_sha, repository, branch) fields, just against
        # ``ci_repair_custody.custody_revision`` instead of
        # ``aggregate_pull_requests.designation_revision`` -- plus the
        # trailing ``custody_id`` parameter its own SQL appends above,
        # when the binding carries one.
        repair_cas_parameters: tuple[Any, ...] = (
            ()
            if stack_binding is None
            else aggregate_cas_parameters
            + (
                ()
                if stack_binding.custody_id is None
                else (stack_binding.custody_id,)
            )
        )
        aggregate_cas_clause = (
            ""
            if stack_binding is None
            else f" AND (EXISTS ({aggregate_cas_sql}) OR EXISTS ({repair_cas_sql}))"
        )
        with self._database.transaction() as connection:
            readiness, auto_renewal = self._readiness_and_renewal_in(
                connection,
                project_key,
                event,
                now=self._now(),
                source="admit_wake",
            )
            if not readiness.permitted:
                self._journal_graph_blocked(
                    connection, project_key, event, readiness, auto_renewal
                )
                return False
            cursor = connection.execute(
                "UPDATE wake_deliveries SET state = 'admitted', "
                "updated_at = ?, stack_aggregate_pr_number = ?, "
                "stack_aggregate_revision = ?, stack_aggregate_head_sha = ?, "
                "stack_aggregate_custody_id = ? "
                "WHERE project_key = ? AND event_id = ? "
                "AND state = 'delivered' "
                "AND status = ? AND candidate_sha = ? AND base_sha = ? "
                "AND branch = ? AND issue_id = ? AND manifest_path = ? "
                # INFRA-411: the manifest identity in this CAS is the
                # CONTENT DIGEST alone. The stat columns are advisory --
                # a reboot renumbers st_dev, and restoring or relocating
                # the state dir renumbers st_ino and st_mtime_ns, on a
                # file whose bytes never changed; settlement-time
                # admission then refused ``admission_race`` forever with
                # no supported clearing command (1ALL-3032).
                "AND manifest_digest = ? "
                "AND thread_id = ? AND generation = ? "
                "AND EXISTS (SELECT 1 FROM reviewer_channels "
                "WHERE project_key = ? AND thread_id = ? "
                "AND generation = ? AND state = 'ready') "
                "AND NOT EXISTS (SELECT 1 FROM wake_deliveries "
                "WHERE project_key = ? AND state = 'admitted')"
                + aggregate_cas_clause,
                (
                    self._now().isoformat(),
                    (
                        None
                        if stack_binding is None
                        else stack_binding.aggregate_pr_number
                    ),
                    (
                        None
                        if stack_binding is None
                        else stack_binding.aggregate_revision
                    ),
                    (
                        None
                        if stack_binding is None
                        else stack_binding.aggregate_head_sha
                    ),
                    None if stack_binding is None else stack_binding.custody_id,
                    project_key,
                    event.event_id,
                    event.status,
                    event.candidate_sha,
                    event.base_sha,
                    manifest.manifest.branch,
                    event.issue_id,
                    event.manifest_path,
                    event.manifest_digest,
                    thread_id,
                    generation,
                    project_key,
                    thread_id,
                    generation,
                    project_key,
                    *aggregate_cas_parameters,
                    *repair_cas_parameters,
                ),
            )
            if cursor.rowcount != 1 and stack_binding is not None:
                # Packet 2 (INFRA-364: now over BOTH custody tables):
                # distinguish a LOST CAS -- the binding's aggregate or
                # repair custody row is no longer live, accepting and
                # identical in every field -- from every other reason the
                # admission CAS can miss. Nothing was written either way
                # (rowcount 0), but only this one is a RETRYABLE refusal:
                # the wake stays exactly as delivered, carries no stack
                # columns, and is admitted unchanged the moment a
                # matching designation is live again. Returning ``False``
                # here would be read as "not admissible" -- terminal for
                # this candidate identity -- and admitting it would
                # durably bind a designation that was already obsolete at
                # the authoritative admission transaction, which is
                # exactly the stranded-candidate race this correction
                # closes.
                #
                # ``custody_target_for_pull`` resolves the binding's own
                # ``(repository, pr_number)`` against BOTH tables --
                # aggregate first, then repair, exactly as every other
                # custody-target consumer does -- restricted to the
                # single ``'accepting'`` state the CAS itself requires.
                # The refusal is the same typed
                # ``StackDesignationChanged`` regardless of which table
                # (or neither) is live; the message already speaks of the
                # binding's fields generically (see
                # ``StackAdmissionBinding``'s own docstring), never
                # naming a table.
                target = custody_target_for_pull(
                    connection,
                    project_key,
                    repository=stack_binding.repository,
                    pr_number=stack_binding.aggregate_pr_number,
                    aggregate_states=("accepting",),
                    repair_states=("accepting",),
                )
                live = (
                    target is not None
                    and target.designation_revision == stack_binding.aggregate_revision
                    and str(target.row["head_sha"]) == stack_binding.aggregate_head_sha
                    and str(target.row["repository"]) == stack_binding.repository
                    and str(target.row["branch"]) == stack_binding.branch
                    and (
                        # Sol correction 558fe7f6 packet 1: a binding
                        # carrying a ``custody_id`` additionally requires
                        # the resolved target to be that EXACT repair
                        # custody attempt, never merely a live row that
                        # happens to share the pull request number and
                        # revision -- see ``repair_cas_sql`` above for the
                        # identical narrowing on the CAS itself.
                        stack_binding.custody_id is None
                        or (
                            target.kind == "repair"
                            and str(target.row.get("custody_id"))
                            == stack_binding.custody_id
                        )
                    )
                )
                if not live:
                    raise StackDesignationChanged(
                        "the aggregate designation that authorized this "
                        "candidate (pull request "
                        f"#{stack_binding.aggregate_pr_number}, designation "
                        f"revision {stack_binding.aggregate_revision}, head "
                        f"{stack_binding.aggregate_head_sha}) is no longer "
                        "live and accepting at the admission transaction; "
                        "nothing was admitted and the wake remains "
                        "retryable"
                    )
        return cursor.rowcount == 1

    def release_delivered_wake(
        self, project_key: str, event_id: str, *, outcome: str
    ) -> bool:
        """Settle a delivered wake whose candidate was not admitted.

        ``deferred`` marks the wake as consumed by a full merge window: its
        event-bound reconciliation is spent, so the same candidate must be
        re-emitted as a new event, which :meth:`register_wake` adopts onto
        this row. ``rejected`` is terminal for this candidate identity — a
        corrected candidate arrives as a new SHA and a new event.
        """

        if outcome not in ("deferred", "rejected"):
            raise ValueError(f"unknown wake release outcome {outcome!r}")
        self._project(project_key)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE wake_deliveries SET state = ?, claim_token = NULL, "
                "claim_expires_at = NULL, updated_at = ? "
                "WHERE project_key = ? AND event_id = ? "
                "AND state = 'delivered'",
                (outcome, stamp, project_key, event_id),
            )
        return cursor.rowcount == 1

    def reject_pending_wake_in(
        self,
        connection: Any,
        project_key: str,
        event_id: str,
        *,
        candidate_sha: str,
    ) -> bool:
        """Terminally reject a wake that is STILL QUEUED (``pending``).

        INFRA-444: a corrections_required finding from advance review
        (``MergerTurnService.advance_review``) never held the reviewer
        slot -- this row was never ``claimed``/``delivered``/``admitted``
        -- so it is the one wake-terminal transition that CASes straight
        from ``pending``, never through ``admit_wake``'s
        one-admitted-candidate-per-project compare-and-set at all
        (unlike every other terminal write in this module). Bound to the
        exact ``candidate_sha`` the caller already proved against this
        row's own frozen manifest, so a competing resubmission (which
        would carry a different sha, or would already have moved the row
        out of ``pending`` to be claimed) loses this CAS and the caller
        rolls its whole transaction back rather than rejecting the wrong
        candidate. Runs on the CALLER's own connection, inside the same
        transaction that writes the review row and delivers the
        correction, so the wake's terminal state never disagrees with
        the correction it names. Mirrors ``candidate_withdrawal.
        _terminalize_wake``'s CAS shape, without that command's stricter
        never-dispatched (``attempts = 0``, fully unbound) precondition
        -- an advance-reviewed candidate may have been requeued by an
        ordinary retry (a held/graph-blocked pass) and is still exactly
        this candidate, still exactly this queued row.
        """

        self._project(project_key)
        cursor = connection.execute(
            "UPDATE wake_deliveries SET state = 'rejected', "
            "claim_token = NULL, claim_expires_at = NULL, updated_at = ? "
            "WHERE project_key = ? AND event_id = ? AND candidate_sha = ? "
            "AND state = 'pending'",
            (self._now().isoformat(), project_key, event_id, candidate_sha),
        )
        return cursor.rowcount == 1

    def complete_admitted_wake_in(
        self, connection: Any, project_key: str, event_id: str
    ) -> bool:
        """Release the single admitted slot on the CALLER's own connection.

        INFRA-222 reopen (Sol correction): mirrors
        ``complete_admitted_wake`` exactly, but runs on a connection the
        caller already holds inside its own transaction --
        ``MergerTurnService``'s atomic REWORK_REQUIRED settlement -- so
        this terminal wake write commits atomically with the review,
        correction, lease, and ``submitted_verdicts`` writes it settles
        alongside, instead of in its own separately-committed
        transaction.
        """

        self._project(project_key)
        cursor = connection.execute(
            "UPDATE wake_deliveries SET state = 'completed', "
            "updated_at = ? WHERE project_key = ? AND event_id = ? "
            "AND state = 'admitted'",
            (self._now().isoformat(), project_key, event_id),
        )
        return cursor.rowcount == 1

    def complete_admitted_wake(self, project_key: str, event_id: str) -> bool:
        """Release the single admitted slot once its review turn finished."""

        with self._database.transaction() as connection:
            return self.complete_admitted_wake_in(connection, project_key, event_id)

    def complete_delivered_wake_in(
        self, connection: Any, project_key: str, event_id: str
    ) -> bool:
        """Release the reviewer slot for a wake settled without a PR.

        INFRA-347: ``complete_admitted_wake_in`` only accepts a wake
        already ``admitted`` -- the ordinary guarded path always
        advances a delivered wake to ``admitted`` before its review
        settles. An externally integrated candidate is reconciled from
        durable, independently verified proof (the candidate was
        reviewed and a real commit with the identical tree landed on
        the project's own configured integration branch) with no PR
        and so no exact-head admission ever ran -- its wake can still
        be sitting in ``delivered``. This CASes EITHER durable
        pre-terminal state -- ``delivered`` or ``admitted`` -- straight
        to ``completed``, on the caller's own open connection, so it
        commits atomically with the review row, event, and terminal
        receipt :meth:`~hermes_orchestrator.reviews.ReviewService.
        reconcile_external_integration` writes alongside it. Freeing
        this row (out of the states :func:`_reviewer_is_held` treats as
        holding the reviewer) is exactly what lets
        :meth:`next_releasable_candidate` hand the reviewer to the next
        queued candidate. A row already ``completed`` (a replay of an
        already-settled reconciliation) or anywhere else entirely
        (``pending``, ``claimed``, ``deferred``, ``rejected``) is left
        untouched and this returns ``False`` -- the caller decides
        whether that is a genuine refusal or an idempotent no-op.
        """

        self._project(project_key)
        cursor = connection.execute(
            "UPDATE wake_deliveries SET state = 'completed', "
            "updated_at = ? WHERE project_key = ? AND event_id = ? "
            "AND state IN ('delivered', 'admitted')",
            (self._now().isoformat(), project_key, event_id),
        )
        return cursor.rowcount == 1

    def next_releasable_candidate(
        self, project_key: str, *, skip_event_ids: tuple[str, ...] = ()
    ) -> WakeEvent | None:
        """The most urgent queued candidate, only while the reviewer is
        free: highest ``admitted_issues.priority`` first, then oldest.

        INFRA-442: release is daemon-owned and one candidate at a time
        (INFRA-221), so strict first-in-first-out meant a priority-1 fix
        that unblocks the system waited behind a day of priority-2
        feature lanes with no way for anyone to reorder it. The already
        admitted priority (set by ``queue-add --priority``; 1 is most
        urgent) is now the first order key, age the second, so equal
        priorities keep today's order exactly. A wake whose issue has no
        ``admitted_issues`` row has no priority and sorts last, but is
        still released once nothing admitted is ahead of it.

        INFRA-404: ``skip_event_ids`` names wakes this same release pass
        already tried and found waiting for the one open pull-request
        slot; the first pending wake NOT among them, in the order above,
        is returned, so the pass can walk on to the candidate that owns
        the open pull request. It changes nothing durable -- a skipped
        wake keeps its row and its place in the queue.

        INFRA-221: the read half of the one-candidate-at-a-time gate.
        ``None`` while any candidate still holds the primary Sol Merger
        (see :func:`_reviewer_is_held`) -- a candidate whose verdict is
        not durably settled keeps its slot, so an ambiguous or failed
        settlement releases nothing and the same candidate stays current.
        Otherwise the most urgent durably ``pending`` wake for the
        project is returned so the caller can wake it through the
        ordinary delivery path; delivery's own claim compare-and-swap keeps that release
        exactly-once.
        """

        self._project(project_key)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            # Sol correction 370eb20c: an abandoned claim is invalidated
            # and requeued here, in the same transaction that decides
            # whether the reviewer is free, so its token is already dead
            # before this release can hand the reviewer to anyone else.
            # The requeued candidate rejoins the queue in its original
            # order, so an expired claim still never wedges the queue.
            _requeue_expired_claims(connection, project_key, stamp=stamp)
            if _reviewer_is_held(
                connection, project_key, except_event_id="", stamp=stamp
            ):
                return None
            # INFRA-393: a seat wake dispatched to the current seat but
            # not yet admitted occupies it while ``pending``
            # (:func:`_seat_dispatch_holder`). It is returned ITSELF --
            # its own redelivery is what commits its admission -- and
            # nothing queued around it is offered until it is admitted
            # and settled. ``None`` for every Codex-routed project,
            # which then selects the next pending wake in release
            # order exactly as before. INFRA-404: a seat holder this pass already tried
            # ends the walk -- nothing is ever offered around it.
            seat_holder = _seat_dispatch_holder(connection, project_key)
            if seat_holder is not None and seat_holder in skip_event_ids:
                row = None
            elif seat_holder is not None:
                row = connection.execute(
                    "SELECT status, issue_id, candidate_sha, base_sha, "
                    "manifest_path, event_id, manifest_digest "
                    "FROM wake_deliveries WHERE project_key = ? "
                    "AND event_id = ? AND state = 'pending'",
                    (project_key, seat_holder),
                ).fetchone()
            else:
                # INFRA-442: priority first, then age --
                # ``transport_state.next_pending_wake_id``, the ONE
                # definition of release order, shared with the
                # identity-ambiguity fence above, ``review_holds``'
                # ``prerequisite_not_next`` guard and
                # ``terminal_turn_reconcile``'s takeover. The row is
                # then read by that identity on THIS transaction, so
                # the wake selected and the wake returned are the same
                # row.
                head_event_id = next_pending_wake_id(
                    connection, project_key, skip_event_ids=skip_event_ids
                )
                row = (
                    None
                    if head_event_id is None
                    else connection.execute(
                        "SELECT status, issue_id, candidate_sha, base_sha, "
                        "manifest_path, event_id, manifest_digest "
                        "FROM wake_deliveries WHERE project_key = ? "
                        "AND event_id = ? AND state = 'pending'",
                        (project_key, head_event_id),
                    ).fetchone()
                )
        if row is None:
            return None
        return WakeEvent(
            status=str(row["status"]),
            issue_id=str(row["issue_id"]),
            candidate_sha=str(row["candidate_sha"]),
            base_sha=str(row["base_sha"]),
            manifest_path=str(row["manifest_path"]),
            event_id=str(row["event_id"]),
            manifest_digest=str(row["manifest_digest"]),
        )

    def releasable_exact_candidate(
        self, project_key: str, event_id: str
    ) -> WakeEvent | None:
        """EXACTLY ``event_id``'s pending, unbound wake, only while the
        reviewer is free -- never the next pending wake.

        INFRA-297 (root audit gap 1): a targeted retry of a re-attested
        wake B must be able to deliver B while an OLDER pending wake A
        for the same issue stays exactly as it is (zero owner/delivery
        effects on A). This runs the same one-candidate-at-a-time gate
        as :meth:`next_releasable_candidate` in the same transaction
        (abandoned claims requeued first; ``None`` while any candidate
        holds the reviewer) but selects by ``event_id`` rather than by
        queue order. ``None`` also when that row is no longer
        ``'pending'`` or is already bound to a thread/generation.
        Delivery's own claim compare-and-swap keeps the release
        exactly-once, as for any other candidate.
        """

        self._project(project_key)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            _requeue_expired_claims(connection, project_key, stamp=stamp)
            if _reviewer_is_held(
                connection, project_key, except_event_id="", stamp=stamp
            ):
                return None
            # INFRA-380 correction 9f9842ef packet 2: a targeted retry
            # may never bypass an OLDER head whose durable admission
            # outcome is identity-ambiguous (``register_wake`` would
            # refuse the claim anyway; this keeps the read half honest).
            if (
                _ambiguous_predecessor(
                    connection, project_key, except_event_id=event_id
                )
                is not None
            ):
                return None
            # INFRA-393: nor past a wake whose live seat dispatch still
            # occupies the current seat -- unless it IS that wake.
            seat_holder = _seat_dispatch_holder(connection, project_key)
            if seat_holder is not None and seat_holder != event_id:
                return None
            row = connection.execute(
                "SELECT status, issue_id, candidate_sha, base_sha, "
                "manifest_path, event_id, manifest_digest FROM wake_deliveries "
                "WHERE project_key = ? AND event_id = ? AND state = 'pending' "
                "AND thread_id IS NULL AND generation IS NULL",
                (project_key, event_id),
            ).fetchone()
        if row is None:
            return None
        return WakeEvent(
            status=str(row["status"]),
            issue_id=str(row["issue_id"]),
            candidate_sha=str(row["candidate_sha"]),
            base_sha=str(row["base_sha"]),
            manifest_path=str(row["manifest_path"]),
            event_id=str(row["event_id"]),
            manifest_digest=str(row["manifest_digest"]),
        )

    def pending_wake_owning_head(
        self, project_key: str, branch: str, candidate_sha: str
    ) -> str | None:
        """INFRA-447: the event id of the one ``pending`` wake whose
        ``(branch, candidate_sha)`` IS the head identity
        ``(branch, candidate_sha)`` of an open pull request -- the
        candidate that OWNS it -- or ``None``.

        The sha is half the key, not decoration. A branch NAME owns
        nothing: branches are force-pushed and reused, so the pending
        wake sitting on a ref is routinely a different candidate from
        the one the open pull request has at its head, and delivering
        THAT wake makes publication answer
        ``pull_request_head_mismatch`` -- which is not "slot occupied",
        so it ends the release pass and makes
        :meth:`MergerTurnService.publication_still_waits` claim nothing
        is waiting while the slot is still held. Only the wake whose
        candidate is this exact head owns this pull request.

        ``None`` when no pending wake is at that head (a pull request
        opened by hand, a branch force-pushed past every registered
        candidate, a fork) and when more than one is. That last count is
        mostly, but not wholly, enforced: ``UNIQUE (project_key, status,
        candidate_sha)`` means two rows at one head need two different
        ``status`` kinds, and no index covers ``(project_key, branch,
        candidate_sha)`` -- so the residual shape is counted here rather
        than assumed, and a read that refuses to choose can never choose
        wrong. Either way the caller falls back to INFRA-404's bounded
        walk, which is why this read needs no order of its own --
        release ORDER is INFRA-442's.

        A plain read: no claim, no gate, no writes. The caller re-reads
        the wake through :meth:`releasable_exact_candidate`, which
        applies the full one-candidate-at-a-time gate before anything is
        delivered.
        """

        self._project(project_key)
        rows = self._database.execute(
            "SELECT event_id FROM wake_deliveries "
            "WHERE project_key = ? AND branch = ? AND candidate_sha = ? "
            "AND state = 'pending' LIMIT 2",
            (project_key, branch, candidate_sha),
        ).fetchall()
        if len(rows) != 1:
            return None
        return str(rows[0]["event_id"])

    def pending_heartbeat_wakes(
        self, project_key: str, *, manifest_root: Path
    ) -> list[WakeEvent]:
        """List undelivered wakes whose immutable manifests still validate.

        The heartbeat fallback boundary: it reads only the durable reviewer
        channel and wake records, returns nothing while direct delivery is
        healthy or the channel is unusable, and re-reads every referenced
        manifest inside the configured state root, dropping any wake whose
        manifest is missing, mutable, out of root, or no longer matches the
        stored immutable payload. It can therefore never wake the Merger on
        an empty, advisory, or replaced candidate.
        """

        channel = self.read_channel(project_key)
        if (
            channel is None
            or channel.state != "ready"
            or not channel.heartbeat_enabled
        ):
            return []
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            # INFRA-221: the fallback is a delivery path too, so it obeys
            # the same one-candidate-at-a-time gate -- while a candidate
            # holds the reviewer with an unsettled verdict, the queued
            # wakes behind it are not eligible to be woken. Sol correction
            # 370eb20c: it is a release path too, so it invalidates lapsed
            # claims first -- which is also how an abandoned delivery
            # becomes eligible for the fallback at all.
            _requeue_expired_claims(connection, project_key, stamp=stamp)
            if _reviewer_is_held(
                connection, project_key, except_event_id="", stamp=stamp
            ):
                return []
            rows = connection.execute(
                "SELECT status, issue_id, candidate_sha, base_sha, "
                "manifest_path, manifest_digest, event_id "
                "FROM wake_deliveries "
                "WHERE project_key = ? AND state = 'pending' "
                "ORDER BY created_at",
                (project_key,),
            ).fetchall()
            # INFRA-393: while a live seat dispatch occupies the current
            # seat, only that wake is eligible to be woken again.
            seat_holder = _seat_dispatch_holder(connection, project_key)
            if seat_holder is not None:
                rows = [row for row in rows if str(row["event_id"]) == seat_holder]
        wakes: list[WakeEvent] = []
        for row in rows:
            try:
                snapshot = read_manifest_snapshot(
                    Path(str(row["manifest_path"])),
                    root=manifest_root,
                    expected_digest=str(row["manifest_digest"]),
                )
            except ManifestError:
                continue
            manifest = snapshot.manifest
            if (
                manifest.event_id != str(row["event_id"])
                or manifest.status != str(row["status"])
                or manifest.candidate_sha != str(row["candidate_sha"])
                or manifest.base_sha != str(row["base_sha"])
                or str(row["issue_id"]) not in manifest.linear_issues
            ):
                continue
            wakes.append(
                WakeEvent(
                    status=str(row["status"]),
                    issue_id=str(row["issue_id"]),
                    candidate_sha=str(row["candidate_sha"]),
                    base_sha=str(row["base_sha"]),
                    manifest_path=str(row["manifest_path"]),
                    event_id=str(row["event_id"]),
                    manifest_digest=str(row["manifest_digest"]),
                )
            )
        return wakes

    async def verify_chatgpt_auth(self) -> CodexAuthHealth:
        """Check merge-gate auth without persisting account identity."""

        result = await self._rpc.request(
            "account/read", {"refreshToken": False}, self._timeout
        )
        account = result.get("account")
        if not isinstance(account, dict):
            account = {}
        if account.get("type") == MERGER_ACCOUNT_TYPE:
            return CodexAuthHealth(eligible=True, reason="eligible")
        return CodexAuthHealth(eligible=False, reason="chatgpt_auth_required")

    async def read_rate_limits(self) -> CodexRateLimits:
        """Read the ChatGPT rate-limit snapshot for the Merger account."""

        result = await self._rpc.request(
            "account/rateLimits/read", None, self._timeout
        )
        return parse_rate_limits(result)

    async def interrupt(self, project_key: str, turn_id: str) -> None:
        """Interrupt one exact turn on the project's persisted thread."""

        channel = self.read_channel(project_key)
        if channel is None or channel.state != "ready":
            raise ValueError(
                f"no usable merger thread for project {project_key}"
            )
        await self._rpc.request(
            "turn/interrupt",
            {"threadId": channel.thread_id, "turnId": turn_id},
            self._timeout,
        )

    async def _resume_current(self, project_key: str) -> MergerThread:
        for _ in range(2):
            channel = self.read_channel(project_key)
            if channel is None or channel.state != "ready":
                raise MergerThreadUncertain(
                    f"reviewer channel for {project_key} is not ready and "
                    "requires operator reconciliation"
                )
            # INFRA-187/INFRA-215: validate BEFORE any RPC. A channel
            # proven under a different model/provider fails closed here --
            # no thread/read, no thread/resume, and the row is never
            # touched. A NULL model/provider is a legacy pre-migration
            # channel, unproven but not yet mismatched; it is reconciled
            # below once the authenticated resume succeeds. The expected
            # identity is the package bound to this EXACT (thread_id,
            # generation) when one exists -- so a config change after
            # binding never alters an active channel -- else today's
            # currently configured identity.
            if channel.model is not None or channel.provider is not None:
                expected_model, expected_provider = (
                    self._expected_identity_for_channel(
                        project_key, channel.thread_id, channel.generation
                    )
                )
                if (
                    channel.model != expected_model
                    or channel.provider != expected_provider
                ):
                    raise MergerModelMismatch(
                        f"reviewer channel for {project_key} is proven "
                        f"under model={channel.model!r} "
                        f"provider={channel.provider!r}, expected "
                        f"{expected_model!r}/{expected_provider!r}"
                    )
            thread_id = channel.thread_id
            try:
                snapshot = await self._load_persisted_thread(
                    project_key, thread_id
                )
                if snapshot.status == "notLoaded":
                    # INFRA-187: never report a channel ready off a
                    # thread that never actually loaded -- that is what
                    # let thread/goal/set fail with a swallowed -32600
                    # ("thread not found") while the channel stayed
                    # "ready" with a stale goal. Fail loudly instead so
                    # the caller marks the channel uncertain below.
                    raise CodexRequestFailed(
                        "thread/goal/set",
                        -32600,
                        "thread is not loaded; role restore refused",
                    )
            except CodexRequestFailed as error:
                self._mark_uncertain(
                    project_key,
                    thread_id=thread_id,
                    generation=channel.generation,
                )
                raise MergerThreadUncertain(
                    f"merger thread for {project_key} could not be read "
                    "and requires operator reconciliation"
                ) from error
            if not self._channel_is_current(project_key, channel):
                continue
            # A durable model/provider match is necessary but not sufficient:
            # prove that the task currently loaded by the App Server still
            # carries that exact identity before setting its goal or returning
            # it as usable.  This also provides the real proof used to migrate
            # legacy NULL identity rows.
            await self._prove_adopted_identity(
                project_key,
                thread_id,
                channel.generation,
                snapshot,
            )
            if not self._channel_is_current(project_key, channel):
                continue
            await self._set_goal(project_key, thread_id, channel.generation)
            if self._channel_is_current(project_key, channel):
                if channel.model is None or channel.provider is None:
                    # Explicit reconciliation proof (INFRA-187): the
                    # authenticated thread/resume-or-read above succeeded
                    # against this session's Sol configuration, so the
                    # legacy channel's identity is now provably Sol.
                    self._reconcile_legacy_model(project_key, channel)
                return MergerThread(
                    project_key=project_key, thread_id=thread_id
                )
        raise StaleChannelError(
            f"reviewer channel for {project_key} was replaced while resuming"
        )

    def _reconcile_legacy_model(
        self, project_key: str, channel: ReviewerChannel
    ) -> None:
        """Persist the Sol reconciliation proof for a legacy NULL channel.

        Bound to the exact thread/generation just verified as current, so
        a concurrent replacement between the check and this write cannot
        stamp the wrong row. INFRA-215: the reconciled identity is the
        package bound to this exact seat generation when one exists,
        else today's currently configured identity -- the same
        resolution :meth:`_resume_current`'s own check already used to
        get here without raising.
        """

        model, provider = self._expected_identity_for_channel(
            project_key, channel.thread_id, channel.generation
        )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE reviewer_channels SET model = ?, provider = ?, "
                "model_verified_at = ?, updated_at = ? "
                "WHERE project_key = ? AND thread_id = ? AND generation = ? "
                "AND state = 'ready' AND model IS NULL AND provider IS NULL",
                (
                    model,
                    provider,
                    stamp,
                    stamp,
                    project_key,
                    channel.thread_id,
                    channel.generation,
                ),
            )

    async def _resume_thread_rpc(self, thread_id: str) -> None:
        await self._rpc.request(
            "thread/resume",
            {
                "threadId": thread_id,
                "sandbox": SANDBOX_MODE,
                "config": session_guard_config(),
            },
            self._timeout,
        )

    async def _load_persisted_thread(
        self, project_key: str, thread_id: str
    ) -> _ThreadSnapshot:
        """Verify the persisted thread by reading it; load only if needed.

        A readable persisted thread is authoritative: ``thread/read`` is the
        only required call and its full :class:`_ThreadSnapshot` (status
        AND persisted model/provider -- INFRA-303 Sol correction 32d4c11f,
        C11) is returned. Only a ``notLoaded`` thread is asked to load via
        ``thread/resume``; the resume always re-applies the bounded
        writable workspace mode and the session-scoped Ponytail guard
        binding, which is the recoverable configuration path for a task
        started under a stale mode — no wake, no duplicate intake.

        A resume rejected because the session is archived (live-observed,
        codex-cli 0.153.3: ``-32600``, "session ... is archived. Run
        `codex unarchive ...`") is recovered exactly once by issuing
        ``thread/unarchive`` and retrying the identical ``thread/resume``
        call; the thread's name and Pinned-section placement are then
        reasserted so the recovered task stays visible and labeled, since
        an archived thread can lose both. Never fall back to
        ``thread/start`` here — the existing readable persisted task is
        the one and only Sol task and is never replaced. If the unarchive
        or the retried resume fails, that :class:`CodexRequestFailed`
        propagates so the caller marks the channel uncertain.

        Any OTHER resume rejection keeps today's behavior: the thread is
        re-read and stays usable when the read reports it loaded, logging
        one stderr line with the rejection so the next unknown
        incompatibility is diagnosable. Only an unreadable thread
        propagates :class:`CodexRequestFailed` from this method.
        """

        snapshot = await self._read_thread(thread_id)
        if snapshot.status != "notLoaded":
            return snapshot
        try:
            await self._resume_thread_rpc(thread_id)
        except CodexRequestFailed as error:
            if not _is_archived_thread_error(error):
                print(
                    f"merger channel {project_key}: thread/resume rejected "
                    f"for {thread_id}: {error}",
                    file=sys.stderr,
                )
                return await self._read_thread(thread_id)
            await self._rpc.request(
                "thread/unarchive", {"threadId": thread_id}, self._timeout
            )
            await self._resume_thread_rpc(thread_id)
            recovered = await self._read_thread(thread_id)
            await self._restore_visibility(project_key, thread_id)
            print(
                f"merger channel {project_key}: unarchived persisted "
                f"thread {thread_id}",
                file=sys.stderr,
            )
            return recovered
        return await self._read_thread(thread_id)

    async def _read_thread(self, thread_id: str) -> _ThreadSnapshot:
        """Read one thread and return its :class:`_ThreadSnapshot`.

        Raises :class:`CodexRequestFailed` when the thread is unreadable.
        A newly created task reports ``notLoaded`` in a fresh App Server
        process; a ``codex queue`` wake delivered to such a task is held by
        Codex and consumed once the task is opened, so no re-delivery,
        polling, or advisory wake is ever issued for it.
        """

        result = await self._rpc.request(
            "thread/read", {"threadId": thread_id}, self._timeout
        )
        thread = result.get("thread")
        if not isinstance(thread, dict):
            return _ThreadSnapshot(status=None, model=None, provider=None)
        status_obj = thread.get("status")
        status = (
            str(status_obj["type"])
            if isinstance(status_obj, dict)
            and isinstance(status_obj.get("type"), str)
            else None
        )
        model = thread.get("model")
        provider = thread.get("modelProvider")
        return _ThreadSnapshot(
            status=status,
            model=model if isinstance(model, str) else None,
            provider=provider if isinstance(provider, str) else None,
        )

    async def thread_status(self, thread_id: str) -> str | None:
        """Read one thread and return its runtime status type, if reported.

        Raises :class:`CodexRequestFailed` when the thread is unreadable.
        Thin wrapper over :meth:`_read_thread` for callers that only need
        readability/status, never identity (INFRA-303 Sol correction
        32d4c11f, C11).
        """

        return (await self._read_thread(thread_id)).status

    def _channel_is_current(
        self, project_key: str, channel: ReviewerChannel
    ) -> bool:
        current = self.read_channel(project_key)
        return (
            current is not None
            and current.state == "ready"
            and current.thread_id == channel.thread_id
            and current.generation == channel.generation
        )

    async def discover_existing_sol_tasks(
        self, project_key: str
    ) -> tuple[ExistingSolTask, ...]:
        """Every Codex thread whose visible name denotes ``project_key``
        under either :data:`SOL_TASK_NAME_PREFIXES` prefix, live or
        archived (INFRA-303).

        Two independent, bounded, cursor-paginated ``thread/list``
        sweeps -- one for non-archived threads, one for archived ones,
        since the provider's own ``archived`` filter can only select
        one or the other, never both at once. A page that fails to
        parse (no ``data`` list, or an entry with no usable ``id``) or
        pagination that does not terminate within the bounded page cap
        fails closed with :class:`MergerThreadUncertain` rather than
        ever returning a silently incomplete result.
        """

        self._project(project_key)
        tasks: list[ExistingSolTask] = []
        for archived in (False, True):
            cursor: str | None = None
            for _ in range(_THREAD_LIST_PAGE_CAP):
                params: dict[str, Any] = {
                    "archived": archived,
                    "limit": _THREAD_LIST_PAGE_LIMIT,
                }
                if cursor is not None:
                    params["cursor"] = cursor
                try:
                    result = await self._rpc.request(
                        "thread/list", params, self._timeout
                    )
                except CodexRequestFailed as error:
                    raise MergerThreadUncertain(
                        f"thread/list failed while discovering existing "
                        f"Sol tasks for {project_key}"
                    ) from error
                data = result.get("data")
                if not isinstance(data, list):
                    raise MergerThreadUncertain(
                        "thread/list returned a malformed page while "
                        f"discovering existing Sol tasks for {project_key}"
                    )
                for entry in data:
                    thread_id = (
                        entry.get("id") if isinstance(entry, dict) else None
                    )
                    if not isinstance(thread_id, str) or not thread_id:
                        raise MergerThreadUncertain(
                            "thread/list returned a malformed thread entry "
                            f"while discovering existing Sol tasks for "
                            f"{project_key}"
                        )
                    name = entry.get("name")
                    if not isinstance(name, str):
                        continue
                    if sol_task_project(name) != project_key:
                        continue
                    created_at = entry.get("createdAt")
                    updated_at = entry.get("updatedAt")
                    tasks.append(
                        ExistingSolTask(
                            thread_id=thread_id,
                            name=name,
                            archived=archived,
                            created_at=(
                                str(created_at)
                                if isinstance(created_at, int)
                                else None
                            ),
                            updated_at=(
                                str(updated_at)
                                if isinstance(updated_at, int)
                                else None
                            ),
                        )
                    )
                next_cursor = result.get("nextCursor")
                if next_cursor is None:
                    break
                cursor = str(next_cursor)
            else:
                raise MergerThreadUncertain(
                    "thread/list pagination did not terminate while "
                    f"discovering existing Sol tasks for {project_key}"
                )
        return tuple(tasks)

    async def adopt_existing_task(
        self, project_key: str, thread_id: str
    ) -> MergerThread:
        """Adopt an already-existing, authoritative Codex thread as this
        project's reviewer channel, instead of ever minting a
        replacement (INFRA-303). Also the transition a later owner-
        scoped reconcile CLI uses directly.

        Reserves the durable row exactly like :meth:`_create`'s own
        compare-and-swap insert -- an ``IntegrityError`` is handled
        identically (a concurrent caller's ``ready``/``configuring`` row
        is resumed/finished; any other state fails closed) -- but
        seeded with the GIVEN ``thread_id`` at ``state='configuring'``,
        ``replacement_reason='adopted_existing_task'``, and a NULL
        ``prior_thread_id``: this is not a replacement of a prior
        channel, it is the first durable record of a task that already
        existed. Readability is proven BEFORE configuration proceeds,
        exactly like :meth:`_load_persisted_thread` (including its
        archived -> ``thread/unarchive`` recovery); a proven-unreadable
        candidate releases its reservation rather than leaving a stuck
        row. On success this runs the exact same
        :meth:`_finish_configuration` a brand-new thread gets --
        package binding at generation 1, goal, canonical name and
        Pinned placement, first-ready contract delivery -- and journals
        one ``reviewer_channel.adopted`` event naming every candidate
        :meth:`discover_existing_sol_tasks` still finds for this
        project at adoption time.
        """

        project = self._project(project_key)
        stamp = self._now().isoformat()
        try:
            with self._database.transaction() as connection:
                # INFRA-303 Sol correction 13d6e8dd (C04): the SAME
                # atomic target-ownership exclusion the reconciliation
                # claim already applies (Sol correction 0bbc3600, C06)
                # must also gate startup/direct adoption's own
                # reservation -- otherwise a retirement or an open
                # reconciliation already claiming this exact thread as
                # its target/current identity could be raced by a fresh
                # adoption reserving (and later publishing) the very
                # thread retirement replay is about to archive.
                if self._reserved_for_retirement_or_reconcile(
                    connection, project_key, thread_id
                ):
                    raise MergerThreadUncertain(
                        f"existing Sol task {thread_id} for {project_key} "
                        "is reserved for retirement or claimed by an "
                        "in-progress reconciliation and cannot be adopted"
                    )
                self._refuse_fenced_thread(connection, thread_id)
                connection.execute(
                    "INSERT INTO reviewer_channels("
                    "project_key, thread_id, generation, state, "
                    "integration_branch, prior_thread_id, "
                    "replacement_reason, created_at, updated_at"
                    ") VALUES (?, ?, 0, 'configuring', ?, NULL, "
                    "'adopted_existing_task', ?, ?)",
                    (
                        project_key,
                        thread_id,
                        project.integration_branch,
                        stamp,
                        stamp,
                    ),
                )
        except sqlite3.IntegrityError:
            current = self.read_channel(project_key)
            if current is not None and current.state == "ready":
                return await self._resume_current(project_key)
            if (
                current is not None
                and current.state == "configuring"
                and current.replacement_reason == "adopted_existing_task"
                and current.prior_thread_id is None
            ):
                # INFRA-303 Sol correction 0bbc3600 (C05): a concurrent
                # caller landing on this exact reservation must resume
                # through the same real identity proof a non-racing
                # caller runs below -- never straight to
                # _finish_configuration, which would fabricate the
                # "verified" identity rather than ever reading it.
                return await self._resume_adopted_configuring(
                    project_key, current.thread_id
                )
            raise MergerThreadUncertain(
                f"reviewer channel for {project_key} is being created by "
                "another caller and requires operator reconciliation if it "
                "stays reserved"
            ) from None
        try:
            snapshot = await self._load_persisted_thread(project_key, thread_id)
            # INFRA-303 Sol correction 32d4c11f (C11): prove the ACTUAL
            # persisted identity of this candidate before it is ever
            # published as ready -- readability alone (the check above)
            # only proves the thread answers, never that it is running
            # under the expected Sol model/provider.
            model, provider = await self._prove_adopted_identity(
                project_key, thread_id, 1, snapshot
            )
        except (CodexRequestFailed, MergerModelMismatch) as error:
            with self._database.transaction() as connection:
                connection.execute(
                    "DELETE FROM reviewer_channels "
                    "WHERE project_key = ? AND state = 'configuring' "
                    "AND thread_id = ? AND replacement_reason = "
                    "'adopted_existing_task'",
                    (project_key, thread_id),
                )
            if isinstance(error, MergerModelMismatch):
                raise
            raise MergerThreadUncertain(
                f"existing Sol task {thread_id} for {project_key} could "
                "not be read and requires operator reconciliation"
            ) from error
        candidates = await self.discover_existing_sol_tasks(project_key)
        result = await self._finish_configuration(
            project_key,
            thread_id,
            model=model,
            provider=provider,
            reservation_guard=True,
        )
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="reviewer_channel.adopted",
                    aggregate_type="reviewer_channel",
                    aggregate_id=thread_id,
                    payload={
                        "project_key": project_key,
                        "thread_id": thread_id,
                        "name": canonical_sol_task_name(project_key),
                        "candidates_considered": [
                            {
                                "thread_id": candidate.thread_id,
                                "name": candidate.name,
                                "archived": candidate.archived,
                            }
                            for candidate in candidates
                        ],
                    },
                    correlation_id=thread_id,
                    actor=minted_actor("reviewer"),
                ),
            )
        return result

    async def _create(
        self, project_key: str, project: ProjectConfig
    ) -> MergerThread:
        stamp = self._now().isoformat()
        try:
            with self._database.transaction() as connection:
                connection.execute(
                    "INSERT INTO reviewer_channels("
                    "project_key, thread_id, generation, state, "
                    "integration_branch, created_at, updated_at"
                    ") VALUES (?, '', 0, 'creating', ?, ?, ?)",
                    (project_key, project.integration_branch, stamp, stamp),
                )
        except sqlite3.IntegrityError:
            current = self.read_channel(project_key)
            if current is not None and current.state == "ready":
                return await self._resume_current(project_key)
            if current is not None and current.state == "configuring":
                return await self.ensure_thread(project_key)
            raise MergerThreadUncertain(
                f"reviewer channel for {project_key} is being created by "
                "another caller and requires operator reconciliation if it "
                "stays reserved"
            ) from None
        # INFRA-215: re-validated here (per project, at this exact first
        # use) rather than trusted from construction time, so a binding
        # that became unsupported since construction is still caught
        # before this RPC.
        model, _provider = self._configured_identity(project_key)
        # INFRA-215 Slice A (hardening per independent review of
        # d5d44af): the live experiment/variant cohort is resolved and
        # FROZEN here -- together with the model identity above, and
        # strictly BEFORE the ``thread/start`` provider launch below --
        # never re-resolved at readiness/ack time. A concurrent
        # attribution change after this point can never be stamped onto
        # this launch's eventual receipt.
        frozen_cohort = self._resolved_cohort(project_key)
        try:
            started = await self._rpc.request(
                "thread/start",
                {
                    "model": model,
                    "cwd": str(project.repo_path),
                    "approvalPolicy": "never",
                    "sandbox": SANDBOX_MODE,
                    "serviceName": _SERVICE_NAME,
                    "config": session_guard_config(),
                },
                self._timeout,
            )
        except CodexRequestFailed:
            # The server definitively rejected the request, so no remote
            # thread exists and the empty reservation is safe to release.
            with self._database.transaction() as connection:
                connection.execute(
                    "DELETE FROM reviewer_channels "
                    "WHERE project_key = ? AND state = 'creating' "
                    "AND thread_id = ''",
                    (project_key,),
                )
            raise
        except BaseException:
            # Timeouts, disconnects, cancellation, and other transport or
            # process outcomes are ambiguous: the server may have created a
            # thread we never heard about. Keep the empty reservation as a
            # durable uncertain record so a retry cannot start a duplicate.
            with self._database.transaction() as connection:
                connection.execute(
                    "UPDATE reviewer_channels SET state = 'uncertain', "
                    "updated_at = ? "
                    "WHERE project_key = ? AND state = 'creating'",
                    (self._now().isoformat(), project_key),
                )
            raise
        thread = started.get("thread")
        thread_id = thread.get("id") if isinstance(thread, dict) else None
        if not isinstance(thread_id, str) or not thread_id:
            with self._database.transaction() as connection:
                connection.execute(
                    "UPDATE reviewer_channels SET state = 'uncertain', "
                    "updated_at = ? "
                    "WHERE project_key = ? AND state = 'creating'",
                    (self._now().isoformat(), project_key),
                )
            raise ValueError("codex did not return a thread id")
        # INFRA-215 Slice A (Task 4; hardened per re-review of 858a92b):
        # no receipt is recorded here -- ``thread/start`` returning a
        # thread id is not yet proof the seat is durably configured and
        # ready. The ONE complete, package-bound acknowledgement is
        # recorded in ``_finish_configuration``, once the seat is
        # actually bound and the channel's ready-transition has
        # committed. The cohort/software-revision frozen above are
        # durably journaled in THIS SAME transaction, keyed by
        # ``thread_id`` -- so a crash between here and
        # ``_finish_configuration`` completing leaves a LATER recovery
        # call (possibly a different process, with its own different
        # live cohort/software revision) able to recover the values
        # frozen at the TRUE launch instant rather than silently
        # re-resolving its own.
        with self._database.transaction() as connection:
            self._refuse_fenced_thread(connection, thread_id)
            cursor = connection.execute(
                "UPDATE reviewer_channels SET thread_id = ?, "
                "state = 'configuring', updated_at = ? "
                "WHERE project_key = ? AND state = 'creating'",
                (thread_id, self._now().isoformat(), project_key),
            )
            if cursor.rowcount != 1:
                raise StaleChannelError(
                    f"reviewer channel reservation for {project_key} "
                    "disappeared during creation"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="provider_session.launch_frozen",
                    aggregate_type="provider_session_launch",
                    aggregate_id=thread_id,
                    payload={
                        "experiment_id": frozen_cohort[0],
                        "variant_id": frozen_cohort[1],
                        "software_revision": self._software_revision,
                    },
                    correlation_id=thread_id,
                    actor="provider_sessions",
                ),
            )
        return await self._finish_configuration(project_key, thread_id)

    async def _restore_visibility(
        self, project_key: str, thread_id: str
    ) -> None:
        """Reassert the thread's name and Pinned-section placement.

        Shared by first-time configuration (:meth:`_finish_configuration`)
        and by archived-thread recovery (:meth:`_load_persisted_thread`),
        since an archived thread can lose both -- this is what keeps the
        recovered task visible and correctly labeled in the idle panel.
        """

        await self._rpc.request(
            "thread/name/set",
            {"threadId": thread_id, "name": canonical_sol_task_name(project_key)},
            self._timeout,
        )
        pinned_section_id = await self._resolve_pinned_section()
        await self._rpc.request(
            "thread/section/move",
            {"sectionId": pinned_section_id, "threadId": thread_id},
            self._timeout,
        )

    async def _finish_configuration(
        self,
        project_key: str,
        thread_id: str,
        *,
        model: str | None = None,
        provider: str | None = None,
        reservation_guard: bool = False,
    ) -> MergerThread:
        """Complete or recover thread setup; the channel stays configuring
        (recoverable, never a duplicate) until every call succeeds.

        ``reservation_guard`` (INFRA-303 Sol correction 13d6e8dd, C04):
        set only by the two genuine startup/direct-adoption callers
        (:meth:`adopt_existing_task`, :meth:`_resume_adopted_configuring`)
        -- never by :meth:`_create` or the legacy/plain-created-thread
        recovery branch of :meth:`ensure_thread`, neither of which can
        ever collide with a retirement or reconciliation claim on a
        pre-existing thread. When set, :meth:`_reserved_for_retirement_or_reconcile`
        is re-checked immediately before the ready CAS below, inside the
        SAME transaction: a retirement or an open reconciliation
        claiming this exact thread that lands during the readability/
        identity-proof await between the reservation insert and this
        point must still prevent the thread from ever being published
        ``ready`` -- a plain :class:`MergerThreadUncertain` refusal
        leaves the row ``configuring`` (retryable, never archived out
        from under a caller) rather than commit.

        ``model``/``provider`` (INFRA-303 Sol correction 32d4c11f, C11):
        when both are given, they are the ALREADY-PROVEN identity of an
        adopted thread (:meth:`adopt_existing_task` calls
        :meth:`_prove_adopted_identity` first and passes its result here)
        and are stamped exactly as proven. Omitted (the default, and
        exactly what :meth:`_create` passes) requests today's behavior: a
        freshly ``thread/start``-ed thread is stamped with this project's
        currently configured identity, since this method's caller just
        launched it under that exact model/provider request.

        INFRA-215: this is exactly the "channel readiness" boundary the
        merger seat is bound at. This method only ever brings a channel
        to generation 1 (the ready-transition below always sets it to
        1), so the eventual generation is already known here -- the seat
        is bound BEFORE :meth:`_set_goal` runs, so even this thread's
        very first goal already reflects the bound package's goal
        (falling back to :data:`MERGER_GOAL` when no ``package_binder``
        is wired or binding did not complete).

        INFRA-215 Slice A (hardened per re-review of 858a92b): the
        eventual receipt's cohort/software-revision are ALWAYS read
        back from the durable ``provider_session.launch_frozen`` record
        :meth:`_read_frozen_launch` wrote for this exact ``thread_id``
        immediately after ``thread/start`` -- never re-resolved live
        here, regardless of whether this call is the SAME ``_create``
        invocation that just launched the thread or a LATER crash-
        recovery call (a different process, restarted after a crash
        between ``thread/start`` and this method completing, with its
        own different live cohort/software revision) completing
        configuration for a channel some EARLIER call left
        ``configuring``. When no durable freeze record can be found or
        trusted, the receipt is omitted entirely (fail-open) -- the
        thread still becomes ready either way.
        """

        await self._restore_visibility(project_key, thread_id)
        if self._package_binder is not None:
            self._package_binder.bind_seat(thread_id, 1, project_key, "merger")
        await self._set_goal(project_key, thread_id, 1)
        stamp = self._now().isoformat()
        project = self._project(project_key)
        resolved_model, resolved_provider = (
            (model, provider)
            if model is not None and provider is not None
            else self._configured_identity(project_key)
        )
        with self._database.transaction() as connection:
            if reservation_guard and self._reserved_for_retirement_or_reconcile(
                connection, project_key, thread_id
            ):
                raise MergerThreadUncertain(
                    f"existing Sol task {thread_id} for {project_key} "
                    "became reserved for retirement or claimed by an "
                    "in-progress reconciliation before adoption could "
                    "complete"
                )
            cursor = connection.execute(
                "UPDATE reviewer_channels SET generation = 1, "
                "state = 'ready', integration_branch = ?, updated_at = ?, "
                "model = ?, provider = ?, model_verified_at = ?, "
                "configured_at = ? "
                "WHERE project_key = ? AND state = 'configuring' "
                "AND thread_id = ?",
                (
                    project.integration_branch,
                    stamp,
                    resolved_model,
                    resolved_provider,
                    stamp,
                    stamp,
                    project_key,
                    thread_id,
                ),
            )
            if cursor.rowcount != 1:
                raise StaleChannelError(
                    f"reviewer channel for {project_key} changed while "
                    "completing configuration"
                )
            # A wake registered before the channel existed could not arm the
            # fallback flag, so every transition to ready derives it from
            # the outstanding recoverable wakes in the same transaction.
            self._recompute_heartbeat(connection, project_key, stamp)
        # INFRA-215 Slice A (Task 4; hardened per re-review of
        # 858a92b): the ONE complete, package-bound acknowledgement
        # this class ever records for this thread -- now that the seat
        # is bound (when wired) and the channel's ready-transition
        # transaction above has actually committed (the thread is
        # proven), at the exact generation (always 1 here) that
        # binding was completed for. Cohort/software-revision are
        # ALWAYS the durably frozen values from the TRUE launch instant
        # -- never re-resolved live, and never omitted silently: no
        # provable frozen record means no receipt at all (fail-open).
        frozen_launch = self._read_frozen_launch(thread_id)
        if frozen_launch is None:
            print(
                "provider_sessions: omitting receipt for merger thread "
                f"{thread_id!r} generation 1: no durable pre-launch "
                "cohort/revision record could be found or trusted",
                file=sys.stderr,
            )
        else:
            frozen_experiment_id, frozen_variant_id, frozen_revision = frozen_launch
            self._record_provider_session(
                thread_id=thread_id,
                generation=1,
                model=resolved_model,
                provider=resolved_provider,
                experiment_id=frozen_experiment_id,
                variant_id=frozen_variant_id,
                software_revision=frozen_revision,
            )
        # INFRA-200: the thread just became ready for the first time, so
        # this is exactly the "new thread receives the versioned contract
        # at launch" boundary -- generation is always 1 here, since this
        # transaction only ever sets it to 1. Never called from
        # _resume_current or any heartbeat/idle path: an existing thread
        # that already went ready under an older deploy adopts the
        # contract later, at its next real candidate intake (see
        # ContractAwareDelivery), not by being woken here.
        await self.deliver_contract(
            project_key, thread_id=thread_id, generation=1
        )
        return MergerThread(project_key=project_key, thread_id=thread_id)

    async def _resolve_pinned_section(self) -> str:
        """Resolve exactly one built-in Pinned section id, fail closed."""

        matches: list[str] = []
        cursor: str | None = None
        for _ in range(_SECTION_PAGE_LIMIT):
            params: dict[str, Any] = {}
            if cursor is not None:
                params["cursor"] = cursor
            result = await self._rpc.request(
                "threadSection/list", params, self._timeout
            )
            data = result.get("data")
            if not isinstance(data, list):
                raise ValueError("threadSection/list returned no data")
            for section in data:
                if (
                    isinstance(section, dict)
                    and section.get("name") == PINNED_SECTION_NAME
                ):
                    section_id = section.get("id")
                    if not isinstance(section_id, str) or not section_id:
                        raise ValueError(
                            "Pinned thread section has no usable id"
                        )
                    matches.append(section_id)
            next_cursor = result.get("nextCursor")
            if next_cursor is None:
                break
            cursor = str(next_cursor)
        else:
            raise ValueError(
                "threadSection/list pagination did not terminate"
            )
        if len(matches) != 1:
            raise ValueError(
                "expected exactly one built-in Pinned thread section, "
                f"found {len(matches)}"
            )
        return matches[0]

    def _contract_delivery_for(
        self, thread_id: str, generation: int
    ) -> tuple[str, RolePackageSnapshot | None]:
        """``(message, delivered_package)`` for this EXACT seat generation.

        The one seam every contract rendering goes through -- the
        launch-time :meth:`deliver_contract`, the real-intake adoption in
        :class:`ContractAwareDelivery`, and the two receipt re-render
        paths (``pending_wake_admission``/``completed_turn_stall``) that
        must reproduce a dispatched message byte for byte. Which body it
        produces depends on ONE durable fact, so all four agree:

        * A channel that has ALREADY adopted
          :data:`MERGER_CONTRACT_VERSION` gets its own OPERATIVE
          package's body (INFRA-215 correction, corrected again by
          INFRA-304 Sol correction ce7bed08): a genuinely bound seat's
          contract is the project-scoped rendering of its verified
          snapshot -- NEVER the mutable source file, and never affected
          by editing ``prompts/`` or config after binding. For a channel
          that adopted at a real intake, that operative package IS the
          snapshot the adoption durably bound
          (:meth:`_resolve_operative_contract`), so a restart, a resume,
          and the two receipt re-renders all reproduce exactly the body
          that was delivered and recorded, byte for byte.
        * A channel that has NOT adopted it is in the middle of the
          supported package transition, so it gets the NEWLY resolved
          desired package body (INFRA-304): replaying its frozen,
          pre-contract package would adopt nothing, which is exactly the
          defect this correction fixes. The returned snapshot is that
          desired package, so the caller can record what it actually
          delivered once the delivery is confirmed.

        Either way the seat's own immutable ``seat_package_bindings`` row
        is untouched, no thread is woken, and no worker is restarted.
        Falls back to the bound body (and, for a genuinely unbound seat,
        to the source-file contract this instance was constructed with)
        whenever the desired package cannot be resolved. The header names
        the exact version so a durable transcript (or an operator reading
        the thread) can see which contract text an old turn actually
        carried, even after :data:`MERGER_CONTRACT_VERSION` moves on.
        Propagates :class:`MergerPackageIntegrityLost` from a
        bound-but-untrustworthy seat rather than ever silently sending
        the wrong body.
        """

        header = f"{_CONTRACT_HEADER_PREFIX} {MERGER_CONTRACT_VERSION}"
        identity = self._channel_identity_for_thread(thread_id, generation)
        if identity is not None and identity[1] != MERGER_CONTRACT_VERSION:
            desired = self._resolve_desired_contract(identity[0])
            if desired is not None:
                body, snapshot = desired
                return f"{header}\n\n{body}", snapshot
        contract = self._resolve_operative_contract(thread_id, generation)
        body = (
            self._contract
            if contract is None
            else _render_project_scoped_contract(contract)
        )
        return f"{header}\n\n{body}", None

    def _contract_message_for(self, thread_id: str, generation: int) -> str:
        """Just the message half of :meth:`_contract_delivery_for` -- the
        shape every existing caller that only renders (never records) a
        contract prefix already uses."""

        return self._contract_delivery_for(thread_id, generation)[0]

    async def deliver_contract(
        self, project_key: str, *, thread_id: str, generation: int
    ) -> None:
        """Send the full versioned contract into the thread, once.

        INFRA-200: called only at the exact moment a NEW thread first
        becomes ready (from :meth:`_finish_configuration`) -- never from
        :meth:`_resume_current` and never from any heartbeat or idle path,
        so an already-ready thread is never woken solely to restate the
        rule. An existing thread that predates this feature (or whose
        launch-time delivery below failed) instead adopts the contract at
        its next real candidate intake, prepended to that intake message
        by :class:`ContractAwareDelivery` -- not by a second call to this
        method. A transport failure here propagates like every other
        ``_finish_configuration`` step; the channel is already durably
        ``ready`` by the time this runs, so a failure here is recovered
        by that same next-real-intake adoption rather than by retrying
        thread setup.
        """

        message, delivered = self._contract_delivery_for(thread_id, generation)
        await self._rpc.request(
            "turn/start",
            {"threadId": thread_id, "message": message},
            self._timeout,
        )
        self.record_contract_delivered(
            project_key,
            thread_id=thread_id,
            generation=generation,
            delivered_package=delivered,
        )

    async def _set_goal(
        self, project_key: str, thread_id: str, generation: int
    ) -> None:
        """Set the thread's durable goal to this seat generation's bound
        goal (INFRA-215), else :data:`MERGER_GOAL`. Propagates
        :class:`MergerPackageIntegrityLost` rather than ever sending an
        untrustworthy goal."""

        project = self._project(project_key)
        contract = self._resolve_bound_contract(thread_id, generation)
        goal_text = contract.goal if contract is not None else MERGER_GOAL
        objective = (
            f"Project: {project_key}. "
            f"Integration branch: {project.integration_branch}. "
            f"{goal_text}"
        )
        await self._rpc.request(
            "thread/goal/set",
            {
                "threadId": thread_id,
                "objective": objective,
                "status": IDLE_GOAL_STATUS,
            },
            self._timeout,
        )

    def _mark_uncertain(
        self, project_key: str, *, thread_id: str, generation: int
    ) -> bool:
        """CAS the exact (thread_id, generation) channel to ``uncertain``.

        INFRA-303 Sol correction 0bbc3600 (C05): the source-state set was
        broadened from ``ready``-only to also match ``configuring`` and
        ``uncertain`` -- :meth:`configure_adopted_thread` calls this for
        a replacement channel it found ``configuring`` (a read failure
        or proven mismatch) or already ``uncertain`` (a
        ``recover_uncertain`` retry that fails again); every existing
        caller (:meth:`_resume_current`, the prior
        :meth:`configure_adopted_thread`) only ever calls this on a
        ``ready`` channel, so their behavior is unchanged.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE reviewer_channels SET state = 'uncertain', "
                "updated_at = ? WHERE project_key = ? AND thread_id = ? "
                "AND generation = ? AND state IN "
                "('ready', 'configuring', 'uncertain')",
                (stamp, project_key, thread_id, generation),
            )
        return cursor.rowcount == 1

    async def resolve_uncertain_channel(
        self,
        project_key: str,
        *,
        expected_thread_id: str,
        expected_generation: int,
        owner_probe: OwnerActivityProbe | None = None,
        extra_conflict_check: Callable[[], str | None] | None = None,
        expected_held_event_id: str | None = None,
    ) -> ReviewerChannel:
        """Explicit, read-only-against-the-provider ``uncertain -> ready``
        recovery for the exact same task and generation (INFRA-187).

        Every check below runs BEFORE any write, in order, and each
        refusal raises :class:`ChannelRecoveryRefused` carrying a short
        machine ``reason`` (see its docstring) -- fail closed, never
        silently reconcile. This method never creates or replaces a task
        (no ``thread/start``, no ``thread/resume``, never
        :meth:`begin_replacement`, never :meth:`_load_persisted_thread`)
        and never calls :meth:`_mark_uncertain`.

        Live split-transport diagnosis (PR2, generation-140): a fresh
        stdio App Server connection cannot see a thread the Codex
        desktop app already owns -- ``thread/read`` reports it
        ``notLoaded`` (or a resume attempt is rejected ``-32600``) even
        though the desktop's own owning window proves the exact same
        task loaded and idle over its IPC socket. So ``thread_status``
        is NOT used here at all -- it is non-authoritative for a
        desktop-owned thread and would fail closed on a perfectly
        healthy one. The SOLE proof that the existing task is loaded and
        idle is the owner-routed activity snapshot below
        (``owner_probe.thread_activity``): a resolved owner reporting
        ``active is False``. No owner, no snapshot (``active is None``),
        or an in-progress turn (``active is True``) all refuse.

        Every check above this point reads OUTSIDE the final write
        transaction, before the ``await`` calls to the provider and the
        owner probe -- a window in which the channel's identity or model
        could concurrently drift, or a caller-owned conflict (an
        outstanding verdict, a queue/lease inconsistency) could newly
        appear. Two things close that window: the final CAS predicate
        below re-checks ``model``/``provider`` (not just ``state``/
        ``thread_id``/``generation``) atomically with the write, and the
        optional ``extra_conflict_check`` -- a synchronous, read-only
        callback a composing caller (see ``MergerTurnService.
        reconcile_uncertain_channel``) supplies to re-run ITS OWN
        conflict checks (outstanding submissions, queue/lease
        consistency) against the exact same durable connection, inside
        the same transaction, immediately before the write. Either kind
        of drift refuses with zero row change: a model/provider/identity
        drift surfaces as ``cas_drift`` (the UPDATE simply matches no
        row); an ``extra_conflict_check`` hit raises
        :class:`ChannelRecoveryRefused` with its own reason before the
        UPDATE is even attempted.
        """

        self._project(project_key)
        channel = self.read_channel(project_key)
        if channel is None or channel.state != "uncertain":
            raise ChannelRecoveryRefused("not_uncertain")
        if (
            channel.thread_id != expected_thread_id
            or channel.generation != expected_generation
        ):
            raise ChannelRecoveryRefused("identity_drift")
        if channel.model != MERGER_MODEL or channel.provider != MERGER_PROVIDER:
            # A NULL model/provider legacy channel is unproven, never
            # reconciled here -- only a proven Sol identity may recover.
            raise ChannelRecoveryRefused("model_mismatch")
        health = await self.verify_chatgpt_auth()
        if not health.eligible:
            raise ChannelRecoveryRefused("auth_required")
        if owner_probe is None:
            raise ChannelRecoveryRefused("no_owner_probe")
        activity = await owner_probe.thread_activity(expected_thread_id)
        if activity.owner_client_id is None or activity.active is not False:
            # Covers "no owner" and "no live snapshot" (active is None)
            # alike -- both fail closed under the same reason.
            raise ChannelRecoveryRefused("no_owner")
        # Delayed-review correction: the auth check above ran BEFORE the
        # owner-probe await, so a stale pre-probe "eligible" result could
        # otherwise authorize readiness even though auth flipped
        # ineligible during that await. Revalidate as the final external
        # proof, immediately before opening the CAS transaction below --
        # nothing between this check and the write can invalidate it.
        health = await self.verify_chatgpt_auth()
        if not health.eligible:
            raise ChannelRecoveryRefused("auth_required")
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            _requeue_expired_claims(connection, project_key, stamp=stamp)
            # generation-140 correction: the reviewer-held predicate must
            # not refuse recovery over the exact candidate this recovery
            # is FOR -- a wake genuinely delivered/admitted and bound to
            # this exact thread/generation is not a conflicting holder,
            # it is the in-progress review continuing unchanged after
            # recovery. Exempt it ONLY after verifying, inside this same
            # transaction, the full existing ownership invariant a held
            # candidate must already satisfy elsewhere: the event is
            # (still) delivered/admitted and bound here, its issue's
            # LIVE worktree lease writer is exactly this channel
            # (``writer_role == 'sol'`` and ``writer_ref ==
            # "<thread_id>:<generation>"``, the same canonical form
            # ``merge_flow._reviewer_channel_ref`` stamps at transfer),
            # and that lease's ``submitted_candidate_sha`` still matches
            # the held event's own ``candidate_sha`` (the same
            # lease/candidate consistency other settlement paths check).
            # A caller-supplied id that fails ANY of this -- the writer
            # was returned to fable, the writer_ref is stale or names a
            # different task/generation, the candidate on the lease no
            # longer matches, or the event itself is no longer the exact
            # expected hold -- is never exempted, so any OTHER held
            # event (or a no-longer-valid one) still refuses exactly as
            # before, with zero channel mutation.
            except_event_id = ""
            if expected_held_event_id:
                held = connection.execute(
                    "SELECT issue_id, candidate_sha FROM wake_deliveries "
                    "WHERE project_key = ? AND event_id = ? "
                    "AND state IN ('delivered', 'admitted') "
                    "AND thread_id = ? AND generation = ?",
                    (
                        project_key,
                        expected_held_event_id,
                        expected_thread_id,
                        expected_generation,
                    ),
                ).fetchone()
                if held is not None:
                    lease = connection.execute(
                        "SELECT writer_role, writer_ref, "
                        "submitted_candidate_sha FROM worktree_leases "
                        "WHERE issue_id = ? AND state IN "
                        "('active', 'checkpointed') "
                        "ORDER BY acquired_at DESC, rowid DESC LIMIT 1",
                        (held["issue_id"],),
                    ).fetchone()
                    expected_writer_ref = (
                        f"{expected_thread_id}:{expected_generation}"
                    )
                    if (
                        lease is not None
                        and canonical_writer_role(lease["writer_role"])
                        == REVIEWER_WRITER
                        and lease["writer_ref"] == expected_writer_ref
                        and lease["submitted_candidate_sha"]
                        == held["candidate_sha"]
                    ):
                        except_event_id = expected_held_event_id
            if _reviewer_is_held(
                connection, project_key, except_event_id=except_event_id, stamp=stamp
            ):
                raise ChannelRecoveryRefused("reviewer_held")
            if extra_conflict_check is not None:
                reason = extra_conflict_check()
                if reason is not None:
                    raise ChannelRecoveryRefused(reason)
            cursor = connection.execute(
                "UPDATE reviewer_channels SET state = 'ready', "
                "updated_at = ? WHERE project_key = ? AND thread_id = ? "
                "AND generation = ? AND state = 'uncertain' AND model = ? "
                "AND provider = ?",
                (
                    stamp,
                    project_key,
                    expected_thread_id,
                    expected_generation,
                    MERGER_MODEL,
                    MERGER_PROVIDER,
                ),
            )
            if cursor.rowcount != 1:
                error = StaleChannelError(
                    f"reviewer channel for {project_key} drifted between "
                    "recovery verification and the compare-and-set write"
                )
                error.reason = "cas_drift"  # type: ignore[attr-defined]
                raise error
        recovered = self.read_channel(project_key)
        assert recovered is not None
        return recovered

    # -- CI-repair wakes (INFRA-249 Part A, deliverable A3) -------------
    #
    # A durable wake to Sol for one merged candidate whose post-merge CI
    # failed, living entirely in its own ``ci_repair_wakes`` table --
    # never in ``wake_deliveries``, so ``MergerTurnService.outstanding_
    # wake`` (which only ever reads ``wake_deliveries``) is unaffected.

    def register_ci_repair(
        self,
        project_key: str,
        *,
        merge_sha: str,
        repository: str,
        pr_number: int,
        candidate_branch: str,
        candidate_sha: str,
        packet: CorrectionPacket,
    ) -> CiRepairWake | StaleCiRepairRegistration:
        """Durably register one CI-repair wake, idempotent on ``merge_sha``.

        A replay for an already-registered ``(project_key, merge_sha)``
        changes nothing and returns the existing row unchanged -- no
        second ``ci_repair.registered`` event. The INSERT and the event
        append happen in the same transaction as the read-back, so the
        returned row is always the durably committed one.

        INFRA-375 (Sol correction 558fe7f6, PACKET 5): for a FRESH
        registration (no existing row) the exact ``ci_merge_ledger`` row
        for ``(project_key, merge_sha)`` is re-read inside this SAME
        ``BEGIN IMMEDIATE`` write transaction, immediately before the
        INSERT -- never trusted from the caller's own, possibly stale,
        ``failed_items`` snapshot. Actionability is proven by the exact
        durable identity: the row must still be ``state = 'failed'`` AND
        carry exactly this ``repository``/``pr_number``/
        ``candidate_branch``/``candidate_sha`` binding. A concurrent
        successful successor (``CiWindow._supersede_failed_item``) or
        reviewer repair (``CiWindow.bind_reviewer_repair_in``) that
        already corrected this exact identity -- whether it committed
        before this call ever started, or is committing concurrently and
        wins the ``BEGIN IMMEDIATE`` write lock first -- is caught here:
        this call returns a :class:`StaleCiRepairRegistration` instead,
        writing nothing (no row, no event). The loser of that race never
        needs a second CAS to retract anything, because nothing was ever
        written for it to retract.
        """

        self._project(project_key)
        packet_json = json.dumps(
            packet_to_dict(packet), sort_keys=True, separators=(",", ":")
        )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM ci_repair_wakes "
                "WHERE project_key = ? AND merge_sha = ?",
                (project_key, merge_sha),
            ).fetchone()
            if existing is not None:
                # Operator review (INFRA-249 Part A): an existing row is
                # returned ONLY when it proves the exact same failed
                # candidate identity; a different repository, pull
                # request, branch, or candidate sha under the same merge
                # sha is a conflict that changes nothing.
                if (
                    str(existing["repository"]) != repository
                    or int(existing["pr_number"]) != int(pr_number)
                    or str(existing["candidate_branch"]) != candidate_branch
                    or str(existing["candidate_sha"]) != candidate_sha
                ):
                    raise ValueError(
                        f"CI repair wake for merge {merge_sha} in project "
                        f"{project_key!r} is already registered with a "
                        "different candidate identity"
                    )
                return _ci_repair_wake_from_row(existing)
            ledger_row = connection.execute(
                "SELECT state, repository, pr_number, candidate_branch, "
                "candidate_sha FROM ci_merge_ledger "
                "WHERE project_key = ? AND merge_sha = ?",
                (project_key, merge_sha),
            ).fetchone()
            if (
                ledger_row is None
                or str(ledger_row["state"]) != "failed"
                or str(ledger_row["repository"]) != repository
                or int(ledger_row["pr_number"]) != int(pr_number)
                or str(ledger_row["candidate_branch"]) != candidate_branch
                or str(ledger_row["candidate_sha"]) != candidate_sha
            ):
                return StaleCiRepairRegistration(
                    project_key=project_key,
                    merge_sha=merge_sha,
                    reason=(
                        "ci_merge_ledger row is no longer the live failed "
                        "item for this exact project/merge-sha/candidate "
                        "identity"
                    ),
                )
            cursor = connection.execute(
                "INSERT INTO ci_repair_wakes("
                "project_key, merge_sha, repository, pr_number, "
                "candidate_branch, candidate_sha, packet_json, state, "
                "thread_id, generation, attempts, reason, "
                "corrective_merge_sha, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', NULL, NULL, 0, "
                "NULL, NULL, ?, ?)",
                (
                    project_key,
                    merge_sha,
                    repository,
                    pr_number,
                    candidate_branch,
                    candidate_sha,
                    packet_json,
                    stamp,
                    stamp,
                ),
            )
            if cursor.rowcount == 1:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="ci_repair.registered",
                        aggregate_type="ci_repair",
                        aggregate_id=merge_sha,
                        payload={
                            "project_key": project_key,
                            "pr_number": pr_number,
                            "candidate_sha": candidate_sha,
                            "candidate_branch": candidate_branch,
                        },
                    ),
                )
            row = connection.execute(
                "SELECT * FROM ci_repair_wakes "
                "WHERE project_key = ? AND merge_sha = ?",
                (project_key, merge_sha),
            ).fetchone()
        assert row is not None
        return _ci_repair_wake_from_row(row)

    def ci_repair_wake(self, project_key: str, merge_sha: str) -> CiRepairWake | None:
        """Read one durable CI-repair wake, or ``None`` when unregistered."""

        self._project(project_key)
        row = self._database.execute(
            "SELECT * FROM ci_repair_wakes "
            "WHERE project_key = ? AND merge_sha = ?",
            (project_key, merge_sha),
        ).fetchone()
        return None if row is None else _ci_repair_wake_from_row(row)

    def pending_ci_repairs(self, project_key: str) -> tuple[CiRepairWake, ...]:
        """Every 'pending' CI-repair wake for the project, creation order."""

        return self._ci_repairs_in_state(project_key, "pending")

    def delivered_ci_repairs(self, project_key: str) -> tuple[CiRepairWake, ...]:
        """Every 'delivered' CI-repair wake for the project, creation order."""

        return self._ci_repairs_in_state(project_key, "delivered")

    def _ci_repairs_in_state(
        self, project_key: str, state: str
    ) -> tuple[CiRepairWake, ...]:
        self._project(project_key)
        rows = self._database.execute(
            "SELECT * FROM ci_repair_wakes "
            "WHERE project_key = ? AND state = ? "
            "ORDER BY created_at ASC, rowid ASC",
            (project_key, state),
        ).fetchall()
        return tuple(_ci_repair_wake_from_row(row) for row in rows)

    def claim_ci_repair_delivery(
        self, project_key: str, merge_sha: str
    ) -> str | None | StaleCiRepairClaim:
        """Acquire the exclusive delivery claim for one pending wake.

        Operator review (INFRA-249 Part A): delivery is read-pending ->
        external invoke -> delivered CAS, so without a fence two
        concurrent ticks both invoke before either CAS and a crash after
        the invoke retries the same wake immediately. This mirrors the
        candidate-wake claim: inside ONE ``BEGIN IMMEDIATE`` transaction
        every lapsed claim for the project is durably requeued first,
        then exactly one caller CASes the unclaimed ``pending`` row to
        carry a fresh token with a bounded expiry
        (``wake_claim_lease_seconds``). ``None`` -- no write -- when the
        wake is not pending or its claim is live elsewhere (an ordinary
        busy claim). The returned token is the ONLY key that can
        complete or release this claim.

        INFRA-375 (Sol correction 558fe7f6, PACKET 5; tightened by
        correction 183f12dd, packet 2): the claim also re-proves, INSIDE
        this same write transaction, that ``ci_merge_ledger`` still names
        this exact merge sha ``failed`` under this wake's own exact
        candidate identity. A wake that was validly ``pending`` at
        registration time but whose ledger row a concurrent successful
        successor or reviewer repair corrected -- whether before this
        call started, or by winning the write lock first -- never
        receives a claim.

        That exact actionability check runs FIRST, before ANY mutation
        for this wake, including :func:`_requeue_expired_ci_repair_claims`
        -- a stale wake, even one carrying a lapsed claim, is returned as
        a typed, zero-write :class:`StaleCiRepairClaim` without ever
        invoking the expired-claim sweep, so a stale actionability
        attempt never mutates ``claim_token``/``updated_at`` as a side
        effect (that would otherwise silently reap an abandoned claim on
        a wake this call is refusing to touch). This is distinct from an
        ordinary busy claim (``None``): both are non-actionable to the
        caller, but only the typed result tells it the failure is
        already resolved elsewhere, not merely contended. The wake
        itself is left for the next ``CiSettlementTick`` pass's
        ``retire_ci_repair`` to close durably; this call never dispatches
        one it cannot also prove live, and never retires one either.
        """

        self._project(project_key)
        moment = self._now()
        stamp = moment.isoformat()
        expires = (
            moment + timedelta(seconds=self._wake_claim_lease_seconds)
        ).isoformat()
        token = uuid.uuid4().hex
        with self._database.transaction() as connection:
            wake_row = connection.execute(
                "SELECT state, repository, pr_number, candidate_branch, "
                "candidate_sha FROM ci_repair_wakes "
                "WHERE project_key = ? AND merge_sha = ?",
                (project_key, merge_sha),
            ).fetchone()
            if wake_row is not None and str(wake_row["state"]) == "pending":
                ledger_row = connection.execute(
                    "SELECT state, repository, pr_number, candidate_branch, "
                    "candidate_sha FROM ci_merge_ledger "
                    "WHERE project_key = ? AND merge_sha = ?",
                    (project_key, merge_sha),
                ).fetchone()
                if (
                    ledger_row is None
                    or str(ledger_row["state"]) != "failed"
                    or str(ledger_row["repository"])
                    != str(wake_row["repository"])
                    or int(ledger_row["pr_number"])
                    != int(wake_row["pr_number"])
                    or str(ledger_row["candidate_branch"])
                    != str(wake_row["candidate_branch"])
                    or str(ledger_row["candidate_sha"])
                    != str(wake_row["candidate_sha"])
                ):
                    return StaleCiRepairClaim(
                        project_key=project_key,
                        merge_sha=merge_sha,
                        reason=(
                            "ci_merge_ledger row is no longer the live "
                            "failed item for this exact "
                            "project/merge-sha/candidate identity"
                        ),
                    )
            _requeue_expired_ci_repair_claims(connection, project_key, stamp=stamp)
            cursor = connection.execute(
                "UPDATE ci_repair_wakes SET claim_token = ?, "
                "claim_expires_at = ?, updated_at = ? "
                "WHERE project_key = ? AND merge_sha = ? "
                "AND state = 'pending' AND claim_token IS NULL "
                "AND EXISTS (SELECT 1 FROM ci_merge_ledger "
                "WHERE project_key = ? AND merge_sha = ? AND state = 'failed')",
                (
                    token,
                    expires,
                    stamp,
                    project_key,
                    merge_sha,
                    project_key,
                    merge_sha,
                ),
            )
            if cursor.rowcount != 1:
                return None
            self._events.append(
                connection,
                EventInput(
                    event_type="ci_repair.delivery_claimed",
                    aggregate_type="ci_repair",
                    aggregate_id=merge_sha,
                    payload={
                        "project_key": project_key,
                        "claim_expires_at": expires,
                    },
                ),
            )
        return token

    def record_ci_repair_dispatch(
        self,
        project_key: str,
        merge_sha: str,
        *,
        token: str,
        dispatch_key: str,
        thread_id: str,
        generation: int,
    ) -> bool:
        """Durably record, under the live claim and BEFORE the external
        invoke, that this exact envelope key is about to be dispatched
        to this exact thread/generation (operator review: exactly-once
        external dispatch). A deliverer that dies after the invoke leaves
        this receipt for the next claimant to reconcile against the
        downstream thread instead of invoking again. ``False`` with no
        write unless the row is ``pending`` under exactly ``token``."""

        self._project(project_key)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE ci_repair_wakes SET dispatch_key = ?, "
                "dispatch_thread_id = ?, dispatch_generation = ?, "
                "dispatch_attempted_at = ?, updated_at = ? "
                "WHERE project_key = ? AND merge_sha = ? "
                "AND state = 'pending' AND claim_token = ?",
                (
                    dispatch_key,
                    thread_id,
                    generation,
                    stamp,
                    stamp,
                    project_key,
                    merge_sha,
                    token,
                ),
            )
            if cursor.rowcount != 1:
                return False
            self._events.append(
                connection,
                EventInput(
                    event_type="ci_repair.dispatch_attempted",
                    aggregate_type="ci_repair",
                    aggregate_id=merge_sha,
                    payload={
                        "project_key": project_key,
                        "dispatch_key": dispatch_key,
                        "thread_id": thread_id,
                        "generation": generation,
                    },
                ),
            )
        return True

    def clear_ci_repair_dispatch(
        self, project_key: str, merge_sha: str, *, token: str, reason: str
    ) -> bool:
        """Drop a dispatch receipt proven NOT to have landed (the exact
        downstream thread carries no item for its key) or whose recorded
        binding is no longer the ready reviewer channel, under the live
        claim, so a fresh dispatch may be attempted. ``False`` with no
        write unless the row is ``pending`` under exactly ``token`` and
        carries a receipt."""

        self._project(project_key)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE ci_repair_wakes SET dispatch_key = NULL, "
                "dispatch_thread_id = NULL, dispatch_generation = NULL, "
                "dispatch_attempted_at = NULL, updated_at = ? "
                "WHERE project_key = ? AND merge_sha = ? "
                "AND state = 'pending' AND claim_token = ? "
                "AND dispatch_key IS NOT NULL",
                (stamp, project_key, merge_sha, token),
            )
            if cursor.rowcount != 1:
                return False
            self._events.append(
                connection,
                EventInput(
                    event_type="ci_repair.dispatch_cleared",
                    aggregate_type="ci_repair",
                    aggregate_id=merge_sha,
                    payload={"project_key": project_key, "reason": reason},
                ),
            )
        return True

    def mark_ci_repair_delivered(
        self,
        project_key: str,
        merge_sha: str,
        *,
        thread_id: str,
        generation: int,
        token: str,
        dispatch_key: str,
    ) -> bool:
        """CAS one wake 'pending' -> 'delivered' under its live claim.

        Records the exact thread/generation it was invoked on and clears
        the claim. ``False`` with no write for any other current state,
        for a token that is not the row's live, unexpired claim (a
        stale or abandoned deliverer can never complete), when the
        invoked binding is no longer the ready reviewer channel, or --
        operator review -- when the row carries no dispatch receipt or a
        receipt whose key, thread, or generation differ from what is
        being completed: a delivery is only ever the completion of the
        exact dispatch that was durably receipted before its invoke."""

        self._project(project_key)
        stamp = self._now().isoformat()
        try:
            with self._database.transaction() as connection:
                # Operator review (INFRA-249 Part A): the delivery is
                # recorded only while the invoked thread/generation is
                # STILL the project's ready reviewer channel -- the same
                # in-transaction predicate ``submitted_verdicts``
                # persistence uses -- so a wake rendered into a replaced
                # or re-generated thread is never durably claimed as
                # delivered; it stays pending for redelivery.
                cursor = connection.execute(
                    "UPDATE ci_repair_wakes SET state = 'delivered', "
                    "thread_id = ?, generation = ?, "
                    "attempts = attempts + 1, claim_token = NULL, "
                    "claim_expires_at = NULL, updated_at = ? "
                    "WHERE project_key = ? AND merge_sha = ? "
                    "AND state = 'pending' AND claim_token = ? "
                    "AND claim_expires_at IS NOT NULL AND claim_expires_at > ? "
                    "AND dispatch_key = ? AND dispatch_thread_id = ? "
                    "AND dispatch_generation = ? "
                    "AND EXISTS (SELECT 1 FROM reviewer_channels "
                    "WHERE project_key = ? AND thread_id = ? "
                    "AND generation = ? AND state = 'ready')",
                    (
                        thread_id,
                        generation,
                        stamp,
                        project_key,
                        merge_sha,
                        token,
                        stamp,
                        dispatch_key,
                        thread_id,
                        generation,
                        project_key,
                        thread_id,
                        generation,
                    ),
                )
                if cursor.rowcount != 1:
                    raise _WakeCasMiss
                self._events.append(
                    connection,
                    EventInput(
                        event_type="ci_repair.delivered",
                        aggregate_type="ci_repair",
                        aggregate_id=merge_sha,
                        payload={
                            "project_key": project_key,
                            "thread_id": thread_id,
                            "generation": generation,
                        },
                    ),
                )
        except _WakeCasMiss:
            return False
        return True

    def record_ci_repair_attempt_failed(
        self, project_key: str, merge_sha: str, *, reason: str, token: str
    ) -> None:
        """Record one failed delivery attempt and release its claim.

        Only the row's live claim (``token``) may do so; a stale or
        abandoned token writes nothing. The wake stays ``pending`` and
        unclaimed, so the next deliverer may claim it immediately."""

        self._project(project_key)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE ci_repair_wakes SET attempts = attempts + 1, "
                "reason = ?, claim_token = NULL, claim_expires_at = NULL, "
                "updated_at = ? "
                "WHERE project_key = ? AND merge_sha = ? "
                "AND state = 'pending' AND claim_token = ?",
                (reason, stamp, project_key, merge_sha, token),
            )
            if cursor.rowcount == 1:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="ci_repair.attempt_failed",
                        aggregate_type="ci_repair",
                        aggregate_id=merge_sha,
                        payload={"project_key": project_key, "reason": reason},
                    ),
                )

    def mark_ci_repair_repaired_in(
        self,
        connection: Any,
        project_key: str,
        merge_sha: str,
        *,
        corrective_merge_sha: str,
    ) -> bool:
        """CAS one wake 'pending' or 'delivered' -> 'repaired' on the
        CALLER's own connection, so this commits atomically with
        whatever else the caller's transaction records (the ledger CAS
        to 'corrected', the review settlement).

        INFRA-375 (Sol correction 0ceb8633): an 'escalated' row is
        deliberately NOT a source state here any more. 445f... 88a66f7
        let this CAS also accept 'escalated', reachable through the
        ORDINARY ``failed_wake`` branch of
        ``MergeFlow.record_ci_repair_merged`` -- but escalation
        (``ReviewService.escalate_ci_failure_in``) already returned the
        founding review to the Fable lead, moved the issue back to
        development, and journaled the correction/projection intents
        that go with that; repairing only THIS wake and the ledger row
        through the ordinary path left the review ``qa_rejected``, the
        issue ``in_development``, and the aggregate stuck ``settling``
        forever (``ReviewService.reconcile_stacked_candidates`` requires
        the founding review ``merged``). An escalated wake is now
        repaired ONLY through
        :meth:`mark_ci_repair_escalated_wake_recovered_in`, reached
        exclusively from the escalated-origin recovery
        ``MergeFlow.record_ci_repair_merged``'s custody path composes
        (``CiRepairCustody.begin`` accepting a failed-plus-escalated
        origin, ``CiWindow.bind_custody_repair_in``'s failed-origin CAS,
        and ``ReviewService.restore_escalated_ci_repair_founder_in``'s
        guarded review/issue/effect restoration) -- never from this
        method.

        ``False`` with no write for any other current state, including
        'escalated' -- the ordinary path refuses (zero writes, once the
        caller's transaction rolls back) rather than silently closing an
        escalated wake."""

        self._project(project_key)
        stamp = self._now().isoformat()
        cursor = connection.execute(
            "UPDATE ci_repair_wakes SET state = 'repaired', "
            "corrective_merge_sha = ?, updated_at = ? "
            "WHERE project_key = ? AND merge_sha = ? "
            "AND state IN ('pending', 'delivered')",
            (corrective_merge_sha, stamp, project_key, merge_sha),
        )
        if cursor.rowcount != 1:
            return False
        self._events.append(
            connection,
            EventInput(
                event_type="ci_repair.repaired",
                aggregate_type="ci_repair",
                aggregate_id=merge_sha,
                payload={
                    "project_key": project_key,
                    "corrective_merge_sha": corrective_merge_sha,
                },
            ),
        )
        return True

    def mark_ci_repair_escalated_wake_recovered_in(
        self,
        connection: Any,
        project_key: str,
        merge_sha: str,
        *,
        corrective_merge_sha: str,
    ) -> bool:
        """CAS one wake 'escalated' -> 'repaired' on the CALLER's own
        connection -- INFRA-375's sole entry point for closing an
        escalated CI-repair wake.

        Reached ONLY from the escalated-origin recovery
        ``MergeFlow.record_ci_repair_merged``'s custody path composes,
        alongside ``CiWindow.bind_custody_repair_in``'s failed-origin CAS
        and ``ReviewService.restore_escalated_ci_repair_founder_in``'s
        review/issue/effect restoration, all on the SAME connection --
        never from :meth:`mark_ci_repair_repaired_in`'s ordinary
        'pending'/'delivered' path above. The identity proof for the
        corrective is entirely the CALLER's: ``bind_custody_repair_in``
        has already, on this same connection, re-proven the origin's
        exact identity and bound ``corrective_merge_sha`` to it, so this
        CAS itself only ever needs its own ``(project_key, merge_sha)``
        row identity. The escalation ``reason`` already on the row is
        left untouched (this UPDATE never writes that column), so it
        survives the transition unchanged for later audit.

        This CAS is not itself replay-tolerant: the caller
        (``MergeFlow.record_ci_repair_merged``) detects an identical
        replay of the WHOLE composed operation before it ever reaches
        this call (from the ledger's own ``corrected`` state and its
        exact ``correction_json`` binding) and returns the original
        success receipt with zero writes, so this method is never
        actually invoked a second time for the same recovery. ``False``
        with no write for any other current state -- defensive; the
        caller's own guards prevent this in practice."""

        self._project(project_key)
        stamp = self._now().isoformat()
        cursor = connection.execute(
            "UPDATE ci_repair_wakes SET state = 'repaired', "
            "corrective_merge_sha = ?, updated_at = ? "
            "WHERE project_key = ? AND merge_sha = ? AND state = 'escalated'",
            (corrective_merge_sha, stamp, project_key, merge_sha),
        )
        if cursor.rowcount != 1:
            return False
        self._events.append(
            connection,
            EventInput(
                event_type="ci_repair.repaired",
                aggregate_type="ci_repair",
                aggregate_id=merge_sha,
                payload={
                    "project_key": project_key,
                    "corrective_merge_sha": corrective_merge_sha,
                },
            ),
        )
        return True

    def mark_ci_repair_escalated_in(
        self,
        connection: Any,
        project_key: str,
        merge_sha: str,
        *,
        reason: str,
        undelivered_only: bool = False,
    ) -> bool:
        """CAS one wake 'pending' or 'delivered' -> 'escalated' on the
        CALLER's own connection, so this commits atomically with the
        Fable correction delivery and the lease return. ``False`` with
        no write for any other current state.

        INFRA-384 S3: ``undelivered_only`` narrows the CAS to a wake the
        Merger never received -- ``pending`` with no live claim and no
        dispatch receipt -- for the settlement tick's own routing of a
        grouped failure to the Builder. A wake a deliverer has claimed
        or dispatched stays with the Merger. A wake that was ever
        delivered keeps its ``thread_id`` through a seat-rotation reopen
        (back to ``pending``), so ``thread_id IS NULL`` keeps such a wake
        with the Merger too."""

        self._project(project_key)
        stamp = self._now().isoformat()
        states = (
            "AND state = 'pending' AND claim_token IS NULL "
            "AND dispatch_key IS NULL AND thread_id IS NULL"
            if undelivered_only
            else "AND state IN ('pending', 'delivered')"
        )
        cursor = connection.execute(
            "UPDATE ci_repair_wakes SET state = 'escalated', reason = ?, "
            "updated_at = ? "
            "WHERE project_key = ? AND merge_sha = ? " + states,
            (reason, stamp, project_key, merge_sha),
        )
        if cursor.rowcount != 1:
            return False
        self._events.append(
            connection,
            EventInput(
                event_type="ci_repair.escalated",
                aggregate_type="ci_repair",
                aggregate_id=merge_sha,
                payload={"project_key": project_key, "reason": reason},
            ),
        )
        return True

    def ready_binding(self, project_key: str) -> tuple[str, int] | None:
        """The project's current ready reviewer-channel binding
        (``thread_id``, ``generation``), or ``None`` when there is no
        channel or it is not ``ready``. INFRA-249 correction (operator
        review): the narrow read the CI settlement tick needs to decide
        whether a 'delivered' wake's recorded binding has been retired
        underneath it -- never the full :class:`ReviewerChannel`."""

        channel = self.read_channel(project_key)
        if channel is None or channel.state != "ready":
            return None
        return (channel.thread_id, channel.generation)

    def reopen_ci_repair_for_live_binding(
        self,
        project_key: str,
        merge_sha: str,
        *,
        thread_id: str,
        generation: int,
    ) -> bool:
        """CAS one 'delivered' wake back to 'pending' when its recorded
        binding differs from the supplied LIVE ready reviewer binding
        (operator review, INFRA-249 correction 1(b)): the thread that
        received it was replaced or re-generated, so whatever landed
        there is orphaned with that retired binding -- the outstanding
        repair context is transferred to the CURRENT ready binding for
        exactly one more delivery. Clears the claim and the dispatch
        receipt (both were scoped to the retired binding; a fresh
        receipt is owed for the new one).

        The predicate is proven INSIDE the compare-and-swap, never read
        first and trusted: the row must currently be 'delivered' with a
        (thread_id, generation) that is NOT the supplied live pair, and
        the supplied pair must itself still name a 'ready' row in
        ``reviewer_channels`` at the moment of the write. ``False`` --
        no write -- for any other state, or when the wake's recorded
        binding already equals the supplied live one."""

        self._project(project_key)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            before = connection.execute(
                "SELECT thread_id, generation FROM ci_repair_wakes "
                "WHERE project_key = ? AND merge_sha = ? AND state = 'delivered'",
                (project_key, merge_sha),
            ).fetchone()
            cursor = connection.execute(
                "UPDATE ci_repair_wakes SET state = 'pending', "
                "claim_token = NULL, claim_expires_at = NULL, "
                "dispatch_key = NULL, dispatch_thread_id = NULL, "
                "dispatch_generation = NULL, dispatch_attempted_at = NULL, "
                "updated_at = ? "
                "WHERE project_key = ? AND merge_sha = ? AND state = 'delivered' "
                "AND (thread_id != ? OR generation != ?) "
                "AND EXISTS (SELECT 1 FROM reviewer_channels "
                "WHERE project_key = ? AND thread_id = ? AND generation = ? "
                "AND state = 'ready')",
                (
                    stamp,
                    project_key,
                    merge_sha,
                    thread_id,
                    generation,
                    project_key,
                    thread_id,
                    generation,
                ),
            )
            if cursor.rowcount != 1:
                return False
            self._events.append(
                connection,
                EventInput(
                    event_type="ci_repair.binding_retired",
                    aggregate_type="ci_repair",
                    aggregate_id=merge_sha,
                    payload={
                        "project_key": project_key,
                        "old_thread_id": (
                            None if before is None else before["thread_id"]
                        ),
                        "old_generation": (
                            None if before is None else before["generation"]
                        ),
                        "new_thread_id": thread_id,
                        "new_generation": generation,
                    },
                ),
            )
        return True

    def retire_ci_repair(
        self, project_key: str, merge_sha: str, *, reason: str
    ) -> bool:
        """CAS one wake 'pending' or 'delivered' -> 'retired' (operator
        review, INFRA-249 correction 1(c)): its failure has stopped
        being actionable -- the ledger row resolved, was corrected by a
        successful successor, or was reviewer-repaired -- so it must
        never dispatch again, no matter how many CI-repair wakes it
        already collected. ``False`` with no write for any other
        current state."""

        self._project(project_key)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE ci_repair_wakes SET state = 'retired', reason = ?, "
                "updated_at = ? "
                "WHERE project_key = ? AND merge_sha = ? "
                "AND state IN ('pending', 'delivered') "
                "AND NOT EXISTS (SELECT 1 FROM ci_merge_ledger "
                "WHERE project_key = ? AND merge_sha = ? AND state = 'failed')",
                (reason, stamp, project_key, merge_sha, project_key, merge_sha),
            )
            if cursor.rowcount != 1:
                return False
            self._events.append(
                connection,
                EventInput(
                    event_type="ci_repair.retired",
                    aggregate_type="ci_repair",
                    aggregate_id=merge_sha,
                    payload={"project_key": project_key, "reason": reason},
                ),
            )
        return True

    def rearm_ci_repair_for_reopened_failure(
        self,
        project_key: str,
        merge_sha: str,
        *,
        packet: CorrectionPacket,
        reopened_at: str,
    ) -> bool:
        """INFRA-578 packet 2(a): give a re-opened failure its one repair.

        ``CiWindow.reopen_dead_rework_failures`` moves a red head whose
        rework died back to ``failed``. Its CI_REPAIR wake (one per merge
        sha) is already terminal from the first round (``escalated`` to
        the Builder, ``retired`` or ``repaired``), so
        :meth:`register_ci_repair` would return it unchanged. This CASes
        that terminal wake back to ``pending`` for the Merger with the
        re-opened failure's packet, clearing the old thread, claim and
        dispatch receipt, and journals ``ci_repair.rearmed``.

        Only while the ledger row is ``failed`` and was re-opened AFTER
        the wake last changed (``reopened_at > updated_at``), so a replay,
        or a wake already re-armed for this re-open, writes nothing and
        returns ``False``."""

        self._project(project_key)
        packet_json = json.dumps(
            packet_to_dict(packet), sort_keys=True, separators=(",", ":")
        )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE ci_repair_wakes SET state = 'pending', packet_json = ?, "
                "thread_id = NULL, generation = NULL, corrective_merge_sha = NULL, "
                "claim_token = NULL, claim_expires_at = NULL, dispatch_key = NULL, "
                "dispatch_thread_id = NULL, dispatch_generation = NULL, "
                "dispatch_attempted_at = NULL, reason = ?, updated_at = ? "
                "WHERE project_key = ? AND merge_sha = ? "
                "AND state IN ('escalated', 'retired', 'repaired') "
                "AND updated_at < ? AND EXISTS (SELECT 1 FROM ci_merge_ledger "
                "WHERE project_key = ? AND merge_sha = ? AND state = 'failed' "
                "AND json_extract(packet_json, '$.reopened.at') = ?)",
                (
                    packet_json,
                    "re-armed: the failure re-opened after its repair lineage "
                    "ended without a fix",
                    stamp,
                    project_key,
                    merge_sha,
                    reopened_at,
                    project_key,
                    merge_sha,
                    reopened_at,
                ),
            )
            if cursor.rowcount != 1:
                return False
            self._events.append(
                connection,
                EventInput(
                    event_type="ci_repair.rearmed",
                    aggregate_type="ci_repair",
                    aggregate_id=merge_sha,
                    payload={"project_key": project_key, "reopened_at": reopened_at},
                ),
            )
        return True

    def _project(self, project_key: str) -> ProjectConfig:
        project = self._projects.get(project_key)
        if project is None:
            raise ValueError(f"unknown merger project {project_key}")
        return project


class _PrefixedWakeEvent:
    """A ``WakeEvent`` view whose rendered text carries the contract too.

    INFRA-200: every field the delivery path reads (status, issue_id,
    candidate_sha, base_sha, manifest_path, event_id, manifest_digest) is
    forwarded unchanged to the wrapped event, so this is transparent to
    :func:`register_wake`, manifest verification, and every other
    consumer -- the immutable :class:`~hermes_orchestrator.manifests.
    WakeEvent` shape itself is never touched. Only :meth:`render`
    differs, so the ONE message that ever reaches the thread for this
    delivery already carries the contract; nothing sends a second turn
    for it.
    """

    __slots__ = ("_inner", "_prefix")

    def __init__(self, inner: WakeEvent, prefix: str) -> None:
        self._inner = inner
        self._prefix = prefix

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def render(self, generation: int) -> str:
        return f"{self._prefix}\n\n{self._inner.render(generation)}"


class _WakeDeliveryPort(Protocol):
    """The existing wake delivery boundary this wraps, unchanged.

    Structurally identical to ``merger_turns.WakeDeliverer`` and
    ``emission.WakeDeliverer`` -- both are satisfied by an instance of
    this class without importing either module, avoiding a cycle.
    """

    async def deliver(self, project_key: str, event: WakeEvent) -> object: ...


class ContractAwareDelivery:
    """Wrap the ordinary wake delivery adapter with contract adoption.

    INFRA-200: existing threads adopt the versioned contract at their
    next real candidate intake, never from a standalone wake. This is
    the one seam every real candidate delivery already passes through --
    a brand-new admission from :class:`~hermes_orchestrator.emission.
    CandidateEmitter` and a queued release from
    :meth:`MergerTurnService.release_next_candidate` alike -- so wrapping
    it here, once, in ``build_merge_flow``, covers both without adding a
    second delivery path. When the live channel's ``contract_version``
    already matches, this is a transparent pass-through: exactly the
    caller's own event, exactly one call to the wrapped adapter, nothing
    extra recorded.

    INFRA-304 (Sol correction f522683d): the adopted body is the NEWLY
    resolved package content (:meth:`CodexMerger._contract_delivery_for`),
    not the channel's frozen pre-contract package -- otherwise a channel
    still at ``fif-1`` would "adopt" by replaying instructions that never
    carried the review contract at all. The delivered package identity is
    recorded only after the delivery is confirmed, so an interrupted
    delivery re-adopts at the next real intake rather than being marked
    done; once recorded, the very next intake is again a transparent
    pass-through, with no second nudge and no package transition. Nothing
    here ever wakes an idle thread or restarts a busy worker: adoption
    only ever rides a candidate intake that was going to be delivered
    anyway.
    """

    def __init__(self, *, merger: CodexMerger, inner: _WakeDeliveryPort) -> None:
        self._merger = merger
        self._inner = inner

    # INFRA-223: the owner-path facts live on the wrapped queue delivery;
    # expose them unchanged so the turn service sees the desktop owner
    # adapter (and its absence) through this wrapper.
    @property
    def owner_endpoint_available(self) -> bool:
        return bool(getattr(self._inner, "owner_endpoint_available", True))

    @property
    def _owner_start(self) -> object | None:
        return getattr(self._inner, "_owner_start", None)

    async def deliver(self, project_key: str, event: WakeEvent) -> object:
        channel = self._merger.read_channel(project_key)
        if (
            channel is None
            or channel.state != "ready"
            or channel.contract_version == MERGER_CONTRACT_VERSION
        ):
            return await self._inner.deliver(project_key, event)
        message, delivered_package = self._merger._contract_delivery_for(
            channel.thread_id, channel.generation
        )
        prefixed = _PrefixedWakeEvent(event, message)
        result = await self._inner.deliver(project_key, prefixed)
        if getattr(result, "delivered", False):
            thread_id = getattr(result, "thread_id", None) or channel.thread_id
            generation = getattr(result, "generation", None)
            if generation is None:
                generation = channel.generation
            self._merger.record_contract_delivered(
                project_key,
                thread_id=thread_id,
                generation=generation,
                delivered_package=delivered_package,
            )
        return result

    async def publish_pending(self, project_key: str, event: WakeEvent) -> object:
        """INFRA-404: forward the publication-only step unchanged -- it
        renders and sends nothing, so there is no contract to adopt.
        Without this forward ``MergerTurnService.publication_still_
        waits`` found no publication step on the Codex stack and
        ``MergerSession._admission_catchup``'s was inert."""

        return await self._inner.publish_pending(project_key, event)

    async def deliver_ci_repair(self, project_key: str, wake: CiRepairWake) -> object:
        """Forward a CI-repair wake to the wrapped delivery unchanged.

        CI-repair delivery (:meth:`codex_queue.CodexQueueDelivery.
        deliver_ci_repair`) is not a candidate intake -- it carries no
        ``WakeEvent`` and never reads or renders the review contract
        (see ``codex_queue._render_ci_repair``), so the contract-adoption
        seam ``deliver`` implements above does not apply here: there is
        no message to prefix and no channel package to record. This is a
        pure pass-through with the same signature and return value, so
        :class:`~hermes_orchestrator.ci_settlement.CiSettlementTick` --
        wired to this wrapper exactly like every other real caller
        (``build_merge_flow``) -- reaches
        :class:`~hermes_orchestrator.codex_queue.CodexQueueDelivery`'s
        own implementation unchanged.
        """
        return await self._inner.deliver_ci_repair(project_key, wake)
