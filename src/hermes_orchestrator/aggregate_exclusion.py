"""INFRA-445 slice D: ``aggregate-pr exclude``, the lifecycle's clearing command.

A member of an aggregate pull request could enter the lifecycle
(``stack_state='pending'`` at approval, ``'stacked'`` once integrated)
but had no supported way OUT short of landing. A member that conflicts,
or that turns a combined CI run red, pinned the designation: ``finalize``
and ``release`` both count it (``_nonterminal_obligations``), and on a
founder-shape aggregate removing it means force-pushing a Builder's
branch. Diagnosis §8.3 and §9.1 item 7: on the Reviewer-OWNED
integration branch that rewrite is free, so this command exists only for
``authority_kind='integration'`` and refuses a founder designation.

:class:`AggregateExcluder` composes services that already exist:

``aggregate-pr reconcile`` (first, idempotent) ->
``AggregatePrCoordinator.exclusion_plan`` (read-only; every state
refusal) -> the rework pre-flight (read-only) -> the combined head
REBUILT from the seed plus every remaining ``'stacked'`` member, each a
``git merge --no-ff`` of its exact sha in a detached scratch worktree
(read-only as far as any durable store is concerned) -> ONE transaction:
``AggregatePrCoordinator.exclude_in`` (ledger ``'excluded'``, mirror
NULL, the rebuild journalled as the publication intent, the receipt)
plus ``ReviewService.rework_approved_unmerged_in`` (the EXISTING
INFRA-249 approved-unmerged transition: the Builder's ordinary
correction, the revoked settlement, the lease returned) -> the leased
force-push of the rebuilt head -> ``aggregate-pr reconcile`` again,
which records the new tracked head and advances ``revision`` once.

Every refusal is typed and happens before the transaction, so it writes
nothing and pushes nothing. After the transaction the state is always
recoverable by re-running the identical command: a push that never
landed leaves the journalled rebuild pending (it fences ``prepare``,
``finalize`` and ``release``), and the next run rebuilds and publishes
it; a push that landed but was not recorded is recorded by the opening
``reconcile``.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hermes_orchestrator import command_names
from hermes_orchestrator.aggregate_integration import (
    REMOTE,
    AggregateIntegrationHold,
    AggregateLeaseLost,
    IntegrationAncestry,
    IntegrationWorktrees,
)
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.git import GitError, GitMergeConflict, GitPushRefused
from hermes_orchestrator.merge import (
    AggregateExclusionRefused,
    AggregatePrConflict,
    AggregatePrCoordinator,
    AggregatePrNotDesignated,
    ExclusionPlan,
)
from hermes_orchestrator.verdicts import CorrectionPacket, ReviewVerdict

#: What ``failed_check`` records on ``review.rework_reopened`` for an
#: exclusion, so the reopen names the command that caused it.
EXCLUDE_FAILED_CHECK_PREFIX = "aggregate-pr exclude"


@dataclass(frozen=True, slots=True)
class ExclusionResult:
    """One completed ``aggregate-pr exclude``.

    ``action`` is ``'excluded'`` for the call that recorded the
    exclusion, ``'republished'`` for a replay that published a rebuild a
    crashed run had journalled, and ``'already_excluded'`` for an
    identical replay with nothing left to do.
    """

    project_key: str
    pr_number: int
    candidate_sha: str
    review_id: str
    issue_id: str
    action: str
    reconcile_action: str
    reworked: bool
    correction_id: str | None
    rebuilt_head_sha: str | None
    pushed: bool
    head_sha: str
    revision: int
    remaining_member_shas: tuple[str, ...]
    returned_to_lead: bool
    return_detail: str | None


class AggregateExcluder:
    """``aggregate-pr exclude`` over an integration-authority designation."""

    def __init__(
        self,
        *,
        coordinator: AggregatePrCoordinator,
        reviews: Any,
        database: Database,
        projects: Mapping[str, ProjectConfig],
        git: IntegrationAncestry,
        worktrees: IntegrationWorktrees,
        lead: Any | None = None,
        scratch_root: Path | None = None,
    ) -> None:
        self._coordinator = coordinator
        self._reviews = reviews
        self._database = database
        self._projects = projects
        self._git = git
        self._worktrees = worktrees
        self._lead = lead
        self._scratch_root = scratch_root

    def exclude(
        self,
        project_key: str,
        *,
        pr_number: int,
        candidate_sha: str,
        expected_revision: int,
        reason: str | None = None,
        by: str = "operator",
    ) -> ExclusionResult:
        """Exclude one member, rework it, and rebuild the combined head."""

        project = self._projects.get(project_key)
        if project is None:
            raise AggregatePrConflict(f"unknown project {project_key!r}")
        # The shape is proven BEFORE ``reconcile``, which dispatches on a
        # pull request number and can write: a wrong ``--pr`` or a
        # founder designation is refused with nothing touched.
        designation = self._coordinator.get(project_key)
        if designation is None or designation.state == "closed":
            raise AggregatePrNotDesignated(
                f"project {project_key!r} has no live aggregate PR"
            )
        if designation.pr_number != pr_number:
            raise AggregatePrConflict(
                f"pr_number {pr_number} does not match the designated "
                f"aggregate PR #{designation.pr_number}"
            )
        # ``exclusion_plan`` refuses founder authority by name; asking it
        # here, before reconcile, keeps that refusal zero-write.
        if designation.authority_kind != "integration":
            self._coordinator.exclusion_plan(
                project_key,
                pr_number=pr_number,
                candidate_sha=candidate_sha,
                expected_revision=expected_revision,
            )

        report = self._coordinator.reconcile(project_key)
        # After INFRA-445's founder-shape correction an INCORPORATION
        # intent whose live head is neither of its two is superseded by
        # ``reconcile`` itself (``intent_superseded``), so ``head_drift``
        # here can only be ANOTHER member's pending exclusion rebuild --
        # which only that member's own ``exclude`` replay publishes, and
        # ``report.detail`` already spells that exact invocation.
        if report.action == "unavailable" or (
            report.action == "head_drift"
            and not self._owes_rebuild(project_key, pr_number, candidate_sha)
        ):
            next_step = (
                "Resolve it (aggregate-pr reconcile) and run aggregate-pr "
                "exclude again"
                if report.action == "unavailable"
                else "Re-run the aggregate-pr exclude named above to publish "
                "that rebuild, then run this aggregate-pr exclude again"
            )
            raise AggregateIntegrationHold(
                f"aggregate-pr reconcile reported {report.action}: "
                f"{report.detail}. {next_step}"
            )

        plan = self._coordinator.exclusion_plan(
            project_key,
            pr_number=pr_number,
            candidate_sha=candidate_sha,
            expected_revision=expected_revision,
        )
        if plan.replay and not plan.rebuild_owed:
            return self._result(
                plan, action="already_excluded", report_action=report.action,
                correction_id=None, rebuilt=None, pushed=False,
                returned=False, return_detail=None,
            )
        if plan.needs_rework:
            self._preflight_rework(plan)
        # Critique M2 (lead decision: option b): a pull request closed
        # unmerged can never merge, so the member leaves the ledger with
        # no rebuild and no push; excluding every member and then
        # ``aggregate-pr release`` retires the designation with supported
        # commands only.
        closed = (
            plan.needs_rebuild
            and not plan.replay
            and self._coordinator.integration_pull_closed(project_key, pr_number)
        )

        reason_text = (reason or "").strip() or (
            "removed from the aggregate's combined head"
        )
        root: Path | None = None
        scratch: Path | None = None
        rebuilt: str | None = None
        lease_base = plan.tracked_head
        correction: Any = None
        record: Any = None
        try:
            if plan.needs_rebuild and not closed:
                root = Path(
                    tempfile.mkdtemp(
                        prefix="harness-aggregate-exclude-",
                        dir=(
                            None
                            if self._scratch_root is None
                            else str(self._ensure(self._scratch_root))
                        ),
                    )
                )
                scratch = root / "combined"
                rebuilt, lease_base = self._rebuild(project, plan, scratch)

            record, correction = self._commit(
                plan, rebuilt=rebuilt, reason=reason_text, by=by
            )
            if correction is not None and self._lead is not None:
                self._lead.notify(correction)

            pushed = False
            recorded_action = report.action
            if rebuilt is not None:
                assert scratch is not None
                try:
                    self._worktrees.push_with_lease(
                        scratch,
                        REMOTE,
                        source="HEAD",
                        branch=plan.branch,
                        expected_sha=lease_base,
                    )
                except GitPushRefused as error:
                    raise AggregateLeaseLost(
                        f"member {candidate_sha} is excluded and its rebuild "
                        f"{rebuilt} is journalled, but the push to "
                        f"{plan.branch!r} was refused: {error}. The rebuild "
                        "stays pending (finalize and prepare refuse until it "
                        "lands); run aggregate-pr exclude --project "
                        f"{project_key} --pr {pr_number} --candidate "
                        f"{candidate_sha} again"
                    ) from error
                pushed = True
                recorded = self._coordinator.reconcile(project_key)
                recorded_action = recorded.action
                if recorded.action != "exclusion_completed":
                    raise AggregateIntegrationHold(
                        f"the rebuilt head {rebuilt} was pushed but not yet "
                        f"recorded: aggregate-pr reconcile reported "
                        f"{recorded.action} ({recorded.detail}); run "
                        "aggregate-pr exclude again"
                    )
        finally:
            if scratch is not None and root is not None:
                self._remove_scratch(project.repo_path, scratch, root)

        returned, return_detail = self._return_to_lead(record)
        return self._result(
            plan,
            action="republished" if plan.replay else "excluded",
            report_action=recorded_action,
            correction_id=(
                None if correction is None else str(correction.correction_id)
            ),
            rebuilt=rebuilt,
            pushed=pushed,
            returned=returned,
            return_detail=return_detail,
        )

    # -- steps ----------------------------------------------------------

    def _preflight_rework(self, plan: ExclusionPlan) -> None:
        """The INFRA-249 refusals, read-only, before anything is built.

        ``rework_approved_unmerged_in`` re-proves the journal's absence
        and CASes the settlement inside the transaction; this is the
        zero-write pre-flight so a member that cannot be reworked costs
        no git work at all. There is no live pull-request head check: a
        member's bound pull request is the AGGREGATE, whose head is a
        combined head by design, and the member's own identity is its
        reviewed sha, already matched by the plan.
        """

        settlement = self._database.execute(
            "SELECT state, owner_token, merge_sha FROM merge_settlements "
            "WHERE settlement_id = ?",
            (plan.review_id,),
        ).fetchone()
        if settlement is None:
            raise AggregateExclusionRefused(
                f"review {plan.review_id} has no recorded settlement, so its "
                "approval cannot be reopened for rework"
            )
        if (
            str(settlement["state"]) != "recorded"
            or settlement["owner_token"] is not None
            or settlement["merge_sha"] is not None
        ):
            raise AggregateExclusionRefused(
                f"review {plan.review_id}'s settlement is "
                f"{settlement['state']!r} (claimed or merging); a merge may "
                f"be in flight, so it cannot be excluded now. Run "
                f"{command_names.render('merge-settle')} and retry once the "
                "claim is released"
            )
        effect = self._reviews.merge_effect_state(plan.review_id)
        if effect is not None:
            raise AggregateExclusionRefused(
                f"a merge effect is already journalled for {plan.review_id} "
                f"({effect!r}); a member with a merge attempt cannot be "
                "excluded"
            )

    def _owes_rebuild(
        self, project_key: str, pr_number: int, candidate_sha: str
    ) -> bool:
        """Whether THIS candidate's exclusion rebuild is journalled and
        unpublished: ``reconcile``'s ``head_drift`` is then this command's
        to clear (critique m2), not a hold."""

        row = self._database.execute(
            "SELECT 1 FROM aggregate_pull_requests a JOIN "
            "aggregate_stack_members m ON m.project_key = a.project_key AND "
            "m.pr_number = a.pr_number AND m.candidate_sha = "
            "a.intent_candidate_sha WHERE a.project_key = ? AND "
            "a.pr_number = ? AND a.intent_state = 'pending' AND "
            "a.intent_candidate_sha = ? AND m.state = 'excluded'",
            (project_key, pr_number, candidate_sha),
        ).fetchone()
        return row is not None

    def _rebuild(
        self, project: ProjectConfig, plan: ExclusionPlan, scratch: Path
    ) -> tuple[str, str]:
        """Seed + every remaining member, in stack order; read-only.

        Returns the rebuilt head and the remote tip the push leases on:
        the tracked head, or -- for a replay whose journalled rebuild met
        a live head that is neither the prior nor the rebuilt head
        (critique m2) -- that live head. The pending exclusion intent
        fences ``prepare``, ``integrate``, ``finalize`` and ``release``,
        so no Harness writer produced it; the ledger-proven rebuild
        replaces it under a lease on exactly what was read.
        """

        repo_path = project.repo_path
        try:
            self._git.fetch(repo_path, REMOTE, plan.branch)
            remote_tip = self._git.remote_head(repo_path, REMOTE, plan.branch)
        except GitError as error:
            raise AggregateLeaseLost(
                f"could not read the integration branch {plan.branch!r}: {error}"
            ) from error
        if remote_tip != plan.tracked_head and not plan.rebuild_owed:
            raise AggregateLeaseLost(
                f"the integration branch {plan.branch!r} is at {remote_tip} on "
                f"the remote, not the tracked head {plan.tracked_head}; run "
                "aggregate-pr reconcile, then aggregate-pr exclude again"
            )
        try:
            self._worktrees.worktree_add_detached(repo_path, scratch, plan.seed_sha)
        except GitError as error:
            raise AggregateIntegrationHold(
                f"a scratch worktree at the seed {plan.seed_sha} could not be "
                f"created: {error}. Nothing was written"
            ) from error
        head = plan.seed_sha
        for member in plan.remaining:
            try:
                head = self._worktrees.merge_no_ff(
                    scratch,
                    member.candidate_sha,
                    f"aggregate #{plan.pr_number}: restack {member.issue_id} "
                    f"({member.candidate_sha[:12]}) without "
                    f"{plan.candidate_sha[:12]}",
                )
            except GitMergeConflict as error:
                if plan.replay:
                    # A replay only reaches ``_rebuild`` when
                    # ``rebuild_owed`` is set: ``plan.candidate_sha`` is
                    # ALREADY excluded -- its receipt event is durably
                    # recorded -- and it is the journalled rebuild that
                    # is still pending, not the exclusion itself. Telling
                    # the operator to "exclude <other> first" is wrong
                    # twice over: this candidate needs no excluding
                    # (already done), and -- because ``intent_state`` is
                    # still ``'pending'`` for THIS candidate --
                    # ``_refuse_unexcludable`` refuses a FIRST exclusion of
                    # any other candidate until it clears, so "exclude
                    # <other> first" cannot even be carried out; it just
                    # trades this refusal for that one.
                    #
                    # INFRA-485 item 2: the prior wording told the
                    # operator to re-run "once {member} composes without
                    # it" -- a condition that can never become true on
                    # its own. The rebuild is deterministic from the
                    # committing run's own seed and member set (both
                    # fixed, durable inputs), and that run already
                    # composed these exact members on this exact seed
                    # without conflict -- that is how the exclusion got
                    # committed in the first place. A conflict replaying
                    # the identical rebuild now therefore comes from
                    # THIS worktree or git state (a stale lock, leftover
                    # merge state, a corrupted scratch checkout), not
                    # from the members. Re-running the identical command
                    # clears a transient one; there is no typed
                    # escalation beyond that today (docs/infra-485-
                    # candidate-notes.md, pre-existing gap).
                    raise AggregateExclusionRefused(
                        f"{plan.candidate_sha} is already excluded; its "
                        "rebuild is still pending, not its exclusion. "
                        f"Remaining member {member.candidate_sha} "
                        f"({member.issue_id}) does not compose here: "
                        f"{error}. The committing run already composed "
                        "these exact members on this seed, so this "
                        "conflict comes from this worktree or git state, "
                        "not from the members. Nothing was written; "
                        "re-run the identical `aggregate-pr exclude "
                        f"--candidate {plan.candidate_sha}`. If it "
                        "persists, there is no further typed recovery "
                        "today -- escalate as an environment problem"
                    ) from error
                raise AggregateExclusionRefused(
                    f"remaining member {member.candidate_sha} "
                    f"({member.issue_id}) does not compose on the seed without "
                    f"{plan.candidate_sha}: {error}. Nothing was written; "
                    f"exclude {member.candidate_sha} as well (or first)"
                ) from error
            except GitError as error:
                raise AggregateIntegrationHold(
                    f"the rebuild failed while merging {member.candidate_sha}: "
                    f"{error}. Nothing was written"
                ) from error
        try:
            for sha in plan.excluded_shas:
                if self._git.is_ancestor(repo_path, sha, head):
                    carrier = next(
                        (
                            member
                            for member in plan.remaining
                            if self._git.is_ancestor(
                                repo_path, sha, member.candidate_sha
                            )
                        ),
                        None,
                    )
                    who = (
                        "a remaining member"
                        if carrier is None
                        else f"remaining member {carrier.candidate_sha} "
                        f"({carrier.issue_id})"
                    )
                    if plan.replay and sha == plan.candidate_sha:
                        # Same replay distinction as the merge-conflict
                        # branch above: ``plan.candidate_sha`` is already
                        # excluded, and it is the pending rebuild that
                        # cannot leave it out, not the exclusion that
                        # still needs doing. The pending intent for this
                        # sha refuses a first exclusion of ``who`` too
                        # (``_refuse_unexcludable``).
                        #
                        # INFRA-485 item 2: same fix as the merge-conflict
                        # branch above -- "once {who} no longer carries
                        # it" can never become true by itself: the
                        # committing run already proved this exact
                        # ancestry composed cleanly on this seed and
                        # member set, so ``who`` carrying ``sha`` again
                        # on a replay is this worktree or git state, not
                        # the members. Re-run the identical command; no
                        # further typed escalation exists today.
                        raise AggregateExclusionRefused(
                            f"{sha} is already excluded; its rebuild is "
                            f"still pending, not its exclusion. {who} "
                            "contains it in its own history here, so no "
                            "rebuild can leave it out. The committing run "
                            "already composed these exact members on this "
                            "seed, so this comes from this worktree or "
                            "git state, not from the members. Nothing was "
                            "written; re-run the identical `aggregate-pr "
                            f"exclude --candidate {sha}`. If it persists, "
                            "there is no further typed recovery today -- "
                            "escalate as an environment problem"
                        )
                    raise AggregateExclusionRefused(
                        f"{who} contains the excluded candidate {sha} in its "
                        "own history, so no rebuild can leave it out. Nothing "
                        "was written; exclude that member as well (or first)"
                    )
        except GitError as error:
            raise AggregateIntegrationHold(
                f"could not prove the rebuilt head {head} leaves out the "
                f"excluded members: {error}. Nothing was written"
            ) from error
        return head, remote_tip

    def _commit(
        self, plan: ExclusionPlan, *, rebuilt: str | None, reason: str, by: str
    ) -> tuple[Any, Any]:
        """The ONE transaction: ledger + mirror + intent + receipt + rework."""

        from hermes_orchestrator.reviews import ReworkSettlementBlocked
        from hermes_orchestrator.role_packages import ProvenanceIncomplete
        from hermes_orchestrator.settlement import SettlementConflict

        record: Any = None
        correction: Any = None
        try:
            with self._database.transaction() as connection:
                if plan.replay:
                    assert rebuilt is not None
                    self._coordinator.rejournal_exclusion_in(
                        connection, plan, rebuilt_head_sha=rebuilt
                    )
                    return None, None
                self._coordinator.exclude_in(
                    connection, plan, rebuilt_head_sha=rebuilt, reason=reason,
                    by=by,
                )
                if plan.needs_rework:
                    record, correction = self._reviews.rework_approved_unmerged_in(
                        connection,
                        plan.review_id,
                        plan.issue_id,
                        self._verdict(plan, reason),
                        failed_check=(
                            f"{EXCLUDE_FAILED_CHECK_PREFIX} #{plan.pr_number}"
                        ),
                    )
        except (
            ValueError,
            SettlementConflict,
            ReworkSettlementBlocked,
            ProvenanceIncomplete,
        ) as error:
            raise AggregateExclusionRefused(
                f"the exclusion of {plan.candidate_sha} was refused and rolled "
                f"back, nothing was written or pushed: {error}"
            ) from error
        return record, correction

    @staticmethod
    def _verdict(plan: ExclusionPlan, reason: str) -> ReviewVerdict:
        """The Builder's correction: an ordinary one-packet verdict."""

        packet = CorrectionPacket(
            severity="Important",
            repository=plan.repository,
            branch=plan.review_branch,
            pr_number=plan.review_pr_number,
            reviewed_sha=plan.candidate_sha,
            evidence=(
                f"aggregate-pr exclude removed candidate {plan.candidate_sha} "
                f"from aggregate pull request #{plan.pr_number}: {reason}"
            ),
            acceptance_criterion=(
                "The candidate composes with the aggregate's current combined "
                "head and its combined CI run is green."
            ),
            required_correction=(
                "Rebuild this change on the current integration branch, "
                "resolve whatever made it conflict or fail in the combined "
                "run, and resubmit it as a new candidate; the other members "
                "continue without it."
            ),
            required_tests=(
                "the candidate's own verification, re-run on the rebuilt "
                "candidate",
                "the aggregate's combined CI run once the resubmitted "
                "candidate is integrated again",
            ),
        )
        return ReviewVerdict(
            verdict="corrections_required",
            repository=plan.repository,
            branch=plan.review_branch,
            pr_number=plan.review_pr_number,
            reviewed_sha=plan.candidate_sha,
            packets=(packet,),
        )

    def _return_to_lead(self, record: Any) -> tuple[bool, str | None]:
        """The post-commit return, exactly as the rework path runs it.

        ``rework_approved_unmerged_in`` journalled ``review.return_pending``
        in the committed transaction, so a failure here is never lost:
        ``reconcile_pending_returns`` (``hermes merge-settle``, and every
        daemon pass) replays it. It is therefore reported, not raised --
        the exclusion itself is complete.
        """

        if record is None:
            return False, None
        try:
            asyncio.run(self._reviews.return_corrections_to_lead(record))
        except Exception as error:  # journalled; replayed by merge-settle
            cmd = command_names.render("merge-settle", "--project", record.project_key)
            return False, (
                f"the return to the lead is journalled but did not run now "
                f"({error}); {cmd} replays it"
            )
        return True, None

    def _result(
        self,
        plan: ExclusionPlan,
        *,
        action: str,
        report_action: str,
        correction_id: str | None,
        rebuilt: str | None,
        pushed: bool,
        returned: bool,
        return_detail: str | None,
    ) -> ExclusionResult:
        current = self._coordinator.get(plan.project_key)
        assert current is not None
        return ExclusionResult(
            project_key=plan.project_key,
            pr_number=plan.pr_number,
            candidate_sha=plan.candidate_sha,
            review_id=plan.review_id,
            issue_id=plan.issue_id,
            action=action,
            reconcile_action=report_action,
            reworked=action == "excluded" and plan.needs_rework,
            correction_id=correction_id,
            rebuilt_head_sha=rebuilt,
            pushed=pushed,
            head_sha=current.head_sha,
            revision=current.revision,
            remaining_member_shas=tuple(
                member.candidate_sha for member in plan.remaining
            ),
            returned_to_lead=returned,
            return_detail=return_detail,
        )

    @staticmethod
    def _ensure(path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _remove_scratch(self, repo_path: Path, scratch: Path, root: Path) -> None:
        """Remove the scratch worktree on every path, never ``--force``.

        The same pair ``AggregateIntegrator`` uses: ``git worktree remove``
        first, and only if that fails delete the throwaway directory and
        prune the dangling registration.
        """

        if scratch.exists():
            try:
                self._worktrees.worktree_remove(repo_path, scratch)
            except GitError:
                shutil.rmtree(scratch, ignore_errors=True)
                with suppress(GitError):
                    self._worktrees.worktree_prune(repo_path)
        shutil.rmtree(root, ignore_errors=True)
