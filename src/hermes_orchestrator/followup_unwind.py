"""INFRA-270 item 5: unwind/reassignment lifecycle for a mismatched
HARNESS-lane follow-up.

``issue_targeting.target_harness_followup`` attaches an explicitly
admitted, dependency-ready issue to a live HARNESS-lane cell as a
second, lane-preserving work item: it publishes a ``lead_assignments``
packet (``LeadAssignments.publish_in``), advances ``admitted_issues``
to ``in_development``, opens a ``work_claims`` row with
``role='harness'``, and journals ``issue.targeted`` /
``issue_targeting.instruction``. Some such follow-ups turn out to be
product-implementation issues the harness role can never execute.

This module is the inverse of that attachment -- never a completion,
never a loss. :func:`unwind_harness_followup` supersedes the live
harness assignment(s) for the issue on that cell (mirroring
``LeadAssignments.publish_in``'s own supersede UPDATE and
``assignment.superseded`` event shape), closes that cell's active
``work_claims`` row(s) for the issue (never another cell's claim on
the same issue), and returns the issue's ``admitted_issues`` row from
``in_development`` back to ``queued`` -- untouched otherwise
(``dependency_ready``, ``priority``, ``instruction_id`` all survive)
-- so an ordinary development-lane ``target_issue`` call can pick it
up. ``project_cells``, ``profile_leases``, ``worktree_leases``, and
Linear are never read or written here; this is purely a HARNESS-lane
assignment/claim/queue-state unwind.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from hermes_orchestrator.assignment_kinds import PRODUCT_IMPLEMENTATION
from hermes_orchestrator.cells import HARNESS_LANE
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.work_claims import WorkClaims


class FollowupUnwindRefused(RuntimeError):
    """Raised when any durable predicate fails; no write has occurred.

    Shaped like ``issue_targeting.IssueTargetingRefused`` -- a single
    exception type a caller can catch and print -- but additionally
    carries a short, stable, snake_case ``.reason`` code so a CLI
    caller can branch on the failure kind rather than parse the
    message.
    """

    def __init__(self, reason: str, message: str | None = None) -> None:
        super().__init__(message or reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class FollowupUnwindResult:
    """The durable outcome of one unwind."""

    issue_id: str
    cell_id: str
    superseded_assignment_ids: tuple[str, ...]
    closed_claim_ids: tuple[str, ...]
    issue_state_after: str
    event_id: str


def unwind_harness_followup(
    database: Database,
    events: EventStore,
    *,
    project_key: str,
    issue_id: str,
    cell_id: str,
    reason: str,
    now: Callable[[], datetime] | None = None,
) -> FollowupUnwindResult:
    """Unwind one historical mismatched HARNESS-lane follow-up.

    Runs entirely inside ONE ``database.transaction()`` (``BEGIN
    IMMEDIATE``; it does not nest, so every write below uses the
    ``*_in(connection, ...)`` variants of its helper). Every
    predicate below is re-proven inside that same transaction, in
    order, before any write:

    1. ``cell_id`` must name a live ``project_cells`` row
       (``cell_not_found``), it must be a HARNESS-lane cell
       (``not_a_harness_cell``), and it must belong to
       ``project_key`` (``cross_project``).
    2. At least one live (non-superseded) ``lead_assignments`` row
       must exist for exactly this ``(issue_id, cell_id)`` pair
       (``nothing_to_unwind``) -- absence makes a second call to this
       function, after the first already unwound the follow-up, a
       clean idempotent refusal rather than a silent no-op.
    3. The issue's ``admitted_issues`` row for ``project_key`` must be
       ``in_development`` (``issue_not_in_development``).

    Only once all three hold does this write: every live assignment
    row found in (2) is superseded exactly the way
    ``LeadAssignments.publish_in`` supersedes a stale row -- same
    UPDATE shape, same ``assignment.superseded`` event payload shape,
    with ``reason`` set to the caller's given reason -- then every
    active ``work_claims`` row for this exact ``(issue_id, cell_id)``
    pair is closed with that same reason (a live claim held by any
    OTHER cell for this issue is never touched), then
    ``admitted_issues`` is compared-and-set from ``in_development`` to
    ``queued`` (refusing ``issue_state_changed``, rolling back the
    whole transaction, if that CAS does not affect exactly one row) --
    ``dependency_ready``, ``priority``, and ``instruction_id`` are
    never touched. Finally exactly one ``issue.followup_unwound``
    event is appended, carrying the full unwind shape.
    """

    clock = now or (lambda: datetime.now(UTC))

    with database.transaction() as connection:
        cell_row = connection.execute(
            "SELECT project_key, lane_role FROM project_cells WHERE cell_id = ?",
            (cell_id,),
        ).fetchone()
        if cell_row is None:
            raise FollowupUnwindRefused(
                "cell_not_found", f"cell {cell_id!r} does not exist"
            )
        if str(cell_row["lane_role"]) != HARNESS_LANE:
            raise FollowupUnwindRefused(
                "not_a_harness_cell",
                f"cell {cell_id!r} is not a harness-lane cell",
            )
        if str(cell_row["project_key"]) != project_key:
            raise FollowupUnwindRefused(
                "cross_project",
                f"cell {cell_id!r} belongs to project "
                f"{cell_row['project_key']!r}, not {project_key!r}",
            )

        live_assignments = connection.execute(
            "SELECT assignment_id, session_id, assignment_kind "
            "FROM lead_assignments "
            "WHERE issue_id = ? AND cell_id = ? AND state != 'superseded' "
            "ORDER BY created_at ASC, rowid ASC",
            (issue_id, cell_id),
        ).fetchall()
        if not live_assignments:
            raise FollowupUnwindRefused(
                "nothing_to_unwind",
                f"issue {issue_id!r} has no live assignment on cell "
                f"{cell_id!r} to unwind",
            )
        # Merger correction 5ffb1a78: this lifecycle exists for a
        # HISTORICAL mismatched product-implementation follow-up only.
        # The durable ``assignment_kind`` of every live row -- never the
        # caller's reason -- is the proof of eligibility: a legitimate
        # harness_validation packet, an unknown kind, or a mixed set is
        # refused here, before any write.
        live_kinds = sorted(
            {str(row["assignment_kind"] or "") for row in live_assignments}
        )
        if live_kinds != [PRODUCT_IMPLEMENTATION]:
            raise FollowupUnwindRefused(
                "assignment_kind_not_eligible",
                f"issue {issue_id!r} on cell {cell_id!r} has live assignment "
                f"kind(s) {live_kinds!r}; only {PRODUCT_IMPLEMENTATION!r} "
                "follow-ups are eligible for unwinding",
            )

        issue_row = connection.execute(
            "SELECT state FROM admitted_issues "
            "WHERE issue_id = ? AND project_key = ?",
            (issue_id, project_key),
        ).fetchone()
        if (
            issue_row is None
            or str(issue_row["state"]) != IssueState.IN_DEVELOPMENT.value
        ):
            raise FollowupUnwindRefused(
                "issue_not_in_development",
                f"issue {issue_id!r} is not in_development for project "
                f"{project_key!r}",
            )

        stamp = clock().isoformat()

        # Supersede every live assignment row exactly the way
        # ``LeadAssignments.publish_in`` supersedes a stale one: the
        # same single-row UPDATE, the same ``assignment.superseded``
        # event payload shape, with ``reason`` carrying this unwind's
        # given reason.
        superseded_ids: list[str] = []
        for row in live_assignments:
            assignment_id = str(row["assignment_id"])
            connection.execute(
                "UPDATE lead_assignments SET state = 'superseded', "
                "updated_at = ? WHERE assignment_id = ? AND state != 'superseded'",
                (stamp, assignment_id),
            )
            events.append(
                connection,
                EventInput(
                    event_type="assignment.superseded",
                    aggregate_type="lead_assignment",
                    aggregate_id=assignment_id,
                    payload={
                        "issue_id": issue_id,
                        "reason": reason,
                        "session_id": str(row["session_id"]),
                    },
                ),
            )
            superseded_ids.append(assignment_id)

        # Close only THIS cell's active claim(s) for this issue -- a
        # live claim any other cell holds for the same issue (e.g. a
        # development-lane claim) is left exactly as it was.
        claim_rows = connection.execute(
            "SELECT claim_id FROM work_claims WHERE issue_id = ? "
            "AND cell_id = ? AND state = 'active' "
            "ORDER BY opened_at ASC, rowid ASC",
            (issue_id, cell_id),
        ).fetchall()
        work_claims = WorkClaims(database, events=events, now=clock)
        closed_ids: list[str] = []
        for row in claim_rows:
            claim_id = str(row["claim_id"])
            work_claims.close_in(connection, claim_id=claim_id, reason=reason)
            closed_ids.append(claim_id)

        cas = connection.execute(
            "UPDATE admitted_issues SET state = ?, updated_at = ? "
            "WHERE issue_id = ? AND project_key = ? AND state = ?",
            (
                IssueState.QUEUED.value,
                stamp,
                issue_id,
                project_key,
                IssueState.IN_DEVELOPMENT.value,
            ),
        )
        if cas.rowcount != 1:
            raise FollowupUnwindRefused(
                "issue_state_changed",
                f"issue {issue_id!r} changed state before it could be unwound",
            )

        record = events.append(
            connection,
            EventInput(
                event_type="issue.followup_unwound",
                aggregate_type="issue",
                aggregate_id=issue_id,
                payload={
                    "project_key": project_key,
                    "cell_id": cell_id,
                    "reason": reason,
                    "superseded_assignment_ids": superseded_ids,
                    "closed_claim_ids": closed_ids,
                    "previous_state": IssueState.IN_DEVELOPMENT.value,
                    "state": IssueState.QUEUED.value,
                },
            ),
        )

    return FollowupUnwindResult(
        issue_id=issue_id,
        cell_id=cell_id,
        superseded_assignment_ids=tuple(superseded_ids),
        closed_claim_ids=tuple(closed_ids),
        issue_state_after=IssueState.QUEUED.value,
        event_id=record.event_id,
    )
