"""Reconcile the durable work graph's ROADMAP placeholders against Linear.

INFRA-572: AO drained twice because 13 open Linear issues had never been
added to the graph, and PR2's ``auto_admit_low_water`` stays off because
its graph holds 279 mostly-stale planned steps. One reconciliation pass
reports (and, for one of the three sets, applies) the gap:

* ``closable`` -- planned nodes bound to a Linear issue already
  Done/Canceled/Cancelled/Duplicate. ``--apply`` closes these.
* ``missing`` -- Linear issues still open (including triage/backlog, see
  :meth:`~hermes_orchestrator.linear.LinearIssueReader.list_open_issues`)
  with no matching node or ``admitted_issues`` row in ANY project on this
  Linear team -- several projects share one team, so this is unscoped
  across them, not just this ``project_key``. Report-only.
* ``stale`` -- planned nodes not updated in ``stale_days``. Report-only;
  pruning is a Coordinator/operator call made FROM this report.
* ``assigned_elsewhere`` (INFRA-601) -- planned nodes whose issue
  GraphAutoAdmit admitted while unassigned, still queued and unclaimed,
  and whose current Linear assignee (carried on the same team read as
  ``missing``) is not the operator. ``--apply`` parks these ``blocked``
  with an :data:`~hermes_orchestrator.graph_auto_admit.ASSIGNED_ELSEWHERE_PREFIX`
  reason, which ``work-graph show`` and the issue's selection display.

Extends rather than duplicates: ``work-graph linear-sync``
(:mod:`task_linear_sync`) drains OUTBOUND Linear effects, the opposite
direction from here; the already-registered ``work-graph reconcile``
(:func:`graph_lifecycle.tick`) repairs completion evidence and never
reads Linear -- unrelated, but the name collision is why this module's
CLI entry point is ``work-graph linear-reconcile`` instead;
:mod:`hermes_orchestrator.linear_reconcile`'s ``LinearQueueReconciler``
repairs ``admitted_issues`` lifecycle drift, a different table and
direction again. The real analog is
:class:`~hermes_orchestrator.graph_auto_admit.GraphAutoAdmit`, whose
per-tick walk already closes a planned, issue-bound, never-admitted node
from Done/Canceled through ``WorkGraphStore.set_state(...,
expected_state="planned")`` and ``queue._LINEAR_TERMINAL_STATUSES``. This
module reuses that same writer, status constant and ``LinearBatchReads``
protocol (:func:`apply_closable`) rather than a second way to close a
node, widened from GraphAutoAdmit's admission-only scope (dependency-
``ready``, authorized, not optional) to every planned issue-bound node: a
``blocked`` node can still have had its Linear issue closed externally.

Nothing here mutates Linear. ``linear_reads``/``team_reads`` are Protocols
so tests drive :func:`build_report`/:func:`apply_closable` with a fake
reader and schema-shaped :class:`~hermes_orchestrator.linear.LinearIssue`
fixtures, never a mock of this module's own internals.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from hermes_orchestrator.db import Database
from hermes_orchestrator.graph_auto_admit import (
    _LINEAR_DONE_STATUS,
    ASSIGNED_ELSEWHERE_PREFIX,
    GRAPH_AUTO_ADMIT_REQUESTER,
    LinearBatchReads,
)
from hermes_orchestrator.project_work_graph import (
    WorkGraphStore,
    linear_cancellation,
)
from hermes_orchestrator.queue import _LINEAR_TERMINAL_STATUSES

#: CLI ``--stale-days`` default when the operator does not name one.
#: Not read from ``config/projects.yaml``: INFRA-572's own guidance is to
#: pick this from an existing setting or a CLI flag with a sensible
#: default rather than add a new config key, and nothing in
#: ``config.py`` already carries a day-count staleness threshold to
#: reuse (searched: no ``*_days``/``*_DAYS`` field anywhere in it).
DEFAULT_STALE_DAYS = 30

#: The ``reason`` prefix recorded on every ``work_graph.node_state`` event
#: :func:`apply_closable` writes, so an automatic close from this pass is
#: distinguishable from an operator's or GraphAutoAdmit's own.
APPLY_REQUESTER = "graph-linear-reconcile"


class LinearTeamReads(Protocol):
    """:meth:`hermes_orchestrator.linear.LinearIssueReader.list_open_issues`."""

    def list_open_issues(self, team_id: str) -> Sequence[Any]: ...


@dataclass(frozen=True, slots=True)
class ClosableStep:
    """A planned roadmap node whose Linear issue is already terminal."""

    node_id: str
    issue_id: str
    status: str
    target_state: str
    #: INFRA-609: for ``cancelled``, why (``linear_cancellation``) --
    #: ``duplicate`` for Linear "Duplicate", else ``obsolete`` -- and,
    #: for a duplicate, the Linear issue it duplicates and the graph node
    #: that resolves to in this project (``None`` when none does).
    cancel_reason: str | None = None
    duplicate_of: str | None = None
    replaced_by: str | None = None

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "node_id": self.node_id,
            "issue_id": self.issue_id,
            "status": self.status,
            "target_state": self.target_state,
        }
        if self.cancel_reason is not None:
            result["cancel_reason"] = self.cancel_reason
            result["duplicate_of"] = self.duplicate_of
            result["replaced_by"] = self.replaced_by
        return result


@dataclass(frozen=True, slots=True)
class MissingIssue:
    """An open Linear issue with no matching graph node or admitted row."""

    issue_id: str
    status: str

    def as_dict(self) -> dict[str, Any]:
        return {"issue_id": self.issue_id, "status": self.status}


@dataclass(frozen=True, slots=True)
class StaleStep:
    """A planned roadmap node not updated in ``stale_days`` or more."""

    node_id: str
    issue_id: str | None
    updated_at: str
    age_days: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "issue_id": self.issue_id,
            "updated_at": self.updated_at,
            "age_days": self.age_days,
        }


@dataclass(frozen=True, slots=True)
class AssignedElsewhereStep:
    """An auto-admitted, unclaimed issue now assigned to someone else."""

    node_id: str
    issue_id: str
    assignee_id: str

    @property
    def reason(self) -> str:
        return (
            f"{ASSIGNED_ELSEWHERE_PREFIX} (Linear assignee {self.assignee_id}) "
            f"after auto-admission; parked by {APPLY_REQUESTER} -- resume with "
            f"work-graph set-state --node-id {self.node_id} --state planned"
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "issue_id": self.issue_id,
            "assignee_id": self.assignee_id,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class ReconcileReport:
    """The three durable/Linear drift sets for one project."""

    project_key: str
    generated_at: str
    stale_days: int
    closable: tuple[ClosableStep, ...] = ()
    missing: tuple[MissingIssue, ...] = ()
    stale: tuple[StaleStep, ...] = ()
    #: Checked on the ``missing`` team read (same error); empty when no
    #: operator assignee id was given.
    assigned_elsewhere: tuple[AssignedElsewhereStep, ...] = ()
    #: ``None`` when ``closable`` was actually checked (even if it came
    #: back empty); otherwise why it was not -- no ``linear_reads`` was
    #: given (``--no-linear`` or Linear unavailable), or the read itself
    #: raised. Independent of ``missing_error``: a transient failure on
    #: one read never blocks the other, or ``--apply`` from still closing
    #: whatever ``closable`` did come back with.
    closable_error: str | None = None
    #: Same distinction for ``missing``: no ``team_reads``/team id, or
    #: that read raised.
    missing_error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_key": self.project_key,
            "generated_at": self.generated_at,
            "stale_days": self.stale_days,
            "closable": {
                "count": len(self.closable),
                "items": [item.as_dict() for item in self.closable],
                "error": self.closable_error,
            },
            "missing": {
                "count": len(self.missing),
                "items": [item.as_dict() for item in self.missing],
                "error": self.missing_error,
            },
            "stale": {
                "count": len(self.stale),
                "items": [item.as_dict() for item in self.stale],
            },
            "assigned_elsewhere": {
                "count": len(self.assigned_elsewhere),
                "items": [item.as_dict() for item in self.assigned_elsewhere],
                "error": self.missing_error,
            },
        }


@dataclass(frozen=True, slots=True)
class ApplyResult:
    """What :func:`apply_closable` actually did."""

    applied: tuple[tuple[str, str], ...] = ()
    #: ``(node_id, reason)`` for a step left alone -- already moved off
    #: ``planned`` by a previous run of this same apply, or by anything
    #: else, since the last report was built.
    skipped: tuple[tuple[str, str], ...] = ()
    #: INFRA-609: per cancelled step, the dependants' prerequisite links
    #: the cancellation moved or removed (``CancelledPrerequisiteRelease``
    #: ``as_dict``), keyed by node id; only steps that released anything.
    released: tuple[tuple[str, dict[str, Any]], ...] = ()

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "applied": [
                {"node_id": node_id, "state": state}
                for node_id, state in self.applied
            ],
            "skipped": [
                {"node_id": node_id, "reason": reason}
                for node_id, reason in self.skipped
            ],
        }
        if self.released:
            result["released_prerequisites"] = [
                {"node_id": node_id, **release}
                for node_id, release in self.released
            ]
        return result


def _planned_issue_bound_nodes(
    database: Database, project_key: str
) -> list[tuple[str, str]]:
    """Every ``planned`` roadmap node in ``project_key`` bound to an
    issue id with no ``admitted_issues`` row -- the same "never admitted"
    gap :class:`~hermes_orchestrator.graph_auto_admit.GraphAutoAdmit`
    targets for its narrower ``ready``-only candidate set, widened here
    to every planned node regardless of computed readiness (see module
    docstring)."""

    rows = database.execute(
        "SELECT node_id, issue_id FROM work_nodes "
        "WHERE project_key = ? AND state = 'planned' AND issue_id IS NOT NULL "
        "AND NOT EXISTS ("
        "SELECT 1 FROM admitted_issues a WHERE a.issue_id = work_nodes.issue_id"
        ")",
        (project_key,),
    ).fetchall()
    return [(str(row["node_id"]), str(row["issue_id"])) for row in rows]


def _auto_admitted_unclaimed_nodes(
    database: Database, project_key: str
) -> dict[str, str]:
    """``issue_id -> node_id`` for every ``planned`` roadmap node in
    ``project_key`` whose issue GraphAutoAdmit admitted, is still
    ``queued``, and holds no active work claim."""

    rows = database.execute(
        "SELECT n.node_id, n.issue_id FROM work_nodes n "
        "JOIN admitted_issues a ON a.issue_id = n.issue_id "
        "WHERE n.project_key = ? AND n.state = 'planned' "
        "AND a.state = 'queued' AND a.instruction_id = ? || ':' || n.issue_id "
        "AND NOT EXISTS (SELECT 1 FROM work_claims c "
        "WHERE c.issue_id = n.issue_id AND c.state = 'active')",
        (project_key, GRAPH_AUTO_ADMIT_REQUESTER),
    ).fetchall()
    return {str(row["issue_id"]): str(row["node_id"]) for row in rows}


def _known_issue_ids(database: Database) -> set[str]:
    """Every issue id already represented ANYWHERE in the graph -- as a
    node (any project, any state, bound or not yet admitted) or as an
    admitted issue (any project, any state). Deliberately not scoped to
    one ``project_key``: several projects share one Linear team (e.g.
    ``agent-orchestration``, ``harness-runtime-environments``,
    ``harness-delivery-migration`` and ``harness-lab`` all route through
    ``infrastructure``), and an issue already added under a sibling
    project is not missing just because this project's own graph does
    not carry it. Safe as a flat, unscoped union: Linear issue ids are
    team-prefixed (``TEAM-123``), so a team's issues cannot collide with
    another team's regardless of which project row they happen to sit
    under. An open Linear issue outside this set is the ``missing`` gap
    INFRA-572 names (AO's 13 never-added issues)."""

    rows = database.execute(
        "SELECT issue_id FROM work_nodes WHERE issue_id IS NOT NULL "
        "UNION "
        "SELECT issue_id FROM admitted_issues"
    ).fetchall()
    return {str(row["issue_id"]) for row in rows}


def _stale_planned_nodes(
    database: Database,
    project_key: str,
    *,
    now: datetime,
    stale_days: int,
) -> list[StaleStep]:
    cutoff = now - timedelta(days=stale_days)
    rows = database.execute(
        "SELECT node_id, issue_id, updated_at FROM work_nodes "
        "WHERE project_key = ? AND state = 'planned'",
        (project_key,),
    ).fetchall()
    stale: list[StaleStep] = []
    for row in rows:
        updated_at = str(row["updated_at"])
        parsed = datetime.fromisoformat(updated_at)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        if parsed > cutoff:
            continue
        issue_id = row["issue_id"]
        stale.append(
            StaleStep(
                node_id=str(row["node_id"]),
                issue_id=(str(issue_id) if issue_id is not None else None),
                updated_at=updated_at,
                age_days=(now - parsed).days,
            )
        )
    return sorted(stale, key=lambda step: step.node_id)


def build_report(
    database: Database,
    *,
    project_key: str,
    linear_reads: LinearBatchReads | None,
    team_reads: LinearTeamReads | None,
    team_id: str | None,
    stale_days: int = DEFAULT_STALE_DAYS,
    now: datetime | None = None,
    operator_assignee_id: str | None = None,
) -> ReconcileReport:
    """Read-only. Writes nothing to the database and calls no Linear
    mutation -- ``linear_reads``/``team_reads`` are read-only Protocols.

    ``linear_reads``/``team_reads`` are ``None`` to skip the corresponding
    check entirely rather than raising, so a dry run still reports
    whatever it can (``stale`` always; ``closable``/``missing`` whichever
    of the two readers were actually given) when Linear access is not
    fully available. A read that IS attempted but raises is caught here,
    isolated to its own set (``closable_error``/``missing_error``), and
    never stops the other set or the caller's ``--apply``: a transient
    failure on the ``missing`` read must not block closing steps the
    ``closable`` read already answered for. ``team_id`` is the caller's
    contract: pass a resolved Linear team id together with ``team_reads``,
    or neither -- ``team_reads`` is never given without a usable
    ``team_id``.
    """

    now = now or datetime.now(UTC)

    closable: list[ClosableStep] = []
    closable_error: str | None = None
    if linear_reads is None:
        closable_error = "linear issue reads skipped (--no-linear or unavailable)"
    else:
        try:
            candidates = _planned_issue_bound_nodes(database, project_key)
            issues = (
                linear_reads.get_issues([issue_id for _, issue_id in candidates])
                if candidates
                else {}
            )
        except Exception as error:
            closable_error = f"linear issue read failed: {error}"
        else:
            for node_id, issue_id in candidates:
                issue = issues.get(issue_id)
                if issue is None:
                    continue
                status = str(issue.status)
                if status in _LINEAR_TERMINAL_STATUSES:
                    target = "done" if status == _LINEAR_DONE_STATUS else "cancelled"
                    duplicate_of = getattr(issue, "duplicate_of", None)
                    cancel_reason, replaced_by = (
                        linear_cancellation(
                            database,
                            node_id=node_id,
                            project_key=project_key,
                            status=status,
                            duplicate_of=duplicate_of,
                        )
                        if target == "cancelled"
                        else (None, None)
                    )
                    closable.append(
                        ClosableStep(
                            node_id=node_id,
                            issue_id=issue_id,
                            status=status,
                            target_state=target,
                            cancel_reason=cancel_reason,
                            duplicate_of=(
                                duplicate_of if cancel_reason == "duplicate" else None
                            ),
                            replaced_by=replaced_by,
                        )
                    )
            closable.sort(key=lambda step: step.node_id)

    missing: list[MissingIssue] = []
    assigned_elsewhere: list[AssignedElsewhereStep] = []
    missing_error: str | None = None
    if team_reads is None:
        missing_error = "linear team reads skipped (--no-linear or unavailable)"
    else:
        try:
            open_issues = team_reads.list_open_issues(team_id)  # type: ignore[arg-type]
        except Exception as error:
            missing_error = f"linear team read failed: {error}"
        else:
            known = _known_issue_ids(database)
            for issue in open_issues:
                issue_id = str(issue.issue_id)
                if issue_id not in known:
                    missing.append(
                        MissingIssue(issue_id=issue_id, status=str(issue.status))
                    )
            missing.sort(key=lambda item: item.issue_id)
            auto_admitted = (
                _auto_admitted_unclaimed_nodes(database, project_key)
                if operator_assignee_id is not None
                else {}
            )
            for issue in open_issues:
                assignee = getattr(issue, "assignee_id", None)
                node_id = auto_admitted.get(str(issue.issue_id))
                if node_id and assignee and assignee != operator_assignee_id:
                    assigned_elsewhere.append(
                        AssignedElsewhereStep(
                            node_id=node_id,
                            issue_id=str(issue.issue_id),
                            assignee_id=str(assignee),
                        )
                    )
            assigned_elsewhere.sort(key=lambda item: item.node_id)

    stale = _stale_planned_nodes(
        database, project_key, now=now, stale_days=stale_days
    )

    return ReconcileReport(
        project_key=project_key,
        generated_at=now.isoformat(),
        stale_days=stale_days,
        closable=tuple(closable),
        missing=tuple(missing),
        stale=tuple(stale),
        assigned_elsewhere=tuple(assigned_elsewhere),
        closable_error=closable_error,
        missing_error=missing_error,
    )


def apply_closable(
    work_graph: WorkGraphStore, closable: Sequence[ClosableStep]
) -> ApplyResult:
    """Close every :class:`ClosableStep` through
    :meth:`~hermes_orchestrator.project_work_graph.WorkGraphStore.set_state`
    -- the SAME writer
    :class:`~hermes_orchestrator.graph_auto_admit.GraphAutoAdmit` already
    uses to close a Done/Canceled bound node, fenced on
    ``expected_state="planned"`` so a concurrent operator change (a
    ``blocked`` hold, say) is never overwritten.

    Idempotent on replay: a step already moved off ``planned`` -- by an
    earlier run of this same apply, by GraphAutoAdmit, or by an operator
    -- fails its CAS and is recorded ``skipped`` rather than raising, so
    replaying a stale report is always safe.
    """

    return _apply(
        work_graph,
        [
            (
                step.node_id,
                step.target_state,
                f"{APPLY_REQUESTER}: linear status {step.status}",
                # INFRA-609: the report's cancellation (reason and the
                # resolved Linear duplicate target); set_state re-checks
                # the replacement on its own transaction.
                step.cancel_reason,
                step.replaced_by,
            )
            for step in closable
        ],
    )


def apply_assigned_elsewhere(
    work_graph: WorkGraphStore, steps: Sequence[AssignedElsewhereStep]
) -> ApplyResult:
    """INFRA-601: park each step ``blocked`` with its visible reason,
    through the same fenced writer as :func:`apply_closable`."""

    return _apply(
        work_graph,
        [(step.node_id, "blocked", step.reason, None, None) for step in steps],
    )


def _apply(
    work_graph: WorkGraphStore,
    moves: Sequence[tuple[str, str, str, str | None, str | None]],
) -> ApplyResult:
    applied: list[tuple[str, str]] = []
    skipped: list[tuple[str, str]] = []
    released: list[tuple[str, dict[str, Any]]] = []
    for node_id, state, reason, cancel_reason, replaced_by in moves:
        try:
            release = work_graph.set_state(
                node_id,
                state,
                reason=reason,
                expected_state="planned",
                cancel_reason=cancel_reason,
                replaced_by=replaced_by,
            )
        except ValueError as error:
            skipped.append((node_id, str(error)))
            continue
        applied.append((node_id, state))
        if release:
            released.append((node_id, release.as_dict()))
    return ApplyResult(
        applied=tuple(applied), skipped=tuple(skipped), released=tuple(released)
    )
