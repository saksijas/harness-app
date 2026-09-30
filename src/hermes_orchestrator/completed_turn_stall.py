"""INFRA-317: move one exact admitted, completed, verdictless delivered
wake to ``stalled`` from transcript proof, then run ONE explicitly
authorized strict continuation through the ordinary retry.

After INFRA-316 binds an already-executed Desktop turn to a pending wake,
the wake is correctly ``delivered`` -- but the exact Sol turn had ended
BEFORE that transition, so no provider completion notification can ever
arrive to stall it: ``merger-turn`` truthfully reports
``awaiting_submission`` forever, and the existing ``retry`` path accepts
only ``stalled``. Direct verdict synthesis, UI or task injection, a
duplicate Candidate input, and raw state mutation are all forbidden.

:class:`CompletedTurnStalls` is the single, narrow, owner-scoped
transition for exactly that shape. Given the EXACT identity an operator
asserts -- candidate, issue, the Sol-owned worktree lease, Reviewer
thread and generation, the row's dispatch key and input digest, and the
provider turn and user item the admission proof names -- it:

1. re-proves every identity field against the durable row
   (``delivered``, carrying that receipt and a canonically valid
   ``turn_item`` proof for exactly that turn/item bound on every
   identity, receipt and time field), the lease -- live, Sol-owned by
   exactly that Reviewer task and generation (``writer_role``,
   ``writer_ref``) with its ``writer_generation`` captured -- the ready
   channel, and the registered immutable manifest (its CONTENT
   DIGEST -- INFRA-411), and requires no submitted verdict, Review or
   merge settlement for the wake -- zero writes, refusing on any drift
   (Sol a22a76f5 / 44fdc2ba C01, C02, C06);
2. reads the exact preserved task through the MANAGED Desktop-owner
   adapter (:meth:`OwnerTurnStarter.thread_transcript`): the transcript
   must be complete at its newer edge, the named turn must be present
   on this thread with status ``completed`` and a start at or after the
   receipt, its named ``userMessage`` item must carry the COMPLETE
   rendered input, the task must be idle right now (runtime status
   ``idle`` and no turn in progress), the queue listing must be
   EXPLICITLY readable (a missing or null listing is uncertainty, never
   an empty queue), and no queued request or non-ended turn may carry
   the immutable Candidate/event identity under ANY wrapper or contract
   prefix (C07);
3. in one immediate compare-and-set transaction -- re-running every
   predicate above against the row, lease, channel, manifest and
   verdict tables as they are NOW, and requiring the receipt time, the
   proof bytes, the lease epoch and the immutable payload it bound --
   moves only that exact wake ``delivered -> stalled``, RETIRES the
   consumed receipt and proof from the row (they are preserved in the
   durable marker), and appends the ordinary auditable
   ``merger.turn_stalled`` event plus the ``wake.completed_turn_stalled``
   marker naming the identity, the lease and a fresh ``continuation_id``
   -- the durable exact-attempt custody that authorizes exactly one
   strict continuation for this wake (44fdc2ba C04);
4. records ``wake.completed_turn_retry_attempted`` for that continuation,
   runs the existing strict retry (:meth:`MergerTurnService.
   retry_stalled_wake`) once -- the ordinary delivery then mints a NEW
   receipt and proves a NEW provider turn (the consumed turn is never
   reconciled again) -- and records the result durably as
   ``wake.completed_turn_retried``.

Replay distinguishes three durable states (C05): a completed recorded
result is returned again with zero writes (success only when the
continuation was actually proven delivered); an attempted continuation
with no recorded result is reconciled from the exact durable row -- the
owed retry runs only while the row is still ``stalled``, a row already
``delivered`` under a NEW receipt and proof records that result without a
second continuation, and anything else refuses ``RETRY_UNRESOLVED`` rather
than guessing; a stall with no attempt runs the owed retry only while the
row is still ``stalled``. Partial or ambiguous evidence, and any race,
refuse before effects. Nothing here creates or replaces a Candidate, wake,
task, generation, lease, Review or input identity.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator.codex_desktop_ipc import ThreadTranscript
from hermes_orchestrator.codex_merger import (
    CONSUMED_TURN_MARKER_EVENT,
    MERGER_CONTRACT_VERSION,
    AdmissionProof,
    CodexMerger,
    admission_proof_defect,
    parse_admission_moment,
    wake_dispatch_key,
    wake_input_digest,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.manifests import (
    ManifestError,
    WakeEvent,
    read_manifest_snapshot,
)
from hermes_orchestrator.writer_roles import (
    REVIEWER_WRITER,
    canonical_writer_role,
)

#: The durable stall marker: names the identity, the lease, the consumed
#: receipt/proof and the ``continuation_id`` that authorizes exactly one
#: strict continuation (also read by ``CodexMerger.consumed_turn_ids``).
STALL_MARKER_EVENT = CONSUMED_TURN_MARKER_EVENT
#: Written immediately BEFORE the strict retry is invoked for a
#: continuation: an attempt with no later result is unresolved custody.
ATTEMPT_MARKER_EVENT = "wake.completed_turn_retry_attempted"
#: The recorded result of one continuation's strict retry.
RETRY_MARKER_EVENT = "wake.completed_turn_retried"

_ENDED_TURN_STATUSES = frozenset({"completed", "failed", "interrupted"})
#: The eight columns generation 9 writes for a proven delivery; the stall
#: retires all of them so the continuation mints its own.
_RECEIPT_FIELDS: tuple[str, ...] = (
    "dispatch_key",
    "dispatch_thread_id",
    "dispatch_generation",
    "dispatched_at",
    "input_digest",
    "admission_kind",
    "admission_proof_json",
    "admitted_at",
)


class StallRefused(RuntimeError):
    """One predicate failed; no write was made. Reason codes: ``NOT_DELIVERED``,
    ``IDENTITY_MISMATCH``, ``RECEIPT_MISMATCH``, ``PROOF_MISMATCH``,
    ``VERDICT_EXISTS``, ``LEASE_MISMATCH``, ``REVIEWER_MISMATCH``,
    ``DIGEST_MISMATCH``, ``PAYLOAD_MISMATCH:<field>``, ``NO_OWNER_ADAPTER``,
    ``SCAN_UNCERTAIN``, ``TURN_NOT_FOUND``, ``TURN_MISMATCH``,
    ``TURN_NOT_COMPLETED``, ``PRE_RECEIPT``, ``ITEM_NOT_FOUND``,
    ``ITEM_AMBIGUOUS``, ``INPUT_MISMATCH``, ``TASK_ACTIVE``,
    ``INPUT_CONFLICT``, ``CAS_DRIFT``, ``STALE_AUTHORITY`` (the lease no
    longer carries the exact Sol authority and epoch an owed continuation
    was authorized under) and ``RETRY_UNRESOLVED`` (an attempted
    continuation whose outcome the durable row cannot settle)."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class StallExpectation:
    candidate_sha: str
    issue_id: str
    lease_id: str
    thread_id: str
    generation: int
    dispatch_key: str
    input_digest: str
    turn_id: str
    item_id: str

    @property
    def writer_ref(self) -> str:
        return f"{self.thread_id}:{self.generation}"


