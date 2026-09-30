"""CLI-facing helpers for the durable project work graph (INFRA-253).

A project's approved remaining roadmap must be a durable input to the
same graph the scheduler dispatches from and the dashboard's Graph
panel renders -- never a static document read once and forgotten. This
module is the one place a JSON roadmap document is turned into rows in
``project_work_graph.WorkGraphStore``: :func:`import_roadmap` validates
the document's node/edge identities, then compares each one against
what is already durable before writing anything, so a second import of
an unchanged document journals no new events (`work_graph.*`) at all --
idempotency by comparison, not by suppressing the store's own
protections.

Four invariants the importer enforces that the store itself does not
(the store trusts its caller):

* only ``roadmap:`` ids may be stored as nodes -- issue and packet
  nodes are always derived live from their own tables (see
  ``project_work_graph``'s module docstring); an edge, however, may
  freely name an ``issue:`` or ``packet:`` endpoint, since a roadmap
  item routinely gates or is gated by one of those;
* a ``done`` roadmap node's state is never silently regressed by a
  re-import -- the whole point of marking a milestone done durably is
  that reapplying an older roadmap document can never undo it -- unless
  the caller explicitly passes ``force=True``;
* (INFRA-265) an edge naming a ``roadmap:`` endpoint is refused --
  before anything is written -- unless that endpoint is either defined
  by a node in this same document or already durable for this project.
  Since INFRA-399 correction 66f453ee that rule lives in
  :func:`unresolved_roadmap_endpoint` and is shared with the
  ``work-graph upsert-edge`` CLI handler, which applies it against
  ``work_nodes`` for ``--project``.
  A roadmap document is a hand-authored dependency graph, so a typo'd
  or removed ``roadmap:`` id in one of its own edges is almost always a
  mistake worth failing the import over, not something to import and
  discover later in a graph snapshot; and
* (INFRA-265) the snapshot reads, both validation passes above, the
  changed-row comparison, every node/edge write, and every event they
  journal all happen inside ONE ``BEGIN IMMEDIATE`` transaction
  (``db.Database.transaction``), via the connection-scoped
  ``WorkGraphStore.upsert_node_in``/``upsert_edge_in`` primitives. SQLite
  serializes writers under ``BEGIN IMMEDIATE``, so two overlapping
  imports can never interleave: whichever acquires the lock second sees
  the first's fully committed rows in its own snapshot (making an
  identical second import a no-op, even when the two overlap), and a
  roadmap node this import validated as belonging to this project can
  never be moved out from under it -- to another project, dangling an
  edge this import is about to commit -- before this import's own
  node/edge writes land, because ``upsert_node``/``upsert_node_in``
  refuse to re-home an existing node to a different project instead of
  silently doing so via ``ON CONFLICT``.

An edge naming an ``issue:`` or ``packet:`` endpoint that resolves to
nothing (an id that has not been admitted/created yet, or never will
be) is a different case entirely -- both kinds are derived live and
routinely named ahead of the row that will eventually satisfy them, so
the importer always accepts them. ``project_work_graph.build_graph``
already has a durable, visible way to represent that once the edge is
imported (``WorkGraph.unresolved``), so there is no reason for the
importer to invent a second, silent one for those two kinds.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Container, Iterable
from dataclasses import dataclass
from typing import Any

from hermes_orchestrator import command_names
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_work_graph import (
    ROADMAP_STATES,
    WorkGraph,
    WorkGraphStore,
    released_from_cancelled_in,
)
from hermes_orchestrator.scheduler import DispatchSelection
from hermes_orchestrator.work_graph_render import NodeInspection

_EDGE_ENDPOINT_KINDS = ("roadmap:", "issue:", "packet:")

# INFRA-258 (slice 2): the ``mmdflux`` binary name/path to shell out to
# -- shared by the dashboard's Graph panel (``dashboard_sources``) and
# the ``work-graph show``/``inspect`` CLI surfaces so both resolve the
# exact same binary the same way. Defaults to the bare name ``mmdflux``
# (resolved via ``PATH``, exactly like ``MmdfluxRenderer``'s own
# default) when unset or blank.
#
# INFRA-394 stage 3: read as ``HARNESS_MMDFLUX_BIN`` first, then the
# ``HERMES_MMDFLUX_BIN`` spelling an existing shell profile or launchd
# plist may already set.
_MMDFLUX_BIN_ENV = "MMDFLUX_BIN"
_DEFAULT_MMDFLUX_BIN = "mmdflux"


def mmdflux_binary_from_env() -> str:
    """The configured ``mmdflux`` binary name/path for this process."""

    configured = command_names.env(_MMDFLUX_BIN_ENV, default="") or ""
    return configured.strip() or _DEFAULT_MMDFLUX_BIN


def renderable_graph(graph: WorkGraph) -> WorkGraph:
    """A copy of ``graph`` with edges trimmed to only those whose both
    endpoints resolve to a node actually present in ``graph.nodes`` --
    shared by the dashboard's Graph panel and every ``work-graph show
    --render ...`` CLI path so both guard the same way against the same
    defect.

    ``work_graph_render.emit_mermaid`` assumes every edge endpoint has
    an entry in the id map it builds from ``graph.nodes`` -- true for
    every edge the scheduler itself reasons about, but not for a
    genuinely dangling one (``WorkGraph.unresolved``: a roadmap document
    naming a prerequisite that was never imported, or named a typo'd
    id). Mermaid/mmdflux cannot draw an edge to a node that does not
    exist either way, so dropping it here for rendering purposes is the
    correct behavior, not a workaround -- the dangling edge stays fully
    visible everywhere else a caller already surfaces it (``work-graph
    show`` without ``--render``, ``graph.unresolved`` itself).
    """

    known_ids = {node.node_id for node in graph.nodes}
    edges = tuple(
        edge
        for edge in graph.edges
        if edge.from_node in known_ids and edge.to_node in known_ids
    )
    if edges == graph.edges:
        return graph
    return dataclasses.replace(graph, edges=edges)


def unresolved_roadmap_endpoint(
    endpoints: Iterable[str], *, known_roadmap_ids: Container[str]
) -> str | None:
    """INFRA-265's endpoint predicate, in ONE place.

    Returns the first endpoint that names a ``roadmap:`` node which is
    not known, or ``None`` when every endpoint resolves. ``issue:`` and
    ``packet:`` endpoints are exempt: both are derived live and
    routinely named ahead of the row that will eventually satisfy them,
    and ``work_nodes`` only ever holds ``roadmap:`` rows (see the module
    docstring).

    Correction 66f453ee (P2): both writers that take a ``roadmap:``
    endpoint from a human share this -- :func:`import_roadmap`, against
    this document's nodes plus what is already durable, and the
    ``work-graph upsert-edge`` CLI handler, against ``work_nodes`` for
    ``--project``. One predicate, two callers, no second
    representation.
    """

    for endpoint in endpoints:
        if endpoint.startswith("roadmap:") and endpoint not in known_roadmap_ids:
            return endpoint
    return None


class UnknownRoadmapEndpoint(ValueError):
    """Correction 66f453ee (P2): ``work-graph upsert-edge`` was asked for
    an edge whose ``roadmap:`` endpoint is not a node of ``--project``.

    A ``ValueError``, like :class:`WorkGraphImportError` and
    ``project_work_graph.MalformedNodeId`, so the CLI handler's existing
    ``except ValueError`` prints it and exits 2 while the refusal stays
    branchable by type. Nothing is written -- the check runs inside the
    handler's transaction, before any write -- and the message names the
    command that clears it.
    """

    def __init__(self, endpoint: str, *, project_key: str, field: str) -> None:
        self.endpoint = endpoint
        self.project_key = project_key
        self.field = field
        super().__init__(
            f"work_graph: {field} {endpoint!r} is not a roadmap node of "
            f"project {project_key!r}; add it first with "
            f"`work-graph upsert-node --project {project_key} "
            f"--node-id {endpoint} --title <title>` (or correct the "
            "endpoint -- check it was not truncated). Nothing was written."
        )


class WorkGraphImportError(ValueError):
    """One roadmap document failed validation.

    Always carries a single-line, operator-readable message -- the CLI
    prints ``str(error)`` to stderr verbatim and exits 2.
    """


@dataclass(frozen=True, slots=True)
class ImportReport:
    """What one :func:`import_roadmap` call actually did.

    ``nodes_upserted`` and ``edges_upserted`` name only the rows that
    were written because they differed from what was already durable
    (or did not exist yet); ``unchanged`` names every node id and
    ``"from->to"`` edge key that compared equal to its existing row and
    so was never written -- a full re-import of the same document
    reports every node and edge here and upserts nothing.
    ``unresolved`` is always empty as of INFRA-265: an edge whose
    ``roadmap:`` endpoint does not resolve against this document plus
    what was already durable now fails the whole import instead (see
    :class:`WorkGraphImportError` and the module docstring) -- the
    field is kept for callers/tests built against this shape, but
    nothing can populate it any more.

    INFRA-609: ``skipped_cancelled`` names every ``"from->to"`` edge the
    document asks for whose source node is cancelled and whose link a
    ``work_graph.cancelled_prerequisite_released`` event already
    released -- re-adding it would only have the next reconcile tick
    release it again, every cycle.
    """

    nodes_upserted: tuple[str, ...]
    edges_upserted: tuple[str, ...]
    unchanged: tuple[str, ...]
    unresolved: tuple[str, ...]
    skipped_cancelled: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "nodes_upserted": list(self.nodes_upserted),
            "edges_upserted": list(self.edges_upserted),
            "unchanged": list(self.unchanged),
            "unresolved": list(self.unresolved),
            "skipped_cancelled": list(self.skipped_cancelled),
        }


