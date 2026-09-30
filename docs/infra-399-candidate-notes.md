# INFRA-399 slice A -- work-graph edge hygiene

Slice A only: endpoint **shape** validation on `work-graph upsert-edge`,
endpoint **existence** for `roadmap:` endpoints on the same command
(correction 66f453ee P2), plus the `work-graph remove-edge` clearing
command. No migration, no
schema change, no new table, no new fail-closed state.

## Contract

### 1. Node id shape

One pattern, in `project_work_graph.py` (`_NODE_ID_PATTERN`,
`assert_node_id_shape`, `MalformedNodeId`):

```
[a-z][a-z0-9_]*:[A-Za-z0-9](?:[A-Za-z0-9._:-]*[A-Za-z0-9])?
```

applied with `.fullmatch` (correction 66f453ee P1 -- see below; the
anchored form applied with `.match` accepted a trailing newline).

`<namespace>:<identifier>` -- a lowercase namespace, a colon, then an
identifier of letters, digits, `.`, `_`, `-` or further `:` segments,
which starts **and ends** on a letter or digit, with no whitespace.

**Not derived from the constructors.** `issue_node_id`,
`packet_node_id` and `roadmap_node_id`
(`src/hermes_orchestrator/project_work_graph.py:184-193`) are bare
f-strings over a caller-supplied slug, so they constrain nothing; live
roadmap slugs are themselves multi-segment paths. The pattern is
instead validated against the **live id population** -- a read-only
shape survey (digits/letters abstracted) of every distinct
`work_nodes.node_id`, `work_edges.from_node` / `to_node` and
`work_node_bindings.node_id`. It matches every distinct shape in use
except the seven damaged endpoint occurrences this check exists for
(six `from_node` with a space, one truncated `to_node`). It rejects
exactly three things and nothing else: whitespace, an empty namespace
or identifier, and a trailing separator.

| set | distinct ids | matched | not matched |
| --- | --- | --- | --- |
| `work_nodes.node_id` | 574 | 574 | 0 |
| `work_edges.from_node` | 149 | 143 | 6 (the shell split) |
| `work_edges.to_node` | 130 | 129 | 1 (the truncated slug) |
| `work_node_bindings.node_id` | 108 | 108 | 0 |

`tests/test_work_graph_edge_hygiene.py` enumerates the live production
shapes (`LIVE_NODE_ID_SHAPES`: `roadmap:<project>:<slug>`, a
three-colon id, a multi-segment `packet:` id, `packet:<32 hex>`,
`issue:<KEY-123>`) plus all three constructors plus every node id in
`docs/roadmap/*.work-graph.json` (the ids `work-graph import` actually
writes) and asserts each is still accepted, as `--from` and as `--to`.
The checked-in documents alone are **not** a sufficient sample -- both
are two-segment only, while the live population is dominated by
`roadmap:<project>:<slug>`.

**Existence is not checked in the STORE -- but it is checked for
`roadmap:` endpoints in the `upsert-edge` handler** (correction
66f453ee P2, below). `work_nodes` only ever holds `kind = 'roadmap'`
rows, so the `packet:` -> `issue:` parent edges that migration
`0108_packet_dependency_edges.sql` backfilled, and that
`SubagentPackets.create` writes routinely, legitimately name endpoints
absent from `work_nodes`; `upsert_edge_in` therefore cannot require a
row for its endpoints, and `issue:`/`packet:` endpoints are exempt
everywhere.

~~A forward reference to a roadmap node not yet imported is equally
ordinary.~~ **That sentence was wrong**, and it is the sentence that
justified shipping shape-only. Main already disagreed with it:
`work_graph_cli.import_roadmap` has refused, since INFRA-265, any edge
whose `roadmap:` endpoint is neither defined in the document being
imported nor already durable for the project. A dangling `roadmap:`
reference is not a forward reference -- it is the damage this issue
exists to clean up. The clearing action is one command
(`work-graph upsert-node`), so requiring the node first costs an
operator nothing.

**Where it runs -- and where it does not.** `WorkGraphStore.upsert_edge_in`,
beside (immediately after) the existing self-edge check and before
`assert_edge_pair_owner_in` -- so before any read and any write. A
refusal is `MalformedNodeId(ValueError)`, mirroring the existing typed
`WorkEdgeForeignOwner(ValueError)`, so every caller that already catches
`ValueError` keeps working: the CLI handler maps it to exit 2 on
stderr, and `work_graph_cli.import_roadmap` wraps it as
`WorkGraphImportError`. Nothing durable is written.

So the check covers exactly the two paths an operator or a document
drives: the `upsert-edge` command and the roadmap importer. It is **not**
a table-level guarantee. Packet admission and the graph lifecycle insert
`work_edges` rows directly -- `subagent_packets.py:578`, `:676`, `:862`,
`graph_lifecycle.py:6021` and migration
`0109_work_edge_kind_identity.sql:62` -- with ids the code mints itself
(`packet:<uuid4 hex>` -> `issue:<KEY>`), and those never reach
`assert_node_id_shape`. That is the honest scope, not a gap to close:
the damage this slice exists for came from an operator command, and
adding a second check on paths that mint their own ids would be
defensiveness without a failure to point at.

**Trailing-separator rule, and why it is load-bearing.** The INFRA-399
diagnosis proposed `^[a-z][a-z0-9_]*:[A-Za-z0-9][A-Za-z0-9._-]*$` and
described the live bad `to_node` as "the bare prefix `roadmap:ao-` with
an empty suffix". That is wrong twice: `roadmap:ao-`'s identifier is
`ao-`, which is *not* empty, and that proposed pattern **accepts** it.
The pattern above requires the last character to be alphanumeric, which
is what actually rejects a truncated slug. Verified: no id from any
constructor or any checked-in roadmap document ends in `.`, `_` or `-`.

### 2. The two commands

```
hermes-orchestrator work-graph upsert-edge \
    --project P --from A --to B [--json]

hermes-orchestrator work-graph remove-edge \
    --project P --from A --to B [--kind K] [--json]
```

`remove-edge` (`--kind` defaults to `prerequisite`; the default is
stated in `--help` and in `docs/operations/work-graph.md`, and the no-op
message names the kinds the pair does have, so omitting `--kind` on a
`parent` edge is not silently read as "the edge does not exist") is a
mirror of
`_work_graph_upsert_edge` over the **existing**
`WorkGraphStore.remove_edge_in`, which already deletes exactly one
`(from_node, to_node, kind)` triple, already journals exactly one
`work_graph.edge_removed` event on a real removal, and is already a
silent no-op for an absent triple (INFRA-349 correction 819f87ec). No
event was added. It runs from the same dispatch position as every other
`work-graph` subcommand except `return-scope` (`cli.py`, the
`args.command == "work-graph"` branch that runs on the bare database
before `load_settings`) -- the same authority path `upsert-edge` uses,
unchanged.

Two deliberate properties:

* **It does not run the shape check.** Removing an already-malformed row
  is the command's entire purpose; validating the argument would make
  the damage unclearable.
* **`--project` scopes it as a no-op, not a refusal.** The owning
  project is read in the same transaction as the delete; an edge owned
  by another project is left byte for byte intact and reported
  `removed: false` at exit 0. Note the schema fact: `work_edges`'s
  identity is `(from_node, to_node, kind)` *globally* (migration 0109)
  and `assert_edge_pair_owner_in` refuses a second project a pair
  another project owns, so two projects can never hold the same triple.

JSON output: `{"from_node", "to_node", "kind", "project_key",
"removed"}`. Exit code is always 0; `removed` is the fact.

### 3. Failure states and their clearing commands

| State | Typed reason | Clearing command |
| --- | --- | --- |
| `upsert-edge` given a malformed endpoint | `MalformedNodeId` -> exit 2, naming the value and the expected shape | re-run with the endpoint quoted and un-truncated -- nothing was written |
| `upsert-edge` given a `roadmap:` endpoint that is not a node of `--project` | `UnknownRoadmapEndpoint` -> exit 2, naming the endpoint and the project | `work-graph upsert-node --project P --node-id <id> --title <title>`, then re-run -- nothing was written |
| a malformed edge already durable in `work_edges` | none; the graph reader lists it and does not crash | `work-graph remove-edge` (this slice) |
| edge pair owned by another project | existing `WorkEdgeForeignOwner`, now decided FIRST in the `upsert-edge` handler (correction after critique `93270824`) | `work-graph remove-edge` in the owning project, then re-upsert |

No new fail-closed state. `remove-edge` of an absent edge is a no-op.

## The six live rows the lead removes after this merges

