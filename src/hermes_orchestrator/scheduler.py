"""Pure, deterministic scheduling plans."""

from __future__ import annotations

import math
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from hermes_orchestrator.db import Database
from hermes_orchestrator.execution_occupancy import (
    SlotLimitResolver,
    slot_limit_for,
)
from hermes_orchestrator.graph_lifecycle import (
    WORKTREE_IDENTITY_UNPROVABLE,
    WorktreeIdentityUnprovable,
    exclusive_claim_overlap,
)
from hermes_orchestrator.project_work_graph import (
    REWORK_PACKET_ID_PREFIX,
    WorkGraph,
    WorkNode,
    build_graph,
    exclusive_claims,
)
from hermes_orchestrator.queue import QueueService


class AdmissionSnapshot(Protocol):
    """The resource fields the scheduler needs."""

    pressure: Any
    can_admit: bool


@dataclass(frozen=True, slots=True)
class PlannedAction:
    """An explainable action that may remain observation-only.

    INFRA-219 L1: ``lane_role`` names which lane the action plans for.
    The scheduler only ever ranks ``admitted_issues`` -- which carry no
    lane of their own -- so every action it produces is for the
    development lane today; the field exists so the plan's own
    per-cycle uniqueness (see :meth:`Scheduler.plan`) is already keyed
    by (project, lane) ahead of a lane-aware harness plan landing in
    wave 2 (INFRA-219 L2), without changing any observable output while
    no harness lane is planned.
    """

    kind: str
    project_key: str | None
    issue_id: str | None
    reason: str
    execute: bool
    evidence: dict[str, Any]
    lane_role: str | None = "development"


def _utc_now() -> datetime:
    return datetime.now(UTC)


# INFRA-219 L1: the scheduler plans only against ``admitted_issues``, which
# carries no lane of its own -- every action this module produces is for the
# development lane until a lane-aware harness plan lands in wave 2
# (INFRA-219 L2). Kept local (not imported from ``cells.py``) to keep this
# module's dependency surface unchanged.
_DEVELOPMENT_LANE = "development"


