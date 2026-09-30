"""Visual rendering adapter for the project work graph (INFRA-258).

This module turns a :class:`~hermes_orchestrator.project_work_graph.WorkGraph`
(already computed by ``project_work_graph.build_graph`` -- the one durable
truth) into Mermaid text, then hands that text to ``mmdflux`` (a Rust CLI,
https://github.com/kevinswiber/mmdflux) for text/SVG rendering and for MMDS
(Mermaid Diagram Structure) JSON geometry.

Everything here is a pure adapter:

* :func:`emit_mermaid` never reads the database -- it only walks the
  ``WorkGraph`` object it is given.
* :class:`MmdfluxRenderer` never computes readiness, dispatch eligibility,
  or anything else the scheduler owns -- it only shells out to ``mmdflux``
  and parses what comes back.
* :func:`inspect_node` is a pure lookup over the graph's own nodes/edges.

Nothing in this module writes to the database, and nothing here is called
by the scheduler or the dashboard yet (that is slice 2 -- dashboard
integration -- out of scope for this file). See
``docs/operations/work-graph-visual.md`` for the architecture writeup.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hermes_orchestrator.project_work_graph import WorkGraph, WorkNode

# ---------------------------------------------------------------------------
# Mermaid emission
# ---------------------------------------------------------------------------

# One CSS-ish classDef body per rendered state class. ``done``, ``cancelled``
# and ``review`` all share the ``state_settled`` visual class -- they are
# all "no longer active work" for styling purposes -- but the node's *label*
# always carries its exact ``state`` string, never the collapsed class name,
# so "done" is never confused with "cancelled" by anyone reading the
# diagram.
_STATE_CLASS_DEFS: dict[str, str] = {
    "state_planned": "fill:#eceff1,stroke:#90a4ae,color:#263238",
    "state_ready": "fill:#d4f7dc,stroke:#2f9e44,color:#1b4332",
    "state_running": "fill:#d0ebff,stroke:#1971c2,color:#0b3d91",
    "state_blocked": "fill:#ffe3e3,stroke:#e03131,color:#7d1a1a",
    "state_settled": "fill:#e9ecef,stroke:#868e96,color:#343a40",
}

_STATE_TO_CLASS: dict[str, str] = {
    "planned": "state_planned",
    "ready": "state_ready",
    "running": "state_running",
    "blocked": "state_blocked",
    "review": "state_settled",
    "done": "state_settled",
    "cancelled": "state_settled",
}

# One classDef per owner-role bucket. Packet owner roles carry a model-tier
# suffix (``implementer-child:sonnet``) and roadmap/issue owner roles are
# free-form strings from elsewhere in the system (``lead``, ``merger``) --
# ``_role_class`` below buckets any of those into one of these four.
_ROLE_CLASS_DEFS: dict[str, str] = {
    "role_lead": "stroke-width:3px,stroke:#5f3dc4",
    "role_implementer_child": "stroke-width:3px,stroke:#0c8599",
    "role_merger": "stroke-width:3px,stroke:#e8590c",
    "role_none": "stroke-width:1px,stroke:#495057",
}

_UNSAFE_ID_CHARS = re.compile(r"[^A-Za-z0-9_]")


def _role_class(owner_role: str | None) -> str:
    """Bucket a free-form ``owner_role`` string into one of the four
    rendered role classes. An unrecognized or absent role is ``role_none``
    -- never an error, since ``owner_role`` is an open string elsewhere in
    the system."""

    if not owner_role:
        return "role_none"
    if owner_role.startswith("lead"):
        return "role_lead"
    if owner_role.startswith("implementer"):
        return "role_implementer_child"
    if "merger" in owner_role:
        return "role_merger"
    return "role_none"


def _sanitize_mermaid_id(node_id: str) -> str:
    return _UNSAFE_ID_CHARS.sub("_", node_id)


def _build_id_map(node_ids: Sequence[str]) -> dict[str, str]:
    """Map every work-graph ``node_id`` to a Mermaid-safe identifier,
    deterministically and reversibly. Ids are sorted first so the mapping
    (and any collision-breaking suffix) never depends on iteration order;
    a collision between two distinct node ids that sanitize to the same
    string (e.g. differing only in punctuation) is broken with a numeric
    suffix on whichever id sorts second, keeping the map one-to-one."""

    used: set[str] = set()
    mapping: dict[str, str] = {}
    for node_id in sorted(node_ids):
        base = _sanitize_mermaid_id(node_id)
        candidate = base
        counter = 2
        while candidate in used:
            candidate = f"{base}_{counter}"
            counter += 1
        used.add(candidate)
        mapping[node_id] = candidate
    return mapping


def _escape_label(text: str) -> str:
    return text.replace('"', "&quot;").replace("\n", " ").replace("\r", " ")


def _short_title(title: str, *, limit: int = 48) -> str:
    if len(title) <= limit:
        return title
    return title[: limit - 1].rstrip() + "…"


def _node_label(node: WorkNode) -> str:
    return _escape_label(f"{node.kind}: {_short_title(node.title)} [{node.state}]")


@dataclass(frozen=True, slots=True)
class MermaidDocument:
    """Emitted Mermaid source plus the id map used to derive it.

    ``id_map`` is keyed by work-graph ``node_id`` and valued by the
    Mermaid-safe identifier used in ``text`` -- callers that need the
    reverse direction (Mermaid id back to work-graph node id, e.g. when
    parsing MMDS geometry) build it by inverting this dict, which is safe
    because :func:`_build_id_map` guarantees a bijection.
    """

    text: str
    id_map: dict[str, str]


def emit_mermaid(graph: WorkGraph, *, direction: str = "LR") -> MermaidDocument:
    """Render ``graph`` as a deterministic ``flowchart`` Mermaid document.

    Direction defaults to left-to-right (``LR``); this reads naturally for
    the roadmap -> issue -> packet dependency direction most work graphs
    have. Output is fully sorted (nodes by ``node_id``, edges by
    ``(from_node, to_node)``, classDefs and class-applications in that same
    node order) so two graphs with identical content always produce
    byte-identical text -- restart consistency for the rendered form,
    matching the same guarantee ``WorkGraph.as_dict()`` already has.
    """

    nodes_sorted = sorted(graph.nodes, key=lambda node: node.node_id)
    edges_sorted = sorted(graph.edges, key=lambda edge: (edge.from_node, edge.to_node))
    id_map = _build_id_map([node.node_id for node in nodes_sorted])

    lines: list[str] = [f"flowchart {direction}"]
    for node in nodes_sorted:
        lines.append(f'  {id_map[node.node_id]}["{_node_label(node)}"]')
    for edge in edges_sorted:
        lines.append(f"  {id_map[edge.from_node]} --> {id_map[edge.to_node]}")
    for class_name in sorted(_STATE_CLASS_DEFS):
        lines.append(f"  classDef {class_name} {_STATE_CLASS_DEFS[class_name]}")
    for class_name in sorted(_ROLE_CLASS_DEFS):
        lines.append(f"  classDef {class_name} {_ROLE_CLASS_DEFS[class_name]}")
    for node in nodes_sorted:
        state_class = _STATE_TO_CLASS.get(node.state, "state_planned")
        role_class = _role_class(node.owner_role)
        # mmdflux 2.6.1 silently drops the ``mmdflux-node-style-v1``
        # extension for a comma-joined ``class <id> a,b`` assignment (every
        # node falls back to its default SVG style, verified empirically
        # against the installed binary -- see
        # docs/operations/work-graph-visual.md). Two separate ``class``
        # statements for the same node id are preserved and merged by the
        # binary instead, with the later statement's classDef properties
        # winning on conflict -- so the role line is emitted second,
        # letting its stroke/stroke-width override the state classDef's
        # stroke while the state classDef's fill (and color) still apply.
        lines.append(f"  class {id_map[node.node_id]} {state_class}")
        lines.append(f"  class {id_map[node.node_id]} {role_class}")

    return MermaidDocument(text="\n".join(lines) + "\n", id_map=id_map)


# ---------------------------------------------------------------------------
# mmdflux rendering
# ---------------------------------------------------------------------------


class MmdfluxError(RuntimeError):
    """A typed failure from invoking (or failing to invoke) ``mmdflux``.

    ``returncode`` is the process exit code, or ``-1`` for a failure that
    never got a process (binary not found, timed out). ``stderr`` is
    whatever the process printed, or a synthesized explanation for the
    ``-1`` cases.
    """

    def __init__(self, message: str, *, returncode: int, stderr: str) -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


@dataclass(frozen=True, slots=True)
class NodeGeometry:
    """One node's laid-out position and size, from MMDS core geometry,
    remapped from its Mermaid id back to its work-graph ``node_id``.
    ``rank`` comes from the ``mmdflux-text-v1`` extension's
    ``node_ranks`` projection and is ``None`` when that extension is
    absent."""

    node_id: str
    x: float
    y: float
    width: float
    height: float
    rank: int | None


@dataclass(frozen=True, slots=True)
class EdgeGeometry:
    """One edge's routed waypoints, remapped from Mermaid ids back to
    work-graph node ids. ``waypoints`` is empty when the
    ``mmdflux-text-v1`` extension is absent or supplies none for this
    edge (a straight edge with no bend)."""

    from_node: str
    to_node: str
    waypoints: tuple[tuple[float, float], ...] = ()


@dataclass(frozen=True, slots=True)
class NodeStyle:
    """One node's style, from the ``mmdflux-node-style-v1`` extension,
    remapped back to its work-graph ``node_id``."""

    node_id: str
    class_names: tuple[str, ...]
    fill: str | None


@dataclass(frozen=True, slots=True)
class MmdsDocument:
    """Parsed MMDS (Mermaid Diagram Structure) JSON, with every id already
    remapped from Mermaid identifiers back to work-graph node ids via the
    id map ``emit_mermaid`` produced. ``raw`` keeps the original parsed
    JSON for anything this adapter does not model (e.g. text-metrics),
    matching the "unknown/absent extensions tolerated" contract -- a
    caller that needs something this dataclass does not expose yet can
    still reach it from ``raw``."""

    nodes: tuple[NodeGeometry, ...]
    edges: tuple[EdgeGeometry, ...]
    node_styles: tuple[NodeStyle, ...]
    raw: dict[str, Any] = field(repr=False)

    @property
    def node_geometry(self) -> dict[str, NodeGeometry]:
        return {node.node_id: node for node in self.nodes}

    @classmethod
    def from_raw(cls, raw: dict[str, Any], id_map: dict[str, str]) -> MmdsDocument:
        """Parse ``raw`` MMDS JSON (as produced by ``mmdflux --format
        mmds``), remapping every Mermaid id it references back to a
        work-graph node id via ``id_map`` (work-graph id -> Mermaid id --
        inverted here). A Mermaid id absent from ``id_map`` is passed
        through unchanged rather than raising -- MMDS is tolerant of
        content this adapter did not itself emit (e.g. hand-authored
        Mermaid with subgraph/cluster ids)."""

        reverse = {mermaid_id: node_id for node_id, mermaid_id in id_map.items()}

        def to_work_id(mermaid_id: str) -> str:
            return reverse.get(mermaid_id, mermaid_id)

        extensions = raw.get("extensions") or {}
        text_ext = extensions.get("org.mmdflux.render.text.v1") or {}
        projection = text_ext.get("projection") or {}
        node_ranks: dict[str, int] = projection.get("node_ranks") or {}
        edge_waypoints: dict[str, list[dict[str, Any]]] = (
            projection.get("edge_waypoints") or {}
        )

        style_ext = extensions.get("org.mmdflux.node-style.v1") or {}
        style_nodes: dict[str, dict[str, Any]] = style_ext.get("nodes") or {}

        nodes = tuple(
            sorted(
                (
                    NodeGeometry(
                        node_id=to_work_id(str(entry["id"])),
                        x=float(entry["position"]["x"]),
                        y=float(entry["position"]["y"]),
                        width=float(entry["size"]["width"]),
                        height=float(entry["size"]["height"]),
                        rank=(
                            int(node_ranks[str(entry["id"])])
                            if str(entry["id"]) in node_ranks
                            else None
                        ),
                    )
                    for entry in raw.get("nodes", [])
                ),
                key=lambda geometry: geometry.node_id,
            )
        )

        edges_raw = raw.get("edges", [])
        edges = tuple(
            sorted(
                (
                    EdgeGeometry(
                        from_node=to_work_id(str(entry["source"])),
                        to_node=to_work_id(str(entry["target"])),
                        waypoints=tuple(
                            (float(point["x"]), float(point["y"]))
                            for point in edge_waypoints.get(str(index), [])
                        ),
                    )
                    for index, entry in enumerate(edges_raw)
                ),
                key=lambda geometry: (geometry.from_node, geometry.to_node),
            )
        )

        node_styles = tuple(
            sorted(
                (
                    NodeStyle(
                        node_id=to_work_id(mermaid_id),
                        class_names=tuple(style.get("classNames", [])),
                        fill=style.get("fill"),
                    )
                    for mermaid_id, style in style_nodes.items()
                ),
                key=lambda style: style.node_id,
            )
        )

        return cls(nodes=nodes, edges=edges, node_styles=node_styles, raw=raw)


class MmdfluxRenderer:
    """Adapter over the ``mmdflux`` CLI: Mermaid text in, text/SVG/MMDS
    out. Never computes anything about the work graph itself -- it only
    shells out and parses what comes back."""

    def __init__(self, binary: str | Path = "mmdflux", *, timeout: float = 15.0):
        self._binary = str(binary)
        self._timeout = timeout

    @property
    def binary(self) -> str:
        return self._binary

    def available(self) -> bool:
        """Whether the configured binary can actually be invoked --
        resolved via ``PATH`` for a bare name, or checked directly for a
        path (absolute or relative) that contains a separator, exactly as
        ``shutil.which`` already distinguishes the two cases."""

        return shutil.which(self._binary) is not None

    def _run(self, mermaid: str, output_format: str) -> str:
        if not self.available():
            raise MmdfluxError(
                f"mmdflux binary not available: {self._binary!r}",
                returncode=-1,
                stderr="",
            )
        fd, path_str = tempfile.mkstemp(suffix=".mmd")
        path = Path(path_str)
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(mermaid)
            env = dict(os.environ)
            env["NO_COLOR"] = "1"
            try:
                result = subprocess.run(
                    [self._binary, "--format", output_format, str(path)],
                    capture_output=True,
                    text=True,
                    timeout=self._timeout,
                    env=env,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise MmdfluxError(
                    f"mmdflux timed out after {self._timeout}s "
                    f"(format={output_format})",
                    returncode=-1,
                    stderr=str(exc),
                ) from exc
        finally:
            path.unlink(missing_ok=True)

        if result.returncode != 0:
            raise MmdfluxError(
                f"mmdflux exited {result.returncode} (format={output_format})",
                returncode=result.returncode,
                stderr=result.stderr,
            )
        return result.stdout

    def render_text(self, mermaid: str) -> str:
        return self._run(mermaid, "text")

    def render_svg(self, mermaid: str) -> str:
        return self._run(mermaid, "svg")

    def render_mmds(self, document: MermaidDocument) -> MmdsDocument:
        """Render ``document.text`` to MMDS JSON and parse it, remapping
        every geometry entry back to work-graph node ids via
        ``document.id_map``. Takes the full :class:`MermaidDocument`
        (rather than bare text, unlike :meth:`render_text`/
        :meth:`render_svg`) because the id map is required to make the
        parsed geometry meaningful to a work-graph caller."""

        raw = json.loads(self._run(document.text, "mmds"))
        return MmdsDocument.from_raw(raw, document.id_map)


# ---------------------------------------------------------------------------
# Node inspection
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class NodeInspection:
    """Everything a graph/inspector UI would show about one node: its
    dependency structure (derived purely from the graph's own edges, not
    from ``WorkNode.prerequisites`` -- both agree in practice, but this is
    computed independently as the spec requires), its evidence (state,
    eligibility, why it is parked, its claims and priority), and who owns
    it right now."""

    node_id: str
    kind: str
    title: str
    deliverable: str | None
    state: str
    dispatch_eligible: bool
    parked_reason: str | None
    claims: tuple[str, ...]
    priority: int | None
    owner_role: str | None
    owner_session: str | None
    dependencies: tuple[str, ...]
    dependents: tuple[str, ...]
    # INFRA-349 (vertical A): this node's graph-visible parent, e.g. a
    # packet's parent issue node id -- read-only, sourced from
    # ``WorkNode.parent_node_id`` (a ``kind='parent'`` work_edges row),
    # never from ``dependencies``/``dependents`` above (those stay
    # ``kind='prerequisite'`` only). ``None`` when the node has no
    # parent edge.
    parent_node_id: str | None = None


def inspect_node(graph: WorkGraph, node_id: str) -> NodeInspection:
    """Look up ``node_id`` in ``graph`` and describe it fully. Raises
    ``KeyError`` for a node id not present in this graph -- there is no
    silent "unknown node" result, since a caller resolving a click on a
    rendered diagram always has an id that came from that same graph's own
    id map."""

    nodes_by_id: dict[str, WorkNode] = {node.node_id: node for node in graph.nodes}
    if node_id not in nodes_by_id:
        raise KeyError(node_id)
    node = nodes_by_id[node_id]

    dependencies = tuple(
        sorted(edge.from_node for edge in graph.edges if edge.to_node == node_id)
    )
    dependents = tuple(
        sorted(edge.to_node for edge in graph.edges if edge.from_node == node_id)
    )

    return NodeInspection(
        node_id=node.node_id,
        kind=node.kind,
        title=node.title,
        deliverable=node.deliverable,
        state=node.state,
        dispatch_eligible=node.dispatch_eligible,
        parked_reason=node.parked_reason,
        claims=node.claims,
        priority=node.priority,
        owner_role=node.owner_role,
        owner_session=node.owner_session,
        dependencies=dependencies,
        dependents=dependents,
        parent_node_id=node.parent_node_id,
    )


# ---------------------------------------------------------------------------
# Combined render
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RenderedWorkGraph:
    """The full rendered bundle for one graph snapshot: the Mermaid source
    and its id map always present, text/SVG/geometry present only when
    ``renderer.available()`` was true at render time. A caller (the
    dashboard, in slice 2) checks ``unavailable_reason`` and falls back to
    the existing text ``Graph`` section when it is set, rather than
    raising."""

    mermaid: str
    id_map: dict[str, str]
    text: str | None
    svg: str | None
    geometry: MmdsDocument | None
    unavailable_reason: str | None = None


def render_work_graph(
    graph: WorkGraph, renderer: MmdfluxRenderer
) -> RenderedWorkGraph:
    """Emit ``graph`` as Mermaid and render it through ``renderer``.

    Never touches the database, never recomputes readiness or dispatch
    eligibility (those are already baked into ``graph`` by
    ``project_work_graph.build_graph``), and never raises for an
    unavailable renderer -- that is reported via ``unavailable_reason``
    with ``text``/``svg``/``geometry`` left ``None`` so a caller can fall
    back to the plain-text graph section unconditionally.
    """

    document = emit_mermaid(graph)
    if not renderer.available():
        return RenderedWorkGraph(
            mermaid=document.text,
            id_map=document.id_map,
            text=None,
            svg=None,
            geometry=None,
            unavailable_reason=f"mmdflux binary not available: {renderer.binary!r}",
        )

    text = renderer.render_text(document.text)
    svg = renderer.render_svg(document.text)
    geometry = renderer.render_mmds(document)
    return RenderedWorkGraph(
        mermaid=document.text,
        id_map=document.id_map,
        text=text,
        svg=svg,
        geometry=geometry,
        unavailable_reason=None,
    )