All in project `agent-orchestration`, `kind='prerequisite'`, `to_node`
the literal `roadmap:ao-` (from the INFRA-399 diagnosis; not re-read
here -- this child never opened live state).

| from_node | to_node | created_at |
| --- | --- | --- |
| `roadmap:ao-393 394` | `roadmap:ao-` | 2026-09-20T18:09:21.755617+00:00 |
| `roadmap:ao-393 396` | `roadmap:ao-` | 2026-09-20T18:09:06.963624+00:00 |
| `roadmap:ao-393 398` | `roadmap:ao-` | 2026-09-20T18:09:15.267003+00:00 |
| `roadmap:ao-395 397` | `roadmap:ao-` | 2026-09-20T18:09:11.932015+00:00 |
| `roadmap:ao-395 399` | `roadmap:ao-` | 2026-09-20T18:09:20.294698+00:00 |
| `roadmap:ao-396 397` | `roadmap:ao-` | 2026-09-20T18:09:14.030425+00:00 |

Six invocations, each idempotent, each affecting exactly one row.
**The `--from` value must be quoted** -- the missing quotes are what
created these rows in the first place:

```
hermes-orchestrator work-graph remove-edge --project agent-orchestration \
    --from 'roadmap:ao-393 394' --to 'roadmap:ao-' --kind prerequisite
hermes-orchestrator work-graph remove-edge --project agent-orchestration \
    --from 'roadmap:ao-393 396' --to 'roadmap:ao-' --kind prerequisite
hermes-orchestrator work-graph remove-edge --project agent-orchestration \
    --from 'roadmap:ao-393 398' --to 'roadmap:ao-' --kind prerequisite
hermes-orchestrator work-graph remove-edge --project agent-orchestration \
    --from 'roadmap:ao-395 397' --to 'roadmap:ao-' --kind prerequisite
hermes-orchestrator work-graph remove-edge --project agent-orchestration \
    --from 'roadmap:ao-395 399' --to 'roadmap:ao-' --kind prerequisite
hermes-orchestrator work-graph remove-edge --project agent-orchestration \
    --from 'roadmap:ao-396 397' --to 'roadmap:ao-' --kind prerequisite
```

`ao-393`..`ao-411` all exist as proper nodes and the intended edges were
created correctly afterwards, so removal restores the graph with no
re-creation needed.

## Tests

`tests/test_work_graph_edge_hygiene.py`, all through `cli.main`:

* each of the six historical argument pairs -> exit 2, whole-row
  `work_edges` snapshot unchanged, `events` total unchanged;
* `roadmap:ao-` as `--to` -> exit 2, zero writes;
* every minted id shape (three constructors + both checked-in roadmap
  documents + `LIVE_NODE_ID_SHAPES`, the shapes the live graph is made
  of) accepted as `--from` and as `--to`, with a corpus-composition
  guard that the corpus holds two- and three-colon ids;
* each live production shape accepted through `upsert-edge` on its own,
  and each bad shape still refused with zero writes beside a good
  multi-segment endpoint;
* `work-graph import` of a document written with three-segment node ids
  succeeds, nodes and edges;
* the six rows planted directly in the table: `work-graph show` lists
  them without crashing, each is removed with `removed: true` and
  exactly one new event, and `show` is clean afterwards;
* remove twice -> `removed: false`, no second event; an edge that never
  existed behaves identically;
* remove naming the wrong project -> `removed: false`, row untouched,
  no event; the owning project can still remove it;
* `--kind` scoping: the sibling `parent` row survives a `prerequisite`
  removal;
* the removal path emits no `MalformedNodeId` and nothing on stderr.

Added by correction 66f453ee:

* a trailing newline is refused as `--from` and as `--to`, with zero
  writes, and at the store check directly;
* a dangling `roadmap:` pair, a truncated `roadmap:` endpoint, and a
  `roadmap:` node durable only for ANOTHER project are each refused,
  typed, exit 2, whole-row and event-total unchanged, the message
  naming `work-graph upsert-node`;
* the same edge is accepted once that node is added -- the clearing
  action actually clears it;
* `issue:`/`packet:` endpoints are still accepted with no node row, as
  `--from` and as `--to`;
* `tests/test_work_graph_cli.py`: the shared predicate decides
  exempt/known/unknown and reports the first offender, and the CLI
  refuses the same edge the importer refuses.

## Corrections after review (66f453ee)

Two Important findings against `ac100acb`. Both are fixed on top; the
contract above is amended where it was wrong rather than left standing
beside the fix.

### P1 -- a trailing newline passed the shape check

`_NODE_ID_PATTERN` ended in `$` and was applied with `.match`. In
Python `$` matches *just before* a trailing newline, so
`assert_node_id_shape('roadmap:ao-393\n')` did not raise while
`'roadmap:ao 393'` did -- contradicting this document, the code comment
and `docs/operations/work-graph.md`, all three of which claim "contains
no whitespace". An unsplit shell argument carrying a newline is exactly
the class of mistake that planted the six live rows.

Fix: `.fullmatch`, with the now-redundant `^`/`$` anchors deleted
(`project_work_graph.py`, `assert_node_id_shape`). Tests: the CLI
bad-shape parametrize in `tests/test_work_graph_edge_hygiene.py` gains
`'roadmap:ao-394\n'` as `--from` and as `--to` (refused, whole-row and
event-total zero-write assertions), and the store-level bad list gains
the one- and two-newline cases. Seen failing first: both CLI cases
exited 0 and wrote the row.

### P2 -- the ticket's EXISTENCE criterion, restored

The ticket asks that `upsert-edge` "refuses an edge whose endpoints are
not existing nodes of the project (typed, zero writes)". Shape-only let
`--from roadmap:no-such-node --to roadmap:also-missing` exit 0, and --
the realistic failure -- let any truncation that still ends on an
alphanumeric (`roadmap:ao-39` for `roadmap:ao-393`) straight through.

Fix, in the `upsert-edge` **CLI handler** (`cli.py`,
`_work_graph_upsert_edge`) and deliberately **not** in
`WorkGraphStore.upsert_edge_in`, whose many callers -- `link_follow_up_in`
among them -- legitimately write endpoints `work_nodes` never holds: a
`roadmap:` endpoint must already be a node of `--project`.

*Existing mechanism, not a second one.* The predicate is the importer's
own INFRA-265 rule, lifted into one shared
`work_graph_cli.unresolved_roadmap_endpoint(endpoints,
known_roadmap_ids=...)` that `import_roadmap` now calls too. One
predicate, two callers, no second representation. The refusal is
`UnknownRoadmapEndpoint(ValueError)` -- a `ValueError` like
`MalformedNodeId` and `WorkGraphImportError`, so the handler's existing
`except ValueError` -> exit 2 is unchanged -- and its message names the
clearing command verbatim: `work-graph upsert-node --project P
--node-id <id> --title <title>`. The snapshot read and the write share
the handler's one `BEGIN IMMEDIATE` transaction, so a refusal cannot
race a concurrent node write and leaves zero rows and zero events.

*Order.* Shape is asserted in the handler before the existence read, so
a word-split argument still refuses as a bad shape rather than as a
missing node (the store re-asserts it for every other caller; the
handler call only fixes which message an operator sees).

### Is the shape regex still needed?

**Yes -- kept, with its justification narrowed.** For `roadmap:`
endpoints the existence check now subsumes it: every one of the six
historical pairs, and every truncation the regex could never see, is
caught by "is this a node of the project?", so shape is no longer what
protects roadmap edges from word-splitting or truncation. It stays
because `issue:` and `packet:` endpoints are exempt from existence
*forever* -- `work_nodes` never holds them -- and the store-level check
is the only thing standing between `link_follow_up_in`, the CLI and a
whitespace-carrying or empty endpoint there. Deleting it would leave
those two kinds with no endpoint predicate at all, so this is not a
redundant third predicate; it is the only predicate for two of the
three endpoint kinds.

### Unowned and UNFILED: the `remove-edge` coordinator intent

The ticket also asks for "a supported `remove-edge` command **and
coordinator intent** with the same identity checks". The command
shipped in this slice; the **coordinator intent did not**, and it is
not in INFRA-427's description either.

**State of the follow-up, stated exactly (critique `93270824`
MINOR-1).** It is **unowned and UNFILED**: no Linear issue exists for
it, and none was created here, because this seat has no Linear access.
No id is invented. **The Coordinator must file it and assign it an
issue id**, and the id belongs in this section once it exists.

What that issue must cover, in full, so it can be filed without
re-deriving any of it:

* a `hermes-command` intent wrapping `WorkGraphStore.remove_edge_in`,
  with the SAME `--project` and `--kind` scoping the CLI
  `work-graph remove-edge` handler already applies
  (`cli.py::_work_graph_remove_edge`);
* the SAME no-op semantics: an absent triple, a foreign `--project` or
  a non-matching `--kind` is `removed: false` and exit 0, never a
  refusal, and the message names the owning project and any other
  `kind` the pair carries;
* the same identity checks, i.e. NO node-id shape check on the way out
  -- removing an already-malformed row is the command's purpose, and
  validating its arguments would make the damage unclearable;
* the wiring both surfaces need: the `cli.py` `hermes-command` handler
  registry and the `hermes_tools.py` `_Command` block.

**Sequencing**: after INFRA-395 (it edits that same handler registry
and `_Command` block) and after INFRA-410 (`RequesterRef`) -- the
identical sequencing slice B already carries, so the two can be filed
and scheduled together.

Recorded here rather than built, because inventing a coordinator
surface outside this slice's scope is exactly what the review would
catch next.

## Corrections after the critique of `93270824`

The critique (SHIP WITH FOLLOW-UPS, 0 BLOCKER, 0 MAJOR, 2 MINOR) is
answered. Both findings were re-verified against the code first; neither
was rejected.

* **MINOR-2 — a cross-project retarget named a command that made things
  worse.** The `upsert-edge` handler ordered its refusals shape →
  existence → (inside `upsert_edge_in`) ownership. A pair already
  durable under another project has endpoints that are not nodes of
  `--project`, so the reader was told "add it first with
  `work-graph upsert-node --project <this> --node-id <endpoint>`" —
  following which writes a junk node and the re-run refuses anyway on
  `WorkEdgeForeignOwner`.
  * Fix (four lines, no new mechanism): the handler calls the EXISTING
    `assert_edge_pair_owner_in` on its own `BEGIN IMMEDIATE`
    connection, immediately after the transaction opens and before the
    existence snapshot, so the foreign-owner refusal wins. Still zero
    writes — both refusals always were — so the ordering only decides
    which true thing the reader is told. `upsert_edge_in` keeps its own
    copy of the proof: it is the store's invariant for every caller.
  * Test, seen failing first (it asserted
    `"belongs to project 'other'"` and got
    `"from_node 'roadmap:shared-from' is not a roadmap node of project
    'demo'; add it first with ... upsert-node ..."`):
    `tests/test_work_graph_edge_hygiene.py::test_cli_upsert_edge_refuses_a_foreign_owned_pair_without_naming_upsert_node`
    — at the real CLI, a pair seeded and owned by project `other`,
    retargeted from `demo`. It pins the foreign-owner text, that
    `upsert-node` is NOT named (so nothing sends an agent to create the
    junk node) and that whole `work_edges` rows, whole `work_nodes`
    rows and the total `events` count are unchanged.
  * Docs: the refusal table above no longer calls `WorkEdgeForeignOwner`
    "unchanged" (the class is; which refusal an operator sees first is
    not), and `docs/operations/work-graph.md` states the ordering and
    the real clearing command (`remove-edge` in the owning project).

* **MINOR-1 — the `remove-edge` coordinator intent had no issue id.**
  Half the packet's ask was a Linear issue, and this seat cannot reach
  Linear. No id was invented. The "Unowned and UNFILED" section above
  now says exactly that, spells out everything the issue must cover and
  its sequencing, and states that the Coordinator must file it and
  supply the id.

## Slice B (landed below; the plan in this section is what it did)

Coordinator delegation provenance lands separately:
`issue_targeting._targeting_provenance` gains `COORDINATOR` in its
accept tuple (`HUMAN` stays refused -- a Coordinator is an agent, not
the operator), and the delegation intents carry `requested_by` using
INFRA-410's exact `RequesterRef` shape
(`StringConstraints(strip_whitespace=True, min_length=1, max_length=64,
pattern=r"^[A-Za-z0-9._:@-]+$")` in `hermes_tools.py`).

**Sequencing: slice B lands after INFRA-395 and after INFRA-410.**
INFRA-395 edits the same `cli.py` `hermes-command` handler registry and
the same `hermes_tools.py` `_Command` block; INFRA-410 is where
`RequesterRef` comes from, so B must import it rather than duplicate it.
Slice A (this change) is clear of both, and of INFRA-403 (`reviews.py`)
and INFRA-411 (manifests / `codex_merger`).