class Scheduler:
    """Rank admitted work and produce one lead-start plan per project."""

    def __init__(
        self,
        queue: QueueService,
        mode: str,
        active_projects: Iterable[str] | Callable[[], Iterable[str]] = (),
        now: Callable[[], datetime] = _utc_now,
        ready_pairs: Iterable[str] | Callable[[], Iterable[str]] | None = None,
        paused_projects: Callable[[], Collection[str]] | None = None,
        system_hold: Callable[[], str | None] | None = None,
        database: Database | None = None,
        slot_limits: SlotLimitResolver | None = None,
    ) -> None:
        if mode not in {"observe", "active"}:
            raise ValueError(f"unsupported scheduler mode: {mode}")
        # INFRA-358 correction 362ca8b2 P2: the per-project resolver for
        # the ONE authoritative effective Builder slot limit. Planning
        # selects under exactly the cap the dispatch owner re-proves at
        # commit time; unwired it falls back through ``slot_limit_for``
        # to the contract bound.
        self._slot_limits = slot_limits
        self._queue = queue
        self._mode = mode
        self._active_projects = (
            active_projects
            if callable(active_projects)
            else lambda: frozenset(active_projects)
        )
        self._now = now
        # INFRA-187 wave 2: optional so every existing caller (none of
        # which know about project-team pairs yet) keeps today's
        # behavior exactly -- a live Fable cell alone is enough to
        # resume. Only once a caller supplies this does the scheduler
        # additionally require the project's pair to be ready before
        # resuming its cell.
        self._ready_pairs = (
            None
            if ready_pairs is None
            else (
                ready_pairs
                if callable(ready_pairs)
                else lambda: frozenset(ready_pairs)
            )
        )
        # INFRA-234: optional so every existing caller (none of which
        # know about operator project pauses) keeps today's behavior
        # exactly -- only once a caller supplies this does the
        # scheduler additionally exclude paused projects before
        # ranking/dispatch selection.
        self._paused_projects = paused_projects
        # INFRA-330: optional and callable rather than a plain bool so
        # the single planned ``admission_blocked`` action can name the
        # exact hold reason (``system_winddown.system_hold``) instead
        # of a generic "system is off" string -- ``None`` means
        # execution is allowed, matching ``system_winddown.system_hold``
        # itself. Every existing caller (none of which know about
        # system wind-down) keeps today's behavior exactly until it
        # supplies this.
        self._system_hold = system_hold
        # Reviewer finding 1: the production runtime plan MUST consult
        # durable roadmap prerequisites before turning a queued issue
        # into a start/resume action -- optional and ``None`` by
        # default so every existing caller (including every test that
        # never wires a live database) keeps today's queue-rank-only
        # behavior exactly; only the production wiring in
        # ``runtime.open_runtime`` supplies this, and once it does,
        # every FRESH candidate ``plan`` proposes is also
        # durable-graph-selected -- see the graph gate below.
        self._database = database

    def plan(self, snapshot: AdmissionSnapshot) -> list[PlannedAction]:
        """Describe the next safe project-cell starts without side effects."""

        # INFRA-330: a durable system wind-down/off holds ALL admission --
        # checked ahead of pressure/ready-pair/pause ranking so a held
        # system plans exactly one explaining action and nothing else.
        if self._system_hold is not None:
            hold_reason = self._system_hold()
            if hold_reason is not None:
                return [
                    PlannedAction(
                        kind="admission_blocked",
                        project_key=None,
                        issue_id=None,
                        reason=f"system execution is held: {hold_reason}",
                        execute=False,
                        evidence={"system": "held"},
                        lane_role=None,
                    )
                ]

        pressure = getattr(snapshot.pressure, "value", snapshot.pressure)
        max_priority = getattr(snapshot, "admission_max_priority", None)
        if max_priority is None and snapshot.can_admit:
            max_priority = 4
        if max_priority is None:
            return [
                PlannedAction(
                    kind="admission_blocked",
                    project_key=None,
                    issue_id=None,
                    reason="resource policy does not permit new work",
                    execute=False,
                    evidence={"pressure": str(pressure)},
                    lane_role=None,
                )
            ]

        actions: list[PlannedAction] = []
        # INFRA-219 L1: keyed by (project, lane) -- today always paired with
        # ``_DEVELOPMENT_LANE`` since issues carry no lane of their own -- so
        # a future lane-aware harness plan for the same project can never be
        # deduplicated away by this development-lane plan, or vice versa.
        planned_projects: set[tuple[str, str]] = set()
        active_projects = frozenset(self._active_projects())
        # INFRA-187 wave 2: None (the default) keeps every existing
        # caller's behavior byte-for-byte unchanged -- the pair-ready
        # gate below only ever activates once a caller supplies
        # ``ready_pairs``.
        ready_pairs = (
            None if self._ready_pairs is None else frozenset(self._ready_pairs())
        )
        paused_projects = (
            frozenset()
            if self._paused_projects is None
            else frozenset(self._paused_projects())
        )
        held: list[str] = []
        # Reviewer finding 1: computed at most once per project per
        # ``plan`` call (mirroring ``ready_pairs``/``paused_projects``
        # above being read once, not once per issue) -- every candidate
        # for a project shares the SAME durable graph snapshot, so a
        # gate that changes mid-``plan`` cannot be observed
        # inconsistently across two issues of the same project in one
        # cycle. ``None`` (``self._database`` unset) means this whole
        # gate is skipped, byte-identical to pre-graph-authority
        # behavior.
        graph_selections: dict[str, tuple[WorkGraph, DispatchSelection]] = {}
        graph_ineligible_reported: set[str] = set()
        for issue in self._queue.list_ranked(self._now()):
            if issue.project_key in paused_projects:
                # INFRA-234: an operator pause excludes every issue for
                # the project -- including one admitted after the
                # pause -- before ranking/dispatch selection, while
                # every other project's plan continues unaffected.
                continue
            plan_key = (issue.project_key, _DEVELOPMENT_LANE)
            if plan_key in planned_projects:
                continue
            active = issue.project_key in active_projects
            not_ready = ready_pairs is not None and issue.project_key not in ready_pairs
            if active and not_ready:
                # A live Fable cell alone does not make the project's
                # execution unit complete -- consult the ready pair
                # (Fable + proven Sol) rather than inferring
                # completeness from the cell alone, and hold every
                # issue for this project until the pair is ready.
                planned_projects.add(plan_key)
                actions.append(
                    PlannedAction(
                        kind="pair_not_ready",
                        project_key=issue.project_key,
                        issue_id=issue.issue_id,
                        reason=(
                            "project pair is not ready: Fable cell live "
                            "but Sol merge lead unproven or unbound"
                        ),
                        execute=False,
                        evidence={"project_key": issue.project_key},
                        lane_role=_DEVELOPMENT_LANE,
                    )
                )
                continue
            if issue.linear_priority > max_priority:
                held.append(issue.issue_id)
                continue
            if self._database is not None:
                if issue.project_key not in graph_selections:
                    try:
                        graph_selections[issue.project_key] = graph_snapshot(
                            self._database,
                            issue.project_key,
                            now=self._now(),
                            slot_limit=slot_limit_for(
                                self._slot_limits, issue.project_key
                            ),
                        )
                    except Exception as error:
                        # Reviewer finding 1: a graph FAILURE refuses
                        # automatic dispatch for this project outright
                        # -- it never falls back to queue rank. Marking
                        # ``plan_key`` planned stops every further
                        # candidate for this same project this cycle
                        # (the ``plan_key in planned_projects`` check at
                        # the top of the loop), while every other
                        # project's plan continues unaffected.
                        planned_projects.add(plan_key)
                        actions.append(
                            PlannedAction(
                                kind="admission_blocked",
                                project_key=issue.project_key,
                                issue_id=None,
                                reason=f"graph selection failed: {error}",
                                execute=False,
                                evidence={"project_key": issue.project_key},
                                lane_role=_DEVELOPMENT_LANE,
                            )
                        )
                        continue
                graph, selection = graph_selections[issue.project_key]
                if issue.issue_id not in selected_issue_ids(graph, selection):
                    # A different, graph-eligible issue for the SAME
                    # project may still be ranked below this one --
                    # unlike ``pair_not_ready`` above, ``plan_key`` is
                    # deliberately NOT marked planned here, so the loop
                    # keeps looking. Only the first ineligible issue
                    # for a project is ever reported (like ``held``
                    # below), so a project with many graph-blocked
                    # issues does not spam one action per issue.
                    if issue.project_key not in graph_ineligible_reported:
                        graph_ineligible_reported.add(issue.project_key)
                        actions.append(
                            PlannedAction(
                                kind="graph_ineligible",
                                project_key=issue.project_key,
                                issue_id=issue.issue_id,
                                reason=_issue_parked_reason(graph, issue.issue_id),
                                execute=False,
                                evidence={"project_key": issue.project_key},
                                lane_role=_DEVELOPMENT_LANE,
                            )
                        )
                    continue
            planned_projects.add(plan_key)
            actions.append(
                PlannedAction(
                    kind=(
                        "resume_project_cell" if active else "start_project_cell"
                    ),
                    project_key=issue.project_key,
                    issue_id=issue.issue_id,
                    reason=(
                        "highest-ranked ready work for the active project lead"
                        if active
                        else "highest-ranked ready work for an inactive project"
                    ),
                    execute=self._mode == "active",
                    evidence={
                        "pressure": str(pressure),
                        "priority": issue.linear_priority,
                        "dependency_ready": issue.dependency_ready,
                    },
                    lane_role=_DEVELOPMENT_LANE,
                )
            )
        if held:
            actions.append(
                PlannedAction(
                    kind="admission_limited",
                    project_key=None,
                    issue_id=None,
                    reason=(
                        f"{pressure}: only priority <= {max_priority} work is "
                        "admitted; active work continues"
                    ),
                    execute=False,
                    evidence={"pressure": str(pressure), "held_issues": held},
                    lane_role=None,
                )
            )
        return actions


