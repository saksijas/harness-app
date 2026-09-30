"""INFRA-316: reconcile one already-admitted ``pending`` Reviewer wake from
exact managed Desktop-owner evidence, without resending its input.

Generation 9 (INFRA-301) records a candidate wake as ``delivered`` only
once the exact rendered input is PROVEN admitted to the exact Reviewer
task. A wake whose input WAS admitted -- the dispatch receipt is durable,
the queue send was accepted, and the preserved Sol task executed the
turn -- but whose admission could not be proven through the App Server
surface at the time (no owner-control proxy on the host) stays
``pending`` with its receipt and no proof: every retry reconciles the
same receipt, cannot prove it, and refuses to resend. Sol correctly
refuses to submit a verdict for a wake Harness does not record as
delivered, so the review is stranded.

:class:`PendingWakeAdmissions` is the single, narrow, owner-scoped
transition for exactly that row. Given the EXACT identity an operator
asserts -- candidate, issue, live worktree lease, Reviewer thread and
generation, the row's own dispatch key and input digest, and the
provider turn and user-item identity that carried the input -- it:

1. re-proves every identity field against the durable row (``pending``,
   unclaimed, carrying exactly that receipt and no proof), the lease,
   the ready reviewer channel and the immutable manifest, and re-derives
   the rendered input (contract prefix included when the channel would
   receive one) whose digest must equal the receipt's -- zero writes,
   refusing on any drift;
2. reads the exact preserved task through the MANAGED Desktop-owner
   adapter (:meth:`OwnerTurnStarter.thread_transcript`): the owning
   window's authoritative conversation snapshot. The scan must be
   complete at its newer edge, the named turn must be present in it on
   this thread, its named ``userMessage`` item must carry the COMPLETE
   rendered input, and the turn must have started at or after the
   receipt; partial, ambiguous, pre-receipt, wrong-candidate,
   wrong-event, wrong-task or wrong-generation evidence refuses before
   any effect;
3. in one compare-and-set transaction, attaches the exact admission
   proof and moves only that wake ``pending -> delivered`` (binding it
   to the thread/generation and stamping the channel's last delivery)
   -- never resending input and never creating or replacing a
   Candidate, wake, task, generation, lease, Review or receipt.

An identical retry returns the existing result; concurrent or
conflicting state refuses without partial writes. Once delivered, the
same Sol task continues the existing review and submits its real
structured verdict through the ordinary ``submit-review``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator.codex_desktop_ipc import ThreadTranscript
from hermes_orchestrator.codex_merger import (
    MERGER_CONTRACT_VERSION,
    AdmissionProof,
    CodexMerger,
    PendingAdmissionBinding,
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


class PendingAdmissionRefused(RuntimeError):
    """One reconciliation predicate failed; no write was made. Reason
    codes: ``NOT_PENDING`` (no row, or the row is not an unclaimed
    ``pending`` wake), ``ALREADY_PROVEN`` is never raised (that path
    returns ``already_reconciled``), ``IDENTITY_MISMATCH`` (candidate,
    issue, thread, generation or manifest identity disagree),
    ``RECEIPT_MISMATCH`` (the row carries no receipt, or its dispatch
    key, input digest, thread or generation differ from the expectation
    or from the re-rendered input), ``LEASE_MISMATCH``,
    ``REVIEWER_MISMATCH``, ``DIGEST_MISMATCH``, ``PAYLOAD_MISMATCH:<f>``,
    ``NO_OWNER_ADAPTER`` (no managed Desktop-owner adapter is wired),
    ``SCAN_UNCERTAIN`` (no authoritative owner snapshot, a malformed
    one, or one whose newer edge is not exhausted), ``TURN_NOT_FOUND``
    (the named turn is not in the authoritative transcript),
    ``TURN_MISMATCH`` (the named turn is on another thread or has no
    usable status/start time), ``ITEM_NOT_FOUND`` / ``ITEM_AMBIGUOUS``
    (the named user item is absent or not unique in that turn),
    ``INPUT_MISMATCH`` (the item's complete text is not the rendered
    input), ``PRE_RECEIPT`` (the turn started before the receipt), and
    ``CAS_DRIFT`` (the row or channel changed between the scan and the
    write)."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class PendingAdmissionExpectation:
    """The exact identity the operator asserts; every field is re-proven
    against durable state or the owner's transcript, never trusted."""

    candidate_sha: str
    issue_id: str
    lease_id: str
    thread_id: str
    generation: int
    dispatch_key: str
    input_digest: str
    turn_id: str
    item_id: str


@dataclass(frozen=True, slots=True)
class PendingAdmissionOutcome:
    """``kind`` is ``"reconciled"`` (proof attached, wake moved to
    ``delivered``) or ``"already_reconciled"`` (an identical earlier
    reconciliation already did; zero writes)."""

    kind: str
    event_id: str
    dispatch_key: str
    input_digest: str
    turn_id: str
    item_id: str
    admitted_at: str


@dataclass(frozen=True, slots=True)
class _Bound:
    event: WakeEvent
    rendered: str
    dispatched_at: str
    binding: PendingAdmissionBinding


class OwnerTranscriptReader:
    """Structural protocol of the managed Desktop-owner adapter surface
    this transition reads (:meth:`OwnerTurnStarter.thread_transcript`)."""

    async def thread_transcript(self, thread_id: str) -> ThreadTranscript | None:
        raise NotImplementedError


def _default_now() -> datetime:
    return datetime.now(UTC)


class PendingWakeAdmissions:
    """Reconcile one already-admitted pending wake, once."""

    def __init__(
        self,
        database: Database,
        events: EventStore,
        *,
        merger: CodexMerger,
        owner: Any,
        manifest_root: Path,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._merger = merger
        self._owner = owner
        self._manifest_root = manifest_root
        self._now = now or _default_now

    async def reconcile(
        self,
        *,
        project_key: str,
        event_id: str,
        expected: PendingAdmissionExpectation,
    ) -> PendingAdmissionOutcome:
        """Run the transition described in the module docstring."""

        prior = self._already_reconciled(project_key, event_id, expected)
        if prior is not None:
            return prior
        bound = self._bind(project_key, event_id, expected)

        reader = getattr(self._owner, "thread_transcript", None)
        if not callable(reader):
            raise PendingAdmissionRefused(
                "NO_OWNER_ADAPTER",
                "no managed Desktop-owner adapter with a transcript surface is wired",
            )
        try:
            transcript = await reader(expected.thread_id)
        except Exception as error:  # the adapter fails closed; so do we
            raise PendingAdmissionRefused(
                "SCAN_UNCERTAIN", f"the owner transcript read failed: {error}"
            ) from error
        proof = self._prove(project_key, event_id, expected, bound, transcript)

        committed = self._merger.record_pending_wake_admission(
            project_key,
            event_id,
            admission=proof,
            candidate_sha=expected.candidate_sha,
            binding=bound.binding,
        )
        if committed is False:
            raise PendingAdmissionRefused(
                "CAS_DRIFT",
                "the wake row, lease writer authority, registered manifest, "
                "reviewer channel or another wake's custody changed between the "
                "scan and the write; nothing was written",
            )
        assert proof.admitted_at is not None
        if committed == "already":
            # An overlapping identical request won the atomic commit under
            # THIS lease (Sol 6713bfdd): its record is the replay authority;
            # nothing is appended that could re-name the recognized lease.
            return PendingAdmissionOutcome(
                kind="already_reconciled",
                event_id=event_id,
                dispatch_key=proof.dispatch_key,
                input_digest=proof.input_digest,
                turn_id=expected.turn_id,
                item_id=expected.item_id,
                admitted_at=proof.admitted_at,
            )
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="wake_admission.pending_reconciled",
                    aggregate_type="wake_delivery",
                    aggregate_id=f"wake:{project_key}:{event_id}",
                    correlation_id=event_id,
                    actor="pending_wake_admissions",
                    payload={
                        "project_key": project_key,
                        "event_id": event_id,
                        "candidate_sha": expected.candidate_sha,
                        "issue_id": expected.issue_id,
                        "thread_id": expected.thread_id,
                        "generation": expected.generation,
                        "dispatch_key": proof.dispatch_key,
                        "input_digest": proof.input_digest,
                        "turn_id": proof.turn_id,
                        "item_id": proof.item_id,
                        "admitted_at": proof.admitted_at,
                        "lease_id": expected.lease_id,
                        "lease_writer_ref": bound.binding.lease_writer_ref,
                        "lease_writer_generation": (
                            bound.binding.lease_writer_generation
                        ),
                        "recorded_at": self._now().isoformat(),
                    },
                ),
            )
        return PendingAdmissionOutcome(
            kind="reconciled",
            event_id=event_id,
            dispatch_key=proof.dispatch_key,
            input_digest=proof.input_digest,
            turn_id=expected.turn_id,
            item_id=expected.item_id,
            admitted_at=proof.admitted_at,
        )

    # -- idempotent replay ----------------------------------------------

    def _already_reconciled(
        self,
        project_key: str,
        event_id: str,
        expected: PendingAdmissionExpectation,
    ) -> PendingAdmissionOutcome | None:
        row = self._database.execute(
            "SELECT state, thread_id, generation, candidate_sha, issue_id, "
            "dispatch_key, input_digest, admission_proof_json FROM wake_deliveries "
            "WHERE project_key = ? AND event_id = ?",
            (project_key, event_id),
        ).fetchone()
        if row is None or row["admission_proof_json"] is None:
            return None
        if str(row["state"]) not in ("delivered", "admitted", "completed"):
            return None
        proof = AdmissionProof.from_json(str(row["admission_proof_json"]))
        if (
            row["thread_id"] == expected.thread_id
            and row["generation"] == expected.generation
            and str(row["candidate_sha"]) == expected.candidate_sha
            and str(row["issue_id"]) == expected.issue_id
            and row["dispatch_key"] == expected.dispatch_key
            and row["input_digest"] == expected.input_digest
            and proof.dispatch_key == expected.dispatch_key
            and proof.turn_id == expected.turn_id
            and proof.item_id == expected.item_id
            and proof.admitted_at is not None
            and self._recorded_matches(project_key, event_id, expected)
        ):
            return PendingAdmissionOutcome(
                kind="already_reconciled",
                event_id=event_id,
                dispatch_key=proof.dispatch_key,
                input_digest=proof.input_digest,
                turn_id=expected.turn_id,
                item_id=expected.item_id,
                admitted_at=proof.admitted_at,
            )
        raise PendingAdmissionRefused(
            "IDENTITY_MISMATCH",
            "the row already carries an admission proof that does not bind to "
            "this identity",
        )

    def _recorded_matches(
        self, project_key: str, event_id: str, expected: PendingAdmissionExpectation
    ) -> bool:
        """Replay authority (Sol a9fc693f C01, 6713bfdd, 1ae19be1): the
        ATOMIC reconciliation's own record -- written in the same
        transaction as the proof and delivery, never the later optional
        audit marker -- must exist for the wake's CURRENT proof and match
        the supplied lease AND the complete proof/receipt identity (task,
        generation, dispatch key, input digest, turn, item). A proof this
        transition never attached, or one superseded by an ordinary
        admission after a channel replacement, is never its replay;
        routine later lifecycle of the recorded lease is tolerated."""

        recorded = self._merger.pending_reconciliation_record(project_key, event_id)
        return recorded is not None and (
            recorded.lease_id == expected.lease_id
            and recorded.thread_id == expected.thread_id
            and recorded.generation == expected.generation
            and recorded.dispatch_key == expected.dispatch_key
            and recorded.input_digest == expected.input_digest
            and recorded.turn_id == expected.turn_id
            and recorded.item_id == expected.item_id
        )

    # -- identity binding (zero writes) --------------------------------

    def _bind(
        self,
        project_key: str,
        event_id: str,
        expected: PendingAdmissionExpectation,
    ) -> _Bound:
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
                (project_key, event_id),
            ).fetchone()
            if (
                row is None
                or str(row["state"]) != "pending"
                or row["claim_token"] is not None
            ):
                raise PendingAdmissionRefused(
                    "NOT_PENDING",
                    f"no unclaimed pending wake_deliveries row for "
                    f"{project_key}/{event_id}",
                )
            if (
                str(row["candidate_sha"]) != expected.candidate_sha
                or str(row["issue_id"]) != expected.issue_id
            ):
                raise PendingAdmissionRefused(
                    "IDENTITY_MISMATCH",
                    "row candidate_sha/issue_id disagree with the expectation",
                )
            if row["admission_proof_json"] is not None:
                raise PendingAdmissionRefused(
                    "IDENTITY_MISMATCH", "the pending row already carries a proof"
                )
            if (
                row["dispatch_key"] is None
                or str(row["dispatch_key"]) != expected.dispatch_key
                or str(row["input_digest"] or "") != expected.input_digest
                or row["dispatch_thread_id"] != expected.thread_id
                or row["dispatch_generation"] != expected.generation
                or not row["dispatched_at"]
            ):
                raise PendingAdmissionRefused(
                    "RECEIPT_MISMATCH",
                    "the row's dispatch receipt does not match the expected "
                    "dispatch key, input digest, thread and generation",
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
            ):
                raise PendingAdmissionRefused(
                    "LEASE_MISMATCH",
                    f"lease {expected.lease_id!r} is not a live match for "
                    f"{project_key}/{expected.issue_id}",
                )
            writer_ref = f"{expected.thread_id}:{expected.generation}"
            if (
                canonical_writer_role(lease["writer_role"]) != REVIEWER_WRITER
                or lease["writer_ref"] != writer_ref
                or not isinstance(lease["writer_generation"], int)
            ):
                raise PendingAdmissionRefused(
                    "LEASE_MISMATCH",
                    f"lease {expected.lease_id!r} is not Sol-owned by exactly "
                    f"Reviewer task {writer_ref}",
                )
            writer_generation = int(lease["writer_generation"])

            channel = connection.execute(
                "SELECT thread_id, generation, state, contract_version "
                "FROM reviewer_channels WHERE project_key = ?",
                (project_key,),
            ).fetchone()
            if (
                channel is None
                or str(channel["thread_id"]) != expected.thread_id
                or int(channel["generation"]) != expected.generation
                or str(channel["state"]) != "ready"
            ):
                raise PendingAdmissionRefused(
                    "REVIEWER_MISMATCH",
                    f"reviewer_channels for {project_key} is not the expected "
                    "ready thread/generation",
                )

            manifest_path = Path(str(row["manifest_path"]))
            try:
                snapshot = read_manifest_snapshot(
                    manifest_path,
                    root=self._manifest_root,
                    expected_digest=str(row["manifest_digest"]),
                )
            except ManifestError as error:
                raise PendingAdmissionRefused("DIGEST_MISMATCH", str(error)) from error
            manifest = snapshot.manifest
            if (
                manifest.event_id != event_id
                or manifest.candidate_sha != expected.candidate_sha
                or expected.issue_id not in manifest.linear_issues
            ):
                raise PendingAdmissionRefused(
                    "IDENTITY_MISMATCH",
                    "manifest event_id/candidate_sha/issue disagree with the row",
                )
            for field in ("status", "base_sha", "branch"):
                if str(row[field]) != getattr(manifest, field):
                    raise PendingAdmissionRefused(
                        f"PAYLOAD_MISMATCH:{field}",
                        f"row {field} disagrees with the manifest",
                    )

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
            if channel["contract_version"] != MERGER_CONTRACT_VERSION:
                prefix = self._merger._contract_message_for(
                    expected.thread_id, expected.generation
                )
                rendered = f"{prefix}\n\n{rendered}"
            digest = wake_input_digest(rendered)
            key = wake_dispatch_key(
                project_key,
                event_id,
                expected.thread_id,
                expected.generation,
                digest,
            )
            if digest != expected.input_digest or key != expected.dispatch_key:
                raise PendingAdmissionRefused(
                    "RECEIPT_MISMATCH",
                    "the receipt is not for the input this row renders today",
                )
            return _Bound(
                event=event,
                rendered=rendered,
                dispatched_at=str(row["dispatched_at"]),
                binding=PendingAdmissionBinding(
                    lease_id=expected.lease_id,
                    lease_issue_id=expected.issue_id,
                    lease_candidate_sha=expected.candidate_sha,
                    lease_writer_role=REVIEWER_WRITER,
                    lease_writer_ref=writer_ref,
                    lease_writer_generation=writer_generation,
                    manifest_root=self._manifest_root,
                    manifest_path=str(row["manifest_path"]),
                    manifest_digest=str(row["manifest_digest"]),
                    status=str(row["status"]),
                    base_sha=str(row["base_sha"]),
                    branch=str(row["branch"]),
                ),
            )

    # -- evidence -------------------------------------------------------

    def _prove(
        self,
        project_key: str,
        event_id: str,
        expected: PendingAdmissionExpectation,
        bound: _Bound,
        transcript: ThreadTranscript | None,
    ) -> AdmissionProof:
        if transcript is None:
            raise PendingAdmissionRefused(
                "SCAN_UNCERTAIN",
                "no authoritative owner snapshot for the thread was obtained",
            )
        if transcript.thread_id != expected.thread_id:
            raise PendingAdmissionRefused(
                "SCAN_UNCERTAIN", "the owner snapshot names another thread"
            )
        if not transcript.newest_loaded:
            raise PendingAdmissionRefused(
                "SCAN_UNCERTAIN",
                "the owner snapshot's newer edge is not exhausted; the loaded "
                "history may be partial",
            )
        turns = [turn for turn in transcript.turns if turn.turn_id == expected.turn_id]
        if not turns:
            raise PendingAdmissionRefused(
                "TURN_NOT_FOUND",
                f"turn {expected.turn_id} is not in the owner's transcript",
            )
        if len(turns) != 1:
            raise PendingAdmissionRefused(
                "TURN_MISMATCH", f"turn {expected.turn_id} appears more than once"
            )
        turn = turns[0]
        if turn.thread_id is not None and turn.thread_id != expected.thread_id:
            raise PendingAdmissionRefused(
                "TURN_MISMATCH", "the named turn belongs to another thread"
            )
        if turn.status is None:
            raise PendingAdmissionRefused(
                "TURN_MISMATCH", "the named turn reports no usable status"
            )
        started = parse_admission_moment(turn.started_at)
        dispatched = parse_admission_moment(bound.dispatched_at)
        if started is None or dispatched is None:
            raise PendingAdmissionRefused(
                "TURN_MISMATCH",
                "the named turn's start time or the receipt's dispatch time "
                "cannot be interpreted",
            )
        if started < dispatched:
            raise PendingAdmissionRefused(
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
            raise PendingAdmissionRefused(
                "ITEM_NOT_FOUND",
                f"user item {expected.item_id} is not in turn {expected.turn_id}",
            )
        if len(items) != 1:
            raise PendingAdmissionRefused(
                "ITEM_AMBIGUOUS",
                f"user item {expected.item_id} is not unique in the turn",
            )
        text = items[0].text
        if text is None or text != bound.rendered:
            raise PendingAdmissionRefused(
                "INPUT_MISMATCH",
                "the named user item does not carry the complete rendered input",
            )
        assert turn.started_at is not None
        return AdmissionProof(
            kind="turn_item",
            project_key=project_key,
            event_id=event_id,
            issue_id=expected.issue_id,
            candidate_sha=expected.candidate_sha,
            thread_id=expected.thread_id,
            generation=expected.generation,
            input_digest=wake_input_digest(text),
            dispatch_key=expected.dispatch_key,
            dispatched_at=bound.dispatched_at,
            observed_at=self._now().isoformat(),
            turn_id=turn.turn_id,
            item_id=expected.item_id,
            turn_created_at=turn.started_at,
            turn_status=turn.status,
            admitted_at=turn.started_at,
        )


__all__ = [
    "OwnerTranscriptReader",
    "PendingAdmissionExpectation",
    "PendingAdmissionOutcome",
    "PendingAdmissionRefused",
    "PendingWakeAdmissions",
]
