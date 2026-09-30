"""Turn the Merger's completed review turn into durable review outcomes.

INFRA-166: after a delivered ``FABLE_*`` wake, the Codex Merger thread
reviews the candidate on its own turn and reports either the exact readable
idle line or a structured verdict. This service
is the orchestrator side of that boundary. Sol correction a9cc6d5f: the
only verdict source is an explicit ``submit_review`` submission, durably
claimed under the wake's event_id before settlement. Observation —
turn-completed notifications and startup recovery — is non-settling: it
resumes the settlement of an already-submitted document and otherwise
leaves the wake outstanding, never pulling the thread's report as a
verdict. Nothing here polls: every call is caused by a delivered wake, a
completed-turn notification, or an explicit submission.

INFRA-215 controls plan Task 2 (Task 0.5): the readable idle line is
``verdicts.IDLE_TERMINAL_REPORT``, and ``verdicts.parse_turn_report``
also accepts a Merger thread still reporting the previous generation's
exact ``BLOCKED_ON_EXTERNAL_INTAKE`` terminal token as the same idle
outcome — migration compatibility only, so nothing here needed to
change to keep settling those threads.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, cast

from hermes_orchestrator import command_names
from hermes_orchestrator.administrative_wake_delivery import (
    administratively_delivered,
)
from hermes_orchestrator.ci_window import (
    CiWindow,
    MergeWindowExhausted,
    PriorMergeFailed,
)
from hermes_orchestrator.claude_merger_delivery import (
    REDISPATCH_ALREADY_OFFERED,
    REDISPATCH_NO_SEAT_TRANSPORT,
    Redispatch,
)
from hermes_orchestrator.codex_merger import (
    MERGE_WINDOW_WAITING_EVENT,
    MERGER_GRAPH_BLOCKED_EVENT,
    MERGER_RELEASE_HELD_EVENT,
    ChannelRecoveryRefused,
    CodexMerger,
    ReviewerChannel,
    _seat_dispatch_holder,
)
from hermes_orchestrator.codex_rpc import MISSING_OWNER_ADAPTER, RpcNotification
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.coordinator_actions import (
    pending_coordinator_action as _shared_pending_coordinator_action,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.emission import wake_event_with_drift_hint
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.git import GitError, GitVerifier, WorktreeGit
from hermes_orchestrator.github import DiscoveredPull, GitHubError
from hermes_orchestrator.lead_outbox import LeadCorrection
from hermes_orchestrator.manifests import (
    REWORK_READY,
    CandidateManifest,
    ManifestError,
    WakeEvent,
    canonical_wake_status,
    manifest_digest_for,
    manifest_from_document,
    read_manifest_snapshot,
)
from hermes_orchestrator.merge import (
    MergeClient,
    StackBindingUnavailable,
    consume_admitted_binding,
    prove_stack_admission,
)
from hermes_orchestrator.project_decommission import project_is_decommissioned
from hermes_orchestrator.project_work_graph import ReviewReadiness, review_readiness
from hermes_orchestrator.review_intake import (
    AdmittedCandidate,
    CandidateAdmission,
    CandidateRejected,
    OpenPullRequestOccupied,
    PullRequestMergeabilityUnknown,
    StackAdmissionBinding,
    StackBaseUnproven,
    StackDesignationChanged,
)
from hermes_orchestrator.reviews import (
    AdvanceEvidenceConflict,
    IntegrationHeadUnresolved,
    RefusedPark,
    ReviewService,
    ReworkSettlementBlocked,
)
from hermes_orchestrator.role_packages import (
    PROVENANCE_MISSING,
    ProvenanceBlocker,
    implementer_provenance_blocker,
    implementer_provenance_blocker_in,
)
from hermes_orchestrator.seat_remedies import seat_not_bound_remedy
from hermes_orchestrator.settlement import SettlementConflict
from hermes_orchestrator.system_winddown import system_hold as _read_system_hold
from hermes_orchestrator.transport_state import (
    WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS,
    pending_wake_ids_in_release_order,
)
from hermes_orchestrator.verdicts import (
    VERDICT_MARKER_KEYS,
    CorrectionPacket,
    ReviewVerdict,
    VerdictBinding,
    VerdictError,
    normalize_verdict,
    parse_turn_report,
    settlement_ready_verdict_json,
)
from hermes_orchestrator.worktrees import CleanupBlocked, WorktreeLeases
from hermes_orchestrator.writer_roles import (
    REVIEWER_WRITER,
    canonical_writer_role,
)

TURN_COMPLETED_METHODS = frozenset({"turn/completed", "thread/turn/completed"})

# INFRA-330: ``MERGER_RELEASE_HELD_EVENT`` (journaled when a durable
# system hold refuses to admit/claim a wake) now lives in
# ``codex_merger`` -- ``register_wake`` there is the shared authoritative
# boundary that actually journals it, on the same transaction as the
# refusal. Imported here (not redefined) so this module's own
# ``release_next_candidate`` pre-check path and any legacy readers of
# this name see the identical constant.

# INFRA-312 (Sol correction ddee37b7, hardened c0ffab87): the default
# ``observe_head`` seam -- a real, ROOT-VERIFIED read of the exact
# leased worktree's HEAD, over the existing ``WorktreeGit`` boundary
# (``verified_head_sha``, never the plain ``head_sha``: the latter's
# ``git rev-parse --verify HEAD`` discovers ancestor repositories, so a
# plain directory with no ``.git`` of its own nested inside an
# unrelated ancestor repository would otherwise satisfy the HEAD check
# without being the exact leased worktree). Never raises into custody
# logic: a missing path, a path that is not a git worktree, a path
# whose discovered worktree root is not itself, or any other git
# failure all collapse to ``None`` -- "no evidence", never a
# fabricated identity.
_DEFAULT_WORKTREE_GIT = WorktreeGit()


def _default_observe_head(path: Path) -> str | None:
    try:
        return _DEFAULT_WORKTREE_GIT.verified_head_sha(path)
    except (GitError, OSError):
        return None


def _system_hold_for(database: Database) -> str | None:
    """The durable INFRA-330 hold, read fresh in its own short
    transaction. This is :class:`MergerTurnService`'s DEFAULT
    ``system_hold`` -- correct with no daemon-only wiring required --
    used only for the cheap pre-check in
    :meth:`MergerTurnService.release_next_candidate`; the AUTHORITATIVE
    check is ``codex_merger.CodexMerger.register_wake`` evaluating the
    hold on its own delivery/claim transaction's connection, which this
    helper does not touch.
    """

    with database.transaction() as connection:
        return _read_system_hold(connection)


#: INFRA-339 packet 1 (Sol correction 03f54358): journaled at most once
#: per pending decision -- see :meth:`MergerTurnService.
#: _journal_coordinator_action_held`.
MERGER_COORDINATOR_ACTION_HELD_EVENT = "coordinator_action.merger_hold"


def _pending_merger_coordinator_action_for(
    database: Database, project_key: str, issue_id: str, event_id: str
) -> str | None:
    """The pending Merger coordinator-action decision id for this exact
    work, or ``None``.

    A thin wrapper around the shared ``coordinator_actions.
    pending_coordinator_action`` (fixing ``requesting_role="merger"``)
    so a resolved, foreign, or unrelated decision never blocks this
    event.

    This is :class:`MergerTurnService`'s DEFAULT ``pending_coordinator_
    action`` reader, exactly mirroring :func:`_system_hold_for`'s
    idiom: correct with no daemon-only wiring required for a caller
    (including every existing test) that never wires this parameter.
    Production (``merge_flow.build_merge_flow``) wires an explicit
    reader instead, over its own ``database`` handle, shared with
    ``codex_queue.CodexQueueDelivery``'s own pre-check, so both consult
    the identical row through the identical shared helper.
    """

    return _shared_pending_coordinator_action(
        database,
        project_key=project_key,
        issue_id=issue_id,
        requesting_role="merger",
        work_ref=event_id,
    )


# INFRA-223 recurrence: the notifications that prove -- from the
# notification itself, never from transcript text -- that a turn is no
# longer active. A completed turn ended normally; an interrupted turn
# was cut short (e.g. an operator- or system-issued ``turn/interrupt``
# request). Both are equally definitive that nothing further will ever
# arrive for that exact turn, so both are eligible to mark an
# unverdicted outstanding wake ``stalled`` in ``handle_turn``.
TURN_INTERRUPTED_METHODS = frozenset(
    {"turn/interrupted", "thread/turn/interrupted"}
)
_TURN_ENDED_METHODS = TURN_COMPLETED_METHODS | TURN_INTERRUPTED_METHODS

#: INFRA-200: the two additive keys :func:`~hermes_orchestrator.verdicts.
#: normalize_verdict` merges into a parsed verdict's ``verdict_json`` --
#: never part of the base envelope :func:`~hermes_orchestrator.verdicts.
#: parse_verdict` itself accepts on input.
#: INFRA-361: the marker keys and the stripping helper now live in
#: :mod:`hermes_orchestrator.verdicts` alongside ``parse_verdict``
#: itself, so ``ReviewService.recover_submitted_verdict`` re-parses a
#: durable row through the IDENTICAL normalization this module's own
#: settlement uses. These names are kept as the module's existing
#: private spelling.
_VERDICT_MARKER_KEYS = VERDICT_MARKER_KEYS
_settlement_ready_verdict_json = settlement_ready_verdict_json


def _original_label_verdict_json(verdict_json: str) -> str:
    """Rebuild the reviewer's ORIGINAL document from a normalized envelope.

    Reviewer correction 7c07cccc packet 3: ``submit_review`` hands
    ``_resolve_duplicate`` the best-effort-normalized document --
    ``verdict`` collapsed to its durable value with the original
    reviewer-facing label (``REWORK_REQUIRED``, ...) retained under
    ``label``. Re-parsing that envelope after merely stripping the
    marker keys would re-derive the label from the DURABLE value and
    persist ``label = "corrections_required"``, so the identical
    ``REWORK_REQUIRED`` retry would no longer compare equal and would
    refuse as a conflict. This restores the original label as the
    ``verdict`` field (and drops the marker keys ``parse_verdict``
    rejects) so the parse produces exactly the ``verdict_json`` an
    ordinary first submission of the same document would persist.
    Anything that is not a JSON object passes through unchanged.
    """

    try:
        value = json.loads(verdict_json)
    except json.JSONDecodeError:
        return verdict_json
    if not isinstance(value, dict):
        return verdict_json
    label = value.get("label")
    filtered = {k: v for k, v in value.items() if k not in _VERDICT_MARKER_KEYS}
    if isinstance(label, str) and label:
        filtered["verdict"] = label
    return json.dumps(filtered, sort_keys=True)


def _normalize_verdict_json_best_effort(verdict_json: str) -> str:
    """Best-effort INFRA-200 normalization of a RAW incoming verdict
    document, for duplicate-identity comparison only.

    Mirrors exactly what ``parse_verdict`` computes for its own
    ``verdict_json`` output -- ``{**value, "verdict": durable, **marker}``
    -- so for any genuinely valid envelope this produces the
    byte-identical string ``parse_verdict`` (and therefore
    ``submit_review``'s persistence) will. Unlike ``parse_verdict`` it
    never raises: anything that is not a JSON object with a recognized
    string ``verdict`` field is returned unchanged, and the authoritative
    parse still owns rejecting it. Used only to compare a fresh,
    not-yet-parsed resubmission against an already-persisted
    (already-normalized) row, before the outstanding wake and immutable
    manifest are even read.
    """

    try:
        value = json.loads(verdict_json)
    except json.JSONDecodeError:
        return verdict_json
    if not isinstance(value, dict) or not isinstance(value.get("verdict"), str):
        return verdict_json
    try:
        durable, marker = normalize_verdict(value["verdict"])
    except VerdictError:
        return verdict_json
    document = {**value, "verdict": durable, **marker}
    return json.dumps(document, sort_keys=True)

# INFRA-223: the exact terminal vocabularies the orphaned-submission
# reconciliation joins against. Neither is invented here.
#
# ``wake_deliveries``: the states ``codex_merger._reviewer_is_held``
# documents as "the terminal ``completed``/``deferred``/``rejected``
# written when a verdict settles" -- the same three
# ``release_next_candidate`` names as the terminal wake write, produced by
# ``CodexMerger.complete_admitted_wake`` (``completed``) and
# ``CodexMerger.release_delivered_wake`` (``deferred``/``rejected``).
# Every other state (``pending``, ``claimed``, ``delivered``,
# ``admitted``) still holds the reviewer, so a submission bound to it is
# live by definition.
_TERMINAL_WAKE_STATES = ("completed", "deferred", "rejected")

#: The non-settling outcome of an APPROVED verdict whose admission found the
#: unresolved merged-candidate window full. A wait, not a verdict: the wake
#: stays 'delivered' and the verdict 'submitted' (see ``_settle_wake``).
MERGE_WINDOW_WAITING = "merge_window_waiting"

#: INFRA-444: the two ``TurnOutcome.kind`` values ``advance_review`` can
#: settle on. Neither is a verdict on the publication slot: 'clear'
#: evidence leaves the wake exactly 'pending' (still queued, still
#: waiting its turn), and a corrections_required finding retires the
#: wake straight from 'pending' to 'rejected' -- it never passes through
#: 'claimed'/'delivered'/'admitted', so it never held the reviewer.
ADVANCE_EVIDENCE_RECORDED = "advance_evidence_recorded"
ADVANCE_CORRECTIONS_RETURNED = "advance_corrections_returned"

#: INFRA-383 slice 2: journal events, in the ``MERGE_WINDOW_WAITING_EVENT``
#: shape (a ``wake_delivery`` aggregate, the wake's ``event_id`` as
#: correlation, once per wake). ``evidence_consumed``: the released
#: candidate's recorded 'clear' advance evidence was submitted as its
#: exact-head verdict. ``evidence_ignored``: the release went the
#: ordinary review way, and ``reason`` says why the evidence was not
#: usable. ``offer_skipped``: a waiting candidate was not offered
#: because advance-review would refuse it as stale on arrival.
ADVANCE_EVIDENCE_CONSUMED_EVENT = "advance_review.evidence_consumed"
ADVANCE_EVIDENCE_IGNORED_EVENT = "advance_review.evidence_ignored"
ADVANCE_OFFER_SKIPPED_EVENT = "advance_review.offer_skipped"

#: The notice the ordinary review wake carries when recorded advance
#: evidence could not be consumed at the slot (the wake is admitted on
#: the offer's receipt and needs a real review turn).
ADVANCE_FALLBACK_NOTICE = (
    "Review wake: this candidate's advance-review evidence could not be "
    "consumed at the publication slot; review this exact head and "
    "submit-review."
)

# ``reviews``: the only two states the codebase already calls terminal
# for a review's OWN settlement -- ``merged`` (``ReviewService.
# _settle_proven``: "this already-terminal review", and the proven-merged
# predicate ``_reconcile_settled_wake`` joins on below) and
# ``corrections_required`` (``_obsolete_wake_reason``: "this event's own
# ``reviews`` row is terminal at ``'corrections_required'``"). Everything
# else -- ``recorded``, ``merging``, ``approved``, ``blocked``,
# ``reconciliation_required``, ``stale`` -- is still in flight and is
# deliberately NOT terminal here, so the reconciliation fails closed.
# ``reviews._LIVE_STATES`` is a different question (which review owns the
# ISSUE's review slot: ``merged`` is live there while terminal here) and
# is deliberately not reused.
_TERMINAL_REVIEW_STATES = ("merged", "corrections_required")

# Sol correction 616bccca (packet 2): the in-process throttle
# :meth:`MergerTurnService.resume_graph_blocked_settlements` applies per
# project before re-reading ``project_work_graph.review_readiness`` for a
# wake it already knows is graph-blocked. Purely an efficiency guard (the
# settlement path it gates is fully idempotent either way, and the
# authoritative refusal always lives in ``CodexMerger.admit_wake`` itself)
# so it is deliberately NOT durable -- a restart's fresh
# ``MergerTurnService`` always rechecks immediately, which is exactly
# what the restart-recovery requirement needs. The 60-second cadence
# mirrors the durable sweep interval ``graph_lifecycle.reconcile`` already
# uses elsewhere in this codebase for the analogous "don't recheck a
# quiet condition on every tick" problem.
_GRAPH_BLOCKED_RECHECK_INTERVAL = timedelta(seconds=60)


class RpcRequester(Protocol):
    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]: ...


class ThreadReportSource(Protocol):
    """Read the latest completed agent report of one thread."""

    async def latest_report(self, thread_id: str) -> str | None: ...


class WakeDeliverer(Protocol):
    """The existing queue delivery boundary (``codex queue`` only).

    INFRA-221: releasing a queued candidate is not a new transport — it
    is the very same ``CodexQueueDelivery.deliver`` the emitter uses, so
    a released candidate is registered, claimed, rendered, and recorded
    exactly like a freshly emitted one.
    """

    async def deliver(self, project_key: str, event: WakeEvent) -> object: ...


class CorrectionSink(Protocol):
    def deliver(
        self,
        issue_id: str,
        packets: tuple[CorrectionPacket, ...],
        *,
        source: str = ...,
    ) -> object: ...

    def notify(self, correction: LeadCorrection) -> None:
        """Signal subscribers for an already-committed correction, once.

        INFRA-222 reopen: the rework settlement's canonical outbox
        insert runs through ``ReviewService.record_verdict_in`` (on
        ``MergerTurnService``'s own atomic transaction), so this
        service's own post-commit step notifies the SAME outbox
        instance directly rather than re-delivering.
        """
        ...

    def authorized_rework(
        self, project_key: str, candidate: CandidateManifest, packet: CorrectionPacket
    ) -> str | None: ...


class CodexThreadReports:
    """Read the last agent message of a thread's last turn, paginated.

    INFRA-187: ``thread/read`` with ``includeTurns: True`` hydrates the
    entire rollout history in one response -- for a long-lived Merger
    thread (189 turns observed) that response exceeded ``codex_rpc.
    _MAX_LINE_BYTES`` (1 MiB) and failed the connection with "codex
    protocol violation: oversized JSONL line". The schema itself says
    full-history hydration is deprecated for paginated threads ("prefer
    a metadata-only read and page with ``thread/turns/list`` and
    ``thread/items/list``"). This reads metadata only, then the single
    newest turn (``thread/turns/list``, descending, ``limit: 1`` --
    the App Server's own default page order, so no oldest-first scan
    is ever needed), then that turn's items (``thread/items/list``,
    paginated by ``turnId``). Any oversize/protocol failure still
    surfaces as the existing ``CodexUnavailable``/``CodexRequestFailed``
    from the RPC layer -- never as a verdict.

    The item shape follows the App Server v2 thread payload: an
    ``agentMessage`` item carries ``text``. Anything else is treated as
    no report, never as a verdict.
    """

    def __init__(self, rpc: RpcRequester, *, timeout: float = 60.0) -> None:
        if timeout <= 0:
            raise ValueError("request timeout must be positive")
        self._rpc = rpc
        self._timeout = timeout

    async def latest_report(self, thread_id: str) -> str | None:
        metadata = await self._rpc.request(
            "thread/read",
            {"threadId": thread_id, "includeTurns": False},
            self._timeout,
        )
        thread = metadata.get("thread")
        if not isinstance(thread, dict):
            return None
        turns_result = await self._rpc.request(
            "thread/turns/list",
            {"threadId": thread_id, "limit": 1, "sortDirection": "desc"},
            self._timeout,
        )
        turns = turns_result.get("data")
        if not isinstance(turns, list) or not turns:
            return None
        last = turns[0]
        if not isinstance(last, dict):
            return None
        if last.get("status") not in (None, "completed"):
            return None
        turn_id = last.get("id")
        if not isinstance(turn_id, str) or not turn_id:
            return None
        entries: list[Any] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"threadId": thread_id, "turnId": turn_id}
            if cursor is not None:
                params["cursor"] = cursor
            items_result = await self._rpc.request(
                "thread/items/list", params, self._timeout
            )
            data = items_result.get("data")
            if isinstance(data, list):
                entries.extend(data)
            cursor = items_result.get("nextCursor")
            if not isinstance(cursor, str) or not cursor:
                break
        for entry in reversed(entries):
            item = entry.get("item") if isinstance(entry, dict) else None
            if isinstance(item, dict) and item.get("type") == "agentMessage":
                text = item.get("text")
                return text if isinstance(text, str) and text.strip() else None
        return None


@dataclass(frozen=True, slots=True)
class TurnOutcome:
    """Bounded result of handling one project's Merger turn."""

    project_key: str
    kind: str
    event_id: str | None
    issue_id: str | None
    reason: str
    review_id: str | None = None
    merge_sha: str | None = None


#: INFRA-497: the outcomes of :meth:`MergerTurnService.
#: reoffer_refused_merge_park`.
PARK_REOFFERED = "reoffered"
PARK_ALREADY_OFFERED = "already_offered"
#: No ready channel, or the channel's seat is unbound/stale: bind one.
PARK_NO_REVIEWER = "no_reviewer_binding"
#: The Reviewer that approved the park still holds the channel, so
#: ``merge-settle --review`` reopens the park itself; nothing to offer.
PARK_NOT_REPLACED = "not_replaced"
#: The project's reviewer is not a seat (the Codex App-Server
#: transport): no packet can carry the offer, so the clearing command is
#: the current Reviewer's own ``submit-review``.
PARK_NOT_OFFERABLE = "not_offerable"
#: The review is no longer a ``merge_refused`` park (a race with its own
#: clearing): nothing to clear.
PARK_NOT_PARKED = "not_parked"


@dataclass(frozen=True, slots=True)
class ParkReoffer:
    """INFRA-497: what re-offering a ``merge_refused`` park whose
    approving Reviewer was replaced did. ``outcome`` is one of the
    ``PARK_*`` values above; ``clearing_command`` is set for every
    outcome an agent must act on (``no_reviewer_binding``,
    ``not_replaced``, ``not_offerable``)."""

    outcome: str
    thread_id: str | None = None
    generation: int | None = None
    dispatch_key: str | None = None
    clearing_command: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "thread_id": self.thread_id,
            "generation": self.generation,
            "dispatch_key": self.dispatch_key,
            "clearing_command": self.clearing_command,
        }


def _merge_settle_command(project_key: str, review_id: str) -> str:
    return command_names.render(
        "merge-settle", "--project", project_key, "--review", review_id
    )


@dataclass(frozen=True, slots=True)
class RetryResult:
    """Bounded result of one live retry of a single stalled wake.

    Sol correction 538f1b4e: a supported retry must actually re-deliver
    the exact wake through the existing queue path, not merely reset its
    row. ``retried`` is true iff the CAS from ``'stalled'`` to
    ``'pending'`` applied (idempotent -- a second call for the same wake
    once it is no longer ``'stalled'`` returns ``retried=False`` with no
    further write). ``delivered`` is true only when the SAME delivery
    adapter :meth:`MergerTurnService.release_next_candidate` uses
    actually rendered this exact wake into the reviewer thread; when the
    reviewer is held by another candidate the CAS still applies (the
    wake is durably queued again) but ``delivered`` is false and
    ``reason`` names why, exactly mirroring the delivery adapter's own
    ``reason`` for a queued release.
    """

    event_id: str
    issue_id: str | None
    retried: bool
    delivered: bool
    reason: str


@dataclass(frozen=True, slots=True)
class RedeliveryResult:
    """Bounded result of one live redelivery of a ``'pending'`` wake whose
    owner-start failed before it was ever bound to a thread/generation.

    INFRA-187: ``OwnerTurnStarter.start`` can return ``owner_not_found``
    -- or any other owner-start failure -- BEFORE
    ``CodexQueueDelivery.deliver`` ever binds the wake's
    ``thread_id``/``generation`` (``record_wake_attempt_failed`` resets
    the row to ``'pending'`` without touching those columns). Unlike a
    stalled wake, such a row satisfies neither :meth:`MergerTurnService.
    outstanding_wake` (admitted/delivered only) nor
    :meth:`MergerTurnService.stalled_wakes` (``'stalled'`` only), so it is
    invisible to every existing retry path. ``redelivered`` is true iff a
    delivery attempt was actually made through the exact same
    :class:`WakeDeliverer` adapter :meth:`MergerTurnService.
    release_next_candidate` uses (idempotent: a wake with no matching
    unbound-pending row -- already redelivered, already bound elsewhere,
    or genuinely absent -- never reaches this point and a second call is
    a pure no-op); ``delivered`` is true only when that attempt actually
    rendered the wake into the reviewer thread. When the project's
    one-candidate ordering would be violated (the reviewer is currently
    held, or an older pending wake for the SAME project would otherwise
    be skipped past), ``redelivered`` is false and ``reason`` names why,
    with no delivery attempt made at all -- the newer wake is never
    delivered ahead of an older one.
    """

    event_id: str
    issue_id: str | None
    redelivered: bool
    delivered: bool
    reason: str


#: INFRA-283: the stages :meth:`MergerTurnService.advance_owned_wake`
#: derives from the durable ``wake_deliveries`` row.
WAKE_STAGE_DELIVER = "deliver"
WAKE_STAGE_RECONCILE_RECEIPT = "reconcile_receipt"
WAKE_STAGE_AWAIT_SUBMISSION = "await_submission"
WAKE_STAGE_SETTLE = "settle"
WAKE_STAGE_RETRY = "retry"
WAKE_STAGE_NONE = "none"

#: INFRA-283: ``WakeStepOutcome.action`` values. ``refused`` wrote
#: nothing at all. ``wait`` wrote nothing to the wake's rows; a delivery
#: held, graph-blocked or awaiting a coordinator decision still journals
#: that transition's own deduplicated diagnostic (and may renew a stale
#: review binding), exactly as the release pass always has. Every other
#: action is the delegated transition's own, with that transition's own
#: events; the step journals nothing of its own.
WAKE_ACTION_WAIT = "wait"
WAKE_ACTION_REFUSED = "refused"
WAKE_ACTION_FAILED = "failed"
WAKE_ACTION_RELEASED = "released"
WAKE_ACTION_ADMITTED = "admitted"
WAKE_ACTION_REOFFERED = "reoffered"
WAKE_ACTION_SETTLED = "settled"
WAKE_ACTION_RETRIED = "retried"


@dataclass(frozen=True, slots=True)
class WakeStepExpectation:
    """INFRA-283: what the caller of :meth:`MergerTurnService.
    advance_owned_wake` read the wake as. Every field that is set must
    equal the durable row before the step writes anything; ``None``
    fields are not checked. ``thread_id``/``generation`` are compared
    only against a row that carries a binding."""

    state: str | None = None
    candidate_sha: str | None = None
    thread_id: str | None = None
    generation: int | None = None


@dataclass(frozen=True, slots=True)
class WakeStepOutcome:
    """INFRA-283: what one :meth:`MergerTurnService.advance_owned_wake`
    call did. ``stage`` is the durable stage it derived, ``action`` what
    it did about it (``WAKE_ACTION_*``), ``reason`` the delegated
    transition's own reason (or the wait/refusal reason), and ``result``
    the delegated method's own return value verbatim (``ReleaseOutcome``,
    ``ReleaseSkipped``, ``TurnOutcome``, ``RetryResult``, a dispatch key,
    or the exception a release raised) for a caller that reports it in
    its existing shape."""

    event_id: str
    stage: str
    action: str
    reason: str | None = None
    result: object | None = None


#: The one optional method a seat-packet delivery offers and an
#: owner-driven (App-Server) delivery does not -- see
#: :func:`reconcile_delivery_admission`.
_RECONCILE_DISPATCHED_ADMISSION = "reconcile_dispatched_admission"


async def reconcile_delivery_admission(
    delivery: object, project_key: str, event_id: str
) -> bool | None:
    """Commit the ``channel_receipt`` admission for ``event_id`` through
    ``delivery``'s own ``reconcile_dispatched_admission`` when its seat
    has durably fetched the dispatched packet (INFRA-393 design section
    (c) O3). ``True`` when this call committed it, ``False`` when there
    was nothing to commit yet, ``None`` when the delivery has no
    channel-receipt admission at all (an owner-driven runtime, whose
    admission proof is its own App-Server turn).

    INFRA-393 (critique M1): the only tolerated failure is the lookup of
    this exact method name on a delivery that does not define it (the
    multi-runtime proxy resolves the project's delivery only once it is
    called); anything else -- a real attribute error raised INSIDE the
    delivery included -- propagates. ``merger_session.
    reconcile_dispatched_admission`` is this, for a ``MergeFlow``.
    """

    method = getattr(delivery, _RECONCILE_DISPATCHED_ADMISSION, None)
    if method is None:
        return None
    try:
        return bool(await method(project_key, event_id))
    except AttributeError as error:
        if getattr(error, "name", None) != _RECONCILE_DISPATCHED_ADMISSION:
            raise
        return None


#: INFRA-404: the delivery reason meaning "this candidate's pull request
#: cannot be created yet because another pull request holds the one open
#: slot" (``publication_pending:`` + the publisher's own reason).
PUBLICATION_SLOT_OCCUPIED = "publication_pending:open_pull_request_occupied"

#: INFRA-404: how many pending wakes one release pass tries while looking
#: past an occupied head for the candidate that owns the open pull request.
RELEASE_WALK_LIMIT = 10


def _owner_also_waits(from_owner: bool, reason: object) -> bool:
    """INFRA-447 correction: True when the wake the owner-first jump
    reached could not publish either, so its answer is ADVISORY and the
    release pass keeps walking instead of ending on it.

    Reaching the owner is not the same as the owner being publishable.
    Its publication can answer anything a publication answers -- a
    second pull request at that exact head (ambiguous discovery), a
    competing claim, a GitHub 5xx, a terminal refusal. Every one of
    those is a ``publication_pending:``/``publication_refused:`` reason,
    none of them is :data:`PUBLICATION_SLOT_OCCUPIED`, and treating one
    as the pass's own outcome ended the pass AND made
    :meth:`MergerTurnService.publication_still_waits` answer ``False``
    while the one slot was still held -- which is exactly the indefinite
    once-per-catch-up-interval App Server session this issue exists to
    stop. The slot is still held, so the honest move is to try the next
    pending wake.

    Only the owner's answers are advisory: an ordinary walk candidate
    keeps ending the pass exactly as INFRA-404 wrote it. And a
    SUCCESSFUL owner (``reason`` carrying no ``publication_`` prefix --
    it adopted its pull request and was delivered) is still returned, so
    the fix is on the reason, never on ``from_owner`` alone.
    """

    return from_owner and isinstance(reason, str) and reason.startswith("publication_")


@dataclass(frozen=True, slots=True)
class ReleaseSkipped:
    """:meth:`MergerTurnService.release_next_candidate` refused to
    attempt a delivery because the caller pinned an exact candidate
    identity (``expected_event_id``) that this call's own,
    transaction-current :meth:`CodexMerger.next_releasable_candidate`
    read no longer matches -- ``actual_event_id`` is ``None`` when
    nothing is releasable at all now, or the differing event's id
    otherwise. Sol correction c90233bb: a caller that journals delivery
    causation from a SEPARATE, earlier eligibility read must never
    attribute this outcome to ``expected_event_id`` -- nothing was
    written to ``wake_deliveries`` and no delivery was attempted for
    either identity.
    """

    reason: str
    expected_event_id: str
    actual_event_id: str | None


@dataclass(frozen=True, slots=True)
class ReleaseBlocked:
    """INFRA-283: the release of exactly ``event_id`` was not attempted
    because ``reason`` keeps it from being delivered now --
    ``coordinator_action_pending`` (a pending Merger coordinator action
    for this exact event), ``system_held`` (the system hold) or
    ``graph_blocked`` (the review admission graph). Nothing was written
    to ``wake_deliveries``; the refusal's own deduplicated journal entry
    is the only write. :meth:`MergerTurnService.release_next_candidate`
    returns it only to a ``step_over=False`` caller."""

    event_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class ReleaseOutcome:
    """Bounded outcome of the ONE candidate :meth:`MergerTurnService.
    release_next_candidate` actually attempted to release.

    ``event_id`` is that candidate's identity -- the exact one a caller
    must journal as "the candidate attempted/released", never a
    separately-read eligibility candidate that may have been superseded
    by the time this call ran. ``delivered``/``reason`` mirror the
    underlying delivery adapter's own outcome (e.g.
    ``codex_queue.QueueDeliveryResult``) so existing callers can keep
    reading them directly; ``result`` is that adapter's own return value
    verbatim, for a caller that needs more than the summary fields.
    """

    event_id: str
    delivered: bool
    reason: str
    result: object


def _append_successor_provenance_in(
    connection: Any,
    *,
    project_key: str,
    issue_id: str,
    predecessor_sha: str,
    successor_sha: str,
    successor_event_id: str,
) -> None:
    """INFRA-293 (Sol fdcbbeb4 C03): append the reviewer-fix successor's
    provenance row from its exact predecessor's, when the successor has
    none yet and the predecessor's implementer identity is complete. Never
    overwrites an existing successor row and never invents identity: a
    missing or partial predecessor leaves the successor rowless, and the
    gate that follows refuses it."""

    existing = connection.execute(
        "SELECT 1 FROM candidate_provenance WHERE project_key = ? "
        "AND issue_id = ? AND candidate_sha = ?",
        (project_key, issue_id, successor_sha),
    ).fetchone()
    if existing is not None:
        return
    if (
        implementer_provenance_blocker_in(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            candidate_sha=predecessor_sha,
        )
        is not None
    ):
        return
    predecessor = connection.execute(
        "SELECT * FROM candidate_provenance WHERE project_key = ? "
        "AND issue_id = ? AND candidate_sha = ?",
        (project_key, issue_id, predecessor_sha),
    ).fetchone()
    if predecessor is None:
        return
    connection.execute(
        "INSERT INTO candidate_provenance("
        "project_key, issue_id, candidate_sha, event_id, "
        "implementer_seat_id, implementer_generation, "
        "implementer_package_hash, merger_thread_id, merger_generation, "
        "merger_package_hash, software_revision, policy_hash, "
        "experiment_id, variant_id, capture_state, captured_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            project_key,
            issue_id,
            successor_sha,
            successor_event_id,
            predecessor["implementer_seat_id"],
            predecessor["implementer_generation"],
            predecessor["implementer_package_hash"],
            predecessor["merger_thread_id"],
            predecessor["merger_generation"],
            predecessor["merger_package_hash"],
            predecessor["software_revision"],
            predecessor["policy_hash"],
            predecessor["experiment_id"],
            predecessor["variant_id"],
            predecessor["capture_state"],
            datetime.now(UTC).isoformat(),
        ),
    )


class SubmissionRejected(ValueError):
    """An explicit Sol submission that fails closed with no side effects."""


class ProvenanceSubmissionRejected(SubmissionRejected):
    """INFRA-293: the submission names a candidate whose immutable
    implementer provenance is partial; carries the typed blocker."""

    def __init__(self, blocker: ProvenanceBlocker) -> None:
        super().__init__(blocker.detail)
        self.blocker = blocker

    @property
    def reason_code(self) -> str:
        return self.blocker.reason_code

    @property
    def detail(self) -> str:
        return self.blocker.detail


class SelfReviewSubmissionRejected(SubmissionRejected):
    """INFRA-393 design section (c) O6: the submission's reviewing
    channel is the exact cell or session that implemented this
    candidate -- the reviewing seat must remain independent of the seat
    that built the candidate (the issue's own out-of-scope invariant),
    checked here, at submit time, beside the provenance gate. Zero
    writes: raised before any persistence in :meth:`MergerTurnService.
    submit_review`.
    """

    reason_code = "self_review_refused"

    def __init__(self) -> None:
        super().__init__(
            "self_review_refused: the reviewing seat is the exact cell "
            "or session that implemented this candidate"
        )


class _CoupledLeaseAdvanceRefused(Exception):
    """INFRA-312 internal signal only: the reviewer-fix successor's coupled
    worktree lease could not be advanced. Raised strictly inside
    ``_advance_wake_to_reviewer_fix_successor``'s own transaction so the
    surrounding ``with self._database.transaction()`` rolls back the wake
    rewrite too, and caught immediately outside that ``with`` block so the
    caller sees the ordinary ``None`` refusal with zero writes -- never a
    propagating exception.
    """


@dataclass(frozen=True, slots=True)
class _Submission:
    """One durable exactly-once row of the submitted_verdicts table."""

    event_id: str
    project_key: str
    issue_id: str
    candidate_sha: str
    reviewed_thread_id: str
    reviewed_generation: int
    verdict_json: str
    state: str
    result_json: str | None


def _submission_binding_is_live(
    channel: ReviewerChannel | None, submitted: _Submission
) -> bool:
    """True iff ``submitted``'s reviewed thread and generation are still
    exactly the project's live READY reviewer channel.

    Sol correction 743338e2's settlement fence, as one shared predicate.
    A persisted verdict may settle only while this holds
    (:meth:`MergerTurnService._settle_wake`, whose refusal is the
    non-settling ``stale_submission`` outcome), and INFRA-397's re-offer
    (:meth:`MergerTurnService.reoffer_stale_admitted_wake`) fires on
    exactly its negation -- so the two can never disagree about which
    seat a submission belongs to. Never a second copy of the comparison.
    """

    return (
        channel is not None
        and channel.state == "ready"
        and channel.thread_id == submitted.reviewed_thread_id
        and channel.generation == submitted.reviewed_generation
    )


def _outcome_to_json(outcome: TurnOutcome) -> str:
    return json.dumps(
        {
            "project_key": outcome.project_key,
            "kind": outcome.kind,
            "event_id": outcome.event_id,
            "issue_id": outcome.issue_id,
            "reason": outcome.reason,
            "review_id": outcome.review_id,
            "merge_sha": outcome.merge_sha,
        },
        sort_keys=True,
    )


def _outcome_from_json(text: str) -> TurnOutcome:
    value = json.loads(text)
    return TurnOutcome(
        project_key=str(value["project_key"]),
        kind=str(value["kind"]),
        event_id=value["event_id"],
        issue_id=value["issue_id"],
        reason=str(value["reason"]),
        review_id=value["review_id"],
        merge_sha=value["merge_sha"],
    )