# ---------------------------------------------------------------------------
# INFRA-253: project work graph dispatch selection.
#
# `Scheduler.plan` above ranks `admitted_issues` for the one lead-start
# decision per project; it carries no notion of a durable dependency
# graph, packet-level claims, or roadmap nodes. `select_dispatch` is a
# second, narrower kind of decision -- which already dependency-ready,
# authorized, conflict-free nodes (`graph.eligible`, from
# `project_work_graph.build_graph`) can usefully run *at once* -- and it
# is the ONLY place that decision is made: both a lead choosing its next
# packet and the dashboard's Graph panel call `graph_snapshot` (or
# `select_dispatch` directly over a graph they already hold) rather than
# re-deriving eligibility or re-ranking work themselves. There is still
# exactly one scheduler module; this is a pure function living beside
# `Scheduler`, not a competing one.
# ---------------------------------------------------------------------------

#: Dispatch order: work slices before issue lanes before roadmap items --
#: a packet is the most granular, most nearly-actionable unit of work,
#: an issue lane is the next coarsest, and a roadmap node (which is not
#: yet even an issue) is the least immediately actionable.
_KIND_RANK = {"packet": 0, "issue": 1, "roadmap": 2}

# INFRA-359 correction d1dc74cc (P6): the execution kinds that produce
# exactly one worker when selected -- a packet launch, a freshly
# dispatched issue, and a bound roadmap alias (its ``execution_node``
# already aliases to ``issue:<id>``, so it is counted here as "issue").
# An unbound roadmap node's ``execution_kind`` is "roadmap" and is never
# a member: it has no executor of its own and produces no worker.
_WORKER_PRODUCING_KINDS = frozenset({"packet", "issue"})


@dataclass(frozen=True, slots=True)
class DispatchSelection:
    """One project's chosen independent dispatch set, derived from an
    already-built :class:`~hermes_orchestrator.project_work_graph.WorkGraph`.

    ``selected`` and ``skipped`` partition ``graph.eligible`` --
    ``skipped`` names a concrete reason (a claim conflict with a node
    already selected this round, or an exhausted packet/issue slot).
    ``wait_reason`` is ``None`` exactly when ``selected`` is non-empty;
    otherwise it is a concrete explanation an operator or a caller can
    act on. ``as_of`` always equals the graph's own ``as_of`` -- the
    selection is a pure function of that one snapshot, never a second
    read of durable state.
    """

    selected: tuple[str, ...]
    skipped: dict[str, str]
    wait_reason: str | None
    as_of: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "selected": list(self.selected),
            "skipped": dict(self.skipped),
            "wait_reason": self.wait_reason,
            "as_of": self.as_of,
        }


#: INFRA-601: the skip-reason prefix for a correction packet held back by
#: the correction share (see :func:`select_dispatch`).
CORRECTION_SHARE_SKIP = "correction share full"


def is_correction_node(node: WorkNode) -> bool:
    """INFRA-601: whether ``node`` executes a correction (rework) packet --
    a ``packet:rework:<correction id>[:<group key>]`` execution."""

    kind, _, identity = (node.execution_node or node.node_id).partition(":")
    return kind == "packet" and identity.startswith(REWORK_PACKET_ID_PREFIX)


def _dispatch_sort_key(node: WorkNode) -> tuple[int, float, str]:
    # `None` (no derivable priority -- a roadmap node, or an issue/packet
    # whose parent issue row could not be found) sorts last within its
    # kind, never crashes a comparison against a real priority.
    priority = node.priority if node.priority is not None else math.inf
    kind = (node.execution_node or node.node_id).split(":", 1)[0]
    return (_KIND_RANK.get(kind, len(_KIND_RANK)), priority, node.node_id)


def select_dispatch(
    graph: WorkGraph, *, max_new: int | None = None
) -> DispatchSelection:
    """Choose the highest-priority useful independent work from
    ``graph.eligible``.

    ``graph.eligible`` already excludes any node that conflicts with
    something currently *running* (see ``build_graph``'s own conflict
    detection) -- what is still unresolved is that two eligible nodes
    can conflict with *each other* (the same file or worktree), which
    this greedy walk resolves: nodes are visited packets-then-issues-
    then-roadmap (bound roadmaps use their executor kind), most urgent
    priority first, node id last for a total order; a node is skipped the
    moment it shares a claim with one
    already picked this round, and every worker-producing pick (packet,
    issue, and bound roadmap alike -- a bound roadmap's ``execution_node``
    already aliases its issue, see below) is drawn from and decrements
    ONE shared worker-headroom budget until it is exhausted. Duplicate
    execution identities are selected once.
    """

    nodes_by_id = {node.node_id: node for node in graph.nodes}
    # INFRA-359 correction d1dc74cc (P6): packet, issue and bound-roadmap
    # picks all draw from the SAME worker headroom -- ``limit -
    # active_workers`` -- never from independent per-kind budgets. Each
    # of the three is a distinct way of producing exactly one worker
    # (a reserved packet launch, a freshly dispatched issue, or a bound
    # roadmap alias whose ``execution_node`` already resolves to that
    # issue's own node id, so it is counted under "issue" below), and
    # ``active_worker_count`` already counts every worker regardless of
    # which of these produced it. Budgeting per kind let a limit=2,
    # zero-worker graph with two disjoint packets and two disjoint
    # issues select all four -- double-spending the one worker budget
    # the atomic ``SubagentPackets.reserve``/dispatch re-proofs actually
    # enforce. This one shared counter is PACING, not a refusal: it
    # bounds how many fresh dispatches this one pass selects so a burst
    # of eligible work does not launch more workers than the project
    # currently has headroom to actually run; the SAME nodes stay
    # eligible and are picked up on the very next pass once a worker
    # frees a slot (``graph.eligible`` itself carries no capacity gate).
    worker_headroom = max(
        graph.execution_slot_limit - graph.active_worker_count,
        0,
    )

    ordered = sorted(
        (
            nodes_by_id[node_id]
            for node_id in graph.eligible
            if node_id in nodes_by_id
        ),
        key=_dispatch_sort_key,
    )

    # INFRA-601: a repair never takes the whole slot pool. While any
    # other worker-producing node is eligible, correction (``rework:``)
    # packets may take at most ceil(h/2) of this pass's h free slots, and
    # never more than ceil(limit/2) of the pool counting those already
    # running. Work-conserving: a slot the other work could not use after
    # all (a claim conflict, ...) goes back to a deferred correction.
    correction_budget: int | None = None
    if any(
        not is_correction_node(node)
        and (node.execution_node or node.node_id).split(":", 1)[0]
        in _WORKER_PRODUCING_KINDS
        for node in ordered
    ):
        running_corrections = sum(
            1
            for node_id in graph.running
            if node_id in nodes_by_id and is_correction_node(nodes_by_id[node_id])
        )
        correction_budget = max(
            0,
            min(
                math.ceil(worker_headroom / 2),
                math.ceil(graph.execution_slot_limit / 2) - running_corrections,
            ),
        )
    correction_share = correction_budget
    free_at_start = worker_headroom

    def correction_skip() -> str:
        # Formatted when the skip happens, so it reports the budget left
        # (always 0 there) and the slots still free at that point.
        return (
            f"{CORRECTION_SHARE_SKIP}: correction packets may take "
            f"{correction_share} of {free_at_start} free worker slots while "
            f"other ready work waits ({correction_budget} of that share "
            f"left, {worker_headroom} slots free)"
        )

    selected: list[str] = []
    skipped: dict[str, str] = {}
    claim_owner: dict[str, str] = {}
    execution_owner: dict[str, str] = {}
    deferred: list[WorkNode] = []

    def consider(node: WorkNode) -> None:
        nonlocal worker_headroom, correction_budget
        execution_node = node.execution_node or node.node_id
        execution_kind = execution_node.split(":", 1)[0]
        if execution_node in execution_owner:
            skipped[node.node_id] = (
                f"execution already selected by {execution_owner[execution_node]}"
            )
            return
        if max_new is not None and len(selected) >= max_new:
            skipped[node.node_id] = "no slot"
            return
        # A "packet" or "issue" execution kind is worker-producing --
        # the latter also covers a bound roadmap alias, whose
        # ``execution_node`` already resolves to its issue's node id
        # above. An unbound roadmap node (``execution_kind ==
        # "roadmap"``) has no executor and produces no worker, so it is
        # never gated on headroom.
        if execution_kind in _WORKER_PRODUCING_KINDS and worker_headroom <= 0:
            skipped[node.node_id] = "no slot"
            return
        correction = is_correction_node(node)
        if correction and correction_budget is not None and correction_budget <= 0:
            skipped[node.node_id] = correction_skip()
            deferred.append(node)
            return

        # INFRA-371 correction db630835: claims are the TYPED worktree
        # identities ``build_graph`` assembled from stored columns, and
        # are compared here by exact typed membership through the SAME
        # :func:`exclusive_claim_overlap` every other comparison site
        # uses -- no path normalization, no filesystem. A node whose
        # exclusive claims carry a ``wt:legacy:`` identity, or that
        # would have to be proven distinct from an already-selected
        # holder of one, is skipped with the typed
        # ``worktree_identity_unprovable`` reason rather than either
        # selected or silently treated as conflicting. There is
        # deliberately NO
        # same-issue-parent-child exemption here (INFRA-371 follow-up
        # correction removed the prior ``_same_issue_parent_child``
        # filter): ``graph.eligible`` only excludes a node that
        # conflicts with something currently RUNNING -- two DIFFERENT
        # nodes of the SAME issue that are each independently eligible
        # (neither running yet) can still both reach this walk sharing
        # one EXCLUSIVE claim (a physical worktree, or another shared
        # resource), and dispatching both in one pass would launch two
        # writers onto that ONE resource concurrently. ``file:`` scope
        # was already filtered out by :func:`exclusive_claims`/
        # :func:`canonicalize_claims` above, so a same-issue pair
        # sharing only file scope -- the intended, disjoint delegation
        # shape -- is never reported here and both are still selected.
        node_exclusive_claims = exclusive_claims(node.claims)
        try:
            conflicts = sorted(
                exclusive_claim_overlap(node_exclusive_claims, claim_owner.keys())
            )
        except WorktreeIdentityUnprovable:
            skipped[node.node_id] = WORKTREE_IDENTITY_UNPROVABLE
            return
        if conflicts:
            owner = claim_owner[conflicts[0]]
            skipped[node.node_id] = f"claim conflict with selected {owner}"
            return

        skipped.pop(node.node_id, None)
        selected.append(node.node_id)
        execution_owner[execution_node] = node.node_id
        for claim in node_exclusive_claims:
            claim_owner[claim] = node.node_id
        if execution_kind in _WORKER_PRODUCING_KINDS:
            worker_headroom -= 1
        if correction and correction_budget is not None:
            correction_budget -= 1

    for node in ordered:
        consider(node)
    if deferred and worker_headroom > 0:
        # Every other eligible node has had its turn; the slots it left
        # free go to the deferred corrections, in the same order.
        correction_budget = None
        for node in deferred:
            consider(node)

    return DispatchSelection(
        selected=tuple(selected),
        skipped=skipped,
        wait_reason=_dispatch_wait_reason(graph, nodes_by_id, selected, skipped),
        as_of=graph.as_of,
    )


