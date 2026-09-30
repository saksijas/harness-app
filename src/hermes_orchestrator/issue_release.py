"""INFRA-594: ``issue-release`` -- return an IDLE claimed/assigned issue to
the queue in one supported step.

An issue can sit claimed and assigned (published, or acknowledged) to a
Builder with no work running, blocking its dependants. ``issue-requeue``
refuses it (``requeue_live_claim``, then ``requeue_live_assignment``),
``work park`` pauses it but keeps the claim and the lease, and the kept
lease parks automatic dispatch ("already leased"). Before this module the
only way out was a hand edit of ``work_claims`` / ``lead_assignments``.

:func:`release_issue` is that way out. ONE ``BEGIN IMMEDIATE``
transaction reads the issue's holders and then compare-and-sets each on
the exact identity it read, and every write goes through the code that
already owns it (the same primitives ``work park`` and the INFRA-593
target expiry compose):

* each live assignment: ``LeadAssignments.supersede_published_in`` /
  ``supersede_acknowledged_in`` (exact id, exact bound session, exact
  live state; one ``assignment.superseded`` event each);
* each active work claim: ``WorkClaims.close_in`` (exact claim id, still
  ``active``; ``work_claim.closed``);
* each live worktree lease: ``WorktreeLeases.request_cleanup_for_lease_
  in`` (exact lease id, still ``active``/``checkpointed``, not yet
  requested; ``worktree.cleanup_requested``). The worktree custodian
  (``reclaim_requested``) then releases the checkout under its own
  obligations, and only once the lease is reclaimed -- on the custodian's
  next reclaim tick, not inside this command -- does the work graph
  dispatch the queued issue again (a still-live lease parks it
  "already leased");
* the admission: ``QueueService.transition_if_in`` from
  ``in_development`` to ``queued`` (``issue.transitioned``); a ``queued``
  issue (a published, never-acknowledged target) is left queued;
* one :data:`RELEASED_EVENT` receipt on the issue naming every identity
  released.

Refusals (typed, registered in :mod:`hermes_orchestrator.refusals`, zero
writes): the live-work predicate is ``issue-requeue``'s own
(:func:`issue_requeue._refuse_live_work`) with the idle holders tolerated
-- the claim, the published/acknowledged assignment, and a lease already
``reclaiming``. A live EXECUTION on the issue (a started child, a
nonterminal packet, a registry-active process inside the checkout) refuses
``issue_release_live_execution``; any other holder (an open review or
candidate wake, an unresolved correction, an active work node, a CI
repair) refuses ``issue_release_live_work`` naming it, because releasing
would strand that work rather than an idle hold -- so a lease held by an
open review (the INFRA-379 case) is out of scope and refuses. The rows
cannot show a Builder working directly in the leased checkout, so under
the same write lock each checkout about to be cleanup-requested must be
provably unworked (:func:`worktrees.checkout_unworked`: a clean tree and a
HEAD already on the remote integration or lane branch), else
``issue_release_checkout_worked``. An admission outside
``queued``/``in_development`` (``blocked`` included) refuses
``issue_release_not_releasable``.

Concurrency: a competing writer (an ACK, a new claim, a child launch)
serializes behind the write lock. Whichever commits first wins; the other
sees the committed state. A write that misses its compare-and-set inside
this transaction raises ``issue_release_state_changed`` and rolls the
whole release back.

Replay: an issue already ``queued`` with no active claim, no live
assignment and no unrequested live lease writes nothing. While its newest
receipt-ending event is this command's own receipt it returns that
receipt (``replayed: true``), so a retried release answers the same.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.issue_requeue import IssueRequeueRefused, _refuse_live_work
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.queue import QueueService, TransitionOutcome
from hermes_orchestrator.refusals import render_clear
from hermes_orchestrator.transport_state import LeadAssignmentState
from hermes_orchestrator.work_claims import ClaimRefused, WorkClaims
from hermes_orchestrator.worktrees import (
    CLEANUP_REQUESTABLE_STATES,
    OBLIGATION_QUERIES,
    GitPort,
    WorktreeLeases,
    checkout_unworked,
)

RELEASED_EVENT = "issue.released"
RELEASE_ACTOR = "issue-release"
#: Events after which a release receipt no longer describes the issue.
_RECEIPT_ENDING_EVENTS = (
    "issue.transitioned",
    "issue.parked",
    "issue.unparked",
    "issue.targeted",
    RELEASED_EVENT,
)
#: Admission states whose idle holders this command releases.
RELEASABLE_STATES = frozenset({IssueState.QUEUED, IssueState.IN_DEVELOPMENT})
#: ``issue-requeue`` holder codes an idle hold consists of: the claim, the
#: idle assignment, and a lease the custodian is already reclaiming.
_IDLE_HOLDS = frozenset(
    {"requeue_live_claim", "requeue_live_assignment", "requeue_live_lease"}
)
#: ``issue-requeue`` holder codes that are a live EXECUTION on the issue.
_EXECUTION_HOLDS = frozenset(
    {"requeue_live_child", "requeue_live_packet", "requeue_process_active"}
)


class IssueReleaseRefused(ValueError):
    """A typed ``issue-release`` refusal; nothing was written. ``code`` is
    registered in :mod:`hermes_orchestrator.refusals`."""

    def __init__(
        self, code: str, message: str, detail: Mapping[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = dict(detail or {})


class _StateChanged(RuntimeError):
    """A compare-and-set missed inside the release's own transaction."""


