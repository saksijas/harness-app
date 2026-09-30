"""Admit exactly one validated immutable candidate per Merger wake.

INFRA-200: this module also attaches an OPTIONAL, purely advisory
administrative-drift hint (see ``review_drift.py``) to the admitted
candidate it returns. That hint exists so a caller MAY scope a replay
narrowly when the only thing that changed since the last reviewed
candidate is documentation, ``NOTICE``/``LICENSE``/``CHANGELOG`` text, or
``.hermes/`` bookkeeping. It is never consulted by, and never weakens,
any check in :meth:`CandidateAdmission._run_checks`: candidate/base/tree
identity, durable packet integrity, generation freshness, and every other
fail-closed gate below run exactly as they always have, whether the drift
hint is "administrative", "semantic", "none", or absent entirely.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from hermes_orchestrator.codex_merger import ReviewerChannel
from hermes_orchestrator.completion_barrier import SCOPE_REQUIRED
from hermes_orchestrator.db import Database
from hermes_orchestrator.manifests import (
    CandidateManifest,
    ManifestError,
    ManifestSnapshot,
    WakeEvent,
    read_manifest_snapshot,
)
from hermes_orchestrator.project_teams import ProjectTeamService, StaleTeamMember
from hermes_orchestrator.project_work_graph import issue_execution_active
from hermes_orchestrator.review_drift import DriftVerdict, classify_drift
from hermes_orchestrator.role_packages import ProvenanceBlocker

#: ``(project_key, branch) -> sha``. Three outcomes, represented
#: distinctly (INFRA-217, Sol correction c02dc0fe): the ref resolves, and
#: its commit SHA is returned; the ref is AUTHORITATIVELY ABSENT -- a
#: fetch that itself succeeded, followed by a local resolution failure of
#: ``origin/<branch>``, meaning the remote was reachable and genuinely
#: has no such branch -- represented by returning ``""``; or any OTHER
#: failure (a failed fetch -- network, auth, unreachable remote -- or an
#: unexpected local resolution error), which raises
#: :class:`BranchHeadUnknown` rather than returning ``""``, so it can
#: never be conflated with authoritative absence.
BranchHead = Callable[[str, str], str]
#: ``(project_key, branch, candidate_sha) -> bool``. Proves the exact
#: reviewed SHA is an already-merged, same-repository pull request
#: targeting the integration branch (INFRA-217).
MergedCandidateProof = Callable[[str, str, str], bool]
BasePolicy = Callable[[str, str], bool]
#: ``(candidate_sha) -> (tree_sha, changed_paths_vs_previous)``. Optional
#: source for the administrative-drift hint (INFRA-200): given a
#: candidate's SHA, returns its tree SHA and the paths that changed
#: relative to whatever candidate this source considers "previous" for
#: that project. Absent by default, in which case no drift hint is
#: computed at all -- see ``review_drift.py`` and
#: :meth:`CandidateAdmission._drift_verdict`.
DescribeCandidate = Callable[[str], tuple[str, Sequence[str]]]


class BranchHeadUnknown(RuntimeError):
    """A ``BranchHead`` port could not determine whether the ref exists.

    Raised for a fetch failure, an authentication failure, or a local Git
    resolution error that is NOT the specific "fetch succeeded, ref does
    not resolve" case (INFRA-217, Sol correction c02dc0fe). This is never
    proof of branch absence: a transient fetch, authentication, or local
    Git failure must fail closed exactly as an unknown/mismatched head
    does, even when an exact merged pull request can be discovered
    independently -- only authoritative absence (a ``BranchHead`` port
    returning ``""``) is eligible for the merged-candidate-proof excuse.
    """


class AdmissionStore(Protocol):
    """The durable surface candidate admission depends on."""

    def read_channel(self, project_key: str) -> ReviewerChannel | None: ...

    def admit_wake(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        thread_id: str,
        generation: int,
        manifest: ManifestSnapshot,
        stack_binding: StackAdmissionBinding | None = None,
    ) -> bool: ...

    def admitted_stack_binding(
        self, project_key: str, event_id: str
    ) -> StackAdmissionBinding | None: ...


@dataclass(frozen=True, slots=True)
class StackAdmissionBinding:
    """The aggregate-PR identity a stack candidate was ADMITTED under.

    Sol correction 23a25779 packet 2: stack-member identity is bound at
    admission, not reconstructed later from whichever aggregate row
    happens to be open. The intake gate proves the full live pull-request
    identity (open, non-draft, same repository for head and base, base ==
    the integration branch, live head == the tracked head, mergeable) and
    returns this immutable triple; :class:`CandidateAdmission` carries it
    on the :class:`AdmittedCandidate`, and ``ReviewService.record_verdict``
    persists it verbatim onto the review row (``stack_state='pending'``,
    ``aggregate_pr_number``, ``aggregate_revision``).

    ``aggregate_revision`` is the DESIGNATION revision. Releasing or
    re-designating the aggregate PR advances it, so a binding taken under
    the old designation can never be compare-and-set later: both
    ``AggregatePrCoordinator.prepare`` and ``.stack`` refuse a stale one
    with zero writes.

    INFRA-364: despite the field names, ``aggregate_pr_number`` and
    ``aggregate_revision`` may instead name a live ``ci_repair_custody``
    row (:mod:`hermes_orchestrator.ci_repair_custody`, migration 0116) --
    a corrective pull request bound as one project's Merger-owned repair
    custody target rather than its aggregate designation.
    ``merge.custody_target_for_pull``/``merge.CustodyTarget`` resolve
    EITHER row to the same shape, and ``merge.binding_for_target``
    constructs this exact dataclass from either one: for a repair target,
    ``aggregate_pr_number`` is the repair PR's own number and
    ``aggregate_revision`` is that row's ``custody_revision`` (its own
    lifecycle CAS anchor) rather than an aggregate ``designation_
    revision`` -- the two columns are different names for the same role.
    No field was added or renamed for this: every consumer of this
    dataclass already treats the two ints as an opaque (identity,
    revision) pair to compare-and-set against, never as literal aggregate
    table columns.

    Sol correction 558fe7f6 packet 1: ``aggregate_revision`` alone is not
    a durable ATTEMPT identity for a repair-custody binding, because
    ``ci_repair_custody.custody_revision`` resets to ``1`` on every fresh
    ``CiRepairCustody.begin`` -- abandoning custody A and beginning a
    fresh custody B for the identical ``(project_key, pr_number)`` mints
    a new ``custody_id`` but restarts the revision counter, so a binding
    admitted under A's revision 1 numerically matches B's revision 1 too.
    ``custody_id`` is the row's own immutable attempt identity (part of
    its primary key, migration 0116) and is set here ONLY for a binding
    proven against a live ``ci_repair_custody`` row
    (:func:`merge.binding_for_target`); an aggregate-designation binding
    (:func:`merge.binding_for_row`) leaves it ``None`` -- an aggregate
    designation row is never abandoned-and-rebegun under the same
    ``designation_revision``, so its existing revision-only compare-and-
    set is unchanged. ``merge.consume_admitted_binding`` compares it,
    when set, in the SAME transaction as the revision check, and refuses
    a binding whose ``custody_id`` no longer names the live repair row
    rather than falling through to whichever custody attempt is open now.
    """

    aggregate_pr_number: int
    aggregate_revision: int
    aggregate_head_sha: str
    repository: str
    branch: str
    #: The exact ``ci_repair_custody.custody_id`` this binding was proven
    #: against, or ``None`` for every aggregate-designation binding and
    #: for a repair binding admitted before this correction shipped.
    #: ``None`` is deliberately NOT distinguished from "unknown" by
    #: ``consume_admitted_binding``: only a set ``custody_id`` is
    #: compared, so a binding that predates this field keeps exactly the
    #: revision-only behavior it always had.
    custody_id: str | None = None


class IntakeGate(Protocol):
    """Validation port for the explicit intake boundary before admission.

    The deterministic GitHub pull-request/queue adapter (INFRA-164) and the
    CircleCI reconciliation adapter (INFRA-165) implement this port; it runs
    after local candidate validation and before the admission
    compare-and-swap, and it fails closed by raising.

    A gate returns ``None`` for the ordinary candidate. INFRA-288 (Sol
    correction 23a25779 packet 2): the GitHub gate returns a
    :class:`StackAdmissionBinding` when -- and only when -- it admitted
    the candidate as an aggregate-PR stack member, so the exact aggregate
    identity that made it eligible is carried forward into the review row
    instead of being re-derived from mutable state afterwards.
    """

    def validate(
        self, project_key: str, candidate: CandidateManifest
    ) -> StackAdmissionBinding | None: ...


class CandidateRejected(RuntimeError):
    """Raised with a bounded diagnostic; no review turn, no state change."""


class OpenPullRequestOccupied(CandidateRejected):
    """INFRA-340: the repository's one-open-pull-request slot is held by a
    DIFFERENT candidate's branch. An ordinary, self-resolving capacity
    wait (it clears when that pull request closes), never a structural
    defect in this candidate.

    INFRA-404: at QUEUE ADMISSION this is no longer a blocking outcome at
    all -- the candidate is durably registered as a pending queue entry
    (``queued_open_pull_request``) and the Reviewer's release/publication
    step waits for the slot. It remains the typed INTEGRATION wait
    (turn-time admission and settlement, ``GitHubIntakeGate.validate``).
    ``pr_number`` names the occupying pull request when the raise site
    knows it."""

    def __init__(self, message: str, *, pr_number: int | None = None) -> None:
        super().__init__(message)
        self.pr_number = pr_number


class PullRequestMergeabilityUnknown(CandidateRejected):
    """INFRA-340: GitHub has not yet computed the pull request's mergeability
    (``mergeable is None`` -- the recompute window right after a push).
    An ordinary, self-resolving wait, never a structural defect. A
    computed ``False`` (a real conflict) stays a structural
    ``CandidateRejected``.

    INFRA-404: mergeability is an INTEGRATION-time fact -- the Reviewer's
    turn-time admission and settlement re-prove it (``validate``) before
    any approval or merge -- so at QUEUE ADMISSION an uncomputed value
    queues the candidate (``queued_mergeability_unknown``) instead of
    asking the Builder to poll and resubmit."""

    def __init__(self, message: str, *, pr_number: int | None = None) -> None:
        super().__init__(message)
        self.pr_number = pr_number


#: INFRA-404: the two QUEUE ADMISSION waits. Each is a fact about the
#: pull-request slot, never about the candidate, and each is re-proven at
#: INTEGRATION by the unweakened ``validate``.
ENQUEUE_WAIT_OPEN_PULL_REQUEST = "open_pull_request"
ENQUEUE_WAIT_MERGEABILITY_UNKNOWN = "mergeability_unknown"


@dataclass(frozen=True)
class EnqueueWait:
    """INFRA-404: a QUEUE ADMISSION outcome that is a wait, not a refusal.

    Returned (never raised) by ``validate_enqueue``: the candidate is
    structurally admissible and is durably registered as a ``pending``
    queue entry exactly as an unblocked candidate is; the Reviewer's
    release and publication step -- never the Builder -- waits for the
    condition named by ``code`` to clear. ``pr_number`` is the pull
    request the wait is about (the occupying pull request, or the
    candidate's own pull request whose mergeability is uncomputed).
    """

    code: str
    detail: str
    pr_number: int | None = None
    #: More than one pull request is open: the numbers the Coordinator is
    #: asked to close (one deduplicated coordinator action each).
    stray_pr_numbers: tuple[int, ...] = ()

    @property
    def intake(self) -> str:
        """The typed ``EmissionResult.intake`` outcome for this wait."""

        return f"queued_{self.code}"


def enqueue_wait_for(error: CandidateRejected) -> EnqueueWait | None:
    """The :class:`EnqueueWait` a typed slot-wait exception stands for,
    or ``None`` for every genuine refusal. Classifies on the exception
    TYPE, never on its text."""

    if isinstance(error, OpenPullRequestOccupied):
        return EnqueueWait(
            code=ENQUEUE_WAIT_OPEN_PULL_REQUEST,
            detail=str(error),
            pr_number=error.pr_number,
        )
    if isinstance(error, PullRequestMergeabilityUnknown):
        return EnqueueWait(
            code=ENQUEUE_WAIT_MERGEABILITY_UNKNOWN,
            detail=str(error),
            pr_number=error.pr_number,
        )
    return None


class StackBaseUnproven(CandidateRejected):
    """INFRA-288: a candidate whose branch differs from the project's
    designated open aggregate pull request cannot yet be admitted as a
    stack member because its base commit is not proven to be an ancestor
    of the aggregate PR head, nor equal to the configured integration
    head. An ordinary, self-resolving wait (a rebase, or the aggregate
    PR head catching up, clears it) -- never a structural defect in this
    candidate -- so intake classifies it as ``blocked_stack_base_unproven``
    and never files a coordinator action."""


class AggregateAuthorityRequired(CandidateRejected):
    """INFRA-288, Sol correction ad0a8238 packet 1: the candidate sits on
    the DESIGNATED aggregate pull request's OWN branch, but the
    aggregate's durable authority does not name it.

    Before this correction the intake gate skipped the aggregate identity
    entirely whenever the one open pull request's head branch equalled the
    candidate's branch, so once that same branch moved -- a corrected
    founder, or an out-of-band replacement -- the new head was admitted as
    an ORDINARY exact-head review. Its review id was not the stored
    founder, so every accepting/finalizing fence (which keyed only on
    ``aggregate_pull_requests.founding_review_id``) missed it and
    ``complete_review`` drove the aggregate PR's merge before
    ``aggregate-pr finalize`` had authorized anything.

    Both subclasses below are ordinary, SELF-RESOLVING waits rather than
    structural defects in the candidate: the Merger clears them with one
    supported command (``aggregate-pr redesignate`` for a genuine
    founding successor, ``aggregate-pr reconcile``/``release`` for an
    unrecorded head movement), after which the identical candidate is
    admitted. Intake therefore classifies them ``blocked_aggregate_
    authority`` and never files a coordinator action.
    """


class AggregatePrHeadDrifted(AggregateAuthorityRequired):
    """The live head of the designated aggregate pull request is not the
    head its durable row tracks, so nothing on that branch may be admitted
    -- least of all as an ordinary review that could merge it."""


class AggregateFoundingSuccessorRequired(AggregateAuthorityRequired):
    """The candidate IS the aggregate pull request's live head, but it is
    not the founding candidate the aggregate row binds. A corrected
    founder is admitted only after ``aggregate-pr redesignate`` has
    durably transferred the founding identity to it."""


class StackDesignationChanged(CandidateRejected):
    """INFRA-288, Sol correction ad0a8238 packet 2: the aggregate
    designation that authorized this branch-mismatched candidate was
    released, re-designated, or moved between the read-only admission
    proof and the durable admission compare-and-set.

    RETRYABLE, never terminal: ``CodexMerger.admit_wake``'s CAS wrote
    nothing at all (no state transition and no stack columns), the wake
    row is left exactly as delivered, and the identical candidate is
    admitted the moment a matching designation is live again."""


class ProvenanceRejected(CandidateRejected):
    """INFRA-293: the candidate's immutable implementer provenance is
    partial or missing; carries the typed blocker."""

    def __init__(self, blocker: ProvenanceBlocker) -> None:
        super().__init__(blocker.detail)
        self.blocker = blocker

    @property
    def reason_code(self) -> str:
        return self.blocker.reason_code


class ProvenanceGate(Protocol):
    """``(project_key, issue_id, candidate_sha)`` -> typed blocker or ``None``."""

    def __call__(
        self, *, project_key: str, issue_id: str, candidate_sha: str
    ) -> ProvenanceBlocker | None: ...


class CompositeIntakeGate:
    """Run ordered intake gates; the first fail-closed gate stops the intake.

    Ordering is contractual: the CircleCI reconciliation gate (INFRA-165)
    runs before the GitHub pull-request gate (INFRA-164) so every prior
    merged item is reconciled before the new candidate is considered.
    """

    def __init__(self, gates: tuple[IntakeGate, ...]) -> None:
        if not gates:
            raise ValueError("at least one intake gate is required")
        for gate in gates:
            if not hasattr(gate, "validate"):
                raise ValueError("every intake gate must expose validate")
        self._gates = tuple(gates)

    def validate(
        self, project_key: str, candidate: CandidateManifest
    ) -> StackAdmissionBinding | None:
        """Run every gate; return the one stack binding a gate produced.

        Sol correction 23a25779 packet 2: at most one composed gate (the
        GitHub one) ever produces a binding, and the first one produced
        wins -- a second would mean two aggregate designations for one
        project, which the single-row ``aggregate_pull_requests`` schema
        makes impossible. Every gate still runs, in order, exactly as
        before; a gate that returns ``None`` (all of them, for an
        ordinary candidate) leaves the result ``None``.

        This is the INTEGRATION boundary (turn-time admission and
        settlement, via :class:`CandidateAdmission`): every composed
        gate's full, unweakened judgement. See :meth:`validate_enqueue`
        for the narrower QUEUE ADMISSION boundary.
        """

        binding: StackAdmissionBinding | None = None
        for gate in self._gates:
            produced = gate.validate(project_key, candidate)
            if produced is not None and binding is None:
                binding = produced
        return binding

    def validate_enqueue(
        self, project_key: str, candidate: CandidateManifest
    ) -> EnqueueWait | None:
        """The QUEUE ADMISSION boundary (INFRA-372): run every gate's
        narrower enqueue-time check, never its full INTEGRATION judgement.

        A composed gate that defines ``validate_enqueue`` (currently only
        ``merge.GitHubIntakeGate`` -- see its docstring) is asked THAT
        question instead; one that does not (``CircleCiIntakeGate``,
        :class:`TerminalParentGate`, and every test double built against
        the plain :class:`IntakeGate` port) is unaffected and runs its
        ordinary ``validate`` exactly as it always has. Never used by
        :class:`CandidateAdmission` -- turn-time and settlement always
        call :meth:`validate`, unweakened.

        INFRA-404: a pull-request-slot WAIT (:class:`EnqueueWait` --
        returned by a gate's ``validate_enqueue``, or the typed
        :class:`OpenPullRequestOccupied`/
        :class:`PullRequestMergeabilityUnknown` a plain ``validate``
        raises) never stops the composition: EVERY later gate still runs,
        so a candidate that is queued behind an occupied slot is still
        refused by a genuinely blocking gate ordered after the GitHub one
        (:class:`TerminalParentGate`). The first wait is returned; any
        other exception propagates exactly as before. Never returns a
        :class:`StackAdmissionBinding` -- enqueue proves eligibility to
        WAIT, never membership.
        """

        wait: EnqueueWait | None = None
        for gate in self._gates:
            enqueue = getattr(gate, "validate_enqueue", None)
            try:
                produced = (
                    enqueue(project_key, candidate)
                    if enqueue is not None
                    else gate.validate(project_key, candidate)
                )
            except (OpenPullRequestOccupied, PullRequestMergeabilityUnknown) as slot:
                produced = enqueue_wait_for(slot)
            if isinstance(produced, EnqueueWait) and wait is None:
                wait = produced
        return wait


class TerminalParentGate:
    """Refuse intake for an issue whose execution identity is inactive.

    INFRA-274: once a merge holds an issue's parent short of Done for
    lack of a resolving disposition (or an operator disposed it all the
    way to Done), a fresh candidate for that exact issue must never be
    admitted for review -- there is nothing left to review until either
    the issue reaches a genuinely new development cycle or an explicit
    ``same_scope`` disposition returns it to ``in_development`` (which
    :func:`~hermes_orchestrator.project_work_graph.issue_execution_active`
    reports as active again; see ``residual_dispositions.py``'s
    ``_apply_same_scope``). This checks exactly that ONE predicate --
    the same one :class:`~hermes_orchestrator.completion_barrier.
    CompletionBarrier` itself is built from -- so intake and completion
    can never disagree about whether an issue is still live.
    """

    def __init__(self, database: Database) -> None:
        self._database = database

    def validate(
        self, project_key: str, candidate: CandidateManifest
    ) -> StackAdmissionBinding | None:
        if not candidate.linear_issues:
            return None
        issue_id = candidate.linear_issues[0]
        identity = issue_execution_active(
            self._database, project_key=project_key, issue_id=issue_id
        )
        if not identity.active:
            raise CandidateRejected(
                f"{SCOPE_REQUIRED}: issue {issue_id!r} execution identity "
                f"is not active ({identity.reason})"
            )
        return None


@dataclass(frozen=True, slots=True)
class AdmittedCandidate:
    """One immutable candidate admitted for exactly one review turn.

    ``drift`` (INFRA-200) is the administrative-drift hint attached to the
    wake payload delivered to Sol: ``None`` when no ``describe_candidate``
    source was configured (the default -- every prior caller sees this
    field simply absent-by-value and nothing else changes), otherwise a
    :class:`~hermes_orchestrator.review_drift.DriftVerdict` describing
    whether this candidate differs from the last reviewed one only in
    administrative paths, not at all, or semantically. It is advisory
    only -- see the module docstring above.
    """

    project_key: str
    manifest: CandidateManifest
    thread_id: str
    generation: int
    drift: DriftVerdict | None = None
    #: INFRA-288 (Sol correction 23a25779 packet 2): the aggregate-PR
    #: identity this candidate was admitted under, when the intake gate
    #: admitted it as a stack member rather than as the owner of its own
    #: pull request. ``None`` for every ordinary candidate, and for every
    #: admission that ran with ``external_gates=False`` (a
    #: ``corrections_required`` settlement, which crosses no external
    #: boundary and merges nothing).
    stack_binding: StackAdmissionBinding | None = None


class CandidateAdmission:
    """Validate a wake end to end, then admit its candidate exactly once.

    Every check runs before any state change, so a stale, malformed,
    mutable, or mismatched candidate produces only a bounded diagnostic and
    leaves the delivered wake record untouched.
    """

    def __init__(
        self,
        *,
        channels: AdmissionStore,
        manifest_root: Path,
        branch_head: BranchHead,
        base_policy: BasePolicy,
        intake_gate: IntakeGate,
        merged_candidate_proof: MergedCandidateProof | None = None,
        describe_candidate: DescribeCandidate | None = None,
        teams: ProjectTeamService | None = None,
        provenance_gate: ProvenanceGate | None = None,
    ) -> None:
        if branch_head is None:
            raise ValueError("candidate admission requires a branch head")
        if base_policy is None:
            raise ValueError("candidate admission requires a base policy")
        if intake_gate is None or not hasattr(intake_gate, "validate"):
            raise ValueError("candidate admission requires an intake gate")
        self._channels = channels
        self._manifest_root = manifest_root
        self._branch_head = branch_head
        self._base_policy = base_policy
        self._intake_gate = intake_gate
        # INFRA-217: GitHub deletes a merged candidate's branch, so
        # ``branch_head`` stops resolving and admission would reject a
        # candidate whose merge is already PROVEN. This optional proof
        # is the only thing that may excuse an unresolvable remote
        # branch; when absent, behavior is exactly as before.
        self._merged_candidate_proof = merged_candidate_proof
        # INFRA-200: optional administrative-drift hint source; absent by
        # default, in which case ``_drift_verdict`` always returns None
        # and every existing caller is byte-for-byte unaffected.
        self._describe_candidate = describe_candidate
        # INFRA-187 wave 2: optional so every existing caller (none of
        # which know about project-team pairs yet) keeps today's
        # behavior exactly. Once supplied, a candidate must additionally
        # resolve through the project's *ready* Fable+Sol pair -- the
        # Sol member identity (thread + generation) admission already
        # trusts (the channel it just read) must also be the ready
        # team's bound Sol member, so no candidate, correction, or merge
        # can ever cross a project boundary through a stale or
        # cross-project team.
        self._teams = teams
        # INFRA-293: turn-time admission of a delivered wake requires the
        # candidate's complete immutable implementer provenance (production
        # wires ``RolePackageStore.implementer_blocker``); an unwired
        # composition keeps its legacy behavior.
        self._provenance_gate = provenance_gate

    def _require_provenance(
        self, project_key: str, event: WakeEvent, manifest: CandidateManifest
    ) -> None:
        """INFRA-293 (Sol fdcbbeb4 C01): a candidate is admitted to review
        only with complete immutable implementer provenance; a partial or
        missing capture fails closed with the typed reason before the
        durable admission compare-and-swap."""

        if self._provenance_gate is None:
            return
        try:
            blocker = self._provenance_gate(
                project_key=project_key,
                issue_id=event.issue_id,
                candidate_sha=manifest.candidate_sha,
            )
        except Exception as error:
            raise CandidateRejected(
                f"candidate provenance could not be proven: {error}"
            ) from error
        if blocker is not None:
            raise ProvenanceRejected(blocker)

    def validate_only(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        received_generation: int,
        external_gates: bool = True,
    ) -> AdmittedCandidate:
        """Run every read-only admission check with zero durable writes.

        INFRA-217, Sol correction c02dc0fe: ``submit_review`` (see
        ``merger_turns.py``) previously persisted a ``submitted_verdicts``
        row -- and only afterward, at settlement, discovered that the
        exact-head admission gate rejected the candidate -- letting a
        stale or mismatched remote branch create a durable submission
        before rejection, which then poisoned a corrected retry via
        ``_record_settled``'s terminal write. This method shares the
        identical manifest, envelope, channel, exact-remote-head (or
        proven-deleted-branch), base-policy, and intake-gate checks that
        :meth:`admit` runs, but stops before the durable
        ``admit_wake`` compare-and-swap -- so a caller can run it BEFORE
        persisting anything and raise :class:`CandidateRejected` with
        zero durable writes. The settlement-time call to :meth:`admit`
        below still re-runs the same checks and performs the actual
        (idempotent) admission, which is retained to catch races between
        prevalidation and settlement.

        ``external_gates`` is documented on :meth:`_run_checks`.
        """

        _snapshot, manifest, channel, drift, stack_binding = self._run_checks(
            project_key,
            event,
            received_generation=received_generation,
            external_gates=external_gates,
        )
        return AdmittedCandidate(
            project_key=project_key,
            manifest=manifest,
            thread_id=channel.thread_id,
            generation=channel.generation,
            drift=drift,
            stack_binding=stack_binding,
        )

    def admit(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        received_generation: int,
        external_gates: bool = True,
    ) -> AdmittedCandidate:
        """Admit the wake's candidate or fail closed with a bounded reason.

        ``external_gates`` is documented on :meth:`_run_checks`; the
        durable ``admit_wake`` compare-and-swap below is unconditional
        and identical either way.
        """

        snapshot, manifest, channel, drift, stack_binding = self._run_checks(
            project_key,
            event,
            received_generation=received_generation,
            external_gates=external_gates,
        )
        self._require_provenance(project_key, event, manifest)
        # Sol correction b0507ba1 packet 2: the stack binding the intake
        # gate just proved is committed by the SAME compare-and-swap that
        # admits the wake. Before this correction it lived only in memory
        # on the returned ``AdmittedCandidate`` until a review row was
        # inserted, so a crash in between left nothing durable and the
        # resume re-proved the candidate into whichever designation
        # happened to be open by then.
        if not self._channels.admit_wake(
            project_key,
            event,
            thread_id=channel.thread_id,
            generation=channel.generation,
            manifest=snapshot,
            stack_binding=stack_binding,
        ):
            raise CandidateRejected(
                "event was not admissible: exactly one review per delivered "
                "candidate and one admitted candidate per project"
            )
        return AdmittedCandidate(
            project_key=project_key,
            manifest=manifest,
            thread_id=channel.thread_id,
            generation=channel.generation,
            drift=drift,
            # Packet 2: what the caller carries forward is what the
            # transaction above COMMITTED, read back from the admitted
            # wake identity -- never the in-memory value alone.
            stack_binding=self._admitted_binding(project_key, event)
            if stack_binding is not None
            else None,
        )

    def _admitted_binding(
        self, project_key: str, event: WakeEvent
    ) -> StackAdmissionBinding | None:
        """The binding as the admission transaction durably recorded it."""

        read_back = getattr(self._channels, "admitted_stack_binding", None)
        if read_back is None:
            return None
        return read_back(project_key, event.event_id)

    def _run_checks(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        received_generation: int,
        external_gates: bool = True,
    ) -> tuple[
        ManifestSnapshot,
        CandidateManifest,
        ReviewerChannel,
        DriftVerdict | None,
        StackAdmissionBinding | None,
    ]:
        """The complete read-only admission checks, shared by both entry
        points above; never performs a durable write.

        INFRA-200: the administrative-drift hint computed below (the
        fourth element of the returned tuple) is advisory ONLY. Every
        check in this method -- the immutable manifest read, the wake
        envelope's exact match against it, the ready reviewer channel at
        the exact received generation, the remote branch head (or
        proven-deleted-branch excuse), the base policy, and the intake
        gate -- runs identically regardless of what the drift hint says.
        Nothing below ever branches on ``drift``: an "administrative"
        verdict cannot skip a check, shrink a comparison, or excuse a
        mismatch. It exists purely so a caller downstream MAY choose a
        narrower, scoped semantic replay instead of a wide one -- never
        to bypass candidate/base/tree identity or durable packet
        integrity, which fail closed exactly as before.

        INFRA-212: the checks split cleanly in two, and ``external_gates``
        selects between them.

        The LOCAL half -- the immutable manifest, the wake envelope's
        exact match against it, and the ready reviewer channel at the
        exact received generation -- is always run. It is the identity of
        the candidate under review and is proven entirely from durable
        local state.

        The EXTERNAL half -- the remote branch head (with its
        merged-pull-request excuse), the base policy's fetch, and the
        intake gate's CircleCI reconciliation and one-open-pull-request
        rule -- exists to authorize CROSSING an external boundary: it
        decides whether this candidate may be merged. Those checks
        require GitHub, CircleCI, git remote access and therefore
        credentials, and they run whenever ``external_gates`` is true,
        which is the default and remains the case for every settlement
        that can merge.

        A ``corrections_required`` verdict crosses no external boundary:
        it opens no pull request, merges nothing, and its only durable
        effects are the review row and the correction packets routed to
        the lead. ``merger_turns`` therefore passes
        ``external_gates=False`` for exactly that case, so a correction
        can be validated, persisted and settled from Sol's own workspace
        with no credential at all. Nothing is weakened for the merging
        path: the one-open-pull-request rule and the CI window still gate
        every approval, and the durable one-writer compare-and-swap in
        :meth:`admit` (exactly one review per delivered candidate, one
        admitted candidate per project) is unconditional either way.
        """

        try:
            snapshot = read_manifest_snapshot(
                Path(event.manifest_path),
                root=self._manifest_root,
                expected_digest=event.manifest_digest,
            )
        except ManifestError as error:
            raise CandidateRejected(str(error)) from error
        manifest = snapshot.manifest
        if (
            manifest.event_id != event.event_id
            or manifest.status != event.status
            or manifest.candidate_sha != event.candidate_sha
            or manifest.base_sha != event.base_sha
            or event.issue_id not in manifest.linear_issues
        ):
            raise CandidateRejected(
                "wake envelope does not match its immutable manifest"
            )
        channel = self._channels.read_channel(project_key)
        if channel is None or channel.state != "ready":
            raise CandidateRejected(
                f"reviewer channel for {project_key} is not ready"
            )
        if channel.generation != received_generation:
            raise CandidateRejected(
                "wake generation is stale for the current reviewer channel"
            )
        if self._teams is not None:
            # INFRA-187 wave 2: the channel this admission just read
            # must also be the project's currently *ready* pair's bound
            # Sol member -- a channel that is locally "ready" but does
            # not (or no longer) match the durable pair's own bound
            # generation is refused here, exactly like the generation
            # check above, before any external boundary is touched.
            # ``WakeEvent``/``CandidateManifest`` carry no Fable cell
            # identity today, so only the Sol member is resolved through
            # the pair; a future packet that adds a cell id to the wake
            # envelope should also pass ``fable_cell_id=`` here.
            try:
                self._teams.resolve(
                    project_key,
                    sol_thread_id=channel.thread_id,
                    sol_generation=channel.generation,
                )
            except StaleTeamMember as error:
                raise CandidateRejected(
                    "project pair not ready or member generation stale: "
                    f"{error}"
                ) from error
        drift = self._drift_verdict(channel, manifest)
        if not external_gates:
            return snapshot, manifest, channel, drift, None
        try:
            head = self._branch_head(project_key, manifest.branch)
        except BranchHeadUnknown as error:
            # INFRA-217, Sol correction c02dc0fe: a fetch failure, an
            # authentication failure, or a local resolution error is NEVER
            # branch absence -- it fails closed exactly as an unknown or
            # mismatched head does, even when an exact merged pull request
            # can be discovered. Only an authoritative "" (a successful
            # fetch, then no such ref) is eligible for the merge-proof
            # excuse below.
            raise CandidateRejected(
                f"remote branch head could not be determined: {error}"
            ) from error
        if manifest.candidate_sha != head:
            # INFRA-217: an empty head means the remote branch no longer
            # resolves at all -- the normal state AFTER a merge, since
            # GitHub deletes the branch. That alone still proves nothing,
            # so it is excused only when GitHub proves this exact reviewed
            # SHA is an already-merged, same-repository pull request
            # targeting the integration branch. Every other case is
            # unchanged and still fails closed: a branch that RESOLVES to
            # a different commit is a stale candidate (exact-head
            # validation for open candidates), and a missing branch with
            # no merge proof is rejected exactly as before.
            proven_merged = (
                head == ""
                and self._merged_candidate_proof is not None
                and self._merged_candidate_proof(
                    project_key, manifest.branch, manifest.candidate_sha
                )
            )
            if not proven_merged:
                raise CandidateRejected(
                    "candidate is not the current branch head"
                )
        if not self._base_policy(project_key, manifest.base_sha):
            raise CandidateRejected(
                "candidate base violates the active review policy"
            )
        # INFRA-288 (Sol correction 23a25779 packet 2): the gate proves
        # the candidate's aggregate-PR eligibility and hands back the
        # exact identity it proved -- the pull request number, the
        # designation revision, and the head SHA as of this admission --
        # so nothing downstream has to re-derive membership from mutable
        # state. ``None`` for every ordinary candidate.
        stack_binding = self._intake_gate.validate(project_key, manifest)
        return snapshot, manifest, channel, drift, stack_binding

    def _drift_verdict(
        self, channel: ReviewerChannel, manifest: CandidateManifest
    ) -> DriftVerdict | None:
        """The administrative-drift hint for this candidate, or ``None``.

        Returns ``None`` -- no hint attached at all -- whenever no
        ``describe_candidate`` source was configured at construction; this
        is the default, so every existing caller and test is unaffected
        (INFRA-200).

        When a source IS configured, the durable
        ``reviewer_channels.last_delivered_candidate_sha`` column (read
        via ``channel``, never re-queried here) is the record of the last
        reviewed candidate for this project. When it is absent, there is
        no prior candidate on durable record and this is treated as a
        first review. Otherwise both the previous and current candidate's
        tree SHAs are looked up through ``describe_candidate`` and handed
        to the pure classifier in ``review_drift.py``. This method never
        raises and never affects admission -- see the module docstring
        and :meth:`_run_checks`.
        """

        if self._describe_candidate is None:
            return None
        previous_sha = channel.last_delivered_candidate_sha
        if previous_sha is None:
            return classify_drift(
                previous_tree_sha=None, current_tree_sha="", changed_paths=()
            )
        previous_tree_sha, _ = self._describe_candidate(previous_sha)
        current_tree_sha, changed_paths = self._describe_candidate(
            manifest.candidate_sha
        )
        return classify_drift(
            previous_tree_sha=previous_tree_sha,
            current_tree_sha=current_tree_sha,
            changed_paths=tuple(changed_paths),
        )
