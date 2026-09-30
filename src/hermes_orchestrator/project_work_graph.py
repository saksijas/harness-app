"""Project work graph (INFRA-253).

A durable graph of work per project must cover the approved remaining
roadmap, not only admitted issues. Rather than invent a fourth
identity system, this module reuses the two that already exist --
``admitted_issues`` (issue lanes) and ``subagent_packets`` (work
slices) -- deriving their nodes live on every call to
:func:`build_graph`, and adds durable storage (:class:`WorkGraphStore`,
migration ``0070_project_work_graph.sql``) for the two things that
have nowhere else to live: roadmap nodes for work that is not yet an
issue or a packet, and prerequisite edges.

INFRA-280 (Sol correction 3039b114, packet 3 rework): every
prerequisite edge, issue/roadmap and packet alike, lives in
``work_edges`` now, under the SAME ``kind='prerequisite'`` meaning --
there is no packet-specific ``kind`` -- a packet's dependency used to
be derived live from its own ``depends_on_json`` column, but migration
``0108_packet_dependency_edges.sql`` backfilled every existing packet's
declared dependencies into ``work_edges`` and ``SubagentPackets.create``
writes new ones there directly, in the same transaction as the packet
itself, instead of into the column.
``depends_on_json`` stays on the row only for historical readability;
it is never read by this module.

Two questions are kept deliberately separate throughout:

* **dependency readiness** -- are this node's prerequisites resolved
  and done? -- a pure function of the graph's edges and the states of
  the nodes they point to, independent of capacity; and
* **dispatch eligibility** -- could this node actually be dispatched
  right now? -- dependency readiness plus authorization plus the
  absence of a resource conflict (two dependency-ready packets can
  still collide on a shared resource, a worktree, or an exhausted capacity
  bound).

A node on a prerequisite cycle, or one naming a prerequisite identity
that resolves to nothing in the graph, is never ready -- cycles and
unresolved prerequisites are recorded so a caller can see exactly why,
rather than the node silently vanishing from consideration. Because
:func:`build_graph` is a pure read over durable rows plus an
externally supplied ``now``, the same rows always produce the same
graph -- restart consistency comes for free rather than needing its
own bookkeeping.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.execution_occupancy import (
    ACTIVE_CORRECTION_STATES,
    ACTIVE_EXECUTION_STATES,
    active_workers,
    resolve_slot_limit,
)
from hermes_orchestrator.graph_lifecycle import (
    _COMPOSED_BACKFILL_LIMIT,
    WORKTREE_IDENTITY_LEGACY_PREFIX,
    WORKTREE_IDENTITY_UNPROVABLE,
    WorktreeClaimResolver,
    WorktreeIdentityUnprovable,
    backfill_worktree_identities_in,
    claims_worktree_pending,
    exclusive_claim_overlap,
    format_legacy_worktree_identity,
    is_worktree_claim,
    typed_claim,
    worktree_identities_equal,
)
from hermes_orchestrator.operator_decisions import PRODUCT_DECISION_CATEGORY
from hermes_orchestrator.project_driver import TERMINAL_ISSUE_STATES
from hermes_orchestrator.project_pauses import ProjectPause, read_pause
from hermes_orchestrator.red_run import red_base_folds


def exclusive_claims(claims: Sequence[str]) -> set[str]:
    """Source files describe edit scope; other claims reserve shared resources.

    Issue execution uses its owned worktree. Child execution must likewise use
    an isolated worktree; the worktree claim continues to prevent two writers
    sharing that checkout. File overlap is resolved by agents at integration.
    """
    return {claim for claim in claims if not claim.startswith("file:")}


WORK_NODE_SCHEMA_VERSION = 1

NODE_KINDS = ("issue", "packet", "roadmap")
ROADMAP_STATES = ("planned", "running", "blocked", "done", "cancelled")

#: INFRA-609: why a roadmap node was cancelled (``work_nodes.cancel_reason``).
#: ``obsolete`` -- no longer needed, nothing replaces it; ``duplicate`` --
#: another item carries the same work; ``superseded`` -- a ruling replaced
#: it (with or without a named replacement).
CANCEL_REASONS = ("obsolete", "duplicate", "superseded")

_ISSUE_STATE_MAP = {
    "queued": "planned",
    "dependency_ready": "planned",
    "in_development": "running",
    # INFRA-336 Finding 5: a "review" issue is parked "in review" by the
    # generic ``final_state == "review"`` branch below (the same one
    # packets already use) -- it must not fall through to "unknown issue
    # state review" -> forced "blocked". Reviewed work still HOLDS its
    # resource claims exactly like in_development does; see
    # ``_OCCUPYING_ISSUE_RAW_STATES`` below. INFRA-358: it no longer
    # holds a Builder EXECUTION slot -- that is a separate, narrower
    # predicate (``execution_occupancy``).
    "review": "review",
    "blocked": "blocked",
    "paused": "blocked",
    "done": "done",
}

_PACKET_STATE_MAP = {
    "planned": "planned",
    "reserved": "running",
    "returned": "review",
    "accepted": "done",
    "failed": "cancelled",
    "rejected": "cancelled",
}

# INFRA-253 correction: a packet whose raw state maps to "planned" or
# "review" (packet states ``planned``/``returned``) describes work that
# has not yet started -- it is OBSOLETE, and forced to raw state
# "cancelled" instead, when its parent issue is terminal (mapped by
# ``_ISSUE_STATE_MAP`` to a value in ``_TERMINAL_STATES``) or has no
# ``admitted_issues`` row at all for this project. A "reserved" packet
# (raw state "running") is never touched -- that is a live reservation,
# not unstarted work -- and neither are "accepted"/"failed"/"rejected"
# packets, which already keep their own terminal mapping. See the
# obsolete-packet check in the packet-node loop of :func:`build_graph`.
_OBSOLESCENCE_ELIGIBLE_RAW_STATES = ("planned", "review")

# INFRA-349: human-readable ``admitted_issues`` vocabulary for a parent
# issue's derived raw state, used only in a child packet's parked
# reason ("waiting for parent issue X activation (currently queued)").
_RAW_TO_ISSUE_STATE = {
    raw: admitted
    for admitted, raw in reversed(list(_ISSUE_STATE_MAP.items()))
}

_TERMINAL_STATES = ("done", "cancelled")

#: INFRA-601 correction 62e69fab: the reason prefix for an issue assigned
#: to someone other than the harness operator -- GraphAutoAdmit's skip,
#: and the stored reason ``work-graph linear-reconcile --apply`` parks an
#: already auto-admitted roadmap node ``blocked`` with (see build_graph).
ASSIGNED_ELSEWHERE_PREFIX = "assigned to another person"

# INFRA-313 (slice C): the two durable markers of a reviewer-return
# REWORK packet -- ``lead_outbox.plan_rework_packet_in`` plans it as
# ``rework:<correction_id>`` with a ``resource_note`` prefixed
# ``correction_rework:`` (``lead_outbox.REWORK_PACKET_ID_PREFIX`` /
# ``REWORK_PACKET_KIND``; pinned equal by ``tests/test_lead_outbox.py``).
# Together with "its worktree IS the parent issue's live lease" they
# classify the packet as the parent's own CONTINUATION -- see
# :func:`continuation_lane_identity`. Owned here (not imported from
# ``lead_outbox``) because this module is what every dispatch owner and
# ``packet_admission.reservation_guard_in`` compose; ``lead_outbox``
# imports the graph lazily, never the other way round.
REWORK_PACKET_ID_PREFIX = "rework:"
REWORK_PACKET_NOTE_PREFIX = "correction_rework:"
#: The typed parked-reason prefix a continuation packet carries while
#: ANOTHER packet of its own issue (reserved/returned, or still bound
#: to a live ``lead_children`` execution) occupies the issue lane:
#: visible waiting work, never a cross-executor conflict.
LANE_BUSY_PREFIX = "lane busy with packet "

# INFRA-336 Finding 2: the graph's own final-state vocabulary
# (produced by ``_ISSUE_STATE_MAP``) for "this issue still HOLDS its
# resource claims" -- "in_development" -> "running" and
# "review" -> "review".
#
# INFRA-358 narrowed this to a CLAIM-RETENTION rule only. An issue
# draft in either of these final states keeps its own (and any bound
# roadmap alias's) combined resource claims HELD against every other
# node for its whole lifecycle, not only while it is (literally)
# "running" -- a bound alias's own state stays
# "planned"/"ready"/"blocked" while its executor issue runs, so the
# claim would otherwise vanish the moment review started. INFRA-359:
# it no longer participates in worker-slot accounting at all -- that
# is now purely per-EXECUTION (``execution_occupancy.active_workers``)
# -- a reviewed, held or completed issue keeps its claims and its
# worktree while its own dispatch/eligibility holds or checks no
# worker slot whatsoever.
_OCCUPYING_ISSUE_RAW_STATES = ("running", "review")


def issue_node_id(issue_id: str) -> str:
    return f"issue:{issue_id}"


def packet_node_id(packet_id: str) -> str:
    return f"packet:{packet_id}"


def roadmap_node_id(slug: str) -> str:
    return f"roadmap:{slug}"


# INFRA-274: the fixed vocabulary of reasons ``issue_execution_active``
# can report, so a caller can branch on ``reason`` without string
# matching a free-form message.
ISSUE_ACTIVE = "issue_active"
ISSUE_TERMINAL = "issue_terminal"
ISSUE_UNKNOWN = "issue_unknown"
NODE_TERMINAL = "node_terminal"


@dataclass(frozen=True, slots=True)
class ExecutionIdentity:
    """The result of :func:`issue_execution_active`: whether one issue's
    derived execution identity (``node_id``) is still active, and why."""

    node_id: str
    active: bool
    reason: str


def issue_execution_active(
    database_or_connection: Database | sqlite3.Connection,
    *,
    project_key: str,
    issue_id: str,
) -> ExecutionIdentity:
    """Whether ``issue_id``'s derived execution identity is still active.

    A pure read-only predicate over the derived graph, not a new stored
    fact: it never writes, and it never adds a stored node for a packet
    or child -- only the issue's own derived node id (:func:`issue_node_id`)
    is ever returned.

    ``active`` is ``True`` exactly when BOTH:

    * ``admitted_issues`` has a row for ``(project_key, issue_id)`` whose
      ``state`` is outside :data:`~hermes_orchestrator.project_driver.
      TERMINAL_ISSUE_STATES` (``done``, and the defensively-recognized
      literal ``"cancelled"`` -- see ``project_driver``'s module
      docstring for why: :class:`~hermes_orchestrator.domain.IssueState`
      defines no ``CANCELLED`` member today); and
    * no legacy, manually linked ``work_nodes`` row that references this
      issue is terminal. Explicit evidence bindings close their own scope;
      the issue's existing completion and QA gates retain custody.

    Linkage caveat: ``work_nodes`` (migration ``0070_project_work_graph.sql``,
    the ``issue_id`` column) links a *roadmap* node to an issue -- the
    CHECK constraint on ``work_nodes.kind`` pins every stored row to
    ``kind = 'roadmap'``, so an issue's own derived ``issue:`` node
    (built live from ``admitted_issues`` by :func:`build_graph`) is
    NEVER itself a ``work_nodes`` row. This only ever fires for a
    roadmap node an operator explicitly linked to the issue via
    ``issue_id`` (e.g. through :meth:`WorkGraphStore.link_follow_up_in`);
    an issue with no such linked roadmap node can only be
    ``ISSUE_ACTIVE``/``ISSUE_TERMINAL``/``ISSUE_UNKNOWN``.

    Accepts either a :class:`~hermes_orchestrator.db.Database` or an
    open ``sqlite3.Connection`` (both expose ``.execute``), so a caller
    already holding an open transaction (e.g. composing this alongside
    ``QueueService.admit_in``) can pass that connection directly rather
    than opening a second one.
    """

    node_id = issue_node_id(issue_id)
    issue_row = database_or_connection.execute(
        "SELECT state FROM admitted_issues WHERE project_key = ? AND issue_id = ?",
        (project_key, issue_id),
    ).fetchone()
    if issue_row is None:
        return ExecutionIdentity(node_id=node_id, active=False, reason=ISSUE_UNKNOWN)
    if str(issue_row["state"]) in TERMINAL_ISSUE_STATES:
        return ExecutionIdentity(node_id=node_id, active=False, reason=ISSUE_TERMINAL)

    placeholders = ",".join("?" for _ in _TERMINAL_STATES)
    terminal_node_row = database_or_connection.execute(
        "SELECT 1 FROM work_nodes WHERE project_key = ? AND issue_id = ? "
        f"AND state IN ({placeholders}) AND NOT EXISTS "
        "(SELECT 1 FROM work_node_bindings b "
        "WHERE b.node_id=work_nodes.node_id) LIMIT 1",
        (project_key, issue_id, *_TERMINAL_STATES),
    ).fetchone()
    if terminal_node_row is not None:
        return ExecutionIdentity(node_id=node_id, active=False, reason=NODE_TERMINAL)

    return ExecutionIdentity(node_id=node_id, active=True, reason=ISSUE_ACTIVE)


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _load_json_list(raw: str | None) -> tuple[str, ...] | None:
    """Parse a JSON array column into a tuple, or ``None`` on any
    malformed content -- callers treat ``None`` as "could not derive",
    never raise."""

    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, list) or not all(
        isinstance(item, str) for item in value
    ):
        return None
    return tuple(value)


@dataclass(frozen=True, slots=True)
class WorkNode:
    """One node in the project work graph -- an issue lane, a work
    slice, or a durable roadmap item -- normalized to one shared shape
    regardless of which identity it was derived from."""

    node_id: str
    kind: str
    project_key: str
    issue_id: str | None
    title: str
    deliverable: str | None
    state: str
    authorized: bool
    optional: bool
    owner_role: str | None
    owner_session: str | None
    claims: tuple[str, ...]
    prerequisites: tuple[str, ...]
    dependency_ready: bool
    dispatch_eligible: bool
    parked_reason: str | None
    # INFRA-253 (scheduler dispatch ordering): populated from
    # ``admitted_issues.priority`` for an issue node and from that same
    # column on the packet's parent issue for a packet node -- ``None``
    # (never derived) for a roadmap node, and for either kind when the
    # underlying issue row cannot be found. Lower is more urgent, the
    # same convention ``queue.list_ranked`` already uses.
    priority: int | None = None
    execution_node: str | None = None
    # INFRA-349 (vertical A): the graph-visible parent this node's own
    # ``kind='parent'`` ``work_edges`` row names, e.g. a packet's parent
    # issue node id (``issue:<issue_id>``) -- in this design's own
    # task/subtask vocabulary, a packet is a subtask of its parent issue
    # task. ``None`` when the node has no such edge (every roadmap node
    # today, and any packet a backfill/create has not yet given one).
    # Read-only: never consulted by readiness, eligibility, cycle
    # detection, or claim conflict -- see the parent-edge read in
    # :func:`build_graph`.
    parent_node_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "kind": self.kind,
            "project_key": self.project_key,
            "issue_id": self.issue_id,
            "title": self.title,
            "deliverable": self.deliverable,
            "state": self.state,
            "authorized": self.authorized,
            "optional": self.optional,
            "owner_role": self.owner_role,
            "owner_session": self.owner_session,
            "claims": list(self.claims),
            "prerequisites": list(self.prerequisites),
            "dependency_ready": self.dependency_ready,
            "dispatch_eligible": self.dispatch_eligible,
            "parked_reason": self.parked_reason,
            "priority": self.priority,
            "execution_node": self.execution_node
            or (self.node_id if self.kind != "roadmap" else None),
            "parent_node_id": self.parent_node_id,
        }


@dataclass(frozen=True, slots=True)
class WorkEdge:
    """One directed prerequisite edge: ``from_node`` must be resolved
    (and done) before ``to_node`` is dependency-ready."""

    from_node: str
    to_node: str
    kind: str = "prerequisite"

    def as_dict(self) -> dict[str, Any]:
        return {
            "from_node": self.from_node,
            "to_node": self.to_node,
            "kind": self.kind,
        }


@dataclass(frozen=True, slots=True)
class WorkGraph:
    """One project's work graph as of one point in time.

    ``ready`` is every dependency-ready non-terminal node (whether or
    not it is currently dispatchable); ``eligible`` is the subset of
    ``ready`` that is also authorized and free of a resource conflict.
    ``blocked`` maps every node whose own state is ``"blocked"`` to its
    reason. ``cycles`` and ``unresolved`` record the two ways a node
    can never become dependency-ready; ``unknown`` lists nodes whose
    underlying row could not be derived at all (an unrecognized state
    string, or malformed JSON).
    """

    project_key: str
    as_of: str
    nodes: tuple[WorkNode, ...]
    edges: tuple[WorkEdge, ...]
    ready: tuple[str, ...]
    running: tuple[str, ...]
    eligible: tuple[str, ...]
    blocked: dict[str, str]
    cycles: tuple[tuple[str, ...], ...]
    unresolved: tuple[tuple[str, str], ...]
    unknown: tuple[str, ...]
    #: INFRA-359: the issue ids with AT LEAST ONE active Builder
    #: worker (a live execution attributable to the issue, or a
    #: reserved packet naming it) -- best-effort REPORTING from
    #: :func:`execution_occupancy.active_workers`'s ``issue_ids``,
    #: never a capacity gate: dispatch/eligibility no longer excludes
    #: or refuses an issue by membership here. Carried on the graph so
    #: a UI/API reader sees the same snapshot ``build_graph`` derived
    #: it from. Defaulted so every existing constructor keeps working.
    occupied_execution_slots: tuple[str, ...] = ()
    #: INFRA-359: the total count of active Builder WORKERS project-
    #: wide (:func:`execution_occupancy.active_workers`'s ``count``) --
    #: the number ``scheduler.select_dispatch`` paces new issue picks
    #: against (``execution_slot_limit - active_worker_count``). This
    #: is NOT ``len(occupied_execution_slots)``: several workers can
    #: share one issue, and a live execution that cannot be attributed
    #: to any one issue still counts here even though it appears in no
    #: issue's occupancy.
    active_worker_count: int = 0
    #: INFRA-358 correction b17f2a24 P2: the ONE authoritative effective
    #: Builder slot limit this snapshot was built under, so
    #: ``scheduler.select_dispatch`` and every UI/API reader report the
    #: same cap the commit-time re-proof will enforce.
    execution_slot_limit: int = 0
    #: INFRA-410: the durable operator pause (``project_pauses``) that
    #: was live at THIS snapshot's cut, or ``None`` when the project is
    #: not paused. A paused project is not the same fact as an idle
    #: one, so every reader of this graph -- ``work-graph show``,
    #: ``orientation``, the dashboard and the browser projection -- can say
    #: "paused, for this reason, requested by this actor, since then"
    #: instead of reporting the same emptiness an idle project shows.
    #: When it is set, nothing in this graph is ``dispatch_eligible``
    #: and ``eligible`` is empty (see ``build_graph``), which is what
    #: the dispatch planner, ``lead_wakes.commit_slot_refill`` and
    #: ``packet_admission`` already independently enforce against the
    #: same row -- the graph now AGREES with them rather than reporting
    #: work as dispatchable that no dispatcher would take.
    pause: ProjectPause | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_key": self.project_key,
            "as_of": self.as_of,
            "nodes": [node.as_dict() for node in self.nodes],
            "edges": [edge.as_dict() for edge in self.edges],
            "ready": list(self.ready),
            "running": list(self.running),
            "eligible": list(self.eligible),
            "blocked": dict(self.blocked),
            "cycles": [list(cycle) for cycle in self.cycles],
            "unresolved": [list(pair) for pair in self.unresolved],
            "unknown": list(self.unknown),
            "occupied_execution_slots": list(self.occupied_execution_slots),
            "active_worker_count": self.active_worker_count,
            "execution_slot_limit": self.execution_slot_limit,
            "pause": None if self.pause is None else self.pause.as_dict(),
        }


class WorkEdgeForeignOwner(ValueError):
    """Raised (no write) when a ``work_edges`` endpoint pair is already
    durably owned, under ANY kind, by a project other than the one
    attempting to write to it.

    INFRA-349 (Sol correction 518079a3, packet 2): this is the single
    typed shape every parent-edge writer now shares --
    :meth:`WorkGraphStore.upsert_edge_in`,
    :meth:`hermes_orchestrator.subagent_packets.SubagentPackets.create`,
    :meth:`hermes_orchestrator.subagent_packets.SubagentPackets.backfill_parent_edges`,
    and :func:`hermes_orchestrator.graph_lifecycle.backfill_packet_parent_edges_in`
    -- so a caller that already catches ``ValueError`` for the older,
    pre-packet-2 cross-project refusal keeps working unchanged.
    """

    def __init__(
        self,
        from_node: str,
        to_node: str,
        *,
        existing_project_key: str,
        project_key: str,
    ) -> None:
        self.from_node = from_node
        self.to_node = to_node
        self.existing_project_key = existing_project_key
        self.project_key = project_key
        super().__init__(
            f"work_graph store: edge {from_node!r} -> {to_node!r} "
            f"belongs to project {existing_project_key!r}; refusing "
            f"to move it to {project_key!r}"
        )


# INFRA-399: the shape a work-graph node id has --
# ``<lowercase namespace>:<identifier>``, where the identifier may
# itself be colon-separated.
#
# This is NOT derived from the node-id constructors: :func:`issue_node_id`,
# :func:`packet_node_id` and :func:`roadmap_node_id` are bare f-strings
# over a caller-supplied slug, so they constrain nothing at all -- live
# roadmap slugs are themselves multi-segment paths
# (``roadmap:<project>:<slug>``, and three-colon ids exist). The pattern
# below is instead validated against the LIVE id population (read-only
# shape survey of ``work_nodes.node_id``, ``work_edges.from_node`` /
# ``to_node`` and ``work_node_bindings.node_id``): it matches every
# distinct shape in use EXCEPT the seven damaged endpoint occurrences
# this check exists for. It rejects exactly three things -- whitespace,
# an empty namespace or identifier, and a trailing separator -- and
# nothing else.
#
# Endpoint EXISTENCE is deliberately NOT checked HERE and must not be:
# a ``packet:`` -> ``issue:`` parent edge (migration 0108) legitimately
# names endpoints ``work_nodes`` has never held -- ``work_nodes`` only
# ever holds ``kind = 'roadmap'`` rows (see
# :meth:`WorkGraphStore.link_follow_up_in`) -- and this primitive has
# many callers that never seed a node.
#
# Correction 66f453ee (P2): existence of a ``roadmap:`` endpoint IS
# checked, against ``work_nodes`` for the project, by both writers that
# accept one from a human -- the roadmap importer (INFRA-265) and the
# ``work-graph upsert-edge`` CLI handler -- through the one shared
# predicate ``work_graph_cli.unresolved_roadmap_endpoint``. A dangling
# ``roadmap:`` reference is NOT ordinary; it is the damage this issue
# cleans up. What is left for the shape rule below is whitespace and
# grammar, for every endpoint kind including the ``issue:``/``packet:``
# ids that are exempt from existence forever.
#
# The identifier must both START and END on an alphanumeric. The
# trailing-separator rule is load-bearing, not cosmetic: the second of
# those two endpoints, ``'roadmap:ao-'``, is a truncated slug whose
# identifier is NOT empty (it is ``ao-``), so a "non-empty identifier"
# rule alone lets it straight through. No live id ends in ``.``, ``_``,
# ``-`` or ``:`` (only the one truncated endpoint does), and every id in
# the checked-in roadmap documents ends alphanumeric (proved by
# enumeration in ``tests/test_work_graph_edge_hygiene.py``).
#
# One check, no database read, no new failure mode for any id the
# system actually mints.
#
# Correction 66f453ee (P1): applied with `.fullmatch`, NOT `.match`.
# Python's `$` matches just before a trailing newline, so `.match` with
# an anchored pattern accepted ``'roadmap:ao-393\n'`` -- an unsplit
# shell argument, which is precisely the mistake this check exists to
# catch. `.fullmatch` makes the anchors unnecessary, so they are gone.
_NODE_ID_PATTERN = re.compile(
    r"[a-z][a-z0-9_]*:[A-Za-z0-9](?:[A-Za-z0-9._:-]*[A-Za-z0-9])?"
)

_NODE_ID_SHAPE = (
    "a node id is '<namespace>:<identifier>' -- a lowercase namespace "
    "(roadmap, issue, packet), a colon, then an identifier of letters, "
    "digits, '.', '_', '-' or further ':' segments, which starts and "
    "ends on a letter or digit and contains no whitespace, e.g. "
    "'roadmap:ao-393', 'roadmap:pr2:1all-3046', 'issue:INFRA-399', "
    "'packet:0f3c9a'; quote the value so your shell cannot split it "
    "into two arguments, and check it was not truncated"
)


class MalformedNodeId(ValueError):
    """Raised (no write) when a ``work_edges`` endpoint is not a
    well-formed node id.

    INFRA-399: a ``ValueError`` subclass, like
    :class:`WorkEdgeForeignOwner`, so every caller that already catches
    ``ValueError`` around :meth:`WorkGraphStore.upsert_edge_in` -- the
    CLI handler (exit 2) and the roadmap importer
    (``WorkGraphImportError``) -- keeps working unchanged while the
    refusal is still branchable by type.

    Nothing durable is written when this is raised, and the clearing
    action is in the message itself: re-run with the endpoint quoted or
    corrected. A row that is ALREADY malformed is removed with
    ``work-graph remove-edge``, which deliberately does not run this
    check.
    """

    def __init__(self, node_id: str, *, field: str) -> None:
        self.node_id = node_id
        self.field = field
        super().__init__(
            f"work_graph store: {field} {node_id!r} is not a node id; "
            f"{_NODE_ID_SHAPE}"
        )


def assert_node_id_shape(node_id: str, *, field: str) -> None:
    """Raise :class:`MalformedNodeId` (no write, no read) when
    ``node_id`` is not ``<namespace>:<identifier>``. See
    :data:`_NODE_ID_PATTERN`."""

    if not isinstance(node_id, str) or _NODE_ID_PATTERN.fullmatch(node_id) is None:
        raise MalformedNodeId(node_id, field=field)


def assert_edge_pair_owner_in(
    connection: sqlite3.Connection,
    *,
    from_node: str,
    to_node: str,
    project_key: str,
) -> None:
    """Raise :class:`WorkEdgeForeignOwner` (no write) when an existing
    ``work_edges`` row for this EXACT ``(from_node, to_node)`` endpoint
    pair -- of ANY ``kind`` -- belongs to a project other than
    ``project_key``.

    INFRA-349 (Sol correction 518079a3, packet 2): this is the ONE
    same-transaction ownership proof every work-edge writer shares now.
    It was previously inlined, ad hoc, in
    :meth:`WorkGraphStore.upsert_edge_in` alone (Sol correction
    93638ab7, INFRA-265) -- issue:/packet: node ids are shared grammar
    across projects, so project B could otherwise plant a 'parent' (or
    'prerequisite') row for a pair project A already owns under the
    other kind. Every writer that can create a ``work_edges`` row now
    calls this, on the SAME connection/transaction as its own insert,
    before that insert -- ``upsert_edge_in`` itself,
    ``SubagentPackets.create``'s parent-edge insert, and both parent
    backfills' preflight sweep -- so a foreign sibling is refused
    atomically rather than discovered only by a later reader.

    INFRA-349 (Sol correction 819f87ec, packet 1, Important): this
    proof previously read only ONE row for the pair (``fetchone``), so
    when the endpoint pair already carried rows under more than one
    ``kind`` -- e.g. a caller-owned 'parent' row and a foreign-owned
    'prerequisite' row for the identical ``(from_node, to_node)`` --
    whichever row SQLite happened to return first decided the outcome:
    if that first row happened to belong to the caller, the foreign
    sibling under the OTHER kind was silently accepted as fine. Every
    distinct owner for the pair, across every kind, is now read
    (``SELECT DISTINCT``, never ``fetchone``) and checked against
    ``project_key``; a single foreign owner anywhere in that set
    refuses the whole pair, regardless of insertion order or which row
    the query returns first.

    Must run inside the caller's own ``BEGIN IMMEDIATE`` transaction
    (see ``db.Database.transaction``) so the read is authoritative: no
    concurrent writer can change the owning project out from under it
    between this check and the caller's own write.
    """

    existing_owners = connection.execute(
        "SELECT DISTINCT project_key FROM work_edges "
        "WHERE from_node = ? AND to_node = ? ORDER BY project_key",
        (from_node, to_node),
    ).fetchall()
    for existing_edge in existing_owners:
        existing_project_key = str(existing_edge["project_key"])
        if existing_project_key != project_key:
            raise WorkEdgeForeignOwner(
                from_node,
                to_node,
                existing_project_key=existing_project_key,
                project_key=project_key,
            )


class PacketParentConflict(ValueError):
    """Raised (zero writes) when a packet's durable graph-visible
    parent already differs from the ``issue:<packet.issue_id>`` /
    ``project_key`` pair a caller is about to write.

    INFRA-349 (Sol correction 69e54e2a, packet 2, Important):
    :func:`assert_edge_pair_owner_in`/:class:`WorkEdgeForeignOwner`
    prove ownership only for the EXACT endpoint pair a writer is about
    to insert -- they say nothing about a DIFFERENT ``kind='parent'``
    row already durably pointing ``packet:<id>`` somewhere else (same
    project or foreign). Because ``work_edges_single_parent_idx``
    (migration 0109) allows at most one ``kind='parent'`` row per
    ``from_node``, an ``INSERT OR IGNORE`` racing that constraint is
    silently dropped -- the caller would otherwise report a successful
    insert while the WRONG parent row remains the packet's only
    durable parent. :func:`classify_packet_parent_in` is the shared
    read every parent writer (``SubagentPackets.create``,
    ``SubagentPackets.backfill_parent_edges``,
    ``graph_lifecycle.backfill_packet_parent_edges_in``) now
    preflights with; this is the typed refusal raised when that
    classification is a conflict.
    """

    def __init__(
        self,
        packet_id: str,
        *,
        expected_to_node: str,
        expected_project_key: str,
        actual_to_node: str,
        actual_project_key: str,
    ) -> None:
        self.packet_id = packet_id
        self.expected_to_node = expected_to_node
        self.expected_project_key = expected_project_key
        self.actual_to_node = actual_to_node
        self.actual_project_key = actual_project_key
        super().__init__(
            f"packet {packet_id!r} already has a durable parent fact "
            f"{actual_to_node!r} (project {actual_project_key!r}); "
            f"refusing to also treat {expected_to_node!r} (project "
            f"{expected_project_key!r}) as its parent -- exactly one "
            "graph-visible parent is allowed per packet"
        )


def classify_packet_parent_in(
    connection: sqlite3.Connection,
    *,
    packet_id: str,
    issue_id: str,
    project_key: str,
) -> str:
    """Classify the durable ``kind='parent'`` fact(s) for
    ``packet:<packet_id>`` against the expected
    ``issue:<issue_id>``/``project_key`` pair, reading EVERY such row
    for this ``from_node`` -- not only the expected endpoint pair.

    Returns exactly one of:

    * ``"exact"`` -- a ``kind='parent'`` row already points
      ``packet:<packet_id>`` at ``issue:<issue_id>`` under
      ``project_key``. Idempotent: the caller writes nothing more.
    * ``"missing"`` -- no ``kind='parent'`` row exists for
      ``packet:<packet_id>`` at all. The caller performs a checked
      insert and must see ``rowcount == 1``, raising otherwise (an
      ``INSERT OR IGNORE`` here would silently mask a concurrent
      writer racing the same single-parent index).
    * ``"conflict:<to_node>/<project_key>"`` -- a ``kind='parent'`` row
      exists for ``packet:<packet_id>`` but points somewhere else (a
      different ``to_node``) or is owned by a different project. The
      caller must refuse -- typically by raising
      :class:`PacketParentConflict` -- and write nothing: a
      conflicting parent can never be silently superseded.

    INFRA-349 (Sol correction 69e54e2a, packet 2, Important): this is
    the ONE shared read every parent writer now preflights its own
    insert with, replacing the narrower
    ``assert_edge_pair_owner_in`` proof (which only ever compared the
    EXPECTED endpoint pair against itself, never against a different,
    already-durable parent for the same packet). Must run inside the
    caller's own transaction so the read is authoritative.
    """

    from_node = packet_node_id(packet_id)
    expected_to_node = issue_node_id(issue_id)
    rows = connection.execute(
        "SELECT to_node, project_key FROM work_edges "
        "WHERE from_node = ? AND kind = 'parent'",
        (from_node,),
    ).fetchall()
    if not rows:
        return "missing"
    for row in rows:
        if (
            str(row["to_node"]) == expected_to_node
            and str(row["project_key"]) == project_key
        ):
            return "exact"
    # No row among the existing kind='parent' fact(s) for this packet
    # matches the expected pair -- a conflict. ``work_edges_single_
    # parent_idx`` (migration 0109) allows at most one such row going
    # forward, but a pre-index database could still hold more than
    # one; any one of them already proves the packet's durable parent
    # is not the expected pair, so the first is sufficient to report.
    conflicting = rows[0]
    return f"conflict:{conflicting['to_node']}/{conflicting['project_key']}"


_CONFLICT_PREFIX = "conflict:"


def parse_packet_parent_conflict(classification: str) -> tuple[str, str]:
    """Split a ``"conflict:<to_node>/<project_key>"`` classification
    (as returned by :func:`classify_packet_parent_in`) back into its
    ``(to_node, project_key)`` pair. Raises ``ValueError`` for any
    other classification -- callers only ever call this after checking
    ``classification.startswith("conflict:")``."""

    if not classification.startswith(_CONFLICT_PREFIX):
        raise ValueError(f"not a conflict classification: {classification!r}")
    to_node, _, project_key = classification[len(_CONFLICT_PREFIX) :].rpartition("/")
    return to_node, project_key


class PlanRevisionConflict(ValueError):
    """INFRA-352: a planning write presented a ``plan_revision`` that is no
    longer the node's current one. Raised BEFORE any write, so the caller's
    transaction rolls back with zero rows changed; ``current_revision`` is
    the durable value the caller should resolve against."""

    def __init__(self, node_id: str, *, expected: int, current: int) -> None:
        super().__init__(
            f"stale plan revision for {node_id!r}: expected {expected}, "
            f"current {current}"
        )
        self.node_id = node_id
        self.expected = expected
        self.current = current


#: INFRA-352: the ``work_nodes`` planning columns a planning edit may set
#: through :meth:`WorkGraphStore.update_plan_in`. Progress state, claims,
#: authorization and ownership are deliberately absent -- they have their
#: own owners and never move with a browser text edit.
PLAN_COLUMNS: frozenset[str] = frozenset(
    {"title", "deliverable", "acceptance", "plan_priority", "milestone", "issue_id"}
)


def set_node_state_in(
    connection: sqlite3.Connection,
    events: EventStore,
    node_id: str,
    state: str,
    *,
    reason: str | None,
    expected_state: str | None,
    now: datetime,
    clear_parked_reason: bool = False,
    cancel_reason: str | None = None,
    replaced_by: str | None = None,
) -> None:
    """:meth:`WorkGraphStore.set_state`'s write on the caller's open
    transaction -- the ONE roadmap-node state transition, so a caller
    that must move a node atomically with its own writes (INFRA-500: the
    post-merge CI escalation reopening an issue's node) composes it
    instead of writing ``work_nodes.state`` a second way. Same checks,
    same ``work_graph.node_state`` event, same refusals (``ValueError``
    before any write). ``reason`` is also stored as the node's
    ``parked_reason`` unless ``clear_parked_reason`` (a reopened, running
    node is not parked; the reason stays on the event).

    INFRA-609: a move to ``cancelled`` records ``cancel_reason``
    (:data:`CANCEL_REASONS`, or ``None`` for "not stated") and
    ``replaced_by`` beside it, and stamps ``cancelled_at`` once -- a
    repeated cancel keeps the first stamp (a legacy row's ``updated_at``
    stands in for one it never had). Leaving ``cancelled`` clears all
    three. Releasing the node's outgoing prerequisite links is
    :meth:`WorkGraphStore.release_cancelled_prerequisites_in`, composed by
    :meth:`WorkGraphStore.set_state` on the same transaction.
    """

    if not node_id.startswith("roadmap:"):
        raise ValueError(
            f"work_graph store only holds roadmap nodes, got {node_id!r}"
        )
    if state not in ROADMAP_STATES:
        raise ValueError(f"unknown roadmap state {state!r}")
    _check_cancellation_fields(
        connection,
        node_id=node_id,
        state=state,
        cancel_reason=cancel_reason,
        replaced_by=replaced_by,
    )
    binding = connection.execute(
        "SELECT n.issue_id AS issue_id FROM work_nodes n "
        "JOIN work_node_bindings b USING(node_id) "
        "WHERE n.node_id = ? AND b.execution_node = 'issue:' || n.issue_id",
        (node_id,),
    ).fetchone()
    if binding is not None and binding["issue_id"]:
        issue_id = str(binding["issue_id"])
        issue_row = connection.execute(
            "SELECT state FROM admitted_issues WHERE issue_id = ?",
            (issue_id,),
        ).fetchone()
        if issue_row is not None:
            issue_done = str(issue_row["state"]) == "done"
            if state == "done" and not issue_done:
                raise ValueError(
                    f"{node_id!r} is bound to issue {issue_id!r}, "
                    f"which is not done; complete the issue itself "
                    "(queue-complete, completion-dispose, or the "
                    "review merge flow) instead of forcing the "
                    "bound roadmap node done directly -- it "
                    "completes automatically, in the same "
                    "transaction, once the issue does"
                )
            if state != "done" and issue_done:
                raise ValueError(
                    f"{node_id!r} is bound to issue {issue_id!r}, "
                    f"which is already done; the bound roadmap "
                    f"node cannot be moved to {state!r} manually"
                )
    stamp = now.isoformat()
    cancelled = state == "cancelled"
    if cancelled and expected_state in (None, "cancelled"):
        # INFRA-609: replaying the identical cancellation (same reason
        # text, cancel reason and replacement) writes nothing -- no
        # ``updated_at`` bump, no second ``work_graph.node_state`` event.
        current = connection.execute(
            "SELECT 1 FROM work_nodes WHERE node_id = ? "
            "AND state = 'cancelled' AND parked_reason IS ? "
            "AND cancel_reason IS ? AND replaced_by IS ?",
            (
                node_id,
                None if clear_parked_reason else reason,
                cancel_reason,
                replaced_by,
            ),
        ).fetchone()
        if current is not None:
            return
    cursor = connection.execute(
        "UPDATE work_nodes SET state = ?, parked_reason = ?, "
        "cancel_reason = ?, replaced_by = ?, "
        "cancelled_at = CASE WHEN ? THEN COALESCE(cancelled_at, "
        "CASE WHEN state = 'cancelled' THEN updated_at END, ?) END, "
        "updated_at = ? WHERE node_id = ? "
        "AND (? IS NULL OR state = ?)",
        (
            state,
            None if clear_parked_reason else reason,
            cancel_reason if cancelled else None,
            replaced_by if cancelled else None,
            1 if cancelled else 0,
            stamp,
            stamp,
            node_id,
            expected_state,
            expected_state,
        ),
    )
    if cursor.rowcount != 1:
        if expected_state is not None and connection.execute(
            "SELECT 1 FROM work_nodes WHERE node_id = ?", (node_id,)
        ).fetchone():
            raise ValueError(
                f"{node_id!r} is no longer {expected_state!r}; "
                "left unchanged"
            )
        raise ValueError(f"unknown roadmap node {node_id!r}")
    events.append(
        connection,
        EventInput(
            event_type="work_graph.node_state",
            aggregate_type="work_node",
            aggregate_id=node_id,
            payload={
                "node_id": node_id,
                "state": state,
                "reason": reason,
                **(
                    {"cancel_reason": cancel_reason, "replaced_by": replaced_by}
                    if cancelled
                    else {}
                ),
            },
        ),
    )


def _check_cancellation_fields(
    connection: sqlite3.Connection,
    *,
    node_id: str,
    state: str,
    cancel_reason: str | None,
    replaced_by: str | None,
) -> None:
    """INFRA-609: refuse (``ValueError``, before any write) a cancellation
    record that cannot be acted on. A named replacement must resolve
    inside the cancelled node's own project through
    :func:`resolve_replacement_node` -- the SAME resolver the prerequisite
    release follows -- so set-state never records a replacement the
    release could not move a link onto."""

    if state != "cancelled":
        if cancel_reason is not None or replaced_by is not None:
            raise ValueError(
                "a cancel reason or replacement only applies to state "
                f"'cancelled', not {state!r}"
            )
        return
    if cancel_reason is not None and cancel_reason not in CANCEL_REASONS:
        raise ValueError(
            f"unknown cancel reason {cancel_reason!r}; "
            f"expected one of {', '.join(CANCEL_REASONS)}"
        )
    if replaced_by is None:
        return
    if cancel_reason not in ("duplicate", "superseded"):
        raise ValueError(
            "a replacement needs cancel reason 'duplicate' or 'superseded'; "
            "an obsolete item has nothing replacing it"
        )
    assert_node_id_shape(replaced_by, field="replaced_by")
    if replaced_by == node_id:
        raise ValueError(f"{node_id!r} cannot replace itself")
    owner = connection.execute(
        "SELECT project_key FROM work_nodes WHERE node_id = ?", (node_id,)
    ).fetchone()
    if owner is None:
        raise ValueError(f"unknown roadmap node {node_id!r}")
    project_key = str(owner["project_key"])
    if (
        resolve_replacement_node(connection, replaced_by, project_key=project_key)
        is None
    ):
        raise ValueError(
            f"unknown replacement {replaced_by!r} in project {project_key!r}: "
            "name a roadmap node of this project, an issue: id admitted "
            "to it, or one of its packet: ids"
        )


class WorkGraphStore:
    """Durable roadmap nodes and prerequisite edges.

    Issue and packet nodes are always derived live from their own
    tables -- :meth:`upsert_node` refuses any ``node_id`` that is not
    a ``roadmap:`` id so there is never a second, stale copy of a
    derived node sitting in this store.
    """

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._now = now or _now_utc

    def upsert_node(
        self,
        *,
        node_id: str,
        project_key: str,
        title: str,
        issue_id: str | None = None,
        deliverable: str | None = None,
        authorized: bool = True,
        optional: bool = False,
        state: str = "planned",
        owner_role: str | None = None,
        claims: Sequence[str] = (),
        parked_reason: str | None = None,
    ) -> WorkNode:
        with self._database.transaction() as connection:
            return self.upsert_node_in(
                connection,
                node_id=node_id,
                project_key=project_key,
                title=title,
                issue_id=issue_id,
                deliverable=deliverable,
                authorized=authorized,
                optional=optional,
                state=state,
                owner_role=owner_role,
                claims=claims,
                parked_reason=parked_reason,
            )

    def upsert_node_in(
        self,
        connection: sqlite3.Connection,
        *,
        node_id: str,
        project_key: str,
        title: str,
        issue_id: str | None = None,
        deliverable: str | None = None,
        authorized: bool = True,
        optional: bool = False,
        state: str = "planned",
        owner_role: str | None = None,
        claims: Sequence[str] = (),
        parked_reason: str | None = None,
    ) -> WorkNode:
        """Upsert one roadmap node on ``connection`` without opening a
        transaction -- the caller (:meth:`upsert_node`, or
        ``work_graph_cli.import_roadmap``) owns the transaction boundary
        so this write can be composed with other reads/writes into one
        atomic unit.

        Refuses (``ValueError``, no write) to move an existing node to a
        different project -- the SELECT below runs inside the caller's
        transaction, which for both callers is a ``BEGIN IMMEDIATE`` (see
        ``db.Database.transaction``), so it is authoritative: no other
        writer can change this row out from under the check.

        INFRA-371 correction db630835: ``claims`` are stored in TYPED
        form -- a ``worktree:<ISSUE-ID>`` marker as ``wt:issue:``, a raw
        ``worktree:<path>`` as the stored identity of the lease or
        packet of this project whose path text equals it exactly
        (:class:`hermes_orchestrator.graph_lifecycle.WorktreeClaimResolver`),
        a typed ``wt:`` identity verbatim. A raw path that names no
        provable lease/packet refuses with
        :class:`hermes_orchestrator.graph_lifecycle.WorktreeIdentityUnprovable`
        (a ``ValueError``; reason ``worktree_identity_unprovable``) and
        writes nothing.
        """

        if not node_id.startswith("roadmap:"):
            raise ValueError(
                f"work_graph store only holds roadmap nodes, got {node_id!r}"
            )
        if state not in ROADMAP_STATES:
            raise ValueError(f"unknown roadmap state {state!r}")
        existing_row = connection.execute(
            "SELECT project_key FROM work_nodes WHERE node_id = ?", (node_id,)
        ).fetchone()
        if existing_row is not None:
            existing_project_key = str(existing_row["project_key"])
            if existing_project_key != project_key:
                raise ValueError(
                    f"work_graph store: roadmap node {node_id!r} belongs to "
                    f"project {existing_project_key!r}; refusing to move it "
                    f"to {project_key!r}"
                )
        stamp = self._now().isoformat()
        backfill_worktree_identities_in(
            connection, project_key, limit=_COMPOSED_BACKFILL_LIMIT
        )
        resolver = WorktreeClaimResolver(connection, project_key)
        claims_tuple = tuple(
            dict.fromkeys(resolver.resolve_all_for_write(list(claims), row_id=node_id))
        )
        connection.execute(
            "INSERT INTO work_nodes("
            "node_id, schema_version, project_key, kind, issue_id, "
            "title, deliverable, authorized, optional, state, "
            "owner_role, claims_json, claims_worktree_pending, "
            "parked_reason, cancelled_at, created_at, updated_at) "
            "VALUES (?, ?, ?, 'roadmap', ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?, ?) "
            "ON CONFLICT(node_id) DO UPDATE SET "
            "project_key = excluded.project_key, "
            "issue_id = excluded.issue_id, "
            "title = excluded.title, "
            "deliverable = excluded.deliverable, "
            "authorized = excluded.authorized, "
            "optional = excluded.optional, "
            "state = excluded.state, "
            "owner_role = excluded.owner_role, "
            "claims_json = excluded.claims_json, "
            "claims_worktree_pending = excluded.claims_worktree_pending, "
            "parked_reason = excluded.parked_reason, "
            # INFRA-609: a node an import/upsert moves out of
            # ``cancelled`` carries no cancellation record forward; one
            # it moves INTO ``cancelled`` is stamped now, and one that
            # stays cancelled keeps its first stamp (a legacy row's
            # ``updated_at`` standing in, as in ``set_node_state_in``).
            "cancel_reason = CASE WHEN excluded.state = 'cancelled' "
            "THEN work_nodes.cancel_reason END, "
            "replaced_by = CASE WHEN excluded.state = 'cancelled' "
            "THEN work_nodes.replaced_by END, "
            "cancelled_at = CASE WHEN excluded.state = 'cancelled' "
            "THEN COALESCE(work_nodes.cancelled_at, CASE WHEN "
            "work_nodes.state = 'cancelled' THEN work_nodes.updated_at "
            "END, excluded.cancelled_at) END, "
            # INFRA-352: every upsert of an existing node is a planning
            # write (the importer only writes rows it found changed), so
            # it advances the compare-and-set token a browser edit
            # presents -- an import landing under an open draft turns
            # that draft's save into a visible conflict, never a silent
            # overwrite of the imported text.
            "plan_revision = work_nodes.plan_revision + 1, "
            "updated_at = excluded.updated_at",
            (
                node_id,
                WORK_NODE_SCHEMA_VERSION,
                project_key,
                issue_id,
                title,
                deliverable,
                int(authorized),
                int(optional),
                state,
                owner_role,
                json.dumps(list(claims_tuple)),
                claims_worktree_pending(claims_tuple),
                parked_reason,
                stamp if state == "cancelled" else None,
                stamp,
                stamp,
            ),
        )
        self._events.append(
            connection,
            EventInput(
                event_type="work_graph.node_upserted",
                aggregate_type="work_node",
                aggregate_id=node_id,
                payload={
                    "node_id": node_id,
                    "project_key": project_key,
                    "state": state,
                },
            ),
        )
        return WorkNode(
            node_id=node_id,
            kind="roadmap",
            project_key=project_key,
            issue_id=issue_id,
            title=title,
            deliverable=deliverable,
            state=state,
            authorized=authorized,
            optional=optional,
            owner_role=owner_role,
            owner_session=None,
            claims=claims_tuple,
            prerequisites=(),
            dependency_ready=state == "done",
            dispatch_eligible=False,
            parked_reason=parked_reason,
        )

    def update_plan_in(
        self,
        connection: sqlite3.Connection,
        *,
        node_id: str,
        expected_revision: int,
        fields: Mapping[str, Any],
        reason: str = "edit",
    ) -> int:
        """Compare-and-set planning fields of one roadmap node on the
        caller's connection and return the new ``plan_revision``.

        INFRA-352. ``fields`` may be empty: a parent or prerequisite edit
        still advances the node's revision (its edges are part of its
        plan), so two editors of the same task always see one another.
        The ``UPDATE`` carries ``plan_revision = expected_revision`` in its
        own ``WHERE`` clause -- the authorizing check IS the write, inside
        the caller's ``BEGIN IMMEDIATE`` -- and a miss raises
        :class:`PlanRevisionConflict` (or ``ValueError`` for an unknown
        node) before anything else is written. Appends one
        ``work_graph.node_plan_edited`` event naming the changed columns
        and the new revision, never their free-text values.
        """

        unknown = set(fields) - PLAN_COLUMNS
        if unknown:
            raise ValueError(f"not a planning column: {sorted(unknown)!r}")
        row = connection.execute(
            "SELECT project_key, plan_revision FROM work_nodes WHERE node_id = ?",
            (node_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"unknown roadmap node {node_id!r}")
        current = int(row["plan_revision"])
        if current != expected_revision:
            raise PlanRevisionConflict(
                node_id, expected=expected_revision, current=current
            )
        columns = sorted(fields)
        assignments = "".join(f"{column} = ?, " for column in columns)
        cursor = connection.execute(
            f"UPDATE work_nodes SET {assignments}"
            "plan_revision = plan_revision + 1, updated_at = ? "
            "WHERE node_id = ? AND plan_revision = ?",
            (
                *(fields[column] for column in columns),
                self._now().isoformat(),
                node_id,
                expected_revision,
            ),
        )
        if cursor.rowcount != 1:  # pragma: no cover - serialized by BEGIN IMMEDIATE
            raise PlanRevisionConflict(
                node_id, expected=expected_revision, current=current
            )
        revision = expected_revision + 1
        self._events.append(
            connection,
            EventInput(
                event_type="work_graph.node_plan_edited",
                aggregate_type="work_node",
                aggregate_id=node_id,
                payload={
                    "node_id": node_id,
                    "project_key": str(row["project_key"]),
                    "fields": columns,
                    "reason": reason,
                    "plan_revision": revision,
                },
            ),
        )
        return revision

    def set_state(
        self,
        node_id: str,
        state: str,
        *,
        reason: str | None = None,
        expected_state: str | None = None,
        cancel_reason: str | None = None,
        replaced_by: str | None = None,
    ) -> CancelledPrerequisiteRelease:
        """Manually set one durable roadmap node's state.

        INFRA-609: ``cancel_reason``/``replaced_by`` record why a
        ``cancelled`` node was cancelled and what carries its work now
        (:func:`set_node_state_in`); the returned
        :class:`CancelledPrerequisiteRelease` says which dependants'
        links moved or went (empty for any other state).

        INFRA-540: ``expected_state`` makes the write a compare-and-set --
        the ``UPDATE`` applies only while the stored state still equals it,
        and a miss raises ``ValueError`` with no write, so an automatic
        caller never overwrites a concurrent operator change (a ``blocked``
        hold, say). ``None`` keeps the unconditional operator write.

        INFRA-349: this stays the explicitly documented recovery path for
        a node with NO issue binding (a pure roadmap placeholder, or one
        bound only to a ``verification:<gate_id>`` evidence executor).
        For a node bound to ``issue:<issue_id>``
        (``work_node_bindings.execution_node``), the issue's own durable
        state is now the SOLE authority over whether that node is done --
        :func:`hermes_orchestrator.graph_lifecycle.complete_bound_node_in`
        completes it automatically, in the same transaction as the
        issue's own Done write, through every supported completion path
        (``QueueService.complete``, the post-merge Done transition, a
        residual completion disposition). A request that would leave the
        node DISAGREEING with that authority -- ``done`` while the bound
        issue is not done, or anything else while the bound issue IS done
        -- is refused before any write, with guidance to complete the
        issue itself instead of the node directly.
        """

        with self._database.transaction() as connection:
            set_node_state_in(
                connection,
                self._events,
                node_id,
                state,
                reason=reason,
                expected_state=expected_state,
                now=self._now(),
                cancel_reason=cancel_reason,
                replaced_by=replaced_by,
            )
            # INFRA-609: a cancelled item never blocks live work -- its
            # dependants' links move (duplicate/superseded) or go
            # (obsolete) in the SAME transaction as the cancellation.
            # A node other cancelled nodes name (directly or down their
            # replacement chain) is released with them: naming a
            # replacement for a dead-end node frees every link stuck
            # behind it, in this same transaction.
            if state == "cancelled":
                return self.release_cancelled_prerequisites_in(
                    connection,
                    node_ids=cancelled_nodes_replaced_through(
                        connection, node_id
                    ),
                )
        return CancelledPrerequisiteRelease()

    def upsert_edge(
        self,
        *,
        from_node: str,
        to_node: str,
        project_key: str,
        kind: str = "prerequisite",
    ) -> None:
        with self._database.transaction() as connection:
            self.upsert_edge_in(
                connection,
                from_node=from_node,
                to_node=to_node,
                project_key=project_key,
                kind=kind,
            )

    def upsert_edge_in(
        self,
        connection: sqlite3.Connection,
        *,
        from_node: str,
        to_node: str,
        project_key: str,
        kind: str = "prerequisite",
    ) -> None:
        """Upsert one ``work_edges`` row on ``connection`` without opening
        a transaction -- see :meth:`upsert_node_in`.

        INFRA-349 (Sol correction 518079a3, packet 2): migration 0109
        moved ``work_edges``'s identity from ``(from_node, to_node)`` to
        ``(from_node, to_node, kind)`` so that a 'parent' fact and a
        'prerequisite' fact for the SAME endpoint pair are two
        independent rows -- neither can overwrite, suppress, or be
        reinterpreted as the other. The ``ON CONFLICT`` target below
        follows that same key; a caller upserting the identical
        ``(from_node, to_node, kind)`` triple again only refreshes
        ``project_key``, exactly as before.
        """

        if from_node == to_node:
            raise ValueError(f"a node cannot be its own prerequisite: {from_node!r}")
        # INFRA-399: shape only, beside the self-edge check and before
        # any read or write -- both endpoints must look like node ids
        # the constructors above mint. Zero writes on a refusal.
        assert_node_id_shape(from_node, field="from_node")
        assert_node_id_shape(to_node, field="to_node")
        # Sol correction 93638ab7 (INFRA-265, Important): ownership of an
        # endpoint PAIR is still checked across every kind -- issue:/
        # packet: node ids are shared grammar, so project B could
        # otherwise plant a 'parent' (or 'prerequisite') row for a pair
        # project A already owns under the other kind. Mirror
        # upsert_node_in: read the existing owner, of ANY kind, inside
        # the caller's BEGIN IMMEDIATE transaction and refuse to move
        # it -- this refusal is unchanged by the 0109 identity move.
        #
        # Sol correction 518079a3 (INFRA-349, packet 2): this proof is
        # now the ONE shared ``assert_edge_pair_owner_in`` every
        # work-edge writer calls -- see its own docstring.
        assert_edge_pair_owner_in(
            connection,
            from_node=from_node,
            to_node=to_node,
            project_key=project_key,
        )
        stamp = self._now().isoformat()
        connection.execute(
            "INSERT INTO work_edges("
            "from_node, to_node, project_key, kind, created_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(from_node, to_node, kind) DO UPDATE SET "
            "project_key = excluded.project_key",
            (from_node, to_node, project_key, kind, stamp),
        )
        self._events.append(
            connection,
            EventInput(
                event_type="work_graph.edge_upserted",
                aggregate_type="work_edge",
                # Sol correction 819f87ec (packet 2, Important): ``kind``
                # is now part of the event identity, not only the
                # payload -- a 'parent' and a 'prerequisite' upsert for
                # the IDENTICAL endpoint pair previously shared the same
                # ``aggregate_id``, so replay/orientation scope
                # resolution could not tell which fact an event
                # concerned and neither could alias the other's sibling.
                aggregate_id=f"{from_node}->{to_node}#{kind}",
                payload={
                    "from_node": from_node,
                    "to_node": to_node,
                    "kind": kind,
                    "project_key": project_key,
                },
            ),
        )

    def link_follow_up_in(
        self,
        connection: sqlite3.Connection,
        *,
        project_key: str,
        parent_issue_id: str,
        follow_up_issue_id: str,
        node_id: str,
        title: str,
        deliverable: str | None = None,
        authorized: bool = True,
        optional: bool = False,
        state: str = "planned",
        owner_role: str | None = None,
        claims: Sequence[str] = (),
        parked_reason: str | None = None,
    ) -> WorkNode:
        """Record a follow-up roadmap node for ``follow_up_issue_id``,
        gated on the parent issue's derived node, on the caller's own
        connection.

        INFRA-274: a follow-up issue is never itself a stored node --
        ``work_nodes`` only ever holds ``kind = 'roadmap'`` rows -- so
        this is a thin composition of the two existing ``_in``
        primitives that already exist for exactly this purpose:
        :meth:`upsert_node_in` creates (or updates) a ``roadmap:`` node
        carrying ``issue_id=follow_up_issue_id`` -- the same linkage
        column :func:`issue_execution_active` reads -- and
        :meth:`upsert_edge_in` records the prerequisite edge from the
        parent issue's derived node (:func:`issue_node_id`) to it. No
        new table or schema is introduced; both writes land on
        ``connection`` so a caller can compose this with, e.g., the
        parent issue's own completion write in one atomic transaction.
        """

        node = self.upsert_node_in(
            connection,
            node_id=node_id,
            project_key=project_key,
            title=title,
            issue_id=follow_up_issue_id,
            deliverable=deliverable,
            authorized=authorized,
            optional=optional,
            state=state,
            owner_role=owner_role,
            claims=claims,
            parked_reason=parked_reason,
        )
        self.upsert_edge_in(
            connection,
            from_node=issue_node_id(parent_issue_id),
            to_node=node_id,
            project_key=project_key,
        )
        return node

    def remove_edge(
        self,
        *,
        from_node: str,
        to_node: str,
        kind: str = "prerequisite",
    ) -> None:
        with self._database.transaction() as connection:
            self.remove_edge_in(
                connection,
                from_node=from_node,
                to_node=to_node,
                kind=kind,
            )

    def remove_edge_in(
        self,
        connection: sqlite3.Connection,
        *,
        from_node: str,
        to_node: str,
        kind: str = "prerequisite",
    ) -> None:
        """Remove exactly one ``work_edges`` row -- the EXACT
        ``(from_node, to_node, kind)`` triple -- on ``connection``
        without opening a transaction, see :meth:`upsert_node_in`.

        INFRA-349 (Sol correction 819f87ec, packet 2, Important):
        migration 0109 moved ``work_edges``'s identity from
        ``(from_node, to_node)`` to ``(from_node, to_node, kind)`` so
        that a ``kind='parent'`` fact and a ``kind='prerequisite'``
        fact for the SAME endpoint pair are two independent, coexisting
        rows -- but this method still read and deleted by
        ``(from_node, to_node)`` alone, so removing either one deleted
        BOTH: an ordinary "drop this prerequisite" call could silently
        erase a packet's required parentage (or vice versa). ``kind``
        is now part of both the read and the ``DELETE``'s ``WHERE``
        clause -- exactly one triple is ever affected, its sibling
        (identical endpoints, the OTHER kind) is untouched byte for
        byte, and calling this again for an already-absent exact
        ``(from_node, to_node, kind)`` triple is a no-op: zero rows
        deleted, no event appended, the sibling (if any) still
        untouched.

        ``kind`` defaults to ``"prerequisite"`` so every caller that
        predates this parameter -- an ordinary prerequisite-edge
        removal -- keeps its exact prior behavior unchanged.
        """

        # Read the edge's owning project BEFORE the delete, in this
        # same transaction (Sol correction cfa06077 packet 3), so the
        # removal event still carries the durable scope every
        # project-scoped reader needs -- after the row is gone there is
        # nothing left to resolve it from, and a reader that cannot
        # resolve an event's scope must fail closed (re-read) for EVERY
        # project rather than only the owning one. Scoped to the exact
        # ``kind`` (Sol correction 819f87ec, packet 2) so this never
        # reads the sibling's owner when the two happen to differ.
        owner = connection.execute(
            "SELECT project_key FROM work_edges "
            "WHERE from_node = ? AND to_node = ? AND kind = ?",
            (from_node, to_node, kind),
        ).fetchone()
        cursor = connection.execute(
            "DELETE FROM work_edges WHERE from_node = ? AND to_node = ? "
            "AND kind = ?",
            (from_node, to_node, kind),
        )
        if cursor.rowcount:
            self._events.append(
                connection,
                EventInput(
                    event_type="work_graph.edge_removed",
                    aggregate_type="work_edge",
                    aggregate_id=f"{from_node}->{to_node}#{kind}",
                    payload={
                        "from_node": from_node,
                        "to_node": to_node,
                        "kind": kind,
                        "project_key": (
                            None if owner is None
                            else str(owner["project_key"])
                        ),
                    },
                ),
            )


    def release_cancelled_prerequisites_in(
        self,
        connection: sqlite3.Connection,
        *,
        node_ids: Sequence[str] | None = None,
    ) -> CancelledPrerequisiteRelease:
        """INFRA-609: make sure no cancelled roadmap node is still a
        prerequisite of anything, on the caller's open transaction.

        Every ``kind='prerequisite'`` edge FROM a cancelled roadmap node
        (only ``node_ids``, when given) is handled by the node's recorded
        (or inferred, :func:`cancellation_records`) reason:

        * ``duplicate``/``superseded`` with a replacement: the link moves
          onto the first LIVE node down the replacement chain (a
          replacement that is itself cancelled is followed to its own
          replacement), through :meth:`upsert_edge_in` then
          :meth:`remove_edge_in` -- the same two writers and events as
          ``upsert-edge``/``remove-edge``. When the dependant IS that
          replacement the link is simply removed.
        * ``obsolete``: the link is removed.
        * ``duplicate``/``superseded`` naming no replacement, a
          replacement chain that ends at a cancelled node with no
          replacement or at a node that does not exist, or a cycle -- or
          a moved link another project already owns -- is reported
          ``unresolved`` (with the command that clears it) and left
          exactly as found: the dependant stays gated until a live
          replacement is named.

        One ``work_graph.cancelled_prerequisite_released`` event per
        moved or removed link records why. Replay is a no-op: once
        released, a cancelled node has no outgoing prerequisite link left
        to find, so a second call writes nothing (an ``unresolved`` link
        is reported again, still unwritten).
        """

        sql = (
            "SELECT e.from_node AS from_node, e.to_node AS to_node, "
            "e.project_key AS project_key FROM work_edges e "
            "JOIN work_nodes n ON n.node_id = e.from_node "
            "WHERE n.state = 'cancelled' AND e.kind = 'prerequisite'"
        )
        params: tuple[str, ...] = ()
        if node_ids is not None:
            sql += f" AND e.from_node IN ({','.join('?' for _ in node_ids)})"
            params = tuple(node_ids)
        edges = connection.execute(
            sql + " ORDER BY e.from_node, e.to_node", params
        ).fetchall()
        if not edges:
            return CancelledPrerequisiteRelease()
        records = cancellation_records(connection)
        moved: list[ReleasedLink] = []
        removed: list[ReleasedLink] = []
        unresolved: list[ReleasedLink] = []
        for edge in edges:
            cancelled_node = str(edge["from_node"])
            dependant = str(edge["to_node"])
            record = records[cancelled_node]
            target: str | None = None
            note: str | None = None
            project_key = str(edge["project_key"])
            if record.reason != "obsolete":
                if record.replaced_by is None:
                    unresolved.append(
                        ReleasedLink(
                            cancelled_node, dependant, record.reason, None,
                            "no replacement recorded",
                            _replacement_fix(records, project_key, cancelled_node),
                        )
                    )
                    continue
                target, note, stuck = resolve_live_replacement(
                    connection, records, cancelled_node
                )
                if stuck is not None:
                    unresolved.append(
                        ReleasedLink(
                            cancelled_node, dependant, record.reason, None, note,
                            _replacement_fix(records, project_key, stuck),
                        )
                    )
                    continue
            if target is not None and target != dependant:
                if _prerequisite_path_exists(
                    connection, start=dependant, goal=target
                ):
                    unresolved.append(
                        ReleasedLink(
                            cancelled_node, dependant, record.reason, target,
                            f"moving the link onto {target} would make a "
                            f"cycle: {dependant} is already upstream of it",
                            _remove_edge_fix(
                                project_key, cancelled_node, dependant
                            ),
                        )
                    )
                    continue
                try:
                    self.upsert_edge_in(
                        connection,
                        from_node=target,
                        to_node=dependant,
                        project_key=project_key,
                    )
                except ValueError as error:
                    # WorkEdgeForeignOwner/MalformedNodeId: raised before
                    # the insert, so nothing of this link was written.
                    unresolved.append(
                        ReleasedLink(
                            cancelled_node, dependant, record.reason, target,
                            str(error),
                            _remove_edge_fix(
                                project_key, cancelled_node, dependant
                            ),
                        )
                    )
                    continue
            self.remove_edge_in(
                connection, from_node=cancelled_node, to_node=dependant
            )
            link = ReleasedLink(
                cancelled_node, dependant, record.reason, target, note
            )
            action = "moved" if target is not None and target != dependant else (
                "removed"
            )
            (moved if action == "moved" else removed).append(link)
            self._events.append(
                connection,
                EventInput(
                    event_type=RELEASE_EVENT,
                    aggregate_type="work_edge",
                    aggregate_id=_release_aggregate_id(cancelled_node, dependant),
                    payload={"action": action, **link.as_dict()},
                ),
            )
        return CancelledPrerequisiteRelease(
            moved=tuple(moved), removed=tuple(removed), unresolved=tuple(unresolved)
        )


@dataclass(frozen=True, slots=True)
class CancellationRecord:
    """INFRA-609: one cancelled roadmap node's cancellation, as the
    Cancelled section and the prerequisite release read it.

    ``reason_recorded`` is ``False`` for a node cancelled before
    ``work_nodes.cancel_reason`` existed (or by a writer that stated
    none): ``reason`` and ``replaced_by`` are then read from its
    ``parked_reason`` text by :func:`_infer_cancellation`.
    """

    node_id: str
    project_key: str
    issue_id: str | None
    title: str
    reason: str
    reason_recorded: bool
    replaced_by: str | None
    cancelled_at: str
    note: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "project_key": self.project_key,
            "issue_id": self.issue_id,
            "title": self.title,
            "reason": self.reason,
            "reason_recorded": self.reason_recorded,
            "replaced_by": self.replaced_by,
            "cancelled_at": self.cancelled_at,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class ReleasedLink:
    """One prerequisite link from a cancelled node to a dependant, and
    what the release did with it (``replacement`` is where it moved)."""

    cancelled_node: str
    dependant: str
    reason: str
    replacement: str | None
    note: str | None
    #: For an ``unresolved`` link: the exact command that clears it.
    fix: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "cancelled_node": self.cancelled_node,
            "dependant": self.dependant,
            "reason": self.reason,
            "replacement": self.replacement,
            "note": self.note,
            "fix": self.fix,
        }


@dataclass(frozen=True, slots=True)
class CancelledPrerequisiteRelease:
    """What :meth:`WorkGraphStore.release_cancelled_prerequisites_in` did."""

    moved: tuple[ReleasedLink, ...] = ()
    removed: tuple[ReleasedLink, ...] = ()
    unresolved: tuple[ReleasedLink, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.moved or self.removed or self.unresolved)

    def as_dict(self) -> dict[str, Any]:
        return {
            "moved": [link.as_dict() for link in self.moved],
            "removed": [link.as_dict() for link in self.removed],
            "unresolved": [link.as_dict() for link in self.unresolved],
        }


#: A replacement named in a legacy cancellation note: "Duplicate of
#: 1ALL-3152", "folded into 1ALL-3149", "replaced by roadmap:ao-439".
#: The phrase is case-insensitive; the named id is not. A bare id must
#: look like a real issue key (upper-case letters and digits with at
#: least one letter, a dash, a number), so a date ("superseded by
#: 2026-09-20 ruling") or prose ("replaced by utf-8 plan") names nothing.
_NOTE_REPLACEMENT = re.compile(
    r"\b(?i:duplicate of|folded into|replaced by|superseded by)\s+"
    r"((?:roadmap|issue|packet):[^\s,;()]+|[0-9]*[A-Z][A-Z0-9]*-[0-9]+)"
    r"(?![\w-])"
)

#: A negation directly before a reason word: "not a duplicate", "no
#: longer superseded", "isn't a duplicate of ...".
_NEGATED = re.compile(r"\b(?:not|no|never|isn't|wasn't)(?:\s+an?)?\s+$")

_DUPLICATE_WORDS = re.compile(r"\bduplicate")
_SUPERSEDED_WORDS = re.compile(r"\b(?:supersed|folded into|replaced by)")


def _affirmed(pattern: re.Pattern[str], text: str) -> re.Match[str] | None:
    """The first match of ``pattern`` in ``text`` not directly negated."""

    for match in pattern.finditer(text):
        if _NEGATED.search(text[max(0, match.start() - 16) : match.start()]):
            continue
        return match
    return None


def _infer_cancellation(note: str | None) -> tuple[str, str | None]:
    """``(reason, named replacement)`` from a legacy cancellation note --
    only for a row with no recorded ``cancel_reason``. A negated phrase
    ("not a duplicate, dropped") infers nothing."""

    text = note or ""
    lowered = text.lower()
    if _affirmed(_DUPLICATE_WORDS, lowered):
        reason = "duplicate"
    elif _affirmed(_SUPERSEDED_WORDS, lowered):
        reason = "superseded"
    else:
        return "obsolete", None
    match = _affirmed(_NOTE_REPLACEMENT, text)
    if match is None:
        return reason, None
    return reason, match.group(1).rstrip(".")


def cancellation_reason_for_linear_status(status: str) -> str:
    """INFRA-609: the cancel reason a Linear terminal status implies --
    ``Duplicate`` is a duplicate, every other cancellation is obsolete."""

    return "duplicate" if status == "Duplicate" else "obsolete"


def linear_cancellation(
    reader: Any,
    *,
    node_id: str,
    project_key: str,
    status: str,
    duplicate_of: str | None,
) -> tuple[str, str | None]:
    """INFRA-609: ``(cancel_reason, replaced_by)`` for a node whose Linear
    issue closed as ``status`` -- the ONE mapping GraphAutoAdmit's cancel
    marking and ``linear-reconcile --apply`` share. A ``Duplicate`` whose
    Linear duplicate relation names an issue that resolves in
    ``project_key`` (:func:`resolve_replacement_node`: its roadmap node,
    else its admitted ``issue:`` node) is replaced by that node, so the
    release moves the dependants' links onto it; no relation, or one that
    does not resolve, keeps ``replaced_by=None`` -- the links stay gated
    and are reported with their clearing command. A pure read."""

    reason = cancellation_reason_for_linear_status(status)
    if reason != "duplicate" or not duplicate_of:
        return reason, None
    target = resolve_replacement_node(reader, duplicate_of, project_key=project_key)
    return reason, (None if target == node_id else target)


def cancellation_records(
    reader: Any, project_key: str | None = None
) -> dict[str, CancellationRecord]:
    """INFRA-609: every cancelled roadmap node (in ``project_key``, or in
    every project), keyed by node id. A pure read."""

    sql = (
        "SELECT node_id, project_key, issue_id, title, parked_reason, "
        "cancel_reason, replaced_by, cancelled_at, updated_at "
        "FROM work_nodes WHERE state = 'cancelled'"
    )
    params: tuple[str, ...] = ()
    if project_key is not None:
        sql += " AND project_key = ?"
        params = (project_key,)
    records: dict[str, CancellationRecord] = {}
    for row in reader.execute(sql, params).fetchall():
        note = row["parked_reason"]
        recorded = row["cancel_reason"]
        if recorded is not None:
            reason, replaced_by = str(recorded), row["replaced_by"]
        else:
            reason, replaced_by = _infer_cancellation(note)
        records[str(row["node_id"])] = CancellationRecord(
            node_id=str(row["node_id"]),
            project_key=str(row["project_key"]),
            issue_id=(str(row["issue_id"]) if row["issue_id"] else None),
            title=str(row["title"]),
            reason=reason,
            reason_recorded=recorded is not None,
            replaced_by=(str(replaced_by) if replaced_by else None),
            cancelled_at=str(row["cancelled_at"] or row["updated_at"]),
            note=(str(note) if note else None),
        )
    return records


def _prerequisite_path_exists(
    reader: Any, *, start: str, goal: str
) -> bool:
    """Whether ``goal`` is reachable from ``start`` along stored
    prerequisite edges (``from_node`` -> ``to_node``)."""

    row = reader.execute(
        "WITH RECURSIVE reach(node) AS (SELECT ? UNION "
        "SELECT e.to_node FROM work_edges e JOIN reach r "
        "ON e.from_node = r.node WHERE e.kind = 'prerequisite') "
        "SELECT 1 FROM reach WHERE node = ? LIMIT 1",
        (start, goal),
    ).fetchone()
    return row is not None


def resolve_replacement_node(
    reader: Any, named: str, *, project_key: str
) -> str | None:
    """The graph node a named replacement means, resolved inside
    ``project_key`` only -- the ONE resolver shared by set-state's
    validation (:func:`_check_cancellation_fields`) and the prerequisite
    release (:func:`resolve_live_replacement`):

    * ``roadmap:`` -- that node, when it exists in ``project_key``;
    * ``issue:X`` -- as-is, when ``X`` is an admitted issue of
      ``project_key`` (``queue.supersession_refusal_in``'s test);
    * ``packet:P`` -- as-is, when ``P`` is a packet of ``project_key``;
    * a bare issue id -- its roadmap node in ``project_key`` (a live one
      first), else its ``issue:`` node when admitted there.

    ``None`` for anything else (another project's node, an unknown id,
    an unknown namespace) -- the link is then reported unresolved, never
    moved onto a node that does not exist in the dependant's graph."""

    if named.startswith("roadmap:"):
        row = reader.execute(
            "SELECT 1 FROM work_nodes WHERE node_id = ? AND project_key = ?",
            (named, project_key),
        ).fetchone()
        return named if row is not None else None
    if named.startswith("issue:"):
        row = reader.execute(
            "SELECT 1 FROM admitted_issues WHERE issue_id = ? AND project_key = ?",
            (named.removeprefix("issue:"), project_key),
        ).fetchone()
        return named if row is not None else None
    if named.startswith("packet:"):
        row = reader.execute(
            "SELECT 1 FROM subagent_packets WHERE packet_id = ? "
            "AND project_key = ?",
            (named.removeprefix("packet:"), project_key),
        ).fetchone()
        return named if row is not None else None
    if ":" in named:
        return None
    row = reader.execute(
        "SELECT node_id FROM work_nodes WHERE project_key = ? AND issue_id = ? "
        "ORDER BY state = 'cancelled', node_id LIMIT 1",
        (project_key, named),
    ).fetchone()
    if row is not None:
        return str(row["node_id"])
    admitted = reader.execute(
        "SELECT 1 FROM admitted_issues WHERE issue_id = ? AND project_key = ?",
        (named, project_key),
    ).fetchone()
    return issue_node_id(named) if admitted is not None else None


def _derived_cancellation(
    reader: Any, node_id: str, *, project_key: str
) -> str | None:
    """Why a derived ``issue:``/``packet:`` node projects as ``cancelled``
    in :func:`build_graph` (``None`` when it does not): a failed/rejected
    packet (:data:`_PACKET_STATE_MAP`), or an unstarted packet whose
    parent issue is terminal or not admitted (INFRA-253). An issue never
    projects as cancelled today; its mapping is read the same way so a
    future terminal issue state is covered. A pure read."""

    if node_id.startswith("issue:"):
        row = reader.execute(
            "SELECT state FROM admitted_issues WHERE issue_id = ? "
            "AND project_key = ?",
            (node_id.removeprefix("issue:"), project_key),
        ).fetchone()
        if row is not None and _ISSUE_STATE_MAP.get(str(row["state"])) == "cancelled":
            return f"issue {node_id} is cancelled"
        return None
    if not node_id.startswith("packet:"):
        return None
    row = reader.execute(
        "SELECT p.state AS state, p.issue_id AS issue_id, i.state AS issue_state "
        "FROM subagent_packets p LEFT JOIN admitted_issues i "
        "ON i.issue_id = p.issue_id AND i.project_key = p.project_key "
        "WHERE p.packet_id = ? AND p.project_key = ?",
        (node_id.removeprefix("packet:"), project_key),
    ).fetchone()
    if row is None:
        return None
    raw_state = _PACKET_STATE_MAP.get(str(row["state"]))
    if raw_state == "cancelled":
        return f"packet {node_id} is {row['state']}"
    if raw_state in _OBSOLESCENCE_ELIGIBLE_RAW_STATES:
        issue = row["issue_id"]
        if row["issue_state"] is None:
            return f"packet {node_id} is obsolete: issue {issue} is not admitted"
        if _ISSUE_STATE_MAP.get(str(row["issue_state"])) in _TERMINAL_STATES:
            return f"packet {node_id} is obsolete: issue {issue} is done"
    return None


def resolve_live_replacement(
    reader: Any,
    records: Mapping[str, CancellationRecord],
    node_id: str,
) -> tuple[str | None, str | None, str | None]:
    """``(live replacement, note, None)`` for cancelled ``node_id``,
    following a replacement that is itself cancelled to its own
    replacement; or ``(None, why, stuck)`` when the chain ends at a
    cancelled node with no replacement, a node that does not resolve in
    the project (:func:`resolve_replacement_node`), a derived ``issue:``/
    ``packet:`` node that projects as cancelled, or loops -- ``stuck``
    is the cancelled node whose ``replaced_by`` must be (re)named to
    clear it."""

    seen = {node_id}
    path: list[str] = []
    current = records[node_id]
    while True:
        if current.replaced_by is None:
            return None, (
                f"replacement {current.node_id} is cancelled with no "
                "replacement of its own"
            ), current.node_id
        target = resolve_replacement_node(
            reader, current.replaced_by, project_key=current.project_key
        )
        if target is None:
            return (
                None,
                f"replacement {current.replaced_by} is not a known node",
                current.node_id,
            )
        if target in seen:
            return (
                None,
                f"replacement chain loops back to {target}",
                current.node_id,
            )
        following = records.get(target)
        if following is None:
            derived = _derived_cancellation(
                reader, target, project_key=current.project_key
            )
            if derived is not None:
                # A derived node projected ``cancelled`` gates nothing
                # live either; moving the link onto it would hide the
                # stuck dependant, so the link stays and is reported.
                return (
                    None,
                    f"replacement {derived} (cancelled)",
                    current.node_id,
                )
            return target, (f"via {' -> '.join(path)}" if path else None), None
        seen.add(target)
        path.append(target)
        current = following


def cancelled_nodes_replaced_through(reader: Any, node_id: str) -> tuple[str, ...]:
    """INFRA-609: ``node_id`` plus every cancelled node whose replacement
    chain passes through it -- the nodes whose links a (re)cancellation
    of ``node_id`` can now release. A pure read."""

    records = cancellation_records(reader)
    through = [node_id]
    for start, record in sorted(records.items()):
        if start == node_id:
            continue
        seen = {start}
        current: CancellationRecord | None = record
        while current is not None and current.replaced_by is not None:
            target = resolve_replacement_node(
                reader, current.replaced_by, project_key=current.project_key
            )
            if target is None or target in seen:
                break
            if target == node_id:
                through.append(start)
                break
            seen.add(target)
            current = records.get(target)
    return tuple(through)


#: The launcher name a fix-it hint is printed with (``pyproject.toml``).
_LAUNCHER = "harness"


def _replacement_fix(
    records: Mapping[str, CancellationRecord],
    project_key: str,
    stuck: str,
) -> str:
    """The exact command that names a live replacement for ``stuck``,
    the cancelled node at the dead end of a replacement chain."""

    reason = records[stuck].reason
    if reason not in ("duplicate", "superseded"):
        reason = "superseded"
    return (
        f"{_LAUNCHER} work-graph set-state --project {project_key} "
        f"--node-id {stuck} --state cancelled --cancel-reason {reason} "
        "--replaced-by <live-node-id>"
    )


#: INFRA-609: journalled once per prerequisite link a cancellation
#: moved or removed (:meth:`WorkGraphStore.release_cancelled_prerequisites_in`).
RELEASE_EVENT = "work_graph.cancelled_prerequisite_released"


def _release_aggregate_id(cancelled_node: str, dependant: str) -> str:
    return f"{cancelled_node}->{dependant}#prerequisite"


def released_from_cancelled_in(
    reader: Any, *, from_node: str, to_node: str
) -> bool:
    """INFRA-609: ``from_node`` is a cancelled roadmap node and its
    prerequisite link to ``to_node`` was already released
    (:data:`RELEASE_EVENT`). Re-adding that link -- ``work-graph import``
    replaying an old plan document -- would only have the next tick
    release it again, so the importer skips it. A pure read."""

    row = reader.execute(
        "SELECT 1 FROM work_nodes WHERE node_id = ? AND state = 'cancelled' "
        "AND EXISTS (SELECT 1 FROM events WHERE event_type = ? "
        "AND aggregate_id = ?)",
        (from_node, RELEASE_EVENT, _release_aggregate_id(from_node, to_node)),
    ).fetchone()
    return row is not None


def cancelled_source_refusal_in(
    reader: Any, *, from_node: str, project_key: str
) -> str | None:
    """INFRA-609: why ``work-graph upsert-edge`` refuses a prerequisite
    link FROM ``from_node`` (``None`` when it does not): a cancelled
    node gates nothing, and the next tick would release the link."""

    row = reader.execute(
        "SELECT 1 FROM work_nodes WHERE node_id = ? AND state = 'cancelled'",
        (from_node,),
    ).fetchone()
    if row is None:
        return None
    return (
        f"{from_node} is cancelled, so it gates nothing and the next "
        "reconcile would release this link; reopen it first "
        f"({_LAUNCHER} work-graph set-state --project {project_key} "
        f"--node-id {from_node} --state planned) or link from its "
        "live replacement"
    )


@dataclass(frozen=True, slots=True)
class ReleasedLinkRecord:
    """One :data:`RELEASE_EVENT` for a link still absent from the graph."""

    event_id: str
    cancelled_node: str
    dependant: str
    action: str
    replacement: str | None


def released_links_of(reader: Any, node_id: str) -> tuple[ReleasedLinkRecord, ...]:
    """INFRA-609: the prerequisite links ``node_id``'s cancellation
    released that are not back in the graph, oldest first -- what a
    reopen prints as guidance (links are never restored automatically).
    A pure read over the ``(event_type, aggregate_id)`` index."""

    rows = reader.execute(
        "SELECT event_id, payload_json FROM events WHERE event_type = ? "
        "AND aggregate_id > ? AND aggregate_id < ? ORDER BY sequence",
        # Every aggregate id "<node_id>->..." sorts between these two:
        # '?' is the character right after '>'.
        (RELEASE_EVENT, f"{node_id}->", f"{node_id}-?"),
    ).fetchall()
    latest: dict[str, ReleasedLinkRecord] = {}
    for row in rows:
        payload = json.loads(row["payload_json"])
        if payload.get("cancelled_node") != node_id:
            continue
        dependant = str(payload["dependant"])
        latest[dependant] = ReleasedLinkRecord(
            event_id=str(row["event_id"]),
            cancelled_node=node_id,
            dependant=dependant,
            action=str(payload.get("action")),
            replacement=payload.get("replacement"),
        )
    return tuple(
        record
        for record in latest.values()
        if reader.execute(
            "SELECT 1 FROM work_edges WHERE from_node = ? AND to_node = ? "
            "AND kind = 'prerequisite'",
            (node_id, record.dependant),
        ).fetchone()
        is None
    )


def reopen_guidance(
    records: Sequence[ReleasedLinkRecord], *, project_key: str
) -> list[str]:
    """The lines ``work-graph set-state`` prints when it reopens a node
    whose cancellation released ``records``."""

    if not records:
        return []
    node_id = records[0].cancelled_node
    lines = [
        f"note: cancelling {node_id} released {len(records)} prerequisite "
        f"link(s) ({RELEASE_EVENT} events "
        + ", ".join(record.event_id for record in records)
        + "); reopening does not restore them. To restore one:"
    ]
    for record in records:
        lines.append(
            f"  {_LAUNCHER} work-graph upsert-edge --project {project_key} "
            f"--from {node_id} --to {record.dependant}"
            + (
                f"  (it was moved onto {record.replacement})"
                if record.action == "moved" and record.replacement
                else ""
            )
        )
    return lines


def _remove_edge_fix(project_key: str, from_node: str, to_node: str) -> str:
    """The exact command that drops a link the release cannot move."""

    return (
        f"{_LAUNCHER} work-graph remove-edge --project {project_key} "
        f"--from {from_node} --to {to_node}"
    )


@dataclass
class _NodeDraft:
    """Mutable scratch state for one node while :func:`build_graph`
    works out readiness and eligibility; never exposed to callers."""

    node_id: str
    kind: str
    project_key: str
    issue_id: str | None
    title: str
    deliverable: str | None
    raw_state: str
    authorized: bool
    optional: bool
    owner_role: str | None
    owner_session: str | None
    claims: tuple[str, ...]
    prerequisites: tuple[str, ...] = ()
    unknown_reason: str | None = None
    # Packet-only bookkeeping, used for conflict detection.
    allowed_files: tuple[str, ...] = ()
    worktree: str | None = None
    #: INFRA-313 (slice C): the packet's stored ``resource_note`` -- one
    #: of the three continuation markers (:func:`continuation_lane_identity`).
    resource_note: str | None = None
    final_state: str = ""
    dependency_ready: bool = False
    dispatch_eligible: bool = False
    parked_reason: str | None = None
    stored_parked_reason: str | None = None
    priority: int | None = None


def _tarjan_sccs(adjacency: dict[str, list[str]]) -> list[list[str]]:
    """Strongly connected components of ``adjacency`` (Tarjan's
    algorithm), in an order that does not matter -- callers sort the
    result themselves for determinism."""

    index_of: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: dict[str, bool] = {}
    stack: list[str] = []
    counter = [0]
    components: list[list[str]] = []

    def strongconnect(v: str) -> None:
        index_of[v] = counter[0]
        lowlink[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on_stack[v] = True

        for w in adjacency.get(v, ()):
            if w not in index_of:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif on_stack.get(w):
                lowlink[v] = min(lowlink[v], index_of[w])

        if lowlink[v] == index_of[v]:
            component = []
            while True:
                w = stack.pop()
                on_stack[w] = False
                component.append(w)
                if w == v:
                    break
            components.append(component)

    for node_id in adjacency:
        if node_id not in index_of:
            strongconnect(node_id)
    return components


def _find_packet_conflict(
    draft: _NodeDraft, claim_holding_packets: list[_NodeDraft]
) -> str | None:
    """Only a shared physical worktree serializes source-edit packets.

    File scope remains enforced at settlement; agents in separate worktrees
    resolve overlapping edits during integration. ``draft.worktree``/
    ``other.worktree`` are the packets' stored TYPED identities
    (``subagent_packets.worktree_identity``, INFRA-371 correction
    db630835), compared with :func:`hermes_orchestrator.graph_lifecycle.
    worktree_identities_equal` -- two aliases of one real checkout
    carry the identical ``wt:phys:`` identity from the write boundary
    on, so they compare equal here whether or not either alias still
    exists on disk. A ``wt:legacy:`` identity on either side parks the
    draft typed (``worktree_identity_unprovable``) instead of deciding.
    """
    if draft.worktree is None:
        return None
    if draft.worktree.startswith(WORKTREE_IDENTITY_LEGACY_PREFIX):
        return (
            f"{WORKTREE_IDENTITY_UNPROVABLE}: this packet's own worktree "
            f"identity {draft.worktree} is unprovable"
        )
    others = sorted(claim_holding_packets, key=lambda other: other.node_id)
    for other in others:
        if other.worktree is None or other.node_id == draft.node_id:
            continue
        pid = other.node_id.split(":", 1)[1]
        try:
            same = worktree_identities_equal(draft.worktree, other.worktree)
        except WorktreeIdentityUnprovable:
            return (
                f"{WORKTREE_IDENTITY_UNPROVABLE}: running packet {pid[:8]} "
                f"holds unprovable worktree identity {other.worktree}"
            )
        if same:
            return f"worktree conflict with running packet {pid[:8]}"
    return None


def _shared_exclusive_claims(
    draft: _NodeDraft, other: _NodeDraft
) -> tuple[list[str], str | None]:
    """The exclusive claims ``draft`` shares with ``other`` (sorted), or
    a typed ``worktree_identity_unprovable`` parked reason when that
    comparison cannot honestly be decided -- see
    :func:`hermes_orchestrator.graph_lifecycle.exclusive_claim_overlap`."""

    try:
        shared = sorted(
            exclusive_claim_overlap(
                exclusive_claims(draft.claims), exclusive_claims(other.claims)
            )
        )
    except WorktreeIdentityUnprovable as error:
        return [], f"{WORKTREE_IDENTITY_UNPROVABLE}: {error} (vs {other.node_id})"
    return shared, None


def continuation_lane_identity(
    *,
    packet_id: str,
    resource_note: str | None,
    worktree_identity: str | None,
    lane_identities: Sequence[str],
    correction_is_live: bool,
) -> str | None:
    """INFRA-313 (slice C, + defense-in-depth correction): the ONE
    continuation predicate.

    A reviewer-return rework packet is, by construction, the parent
    issue's OWN continuation -- the lead's next execution on the issue
    lane after the reviewer returned it. The issue is
    ``in_development`` (graph state ``running``, so it holds its lane
    claims) but nothing executes on that lane: the review returned, and
    the issue's packet reservations / ``lead_children`` executions are
    settled. INFRA-371's parent-lane rule
    (:func:`_find_cross_executor_conflict`) exists for an ORDINARY child
    packet, which must never run inside the parent's checkout while the
    parent executes; applied to the continuation it makes the rework
    unselectable forever.

    Returns the parent's live lease identity the packet continues when
    ALL of

    1. ``packet_id`` starts with :data:`REWORK_PACKET_ID_PREFIX`,
    2. ``resource_note`` starts with :data:`REWORK_PACKET_NOTE_PREFIX`,
    3. ``worktree_identity`` (the packet's STORED typed identity) equals
       -- by :func:`~hermes_orchestrator.graph_lifecycle.
       worktree_identities_equal`, never path text -- one of
       ``lane_identities`` (the parent issue's live ``worktree_leases``
       identities, ``build_graph``'s own ordered read);
    4. ``correction_is_live`` is ``True`` -- ``build_graph`` has already
       proven, on its own connection, that the correction ``packet_id``
       embeds (``rework:<correction_id>``) names a real
       ``lead_corrections`` row for THIS packet's own project and issue,
       in a state the rework packet can still continue (``pending`` or
       ``acknowledged`` -- :data:`~hermes_orchestrator.
       execution_occupancy.ACTIVE_CORRECTION_STATES`, the same states
       :func:`~hermes_orchestrator.lead_outbox.retire_correction_in`
       requires to settle one). Only ``lead_outbox.plan_rework_packet_in``
       mints a ``rework:`` id today, always naming a correction it just
       inserted itself; this leg is defense-in-depth against a future
       caller (or a hand-seeded/corrupted row) that reuses the shape
       without a live correction behind it -- id text alone is never
       trusted.

    ``None`` otherwise: the packet is ORDINARY and every existing rule
    applies to it unchanged. A lease whose identity is unprovable
    (``wt:legacy:``) can never be the proven lane: it is skipped here,
    and if no provable lease matches, the ordinary path parks the
    packet typed (``worktree_identity_unprovable``) exactly as before.
    The fifth leg -- no OTHER packet of the issue occupies the lane --
    is :func:`_lane_occupant`, evaluated by ``build_graph`` after this
    classification. A pure function of its inputs (``correction_is_live``
    is computed once by ``build_graph``, never queried here).
    """

    if worktree_identity is None or resource_note is None:
        return None
    if not packet_id.startswith(REWORK_PACKET_ID_PREFIX):
        return None
    if not resource_note.startswith(REWORK_PACKET_NOTE_PREFIX):
        return None
    if not correction_is_live:
        return None
    for lane_identity in lane_identities:
        try:
            same = worktree_identities_equal(worktree_identity, lane_identity)
        except WorktreeIdentityUnprovable:
            continue
        if same:
            return lane_identity
    return None


def _lane_occupant(
    draft: _NodeDraft,
    lane_identity: str,
    packet_drafts: Sequence[_NodeDraft],
    executing_packet_ids: set[str],
) -> str | None:
    """INFRA-313 (slice C): the packet id of ANOTHER packet of the same
    issue currently occupying ``lane_identity`` -- a reserved/returned
    packet (``final_state`` "running"/"review", the SAME claim-holding
    set every conflict check consults) or one still bound to a live
    ``lead_children`` execution (``executing_packet_ids``, joined by
    session and ``tool_use_id``) -- whose stored worktree identity is
    the lane. Lowest packet node id first, so the reported occupant is
    deterministic. ``None`` when the lane is free. A ``planned`` packet
    holds nothing and never occupies; an occupant whose identity is
    unprovable is left to :func:`_find_packet_conflict`'s typed park.
    """

    for other in sorted(packet_drafts, key=lambda other: other.node_id):
        if other.node_id == draft.node_id or other.issue_id != draft.issue_id:
            continue
        if other.worktree is None:
            continue
        other_id = other.node_id.split(":", 1)[1]
        occupying = other.final_state in ("running", "review") or (
            other_id in executing_packet_ids
        )
        if not occupying:
            continue
        try:
            if worktree_identities_equal(other.worktree, lane_identity):
                return other_id
        except WorktreeIdentityUnprovable:
            continue
    return None


def _find_cross_executor_conflict(
    draft: _NodeDraft,
    running_nodes: list[_NodeDraft],
    *,
    continuation_of: frozenset[str] = frozenset(),
) -> str | None:
    """INFRA-338 (+ Sol correction, packet 2; INFRA-371 Fable correction
    00c02a8b packet 1): refuse a packet whose claims collide with a
    claim held by a RUNNING roadmap/issue node -- INCLUDING one
    belonging to the packet's OWN parent issue.

    ``continuation_of`` (INFRA-313 slice C): the node ids of the parent
    issue (and any roadmap alias bound to it, whose claims are mirrored
    onto the parent) when ``draft`` is that parent's proven
    CONTINUATION (:func:`continuation_lane_identity` matched and
    :func:`_lane_occupant` found the lane free). Exactly those nodes
    are skipped -- the parent-lane rule is SATISFIED for a
    continuation, not violated: the lane is the packet's own next
    execution, and no other execution of the issue is on it. Every
    OTHER running node (another issue, another roadmap executor, any
    foreign lease) is still checked exactly as before, so a
    continuation planned against a checkout some other issue holds
    still refuses. Empty (the default, every ordinary packet) exempts
    nothing.

    A packet's ``claims`` now use the SAME ``file:``/``worktree:``
    vocabulary a roadmap or issue node's claims already use (see the
    packet-node loop of :func:`build_graph`, which mirrors a bound
    alias's claims onto its executor issue node) -- so this is a plain
    typed-claim intersection, same as :func:`_find_claim_conflict`, not
    a prefix translation. Every worktree claim compared here is the
    stored TYPED identity (INFRA-371 correction db630835: a lease's or
    packet's own ``worktree_identity`` column, or a ``claims_json``
    entry resolved through the project's lease/packet rows), so two
    aliases of one real checkout collide exactly like an exact string
    match -- and a ``wt:legacy:`` identity on either side parks the
    packet typed (``worktree_identity_unprovable``) instead.

    Packet-vs-packet overlap is :func:`_find_packet_conflict`'s job,
    not this one, so only ``kind in ("issue", "roadmap")`` running
    nodes are considered here. There is deliberately NO same-issue
    exemption any more (INFRA-371 correction, Critical): a parent
    issue delegating bounded work to its own child packet is the
    intended pattern for DISJOINT claims, but a child packet naming
    its parent's own live worktree lease -- or any other EXCLUSIVE
    resource the parent's execution already holds -- is two writers
    on the ONE physical checkout, never a safe delegation, and must
    refuse exactly like a foreign-issue conflict does. ``file:`` scope
    was already filtered out by :func:`exclusive_claims` before this
    intersection runs, so a same-issue pair sharing only file scope
    (the ordinary, intended shape) is still never reported here. The
    ONE exemption is the proven continuation named by
    ``continuation_of`` above (INFRA-313 slice C) -- one writer, the
    parent's own next execution, on a lane nothing else of the issue
    occupies -- never "the same issue id".
    """

    for other in sorted(running_nodes, key=lambda other: other.node_id):
        if other.kind not in ("issue", "roadmap"):
            continue
        if other.node_id in continuation_of:
            continue
        shared, unprovable = _shared_exclusive_claims(draft, other)
        if unprovable is not None:
            return unprovable
        if not shared:
            continue
        claim = shared[0]
        if is_worktree_claim(claim):
            return f"worktree conflict with running node {other.node_id}"
        return f"resource conflict with running node {other.node_id} on {claim}"
    return None


def _find_claim_conflict(
    draft: _NodeDraft,
    running_nodes: list[_NodeDraft],
    *,
    ignore_node_id: str | None = None,
) -> str | None:
    """``ignore_node_id`` (INFRA-336 Finding 2): a bound roadmap alias's
    combined claims are deliberately mirrored onto its own executor
    issue node (see the binding section of :func:`build_graph`) so
    every OTHER node sees them as held for the executor's whole
    occupying lifetime -- but that means the alias's own claims and its
    executor's claims are now identical, and the alias must never be
    told it conflicts with the very executor holding it for it.
    Callers pass the alias's bound execution node id here so the check
    is skipped for that one pairing only, not for any other node that
    happens to share the claim. This ``ignore_node_id`` pairing is the
    ONLY exemption left: INFRA-371 (Fable correction 00c02a8b follow-up)
    removed the separate same-issue-packet exemption below -- a child
    packet of this node's OWN issue is DISJOINT-file delegation only;
    if it also holds an EXCLUSIVE claim (a physical worktree, or any
    other non-``file:`` resource) this node shares, that is two writers
    on one resource and must conflict exactly like a foreign-issue
    pairing does, whether the packet grabbed it before or after this
    node's own scope named it (the ``roadmap`` direction of the same
    rule :func:`_find_cross_executor_conflict` already enforces for a
    PLANNED packet against a running node of its own issue).
    """

    for other in sorted(running_nodes, key=lambda other: other.node_id):
        if other.node_id == draft.node_id or other.node_id == ignore_node_id:
            continue
        shared, unprovable = _shared_exclusive_claims(draft, other)
        if unprovable is not None:
            return unprovable
        if not shared:
            continue
        claim = shared[0]
        if other.kind == "packet":
            pid = other.node_id.split(":", 1)[1]
            if is_worktree_claim(claim):
                return f"worktree conflict with running packet {pid[:8]}"
            return f"resource conflict with running packet {pid[:8]} on {claim}"
        return f"resource conflict with running node {other.node_id} on {claim}"
    return None


# INFRA-339: review is an executable part of the project dependency
# graph -- its prerequisites determine when a review may START. This is
# the fixed, exhaustive set of ``WorkNode.parked_reason`` PREFIXES that
# name a genuine PREREQUISITE, STRUCTURE, or AUTHORIZATION defect and so
# must block a review from starting. Every other parked reason
# ("development lane saturated", "resource conflict ...", "file
# conflict ...", "worktree conflict ...", "already leased", "missing
# execution binding", "execution represented by ...", "in review",
# "execution is running", or no parked reason at all because the node's
# ``final_state`` is "running") describes CAPACITY or a CLAIM the node
# itself already holds while occupying its lane -- never a reason to
# block a review of work that is already running. Exposed as a module
# constant so :func:`review_readiness`'s exact behaviour can be cited
# (by ``codex_merger``, other slices, or an operator) rather than
# re-derived from reading this function's body. Consulted by
# :func:`build_graph` itself (see the binding-group finalization below)
# so a bound alias's OWN genuine defect survives being bound to an
# already-occupying (``running``/``review``) executor -- see
# :func:`review_readiness`.
REVIEW_READINESS_BLOCKING_PREFIXES: tuple[str, ...] = (
    "waiting on",
    "cycle with",
    "unresolved prerequisite",
    "not authorized",
    "scope changed",
)


def build_graph(
    database: Database | sqlite3.Connection,
    project_key: str,
    *,
    now: datetime,
    activating_issue: str | None = None,
    slot_limit: int,
    adopting_packet: tuple[str, str] | None = None,
) -> WorkGraph:
    """Derive ``project_key``'s work graph from durable rows.

    ``slot_limit`` (INFRA-358 correction b17f2a24 P2) is the caller's
    ONE authoritative effective Builder slot limit
    (``execution_occupancy.configured_slot_limit``). It bounds the
    issue-saturation gate and the parked-reason count, and is carried
    on the returned :class:`WorkGraph` so ``scheduler.select_dispatch``
    picks under exactly the same cap the dispatch owner will re-prove
    at commit time. ``None`` means the default contract bound.

    ``activating_issue`` (INFRA-336 finding 1 integration) names the one
    queued issue whose own worktree lease the calling dispatch has
    already composed -- ``issue_targeting.compose_issue_target`` and
    ``_activate_issue_body``'s ``_bind_issue_lane`` register the lease
    as part of the very activation they are about to commit. The
    "already leased" park must not fire against that lease, or every
    commit-time graph re-check would refuse the activation it guards.
    Every other predicate (prerequisites, claims, capacity, bindings)
    still applies to it unchanged; no other issue is affected.

    ``adopting_packet`` (INFRA-359, correction 138928fb P4/8.5):
    ``(packet_id, tool_use_id)`` when the caller is the production
    ``adopt_packet`` hermes-command path proving whether that EXACT
    packet may bind to an invocation that is ALREADY running. When a
    ``started`` ``lead_children`` execution bound to that ``tool_use_id``
    exists in a session bound to an ACTIVE ``project_cells`` row of
    THIS project -- proven here, on the same connection/transaction --
    the packet node named by ``packet_id`` alone evaluates the capacity
    park as ``active_worker_count - 1 >= slot_limit`` instead of
    ``active_worker_count >= slot_limit``: that execution already
    contributes one worker to ``active_worker_count``, and the
    reservation this adoption is about to write will carry the
    IDENTICAL ``tool_use_id``, so the two are genuinely the same
    worker counted once, not two. Every OTHER node -- including any
    other packet that might also be eligible -- and the graph's own
    reported ``active_worker_count``/``occupied_execution_slots`` keep
    the full, unadjusted count; nothing here changes what
    :func:`~hermes_orchestrator.execution_occupancy.active_workers`
    reports. No matching execution (a different, unbound, or foreign-
    session invocation) leaves every node's capacity check exactly as
    it was, including the named packet's -- the exemption is proven,
    never assumed from the caller naming a packet. ``None`` (every
    initial reservation, and the default) proves and exempts nothing.

    A live durable operator pause for this project (INFRA-410 -- the
    ``project_pauses`` row ``ProjectPauses.pause`` writes) is read at
    this same cut and carried on the returned graph's ``pause``. While
    it is set, no node is reported ``dispatch_eligible`` and
    ``eligible`` is empty: the dispatch planner
    (``scheduler.Scheduler.plan``), ``lead_wakes.commit_slot_refill``
    and ``packet_admission`` already refuse every issue of a paused
    project against that same row, so this is the graph agreeing with
    the gate that already exists, never a new one. It is applied at the
    ASSEMBLY step below -- after every per-node prerequisite, claim,
    binding and capacity reason has been computed and left intact -- so
    the pause never rewrites, masks or competes with a node's own
    parked reason; a node that was parked for its own defect keeps
    saying so, and the pause is reported once, for the project, where
    it belongs.

    A pure read: the same rows always produce the same graph for the
    same ``now``, so a caller that reopens the database and rebuilds
    the graph gets byte-identical ``as_dict()`` output (restart
    consistency).
    """

    pause = read_pause(database, project_key)
    drafts: dict[str, _NodeDraft] = {}

    # -- issue nodes -----------------------------------------------------
    issue_rows = database.execute(
        "SELECT issue_id, state, priority FROM admitted_issues WHERE project_key = ?",
        (project_key,),
    ).fetchall()
    # INFRA-253: a packet's priority is derived from its parent issue --
    # this covers every packet in the project since a packet always
    # names an issue_id, regardless of that issue's own state.
    issue_priority: dict[str, int] = {
        str(row["issue_id"]): int(row["priority"]) for row in issue_rows
    }
    # INFRA-567: an issue's own derived ``issue:`` node is never itself a
    # ``work_nodes`` row (see the "Linkage caveat" in
    # :func:`execution_identity` above), but ``task_linear_sync.py``
    # links a dashboard-created roadmap ``work_nodes`` row to the issue
    # it became by setting that row's ``issue_id`` -- the roadmap node's
    # own ``title`` is the one durable title an admitted issue can have.
    # Ordered oldest-link-first, tie-broken by ``node_id``, so two linked
    # rows for the same issue (should not happen; not schema-enforced)
    # still resolve to the same title on every read.
    issue_title_rows = database.execute(
        "SELECT issue_id, title FROM work_nodes WHERE project_key = ? "
        "AND issue_id IS NOT NULL ORDER BY created_at, node_id",
        (project_key,),
    ).fetchall()
    issue_title_by_id: dict[str, str] = {}
    for row in issue_title_rows:
        issue_title_by_id.setdefault(str(row["issue_id"]), str(row["title"]))
    # INFRA-371 correction 18656c91 (P2): a graph READ never writes, so
    # it never backfills -- not even composed on a caller's open
    # transaction/savepoint, which is exactly how ``build_graph`` is
    # reached from ``review_readiness``/``issue_dependency_readiness``
    # (already mid another owner's ``BEGIN IMMEDIATE``) and from
    # ``graph_snapshot``/the packet-admission savepoint (a ``Database``
    # already holding a ``SAVEPOINT``): trying to open a fresh ``BEGIN
    # IMMEDIATE`` from inside either would nest a transaction, which
    # SQLite refuses outright. A lease/packet row that predates the
    # identity migration and still carries ``worktree_identity IS NULL``
    # is instead read exactly as any other row below -- every read site
    # already tolerates it, falling back to that row's own
    # ``wt:legacy:<row id>`` -- and is durably upgraded only at its own
    # next write boundary (``register_in``/``create_packet`` never
    # revisit an existing row, so a lease/packet born before this
    # correction stays ``wt:legacy:`` until the explicit, standalone
    # :func:`~hermes_orchestrator.graph_lifecycle.repair_worktree_identities`
    # maintenance operation drains it). Nothing here recomputes an
    # identity from a path either way.
    claim_resolver = WorktreeClaimResolver(database, project_key)
    # Correction 97071647 (P4): explicit, durable ordering -- ``acquired_at``
    # (the lease's own registration instant) then ``lease_id`` as a
    # deterministic tie-break -- so two live leases for one issue always
    # accumulate their claims in the SAME order below, regardless of
    # SQLite's unordered-scan direction (``PRAGMA
    # reverse_unordered_selects``) or physical row placement after a
    # reopen. Never a lexical sort of the AUTHORED claim sequence itself.
    leased_issue_rows = database.execute(
        "SELECT lease_id, issue_id, worktree_identity FROM worktree_leases "
        "WHERE project_key = ? AND state != 'reclaimed' "
        "ORDER BY acquired_at, lease_id",
        (project_key,),
    ).fetchall()
    # Sol correction 18656c91: a ``list`` here (not a ``set``) so
    # multiple lease rows for the same issue accumulate their claims in
    # the order they were seen; the read below dedupes with
    # ``dict.fromkeys`` (first-seen wins) rather than a ``set``/
    # ``sorted`` combination that would reorder them lexically.
    leased_issue_claims: dict[str, list[str]] = {}
    # INFRA-313 (slice C): the issue's live lease IDENTITIES alone (no
    # synthetic ``wt:issue:`` marker), in the same durable order -- the
    # "its worktree IS the parent's lane" leg of
    # :func:`continuation_lane_identity`.
    lease_identities_by_issue: dict[str, list[str]] = {}
    for lease in leased_issue_rows:
        issue = str(lease["issue_id"])
        # ``worktree:<issue>`` is a synthetic, non-path exclusive
        # marker (the issue's own identity, not a filesystem path):
        # typed by shape as ``wt:issue:<issue>``, never through any
        # path lookup. The lease's own stored identity is the second
        # claim -- the durable ``path`` text never enters comparison.
        lease_identity = (
            str(lease["worktree_identity"])
            if lease["worktree_identity"] is not None
            else format_legacy_worktree_identity(str(lease["lease_id"]))
        )
        leased_issue_claims.setdefault(issue, []).extend(
            (typed_claim(f"worktree:{issue}"), lease_identity)
        )
        lease_identities_by_issue.setdefault(issue, []).append(lease_identity)
    dev_cell_row = database.execute(
        "SELECT session_id FROM project_cells "
        "WHERE project_key = ? AND lane_role = 'development' "
        "AND state = 'active' ORDER BY updated_at DESC, rowid DESC LIMIT 1",
        (project_key,),
    ).fetchone()
    dev_cell_session = (
        str(dev_cell_row["session_id"])
        if dev_cell_row is not None and dev_cell_row["session_id"] is not None
        else None
    )

    # INFRA-253 correction: every admitted issue's derived raw state,
    # keyed by issue_id -- used below to tell an obsolete planned/review
    # packet (its parent issue is terminal, or the issue has no
    # admitted_issues row at all) from one still on a live issue.
    issue_raw_state_by_id: dict[str, str] = {}

    for row in issue_rows:
        issue_id = str(row["issue_id"])
        node_id = issue_node_id(issue_id)
        admitted_state = str(row["state"])
        unknown_reason: str | None = None
        raw_state = _ISSUE_STATE_MAP.get(admitted_state)
        if raw_state is None:
            raw_state = "blocked"
            unknown_reason = f"unknown issue state {admitted_state}"
        issue_raw_state_by_id[issue_id] = raw_state
        claims = tuple(dict.fromkeys(leased_issue_claims.get(issue_id, ())))
        drafts[node_id] = _NodeDraft(
            node_id=node_id,
            kind="issue",
            project_key=project_key,
            issue_id=issue_id,
            # INFRA-567: the linked roadmap node's title when one exists
            # (see ``issue_title_by_id`` above); an issue never admitted
            # from a dashboard-tracked roadmap task has none, and falls
            # back to its own id, same as before this correction.
            title=issue_title_by_id.get(issue_id) or issue_id,
            deliverable=None,
            raw_state=raw_state,
            authorized=True,
            optional=False,
            owner_role="lead",
            owner_session=(
                dev_cell_session if raw_state == "running" else None
            ),
            claims=claims,
            unknown_reason=unknown_reason,
            priority=issue_priority.get(issue_id),
        )

    # -- packet nodes ------------------------------------------------------
    # INFRA-280: packet prerequisites are read from ``work_edges`` only
    # (the edge section below) -- ``depends_on_json`` is no longer
    # queried here at all; it stopped being the live representation
    # once migration 0108 backfilled every existing row's entries into
    # ``work_edges`` and ``SubagentPackets.create`` stopped writing new
    # ones into the column.
    packet_rows = database.execute(
        "SELECT packet_id, issue_id, session_id, model_tier, "
        "allowed_files_json, worktree, worktree_identity, state, "
        "resource_note "
        "FROM subagent_packets WHERE project_key = ?",
        (project_key,),
    ).fetchall()

    for row in packet_rows:
        packet_id = str(row["packet_id"])
        node_id = packet_node_id(packet_id)
        packet_state = str(row["state"])
        issue_id = str(row["issue_id"])
        unknown_reason = None
        raw_state = _PACKET_STATE_MAP.get(packet_state)
        if raw_state is None:
            raw_state = "blocked"
            unknown_reason = f"unknown packet state {packet_state}"

        allowed_files = _load_json_list(row["allowed_files_json"])
        if allowed_files is None:
            raw_state = "blocked"
            unknown_reason = f"malformed packet data for {packet_id}"
            allowed_files = ()

        # INFRA-253 correction: unstarted work (raw state "planned" or
        # "review") on a terminal or unadmitted issue is obsolete --
        # force it to raw state "cancelled" with an explicit reason so
        # it can never surface as ready/eligible/selected. Reserved
        # (raw "running") packets and packets already flagged unknown
        # or malformed above are left untouched by this rule.
        obsolete_reason: str | None = None
        if raw_state in _OBSOLESCENCE_ELIGIBLE_RAW_STATES and unknown_reason is None:
            issue_raw_state = issue_raw_state_by_id.get(issue_id)
            if issue_raw_state is None:
                obsolete_reason = f"obsolete: issue {issue_id} is not admitted"
            elif issue_raw_state in _TERMINAL_STATES:
                obsolete_reason = f"obsolete: issue {issue_id} is done"
            if obsolete_reason is not None:
                raw_state = "cancelled"

        # INFRA-371 correction db630835: ``worktree`` (the draft field
        # :func:`_find_packet_conflict` compares) and the mirrored
        # worktree claim below are the packet's STORED typed identity
        # (``subagent_packets.worktree_identity``, established by
        # ``SubagentPackets.create`` while the checkout provably
        # existed, or backfilled above) -- the raw ``worktree`` path
        # text never enters comparison.
        if row["worktree"] is None:
            worktree = None
        elif row["worktree_identity"] is not None:
            worktree = str(row["worktree_identity"])
        else:
            worktree = format_legacy_worktree_identity(packet_id)
        # Sol correction (INFRA-338 packet 2): a packet's PUBLIC claims
        # use the SAME ``file:``/``worktree:`` vocabulary a roadmap or
        # issue node's claims already use (see the roadmap-node loop
        # below and the binding section further down), so
        # ``_find_claim_conflict``, ``select_dispatch``'s claim_owner
        # bookkeeping, and ``_find_cross_executor_conflict`` all compare
        # claims in one vocabulary regardless of which kind produced
        # them. ``allowed_files`` (bare paths, set below on the draft)
        # is retained separately for packet-boundary measurement and
        # packet-vs-packet overlap (``_find_packet_conflict``).
        claims = tuple(f"file:{path}" for path in allowed_files) + (
            (worktree,) if worktree is not None else ()
        )

        drafts[node_id] = _NodeDraft(
            node_id=node_id,
            kind="packet",
            project_key=project_key,
            issue_id=issue_id,
            title=f"packet {packet_id[:8]} ({issue_id})",
            deliverable=None,
            raw_state=raw_state,
            authorized=True,
            optional=False,
            owner_role=(
                f"implementer-child:{row['model_tier']}"
                if raw_state == "running"
                else None
            ),
            owner_session=(
                str(row["session_id"]) if raw_state == "running" else None
            ),
            claims=claims,
            allowed_files=tuple(allowed_files),
            worktree=worktree,
            resource_note=(
                str(row["resource_note"])
                if row["resource_note"] is not None
                else None
            ),
            unknown_reason=unknown_reason,
            priority=issue_priority.get(issue_id),
            parked_reason=obsolete_reason,
        )

    # -- roadmap nodes -----------------------------------------------------
    # Correction 97071647 (P4): explicit, durable ordering -- ``created_at``
    # (the node's own authored/registration instant) then ``node_id`` as
    # a deterministic tie-break. This row order drives ``drafts.values()``
    # below, which in turn drives a bound target's alias order in
    # ``binding_groups`` and its combined claim sequence -- an unordered
    # scan would let ``PRAGMA reverse_unordered_selects`` (or a reopen)
    # flip that sequence for two bound roadmap aliases sharing one
    # target.
    roadmap_rows = database.execute(
        "SELECT node_id, issue_id, title, deliverable, authorized, "
        "optional, state, owner_role, claims_json, parked_reason "
        "FROM work_nodes WHERE project_key = ? "
        "ORDER BY created_at, node_id",
        (project_key,),
    ).fetchall()
    for row in roadmap_rows:
        node_id = str(row["node_id"])
        state = str(row["state"])
        unknown_reason = None
        if state not in ROADMAP_STATES:
            unknown_reason = f"unknown roadmap state {state}"
            state = "blocked"
        claims = _load_json_list(row["claims_json"])
        if claims is None:
            unknown_reason = f"malformed roadmap data for {node_id}"
            state = "blocked"
            claims = ()
        else:
            # INFRA-371 correction db630835: a roadmap node's declared
            # ``claims_json`` is stored typed by ``upsert_node_in``; a
            # row written before that holds raw text and is resolved
            # HERE through the project's lease/packet rows (exact
            # stored-path text -> that row's identity, else
            # ``wt:legacy:<node_id>``), never through the filesystem.
            # The durable row itself is never rewritten by a read.
            #
            # Sol correction 18656c91: resolution can map two authored
            # aliases onto the SAME resolved identity (e.g. a raw path
            # and the typed identity it resolves to). ``dict.fromkeys``
            # -- the same stable first-seen idiom
            # ``WorkGraphStore.upsert_node_in`` already uses at the
            # write boundary -- drops the later duplicate while keeping
            # every claim in its authored/first-occurrence order; a
            # plain ``sorted(set(...))`` would instead replace that
            # order with lexical order.
            claims = tuple(
                dict.fromkeys(claim_resolver.resolve_all(list(claims), row_id=node_id))
            )
        drafts[node_id] = _NodeDraft(
            node_id=node_id,
            kind="roadmap",
            project_key=project_key,
            issue_id=row["issue_id"],
            title=str(row["title"]),
            deliverable=row["deliverable"],
            raw_state=state,
            authorized=bool(row["authorized"]),
            optional=bool(row["optional"]),
            owner_role=row["owner_role"],
            owner_session=None,
            claims=tuple(claims),
            unknown_reason=unknown_reason,
            stored_parked_reason=row["parked_reason"],
        )

    # -- edges: durable work_edges only --------------------------------------
    # INFRA-280 (Sol correction 3039b114): every prerequisite -- issue,
    # roadmap, and (since migration 0108) packet -- lives in this one
    # table now, under the SAME ``kind='prerequisite'`` meaning. There
    # is no separate packet-specific edge derivation, and no
    # packet-specific ``kind``: a packet's dependency rows are written
    # by ``SubagentPackets.create`` in the same transaction as the
    # packet itself, and every pre-108 packet's historical dependency
    # was backfilled here once, by that migration.
    #
    # INFRA-349 (vertical A): ``work_edges`` now also carries
    # ``kind='parent'`` rows (packet -> its parent issue), written by
    # ``SubagentPackets.create`` in the same transaction as the packet
    # insert. This query is explicitly restricted to
    # ``kind = 'prerequisite'`` -- a parent edge must NEVER be folded
    # into prerequisites, readiness, cycle detection, or claim conflict
    # (see the separate parent-edge read below); before this
    # restriction, a plain ``WHERE project_key = ?`` would have swept a
    # ``kind='parent'`` row in here too and parked a packet on its own
    # parent issue being "not done".
    edge_rows = database.execute(
        "SELECT from_node, to_node FROM work_edges "
        "WHERE project_key = ? AND kind = 'prerequisite'",
        (project_key,),
    ).fetchall()
    edge_pairs: set[tuple[str, str]] = {
        (str(row["from_node"]), str(row["to_node"])) for row in edge_rows
    }

    # -- parent edges: graph-visible parentage, read-only (INFRA-349) -------
    # Disjoint from ``edge_pairs`` above: a ``kind='parent'`` row is
    # never a prerequisite, never enters ``adjacency``/cycle detection,
    # and never affects ``dependency_ready``. It only surfaces as the
    # derived node's own ``parent_node_id`` (see the WorkNode assembly
    # below) -- a presentation/aggregation fact, not a readiness one.
    parent_edge_rows = database.execute(
        "SELECT from_node, to_node FROM work_edges "
        "WHERE project_key = ? AND kind = 'parent'",
        (project_key,),
    ).fetchall()
    # INFRA-349 (Sol correction 518079a3, packet 2): migration 0109's
    # partial unique index refuses a SECOND ``kind='parent'`` row for a
    # given ``from_node`` going forward, but a database that reached
    # this shape carrying historical data written before that index
    # existed can still hold more than one. Rather than let a dict
    # comprehension pick whichever row SQLite happens to return last
    # (unordered, so effectively arbitrary), every ``from_node`` with
    # more than one ``kind='parent'`` row is collected FIRST and
    # excluded from ``parent_by_node`` entirely -- the node gets
    # ``parent_node_id=None`` and fails closed below rather than a
    # coin-flip parent.
    parent_edge_counts: dict[str, int] = {}
    for row in parent_edge_rows:
        from_node = str(row["from_node"])
        parent_edge_counts[from_node] = parent_edge_counts.get(from_node, 0) + 1
    multi_parent_nodes: set[str] = {
        from_node for from_node, count in parent_edge_counts.items() if count > 1
    }
    parent_by_node: dict[str, str] = {
        str(row["from_node"]): str(row["to_node"])
        for row in parent_edge_rows
        if str(row["from_node"]) not in multi_parent_nodes
    }

    prereqs_by_target: dict[str, list[str]] = {}
    for from_node, to_node in edge_pairs:
        prereqs_by_target.setdefault(to_node, []).append(from_node)
    for node_id, draft in drafts.items():
        draft.prerequisites = tuple(sorted(prereqs_by_target.get(node_id, [])))

    # -- cycle detection -----------------------------------------------------
    adjacency: dict[str, list[str]] = {node_id: [] for node_id in drafts}
    for from_node, to_node in edge_pairs:
        if from_node in drafts and to_node in drafts:
            adjacency[from_node].append(to_node)

    cycle_members: set[str] = set()
    cycle_groups: dict[str, tuple[str, ...]] = {}
    cycles_list: list[tuple[str, ...]] = []
    for component in _tarjan_sccs(adjacency):
        is_cycle = len(component) > 1 or (
            len(component) == 1 and component[0] in adjacency.get(component[0], ())
        )
        if not is_cycle:
            continue
        ordered = tuple(sorted(component))
        cycles_list.append(ordered)
        for member in ordered:
            cycle_members.add(member)
            cycle_groups[member] = ordered
    cycles_list.sort()
    cycles = tuple(cycles_list)

    # -- unresolved prerequisites --------------------------------------------
    unresolved_pairs: list[tuple[str, str]] = []
    for node_id, draft in drafts.items():
        for prereq in draft.prerequisites:
            if prereq not in drafts:
                unresolved_pairs.append((node_id, prereq))
    unresolved_pairs.sort()
    unresolved = tuple(unresolved_pairs)
    unresolved_by_node: dict[str, list[str]] = {}
    for node_id, missing in unresolved_pairs:
        unresolved_by_node.setdefault(node_id, []).append(missing)

    # -- dependency readiness -------------------------------------------------
    for node_id, draft in drafts.items():
        if node_id in cycle_members:
            draft.dependency_ready = False
            continue
        if node_id in unresolved_by_node:
            draft.dependency_ready = False
            continue
        draft.dependency_ready = all(
            drafts[prereq].raw_state == "done" for prereq in draft.prerequisites
        )

    # -- state promotion: planned + dependency_ready -> ready ----------------
    unknown_ids: list[str] = []
    for node_id, draft in drafts.items():
        if draft.unknown_reason is not None:
            unknown_ids.append(node_id)
        if draft.raw_state == "planned" and draft.dependency_ready:
            draft.final_state = "ready"
        else:
            draft.final_state = draft.raw_state
    unknown_ids.sort()

    # -- roadmap bindings: resolve execution targets first (INFRA-336) ------
    # Finding 2: moved before the eligibility loop (this used to run only
    # AFTER it) so a bound roadmap alias's combined resource claims land
    # on its executor ISSUE node's own ``claims`` before
    # ``_find_claim_conflict`` -- consulted below, by every OTHER node's
    # eligibility check -- ever runs. Only the claim combination and the
    # binding-group bookkeeping happen here; deciding each alias's OWN
    # final ``dispatch_eligible``/``parked_reason`` (which needs the
    # eligibility loop's per-node results below, e.g. whether the target
    # issue itself came out eligible) still happens afterward, in the
    # same position it always has.
    from hermes_orchestrator.graph_lifecycle import scope_hash

    # Correction 97071647 (P4): explicit, durable ordering (the node's
    # own creation instant, then node_id) -- matching ``roadmap_rows``
    # above -- so this read is deterministic under an unordered-scan
    # reversal or a reopen even though ``work_node_bindings.node_id`` is
    # already unique per row (``bindings``/``committed_claims`` below are
    # keyed by it either way; this guards any future consumer that walks
    # ``binding_rows`` itself in order).
    binding_rows = database.execute(
        "SELECT b.node_id, b.execution_node, b.claims_json "
        "FROM work_node_bindings b "
        "JOIN work_nodes n USING(node_id) WHERE n.project_key=? "
        "ORDER BY n.created_at, b.node_id",
        (project_key,),
    ).fetchall()
    bindings = {row["node_id"]: row["execution_node"] for row in binding_rows}
    # Sol correction on 86fdbd2: the claims snapshot committed to each
    # bound execution at bind/renewal time. While the executor occupies
    # its lane these are held against every other node even if the
    # node's own claims were since edited (scope drift) -- editing scope
    # must never free a resource the running execution may still use.
    # INFRA-371 correction db630835: the binding's OWN committed
    # snapshot (``work_node_bindings.claims_json``, written typed by
    # :func:`hermes_orchestrator.graph_lifecycle.bind_node_in`; a
    # pre-correction row may still hold raw text) is resolved HERE
    # through the same lease/packet-backed resolver as every other
    # claim source -- never rewritten by this read.
    # Sol correction 18656c91: same stable first-seen dedup as the
    # roadmap claims above -- ``dict.fromkeys`` after resolution, never
    # ``sorted(set(...))`` -- so a binding's committed claim order
    # matches how it was authored/committed instead of lexical order.
    committed_claims = {
        row["node_id"]: tuple(
            dict.fromkeys(
                claim_resolver.resolve_all(
                    list(_load_json_list(row["claims_json"]) or ()),
                    row_id=str(row["node_id"]),
                )
            )
        )
        for row in binding_rows
    }
    stale_bindings = {
        row["node_id"]
        for row in database.execute(
            "SELECT n.*, b.scope_hash FROM work_nodes n "
            "JOIN work_node_bindings b USING(node_id) WHERE n.project_key=?",
            (project_key,),
        ).fetchall()
        if row["scope_hash"] != scope_hash(row)
    }
    binding_groups: dict[str, list[_NodeDraft]] = {}
    for draft in drafts.values():
        if draft.kind != "roadmap" or draft.final_state in _TERMINAL_STATES:
            continue
        target_id = bindings.get(draft.node_id)
        if target_id is None:
            continue
        # A stale binding still holds its claim -- only its OWN dispatch
        # eligibility is refused below, never the resource it already
        # committed (matches the pre-existing behaviour, which never
        # excluded a stale alias from its group either).
        binding_groups.setdefault(target_id, []).append(draft)

    # Finding 2: mirror each group's combined claims onto BOTH the
    # aliases and their shared executor node, so the executor's node --
    # which is what appears in ``running_all_drafts`` below, for as long
    # as it is occupying -- carries every alias's claim too, not only
    # its own pre-existing ``worktree:`` claim.
    #
    # INFRA-371 correction 34c0d70b (packet 3): a binding's committed
    # ``work_node_bindings.claims_json`` snapshot is projected onto the
    # group UNCONDITIONALLY -- every alias reaching this loop is already
    # a nonterminal holder (the earlier ``binding_groups.setdefault``
    # pass above skips any roadmap draft whose ``final_state`` is
    # terminal), so its currently committed claims must participate in
    # eligibility/conflict detection whether or not its bound executor
    # has started occupying yet. Previously this was gated on
    # ``occupying``, so a queued destination that received an EXCLUSIVE
    # claim purely through ``transfer_resources_in`` (which writes only
    # ``work_node_bindings.claims_json``, never the roadmap node's own
    # declared ``work_nodes.claims_json``) exposed none of that claim
    # until its executor was already running -- letting it dispatch
    # concurrently with the reserved/returned packet that durably still
    # holds the same physical-worktree identity. The bind/renewal-time
    # scope-drift guard (Sol correction 86fdbd2) is preserved as a
    # special case of this same rule: once occupying, the committed
    # snapshot keeps being held even if the live declared scope changed.
    for target_id, aliases in binding_groups.items():
        target = drafts.get(target_id)
        # Sol correction 18656c91: accumulate in a list (order: target's
        # own claims first, then each alias's, then each alias's
        # committed claims) and dedupe with ``dict.fromkeys`` at the
        # end, so the combined claim order is first-occurrence/authored
        # order, never the lexical order a ``set``/``sorted``
        # combination would produce. Membership checks below stay
        # set-free-but-order-preserving; nothing here needs set
        # semantics beyond ``dict.fromkeys``'s own dedup.
        combined_claims_seq: list[str] = (
            list(target.claims) if target is not None else []
        )
        for alias in aliases:
            combined_claims_seq.extend(alias.claims)
            combined_claims_seq.extend(committed_claims.get(alias.node_id, ()))
        combined_claims_ordered = tuple(dict.fromkeys(combined_claims_seq))
        for alias in aliases:
            alias.claims = combined_claims_ordered
        if target is not None:
            target.claims = combined_claims_ordered

    # -- capacity snapshots, computed from the derived states themselves ----
    # Sol correction (INFRA-338 packet 1): a packet's raw state
    # "returned" maps to final_state "review" (see
    # ``_PACKET_STATE_MAP``) -- it is NOT "running" for EXECUTING
    # purposes (it never appears in ``graph.running``), but it still
    # HOLDS its file and worktree claims: only ``accepted``/``failed``/
    # ``rejected`` (final_state "done"/"cancelled") release them.
    # ``claim_holding_packet_drafts`` (reserved OR returned) is the set
    # every conflict check consults. INFRA-359: child-slot capacity
    # below no longer counts a graph-local "running packet drafts"
    # tally at all -- it reads ``active_worker_count``, the same
    # project-wide worker count every other capacity read uses.
    claim_holding_packet_drafts = [
        draft
        for draft in drafts.values()
        if draft.kind == "packet" and draft.final_state in ("running", "review")
    ]
    running_all_drafts = [
        draft
        for draft in drafts.values()
        if draft.final_state == "running"
        # Finding 2 + Finding 5: an issue occupying the development lane
        # via "review" (not only literal "running"/in_development) still
        # holds its (combined) claims against every other node, and
        # still occupies its lane -- see ``_OCCUPYING_ISSUE_RAW_STATES``.
        or (draft.kind == "issue" and draft.final_state in _OCCUPYING_ISSUE_RAW_STATES)
    ]
    # Sol correction (INFRA-338 packet 1): the SAME claim-holding
    # widening applies here -- a returned packet's claims must be seen
    # by a roadmap node's own conflict check (``_find_claim_conflict``
    # below) exactly like a reserved one's, even though it is excluded
    # from ``graph.running`` (kept reserved-only for packets; see
    # ``running`` at the bottom of this function).
    claim_holding_all_drafts = running_all_drafts + [
        draft
        for draft in drafts.values()
        if draft.kind == "packet" and draft.final_state == "review"
    ]
    # INFRA-359: the ONE canonical worker-occupancy read
    # (``execution_occupancy.active_workers``), computed once here and
    # carried on the returned graph as ``active_worker_count`` /
    # ``occupied_execution_slots``. Issue eligibility no longer reads
    # either -- a "development lane saturated" issue-level refusal used
    # to live in the per-issue branch below; it is REMOVED (an issue
    # holds no worker slot). ``active_worker_count`` is consulted by
    # ``scheduler.select_dispatch`` for PACING only, and the packet
    # branch below still gates on real launch capacity.
    #
    # ``activating_issue`` no longer excludes anything from this read:
    # there is nothing left that would refuse an issue against its own
    # slot, since an issue never held one to begin with.
    active_worker_snapshot = active_workers(database, project_key=project_key)
    occupying_execution_ids = active_worker_snapshot.issue_ids
    active_worker_count = active_worker_snapshot.count
    execution_slot_limit = slot_limit

    # INFRA-359 (correction 138928fb, P4/8.5): prove -- on this SAME
    # connection, never assumed from the caller merely naming a packet
    # -- that ``adopting_packet`` names an EXACT zero-delta pairing: a
    # ``started`` execution already bound to its ``tool_use_id``, in a
    # session bound to an ACTIVE ``project_cells`` row of THIS
    # project. Only when proven does ``adopting_exempt_node_id`` name
    # the ONE packet node whose capacity check below is evaluated one
    # worker lighter; every other node, and ``active_worker_count``
    # itself, are untouched.
    adopting_exempt_node_id: str | None = None
    if adopting_packet is not None:
        adopting_packet_id, adopting_tool_use_id = adopting_packet
        bound_execution = database.execute(
            "SELECT 1 FROM lead_children "
            "JOIN project_cells "
            "ON project_cells.session_id = lead_children.session_id "
            "WHERE lead_children.tool_use_id = ? "
            "AND lead_children.state = 'started' "
            "AND project_cells.project_key = ? "
            "AND project_cells.state = 'active'",
            (adopting_tool_use_id, project_key),
        ).fetchone()
        if bound_execution is not None:
            adopting_exempt_node_id = packet_node_id(adopting_packet_id)

    # INFRA-313 (slice C): the packets of this project still bound to a
    # LIVE ``lead_children`` execution (a resume reservation or a running
    # child, ``execution_occupancy.ACTIVE_EXECUTION_STATES``), joined
    # exactly like ``active_workers`` pairs them -- by session and
    # ``tool_use_id``. The second half of :func:`_lane_occupant`: a
    # packet whose child is still executing occupies the lane even if
    # its own ledger state has already moved on.
    execution_state_placeholders = ", ".join("?" for _ in ACTIVE_EXECUTION_STATES)
    executing_packet_ids = {
        str(row["packet_id"])
        for row in database.execute(
            "SELECT p.packet_id FROM lead_children c "
            "JOIN subagent_packets p "
            "ON p.session_id = c.session_id AND p.tool_use_id = c.tool_use_id "
            f"WHERE c.state IN ({execution_state_placeholders}) "
            "AND p.project_key = ?",
            (*ACTIVE_EXECUTION_STATES, project_key),
        ).fetchall()
    }
    packet_drafts = [draft for draft in drafts.values() if draft.kind == "packet"]

    # INFRA-313 (defense-in-depth correction): the fourth leg of
    # :func:`continuation_lane_identity` -- the correction a ``rework:``
    # id embeds must be a LIVE ``lead_corrections`` row of the packet's
    # own project and issue, never trusted from id text alone. ONE
    # batched, indexed query for every candidate in this project (never
    # one query per packet): only a ``rework:``-shaped packet id can
    # ever embed a correction id, so only those contribute a candidate.
    # ``live_rework_correction_issue`` maps a correction id to the
    # issue_id it is durably filed under, restricted to
    # ``ACTIVE_CORRECTION_STATES`` ("pending"/"acknowledged" -- the
    # SAME states :func:`~hermes_orchestrator.lead_outbox.
    # retire_correction_in` requires to resolve one); a "resolved" or
    # missing correction is simply absent from the map.
    # INFRA-384 S2: a CI failure group's ``rework:<id>:<group_key>``
    # embeds the same correction id as ``rework:<id>``.
    rework_correction_candidates = {
        packet_id[len(REWORK_PACKET_ID_PREFIX) :].split(":", 1)[0]
        for draft in packet_drafts
        for packet_id in (draft.node_id.split(":", 1)[1],)
        if packet_id.startswith(REWORK_PACKET_ID_PREFIX)
    }
    live_rework_correction_issue: dict[str, str] = {}
    if rework_correction_candidates:
        correction_placeholders = ", ".join(
            "?" for _ in rework_correction_candidates
        )
        correction_state_placeholders = ", ".join(
            "?" for _ in ACTIVE_CORRECTION_STATES
        )
        live_rework_correction_issue = {
            str(row["correction_id"]): str(row["issue_id"])
            for row in database.execute(
                "SELECT correction_id, issue_id FROM lead_corrections "
                f"WHERE project_key = ? AND correction_id IN "
                f"({correction_placeholders}) "
                f"AND state IN ({correction_state_placeholders})",
                (
                    project_key,
                    *rework_correction_candidates,
                    *ACTIVE_CORRECTION_STATES,
                ),
            ).fetchall()
        }

    # INFRA-601: one red-base failure is one repair unit. A rework packet
    # whose ``ci_failure`` correction only repeats its red run's head
    # failure (``red_run.red_base_folds``) is parked, naming the run's one
    # repair -- never selectable, never holding a worker slot. Read only
    # when a ``rework:`` packet is present at all. Only an OPEN run's fold
    # is parked: its unit is live and its head still fails. A closed run's
    # fold is only a settlement candidate (the ci-settle pass proves the
    # green and settles it); parking it would strand it whenever that
    # settlement refuses or finds nothing to restore, so it stays
    # dispatchable until settled.
    red_base_folded: dict[str, str] = {}
    if rework_correction_candidates:
        red_base_folded = {
            correction_id: fold.parked_reason
            for correction_id, fold in red_base_folds(database, project_key).items()
            if fold.green_merge_sha is None
            and correction_id in rework_correction_candidates
            and live_rework_correction_issue.get(correction_id) == fold.issue_id
        }

    # -- eligibility and parked reasons ---------------------------------------
    for node_id, draft in sorted(drafts.items()):
        # INFRA-349 (Sol correction 518079a3, packet 2): a node with more
        # than one durable ``kind='parent'`` row is malformed historical
        # data (see ``multi_parent_nodes`` above) -- fail closed
        # deterministically rather than reporting it dispatch-eligible
        # under an arbitrarily chosen (or altogether missing) parent.
        # This takes precedence over every other state, including
        # "running", because the underlying parentage fact is corrupt
        # regardless of the node's current execution state.
        if node_id in multi_parent_nodes:
            draft.dependency_ready = False
            draft.dispatch_eligible = False
            draft.parked_reason = "multiple parent facts"
            continue
        if draft.final_state == "running":
            draft.parked_reason = None
            continue
        if draft.unknown_reason is not None:
            draft.parked_reason = draft.unknown_reason
            continue
        if draft.final_state == "done":
            draft.parked_reason = "done"
            continue
        if draft.final_state == "cancelled":
            # INFRA-253 correction: an obsolete packet already carries
            # its own explicit reason (set in the packet-node loop
            # above) -- never clobber it with the generic "cancelled".
            if draft.parked_reason is None:
                draft.parked_reason = "cancelled"
            continue
        if draft.final_state == "review":
            draft.parked_reason = "in review"
            continue
        if draft.final_state == "blocked":
            if draft.kind == "roadmap":
                draft.parked_reason = (
                    f"blocked: {draft.stored_parked_reason}"
                    if draft.stored_parked_reason
                    else "blocked"
                )
            else:
                draft.parked_reason = "blocked"
            continue

        # final_state in ("planned", "ready")
        if node_id in cycle_members:
            others = [m for m in cycle_groups[node_id] if m != node_id]
            draft.parked_reason = f"cycle with {', '.join(others)}"
            continue
        if node_id in unresolved_by_node:
            missing = sorted(unresolved_by_node[node_id])[0]
            draft.parked_reason = f"unresolved prerequisite {missing}"
            continue
        if not draft.dependency_ready:
            unmet = sorted(
                prereq
                for prereq in draft.prerequisites
                if drafts[prereq].raw_state != "done"
            )
            draft.parked_reason = f"waiting on {', '.join(unmet)}"
            continue

        # dependency_ready True -> final_state is "ready"
        if draft.optional:
            draft.parked_reason = "not authorized (optional)"
            continue
        if not draft.authorized:
            draft.parked_reason = "not authorized"
            continue

        if draft.kind == "packet":
            bare_id = draft.node_id.split(":", 1)[1]
            if bare_id.startswith(REWORK_PACKET_ID_PREFIX):
                folded_correction = bare_id[len(REWORK_PACKET_ID_PREFIX) :].split(
                    ":", 1
                )[0]
                folded_reason = red_base_folded.get(folded_correction)
                if (
                    folded_reason is not None
                    and live_rework_correction_issue.get(folded_correction)
                    == draft.issue_id
                ):
                    draft.parked_reason = folded_reason
                    continue
            # INFRA-349 (urgent regression, runtime 02ffd972): a child
            # cannot launch outside its parent's ACTIVE execution. A
            # planned packet whose parent issue is not in development
            # (queued and still activating, in review with its
            # candidate in Merger custody, ...) is parked -- never
            # eligible, never a selection candidate -- so it can no
            # longer sort ahead of its own parent and steal the
            # parent's claims from the activation that would start
            # it. ``packet_admission``'s guard already refuses such a
            # reservation through ``issue_execution_active``; this
            # makes the graph agree with that gate.
            parent = drafts.get(issue_node_id(draft.issue_id))
            parent_state = parent.raw_state if parent is not None else None
            if parent_state != "running":
                shown = (
                    _RAW_TO_ISSUE_STATE.get(parent_state, parent_state)
                    if parent_state is not None
                    else "not admitted"
                )
                draft.parked_reason = (
                    f"waiting for parent issue {draft.issue_id} activation "
                    f"(currently {shown})"
                )
                continue
            # INFRA-313 (slice C): is this packet the parent's own
            # CONTINUATION (a reviewer-return rework packet planned on
            # the parent's live lane)? If so and ANOTHER packet of the
            # issue occupies that lane, park it typed "lane busy with
            # packet <id>" -- visible waiting work -- BEFORE the
            # packet-vs-packet rule would call the same fact a
            # "worktree conflict". A free lane exempts exactly the
            # parent (and its bound aliases) from the cross-executor
            # rule below; every other check still applies.
            bare_packet_id = node_id.split(":", 1)[1]
            embedded_correction_id = (
                bare_packet_id[len(REWORK_PACKET_ID_PREFIX) :].split(":", 1)[0]
                if bare_packet_id.startswith(REWORK_PACKET_ID_PREFIX)
                else None
            )
            lane_identity = continuation_lane_identity(
                packet_id=bare_packet_id,
                resource_note=draft.resource_note,
                worktree_identity=draft.worktree,
                lane_identities=lease_identities_by_issue.get(draft.issue_id, ()),
                correction_is_live=(
                    embedded_correction_id is not None
                    and live_rework_correction_issue.get(embedded_correction_id)
                    == draft.issue_id
                ),
            )
            continuation_of: frozenset[str] = frozenset()
            if lane_identity is not None:
                occupant = _lane_occupant(
                    draft, lane_identity, packet_drafts, executing_packet_ids
                )
                if occupant is not None:
                    draft.parked_reason = f"{LANE_BUSY_PREFIX}{occupant}"
                    continue
                continuation_of = frozenset(
                    {parent.node_id}
                    | {
                        alias
                        for alias, target in bindings.items()
                        if target == parent.node_id
                    }
                )
            # Sol correction (packet 1): claim-holding, not
            # EXECUTING-only, packets conflict here -- a returned
            # packet still holds its claims until accept()/reject()/
            # settle(failed) releases them.
            conflict = _find_packet_conflict(draft, claim_holding_packet_drafts)
            if conflict is None:
                # INFRA-338: a running roadmap/issue node of a DIFFERENT
                # executor can hold a file/worktree claim the packet is
                # bounded to -- this is checked in addition to (never
                # instead of) packet-vs-packet overlap above.
                conflict = _find_cross_executor_conflict(
                    draft, running_all_drafts, continuation_of=continuation_of
                )
            if conflict is not None:
                draft.parked_reason = conflict
            else:
                # INFRA-359 (correction 138928fb, P4/8.5): THIS ONE
                # node's capacity check is evaluated one worker lighter
                # exactly when it is the proven zero-delta adoption
                # target -- the execution ``adopting_exempt_node_id``
                # was proven against already contributes one worker to
                # ``active_worker_count``, and the reservation this
                # adoption writes carries the SAME ``tool_use_id``, so
                # admitting it does not grow the count. Every other
                # node still gates on the full, unadjusted count.
                effective_active_worker_count = (
                    active_worker_count - 1
                    if node_id == adopting_exempt_node_id
                    else active_worker_count
                )
                if effective_active_worker_count >= execution_slot_limit:
                    # INFRA-359: a packet launch IS a worker (a launch
                    # reservation), so it is still gated on real capacity --
                    # but the count is now the project-wide worker count
                    # (live executions plus unpaired reservations,
                    # ``execution_occupancy.active_workers``), the SAME
                    # entity and the SAME resolved ``execution_slot_limit``
                    # every other capacity read uses, never a graph-local
                    # running-packet-node tally against the unnarrowed
                    # global constant. The REPORTED count in this message
                    # is always the full, unadjusted ``active_worker_count``
                    # -- never the effective one -- so a refusal always
                    # names the true occupancy.
                    draft.parked_reason = (
                        f"child slots exhausted "
                        f"({active_worker_count}/{execution_slot_limit})"
                    )
                else:
                    draft.dispatch_eligible = True
                    draft.parked_reason = None
        elif draft.kind == "issue":
            # INFRA-359 (operator clarification 2026-09-16): issue
            # dispatch no longer holds or checks a worker slot -- the
            # "development lane saturated" refusal that used to live
            # here is REMOVED. An issue with unresolved corrections, a
            # held review, or many queued lanes is eligible exactly
            # like any other issue; only the leased-issue check below
            # still parks it.
            if (
                draft.issue_id in leased_issue_claims
                and draft.issue_id != activating_issue
            ):
                draft.parked_reason = "already leased"
            else:
                draft.dispatch_eligible = True
                draft.parked_reason = None
        else:  # roadmap
            # Finding 2: never let a bound alias conflict with its own
            # executor -- their claims are now identical (see the
            # binding section above), so without this the alias would
            # always "conflict" with the very node holding it for it.
            # Sol correction (packet 1): consult the claim-holding set
            # (reserved OR returned packets), not just EXECUTING ones,
            # so a returned packet's claim still parks an overlapping
            # roadmap/issue node until it is accepted/rejected/failed.
            conflict = _find_claim_conflict(
                draft,
                claim_holding_all_drafts,
                ignore_node_id=bindings.get(draft.node_id),
            )
            if conflict is not None:
                draft.parked_reason = conflict
            else:
                draft.dispatch_eligible = True
                draft.parked_reason = None

    # A roadmap binding delegates execution to an existing authoritative issue.
    # All nonterminal aliases must be ready; the raw issue cannot bypass them.
    # (``bindings``/``stale_bindings``/``binding_groups`` were already
    # resolved, and claims already combined onto both aliases and their
    # executor, in the binding section above -- INFRA-336 Finding 2 needed
    # that to happen BEFORE the eligibility loop. This pass only finalizes
    # each alias's own dispatch decision using that loop's results, plus
    # marks unbound/stale roadmap nodes, exactly as before.)
    for draft in drafts.values():
        if draft.kind != "roadmap" or draft.final_state in _TERMINAL_STATES:
            continue
        if draft.node_id not in bindings:
            draft.dispatch_eligible = False
            if (
                draft.final_state in ("planned", "ready")
                and draft.parked_reason is None
            ):
                draft.parked_reason = "missing execution binding"
            continue
        if draft.node_id in stale_bindings:
            draft.dispatch_eligible = False
            draft.parked_reason = "scope changed; explicit binding renewal required"
    for target_id, aliases in binding_groups.items():
        target = drafts.get(target_id)
        reason = next(
            (
                a.parked_reason or "roadmap is not ready"
                for a in aliases
                if not a.dispatch_eligible
            ),
            None,
        )
        # INFRA-339: an alias's OWN genuine prerequisite/structure/
        # authorization defect (one of
        # ``REVIEW_READINESS_BLOCKING_PREFIXES``) must stay visible here
        # -- never masked by the target's generic occupancy reason ("in
        # review"/"execution is running") just because the executor it
        # is bound to already occupies its lane. ``review_readiness``
        # depends on this: a review of already-running work must still
        # be able to see an undone prerequisite on its own bound alias.
        # Every OTHER alias ineligibility (a capacity/claim reason, or
        # none at all) is unaffected -- it is still replaced by the
        # occupancy reason exactly as before this correction.
        if target is None:
            reason = "execution binding does not resolve"
        elif not target.dispatch_eligible and (
            reason is None or not reason.startswith(REVIEW_READINESS_BLOCKING_PREFIXES)
        ):
            reason = target.parked_reason or f"execution is {target.final_state}"
        for alias in aliases:
            alias.dispatch_eligible = reason is None
            # Sol correction on 86fdbd2: a stale alias keeps its own
            # "scope changed" reason visible rather than having it
            # overwritten by the group's execution-state reason.
            if alias.node_id not in stale_bindings:
                alias.parked_reason = reason
            if target is not None:
                alias.priority = target.priority
        if target is not None:
            target.dispatch_eligible = False
            target.parked_reason = "execution represented by " + ", ".join(
                sorted(a.node_id for a in aliases)
            )

    # -- INFRA-410: a durable operator pause holds the whole project ---------
    # Applied here, at the assembly boundary, deliberately: every
    # per-node reason above is already final and is left exactly as it
    # was, so this can only REMOVE dispatch eligibility, never change
    # why an individual node was parked. A node that had no reason of
    # its own (it was otherwise dispatchable) gets the project's pause
    # as its visible reason, in the one shared wording
    # ``ProjectPause.describe`` owns -- so ``work-graph show``,
    # ``orientation``'s per-assignment ``parked_reason`` (via
    # ``scheduler._issue_parked_reason``) and the dashboard all say the
    # same sentence. Terminal nodes are untouched ("done"
    # is not waiting on a resume), and so are RUNNING ones: work
    # already in flight keeps running through a pause, and
    # ``scheduler._dispatch_wait_reason`` relies on a running node
    # carrying no parked reason.
    if pause is not None:
        pause_reason = pause.describe()
        for draft in drafts.values():
            draft.dispatch_eligible = False
            if (
                draft.final_state not in _TERMINAL_STATES
                and draft.final_state != "running"
                and draft.parked_reason is None
            ):
                draft.parked_reason = pause_reason

    # -- INFRA-604: a pending seat product decision parks its issue --------
    # Derived, like the pause above, from the ONE durable row the
    # dispatch gate (``GATING_PENDING_DECISION_SQL``) already refuses
    # on: while a ``product_decision`` row is pending for an issue, that
    # issue's node -- and any roadmap node bound to it -- is not
    # dispatchable and says ``awaiting decision <id>``. Resolving the row
    # unparks the node on the next read with no second write.
    #
    # Critique 4: this follows the SAME two invariants the pause above
    # does, for the same reason -- ``scheduler._dispatch_wait_reason``
    # relies on a RUNNING node carrying no parked reason, so a running
    # node is left alone (the gate already refuses new dispatch of it
    # regardless of what this graph shows); and a node that already
    # carries a reason of its own (an alias's "scope changed", an
    # executor's "execution represented by ...", a capacity refusal)
    # keeps it rather than having it overwritten -- this only fills in a
    # node that would otherwise report no reason at all.
    awaiting: dict[str, str] = {}
    for row in database.execute(
        "SELECT decision_id, issue_id FROM operator_decisions "
        "WHERE status = 'pending' AND category = ? AND project_key = ? "
        "ORDER BY recorded_at, rowid",
        (PRODUCT_DECISION_CATEGORY, project_key),
    ).fetchall():
        awaiting.setdefault(str(row["issue_id"]), str(row["decision_id"]))
    if awaiting:
        awaiting_nodes = {
            issue_node_id(issue_id): decision_id
            for issue_id, decision_id in awaiting.items()
        }
        for draft in drafts.values():
            if draft.final_state in _TERMINAL_STATES or draft.final_state == "running":
                continue
            if draft.kind == "issue":
                decision_id = awaiting_nodes.get(draft.node_id)
            elif draft.kind == "roadmap":
                decision_id = awaiting_nodes.get(bindings.get(draft.node_id) or "")
            else:
                decision_id = None
            if decision_id is not None and draft.parked_reason is None:
                draft.dispatch_eligible = False
                draft.parked_reason = f"awaiting decision {decision_id}"

    # -- INFRA-601: an auto-admitted issue reassigned elsewhere is parked --
    # GraphAutoAdmit admits without binding, so the issue's own ``issue:``
    # node dispatches independently of its roadmap node. A roadmap node
    # parked ``blocked`` with an ASSIGNED_ELSEWHERE_PREFIX reason parks
    # that issue node too, with the same visible reason; setting the
    # roadmap node back to ``planned`` unparks it on the next read. Same
    # invariants as the pause above: running/terminal nodes and nodes
    # that already carry a reason are left alone.
    for draft in list(drafts.values()):
        if not (
            draft.kind == "roadmap"
            and draft.issue_id
            and draft.final_state == "blocked"
            and (draft.stored_parked_reason or "").startswith(
                ASSIGNED_ELSEWHERE_PREFIX
            )
        ):
            continue
        issue_draft = drafts.get(issue_node_id(draft.issue_id))
        if (
            issue_draft is not None
            and issue_draft.final_state not in _TERMINAL_STATES
            and issue_draft.final_state != "running"
            and issue_draft.parked_reason is None
        ):
            issue_draft.dispatch_eligible = False
            issue_draft.parked_reason = draft.parked_reason

    # -- assemble the public, immutable graph ---------------------------------
    nodes = tuple(
        WorkNode(
            node_id=draft.node_id,
            kind=draft.kind,
            project_key=draft.project_key,
            issue_id=draft.issue_id,
            title=draft.title,
            deliverable=draft.deliverable,
            state=draft.final_state,
            authorized=draft.authorized,
            optional=draft.optional,
            owner_role=draft.owner_role,
            owner_session=draft.owner_session,
            claims=draft.claims,
            prerequisites=draft.prerequisites,
            dependency_ready=draft.dependency_ready,
            dispatch_eligible=draft.dispatch_eligible,
            parked_reason=draft.parked_reason,
            priority=draft.priority,
            execution_node=bindings.get(draft.node_id)
            if draft.kind == "roadmap"
            else draft.node_id,
            parent_node_id=parent_by_node.get(draft.node_id),
        )
        for draft in sorted(drafts.values(), key=lambda draft: draft.node_id)
    )

    edges = tuple(
        WorkEdge(from_node=from_node, to_node=to_node)
        for from_node, to_node in sorted(edge_pairs)
    )

    ready = tuple(
        sorted(
            node_id
            for node_id, draft in drafts.items()
            if draft.dependency_ready and draft.final_state not in _TERMINAL_STATES
        )
    )
    running = tuple(sorted(draft.node_id for draft in running_all_drafts))
    eligible = tuple(
        sorted(node_id for node_id, draft in drafts.items() if draft.dispatch_eligible)
    )
    blocked = {
        draft.node_id: draft.parked_reason or "blocked"
        for draft in drafts.values()
        if draft.final_state == "blocked"
    }

    return WorkGraph(
        project_key=project_key,
        as_of=now.isoformat(),
        nodes=nodes,
        edges=edges,
        ready=ready,
        running=running,
        eligible=eligible,
        blocked=blocked,
        cycles=cycles,
        unresolved=unresolved,
        unknown=tuple(unknown_ids),
        occupied_execution_slots=tuple(sorted(occupying_execution_ids)),
        active_worker_count=active_worker_count,
        execution_slot_limit=execution_slot_limit,
        pause=pause,
    )


@dataclass(frozen=True, slots=True)
class ReviewReadiness:
    """The result of :func:`review_readiness`: whether a review of one
    issue may currently START, and -- when it may not -- the exact
    blocking ``parked_reason`` and the node it came from.

    ``node_id`` is the issue's own derived node id
    (:func:`issue_node_id`) when :func:`issue_execution_active` itself
    refused, or the specific roadmap alias (or the issue node) whose
    ``parked_reason`` blocked admission; ``None`` when ``permitted`` is
    ``True``.
    """

    permitted: bool
    reason: str | None
    node_id: str | None


def review_readiness(
    reader: Database | sqlite3.Connection,
    *,
    project_key: str,
    issue_id: str,
    now: datetime,
) -> ReviewReadiness:
    """Whether a review of ``issue_id`` may START, right now.

    This is NOT :attr:`WorkNode.dispatch_eligible` -- an issue sitting in
    ``review`` is parked ``"in review"`` by design (it occupies its
    lane while under review), so dispatch eligibility asks the wrong
    question here. This predicate instead asks: is the execution this
    review is FOR still alive, and does the graph currently record a
    genuine prerequisite/structure/authorization defect against it?

    Two composed reads, both pure and over the SAME derived graph
    (never a stored fact, never a new scheduler):

    1. :func:`issue_execution_active` -- does the graph hold EXPLICIT
       EVIDENCE that this execution is already OVER? Only the two
       reasons that name genuine termination evidence refuse here:
       ``ISSUE_TERMINAL`` (the admitted issue itself is
       done/cancelled) and ``NODE_TERMINAL`` (an operator-linked
       roadmap node recording completion evidence is terminal) --
       there is nothing left to review for either. ``ISSUE_UNKNOWN``
       (no ``admitted_issues`` row at all for this project/issue) is
       deliberately NOT refused here: it is an ABSENCE of graph data,
       not evidence of anything -- a project or caller that never
       admits every reviewed issue into this graph must not have its
       review universally refused for that reason alone. (The
       returned ``reason``/``node_id`` in the refusal case are passed
       straight through from :func:`issue_execution_active`.)
    2. :func:`build_graph`, called DIRECTLY (never through
       ``scheduler.graph_snapshot``'s savepoint -- unnecessary here,
       and this predicate is typically already inside the caller's own
       write transaction). Every non-terminal roadmap node whose
       binding resolves to this issue's execution node
       (:func:`issue_node_id`), PLUS the issue node itself, is
       inspected: if any of them carries a ``parked_reason`` starting
       with one of :data:`REVIEW_READINESS_BLOCKING_PREFIXES`
       ("waiting on", "cycle with", "unresolved prerequisite", "not
       authorized", "scope changed"), the review is refused with that
       exact reason and the node it came from.

    An issue with no roadmap alias bound to it at all, and no
    termination evidence of its own, is permitted -- there is nothing
    else to check. Capacity/lane/claim reasons never block: a bound
    alias parked on "development lane saturated" or a "resource
    conflict ..."/"file conflict ..."/"worktree conflict ..." (or any
    other reason outside the fixed list above) still permits review of
    the work already running under it.

    ``reader`` may be a :class:`~hermes_orchestrator.db.Database` or an
    already-open ``sqlite3.Connection`` -- this function never opens
    its own transaction, so a caller already holding a write
    transaction (the claim/adopt CAS in
    ``codex_merger.CodexMerger.register_wake``/``admit_wake``) passes
    that connection straight through and gets a graph consistent with
    the very rows it is about to commit alongside.
    """

    identity = issue_execution_active(
        reader, project_key=project_key, issue_id=issue_id
    )
    if identity.reason in (ISSUE_TERMINAL, NODE_TERMINAL):
        return ReviewReadiness(
            permitted=False, reason=identity.reason, node_id=identity.node_id
        )

    # INFRA-358 correction 362ca8b2 P2: this reader answers DEPENDENCY
    # and authorization readiness, which the capacity gate cannot
    # change -- "development lane saturated" is deliberately not one of
    # ``REVIEW_READINESS_BLOCKING_PREFIXES`` and never sets
    # ``dependency_ready``. It therefore builds under the plain contract
    # bound rather than threading a configured limit that could not
    # affect its answer.
    graph = build_graph(
        reader, project_key, now=now, slot_limit=resolve_slot_limit()
    )
    nodes_by_id = {node.node_id: node for node in graph.nodes}
    candidates: list[WorkNode] = []
    issue_node = nodes_by_id.get(identity.node_id)
    if issue_node is not None:
        candidates.append(issue_node)
    candidates.extend(
        node
        for node in graph.nodes
        if node.kind == "roadmap" and node.execution_node == identity.node_id
    )
    for node in sorted(candidates, key=lambda node: node.node_id):
        reason = node.parked_reason
        if reason is not None and reason.startswith(REVIEW_READINESS_BLOCKING_PREFIXES):
            return ReviewReadiness(permitted=False, reason=reason, node_id=node.node_id)
    return ReviewReadiness(permitted=True, reason=None, node_id=None)


@dataclass(frozen=True, slots=True)
class DependencyReadiness:
    """The result of :func:`issue_dependency_readiness` for one issue.

    ``ready`` mirrors the issue's own :attr:`WorkNode.dependency_ready`:
    it answers ONLY "are this issue's prerequisite edges resolved",
    never lane capacity, authorization, leases, or resource claims --
    those are :attr:`WorkNode.dispatch_eligible` questions, answered by
    :func:`build_graph`/``scheduler.graph_snapshot`` directly. ``reason``
    is ``None`` when ``ready`` is ``True``, and otherwise one of the
    same three shapes :func:`build_graph` itself reports for a parked
    planned/ready node: ``"cycle with ..."``, ``"unresolved
    prerequisite ..."``, or ``"waiting on ..."``.
    """

    ready: bool
    reason: str | None


def issue_dependency_readiness(
    reader: Database | sqlite3.Connection,
    project_key: str,
    *,
    now: datetime,
) -> dict[str, DependencyReadiness]:
    """The ONE derivation of issue-level dependency readiness (INFRA-280).

    Every reader that used to gate or rank on the persisted
    ``admitted_issues.dependency_ready`` column -- ``queue.list_ranked``,
    ``project_driver.replenishment_targets``, ``cli._dispatch_idle_lead``,
    ``dashboard_sources``, ``work_context`` -- calls this instead, so
    there is exactly one place that decides what "dependency-ready"
    means. It is a thin projection of :func:`build_graph`'s own
    ``WorkNode.dependency_ready``/``parked_reason`` for every ISSUE node
    in ``project_key``: "dependency-ready" means "not parked on a
    prerequisite edge" -- the SAME prerequisite-edge authority dispatch
    already uses through ``scheduler.graph_snapshot`` /
    ``selected_issue_ids`` (INFRA-336/338/340), never a second,
    competing computation. The persisted column is no longer consulted
    by any of the callers named above; it survives only for historical
    readability (see the module docstring for ``depends_on_json``'s
    identical fate) and for the compatibility readers documented in
    ``docs/infra-280-derived-readiness.md``.

    Deliberately narrower than ``WorkNode.dispatch_eligible``: a lease,
    authorization, or resource conflict never appears here, only the
    issue's own prerequisite edges (a cycle, or an edge naming a node
    this project does not have, both count as "not ready", matching
    ``build_graph``'s own treatment). A caller that also needs lane/
    resource eligibility calls ``build_graph``/``graph_snapshot``
    directly, exactly as it already does for dispatch.

    A pure read, wrapped in its own savepoint so a standalone caller
    (no existing transaction) still gets one consistent snapshot across
    the several queries ``build_graph`` issues -- a nested ``SAVEPOINT``
    composes safely inside a caller's own open transaction too. Cheap
    enough to call once per project per tick: the same cost as
    ``build_graph`` itself, no heavier.
    """

    reader.execute("SAVEPOINT issue_dependency_readiness")
    try:
        # See the identical note in ``review_readiness`` above: this
        # reader answers DEPENDENCY readiness, which the capacity gate
        # cannot change.
        graph = build_graph(
            reader, project_key, now=now, slot_limit=resolve_slot_limit()
        )
    finally:
        reader.execute("RELEASE issue_dependency_readiness")

    cycle_group_by_member: dict[str, tuple[str, ...]] = {}
    for cycle in graph.cycles:
        for member in cycle:
            cycle_group_by_member[member] = cycle
    unresolved_by_node: dict[str, list[str]] = {}
    for node_id, missing in graph.unresolved:
        unresolved_by_node.setdefault(node_id, []).append(missing)
    nodes_by_id = {node.node_id: node for node in graph.nodes}

    result: dict[str, DependencyReadiness] = {}
    for node in graph.nodes:
        if node.kind != "issue" or node.issue_id is None:
            continue
        if node.dependency_ready:
            result[node.issue_id] = DependencyReadiness(ready=True, reason=None)
            continue
        if node.node_id in cycle_group_by_member:
            others = [
                member
                for member in cycle_group_by_member[node.node_id]
                if member != node.node_id
            ]
            reason = f"cycle with {', '.join(others)}"
        elif node.node_id in unresolved_by_node:
            missing = sorted(unresolved_by_node[node.node_id])[0]
            reason = f"unresolved prerequisite {missing}"
        else:
            unmet = sorted(
                prereq
                for prereq in node.prerequisites
                if nodes_by_id.get(prereq) is None
                or nodes_by_id[prereq].state != "done"
            )
            reason = f"waiting on {', '.join(unmet)}" if unmet else "blocked"
        result[node.issue_id] = DependencyReadiness(ready=False, reason=reason)
    return result