def _dispatch_wait_reason(
    graph: WorkGraph,
    nodes_by_id: dict[str, WorkNode],
    selected: list[str],
    skipped: dict[str, str],
) -> str | None:
    if selected:
        return None

    # INFRA-410: a durable operator pause is the whole answer, and it
    # is a DIFFERENT answer from "nothing is ready" or "everything is
    # blocked" -- an operator reading this must not have to guess
    # which. ``build_graph`` already emptied ``eligible`` under the
    # pause, so without this branch the generic "dependency-ready work
    # is not dispatchable" / "no dependency-ready work" text would be
    # the only thing the dashboard, the console's
    # ``graph_wait_reason`` and ``work-graph show`` printed for a
    # deliberately wound-down project. The wording is
    # ``ProjectPause.describe``'s, shared with the parked reasons and
    # the dashboard's idle note.
    if graph.pause is not None:
        return graph.pause.describe()

    if not graph.eligible:
        if graph.ready:
            # `graph.ready` also includes currently running nodes (which
            # carry no `parked_reason`) -- only the dependency-ready but
            # not-yet-dispatchable ones contribute a concrete reason.
            reasons = sorted(
                {
                    nodes_by_id[node_id].parked_reason
                    for node_id in graph.ready
                    if node_id in nodes_by_id and nodes_by_id[node_id].parked_reason
                }
            )
            if reasons:
                reason = "dependency-ready work is not dispatchable: " + "; ".join(
                    reasons
                )
            else:
                reason = (
                    "dependency-ready work is currently running; nothing "
                    "else is ready to dispatch"
                )
        else:
            reason = (
                "no dependency-ready work; waiting for completion, review "
                "return, dependency release or new admission"
            )
    else:
        reasons = sorted(set(skipped.values())) or [
            "eligible work has no recorded reason"
        ]
        reason = "eligible work exists but could not be dispatched: " + "; ".join(
            reasons
        )

    if graph.cycles:
        reason += f"; {len(graph.cycles)} cycle(s) present"
    if graph.unresolved:
        reason += f"; {len(graph.unresolved)} unresolved prerequisite(s)"
    return reason