---

# INFRA-399 slice B -- delegated provenance and the requesting authority

Built on slice A merged with `origin/feature/infra-410` and
`origin/prep/infra-395-coordinator`. No migration, no new table, no new
column, no new intent, no new failure state.

## Contract

### 1. `coordinator` provenance on a targeted assignment

`issue_targeting._targeting_provenance` accepted only `GENERATED` and an
explicit `UNKNOWN`, refused `HUMAN`, and classified everything else from
the instruction body -- which never yields `coordinator`. So every
Coordinator-delegated targeting landed as `unknown`. One line
(`src/hermes_orchestrator/issue_targeting.py:243`) adds `COORDINATOR` to
that tuple. `HUMAN` stays refused: a Coordinator is an agent, not the
operator.

Nothing else had to learn the value. `intent_revision` already declares
it (`COORDINATOR: Provenance = "coordinator"`),
`classify_instruction_provenance` already returns it verbatim on read,
`assignment_supersede` already writes it for a coordinator-authored
successor brief, and the live ledger already holds 16 rows carrying it.

**The column is a recorded label, never proof of origin and never an
authority.** Any library caller of `compose_issue_target` /
`target_harness_followup` may pass `coordinator`. VERIFIED Coordinator
origin is only the establishing event
`assignment.superseded_with_correction` with
`origin_kind = "coordinator"` and the matching `graph_binding_revision`
and `brief_sha256`. `intent_revision.COORDINATOR`,
`supersede_with_corrected_instruction`'s docstring and
`docs/infra-348-coordinator-brief-refresh.md` used to say the value was
*earned*; all three now say this instead.

Every consumer of the persisted `lead_assignments.instruction_provenance`
(critique 9aacb813, Q1) -- none grants `coordinator` or `generated`
more than `unknown`, and no future consumer may grant authority on the
column alone:

1. `intent_revision.classify_instruction_provenance` returns it
   verbatim; the revision computation uses it as a digest INPUT only (a
   value, not a gate; the row is immutable after publish).
2. `work_context` shows it as the per-assignment `"provenance"` display
   key (`orientation` reuses that). Display only.
3. `lead_assignments` row round-trip (`to_dict` / `_row_to_assignment`).
4. `assignment_supersede.supersede_with_corrected_instruction` has the
   ONLY branch on the value `== "coordinator"`: it opens the
   idempotent-replay lookup, which ALSO requires the establishing event
   naming this row as successor with `origin_kind == "coordinator"` and
   a matching revision and sha. A labelled row without that event falls
   through to the ordinary path, and `_require_controlling_origin` runs
   BEFORE the branch either way. The other reads in that module take
   `origin_kind` from the EVENT payload, not the column.
5. `cli` `reconcile_input`'s `superseded` evidence requires the column
   `= 'human'` AND a native-input establishing event. Only `human`
   carries weight, and `_targeting_provenance` refuses `human`.

Proved by
`TestSupersedeCoordinatorOrigin::test_a_bare_coordinator_label_*`
(`tests/test_assignment_supersede.py`): a row labelled `coordinator`
with no establishing event behaves cell-for-cell like `unknown` -- a
newer native human prompt still refuses `PROVENANCE_STALE`, and with
none the refresh publishes normally, never `already_superseded`.

### 2. The requesting-authority handle

`requested_by: RequesterRef | None = None` -- INFRA-410's shape,
imported, not duplicated -- on the two existing intents where "who
asked" was lost, each recorded on the **existing** journal event:

| intent | event | new key |
| --- | --- | --- |
| `queue_issue` (and the `queue-add` CLI form) | `issue.admitted`, or `issue.reactivated` for a reopened `done` issue | `requested_by` |
| `reprioritize` | `issue.reprioritized` | `requested_by` |

The key is added **only when the caller names one**, so a payload
written without it is byte-identical to every historical row. Tests
assert the exact serialized string, not a subset
(`tests/test_hermes_tools.py`, `tests/test_cli.py`).

`admitted_issues.admitted_by` is **not** reused for this.
`QueueService._validate_admission` requires it to be the literal
`"operator"` ("admission requires an explicit operator instruction") --
it is an authority marker, not a "who asked" field. Every event `actor`
is likewise untouched. Who asked and who is authorized stay separate.

