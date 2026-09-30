"""Explicit private queue admission and ranking."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import TYPE_CHECKING

from hermes_orchestrator import graph_lifecycle
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState, QueuedIssue
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.lead_outbox import (
    resolve_corrections_for_issue_done_in,
    retire_rework_packets_for_issue_in,
)
from hermes_orchestrator.project_decommission import project_is_decommissioned
from hermes_orchestrator.work_claims import WorkClaims

if TYPE_CHECKING:
    # INFRA-274: type-only -- ``completion_barrier.py`` imports
    # ``residual_dispositions.py``, which imports THIS module, so a
    # runtime import here would cycle. ``from __future__ import
    # annotations`` (above) keeps every annotation below unevaluated at
    # runtime, so this stays a pure typing aid.
    from hermes_orchestrator.completion_barrier import BarrierVerdict

    # INFRA-280: same type-only reasoning -- ``project_work_graph``
    # imports ``cells``, which imports THIS module, so a runtime import
    # here would cycle too. See ``_dependency_readiness_by_project``
    # for the actual (function-local) runtime import.
    from hermes_orchestrator.project_work_graph import DependencyReadiness

    # INFRA-386: same type-only reasoning -- ``worktrees`` imports
    # ``intent_revision`` -> ``system_winddown`` -> ``checkpoints`` ->
    # ``lead_wakes`` -> ``cells``, which imports THIS module, so a
    # runtime import here would cycle too. ``self.worktree_leases`` is
    # only ever called through (duck-typed), never constructed or
    # isinstance-checked, so no runtime import is needed at all.
    from hermes_orchestrator.worktrees import WorktreeLeases


class TransitionOutcome(Enum):
    """The result of one conditional (``from_states``-fenced) transition.

    INFRA-222 (Sol correction, packet 1): a plain ``bool`` collapses
    two distinct ACCEPTED cases -- the row actually changed, and the
    issue was already sitting at the target state within
    ``from_states`` -- into the SAME ``False`` a genuine REFUSED (the
    current state was outside ``from_states`` entirely) also produces.
    A caller that treats ``False`` as "nothing happened, this return is
    stale" wrongly discards an already-at-target no-op that it must
    still treat as accepted and journal effects for.
    """

    REFUSED = "refused"
    ACCEPTED_NOOP = "accepted_noop"
    ACCEPTED_CHANGED = "accepted_changed"

    @property
    def accepted(self) -> bool:
        """Whether the transition applies -- the row changed, or was
        already at the target state within ``from_states``."""

        return self is not TransitionOutcome.REFUSED


class AdmissionDenied(ValueError):
    """The request is outside the explicit operator-admission contract."""


class IdempotencyConflict(ValueError):
    """An instruction identifier was reused for different work."""


class ScopeRequired(ValueError):
    """Explicit completion is refused: unresolved residuals block it.

    Raised by :meth:`QueueService.complete` when a wired
    ``residual_check`` reports anything other than ``"done"`` (INFRA-274)
    -- a ``"scope_required"`` verdict (blocking residuals, no applied
    disposition) and a ``"same_scope"`` verdict (an applied disposition
    that keeps the parent active) both refuse completion; only ``"done"``
    lets it proceed. ``reason`` is the verdict's own reason constant and
    ``residuals`` lists the blocking rows, so a caller (e.g. the CLI) can
    report them without re-deriving anything.
    """

    def __init__(self, verdict: BarrierVerdict) -> None:
        self.result = verdict.result
        self.reason = verdict.reason
        self.residuals = verdict.inventory.blocking
        blocking = ", ".join(
            f"{residual.kind}:{residual.identity}" for residual in self.residuals
        )
        super().__init__(
            f"issue completion refused ({verdict.result}): "
            f"{blocking or verdict.reason}"
        )


class ActiveCellCompletion(ValueError):
    """A queued issue cannot be completed while its project has an
    active project cell: the cell may be dispatching it right now.

    INFRA-570: ``code`` is a registered refusal whose clear names the
    supported path for a queued issue that was folded into or
    superseded by another -- ``settle --superseded-by`` -- which proves
    the issue is not the cell's current work instead of refusing."""

    code = "issue_in_active_cell"

    def __init__(self, issue_id: str) -> None:
        self.issue_id = issue_id
        super().__init__(
            f"issue {issue_id} belongs to a project with an active project "
            "cell; if it was folded into or superseded by another issue, "
            f"run settle {issue_id} --superseded-by <issue> --evidence <text>"
        )


