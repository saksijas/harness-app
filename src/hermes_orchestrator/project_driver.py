"""The durable project-completion contract (INFRA-215).

Hermes owns an event-driven project driver until every explicitly
admitted issue of a project is terminal (done or cancelled) or waiting
on a real operator decision or external dependency. This module is the
PURE read side of that contract: given only durable rows already
committed by other subsystems, it derives what state a project's batch
of admitted work is in and what Hermes should do next. Nothing here
writes anything; every caller that acts on :func:`batch_status` or
:func:`replenishment_targets` performs its own durable write through
its own existing, independently tested path (``QueueService``,
``LeadTerminalWakes``, ...).

Table choices, and why each was picked over a sibling table that looks
similar:

* ``admitted_issues`` is the ONLY source of admitted issue identity and
  state. A project's batch is exactly its rows here -- never Linear,
  never an in-memory queue snapshot.
* Terminal issue states: :class:`~hermes_orchestrator.domain.IssueState`
  defines only ``done`` as a genuinely finished completion state today;
  there is no ``cancelled`` member and no admission/queue path in this
  codebase currently writes one. ``admitted_issues.state`` is a plain
  TEXT column, not a foreign key onto the enum, so :data:`TERMINAL_ISSUE_STATES`
  recognizes the literal string ``"cancelled"`` defensively alongside
  ``IssueState.DONE`` -- ready for an operator-cancellation path the
  issue text names but that does not exist yet, without requiring a
  schema or enum change to land this contract.
* ``runnable`` is ``queued`` AND dependency-ready -- INFRA-280: derived
  from the work graph's own prerequisite edges via
  ``project_work_graph.issue_dependency_readiness`` rather than read
  from the persisted ``admitted_issues.dependency_ready`` column, which
  no reader in this module consults any more -- AND not presently the
  subject of a pending ``operator_decisions`` row -- an issue awaiting
  an explicit operator choice is not safe to dispatch even though its
  dependency is otherwise satisfied.
* ``pending_candidates`` reads ``wake_deliveries``: a row's ``state``
  walks ``pending -> claimed -> delivered -> admitted -> completed``
  (``codex_merger.py``). :data:`PENDING_CANDIDATE_WAKE_STATES` is the ONE
  named set of those four in-flight values -- ``explain.py``'s per-issue
  diagnosis counts and renders against this SAME set, so the two
  surfaces can never disagree about which wakes are still pending.
  Every other durable state (``completed``, ``rejected``, ``deferred``,
  ``stalled``, ``review_held``, ``publication_refused``) is excluded
  here as no longer a pending candidate, even though several of those
  are non-terminal in their own right (see
  :class:`~hermes_orchestrator.transport_state.WakeDeliveryState`).
* ``pending_corrections`` reads ``lead_corrections`` (state ``pending``
  vs. ``acknowledged``, per ``lead_outbox.py``): a correction packet
  the lead has not yet acknowledged and acted on.
* ``pending_merges`` unions two tables that both represent "a verdict
  exists and settlement has not finished": ``merge_settlements`` rows
  short of the terminal ``settled``/``failed`` states (``recorded``,
  ``merging``, ``merged`` -- the verdict is recorded through the
  GitHub-crossing mutation but the durable window is not yet
  journaled), and ``submitted_verdicts`` rows still ``submitted`` (a
  durably persisted verdict whose settlement transaction has not yet
  run). Both are transient by construction; a batch is never complete
  while either is nonzero.
* ``live_leases`` reads ``worktree_leases`` with ``state = 'active'``
  per the caller's exact instruction -- the lease's own teardown states
  (``checkpointed``, ``reclaiming``) are transient waypoints toward
  ``reclaimed`` and are expected to drain on the very next
  reconciliation pass, so counting only ``active`` keeps this a cheap,
  single-predicate read exactly as specified.
* ``operator_decisions`` with ``status = 'pending'`` is the only durable
  record of "waiting on a real operator decision" this codebase has
  today; a concrete external dependency (an outage, a third-party
  approval) has no table of its own yet, so :attr:`BatchStatus.blocker`
  only ever names a pending operator decision.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.execution_occupancy import active_workers
from hermes_orchestrator.operator_decisions import GATING_PENDING_DECISION_SQL
from hermes_orchestrator.project_pauses import read_pause
from hermes_orchestrator.transport_state import WakeDeliveryState

#: Issue states this batch treats as genuinely finished. See the module
#: docstring for why ``"cancelled"`` is included even though
#: :class:`IssueState` defines no such member yet.
TERMINAL_ISSUE_STATES = frozenset({IssueState.DONE.value, "cancelled"})

#: Reviewer correction (one definition of a pending candidate wake): the
#: ONE named set of ``wake_deliveries.state`` values a candidate is still
#: genuinely in flight under -- ``pending_candidates`` below and
#: ``explain.py``'s per-issue diagnosis both count/classify against this
#: SAME set, so the two surfaces can never disagree. ``'superseded'`` is
#: not a real ``wake_deliveries.state`` value (see
#: :class:`~hermes_orchestrator.transport_state.WakeDeliveryState`) and
#: is deliberately never part of it.
PENDING_CANDIDATE_WAKE_STATES: frozenset[str] = frozenset(
    {
        WakeDeliveryState.PENDING.value,
        WakeDeliveryState.CLAIMED.value,
        WakeDeliveryState.DELIVERED.value,
        WakeDeliveryState.ADMITTED.value,
    }
)

#: Owned literal (like ``operator_decisions.GATING_PENDING_DECISION_SQL``):
#: inlined rather than bound, since the set is code-owned, never caller
#: input.
_PENDING_CANDIDATE_WAKE_STATES_SQL = ", ".join(
    f"'{state}'" for state in sorted(PENDING_CANDIDATE_WAKE_STATES)
)

#: INFRA-358: this module used to keep its OWN literal copy of the
#: lifecycle pair ``(in_development, review)`` and count
#: ``admitted_issues`` rows in it as "the development lane". That
#: duplicate is exactly how the deployed 6/6 defect stayed invisible in
#: replenishment.
#:
#: INFRA-359: replenishment headroom now calls the ONE canonical
#: per-EXECUTION worker count
#: (``execution_occupancy.active_workers``) -- there is no local
#: capacity rule here at all, and an issue's own lifecycle state never
#: contributes to headroom.


@dataclass(frozen=True, slots=True)
class BatchStatus:
    """The durable, point-in-time shape of one project's admitted batch."""

    project_key: str
    admitted: tuple[str, ...]
    terminal: tuple[str, ...]
    active: tuple[tuple[str, str], ...]
    runnable: tuple[str, ...]
    pending_candidates: int
    pending_corrections: int
    pending_merges: int
    live_leases: int
    next_action: str
    blocker: str | None
    complete: bool