`RequesterRef` moved above `QueueIssueCommand` in `hermes_tools.py`
(definition order only -- the alias is unchanged, so INFRA-410's
`pause` behavior is bit-for-bit what it was).

`queue-add --requested-by` validates with the **same** `RequesterRef`
adapter (`cli._requester_ref`, `cli.py:364`), so there is one shape,
checked once, whichever surface names it; a malformed value is an
argparse usage error (exit 2) before the parser returns, with zero
writes.

### 3. Prompt catalogue

`prompts/claude-coordinator.md` adds a `reprioritize` entry (an intent
`_ALLOWED_INTENTS` always permitted but the catalogue never listed)
with the optional field, adds `[--requested-by coordinator]` to the
`queue-add` form, and states beside those two templates that the handle
is a record and never an authority. The delegation paragraph tells the
Coordinator to record itself with exactly those two surfaces; the old
sentence promising provenance is "never unknown" is deleted, because
the Coordinator has no targeting surface and so cannot make it true.
INFRA-395's registry-subset test stays green and gains a sibling that
holds every catalogued **field** name against the command model the
intent discriminates to, and asserts the prompt names no
`--instruction-provenance` (`tests/test_orchestrator_workspace.py`).

## Live evidence (read-only, before the fix)

`sqlite3 -readonly ~/.local/share/hermes-orchestrator/state.db` --
`SELECT COALESCE(instruction_provenance,'(null)'), count(*) FROM
lead_assignments GROUP BY 1` (counts only; no rows, ids or text read):

| value | rows |
| --- | --- |
| `unknown` | 80 |
| `generated` | 43 |
| `(null)` (legacy) | 29 |
| `coordinator` | 16 |
| `human` | 2 |
| `graph_same_scope` | 1 |

`coordinator` is already first-class and already persisted; the 80
`unknown` rows are what targeting could not name.

## Cut after critique 9aacb813

* **`target-issue --instruction-provenance` (I2).** Removed with its
  threading into both lanes and its three CLI tests. Nobody was
  instructed to use it, the Coordinator has no targeting surface, and a
  caller-chosen label on a CLI any seat can run is the surface I1 warns
  about. The one-line accept-tuple fix stays, proven at the library
  entry (`tests/test_issue_targeting.py::
  test_explicit_coordinator_provenance_is_recorded_not_downgraded`).
  Today no in-tree caller passes `coordinator` through
  `_targeting_provenance` (`assignment_supersede` publishes its
  successor through `LeadAssignments` directly); the fix only stops a
  future library caller being downgraded to `unknown`.
* **`requested_by` on `instruction_disposition` (T1).** Removed from the
  command model, `record_disposition`, the
  `operator_instruction.disposition` payload, the prompt catalogue and
  its test. The requester of an operator instruction is the operator by
  construction, and the disposer is bound server-side.

Accepted as-is from the same critique: T3 (a malformed advisory label
refuses as `invalid_command`, consistent with INFRA-410 and
`extra="forbid"`). M2 and T2 fell away with the flag.

## Deliberately not built

* **No authority check.** Nothing gates work on provenance or on a
  requester. A missing `requested_by` refuses nothing, anywhere; that is
  asserted directly, not implied.
* **No backfill** of the 29 legacy `NULL` or 80 `unknown` rows.
  `classify_instruction_provenance` already reads them conservatively,
  and rewriting a recorded provenance is exactly what INFRA-327's
  correction forbids.
* **No new graph intents.** The plan proposed `work_graph_upsert_node` /
  `upsert_edge` / `remove_edge` intents. Slice A shipped those
  operations as CLI commands and the registry has no graph intent, so
  adding three would be a new surface, not a lost requester on an
  existing one. When they are added, `requested_by` is one field each,
  copied from here.
* **`retry` / `continue_work` untouched.** They re-drive work already
  assigned, on the Coordinator's own authority, and name no beneficiary;
  `retry` additionally fans out into the Merger wake-retry paths, so it
  is not "one optional field".
* **`graph_same_scope` left alone.** `graph_same_scope.py:628` writes
  `instruction_provenance = "graph_same_scope"`, which is not a member
  of `intent_revision.Provenance` and which
  `classify_instruction_provenance` therefore downgrades to `unknown` on
  every read (1 live row). That is a real inconsistency, but it is a
  *source label*, not a role, and changing either the written value or
  the accepted set is a data-shape change with no failure to point at.
  Recorded here as a finding for whoever owns the naming pass
  (INFRA-400).

