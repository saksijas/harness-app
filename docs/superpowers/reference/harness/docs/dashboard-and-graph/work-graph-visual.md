# Work graph visual rendering (slice 1: renderer adapter)

INFRA-258 adds a visual rendering path for the project work graph
documented in `docs/operations/work-graph.md`. This is slice 1: a pure
adapter module, `hermes_orchestrator.work_graph_render`, that turns a
`WorkGraph` into Mermaid text and, when the `mmdflux` binary is available,
into rendered text/SVG plus MMDS geometry. Nothing in this slice is wired
into the dashboard or CLI yet -- that is slice 2.

## Architecture: state.db and `build_graph` remain the only truth

The renderer never reads the database and never computes readiness or
dispatch eligibility. It takes an already-built `WorkGraph` -- the same
object `project_work_graph.build_graph(database, project_key, now=...)`
already produces for the scheduler and the dashboard's text `Graph`
section -- and only reshapes it for display:

1. **`emit_mermaid(graph)`** walks `graph.nodes` and `graph.edges` (no
   other input) and emits a deterministic `flowchart LR` Mermaid document,
   plus the id map from each work-graph `node_id` (`issue:INFRA-1`,
   `packet:<uuid>`, `roadmap:<slug>`) to the Mermaid-safe identifier used
   in the text (`issue_INFRA_1`, etc). Determinism matters here for the
   same reason it matters for `WorkGraph.as_dict()`: a caller that rebuilds
   the graph after a restart, or polls it in a loop, gets byte-identical
   Mermaid text as long as the underlying rows haven't changed -- there is
   no independent rendering state to drift out of sync with the database.
2. **`MmdfluxRenderer`** shells out to the `mmdflux` CLI to turn that
   Mermaid text into a Unicode/ASCII text diagram, an SVG, or MMDS
   (Mermaid Diagram Structure) JSON. It is a thin subprocess wrapper --
   temp `.mmd` file in, `NO_COLOR=1`, a timeout, stdout/stderr captured
   into a typed `MmdfluxError` on any non-zero exit, timeout, or missing
   binary.
