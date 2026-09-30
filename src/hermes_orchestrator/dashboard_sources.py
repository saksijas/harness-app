"""Deterministic dashboard providers over durable state and static config.

Every fact on the supervisor dashboard comes from durable SQLite rows or
the static profile registry; the one external read (codex rate limits)
is an injected callable whose unavailability becomes an explicit
recorded fact instead of an exception. Nothing here calls a model.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator import command_names
from hermes_orchestrator.channel_hub import (
    CHANNEL_CLOSED,
    CHANNEL_NEVER_REGISTERED,
    ChannelRegistrationStatus,
    channel_registration_status,
)
from hermes_orchestrator.codex_rpc import CodexRateLimits
from hermes_orchestrator.config import Settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.execution_occupancy import (
    SlotLimitResolver,
    configured_slot_limit,
    slot_limit_for,
)
from hermes_orchestrator.instance_profiles import RevisionCheck, resolve_desired
from hermes_orchestrator.model_tiers import load_model_tiers
from hermes_orchestrator.profiles import ProfileRegistry
from hermes_orchestrator.project_driver import TERMINAL_ISSUE_STATES, batch_status
from hermes_orchestrator.project_work_graph import WorkGraph, issue_dependency_readiness
from hermes_orchestrator.role_bindings import RoleBindingsConfig
from hermes_orchestrator.role_reconcile import RoleDrift, reconcile_roles
from hermes_orchestrator.role_topology import (
    DesiredTopology,
    load_topology,
    topology_from_legacy_defaults,
)
from hermes_orchestrator.scheduler import DispatchSelection, graph_snapshot
from hermes_orchestrator.work_graph_cli import (
    mmdflux_binary_from_env,
    renderable_graph,
)
from hermes_orchestrator.work_graph_render import (
    MmdfluxError,
    MmdfluxRenderer,
    NodeInspection,
    RenderedWorkGraph,
    emit_mermaid,
    inspect_node,
    render_work_graph,
)

# INFRA-258 (slice 2): the dashboard's Graph inspector focuses on the
# node named by this override when it names a node present in the
# graph being built -- see ``_resolve_selected_node``. INFRA-394 stage
# 3: read as ``HARNESS_GRAPH_SELECTED_NODE`` first, then the
# ``HERMES_GRAPH_SELECTED_NODE`` spelling.
_GRAPH_SELECTED_NODE_ENV = "GRAPH_SELECTED_NODE"

# The project_cells states that mean "this row is the project's current
# lead" (mirrors the one_active_cell_per_project unique index in
# migrations/0001_initial.sql).
_ACTIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")

# INFRA-209 (requirements reread; narrow-width follow-up point 4):
# admitted_issues.state maps onto the operator-facing Work states
# Queued/Working/Review/Paused/Blocked/Done. Paused is a deliberate
# hold (dimmed, never Attention-worthy) and is distinct from Blocked
# (failed/blocked/stalled — an actual problem). Any raw state outside
# these buckets is shown title-cased rather than hidden, so an
# unexpected state is still visible instead of silently dropped.
_QUEUED_STATES = ("queued", "admitted")
_PAUSED_STATES = ("paused",)
_BLOCKED_STATES = ("blocked", "failed", "stalled")

_OPERATOR_STATE_RANK = {
    "Working": 0,
    "Review": 1,
    "Queued": 2,
    "Paused": 3,
    "Blocked": 4,
    "Done": 5,
}

# A stream.result record's usage is the cumulative run total (all
# invocations plus children — see the INFRA-188 note in cells.py), so
# adding it to the per-invocation records it summarizes would double
# count the whole run.
_CUMULATIVE_EVENT_TYPES = frozenset({"stream.result"})

# INFRA-209 (requirements reread): the whitelist of event types the
# Work section's per-project "last:" line is built from — a bounded,
# named set of meaningful transitions, never a raw event dump.
_TRANSITION_EVENT_TYPES = frozenset(
    {
        "issue.transitioned",
        "issue.started",
        "assignment.published",
        "lead_correction.queued",
        "review.recorded",
        "review.corrections",
        "project_cell.rotated",
        "cmux_binding.bound",
    }
)

# These published control operations are Attention-worthy while unresolved.
_CONTROL_OPERATION_ATTENTION_KINDS = frozenset(
    {
        "channel.approval_required",
        "channel.rebind_refused",
        "channel.adopt_refused",
        "lead.launch_failed",
        "signal.failed",
        "channel.blocked",
        # INFRA-198: a mid-run dead lead was retired and its cell
        # released; the operator has to seat the replacement.
        "lead.dead_worker_retired",
        # INFRA-254: an invalid version-2 config/roles.yaml -- the
        # daemon is running on legacy role defaults until config/
        # roles.yaml is fixed and this receipt is superseded/settled.
        "config.topology_invalid",
    }
)

CodexRateLimitReader = Callable[[], Awaitable[CodexRateLimits]]


@dataclass(frozen=True, slots=True)
class ProfileUsage:
    """Token totals for one profile: lead (fable) versus everything.

    Kept for the `--detail` view only — the default Capacity section
    never shows raw cumulative token counts (operator correction).
    """

    profile_alias: str
    fable_tokens: int
    overall_tokens: int


@dataclass(frozen=True, slots=True)
class ProfileLeaseFact:
    """One durable profile_leases row, verbatim."""

    profile_alias: str
    project_key: str
    state: str
    acquired_at: str
    cooldown_until: str | None


@dataclass(frozen=True, slots=True)
class CodexFact:
    """The codex rate-limit surface, or its recorded unavailability."""

    available: bool
    primary_used_percent: int | None = None
    secondary_used_percent: int | None = None
    reached: bool = False
    unavailable_since: str | None = None


@dataclass(frozen=True, slots=True)
class TaskFact:
    """One in-flight (or, if it is the project's only issue, done)
    admitted_issues row, joined to its lead, children, and Sol state.

    Session ids are never carried here — the Work section names issues
    and profiles, never raw session identity.
    """

    issue_id: str
    project_key: str
    priority: int
    operator_state: str
    lead_profile: str | None
    children_completed: int
    children_total: int
    pr_number: int | None
    review_state: str | None
    settlement_state: str | None
    updated_at: str


@dataclass(frozen=True, slots=True)
class UsageWindows:
    """The locally cached Claude usage percentages for one profile.

    Sourced from ``<config_dir>/.claude.json``'s ``cachedUsageUtilization``
    — read-only, never refreshed or authenticated by the dashboard. Every
    field is None when the cache is absent, unreadable, or malformed.
    """

    fetched_at: str | None
    five_hour_used: int | None
    five_hour_resets_at: str | None
    seven_day_used: int | None
    seven_day_resets_at: str | None
    fable_used: int | None
    fable_resets_at: str | None
    fable_severity: str | None
    fable_active: bool | None


_EMPTY_WINDOWS = UsageWindows(
    fetched_at=None,
    five_hour_used=None,
    five_hour_resets_at=None,
    seven_day_used=None,
    seven_day_resets_at=None,
    fable_used=None,
    fable_resets_at=None,
    fable_severity=None,
    fable_active=None,
)


@dataclass(frozen=True, slots=True)
class CapacityFact:
    """The latest fable capacity observation for one profile, or none.

    ``windows`` carries the separate locally cached live percentages
    (see `UsageWindows`) alongside the durable observation fields —
    the two sources are merged for display in dashboard_render.py, not
    here, so each stays independently testable.
    """

    profile_alias: str
    state: str | None
    source: str | None
    observed_at: str | None
    resets_at: str | None
    detail: str | None = None
    limit_kind: str | None = None
    windows: UsageWindows = _EMPTY_WINDOWS


@dataclass(frozen=True, slots=True)
class ResourceFact:
    """The latest bounded resource_samples row."""

    sampled_at: str
    pressure: str
    available_memory_bytes: int
    total_memory_bytes: int
    swap_used_bytes: int
    load_one: float
    logical_cpus: int
    managed_rss_bytes: int
    min_disk_free_bytes: int | None


@dataclass(frozen=True, slots=True)
class IdleFact:
    """One live-lead project with nothing in development right now
    (INFRA-199): either its queue truly holds no ready work, or the
    concrete hold on its top-ranked lane.
    """

    project_key: str
    hold: str


@dataclass(frozen=True, slots=True)
class WorkerFact:
    """Active worker_leases, total and broken down by kind."""

    active_total: int
    active_by_kind: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True)
class TransitionFact:
    """The most recent whitelisted transition for one project."""

    project_key: str
    occurred_at: str
    phrase: str


@dataclass(frozen=True, slots=True)
class ControlAttentionFact:
    """The newest still-published, Attention-worthy control operation."""

    kind: str
    project_key: str
    created_at: str


@dataclass(frozen=True, slots=True)
class DecisionInboxFact:
    """The global operator-decision inbox (INFRA-224): count and top item.

    ``pending`` counts every pending row across all projects; the
    ``next_*`` fields describe the single highest-priority one (urgency
    ascending, then oldest first, then rowid -- the same order
    ``OperatorDecisions.inbox`` uses), or are all ``None`` when nothing
    is pending. Read straight off ``operator_decisions`` by
    :class:`DecisionsProvider` rather than through
    :class:`~hermes_orchestrator.operator_decisions.OperatorDecisions`,
    so this works unmodified against the dashboard's mode=ro
    connection (opened without migrations).
    """

    pending: int
    next_decision_id: str | None
    next_project_key: str | None
    next_issue_id: str | None
    next_urgency: int | None
    next_question: str | None
    next_recorded_at: str | None


@dataclass(frozen=True, slots=True)
class ClaimFact:
    """One durable INFRA-222 work claim, as exposed to the dashboard.

    Deliberately carries only ownership shape -- which issue, which
    role, which child lane, and when the claim opened -- never
    ``work_claims.state`` or anything from ``lead_assignments``. The
    dashboard shows workflow state, not packet-delivery state.
    """

    issue_id: str
    role: str
    child_lane: str
    opened_at: str


@dataclass(frozen=True, slots=True)
class LaneCellFact:
    """One lead cell's lane row (INFRA-219 L2, corrected under R4).

    Sol correction 110ed759: the prior shape resolved a single
    "current issue" per PROJECT (``admitted_issues`` carries no lane
    dimension) and reported it on every lane row for that project --
    the harness lane claimed a product issue it never held, and a
    development lane running MULTIPLE concurrent issues (bounded by
    ``cells.MAX_DEVELOPMENT_ISSUE_LANES``) only ever showed one.

    ``issue_ids``/``blocked_issue_ids`` were originally resolved through
    ``lead_assignments`` alone; INFRA-222 moves the primary source to
    ``work_claims`` -- durable cell OWNERSHIP that survives any number
    of superseded/re-published assignment packets -- joined to this
    cell's ``cell_id`` and to non-terminal ``admitted_issues``. A cell
    with no active claims (a pre-backfill database, most likely) falls
    back to the original live (non-superseded) ``lead_assignments``
    join so nothing regresses before a backfill has run. Either way, a
    harness row with no assignment/claim of its own resolves to no
    issues at all -- never the project's development issue(s).

    ``claims`` carries the resolved work claims themselves (issue,
    role, child lane, opened_at) for cells populated from
    ``work_claims`` -- empty when the cell fell back to
    ``lead_assignments``. ``binding_profile``/``binding_generation``
    are this cell's active ``worker_bindings`` row: the durable worker
    identity, independent of ``project_cells``' own mutable
    ``profile_alias``/``session_id`` columns. None of these fields
    ever carry ``work_claims.state`` or any ``lead_assignments``
    field -- packet-delivery vocabulary never leaks into a workflow
    fact.

    ``subagents_total``/``subagents_completed`` come from
    ``lead_children`` keyed by this lane's own ``session_id`` -- each
    lane has its own session, so this is naturally lane-scoped with no
    cross-lane risk.

    Head/event and resource pressure are deliberately NOT carried
    here: their durable sources (``TransitionProvider``,
    ``ResourceProvider``) are project-wide and host-wide respectively
    -- neither has a lane dimension to resolve, so
    ``dashboard_render`` reads them straight off the snapshot
    (matched by ``project_key``, or global) rather than inventing a
    lane-exclusive fact that the durable state does not actually
    contain.
    """

    project_key: str
    lane_role: str
    cell_id: str
    session_id: str
    state: str
    issue_ids: tuple[str, ...]
    blocked_issue_ids: tuple[str, ...]
    subagents_total: int
    subagents_completed: int
    claims: tuple[ClaimFact, ...] = ()
    binding_generation: int | None = None
    binding_profile: str | None = None


@dataclass(frozen=True, slots=True)
class BatchFact:
    """The durable batch-completion contract (INFRA-215), one per project.

    Every field except ``objective`` and ``roles`` is a plain
    reshaping of :func:`hermes_orchestrator.project_driver.batch_status`
    -- this fact performs no aggregation of its own beyond formatting
    ``pending`` and counting ``admitted``/``terminal``.  ``objective``
    is the one field ``batch_status`` does not derive: see
    :class:`BatchProvider`.

    ``roles`` (INFRA-215 neutral-bindings plan Task 2, reporting half)
    is this project's resolved implementer/merger role bindings --
    ``{"implementer": {"runtime", "model", "role_package",
    "max_slices"}, "merger": {"runtime", "model", "role_package"}}``
    -- or ``None`` when :class:`BatchProvider` was constructed with no
    :class:`~hermes_orchestrator.role_bindings.RoleBindingsConfig`.
    """

    project_key: str
    objective: str
    admitted_total: int
    terminal_total: int
    active: tuple[tuple[str, str], ...]
    runnable: tuple[str, ...]
    pending: str
    next_action: str
    blocker: str | None
    complete: bool
    roles: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class WorkGraphFact:
    """One project's durable work graph (INFRA-253), as exposed to the
    dashboard's Graph panel.

    Built from :func:`hermes_orchestrator.scheduler.graph_snapshot` --
    the exact same call a dispatch caller uses -- so the panel and the
    scheduling decision are always reading the same durable snapshot,
    including after a restart. ``running``/``eligible``/``blocked`` are
    already-formatted row tuples (never the full
    :class:`~hermes_orchestrator.project_work_graph.WorkNode` objects)
    so ``dashboard_render`` never needs to import the work-graph module
    itself:

    * ``running``: ``(node_id, title, owner_role, owner_session,
      issue_id)`` -- links a running node to its visible role session
      and issue.
    * ``eligible``: ``(node_id, title, issue_id)`` -- dispatch-ready
      right now; ``selected`` (from ``select_dispatch``) names which of
      these were actually chosen this round.
    * ``blocked``: ``(node_id, title, reason)``.

    ``current`` is ``True`` exactly when this fact was built in the
    same tick it is reported on (always true for the live collector;
    a caller replaying an older fact would set it ``False``).

    ``edges`` is ``(from_node, to_node, prerequisite_released)`` --
    every prerequisite edge whose successor (``to_node``) resolves to a
    known node that is not yet ``"done"``/``"cancelled"`` (independent
    of whether that successor happens to be running, eligible, or in
    the ``blocked`` bucket above -- a node merely waiting on an unmet
    dependency is none of those three, but still needs its dependency
    row). ``prerequisite_released`` is ``True`` exactly when
    ``from_node`` resolves to a node whose ``WorkNode.state`` is
    ``"done"`` -- ``False`` for a prerequisite that is still
    outstanding *or* does not resolve to any node at all (an unresolved
    prerequisite fails closed, never reads as released). The
    prerequisite itself need not be one of the nodes surfaced above --
    a released (done) prerequisite never is, since a done node is never
    running/eligible/blocked -- which is exactly the case the panel
    needs to show a dependency going from "waiting" to "released".
    ``edges`` is deliberately NOT this graph's total edge count -- see
    ``edge_total`` below -- its filtered, non-terminal-successor shape
    is what the detailed dependency rows need, and redefining it to
    include terminal-successor edges would break those rows.

    ``node_total``/``edge_total`` (INFRA-266 correction) are the TRUE
    counts from the same ``WorkGraph`` snapshot this fact was built
    from -- ``len(graph.nodes)``/``len(graph.edges)`` taken *before*
    the filtering above ever runs. The reserved Graph summary reports
    these, never ``len(fact.edges)`` or anything derived from
    ``rendered.id_map`` -- both of those name a filtered/renderable
    subset, not the graph's real size.

    ``wait_reason`` (from ``select_dispatch``) is ``None`` exactly when
    ``selected`` is non-empty.

    ``rendered`` (INFRA-258 slice 2) is the same-tick
    :class:`~hermes_orchestrator.work_graph_render.RenderedWorkGraph`
    for this graph -- ``None`` only for a fact built by an older caller
    that never passed a renderer (never for the live collector, which
    always builds one). ``dashboard_render`` falls back to the
    pre-INFRA-258 text listing whenever ``rendered`` is ``None`` or its
    ``unavailable_reason`` is set, so a caller without ``mmdflux``
    installed sees no regression.

    ``inspector`` is the
    :class:`~hermes_orchestrator.work_graph_render.NodeInspection` for
    this tick's selected node (see ``_resolve_selected_node``) --
    ``None`` when there is no node to select (an empty graph, or
    nothing dispatch-selected and no valid override).
    """

    project_key: str
    as_of: str
    current: bool
    running: tuple[tuple[str, str, str | None, str | None, str | None], ...]
    eligible: tuple[tuple[str, str, str | None], ...]
    blocked: tuple[tuple[str, str, str], ...]
    ready_count: int
    running_count: int
    eligible_count: int
    blocked_count: int
    cycles_count: int
    unresolved_count: int
    unknown_count: int
    selected: tuple[str, ...]
    wait_reason: str | None
    edges: tuple[tuple[str, str, bool], ...] = ()
    rendered: RenderedWorkGraph | None = None
    inspector: NodeInspection | None = None
    node_total: int = 0
    edge_total: int = 0


def _resolve_selected_node(
    graph: WorkGraph, selection: DispatchSelection
) -> str | None:
    """The node this tick's Graph inspector focuses on (INFRA-258 slice
    2), in precedence order:

    1. ``HARNESS_GRAPH_SELECTED_NODE`` (or its ``HERMES_`` spelling),
       when it names a node that is
       actually present in ``graph`` -- a stale or foreign id (a typo,
       or a node id from a different project) is never surfaced as if
       it resolved, it just falls through to the next source rather
       than raising.
    2. the first node ``select_dispatch`` actually chose this round
       (``selection.selected`` -- already deterministic, see
       ``scheduler.select_dispatch``).
    3. ``None`` -- nothing to inspect this tick.

    There is no other durable "selected work-graph node" concept
    anywhere in the dashboard or CLI yet: ``cmux-focus`` focuses a cmux
    *workspace* pane, an entirely different kind of selection, so this
    is the minimal read-only selection source the spec calls for --
    never a new piece of orchestration state, and never written back
    anywhere.
    """

    override = (command_names.env(_GRAPH_SELECTED_NODE_ENV, default="") or "").strip()
    if override and any(node.node_id == override for node in graph.nodes):
        return override
    if selection.selected:
        return selection.selected[0]
    return None


def _work_graph_fact_from_graph(
    graph: WorkGraph,
    selection: DispatchSelection,
    *,
    project_key: str,
    renderer: MmdfluxRenderer | None = None,
) -> WorkGraphFact:
    """Turn an already-built :class:`~hermes_orchestrator.
    project_work_graph.WorkGraph` and its :class:`DispatchSelection`
    into this project's :class:`WorkGraphFact` -- the pure half of
    :func:`_work_graph_fact_or_missing`, split out (INFRA-266
    correction) so a test can feed a real, directly-constructed
    ``WorkGraph`` through the exact same fact-building logic the live
    collector uses, with no database in the loop.

    ``renderer`` (INFRA-258 slice 2) defaults to a fresh
    :class:`~hermes_orchestrator.work_graph_render.MmdfluxRenderer`
    built from ``HARNESS_MMDFLUX_BIN``/``HERMES_MMDFLUX_BIN`` when the
    caller does not already
    have one on hand -- ``DashboardSources.collect`` always passes one
    it built once for the whole tick (never a caching concern: every
    call is read-only, and nothing here is stored across snapshots)."""

    # INFRA-266 correction: the TRUE totals, taken from this same
    # `WorkGraph` snapshot before any of the filtering below ever
    # runs -- never derived from `edges` (a filtered, non-terminal-
    # successor subset kept for the dependency rows) or from
    # `rendered.id_map` (the renderable subset).
    node_total = len(graph.nodes)
    edge_total = len(graph.edges)

    nodes_by_id = {node.node_id: node for node in graph.nodes}
    running = tuple(
        (
            node_id,
            nodes_by_id[node_id].title,
            nodes_by_id[node_id].owner_role,
            nodes_by_id[node_id].owner_session,
            nodes_by_id[node_id].issue_id,
        )
        for node_id in graph.running
        if node_id in nodes_by_id
    )
    eligible = tuple(
        (node_id, nodes_by_id[node_id].title, nodes_by_id[node_id].issue_id)
        for node_id in graph.eligible
        if node_id in nodes_by_id
    )
    blocked = tuple(
        (node_id, nodes_by_id[node_id].title, reason)
        for node_id, reason in sorted(graph.blocked.items())
        if node_id in nodes_by_id
    )
    # INFRA-253 (pre-acceptance correction): a dependency edge is kept
    # whenever its successor is a known, non-terminal node -- NOT only
    # when the successor happens to already be running/eligible/
    # blocked. A node that is merely waiting on an unmet prerequisite
    # is in none of those three buckets (it is neither dispatch-
    # eligible nor explicitly `state="blocked"`), but the panel still
    # needs to show that dependency row, and needs it to keep showing
    # once the prerequisite is released and the successor becomes
    # eligible.
    edges = tuple(
        (
            edge.from_node,
            edge.to_node,
            nodes_by_id.get(edge.from_node) is not None
            and nodes_by_id[edge.from_node].state == "done",
        )
        for edge in graph.edges
        if edge.to_node in nodes_by_id
        and nodes_by_id[edge.to_node].state not in ("done", "cancelled")
    )

    # INFRA-258 (slice 2): read-only, no caching across snapshots -- a
    # fresh render every tick from whatever `renderer` this call was
    # given (or a fresh default one). `render_work_graph` itself never
    # raises for an unavailable binary (see its docstring); a mid-render
    # `MmdfluxError` (the binary vanished, timed out, or rejected this
    # graph's Mermaid after `available()` said yes) is the one case it
    # does not already cover, so it is caught here and folded into the
    # same "unavailable" shape the dashboard already falls back on --
    # a flaky renderer must never fail a whole dashboard tick.
    active_renderer = renderer or MmdfluxRenderer(binary=mmdflux_binary_from_env())
    graph_for_render = renderable_graph(graph)
    try:
        rendered = render_work_graph(graph_for_render, active_renderer)
    except MmdfluxError as error:
        document = emit_mermaid(graph_for_render)
        rendered = RenderedWorkGraph(
            mermaid=document.text,
            id_map=document.id_map,
            text=None,
            svg=None,
            geometry=None,
            unavailable_reason=str(error),
        )

    selected_node_id = _resolve_selected_node(graph, selection)
    inspector = (
        inspect_node(graph, selected_node_id)
        if selected_node_id is not None
        else None
    )

    return WorkGraphFact(
        project_key=project_key,
        as_of=graph.as_of,
        current=True,
        running=running,
        eligible=eligible,
        blocked=blocked,
        ready_count=len(graph.ready),
        running_count=len(graph.running),
        eligible_count=len(graph.eligible),
        blocked_count=len(graph.blocked),
        cycles_count=len(graph.cycles),
        unresolved_count=len(graph.unresolved),
        unknown_count=len(graph.unknown),
        selected=selection.selected,
        wait_reason=selection.wait_reason,
        edges=edges,
        rendered=rendered,
        inspector=inspector,
        node_total=node_total,
        edge_total=edge_total,
    )


def _work_graph_fact_or_missing(
    database: Database,
    project_key: str,
    *,
    now: datetime,
    renderer: MmdfluxRenderer | None = None,
    slot_limits: SlotLimitResolver | None,
) -> WorkGraphFact | None:
    """Build ``project_key``'s :class:`WorkGraphFact`, tolerating a
    database without migration 0070 applied yet -- ``work_nodes``/
    ``work_edges`` genuinely do not exist on such a database, which is
    not a bug to raise on (see :func:`_rows_or_missing_table`).

    Reads ``project_key``'s snapshot via :func:`graph_snapshot` --
    the same call a dispatch caller uses -- then delegates all fact-
    building to :func:`_work_graph_fact_from_graph`."""

    try:
        graph, selection = graph_snapshot(
            database,
            project_key,
            now=now,
            slot_limit=slot_limit_for(slot_limits, project_key),
        )
    except sqlite3.OperationalError as error:
        if "no such table" in str(error):
            return None
        raise

    return _work_graph_fact_from_graph(
        graph, selection, project_key=project_key, renderer=renderer
    )


@dataclass(frozen=True, slots=True)
class RolesFact:
    """One INFRA-254 desired-vs-observed scope's role reconciliation, as
    exposed to the dashboard's Roles panel and (via a shared helper)
    Photon's ``roles`` topic.

    ``project_key`` is ``None`` for the single global orchestrator lane
    and a project key for every other lane (development/harness/merger)
    -- mirroring :class:`~hermes_orchestrator.role_topology.
    RoleAssignment`. ``roles`` is one row per desired assignment in
    this scope, in the desired topology's own order: ``(role, kind,
    lane_role, status, reason, session_short, generation)`` --
    ``session_short`` is the observed session id's leading 8 characters
    (``None`` when there is none to show), and ``generation`` is the
    observed worker/surface/channel generation (``None`` likewise).
    Never carries a full session id, a path, or anything from
    ``role_reconcile.RoleDrift.observed`` beyond those two fields.
    ``source`` is ``"topology"`` when ``config/roles.yaml`` resolved
    and validated, or ``"legacy-defaults"`` when it was absent,
    unreadable, or failed validation -- see
    :func:`resolve_desired_topology`.

    ``channel_registration`` (INFRA-278 slice C, additive) is a tuple
    the SAME length and order as ``roles`` -- entry ``i`` reports
    ``roles[i]``'s live ``channel_registrations`` health as ``{"active":
    bool, "close_reason": str | None, "degraded": bool, "reason": str |
    None, "session_id": str, "project_key": str | None}`` (``degraded``
    is ``not active``; ``reason`` is a human-readable phrase such as
    ``"never registered"`` or ``"closed: hub_stopped"``, ``None`` when
    ``active``; ``session_id``/``project_key`` are the exact identity a
    caller needs to render the supported
    ``hermes-orchestrator restore-channel`` recovery command (INFRA-504)
    -- see ``dashboard_render``'s Roles section, the only consumer
    today), or
    ``None`` when that role's observed evidence names no (cell/seat,
    session) pair to check at all, or requires no lead channel at all
    (only the development/harness "channel" wake route ever produces a
    non-``None`` entry -- see ``role_reconcile._walk_lane`` versus
    ``_walk_merger``/``_walk_orchestrator``, neither of which populates
    both ``cell_or_seat_id`` and ``session_id``). Never affects
    ``roles`` itself -- existing positional consumers of that tuple are
    unchanged, and these are additive keys on top of the original
    ``active``/``close_reason``/``degraded`` shape.
    """

    project_key: str | None
    as_of: str
    source: str
    roles: tuple[tuple[str, str, str, str, str, str | None, int | None], ...]
    adopted: int
    missing: int
    stale: int
    drift: int
    unconfigured: int
    unproven: int
    channel_registration: tuple[dict[str, object] | None, ...] = ()


def _known_profile_aliases(settings: Settings) -> tuple[str, ...]:
    """Profile aliases from ``config/profiles.yaml``, or empty when the
    file is absent, unreadable, or malformed -- never raises."""

    try:
        path = settings.repo_root / "config" / "profiles.yaml"
        return tuple(profile.alias for profile in ProfileRegistry.load(path).profiles)
    except Exception:
        return ()


def _known_model_tiers(settings: Settings) -> tuple[str, ...]:
    """Model tier names from ``config/model-tiers.yaml``, or empty."""

    try:
        path = settings.repo_root / "config" / "model-tiers.yaml"
        return tuple(load_model_tiers(path))
    except Exception:
        return ()


def _known_policy_names(settings: Settings) -> tuple[str, ...]:
    """The named sections of ``settings.policy``, or empty.

    ``PolicyConfig`` has no separate registry of "named policies" --
    ``policy_ref`` in a role template names one of its own fields (for
    example ``"throughput"``), so every field name it declares is a
    valid reference.
    """

    try:
        return tuple(type(settings.policy).model_fields)
    except Exception:
        return ()


def resolve_desired_topology(
    settings: Settings | None,
    project_keys: Sequence[str],
    *,
    known_profiles: Sequence[str] | None = None,
) -> tuple[DesiredTopology, str]:
    """Resolve INFRA-254's desired role topology for this tick.

    ``<settings.repo_root>/config/roles.yaml`` is the desired topology
    when it exists and validates against the known projects/profiles/
    tiers/policies this deployment actually has; any failure at all --
    a missing file, unreadable YAML, or a validation diagnostic (a
    stale reference to a project/profile/tier/policy that no longer
    exists) -- falls back to :func:`~hermes_orchestrator.role_topology.
    topology_from_legacy_defaults` instead. This function itself never
    raises.

    ``known_profiles`` lets a caller that already holds a loaded
    :class:`~hermes_orchestrator.profiles.ProfileRegistry` (the
    dashboard) pass its aliases straight through instead of a second
    disk read; a caller with none on hand (Photon) leaves it unset and
    gets the same aliases read fresh from ``config/profiles.yaml``.
    Role packages are not cross-checked here (``known_packages=None``
    accepts any package name) -- this is a reporting surface, not the
    place that provisions a seat from one.
    """

    if settings is None:
        return topology_from_legacy_defaults(list(project_keys)), "legacy-defaults"

    try:
        roles_path = settings.repo_root / "config" / "roles.yaml"
        if roles_path.is_file():
            profiles = (
                tuple(known_profiles)
                if known_profiles is not None
                else _known_profile_aliases(settings)
            )
            topology = load_topology(
                roles_path,
                known_projects=list(settings.projects),
                known_profiles=profiles,
                known_tiers=_known_model_tiers(settings),
                known_packages=None,
                known_policies=_known_policy_names(settings),
            )
            return topology, "topology"
    except Exception:
        pass

    return (
        topology_from_legacy_defaults(list(settings.projects)),
        "legacy-defaults",
    )


@dataclass(frozen=True, slots=True)
class DashboardSnapshot:
    """One frozen tick's worth of dashboard facts."""

    generated_at: str
    usage: tuple[ProfileUsage, ...]
    leases: tuple[ProfileLeaseFact, ...]
    codex: CodexFact
    tasks: tuple[TaskFact, ...] = ()
    capacity: tuple[CapacityFact, ...] = ()
    resource: ResourceFact | None = None
    tasks_observed_at: str | None = None
    workers: WorkerFact = WorkerFact(active_total=0, active_by_kind=())
    transitions: tuple[TransitionFact, ...] = ()
    attention_control: ControlAttentionFact | None = None
    idle: tuple[IdleFact, ...] = ()
    lanes: tuple[LaneCellFact, ...] = ()
    batches: tuple[BatchFact, ...] = ()
    decisions: DecisionInboxFact | None = None
    work_graphs: tuple[WorkGraphFact, ...] = ()
    roles: tuple[RolesFact, ...] = ()


