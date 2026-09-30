"""INFRA-569: ``work park`` / ``work unpark`` -- the operator hold for an
admitted issue, without database edits.

``park`` moves an admitted issue into ``paused`` -- the admission state
dispatch (``QueueService.list_ranked`` selects only queued/blocked) and
graph auto-admission already skip -- and supersedes its live assignment
packet, so the Stop-hook fallback (``LeadIntake.next_offer`` offers only
``published`` packets) stops re-offering it.

Park never strands live work. It accepts a ``queued`` issue and an
``in_development`` issue whose only holders are its work claim and an
idle (published or acknowledged) assignment -- the auto-dispatched,
acknowledged, not-yet-started shape. Every other holder refuses with
``work_park_live_work``: the predicate is ``issue-requeue``'s own
(:func:`issue_requeue._refuse_live_work`), with only its claim and
assignment reasons allowed. So a started child, a reserved packet, an
open review or pending candidate wake, an unresolved correction, a
managed process in the checkout, an active bound work node or a CI
repair all refuse, and no review approval or corrections return
(``reviews.py``) can race a paused issue.

``unpark`` returns a paused issue to ``queued`` through the same
``paused -> queued`` transition the hermes-command ``retry`` intent
makes (``remote/serve.py``), and then re-dispatches it. With no live
worktree lease the graph dispatches the queued issue as usual. A kept
lease parks automatic dispatch ("already leased" in
``project_work_graph.build_graph``), so unpark composes the fresh
assignment itself through the injected ``redispatch`` -- the CLI wires
``issue_targeting.compose_issue_target``, the path ``target-issue``
runs, which reuses that exact lease -- on the cell of the kept active
work claim and that cell's CURRENT ``project_cells.session_id`` (a
rotated seat gets the packet, never the session that was parked). When
the re-dispatch is refused the issue stays queued and the result names
the typed reason and the exact clearing command.

Every write goes through the code that already owns it:

* the admission transition is ``QueueService.transition_if_in`` (the
  shared ``issue.transitioned`` writer), compare-and-set on the source
  states;
* each live packet is superseded by ``LeadAssignments.
  supersede_published_in`` / ``supersede_acknowledged_in`` (exact id,
  exact bound session, exact live state; one ``assignment.superseded``
  event each).

The worktree lease and the work claim are left untouched and named in
the result.

Each verb journals one receipt (``issue.parked`` / ``issue.unparked``).
A receipt stays current until a later ``issue.transitioned``,
``issue.parked`` or ``issue.unparked`` event for the issue. A replay --
park of an issue its current park receipt holds, unpark of an issue its
current unpark receipt requeued -- returns that receipt and writes
nothing.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from hermes_orchestrator.command_names import render as render_command
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.issue_requeue import IssueRequeueRefused, _refuse_live_work
from hermes_orchestrator.issue_targeting import IssueTargetingRefused
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.queue import QueueService, TransitionOutcome
from hermes_orchestrator.refusals import render_clear
from hermes_orchestrator.transport_state import LeadAssignmentState

PARKED_EVENT = "issue.parked"
UNPARKED_EVENT = "issue.unparked"
#: Events that end a receipt: the row may have moved since.
_RECEIPT_ENDING_EVENTS = ("issue.transitioned", PARKED_EVENT, UNPARKED_EVENT)
#: The admission states ``park`` accepts: work not yet handed to review.
PARKABLE_STATES = frozenset({IssueState.QUEUED, IssueState.IN_DEVELOPMENT})
#: The ``issue-requeue`` live-work reasons an idle hold tolerates: the
#: issue's own work claim and its idle published/acknowledged packet.
_IDLE_HOLDS = frozenset({"requeue_live_claim", "requeue_live_assignment"})
PARK_ACTOR = "work-park"
UNPARK_ACTOR = "work-unpark"
REDISPATCH_REFUSED = "work_unpark_redispatch_refused"


class WorkParkRefused(ValueError):
    """A typed ``work park``/``work unpark`` refusal, raised before any
    write. ``code`` is registered in :mod:`hermes_orchestrator.refusals`."""

    def __init__(
        self, code: str, message: str, detail: Mapping[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = dict(detail or {})


@dataclass(frozen=True, slots=True)
class RedispatchTarget:
    """The seat an unpark re-dispatches a kept-lease issue to."""

    issue_id: str
    project_key: str
    cell_id: str
    session_id: str


#: Composes and commits the fresh assignment; returns its id. Raises
#: :class:`IssueTargetingRefused` with nothing written on refusal.
Redispatch = Callable[[RedispatchTarget], str]


class _StateChanged(RuntimeError):
    """A compare-and-set lost although the state was read on the same
    ``BEGIN IMMEDIATE`` transaction: an invariant break, never retried."""


def _admission(connection: sqlite3.Connection, issue_id: str) -> sqlite3.Row:
    row = connection.execute(
        "SELECT issue_id, project_key, state FROM admitted_issues WHERE issue_id = ?",
        (issue_id,),
    ).fetchone()
    if row is None:
        raise WorkParkRefused(
            "settle_unknown_issue",
            f"issue {issue_id!r} is not admitted",
            {"issue_id": issue_id},
        )
    return row


def _current_receipt(
    connection: sqlite3.Connection, issue_id: str, event_type: str
) -> dict[str, Any] | None:
    """The newest ``event_type`` receipt for the issue while no later
    transition, park or unpark event has been journaled -- i.e. while the
    receipt still describes the row. ``None`` otherwise."""

    placeholders = ", ".join("?" for _ in _RECEIPT_ENDING_EVENTS)
    row = connection.execute(
        "SELECT event_type, event_id, payload_json FROM events "
        "WHERE aggregate_type = 'issue' AND aggregate_id = ? "
        f"AND event_type IN ({placeholders}) ORDER BY sequence DESC LIMIT 1",
        (issue_id, *_RECEIPT_ENDING_EVENTS),
    ).fetchone()
    if row is None or str(row["event_type"]) != event_type:
        return None
    return {**json.loads(str(row["payload_json"])), "event_id": str(row["event_id"])}


def _kept(connection: sqlite3.Connection, issue_id: str) -> dict[str, list[str]]:
    leases = connection.execute(
        "SELECT lease_id FROM worktree_leases WHERE issue_id = ? "
        "AND state != 'reclaimed' ORDER BY acquired_at, rowid",
        (issue_id,),
    ).fetchall()
    claims = connection.execute(
        "SELECT claim_id FROM work_claims WHERE issue_id = ? "
        "AND state = 'active' ORDER BY opened_at, rowid",
        (issue_id,),
    ).fetchall()
    return {
        "worktree_leases_kept": [str(row["lease_id"]) for row in leases],
        "work_claims_kept": [str(row["claim_id"]) for row in claims],
    }


def _redispatch_seat(
    connection: sqlite3.Connection, issue_id: str
) -> tuple[str | None, str | None]:
    """(cell of the newest kept active claim, that cell's CURRENT live
    session). Either may be ``None``."""

    claim = connection.execute(
        "SELECT cell_id FROM work_claims WHERE issue_id = ? AND state = 'active' "
        "ORDER BY opened_at DESC, rowid DESC LIMIT 1",
        (issue_id,),
    ).fetchone()
    if claim is None:
        return None, None
    cell_id = str(claim["cell_id"])
    cell = connection.execute(
        "SELECT session_id FROM project_cells WHERE cell_id = ? AND state = 'active'",
        (cell_id,),
    ).fetchone()
    if cell is None or cell["session_id"] is None:
        return cell_id, None
    return cell_id, str(cell["session_id"])


def _redispatch_refused(
    issue_id: str,
    project_key: str,
    cell_id: str | None,
    session_id: str | None,
    cause: str,
    message: str,
) -> dict[str, Any]:
    clear = render_command(
        "target-issue",
        issue_id,
        "--project",
        project_key,
        "--cell",
        cell_id or "<cell>",
        "--session",
        session_id or "<session>",
        "--instruction",
        "<text>",
    )
    return {
        "status": "refused",
        "refused": REDISPATCH_REFUSED,
        "cause": cause,
        "message": message,
        "clear": clear,
    }


def _redispatch_view(
    connection: sqlite3.Connection,
    issue_id: str,
    project_key: str,
    kept: Mapping[str, list[str]],
) -> dict[str, Any] | None:
    """What re-dispatches the requeued issue, read-only: ``None`` when no
    lease is kept (the graph dispatches it), the live packet on the kept
    lease once composed, else the refusal naming the exact clear."""

    if not kept["worktree_leases_kept"]:
        return {"status": "graph"}
    live = connection.execute(
        "SELECT assignment_id, cell_id, session_id, state, worktree_lease_id "
        "FROM lead_assignments WHERE issue_id = ? AND state IN (?, ?) "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (issue_id, LeadAssignmentState.PUBLISHED, LeadAssignmentState.ACKNOWLEDGED),
    ).fetchone()
    if live is not None:
        return {
            "status": str(live["state"]),
            "assignment_id": str(live["assignment_id"]),
            "cell_id": str(live["cell_id"]),
            "session_id": str(live["session_id"]),
            "lease_id": live["worktree_lease_id"],
        }
    return None


def _result(
    issue_id: str, receipt: Mapping[str, Any], replayed: bool
) -> dict[str, Any]:
    return {"issue_id": issue_id, **receipt, "replayed": replayed}


class WorkPark:
    """``work park`` / ``work unpark`` over one state database."""

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore | None = None,
        now: Callable[[], datetime] | None = None,
        redispatch: Redispatch | None = None,
    ) -> None:
        self._database = database
        self._events = events or EventStore(database)
        self._now = now or (lambda: datetime.now(UTC))
        self._assignments = LeadAssignments(
            database, events=self._events, now=self._now
        )
        self._redispatch = redispatch

    def _queue(self, project_key: str) -> QueueService:
        return QueueService(self._database, self._events, (project_key,), now=self._now)

    def park(self, issue_id: str, *, reason: str) -> dict[str, Any]:
        reason = reason.strip()
        if not reason:
            # The CLI's argparse type already rejects a blank --reason.
            raise ValueError("work park needs a non-empty reason")
        with self._database.transaction() as connection:
            row = _admission(connection, issue_id)
            project_key = str(row["project_key"])
            state = IssueState(str(row["state"]))
            if state is IssueState.PAUSED:
                receipt = _current_receipt(connection, issue_id, PARKED_EVENT)
                if receipt is not None:
                    result = _result(issue_id, receipt, replayed=True)
                    if receipt["reason"] != reason:
                        # Still no write: the hold keeps its first reason.
                        result["requested_reason"] = reason
                        result["reason_kept"] = True
                    return result
            elif state not in PARKABLE_STATES:
                raise WorkParkRefused(
                    "work_park_not_parkable",
                    f"issue {issue_id!r} is {state.value}; work park holds "
                    "only queued or in_development work",
                    {
                        "issue_id": issue_id,
                        "project_key": project_key,
                        "state": state.value,
                    },
                )
            try:
                _refuse_live_work(connection, project_key, issue_id, allow=_IDLE_HOLDS)
            except IssueRequeueRefused as error:
                raise WorkParkRefused(
                    "work_park_live_work",
                    f"issue {issue_id!r} has live work ({error.reason}); park "
                    "holds only queued or idle in_development work",
                    {
                        "issue_id": issue_id,
                        "project_key": project_key,
                        "state": state.value,
                        "held_by": error.reason,
                        "held": str(error),
                        # The holder's own clear, so the one refusal
                        # still names the exact next step.
                        "clear": render_clear(
                            error.reason, issue=issue_id, project=project_key
                        ),
                    },
                ) from error
            if state is not IssueState.PAUSED:
                outcome = self._queue(project_key).transition_if_in(
                    connection,
                    issue_id,
                    IssueState.PAUSED,
                    from_states=PARKABLE_STATES,
                    actor=PARK_ACTOR,
                    reason=reason,
                )
                if outcome is not TransitionOutcome.ACCEPTED_CHANGED:
                    raise _StateChanged(
                        f"issue {issue_id!r} left {state.value} inside park's "
                        f"own transaction ({outcome})"
                    )
            # A paused row with no current park receipt (the stall remedy,
            # the retry intent's counterpart, or a hand edit) is adopted:
            # nothing to transition, but its live packets are still
            # superseded and the reason recorded.
            superseded = self._supersede_live(connection, issue_id, reason)
            receipt = {
                "project_key": project_key,
                "state": IssueState.PAUSED.value,
                "previous_state": state.value,
                "reason": reason,
                "superseded_assignments": superseded,
                **_kept(connection, issue_id),
            }
            record = self._events.append(
                connection,
                EventInput(
                    event_type=PARKED_EVENT,
                    aggregate_type="issue",
                    aggregate_id=issue_id,
                    actor=PARK_ACTOR,
                    payload=receipt,
                ),
            )
        return _result(issue_id, {**receipt, "event_id": record.event_id}, False)

    def _supersede_live(
        self, connection: sqlite3.Connection, issue_id: str, reason: str
    ) -> list[dict[str, str]]:
        rows = connection.execute(
            "SELECT assignment_id, session_id, state FROM lead_assignments "
            "WHERE issue_id = ? AND state IN (?, ?) "
            "ORDER BY created_at, rowid",
            (issue_id, LeadAssignmentState.PUBLISHED, LeadAssignmentState.ACKNOWLEDGED),
        ).fetchall()
        superseded: list[dict[str, str]] = []
        for row in rows:
            prior = str(row["state"])
            supersede = (
                self._assignments.supersede_published_in
                if prior == LeadAssignmentState.PUBLISHED
                else self._assignments.supersede_acknowledged_in
            )
            if not supersede(
                connection,
                str(row["assignment_id"]),
                session_id=str(row["session_id"]),
                reason=f"work park: {reason}",
            ):
                raise _StateChanged(
                    f"assignment {row['assignment_id']!r} left {prior} inside "
                    "park's own transaction"
                )
            superseded.append(
                {"assignment_id": str(row["assignment_id"]), "prior_state": prior}
            )
        return superseded

    def unpark(self, issue_id: str) -> dict[str, Any]:
        with self._database.transaction() as connection:
            row = _admission(connection, issue_id)
            project_key = str(row["project_key"])
            state = IssueState(str(row["state"]))
            if state is IssueState.QUEUED:
                receipt = _current_receipt(connection, issue_id, UNPARKED_EVENT)
                if receipt is not None:
                    result = _result(issue_id, receipt, replayed=True)
                    kept = {
                        "worktree_leases_kept": receipt["worktree_leases_kept"],
                        "work_claims_kept": receipt["work_claims_kept"],
                    }
                    cell_id, session_id = _redispatch_seat(connection, issue_id)
                    result["redispatch"] = _redispatch_view(
                        connection, issue_id, project_key, kept
                    ) or _redispatch_refused(
                        issue_id,
                        project_key,
                        cell_id,
                        session_id,
                        "not_dispatched",
                        "no live assignment holds the kept lease; a replay "
                        "never composes one",
                    )
                    return result
            if state is not IssueState.PAUSED:
                raise WorkParkRefused(
                    "work_unpark_not_parked",
                    f"issue {issue_id!r} is {state.value}, not paused; "
                    "work unpark releases only a paused issue",
                    {
                        "issue_id": issue_id,
                        "project_key": project_key,
                        "state": state.value,
                    },
                )
            park = _current_receipt(connection, issue_id, PARKED_EVENT)
            outcome = self._queue(project_key).transition_if_in(
                connection,
                issue_id,
                IssueState.QUEUED,
                from_states={IssueState.PAUSED},
                actor=UNPARK_ACTOR,
                reason="work unpark: operator hold released",
            )
            if outcome is not TransitionOutcome.ACCEPTED_CHANGED:
                raise _StateChanged(
                    f"issue {issue_id!r} left paused inside unpark's own "
                    f"transaction ({outcome})"
                )
            kept = _kept(connection, issue_id)
            cell_id, session_id = _redispatch_seat(connection, issue_id)
            receipt = {
                "project_key": project_key,
                "state": IssueState.QUEUED.value,
                "previous_state": IssueState.PAUSED.value,
                "park_event_id": None if park is None else park["event_id"],
                "park_reason": None if park is None else park["reason"],
                **kept,
            }
            record = self._events.append(
                connection,
                EventInput(
                    event_type=UNPARKED_EVENT,
                    aggregate_type="issue",
                    aggregate_id=issue_id,
                    actor=UNPARK_ACTOR,
                    payload=receipt,
                ),
            )
        result = _result(issue_id, {**receipt, "event_id": record.event_id}, False)
        result["redispatch"] = self._redispatch_kept_lease(
            issue_id, project_key, kept, cell_id, session_id
        )
        return result

    def _redispatch_kept_lease(
        self,
        issue_id: str,
        project_key: str,
        kept: Mapping[str, list[str]],
        cell_id: str | None,
        session_id: str | None,
    ) -> dict[str, Any]:
        """Compose the fresh assignment on the kept lease, after the
        requeue committed. A refusal leaves the issue queued."""

        if not kept["worktree_leases_kept"]:
            return {"status": "graph"}

        def held(cause: str, message: str) -> dict[str, Any]:
            return _redispatch_refused(
                issue_id, project_key, cell_id, session_id, cause, message
            )

        if cell_id is None:
            return held(
                "no_active_claim",
                "no active work claim names the cell to resume on",
            )
        if session_id is None:
            return held(
                "no_current_session",
                f"cell {cell_id!r} has no current live session",
            )
        if self._redispatch is None:
            return held("not_wired", "no re-dispatch path is configured")
        try:
            self._redispatch(
                RedispatchTarget(
                    issue_id=issue_id,
                    project_key=project_key,
                    cell_id=cell_id,
                    session_id=session_id,
                )
            )
        except IssueTargetingRefused as error:
            return held("targeting_refused", str(error))
        with self._database.transaction() as connection:
            view = _redispatch_view(connection, issue_id, project_key, kept)
        if view is None:
            return held(
                "not_dispatched", "the composed assignment is no longer live"
            )
        return view
