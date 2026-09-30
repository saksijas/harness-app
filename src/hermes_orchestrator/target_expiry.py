"""INFRA-593: expire a published target that is never acknowledged.

``target-issue`` (and the idle-boundary dispatch, which runs the same
``issue_targeting.compose_issue_target``) commits a development claim, the
issue's worktree lease and a ``published`` package-bearing assignment, and
leaves the admission ``queued``: only the exact-session ACK
(``issue_targeting.acknowledge_target_in``) activates the issue. When that
ACK never comes, the live lease parks the issue in the work graph
("already leased") and nothing unwinds it -- the 1ALL-3685/3686/3697 shape.

:func:`expire_unacknowledged_targets` is the daemon maintenance step that
unwinds it once the target is older than ``policy.target_ack_timeout_
minutes``. Each expiry is ONE ``BEGIN IMMEDIATE`` transaction that
compare-and-sets on the exact identities the target was composed with,
and every write goes through the code that already owns it:

* the assignment: ``LeadAssignments.supersede_published_in`` (exact id,
  exact bound session, still ``published``; ``assignment.superseded``);
* the claim: ``WorkClaims.close_in`` (exact claim id, still ``active``;
  ``work_claim.closed``);
* the lease: ``WorktreeLeases.request_cleanup_for_lease_in`` (the exact
  lease id; ``worktree.cleanup_requested``). The worktree custodian
  (``reclaim_requested``, the last maintenance step of the same tick)
  releases it under its own obligations: a dirty tree is archived first,
  and any obligation defers it;
* one :data:`TARGET_EXPIRED_EVENT` on the issue recording why.

The admission row is not written: a composed target never advanced it, so
the issue is still ``queued`` (or ``blocked``), and once the lease is
reclaimed the graph dispatches it again.

An ACK and an expiry serialize on the write lock, and each re-proves
``state = 'published'`` inside it, so exactly one wins. An ACK that loses
is refused by ``acknowledge_target_in`` (the packet is no longer
published); an expiry that loses finds the packet ``acknowledged`` and
writes nothing.

An issue with any OTHER live work -- a submitted candidate, an open
review, a child, a reserved packet, a correction, a managed process in
the checkout -- is never expired: the predicate is ``issue-requeue``'s own
(:func:`issue_requeue._refuse_live_work`) with only the target's own
claim and assignment tolerated, exactly as ``work park`` uses it, and the
issue's active claims and live assignments must be EXACTLY the target's
own. Finally the checkout itself must show it was never worked: its tree
is clean and its HEAD holds no commit the remote lacks (reachable from
the remote integration branch or the remote lane branch) -- otherwise
the target is left alone as ``live_work`` / ``checkout_modified``.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hermes_orchestrator.cells import DEVELOPMENT_LANE
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.issue_requeue import IssueRequeueRefused, _refuse_live_work
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.transport_state import LeadAssignmentState
from hermes_orchestrator.work_claims import WorkClaims
from hermes_orchestrator.worktrees import (
    OBLIGATION_QUERIES,
    GitPort,
    WorktreeLeases,
)

#: The one event an expiry journals on the issue, recording why.
TARGET_EXPIRED_EVENT = "issue_target.expired"
EXPIRY_ACTOR = "target-ack-expiry"
#: ``PolicyConfig.target_ack_timeout_minutes``'s default.
DEFAULT_TARGET_ACK_TIMEOUT_MINUTES = 30
#: Expiries attempted per daemon tick.
DEFAULT_EXPIRY_LIMIT = 16
#: Admission states a composed target leaves in place (it never advances
#: the issue; only the ACK does).
_EXPIRABLE_ISSUE_STATES = (IssueState.QUEUED.value, IssueState.BLOCKED.value)
#: ``issue-requeue`` live-work reasons the target itself accounts for.
_TARGET_HOLDS = frozenset({"requeue_live_claim", "requeue_live_assignment"})


@dataclass(frozen=True, slots=True)
class UnacknowledgedTarget:
    """One composed target still waiting for its ACK."""

    assignment_id: str
    project_key: str
    issue_id: str
    cell_id: str
    session_id: str
    work_claim_id: str
    worktree_lease_id: str
    published_at: datetime

    def status(self, now: datetime, timeout_minutes: int) -> TargetAckStatus:
        """The ONE age/expiry computation, shared by the sweep and
        ``explain``."""

        age = max(now - self.published_at, timedelta(0))
        timeout = timedelta(minutes=timeout_minutes)
        return TargetAckStatus(
            target=self,
            age_seconds=int(age.total_seconds()),
            timeout_minutes=timeout_minutes,
            expires_at=self.published_at + timeout,
            expired=age >= timeout,
        )


@dataclass(frozen=True, slots=True)
class TargetAckStatus:
    """An :class:`UnacknowledgedTarget` measured against the timeout."""

    target: UnacknowledgedTarget
    age_seconds: int
    timeout_minutes: int
    expires_at: datetime
    expired: bool


@dataclass(frozen=True, slots=True)
class TargetExpiry:
    """Outcome of one expiry attempt. ``outcome`` is ``expired`` when this
    call wrote; every other value is a no-op with nothing written."""

    assignment_id: str
    issue_id: str
    outcome: str
    detail: str | None = None
    event_id: str | None = None


def _stamp(raw: object) -> datetime:
    parsed = datetime.fromisoformat(str(raw))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def unacknowledged_targets_in(
    reader: Any,
    *,
    project_key: str | None = None,
    issue_id: str | None = None,
) -> tuple[UnacknowledgedTarget, ...]:
    """Every composed (claim- and lease-bearing) ``published`` target of a
    still-admitted issue, oldest first. Read-only; ``explain`` shows these
    and the expiry sweep selects from them. A packet under a replay hold
    waits for its corrected successor instead, so it is not listed."""

    clauses = ""
    params: list[object] = [
        LeadAssignmentState.PUBLISHED,
        *_EXPIRABLE_ISSUE_STATES,
    ]
    if project_key is not None:
        clauses += " AND a.project_key = ?"
        params.append(project_key)
    if issue_id is not None:
        clauses += " AND a.issue_id = ?"
        params.append(issue_id)
    rows = reader.execute(
        "SELECT a.assignment_id, a.project_key, a.issue_id, a.cell_id, "
        "a.session_id, a.work_claim_id, a.worktree_lease_id, a.created_at "
        "FROM lead_assignments a JOIN admitted_issues i "
        "ON i.issue_id = a.issue_id AND i.project_key = a.project_key "
        "WHERE a.state = ? AND a.work_claim_id IS NOT NULL "
        "AND a.worktree_lease_id IS NOT NULL "
        f"AND i.state IN ({', '.join('?' for _ in _EXPIRABLE_ISSUE_STATES)}) "
        "AND NOT EXISTS (SELECT 1 FROM assignment_replay_holds h "
        "WHERE h.assignment_id = a.assignment_id AND h.released_at IS NULL)"
        f"{clauses} ORDER BY a.created_at ASC, a.rowid ASC",
        tuple(params),
    ).fetchall()
    return tuple(
        UnacknowledgedTarget(
            assignment_id=str(row["assignment_id"]),
            project_key=str(row["project_key"]),
            issue_id=str(row["issue_id"]),
            cell_id=str(row["cell_id"]),
            session_id=str(row["session_id"]),
            work_claim_id=str(row["work_claim_id"]),
            worktree_lease_id=str(row["worktree_lease_id"]),
            published_at=_stamp(row["created_at"]),
        )
        for row in rows
    )


def _checkout_unworked(
    git: GitPort,
    *,
    path: Path,
    remote: str,
    branches: tuple[str, ...],
) -> str | None:
    """``None`` when the checkout provably holds no work, else why not.

    Leases record no start head, so "never worked" is proven from the
    existing git evidence the custodian itself trusts: a clean tree, and a
    HEAD that is already on the remote (reachable from the integration
    branch the lane was cut from, or from the remote lane branch a
    retarget reused). An advanced HEAD, a dirty tree, or any git failure
    is not proof.
    """

    try:
        if not git.status_of(path).clean:
            return "checkout_modified"
        head_of = getattr(git, "verified_head_sha", git.head_sha)
        head = head_of(path)
        for branch in branches:
            try:
                if git.remote_contains(path, head, remote, branch):
                    return None
            except Exception:  # a missing remote ref is not proof
                continue
    except Exception:  # unprovable is not expirable
        return "checkout_unprovable"
    return "checkout_modified"


@dataclass(frozen=True, slots=True)
class _Expirable:
    """Every expiry predicate held for ``target`` on the reading
    connection: nothing but the target itself holds the issue."""

    target: UnacknowledgedTarget
    status: TargetAckStatus


def _prove_expirable(
    connection: Any,
    *,
    assignment_id: str,
    current: datetime,
    timeout: timedelta,
    git: GitPort,
    integration_branch: str,
) -> TargetExpiry | _Expirable:
    """The predicate half of :func:`expire_target`: read-only, never
    writes. Returns the no-op :class:`TargetExpiry` naming the first
    predicate that fails, or the proven :class:`_Expirable`."""

    row = connection.execute(
        "SELECT * FROM lead_assignments WHERE assignment_id = ?",
        (assignment_id,),
    ).fetchone()
    if row is None:
        return TargetExpiry(assignment_id, "", "unknown")
    issue_id = str(row["issue_id"])

    def noop(outcome: str, detail: str | None = None) -> TargetExpiry:
        return TargetExpiry(assignment_id, issue_id, outcome, detail)

    if str(row["state"]) != LeadAssignmentState.PUBLISHED:
        # The ACK (or another expiry, or a supersede) won the race.
        return noop("not_published", str(row["state"]))
    found = [
        t
        for t in unacknowledged_targets_in(connection, issue_id=issue_id)
        if t.assignment_id == assignment_id
    ]
    if not found:
        # Not a composed target of a still-admitted issue, or under a
        # replay hold: some other path owns it.
        return noop("not_expirable")
    target = found[0]
    status = target.status(current, int(timeout.total_seconds() // 60))
    if not status.expired:
        return noop("not_due", status.expires_at.isoformat())
    claim = connection.execute(
        "SELECT 1 FROM work_claims WHERE claim_id = ? AND project_key = ? "
        "AND issue_id = ? AND cell_id = ? AND role = ? AND child_lane = '' "
        "AND state = 'active'",
        (
            target.work_claim_id,
            target.project_key,
            target.issue_id,
            target.cell_id,
            DEVELOPMENT_LANE,
        ),
    ).fetchone()
    if claim is None:
        return noop("claim_changed", target.work_claim_id)
    lease = connection.execute(
        "SELECT state, path, branch, remote FROM worktree_leases "
        "WHERE lease_id = ? "
        "AND project_key = ? AND issue_id = ? AND state != 'reclaimed'",
        (target.worktree_lease_id, target.project_key, target.issue_id),
    ).fetchone()
    if lease is None:
        return noop("lease_changed", target.worktree_lease_id)
    try:
        _refuse_live_work(
            connection, target.project_key, target.issue_id, allow=_TARGET_HOLDS
        )
    except IssueRequeueRefused as error:
        return noop("live_work", error.reason)
    # N2: the tolerated holders are EXACTLY the target's own.
    claim_ids = {
        str(found_row[0])
        for found_row in connection.execute(
            OBLIGATION_QUERIES["claim_active"],
            (target.project_key, target.issue_id),
        ).fetchall()
    }
    if claim_ids != {target.work_claim_id}:
        return noop("live_work", "requeue_live_claim")
    assignment_ids = {
        str(found_row[0])
        for found_row in connection.execute(
            OBLIGATION_QUERIES["assignment_live"],
            (target.worktree_lease_id, target.project_key, target.issue_id),
        ).fetchall()
    }
    if assignment_ids != {assignment_id}:
        return noop("live_work", "requeue_live_assignment")
    worked = _checkout_unworked(
        git,
        path=Path(str(lease["path"])),
        remote=str(lease["remote"]),
        branches=(integration_branch, str(lease["branch"])),
    )
    if worked is not None:
        return noop("live_work", worked)
    return _Expirable(target, status)


def expiry_blocker_in(
    reader: Any,
    *,
    assignment_id: str,
    now: datetime,
    timeout_minutes: int,
    git: GitPort,
    integration_branch: str | None,
) -> TargetExpiry | None:
    """Would :func:`expire_target` expire ``assignment_id`` right now?
    ``None`` when it would; otherwise the exact no-op it would return
    (outcome and detail), computed by the SAME predicate code without
    writing anything. ``explain`` renders this, so it never promises an
    expiry the daemon refuses. A project with no integration branch is
    never expired by the daemon (its checkout cannot be proven
    unworked), reported as ``checkout_unprovable``."""

    if not integration_branch:
        row = reader.execute(
            "SELECT issue_id FROM lead_assignments WHERE assignment_id = ?",
            (assignment_id,),
        ).fetchone()
        return TargetExpiry(
            assignment_id,
            "" if row is None else str(row["issue_id"]),
            "live_work",
            "checkout_unprovable",
        )
    proof = _prove_expirable(
        reader,
        assignment_id=assignment_id,
        current=now,
        timeout=timedelta(minutes=timeout_minutes),
        git=git,
        integration_branch=integration_branch,
    )
    return None if isinstance(proof, _Expirable) else proof


def expire_target(
    database: Database,
    *,
    events: EventStore,
    assignment_id: str,
    timeout: timedelta,
    now: Callable[[], datetime],
    git: GitPort,
    integration_branch: str,
) -> TargetExpiry:
    """Expire ONE unacknowledged target in its own ``BEGIN IMMEDIATE``
    transaction, re-proving every identity on that connection first
    (:func:`_prove_expirable`, the read-only predicate half ``explain``
    shares through :func:`expiry_blocker_in`).

    The checkout probe runs under the same write lock: nothing can start
    working the checkout without the ACK, and the ACK needs this lock.
    """

    assignments = LeadAssignments(database, events=events, now=now)
    claims = WorkClaims(database, events=events, now=now)
    leases = WorktreeLeases(database, events, now=now)
    with database.transaction() as connection:
        proof = _prove_expirable(
            connection,
            assignment_id=assignment_id,
            current=now(),
            timeout=timeout,
            git=git,
            integration_branch=integration_branch,
        )
        if not isinstance(proof, _Expirable):
            return proof
        target, status = proof.target, proof.status

        timeout_minutes = status.timeout_minutes
        reason = (
            f"target {assignment_id} published at "
            f"{target.published_at.isoformat()} was not acknowledged within "
            f"{timeout_minutes} minutes"
        )
        if not assignments.supersede_published_in(
            connection,
            assignment_id,
            session_id=target.session_id,
            reason=f"INFRA-593: {reason}",
        ):
            raise _StateChanged(assignment_id)
        claims.close_in(
            connection, claim_id=target.work_claim_id, reason=f"INFRA-593: {reason}"
        )
        cleanup_requested = leases.request_cleanup_for_lease_in(
            connection, target.worktree_lease_id, reason=f"INFRA-593: {reason}"
        )
        issue_state = connection.execute(
            "SELECT state FROM admitted_issues WHERE issue_id = ? AND project_key = ?",
            (target.issue_id, target.project_key),
        ).fetchone()
        record = events.append(
            connection,
            EventInput(
                event_type=TARGET_EXPIRED_EVENT,
                aggregate_type="issue",
                aggregate_id=target.issue_id,
                actor=EXPIRY_ACTOR,
                payload={
                    "reason": reason,
                    "project_key": target.project_key,
                    "assignment_id": assignment_id,
                    "cell_id": target.cell_id,
                    "session_id": target.session_id,
                    "work_claim_id": target.work_claim_id,
                    "worktree_lease_id": target.worktree_lease_id,
                    "lease_cleanup_requested": cleanup_requested,
                    "published_at": target.published_at.isoformat(),
                    "age_seconds": status.age_seconds,
                    "timeout_minutes": timeout_minutes,
                    "issue_state": str(issue_state["state"]),
                },
            ),
        )
    return TargetExpiry(
        assignment_id, target.issue_id, "expired", reason, record.event_id
    )


class _StateChanged(RuntimeError):
    """A compare-and-set lost although it was proven on the same
    ``BEGIN IMMEDIATE`` transaction: an invariant break, rolled back."""


def expire_unacknowledged_targets(
    database: Database,
    *,
    events: EventStore,
    projects: Collection[str],
    timeout_minutes: int,
    git: GitPort,
    integration_branches: Mapping[str, str],
    now: Callable[[], datetime] | None = None,
    limit: int = DEFAULT_EXPIRY_LIMIT,
) -> tuple[TargetExpiry, ...]:
    """The daemon maintenance step: expire up to ``limit`` of
    ``projects``' composed targets published more than ``timeout_minutes``
    ago and still unacknowledged. Selection is a plain read; each expiry
    re-proves everything under its own write lock, so a stale selection
    only ever produces a no-op. A replayed sweep finds nothing published
    and writes nothing.

    ``limit`` counts EXPIRIES, not attempts, so due targets that stay
    no-ops (live work, a worked checkout) never starve the others. A
    project with no known integration branch is skipped: its checkout
    cannot be proven unworked."""

    clock = now or (lambda: datetime.now(UTC))
    timeout = timedelta(minutes=timeout_minutes)
    current = clock()
    results: list[TargetExpiry] = []
    expired = 0
    for project_key in projects:
        integration_branch = integration_branches.get(project_key)
        if not integration_branch:
            continue
        for target in unacknowledged_targets_in(database, project_key=project_key):
            if expired >= limit:
                return tuple(results)
            if not target.status(current, timeout_minutes).expired:
                continue
            result = expire_target(
                database,
                events=events,
                assignment_id=target.assignment_id,
                timeout=timeout,
                now=clock,
                git=git,
                integration_branch=integration_branch,
            )
            results.append(result)
            if result.outcome == "expired":
                expired += 1
    return tuple(results)


__all__ = [
    "DEFAULT_TARGET_ACK_TIMEOUT_MINUTES",
    "TARGET_EXPIRED_EVENT",
    "TargetAckStatus",
    "TargetExpiry",
    "UnacknowledgedTarget",
    "expire_target",
    "expire_unacknowledged_targets",
    "expiry_blocker_in",
    "unacknowledged_targets_in",
]