class UsageAggregator:
    """Accumulate per-profile usage from events rows seen exactly once.

    The last-seen sequence watermark lives in memory only: a restart
    re-reads the full journal, which is deterministic, while within one
    daemon lifetime each tick reads only rows appended since the last.
    No new tables or migrations are involved.
    """

    def __init__(self, database: Database) -> None:
        self._database = database
        self._watermark = 0
        self._fable: dict[str, int] = {}
        self._overall: dict[str, int] = {}

    @property
    def watermark(self) -> int:
        """Return the highest events sequence already aggregated."""

        return self._watermark

    def advance(self) -> None:
        """Fold every not-yet-seen usage-bearing event into the totals."""

        rows = self._database.execute(
            "SELECT sequence, event_type, payload_json FROM events "
            "WHERE sequence > ? AND (event_type LIKE 'stream.%' "
            "OR event_type LIKE 'subagent.%') ORDER BY sequence",
            (self._watermark,),
        ).fetchall()
        for row in rows:
            self._watermark = max(self._watermark, int(row["sequence"]))
            if str(row["event_type"]) in _CUMULATIVE_EVENT_TYPES:
                continue
            try:
                payload = json.loads(str(row["payload_json"]))
            except ValueError:
                continue
            if not isinstance(payload, dict):
                continue
            alias = payload.get("profile_alias")
            usage = payload.get("usage")
            if not isinstance(alias, str) or not isinstance(usage, dict):
                continue
            total = sum(
                count
                for count in usage.values()
                if isinstance(count, int) and not isinstance(count, bool)
            )
            self._overall[alias] = self._overall.get(alias, 0) + total
            # The lead turn (no parent tool use) always runs the fable
            # tier; children carry a parent_tool_use_id. This mirrors
            # the fable_share convention in service.py.
            if payload.get("parent_tool_use_id") is None:
                self._fable[alias] = self._fable.get(alias, 0) + total

    def usage_for(self, aliases: Sequence[str]) -> tuple[ProfileUsage, ...]:
        """Return one usage fact per alias, absent profiles at zero."""

        return tuple(
            ProfileUsage(
                profile_alias=alias,
                fable_tokens=self._fable.get(alias, 0),
                overall_tokens=self._overall.get(alias, 0),
            )
            for alias in aliases
        )


class CodexStatusProvider:
    """Read codex rate limits; unavailability is a fact, never a raise."""

    def __init__(self, read: CodexRateLimitReader | None) -> None:
        self._read = read
        self._unavailable_since: str | None = None

    async def read(self, now_iso: str) -> CodexFact:
        """Return the current snapshot or a sticky unavailability fact."""

        if self._read is None:
            return self._record_unavailable(now_iso)
        try:
            limits = await self._read()
        except Exception:
            return self._record_unavailable(now_iso)
        self._unavailable_since = None
        return CodexFact(
            available=True,
            primary_used_percent=limits.primary_used_percent,
            secondary_used_percent=limits.secondary_used_percent,
            reached=limits.reached,
        )

    def _record_unavailable(self, now_iso: str) -> CodexFact:
        if self._unavailable_since is None:
            self._unavailable_since = now_iso
        return CodexFact(
            available=False,
            unavailable_since=self._unavailable_since,
        )


def _operator_state(raw: str) -> str:
    if raw in _QUEUED_STATES:
        return "Queued"
    if raw == "in_development":
        return "Working"
    if raw == "review":
        return "Review"
    if raw in _PAUSED_STATES:
        return "Paused"
    if raw in _BLOCKED_STATES:
        return "Blocked"
    if raw == "done":
        return "Done"
    return raw.capitalize()


