"""INFRA-249 (Reviewer CI custody, A2): the periodic CI reconciliation tick.

Part A gives the Reviewer (Sol) custody of a merged candidate through CI
green: under CI policy 'circleci', a proven merge no longer settles (the
``review.settled`` receipt and the worktree lease return) at merge time --
it settles only once the merged head's CircleCI outcome resolves, either
directly or through exactly one reviewer-repair correction step (see
``reviews.ReviewService.settle_ci_outcomes`` and
``ci_window.CiWindow.bind_reviewer_repair_in``).

This module is the periodic, bounded, idempotent tick that DRIVES that
resolution forward for every configured project, once per cadence:

1. reconcile the project's unresolved merged items against CircleCI
   (:meth:`CiWindow.reconcile_at_intake` -- at most one CI query per
   still-unresolved item; a durably stored failure short-circuits with
   zero CI calls, exactly as it does at candidate intake);
2. settle every review whose ledger now shows a resolved outcome
   (:meth:`ReviewService.settle_ci_outcomes`);
3. register a CI-repair wake -- addressed to Sol's own reviewer thread,
   never Fable -- for every failed item that does not already have one;
4. attempt delivery of every still-pending repair wake.

Every step reads and writes only already-durable state and is safe to
run more than once for the same outcome: a tick that finds nothing new
writes nothing at all. CircleCI is consulted at a bounded, periodic
boundary here -- never polled in a loop, never waited on.

INFRA-446 adds one step BEFORE (1), and this tick is therefore also the
supported way to resolve a merge recorded as failed when its workflow
was only ever CANCELLED: every ``failed`` row whose recorded reason
names a cancellation is re-read against its live authorities and, on a
proven success, resolved together with any Builder escalation it caused
(:meth:`ReviewService.reclassify_stopped_ci_failure`). It runs first
because a stored failure short-circuits (1) with zero CI calls, so a
false failure left in place would hold the project's every other merged
item unreconciled for another whole tick. A project with no
cancelled-shaped failed row pays one local query and asks no provider.

Deliberately decoupled from the concrete CI-repair wake store
(``codex_merger.CodexMerger``, owned and evolved concurrently as
INFRA-249's A3 slice) through the two narrow local protocols below --
:class:`CiRepairPort` and :class:`CiRepairDeliveryPort`. This module
never imports ``codex_merger`` or ``codex_queue``.

INFRA-340 (same-SHA retry regression): a project declared CI policy
'none' also has its OWN unresolved merged items in the same
``CiWindow`` -- ``CiWindow.record_merge`` records them regardless of
policy -- and ``CiWindow._reconcile`` already resolves them durably
with ZERO CircleCI calls when it runs. Before this fix, this module's
ordinary tick skipped a 'none'-policy project outright, so those rows
advanced only when the NEXT candidate for that exact project happened
to be emitted (``CircleCiIntakeGate.validate`` -> ``CiWindow.
reconcile_event``) -- which may never come while the window itself
stays full, stranding an accepted successor behind two healthy,
already-resolvable no-CI merges. :meth:`CiSettlementTick.tick_project`
now reconciles a 'none'-policy project too whenever it has anything
outstanding, so the window frees promptly and the approved candidate
waiting for it (``merger_turns.MERGE_WINDOW_WAITING``) is merged by the
periodic settlement re-drive on its own.
"""

from __future__ import annotations

import dataclasses
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from hermes_orchestrator.ci_window import CiWindow, StoppedFailureRefused
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.reviews import ReviewService
from hermes_orchestrator.verdicts import CorrectionPacket

#: INFRA-384 S4: a failure group that survived this many repairs stops
#: being repaired and goes to the Coordinator.
CI_GROUP_REPAIR_CAP = 2


class CiCoordinatorPort(Protocol):
    """INFRA-384 S4: the Coordinator hold for a capped CI failure
    (``coordinator_actions.CiGroupCapCoordinator``)."""

    def hold(
        self, *, project_key: str, issue_id: str, merge_sha: str, detail: str
    ) -> Any:
        """File or read the hold; the result's ``state`` is ``approved``
        when the Coordinator released it, anything else holds it."""
        ...

    def journal_refusal(
        self, *, project_key: str, merge_sha: str, code: str, clearing: str
    ) -> bool:
        """Journal one deduplicated ``ci_failure_groups.hold_refused``
        event naming ``clearing``; ``False`` when already journaled."""
        ...

    def late_group_notice(
        self, *, project_key: str, issue_id: str, merge_sha: str, detail: str
    ) -> Any:
        """File the notice that a failure the Merger already received
        gained a late root-cause group; custody is unchanged."""
        ...


class CiRepairPort(Protocol):
    """Durable storage for CI-repair wakes addressed to Sol's own thread.

    A narrow LOCAL protocol -- never the concrete ``CodexMerger`` type --
    so this module stays independently testable with a fake and stays
    decoupled from A3's own concurrent evolution of that store.
    """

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
    ) -> object:
        """Idempotently record one pending repair wake; returns the row
        (existing or freshly inserted -- a duplicate call for the same
        ``(project_key, merge_sha)`` must never create a second one).

        INFRA-375 (Sol correction 558fe7f6, PACKET 5): a FRESH
        registration is validated against the exact live failed-item
        identity inside the implementation's own competing-mutation-safe
        write transaction, never against this caller's own
        ``failed_items`` snapshot. When a concurrent successful successor
        or reviewer repair has already corrected that exact identity, the
        returned object is a stable, typed, non-write "stale" result
        instead (``getattr(result, "stale", False)`` is ``True``) -- not
        an exception, and never a registered wake.
        """
        ...

    def pending_ci_repairs(self, project_key: str) -> tuple[object, ...]:
        """Every repair wake for this project still awaiting delivery."""
        ...

    def delivered_ci_repairs(self, project_key: str) -> tuple[object, ...]:
        """Every repair wake for this project currently 'delivered' --
        invoked into SOME reviewer binding, but not yet repaired or
        escalated."""
        ...

    def ci_repair_wake(self, project_key: str, merge_sha: str) -> object | None:
        """The live repair wake for this exact merge sha, if any (any
        state -- used only to decide whether registration is owed)."""
        ...

    def ready_binding(self, project_key: str) -> tuple[str, int] | None:
        """The project's current ready reviewer-channel binding
        (``thread_id``, ``generation``), or ``None`` when there is
        none -- used to decide whether a 'delivered' wake's recorded
        binding has been retired underneath it."""
        ...

    def reopen_ci_repair_for_live_binding(
        self,
        project_key: str,
        merge_sha: str,
        *,
        thread_id: str,
        generation: int,
    ) -> bool:
        """Transfer a 'delivered' wake whose recorded binding is no
        longer the live ready reviewer channel back to 'pending' against
        the supplied live binding, so it is delivered exactly once more.
        ``False`` -- no write -- for any other state, or when the wake's
        recorded binding already equals the supplied live one."""
        ...

    def retire_ci_repair(
        self, project_key: str, merge_sha: str, *, reason: str
    ) -> bool:
        """CAS a 'pending' or 'delivered' wake to 'retired': its failure
        is no longer actionable (resolved, corrected by a successor, or
        repaired outside this store's own delivery path). ``False`` --
        no write -- for any other current state."""
        ...

    def mark_ci_repair_escalated_in(
        self,
        connection: Any,
        project_key: str,
        merge_sha: str,
        *,
        reason: str,
        undelivered_only: bool = False,
    ) -> bool:
        """CAS a wake to 'escalated' on the caller's connection (the
        ``ci-repair-escalate`` handoff). INFRA-384 S3: with
        ``undelivered_only`` only a 'pending' wake that was never claimed
        or dispatched qualifies. ``False`` -- no write -- otherwise."""
        ...


