"""Packet admission service (INFRA-186).

The narrow gate that decides whether one Agent-tool subagent launch may
proceed: it either atomically reserves the requested packet or refuses
with one bounded, explainable reason. Every check runs in a fixed,
fail-closed order — an authoritative session/cell, an assignment
freeze, the packet's own identity and tier/effort contract, an active
work-graph execution identity for the packet's parent issue (INFRA-274),
host resource headroom — before the ledger's own compare-and-swap
reservation is attempted. No exception ever escapes ``admit``: an
unexpected failure anywhere in the chain is itself a refusal, never a
crash that could leave the caller uncertain whether a subagent was
launched. Prompt text and model output are never read, stored, or
logged here.

INFRA-338: a managed packet starts only when the SAME graph
:mod:`~hermes_orchestrator.scheduler` uses for dispatch says its
prerequisites and resource claims permit it, and two concurrent
reservations can never both acquire the same EXCLUSIVE resource --
a physical worktree, or another genuinely shared mutable resource
(INFRA-371: ``file:`` edit scope is never exclusive and may overlap
freely across proven isolated worktrees, including a same-issue
parent/child pair; only a shared physical checkout, or a claim
:func:`~hermes_orchestrator.project_work_graph.exclusive_claims`
otherwise classifies as exclusive, ever refuses). The
single reservation predicate -- :func:`reservation_guard_in` (bound to
``reserve``'s own connection as ``PacketAdmission._guard``), run
immediately before its ``BEGIN IMMEDIATE``/CAS -- is now the ONE place
that proves: the parent issue's execution identity (INFRA-274), that
the system is not wound down and the project is not paused (the same
dispatch gates issue owners already use), and that
:func:`~hermes_orchestrator.scheduler.graph_snapshot` reports the
packet's own node ``dispatch_eligible`` -- which already composes
dependency acceptance, exclusive worktree ownership against every
other claim-holding packet (``reserved`` OR ``returned`` -- a returned
packet still holds its claim until accepted/rejected/failed)
(:func:`~hermes_orchestrator.project_work_graph._find_packet_conflict`),
cross-executor claim conflicts against a running roadmap/issue node of
a different issue -- and, INFRA-371, against the packet's OWN parent
issue's live checkout, unless the packet is that parent's proven
CONTINUATION (INFRA-313 slice C: a ``rework:`` reviewer-return packet
on the parent's own free lane,
:func:`~hermes_orchestrator.project_work_graph.continuation_lane_identity`)
(:func:`~hermes_orchestrator.project_work_graph._find_cross_executor_conflict`),
child-slot capacity, and parent-issue terminal state. There is exactly
one overlap/eligibility rule now, proven atomically with the
reservation -- not a separate pre-transaction read
(``_overlap_conflict``, removed) that a concurrent writer could always
interleave with.

INFRA-349 Sol correction (packet 1, 042423cd): ``reservation_guard_in``
and its window-close counterpart, :func:`close_dispatch_window_in`, are
module-level functions specifically so the public ``adopt_packet``
hermes-command path (``cli._hermes_handlers``) can share them on
``adopt``'s own transaction -- an adoption now proves the exact same
reservation authority a launch-time reservation does, atomically with
its own CAS, rather than relying on a documented manual pre-check.

Missed child-stop notification (INFRA-338 item D): ``PacketAdmission``
only ever proves whether a NEW launch may reserve -- it is never the
mechanism that recovers a reservation whose owning child never reports
back. The one wired recovery path today is hook-driven, not
timeout-driven: ``cli._child_event(completed=True)`` (the SubagentStop
hook) calls ``cli._settle_child_packets``, which joins each of the
session's ``lead_children`` rows already marked ``completed`` (one row
per EXECUTION since migration 0113 -- INFRA-359) to its launching
``tool_use_id`` -- FIRST the execution's own bound ``tool_use_id``
column when evidence already bound it, and only for a child whose
completed execution is still unbound does it fall back to a transcript
scan (``cli._tool_use_ids_for_agent``) -- and settles the matching
``reserved`` packet ``completed`` -- and it re-checks EVERY completed
child of the seat on each stop, not only the one that just fired, so a
stop whose own tool_result raced the hook is still caught by the next
child's stop. ``cells.py``'s ``_record_event`` settles a packet the same way
off a durable ``subagent.completed``/``subagent.failed`` event that
already carries a ``packet_id`` and ``parent_tool_use_id``, when that
event stream is the one in use. Both paths require SOME event (a hook
firing, or a control-plane event) to eventually arrive naming the
child.

There is a third primitive, :meth:`~hermes_orchestrator.
subagent_packets.SubagentPackets.expire_orphans`, that fails every
``reserved`` packet whose ``tool_use_id`` is not in a caller-supplied
live set -- exactly the timeout/liveness-based fallback a truly missed
notification (process killed before its Stop hook ever runs, or the
hook itself throwing before reaching ``_child_event``) would need. As
of this change it has NO production caller anywhere in the codebase
(only its own unit test exercises it) -- so a reservation whose
child-stop notification never arrives, and for which no
``subagent.completed``/``subagent.failed`` event is ever recorded
either, has no recovery path today: it stays ``reserved`` forever,
holding one of the cell's ``MAX_ACTIVE_CHILDREN`` slots and its file
claims, until an operator manually rejects it
(:meth:`~hermes_orchestrator.subagent_packets.SubagentPackets.reject`).
This gap is reported here rather than closed by this change: wiring
``expire_orphans`` to a liveness source is a real design decision (what
counts as "live", on what cadence, against which process/session
evidence) that INFRA-338 did not scope.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hermes_orchestrator import scheduler, system_winddown
from hermes_orchestrator.coordinator_actions import (
    CoordinatorActionRequest,
    actionable_builder_blocker,
    pending_coordinator_action_in,
    request_coordinator_action,
)
from hermes_orchestrator.execution_occupancy import (
    resolve_slot_limit,
    slot_limit_for,
)
from hermes_orchestrator.project_work_graph import (
    build_graph,
    issue_execution_active,
    packet_node_id,
)
from hermes_orchestrator.subagent_packets import PacketRefused, SubagentPackets

if TYPE_CHECKING:
    from hermes_orchestrator.db import Database
    from hermes_orchestrator.dispatch_metrics import DispatchMetrics
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.lead_wakes import LeadTerminalWakes
    from hermes_orchestrator.model_tiers import ModelTier
    from hermes_orchestrator.operator_decisions import OperatorDecisions
    from hermes_orchestrator.project_work_graph import WorkGraph
    from hermes_orchestrator.seat_packages import BriefContractDelivery
    from hermes_orchestrator.subagent_packets import SubagentPacket

_VALID_EFFORTS = frozenset({"low", "medium", "high"})


@dataclass(frozen=True, slots=True)
class AdmissionDecision:
    """One explainable admission outcome. ``packet_id`` is set on success.

    ``bound_node_id`` (INFRA-274) is the work-graph execution identity
    (:func:`~hermes_orchestrator.project_work_graph.issue_node_id`) this
    admission was bound to when it succeeded -- ``None`` on any refusal,
    since a refused launch reserves nothing and binds nothing.

    INFRA-304 (Sol correction 6fd70b63), both ``None`` for every caller
    that passes no ``prepare_brief``:

    ``prepared_brief`` is what an admitted launch's ``prepare_brief``
    hook returned from INSIDE the reservation transaction -- the
    contract delivery that is now durably journaled with the
    reservation, carrying the transformed prompt the caller must emit
    now that the transaction has committed.

    ``brief_error`` is the exception that hook raised, on a refusal
    caused by it. The reservation, its ``subagent_packet.reserved``
    event, its dispatch-window close and the delivery journal entry all
    rolled back together, so the packet is still ``planned``, bound to
    no ``tool_use_id``, and a corrected retry can reserve it exactly
    once. The caller owns the typed refusal text; this field only says
    WHICH failure it was.
    """

    allowed: bool
    reason: str
    packet_id: str | None = None
    bound_node_id: str | None = None
    prepared_brief: BriefContractDelivery | None = None
    brief_error: BaseException | None = None


def _refuse(reason: str) -> AdmissionDecision:
    return AdmissionDecision(allowed=False, reason=reason, packet_id=None)


class _BriefPrepareFailed(Exception):
    """Internal (INFRA-304, Sol correction 6fd70b63): raised inside
    ``reserve``'s ``after`` hook when the OPTIONAL ``prepare_brief``
    callable raises, so ``_admit`` can tell a contract-delivery failure
    apart from a window-close failure or a guard crash and report it as
    its own typed refusal. Propagating it out of ``after`` is what rolls
    the reservation back -- that is ``reserve``'s documented fail-closed
    contract for ``after``, and it is the whole point of preparing the
    brief there rather than after admission has committed.
    """

    def __init__(self, cause: BaseException) -> None:
        super().__init__(f"{type(cause).__name__}: {cause}")
        self.cause = cause


class _WindowCloseFailed(Exception):
    """Internal (INFRA-338 packet 3): raised by
    :func:`close_dispatch_window_in` when the LOCAL dispatch-window
    write or its event fails -- distinct from any other exception (e.g.
    a crash inside a ``guard``) so a caller (``PacketAdmission._admit``,
    or ``cli.py``'s ``adopt_packet`` handler) can give a targeted
    ``"reservation failed: ..."`` refusal instead of an unhandled
    crash. Never raised for a failed OPTIONAL attribution lookup, which
    defaults instead of failing the reservation.
    """


def reservation_guard_in(
    connection: sqlite3.Connection,
    *,
    project_key: str,
    issue_id: str,
    packet_id: str,
    now: datetime,
    slot_limit: int | None = None,
    adopting: tuple[str, str] | None = None,
) -> str | None:
    """The ONE in-transaction reservation predicate (INFRA-338; INFRA-349
    Sol correction 042423cd). INFRA-371 correction db630835: the graph it
    builds below compares every worktree claim as the stored TYPED
    identity (``subagent_packets.worktree_identity``/
    ``worktree_leases.worktree_identity``, or a ``claims_json`` entry
    resolved through those rows) -- never a path recomputed from the
    filesystem -- so a packet planned at a symlink alias of another
    packet's or its parent's checkout refuses identically before and
    after the alias (or the target) is unlinked. A ``wt:legacy:``
    identity on either side of any such comparison surfaces here as the
    packet node's ``parked_reason``, prefixed ``worktree_identity_
    unprovable``, which this predicate returns verbatim as the typed,
    zero-write admission refusal. Shared byte-identically between an
    ordinary launch-time reservation
    (:meth:`PacketAdmission._guard`, run on ``reserve``'s own
    connection immediately before its CAS) and the public
    ``adopt_packet`` hermes-command path (``cli._hermes_handlers``'s
    ``adopt_packet``, run on ``adopt``'s own connection immediately
    before ITS CAS) -- there is exactly one reservation authority now,
    proven atomically with whichever CAS is reserving the packet, never
    a human pre-check standing in for it on the adoption path.

    In order:

    1. (INFRA-339 packet 1) no coordinator action is pending that
       exactly names this packet as its ``work_ref``
       (:func:`~hermes_orchestrator.coordinator_actions.
       pending_coordinator_action_in`) -- an operator-actionable
       blocker this SAME packet already raised stays refused, with
       zero reservation, until that EXACT decision resolves. Checked
       first, and on this same reservation connection/transaction, so
       a pending decision can never race a concurrent reservation
       attempt.
    2. the packet's parent issue still has an active work-graph
       execution identity (:func:`issue_execution_active`, INFRA-274
       correction packet 4);
    3. the system is not wound down
       (:func:`~hermes_orchestrator.system_winddown.execution_allowed`)
       and the project is not paused (``project_pauses``) -- the same
       dispatch gates issue owners already prove before admitting new
       work;
    4. :func:`~hermes_orchestrator.scheduler.graph_snapshot` -- the
       SAME graph dispatch itself uses, composed here inside an open
       transaction via its own savepoint -- reports the packet's own
       node (:func:`packet_node_id`) ``dispatch_eligible``, which
       composes dependency acceptance, exclusive worktree/shared-
       resource ownership against every other claim-holding packet
       (``file:`` edit scope may overlap freely across proven isolated
       worktrees), cross-executor claim conflicts -- INCLUDING one
       against the packet's OWN parent issue's live checkout, never
       exempted merely for sharing an issue id (INFRA-371); the ONE
       exemption is the parent's proven CONTINUATION (INFRA-313 slice
       C: id ``rework:``, note ``correction_rework:``, worktree IS the
       parent's live lease, and no other packet of the issue occupies
       that lane -- else parked typed ``lane busy with packet <id>``)
       -- child-slot capacity, and parent-issue terminal state. There
       is NO second reservation predicate: ``SubagentPackets.reserve``
       runs this guard and its own capacity/session/prerequisite
       checks, never a separate lease/holder lookup, so a continuation
       the graph admits is reservable on the parent's lane by
       construction.

    ``slot_limit`` (INFRA-359, correction d1dc74cc P1): the SAME
    resolved effective limit the caller's own reservation CAS enforces
    (:func:`~hermes_orchestrator.execution_occupancy.
    configured_slot_limit`), threaded into :func:`~hermes_orchestrator.
    scheduler.graph_snapshot` so the graph's own dispatch-eligibility
    verdict is proven under the IDENTICAL limit as the reservation it
    gates, rather than always the plain six-slot contract bound --
    a caller with a narrower configured limit (``ThroughputPolicy.
    max_slices`` or the implementer role's own ``max_slices``) could
    otherwise have its graph proof admit a packet its own CAS would
    then refuse (or vice versa). ``None`` (the default, and what the
    ``adopt_packet`` hermes-command path still passes) resolves
    :func:`~hermes_orchestrator.execution_occupancy.resolve_slot_limit`
    with no narrowing.

    ``adopting`` (INFRA-359, correction 138928fb P4/8.5): ``(packet_id,
    tool_use_id)`` when this reservation IS the ``adopt_packet``
    hermes-command path binding a ``planned`` packet to an invocation
    that is ALREADY running as a ``started`` execution -- threaded
    straight into :func:`~hermes_orchestrator.project_work_graph.
    build_graph`'s own ``adopting_packet`` kwarg, which proves the
    exact pairing itself (on this SAME connection/transaction) and
    exempts ONLY that one packet node from the capacity park, never
    any other node and never the graph's own reported
    ``active_worker_count``. ``None`` (every ordinary launch-time
    reservation, and any adoption this proof does not exempt) changes
    nothing -- the capacity park applies at the full count exactly as
    before. This call composes :func:`~hermes_orchestrator.
    project_work_graph.build_graph` and
    :func:`~hermes_orchestrator.scheduler.select_dispatch` directly
    (rather than :func:`~hermes_orchestrator.scheduler.graph_snapshot`,
    which does not yet accept ``adopting_packet``) under the same
    savepoint pattern ``graph_snapshot`` uses, so a standalone
    precheck and a commit-time re-proof both see a stable graph inside
    the caller's own transaction.

    Returns a refusal reason string to refuse (the caller's
    transaction rolls back with zero writes) or ``None`` to let the CAS
    proceed.
    """

    pending_decision_id = pending_coordinator_action_in(
        connection,
        project_key=project_key,
        issue_id=issue_id,
        requesting_role="builder",
        work_ref=packet_id,
    )
    if pending_decision_id is not None:
        return f"coordinator_action_pending: decision {pending_decision_id}"

    identity = issue_execution_active(
        connection, project_key=project_key, issue_id=issue_id
    )
    if not identity.active:
        return f"scope_required: {identity.reason}"

    if not system_winddown.execution_allowed(connection):
        return f"system_held: {system_winddown.system_hold(connection)}"

    paused = connection.execute(
        "SELECT reason FROM project_pauses WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    if paused is not None:
        return f"project_paused: {paused['reason']}"

    # INFRA-359 correction d1dc74cc (P1): the graph proof now uses the
    # SAME resolved limit the caller's own reservation enforces --
    # ``slot_limit=None`` (every caller that has none configured, and
    # the ``adopt_packet`` hermes-command path) still resolves the
    # plain contract bound.
    resolved_slot_limit = (
        resolve_slot_limit() if slot_limit is None else int(slot_limit)
    )
    # INFRA-359 (correction 138928fb, P4/8.5): ``scheduler.graph_snapshot``
    # does not accept ``adopting_packet`` yet (scheduler.py is out of
    # scope for this change), so this composes the same two calls it
    # makes -- ``build_graph`` then ``select_dispatch`` -- directly,
    # under the identical savepoint ``graph_snapshot`` wraps them in.
    connection.execute("SAVEPOINT work_graph_snapshot")
    try:
        graph = build_graph(
            connection,
            project_key,
            now=now,
            slot_limit=resolved_slot_limit,
            adopting_packet=adopting,
        )
        selection = scheduler.select_dispatch(graph)
    finally:
        connection.execute("RELEASE work_graph_snapshot")
    target_node_id = packet_node_id(packet_id)
    node = next(
        (
            candidate
            for candidate in graph.nodes
            if candidate.node_id == target_node_id
        ),
        None,
    )
    if node is None:
        return "packet is not represented in the current work graph"
    if not node.dispatch_eligible:
        return node.parked_reason or "packet is not dispatch eligible"
    # INFRA-601 correction 62e69fab packet 4: the correction share is a
    # reservation rule, not only a selection hint -- a correction packet
    # the selection deferred for the share never takes a slot the ready
    # work it waits behind was given.
    share_skip = selection.skipped.get(node.node_id, "")
    if scheduler.is_correction_node(node) and share_skip.startswith(
        scheduler.CORRECTION_SHARE_SKIP
    ):
        return correction_share_full_reason(graph, selection, share_skip)
    return None


#: INFRA-601 correction 62e69fab packet 4: the typed refusal code (the
#: reason prefix) for reserving a correction packet the selection deferred
#: for the correction share; registered in :mod:`hermes_orchestrator.
#: refusals`.
CORRECTION_SHARE_FULL = "correction_share_full"


def correction_share_full_reason(
    graph: WorkGraph, selection: scheduler.DispatchSelection, share_skip: str
) -> str:
    """The ``correction_share_full`` refusal: the share verdict, the ready
    work the slots went to, and the command that shows them."""

    nodes = {node.node_id: node for node in graph.nodes}
    waiting = [
        node_id
        for node_id in selection.selected
        if node_id in nodes and not scheduler.is_correction_node(nodes[node_id])
    ]
    return (
        f"{CORRECTION_SHARE_FULL}: {share_skip}; waiting to bind: "
        f"{', '.join(waiting) or 'none selected this pass'}; see "
        f"{scheduler.work_graph_command(graph.project_key)}"
    )


def close_dispatch_window_in(
    connection: sqlite3.Connection,
    *,
    cell_id: str,
    project_key: str,
    packet: SubagentPacket,
    metrics: DispatchMetrics | None,
    attribution: Callable[[str], tuple[str | None, str | None]] | None,
) -> None:
    """INFRA-253/INFRA-338 (+ Sol corrections, packet 3 and INFRA-349
    042423cd): shared by both :meth:`PacketAdmission._close_window_in`
    (an ordinary launch-time reservation) and the ``adopt_packet``
    hermes-command path -- a reservation IS the useful dispatch that
    closes the cell's open capacity window (if any), closed here on the
    reservation's own connection right after its CAS and
    ``subagent_packet.reserved`` event, so the window-close is part of
    the SAME transaction as the reservation: they commit together or
    roll back together.

    ``metrics=None`` (no dispatch-metrics collaborator wired) is a
    no-op -- callers that have no reason to track dispatch-window
    latency never need one. Only the OPTIONAL ``attribution`` lookup
    (purely cosmetic metadata on the closing receipt) may fail
    silently -- it defaults to ``(None, None)`` rather than aborting
    the close. A failure from the LOCAL write itself
    (:meth:`~hermes_orchestrator.dispatch_metrics.DispatchMetrics.
    close_window_in` or its durable event) is NOT suppressed: it is
    wrapped in :class:`_WindowCloseFailed` and left to propagate to the
    caller, rolling back the CAS and the ``subagent_packet.reserved``
    event along with it, so admission/adoption fails closed rather than
    leaving a reservation with its window still open.
    """

    if metrics is None:
        return
    software_revision: str | None = None
    cohort: str | None = None
    if attribution is not None:
        with suppress(Exception):
            software_revision, cohort = attribution(project_key)
    try:
        metrics.close_window_in(
            connection,
            cell_id=cell_id,
            closed_by="packet.reserved",
            closed_ref=packet.packet_id,
            software_revision=software_revision,
            package_hash=packet.package_hash,
            cohort=cohort,
            runtime="claude-code",
        )
    except Exception as error:
        raise _WindowCloseFailed(str(error)) from error


class PacketAdmission:
    """Gate one Agent-tool subagent launch against the packet ledger."""

    def __init__(
        self,
        database: Database,
        *,
        packets: SubagentPackets,
        tiers: dict[str, ModelTier],
        freeze_dir: Path,
        headroom: Callable[[], bool] = lambda: True,
        now: Callable[[], datetime] | None = None,
        metrics: DispatchMetrics | None = None,
        attribution: Callable[[str], tuple[str | None, str | None]] | None = None,
        decisions: OperatorDecisions | None = None,
        events: EventStore | None = None,
        coordinator_actions: LeadTerminalWakes | None = None,
        slot_limit: Callable[[str], int] | None = None,
    ) -> None:
        self._database = database
        self._packets = packets
        self._tiers = tiers
        self._freeze_dir = freeze_dir
        self._headroom = headroom
        self._now = now or (lambda: datetime.now(UTC))
        # INFRA-359 (correction d1dc74cc, P1): the ONE configured
        # per-project worker-slot resolver, threaded identically into
        # the graph proof (``reservation_guard_in``'s ``slot_limit``)
        # and the reservation CAS (``SubagentPackets.reserve``'s
        # ``limit``) -- ``None`` (every caller with no ``Settings`` to
        # resolve from) keeps both at the plain contract bound, exactly
        # as before this revision.
        self._slot_limit = slot_limit
        # INFRA-253: the dispatch-window ledger. A successful reservation
        # is the "useful dispatch" that closes the cell's open window; an
        # ownership, headroom, or ledger refusal is a conflict counted
        # against it. ``attribution`` maps a project key to
        # ``(software_revision, cohort)`` for the closing receipt. Both
        # are optional and never affect the decision itself.
        self._metrics = metrics
        self._attribution = attribution
        # INFRA-339 packet 1: optional coordinator-action collaborators
        # for an actionable admission refusal (see
        # ``_maybe_request_coordinator_action``). ``None`` (every
        # existing caller/test) keeps ``admit`` byte-identical: no
        # coordinator action is ever filed.
        self._decisions = decisions
        self._events = events
        self._coordinator_actions = coordinator_actions

    def admit(
        self,
        *,
        session_id: str,
        packet_id: str,
        model: str,
        effort: str,
        tool_use_id: str,
        prepare_brief: Callable[[sqlite3.Connection], Any] | None = None,
    ) -> AdmissionDecision:
        """Admit or refuse one launch. Never raises.

        ``prepare_brief`` (INFRA-304, Sol correction 6fd70b63) is an
        optional hook composed into the reservation's own ``after``
        callable, so whatever it prepares for the child about to be
        launched is prepared and journaled INSIDE the one transaction
        that moves the packet ``planned`` -> ``reserved``. It runs on
        that transaction's connection, after the dispatch-window close,
        and returns the prepared delivery (reported back on
        :attr:`AdmissionDecision.prepared_brief`) for the caller to emit
        once the transaction has committed.

        An exception it raises is the caller's own fail-closed refusal:
        it propagates out of ``reserve`` uncommitted, so the CAS, the
        ``tool_use_id`` binding, the reserved blobs, the
        ``subagent_packet.reserved`` event, the window close and
        anything the hook itself wrote all roll back together. The
        packet stays ``planned`` and a corrected retry -- with a NEW
        ``tool_use_id`` -- reserves it exactly once. The refusal names
        the failure on :attr:`AdmissionDecision.brief_error` and is
        deliberately NOT the "admission failed unexpectedly" catch-all,
        which would file a coordinator action for what is the caller's
        own, locally correctable problem.
        """

        try:
            decision = self._admit(
                session_id=session_id,
                packet_id=packet_id,
                model=model,
                effort=effort,
                tool_use_id=tool_use_id,
                prepare_brief=prepare_brief,
            )
        except Exception:  # admission must fail closed, never raise
            decision = _refuse("admission failed unexpectedly")
        if not decision.allowed:
            self._maybe_request_coordinator_action(
                decision, session_id=session_id, packet_id=packet_id
            )
        return decision

    def _admit(
        self,
        *,
        session_id: str,
        packet_id: str,
        model: str,
        effort: str,
        tool_use_id: str,
        prepare_brief: Callable[[sqlite3.Connection], Any] | None = None,
    ) -> AdmissionDecision:
        # 1. Authoritative session/cell.
        cell_row = self._database.execute(
            "SELECT cell_id, project_key FROM project_cells "
            "WHERE session_id = ? AND state = 'active'",
            (session_id,),
        ).fetchone()
        if cell_row is None:
            return _refuse("no active cell owns this session")
        cell_id = str(cell_row["cell_id"])
        project_key = str(cell_row["project_key"])

        # 2. Assignment freeze.
        marker = self._freeze_dir / f"{session_id}.frozen"
        if marker.exists():
            reason = marker.read_text(encoding="utf-8").strip() or "rotation_pending"
            return _refuse(reason)

        # 3. Packet exists and belongs to this session's cell.
        try:
            packet = self._packets.get(packet_id)
        except KeyError:
            return _refuse("unknown packet")
        if (
            packet.session_id != session_id
            or packet.cell_id != cell_id
            or packet.project_key != project_key
        ):
            return _refuse("packet does not belong to this session's cell")

        # 4. Requested model/effort must match the packet's bound tier.
        tier = self._tiers.get(packet.model_tier)
        if tier is None or model != tier.model:
            return _refuse(f"packet requires tier {packet.model_tier}")
        if effort not in _VALID_EFFORTS or effort not in (
            packet.effort,
            tier.default_effort,
        ):
            return _refuse(f"packet requires tier {packet.model_tier}")

        # 5. Execution identity: the packet's parent issue must still be
        # bound to an active work-graph execution identity before any
        # reservation is even considered (INFRA-274 acceptance item 7).
        # A terminal parent, or an issue with no ``admitted_issues`` row
        # at all, fails closed with a typed "scope_required" reason --
        # before ownership, headroom, or the reservation CAS run, and
        # without writing anything. Stale historical packets (e.g. an
        # older ``planned`` row for the same issue) never enter into
        # this: only the parent issue's own execution identity does.
        #
        # This is a cheap fail-fast only: it runs on its own read
        # before ``reserve`` opens its transaction, so a concurrent
        # parent completion could still interleave here. The
        # authoritative proof is ``_guard_execution_identity`` below,
        # re-run inside ``reserve``'s own ``BEGIN IMMEDIATE``/CAS so it
        # is atomic with the reservation itself.
        identity = issue_execution_active(
            self._database, project_key=project_key, issue_id=packet.issue_id
        )
        if not identity.active:
            return _refuse(f"scope_required: {identity.reason}")

        # 6. Resource headroom.
        if not self._headroom():
            return self._conflict(cell_id, "resource pressure refuses new subagents")

        # INFRA-359 (correction d1dc74cc, P1): resolve the packet's
        # PROJECT's configured worker-slot limit exactly ONCE here, and
        # thread the SAME integer into both the graph proof (below, via
        # ``_guard``) and the reservation CAS itself -- previously the
        # graph proof always built under the plain six-slot contract
        # bound while the CAS below passed no ``limit`` at all (also
        # resolving the plain bound), so a project configured for a
        # narrower cap (e.g. ``max_slices=1``) could still admit a
        # second concurrent launch: a max_slices=1 reproduction with
        # one live execution already admitted a second packet.
        resolved_slot_limit = slot_limit_for(self._slot_limit, project_key)

        # 7. The atomic reservation itself; also enforces dependency
        # completion and exactly-once admission. ``guard`` re-proves
        # everything above -- execution identity, wind-down/pause, and
        # (INFRA-338) the SAME work graph's own ``dispatch_eligible``
        # verdict for this packet's node -- on the reservation's own
        # connection, immediately before its CAS, so nothing can commit
        # a conflicting state (a parent completing, the system winding
        # down, a project pausing, another packet reserving the same
        # EXCLUSIVE worktree/shared resource -- never merely an
        # overlapping ``file:`` scope, which isolated worktrees make
        # safe) between this call and the
        # reservation's commit. ``after`` closes the cell's dispatch
        # window (if any) on that same connection, so a crash between
        # "reserved" and "window closed" can no longer happen.
        prepared: list[Any] = []

        def _after(connection: sqlite3.Connection) -> None:
            self._close_window_in(
                connection, cell_id=cell_id, project_key=project_key, packet=packet
            )
            if prepare_brief is None:
                return
            # INFRA-304 (Sol correction 6fd70b63): the contract delivery
            # for the child this reservation is launching, prepared on
            # the reservation's OWN connection, after the window close,
            # still inside the one ``BEGIN IMMEDIATE``. A failure here
            # must undo the reservation rather than strand it, so it is
            # re-raised (typed, to keep it apart from a window-close
            # failure) and left to propagate out of ``reserve``.
            try:
                prepared.append(prepare_brief(connection))
            except Exception as error:
                raise _BriefPrepareFailed(error) from error

        try:
            reserved = self._packets.reserve(
                packet_id,
                session_id=session_id,
                tool_use_id=tool_use_id,
                guard=lambda connection: self._guard(
                    connection,
                    project_key=project_key,
                    issue_id=packet.issue_id,
                    packet_id=packet.packet_id,
                    slot_limit=resolved_slot_limit,
                ),
                after=_after,
                limit=resolved_slot_limit,
            )
        except PacketRefused as error:
            return self._conflict(cell_id, str(error))
        except _BriefPrepareFailed as failure:
            # Nothing at all committed: ``reserve``'s transaction rolled
            # back the CAS, the tool_use_id binding, the reserved blobs,
            # the ``subagent_packet.reserved`` event, the window close
            # and the delivery journal together. No dispatch conflict is
            # counted either -- the cell's window is untouched, and this
            # is not an ownership/capacity refusal.
            return AdmissionDecision(
                allowed=False,
                reason=f"brief_contract_undelivered: {failure}",
                brief_error=failure.cause,
            )
        except _WindowCloseFailed as error:
            # Sol correction (INFRA-338 packet 3): the window-close
            # write/event is part of the reservation transaction now --
            # ``reserve``'s own ``BEGIN IMMEDIATE`` already rolled back
            # the CAS and the ``subagent_packet.reserved`` event along
            # with it (see ``_close_window_in`` below). Admission still
            # never raises: this is reported as an ordinary refusal,
            # distinct from a guard crash (which the outer ``admit``
            # catch-all below still reports as "admission failed
            # unexpectedly").
            return self._conflict(cell_id, f"reservation failed: {error}")

        return AdmissionDecision(
            allowed=True,
            reason="reserved",
            packet_id=reserved.packet_id,
            bound_node_id=identity.node_id,
            prepared_brief=prepared[0] if prepared else None,
        )

    def _guard(
        self,
        connection: sqlite3.Connection,
        *,
        project_key: str,
        issue_id: str,
        packet_id: str,
        slot_limit: int,
    ) -> str | None:
        """The ``reserve`` guard (INFRA-338): the ONE in-transaction
        admission predicate, re-run on the reservation's own connection
        immediately before its CAS so every fact it proves is atomic
        with the reservation itself.

        In order:

        1. (INFRA-339 packet 1) no coordinator action is pending that
           exactly names this packet as its ``work_ref``
           (:func:`~hermes_orchestrator.coordinator_actions.
           pending_coordinator_action_in`) -- an operator-actionable
           blocker this SAME packet already raised (see
           ``_maybe_request_coordinator_action`` below, which files
           with ``requesting_role="builder"`` and ``work_ref=
           packet_id``) stays refused, with zero reservation, until
           that EXACT decision resolves. Checked first, and on this
           same reservation connection/transaction, so a pending
           decision can never race a concurrent reservation attempt.
        2. the packet's parent issue still has an active work-graph
           execution identity (:func:`issue_execution_active`,
           INFRA-274 correction packet 4);
        3. the system is not wound down
           (:func:`~hermes_orchestrator.system_winddown.execution_allowed`)
           and the project is not paused (``project_pauses``) -- the
           same dispatch gates issue owners already prove before
           admitting new work (see e.g. the review-return admission
           path in ``cli.py``);
        4. :func:`~hermes_orchestrator.scheduler.graph_snapshot` --
           the SAME graph dispatch itself uses, composed here inside an
           open transaction via its own savepoint exactly like
           ``cells._graph_selected_issue`` already does -- reports the
           packet's own node (:func:`packet_node_id`)
           ``dispatch_eligible``. This one call replaces the old
           pre-transaction ``_overlap_conflict`` read: the graph's own
           packet-conflict rule (exclusive worktree/shared-resource
           ownership against every other claim-holding -- ``reserved``
           OR ``returned`` -- packet; ``file:`` edit scope may overlap
           freely across proven isolated worktrees), PLUS, INFRA-338, a
           claim conflict against a running roadmap/issue node of a
           different executor, PLUS, INFRA-371, that SAME conflict
           against a running roadmap/issue node of the packet's OWN
           parent issue -- a child may never share its parent's live
           checkout -- EXCEPT the parent's proven continuation
           (INFRA-313 slice C, ``continuation_lane_identity``: the
           reviewer-return rework packet on the parent's own free
           lane) -- together with dependency acceptance,
           child-slot capacity, and parent-issue terminal state IS the
           overlap rule now -- there is exactly one, proven atomically
           with the reservation, not a separate earlier read a
           concurrent writer could always interleave with.

        Returns a refusal reason string to refuse (the transaction
        rolls back with zero writes, exactly like every other ``reserve``
        refusal) or ``None`` to let the CAS proceed.

        INFRA-349 Sol correction 042423cd: the body of this predicate
        now lives in the module-level :func:`reservation_guard_in`, so
        the SAME implementation also backs the ``adopt_packet``
        hermes-command path -- this method is a thin delegate binding
        it to this instance's own clock, kept byte-identical to the
        pre-correction behaviour.
        """

        return reservation_guard_in(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            packet_id=packet_id,
            now=self._now(),
            slot_limit=slot_limit,
        )

    def _maybe_request_coordinator_action(
        self,
        decision: AdmissionDecision,
        *,
        session_id: str,
        packet_id: str,
    ) -> None:
        """INFRA-339 packet 1: file the shared coordinator-action
        lifecycle for an admission refusal that exceeds Builder
        authority.

        Section 3's packet-admission actionable set is narrow --
        ``"admission failed unexpectedly"`` (the outer catch-all above)
        and ``"graph_unavailable"`` only. Every other refusal here,
        including every ``PacketRefused`` ownership/capacity/conflict
        message (``"child slots exhausted"``, ``"worktree conflict"``, a
        stale ``task_active``/queued dependency, ...), is an ordinary
        wait that resolves itself and must never file a coordinator
        action. Runs strictly AFTER ``admit`` already has its
        decision, in its own transaction, and never raises: best-
        effort only, and does nothing at all if the packet's owning
        cell/session can no longer even be looked up -- the same
        double-fault this hook exists to report may have made that
        lookup itself impossible.
        """

        if (
            self._decisions is None
            or self._events is None
            or self._coordinator_actions is None
        ):
            return
        blocker_code = actionable_builder_blocker(decision.reason, None)
        if blocker_code is None:
            return
        try:
            packet = self._packets.get(packet_id)
            request_coordinator_action(
                self._database,
                decisions=self._decisions,
                inbox_wakes=self._coordinator_actions,
                events=self._events,
                request=CoordinatorActionRequest(
                    project_key=packet.project_key,
                    issue_id=packet.issue_id,
                    requesting_role="builder",
                    cell_id=packet.cell_id,
                    session_id=str(session_id),
                    blocker_code=blocker_code,
                    detail=decision.reason,
                    work_ref=packet_id,
                    suggested_next_action=(
                        f"retry packet {packet_id} admission once "
                        f"{blocker_code} is resolved"
                    ),
                ),
            )
        except Exception:
            return

    def _conflict(self, cell_id: str, reason: str) -> AdmissionDecision:
        if self._metrics is not None:
            # Metrics never change the decision.
            with suppress(Exception):
                self._metrics.record_conflict(cell_id, reason=reason)
        return _refuse(reason)

    def _close_window_in(
        self,
        connection: sqlite3.Connection,
        *,
        cell_id: str,
        project_key: str,
        packet: SubagentPacket,
    ) -> None:
        """INFRA-253/INFRA-338 (+ Sol correction, packet 3): a
        reservation IS the useful dispatch that closes the cell's open
        capacity window (if any) -- closed here, on ``reserve``'s own
        connection right after its CAS and ``subagent_packet.reserved``
        event, so the window-close is part of the SAME transaction as
        the reservation: they commit together or roll back together.

        Only the OPTIONAL attribution lookup (``self._attribution``,
        purely cosmetic metadata on the closing receipt) may fail
        silently -- it defaults to ``(None, None)`` rather than
        aborting the close. A failure from the LOCAL write itself
        (:meth:`~hermes_orchestrator.dispatch_metrics.DispatchMetrics.
        close_window_in` or its durable event) is NOT suppressed: it is
        wrapped in :class:`_WindowCloseFailed` and left to propagate out
        of this method, out of ``reserve``'s ``after`` callback, and out
        of ``reserve`` itself -- rolling back the CAS and the
        ``subagent_packet.reserved`` event along with it, so admission
        fails closed rather than leaving a reservation with its window
        still open. ``PacketAdmission.admit`` still never raises:
        ``_admit`` catches :class:`_WindowCloseFailed` and returns an
        ordinary refusal.

        INFRA-349 Sol correction 042423cd: the body of this close now
        lives in the module-level :func:`close_dispatch_window_in`, so
        the SAME implementation also backs the ``adopt_packet``
        hermes-command path -- this method is a thin delegate binding
        it to this instance's own ``metrics``/``attribution``
        collaborators, kept byte-identical to the pre-correction
        behaviour.
        """

        close_dispatch_window_in(
            connection,
            cell_id=cell_id,
            project_key=project_key,
            packet=packet,
            metrics=self._metrics,
            attribution=self._attribution,
        )
