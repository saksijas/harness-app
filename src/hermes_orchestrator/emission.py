"""Freeze-boundary candidate emission: immutable manifest plus queue wake.

INFRA-166: the Claude lead's pull request boundary becomes a real, typed
``FABLE_*`` wake. The candidate is proven from the local clone (clean tree,
feature branch head pushed to origin, base on the integration branch), the
manifest is published immutably, and the wake is delivered through the
argv-safe ``codex queue`` adapter with durable registration. Re-emitting the
same candidate is idempotent: the immutable manifest is reused and the
registered wake deduplicates.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from hermes_orchestrator.ci_window import MergeWindowExhausted, PriorMergeFailed
from hermes_orchestrator.codex_queue import QueueDeliveryResult
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.git import GitError, GitRunner
from hermes_orchestrator.manifests import (
    CANDIDATE_READY,
    MANIFEST_VERSION,
    WAKE_STATUSES,
    CandidateManifest,
    ManifestError,
    WakeEvent,
    canonical_wake_status,
    manifest_digest_for,
    minted_wake_status,
    read_manifest,
    wake_event_for,
    wake_event_id_prefix,
    write_manifest,
)
from hermes_orchestrator.review_drift import DriftVerdict
from hermes_orchestrator.review_intake import (
    AggregateAuthorityRequired,
    CandidateRejected,
    EnqueueWait,
    OpenPullRequestOccupied,
    PullRequestMergeabilityUnknown,
    StackBaseUnproven,
    enqueue_wait_for,
)
from hermes_orchestrator.role_packages import (
    PROVENANCE_MISSING,
    REQUIRED_IMPLEMENTER_PROVENANCE,
    AttributionContextResolver,
    ProvenanceBlocker,
    RolePackageStore,
    policy_hash,
)
from hermes_orchestrator.verdicts import CorrectionPacket
from hermes_orchestrator.writer_roles import (
    BUILDER_WRITER,
    REVIEWER_WRITER,
    canonical_writer_role,
)


class _DriftHintedWakeEvent:
    """A ``WakeEvent`` view whose rendered text also carries an
    administrative-drift hint (INFRA-200).

    Mirrors ``codex_merger._PrefixedWakeEvent`` exactly: every field the
    delivery path reads (status, issue_id, candidate_sha, base_sha,
    manifest_path, event_id, manifest_digest) is forwarded unchanged to
    the wrapped event via ``__getattr__``, so this is transparent to
    ``codex_queue.CodexQueueDelivery.deliver``, ``register_wake``,
    manifest verification, and every other consumer -- the wake's
    content-addressed identity is never touched. Only :meth:`render`
    differs, appending one trailing advisory line to whatever the
    wrapped event already renders; nothing sends a second turn for it.
    """

    __slots__ = ("_hint", "_inner")

    def __init__(self, inner: WakeEvent, hint: str) -> None:
        self._inner = inner
        self._hint = hint

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def render(self, generation: int) -> str:
        return f"{self._inner.render(generation)}\n{self._hint}"


def wake_event_with_drift_hint(
    event: WakeEvent, drift: DriftVerdict | None
) -> WakeEvent:
    """Append the administrative-drift hint to ``event``'s rendered text.

    INFRA-200: ``drift`` -- ``review_intake.AdmittedCandidate.drift`` --
    is purely advisory (see ``review_drift.py``). ``None`` (no drift
    source configured, or nothing to compare against) and a
    ``"semantic"`` verdict both deliver ``event`` completely unwrapped:
    Sol gets no scoping hint and reviews the full diff exactly as before
    this hint existed. Only an ``"administrative"`` verdict wraps the
    event, appending one trailing line; every field a delivery or
    admission path reads -- manifest digest, candidate SHA, event id,
    status, issue id, base SHA -- is forwarded unchanged (see
    :class:`_DriftHintedWakeEvent`), so the wake's content-addressed
    identity and everything durably recorded from it are byte-identical
    with and without the hint.
    """

    if drift is None or drift.kind == "semantic":
        return event
    hint = (
        f"drift: administrative — {drift.reason}; scope replay to the "
        "changed paths, identity checks unchanged"
    )
    return _DriftHintedWakeEvent(event, hint)  # type: ignore[return-value]


@dataclass(frozen=True, slots=True)
class FreezeFacts:
    """The proven identity of one candidate at the freeze boundary."""

    head: str
    branch: str
    base: str
    changed_files: tuple[str, ...]


def run_freeze_gate(
    run: Callable[..., str],
    project: ProjectConfig,
    *,
    expect_pushed: bool,
) -> FreezeFacts:
    """The one mandatory candidate gate, shared by every publisher.

    ``run(*git_args) -> stdout`` must raise :class:`EmissionBlocked`
    on git failure. With ``expect_pushed=False`` the gate proves
    everything provable before a push (clean tree, a real feature
    branch, the integration base, a non-empty diff); with
    ``expect_pushed=True`` it additionally proves the local HEAD is
    the exact pushed branch head. The candidate emitter and the
    reviewer-fix helper both invoke this same gate — there is no
    second copy to drift.
    """

    if run("status", "--porcelain").strip():
        raise EmissionBlocked("working tree is not clean at the freeze boundary")
    head = run("rev-parse", "HEAD").strip()
    branch = run("rev-parse", "--abbrev-ref", "HEAD").strip()
    if _SHA_PATTERN.match(head) is None:
        raise EmissionBlocked("HEAD is not a full commit sha")
    if branch in ("HEAD", "", project.integration_branch):
        raise EmissionBlocked("candidate must be on a pushed feature branch")
    run("fetch", "--", "origin", project.integration_branch)
    run("fetch", "--", "origin", branch)
    if expect_pushed:
        remote_head = run("rev-parse", f"origin/{branch}").strip()
        if remote_head != head:
            raise EmissionBlocked("local HEAD is not the pushed branch head")
    base = run(
        "merge-base", "HEAD", f"origin/{project.integration_branch}"
    ).strip()
    if _SHA_PATTERN.match(base) is None:
        raise EmissionBlocked("could not determine the integration base")
    changed = tuple(
        line
        for line in run("diff", "--name-only", base, head).splitlines()
        if line.strip()
    )
    if not changed:
        raise EmissionBlocked("candidate has no changes against its base")
    return FreezeFacts(head=head, branch=branch, base=base, changed_files=changed)

_SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")


class WakeDeliverer(Protocol):
    """The queue delivery boundary (``codex queue`` only)."""

    async def deliver(
        self, project_key: str, event: WakeEvent
    ) -> QueueDeliveryResult: ...


class IntakeGatePort(Protocol):
    """The QUEUE ADMISSION intake port (INFRA-372).

    ``validate`` is the ONLY method every gate double and every legacy
    composition must expose. A gate that also exposes ``validate_enqueue``
    -- production's ``review_intake.CompositeIntakeGate`` does -- is asked
    that narrower question instead (see :meth:`CandidateEmitter._intake`);
    it is never required, so a bare double that raises from ``validate``
    alone (a genuinely blocking case -- two open pull requests, an
    unrelated occupied slot, a malformed own-PR) keeps refusing exactly
    as it always has.
    """

    def validate(self, project_key: str, candidate: CandidateManifest) -> None: ...

    def validate_enqueue(
        self, project_key: str, candidate: CandidateManifest
    ) -> None: ...


#: INFRA-358 correction 362ca8b2 P1: proves the EXPLICIT parent
#: correction a resubmission implements, at the submission boundary.
#: Called as ``(project_key, issue_id, branch, candidate_sha,
#: correction_id)`` and returns the canonical binding mapping to seal
#: into the manifest, or ``None`` when there is nothing to bind. Raises
#: ``lead_outbox.CorrectionBindingRefused`` (a typed, zero-write
#: refusal) for a required, absent, foreign, inactive or stale binding.
#: Left unwired, a caller that never resubmits after a correction
#: behaves exactly as before.
CorrectionBindingProver = Callable[
    [str, str, str, str, str | None], Mapping[str, str] | None
]

#: INFRA-358 correction 34ca2cd4 P1: durably RESERVE the proven parent
#: correction for this exact replacement candidate, in its own
#: ``BEGIN IMMEDIATE`` transaction, BEFORE any irreversible handoff side
#: effect. Called as ``(binding, candidate_sha, replacement_event_id)``
#: and returns the replacement event id that is now reserved -- the one
#: the reservation names, which a replay reuses so the retry converges
#: on one manifest and one wake. Raises
#: ``lead_outbox.CorrectionBindingRefused`` (typed, zero-write) when a
#: DIFFERENT replacement already holds the correction.
class ReservedCorrection(Protocol):
    """What a wired reservation port may return instead of a bare event
    id (INFRA-358 correction 07d8cd8b): the replacement event id the
    reservation names, plus the reservation's OWN journaled event id and
    epoch. ``lead_outbox.CorrectionReservation`` satisfies it. The emitter
    binds every later custody proof to that exact originating reservation
    event, so a fixed-clock re-reservation of the same candidate and
    replacement event under a later epoch (an ABA change) can never
    authorize custody for the withdrawn epoch."""

    replacement_event_id: str
    event_id: str
    epoch: int


CorrectionBindingReserver = Callable[
    [Mapping[str, str], str, str], "str | ReservedCorrection"
]
#: INFRA-358 correction 07d8cd8b: ``(binding, candidate_sha,
#: replacement_event_id) -> bool`` -- whether the correction's CURRENT
#: active reservation still names exactly this candidate and event.
#: Re-proven by :meth:`CandidateEmitter.emit` right after the manifest
#: step and before any intake, provenance, custody or wake effect, so a
#: pre-registration withdrawal that landed between the reservation and
#: the manifest write can never leave a late orphan behind.
CorrectionReservationProver = Callable[[Mapping[str, str], str, str], bool]
#: INFRA-358 correction 07d8cd8b (Merger finding on 2e1de25): ``(binding,
#: candidate_sha, replacement_event_id) -> None`` -- the receipt-specific,
#: lock-ordered manifest cleanup the emitter delegates to when its
#: reservation re-proof says "withdrawn". The emitter itself NEVER
#: unlinks: its re-proof is an unlocked read, and a later epoch for the
#: same candidate and event can reserve between that read and any
#: delete, so only a cleanup that re-reads liveness under ``BEGIN
#: IMMEDIATE`` (``CandidateWithdrawal.converge_withdrawn_manifest``) may
#: decide whether the file is an orphan or that epoch's live manifest.
CorrectionWithdrawalCleanup = Callable[[Mapping[str, str], str, str], None]
#: INFRA-358 correction 07d8cd8b (Merger finding, true -> continue race):
#: ``(connection, binding, candidate_sha, replacement_event_id,
#: reservation_event_id) -> bool`` -- the reservation proof evaluated on a
#: caller-supplied open ``BEGIN IMMEDIATE`` connection, bound to the EXACT
#: originating reservation event (``reservation_event_id``, which encodes
#: the epoch) when the reservation port supplied one. The emitter hands
#: it to the lease transfer as its transaction-local guard, so the proof
#: is ATOMIC with the fable -> sol custody mutation: a withdrawal that
#: committed after an earlier unlocked read cannot be overtaken, and a
#: later epoch's re-reservation of the same candidate and event is not
#: this epoch's authority.
CorrectionReservationProverIn = Callable[
    [Any, Mapping[str, str], str, str, "str | None"], bool
]


class _ProvenancePartialInBoundary(Exception):
    """Unwinds the handoff boundary transaction when the provenance
    captured on it is partial: custody must not move, and the partial
    row is re-recorded standalone afterwards as immutable evidence."""

    def __init__(self, blocker: ProvenanceBlocker) -> None:
        super().__init__(blocker.reason_code)
        self.blocker = blocker


class ReservationWithdrawn(Exception):
    """Raised by the emitter's transaction-local transfer guard when the
    originating reservation no longer holds; unwinds the transfer
    transaction with custody untouched."""


class CorrectionSinkPort(Protocol):
    def deliver(
        self,
        issue_id: str,
        packets: tuple[CorrectionPacket, ...],
        *,
        source: str = ...,
    ) -> object: ...


class EmissionBlocked(RuntimeError):
    """The local clone is not at a valid immutable freeze boundary."""


class LeaseRow(Protocol):
    """The exact ``worktree_leases`` (migration 0018) columns L5 reads."""

    lease_id: str
    project_key: str
    issue_id: str
    path: str
    branch: str
    checkpoint_sha: str | None


class LeaseReaderPort(Protocol):
    """Read access to live worktree leases, matching ``WorktreeLeases``."""

    def active(self, project_key: str | None = None) -> tuple[LeaseRow, ...]: ...


class DurableWakePort(Protocol):
    """Read access to the durable wake registry (``wake_deliveries``).

    A manifest file surviving on disk is never sufficient evidence of a
    real publication by itself -- INFRA-219 L5 requires a matching
    durable wake row for the exact event before a stale file left over
    from a wrong-SHA publication can ever be adopted as a reused
    manifest.
    """

    def exists(self, project_key: str, event_id: str) -> bool: ...

    def waiting_event_id(
        self,
        project_key: str,
        *,
        issue_id: str,
        status: str,
        candidate_sha: str,
        base_sha: str,
        branch: str,
    ) -> str | None:
        """INFRA-404: the event id of this exact candidate's wake while it
        is still waiting in the queue (``pending``/``claimed``), else
        ``None``. Optional: an adapter without it keeps minting a fresh
        event per submit."""
        ...


class LeaseWriterSnapshot(Protocol):
    """The exact ``worktree_leases`` writer columns (migration 0063)."""

    writer_role: str
    writer_ref: str | None
    writer_generation: int
    submitted_candidate_sha: str | None


class LeaseWriterTransferPort(LeaseReaderPort, Protocol):
    """Read the live lease's writer identity and transfer its custody.

    INFRA-222: the immutable review artifact is the recorded candidate
    SHA; the worktree is an operational resource whose exclusive writer
    may change. ``WorktreeLeases`` (migration 0063) satisfies this in
    full -- ``active`` (inherited from :class:`LeaseReaderPort`) is what
    :func:`resolve_lane` already reads, ``get`` answers the current
    writer role/ref/generation and recorded candidate sha, and
    ``transfer_writer`` is the generation-keyed compare-and-swap that
    moves custody. Every refusal is expected to raise -- the exact
    exception type is never inspected here, only caught and translated
    to :class:`EmissionBlocked`.
    """

    def get(self, lease_id: str) -> LeaseWriterSnapshot: ...

    def transfer_writer(
        self,
        lease_id: str,
        *,
        expected_writer_role: str,
        expected_writer_ref: str | None,
        to_writer_role: str,
        to_writer_ref: str | None,
        observed_head: str,
        tree_clean: bool,
        submitted_candidate_sha: str | None = None,
        guard: Callable[[Any], bool] | None = None,
    ) -> object: ...

    def prove_writer(
        self,
        lease_id: str,
        *,
        expected_writer_role: str,
        submitted_candidate_sha: str | None,
        guard: Callable[[Any], bool] | None = None,
    ) -> object: ...


@dataclass(frozen=True, slots=True)
class ResolvedLane:
    """The one publishable lane for an issue: its live worktree lease.

    INFRA-219 L5: publication is explicitly targeted to ONE admitted
    issue lane and must derive branch, HEAD, and changed files from
    that lane's bound worktree -- never from whichever checkout the
    coordinating lead happens to occupy. This is the frozen, proven
    binding :meth:`CandidateEmitter.emit` freezes against.
    """

    lease_id: str
    project_key: str
    issue_id: str
    path: Path
    branch: str
    expected_head: str | None


def resolve_lane(
    leases: LeaseReaderPort, project_key: str, issue_id: str
) -> ResolvedLane:
    """Resolve the ONE live worktree lease bound to ``issue_id``.

    INFRA-219 L5 anchor: ``worktree_leases`` (migration 0018) already
    binds (project_key, issue_id, repo_path, path, branch) per lease,
    with a unique live-path index; a live lease is any row whose
    ``state`` is not ``'reclaimed'``, exactly what
    :meth:`WorktreeLeases.active` already returns. This is the read
    boundary that lets ``candidate-ready`` freeze the requested issue's
    OWN worktree instead of whatever checkout the lead currently
    occupies -- the reproduced defect (INFRA-218 manifest frozen at
    ``feature/infra-217``'s head). Fails closed, before any manifest
    write or wake, when no live lease binds the issue or when more
    than one does: an unresolvable lane is exactly the hazard this
    closes, never a case to guess through.
    """

    live = tuple(
        lease for lease in leases.active(project_key) if lease.issue_id == issue_id
    )
    if not live:
        raise EmissionBlocked(
            f"no live worktree lease binds issue {issue_id!r} in project "
            f"{project_key!r} -- candidate publication refuses to freeze "
            "an unbound checkout"
        )
    if len(live) > 1:
        raise EmissionBlocked(
            f"issue {issue_id!r} in project {project_key!r} has "
            f"{len(live)} live worktree leases -- publication cannot "
            "resolve one unambiguous lane"
        )
    lease = live[0]
    return ResolvedLane(
        lease_id=lease.lease_id,
        project_key=lease.project_key,
        issue_id=lease.issue_id,
        path=Path(lease.path),
        branch=lease.branch,
        expected_head=lease.checkpoint_sha,
    )


class ImplementerSeatResolver(Protocol):
    """Resolve the producing implementer seat for one issue, at THIS
    exact moment (INFRA-215, operator comment 295da57e).

    Returns ``(seat_id, generation)`` -- the live development cell's
    worker-binding identity (``work_claims.WorkClaims.active_for_issue``
    joined with ``work_claims.WorkerBindings.active_for_cell``; the
    same ``(cell_id, generation)`` shape ``cells.SeatPackageBinder.bind_seat``
    already binds a package snapshot to) -- or ``None`` when no live
    binding can be resolved. ``CandidateEmitter`` has no handle on
    ``WorkClaims``/``WorkerBindings`` itself; wiring a real resolver
    here (``merge_flow.py``, out of this module's edit boundary) is a
    documented follow-up. Left unwired, provenance capture simply
    records no implementer identity -- never blocking emission, never
    fabricating one.
    """

    def __call__(self, project_key: str, issue_id: str) -> tuple[str, int] | None: ...


#: INFRA-404: intake outcomes that REGISTER the candidate. Each is a
#: pull-request-slot wait owned by the Reviewer's release/publication
#: step; the candidate gets exactly the rows an unblocked (``clear``)
#: candidate gets, and ``candidate submit`` reports success.
QUEUED_INTAKE_OUTCOMES = frozenset(
    {"queued_open_pull_request", "queued_mergeability_unknown"}
)


@dataclass(frozen=True, slots=True)
class EmissionResult:
    """One emitted candidate: its wake, manifest path, and delivery."""

    event: WakeEvent
    manifest_path: Path
    delivery: QueueDeliveryResult
    reused_manifest: bool
    intake: str = "clear"
    intake_reason: str = ""
    #: INFRA-404: the pull request a queued slot wait names (the
    #: occupying pull request, or the candidate's own whose mergeability
    #: is uncomputed); ``None`` for every other outcome.
    intake_pr_number: int | None = None
    #: INFRA-404: with more than one pull request open, the numbers the
    #: Coordinator is asked to close; empty otherwise.
    stray_pr_numbers: tuple[int, ...] = ()
    #: INFRA-293: the typed provenance blocker when admission was refused
    #: because the candidate's immutable implementer identity is partial
    #: or missing; ``None`` for an admitted candidate.
    blocker: ProvenanceBlocker | None = None


class CandidateEmitter:
    """Publish one immutable candidate and wake the project's Merger."""

    def __init__(
        self,
        *,
        projects: Mapping[str, ProjectConfig],
        git: GitRunner,
        manifest_root: Path,
        delivery: WakeDeliverer,
        now: Callable[[], datetime] | None = None,
        intake_gate: IntakeGatePort | None = None,
        lead: CorrectionSinkPort | None = None,
        issue_for_failure: Callable[[str, str], str | None] | None = None,
        durable_wake: DurableWakePort | None = None,
        lease_transfer: LeaseWriterTransferPort | None = None,
        reviewer_ref: Callable[[str], str | None] | None = None,
        provenance_store: RolePackageStore | None = None,
        implementer_seat: ImplementerSeatResolver | None = None,
        attribution_context: AttributionContextResolver | None = None,
        correction_binding: CorrectionBindingProver | None = None,
        reserve_correction: CorrectionBindingReserver | None = None,
        reservation_held: CorrectionReservationProver | None = None,
        withdrawn_cleanup: CorrectionWithdrawalCleanup | None = None,
        reservation_held_in: CorrectionReservationProverIn | None = None,
    ) -> None:
        self._projects = dict(projects)
        self._git = git
        self._manifest_root = manifest_root
        self._delivery = delivery
        self._now = now or (lambda: datetime.now(UTC))
        self._intake_gate = intake_gate
        self._lead = lead
        self._issue_for_failure = issue_for_failure
        # INFRA-219 L5: when wired, a manifest file surviving on disk is
        # never adopted for reuse without a matching durable wake row for
        # the exact event -- a stale file from a wrong-SHA publication
        # (the reproduced defect) can never be reused. Optional so a
        # caller that has not wired the durable wake registry keeps
        # today's behavior rather than being forced to change at once.
        self._durable_wake = durable_wake
        # INFRA-222: when wired, the resolved lane's worktree-lease
        # writer is handed from fable to sol, atomically, right after the
        # candidate is proven and before the Merger is ever woken --
        # optional so a caller that has not wired the lease-transfer port
        # (or that never resolves a lane) keeps today's behavior exactly.
        self._lease_transfer = lease_transfer
        # project_key -> the bound Sol reviewer's thread/generation
        # identity, recorded on the lease as ``writer_ref`` purely for
        # operator visibility; never read back or compared by this class.
        self._reviewer_ref = reviewer_ref
        # INFRA-215 (operator comment 295da57e): when wired, the
        # candidate's producer identity is captured PROSPECTIVELY, right
        # here at emission, rather than inferred later at review time
        # from whatever configuration happens to be live by then.
        # ``provenance_store`` persists the capture; ``implementer_seat``
        # resolves the producing development cell's worker-binding
        # identity (see :class:`ImplementerSeatResolver`);
        # ``attribution_context`` -- the SAME :type:`AttributionContextResolver`
        # shape and (in production) the SAME source ``ReviewService.
        # attribution`` already draws from -- supplies the emitting
        # runtime's software revision, live policy, and experiment
        # cohort FOR THIS CANDIDATE'S OWN PROJECT: it is always called
        # as ``attribution_context(project_key)``, never with zero
        # arguments, so one instance built once (``merge_flow.
        # build_merge_flow``) and shared across every configured
        # project always resolves the calling candidate's own project's
        # cohort. A caller with a genuinely project-less legacy source
        # adapts it explicitly with a closure that ignores the argument
        # (``lambda project_key: legacy_zero_arg_source()``). All three
        # default to ``None``; left unwired, capture simply never
        # produces a ``'captured'`` row (every field it would supply
        # reads ``None``), matching today's behavior exactly.
        self._provenance_store = provenance_store
        self._implementer_seat = implementer_seat
        self._attribution_context = attribution_context
        # INFRA-358 correction 362ca8b2 P1: the parent-correction prover
        # (see :data:`CorrectionBindingProver`). Wired in
        # ``merge_flow.build_merge_flow``; when wired, a resubmission
        # for an issue with an unresolved correction MUST name it and
        # every publication seals the proven binding into its manifest.
        self._correction_binding = correction_binding
        # INFRA-358 correction 34ca2cd4 P1: the durable reservation
        # (see :data:`CorrectionBindingReserver`). Wired in
        # ``merge_flow.build_merge_flow`` alongside the prover; when
        # wired, a bound resubmission holds the correction durably
        # before this method writes a manifest, captures provenance or
        # hands the writer lease to Sol.
        self._reserve_correction = reserve_correction
        self._reservation_held = reservation_held
        self._withdrawn_cleanup = withdrawn_cleanup
        self._reservation_held_in = reservation_held_in

    async def emit(
        self,
        project_key: str,
        issue_id: str,
        *,
        verification: tuple[tuple[str, str], ...],
        blockers: tuple[str, ...] = (),
        status: str = CANDIDATE_READY,
        lead_checkout: Path | None = None,
        resolved_lane: ResolvedLane | None = None,
        correction_id: str | None = None,
    ) -> EmissionResult:
        project = self._projects.get(project_key)
        if project is None:
            raise EmissionBlocked(f"unknown project {project_key!r}")
        if status not in WAKE_STATUSES:
            raise EmissionBlocked(f"unknown wake status {status!r}")
        # INFRA-400: either spelling is accepted from the caller; a fresh
        # manifest is written with this runtime's spelling, and a replay
        # below reuses the sealed manifest (and its spelling) unchanged.
        status = minted_wake_status(status)
        if not verification:
            raise EmissionBlocked("a candidate requires recorded verification")
        # INFRA-358 correction 362ca8b2 P1: a caller that names a parent
        # correction on an emitter with no prover wired is refused HERE,
        # before the freeze boundary and before any git work -- the
        # binding could otherwise be silently dropped and the correction
        # would keep its Builder execution slot forever.
        if correction_id is not None and self._correction_binding is None:
            raise EmissionBlocked(
                "this emitter has no correction-binding prover wired, so "
                f"--correction {correction_id!r} cannot be proven"
            )
        # INFRA-219 L5: a resolved lane -- the requested issue's OWN live
        # worktree lease -- is the targeted publication boundary and
        # replaces "whatever checkout the lead currently occupies" as the
        # default source of branch/HEAD/changed files. This is exactly
        # the reproduced defect: `candidate-ready INFRA-218` froze
        # `lead_checkout` (the lead's own, unrelated, checkout) instead
        # of INFRA-218's bound worktree. When a resolved lane is
        # supplied it wins outright -- `lead_checkout` is never
        # consulted -- so a lead sitting in the wrong lane's checkout can
        # never again leak into the frozen candidate.
        if resolved_lane is not None and (
            resolved_lane.project_key != project_key
            or resolved_lane.issue_id != issue_id
        ):
            raise EmissionBlocked(
                "resolved lane identity does not match the requested "
                f"candidate ({project_key!r}, {issue_id!r})"
            )
        # The durable project path stays anchored to the stable primary
        # checkout, so the candidate branch usually lives in the lead's
        # own linked worktree. The freeze boundary is that checkout —
        # but only after its git common dir proves it belongs to this
        # exact project repository; a foreign checkout is refused before
        # any freeze check runs.
        repo = project.repo_path
        checkout = resolved_lane.path if resolved_lane is not None else lead_checkout
        if checkout is not None and Path(checkout).resolve() != repo.resolve():
            claimed = self._run(
                Path(checkout),
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ).strip()
            anchor = self._run(
                repo,
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ).strip()
            if claimed != anchor:
                raise EmissionBlocked(
                    "the candidate checkout does not belong to the "
                    "project repository"
                )
            repo = Path(checkout)
        if resolved_lane is not None:
            # The lease row's path is a durable claim, not yet proven --
            # confirm the worktree git itself reports is the exact
            # checkout the lease names before freezing anything from it.
            toplevel = self._run(
                repo,
                "rev-parse",
                "--path-format=absolute",
                "--show-toplevel",
            ).strip()
            if Path(toplevel).resolve() != resolved_lane.path.resolve():
                raise EmissionBlocked(
                    "the resolved worktree lease path disagrees with the "
                    "checkout actually frozen"
                )
        facts = run_freeze_gate(
            lambda *args: self._run(repo, *args),
            project,
            expect_pushed=True,
        )
        head, branch = facts.head, facts.branch
        base, changed = facts.base, facts.changed_files
        if resolved_lane is not None:
            if branch != resolved_lane.branch:
                raise EmissionBlocked(
                    f"resolved lease branch {resolved_lane.branch!r} "
                    f"disagrees with the frozen branch {branch!r}"
                )
            if (
                resolved_lane.expected_head is not None
                and head != resolved_lane.expected_head
            ):
                raise EmissionBlocked(
                    "frozen HEAD disagrees with the resolved lease's "
                    "expected head"
                )
        # A fresh event per freeze boundary: a deferred candidate must be
        # re-woken as a new event, and the durable wake registry deduplicates
        # by candidate identity, so re-emission is always safe.
        stamp = self._now().astimezone(UTC).strftime("%Y%m%dT%H%M%S")
        # INFRA-400: the prefix names the role-neutral wake kind
        # (``candidate_ready``), not the model the Builder once ran on.
        prefix = wake_event_id_prefix(status)
        event_id = f"{prefix}-{issue_id.lower()}-{head[:12]}-{stamp}"
        # INFRA-404: a Builder resubmitting a candidate that is ALREADY
        # waiting in the Reviewer's queue replays that wake's own event
        # rather than minting a new one from the wall clock -- so the
        # resubmit converges on the ONE wake row and the ONE manifest
        # (no ``duplicate_pending``, no orphan manifest file).
        waiting_event_id = getattr(self._durable_wake, "waiting_event_id", None)
        if waiting_event_id is not None:
            event_id = (
                waiting_event_id(
                    project_key,
                    issue_id=issue_id,
                    status=status,
                    candidate_sha=head,
                    base_sha=base,
                    branch=branch,
                )
                or event_id
            )
        # INFRA-358 correction 362ca8b2 P1: prove the explicit parent
        # correction BEFORE the manifest is built, so the binding is
        # sealed into its digest and so a required/absent/foreign/stale
        # binding refuses with zero writes -- no manifest file, no
        # provenance row, no lease hand-over, no wake.
        correction_binding: Mapping[str, str] | None = None
        if self._correction_binding is not None:
            correction_binding = self._correction_binding(
                project_key, issue_id, branch, head, correction_id
            )
        # INFRA-358 correction 34ca2cd4 P1: the durable compare-and-set,
        # in its own ``BEGIN IMMEDIATE`` transaction, AFTER the pure
        # proof above and BEFORE the manifest write, the provenance
        # capture and the fable->sol writer-lease transfer below. Two
        # replacement candidates that both PROVE the same active
        # correction can no longer both publish: exactly one reserves
        # it, and the loser raises ``CorrectionBindingRefused``
        # (``correction_binding_competing``) here, with no manifest, no
        # provenance row, no custody transfer and no wake. A replay of
        # the same candidate reuses the event id it reserved, so the
        # retry converges on ONE manifest and ONE wake.
        reservation_event_id: str | None = None
        if correction_binding is not None and self._reserve_correction is not None:
            reserved = self._reserve_correction(correction_binding, head, event_id)
            if isinstance(reserved, str):
                event_id = reserved
            else:
                # INFRA-358 correction 07d8cd8b: the reservation's OWN
                # journaled event id (it encodes the epoch) is what every
                # later custody proof is bound to -- never merely "some
                # reservation names this candidate and event".
                event_id = str(reserved.replacement_event_id)
                reservation_event_id = str(reserved.event_id)
        manifest = CandidateManifest(
            manifest_version=MANIFEST_VERSION,
            event_id=event_id,
            status=status,
            candidate_sha=head,
            base_sha=base,
            branch=branch,
            linear_issues=(issue_id,),
            changed_files=changed,
            # Advisory pass-through (operator directive, 2026-08-30):
            # verification entries are recorded exactly as supplied —
            # Sol and CI own verification, admission does not.
            verification=verification,
            blockers=blockers,
            created_at=self._now().astimezone(UTC).isoformat(),
            correction_binding=correction_binding,
        )
        reused = False
        try:
            path = write_manifest(self._manifest_root, manifest, head_sha=head)
        except ManifestError as error:
            if "immutable" not in str(error):
                raise EmissionBlocked(str(error)) from error
            path = self._manifest_root / f"{event_id}.json"
            existing = read_manifest(path, root=self._manifest_root)
            if (
                existing.candidate_sha != head
                or existing.base_sha != base
                or existing.branch != branch
                # INFRA-400: a candidate recorded under the other
                # spelling of the same status is the same identity.
                or canonical_wake_status(existing.status)
                != canonical_wake_status(status)
            ):
                raise EmissionBlocked(
                    "an immutable manifest already exists for this event with "
                    "a different candidate identity"
                ) from error
            # INFRA-219 L5: a manifest file on disk is never eligible for
            # reuse without a matching durable wake row for this exact
            # event -- a stale file surviving from a wrong-SHA
            # publication (the reproduced defect's leftover artifact)
            # must never be silently adopted.
            #
            # INFRA-358 correction 87a3de02 P1: that rule alone
            # permanently stuck a corrected candidate replayed after a
            # deferred/blocked intake -- ``_reserve_correction`` above
            # forces this same ``event_id`` for every replay of the SAME
            # reserved candidate, ``write_manifest`` above then always
            # collides on that name, and emit() never reaches the
            # delivery await for a deferred/blocked candidate, so no
            # durable wake row can exist yet. The L5 rule is safe to
            # relax, but ONLY for exactly this candidate's own
            # publication: the reservation is a compare-and-set keyed on
            # the correction id (at most one candidate ever holds it and
            # names this event id for it), and the manifest's sealed
            # ``correction_binding`` -- all seven fields: correctionId,
            # reviewedSha, payloadSha256, projectKey, issueId, branch,
            # replacementCandidateSha, with replacementCandidateSha
            # sealing this candidate's own head sha -- proves which
            # candidate actually reserved it. So when THIS candidate also
            # proved and reserved a binding (``correction_binding`` is
            # not None) and it is byte-for-byte equal to the manifest's
            # own sealed binding, the manifest can only be this exact
            # candidate's own prior (or concurrently replayed)
            # publication -- adopt it with no durable wake required, so
            # a replay converges on one manifest and one wake instead of
            # being stuck forever with the reservation held and nothing
            # able to reuse or replace it. Every other case is unchanged:
            # a candidate with no binding of its own, or a manifest whose
            # sealed binding names a different correction or a different
            # candidate, still requires the durable wake row, and a
            # stale or foreign manifest still refuses exactly as before.
            own_reserved_manifest = (
                correction_binding is not None
                and existing.correction_binding is not None
                and dict(existing.correction_binding) == dict(correction_binding)
            )
            if (
                not own_reserved_manifest
                and self._durable_wake is not None
                and not self._durable_wake.exists(project_key, event_id)
            ):
                raise EmissionBlocked(
                    "a manifest file exists for this event with no "
                    "matching durable wake -- a stale manifest is never "
                    "eligible for reuse"
                ) from error
            manifest = existing
            reused = True
        event = wake_event_for(
            manifest, path, reservation_event_id=reservation_event_id
        )
        assert event.manifest_digest == manifest_digest_for(manifest)
        # INFRA-358 correction 07d8cd8b: fence late publication. A
        # pre-registration withdrawal can commit between this
        # candidate's reservation and the manifest step above; without
        # this re-proof the emitter would go on to capture provenance,
        # hand the writer lease to Sol and register a wake for a
        # candidate that is already withdrawn, and the file just written
        # would be an orphan no withdrawal receipt addresses. The
        # reservation is re-read here, after the file exists and before
        # any further effect: if it no longer names this candidate and
        # event, the submission refuses typed. The file is NOT unlinked
        # here (Merger finding on 2e1de25): this re-proof is an unlocked
        # read, and a later epoch for the same candidate and event can
        # reserve between it and a delete -- the file would then be that
        # epoch's live manifest. Cleanup is delegated to the withdrawal
        # receipt's own lock-ordered convergence
        # (``CandidateWithdrawal.converge_withdrawn_manifest``), which
        # re-reads liveness under ``BEGIN IMMEDIATE`` and retains a live
        # later epoch's file; a composition without that port leaves the
        # file to the withdrawal's own replay sweep.
        if (
            correction_binding is not None
            and self._reservation_held is not None
            and not self._reservation_held(correction_binding, head, event_id)
        ):
            if self._withdrawn_cleanup is not None:
                self._withdrawn_cleanup(correction_binding, head, event_id)
            raise EmissionBlocked(
                "the correction reservation for this candidate was withdrawn "
                "during submission; no provenance row, custody transfer or "
                "wake was left behind and the manifest is converged by the "
                "withdrawal's own receipt -- submit again to reserve afresh"
            )
        # The durable intake boundary runs BEFORE the Merger is woken: CI
        # reconciliation is bound to this event, so the turn-time gate
        # replays the same decision with zero CI calls, and a deferred or
        # blocked candidate never triggers a review turn.
        slot_wait: list[EnqueueWait] = []
        intake, intake_reason = self._intake(
            project_key, issue_id, manifest, slot_wait=slot_wait
        )
        if intake != "clear" and intake not in QUEUED_INTAKE_OUTCOMES:
            return EmissionResult(
                event=event,
                manifest_path=path,
                delivery=QueueDeliveryResult(
                    delivered=False,
                    attempts=0,
                    thread_id=None,
                    generation=None,
                    reason=f"intake_{intake}",
                ),
                reused_manifest=reused,
                intake=intake,
                intake_reason=intake_reason,
            )
        # INFRA-215 (operator comment 295da57e; Sol correction on this
        # packet): capture this candidate's producer identity
        # PROSPECTIVELY, now -- right after the manifest is durably
        # registered (``write_manifest``/reuse above) but STRICTLY BEFORE
        # the writer hand-over and the delivery await below. ``await
        # self._delivery.deliver(...)`` yields control back to the event
        # loop; anything concurrent with it (a seat rotation, a
        # reviewer-channel rebind, a package re-resolution) could
        # otherwise change what the implementer-seat resolver, the
        # reviewer ref, or the package store would report by the time
        # delivery returns, so every producer/reviewer/package/revision
        # input is resolved and persisted here, BEFORE that await, and
        # never re-read after it. The persisted row therefore always
        # describes the exact candidate that was frozen, not whatever was
        # true a moment later. The write itself is never fabricated: a
        # partial row is recorded durably as evidence.
        if self._lease_transfer is not None and resolved_lane is not None:
            # INFRA-358 correction 07d8cd8b (consolidated boundary): ONE
            # owning transaction for every post-manifest database effect
            # of a fresh or replayed handoff -- the epoch-exact proof of
            # the originating reservation, the prospective provenance
            # capture, its completeness gate, and the custody transfer
            # (or, on replay, the custody re-proof) -- so none of them can
            # be durable for a candidate whose reservation was withdrawn.
            blocker = self._handoff_boundary(
                resolved_lane,
                project_key=project_key,
                issue_id=issue_id,
                candidate_sha=head,
                event_id=manifest.event_id,
                correction_binding=correction_binding,
                reservation_event_id=reservation_event_id,
            )
        else:
            # No worktree lane is bound (a composition without custody):
            # the legacy prospective capture, standalone.
            self._capture_provenance(
                project_key=project_key,
                issue_id=issue_id,
                candidate_sha=head,
                event_id=manifest.event_id,
            )
            blocker = self._provenance_blocker(
                project_key=project_key, issue_id=issue_id, candidate_sha=head
            )
        # INFRA-293: admission fails closed on the immutable implementer
        # identity. With a provenance store wired, the row captured must
        # name the implementer seat, generation, and package hash; a
        # partial (or, after a storage failure, missing) capture is a
        # typed blocker: the lease is NOT handed to Sol, no wake is
        # delivered, and the partial row stays exactly as written --
        # evidence, never backfilled. Recovery is an append-only
        # successor candidate with complete provenance.
        if blocker is not None:
            return EmissionResult(
                event=event,
                manifest_path=path,
                delivery=QueueDeliveryResult(
                    delivered=False,
                    attempts=0,
                    thread_id=None,
                    generation=None,
                    reason=blocker.reason_code,
                ),
                reused_manifest=reused,
                intake="blocked_provenance",
                intake_reason=blocker.detail,
                blocker=blocker,
            )
        delivery = await self._delivery.deliver(project_key, event)
        return EmissionResult(
            event=event,
            manifest_path=path,
            delivery=delivery,
            reused_manifest=reused,
            # INFRA-404: ``clear``, or the typed queued wait this
            # candidate was registered under (``QUEUED_INTAKE_OUTCOMES``).
            intake=intake,
            intake_reason=intake_reason,
            intake_pr_number=slot_wait[0].pr_number if slot_wait else None,
            stray_pr_numbers=slot_wait[0].stray_pr_numbers if slot_wait else (),
        )

    def _provenance_blocker(
        self, *, project_key: str, issue_id: str, candidate_sha: str
    ) -> ProvenanceBlocker | None:
        """INFRA-293: the typed admission blocker, or ``None``.

        Only a composition with a provenance store wired can capture at
        all, so only it is held to the gate; the row it just wrote must
        exist (``require_row``) and carry the complete implementer
        identity. A composition without a store keeps its legacy
        behavior. A failure to even READ the row fails closed too.
        """

        if self._provenance_store is None:
            return None
        try:
            return self._provenance_store.implementer_blocker(
                project_key=project_key,
                issue_id=issue_id,
                candidate_sha=candidate_sha,
                require_row=True,
            )
        except Exception as error:
            print(
                f"candidate provenance for {issue_id!r} ({candidate_sha!r}): "
                f"gate lookup failed: {type(error).__name__}: {error}",
                file=sys.stderr,
            )
            return ProvenanceBlocker(
                reason_code=PROVENANCE_MISSING,
                project_key=project_key,
                issue_id=issue_id,
                candidate_sha=candidate_sha,
                capture_state=None,
                missing_fields=REQUIRED_IMPLEMENTER_PROVENANCE,
            )

    def _intake(
        self,
        project_key: str,
        issue_id: str,
        manifest: CandidateManifest,
        *,
        slot_wait: list[EnqueueWait] | None = None,
    ) -> tuple[str, str]:
        """The typed intake outcome and its detail. INFRA-404: a queued
        pull-request-slot wait is also appended to ``slot_wait`` so the
        caller can report the exact pull request it names."""

        if self._intake_gate is None:
            return "clear", ""
        try:
            # INFRA-372: QUEUE ADMISSION, never the full INTEGRATION
            # judgement -- ``validate_enqueue`` (when the wired gate
            # exposes it; see ``IntakeGatePort``) proves only what a
            # durable candidate submission needs (at most one open pull
            # request; this candidate's own-PR identity when it has one).
            # A candidate whose branch differs from the sole open pull
            # request but names a LIVE aggregate designation is no longer
            # refused here -- it is durably enqueued as a stack candidate
            # awaiting the aggregate, and the aggregate's branch
            # COMPATIBILITY (full identity, base ancestry, 'accepting'
            # state) is proven once, at INTEGRATION, by the SAME gate's
            # unweakened ``validate`` (``merge.GitHubIntakeGate.
            # validate`` / ``_validate_stack_member`` via
            # ``review_intake.CandidateAdmission``). A gate that exposes
            # no ``validate_enqueue`` (every test double built against
            # the plain ``IntakeGate`` port, and every genuinely blocking
            # refusal it models) is unaffected: ``validate`` alone still
            # gates enqueue exactly as it always has.
            enqueue = getattr(self._intake_gate, "validate_enqueue", None)
            if enqueue is not None:
                waited = enqueue(project_key, manifest)
            else:
                waited = self._intake_gate.validate(project_key, manifest)
            if isinstance(waited, EnqueueWait):
                # INFRA-404: a pull-request-slot WAIT is not a blocking
                # outcome. Every composed gate already ran (see
                # ``CompositeIntakeGate.validate_enqueue``); the candidate
                # is registered exactly as an unblocked one is.
                if slot_wait is not None:
                    slot_wait.append(waited)
                return waited.intake, waited.detail
        except PriorMergeFailed as blocked:
            # INFRA-249 Part A: a prior merged candidate's CI failure is
            # the REVIEWER's to repair (CI custody). It is no longer
            # routed to the Fable lead here; the CI settlement tick
            # registers and delivers the CI_REPAIR_REQUIRED wake to the
            # bound Sol merger, and only Sol's explicit
            # ``ci-repair-escalate`` returns it to Fable as a
            # ``ci_failure`` correction. Same-branch intake stays blocked
            # until the failure is corrected; unrelated branches were
            # already admitted by the gate before this point.
            return "blocked_prior_failure", str(blocked)
        except MergeWindowExhausted as deferred:
            return "deferred", str(deferred)
        except (PullRequestMergeabilityUnknown, OpenPullRequestOccupied) as slot:
            # INFRA-404 (supersedes INFRA-340's ``blocked_open_pull_request``
            # / ``blocked_mergeability_unknown``): an occupied one-PR slot,
            # or GitHub not having computed the candidate's own pull
            # request's mergeability yet, is a fact about the SLOT, never
            # about this candidate, and both are re-proven at INTEGRATION
            # by the unweakened ``validate``. Typed at the raise site,
            # never matched on text. The candidate is durably registered
            # as a ``pending`` queue entry (``queued_open_pull_request`` /
            # ``queued_mergeability_unknown``); the Reviewer's release and
            # publication step waits -- the Builder never resubmits. This
            # handler serves a gate with no ``validate_enqueue`` (a single
            # plain gate, so no later gate was skipped).
            waited = enqueue_wait_for(slot)
            assert waited is not None
            if slot_wait is not None:
                slot_wait.append(waited)
            return waited.intake, waited.detail
        except StackBaseUnproven as unproven:
            # INFRA-288: the candidate qualifies for independent review
            # as a stack member on the project's designated aggregate
            # pull request, but its base commit is not yet proven an
            # ancestor of the aggregate PR head (or the integration
            # head). Ordinary, self-resolving wait; typed at the raise
            # site (``merge.GitHubIntakeGate.validate``), never matched
            # on text.
            return "blocked_stack_base_unproven", str(unproven)
        except AggregateAuthorityRequired as authority:
            # INFRA-288, Sol correction ad0a8238 packet 1: the candidate
            # sits on the DESIGNATED aggregate pull request's own branch
            # but the aggregate's durable authority does not name it --
            # either the live head is not the tracked head, or this head
            # is not the bound founding candidate. Both are cleared by
            # one supported Merger command (``aggregate-pr redesignate``
            # for a corrected founder, ``reconcile``/``release`` for an
            # unrecorded push), so this is an ordinary self-resolving
            # wait, never a structural defect in the candidate. Typed at
            # the raise site (``merge.GitHubIntakeGate.validate``), never
            # matched on text.
            return "blocked_aggregate_authority", str(authority)
        except CandidateRejected as rejected:
            return "rejected", str(rejected)
        return "clear", ""

    def _handoff_boundary(
        self,
        lane: ResolvedLane,
        *,
        project_key: str,
        issue_id: str,
        candidate_sha: str,
        event_id: str,
        correction_binding: Mapping[str, str] | None,
        reservation_event_id: str | None,
    ) -> ProvenanceBlocker | None:
        """The one custody/provenance boundary of a handoff (INFRA-358
        correction 07d8cd8b, consolidated).

        Everything durable that a handoff writes after its manifest, in
        ONE ``BEGIN IMMEDIATE`` transaction owned by the lease store:

        1. the reservation proof, bound to the exact originating
           reservation event (epoch) when the reservation port supplied
           it -- on the transaction's own connection, so a withdrawal
           can neither be overtaken nor replaced by a later epoch's
           re-reservation of the same candidate and event;
        2. the prospective provenance capture (``record_provenance_in``)
           and its completeness gate on that same connection;
        3. the custody mutation: fable -> sol ``transfer_writer`` for a
           fresh handoff, or -- when the lease already records sol
           custody for this exact candidate -- ``prove_writer``, the
           locked re-proof that custody STILL holds (a replay never
           trusts the unlocked snapshot that said so).

        Outcomes: a withdrawn reservation unwinds the transaction (no
        provenance row, no custody change), delegates the manifest to the
        withdrawal's own receipt and refuses typed; partial provenance
        unwinds the transaction too (custody never moves), then the
        partial row is recorded standalone as immutable evidence and the
        typed blocker is returned; any other refusal is
        :class:`EmissionBlocked`. Returns ``None`` when the handoff may
        proceed to the wake.
        """

        assert self._lease_transfer is not None
        try:
            current = self._lease_transfer.get(lane.lease_id)
        except Exception as error:
            raise EmissionBlocked(
                f"could not read worktree lease {lane.lease_id!r} before "
                f"its handoff boundary: {error}"
            ) from error
        replay = (
            canonical_writer_role(current.writer_role) == REVIEWER_WRITER
            and current.submitted_candidate_sha == candidate_sha
        )
        to_writer_ref = (
            self._reviewer_ref(lane.project_key)
            if self._reviewer_ref is not None
            else None
        )
        fields = self._provenance_fields(
            project_key=project_key, issue_id=issue_id, candidate_sha=candidate_sha
        )
        prover_in = self._reservation_held_in
        prover = self._reservation_held
        store = self._provenance_store

        def guard(connection: Any) -> bool:
            if correction_binding is not None:
                if prover_in is not None:
                    held = prover_in(
                        connection,
                        correction_binding,
                        candidate_sha,
                        event_id,
                        reservation_event_id,
                    )
                elif prover is not None:
                    # Evaluated inside this transaction, which holds the
                    # database write lock, so no withdrawal can commit
                    # between the proof and the custody effect. Only the
                    # connection-scoped prover is epoch-exact; production
                    # wires it.
                    held = prover(correction_binding, candidate_sha, event_id)
                else:
                    held = True
                if not held:
                    raise ReservationWithdrawn()
            if store is not None:
                try:
                    store.record_provenance_in(
                        connection,
                        candidate_sha=candidate_sha,
                        project_key=project_key,
                        issue_id=issue_id,
                        event_id=event_id,
                        **fields,
                    )
                except Exception as error:
                    # Write-once: a replay already holds its row. Any
                    # other storage failure surfaces as a missing row
                    # below and blocks typed, never silently.
                    print(
                        f"candidate provenance for {issue_id!r} "
                        f"({candidate_sha!r}) not re-recorded in the "
                        f"handoff boundary: {type(error).__name__}: {error}",
                        file=sys.stderr,
                    )
                from hermes_orchestrator.role_packages import (
                    implementer_provenance_blocker_in,
                )

                blocker = implementer_provenance_blocker_in(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    candidate_sha=candidate_sha,
                    require_row=True,
                )
                if blocker is not None:
                    raise _ProvenancePartialInBoundary(blocker)
            return True

        try:
            if replay:
                self._lease_transfer.prove_writer(
                    lane.lease_id,
                    expected_writer_role=REVIEWER_WRITER,
                    submitted_candidate_sha=candidate_sha,
                    guard=guard,
                )
            else:
                self._lease_transfer.transfer_writer(
                    lane.lease_id,
                    expected_writer_role=BUILDER_WRITER,
                    expected_writer_ref=None,
                    to_writer_role=REVIEWER_WRITER,
                    to_writer_ref=to_writer_ref,
                    observed_head=candidate_sha,
                    tree_clean=True,
                    submitted_candidate_sha=candidate_sha,
                    guard=guard,
                )
        except ReservationWithdrawn as error:
            if self._withdrawn_cleanup is not None and correction_binding is not None:
                self._withdrawn_cleanup(correction_binding, candidate_sha, event_id)
            raise EmissionBlocked(
                "the correction reservation for this candidate was withdrawn "
                "during submission; no provenance row was kept, custody was "
                "not transferred, no wake was registered and the manifest is "
                "converged by the withdrawal's own receipt -- submit again to "
                "reserve afresh"
            ) from error
        except _ProvenancePartialInBoundary as partial:
            # The boundary rolled back: custody never moved. The partial
            # capture is still durable evidence of this exact candidate's
            # attempt -- recorded standalone, write-once, never backfilled,
            # and (Merger finding on 1de4d29) from the EXACT field set
            # evaluated inside the boundary: the resolvers are never
            # re-run here, so a seat, package or channel that changed in
            # the interval can never rewrite the candidate's producing
            # identity into something the guarded boundary never saw.
            # The blocker returned is derived from the durable row as it
            # actually stands (partial, or missing when the standalone
            # record itself failed), never from the rolled-back one.
            self._record_provenance_fields(
                project_key=project_key,
                issue_id=issue_id,
                candidate_sha=candidate_sha,
                event_id=event_id,
                fields=fields,
            )
            durable = self._provenance_blocker(
                project_key=project_key, issue_id=issue_id, candidate_sha=candidate_sha
            )
            return durable if durable is not None else partial.blocker
        except Exception as error:
            raise EmissionBlocked(
                f"worktree lease {lane.lease_id!r} writer transfer to sol "
                f"was refused: {error}"
            ) from error
        return None

    def _provenance_fields(
        self,
        *,
        project_key: str,
        issue_id: str,
        candidate_sha: str,
    ) -> dict[str, Any]:
        """Best-effort, PROSPECTIVE capture of this candidate's producer
        identity (INFRA-215, operator comment 295da57e).

        Never raises: every sub-resolution is independently guarded, so
        a failure in one (the implementer-seat resolver, the reviewer
        ref, the attribution-context callback) never prevents the
        others from being captured, and the final
        :meth:`RolePackageStore.record_provenance` call always runs
        with whatever resolved -- landing a ``'partial'`` row rather
        than none at all whenever this emission itself succeeded. Only
        a failure to even write the row (a genuine storage failure) can
        leave the key with no row; that, too, is logged to stderr and
        swallowed here. The capture never raises; ADMISSION is what
        fails closed on its result (INFRA-293, ``_provenance_blocker``
        in :meth:`emit`): a partial or missing implementer identity
        blocks the hand-over and the wake, with the row preserved.

        ``capture_state`` (computed inside
        :meth:`RolePackageStore.record_provenance_in`) is ``'captured'``
        only when EVERY one of the implementer/merger identity fields
        AND ``software_revision``/``policy_hash``/``experiment_id``/
        ``variant_id`` resolved -- with no ``attribution_context``
        wired (the default), those four always read ``None``, so the
        row is always ``'partial'`` until a real resolver is wired.
        """

        if self._provenance_store is None:
            return {}

        implementer_seat_id: str | None = None
        implementer_generation: int | None = None
        implementer_package_hash: str | None = None
        if self._implementer_seat is not None:
            try:
                seat = self._implementer_seat(project_key, issue_id)
            except Exception as error:
                print(
                    f"candidate provenance for {issue_id!r} "
                    f"({candidate_sha!r}): implementer seat resolution "
                    f"failed: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                seat = None
            if seat is not None:
                implementer_seat_id, implementer_generation = seat
                try:
                    binding = self._provenance_store.bound(
                        implementer_seat_id, implementer_generation
                    )
                except Exception as error:
                    print(
                        f"candidate provenance for {issue_id!r} "
                        f"({candidate_sha!r}): implementer package "
                        f"lookup failed: {type(error).__name__}: {error}",
                        file=sys.stderr,
                    )
                    binding = None
                if binding is not None:
                    implementer_package_hash = binding.content_hash

        merger_thread_id: str | None = None
        merger_generation: int | None = None
        merger_package_hash: str | None = None
        try:
            ref = (
                self._reviewer_ref(project_key)
                if self._reviewer_ref is not None
                else None
            )
        except Exception as error:
            print(
                f"candidate provenance for {issue_id!r} ({candidate_sha!r}): "
                f"reviewer ref resolution failed: "
                f"{type(error).__name__}: {error}",
                file=sys.stderr,
            )
            ref = None
        if ref is not None:
            thread_id, sep, generation_text = ref.rpartition(":")
            if sep and generation_text.isdigit():
                merger_thread_id = thread_id
                merger_generation = int(generation_text)
                try:
                    binding = self._provenance_store.bound(
                        merger_thread_id, merger_generation
                    )
                except Exception as error:
                    print(
                        f"candidate provenance for {issue_id!r} "
                        f"({candidate_sha!r}): merger package lookup "
                        f"failed: {type(error).__name__}: {error}",
                        file=sys.stderr,
                    )
                    binding = None
                if binding is not None:
                    merger_package_hash = binding.content_hash

        software_revision: str | None = None
        policy_hash_value: str | None = None
        experiment_id: str | None = None
        variant_id: str | None = None
        if self._attribution_context is not None:
            try:
                context = self._attribution_context(project_key)
            except Exception as error:
                print(
                    f"candidate provenance for {issue_id!r} "
                    f"({candidate_sha!r}): attribution context lookup "
                    f"failed: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                context = None
            if context is not None:
                software_revision = context.software_revision
                policy_hash_value = (
                    policy_hash(context.policy)
                    if context.policy is not None
                    else None
                )
                experiment_id = context.experiment_id
                variant_id = context.variant_id

        return {
            "implementer_seat_id": implementer_seat_id,
            "implementer_generation": implementer_generation,
            "implementer_package_hash": implementer_package_hash,
            "merger_thread_id": merger_thread_id,
            "merger_generation": merger_generation,
            "merger_package_hash": merger_package_hash,
            "software_revision": software_revision,
            "policy_hash": policy_hash_value,
            "experiment_id": experiment_id,
            "variant_id": variant_id,
        }

    def _capture_provenance(
        self,
        *,
        project_key: str,
        issue_id: str,
        candidate_sha: str,
        event_id: str,
    ) -> None:
        """Record the prospective provenance row standalone (its own
        transaction): the legacy path for a composition without a bound
        lane, and the evidence record for a partial capture the handoff
        boundary rolled back. Never raises."""

        if self._provenance_store is None:
            return
        fields = self._provenance_fields(
            project_key=project_key, issue_id=issue_id, candidate_sha=candidate_sha
        )
        self._record_provenance_fields(
            project_key=project_key,
            issue_id=issue_id,
            candidate_sha=candidate_sha,
            event_id=event_id,
            fields=fields,
        )

    def _record_provenance_fields(
        self,
        *,
        project_key: str,
        issue_id: str,
        candidate_sha: str,
        event_id: str,
        fields: Mapping[str, Any],
    ) -> None:
        """Persist one ALREADY-RESOLVED provenance field set standalone
        (its own transaction), write-once. Never resolves anything and
        never raises."""

        if self._provenance_store is None:
            return
        try:
            self._provenance_store.record_provenance(
                candidate_sha=candidate_sha,
                project_key=project_key,
                issue_id=issue_id,
                event_id=event_id,
                **fields,
            )
        except Exception as error:
            print(
                f"candidate provenance for {issue_id!r} ({candidate_sha!r}) "
                f"not recorded: {type(error).__name__}: {error}",
                file=sys.stderr,
            )

    def _run(self, repo: Path, *args: str) -> str:
        try:
            result = self._git.run(("git", *args), repo)
        except GitError as error:
            raise EmissionBlocked(str(error)) from error
        if result.returncode != 0:
            raise EmissionBlocked(
                f"git {args[0]} failed with exit code {result.returncode}"
            )
        return result.stdout
