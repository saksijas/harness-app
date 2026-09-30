"""INFRA-445 slice B: building and pushing the combined head, as a command.

The aggregate lifecycle is ``designate -> admit -> review -> prepare ->
PUSH -> stack -> finalize -> merge -> settle``. Every step of it is code
with a supported command except one: ``PUSH`` -- building the combined
head and moving the aggregate pull request's branch to it. That step has
only ever been prose, in ``prompts/claude-merger.md`` ("Only after
prepare succeeds do you push that combined head yourself"), executed by
the Reviewer's own hand with ``git``; ``docs/infra-445-diagnosis.md`` §4
and §7 record the search that found no production code anywhere in this
repository that creates a merge commit, moves a ref, or pushes to an
aggregate branch.

That gap is why a designation can strand: ``reviews.stack_state`` is
written forward-only, ``'pending'`` blocks both ``finalize`` and
``release`` (``merge.AggregatePrCoordinator._nonterminal_obligations``),
and only a PUSHED combined head moves a member off it. A hand step that
is skipped, or performed slightly differently, leaves members that no
supported command can clear.

:class:`AggregateIntegrator` is that hand step, exactly as the prompt
described it and with nothing added:

``aggregate-pr reconcile`` (idempotent, first) -> the member's own
admission binding -> a REVIEWER-OWNED scratch worktree at the tracked
head -> ``git merge --no-ff <the member's exact reviewed sha>`` ->
``aggregate-pr prepare`` (UNCHANGED) -> ``git push --force-with-lease``
-> ``aggregate-pr stack`` (UNCHANGED).

What this module does NOT do, deliberately:

- it does not write. The only durable writes in an ``integrate`` are the
  ones ``prepare`` and ``stack`` already make, through those exact
  services, unmodified. This module owns one remote effect -- the leased
  push -- and no database statement of its own;
- it does not re-spell any admission rule. The member proof is
  ``AggregatePrCoordinator.member_review``, which delegates to the same
  ``_bound_member_review`` compare-and-set ``prepare`` and ``stack`` use;
- it does not touch a Builder's checkout. The combined head is built in
  a throwaway DETACHED worktree under a scratch root, which is removed
  on every path, success or refusal. No local branch is created, so
  none has to be deleted;
- it does not know about a Reviewer-OWNED integration branch. This is
  the founder shape -- the aggregate's branch is the founding
  candidate's own branch, exactly as ``designate`` binds it today
  (operator decision ef1e4d75, option 1: batched landing first). The
  owned branch and its founder-less authority are diagnosis §9.1 items
  2, 5 and 6, and are not here.

Every refusal below is typed, is a subclass of
:class:`~hermes_orchestrator.merge.AggregatePrConflict` (so the CLI's
existing refusal handler keeps treating it as the non-zero-exit,
fail-closed refusal it is, while ``error_type`` names it exactly), and
every refusal that can happen before ``prepare`` DOES happen before
``prepare`` -- so a member that does not compose, or whose reviewed
commit the remote no longer carries, costs nothing at all.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.git import GitError, GitMergeConflict, GitPushRefused
from hermes_orchestrator.merge import (
    AggregatePrConflict,
    AggregatePrCoordinator,
    AggregatePrHeadDrift,
    AggregatePrNotDesignated,
    AggregatePrRevisionStale,
    AggregatePullRequest,
    StackMember,
    moved_branch_next_step,
)

#: The one remote every project in this repository is configured against
#: (``IntegrationMerge.fetch_integration``, ``emission``, ``cli``).
REMOTE = "origin"


def _moved_branch_next_step(designation: AggregatePullRequest) -> str:
    """The clearing step for an aggregate branch that is not at its head.

    The rule itself lives in :func:`merge.moved_branch_next_step`, which
    ``AggregatePrCoordinator.reconcile`` uses for the same fact about the
    same branch; this only unpacks the designation it is given.
    """

    return moved_branch_next_step(
        designation.authority_kind,
        branch=designation.branch,
        head_sha=designation.head_sha,
    )


class AggregateMemberUnfetchable(AggregatePrConflict):
    """The member's EXACT reviewed commit is not on its remote branch.

    Either the object cannot be resolved at all after a fetch, or it is
    no longer reachable from the branch the review named -- a force-push
    over a reviewed candidate does both. Refused before anything is
    built, pushed or journalled: a combined head must never contain a
    commit the remote does not carry, because every later proof
    (``_prove_cumulative``, ``settle_stacked_members``) reads that
    ancestry back.
    """


class AggregateMemberConflicts(AggregatePrConflict):
    """The member does not compose with the aggregate's tracked head.

    The one refusal here that is a statement about CONTENT rather than
    about state, and the one a retry can never fix. Raised before
    ``prepare`` is called at all, so the publication intent is never
    journalled, the remote is never touched, and the designation is
    byte-identical afterwards.
    """


class AggregateLeaseLost(AggregatePrConflict):
    """The aggregate's branch is not, or no longer, at its tracked head.

    Proven twice: once from ``git ls-remote`` before any merge commit is
    built (zero writes, nothing pushed), and once by the push's own
    ``--force-with-lease`` compare-and-set. A lost push supersedes the
    journalled intent through ``reconcile`` before refusing, so neither
    refusal leaves an intent behind; both name the command that can
    actually re-agree the tracked head with the branch as it now is --
    ``aggregate-pr redesignate`` on a founder designation, restoring the
    Reviewer-owned branch on an integration one
    (:func:`merge.moved_branch_next_step`).
    """


class AggregateIntegrationHold(AggregatePrConflict):
    """The opening ``reconcile`` pass could not resolve the state.

    ``aggregate-pr reconcile`` reports ``unavailable`` (GitHub could not
    be read), or -- for an EXCLUSION rebuild, INFRA-445 slice D --
    ``exclusion_unpushed``/``head_drift``, which are kept pending on
    purpose so they fence every other writer of the Reviewer-owned
    branch until ``aggregate-pr exclude`` republishes the rebuild. An
    INCORPORATION intent never reaches here: reconcile supersedes it
    rather than leaving it pending. Integration cannot proceed past an
    unresolved intent, and must not decide on reconcile's behalf, so it
    stops here with nothing of its own written.
    """


class IntegrationAncestry(Protocol):
    """The read-only git evidence ``integrate`` needs (``GitVerifier``)."""

    def fetch(self, repo_path: Path, remote: str, branch: str) -> None: ...

    def remote_head(
        self, repo_path: Path, remote: str, branch: str
    ) -> str | None: ...

    def is_ancestor(self, repo_path: Path, commit: str, ref: str) -> bool: ...


class IntegrationWorktrees(Protocol):
    """The scratch-worktree mutation ``integrate`` needs (``WorktreeGit``)."""

    def worktree_add_detached(
        self, repo_path: Path, path: Path, sha: str
    ) -> None: ...

    def merge_no_ff(self, path: Path, sha: str, message: str) -> str: ...

    def push_with_lease(
        self,
        path: Path,
        remote: str,
        *,
        source: str,
        branch: str,
        expected_sha: str,
    ) -> None: ...

    def worktree_remove(self, repo_path: Path, path: Path) -> None: ...

    def worktree_prune(self, repo_path: Path) -> None: ...


@dataclass(frozen=True, slots=True)
class IntegrationResult:
    """One completed ``aggregate-pr integrate``.

    ``action`` is ``'integrated'`` when this call built and pushed the
    combined head; ``'already_contained'`` when the member's reviewed
    commit was already in the tracked head, so only its membership was
    recorded, at that head; and ``'already_stacked'`` when the member was
    already a recorded member of this designation -- an identical replay,
    or the convergence of a call that crashed between its push and its
    ``stack``, which the opening ``reconcile`` completed. All are
    successes; only the first pushed anything.
    """

    project_key: str
    pr_number: int
    candidate_sha: str
    combined_head_sha: str
    action: str
    reconcile_action: str
    member: StackMember
    revision: int
    pushed: bool


class AggregateIntegrator:
    """``aggregate-pr integrate`` on the existing founder shape.

    Composed from services that are not modified: the
    :class:`~hermes_orchestrator.merge.AggregatePrCoordinator` for every
    durable decision, a ``GitVerifier``-shaped port for read-only
    evidence, and a ``WorktreeGit``-shaped port for the scratch worktree
    and the one leased push.
    """

    def __init__(
        self,
        *,
        coordinator: AggregatePrCoordinator,
        projects: Mapping[str, ProjectConfig],
        git: IntegrationAncestry,
        worktrees: IntegrationWorktrees,
        scratch_root: Path | None = None,
    ) -> None:
        self._coordinator = coordinator
        self._projects = projects
        self._git = git
        self._worktrees = worktrees
        self._scratch_root = scratch_root

    def _require_project(self, project_key: str) -> ProjectConfig:
        project = self._projects.get(project_key)
        if project is None:
            raise AggregatePrConflict(f"unknown project {project_key!r}")
        return project

    def integrate(
        self,
        project_key: str,
        *,
        pr_number: int,
        candidate_sha: str,
        expected_revision: int,
    ) -> IntegrationResult:
        """Build and publish the combined head that incorporates one member.

        The order below is the order the Merger prompt already commanded,
        with the hand steps replaced by this method and NOTHING resequenced:

        1. ``aggregate-pr reconcile``, first and idempotently. This is the
           crash-between-push-and-stack recovery, and running it first is
           what makes an interrupted ``integrate`` converge on its own
           next run rather than needing an operator;
        2. the designation must be the project's live, ``'accepting'``
           FOUNDER-shape aggregate at exactly this pull request. A pull
           request that is not this designation's -- a ci-repair custody
           pull request above all, which by construction can never share
           the aggregate's number -- is refused here, before ``reconcile``
           could have dispatched anywhere near it;
        3. an already-recorded member is a no-op success, returning that
           member. This covers both the identical replay and the
           interrupted run step 1 just completed;
        4. the revision compare-and-set, as a pre-flight (``prepare``
           re-runs it authoritatively);
        5. the member's own admission binding
           (``AggregatePrCoordinator.member_review`` -> the same
           ``_bound_member_review`` ``prepare`` and ``stack`` use):
           approved, unmerged, ``stack_state='pending'``, bound to this
           pull request at this designation revision;
        6. git evidence, all read-only: the aggregate's branch is still
           at its tracked head on the remote, and the member's exact
           reviewed commit is on its own remote branch;
        7. the combined head, built by ``git merge --no-ff`` in a
           detached scratch worktree at the tracked head. A conflict
           refuses HERE -- before ``prepare``, so with zero writes;
        8. ``aggregate-pr prepare``, UNCHANGED, which journals the
           publication intent before any remote mutation;
        9. the leased push of that combined head onto the aggregate's
           branch -- the step this whole module exists to supply;
        10. ``aggregate-pr stack``, UNCHANGED, which probes the live pull
            request head and records the incorporation.

        The scratch worktree is removed on every path out of this method.
        """

        project = self._require_project(project_key)

        # (2) BEFORE (1): ``reconcile`` dispatches on ``pr_number``, so
        # the shape has to be proven before it is handed one. ``get`` is
        # the project's sole aggregate row; a ci-repair custody pull
        # request is excluded by construction, because ``CiRepairCustody.
        # begin`` refuses a corrective pull request that is the aggregate
        # (``CODE_CORRECTIVE_IS_AGGREGATE``), so the two can never share
        # a number. No repair-specific branch is needed or written here.
        designation = self._coordinator.get(project_key)
        if designation is None:
            raise AggregatePrNotDesignated(
                f"project {project_key!r} has no aggregate PR designation; "
                "run aggregate-pr designate first"
            )
        if designation.pr_number != pr_number:
            raise AggregatePrConflict(
                f"pr_number {pr_number} does not match the designated "
                f"aggregate PR #{designation.pr_number}; aggregate-pr "
                "integrate publishes only this project's own aggregate "
                "designation"
            )
        if designation.state != "accepting":
            raise AggregatePrNotDesignated(
                f"aggregate PR #{pr_number} is {designation.state!r}, not "
                "accepting members; no further combined head may be "
                "published for this designation"
            )

        # (1) The idempotent recovery pass, always, before anything else
        # is decided. ``pr_number`` is deliberately NOT passed: the check
        # above already proved this number is the aggregate's, so the
        # aggregate body is the one that must run.
        report = self._coordinator.reconcile(project_key)
        # INFRA-445 slice D: ``exclusion_unpushed`` is an excluded
        # member's rebuild that never landed, and ``head_drift`` is now
        # reachable only from the EXCLUSION probe
        # (:meth:`AggregatePrCoordinator._reconcile_exclusion_in`) -- an
        # incorporation intent whose live head is neither of its two is
        # superseded by reconcile itself and never held. Both exclusion
        # states stay pending on purpose (they fence ``prepare``), so
        # integration holds until ``aggregate-pr exclude`` is re-run and
        # publishes the rebuild; ``unavailable`` holds because nothing
        # was decided at all.
        if report.action in ("head_drift", "unavailable", "exclusion_unpushed"):
            # Name the command that can actually clear what is pending:
            # reconcile resolves an unreadable remote, but only ``exclude``
            # can discharge its own rebuild, and ``report.detail`` already
            # spells that exact invocation.
            next_step = (
                "resolve it (aggregate-pr reconcile) and run aggregate-pr "
                "integrate again"
                if report.action == "unavailable"
                else "re-run the aggregate-pr exclude named above to publish "
                "the rebuild, then run aggregate-pr integrate again"
            )
            raise AggregateIntegrationHold(
                f"aggregate-pr reconcile reported {report.action}: "
                f"{report.detail}. Integration cannot publish over an "
                f"unresolved publication intent; {next_step}"
            )

        # Re-read: reconcile may have completed an interrupted
        # publication, which advances the revision and records a member.
        designation = self._coordinator.get(project_key)
        assert designation is not None

        # (3) An already-recorded member: a replay, or the run reconcile
        # just completed. Checked BEFORE the revision compare-and-set,
        # because an identical replay necessarily carries the revision
        # that call already consumed.
        for member in self._coordinator.members(project_key, pr_number):
            if member.candidate_sha != candidate_sha:
                continue
            # INFRA-445 slice D: an ``'excluded'`` member left the head;
            # it is not "already stacked", and ``prepare`` refuses it by
            # name (its ledger row still exists).
            if member.state in ("superseded", "excluded"):
                continue
            return IntegrationResult(
                project_key=project_key,
                pr_number=pr_number,
                candidate_sha=candidate_sha,
                combined_head_sha=member.stacked_head_sha,
                action="already_stacked",
                reconcile_action=report.action,
                member=member,
                revision=designation.revision,
                pushed=False,
            )

        # (4) Pre-flight only; ``prepare`` owns the authoritative CAS.
        if designation.revision != expected_revision:
            raise AggregatePrRevisionStale(
                f"expected revision {expected_revision}, current revision "
                f"is {designation.revision}"
                + (
                    ""
                    if report.action != "intent_completed"
                    else " (aggregate-pr reconcile completed an interrupted "
                    "publication first); re-run with the current revision"
                )
            )

        # (5) The member's own admission binding, one spelling, read-only.
        bound = self._coordinator.member_review(
            project_key, pr_number=pr_number, candidate_sha=candidate_sha
        )

        tracked_head = designation.head_sha
        branch = designation.branch
        repo_path = project.repo_path

        # (6) Read-only git evidence, before anything is built.
        try:
            self._git.fetch(repo_path, REMOTE, branch)
        except GitError as error:
            raise AggregateLeaseLost(
                f"could not fetch the aggregate branch {branch!r}: {error}"
            ) from error
        try:
            self._git.fetch(repo_path, REMOTE, bound.branch)
        except GitError as error:
            raise AggregateMemberUnfetchable(
                f"could not fetch the member branch {bound.branch!r} "
                f"carrying reviewed candidate {candidate_sha}: {error}"
            ) from error

        try:
            remote_tip = self._git.remote_head(repo_path, REMOTE, branch)
        except GitError as error:
            raise AggregateLeaseLost(
                f"could not read the remote head of the aggregate branch "
                f"{branch!r}: {error}"
            ) from error
        if remote_tip != tracked_head:
            raise AggregateLeaseLost(
                f"the aggregate branch {branch!r} is at {remote_tip} on the "
                f"remote, not the tracked head {tracked_head}; the leased "
                f"push would be refused. {_moved_branch_next_step(designation)}"
            )

        try:
            carried = self._git.is_ancestor(
                repo_path, bound.reviewed_sha, f"{REMOTE}/{bound.branch}"
            )
        except GitError as error:
            raise AggregateMemberUnfetchable(
                f"the reviewed candidate {bound.reviewed_sha} could not be "
                f"resolved after fetching {bound.branch!r}: {error}"
            ) from error
        if not carried:
            raise AggregateMemberUnfetchable(
                f"the reviewed candidate {bound.reviewed_sha} is not "
                f"reachable from {REMOTE}/{bound.branch}; the remote no "
                "longer carries the exact commit review "
                f"{bound.review_id} approved, so it can never be a proven "
                "ancestor of a combined head"
            )

        # INFRA-428 slice C: ``mkdtemp`` requires ``dir`` to exist, and
        # the scratch root is not provisioned ahead of time, so the first
        # ``integrate`` creates it. Same one-liner
        # ``AggregateExcluder._ensure`` already uses for its own root.
        # INFRA-490 (critique C-5): a root that cannot be made is a
        # refusal the CLI already reports, never a traceback.
        try:
            if self._scratch_root is not None:
                self._scratch_root.mkdir(parents=True, exist_ok=True)
            root = Path(
                tempfile.mkdtemp(
                    prefix="harness-aggregate-integrate-",
                    dir=(
                        None
                        if self._scratch_root is None
                        else str(self._scratch_root)
                    ),
                )
            )
        except OSError as error:
            raise AggregatePrConflict(
                f"the combined-head scratch root {self._scratch_root} cannot "
                f"be created ({error}); nothing was integrated. Make the "
                "state dir writable, then rerun"
            ) from error
        scratch = root / "combined"
        try:
            # (7) The combined head. DETACHED at the tracked head: the
            # Reviewer never checks out the aggregate's (a Builder's)
            # branch, and creates no local branch that would then have to
            # be deleted.
            try:
                self._worktrees.worktree_add_detached(
                    repo_path, scratch, tracked_head
                )
                combined_head = self._worktrees.merge_no_ff(
                    scratch,
                    bound.reviewed_sha,
                    f"aggregate #{pr_number}: stack {bound.issue_id} "
                    f"({bound.reviewed_sha[:12]})",
                )
            except GitMergeConflict as error:
                raise AggregateMemberConflicts(
                    f"reviewed candidate {candidate_sha} ({bound.issue_id}) "
                    f"does not compose with the aggregate's tracked head "
                    f"{tracked_head}: {error}. Nothing was prepared, pushed "
                    "or written; return this member to its Builder as a "
                    "correction rebuilt on top of the tracked head, then run "
                    "aggregate-pr integrate again -- every other member "
                    "still integrates"
                ) from error
            except GitError as error:
                # A scratch worktree that could not be materialized, or a
                # merge that failed for an environmental reason. Typed,
                # like every other refusal here, so the CLI answers with
                # a refusal rather than a traceback -- and still before
                # ``prepare``, so nothing is written.
                raise AggregateIntegrationHold(
                    f"the combined head for {candidate_sha} could not be "
                    f"built in a scratch worktree at {tracked_head}: "
                    f"{error}. Nothing was prepared, pushed or written"
                ) from error
            # A member whose exact reviewed commit is ALREADY in the
            # tracked head (proven: the --no-ff merge was a no-op, and the
            # tracked head is the live remote tip, proven above) needs no
            # new head -- only its membership recorded. That is the state
            # a push that landed and was then built on, superseded and
            # redesignated leaves. ``prepare`` and ``stack`` record it at
            # the tracked head through the same proofs; nothing is pushed.
            already_contained = combined_head == tracked_head

            # (8) UNCHANGED service, and the durable boundary: from here
            # on a crash is recoverable by ``aggregate-pr reconcile``.
            self._coordinator.prepare(
                project_key,
                pr_number=pr_number,
                candidate_sha=candidate_sha,
                combined_head_sha=combined_head,
                expected_revision=expected_revision,
            )

            # (9) The step that had no code. The lease is the tracked
            # head the intent was just prepared against, so a branch that
            # moved between the ls-remote above and here loses the
            # compare-and-set and the remote is not touched.
            try:
                if not already_contained:
                    self._worktrees.push_with_lease(
                        scratch,
                        REMOTE,
                        source="HEAD",
                        branch=branch,
                        expected_sha=tracked_head,
                    )
                # (10) UNCHANGED service.
                member = self._coordinator.stack(
                    project_key,
                    pr_number=pr_number,
                    candidate_sha=candidate_sha,
                    combined_head_sha=combined_head,
                )
            except (GitPushRefused, AggregatePrHeadDrift) as error:
                # The push did not land, or landed and the branch then
                # moved on. ``reconcile`` clears the intent in both cases
                # (``intent_cleared`` / ``intent_superseded``), leaving
                # the designation as it was. Run it before refusing, so
                # the refusal is not itself a stuck state.
                recovery = self._coordinator.reconcile(project_key)
                next_step = (
                    "run aggregate-pr reconcile, then aggregate-pr "
                    "integrate again"
                    if recovery.action == "unavailable"
                    else _moved_branch_next_step(designation)
                )
                raise AggregateLeaseLost(
                    f"the combined head {combined_head} was not recorded "
                    f"on {branch!r}: {error}. aggregate-pr reconcile "
                    f"reported {recovery.action}: {recovery.detail}. Next: "
                    f"{next_step}"
                ) from error
        finally:
            self._remove_scratch(repo_path, scratch, root)

        settled = self._coordinator.get(project_key)
        assert settled is not None
        return IntegrationResult(
            project_key=project_key,
            pr_number=pr_number,
            candidate_sha=candidate_sha,
            combined_head_sha=combined_head,
            action="already_contained" if already_contained else "integrated",
            reconcile_action=report.action,
            member=member,
            revision=settled.revision,
            pushed=not already_contained,
        )

    def _remove_scratch(self, repo_path: Path, scratch: Path, root: Path) -> None:
        """Remove the scratch worktree, on every path, without ``--force``.

        ``git worktree remove`` is tried first -- never ``--force``, and
        never anything that deletes a path outside git -- exactly as
        every other removal in this repository performs it. A removal
        that fails must never mask the refusal that is the real answer
        for this call, so the fallback is the only pair that can still
        work: delete the throwaway directory and let ``git worktree
        prune`` drop the registration that is now dangling. Both paths
        end by removing the temporary root this method created, and
        nothing here can touch a path it did not create.
        """

        try:
            self._worktrees.worktree_remove(repo_path, scratch)
        except GitError:
            shutil.rmtree(scratch, ignore_errors=True)
            with suppress(GitError):
                self._worktrees.worktree_prune(repo_path)
        shutil.rmtree(root, ignore_errors=True)