#: INFRA-420: the settled result kind of a verdict whose candidate was
#: replaced by a descendant before it could merge. Not a new verdict STATE:
#: the row goes ``submitted -> settled`` through the same compare-and-set
#: every settlement uses, so no reader of ``state = 'submitted'`` (the seat
#: re-drive, ``resume_graph_blocked_settlements``, ``has_pending_submission``)
#: can ever select it again.
SUPERSEDED_BY_DESCENDANT = "superseded_by_descendant"


def retire_superseded_submission(
    connection: Any,
    *,
    project_key: str,
    event_id: str,
    issue_id: str,
    superseded_sha: str,
    replacement_sha: str,
    now: str,
) -> bool:
    """Settle the still-``submitted`` verdict of a superseded candidate.

    INFRA-420: ``candidate submit`` of a descendant retires its ancestor's
    wake; an ancestor APPROVED but not merged (waiting for the merge window)
    still owns a ``submitted`` verdict the periodic re-drive would settle --
    merging under an approval that never saw the descendant's commits. This
    is :meth:`MergerTurnService._record_settled_in`'s exact write (same CAS
    on ``state = 'submitted'``, same ``result_json`` shape) with the
    non-merging kind :data:`SUPERSEDED_BY_DESCENDANT`, run on the CALLER's
    connection so it commits with the wake retirement and the writer return.
    ``True`` iff this call settled the row; an already-settled row is left
    exactly as it was.
    """

    outcome = TurnOutcome(
        project_key,
        SUPERSEDED_BY_DESCENDANT,
        event_id,
        issue_id,
        f"candidate {superseded_sha} was superseded by its descendant "
        f"{replacement_sha} before it merged; this verdict never reviewed "
        "the descendant's commits and settles nothing",
    )
    cursor = connection.execute(
        "UPDATE submitted_verdicts SET state = 'settled', result_json = ?, "
        "updated_at = ? WHERE project_key = ? AND event_id = ? "
        "AND state = 'submitted'",
        (_outcome_to_json(outcome), now, project_key, event_id),
    )
    return cursor.rowcount == 1


def _approval_ineligibility_reason(
    discovered: DiscoveredPull | None, project: ProjectConfig
) -> str | None:
    """``None`` when GitHub proves an approval-eligible pull; else why not.

    Sol correction 6e1bfe60 (INFRA-217, Important): a *discovered* pull is
    not automatically an *eligible* one. Before this correction, a
    closed-unmerged exact-head pull was still returned by discovery, and
    the only rejection test was ``discovered is None`` — so a closed
    pull's approval was persisted here and rejected only later by the
    merge driver, consuming the wake and forcing a corrected retry to
    conflict with the stale submission. This predicate is the single
    source of truth for approval eligibility, applied identically at both
    call sites (``submit_review`` before any persistence, and
    ``_settle_wake`` before any review/settlement/wake-terminal write):
    eligible means GitHub proved exactly one same-repository pull at the
    reviewed branch and SHA, whose head repository is also the project
    repository (no foreign fork slip-through), that targets the
    project's integration branch (no wrong-base slip-through), and that
    is either still open or already merged — closed-unmerged is
    INELIGIBLE. Head branch and head SHA are already exact by
    construction of ``discover_pull_request``'s query and need no
    re-check here.
    """

    if discovered is None:
        return (
            "approval requires a pull request at the exact reviewed head; "
            "none was discovered on GitHub"
        )
    if (
        discovered.repository != project.github_repo
        or discovered.head_repository != project.github_repo
    ):
        return (
            "approval requires a same-repository pull request; the "
            "discovered pull's repository or head repository is not the "
            "project repository"
        )
    if discovered.base_ref != project.integration_branch:
        return (
            "approval requires a pull request targeting the project's "
            "integration branch; the discovered pull targets a different "
            "base"
        )
    if discovered.state != "open" and not discovered.merged:
        return (
            "approval requires an open or already-merged pull request; "
            "the discovered pull is closed and unmerged"
        )
    return None


#: Sol correction 23a25779 packet 1: the two self-resolving windows a
#: stack-member approval can hit -- the aggregate PR's head is mid-
#: publication (``aggregate-pr prepare`` journalled, the push landed, the
#: ``stack`` record has not), or GitHub has not recomputed mergeability.
#: Neither is a defect in the candidate, so neither may consume its wake.
_STACK_TRANSIENT = (StackBaseUnproven, PullRequestMergeabilityUnknown)