def _edge_key(from_node: str, to_node: str) -> str:
    return f"{from_node}->{to_node}"


def _validate_node_spec(spec: Any) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise WorkGraphImportError("work-graph import: each node must be an object")
    node_id = spec.get("node_id")
    if not isinstance(node_id, str) or not node_id:
        raise WorkGraphImportError("work-graph import: node missing node_id")
    if not node_id.startswith("roadmap:"):
        raise WorkGraphImportError(
            f"work-graph import: node {node_id!r} is not a roadmap: id "
            "-- only roadmap nodes may be stored"
        )
    title = spec.get("title")
    if not isinstance(title, str) or not title:
        raise WorkGraphImportError(
            f"work-graph import: node {node_id!r} missing title"
        )
    state = spec.get("state", "planned")
    if state not in ROADMAP_STATES:
        raise WorkGraphImportError(
            f"work-graph import: node {node_id!r} has unknown state {state!r}"
        )
    deliverable = spec.get("deliverable")
    if deliverable is not None and not isinstance(deliverable, str):
        raise WorkGraphImportError(
            f"work-graph import: node {node_id!r} has a non-string deliverable"
        )
    parked_reason = spec.get("parked_reason")
    if parked_reason is not None and not isinstance(parked_reason, str):
        raise WorkGraphImportError(
            f"work-graph import: node {node_id!r} has a non-string parked_reason"
        )
    issue_id = spec.get("issue_id")
    if issue_id is not None and not isinstance(issue_id, str):
        raise WorkGraphImportError(
            f"work-graph import: node {node_id!r} has a non-string issue_id"
        )
    claims = spec.get("claims", [])
    if not isinstance(claims, list) or not all(
        isinstance(claim, str) for claim in claims
    ):
        raise WorkGraphImportError(
            f"work-graph import: node {node_id!r} has non-string claims"
        )
    return {
        "node_id": node_id,
        "title": title,
        "deliverable": deliverable,
        "authorized": bool(spec.get("authorized", True)),
        "optional": bool(spec.get("optional", False)),
        "state": state,
        "parked_reason": parked_reason,
        "claims": tuple(claims),
        "issue_id": issue_id,
    }


