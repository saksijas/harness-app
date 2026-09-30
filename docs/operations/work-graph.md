# Project work graph

Canonical terms: this runbook's `issue:` node is the canonical Work Item;
its `packet:` node is the canonical Slice; its `roadmap:` node is a
planned-but-not-yet-admitted unit of work that becomes an ordinary Work Item
once admitted -- not a `follow_up`, which the canonical contract reserves for
a new Work Item admitted specifically from a Completion Check's own
discoveries (Section 5, the Remainder rule). Every CLI command, table name,
and node-id grammar below keeps its current name verbatim -- only the
underlying concepts map to canonical vocabulary. See
`docs/superpowers/specs/2026-09-08-harness-canonical-contract.md` Section 5
(lifecycle) and Section 14 (projection table).

The project work graph (INFRA-253) is the one durable graph of *all*
approved remaining work for a project -- not only admitted issues. It
covers three kinds of node, each with its own identity grammar:

* `issue:<ID>` -- an admitted Linear issue lane, derived live from
  `admitted_issues`. Never stored by this command; it always reflects
  that table's current row.
* `packet:<id>` -- a work slice (a subagent packet), derived live from
  `subagent_packets`, whose `depends_on_json` already supplies its
  prerequisite edges. Never stored either.
* `roadmap:<slug>` -- work that is approved but is not yet an issue or
  a packet (a candidate submission, a canary, a follow-on milestone). A
  roadmap node's fields (title, deliverable, state, authorization,
  claims, parked reason) live in the `work_nodes` table and are the
  only kind this command's `import`/`upsert-node`/`set-state` actually
  write.

A directed prerequisite edge, `from_node -> to_node`, means `from_node`
must reach `state = done` before `to_node` is dependency-ready. Either
side of an edge may name any of the three id grammars above -- a
roadmap item routinely gates, or is gated by, a packet or an issue. An
edge naming a node that turns out not to exist anywhere is not an
error: it shows up as an unresolved prerequisite in the graph snapshot
(`WorkGraph.unresolved`) rather than silently vanishing, so a stale or
mistyped id is always visible.

## Readiness vs. eligibility

Two separate questions are asked about every node:

* **dependency readiness** -- are all of this node's prerequisites
  themselves `done`, with no cycle and no unresolved prerequisite in
  the way? This is a pure function of the graph's edges and states,
  independent of capacity.
* **dispatch eligibility** -- could this node actually be dispatched
  right now? Dependency readiness, plus authorization (an `optional`
  or explicitly unauthorized node is never eligible), plus the absence
  of a resource conflict (a shared file, worktree, or branch claim with
  something already running or already selected this round), plus
  available capacity (packet/issue slot headroom).

`work-graph show` prints both: a node's `state`, whether it is in the
snapshot's `eligible` set, and -- whenever it is not eligible -- a
concrete `parked_reason` (`"blocked: <reason>"`, `"not authorized
(optional)"`, `"waiting on <prerequisite>"`, `"cycle with <...>"`, a
claim conflict, or an exhausted slot count).

## The roadmap is a durable input, not a static document

`docs/roadmap/<project>.work-graph.json` is a checked-in *source*
document, not the graph itself. Importing it writes rows into
`work_nodes`/`work_edges`; the graph the scheduler dispatches from and
the dashboard's Graph panel renders is always read back from those
durable rows (via `project_work_graph.build_graph`), never from the
file. Re-importing the same file is safe and idempotent: every node and
edge is compared against what is already durable before anything is
written, so an unchanged re-import upserts nothing and journals no new
`work_graph.*` events. A roadmap node already marked `done` is never
silently regressed by a re-import (e.g. after checking out an older
copy of the roadmap file) -- pass `--force` to explicitly allow that
one node's downgrade.

## The scheduler and the dashboard share one snapshot

`hermes_orchestrator.scheduler.graph_snapshot(database, project_key,
now=...)` builds the graph once and selects the runnable dispatch set
from it (`select_dispatch`) in the same call. Both the idle-boundary
issue activation path and `work-graph show` call this one function --
there is no second, independently-derived notion of "what can run
next." A database without the INFRA-253 migration, or any failure
building the graph, falls back to ranking `admitted_issues` alone
rather than blocking dispatch.

## Commands

```
# Print the current graph and dispatch selection.
hermes-orchestrator work-graph show --project agent-orchestration
hermes-orchestrator work-graph show --project agent-orchestration --json

# Import (or re-import) a roadmap document. Idempotent; --force allows
# downgrading a node already marked done.
hermes-orchestrator work-graph import \
    --project agent-orchestration \
    --file docs/roadmap/agent-orchestration.work-graph.json
hermes-orchestrator work-graph import --project agent-orchestration \
    --file docs/roadmap/agent-orchestration.work-graph.json --force

# Create or update one roadmap node by hand (e.g. an ad hoc milestone
# not yet worth adding to the checked-in document).
hermes-orchestrator work-graph upsert-node \
    --project agent-orchestration \
    --node-id roadmap:example-slug \
    --title "Example milestone" \
    --deliverable "PR from slice/example" \
    --claim branch:slice/example \
    --state planned

# Add or update one prerequisite edge (from -> to).
hermes-orchestrator work-graph upsert-edge \
    --project agent-orchestration \
    --from roadmap:example-prereq --to roadmap:example-slug

# Remove exactly one edge (from -> to, of one kind). `--kind` defaults
# to `prerequisite`, so with `--kind` omitted a `parent` edge on the
# same pair is NOT the one removed -- and the no-op message tells you
# which kinds that pair does have. Idempotent: an absent edge is a no-op
# (exit 0), never a refusal, and the sibling `kind` on the same endpoint
# pair is untouched. An edge owned by a DIFFERENT `--project` is also a
# no-op, and the message names the owning project. This is the clearing
# command for an edge whose endpoints are already malformed, so it
# does NOT re-validate their shape -- quote the endpoints.
hermes-orchestrator work-graph remove-edge \
    --project agent-orchestration \
    --from 'roadmap:example-prereq' --to 'roadmap:example-slug'
hermes-orchestrator work-graph remove-edge \
    --project agent-orchestration \
    --from 'packet:0f3c9a' --to 'issue:INFRA-399' --kind parent --json

# Advance (or block) one roadmap node's durable state.
hermes-orchestrator work-graph set-state \
    --project agent-orchestration \
    --node-id roadmap:example-slug --state done
hermes-orchestrator work-graph set-state \
    --project agent-orchestration \
    --node-id roadmap:example-slug --state blocked \
    --reason "external event: waiting on partner team"
```

### Node id shape (INFRA-399)

Every edge endpoint `upsert-edge` (and the importer) writes must be
`<namespace>:<identifier>`: a lowercase namespace (`roadmap`, `issue`,
`packet`), a colon, then an identifier of letters, digits, `.`, `_`,
`-` or **further `:` segments**, which **starts and ends on a letter or
digit** and contains no whitespace -- e.g. `roadmap:ao-393`,
`roadmap:pr2:1all-3046`, `roadmap:agent-orchestration:infra-215-wiring-candidate`,
`issue:INFRA-399`, `packet:0f3c9a`. Multi-segment ids are the normal
case, not an exception: most live roadmap ids are
`roadmap:<project>:<slug>`. A bad endpoint is refused with exit `2`,
naming the offending value, and writes nothing at all (no row, no
event).

### Roadmap endpoints must exist (INFRA-399 correction 66f453ee)

Shape is not enough: a truncation that still ends on a letter or digit
(`roadmap:ao-39` for `roadmap:ao-393`) is perfectly shaped and still
dangling. So `upsert-edge` also refuses -- exit `2`, nothing written --
an edge whose `roadmap:` endpoint is **not already a node of
`--project`**, using the same predicate the roadmap importer has
enforced since INFRA-265. The refusal names the clearing command:

```bash
hermes-orchestrator work-graph upsert-node \
    --project agent-orchestration \
    --node-id roadmap:example-prereq --title "Example prereq"
```

A pair that is already durable under ANOTHER project is refused for
that reason instead, before this check runs: its endpoints are usually
not nodes of `--project` either, but adding them would not help -- the
pair is not this project's to move. Clear that one with
`work-graph remove-edge` in the OWNING project, then re-upsert.

`issue:` and `packet:` endpoints are **exempt**, exactly as in the
importer: `work_nodes` only ever holds `roadmap:` rows, both kinds are
derived live, and a `packet:` -> `issue:` parent edge routinely names
endpoints no node row will ever hold. A forward reference to a roadmap
node that has not been imported yet is *not* ordinary -- add the node
first (one command, above), or import the document that defines it.

**Scope.** Both checks run on the two paths an operator or a document
drives: the `work-graph upsert-edge` command and the roadmap importer
(`work-graph import`). They are **not** a table-level guarantee. Packet
admission and the graph lifecycle insert `work_edges` rows directly
(`subagent_packets.py`, `graph_lifecycle.py`, migration
`0109_work_edge_kind_identity.sql`) with ids the code mints itself and
never routes through this check. Those paths are not the ones that
planted the damage -- a shell word-splitting mistake in an operator
command is -- so this is a scope statement, not a gap to close by
adding more checks.

Clearing commands: for a refusal, re-run with the endpoint quoted (an
unquoted value your shell splits is what this check exists to catch) and
un-truncated. For a bad edge that is **already durable**, use
`work-graph remove-edge`, which does not run this check.

Exit code is `0` on success and `2` on a validation error (an
unreadable or malformed file, a node id that is not a `roadmap:` id, an
edge endpoint that is not a well-formed `<namespace>:<identifier>`, an
edge endpoint that is not one of `roadmap:`/`issue:`/`packet:`, an edge
whose `roadmap:` endpoint is not defined by a node in the document and
not already durable for the project (an `issue:`/`packet:` endpoint is
never checked this way -- both are derived live and routinely named
ahead of the row that will satisfy them), an unknown state, or an
unknown roadmap node for `set-state`) -- the message is always a single
line on stderr, and nothing is written for an import refused this way.

## Post-deploy step

After deploying a change that adds or edits
`docs/roadmap/agent-orchestration.work-graph.json`, re-run the import
so the durable graph picks up the change:

```
hermes-orchestrator work-graph import \
    --project agent-orchestration \
    --file docs/roadmap/agent-orchestration.work-graph.json
```

This is safe to run every deploy regardless of whether the roadmap file
changed -- an unchanged import is a no-op.