def _active_worker_count(database: Database, project_key: str) -> int:
    """Current Builder WORKERS in this project -- every live execution
    plus every unpaired launch reservation, project-wide.

    INFRA-359: the same predicate dispatch, targeting, the work graph
    and the scheduler use -- never an issue count. An issue with
    unresolved corrections, a held review, or many queued lanes
    contributes nothing here; only a live ``lead_children`` execution
    or an unpaired ``subagent_packets`` reservation does.
    """

    return active_workers(database, project_key=project_key).count


def _lane_headroom(
    database: Database, project_key: str, *, slot_limit: int
) -> int:
    """Free Builder worker slots, under the ONE authoritative limit.

    ``slot_limit`` (INFRA-358 correction 362ca8b2 P2) is REQUIRED: the
    caller's resolved ``execution_occupancy.configured_slot_limit``.
    There is no default here -- an un-threaded caller used to silently
    report headroom against the contract bound of six.
    """

    return max(0, slot_limit - _active_worker_count(database, project_key))


def _ranked_runnable(
    database: Database,
    project_key: str,
    *,
    priority_ceiling: int | None = None,
    now: datetime | None = None,
) -> tuple[str, ...]:
    """Runnable issue ids, ranked the way the queue ranks them.

    Mirrors ``QueueService.list_ranked``'s ordering (priority ASC,
    admitted_at ASC, overlap_risk ASC, issue_id ASC) but, unlike that
    method, is scoped to exactly one project and to genuinely
    dispatchable rows -- ``list_ranked`` returns every project's
    ``queued``/``blocked`` rows regardless of readiness, which is the
    right shape for its own callers but the wrong shape here.

    INFRA-280: "dependency-ready" is derived from the work graph's own
    prerequisite edges (``project_work_graph.issue_dependency_readiness``)
    instead of filtered in SQL on the persisted ``dependency_ready``
    column -- the column's value is never consulted. ``now`` defaults
    to the current time so existing callers that never had a clock to
    pass (``lead_wakes.py``) keep working unchanged; a caller that
    already holds one (``batch_status``) threads it through so every
    read in one tick shares the same graph snapshot time.
    """

    # Local import: ``project_work_graph`` imports ``cells``, which
    # imports ``project_driver`` (this module) for ``TERMINAL_ISSUE_STATES``
    # -- a module-level import here would cycle.
    from hermes_orchestrator.project_work_graph import issue_dependency_readiness

    query = (
        "SELECT issue_id FROM admitted_issues WHERE project_key = ? "
        "AND state = ? "
        "AND issue_id NOT IN ("
        "SELECT issue_id FROM operator_decisions "
        # INFRA-402: shared gate predicate (informational categories
        # never remove an issue from the runnable ranking).
        f"WHERE project_key = ? AND {GATING_PENDING_DECISION_SQL})"
    )
    params: list[object] = [project_key, IssueState.QUEUED.value, project_key]
    if priority_ceiling is not None:
        query += " AND priority <= ?"
        params.append(priority_ceiling)
    query += " ORDER BY priority ASC, admitted_at ASC, overlap_risk ASC, issue_id ASC"
    rows = database.execute(query, tuple(params)).fetchall()
    readiness = issue_dependency_readiness(
        database, project_key, now=now or datetime.now(UTC)
    )
    return tuple(
        str(row["issue_id"])
        for row in rows
        if readiness[str(row["issue_id"])].ready
    )