class MergerTurnService:
    """Admit the delivered wake and settle the submitted verdict, once."""

    def __init__(
        self,
        *,
        database: Database,
        projects: Mapping[str, ProjectConfig],
        merger: CodexMerger,
        admission: CandidateAdmission,
        reviews: ReviewService,
        reports: ThreadReportSource,
        github: MergeClient,
        lead: CorrectionSink,
        window: CiWindow,
        manifest_root: Path,
        now: Callable[[], datetime] | None = None,
        delivery: WakeDeliverer | None = None,
        observe_head: Callable[[Path], str | None] | None = None,
        system_hold: Callable[[], str | None] | None = None,
        pending_coordinator_action: (
            Callable[[str, str, str], str | None] | None
        ) = None,
        git: GitVerifier | None = None,
    ) -> None:
        # Sol correction (packet 1/3): the atomic rework settlement this
        # service drives (``_settle_rework_in_one_transaction``) commits
        # the canonical correction on the SAME connection as the review,
        # the lease return, the submission, and the wake -- there is no
        # separate, later transaction left to run a non-transactional
        # ``deliver`` fallback in. The live settlement contract REQUIRES
        # the transactional port with no silent fallback here; a
        # ``reviews`` wired with only a ``deliver``-only lead port is
        # refused at construction rather than settling a rework with a
        # correction that was never actually journaled atomically.
        if not reviews.lead_supports_transactional_delivery:
            raise ValueError(
                "MergerTurnService requires a review service wired with "
                "a transactional lead correction port (deliver_in/notify); "
                "a deliver-only port cannot settle rework atomically"
            )
        self._database = database
        self._window = window
        # INFRA-221: the wake path used to release the next durably
        # queued candidate once the current verdict settles. Optional so a
        # caller that has not wired delivery keeps today's behavior: the
        # gate still holds later candidates queued, they are simply
        # released at the next boundary that does have it.
        self._delivery = delivery
        self._projects = dict(projects)
        self._merger = merger
        self._admission = admission
        self._reviews = reviews
        self._reports = reports
        self._github = github
        self._lead = lead
        self._manifest_root = manifest_root
        self._now = now or (lambda: datetime.now(UTC))
        self._events = EventStore(self._database)
        # INFRA-444: the local git reader :meth:`advance_review`'s
        # 'clear' path uses to refuse evidence that would already be
        # stale on arrival (``ReviewService.
        # advance_evidence_staleness_reason``). Defaults to a real
        # ``GitVerifier``; tests inject one over a fake runner (the SAME
        # fake every other git read already uses) so the probe is
        # exercised without a real subprocess.
        self._git = git if git is not None else GitVerifier()
        # INFRA-312 (Sol correction ddee37b7): the injected real-HEAD-
        # of-the-leased-worktree seam every coupled lease advance
        # (:meth:`_advance_coupled_lease_for_reviewer_fix_in`) now proves
        # against before advancing custody, rather than substituting the
        # candidate sha it is trying to prove. Defaults to a real reader
        # over ``WorktreeGit``; ``merge_flow.build_merge_flow`` wires the
        # SAME production reader explicitly.
        self.observe_head: Callable[[Path], str | None] = (
            observe_head or _default_observe_head
        )
        # INFRA-584 (N1): projects whose LAST release pass ended with
        # every candidate it reached waiting on the occupied publication
        # slot -- the only pass INFRA-383 offered from. Set by
        # :meth:`release_next_candidate`, read and cleared by the next
        # :meth:`offer_queued_reviews`: at a cap of 1 the gated offer walk
        # runs only right after such a pass, so it inherits that pass's
        # own pacing. Process memory, like the seat driver's pacing.
        self._slot_waited: set[str] = set()
        # INFRA-222 reopen (Sol correction): the sol -> fable rework
        # writer return is now owned entirely by ``ReviewService`` (see
        # its own ``lease_transfer``, exercised inside
        # ``record_verdict_in``) -- this service performs NO writer
        # return of its own, and carries no duplicate lease-transfer
        # ownership of its own any more; the now-unused ``lease_transfer``
        # kwarg/attribute was removed.
        # INFRA-330 correction: defaults to a REAL read of the durable
        # hold against this service's own database -- ``None`` no longer
        # means "never held"; it means "use the default reader". This is
        # only ever a cheap PRE-check (:meth:`release_next_candidate`);
        # the authoritative refusal lives in ``codex_merger.CodexMerger.
        # register_wake`` itself (evaluated on its own delivery/claim
        # transaction), so ``build_merge_flow``/``_open_merge_flow``
        # composition needs no special wiring to be correct -- daemon
        # wiring via :meth:`set_system_hold` is now redundant, kept only
        # for tests and any caller that wants an injected reader (e.g. a
        # single already-open connection). Already-authorized settlement
        # (:meth:`reconcile_orphaned_submissions`, ``ReviewService.
        # resume_settlements``) is never fenced by it.
        self._system_hold = system_hold or (lambda: _system_hold_for(self._database))
        # INFRA-339 packet 1 (Sol correction 03f54358): the exact-
        # dependency pre-check consulted by :meth:`release_next_
        # candidate` (before releasing the next queued candidate) and
        # :meth:`_settle_wake` (before settling an outstanding one) --
        # ``None`` (the default) reads fresh against this service's own
        # database, exactly like ``system_hold`` above;
        # ``merge_flow.build_merge_flow`` wires the SAME reader
        # ``codex_queue.CodexQueueDelivery`` consults, so both pre-
        # checks and the delivery adapter's own gate see one identical
        # row.
        def _default_pending_coordinator_action(
            project_key: str, issue_id: str, event_id: str
        ) -> str | None:
            return _pending_merger_coordinator_action_for(
                self._database, project_key, issue_id, event_id
            )

        self._pending_coordinator_action = (
            pending_coordinator_action or _default_pending_coordinator_action
        )
        # Sol correction 616bccca (packet 2): in-process only, per project
        # -- see :data:`_GRAPH_BLOCKED_RECHECK_INTERVAL` and
        # :meth:`resume_graph_blocked_settlements`.
        self._graph_blocked_recheck_at: dict[str, datetime] = {}

    def set_system_hold(self, system_hold: Callable[[], str | None] | None) -> None:
        """Override (or reset to the default) the INFRA-330 pre-check
        reader after construction.

        The default (a fresh read against this service's own database)
        is already correct for every composition path; this setter
        exists for tests that want a specific injected reader and for
        backward compatibility with the daemon's explicit wiring in
        ``cli.py``. Passing ``None`` restores the default reader rather
        than disabling the pre-check -- the pre-check is only ever an
        optimization, never the authority (``register_wake`` is), so
        there is no way to disable it, and none is needed.
        """

        self._system_hold = system_hold or (lambda: _system_hold_for(self._database))

    def outstanding_wake(self, project_key: str) -> tuple[WakeEvent, str] | None:
        """The project's admitted wake, else its oldest delivered wake.

        INFRA-216 rework R2: before a candidate row is returned, any
        admitted or delivered wake whose review is durably proven merged
        AND whose merge settlement is durably settled is first reconciled
        to ``'completed'`` -- exactly the terminal vocabulary
        ``complete_admitted_wake`` writes for a cleanly settled wake (see
        ``_settle_wake``/``_record_settled``). Without this, a wake whose
        review was driven to completion but never transitioned (crash
        after settlement, an externally reconciled merge, or a settlement
        resumed by ``resume_settlements`` without its wake row catching
        up) would permanently mask the genuinely outstanding wake behind
        it: ``handle_turn`` would keep selecting the dead row and report
        ``awaiting_submission`` forever. The predicate is exact and
        fail-closed, joined on the wake's own identity -- ``project_key``,
        ``event_id``, and ``candidate_sha`` -- against the ``reviews`` row
        for that event (``state = 'merged'``) and the ``merge_settlements``
        row for that event (``state = 'settled'``); anything ambiguous or
        missing leaves the row untouched and selection is unchanged.
        Reconciled rows are skipped in the same pass, so the next
        genuinely outstanding wake surfaces without a second call.

        INFRA-218 S2: a second, independent retirement reason runs in the
        same scan, mirroring the shape above exactly -- ``_reconcile_
        superseded_wake`` retires an OBSOLETE older wake for the SAME
        issue (unreviewed, or reviewed with corrections and no longer
        live) once a strictly newer wake for that issue carries a
        candidate SHA proven -- via ``ReviewService.
        is_descendant_candidate`` -- to be a git descendant of the older
        wake's ``candidate_sha``. Different issues never supersede each
        other, a wake with a live submitted/settling verdict is never
        retired, and the newest wake for an issue has no newer row to be
        superseded by, so it is never retired either. Skipped rows are
        the same terminal ``'completed'`` vocabulary written above, so
        the surviving newest wake for the issue surfaces in this same
        pass without a second call.

        INFRA-223 recurrence: the RETURN below is deliberately limited to
        exactly ``'admitted'``/``'delivered'`` and must stay that way --
        a wake ``_mark_wake_stalled`` moved to ``'stalled'`` is NEVER
        outstanding here, which is precisely what lets
        ``MergerSession.review_active`` see it as no longer live. The
        ``'pending'``/``'publication_refused'`` reconciliation pass just
        below is scan-only: it retires rows, it never returns one, so
        this invariant is unaffected.

        INFRA-381 correction e60dcbc8 packet 1: the SAME descendant-
        supersession check now also runs over ``'pending'`` (queued,
        never yet delivered) and ``'publication_refused'`` (INFRA-381's
        own exact-wake terminal disposition for a durably refused
        candidate pull request) rows for each project, called from
        every existing caller of this method with no new entry point --
        ``handle_turn``/``recover_outstanding`` call it directly, and
        ``MergerSession._project_review_active``/``review_active`` call
        it as their own live-work check before
        ``CodexMerger.next_releasable_candidate``'s FIFO read ever runs.
        Before this, ``_reconcile_superseded_wake`` only ever considered
        an ``'admitted'``/``'delivered'`` older row, so a stale candidate
        that was never delivered at all (still queued behind another
        issue's turn) or one permanently refused publication sat in
        front of a corrected, proven-descendant resubmission for the
        SAME issue forever -- ``next_releasable_candidate`` always picks
        the OLDEST ``'pending'`` row, with no notion of "this one is
        already obsolete". Retirement here is the identity-bound
        descendant proof already established for INFRA-218 S2, never an
        arbitrary skip: an unrelated older pending wake (a different
        issue, or one with no proven newer descendant) is left exactly
        as it is and stays the FIFO's own next candidate. Neither state
        is ever returned as "the" outstanding wake -- only retired past,
        exactly like the settlement reconciliation beside it.
        """

        # A crash or manual recovery can leave an already-settled candidate
        # in the delivery queue.  Retire it before asking which review is
        # current; sending it to Sol again cannot change the proven merge.
        # INFRA-381 correction e60dcbc8 packet 1: also reconciles
        # 'publication_refused' rows here (a durably refused candidate
        # pull request is exactly as reconcilable/supersedable as a
        # never-delivered pending one -- see the docstring above).
        for queued_state in ("pending", "publication_refused"):
            queued = self._database.execute(
                "SELECT status, issue_id, candidate_sha, base_sha, "
                "manifest_path, event_id, manifest_digest FROM wake_deliveries "
                "WHERE project_key = ? AND state = ? "
                "ORDER BY created_at ASC, rowid ASC",
                (project_key, queued_state),
            ).fetchall()
            for row in queued:
                if self._reconcile_settled_wake(project_key, queued_state, row):
                    continue
                self._reconcile_superseded_wake(project_key, queued_state, row)

        for state in ("admitted", "delivered"):
            rows = self._database.execute(
                "SELECT status, issue_id, candidate_sha, base_sha, "
                "manifest_path, event_id, manifest_digest FROM wake_deliveries "
                "WHERE project_key = ? AND state = ? "
                "ORDER BY created_at ASC, rowid ASC",
                (project_key, state),
            ).fetchall()
            for row in rows:
                if self._reconcile_settled_wake(project_key, state, row):
                    continue
                if self._reconcile_superseded_wake(project_key, state, row):
                    continue
                return _row_to_event(row), state
        return None

    def _reconcile_settled_wake(
        self, project_key: str, state: str, row: sqlite3.Row
    ) -> bool:
        """Reconcile one stale admitted/delivered row to 'completed'.

        Returns ``True`` iff the row was reconciled (so the caller should
        keep scanning past it for the genuinely outstanding wake); ``False``
        leaves the row exactly as it was, meaning it is still outstanding.
        Both durable facts -- a proven-merged review and a settled
        settlement -- must exist for this exact wake identity or nothing
        is written.
        """

        event_id = str(row["event_id"])
        candidate_sha = str(row["candidate_sha"])
        merged_review = self._database.execute(
            "SELECT 1 FROM reviews WHERE project_key = ? AND event_id = ? "
            "AND reviewed_sha = ? AND state = 'merged' LIMIT 1",
            (project_key, event_id, candidate_sha),
        ).fetchone()
        if merged_review is None:
            return False
        settled_settlement = self._database.execute(
            "SELECT 1 FROM merge_settlements WHERE project_key = ? "
            "AND event_id = ? AND candidate_sha = ? AND state = 'settled' "
            "LIMIT 1",
            (project_key, event_id, candidate_sha),
        ).fetchone()
        if settled_settlement is None:
            return False
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE wake_deliveries SET state = 'completed', "
                "updated_at = ? WHERE project_key = ? AND event_id = ? "
                "AND state = ?",
                (stamp, project_key, event_id, state),
            )
            if cursor.rowcount == 1:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="wake_delivery.reconciled_complete",
                        aggregate_type="wake_delivery",
                        aggregate_id=f"wake:{project_key}:{event_id}",
                        correlation_id=event_id,
                        actor="merger_turns",
                        payload={
                            "project_key": project_key,
                            "issue_id": str(row["issue_id"]),
                            "candidate_sha": candidate_sha,
                            "prior_state": state,
                            "reason": (
                                "review already merged and merge settlement "
                                "already settled; reconciled before "
                                "outstanding-wake selection (INFRA-216 R2)"
                            ),
                        },
                    ),
                )
        return cursor.rowcount == 1

    def _obsolete_wake_reason(
        self,
        project_key: str,
        event_id: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> str | None:
        """``'unreviewed'``/``'correction-completed'`` iff obsolete, else ``None``.

        INFRA-218 S2: the two -- and only two -- ways an older wake can be
        obsolete. ``unreviewed``: no ``submitted_verdicts`` row exists at
        all for this exact event_id -- nothing was ever submitted for it.
        ``correction-completed``: this event's own ``reviews`` row is
        terminal at ``'corrections_required'`` -- its verdict returned
        corrections and settled there; it is not merging and nothing
        further is live for it. Anything else -- a live ``'submitted'``
        row awaiting settlement, or a review that is ``'approved'``,
        ``'merged'``, or otherwise still in flight -- is NOT obsolete and
        answers ``None``, so it can never be retired here.

        INFRA-218 Sol correction 44eb2806 (c): accepts an optional
        transaction ``connection`` so ``_reconcile_superseded_wake`` can
        RE-PROVE this exact predicate on the same connection immediately
        before its retiring UPDATE -- a true compare-and-set read,
        never a stale read taken before the transaction started.
        Defaults to ``self._database`` (an out-of-transaction read) for
        every other caller, unchanged.
        """

        executor = connection if connection is not None else self._database
        submitted = executor.execute(
            "SELECT 1 FROM submitted_verdicts WHERE project_key = ? "
            "AND event_id = ? LIMIT 1",
            (project_key, event_id),
        ).fetchone()
        if submitted is None:
            return "unreviewed"
        review = executor.execute(
            "SELECT state FROM reviews WHERE project_key = ? AND event_id = ? "
            "LIMIT 1",
            (project_key, event_id),
        ).fetchone()
        if review is not None and str(review["state"]) == "corrections_required":
            return "correction-completed"
        return None

    def _reconcile_superseded_wake(
        self, project_key: str, state: str, row: sqlite3.Row
    ) -> bool:
        """Retire one OBSOLETE older wake proven superseded by a newer one.

        INFRA-218 S2 (Linear clause 1): "A newer candidate for the same
        issue whose commit is a descendant of an older candidate
        supersedes that issue's obsolete unreviewed or
        correction-completed wakes, so a stale wake can never hold
        intake." Mirrors ``_reconcile_settled_wake`` exactly -- same
        terminal ``'completed'`` state, same conditional UPDATE shape,
        same single journaled event -- with a different, independent
        retirement predicate:

        1. This row's own wake must be obsolete (``_obsolete_wake_reason``);
           a live submitted/settling verdict is never obsolete and this
           returns ``False`` immediately.
        2. Some OTHER admitted/delivered/pending wake for the SAME
           ``project_key`` and ``issue_id`` must exist strictly newer
           than this row (later ``created_at``, tie-broken by rowid) --
           different issues never supersede each other, and a row with
           no strictly-newer sibling (including the newest wake for the
           issue) is left untouched. INFRA-381 correction e60dcbc8
           packet 1: ``'pending'`` was added to this qualifying set
           (previously ``admitted``/``delivered``/proven-merged-and-
           settled only) so a freshly submitted, not-yet-delivered
           corrected candidate B can supersede an obsolete OLDER pending
           or ``publication_refused`` candidate A for the same issue
           without waiting for B to reach the reviewer first -- the
           whole reason A is being reconsidered here at all is that it
           is durably ``'pending'``/``'publication_refused'`` (see
           ``outstanding_wake``'s own docstring), so requiring B to be
           further along than that would have made this extension a
           no-op for exactly the case it exists for. A superseding
           candidate itself dead (``'publication_refused'``, or any
           other terminal state) never qualifies -- only a genuinely
           live newer row does.
        3. That newer wake's ``candidate_sha`` must be a PROVEN
           descendant of this row's ``candidate_sha`` via
           ``ReviewService.is_descendant_candidate`` -- fail-closed by
           construction, so an unprovable or unrelated ancestry never
           retires anything.

        Returns ``True`` iff the row was retired (the caller keeps
        scanning past it); ``False`` leaves it exactly as it was, still
        outstanding. Idempotent: once retired the row is no longer
        ``admitted``/``delivered``/``pending``/``publication_refused``
        and a later pass never reconsiders it.

        INFRA-218 Sol correction 44eb2806 (c): steps 1-3 above classify
        obsolescence and prove descendant ancestry OUTSIDE any
        transaction, and the retiring UPDATE below used to guard only on
        the wake's own ``state`` -- so a verdict submitted for this
        EXACT event, concurrently with this method's read window, could
        be orphaned: its wake would complete underneath it (state
        ``'completed'``) with nothing left outstanding to settle it,
        even though the verdict now genuinely needs settlement. Retiring
        a wake is now a transactional compare-and-set: immediately
        before the UPDATE, inside the SAME transaction, the obsolete
        predicate is RE-PROVEN from ``_obsolete_wake_reason`` against
        that transaction's own connection. Only an identical
        classification to the one this call started with (no live
        ``submitted`` row now exists for this event, and the review
        state is still the one that made it obsolete) proceeds to
        retirement; any drift -- most critically a verdict submitted in
        the interim -- refuses retirement outright and leaves the wake
        exactly as it was, still outstanding, so its now-live verdict is
        never orphaned.
        """

        event_id = str(row["event_id"])
        issue_id = str(row["issue_id"])
        candidate_sha = str(row["candidate_sha"])
        reason = self._obsolete_wake_reason(project_key, event_id)
        if reason is None:
            return False
        anchor = self._database.execute(
            "SELECT created_at, rowid AS rid FROM wake_deliveries "
            "WHERE project_key = ? AND event_id = ?",
            (project_key, event_id),
        ).fetchone()
        if anchor is None:
            return False
        newer_rows = self._database.execute(
            "SELECT candidate_sha FROM wake_deliveries AS newer "
            "WHERE newer.project_key = ? AND newer.issue_id = ? "
            "AND newer.event_id != ? AND (newer.created_at > ? "
            "OR (newer.created_at = ? AND newer.rowid > ?)) "
            "AND (newer.state IN ('admitted', 'delivered', 'pending') OR EXISTS "
            "(SELECT 1 FROM reviews AS reviewed "
            "JOIN merge_settlements AS settled "
            "ON settled.project_key = reviewed.project_key "
            "AND settled.event_id = reviewed.event_id "
            "AND settled.candidate_sha = reviewed.reviewed_sha "
            "WHERE reviewed.project_key = newer.project_key "
            "AND reviewed.event_id = newer.event_id "
            "AND reviewed.reviewed_sha = newer.candidate_sha "
            "AND reviewed.state = 'merged' AND settled.state = 'settled')) "
            "ORDER BY created_at ASC, rowid ASC",
            (
                project_key,
                issue_id,
                event_id,
                anchor["created_at"],
                anchor["created_at"],
                anchor["rid"],
            ),
        ).fetchall()
        superseded_by: str | None = None
        for newer in newer_rows:
            newer_sha = str(newer["candidate_sha"])
            if self._reviews.is_descendant_candidate(
                project_key, newer_sha=newer_sha, older_sha=candidate_sha
            ):
                superseded_by = newer_sha
                break
        if superseded_by is None:
            return False
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            # INFRA-218 Sol correction 44eb2806 (c): the transactional
            # compare-and-set re-proof -- refuse retirement if a
            # concurrently submitted verdict (or any other drift) has
            # made this wake no longer obsolete for the reason it was
            # classified under, above.
            live_reason = self._obsolete_wake_reason(
                project_key, event_id, connection=connection
            )
            if live_reason != reason:
                return False
            cursor = connection.execute(
                "UPDATE wake_deliveries SET state = 'completed', "
                "updated_at = ? WHERE project_key = ? AND event_id = ? "
                "AND state = ?",
                (stamp, project_key, event_id, state),
            )
            if cursor.rowcount == 1:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="wake_delivery.reconciled_complete",
                        aggregate_type="wake_delivery",
                        aggregate_id=f"wake:{project_key}:{event_id}",
                        correlation_id=event_id,
                        actor="merger_turns",
                        payload={
                            "project_key": project_key,
                            "issue_id": issue_id,
                            "candidate_sha": candidate_sha,
                            "prior_state": state,
                            "reason": (
                                f"superseded by proven descendant candidate "
                                f"{superseded_by} for the same issue "
                                f"({reason}; INFRA-218 S2)"
                            ),
                        },
                    ),
                )
        return cursor.rowcount == 1

    def reconcile_orphaned_submissions(self, project_key: str) -> tuple[str, ...]:
        """Settle every ``submitted`` verdict whose own wake AND review ended.

        INFRA-223: ``has_pending_submission`` treated ANY row still in
        state ``'submitted'`` as live review work, with no reconciliation
        against that submission's own wake or review, so
        ``MergerSession.review_active`` reported live work for a purely
        historical submission and reopened -- and held -- a Codex App
        Server over an idle Sol thread. Observed live: two submissions
        stayed ``'submitted'`` while their matching ``reviews`` rows were
        proven merged and their ``wake_deliveries`` rows were
        ``completed`` (a crash, or a lost signal, between the settlement's
        durable review/wake writes and ``_record_settled``'s terminal
        write on the submission itself).

        The repair is durable, not a filter: each ``submitted`` row is
        joined to its OWN exact ``wake_deliveries`` row and its OWN exact
        ``reviews`` row -- by this submission's ``event_id``, and (like
        ``_reconcile_settled_wake``) by its ``candidate_sha`` against the
        review's ``reviewed_sha`` -- and is settled only when BOTH are
        terminal (``_TERMINAL_WAKE_STATES`` / ``_TERMINAL_REVIEW_STATES``,
        both taken from the existing vocabularies). Both joins are INNER:
        a submission whose wake or review row is missing proves nothing
        and is left exactly as it is, as is one whose wake still holds the
        reviewer (``delivered``/``admitted``/``pending``/``claimed``) or
        whose review is still in flight.

        The settled result is DERIVED from those durable rows only -- the
        review's own terminal state as the outcome kind, its ``review_id``
        and proven ``merge_sha`` -- and is written through the very same
        ``_record_settled`` terminal path every settlement uses. The
        reviewer thread is never read, no verdict or approval is ever
        inferred, and no review, merge, or pull request is re-run: the
        review and merge this submission describes already reached their
        terminal durable state, which is the whole precondition.

        Idempotent by construction, so a restart repeats it safely: the
        scan selects only ``state = 'submitted'`` rows, and
        ``_record_settled``'s UPDATE is itself a compare-and-set on
        ``state = 'submitted'`` -- a row settled by this pass, or
        concurrently by a real settlement, is matched by neither on the
        next run, and exactly one journal event is written per repaired
        row. Returns the event ids actually repaired (empty on the second
        and every later pass).
        """

        wake_slots = ",".join("?" for _ in _TERMINAL_WAKE_STATES)
        review_slots = ",".join("?" for _ in _TERMINAL_REVIEW_STATES)
        rows = self._database.execute(
            "SELECT s.event_id AS event_id, s.issue_id AS issue_id, "
            "s.candidate_sha AS candidate_sha, w.state AS wake_state, "
            "r.review_id AS review_id, r.state AS review_state, "
            "r.merge_sha AS merge_sha FROM submitted_verdicts AS s "
            "JOIN wake_deliveries AS w ON w.project_key = s.project_key "
            "AND w.event_id = s.event_id "
            "JOIN reviews AS r ON r.project_key = s.project_key "
            "AND r.event_id = s.event_id AND r.reviewed_sha = s.candidate_sha "
            "WHERE s.project_key = ? AND s.state = 'submitted' "
            f"AND w.state IN ({wake_slots}) AND r.state IN ({review_slots}) "
            "ORDER BY s.created_at ASC, s.rowid ASC",
            (project_key, *_TERMINAL_WAKE_STATES, *_TERMINAL_REVIEW_STATES),
        ).fetchall()
        reconciled: list[str] = []
        for row in rows:
            event_id = str(row["event_id"])
            issue_id = str(row["issue_id"])
            wake_state = str(row["wake_state"])
            review_state = str(row["review_state"])
            merge_sha = row["merge_sha"]
            outcome = TurnOutcome(
                project_key=project_key,
                kind=review_state,
                event_id=event_id,
                issue_id=issue_id,
                reason=(
                    "the submission's own wake is terminal "
                    f"('{wake_state}') and its own review is terminal "
                    f"('{review_state}'); settled from those durable rows "
                    "alone, with no review or merge re-run and no verdict "
                    "inferred (INFRA-223)"
                ),
                review_id=str(row["review_id"]),
                merge_sha=None if merge_sha is None else str(merge_sha),
            )
            if not self._record_settled(event_id, outcome):
                continue
            reconciled.append(event_id)
            with self._database.transaction() as connection:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="submitted_verdict.reconciled_settled",
                        aggregate_type="submitted_verdict",
                        aggregate_id=f"verdict:{project_key}:{event_id}",
                        correlation_id=event_id,
                        actor="merger_turns",
                        payload={
                            "project_key": project_key,
                            "issue_id": issue_id,
                            "candidate_sha": str(row["candidate_sha"]),
                            "wake_state": wake_state,
                            "review_state": review_state,
                            "reason": outcome.reason,
                        },
                    ),
                )
        return tuple(reconciled)

    def has_pending_submission(self, project_key: str) -> bool:
        """True iff a LIVE ``submitted_verdicts`` row for the project exists.

        Durable SQLite check (INFRA-198 P1): used by ``MergerSession`` to
        decide whether review work is active without any RPC or model
        call. Distinct from ``_pending_submission``, which is scoped to
        one exact wake's ``event_id``.

        INFRA-223: a historical submission -- one whose own wake and own
        review are both already terminal -- is REPAIRED first
        (``reconcile_orphaned_submissions``, which settles it durably)
        and the answer is then read from the repaired state, rather than
        being filtered out of this query and left orphaned in the
        database. In the steady state nothing is repairable and this
        stays a pair of reads.
        """

        self.reconcile_orphaned_submissions(project_key)
        return self._has_submitted_verdict(project_key)

    def _has_submitted_verdict(self, project_key: str) -> bool:
        """Pure read-only check: does a LIVE ``submitted_verdicts`` row
        for the project exist right now?

        Unlike :meth:`has_pending_submission`, this never calls
        :meth:`reconcile_orphaned_submissions` -- no write, no event
        append, ever. Required by :meth:`reconcile_uncertain_channel`'s
        preflight (both its pre-await check and its in-transaction
        ``_recheck_conflicts``), which must stay side-effect-free on
        every refusal path until identity, auth, the owner probe, and
        the final CAS all pass.
        """

        row = self._database.execute(
            "SELECT 1 FROM submitted_verdicts "
            "WHERE project_key = ? AND state = 'submitted' LIMIT 1",
            (project_key,),
        ).fetchone()
        return row is not None

    def reoffer_stale_admitted_wake(
        self, project_key: str, event: WakeEvent, state: str
    ) -> str | None:
        """INFRA-397: hand an in-flight candidate back to the seat that
        now holds the reviewer channel, so a rotation needs no operator.

        ``admitted`` means a verdict was submitted and its settlement is
        running. When the seat that submitted it is replaced mid-flight,
        both settlement fences (``_settle_wake``'s ``stale_submission``
        and ``ReviewService._stale_settlement_reason``'s
        ``stale_settlement``) refuse it, and the escape they name is the
        NEW seat submitting its own verdict, which
        :meth:`_supersede_submission` rebinds onto the same event. This
        is what TELLS the new seat to do that: exactly one review packet,
        addressed to the live binding, carrying the reason.

        Fires on exactly the negation of
        :func:`_submission_binding_is_live` -- the same shared predicate
        the settlement fence refuses on -- so a submission still bound to
        the CURRENT seat (an ordinary slow settlement) is never
        re-offered.

        That predicate is read at two different TIMES by two different
        processes, so it is not by itself a guarantee that the settling
        process is gone: a rotation can flip it while that process is
        still inside its own settlement. The caller
        (``merger_session.SeatReviewDriver._review_step``) therefore
        makes this call only AFTER ``_submission_past_grace``, the
        existing "another process may still be settling this" guard, so
        a settlement that may still be running elsewhere is not
        re-offered inside the grace window. Two limits are pre-existing
        on main and NOT closed here (see ``docs/infra-397-candidate-
        notes.md``): a settling process that outlives the grace can
        still reach ``complete_review``, and a settlement row already
        ``merging`` is exempt from the second fence.

        Nothing here writes ``wake_deliveries``: the wake stays
        ``admitted``, its dispatch receipt and its durable
        ``stack_aggregate_*`` admission binding are left verbatim, so the
        superseding settlement consumes exactly the binding it was
        admitted under. Returns the new packet's dispatch key when one
        was dispatched, else ``None`` with no write at all -- including
        every later tick, because the deliverer's dispatch key is
        derived from ``(project, event, thread, generation, body)`` and
        the seat port dedups on it.

        ``None`` for a deliverer with no seat packets at all (the Codex
        App-Server transport, which has no ``redispatch_review_wake``):
        that runtime's reviewer is not a seat and has nothing to offer.
        """

        redispatch = getattr(self._delivery, "redispatch_review_wake", None)
        if state != "admitted" or redispatch is None:
            return None
        submitted = self._pending_submission(project_key, event.event_id)
        if submitted is None:
            return None
        live = self._merger.read_channel(project_key)
        if live is None or live.state != "ready":
            return None
        if _submission_binding_is_live(live, submitted):
            return None
        dispatched: Redispatch = redispatch(
            project_key,
            event,
            thread_id=live.thread_id,
            generation=live.generation,
        )
        return dispatched.dispatch_key

    def reoffer_refused_merge_parks(self, project_key: str) -> tuple[str, ...]:
        """INFRA-497: the seat review daemon's tick
        (``merger_session.SeatReviewDriver``) re-offers every
        ``merge_refused`` park of ``project_key`` whose approving Reviewer
        was replaced, so the offer does not wait for someone to run
        ``merge-settle``. Returns the review ids a packet was dispatched
        for; idempotent per dispatch key, so every later tick writes
        nothing."""

        return tuple(
            review_id
            for review_id in self._reviews.refused_park_ids(project_key)
            if self.reoffer_refused_merge_park(project_key, review_id).outcome
            == PARK_REOFFERED
        )

    def reoffer_refused_merge_park(
        self, project_key: str, review_id: str
    ) -> ParkReoffer:
        """INFRA-497: the second trigger of INFRA-397's re-offer -- a
        ``merge_refused`` park whose approving Reviewer was replaced.

        ``merge-settle --review`` refuses that park
        (``merge_refused_reviewer_replaced``) because a merge is sent only
        under the Reviewer that approved it. Recording the park already
        COMPLETED the wake, so :meth:`reoffer_stale_admitted_wake` (which
        needs an ``admitted`` wake) never sees it. This hands the parked
        candidate to the Reviewer the ready channel is bound to now,
        through the same ``redispatch_review_wake`` packet with a
        park-specific notice (the refusal, and what clears it) --
        exactly once per ``(event, channel thread, channel generation)``,
        since the deliverer's dispatch key is derived from those and the
        body. The new Reviewer's ``submit-review`` then either approves
        (the park is rebound and ``merge-settle --review`` retries the
        merge) or returns corrections (the park is reworked to the
        Builder), both through :meth:`_resolve_duplicate`.

        Called by ``merge-settle --review`` on its refusal and by the seat
        review daemon's tick (:meth:`reoffer_refused_merge_parks`).
        Writes nothing except the one packet and its journal event.
        """

        park = self._reviews.refused_park(project_key, review_id)
        if park is None:
            return ParkReoffer(PARK_NOT_PARKED)
        live = self._merger.read_channel(project_key)
        if live is None or live.state != "ready":
            return ParkReoffer(
                PARK_NO_REVIEWER,
                clearing_command=self._park_seat_command(project_key, review_id),
            )
        thread_id, generation = live.thread_id, live.generation
        if (thread_id, generation) == (park.thread_id, park.generation):
            return ParkReoffer(
                PARK_NOT_REPLACED,
                thread_id=thread_id,
                generation=generation,
                clearing_command=(
                    f"fix the cause, then run "
                    f"`{_merge_settle_command(project_key, review_id)}`"
                ),
            )
        row = self._database.execute(
            "SELECT status, issue_id, candidate_sha, base_sha, manifest_path, "
            "event_id, manifest_digest FROM wake_deliveries "
            "WHERE project_key = ? AND event_id = ?",
            (project_key, park.event_id),
        ).fetchone()
        redispatch = getattr(self._delivery, "redispatch_review_wake", None)
        result: Redispatch = (
            Redispatch(reason=REDISPATCH_NO_SEAT_TRANSPORT)
            if redispatch is None or row is None
            else redispatch(
                project_key,
                _row_to_event(row),
                thread_id=thread_id,
                generation=generation,
                notice=_park_notice(project_key, park),
            )
        )
        if result.dispatch_key is not None:
            return ParkReoffer(
                PARK_REOFFERED,
                thread_id=thread_id,
                generation=generation,
                dispatch_key=result.dispatch_key,
            )
        if result.reason == REDISPATCH_ALREADY_OFFERED:
            return ParkReoffer(
                PARK_ALREADY_OFFERED,
                thread_id=thread_id,
                generation=generation,
                clearing_command=_park_submit_command(
                    project_key, park, thread_id, generation
                ),
            )
        if result.reason == REDISPATCH_NO_SEAT_TRANSPORT:
            # The Codex App-Server transport (its reviewer is not a seat);
            # a missing wake row is not produced by any path (nothing
            # deletes ``wake_deliveries``) and fails closed the same way.
            return ParkReoffer(
                PARK_NOT_OFFERABLE,
                thread_id=thread_id,
                generation=generation,
                clearing_command=_park_submit_command(
                    project_key, park, thread_id, generation
                ),
            )
        return ParkReoffer(
            PARK_NO_REVIEWER,
            thread_id=thread_id,
            generation=generation,
            clearing_command=self._park_seat_command(project_key, review_id),
        )

    @staticmethod
    def _park_seat_command(project_key: str, review_id: str) -> str:
        return (
            seat_not_bound_remedy(
                project_key, prefix=f"{command_names.CLI_LAUNCHER} "
            )
            + "; then rerun `"
            + _merge_settle_command(project_key, review_id)
            + "`, which offers the parked review to that Reviewer"
        )

    async def reconcile_uncertain_channel(
        self,
        project_key: str,
        *,
        expected_thread_id: str,
        expected_generation: int,
        expected_held_event_id: str | None = None,
    ) -> ReviewerChannel:
        """Compose the checks that need this service's own handles with
        :meth:`CodexMerger.resolve_uncertain_channel` (INFRA-187).

        ``expected_held_event_id`` (generation-140 correction) names the
        one wake whose reviewer hold recovery must not treat as a
        conflict: the exact candidate that was in flight, still
        delivered/admitted and bound to this same thread/generation,
        when the channel was marked uncertain. It is forwarded verbatim
        to the merger method, which re-verifies the binding itself
        before exempting it -- any other held event still refuses.

        Two conflicts are invisible to ``CodexMerger`` and are refused
        here using the same
        :class:`~hermes_orchestrator.codex_merger.ChannelRecoveryRefused`
        exception and reason vocabulary it raises:

        * ``verdict_outstanding`` -- a plain, read-only
          ``submitted_verdicts`` check (:meth:`_has_submitted_verdict`).
          Deliberately NOT :meth:`has_pending_submission`: that method
          first calls :meth:`reconcile_orphaned_submissions`, which can
          UPDATE ``submitted_verdicts`` and append an event -- a durable
          write this whole preflight must never perform on a path that
          may still refuse over identity, auth, or the owner probe. The
          entire preflight (this method AND ``CodexMerger.
          resolve_uncertain_channel``) stays strictly read-only against
          the provider and the database until every guard -- exact
          thread/generation identity, current auth, the owner
          loaded/idle proof, and the final in-transaction recheck below
          -- has passed; only the CAS write itself mutates anything.
        * ``queue_lease_inconsistent`` -- every ``pending`` wake for this
          project must be backed by a live worktree lease whose writer is
          EXACTLY this channel: ``writer_role == "sol"`` AND
          ``writer_ref == f"{expected_thread_id}:{expected_generation}"``
          (:meth:`WorktreeLeases.writer_of`; the canonical
          ``<thread_id>:<generation>`` form is what
          ``merge_flow._reviewer_channel_ref`` stamps onto the lease at
          the fable -> sol transfer), AND that same live lease's
          ``submitted_candidate_sha`` must equal the wake's own
          ``candidate_sha`` -- role/ref alone can still match a lease
          holding an earlier, since-superseded candidate for the same
          issue/thread/generation. ``writer_generation`` is the lease's
          own transfer counter -- an unrelated quantity, never the
          channel generation -- and is deliberately never compared.

        Both are checked twice: once here, BEFORE the provider/owner
        awaits, so an already-known conflict never pays for an RPC
        round-trip; and again, read-only, from ``_recheck_conflicts``
        inside :meth:`CodexMerger.resolve_uncertain_channel`'s own final
        transaction (its ``extra_conflict_check`` hook) immediately
        before the compare-and-set write, closing the TOCTOU window
        between this method's pre-await reads and that write -- a
        conflict that appears in that window refuses with zero row
        change exactly like one caught here.

        The desktop owner probe is gathered the same way
        ``_legacy_unsubmitted_wake_for_issue`` does --
        ``getattr(self._delivery, "_owner_start", None)`` -- and handed
        to the merger method, which performs every remaining check (task
        readability/idleness, ownership, the reviewer-hold predicate) and
        the final compare-and-set.
        """

        expected_writer_ref = f"{expected_thread_id}:{expected_generation}"

        if self._has_submitted_verdict(project_key):
            raise ChannelRecoveryRefused("verdict_outstanding")
        if self._queue_lease_conflict(project_key, expected_writer_ref):
            raise ChannelRecoveryRefused("queue_lease_inconsistent")

        def _recheck_conflicts() -> str | None:
            # Read-only, and run from INSIDE the merger's own final CAS
            # transaction: no orphan-submission repair (that writes, and
            # a nested transaction on the same connection is refused) --
            # just the same two live conditions, re-read.
            if self._has_submitted_verdict(project_key):
                return "verdict_outstanding"
            if self._queue_lease_conflict(project_key, expected_writer_ref):
                return "queue_lease_inconsistent"
            return None

        owner_probe = getattr(self._delivery, "_owner_start", None)
        return await self._merger.resolve_uncertain_channel(
            project_key,
            expected_thread_id=expected_thread_id,
            expected_generation=expected_generation,
            owner_probe=owner_probe,
            extra_conflict_check=_recheck_conflicts,
            expected_held_event_id=expected_held_event_id,
        )

    def _queue_lease_conflict(
        self, project_key: str, expected_writer_ref: str
    ) -> bool:
        """True iff some ``pending`` wake for this project is backed by no
        live lease, one not exactly writer-held by this channel, or one
        whose live lease's own ``submitted_candidate_sha`` does not match
        that wake's ``candidate_sha`` (delayed-review correction).

        Role and ``writer_ref`` alone never prove the lease is backing
        THIS wake's candidate: a lease can still read ``writer_role ==
        "sol"`` and the exact expected ``writer_ref`` while holding an
        EARLIER candidate for the same issue/thread/generation that has
        since been superseded by a rework push. ``writer_of`` does not
        expose ``submitted_candidate_sha``, so it is read directly here
        with the same "live" query ``writer_of`` itself uses.
        """

        pending = {
            (str(row["issue_id"]), str(row["candidate_sha"]))
            for row in self._database.execute(
                "SELECT DISTINCT issue_id, candidate_sha FROM wake_deliveries "
                "WHERE project_key = ? AND state = 'pending'",
                (project_key,),
            ).fetchall()
        }
        if not pending:
            return False
        leases = WorktreeLeases(self._database, self._events)
        for issue_id, candidate_sha in pending:
            writer = leases.writer_of(issue_id)
            if (
                writer is None
                or canonical_writer_role(writer[0]) != REVIEWER_WRITER
                or writer[1] != expected_writer_ref
            ):
                return True
            lease_row = self._database.execute(
                "SELECT submitted_candidate_sha FROM worktree_leases "
                "WHERE issue_id = ? AND state IN ('active', 'checkpointed') "
                "ORDER BY acquired_at DESC, rowid DESC LIMIT 1",
                (issue_id,),
            ).fetchone()
            if (
                lease_row is None
                or lease_row["submitted_candidate_sha"] != candidate_sha
            ):
                return True
        return False

    async def settle_idle_thread(
        self, projects: Sequence[str], thread_id: str
    ) -> TurnOutcome | None:
        """Non-cli reuse of the idle-thread crash-recovery settlement.

        Same rule as ``cli._settle_idle_merger_thread`` (INFRA-198 P1):
        an idle ``thread/status/changed`` for a project's bound reviewer
        channel resumes settlement ONLY when a durable ``submitted``
        verdict already exists for the project's outstanding wake; it
        never pulls the thread's report as a verdict. Kept here, not in
        cli.py, so ``MergerSession``'s own listener can reuse it without
        importing the CLI module.
        """

        for project_key in projects:
            channel = self._merger.read_channel(project_key)
            if channel is None or channel.thread_id != thread_id:
                continue
            outstanding = self.outstanding_wake(project_key)
            if outstanding is None:
                return None
            event, _state = outstanding
            if self._pending_submission(project_key, event.event_id) is None:
                return None
            return await self.handle_turn(project_key)
        return None

    async def on_notification(
        self, notification: RpcNotification
    ) -> TurnOutcome | None:
        """Handle a completed/interrupted-turn notification for a known thread.

        INFRA-223 recurrence: this is the ONLY caller that ever passes
        ``turn_ended_thread_id`` to :meth:`handle_turn` -- the exact
        ``threadId`` this completed/interrupted notification names, never
        inferred any other way. That is what lets ``handle_turn`` decide,
        from the notification alone, that a turn with no submitted
        verdict has genuinely ended rather than merely being observed
        mid-flight by recovery or an idle-thread resume.
        """

        if notification.method not in _TURN_ENDED_METHODS:
            return None
        thread_id = notification.params.get("threadId")
        if not isinstance(thread_id, str):
            return None
        for project_key in self._projects:
            channel = self._merger.read_channel(project_key)
            if channel is not None and channel.thread_id == thread_id:
                return await self.handle_turn(
                    project_key, turn_ended_thread_id=thread_id
                )
        return None

    async def recover_outstanding(
        self, project_keys: tuple[str, ...] | None = None
    ) -> tuple[TurnOutcome, ...]:
        """Resume any submitted-but-unsettled verdict after a lost signal.

        INFRA-194: the completed-turn notification is delivery, not
        truth — a daemon restart, an rpc drop, or a crashed handler
        loses it while the delivered wake and any durably submitted
        verdict both survive. This boundary pass is non-settling
        observation: each project with an outstanding wake gets exactly
        one ``handle_turn``, which resumes settlement only when a
        ``submitted`` verdict row already exists and otherwise leaves
        the wake outstanding — it never pulls the thread's report as a
        verdict source. Never called on a timer — only at startup and
        explicit intake boundaries, so nothing polls.

        INFRA-223: the orphaned-submission repair rides this same
        existing startup/recovery boundary (``MergerSession.startup``
        calls it immediately after ``ReviewService.resume_settlements``),
        so a submission left ``'submitted'`` behind an already-terminal
        wake and review is settled durably at daemon startup instead of
        holding an App Server open over an idle Sol thread. No new hook,
        and the pass is idempotent across restarts.
        """

        outcomes: list[TurnOutcome] = []
        for project_key in project_keys or tuple(self._projects):
            self.reconcile_orphaned_submissions(project_key)
            if self.outstanding_wake(project_key) is None:
                # INFRA-221: a restart between a settled verdict and the
                # release of the candidate queued behind it leaves nothing
                # outstanding and a durably pending wake. Release it here
                # so the queue can never wedge; when a candidate IS still
                # current this releases nothing and recovery reopens that
                # same candidate below, never advancing past it.
                await self.release_next_candidate(project_key)
                continue
            try:
                outcomes.append(await self.handle_turn(project_key))
            except Exception as error:  # pragma: no cover - infra guard
                outcomes.append(
                    TurnOutcome(
                        project_key,
                        "recovery_failed",
                        None,
                        None,
                        f"{type(error).__name__}: {error}",
                    )
                )
        # Sol correction 616bccca (packet 2): rides this exact restart
        # boundary too, so a daemon that restarts while a delivered wake's
        # submitted verdict is graph-blocked recovers it with no reliance
        # on the generic per-project ``handle_turn`` call above happening
        # to already cover it (it does today, since a submitted verdict
        # makes any outstanding wake settlement-eligible regardless of
        # why it was last refused -- see that method's own docstring --
        # but this call names the graph-blocked continuation explicitly
        # and independently of that incidental coverage). Idempotent: by
        # the time this runs, the loop above has already resettled
        # anything it could, so this ordinarily finds nothing left to do.
        outcomes.extend(await self.resume_graph_blocked_settlements(project_keys))
        return tuple(outcomes)

    async def resume_graph_blocked_settlements(
        self, project_keys: tuple[str, ...] | None = None
    ) -> tuple[TurnOutcome, ...]:
        """Durable production continuation for a graph-blocked
        delivered+submitted wake.

        Sol correction 616bccca (packet 2): when
        ``project_work_graph.review_readiness`` regresses between a
        wake's delivery and its (re-)admission, ``CodexMerger.
        admit_wake`` refuses with zero writes and ``_settle_wake``
        surfaces that as the non-settling ``"admission_race"`` outcome --
        the ``wake_deliveries`` row stays ``'delivered'`` and the
        ``submitted_verdicts`` row stays ``'submitted'``, genuinely
        retryable, but nothing in production re-evaluates that pair once
        the blocking prerequisite resolves: ``recover_outstanding``/
        ``ReviewService.resume_settlements`` run only at startup or an
        explicit intake boundary, a delivered wake is not
        heartbeat-eligible (:meth:`CodexMerger.pending_heartbeat_wakes`
        only ever considers ``'pending'`` rows), and nothing else selects
        a delivered+submitted pair. This closes that gap by reusing the
        SAME settlement owner -- :meth:`handle_turn` ->
        :meth:`_settle_wake` -> ``CodexMerger.admit_wake`` -- from the
        daemon's own per-tick maintenance boundary
        (``MergerSession.reopen_if_allowed``) and from
        :meth:`recover_outstanding` above (so a restart recovers it too).
        Never a second scheduler, never a redelivery, never pulling the
        thread's report: the exact durable ``submitted_verdicts`` row is
        the only verdict source, exactly as every other settlement path
        in this module already requires.

        Selection is exact and fail-closed, independently per project:
        a project is a candidate only when its outstanding wake
        (:meth:`outstanding_wake`) is ``'delivered'`` -- never
        ``'admitted'``, which was never refused for this reason --, a
        ``submitted_verdicts`` row for that EXACT event is still
        ``'submitted'`` (:meth:`_pending_submission`), AND at least one
        deduplicated :data:`~hermes_orchestrator.codex_merger.
        MERGER_GRAPH_BLOCKED_EVENT` journal entry exists for that exact
        wake. That last condition is what tells a graph-caused
        ``admission_race`` (this method's job) apart from every other
        one -- a stale reviewed thread/generation, or the
        one-candidate-per-project CAS in ``admit_wake`` -- neither of
        which ever journals that event, so neither is ever picked up
        here. A still-blocked wake, or one whose stale thread/generation
        binding still refuses even once the graph permits it, is left
        exactly as it was by :meth:`_settle_wake`'s own existing
        fencing -- this method adds no fencing of its own, it only
        decides WHETHER to call in again.

        A project's own re-check is throttled (never durably; see
        :data:`_GRAPH_BLOCKED_RECHECK_INTERVAL`) so a wake that is still
        blocked is not re-evaluated on every maintenance tick; this is
        purely an efficiency guard, since :meth:`handle_turn` is fully
        idempotent for a wake that is still refused. A cheap advisory
        re-read of ``review_readiness`` here (mirroring
        :meth:`release_next_candidate`'s identical pattern) then skips
        the ``handle_turn`` round trip entirely while the graph still
        refuses; correctness never depends on it, since ``admit_wake``
        re-checks readiness authoritatively on its own CAS connection
        either way. Every project in ``project_keys`` (default: every
        configured project) is considered independently -- a still-
        blocked project in the batch neither delays nor is affected by
        another project's candidate settling in the same call.
        """

        outcomes: list[TurnOutcome] = []
        now = self._now()
        for project_key in project_keys or tuple(self._projects):
            outstanding = self.outstanding_wake(project_key)
            if outstanding is None:
                continue
            event, state = outstanding
            if state != "delivered":
                continue
            if self._pending_submission(project_key, event.event_id) is None:
                continue
            if self._ever_journaled(
                MERGE_WINDOW_WAITING_EVENT, project_key, event.event_id
            ):
                # The same continuation serves an approved candidate
                # waiting for the merge window (``MERGE_WINDOW_WAITING``):
                # same durable pair, same owner, and the same kind of
                # cheap advisory read -- the committed ledger -- skips the
                # round trip while the window is still full.
                if not self._window.has_capacity(project_key):
                    continue
            elif not self._ever_journaled(
                MERGER_GRAPH_BLOCKED_EVENT, project_key, event.event_id
            ):
                continue
            last_checked = self._graph_blocked_recheck_at.get(project_key)
            if (
                last_checked is not None
                and now - last_checked < _GRAPH_BLOCKED_RECHECK_INTERVAL
            ):
                continue
            self._graph_blocked_recheck_at[project_key] = now
            # INFRA-563 part 4: cure a stale binding revision before the
            # advisory read; ``admit_wake`` renews authoritatively too.
            if self._system_hold() is None:
                self._merger.renew_stale_review_bindings(
                    project_key, event, source="settlement"
                )
            readiness = review_readiness(
                self._database,
                project_key=project_key,
                issue_id=event.issue_id,
                now=now,
            )
            if not readiness.permitted:
                continue
            outcomes.append(await self.handle_turn(project_key))
        return tuple(outcomes)

    async def reconcile_stacked_candidates(self, project_key: str) -> tuple[Any, ...]:
        """INFRA-288: replay-safe convergence for stacked-candidate settlement.

        Sol correction 23a25779 packet 4: this is now a thin delegation to
        :meth:`ReviewService.reconcile_stacked_candidates`, which is the
        single idempotent implementation and which rides
        ``resume_settlements`` -- the one boundary every production
        recovery entry crosses (``MergerSession._recover`` at startup and
        reopen, every intake-boundary resume in this class, and the
        ``merge-settle`` CLI). The pass is additionally driven once per
        ``CiSettlementTick`` cadence. Keeping this public entry point
        means an operator-facing caller can still ask for the pass by
        name without a second, divergent copy of the logic.

        Covers both crash windows: the Merger's external ``git push`` of
        the combined head separated from ``aggregate-pr stack`` (resolved
        from the durable publication intent by ``aggregate-pr reconcile``,
        which probes the live remote head), and the founding review's
        proven merge separated from the stacked-member settlement tail
        (resolved here). Both are no-ops when there is nothing to do.
        """

        return await self._reviews.reconcile_stacked_candidates(project_key)

    def _ever_journaled(
        self, event_type: str, project_key: str, event_id: str
    ) -> bool:
        """True iff ``event_type`` was ever journaled for this exact wake.

        :data:`~hermes_orchestrator.codex_merger.MERGER_GRAPH_BLOCKED_EVENT`
        (``admit_wake``/``register_wake``) is the sole signal that a
        currently delivered+submitted pair's last ``admission_race`` was
        graph-caused rather than a stale-binding or one-candidate CAS
        refusal; :data:`MERGE_WINDOW_WAITING_EVENT` is the same signal
        for an approved candidate waiting for the merge window.
        """

        aggregate_id = f"wake:{project_key}:{event_id}"
        row = self._database.execute(
            "SELECT 1 FROM events WHERE event_type = ? AND aggregate_id = ? "
            "LIMIT 1",
            (event_type, aggregate_id),
        ).fetchone()
        return row is not None

    def _journal_window_waiting(
        self, project_key: str, event: WakeEvent, reason: str
    ) -> None:
        """Journal :data:`MERGE_WINDOW_WAITING_EVENT`, once per wake."""

        if self._ever_journaled(
            MERGE_WINDOW_WAITING_EVENT, project_key, event.event_id
        ):
            return
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type=MERGE_WINDOW_WAITING_EVENT,
                    aggregate_type="wake_delivery",
                    aggregate_id=f"wake:{project_key}:{event.event_id}",
                    correlation_id=event.event_id,
                    actor="merger_turns",
                    payload={
                        "project_key": project_key,
                        "issue_id": event.issue_id,
                        "candidate_sha": event.candidate_sha,
                        "reason": reason,
                    },
                ),
            )

    async def release_next_candidate(
        self,
        project_key: str,
        *,
        expected_event_id: str | None = None,
        step_over: bool = True,
    ) -> ReleaseOutcome | ReleaseSkipped | ReleaseBlocked | None:
        """Wake the next queued candidate, but only once nothing is current.

        INFRA-221: the release half of the one-candidate-at-a-time gate.
        :meth:`CodexMerger.next_releasable_candidate` answers ``None``
        while any candidate still holds the reviewer, which is exactly the
        fail-closed rule the issue requires: a submission that failed or
        settled ambiguously leaves its ``wake_deliveries`` row
        ``delivered``/``admitted``, so it stays current and NOTHING is
        released. Only a durably settled verdict — whose terminal wake
        write (``completed``/``deferred``/``rejected``) is made in the
        same settlement path — frees the slot. The release itself goes
        through the ordinary delivery adapter, whose claim
        compare-and-swap makes the wake exactly-once.

        INFRA-330 correction (Sol packet): the AUTHORITATIVE fence is no
        longer here -- it is ``codex_merger.CodexMerger.register_wake``,
        evaluating the durable hold on the very connection that would
        otherwise claim/deliver the wake, so a hold committed at any
        point up to that write is always honored, with no separate
        pre-write transaction to race. What remains here is a CHEAP,
        purely advisory pre-check: while durably held, it skips the
        (harmless but pointless) admission dry run and the delivery call
        entirely and returns early, journaling ``MERGER_RELEASE_HELD_EVENT``
        once. Skipping this pre-check changes nothing about correctness
        -- ``register_wake`` refuses the claim either way -- it only
        saves the wasted round trip. Either way nothing is written to
        ``wake_deliveries`` and the wake this candidate already occupies
        stays exactly as it was (``pending`` if it was never released
        before).

        Sol correction c90233bb (packet 2): a caller that read its own
        eligibility candidate SEPARATELY (e.g. an admission catch-up
        pass) and means to journal delivery causation for that exact
        candidate must pin it via ``expected_event_id``. This call's own
        ``next_releasable_candidate`` read above is independent of any
        such earlier read -- the oldest pending candidate can change
        between the two (a settlement, a supersession) -- so when
        ``expected_event_id`` is given and this read names a different
        event (or none at all), NO delivery is attempted and
        :class:`ReleaseSkipped` names both identities; only when the two
        agree does this proceed to attempt delivery of that SAME
        candidate, reported as :class:`ReleaseOutcome`. A caller that
        passes no ``expected_event_id`` (every existing caller today)
        keeps exactly today's un-pinned behavior.

        INFRA-283: ``step_over=False`` attempts the head ONLY -- the
        issue-scoped CLI ``retry``, which must never deliver another
        issue's candidate. A head that cannot be attempted is returned as
        :class:`ReleaseBlocked` with its own reason, and the head's own
        :class:`ReleaseOutcome` (an occupied publication slot included)
        ends the pass; the walk below never runs.
        """

        if self._delivery is None:
            return None
        self._slot_waited.discard(project_key)
        # INFRA-404: the bounded walk. The head is tried first, exactly as
        # before. When its publication answers "another pull request
        # holds the one open slot" -- or when it cannot be attempted at
        # all (held, graph-blocked, a pending coordinator decision) --
        # the pass goes on to the next pending
        # wake: the candidate whose branch OWNS that open pull request (a
        # corrected resubmission, or a pull request somebody opened by
        # hand) may be queued behind the head, and only reviewing it can
        # ever free the slot. Publication's own GitHub discovery decides
        # who that is -- the owner adopts its pull request and is
        # delivered; any other candidate gets the same "occupied" answer,
        # keeps its row and its place, and the walk moves on. Nothing is
        # inferred from journal history, and at most
        # ``RELEASE_WALK_LIMIT`` wakes are tried per pass.
        tried: list[str] = []
        owner: str | None = None
        head_outcome: ReleaseOutcome | None = None
        for _ in range(RELEASE_WALK_LIMIT):
            event = self._owner_next(project_key, owner)
            owner = None
            from_owner = event is not None
            if event is None:
                event = self._merger.next_releasable_candidate(
                    project_key, skip_event_ids=tuple(tried)
                )
            if (
                not tried
                and expected_event_id is not None
                and (event is None or event.event_id != expected_event_id)
            ):
                return ReleaseSkipped(
                    reason="candidate_changed",
                    expected_event_id=expected_event_id,
                    actual_event_id=None if event is None else event.event_id,
                )
            if event is None:
                break
            outcome = await self._release_one(project_key, event)
            tried.append(event.event_id)
            if not step_over:
                return outcome
            if isinstance(outcome, ReleaseBlocked):
                # A held or blocked candidate is STEPPED OVER, head
                # included. It used to abort the whole pass when it was
                # the head, which let one candidate its graph, its
                # system hold or a pending coordinator decision refuses
                # starve every candidate queued behind it for as long as
                # the refusal lasted -- ``next_releasable_candidate``
                # keeps returning that same oldest row, so no later pass
                # ever got past it either. Stepping over costs the
                # refused candidate nothing: the skip list is per-pass
                # and durable-free, it keeps its row, its state and its
                # place, and the next pass tries it FIRST again
                # (oldest ``created_at`` first). Nothing is released out
                # of order that could have been released in order.
                # A system hold is GLOBAL -- nothing behind the head can
                # be released either -- so it ends the pass here.
                if self._system_hold() is not None:
                    return None
                continue
            if outcome.reason != PUBLICATION_SLOT_OCCUPIED:
                if _owner_also_waits(from_owner, outcome.reason):
                    continue
                return outcome
            if head_outcome is None:
                head_outcome = outcome
            # INFRA-447: publication just named the head ref holding the
            # slot. Go STRAIGHT to the pending wake that owns it -- a
            # corrected resubmission gets a new wake at the queue TAIL,
            # so on a queue deeper than ``RELEASE_WALK_LIMIT`` the walk
            # alone never reached it and nothing was ever released.
            owner = self._owner_of_the_open_pull(project_key, outcome.result, tried)
        # INFRA-383 advance-review offers are NOT made here: a release
        # pass runs only while nothing holds the Reviewer, and INFRA-584
        # offers while it reviews too. The seat driver's own per-tick
        # step (:meth:`offer_queued_reviews`) is their one call site; at
        # a cap of 1 it offers only right after a pass that ended here.
        if head_outcome is not None:
            self._slot_waited.add(project_key)
        return head_outcome

    def _advance_offer_skip(
        self,
        project_key: str,
        event: WakeEvent,
        channel: ReviewerChannel,
        integration_head: Callable[[], str] | None,
    ) -> str | None:
        """The one per-candidate step the advance-review offer walk
        (:meth:`offer_queued_reviews`) runs before offering ``event``:
        why it must NOT be offered now, or ``None`` when it may be.

        * ``"evidence"`` -- a ``review.advance_evidence`` event already
          exists for its exact (event, candidate sha);
        * ``"resubmitted"`` -- the same issue has since registered a
          later wake (:meth:`_resubmitted_since`);
        * ``"held"`` -- the release walk itself would step over it this
          pass: a pending coordinator action for this exact event, or a
          review graph that does not permit it -- the SAME two reads
          :meth:`_release_one` makes (``_pending_coordinator_action``,
          ``review_readiness``), without their journals. It gets no new
          offer; a FETCHED offer it holds stays live, an unfetched one is
          retired (:meth:`offer_queued_reviews`);
        * ``"refused"`` -- ``advance-review`` would refuse it on arrival,
          on its own read-only submission gates (self-review, incomplete
          provenance, a held review) or as stale against
          ``integration_head()``. Journaled once
          (:data:`ADVANCE_OFFER_SKIPPED_EVENT`) so a permanently refused
          candidate never blocks the next offer; its review happens at
          the slot.

        ``integration_head`` is the pass's one memoized fetch of the
        integration branch; its :class:`IntegrationHeadUnresolved`
        propagates, unjournaled -- a failed fetch says nothing about
        this candidate. ``None`` is the retire-only pass: the reads
        above run (DB only), the submission gates and staleness do NOT
        -- no git, no journal -- and ``None`` is returned for a
        candidate they would have judged. Only the once-per-wake
        refusal row is ever written."""

        if ReviewService.advance_evidence_recorded(
            self._database, project_key, event.event_id, event.candidate_sha
        ):
            return "evidence"
        if self._resubmitted_since(project_key, event):
            return "resubmitted"
        if (
            self._pending_coordinator_action(
                project_key, event.issue_id, event.event_id
            )
            is not None
            or not review_readiness(
                self._database,
                project_key=project_key,
                issue_id=event.issue_id,
                now=self._now(),
            ).permitted
        ):
            return "held"
        if integration_head is None:
            return None
        refused = self._advance_gate_refusal(project_key, event, channel)
        if refused is None:
            refused = self._advance_staleness(project_key, event, integration_head)
        if refused is not None:
            self._journal_advance(
                ADVANCE_OFFER_SKIPPED_EVENT, project_key, event, refused
            )
            return "refused"
        return None

    def _advance_offer_cap(self, project_key: str) -> int:
        """INFRA-584: the project's ``advance_review_offers`` -- how many
        advance-review offers its Reviewer seat may hold at once. ``1``
        for a project with no configuration here."""

        project = self._projects.get(project_key)
        return int(getattr(project, "advance_review_offers", 1))

    def _integration_head_once(self, project_key: str) -> Callable[[], str]:
        """INFRA-584: ``origin/<integration_branch>``'s head, fetched at
        most ONCE per offer pass (on first use, so a pass that checks no
        candidate's staleness fetches nothing). A failed fetch raises
        :class:`IntegrationHeadUnresolved` and is retried by the next
        pass, never remembered."""

        resolved: list[str] = []

        def head() -> str:
            if not resolved:
                resolved.append(
                    self._reviews.fetch_integration_head(
                        project_key=project_key, git=self._git
                    )
                )
            return resolved[0]

        return head

    def offer_queued_reviews(self, project_key: str) -> tuple[str, ...]:
        """INFRA-383 / INFRA-584: offer queued candidates to the Reviewer
        seat for INFRA-444 advance review, one offer per candidate, until
        the seat holds ``advance_review_offers`` live offers, and retire
        every unfetched offer that can no longer be answered. Returns the
        dispatch keys of the offers delivered by THIS call, in order.

        The ONE offer walk, at every cap; its one production call site is
        the seat driver's per-tick ``advance_offers`` step
        (``merger_session.SeatReviewDriver``), which runs whether or not
        a wake holds the Reviewer. The real review wake stays one at a
        time: nothing here touches ``wake_deliveries``, claims the
        reviewer, opens a pull request or changes any release order --
        every offered candidate stays ``pending`` in its place.

        * **Order.** Pending wakes in release order
          (:func:`pending_wakes_in_release_order`), the seat's dispatch
          holder excluded (its review wake is already out), bounded like
          the release walk to the first :data:`RELEASE_WALK_LIMIT`: a
          candidate deeper in the queue is never offered ahead of
          reachable ones.
        * **Skipped.** Every candidate :meth:`_advance_offer_skip` names:
          advance evidence for its exact sha, a later resubmission of its
          issue, a pending coordinator action or graph block (the release
          walk's own step-over reads), or a refusal ``advance-review``
          would give on arrival (journaled once).
        * **Cap 1.** Exactly INFRA-383's rule: the gated walk runs, and an
          offer goes out, only on the call right after a release pass
          that ended with every candidate it reached waiting on the
          occupied slot (:meth:`release_next_candidate` notes it; this
          call clears the note), and only while the Reviewer is free --
          no dispatch holder, no outstanding wake. Every other cap-1
          call -- the Reviewer reviewing, the slot free, a paced tick --
          is RETIRE-ONLY: the DB-only skip reads (evidence,
          resubmission, held) and the retirement below, with no
          submission gate, no staleness, no integration fetch and no
          skip journal. So a cap-1 project fetches and journals exactly
          when, and as often as, its release pass does.
        * **Cap > 1.** The gated walk runs on every call, including
          while the Reviewer reviews.
        * **Live.** A LIVE offer is an ``advance_review`` packet under
          the channel's current binding for a reachable candidate: one
          ``published`` or ``received`` for a candidate that may be
          offered, or one ``received`` for a ``held`` candidate. New
          offers go out only up to ``cap - live``. Advisory, with no
          compare-and-set: the ``packet-fetch`` and ``advance-review``
          CLI handlers write too, but they only move an offer from
          ``published`` to ``received`` or record its evidence, so a race
          can only make this pass under-count and offer later, never
          exceed the cap.
        * **Retire.** Every other ``published`` offer of the project --
          its candidate released (the dispatch holder), withdrawn,
          rejected, merged, resubmitted, answered, refused or ``held``,
          or offered under an earlier binding (a seat rotation) -- is
          superseded by exact dispatch key with its channel event (the
          delivery's ``retire_advance_offers``), at every cap. A retired
          key is never re-offered under the same binding (the deliverer
          short-circuits a recorded key), so a ``held`` candidate that
          later becomes releasable gets no second offer from this seat
          binding: it gets its ordinary review wake at the slot, like any
          candidate without evidence.
          A fetched (``received``) offer is never touched; it is never
          consumed for anything but its exact event under the current
          binding.
        * **Replay.** An offer's dispatch key is a pure function of
          (project, event, thread, generation, body); a candidate whose
          offer is already live is not re-offered, and the deliverer
          short-circuits any recorded key with zero writes, so a repeated
          call writes nothing.
        * **Fetch.** ``origin/<integration_branch>`` is fetched at most
          once per gated pass (:meth:`_integration_head_once`), and only
          when some candidate reaches the staleness check. A failed fetch
          ends the pass with ``()``: no offer, no retirement and no
          staleness row. A gate refusal the pass journaled BEFORE the
          fetch was needed stays -- it does not depend on the fetch --
          and the next pass retries the rest.

        ``()`` -- zero writes -- when the delivery has no offer surface
        (the Codex App-Server transport), a system hold is present, or
        the channel is not ready.
        """

        slot_waited = project_key in self._slot_waited
        self._slot_waited.discard(project_key)
        offer = getattr(self._delivery, "offer_advance_review", None)
        held_offer = getattr(self._delivery, "received_advance_offer", None)
        if offer is None or held_offer is None:
            return ()
        if self._system_hold() is not None:
            return ()
        channel = self._merger.read_channel(project_key)
        if channel is None or channel.state != "ready":
            return ()
        cap = self._advance_offer_cap(project_key)
        # ``Database.execute`` is the connection-shaped read the holder
        # query needs; no transaction is taken for a pure read.
        holder = _seat_dispatch_holder(cast(Any, self._database), project_key)
        retire_only = cap <= 1 and (
            not slot_waited
            or holder is not None
            or self.outstanding_wake(project_key) is not None
        )
        queued = [
            event
            for event in pending_wakes_in_release_order(self._database, project_key)
            if event.event_id != holder
        ]
        reachable = queued[:RELEASE_WALK_LIMIT]
        integration_head = (
            None if retire_only else self._integration_head_once(project_key)
        )
        keep: list[WakeEvent] = []
        live = 0
        fresh: list[WakeEvent] = []
        try:
            for event in reachable:
                skip = self._advance_offer_skip(
                    project_key, event, channel, integration_head
                )
                if skip == "held":
                    # Not kept: its unfetched offer is retired; a fetched
                    # one is never touched and still holds its place.
                    if (
                        held_offer(
                            project_key,
                            event,
                            thread_id=channel.thread_id,
                            generation=channel.generation,
                            states=("received",),
                        )
                        is not None
                    ):
                        live += 1
                    continue
                if skip is not None:
                    continue
                keep.append(event)
                if (
                    held_offer(
                        project_key,
                        event,
                        thread_id=channel.thread_id,
                        generation=channel.generation,
                        states=("published", "received"),
                    )
                    is not None
                ):
                    live += 1
                else:
                    fresh.append(event)
        except IntegrationHeadUnresolved:
            return ()
        keep.extend(
            event
            for event in queued[RELEASE_WALK_LIMIT:]
            if not self._resubmitted_since(project_key, event)
        )
        # Every delivery with an offer surface (checked above) retires.
        cast(Any, self._delivery).retire_advance_offers(
            project_key,
            tuple(keep),
            thread_id=channel.thread_id,
            generation=channel.generation,
        )
        if retire_only:
            return ()
        offered: list[str] = []
        for event in fresh:
            if live + len(offered) >= cap:
                break
            dispatched = offer(
                project_key,
                event,
                thread_id=channel.thread_id,
                generation=channel.generation,
                issue_scoped=cap > 1,
            )
            # ``None``: the seat refused (zero writes) or this exact key is
            # already recorded in a retired state -- either way nothing
            # was offered and the cap is not spent.
            if dispatched is not None:
                offered.append(str(dispatched))
        return tuple(offered)

    def _advance_gate_refusal(
        self, project_key: str, event: WakeEvent, channel: ReviewerChannel
    ) -> str | None:
        """The reason ``advance-review`` would refuse ``event`` under the
        ready ``channel`` on its read-only :meth:`check_submission_gates`
        (the exact gates it runs first), or ``None``. Zero writes."""

        try:
            self.check_submission_gates(
                project_key,
                issue_id=event.issue_id,
                event_id=event.event_id,
                candidate_sha=event.candidate_sha,
                reviewed_thread_id=channel.thread_id,
                reviewed_generation=channel.generation,
            )
        except SubmissionRejected as error:
            return f"refused: {error}"
        return None

    def _advance_staleness(
        self,
        project_key: str,
        event: WakeEvent,
        integration_head: Callable[[], str],
    ) -> str | None:
        """The reason advance-review would refuse ``event`` as stale on
        arrival (:meth:`ReviewService.advance_evidence_staleness_against`
        the pass's one fetched ``integration_head``, over its immutable
        manifest's base and changed files), or ``None`` when it is
        fresh. :class:`IntegrationHeadUnresolved` propagates."""

        try:
            snapshot = read_manifest_snapshot(
                Path(event.manifest_path),
                root=self._manifest_root,
                expected_digest=event.manifest_digest,
            )
        except ManifestError as error:
            return f"immutable manifest is invalid: {error}"
        manifest = snapshot.manifest
        return self._reviews.advance_evidence_staleness_against(
            project_key=project_key,
            base_sha=manifest.base_sha,
            changed_files=manifest.changed_files,
            head=integration_head(),
            git=self._git,
        )

    def _journal_advance(
        self, event_type: str, project_key: str, event: WakeEvent, reason: str
    ) -> None:
        """Journal one INFRA-383 advance-review event, once per wake."""

        if self._ever_journaled(event_type, project_key, event.event_id):
            return
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type=event_type,
                    aggregate_type="wake_delivery",
                    aggregate_id=f"wake:{project_key}:{event.event_id}",
                    correlation_id=event.event_id,
                    actor="merger_turns",
                    payload={
                        "project_key": project_key,
                        "issue_id": event.issue_id,
                        "candidate_sha": event.candidate_sha,
                        "reason": reason,
                    },
                ),
            )

    def _consumable_advance_evidence(
        self, project_key: str, event: WakeEvent
    ) -> tuple[str, dict[str, Any]] | None:
        """INFRA-383 slice 2: the received offer key and the recorded
        'clear' evidence payload the release of ``event`` can consume
        instead of a fresh review turn, or ``None`` -- the ordinary
        review wake.

        Consumable only when every identity still holds: evidence exists
        for this EXACT (project, event, candidate sha); the issue has no
        later submission; the evidence was recorded by the channel's
        CURRENT thread and generation (``submit-review``'s own binding
        gate); the seat durably received this candidate's offer under
        that binding (the receipt the wake is admitted on); and the
        integration branch has not moved under the candidate's files
        since the evidence's base. Each miss after evidence exists is
        journaled (:data:`ADVANCE_EVIDENCE_IGNORED_EVENT`) with its
        reason; so is evidence recorded only for an earlier sha of the
        same issue (``candidate_moved``).
        """

        received = getattr(self._delivery, "received_advance_offer", None)
        if received is None:
            return None
        row = self._database.execute(
            "SELECT payload_json FROM events WHERE event_id = ?",
            (
                ReviewService.advance_evidence_event_id(
                    project_key, event.event_id, event.candidate_sha
                ),
            ),
        ).fetchone()
        if row is None:
            prefix = f"event:review.advance_evidence:{project_key}:"
            moved = self._database.execute(
                "SELECT 1 FROM events WHERE event_type = "
                "'review.advance_evidence' AND substr(event_id, 1, ?) = ? "
                "AND json_extract(payload_json, '$.issue_id') = ? "
                "AND json_extract(payload_json, '$.candidate_sha') != ? "
                "LIMIT 1",
                (len(prefix), prefix, event.issue_id, event.candidate_sha),
            ).fetchone()
            if moved is not None:
                self._journal_advance(
                    ADVANCE_EVIDENCE_IGNORED_EVENT,
                    project_key,
                    event,
                    "candidate_moved: evidence names an earlier sha",
                )
            return None
        evidence = dict(json.loads(row["payload_json"]))
        reason: str | None = None
        channel = self._merger.read_channel(project_key)
        offer_key: str | None = None
        if self._resubmitted_since(project_key, event):
            reason = "superseded: the issue was resubmitted"
        elif channel is None or channel.state != "ready":
            return None
        elif (
            str(evidence.get("reviewer_thread_id")) != channel.thread_id
            or evidence.get("reviewer_generation") != channel.generation
        ):
            reason = "reviewer_binding_moved"
        else:
            offer_key = received(
                project_key,
                event,
                thread_id=channel.thread_id,
                generation=channel.generation,
            )
            if offer_key is None:
                reason = "offer_not_received"
            else:
                stale = self._reviews.advance_evidence_staleness_reason(
                    project_key=project_key,
                    base_sha=str(evidence["base_sha"]),
                    changed_files=tuple(evidence["changed_files"]),
                    git=self._git,
                )
                if stale is not None:
                    reason = f"stale: {stale}"
        if reason is not None or offer_key is None:
            self._journal_advance(
                ADVANCE_EVIDENCE_IGNORED_EVENT,
                project_key,
                event,
                reason or "offer_not_received",
            )
            return None
        return str(offer_key), evidence

    async def _consume_advance_evidence(
        self, project_key: str, event: WakeEvent, evidence: dict[str, Any]
    ) -> None:
        """Submit the recorded 'clear' evidence as the exact-head verdict
        through the ordinary :meth:`submit_review` (approval, pull
        request discovery, CI, merge). A refusal leaves the wake
        admitted with no review packet, so the ordinary review wake is
        re-offered to the seat instead and the reason journaled."""

        try:
            outcome = await self.submit_review(
                project_key,
                issue_id=event.issue_id,
                event_id=event.event_id,
                candidate_sha=event.candidate_sha,
                reviewed_thread_id=str(evidence["reviewer_thread_id"]),
                reviewed_generation=int(evidence["reviewer_generation"]),
                # The stored document is ``parse_verdict``'s normalized
                # envelope; restore the reviewer's original label so the
                # submitted verdict keeps it (ACCEPT_WITH_REVIEWER_FIX).
                verdict_json=_original_label_verdict_json(
                    str(evidence["verdict_json"])
                ),
            )
        except (SubmissionRejected, ReworkSettlementBlocked) as error:
            self._journal_advance(
                ADVANCE_EVIDENCE_IGNORED_EVENT,
                project_key,
                event,
                f"submission_refused: {error}",
            )
            self._advance_fallback_review(project_key, event)
            return
        self._journal_advance(
            ADVANCE_EVIDENCE_CONSUMED_EVENT, project_key, event, outcome.kind
        )

    def _advance_fallback_review(self, project_key: str, event: WakeEvent) -> None:
        """Offer an admitted-on-its-offer wake whose evidence was not
        consumed the ordinary review wake instead
        (:data:`ADVANCE_FALLBACK_NOTICE`), under the channel's CURRENT
        ready binding -- the one ``submit-review`` will require.
        Idempotent on the redispatch's own dispatch key; nothing when
        the channel is not ready or the delivery has no redispatch."""

        redispatch = getattr(self._delivery, "redispatch_review_wake", None)
        channel = self._merger.read_channel(project_key)
        if redispatch is None or channel is None or channel.state != "ready":
            return
        redispatch(
            project_key,
            event,
            thread_id=channel.thread_id,
            generation=channel.generation,
            notice=ADVANCE_FALLBACK_NOTICE,
        )

    async def resume_advance_consumption(self, project_key: str) -> str | None:
        """Finish an interrupted consumption (INFRA-383 slice 2); the
        event id re-driven, or ``None``.

        A wake admitted on its received advance offer's dispatch key
        carries no review packet: the seat already answered. If the
        process stopped between that admission and
        :meth:`_consume_advance_evidence`, the wake stays outstanding
        with no submission and nothing else would ever drive it, so the
        seat driver's tick (``SeatReviewDriver._review_step``) re-drives
        it here while it is still ``delivered``/``admitted``, was never
        journaled consumed, and has had no fallback review packet.
        Consumability is re-decided first
        (:meth:`_consumable_advance_evidence`: resubmission, binding,
        offer receipt, staleness against the integration branch NOW);
        a miss is journaled with its reason and takes the fallback
        review wake (:meth:`_advance_fallback_review`), never a
        submission on evidence that is no longer valid.
        ``submit_review`` owns the replay of an already-submitted
        verdict, and a refusal lands on the same idempotent fallback.
        """

        rows = self._database.execute(
            "SELECT w.status, w.issue_id, w.candidate_sha, w.base_sha, "
            "w.manifest_path, w.event_id, w.manifest_digest "
            "FROM wake_deliveries AS w JOIN seat_packets AS p "
            "ON p.dispatch_key = w.dispatch_key "
            "WHERE w.project_key = ? "
            "AND w.state IN ('delivered', 'admitted') "
            "AND p.packet_type = 'advance_review' "
            "AND NOT EXISTS (SELECT 1 FROM seat_packets AS r "
            "WHERE r.packet_type = 'review_wake' AND r.subject_ref = "
            "'wake:' || w.project_key || ':' || w.event_id) "
            "ORDER BY w.rowid",
            (project_key,),
        ).fetchall()
        for row in rows:
            event = _row_to_event(row)
            if self._ever_journaled(
                ADVANCE_EVIDENCE_CONSUMED_EVENT, project_key, event.event_id
            ):
                continue
            channel = self._merger.read_channel(project_key)
            if channel is None or channel.state != "ready":
                # Neither consumption nor the fallback can be decided
                # without a ready binding: wait for one.
                return None
            # Re-decide consumability exactly as the release did: the
            # issue may have been resubmitted, the binding rotated, or
            # the integration branch moved under the candidate's files
            # while the process was down. A miss is journaled there and
            # takes the same fallback as a refused submission.
            consumable = self._consumable_advance_evidence(project_key, event)
            if consumable is None:
                self._advance_fallback_review(project_key, event)
            else:
                await self._consume_advance_evidence(
                    project_key, event, consumable[1]
                )
            return event.event_id
        return None

    def _resubmitted_since(self, project_key: str, event: WakeEvent) -> bool:
        """True when the same issue registered a LATER wake than
        ``event`` (a resubmission carries its own new ``event_id``). The
        older wake stays ``pending`` until its own release is refused
        at admission (its branch head moved), so it is not worth an
        advance review: the successor is offered instead."""

        row = self._database.execute(
            "SELECT 1 FROM wake_deliveries AS this "
            "WHERE this.project_key = ? AND this.event_id = ? "
            f"AND {resubmitted_since_sql('this')} LIMIT 1",
            (project_key, event.event_id),
        ).fetchone()
        return row is not None

    async def publication_still_waits(self, project_key: str) -> bool:
        """INFRA-404: True when every candidate the next release pass
        could try is still waiting for the one open pull-request slot
        (or was refused before any claim -- graph-blocked, or fenced
        behind an identity-ambiguous predecessor) -- so there is nothing
        to open a reviewer session for.

        Runs the delivery adapter's publication-only step (GitHub +
        SQLite under the ordinary reviewer claim; no App Server) over the
        same owner-first-then-bounded-walk reachability as
        :meth:`release_next_candidate` (INFRA-447), so it stops
        answering ``True`` as soon as the pending wake that OWNS the
        open pull request is reachable AND can publish. As a side effect
        a candidate whose slot has freed gets its pull request published
        right here, even while the reviewer runtime is unreachable.
        ``False`` whenever anything else is true (nothing pending, a
        hold, no publication step wired, any other outcome -- except an
        owner that could not publish either, which is advisory and
        stepped over, :func:`_owner_also_waits`): the ordinary release
        pass then decides, exactly as before."""

        publish = getattr(self._delivery, "publish_pending", None)
        if publish is None or self._system_hold() is not None:
            return False
        tried: list[str] = []
        owner: str | None = None
        for _ in range(RELEASE_WALK_LIMIT):
            # INFRA-447: the same owner-first rule as
            # :meth:`release_next_candidate`, so this stops answering
            # "still waiting" as soon as the owner of the open pull
            # request is pending and publishable -- however deep it
            # sits.
            event = self._owner_next(project_key, owner)
            owner = None
            from_owner = event is not None
            if event is None:
                event = self._merger.next_releasable_candidate(
                    project_key, skip_event_ids=tuple(tried)
                )
            if event is None:
                break
            result = await publish(project_key, event)
            # A graph-blocked candidate is stepped over exactly like a
            # slot-occupied one (``register_wake`` refused it before any
            # claim, so it keeps its row and its place): the candidates
            # behind it can still be published. So is one refused
            # ``predecessor_ambiguous`` (INFRA-380's identity fence),
            # which means the very same thing at this point -- refused
            # before any claim, row and place kept, and the slot is
            # still held. So is an owner that could not publish either
            # (:func:`_owner_also_waits`). Any OTHER answer ends the
            # walk and the ordinary release pass decides.
            reason = getattr(result, "reason", None)
            if reason not in (
                PUBLICATION_SLOT_OCCUPIED,
                "graph_blocked",
                WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS,
            ) and not _owner_also_waits(from_owner, reason):
                return False
            tried.append(event.event_id)
            # ``None`` for any reason but "slot occupied", so a stepped-over
            # owner leaves the next step on the ordinary walk.
            owner = self._owner_of_the_open_pull(project_key, result, tried)
        return bool(tried)

    def _owner_of_the_open_pull(
        self, project_key: str, result: object, tried: list[str]
    ) -> str | None:
        """INFRA-447: the event id of the pending wake that owns a pull
        request holding the one open publication slot, from the head
        IDENTITIES publication's own GitHub discovery just reported
        (``QueueDeliveryResult.occupied_heads``, non-empty for
        :data:`PUBLICATION_SLOT_OCCUPIED` and nothing else); ``None``
        when the result is any other outcome, when no head was reported
        (every occupant is a fork), when no pending wake is AT one of
        those heads (a pull request opened by hand, or a branch
        force-pushed past every registered candidate), or when this pass
        already tried the one that is.

        A wake is the owner only when its ``branch`` AND its
        ``candidate_sha`` are the pull request's head: matching the name
        alone delivered whichever wake happened to sit on a reused or
        force-pushed branch, and publication then answered
        ``pull_request_head_mismatch``, which is not
        :data:`PUBLICATION_SLOT_OCCUPIED` -- it ended the release pass
        and made :meth:`publication_still_waits` answer ``False`` while
        the slot was still held, so the daemon opened an App Server
        session once per catch-up interval indefinitely.

        Every reported head is tried, first match wins, because the
        single-slot rule is enforced by the very check that reports them
        -- a hand-opened pull request can sit beside the Harness one,
        and GitHub's list order says nothing about which is which.

        ``None`` means "fall back to INFRA-404's bounded walk", which is
        exactly today's behaviour. Nothing durable is read or written
        here beyond those lookups, and nothing is inferred from journal
        history.
        """

        if getattr(result, "reason", None) != PUBLICATION_SLOT_OCCUPIED:
            return None
        heads = getattr(result, "occupied_heads", ())
        for head in heads:
            branch, candidate_sha = head
            owner = self._merger.pending_wake_owning_head(
                project_key, branch, candidate_sha
            )
            if owner is not None and owner not in tried:
                return owner
        return None

    def _owner_next(self, project_key: str, owner: str | None) -> WakeEvent | None:
        """INFRA-447: that owner's own releasable wake, under the SAME
        one-candidate-at-a-time gate every other release read runs
        (:meth:`CodexMerger.releasable_exact_candidate`). ``None`` -- no
        owner, or a gate that refuses it -- leaves the caller on the
        ordinary bounded walk. Order is never chosen here: this is
        reachability only.
        """

        if owner is None:
            return None
        return self._merger.releasable_exact_candidate(project_key, owner)

    async def _release_one(
        self, project_key: str, event: WakeEvent
    ) -> ReleaseOutcome | ReleaseBlocked:
        """Attempt the release of exactly ``event`` through the ordinary
        delivery adapter; :class:`ReleaseBlocked` when a hold, a pending
        coordinator action or the review graph keeps it from being
        attempted."""

        # INFRA-339 packet 1 (Sol correction 03f54358): a pending Merger
        # coordinator action for this EXACT event (matched on its own
        # work_ref, the event_id) holds the release outright -- this is
        # the same exact-dependency gate ``CodexQueueDelivery.deliver``
        # itself enforces, checked here too so the wasted admission dry
        # run and delivery round trip are skipped.
        #
        # INFRA-563 part 4: a wake held only on a stale binding revision
        # is renewed first (``CodexMerger.renew_stale_review_bindings``),
        # which also resolves the ``graph_blocked`` action the hold
        # filed for this exact event -- so that decision no longer holds
        # the release below. Never while the system hold is set.
        if self._system_hold() is None:
            self._merger.renew_stale_review_bindings(
                project_key, event, source="release"
            )
        pending_decision = self._pending_coordinator_action(
            project_key, event.issue_id, event.event_id
        )
        if pending_decision is not None:
            self._journal_coordinator_action_held(
                project_key,
                event.issue_id,
                event.event_id,
                decision_id=pending_decision,
                phase="release",
            )
            return ReleaseBlocked(event.event_id, "coordinator_action_pending")
        pre_check = self._system_hold()
        if pre_check is not None:
            self._journal_release_held(project_key, event, pre_check)
            return ReleaseBlocked(event.event_id, "system_held")
        # INFRA-339: the same CHEAP, purely advisory pre-check for the
        # review admission graph predicate -- the AUTHORITATIVE refusal
        # (with its own transaction-local, same-dedup-shape journal
        # entry) happens inside ``codex_merger.CodexMerger.
        # register_wake``/``admit_wake`` on the connection that would
        # actually claim/adopt the wake. This only saves the wasted dry
        # run and delivery round trip when the graph already refuses;
        # skipping it changes nothing about correctness.
        readiness = review_readiness(
            self._database,
            project_key=project_key,
            issue_id=event.issue_id,
            now=self._now(),
        )
        if not readiness.permitted:
            self._journal_graph_blocked(project_key, event, readiness)
            return ReleaseBlocked(event.event_id, "graph_blocked")
        # INFRA-383 slice 2: recorded advance evidence this release can
        # consume, decided on the undecorated event (the offer's body was
        # rendered from it).
        consumable = self._consumable_advance_evidence(project_key, event)
        # INFRA-200: a purely advisory, read-only dry run of admission's
        # LOCAL checks only (``external_gates=False`` -- no remote head,
        # base policy, or intake gate; no credential, no durable write)
        # against the reviewer channel's OWN current generation, which
        # this call can only ever match -- so this can reject only on a
        # genuine manifest/envelope mismatch, never on staleness. Its
        # sole purpose here is the administrative-drift hint
        # (``AdmittedCandidate.drift``) this release's wake carries into
        # Sol's intake message; any rejection is swallowed and the
        # candidate is still released, unhinted, exactly as before this
        # existed -- the hint never gates or delays a release, and the
        # settlement-time admission this release is eventually reviewed
        # under is completely unaffected.
        channel = self._merger.read_channel(project_key)
        if channel is not None and channel.state == "ready":
            try:
                admitted = self._admission.validate_only(
                    project_key,
                    event,
                    received_generation=channel.generation,
                    external_gates=False,
                )
            except CandidateRejected:
                pass
            else:
                event = wake_event_with_drift_hint(event, admitted.drift)
        # INFRA-330: no second pre-write check here any more -- that
        # pattern (a separate short transaction immediately before
        # ``deliver``) is exactly the race Sol's correction found: off
        # can still commit between it and the delivery adapter's own
        # write. ``self._delivery.deliver`` -> ``CodexQueueDelivery.
        # deliver`` -> ``CodexMerger.register_wake`` now evaluates the
        # hold itself, on the very connection that would claim the wake,
        # so nothing more is needed here; a hold committed at any point
        # up to that write is honored.
        if consumable is None:
            result = await self._delivery.deliver(project_key, event)
        else:
            offer_key, evidence = consumable
            result = await self._delivery.deliver(
                project_key, event, advance_offer_key=offer_key
            )
            dispatched = self._database.execute(
                "SELECT dispatch_key FROM wake_deliveries "
                "WHERE project_key = ? AND event_id = ?",
                (project_key, event.event_id),
            ).fetchone()
            if (
                result.delivered
                and dispatched is not None
                and dispatched["dispatch_key"] == offer_key
            ):
                # Admitted on the seat's receipt of the offer: no second
                # review turn. The evidence IS the exact-head verdict.
                await self._consume_advance_evidence(
                    project_key, event, evidence
                )
        return ReleaseOutcome(
            event_id=event.event_id,
            delivered=result.delivered,
            reason=result.reason,
            result=result,
        )

    def _journal_release_held(
        self,
        project_key: str,
        event: WakeEvent,
        hold_reason: str,
    ) -> None:
        """Journal :data:`MERGER_RELEASE_HELD_EVENT` for the cheap
        pre-check's early exit, at most once per wake.

        INFRA-330 correction: this is ADVISORY only now -- the
        authoritative refusal (and its own, transaction-local journal
        entry, same dedup shape) happens inside ``codex_merger.
        CodexMerger.register_wake`` itself. Opens its own short
        transaction (this never runs on the delivery transaction, since
        this pre-check short-circuits before ever reaching it).
        """

        aggregate_id = f"wake:{project_key}:{event.event_id}"

        def _append(target: sqlite3.Connection) -> None:
            already = target.execute(
                "SELECT 1 FROM events WHERE event_type = ? "
                "AND aggregate_id = ? LIMIT 1",
                (MERGER_RELEASE_HELD_EVENT, aggregate_id),
            ).fetchone()
            if already is not None:
                return
            self._events.append(
                target,
                EventInput(
                    event_type=MERGER_RELEASE_HELD_EVENT,
                    aggregate_type="wake_delivery",
                    aggregate_id=aggregate_id,
                    correlation_id=event.event_id,
                    actor="merger_turns",
                    payload={
                        "project_key": project_key,
                        "issue_id": event.issue_id,
                        "system_hold": hold_reason,
                    },
                ),
            )

        with self._database.transaction() as new_connection:
            _append(new_connection)

    def _journal_coordinator_action_held(
        self,
        project_key: str,
        issue_id: str,
        event_id: str,
        *,
        decision_id: str,
        phase: str,
    ) -> None:
        """Journal :data:`MERGER_COORDINATOR_ACTION_HELD_EVENT`, at most
        once per ``(decision_id, phase)`` (INFRA-339 packet 1).

        Deduped on the DECISION, not the wake: every ``release_next_
        candidate``/``_settle_wake`` call that finds the SAME pending
        decision still blocking this event journals nothing further,
        so a durably held candidate does not spam the event log on
        every maintenance tick while it stays blocked. ``phase`` is
        ``"release"`` or ``"settlement"`` -- the two independent call
        sites -- so both are observable even though they dedupe
        independently against the identical decision.
        """

        aggregate_id = f"decision:{decision_id}"

        def _append(target: sqlite3.Connection) -> None:
            already = target.execute(
                "SELECT 1 FROM events WHERE event_type = ? AND aggregate_id = ? "
                "AND json_extract(payload_json, '$.phase') = ? LIMIT 1",
                (MERGER_COORDINATOR_ACTION_HELD_EVENT, aggregate_id, phase),
            ).fetchone()
            if already is not None:
                return
            self._events.append(
                target,
                EventInput(
                    event_type=MERGER_COORDINATOR_ACTION_HELD_EVENT,
                    aggregate_type="operator_decision",
                    aggregate_id=aggregate_id,
                    correlation_id=event_id,
                    actor="merger_turns",
                    payload={
                        "project_key": project_key,
                        "issue_id": issue_id,
                        "event_id": event_id,
                        "decision_id": decision_id,
                        "phase": phase,
                    },
                ),
            )

        with self._database.transaction() as new_connection:
            _append(new_connection)

    def _journal_graph_blocked(
        self,
        project_key: str,
        event: WakeEvent,
        readiness: ReviewReadiness,
    ) -> None:
        """Journal :data:`MERGER_GRAPH_BLOCKED_EVENT` for the cheap
        pre-check's early exit, at most once per (wake, reason).

        INFRA-339: this is ADVISORY only -- the authoritative refusal
        (and its own transaction-local journal entry, same dedup shape)
        happens inside ``codex_merger.CodexMerger.register_wake``/
        ``admit_wake`` itself. Opens its own short transaction (this
        never runs on the delivery transaction, since this pre-check
        short-circuits before ever reaching it).
        """

        aggregate_id = f"wake:{project_key}:{event.event_id}"

        def _append(target: sqlite3.Connection) -> None:
            already = target.execute(
                "SELECT 1 FROM events WHERE event_type = ? "
                "AND aggregate_id = ? "
                "AND json_extract(payload_json, '$.reason') = ? LIMIT 1",
                (MERGER_GRAPH_BLOCKED_EVENT, aggregate_id, readiness.reason),
            ).fetchone()
            if already is not None:
                return
            self._events.append(
                target,
                EventInput(
                    event_type=MERGER_GRAPH_BLOCKED_EVENT,
                    aggregate_type="wake_delivery",
                    aggregate_id=aggregate_id,
                    correlation_id=event.event_id,
                    actor="merger_turns",
                    payload={
                        "project_key": project_key,
                        "issue_id": event.issue_id,
                        "reason": readiness.reason,
                        "node_id": readiness.node_id,
                    },
                ),
            )

        with self._database.transaction() as new_connection:
            _append(new_connection)

    def _wake_binding_matches(
        self,
        project_key: str,
        event_id: str,
        *,
        state: str,
        thread_id: str,
        generation: int,
    ) -> bool:
        """True iff this exact wake's OWN delivery binding is this turn's.

        Read fresh from ``wake_deliveries`` itself, never from anything
        cached: ``thread_id``/``generation`` on that row are written by
        the very delivery/admission path that put the wake into
        ``state`` -- ``record_wake_delivery_success`` for ``'delivered'``,
        carried through unchanged by ``admit_wake`` into ``'admitted'``
        -- so this proves the reviewer binding THIS wake was actually put
        in front of, not merely whatever channel happens to be live now.
        A wake bound to a different thread or an already-superseded
        generation is never matched, so a stale completed-turn
        notification for an old binding can never stall the CURRENT
        wake, and vice versa.
        """

        row = self._database.execute(
            "SELECT 1 FROM wake_deliveries WHERE project_key = ? "
            "AND event_id = ? AND state = ? AND thread_id = ? "
            "AND generation = ?",
            (project_key, event_id, state, thread_id, generation),
        ).fetchone()
        return row is not None

    def _mark_wake_stalled(
        self,
        project_key: str,
        event: WakeEvent,
        channel: ReviewerChannel,
        state: str,
    ) -> TurnOutcome:
        """CAS the exact wake from ``state`` to ``'stalled'``; journal it.

        INFRA-223 recurrence: "completion without a structured verdict
        must release the bounded helper and surface one actionable retry
        state. It must never leave the helper attached to an idle
        task." This is that release: the CAS is conditioned on the
        wake's own identity (``project_key``, ``event_id``), its prior
        ``state`` (``'delivered'`` or ``'admitted'``, whichever
        ``outstanding_wake`` read), and its own recorded
        ``thread_id``/``generation`` -- so only the EXACT wake this
        completed/interrupted turn belongs to is ever touched, never a
        different wake or a wake whose turn is still active. Once
        ``'stalled'``, ``outstanding_wake`` no longer returns this row
        (its scan is limited to ``'admitted'``/``'delivered'``), so
        ``MergerSession.review_active`` sees no outstanding work for it
        and the App Server lease is released the moment nothing else
        keeps the session open. No verdict is ever inferred: nothing
        here reads the thread, and no ``reviews``/``submitted_verdicts``
        row is created. Retryable, and only, via
        :meth:`retry_stalled_wake`.

        Fails closed to the ordinary non-settling ``'awaiting_submission'``
        outcome if the CAS misses -- the row changed underneath this
        call (a racing retry, or a settlement that reached it first) --
        so nothing here ever overwrites what a concurrent winner already
        wrote.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE wake_deliveries SET state = 'stalled', "
                "updated_at = ? WHERE project_key = ? AND event_id = ? "
                "AND state = ? AND thread_id = ? AND generation = ?",
                (
                    stamp,
                    project_key,
                    event.event_id,
                    state,
                    channel.thread_id,
                    channel.generation,
                ),
            )
            if cursor.rowcount == 1:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="merger.turn_stalled",
                        aggregate_type="wake_delivery",
                        aggregate_id=f"wake:{project_key}:{event.event_id}",
                        correlation_id=event.event_id,
                        actor="merger_turns",
                        payload={
                            "project_key": project_key,
                            "issue_id": event.issue_id,
                            "thread_id": channel.thread_id,
                            "generation": channel.generation,
                            "reason": (
                                "turn completed without a structured verdict"
                            ),
                            "retry_hint": (
                                "MergerTurnService.retry_stalled_wake"
                                f"({project_key!r}, {event.event_id!r}) "
                                "requeues this wake for redelivery"
                            ),
                        },
                    ),
                )
        if cursor.rowcount != 1:
            return TurnOutcome(
                project_key, "awaiting_submission", event.event_id,
                event.issue_id,
                "no submitted verdict for the outstanding wake; "
                "observation never infers one from the thread",
            )
        return TurnOutcome(
            project_key, "stalled", event.event_id, event.issue_id,
            "turn completed without a structured verdict; the bounded "
            "helper is released and the wake is retryable via "
            "retry_stalled_wake",
        )

    def stalled_wakes(self, project_key: str) -> tuple[WakeEvent, ...]:
        """Read-only listing of every wake currently ``'stalled'``.

        For a dashboard/CLI surface (wired separately): exposes the same
        durable wake identity :meth:`outstanding_wake` reads, scoped to
        the ``'stalled'`` state it deliberately never returns. Purely a
        read: never mutates anything, never touches the reviewer thread.
        """

        rows = self._database.execute(
            "SELECT status, issue_id, candidate_sha, base_sha, "
            "manifest_path, event_id, manifest_digest FROM wake_deliveries "
            "WHERE project_key = ? AND state = 'stalled' "
            "ORDER BY created_at ASC, rowid ASC",
            (project_key,),
        ).fetchall()
        return tuple(_row_to_event(row) for row in rows)

    def _requeue_stalled_wake(
        self,
        project_key: str,
        event_id: str,
        *,
        guard: Callable[[sqlite3.Connection], None] | None = None,
    ) -> WakeEvent | None:
        """CAS the exact ``'stalled'`` wake back to ``'pending'``.

        ``guard`` (INFRA-317, Sol e240d5d0 C01/C02) runs INSIDE this
        transaction, after the stalled row is selected and before it is
        consumed: an explicitly authorized continuation re-proves its exact
        lease authority and epoch and the immutable event/manifest binding
        on the same connection, and raising aborts the transaction -- no
        requeue, no start, no partial effect.

        Refuses -- returns ``None``, no side effect at all -- unless a
        row for this exact ``project_key``/``event_id`` is currently
        ``'stalled'``: a non-stalled row (already retried, already
        superseded, still active, or never stalled) is never touched.
        The reset mirrors exactly the stale-claim-to-``'pending'`` shape
        the ordinary delivery path already uses elsewhere
        (``CodexMerger.register_wake``'s ``stale_delivery`` branch):
        ``claim_token``/``claim_expires_at`` cleared, the prior
        ``thread_id``/``generation`` left in place until the next
        successful delivery overwrites them. So the retried row is
        picked up by the SAME queue delivery path
        (``CodexMerger.register_wake`` -> ``release_or_queue`` ->
        ``WakeDeliverer.deliver``) as any other queued candidate --
        no new transport, no bespoke redelivery mechanism. Appends
        ``merger.turn_retry_requested`` exactly once, only when the CAS
        actually applies. Purely the durable half of
        :meth:`retry_stalled_wake` -- callers that need the wake actually
        redelivered use that method, not this one.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT status, issue_id, candidate_sha, base_sha, "
                "manifest_path, manifest_digest FROM wake_deliveries "
                "WHERE project_key = ? AND event_id = ? AND state = 'stalled'",
                (project_key, event_id),
            ).fetchone()
            if row is None:
                return None
            if guard is not None:
                guard(connection)
            cursor = connection.execute(
                "UPDATE wake_deliveries SET state = 'pending', "
                "claim_token = NULL, claim_expires_at = NULL, "
                "updated_at = ? WHERE project_key = ? AND event_id = ? "
                "AND state = 'stalled'",
                (stamp, project_key, event_id),
            )
            if cursor.rowcount != 1:
                return None
            self._events.append(
                connection,
                EventInput(
                    event_type="merger.turn_retry_requested",
                    aggregate_type="wake_delivery",
                    aggregate_id=f"wake:{project_key}:{event_id}",
                    correlation_id=event_id,
                    actor="merger_turns",
                    payload={
                        "project_key": project_key,
                        "issue_id": str(row["issue_id"]),
                        "reason": (
                            "operator-requested retry of a wake stalled "
                            "without a structured verdict"
                        ),
                    },
                ),
            )
        return WakeEvent(
            status=str(row["status"]),
            issue_id=str(row["issue_id"]),
            candidate_sha=str(row["candidate_sha"]),
            base_sha=str(row["base_sha"]),
            manifest_path=str(row["manifest_path"]),
            event_id=event_id,
            manifest_digest=str(row["manifest_digest"]),
        )

    def _owner_endpoint_blocked_reason(self, project_key: str) -> str | None:
        """The exact missing-adapter reason when no desktop-owned control
        endpoint backs turn starts (Sol 9112146a), else ``None``.

        INFRA-393 critique C1: a multi-runtime ``RoutedDelivery`` answers
        PER PROJECT (``owner_endpoint_available_for``) -- another
        project's runtime having no owner endpoint never blocks this
        one. Every single-runtime delivery has no such method and is
        read exactly as before.
        """

        per_project = getattr(self._delivery, "owner_endpoint_available_for", None)
        if callable(per_project):
            available = per_project(project_key)
        else:
            available = getattr(self._delivery, "owner_endpoint_available", True)
        if available:
            return None
        return f"blocked: {MISSING_OWNER_ADAPTER}"

    async def retry_stalled_wake(
        self,
        project_key: str,
        event_id: str,
        *,
        guard: Callable[[sqlite3.Connection], None] | None = None,
    ) -> RetryResult:
        """The one supported live retry: CAS to ``'pending'`` then redeliver.

        Sol correction 538f1b4e: a stalled turn's only supported retry
        action must re-deliver the EXACT wake through the existing queue
        path, without inference or a new protocol. This is that action,
        and it is the production entry point both
        :meth:`retry_stalled_wakes_for_issue` and the ``retry``
        hermes-command operator handler call.

        First runs :meth:`_requeue_stalled_wake` -- the unchanged,
        already-tested CAS. When it refuses (the row is not currently
        ``'stalled'``), this is a pure no-op: ``retried=False``,
        ``delivered=False``, no second write, no second event -- calling
        retry again for an already-retried or never-stalled wake is
        idempotent by construction, not by a separate check.

        When the CAS applies, the exact same wake is handed to
        ``self._delivery`` -- the identical adapter
        :meth:`release_next_candidate` calls, the one
        :class:`WakeDeliverer` boundary in this service -- so redelivery
        goes through no new transport. That adapter re-registers the
        wake (a no-op against its own unchanged payload) and then either
        claims and renders it into the reviewer thread, or leaves it
        durably queued if another candidate currently holds the reviewer
        (the same one-candidate-at-a-time rule
        :meth:`release_next_candidate` honors) -- never a bespoke
        redelivery mechanism, never a second in-thread message for an
        already-outstanding candidate.
        """

        blocked = self._owner_endpoint_blocked_reason(project_key)
        if blocked is not None:
            # Refuse BEFORE any CAS or delivery: the wake stays exactly as
            # it is (actionable once an owner endpoint exists) and no
            # turn is ever started through an interrupting transport.
            return RetryResult(
                event_id=event_id,
                issue_id=None,
                retried=False,
                delivered=False,
                reason=blocked,
            )
        requeued = self._requeue_stalled_wake(project_key, event_id, guard=guard)
        if requeued is None:
            return RetryResult(
                event_id=event_id,
                issue_id=None,
                retried=False,
                delivered=False,
                reason="not_stalled",
            )
        if self._delivery is None:
            return RetryResult(
                event_id=event_id,
                issue_id=requeued.issue_id,
                retried=True,
                delivered=False,
                reason="no_delivery_adapter",
            )
        result = await self._delivery.deliver(project_key, requeued)
        delivered = bool(getattr(result, "delivered", False))
        reason = getattr(result, "reason", None)
        if not isinstance(reason, str) or not reason:
            reason = "delivered" if delivered else "queued"
        if delivered and not bool(getattr(result, "started", False)):
            # INFRA-223 (generation-132 start-proof blocker): queue
            # persistence is not turn start. The exact wake goes back to
            # ``stalled`` with the start failure retained, so the same
            # issue-scoped retry stays actionable until the bound turn is
            # proven started -- never a duplicate effective review.
            start_reason = getattr(result, "policy_reason", None) or "unknown"
            self._retain_start_failure(
                project_key, requeued, reason=str(start_reason)
            )
            return RetryResult(
                event_id=event_id,
                issue_id=requeued.issue_id,
                retried=True,
                delivered=False,
                reason=f"start_failed: {start_reason}",
            )
        return RetryResult(
            event_id=event_id,
            issue_id=requeued.issue_id,
            retried=True,
            delivered=delivered,
            reason=reason,
        )

    async def _legacy_unsubmitted_wake_for_issue(
        self, project_key: str, issue_id: str
    ) -> tuple[WakeEvent, str, ReviewerChannel] | None:
        """The issue's outstanding delivered/admitted wake when it has no
        ``submitted_verdicts`` row at all, has never been retried, AND
        its exact bound thread reports the existing authoritative
        ``idle`` runtime status (Sol correction 617d7bd0: absence of a
        verdict is never proof that the turn ended -- a running review
        turn looks identical); ``None`` otherwise, including whenever the
        status cannot be read (see ``retry_stalled_wakes_for_issue``)."""

        channel = self._merger.read_channel(project_key)
        if channel is None or channel.state != "ready":
            return None
        outstanding = self.outstanding_wake(project_key)
        if outstanding is None:
            return None
        event, state = outstanding
        if event.issue_id != issue_id:
            return None
        if self._read_submission(event.event_id) is not None:
            return None
        # Generation-133 carry-forward (INFRA-228): a prior retry-request
        # marker alone is never proof of an effective started turn -- the
        # pre-fix retry recorded one and then reported a false success
        # without a start. Deduplication rests on the exact evidence
        # below instead: the wake's own thread/generation binding, no
        # submission of its own, and the thread's authoritative ``idle``
        # status (a turn that actually started is running, or ended with
        # a structured verdict that the submission check already sees).
        if not self._wake_binding_matches(
            project_key,
            event.event_id,
            state=state,
            thread_id=channel.thread_id,
            generation=channel.generation,
        ):
            return None
        # INFRA-393 critique C1: per project on a multi-runtime
        # ``RoutedDelivery`` (``owner_start_for``); every single-runtime
        # delivery is read exactly as before.
        owner_start_for = getattr(self._delivery, "owner_start_for", None)
        owner_start = (
            owner_start_for(project_key)
            if callable(owner_start_for)
            else getattr(self._delivery, "_owner_start", None)
        )
        activity = getattr(owner_start, "thread_activity", None)
        if callable(activity):
            # Owner path, Sol correction 32f98837: ownership alone proves
            # nothing (a window owns the thread while its turn runs, too).
            # The owning window's live snapshot must prove the exact
            # thread has no turn in progress; no snapshot fails closed.
            try:
                probe = await activity(channel.thread_id)
            except Exception:
                return None
            if probe.owner_client_id is None or probe.active is not False:
                return None
            return event, state, channel
        if callable(getattr(owner_start, "discover_owner", None)):
            # INFRA-306: an owner adapter that can only DISCOVER the owning
            # window proves nothing about idleness (Sol 32f98837: a window
            # owns the thread while its turn runs, too), so it is never
            # legacy eligibility. It fails closed rather than falling
            # through to the standalone App Server ``thread/read`` /
            # ``thread/resume`` probe below, which must never run for a
            # Desktop-owned thread (INFRA-187). Production's owner adapter
            # always exposes ``thread_activity`` (handled above).
            return None
        try:
            status = await self._merger.thread_status(channel.thread_id)
            if status == "notLoaded":
                # INFRA-223 generation-129 recurrence: a fresh App Server
                # process (the operator's retry command) reports the
                # pinned task ``notLoaded`` and can prove nothing about
                # it. Load the exact persisted thread through the
                # existing official recovery boundary -- ``ensure_thread``
                # resumes it under the primary Sol policy without
                # starting a turn -- then re-read its runtime status.
                #
                # INFRA-187: this branch is only reachable when
                # ``owner_start`` has neither a callable ``thread_activity``
                # nor a callable ``discover_owner`` (both already handled
                # above), i.e. a standalone App Server is the
                # ONLY transport for this project -- there is no owner-
                # routed adapter that a re-probe here could contradict, so
                # this cannot re-poison an owner-backed channel. Routed
                # through the shared helper anyway for consistency with
                # every other ``ensure_thread`` call site: with this exact
                # ``owner_start`` it always falls through to
                # ``ensure_thread`` unchanged (a no-op wrapper on this
                # topology).
                loaded = await self._merger.ensure_thread_owner_aware(
                    project_key, owner_probe=owner_start
                )
                current = self._merger.read_channel(project_key)
                if (
                    loaded.thread_id != channel.thread_id
                    or current is None
                    or current.thread_id != channel.thread_id
                    or current.generation != channel.generation
                ):
                    return None
                status = await self._merger.thread_status(channel.thread_id)
        except Exception:
            return None
        if status != "idle":
            return None
        return event, state, channel

    def _retain_start_failure(
        self, project_key: str, event: WakeEvent, *, reason: str
    ) -> None:
        """CAS the exact just-delivered wake back to ``stalled`` and journal
        the start failure; a wake that already moved on is left alone."""

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE wake_deliveries SET state = 'stalled', updated_at = ? "
                "WHERE project_key = ? AND event_id = ? "
                "AND state IN ('delivered', 'admitted')",
                (stamp, project_key, event.event_id),
            )
            if cursor.rowcount != 1:
                return
            self._events.append(
                connection,
                EventInput(
                    event_type="merger.turn_start_failed",
                    aggregate_type="wake_delivery",
                    aggregate_id=f"wake:{project_key}:{event.event_id}",
                    correlation_id=event.event_id,
                    actor="merger_turns",
                    payload={
                        "project_key": project_key,
                        "issue_id": event.issue_id,
                        "reason": reason,
                        "retry_hint": "the exact queued turn did not start; "
                        "the same issue-scoped retry remains actionable",
                    },
                ),
            )

    async def retry_stalled_wakes_for_issue(
        self, project_key: str, issue_id: str
    ) -> tuple[RetryResult, ...]:
        """Retry every ``'stalled'`` wake bound to one issue; issue-scoped.

        Reads the durable ``'stalled'`` listing once, filters to
        ``issue_id``, then retries each match, oldest first, through
        :meth:`retry_stalled_wake`. A stalled wake for a DIFFERENT issue
        is never even read as a candidate, let alone touched. Usually
        exactly one row -- an issue rarely has more than one stalled
        wake at a time -- but never more than this issue's own.
        """

        targets = [
            event.event_id
            for event in self.stalled_wakes(project_key)
            if event.issue_id == issue_id
        ]
        if not targets:
            # INFRA-223 (2026-09-03, INFRA-228): a wake whose turn ended
            # BEFORE the stalled-wake logic existed still reads
            # ``delivered``/``admitted`` with no submitted verdict, so the
            # notification-driven transition never ran and nothing could
            # be retried. The explicit issue-scoped operator retry is the
            # one supported authority to move that exact legacy row into
            # the same stalled path -- never a wake with a submission of
            # its own, never a wake already retried once, and never any
            # other issue's wake. No verdict is inferred.
            legacy = await self._legacy_unsubmitted_wake_for_issue(
                project_key, issue_id
            )
            if legacy is not None:
                event, state, channel = legacy
                outcome = self._mark_wake_stalled(project_key, event, channel, state)
                if outcome.kind == "stalled":
                    targets = [event.event_id]
        results = []
        for target_event_id in targets:
            # INFRA-283: each target advances through the ONE owned-wake
            # step, pinned to ``stalled``: a target another writer has
            # already moved on is refused zero-write, never retried.
            step = await self.advance_owned_wake(
                project_key,
                target_event_id,
                expected=WakeStepExpectation(state="stalled"),
            )
            if isinstance(step.result, RetryResult):
                results.append(step.result)
            else:
                results.append(
                    RetryResult(
                        event_id=target_event_id,
                        issue_id=issue_id,
                        retried=False,
                        delivered=False,
                        reason="not_stalled",
                    )
                )
        return tuple(results)

    async def redeliver_pending_wakes_for_issue(
        self, project_key: str, issue_id: str
    ) -> tuple[RedeliveryResult, ...]:
        """Redeliver the issue's oldest unbound ``'pending'`` wake.

        INFRA-187: ``OwnerTurnStarter.start`` can fail (``owner_not_found``
        or any other owner-start failure) AFTER a wake is claimed but
        BEFORE it is ever bound to a thread/generation --
        ``record_wake_attempt_failed`` resets the row to ``'pending'``
        with ``thread_id``/``generation`` left ``NULL`` and ``attempts``
        incremented. That row is invisible to :meth:`outstanding_wake`
        (admitted/delivered only) and :meth:`stalled_wakes` (``'stalled'``
        only), so neither ``merger-turn`` observation nor
        :meth:`retry_stalled_wakes_for_issue` can ever see or retry it.
        A second live shape (PR2, generation-140): a wake registered
        while the channel was already ``uncertain`` never gets a claim
        at all -- ``attempts`` stays ``0`` -- yet it is exactly as
        invisible to the other two paths, and once the channel is
        readable again it must be redeliverable too.

        Selects the OLDEST unbound row for this exact
        ``project_key``/``issue_id`` -- ``state = 'pending'``, no thread
        binding -- regardless of ``attempts``: both a prior owner-start
        failure (``attempts > 0``) and a wake that has simply never been
        attempted (``attempts == 0``, the PR2 shape) are eligible. A row
        that is already bound (admitted/delivered, or already retried
        through the stalled path) never matches this query at all, so a
        second call once the wake has moved on is a pure no-op --
        ``()``, not a result. Terminal rows (``completed``/``deferred``/
        ``rejected``, e.g. a superseded event) never match either --
        the ``state = 'pending'`` filter excludes them regardless of
        ``attempts``.

        When the project's channel is not currently ``'ready'`` (e.g.
        ``'uncertain'``), the oldest unbound pending row is reported,
        not silently dropped and not attempted: a single
        :class:`RedeliveryResult` with ``redelivered=False``,
        ``delivered=False``, ``reason="channel_unavailable"`` -- the
        truthful "we saw it, we could not act" answer, distinct from
        the no-op ``()`` returned when there is no such row at all.

        Otherwise the wake advances through :meth:`advance_owned_wake`
        (see :meth:`_redeliver_through_step`), which releases it through
        :meth:`release_next_candidate` pinned to this exact event with
        ``step_over=False``. When the reviewer is currently held
        (``queued_behind_reviewer``) or an OLDER pending wake for the
        SAME project (any issue) would otherwise be skipped past
        (``queued_behind_older_pending_wake``), no delivery is attempted
        and nothing is written. When this wake itself is held
        (``system_held``), graph-blocked (``graph_blocked``) or awaiting
        a coordinator decision (``coordinator_action_pending``), it is
        reported skipped with that reason and the pass stops: no other
        wake -- in particular the one queued behind it, which belongs to
        another issue -- is ever delivered by this call. That refusal's
        own deduplicated journal entry is its only write. Only an
        attemptable wake is handed to ``self._delivery`` -- the
        identical :class:`WakeDeliverer` adapter every other delivery
        path in this service uses, whose own ``pending -> claimed``
        compare-and-set makes a double delivery of the same wake
        impossible.
        """

        row = self._database.execute(
            "SELECT status, issue_id, candidate_sha, base_sha, "
            "manifest_path, event_id, manifest_digest FROM wake_deliveries "
            "WHERE project_key = ? AND issue_id = ? AND state = 'pending' "
            "AND thread_id IS NULL AND generation IS NULL "
            "ORDER BY created_at ASC, rowid ASC LIMIT 1",
            (project_key, issue_id),
        ).fetchone()
        if row is None:
            return ()
        return (await self._redeliver_through_step(project_key, _row_to_event(row)),)

    async def _redeliver_through_step(
        self, project_key: str, event: WakeEvent
    ) -> RedeliveryResult:
        """INFRA-283: the issue-wide pending redelivery, advanced through
        :meth:`advance_owned_wake` (pinned to ``pending`` and this exact
        candidate sha, with ``step_over=False``) and mapped back onto the
        :class:`RedeliveryResult` vocabulary this CLI path always reported.
        A receipt the seat already fetched is admitted instead of re-sent.

        Issue-scoped: only THIS issue's wake is ever attempted. When it
        is held, graph-blocked or awaiting a coordinator decision, it is
        reported skipped with that delivery's own reason
        (``system_held``, ``graph_blocked``, ``coordinator_action_pending``)
        and the release pass stops there -- it never walks on to deliver
        the wake queued behind it, which belongs to another issue. The
        only write on that path is the release pass's own deduplicated
        hold/graph/coordinator journal entry."""

        step = await self.advance_owned_wake(
            project_key,
            event.event_id,
            expected=WakeStepExpectation(
                state="pending", candidate_sha=event.candidate_sha
            ),
            step_over=False,
        )

        def result(redelivered: bool, delivered: bool, reason: str) -> RedeliveryResult:
            return RedeliveryResult(
                event_id=event.event_id,
                issue_id=event.issue_id,
                redelivered=redelivered,
                delivered=delivered,
                reason=reason,
            )

        if step.action == WAKE_ACTION_FAILED and isinstance(step.result, BaseException):
            raise step.result
        if step.action == WAKE_ACTION_ADMITTED:
            return result(True, True, "admitted")
        if isinstance(step.result, ReleaseSkipped):
            return result(
                False,
                False,
                "queued_behind_reviewer"
                if step.result.actual_event_id is None
                else "queued_behind_older_pending_wake",
            )
        if isinstance(step.result, ReleaseOutcome):
            delivered = bool(step.result.delivered)
            reason = step.result.reason
            if not isinstance(reason, str) or not reason:
                reason = "delivered" if delivered else "queued"
            return result(True, delivered, reason)
        return result(False, False, step.reason or "release_refused")

    async def _redeliver_selected_wake(
        self,
        project_key: str,
        row: sqlite3.Row,
        *,
        exact_event: bool = False,
        pinned_binding: tuple[str, int] | None = None,
    ) -> RedeliveryResult:
        """Redeliver exactly the wake named by ``row``, once.

        Shared by :meth:`redeliver_pending_wakes_for_issue` and
        :meth:`redeliver_pending_wake_event` -- both select their own
        candidate row (issue-wide oldest-unbound, or this exact event)
        and then hand it here for the IDENTICAL channel-ready,
        one-candidate-at-a-time, and ``self._delivery.deliver`` steps,
        so the reviewer-free proof and the delivery adapter are never
        duplicated.

        ``exact_event`` (INFRA-297 root audit gap 1) selects the release
        gate: the issue-wide path uses
        :meth:`CodexMerger.next_releasable_candidate` (queue order), the
        exact-event path :meth:`CodexMerger.releasable_exact_candidate`
        (this event only, reviewer free) -- so a targeted retry of event
        B can deliver B while an older pending wake A for the same issue
        is neither selected nor touched.
        """

        # INFRA-283: the issue-wide caller now advances through
        # ``_redeliver_through_step``; this remains the exact-event
        # (``redeliver_pending_wake_event``) path.
        # INFRA-283: superseded by advance_owned_wake; retire in INFRA-285
        event = _row_to_event(row)
        channel = self._merger.read_channel(project_key)
        if channel is None or channel.state != "ready":
            return RedeliveryResult(
                event_id=event.event_id,
                issue_id=event.issue_id,
                redelivered=False,
                delivered=False,
                reason="channel_unavailable",
            )
        if exact_event:
            exact = self._merger.releasable_exact_candidate(
                project_key, event.event_id
            )
            if exact is None:
                return RedeliveryResult(
                    event_id=event.event_id,
                    issue_id=event.issue_id,
                    redelivered=False,
                    delivered=False,
                    reason="queued_behind_reviewer",
                )
        else:
            next_candidate = self._merger.next_releasable_candidate(project_key)
            if (
                next_candidate is None
                or next_candidate.event_id != event.event_id
            ):
                reason = (
                    "queued_behind_reviewer"
                    if next_candidate is None
                    else "queued_behind_older_pending_wake"
                )
                return RedeliveryResult(
                    event_id=event.event_id,
                    issue_id=event.issue_id,
                    redelivered=False,
                    delivered=False,
                    reason=reason,
                )
        if self._delivery is None:
            return RedeliveryResult(
                event_id=event.event_id,
                issue_id=event.issue_id,
                redelivered=False,
                delivered=False,
                reason="no_delivery_adapter",
            )
        if pinned_binding is None:
            result = await self._delivery.deliver(project_key, event)
        else:
            result = await self._delivery.deliver(
                project_key, event, pinned_binding=pinned_binding
            )
        delivered = bool(getattr(result, "delivered", False))
        reason = getattr(result, "reason", None)
        if not isinstance(reason, str) or not reason:
            reason = "delivered" if delivered else "queued"
        return RedeliveryResult(
            event_id=event.event_id,
            issue_id=event.issue_id,
            redelivered=True,
            delivered=delivered,
            reason=reason,
        )

    async def advance_owned_wake(
        self,
        project_key: str,
        event_id: str,
        *,
        expected: WakeStepExpectation | None = None,
        outstanding: tuple[WakeEvent, str] | None = None,
        due: Callable[[str, object], bool] | None = None,
        in_grace: Callable[[], bool] | None = None,
        step_over: bool = True,
    ) -> WakeStepOutcome:
        """INFRA-283: advance ONE owned review/delivery operation -- the
        exact ``wake_deliveries`` row ``(project_key, event_id)`` -- by
        the one step its durable stage owes, through the existing guarded
        transition for that stage and nothing else.

        The stage is derived from the row itself (``state``, its dispatch
        receipt and that receipt's seat packet, its submitted verdict),
        never from the caller:

        * ``pending`` -> ``reconcile_receipt`` when a receipt bound to the
          ready channel's binding names a ``received`` packet
          (:func:`reconcile_delivery_admission`); a ``published`` packet
          is a wait (``seat_receipt_pending``); otherwise ``deliver``:
          :meth:`release_next_candidate` PINNED to this event
          (``expected_event_id``), so the FIFO/owner-first walk,
          publication-slot and hold rules are exactly the daemon's.
          ``step_over=False`` (the issue-scoped CLI) attempts this event
          only: held, graph-blocked or awaiting a coordinator decision is
          a wait naming that reason, never a release of the wake behind.
        * ``delivered``/``admitted`` and the project's outstanding wake
          (``outstanding`` when the caller just read it, else read here)
          -> ``await_submission`` (:meth:`resume_advance_consumption`,
          else a wait) or ``settle`` (:meth:`reoffer_stale_admitted_wake`
          for a fenced submission, else :meth:`handle_turn`).
        * ``stalled`` -> ``retry`` (:meth:`retry_stalled_wake`).
        * anything else -> a zero-write refusal naming the state.

        ``expected`` is compared with the row BEFORE any write; a
        mismatch refuses (``state_changed``, ``candidate_changed``,
        ``binding_mismatch``) with zero writes. Every race after that is
        decided by the delegated transition's own compare-and-set. ``due``
        and ``in_grace`` are the caller's in-memory pacing (the seat
        daemon's ``retry_interval`` and settle grace), consulted at
        exactly the points ``SeatReviewDriver._review_step``/``_head_step``
        always consulted them; a caller without pacing (the CLI) passes
        neither.

        Journal: the step writes no event of its own. Each delegated
        transition journals exactly what it always has (a held release
        its deduplicated hold/graph/coordinator entry, a delivery its
        admission events, a settlement its verdict events). A crash after
        a delegated commit leaves the row correct; the next call derives
        the next stage from it.
        """

        row = self._database.execute(
            "SELECT status, issue_id, candidate_sha, base_sha, manifest_path, "
            "event_id, manifest_digest, state, thread_id, generation "
            "FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
            (project_key, event_id),
        ).fetchone()

        def outcome(
            stage: str, action: str, reason: str | None, result: object = None
        ) -> WakeStepOutcome:
            return WakeStepOutcome(event_id, stage, action, reason, result)

        if row is None:
            return outcome(WAKE_STAGE_NONE, WAKE_ACTION_REFUSED, "unknown_wake")
        state = str(row["state"])
        if expected is not None:
            if expected.state is not None and expected.state != state:
                return outcome(WAKE_STAGE_NONE, WAKE_ACTION_REFUSED, "state_changed")
            if (
                expected.candidate_sha is not None
                and expected.candidate_sha != row["candidate_sha"]
            ):
                return outcome(
                    WAKE_STAGE_NONE, WAKE_ACTION_REFUSED, "candidate_changed"
                )
            if row["thread_id"] is not None and (
                (
                    expected.thread_id is not None
                    and expected.thread_id != row["thread_id"]
                )
                or (
                    expected.generation is not None
                    and expected.generation != row["generation"]
                )
            ):
                return outcome(WAKE_STAGE_NONE, WAKE_ACTION_REFUSED, "binding_mismatch")

        if state == "stalled":
            retried = await self.retry_stalled_wake(project_key, event_id)
            return outcome(
                WAKE_STAGE_RETRY,
                WAKE_ACTION_RETRIED if retried.retried else WAKE_ACTION_WAIT,
                retried.reason,
                retried,
            )

        if state in ("delivered", "admitted"):
            if outstanding is None:
                outstanding = self.outstanding_wake(project_key)
            if outstanding is None or outstanding[0].event_id != event_id:
                return outcome(WAKE_STAGE_NONE, WAKE_ACTION_WAIT, "not_outstanding")
            if not self.has_pending_submission(project_key):
                # INFRA-383 slice 2: a wake admitted on its answered
                # advance offer awaits no seat submission -- Harness
                # submits the recorded evidence itself.
                resumed = await self.resume_advance_consumption(project_key)
                if resumed is not None:
                    return outcome(
                        WAKE_STAGE_AWAIT_SUBMISSION,
                        WAKE_ACTION_SETTLED,
                        "advance_evidence",
                        resumed,
                    )
                return outcome(
                    WAKE_STAGE_AWAIT_SUBMISSION,
                    WAKE_ACTION_WAIT,
                    "awaiting_submission",
                )
            if in_grace is not None and in_grace():
                return outcome(
                    WAKE_STAGE_SETTLE, WAKE_ACTION_WAIT, "settlement_in_grace"
                )
            # INFRA-397: the seat that submitted this verdict was replaced
            # while its settlement was in flight. Both settlement fences
            # refuse it zero-write, and the only escape is a fresh
            # generation-bound submission -- so the candidate is re-offered,
            # once per channel generation, to the seat that now holds the
            # channel. A submission still bound to the CURRENT seat is never
            # re-offered (``_submission_binding_is_live``, the one predicate
            # this and the fence share). Critique 2 C-2: this sits BELOW the
            # grace deliberately -- a rotation can land while the submitting
            # process is still settling, so only the grace keeps a running
            # settlement from being re-offered to a second reviewer.
            dispatched = self.reoffer_stale_admitted_wake(
                project_key, outstanding[0], outstanding[1]
            )
            if dispatched is not None:
                return outcome(
                    WAKE_STAGE_SETTLE,
                    WAKE_ACTION_REOFFERED,
                    "stale_submission",
                    dispatched,
                )
            if due is not None and not due("settle", event_id):
                return outcome(WAKE_STAGE_SETTLE, WAKE_ACTION_WAIT, "retry_paced")
            settled = await self.handle_turn(project_key)
            return outcome(
                WAKE_STAGE_SETTLE,
                WAKE_ACTION_SETTLED,
                getattr(settled, "kind", None),
                settled,
            )

        if state != "pending":
            return outcome(WAKE_STAGE_NONE, WAKE_ACTION_REFUSED, f"state:{state}")

        channel = self._merger.read_channel(project_key)
        if channel is None or channel.state != "ready":
            return outcome(WAKE_STAGE_DELIVER, WAKE_ACTION_WAIT, "channel_unavailable")
        dispatch = self._merger.wake_dispatch(project_key, event_id)
        packet_state: str | None = None
        if dispatch is not None and (
            dispatch.thread_id == channel.thread_id
            and dispatch.generation == channel.generation
        ):
            packet_state = self._seat_packet_state(dispatch.dispatch_key)
            if packet_state == "published":
                return outcome(
                    WAKE_STAGE_RECONCILE_RECEIPT,
                    WAKE_ACTION_WAIT,
                    "seat_receipt_pending",
                )
        situation = (
            event_id,
            None if dispatch is None else dispatch.dispatch_key,
            packet_state,
            channel.thread_id,
            channel.generation,
        )
        if due is not None and not due("head", situation):
            return outcome(WAKE_STAGE_DELIVER, WAKE_ACTION_WAIT, "retry_paced")
        if packet_state == "received":
            admitted = await reconcile_delivery_admission(
                self._delivery, project_key, event_id
            )
            if admitted:
                return outcome(WAKE_STAGE_RECONCILE_RECEIPT, WAKE_ACTION_ADMITTED, None)
            if admitted is False:
                return outcome(
                    WAKE_STAGE_RECONCILE_RECEIPT,
                    WAKE_ACTION_WAIT,
                    "admission_not_committed",
                )
            # ``None``: this delivery offers no separate reconcile entry;
            # ``deliver`` reaches the identical commit through its own
            # matching-receipt branch.
        if self._delivery is None:
            return outcome(WAKE_STAGE_DELIVER, WAKE_ACTION_WAIT, "no_delivery_adapter")
        try:
            released = await self.release_next_candidate(
                project_key, expected_event_id=event_id, step_over=step_over
            )
        except Exception as error:
            return outcome(
                WAKE_STAGE_DELIVER,
                WAKE_ACTION_FAILED,
                f"error:{type(error).__name__}",
                error,
            )
        if isinstance(released, ReleaseSkipped):
            return outcome(
                WAKE_STAGE_DELIVER, WAKE_ACTION_REFUSED, released.reason, released
            )
        if isinstance(released, ReleaseBlocked):
            # ``step_over=False`` only: this exact event is held, graph-
            # blocked or awaiting a coordinator decision, with that reason.
            return outcome(
                WAKE_STAGE_DELIVER, WAKE_ACTION_WAIT, released.reason, released
            )
        if released is None:
            # Every candidate the walk reached was held, graph-blocked or
            # awaiting a coordinator decision (or the system hold ended
            # the pass): each journaled why, deduplicated, and nothing was
            # written to a wake row. The next step tries this head first.
            return outcome(WAKE_STAGE_DELIVER, WAKE_ACTION_WAIT, "release_held")
        return outcome(
            WAKE_STAGE_DELIVER, WAKE_ACTION_RELEASED, released.reason, released
        )

    def _seat_packet_state(self, dispatch_key: str) -> str | None:
        """``seat_packets.state`` for the packet a dispatch receipt names
        (migration 0128), or ``None`` when no such packet exists -- the
        shape a crash between the receipt and the packet insert leaves,
        and every owner-driven (App-Server) receipt."""

        row = self._database.execute(
            "SELECT state FROM seat_packets WHERE dispatch_key = ?",
            (dispatch_key,),
        ).fetchone()
        return None if row is None else str(row["state"])

    async def recover_exact_wake_delivery(
        self,
        project_key: str,
        event_id: str,
        *,
        thread_id: str,
        generation: int,
    ) -> RedeliveryResult | None:
        """Complete whatever ordinary lifecycle work EXACTLY this wake
        still owes, through the same delivery adapter (INFRA-314, Sol
        949ad6d4 C05), confined to the asserted Reviewer ``thread_id`` /
        ``generation`` (Sol 4e011da4). A ``pending`` row not yet bound to
        any thread is handed to :meth:`redeliver_pending_wake_event`
        pinned to that binding. A row already carrying a dispatch receipt
        -- ``pending`` after an unproven send, or ``delivered`` with its
        proof but a failed or crashed queued start -- is handed straight
        to ``self._delivery.deliver`` pinned likewise, whose receipt
        reconciliation and duplicate-delivery branch retry the owed start
        under the SAME receipt and identity without a second enqueue. A
        row bound elsewhere refuses ``binding_mismatch`` here, and a
        channel replaced at any later point loses the registration's
        atomic identity guard with the receipt and proof intact -- the
        owed start is never redirected. Any other state, or an absent
        row, is ``None``: nothing is owed here and nothing is touched. A
        pending-only selector returning ``None`` is never read as
        "recovery completed"."""

        row = self._database.execute(
            "SELECT status, issue_id, candidate_sha, base_sha, manifest_path, "
            "event_id, manifest_digest, state, thread_id, generation, "
            "dispatch_key, dispatch_thread_id, dispatch_generation "
            "FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
            (project_key, event_id),
        ).fetchone()
        if row is None:
            return None
        pinned = (thread_id, generation)
        state = str(row["state"])
        unbound = row["thread_id"] is None and row["generation"] is None
        if state == "pending" and unbound and row["dispatch_key"] is None:
            return await self.redeliver_pending_wake_event(
                project_key, event_id, pinned_binding=pinned
            )
        if state not in ("pending", "delivered") or (
            state == "pending" and row["dispatch_key"] is None
        ):
            return None
        event = _row_to_event(row)
        bound = (
            (row["thread_id"], row["generation"])
            if row["thread_id"] is not None
            else (row["dispatch_thread_id"], row["dispatch_generation"])
        )
        if bound != pinned:
            return RedeliveryResult(
                event_id=event.event_id,
                issue_id=event.issue_id,
                redelivered=False,
                delivered=False,
                reason="binding_mismatch",
            )
        if self._delivery is None:
            return RedeliveryResult(
                event_id=event.event_id,
                issue_id=event.issue_id,
                redelivered=False,
                delivered=False,
                reason="no_delivery_adapter",
            )
        outcome = await self._delivery.deliver(
            project_key, event, pinned_binding=pinned
        )
        return RedeliveryResult(
            event_id=event.event_id,
            issue_id=event.issue_id,
            redelivered=True,
            delivered=bool(outcome.delivered),
            reason=str(outcome.reason),
        )

    async def redeliver_pending_wake_event(
        self,
        project_key: str,
        event_id: str,
        *,
        pinned_binding: tuple[str, int] | None = None,
    ) -> RedeliveryResult | None:
        """Redeliver EXACTLY this event's pending wake; never another.

        INFRA-297 P6: ``redeliver_pending_wakes_for_issue`` selects the
        issue's oldest unbound pending row, which is wrong for a targeted
        retry -- an older pending wake for the SAME issue (event A) would
        be delivered instead of the targeted event (event B), leaving B
        exactly as stuck as before. This selects the row for
        ``(project_key, event_id)`` ONLY, and only while it is still
        ``state = 'pending'`` and unbound (``thread_id IS NULL AND
        generation IS NULL``); ``None`` when no such row exists (already
        bound elsewhere, already terminal, or genuinely absent) -- no
        other event's row is ever read or written.

        Reuses the identical channel-ready / ``self._delivery.deliver``
        sequence as :meth:`redeliver_pending_wakes_for_issue` through
        :meth:`_redeliver_selected_wake`, gated by
        :meth:`CodexMerger.releasable_exact_candidate` rather than queue
        order (root audit gap 1): while the reviewer is held no delivery
        is attempted (``redelivered=False``, ``queued_behind_reviewer``);
        while the reviewer is free THIS event is delivered even when an
        older pending wake for the same issue exists -- that older row
        is never selected, claimed, or written.

        ``RedeliveryResult.delivered`` is true only when BOTH the
        delivery adapter itself reported success AND, re-read on the
        database after the call returns, this exact event's row is now
        bound (``thread_id``/``generation`` set) with
        ``state IN ('admitted', 'delivered')`` -- durable evidence, not
        merely the adapter's self-report.
        """

        row = self._database.execute(
            "SELECT status, issue_id, candidate_sha, base_sha, "
            "manifest_path, event_id, manifest_digest FROM wake_deliveries "
            "WHERE project_key = ? AND event_id = ? AND state = 'pending' "
            "AND thread_id IS NULL AND generation IS NULL",
            (project_key, event_id),
        ).fetchone()
        if row is None:
            return None
        result = await self._redeliver_selected_wake(
            project_key, row, exact_event=True, pinned_binding=pinned_binding
        )
        if not (result.redelivered and result.delivered):
            return result

        confirmation = self._database.execute(
            "SELECT thread_id, generation, state FROM wake_deliveries "
            "WHERE project_key = ? AND event_id = ?",
            (project_key, event_id),
        ).fetchone()
        bound = (
            confirmation is not None
            and confirmation["thread_id"] is not None
            and confirmation["generation"] is not None
            and str(confirmation["state"]) in ("admitted", "delivered")
        )
        if bound:
            return result
        return RedeliveryResult(
            event_id=result.event_id,
            issue_id=result.issue_id,
            redelivered=result.redelivered,
            delivered=False,
            reason=result.reason,
        )

    async def handle_turn(
        self, project_key: str, *, turn_ended_thread_id: str | None = None
    ) -> TurnOutcome:
        """Reconcile the outstanding wake; settle only a submitted verdict.

        ``turn_ended_thread_id`` is set ONLY by :meth:`on_notification`,
        from a completed/interrupted turn notification's own
        ``threadId`` -- never inferred from anything else, and never set
        by :meth:`recover_outstanding`, :meth:`settle_idle_thread`, or
        the duplicate-submission resume path in :meth:`submit_review`,
        none of which can prove the turn itself has ended. When it is
        set AND no submitted verdict exists for the outstanding wake,
        :meth:`_wake_binding_matches` proves whether that wake's OWN
        recorded delivery binding (its ``wake_deliveries.thread_id``/
        ``generation``, written by the delivery/admission path that put
        it in its current state) is exactly this ended turn's thread and
        the channel's current generation; only then is it durably marked
        ``'stalled'`` (INFRA-223 recurrence) instead of the
        non-settling ``'awaiting_submission'`` observation staying
        outstanding forever.
        """

        project = self._projects.get(project_key)
        if project is None:
            raise ValueError(f"unknown project {project_key!r}")
        channel = self._merger.read_channel(project_key)
        if channel is None or channel.state != "ready":
            return TurnOutcome(
                project_key, "channel_unavailable", None, None,
                "reviewer channel is not ready",
            )
        # Reconcile any prior settlement — including a permitted direct
        # exact-head Sol merge, which the driver detects and folds into
        # the same durable receipts — before admitting another
        # candidate.
        await self._reviews.resume_settlements(project_key)
        outstanding = self.outstanding_wake(project_key)
        if outstanding is None:
            # INFRA-221: nothing holds the reviewer, so a candidate that
            # was queued behind an earlier verdict (or whose release was
            # lost to a crash between settlement and delivery) is woken
            # here, at the same boundary, with no polling turn.
            await self.release_next_candidate(project_key)
            return TurnOutcome(
                project_key, "no_outstanding_wake", None, None,
                "no delivered candidate wake; terminal idle",
            )
        event, state = outstanding
        # Sol correction a9cc6d5f: observation is non-settling. Only an
        # explicit submission durably claimed under the event_id primary
        # key is ever a verdict source; when no such row exists this path
        # neither pulls the thread's report nor consumes the wake, so a
        # racing submit_review can never be preempted by an inferred
        # verdict.
        submitted = self._pending_submission(project_key, event.event_id)
        if submitted is None:
            # INFRA-401: an administratively delivered wake has no Codex
            # turn of its own, so no turn ending on the bound thread is
            # "its" turn ending without a verdict; it stays outstanding
            # for the Reviewer that holds it.
            if (
                turn_ended_thread_id is not None
                and administratively_delivered(
                    self._database, project_key, event.event_id
                )
                is None
                and self._wake_binding_matches(
                    project_key,
                    event.event_id,
                    state=state,
                    thread_id=turn_ended_thread_id,
                    generation=channel.generation,
                )
            ):
                return self._mark_wake_stalled(project_key, event, channel, state)
            return TurnOutcome(
                project_key, "awaiting_submission", event.event_id,
                event.issue_id,
                "no submitted verdict for the outstanding wake; "
                "observation never infers one from the thread",
            )
        return await self._settle_and_release(
            project, project_key, channel, event, state, submitted=submitted
        )

    async def _settle_and_release(
        self,
        project: ProjectConfig,
        project_key: str,
        channel: ReviewerChannel,
        event: WakeEvent,
        state: str,
        *,
        submitted: _Submission,
    ) -> TurnOutcome:
        """Settle the wake, then release the reviewer lease exactly once.

        Shared by both entry points that finish a verdict's settlement --
        the direct submission (``submit_review``) and turn-completed
        recovery (``handle_turn`` resuming an already-submitted,
        not-yet-settled row) -- so ``_record_settled`` and
        ``release_next_candidate`` each run exactly once, from whichever
        entry actually performs the settlement.

        INFRA-222 reopen (Sol correction): a REWORK_REQUIRED document no
        longer gets a SEPARATE, best-effort sol -> fable writer return
        here after the fact -- ``_settle_wake`` now settles that whole
        document (review, lease CAS, ``submitted_verdicts``, and the
        wake's terminal write) in ONE all-or-nothing transaction, and
        ``ReviewService`` is the single writer-return owner. The
        ``_record_settled`` call below is still unconditional and still
        harmless for that outcome: its UPDATE is a compare-and-set on
        ``state = 'submitted'``, already flipped to ``'settled'`` inside
        that same transaction, so it is simply a no-op replay here.
        """

        outcome = await self._settle_wake(
            project, project_key, channel, event, state, submitted=submitted
        )
        self._record_settled(event.event_id, outcome)
        # INFRA-221: the next queued candidate is released ONLY after this
        # verdict's settlement durably succeeded — outputting the document
        # is not completion, and a non-settling outcome keeps this
        # candidate current so nothing is released here.
        await self.release_next_candidate(project_key)
        return outcome

    async def _settle_wake(
        self,
        project: ProjectConfig,
        project_key: str,
        channel: ReviewerChannel,
        event: WakeEvent,
        state: str,
        *,
        submitted: _Submission,
    ) -> TurnOutcome:
        """Admit the wake and settle the submitted document, exactly once.

        The single verdict source is the immutable ``submitted_verdicts``
        row that ``submit_review`` durably claimed; the thread is never
        pulled here. Both the direct submission path and every recovery
        path (notification, startup, duplicate resume) converge on this
        settlement: admission gates, the live pull-request check, parsing
        against the admitted binding, and the idempotent review drive.

        Sol correction 743338e2: a persisted verdict may settle only while
        its exact reviewed thread and generation remain bound to the ready
        reviewer channel. The live channel is re-read here, at the single
        settlement entry every direct and recovered path converges on; a
        replaced channel refuses with the non-settling ``stale_submission``
        outcome, the row stays ``submitted``, and only a fresh submission
        from the new binding (which supersedes the stale identity) can
        settle the event.

        INFRA-212: the credentialed steps -- the admission gates' remote
        head, base policy and intake gate, and pull-request discovery --
        are the ones that authorize crossing an external boundary, so
        they run for an APPROVAL. A ``corrections_required`` verdict
        (and a terminal idle report) settles through the identical
        durable path with none of them, which is what lets a correction
        be submitted from a workspace holding no credentials at all.

        INFRA-339 packet 1 (Sol correction 03f54358): the single
        settlement entry every direct submission (``submit_review``)
        and every recovery path (``handle_turn`` resuming an already-
        submitted row) converges on is also the one place a pending
        Merger coordinator action for this EXACT event holds
        settlement -- checked FIRST, before the channel is even read,
        so no admission, external approval discovery, or merge ever
        runs for a durably held event. The non-settling
        ``"coordinator_action_pending"`` outcome (see
        :meth:`_is_settling_outcome`) leaves the row exactly
        ``'submitted'``, exactly like ``stale_submission``/
        ``admission_race``, so a later resolution's own continuation
        (not a poisoned terminal write here) is what actually settles
        it.
        """

        pending_decision = self._pending_coordinator_action(
            project_key, event.issue_id, event.event_id
        )
        if pending_decision is not None:
            self._journal_coordinator_action_held(
                project_key,
                event.issue_id,
                event.event_id,
                decision_id=pending_decision,
                phase="settlement",
            )
            return TurnOutcome(
                project_key,
                "coordinator_action_pending",
                event.event_id,
                event.issue_id,
                f"coordinator action {pending_decision} is pending for this "
                "exact event; settlement is held with zero writes until it "
                "resolves",
            )
        live = self._merger.read_channel(project_key)
        if not _submission_binding_is_live(live, submitted):
            return TurnOutcome(
                project_key,
                "stale_submission",
                event.event_id,
                event.issue_id,
                "the persisted submission's reviewed thread and generation "
                "no longer match the ready reviewer channel; the row stays "
                "'submitted' and non-settling until the new binding submits",
            )
        channel = live
        # INFRA-212: the submitted document is parsed against its
        # immutable manifest BEFORE admission, because the verdict is
        # what decides whether this settlement may cross an external
        # boundary at all. Nothing about the parse changed -- the same
        # digest-and-identity-checked snapshot, the same binding, the
        # same failure outcome -- only the order of two pure reads.
        try:
            snapshot = read_manifest_snapshot(
                Path(event.manifest_path),
                root=self._manifest_root,
                expected_digest=event.manifest_digest,
            )
        except ManifestError as error:
            return TurnOutcome(
                project_key, "manifest_invalid", event.event_id,
                event.issue_id, str(error),
            )
        binding = VerdictBinding(
            repository=project.github_repo,
            branch=snapshot.manifest.branch,
            reviewed_sha=snapshot.manifest.candidate_sha,
        )
        try:
            verdict = parse_turn_report(
                _settlement_ready_verdict_json(submitted.verdict_json),
                expected=binding,
            )
        except VerdictError as error:
            return TurnOutcome(
                project_key, "verdict_invalid", event.event_id, event.issue_id,
                str(error),
            )
        # INFRA-212: only an approval crosses an external boundary. A
        # corrections_required verdict (and a terminal idle report) opens
        # no pull request and merges nothing, so it needs neither the
        # credentialed admission gates (see
        # ``CandidateAdmission._run_checks``) nor pull-request discovery,
        # and settles from Sol's own workspace with no credential read.
        needs_external = verdict is not None and verdict.verdict == "approved"
        if state == "delivered":
            try:
                admitted = self._admission.admit(
                    project_key,
                    event,
                    received_generation=channel.generation,
                    external_gates=needs_external,
                )
            except PriorMergeFailed as rejected:
                # INFRA-249 Part A (CI custody): the prior merged
                # candidate's failure belongs to the Reviewer, who is
                # woken with the concrete failure by the CI settlement
                # tick; nothing is routed to the Fable lead here. The
                # blocked candidate is released ``deferred`` -- it stays
                # durably queued and re-enters intake once the failure is
                # repaired or explicitly escalated -- never ``rejected``.
                packet = rejected.packet
                issue_id = (
                    self._reviews.issue_for_candidate(project_key, packet.reviewed_sha)
                    or event.issue_id
                )
                self._merger.release_delivered_wake(
                    project_key, event.event_id, outcome="deferred"
                )
                return TurnOutcome(
                    project_key, "blocked_prior_failure", event.event_id,
                    issue_id, str(rejected),
                )
            except MergeWindowExhausted as waiting:
                # A full merge window is a WAIT, never a verdict. The
                # approved candidate's pull request is open and holds the
                # project's one pull-request slot, so nothing may go
                # terminal here: releasing the wake ``deferred`` and
                # settling the verdict left a state no periodic reader
                # selects (no review row and no settlement row exist yet
                # -- admission runs before ``complete_review`` -- so
                # ``resume_settlements`` has nothing to resume), and the
                # slot stayed held until a Builder resubmitted. Exactly
                # like ``admission_race`` below: zero writes, the wake
                # stays 'delivered', the verdict stays 'submitted', and
                # the existing periodic re-drive (``SeatReviewDriver.
                # _review_step`` / ``resume_graph_blocked_settlements``) calls
                # back in; admission re-derives the window from the
                # committed ledger and merges once it has room.
                self._journal_window_waiting(project_key, event, str(waiting))
                return TurnOutcome(
                    project_key, MERGE_WINDOW_WAITING, event.event_id,
                    event.issue_id,
                    "approved and waiting for the merge window: "
                    f"{waiting}; the verdict is kept and the merge is "
                    "re-driven automatically once a prior merged candidate "
                    "resolves -- no resubmission is needed",
                )
            except StackDesignationChanged as changed:
                # Sol correction ad0a8238 packet 2: the aggregate
                # compare-and-set inside ``CodexMerger.admit_wake`` LOST
                # to a release, re-designation or finalization that
                # committed between the read-only proof and the durable
                # admission. Nothing was written -- no state transition
                # and no stack columns -- so this is a RETRYABLE outcome,
                # never a terminal rejection: the wake row stays
                # 'delivered', the submitted verdict stays 'submitted',
                # and the identical candidate is admitted unchanged once
                # a matching designation is live again. It subclasses
                # CandidateRejected, so this handler MUST precede the
                # generic one below.
                return TurnOutcome(
                    project_key, "stack_designation_changed", event.event_id,
                    event.issue_id,
                    "the aggregate designation changed between the "
                    "admission proof and the admission transaction; "
                    f"nothing was admitted and the wake is retryable: "
                    f"{changed}",
                )
            except CandidateRejected as rejected:
                # INFRA-217, Sol correction 43152bf8: ``submit_review``'s
                # ``validate_only`` prevalidation already proved this
                # exact wake admissible, with zero durable writes, before
                # the ``submitted_verdicts`` row below was persisted --
                # this settlement-time re-run of the identical checks
                # exists only to catch a race where the admissible
                # condition (most often the remote branch head) changed
                # AFTER that prevalidation and BEFORE this admission.
                # Treating that race as a genuine rejection is wrong: the
                # wake_deliveries row must NOT be released as 'rejected'
                # (terminal for this candidate identity -- a corrected
                # retry would need a brand-new SHA and event under that
                # vocabulary) and the outcome must NOT be terminally
                # recorded onto the submitted row (``_record_settled``
                # would settle it, poisoning a corrected same-wake
                # retry). Both durable rows are left exactly as they
                # are -- wake_deliveries stays 'delivered', the
                # submitted_verdicts row stays 'submitted' -- a
                # zero-additional-write, genuinely retryable state: the
                # identical wake is picked up again (recovery's
                # ``handle_turn``, or ``submit_review``'s identical-
                # duplicate path resuming settlement) and admission is
                # simply re-evaluated once the underlying condition is
                # corrected.
                return TurnOutcome(
                    project_key, "admission_race", event.event_id,
                    event.issue_id,
                    "settlement-time admission rejected a prevalidated "
                    f"candidate; left retryable with no terminal write: "
                    f"{rejected}",
                )
        else:
            admitted = AdmittedCandidate(
                project_key=project_key,
                manifest=snapshot.manifest,
                thread_id=channel.thread_id,
                generation=channel.generation,
            )
        discovered = None
        stack_binding = admitted.stack_binding
        if needs_external:
            # Sol correction b0507ba1 packet 2: the binding is CONSUMED
            # from the durable admitted-wake identity, never re-proved.
            # ``CodexMerger.admit_wake`` committed it in the very
            # transaction that admitted this wake, so a resume that
            # reconstructs the ``AdmittedCandidate`` locally (the
            # already-``admitted`` path below, and every recovery entry)
            # reads exactly the pull request, designation revision and
            # admitted head the candidate was accepted under. A
            # branch-mismatched candidate with NO durable binding, and a
            # binding that no longer names the live designation, both
            # REFUSE here -- retained, never rebound -- instead of
            # re-proving into whichever designation happens to be open.
            try:
                stack_binding = consume_admitted_binding(
                    database=self._database,
                    project_key=project_key,
                    candidate_branch=admitted.manifest.branch,
                    durable=self._merger.admitted_stack_binding(
                        project_key, event.event_id
                    ),
                )
            except StackBindingUnavailable as unbound:
                # Zero durable writes: the wake row and the submitted
                # verdict are both left exactly as they are, so the
                # identical settlement is simply retried once a matching
                # designation is live again.
                return TurnOutcome(
                    project_key, "stack_binding_unavailable", event.event_id,
                    event.issue_id,
                    "the durable aggregate admission binding cannot be "
                    f"consumed; left retryable with no write: {unbound}",
                )
        if needs_external and stack_binding is not None:
            # Sol correction 23a25779 packet 1: the first-class
            # STACK-MEMBER approval path. A stack member has no pull
            # request of its own -- the new contract forbids opening a
            # second one -- so own-branch discovery is skipped entirely
            # and the immutable GitHub identity this approval binds is the
            # aggregate pull request the SYSTEM proved at admission, never
            # reviewer input. Every other settlement step below is
            # unchanged.
            admitted = replace(admitted, stack_binding=stack_binding)
        elif needs_external:
            # INFRA-217: PR and merge identity derive from GitHub discovery
            # by exact head — repository, head branch, reviewed head SHA,
            # merged pulls included — never from reviewer input and never
            # from a sole-open-pull-request rule. A GitHubError here
            # propagates exactly as the old open-pulls listing's did: the
            # submitted row stays 'submitted' and recovery resumes it.
            discovered = self._github.discover_pull_request(
                project.github_repo,
                branch=admitted.manifest.branch,
                head_sha=admitted.manifest.candidate_sha,
            )
            # Sol correction 6e1bfe60: the same eligibility judgement used
            # before persistence in submit_review is re-applied here, so
            # an ineligible pull (closed-unmerged, wrong base, foreign
            # head repository) cannot slip through this recovery/resume
            # settlement site either. The rejection-capable gate still
            # runs BEFORE the rework failure close, exactly where the
            # retired sole-open-pull-request check rejected — a rework
            # candidate whose approval cannot bind an eligible pull
            # request must leave its bound failure stored. The no-pull
            # rejection reason is unchanged from before this correction.
            ineligibility = _approval_ineligibility_reason(discovered, project)
            if ineligibility is not None:
                self._merger.complete_admitted_wake(project_key, event.event_id)
                return TurnOutcome(
                    project_key, "rejected", event.event_id, event.issue_id,
                    ineligibility,
                )
        # Every rejection-capable validation — manifest, channel generation,
        # branch head, base, issue, intake gates, admission, and the
        # discovery gate above — has now passed; only here may an
        # explicitly authorized rework close its bound failure. Later
        # steps replay this event-bound close idempotently.
        self._close_bound_failure(project_key, admitted.manifest)
        if verdict is None:
            self._merger.complete_admitted_wake(project_key, event.event_id)
            return TurnOutcome(
                project_key, "idle", event.event_id, event.issue_id,
                "the Merger reported terminal idle for the admitted candidate",
            )
        # An already-merged exact-head pull request keeps its discovered
        # number and converges through the merge driver's existing
        # already-merged adoption; corrections may proceed with no pull
        # request at all (number 0), exactly as before.
        pr_number = (
            stack_binding.aggregate_pr_number
            if stack_binding is not None
            else (discovered.number if discovered is not None else 0)
        )
        if pr_number == 0:
            # INFRA-412: 0 is the "no discovery happened" sentinel, not a
            # claim that this candidate has no pull request. When a
            # ``reviews`` row already exists for this review id -- the
            # rotated-seat shape, where a pre-rotation approval bound the
            # real number before the settlement was fenced as stale --
            # the sentinel would read as a DIFFERENT candidate to
            # ``record_verdict_in``'s identity comparison and refuse. Bind
            # the review's OWN number instead, exactly as the shipped
            # ``_rework_approved_unmerged`` does (``:5146``). The identity
            # comparison itself is untouched: a genuinely different
            # sha/branch/issue still refuses.
            pr_number = self._recorded_review_pr_number(
                project_key, admitted.manifest.event_id
            )
        verdict = verdict.with_pr_number(pr_number)
        if verdict.verdict == "corrections_required":
            # INFRA-222 reopen (Sol correction): a REWORK_REQUIRED
            # document settles in ONE all-or-nothing transaction --
            # ``complete_review``/``record_verdict`` are NOT used here,
            # because those each commit the review row separately from
            # the ``submitted_verdicts`` settlement and the wake's
            # terminal write. See ``_settle_rework_in_one_transaction``.
            return await self._settle_rework_in_one_transaction(
                project_key, admitted, event, verdict
            )
        # An approval crosses the external GitHub/merge boundary, so its
        # settlement keeps the existing shape exactly: ``complete_review``
        # persists the verdict and drives the merge under its own
        # settlement-lease transactions, unrelated to the atomic rework
        # composition above.
        outcome = await self._reviews.complete_review(
            admitted, event.issue_id, verdict
        )
        settled = TurnOutcome(
            project_key,
            outcome.state,
            event.event_id,
            event.issue_id,
            outcome.reason,
            review_id=outcome.review_id,
            merge_sha=outcome.merge_sha,
        )
        # The wake's terminal write now answers to the SAME judgement as
        # the ``submitted_verdicts`` terminal write (``_record_settled``,
        # one frame up in ``_settle_and_release``): a non-settling
        # refusal leaves BOTH rows as ``_settle_wake`` found them, so the
        # candidate stays exactly as supersedable as that judgement says
        # it is. Before this, a ``stale_settlement`` refusal completed
        # the wake anyway and destroyed the escape it was refusing in
        # favour of.
        if self._is_settling_outcome(settled):
            self._merger.complete_admitted_wake(project_key, event.event_id)
        return settled

    def _recorded_review_pr_number(self, project_key: str, event_id: str) -> int:
        """The pull-request number this review id is ALREADY bound to.

        INFRA-412. Zero when no ``reviews`` row exists yet, which is the
        ordinary first recording: the caller then keeps the 0 sentinel it
        already had. This is a read only; nothing is written and no
        identity judgement is made here.
        """

        row = self._database.execute(
            "SELECT pr_number FROM reviews WHERE review_id = ?",
            (f"review:{project_key}:{event_id}",),
        ).fetchone()
        return 0 if row is None else int(row["pr_number"])

    async def _settle_rework_in_one_transaction(
        self,
        project_key: str,
        admitted: AdmittedCandidate,
        event: WakeEvent,
        verdict: ReviewVerdict,
    ) -> TurnOutcome:
        """Settle one REWORK_REQUIRED document, all-or-nothing.

        INFRA-222 reopen (Sol correction): the canonical
        ``lead_corrections`` insert, the sol -> fable lease CAS, the
        ``submitted_verdicts`` settlement, and the wake's terminal write
        all commit together in ONE transaction owned here -- the
        ``reviews`` row, its ``review.recorded``/``review.corrections``
        events, the lease transfer (or a raised
        :class:`~hermes_orchestrator.reviews.ReworkSettlementBlocked`),
        the ``lead_corrections`` row, ``submitted_verdicts.state =
        'settled'``, and ``wake_deliveries.state = 'completed'`` either
        ALL land or none do. Any failure anywhere in this list rolls the
        whole transaction back: the submission stays 'submitted', the
        wake stays outstanding, and a corrected retry (or a resumed
        settlement of the identical wake) resumes cleanly with zero
        partial state left behind.

        Only once this transaction has committed do the post-commit
        effects run: the outbox notification to any subscriber (a
        channel publish) and the durable, journaled return of the issue
        to its lead.
        """

        review_id = f"review:{project_key}:{admitted.manifest.event_id}"
        with self._database.transaction() as connection:
            surviving = connection.execute(
                "SELECT state, merge_sha FROM reviews WHERE review_id = ?",
                (review_id,),
            ).fetchone()
            reopens_an_approval = (
                surviving is not None
                and str(surviving["state"]) == "approved"
                and surviving["merge_sha"] is None
            )
            try:
                if reopens_an_approval:
                    # INFRA-412: a pre-rotation APPROVAL for this exact
                    # review id survived (the stale settlement was fenced
                    # before it could merge, so the row is still an
                    # unmerged approval). ``record_verdict_in``'s
                    # existing-row arm is the REPLAY arm: it assumes the
                    # recorded state is the one being recorded, so a
                    # corrections verdict would silently return the
                    # approval untouched and settle as 'approved' with no
                    # correction anywhere. Route it through the SHIPPED
                    # approved-to-corrections transition instead --
                    # exactly the primitive ``_rework_approved_unmerged``
                    # uses -- which CASes the row, journals the packets,
                    # delivers the canonical correction, revokes the
                    # unmerged settlement (so the fenced approval can
                    # never be resumed), and returns the writer. Every
                    # one of its own proofs (provenance, no journaled
                    # merge effect, the approved+NULL-merge_sha CAS, the
                    # unclaimed-settlement revoke CAS) is fail-closed and
                    # rolls this whole transaction back.
                    record, correction = (
                        self._reviews.rework_approved_unmerged_in(
                            connection,
                            review_id,
                            event.issue_id,
                            verdict,
                            failed_check=None,
                        )
                    )
                else:
                    record, correction = self._reviews.record_verdict_in(
                        connection, admitted, event.issue_id, verdict
                    )
            except (ReworkSettlementBlocked, SubmissionRejected):
                raise
            except SettlementConflict as error:
                # The claimed window: the approval's settlement is held
                # by an in-flight merge claim, so the revoke CAS declines.
                # The seat tick re-runs ``handle_turn`` while a pending
                # submission exists, so the retry is automatic.
                raise SubmissionRejected(
                    f"rework refused: {error}; if it is claimed by an "
                    "in-flight merge, the submission stays recorded and "
                    "settles automatically once the in-flight claim is "
                    "released (lease <= 300 s); re-running the IDENTICAL "
                    "submit-review is safe"
                ) from error
            except ValueError as error:
                # The shipped ``_rework_approved_unmerged`` wrapper's own
                # conversion: a precondition re-proven INSIDE the
                # transaction refused, the whole transaction rolled back
                # (the submission stays 'submitted', the wake stays
                # outstanding), and the caller gets a typed refusal
                # instead of a traceback. Its disposition is stated, like
                # the sibling arm above: no clearing command is needed,
                # because the retry is the seat's own next submission.
                raise SubmissionRejected(
                    f"rework refused: {error}; nothing was written and the "
                    "submission stays outstanding"
                ) from error
            # ``record_verdict_in``'s existing-row arm is a REPLAY arm: a
            # surviving row in any other state (``merged`` inside the
            # merged-but-not-yet-settled window) comes back untouched,
            # with no correction. Say so instead of claiming a return.
            returned = record.state == "corrections_required"
            outcome = TurnOutcome(
                project_key,
                record.state,
                event.event_id,
                event.issue_id,
                "correction packets returned to lead"
                if returned
                else f"review is already {record.state}; the corrections "
                "verdict was not applied",
                review_id=record.review_id,
                merge_sha=record.merge_sha,
            )
            self._record_settled_in(connection, event.event_id, outcome)
            self._merger.complete_admitted_wake_in(
                connection, project_key, event.event_id
            )
        if correction is not None:
            self._lead.notify(correction)
        if returned:
            await self._reviews.return_corrections_to_lead(record)
        return outcome

    def _advance_coupled_lease_for_reviewer_fix_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        *,
        issue_id: str,
        manifest: CandidateManifest,
        successor_event_id: str,
        outstanding_candidate_sha: str,
        final_sha: str,
    ) -> tuple[str, str | None]:
        """Advance the issue's coupled worktree lease (INFRA-312).

        A live production incident: the wake/verdict identity a bounded
        Sol reviewer fix moves onto its successor SHA was advanced by
        :meth:`_advance_wake_to_reviewer_fix_successor` while the
        worktree lease's ``submitted_candidate_sha`` was left recording
        the OLD submitted candidate -- so the later sol -> fable return
        (:meth:`WorktreeLeases.transfer_writer_in`) refused because its
        observed HEAD no longer equaled what the lease still recorded.
        This closes that gap by advancing the lease in the SAME
        transaction as the wake rewrite above, so the two coupled
        identities can never diverge again.

        Resolves the issue's live worktree lease -- scoped to
        ``project_key``, ``issue_id``, a live state, and this
        candidate's branch -- and requires it to be exactly one, sol
        writer, at the writer ref the outstanding wake's own bound
        thread/generation composes (the identical ``f"{thread_id}:
        {generation}"`` shape :func:`hermes_orchestrator.merge_flow.
        _reviewer_channel_ref` gives the fable -> sol hand-over), and
        recording the outstanding wake's candidate sha as its submitted
        candidate. The observed final HEAD is the reviewer-fix
        successor manifest's own candidate sha -- ``CandidateManifest``
        carries no separate recorded head field, so this uses
        ``final_sha`` exactly as the ordinary sol -> fable return path
        uses its already-proven ``reviewed_sha``.

        ANY mismatch -- zero or several live leases, a branch other than
        the proven branch, the wrong writer role or ref, a submitted
        candidate sha that is not the outstanding wake's, an unobserved
        or diverged HEAD, or :class:`~hermes_orchestrator.worktrees.
        CleanupBlocked` from the CAS itself -- raises
        :class:`_CoupledLeaseAdvanceRefused`, which the caller's
        ``except`` (outside its own ``with self._database.transaction()``
        block) turns into the ordinary ``None`` refusal with the WHOLE
        transaction -- wake rewrite included -- rolled back.

        INFRA-312 (Sol correction ddee37b7):

        - the issue's ONE live lease is resolved by ``project_key`` and
          ``issue_id`` ALONE first -- never narrowed by branch in the
          same query -- so a second live lease on a foreign branch
          refuses outright (``len(live) != 1``) rather than being
          silently ignored in favor of whichever lease happens to match;
          only once exactly one is found is its ``branch`` required to
          equal the proven branch (``manifest.branch``, itself already
          proven equal to the recorded fix's and the original wake's own
          branch by the caller);
        - the observed final HEAD is now an ACTUAL read of the exact
          leased worktree path (:attr:`observe_head`), never a
          substitute for the identity it is proving -- a missing,
          unreadable, non-Git, or merely-different-SHA path refuses with
          zero writes.

        Sol correction c0ffab87 (C02): before any of the above, the
        just-rewritten ``wake_deliveries`` row's OWN registered
        ``manifest_digest`` is loaded on this SAME connection and
        required to equal the recorded ``reviewer_fixes`` row's
        ``manifest_digest`` for this exact successor; the manifest is
        then re-read from the wake's OWN registered ``manifest_path``
        under the confined root with ``expected_digest`` built from
        that registered column (INFRA-411: the stored stat record goes
        along advisory only) and required to equal ``manifest`` (the
        proven successor manifest the caller already validated). Any
        mismatch refuses with zero writes, exactly like every other
        check here.
        """

        assert self._reviews.lease_transfer is not None
        fix_row = connection.execute(
            "SELECT manifest_digest FROM reviewer_fixes WHERE "
            "project_key = ? AND issue_id = ? AND submitted_sha = ? "
            "AND final_sha = ? AND event_id = ? AND branch = ? "
            "AND state = 'recorded'",
            (
                project_key,
                issue_id,
                outstanding_candidate_sha,
                final_sha,
                successor_event_id,
                manifest.branch,
            ),
        ).fetchone()
        if fix_row is None or not fix_row["manifest_digest"]:
            raise _CoupledLeaseAdvanceRefused(
                f"no recorded reviewer-fix mapping for successor "
                f"{successor_event_id!r}"
            )
        recorded_manifest_digest = str(fix_row["manifest_digest"])
        wake_row = connection.execute(
            "SELECT thread_id, generation, manifest_path, "
            "manifest_digest FROM "
            "wake_deliveries WHERE project_key = ? AND event_id = ?",
            (project_key, successor_event_id),
        ).fetchone()
        if wake_row is None:
            raise _CoupledLeaseAdvanceRefused(
                f"advanced wake row for {successor_event_id!r} vanished"
            )
        wake_manifest_digest = wake_row["manifest_digest"]
        if (
            not wake_manifest_digest
            or str(wake_manifest_digest) != recorded_manifest_digest
        ):
            raise _CoupledLeaseAdvanceRefused(
                f"advanced wake row for {successor_event_id!r} manifest "
                "digest does not match the recorded reviewer-fix mapping"
            )
        wake_manifest_path = wake_row["manifest_path"]
        if not wake_manifest_path:
            raise _CoupledLeaseAdvanceRefused(
                f"advanced wake row for {successor_event_id!r} has no "
                "registered manifest path"
            )
        try:
            snapshot = read_manifest_snapshot(
                Path(str(wake_manifest_path)),
                root=self._manifest_root,
                expected_digest=recorded_manifest_digest,
            )
        except ManifestError as error:
            raise _CoupledLeaseAdvanceRefused(
                f"advanced wake row for {successor_event_id!r} manifest "
                f"is invalid: {error}"
            ) from error
        if snapshot.manifest != manifest:
            raise _CoupledLeaseAdvanceRefused(
                f"advanced wake row for {successor_event_id!r} manifest "
                "does not match the proven successor manifest"
            )
        thread_id = wake_row["thread_id"]
        generation = wake_row["generation"]
        expected_writer_ref = (
            f"{thread_id}:{generation}"
            if thread_id is not None and generation is not None
            else None
        )
        live = tuple(
            lease
            for lease in self._reviews.lease_transfer.active(project_key)
            if lease.issue_id == issue_id
            and lease.state in ("active", "checkpointed")
        )
        if len(live) != 1:
            raise _CoupledLeaseAdvanceRefused(
                f"issue {issue_id!r} in project {project_key!r} does not "
                "resolve to exactly one live worktree lease"
            )
        lease = live[0]
        if lease.branch != manifest.branch:
            raise _CoupledLeaseAdvanceRefused(
                f"worktree lease {lease.lease_id} branch {lease.branch!r} "
                f"does not match the proven branch {manifest.branch!r}"
            )
        if (
            canonical_writer_role(lease.writer_role) != REVIEWER_WRITER
            or lease.writer_ref != expected_writer_ref
        ):
            raise _CoupledLeaseAdvanceRefused(
                f"worktree lease {lease.lease_id} writer "
                f"({lease.writer_role!r}, {lease.writer_ref!r}) does not "
                f"match the outstanding wake's sol writer identity "
                f"('sol', {expected_writer_ref!r})"
            )
        if lease.submitted_candidate_sha != outstanding_candidate_sha:
            raise _CoupledLeaseAdvanceRefused(
                f"worktree lease {lease.lease_id} submitted candidate sha "
                f"{lease.submitted_candidate_sha!r} does not match the "
                f"outstanding wake's candidate {outstanding_candidate_sha!r}"
            )
        try:
            advanced = self._reviews.lease_transfer.advance_submitted_candidate_in(
                connection,
                lease.lease_id,
                expected_writer_role=REVIEWER_WRITER,
                expected_writer_ref=expected_writer_ref,
                expected_submitted_sha=outstanding_candidate_sha,
                final_sha=final_sha,
                observed_head=self.observe_head(Path(lease.path)),
            )
        except CleanupBlocked as error:
            raise _CoupledLeaseAdvanceRefused(str(error)) from error
        return advanced.lease_id, advanced.submitted_candidate_sha

    def _successor_provenance_pending(
        self,
        project_key: str,
        *,
        issue_id: str,
        successor_event_id: str,
        final_sha: str,
    ) -> bool:
        """Whether ``final_sha`` is a recorded reviewer-fix successor whose
        exact predecessor carries complete implementer provenance -- the
        one case a rowless submitted candidate may pass the early gate
        (INFRA-293 C03). The successor's own row is appended from that
        predecessor here, inside one transaction that re-proves the
        predecessor first, so a wake a pre-fix runtime already advanced
        (its successor never got a row) is repaired the same attributable,
        append-only way the advancement transaction repairs a fresh one;
        every later boundary still re-proves the row it finds."""

        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT submitted_sha FROM reviewer_fixes WHERE project_key = ? "
                "AND issue_id = ? AND event_id = ? AND final_sha = ? "
                "AND state = 'recorded'",
                (project_key, issue_id, successor_event_id, final_sha),
            ).fetchone()
            if row is None:
                return False
            predecessor_sha = str(row["submitted_sha"])
            if (
                implementer_provenance_blocker_in(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    candidate_sha=predecessor_sha,
                )
                is not None
            ):
                return False
            _append_successor_provenance_in(
                connection,
                project_key=project_key,
                issue_id=issue_id,
                predecessor_sha=predecessor_sha,
                successor_sha=final_sha,
                successor_event_id=successor_event_id,
            )
            return (
                implementer_provenance_blocker_in(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    candidate_sha=final_sha,
                )
                is None
            )

    def _advance_wake_to_reviewer_fix_successor(
        self,
        project_key: str,
        *,
        outstanding: WakeEvent,
        state: str,
        successor_event_id: str,
        issue_id: str,
        final_sha: str,
    ) -> WakeEvent | None:
        """Advance the ONE outstanding wake to its reviewer-fix successor.

        INFRA-194 (2026-09-03): Sol's bounded reviewer fix moves the
        branch head from the submitted candidate to a final SHA and the
        helper records that mapping durably in ``reviewer_fixes`` (state
        ``recorded``, carrying the successor ``fable_rework_ready`` event
        id and the manifest digest it published) -- but the outstanding
        ``wake_deliveries`` row still names the original event, so a
        submission against the successor was refused and one against
        the original could no longer find a pull request at its head.
        This proves the mapping from durable rows only: the recorded fix
        must belong to this project and issue, name exactly the
        outstanding wake's candidate as ``submitted_sha``, exactly the
        submitted event as its successor and exactly the submitted SHA
        as ``final_sha``; the successor manifest must exist under the
        confined root with the recorded digest and agree on event,
        candidate and issue. Then the exact outstanding row -- and only
        it, keyed by its original event, candidate and state -- is
        rewritten in place to the successor identity, keeping its
        delivered/admitted state, thread, generation and claim, and one
        ``wake_delivery.advanced`` event is journaled. Anything else
        returns ``None`` and the caller refuses exactly as before; a
        retry after the advance finds the successor outstanding
        directly, so the operation is idempotent.

        INFRA-312: in that SAME transaction, after the wake rewrite and
        before the event, the issue's coupled worktree lease is
        advanced too (:meth:`_advance_coupled_lease_for_reviewer_fix_in`)
        -- otherwise the wake/verdict identity moves onto the final SHA
        while the lease keeps recording the old submitted candidate, and
        the later sol -> fable return refuses on the diverged HEAD. Any
        refusal there rolls the wake rewrite back too, via
        :class:`_CoupledLeaseAdvanceRefused`. When
        ``self._reviews.lease_transfer`` is unwired, this behaves
        exactly as before INFRA-312: only the wake is advanced.

        Sol correction ddee37b7 (C03/C04): the recorded fix's
        ``manifest_json``/``manifest_digest`` must round-trip to a valid
        manifest whose digest matches ``manifest_digest`` and is
        byte-identical to the immutable successor manifest read from the
        confined root under that exact digest -- never a permissive
        placeholder such as ``'{}'``/``'deadbeef'``. The recorded fix's
        own ``branch`` and the ORIGINAL outstanding wake's own recorded
        ``branch`` (read BEFORE the rewrite below overwrites it) must
        both equal the proven successor manifest branch -- three-way
        branch agreement, checked before any write; the coupled lease's
        own branch is the fourth, checked in
        :meth:`_advance_coupled_lease_for_reviewer_fix_in`.
        """

        row = self._database.execute(
            "SELECT fix_id, manifest_digest, manifest_json, branch "
            "FROM reviewer_fixes WHERE project_key = ? AND issue_id = ? "
            "AND event_id = ? AND submitted_sha = ? AND final_sha = ? "
            "AND state = 'recorded'",
            (
                project_key,
                issue_id,
                successor_event_id,
                outstanding.candidate_sha,
                final_sha,
            ),
        ).fetchone()
        if row is None or outstanding.issue_id != issue_id:
            return None
        recorded_manifest_json = row["manifest_json"]
        recorded_digest = row["manifest_digest"]
        if not recorded_manifest_json or not recorded_digest:
            return None
        try:
            recorded_document = json.loads(str(recorded_manifest_json))
            recorded_manifest = manifest_from_document(recorded_document)
        except (ManifestError, ValueError, TypeError, KeyError):
            return None
        if manifest_digest_for(recorded_manifest) != str(recorded_digest):
            return None
        path = self._manifest_root / f"{successor_event_id}.json"
        try:
            snapshot = read_manifest_snapshot(
                path,
                root=self._manifest_root,
                expected_digest=str(recorded_digest),
            )
        except ManifestError as error:
            raise SubmissionRejected(
                f"reviewer-fix successor manifest is invalid: {error}"
            ) from error
        manifest = snapshot.manifest
        if (
            manifest != recorded_manifest
            or manifest.event_id != successor_event_id
            or manifest.candidate_sha != final_sha
            or manifest.base_sha != outstanding.base_sha
            or issue_id not in manifest.linear_issues
            or row["branch"] != manifest.branch
        ):
            return None
        original_wake_row = self._database.execute(
            "SELECT branch FROM wake_deliveries WHERE project_key = ? "
            "AND event_id = ? AND candidate_sha = ? AND issue_id = ? "
            "AND state = ?",
            (
                project_key,
                outstanding.event_id,
                outstanding.candidate_sha,
                issue_id,
                state,
            ),
        ).fetchone()
        if original_wake_row is None or original_wake_row["branch"] != manifest.branch:
            return None
        identity = snapshot.identity
        stamp = datetime.now(UTC).isoformat()
        try:
            with self._database.transaction() as connection:
                # INFRA-293 (Sol fdcbbeb4 C03): the successor's complete
                # immutable provenance is proven INSIDE the transaction
                # that advances the wake and its coupled lease, before
                # either write, so a partial successor never acquires a
                # durable successor identity; the raise rolls back both.
                # A reviewer-fix successor is the SAME producing authority's
                # candidate carried forward by the bounded mechanical fix,
                # so when the successor has no row of its own yet, its
                # provenance is appended from the exact predecessor row the
                # recorded mapping binds it to -- write-once, attributable
                # to this successor event, and only when the predecessor's
                # own implementer identity is complete (a partial
                # predecessor can never launder a complete successor).
                _append_successor_provenance_in(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    predecessor_sha=outstanding.candidate_sha,
                    successor_sha=final_sha,
                    successor_event_id=successor_event_id,
                )
                successor_blocker = implementer_provenance_blocker_in(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    candidate_sha=final_sha,
                )
                if successor_blocker is not None:
                    raise ProvenanceSubmissionRejected(successor_blocker)
                cursor = connection.execute(
                    "UPDATE wake_deliveries SET event_id = ?, status = ?, "
                    "candidate_sha = ?, base_sha = ?, branch = ?, "
                    "manifest_path = ?, manifest_digest = ?, "
                    "manifest_device = ?, manifest_inode = ?, "
                    "manifest_size = ?, manifest_mtime_ns = ?, "
                    "manifest_mode = ?, updated_at = ? "
                    "WHERE project_key = ? AND event_id = ? AND candidate_sha = ? "
                    "AND issue_id = ? AND state = ?",
                    (
                        successor_event_id,
                        manifest.status,
                        final_sha,
                        manifest.base_sha,
                        manifest.branch,
                        str(path),
                        snapshot.digest,
                        identity.device,
                        identity.inode,
                        identity.size,
                        identity.mtime_ns,
                        identity.mode,
                        stamp,
                        project_key,
                        outstanding.event_id,
                        outstanding.candidate_sha,
                        issue_id,
                        state,
                    ),
                )
                if cursor.rowcount != 1:
                    return None
                lease_id: str | None = None
                lease_submitted_candidate_sha: str | None = None
                if self._reviews.lease_transfer is not None:
                    lease_id, lease_submitted_candidate_sha = (
                        self._advance_coupled_lease_for_reviewer_fix_in(
                            connection,
                            project_key,
                            issue_id=issue_id,
                            manifest=manifest,
                            successor_event_id=successor_event_id,
                            outstanding_candidate_sha=outstanding.candidate_sha,
                            final_sha=final_sha,
                        )
                    )
                self._events.append(
                    connection,
                    EventInput(
                        event_type="wake_delivery.advanced",
                        aggregate_type="wake_delivery",
                        aggregate_id=successor_event_id,
                        payload={
                            "project_key": project_key,
                            "issue_id": issue_id,
                            "original_event_id": outstanding.event_id,
                            "original_candidate_sha": outstanding.candidate_sha,
                            "candidate_sha": final_sha,
                            "fix_id": str(row["fix_id"]),
                            "reason": "reviewer-fix successor",
                            "lease_id": lease_id,
                            "lease_submitted_candidate_sha": (
                                lease_submitted_candidate_sha
                            ),
                        },
                    ),
                )
        except _CoupledLeaseAdvanceRefused:
            return None
        return WakeEvent(
            status=manifest.status,
            issue_id=outstanding.issue_id,
            candidate_sha=final_sha,
            base_sha=manifest.base_sha,
            manifest_path=str(path),
            event_id=successor_event_id,
            manifest_digest=snapshot.digest,
        )

    def check_submission_gates(
        self,
        project_key: str,
        *,
        issue_id: str,
        event_id: str,
        candidate_sha: str,
        reviewed_thread_id: str,
        reviewed_generation: int,
    ) -> tuple[ProjectConfig, ReviewerChannel]:
        """The read-only refusal gates :meth:`submit_review` runs first.

        INFRA-393 (critique M1): these were the opening statements of
        :meth:`submit_review`, moved here unchanged so the ``submit-review``
        CLI can run them BEFORE its inline admission reconcile. That
        reconcile is a full ``deliver`` and commits the wake's admission,
        so running it ahead of these gates let a submission refused
        ``self_review_refused`` (or on provenance, or on a stale thread
        or generation) leave durable writes behind. Every check here is a
        read: an unknown project, an explicitly held review, a reviewer
        channel that is not ready, a thread or generation that is not the
        ready binding, incomplete implementer provenance, and self-review
        each raise their existing typed :class:`SubmissionRejected` with
        zero writes. :meth:`submit_review` still calls this itself, so a
        caller that never calls it directly loses nothing.
        """

        project = self._projects.get(project_key)
        if project is None:
            raise SubmissionRejected(f"unknown project {project_key!r}")
        if self._database.execute(
            "SELECT 1 FROM wake_deliveries WHERE project_key=? AND event_id=? "
            "AND state='review_held'", (project_key, event_id),
        ).fetchone():
            raise SubmissionRejected("review is explicitly held; resume it first")
        channel = self._merger.read_channel(project_key)
        if channel is None or channel.state != "ready":
            raise SubmissionRejected(
                "the project's reviewer channel is not ready"
            )
        if (
            channel.thread_id != reviewed_thread_id
            or channel.generation != reviewed_generation
        ):
            raise SubmissionRejected(
                "submission does not match the ready reviewer-channel "
                "binding (thread or generation)"
            )
        # INFRA-293 (Sol fdcbbeb4 C02/C03): the immutable implementer
        # identity of the SUBMITTED candidate is a hard review gate that
        # runs before duplicate/rework routing, before reviewer-fix
        # successor advancement, before external approval discovery, and
        # before ANY persistence -- so a partial (or missing) candidate's
        # verdict, resubmission, or successor rejects with zero durable
        # writes and a typed, operator-readable reason. The persisting
        # transactions (``record_verdict_in``, ``rework_approved_
        # unmerged_in``, the successor advancement) re-prove it again.
        provenance_blocker = implementer_provenance_blocker(
            self._database,
            project_key=project_key,
            issue_id=issue_id,
            candidate_sha=candidate_sha,
        )
        if provenance_blocker is not None and not (
            provenance_blocker.reason_code == PROVENANCE_MISSING
            and self._successor_provenance_pending(
                project_key,
                issue_id=issue_id,
                successor_event_id=event_id,
                final_sha=candidate_sha,
            )
        ):
            # A reviewer-fix successor has no row of its own until the
            # advancement transaction appends it from the exact COMPLETE
            # predecessor the recorded mapping binds it to (C03); that is
            # the one rowless shape that proceeds here, and it is re-proven
            # inside that transaction before any write.
            raise ProvenanceSubmissionRejected(provenance_blocker)
        # INFRA-393 design section (c) O6: self-review refusal, checked
        # before any persistence, beside the provenance gate above --
        # the reviewing seat must remain independent of the seat that
        # implemented this EXACT candidate (project, issue, candidate
        # sha -- ``candidate_provenance``'s own primary key). A project
        # whose reviewer lives in an identity space disjoint from the
        # implementer's (Codex's opaque App-Server thread ids) can never
        # collide here; this is the fail-closed backstop for a runtime
        # (claude-code) whose reviewer and implementer seats share the
        # SAME cell-id space.
        provenance_row = self._database.execute(
            "SELECT implementer_seat_id, implementer_generation FROM "
            "candidate_provenance WHERE project_key = ? AND issue_id = ? "
            "AND candidate_sha = ?",
            (project_key, issue_id, candidate_sha),
        ).fetchone()
        if (
            provenance_row is not None
            and provenance_row["implementer_seat_id"] is not None
        ):
            implementer_seat_id = str(provenance_row["implementer_seat_id"])
            if implementer_seat_id == channel.thread_id:
                raise SelfReviewSubmissionRejected()
            implementer_generation = provenance_row["implementer_generation"]
            if implementer_generation is not None:
                implementer_binding = self._database.execute(
                    "SELECT session_id FROM worker_bindings WHERE "
                    "cell_id = ? AND generation = ?",
                    (implementer_seat_id, int(implementer_generation)),
                ).fetchone()
                # INFRA-393 I2a: the reviewing seat's ACTIVE binding is
                # resolved by its cell alone. The channel generation
                # bumps on every rotation independently of
                # ``worker_bindings.generation``, so matching the two
                # found no reviewer binding at all after a rotation
                # onto another cell and silently skipped this check.
                reviewer_binding = self._database.execute(
                    "SELECT session_id FROM worker_bindings WHERE "
                    "cell_id = ? AND state = 'active'",
                    (channel.thread_id,),
                ).fetchone()
                if (
                    implementer_binding is not None
                    and reviewer_binding is not None
                    and implementer_binding["session_id"]
                    == reviewer_binding["session_id"]
                ):
                    raise SelfReviewSubmissionRejected()
        return project, channel

    async def submit_review(
        self,
        project_key: str,
        *,
        issue_id: str,
        event_id: str,
        candidate_sha: str,
        reviewed_thread_id: str,
        reviewed_generation: int,
        verdict_json: str,
        failed_check: str | None = None,
    ) -> TurnOutcome:
        """Accept Sol's explicit final verdict and settle it exactly once.

        INFRA-249 Part B: ``failed_check`` names the GitHub check whose
        failure prompted a corrections_required resubmission for a wake
        event whose PRIOR submission already settled ``approved`` (the
        candidate never merged). It is otherwise inert -- recorded only
        in the ``review.rework_reopened`` payload the approved-unmerged
        rework transition appends (see ``_resolve_duplicate`` below) --
        and every other submission ignores it entirely.

        Operator correction ec1f6bdf: the verdict is submitted, never
        inferred. Every field is validated against the outstanding
        admitted/delivered wake, the immutable manifest, and the ready
        reviewer-channel binding before anything durable happens; the
        verdict is then persisted exactly once (event_id is the
        compare-and-set key) and the shared idempotent settlement path
        runs immediately. An identical duplicate returns the recorded
        result; a conflicting or stale submission raises
        :class:`SubmissionRejected` with no side effects.

        Sol correction 743338e2: the ready reviewer-channel binding is
        validated before duplicate resolution, so a duplicate is
        idempotent only while its thread and generation are still the
        current binding. A ``submitted`` row left stale by a channel
        replacement never resolves as a duplicate: this fresh submission
        from the new binding supersedes it with an UPDATE-if-stale CAS
        that re-binds the event's single row (the event_id primary key)
        to the new identity inside one transaction, and persistence
        itself is conditioned on the channel still holding that exact
        binding.

        INFRA-212: every validation named above -- project, reviewer
        channel, thread, generation, outstanding wake, event, issue,
        candidate SHA, immutable manifest, and the verdict document
        itself -- is proven from durable local state, so a
        ``corrections_required`` submission validates, persists and
        settles with no Linear, GitHub, CircleCI, App Server, Keychain,
        network or cmux access at all. Only an approval, which must
        cross the merge boundary, reaches the credentialed steps, and
        those still fail closed exactly as before when a credential
        cannot be read.
        """

        project, channel = self.check_submission_gates(
            project_key,
            issue_id=issue_id,
            event_id=event_id,
            candidate_sha=candidate_sha,
            reviewed_thread_id=reviewed_thread_id,
            reviewed_generation=reviewed_generation,
        )
        existing = self._read_submission(event_id)
        stale_existing = existing is not None and (
            existing.state == "submitted"
            and (
                existing.reviewed_thread_id != channel.thread_id
                or existing.reviewed_generation != channel.generation
            )
        )
        if existing is not None and not stale_existing:
            # INFRA-200: ``existing.verdict_json`` is already durably
            # stored in its normalized form (see ``_persist_submission``/
            # ``_supersede_submission`` below), so this RAW, not-yet-
            # parsed resubmission is normalized the same way, purely for
            # this identity comparison, before any wake or manifest is
            # even read.
            return await self._resolve_duplicate(
                existing,
                project_key=project_key,
                issue_id=issue_id,
                event_id=event_id,
                candidate_sha=candidate_sha,
                reviewed_thread_id=reviewed_thread_id,
                reviewed_generation=reviewed_generation,
                verdict_json=_normalize_verdict_json_best_effort(verdict_json),
                failed_check=failed_check,
            )
        await self._reviews.resume_settlements(project_key)
        outstanding = self.outstanding_wake(project_key)
        if outstanding is None:
            raise SubmissionRejected(
                "no outstanding admitted or delivered wake for the project"
            )
        event, state = outstanding
        if event.event_id != event_id:
            # INFRA-194 (2026-09-03): a reviewer-fix successor is proven
            # lazily at this boundary -- the recorded ``reviewer_fixes``
            # row must map the outstanding wake's exact candidate to the
            # submitted event/final SHA -- and only then is that one wake
            # advanced to the successor identity so the ordinary
            # validation below continues against the final head.
            advanced = self._advance_wake_to_reviewer_fix_successor(
                project_key,
                outstanding=event,
                state=state,
                successor_event_id=event_id,
                issue_id=issue_id,
                final_sha=candidate_sha,
            )
            if advanced is None:
                raise SubmissionRejected(
                    "submission event does not match the outstanding wake"
                )
            event = advanced
        if event.issue_id != issue_id or event.candidate_sha != candidate_sha:
            raise SubmissionRejected(
                "submission does not match the outstanding wake's issue "
                "or candidate SHA"
            )
        try:
            snapshot = read_manifest_snapshot(
                Path(event.manifest_path),
                root=self._manifest_root,
                expected_digest=event.manifest_digest,
            )
        except ManifestError as error:
            raise SubmissionRejected(
                f"immutable manifest is invalid: {error}"
            ) from error
        manifest = snapshot.manifest
        if (
            manifest.event_id != event_id
            or manifest.candidate_sha != candidate_sha
            or issue_id not in manifest.linear_issues
        ):
            raise SubmissionRejected(
                "submission does not match the immutable manifest"
            )
        binding = VerdictBinding(
            repository=project.github_repo,
            branch=manifest.branch,
            reviewed_sha=candidate_sha,
        )
        try:
            document = ReviewVerdict.from_wire(verdict_json, expected=binding)
        except VerdictError as error:
            raise SubmissionRejected(
                f"verdict document is invalid: {error}"
            ) from error
        # INFRA-200: persist the NORMALIZED envelope -- durable value plus
        # the ``label``/``reviewer_fix`` markers ``parse_verdict`` merged
        # in -- rather than the raw pre-parse string, so a stored
        # ``submitted_verdicts.verdict_json`` row retains the original
        # reviewer-facing label. ``document.verdict_json`` is only empty
        # for a ``ReviewVerdict`` built outside ``parse_verdict`` (never
        # the case here, since ``document`` came from ``parse_verdict``
        # above), so the raw fallback is defensive, not a normal path.
        persisted_verdict_json = document.verdict_json or verdict_json
        # INFRA-212: everything above is proven from durable local state
        # alone -- the outstanding wake, the immutable manifest, the
        # ready reviewer-channel binding, and the submitted document.
        # Everything below is needed only by a verdict that will cross an
        # external boundary, so a corrections_required submission reaches
        # persistence and settlement without a single credential read.
        needs_external = document.verdict == "approved"
        submit_stack_binding: StackAdmissionBinding | None = None
        # INFRA-372: the two ordinary, self-resolving aggregate-authority
        # WAITS (``review_intake.py``) that an in-flight
        # 'accepting' -> 'finalizing'/'settling' transition (or an
        # equivalent repair-custody transition) clears on its own --
        # never a structural defect in THIS candidate. Both are raised
        # only on the branch-MISMATCH path (a stack member awaiting the
        # aggregate/repair custody it does not itself occupy):
        # ``OpenPullRequestOccupied`` when no LIVE (not necessarily
        # 'accepting') designation names the one open pull request yet,
        # ``StackBaseUnproven`` when one does but this candidate's base
        # is not yet proven against it. ``emission.py``'s ``_intake``
        # classifies each of them non-terminally (``blocked_open_pull_
        # request`` / ``blocked_stack_base_unproven``) and never files a
        # coordinator action, and ``_settle_wake``'s own settlement-time
        # admission already treats any of them, via its generic
        # ``CandidateRejected`` handler, as the retryable
        # ``admission_race`` outcome -- the wake left exactly
        # ``'delivered'`` with zero additional writes. Prevalidation must
        # agree: an APPROVED verdict that hits one of these here is
        # deferred for settlement retry -- exactly like the pre-existing
        # ``MergeWindowExhausted``/``PriorMergeFailed`` pass-through
        # below -- never converted into a terminal ``SubmissionRejected``.
        #
        # Deliberately EXCLUDES ``AggregateAuthorityRequired`` (and its
        # subclasses ``AggregatePrHeadDrifted``/
        # ``AggregateFoundingSuccessorRequired``): that exception is
        # raised only on the SAME-BRANCH path (this candidate IS the
        # designated aggregate's/repair custody's own live pull request,
        # but not the authority-bound founder) --
        # ``test_out_of_band_same_branch_head_replacement_never_merges``
        # and ``test_corrected_founder_merges_only_through_redesignate_
        # and_finalize`` (both in this file) pin that an out-of-band
        # branch hijack or an unredesignated corrected founder must stay
        # a hard, zero-write ``SubmissionRejected`` at THIS boundary even
        # when the emission-time intake gate is bypassed entirely --
        # deferring it here would let a candidate nobody authorized sit
        # durably submitted, waiting to merge the instant a coordinator
        # command resolves the authority question in ANY candidate's
        # favor, not necessarily this one's.
        self_resolving_aggregate_wait = (
            OpenPullRequestOccupied,
            StackBaseUnproven,
        )
        # Set only when the stack-admission proof below (not the
        # settlement-mirroring ``validate_only`` dry run further down)
        # hits one of those waits, so the own-PR discovery fallback that
        # follows -- meaningless for a stack member, which has no pull
        # request of its own -- is skipped rather than manufacturing an
        # unrelated "no pull request discovered" rejection.
        stack_admission_self_resolving = False
        if needs_external:
            # Sol correction 23a25779 packet 1: the first-class
            # STACK-MEMBER prevalidation branch. When the project has an
            # open aggregate designation whose branch is not this
            # candidate's, the candidate can only ever have been admitted
            # as a stack member -- it has no pull request of its own, and
            # the new contract forbids opening one -- so own-branch
            # discovery is skipped and the immutable identity is the
            # aggregate pull request the system itself proves here, with
            # the identical function the intake gate uses. Zero GitHub
            # reads for every project with no aggregate designation, and
            # the ordinary exact-own-PR path below is byte-for-byte
            # unchanged for every other candidate.
            try:
                if state == "admitted":
                    # Sol correction b0507ba1 packet 2: this wake was
                    # already admitted, so its binding is DURABLE. Reading
                    # it back is the only correct source -- re-proving
                    # here would make the prevalidation disagree with the
                    # settlement it is meant to mirror, and would let a
                    # released or re-designated aggregate silently rebind
                    # the candidate.
                    submit_stack_binding = consume_admitted_binding(
                        database=self._database,
                        project_key=project_key,
                        candidate_branch=manifest.branch,
                        durable=self._merger.admitted_stack_binding(
                            project_key, event.event_id
                        ),
                    )
                else:
                    submit_stack_binding = prove_stack_admission(
                        database=self._database,
                        github=self._github,
                        project=project,
                        project_key=project_key,
                        candidate_branch=manifest.branch,
                    )
            except GitHubError as error:
                raise SubmissionRejected(
                    f"aggregate pull-request identity could not be read: "
                    f"{error}"
                ) from error
            except self_resolving_aggregate_wait:
                # INFRA-372: ``prove_stack_admission`` (``merge.py``) can
                # raise ``StackBaseUnproven`` itself (an aggregate head
                # mid-publication) even while the designation IS
                # 'accepting'; a 'finalizing'/'settling' designation (or
                # an equivalent repair-custody transition) instead
                # surfaces below, from the settlement-mirroring
                # ``validate_only`` dry run, since this direct proof only
                # ever consults the 'accepting' row. Either way,
                # ``submit_stack_binding`` stays unset and nothing is
                # rejected here: the own-PR discovery fallback is skipped
                # (below) and this verdict is left to the dry run and,
                # ultimately, ``_settle_wake``'s own retry.
                stack_admission_self_resolving = True
            except CandidateRejected as rejected:
                raise SubmissionRejected(str(rejected)) from rejected
        if (
            needs_external
            and submit_stack_binding is None
            and not stack_admission_self_resolving
        ):
            # INFRA-217: PR identity is derived from GitHub — by
            # repository, head branch, and reviewed head SHA, merged
            # pulls included — never read from the document. The
            # discovery gate runs BEFORE any persistence, so an approval
            # with no pull request at the exact reviewed head (and any
            # discovery failure) rejects with zero durable writes and a
            # corrected retry starts clean.
            try:
                discovered = self._github.discover_pull_request(
                    project.github_repo,
                    branch=manifest.branch,
                    head_sha=candidate_sha,
                )
            except GitHubError as error:
                raise SubmissionRejected(
                    f"pull-request discovery failed: {error}"
                ) from error
            # Sol correction 6e1bfe60: discovery alone is not eligibility.
            # This full identity-and-state judgement runs before ANY
            # persistence (submitted_verdict, review, settlement,
            # correction, or wake-terminal write) below, so a closed-
            # unmerged, wrong-base, or foreign-head-repository pull
            # rejects with zero durable writes and a corrected retry for
            # the same wake starts clean.
            ineligibility = _approval_ineligibility_reason(discovered, project)
            if ineligibility is not None:
                # INFRA-372: ``prove_stack_admission`` above only ever
                # consults an 'accepting' aggregate (or repair-custody)
                # row, so a candidate durably queued behind one that has
                # moved to 'finalizing'/'settling' returns ``None`` from
                # it with NO exception at all -- indistinguishable, to
                # the check above, from "no aggregate is live" -- and
                # falls through to here, where it has no pull request of
                # its own to discover. Before raising this candidate's
                # own PR request ineligible, the exact settlement-
                # mirroring dry run below is tried early, ONLY to learn
                # whether it is actually one of the two self-resolving
                # aggregate-authority waits (it re-runs, harmlessly, at
                # its ordinary place below either way) -- never to admit
                # or persist anything here. A genuine structural
                # ineligibility (no PR at all, wrong base, foreign repo,
                # closed-unmerged) leaves that dry run silent or raises
                # something else entirely, and this discovery-derived
                # refusal -- unchanged -- still fires.
                if state == "delivered":
                    try:
                        self._admission.validate_only(
                            project_key,
                            event,
                            received_generation=channel.generation,
                            external_gates=needs_external,
                        )
                    except self_resolving_aggregate_wait:
                        stack_admission_self_resolving = True
                    except CandidateRejected:
                        pass
                if not stack_admission_self_resolving:
                    raise SubmissionRejected(ineligibility)

        # INFRA-217, Sol correction c02dc0fe: the complete read-only
        # candidate-admission checks -- exact remote-head (or
        # proven-deleted-branch) validation, base policy, and the intake
        # gate -- previously ran for the FIRST time inside
        # ``_settle_wake``'s call to ``CandidateAdmission.admit``, AFTER
        # this method had already persisted the submitted_verdicts row
        # below. A stale or mismatched remote branch could therefore
        # create a durable submission before the exact-head gate rejected
        # it, and ``_record_settled`` would then terminally record the
        # rejection, poisoning a corrected retry. ``validate_only`` runs
        # the identical checks here -- read-only, zero durable writes --
        # BEFORE ``_persist_submission``/``_supersede_submission``, so a
        # rejection here leaves every durable table and wake state
        # untouched and a corrected retry starts clean. This only applies
        # while the wake is still ``delivered``: an already-``admitted``
        # wake ran these same checks durably when it was admitted, and
        # ``_settle_wake`` does not re-run them for that state either, so
        # prevalidation stays consistent with the settlement-time gate it
        # mirrors. The settlement-time call to ``CandidateAdmission.admit``
        # inside ``_settle_wake`` is UNCHANGED and still re-runs the same
        # checks immediately before the actual admission, to catch races
        # between this prevalidation and settlement.
        #
        # INFRA-212: ``external_gates`` mirrors exactly what
        # ``_settle_wake`` will run for this same verdict, so
        # prevalidation stays a faithful dry run of the settlement gate
        # rather than a stricter or looser one.
        if state == "delivered":
            try:
                self._admission.validate_only(
                    project_key,
                    event,
                    received_generation=channel.generation,
                    external_gates=needs_external,
                )
            except (MergeWindowExhausted, PriorMergeFailed):
                # NOT prevalidation refusals. A full merge window keeps
                # the approved wake waiting, and a bound prior failure
                # routes a correction packet to the lead -- both are
                # recoverable outcomes the settlement path already
                # produces ('merge_window_waiting' /
                # 'blocked_prior_failure'), not
                # zero-write rejections of the submission. Converting
                # them here would turn a retryable deferral into a hard
                # refusal, so they deliberately fall through to
                # persistence and let ``_settle_wake`` handle them
                # exactly as before this correction. Both subclass
                # CandidateRejected, so this handler MUST precede it.
                pass
            except self_resolving_aggregate_wait:
                # INFRA-372: ``OpenPullRequestOccupied`` and
                # ``StackBaseUnproven`` are the same ordinary,
                # self-resolving aggregate-authority waits
                # ``prove_stack_admission`` above can hit -- most
                # commonly here, since this dry run mirrors the
                # settlement-time ``GitHubIntakeGate.validate`` that only
                # ever admits an 'accepting' designation, so a legitimately
                # queued stack candidate whose aggregate has moved to
                # 'finalizing'/'settling' (or an equivalent repair-custody
                # transition) surfaces one of them here. Exactly like the
                # ``MergeWindowExhausted``/``PriorMergeFailed`` pass-
                # through above, this is not a prevalidation refusal: it
                # falls through to persistence and ``_settle_wake``'s own
                # settlement-time admission re-evaluates it, landing on
                # the retryable ``admission_race`` outcome (zero
                # additional writes, wake left 'delivered') until the
                # aggregate transition clears and the identical verdict
                # settles. Both subclass ``CandidateRejected``, so this
                # handler MUST precede it.
                pass
            except CandidateRejected as rejected:
                raise SubmissionRejected(str(rejected)) from rejected
        if stale_existing:
            assert existing is not None
            submission = self._supersede_submission(
                existing,
                reviewed_thread_id=reviewed_thread_id,
                reviewed_generation=reviewed_generation,
                verdict_json=persisted_verdict_json,
            )
        else:
            submission = self._persist_submission(
                event_id=event_id,
                project_key=project_key,
                issue_id=issue_id,
                candidate_sha=candidate_sha,
                reviewed_thread_id=reviewed_thread_id,
                reviewed_generation=reviewed_generation,
                verdict_json=persisted_verdict_json,
            )
        if submission is None:
            # Lost the exactly-once CAS to a concurrent submission, or the
            # reviewer channel was replaced between validation and the
            # binding-conditioned persist.
            raced = self._read_submission(event_id)
            if raced is None:
                raise SubmissionRejected(
                    "the reviewer channel was replaced while persisting the "
                    "submission; submit again from the new binding"
                )
            # INFRA-200: ``persisted_verdict_json`` is already the exact
            # normalized form a winning racer's row would hold, so this
            # comparison needs no further normalization (unlike the
            # early, pre-parse duplicate check above).
            return await self._resolve_duplicate(
                raced,
                project_key=project_key,
                issue_id=issue_id,
                event_id=event_id,
                candidate_sha=candidate_sha,
                reviewed_thread_id=reviewed_thread_id,
                reviewed_generation=reviewed_generation,
                verdict_json=persisted_verdict_json,
                failed_check=failed_check,
            )
        return await self._settle_and_release(
            project, project_key, channel, event, state, submitted=submission
        )

    async def advance_review(
        self,
        project_key: str,
        *,
        issue_id: str,
        event_id: str,
        candidate_sha: str,
        reviewed_thread_id: str,
        reviewed_generation: int,
        verdict_json: str,
    ) -> TurnOutcome:
        """Record INFRA-444 advance-review evidence for a QUEUED candidate.

        The candidate INFRA-221 holds behind another candidate's
        unsettled verdict (``wake_deliveries.state = 'pending'``) never
        held the reviewer here -- this is deliberately NOT
        :meth:`submit_review`, which only ever settles the ONE
        admitted/delivered wake :meth:`outstanding_wake` returns
        (INFRA-223: that restriction stays exactly as it is). This is a
        second, narrower entry point for every OTHER still-pending wake
        of the same project.

        The read-only gates are identical to :meth:`submit_review`'s own
        (:meth:`check_submission_gates`, reused verbatim): an unknown
        project, an explicitly held review, a not-ready or mismatched
        reviewer channel, incomplete implementer provenance, and
        self-review all refuse here exactly as they do there, with zero
        writes.

        A submitted ``verdict: "approved"`` document is recorded as
        'clear' advance evidence -- nothing found against this exact SHA
        so far -- and is not itself an approval of the merge: this method
        opens no pull request, discovers no pull request, reads no CI,
        and writes no settlement (INFRA-383 slice 2: when the slot frees,
        :meth:`_release_one` may submit it through :meth:`submit_review`
        at that same exact head -- the only approval path). It is
        recorded as a plain ``review.advance_evidence`` event on the EXISTING ``events``
        table (:meth:`ReviewService.record_advance_clear_evidence_in`) --
        never a second review store. A ``corrections_required`` document
        is delivered straight to the ordinary ``reviews`` row
        (:meth:`ReviewService.record_verdict_in`, called directly here,
        exactly the way the atomic rework-settlement path already does)
        and returns its packets to the lead without ever touching the
        publication slot. Every genuine approval still crosses the
        exact-head boundary through :meth:`submit_review`, unchanged --
        once the candidate reaches the slot, either Harness submits this
        'clear' evidence there (INFRA-383 slice 2, only while it is still
        consumable) or the seat reviews it through an ordinary wake.

        A 'clear' finding is refused OUTRIGHT, with zero writes, when it
        would already be stale on arrival: the project's local
        integration branch has moved under one of the candidate's own
        touched files since its base (:meth:`ReviewService.
        advance_evidence_staleness_reason`). Nothing is ever recorded
        that is already known to be untrustworthy.

        Identity is proven against the QUEUED wake's own frozen row and
        its immutable manifest -- never inferred. A FRESH 'clear' event
        or a FRESH corrections delivery both require the exact
        ``event_id`` to currently be ``state = 'pending'`` with exactly
        this ``issue_id``/``candidate_sha``, proven a second time inside
        the write transaction's own compare-and-set so a competing
        claim, resubmission or withdrawal between the read and the write
        loses the race with zero writes. A REPLAY of an already-recorded
        identical finding needs no such freshness -- see below.

        Replay and supersession are decided independently for the two
        finding kinds, because they live in two different stores with no
        shared identity: an identical 'clear' resubmission (byte-for-byte
        the same content once normalized) for the same (event, candidate
        sha) is a stable, zero-write replay; one that changes the
        content refuses (:class:`AdvanceEvidenceConflict`). An identical
        ``corrections_required`` resubmission replays through
        :meth:`ReviewService.record_verdict_in`'s own existing-row
        identity check, unchanged. A prior 'clear' event is NEVER in the
        way of a LATER ``corrections_required`` finding for the exact
        same still-pending wake -- the corrections path never reads or
        writes the events table at all, so recording 'clear' first and
        then finding something on a closer look is a supported,
        ordinary supersession, not a conflict.
        """

        project, channel = self.check_submission_gates(
            project_key,
            issue_id=issue_id,
            event_id=event_id,
            candidate_sha=candidate_sha,
            reviewed_thread_id=reviewed_thread_id,
            reviewed_generation=reviewed_generation,
        )
        wake_row = self._database.execute(
            "SELECT * FROM wake_deliveries WHERE project_key = ? "
            "AND event_id = ?",
            (project_key, event_id),
        ).fetchone()
        if wake_row is None:
            raise SubmissionRejected(
                f"no wake found for project {project_key!r} event "
                f"{event_id!r}"
            )
        if (
            str(wake_row["issue_id"]) != issue_id
            or str(wake_row["candidate_sha"]) != candidate_sha
        ):
            raise SubmissionRejected(
                "advance-review event does not match the wake's own "
                "issue or candidate SHA"
            )
        try:
            snapshot = read_manifest_snapshot(
                Path(str(wake_row["manifest_path"])),
                root=self._manifest_root,
                expected_digest=str(wake_row["manifest_digest"]),
            )
        except ManifestError as error:
            raise SubmissionRejected(
                f"immutable manifest is invalid: {error}"
            ) from error
        manifest = snapshot.manifest
        if (
            manifest.event_id != event_id
            or manifest.candidate_sha != candidate_sha
            or issue_id not in manifest.linear_issues
        ):
            raise SubmissionRejected(
                "advance-review submission does not match the immutable "
                "manifest"
            )
        binding = VerdictBinding(
            repository=project.github_repo,
            branch=manifest.branch,
            reviewed_sha=candidate_sha,
        )
        try:
            document = ReviewVerdict.from_wire(verdict_json, expected=binding)
        except VerdictError as error:
            raise SubmissionRejected(
                f"verdict document is invalid: {error}"
            ) from error
        # ``parse_verdict`` closes the grammar to exactly two values, and
        # its own packet rule (verdicts.py) makes each one structurally
        # safe here: ``approved`` NEVER carries packets, and
        # ``corrections_required`` ALWAYS carries at least one. A
        # submitted ``verdict: "approved"`` document is recorded as
        # 'clear' advance evidence, not an approval here. Only
        # :meth:`submit_review`, at the exact head, can approve -- which
        # INFRA-383 slice 2 does with this evidence when the slot frees
        # and it is still consumable (:meth:`_consumable_advance_evidence`).
        finding = "clear" if document.verdict == "approved" else document.verdict
        persisted_verdict_json = document.verdict_json or verdict_json

        if finding == "clear":
            return self._record_advance_clear(
                project_key,
                issue_id=issue_id,
                event_id=event_id,
                candidate_sha=candidate_sha,
                manifest=manifest,
                channel=channel,
                verdict_json=persisted_verdict_json,
            )
        return await self._record_advance_corrections(
            project_key,
            issue_id=issue_id,
            event_id=event_id,
            candidate_sha=candidate_sha,
            manifest=manifest,
            channel=channel,
            document=document,
        )

    def _record_advance_clear(
        self,
        project_key: str,
        *,
        issue_id: str,
        event_id: str,
        candidate_sha: str,
        manifest: CandidateManifest,
        channel: ReviewerChannel,
        verdict_json: str,
    ) -> TurnOutcome:
        """The 'clear' half of :meth:`advance_review` -- a plain
        ``events`` row, refused outright when it would already be stale.
        """

        stale_reason = self._reviews.advance_evidence_staleness_reason(
            project_key=project_key,
            base_sha=manifest.base_sha,
            changed_files=manifest.changed_files,
            git=self._git,
        )
        if stale_reason is not None:
            raise SubmissionRejected(
                f"advance-review evidence would already be stale on "
                f"arrival: {stale_reason}"
            )
        with self._database.transaction() as connection:
            already = connection.execute(
                "SELECT 1 FROM events WHERE event_id = ?",
                (
                    self._reviews.advance_evidence_event_id(
                        project_key, event_id, candidate_sha
                    ),
                ),
            ).fetchone()
            if already is None:
                current = connection.execute(
                    "SELECT state, issue_id, candidate_sha FROM "
                    "wake_deliveries WHERE project_key = ? AND event_id = ?",
                    (project_key, event_id),
                ).fetchone()
                if (
                    current is None
                    or str(current["state"]) != "pending"
                    or str(current["issue_id"]) != issue_id
                    or str(current["candidate_sha"]) != candidate_sha
                ):
                    raise SubmissionRejected(
                        "advance-review requires the exact wake to be "
                        "durably queued ('pending') for a fresh finding; "
                        "the current reviewer slot owner submits through "
                        "submit-review instead"
                    )
            try:
                _payload, fresh = self._reviews.record_advance_clear_evidence_in(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    event_id=event_id,
                    candidate_sha=candidate_sha,
                    base_sha=manifest.base_sha,
                    changed_files=manifest.changed_files,
                    reviewer_thread_id=channel.thread_id,
                    reviewer_generation=channel.generation,
                    verdict_json=verdict_json,
                )
            except AdvanceEvidenceConflict as error:
                raise SubmissionRejected(str(error)) from error
        reason = (
            "advance review evidence recorded; the candidate stays "
            "queued and holds no publication slot"
            if fresh
            else "advance review evidence already recorded; the "
            "candidate stays queued and holds no publication slot"
        )
        return TurnOutcome(
            project_key, ADVANCE_EVIDENCE_RECORDED, event_id, issue_id, reason
        )

    async def _record_advance_corrections(
        self,
        project_key: str,
        *,
        issue_id: str,
        event_id: str,
        candidate_sha: str,
        manifest: CandidateManifest,
        channel: ReviewerChannel,
        document: ReviewVerdict,
    ) -> TurnOutcome:
        """The corrections half of :meth:`advance_review` -- delivered to
        the ordinary ``reviews`` row exactly as the atomic
        rework-settlement path already does, with the queued wake
        retired straight from 'pending' to 'rejected'.

        A review row already recorded for this exact ``review_id`` is
        NEVER handed blind to :meth:`ReviewService.record_verdict_in` --
        that would let its own generic "review id is already bound to a
        different candidate" identity mismatch (a REAL condition here:
        the slot review for this event may already be `'approved'`, with
        a real published ``pr_number``) surface as a raw, unhandled
        ``ValueError`` instead of a typed refusal. The existing row's
        own state/identity is checked FIRST: only an exact
        ``'corrections_required'`` replay of THIS candidate (same
        ``reviewed_sha``, ``branch``, and ``pr_number = 0`` -- the
        advance-review convention for "no pull request") may proceed
        (into ``record_verdict_in``'s own, now-guaranteed-matching,
        replay branch); anything else -- an approved slot review, a
        different candidate, a real published PR -- is refused outright,
        zero writes. The pending-wake CAS runs ONLY on the fresh path (no
        existing row), exactly as before.
        """

        review_id = f"review:{project_key}:{event_id}"
        record = None
        correction = None
        with self._database.transaction() as connection:
            existing_review = connection.execute(
                "SELECT state, reviewed_sha, pr_number, branch FROM reviews "
                "WHERE review_id = ?",
                (review_id,),
            ).fetchone()
            if existing_review is None:
                current = connection.execute(
                    "SELECT state, issue_id, candidate_sha FROM "
                    "wake_deliveries WHERE project_key = ? AND event_id = ?",
                    (project_key, event_id),
                ).fetchone()
                if (
                    current is None
                    or str(current["state"]) != "pending"
                    or str(current["issue_id"]) != issue_id
                    or str(current["candidate_sha"]) != candidate_sha
                ):
                    raise SubmissionRejected(
                        "advance-review requires the exact wake to be "
                        "durably queued ('pending'); the current reviewer "
                        "slot owner submits its verdict through "
                        "submit-review instead"
                    )
                rejected = self._merger.reject_pending_wake_in(
                    connection, project_key, event_id, candidate_sha=candidate_sha
                )
                if not rejected:
                    raise SubmissionRejected(
                        "the queued wake changed state while advance-review "
                        "was being recorded; nothing was written"
                    )
            elif (
                str(existing_review["state"]) != "corrections_required"
                or str(existing_review["reviewed_sha"]) != candidate_sha
                or int(existing_review["pr_number"]) != 0
                or str(existing_review["branch"]) != manifest.branch
            ):
                raise SubmissionRejected(
                    f"a review already exists for event {event_id!r} "
                    f"(state={existing_review['state']!r}) that is not an "
                    "advance-review corrections replay of this exact "
                    "candidate; refused"
                )
            admitted = AdmittedCandidate(
                project_key=project_key,
                manifest=manifest,
                thread_id=channel.thread_id,
                generation=channel.generation,
            )
            try:
                record, correction = self._reviews.record_verdict_in(
                    connection, admitted, issue_id, document
                )
            except ReworkSettlementBlocked as error:
                raise SubmissionRejected(
                    f"advance-review correction could not be recorded: "
                    f"{error}"
                ) from error
            except ValueError as error:
                raise SubmissionRejected(
                    f"advance-review correction could not be recorded: "
                    f"{error}"
                ) from error

        assert record is not None
        await self._reviews.finish_advance_correction(
            record,
            correction,
            packets=document.packets,
            project_key=project_key,
        )
        return TurnOutcome(
            project_key, ADVANCE_CORRECTIONS_RETURNED, event_id, issue_id,
            "corrections returned to the lead from advance review; the "
            "candidate never held the publication slot",
            review_id=record.review_id,
        )

    async def _resolve_duplicate(
        self,
        existing: _Submission,
        *,
        project_key: str,
        issue_id: str,
        event_id: str,
        candidate_sha: str,
        reviewed_thread_id: str,
        reviewed_generation: int,
        verdict_json: str,
        failed_check: str | None = None,
    ) -> TurnOutcome:
        """Idempotent identical duplicate; conflicting one fails closed.

        INFRA-249 Part B: one specific "conflict" is not a conflict at
        all -- a durably ``settled`` row whose stored verdict was
        ``approved`` (the candidate never merged) and whose new
        submission is a ``corrections_required`` document for the exact
        same project/issue/candidate identity. That is Sol reopening an
        approved-but-unmerged candidate after its GitHub checks failed,
        through this same ``submit-review`` entry point, and it routes
        into :meth:`_rework_approved_unmerged` instead of the ordinary
        refusal below. ``_maybe_rework_approved_unmerged`` returns
        ``None`` for every other case (different identity, an
        unparseable or non-corrections new document, an already non-
        approved stored verdict), in which case this falls through to
        the unchanged conflict refusal.
        """

        identical = (
            existing.project_key == project_key
            and existing.issue_id == issue_id
            and existing.candidate_sha == candidate_sha
            and existing.reviewed_thread_id == reviewed_thread_id
            and existing.reviewed_generation == reviewed_generation
            and existing.verdict_json == verdict_json
        )
        if not identical:
            rework = await self._maybe_rework_approved_unmerged(
                existing,
                project_key=project_key,
                issue_id=issue_id,
                event_id=event_id,
                candidate_sha=candidate_sha,
                reviewed_thread_id=reviewed_thread_id,
                reviewed_generation=reviewed_generation,
                verdict_json=verdict_json,
                failed_check=failed_check,
            )
            if rework is not None:
                return rework
            parked = await self._maybe_resolve_refused_park(
                existing,
                project_key=project_key,
                issue_id=issue_id,
                candidate_sha=candidate_sha,
                reviewed_thread_id=reviewed_thread_id,
                reviewed_generation=reviewed_generation,
                verdict_json=verdict_json,
                failed_check=failed_check,
            )
            if parked is not None:
                return parked
            raise SubmissionRejected(
                "a conflicting verdict submission already exists for "
                "this wake event"
            )
        if existing.state == "settled" and existing.result_json is not None:
            outcome = _outcome_from_json(existing.result_json)
            if outcome.kind == "corrections_required":
                # Sol correction (packet 1, Critical, test (b)): the
                # atomic terminal commit (review, correction,
                # submission, wake) can precede a crash that never runs
                # ``return_corrections_to_lead`` at all. A duplicate
                # resubmission replaying this stored result must still
                # converge the issue back to Fable and its one durable
                # correction -- never just hand back the recorded
                # outcome as if the return already happened.
                await self._reviews.reconcile_pending_returns(project_key)
            return outcome
        # Durably submitted, settlement incomplete: resume its settlement.
        outstanding = self.outstanding_wake(project_key)
        if outstanding is not None and outstanding[0].event_id == event_id:
            return await self.handle_turn(project_key)
        await self._reviews.resume_settlements(project_key)
        outcome = TurnOutcome(
            project_key, "no_outstanding_wake", event_id, issue_id,
            "the submitted verdict's wake is no longer outstanding; "
            "prior settlement was reconciled",
        )
        self._record_settled(event_id, outcome)
        return outcome

    async def _maybe_resolve_refused_park(
        self,
        existing: _Submission,
        *,
        project_key: str,
        issue_id: str,
        candidate_sha: str,
        reviewed_thread_id: str,
        reviewed_generation: int,
        verdict_json: str,
        failed_check: str | None,
    ) -> TurnOutcome | None:
        """INFRA-497: a Reviewer's verdict on a ``merge_refused`` park it
        was re-offered (:meth:`reoffer_refused_merge_park`).

        The park's verdict row is ``settled``, so this submission reaches
        :meth:`_resolve_duplicate` as a non-identical one. The new
        document is parsed against the review's repository/branch/sha;
        an ``approved`` one rebinds the park (:meth:`
        _reapprove_refused_park`), a ``corrections_required`` one reworks
        it to the Builder (:meth:`_rework_approved_unmerged` from the
        park). Every identity check lives in those transitions' own
        compare-and-sets; ``None`` (the caller's conflict refusal, zero
        writes) for every other shape.
        """

        review_id = f"review:{project_key}:{existing.event_id}"
        review_row = self._database.execute(
            "SELECT repository, branch FROM reviews WHERE review_id = ?",
            (review_id,),
        ).fetchone()
        if review_row is None:
            return None
        try:
            document = ReviewVerdict.from_wire(
                _original_label_verdict_json(verdict_json),
                expected=VerdictBinding(
                    repository=str(review_row["repository"]),
                    branch=str(review_row["branch"]),
                    reviewed_sha=candidate_sha,
                ),
            )
        except VerdictError:
            return None
        if document.verdict == "approved":
            return self._reapprove_refused_park(
                existing,
                review_id=review_id,
                project_key=project_key,
                issue_id=issue_id,
                candidate_sha=candidate_sha,
                reviewed_thread_id=reviewed_thread_id,
                reviewed_generation=reviewed_generation,
                verdict_json=document.verdict_json or verdict_json,
            )
        park = self._reviews.refused_park(project_key, review_id)
        if (
            document.verdict != "corrections_required"
            or not document.packets
            or park is None
        ):
            return None
        return await self._rework_approved_unmerged(
            review_id=review_id,
            project_key=project_key,
            issue_id=issue_id,
            event_id=existing.event_id,
            candidate_sha=candidate_sha,
            reviewed_thread_id=reviewed_thread_id,
            reviewed_generation=reviewed_generation,
            document=document,
            failed_check=failed_check,
            park=park,
        )

    def _reapprove_refused_park(
        self,
        existing: _Submission,
        *,
        review_id: str,
        project_key: str,
        issue_id: str,
        candidate_sha: str,
        reviewed_thread_id: str,
        reviewed_generation: int,
        verdict_json: str,
    ) -> TurnOutcome | None:
        """INFRA-497: one transaction moves the park's settlement onto the
        submitting binding (``ReviewService.rebind_refused_park_in``, which
        checks the park, its issue and candidate, and that the binding is
        the ready channel) and the verdict row onto the same binding and
        document, recording the outcome as its result -- so an identical
        replay is an ordinary duplicate returning the same outcome with
        nothing written. The review stays parked; the outcome names
        ``merge-settle --review``, which retries the merge.

        A concurrent identical re-approval that committed first leaves
        nothing to rebind: the verdict row, re-read inside this
        transaction, then IS this submission, and its stored outcome is
        returned. ``None`` (the caller's conflict refusal, zero writes)
        otherwise.
        """

        with self._database.transaction() as connection:
            park = self._reviews.rebind_refused_park_in(
                connection,
                project_key=project_key,
                review_id=review_id,
                issue_id=issue_id,
                candidate_sha=candidate_sha,
                thread_id=reviewed_thread_id,
                generation=reviewed_generation,
            )
            if park is None:
                won = connection.execute(
                    "SELECT result_json FROM submitted_verdicts "
                    "WHERE event_id = ? AND project_key = ? AND issue_id = ? "
                    "AND candidate_sha = ? AND state = 'settled' "
                    "AND reviewed_thread_id = ? AND reviewed_generation = ? "
                    "AND verdict_json = ?",
                    (
                        existing.event_id,
                        project_key,
                        issue_id,
                        candidate_sha,
                        reviewed_thread_id,
                        reviewed_generation,
                        verdict_json,
                    ),
                ).fetchone()
                if won is None or won["result_json"] is None:
                    return None
                return _outcome_from_json(str(won["result_json"]))
            outcome = TurnOutcome(
                project_key,
                "blocked",
                existing.event_id,
                issue_id,
                f"re-approved by {reviewed_thread_id} generation "
                f"{reviewed_generation}; the merge is still parked ({park}). "
                "Next: `"
                + _merge_settle_command(project_key, review_id)
                + "` retries the merge",
                review_id=review_id,
            )
            cursor = connection.execute(
                "UPDATE submitted_verdicts SET reviewed_thread_id = ?, "
                "reviewed_generation = ?, verdict_json = ?, result_json = ?, "
                "updated_at = ? WHERE event_id = ? AND project_key = ? "
                "AND issue_id = ? AND candidate_sha = ? AND state = 'settled' "
                "AND reviewed_thread_id = ? AND reviewed_generation = ?",
                (
                    reviewed_thread_id,
                    reviewed_generation,
                    verdict_json,
                    _outcome_to_json(outcome),
                    self._now().isoformat(),
                    existing.event_id,
                    project_key,
                    issue_id,
                    candidate_sha,
                    existing.reviewed_thread_id,
                    existing.reviewed_generation,
                ),
            )
            if cursor.rowcount != 1:
                raise SubmissionRejected(
                    "the parked verdict changed concurrently; submit again"
                )
        return outcome

    async def _maybe_rework_approved_unmerged(
        self,
        existing: _Submission,
        *,
        project_key: str,
        issue_id: str,
        event_id: str,
        candidate_sha: str,
        reviewed_thread_id: str,
        reviewed_generation: int,
        verdict_json: str,
        failed_check: str | None,
    ) -> TurnOutcome | None:
        """Route Sol's approved-unmerged rework, else ``None`` (not this).

        INFRA-249 Part B: the GATE that decides whether a non-identical
        resubmission for an already-``settled`` event is this one
        specific alternative transition rather than an ordinary
        conflict. Every check here is read-only and cheap; a ``None``
        return leaves ``_resolve_duplicate`` to raise its unchanged
        conflict refusal with zero durable writes:

        - identity (project/issue/candidate sha) must match the
          existing row exactly -- a genuinely different candidate is
          never routed here, whatever its own verdict says;
        - the EXISTING row must be durably ``'settled'`` with a stored
          terminal result -- a merely ``'submitted'`` (still in-flight,
          e.g. a crash between persisting the verdict and settling it)
          row is NEVER a rework candidate, whatever its own stored
          verdict says: it stays on the ordinary conflict path exactly
          as before this feature, with zero durable writes;
        - that stored terminal result's own ``kind`` must be
          ``'approved'`` or ``'deferred'`` -- the two, and only two,
          settlement outcomes that leave a review durably approved with
          no merge ever having happened (see ``ReviewService.
          merge_approved``); a ``'merged'``, ``'blocked_prior_failure'``,
          or any other terminal kind is not this case, so a genuinely
          merged or otherwise-terminal event stays an ordinary conflict
          too, never reaching :meth:`_rework_approved_unmerged` at all;
        - belt and braces, the EXISTING row's own stored verdict
          document must independently say ``'approved'`` too (an
          approved-vs-approved or corrections-vs-corrections conflict
          is untouched by this feature);
        - the review this event bound must still exist, so the new
          document can be parsed against its own repository/branch
          binding (candidate sha is the submission's own, already
          proven to match the outstanding wake identity upstream);
        - the NEW document must parse as a valid, bound
          ``corrections_required`` verdict with at least one packet
          (``parse_verdict`` itself enforces the packet-count rule) --
          anything that fails to parse, or parses as anything else,
          is not this case either.

        Only once ALL of that holds does this call cross into
        :meth:`_rework_approved_unmerged`, which re-proves the review
        and settlement are still exactly the unmerged approval this
        gate observed (a race between this read and that call's own
        reads/CAS raises and refuses with zero writes, same as every
        other refusal in that method).
        """

        if (
            existing.project_key != project_key
            or existing.issue_id != issue_id
            or existing.candidate_sha != candidate_sha
        ):
            return None
        if existing.state != "settled" or existing.result_json is None:
            return None
        try:
            existing_outcome = _outcome_from_json(existing.result_json)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            return None
        if existing_outcome.kind not in ("approved", "deferred"):
            return None
        try:
            existing_value = json.loads(
                _settlement_ready_verdict_json(existing.verdict_json)
            )
        except json.JSONDecodeError:
            return None
        if not isinstance(existing_value, dict):
            return None
        if existing_value.get("verdict") != "approved":
            return None
        review_id = f"review:{project_key}:{event_id}"
        review_row = self._database.execute(
            "SELECT repository, branch FROM reviews WHERE review_id = ?",
            (review_id,),
        ).fetchone()
        if review_row is None:
            return None
        if self._reviews.refused_park(project_key, review_id) is not None:
            # INFRA-497: a merge_refused park whose turn stored
            # ``deferred`` is :meth:`_maybe_resolve_refused_park`'s.
            return None
        binding = VerdictBinding(
            repository=str(review_row["repository"]),
            branch=str(review_row["branch"]),
            reviewed_sha=candidate_sha,
        )
        try:
            # ``verdict_json`` here may already carry INFRA-200's
            # ``label``/``reviewer_fix`` markers -- both duplicate-
            # resolution call sites in ``submit_review`` pass an
            # already-normalized document (best-effort for the raw
            # early-duplicate path, or the fully parsed
            # ``persisted_verdict_json`` for the race path), and
            # ``parse_verdict``'s own strict envelope-key check rejects
            # those two additive keys outright -- the identical reason
            # every other re-parse of a normalized document strips them
            # first (see ``_settlement_ready_verdict_json``).
            document = ReviewVerdict.from_wire(
                _original_label_verdict_json(verdict_json), expected=binding
            )
        except VerdictError:
            return None
        if document.verdict != "corrections_required" or not document.packets:
            return None
        return await self._rework_approved_unmerged(
            review_id=review_id,
            project_key=project_key,
            issue_id=issue_id,
            event_id=event_id,
            candidate_sha=candidate_sha,
            reviewed_thread_id=reviewed_thread_id,
            reviewed_generation=reviewed_generation,
            document=document,
            failed_check=failed_check,
        )

    async def _rework_approved_unmerged(
        self,
        *,
        review_id: str,
        project_key: str,
        issue_id: str,
        event_id: str,
        candidate_sha: str,
        reviewed_thread_id: str,
        reviewed_generation: int,
        document: ReviewVerdict,
        failed_check: str | None,
        park: RefusedPark | None = None,
    ) -> TurnOutcome:
        """Reopen one approved-but-unmerged candidate for a bounded rework.

        INFRA-497: with ``park`` the candidate is a ``merge_refused`` park
        instead (:meth:`_maybe_resolve_refused_park`): the review is
        ``blocked``, the settlement ``failed`` and the refused PUT's
        effect row ``pending``, and the transition is
        ``ReviewService.rework_refused_park_in``, which moves those back
        to the unmerged approval under their own compare-and-sets and
        then runs the same ``rework_approved_unmerged_in``. Every other
        check, the transaction and the post-commit steps are this path's.

        INFRA-249 Part B: every refusal predicate is proven here, from
        durable local reads and (only when a pull request was ever
        discoverable) one live GitHub read, BEFORE the single atomic
        transition below ever opens -- a refusal here leaves every
        durable table byte-identical, the total ``events`` count
        unchanged, and the original wake still ``settled`` exactly as
        it was found:

        1. the ``reviews`` row for ``review_id`` must still be
           ``'approved'`` with a NULL ``merge_sha``;
        2. no merge effect may exist anywhere: the settlement must
           still be the unclaimed, unmerged ``'recorded'`` row (not
           ``'merging'``/``'merged'``/``'settled'``, no owner token, no
           merge sha), the journaled merge-effect row for ``merge:
           {review_id}`` (when a journal is wired) must be entirely
           ABSENT -- even an unclaimed ``'pending'`` row proves a
           mutation attempt was at least initiated, and a live claim
           can still cross the GitHub boundary the instant after this
           read -- and GitHub itself must not already report the pull
           request merged;
        3. when the review bound a real pull request (``pr_number !=
           0``), its LIVE head must still be exactly ``candidate_sha``
           -- Fable pushing a new head before this rework lands is a
           drift refusal, not a rework of the wrong candidate.

        Only once all of that holds does the ONE atomic transition run:
        :meth:`ReviewService.rework_approved_unmerged_in` reopens the
        review (a CAS re-proving refusal 1, so a race loses cleanly),
        delivers the correction, revokes the settlement, and returns
        the worktree writer, all on this method's own connection; this
        method then settles the ``submitted_verdicts`` row in place and
        completes the wake, on that SAME connection, before the
        transaction commits. Post-commit effects — the outbox
        notification, the durable return-to-lead, and releasing the
        next queued candidate — run only after that commit, exactly
        like every other atomic settlement in this module.
        """

        review_row = self._database.execute(
            "SELECT state, merge_sha, repository, pr_number, stack_state, "
            "aggregate_pr_number FROM reviews WHERE review_id = ?",
            (review_id,),
        ).fetchone()
        if review_row is None:
            raise SubmissionRejected(
                f"review {review_id} does not exist; rework of an "
                "approved-but-unmerged candidate no longer applies"
            )
        review_state = str(review_row["state"])
        review_merge_sha = review_row["merge_sha"]
        expected_state = "approved" if park is None else "blocked"
        if review_state != expected_state or review_merge_sha is not None:
            detail = (
                f"merge_sha {review_merge_sha!r}"
                if review_merge_sha is not None
                else f"state {review_state!r}"
            )
            raise SubmissionRejected(
                f"the approved candidate's review is no longer an unmerged "
                f"approval ({detail}); rework of an approved-but-unmerged "
                "candidate no longer applies"
            )
        repository = str(review_row["repository"])
        pr_number = int(review_row["pr_number"])
        # INFRA-445 slice D: a STACK MEMBER's bound pull request is the
        # aggregate (``reviews.pr_number`` is the aggregate's number while
        # ``branch`` stays the member's own), so the aggregate's live head
        # is a combined head by design and never this candidate's sha.
        # For a member the own-head identity is the review's own
        # ``reviewed_sha`` -- already matched to ``candidate_sha`` by the
        # submission identity -- so the head compare below is skipped
        # and the merged check still runs against the aggregate.
        # A RECORDED member (``'stacked'``) is inside that combined head;
        # reopening its review here would leave the ledger naming an
        # unapproved member in the head, so it is refused and pointed at
        # the command that reworks it AND rebuilds the head.
        stack_member = (
            review_row["stack_state"] is not None
            and review_row["aggregate_pr_number"] is not None
            and int(review_row["aggregate_pr_number"]) == pr_number
        )
        if stack_member and review_row["stack_state"] == "stacked":
            raise SubmissionRejected(
                f"review {review_id} is a recorded member of aggregate pull "
                f"request #{pr_number}, whose combined head contains it; run "
                f"hermes aggregate-pr exclude --project {project_key} --pr "
                f"{pr_number} --candidate {candidate_sha} --expected-revision "
                "<revision>, which reworks it to its Builder and rebuilds the "
                "head without it (integration authority only; a founder-"
                "authority aggregate cannot drop a stacked member, because "
                "its head branch is a Builder's)"
            )
        settlement_row = self._database.execute(
            "SELECT state, owner_token, merge_sha FROM merge_settlements "
            "WHERE settlement_id = ?",
            (review_id,),
        ).fetchone()
        if settlement_row is None:
            raise SubmissionRejected(
                "no recorded settlement authorizes rework of this "
                "approved candidate"
            )
        settlement_state = str(settlement_row["state"])
        if (
            settlement_state in ("merging", "merged", "settled")
            # INFRA-497: a park's ``failed`` settlement keeps the token of
            # the claim that failed; ``reopen_failed_in`` clears it.
            or (park is None and settlement_row["owner_token"] is not None)
            or settlement_row["merge_sha"] is not None
        ):
            raise SubmissionRejected(
                f"merge effect already exists for {review_id}: the "
                f"settlement is {settlement_state!r}"
            )
        effect_state = self._reviews.merge_effect_state(review_id)
        if effect_state is not None and not (
            # INFRA-497: the refused PUT's released row, which
            # ``rework_refused_park_in`` re-proves and drops.
            park is not None and effect_state == "pending"
        ):
            # Any journaled row at all -- even an unclaimed 'pending' one
            # left by a released or reclaimable claim -- proves a merge
            # mutation was at least initiated for this review: a live
            # claim can cross ``mark_attempted`` (and then the GitHub
            # boundary) the instant after this read, so only the total
            # ABSENCE of any ``merge:{review_id}`` row is safe to rework.
            raise SubmissionRejected(
                f"merge effect already exists for {review_id}: the "
                f"journaled merge effect is {effect_state!r}"
            )
        if pr_number != 0:
            try:
                pull = self._github.get_pull_request(repository, pr_number)
            except GitHubError as error:
                raise SubmissionRejected(
                    f"pull-request read failed: {error}"
                ) from error
            if pull.merged or pull.merge_commit_sha is not None:
                raise SubmissionRejected(
                    f"merge effect already exists for {review_id}: the "
                    "pull request is already merged"
                )
            if not stack_member and pull.head_sha != candidate_sha:
                raise SubmissionRejected(
                    f"pull request head moved to {pull.head_sha!r}; the "
                    "approved candidate is no longer the PR head"
                )
        document = document.with_pr_number(pr_number)
        verdict_json = document.verdict_json
        try:
            with self._database.transaction() as connection:
                # Reviewer correction 7c07cccc packet 2: the ready
                # reviewer-channel binding and the exact settled prior
                # submission are re-proven HERE, on this connection,
                # before the first write -- the same in-transaction
                # predicate ``_persist_submission`` uses. A channel
                # replaced, re-generated, or no longer ready during the
                # live PR read above (or any other await) refuses with
                # nothing written: the exception leaves this ``with``
                # block before any statement below runs.
                self._require_current_rework_identity_in(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    event_id=event_id,
                    candidate_sha=candidate_sha,
                    reviewed_thread_id=reviewed_thread_id,
                    reviewed_generation=reviewed_generation,
                )
                if park is None:
                    record, correction = self._reviews.rework_approved_unmerged_in(
                        connection,
                        review_id,
                        issue_id,
                        document,
                        failed_check=failed_check,
                    )
                else:
                    record, correction = self._reviews.rework_refused_park_in(
                        connection,
                        review_id,
                        issue_id,
                        document,
                        project_key=project_key,
                        failed_check=failed_check,
                    )
                outcome = TurnOutcome(
                    project_key,
                    record.state,
                    event_id,
                    issue_id,
                    "correction packets returned to lead after an approved "
                    "candidate failed checks"
                    if park is None
                    else "correction packets returned to lead for a "
                    f"merge_refused park ({park.reason})",
                    review_id=record.review_id,
                    merge_sha=record.merge_sha,
                )
                self._record_rework_settled_in(
                    connection,
                    event_id,
                    outcome,
                    reviewed_thread_id=reviewed_thread_id,
                    reviewed_generation=reviewed_generation,
                    verdict_json=verdict_json,
                    candidate_sha=candidate_sha,
                )
                self._complete_wake_in(connection, project_key, event_id)
        except ReworkSettlementBlocked:
            raise
        except (ValueError, SettlementConflict) as error:
            # A precondition re-proven INSIDE the transaction (the review
            # CAS, the merge-effect journal's absence, the settlement
            # revoke CAS) lost a race with the read above: the whole
            # transaction rolled back and nothing was written.
            raise SubmissionRejected(f"rework refused: {error}") from error
        if correction is not None:
            self._lead.notify(correction)
        await self._reviews.return_corrections_to_lead(record)
        await self.release_next_candidate(project_key)
        return outcome

    def _require_current_rework_identity_in(
        self,
        connection: Any,
        *,
        project_key: str,
        issue_id: str,
        event_id: str,
        candidate_sha: str,
        reviewed_thread_id: str,
        reviewed_generation: int,
    ) -> None:
        """Refuse, before any write, unless the submitting reviewer binding
        is STILL the project's ready channel and the prior submission is
        still the exact settled candidate (reviewer correction 7c07cccc
        packet 2). Runs on the caller's open transaction connection."""

        channel = connection.execute(
            "SELECT 1 FROM reviewer_channels WHERE project_key = ? "
            "AND thread_id = ? AND generation = ? AND state = 'ready'",
            (project_key, reviewed_thread_id, reviewed_generation),
        ).fetchone()
        if channel is None:
            raise SubmissionRejected(
                "submission no longer matches the ready reviewer-channel "
                "binding (thread or generation); rework refused with no "
                "durable effect"
            )
        prior = connection.execute(
            "SELECT 1 FROM submitted_verdicts WHERE event_id = ? "
            "AND project_key = ? AND issue_id = ? AND candidate_sha = ? "
            "AND state = 'settled'",
            (event_id, project_key, issue_id, candidate_sha),
        ).fetchone()
        if prior is None:
            raise SubmissionRejected(
                "the prior settled submission for this wake event no longer "
                "names this exact project, issue, and candidate; rework "
                "refused with no durable effect"
            )

    def _record_rework_settled_in(
        self,
        connection: Any,
        event_id: str,
        outcome: TurnOutcome,
        *,
        reviewed_thread_id: str,
        reviewed_generation: int,
        verdict_json: str,
        candidate_sha: str,
    ) -> None:
        """Settle an ALREADY-``settled`` row in place, on the caller's txn.

        INFRA-249 Part B: unlike :meth:`_record_settled_in` (which CASes
        a ``'submitted'`` row to ``'settled'`` for an ordinary first
        settlement), the approved-unmerged rework's ``submitted_verdicts``
        row is already ``'settled'`` from its prior approval -- this
        UPDATEs it IN PLACE with the new corrections verdict, the new
        reviewer binding, and the new terminal result, requiring the row
        to still be exactly ``'settled'`` (a race that moved it away
        refuses with zero further writes, rolling back everything else
        this transaction already wrote).
        """

        cursor = connection.execute(
            "UPDATE submitted_verdicts SET verdict_json = ?, "
            "reviewed_thread_id = ?, reviewed_generation = ?, "
            "result_json = ?, updated_at = ? "
            "WHERE event_id = ? AND project_key = ? AND issue_id = ? "
            "AND candidate_sha = ? AND state = 'settled' "
            "AND EXISTS (SELECT 1 FROM reviewer_channels "
            "WHERE project_key = ? AND thread_id = ? "
            "AND generation = ? AND state = 'ready')",
            (
                verdict_json,
                reviewed_thread_id,
                reviewed_generation,
                _outcome_to_json(outcome),
                self._now().isoformat(),
                event_id,
                outcome.project_key,
                str(outcome.issue_id),
                candidate_sha,
                outcome.project_key,
                reviewed_thread_id,
                reviewed_generation,
            ),
        )
        if cursor.rowcount != 1:
            raise SubmissionRejected(
                f"submitted verdict {event_id} could not be settled for "
                "rework: the exact settled candidate identity or the ready "
                "reviewer-channel binding is no longer current"
            )

    def _complete_wake_in(
        self, connection: Any, project_key: str, event_id: str
    ) -> None:
        """Mark the wake terminal, on the caller's txn (a no-op if already).

        INFRA-249 Part B: the approved-unmerged rework's wake already
        completed once (the prior approval's own settlement); this is a
        harmless replay of the identical terminal write for any state
        the ordinary settlement paths leave a live wake in.
        """

        connection.execute(
            "UPDATE wake_deliveries SET state = 'completed', updated_at = ? "
            "WHERE project_key = ? AND event_id = ? "
            "AND state IN ('admitted', 'delivered', 'deferred')",
            (self._now().isoformat(), project_key, event_id),
        )

    def _read_submission(self, event_id: str) -> _Submission | None:
        row = self._database.execute(
            "SELECT event_id, project_key, issue_id, candidate_sha, "
            "reviewed_thread_id, reviewed_generation, verdict_json, state, "
            "result_json FROM submitted_verdicts WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        return None if row is None else _row_to_submission(row)

    def _pending_submission(
        self, project_key: str, event_id: str
    ) -> _Submission | None:
        row = self._database.execute(
            "SELECT event_id, project_key, issue_id, candidate_sha, "
            "reviewed_thread_id, reviewed_generation, verdict_json, state, "
            "result_json FROM submitted_verdicts "
            "WHERE event_id = ? AND project_key = ? AND state = 'submitted'",
            (event_id, project_key),
        ).fetchone()
        return None if row is None else _row_to_submission(row)

    def _persist_submission(
        self,
        *,
        event_id: str,
        project_key: str,
        issue_id: str,
        candidate_sha: str,
        reviewed_thread_id: str,
        reviewed_generation: int,
        verdict_json: str,
    ) -> _Submission | None:
        now = self._now().isoformat()
        try:
            with self._database.transaction() as connection:
                # INFRA-331: fence a verdict for a retired project on the
                # same decommission authority ``project_is_decommissioned``
                # -- checked inside this same transaction, immediately
                # before the write, so this either sees the decommission's
                # committed receipt (and refuses) or commits first (and
                # ``remaining_work_blockers`` then sees this row and
                # refuses the decommission).
                if project_is_decommissioned(connection, project_key):
                    return None
                cursor = connection.execute(
                    "INSERT INTO submitted_verdicts(event_id, project_key, "
                    "issue_id, candidate_sha, reviewed_thread_id, "
                    "reviewed_generation, verdict_json, state, created_at, "
                    "updated_at) "
                    "SELECT ?, ?, ?, ?, ?, ?, ?, 'submitted', ?, ? "
                    "WHERE EXISTS (SELECT 1 FROM reviewer_channels "
                    "WHERE project_key = ? AND thread_id = ? "
                    "AND generation = ? AND state = 'ready') "
                    "AND NOT EXISTS (SELECT 1 FROM wake_deliveries "
                    "WHERE project_key = ? AND event_id = ? AND state = 'review_held')",
                    (
                        event_id,
                        project_key,
                        issue_id,
                        candidate_sha,
                        reviewed_thread_id,
                        reviewed_generation,
                        verdict_json,
                        now,
                        now,
                        project_key,
                        reviewed_thread_id,
                        reviewed_generation,
                        project_key,
                        event_id,
                    ),
                )
        except sqlite3.IntegrityError:
            return None
        if cursor.rowcount != 1:
            # Sol correction 743338e2: persistence is bound to the channel —
            # a replacement that lands before this transaction leaves
            # nothing persisted, so no stale identity can ever settle.
            return None
        return _Submission(
            event_id=event_id,
            project_key=project_key,
            issue_id=issue_id,
            candidate_sha=candidate_sha,
            reviewed_thread_id=reviewed_thread_id,
            reviewed_generation=reviewed_generation,
            verdict_json=verdict_json,
            state="submitted",
            result_json=None,
        )

    def _supersede_submission(
        self,
        existing: _Submission,
        *,
        reviewed_thread_id: str,
        reviewed_generation: int,
        verdict_json: str,
    ) -> _Submission | None:
        """Re-bind the event's stale ``submitted`` row to the new identity.

        Sol correction 743338e2: the event_id primary key allows exactly
        one row per event, so a fresh submission from the replacement
        binding supersedes the stale one with an UPDATE-if-stale CAS —
        conditioned on the exact stale identity still being present, the
        row still being ``submitted``, and the reviewer channel still
        holding the new binding — all inside one transaction. Exactly-once
        holds: the row never duplicates, and only the identity that
        matches the ready channel at settlement can settle.
        """

        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE submitted_verdicts SET reviewed_thread_id = ?, "
                "reviewed_generation = ?, verdict_json = ?, updated_at = ? "
                "WHERE event_id = ? AND state = 'submitted' "
                "AND reviewed_thread_id = ? AND reviewed_generation = ? "
                "AND EXISTS (SELECT 1 FROM reviewer_channels "
                "WHERE project_key = ? AND thread_id = ? "
                "AND generation = ? AND state = 'ready')",
                (
                    reviewed_thread_id,
                    reviewed_generation,
                    verdict_json,
                    self._now().isoformat(),
                    existing.event_id,
                    existing.reviewed_thread_id,
                    existing.reviewed_generation,
                    existing.project_key,
                    reviewed_thread_id,
                    reviewed_generation,
                ),
            )
        if cursor.rowcount != 1:
            return None
        return _Submission(
            event_id=existing.event_id,
            project_key=existing.project_key,
            issue_id=existing.issue_id,
            candidate_sha=existing.candidate_sha,
            reviewed_thread_id=reviewed_thread_id,
            reviewed_generation=reviewed_generation,
            verdict_json=verdict_json,
            state="submitted",
            result_json=None,
        )

    @staticmethod
    def _is_settling_outcome(outcome: TurnOutcome) -> bool:
        """``False`` for the refusals that must not consume the candidate.

        ``stale_submission``: the row stays 'submitted' so only a fresh
        submission from the new binding can settle it. ``admission_race``
        (INFRA-217, Sol correction 43152bf8): a settlement-time admission
        rejection of a prevalidated candidate is a race, not a terminal
        verdict -- recording it would settle (terminally) a row that must
        stay retryable for the same wake, so the ``submitted_verdicts``
        row is left exactly as ``_settle_wake`` left it ('submitted', no
        result_json). ``coordinator_action_pending`` (INFRA-339 packet
        1, Sol correction 03f54358): a durable coordinator-action
        dependency is not a verdict either -- recording it terminally
        would release the exact-dependency hold with a poisoned write
        instead of the decision's own resolution, so this row too stays
        'submitted' and retryable. ``MERGE_WINDOW_WAITING``: an approved
        candidate waiting for the merge window owes a merge; settling the
        row would leave nothing for the periodic re-drive to select.

        ``stale_settlement`` is the same judgement one layer down. It is
        ``stale_submission``'s twin: the reviewer binding that approved
        this candidate is no longer the live ready channel, discovered
        by ``merge_approved``'s settlement-claim fence rather than by
        ``_settle_wake``'s own binding read, because the rotation landed
        while this settlement was already past it. Nothing external
        happened (the fence is pre-mutation and the settlement releases
        back to ``recorded``), and the supported escape -- the new
        seat's ``submit-review`` superseding the stale row -- needs that
        row still 'submitted'. Recording it terminally would instead
        strand the candidate: verdict settled, wake completed, pull
        request unmerged, and a re-review packet the new seat can no
        longer discharge.
        """

        return outcome.kind not in (
            "stale_submission",
            "stale_settlement",
            "admission_race",
            "coordinator_action_pending",
            MERGE_WINDOW_WAITING,
        )

    def _record_settled_in(
        self, connection: Any, event_id: str, outcome: TurnOutcome
    ) -> bool:
        """Terminally record one outcome onto its ``submitted`` row.

        INFRA-222 reopen (Sol correction): the durable write half of
        ``_record_settled``, factored out so the REWORK_REQUIRED atomic
        settlement can run this on ITS OWN connection, committing
        together with the review, correction, lease, and wake writes
        instead of in a separate transaction. Assumes the caller already
        knows ``outcome`` is settling (see :meth:`_is_settling_outcome`);
        called only for such outcomes.

        Returns ``True`` iff this call is the one that settled the row --
        the UPDATE is a compare-and-set on ``state = 'submitted'``, so a
        row already settled (by an earlier call, or concurrently)
        answers ``False`` and nothing is written twice.
        """

        cursor = connection.execute(
            "UPDATE submitted_verdicts SET state = 'settled', "
            "result_json = ?, updated_at = ? "
            "WHERE event_id = ? AND state = 'submitted'",
            (
                _outcome_to_json(outcome),
                self._now().isoformat(),
                event_id,
            ),
        )
        return cursor.rowcount == 1

    def _record_settled(self, event_id: str, outcome: TurnOutcome) -> bool:
        """Terminally record one outcome onto its ``submitted`` row.

        Returns ``True`` iff this call is the one that settled the row;
        see :meth:`_is_settling_outcome` and :meth:`_record_settled_in`
        for the CAS semantics. INFRA-223 uses that return to journal its
        reconciliation exactly once.
        """

        if not self._is_settling_outcome(outcome):
            return False
        with self._database.transaction() as connection:
            return self._record_settled_in(connection, event_id, outcome)

    def _close_bound_failure(
        self, project_key: str, manifest: CandidateManifest
    ) -> None:
        if canonical_wake_status(manifest.status) != REWORK_READY:
            return
        packet = self._window.stored_failure(project_key)
        if packet is None:
            return
        correction_id = self._lead.authorized_rework(project_key, manifest, packet)
        if correction_id is None:
            return
        self._window.close_failure_for_rework(
            project_key,
            failed_candidate_sha=packet.reviewed_sha,
            rework=manifest,
            correction_id=correction_id,
        )