def _rows_or_missing_table(
    database: Database, sql: str, parameters: tuple[object, ...] = ()
) -> list[sqlite3.Row]:
    """Run a read, degrading to no rows when the table does not exist yet.

    INFRA-222: the ``dashboard`` CLI opens its connection ``mode=ro``
    with no migrations applied (see ``_ReadOnlyDashboardDatabase``), so
    a database captured before migration 0062 landed genuinely lacks
    ``work_claims``/``worker_bindings`` -- that is not a bug to raise
    on, it is a database the dashboard must still render against by
    falling back to the pre-INFRA-222 sources.
    """

    try:
        return database.execute(sql, parameters).fetchall()
    except sqlite3.OperationalError as error:
        if "no such table" in str(error):
            return []
        raise


class TaskProvider:
    """Read admitted issues, joined to their lead, children, and Sol state.

    Every project shows its in-flight (non-done) issues; a project
    whose issues are all done shows only its single most recently
    updated one, so a finished project never vanishes from Work
    entirely, but its issues no longer flood the frame once complete.
    """

    def __init__(self, database: Database) -> None:
        self._database = database

    def tasks(self) -> tuple[TaskFact, ...]:
        """Return every selected admitted issue, ranked for the frame."""

        issue_rows = self._database.execute(
            "SELECT issue_id, project_key, priority, state, updated_at "
            "FROM admitted_issues",
        ).fetchall()
        by_project: dict[str, list] = {}
        for row in issue_rows:
            by_project.setdefault(str(row["project_key"]), []).append(row)

        selected_rows = []
        for rows in by_project.values():
            non_done = [row for row in rows if str(row["state"]) != "done"]
            if non_done:
                selected_rows.extend(non_done)
            else:
                selected_rows.append(
                    max(rows, key=lambda row: str(row["updated_at"]))
                )

        issue_leads = self._issue_leads()
        project_leads = self._leads()
        latest_review = self._latest_reviews()
        latest_settlement = self._latest_settlements()
        children = self._children_by_session()

        facts = []
        for row in selected_rows:
            issue_id = str(row["issue_id"])
            project_key = str(row["project_key"])
            lead_profile, lead_session = issue_leads.get(
                issue_id, project_leads.get(project_key, (None, None))
            )
            total, completed = (
                children.get(lead_session, (0, 0)) if lead_session else (0, 0)
            )
            pr = latest_review.get(issue_id)
            pr_number, review_state = pr if pr is not None else (None, None)
            facts.append(
                TaskFact(
                    issue_id=issue_id,
                    project_key=project_key,
                    priority=int(row["priority"]),
                    operator_state=_operator_state(str(row["state"])),
                    lead_profile=lead_profile,
                    children_completed=completed,
                    children_total=total,
                    pr_number=pr_number,
                    review_state=review_state,
                    settlement_state=latest_settlement.get(issue_id),
                    updated_at=str(row["updated_at"]),
                )
            )
        facts.sort(
            key=lambda fact: (
                _OPERATOR_STATE_RANK.get(
                    fact.operator_state, len(_OPERATOR_STATE_RANK)
                ),
                fact.priority,
                fact.issue_id,
            )
        )
        return tuple(facts)

    def observed_at(self) -> str | None:
        """Return the durable freshness bound for the tasks source."""

        row = self._database.execute(
            "SELECT max(updated_at) FROM admitted_issues",
        ).fetchone()
        value = row[0] if row is not None else None
        return str(value) if value is not None else None

    def _leads(self) -> dict[str, tuple[str | None, str | None]]:
        rows = self._database.execute(
            "SELECT project_key, profile_alias, session_id FROM "
            "project_cells WHERE state IN (?, ?, ?, ?) "
            "ORDER BY CASE lane_role WHEN 'development' THEN 0 ELSE 1 END, "
            "updated_at DESC",
            _ACTIVE_CELL_STATES,
        ).fetchall()
        leads: dict[str, tuple[str | None, str | None]] = {}
        for row in rows:
            project_key = str(row["project_key"])
            if project_key in leads:
                continue
            leads[project_key] = (
                str(row["profile_alias"])
                if row["profile_alias"] is not None
                else None,
                str(row["session_id"])
                if row["session_id"] is not None
                else None,
            )
        return leads

    def _issue_leads(self) -> dict[str, tuple[str | None, str | None]]:
        """Resolve ownership from each issue's owning cell (INFRA-222).

        ``work_claims``/``worker_bindings`` are the primary source --
        durable cell ownership and worker identity that survive any
        number of superseded/re-published ``lead_assignments``
        packets. Issues with no active claim (or a database from
        before the backfill ran) fall back to the original
        ``lead_assignments`` join; claims take precedence per issue
        when both resolve an entry.
        """

        leads = dict(self._issue_leads_from_assignments())
        leads.update(self._issue_leads_from_claims())
        return leads

    def _issue_leads_from_assignments(
        self,
    ) -> dict[str, tuple[str | None, str | None]]:
        """The pre-INFRA-222 resolution, kept as the fallback source.

        A project may have development and harness cells concurrently, so
        project-level ownership is only a fallback for pre-assignment rows.
        """

        placeholders = ",".join("?" for _ in _ACTIVE_CELL_STATES)
        rows = self._database.execute(
            "SELECT la.issue_id, pc.profile_alias, pc.session_id "
            "FROM lead_assignments la JOIN project_cells pc "
            "ON pc.cell_id = la.cell_id AND pc.session_id = la.session_id "
            f"WHERE la.state != 'superseded' AND pc.state IN ({placeholders}) "
            "ORDER BY la.updated_at DESC",
            _ACTIVE_CELL_STATES,
        ).fetchall()
        leads: dict[str, tuple[str | None, str | None]] = {}
        for row in rows:
            issue_id = str(row["issue_id"])
            if issue_id in leads:
                continue
            leads[issue_id] = (
                str(row["profile_alias"])
                if row["profile_alias"] is not None
                else None,
                str(row["session_id"])
                if row["session_id"] is not None
                else None,
            )
        return leads

    def _issue_leads_from_claims(
        self,
    ) -> dict[str, tuple[str | None, str | None]]:
        """Resolve ownership from each issue's active work claim.

        Degrades to no rows (never an exception) when ``work_claims``
        or ``worker_bindings`` do not exist yet -- see
        ``_rows_or_missing_table``.
        """

        placeholders = ",".join("?" for _ in _ACTIVE_CELL_STATES)
        rows = _rows_or_missing_table(
            self._database,
            "SELECT wc.issue_id AS issue_id, wb.profile_alias AS "
            "profile_alias, wb.session_id AS session_id "
            "FROM work_claims wc "
            "JOIN project_cells pc ON pc.cell_id = wc.cell_id "
            "JOIN worker_bindings wb "
            "ON wb.cell_id = wc.cell_id AND wb.state = 'active' "
            f"WHERE wc.state = 'active' AND pc.state IN ({placeholders}) "
            "ORDER BY wc.updated_at DESC",
            _ACTIVE_CELL_STATES,
        )
        leads: dict[str, tuple[str | None, str | None]] = {}
        for row in rows:
            issue_id = str(row["issue_id"])
            if issue_id in leads:
                continue
            leads[issue_id] = (
                str(row["profile_alias"])
                if row["profile_alias"] is not None
                else None,
                str(row["session_id"])
                if row["session_id"] is not None
                else None,
            )
        return leads

    def lane_cells(self) -> tuple[LaneCellFact, ...]:
        """One row per live lead cell, development and harness alike
        (INFRA-219 L2; issue attribution corrected under R4, Sol
        correction 110ed759; ownership source replaced under INFRA-222
        -- see ``LaneCellFact``).

        ``issue_ids``/``claims`` are primarily resolved through
        ``work_claims``: every active claim on THIS cell's ``cell_id``
        whose issue is non-terminal, never a project-wide guess and
        never affected by a superseded/re-published assignment packet.
        A cell with no active claims at all falls back to the original
        live (non-superseded) ``lead_assignments`` join, so a database
        from before the INFRA-222 backfill ran still renders exactly
        as it did before. Harness cells never publish an assignment
        (``cells._dispatch_locked`` skips it whenever the dispatch is
        a harness one) and rarely hold a claim either, so a harness
        row's ``issue_ids`` is typically empty by construction.
        ``blocked_issue_ids`` is the subset of those issues sitting in
        a blocked/failed/stalled state -- this lane's own blockers,
        never another lane's. ``binding_profile``/``binding_generation``
        come from this cell's active ``worker_bindings`` row, when one
        exists.
        """

        rows = self._database.execute(
            "SELECT cell_id, project_key, lane_role, session_id, state "
            "FROM project_cells WHERE state IN (?, ?, ?, ?) "
            "ORDER BY project_key, lane_role",
            _ACTIVE_CELL_STATES,
        ).fetchall()

        terminal_placeholders = ",".join("?" for _ in TERMINAL_ISSUE_STATES)
        claim_rows = _rows_or_missing_table(
            self._database,
            "SELECT wc.cell_id AS cell_id, wc.issue_id AS issue_id, "
            "wc.role AS role, wc.child_lane AS child_lane, "
            "wc.opened_at AS opened_at, ai.state AS issue_state "
            "FROM work_claims wc "
            "JOIN admitted_issues ai ON ai.issue_id = wc.issue_id "
            f"WHERE wc.state = 'active' AND ai.state NOT IN "
            f"({terminal_placeholders}) "
            "ORDER BY wc.cell_id, wc.opened_at ASC, wc.rowid ASC",
            tuple(TERMINAL_ISSUE_STATES),
        )
        claims_by_cell: dict[str, list[ClaimFact]] = {}
        issues_by_cell_claims: dict[str, list[str]] = {}
        blocked_by_cell_claims: dict[str, list[str]] = {}
        for claim_row in claim_rows:
            cell_id = str(claim_row["cell_id"])
            issue_id = str(claim_row["issue_id"])
            claims_by_cell.setdefault(cell_id, []).append(
                ClaimFact(
                    issue_id=issue_id,
                    role=str(claim_row["role"]),
                    child_lane=str(claim_row["child_lane"]),
                    opened_at=str(claim_row["opened_at"]),
                )
            )
            issues_by_cell_claims.setdefault(cell_id, []).append(issue_id)
            if str(claim_row["issue_state"]) in _BLOCKED_STATES:
                blocked_by_cell_claims.setdefault(cell_id, []).append(
                    issue_id
                )

        # Fallback source (pre-INFRA-222 behavior) for any cell with no
        # active work claim at all -- e.g. a database from before the
        # backfill migration ran.
        issue_rows = self._database.execute(
            "SELECT ai.issue_id AS issue_id, ai.state AS issue_state, "
            "la.cell_id AS cell_id "
            "FROM admitted_issues ai "
            "JOIN lead_assignments la ON la.issue_id = ai.issue_id "
            "WHERE la.state != 'superseded' AND ai.state IN "
            "('in_development', 'review', 'blocked', 'failed', 'stalled') "
            "ORDER BY ai.issue_id",
        ).fetchall()
        issues_by_cell_fallback: dict[str, list[str]] = {}
        blocked_by_cell_fallback: dict[str, list[str]] = {}
        for issue_row in issue_rows:
            cell_id = str(issue_row["cell_id"])
            issue_id = str(issue_row["issue_id"])
            issues_by_cell_fallback.setdefault(cell_id, []).append(issue_id)
            if str(issue_row["issue_state"]) in _BLOCKED_STATES:
                blocked_by_cell_fallback.setdefault(cell_id, []).append(
                    issue_id
                )

        bindings_by_cell: dict[str, tuple[int, str]] = {}
        for binding_row in _rows_or_missing_table(
            self._database,
            "SELECT cell_id, generation, profile_alias "
            "FROM worker_bindings WHERE state = 'active'",
        ):
            bindings_by_cell[str(binding_row["cell_id"])] = (
                int(binding_row["generation"]),
                str(binding_row["profile_alias"]),
            )

        subagents_by_session = self._children_by_session()

        facts = []
        for row in rows:
            cell_id = str(row["cell_id"])
            if cell_id in claims_by_cell:
                issue_ids = tuple(
                    dict.fromkeys(issues_by_cell_claims.get(cell_id, ()))
                )
                blocked_issue_ids = tuple(
                    dict.fromkeys(blocked_by_cell_claims.get(cell_id, ()))
                )
            else:
                issue_ids = tuple(issues_by_cell_fallback.get(cell_id, ()))
                blocked_issue_ids = tuple(
                    blocked_by_cell_fallback.get(cell_id, ())
                )
            generation, profile_alias = bindings_by_cell.get(
                cell_id, (None, None)
            )
            session_id = str(row["session_id"])
            facts.append(
                LaneCellFact(
                    project_key=str(row["project_key"]),
                    lane_role=str(row["lane_role"]),
                    cell_id=cell_id,
                    session_id=session_id,
                    state=str(row["state"]),
                    issue_ids=issue_ids,
                    blocked_issue_ids=blocked_issue_ids,
                    claims=tuple(claims_by_cell.get(cell_id, ())),
                    binding_generation=generation,
                    binding_profile=profile_alias,
                    subagents_total=subagents_by_session.get(
                        session_id, (0, 0)
                    )[0],
                    subagents_completed=subagents_by_session.get(
                        session_id, (0, 0)
                    )[1],
                )
            )
        return tuple(facts)

    def _latest_reviews(self) -> dict[str, tuple[int, str]]:
        rows = self._database.execute(
            "SELECT issue_id, pr_number, state FROM reviews "
            "ORDER BY issue_id, created_at DESC",
        ).fetchall()
        latest: dict[str, tuple[int, str]] = {}
        for row in rows:
            issue_id = str(row["issue_id"])
            if issue_id in latest:
                continue
            latest[issue_id] = (int(row["pr_number"]), str(row["state"]))
        return latest

    def _latest_settlements(self) -> dict[str, str]:
        rows = self._database.execute(
            "SELECT issue_id, state FROM merge_settlements "
            "ORDER BY issue_id, created_at DESC",
        ).fetchall()
        latest: dict[str, str] = {}
        for row in rows:
            issue_id = str(row["issue_id"])
            if issue_id in latest:
                continue
            latest[issue_id] = str(row["state"])
        return latest

    def _children_by_session(self) -> dict[str, tuple[int, int]]:
        """Per-session ``(subagents_total, subagents_completed)``.

        INFRA-359 (migration 0113): ``lead_children`` is now keyed one
        row per EXECUTION (``(session_id, child_id, execution)``), not
        one row per child -- a resumed child carries several rows. Per
        the design contract's "readers that list children use
        DISTINCT child_id" rule, this groups by ``(session_id,
        child_id)`` first: a child counts once towards ``total``, and
        towards ``completed`` only when it has NO live (``started``)
        execution -- i.e. every one of its executions has settled,
        exactly what a plain ``state == 'completed'`` row meant before
        a child could ever resume.
        """

        rows = self._database.execute(
            "SELECT session_id, child_id, state FROM lead_children",
        ).fetchall()
        live_children: set[tuple[str, str]] = set()
        all_children: set[tuple[str, str]] = set()
        for row in rows:
            key = (str(row["session_id"]), str(row["child_id"]))
            all_children.add(key)
            if str(row["state"]) == "started":
                live_children.add(key)
        counts: dict[str, tuple[int, int]] = {}
        for session_id, child_id in all_children:
            total, completed = counts.get(session_id, (0, 0))
            total += 1
            if (session_id, child_id) not in live_children:
                completed += 1
            counts[session_id] = (total, completed)
        return counts

    def idle_notes(self, resource: ResourceFact | None) -> tuple[IdleFact, ...]:
        """Name why each live-lead, non-working project is idle
        (INFRA-199): the top-ranked lane's concrete hold, or that the
        queue simply holds no ready work.

        INFRA-410: a project under a durable operator pause
        (``project_pauses``) reports that pause -- reason, requester and
        instant, in ``ProjectPause.describe``'s one shared wording --
        instead of "no queued work"/"dependency-blocked"/"capacity
        limited". A deliberately wound-down project used to be
        indistinguishable here from one that is genuinely stuck, which
        is what made the hold something an operator had to remember by
        hand. The pause is read first and short-circuits: the queue,
        readiness and capacity questions below cannot change the
        answer while nothing may be dispatched at all.
        """

        from hermes_orchestrator.admission import YELLOW_ADMITS_PRIORITY_AT_MOST
        from hermes_orchestrator.operator_decisions import OperatorDecisions
        from hermes_orchestrator.project_pauses import read_pause

        working = {
            str(row["project_key"])
            for row in self._database.execute(
                "SELECT DISTINCT project_key FROM admitted_issues "
                "WHERE state = 'in_development'",
            ).fetchall()
        }
        live = {
            str(row["project_key"])
            for row in self._database.execute(
                "SELECT DISTINCT project_key FROM project_cells "
                "WHERE state = 'active'",
            ).fetchall()
        }
        if not (live - working):
            return ()
        max_priority = (
            {"green": 4, "yellow": YELLOW_ADMITS_PRIORITY_AT_MOST}.get(
                resource.pressure
            )
            if resource is not None
            else None
        )
        decisions = OperatorDecisions(self._database)
        notes = []
        for project_key in sorted(live - working):
            pause = read_pause(self._database, project_key)
            if pause is not None:
                notes.append(
                    IdleFact(project_key=project_key, hold=pause.describe())
                )
                continue
            hold = "no queued work"
            # INFRA-280: the top-ranked lane's readiness is derived from
            # the work graph's own prerequisite edges (the same
            # authority dispatch uses), never read from the persisted
            # ``dependency_ready`` column -- so every candidate row is
            # fetched (not just one) and ranked here in Python once
            # readiness is known.
            candidates = self._database.execute(
                "SELECT issue_id, priority, admitted_at, overlap_risk FROM "
                "admitted_issues WHERE project_key = ? AND state IN "
                "('queued', 'blocked')",
                (project_key,),
            ).fetchall()
            if candidates:
                readiness = issue_dependency_readiness(
                    self._database, project_key, now=datetime.now(UTC)
                )
                top = min(
                    candidates,
                    key=lambda row: (
                        int(row["priority"]),
                        not readiness[str(row["issue_id"])].ready,
                        str(row["admitted_at"]),
                        int(row["overlap_risk"]),
                        str(row["issue_id"]),
                    ),
                )
                if not readiness[str(top["issue_id"])].ready:
                    hold = "dependency-blocked"
                elif decisions.gating_pending_for_issue(str(top["issue_id"])):
                    hold = "operator decision pending"
                elif max_priority is None or int(top["priority"]) > max_priority:
                    hold = "capacity limited"
            notes.append(IdleFact(project_key=project_key, hold=hold))
        return tuple(notes)