class CiRepairDeliveryPort(Protocol):
    """Deliver one pending CI-repair wake into Sol's ready reviewer thread."""

    async def deliver_ci_repair(self, project_key: str, wake: object) -> object:
        """Attempt delivery; the result carries ``.delivered: bool`` and
        ``.reason: str`` -- a not-ready channel returns ``delivered=False``
        without raising, leaving the wake pending for a later tick."""
        ...


@dataclass(frozen=True, slots=True)
class CiSettlementReport:
    """The bounded outcome of one project's CI settlement tick step."""

    project_key: str
    resolved: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    settled_reviews: tuple[str, ...] = ()
    #: CI-resolved reviews that could NOT be settled, each with the explicit
    #: reason (a missing receipt sink or seat, a receipt write failure).
    blocked_reviews: tuple[tuple[str, str], ...] = ()
    registered_repairs: tuple[str, ...] = ()
    #: INFRA-578: ``(merge_sha, base_merge_sha)`` for every failed merge
    #: whose failure groups the red base's live repair (its Builder
    #: correction, or its Merger CI_REPAIR wake) already owns
    #: (``CiWindow.cover_by_red_base``). No wake, packet or correction was
    #: raised for it; a merge that also failed new jobs is registered in
    #: ``registered_repairs`` for those jobs only.
    covered_by_red_base: tuple[tuple[str, str], ...] = ()
    #: INFRA-578 packet 2(a): ``corrected`` red heads moved back to
    #: ``failed`` because their admitted rework's lineage ended without a
    #: fix (``CiWindow.reopen_dead_rework_failures``). Each registers or
    #: re-arms exactly one Merger repair in the same pass.
    reopened_failures: tuple[str, ...] = ()
    delivered_repairs: tuple[str, ...] = ()
    #: Wakes CASed 'pending'/'delivered' -> 'retired' this pass: their
    #: merge sha is no longer among the project's ``failed_items`` --
    #: resolved, corrected by a successful successor, or reviewer-
    #: repaired outside this tick's own delivery path. Never dispatched.
    retired_repairs: tuple[str, ...] = ()
    #: 'delivered' wakes CASed back to 'pending' this pass because their
    #: recorded binding was no longer the project's live ready reviewer
    #: channel -- the outstanding repair context was transferred to the
    #: CURRENT binding for one more delivery.
    reopened_repairs: tuple[str, ...] = ()
    #: INFRA-333: every ``(merge_sha, provider, sanitized_message)`` a
    #: required-authority read error was observed for this pass (see
    #: ``ci_window.IntakeDecision.observation_errors``) -- surfaced here,
    #: unchanged, so ``ci-settle --json`` shows exactly why an item that
    #: looks merely unresolved has actually been failing to observe.
    observation_errors: tuple[tuple[str, str, str], ...] = ()
    #: INFRA-446: every ``failed`` row this pass re-classified as
    #: resolved because its only non-success workflow was CANCELLED and a
    #: fresh authority read proved no job in it failed. The ledger row,
    #: any Builder escalation it caused, and that escalation's
    #: ``ci_failure`` correction all settled in one transaction.
    reclassified_failures: tuple[str, ...] = ()
    #: The ``(merge_sha, code)`` of every cancelled-shaped row this pass
    #: declined to re-classify or restore -- the fresh verdict still
    #: failed, an authority could not be read, the retained packet does
    #: not prove a cancellation, or an escalation could not be proven.
    #: Each left ZERO writes behind; the row keeps its state and the
    #: ordinary repair path owns it, unchanged.
    reclassification_refusals: tuple[tuple[str, str], ...] = ()
    #: INFRA-446 critique F2: every already-``corrected`` merge sha whose
    #: Builder escalation this pass undid. Their ledger rows were already
    #: cleared by a newer head on the integration branch
    #: (``_supersede_failure_with_newer_head``) and are NOT touched here;
    #: what is restored is the ``qa_rejected`` review, its issue and the
    #: outstanding ``ci_failure`` correction the false failure raised.
    restored_escalations: tuple[str, ...] = ()
    #: INFRA-470: outstanding ``ci_failure`` corrections this pass retired
    #: with reason ``issue_terminal``, because their issue is already
    #: ``done`` and no merge that escalated it is still ``failed``.
    retired_corrections: tuple[str, ...] = ()
    #: ``(correction_id, code)`` for every such correction this pass kept:
    #: ``ci_failure_current`` (a merge that escalated the issue is still
    #: ``failed``; clears itself once a newer head supersedes it) or
    #: ``competing_mutation``. Zero writes for each.
    correction_holds: tuple[tuple[str, str], ...] = ()
    #: INFRA-601: ``ci_failure`` corrections folded into a red-base repair
    #: (``red_run.red_base_folds``) that this pass settled
    #: ``red_base_repaired`` because the run's head landed green.
    settled_folded_corrections: tuple[str, ...] = ()
    #: ``(correction_id, code)`` for every such fold this pass refused to
    #: settle (a typed ``StoppedFailureRefused`` code or
    #: ``competing_mutation``). Zero writes for each.
    folded_settlement_refusals: tuple[tuple[str, str], ...] = ()
    #: INFRA-384 S3: failed merges this pass handed to the Builder instead
    #: of the Merger -- two or more root-cause groups, or a group that
    #: survived one Merger repair -- each as one ``ci_failure`` correction.
    builder_routes: tuple[str, ...] = ()
    #: ``(merge_sha, code)`` for every such route the escalation refused.
    #: Zero writes; the wake is withheld from the Merger's delivery THIS
    #: pass too (the routing decision it was refused was a decision to
    #: keep it off the Merger), retried on the Builder route next tick,
    #: and the refusal is journaled once per ``(merge_sha, code)`` naming
    #: ``ci-repair-escalate`` as the manual handoff.
    builder_route_refusals: tuple[tuple[str, str], ...] = ()
    #: INFRA-384 S4: ``(merge_sha, hold_state, decision_id)`` for every
    #: failure held because a group survived ``CI_GROUP_REPAIR_CAP``
    #: repairs. A held wake is routed to neither the Merger nor the
    #: Builder until the Coordinator approves the decision.
    coordinator_holds: tuple[tuple[str, str, str | None], ...] = ()
    #: INFRA-384 S4: failed merges whose stored failure took in a late
    #: authority result this pass (new groups, or a pending authority
    #: settled).
    late_failures: tuple[str, ...] = ()
    #: INFRA-384 critique finding 2: ``(merge_sha, state, decision_id)``
    #: for every failure the Merger had already received that gained a
    #: late root-cause group this pass. The wake stays with the Merger;
    #: the Coordinator is told through a ``coordinator_action`` notice.
    late_group_notices: tuple[tuple[str, str, str | None], ...] = ()
    #: INFRA-384: ``(correction_id, group_key)`` for every CI failure
    #: group rework packet this pass planned in its own isolated checkout
    #: (materialized first, then planned in its own transaction).
    group_packets_planned: tuple[tuple[str, str], ...] = ()
    #: ``(correction_id, group_key, code)`` for every owed group this pass
    #: could not plan: ``rework_group_base_missing`` (the lane names no
    #: branch to start the checkout from), ``group_checkout_failed``
    #: (materializing the checkout raised) or the planner's own typed
    #: refusal. Zero packet writes for each; each is journaled once per
    #: ``(correction, group, code)``; the next pass retries.
    group_checkout_refusals: tuple[tuple[str, str, str], ...] = ()
    #: INFRA-551: what the post-merge A/B runner did this pass
    #: (``post_merge_ab.PostMergeAbStep``); ``None`` when the project
    #: declares no ``post_merge_ab`` or the runner is not composed.
    post_merge_ab: Any = None
    reason: str | None = None


