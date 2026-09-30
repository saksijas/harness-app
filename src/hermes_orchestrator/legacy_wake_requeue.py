"""INFRA-314: one-time requeue cutover of a legacy ``delivered`` wake that
predates admission proof, handing it back to normal generation-9 delivery.

Runtime generation 9 (INFRA-301) records a wake as ``delivered`` only once
the exact rendered input is PROVEN admitted to the exact Reviewer task: a
dispatch receipt written before the external call and an admission proof
bound to it. A wake delivered by an earlier generation carries none of
those -- its row is ``delivered`` on the strength of a transport acceptance
alone -- and the supported transitions cannot help it: ``merger-turn``
truthfully reports ``awaiting_submission`` forever.

:class:`LegacyWakeRequeues` is the single, narrow, owner-scoped cutover
for exactly that row (Sol correction 14d69f7e). It never manufactures a
receipt, never adopts historical evidence as proof, and never sends
anything itself. Given the EXACT identity an operator asserts (candidate,
issue, the Sol-owned worktree lease, Reviewer thread and generation), it:

1. re-proves, with zero writes, that the row is ``delivered`` and bound
   to exactly that thread/generation, that EVERY generation-9 dispatch
   and admission field is null (a row carrying any of them is not a
   legacy row and is never reinterpreted as one), that no Review,
   submitted verdict or merge settlement exists for the wake, that the
   lease is live, Sol-owned (``writer_role``), bound to exactly that
   Reviewer task and generation (``writer_ref``) and to the candidate
   (``submitted_candidate_sha``), that the live channel is the expected
   ready thread/generation, and that the immutable manifest still
   matches the row;
2. proves ABSENCE through the supported Reviewer RPC
   (:meth:`CodexQueueDelivery.prove_legacy_absence`): the task is idle
   and no queued or persisted input anywhere in the task carries the
   immutable ``event=<id>`` / ``candidate=<sha>`` identity -- under any
   contract prefix, at any timestamp, across every advertised page.
   Existing input, an active task, and every partial, unavailable,
   malformed or ambiguous scan refuse with zero effects;
3. in ONE compare-and-set transaction re-runs every predicate above
   against the row as it is NOW (not the earlier snapshot), moves only
   that exact row ``delivered -> pending`` clearing its stale delivery
   binding (``thread_id``/``generation``/claim) while leaving every
   generation-9 field null, and appends the audit event
   ``wake.legacy_requeued``; a concurrent transfer of the lease, a
   reviewer rebinding, a new Review/verdict, or any row change since the
   scan loses the CAS with no partial write.

The requeued row is then handed to the ORDINARY generation-9 delivery
(``MergerTurnService.redeliver_pending_wake_event``), whose claim and
receipt machinery owns the real dispatch, timestamps, proof, start and
crash reconciliation -- exactly once, for the same wake identity. An
identical retry after a completed cutover returns the recorded result with
zero writes; a differently-identified retry refuses.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator.codex_queue import CodexQueueDelivery
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.manifests import ManifestError, read_manifest_snapshot
from hermes_orchestrator.writer_roles import (
    REVIEWER_WRITER,
    canonical_writer_role,
)

REQUEUE_EVENT = "wake.legacy_requeued"

#: Every column generation 9 writes for a proven delivery; a legacy row
#: carries NONE of them, and a row carrying ANY of them is never a
#: candidate for this cutover.
GENERATION_9_FIELDS: tuple[str, ...] = (
    "dispatch_key",
    "dispatch_thread_id",
    "dispatch_generation",
    "dispatched_at",
    "input_digest",
    "admission_kind",
    "admission_proof_json",
    "admitted_at",
)


class LegacyRequeueRefused(RuntimeError):
    """One predicate failed; no write was made. Reason codes:
    ``NOT_DELIVERED``, ``IDENTITY_MISMATCH``, ``NOT_LEGACY:<field>`` (a
    generation-9 field is populated), ``CLAIMED``, ``VERDICT_EXISTS``,
    ``LEASE_MISMATCH``, ``REVIEWER_MISMATCH``, ``DIGEST_MISMATCH``,
    ``PAYLOAD_MISMATCH:<field>``, ``SCAN_UNCERTAIN`` (no RPC surface,
    or a partial/unavailable/malformed/ambiguous scan, including a turn
    whose activity status cannot be classified), ``TASK_ACTIVE`` (any
    listed turn is in progress), ``INPUT_EXISTS`` (queued or persisted
    input for the identity), and ``CAS_DRIFT`` (the row, lease writer
    epoch, channel or verdict state changed between the scan and the
    write)."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class RequeueExpectation:
    """The exact identity the operator asserts; every field is re-proven
    against durable state, never trusted."""

    candidate_sha: str
    issue_id: str
    lease_id: str
    thread_id: str
    generation: int

    @property
    def writer_ref(self) -> str:
        """The Sol writer reference a lease bound to exactly this Reviewer
        task and generation carries."""

        return f"{self.thread_id}:{self.generation}"