class CapacityProvider:
    """Read the latest fable capacity observation per registry alias."""

    def __init__(self, database: Database, registry: ProfileRegistry) -> None:
        self._database = database
        self._registry = registry
        self._has_limit_kind: bool | None = None

    def capacity(
        self,
        windows_by_alias: Mapping[str, UsageWindows] | None = None,
    ) -> tuple[CapacityFact, ...]:
        """Return one capacity fact per registry alias, in registry order.

        `windows_by_alias` merges in the separately read live usage-cache
        percentages (see `ClaudeUsageCacheProvider`); when omitted every
        fact's `windows` is the all-None placeholder.

        INFRA-180 (correction C3): the dashboard's ``mode=ro`` connection
        never runs migrations (see ``_ReadOnlyDashboardDatabase`` in
        cli.py), so a database captured before migration 0065 landed
        genuinely lacks ``profile_capacity_observations.limit_kind`` --
        unconditionally selecting it would raise
        ``sqlite3.OperationalError`` instead of rendering. The column is
        feature-detected once per provider instance (never written) and
        the SELECT shape adjusts accordingly; a pre-0065 row always
        reports ``limit_kind=None``, matching the pre-migration meaning
        of "the undifferentiated weekly-Fable family".
        """

        windows_by_alias = windows_by_alias or {}
        has_limit_kind = self._column_has_limit_kind()
        select_columns = "state, source, observed_at, resets_at, detail" + (
            ", limit_kind" if has_limit_kind else ""
        )
        facts = []
        for profile in self._registry.profiles:
            windows = windows_by_alias.get(profile.alias, _EMPTY_WINDOWS)
            row = self._database.execute(
                f"SELECT {select_columns} "
                "FROM profile_capacity_observations WHERE profile_alias = ? "
                "AND model = 'fable' "
                "ORDER BY observed_at DESC, observation_id DESC LIMIT 1",
                (profile.alias,),
            ).fetchone()
            if row is None:
                facts.append(
                    CapacityFact(
                        profile_alias=profile.alias,
                        state=None,
                        source=None,
                        observed_at=None,
                        resets_at=None,
                        detail=None,
                        limit_kind=None,
                        windows=windows,
                    )
                )
                continue
            facts.append(
                CapacityFact(
                    profile_alias=profile.alias,
                    state=str(row["state"]),
                    source=str(row["source"]),
                    observed_at=str(row["observed_at"]),
                    resets_at=(
                        str(row["resets_at"])
                        if row["resets_at"] is not None
                        else None
                    ),
                    detail=(
                        str(row["detail"]) if row["detail"] is not None else None
                    ),
                    limit_kind=(
                        str(row["limit_kind"])
                        if has_limit_kind and row["limit_kind"] is not None
                        else None
                    ),
                    windows=windows,
                )
            )
        return tuple(facts)

    def _column_has_limit_kind(self) -> bool:
        """Feature-detect ``limit_kind`` once per provider instance.

        Read-only: ``PRAGMA table_info`` never mutates the database, so
        this is safe against the dashboard's ``mode=ro`` connection.
        """

        if self._has_limit_kind is None:
            columns = self._database.execute(
                "PRAGMA table_info(profile_capacity_observations)"
            ).fetchall()
            self._has_limit_kind = any(
                str(column["name"]) == "limit_kind" for column in columns
            )
        return self._has_limit_kind