@dataclass(frozen=True, slots=True)
class _Holders:
    claims: tuple[str, ...]
    #: (assignment_id, session_id, state)
    assignments: tuple[tuple[str, str, str], ...]
    #: live leases whose cleanup is not yet requested
    leases: tuple[str, ...]
    #: live leases already requested or reclaiming (nothing to write)
    leases_already_released: tuple[str, ...] = field(default=())

    @property
    def empty(self) -> bool:
        return not (self.claims or self.assignments or self.leases)


def _holders(
    connection: sqlite3.Connection, project_key: str, issue_id: str
) -> _Holders:
    """Every idle holder of the issue, read on the release's connection
    with the custodian's own obligation queries."""

    claims = tuple(
        str(row[0])
        for row in connection.execute(
            OBLIGATION_QUERIES["claim_active"], (project_key, issue_id)
        ).fetchall()
    )
    lease_rows = connection.execute(
        "SELECT lease_id, state, cleanup_requested_at FROM worktree_leases "
        "WHERE project_key = ? AND issue_id = ? AND state != 'reclaimed' "
        "ORDER BY acquired_at ASC, rowid ASC",
        (project_key, issue_id),
    ).fetchall()
    assignment_ids: dict[str, None] = {}
    for lease_id in [str(row["lease_id"]) for row in lease_rows] or [None]:
        for row in connection.execute(
            OBLIGATION_QUERIES["assignment_live"], (lease_id, project_key, issue_id)
        ).fetchall():
            assignment_ids.setdefault(str(row[0]), None)
    assignments: list[tuple[str, str, str]] = []
    for assignment_id in assignment_ids:
        row = connection.execute(
            "SELECT session_id, state FROM lead_assignments WHERE assignment_id = ?",
            (assignment_id,),
        ).fetchone()
        assignments.append((assignment_id, str(row["session_id"]), str(row["state"])))
    requestable = tuple(
        str(row["lease_id"])
        for row in lease_rows
        if str(row["state"]) in CLEANUP_REQUESTABLE_STATES
        and row["cleanup_requested_at"] is None
    )
    return _Holders(
        claims=claims,
        assignments=tuple(assignments),
        leases=requestable,
        leases_already_released=tuple(
            str(row["lease_id"])
            for row in lease_rows
            if str(row["lease_id"]) not in requestable
        ),
    )