def replenishment_targets(
    database: Database,
    project_key: str,
    *,
    priority_ceiling: int | None = None,
    now: datetime | None = None,
    slot_limit: int,
) -> tuple[str, ...]:
    """Runnable issue ids ready to dispatch right now, up to lane headroom.

    Ranked exactly as the queue ranks them. Excludes any issue already
    bound to a live (non-``reclaimed``) ``worktree_leases`` row -- that
    is work already in progress, not work to (re-)dispatch. An optional
    ``priority_ceiling`` additionally excludes issues this call's
    resource evidence does not yet authorize; omitted, every runnable
    issue up to headroom is a target (the shape :func:`batch_status`
    needs, which has no resource-sample concept of its own). ``now``
    (INFRA-280) is forwarded to the graph-derived readiness check in
    :func:`_ranked_runnable`; omitted, it defaults to the current time.
    """

    headroom = _lane_headroom(database, project_key, slot_limit=slot_limit)
    if headroom <= 0:
        return ()
    runnable = _ranked_runnable(
        database, project_key, priority_ceiling=priority_ceiling, now=now
    )
    if not runnable:
        return ()
    leased = {
        str(row["issue_id"])
        for row in database.execute(
            "SELECT issue_id FROM worktree_leases WHERE project_key = ? "
            "AND state != 'reclaimed'",
            (project_key,),
        ).fetchall()
    }
    targets = tuple(issue_id for issue_id in runnable if issue_id not in leased)
    return targets[:headroom]


def _pending_operator_decision_issue(
    database: Database, project_key: str
) -> str | None:
    row = database.execute(
        "SELECT issue_id FROM operator_decisions WHERE project_key = ? "
        f"AND {GATING_PENDING_DECISION_SQL} "
        "ORDER BY recorded_at ASC, decision_id ASC LIMIT 1",
        (project_key,),
    ).fetchone()
    return str(row["issue_id"]) if row is not None else None