def _default_read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _ms_to_iso(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _percent_value(value: object) -> int | None:
    """A meter percentage: an int, or a finite float rounded to the
    nearest int (the OAuth usage endpoint, INFRA-586, may report
    ``23.0``). A bool or any other shape is None."""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return round(value)
    return None


def _window_fields(window: object) -> tuple[int | None, str | None]:
    if not isinstance(window, dict):
        return None, None
    used = _percent_value(window.get("utilization"))
    resets_at = window.get("resets_at")
    if not isinstance(resets_at, str):
        resets_at = None
    return used, resets_at


class ClaudeUsageCacheProvider:
    """Read each profile's local `~/.claude.json` usage-percentage cache.

    Read-only: a missing file, an unreadable one, malformed JSON, or a
    missing key all resolve to the all-None `UsageWindows` placeholder
    rather than raising — this provider never writes, refreshes, or
    authenticates anything.
    """

    def __init__(
        self,
        registry: ProfileRegistry,
        read_text: Callable[[Path], str] = _default_read_text,
    ) -> None:
        self._registry = registry
        self._read_text = read_text

    def windows(self) -> tuple[tuple[str, UsageWindows], ...]:
        """Return (alias, UsageWindows) pairs in registry order."""

        return tuple(
            (profile.alias, self._read_one(profile))
            for profile in self._registry.profiles
        )

    def _read_one(self, profile) -> UsageWindows:
        path = profile.config_dir / ".claude.json"
        try:
            text = self._read_text(path)
        except OSError:
            return _EMPTY_WINDOWS
        try:
            document = json.loads(text)
        except ValueError:
            return _EMPTY_WINDOWS
        if not isinstance(document, dict):
            return _EMPTY_WINDOWS
        return usage_windows_from_cache(document.get("cachedUsageUtilization"))


def usage_windows_from_cache(cache: object) -> UsageWindows:
    """Parse one ``cachedUsageUtilization`` object into `UsageWindows`.

    The one parser of that cache: the dashboard reads it per profile,
    and the usage census (INFRA-586) reads it per account directory.
    Anything that is not the expected shape yields the all-None
    placeholder (or None fields); nothing is raised.
    """

    if not isinstance(cache, dict):
        return _EMPTY_WINDOWS
    fetched_at = _ms_to_iso(cache.get("fetchedAtMs"))
    utilization = cache.get("utilization")
    if not isinstance(utilization, dict):
        return UsageWindows(
            fetched_at=fetched_at,
            five_hour_used=None,
            five_hour_resets_at=None,
            seven_day_used=None,
            seven_day_resets_at=None,
            fable_used=None,
            fable_resets_at=None,
            fable_severity=None,
            fable_active=None,
        )
    five_hour_used, five_hour_resets_at = _window_fields(utilization.get("five_hour"))
    seven_day_used, seven_day_resets_at = _window_fields(utilization.get("seven_day"))
    fable_used = fable_resets_at = fable_severity = fable_active = None
    limits = utilization.get("limits")
    if isinstance(limits, list):
        for limit in limits:
            if not isinstance(limit, dict) or limit.get("kind") != "weekly_scoped":
                continue
            scope = limit.get("scope")
            model = scope.get("model") if isinstance(scope, dict) else None
            display_name = (
                model.get("display_name") if isinstance(model, dict) else None
            )
            if display_name != "Fable":
                continue
            fable_used = _percent_value(limit.get("percent"))
            resets = limit.get("resets_at")
            fable_resets_at = resets if isinstance(resets, str) else None
            severity = limit.get("severity")
            fable_severity = severity if isinstance(severity, str) else None
            active = limit.get("is_active")
            fable_active = active if isinstance(active, bool) else None
            break
    return UsageWindows(
        fetched_at=fetched_at,
        five_hour_used=five_hour_used,
        five_hour_resets_at=five_hour_resets_at,
        seven_day_used=seven_day_used,
        seven_day_resets_at=seven_day_resets_at,
        fable_used=fable_used,
        fable_resets_at=fable_resets_at,
        fable_severity=fable_severity,
        fable_active=fable_active,
    )


class ResourceProvider:
    """Read the latest bounded resource sample, if any has been taken."""

    def __init__(self, database: Database) -> None:
        self._database = database

    def resource(self) -> ResourceFact | None:
        """Return the newest resource_samples row, or None if absent."""

        row = self._database.execute(
            "SELECT sampled_at, pressure, available_memory_bytes, "
            "total_memory_bytes, swap_used_bytes, load_one, logical_cpus, "
            "managed_rss_bytes, disk_json FROM resource_samples "
            "ORDER BY sampled_at DESC LIMIT 1",
        ).fetchone()
        if row is None:
            return None
        min_disk_free_bytes = None
        try:
            disk = json.loads(str(row["disk_json"]))
        except ValueError:
            disk = None
        if isinstance(disk, dict) and disk:
            values = [v for v in disk.values() if isinstance(v, int)]
            if values:
                min_disk_free_bytes = min(values)
        return ResourceFact(
            sampled_at=str(row["sampled_at"]),
            pressure=str(row["pressure"]),
            available_memory_bytes=int(row["available_memory_bytes"]),
            total_memory_bytes=int(row["total_memory_bytes"]),
            swap_used_bytes=int(row["swap_used_bytes"]),
            load_one=float(row["load_one"]),
            logical_cpus=int(row["logical_cpus"]),
            managed_rss_bytes=int(row["managed_rss_bytes"]),
            min_disk_free_bytes=min_disk_free_bytes,
        )


class WorkerProvider:
    """Count active worker_leases, overall and by kind."""

    def __init__(self, database: Database) -> None:
        self._database = database

    def workers(self) -> WorkerFact:
        rows = self._database.execute(
            "SELECT kind, COUNT(*) AS n FROM worker_leases "
            "WHERE state = 'active' GROUP BY kind ORDER BY kind",
        ).fetchall()
        by_kind = tuple((str(row["kind"]), int(row["n"])) for row in rows)
        return WorkerFact(
            active_total=sum(n for _, n in by_kind),
            active_by_kind=by_kind,
        )


def _transition_phrase(event_type: str, payload: dict) -> str:
    if event_type == "review.recorded":
        return f"review recorded {payload.get('state', '?')}"
    if event_type in ("review.corrections", "lead_correction.queued"):
        reason = payload.get("reason")
        return "correction queued" + (f" ({reason})" if reason else "")
    if event_type == "project_cell.rotated":
        previous = payload.get("previous_profile_alias", "?")
        current = payload.get("profile_alias", "?")
        return f"rotated {previous}→{current}"
    if event_type == "assignment.published":
        return f"assignment published {payload.get('issue_id', '')}".strip()
    if event_type == "issue.started":
        return f"issue started {payload.get('issue_id', '')}".strip()
    if event_type == "issue.transitioned":
        issue_id = payload.get("issue_id", "")
        state = payload.get("state", "")
        return f"issue {issue_id} → {state}".strip()
    if event_type == "cmux_binding.bound":
        return "cmux binding bound"
    if event_type == "control_operation.published":
        return f"control: {payload.get('kind', '?')}"
    return event_type


class TransitionProvider:
    """Track the newest whitelisted transition per project.

    Mirrors UsageAggregator's watermark shape: a restart re-reads the
    full journal (deterministic), and within one process lifetime each
    tick reads only rows appended since the last.
    """

    def __init__(self, database: Database) -> None:
        self._database = database
        self._watermark = 0
        self._latest: dict[str, TransitionFact] = {}

    def advance(self) -> None:
        """Fold every not-yet-seen whitelisted event into the latest map."""

        rows = self._database.execute(
            "SELECT sequence, occurred_at, event_type, payload_json "
            "FROM events WHERE sequence > ? ORDER BY sequence",
            (self._watermark,),
        ).fetchall()
        for row in rows:
            self._watermark = max(self._watermark, int(row["sequence"]))
            event_type = str(row["event_type"])
            if event_type not in _TRANSITION_EVENT_TYPES:
                continue
            try:
                payload = json.loads(str(row["payload_json"]))
            except ValueError:
                continue
            if not isinstance(payload, dict):
                continue
            project_key = payload.get("project_key")
            if not isinstance(project_key, str):
                continue
            self._latest[project_key] = TransitionFact(
                project_key=project_key,
                occurred_at=str(row["occurred_at"]),
                phrase=_transition_phrase(event_type, payload),
            )

    def transitions(self) -> tuple[TransitionFact, ...]:
        """Return the latest transition per project, project-key ordered."""

        return tuple(self._latest[key] for key in sorted(self._latest))


class ControlAttentionProvider:
    """Read the newest still-published, Attention-worthy control op."""

    def __init__(self, database: Database) -> None:
        self._database = database

    def latest(self) -> ControlAttentionFact | None:
        placeholders = ",".join("?" for _ in _CONTROL_OPERATION_ATTENTION_KINDS)
        cell_states = ",".join("?" for _ in _ACTIVE_CELL_STATES)
        row = self._database.execute(
            "SELECT co.kind, co.project_key, co.created_at "
            "FROM control_operations co "
            f"WHERE co.state = 'published' AND co.kind IN ({placeholders}) "
            "AND NOT (co.kind = 'channel.blocked' AND EXISTS ("
            "SELECT 1 FROM cmux_surface_bindings binding "
            "WHERE binding.cell_id = co.cell_id "
            "AND binding.session_id = co.session_id "
            "AND binding.state = 'active'"
            ")) "
            "AND (co.session_id IS NULL OR EXISTS ("
            "SELECT 1 FROM project_cells exact WHERE exact.cell_id = co.cell_id "
            "AND exact.session_id = co.session_id "
            f"AND exact.state IN ({cell_states})"
            ") OR NOT EXISTS ("
            "SELECT 1 FROM project_cells current "
            "WHERE current.project_key = co.project_key "
            f"AND current.state IN ({cell_states})"
            ")) "
            "ORDER BY co.created_at DESC LIMIT 1",
            (
                *_CONTROL_OPERATION_ATTENTION_KINDS,
                *_ACTIVE_CELL_STATES,
                *_ACTIVE_CELL_STATES,
            ),
        ).fetchone()
        if row is None:
            return None
        return ControlAttentionFact(
            kind=str(row["kind"]),
            project_key=str(row["project_key"]),
            created_at=str(row["created_at"]),
        )


_NO_PENDING_DECISIONS = DecisionInboxFact(
    pending=0,
    next_decision_id=None,
    next_project_key=None,
    next_issue_id=None,
    next_urgency=None,
    next_question=None,
    next_recorded_at=None,
)


class DecisionsProvider:
    """Read the global operator-decision inbox (INFRA-224).

    Plain SQL over ``operator_decisions`` -- mirroring
    :class:`ControlAttentionProvider` rather than going through
    :class:`~hermes_orchestrator.operator_decisions.OperatorDecisions`
    -- so this works unmodified against the dashboard's read-only,
    migration-free connection. A database opened before migration 0061
    landed the inbox columns (or, in a test double, lacks the table
    entirely) raises ``sqlite3.OperationalError`` on either query;
    that is caught here and reported as zero pending rather than
    surfacing to the dashboard loop.
    """

    def __init__(self, database: Database) -> None:
        self._database = database

    def collect(self) -> DecisionInboxFact:
        try:
            pending = int(
                self._database.execute(
                    "SELECT COUNT(*) FROM operator_decisions "
                    "WHERE status = 'pending'"
                ).fetchone()[0]
            )
            row = self._database.execute(
                "SELECT decision_id, project_key, issue_id, urgency, "
                "question, recorded_at FROM operator_decisions "
                "WHERE status = 'pending' "
                "ORDER BY urgency ASC, recorded_at ASC, rowid ASC LIMIT 1"
            ).fetchone()
        except sqlite3.OperationalError:
            return _NO_PENDING_DECISIONS
        if row is None:
            return DecisionInboxFact(
                pending=pending,
                next_decision_id=None,
                next_project_key=None,
                next_issue_id=None,
                next_urgency=None,
                next_question=None,
                next_recorded_at=None,
            )
        urgency = row["urgency"]
        question = row["question"]
        return DecisionInboxFact(
            pending=pending,
            next_decision_id=str(row["decision_id"]),
            next_project_key=str(row["project_key"]),
            next_issue_id=str(row["issue_id"]),
            next_urgency=None if urgency is None else int(urgency),
            next_question=None if question is None else str(question),
            next_recorded_at=str(row["recorded_at"]),
        )


class BatchProvider:
    """Compose ``project_driver.batch_status`` into one fact per project.

    Every field except ``objective`` is read straight off
    :class:`~hermes_orchestrator.project_driver.BatchStatus` -- this
    provider adds no aggregation of its own for those fields, only
    formatting (`pending`) and counting (`admitted_total`,
    `terminal_total`). ``objective`` names the instruction(s) driving
    the batch: the distinct ``admitted_issues.instruction_id`` values
    for the project's non-terminal admitted issues, or -- when none of
    those carry an instruction id (including when there are no
    non-terminal issues at all) -- every admitted issue's instruction
    id instead. This is the one query this module adds beyond what
    ``batch_status`` itself reads.
    """

    def __init__(
        self,
        database: Database,
        *,
        roles: RoleBindingsConfig | None = None,
        slot_limits: SlotLimitResolver | None = None,
    ) -> None:
        self._database = database
        self._roles = roles
        # INFRA-358 correction 362ca8b2 P2: this read-only view reports
        # the SAME authoritative configured limit each project's
        # dispatch owner enforces, so the panel can never advertise
        # capacity the next commit guard would refuse.
        self._slot_limits = slot_limits

    def batches(
        self, project_keys: Sequence[str], *, now: datetime
    ) -> tuple[BatchFact, ...]:
        """Return one BatchFact per project key, in the given order."""

        return tuple(
            self._batch_fact(project_key, now=now) for project_key in project_keys
        )

    def _role_bindings(self, project_key: str) -> dict[str, Any] | None:
        """The project's resolved implementer/merger bindings, or
        ``None`` when no :class:`RoleBindingsConfig` was supplied
        (INFRA-215 neutral-bindings plan Task 2, reporting half)."""

        if self._roles is None:
            return None
        # INFRA-513: desired includes the instance profile revision the
        # next launch would resolve through (the launch path's selection).
        check = RevisionCheck(self._roles)
        implementer = resolve_desired(
            self._database, check, project_key, "implementer"
        ).binding
        merger = resolve_desired(self._database, check, project_key, "merger").binding
        return {
            "implementer": {
                "runtime": implementer.runtime,
                "model": implementer.model,
                "role_package": implementer.role_package,
                "max_slices": implementer.max_slices,
            },
            "merger": {
                "runtime": merger.runtime,
                "model": merger.model,
                "role_package": merger.role_package,
            },
        }

    def _batch_fact(self, project_key: str, *, now: datetime) -> BatchFact:
        status = batch_status(
            self._database,
            project_key,
            now=now,
            slot_limit=slot_limit_for(self._slot_limits, project_key),
        )
        pending = (
            f"candidates={status.pending_candidates} "
            f"corrections={status.pending_corrections} "
            f"merges={status.pending_merges} "
            f"leases={status.live_leases}"
        )
        return BatchFact(
            project_key=status.project_key,
            objective=self._objective(project_key),
            admitted_total=len(status.admitted),
            terminal_total=len(status.terminal),
            active=status.active,
            runnable=status.runnable,
            pending=pending,
            next_action=status.next_action,
            blocker=status.blocker,
            complete=status.complete,
            roles=self._role_bindings(project_key),
        )

    def _objective(self, project_key: str) -> str:
        placeholders = ",".join("?" for _ in TERMINAL_ISSUE_STATES)
        rows = self._database.execute(
            "SELECT DISTINCT instruction_id FROM admitted_issues "
            f"WHERE project_key = ? AND state NOT IN ({placeholders}) "
            "AND instruction_id IS NOT NULL ORDER BY instruction_id",
            (project_key, *TERMINAL_ISSUE_STATES),
        ).fetchall()
        if not rows:
            rows = self._database.execute(
                "SELECT DISTINCT instruction_id FROM admitted_issues "
                "WHERE project_key = ? AND instruction_id IS NOT NULL "
                "ORDER BY instruction_id",
                (project_key,),
            ).fetchall()
        return ", ".join(str(row["instruction_id"]) for row in rows)


def _role_drift_session_short(observed: dict[str, object] | None) -> str | None:
    if not observed:
        return None
    session_id = observed.get("session_id")
    return str(session_id)[:8] if session_id else None


def _role_drift_generation(observed: dict[str, object] | None) -> int | None:
    if not observed:
        return None
    generation = observed.get("generation")
    return int(generation) if generation is not None else None  # type: ignore[arg-type]


class RolesProvider:
    """One INFRA-254 :class:`RolesFact` per known project, plus one for
    the single global orchestrator lane (INFRA-254 requirements: a
    configured role, its active binding, or a concrete missing/drift
    reason all share one visible state).

    The desired topology (:func:`resolve_desired_topology`) is
    re-resolved every tick -- an operator editing ``config/roles.yaml``
    sees the change on the next tick, with no cache to invalidate.
    Reconciliation itself (:func:`~hermes_orchestrator.role_reconcile.
    reconcile_roles`) is a pure read over durable tables; a database
    that predates those tables (``project_cells``, ``worker_bindings``,
    ``cmux_surface_bindings``, ``reviewer_channels``,
    ``seat_package_bindings``, ...) degrades to an empty tuple of facts
    rather than crashing the tick, mirroring every other provider's
    ``_rows_or_missing_table`` discipline.
    """

    def __init__(
        self,
        database: Database,
        *,
        settings: Settings | None = None,
        known_profiles: Sequence[str] | None = None,
    ) -> None:
        self._database = database
        self._settings = settings
        self._known_profiles = known_profiles

    def roles_facts(
        self, project_keys: Sequence[str], *, now: datetime
    ) -> tuple[RolesFact, ...]:
        """Return one fact for the global orchestrator lane and one per
        entry in ``project_keys`` (``settings.projects`` when a
        :class:`~hermes_orchestrator.config.Settings` was supplied,
        otherwise the caller's own known-project set)."""

        scope_keys = (
            list(self._settings.projects)
            if self._settings is not None
            else list(project_keys)
        )
        topology, source = resolve_desired_topology(
            self._settings, scope_keys, known_profiles=self._known_profiles
        )

        try:
            view = reconcile_roles(
                self._database, topology, project_keys=scope_keys, now=now
            )
        except Exception:
            # Never crash the tick: a database missing the reconciled
            # tables (or any other read failure) renders as "nothing to
            # report" rather than an exception surfacing to the caller.
            return ()

        by_scope: dict[str | None, list[RoleDrift]] = {}
        for role in view.roles:
            by_scope.setdefault(role.project_key, []).append(role)

        return tuple(
            self._fact(scope, view.as_of, source, by_scope.get(scope, []))
            for scope in (None, *scope_keys)
        )

    def _fact(
        self,
        project_key: str | None,
        as_of: str,
        source: str,
        rows: list[RoleDrift],
    ) -> RolesFact:
        counts = Counter(row.status for row in rows)
        entries = tuple(
            (
                row.role,
                row.kind,
                row.lane_role,
                row.status,
                row.reason,
                _role_drift_session_short(row.observed),
                _role_drift_generation(row.observed),
            )
            for row in rows
        )
        channel_registration = tuple(
            self._channel_registration_entry(row) for row in rows
        )
        return RolesFact(
            project_key=project_key,
            as_of=as_of,
            source=source,
            roles=entries,
            adopted=counts.get("adopted", 0),
            missing=counts.get("missing", 0),
            stale=counts.get("stale", 0),
            drift=counts.get("drift", 0),
            unconfigured=counts.get("unconfigured", 0),
            unproven=counts.get("unproven", 0),
            channel_registration=channel_registration,
        )

    def _channel_registration_entry(
        self, row: RoleDrift
    ) -> dict[str, object] | None:
        """INFRA-278 (slice C): this role's live channel health, or
        ``None`` when its observed evidence names no (cell/seat,
        session) pair to check at all -- a database predating the
        ``channel_registrations`` table (or any other read failure)
        degrades to ``None`` here too, never crashing the tick.

        Only development/harness roles ever reach a live query here:
        ``role_reconcile._walk_lane`` is the only chain that populates
        both ``cell_or_seat_id`` and ``session_id`` on ``observed`` --
        the merger and orchestrator chains never set both together, so
        a role requiring no lead channel (``wake_route`` other than
        ``"channel"``) always renders ``None`` and is never marked
        degraded for lacking one."""

        observed = row.observed
        if not observed:
            return None
        cell_or_seat_id = observed.get("cell_or_seat_id")
        session_id = observed.get("session_id")
        if not cell_or_seat_id or not session_id:
            return None
        try:
            status = channel_registration_status(
                self._database,
                cell_id=str(cell_or_seat_id),
                session_id=str(session_id),
            )
        except Exception:
            return None
        return {
            "active": status.active,
            "close_reason": status.close_reason,
            "degraded": not status.active,
            "reason": _channel_status_reason_text(status),
            "session_id": str(session_id),
            "project_key": row.project_key,
        }


def _channel_status_reason_text(status: ChannelRegistrationStatus) -> str | None:
    """A human-readable phrase for an inactive ``ChannelRegistrationStatus``,
    or ``None`` when it is active (there is nothing to explain).

    ``CHANNEL_CLOSED``/``CHANNEL_NEVER_REGISTERED`` get their own fixed
    wording; any OTHER non-active reason -- e.g. a future
    ``channel_hub.CHANNEL_ORPHANED`` -- still renders instead of
    silently collapsing to a generic "degraded": the constant's own
    name, stripped of its ``CHANNEL_`` prefix and lower-cased, so a new
    reason vocabulary value is visible on the Console the moment it
    exists, with no dashboard change required to show it."""

    if status.active:
        return None
    if status.reason == CHANNEL_CLOSED:
        return f"closed: {status.close_reason}" if status.close_reason else "closed"
    if status.reason == CHANNEL_NEVER_REGISTERED:
        return "never registered"
    fallback = status.reason.removeprefix("CHANNEL_").lower().replace("_", " ")
    return fallback or "degraded"


class DashboardSources:
    """Compose every provider into one frozen snapshot per tick."""

    def __init__(
        self,
        *,
        database: Database,
        registry: ProfileRegistry,
        codex_rate_limits: CodexRateLimitReader | None = None,
        claude_usage_read_text: Callable[[Path], str] = _default_read_text,
        roles: RoleBindingsConfig | None = None,
        settings: Settings | None = None,
        mmdflux_bin: str | None = None,
    ) -> None:
        self._database = database
        self._registry = registry
        # INFRA-258 (slice 2): the injectable setting behind the Graph
        # panel's mmdflux renderer -- `None` (the default) means
        # `collect` reads the mmdflux-binary override fresh every tick instead
        # (see `_graph_renderer`), so a live deployment can still
        # override the binary purely by environment with no code
        # change, while a caller that does have a settings value on
        # hand (or a test) can pin it here explicitly.
        self._mmdflux_bin = mmdflux_bin
        self._usage = UsageAggregator(database)
        self._codex = CodexStatusProvider(codex_rate_limits)
        self._tasks = TaskProvider(database)
        self._capacity = CapacityProvider(database, registry)
        self._claude_usage_cache = ClaudeUsageCacheProvider(
            registry, claude_usage_read_text
        )
        self._resource = ResourceProvider(database)
        self._workers = WorkerProvider(database)
        self._transitions = TransitionProvider(database)
        self._control_attention = ControlAttentionProvider(database)
        # INFRA-215 (neutral-bindings plan Task 2, reporting half):
        # `roles` has no other durable settings source wired into the
        # dashboard yet (no dashboard caller has a `Settings`
        # collaborator) -- it defaults to `None`, which keeps every
        # BatchFact.roles `None` exactly as before this parameter
        # existed. A future caller that does have `Settings` on hand
        # can pass `roles=settings.roles` with no other change.
        self._slot_limits: SlotLimitResolver = (
            lambda project_key: configured_slot_limit(settings, project_key)
        )
        self._batches = BatchProvider(
            database, roles=roles, slot_limits=self._slot_limits
        )
        self._decisions = DecisionsProvider(database)
        # INFRA-254: `settings` is optional for the same reason `roles`
        # is above -- no dashboard caller has a `Settings` collaborator
        # wired in yet. With none supplied, `RolesProvider` falls back
        # to legacy defaults over whatever project keys `collect`
        # already knows about this tick, never raising for its absence.
        self._roles_provider = RolesProvider(
            database,
            settings=settings,
            known_profiles=tuple(profile.alias for profile in registry.profiles),
        )

    def _graph_renderer(self) -> MmdfluxRenderer:
        """One :class:`MmdfluxRenderer` for this whole tick (INFRA-258
        slice 2) -- built fresh every call, never stored on ``self``,
        so nothing about the rendered graph is cached across snapshots;
        every project's :class:`WorkGraphFact` this tick shares this
        one (stateless) renderer instead of shelling out to
        ``shutil.which`` once per project for no reason."""

        return MmdfluxRenderer(binary=self._mmdflux_bin or mmdflux_binary_from_env())

    async def collect(self, now: datetime) -> DashboardSnapshot:
        """Read durable state and return this tick's frozen facts."""

        generated_at = now.isoformat()
        self._usage.advance()
        self._transitions.advance()
        windows_by_alias = dict(self._claude_usage_cache.windows())
        aliases = tuple(profile.alias for profile in self._registry.profiles)
        rows = self._database.execute(
            "SELECT profile_alias, project_key, state, acquired_at, "
            "cooldown_until FROM profile_leases ORDER BY profile_alias",
        ).fetchall()
        leases = tuple(
            ProfileLeaseFact(
                profile_alias=str(row["profile_alias"]),
                project_key=str(row["project_key"]),
                state=str(row["state"]),
                acquired_at=str(row["acquired_at"]),
                cooldown_until=(
                    str(row["cooldown_until"])
                    if row["cooldown_until"] is not None
                    else None
                ),
            )
            for row in rows
        )
        codex = await self._codex.read(generated_at)
        resource = self._resource.resource()
        tasks = self._tasks.tasks()
        idle = self._tasks.idle_notes(resource)
        lanes = self._tasks.lane_cells()
        # Known projects: the union of every project already surfaced by
        # another fact this tick -- never a new query of its own (see
        # BatchProvider).
        project_keys = sorted(
            {task.project_key for task in tasks}
            | {fact.project_key for fact in idle}
            | {lane.project_key for lane in lanes}
        )
        # INFRA-253: one work-graph fact per known project, built from
        # the exact same `graph_snapshot` call a dispatch caller would
        # use -- never a second derivation of readiness/eligibility.
        # `None` (migration 0070 not applied yet) is dropped rather
        # than crashing the tick.
        #
        # INFRA-258 (slice 2): one `MmdfluxRenderer` built once for this
        # whole tick (never cached across ticks -- see `_graph_renderer`)
        # and shared by every project's fact.
        graph_renderer = self._graph_renderer()
        work_graphs = tuple(
            fact
            for fact in (
                _work_graph_fact_or_missing(
                    self._database,
                    project_key,
                    now=now,
                    renderer=graph_renderer,
                    slot_limits=self._slot_limits,
                )
                for project_key in project_keys
            )
            if fact is not None
        )
        roles = self._roles_provider.roles_facts(project_keys, now=now)
        return DashboardSnapshot(
            generated_at=generated_at,
            usage=self._usage.usage_for(aliases),
            leases=leases,
            codex=codex,
            tasks=tasks,
            capacity=self._capacity.capacity(windows_by_alias),
            resource=resource,
            tasks_observed_at=self._tasks.observed_at(),
            workers=self._workers.workers(),
            transitions=self._transitions.transitions(),
            attention_control=self._control_attention.latest(),
            idle=idle,
            lanes=lanes,
            batches=self._batches.batches(project_keys, now=now),
            decisions=self._decisions.collect(),
            work_graphs=work_graphs,
            roles=roles,
        )