class CiSettlementTick:
    """Drive every configured 'circleci'-policy project's CI ledger forward.

    Wired next to ``post_merge.PostMergeAdvance.tick`` in the daemon loop,
    at the same cadence and with the same error isolation: a failure
    reconciling or settling one project is caught, reported on that
    project's own :class:`CiSettlementReport`, and never blocks any other
    project's pass.
    """

    def __init__(
        self,
        *,
        projects: Mapping[str, ProjectConfig],
        window: CiWindow,
        reviews: ReviewService,
        repairs: CiRepairPort,
        delivery: CiRepairDeliveryPort,
        # INFRA-333: was ``Callable[[str], str]`` returning the bare
        # ``"circleci"``/``"none"`` policy string. Now the SAME callable
        # ``CiWindow`` itself takes -- either that legacy string, or the
        # full ``ci_authorities`` tuple -- so this tick's own "declared
        # no-CI project" fast path (below) asks the identical question
        # the window's reconciliation does: any configured authority at
        # all, not "is it circleci specifically".
        ci_policy: Callable[[str], Any],
        now: Callable[[], datetime] | None = None,
        coordinator: CiCoordinatorPort | None = None,
        post_merge_ab: Any = None,
    ) -> None:
        self._coordinator = coordinator
        # INFRA-551: the post-merge A/B runner
        # (``post_merge_ab.PostMergeAbRunner``); ``None`` runs nothing.
        self._post_merge_ab = post_merge_ab
        self._projects = dict(projects)
        self._window = window
        self._reviews = reviews
        self._repairs = repairs
        self._delivery = delivery
        self._ci_policy = ci_policy
        self._now = now or (lambda: datetime.now(UTC))

    async def tick(self) -> tuple[CiSettlementReport, ...]:
        """Run one bounded pass over every configured project; never raises."""

        reports: list[CiSettlementReport] = []
        for project_key in self._projects:
            try:
                reports.append(await self.tick_project(project_key))
            except Exception as error:
                print(
                    "ci settlement: tick failed for "
                    f"{project_key!r}: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                reports.append(
                    CiSettlementReport(
                        project_key=project_key,
                        reason=f"tick failed: {type(error).__name__}: {error}",
                    )
                )
        return tuple(reports)

    async def tick_project(self, project_key: str) -> CiSettlementReport:
        """Run one bounded, idempotent CI settlement pass for one project.

        INFRA-551: the post-merge A/B step runs FIRST, so a regression it
        records (the merge's ledger row moved to ``failed``) is registered
        for CI repair by this same pass. It is fail-soft: an A/B problem
        never stops the settlement pass.
        """

        ab_step = None
        if self._post_merge_ab is not None:
            try:
                ab_step = self._post_merge_ab.step(project_key)
            except Exception as error:
                print(
                    "ci settlement: post-merge A/B step failed for "
                    f"{project_key!r}: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
        report = await self._tick_project_ledger(project_key)
        if ab_step is None:
            return report
        # A regression counts as routed only once its CI repair wake is
        # really registered (the ledger pass above; a newer head proven
        # to fix it may instead have superseded it, or the pass may have
        # failed soft and the next tick registers it).
        routed = tuple(
            merge_sha
            for merge_sha in getattr(ab_step, "failure_recorded", ())
            if self._repairs.ci_repair_wake(project_key, merge_sha) is not None
        )
        return dataclasses.replace(
            report, post_merge_ab=dataclasses.replace(ab_step, routed=routed)
        )

    async def _tick_project_ledger(self, project_key: str) -> CiSettlementReport:
        """The CI ledger pass of :meth:`tick_project`."""

        # INFRA-288, Sol correction 23a25779 packet 4: the stacked-candidate
        # reconciliation rides this periodic production cadence as well as
        # the ``resume_settlements`` recovery boundary, so a crash between
        # the aggregate PR's founding merge and its stacked-member
        # settlement tail converges on its own within one tick instead of
        # waiting for the next startup or intake boundary. Idempotent and
        # free for every project with no aggregate designation, and
        # deliberately fail-soft: a reconciliation problem never stops the
        # CI settlement pass this tick exists for.
        try:
            await self._reviews.reconcile_stacked_candidates(project_key)
        except Exception as error:  # pragma: no cover - defensive
            print(
                "ci settlement: stacked-candidate reconciliation failed for "
                f"{project_key!r}: {type(error).__name__}: {error}",
                file=sys.stderr,
            )
        # INFRA-578 packet 2(a): a red head whose admitted rework died is
        # ``failed`` again before anything reads the failed items, so this
        # same pass registers (or re-arms) its one repair.
        try:
            failures_reopened = self._window.reopen_dead_rework_failures(project_key)
        except Exception as error:  # pragma: no cover - defensive
            print(
                "ci settlement: dead-rework re-open failed for "
                f"{project_key!r}: {type(error).__name__}: {error}",
                file=sys.stderr,
            )
            failures_reopened = ()
        outstanding = bool(self._window.unresolved_items(project_key)) or bool(
            self._window.failed_items(project_key)
        )
        # INFRA-333: ``ci_policy`` returns EITHER form ``CiWindow`` itself
        # accepts -- the legacy bare string ("circleci"/"none") every
        # existing test double still passes, or the full
        # ``ci_authorities`` tuple. ``has_any_authority`` is true for a
        # project with at least one configured authority, in either
        # vocabulary; only a project with none at all (legacy "none", or
        # an empty tuple) takes the shortcut below. A project whose ONLY
        # authority is GitHub Actions (``ci_authorities ==
        # ("github_actions",)``) is NOT a no-CI project any more (it was,
        # under the pre-INFRA-333 CircleCI-only string) and now correctly
        # takes the full repair-registration path.
        policy = self._ci_policy(project_key)
        has_any_authority = (
            policy == "circleci" if isinstance(policy, str) else bool(policy)
        )
        if not has_any_authority:
            if not outstanding:
                return CiSettlementReport(
                    project_key=project_key, reason="policy_none"
                )
            # INFRA-340 (same-SHA retry regression): a declared no-CI
            # project's merged items must not sit unresolved waiting for
            # the next candidate's OWN intake-boundary reconciliation --
            # that only happens when a fresh candidate for this exact
            # project is emitted next, which may never come while the
            # window itself stays full. The ordinary periodic tick
            # advances them itself here, with zero CircleCI calls
            # (``CiWindow._reconcile``'s policy 'none' branch), so the
            # unresolved-merge window frees for an accepted successor
            # promptly and the waiting approved candidate is merged by
            # the periodic re-drive -- never a Helper resubmission.
            try:
                decision = self._window.reconcile_at_intake(project_key)
            except Exception as error:
                print(
                    "ci settlement: reconcile_at_intake failed for "
                    f"{project_key!r}: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                return CiSettlementReport(
                    project_key=project_key,
                    reason=(
                        "reconcile_at_intake failed: "
                        f"{type(error).__name__}: {error}"
                    ),
                )
            settlement = self._reviews.settle_ci_outcomes_report(project_key)
            return CiSettlementReport(
                project_key=project_key,
                resolved=decision.resolved,
                settled_reviews=settlement.settled,
                blocked_reviews=settlement.blocked,
                reason=decision.reason or None,
                observation_errors=decision.observation_errors,
            )
        # INFRA-446: BEFORE the reconciliation below, because a stored
        # failure short-circuits ``reconcile_at_intake`` with zero CI
        # calls -- a false failure left in place would hold this project's
        # every other merged item unreconciled for another whole tick.
        # Free when the project has no cancelled-shaped failed row: the
        # candidate filter is one local query and asks no provider.
        # INFRA-470: a Done issue's leftover ci_failure corrections retire
        # first, so a done issue's escalation is never re-offered to the
        # INFRA-446 restore below (which refuses it every tick).
        retired_corrections, correction_holds = self._retire_terminal_corrections(
            project_key
        )
        # INFRA-601: a closed red run's folded corrections settle with it.
        folded_settled, folded_refusals = self._settle_folded_red_base(
            project_key
        )
        reclassified, restored, refusals = self._reclassify_stopped_failures(
            project_key
        )
        if not outstanding:
            # Nothing left to ask CI about -- but a review whose ledger
            # row already resolved (this tick, or an earlier intake
            # reconciliation) may still owe its CI settlement, and that
            # settlement is local. Settle it explicitly here rather than
            # returning early past it. A repair wake registered for a
            # failure that has since resolved, been corrected by a
            # successor, or been reviewer-repaired owes retirement too --
            # this is the ONLY pass such a wake sees once the window has
            # nothing left outstanding for the project, so it must not be
            # skipped past here (Reviewer packet 1(c)).
            settlement = self._reviews.settle_ci_outcomes_report(project_key)
            retired = self._retire_non_actionable_repairs(project_key, frozenset())
            reopened = self._transfer_delivered_repairs(project_key)
            return CiSettlementReport(
                project_key=project_key,
                settled_reviews=settlement.settled,
                blocked_reviews=settlement.blocked,
                retired_repairs=retired,
                reopened_repairs=reopened,
                reclassified_failures=reclassified,
                reclassification_refusals=refusals,
                restored_escalations=restored,
                retired_corrections=retired_corrections,
                correction_holds=correction_holds,
                settled_folded_corrections=folded_settled,
                folded_settlement_refusals=folded_refusals,
                reason="no_outstanding_ci_items",
            )
        try:
            decision = self._window.reconcile_at_intake(project_key)
        except Exception as error:
            print(
                "ci settlement: reconcile_at_intake failed for "
                f"{project_key!r}: {type(error).__name__}: {error}",
                file=sys.stderr,
            )
            return CiSettlementReport(
                project_key=project_key,
                reclassified_failures=reclassified,
                reclassification_refusals=refusals,
                restored_escalations=restored,
                retired_corrections=retired_corrections,
                correction_holds=correction_holds,
                settled_folded_corrections=folded_settled,
                folded_settlement_refusals=folded_refusals,
                reason=(
                    "reconcile_at_intake failed: "
                    f"{type(error).__name__}: {error}"
                ),
            )
        # INFRA-601 (correction 62e69fab, packet 2): the reconciliation
        # above may have just recorded the green head that closes a red
        # run. A closed run's folds are no longer parked by the graph, so
        # they settle in this SAME tick rather than standing dispatchable
        # until the next one -- and before the CI-outcome settlement below,
        # so the reviews they restore to ``merged`` settle this tick too.
        # Idempotent: the early call's settled folds are no longer folds,
        # and a refusal repeated here is reported once.
        late_settled, late_refusals = self._settle_folded_red_base(project_key)
        folded_settled = (*folded_settled, *late_settled)
        folded_refusals = tuple(dict.fromkeys((*folded_refusals, *late_refusals)))
        settlement = self._reviews.settle_ci_outcomes_report(project_key)
        settled_reviews = settlement.settled
        late_outcomes = self._reconcile_late_failures(project_key)
        late_failures = tuple(
            str(getattr(outcome, "merge_sha", outcome)) for outcome in late_outcomes
        )
        late_group_notices = self._late_group_notices(project_key, late_outcomes)
        failed_items = self._window.failed_items(project_key)
        failed_shas = frozenset(item.merge_sha for item in failed_items)
        # INFRA-578 packet 4: red-base coverage is derived BEFORE any wake
        # is retired. A Merger-routed base's row is ``corrected`` by the
        # first later merge (``successful_successor``), so its wake is no
        # longer among ``failed_shas``; while a covered failed row names
        # that wake as its owner, the wake stays in the Merger's custody.
        coverages: dict[str, Any] = {}
        for item in failed_items:
            if self._repairs.ci_repair_wake(project_key, item.merge_sha) is None:
                coverages[item.merge_sha] = self._red_base_coverage(
                    project_key, item.merge_sha
                )
        owned_wakes = self._window.repair_wake_owner_shas(project_key)
        # Retire before transferring or registering anything: a wake
        # whose failure is no longer actionable must never receive a
        # transferred binding or a fresh delivery.
        retired = self._retire_non_actionable_repairs(
            project_key, failed_shas | owned_wakes
        )
        reopened = self._transfer_delivered_repairs(project_key)
        registered: list[str] = []
        covered_by_red_base: list[tuple[str, str]] = []
        for item in failed_items:
            if item.merge_sha not in coverages:
                rearmed = self._rearm_reopened_repair(project_key, item.merge_sha)
                if rearmed:
                    registered.append(item.merge_sha)
                continue
            if self._repairs.ci_repair_wake(project_key, item.merge_sha) is not None:
                continue
            coverage = coverages[item.merge_sha]
            if coverage is not None:
                if coverage.code == "competing_mutation":
                    # The stored failure changed under the coverage write;
                    # zero writes, re-derived next tick.
                    continue
                if coverage.fully_covered:
                    covered_by_red_base.append(
                        (item.merge_sha, str(coverage.base_merge_sha))
                    )
                    continue
            packet = self._window.failure_packet(project_key, item.merge_sha)
            if packet is None:
                # A 'failed' row with no stored packet is a malformed
                # ledger state this tick cannot repair; skip it rather
                # than register a wake with no evidence to report.
                continue
            result = self._repairs.register_ci_repair(
                project_key,
                merge_sha=item.merge_sha,
                repository=item.repository,
                pr_number=item.pr_number,
                candidate_branch=item.candidate_branch,
                candidate_sha=item.candidate_sha,
                packet=packet,
            )
            if getattr(result, "stale", False):
                # INFRA-375 (Sol correction 558fe7f6, PACKET 5): this
                # exact merge sha stopped being the live failed item
                # between the ``failed_items`` snapshot above and the
                # registration's own compare-and-set -- a concurrent
                # successful successor or reviewer repair corrected it
                # first. Non-actionable: no wake was written, so there is
                # nothing to deliver or retire for it this pass.
                continue
            registered.append(item.merge_sha)
        (
            builder_routes,
            builder_route_refusals,
            coordinator_holds,
        ) = await self._route_to_builder(project_key, failed_shas)
        (
            group_packets_planned,
            group_checkout_refusals,
        ) = await self._plan_group_checkouts(project_key)
        # INFRA-384 S3 critique finding 3: a wake ``_route_to_builder``
        # selected for the Builder (two-plus groups, a survived repair,
        # or an approved coordinator hold) but whose escalation raised
        # is withheld from the Merger's delivery here too, the SAME pass
        # -- not only a still-open (unapproved) coordinator hold -- so a
        # transient escalation failure cannot permanently reverse the
        # routing decision by letting the Merger claim the wake and bind
        # its thread_id before the Builder route retries next tick.
        held = frozenset(
            merge_sha for merge_sha, _, _ in coordinator_holds
        ) | frozenset(merge_sha for merge_sha, _ in builder_route_refusals)
        delivered: list[str] = []
        for wake in self._repairs.pending_ci_repairs(project_key):
            merge_sha = getattr(wake, "merge_sha", None)
            if merge_sha in held:
                continue
            try:
                result = await self._delivery.deliver_ci_repair(project_key, wake)
            except Exception as error:
                print(
                    "ci settlement: repair delivery failed for "
                    f"{project_key!r} {merge_sha!r}: "
                    f"{type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                continue
            if getattr(result, "delivered", False) and merge_sha is not None:
                delivered.append(str(merge_sha))
        return CiSettlementReport(
            project_key=project_key,
            resolved=decision.resolved,
            failed=tuple(item.merge_sha for item in failed_items),
            settled_reviews=settled_reviews,
            blocked_reviews=settlement.blocked,
            registered_repairs=tuple(registered),
            reopened_failures=failures_reopened,
            covered_by_red_base=tuple(covered_by_red_base),
            delivered_repairs=tuple(delivered),
            retired_repairs=retired,
            reopened_repairs=reopened,
            reclassified_failures=reclassified,
            reclassification_refusals=refusals,
            restored_escalations=restored,
            retired_corrections=retired_corrections,
            correction_holds=correction_holds,
            settled_folded_corrections=folded_settled,
            folded_settlement_refusals=folded_refusals,
            builder_routes=builder_routes,
            builder_route_refusals=builder_route_refusals,
            coordinator_holds=coordinator_holds,
            late_failures=late_failures,
            late_group_notices=late_group_notices,
            group_packets_planned=group_packets_planned,
            group_checkout_refusals=group_checkout_refusals,
            reason=decision.reason or None,
            observation_errors=decision.observation_errors,
        )

    async def _plan_group_checkouts(
        self, project_key: str
    ) -> tuple[tuple[tuple[str, str], ...], tuple[tuple[str, str, str], ...]]:
        """INFRA-384: plan every owed CI failure group's rework packet in
        its isolated checkout. INFRA-585: that checkout is ONE per
        correction, shared by all its groups.

        INFRA-585 correction 9c01fce3 packet 4: the tick creates NO
        checkout. It plans the packet with the identity the checkout will
        have (pre-minted from the project and the deterministic path);
        the first reservation of a group packet creates the checkout
        (``scratch_worktrees.GroupCheckoutProvisioner``) and every later
        group of the correction reuses it. Runs after
        :meth:`_route_to_builder` because the correction id (and so the
        checkout path) is minted inside the route's transaction. A group
        whose base cannot be named or whose plan is refused plans nothing
        (zero packet writes), is journaled once per ``(correction, group,
        code)`` for the lead, and is retried next pass; a replay finds
        the packet and owes nothing. ``()`` when no scratch root is wired
        (``owed_ci_group_checkouts`` owes nothing then)."""

        planned: list[tuple[str, str]] = []
        refused: list[tuple[str, str, str]] = []

        def refuse(correction_id: str, key: str, code: str, detail: str) -> None:
            refused.append((correction_id, key, code))
            try:
                self._reviews.journal_ci_group_refusal(
                    correction_id, key, code, detail
                )
            except Exception as error:
                print(
                    "ci settlement: could not journal group refusal for "
                    f"{project_key!r} correction {correction_id!r} group "
                    f"{key!r}: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )

        for correction_id, entries in self._reviews.owed_ci_group_checkouts(
            project_key
        ):
            ready: list[dict[str, Any]] = []
            for group, checkout, refusal in entries:
                key = str(group["group_key"])
                if checkout is None:
                    code, detail = refusal or ("group_checkout_failed", "")
                    refuse(correction_id, key, code, detail)
                    continue
                ready.append(group)
            if not ready:
                continue
            try:
                plans = self._reviews.plan_ci_group_packets(
                    correction_id, tuple(ready)
                )
            except Exception as error:
                detail = f"{type(error).__name__}: {error}"
                print(
                    "ci settlement: group packet planning failed for "
                    f"{project_key!r} correction {correction_id!r}: {detail}",
                    file=sys.stderr,
                )
                for group in ready:
                    refuse(
                        correction_id,
                        str(group["group_key"]),
                        "group_plan_failed",
                        detail,
                    )
                continue
            for item in plans:
                key = str(item.packet_id).rsplit(":", 1)[-1]
                if item.refusal is not None:
                    refuse(
                        correction_id, key, str(item.refusal), str(item.detail or "")
                    )
                elif item.planned and not item.replayed:
                    planned.append((correction_id, key))
        return tuple(planned), tuple(refused)

    async def _route_to_builder(
        self, project_key: str, failed_shas: frozenset[str]
    ) -> tuple[
        tuple[str, ...],
        tuple[tuple[str, str], ...],
        tuple[tuple[str, str, str | None], ...],
    ]:
        """INFRA-384 S3: hand grouped CI failures to the Builder.

        Only a wake the Merger never received (``pending``, unclaimed,
        undispatched, never bound to a Merger thread) for a still-``failed``
        merge is considered. It goes to the Builder when its failure has
        two or more root-cause groups, or when a group survived the Merger
        repair it is the merge of;
        every other wake keeps today's Merger routine repair. The route is
        ``ci-repair-escalate``'s own transaction (review CAS, correction,
        lease return, wake CAS), so a replay or a second tick finds the
        wake ``escalated`` and routes nothing. A refusal leaves zero
        writes; the wake keeps whatever custody it already durably had --
        the Merger never held it in the first place (a wake this method
        even considers has no ``thread_id``) -- but it is withheld from
        the Merger's OWN delivery for the REST of this same tick pass
        too (see the caller's ``held`` set), because a transient
        escalation failure (a lost review CAS, a missing wake, a lease
        race) must not let the Merger claim and bind a wake that this
        method just decided belongs to the Builder. The refusal is
        journaled once per ``(merge_sha, code)`` (:meth:`
        _journal_route_refusal`) naming ``ci-repair-escalate`` as the
        manual handoff, and the next tick retries the Builder route from
        scratch.

        INFRA-384 S4: when a group survived ``CI_GROUP_REPAIR_CAP``
        repairs and a Coordinator port is wired, the wake is HELD (not
        routed, not delivered) behind one ``coordinator_action`` decision
        until the Coordinator approves it; an approved hold routes to the
        Builder as before, and the SAME refuse-and-withhold behavior
        above applies if that approved route's escalation then raises.
        """

        routed: list[str] = []
        refused: list[tuple[str, str]] = []
        holds: list[tuple[str, str, str | None]] = []
        for wake in self._repairs.pending_ci_repairs(project_key):
            merge_sha = str(getattr(wake, "merge_sha", ""))
            if (
                merge_sha not in failed_shas
                or getattr(wake, "claim_token", None) is not None
                or getattr(wake, "dispatch_key", None) is not None
                # A wake the Merger already received and that a seat
                # rotation reopened to 'pending' keeps its thread_id: it
                # stays with the Merger (INFRA-384 critique finding 1).
                or getattr(wake, "thread_id", None) is not None
            ):
                continue
            reason = self._builder_route_reason(project_key, merge_sha)
            if reason is None:
                continue
            hold = self._coordinator_hold(project_key, merge_sha)
            if hold is not None:
                holds.append(hold)
                if hold[1] != "approved":
                    continue
                reason = f"{reason}; released by coordinator decision {hold[2]}"

            def take_wake(
                connection: Any, merge_sha: str = merge_sha, reason: str = reason
            ) -> bool:
                return self._repairs.mark_ci_repair_escalated_in(
                    connection,
                    project_key,
                    merge_sha,
                    reason=reason,
                    undelivered_only=True,
                )

            try:
                await self._reviews.escalate_ci_failure_to_builder(
                    project_key, merge_sha, reason=reason, take_wake=take_wake
                )
            except Exception as error:
                code = str(getattr(error, "code", "") or type(error).__name__)
                print(
                    "ci settlement: builder route refused for "
                    f"{project_key!r} {merge_sha!r}: {code}: {error}",
                    file=sys.stderr,
                )
                self._journal_route_refusal(project_key, merge_sha, code)
                refused.append((merge_sha, code))
                continue
            routed.append(merge_sha)
        held = tuple(hold for hold in holds if hold[1] != "approved")
        return tuple(routed), tuple(refused), held

    def _journal_route_refusal(
        self, project_key: str, merge_sha: str, code: str
    ) -> None:
        """INFRA-384 S3 critique finding 3: journal ONE
        ``ci_failure_groups.hold_refused`` event per ``(merge_sha,
        code)`` for a Builder-route escalation that raised, reusing
        :meth:`CiCoordinatorPort.journal_refusal` exactly as
        :meth:`_refused_hold` does for a capped hold that could not be
        filed. Fail-soft (no Coordinator port wired, or the journal call
        itself raises) like the rest of the tick: the wake is still
        withheld from the Merger this pass regardless."""

        journal = getattr(self._coordinator, "journal_refusal", None)
        if journal is None:
            return
        clearing = (
            f"the next settlement tick retries routing merge {merge_sha} "
            "to the Builder; while it keeps failing, hand it off by hand "
            f"with `hermes-orchestrator ci-repair-escalate --project "
            f"{project_key} --merge-sha {merge_sha} --reason <reason>`"
        )
        try:
            journal(
                project_key=project_key,
                merge_sha=merge_sha,
                code=code,
                clearing=clearing,
            )
        except Exception as error:
            print(
                "ci settlement: route refusal journal failed for "
                f"{project_key!r} {merge_sha!r}: {type(error).__name__}: {error}",
                file=sys.stderr,
            )

    def _coordinator_hold(
        self, project_key: str, merge_sha: str
    ) -> tuple[str, str, str | None] | None:
        """INFRA-384 S4: ``(merge_sha, state, decision_id)`` when a group
        of this failure reached the repair cap, else ``None``.

        No Coordinator port wired keeps the S3 behavior (``None``). A
        failure whose issue cannot be proven, or whose hold cannot be
        filed, is held with a ``refused:<code>`` state -- never routed
        past the cap."""

        if self._coordinator is None:
            return None
        counts = self._window.surviving_repair_counts(project_key, merge_sha)
        capped = sorted(
            key for key, count in counts.items() if count >= CI_GROUP_REPAIR_CAP
        )
        if not capped:
            return None
        issue_id = self._reviews.ci_failure_issue(project_key, merge_sha)
        if issue_id is None:
            return self._refused_hold(project_key, merge_sha, "no_issue")
        detail = (
            f"CI failure group(s) {', '.join(capped)} of merge {merge_sha} "
            f"survived {max(counts[key] for key in capped)} repairs "
            f"(cap {CI_GROUP_REPAIR_CAP}); repair routing is stopped"
        )
        try:
            hold = self._coordinator.hold(
                project_key=project_key,
                issue_id=issue_id,
                merge_sha=merge_sha,
                detail=detail,
            )
        except Exception as error:
            print(
                "ci settlement: coordinator hold failed for "
                f"{project_key!r} {merge_sha!r}: {type(error).__name__}: {error}",
                file=sys.stderr,
            )
            return self._refused_hold(project_key, merge_sha, type(error).__name__)
        state = str(getattr(hold, "state", ""))
        if state == "refused":
            return self._refused_hold(
                project_key, merge_sha, str(getattr(hold, "code", None))
            )
        return (merge_sha, state, getattr(hold, "decision_id", None))

    def _refused_hold(
        self, project_key: str, merge_sha: str, code: str
    ) -> tuple[str, str, None]:
        """A capped failure whose hold could not be filed stays held, and
        the stop is journaled once with the step that clears it
        (INFRA-384 critique finding 7), fail-soft like the rest of the
        tick."""

        if code == "no_issue":
            clearing = (
                f"no review names the issue of merge {merge_sha}; repair it "
                "by hand and record the repair with `hermes-orchestrator "
                f"ci-repair-merged --project {project_key} --merge-sha "
                f"{merge_sha} --corrective-merge-sha <sha> --corrective-head "
                "<sha> --pr <number> --branch <branch>`"
            )
        elif code == "no_development_cell":
            clearing = (
                f"seat an active development cell for project {project_key}; "
                "the next settlement tick files the coordinator_action hold, "
                "cleared with `hermes-command apply_operator_decision`"
            )
        else:
            clearing = (
                "the next settlement tick retries filing the coordinator_action "
                "hold; while it keeps failing, record a manual repair with "
                f"`hermes-orchestrator ci-repair-merged --project {project_key} "
                f"--merge-sha {merge_sha} ...`"
            )
        journal = getattr(self._coordinator, "journal_refusal", None)
        if journal is not None:
            try:
                journal(
                    project_key=project_key,
                    merge_sha=merge_sha,
                    code=code,
                    clearing=clearing,
                )
            except Exception as error:
                print(
                    "ci settlement: hold refusal journal failed for "
                    f"{project_key!r} {merge_sha!r}: "
                    f"{type(error).__name__}: {error}",
                    file=sys.stderr,
                )
        return (merge_sha, f"refused:{code}", None)

    def _late_group_notices(
        self, project_key: str, outcomes: tuple[Any, ...]
    ) -> tuple[tuple[str, str, str | None], ...]:
        """INFRA-384 critique finding 2: a late group joined a failure
        that is NOT a Builder correction and whose wake the Merger already
        received (it carries a ``thread_id``): the Merger keeps custody,
        and the Coordinator gets one notice. Fail-soft; ``()`` without a
        Coordinator port."""

        notify = getattr(self._coordinator, "late_group_notice", None)
        if notify is None:
            return ()
        notices: list[tuple[str, str, str | None]] = []
        for outcome in outcomes:
            merge_sha = str(getattr(outcome, "merge_sha", ""))
            added = tuple(getattr(outcome, "added_groups", ()) or ())
            if not added or getattr(outcome, "correction_id", None) is not None:
                continue
            wake = self._repairs.ci_repair_wake(project_key, merge_sha)
            if (
                wake is None
                or getattr(wake, "thread_id", None) is None
                or getattr(wake, "state", None) not in ("pending", "delivered")
            ):
                continue
            issue_id = self._reviews.ci_failure_issue(project_key, merge_sha)
            if issue_id is None:
                notices.append((merge_sha, "refused:no_issue", None))
                continue
            keys = ", ".join(str(group.get("group_key")) for group in added)
            detail = (
                f"late CI failure group(s) {keys} joined merge {merge_sha} "
                "after its failure was delivered to the Merger; the Merger "
                "keeps the repair"
            )
            try:
                notice = notify(
                    project_key=project_key,
                    issue_id=issue_id,
                    merge_sha=merge_sha,
                    detail=detail,
                )
            except Exception as error:
                print(
                    "ci settlement: late group notice failed for "
                    f"{project_key!r} {merge_sha!r}: "
                    f"{type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                notices.append((merge_sha, f"refused:{type(error).__name__}", None))
                continue
            state = str(getattr(notice, "state", ""))
            if state == "refused":
                state = f"refused:{getattr(notice, 'code', None)}"
            notices.append((merge_sha, state, getattr(notice, "decision_id", None)))
        return tuple(notices)

    def _reconcile_late_failures(self, project_key: str) -> tuple[Any, ...]:
        """INFRA-384 S4: :meth:`ReviewService.reconcile_late_ci_failures`,
        fail-soft like every other step of this tick."""

        reconcile = getattr(self._reviews, "reconcile_late_ci_failures", None)
        if reconcile is None:
            return ()
        try:
            return reconcile(project_key)
        except Exception as error:
            print(
                "ci settlement: late failure reconciliation failed for "
                f"{project_key!r}: {type(error).__name__}: {error}",
                file=sys.stderr,
            )
            return ()

    def _builder_route_reason(self, project_key: str, merge_sha: str) -> str | None:
        """Why this failure belongs to the Builder, or ``None`` when it
        stays with the Merger (one group, none surviving a repair).

        INFRA-578 packet 2(a): a failure re-opened after its Builder
        rework died stays with the Merger -- its founding review is
        already ``qa_rejected`` from the first escalation, so a second
        Builder escalation could only refuse."""

        if self._window.reopened_at(project_key, merge_sha) is not None:
            return None

        groups = self._window.failure_groups(project_key, merge_sha)
        if len(groups) >= 2:
            keys = ", ".join(str(group.get("group_key")) for group in groups)
            return f"ci_failure_groups: {len(groups)} root-cause groups ({keys})"
        surviving = self._window.surviving_group_keys(project_key, merge_sha)
        if surviving:
            return (
                "ci_failure_group_survived_repair: "
                f"{', '.join(sorted(surviving))} failed again on Merger "
                f"repair merge {merge_sha}"
            )
        return None

    def _settle_folded_red_base(
        self, project_key: str
    ) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
        """INFRA-601: :meth:`ReviewService.settle_folded_red_base_corrections`,
        fail-soft like every other step of this tick."""

        try:
            return self._reviews.settle_folded_red_base_corrections(project_key)
        except Exception as error:
            print(
                "ci settlement: red-base fold settlement failed "
                f"for {project_key!r}: {type(error).__name__}: {error}",
                file=sys.stderr,
            )
            return (), ()

    def _retire_terminal_corrections(
        self, project_key: str
    ) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
        """INFRA-470: :meth:`ReviewService.retire_terminal_issue_ci_corrections`,
        fail-soft like every other step of this tick."""

        try:
            return self._reviews.retire_terminal_issue_ci_corrections(project_key)
        except Exception as error:
            print(
                "ci settlement: terminal-issue correction retirement failed "
                f"for {project_key!r}: {type(error).__name__}: {error}",
                file=sys.stderr,
            )
            return (), ()

    def _reclassify_stopped_failures(
        self, project_key: str
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[tuple[str, str], ...]]:
        """Re-classify every row that only ever recorded a CANCELLATION.

        INFRA-446, in two passes over the same false failure at its two
        possible ledger states. Both candidate filters
        (:meth:`CiWindow.stopped_failed_items`,
        :meth:`CiWindow.corrected_stopped_failed_items`) are one local
        query each and ask no provider, so a project with no such row
        pays nothing.

        * ``failed`` rows are re-read against their live authorities and,
          only on a proven success, resolved together with any Builder
          escalation they caused -- see
          :meth:`ReviewService.reclassify_stopped_ci_failure`.
        * ``corrected`` rows -- the same false failure after a newer head
          on the branch already cleared it, which on the live database
          usually happens first -- keep their ledger row and are read
          only for the escalation they left behind, proven from the
          retained failure packet: see
          :meth:`ReviewService.restore_corrected_stopped_ci_escalation`
          (critique F2).

        Fail-soft, exactly like every other pass in this tick: a refusal
        (or an unexpected error) for one row is reported with its typed
        code and never stops the others or the tick. A refused row keeps
        its state and its ordinary repair wake, unchanged.
        """

        reclassified: list[str] = []
        restored: list[str] = []
        refusals: list[tuple[str, str]] = []
        for item in self._window.stopped_failed_items(project_key):
            try:
                self._reviews.reclassify_stopped_ci_failure(
                    project_key, item.merge_sha
                )
            except StoppedFailureRefused as refusal:
                refusals.append((item.merge_sha, refusal.code))
                continue
            except Exception as error:
                print(
                    "ci settlement: cancelled-failure re-classification "
                    f"failed for {project_key!r} {item.merge_sha!r}: "
                    f"{type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                refusals.append(
                    (item.merge_sha, f"error:{type(error).__name__}")
                )
                continue
            reclassified.append(item.merge_sha)
        # Critique F2: the same false failure, one state later. A newer
        # head already cleared the LEDGER row, so the loop above can
        # never see it, but the Builder escalation it raised is still
        # live. Nothing here reads a provider or writes the ledger.
        for item in self._window.corrected_stopped_failed_items(project_key):
            try:
                outcome = self._reviews.restore_corrected_stopped_ci_escalation(
                    project_key, item.merge_sha
                )
            except StoppedFailureRefused as refusal:
                refusals.append((item.merge_sha, refusal.code))
                continue
            except Exception as error:
                print(
                    "ci settlement: cancelled-failure escalation restore "
                    f"failed for {project_key!r} {item.merge_sha!r}: "
                    f"{type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                refusals.append(
                    (item.merge_sha, f"error:{type(error).__name__}")
                )
                continue
            if outcome is not None:
                restored.append(item.merge_sha)
        return tuple(reclassified), tuple(restored), tuple(refusals)

    def _rearm_reopened_repair(self, project_key: str, merge_sha: str) -> bool:
        """INFRA-578 packet 2(a): re-arm the terminal CI_REPAIR wake of a
        failure :meth:`CiWindow.reopen_dead_rework_failures` re-opened
        (:meth:`CodexMerger.rearm_ci_repair_for_reopened_failure`). Free
        for every other failed row: one local read. Called only for a
        failed row whose wake exists; the re-arm's own compare-and-set
        leaves a live (pending/delivered) or already re-armed wake alone.
        A re-opened row always has its stored packet (``reopened_at``
        reads it). Fail-soft."""

        reopened_at = self._window.reopened_at(project_key, merge_sha)
        if reopened_at is None:
            return False
        packet = self._window.failure_packet(project_key, merge_sha)
        try:
            return bool(
                self._repairs.rearm_ci_repair_for_reopened_failure(
                    project_key, merge_sha, packet=packet, reopened_at=reopened_at
                )
            )
        except Exception as error:
            print(
                "ci settlement: repair re-arm failed for "
                f"{project_key!r} {merge_sha!r}: {type(error).__name__}: {error}",
                file=sys.stderr,
            )
            return False

    def _red_base_coverage(self, project_key: str, merge_sha: str) -> Any:
        """INFRA-578: record which of a failed merge's groups the red
        base's live repair owns (``CiWindow.cover_by_red_base``), before
        any wake is registered for it. ``None`` when the read raised: the
        merge then gets its own repair exactly as before INFRA-578."""

        try:
            return self._window.cover_by_red_base(project_key, merge_sha)
        except Exception as error:
            print(
                "ci settlement: red-base coverage failed for "
                f"{project_key!r} {merge_sha!r}: {type(error).__name__}: {error}",
                file=sys.stderr,
            )
            return None

    def _retire_non_actionable_repairs(
        self, project_key: str, failed_shas: frozenset[str]
    ) -> tuple[str, ...]:
        """Retire every pending or delivered wake whose merge sha is not
        (or no longer) among the project's current ``failed_items`` --
        its ledger row resolved, was corrected by a successful
        successor, or was reviewer-repaired. Retired wakes never
        dispatch again."""

        retired: list[str] = []
        candidates = tuple(self._repairs.pending_ci_repairs(project_key)) + tuple(
            self._repairs.delivered_ci_repairs(project_key)
        )
        for wake in candidates:
            merge_sha = getattr(wake, "merge_sha", None)
            if merge_sha is None or merge_sha in failed_shas:
                continue
            try:
                ok = self._repairs.retire_ci_repair(
                    project_key,
                    merge_sha,
                    reason=(
                        "merge sha is no longer among the project's "
                        "actionable CI failures"
                    ),
                )
            except Exception as error:
                print(
                    "ci settlement: repair retirement failed for "
                    f"{project_key!r} {merge_sha!r}: "
                    f"{type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                continue
            if ok:
                retired.append(str(merge_sha))
        return tuple(retired)

    def _transfer_delivered_repairs(self, project_key: str) -> tuple[str, ...]:
        """Reopen every 'delivered' wake whose recorded binding is no
        longer the project's live ready reviewer channel, transferring
        its outstanding repair context to the current binding for one
        more delivery."""

        live = self._repairs.ready_binding(project_key)
        if live is None:
            return ()
        thread_id, generation = live
        reopened: list[str] = []
        for wake in self._repairs.delivered_ci_repairs(project_key):
            merge_sha = getattr(wake, "merge_sha", None)
            if merge_sha is None:
                continue
            try:
                ok = self._repairs.reopen_ci_repair_for_live_binding(
                    project_key,
                    merge_sha,
                    thread_id=thread_id,
                    generation=generation,
                )
            except Exception as error:
                print(
                    "ci settlement: repair binding transfer failed for "
                    f"{project_key!r} {merge_sha!r}: "
                    f"{type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                continue
            if ok:
                reopened.append(str(merge_sha))
        return tuple(reopened)
