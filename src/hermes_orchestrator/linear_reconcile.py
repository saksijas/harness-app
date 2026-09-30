"""Reconcile stale local queue projections from live Linear reads (INFRA-230).

``admitted_issues`` is durable local state that can drift from Linear: an
issue can be marked Done in Linear while its local row is still stuck in
``review`` (or any other non-terminal state) because the settlement path
that would normally close it never ran or ran before this local row
existed. A stale row keeps counting as active work everywhere occupancy
is computed from ``admitted_issues.state``, which starves rotation and
worktree selection on work that is already finished.

INFRA-358 removed Builder EXECUTION capacity from that list, and
INFRA-359 went further: a stale ``review`` row was already never able
to consume a worker slot, because worker capacity is now a purely
per-EXECUTION count (:func:`hermes_orchestrator.execution_occupancy.
active_workers`) that never reads ``admitted_issues.state`` at all.
This reconciler is still required -- ``project_driver.batch_status``'s
terminal/active aggregate view, worktree-lease binding and Linear
projection all still read the lifecycle state -- it is simply no
longer anywhere near a Builder worker slot.

:class:`LinearQueueReconciler` is a cheap, read-only-except-for-repair
pass: for each admitted issue that is not already locally terminal, it
takes exactly one bounded Linear read and, only when that read proves the
issue is genuinely finished, drives the SAME atomic compare-and-swap
transition (:meth:`QueueService.transition_if`) that every other
completion path uses. It never mutates Linear, never re-derives a status
Linear did not report, and never regresses a row that is already done.
A transient read failure isolates exactly the one issue it happened to
and never stops the pass; every other issue -- including ones in other
projects -- is still reconciled in the same run.

INFRA-230 (Sol d3b5c972) adds the other drift direction:
:meth:`LinearQueueReconciler.project_completed` selects the admitted
issues that are already locally ``done`` but whose Linear projection
never caught up (the live INFRA-210 case: local ``done``, Linear still
``In Progress``, Harness PR #40 merged and settled). It restores Linear
to ``Done`` ONLY when durable, authoritative completion evidence exists
-- a merged review row joined to a settled ``merge_settlements`` row --
and drives that write through the same journaled, idempotent
``LinearProjector.project`` path every other Linear mutation uses, keyed
by an effect id derived from the settlement so a replay is a no-op. It
never writes the local row: this pass only ever repairs Linear's own
state to match a completion local state already proves.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from hermes_orchestrator.cells import LinearProjector
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.linear import (
    ExternalEffectStore,
    LinearProjection,
    LinearProjectionNotApplied,
    projection_request,
)
from hermes_orchestrator.project_driver import TERMINAL_ISSUE_STATES
from hermes_orchestrator.queue import _LINEAR_TERMINAL_STATUSES, QueueService
from hermes_orchestrator.reconcile import LinearReadPort
from hermes_orchestrator.worktrees import WorktreeCustodian, WorktreeLeases

#: Every locally non-terminal state a Linear-terminal read may complete
#: from, mirroring the source states the merge-settlement path already
#: transitions through on the way to ``done``.
_RECLAIMABLE_FROM_STATES = frozenset(
    {
        IssueState.QUEUED,
        IssueState.BLOCKED,
        IssueState.PAUSED,
        IssueState.IN_DEVELOPMENT,
        IssueState.REVIEW,
        IssueState.QA,
        IssueState.POST_MERGE_ACCEPTANCE,
    }
)

IssueReconcileAction = Literal[
    "completed", "unchanged", "unavailable", "refused", "retired"
]


@dataclass(frozen=True, slots=True)
class IssueReconcileOutcome:
    """The structured result of reconciling one admitted issue."""

    issue_id: str
    project_key: str
    local_state: str
    linear_status: str | None
    action: IssueReconcileAction
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "issue_id": self.issue_id,
            "project_key": self.project_key,
            "local_state": self.local_state,
            "linear_status": self.linear_status,
            "action": self.action,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class LinearReconcileReport:
    """The completed pass and its per-issue outcomes."""

    outcomes: tuple[IssueReconcileOutcome, ...]
    completed: int
    unchanged: int
    unavailable: int
    refused: int = 0
    retired: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcomes": [outcome.as_dict() for outcome in self.outcomes],
            "completed": self.completed,
            "unchanged": self.unchanged,
            "unavailable": self.unavailable,
            "refused": self.refused,
            "retired": self.retired,
        }


@dataclass(frozen=True, slots=True)
class CompletionProof:
    """Durable, authoritative evidence that an issue's work landed.

    A merged review row joined to a settled ``merge_settlements`` row --
    the exact pairing ``reviews.py`` already treats as proof a
    completion is real (see its after-merge-intent reconstruction
    query). This is the ONLY evidence :meth:`LinearQueueReconciler
    .project_completed` will act on to restore a stale Linear
    projection to ``Done``.
    """

    review_id: str
    settlement_id: str
    merge_sha: str
    pr_number: int
    repository: str


#: INFRA-349 (Sol correction 4f392a0c packet 3): the stable namespace
#: the ``issue.linear_restored_done`` completion event's identity is
#: derived from. A uuid5 over the deterministic merge-settled effect id
#: makes the event id a pure function of the completion it records, so
#: the same completion can never be journaled twice -- across replays,
#: restarts or concurrent workers.
_COMPLETION_EVENT_NAMESPACE = uuid.UUID("6b2f0f1a-2f3c-5a47-9d1e-7c4f0a9b8d36")


#: INFRA-604: the namespace of one unrecorded decision comment's
#: ``operator_decision.unrecorded_comment`` event id (one per comment).
_UNRECORDED_COMMENT_NAMESPACE = uuid.UUID("0c9a7a52-6040-4d15-8f3e-2b1f60400604")


def _completion_event_id(effect_id: str) -> str:
    """The one durable identity of ``effect_id``'s completion event."""

    return str(uuid.uuid5(_COMPLETION_EVENT_NAMESPACE, effect_id))