@dataclass(frozen=True, slots=True)
class StallOutcome:
    """``kind`` is ``"stalled_and_retried"`` (this call moved the wake to
    ``stalled`` and ran the strict continuation once),
    ``"retry_completed"`` (this call ran the continuation an earlier call
    had stalled for but never attempted or never recorded), or
    ``"already_stalled"`` (a recorded result is returned again with zero
    writes). ``retried``/``delivered``/``retry_reason`` mirror
    :class:`merger_turns.RetryResult`; ``delivered`` is the ONLY success
    signal -- a proven new continuation -- and every blocked, unproven,
    pending or unrecorded outcome is non-success."""

    kind: str
    event_id: str
    turn_id: str
    item_id: str
    retried: bool
    delivered: bool
    retry_reason: str
    continuation_id: str


@dataclass(frozen=True, slots=True)
class _Bound:
    rendered: str
    updated_at: str
    dispatched_at: str
    admitted_at: str
    proof_json: str
    writer_generation: int
    manifest_path: str
    manifest_digest: str
    status: str
    base_sha: str
    branch: str


@dataclass(frozen=True, slots=True)
class _Owed:
    """A stall whose strict continuation is still owed; ``marker`` is the
    durable stall record whose authority is re-proven before custody."""

    marker: dict[str, Any]


RetryCallable = Callable[..., Awaitable[Any]]


def _default_now() -> datetime:
    return datetime.now(UTC)