def batch_status(
    database: Database,
    project_key: str,
    *,
    now: datetime,
    slot_limit: int,
) -> BatchStatus:
    """Derive one project's batch status from durable rows only.

    See the module docstring for exactly which table backs each field.
    ``next_action``/``blocker`` also read ``project_pauses``
    (INFRA-410): a project under a durable operator pause reports that
    pause and ``blocker="project_paused"``, never a dispatch
    instruction and never "no admitted work".
    """

    if now.tzinfo is None:
        raise ValueError("batch status time must be timezone-aware")

    admitted_rows = database.execute(
        "SELECT issue_id, state FROM admitted_issues WHERE project_key = ? "
        "ORDER BY issue_id ASC",
        (project_key,),
    ).fetchall()
    admitted = tuple(str(row["issue_id"]) for row in admitted_rows)
    terminal = tuple(
        str(row["issue_id"])
        for row in admitted_rows
        if str(row["state"]) in TERMINAL_ISSUE_STATES
    )
    active = tuple(
        (str(row["issue_id"]), str(row["state"]))
        for row in admitted_rows
        if str(row["state"]) not in TERMINAL_ISSUE_STATES
    )
    runnable = _ranked_runnable(database, project_key, now=now)

    pending_candidates = int(
        database.scalar(
            "SELECT COUNT(*) FROM wake_deliveries WHERE project_key = ? "
            f"AND state IN ({_PENDING_CANDIDATE_WAKE_STATES_SQL})",
            (project_key,),
        )
        or 0
    )
    pending_corrections = int(
        database.scalar(
            "SELECT COUNT(*) FROM lead_corrections WHERE project_key = ? "
            "AND state = 'pending'",
            (project_key,),
        )
        or 0
    )
    pending_merges = int(
        database.scalar(
            "SELECT COUNT(*) FROM merge_settlements WHERE project_key = ? "
            "AND state IN ('recorded', 'merging', 'merged')",
            (project_key,),
        )
        or 0
    ) + int(
        database.scalar(
            "SELECT COUNT(*) FROM submitted_verdicts WHERE project_key = ? "
            "AND state = 'submitted'",
            (project_key,),
        )
        or 0
    )
    live_leases = int(
        database.scalar(
            "SELECT COUNT(*) FROM worktree_leases WHERE project_key = ? "
            "AND state = 'active'",
            (project_key,),
        )
        or 0
    )

    complete = (
        bool(admitted)
        and not active
        and pending_candidates == 0
        and pending_corrections == 0
        and pending_merges == 0
        and live_leases == 0
    )

    decision_issue = _pending_operator_decision_issue(database, project_key)
    blocker = (
        f"operator_decision:{decision_issue}" if decision_issue is not None else None
    )

    if not admitted:
        next_action = "idle:no_admitted_work"
    elif complete:
        next_action = "complete"
    else:
        headroom = _lane_headroom(database, project_key, slot_limit=slot_limit)
        if runnable and headroom > 0:
            targets = replenishment_targets(
                database, project_key, now=now, slot_limit=slot_limit
            )
            next_action = "replenish:" + ",".join(targets)
        elif (
            pending_candidates + pending_corrections + pending_merges > 0
            and not runnable
        ):
            next_action = "await_review"
        elif decision_issue is not None:
            next_action = f"await_operator_decision:{decision_issue}"
        else:
            next_action = "await_children"

    # INFRA-410: a durable operator pause is the answer to "what next",
    # and it is the LAST word -- every next_action above assumes work
    # may be dispatched at all. Without this the dashboard's Batch
    # panel told the operator to replenish a project they had
    # deliberately wound down, or (with nothing admitted) reported the
    # literal "no work" this issue forbids. One read of the same row
    # every other pause surface reads; no new state.
    pause = read_pause(database, project_key)
    if pause is not None:
        next_action = pause.describe()
        # An obligation SURVIVES the pause: answering a pending operator
        # decision is exactly what makes the project dispatchable again
        # on resume, and ``blocker`` is the one field that names it on
        # both consumers (the dashboard Batch panel and Photon's
        # blockers detail). The pause has already taken ``next_action``.
        blocker = blocker or "project_paused"

    return BatchStatus(
        project_key=project_key,
        admitted=admitted,
        terminal=terminal,
        active=active,
        runnable=runnable,
        pending_candidates=pending_candidates,
        pending_corrections=pending_corrections,
        pending_merges=pending_merges,
        live_leases=live_leases,
        next_action=next_action,
        blocker=blocker,
        complete=complete,
    )