def _current_receipt(
    connection: sqlite3.Connection, issue_id: str
) -> dict[str, Any] | None:
    placeholders = ", ".join("?" for _ in _RECEIPT_ENDING_EVENTS)
    row = connection.execute(
        "SELECT event_type, event_id, payload_json FROM events "
        "WHERE aggregate_type = 'issue' AND aggregate_id = ? "
        f"AND event_type IN ({placeholders}) ORDER BY sequence DESC LIMIT 1",
        (issue_id, *_RECEIPT_ENDING_EVENTS),
    ).fetchone()
    if row is None or str(row["event_type"]) != RELEASED_EVENT:
        return None
    return {**json.loads(str(row["payload_json"])), "event_id": str(row["event_id"])}


def _refuse_worked_checkouts(
    connection: sqlite3.Connection,
    git: GitPort,
    lease_ids: tuple[str, ...],
    *,
    integration_branch: str,
    detail: Mapping[str, Any],
) -> None:
    """Refuse ``issue_release_checkout_worked`` unless every lease about
    to be cleanup-requested is an unworked checkout
    (:func:`worktrees.checkout_unworked`)."""

    for lease_id in lease_ids:
        lease = connection.execute(
            "SELECT path, branch, remote FROM worktree_leases WHERE lease_id = ?",
            (lease_id,),
        ).fetchone()
        path = str(lease["path"])
        why = checkout_unworked(
            git,
            path=Path(path),
            remote=str(lease["remote"]),
            branches=(integration_branch, str(lease["branch"])),
        )
        if why is not None:
            raise IssueReleaseRefused(
                "issue_release_checkout_worked",
                f"the leased checkout {path} may hold work ({why}): its tree "
                "is dirty or its HEAD is not on the remote integration or "
                "lane branch; issue-release would hand it to the custodian "
                "for removal",
                {**detail, "worktree_lease_id": lease_id, "path": path, "why": why},
            )


