"""INFRA-544 (correction 85b5532d): return an ORPHANED ``in_development``
admission to ``queued``.

``explain``/``stuck`` report ``development_without_claim`` for an issue
whose admission says ``in_development`` while nothing is working it: no
active work claim, and no unresolved correction (a correction routes to
``candidate submit --correction`` instead). Before this module the only
repair was a hand ``sqlite3 UPDATE``.

:func:`requeue_orphaned_issue` is that repair, and nothing more. It
moves exactly one ``admitted_issues`` row from ``in_development`` to
``queued`` -- ``priority``, ``instruction_id`` and ``dependency_ready``
survive untouched -- through
:meth:`~hermes_orchestrator.queue.QueueService.transition_if_in`, which
appends the one ``issue.transitioned`` event. It never closes a claim,
supersedes an assignment, releases a lease or touches Linear: whenever
ANY of those still says work is live, it refuses with a typed
``reason`` and writes nothing, so it can only ever act on an issue
nobody holds. An ``active``/``checkpointed`` lease with no process in
its checkout is left in place: ``target-issue`` reattaches it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_outbox import UNRESOLVED_CORRECTION_STATES
from hermes_orchestrator.processes import ACTIVE_STATES as PROCESS_ACTIVE_STATES
from hermes_orchestrator.queue import QueueService, TransitionOutcome
from hermes_orchestrator.worktrees import (
    _PACKET_NONTERMINAL_STATES,
    OBLIGATION_QUERIES,
)

#: The actor the ``issue.transitioned`` event records.
REQUEUE_ACTOR = "issue-requeue"


class IssueRequeueRefused(RuntimeError):
    """Raised when a predicate fails; no write has occurred.

    ``reason`` is a short stable snake_case code a caller branches on.
    """

    def __init__(self, reason: str, message: str | None = None) -> None:
        super().__init__(message or reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class IssueRequeueResult:
    """The durable outcome of one requeue (or its replay)."""

    issue_id: str
    project_key: str
    previous_state: str
    state: str
    #: ``False`` for a replay: the issue was already ``queued`` and
    #: nothing was written.
    changed: bool
    event_id: str | None


#: The ``issue.transitioned`` reason the requeue records.
REQUEUE_REASON = (
    "orphaned in_development: no claim, reclaiming lease, process, "
    "assignment, packet, child, correction, wake, review, work node or "
    "CI repair"
)


def _in(values: tuple[str, ...] | frozenset[str]) -> str:
    return ", ".join("?" for _ in values)


def requeue_orphaned_issue(
    database: Database,
    events: EventStore,
    *,
    project_key: str,
    issue_id: str,
    now: Callable[[], datetime] | None = None,
) -> IssueRequeueResult:
    """Move ``issue_id`` from ``in_development`` to ``queued``.

    Runs inside ONE ``database.transaction()`` (``BEGIN IMMEDIATE``), so
    every predicate below is proven under the write lock and a competing
    writer serializes behind it. In order:

    1. The admission row exists for ``project_key`` (``issue_not_found``).
    2. Already ``queued``: a replay -- returns ``changed=False`` and
       writes nothing. Any other state than ``in_development`` refuses
       ``requeue_issue_not_in_development``.
    3. Nothing live holds the issue. Each check is the worktree
       custodian's own obligation (``worktrees.OBLIGATION_QUERIES``, or
       its registry ``process_active`` read) wherever one exists:
       ``requeue_live_claim``, ``requeue_live_lease`` (a lease that is
       ``reclaiming``: an ``active``/``checkpointed`` lease is kept, and
       ``target-issue`` reattaches it), ``requeue_process_active`` (a
       registry-active process whose cwd is inside a non-reclaimed
       checkout of the issue), ``requeue_live_assignment`` (published --
       unacknowledged -- or acknowledged), ``requeue_live_child``
       (checked before its packet), ``requeue_live_packet``,
       ``requeue_unresolved_correction`` (on the
       newest lease's branch, as ``explain`` scopes it),
       ``requeue_candidate_wake_pending``, ``requeue_review_open``,
       ``requeue_work_node_active``, and, per lease branch,
       ``requeue_ci_repair_wake`` and ``requeue_ci_repair_custody``.
    4. ``QueueService.transition_if_in(..., QUEUED, from_states=
       {IN_DEVELOPMENT})`` on the same connection: the one queue write
       path, with its ``issue.transitioned`` event. Anything but
       ``ACCEPTED_CHANGED`` refuses ``requeue_issue_state_changed`` and
       rolls the transaction back.
    """

    queue = QueueService(
        database,
        events,
        registered_projects=(project_key,),
        now=now or (lambda: datetime.now(UTC)),
    )
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT state FROM admitted_issues "
            "WHERE issue_id = ? AND project_key = ?",
            (issue_id, project_key),
        ).fetchone()
        if row is None:
            raise IssueRequeueRefused(
                "issue_not_found",
                f"issue {issue_id!r} is not admitted to project {project_key!r}",
            )
        state = str(row["state"])
        if state == IssueState.QUEUED.value:
            return IssueRequeueResult(
                issue_id=issue_id,
                project_key=project_key,
                previous_state=state,
                state=state,
                changed=False,
                event_id=None,
            )
        if state != IssueState.IN_DEVELOPMENT.value:
            raise IssueRequeueRefused(
                "requeue_issue_not_in_development",
                f"issue {issue_id!r} is {state}, not in_development",
            )
        _refuse_live_work(connection, project_key, issue_id)
        outcome = queue.transition_if_in(
            connection,
            issue_id,
            IssueState.QUEUED,
            from_states={IssueState.IN_DEVELOPMENT},
            actor=REQUEUE_ACTOR,
            reason=REQUEUE_REASON,
        )
        if outcome is not TransitionOutcome.ACCEPTED_CHANGED:
            raise IssueRequeueRefused(
                "requeue_issue_state_changed",
                f"issue {issue_id!r} changed state before it could be requeued",
            )
        event = connection.execute(
            "SELECT event_id FROM events WHERE aggregate_type = 'issue' "
            "AND aggregate_id = ? AND event_type = 'issue.transitioned' "
            "ORDER BY sequence DESC LIMIT 1",
            (issue_id,),
        ).fetchone()
    return IssueRequeueResult(
        issue_id=issue_id,
        project_key=project_key,
        previous_state=IssueState.IN_DEVELOPMENT.value,
        state=IssueState.QUEUED.value,
        changed=True,
        event_id=None if event is None else str(event["event_id"]),
    )


def _refuse_live_work(
    connection: Any,
    project_key: str,
    issue_id: str,
    *,
    allow: frozenset[str] = frozenset(),
) -> None:
    """Raise the first live-work refusal; read-only.

    ``allow`` (INFRA-569) names refusal reasons the caller tolerates:
    ``work park`` holds an issue whose claim and idle acknowledged
    assignment are the only holders, so it passes the claim and
    assignment reasons and still refuses on every other one.
    """

    leases = connection.execute(
        "SELECT lease_id, path, branch, state FROM worktree_leases "
        "WHERE project_key = ? AND issue_id = ? AND state != 'reclaimed' "
        "ORDER BY acquired_at ASC, rowid ASC",
        (project_key, issue_id),
    ).fetchall()
    newest = leases[-1] if leases else None

    def refuse(reason: str, held: object) -> None:
        if reason in allow:
            return
        raise IssueRequeueRefused(
            reason, f"issue {issue_id!r} is not orphaned: {reason} {held!s}"
        )

    def first(query: str, params: tuple[object, ...]) -> object | None:
        found = connection.execute(query, params).fetchone()
        return None if found is None else found[0]

    if (held := first(OBLIGATION_QUERIES["claim_active"], (project_key, issue_id))):
        refuse("requeue_live_claim", held)
    for lease in leases:
        if str(lease["state"]) == "reclaiming":
            refuse("requeue_live_lease", lease["lease_id"])
    paths = [Path(str(lease["path"])) for lease in leases]
    for process in connection.execute(
        "SELECT lease_id, cwd FROM process_leases "
        f"WHERE state IN ({_in(PROCESS_ACTIVE_STATES)}) "
        "ORDER BY acquired_at ASC, rowid ASC",
        PROCESS_ACTIVE_STATES,
    ).fetchall():
        cwd = process["cwd"]
        if cwd is not None and any(Path(cwd).is_relative_to(p) for p in paths):
            refuse("requeue_process_active", process["lease_id"])
    lease_id = None if newest is None else str(newest["lease_id"])
    checks: list[tuple[str, str, tuple[object, ...]]] = [
        (
            "requeue_live_assignment",
            OBLIGATION_QUERIES["assignment_live"],
            (lease_id, project_key, issue_id),
        ),
        # the child first: it runs a nonterminal packet, so the packet
        # check alone would always report it as ``requeue_live_packet``
        (
            "requeue_live_child",
            OBLIGATION_QUERIES["child_started"],
            (project_key, issue_id),
        ),
        (
            "requeue_live_packet",
            "SELECT packet_id FROM subagent_packets WHERE project_key = ? "
            f"AND issue_id = ? AND state IN ({_in(_PACKET_NONTERMINAL_STATES)})",
            (project_key, issue_id, *_PACKET_NONTERMINAL_STATES),
        ),
        (
            "requeue_unresolved_correction",
            "SELECT correction_id FROM lead_corrections WHERE project_key = ? "
            f"AND issue_id = ? AND state IN ({_in(UNRESOLVED_CORRECTION_STATES)})"
            + ("" if newest is None else " AND branch = ?"),
            (
                project_key,
                issue_id,
                *UNRESOLVED_CORRECTION_STATES,
                *(() if newest is None else (str(newest["branch"]),)),
            ),
        ),
        (
            "requeue_candidate_wake_pending",
            OBLIGATION_QUERIES["wake_pending"],
            (project_key, issue_id),
        ),
        (
            "requeue_review_open",
            OBLIGATION_QUERIES["review_open"],
            (project_key, issue_id),
        ),
        (
            "requeue_work_node_active",
            OBLIGATION_QUERIES["work_node_active"],
            (project_key, issue_id, f"issue:{issue_id}"),
        ),
    ]
    for lease in leases:
        branch = str(lease["branch"])
        checks.append(
            (
                "requeue_ci_repair_wake",
                OBLIGATION_QUERIES["ci_repair_wake"],
                (project_key, branch),
            )
        )
        checks.append(
            (
                "requeue_ci_repair_custody",
                OBLIGATION_QUERIES["ci_repair_custody"],
                (project_key, branch),
            )
        )
    for reason, query, params in checks:
        if (held := first(query, params)) is not None:
            refuse(reason, held)