def _validate_edge_spec(spec: Any) -> tuple[str, str]:
    if not isinstance(spec, dict):
        raise WorkGraphImportError("work-graph import: each edge must be an object")
    from_node = spec.get("from")
    to_node = spec.get("to")
    if not isinstance(from_node, str) or not from_node:
        raise WorkGraphImportError("work-graph import: edge missing 'from'")
    if not isinstance(to_node, str) or not to_node:
        raise WorkGraphImportError("work-graph import: edge missing 'to'")
    for endpoint in (from_node, to_node):
        if not endpoint.startswith(_EDGE_ENDPOINT_KINDS):
            raise WorkGraphImportError(
                f"work-graph import: edge endpoint {endpoint!r} is not a "
                "roadmap:/issue:/packet: id"
            )
    if from_node == to_node:
        raise WorkGraphImportError(
            f"work-graph import: a node cannot be its own prerequisite: "
            f"{from_node!r}"
        )
    return from_node, to_node


def import_roadmap(
    database: Database,
    *,
    project_key: str,
    document: dict[str, Any],
    events: EventStore,
    force: bool = False,
) -> ImportReport:
    """Import one roadmap JSON document into the durable work graph.

    Validates every identity first (raising :class:`WorkGraphImportError`
    before writing anything on any failure), then upserts only the
    nodes and edges that differ from what is already durable for
    ``project_key`` -- see the module docstring for the ``done``-state
    and unresolved-edge rules.
    """

    doc_project = document.get("project_key")
    if doc_project is not None and doc_project != project_key:
        raise WorkGraphImportError(
            f"work-graph import: document project_key {doc_project!r} does "
            f"not match --project {project_key!r}"
        )
    raw_nodes = document.get("nodes", [])
    raw_edges = document.get("edges", [])
    if not isinstance(raw_nodes, list):
        raise WorkGraphImportError("work-graph import: 'nodes' must be a list")
    if not isinstance(raw_edges, list):
        raise WorkGraphImportError("work-graph import: 'edges' must be a list")

    node_specs = [_validate_node_spec(spec) for spec in raw_nodes]
    edge_specs = [_validate_edge_spec(spec) for spec in raw_edges]

    store = WorkGraphStore(database, events=events)

    nodes_upserted: list[str] = []
    unchanged: list[str] = []
    edges_upserted: list[str] = []
    skipped_cancelled: list[str] = []

    # INFRA-265: everything from here on -- the existing-node/edge
    # snapshot, unknown-roadmap-endpoint validation, the done-state
    # regression guard, the changed-row comparison, and every node/edge
    # write and event -- runs inside ONE `BEGIN IMMEDIATE` transaction
    # (see the module docstring's fourth invariant). A validation
    # failure raises out of this block, which rolls the transaction back
    # with zero writes; the snapshot reads happen only after the
    # immediate write lock is held, so they are authoritative against
    # any concurrent importer/writer on another connection.
    with database.transaction() as connection:
        existing_node_rows = {
            str(row["node_id"]): row
            for row in connection.execute(
                "SELECT node_id, project_key, issue_id, title, deliverable, "
                "authorized, optional, state, owner_role, claims_json, "
                "parked_reason FROM work_nodes WHERE project_key = ?",
                (project_key,),
            ).fetchall()
        }
        existing_edge_pairs = {
            (str(row["from_node"]), str(row["to_node"]))
            for row in connection.execute(
                "SELECT from_node, to_node FROM work_edges WHERE project_key = ?",
                (project_key,),
            ).fetchall()
        }
        known_roadmap_ids = set(existing_node_rows) | {
            spec["node_id"] for spec in node_specs
        }

        # INFRA-265: refuse -- before writing a single row -- any edge
        # whose `roadmap:` endpoint is neither defined by a node in this
        # document nor already durable for this project. `issue:`/
        # `packet:` endpoints are exempt: both are derived live and
        # routinely named ahead of the row that will eventually satisfy
        # them (see module docstring).
        for from_node, to_node in edge_specs:
            unknown = unresolved_roadmap_endpoint(
                (from_node, to_node), known_roadmap_ids=known_roadmap_ids
            )
            if unknown is not None:
                raise WorkGraphImportError(
                    "work-graph import: edge references unknown roadmap "
                    f"node {unknown!r}"
                )

        for spec in node_specs:
            node_id = spec["node_id"]
            existing = existing_node_rows.get(node_id)
            desired_state = spec["state"]
            if (
                existing is not None
                and str(existing["state"]) == "done"
                and desired_state != "done"
                and not force
            ):
                # Never regress a done roadmap node without an explicit
                # --force: every other field below still updates
                # normally.
                desired_state = "done"

            desired = {
                "project_key": project_key,
                "issue_id": spec["issue_id"],
                "title": spec["title"],
                "deliverable": spec["deliverable"],
                "authorized": int(spec["authorized"]),
                "optional": int(spec["optional"]),
                "state": desired_state,
                "owner_role": None,
                "claims_json": json.dumps(list(spec["claims"])),
                "parked_reason": spec["parked_reason"],
            }
            if existing is not None:
                current = {
                    "project_key": str(existing["project_key"]),
                    "issue_id": existing["issue_id"],
                    "title": str(existing["title"]),
                    "deliverable": existing["deliverable"],
                    "authorized": int(existing["authorized"]),
                    "optional": int(existing["optional"]),
                    "state": str(existing["state"]),
                    "owner_role": existing["owner_role"],
                    "claims_json": str(existing["claims_json"]),
                    "parked_reason": existing["parked_reason"],
                }
                if current == desired:
                    unchanged.append(node_id)
                    continue

            try:
                store.upsert_node_in(
                    connection,
                    node_id=node_id,
                    project_key=project_key,
                    title=spec["title"],
                    issue_id=spec["issue_id"],
                    deliverable=spec["deliverable"],
                    authorized=spec["authorized"],
                    optional=spec["optional"],
                    state=desired_state,
                    claims=spec["claims"],
                    parked_reason=spec["parked_reason"],
                )
            except ValueError as error:
                # (INFRA-265) a roadmap node this import needs belongs,
                # durably, to a different project -- refuse the whole
                # import rather than move it out from under whoever else
                # is relying on it.
                raise WorkGraphImportError(str(error)) from error
            nodes_upserted.append(node_id)

        for from_node, to_node in edge_specs:
            if (from_node, to_node) in existing_edge_pairs:
                unchanged.append(_edge_key(from_node, to_node))
                continue
            if released_from_cancelled_in(
                connection, from_node=from_node, to_node=to_node
            ):
                # INFRA-609: the cancellation already released this
                # link; re-adding it would undo that every tick.
                skipped_cancelled.append(_edge_key(from_node, to_node))
                continue
            try:
                store.upsert_edge_in(
                    connection,
                    from_node=from_node,
                    to_node=to_node,
                    project_key=project_key,
                )
            except ValueError as error:
                # Sol correction 93638ab7: an identical endpoint pair
                # already durable for ANOTHER project is that project's
                # edge; refuse the whole import (zero writes -- the
                # transaction rolls back) rather than re-home it.
                raise WorkGraphImportError(str(error)) from error
            edges_upserted.append(_edge_key(from_node, to_node))

    # Every `roadmap:` edge endpoint was already proven resolvable
    # above, so nothing can populate `unresolved` any more -- kept as an
    # empty tuple for callers/tests built against this shape (see
    # ImportReport docstring).
    return ImportReport(
        nodes_upserted=tuple(nodes_upserted),
        edges_upserted=tuple(edges_upserted),
        unchanged=tuple(sorted(unchanged)),
        unresolved=(),
        skipped_cancelled=tuple(skipped_cancelled),
    )