def release_issue(
    database: Database,
    *,
    project_key: str,
    issue_id: str,
    reason: str,
    git: GitPort,
    integration_branch: str,
    events: EventStore | None = None,
    now: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Release ``issue_id``'s idle claim, assignment and lease and requeue
    it, in ONE transaction. Returns the receipt (``replayed`` says whether
    this call wrote). Raises :class:`IssueReleaseRefused` with nothing
    written."""

    reason = reason.strip()
    if not reason:
        # The CLI's argparse type already rejects a blank --reason.
        raise ValueError("issue-release needs a non-empty reason")
    events = events or EventStore(database)
    clock = now or (lambda: datetime.now(UTC))
    assignments = LeadAssignments(database, events=events, now=clock)
    claims = WorkClaims(database, events=events, now=clock)
    leases = WorktreeLeases(database, events, now=clock)
    queue = QueueService(database, events, (project_key,), now=clock)
    cause = f"issue-release: {reason}"
    base = {"issue_id": issue_id, "project_key": project_key}
    try:
        with database.transaction() as connection:
            row = connection.execute(
                "SELECT state FROM admitted_issues "
                "WHERE issue_id = ? AND project_key = ?",
                (issue_id, project_key),
            ).fetchone()
            if row is None:
                raise IssueReleaseRefused(
                    "settle_unknown_issue",
                    f"issue {issue_id!r} is not admitted to project {project_key!r}",
                    base,
                )
            state = IssueState(str(row["state"]))
            if state not in RELEASABLE_STATES:
                raise IssueReleaseRefused(
                    "issue_release_not_releasable",
                    f"issue {issue_id!r} is {state.value}; issue-release "
                    "releases only queued or in_development work",
                    {**base, "state": state.value},
                )
            try:
                _refuse_live_work(connection, project_key, issue_id, allow=_IDLE_HOLDS)
            except IssueRequeueRefused as error:
                code = (
                    "issue_release_live_execution"
                    if error.reason in _EXECUTION_HOLDS
                    else "issue_release_live_work"
                )
                raise IssueReleaseRefused(
                    code,
                    f"issue {issue_id!r} is not idle ({error.reason}); "
                    "issue-release releases only an idle claim, assignment "
                    "and lease",
                    {
                        **base,
                        "state": state.value,
                        "held_by": error.reason,
                        "held": str(error),
                        "clear": render_clear(
                            error.reason, issue=issue_id, project=project_key
                        ),
                    },
                ) from error
            holders = _holders(connection, project_key, issue_id)
            if state is IssueState.QUEUED and holders.empty:
                receipt = _current_receipt(connection, issue_id)
                if receipt is not None:
                    return {**receipt, "issue_id": issue_id, "replayed": True}
                return {
                    **base,
                    "state": state.value,
                    "previous_state": state.value,
                    "reason": reason,
                    "superseded_assignments": [],
                    "closed_claims": [],
                    "leases_cleanup_requested": [],
                    "leases_already_released": list(holders.leases_already_released),
                    "event_id": None,
                    "replayed": True,
                }
            # B1: the rows cannot show a Builder editing the leased
            # checkout itself, so before requesting its cleanup prove,
            # under this write lock, that each checkout holds no work.
            _refuse_worked_checkouts(
                connection,
                git,
                holders.leases,
                integration_branch=integration_branch,
                detail={**base, "state": state.value},
            )
            # Every write is a compare-and-set on the identity read above.
            superseded = []
            for assignment_id, session_id, prior in holders.assignments:
                supersede = (
                    assignments.supersede_published_in
                    if prior == LeadAssignmentState.PUBLISHED
                    else assignments.supersede_acknowledged_in
                )
                if not supersede(
                    connection, assignment_id, session_id=session_id, reason=cause
                ):
                    raise _StateChanged(f"assignment {assignment_id} left {prior}")
                superseded.append(
                    {"assignment_id": assignment_id, "prior_state": prior}
                )
            for claim_id in holders.claims:
                try:
                    claims.close_in(connection, claim_id=claim_id, reason=cause)
                except ClaimRefused as error:
                    raise _StateChanged(str(error)) from error
            for lease_id in holders.leases:
                if not leases.request_cleanup_for_lease_in(
                    connection, lease_id, reason=cause
                ):
                    raise _StateChanged(f"lease {lease_id} cleanup not requestable")
            if state is IssueState.IN_DEVELOPMENT:
                outcome = queue.transition_if_in(
                    connection,
                    issue_id,
                    IssueState.QUEUED,
                    from_states={IssueState.IN_DEVELOPMENT},
                    actor=RELEASE_ACTOR,
                    reason=cause,
                )
                if outcome is not TransitionOutcome.ACCEPTED_CHANGED:
                    raise _StateChanged(f"issue {issue_id} left in_development")
            receipt = {
                **base,
                "state": IssueState.QUEUED.value,
                "previous_state": state.value,
                "reason": reason,
                "superseded_assignments": superseded,
                "closed_claims": list(holders.claims),
                "leases_cleanup_requested": list(holders.leases),
                "leases_already_released": list(holders.leases_already_released),
            }
            record = events.append(
                connection,
                EventInput(
                    event_type="issue.released",
                    aggregate_type="issue",
                    aggregate_id=issue_id,
                    actor=RELEASE_ACTOR,
                    payload=receipt,
                ),
            )
    except _StateChanged as error:
        raise IssueReleaseRefused(
            "issue_release_state_changed",
            f"issue {issue_id!r} changed inside issue-release's own "
            f"compare-and-set ({error}); nothing was written",
            base,
        ) from error
    return {**receipt, "event_id": record.event_id, "replayed": False}


__all__ = [
    "RELEASED_EVENT",
    "IssueReleaseRefused",
    "release_issue",
]