def _row_to_submission(row: sqlite3.Row) -> _Submission:
    result_json = row["result_json"]
    return _Submission(
        event_id=str(row["event_id"]),
        project_key=str(row["project_key"]),
        issue_id=str(row["issue_id"]),
        candidate_sha=str(row["candidate_sha"]),
        reviewed_thread_id=str(row["reviewed_thread_id"]),
        reviewed_generation=int(row["reviewed_generation"]),
        verdict_json=str(row["verdict_json"]),
        state=str(row["state"]),
        result_json=None if result_json is None else str(result_json),
    )


def _park_notice(project_key: str, park: RefusedPark) -> str:
    """INFRA-497: the re-offer packet's notice for a ``merge_refused``
    park: that GitHub refused the merge, why, and what clears it. Part of
    the body, so of the dispatch key -- stable for one park."""

    return (
        "Re-review: GitHub refused the merge of this candidate after the "
        "Reviewer that approved it was replaced, so the review is parked "
        f"({park.reason}). Re-review it and submit-review at your own "
        "generation: approved rebinds the park to you, then `"
        + _merge_settle_command(project_key, park.review_id)
        + "` retries the merge once the cause is fixed; corrections_required "
        "returns it to the Builder."
    )


def _park_submit_command(
    project_key: str, park: RefusedPark, thread_id: str, generation: int
) -> str:
    """INFRA-497: the clearing command for a park no packet can offer:
    the current Reviewer's own ``submit-review``, then ``merge-settle``."""

    submit = command_names.render(
        "submit-review", "--project", project_key, "--issue", park.issue_id,
        "--event", park.event_id, "--candidate-sha", park.candidate_sha,
        "--thread", thread_id, "--generation", str(generation),
        "--verdict", "<verdict.json>",
    )  # fmt: skip
    return (
        f"the current Reviewer re-reviews the candidate and runs `{submit}` "
        "(approved rebinds the park; corrections_required returns it to the "
        "Builder); after an approval, `"
        + _merge_settle_command(project_key, park.review_id)
        + "` retries the merge"
    )