def render_show(graph: WorkGraph, selection: DispatchSelection) -> str:
    """Render a compact, human-readable view of one graph snapshot.

    Used by ``work-graph show`` without ``--json``; every field the
    scheduler and the dashboard's Graph panel base a decision on
    (state, eligibility, parked reason, the chosen dispatch set, and
    why nothing was dispatched) is visible in this one block.
    """

    lines = [f"project {graph.project_key} as of {graph.as_of}"]
    # INFRA-410: a durable operator pause is named FIRST, before the
    # node listing -- the nodes below it are all "not eligible" for
    # this one project-wide reason, which an operator should not have
    # to reconstruct from the wait reason at the bottom.
    if graph.pause is not None:
        lines.append(f"  {graph.pause.describe()}")
    if not graph.nodes:
        lines.append("  (no nodes)")
    for node in graph.nodes:
        eligibility = "eligible" if node.node_id in graph.eligible else "not eligible"
        line = f"  {node.node_id} [{node.kind}] state={node.state} {eligibility}"
        if node.parked_reason:
            line += f" parked_reason={node.parked_reason}"
        lines.append(line)
    lines.append("edges:")
    if not graph.edges:
        lines.append("  (none)")
    for edge in graph.edges:
        lines.append(f"  {edge.from_node} -> {edge.to_node}")
    lines.append(
        "dispatch selected: "
        + (", ".join(selection.selected) if selection.selected else "(none)")
    )
    if selection.skipped:
        lines.append(
            "dispatch skipped: "
            + ", ".join(
                f"{node_id} ({reason})"
                for node_id, reason in sorted(selection.skipped.items())
            )
        )
    lines.append(f"wait reason: {selection.wait_reason or '(none)'}")
    return "\n".join(lines)