3. **`inspect_node(graph, node_id)`** is a pure lookup over the same
   `WorkGraph` -- dependencies (incoming edges' sources), dependents
   (outgoing edges' targets), evidence (state, dispatch eligibility,
   parked reason, claims, priority, deliverable), and owner
   (`owner_role`/`owner_session`). It never touches `mmdflux` or the
   database either.

Because every one of these is a pure function of an already-built
`WorkGraph` (or, for the renderer, of the Mermaid text derived from one),
none of slice 1 can disagree with the scheduler's or the dashboard's
picture of the graph -- there is exactly one graph, computed exactly one
way, and this module only ever redraws it.

## Why `mmdflux` is primary, and what MMDS is for

`mmdflux` (https://github.com/kevinswiber/mmdflux, `mmds` spec at
`docs/mmds.md` in that repo) is a small, fast, dependency-free Rust CLI
that already speaks Mermaid -- the same diagram language this module
emits -- and produces three things from one input: a text/ASCII rendering
for a terminal or Codex-style transcript, an SVG for a browser, and MMDS
JSON, a structured layout description (node positions/sizes, edge
routing, per-node style classes, and rank information from its own
`network-simplex` layout engine). MMDS is the piece that makes slice 2's
planned hit-testing and click-to-inspect interaction possible without
re-implementing layout: rather than the dashboard guessing where a node
landed on screen, `mmdflux --format mmds` reports it directly, and
`work_graph_render.MmdsDocument` remaps every id in that report back to
the work-graph's own `node_id`s via the `MermaidDocument.id_map` produced
alongside the Mermaid text.

Concretely, the MMDS shape observed from the installed `mmdflux 2.6.1`
binary (`mmdflux --format mmds sample.mmd`) is:

```json
{
  "version": 1,
  "profiles": ["mmds-core-v1", "mmdflux-text-v1", "mmdflux-node-style-v1", "mmdflux-text-metrics-v1"],
  "extensions": {
    "org.mmdflux.node-style.v1": {
      "nodes": {
        "<mermaid-id>": {
          "classNames": ["state_running", "role_lead"],
          "color": "#0b3d91",
          "fill": "#d0ebff",
          "stroke": "#5f3dc4",
          "stroke-width": "3px"
        }
      }
    },
    "org.mmdflux.render.text.v1": {
      "projection": {
        "edge_waypoints": { "<edge-index-as-string>": [{ "rank": 1, "x": 0.0, "y": 0.0 }] },
        "label_positions": {},
        "node_ranks": { "<mermaid-id>": 0 }
      }
    }
  },
  "nodes": [
    { "id": "<mermaid-id>", "label": "...", "position": { "x": 0.0, "y": 0.0 }, "size": { "width": 0.0, "height": 0.0 } }
  ],
  "edges": [
    { "id": "e0", "source": "<mermaid-id>", "target": "<mermaid-id>" }
  ]
}
```

Notably: `edges` carries no waypoints itself -- a routed bend only shows
up in the `mmdflux-text-v1` extension's `edge_waypoints`, keyed by the
edge's *position in the `edges` array* (as a string), not by its `id`.
`work_graph_render.MmdsDocument.from_raw` accounts for this by enumerating
`edges` and looking up `edge_waypoints[str(index)]`. Both extensions
(`node-style`, `text`) are optional in principle -- absent-extension MMDS
still parses, with empty style/waypoint/rank data -- since `mmdflux`'s
profile list can vary by invocation flags or future version.

For hit-testing and painting the interactive graph, slice 2 should
consume MMDS geometry directly rather than re-deriving positions from the
SVG or reimplementing layout. SVG stays the render target for a
browser/Codex surface (it already contains real, styled, scalable
vectors); the plain-text/ASCII rendering (`mmdflux --format text|ascii`)
is a fallback only for a terminal that cannot show SVG. An `ascii-dag`
style fallback drawn by hand (not via `mmdflux`) should be treated as a
last resort -- only if a future terminal target genuinely cannot get
hit-testing or painting information from MMDS/SVG at all -- since it
would mean re-deriving layout this module already gets for free.

## Interaction model: borrowed shape, not borrowed state

Slice 2 is expected to borrow the familiar graph -> inspector -> command
interaction pattern many DAG/workflow visualizers use: click a node in the
rendered graph, see an inspector panel populated from that node's
evidence (exactly the shape `inspect_node` already returns), and issue a
command against it. Only the *interaction shape* is borrowed here -- the
inspector's content is always this project's own `WorkNode` fields
(`state`, `dispatch_eligible`, `parked_reason`, `claims`, `owner_role`,
`owner_session`, `priority`, `deliverable`), sourced from
`project_work_graph.build_graph`, never a foreign tool's notion of state,
readiness, or ownership. `NodeInspection.owner_session` itself always
carries the full, durable session identifier -- but the *rendered*
dashboard inspector shows only the established short form (`_short_id`,
the same truncation the pre-existing graph running row already uses for
a running node's owner session), never the complete identifier, since
the always-visible dashboard frame is the wrong place to spell out a
mutable session id in full.

## Rendered visual vocabulary

`emit_mermaid` applies two independent Mermaid classes to every node:

* A **state** class -- `state_planned`, `state_ready`, `state_running`,
  `state_blocked`, or `state_settled` (the last covering the three
  terminal-ish `WorkNode.state` values `done`, `cancelled`, and `review`
  with one shared style). The node's *label* always carries the exact
  `state` string regardless of which class it maps to, so a settled
  `done` node is never visually indistinguishable, in its text, from a
  settled `cancelled` one -- only their box styling is shared.
* An **owner-role** class -- `role_lead`, `role_implementer_child`,
  `role_merger`, or `role_none` -- bucketed from the free-form
  `owner_role` string `project_work_graph` already produces (`"lead"`,
  `"implementer-child:<model-tier>"`, anything containing `"merger"`, or
  `None`/anything else falling back to `role_none`).

### The exact Mermaid syntax mmdflux 2.6.1 actually preserves

Both classes must reach mmdflux as **two separate `class <id> <class>`
statements**, one per class, e.g.:

```
classDef state_running fill:#d0ebff,stroke:#1971c2,color:#0b3d91
classDef role_lead stroke-width:3px,stroke:#5f3dc4
class issue_INFRA_1 state_running
class issue_INFRA_1 role_lead
```

This was verified empirically against the installed `mmdflux 2.6.1`
binary with hand-written `.mmd` probes (per-node `id:::cls`, `class id
cls` with one class, `class id a,b`, separate `class id a` / `class id
b` lines, `style id fill:..,stroke:..`, and a single combined
classDef). The comma-joined form `class <id> a,b` -- which is what
`emit_mermaid` originally emitted, `state_class,role_class` on one
line -- is **silently dropped**: `mmdflux --format mmds` on that input
omits the `org.mmdflux.node-style.v1` extension from `profiles`
entirely, and `mmdflux --format svg` renders every node with the
library's plain default (`<g class="node default">`, `fill="white"
stroke="#333" stroke-width="1.00"`), never the state/role colors the
classDefs define. Two separate `class <id> <class>` statements for the
same node id, by contrast, are preserved and *merged*: the SVG node
carries both class names (`<g class="node default state_running
role_lead">`) and the merged style properties, with the **later**
statement's classDef properties winning on any conflict. `emit_mermaid`
relies on this merge order deliberately -- it emits the state class
first and the role class second, so the role classDef's `stroke`/
`stroke-width` (role is the "how it's owned" signal) overrides the
state classDef's `stroke` (state contributes `fill`/`color`), giving
every node a fill from its state and a stroke from its role in the same
rendered box. `style <id> fill:..,stroke:..` (bypassing classes
entirely) also works and was considered as a fallback, but classes are
preferred since they keep the palette centralized in the `classDef`
declarations rather than repeating literal colors per node.

Direction is `flowchart LR` (left to right). This was chosen over `TD`
because the roadmap -> issue -> packet prerequisite direction (an edge's
`from_node` must be `done` before its `to_node` is dependency-ready) reads
naturally left-to-right on a wide terminal or browser panel, matching how
`docs/operations/work-graph.md` already lists prerequisites before
dependents; a future slice is free to expose direction as a parameter
(`emit_mermaid(graph, direction=...)` already accepts one) if a
particular surface wants `TD` instead.

## Install note

`mmdflux` is installed at `~/.local/bin/mmdflux` (version
2.6.1) as a standalone release binary on this host -- there is no
Homebrew formula for it as of 2.6.1, so a fresh host needs the release
binary fetched and placed on `PATH` by hand (or `MmdfluxRenderer(binary=
"/absolute/path/to/mmdflux")` pointed at wherever it lands).
`MmdfluxRenderer.available()` resolves a bare name via `PATH` (via
`shutil.which`) and a path containing a separator directly, so either
form works without extra configuration.

## What slice 2 (dashboard integration) will consume

* `work_graph_render.render_work_graph(graph, renderer) ->
  RenderedWorkGraph` -- the single call slice 2 is expected to make per
  dashboard refresh, given the same `WorkGraph` the text `Graph` section
  already has. `RenderedWorkGraph.unavailable_reason` set (with `text`,
  `svg`, and `geometry` left `None`) is the exact signal slice 2 uses to
  fall back to the existing text `Graph` section unchanged -- this module
  makes no attempt to have the dashboard behave differently otherwise.
* `RenderedWorkGraph.geometry` (an `MmdsDocument`) for hit-testing: given a
  click position, slice 2 maps it to a `NodeGeometry` (already keyed by
  work-graph `node_id`, not a Mermaid id) and calls `inspect_node(graph,
  node_id)` for the inspector panel's content.
* `RenderedWorkGraph.svg` for a browser or Codex-style rendering surface.
* `MermaidDocument.id_map` for any surface that needs to go from a
  work-graph `node_id` to the identifier used in the Mermaid/SVG/MMDS
  output (e.g. targeting one node's `<g id="...">` in the SVG).

None of `dashboard_render.py`, `dashboard_sources.py`,
`project_work_graph.py`, or `scheduler.py` are touched by this slice; the
above is a description of the seam slice 2 will use, not a change made
here.

## Surfaces (slice 2)

Slice 2 wires slice 1's pure adapter into the dashboard's Graph section
and adds a `work-graph` CLI surface for Codex/browser callers.
`work_graph_render.py`, `project_work_graph.py`, and `scheduler.py`
remain untouched -- everything below only reshapes what those modules
already compute.

### Dashboard Graph section behavior

`dashboard_sources.WorkGraphFact` (the same fact the dashboard's Graph
section has always read) now carries two more fields:

* `rendered: RenderedWorkGraph | None` -- this tick's
  `work_graph_render.render_work_graph(graph, renderer)` result. Built
  fresh every snapshot (`DashboardSources.collect`) from one
  `MmdfluxRenderer` shared across every project this tick -- never
  cached across snapshots, and a mid-render `MmdfluxError` (the binary
  vanished, timed out, or rejected the graph's Mermaid after
  `available()` said yes) is caught and folded into the same
  `unavailable_reason` shape `render_work_graph` already uses for "no
  binary at all", so a flaky renderer never fails a whole dashboard
  tick.
* `inspector: NodeInspection | None` -- `work_graph_render.inspect_node`
  for this tick's selected node (see below), or `None` when there is
  nothing to select.

`dashboard_render._graph_fact_rows` picks one of two renderings per
fact, never both:

* **mmdflux available** (`fact.rendered.text` set,
  `unavailable_reason` `None`): the real mmdflux `text` rendering (node
  boxes and routed edges) is shown verbatim, one dashboard row per
  diagram line, prefixed with the project key like every other Graph
  row. Per-node state is already baked into each box's label by
  `emit_mermaid` (`"<kind>: <title> [<state>]"` -- the exact state
  string, e.g. `done`/`cancelled`/`review`, never the collapsed styling
  bucket), so no extra tagging is needed for state. A monochrome-safe
  legend line spells out the one thing the raw label can't show on its
  own: that `done`, `cancelled`, and `review` all share mmdflux's
  "settled" box styling even though their labels differ. A compact
  `<project> roles: <node>=<role>, ...` row (drawn from
  `WorkGraphFact.running`, the only nodes this fact actually knows an
  owner role for) makes owner role visible without depending on color.
  Finally, when a node is selected, its full inspector block is
  appended (see below).
* **mmdflux unavailable** (no `rendered`, or `unavailable_reason` set,
  or empty `text`): byte-identical to the pre-INFRA-258 text listing
  (running/eligible/blocked/dependency rows) -- no regression for a
  caller without the binary installed.

Both renderings share the exact same width/height budget discipline
`render_frame` already documents for the Graph section: Work is sized
first against its own full budget, Graph only ever reclaims Work's
unused trailing padding, and whatever doesn't fit is replaced by a
single deterministic `+N more` trailer (the status line, and the legend
line in the rendered case, are reserved and never trimmed away) --
Graph still never displaces a real Work row, mmdflux or not.

The renderer binary is resolved by `HERMES_MMDFLUX_BIN` (default
`mmdflux`, resolved via `PATH`) through
`work_graph_cli.mmdflux_binary_from_env()`, shared by both the
dashboard and the CLI so they always resolve the same binary the same
way; `DashboardSources(..., mmdflux_bin=...)` is the injectable-setting
override for a caller that has one on hand instead of (or in addition
to) the environment.

### Inspector selection source

There is no pre-existing durable "selected work-graph node" concept
anywhere in the dashboard or CLI -- `cmux-focus` focuses a cmux
*workspace* pane, a different kind of selection entirely, and neither
`dashboard_sources.py` nor `dashboard_render.py` had a "selected",
"focus", "cursor", or "attention" concept scoped to one graph node
before this slice. `dashboard_sources._resolve_selected_node` is the
minimal read-only selection source the spec calls for:

1. `HERMES_GRAPH_SELECTED_NODE`, when it names a node actually present
   in this project's graph this tick -- a stale or foreign id falls
   through to the next source rather than erroring.
2. Otherwise, the first node `select_dispatch` actually chose this
   round (`DispatchSelection.selected[0]`).
3. Otherwise `None` -- nothing to inspect this tick.

This never writes anything back anywhere; it is purely which node's
`NodeInspection` gets attached to this tick's `WorkGraphFact`.

### CLI usage

`work-graph show --project P` (no `--render`) is completely unchanged
-- the pre-INFRA-258 plain-text/`--json` listing.

`work-graph show --project P --render {mermaid,text,svg,mmds}` renders
the current snapshot through the slice-1 adapter instead:

* `--render mermaid` prints the deterministic Mermaid source
  (`emit_mermaid`) to stdout. Never needs the `mmdflux` binary.
* `--render text` prints mmdflux's own text/ASCII rendering to stdout.
* `--render svg` / `--render mmds` require `--output PATH` and write
  the SVG document / the raw MMDS JSON there (only ever to the
  caller-named path -- never a default location).
* `text`/`svg`/`mmds` all exit `2` with a message naming the
  configured binary when `mmdflux` is not available; `svg`/`mmds`
  without `--output` also exit `2` with a clear message, before ever
  invoking the binary.

`work-graph inspect --project P --node NODE_ID [--json]` prints
`work_graph_render.NodeInspection` for one node -- kind, state,
dispatch eligibility, parked reason, owner role/session, claims,
deliverable, prerequisites, and dependents. An unknown node id exits
`2` naming it. Never needs the `mmdflux` binary (it is a pure graph
lookup, same as `inspect_node` itself).

### Fallback

Every rendered surface degrades the same way: no `mmdflux` binary (or
one that stops working mid-render) means the dashboard shows the exact
pre-INFRA-258 text `Graph` section, and the CLI's `--render
text/svg/mmds` (never `mermaid`, and never plain `show`) exits non-zero
with a message naming the configured binary -- never a bare traceback,
and never a silently wrong picture of the graph.