@dataclass(frozen=True, slots=True)
class RequeueOutcome:
    """``kind`` is ``"requeued"`` (this call moved the row to pending) or
    ``"already_requeued"`` (an identical earlier cutover did; zero
    writes)."""

    kind: str
    event_id: str
    requeue_id: str
    prior_thread_id: str
    prior_generation: int


@dataclass(frozen=True, slots=True)
class _Snapshot:
    """What the zero-write bind observed and the cutover requires
    UNCHANGED: the row's ``updated_at`` and the lease's writer authority
    epoch (``writer_generation``, incremented by every writer transfer --
    Sol 949ad6d4 C02: a transfer away and back to the identical Sol
    task/ref/candidate during the scan is a NEW authority epoch and must
    lose the CAS). The lease epoch is distinct from the reviewer channel
    generation."""

    updated_at: str
    writer_generation: int


def _default_now() -> datetime:
    return datetime.now(UTC)


class LegacyWakeRequeues:
    """Cut one legacy delivered wake over to normal delivery, once."""

    def __init__(
        self,
        database: Database,
        events: EventStore,
        *,
        delivery: CodexQueueDelivery,
        manifest_root: Path,
        now: Callable[[], datetime] | None = None,
        ids: Callable[[], str] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._delivery = delivery
        self._manifest_root = manifest_root
        self._now = now or _default_now
        self._ids = ids or (lambda: uuid.uuid4().hex)

    async def requeue(
        self,
        *,
        project_key: str,
        event_id: str,
        expected: RequeueExpectation,
    ) -> RequeueOutcome:
        """Run the cutover described in the module docstring."""

        prior = self._prior_result(project_key, event_id, expected)
        if prior is not None:
            return prior
        snapshot = self._bind(project_key, event_id, expected)

        absent = await self._delivery.prove_legacy_absence(
            expected.thread_id,
            event_id=event_id,
            candidate_sha=expected.candidate_sha,
        )
        if absent is None:
            raise LegacyRequeueRefused(
                "SCAN_UNCERTAIN",
                "the Reviewer RPC could not completely prove absence "
                "(no surface, unavailable, partial, malformed, ambiguous, or "
                "an unclassifiable turn status)",
            )
        if absent == "active":
            raise LegacyRequeueRefused(
                "TASK_ACTIVE",
                "the task carries an active (in-progress) turn; nothing may be "
                "requeued over live work",
            )
        if absent == "input_exists":
            raise LegacyRequeueRefused(
                "INPUT_EXISTS",
                "the task already carries queued or persisted input for this "
                "Candidate/event",
            )
        return self._cutover(project_key, event_id, expected, snapshot)

    # -- idempotent replay ----------------------------------------------

    def _prior_result(
        self, project_key: str, event_id: str, expected: RequeueExpectation
    ) -> RequeueOutcome | None:
        row = self._database.execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "AND correlation_id = ? AND aggregate_id = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (REQUEUE_EVENT, event_id, f"wake:{project_key}:{event_id}"),
        ).fetchone()
        if row is None:
            return None
        payload = json.loads(str(row["payload_json"]))
        if (
            payload.get("candidate_sha") != expected.candidate_sha
            or payload.get("issue_id") != expected.issue_id
            or payload.get("lease_id") != expected.lease_id
            or payload.get("prior_thread_id") != expected.thread_id
            or payload.get("prior_generation") != expected.generation
        ):
            raise LegacyRequeueRefused(
                "IDENTITY_MISMATCH",
                "this wake was already cut over under a different identity",
            )
        return RequeueOutcome(
            kind="already_requeued",
            event_id=event_id,
            requeue_id=str(payload.get("requeue_id")),
            prior_thread_id=expected.thread_id,
            prior_generation=expected.generation,
        )

    # -- predicates (shared by the zero-write bind and the CAS) ---------

    def _check(
        self,
        connection: Any,
        project_key: str,
        event_id: str,
        expected: RequeueExpectation,
    ) -> Any:
        row = connection.execute(
            "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
            (project_key, event_id),
        ).fetchone()
        if row is None or str(row["state"]) != "delivered":
            raise LegacyRequeueRefused(
                "NOT_DELIVERED",
                f"no delivered wake_deliveries row for {project_key}/{event_id}",
            )
        if row["claim_token"] is not None:
            raise LegacyRequeueRefused("CLAIMED", "the row carries a delivery claim")
        if (
            str(row["candidate_sha"]) != expected.candidate_sha
            or str(row["issue_id"]) != expected.issue_id
            or row["thread_id"] != expected.thread_id
            or row["generation"] != expected.generation
        ):
            raise LegacyRequeueRefused(
                "IDENTITY_MISMATCH",
                "row candidate/issue/thread/generation disagree with the expectation",
            )
        for field in GENERATION_9_FIELDS:
            if row[field] is not None:
                raise LegacyRequeueRefused(
                    f"NOT_LEGACY:{field}",
                    f"the row already carries generation-9 field {field}; it is "
                    "not a proofless legacy row",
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
                raise LegacyRequeueRefused(
                    "VERDICT_EXISTS", f"a {label} already exists for this wake"
                )
        lease = connection.execute(
            "SELECT state, project_key, issue_id, writer_role, writer_ref, "
            "writer_generation, submitted_candidate_sha FROM worktree_leases "
            "WHERE lease_id = ?",
            (expected.lease_id,),
        ).fetchone()
        if (
            lease is None
            or str(lease["state"]) not in ("active", "checkpointed")
            or str(lease["project_key"]) != project_key
            or str(lease["issue_id"]) != expected.issue_id
            or canonical_writer_role(lease["writer_role"]) != REVIEWER_WRITER
            or lease["writer_ref"] != expected.writer_ref
            or not isinstance(lease["writer_generation"], int)
            or lease["submitted_candidate_sha"] != expected.candidate_sha
        ):
            raise LegacyRequeueRefused(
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
            raise LegacyRequeueRefused(
                "REVIEWER_MISMATCH",
                f"reviewer_channels for {project_key} is not the expected ready "
                "thread/generation",
            )
        return row, int(lease["writer_generation"])

    def _bind(
        self, project_key: str, event_id: str, expected: RequeueExpectation
    ) -> _Snapshot:
        with self._database.transaction() as connection:
            row, writer_generation = self._check(
                connection, project_key, event_id, expected
            )
            manifest_path = Path(str(row["manifest_path"]))
            try:
                snapshot = read_manifest_snapshot(
                    manifest_path,
                    root=self._manifest_root,
                    expected_digest=str(row["manifest_digest"]),
                )
            except ManifestError as error:
                raise LegacyRequeueRefused("DIGEST_MISMATCH", str(error)) from error
            manifest = snapshot.manifest
            if (
                manifest.event_id != event_id
                or manifest.candidate_sha != expected.candidate_sha
                or expected.issue_id not in manifest.linear_issues
            ):
                raise LegacyRequeueRefused(
                    "IDENTITY_MISMATCH",
                    "manifest event_id/candidate_sha/issue disagree with the row",
                )
            for field in ("status", "base_sha", "branch"):
                if str(row[field]) != getattr(manifest, field):
                    raise LegacyRequeueRefused(
                        f"PAYLOAD_MISMATCH:{field}",
                        f"row {field} disagrees with the manifest",
                    )
            return _Snapshot(
                updated_at=str(row["updated_at"]),
                writer_generation=writer_generation,
            )

    # -- the compare-and-set -------------------------------------------

    def _cutover(
        self,
        project_key: str,
        event_id: str,
        expected: RequeueExpectation,
        snapshot: _Snapshot,
    ) -> RequeueOutcome:
        stamp = self._now().isoformat()
        requeue_id = self._ids()
        with self._database.transaction() as connection:
            try:
                row, writer_generation = self._check(
                    connection, project_key, event_id, expected
                )
            except LegacyRequeueRefused as error:
                raise LegacyRequeueRefused(
                    "CAS_DRIFT",
                    "state changed between the scan and the write "
                    f"({error.reason_code})",
                ) from error
            if str(row["updated_at"]) != snapshot.updated_at:
                raise LegacyRequeueRefused(
                    "CAS_DRIFT", "the wake row changed between the scan and the write"
                )
            if writer_generation != snapshot.writer_generation:
                raise LegacyRequeueRefused(
                    "CAS_DRIFT",
                    "the lease writer authority epoch changed between the scan "
                    "and the write",
                )
            cursor = connection.execute(
                "UPDATE wake_deliveries SET state = 'pending', thread_id = NULL, "
                "generation = NULL, claim_token = NULL, claim_expires_at = NULL, "
                "updated_at = ? WHERE project_key = ? AND event_id = ? "
                "AND state = 'delivered' AND thread_id = ? AND generation = ? "
                "AND claim_token IS NULL AND updated_at = ? "
                + "".join(f"AND {field} IS NULL " for field in GENERATION_9_FIELDS),
                (
                    stamp,
                    project_key,
                    event_id,
                    expected.thread_id,
                    expected.generation,
                    snapshot.updated_at,
                ),
            )
            if cursor.rowcount != 1:
                raise LegacyRequeueRefused(
                    "CAS_DRIFT", "the wake row changed between the scan and the write"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type=REQUEUE_EVENT,
                    aggregate_type="wake_delivery",
                    aggregate_id=f"wake:{project_key}:{event_id}",
                    correlation_id=event_id,
                    actor="legacy_wake_requeues",
                    payload={
                        "requeue_id": requeue_id,
                        "project_key": project_key,
                        "event_id": event_id,
                        "issue_id": expected.issue_id,
                        "candidate_sha": expected.candidate_sha,
                        "lease_id": expected.lease_id,
                        "prior_thread_id": expected.thread_id,
                        "prior_generation": expected.generation,
                        "reason": (
                            "proofless pre-schema delivered wake cut over to "
                            "pending for normal generation-9 delivery after a "
                            "complete authoritative absence proof"
                        ),
                        "recorded_at": stamp,
                    },
                ),
            )
        return RequeueOutcome(
            kind="requeued",
            event_id=event_id,
            requeue_id=requeue_id,
            prior_thread_id=expected.thread_id,
            prior_generation=expected.generation,
        )


__all__ = [
    "GENERATION_9_FIELDS",
    "REQUEUE_EVENT",
    "LegacyRequeueRefused",
    "LegacyWakeRequeues",
    "RequeueExpectation",
    "RequeueOutcome",
]