## Where the diagnosis plan was wrong

* **"work the Coordinator delegates is recorded as `unknown`"** --
  true of the *targeting* path, but the Coordinator has no targeting
  surface at all today. Its prompt catalogues `queue-add`; the
  assignment that follows is composed by the automatic idle dispatcher
  (`cli.py` `_dispatch_idle_lead`, provenance `"generated"`) or by
  `hermes target-issue` run by a lead/operator (provenance `unknown`).
  So the one-line fix changes no live row on its own. A CLI flag that
  made the value assertable was built and then cut (see above); what
  the Coordinator can truthfully record today is `--requested-by
  coordinator` on the admission.
* **The live counts drifted.** The plan records `unknown 77` and
  `(empty) 29`; today it is `unknown 80`, `(null) 29`, and it also
  omits the `graph_same_scope` row entirely from its table while
  quoting the same query.
* **"`intent_revision.py:79`"** is right for `COORDINATOR` on `main`,
  and `issue_targeting.py:215` was right for `_targeting_provenance`
  before this change.
* **"copy INFRA-410's shape onto pause/resume"** (task brief) -- 410
  added `requested_by` to `PauseCommand` only. `ResumeCommand` never
  had it.

## What the September 22 merge with `main` changed

INFRA-395, INFRA-410 and INFRA-399 slice A all landed on `main` as
squash merges while this lane still carried their pre-squash commits, so
most of the conflict was this branch's older copy of *their* work
against `main`'s corrected one. Every such hunk takes `main`: correction
5688ee45 packet 3 (`managed: false` is zero-write, so
`OrchestratorWorkspaceRetirement`, `UNMANAGED_RETIREMENT_REASON` and
`Runtime.orchestrator_retirement` are deleted -- they survived the text
merge as dead code and are removed here too), correction 66f453ee
(`_NODE_ID_PATTERN.fullmatch`, and `roadmap:` endpoint existence checked
by the importer and the CLI), critique 5eeaada8 (`generation=None`
preview, typed `orchestrator_pane_marked` refusal), INFRA-394's
`SEAT_ENV_NAMES`, INFRA-410's second critique (a pause no longer blanks
`blocker`) and INFRA-425's resume requester. `RequesterRef` had to be
de-duplicated: this lane moved INFRA-410's definition above
`QueueIssueCommand` and the squashed INFRA-410 added a byte-identical
copy above `PauseCommand`; the second is deleted, so there is still one
shape. After that the diff against `main` is again exactly slice B --
16 files, +900/-42, byte-identical in stat to the pre-merge diff.

Semantically nothing in slice B moved. Since the merge base only
INFRA-385 touched `issue_targeting.py` and only INFRA-386 touched
`queue.py`, and neither diff contains a `provenance` or `requested_by`
line: 386 injects an optional worktree-cleanup queue on the DONE
transition, 385 nothing on the targeting provenance path. No newly
merged code writes `lead_assignments.instruction_provenance` at all --
the writers are still exactly `_targeting_provenance` (now accepting
`coordinator`), `cli`'s idle dispatcher (`generated`),
`graph_same_scope` (`graph_same_scope`, still downgraded on read) and
`assignment_supersede`'s successor. The three `publish_in` callers that
pass no provenance (`reviews.py`, `failed_launch_reseat.py`,
`cells.py`) all predate the merge base and still pass none, so they
record `NULL` and read back as `unknown` -- no claim, nothing this
slice's rules would call untruthful. `main`'s 3,616-line INFRA-403 /
INFRA-445 rewrite of `reviews.py` does not touch its `publish_in`
arguments.

One divergence worth naming, not a defect: the same `RequesterRef`
handle is now recorded in two different places by two different
issues. INFRA-410/425 put it in the event **actor**
(`command.requested_by or "operator"`, because `project_pauses.actor`
*is* the "who requested" column); slice B keeps `actor = "operator"`
and adds a `requested_by` **payload** key, because
`admitted_issues.admitted_by` and the `issue.admitted` actor are
admission-authority markers that `QueueService._validate_admission`
requires to be the literal `"operator"`. Both are truthful on their own
terms; whoever does the naming pass (INFRA-400) should decide whether
one placement should win.