def graph_snapshot(
    database: Database,
    project_key: str,
    *,
    now: datetime,
    activating_issue: str | None = None,
    slot_limit: int,
) -> tuple[WorkGraph, DispatchSelection]:
    """Build ``project_key``'s work graph once and select dispatch from
    it in the same call -- the single entry point the project panel and
    any dispatch caller both use, so the visible view and the
    scheduling decision are always the same durable snapshot, including
    after a restart (``build_graph`` is a pure read over durable rows).
    """

    # A savepoint gives standalone reads a stable snapshot and composes safely
    # inside the dispatch owner's existing transaction.
    database.execute("SAVEPOINT work_graph_snapshot")
    try:
        graph = build_graph(
            database,
            project_key,
            now=now,
            activating_issue=activating_issue,
            slot_limit=slot_limit,
        )
        return graph, select_dispatch(graph)
    finally:
        database.execute("RELEASE work_graph_snapshot")


def selected_issue_ids(graph: WorkGraph, selection: DispatchSelection) -> set[str]:
    """Typed execution projection shared by the real idle dispatcher."""
    nodes = {node.node_id: node for node in graph.nodes}
    targets = [
        nodes[node_id].execution_node or node_id for node_id in selection.selected
    ]
    return {target[6:] for target in targets if target.startswith("issue:")}


#: INFRA-601: the stable name and code of the "workers below target"
#: dispatch block (the ``name``/``detail``/``clear``/``code`` shape of
#: INFRA-595's ``explain.DispatchBlock``).
WORKERS_BELOW_TARGET = "workers_below_target"


def work_graph_command(project_key: str) -> str:
    """The command that shows the snapshot and selection a slot verdict
    was read from."""

    return f"hermes-orchestrator work-graph show --project {project_key}"


def _worker_node(graph_nodes: dict[str, WorkNode], node_id: str) -> WorkNode | None:
    node = graph_nodes.get(node_id)
    if node is None:
        return None
    kind = (node.execution_node or node.node_id).split(":", 1)[0]
    return node if kind in _WORKER_PRODUCING_KINDS else None


def _named(node: WorkNode) -> str:
    execution = node.execution_node or node.node_id
    if execution.startswith("packet:") and node.issue_id:
        return f"{execution} (issue {node.issue_id})"
    return execution


def slot_holders(graph: WorkGraph, selection: DispatchSelection) -> str:
    """INFRA-601: one line naming what holds the worker slots, for a "no
    worker slot" verdict: the worker-producing nodes this pass's selection
    gave the free slots to, and the active workers' issues. Always names
    the counts it was read from, never "headroom h" alone."""

    nodes = {node.node_id: node for node in graph.nodes}
    limit = graph.execution_slot_limit
    active = graph.active_worker_count
    free = max(limit - active, 0)
    taken = [
        _named(node)
        for node_id in selection.selected
        if (node := _worker_node(nodes, node_id)) is not None
    ]
    busy = ", ".join(graph.occupied_execution_slots) or "unattributed"
    if free:
        # A free slot with nothing selected for it only happens when every
        # eligible worker node was skipped (worktree identity unprovable),
        # so the one line still says what the slots went to: none.
        if not taken:
            return (
                f"the {free} free of {limit} worker slots ({active} active): "
                "none selected: every eligible node was skipped"
            )
        return (
            f"the {free} free of {limit} worker slots ({active} active) are "
            f"selected this pass for {', '.join(taken)}"
        )
    return f"all {limit} worker slots are in use by active workers (issues {busy})"