class CompletedTurnStalls:
    """Stall one exact completed, verdictless delivered wake, then run one
    authorized strict continuation."""

    def __init__(
        self,
        database: Database,
        events: EventStore,
        *,
        merger: CodexMerger,
        owner: Any,
        retry: RetryCallable,
        manifest_root: Path,
        now: Callable[[], datetime] | None = None,
        ids: Callable[[], str] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._merger = merger
        self._owner = owner
        self._retry = retry
        self._manifest_root = manifest_root
        self._now = now or _default_now
        self._ids = ids or (lambda: uuid.uuid4().hex)

    async def release(
        self,
        *,
        project_key: str,
        event_id: str,
        expected: StallExpectation,
    ) -> StallOutcome:
        """Run the transition described in the module docstring."""

        prior = self._prior_result(project_key, event_id, expected)
        if isinstance(prior, StallOutcome):
            return prior
        if isinstance(prior, _Owed):
            return await self._retry_and_record(
                project_key, event_id, expected, prior.marker, kind="retry_completed"
            )
        bound = self._bind(project_key, event_id, expected)

        reader = getattr(self._owner, "thread_transcript", None)
        if not callable(reader):
            raise StallRefused(
                "NO_OWNER_ADAPTER",
                "no managed Desktop-owner adapter with a transcript surface is wired",
            )
        try:
            transcript = await reader(expected.thread_id)
        except Exception as error:
            raise StallRefused(
                "SCAN_UNCERTAIN", f"the owner transcript read failed: {error}"
            ) from error
        turn_started_at = self._prove(event_id, expected, bound, transcript)

        continuation_id = self._ids()
        self._stall(
            project_key, event_id, expected, bound, turn_started_at, continuation_id
        )
        stalled = self._marker(project_key, event_id, STALL_MARKER_EVENT)
        assert stalled is not None and stalled.get("continuation_id") == continuation_id
        return await self._retry_and_record(
            project_key, event_id, expected, stalled, kind="stalled_and_retried"
        )

    # -- the strict continuation --------------------------------------

    async def _retry_and_record(
        self,
        project_key: str,
        event_id: str,
        expected: StallExpectation,
        stalled: dict[str, Any],
        *,
        kind: str,
    ) -> StallOutcome:
        continuation_id = str(stalled["continuation_id"])
        self._claim_attempt(project_key, event_id, expected, stalled)

        def guard(connection: Any) -> None:
            # Re-proven INSIDE the transaction that consumes stalled custody
            # (Sol e240d5d0 C01/C02): the attempt marker is audit, never
            # the state claim.
            self._guard_owed(connection, project_key, event_id, expected, stalled)

        result = await self._retry(project_key, event_id, guard=guard)
        retried = bool(getattr(result, "retried", False))
        delivered = bool(getattr(result, "delivered", False))
        reason = getattr(result, "reason", None)
        if not isinstance(reason, str) or not reason:
            reason = "delivered" if delivered else "queued"
        if not retried and reason == "not_stalled":
            # Another caller's continuation took the row first (Sol 8a318b17
            # C05): never record this loser's stale failure -- reconcile
            # against the winner's exact outcome instead.
            return self._reconcile_loser(project_key, event_id, expected, stalled)
        if not retried:
            # The retry never consumed the row (blocked owner endpoint, no
            # delivery adapter): the wake is still stalled and another
            # authorized caller can still complete, so this caller seals no
            # terminal result (Sol e240d5d0 C05); the continuation stays owed.
            return StallOutcome(
                kind=kind,
                event_id=event_id,
                turn_id=expected.turn_id,
                item_id=expected.item_id,
                retried=False,
                delivered=False,
                retry_reason=reason,
                continuation_id=continuation_id,
            )
        recorded = self._record_result(
            project_key,
            event_id,
            expected,
            continuation_id,
            retried=retried,
            delivered=delivered,
            reason=reason,
        )
        return StallOutcome(
            kind=kind,
            event_id=event_id,
            turn_id=expected.turn_id,
            item_id=expected.item_id,
            retried=bool(recorded.get("retried", False)),
            delivered=bool(recorded.get("delivered", False)),
            retry_reason=str(recorded.get("retry_reason", reason)),
            continuation_id=continuation_id,
        )

    def _claim_attempt(
        self,
        project_key: str,
        event_id: str,
        expected: StallExpectation,
        stalled: dict[str, Any],
    ) -> None:
        """Take exact continuation custody: inside ONE transaction re-prove,
        with zero writes, that the recorded lease authority and epoch, the
        immutable manifest/payload binding and the wake's custody are still
        exactly what the stall committed (Sol 8a318b17 C01, C02), then append
        the attempt marker. Stale authority or drift refuses before any
        attempt, requeue or start effect."""

        continuation_id = str(stalled["continuation_id"])
        with self._database.transaction() as connection:
            self._guard_owed(connection, project_key, event_id, expected, stalled)
            self._events.append(
                connection,
                EventInput(
                    event_type=ATTEMPT_MARKER_EVENT,
                    aggregate_type="wake_delivery",
                    aggregate_id=f"wake:{project_key}:{event_id}",
                    correlation_id=event_id,
                    actor="completed_turn_stalls",
                    payload={
                        "project_key": project_key,
                        "event_id": event_id,
                        "continuation_id": continuation_id,
                        "turn_id": expected.turn_id,
                        "item_id": expected.item_id,
                        "attempted_at": self._now().isoformat(),
                    },
                ),
            )

    def _guard_owed(
        self,
        connection: Any,
        project_key: str,
        event_id: str,
        expected: StallExpectation,
        stalled: dict[str, Any],
    ) -> None:
        row = connection.execute(
            "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
            (project_key, event_id),
        ).fetchone()
        if (
            row is None
            or str(row["state"]) != "stalled"
            or row["claim_token"] is not None
            or str(row["candidate_sha"]) != expected.candidate_sha
            or str(row["issue_id"]) != expected.issue_id
            or row["thread_id"] != expected.thread_id
            or row["generation"] != expected.generation
            or any(row[field] is not None for field in _RECEIPT_FIELDS)
        ):
            raise StallRefused(
                "CAS_DRIFT",
                "the stalled wake row is no longer the exact row this "
                "continuation was authorized for",
            )
        if (
            str(row["manifest_path"]) != stalled["manifest_path"]
            or str(row["manifest_digest"]) != stalled["manifest_digest"]
            # INFRA-411: the stored stat columns are advisory, never
            # compared; the content digest is the identity.
            or str(row["status"]) != stalled["status"]
            or str(row["base_sha"]) != stalled["base_sha"]
            or str(row["branch"]) != stalled["branch"]
        ):
            raise StallRefused(
                "CAS_DRIFT",
                "the registered manifest or immutable payload changed since the "
                "stall; the continuation is not authorized for this row",
            )
        try:
            snapshot = read_manifest_snapshot(
                Path(str(stalled["manifest_path"])),
                root=self._manifest_root,
                expected_digest=str(stalled["manifest_digest"]),
            )
        except ManifestError as error:
            raise StallRefused(
                "CAS_DRIFT", f"the registered manifest changed on disk: {error}"
            ) from error
        manifest = snapshot.manifest
        if (
            manifest.event_id != event_id
            or manifest.status != stalled["status"]
            or manifest.base_sha != stalled["base_sha"]
            or manifest.branch != stalled["branch"]
        ):
            raise StallRefused(
                "CAS_DRIFT", "the registered manifest payload changed on disk"
            )
        for table, label in (
            ("submitted_verdicts", "submitted verdict"),
            ("reviews", "Review"),
            ("merge_settlements", "merge settlement"),
        ):
            hit = connection.execute(
                f"SELECT 1 FROM {table} WHERE project_key = ? AND event_id = ? LIMIT 1",
                (project_key, event_id),
            ).fetchone()
            if hit is not None:
                raise StallRefused(
                    "VERDICT_EXISTS", f"a {label} now exists for this wake"
                )
        lease = connection.execute(
            "SELECT state, project_key, issue_id, submitted_candidate_sha, "
            "writer_role, writer_ref, writer_generation "
            "FROM worktree_leases WHERE lease_id = ?",
            (expected.lease_id,),
        ).fetchone()
        if (
            lease is None
            or str(lease["state"]) not in ("active", "checkpointed")
            or str(lease["project_key"]) != project_key
            or str(lease["issue_id"]) != expected.issue_id
            or lease["submitted_candidate_sha"] != expected.candidate_sha
            or canonical_writer_role(lease["writer_role"]) != REVIEWER_WRITER
            or lease["writer_ref"] != stalled.get("lease_writer_ref")
            or lease["writer_generation"] != stalled.get("lease_writer_generation")
        ):
            raise StallRefused(
                "STALE_AUTHORITY",
                f"lease {expected.lease_id!r} no longer carries the exact Sol "
                "writer authority and epoch this continuation was authorized "
                "under; nothing was attempted",
            )
        channel = connection.execute(
            "SELECT thread_id, generation, state FROM reviewer_channels "
            "WHERE project_key = ?",
            (project_key,),
        ).fetchone()
        if (
            channel is None
            or str(channel["thread_id"]) != expected.thread_id
            or int(channel["generation"]) != expected.generation
            or str(channel["state"]) != "ready"
        ):
            raise StallRefused(
                "REVIEWER_MISMATCH",
                f"reviewer_channels for {project_key} is not the expected ready "
                "thread/generation",
            )

    def _record_result(
        self,
        project_key: str,
        event_id: str,
        expected: StallExpectation,
        continuation_id: str,
        *,
        retried: bool,
        delivered: bool,
        reason: str,
    ) -> dict[str, Any]:
        """Record ONE terminal result per continuation, compare-and-set: an
        already recorded result for this continuation is returned unchanged
        and never overwritten (Sol 8a318b17 C05)."""

        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT payload_json FROM events WHERE event_type = ? "
                "AND correlation_id = ? AND aggregate_id = ? "
                "ORDER BY sequence DESC LIMIT 1",
                (RETRY_MARKER_EVENT, event_id, f"wake:{project_key}:{event_id}"),
            ).fetchone()
            if row is not None:
                existing = json.loads(str(row["payload_json"]))
                if existing.get("continuation_id") == continuation_id:
                    return existing
            payload = {
                "project_key": project_key,
                "event_id": event_id,
                "continuation_id": continuation_id,
                "turn_id": expected.turn_id,
                "item_id": expected.item_id,
                "retried": retried,
                "delivered": delivered,
                "retry_reason": reason,
                "recorded_at": self._now().isoformat(),
            }
            self._events.append(
                connection,
                EventInput(
                    event_type=RETRY_MARKER_EVENT,
                    aggregate_type="wake_delivery",
                    aggregate_id=f"wake:{project_key}:{event_id}",
                    correlation_id=event_id,
                    actor="completed_turn_stalls",
                    payload=payload,
                ),
            )
            return payload

    def _record_reconciled_success(
        self,
        project_key: str,
        event_id: str,
        expected: StallExpectation,
        stalled: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Validate the durable row's proof and record the reconciled
        success under ONE transaction (Sol e240d5d0 C06): the row, receipt
        and proof are read and validated on the same connection the
        terminal result is inserted on, so nothing can drift between
        inspection and recording. Returns the recorded (or already
        recorded) result, or ``None`` when the row does not carry a valid
        new-turn proof right now."""

        continuation_id = str(stalled["continuation_id"])
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT payload_json FROM events WHERE event_type = ? "
                "AND correlation_id = ? AND aggregate_id = ? "
                "ORDER BY sequence DESC LIMIT 1",
                (RETRY_MARKER_EVENT, event_id, f"wake:{project_key}:{event_id}"),
            ).fetchone()
            if row is not None:
                existing = json.loads(str(row["payload_json"]))
                if existing.get("continuation_id") == continuation_id:
                    return existing
            if not self._continuation_proven(
                connection, project_key, event_id, expected, stalled
            ):
                return None
            payload = {
                "project_key": project_key,
                "event_id": event_id,
                "continuation_id": continuation_id,
                "turn_id": expected.turn_id,
                "item_id": expected.item_id,
                "retried": True,
                "delivered": True,
                "retry_reason": "reconciled_from_durable_state",
                "recorded_at": self._now().isoformat(),
            }
            self._events.append(
                connection,
                EventInput(
                    event_type=RETRY_MARKER_EVENT,
                    aggregate_type="wake_delivery",
                    aggregate_id=f"wake:{project_key}:{event_id}",
                    correlation_id=event_id,
                    actor="completed_turn_stalls",
                    payload=payload,
                ),
            )
            return payload

    def _reconcile_loser(
        self,
        project_key: str,
        event_id: str,
        expected: StallExpectation,
        stalled: dict[str, Any],
    ) -> StallOutcome:
        continuation_id = str(stalled["continuation_id"])
        recorded = self._marker(project_key, event_id, RETRY_MARKER_EVENT)
        if recorded is not None and recorded.get("continuation_id") == continuation_id:
            return self._recorded_outcome(event_id, expected, recorded)
        payload = self._record_reconciled_success(
            project_key, event_id, expected, stalled
        )
        if payload is not None:
            return self._recorded_outcome(event_id, expected, payload)
        return StallOutcome(
            kind="continuation_in_flight",
            event_id=event_id,
            turn_id=expected.turn_id,
            item_id=expected.item_id,
            retried=False,
            delivered=False,
            retry_reason="continuation_in_flight",
            continuation_id=continuation_id,
        )

    def _recorded_outcome(
        self, event_id: str, expected: StallExpectation, recorded: dict[str, Any]
    ) -> StallOutcome:
        return StallOutcome(
            kind="already_stalled",
            event_id=event_id,
            turn_id=expected.turn_id,
            item_id=expected.item_id,
            retried=bool(recorded.get("retried", False)),
            delivered=bool(recorded.get("delivered", False)),
            retry_reason=str(recorded.get("retry_reason", "retry_not_recorded")),
            continuation_id=str(recorded.get("continuation_id", "")),
        )

    def _continuation_proven(
        self,
        connection: Any,
        project_key: str,
        event_id: str,
        expected: StallExpectation,
        stalled: dict[str, Any],
    ) -> bool:
        """Whether the durable row now carries a canonically valid
        ``turn_item`` proof of a NEW turn started under a NEW receipt for
        this exact wake identity (Sol 8a318b17 C06): parsed and validated,
        bound to the row's current receipt on every field, admitted at or
        after that receipt, of a turn that is neither the consumed one nor
        any turn a stall marker retired, on the expected task and
        generation. Queue-only proof is delivered-but-not-started and never
        counts; malformed or foreign proof never counts."""

        row = connection.execute(
            "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
            (project_key, event_id),
        ).fetchone()
        if (
            row is None
            or str(row["state"]) != "delivered"
            or row["claim_token"] is not None
            or row["thread_id"] != expected.thread_id
            or row["generation"] != expected.generation
            or str(row["candidate_sha"]) != expected.candidate_sha
            or str(row["issue_id"]) != expected.issue_id
            or row["dispatch_key"] is None
            or row["admission_proof_json"] is None
            or row["admission_kind"] != "turn_item"
        ):
            return False
        try:
            proof = AdmissionProof.from_json(str(row["admission_proof_json"]))
        except Exception:
            return False
        if (
            admission_proof_defect(
                proof,
                project_key=project_key,
                event_id=event_id,
                thread_id=expected.thread_id,
                generation=expected.generation,
            )
            is not None
        ):
            return False
        consumed = set(self._merger.consumed_turn_ids(project_key, event_id))
        consumed.add(expected.turn_id)
        consumed.add(str(stalled.get("turn_id")))
        dispatched = parse_admission_moment(row["dispatched_at"])
        admitted = parse_admission_moment(proof.admitted_at)
        return (
            proof.kind == "turn_item"
            and proof.candidate_sha == expected.candidate_sha
            and proof.issue_id == expected.issue_id
            and proof.dispatch_key == row["dispatch_key"]
            and proof.input_digest == row["input_digest"]
            and proof.dispatched_at == row["dispatched_at"]
            and proof.admitted_at == row["admitted_at"]
            and row["dispatch_thread_id"] == expected.thread_id
            and row["dispatch_generation"] == expected.generation
            and isinstance(proof.turn_id, str)
            and bool(proof.turn_id)
            and proof.turn_id not in consumed
            and dispatched is not None
            and admitted is not None
            and admitted >= dispatched
        )

    # -- replay: recorded result, owed continuation, or refusal ---------

    def _marker(self, project_key: str, event_id: str, event_type: str) -> Any:
        row = self._database.execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "AND correlation_id = ? AND aggregate_id = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (event_type, event_id, f"wake:{project_key}:{event_id}"),
        ).fetchone()
        return None if row is None else json.loads(str(row["payload_json"]))

    def _prior_result(
        self, project_key: str, event_id: str, expected: StallExpectation
    ) -> StallOutcome | _Owed | None:
        stalled = self._marker(project_key, event_id, STALL_MARKER_EVENT)
        if stalled is None:
            return None
        if (
            stalled.get("candidate_sha") != expected.candidate_sha
            or stalled.get("issue_id") != expected.issue_id
            or stalled.get("lease_id") != expected.lease_id
            or stalled.get("thread_id") != expected.thread_id
            or stalled.get("generation") != expected.generation
            or stalled.get("dispatch_key") != expected.dispatch_key
            or stalled.get("input_digest") != expected.input_digest
            or stalled.get("turn_id") != expected.turn_id
            or stalled.get("item_id") != expected.item_id
        ):
            raise StallRefused(
                "IDENTITY_MISMATCH",
                "this wake was already stalled from transcript proof under a "
                "different identity or lease",
            )
        continuation_id = stalled.get("continuation_id")
        if not isinstance(continuation_id, str) or not continuation_id:
            raise StallRefused(
                "RETRY_UNRESOLVED",
                "the stall marker carries no continuation custody; resolve through "
                "the ordinary retry path",
            )
        recorded = self._marker(project_key, event_id, RETRY_MARKER_EVENT)
        if recorded is not None and recorded.get("continuation_id") == continuation_id:
            return self._recorded_outcome(event_id, expected, recorded)
        row = self._database.execute(
            "SELECT state FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
            (project_key, event_id),
        ).fetchone()
        state = None if row is None else str(row["state"])
        attempted = self._marker(project_key, event_id, ATTEMPT_MARKER_EVENT)
        attempted_here = (
            attempted is not None
            and attempted.get("continuation_id") == continuation_id
        )
        if state == "stalled":
            # The retry's CAS never applied (crash before or inside it, or
            # a blocked retry with no record): the continuation is owed; its
            # authority is re-proven when custody is claimed.
            return _Owed(stalled)
        if attempted_here:
            # The continuation may have landed and been proven as a NEW
            # turn under a NEW receipt before its result was recorded:
            # validate and record under one transaction, never a second
            # continuation.
            payload = self._record_reconciled_success(
                project_key, event_id, expected, stalled
            )
            if payload is not None:
                return self._recorded_outcome(event_id, expected, payload)
        raise StallRefused(
            "RETRY_UNRESOLVED",
            f"continuation {continuation_id} was "
            f"{'attempted' if attempted_here else 'authorized'} and the wake row "
            f"is now {state!r} without a valid new-turn proof bound to it; its "
            "outcome cannot be settled here without risking a duplicate "
            "continuation -- complete it through the ordinary exact-row delivery "
            "recovery",
        )

    # -- identity binding (zero writes) --------------------------------

    def _bind(
        self, project_key: str, event_id: str, expected: StallExpectation
    ) -> _Bound:
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
                (project_key, event_id),
            ).fetchone()
            writer_generation = self._check_row(
                connection, project_key, event_id, row, expected
            )
            manifest_path = Path(str(row["manifest_path"]))
            try:
                snapshot = read_manifest_snapshot(
                    manifest_path,
                    root=self._manifest_root,
                    expected_digest=str(row["manifest_digest"]),
                )
            except ManifestError as error:
                raise StallRefused("DIGEST_MISMATCH", str(error)) from error
            manifest = snapshot.manifest
            if (
                manifest.event_id != event_id
                or manifest.candidate_sha != expected.candidate_sha
                or expected.issue_id not in manifest.linear_issues
            ):
                raise StallRefused(
                    "IDENTITY_MISMATCH",
                    "manifest event_id/candidate_sha/issue disagree with the row",
                )
            for field in ("status", "base_sha", "branch"):
                if str(row[field]) != getattr(manifest, field):
                    raise StallRefused(
                        f"PAYLOAD_MISMATCH:{field}",
                        f"row {field} disagrees with the manifest",
                    )
            channel = connection.execute(
                "SELECT contract_version FROM reviewer_channels WHERE project_key = ?",
                (project_key,),
            ).fetchone()
            event = WakeEvent(
                status=str(row["status"]),
                issue_id=str(row["issue_id"]),
                candidate_sha=str(row["candidate_sha"]),
                base_sha=str(row["base_sha"]),
                manifest_path=str(row["manifest_path"]),
                event_id=event_id,
                manifest_digest=str(row["manifest_digest"]),
            )
            rendered = event.render(expected.generation)
            if (
                channel is None
                or channel["contract_version"] != MERGER_CONTRACT_VERSION
            ):
                prefix = self._merger._contract_message_for(
                    expected.thread_id, expected.generation
                )
                rendered = f"{prefix}\n\n{rendered}"
            digest = wake_input_digest(rendered)
            key = wake_dispatch_key(
                project_key, event_id, expected.thread_id, expected.generation, digest
            )
            if digest != expected.input_digest or key != expected.dispatch_key:
                raise StallRefused(
                    "RECEIPT_MISMATCH",
                    "the receipt is not for the input this row renders today",
                )
            return _Bound(
                rendered=rendered,
                updated_at=str(row["updated_at"]),
                dispatched_at=str(row["dispatched_at"]),
                admitted_at=str(row["admitted_at"]),
                proof_json=str(row["admission_proof_json"]),
                writer_generation=writer_generation,
                manifest_path=str(row["manifest_path"]),
                manifest_digest=str(row["manifest_digest"]),
                status=str(row["status"]),
                base_sha=str(row["base_sha"]),
                branch=str(row["branch"]),
            )

    def _check_row(
        self,
        connection: Any,
        project_key: str,
        event_id: str,
        row: Any,
        expected: StallExpectation,
    ) -> int:
        """Every durable predicate, re-run inside the CAS transaction too.
        Returns the lease's current writer authority epoch."""

        if row is None or str(row["state"]) != "delivered":
            raise StallRefused(
                "NOT_DELIVERED",
                f"no delivered wake_deliveries row for {project_key}/{event_id}",
            )
        if row["claim_token"] is not None:
            raise StallRefused("NOT_DELIVERED", "the wake row is under a claim")
        if (
            str(row["candidate_sha"]) != expected.candidate_sha
            or str(row["issue_id"]) != expected.issue_id
            or row["thread_id"] != expected.thread_id
            or row["generation"] != expected.generation
        ):
            raise StallRefused(
                "IDENTITY_MISMATCH",
                "row candidate/issue/thread/generation disagree with the expectation",
            )
        if (
            row["dispatch_key"] != expected.dispatch_key
            or row["input_digest"] != expected.input_digest
            or row["dispatch_thread_id"] != expected.thread_id
            or row["dispatch_generation"] != expected.generation
            or not row["dispatched_at"]
            or parse_admission_moment(row["dispatched_at"]) is None
        ):
            raise StallRefused(
                "RECEIPT_MISMATCH",
                "the row's dispatch receipt does not match the expected "
                "dispatch key, input digest, thread and generation, or its "
                "dispatch time cannot be interpreted",
            )
        if row["admission_proof_json"] is None:
            raise StallRefused("PROOF_MISMATCH", "the row carries no admission proof")
        try:
            proof = AdmissionProof.from_json(str(row["admission_proof_json"]))
        except Exception as error:
            raise StallRefused(
                "PROOF_MISMATCH", f"the row's admission proof is unreadable: {error}"
            ) from error
        defect = admission_proof_defect(
            proof,
            project_key=project_key,
            event_id=event_id,
            thread_id=expected.thread_id,
            generation=expected.generation,
        )
        if defect is not None:
            raise StallRefused(
                "PROOF_MISMATCH", f"the row's admission proof is not valid: {defect}"
            )
        if (
            proof.kind != "turn_item"
            or proof.turn_id != expected.turn_id
            or proof.item_id != expected.item_id
            or proof.dispatch_key != expected.dispatch_key
            or proof.input_digest != expected.input_digest
            or proof.candidate_sha != expected.candidate_sha
            or proof.issue_id != expected.issue_id
            or proof.dispatched_at != row["dispatched_at"]
            or proof.admitted_at != row["admitted_at"]
            or row["admission_kind"] != "turn_item"
        ):
            raise StallRefused(
                "PROOF_MISMATCH",
                "the row's admission proof does not name exactly this turn, "
                "item, receipt, identity and admission time",
            )
        for table, label in (
            ("submitted_verdicts", "submitted verdict"),
            ("reviews", "Review"),
            ("merge_settlements", "merge settlement"),
        ):
            hit = connection.execute(
                f"SELECT 1 FROM {table} WHERE project_key = ? AND event_id = ? LIMIT 1",
                (project_key, event_id),
            ).fetchone()
            if hit is not None:
                raise StallRefused(
                    "VERDICT_EXISTS", f"a {label} already exists for this wake"
                )
        lease = connection.execute(
            "SELECT state, project_key, issue_id, submitted_candidate_sha, "
            "writer_role, writer_ref, writer_generation "
            "FROM worktree_leases WHERE lease_id = ?",
            (expected.lease_id,),
        ).fetchone()
        if (
            lease is None
            or str(lease["state"]) not in ("active", "checkpointed")
            or str(lease["project_key"]) != project_key
            or str(lease["issue_id"]) != expected.issue_id
            or lease["submitted_candidate_sha"] != expected.candidate_sha
            or canonical_writer_role(lease["writer_role"]) != REVIEWER_WRITER
            or lease["writer_ref"] != expected.writer_ref
            or not isinstance(lease["writer_generation"], int)
        ):
            raise StallRefused(
                "LEASE_MISMATCH",
                f"lease {expected.lease_id!r} is not a live Sol-owned lease for "
                f"{project_key}/{expected.issue_id} bound to task "
                f"{expected.writer_ref} and this candidate",
            )
        channel = connection.execute(
            "SELECT thread_id, generation, state FROM reviewer_channels "
            "WHERE project_key = ?",
            (project_key,),
        ).fetchone()
        if (
            channel is None
            or str(channel["thread_id"]) != expected.thread_id
            or int(channel["generation"]) != expected.generation
            or str(channel["state"]) != "ready"
        ):
            raise StallRefused(
                "REVIEWER_MISMATCH",
                f"reviewer_channels for {project_key} is not the expected ready "
                "thread/generation",
            )
        return int(lease["writer_generation"])

    # -- evidence -------------------------------------------------------

    def _prove(
        self,
        event_id: str,
        expected: StallExpectation,
        bound: _Bound,
        transcript: ThreadTranscript | None,
    ) -> str:
        if transcript is None:
            raise StallRefused(
                "SCAN_UNCERTAIN",
                "no authoritative owner snapshot for the thread was obtained",
            )
        if transcript.thread_id != expected.thread_id:
            raise StallRefused(
                "SCAN_UNCERTAIN", "the owner snapshot names another thread"
            )
        if not transcript.newest_loaded:
            raise StallRefused(
                "SCAN_UNCERTAIN",
                "the owner snapshot's newer edge is not exhausted; the loaded "
                "history may be partial",
            )
        if not transcript.queue_verifiable:
            raise StallRefused(
                "SCAN_UNCERTAIN",
                "the task's queued requests could not be read (a missing or "
                "unreadable listing is never an empty queue)",
            )
        turns = [turn for turn in transcript.turns if turn.turn_id == expected.turn_id]
        if not turns:
            raise StallRefused(
                "TURN_NOT_FOUND",
                f"turn {expected.turn_id} is not in the owner's transcript",
            )
        if len(turns) != 1:
            raise StallRefused(
                "TURN_MISMATCH", f"turn {expected.turn_id} appears more than once"
            )
        turn = turns[0]
        if turn.thread_id is not None and turn.thread_id != expected.thread_id:
            raise StallRefused(
                "TURN_MISMATCH", "the named turn belongs to another thread"
            )
        if turn.status != "completed":
            raise StallRefused(
                "TURN_NOT_COMPLETED",
                f"turn {expected.turn_id} reports status {turn.status!r}, "
                "not a normal completion",
            )
        started = parse_admission_moment(turn.started_at)
        dispatched = parse_admission_moment(bound.dispatched_at)
        if started is None or dispatched is None:
            raise StallRefused(
                "TURN_MISMATCH",
                "the named turn's start time or the receipt's dispatch time "
                "cannot be interpreted",
            )
        if started < dispatched:
            raise StallRefused(
                "PRE_RECEIPT",
                f"turn {expected.turn_id} started at {turn.started_at}, before "
                f"the receipt at {bound.dispatched_at}",
            )
        items = [
            item
            for item in turn.items
            if item.item_id == expected.item_id and item.kind == "userMessage"
        ]
        if not items:
            raise StallRefused(
                "ITEM_NOT_FOUND",
                f"user item {expected.item_id} is not in turn {expected.turn_id}",
            )
        if len(items) != 1:
            raise StallRefused(
                "ITEM_AMBIGUOUS", f"user item {expected.item_id} is not unique"
            )
        if items[0].text != bound.rendered:
            raise StallRefused(
                "INPUT_MISMATCH",
                "the named user item does not carry the complete rendered input",
            )
        if transcript.runtime_status != "idle":
            raise StallRefused(
                "TASK_ACTIVE",
                f"the task's runtime status is {transcript.runtime_status!r}, not idle",
            )
        for other in transcript.turns:
            if other.status == "inProgress":
                raise StallRefused(
                    "TASK_ACTIVE", f"turn {other.turn_id} is still in progress"
                )
        # Conflicting input is detected by the IMMUTABLE identity tokens
        # every rendering of this wake carries -- not by today's complete
        # text -- so an older contract prefix or any other wrapper still
        # conflicts (Sol a22a76f5 / 44fdc2ba C07).
        needles = (f"event={event_id}", f"candidate={expected.candidate_sha}")

        def carries_identity(text: str | None) -> bool:
            return isinstance(text, str) and any(needle in text for needle in needles)

        for text in transcript.queued_texts:
            if carries_identity(text):
                raise StallRefused(
                    "INPUT_CONFLICT",
                    "a queued request already carries this Candidate/event input",
                )
        for other in transcript.turns:
            if other.turn_id == expected.turn_id:
                continue
            if other.status in _ENDED_TURN_STATUSES:
                continue
            if any(
                item.kind == "userMessage" and carries_identity(item.text)
                for item in other.items
            ):
                raise StallRefused(
                    "INPUT_CONFLICT",
                    f"turn {other.turn_id} carries this Candidate/event input and "
                    "is not ended",
                )
        assert turn.started_at is not None
        return turn.started_at

    # -- the compare-and-set -------------------------------------------

    def _stall(
        self,
        project_key: str,
        event_id: str,
        expected: StallExpectation,
        bound: _Bound,
        turn_started_at: str,
        continuation_id: str,
    ) -> None:
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
                (project_key, event_id),
            ).fetchone()
            try:
                writer_generation = self._check_row(
                    connection, project_key, event_id, row, expected
                )
            except StallRefused as error:
                raise StallRefused(
                    "CAS_DRIFT",
                    "state changed between the scan and the write "
                    f"({error.reason_code})",
                ) from error
            if (
                str(row["admission_proof_json"]) != bound.proof_json
                or str(row["dispatched_at"]) != bound.dispatched_at
                or str(row["admitted_at"]) != bound.admitted_at
                or str(row["updated_at"]) != bound.updated_at
            ):
                raise StallRefused(
                    "CAS_DRIFT",
                    "the receipt, proof or row changed between the scan and the write",
                )
            if writer_generation != bound.writer_generation:
                raise StallRefused(
                    "CAS_DRIFT",
                    "the lease writer authority epoch changed between the scan "
                    "and the write",
                )
            if (
                str(row["manifest_path"]) != bound.manifest_path
                or str(row["manifest_digest"]) != bound.manifest_digest
                # INFRA-411: the stored stat columns are advisory, never
                # compared; the content digest is the identity.
                or str(row["status"]) != bound.status
                or str(row["base_sha"]) != bound.base_sha
                or str(row["branch"]) != bound.branch
            ):
                raise StallRefused(
                    "CAS_DRIFT",
                    "the registered manifest or immutable payload changed between "
                    "the scan and the write",
                )
            try:
                snapshot = read_manifest_snapshot(
                    Path(bound.manifest_path),
                    root=self._manifest_root,
                    expected_digest=bound.manifest_digest,
                )
            except ManifestError as error:
                raise StallRefused(
                    "CAS_DRIFT", f"the registered manifest changed on disk: {error}"
                ) from error
            manifest = snapshot.manifest
            if (
                manifest.event_id != event_id
                or manifest.status != bound.status
                or manifest.base_sha != bound.base_sha
                or manifest.branch != bound.branch
            ):
                raise StallRefused(
                    "CAS_DRIFT", "the registered manifest payload changed on disk"
                )
            cursor = connection.execute(
                "UPDATE wake_deliveries SET state = 'stalled', updated_at = ?, "
                + ", ".join(f"{field} = NULL" for field in _RECEIPT_FIELDS)
                + " WHERE project_key = ? AND event_id = ? AND state = 'delivered' "
                "AND thread_id = ? AND generation = ? AND candidate_sha = ? "
                "AND issue_id = ? AND dispatch_key = ? AND input_digest = ? "
                "AND dispatched_at = ? AND admitted_at = ? "
                "AND admission_proof_json = ? AND claim_token IS NULL "
                # INFRA-411: the manifest identity in this CAS is the
                # CONTENT DIGEST alone; the stat columns are advisory,
                # because a reboot renumbers st_dev and restoring or
                # relocating the state dir renumbers st_ino and
                # st_mtime_ns on a file whose bytes never changed.
                "AND updated_at = ? AND manifest_path = ? AND manifest_digest = ? "
                "AND status = ? AND base_sha = ? "
                "AND branch = ?",
                (
                    stamp,
                    project_key,
                    event_id,
                    expected.thread_id,
                    expected.generation,
                    expected.candidate_sha,
                    expected.issue_id,
                    expected.dispatch_key,
                    expected.input_digest,
                    bound.dispatched_at,
                    bound.admitted_at,
                    bound.proof_json,
                    bound.updated_at,
                    bound.manifest_path,
                    bound.manifest_digest,
                    bound.status,
                    bound.base_sha,
                    bound.branch,
                ),
            )
            if cursor.rowcount != 1:
                raise StallRefused(
                    "CAS_DRIFT", "the wake row changed between the scan and the write"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="merger.turn_stalled",
                    aggregate_type="wake_delivery",
                    aggregate_id=f"wake:{project_key}:{event_id}",
                    correlation_id=event_id,
                    actor="completed_turn_stalls",
                    payload={
                        "project_key": project_key,
                        "issue_id": expected.issue_id,
                        "thread_id": expected.thread_id,
                        "generation": expected.generation,
                        "reason": (
                            "admitted turn completed without a structured verdict "
                            "before the wake was recorded delivered; proven from "
                            "the owner transcript"
                        ),
                        "retry_hint": (
                            "MergerTurnService.retry_stalled_wake"
                            f"({project_key!r}, {event_id!r}) requeues this wake "
                            "for one strict continuation"
                        ),
                    },
                ),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type=STALL_MARKER_EVENT,
                    aggregate_type="wake_delivery",
                    aggregate_id=f"wake:{project_key}:{event_id}",
                    correlation_id=event_id,
                    actor="completed_turn_stalls",
                    payload={
                        "project_key": project_key,
                        "event_id": event_id,
                        "candidate_sha": expected.candidate_sha,
                        "issue_id": expected.issue_id,
                        "lease_id": expected.lease_id,
                        "lease_writer_ref": expected.writer_ref,
                        "lease_writer_generation": bound.writer_generation,
                        "thread_id": expected.thread_id,
                        "generation": expected.generation,
                        "dispatch_key": expected.dispatch_key,
                        "input_digest": expected.input_digest,
                        "dispatched_at": bound.dispatched_at,
                        "admitted_at": bound.admitted_at,
                        "consumed_proof_json": bound.proof_json,
                        "turn_id": expected.turn_id,
                        "item_id": expected.item_id,
                        "turn_started_at": turn_started_at,
                        "continuation_id": continuation_id,
                        "manifest_path": bound.manifest_path,
                        "manifest_digest": bound.manifest_digest,
                        # INFRA-422 (critique MINOR-2): the five
                        # manifest_* stat columns are NOT copied here.
                        # The marker is written beside that very row in
                        # the same transaction, so a copy of them is a
                        # second representation that diagnoses nothing a
                        # SELECT on the row would not -- and nothing
                        # compares them any more.
                        "status": bound.status,
                        "base_sha": bound.base_sha,
                        "branch": bound.branch,
                        "recorded_at": stamp,
                    },
                ),
            )


__all__ = [
    "ATTEMPT_MARKER_EVENT",
    "RETRY_MARKER_EVENT",
    "STALL_MARKER_EVENT",
    "CompletedTurnStalls",
    "StallExpectation",
    "StallOutcome",
    "StallRefused",
]