def _row_to_event(row: sqlite3.Row) -> WakeEvent:
    return WakeEvent(
        status=str(row["status"]),
        issue_id=str(row["issue_id"]),
        candidate_sha=str(row["candidate_sha"]),
        base_sha=str(row["base_sha"]),
        manifest_path=str(row["manifest_path"]),
        event_id=str(row["event_id"]),
        manifest_digest=str(row["manifest_digest"]),
    )


def resubmitted_since_sql(alias: str) -> str:
    """INFRA-584: the ONE SQL predicate for "the same issue registered a
    LATER wake than the ``wake_deliveries`` row aliased ``alias``" (a
    resubmission carries its own new ``event_id``) -- read by
    :meth:`MergerTurnService._resubmitted_since` and the read-only
    ``review-context`` alike. Later is ``created_at``, then ``rowid``."""

    return (
        "EXISTS (SELECT 1 FROM wake_deliveries AS later "
        f"WHERE later.project_key = {alias}.project_key "
        f"AND later.issue_id = {alias}.issue_id "
        f"AND later.event_id != {alias}.event_id "
        f"AND (later.created_at > {alias}.created_at "
        f"OR (later.created_at = {alias}.created_at "
        f"AND later.rowid > {alias}.rowid)))"
    )


def pending_wakes_in_release_order(
    database: Database, project_key: str
) -> list[WakeEvent]:
    """INFRA-584: every ``pending`` wake of ``project_key``, in the ONE
    release order -- ``transport_state.pending_wake_ids_in_release_order``:
    latched identity-ambiguous wakes first, then priority, then age, the
    exact sequence ``next_pending_wake_id`` hands out -- read by the
    advance-review offer walk and the read-only ``review-context`` alike.
    A row whose shape fails :class:`WakeEvent`'s strict grammar
    (``ValueError``) is skipped, never raised: it can be neither offered
    nor an offer's identity, and one malformed row must not fail a pass
    or the read. Pure read."""

    order = pending_wake_ids_in_release_order(database, project_key)
    rows = {
        str(row["event_id"]): row
        for row in database.execute(
            "SELECT status, issue_id, candidate_sha, base_sha, manifest_path, "
            "event_id, manifest_digest FROM wake_deliveries "
            "WHERE project_key = ? AND state = 'pending'",
            (project_key,),
        ).fetchall()
    }
    events: list[WakeEvent] = []
    for event_id in order:
        row = rows.get(event_id)
        if row is None:
            continue
        try:
            events.append(_row_to_event(row))
        except ValueError:
            continue
    return events