@dataclass(frozen=True, slots=True)
class WorkerShortfall:
    """INFRA-601: active workers are below the slot target while bindable
    ready work is eligible -- the throughput gap ``status`` and the board
    name. ``name``/``detail``/``clear``/``code`` are INFRA-595's
    ``DispatchBlock`` fields; the rest is the evidence."""

    project_key: str
    active: int
    target: int
    #: Worker-producing nodes this pass's selection gives the free slots.
    selected: tuple[str, ...]
    #: ``(node id, reason)`` of every eligible worker-producing node this
    #: pass did NOT select.
    waiting: tuple[tuple[str, str], ...]
    detail: str
    clear: str
    name: str = WORKERS_BELOW_TARGET
    code: str = WORKERS_BELOW_TARGET

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "code": self.code,
            "project_key": self.project_key,
            "active": self.active,
            "target": self.target,
            "selected": list(self.selected),
            "waiting": [
                {"node_id": node_id, "reason": reason}
                for node_id, reason in self.waiting
            ],
            "detail": self.detail,
            "clear": self.clear,
        }


def worker_shortfall(
    graph: WorkGraph, selection: DispatchSelection
) -> WorkerShortfall | None:
    """INFRA-601: the "workers below target" block, or ``None`` when the
    active workers meet the target or no worker-producing work is
    eligible (a paused project has none). Pure over one snapshot."""

    target = graph.execution_slot_limit
    active = graph.active_worker_count
    if active >= target:
        return None
    nodes = {node.node_id: node for node in graph.nodes}
    eligible = [
        node
        for node_id in graph.eligible
        if (node := _worker_node(nodes, node_id)) is not None
    ]
    if not eligible:
        return None
    chosen = set(selection.selected)
    selected = tuple(
        _named(node) for node in eligible if node.node_id in chosen
    )
    waiting = tuple(
        (node.node_id, selection.skipped.get(node.node_id, "not selected"))
        for node in eligible
        if node.node_id not in chosen
    )
    detail = f"workers below target: {active} of {target} active; " + slot_holders(
        graph, selection
    )
    if waiting:
        detail += "; waiting: " + ", ".join(
            f"{node_id} ({reason})" for node_id, reason in waiting
        )
    return WorkerShortfall(
        project_key=graph.project_key,
        active=active,
        target=target,
        selected=selected,
        waiting=waiting,
        detail=detail,
        clear=work_graph_command(graph.project_key),
    )


def project_worker_shortfall(
    reader: Any,
    project_key: str,
    *,
    now: datetime,
    slot_limit: int,
) -> WorkerShortfall | None:
    """INFRA-601: :func:`worker_shortfall` over one fresh
    :func:`graph_snapshot` -- the read ``status`` composes per project."""

    graph, selection = graph_snapshot(
        reader, project_key, now=now, slot_limit=slot_limit
    )
    return worker_shortfall(graph, selection)


def _issue_parked_reason(graph: WorkGraph, issue_id: str) -> str:
    """Why ``issue_id`` is not currently graph-selected, for a visible
    ``graph_ineligible`` action -- the node's own ``parked_reason`` when
    the graph recorded one (an unresolved prerequisite, a missing
    execution binding, a saturated lane, ...), whether that reason
    lives on the issue's own node or on a roadmap node whose
    ``execution_node`` aliases it.
    """

    target = f"issue:{issue_id}"
    # A bound roadmap alias is the node the graph dispatches: its reason
    # wins over the issue node's own "execution represented by <alias>".
    aliases = [
        node
        for node in graph.nodes
        if node.execution_node == target and node.node_id != target
    ]
    for node in (*aliases, *graph.nodes):
        if (node.execution_node or node.node_id) == target and node.parked_reason:
            return node.parked_reason
    return "issue is not in the current graph dispatch selection"
