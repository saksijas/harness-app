"""Approved-merge state machine and the GitHub candidate intake gate.

INFRA-164: the only path from an approved exact-SHA verdict to a Linear Done
projection runs through :class:`IntegrationMerge`. It validates the approval
binding against the project configuration, performs the deterministic GitHub
merge, then fetches the integration branch and proves the merge result is
reachable there and carries the reviewed work before returning a
:class:`ProvenMerge` — the only token that permits projecting Done. CircleCI
is never consulted here; CI reconciliation happens at later intake
boundaries (INFRA-165).

INFRA-364: custody targets. Every stacking, publication and gated-merge
primitive in this module was written against exactly one durable row --
the project's live ``aggregate_pull_requests`` designation. A ``settling``
aggregate cannot be released or re-designated while its founding merge is
still fanning settlement out to stacked members, so a real CircleCI
failure discovered on that already-landed lineage has nowhere to bind an
independently reviewed fix: a second aggregate row would duplicate the
whole state machine, and hand-rolling a parallel admit/prepare/stack/
finalize/gate path for one corrective pull request would duplicate every
proof this module already makes once. :class:`CustodyTarget` is the
narrow abstraction that removes the duplication instead: it names EITHER
the live aggregate row OR the live ``ci_repair_custody`` row
(:mod:`hermes_orchestrator.ci_repair_custody`, migration 0116) a given
pull request number resolves to, and exposes exactly the two facts every
primitive below needs to be table-agnostic -- ``table`` (a value drawn
from the two-member whitelist :data:`CUSTODY_AGGREGATE` /
:data:`CUSTODY_REPAIR`, NEVER a user-supplied string, so every SQL
statement that interpolates it remains injection-safe) and
``designation_revision`` (the aggregate's own ``designation_revision`` for
an aggregate target, the repair row's ``custody_revision`` for a repair
target -- the same compare-and-set anchor a candidate's admission binds
to, under a different column name on each table). The repair row
deliberately mirrors the aggregate row column-for-column wherever the two
share a concept (``head_sha``/``revision``, ``founding_review_id``/
``founding_candidate_sha``, ``intent_*``, ``landed_*``), which is what
lets :func:`prove_aggregate_identity`, :meth:`AggregatePrCoordinator.
_live_aggregate_pull`, :meth:`AggregatePrCoordinator._bound_member_review`,
:meth:`AggregatePrCoordinator._prove_cumulative` and
:meth:`AggregatePrCoordinator._classify_incorporation` run UNCHANGED
against either row. ``designate``, ``redesignate_founder`` and
``release`` stay aggregate-only: there is no repair-row equivalent of
founding a designation or withdrawing one out from under stacked members
in this slice (:mod:`hermes_orchestrator.ci_repair_custody` owns
``begin``/``abandon`` for that). ``aggregate_stack_members`` and
``reviews.stack_state``/``aggregate_pr_number``/``aggregate_revision``
are already keyed by ``pr_number`` alone, with no reference to which
table designated it, so a repair PR's members are recorded there exactly
as an aggregate's are -- no schema change, and no new membership table.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.git import GitError
from hermes_orchestrator.github import (
    DiscoveredPull,
    GitHubError,
    GitHubRepositoryMismatch,
    MergeAmbiguous,
    MergeBlocked,
    MergeEffect,
    MergeEffectJournal,
    MergeResult,
    PullRequest,
    PullRequestSummary,
)
from hermes_orchestrator.manifests import CandidateManifest
from hermes_orchestrator.pull_request_ownership import (
    HarnessOpened,
    harness_opened_pulls,
    harness_ownership,
)
from hermes_orchestrator.review_intake import (
    ENQUEUE_WAIT_OPEN_PULL_REQUEST,
    AggregateFoundingSuccessorRequired,
    AggregatePrHeadDrifted,
    CandidateRejected,
    EnqueueWait,
    OpenPullRequestOccupied,
    PullRequestMergeabilityUnknown,
    StackAdmissionBinding,
    StackBaseUnproven,
    enqueue_wait_for,
)
from hermes_orchestrator.verdicts import ReviewVerdict


class ReconciliationRequired(RuntimeError):
    """The merge mutation may exist but its proof failed; keep Review open.

    Raised only after the merge call: fetch failure, unreachable merge
    commit, or a merge result unrelated to the reviewed candidate. The issue
    must stay in Review and an operator must reconcile before any retry.
    """


class MergeClient(Protocol):
    """The deterministic GitHub surface the state machine depends on."""

    def merge(
        self,
        repository: str,
        number: int,
        *,
        expected_head_sha: str,
        expected_head_ref: str,
        expected_base: str,
        effect_id: str,
        merge_method: str = "squash",
    ) -> MergeResult: ...

    def list_open_pulls(
        self, repository: str, *, base: str
    ) -> tuple[PullRequestSummary, ...]: ...

    def get_pull_request(self, repository: str, number: int) -> PullRequest: ...

    def discover_pull_request(
        self, repository: str, *, branch: str, head_sha: str
    ) -> DiscoveredPull | None: ...

    # INFRA-443: closing a pull request the queue no longer needs open.
    # ``'closed'`` when this call closed it, ``'already_closed'`` when
    # GitHub already had it closed (success, not an error), and
    # ``'head_moved'`` when ``expected_head_sha`` no longer matches the
    # live head -- zero writes, the pull request belongs to newer work.
    def close_pull_request(
        self,
        repository: str,
        number: int,
        *,
        comment: str,
        expected_head_sha: str | None = None,
    ) -> str: ...


class AncestryVerifier(Protocol):
    """The local Git evidence surface used for post-merge proofs."""

    def fetch(self, repo_path: Path, remote: str, branch: str) -> None: ...

    def is_ancestor(self, repo_path: Path, commit: str, ref: str) -> bool: ...

    def tree_of(self, repo_path: Path, commit: str) -> str: ...

    def first_parent(self, repo_path: Path, commit: str) -> str: ...

    def changed_paths(
        self, repo_path: Path, base: str, head: str
    ) -> tuple[str, ...]: ...

    def apply_to_tree(
        self, repo_path: Path, base: str, head: str, parent: str
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class ProvenMerge:
    """A merge whose result is proven reachable from the integration branch.

    ``relation`` records how the reviewed candidate relates to the merge
    commit: ``merge_commit_is_candidate`` (fast-forward), ``candidate_reachable``
    (merge commit), ``reviewed_tree_equivalent`` (squash or rebase whose
    final tree is byte-identical to the reviewed tree), or
    ``exact_pr_binding`` (squash or rebase whose exact repository, branch,
    reviewed head, base branch, merge commit, and integration reachability
    were already proven from GitHub; the PR binding is authoritative even
    when earlier commits from the same long-lived branch landed through prior
    squash merges), ``patch_equivalent`` (an unbound squash or rebase onto an
    advanced base, proven by
    an exact positional/preimage application proof: every hunk of the
    recorded candidate's exact reviewed patch is first proven to land at
    its mapped reviewed target on the merge's first parent -- shifted only
    by unrelated edits strictly above it, with any target drift, ambiguity,
    fuzz, or conflict failing closed -- and only then is the patch applied,
    in a throwaway index, reproducing the merge commit's own tree
    byte-for-byte; never a digest comparison, and never just "the context
    matched somewhere").
    This object is the only permit for a Linear Done projection.
    """

    project_key: str
    repository: str
    pr_number: int
    candidate_sha: str
    candidate_branch: str
    merge_sha: str
    integration_branch: str
    relation: str
    base_sha: str | None = None
    merge_parent_sha: str | None = None
    applied_tree_sha: str | None = None
    merge_tree_sha: str | None = None
    changed_paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _Proof:
    """Internal outcome of :meth:`IntegrationMerge._prove`.

    Carries the relation plus whatever facts the fourth relation
    (``patch_equivalent``) binds; the first three relations leave the
    bound-fact fields at their defaults.
    """

    relation: str
    base_sha: str | None = None
    merge_parent_sha: str | None = None
    applied_tree_sha: str | None = None
    merge_tree_sha: str | None = None
    changed_paths: tuple[str, ...] = ()


class IntegrationMerge:
    """Merge exactly one approved candidate and prove the result landed."""

    def __init__(
        self,
        *,
        projects: Mapping[str, ProjectConfig],
        github: MergeClient,
        git: AncestryVerifier,
    ) -> None:
        self._projects = projects
        self._github = github
        self._git = git

    def merge_approved(
        self,
        project_key: str,
        verdict: ReviewVerdict,
        *,
        effect_id: str,
        merge_method: str = "squash",
        base_sha: str | None = None,
    ) -> ProvenMerge:
        """Merge the approved exact-SHA verdict and prove integration.

        Every precondition failure raises :class:`MergeBlocked` before any
        mutation; every post-merge proof failure raises
        :class:`ReconciliationRequired` and never returns a Done permit.
        """

        project = self._projects.get(project_key)
        if project is None:
            raise MergeBlocked(f"unknown project {project_key!r}")
        if verdict.verdict != "approved" or verdict.packets:
            raise MergeBlocked("merge requires an approved verdict")
        if verdict.repository != project.github_repo:
            raise MergeBlocked(
                "approval repository does not match the project repository"
            )
        try:
            result = self._github.merge(
                project.github_repo,
                verdict.pr_number,
                expected_head_sha=verdict.reviewed_sha,
                expected_head_ref=verdict.branch,
                expected_base=project.integration_branch,
                effect_id=effect_id,
                merge_method=merge_method,
            )
        except MergeAmbiguous as error:
            raise ReconciliationRequired(
                f"merge ownership is ambiguous: {error}"
            ) from error
        proof = self._prove(
            project,
            verdict.reviewed_sha,
            result.merge_sha,
            merge_method,
            base_sha=base_sha,
            # The GitHub merge adapter re-read and matched the exact
            # repository, branch, base, and reviewed head immediately before
            # issuing this merge. A duplicated patch preimage is therefore
            # inconclusive corroboration, not a reason to strand a merge that
            # GitHub has already completed for that exact candidate.
            trust_exact_binding=True,
        )
        return ProvenMerge(
            project_key=project_key,
            repository=project.github_repo,
            pr_number=verdict.pr_number,
            candidate_sha=verdict.reviewed_sha,
            candidate_branch=verdict.branch,
            merge_sha=result.merge_sha,
            integration_branch=project.integration_branch,
            relation=proof.relation,
            base_sha=proof.base_sha,
            merge_parent_sha=proof.merge_parent_sha,
            applied_tree_sha=proof.applied_tree_sha,
            merge_tree_sha=proof.merge_tree_sha,
            changed_paths=proof.changed_paths,
        )

    def is_ancestor_commit(
        self, project_key: str, *, ancestor: str, descendant: str
    ) -> bool:
        """True iff ``ancestor`` is reachable from ``descendant``.

        INFRA-218 (S2 plumbing): the one narrow read-only ancestry
        question wake supersession needs, answered by the SAME
        ``AncestryVerifier`` port and project checkout this class
        already proves merges with (see ``prove_landed``'s reachability
        checks). Read-only: no merge, no mutation, no new git surface.
        An unknown project fails closed as ``False``; a git failure
        raises ``GitError`` for the caller to fail closed on.
        """

        project = self._projects.get(project_key)
        if project is None:
            return False
        return self._git.is_ancestor(project.repo_path, ancestor, descendant)

    def tree_of_commit(self, project_key: str, commit: str) -> str | None:
        """The commit's tree SHA, or ``None`` for an unknown project.

        Sol correction 23a25779 packet 4: a GitHub SQUASH commit has the
        integration base as its only parent, so the pull request head is
        normally NOT its ancestor even when the two trees are byte-
        identical. The founding merge's landing proof therefore accepts
        EITHER ancestry OR exact tree equality, and this is the read-only
        surface for the latter -- the same ``AncestryVerifier`` port and
        project checkout every other proof in this class uses. A git
        failure raises ``GitError`` for the caller to fail closed on.
        """

        project = self._projects.get(project_key)
        if project is None:
            return None
        return self._git.tree_of(project.repo_path, commit)

    def fetch_integration(self, project_key: str) -> None:
        """Fetch the project's integration branch, read-only, best effort.

        Ensures the local checkout can see a freshly created merge commit
        before the landing proof reads it. A git failure raises
        ``GitError``; an unknown project is a no-op.
        """

        project = self._projects.get(project_key)
        if project is None:
            return
        self._git.fetch(project.repo_path, "origin", project.integration_branch)

    def prove_landed(
        self,
        project_key: str,
        *,
        candidate_sha: str,
        candidate_branch: str,
        pr_number: int,
        merge_sha: str,
        merge_method: str = "squash",
        base_sha: str | None = None,
        exact_pr_binding: bool = False,
    ) -> ProvenMerge:
        """Prove an externally performed merge landed the reviewed work.

        INFRA-194 reconciliation: no mutation happens here — the same
        ancestry and tree proofs that gate a guarded merge run against
        the already-existing merge commit, and only a proof yields the
        ProvenMerge permit. Any failure raises
        :class:`ReconciliationRequired` and nothing may be
        reconstructed from it.

        Callers normally prove the exact GitHub PR binding before reaching
        here, so the narrow ambiguous-duplicate-hunk fallback is enabled by
        default. A caller proving a submitted SHA behind a later PR head
        passes ``exact_pr_binding=False``; ambiguity then fails closed.
        """

        project = self._projects.get(project_key)
        if project is None:
            raise MergeBlocked(f"unknown project {project_key!r}")
        proof = self._prove(
            project,
            candidate_sha,
            merge_sha,
            merge_method,
            base_sha=base_sha,
            trust_exact_binding=exact_pr_binding,
        )
        return ProvenMerge(
            project_key=project_key,
            repository=project.github_repo,
            pr_number=pr_number,
            candidate_sha=candidate_sha,
            candidate_branch=candidate_branch,
            merge_sha=merge_sha,
            integration_branch=project.integration_branch,
            relation=proof.relation,
            base_sha=proof.base_sha,
            merge_parent_sha=proof.merge_parent_sha,
            applied_tree_sha=proof.applied_tree_sha,
            merge_tree_sha=proof.merge_tree_sha,
            changed_paths=proof.changed_paths,
        )

    def _prove(
        self,
        project: ProjectConfig,
        candidate_sha: str,
        merge_sha: str,
        merge_method: str,
        *,
        base_sha: str | None = None,
        trust_exact_binding: bool = False,
    ) -> _Proof:
        """Prove the merge result carries the reviewed work, per method.

        A merge-method merge preserves commit identity, so only the exact
        candidate or candidate ancestry is proof; tree equivalence is
        accepted only for squash and rebase, whose merge commit is a new
        identity carrying the reviewed tree. When those three relations all
        fail, merge_method is squash or rebase, and the recorded candidate
        base is supplied, a fourth relation — patch equivalence against an
        advanced base — is tried before giving up. That fourth relation is
        never a digest comparison and never just "the reviewed context
        matched somewhere": it is an exact positional/preimage application
        proof. Every reviewed hunk must first be proven to land at its
        mapped reviewed target on the merge's first parent -- its mapped
        position shifted only by unrelated edits strictly above it, with a
        changed target, an ambiguous or relocated preimage, apply fuzz, or
        an unexplained applied offset all failing closed -- before the
        exact reviewed patch is applied, in a throwaway index that never
        touches the user's worktree or real index, onto the merge's first
        parent; accepted only when the resulting tree is byte-identical to
        the merge commit's own tree.

        ``trust_exact_binding`` is set only by callers that
        have already independently proven the exact GitHub PR binding,
        including ``merge_approved`` after its guarded GitHub adapter has
        matched the repository, branch, base, reviewed head, and resulting
        merge commit. After integration reachability is proven, that exact
        PR binding is authoritative for squash/rebase merges. Replaying the
        candidate's historical diff would be incorrect for a long-lived
        branch whose earlier commits already landed through prior squashes.
        Callers without that binding retain the strict patch reconstruction.
        """

        integration_ref = f"origin/{project.integration_branch}"
        try:
            self._git.fetch(project.repo_path, "origin", project.integration_branch)
        except GitError as error:
            raise ReconciliationRequired(
                f"integration fetch failed after merge: {error}"
            ) from error
        try:
            if not self._git.is_ancestor(project.repo_path, merge_sha, integration_ref):
                raise ReconciliationRequired(
                    "merge commit is not reachable from the integration branch"
                )
            if merge_sha == candidate_sha:
                return _Proof(relation="merge_commit_is_candidate")
            if self._git.is_ancestor(project.repo_path, candidate_sha, merge_sha):
                return _Proof(relation="candidate_reachable")
            if merge_method == "merge":
                raise ReconciliationRequired(
                    "merge-method merge requires candidate ancestry: tree "
                    "equivalence is not accepted as proof"
                )
            if self._git.tree_of(project.repo_path, merge_sha) == self._git.tree_of(
                project.repo_path, candidate_sha
            ):
                return _Proof(relation="reviewed_tree_equivalent")
            if merge_method in ("squash", "rebase") and base_sha is not None:
                parent = self._git.first_parent(project.repo_path, merge_sha)
                if not self._git.is_ancestor(project.repo_path, base_sha, parent):
                    raise ReconciliationRequired(
                        "candidate base is not reachable from the merge "
                        "commit's first parent"
                    )
                merge_paths = self._git.changed_paths(
                    project.repo_path, parent, merge_sha
                )
                if trust_exact_binding:
                    if not merge_paths:
                        raise ReconciliationRequired(
                            "the exact pull request merge carries no changed paths"
                        )
                    return _Proof(
                        relation="exact_pr_binding",
                        base_sha=base_sha,
                        merge_parent_sha=parent,
                        merge_tree_sha=self._git.tree_of(
                            project.repo_path, merge_sha
                        ),
                        changed_paths=merge_paths,
                    )
                candidate_paths = self._git.changed_paths(
                    project.repo_path, base_sha, candidate_sha
                )
                if not candidate_paths or candidate_paths != merge_paths:
                    raise ReconciliationRequired(
                        "merge changed paths differ from the reviewed candidate"
                    )
                applied = self._git.apply_to_tree(
                    project.repo_path, base_sha, candidate_sha, parent
                )
                merge_tree = self._git.tree_of(project.repo_path, merge_sha)
                if applied != merge_tree:
                    raise ReconciliationRequired(
                        "applying the reviewed candidate delta to the merge "
                        "parent does not reproduce the merge tree"
                    )
                return _Proof(
                    relation="patch_equivalent",
                    base_sha=base_sha,
                    merge_parent_sha=parent,
                    applied_tree_sha=applied,
                    merge_tree_sha=merge_tree,
                    changed_paths=merge_paths,
                )
        except GitError as error:
            raise ReconciliationRequired(
                f"merge ancestry proof failed: {error}"
            ) from error
        raise ReconciliationRequired(
            "merge result is unrelated to the reviewed candidate"
        )


class AggregateIdentityUnproven(RuntimeError):
    """The designated aggregate pull request's LIVE identity no longer holds.

    Sol correction 23a25779 packet 2: before this correction the intake
    gate's aggregate branch returned after only a base-ancestry proof and
    skipped every identity check the ordinary own-PR path performs, so a
    retargeted, forked, moved, drifted, or unmergeable aggregate pull
    request could still admit a stack candidate. :func:`
    prove_aggregate_identity` is the ONE place that judgement is made, and
    it is applied identically at both boundaries that can bind or extend a
    stack: candidate admission (:class:`GitHubIntakeGate`) and
    incorporation (:meth:`AggregatePrCoordinator.prepare` /
    :meth:`AggregatePrCoordinator.stack`).

    ``code`` is the machine-readable refusal so each boundary can classify
    it in its own vocabulary without re-deriving the reason.
    """

    def __init__(self, reason: str, *, code: str) -> None:
        super().__init__(reason)
        self.code = code


#: Codes :func:`prove_aggregate_identity` raises. ``head_drift`` is the
#: ONLY self-resolving one (the live head is ahead of, or behind, the
#: tracked head -- exactly the window between the Merger's push and its
#: ``aggregate-pr stack``); every other code is a structural refusal.
AGGREGATE_HEAD_DRIFT = "head_drift"
AGGREGATE_MERGEABILITY_UNKNOWN = "mergeability_unknown"

#: Sol correction b0507ba1 packet 1: the aggregate lifecycle states in
#: which members may still be admitted, reviewed and stacked, and the
#: designation is the project's live aggregate pull request.
AGGREGATE_OPEN_STATES = ("accepting", "finalizing")
#: Every non-``'closed'`` state -- the ones ``release`` and the
#: reconciliation passes still act on.
AGGREGATE_LIVE_STATES = ("accepting", "finalizing", "settling")

#: INFRA-445 slice A (migration 0131): who authorizes a designation's
#: combined head. ``'founder'`` is the existing shape and the column's
#: default, so every row written before slice A -- including
#: ``pr2-reboot``/3605 -- reads and behaves byte-identically.
#: ``'integration'`` is the Reviewer-OWNED branch, which has no founding
#: review at all (diagnosis section 5).
AUTHORITY_FOUNDER = "founder"
AUTHORITY_INTEGRATION = "integration"
AUTHORITY_KINDS = (AUTHORITY_FOUNDER, AUTHORITY_INTEGRATION)


def moved_branch_next_step(
    authority_kind: str,
    *,
    branch: str,
    head_sha: str,
    pr_number: int | None = None,
) -> str:
    """The clearing step for an aggregate branch that is not at its head.

    INFRA-445: the founder-shape correction names ``aggregate-pr
    redesignate`` for a deliberately moved branch, because on a FOUNDER
    designation the head branch is a Builder's and ``redesignate``
    re-agrees the tracked head with whatever that Builder pushed.

    On an INTEGRATION designation it does not: the branch is the
    Reviewer's own, and
    :meth:`AggregatePrCoordinator._redesignate_integration_in` refuses
    any ``--candidate`` that is not already the tracked head (its only
    job there is ``'finalizing' -> 'accepting'``; ``integrate`` and
    ``exclude`` are the only writers that move that branch). Naming
    ``redesignate`` for a moved integration branch would name a command
    that cannot clear the state it is refusing in, so this names the one
    thing that does.

    Spelled ONCE here rather than at each site that reports a moved
    branch: :meth:`AggregatePrCoordinator.reconcile`'s
    ``intent_superseded`` report and
    ``aggregate_integration.AggregateIntegrator``'s two
    ``AggregateLeaseLost`` refusals are the same fact about the same
    branch and must never drift apart.

    INFRA-480: ``authority_kind`` may also be ``CUSTODY_REPAIR`` for the
    CI-repair custody twin of ``reconcile``. ``redesignate`` never
    applies to a custody row; what clears a moved repair branch is
    restoring it, or ``ci-repair-abandon`` (accepted once the superseded
    intent is gone) followed by a fresh ``ci-repair-begin``.
    """

    if authority_kind == CUSTODY_REPAIR:
        return (
            f"this is ci-repair custody pull request #{pr_number}: restore "
            f"{branch!r} to the tracked head {head_sha}, then run "
            "aggregate-pr prepare again; or, if the branch was moved "
            f"deliberately, run ci-repair-abandon --pr {pr_number} (no "
            "intent is pending now) and ci-repair-begin again once the "
            "live head is reviewed"
        )
    if authority_kind == AUTHORITY_INTEGRATION:
        return (
            "this is a Reviewer-owned integration branch, which only "
            "aggregate-pr integrate and aggregate-pr exclude move: restore "
            f"{branch!r} to the tracked head {head_sha} (aggregate-pr "
            "redesignate never moves it), then run aggregate-pr integrate "
            "again"
        )
    return (
        "if the branch was moved deliberately, run aggregate-pr "
        "redesignate for the live head; otherwise restore the branch to "
        "the tracked head. Then run aggregate-pr integrate again"
    )


# --- INFRA-364: custody targets ---------------------------------------------

#: The two tables a :class:`CustodyTarget` may name. Never format a table
#: name into SQL from anything BUT one of these two constants.
CUSTODY_AGGREGATE = "aggregate_pull_requests"
CUSTODY_REPAIR = "ci_repair_custody"

#: The ``ci_repair_custody`` states in which a repair row admits, reviews
#: and stacks members -- the repair analogue of :data:`AGGREGATE_OPEN_STATES`.
#: There is no repair analogue of ``'settling'``: a repair row moves
#: straight from ``'finalizing'`` to ``'consumed'`` once
#: ``CiRepairCustody.consume_landed_in`` binds the landed corrective merge.
REPAIR_OPEN_STATES = ("accepting", "finalizing")

#: The repair analogue of :data:`AGGREGATE_GATED_MERGE_STATES` (defined
#: below, alongside :class:`AggregateMergeGate`): the ONE state in which a
#: repair row's founding merge may be gated and driven. Unlike the
#: aggregate, a repair row has no ``'settling'`` member-fan-out phase, so
#: only ``'finalizing'`` is gated.
REPAIR_GATED_MERGE_STATES = ("finalizing",)


@dataclass(frozen=True, slots=True)
class CustodyTarget:
    """The one durable row -- aggregate or repair custody -- a pull
    request number resolves to.

    Every stacking, publication and gated-merge primitive that used to
    read/write ``aggregate_pull_requests`` unconditionally now resolves a
    ``CustodyTarget`` first and routes through ``table``/
    ``designation_revision`` instead. ``row`` is the raw mapping (already
    materialized, e.g. via ``dict(cursor.fetchone())``) so a caller that
    needs a column neither ``designation_revision`` nor ``pr_number``
    expose can still read it directly -- both tables share enough column
    names (``head_sha``, ``revision``, ``branch``, ``repository``,
    ``founding_review_id``, ``founding_candidate_sha``, ``intent_*``) that
    most callers never need to branch on ``kind`` at all.
    """

    kind: Literal["aggregate", "repair"]
    table: str
    row: dict[str, Any]

    @property
    def designation_revision(self) -> int:
        """The compare-and-set anchor a candidate's admission binds to.

        The aggregate's own ``designation_revision`` for an aggregate
        target; the repair row's ``custody_revision`` -- its own lifecycle
        CAS anchor -- for a repair target. The two columns are different
        names for the same role: "the revision a stack admission binding
        was taken under, invalidated by a release/re-designation (or, for
        a repair row, a consume/abandon)".
        """

        if self.kind == "aggregate":
            return int(self.row["designation_revision"])
        return int(self.row["custody_revision"])

    @property
    def pr_number(self) -> int:
        return int(self.row["pr_number"])


def custody_target_for_pull(
    reader: Any,
    project_key: str,
    *,
    repository: str,
    pr_number: int,
    aggregate_states: tuple[str, ...] = AGGREGATE_LIVE_STATES,
    repair_states: tuple[str, ...] = REPAIR_OPEN_STATES,
) -> CustodyTarget | None:
    """The custody row EXACTLY matching ``(repository, pr_number)``, if any.

    Both tables are keyed so at most one row can match: an aggregate row
    is ``PRIMARY KEY (project_key)`` and a repair row is ``PRIMARY KEY
    (project_key, pr_number)`` with at most one LIVE row per project. This
    is therefore never a first-row guess -- it checks the aggregate row
    for an EXACT ``pr_number``/``repository`` match first (a repair pull
    request can never collide with it: ``CiRepairCustody.begin`` refuses
    ``CODE_CORRECTIVE_IS_AGGREGATE`` when they would), then the repair row
    the same way, and returns ``None`` when neither matches.
    """

    placeholders = ", ".join("?" for _ in aggregate_states)
    row = reader.execute(
        "SELECT * FROM aggregate_pull_requests WHERE project_key = ? AND "
        f"repository = ? AND pr_number = ? AND state IN ({placeholders})",
        (project_key, repository, pr_number, *aggregate_states),
    ).fetchone()
    if row is not None:
        return CustodyTarget(kind="aggregate", table=CUSTODY_AGGREGATE, row=dict(row))
    placeholders = ", ".join("?" for _ in repair_states)
    row = reader.execute(
        "SELECT * FROM ci_repair_custody WHERE project_key = ? AND "
        f"repository = ? AND pr_number = ? AND state IN ({placeholders})",
        (project_key, repository, pr_number, *repair_states),
    ).fetchone()
    if row is not None:
        return CustodyTarget(kind="repair", table=CUSTODY_REPAIR, row=dict(row))
    return None


def live_custody_targets(reader: Any, project_key: str) -> tuple[CustodyTarget, ...]:
    """Every live custody target for the project: the live aggregate row
    (if any) followed by the live repair row (if any).

    At most two targets, ever -- one per table, each table's own partial
    unique index enforcing at most one live row per project. Used by
    callers that must resolve a candidate's admission against "whichever
    live designation it is," such as the intake gate when exactly one
    open pull request toward the integration branch could be either.
    """

    targets: list[CustodyTarget] = []
    placeholders = ", ".join("?" for _ in AGGREGATE_LIVE_STATES)
    row = reader.execute(
        "SELECT * FROM aggregate_pull_requests WHERE project_key = ? AND "
        f"state IN ({placeholders})",
        (project_key, *AGGREGATE_LIVE_STATES),
    ).fetchone()
    if row is not None:
        targets.append(
            CustodyTarget(kind="aggregate", table=CUSTODY_AGGREGATE, row=dict(row))
        )
    placeholders = ", ".join("?" for _ in REPAIR_OPEN_STATES)
    row = reader.execute(
        "SELECT * FROM ci_repair_custody WHERE project_key = ? AND "
        f"state IN ({placeholders})",
        (project_key, *REPAIR_OPEN_STATES),
    ).fetchone()
    if row is not None:
        targets.append(
            CustodyTarget(kind="repair", table=CUSTODY_REPAIR, row=dict(row))
        )
    return tuple(targets)


def binding_for_target(target: CustodyTarget) -> StackAdmissionBinding:
    """The immutable admission binding a live custody target proves.

    The repair analogue of :func:`binding_for_row`: ``aggregate_revision``
    is ``target.designation_revision`` (the repair row's own
    ``custody_revision`` for a repair target), so a candidate admitted as
    a repair-custody stack member carries the SAME binding shape
    (:class:`~hermes_orchestrator.review_intake.StackAdmissionBinding`)
    an aggregate stack member does -- ``aggregate_pr_number`` names the
    corrective PR, and the incorporation compare-and-set
    (:meth:`AggregatePrCoordinator._bound_member_review`) never has to
    know which table authorized it.

    Sol correction 558fe7f6 packet 1: for a ``kind="repair"`` target,
    ``custody_id`` is set from the row's own immutable attempt identity,
    so :func:`consume_admitted_binding` can refuse a binding whose
    custody attempt was abandoned and replaced even when the replacement
    row's ``custody_revision`` numerically collides with the one the
    binding was admitted under. An aggregate target has no such concept
    (a designation is redesignated/released, never abandoned and
    reminted under a fresh identity at the same revision), so
    ``custody_id`` stays ``None`` for ``kind="aggregate"`` -- byte-for-
    byte the pre-existing behavior.
    """

    return StackAdmissionBinding(
        aggregate_pr_number=target.pr_number,
        aggregate_revision=target.designation_revision,
        aggregate_head_sha=str(target.row["head_sha"]),
        repository=str(target.row["repository"]),
        branch=str(target.row["branch"]),
        custody_id=str(target.row["custody_id"]) if target.kind == "repair" else None,
    )


def prove_aggregate_identity(
    project: ProjectConfig, pull: PullRequest, row: Mapping[str, Any]
) -> None:
    """Re-prove the aggregate PR's full live identity against its row.

    The identical judgement the ordinary own-PR intake path makes about
    the one open pull request -- open, non-draft, same repository for
    both head and base, based on the configured integration branch,
    cleanly mergeable -- plus the two facts an aggregate designation adds:
    the branch and the head SHA must still be exactly the ones the durable
    row tracks. Raises :class:`AggregateIdentityUnproven`; returns
    ``None`` when every check holds.
    """

    number = int(row["pr_number"])
    if pull.repository != project.github_repo:
        raise AggregateIdentityUnproven(
            f"aggregate pull request #{number} is in repository "
            f"{pull.repository!r}, not {project.github_repo!r}",
            code="foreign_repository",
        )
    if pull.state != "open" or pull.merged:
        raise AggregateIdentityUnproven(
            f"aggregate pull request #{number} is no longer open",
            code="closed",
        )
    if pull.draft:
        raise AggregateIdentityUnproven(
            f"aggregate pull request #{number} is a draft",
            code="draft",
        )
    if (
        pull.head_repository != project.github_repo
        or pull.base_repository != project.github_repo
    ):
        raise AggregateIdentityUnproven(
            f"aggregate pull request #{number} head or base repository is "
            f"not the project repository {project.github_repo!r}",
            code="foreign_repository",
        )
    if pull.base_ref != project.integration_branch:
        raise AggregateIdentityUnproven(
            f"aggregate pull request #{number} base {pull.base_ref!r} is "
            f"not the integration branch {project.integration_branch!r}",
            code="retargeted_base",
        )
    if pull.head_ref != str(row["branch"]):
        raise AggregateIdentityUnproven(
            f"aggregate pull request #{number} head branch moved from "
            f"{str(row['branch'])!r} to {pull.head_ref!r}",
            code="moved_branch",
        )
    if pull.head_sha != str(row["head_sha"]):
        raise AggregateIdentityUnproven(
            f"aggregate pull request #{number} live head {pull.head_sha} "
            f"is not the tracked head {row['head_sha']!s}",
            code=AGGREGATE_HEAD_DRIFT,
        )
    if pull.mergeable is None:
        raise AggregateIdentityUnproven(
            f"aggregate pull request #{number} mergeability is not yet "
            "computed",
            code=AGGREGATE_MERGEABILITY_UNKNOWN,
        )
    if pull.mergeable is not True:
        raise AggregateIdentityUnproven(
            f"aggregate pull request #{number} is not proven cleanly "
            "mergeable",
            code="not_mergeable",
        )


def open_aggregate_row(
    database: Database,
    project_key: str,
    *,
    states: tuple[str, ...] = AGGREGATE_OPEN_STATES,
) -> dict[str, Any] | None:
    """The project's live aggregate-PR designation row, or ``None``.

    Sol correction b0507ba1 packet 1: ``states`` distinguishes the two
    readers. ADMITTING a new stack member requires ``'accepting'`` alone
    -- once ``finalize`` has authorized a combined head, admitting another
    member into this aggregate would bind work the authorized head cannot
    contain, so the intake gate falls back to the ordinary self-resolving
    ``OpenPullRequestOccupied`` wait. CONSUMING a binding that was already
    taken accepts ``'finalizing'`` too, so an in-flight settlement is
    never stranded by the transition.
    """

    placeholders = ", ".join("?" for _ in states)
    row = database.execute(
        "SELECT * FROM aggregate_pull_requests WHERE project_key = ? "
        f"AND state IN ({placeholders})",
        (project_key, *states),
    ).fetchone()
    return None if row is None else dict(row)


def aggregate_founding_sha(connection: Any, row: Mapping[str, Any]) -> str | None:
    """The candidate SHA the aggregate row's FOUNDING identity names.

    Sol correction ad0a8238 packet 1: the founding identity is one fact
    with two durable spellings -- ``founding_candidate_sha`` (bound by a
    ``designate``/``redesignate`` that ran before the candidate's review
    row existed) and ``founding_review_id`` (filled atomically when that
    review row is inserted). Both must resolve to the SAME commit, and
    every authority decision on the pull request's own branch is made
    against that commit rather than against a review id that a founding
    correction silently supersedes.

    ``connection`` is any object exposing ``execute`` -- a live
    transaction connection or the :class:`Database` itself -- so the
    lookup always happens on the caller's own read.
    """

    columns = set(row.keys())
    candidate = (
        row["founding_candidate_sha"] if "founding_candidate_sha" in columns else None
    )
    if candidate:
        return str(candidate)
    review_id = row["founding_review_id"] if "founding_review_id" in columns else None
    if not review_id:
        return None
    found = connection.execute(
        "SELECT reviewed_sha FROM reviews WHERE review_id = ?",
        (str(review_id),),
    ).fetchone()
    return None if found is None else str(found["reviewed_sha"])


def binding_for_row(row: Mapping[str, Any]) -> StackAdmissionBinding:
    """The immutable admission binding an open aggregate row proves."""

    return StackAdmissionBinding(
        aggregate_pr_number=int(row["pr_number"]),
        aggregate_revision=int(row["designation_revision"]),
        aggregate_head_sha=str(row["head_sha"]),
        repository=str(row["repository"]),
        branch=str(row["branch"]),
    )


def prove_stack_admission(
    *,
    database: Database,
    github: MergeClient,
    project: ProjectConfig,
    project_key: str,
    candidate_branch: str,
) -> StackAdmissionBinding | None:
    """The custody binding this candidate would be admitted under.

    ``None`` -- with zero GitHub reads -- for every project with no
    ACCEPTING aggregate designation or repair custody, and for a
    candidate whose own branch IS that designation's own branch (that
    candidate is the founding one, reviewed through the ordinary own-PR
    path). Otherwise the live pull request is read and
    :func:`prove_aggregate_identity` must hold, translated into the
    intake vocabulary so a self-resolving window
    (``head_drift``/``mergeability_unknown``) never files a structural
    defect.

    Shared verbatim by :class:`GitHubIntakeGate` (the authoritative
    admission boundary) and by ``MergerTurnService``'s approval path, so
    the two can never disagree about whether a candidate is a stack
    member (Sol correction 23a25779 packets 1 and 2).

    INFRA-364: there is no exact ``pr_number`` to resolve a
    :class:`CustodyTarget` by until AFTER discovering which table is
    live and accepting -- unlike :func:`consume_admitted_binding` below,
    which already holds the durable binding's own ``pr_number`` --  so
    this discovery mirrors :meth:`GitHubIntakeGate._designated_aggregate_pr`
    / :meth:`GitHubIntakeGate._repair_custody_pr`: the ACCEPTING aggregate
    row first (byte-for-byte the prior lookup and refusal wording), then,
    only when none is live, the accepting ``ci_repair_custody`` row.
    """

    row = open_aggregate_row(database, project_key, states=("accepting",))
    kind: Literal["aggregate", "repair"] = "aggregate"
    if row is None:
        repair_row = database.execute(
            "SELECT * FROM ci_repair_custody WHERE project_key = ? "
            "AND state = 'accepting'",
            (project_key,),
        ).fetchone()
        if repair_row is None:
            return None
        row = dict(repair_row)
        kind = "repair"
    if str(row["branch"]) == candidate_branch:
        return None
    if str(row["repository"]) != project.github_repo:
        raise CandidateRejected(
            "the designated aggregate pull request is in a different "
            "repository than the project"
        )
    try:
        pull = github.get_pull_request(project.github_repo, int(row["pr_number"]))
    except GitHubError as error:
        raise CandidateRejected(
            f"could not read the aggregate pull request: {error}"
        ) from error
    try:
        prove_aggregate_identity(project, pull, row)
    except AggregateIdentityUnproven as unproven:
        if unproven.code == AGGREGATE_MERGEABILITY_UNKNOWN:
            raise PullRequestMergeabilityUnknown(str(unproven)) from unproven
        if unproven.code == AGGREGATE_HEAD_DRIFT:
            # Self-resolving: exactly the window between the Merger's
            # ``aggregate-pr prepare``/push and its ``aggregate-pr
            # stack``. A structural rejection here would file a
            # coordinator action for a state that clears itself.
            raise StackBaseUnproven(str(unproven)) from unproven
        raise CandidateRejected(str(unproven)) from unproven
    if kind == "aggregate":
        return binding_for_row(row)
    return binding_for_target(
        CustodyTarget(kind="repair", table=CUSTODY_REPAIR, row=row)
    )


class StackBindingUnavailable(CandidateRejected):
    """Sol correction b0507ba1 packet 2: the DURABLE admission binding a
    branch-mismatched candidate needs is absent, or no longer names the
    live designation.

    Never re-proved into whichever designation happens to be open. The
    binding is written by ``CodexMerger.admit_wake`` in the same
    transaction that admits the wake; a resume that cannot find it (a
    crash before this correction shipped, a wake admitted under a
    designation that has since been released) or that finds one naming a
    different pull request or designation revision refuses here, with
    zero durable writes, leaving both the wake row and the submitted
    verdict exactly as they were. The candidate is retryable the moment a
    matching designation is live again; it is never silently rebound.

    ``code`` (Sol correction 558fe7f6 packet 1) is a stable typed reason
    on this SAME refusal vocabulary, optional so every pre-existing
    raise site (all four other refusals below, none of which pass it)
    keeps its exact prior behavior. :data:`STACK_BINDING_CUSTODY_REPLACED`
    is the one new value: a binding's ``custody_id`` no longer names the
    live ``ci_repair_custody`` row, because that custody attempt was
    abandoned and a fresh one begun for the same pull request -- distinct
    from :data:`STACK_BINDING_STALE_REVISION`, the ordinary numeric
    revision mismatch, because a replaced custody attempt can present the
    identical revision number the original attempt started at.
    """

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


#: :class:`StackBindingUnavailable` codes. The four pre-existing refusals
#: in :func:`consume_admitted_binding` are not individually named here --
#: they predate this vocabulary and are still distinguished by message
#: text only, unchanged. Only the new packet-1 refusal is typed.
STACK_BINDING_CUSTODY_REPLACED = "stack_binding_custody_replaced"


def consume_admitted_binding(
    *,
    database: Database,
    project_key: str,
    candidate_branch: str,
    durable: StackAdmissionBinding | None,
) -> StackAdmissionBinding | None:
    """The binding a settlement may consume, or a typed refusal.

    ``None`` -- the ordinary, non-stack candidate -- for a project with no
    live aggregate designation or repair custody, and for the FOUNDING
    candidate (whose own branch IS that designation's pull request's
    branch). Otherwise ``durable`` is the only acceptable source: it is
    compared against the live designation and returned verbatim, or
    refused.

    Deliberately performs NO GitHub read and no identity re-proof. The
    identity was proven once, at the authoritative admission boundary,
    and recorded; this is the compare-and-set that consumes it.

    INFRA-364: when ``durable`` is bound, its own ``repository``/
    ``aggregate_pr_number`` resolve the EXACT live :class:`CustodyTarget`
    via :func:`custody_target_for_pull` (aggregate first, then repair --
    the two tables can never both own the same ``pr_number``), and
    ``target.designation_revision`` is compared exactly where the
    aggregate's own ``designation_revision`` was compared before. The
    "no live row at all" and "a DIFFERENT pull request is live" aggregate
    refusals are reproduced byte-for-byte by falling back to
    :func:`open_aggregate_row` only once ``custody_target_for_pull`` has
    found no exact match -- distinguishing them is not something a single
    exact-match lookup can do on its own, and a repair row's ``pr_number``
    is always exactly its own so there is no repair analogue of "a
    different one is live" to preserve.
    """

    if durable is not None:
        target = custody_target_for_pull(
            database,
            project_key,
            repository=durable.repository,
            pr_number=durable.aggregate_pr_number,
            aggregate_states=AGGREGATE_OPEN_STATES,
            repair_states=REPAIR_OPEN_STATES,
        )
        if target is None:
            row = open_aggregate_row(database, project_key)
            if row is None:
                raise StackBindingUnavailable(
                    "this candidate was admitted as a stack member of "
                    f"pull request #{durable.aggregate_pr_number}, but the "
                    "project has no live aggregate designation; the binding is "
                    "retained and refused rather than rebound"
                )
            raise StackBindingUnavailable(
                "this candidate was admitted as a stack member of pull "
                f"request #{durable.aggregate_pr_number}, but the live "
                f"designation is #{row['pr_number']}; the binding is "
                "retained and refused rather than rebound"
            )
        if durable.custody_id is not None and (
            target.kind != "repair"
            or str(target.row.get("custody_id")) != durable.custody_id
        ):
            # Sol correction 558fe7f6 packet 1: ``custody_target_for_pull``
            # matched this ``(repository, pr_number)`` to a LIVE row, but
            # a live row is not necessarily the SAME durable attempt --
            # ``CiRepairCustody.abandon`` followed by a fresh ``begin``
            # for the identical pull request mints a new ``custody_id``
            # and restarts ``custody_revision`` at 1, so the revision
            # check below alone could pass against a replacement attempt
            # that happens to share the original's numeric revision. Only
            # a binding proven against a live repair custody row ever
            # carries a ``custody_id`` (:func:`binding_for_target`), so
            # this branch can never fire for an aggregate-designation
            # binding -- ``target.kind != "repair"`` here means the
            # binding named a repair custody attempt that has since gone
            # terminal and the SAME ``pr_number`` was re-designated as
            # the aggregate itself, an even stronger mismatch than a
            # replaced custody row.
            raise StackBindingUnavailable(
                "this candidate was admitted under ci-repair custody "
                f"attempt {durable.custody_id!r} for pull request "
                f"#{durable.aggregate_pr_number}, but that custody attempt "
                "is no longer live (it was abandoned and, if a fresh "
                "custody was since begun for the same pull request, "
                "replaced by a different attempt); the binding is "
                "retained and refused rather than rebound onto the "
                "replacement",
                code=STACK_BINDING_CUSTODY_REPLACED,
            )
        if target.designation_revision != durable.aggregate_revision:
            raise StackBindingUnavailable(
                "this candidate was admitted under aggregate designation "
                f"revision {durable.aggregate_revision}, but the live "
                f"designation revision is {target.designation_revision} "
                "(the aggregate PR was released or re-designated since "
                "admission); the binding is retained and refused rather "
                "than rebound"
            )
        return StackAdmissionBinding(
            aggregate_pr_number=durable.aggregate_pr_number,
            aggregate_revision=durable.aggregate_revision,
            aggregate_head_sha=durable.aggregate_head_sha,
            repository=str(target.row["repository"]),
            branch=str(target.row["branch"]),
            custody_id=durable.custody_id,
        )
    row = open_aggregate_row(database, project_key)
    if row is not None:
        # Byte-for-byte the prior aggregate-only branch: an accepting or
        # finalizing aggregate is live, so no repair custody can be too
        # (``CiRepairCustody.begin`` requires the aggregate ``'settling'``)
        # -- this is the SAME row and the SAME refusal wording as before.
        if str(row["branch"]) == candidate_branch:
            return None
        raise StackBindingUnavailable(
            f"candidate branch {candidate_branch!r} is not the aggregate pull "
            f"request #{row['pr_number']}'s branch {str(row['branch'])!r}, and "
            "no durable stack admission binding was recorded for it; refusing "
            "rather than re-proving it into the currently open designation"
        )
    repair_placeholders = ", ".join("?" for _ in REPAIR_OPEN_STATES)
    repair_row = database.execute(
        "SELECT * FROM ci_repair_custody WHERE project_key = ? "
        f"AND state IN ({repair_placeholders})",
        (project_key, *REPAIR_OPEN_STATES),
    ).fetchone()
    if repair_row is None or str(repair_row["branch"]) == candidate_branch:
        return None
    raise StackBindingUnavailable(
        f"candidate branch {candidate_branch!r} is not the ci-repair "
        f"custody pull request #{repair_row['pr_number']}'s branch "
        f"{str(repair_row['branch'])!r}, and no durable stack admission "
        "binding was recorded for it; refusing rather than re-proving it "
        "into the currently open designation"
    )


class GitHubIntakeGate:
    """INFRA-164 implementation of the review-intake validation port.

    Runs after local candidate validation and before the admission
    compare-and-swap. It is strictly read-only: it proves the candidate is
    the head of at most one open pull request toward the integration branch
    — the one-PR-at-a-time invariant — and fails closed by raising
    :class:`CandidateRejected` on any mismatch. A clean pushed candidate
    with zero open pull requests is admitted without further checks: the
    freeze gate already proved the pushed head, branch, and base, and the
    Merger (Sol) creates and owns the sole pull request (INFRA-202).

    INFRA-288: when ``database`` and ``git`` are wired and the project has
    an open aggregate pull request designated (``aggregate_pull_requests``,
    see :class:`AggregatePrCoordinator`), a candidate whose branch differs
    from that pull request's branch is no longer an :class:`
    OpenPullRequestOccupied` refusal. It is admitted for independent
    review as a stack member once its base commit is read-only proven an
    ancestor of the aggregate PR's head (or of the configured integration
    branch) -- the operator's chosen "one open PR with Merger-owned
    stacking" path. Both ``database`` and ``git`` default to ``None`` so
    every existing composition of this gate (no knowledge of aggregate
    PRs at all) keeps its exact prior behavior byte-for-byte; stacking is
    only possible once a caller wires both.
    """

    def __init__(
        self,
        *,
        projects: Mapping[str, ProjectConfig],
        github: MergeClient,
        database: Database | None = None,
        git: AncestryVerifier | None = None,
        harness_opened: HarnessOpened | None = None,
    ) -> None:
        self._projects = projects
        self._github = github
        self._database = database
        self._git = git
        # INFRA-532: "did the Harness open this pull request?"
        # (``pull_request_ownership``). Derived from ``database`` when not
        # given; a caller that wants ONLY the ownership filter, without
        # the aggregate/repair stacking paths ``database`` also switches
        # on (``codex_merger.github_administrative_reproof``), passes it
        # alone. Neither is a composition error, never "count every
        # pull request".
        if harness_opened is None:
            if database is None:
                raise TypeError(
                    "GitHubIntakeGate needs harness_opened= or database= "
                    "(INFRA-532: only pull requests the Harness opened count)"
                )
            harness_opened = harness_ownership(database)
        self._harness_opened = harness_opened

    def _list_harness_pulls(
        self, project_key: str, project: ProjectConfig
    ) -> Sequence[PullRequestSummary]:
        """INFRA-532: the open pull requests toward the integration
        branch that the Harness opened. Every other one -- a human's, or
        the operator's own under the shared login -- is invisible to the
        one-open-pull-request count, the stray list and the slot wait."""

        summaries = self._github.list_open_pulls(
            project.github_repo, base=project.integration_branch
        )
        return harness_opened_pulls(self._harness_opened, project_key, summaries)

    def _aggregate_row_for_pull(
        self,
        project_key: str,
        pull: PullRequest,
        *,
        states: tuple[str, ...],
    ) -> dict[str, Any] | None:
        """The aggregate-PR row -- in one of ``states`` -- naming exactly
        this ``pull``'s repository and number, if any is wired.

        Shared by every caller below that needs to know whether the ONE
        currently open pull request IS a durable aggregate designation:
        only ``states`` differs between them (INFRA-372 correction --
        previously duplicated verbatim as ``_designated_aggregate_pr``'s
        ``'accepting'``-only read and ``_own_branch_aggregate``'s
        :data:`AGGREGATE_LIVE_STATES` read).
        """

        if self._database is None:
            return None
        placeholders = ", ".join("?" for _ in states)
        row = self._database.execute(
            "SELECT * FROM aggregate_pull_requests WHERE project_key = ? "
            f"AND state IN ({placeholders})",
            (project_key, *states),
        ).fetchone()
        if row is None:
            return None
        if row["repository"] != pull.repository or row["pr_number"] != pull.number:
            return None
        return dict(row)

    def _designated_aggregate_pr(
        self, project_key: str, pull: PullRequest
    ) -> dict[str, Any] | None:
        """The open aggregate-PR row matching ``pull``, if any is wired.

        Packet 1: only an ACCEPTING aggregate admits a new member for
        INTEGRATION (review/stacking) -- see :meth:`_validate_stack_member`.
        """

        return self._aggregate_row_for_pull(project_key, pull, states=("accepting",))

    def _repair_custody_pr(
        self, project_key: str, pull: PullRequest
    ) -> dict[str, Any] | None:
        """INFRA-364: the open ``ci_repair_custody`` row matching ``pull``.

        The repair analogue of :meth:`_designated_aggregate_pr`: only an
        ``'accepting'`` repair custody admits new members -- a
        ``'finalizing'`` row has already authorized a combined head, and
        admitting another member into it would bind work the authorized
        head cannot contain, exactly as for the aggregate.
        """

        if self._database is None:
            return None
        row = self._database.execute(
            "SELECT * FROM ci_repair_custody WHERE project_key = ? "
            "AND state = 'accepting'",
            (project_key,),
        ).fetchone()
        if row is None:
            return None
        if row["repository"] != pull.repository or row["pr_number"] != pull.number:
            return None
        return dict(row)

    def _own_branch_repair(
        self, project_key: str, pull: PullRequest
    ) -> dict[str, Any] | None:
        """INFRA-364: the LIVE ``ci_repair_custody`` row this pull request
        IS, if any -- the repair analogue of :meth:`_own_branch_aggregate`.

        Every ``REPAIR_OPEN_STATES`` state counts (there is no repair
        analogue of ``'settling'``), consulted on the corrective pull
        request's OWN branch.
        """

        if self._database is None:
            return None
        placeholders = ", ".join("?" for _ in REPAIR_OPEN_STATES)
        row = self._database.execute(
            "SELECT * FROM ci_repair_custody WHERE project_key = ? "
            f"AND state IN ({placeholders})",
            (project_key, *REPAIR_OPEN_STATES),
        ).fetchone()
        if row is None:
            return None
        if row["repository"] != pull.repository or row["pr_number"] != pull.number:
            return None
        return dict(row)

    def _own_branch_aggregate(
        self, project_key: str, pull: PullRequest
    ) -> dict[str, Any] | None:
        """The LIVE aggregate row this same-branch pull request IS, if any.

        Sol correction ad0a8238 packet 1. Deliberately wider than
        :meth:`_designated_aggregate_pr`, in two ways:

        - every LIVE state counts, not only ``'accepting'``. A
          ``'finalizing'`` or ``'settling'`` aggregate has already
          authorized (or landed) an exact combined head; admitting a new
          ordinary review of its branch then would be strictly worse than
          doing so while it is still accepting.
        - it is consulted on the pull request's OWN branch, which is
          exactly the path the previous correction left unguarded.
        """

        return self._aggregate_row_for_pull(
            project_key, pull, states=AGGREGATE_LIVE_STATES
        )

    def _prove_founding_authority(
        self,
        candidate: CandidateManifest,
        pull: PullRequest,
        aggregate: Mapping[str, Any],
        *,
        kind: Literal["aggregate", "repair"] = "aggregate",
    ) -> None:
        """Aggregate (or repair custody) identity is authoritative on the
        PR's OWN branch too.

        Sol correction ad0a8238 packet 1. Read-only, zero durable writes,
        and it never ADMITS anything by itself -- it only refuses. Two
        facts are re-proven before the ordinary own-PR checks resume:

        1. the LIVE pull-request head is still the head the designation
           row tracks. A same-branch head that moved out of band -- a
           forced push, a corrected founder, anything -- is refused here
           rather than becoming an ordinary exact-head review that could
           merge the pull request while it is still accepting members.
           The durable row is not touched: neither ``head_sha`` nor
           either revision is mutated, exactly as ``designate``'s own
           replay refuses to bless an unrecorded push.
        2. that head is the FOUNDING candidate this designation binds. A
           corrected founder is a real and expected transition, but for
           an aggregate it is admitted only after ``aggregate-pr
           redesignate`` has durably transferred the founding identity to
           the corrected SHA; until then the refusal names that command.
           INFRA-364: a repair custody row has no redesignate-equivalent
           in this slice -- ``ci_repair_custody`` owns only ``begin`` and
           ``abandon`` -- so the repair refusal instead names the
           existing recovery: abandon the custody and bind a fresh one.
        """

        assert self._database is not None
        number = int(aggregate["pr_number"])
        tracked = str(aggregate["head_sha"])
        noun = "designated aggregate pull request" if kind == "aggregate" else (
            "ci-repair custody pull request"
        )
        if pull.head_sha != tracked:
            recovery = (
                "run aggregate-pr redesignate for a corrected founding "
                "candidate, or aggregate-pr reconcile/release for an "
                "unrecorded push"
                if kind == "aggregate"
                else (
                    "no founding-correction path exists for corrective "
                    "custody in this slice; reconcile or abandon and "
                    "re-bind the custody for an unrecorded push"
                )
            )
            raise AggregatePrHeadDrifted(
                f"the {noun} #{number} live head {pull.head_sha} is not "
                f"the tracked authorized head {tracked}; the candidate is "
                f"not admitted as an ordinary review of the branch -- "
                f"{recovery}"
            )
        if candidate.candidate_sha != tracked:
            # Not this pull request's head at all: the ordinary own-PR
            # check below rejects it with its existing wording.
            return
        founding = aggregate_founding_sha(self._database, aggregate)
        if founding is not None and candidate.candidate_sha == founding:
            return
        if kind == "aggregate":
            raise AggregateFoundingSuccessorRequired(
                f"candidate {candidate.candidate_sha} is the live head of "
                f"the {noun} #{number}, but the aggregate's founding "
                f"candidate is {founding!r}; run aggregate-pr redesignate "
                f"--project <P> --pr {number} --candidate "
                f"{candidate.candidate_sha} --expected-revision <REV> to "
                "transfer the founding identity before this candidate can "
                "be reviewed"
            )
        raise AggregateFoundingSuccessorRequired(
            f"candidate {candidate.candidate_sha} is the live head of the "
            f"{noun} #{number}, but the custody's founding candidate is "
            f"{founding!r}; no founding-correction path exists for "
            "corrective custody in this slice -- this candidate cannot be "
            "reviewed until the custody is abandoned and re-bound"
        )

    def _validate_stack_member(
        self,
        project: ProjectConfig,
        candidate: CandidateManifest,
        pull: PullRequest,
        target: CustodyTarget,
    ) -> StackAdmissionBinding:
        """Read-only proof that ``candidate`` may stack onto ``pull``.

        Sol correction 23a25779 packet 2: this branch now proves the FULL
        live pull-request identity exactly as the own-PR path does --
        open, non-draft, same repository for head and base, base == the
        integration branch, branch and head SHA still the ones the
        durable designation tracks, cleanly mergeable
        (:func:`prove_aggregate_identity`) -- before the base-reachability
        proof below. It then returns the exact
        :class:`~hermes_orchestrator.review_intake.StackAdmissionBinding`
        the candidate is admitted under, so verdict recording and
        incorporation consume that binding instead of re-deriving
        membership from whichever designation row happens to be open
        later.

        INFRA-364: ``target`` may name either the live aggregate row or
        the live ``ci_repair_custody`` row -- :func:`prove_aggregate_identity`
        reads only ``repository``/``branch``/``head_sha``/``pr_number``
        columns, which both tables carry identically, so this proof is
        unchanged either way; only the returned binding's
        ``aggregate_revision`` differs (``target.designation_revision``:
        the aggregate's ``designation_revision`` or the repair row's own
        ``custody_revision``).
        """

        aggregate = target.row
        try:
            prove_aggregate_identity(project, pull, aggregate)
        except AggregateIdentityUnproven as unproven:
            if unproven.code == AGGREGATE_MERGEABILITY_UNKNOWN:
                raise PullRequestMergeabilityUnknown(str(unproven)) from unproven
            if unproven.code == AGGREGATE_HEAD_DRIFT:
                raise StackBaseUnproven(str(unproven)) from unproven
            raise CandidateRejected(str(unproven)) from unproven
        if self._git is None:
            raise StackBaseUnproven(
                "no ancestry verifier is wired; the candidate's base "
                "cannot be proven against the aggregate pull request head"
            )
        try:
            self._git.fetch(project.repo_path, "origin", pull.head_ref)
            self._git.fetch(project.repo_path, "origin", project.integration_branch)
            contained = self._git.is_ancestor(
                project.repo_path, candidate.base_sha, pull.head_sha
            ) or self._git.is_ancestor(
                project.repo_path, candidate.base_sha, project.integration_branch
            )
        except GitError as error:
            raise StackBaseUnproven(
                f"could not prove the candidate base against the "
                f"aggregate pull request head: {error}"
            ) from error
        if not contained:
            raise StackBaseUnproven(
                "the candidate's base commit is not yet an ancestor of "
                "the aggregate pull request head or the integration branch"
            )
        return binding_for_target(target)

    def _open_project_pull(
        self,
        project_key: str,
        project: ProjectConfig,
        *,
        summaries: Sequence[PullRequestSummary] | None = None,
    ) -> PullRequest | None:
        """The one open pull request toward the integration branch, or
        ``None``. Raises :class:`CandidateRejected` when more than one is
        open -- at INTEGRATION (:meth:`validate`) nothing may be approved
        or merged while that is true. QUEUE ADMISSION
        (:meth:`validate_enqueue`) reads the same listing but queues the
        submitter instead (INFRA-404), passing it in as ``summaries``.
        """

        if summaries is None:
            summaries = self._list_harness_pulls(project_key, project)
        if len(summaries) == 0:
            return None
        if len(summaries) > 1:
            numbers = ", ".join(f"#{summary.number}" for summary in summaries)
            raise CandidateRejected(
                "at most one open pull request toward the integration "
                f"branch is permitted, found {len(summaries)} ({numbers}); "
                "the Coordinator closes the stray one (gh pr close <n>)"
            )
        # The list schema carries no merge-decision fields; eligibility is
        # always decided on a fresh full read of the one listed pull request.
        try:
            pull = self._github.get_pull_request(
                project.github_repo, summaries[0].number
            )
        except GitHubError as error:
            raise CandidateRejected(
                f"could not read the open pull request: {error}"
            ) from error
        if pull.state != "open" or pull.merged:
            raise CandidateRejected("the pull request is no longer open")
        if pull.draft:
            raise CandidateRejected("the open pull request is a draft")
        return pull

    def _stray_pull_numbers(
        self, project_key: str, summaries: Sequence[PullRequestSummary]
    ) -> tuple[int, ...]:
        """INFRA-404: with more than one pull request open, the numbers
        the Coordinator is asked to close.

        INFRA-532: ``summaries`` holds only pull requests the Harness
        opened (:meth:`_list_harness_pulls`) -- a pull request anyone
        else opened is invisible and is never named here, so the
        Coordinator is never asked to close it. Among the Harness's own,
        a LIVE aggregate designation or CI-repair custody
        (:func:`custody_target_for_pull`) is never offered up, so the
        pull request the Reviewer is stacking into stays open; when
        every one is such a custody (or no database is wired), every
        pull request after the oldest."""

        if self._database is not None:
            database = self._database
            stray = tuple(
                summary.number
                for summary in summaries
                if custody_target_for_pull(
                    database,
                    project_key,
                    repository=summary.repository,
                    pr_number=summary.number,
                )
                is None
            )
            if stray and len(stray) < len(summaries):
                return stray
        return tuple(sorted(summary.number for summary in summaries)[1:])

    def _validate_own_pull(
        self,
        project: ProjectConfig,
        project_key: str,
        candidate: CandidateManifest,
        pull: PullRequest,
    ) -> None:
        """Prove ``candidate`` is the exact, cleanly-mergeable head of
        ``pull`` -- the open pull request that IS its own branch.

        Shared verbatim by :meth:`validate` and :meth:`validate_enqueue`
        (INFRA-372): a candidate's own pull-request identity is proven
        identically whether the caller is admitting it for review/merge
        or only deciding whether it may be durably enqueued. Nothing here
        is about aggregate STACKING (a different branch) -- it is the
        ordinary one-PR-at-a-time identity proof, unchanged since INFRA-164.

        INFRA-364: the founding-authority proof below runs identically
        whether this pull request IS the live aggregate or the live
        ci-repair custody -- see :meth:`_own_branch_aggregate` and
        :meth:`_own_branch_repair`.
        """

        # Sol correction ad0a8238 packet 1: the own-branch path is NOT a
        # hole in the aggregate's authority. When this very pull request
        # is the project's designated aggregate, the live head is
        # re-proven against the tracked head and the founding identity
        # before any of the ordinary own-PR checks below may admit it.
        # INFRA-364: the same is true when it is instead the live
        # ci-repair custody's own pull request.
        own_branch_aggregate = self._own_branch_aggregate(project_key, pull)
        if own_branch_aggregate is not None:
            self._prove_founding_authority(
                candidate, pull, own_branch_aggregate, kind="aggregate"
            )
        else:
            own_branch_repair = self._own_branch_repair(project_key, pull)
            if own_branch_repair is not None:
                self._prove_founding_authority(
                    candidate, pull, own_branch_repair, kind="repair"
                )
        if pull.head_sha != candidate.candidate_sha:
            raise CandidateRejected(
                "the open pull request head is not the candidate SHA"
            )
        if pull.base_ref != project.integration_branch:
            raise CandidateRejected(
                "the open pull request base is not the integration branch"
            )
        if pull.mergeable is not None and pull.mergeable is not True:
            raise CandidateRejected(
                "the open pull request is not proven cleanly mergeable"
            )
        if (
            pull.head_repository != project.github_repo
            or pull.base_repository != project.github_repo
        ):
            raise CandidateRejected(
                "the open pull request repository does not match the project"
            )
        # INFRA-404: the uncomputed-mergeability WAIT is decided LAST, so
        # every structural refusal above (a computed conflict, a foreign
        # repository) still wins over it. QUEUE ADMISSION turns this typed
        # wait into a durable pending entry (``validate_enqueue``);
        # INTEGRATION (``validate``) still raises it unweakened.
        if pull.mergeable is None:
            raise PullRequestMergeabilityUnknown(
                "the open pull request is not yet proven mergeable "
                "(mergeability uncomputed)",
                pr_number=pull.number,
            )

    def validate(
        self, project_key: str, candidate: CandidateManifest
    ) -> StackAdmissionBinding | None:
        """The INTEGRATION boundary: prove ``candidate`` may be admitted
        for review, stacking, or merge.

        Runs from ``ReviewService``/``CandidateAdmission`` (turn-time
        admission and settlement) via ``review_intake.IntakeGate``. A
        candidate whose branch differs from the one open pull request is
        proven a full stack-member identity here -- open, non-draft,
        matching repository, ``'accepting'`` designation, live head ==
        tracked head, cleanly mergeable, and its base an ancestor of the
        aggregate head or the integration branch
        (:meth:`_validate_stack_member`) -- never merely queued.

        INFRA-364: the open pull request may instead be a live
        ``ci_repair_custody`` row's own pull request -- with a settling
        aggregate already merged (so no longer among the open pulls
        :meth:`_open_project_pull` lists), the one open corrective pull
        request's own ``'accepting'`` repair custody is the other custody
        kind a branch-mismatched candidate may stack onto.
        """

        project = self._projects.get(project_key)
        if project is None:
            raise CandidateRejected(f"unknown project {project_key!r}")
        pull = self._open_project_pull(project_key, project)
        if pull is None:
            return None
        if pull.head_ref != candidate.branch:
            aggregate = self._designated_aggregate_pr(project_key, pull)
            if aggregate is not None:
                return self._validate_stack_member(
                    project,
                    candidate,
                    pull,
                    CustodyTarget(
                        kind="aggregate", table=CUSTODY_AGGREGATE, row=aggregate
                    ),
                )
            repair = self._repair_custody_pr(project_key, pull)
            if repair is None:
                raise OpenPullRequestOccupied(
                    "the open pull request branch does not match the candidate",
                    pr_number=pull.number,
                )
            return self._validate_stack_member(
                project,
                candidate,
                pull,
                CustodyTarget(kind="repair", table=CUSTODY_REPAIR, row=repair),
            )
        self._validate_own_pull(project, project_key, candidate, pull)
        return None

    def validate_enqueue(
        self, project_key: str, candidate: CandidateManifest
    ) -> EnqueueWait | None:
        """The QUEUE ADMISSION boundary (INFRA-372): prove only what a
        durable candidate submission needs, never the aggregate branch
        COMPATIBILITY that is only decided at INTEGRATION.

        Reuses every structural check :meth:`validate` runs -- at most one
        open pull request toward the integration branch
        (:meth:`_open_project_pull`), and, when the open pull request IS
        this candidate's own branch, the exact same own-PR identity proof
        (:meth:`_validate_own_pull`) -- so a candidate that can never be
        merged (wrong SHA, wrong base, not mergeable, foreign repository)
        is refused here exactly as it always was.

        The one thing this boundary does NOT do is what previously made
        an independent, corrected candidate on its own branch
        unqueueable: when the open pull request's branch differs from
        ``candidate.branch``, this method no longer re-proves the full
        aggregate identity and base-ancestry a stack membership needs
        (:func:`prove_aggregate_identity`, the ancestor probe in
        :meth:`_validate_stack_member`) -- that proof belongs at
        INTEGRATION, run by the SAME shared ``validate`` once the Merger
        actually admits the candidate for review/stacking (via
        ``review_intake.CandidateAdmission`` -> settlement's
        ``prove_stack_admission``/``consume_admitted_binding``). Here a
        branch-mismatched candidate is admitted for durable enqueue --
        recorded as a stack candidate awaiting the aggregate -- the moment
        ANY live aggregate designation (``'accepting'``, ``'finalizing'``
        or ``'settling'`` -- :data:`AGGREGATE_LIVE_STATES`) names the one
        open pull request. INFRA-404: when NO aggregate names it at all
        the slot is occupied by an unrelated candidate -- which is a fact
        about the SLOT, never about this candidate -- so an
        :class:`~hermes_orchestrator.review_intake.EnqueueWait` naming
        the occupying pull request is RETURNED (never raised): the
        candidate is durably queued and the Reviewer's publication step
        waits for the slot. An uncomputed mergeability on the candidate's
        own pull request is the same class of wait. INTEGRATION
        (:meth:`validate`) still raises both, unweakened.

        INFRA-364: the same holds for a live ``ci_repair_custody`` row
        (``'accepting'`` or ``'finalizing'`` -- :data:`REPAIR_OPEN_STATES`)
        naming the one open pull request -- :func:`custody_target_for_pull`
        checks both tables, so a candidate queued behind a corrective
        pull request is admitted for durable enqueue exactly as one queued
        behind the aggregate is.

        Never returns a real :class:`StackAdmissionBinding` -- enqueue
        proves eligibility to WAIT, never membership; the binding is
        always produced later, at INTEGRATION, by :meth:`validate` /
        ``prove_stack_admission``.
        """

        project = self._projects.get(project_key)
        if project is None:
            raise CandidateRejected(f"unknown project {project_key!r}")
        summaries = self._list_harness_pulls(project_key, project)
        if len(summaries) > 1:
            # INFRA-404: a second open pull request is a fact about the
            # SLOT, never about this submitter. Publication already waits
            # on the identical fact (it never creates a pull request
            # while another is open), so the candidate queues exactly as
            # it does behind one; the stray pull request is named so ONE
            # coordinator action per pull request number asks the
            # Coordinator to close it. INTEGRATION still refuses.
            stray = self._stray_pull_numbers(project_key, summaries)
            numbers = ", ".join(f"#{summary.number}" for summary in summaries)
            return EnqueueWait(
                code=ENQUEUE_WAIT_OPEN_PULL_REQUEST,
                detail=(
                    f"pull request slot occupied: {len(summaries)} pull "
                    f"requests are open ({numbers}); the Coordinator closes "
                    "the stray one (gh pr close "
                    + ", ".join(str(number) for number in stray)
                    + ")"
                ),
                pr_number=summaries[0].number,
                stray_pr_numbers=stray,
            )
        pull = self._open_project_pull(project_key, project, summaries=summaries)
        if pull is None:
            return None
        if pull.head_ref != candidate.branch:
            target = (
                custody_target_for_pull(
                    self._database,
                    project_key,
                    repository=pull.repository,
                    pr_number=pull.number,
                    aggregate_states=AGGREGATE_LIVE_STATES,
                    repair_states=REPAIR_OPEN_STATES,
                )
                if self._database is not None
                else None
            )
            if target is None:
                # INFRA-404: an occupied slot is NOT a blocking outcome
                # at QUEUE ADMISSION. The candidate is durably registered
                # as a pending queue entry exactly as an unblocked one
                # is; the Reviewer's release and publication step
                # (``pull_request_publication``'s
                # ``open_pull_request_occupied`` pending path, retried by
                # the Merger session's admission catch-up) waits for the
                # slot. The Builder is never asked to resubmit.
                return EnqueueWait(
                    code=ENQUEUE_WAIT_OPEN_PULL_REQUEST,
                    detail=(
                        f"pull request slot occupied by #{pull.number} "
                        f"({pull.head_ref})"
                    ),
                    pr_number=pull.number,
                )
            # A genuine stack candidate durably queued behind the LIVE
            # aggregate or repair-custody designation. Its full identity,
            # base-ancestry and 'accepting' proof are re-run, unweakened,
            # at INTEGRATION.
            return None
        try:
            self._validate_own_pull(project, project_key, candidate, pull)
        except PullRequestMergeabilityUnknown as unknown:
            # INFRA-404: every structural own-PR check already passed
            # (``_validate_own_pull`` decides this wait last). Mergeability
            # is an INTEGRATION-time fact ``validate`` re-proves before
            # any approval or merge, so the candidate queues instead of
            # the Builder polling GitHub and resubmitting by hand.
            return enqueue_wait_for(unknown)
        return None


class AggregatePrNotDesignated(RuntimeError):
    """No open aggregate pull request is designated for the project."""


class AggregatePrConflict(RuntimeError):
    """The requested aggregate-PR mutation conflicts with durable state."""


class AggregatePrRevisionStale(RuntimeError):
    """The caller's ``--expected-revision`` no longer matches the row."""


class StackMemberRejected(RuntimeError):
    """A ``stack`` call's read-only proof of the combined head failed.

    ``code`` (Sol correction 558fe7f6 packet 1) is optional, exactly as
    :class:`StackBindingUnavailable`'s own ``code`` is: every pre-existing
    raise site keeps its exact prior behavior (message text only, no
    code), and only the new ``custody_id`` mismatch checks in
    :meth:`AggregatePrCoordinator._bound_member_review` and
    :meth:`._superseded_original` pass
    :data:`STACK_BINDING_CUSTODY_REPLACED` -- the SAME typed reason
    :func:`consume_admitted_binding` uses for the identical defect at the
    settlement boundary, so a caller need not distinguish which stage of
    the stack pipeline caught a replaced custody attempt.
    """

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class AggregatePrHeadDrift(RuntimeError):
    """The live pull-request head is not the head the caller expects.

    Sol correction 23a25779 packet 3: raised by ``designate`` replay (an
    out-of-band push must never be blessed as the merge-authorized head),
    by ``prepare`` (the prior head must still be live), and by ``stack``
    (the pushed head is neither the intent's head nor its prior head).
    Never mutates ``head_sha`` or either revision.
    """


class AggregatePrPushUnlanded(RuntimeError):
    """``stack`` proved the combined head was never pushed at all.

    The live pull-request head is still the intent's prior head, so the
    Merger's ``git push`` did not land. Fails closed and KEEPS the pending
    intent so the identical push/stack pair can simply be retried.
    """


class AggregatePrNotCumulative(RuntimeError):
    """Sol correction b0507ba1 packet 3: the proposed combined head does
    not preserve the tracked prior aggregate head.

    Every aggregate publication must be CUMULATIVE. ``prepare`` proves,
    with real git and BEFORE any intent row is written or any push can
    happen, that the tracked prior ``head_sha`` is an ancestor of the
    proposed combined head; ``stack`` and ``reconcile`` re-prove the exact
    same relation from the intent's own recorded prior head before the
    tracked head is ever advanced. A head that drops the founder or any
    previously stacked member therefore refuses here, with zero durable
    writes and no remote mutation, instead of being discovered after the
    founding merge when the dropped members cannot settle.
    """


class AggregatePrNotFinalized(RuntimeError):
    """Sol correction b0507ba1 packet 1: the aggregate is not in a state
    that authorizes the requested lifecycle transition.

    Raised by ``finalize`` when the designation is not ``'accepting'``,
    and when a nonterminal bound obligation (a pending publication
    intent, an admitted stack wake that has not been reviewed, or an
    approved review still in ``stack_state='pending'``) is outstanding --
    finalizing around one of those would authorize a combined head that
    does not contain work the system has already bound to this aggregate.
    """


class AggregateFounderUnapproved(AggregatePrNotFinalized):
    """Sol correction d3b8d453: nothing an APPROVED founding review is
    bound to authorizes this finalization.

    ``finalize`` is the transition that unfences the founding merge, so
    the authority that merge will claim must exist, and be proven, in the
    finalization transaction itself. Before this correction ``finalize``
    checked only the generic bound obligations and the live head: an
    aggregate whose ``founding_review_id`` was NULL (a founder that had
    never been reviewed, or a corrected founder re-founded by
    ``redesignate_founder`` and not yet reviewed) moved to
    ``'finalizing'`` unchallenged. Recording the founder's
    ``corrections_required`` verdict afterwards then produced the exact
    terminal tuple the whole slice exists to remove -- ``finalizing`` /
    ``stacked`` / ``corrections_required`` -- in which
    ``redesignate_founder`` refused (not ``'accepting'``) and ``release``
    refused (a member is ``'stacked'``).

    A subclass of :class:`AggregatePrNotFinalized` so every existing
    caller -- the CLI's refusal handler above all -- keeps treating it as
    the fail-closed, non-zero-exit refusal it is.
    """


class AggregateReconciliationHold(AggregatePrConflict):
    """Sol correction d68e2f38: this aggregate is in an OPERATOR-ONLY
    reconciliation hold, so no automatic founding recovery may run.

    The recovery this correction generalizes -- ``redesignate_founder``
    returning a ``'finalizing'`` aggregate whose founding authority is no
    longer approved back to ``'accepting'`` -- is safe precisely because
    every such founding state is one the system itself produced by
    DECLINING to mutate anything outside the database: a
    ``corrections_required`` / ``blocked`` / ``superseded`` verdict, or a
    ``'stale'`` review whose merge drive observed head drift and merged
    nothing at all. Re-founding over one of those drops no landed work.

    Two combinations are NOT like that, and both are named here rather
    than being folded into the generic "only a ... founding review may be
    succeeded" refusal, so an operator is never left guessing which verb
    to reach for:

    - a founding review in ``'reconciliation_required'``: the merge
      attempt crossed the GitHub mutation boundary and its outcome is
      UNKNOWN. The pull request may already have landed. Re-founding
      would silently replace an identity that may own a real merge
      commit, so the hold stands until ``hermes integration-reconcile``
      (``ReviewService.reconcile_integration``) has proven what actually
      happened;
    - an aggregate in ``'settling'``: the founding merge DID land and the
      only work left is fanning settlement out to the retained members.
      There is no founding identity left to correct; the supported path
      is ``hermes merge-settle`` (``ReviewService.resume_settlements`` /
      ``reconcile_stacked_candidates``), with ``hermes aggregate-pr
      reconcile`` for any unresolved publication intent.

    A subclass of :class:`AggregatePrConflict` so every existing caller --
    the CLI's refusal handler above all -- keeps treating it as the
    fail-closed, non-zero-exit refusal it is, while ``error_type`` in the
    JSON refusal still names the hold exactly.
    """


class AggregateExclusionRefused(AggregatePrConflict):
    """INFRA-445 slice D: ``aggregate-pr exclude`` cannot remove this member.

    Raised before the first durable write, always: a founder-authority
    designation (whose head branch belongs to a Builder and so cannot be
    rewritten), a candidate that is not a live member of this designation,
    a member that already landed or was superseded, a remaining member
    that no longer composes without the excluded one, and a rework whose
    own preconditions (no merge effect, an unclaimed settlement) do not
    hold. Every message names what to run instead. A subclass of
    :class:`AggregatePrConflict` so the CLI's existing refusal handler
    exits non-zero with ``error_type`` naming it exactly.
    """


@dataclass(frozen=True, slots=True)
class AggregatePullRequest:
    """One project's durable aggregate-PR designation (INFRA-288)."""

    project_key: str
    repository: str
    pr_number: int
    branch: str
    base_branch: str
    head_sha: str
    revision: int
    designation_revision: int
    designated_at: str
    designated_by: str
    state: str
    updated_at: str
    founding_review_id: str | None = None
    #: Sol correction b0507ba1 packet 1: the founding candidate SHA bound
    #: by an early ``designate`` (the pull request exists and its wake is
    #: admitted, but no review row has been recorded for it yet).
    #: ``ReviewService.record_verdict_in`` fills ``founding_review_id``
    #: atomically when that candidate's review row is inserted.
    founding_candidate_sha: str | None = None
    #: Sol correction b0507ba1 packet 1: the combined head
    #: ``aggregate-pr finalize`` authorized for the founding merge.
    finalized_head_sha: str | None = None
    intent_state: str = "none"
    intent_prior_head_sha: str | None = None
    intent_head_sha: str | None = None
    intent_candidate_sha: str | None = None
    intent_review_id: str | None = None
    intent_renewed_review_id: str | None = None
    intent_created_at: str | None = None
    landed_merge_sha: str | None = None
    landed_combined_head_sha: str | None = None
    landed_relation: str | None = None
    #: INFRA-445 slice A (migration 0131): WHO authorizes this
    #: designation's combined head. ``'founder'`` -- the default, and
    #: every row written before slice A -- is the existing shape: an
    #: approved founding review whose own branch IS the pull request's
    #: head branch. ``'integration'`` is the Reviewer-OWNED branch: it
    #: has no founding review, ``founding_review_id`` stays NULL for
    #: ever, and the member ledger is the authority instead (slice C).
    authority_kind: str = AUTHORITY_FOUNDER
    #: INFRA-445 slice A: the ONE empty seed commit ``aggregate-pr open``
    #: pushed onto the owned branch. NULL for every ``'founder'`` row.
    integration_seed_sha: str | None = None


@dataclass(frozen=True, slots=True)
class StackMember:
    """One candidate's durable stack membership (INFRA-288)."""

    project_key: str
    pr_number: int
    candidate_sha: str
    issue_id: str
    review_id: str
    stacked_head_sha: str
    position: int
    incorporation_kind: str
    state: str
    stacked_at: str
    updated_at: str
    superseded_by_candidate_sha: str | None = None


@dataclass(frozen=True, slots=True)
class BoundMemberReview:
    """One member candidate's own review identity (INFRA-445 slice B).

    The read-only projection :meth:`AggregatePrCoordinator.member_review`
    returns. ``branch`` is the MEMBER's own branch -- a stack member's
    ``reviews.pr_number`` is the aggregate's, but its ``reviews.branch``
    is never the aggregate's -- which is the ref an integrator fetches
    its exact reviewed SHA from.
    """

    review_id: str
    issue_id: str
    branch: str
    reviewed_sha: str
    stack_state: str


@dataclass(frozen=True, slots=True)
class PublicationIntent:
    """The durable combined-head publication intent (packet 3).

    Recorded by :meth:`AggregatePrCoordinator.prepare` BEFORE the Merger's
    external ``git push``, consumed by :meth:`AggregatePrCoordinator.stack`
    after the live remote head is probed, and resolved from live remote +
    local state by :meth:`AggregatePrCoordinator.reconcile` for every
    crash window in between.
    """

    project_key: str
    pr_number: int
    state: str
    prior_head_sha: str
    head_sha: str
    candidate_sha: str
    review_id: str
    renewed_review_id: str | None
    created_at: str
    revision: int


@dataclass(frozen=True, slots=True)
class ReconcileReport:
    """One idempotent :meth:`AggregatePrCoordinator.reconcile` pass."""

    project_key: str
    pr_number: int | None
    action: str
    detail: str
    member: StackMember | None = None


@dataclass(frozen=True, slots=True)
class ExclusionPlan:
    """One read-only ``aggregate-pr exclude`` decision (INFRA-445 slice D).

    Produced by :meth:`AggregatePrCoordinator.exclusion_plan` from one
    pinned read snapshot, before any git work or write. ``replay`` is an
    exclusion that is already durably recorded (its receipt event
    exists); ``rebuild_owed`` is the one replay that still has work to
    do -- a journaled combined-head rebuild whose push never landed.
    ``remaining`` is every OTHER ``'stacked'`` member, in stack order:
    exactly what the rebuilt head must contain on top of the seed.
    ``member_state`` is ``'stacked'`` for a recorded member, ``None``
    for a member still only ``stack_state='pending'`` (no ledger row).
    """

    project_key: str
    pr_number: int
    designation_revision: int
    revision: int
    tracked_head: str
    seed_sha: str
    branch: str
    candidate_sha: str
    review_id: str
    #: ``'accepting'``, or ``'finalizing'`` for an integration designation
    #: that ``exclude_in`` first returns to ``'accepting'``.
    state: str
    issue_id: str
    repository: str
    review_branch: str
    review_pr_number: int
    review_state: str
    review_stack_state: str | None
    member_state: str | None
    remaining: tuple[StackMember, ...]
    excluded_shas: tuple[str, ...]
    replay: bool
    rebuild_owed: bool

    @property
    def needs_rebuild(self) -> bool:
        """Whether the combined head must be rebuilt without this member."""

        return self.rebuild_owed or (
            not self.replay and self.member_state == "stacked"
        )

    @property
    def needs_rework(self) -> bool:
        """Whether the review goes back to its Builder as a correction.

        Only an ``approved`` review is reworked. A review that is already
        ``superseded`` (the Builder resubmitted) or ``corrections_required``
        (reworked through ``submit-review``) has already left the
        approval; excluding it only clears the leftover mirror and ledger.
        """

        return not self.replay and self.review_state == "approved"

    @property
    def reopens(self) -> bool:
        """Whether this exclusion first returns a finalized designation to
        ``'accepting'``: only a ``'stacked'`` member is in the finalized
        head (critique m3), so excluding a pending one leaves the
        finalization, which ``land`` never reads it for, alone."""

        return (
            not self.replay
            and self.state == "finalizing"
            and self.member_state == "stacked"
        )


def _opt(row: Any, column: str) -> str | None:
    value = row[column]
    return None if value is None else str(value)


def _aggregate_row_to_model(row: Any) -> AggregatePullRequest:
    return AggregatePullRequest(
        project_key=str(row["project_key"]),
        repository=str(row["repository"]),
        pr_number=int(row["pr_number"]),
        branch=str(row["branch"]),
        base_branch=str(row["base_branch"]),
        head_sha=str(row["head_sha"]),
        revision=int(row["revision"]),
        designation_revision=int(row["designation_revision"]),
        designated_at=str(row["designated_at"]),
        designated_by=str(row["designated_by"]),
        state=str(row["state"]),
        updated_at=str(row["updated_at"]),
        founding_review_id=_opt(row, "founding_review_id"),
        founding_candidate_sha=_opt(row, "founding_candidate_sha"),
        finalized_head_sha=_opt(row, "finalized_head_sha"),
        intent_state=str(row["intent_state"]),
        intent_prior_head_sha=_opt(row, "intent_prior_head_sha"),
        intent_head_sha=_opt(row, "intent_head_sha"),
        intent_candidate_sha=_opt(row, "intent_candidate_sha"),
        intent_review_id=_opt(row, "intent_review_id"),
        intent_renewed_review_id=_opt(row, "intent_renewed_review_id"),
        intent_created_at=_opt(row, "intent_created_at"),
        landed_merge_sha=_opt(row, "landed_merge_sha"),
        landed_combined_head_sha=_opt(row, "landed_combined_head_sha"),
        landed_relation=_opt(row, "landed_relation"),
        # INFRA-445 slice A (migration 0131). ``authority_kind`` is NOT
        # NULL DEFAULT 'founder' in the schema, so every pre-slice-A row
        # reads back exactly as it always did.
        authority_kind=str(row["authority_kind"]),
        integration_seed_sha=_opt(row, "integration_seed_sha"),
    )


def _member_row_to_model(row: Any) -> StackMember:
    return StackMember(
        project_key=str(row["project_key"]),
        pr_number=int(row["pr_number"]),
        candidate_sha=str(row["candidate_sha"]),
        issue_id=str(row["issue_id"]),
        review_id=str(row["review_id"]),
        stacked_head_sha=str(row["stacked_head_sha"]),
        position=int(row["position"]),
        incorporation_kind=str(row["incorporation_kind"]),
        state=str(row["state"]),
        stacked_at=str(row["stacked_at"]),
        updated_at=str(row["updated_at"]),
        superseded_by_candidate_sha=_opt(row, "superseded_by_candidate_sha"),
    )


def _intent_row_to_model(row: Any) -> PublicationIntent | None:
    if str(row["intent_state"]) == "none":
        return None
    return PublicationIntent(
        project_key=str(row["project_key"]),
        pr_number=int(row["pr_number"]),
        state=str(row["intent_state"]),
        prior_head_sha=str(row["intent_prior_head_sha"]),
        head_sha=str(row["intent_head_sha"]),
        candidate_sha=str(row["intent_candidate_sha"]),
        review_id=str(row["intent_review_id"]),
        renewed_review_id=_opt(row, "intent_renewed_review_id"),
        created_at=str(row["intent_created_at"]),
        revision=int(row["revision"]),
    )


class AggregatePrCoordinator:
    """Durable aggregate-PR designation, publication intent and stacking.

    Backs the five supported operations: ``designate``, ``release``,
    ``prepare``, ``stack`` and ``reconcile``. Every read against GitHub or
    the local git checkout is read-only; the only durable mutations are
    the two tables this module owns (``aggregate_pull_requests``,
    ``aggregate_stack_members``) and the
    ``reviews.stack_state``/``aggregate_pr_number``/``aggregate_revision``
    columns.

    Sol correction 23a25779 shapes the protocol as:

    ``designate`` (bind the pull request and its FOUNDING review) ->
    candidate admission (bind {pr, designation revision, head} onto the
    stack candidate's review) -> independent review (approved, never
    merged) -> ``prepare`` (CAS the revision and the prior head, journal
    the intent) -> the Merger's external ``git push`` -> ``stack`` (probe
    the live head, record the member, advance head + revision, clear the
    intent, all in one transaction) -> the founding merge (landing proof)
    -> member settlement -> ``reconcile`` (idempotent convergence of every
    crash window).

    Deliberately independent of :mod:`hermes_orchestrator.reviews` (which
    imports this module for :class:`IntegrationMerge`) to avoid a circular
    import: a review's state is proven here by direct, read-only queries
    against the stable ``reviews`` schema rather than through
    ``ReviewService``.
    """

    def __init__(
        self,
        *,
        projects: Mapping[str, ProjectConfig],
        github: MergeClient,
        git: AncestryVerifier,
        database: Database,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._projects = projects
        self._github = github
        self._git = git
        self._database = database
        self._now = now or (lambda: datetime.now(UTC))

    def _require_project(self, project_key: str) -> ProjectConfig:
        project = self._projects.get(project_key)
        if project is None:
            raise AggregatePrConflict(f"unknown project {project_key!r}")
        return project

    def _live_repair_row(
        self,
        project_key: str,
        pr_number: int,
        *,
        states: tuple[str, ...] = REPAIR_OPEN_STATES,
    ) -> dict[str, Any] | None:
        """INFRA-364: the live ``ci_repair_custody`` row for exactly this
        pull request, in one of ``states``, or ``None``.

        The dispatch primitive ``prepare``/``stack``/``finalize``/
        ``reconcile`` each use to decide, with zero ambiguity, whether a
        given ``pr_number`` names the project's repair custody rather than
        its aggregate designation: by construction the two can never share
        a ``pr_number`` (``CiRepairCustody.begin`` refuses
        ``CODE_CORRECTIVE_IS_AGGREGATE`` when they would), so finding a
        live repair row here is conclusive -- no aggregate row is
        consulted at all in that case, and every existing aggregate call
        site (which never resolves a live repair row for its own
        ``pr_number``) keeps its byte-for-byte prior behavior.
        """

        placeholders = ", ".join("?" for _ in states)
        row = self._database.execute(
            "SELECT * FROM ci_repair_custody WHERE project_key = ? AND "
            f"pr_number = ? AND state IN ({placeholders})",
            (project_key, pr_number, *states),
        ).fetchone()
        return None if row is None else dict(row)

    def get(self, project_key: str) -> AggregatePullRequest | None:
        row = self._database.execute(
            "SELECT * FROM aggregate_pull_requests WHERE project_key = ?",
            (project_key,),
        ).fetchone()
        return None if row is None else _aggregate_row_to_model(row)

    def members(self, project_key: str, pr_number: int) -> tuple[StackMember, ...]:
        """Every recorded stack member for ``pr_number``.

        INFRA-364: already ``pr_number``-generic -- ``aggregate_stack_members``
        is keyed the same way for a repair custody's members, so this
        needs no dispatch at all.
        """

        rows = self._database.execute(
            "SELECT * FROM aggregate_stack_members WHERE project_key = ? "
            "AND pr_number = ? ORDER BY position",
            (project_key, pr_number),
        ).fetchall()
        return tuple(_member_row_to_model(row) for row in rows)

    def member_review(
        self, project_key: str, *, pr_number: int, candidate_sha: str
    ) -> BoundMemberReview:
        """The review a member incorporation may consume, read-only.

        INFRA-445 slice B: ``aggregate-pr integrate`` has to know, BEFORE
        it fetches anything or builds a merge commit, whether this
        candidate is a live member of this designation -- and it has to
        learn the member's own BRANCH (never the aggregate's) to fetch
        its exact reviewed SHA. Both facts are already decided by exactly
        one rule, :meth:`_bound_member_review`, and that rule is not
        re-spelled here: this opens a pinned read snapshot, resolves the
        designation's current ``designation_revision``, and hands both to
        that same static method, whose refusals it re-raises unchanged.

        This is a PRE-FLIGHT, never an authority. ``prepare`` runs the
        identical compare-and-set again inside its own
        ``BEGIN IMMEDIATE``, and that one is the decision; this one only
        buys the right to refuse with zero writes before any git work or
        any journal row exists. A row that passes here and fails there
        (a concurrent rework, a release) is refused there, as it always
        was.
        """

        with self._database.read_snapshot() as snapshot:
            row = snapshot.execute(
                "SELECT * FROM aggregate_pull_requests WHERE project_key = ? "
                "AND state = 'accepting'",
                (project_key,),
            ).fetchone()
            if row is None:
                raise AggregatePrNotDesignated(
                    f"project {project_key!r} has no aggregate PR accepting "
                    "members (it is undesignated, already finalized, "
                    "settling, or closed)"
                )
            if int(row["pr_number"]) != pr_number:
                raise AggregatePrConflict(
                    f"pr_number {pr_number} does not match the designated "
                    f"aggregate PR #{row['pr_number']}"
                )
            review_row = self._bound_member_review(
                snapshot,
                project_key,
                candidate_sha=candidate_sha,
                pr_number=pr_number,
                designation_revision=int(row["designation_revision"]),
            )
            return BoundMemberReview(
                review_id=str(review_row["review_id"]),
                issue_id=str(review_row["issue_id"]),
                branch=str(review_row["branch"]),
                reviewed_sha=str(review_row["reviewed_sha"]),
                stack_state=str(review_row["stack_state"]),
            )

    def intent(
        self, project_key: str, *, pr_number: int | None = None
    ) -> PublicationIntent | None:
        """The live publication intent for the aggregate, or (with
        ``pr_number`` naming the live repair row) for the repair custody.

        INFRA-364: ``_intent_row_to_model`` reads only ``intent_*`` and
        ``revision`` columns, which both tables carry identically, so it
        runs unchanged against either row.
        """

        if pr_number is not None:
            repair_row = self._live_repair_row(project_key, pr_number)
            if repair_row is not None:
                return _intent_row_to_model(repair_row)
        row = self._database.execute(
            "SELECT * FROM aggregate_pull_requests WHERE project_key = ?",
            (project_key,),
        ).fetchone()
        return None if row is None else _intent_row_to_model(row)

    # -- designation ------------------------------------------------------

    @staticmethod
    def _founding_review_id(
        connection: Any,
        project_key: str,
        repository: str,
        pr_number: int,
        head_sha: str,
    ) -> str | None:
        """The ONE open, non-stack review that owns this pull request.

        Sol correction 23a25779 packet 1: ``_drive_merge`` may substitute
        the tracked combined head for a review's own reviewed SHA only
        when that review IS this pull request's founding candidate, so the
        founding identity must be explicit and durable rather than
        inferred from "any review sharing the aggregate PR number".

        Sol correction b0507ba1 packet 1 widens WHEN this may be answered
        without weakening WHAT it answers. The corrected production
        protocol is ``designate`` -> members submit-review -> prepare /
        push / stack -> ``finalize`` -> the founder's merge, so the
        designation must be creatable BEFORE the founding review exists
        at all: ``MergerTurnService.submit_review`` records the founding
        approval and immediately drives ``complete_review`` ->
        ``merge_approved``, leaving no timing window for an operator to
        interpose a designation between them. Two things therefore
        change: a review in ANY nonterminal state counts (it need not be
        approved yet), and NO review at all is not a refusal -- the
        caller falls back to binding the founding CANDIDATE SHA, and
        ``ReviewService.record_verdict_in`` fills the review id
        atomically when that candidate's review row is inserted.
        Ambiguity is still fatal: more than one open non-stack review
        owning this pull request refuses, exactly as before.

        Sol correction ad0a8238 packet 1 adds the one fact that was
        missing: the review must also have reviewed EXACTLY the pull
        request's live head. Binding "whichever open review happens to
        carry this PR number" made the founding identity disagree with
        the founding CANDIDATE SHA the same designation records, and a
        review of an older head would then have authorized merging the
        tracked combined head. The two spellings of the founding identity
        now always name the same commit.
        """

        rows = connection.execute(
            "SELECT review_id FROM reviews WHERE project_key = ? AND "
            "repository = ? AND pr_number = ? AND reviewed_sha = ? AND "
            "stack_state IS NULL AND "
            "merge_sha IS NULL AND state IN "
            "('approved', 'corrections_required', 'blocked', "
            "'reconciliation_required') "
            "ORDER BY created_at DESC",
            (project_key, repository, pr_number, head_sha),
        ).fetchall()
        if len(rows) > 1:
            raise AggregatePrConflict(
                f"pull request #{pr_number} has {len(rows)} open candidate "
                "founding reviews; the founding identity is ambiguous"
            )
        return None if not rows else str(rows[0]["review_id"])

    @staticmethod
    def _pending_publication_intent(
        connection: Any,
        project_key: str,
        *,
        table: str = CUSTODY_AGGREGATE,
        pr_number: int | None = None,
        custody_id: str | None = None,
    ) -> str | None:
        """The pending combined-head publication intent, if one exists.

        Split out of :meth:`_nonterminal_obligations` by Sol correction
        18c2b69e packet 1. A pending intent is the ONE obligation that is
        genuinely incompatible with re-founding: the Merger may be pushing
        the intent's head to the very branch ``redesignate`` is about to
        re-prove, so the tracked prior head is not knowable until
        ``aggregate-pr reconcile`` has resolved it. It is always
        retryable -- reconcile, then re-run. Performs no writes.

        INFRA-364: ``table`` is one of the two whitelisted custody tables
        (:data:`CUSTODY_AGGREGATE`/:data:`CUSTODY_REPAIR`), NEVER a
        caller-supplied string, so interpolating it stays injection-safe.
        A repair row is additionally selected by exact ``pr_number`` (the
        aggregate row needs none: it is the project's sole live
        designation). ``ci_repair_custody`` no longer has
        ``(project_key, pr_number)`` unique -- a terminal (consumed/
        abandoned) row for the SAME pull request is retained as durable
        history -- so a repair caller that has already resolved the live
        row passes its own ``custody_id`` too, pinning this read to that
        EXACT row rather than risking an arbitrary history row sharing
        the ``pr_number``.
        """

        if table == CUSTODY_AGGREGATE:
            intent = connection.execute(
                "SELECT intent_state, intent_candidate_sha, intent_head_sha "
                "FROM aggregate_pull_requests WHERE project_key = ?",
                (project_key,),
            ).fetchone()
        else:
            assert pr_number is not None
            if custody_id is None:
                intent = connection.execute(
                    "SELECT intent_state, intent_candidate_sha, "
                    f"intent_head_sha FROM {table} WHERE project_key = ? "
                    "AND pr_number = ?",
                    (project_key, pr_number),
                ).fetchone()
            else:
                intent = connection.execute(
                    "SELECT intent_state, intent_candidate_sha, "
                    f"intent_head_sha FROM {table} WHERE project_key = ? "
                    "AND pr_number = ? AND custody_id = ?",
                    (project_key, pr_number, custody_id),
                ).fetchone()
        if intent is None or str(intent["intent_state"]) == "none":
            return None
        return (
            "a combined-head publication intent is pending for "
            f"candidate {intent['intent_candidate_sha']} at head "
            f"{intent['intent_head_sha']}; run aggregate-pr reconcile "
            "first"
        )

    @staticmethod
    def _nonterminal_obligations(
        connection: Any,
        project_key: str,
        *,
        pr_number: int,
        include_stacked: bool,
        table: str = CUSTODY_AGGREGATE,
        custody_id: str | None = None,
    ) -> str | None:
        """The ONE fence over every nonterminal bound obligation.

        Sol correction b0507ba1 packet 2: before this correction
        ``release`` counted only ``aggregate_stack_members.state =
        'stacked'``, so a candidate that had been ADMITTED under this
        designation (its binding durably written by ``admit_wake``) or
        APPROVED into ``stack_state='pending'`` could be released around:
        it stayed fenced from its own-PR merge forever, with no valid
        aggregate incorporation path left. Both are bound obligations of
        this designation and both are counted here.

        ``include_stacked`` distinguishes the two callers. ``release``
        (and aggregate closure) counts recorded ``'stacked'`` members too
        -- releasing around them strands independently reviewed work.
        ``finalize`` does NOT: a ``'stacked'`` member IS the authorized
        content of the combined head being finalized, and its settlement
        is exactly what the founding merge performs.

        INFRA-445 slice D: the ``stack_state='pending'`` count is narrowed
        to ``state = 'approved'``, so this counter and the ONE writer that
        can discharge it agree. :meth:`_bound_member_review` accepts only
        an ``approved``, unmerged review, so ``'pending'`` on any other
        state can never become ``'stacked'`` -- by any command, ever.
        Before this narrowing the two disagreed, and the gap was a
        permanent strand rather than an obligation: a member approved
        into ``'pending'`` and then REWORKED is retired by
        ``ReviewService.record_verdict_in``'s supersede statement, which
        sets ``state='superseded'`` and does not touch the mirror. That
        row then blocked both ``finalize`` and ``release`` for ever, and
        no supported command clears ``stack_state``.

        Narrowing the READER, rather than compensating with a clear at
        each writer that can retire an approval
        (``record_verdict_in``'s supersede,
        ``rework_approved_unmerged_in``, the ``qa_rejected``
        transitions), keeps the invariant true on every reachable path
        including paths added later: only an approved, unmerged member's
        review is a live obligation of this designation.
        ``ReviewService._settle_aggregate_stack`` spells the same rule
        for aggregate CLOSURE and must stay identical to this one.

        Returns a bounded human reason, or ``None`` when nothing is
        outstanding. Performs no writes of any kind.
        """

        pending_intent = AggregatePrCoordinator._pending_publication_intent(
            connection, project_key, table=table, pr_number=pr_number,
            custody_id=custody_id,
        )
        if pending_intent is not None:
            return pending_intent
        admitted = connection.execute(
            "SELECT count(*) AS n FROM wake_deliveries w WHERE "
            "w.project_key = ? AND w.state = 'admitted' AND "
            "w.stack_aggregate_pr_number = ? AND NOT EXISTS ("
            "SELECT 1 FROM reviews r WHERE r.project_key = w.project_key "
            "AND r.reviewed_sha = w.candidate_sha)",
            (project_key, pr_number),
        ).fetchone()
        if admitted["n"]:
            return (
                f"{admitted['n']} admitted stack wake(s) are bound to "
                f"pull request #{pr_number} but not yet reviewed"
            )
        pending = connection.execute(
            "SELECT count(*) AS n FROM reviews WHERE project_key = ? AND "
            "aggregate_pr_number = ? AND stack_state = 'pending' AND "
            "state = 'approved' AND merge_sha IS NULL",
            (project_key, pr_number),
        ).fetchone()
        if pending["n"]:
            return (
                f"{pending['n']} approved review(s) are bound to pull "
                f"request #{pr_number} with stack_state='pending' and have "
                "not been stacked"
            )
        if include_stacked:
            stacked = connection.execute(
                "SELECT count(*) AS n FROM aggregate_stack_members WHERE "
                "project_key = ? AND pr_number = ? AND state = 'stacked'",
                (project_key, pr_number),
            ).fetchone()
            if stacked["n"]:
                return (
                    f"{stacked['n']} candidate(s) are stacked but unmerged; "
                    "integrate or supersede them first"
                )
        return None

    @staticmethod
    def _founding_authority_refusal(connection: Any, row: Any) -> str | None:
        """Why this aggregate's bound founding review may NOT authorize a
        finalization, or ``None`` when it may.

        Sol correction d3b8d453: THE founding-authority fence. Read-only
        -- it executes exactly one indexed ``SELECT`` and writes nothing
        at all -- and it is called from inside ``finalize``'s own ``BEGIN
        IMMEDIATE`` transaction, so the review row it reads is the row as
        of the finalization compare-and-set. A founding verdict or
        correction that commits before it is therefore SEEN by it, and
        one that commits after it cannot rebind the aggregate
        (``ReviewService.record_verdict_in`` fills ``founding_review_id``
        only ``WHERE founding_review_id IS NULL``, which a finalized
        aggregate never is).

        Every fact the founding merge will later rely on is proven here:

        - ``founding_review_id`` NAMES a row. A designation whose founder
          has never been reviewed -- including one just re-founded by
          :meth:`redesignate_founder`, which clears the id deliberately
          -- has no authority to finalize;
        - that row is not a stack member (``stack_state`` IS NULL). A
          member integrates through the founding merge; it never IS one;
        - it is ``'approved'``. ``corrections_required``, ``blocked``,
          ``superseded`` and ``reconciliation_required`` all refuse --
          and refusing here is exactly what keeps the aggregate
          ``'accepting'``, and therefore re-foundable, instead of
          stranding it in ``'finalizing'``;
        - its ``reviewed_sha`` is the aggregate's CURRENT
          ``founding_candidate_sha``. A stale review id -- the superseded
          original founder's, left bound while the founding candidate
          moved on -- names an approved row that approved a different
          commit, and never authorizes anything;
        - it targets this same repository, pull request and branch.

        Deliberately NOT required: that the founding candidate equals the
        tracked ``head_sha``. The protocol's whole purpose is to stack
        independently reviewed members ON TOP of the founder, so at
        finalization the tracked head is normally the cumulative combined
        head and the founder is an ancestor of it -- a relation
        ``prepare``/``stack``/``redesignate_founder`` each prove with real
        git before they ever advance that head. ``finalize``'s own
        live-head check (kept unchanged, above the call to this method)
        pins the tracked head to the live pull-request head, so the head
        this authorizes is still exact.
        """

        pr_number = int(row["pr_number"])
        review_id = row["founding_review_id"]
        if review_id is None:
            return (
                "no founding review is bound to it "
                f"(founding candidate {row['founding_candidate_sha']!r}); "
                "the founding candidate must be reviewed and APPROVED "
                "through the ordinary submit-review path before an exact "
                "combined head can be authorized"
            )
        review = connection.execute(
            "SELECT review_id, project_key, repository, branch, pr_number, "
            "reviewed_sha, state, stack_state FROM reviews WHERE "
            "review_id = ?",
            (str(review_id),),
        ).fetchone()
        if review is None:
            return f"the bound founding review {review_id} does not exist"
        if review["stack_state"] is not None:
            return (
                f"the bound founding review {review_id} is a stack member "
                f"({review['stack_state']!r}); a member integrates through "
                "the founding merge and can never authorize it"
            )
        if str(review["state"]) != "approved":
            return (
                f"the bound founding review {review_id} is "
                f"{str(review['state'])!r}, not 'approved'"
            )
        founding_sha = row["founding_candidate_sha"]
        if founding_sha is None or str(review["reviewed_sha"]) != str(founding_sha):
            return (
                f"the bound founding review {review_id} approved "
                f"{review['reviewed_sha']}, which is not the current "
                f"founding candidate {founding_sha!r}"
            )
        if (
            str(review["project_key"]) != str(row["project_key"])
            or str(review["repository"]) != str(row["repository"])
            or review["pr_number"] is None
            or int(review["pr_number"]) != pr_number
            or str(review["branch"]) != str(row["branch"])
        ):
            return (
                f"the bound founding review {review_id} targets "
                f"{review['project_key']}/{review['repository']} "
                f"#{review['pr_number']} on {review['branch']!r}, not this "
                f"aggregate's {row['project_key']}/{row['repository']} "
                f"#{pr_number} on {str(row['branch'])!r}"
            )
        return None

    @staticmethod
    def _integration_authority_refusal(connection: Any, row: Any) -> str | None:
        """Why an ``'integration'`` designation may NOT be finalized (or
        landed), or ``None`` when it may.

        INFRA-445 slice C (diagnosis section 9.1 item 5). A Reviewer-owned
        integration branch has no founding review -- ``founding_review_id``
        is NULL for ever -- so the authority for its combined head is the
        set of members it carries, each of which was independently
        approved at its own exact reviewed SHA:

        - at least one member is recorded ``'stacked'``. An empty ledger
          would authorize merging nothing but the empty seed commit;
        - every ``'stacked'`` member's review is ``'approved'`` with no
          recorded ``merge_sha``. A member whose approval was retired
          (reworked, superseded, corrected) after it was stacked must be
          taken out of the combined head first, never landed around.

        The live-head equality is NOT repeated here: ``finalize`` proves
        tracked head == live head immediately above its call, exactly as
        it does for a founder. Read-only: one ``SELECT``, zero writes, and
        it runs inside the caller's own transaction.
        """

        members = connection.execute(
            "SELECT m.candidate_sha, m.review_id, r.state AS review_state, "
            "r.merge_sha AS review_merge_sha FROM aggregate_stack_members m "
            "LEFT JOIN reviews r ON r.review_id = m.review_id WHERE "
            "m.project_key = ? AND m.pr_number = ? AND m.state = 'stacked' "
            "ORDER BY m.position",
            (str(row["project_key"]), int(row["pr_number"])),
        ).fetchall()
        if not members:
            return (
                "no member is stacked on this integration branch; run "
                "`aggregate-pr integrate` for an approved member first, or "
                "`aggregate-pr release` to retire the empty designation"
            )
        for member in members:
            if (
                str(member["review_state"] or "") != "approved"
                or member["review_merge_sha"] is not None
            ):
                return (
                    f"stacked member {member['candidate_sha']} (review "
                    f"{member['review_id']}) is "
                    f"{member['review_state']!r}"
                    + (
                        f" with merge {member['review_merge_sha']}"
                        if member["review_merge_sha"] is not None
                        else ""
                    )
                    + ", not an approved, unmerged review; take it out of "
                    "the combined head (`aggregate-pr exclude`) before "
                    "finalizing"
                )
        return None

    def designate(
        self,
        project_key: str,
        pr_number: int,
        *,
        by: str,
        authority_kind: str = AUTHORITY_FOUNDER,
        integration_seed_sha: str | None = None,
    ) -> AggregatePullRequest:
        """Designate ``pr_number`` as the project's aggregate PR.

        Refuses unless the pull request is read, live, open, and based on
        the project's configured integration branch.

        Sol correction b0507ba1 packet 1: designation may now run as soon
        as the founding candidate's pull request EXISTS -- the founding
        review row may be in any nonterminal state, or not exist at all
        (its wake admitted but its verdict not yet submitted). That is the
        only order the real production path allows: ``submit_review``
        records the approval and drives ``complete_review`` ->
        ``merge_approved`` in one call, with no window in between for an
        operator to designate. The designation enters ``'accepting'``,
        which FENCES the founding merge (see ``reviews.
        AGGREGATE_ACCEPTING``) until ``finalize`` authorizes a combined
        head. More than one open non-stack review owning the pull request
        is still ambiguous and still refuses.

        Sol correction 23a25779 packet 3: a replay naming the SAME
        already-live PR is a true no-op ONLY when the live head still
        equals the tracked head. A live head that has moved out of band is
        refused with ``head_drift`` and mutates neither ``head_sha`` nor
        either revision -- an unrecorded push can never become the
        merge-authorized target by replaying ``designate``. Naming a
        DIFFERENT PR while one is live is a conflict. A previously
        released (``closed``) designation may be replaced, which advances
        ``designation_revision`` so every binding taken under the old
        designation is refused.

        INFRA-445 slice A adds ``authority_kind``. It defaults to
        ``'founder'``, and on that path NOTHING below changes: the same
        ``_founding_review_id`` binding, the same
        ``founding_candidate_sha``, the same replay convergence. For
        ``'integration'`` -- the Reviewer-OWNED branch ``aggregate-pr
        open`` just created and published -- ``_founding_review_id`` is
        SKIPPED ENTIRELY, never merely "allowed to answer None":
        the owned branch is nobody's candidate branch, so a review
        matching its live head can only be a coincidence or a mistake,
        and binding one would hand an integration designation a founding
        authority it must never have (diagnosis section 5).
        ``founding_review_id`` therefore stays NULL for ever -- the
        atomic fill in ``reviews.record_verdict_in`` is narrowed to
        ``authority_kind = 'founder'`` in the same slice -- and
        ``integration_seed_sha`` records the one empty seed commit, which
        must BE the pull request's live head or the designation refuses
        ``AggregatePrHeadDrift`` with zero writes.
        """

        if authority_kind not in AUTHORITY_KINDS:
            raise AggregatePrConflict(
                f"unknown aggregate authority kind {authority_kind!r}; "
                f"expected one of {', '.join(AUTHORITY_KINDS)}"
            )
        if authority_kind == AUTHORITY_INTEGRATION:
            if integration_seed_sha is None:
                raise AggregatePrConflict(
                    "an integration-authority designation requires the "
                    "seed commit its owned branch was opened at"
                )
        elif integration_seed_sha is not None:
            raise AggregatePrConflict(
                "integration_seed_sha belongs only to an "
                "integration-authority designation"
            )
        project = self._require_project(project_key)
        try:
            pull = self._github.get_pull_request(project.github_repo, pr_number)
        except GitHubError as error:
            raise AggregatePrConflict(
                f"could not read pull request #{pr_number}: {error}"
            ) from error
        if pull.state != "open" or pull.merged:
            raise AggregatePrConflict(
                f"pull request #{pr_number} is not open"
            )
        if pull.base_ref != project.integration_branch:
            raise AggregatePrConflict(
                f"pull request #{pr_number} base {pull.base_ref!r} is not "
                f"the integration branch {project.integration_branch!r}"
            )
        if (
            authority_kind == AUTHORITY_INTEGRATION
            and pull.head_sha != integration_seed_sha
        ):
            # The seed IS the founding candidate sha for an integration
            # designation, so the two spellings can never name different
            # commits (the same invariant Sol correction ad0a8238 gave
            # the founder shape).
            raise AggregatePrHeadDrift(
                f"pull request #{pr_number} live head {pull.head_sha} is "
                f"not the integration seed {integration_seed_sha}"
            )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM aggregate_pull_requests WHERE project_key = ?",
                (project_key,),
            ).fetchone()
            if existing is not None and existing["state"] != "closed":
                if int(existing["pr_number"]) != pr_number:
                    raise AggregatePrConflict(
                        f"project {project_key!r} already has a live "
                        f"aggregate pull request #{existing['pr_number']}"
                    )
                if pull.head_sha != str(existing["head_sha"]):
                    raise AggregatePrHeadDrift(
                        f"pull request #{pr_number} live head "
                        f"{pull.head_sha} is not the tracked authorized "
                        f"head {existing['head_sha']}; designate will not "
                        "bless an unrecorded head movement"
                    )
                if pull.head_ref != str(existing["branch"]):
                    raise AggregatePrHeadDrift(
                        f"pull request #{pr_number} head branch moved from "
                        f"{existing['branch']!r} to {pull.head_ref!r}"
                    )
                if str(existing["authority_kind"]) != authority_kind:
                    # INFRA-445 slice A: authority is immutable for the
                    # life of a designation. Converting a live founder
                    # designation into an integration one (or back) would
                    # silently change WHO may authorize its combined head
                    # under every binding already taken against it. The
                    # supported path is ``release`` then a fresh
                    # designation, which advances ``designation_revision``
                    # and refuses every stale binding.
                    raise AggregatePrConflict(
                        f"aggregate pull request #{pr_number} is already "
                        f"designated with {existing['authority_kind']!r} "
                        f"authority, not {authority_kind!r}; release it "
                        "first with hermes aggregate-pr release"
                    )
                # A true no-op replay: identical durable and live identity.
                # The one thing a replay MAY still converge is a founding
                # review that has been recorded since the original
                # designation and was not bound atomically then.
                #
                # INFRA-445 slice A: never for an integration designation.
                # Its head branch is the Reviewer's own, so no review can
                # ever legitimately found it and a replay must not invent
                # one from a coincidental head match.
                if (
                    authority_kind == AUTHORITY_FOUNDER
                    and existing["founding_review_id"] is None
                ):
                    founding_review_id = self._founding_review_id(
                        connection,
                        project_key,
                        project.github_repo,
                        pr_number,
                        pull.head_sha,
                    )
                    if founding_review_id is not None:
                        connection.execute(
                            "UPDATE aggregate_pull_requests SET "
                            "founding_review_id = ?, updated_at = ? "
                            "WHERE project_key = ? "
                            "AND founding_review_id IS NULL",
                            (founding_review_id, stamp, project_key),
                        )
            else:
                # INFRA-445 slice A: for ``'integration'`` the founding
                # lookup is SKIPPED, not merely allowed to answer None --
                # see this method's docstring. Its ambiguity refusal is
                # skipped with it, deliberately: two open reviews of the
                # owned seed would be a fact about nothing.
                founding_review_id = (
                    None
                    if authority_kind == AUTHORITY_INTEGRATION
                    else self._founding_review_id(
                        connection,
                        project_key,
                        project.github_repo,
                        pr_number,
                        pull.head_sha,
                    )
                )
                # Packet 1: with no review row yet, the founding identity
                # is the PULL REQUEST'S OWN LIVE HEAD -- the candidate
                # whose wake was admitted and whose verdict has not been
                # submitted. ``record_verdict_in`` fills the review id in
                # the same transaction that inserts that review row, so
                # the identity is never re-derived from mutable state.
                # Sol correction ad0a8238 packet 1: the head is recorded
                # ALWAYS, not only when no review exists yet, so the
                # founding review id and the founding candidate SHA can
                # never name different commits (see
                # ``aggregate_founding_sha``).
                founding_candidate_sha = pull.head_sha
                if existing is not None:
                    connection.execute(
                        "UPDATE aggregate_pull_requests SET repository = ?, "
                        "pr_number = ?, branch = ?, base_branch = ?, "
                        "head_sha = ?, revision = revision + 1, "
                        "designation_revision = designation_revision + 1, "
                        "designated_at = ?, designated_by = ?, "
                        "state = 'accepting', "
                        "updated_at = ?, founding_review_id = ?, "
                        "founding_candidate_sha = ?, "
                        "finalized_head_sha = NULL, "
                        "intent_state = 'none', intent_prior_head_sha = NULL, "
                        "intent_head_sha = NULL, intent_candidate_sha = NULL, "
                        "intent_review_id = NULL, "
                        "intent_renewed_review_id = NULL, "
                        "intent_created_at = NULL, landed_merge_sha = NULL, "
                        "landed_combined_head_sha = NULL, "
                        "landed_relation = NULL, authority_kind = ?, "
                        "integration_seed_sha = ? "
                        "WHERE project_key = ?",
                        (
                            project.github_repo,
                            pr_number,
                            pull.head_ref,
                            project.integration_branch,
                            pull.head_sha,
                            stamp,
                            by,
                            stamp,
                            founding_review_id,
                            founding_candidate_sha,
                            authority_kind,
                            integration_seed_sha,
                            project_key,
                        ),
                    )
                else:
                    connection.execute(
                        "INSERT INTO aggregate_pull_requests(project_key, "
                        "repository, pr_number, branch, base_branch, head_sha, "
                        "revision, designation_revision, designated_at, "
                        "designated_by, state, updated_at, founding_review_id, "
                        "founding_candidate_sha, intent_state, "
                        "authority_kind, integration_seed_sha) "
                        "VALUES (?, ?, ?, ?, ?, ?, 1, 1, ?, ?, "
                        "'accepting', ?, ?, ?, 'none', ?, ?)",
                        (
                            project_key,
                            project.github_repo,
                            pr_number,
                            pull.head_ref,
                            project.integration_branch,
                            pull.head_sha,
                            stamp,
                            by,
                            stamp,
                            founding_review_id,
                            founding_candidate_sha,
                            authority_kind,
                            integration_seed_sha,
                        ),
                    )
        row = self.get(project_key)
        assert row is not None
        return row

    #: The review states a SUPERSEDED founding candidate may be in for its
    #: aggregate to accept a founding successor. Deliberately excludes
    #: ``approved`` (that approval is merely fenced pending ``finalize``;
    #: transferring the founding identity out from under it would strand
    #: an authorized head), ``merged``/``externally_integrated`` (already
    #: landed) and ``reconciliation_required`` (see
    #: :data:`RECONCILIATION_HOLD_FOUNDING_STATES`).
    #:
    #: Sol correction d68e2f38 adds ``stale``. It is the state the SUPPORTED
    #: post-finalize head-drift path produces: ``_drive_merge`` reads the
    #: live pull request, finds its head is no longer the authorized
    #: combined head, merges NOTHING, and transitions the founding review
    #: to ``'stale'`` (``reviews.py``'s
    #: "pull request no longer matches the approved candidate"). That is
    #: ordinary drift -- an operator or the Merger pushed the corrected
    #: founder onto the aggregate branch -- and it crosses no mutation
    #: boundary whatsoever, so exactly the same reasoning that makes a
    #: ``corrections_required`` or ``blocked`` founder succeedable applies:
    #: nothing landed, nothing is dropped, and the member ledger is
    #: retained and re-proven by the same cumulative git proofs. Omitting
    #: it left ``('finalizing', 'stale', ['stacked'])`` terminal, with
    #: ``release`` refusing the stacked member and ``redesignate`` refusing
    #: the founding state -- the precise deadlock this slice exists to
    #: remove.
    REDESIGNATABLE_FOUNDING_STATES = (
        "corrections_required",
        "superseded",
        "blocked",
        "stale",
    )

    #: Sol correction d68e2f38: the founding-review states that are
    #: OPERATOR-ONLY reconciliation holds rather than recoverable founding
    #: authority. ``reconciliation_required`` is set by exactly one thing
    #: -- a merge drive whose ``prove_landed`` crossed the GitHub mutation
    #: boundary and could not determine the outcome. The pull request may
    #: already own a merge commit, so no automatic re-founding may replace
    #: that identity; :data:`RECONCILIATION_HOLD_OPERATOR_PATH` names the
    #: verb that resolves it, and the refusal is
    #: :class:`AggregateReconciliationHold`, never the generic conflict.
    RECONCILIATION_HOLD_FOUNDING_STATES = ("reconciliation_required",)

    #: The supported operator path out of a founding-review reconciliation
    #: hold.
    RECONCILIATION_HOLD_OPERATOR_PATH = "hermes integration-reconcile"

    #: Sol correction d68e2f38: the aggregate LIFECYCLE states that are
    #: operator-only reconciliation holds. ``'settling'`` means the
    #: founding merge already landed; there is no founding identity left
    #: to correct, only member settlement to converge.
    RECONCILIATION_HOLD_AGGREGATE_STATES = ("settling",)

    #: The supported operator path out of an aggregate-state hold.
    SETTLING_HOLD_OPERATOR_PATH = (
        "hermes merge-settle (with hermes aggregate-pr reconcile for an "
        "unresolved publication intent)"
    )

    def redesignate_founder(
        self,
        project_key: str,
        *,
        pr_number: int,
        candidate_sha: str,
        expected_revision: int,
        by: str = "operator",
    ) -> AggregatePullRequest:
        """Transfer the founding identity to a CORRECTED founding candidate.

        Sol correction ad0a8238 packet 1: the ONE supported
        founding-successor path. A founding correction replaces the pull
        request's own head with a new candidate SHA and supersedes the old
        review; before this correction that corrected candidate was
        admitted as an ORDINARY exact-head review, whose id was not the
        stored founder, so every accepting/finalizing fence missed it and
        the aggregate pull request merged before ``finalize`` authorized
        anything. :meth:`GitHubIntakeGate.validate` now refuses that
        candidate outright until this method has run.

        Sol correction 18c2b69e packet 1 closes the lifecycle gap this
        method previously left open. The protocol deliberately permits an
        aggregate to accept, review and STACK members while its founding
        review is not yet approved, so a founding correction routinely
        arrives after members are already recorded. Refusing to re-found
        while any ``'stacked'`` member existed made that ordering a
        permanent deadlock: a member becomes ``'integrated'`` only
        through the founding merge, a ``corrections_required`` founder
        can never drive that merge, ``release`` refuses for the same
        reason, and intake correctly refuses the corrected same-branch
        candidate until this method has run. The operator chose the
        second escape Sol offered: a corrected CUMULATIVE head may be
        re-founded while the existing member ledger is atomically
        RETAINED and re-proven.

        The distinction that makes that safe is ``designation_revision``
        versus ``revision``:

        - ``designation_revision`` identifies the DESIGNATION -- this
          pull request, this repository, this branch and this member
          ledger. Re-founding changes none of them, so it is left
          UNCHANGED and every admitted wake, pending review and stacked
          member bound to it stays valid, ``prepare``'s binding
          compare-and-set still matches, and nothing is stranded.
        - ``revision`` identifies the published HEAD. Re-founding
          advances the head, so it advances, and any ``prepare`` still
          holding the older value loses RETRYABLY
          (:class:`AggregatePrRevisionStale`) with zero writes.

        Everything below happens in ONE ``BEGIN IMMEDIATE`` transaction,
        so SQLite serialization yields exactly one winner against a
        concurrent ``release``, ``finalize``, ``prepare``/``stack`` or
        wake admission. It refuses, with ZERO writes:

        - unless a live designation for exactly ``pr_number`` exists and
          is ``'accepting'`` -- or (Sol correction d3b8d453)
          ``'finalizing'`` while its bound founding review is NOT
          approved, or absent. That is the durable transition back to
          ``'accepting'`` for the aggregate that escaped before
          ``finalize`` grew its founding-authority fence: such a row
          authorized a head no approved review ever stood behind, and
          with a member ``'stacked'`` neither ``release`` nor (before
          this correction) this method could recover it. The recovery
          preserves and re-proves every retained member exactly as the
          accepting path does, clears ``finalized_head_sha``, and returns
          the row to ``'accepting'`` in the SAME transaction. A
          ``'finalizing'`` aggregate whose bound founder IS approved
          still refuses: that approval authorized an exact head, so the
          designation is released, never re-founded. A ``'settling'`` or
          ``'closed'`` aggregate always refuses -- ``'settling'`` with
          :class:`AggregateReconciliationHold` naming ``hermes
          merge-settle``, because the founding merge already landed and
          only member settlement is owed.

          Sol correction d68e2f38 completes that recovery for the
          SUPPORTED post-finalize head-drift path. ``_drive_merge``
          transitions a founding review to ``'stale'`` when the live pull
          request no longer matches the authorized head -- it merges
          nothing and crosses no mutation boundary -- so
          ``('finalizing', 'stale', ['stacked'])`` is ordinary drift, not
          a hold. ``'stale'`` therefore joins
          :data:`REDESIGNATABLE_FOUNDING_STATES`, and BOTH paths through
          this method (the ``'accepting'`` one and this ``'finalizing'``
          recovery) admit it under every proof unchanged;
        - unless ``expected_revision`` still matches the tracked
          ``revision`` (:class:`AggregatePrRevisionStale`);
        - while a combined-head publication INTENT is pending: the
          Merger may be pushing that head to this very branch, so the
          tracked prior head is not knowable until ``aggregate-pr
          reconcile`` has resolved it. Retryable, never terminal. An
          admitted-but-unreviewed stack wake, an approved
          ``stack_state='pending'`` review and a recorded ``'stacked'``
          member are NO LONGER refusals -- they are retained obligations
          of the same designation, and re-proving them is exactly what
          this method does;
        - when a review EXISTS for the prior founding candidate and is
          not in :data:`REDESIGNATABLE_FOUNDING_STATES`
          (``corrections_required``/``superseded``/``blocked``/``stale``).
          An ``approved`` founder is refused: its approval is merely
          fenced pending ``finalize``, and this call never silently
          releases it. A founder in
          :data:`RECONCILIATION_HOLD_FOUNDING_STATES` is refused with the
          DISTINCT :class:`AggregateReconciliationHold`, naming
          ``hermes integration-reconcile`` -- Sol correction d68e2f38
          requires the operator-only holds to be told apart from the
          recoverable states, never folded into one message.
          NO review at all is not a refusal (Sol correction 18c2b69e):
          once a member has stacked, the founding candidate is no longer
          the pull request's head and can never enter review through it,
          so refusing here left an accepting aggregate that ``release``
          and ``redesignate`` BOTH refused. There is no approval to
          protect and nothing reviewed is dropped;
        - when the LIVE pull request is not open, is retargeted, has
          moved off the tracked branch, or its head is not exactly
          ``candidate_sha`` (:class:`AggregatePrHeadDrift`);
        - when the corrected head is not CUMULATIVE
          (:class:`AggregatePrNotCumulative`). Proven with real git, from
          the project's own checkout, in two parts: the tracked
          ``head_sha`` -- which already contains the founder and every
          stacked member -- must be an ancestor of (or equal to) the
          corrected SHA, and every ``'stacked'`` member's own recorded
          ``stacked_head_sha`` must be an ancestor of (or equal to) it
          too. A corrected head that drops a reviewed member is refused
          before any write, exactly as ``prepare`` refuses one.

        On success, in that same transaction: ``founding_candidate_sha``
        becomes the corrected SHA, ``founding_review_id`` is CLEARED (to
        be filled atomically by ``ReviewService.record_verdict_in`` when
        the corrected candidate's review row is inserted, exactly as
        after a ``designate``), the tracked ``head_sha`` becomes the
        corrected head, ``finalized_head_sha`` is cleared, ``revision``
        advances, ``designation_revision`` does NOT, members stay
        ``'stacked'``, and the transition is journalled as
        ``aggregate_pr.refounded`` naming the prior state, the prior and
        new founder, the prior and new head, and every retained member.
        A row recovered out of ``'finalizing'`` also returns to
        ``'accepting'``, under the same compare-and-set, which is what
        makes members admissible and the aggregate re-foundable again.

        An identical replay -- the aggregate is ``'accepting'`` and the
        founding candidate and tracked head are already this SHA -- is a
        true no-op that returns the existing row. A ``'finalizing'`` row
        at that same SHA is NOT a replay: it still owes the transition
        back to ``'accepting'``, so it performs it.

        ``release`` is deliberately NOT the recovery path here: it still
        refuses while any member is ``'stacked'``, because releasing
        around an independently reviewed member strands it. Re-founding
        is the recovery path.
        """

        project = self._require_project(project_key)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM aggregate_pull_requests WHERE project_key = ?",
                (project_key,),
            ).fetchone()
            if row is None or str(row["state"]) == "closed":
                raise AggregatePrNotDesignated(
                    f"project {project_key!r} has no live aggregate PR"
                )
            if int(row["pr_number"]) != pr_number:
                raise AggregatePrConflict(
                    f"pr_number {pr_number} does not match the designated "
                    f"aggregate PR #{row['pr_number']}"
                )
            state = str(row["state"])
            if str(row["authority_kind"]) == AUTHORITY_INTEGRATION:
                # INFRA-445 slice D (diagnosis section 9.1 item 8): an
                # integration designation has no founder to re-found. The
                # only transition this verb owns for it is the SAME
                # ``'finalizing' -> 'accepting'`` recovery, keeping the
                # member ledger; every founder-state row is skipped.
                return self._redesignate_integration_in(
                    connection,
                    project,
                    row,
                    candidate_sha=candidate_sha,
                    expected_revision=expected_revision,
                    by=by,
                    stamp=stamp,
                )
            if (
                state == "accepting"
                and str(row["founding_candidate_sha"] or "") == candidate_sha
                and str(row["head_sha"]) == candidate_sha
            ):
                # A true no-op replay of this caller's own transition.
                # Sol correction d3b8d453: only an ``'accepting'`` row is
                # already in the state this call produces. A
                # ``'finalizing'`` row at the same SHA is NOT a replay --
                # it still owes the transition back to ``'accepting'``
                # below -- so it falls through to the fence.
                return _aggregate_row_to_model(row)
            if state in self.RECONCILIATION_HOLD_AGGREGATE_STATES:
                # Sol correction d68e2f38: named, never silent. The
                # founding merge LANDED; only member settlement is owed,
                # and no founding identity remains to correct.
                raise AggregateReconciliationHold(
                    f"aggregate pull request #{pr_number} is "
                    f"{row['state']!r}, not accepting: the founding merge "
                    "already landed and this is an operator-only "
                    "reconciliation hold, not a founding correction; "
                    f"converge it with {self.SETTLING_HOLD_OPERATOR_PATH}"
                )
            if state not in ("accepting", "finalizing"):
                raise AggregatePrConflict(
                    f"aggregate pull request #{pr_number} is "
                    f"{row['state']!r}, not accepting; a finalized or "
                    "settling aggregate is released, never re-founded"
                )
            if (
                state == "finalizing"
                # Sol correction d3b8d453: the durable transition back to
                # ``'accepting'`` for the aggregate that already escaped.
                # ``finalize`` now fences an unapproved founder, but a row
                # finalized BEFORE that fence existed (or one whose bound
                # founder stopped being approved afterwards) is recovered
                # here instead of being stranded: ``release`` refuses
                # while a member is ``'stacked'``, and before this
                # correction so did this method. An aggregate whose bound
                # founding review IS approved still refuses -- that
                # approval authorized an exact head, and re-founding out
                # from under it would strand it; release it instead.
                and self._founding_authority_refusal(connection, row) is None
            ):
                raise AggregatePrConflict(
                    f"aggregate pull request #{pr_number} is "
                    "'finalizing' with an approved founding review "
                    f"({row['founding_review_id']}) bound to the exact "
                    "authorized head; it is released, never re-founded"
                )
            if int(row["revision"]) != expected_revision:
                raise AggregatePrRevisionStale(
                    f"expected revision {expected_revision}, current "
                    f"revision is {row['revision']}"
                )
            outstanding = self._pending_publication_intent(connection, project_key)
            if outstanding is not None:
                raise AggregatePrConflict(
                    f"aggregate pull request #{pr_number} cannot be "
                    f"re-founded: {outstanding}"
                )
            prior_sha = aggregate_founding_sha(connection, row)
            if prior_sha is None:
                raise AggregatePrConflict(
                    f"aggregate pull request #{pr_number} binds no founding "
                    "candidate; designate it before re-founding"
                )
            prior = connection.execute(
                "SELECT review_id, state FROM reviews WHERE project_key = ? "
                "AND reviewed_sha = ? ORDER BY created_at DESC LIMIT 1",
                (project_key, prior_sha),
            ).fetchone()
            # Sol correction 18c2b69e packet 1: an UNREVIEWED founding
            # candidate is no longer a refusal. The protocol lets a member
            # be stacked before the founder is reviewed, and once it is,
            # the aggregate head has moved past the founding candidate, so
            # that candidate can never enter review through its own pull
            # request again. Refusing here left exactly the state the
            # packet forbids: an accepting aggregate that ``release``
            # refuses (a member is stacked) AND ``redesignate`` refuses
            # ("nothing to succeed"). There is no approval to protect when
            # no review row exists, and nothing reviewed is dropped, so
            # the re-founding proceeds -- with the same cumulative proofs.
            if prior is not None and (
                str(prior["state"]) in self.RECONCILIATION_HOLD_FOUNDING_STATES
            ):
                # Sol correction d68e2f38: the ONE founding state whose
                # outcome is genuinely unknown, distinguished from the
                # recoverable ones with its own type and its own named
                # operator path. A ``reconciliation_required`` founder
                # got that state from a merge drive that crossed the
                # GitHub mutation boundary and could not prove what
                # landed, so the pull request may already own a merge
                # commit. Re-founding would replace an identity that may
                # be bound to a real merge; the hold stands, explicitly,
                # until the operator's own verb has resolved it.
                raise AggregateReconciliationHold(
                    f"the founding review {prior['review_id']} is "
                    f"{prior['state']!r}: a merge attempt crossed the "
                    "mutation boundary with an unknown outcome, so this is "
                    "an operator-only reconciliation hold and NOT a "
                    "founding correction; resolve it with "
                    f"{self.RECONCILIATION_HOLD_OPERATOR_PATH} before "
                    "re-founding"
                )
            if prior is not None and (
                str(prior["state"]) not in self.REDESIGNATABLE_FOUNDING_STATES
            ):
                raise AggregatePrConflict(
                    f"the founding review {prior['review_id']} is "
                    f"{prior['state']!r}; only a "
                    f"{'/'.join(self.REDESIGNATABLE_FOUNDING_STATES)} "
                    "founding review may be succeeded by a corrected "
                    "candidate"
                )
            try:
                pull = self._github.get_pull_request(project.github_repo, pr_number)
            except GitHubError as error:
                raise AggregatePrConflict(
                    f"could not read pull request #{pr_number}: {error}"
                ) from error
            if pull.state != "open" or pull.merged:
                raise AggregatePrConflict(
                    f"pull request #{pr_number} is not open"
                )
            if pull.base_ref != project.integration_branch:
                raise AggregatePrConflict(
                    f"pull request #{pr_number} base {pull.base_ref!r} is not "
                    f"the integration branch {project.integration_branch!r}"
                )
            if pull.head_ref != str(row["branch"]):
                raise AggregatePrHeadDrift(
                    f"pull request #{pr_number} head branch moved from "
                    f"{row['branch']!r} to {pull.head_ref!r}"
                )
            # Sol correction 18c2b69e packet 1: the corrected head must be
            # CUMULATIVE over everything this designation has already
            # published, proven with real git BEFORE the live-head
            # equality check and long before any write. The tracked
            # ``head_sha`` already contains the founder and every stacked
            # member, and each member's own recorded ``stacked_head_sha``
            # is re-proven independently, so a corrected head that quietly
            # drops a reviewed member is refused with zero writes.
            prior_head = str(row["head_sha"])
            self._prove_refound_retains(
                project,
                retained_head=prior_head,
                corrected_sha=candidate_sha,
                what="the tracked aggregate head",
            )
            retained = connection.execute(
                "SELECT candidate_sha, review_id, stacked_head_sha FROM "
                "aggregate_stack_members WHERE project_key = ? AND "
                "pr_number = ? AND state = 'stacked' ORDER BY position",
                (project_key, pr_number),
            ).fetchall()
            for member in retained:
                self._prove_refound_retains(
                    project,
                    retained_head=str(member["stacked_head_sha"]),
                    corrected_sha=candidate_sha,
                    what=f"stacked member {member['candidate_sha']}",
                )
            if pull.head_sha != candidate_sha:
                raise AggregatePrHeadDrift(
                    f"pull request #{pr_number} live head {pull.head_sha} is "
                    f"not the corrected founding candidate {candidate_sha}; "
                    "redesignate authorizes only the exact live head"
                )
            cursor = connection.execute(
                "UPDATE aggregate_pull_requests SET founding_candidate_sha = ?, "
                "founding_review_id = NULL, head_sha = ?, "
                "state = 'accepting', "
                "finalized_head_sha = NULL, revision = revision + 1, "
                "designated_at = ?, designated_by = ?, updated_at = ? "
                "WHERE project_key = ? AND pr_number = ? AND revision = ? "
                "AND state = ?",
                (
                    candidate_sha,
                    candidate_sha,
                    stamp,
                    by,
                    stamp,
                    project_key,
                    pr_number,
                    expected_revision,
                    state,
                ),
            )
            if cursor.rowcount != 1:
                raise AggregatePrRevisionStale(
                    "the re-designation compare-and-set was lost to a "
                    "concurrent caller"
                )
            EventStore(self._database).append(
                connection,
                EventInput(
                    event_type="aggregate_pr.refounded",
                    aggregate_type="aggregate_pull_request",
                    aggregate_id=f"aggregate:{project_key}:{pr_number}",
                    actor=by,
                    payload={
                        "project_key": project_key,
                        "pr_number": pr_number,
                        "prior_state": state,
                        "prior_founding_candidate_sha": prior_sha,
                        "prior_founding_review_id": (
                            None if prior is None else str(prior["review_id"])
                        ),
                        "founding_candidate_sha": candidate_sha,
                        "prior_head_sha": prior_head,
                        "head_sha": candidate_sha,
                        "expected_revision": expected_revision,
                        "designation_revision": int(row["designation_revision"]),
                        "retained_member_shas": [
                            str(member["candidate_sha"]) for member in retained
                        ],
                        "retained_member_head_shas": [
                            str(member["stacked_head_sha"]) for member in retained
                        ],
                    },
                ),
            )
            stored = connection.execute(
                "SELECT * FROM aggregate_pull_requests WHERE project_key = ?",
                (project_key,),
            ).fetchone()
            return _aggregate_row_to_model(stored)

    def finalize(
        self, project_key: str, *, pr_number: int, expected_revision: int
    ) -> AggregatePullRequest | CustodyTarget:
        """Authorize the combined head the founding merge may land.

        INFRA-364: when ``pr_number`` names the LIVE ``ci_repair_custody``
        row rather than the aggregate designation, this dispatches to
        :meth:`_finalize_repair` and returns a ``CustodyTarget`` (kind
        ``'repair'``) wrapping the updated row instead of an
        ``AggregatePullRequest`` -- there is no repair-row equivalent of
        that aggregate-only dataclass, and returning the raw target avoids
        a circular import with :mod:`hermes_orchestrator.ci_repair_custody`
        (which already imports ``ProvenMerge`` from this module). Every
        proof below is unchanged for the aggregate path.

        Sol correction b0507ba1 packet 1: the explicit, DURABLE transition
        that ends the accepting phase. It is the only thing that unfences
        the founding review's merge settlement, and it records exactly
        WHICH head it authorized, so a push that lands after finalization
        can never be merged on the strength of this authorization.

        Refuses, with zero writes:

        - unless the designation exists and is ``'accepting'``
          (:class:`AggregatePrNotFinalized`); a replay against an
          already-``'finalizing'`` row at the same head and revision is a
          true no-op that returns the existing row;
        - unless ``expected_revision`` still matches the tracked
          ``revision`` (:class:`AggregatePrRevisionStale`);
        - while ANY nonterminal bound obligation is outstanding -- a
          pending publication intent, an admitted stack wake that has not
          been reviewed, or an approved review still in
          ``stack_state='pending'`` (see :meth:`_nonterminal_obligations`);
        - when the LIVE pull-request identity no longer holds, including
          a live head that is not the tracked head
          (:class:`AggregatePrHeadDrift`);
        - Sol correction d3b8d453: unless ``founding_review_id`` names an
          APPROVED, non-stack-member review of this same repository, pull
          request and branch whose ``reviewed_sha`` is the aggregate's
          current ``founding_candidate_sha``
          (:class:`AggregateFounderUnapproved`, see
          :meth:`_founding_authority_refusal`). The proof is read inside
          this transaction, so it is serialized with the compare-and-set
          below: a founding ``corrections_required`` verdict committed
          before it makes this finalization refuse, and a finalization
          that commits first cannot be rebound afterwards. Without it an
          unreviewed or corrected-but-unreviewed founder finalized
          unchallenged, and the founder's later correction produced the
          ``finalizing``/``stacked``/``corrections_required`` deadlock
          that ``redesignate_founder`` (accepting-only, before this
          correction) and ``release`` (a member is stacked) BOTH refused.

        On success the row moves to ``'finalizing'`` with
        ``finalized_head_sha`` = the tracked head, under a compare-and-set
        on both the state and the revision.

        INFRA-445 slice C: for ``authority_kind='integration'`` the
        founding-authority clause is replaced by
        :meth:`_integration_authority_refusal` (at least one stacked
        member, every one approved and unmerged) and refuses as plain
        :class:`AggregatePrNotFinalized`; every other clause, and the
        whole founder path, is unchanged. Such a row is then landed by
        ``aggregate-pr land`` (``ReviewService.land_aggregate``).
        """

        project = self._require_project(project_key)
        # INFRA-364: an exact ``pr_number`` match against the LIVE repair
        # custody row is conclusive -- see :meth:`_live_repair_row`.
        repair_row = self._live_repair_row(project_key, pr_number)
        if repair_row is not None:
            return self._finalize_repair(
                project, project_key, pr_number=pr_number,
                expected_revision=expected_revision,
            )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM aggregate_pull_requests WHERE project_key = ?",
                (project_key,),
            ).fetchone()
            if row is None or str(row["state"]) == "closed":
                raise AggregatePrNotDesignated(
                    f"project {project_key!r} has no live aggregate PR"
                )
            if int(row["pr_number"]) != pr_number:
                raise AggregatePrConflict(
                    f"pr_number {pr_number} does not match the designated "
                    f"aggregate PR #{row['pr_number']}"
                )
            if str(row["state"]) == "finalizing":
                # An identical replay of the caller's own committed
                # transition: a no-op, never a second authorization.
                if (
                    int(row["revision"]) == expected_revision
                    and str(row["finalized_head_sha"] or "") == str(row["head_sha"])
                ):
                    return _aggregate_row_to_model(row)
                raise AggregatePrNotFinalized(
                    f"aggregate pull request #{pr_number} is already "
                    f"finalized at head {row['finalized_head_sha']} "
                    f"(revision {row['revision']})"
                )
            if str(row["state"]) != "accepting":
                raise AggregatePrNotFinalized(
                    f"aggregate pull request #{pr_number} is "
                    f"{row['state']!r}, not accepting; it cannot be "
                    "finalized"
                )
            if int(row["revision"]) != expected_revision:
                raise AggregatePrRevisionStale(
                    f"expected revision {expected_revision}, current "
                    f"revision is {row['revision']}"
                )
            outstanding = self._nonterminal_obligations(
                connection,
                project_key,
                pr_number=pr_number,
                include_stacked=False,
            )
            if outstanding is not None:
                raise AggregatePrNotFinalized(
                    f"aggregate pull request #{pr_number} cannot be "
                    f"finalized: {outstanding}"
                )
            pull = self._live_aggregate_pull(
                project, row, drift_error=AggregatePrHeadDrift
            )
            head_sha = str(row["head_sha"])
            if pull.head_sha != head_sha:
                raise AggregatePrHeadDrift(
                    f"the live pull request head {pull.head_sha} is not the "
                    f"tracked head {head_sha}"
                )
            # Sol correction d3b8d453: THE founding-authority fence, read
            # in this transaction and therefore serialized with the
            # compare-and-set below. Zero writes on every refusal path.
            # INFRA-445 slice C: an ``'integration'`` designation has no
            # founder, so its authority is REPLACED (not extended) by the
            # member proof; the founder clauses are never evaluated for
            # it, and a ``'founder'`` row takes exactly the prior path.
            unapproved = (
                self._integration_authority_refusal(connection, row)
                if str(row["authority_kind"]) == AUTHORITY_INTEGRATION
                else self._founding_authority_refusal(connection, row)
            )
            if unapproved is not None:
                # INFRA-445 slice C: an integration designation has no
                # founder to be unapproved, so its refusal is the plain
                # parent class rather than a misnamed founder refusal.
                refusal = (
                    AggregatePrNotFinalized
                    if str(row["authority_kind"]) == AUTHORITY_INTEGRATION
                    else AggregateFounderUnapproved
                )
                raise refusal(
                    f"aggregate pull request #{pr_number} cannot be "
                    f"finalized: {unapproved}"
                )
            connection.execute(
                "UPDATE aggregate_pull_requests SET state = 'finalizing', "
                "finalized_head_sha = ?, revision = revision + 1, "
                "updated_at = ? WHERE project_key = ? AND revision = ? "
                "AND state = 'accepting'",
                (head_sha, stamp, project_key, expected_revision),
            )
            stored = connection.execute(
                "SELECT * FROM aggregate_pull_requests WHERE project_key = ?",
                (project_key,),
            ).fetchone()
            if str(stored["state"]) != "finalizing":
                raise AggregatePrRevisionStale(
                    "the finalization compare-and-set was lost to a "
                    "concurrent caller"
                )
            return _aggregate_row_to_model(stored)

    def _finalize_repair(
        self,
        project: ProjectConfig,
        project_key: str,
        *,
        pr_number: int,
        expected_revision: int,
    ) -> CustodyTarget:
        """INFRA-364: :meth:`finalize` for a ``ci_repair_custody`` target.

        Mirrors the aggregate body above statement-for-statement:
        :meth:`_nonterminal_obligations` (with ``table=CUSTODY_REPAIR``),
        :meth:`_live_aggregate_pull` and :meth:`_founding_authority_refusal`
        all run UNCHANGED against the repair row -- the same founder-
        approval and no-nonterminal-obligation proofs the aggregate owes.
        On success the row moves to ``'finalizing'`` with
        ``finalized_head_sha`` = the tracked head, exactly as the
        aggregate's own ``finalize`` does.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            # INFRA-364: ``(project_key, pr_number)`` is no longer unique
            # -- a terminal (consumed/abandoned) row for this SAME pull
            # request is retained as durable history, and a fresh
            # ``begin`` may have re-bound it. The LIVE-state filter here
            # is what resolves the ONE row this whole operation may read
            # or write; its ``custody_id`` is carried into every
            # subsequent statement below so a history row sharing this
            # ``pr_number`` can never be read or written by this call.
            placeholders = ", ".join("?" for _ in REPAIR_OPEN_STATES)
            row = connection.execute(
                "SELECT * FROM ci_repair_custody WHERE project_key = ? "
                f"AND pr_number = ? AND state IN ({placeholders})",
                (project_key, pr_number, *REPAIR_OPEN_STATES),
            ).fetchone()
            if row is None:
                raise AggregatePrNotDesignated(
                    f"project {project_key!r} has no live ci-repair custody "
                    f"#{pr_number}"
                )
            custody_id = str(row["custody_id"])
            if str(row["state"]) == "finalizing":
                if (
                    int(row["revision"]) == expected_revision
                    and str(row["finalized_head_sha"] or "") == str(row["head_sha"])
                ):
                    return CustodyTarget(
                        kind="repair", table=CUSTODY_REPAIR, row=dict(row)
                    )
                raise AggregatePrNotFinalized(
                    f"ci-repair custody pull request #{pr_number} is "
                    f"already finalized at head {row['finalized_head_sha']} "
                    f"(revision {row['revision']})"
                )
            if int(row["revision"]) != expected_revision:
                raise AggregatePrRevisionStale(
                    f"expected revision {expected_revision}, current "
                    f"revision is {row['revision']}"
                )
            outstanding = self._nonterminal_obligations(
                connection,
                project_key,
                pr_number=pr_number,
                include_stacked=False,
                table=CUSTODY_REPAIR,
                custody_id=custody_id,
            )
            if outstanding is not None:
                raise AggregatePrNotFinalized(
                    f"ci-repair custody pull request #{pr_number} cannot "
                    f"be finalized: {outstanding}"
                )
            pull = self._live_aggregate_pull(
                project, row, drift_error=AggregatePrHeadDrift
            )
            head_sha = str(row["head_sha"])
            if pull.head_sha != head_sha:
                raise AggregatePrHeadDrift(
                    f"the live pull request head {pull.head_sha} is not the "
                    f"tracked head {head_sha}"
                )
            unapproved = self._founding_authority_refusal(connection, row)
            if unapproved is not None:
                raise AggregateFounderUnapproved(
                    f"ci-repair custody pull request #{pr_number} cannot "
                    f"be finalized: {unapproved}"
                )
            connection.execute(
                "UPDATE ci_repair_custody SET state = 'finalizing', "
                "finalized_head_sha = ?, revision = revision + 1, "
                "updated_at = ? WHERE project_key = ? AND pr_number = ? "
                "AND custody_id = ? AND revision = ? AND state = 'accepting'",
                (
                    head_sha, stamp, project_key, pr_number, custody_id,
                    expected_revision,
                ),
            )
            stored = connection.execute(
                "SELECT * FROM ci_repair_custody WHERE project_key = ? "
                "AND pr_number = ? AND custody_id = ?",
                (project_key, pr_number, custody_id),
            ).fetchone()
            if str(stored["state"]) != "finalizing":
                raise AggregatePrRevisionStale(
                    "the finalization compare-and-set was lost to a "
                    "concurrent caller"
                )
            return CustodyTarget(kind="repair", table=CUSTODY_REPAIR, row=dict(stored))

    def release(self, project_key: str) -> None:
        """Release the project's live aggregate PR.

        Sol correction b0507ba1 packet 2: the refusal fence counts ALL
        nonterminal bound obligations, not only recorded stack-member
        rows. Before this correction ``release`` looked at
        ``aggregate_stack_members.state = 'stacked'`` alone, so a
        candidate that had already been ADMITTED under this designation
        (its binding durably written by ``admit_wake``), or approved into
        ``stack_state='pending'``, could be released around: it stayed
        permanently fenced from its own-PR merge with no valid aggregate
        incorporation path left, and a re-designation made its binding
        silently rebindable. See :meth:`_nonterminal_obligations`.

        Advances ``designation_revision``, so every admission binding
        taken under this designation is refused from here on.

        Sol correction 18c2b69e packet 1: ``release`` is deliberately NOT
        the recovery path for a founding correction. It keeps refusing
        while any member is ``'stacked'``, because a reviewed member is
        never dropped and releasing around one strands it with no
        aggregate incorporation path and no own-PR merge. The supported
        recovery for a ``corrections_required`` founder is
        :meth:`redesignate_founder`, which RETAINS and re-proves the
        member ledger instead of discarding the designation.

        INFRA-445 slice A: for an ``'integration'`` designation ONLY,
        ``release`` also CLOSES the pull request. It has to. The
        Reviewer-owned ``integration/<project>-<designation_revision>``
        branch exists for no reason but this designation, and its pull
        request holds the project's single open-PR slot
        (``pull_request_publication`` ``open_pull_request_occupied``), so
        retiring the row while leaving the pull request open would leave
        the queue blocked by an artifact with no owner and no clearing
        command. That makes ``aggregate-pr open`` genuinely reversible,
        which is what an empty-ledger integration designation has to be.

        Order matters and is deliberate (critique M2 of 453ff477). The
        obligations fence and the retirement are ONE compare-and-set
        transaction, and the close runs AFTER it. Closing first let an
        ``integrate`` whose ``prepare`` committed between a read-only
        obligations check and the close push and stack a member onto a
        pull request that had just been closed, while the retirement then
        refused on that member: a stacked member on a closed pull request.
        Retired first, the designation has no live row, so no admission,
        ``prepare`` or ``stack`` can bind to it any more. A crash or a
        failed close after the retirement leaves a retired, unlanded
        integration row whose pull request is still open; re-running
        ``release`` closes it (``close_pull_request`` answers
        ``'already_closed'`` once it is). An ``authority_kind='founder'``
        designation -- every row that exists today, ``pr2-reboot``/3605
        included -- takes NONE of this: its head branch belongs to a
        Builder and closing it is not this command's business.

        Review correction (following c4adadb4): a ``GitHubRepositoryMismatch``
        from the close is not one of the transient failures this retries --
        the stored ``pr_number`` persistently resolves to a pull request in
        another repository, so closing it would touch a PR this designation
        never owned. The retirement above has already committed by the time
        the close is attempted, so that case is left as a silent no-op here
        rather than raised: nothing is stuck, and ``aggregate-pr open``
        still opens a fresh, correctly-bound pull request afterwards.
        """

        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM aggregate_pull_requests WHERE "
                "project_key = ? AND state IN "
                "('accepting', 'finalizing', 'settling')",
                (project_key,),
            ).fetchone()
            if row is None:
                retired = connection.execute(
                    "SELECT * FROM aggregate_pull_requests WHERE "
                    "project_key = ? AND state = 'closed' AND "
                    "authority_kind = ? AND landed_merge_sha IS NULL",
                    (project_key, AUTHORITY_INTEGRATION),
                ).fetchone()
                if retired is None:
                    raise AggregatePrNotDesignated(
                        f"project {project_key!r} has no live aggregate PR"
                    )
            else:
                retired = None
                outstanding = self._nonterminal_obligations(
                    connection,
                    project_key,
                    pr_number=int(row["pr_number"]),
                    include_stacked=True,
                )
                if outstanding is not None:
                    raise AggregatePrConflict(
                        f"aggregate pull request #{row['pr_number']} cannot be "
                        f"released: {outstanding}"
                    )
                cursor = connection.execute(
                    "UPDATE aggregate_pull_requests SET state = 'closed', "
                    "revision = revision + 1, "
                    "designation_revision = designation_revision + 1, "
                    "finalized_head_sha = NULL, "
                    "updated_at = ? WHERE project_key = ? AND revision = ? "
                    "AND state = ?",
                    (
                        self._now().isoformat(),
                        project_key,
                        int(row["revision"]),
                        str(row["state"]),
                    ),
                )
                if cursor.rowcount != 1:
                    raise AggregatePrRevisionStale(
                        "the release compare-and-set was lost to a concurrent "
                        "caller; nothing was written. Run aggregate-pr release "
                        "again"
                    )
        target = row if row is not None else retired
        if str(target["authority_kind"]) != AUTHORITY_INTEGRATION:
            return
        try:
            self._github.close_pull_request(
                str(target["repository"]),
                int(target["pr_number"]),
                comment=(
                    "Released by hermes aggregate-pr release: this "
                    "Reviewer-owned integration branch has no "
                    "outstanding members."
                ),
            )
        except GitHubRepositoryMismatch:
            # Review correction (following c4adadb4): the stored
            # pr_number persistently resolves to a pull request in
            # another repository -- the same condition
            # ``integration_pull_closed`` above already treats as
            # unusable rather than retryable. The retirement is the
            # compare-and-set transaction above, and it already
            # committed, so there is nothing left to lose by skipping
            # the close: closing (or even PATCHing a comment onto) a
            # pull request that was never this designation's would be
            # touching a foreign repository's PR, which is simply
            # wrong, not a retry-worthy transport failure. Leave it
            # untouched; ``aggregate-pr open`` still opens a fresh pull
            # request bound to this project's real repository, so the
            # designation is not stuck.
            return
        except GitHubError as error:
            raise AggregatePrConflict(
                f"aggregate pull request #{target['pr_number']} is retired but "
                f"could not be closed: {error}; retry hermes aggregate-pr "
                "release once GitHub is reachable (it closes the pull request "
                "of a retired integration designation)"
            ) from error

    # -- the stack-member binding compare-and-set -------------------------

    @staticmethod
    def _bound_member_review(
        connection: Any,
        project_key: str,
        *,
        candidate_sha: str,
        pr_number: int,
        designation_revision: int,
        allowed_stack_states: tuple[str, ...] = ("pending",),
        custody_id: str | None = None,
    ) -> Any:
        """The review row a stack incorporation may consume, or refuse.

        Sol correction 23a25779 packets 1 and 2 -- the exact compare-and-
        set, with ZERO writes on any mismatch:

        - a review must exist for this exact candidate and be ``approved``
          and unmerged;
        - ``stack_state`` must be ``'pending'`` -- an ordinary or FOUNDING
          approved review (``stack_state IS NULL``) is never a member;
        - ``aggregate_pr_number`` must be exactly this pull request;
        - ``aggregate_revision`` must be exactly the designation revision
          the candidate was admitted under, so a designation released or
          re-designated since admission refuses the stale binding.

        Sol correction 558fe7f6 packet 1: ``custody_id``, passed only by a
        repair-custody caller (``_prepare_repair``, ``_record_member_in``
        for a repair target), narrows identity past the numeric
        ``designation_revision`` compare -- ``ci_repair_custody.
        custody_revision`` restarts at 1 on every fresh ``CiRepairCustody.
        begin``, so an abandoned custody attempt's own revision can
        numerically collide with a freshly begun replacement's. The
        review row's own persisted ``custody_id`` (written once, at
        admission, by ``ReviewService.record_verdict_in``) must then equal
        exactly this value; a NON-NULL persisted value that differs
        refuses with the SAME typed ``STACK_BINDING_CUSTODY_REPLACED``
        code :func:`consume_admitted_binding` uses, with zero writes.

        Sol correction 558fe7f6 packet 2 (G1): a NULL persisted
        ``custody_id`` is a pre-118 row -- migration 0118 documents this
        exact compatibility case, and :func:`consume_admitted_binding`
        already treats a NULL binding ``custody_id`` as revision-only.
        Refusing here too, as an earlier pass did, fabricated an
        "abandoned and replaced" refusal for a row that predates the
        column and stranded the member permanently; a NULL persisted
        value is therefore accepted exactly as before this correction,
        never compared against the caller's ``custody_id``.
        """

        review_row = connection.execute(
            "SELECT * FROM reviews WHERE project_key = ? AND "
            "reviewed_sha = ? ORDER BY created_at DESC LIMIT 1",
            (project_key, candidate_sha),
        ).fetchone()
        if review_row is None:
            raise StackMemberRejected(
                f"no review is recorded for candidate {candidate_sha}"
            )
        if review_row["state"] != "approved" or review_row["merge_sha"] is not None:
            raise StackMemberRejected(
                f"review {review_row['review_id']} is not an approved, "
                "unmerged candidate"
            )
        if review_row["stack_state"] not in allowed_stack_states:
            # INFRA-485 item 4: a candidate that WAS a recorded stack
            # member and was then excluded (``aggregate-pr exclude`` /
            # ``AggregatePrCoordinator.exclude_in`` clears
            # ``reviews.stack_state`` to NULL as part of the SAME
            # transaction that moves its ``aggregate_stack_members`` row
            # to ``'excluded'``) lands here too, and the generic "was not
            # admitted" text is actively wrong for it -- it WAS admitted;
            # it was removed. Name the excluded row when one exists for
            # this exact sha, with the same next step
            # ``prepare``'s own excluded-member refusal already gives.
            excluded_member = connection.execute(
                "SELECT 1 FROM aggregate_stack_members WHERE "
                "project_key = ? AND pr_number = ? AND candidate_sha = ? "
                "AND state = 'excluded'",
                (project_key, pr_number, candidate_sha),
            ).fetchone()
            if excluded_member is not None:
                raise StackMemberRejected(
                    f"candidate {candidate_sha} was excluded from this "
                    f"aggregate (review {review_row['review_id']} is "
                    f"stack_state={review_row['stack_state']!r}, not a "
                    "bindable member) and cannot be re-included under "
                    "the same sha; submit a corrected candidate (a new "
                    "sha) to rejoin the stack"
                )
            raise StackMemberRejected(
                f"review {review_row['review_id']} was not admitted as a "
                f"stack member (stack_state={review_row['stack_state']!r}); "
                "an ordinary or founding approved review can never be "
                "attached as a stack member"
            )
        if review_row["aggregate_pr_number"] is None or int(
            review_row["aggregate_pr_number"]
        ) != pr_number:
            raise StackMemberRejected(
                f"review {review_row['review_id']} is bound to aggregate "
                f"pull request {review_row['aggregate_pr_number']!r}, not "
                f"#{pr_number}"
            )
        if (
            custody_id is not None
            and review_row["custody_id"] is not None
            and str(review_row["custody_id"]) != custody_id
        ):
            raise StackMemberRejected(
                f"review {review_row['review_id']} was admitted under "
                f"ci-repair custody attempt {review_row['custody_id']!r}, "
                f"not the current custody attempt {custody_id!r}; the "
                "custody was abandoned and replaced since admission",
                code=STACK_BINDING_CUSTODY_REPLACED,
            )
        if review_row["aggregate_revision"] is None or int(
            review_row["aggregate_revision"]
        ) != designation_revision:
            raise StackMemberRejected(
                f"review {review_row['review_id']} was admitted under "
                f"aggregate designation revision "
                f"{review_row['aggregate_revision']!r}, not the current "
                f"designation revision {designation_revision}; the "
                "aggregate PR was released or re-designated since admission"
            )
        return review_row

    @staticmethod
    def _superseded_original(
        connection: Any,
        project_key: str,
        *,
        pr_number: int,
        candidate_sha: str,
        custody_id: str | None = None,
    ) -> Any:
        """The review of the candidate a RENEWED review replaces.

        Recording the renewed review for the same issue already retires
        the original through the ordinary review state machine
        (``record_verdict_in`` supersedes every open review for the
        issue), so the original is deliberately NOT required to still be
        ``approved`` here. What is still required -- and is exactly what
        packet 2 protects -- is that it was admitted as a stack member
        bound to THIS aggregate pull request; an ordinary or founding
        review can never be superseded into a stack.

        Sol correction 558fe7f6 packet 1: ``custody_id``, exactly as in
        :meth:`_bound_member_review`, narrows the identity a repair-custody
        caller checks past the pull request number alone. Sol correction
        558fe7f6 packet 2 (G1): a NULL persisted ``custody_id`` is a
        pre-118 row and is accepted exactly as before this correction,
        never compared against the caller's ``custody_id`` -- see
        :meth:`_bound_member_review` for why.
        """

        row = connection.execute(
            "SELECT * FROM reviews WHERE project_key = ? AND "
            "reviewed_sha = ? ORDER BY created_at DESC LIMIT 1",
            (project_key, candidate_sha),
        ).fetchone()
        if row is None:
            raise StackMemberRejected(
                f"no review is recorded for candidate {candidate_sha}"
            )
        if row["stack_state"] is None:
            raise StackMemberRejected(
                f"review {row['review_id']} was not admitted as a stack "
                "member; an ordinary or founding review can never be "
                "superseded into a stack"
            )
        if row["aggregate_pr_number"] is None or int(
            row["aggregate_pr_number"]
        ) != pr_number:
            raise StackMemberRejected(
                f"review {row['review_id']} is bound to aggregate pull "
                f"request {row['aggregate_pr_number']!r}, not #{pr_number}"
            )
        if (
            custody_id is not None
            and row["custody_id"] is not None
            and str(row["custody_id"]) != custody_id
        ):
            raise StackMemberRejected(
                f"review {row['review_id']} was admitted under ci-repair "
                f"custody attempt {row['custody_id']!r}, not the current "
                f"custody attempt {custody_id!r}; the custody was "
                "abandoned and replaced since admission",
                code=STACK_BINDING_CUSTODY_REPLACED,
            )
        return row

    def _live_aggregate_pull(
        self,
        project: ProjectConfig,
        row: Mapping[str, Any],
        *,
        drift_error: type[Exception] = StackMemberRejected,
    ) -> PullRequest:
        """Read and fully re-prove the live aggregate PR identity.

        ``drift_error`` types the ONE self-describing refusal a caller may
        want in its own vocabulary: a live head that is not the tracked
        head. ``finalize`` documents that refusal as
        :class:`AggregatePrHeadDrift`, so it passes that type rather than
        letting the generic :class:`StackMemberRejected` stand in for it
        (Sol correction ad0a8238 packet 1).
        """

        try:
            pull = self._github.get_pull_request(
                project.github_repo, int(row["pr_number"])
            )
        except GitHubError as error:
            raise StackMemberRejected(
                f"could not read the aggregate pull request: {error}"
            ) from error
        try:
            prove_aggregate_identity(project, pull, row)
        except AggregateIdentityUnproven as unproven:
            if unproven.code == AGGREGATE_HEAD_DRIFT:
                raise drift_error(str(unproven)) from unproven
            raise StackMemberRejected(str(unproven)) from unproven
        return pull

    def _prove_cumulative(
        self, project: ProjectConfig, *, prior_head: str, combined_head: str
    ) -> None:
        """Prove ``prior_head`` is preserved by ``combined_head``.

        Sol correction b0507ba1 packet 3: EVERY aggregate publication must
        be cumulative. Before this correction ``prepare`` proved only that
        the remote still equalled the prior head and that the NEWLY
        reviewed candidate was contained in the proposed combined head --
        never that the prior head itself survived. A caller could
        therefore publish a head containing the new candidate while
        dropping the founder or every previously stacked member; the
        founding review would then authorize that truncated head, and the
        loss surfaced only after the merge, when the dropped members could
        not settle.

        The proof is real git against the project's own checkout, and it
        runs at BOTH ends: here, before any intent row is written or any
        push can happen, and again in :meth:`_record_member_in` -- from
        the intent's own recorded ``intent_prior_head_sha`` -- before the
        tracked head is ever advanced. An unanswerable proof is never a
        proven one: a :class:`GitError` refuses exactly as a disproof
        does.

        Kept deliberately strict for a REWRITTEN (renewed-review)
        incorporation too. A renewal supersedes one member's CONTENT; it
        never authorizes dropping the prior aggregate head, which also
        carries the founder and every other member.
        """

        if prior_head == combined_head:
            return
        try:
            preserved = self._git.is_ancestor(
                project.repo_path, prior_head, combined_head
            )
        except GitError as error:
            raise AggregatePrNotCumulative(
                f"could not prove the tracked prior aggregate head "
                f"{prior_head} is preserved by the proposed combined head "
                f"{combined_head}: {error}"
            ) from error
        if not preserved:
            raise AggregatePrNotCumulative(
                f"the proposed combined head {combined_head} does not "
                f"preserve the tracked prior aggregate head {prior_head}: "
                "publication must be cumulative, and a head that drops the "
                "founder or any previously stacked member is refused "
                "before any publication intent is recorded or any push "
                "occurs"
            )

    def _prove_refound_retains(
        self,
        project: ProjectConfig,
        *,
        retained_head: str,
        corrected_sha: str,
        what: str,
    ) -> None:
        """Prove a CORRECTED founding candidate retains ``retained_head``.

        Sol correction 18c2b69e packet 1. ``redesignate_founder`` keeps
        the member ledger instead of refusing around it, so it owes the
        same cumulative proof ``prepare`` owes -- twice over, and in the
        re-founding's own vocabulary:

        - the tracked ``head_sha`` must be preserved. It already contains
          the founder and every stacked member, so this is the single
          fact that makes retention sound; and
        - every ``'stacked'`` member's own recorded ``stacked_head_sha``
          must be preserved independently. In normal operation that
          follows from the first proof, which is exactly why it is worth
          asserting: a ledger that has somehow diverged from the tracked
          head fails closed here rather than re-founding around a
          reviewed member.

        Real git, read-only, against the project's own checkout, and run
        before any write. An unanswerable proof is never a proven one.
        """

        if retained_head == corrected_sha:
            return
        try:
            preserved = self._git.is_ancestor(
                project.repo_path, retained_head, corrected_sha
            )
        except GitError as error:
            raise AggregatePrNotCumulative(
                f"could not prove the corrected founding candidate "
                f"{corrected_sha} retains {what} ({retained_head}): {error}"
            ) from error
        if not preserved:
            raise AggregatePrNotCumulative(
                f"the corrected founding candidate {corrected_sha} drops "
                f"{what} ({retained_head}); re-founding RETAINS the member "
                "ledger, so a corrected head that is not cumulative over "
                "everything this designation already published is refused "
                "with zero writes"
            )

    # -- publication intent ------------------------------------------------

    def prepare(
        self,
        project_key: str,
        *,
        pr_number: int,
        candidate_sha: str,
        combined_head_sha: str,
        expected_revision: int,
        renewed_review_id: str | None = None,
    ) -> PublicationIntent:
        """Journal the combined-head publication intent BEFORE the push.

        Sol correction 23a25779 packet 3: combined-head publication is
        serialized here, ahead of any remote mutation. In ONE transaction
        this compares-and-sets the aggregate ``revision`` and the prior
        head (the tracked ``head_sha``, re-proven equal to the LIVE remote
        head), refuses when another intent is already pending, re-proves
        the full live pull-request identity, compares-and-sets the
        candidate's admission binding
        (:meth:`_bound_member_review`), and records
        ``intent_state='pending'``. A second ``prepare`` racing from the
        same revision therefore LOSES with zero writes, before it can
        overwrite the remote head.

        Incorporation kind is decided here, from the local checkout: a
        candidate that is not an ancestor of the combined head is a
        ``'rewritten'`` (conflict-resolved) incorporation, and is REFUSED
        unless ``renewed_review_id`` names an approved, stack-pending
        review bound to this same aggregate whose own reviewed SHA is an
        ancestor of the combined head -- the exact rewritten behavior,
        renewed-reviewed. A rewritten incorporation can therefore never
        become merge-eligible on the strength of the original approval.
        """

        project = self._require_project(project_key)
        # INFRA-364: an exact ``pr_number`` match against the LIVE repair
        # custody row is conclusive -- see :meth:`_live_repair_row`.
        repair_row = self._live_repair_row(
            project_key, pr_number, states=("accepting",)
        )
        if repair_row is not None:
            return self._prepare_repair(
                project,
                repair_row,
                candidate_sha=candidate_sha,
                combined_head_sha=combined_head_sha,
                expected_revision=expected_revision,
                renewed_review_id=renewed_review_id,
            )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM aggregate_pull_requests WHERE project_key = ? "
                "AND state = 'accepting'",
                (project_key,),
            ).fetchone()
            if row is None:
                raise AggregatePrNotDesignated(
                    f"project {project_key!r} has no aggregate PR accepting "
                    "members (it is undesignated, already finalized, "
                    "settling, or closed)"
                )
            if int(row["pr_number"]) != pr_number:
                raise AggregatePrConflict(
                    f"pr_number {pr_number} does not match the designated "
                    f"aggregate PR #{row['pr_number']}"
                )
            if str(row["intent_state"]) != "none":
                if (
                    str(row["intent_candidate_sha"]) == candidate_sha
                    and str(row["intent_head_sha"]) == combined_head_sha
                ):
                    # An identical replay of the caller's own already
                    # committed intent: a no-op, never a second journal.
                    intent = _intent_row_to_model(row)
                    assert intent is not None
                    return intent
                raise AggregatePrConflict(
                    "another combined-head publication intent is already "
                    f"pending for candidate {row['intent_candidate_sha']} "
                    f"at head {row['intent_head_sha']}"
                )
            if int(row["revision"]) != expected_revision:
                raise AggregatePrRevisionStale(
                    f"expected revision {expected_revision}, current "
                    f"revision is {row['revision']}"
                )
            pull = self._live_aggregate_pull(project, row)
            prior_head = str(row["head_sha"])
            if pull.head_sha != prior_head:
                raise AggregatePrHeadDrift(
                    f"the live pull request head {pull.head_sha} is not the "
                    f"tracked prior head {prior_head}"
                )
            # Packet 3: the CUMULATIVE proof, before the binding
            # compare-and-set and long before any intent row exists, so a
            # non-cumulative head refuses with zero durable writes and
            # the Merger never reaches its push at all.
            self._prove_cumulative(
                project, prior_head=prior_head, combined_head=combined_head_sha
            )
            # The binding compare-and-set. It runs leniently over
            # ``stack_state`` (a REWRITTEN incorporation legitimately
            # names the candidate whose member row is already
            # ``'stacked'``) and is tightened to exactly ``'pending'``
            # below, once the incorporation kind is known. An ordinary or
            # founding review -- ``stack_state`` NULL -- is refused either
            # way, with zero writes, before anything else is read. When a
            # renewal is named the original has already been retired by
            # the ordinary review state machine, so only its MEMBERSHIP
            # binding is re-proven.
            review_row = (
                self._superseded_original(
                    connection,
                    project_key,
                    pr_number=pr_number,
                    candidate_sha=candidate_sha,
                )
                if renewed_review_id is not None
                else self._bound_member_review(
                    connection,
                    project_key,
                    candidate_sha=candidate_sha,
                    pr_number=pr_number,
                    designation_revision=int(row["designation_revision"]),
                    allowed_stack_states=("pending", "stacked"),
                )
            )
            kind, member_review_row = self._classify_incorporation(
                connection,
                project,
                project_key,
                row=row,
                candidate_sha=candidate_sha,
                combined_head_sha=combined_head_sha,
                renewed_review_id=renewed_review_id,
                review_row=review_row,
            )
            # The membership this publication would create must not
            # already exist. A REWRITTEN incorporation deliberately names
            # the already-stacked ORIGINAL candidate (its member row is
            # what the renewal supersedes), so the row checked is always
            # the one the member would be RECORDED under -- decided by
            # the incorporation kind above, never assumed beforehand.
            member_sha = str(member_review_row["reviewed_sha"])
            existing_member = connection.execute(
                "SELECT * FROM aggregate_stack_members WHERE "
                "project_key = ? AND pr_number = ? AND candidate_sha = ? "
                "AND state != 'superseded'",
                (project_key, pr_number, member_sha),
            ).fetchone()
            if existing_member is not None:
                if existing_member["state"] == "excluded":
                    # The row's ``stacked_head_sha`` is whatever combined
                    # head existed at exclusion time -- the rebuild that
                    # excluded it moved on without touching this column,
                    # so it now names a dead head, not the candidate's
                    # actual state. Say the state the code actually has
                    # (excluded) rather than a head nobody can reach.
                    # ``prepare`` refuses ANY non-superseded row for this
                    # sha (see ``_is_exclusion_intent``), and exclusion has
                    # no re-inclusion path for the same sha, so name the
                    # only real way back in: a corrected candidate.
                    raise AggregatePrConflict(
                        f"candidate {member_sha} was excluded from this "
                        "aggregate and cannot be re-included under the "
                        "same sha; submit a corrected candidate (a new "
                        "sha) to rejoin the stack"
                    )
                raise AggregatePrConflict(
                    f"candidate {member_sha} is already stacked at "
                    f"combined head {existing_member['stacked_head_sha']}"
                )
            if kind == "ancestor" and review_row["stack_state"] != "pending":
                raise StackMemberRejected(
                    f"review {review_row['review_id']} is already "
                    f"{review_row['stack_state']!r}; only a pending member "
                    "may be incorporated"
                )
            connection.execute(
                "UPDATE aggregate_pull_requests SET intent_state = 'pending', "
                "intent_prior_head_sha = ?, intent_head_sha = ?, "
                "intent_candidate_sha = ?, intent_review_id = ?, "
                "intent_renewed_review_id = ?, intent_created_at = ?, "
                "updated_at = ? WHERE project_key = ? AND revision = ? "
                "AND intent_state = 'none'",
                (
                    prior_head,
                    combined_head_sha,
                    candidate_sha,
                    str(review_row["review_id"]),
                    (
                        None
                        if renewed_review_id is None
                        else str(member_review_row["review_id"])
                    ),
                    stamp,
                    stamp,
                    project_key,
                    expected_revision,
                ),
            )
            stored = connection.execute(
                "SELECT * FROM aggregate_pull_requests WHERE project_key = ?",
                (project_key,),
            ).fetchone()
        intent = _intent_row_to_model(stored)
        if intent is None:
            raise AggregatePrConflict(
                "the publication intent was not recorded; another caller "
                "won the revision compare-and-set"
            )
        return intent

    def _prepare_repair(
        self,
        project: ProjectConfig,
        repair_row: Mapping[str, Any],
        *,
        candidate_sha: str,
        combined_head_sha: str,
        expected_revision: int,
        renewed_review_id: str | None,
    ) -> PublicationIntent:
        """INFRA-364: :meth:`prepare` for a ``ci_repair_custody`` target.

        The repair analogue of the aggregate ``prepare`` body above,
        mirrored statement-for-statement onto ``ci_repair_custody``: same
        replay/staleness/head-drift/cumulative/binding/classification
        proofs (:meth:`_live_aggregate_pull`, :meth:`_prove_cumulative`,
        :meth:`_bound_member_review`, :meth:`_superseded_original`,
        :meth:`_classify_incorporation` all run unchanged against the
        repair row), differing only in which table is read/written and in
        using the repair row's own ``custody_revision`` wherever the
        aggregate body uses ``designation_revision``.
        """

        project_key = str(repair_row["project_key"])
        pr_number = int(repair_row["pr_number"])
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            # INFRA-364: ``(project_key, pr_number)`` is no longer unique
            # -- see :meth:`_finalize_repair`'s identical note. The
            # ACCEPTING-state filter here resolves the one row this call
            # may act on, and its ``custody_id`` is carried into the
            # intent-set UPDATE and the post-UPDATE refetch below.
            row = connection.execute(
                "SELECT * FROM ci_repair_custody WHERE project_key = ? AND "
                "pr_number = ? AND state = 'accepting'",
                (project_key, pr_number),
            ).fetchone()
            if row is None:
                raise AggregatePrNotDesignated(
                    f"project {project_key!r} has no ci-repair custody "
                    f"#{pr_number} accepting members (it is not live, "
                    "already finalized, consumed, or abandoned)"
                )
            custody_id = str(row["custody_id"])
            if str(row["intent_state"]) != "none":
                if (
                    str(row["intent_candidate_sha"]) == candidate_sha
                    and str(row["intent_head_sha"]) == combined_head_sha
                ):
                    intent = _intent_row_to_model(row)
                    assert intent is not None
                    return intent
                raise AggregatePrConflict(
                    "another combined-head publication intent is already "
                    f"pending for candidate {row['intent_candidate_sha']} "
                    f"at head {row['intent_head_sha']}"
                )
            if int(row["revision"]) != expected_revision:
                raise AggregatePrRevisionStale(
                    f"expected revision {expected_revision}, current "
                    f"revision is {row['revision']}"
                )
            pull = self._live_aggregate_pull(project, row)
            prior_head = str(row["head_sha"])
            if pull.head_sha != prior_head:
                raise AggregatePrHeadDrift(
                    f"the live pull request head {pull.head_sha} is not the "
                    f"tracked prior head {prior_head}"
                )
            custody_revision = int(row["custody_revision"])
            self._prove_cumulative(
                project, prior_head=prior_head, combined_head=combined_head_sha
            )
            review_row = (
                self._superseded_original(
                    connection,
                    project_key,
                    pr_number=pr_number,
                    candidate_sha=candidate_sha,
                    custody_id=custody_id,
                )
                if renewed_review_id is not None
                else self._bound_member_review(
                    connection,
                    project_key,
                    candidate_sha=candidate_sha,
                    pr_number=pr_number,
                    designation_revision=custody_revision,
                    allowed_stack_states=("pending", "stacked"),
                    custody_id=custody_id,
                )
            )
            kind, member_review_row = self._classify_incorporation(
                connection,
                project,
                project_key,
                row=row,
                candidate_sha=candidate_sha,
                combined_head_sha=combined_head_sha,
                renewed_review_id=renewed_review_id,
                review_row=review_row,
                designation_revision=custody_revision,
                custody_id=custody_id,
            )
            member_sha = str(member_review_row["reviewed_sha"])
            existing_member = connection.execute(
                "SELECT * FROM aggregate_stack_members WHERE "
                "project_key = ? AND pr_number = ? AND candidate_sha = ? "
                "AND state != 'superseded'",
                (project_key, pr_number, member_sha),
            ).fetchone()
            if existing_member is not None:
                if existing_member["state"] == "excluded":
                    # Same repair-path rewrite of ``prepare``'s
                    # excluded-candidate refusal above: name the actual
                    # state (excluded, not a dead stacked head) and the
                    # only real way back in.
                    raise AggregatePrConflict(
                        f"candidate {member_sha} was excluded from this "
                        "aggregate and cannot be re-included under the "
                        "same sha; submit a corrected candidate (a new "
                        "sha) to rejoin the stack"
                    )
                raise AggregatePrConflict(
                    f"candidate {member_sha} is already stacked at "
                    f"combined head {existing_member['stacked_head_sha']}"
                )
            if kind == "ancestor" and review_row["stack_state"] != "pending":
                raise StackMemberRejected(
                    f"review {review_row['review_id']} is already "
                    f"{review_row['stack_state']!r}; only a pending member "
                    "may be incorporated"
                )
            connection.execute(
                "UPDATE ci_repair_custody SET intent_state = 'pending', "
                "intent_prior_head_sha = ?, intent_head_sha = ?, "
                "intent_candidate_sha = ?, intent_review_id = ?, "
                "intent_renewed_review_id = ?, intent_created_at = ?, "
                "updated_at = ? WHERE project_key = ? AND pr_number = ? "
                "AND custody_id = ? AND revision = ? AND intent_state = 'none'",
                (
                    prior_head,
                    combined_head_sha,
                    candidate_sha,
                    str(review_row["review_id"]),
                    (
                        None
                        if renewed_review_id is None
                        else str(member_review_row["review_id"])
                    ),
                    stamp,
                    stamp,
                    project_key,
                    pr_number,
                    custody_id,
                    expected_revision,
                ),
            )
            stored = connection.execute(
                "SELECT * FROM ci_repair_custody WHERE project_key = ? "
                "AND pr_number = ? AND custody_id = ?",
                (project_key, pr_number, custody_id),
            ).fetchone()
        intent = _intent_row_to_model(stored)
        if intent is None:
            raise AggregatePrConflict(
                "the publication intent was not recorded; another caller "
                "won the revision compare-and-set"
            )
        return intent

    def _classify_incorporation(
        self,
        connection: Any,
        project: ProjectConfig,
        project_key: str,
        *,
        row: Mapping[str, Any],
        candidate_sha: str,
        combined_head_sha: str,
        renewed_review_id: str | None,
        review_row: Any,
        designation_revision: int | None = None,
        custody_id: str | None = None,
    ) -> tuple[str, Any]:
        """``('ancestor'|'rewritten', the review the member is recorded for)``.

        A candidate proven an ancestor of the combined head incorporates
        as itself. Anything else is a conflict-resolved REWRITE of the
        reviewed behavior, and packet 3 forbids it becoming merge-eligible
        without renewed review: ``renewed_review_id`` must name an
        approved, stack-pending review bound to THIS designation whose own
        reviewed SHA is proven contained in the combined head, and whose
        issue is the original candidate's issue.

        INFRA-364: ``designation_revision`` defaults to
        ``row["designation_revision"]`` (the aggregate column) when not
        given, preserving the aggregate call sites' exact prior behavior;
        a repair-custody caller passes the repair row's own
        ``custody_revision`` explicitly.

        Sol correction 558fe7f6 packet 1: ``custody_id``, passed only by a
        repair-custody caller, is threaded to the renewed candidate's own
        ``_bound_member_review`` re-proof below, so a REWRITTEN
        incorporation's renewed review is narrowed to the exact custody
        attempt exactly as the ordinary ancestor path already is.
        """

        repo_path = project.repo_path
        try:
            contained = self._git.is_ancestor(
                repo_path, candidate_sha, combined_head_sha
            )
        except GitError as error:
            raise StackMemberRejected(
                f"could not prove the combined head against the candidate: "
                f"{error}"
            ) from error
        if contained:
            if renewed_review_id is not None:
                raise StackMemberRejected(
                    "a renewed review may only be named for a rewritten "
                    "incorporation; this candidate is an ancestor of the "
                    "combined head"
                )
            return "ancestor", review_row
        if renewed_review_id is None:
            raise StackMemberRejected(
                f"candidate {candidate_sha} is not an ancestor of combined "
                f"head {combined_head_sha}: a rewritten incorporation "
                "requires --renewed-review naming the approved review of "
                "the rewritten candidate"
            )
        renewed = connection.execute(
            "SELECT * FROM reviews WHERE review_id = ?",
            (renewed_review_id,),
        ).fetchone()
        if renewed is None:
            raise StackMemberRejected(
                f"renewed review {renewed_review_id!r} does not exist"
            )
        if str(renewed["project_key"]) != project_key:
            raise StackMemberRejected(
                f"renewed review {renewed_review_id!r} belongs to another "
                "project"
            )
        if str(renewed["issue_id"]) != str(review_row["issue_id"]):
            raise StackMemberRejected(
                f"renewed review {renewed_review_id!r} reviews issue "
                f"{renewed['issue_id']}, not {review_row['issue_id']}"
            )
        self._bound_member_review(
            connection,
            project_key,
            candidate_sha=str(renewed["reviewed_sha"]),
            pr_number=int(row["pr_number"]),
            designation_revision=(
                int(row["designation_revision"])
                if designation_revision is None
                else designation_revision
            ),
            custody_id=custody_id,
        )
        try:
            renewed_contained = self._git.is_ancestor(
                project.repo_path, str(renewed["reviewed_sha"]), combined_head_sha
            )
        except GitError as error:
            raise StackMemberRejected(
                f"could not prove the renewed candidate against the "
                f"combined head: {error}"
            ) from error
        if not renewed_contained:
            raise StackMemberRejected(
                f"the renewed candidate {renewed['reviewed_sha']} is not "
                f"contained in combined head {combined_head_sha}"
            )
        return "rewritten", renewed

    # -- incorporation -----------------------------------------------------

    def stack(
        self,
        project_key: str,
        *,
        pr_number: int,
        candidate_sha: str,
        combined_head_sha: str,
    ) -> StackMember:
        """Consume the pending intent and record the incorporation.

        Requires a PENDING publication intent for exactly this candidate
        and combined head (packet 3: the head is never published without
        one), then probes the LIVE remote pull-request head:

        - live head == the intent's head: the push landed. Record the
          member, advance ``head_sha``/``revision``, clear the intent --
          all in ONE transaction.
        - live head == the intent's PRIOR head: the push never landed.
          Fail closed, KEEP the intent (the Merger retries the push), and
          mutate nothing.
        - anything else: ``head_drift``. Refuse with no mutation at all.

        A replay after the member is already recorded is a no-op returning
        the existing member; a replay naming a DIFFERENT combined head for
        an already-stacked candidate refuses.
        """

        project = self._require_project(project_key)
        # INFRA-364: an exact ``pr_number`` match against the LIVE repair
        # custody row is conclusive -- see :meth:`_live_repair_row`.
        repair_row = self._live_repair_row(
            project_key, pr_number, states=("accepting",)
        )
        if repair_row is not None:
            return self._stack_repair(
                project,
                project_key,
                pr_number=pr_number,
                candidate_sha=candidate_sha,
                combined_head_sha=combined_head_sha,
            )
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM aggregate_pull_requests WHERE project_key = ? "
                "AND state = 'accepting'",
                (project_key,),
            ).fetchone()
            if row is None:
                raise AggregatePrNotDesignated(
                    f"project {project_key!r} has no aggregate PR accepting "
                    "members (it is undesignated, already finalized, "
                    "settling, or closed)"
                )
            if int(row["pr_number"]) != pr_number:
                raise AggregatePrConflict(
                    f"pr_number {pr_number} does not match the designated "
                    f"aggregate PR #{row['pr_number']}"
                )
            replay = self._replayed_member(
                connection,
                project_key,
                pr_number=pr_number,
                candidate_sha=candidate_sha,
                combined_head_sha=combined_head_sha,
                row=row,
            )
            if replay is not None:
                return replay
            if str(row["intent_state"]) != "pending":
                raise AggregatePrConflict(
                    "no combined-head publication intent is pending; run "
                    "aggregate-pr prepare before pushing the combined head"
                )
            if (
                str(row["intent_candidate_sha"]) != candidate_sha
                or str(row["intent_head_sha"]) != combined_head_sha
            ):
                raise AggregatePrConflict(
                    "the pending publication intent is for candidate "
                    f"{row['intent_candidate_sha']} at head "
                    f"{row['intent_head_sha']}, not {candidate_sha} at "
                    f"{combined_head_sha}"
                )
            try:
                pull = self._github.get_pull_request(project.github_repo, pr_number)
            except GitHubError as error:
                raise StackMemberRejected(
                    f"could not read the aggregate pull request: {error}"
                ) from error
            # The intent's head is tested FIRST (INFRA-445): an
            # already-contained member is recorded at the tracked head, so
            # its intent head IS its prior head, and a live head equal to
            # it has landed. For every other intent the two differ and
            # this order changes nothing.
            if pull.head_sha != combined_head_sha:
                if pull.head_sha == str(row["intent_prior_head_sha"]):
                    raise AggregatePrPushUnlanded(
                        "the combined head was never pushed: the live pull "
                        f"request head is still the prior head "
                        f"{pull.head_sha}; the publication intent is kept "
                        "for retry"
                    )
                raise AggregatePrHeadDrift(
                    f"the live pull request head {pull.head_sha} is neither "
                    f"the intended combined head {combined_head_sha} nor "
                    f"the prior head {row['intent_prior_head_sha']}"
                )
            return self._record_member_in(
                connection,
                project,
                project_key,
                row=row,
                pull=pull,
                candidate_sha=candidate_sha,
                combined_head_sha=combined_head_sha,
                stamp=stamp,
            )

    def _replayed_member(
        self,
        connection: Any,
        project_key: str,
        *,
        pr_number: int,
        candidate_sha: str,
        combined_head_sha: str,
        row: Mapping[str, Any],
    ) -> StackMember | None:
        """The already-recorded member for an exact replay, else ``None``."""

        # For a REWRITTEN incorporation the member recorded is the
        # RENEWED candidate; the original's own (now superseded) member
        # row is not what a replay would re-create, so it is never the
        # row consulted here.
        candidates = [candidate_sha]
        if row["intent_renewed_review_id"] is not None:
            renewed = connection.execute(
                "SELECT reviewed_sha FROM reviews WHERE review_id = ?",
                (str(row["intent_renewed_review_id"]),),
            ).fetchone()
            candidates = (
                [] if renewed is None else [str(renewed["reviewed_sha"])]
            )
        for sha in candidates:
            existing = connection.execute(
                "SELECT * FROM aggregate_stack_members WHERE project_key = ? "
                "AND pr_number = ? AND candidate_sha = ?",
                (project_key, pr_number, sha),
            ).fetchone()
            if existing is None:
                continue
            if str(existing["state"]) == "superseded":
                continue
            if str(existing["stacked_head_sha"]) == combined_head_sha:
                return _member_row_to_model(existing)
            raise AggregatePrConflict(
                f"candidate {sha} is already stacked at combined head "
                f"{existing['stacked_head_sha']}, not {combined_head_sha}"
            )
        return None

    def _stack_repair(
        self,
        project: ProjectConfig,
        project_key: str,
        *,
        pr_number: int,
        candidate_sha: str,
        combined_head_sha: str,
    ) -> StackMember:
        """INFRA-364: :meth:`stack` for a ``ci_repair_custody`` target.

        The repair analogue of the aggregate ``stack`` body above,
        mirrored statement-for-statement onto ``ci_repair_custody``:
        :meth:`_replayed_member` is already ``pr_number``-generic and
        runs unchanged; only the row read/written is ``ci_repair_custody``
        and :meth:`_record_member_in` is called with
        ``table=CUSTODY_REPAIR`` and the repair row's own
        ``custody_revision``.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM ci_repair_custody WHERE project_key = ? AND "
                "pr_number = ? AND state = 'accepting'",
                (project_key, pr_number),
            ).fetchone()
            if row is None:
                raise AggregatePrNotDesignated(
                    f"project {project_key!r} has no ci-repair custody "
                    f"#{pr_number} accepting members (it is not live, "
                    "already finalized, consumed, or abandoned)"
                )
            replay = self._replayed_member(
                connection,
                project_key,
                pr_number=pr_number,
                candidate_sha=candidate_sha,
                combined_head_sha=combined_head_sha,
                row=row,
            )
            if replay is not None:
                return replay
            if str(row["intent_state"]) != "pending":
                raise AggregatePrConflict(
                    "no combined-head publication intent is pending; run "
                    "aggregate-pr prepare before pushing the combined head"
                )
            if (
                str(row["intent_candidate_sha"]) != candidate_sha
                or str(row["intent_head_sha"]) != combined_head_sha
            ):
                raise AggregatePrConflict(
                    "the pending publication intent is for candidate "
                    f"{row['intent_candidate_sha']} at head "
                    f"{row['intent_head_sha']}, not {candidate_sha} at "
                    f"{combined_head_sha}"
                )
            try:
                pull = self._github.get_pull_request(project.github_repo, pr_number)
            except GitHubError as error:
                raise StackMemberRejected(
                    f"could not read the ci-repair custody pull request: "
                    f"{error}"
                ) from error
            if pull.head_sha == str(row["intent_prior_head_sha"]):
                raise AggregatePrPushUnlanded(
                    "the combined head was never pushed: the live pull "
                    f"request head is still the prior head {pull.head_sha}; "
                    "the publication intent is kept for retry"
                )
            if pull.head_sha != combined_head_sha:
                raise AggregatePrHeadDrift(
                    f"the live pull request head {pull.head_sha} is neither "
                    f"the intended combined head {combined_head_sha} nor "
                    f"the prior head {row['intent_prior_head_sha']}"
                )
            return self._record_member_in(
                connection,
                project,
                project_key,
                row=row,
                pull=pull,
                candidate_sha=candidate_sha,
                combined_head_sha=combined_head_sha,
                stamp=stamp,
                table=CUSTODY_REPAIR,
                designation_revision=int(row["custody_revision"]),
                custody_id=str(row["custody_id"]),
            )

    def _record_member_in(
        self,
        connection: Any,
        project: ProjectConfig,
        project_key: str,
        *,
        row: Mapping[str, Any],
        pull: PullRequest,
        candidate_sha: str,
        combined_head_sha: str,
        stamp: str,
        table: str = CUSTODY_AGGREGATE,
        designation_revision: int | None = None,
        custody_id: str | None = None,
    ) -> StackMember:
        """Record one incorporation and advance the head, in ONE transaction.

        INFRA-364: ``table`` (one of the two whitelisted custody tables)
        and ``designation_revision`` default to the aggregate's own
        column, preserving ``stack``'s and ``reconcile``'s exact prior
        behavior; a repair-custody caller passes ``table=CUSTODY_REPAIR``
        and the repair row's own ``custody_revision`` explicitly. Every
        other fact recorded here -- the member row itself
        (``aggregate_stack_members``), the ``reviews.stack_state`` mirror,
        and the superseded-original bookkeeping -- is already keyed by
        ``pr_number`` alone and needs no table routing at all.

        Sol correction 558fe7f6 packet 1: ``custody_id``, passed only by a
        repair-custody caller (the row's own immutable attempt identity),
        threads through to :meth:`_bound_member_review`/
        :meth:`_superseded_original`/:meth:`_classify_incorporation` so
        stacking -- exactly like preparation -- refuses a review admitted
        under an abandoned-and-replaced custody attempt rather than
        recording it against the replacement.
        """

        try:
            prove_aggregate_identity(
                project, pull, {**dict(row), "head_sha": combined_head_sha}
            )
        except AggregateIdentityUnproven as unproven:
            raise StackMemberRejected(str(unproven)) from unproven
        # Packet 3: the tracked head is NEVER advanced merely because the
        # newest candidate is contained in the proposed head. The intent
        # recorded the exact prior head it was prepared against; that
        # commit must still be an ancestor of what actually landed,
        # re-proven here (and from ``reconcile``, which shares this
        # method) before ``head_sha`` moves.
        self._prove_cumulative(
            project,
            prior_head=str(row["intent_prior_head_sha"]),
            combined_head=combined_head_sha,
        )
        pr_number = int(row["pr_number"])
        renewed_review_id = (
            None
            if row["intent_renewed_review_id"] is None
            else str(row["intent_renewed_review_id"])
        )
        review_row = (
            self._superseded_original(
                connection,
                project_key,
                pr_number=pr_number,
                candidate_sha=candidate_sha,
                custody_id=custody_id,
            )
            if renewed_review_id is not None
            else self._bound_member_review(
                connection,
                project_key,
                candidate_sha=candidate_sha,
                pr_number=pr_number,
                designation_revision=(
                    int(row["designation_revision"])
                    if designation_revision is None
                    else designation_revision
                ),
                custody_id=custody_id,
            )
        )
        kind, member_review = self._classify_incorporation(
            connection,
            project,
            project_key,
            row=row,
            candidate_sha=candidate_sha,
            combined_head_sha=combined_head_sha,
            renewed_review_id=renewed_review_id,
            review_row=review_row,
            designation_revision=designation_revision,
            custody_id=custody_id,
        )
        member_sha = str(member_review["reviewed_sha"])
        position_row = connection.execute(
            "SELECT COALESCE(MAX(position), 0) AS m FROM "
            "aggregate_stack_members WHERE project_key = ? AND pr_number = ?",
            (project_key, pr_number),
        ).fetchone()
        position = int(position_row["m"]) + 1
        connection.execute(
            # INFRA-445 slice D: ``needs_renewed_review`` is no longer
            # named here and is no longer carried on
            # :class:`StackMember`. It could only ever be ``0``: a
            # ``'rewritten'`` incorporation is classified rewritten
            # BECAUSE ``--renewed-review`` named an already approved,
            # stack-pending renewal (:meth:`_classify_incorporation`
            # re-proves it through :meth:`_bound_member_review` before
            # this INSERT runs), so the renewal has ALREADY happened by
            # the time a member row exists and there is no state in
            # which a "needs a renewed review" flag could truthfully be
            # ``1``. The column keeps its ``NOT NULL DEFAULT 0`` and is
            # left to be dropped by the table rebuild that widens the
            # ``state`` CHECK (slice A); nothing in ``src`` reads or
            # writes it any more.
            "INSERT INTO aggregate_stack_members(project_key, pr_number, "
            "candidate_sha, issue_id, review_id, stacked_head_sha, position, "
            "incorporation_kind, state, "
            "superseded_by_candidate_sha, stacked_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'stacked', NULL, ?, ?)",
            (
                project_key,
                pr_number,
                member_sha,
                str(member_review["issue_id"]),
                str(member_review["review_id"]),
                combined_head_sha,
                position,
                kind,
                stamp,
                stamp,
            ),
        )
        # INFRA-361: a CHECKED compare-and-set. This mirror
        # (``reviews.stack_state``) and the membership row inserted just
        # above are the two halves of one fact, and the merge fences read
        # the mirror; a silently unapplied update here left a member
        # RECORDED in ``aggregate_stack_members`` while its review still
        # read as an ordinary approved review of the aggregate pull
        # request, which the ordinary drive path then staled. The row was
        # proven ``'pending'`` by ``_bound_member_review`` inside this same
        # transaction, so a zero-rowcount result can only mean the two
        # have diverged: refuse the whole publication (this transaction
        # rolls back, the intent is kept, the identical retry is clean)
        # rather than record half of it.
        mirrored = connection.execute(
            "UPDATE reviews SET stack_state = 'stacked', "
            "aggregate_pr_number = ?, updated_at = ? WHERE review_id = ? "
            "AND stack_state = 'pending'",
            (pr_number, stamp, str(member_review["review_id"])),
        )
        if mirrored.rowcount != 1:
            raise StackMemberRejected(
                f"review {member_review['review_id']} was not still "
                "'pending' when its stack membership was recorded; the "
                "membership mirror and the member ledger would diverge, so "
                "nothing is written"
            )
        if kind == "rewritten":
            # Packet 3: the renewed candidate SUPERSEDES the original
            # member exactly once, in this same transaction, and the
            # original approved review is retired so it can never be
            # integrated on the strength of behavior that was rewritten.
            connection.execute(
                "UPDATE aggregate_stack_members SET state = 'superseded', "
                "superseded_by_candidate_sha = ?, updated_at = ? WHERE "
                "project_key = ? AND pr_number = ? AND candidate_sha = ? "
                "AND state = 'stacked'",
                (member_sha, stamp, project_key, pr_number, candidate_sha),
            )
            connection.execute(
                "UPDATE reviews SET stack_state = 'superseded', "
                "updated_at = ? WHERE review_id = ? AND merge_sha IS NULL",
                (stamp, str(review_row["review_id"])),
            )
            # Recording the renewed review for the same issue has already
            # retired the original through the ordinary state machine;
            # this compare-and-set covers the one case where it has not,
            # so the original approval is NEVER left integrable.
            connection.execute(
                "UPDATE reviews SET state = 'superseded', updated_at = ? "
                "WHERE review_id = ? AND state = 'approved' "
                "AND merge_sha IS NULL",
                (stamp, str(review_row["review_id"])),
            )
        # ``table`` is drawn only from the CUSTODY_AGGREGATE/CUSTODY_REPAIR
        # whitelist (never a caller-supplied string), so interpolating it
        # here stays injection-safe. A repair row is additionally
        # identified by ``pr_number`` (an aggregate row needs none: it is
        # the project's sole live designation, keyed by ``project_key``
        # alone).
        if table == CUSTODY_AGGREGATE:
            connection.execute(
                "UPDATE aggregate_pull_requests SET head_sha = ?, "
                "revision = revision + 1, intent_state = 'none', "
                "intent_prior_head_sha = NULL, intent_head_sha = NULL, "
                "intent_candidate_sha = NULL, intent_review_id = NULL, "
                "intent_renewed_review_id = NULL, intent_created_at = NULL, "
                "updated_at = ? WHERE project_key = ?",
                (combined_head_sha, stamp, project_key),
            )
        else:
            # INFRA-364: ``(project_key, pr_number)`` is no longer unique
            # for ``ci_repair_custody`` -- a terminal (consumed/abandoned)
            # row for this SAME pull request is retained as durable
            # history, and a fresh ``begin`` may have re-bound it since.
            # ``row`` is the exact live row the caller (``_stack_repair``/
            # ``_reconcile_repair``) already resolved with a live-state
            # filter, so its own ``custody_id`` is the ONLY row this
            # write may ever touch -- without it this UPDATE could
            # silently rewrite a history row instead of (or as well as)
            # the live one.
            connection.execute(
                f"UPDATE {table} SET head_sha = ?, "
                "revision = revision + 1, intent_state = 'none', "
                "intent_prior_head_sha = NULL, intent_head_sha = NULL, "
                "intent_candidate_sha = NULL, intent_review_id = NULL, "
                "intent_renewed_review_id = NULL, intent_created_at = NULL, "
                "updated_at = ? WHERE project_key = ? AND pr_number = ? "
                "AND custody_id = ?",
                (
                    combined_head_sha, stamp, project_key, pr_number,
                    str(row["custody_id"]),
                ),
            )
        member_row = connection.execute(
            "SELECT * FROM aggregate_stack_members WHERE project_key = ? "
            "AND pr_number = ? AND candidate_sha = ?",
            (project_key, pr_number, member_sha),
        ).fetchone()
        return _member_row_to_model(member_row)

    # -- exclusion (INFRA-445 slice D) --------------------------------------

    #: The receipt event ``exclude_in`` appends, under a DETERMINISTIC id
    #: (``_exclusion_event_id``), so the receipt is also the idempotency
    #: key: an identical replay finds it and does nothing, and a racing
    #: second exclusion of the same member loses on the ``events``
    #: ``event_id`` UNIQUE constraint and rolls back whole.
    EXCLUSION_EVENT = "aggregate_pr.member_excluded"

    @staticmethod
    def _exclusion_event_id(
        project_key: str, pr_number: int, designation_revision: int, sha: str
    ) -> str:
        return (
            f"event:{AggregatePrCoordinator.EXCLUSION_EVENT}:{project_key}:"
            f"{pr_number}:{designation_revision}:{sha}"
        )

    def exclusion_plan(
        self,
        project_key: str,
        *,
        pr_number: int,
        candidate_sha: str,
        expected_revision: int,
    ) -> ExclusionPlan:
        """Decide one ``aggregate-pr exclude``, read-only, or refuse.

        INFRA-445 slice D. Every refusal ``exclude`` can make about STATE
        is made here, from one pinned read snapshot, before any git work
        and before any write: :meth:`exclude_in` re-proves the decisive
        facts as compare-and-sets inside the writing transaction, so this
        is the zero-write pre-flight and that is the authority.

        Accepted inputs, and only these:

        - a recorded member (``aggregate_stack_members.state='stacked'``),
          whatever its review's state -- it is in the combined head, so it
          is rebuilt out;
        - an unrecorded member: a review bound to this pull request at
          this ``designation_revision`` with ``stack_state='pending'`` and
          no merge, in state ``approved`` (reworked back to its Builder)
          or ``superseded`` / ``corrections_required`` (the leftover
          mirror of an approval that was already retired, §3.1b) -- never
          in the combined head, so nothing is rebuilt;
        - an exclusion that is already recorded: a replay, which is a
          no-op unless its rebuild push never landed.
        """

        with self._database.read_snapshot() as snapshot:
            row = snapshot.execute(
                "SELECT * FROM aggregate_pull_requests WHERE project_key = ? "
                "AND state IN ('accepting', 'finalizing', 'settling')",
                (project_key,),
            ).fetchone()
            if row is None:
                raise AggregatePrNotDesignated(
                    f"project {project_key!r} has no live aggregate PR"
                )
            if int(row["pr_number"]) != pr_number:
                raise AggregatePrConflict(
                    f"pr_number {pr_number} does not match the designated "
                    f"aggregate PR #{row['pr_number']}"
                )
            if str(row["authority_kind"]) != AUTHORITY_INTEGRATION:
                raise AggregateExclusionRefused(
                    f"aggregate PR #{pr_number} has founder authority: its "
                    "head branch is the founding candidate's own branch, and "
                    "removing a member means rewriting that Builder's "
                    "branch, which aggregate-pr exclude never does. Rework "
                    "the member through the normal correction (submit-review "
                    "corrections_required) while it is only pending, or "
                    "retire the designation with aggregate-pr release once "
                    "no member is outstanding"
                )
            designation_revision = int(row["designation_revision"])
            receipt = snapshot.execute(
                "SELECT 1 FROM events WHERE event_id = ?",
                (
                    self._exclusion_event_id(
                        project_key, pr_number, designation_revision,
                        candidate_sha,
                    ),
                ),
            ).fetchone()
            member_row = snapshot.execute(
                "SELECT * FROM aggregate_stack_members WHERE project_key = ? "
                "AND pr_number = ? AND candidate_sha = ?",
                (project_key, pr_number, candidate_sha),
            ).fetchone()
            if member_row is not None:
                review_row = snapshot.execute(
                    "SELECT * FROM reviews WHERE review_id = ?",
                    (str(member_row["review_id"]),),
                ).fetchone()
            else:
                review_row = snapshot.execute(
                    "SELECT * FROM reviews WHERE project_key = ? AND "
                    "reviewed_sha = ? ORDER BY created_at DESC LIMIT 1",
                    (project_key, candidate_sha),
                ).fetchone()
            replay = receipt is not None
            if not replay:
                self._refuse_unexcludable(
                    snapshot,
                    row,
                    pr_number=pr_number,
                    candidate_sha=candidate_sha,
                    expected_revision=expected_revision,
                    member_row=member_row,
                    review_row=review_row,
                )
            assert review_row is not None
            remaining = tuple(
                _member_row_to_model(member)
                for member in snapshot.execute(
                    "SELECT * FROM aggregate_stack_members WHERE "
                    "project_key = ? AND pr_number = ? AND state = 'stacked' "
                    "AND candidate_sha != ? ORDER BY position",
                    (project_key, pr_number, candidate_sha),
                ).fetchall()
            )
            excluded = tuple(
                str(member["candidate_sha"])
                for member in snapshot.execute(
                    "SELECT candidate_sha FROM aggregate_stack_members WHERE "
                    "project_key = ? AND pr_number = ? AND "
                    "(state = 'excluded' OR candidate_sha = ?) "
                    "ORDER BY position",
                    (project_key, pr_number, candidate_sha),
                ).fetchall()
            )
            rebuild_owed = (
                replay
                and str(row["intent_state"]) == "pending"
                and str(row["intent_candidate_sha"]) == candidate_sha
            )
            return ExclusionPlan(
                project_key=project_key,
                pr_number=pr_number,
                designation_revision=designation_revision,
                revision=int(row["revision"]),
                tracked_head=str(row["head_sha"]),
                seed_sha=str(row["integration_seed_sha"]),
                branch=str(row["branch"]),
                candidate_sha=candidate_sha,
                review_id=str(review_row["review_id"]),
                state=str(row["state"]),
                issue_id=str(review_row["issue_id"]),
                repository=str(review_row["repository"]),
                review_branch=str(review_row["branch"]),
                review_pr_number=int(review_row["pr_number"]),
                review_state=str(review_row["state"]),
                review_stack_state=_opt(review_row, "stack_state"),
                member_state=(
                    None if member_row is None else str(member_row["state"])
                ),
                remaining=remaining,
                excluded_shas=excluded,
                replay=replay,
                rebuild_owed=rebuild_owed,
            )

    def _refuse_unexcludable(
        self,
        connection: Any,
        row: Any,
        *,
        pr_number: int,
        candidate_sha: str,
        expected_revision: int,
        member_row: Any,
        review_row: Any,
    ) -> None:
        """Every state refusal of a FIRST exclusion, zero writes."""

        if str(row["state"]) not in ("accepting", "finalizing"):
            raise AggregatePrNotDesignated(
                f"aggregate PR #{pr_number} is {row['state']!r}; a member "
                "can be excluded only while the designation is accepting "
                "or finalizing (a settling aggregate already landed)"
            )
        stacked = member_row is not None and str(member_row["state"]) == "stacked"
        if str(row["state"]) == "finalizing" and stacked:
            # Critique m3: only a ``'stacked'`` member is in the finalized
            # head, so only its exclusion reopens the designation and has
            # to wait for a land in flight.
            landing, _discardable = self._land_in_flight_in(connection, row)
            if landing is not None:
                raise AggregateExclusionRefused(landing)
        if str(row["intent_state"]) != "none":
            raise AggregatePrConflict(
                "a combined-head publication intent is still pending for "
                f"candidate {row['intent_candidate_sha']}; run aggregate-pr "
                "reconcile (or re-run the exclude that journalled it) first"
            )
        if int(row["revision"]) != expected_revision:
            raise AggregatePrRevisionStale(
                f"expected revision {expected_revision}, current revision "
                f"is {row['revision']}"
            )
        if member_row is not None:
            state = str(member_row["state"])
            if state == "integrated":
                raise AggregateExclusionRefused(
                    f"candidate {candidate_sha} already landed with aggregate "
                    f"PR #{pr_number} (member state 'integrated'); a landed "
                    "member cannot be excluded"
                )
            if state == "superseded":
                raise AggregateExclusionRefused(
                    f"candidate {candidate_sha} was superseded by "
                    f"{member_row['superseded_by_candidate_sha']} in aggregate "
                    f"PR #{pr_number}; exclude that candidate instead"
                )
        else:
            if (
                review_row is None
                or review_row["stack_state"] != "pending"
                or review_row["aggregate_pr_number"] is None
                or int(review_row["aggregate_pr_number"]) != pr_number
                or review_row["aggregate_revision"] is None
                or int(review_row["aggregate_revision"])
                != int(row["designation_revision"])
                or str(review_row["state"])
                not in ("approved", "superseded", "corrections_required")
            ):
                raise AggregateExclusionRefused(
                    f"candidate {candidate_sha} is not a member of aggregate "
                    f"PR #{pr_number} at designation revision "
                    f"{row['designation_revision']}: it has neither a "
                    "'stacked' ledger row nor a review with "
                    "stack_state='pending' bound to this designation"
                )
        if review_row["merge_sha"] is not None:
            raise AggregateExclusionRefused(
                f"review {review_row['review_id']} already merged at "
                f"{review_row['merge_sha']}; a merged review cannot be excluded"
            )

    def _land_in_flight_in(
        self, connection: Any, row: Any, pull: PullRequest | None = None
    ) -> tuple[str | None, MergeEffect | None]:
        """Why a finalized integration designation may NOT be reopened,
        and the provably unsent land effect a reopen deletes.

        ``aggregate-pr land`` journals its GitHub merge under
        ``merge:aggregate:<project>:<pr>:<designation_revision>``
        (``reviews.aggregate_land_effect_id``, spelled here because this
        module cannot import ``reviews``). Returns ``(refusal, None)``,
        ``(None, discardable)`` or ``(None, None)``:

        - a ``'merging'`` gate intent at this designation revision refuses
          (critique M1): ``land`` consumed it and may be inside its GitHub
          call, before the effect row exists. ``land`` supersedes its own
          intent on a definitive no-merge, and a crashed ``land`` re-run
          re-consumes the same intent and either merges or supersedes it,
          so ``aggregate-pr land`` is the clearing command;
        - a ``'completed'`` or ``'attempted'`` effect refuses: the merge
          landed or may have crossed the boundary, and ``land`` converges
          both (critique B2) -- except an expired ``'attempted'`` row whose
          pull request is closed unmerged (``pull``), which GitHub can
          never merge: INFRA-403's discard rule;
        - a ``'pending'`` row under a live claim refuses (a ``land`` is
          between its claim and ``mark_attempted``);
        - a released or expired ``'pending'`` row is PROVABLY unsent,
          because ``mark_attempted`` precedes the PUT (critique B1, a
          GitHub 405/409 at ``land``). It is returned for the caller to
          delete in its transaction with INFRA-403's
          ``MergeEffectJournal.discard_unlanded_in``, which frees the
          effect id and the canonical-candidate owner, so the next
          ``land`` at the rebuilt head does not collide with it.
        """

        effect_id = (
            f"merge:aggregate:{row['project_key']}:{row['pr_number']}:"
            f"{row['designation_revision']}"
        )
        merging = connection.execute(
            "SELECT intent_id FROM aggregate_merge_intents WHERE "
            "project_key = ? AND pr_number = ? AND designation_revision = ? "
            "AND state = 'merging' LIMIT 1",
            (
                str(row["project_key"]),
                int(row["pr_number"]),
                int(row["designation_revision"]),
            ),
        ).fetchone()
        if merging is not None:
            return (
                f"aggregate pull request #{row['pr_number']} has a land in "
                f"flight (merge intent {merging['intent_id']} is 'merging'); "
                "it is never reopened under a land. Run aggregate-pr land: it "
                "either merges or records that nothing merged, and then this "
                "command works"
            ), None
        found = connection.execute(
            "SELECT effect_id, state, request_json, response_json, "
            "claim_token, claim_expires_at FROM github_merge_effects "
            "WHERE effect_id = ?",
            (effect_id,),
        ).fetchone()
        if found is None:
            return None, None
        effect = MergeEffect(
            effect_id=str(found["effect_id"]),
            state=str(found["state"]),
            request=json.loads(str(found["request_json"])),
            response=(
                None
                if found["response_json"] is None
                else json.loads(str(found["response_json"]))
            ),
            claim_token=_opt(found, "claim_token"),
            claim_expires_at=_opt(found, "claim_expires_at"),
        )
        live = (
            effect.claim_token is not None
            and effect.claim_expires_at is not None
            and datetime.fromisoformat(effect.claim_expires_at) > self._now()
        )
        closed = pull is not None and pull.state != "open" and not pull.merged
        if effect.state == "pending" and not live:
            return None, effect
        if effect.state == "attempted" and not live and closed:
            return None, effect
        return (
            f"aggregate pull request #{row['pr_number']} has a journalled "
            f"land effect {effect_id} ({effect.state!r}"
            f"{', claimed' if live else ''}); a finalized designation whose "
            "merge may have crossed the GitHub boundary is never reopened. "
            "Run aggregate-pr land: it completes the effect from a merged "
            "pull request, or re-sends the same exact-head merge once its "
            "lease expires"
        ), None

    def _reopen_integration_in(
        self,
        connection: Any,
        project: ProjectConfig,
        row: Any,
        *,
        by: str,
        stamp: str,
    ) -> None:
        """``'finalizing' -> 'accepting'`` for an integration designation.

        INFRA-445 slice D, diagnosis section 9.1 item 8: the integration
        branch of ``redesignate_founder``'s existing recovery. The founder
        clauses do not apply (there is no founder), the member ledger is
        kept untouched, and the head does not move -- only the
        finalization is withdrawn. Refuses, raising inside the caller's
        transaction so nothing is written, when a land is in flight or may
        have crossed the boundary (:meth:`_land_in_flight_in`), an intent
        is pending, or the live pull request is merged, or open at any
        head but the tracked head on the tracked branch. A pull request
        closed unmerged is accepted (critique M2): it cannot merge, so
        reopening it is safe, and it lets ``exclude`` of every member
        followed by ``release`` retire the designation. A provably unsent
        land effect is deleted in the same transaction.

        Review correction (following c4adadb4): a persistent
        ``GitHubRepositoryMismatch`` is treated the same way -- the
        member ledger cannot merge under a pull request it does not
        even resolve to, so the reopen proceeds with no live pull-request
        information rather than refusing forever on a mismatch that
        never clears on retry.
        """

        pr_number = int(row["pr_number"])
        outstanding = self._pending_publication_intent(
            connection, str(row["project_key"])
        )
        if outstanding is not None:
            raise AggregatePrConflict(
                f"aggregate pull request #{pr_number} cannot be reopened: "
                f"{outstanding}"
            )
        try:
            pull = self._github.get_pull_request(project.github_repo, pr_number)
        except GitHubRepositoryMismatch:
            # Review correction (following c4adadb4): the stored
            # pr_number persistently resolves to a pull request in
            # another repository, so nothing about retrying this read
            # will ever change -- and ``land``'s own named recovery
            # (exclude every stacked member, then release, then open)
            # routes through exactly this reopen. Proceed with no live
            # pull-request information rather than refusing forever.
            # ``_land_in_flight_in`` already treats a missing ``pull``
            # as "not provably closed" -- the same conservative default
            # an unreadable pull request needs here: an unlanded land
            # effect still refuses below, but nothing about the pull
            # request's own state (merged, head) can be asserted, since
            # it cannot be read, so those checks are skipped rather than
            # guessed at.
            pull = None
        except GitHubError as error:
            raise AggregatePrConflict(
                f"could not read pull request #{pr_number}: {error}"
            ) from error
        landing, discardable = self._land_in_flight_in(connection, row, pull)
        if landing is not None:
            raise AggregatePrConflict(landing)
        if pull is not None and pull.merged:
            raise AggregatePrConflict(
                f"pull request #{pr_number} is merged; a merged integration "
                "pull request is never reopened. Run aggregate-pr land to "
                "record the landing"
            )
        if pull is not None and pull.state == "open" and (
            pull.head_ref != str(row["branch"])
            or pull.head_sha != str(row["head_sha"])
        ):
            raise AggregatePrHeadDrift(
                f"pull request #{pr_number} is at {pull.head_ref}@"
                f"{pull.head_sha}, not the tracked {row['branch']}@"
                f"{row['head_sha']}; run aggregate-pr reconcile first"
            )
        if discardable is not None and not MergeEffectJournal(
            self._database
        ).discard_unlanded_in(connection, discardable):
            raise AggregatePrRevisionStale(
                f"land effect {discardable.effect_id} changed while the "
                "reopen was deciding; nothing was written. Run the command "
                "again"
            )
        cursor = connection.execute(
            "UPDATE aggregate_pull_requests SET state = 'accepting', "
            "finalized_head_sha = NULL, revision = revision + 1, "
            "updated_at = ? WHERE project_key = ? AND pr_number = ? AND "
            "revision = ? AND state = 'finalizing' AND authority_kind = ?",
            (
                stamp,
                str(row["project_key"]),
                pr_number,
                int(row["revision"]),
                AUTHORITY_INTEGRATION,
            ),
        )
        if cursor.rowcount != 1:
            raise AggregatePrRevisionStale(
                "the reopen compare-and-set was lost to a concurrent caller"
            )
        EventStore(self._database).append(
            connection,
            EventInput(
                event_type="aggregate_pr.reopened",
                aggregate_type="aggregate_pull_request",
                aggregate_id=f"aggregate:{row['project_key']}:{pr_number}",
                actor=by,
                payload={
                    "project_key": str(row["project_key"]),
                    "pr_number": pr_number,
                    "prior_state": "finalizing",
                    "prior_finalized_head_sha": _opt(row, "finalized_head_sha"),
                    "head_sha": str(row["head_sha"]),
                    "expected_revision": int(row["revision"]),
                    "designation_revision": int(row["designation_revision"]),
                    # Review correction (following c4adadb4): ``pull`` is
                    # ``None`` when the read raised a persistent
                    # ``GitHubRepositoryMismatch`` above -- this existing
                    # event field records why, rather than a new one.
                    "pull_state": (
                        pull.state if pull is not None else "foreign_repository"
                    ),
                    "discarded_land_effect": (
                        None
                        if discardable is None
                        else {
                            "effect_id": discardable.effect_id,
                            "state": discardable.state,
                            "head_sha": discardable.request.get("sha"),
                        }
                    ),
                },
            ),
        )

    def integration_pull_closed(self, project_key: str, pr_number: int) -> bool:
        """Whether the integration pull request is closed and unmerged.

        Read by ``aggregate-pr exclude`` before it rebuilds anything
        (critique M2): a closed pull request can never merge, so a member
        leaves its ledger with no rebuild and no push. A merged one is
        refused -- ``aggregate-pr land`` records its landing.

        Review correction (following c4adadb4): ``GitHubRepositoryMismatch``
        is NOT a transient read failure like the generic ``GitHubError``
        branch below -- the stored ``pr_number`` persistently resolves to a
        pull request whose base repository is not this project's. Treating
        it as ``"Run the command again"`` made ``aggregate-pr exclude``
        refuse forever, which made ``land``'s own named recovery
        (exclude every stacked member, then release, then open) a closed
        loop for exactly the condition it exists to recover from. This PR
        can never be acted on in this repository, so it is treated exactly
        like a closed one: the member leaves the ledger with no rebuild and
        no push, never touching the foreign PR.
        """

        project = self._require_project(project_key)
        try:
            pull = self._github.get_pull_request(project.github_repo, pr_number)
        except GitHubRepositoryMismatch:
            return True
        except GitHubError as error:
            raise AggregatePrConflict(
                f"could not read pull request #{pr_number}: {error}; nothing "
                "was written. Run the command again"
            ) from error
        if pull.merged:
            raise AggregatePrConflict(
                f"pull request #{pr_number} is merged; nothing is excluded "
                "from a landed integration pull request. Run aggregate-pr "
                "land to record the landing"
            )
        return pull.state != "open"

    def _redesignate_integration_in(
        self,
        connection: Any,
        project: ProjectConfig,
        row: Any,
        *,
        candidate_sha: str,
        expected_revision: int,
        by: str,
        stamp: str,
    ) -> AggregatePullRequest:
        """``aggregate-pr redesignate`` for an integration designation.

        ``--candidate`` must be the tracked head: redesignation never
        moves the Reviewer-owned branch (``integrate`` and ``exclude``
        do). An ``'accepting'`` row at that head is an identical replay.
        """

        pr_number = int(row["pr_number"])
        state = str(row["state"])
        if candidate_sha != str(row["head_sha"]):
            raise AggregatePrHeadDrift(
                f"integration aggregate #{pr_number} tracks head "
                f"{row['head_sha']}; redesignate only returns a finalized "
                "integration designation to accepting at that exact head "
                "(it never moves the branch: use aggregate-pr integrate or "
                "aggregate-pr exclude)"
            )
        if state == "accepting":
            return _aggregate_row_to_model(row)
        if state != "finalizing":
            raise AggregateReconciliationHold(
                f"aggregate pull request #{pr_number} is {state!r}: the "
                "landing already happened; converge it with "
                f"{self.SETTLING_HOLD_OPERATOR_PATH}"
            )
        if int(row["revision"]) != expected_revision:
            raise AggregatePrRevisionStale(
                f"expected revision {expected_revision}, current revision "
                f"is {row['revision']}"
            )
        self._reopen_integration_in(connection, project, row, by=by, stamp=stamp)
        stored = connection.execute(
            "SELECT * FROM aggregate_pull_requests WHERE project_key = ?",
            (str(row["project_key"]),),
        ).fetchone()
        return _aggregate_row_to_model(stored)

    def exclude_in(
        self,
        connection: Any,
        plan: ExclusionPlan,
        *,
        rebuilt_head_sha: str | None,
        reason: str,
        by: str,
    ) -> None:
        """Record one FIRST exclusion on the caller's open transaction.

        INFRA-445 slice D. Composed by ``aggregate-pr exclude`` with
        ``ReviewService.rework_approved_unmerged_in`` on ONE connection,
        so the ledger, the mirror, the receipt, the journalled rebuild and
        the Builder's correction commit together or not at all. Each
        statement is a compare-and-set against the plan the pre-flight
        read; any mismatch raises and rolls the whole transaction back:

        1. the designation is still exactly the plan's (``accepting``,
           same ``designation_revision``, ``revision`` and tracked head,
           no pending intent);
        2. a recorded member moves ``'stacked' -> 'excluded'``;
        3. ``reviews.stack_state`` is cleared to NULL from exactly the
           value read (the mirror and the ledger are one fact, §3.1d);
        4. when the member was in the combined head, the rebuild is
           JOURNALLED as the designation's publication intent (prior head
           = the tracked head, head = the rebuilt head) BEFORE any push,
           exactly as ``prepare`` journals an incorporation, so every
           crash window is resolved by :meth:`reconcile`;
        5. the receipt event, under its deterministic id.

        ``revision`` does NOT move here; it advances once, when the
        rebuilt head is recorded (:meth:`_reconcile_exclusion_in`). An
        exclusion that rebuilds nothing leaves the designation row
        untouched.
        """

        stamp = self._now().isoformat()
        row = connection.execute(
            "SELECT * FROM aggregate_pull_requests WHERE project_key = ? "
            "AND state = ? AND pr_number = ? AND "
            "designation_revision = ? AND revision = ? AND head_sha = ? "
            "AND intent_state = 'none' AND authority_kind = ?",
            (
                plan.project_key,
                plan.state,
                plan.pr_number,
                plan.designation_revision,
                plan.revision,
                plan.tracked_head,
                AUTHORITY_INTEGRATION,
            ),
        ).fetchone()
        if row is None:
            raise AggregatePrRevisionStale(
                f"aggregate PR #{plan.pr_number} changed since the exclusion "
                "was planned; nothing was written. Re-read its revision and "
                "run aggregate-pr exclude again"
            )
        revision = plan.revision
        if plan.reopens:
            # Diagnosis section 9.1 item 8, in THIS transaction: the
            # finalized designation returns to ``'accepting'`` through
            # the same recovery ``aggregate-pr redesignate`` performs, so
            # a refusal anywhere below rolls the reversal back with it.
            self._reopen_integration_in(
                connection,
                self._require_project(plan.project_key),
                row,
                by=by,
                stamp=stamp,
            )
            revision += 1
        if plan.member_state == "stacked":
            moved = connection.execute(
                "UPDATE aggregate_stack_members SET state = 'excluded', "
                "updated_at = ? WHERE project_key = ? AND pr_number = ? AND "
                "candidate_sha = ? AND state = 'stacked'",
                (stamp, plan.project_key, plan.pr_number, plan.candidate_sha),
            )
            if moved.rowcount != 1:
                raise AggregatePrRevisionStale(
                    f"member {plan.candidate_sha} is no longer 'stacked'; "
                    "nothing was written"
                )
        cleared = connection.execute(
            "UPDATE reviews SET stack_state = NULL, updated_at = ? "
            "WHERE review_id = ? AND stack_state IS ? AND merge_sha IS NULL",
            (stamp, plan.review_id, plan.review_stack_state),
        )
        if cleared.rowcount != 1:
            raise AggregatePrRevisionStale(
                f"review {plan.review_id}'s stack_state is no longer "
                f"{plan.review_stack_state!r}; nothing was written"
            )
        if rebuilt_head_sha is not None:
            # INFRA-484: a CHECKED compare-and-set, like every sibling
            # write above. A silent miss would leave the member excluded
            # with no journalled rebuild fencing ``prepare``/``finalize``;
            # refusing rolls the whole transaction back instead.
            journalled = connection.execute(
                "UPDATE aggregate_pull_requests SET intent_state = 'pending', "
                "intent_prior_head_sha = ?, intent_head_sha = ?, "
                "intent_candidate_sha = ?, intent_review_id = ?, "
                "intent_renewed_review_id = NULL, intent_created_at = ?, "
                "updated_at = ? WHERE project_key = ? AND revision = ? "
                "AND intent_state = 'none'",
                (
                    plan.tracked_head,
                    rebuilt_head_sha,
                    plan.candidate_sha,
                    plan.review_id,
                    stamp,
                    stamp,
                    plan.project_key,
                    revision,
                ),
            )
            if journalled.rowcount != 1:
                raise AggregatePrRevisionStale(
                    f"aggregate PR #{plan.pr_number} changed before the "
                    f"exclusion rebuild {rebuilt_head_sha} could be "
                    "journalled; nothing was written. Re-read its revision "
                    "and run aggregate-pr exclude again"
                )
        EventStore(self._database).append(
            connection,
            EventInput(
                event_type=self.EXCLUSION_EVENT,
                aggregate_type="aggregate_pull_request",
                aggregate_id=f"aggregate:{plan.project_key}:{plan.pr_number}",
                actor=by,
                event_id=self._exclusion_event_id(
                    plan.project_key,
                    plan.pr_number,
                    plan.designation_revision,
                    plan.candidate_sha,
                ),
                payload={
                    "project_key": plan.project_key,
                    "pr_number": plan.pr_number,
                    "designation_revision": plan.designation_revision,
                    "candidate_sha": plan.candidate_sha,
                    "review_id": plan.review_id,
                    "issue_id": plan.issue_id,
                    "review_state": plan.review_state,
                    "prior_stack_state": plan.review_stack_state,
                    "prior_member_state": plan.member_state,
                    "prior_designation_state": plan.state,
                    "reworked": plan.needs_rework,
                    "prior_head_sha": plan.tracked_head,
                    "rebuilt_head_sha": rebuilt_head_sha,
                    "remaining_member_shas": [
                        member.candidate_sha for member in plan.remaining
                    ],
                    "reason": reason,
                },
            ),
        )

    def rejournal_exclusion_in(
        self, connection: Any, plan: ExclusionPlan, *, rebuilt_head_sha: str
    ) -> None:
        """Re-point an unpushed exclusion rebuild at a freshly built head.

        The one write of a REPLAY: the exclusion is recorded, its intent
        is pending and the remote is still the prior head (the push never
        landed), so the retry rebuilds the same content and journals that
        commit in place of the one that was never published. A
        compare-and-set on the exact pending intent; the ledger, mirror
        and receipt are not touched again.
        """

        cursor = connection.execute(
            "UPDATE aggregate_pull_requests SET intent_head_sha = ?, "
            "updated_at = ? WHERE project_key = ? AND pr_number = ? AND "
            "intent_state = 'pending' AND intent_candidate_sha = ? AND "
            "intent_prior_head_sha = ? AND head_sha = ?",
            (
                rebuilt_head_sha,
                self._now().isoformat(),
                plan.project_key,
                plan.pr_number,
                plan.candidate_sha,
                plan.tracked_head,
                plan.tracked_head,
            ),
        )
        if cursor.rowcount != 1:
            raise AggregatePrRevisionStale(
                f"the pending exclusion rebuild for {plan.candidate_sha} "
                "changed since it was planned; run aggregate-pr exclude again"
            )

    @staticmethod
    def _is_exclusion_intent(
        connection: Any, project_key: str, pr_number: int, row: Any
    ) -> bool:
        """A pending intent journalled by ``exclude_in``, not ``prepare``.

        Conclusive by construction: ``prepare`` refuses any candidate that
        already has a non-superseded ledger row, so an ordinary intent's
        candidate can never be an ``'excluded'`` member.
        """

        return (
            connection.execute(
                "SELECT 1 FROM aggregate_stack_members WHERE project_key = ? "
                "AND pr_number = ? AND candidate_sha = ? AND state = 'excluded'",
                (project_key, pr_number, str(row["intent_candidate_sha"])),
            ).fetchone()
            is not None
        )

    def _prove_remaining_ledger(
        self,
        connection: Any,
        project: ProjectConfig,
        *,
        project_key: str,
        pr_number: int,
        seed_sha: str,
        combined_head: str,
    ) -> None:
        """The cumulative rule for an INTEGRATION-authority rebuild.

        :meth:`_prove_cumulative` requires the prior head to survive,
        which is exactly what an exclusion must NOT do. On a branch the
        Reviewer owns, what has to survive is the LEDGER: the seed and
        every ``'stacked'`` member must be ancestors of the rebuilt head,
        and no ``'excluded'`` member may be. Real git, read-only; an
        unanswerable proof is never a proven one.
        """

        stacked = [
            str(member["candidate_sha"])
            for member in connection.execute(
                "SELECT candidate_sha FROM aggregate_stack_members WHERE "
                "project_key = ? AND pr_number = ? AND state = 'stacked' "
                "ORDER BY position",
                (project_key, pr_number),
            ).fetchall()
        ]
        excluded = [
            str(member["candidate_sha"])
            for member in connection.execute(
                "SELECT candidate_sha FROM aggregate_stack_members WHERE "
                "project_key = ? AND pr_number = ? AND state = 'excluded'",
                (project_key, pr_number),
            ).fetchall()
        ]
        try:
            for sha in (seed_sha, *stacked):
                if not self._git.is_ancestor(project.repo_path, sha, combined_head):
                    raise AggregatePrNotCumulative(
                        f"the rebuilt head {combined_head} drops {sha}, which "
                        "the remaining member ledger requires"
                    )
            for sha in excluded:
                if self._git.is_ancestor(project.repo_path, sha, combined_head):
                    raise AggregatePrNotCumulative(
                        f"the rebuilt head {combined_head} still contains the "
                        f"excluded member {sha}"
                    )
        except GitError as error:
            raise AggregatePrNotCumulative(
                f"could not prove the rebuilt head {combined_head} against the "
                f"remaining member ledger: {error}"
            ) from error

    def _reconcile_exclusion_in(
        self,
        connection: Any,
        project: ProjectConfig,
        project_key: str,
        *,
        row: Any,
        pull: PullRequest,
        stamp: str,
    ) -> ReconcileReport:
        """Resolve a pending EXCLUSION rebuild from the live head.

        The same three-way probe as an incorporation, with one deliberate
        difference: an unpushed rebuild is NOT cleared. Clearing it would
        leave a tracked head that still contains an excluded member with
        nothing to say so, and ``finalize`` could then authorize it. Kept
        pending, it fences ``prepare``, ``finalize`` and ``release``
        (:meth:`_pending_publication_intent`) until ``aggregate-pr
        exclude`` is re-run and publishes the rebuild.
        """

        pr_number = int(row["pr_number"])
        intent_head = str(row["intent_head_sha"])
        prior_head = str(row["intent_prior_head_sha"])
        excluded = str(row["intent_candidate_sha"])
        if pull.head_sha == intent_head:
            self._prove_remaining_ledger(
                connection,
                project,
                project_key=project_key,
                pr_number=pr_number,
                seed_sha=str(row["integration_seed_sha"]),
                combined_head=intent_head,
            )
            # INFRA-484: a CHECKED compare-and-set on the exact pending
            # intent; a miss refuses (the transaction rolls back and the
            # intent stays pending) rather than report a completion that
            # never recorded the rebuilt head.
            recorded = connection.execute(
                "UPDATE aggregate_pull_requests SET head_sha = ?, "
                "revision = revision + 1, intent_state = 'none', "
                "intent_prior_head_sha = NULL, intent_head_sha = NULL, "
                "intent_candidate_sha = NULL, intent_review_id = NULL, "
                "intent_renewed_review_id = NULL, intent_created_at = NULL, "
                "updated_at = ? WHERE project_key = ? AND "
                "intent_state = 'pending' AND intent_head_sha = ?",
                (intent_head, stamp, project_key, intent_head),
            )
            if recorded.rowcount != 1:
                raise AggregatePrRevisionStale(
                    f"the pending exclusion rebuild {intent_head} of aggregate "
                    f"PR #{pr_number} changed before it could be recorded; "
                    "nothing was written. Run aggregate-pr reconcile again"
                )
            return ReconcileReport(
                project_key, pr_number, "exclusion_completed",
                f"the combined head rebuilt without excluded member "
                f"{excluded} was published at {intent_head} and recorded",
            )
        if pull.head_sha == prior_head:
            return ReconcileReport(
                project_key, pr_number, "exclusion_unpushed",
                f"member {excluded} is excluded but the combined head rebuilt "
                "without it was never pushed; run aggregate-pr exclude "
                f"--project {project_key} --pr {pr_number} --candidate "
                f"{excluded} again to publish it",
            )
        return ReconcileReport(
            project_key, pr_number, "head_drift",
            f"the live pull request head {pull.head_sha} is neither the "
            f"rebuilt head {intent_head} nor the prior head {prior_head}; the "
            "exclusion rebuild is left pending. Run aggregate-pr exclude "
            f"--project {project_key} --pr {pr_number} --candidate {excluded} "
            "again: the pending exclusion fences every other writer of this "
            "Reviewer-owned branch, so the replay rebuilds from the ledger and "
            "publishes over the live head under a lease on it",
        )

    # -- recovery ----------------------------------------------------------

    def reconcile(
        self, project_key: str, *, pr_number: int | None = None
    ) -> ReconcileReport:
        """Resolve every publication crash window from live + local state.

        Idempotent, and safe to run on any cadence (it also rides the
        production recovery cadence through
        ``ReviewService.reconcile_stacked_candidates``). With a PENDING
        intent it probes the live remote head:

        - remote == the intent's prior head: the push never landed. Clear
          the intent; the aggregate head and revision are untouched.
        - remote == the intent's head: the push landed but the process
          died before ``stack`` recorded it. Complete exactly what
          ``stack`` would have.
        - anything else: SUPERSEDE the intent (INFRA-445). The push the
          intent journals is leased against the prior head, so once the
          live head is neither, that push can no longer land -- the same
          fact as the never-pushed case. Clear it exactly as that case
          does, leave the tracked head and revision untouched, and name
          the command that clears what remains: ``aggregate-pr
          redesignate`` for a deliberately moved branch. Leaving it
          pending was a fail-closed state no command could clear
          (``prepare``/``redesignate``/``integrate`` all refuse a pending
          intent).

        INFRA-364: ``pr_number`` defaults to ``None``, which preserves the
        exact prior behavior -- resolve whichever live aggregate row
        exists for the project. Passed explicitly and matching the LIVE
        ``ci_repair_custody`` row instead, this dispatches to
        :meth:`_reconcile_repair`, which runs the SAME three-way probe
        (never pushed / pushed and lost / drifted) against that row.
        """

        project = self._require_project(project_key)
        if pr_number is not None:
            repair_row = self._live_repair_row(project_key, pr_number)
            if repair_row is not None:
                return self._reconcile_repair(project, project_key, pr_number=pr_number)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM aggregate_pull_requests WHERE project_key = ? "
                "AND state IN ('accepting', 'finalizing', 'settling')",
                (project_key,),
            ).fetchone()
            if row is None:
                return ReconcileReport(project_key, None, "no_aggregate", "")
            pr_number = int(row["pr_number"])
            if str(row["intent_state"]) == "none":
                return ReconcileReport(
                    project_key, pr_number, "no_intent",
                    "no combined-head publication intent is pending",
                )
            try:
                pull = self._github.get_pull_request(project.github_repo, pr_number)
            except GitHubError as error:
                return ReconcileReport(
                    project_key, pr_number, "unavailable",
                    f"could not read the aggregate pull request: {error}",
                )
            # INFRA-445 slice D: an exclusion rebuild resolves by its own
            # rule (never cleared while unpushed, never recorded as a
            # member) -- see ``_reconcile_exclusion_in``.
            if self._is_exclusion_intent(connection, project_key, pr_number, row):
                return self._reconcile_exclusion_in(
                    connection, project, project_key, row=row, pull=pull,
                    stamp=stamp,
                )
            intent_head = str(row["intent_head_sha"])
            unlanded = self._resolve_unlanded_intent_in(
                connection,
                table=CUSTODY_AGGREGATE,
                key_sql="project_key = ?",
                key_params=(project_key,),
                row=row,
                live_head=pull.head_sha,
                pr_number=pr_number,
                stamp=stamp,
                # INFRA-445 slice D: chosen by AUTHORITY. ``redesignate``
                # re-agrees the tracked head with a Builder's branch, but
                # refuses any candidate that is not already the tracked
                # head on a Reviewer-OWNED one, so naming it there would
                # name a command that cannot clear what is left.
                authority_kind=str(row["authority_kind"]),
            )
            if unlanded is not None:
                return unlanded
            member = self._record_member_in(
                connection,
                project,
                project_key,
                row=row,
                pull=pull,
                candidate_sha=str(row["intent_candidate_sha"]),
                combined_head_sha=intent_head,
                stamp=stamp,
            )
            return ReconcileReport(
                project_key, pr_number, "intent_completed",
                f"the pushed combined head {intent_head} was recorded as "
                f"stack member {member.candidate_sha}",
                member=member,
            )

    def _resolve_unlanded_intent_in(
        self,
        connection: Any,
        *,
        table: str,
        key_sql: str,
        key_params: tuple[Any, ...],
        row: Any,
        live_head: str,
        pr_number: int,
        stamp: str,
        authority_kind: str,
    ) -> ReconcileReport | None:
        """The one rule for a pending intent whose push has not landed.

        ``None`` when the live head IS the intended head (the caller
        completes the member). Otherwise the intent is cleared -- the push
        it journals is leased against the prior head, so once the live
        head is not the intended head it either never landed or can no
        longer land -- and the report says which: ``intent_cleared`` (live
        == prior) or ``intent_superseded`` (INFRA-445), naming the command
        that clears what remains (:func:`moved_branch_next_step`). The
        tracked head and revision are never touched.

        Shared by :meth:`reconcile` and :meth:`_reconcile_repair`
        (INFRA-480), so the aggregate and the CI-repair custody twin can
        never again disagree about a drifted intent. ``table`` and
        ``key_sql`` are module constants, never caller input.
        """

        intent_head = str(row["intent_head_sha"])
        prior_head = str(row["intent_prior_head_sha"])
        if live_head == intent_head:
            return None
        connection.execute(
            f"UPDATE {table} SET intent_state = 'none', "
            "intent_prior_head_sha = NULL, intent_head_sha = NULL, "
            "intent_candidate_sha = NULL, intent_review_id = NULL, "
            "intent_renewed_review_id = NULL, "
            "intent_created_at = NULL, updated_at = ? "
            f"WHERE {key_sql} AND intent_state = 'pending'",
            (stamp, *key_params),
        )
        project_key = str(row["project_key"])
        if live_head == prior_head:
            return ReconcileReport(
                project_key, pr_number, "intent_cleared",
                "the combined head was never pushed; the intent is "
                "cleared and the tracked head is unchanged",
            )
        return ReconcileReport(
            project_key, pr_number, "intent_superseded",
            f"the live pull request head {live_head} is neither "
            f"the intended combined head {intent_head} nor the prior "
            f"head {prior_head}; the push leased against the prior "
            "head can no longer land, so the intent is superseded "
            "and the tracked head is unchanged. "
            + moved_branch_next_step(
                authority_kind,
                branch=str(row["branch"]),
                head_sha=str(row["head_sha"]),
                pr_number=pr_number,
            ),
        )

    def _reconcile_repair(
        self, project: ProjectConfig, project_key: str, *, pr_number: int
    ) -> ReconcileReport:
        """INFRA-364: :meth:`reconcile` for a ``ci_repair_custody`` target.

        Mirrors the aggregate body above statement-for-statement, on
        ``ci_repair_custody`` instead. ``ReconcileReport`` needs no new
        field -- it is already ``pr_number``-generic.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM ci_repair_custody WHERE project_key = ? AND "
                "pr_number = ? AND state IN ("
                + ", ".join("?" for _ in REPAIR_OPEN_STATES)
                + ")",
                (project_key, pr_number, *REPAIR_OPEN_STATES),
            ).fetchone()
            if row is None:
                return ReconcileReport(project_key, None, "no_aggregate", "")
            if str(row["intent_state"]) == "none":
                return ReconcileReport(
                    project_key, pr_number, "no_intent",
                    "no combined-head publication intent is pending",
                )
            try:
                pull = self._github.get_pull_request(project.github_repo, pr_number)
            except GitHubError as error:
                return ReconcileReport(
                    project_key, pr_number, "unavailable",
                    f"could not read the ci-repair custody pull request: "
                    f"{error}",
                )
            intent_head = str(row["intent_head_sha"])
            # INFRA-364: ``(project_key, pr_number)`` is no longer unique
            # for ``ci_repair_custody`` -- a terminal (consumed/abandoned)
            # row for this SAME pull request is retained as durable
            # history, and a fresh ``begin`` may have re-bound it since.
            # Binding the resolved live row's own ``custody_id`` makes the
            # clear exact rather than relying on the invariant that a
            # terminal row's own intent_state is always ``'none'``.
            # INFRA-480: the SAME rule as the aggregate path, so a drifted
            # repair intent is superseded rather than left pending --
            # ``CiRepairCustody.abandon`` refuses while one is live, and
            # nothing else could clear it.
            unlanded = self._resolve_unlanded_intent_in(
                connection,
                table=CUSTODY_REPAIR,
                key_sql="project_key = ? AND pr_number = ? AND custody_id = ?",
                key_params=(project_key, pr_number, str(row["custody_id"])),
                row=row,
                live_head=pull.head_sha,
                pr_number=pr_number,
                stamp=stamp,
                authority_kind=CUSTODY_REPAIR,
            )
            if unlanded is not None:
                return unlanded
            member = self._record_member_in(
                connection,
                project,
                project_key,
                row=row,
                pull=pull,
                candidate_sha=str(row["intent_candidate_sha"]),
                combined_head_sha=intent_head,
                stamp=stamp,
                table=CUSTODY_REPAIR,
                designation_revision=int(row["custody_revision"]),
                custody_id=str(row["custody_id"]),
            )
            return ReconcileReport(
                project_key, pr_number, "intent_completed",
                f"the pushed combined head {intent_head} was recorded as "
                f"stack member {member.candidate_sha}",
                member=member,
            )


# --- INFRA-361 (Sol correction 0d222b2c packet 1): the founding merge gate --

#: The obligation kinds this gate knows how to prove. ``'ci'`` is the
#: project's configured continuous-integration policy (CircleCI today) read
#: at the EXACT head; ``'preview'`` is the configured preview/deployment
#: evidence for that same exact head. A project configures zero, one or
#: both; a project that configures none keeps the pre-gate behavior
#: byte-for-byte.
MERGE_OBLIGATION_CI = "ci"
MERGE_OBLIGATION_PREVIEW = "preview"

#: The typed refusal codes. Every one of them is zero-write for review,
#: member, aggregate and settlement state, and calls GitHub zero times.
GATE_PENDING = "pending"
GATE_FAILING = "failing"
GATE_UNAVAILABLE = "unavailable"
GATE_WRONG_HEAD = "wrong_head"
GATE_STALE_REVISION = "stale_revision"

#: INFRA-578: the ordinary (non-aggregate) pull request's pre-merge hold,
#: reported through the same :class:`MergeGateRefusal` shape under this
#: gate label. It is a zero-write ``deferred`` wait of the settle path
#: (``ReviewService._drive_merge``); the post-merge ``ci_merge_ledger``
#: stays the second check.
PULL_REQUEST_MERGE_GATE = "pull request merge gate"
#: The integration branch head's CI, as ``ci_merge_ledger`` records it.
MERGE_OBLIGATION_INTEGRATION_HEAD = "integration_head"
#: The integration branch carries a merge whose CI failed and is not yet
#: repaired or corrected; every other merge waits.
INTEGRATION_HEAD_RED = "integration_head_red"

#: The durable evidence states. ``'pending'`` covers every non-terminal or
#: unanswerable observation; success is NEVER inferred from absence.
EVIDENCE_SUCCESS = "success"
EVIDENCE_FAILURE = "failure"
EVIDENCE_PENDING = "pending"

#: The aggregate lifecycle states in which the FOUNDING merge is authorized
#: at all. Exactly the surface ``_drive_merge`` already permits: never
#: ``'accepting'`` (fenced before the gate is reached) and never
#: ``'closed'``. ``'settling'`` is included because an aggregate whose
#: reconciliation ran before its founder merged is durably there and must
#: still be able to converge.
AGGREGATE_GATED_MERGE_STATES = ("finalizing", "settling")


@dataclass(frozen=True, slots=True)
class MergeEvidence:
    """One obligation's observation, carrying the head it is ABOUT.

    ``head_sha`` is the evidence source's OWN identity for the result, not
    the head that was asked about. A provider that answers with the
    branch's latest pipeline rather than the exact revision therefore
    refuses as :data:`GATE_WRONG_HEAD` instead of silently authorizing a
    merge of a head nothing was ever run against.
    """

    obligation: str
    head_sha: str
    state: str
    detail: str = ""
    #: INFRA-361 (Sol correction e2327a29 packet 1): the PROVIDER's own
    #: identity for this answer -- a deployment-status id, a commit-status
    #: id and timestamp. Empty for a provider that publishes none (the CI
    #: status port, whose answer for an immutable revision is the
    #: pipeline's own terminal result).
    revision: str = ""

    @property
    def ledger_detail(self) -> str:
        """What ``aggregate_merge_evidence.detail`` stores for this answer.

        The ledger's ``evidence_revision`` -- the compare-and-set anchor
        the merge intent binds and ``consume`` re-proves -- advances
        exactly when the recorded ``(state, detail)`` changes. Folding the
        provider's OWN revision into that detail is therefore what makes a
        stale provider revision a losing CAS rather than an invisible
        substitution: a preview that was re-deployed for the same
        immutable head between ``prove`` and ``consume`` reports a
        different deployment-status id, the row's detail changes, its
        ``evidence_revision`` advances, and the intent bound to the old
        one refuses as ``stale_revision``.

        A provider with no revision (the CI status port) stores its
        ``detail`` byte-for-byte as before.
        """

        return self.detail if not self.revision else (
            f"{self.detail} [revision={self.revision}]"
        )


@dataclass(frozen=True, slots=True)
class MergeGateRefusal:
    """A typed, zero-write refusal to authorize the founding merge."""

    code: str
    obligation: str
    detail: str
    #: INFRA-578: which gate refused. The founding aggregate gate keeps its
    #: reason byte-for-byte; the ordinary pull request's pre-merge hold
    #: use :data:`PULL_REQUEST_MERGE_GATE`.
    gate: str = "aggregate merge gate"

    @property
    def reason(self) -> str:
        return (
            f"{self.gate}: {self.obligation} evidence "
            f"{self.code} ({self.detail})"
        )


@dataclass(frozen=True, slots=True)
class MergeIntent:
    """The durable authorization to cross the GitHub merge boundary."""

    intent_id: str
    project_key: str
    pr_number: int
    repository: str
    combined_head_sha: str
    designation_revision: int
    aggregate_revision: int
    candidate_digest: str
    evidence_digest: str
    state: str
    merge_sha: str | None = None
    #: INFRA-375 correction da7d3bf4: the repair custody attempt's own
    #: immutable ``ci_repair_custody.custody_id`` (migration 0119), bound
    #: at :meth:`AggregateMergeGate.prove` from the LIVE custody row
    #: matched inside that call's own compare-and-set transaction --
    #: never from ``founding_review_id`` (an approved review's own id,
    #: reused verbatim across an abandon-then-rebegin) or from
    #: ``designation_revision``/``aggregate_revision`` (custody revision
    #: counters that RESET to 1 on every fresh
    #: :meth:`~hermes_orchestrator.ci_repair_custody.CiRepairCustody.begin`,
    #: so a replaced attempt can numerically collide with the one an
    #: intent was actually bound to). ``None`` for an ordinary aggregate
    #: designation target, which has no ``custody_id`` concept at all,
    #: and for any intent proved before this migration shipped.
    custody_id: str | None = None


@dataclass(frozen=True, slots=True)
class PostmergeVerification:
    """The exact-head verification of an ALREADY-LANDED founding merge.

    ``verified`` is true only when every configured obligation is durably
    successful for the exact landed merge commit. Otherwise ``failures``
    names the obligations that are not, with their evidence, so the
    EXISTING CI repair/escalation custody can be opened with the failures
    visible rather than the merge being treated as cleanly settled.
    """

    verified: bool
    merge_sha: str
    evidence: tuple[MergeEvidence, ...]
    failures: tuple[MergeEvidence, ...]
    intent: MergeIntent | None = None


class MergeEvidencePort(Protocol):
    """The bounded external read that answers one obligation exactly once.

    Returns ``None`` (or raises) when the obligation cannot be answered at
    all -- an unconfigured provider, a transport failure, a kind this port
    does not serve. Absence is NEVER success.
    """

    def observe(
        self,
        project_key: str,
        *,
        obligation: str,
        repository: str,
        pr_number: int,
        branch: str,
        head_sha: str,
    ) -> MergeEvidence | None:
        ...


class CiStatusEvidence:
    """``MERGE_OBLIGATION_CI`` evidence read from the project's CI status port.

    The SAME ``CiStatusPort`` the merge window already reconciles merged
    items through (``CircleCiStatusAdapter`` in production), asked for the
    EXACT head rather than for a merge commit. ``nonterminal`` -- which is
    what a missing pipeline classifies as -- is ``'pending'`` here: the
    gate refuses, it never merges optimistically.
    """

    def __init__(self, status: Any) -> None:
        self._status = status

    def observe(
        self,
        project_key: str,
        *,
        obligation: str,
        repository: str,
        pr_number: int,
        branch: str,
        head_sha: str,
    ) -> MergeEvidence | None:
        if obligation != MERGE_OBLIGATION_CI or self._status is None:
            return None
        check = self._status.check(f"gh/{repository}", branch, head_sha)
        state = {
            "success": EVIDENCE_SUCCESS,
            "failure": EVIDENCE_FAILURE,
        }.get(str(check.outcome), EVIDENCE_PENDING)
        return MergeEvidence(
            obligation=MERGE_OBLIGATION_CI,
            head_sha=head_sha,
            state=state,
            detail=str(check.reason),
        )


class PreviewDeploymentEvidence:
    """``MERGE_OBLIGATION_PREVIEW`` evidence read from the project's provider.

    INFRA-361 (Sol correction e2327a29 packet 1): the REAL production
    preview/deployment provider the gate was missing. It is a thin,
    stateless adapter over :class:`~hermes_orchestrator.github.\
GitHubHeadEvidenceClient` -- the orchestrator's existing authenticated
    GitHub REST surface, the same boundary the merge itself crosses -- and
    it is composed by ``merge_flow.build_merge_flow`` from resolved
    ``Settings``, never assigned onto a service after construction.

    ``policy`` resolves ONE project's configured provider
    (``ProjectConfig.preview``): the string ``'none'`` for a repository
    that publishes no preview evidence, or a ``PreviewEvidenceConfig``
    naming ``github_deployment`` (environment) or ``github_status``
    (commit-status context).

    The answer is bounded and reports the PROVIDER's own head identity
    and revision, so the gate reaches every one of its typed outcomes
    through this one port:

    - ``success`` / ``pending`` / ``failure`` -- the provider's own
      classification for the exact head;
    - ``unavailable`` -- ``None`` here (this project configures no
      preview provider, or this port does not serve this obligation) or a
      raised transport/parse failure, which the gate catches;
    - ``wrong_head`` -- the provider's newest evidence names a different
      head, which it reports as its own ``head_sha``;
    - ``stale_revision`` -- the provider's revision changed between the
      gate's ``prove`` and its ``consume``, which advances the durable
      row's ``evidence_revision`` (see :attr:`MergeEvidence.ledger_detail`).

    ``pr_number`` and ``branch`` are not filters -- preview evidence is
    keyed by the exact commit, which is the strictest identity available
    -- but both are recorded in the detail so the durable row names the
    full (repository, pull request, branch, head) tuple it was read for.
    """

    def __init__(self, *, client: Any, policy: Callable[[str], Any]) -> None:
        self._client = client
        self._policy = policy

    def observe(
        self,
        project_key: str,
        *,
        obligation: str,
        repository: str,
        pr_number: int,
        branch: str,
        head_sha: str,
    ) -> MergeEvidence | None:
        if obligation != MERGE_OBLIGATION_PREVIEW or self._client is None:
            return None
        configured = self._policy(project_key)
        provider = getattr(configured, "provider", None)
        if provider is None:
            # ``'none'`` (or an unconfigured project): this port has
            # nothing to answer, which is never success.
            return None
        if provider == "github_deployment":
            answer = self._client.deployment_evidence(
                repository,
                head_sha=head_sha,
                environment=configured.environment,
            )
        else:
            answer = self._client.status_evidence(
                repository, head_sha=head_sha, context=configured.context
            )
        return MergeEvidence(
            obligation=MERGE_OBLIGATION_PREVIEW,
            head_sha=answer.head_sha,
            state=answer.state,
            detail=(
                f"{answer.detail} (pull request {pr_number}, branch {branch})"
            ),
            revision=answer.revision,
        )


class RoutedMergeEvidence:
    """Route each obligation to its own port; an unrouted kind is unavailable."""

    def __init__(self, ports: Mapping[str, Any]) -> None:
        self._ports = dict(ports)

    def observe(
        self,
        project_key: str,
        *,
        obligation: str,
        repository: str,
        pr_number: int,
        branch: str,
        head_sha: str,
    ) -> MergeEvidence | None:
        port = self._ports.get(obligation)
        if port is None:
            return None
        return port.observe(
            project_key,
            obligation=obligation,
            repository=repository,
            pr_number=pr_number,
            branch=branch,
            head_sha=head_sha,
        )


class _GateRefused(Exception):
    """Internal: abort the gate transaction with a typed refusal.

    Raised INSIDE ``Database.transaction()`` so the refusal rolls the whole
    BEGIN IMMEDIATE transaction back -- the refusal is byte-for-byte
    zero-write, including for the evidence ledger itself.
    """

    def __init__(self, refusal: MergeGateRefusal) -> None:
        super().__init__(refusal.reason)
        self.refusal = refusal


def _digest(*parts: Any) -> str:
    payload = json.dumps(parts, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _intent_row_to_intent(row: Any) -> MergeIntent:
    return MergeIntent(
        intent_id=str(row["intent_id"]),
        project_key=str(row["project_key"]),
        pr_number=int(row["pr_number"]),
        repository=str(row["repository"]),
        combined_head_sha=str(row["combined_head_sha"]),
        designation_revision=int(row["designation_revision"]),
        aggregate_revision=int(row["aggregate_revision"]),
        candidate_digest=str(row["candidate_digest"]),
        evidence_digest=str(row["evidence_digest"]),
        state=str(row["state"]),
        merge_sha=_opt(row, "merge_sha"),
        custody_id=_opt(row, "custody_id"),
    )


class AggregateMergeGate:
    """The durable exact-head pre-merge authority for a FOUNDING aggregate merge.

    Three operations, in this order, around exactly one external call:

    1. :meth:`prove` -- observe every configured obligation for the exact
       repository, pull request, authorized combined head and designation
       revision, then, in ONE ``BEGIN IMMEDIATE`` transaction, record that
       evidence, re-prove the aggregate designation by compare-and-set on
       its ``revision``/``designation_revision``/``finalized_head_sha``,
       classify, and bind a merge INTENT to (designation revision, pull
       request, combined head, candidate set, evidence revisions). Any
       obligation that is pending, failing, unavailable, bound to another
       head, or proven under a designation revision that has since moved
       refuses with a typed reason and rolls the transaction back, so the
       refusal is byte-for-byte zero-write.
    2. :meth:`consume` -- at the merge boundary, immediately before
       ``IntegrationMerge.merge_approved``, re-prove the SAME identities
       and compare-and-set the intent from ``'observed'`` to
       ``'merging'``. A concurrent head, designation or evidence mutation
       makes this CAS lose; it is never a check-then-act.
    3. :meth:`record_receipt` -- after GitHub returns, bind the merge sha
       to the intent that authorized it.

    Recovery is :meth:`live_intent` (a crash between the intent and the
    call, or between the call and the receipt, converges on the SAME
    intent id -- no duplicate merge) and :meth:`verify_landed` (an
    already-landed PREMATURE merge enters exact postmerge verification at
    the landed commit instead of being treated as cleanly settled).
    """

    def __init__(
        self,
        *,
        database: Database,
        obligations: Callable[[str], tuple[str, ...]],
        evidence: Callable[[], Any],
        events: EventStore | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._obligations = obligations
        self._evidence = evidence
        self._events = events
        self._now = now if now is not None else lambda: datetime.now(UTC)

    # -- configuration ----------------------------------------------------

    def configured(self, project_key: str) -> tuple[str, ...]:
        """The obligation kinds this project must prove before a founding merge."""

        return tuple(self._obligations(project_key))

    @staticmethod
    def _gate_target_row(
        reader: Any, project_key: str, pr_number: int, repository: str
    ) -> tuple[str, str, tuple[str, ...], Any] | None:
        """INFRA-364: ``(table, revision_column, gated_states, row)`` for
        whichever custody table has this exact ``(pr_number, repository)``
        row, else ``None``.

        By construction a ``pr_number`` can never belong to BOTH tables
        (``CiRepairCustody.begin`` refuses ``CODE_CORRECTIVE_IS_AGGREGATE``
        when it would), so checking the aggregate table first and falling
        back to the repair table is conclusive, never a guess.
        ``revision_column`` is the CAS anchor the caller compares/binds --
        ``'designation_revision'`` for an aggregate row,
        ``'custody_revision'`` for a repair row -- and, like ``table``, is
        drawn only from the two-member whitelist, never interpolated from
        anything else.

        INFRA-364: ``ci_repair_custody`` no longer has ``(project_key,
        pr_number)`` unique -- a terminal (consumed/abandoned) row for
        this SAME pull request is retained as durable history, and a
        fresh ``begin`` may have re-bound it since. The repair query
        below therefore filters to the LIVE state
        (``REPAIR_OPEN_STATES``, the at-most-one-per-project row the
        partial unique index enforces) so a history row sharing this
        ``pr_number`` can never be the one ``prove``/``consume`` read or
        CAS against, and so ``verify_landed`` never bakes a historical
        row's revision numbers into a fresh postmerge verification
        either. ``aggregate_pull_requests`` needs no such filter: it is
        ``PRIMARY KEY (project_key)``, one row per project, always.
        """

        row = reader.execute(
            "SELECT * FROM aggregate_pull_requests WHERE project_key = ? "
            "AND pr_number = ? AND repository = ?",
            (project_key, pr_number, repository),
        ).fetchone()
        if row is not None:
            return (
                CUSTODY_AGGREGATE,
                "designation_revision",
                AGGREGATE_GATED_MERGE_STATES,
                row,
            )
        placeholders = ", ".join("?" for _ in REPAIR_OPEN_STATES)
        row = reader.execute(
            "SELECT * FROM ci_repair_custody WHERE project_key = ? "
            f"AND pr_number = ? AND repository = ? AND state IN ({placeholders})",
            (project_key, pr_number, repository, *REPAIR_OPEN_STATES),
        ).fetchone()
        if row is not None:
            return (CUSTODY_REPAIR, "custody_revision", REPAIR_GATED_MERGE_STATES, row)
        return None

    # -- the pre-merge gate ------------------------------------------------

    def prove(
        self,
        project_key: str,
        *,
        repository: str,
        pr_number: int,
        branch: str,
        combined_head_sha: str,
        founding_review_id: str | None,
        founding_candidate_sha: str | None,
    ) -> MergeIntent | MergeGateRefusal | None:
        """Authorize (or typed-refuse) this exact founding merge.

        ``None`` means the project configures no obligation at all: the
        caller keeps its pre-gate behavior byte-for-byte.

        INFRA-364: ``pr_number`` may name either the live aggregate
        designation or a live ``ci_repair_custody`` row -- resolved by
        :meth:`_gate_target_row`. Every downstream proof (evidence
        binding, candidate digest, intent CAS) is unchanged either way:
        ``aggregate_merge_intents``/``aggregate_merge_evidence`` are
        already keyed by ``pr_number`` alone, so a repair PR's evidence
        and intents live there under ITS OWN ``pr_number`` with no
        collision against the aggregate's.
        """

        obligations = self.configured(project_key)
        if not obligations:
            return None
        resolved = self._gate_target_row(
            self._database, project_key, pr_number, repository
        )
        if resolved is None:
            return MergeGateRefusal(
                GATE_STALE_REVISION,
                "aggregate",
                "the designation is not authorized to merge",
            )
        table, revision_column, gated_states, row = resolved
        obligation_label = "aggregate" if table == CUSTODY_AGGREGATE else "repair"
        if str(row["state"]) not in gated_states:
            return MergeGateRefusal(
                GATE_STALE_REVISION,
                obligation_label,
                "the designation is not authorized to merge",
            )
        designation_revision = int(row[revision_column])
        aggregate_revision = int(row["revision"])
        authorized = _opt(row, "finalized_head_sha")
        if authorized != combined_head_sha or str(row["head_sha"]) != combined_head_sha:
            return MergeGateRefusal(
                GATE_WRONG_HEAD,
                obligation_label,
                f"the authorized head is {authorized!r}, not {combined_head_sha}",
            )

        # Phase A -- the bounded external reads. At most ONE per obligation
        # per pass, and none at all for an obligation whose exact-head
        # evidence is already durably terminal: a successful CircleCI
        # result for an immutable revision cannot become unsuccessful.
        observed: dict[str, MergeEvidence] = {}
        for obligation in obligations:
            stored = self._evidence_row(
                project_key,
                pr_number,
                obligation,
                combined_head_sha,
                designation_revision,
            )
            if stored is not None and str(stored["state"]) == EVIDENCE_SUCCESS:
                continue
            evidence = self._observe(
                project_key,
                obligation=obligation,
                repository=repository,
                pr_number=pr_number,
                branch=branch,
                head_sha=combined_head_sha,
            )
            if evidence is None:
                return MergeGateRefusal(
                    GATE_UNAVAILABLE,
                    obligation,
                    f"no {obligation} evidence could be observed for "
                    f"{combined_head_sha}",
                )
            if evidence.head_sha != combined_head_sha:
                return MergeGateRefusal(
                    GATE_WRONG_HEAD,
                    obligation,
                    f"the {obligation} evidence is bound to "
                    f"{evidence.head_sha}, not {combined_head_sha}",
                )
            observed[obligation] = evidence

        # Phase B -- ONE BEGIN IMMEDIATE transaction: record, compare-and-set
        # the designation, classify, bind the intent. A refusal raises and
        # rolls the whole transaction back, so nothing at all is written.
        stamp = self._now().isoformat()
        try:
            with self._database.transaction() as connection:
                gated_placeholders = ", ".join("?" for _ in gated_states)
                live = connection.execute(
                    f"SELECT * FROM {table} WHERE "
                    "project_key = ? AND pr_number = ? AND repository = ? "
                    f"AND state IN ({gated_placeholders}) AND "
                    f"revision = ? AND {revision_column} = ? AND "
                    "head_sha = ? AND finalized_head_sha = ?",
                    (
                        project_key,
                        pr_number,
                        repository,
                        *gated_states,
                        aggregate_revision,
                        designation_revision,
                        combined_head_sha,
                        combined_head_sha,
                    ),
                ).fetchone()
                if live is None:
                    raise _GateRefused(
                        MergeGateRefusal(
                            GATE_STALE_REVISION,
                            obligation_label,
                            "the designation, its revision or its authorized "
                            "head moved while the evidence was observed",
                        )
                    )
                # INFRA-375 correction da7d3bf4: the repair custody
                # attempt's own immutable ``custody_id``, read from THIS
                # transaction's own CAS'd ``live`` row -- never from the
                # ``row`` resolved before Phase A's external reads, which
                # could otherwise be stale if the custody attempt was
                # abandoned and rebegun (minting a fresh ``custody_id``
                # but resetting ``custody_revision`` to 1) in between.
                # ``None`` for an ordinary aggregate designation target,
                # which has no ``custody_id`` column at all.
                custody_id = (
                    str(live["custody_id"]) if table == CUSTODY_REPAIR else None
                )
                for evidence in observed.values():
                    self._record_evidence_in(
                        connection,
                        project_key=project_key,
                        pr_number=pr_number,
                        repository=repository,
                        designation_revision=designation_revision,
                        evidence=evidence,
                        stamp=stamp,
                    )
                binding = self._evidence_binding_in(
                    connection,
                    project_key=project_key,
                    pr_number=pr_number,
                    obligations=obligations,
                    head_sha=combined_head_sha,
                    designation_revision=designation_revision,
                    refuse=True,
                )
                candidates = self._candidate_set_in(
                    connection,
                    project_key=project_key,
                    pr_number=pr_number,
                    founding_candidate_sha=founding_candidate_sha
                    or _opt(live, "founding_candidate_sha"),
                )
                candidate_digest = _digest("candidates", candidates)
                evidence_digest = _digest("evidence", binding)
                intent_id = _digest(
                    "intent",
                    project_key,
                    pr_number,
                    repository,
                    combined_head_sha,
                    designation_revision,
                    aggregate_revision,
                    candidate_digest,
                    evidence_digest,
                    custody_id,
                )[:32]
                connection.execute(
                    "UPDATE aggregate_merge_intents SET state = 'superseded', "
                    "updated_at = ? WHERE project_key = ? AND pr_number = ? "
                    "AND intent_id <> ? AND state IN ('observed', 'merging')",
                    (stamp, project_key, pr_number, intent_id),
                )
                connection.execute(
                    "INSERT INTO aggregate_merge_intents("
                    "project_key, pr_number, intent_id, repository, "
                    "founding_review_id, founding_candidate_sha, "
                    "combined_head_sha, designation_revision, "
                    "aggregate_revision, candidate_digest, evidence_digest, "
                    "binding_json, state, merge_sha, receipt_json, "
                    "custody_id, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                    "'observed', NULL, NULL, ?, ?, ?) "
                    "ON CONFLICT(project_key, pr_number, intent_id) DO "
                    "UPDATE SET state = 'observed', updated_at = excluded."
                    "updated_at WHERE aggregate_merge_intents.state = "
                    "'superseded'",
                    (
                        project_key,
                        pr_number,
                        intent_id,
                        repository,
                        founding_review_id,
                        founding_candidate_sha,
                        combined_head_sha,
                        designation_revision,
                        aggregate_revision,
                        candidate_digest,
                        evidence_digest,
                        json.dumps(binding, sort_keys=True, separators=(",", ":")),
                        custody_id,
                        stamp,
                        stamp,
                    ),
                )
                bound = connection.execute(
                    "SELECT * FROM aggregate_merge_intents WHERE "
                    "project_key = ? AND pr_number = ? AND intent_id = ?",
                    (project_key, pr_number, intent_id),
                ).fetchone()
                return _intent_row_to_intent(bound)
        except _GateRefused as refused:
            return refused.refusal

    def consume(self, intent: MergeIntent) -> MergeIntent | MergeGateRefusal:
        """Re-prove and consume the intent immediately before the GitHub call.

        One ``BEGIN IMMEDIATE`` transaction whose whole effect is a single
        compare-and-set on the intent row, guarded by the designation
        row's revision/designation/head, the evidence revisions the
        intent was bound to, and the candidate set. A competing mutation
        that committed in between makes this lose cleanly; nothing is
        written and the caller merges nothing.

        INFRA-364: the designation row consulted is resolved by
        :meth:`_gate_target_row` from ``intent.pr_number``/
        ``intent.repository`` -- the aggregate row or the live
        ``ci_repair_custody`` row, whichever this intent was bound
        against. ``intent.designation_revision``/``intent.aggregate_revision``
        already carry the correct values for either (bound by
        :meth:`prove`), so only the table and revision-column names differ.
        """

        stamp = self._now().isoformat()
        try:
            with self._database.transaction() as connection:
                resolved = self._gate_target_row(
                    connection, intent.project_key, intent.pr_number, intent.repository
                )
                if resolved is None:
                    raise _GateRefused(
                        MergeGateRefusal(
                            GATE_STALE_REVISION,
                            "aggregate",
                            "the designation, its revision or its authorized "
                            "head moved after the merge intent was bound",
                        )
                    )
                table, revision_column, gated_states, _unused_row = resolved
                obligation_label = (
                    "aggregate" if table == CUSTODY_AGGREGATE else "repair"
                )
                gated_placeholders = ", ".join("?" for _ in gated_states)
                live = connection.execute(
                    f"SELECT * FROM {table} WHERE "
                    "project_key = ? AND pr_number = ? AND repository = ? "
                    f"AND state IN ({gated_placeholders}) AND "
                    f"revision = ? AND {revision_column} = ? AND "
                    "head_sha = ? AND finalized_head_sha = ?",
                    (
                        intent.project_key,
                        intent.pr_number,
                        intent.repository,
                        *gated_states,
                        intent.aggregate_revision,
                        intent.designation_revision,
                        intent.combined_head_sha,
                        intent.combined_head_sha,
                    ),
                ).fetchone()
                if live is None:
                    raise _GateRefused(
                        MergeGateRefusal(
                            GATE_STALE_REVISION,
                            obligation_label,
                            "the designation, its revision or its authorized "
                            "head moved after the merge intent was bound",
                        )
                    )
                # INFRA-375 correction da7d3bf4: a repair custody attempt
                # abandoned and rebegun between ``prove`` and ``consume``
                # mints a fresh ``custody_id`` but RESETS
                # ``custody_revision`` to 1 -- so the revision-only CAS
                # above can still find a live row when the replacement
                # attempt's revision numerically collides with the one
                # this intent was bound to. Comparing the exact
                # ``custody_id`` closes that gap; an ordinary aggregate
                # target carries ``None`` on both sides and always
                # matches.
                if table == CUSTODY_REPAIR and _opt(live, "custody_id") != (
                    intent.custody_id
                ):
                    raise _GateRefused(
                        MergeGateRefusal(
                            GATE_STALE_REVISION,
                            obligation_label,
                            "the repair custody attempt was replaced after "
                            "the merge intent was bound",
                        )
                    )
                row = connection.execute(
                    "SELECT * FROM aggregate_merge_intents WHERE "
                    "project_key = ? AND pr_number = ? AND intent_id = ?",
                    (intent.project_key, intent.pr_number, intent.intent_id),
                ).fetchone()
                if row is None:
                    raise _GateRefused(
                        MergeGateRefusal(
                            GATE_STALE_REVISION,
                            "intent",
                            "the merge intent no longer exists",
                        )
                    )
                obligations = tuple(
                    str(item["obligation"])
                    for item in json.loads(str(row["binding_json"]))
                )
                binding = self._evidence_binding_in(
                    connection,
                    project_key=intent.project_key,
                    pr_number=intent.pr_number,
                    obligations=obligations,
                    head_sha=intent.combined_head_sha,
                    designation_revision=intent.designation_revision,
                    refuse=True,
                )
                if _digest("evidence", binding) != intent.evidence_digest:
                    raise _GateRefused(
                        MergeGateRefusal(
                            GATE_STALE_REVISION,
                            "evidence",
                            "the proven evidence changed after the merge "
                            "intent was bound",
                        )
                    )
                candidates = self._candidate_set_in(
                    connection,
                    project_key=intent.project_key,
                    pr_number=intent.pr_number,
                    founding_candidate_sha=_opt(row, "founding_candidate_sha"),
                )
                if _digest("candidates", candidates) != intent.candidate_digest:
                    raise _GateRefused(
                        MergeGateRefusal(
                            GATE_STALE_REVISION,
                            "candidates",
                            "the aggregate candidate set changed after the "
                            "merge intent was bound",
                        )
                    )
                cursor = connection.execute(
                    "UPDATE aggregate_merge_intents SET state = 'merging', "
                    "updated_at = ? WHERE project_key = ? AND pr_number = ? "
                    "AND intent_id = ? AND state IN ('observed', 'merging')",
                    (
                        stamp,
                        intent.project_key,
                        intent.pr_number,
                        intent.intent_id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise _GateRefused(
                        MergeGateRefusal(
                            GATE_STALE_REVISION,
                            "intent",
                            f"the merge intent is {row['state']!r}, not "
                            "consumable",
                        )
                    )
                return _intent_row_to_intent(
                    connection.execute(
                        "SELECT * FROM aggregate_merge_intents WHERE "
                        "project_key = ? AND pr_number = ? AND intent_id = ?",
                        (
                            intent.project_key,
                            intent.pr_number,
                            intent.intent_id,
                        ),
                    ).fetchone()
                )
        except _GateRefused as refused:
            return refused.refusal

    def _upgrade_legacy_repair_custody_id_in(
        self,
        connection: Any,
        *,
        project_key: str,
        pr_number: int,
        intent_id: str,
    ) -> str | None:
        """The live ``ci_repair_custody`` row's ``custody_id`` to bind
        onto a pre-119 intent whose own ``custody_id`` column is still
        ``NULL``, or ``None`` when no such upgrade can be proven exact.

        INFRA-375 correction c5bdc241 (packet 2). Exact provenance is
        the only thing that ever binds here: a SINGLE live
        (``accepting``/``finalizing``) ``ci_repair_custody`` row for
        this EXACT ``(project_key, pr_number)`` whose ``founding_
        review_id``, ``founding_candidate_sha``, an independently
        recomputed ``candidate_digest``, ``finalized_head_sha`` and both
        revisions (``custody_revision``/``revision``) reproduce the
        intent's OWN already-durable values -- precisely the identity
        :meth:`prove` bound the intent under in the first place. No
        other custody attempt could satisfy every one of those checks
        at once, so the match is conclusive, never a guess. Ambiguous
        (no live row, more than one -- which the partial unique index
        makes impossible but this still checks defensively) or foreign
        (any field disagreeing: a different founding review, candidate,
        stacked set, finalized head or revision) leaves ``custody_id``
        untouched -- returning ``None`` -- so the row keeps ``NULL``
        and the caller's later authorization check refuses it exactly
        as it refuses any other foreign ``custody_id``, typed and with
        zero writes. This never mutates anything itself; it only reads,
        inside the caller's own transaction.
        """

        row = connection.execute(
            "SELECT * FROM aggregate_merge_intents WHERE project_key = ? "
            "AND pr_number = ? AND intent_id = ?",
            (project_key, pr_number, intent_id),
        ).fetchone()
        if row is None or _opt(row, "custody_id") is not None:
            return None
        placeholders = ", ".join("?" for _ in REPAIR_OPEN_STATES)
        live_rows = connection.execute(
            "SELECT * FROM ci_repair_custody WHERE project_key = ? AND "
            f"pr_number = ? AND state IN ({placeholders})",
            (project_key, pr_number, *REPAIR_OPEN_STATES),
        ).fetchall()
        if len(live_rows) != 1:
            return None
        live = live_rows[0]
        finalized_head = _opt(live, "finalized_head_sha")
        if finalized_head is None:
            return None
        candidates = self._candidate_set_in(
            connection,
            project_key=project_key,
            pr_number=pr_number,
            founding_candidate_sha=_opt(live, "founding_candidate_sha"),
        )
        if (
            str(row["founding_review_id"] or "")
            != str(_opt(live, "founding_review_id") or "")
            or str(row["founding_candidate_sha"] or "")
            != str(_opt(live, "founding_candidate_sha") or "")
            or str(row["candidate_digest"]) != _digest("candidates", candidates)
            or str(row["combined_head_sha"]) != finalized_head
            or int(row["designation_revision"]) != int(live["custody_revision"])
            or int(row["aggregate_revision"]) != int(live["revision"])
        ):
            return None
        return str(live["custody_id"])

    def record_receipt(
        self,
        intent: MergeIntent,
        *,
        merge_sha: str,
        relation: str | None = None,
        source: str = "gated_merge",
    ) -> bool:
        """Bind the landed merge sha to the intent that authorized it.

        INFRA-375 correction c5bdc241 (packet 2): migration 0119 leaves
        every PRE-119 intent's ``custody_id`` ``NULL`` -- it never
        backfills, because history cannot be reconstructed exactly (see
        that migration). For an ordinary aggregate-designation intent
        this is permanent and correct (``custody_id`` has no meaning
        there). But a pre-119 REPAIR intent still ``'merging'``/
        ``'landed'`` for a custody attempt that is STILL LIVE across the
        schema upgrade is a real gap: ``require_landing_authorization_in``
        compares the migrated ``NULL`` against the live
        ``ci_repair_custody`` row's own non-``NULL`` ``custody_id`` and
        can never match, so that legitimate settlement could never
        authorize again. This is the one place that can safely repair
        it: :meth:`_upgrade_legacy_repair_custody_id_in` binds
        ``custody_id`` here, in this SAME transaction, but ONLY when a
        single live custody row reproduces the intent's own already-
        durable identity exactly; anything else (no live row, more than
        one, or any field foreign to it) leaves ``custody_id`` ``NULL``,
        and the later authorization check refuses it exactly as it
        refuses any other foreign custody_id -- never trusted blindly.
        """

        stamp = self._now().isoformat()
        receipt = json.dumps(
            {
                "merge_sha": merge_sha,
                "relation": relation,
                "source": source,
                "recorded_at": stamp,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        with self._database.transaction() as connection:
            custody_id = intent.custody_id
            if custody_id is None:
                custody_id = self._upgrade_legacy_repair_custody_id_in(
                    connection,
                    project_key=intent.project_key,
                    pr_number=intent.pr_number,
                    intent_id=intent.intent_id,
                )
            if custody_id is None:
                cursor = connection.execute(
                    "UPDATE aggregate_merge_intents SET state = 'landed', "
                    "merge_sha = ?, receipt_json = ?, updated_at = ? WHERE "
                    "project_key = ? AND pr_number = ? AND intent_id = ? AND "
                    "state IN ('merging', 'landed') AND "
                    "(merge_sha IS NULL OR merge_sha = ?)",
                    (
                        merge_sha,
                        receipt,
                        stamp,
                        intent.project_key,
                        intent.pr_number,
                        intent.intent_id,
                        merge_sha,
                    ),
                )
            else:
                cursor = connection.execute(
                    "UPDATE aggregate_merge_intents SET state = 'landed', "
                    "merge_sha = ?, receipt_json = ?, custody_id = ?, "
                    "updated_at = ? WHERE project_key = ? AND pr_number = ? "
                    "AND intent_id = ? AND state IN ('merging', 'landed') "
                    "AND (merge_sha IS NULL OR merge_sha = ?)",
                    (
                        merge_sha,
                        receipt,
                        custody_id,
                        stamp,
                        intent.project_key,
                        intent.pr_number,
                        intent.intent_id,
                        merge_sha,
                    ),
                )
            recorded = cursor.rowcount == 1
            if recorded and self._events is not None:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="aggregate.merge_receipt",
                        aggregate_type="aggregate_pull_request",
                        aggregate_id=f"{intent.project_key}:{intent.pr_number}",
                        payload={
                            "intent_id": intent.intent_id,
                            "combined_head_sha": intent.combined_head_sha,
                            "designation_revision": intent.designation_revision,
                            "merge_sha": merge_sha,
                            "relation": relation,
                            "source": source,
                        },
                    ),
                )
        return recorded

    def supersede_unmerged(self, intent: MergeIntent) -> bool:
        """Retire a consumed intent whose merge DEFINITIVELY did not happen.

        INFRA-445 (critique M1 of 453ff477): a ``'merging'`` intent is the
        fence ``aggregate-pr exclude`` / ``redesignate`` refuse under, so
        ``aggregate-pr land`` calls this when GitHub answered a
        documented no-merge (``MergeBlocked`` / ``MergeRaceLost``). A
        compare-and-set on the exact ``'merging'`` row; ``prove`` revives
        the same intent id if the same head is proven again.
        """

        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE aggregate_merge_intents SET state = 'superseded', "
                "updated_at = ? WHERE project_key = ? AND pr_number = ? AND "
                "intent_id = ? AND state = 'merging'",
                (
                    self._now().isoformat(),
                    intent.project_key,
                    intent.pr_number,
                    intent.intent_id,
                ),
            )
        return cursor.rowcount == 1

    # -- recovery ----------------------------------------------------------

    def live_intent(
        self,
        project_key: str,
        pr_number: int,
        *,
        combined_head_sha: str | None = None,
        merge_sha: str | None = None,
    ) -> MergeIntent | None:
        """The intent that already crossed (or is crossing) the boundary."""

        sql = (
            "SELECT * FROM aggregate_merge_intents WHERE project_key = ? "
            "AND pr_number = ? AND state IN ('merging', 'landed')"
        )
        parameters: list[Any] = [project_key, pr_number]
        if combined_head_sha is not None:
            sql += " AND combined_head_sha = ?"
            parameters.append(combined_head_sha)
        if merge_sha is not None:
            sql += " AND (merge_sha IS NULL OR merge_sha = ?)"
            parameters.append(merge_sha)
        sql += " ORDER BY updated_at DESC, rowid DESC LIMIT 1"
        row = self._database.execute(sql, tuple(parameters)).fetchone()
        return None if row is None else _intent_row_to_intent(row)

    def verify_landed(
        self,
        project_key: str,
        *,
        repository: str,
        pr_number: int,
        integration_branch: str,
        merge_sha: str,
        founding_review_id: str | None = None,
        founding_candidate_sha: str | None = None,
    ) -> PostmergeVerification | None:
        """Exact POSTMERGE verification of an already-landed premature merge.

        Every configured obligation is observed at the EXACT landed commit
        -- never at the combined head, never inferred from tree or ancestry
        equivalence, which prove identity only. Verified success records a
        landed intent (so the merge settles exactly as a gated one would);
        anything else returns the failing obligations with their evidence,
        durably recorded, for the caller to open the existing CI
        repair/escalation custody with.

        ``None`` when the project configures no obligation at all.
        """

        obligations = self.configured(project_key)
        if not obligations:
            return None
        # INFRA-364: an ALREADY-LANDED premature merge may have moved its
        # AGGREGATE designation row on to any state, so no state filter
        # applies to that table here -- the identifying columns are
        # resolved by :meth:`_gate_target_row`, defaulting to 0 when
        # neither table has a matching row (the aggregate's own prior
        # behavior). A REPAIR custody row is different: ``_gate_target_row``
        # now filters it to the LIVE state, so a repair PR whose custody
        # has already moved on to ``'consumed'`` by the time this runs
        # resolves as "no matching row" (0/0) rather than risking a
        # history row's stale revision numbers -- a repair row is never
        # ambiguous across multiple historical bindings for the same
        # ``pr_number`` this way.
        resolved = self._gate_target_row(
            self._database, project_key, pr_number, repository
        )
        if resolved is None:
            designation_revision = 0
            aggregate_revision = 0
            postmerge_custody_id: str | None = None
        else:
            table, revision_column, _gated_states, row = resolved
            designation_revision = int(row[revision_column])
            aggregate_revision = int(row["revision"])
            # INFRA-375 correction da7d3bf4: the repair custody attempt's
            # own immutable ``custody_id`` (``None`` for an ordinary
            # aggregate designation target), threaded into the landed
            # intent exactly as :meth:`prove` does, so a postmerge-
            # verified reconciliation intent is bound to the SAME exact
            # custody attempt identity a gated merge's intent would be.
            postmerge_custody_id = (
                str(row["custody_id"]) if table == CUSTODY_REPAIR else None
            )
        observed: list[MergeEvidence] = []
        for obligation in obligations:
            stored = self._evidence_row(
                project_key, pr_number, obligation, merge_sha, designation_revision
            )
            if stored is not None and str(stored["state"]) == EVIDENCE_SUCCESS:
                observed.append(
                    MergeEvidence(
                        obligation=obligation,
                        head_sha=merge_sha,
                        state=EVIDENCE_SUCCESS,
                        detail=str(stored["detail"]),
                    )
                )
                continue
            evidence = self._observe(
                project_key,
                obligation=obligation,
                repository=repository,
                pr_number=pr_number,
                branch=integration_branch,
                head_sha=merge_sha,
            )
            if evidence is None:
                observed.append(
                    MergeEvidence(
                        obligation=obligation,
                        head_sha=merge_sha,
                        state=EVIDENCE_PENDING,
                        detail=(
                            f"no {obligation} evidence could be observed for "
                            f"the landed merge {merge_sha}"
                        ),
                    )
                )
                continue
            if evidence.head_sha != merge_sha:
                observed.append(
                    MergeEvidence(
                        obligation=obligation,
                        head_sha=merge_sha,
                        state=EVIDENCE_PENDING,
                        detail=(
                            f"the {obligation} evidence is bound to "
                            f"{evidence.head_sha}, not the landed merge "
                            f"{merge_sha}"
                        ),
                    )
                )
                continue
            observed.append(evidence)
        failures = tuple(item for item in observed if item.state != EVIDENCE_SUCCESS)
        stamp = self._now().isoformat()
        intent: MergeIntent | None = None
        with self._database.transaction() as connection:
            for evidence in observed:
                self._record_evidence_in(
                    connection,
                    project_key=project_key,
                    pr_number=pr_number,
                    repository=repository,
                    designation_revision=designation_revision,
                    evidence=evidence,
                    stamp=stamp,
                )
            if not failures:
                binding = self._evidence_binding_in(
                    connection,
                    project_key=project_key,
                    pr_number=pr_number,
                    obligations=obligations,
                    head_sha=merge_sha,
                    designation_revision=designation_revision,
                    refuse=False,
                )
                candidates = self._candidate_set_in(
                    connection,
                    project_key=project_key,
                    pr_number=pr_number,
                    founding_candidate_sha=founding_candidate_sha,
                )
                candidate_digest = _digest("candidates", candidates)
                evidence_digest = _digest("evidence", binding)
                intent_id = _digest(
                    "postmerge",
                    project_key,
                    pr_number,
                    repository,
                    merge_sha,
                    designation_revision,
                    candidate_digest,
                    evidence_digest,
                    postmerge_custody_id,
                )[:32]
                connection.execute(
                    "UPDATE aggregate_merge_intents SET state = 'superseded', "
                    "updated_at = ? WHERE project_key = ? AND pr_number = ? "
                    "AND intent_id <> ? AND state IN ('observed', 'merging')",
                    (stamp, project_key, pr_number, intent_id),
                )
                connection.execute(
                    "INSERT INTO aggregate_merge_intents("
                    "project_key, pr_number, intent_id, repository, "
                    "founding_review_id, founding_candidate_sha, "
                    "combined_head_sha, designation_revision, "
                    "aggregate_revision, candidate_digest, evidence_digest, "
                    "binding_json, state, merge_sha, receipt_json, "
                    "custody_id, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'landed', "
                    "?, ?, ?, ?, ?) "
                    "ON CONFLICT(project_key, pr_number, intent_id) DO NOTHING",
                    (
                        project_key,
                        pr_number,
                        intent_id,
                        repository,
                        founding_review_id,
                        founding_candidate_sha,
                        merge_sha,
                        designation_revision,
                        aggregate_revision,
                        candidate_digest,
                        evidence_digest,
                        json.dumps(binding, sort_keys=True, separators=(",", ":")),
                        merge_sha,
                        json.dumps(
                            {
                                "merge_sha": merge_sha,
                                "source": "postmerge_verified",
                                "recorded_at": stamp,
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                        postmerge_custody_id,
                        stamp,
                        stamp,
                    ),
                )
                intent = _intent_row_to_intent(
                    connection.execute(
                        "SELECT * FROM aggregate_merge_intents WHERE "
                        "project_key = ? AND pr_number = ? AND intent_id = ?",
                        (project_key, pr_number, intent_id),
                    ).fetchone()
                )
            if self._events is not None:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="aggregate.postmerge_verified",
                        aggregate_type="aggregate_pull_request",
                        aggregate_id=f"{project_key}:{pr_number}",
                        payload={
                            "merge_sha": merge_sha,
                            "verified": not failures,
                            "obligations": [
                                {
                                    "obligation": item.obligation,
                                    "state": item.state,
                                    "detail": item.detail,
                                }
                                for item in observed
                            ],
                        },
                    ),
                )
        return PostmergeVerification(
            verified=not failures,
            merge_sha=merge_sha,
            evidence=tuple(observed),
            failures=failures,
            intent=intent,
        )

    def unresolved_obligations(
        self, project_key: str, pr_number: int, *, merge_sha: str
    ) -> tuple[str, ...]:
        """The obligations this landed merge has NOT durably satisfied.

        The aggregate's closure predicate and its member promotion both
        read this: source, ancestry or tree equivalence prove identity
        only, never CI or preview, so a landed combined head whose
        obligations are unresolved keeps the aggregate ``'settling'``
        instead of closing around them.
        """

        obligations = self.configured(project_key)
        if not obligations:
            return ()
        row = self._database.execute(
            "SELECT * FROM aggregate_merge_intents WHERE project_key = ? "
            "AND pr_number = ? AND state = 'landed' AND merge_sha = ? "
            "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            (project_key, pr_number, merge_sha),
        ).fetchone()
        if row is None:
            return obligations
        bound = {
            str(item["obligation"]): item
            for item in json.loads(str(row["binding_json"]))
        }
        unresolved: list[str] = []
        for obligation in obligations:
            item = bound.get(obligation)
            if item is None or str(item.get("state")) != EVIDENCE_SUCCESS:
                unresolved.append(obligation)
                continue
            current = self._evidence_row(
                project_key,
                pr_number,
                obligation,
                str(item["head_sha"]),
                int(item["designation_revision"]),
            )
            if (
                current is None
                or str(current["state"]) != EVIDENCE_SUCCESS
                or int(current["evidence_revision"]) != int(item["evidence_revision"])
            ):
                unresolved.append(obligation)
        return tuple(unresolved)

    # -- internals ---------------------------------------------------------

    def _observe(
        self,
        project_key: str,
        *,
        obligation: str,
        repository: str,
        pr_number: int,
        branch: str,
        head_sha: str,
    ) -> MergeEvidence | None:
        port = self._evidence()
        if port is None:
            return None
        try:
            return port.observe(
                project_key,
                obligation=obligation,
                repository=repository,
                pr_number=pr_number,
                branch=branch,
                head_sha=head_sha,
            )
        except Exception:
            # Unanswerable is never success: the gate refuses as
            # ``unavailable`` and merges nothing.
            return None

    def _evidence_row(
        self,
        project_key: str,
        pr_number: int,
        obligation: str,
        head_sha: str,
        designation_revision: int,
        connection: Any | None = None,
    ) -> Any:
        reader = self._database if connection is None else connection
        return reader.execute(
            "SELECT * FROM aggregate_merge_evidence WHERE project_key = ? "
            "AND pr_number = ? AND obligation = ? AND head_sha = ? AND "
            "designation_revision = ?",
            (project_key, pr_number, obligation, head_sha, designation_revision),
        ).fetchone()

    def _record_evidence_in(
        self,
        connection: Any,
        *,
        project_key: str,
        pr_number: int,
        repository: str,
        designation_revision: int,
        evidence: MergeEvidence,
        stamp: str,
    ) -> None:
        connection.execute(
            "INSERT INTO aggregate_merge_evidence("
            "project_key, pr_number, obligation, head_sha, "
            "designation_revision, repository, state, detail, "
            "evidence_revision, observed_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?) "
            "ON CONFLICT(project_key, pr_number, obligation, head_sha, "
            "designation_revision) DO UPDATE SET state = excluded.state, "
            "detail = excluded.detail, updated_at = excluded.updated_at, "
            "evidence_revision = aggregate_merge_evidence.evidence_revision + 1 "
            "WHERE aggregate_merge_evidence.state <> excluded.state OR "
            "aggregate_merge_evidence.detail <> excluded.detail",
            (
                project_key,
                pr_number,
                evidence.obligation,
                evidence.head_sha,
                designation_revision,
                repository,
                evidence.state,
                # INFRA-361 (Sol correction e2327a29 packet 1): the
                # provider's own evidence revision rides in the recorded
                # detail, so the ledger's ``evidence_revision`` CAS anchor
                # advances when it changes -- see
                # :attr:`MergeEvidence.ledger_detail`.
                evidence.ledger_detail,
                stamp,
                stamp,
            ),
        )

    def _evidence_binding_in(
        self,
        connection: Any,
        *,
        project_key: str,
        pr_number: int,
        obligations: tuple[str, ...],
        head_sha: str,
        designation_revision: int,
        refuse: bool,
    ) -> list[dict[str, Any]]:
        binding: list[dict[str, Any]] = []
        for obligation in obligations:
            row = self._evidence_row(
                project_key,
                pr_number,
                obligation,
                head_sha,
                designation_revision,
                connection=connection,
            )
            if row is None:
                if refuse:
                    raise _GateRefused(
                        MergeGateRefusal(
                            GATE_UNAVAILABLE,
                            obligation,
                            f"no durable {obligation} evidence for {head_sha}",
                        )
                    )
                continue
            state = str(row["state"])
            if refuse and state == EVIDENCE_PENDING:
                raise _GateRefused(
                    MergeGateRefusal(
                        GATE_PENDING, obligation, str(row["detail"])
                    )
                )
            if refuse and state == EVIDENCE_FAILURE:
                raise _GateRefused(
                    MergeGateRefusal(
                        GATE_FAILING, obligation, str(row["detail"])
                    )
                )
            binding.append(
                {
                    "obligation": obligation,
                    "head_sha": head_sha,
                    "designation_revision": designation_revision,
                    "evidence_revision": int(row["evidence_revision"]),
                    "state": state,
                }
            )
        return binding

    def _candidate_set_in(
        self,
        connection: Any,
        *,
        project_key: str,
        pr_number: int,
        founding_candidate_sha: str | None,
    ) -> list[str]:
        rows = connection.execute(
            "SELECT candidate_sha FROM aggregate_stack_members WHERE "
            "project_key = ? AND pr_number = ? AND state = 'stacked' "
            "ORDER BY candidate_sha",
            (project_key, pr_number),
        ).fetchall()
        candidates = {str(row["candidate_sha"]) for row in rows}
        if founding_candidate_sha:
            candidates.add(founding_candidate_sha)
        return sorted(candidates)