class SupersessionRefused(ValueError):
    """INFRA-570: ``complete(..., superseded_by=...)`` refused; ``code``
    is a registered refusal. Raised before any write."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


def supersession_refusal_in(
    connection: sqlite3.Connection,
    *,
    issue_id: str,
    project_key: str,
    superseded_by: str,
) -> SupersessionRefused | None:
    """INFRA-570: ``superseded_by_invalid`` when ``superseded_by`` is not
    an admitted issue of ``project_key`` (unknown, another project, or
    the issue itself), else ``None``.

    The superseding issue need not be done: a cancelled absorber is done
    anyway, and an issue may be folded into one still in progress.
    """

    row = connection.execute(
        "SELECT project_key FROM admitted_issues WHERE issue_id = ?",
        (superseded_by,),
    ).fetchone()
    if (
        superseded_by == issue_id
        or row is None
        or str(row["project_key"]) != project_key
    ):
        return SupersessionRefused(
            "superseded_by_invalid",
            f"{superseded_by} is not another admitted issue of project "
            f"{project_key}",
        )
    return None


def _utc_now() -> datetime:
    return datetime.now(UTC)


# INFRA-227: Linear workflow states that mean the issue is genuinely
# finished. Any other status (including one this orchestrator does not
# yet recognize) is treated as non-terminal, but ``None`` (the read
# failed or the issue could not be resolved) is never treated as
# non-terminal -- reactivation fails closed on an unknown status.
_LINEAR_TERMINAL_STATUSES = frozenset({"Done", "Canceled", "Cancelled", "Duplicate"})


#: INFRA-531: the ``admitted_issues.state`` values that are terminal.
#: ``IssueState`` has no cancelled member: a Linear cancellation reaches
#: the queue as a Done transition (``linear_reconcile``), so ``done`` is
#: the one terminal state a row can hold.
TERMINAL_ISSUE_STATES = frozenset({IssueState.DONE.value})


class TerminalIssueNotSettleable(ValueError):
    """INFRA-531: :func:`settle_terminal_issue_in` was asked to settle an
    issue whose row is not terminal (or not in the named project). Raised
    before any write."""


@dataclass(frozen=True, slots=True)
class TerminalIssueSettlement:
    """What one :func:`settle_terminal_issue_in` call wrote."""

    project_key: str
    issue_id: str
    closed_claims: tuple[str, ...]
    retired_packets: tuple[str, ...]
    cleanup_requested: tuple[str, ...]
    writers_returned: tuple[str, ...] = ()
    #: INFRA-596: correction ids resolved with ``resolution_reason=
    #: "issue_terminal"`` by this call (``lead_outbox.
    #: resolve_corrections_for_issue_done_in``); held ones are not listed.
    resolved_corrections: tuple[str, ...] = ()

    @property
    def changed(self) -> bool:
        return bool(
            self.closed_claims
            or self.retired_packets
            or self.cleanup_requested
            or self.writers_returned
            or self.resolved_corrections
        )


def settle_terminal_issue_in(
    connection: sqlite3.Connection,
    events: EventStore,
    *,
    claims: WorkClaims,
    worktree_leases: WorktreeLeases | None,
    project_key: str,
    issue_id: str,
    now: datetime,
    reason: str,
    evidence: str,
    cleanup_reason: str,
) -> TerminalIssueSettlement:
    """Settle every open record a terminal issue still holds (INFRA-531).

    The ONE place an issue reaching a terminal state settles its harness
    lifecycle, on the caller's already-open transaction. Its callers are
    the only two writers of ``admitted_issues.state = 'done'``
    (:meth:`QueueService.complete` and the DONE branch of
    :meth:`QueueService._apply_transition`, which every ``transition``/
    ``transition_if``/``transition_if_in`` caller -- merge settlement,
    acceptance, Linear reconcile -- lands in), plus the worktree cleanup
    pass (``WorktreeLeases.settle_done_issues``), which re-settles a done
    issue that gained a record after its Done write. A guard test
    (``tests/test_terminal_issue_settle.py``) fails when any other code
    writes a terminal state.

    Identity: the ``admitted_issues`` row for ``issue_id`` must be in
    ``project_key`` and terminal on THIS connection; otherwise
    :class:`TerminalIssueNotSettleable` is raised before any write.

    Writes, in order, each through its existing owner:

    * every active ``work_claims`` row of the issue closes
      (``WorkClaims.close_for_issue_in``, one ``work_claim.closed`` each);
    * every still-``planned`` rework packet retires through the ledger's
      ``planned -> rejected`` CAS
      (``lead_outbox.retire_rework_packets_for_issue_in``). A reserved
      packet is left to its own settlement lifecycle: a child may still
      be running it;
    * every correction of the issue still ``pending``/``acknowledged``
      resolves with ``resolution_reason="issue_terminal"`` through the
      ONE shared path INFRA-470's ``ci-settle`` retirement also uses
      (``lead_outbox.resolve_corrections_for_issue_done_in``, INFRA-596):
      an active replacement reservation is released first; a
      ``ci_failure`` correction whose escalated merge is still ``failed``
      in ``ci_merge_ledger``, and a Reviewer/QA correction whose return to
      the lead is still pending, are held open with zero writes;
    * the bound roadmap node completes
      (``graph_lifecycle.complete_bound_node_in``, which also carries the
      INFRA-361 review-custody fence and raises ``ReviewCustodyActive``);
    * every live Reviewer-held lease with no other owner returns to the
      Builder (``WorktreeLeases.return_reviewer_writers_in``, the ordinary
      ``transfer_writer_in`` CAS) when ``worktree_leases`` is wired. A
      lease under review custody, a merged or open review of its
      candidate, or CI repair custody keeps its writer for that owner;
    * every live lease not yet requested gets one cleanup request
      (``WorktreeLeases.request_cleanup_in``) when ``worktree_leases`` is
      wired.

    Packets and wakes other than planned rework packets and pending/
    acknowledged corrections are not written: the cleanup obligations
    ignore them once the issue is done (``worktrees.OBLIGATION_QUERIES``),
    and a child still running a packet holds the lease through
    ``child_started``.

    Replay: every step is a compare-and-set on the open state, so a
    second call writes nothing and returns an unchanged settlement.
    """

    row = connection.execute(
        "SELECT project_key, state FROM admitted_issues WHERE issue_id = ?",
        (issue_id,),
    ).fetchone()
    if (
        row is None
        or str(row["project_key"]) != project_key
        or str(row["state"]) not in TERMINAL_ISSUE_STATES
    ):
        raise TerminalIssueNotSettleable(
            f"issue {issue_id!r} is not terminal in project {project_key!r}"
        )
    closed = claims.close_for_issue_in(connection, issue_id=issue_id, reason=reason)
    retired = retire_rework_packets_for_issue_in(
        connection,
        events,
        project_key=project_key,
        issue_id=issue_id,
        now=now,
        reason=reason,
    )
    resolved_corrections = resolve_corrections_for_issue_done_in(
        connection,
        events,
        project_key=project_key,
        issue_id=issue_id,
        now=now,
    ).resolved
    graph_lifecycle.complete_bound_node_in(
        connection, project_key, issue_id, evidence=evidence, now=now
    )
    requested: tuple[str, ...] = ()
    writers: tuple[str, ...] = ()
    if worktree_leases is not None:
        writers = worktree_leases.return_reviewer_writers_in(
            connection, project_key, issue_id
        )
        requested = worktree_leases.request_cleanup_in(
            connection, project_key, issue_id, reason=cleanup_reason
        )
    return TerminalIssueSettlement(
        project_key=project_key,
        issue_id=issue_id,
        closed_claims=tuple(claim.claim_id for claim in closed),
        retired_packets=retired,
        cleanup_requested=requested,
        writers_returned=writers,
        resolved_corrections=resolved_corrections,
    )


class QueueService:
    """Own explicit admission, reprioritization, and stable queue ordering."""

    def __init__(
        self,
        database: Database,
        events: EventStore,
        registered_projects: Iterable[str],
        now: Callable[[], datetime] = _utc_now,
        claims: WorkClaims | None = None,
        residual_check: (
            Callable[[sqlite3.Connection, str, str], BarrierVerdict] | None
        ) = None,
    ) -> None:
        self._database = database
        self._events = events
        self._registered_projects = frozenset(registered_projects)
        self._now = now
        # INFRA-222: a caller may hand in a shared instance; otherwise
        # one is constructed lazily here, so every existing
        # zero-``claims`` composition (production and tests alike)
        # keeps working with no call-site change required.
        self._claims = (
            claims if claims is not None else WorkClaims(database, events=events)
        )
        # INFRA-274: optional completion-barrier check, called as
        # ``residual_check(connection, project_key, issue_id)`` inside
        # ``complete``'s own transaction. A PUBLIC, mutable attribute --
        # this service is often built before the barrier that wraps its
        # own ``ResidualDispositionStore`` exists (the store itself
        # depends on a ``QueueService`` to admit follow-ups), so a
        # caller composing both together wires this in after
        # construction. ``None`` (the default) keeps ``complete``'s
        # pre-barrier behavior byte-for-byte.
        self.residual_check = residual_check
        # INFRA-386: optional durable worktree-cleanup-request queue,
        # mirroring ``residual_check``'s own public, mutable, post-
        # construction injection shape -- this service is often built
        # before the ``WorktreeLeases`` store it would enqueue against
        # exists. ``None`` (the default) keeps ``complete`` and every
        # DONE transition's pre-386 behavior byte-for-byte: no request
        # is enqueued. When wired, ``complete``'s Done write and the
        # shared DONE transition branch in ``_apply_transition`` both
        # call ``request_cleanup_in`` on their own already-open
        # connection, so the request commits atomically with the
        # completion that justifies it, or rolls back with it.
        self.worktree_leases: WorktreeLeases | None = None

    def admit(self, request: AdmissionRequest) -> QueuedIssue:
        """Admit one explicitly supplied issue, idempotently."""

        with self._database.transaction() as connection:
            return self.admit_in(connection, request)

    def admit_in(
        self, connection: sqlite3.Connection, request: AdmissionRequest
    ) -> QueuedIssue:
        """``admit``'s validation, idempotency, and write, composed onto
        the caller's own open connection.

        INFRA-274: a caller that must admit an issue and write a
        work-graph node/edge in the SAME atomic unit -- so the two can
        never drift -- needs the row insert and event append to run on
        a connection it already holds open, rather than ``admit``
        opening a second, independent transaction underneath it.
        Mirrors ``transition_if_in``: identical validation, identical
        :class:`IdempotencyConflict`/:class:`AdmissionDenied` semantics,
        identical row shape and ``issue.admitted`` event, just driven on
        ``connection`` instead of ``self._database``. ``admit`` itself
        is now a thin wrapper that opens one transaction and calls this.
        """

        self._validate_admission(request)
        # INFRA-331: a project with a retired team and no live team is
        # decommissioned; a fresh admission is a zero-effect refusal,
        # proven on this same connection so a concurrent decommission
        # commit can never be raced by an admission landing just after.
        if project_is_decommissioned(connection, request.project_key):
            raise AdmissionDenied(
                f"project {request.project_key!r} is decommissioned"
            )
        existing_instruction = connection.execute(
            "SELECT * FROM admitted_issues WHERE instruction_id = ?",
            (request.instruction_id,),
        ).fetchone()
        if existing_instruction is not None:
            existing = self._row_to_issue(existing_instruction)
            if self._matches_request(existing, request):
                return existing
            raise IdempotencyConflict(
                f"instruction id {request.instruction_id} was already used"
            )

        existing_issue = connection.execute(
            "SELECT * FROM admitted_issues WHERE issue_id = ?",
            (request.issue_id,),
        ).fetchone()
        if existing_issue is not None:
            raise AdmissionDenied(f"issue {request.issue_id} is already admitted")

        now = self._aware_now().isoformat()
        # INFRA-280: ``admitted_issues.dependency_ready`` is no longer a
        # writer input -- dependency readiness is derived from the work
        # graph's prerequisite edges (see
        # ``project_work_graph.issue_dependency_readiness``), so this
        # column write never goes beyond its schema ``NOT NULL DEFAULT
        # 1``. ``request.dependency_ready`` (still on
        # ``AdmissionRequest`` for callers that have not migrated their
        # own construction sites) is deliberately never read here.
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                request.issue_id,
                request.project_key,
                request.linear_priority,
                IssueState.QUEUED.value,
                request.instruction_id,
                1,
                request.overlap_risk,
                now,
                now,
            ),
        )
        self._events.append(
            connection,
            EventInput(
                event_type="issue.admitted",
                aggregate_type="issue",
                aggregate_id=request.issue_id,
                correlation_id=request.instruction_id,
                actor="operator",
                # INFRA-399: ``requested_by`` is added ONLY when the
                # caller named one, so a payload written without it is
                # byte-identical to every historical ``issue.admitted``.
                # ``actor`` stays "operator" -- the admission authority
                # is unchanged; this records who asked for it.
                payload={
                    "project_key": request.project_key,
                    "priority": request.linear_priority,
                    "dependency_ready": True,
                    "overlap_risk": request.overlap_risk,
                    **(
                        {}
                        if request.requested_by is None
                        else {"requested_by": request.requested_by}
                    ),
                },
            ),
        )
        row = connection.execute(
            "SELECT * FROM admitted_issues WHERE issue_id = ?",
            (request.issue_id,),
        ).fetchone()
        return self._row_to_issue(row)

    def reactivate(
        self, request: AdmissionRequest, *, linear_status: str | None
    ) -> QueuedIssue:
        """Reactivate an already-admitted ``done`` row an operator reopened.

        INFRA-227: Linear can be reopened to a non-terminal workflow
        state while the local row still reads ``done`` from a prior
        explicit completion (``complete``). Plain ``admit`` refuses this
        outright ("already admitted"), and there is no supported
        transition to move a ``done`` row back to ``queued``. This reuses
        the existing admission machinery -- the same
        :class:`AdmissionRequest` an operator would use to admit the
        issue -- gated by the Linear status the caller already read, so
        no new intent, protocol, or workflow state is introduced.

        Every precondition fails closed with :class:`AdmissionDenied`
        before any write. Idempotent: replaying the exact same
        ``instruction_id`` for this issue after a successful reactivation
        returns the row unchanged and journals nothing new; reusing that
        instruction id for a *different* issue raises
        :class:`IdempotencyConflict`, exactly as ``admit`` does.
        """

        self._validate_admission(request)

        existing_instruction = self._database.execute(
            "SELECT * FROM admitted_issues WHERE instruction_id = ?",
            (request.instruction_id,),
        ).fetchone()
        if existing_instruction is not None:
            existing = self._row_to_issue(existing_instruction)
            if existing.issue_id != request.issue_id:
                raise IdempotencyConflict(
                    f"instruction id {request.instruction_id} was already used"
                )
            if existing.state is not IssueState.DONE:
                return existing

        row = self._database.execute(
            "SELECT * FROM admitted_issues WHERE issue_id = ?",
            (request.issue_id,),
        ).fetchone()
        if row is None:
            raise AdmissionDenied(
                f"issue {request.issue_id} is not admitted; nothing to reactivate"
            )
        current = self._row_to_issue(row)
        if current.project_key != request.project_key:
            raise AdmissionDenied(
                f"issue {request.issue_id} does not belong to project "
                f"{request.project_key}"
            )
        if current.state is not IssueState.DONE:
            raise AdmissionDenied(f"issue {request.issue_id} is already admitted")
        if linear_status is None or linear_status in _LINEAR_TERMINAL_STATUSES:
            raise AdmissionDenied(
                f"issue {request.issue_id} is not reactivatable while Linear "
                f"reports status {linear_status!r}"
            )

        now = self._aware_now().isoformat()
        with self._database.transaction() as connection:
            # INFRA-331: re-proven on this transaction's own connection,
            # immediately before the write -- a decommission that lands
            # first must refuse this reactivation too.
            if project_is_decommissioned(connection, request.project_key):
                raise AdmissionDenied(
                    f"project {request.project_key!r} is decommissioned"
                )
            # INFRA-280: same non-write as ``admit_in`` -- reactivation
            # resets ``dependency_ready`` to its schema default rather
            # than propagating ``request.dependency_ready``; the graph
            # is the sole readiness authority for every migrated reader.
            cursor = connection.execute(
                "UPDATE admitted_issues SET state = ?, instruction_id = ?, "
                "priority = ?, dependency_ready = ?, overlap_risk = ?, "
                "updated_at = ? WHERE issue_id = ? AND state = ?",
                (
                    IssueState.QUEUED.value,
                    request.instruction_id,
                    request.linear_priority,
                    1,
                    request.overlap_risk,
                    now,
                    request.issue_id,
                    IssueState.DONE.value,
                ),
            )
            if cursor.rowcount != 1:
                raise AdmissionDenied(
                    f"issue {request.issue_id} is already admitted"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="issue.reactivated",
                    aggregate_type="issue",
                    aggregate_id=request.issue_id,
                    correlation_id=request.instruction_id,
                    actor="operator",
                    payload={
                        "from": "done",
                        "to": "queued",
                        "linear_status": linear_status,
                        "project_key": request.project_key,
                        "priority": request.linear_priority,
                        "dependency_ready": True,
                        # INFRA-399: same record-only handle as
                        # ``issue.admitted``; absent when not named.
                        **(
                            {}
                            if request.requested_by is None
                            else {"requested_by": request.requested_by}
                        ),
                    },
                ),
            )
        return self.get(request.issue_id)

    def reprioritize(
        self, issue_id: str, priority: int, *, requested_by: str | None = None
    ) -> QueuedIssue:
        """Change queue priority and record the change atomically.

        INFRA-399: ``requested_by`` is the optional "who asked" handle a
        delegating caller (the Coordinator) may name; it is recorded on
        the EXISTING ``issue.reprioritized`` payload and only when
        given, so an omitted requester leaves that payload byte-identical
        to today's. It is never read back to permit or refuse anything.
        """

        self._validate_priority(priority)
        current = self.get(issue_id)
        if current.linear_priority == priority:
            return current
        now = self._aware_now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET priority = ?, updated_at = ? "
                "WHERE issue_id = ?",
                (priority, now, issue_id),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="issue.reprioritized",
                    aggregate_type="issue",
                    aggregate_id=issue_id,
                    actor="operator",
                    payload={
                        "from": current.linear_priority,
                        "to": priority,
                        **(
                            {}
                            if requested_by is None
                            else {"requested_by": requested_by}
                        ),
                    },
                ),
            )
        return self.get(issue_id)

    def complete(
        self,
        issue_id: str,
        *,
        reason: str,
        evidence: str,
        superseded_by: str | None = None,
    ) -> QueuedIssue:
        """Mark externally completed work done and journal the operator evidence.

        INFRA-570: ``superseded_by`` names the issue of the same project
        this one was folded into (:func:`supersession_refusal_in`). It
        skips ONLY the active-cell guard: that guard protects a queued
        issue the cell may be dispatching, and dispatch compare-and-sets
        ``queued -> in_development`` in the same transaction that opens
        the claim and assignment, so reading ``queued`` under this
        immediate transaction already proves no dispatch owns it. The
        Done write journals ``superseded_by`` on ``issue.completed``.
        """

        if not reason.strip():
            raise ValueError("completion reason is required")
        if not evidence.strip():
            raise ValueError("completion evidence is required")
        moment = self._aware_now()
        now = moment.isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM admitted_issues WHERE issue_id = ?",
                (issue_id,),
            ).fetchone()
            if row is None:
                raise KeyError(issue_id)
            current = self._row_to_issue(row)
            if current.state is not IssueState.DONE:
                # INFRA-274: the completion barrier gets the FIRST say,
                # on this SAME connection, before any other completion
                # precondition -- a wired check that refuses leaves
                # every row (including the active-cell check below)
                # completely untouched.
                if self.residual_check is not None:
                    verdict = self.residual_check(
                        connection, current.project_key, issue_id
                    )
                    if verdict.result != "done":
                        raise ScopeRequired(verdict)
                if superseded_by is not None:
                    refusal = supersession_refusal_in(
                        connection,
                        issue_id=issue_id,
                        project_key=current.project_key,
                        superseded_by=superseded_by,
                    )
                    if refusal is not None:
                        raise refusal
                elif current.state is IssueState.QUEUED:
                    active_cell = connection.execute(
                        "SELECT 1 FROM project_cells WHERE project_key = ? "
                        "AND state IN ("
                        "'starting', 'active', 'handoff_required', 'paused'"
                        ") LIMIT 1",
                        (current.project_key,),
                    ).fetchone()
                    if active_cell is not None:
                        raise ActiveCellCompletion(issue_id)
                connection.execute(
                    "UPDATE admitted_issues SET state = ?, updated_at = ? "
                    "WHERE issue_id = ?",
                    (IssueState.DONE.value, now, issue_id),
                )
                self._events.append(
                    connection,
                    EventInput(
                        event_type="issue.completed",
                        aggregate_type="issue",
                        aggregate_id=issue_id,
                        actor="operator",
                        payload={
                            "from": current.state.value,
                            "reason": reason,
                            "evidence": evidence,
                            **(
                                {}
                                if superseded_by is None
                                else {"superseded_by": superseded_by}
                            ),
                        },
                    ),
                )
                # INFRA-531: the ONE terminal settle, in the SAME
                # transaction as this Done write (INFRA-222 claims,
                # INFRA-313 rework packets, INFRA-349 bound node,
                # INFRA-386 cleanup request). The idempotent DONE
                # re-entry above never reaches here, so a replay writes
                # nothing.
                settle_terminal_issue_in(
                    connection,
                    self._events,
                    claims=self._claims,
                    worktree_leases=self.worktree_leases,
                    project_key=current.project_key,
                    issue_id=issue_id,
                    now=moment,
                    reason="issue.completed",
                    evidence=evidence,
                    cleanup_reason="issue.completed",
                )
        return self.get(issue_id)

    def transition(
        self,
        issue_id: str,
        state: IssueState,
        *,
        actor: str,
        reason: str,
    ) -> QueuedIssue:
        """Record one review-flow lifecycle transition for an admitted issue."""

        result = self._transition(
            issue_id,
            state,
            actor=actor,
            reason=reason,
            from_states=None,
        )
        assert result is not None
        return result

    def transition_if(
        self,
        issue_id: str,
        state: IssueState,
        *,
        from_states: set[IssueState] | frozenset[IssueState],
        actor: str,
        reason: str,
    ) -> QueuedIssue | None:
        """Transition only from an allowed source state, atomically."""

        return self._transition(
            issue_id,
            state,
            actor=actor,
            reason=reason,
            from_states=frozenset(from_states),
        )

    def transition_if_in(
        self,
        connection: sqlite3.Connection,
        issue_id: str,
        state: IssueState,
        *,
        from_states: set[IssueState] | frozenset[IssueState],
        actor: str,
        reason: str,
    ) -> TransitionOutcome:
        """``transition_if``'s writes, composed into the caller's own transaction.

        INFRA-222 (Sol correction): ``return_corrections_to_lead`` must
        fence its stale-return check, its conditional queue transition,
        and its ``review.returned`` completion marker inside ONE
        ``BEGIN IMMEDIATE`` transaction, so a second reconciler that
        observes the marker already written never re-applies (or
        wrongly refuses) the transition. That requires the queue write
        itself to run on the SAME connection as the marker check/append
        rather than opening its own transaction the way ``transition``
        and ``transition_if`` do -- this mirrors ``_transition``'s
        writes exactly (the ``issue.transitioned`` event and DONE's
        work-claim closure included) but takes an already-open
        connection instead.

        Returns a :class:`TransitionOutcome`: ``REFUSED`` if the
        issue's current state was outside ``from_states`` -- e.g.
        newer work already advanced it past the state this caller
        expected; ``ACCEPTED_CHANGED`` if the row actually moved;
        ``ACCEPTED_NOOP`` if the issue was already sitting at the
        target state within ``from_states`` -- an allowed no-op the
        caller must still treat as accepted (journal effects, record a
        non-superseded outcome), never conflated with a refusal. A
        refusal is not an error: the caller decides what a stale,
        superseded return means for its own durable record.
        """

        outcome, _ = self._apply_transition(
            connection,
            issue_id,
            state,
            actor=actor,
            reason=reason,
            from_states=frozenset(from_states),
        )
        return outcome

    def _transition(
        self,
        issue_id: str,
        state: IssueState,
        *,
        actor: str,
        reason: str,
        from_states: frozenset[IssueState] | None,
    ) -> QueuedIssue | None:

        with self._database.transaction() as connection:
            outcome, current = self._apply_transition(
                connection,
                issue_id,
                state,
                actor=actor,
                reason=reason,
                from_states=from_states,
            )
            if outcome is TransitionOutcome.REFUSED and current is None:
                return None
        return self.get(issue_id)

    def _apply_transition(
        self,
        connection: sqlite3.Connection,
        issue_id: str,
        state: IssueState,
        *,
        actor: str,
        reason: str,
        from_states: frozenset[IssueState] | None,
    ) -> tuple[TransitionOutcome, QueuedIssue | None]:
        """The shared write path behind ``_transition`` and ``transition_if_in``.

        Returns ``(outcome, current)``: ``current`` is the row's
        pre-write shape, or ``None`` only when ``from_states`` refused
        the write (``outcome`` is ``REFUSED``).
        """

        if not reason.strip():
            raise ValueError("transition reason is required")
        moment = self._aware_now()
        now = moment.isoformat()
        row = connection.execute(
            "SELECT * FROM admitted_issues WHERE issue_id = ?",
            (issue_id,),
        ).fetchone()
        if row is None:
            raise KeyError(issue_id)
        current = self._row_to_issue(row)
        if from_states is not None and current.state not in from_states:
            return TransitionOutcome.REFUSED, None
        if current.state is state:
            return TransitionOutcome.ACCEPTED_NOOP, current
        connection.execute(
            "UPDATE admitted_issues SET state = ?, updated_at = ? "
            "WHERE issue_id = ?",
            (state.value, now, issue_id),
        )
        self._events.append(
            connection,
            EventInput(
                event_type="issue.transitioned",
                aggregate_type="issue",
                aggregate_id=issue_id,
                actor=actor,
                payload={
                    "from": current.state.value,
                    "to": state.value,
                    "reason": reason,
                },
            ),
        )
        if state is IssueState.DONE:
            # INFRA-531: the SHARED write path behind ``transition``/
            # ``transition_if``/``transition_if_in`` -- merge settlement
            # (``_transition_after_merge``), acceptance, Linear
            # reconcile and every other transition caller land here for
            # a Done write -- settles through the ONE terminal settle in
            # this SAME transaction. ``ACCEPTED_NOOP`` above never
            # reaches here, so a replayed transition writes nothing.
            settle_terminal_issue_in(
                connection,
                self._events,
                claims=self._claims,
                worktree_leases=self.worktree_leases,
                project_key=current.project_key,
                issue_id=issue_id,
                now=moment,
                reason="issue.completed",
                evidence=reason,
                cleanup_reason="issue.done",
            )
        elif current.state is IssueState.DONE:
            # INFRA-500: the inverse -- an issue leaving Done (a CI
            # escalation, a same-scope or corrections return) reopens
            # the node its Done write completed, in this SAME
            # transaction, so the graph never still calls it done.
            graph_lifecycle.reopen_bound_node_in(
                connection,
                current.project_key,
                issue_id,
                issue_state=state.value,
                evidence=reason,
                now=moment,
            )
        return TransitionOutcome.ACCEPTED_CHANGED, current

    def get(self, issue_id: str) -> QueuedIssue:
        """Read one admitted issue."""

        row = self._database.execute(
            "SELECT * FROM admitted_issues WHERE issue_id = ?",
            (issue_id,),
        ).fetchone()
        if row is None:
            raise KeyError(issue_id)
        return self._row_to_issue(row)

    def list_ranked(self, now: datetime) -> list[QueuedIssue]:
        """Return active queue items in deterministic scheduling order.

        INFRA-280: dependency readiness is no longer read from the
        persisted ``dependency_ready`` column -- it is derived per
        project from the work graph's own prerequisite edges (see
        ``project_work_graph.issue_dependency_readiness``), the same
        authority dispatch already uses. Ranking is otherwise unchanged
        (priority ASC, then ready-before-not-ready, then admitted_at
        ASC, overlap_risk ASC, issue_id ASC); this spans every
        registered project in one call (unlike the per-project
        ``project_driver``/``dashboard_sources`` readers), so readiness
        is derived once per distinct project among the ranked rows,
        never once per row.
        """

        if now.tzinfo is None:
            raise ValueError("ranking time must be timezone-aware")
        rows = self._database.execute(
            "SELECT * FROM admitted_issues WHERE state IN (?, ?)",
            (IssueState.QUEUED.value, IssueState.BLOCKED.value),
        ).fetchall()
        issues = [self._row_to_issue(row) for row in rows]
        readiness = self._dependency_readiness_by_project(now, issues)

        def sort_key(
            issue: QueuedIssue,
        ) -> tuple[int, bool, datetime, int, str]:
            ready = readiness[issue.issue_id].ready
            return (
                issue.linear_priority,
                not ready,
                issue.admitted_at,
                issue.overlap_risk,
                issue.issue_id,
            )

        return sorted(issues, key=sort_key)

    def dependency_readiness(
        self, issue_id: str, *, now: datetime
    ) -> DependencyReadiness | None:
        """One issue's dependency readiness, per the work graph alone.

        INFRA-349 correction b1fa03ad: the work graph
        (``project_work_graph.issue_dependency_readiness``) is the sole
        dependency-readiness authority for every supported execution
        decision -- this is a thin, read-only convenience over it for a
        caller (the remote retry command) that has an issue id but not
        its project key already in hand. Never reads or writes the
        historical ``admitted_issues.dependency_ready`` column. Returns
        ``None`` only if the issue's own node is absent from its
        project's graph projection, which is not expected for an
        admitted issue; a caller treats that the same as "not ready".
        """

        current = self.get(issue_id)
        readiness = self._dependency_readiness_by_project(now, [current])
        return readiness.get(issue_id)

    def _dependency_readiness_by_project(
        self, now: datetime, issues: list[QueuedIssue]
    ) -> dict[str, DependencyReadiness]:
        # Local import: ``project_work_graph`` imports ``cells``, which
        # imports THIS module -- a module-level import here would cycle.
        # ``DependencyReadiness`` itself is imported only under
        # ``TYPE_CHECKING`` above (it is used in annotations only, kept
        # unevaluated by ``from __future__ import annotations``).
        from hermes_orchestrator.project_work_graph import issue_dependency_readiness

        readiness: dict[str, DependencyReadiness] = {}
        for project_key in sorted({issue.project_key for issue in issues}):
            readiness.update(
                issue_dependency_readiness(self._database, project_key, now=now)
            )
        return readiness

    def _validate_admission(self, request: AdmissionRequest) -> None:
        if request.admitted_by != "operator":
            raise AdmissionDenied("admission requires an explicit operator instruction")
        if not request.instruction_id.strip():
            raise AdmissionDenied("operator instruction id is required")
        if not request.issue_id.strip():
            raise AdmissionDenied("issue id is required")
        if request.project_key not in self._registered_projects:
            raise AdmissionDenied(f"project {request.project_key} is not registered")
        self._validate_priority(request.linear_priority)
        if request.overlap_risk < 0:
            raise AdmissionDenied("overlap risk cannot be negative")

    @staticmethod
    def _validate_priority(priority: int) -> None:
        if priority not in range(1, 5):
            raise AdmissionDenied("priority must be from 1 through 4")

    def _aware_now(self) -> datetime:
        value = self._now()
        if value.tzinfo is None:
            raise ValueError("clock must return a timezone-aware datetime")
        return value.astimezone(UTC)

    @staticmethod
    def _matches_request(issue: QueuedIssue, request: AdmissionRequest) -> bool:
        # INFRA-280: ``dependency_ready`` dropped out of this comparison
        # deliberately -- ``admit_in`` no longer writes
        # ``request.dependency_ready`` (see there), so it is no longer a
        # meaningful admission input to replay-match against.
        return (
            issue.issue_id == request.issue_id
            and issue.project_key == request.project_key
            and issue.linear_priority == request.linear_priority
            and issue.overlap_risk == request.overlap_risk
        )

    @staticmethod
    def _row_to_issue(row: sqlite3.Row) -> QueuedIssue:
        return QueuedIssue(
            issue_id=str(row["issue_id"]),
            project_key=str(row["project_key"]),
            linear_priority=int(row["priority"]),
            state=IssueState(row["state"]),
            instruction_id=str(row["instruction_id"]),
            dependency_ready=bool(row["dependency_ready"]),
            overlap_risk=int(row["overlap_risk"]),
            admitted_at=datetime.fromisoformat(row["admitted_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )
