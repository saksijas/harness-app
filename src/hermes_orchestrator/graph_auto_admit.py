"""Admit dependency-ready graph steps when a project's queue runs low.

INFRA-540: dispatch draws only from ``admitted_issues``, and the only
writer of that table was ``queue-add``. A Builder could therefore sit
idle while its project's work graph held planned, dependency-ready
steps, until someone refilled the queue by hand. This is the daemon's
per-project step that refills it.

Opt-in per project: a project with no ``auto_admit_low_water`` (or ``0``)
in ``config/projects.yaml`` is never touched.

One tick for one project:

1. Count admitted-and-unclaimed work: ``queued`` rows with no active
   ``work_claims`` row. At or above the low-water mark, stop. Nothing
   is read from Linear and nothing is written.
2. Build the project's work graph through ``scheduler.graph_snapshot``,
   the same snapshot ``work_context``'s ``ready_backlog``/
   ``graph_parked`` and dispatch read. A paused project stops here.
3. Candidates are roadmap steps the graph reports ``ready`` (stored
   ``planned`` with every prerequisite done), authorized, not optional,
   and bound to an issue id with no ``admitted_issues`` row at all.
   Rows are never deleted, so an issue the operator paused, blocked or
   completed out of the queue keeps its row and is never re-admitted
   here. A ``blocked`` step is not ``ready``.
4. Read every candidate's Linear issue in one batched read
   (``LinearIssueReader.get_issues``). If the read fails, stop: no
   admission and no graph mark this tick.
5. Rank candidates by plan priority, then Linear priority (Urgent
   first, none last), then graph creation order. Walking that order, a
   Done issue marks its step ``done`` and a cancelled or duplicate one
   marks it ``cancelled``, through ``WorkGraphStore.set_state`` fenced on
   the step still being ``planned`` -- a refused or lost mark is skipped,
   never fatal to the tick. Open issues are admitted until the mark is
   reached, through ``QueueService.admit`` with ``requested_by`` set to
   :data:`GRAPH_AUTO_ADMIT_REQUESTER`. A competing admission of the same
   issue that lands first makes ``admit`` refuse with ``AdmissionDenied``;
   the step is skipped: one admission, never two.
6. INFRA-601 correction 62e69fab packet 1: an open issue assigned in
   Linear to anyone other than the harness operator
   (``linear.assignee_ids["operator"]``) is never admitted here -- it
   is someone else's work, and the graph only offers admitted issues.
   It is skipped with a named reason that prints the ``queue-add``
   command by which the operator admits it explicitly; that admission
   then makes it selectable like any other. An unassigned issue is
   admitted as before; a Done/cancelled one is still marked.

Replay: an admitted step has a row and is no longer a candidate, and a
marked step is no longer ``planned``, so a second tick writes nothing.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from hermes_orchestrator.command_names import CLI_LAUNCHER
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.linear import _parse_priority
from hermes_orchestrator.project_work_graph import (
    ASSIGNED_ELSEWHERE_PREFIX,
    WorkGraphStore,
    WorkNode,
    linear_cancellation,
)
from hermes_orchestrator.queue import (
    _LINEAR_TERMINAL_STATUSES,
    AdmissionDenied,
    IdempotencyConflict,
    QueueService,
)
from hermes_orchestrator.scheduler import graph_snapshot

#: The ``requested_by`` recorded on every ``issue.admitted`` this module
#: writes, so an automatic admission is distinguishable from an
#: operator's.
GRAPH_AUTO_ADMIT_REQUESTER = "graph-auto-admit"

#: Admission priority when neither the graph step nor Linear names one.
#: Linear's "No priority" ranks after Low, so it is admitted as Low.
_UNSET_PRIORITY = 4

#: Sort rank for an absent plan or Linear priority: after every set one.
_UNRANKED = 5

_LINEAR_DONE_STATUS = "Done"


def assigned_elsewhere_reason(
    *, issue_id: str, project_key: str, assignee_id: str, priority: int
) -> str:
    """The named skip for a candidate assigned to someone else: who holds
    it, and the ``queue-add`` command that admits it explicitly."""

    return (
        f"{ASSIGNED_ELSEWHERE_PREFIX} (Linear assignee {assignee_id}), not the "
        "harness operator; never auto-admitted -- the operator admits it "
        f"explicitly with: {CLI_LAUNCHER} queue-add {issue_id} --project "
        f"{project_key} --priority {priority} --operator-instruction "
        "<instruction-id>"
    )


class LinearBatchReads(Protocol):
    """Read-only batched Linear issue reads
    (``linear.LinearIssueReader.get_issues``): identifier -> issue with
    ``status`` and ``priority``; an issue Linear did not return is absent,
    and an outage raises."""

    def get_issues(self, issue_ids: Sequence[str]) -> Mapping[str, Any]: ...


def configured_low_water(settings: Any, project_key: str) -> int:
    """The project's low-water mark: its ``auto_admit_low_water`` in
    ``config/projects.yaml``. Opt-in: absent or ``0`` means the step is
    off for that project."""

    projects = getattr(settings, "projects", None) or {}
    configured = getattr(projects.get(project_key), "auto_admit_low_water", None)
    return 0 if configured is None else int(configured)


@dataclass(frozen=True, slots=True)
class AutoAdmitReport:
    """What one :meth:`GraphAutoAdmit.tick` did for one project."""

    project_key: str
    low_water: int
    unclaimed: int
    admitted: tuple[str, ...] = ()
    #: ``(node_id, state)`` for every step marked terminal from Linear.
    marked: tuple[tuple[str, str], ...] = ()
    #: ``(issue_id, reason)`` for every candidate left alone this tick.
    skipped: tuple[tuple[str, str], ...] = ()
    #: ``(issue_id, reason)`` for the assigned-elsewhere skips (also in
    #: ``skipped``) this instance had not reported before, so the daemon
    #: names each once per assignee rather than every tick.
    held_first: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class _Candidate:
    node_id: str
    issue_id: str
    plan_priority: int | None
    order: int


class GraphAutoAdmit:
    """The daemon's per-project queue refill from the work graph."""

    def __init__(
        self,
        database: Database,
        *,
        queue: QueueService,
        work_graph: WorkGraphStore,
        linear_reads: LinearBatchReads,
        low_water: Callable[[str], int],
        slot_limits: Callable[[str], int],
        operator_assignee_id: str,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._queue = queue
        self._work_graph = work_graph
        self._linear_reads = linear_reads
        self._low_water = low_water
        self._slot_limits = slot_limits
        self._operator_assignee_id = operator_assignee_id
        self._held_reported: set[tuple[str, str]] = set()
        self._now = now or (lambda: datetime.now(UTC))

    def tick(self, project_key: str) -> AutoAdmitReport:
        mark = self._low_water(project_key)
        unclaimed = self._unclaimed(project_key)
        report = AutoAdmitReport(
            project_key=project_key, low_water=mark, unclaimed=unclaimed
        )
        if unclaimed >= mark:
            return report

        graph, _ = graph_snapshot(
            self._database,
            project_key,
            now=self._now(),
            slot_limit=self._slot_limits(project_key),
        )
        if graph.pause is not None:
            return report
        candidates = self._candidates(project_key, graph.nodes)
        if not candidates:
            return report
        try:
            issues = self._linear_reads.get_issues(
                [candidate.issue_id for candidate in candidates]
            )
        except Exception as error:
            # One failure stops this tick's reads: no admission and no
            # graph mark until Linear answers again.
            return AutoAdmitReport(
                project_key=project_key,
                low_water=mark,
                unclaimed=unclaimed,
                skipped=(("*", f"linear unavailable: {error}"),),
            )

        admitted: list[str] = []
        marked: list[tuple[str, str]] = []
        skipped: list[tuple[str, str]] = []
        held_first: list[tuple[str, str]] = []
        ranked: list[
            tuple[tuple[int, int, int], int, _Candidate, str, str | None, Any]
        ] = []
        for candidate in candidates:
            issue = issues.get(candidate.issue_id)
            if issue is None:
                skipped.append((candidate.issue_id, "not returned by linear"))
                continue
            linear_priority = _parse_priority(getattr(issue, "priority", None))
            rank = (
                candidate.plan_priority or _UNRANKED,
                linear_priority or _UNRANKED,
                candidate.order,
            )
            priority = candidate.plan_priority or linear_priority or _UNSET_PRIORITY
            assignee = getattr(issue, "assignee_id", None)
            ranked.append(
                (
                    rank,
                    priority,
                    candidate,
                    str(issue.status),
                    None if assignee is None else str(assignee),
                    issue,
                )
            )

        need = mark - unclaimed
        for _, priority, candidate, status, assignee, issue in sorted(
            ranked, key=lambda r: r[0]
        ):
            if status in _LINEAR_TERMINAL_STATUSES:
                state = "done" if status == _LINEAR_DONE_STATUS else "cancelled"
                # INFRA-609: why it was cancelled, and -- for a Linear
                # duplicate whose relation names an issue of this
                # project -- what replaces it; the same transaction
                # releases (moves) its dependants' links.
                cancel_reason, replaced_by = (
                    linear_cancellation(
                        self._database,
                        node_id=candidate.node_id,
                        project_key=project_key,
                        status=status,
                        duplicate_of=getattr(issue, "duplicate_of", None),
                    )
                    if state == "cancelled"
                    else (None, None)
                )
                try:
                    self._work_graph.set_state(
                        candidate.node_id,
                        state,
                        reason=f"{GRAPH_AUTO_ADMIT_REQUESTER}: linear status {status}",
                        # Fenced: an operator's concurrent change (a
                        # ``blocked`` hold) is never overwritten.
                        expected_state="planned",
                        cancel_reason=cancel_reason,
                        replaced_by=replaced_by,
                    )
                except ValueError as error:
                    skipped.append((candidate.issue_id, str(error)))
                    continue
                marked.append((candidate.node_id, state))
                continue
            if assignee is not None and assignee != self._operator_assignee_id:
                reason = assigned_elsewhere_reason(
                    issue_id=candidate.issue_id,
                    project_key=project_key,
                    assignee_id=assignee,
                    priority=priority,
                )
                skipped.append((candidate.issue_id, reason))
                if (candidate.issue_id, assignee) not in self._held_reported:
                    self._held_reported.add((candidate.issue_id, assignee))
                    held_first.append((candidate.issue_id, reason))
                continue
            if len(admitted) >= need:
                continue
            try:
                self._queue.admit(
                    AdmissionRequest(
                        issue_id=candidate.issue_id,
                        project_key=project_key,
                        linear_priority=priority,
                        # The only authority value ``admit`` accepts; the
                        # residual follow-up admission uses it the same way.
                        # ``requested_by`` records who actually asked.
                        admitted_by="operator",
                        instruction_id=(
                            f"{GRAPH_AUTO_ADMIT_REQUESTER}:{candidate.issue_id}"
                        ),
                        requested_by=GRAPH_AUTO_ADMIT_REQUESTER,
                    )
                )
            except (AdmissionDenied, IdempotencyConflict) as error:
                skipped.append((candidate.issue_id, str(error)))
                continue
            admitted.append(candidate.issue_id)

        return AutoAdmitReport(
            project_key=project_key,
            low_water=mark,
            unclaimed=unclaimed,
            admitted=tuple(admitted),
            marked=tuple(marked),
            skipped=tuple(skipped),
            held_first=tuple(held_first),
        )

    def _unclaimed(self, project_key: str) -> int:
        row = self._database.execute(
            "SELECT COUNT(*) AS n FROM admitted_issues a "
            "WHERE a.project_key = ? AND a.state = ? AND NOT EXISTS ("
            "SELECT 1 FROM work_claims c WHERE c.issue_id = a.issue_id "
            "AND c.state = 'active')",
            (project_key, IssueState.QUEUED.value),
        ).fetchone()
        return int(row["n"])

    def _candidates(
        self, project_key: str, nodes: tuple[WorkNode, ...]
    ) -> list[_Candidate]:
        ready = {
            node.node_id: str(node.issue_id)
            for node in nodes
            if node.kind == "roadmap"
            and node.state == "ready"
            and node.issue_id
            and node.authorized
            and not node.optional
        }
        if not ready:
            return []
        rows = self._database.execute(
            "SELECT n.node_id, n.plan_priority FROM work_nodes n "
            "WHERE n.project_key = ? AND NOT EXISTS ("
            "SELECT 1 FROM admitted_issues a WHERE a.issue_id = n.issue_id) "
            "ORDER BY n.created_at, n.node_id",
            (project_key,),
        ).fetchall()
        candidates: list[_Candidate] = []
        seen: set[str] = set()
        for row in rows:
            node_id = str(row["node_id"])
            issue_id = ready.get(node_id)
            if issue_id is None or issue_id in seen:
                continue
            seen.add(issue_id)
            candidates.append(
                _Candidate(
                    node_id=node_id,
                    issue_id=issue_id,
                    plan_priority=_parse_priority(row["plan_priority"]),
                    order=len(candidates),
                )
            )
        return candidates