def _utc_now() -> datetime:
    return datetime.now(UTC)


class LinearQueueReconciler:
    """Reconcile stale local admitted-issue projections against Linear.

    Every effect goes through an already-tested, independently-guarded
    path: the state transition is :meth:`QueueService.transition_if`'s
    atomic compare-and-swap (which itself closes any open work claim in
    the same transaction when the target is ``done``), and the worktree
    lease release -- when a custodian is supplied -- is the existing
    checkpoint / verify-remote / reclaim custodian chain, never a forced
    release. A lease or a Linear read that cannot be proven safe is left
    exactly as found and reported, never forced.
    """

    def __init__(
        self,
        database: Database,
        *,
        queue: QueueService,
        linear_reads: LinearReadPort,
        events: EventStore,
        custodian: WorktreeCustodian | None = None,
        leases: WorktreeLeases | None = None,
        now: Callable[[], datetime] | None = None,
        max_reads: int | None = None,
        linear_writer: LinearProjector | None = None,
        integration_branch: str = "main",
    ) -> None:
        self._database = database
        self._queue = queue
        self._linear_reads = linear_reads
        self._events = events
        self._custodian = custodian
        self._leases = leases
        self._now = now or _utc_now
        self._max_reads = max_reads
        self._linear_writer = linear_writer
        # INFRA-386: the best-effort ``reclaim_requested`` attempt
        # ``_release_leases`` makes needs a target branch for its
        # retention proof; this reconciler has no per-project registry
        # to resolve one from (unlike ``ReviewService``'s
        # ``_projects``), so a caller composing it for a project whose
        # integration branch is not ``"main"`` passes it explicitly here
        # -- an existing composition omitting this keyword keeps working
        # unchanged.
        self._integration_branch = integration_branch

    def run(
        self,
        project_key: str | None = None,
        *,
        issue_ids: Sequence[str] | None = None,
    ) -> LinearReconcileReport:
        """Reconcile every non-terminal admitted issue in one bounded pass.

        Optionally narrowed to one project and/or an explicit set of
        issue ids. Never raises: every per-issue failure is isolated to
        that issue's own outcome so unrelated projects keep moving.
        """

        rows = self._candidates(project_key, issue_ids)
        outcomes: list[IssueReconcileOutcome] = []
        completed = 0
        unchanged = 0
        unavailable = 0
        reads_used = 0

        for row in rows:
            issue_id = str(row["issue_id"])
            row_project_key = str(row["project_key"])
            local_state = str(row["state"])

            if self._max_reads is not None and reads_used >= self._max_reads:
                outcomes.append(
                    IssueReconcileOutcome(
                        issue_id=issue_id,
                        project_key=row_project_key,
                        local_state=local_state,
                        linear_status=None,
                        action="unchanged",
                        detail="read budget exhausted",
                    )
                )
                unchanged += 1
                continue

            try:
                reads_used += 1
                status = str(self._linear_reads.get_issue(issue_id).status)

                if status not in _LINEAR_TERMINAL_STATUSES:
                    outcomes.append(
                        IssueReconcileOutcome(
                            issue_id=issue_id,
                            project_key=row_project_key,
                            local_state=local_state,
                            linear_status=status,
                            action="unchanged",
                            detail=f"linear status {status!r} is not terminal",
                        )
                    )
                    unchanged += 1
                    continue

                updated = self._queue.transition_if(
                    issue_id,
                    IssueState.DONE,
                    from_states=_RECLAIMABLE_FROM_STATES,
                    actor="linear_reconcile",
                    reason=f"linear status {status}",
                )
                if updated is None:
                    # Already settled done by another path between the
                    # candidate read and this transition attempt.
                    outcomes.append(
                        IssueReconcileOutcome(
                            issue_id=issue_id,
                            project_key=row_project_key,
                            local_state=local_state,
                            linear_status=status,
                            action="unchanged",
                            detail="issue already reconciled",
                        )
                    )
                    unchanged += 1
                    continue

                self._release_leases(row_project_key, issue_id)
                self._journal(
                    "issue.reconciled_from_linear",
                    issue_id=issue_id,
                    payload={
                        "project_key": row_project_key,
                        "from_state": local_state,
                        "linear_status": status,
                    },
                )
                outcomes.append(
                    IssueReconcileOutcome(
                        issue_id=issue_id,
                        project_key=row_project_key,
                        local_state=local_state,
                        linear_status=status,
                        action="completed",
                        detail=f"linear status {status}",
                    )
                )
                completed += 1
            except Exception as error:  # isolate this issue only
                detail = f"{type(error).__name__}: {error}"
                self._journal(
                    "issue.linear_unavailable",
                    issue_id=issue_id,
                    payload={"project_key": row_project_key, "error": detail},
                )
                outcomes.append(
                    IssueReconcileOutcome(
                        issue_id=issue_id,
                        project_key=row_project_key,
                        local_state=local_state,
                        linear_status=None,
                        action="unavailable",
                        detail=detail,
                    )
                )
                unavailable += 1

        return LinearReconcileReport(
            outcomes=tuple(outcomes),
            completed=completed,
            unchanged=unchanged,
            unavailable=unavailable,
        )

    def flag_unrecorded_decision_comments(
        self, project_key: str | None = None
    ) -> list[dict[str, Any]]:
        """INFRA-604: every "Operator decision needed" Linear comment on a
        non-terminal admitted issue that names no ``operator_decisions``
        row -- a hold posted by hand, which nothing parks or wakes.

        Each finding is journaled ``operator_decision.unrecorded_comment``
        exactly once per comment (a deterministic event id), and is
        returned on every run while it stays unrecorded (``new`` marks
        the first). Read-only against Linear; a reader without
        ``get_issue_comments`` or a failed read skips that issue.
        """

        from hermes_orchestrator.decision_requests import (
            unrecorded_decision_comments,
        )

        read_comments = getattr(self._linear_reads, "get_issue_comments", None)
        if read_comments is None:
            return []
        findings: list[dict[str, Any]] = []
        for index, row in enumerate(self._candidates(project_key, None)):
            if self._max_reads is not None and index >= self._max_reads:
                break
            issue_id = str(row["issue_id"])
            try:
                comments = read_comments(issue_id)
            except Exception:  # isolate this issue; the next run retries
                continue
            for comment in unrecorded_decision_comments(
                self._database, issue_id=issue_id, comments=comments
            ):
                new = self._journal_once(
                    "operator_decision.unrecorded_comment",
                    issue_id=issue_id,
                    event_id=str(
                        uuid.uuid5(_UNRECORDED_COMMENT_NAMESPACE, comment.comment_id)
                    ),
                    payload={
                        "project_key": str(row["project_key"]),
                        "comment_id": comment.comment_id,
                        "created_at": comment.created_at,
                    },
                )
                findings.append(
                    {
                        "issue_id": issue_id,
                        "project_key": str(row["project_key"]),
                        "comment_id": comment.comment_id,
                        "created_at": comment.created_at,
                        "new": new,
                    }
                )
        return findings

    def _candidates(
        self, project_key: str | None, issue_ids: Sequence[str] | None
    ) -> list[Any]:
        clauses = [
            "state NOT IN ({})".format(
                ",".join("?" for _ in TERMINAL_ISSUE_STATES)
            )
        ]
        params: list[Any] = list(TERMINAL_ISSUE_STATES)
        if project_key is not None:
            clauses.append("project_key = ?")
            params.append(project_key)
        if issue_ids is not None:
            ids = list(issue_ids)
            if not ids:
                return []
            clauses.append("issue_id IN ({})".format(",".join("?" for _ in ids)))
            params.extend(ids)
        query = (
            "SELECT issue_id, project_key, state FROM admitted_issues "
            "WHERE " + " AND ".join(clauses) + " "
            "ORDER BY project_key ASC, admitted_at ASC, rowid ASC"
        )
        return self._database.execute(query, tuple(params)).fetchall()

    async def project_completed(
        self,
        project_key: str | None = None,
        *,
        issue_ids: Sequence[str] | None = None,
        max_reads: int | None = None,
    ) -> LinearReconcileReport:
        """Restore a Linear-stale locally-``done`` issue to Done.

        The reverse of :meth:`run`: for every admitted issue already
        locally ``done`` with durable settled-merge evidence
        (:class:`CompletionProof`), read Linear once and, only when
        Linear itself is not already terminal, project it to ``Done``
        through ``linear_writer`` using the SAME journaled, idempotent
        ``project`` path every other Linear mutation uses -- keyed by
        an effect id derived from the settlement id so a replay is a
        no-op and two reconcile runs never double-project. The local
        ``admitted_issues`` row is NEVER written by this pass: local
        state already proves the work is done, and this only ever
        repairs Linear's own projection to match it. A failed read or
        a failed write isolates exactly the one issue it happened to;
        every other candidate -- including ones in other projects --
        is still reconciled in the same call.
        """

        candidates = self._reverse_candidates(project_key, issue_ids)
        outcomes: list[IssueReconcileOutcome] = []
        completed = 0
        unchanged = 0
        unavailable = 0
        refused = 0
        retired = 0
        reads_used = 0
        budget = max_reads if max_reads is not None else self._max_reads

        for row, proof in candidates:
            issue_id = str(row["issue_id"])
            row_project_key = str(row["project_key"])
            local_state = str(row["state"])

            if budget is not None and reads_used >= budget:
                outcomes.append(
                    IssueReconcileOutcome(
                        issue_id=issue_id,
                        project_key=row_project_key,
                        local_state=local_state,
                        linear_status=None,
                        action="unchanged",
                        detail="read budget exhausted",
                    )
                )
                unchanged += 1
                continue

            try:
                reads_used += 1
                status = str(self._linear_reads.get_issue(issue_id).status)
            except Exception as error:  # isolate this issue only
                detail = f"{type(error).__name__}: {error}"
                self._journal(
                    "issue.linear_unavailable",
                    issue_id=issue_id,
                    payload={"project_key": row_project_key, "error": detail},
                )
                outcomes.append(
                    IssueReconcileOutcome(
                        issue_id=issue_id,
                        project_key=row_project_key,
                        local_state=local_state,
                        linear_status=None,
                        action="unavailable",
                        detail=detail,
                    )
                )
                unavailable += 1
                continue

            if status in _LINEAR_TERMINAL_STATUSES:
                outcomes.append(
                    IssueReconcileOutcome(
                        issue_id=issue_id,
                        project_key=row_project_key,
                        local_state=local_state,
                        linear_status=status,
                        action="unchanged",
                        detail=f"linear status {status!r} is already terminal",
                    )
                )
                unchanged += 1
                continue

            if proof is None:
                # Defensive only: ``_reverse_candidates`` already
                # requires a proof to yield this row at all.
                outcomes.append(
                    IssueReconcileOutcome(
                        issue_id=issue_id,
                        project_key=row_project_key,
                        local_state=local_state,
                        linear_status=status,
                        action="refused",
                        detail="no settled merge proof",
                    )
                )
                refused += 1
                continue

            if self._linear_writer is None:
                outcomes.append(
                    IssueReconcileOutcome(
                        issue_id=issue_id,
                        project_key=row_project_key,
                        local_state=local_state,
                        linear_status=status,
                        action="refused",
                        detail="no linear writer",
                    )
                )
                refused += 1
                continue

            effect_id = f"linear:{issue_id}:merge-settled-done:{proof.settlement_id}"
            target = LinearProjection(status="Done", assignee_alias="operator")
            # INFRA-349 (Sol a08be9ae packets 2 and 4): the terminal
            # merge-settled intent is JOURNALED before the mutation
            # boundary is crossed -- the same target-only
            # ``ExternalEffectStore`` primitive activation and the review
            # service's own projections use -- and then executed under
            # the durable per-issue EXECUTION CLAIM. Journaling first
            # means a first-read outage still leaves exactly one
            # recoverable intent; claiming means this terminal Done can
            # never interleave with an older, still-pending
            # ``linear:<issue>:review:<review>`` projection for the same
            # issue, which is the race that let an obsolete Review be
            # written after Done. Every refusal above returns before this
            # point, so a refused issue still journals nothing at all.
            effects = ExternalEffectStore(self._database)
            existing_effect = effects.get(effect_id)
            if (
                existing_effect is not None
                and existing_effect.state == "completed"
                and isinstance(existing_effect.response, dict)
                and existing_effect.response.get("retired")
            ):
                # INFRA-487: a prior pass already retired this exact
                # intent -- Linear accepted the identical write and
                # did not apply it, so a retry can never land
                # differently. Below, the real ``LinearClient``
                # replays an ORDINARY completed effect's own recorded
                # ``ProjectionResult`` for free; a retired row's
                # response carries no such record (only
                # ``retired``/``reason``), so this short-circuits
                # here rather than handing it to the writer, which
                # would otherwise raise trying to rehydrate one --
                # and, worse, would re-journal ``issue.linear_
                # unavailable`` every pass, forever.
                outcomes.append(
                    IssueReconcileOutcome(
                        issue_id=issue_id,
                        project_key=row_project_key,
                        local_state=local_state,
                        linear_status=status,
                        action="retired",
                        detail=str(
                            existing_effect.response.get("reason", "retired")
                        ),
                    )
                )
                retired += 1
                continue
            owner = (
                f"linear-reconcile:{os.getpid()}:{uuid.uuid4().hex}:{effect_id}"
            )
            try:
                effects.begin(
                    effect_id,
                    target=issue_id,
                    request=projection_request(issue_id, target),
                )
                claimed = effects.claim(effect_id, target=issue_id, owner=owner)
            except Exception as error:  # isolate this issue only
                detail = f"{type(error).__name__}: {error}"
                outcomes.append(
                    IssueReconcileOutcome(
                        issue_id=issue_id,
                        project_key=row_project_key,
                        local_state=local_state,
                        linear_status=status,
                        action="unavailable",
                        detail=detail,
                    )
                )
                unavailable += 1
                continue
            existing = effects.get(effect_id)
            if not claimed and (existing is None or existing.state != "completed"):
                outcomes.append(
                    IssueReconcileOutcome(
                        issue_id=issue_id,
                        project_key=row_project_key,
                        local_state=local_state,
                        linear_status=status,
                        action="unchanged",
                        detail=(
                            "another linear projection holds this issue's "
                            "execution claim"
                        ),
                    )
                )
                unchanged += 1
                continue
            try:
                await self._linear_writer.project(issue_id, target, effect_id)
            except LinearProjectionNotApplied as error:
                # INFRA-487: Linear accepted the write and its own
                # answer does not hold the target, so the identical
                # write cannot land differently on a retry. Retire the
                # row -- releasing it back to pending here would just
                # re-journal ``issue.linear_unavailable`` and re-attempt
                # the identical write every pass, forever. One durable
                # trace event, in the SAME transaction as the retire, is
                # all the recovery a permanent mismatch gets: an
                # operator sets the Linear field by hand.
                reason = (
                    f"{error}; Linear accepted the update without "
                    "applying it -- retired instead of retrying"
                )
                with self._database.transaction() as connection:
                    ExternalEffectStore.retire_in(
                        connection, effect_id, reason=reason
                    )
                    self._events.append(
                        connection,
                        EventInput(
                            event_type="issue.linear_projection_not_applied",
                            aggregate_type="issue",
                            aggregate_id=issue_id,
                            actor="linear_reconcile",
                            payload={
                                "effect_id": effect_id,
                                "target": target.model_dump(),
                                "observed": str(error),
                            },
                        ),
                    )
                outcomes.append(
                    IssueReconcileOutcome(
                        issue_id=issue_id,
                        project_key=row_project_key,
                        local_state=local_state,
                        linear_status=status,
                        action="retired",
                        detail=reason,
                    )
                )
                retired += 1
                continue
            except Exception as error:  # isolate this issue only
                effects.release(effect_id, owner=owner)
                detail = f"{type(error).__name__}: {error}"
                self._journal(
                    "issue.linear_unavailable",
                    issue_id=issue_id,
                    payload={"project_key": row_project_key, "error": detail},
                )
                outcomes.append(
                    IssueReconcileOutcome(
                        issue_id=issue_id,
                        project_key=row_project_key,
                        local_state=local_state,
                        linear_status=status,
                        action="unavailable",
                        detail=detail,
                    )
                )
                unavailable += 1
                continue
            # A live ``LinearClient`` completes its own journal row (which
            # clears the claim with it); this releases the claim of a
            # projector double that never touches the journal, so no claim
            # is ever permanent.
            effects.release(effect_id, owner=owner)

            # INFRA-349 (Sol correction 4f392a0c packet 3): the completion
            # EVENT is exactly-once, keyed deterministically off the
            # deterministic effect id. Before this, a replay whose live
            # Linear read was still stale took the completed-effect branch
            # (no second ``IssueUpdate``, correctly) and then appended a
            # SECOND ``issue.linear_restored_done`` with a fresh random id
            # and reported ``completed`` again. ``events.event_id`` is
            # UNIQUE, so this single insert is the compare-and-set:
            #
            # * a replay whose event already exists writes nothing and
            #   reports ``unchanged`` -- never a second ``completed``;
            # * a crash that completed the effect but died before the
            #   event backfills it exactly once on the next pass;
            # * two racing workers produce exactly one event, and only
            #   the winner reports ``completed``.
            appended = self._journal_once(
                "issue.linear_restored_done",
                issue_id=issue_id,
                event_id=_completion_event_id(effect_id),
                payload={
                    "project_key": row_project_key,
                    "linear_status_before": status,
                    "merge_sha": proof.merge_sha,
                    "pr_number": proof.pr_number,
                    "settlement_id": proof.settlement_id,
                    "effect_id": effect_id,
                },
            )
            if not appended:
                outcomes.append(
                    IssueReconcileOutcome(
                        issue_id=issue_id,
                        project_key=row_project_key,
                        local_state=local_state,
                        linear_status=status,
                        action="unchanged",
                        detail=(
                            "linear completion already recorded for "
                            f"{effect_id!r}; replayed with no change"
                        ),
                    )
                )
                unchanged += 1
                continue
            outcomes.append(
                IssueReconcileOutcome(
                    issue_id=issue_id,
                    project_key=row_project_key,
                    local_state=local_state,
                    linear_status=status,
                    action="completed",
                    detail=f"restored linear status {status!r} to Done",
                )
            )
            completed += 1

        return LinearReconcileReport(
            outcomes=tuple(outcomes),
            completed=completed,
            unchanged=unchanged,
            unavailable=unavailable,
            refused=refused,
            retired=retired,
        )

    def _completion_proof(self, issue_id: str) -> CompletionProof | None:
        """Durable, authoritative completion evidence for one issue.

        Mirrors the exact proof query ``reviews.py`` already uses for
        its after-merge-intent reconstruction: a merged review row
        (with a merge sha) joined to its settled ``merge_settlements``
        row (``settlement_id == review_id``), most-recent first.
        """

        row = self._database.execute(
            "SELECT r.issue_id, r.review_id, r.merge_sha, r.pr_number, "
            "r.repository, s.settlement_id "
            "FROM reviews r JOIN merge_settlements s "
            "  ON s.settlement_id = r.review_id "
            "WHERE r.issue_id = ? AND r.state = 'merged' "
            "  AND r.merge_sha IS NOT NULL AND s.state = 'settled' "
            # INFRA-349 (Sol a08be9ae packet 4): the settlement must be
            # bound to the SAME issue as the review it settles. The
            # ``settlement_id = review_id`` join already binds the
            # review identity; without this the terminal Done authority
            # would also accept a settlement row carrying a different
            # issue id, which is exactly the cross-issue proof packet 4
            # requires to refuse with zero writes.
            "  AND s.issue_id = r.issue_id "
            "ORDER BY r.created_at DESC, r.rowid DESC LIMIT 1",
            (issue_id,),
        ).fetchone()
        if row is None:
            return None
        return CompletionProof(
            review_id=str(row["review_id"]),
            settlement_id=str(row["settlement_id"]),
            merge_sha=str(row["merge_sha"]),
            pr_number=int(row["pr_number"]),
            repository=str(row["repository"]),
        )

    def _reverse_candidates(
        self, project_key: str | None, issue_ids: Sequence[str] | None
    ) -> list[tuple[Any, CompletionProof]]:
        """Locally-``done`` admitted issues with durable completion proof.

        Deliberately narrower than ``_candidates``: only ``'done'``
        rows qualify (never ``'cancelled'`` -- there is no completion
        to project for cancelled work), and a row without a settled
        merge proof is excluded entirely rather than surfaced as an
        outcome, exactly as ``run``'s own candidate query never reads a
        row it has no business touching.
        """

        clauses = ["state = 'done'"]
        params: list[Any] = []
        if project_key is not None:
            clauses.append("project_key = ?")
            params.append(project_key)
        if issue_ids is not None:
            ids = list(issue_ids)
            if not ids:
                return []
            clauses.append("issue_id IN ({})".format(",".join("?" for _ in ids)))
            params.extend(ids)
        query = (
            "SELECT issue_id, project_key, state FROM admitted_issues "
            "WHERE " + " AND ".join(clauses) + " "
            "ORDER BY project_key ASC, admitted_at ASC, rowid ASC"
        )
        rows = self._database.execute(query, tuple(params)).fetchall()
        candidates: list[tuple[Any, CompletionProof]] = []
        for row in rows:
            proof = self._completion_proof(str(row["issue_id"]))
            if proof is not None:
                candidates.append((row, proof))
        return candidates

    def _release_leases(self, project_key: str, issue_id: str) -> None:
        """Enqueue the issue's worktree cleanup, fail-soft (INFRA-386).

        Mirrors ``reviews.py``'s ``_settle_development_lane``: this
        never checkpoints or pushes anything (a Done issue's lease is
        never pushed WIP to its feature branch) and never force-
        releases a lease. It only (a) enqueues a durable, idempotent
        cleanup request for every live lease of this issue
        (:meth:`WorktreeLeases.request_cleanup`) and (b) makes one
        best-effort, bounded attempt to drain it through the existing
        custodian proof chain (:meth:`WorktreeCustodian.
        reclaim_requested`). A lease whose proof cannot yet be
        established is left exactly as found -- deferred with backoff,
        never lost, never force-released -- and the Linear-driven
        completion above is never undone by a lease that stays active
        a while longer. Report if the custodian isn't reachable here
        (no ``leases`` injected) and fall back to nothing; a ``leases``
        injection with no ``custodian`` still enqueues the durable
        request, just makes no immediate reclaim attempt.
        """

        if self._leases is None:
            print(
                "worktree cleanup for "
                f"{issue_id!r} could not be enqueued after Linear "
                "reconciliation: no WorktreeLeases store is wired to "
                "this reconciler",
                file=sys.stderr,
            )
            return
        try:
            self._leases.request_cleanup(
                project_key, issue_id, reason=f"linear reconcile {issue_id}"
            )
        except Exception as error:  # fail soft: the request is durable
            print(
                "worktree cleanup request for "
                f"{issue_id!r} could not be enqueued after Linear "
                f"reconciliation: {type(error).__name__}: {error}",
                file=sys.stderr,
            )
            return
        if self._custodian is None:
            return
        try:
            self._custodian.reclaim_requested(
                project_key,
                limit=1,
                integration_branch=self._integration_branch,
            )
        except Exception as error:  # unprovable now: the request stays queued
            print(
                "worktree lease for "
                f"{issue_id!r} was not reclaimed after Linear "
                "reconciliation; the cleanup request remains queued for "
                f"the next automatic attempt: {type(error).__name__}: {error}",
                file=sys.stderr,
            )

    def _journal_once(
        self,
        event_type: str,
        *,
        issue_id: str,
        event_id: str,
        payload: dict[str, Any],
    ) -> bool:
        """Append one event under a DETERMINISTIC id, exactly once.

        INFRA-349 (Sol correction 4f392a0c packet 3). ``events.event_id``
        is ``NOT NULL UNIQUE``, so the insert itself is the
        compare-and-set: the first caller with this id wins and every
        later replay -- in this process or another -- fails the
        constraint and returns ``False`` without writing. No read-then-
        write window exists for a racer to slip into.
        """

        try:
            with self._database.transaction() as connection:
                self._events.append(
                    connection,
                    EventInput(
                        event_type=event_type,
                        aggregate_type="issue",
                        aggregate_id=issue_id,
                        actor="linear_reconcile",
                        event_id=event_id,
                        payload=payload,
                    ),
                )
        except sqlite3.IntegrityError:
            return False
        return True

    def _journal(
        self, event_type: str, *, issue_id: str, payload: dict[str, Any]
    ) -> None:
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type=event_type,
                    aggregate_type="issue",
                    aggregate_id=issue_id,
                    actor="linear_reconcile",
                    payload=payload,
                ),
            )


def build_linear_queue_reconciler(
    database: Database,
    *,
    linear_reads: LinearReadPort,
    custodian: WorktreeCustodian | None = None,
    linear_writer: LinearProjector | None = None,
) -> LinearQueueReconciler:
    """Construct a reconciler the same way the CLI wires ``QueueService``.

    Mirrors ``cli.py``'s ``QueueService(database, events,
    registered_projects=())`` composition -- this pass never admits, so
    it needs no registered-project validation -- and always builds its
    own :class:`WorktreeLeases` so lease lookups work even when no
    custodian is supplied (in which case release is simply skipped).
    ``linear_writer`` is optional and only needed to drive
    :meth:`LinearQueueReconciler.project_completed`; omitting it leaves
    that pass reporting ``refused`` rather than crashing.
    """

    events = EventStore(database)
    queue = QueueService(database, events, registered_projects=())
    leases = WorktreeLeases(database, events)
    return LinearQueueReconciler(
        database,
        queue=queue,
        linear_reads=linear_reads,
        events=events,
        custodian=custodian,
        leases=leases,
        linear_writer=linear_writer,
    )