def inspection_as_dict(inspection: NodeInspection) -> dict[str, Any]:
    """``NodeInspection`` as a JSON-serializable mapping, for
    ``work-graph inspect --json``."""

    return {
        "node_id": inspection.node_id,
        "kind": inspection.kind,
        "title": inspection.title,
        "deliverable": inspection.deliverable,
        "state": inspection.state,
        "dispatch_eligible": inspection.dispatch_eligible,
        "parked_reason": inspection.parked_reason,
        "claims": list(inspection.claims),
        "priority": inspection.priority,
        "owner_role": inspection.owner_role,
        "owner_session": inspection.owner_session,
        "dependencies": list(inspection.dependencies),
        "dependents": list(inspection.dependents),
        "parent_node_id": inspection.parent_node_id,
    }


def render_inspect(inspection: NodeInspection) -> str:
    """A compact, human-readable view of one node inspection -- every
    field a Codex/browser surface (or an operator at a terminal) needs
    to understand why a node is (or is not) dispatch-eligible right
    now, and what depends on it. The trailing ``parent`` line (INFRA-349
    vertical A) names this node's graph-visible parent task -- e.g. a
    packet's own parent issue, since a packet is a subtask of its parent
    issue task -- read-only display, never a factor in the eligibility
    text above it."""

    claims = ", ".join(inspection.claims) if inspection.claims else "(none)"
    prereqs = (
        ", ".join(inspection.dependencies) if inspection.dependencies else "(none)"
    )
    dependents = (
        ", ".join(inspection.dependents) if inspection.dependents else "(none)"
    )
    priority = "(none)" if inspection.priority is None else str(inspection.priority)
    return "\n".join(
        [
            f"node {inspection.node_id} [{inspection.kind}] "
            f"state={inspection.state}",
            f"title: {inspection.title}",
            f"deliverable: {inspection.deliverable or '(none)'}",
            "eligible: " + ("yes" if inspection.dispatch_eligible else "no"),
            f"parked_reason: {inspection.parked_reason or '(none)'}",
            f"priority: {priority}",
            f"claims: {claims}",
            f"owner: {inspection.owner_role or '(none)'}/"
            f"{inspection.owner_session or '(none)'}",
            f"prerequisites: {prereqs}",
            f"dependents: {dependents}",
            f"parent: {inspection.parent_node_id or '(none)'}",
        ]
    )
