# INFRA-349 vertical A — delivered (packet gains a graph-visible parent)

Implements `docs/infra-349-task-model.md` §5.1 exactly: `SubagentPackets.create`
now writes one additional `work_edges` row per packet, `kind='parent'`,
`from_node=packet:<packet_id>`, `to_node=issue:<issue_id>`, in the SAME
transaction as the packet insert and its `kind='prerequisite'` sibling
edges. `project_work_graph.build_graph` reads parent edges separately from
prerequisite edges and surfaces the result as a new, read-only
`parent_node_id` field on the packet's derived `WorkNode`.

## Removed writers

None. Additive to the already-open `work_edges.kind` column (no CHECK
constraint on it, per §1.2 of the task-model doc) — no existing writer
changes shape.

## Added writers

- `SubagentPackets.create` (`src/hermes_orchestrator/subagent_packets.py`) —
  one `INSERT INTO work_edges (..., kind, ...) VALUES (..., 'parent', ...)`
  per packet, same connection/transaction as the packet row and its
  prerequisite edges.
- `SubagentPackets.backfill_parent_edges(project_key)` (same file, new
  method) — idempotent, migration-free repair: `INSERT OR IGNORE INTO
  work_edges (...) SELECT ... FROM subagent_packets WHERE project_key = ?`
  against `work_edges`'s own `(from_node, to_node, kind)` primary key
  (migration 0109, see "Sol correction 518079a3" below), so it converges
  on the identical edge set regardless of how many times, or in what
  order relative to `create`, it runs — and regardless of whether a
  `kind='prerequisite'` row already exists for the identical endpoint
  pair. Returns the count of edges it actually inserted (0 when every
  packet already had one).

## Added/changed readers

- `project_work_graph.build_graph` — the existing prerequisite-edge query
  was `SELECT from_node, to_node FROM work_edges WHERE project_key = ?`
  (no `kind` filter at all, so it silently read every kind, parent edges
  included, into prerequisites/readiness/cycle detection/adjacency). Fixed
  to `WHERE project_key = ? AND kind = 'prerequisite'`, and a new, separate
  query `WHERE project_key = ? AND kind = 'parent'` populates
  `parent_by_node`, consulted only when constructing each `WorkNode`'s
  `parent_node_id`. This was a real latent bug the task-model doc
  anticipated (§5.1: "verify the existing prerequisite-edge query filters
  `kind='prerequisite'` explicitly") — before this fix, the very first
  parent edge `create()` ever wrote would have been folded into
  prerequisites/cycle detection/readiness for the owning project.
- `WorkNode`/`WorkNode.as_dict()` — new field `parent_node_id: str | None
  = None`.
- `work_graph_render.NodeInspection`/`inspect_node` — new field
  `parent_node_id: str | None = None`, sourced from
  `WorkNode.parent_node_id` (never from `dependencies`/`dependents`, which
  stay prerequisite-only). Defaulted (rather than required) so the three
  pre-existing direct `NodeInspection(...)` constructions in
  `tests/test_dashboard_render.py` (outside this vertical's file scope)
  keep working unchanged.
- `work_graph_cli.inspection_as_dict`/`render_inspect` — surface
  `parent_node_id` in `work-graph inspect --json` and the human-readable
  `work-graph inspect` text (`parent: <id or (none)>`). `work-graph show`
  (`render_show`) is deliberately left unchanged: it lists only
  dispatch-relevant fields (state, eligibility, parked reason), and
  parentage is explicitly never dispatch-relevant.
- `dashboard_render._graph_inspector_rows` — the dashboard Graph panel's
  inspector block already documents itself as rendering "everything
  `work_graph_render.NodeInspection` carries"; added a trailing
  `parent: <short node id or none>` row (via the same `_short_node`
  helper the other rows use) so the dashboard stays true to that claim.
  Read-only, appended after `claims`, never consulted by any eligibility/
  parked-reason text above it.

## Tests

- `tests/test_project_work_graph.py::TestPacketParentEdges` (new class,
  3 tests):
  - `test_parent_edge_surfaces_as_parent_node_id_excluded_from_prerequisites`
  - `test_parent_edge_never_gates_readiness_or_produces_a_prerequisite_reason`
    — also pins the pre-existing "waiting for parent issue ... activation"
    text (driven by `draft.issue_id`, not by any edge) unchanged, and
    asserts no "waiting on issue:..." prerequisite-style reason ever
    appears.
  - `test_parent_edge_is_excluded_from_cycle_detection`
- `tests/test_subagent_packets.py` (new, additive):
  - `test_create_rolls_back_the_parent_edge_with_the_packet_then_replays_identically`
    (mirrors `test_create_rolls_back_packet_and_edges_together_then_replays_identically`)
  - `test_create_writes_exactly_one_parent_edge_never_confused_with_prerequisites`
  - `TestBackfillParentEdges` (3 tests): inserts a missing edge, is
    idempotent across repeated/interleaved calls (including packets that
    already have their edge from `create`), and only touches its own
    project.
- `tests/test_work_graph_render.py::TestInspectNode` (additive): a
  `parent_node_id is None` assertion on the pre-existing "no parent edge
  seeded" fixture, plus a new
  `test_inspect_node_surfaces_a_packets_parent_node_id` proving the field
  and its dependencies/dependents disjointness through `inspect_node`
  directly (this file is outside this vertical's originally-listed test
  scope, but was touched because `work_graph_render.py`, which it tests,
  is explicitly in scope).
  - Two **pre-existing** tests needed a one-line fix because they queried
    `work_edges` by `from_node` alone, which the new parent-edge writer
    now legitimately also matches (a packet's own parent edge has
    `from_node = packet:<id>`, exactly like its prerequisite edges):
    `test_create_rolls_back_packet_and_edges_together_then_replays_identically`
    (added `AND kind = 'prerequisite'`) and
    `TestBackfillParentEdges.test_backfill_is_idempotent_across_repeated_and_interleaved_calls`
    (sorted both sides of the comparison instead of assuming insertion
    order — an unrelated ordering fragility, not a `kind`-confusion bug).

## Verification run

From `/Users/josystem/hermes-orchestrator-issue-INFRA-349`, `.venv/bin/python`:

```
pytest tests/test_subagent_packets.py tests/test_project_work_graph.py \
  tests/test_scheduler.py tests/test_work_graph_cli.py \
  tests/test_work_graph_render.py tests/test_packet_admission.py \
  tests/test_packet_admission_graph.py tests/test_parent_child_activation.py \
  tests/test_graph_lifecycle.py tests/test_dashboard_sources.py
```

Result: 331 passed, 1 failed —
`tests/test_dashboard_sources.py::test_work_graph_fact_edges_mark_prerequisite_release`
is the known pre-existing failure named in this vertical's task brief;
reproduced identically before and after this vertical's changes (confirmed
against the base commit).

`ruff check` on every file this vertical touched: all clean. `git diff
--check` on the same files: clean (no whitespace errors).

## Sol correction 518079a3 (packet 2, Important) — work_edges identity and single-parent invariant

The vertical above says parentage is a separate fact from prerequisites,
but `work_edges` (migration `0070_project_work_graph.sql`) had always been
keyed by `(from_node, to_node)` alone — `kind` was only a payload column.
`WorkGraphStore.upsert_edge_in`'s `ON CONFLICT(from_node, to_node)` could
therefore silently overwrite a durable `kind='parent'` row with a
`kind='prerequisite'` one (or vice versa) for the identical endpoint pair,
and both parent backfills' `INSERT OR IGNORE` treated an existing
prerequisite row for that same pair as "already handled", permanently
suppressing the parent fact. The prior test coverage
(`tests/test_project_work_graph.py`'s parent/cycle-detection test) used
the *opposite* edge direction for the two kinds and therefore never
actually exercised the key collision.

**Migration 0109** (`src/hermes_orchestrator/migrations/0109_work_edge_kind_identity.sql`)
rebuilds `work_edges` (SQLite requires a full table rebuild to change a
PRIMARY KEY: create new, copy every row verbatim, drop the old table,
rename) onto `PRIMARY KEY (from_node, to_node, kind)`, and adds a partial
`UNIQUE INDEX work_edges_single_parent_idx ON work_edges(from_node) WHERE
kind = 'parent'` enforcing at most one graph-visible parent per child node
going forward. `work_edges_project_idx` and every existing column and row
are preserved unchanged. (0109 is INFRA-288's own unreleased migration
living on another branch; this correction uses 0109, not 0109, to avoid a
collision.)

**`WorkGraphStore.upsert_edge_in`** now upserts on
`ON CONFLICT(from_node, to_node, kind)` — a 'parent' and a 'prerequisite'
row for the identical endpoint pair are two independent keys that can
never overwrite each other. The pre-existing cross-project ownership
refusal (Sol correction 93638ab7, INFRA-265) is unchanged: it still checks
for ANY existing row on the endpoint pair regardless of kind, since
ownership of a pair belongs to one project no matter which fact it
carries.

**The three parent writers** (`SubagentPackets.create`,
`SubagentPackets.backfill_parent_edges`,
`graph_lifecycle.backfill_packet_parent_edges_in`) all write their
`kind='parent'` row via `INSERT OR IGNORE` against the new key, so an
existing `kind='prerequisite'` row for the identical endpoint pair never
suppresses the parent fact (`create`'s own insert changed from a plain
`INSERT` to `INSERT OR IGNORE` for the same convergence guarantee the two
backfills already had). **Superseded by the packet-2 rework immediately
below**: a bare `INSERT OR IGNORE` alone proves no-collision, not
no-foreign-owner (see that section).

**`build_graph`** now detects, per project, every `from_node` with more
than one `kind='parent'` row (possible only from historical data that
predates the unique index — the index refuses any new violation outright)
and fails closed for that node deterministically: `parent_node_id=None`
and `parked_reason="multiple parent facts"` (also forcing
`dependency_ready=False`/`dispatch_eligible=False`), taking precedence
over every other state including "running", rather than picking one row
by unordered last-row-wins.

**Tests added/changed for this correction:**
- `tests/test_project_work_graph.py::TestPacketParentEdges`:
  - Rewrote `test_parent_edge_is_excluded_from_cycle_detection` as
    `test_parent_and_prerequisite_edges_coexist_for_the_identical_endpoint_pair`,
    seeding both kinds on the exact same `(from_node, to_node)` pair
    instead of opposite directions.
  - New `test_upsert_edge_in_converges_parent_and_prerequisite_independently`
    (writer-level coexistence + replay).
  - New `test_single_parent_unique_index_refuses_a_second_parent_for_the_same_child`.
  - New `test_build_graph_fails_closed_on_historical_multiple_parent_facts`.
- `tests/test_subagent_packets.py::TestBackfillParentEdges`: new
  `test_backfill_inserts_parent_even_when_endpoint_already_exists_as_prerequisite`.
- `tests/test_graph_lifecycle.py`: new
  `test_tick_backfills_parent_edge_even_when_endpoint_already_exists_as_prerequisite`.
- `tests/test_db.py`: new `test_migration_0110_rebuilds_work_edges_key_and_preserves_rows`
  and `test_migration_0110_single_parent_index_refuses_a_pre_existing_second_parent`;
  every `schema_version()`/`checkout_migration_max()` pin bumped from 108
  to 110 (`test_accepted_lineage_reports_migration_maximum_110`), and the
  108-vs-110 DDL-diff tests (`test_migrations_0094_and_0095_apply_additively_on_a_schema_93_database`,
  `test_migration_0108_adds_no_schema_objects_only_backfills_edges`)
  updated to account for 0109's now-legitimate `work_edges` schema change.

## Sol correction 518079a3 (packet 2, rework, Important) — one shared cross-project ownership proof

Migration 0109 (above) fixed the *key* collision between kinds, but the
Sol review found the *ownership* proof itself was never actually applied
by the three parent writers — each used a bare `INSERT OR IGNORE`
directly against `work_edges`, which proves only "no existing row under
this exact `(from_node, to_node, kind)` key", never "no existing row for
this endpoint pair under ANY kind belongs to a different project." Since
`issue:`/`packet:` node ids are shared grammar across projects, a
candidate-local reproduction showed a project-B `kind='prerequisite'` row
sitting under a project-A packet's endpoint pair, then
`SubagentPackets.backfill_parent_edges('project-a')` durably planting a
second, project-A `kind='parent'` row for that SAME pair via its
`INSERT OR IGNORE` — one endpoint pair split across two projects, which
`WorkGraphStore.upsert_edge_in` has refused since Sol correction 93638ab7
(INFRA-265) but the parent writers never inherited.

**`project_work_graph.assert_edge_pair_owner_in(connection, *, from_node,
to_node, project_key)`** (new) is the ONE shared same-transaction proof:
it reads the existing owner of `(from_node, to_node)` — any kind — and
raises the new **`project_work_graph.WorkEdgeForeignOwner`** (a
`ValueError` subclass, so existing `except ValueError` callers are
unaffected) when it belongs to a different project. `upsert_edge_in`'s
own inline check was refactored to call it (behavior unchanged, same
exception type family). Every parent writer now calls it, on the SAME
connection, before its own insert:

- **`SubagentPackets.create`** calls it right before its `kind='parent'`
  insert, inside the packet's own transaction — a foreign sibling raises
  uncaught, rolling back the packet row, its prerequisite edges, and the
  parent edge together (zero writes), not merely skipping the parent
  edge.
- **`SubagentPackets.backfill_parent_edges(project_key)`** and
  **`graph_lifecycle.backfill_packet_parent_edges_in`** (the tick-driven
  global repair) no longer run one blind `INSERT ... SELECT ... OR
  IGNORE`. Both now: (1) `SELECT` the full affected set — every packet in
  scope still missing its parent edge; (2) call
  `assert_edge_pair_owner_in` for every candidate pair, in one pass,
  before any write; (3) only once every candidate clears does the actual
  `INSERT OR IGNORE` loop run. One foreign-owned pair anywhere in the set
  refuses the WHOLE call with zero insertions — never a partial backfill
  that plants every OTHER pair and merely skips the bad one.
- **`graph_lifecycle.tick`** catches `WorkEdgeForeignOwner` around the
  backfill's own transaction (which rolls back harmlessly, over zero
  writes) and reports `{"repair": "packet_parent_edges", "refused":
  "<reason>"}` in its result list instead of letting the exception abort
  the rest of that tick's work — the `work_node_bindings` reconciliation
  sweep still runs in the same call.

Both `project_work_graph` and `subagent_packets`/`graph_lifecycle` import
each other transitively (`project_work_graph` → `cells` → `queue` →
`graph_lifecycle`, and `project_work_graph` imports
`subagent_packets.MAX_ACTIVE_CHILDREN` directly), so every one of these
call sites imports `assert_edge_pair_owner_in`/`WorkEdgeForeignOwner`
lazily, inside the function that needs it, rather than at module level.

**Tests added:**
- `tests/test_subagent_packets.py`:
  `test_create_refuses_a_foreign_owned_parent_endpoint_pair_atomically`
  and `TestBackfillParentEdges.test_backfill_refuses_atomically_when_any_pair_is_foreign_owned`
  — each seeds a foreign sibling for the exact endpoint pair, asserts the
  refusal raises `WorkEdgeForeignOwner`, that zero rows were written, and
  that the foreign row is byte-for-byte unchanged (dumped before/after).
- `tests/test_graph_lifecycle.py`:
  `test_tick_refuses_backfill_atomically_when_a_pair_is_foreign_owned_but_continues`
  — same shape at the global-tick level, plus proof the tick's other
  repair work (an unrelated bound roadmap node's reconciliation sweep)
  still ran in the same call.
- The pre-existing same-project coexistence tests
  (`test_parent_and_prerequisite_edges_coexist_for_the_identical_endpoint_pair`,
  `test_upsert_edge_in_converges_parent_and_prerequisite_independently`)
  and the create/backfill replay tests are unchanged and still pass.

## Sol correction 518079a3 (packet 3, Important) — deterministic upgrade for duplicate historical parents

Migration 0109's `work_edges_single_parent_idx` (above) enforces at most
one `kind='parent'` row per `from_node` **going forward**, but a pre-109
database can *legally* already violate it: the old key was
`(from_node, to_node)` alone, and the old supported
`WorkGraphStore.upsert_edge_in` checked/upserted each endpoint pair
independently, so two `kind='parent'` rows for the same child pointing at
two different parent endpoints were two ordinary, individually-legal
writes. Before this correction, migration 0109 simply let
`CREATE UNIQUE INDEX` fail with a raw `sqlite3.IntegrityError` on such a
database — `Database.open` failed with no explanation, no resolution
path, and (per the review) no chance for the new `build_graph`
multiple-parent handling to ever observe real historical data, since the
migration that would have gotten it there never committed.

**`db._quarantine_duplicate_parent_facts`** (new, `src/hermes_orchestrator/db.py`)
is a version-109 code-owned compatibility step — registered in
`_COMPATIBILITY_STEPS[109]` the same way INFRA-320's schema-95 carry and
INFRA-280's `_refuse_cross_project_packet_dependency_edges` are, so it
runs BEFORE 0109's own SQL script (the table rebuild and the unique
index). For every `from_node` with more than one `kind='parent'` row, it
resolves the canonical parent from the packet's own durable identity:
the child must be a `packet:<packet_id>`, that packet's row must exist in
`subagent_packets`, and exactly one of the group's rows must point to
`issue:<that row's issue_id>` — the packet's own declared parent. Every
group in the whole database is validated in ONE pass before any row is
touched; only once every group resolves cleanly are the non-canonical
rows deleted and an `events` row (`work_graph.parent_fact_quarantined`,
naming `from_node`/`to_node`/`project_key`) recorded for each discarded
duplicate, in the same connection/transaction as the deletes — the
`events` table has existed since migration 0001, so no special-casing is
needed. A database with no duplicate group takes zero action.

When resolution fails — the child is not a packet, the packet row is
missing, or neither (or more than one) of the group's rows names the
packet's own declared parent — **`db.MigrationBlocked`** (new, a plain
`RuntimeError`, distinct from `MigrationIncompatible`: this is ambiguous
*data*, not an incompatible *definition*) is raised, naming the offending
`from_node` and every one of its `to_node` rows, BEFORE any row is
touched and before 0109's own script ever runs — `Database.open` fails
with this actionable domain error, the database is left at schema 108,
byte-for-byte as staged.

**Tests rewritten (`tests/test_db.py`):** the old
`test_migration_0110_single_parent_index_refuses_a_pre_existing_second_parent`
(which staged two `kind='parent'` rows as "synthetic" and asserted a raw
`sqlite3.IntegrityError`) is replaced by two tests that stage the exact
same shape through pre-109 supported store semantics (same child,
distinct parent endpoints, each an independent pair under the old key)
and assert the new deterministic behavior:
- `test_migration_0109_deterministically_resolves_duplicate_historical_parents`
  — the packet's declared parent is uniquely among the duplicate rows;
  upgrade succeeds, the canonical row survives, the discarded row is gone
  but recorded as a `work_graph.parent_fact_quarantined` event, and
  `work_edges_single_parent_idx` installs cleanly.
- `test_migration_0109_refuses_genuinely_ambiguous_duplicate_parents` —
  neither duplicate row names the packet's declared parent; `Database.open`
  raises `MigrationBlocked` naming the `from_node`, and the database is
  proven byte-for-byte unchanged (every `work_edges` row dumped and
  compared before/after, ledger still at 108, zero quarantine events).
`test_migration_0110_rebuilds_work_edges_key_and_preserves_rows` (the
plain rebuild/preservation test) is retained unchanged, as are
`test_single_parent_unique_index_refuses_a_second_parent_for_the_same_child`
and `test_build_graph_fails_closed_on_historical_multiple_parent_facts`
in `tests/test_project_work_graph.py` (the forward single-parent write
refusal and the post-migration `build_graph` multiple-parent fail-closed
coverage — both already covered a shape this correction does not change:
a NEW second parent row, and a database that already reached
schema-109-plus carrying more than one row because the index was dropped
to stage it).

## Sol correction 69e54e2a (packet 2, Important) — from_node identity, not only endpoint-pair ownership

Packet-2's `assert_edge_pair_owner_in` proof (above) only ever compared
the EXPECTED endpoint pair (`packet:<id> -> issue:<issue_id>` under
`project_key`) against itself — it never proved the packet had no
DIFFERENT durable parent already. Because `work_edges_single_parent_idx`
(migration 0109) allows at most one `kind='parent'` row per `from_node`,
a same-project row already pointing `packet:<id>` at the WRONG issue made
the parent writers' `INSERT OR IGNORE` silently dropped by that index
while `create`/both backfills still reported success (`len(missing)`, or
a successfully created packet) with the wrong row left as the packet's
only durable parent — exactly the shape Sol's review reproduced locally
(`packet:packet-1 -> issue:WRONG`, `backfill_parent_edges('demo')`
returning 1 with the durable parent still `issue:WRONG`; `create` for a
deterministic id returning a "successfully created" packet whose only
parent stayed `issue:WRONG`). A related hole existed in migration 0109's
own compatibility step: `db._quarantine_duplicate_parent_facts` (packet 3,
above) picked a duplicate group's canonical row by matching
`subagent_packets.issue_id` alone, never comparing that row's own
`project_key` to the packet's — a pre-109 database could upgrade
successfully while permanently retaining a foreign-owned canonical row.

**`project_work_graph.classify_packet_parent_in(connection, *, packet_id,
issue_id, project_key)`** (new) is the ONE shared read every parent writer
now preflights its own insert with. It reads EVERY `kind='parent'` row for
`packet:<packet_id>` (not only the expected pair) and returns exactly one
of `"exact"` (idempotent, no insert), `"missing"` (no row at all — the
caller performs a checked insert), or `"conflict:<to_node>/<project_key>"`
(an existing row points somewhere else, same or foreign project — the
caller refuses). **`project_work_graph.PacketParentConflict`** (new, a
`ValueError` subclass) is the typed refusal raised for a conflict; a new
`parse_packet_parent_conflict` helper splits the `"conflict:..."` string
back into `(to_node, project_key)` for building the exception's message.

- **`SubagentPackets.create`** classifies before writing: `"conflict"`
  raises `PacketParentConflict` (uncaught here, so the packet row and
  every prerequisite edge already inserted this transaction roll back
  together — zero writes); `"missing"` still runs the existing
  `assert_edge_pair_owner_in` proof (unchanged — it still catches a
  foreign owner under a DIFFERENT kind for the exact pair, a shape
  `classify_packet_parent_in` alone does not cover) and then performs a
  plain, checked `INSERT` (`cursor.rowcount != 1` raises `RuntimeError`)
  instead of `INSERT OR IGNORE`; `"exact"` skips the insert entirely
  (idempotent).
- **`SubagentPackets.backfill_parent_edges`** and
  **`graph_lifecycle.backfill_packet_parent_edges_in`** preflight the
  WHOLE affected set with `classify_packet_parent_in` (any conflict
  raises `PacketParentConflict` immediately, zero insertions — the
  existing `assert_edge_pair_owner_in` preflight for the exact pair still
  also runs for every "missing" candidate), then perform checked inserts
  (`rowcount == 1` per row) and return the ACTUAL number of rows
  inserted, never a stale `len(missing)`-style count.
- **`graph_lifecycle.tick`** now catches both `WorkEdgeForeignOwner` and
  `PacketParentConflict` around the backfill's own transaction, reporting
  `{"repair": "packet_parent_edges", "refused": "<reason>"}` for either —
  the tick's other repair work still runs in the same call.
- **`db._quarantine_duplicate_parent_facts`** (version-109 compatibility
  step) now additionally reads `subagent_packets.project_key` for the
  packet and requires the canonical-looking row's own `project_key` to
  equal it; a mismatch raises `MigrationBlocked` before any mutation
  (rows byte-for-byte unchanged, zero quarantine events) instead of
  silently retaining a foreign-owned canonical row.

Both `assert_edge_pair_owner_in` (exact-pair, any kind, cross-project) and
`classify_packet_parent_in` (this packet's own `from_node`, any existing
`kind='parent'` row) are kept side by side — they catch different shapes
and neither subsumes the other: a foreign `kind='prerequisite'` row for
the exact pair (no `kind='parent'` row exists yet) is only caught by the
former; a same-project `kind='parent'` row pointing at the wrong issue
(no row for the exact pair exists) is only caught by the latter.

**Tests added:**
- `tests/test_project_work_graph.py::TestClassifyPacketParentIn` (new
  class): exact/missing/conflict classification (including the
  same-project-wrong-parent and foreign-project-same-issue conflict
  shapes), `parse_packet_parent_conflict`'s refusal on a non-conflict
  input, and the `PacketParentConflict` message contents.
- `tests/test_subagent_packets.py`:
  `test_create_refuses_a_same_project_wrong_parent_without_reporting_success`
  (Sol's exact reproduction shape),
  `test_create_is_idempotent_when_replayed_against_its_own_exact_parent`
  (required test 3), and, in `TestBackfillParentEdges`,
  `test_backfill_refuses_atomically_for_a_same_project_wrong_parent` and
  `test_backfill_returns_the_actual_inserted_count_on_a_clean_replay`.
- `tests/test_graph_lifecycle.py`:
  `test_tick_refuses_backfill_atomically_for_a_same_project_wrong_parent_but_continues`
  and `test_tick_backfill_returns_the_actual_inserted_count_on_a_clean_replay`.
- `tests/test_db.py`:
  `test_migration_0109_refuses_a_foreign_owned_canonical_parent_row` —
  a duplicate-parent group whose issue-matching row is owned by a
  different project; `MigrationBlocked` raised, rows byte-for-byte
  unchanged, zero quarantine events.

## Sol correction 819f87ec (packet 1, Important) — every distinct owner, every affected packet, every singleton fact

Sol's review found three remaining blind spots in the ownership proofs
above, each one a way the "one project owner per endpoint pair, one
correct parent per packet" invariant could still be silently violated
or silently unrepaired.

**`assert_edge_pair_owner_in` read only one row (`fetchone`).** The
endpoint-pair proof (Sol correction 518079a3/93638ab7) reads every
existing row for the pair, of any kind — but it only ever fetched ONE
of them. When the pair already carried rows under more than one kind —
e.g. a caller-owned `kind='parent'` row and a foreign-owned
`kind='prerequisite'` row for the IDENTICAL pair — whichever row SQLite
returned first decided the outcome: if that row happened to be the
caller's own, the foreign sibling under the other kind was silently
accepted. `assert_edge_pair_owner_in` (`project_work_graph.py`) now
runs `SELECT DISTINCT project_key ... ORDER BY project_key` and checks
every distinct owner, refusing on the first one that disagrees with the
caller — regardless of insertion order or which row a bare `fetchone`
would have returned. Every writer built on this shared proof
(`WorkGraphStore.upsert_edge_in`, `SubagentPackets.create`, both parent
backfills) inherits the fix without its own call site changing.

**The parent-backfill affected-set queries excluded foreign-owned exact
rows entirely.** `SubagentPackets.backfill_parent_edges`'s and
`graph_lifecycle.backfill_packet_parent_edges_in`'s `NOT EXISTS`
predicate matched on the exact `(from_node, to_node, kind='parent')`
triple alone — never `project_key`. A packet whose exact parent
endpoint was durably owned by ANOTHER project therefore satisfied the
`NOT EXISTS` (a row for that exact triple existed) and was excluded
from the affected set before `classify_packet_parent_in` ever ran —
the backfill reported 0 (nothing to do) while the packet stayed
permanently parentless in its own project's graph (`build_graph`'s
`kind = 'parent' AND project_key = ?` query never sees a foreign row).
Both predicates now add `AND we.project_key = sp.project_key` (or the
per-row `project_key` column, for the global tick query), so a
foreign-owned exact row no longer hides the packet: it surfaces, is
classified by the ALREADY-correct `classify_packet_parent_in` (which
reads every `kind='parent'` row for the packet's own `from_node`
regardless of project, and already treated same-`to_node`-different-
`project_key` as a conflict), and raises `PacketParentConflict` exactly
like any other conflicting parent — `graph_lifecycle.tick` reports it
(`{"repair": "packet_parent_edges", "refused": "<reason>"}`) and the
per-project `backfill_parent_edges` raises, in both cases with zero
insertions and the foreign row byte-for-byte unchanged.

**The 0109 compatibility preflight (`db._quarantine_duplicate_parent_facts`)
only scanned duplicate GROUPS.** Its `groups` query was
`GROUP BY from_node HAVING COUNT(*) > 1` — a `from_node` carrying
exactly ONE `kind='parent'` row, singleton, was invisible to it no
matter who owned that row. A schema-108 database with one exact
canonical-looking parent row (right `to_node`, wrong `project_key`)
upgraded to 109 successfully and silently retained the foreign owner
forever; migration 0109's own table rebuild never re-derives ownership
from anything. The step now scans EVERY `from_node` carrying a
`kind='parent'` row (the `HAVING COUNT(*) > 1` dropped), and validates
singleton and duplicate groups with the exact same predicate: exactly
one of the `from_node`'s rows must name the packet's own declared
parent issue AND be owned by the packet's own project, or
`MigrationBlocked` is raised before any mutation. For a duplicate group
this is unchanged from packet 3/69e54e2a above (the non-canonical rows
are quarantined once the canonical one is confirmed); for a valid
singleton there is nothing to discard — the lone row already IS the
canonical, correctly-owned fact, so no delete and no quarantine event
are recorded, and the whole step is a true no-op exactly as before.
For an INVALID singleton (wrong `to_node`, wrong `project_key`, or
both), there is no second candidate row for this step to prefer
instead of the one it has — discarding it would silently delete the
packet's only parent fact, and keeping it would silently keep the
wrong owner — so this step never attempts a deterministic repair for a
singleton mismatch and always fails closed with `MigrationBlocked`,
leaving the database at schema 108, byte-for-byte, exactly as staged.

**Tests added:**
- `tests/test_project_work_graph.py::TestAssertEdgePairOwnerInEveryDistinctOwner`
  (new class, parametrized over both insertion orders): direct calls to
  `assert_edge_pair_owner_in`, `WorkGraphStore.upsert_edge`, and
  `SubagentPackets.create` each refuse with zero writes when the pair
  already carries a caller-owned row under one kind and a foreign-owned
  row under another, regardless of which row SQLite would return first.
- `tests/test_subagent_packets.py::TestBackfillParentEdges::test_backfill_refuses_atomically_for_a_foreign_owned_exact_parent_row`
  and `tests/test_graph_lifecycle.py::test_tick_refuses_backfill_atomically_for_a_foreign_owned_exact_parent_row`:
  a packet's exact parent endpoint owned by another project now raises
  `PacketParentConflict` (per-project backfill) / is reported as a
  refusal (global tick) instead of returning/counting 0; the foreign
  row is byte-for-byte unchanged and `build_graph`'s own reading of the
  packet's project confirms `parent_node_id is None` rather than ever
  exposing it as correctly parented.
- `tests/test_db.py`:
  `test_migration_0109_refuses_a_foreign_owned_singleton_parent_row` —
  a single (non-duplicate) `kind='parent'` row owned by the wrong
  project raises `MigrationBlocked` before any mutation, database
  unchanged at schema 108, zero quarantine events; and
  `test_migration_0109_accepts_a_valid_singleton_parent_row` — the
  ordinary case (a correct, singly-owned singleton) upgrades cleanly
  with zero action taken on that row.

## Sol correction 819f87ec (packet 2, Important) — edge removal, and edge identity, become kind-aware

Migration 0109 made `(from_node, to_node, kind)` the durable identity of
a `work_edges` row specifically so a `kind='parent'` fact and a
`kind='prerequisite'` fact could coexist, independently, at the
identical endpoint pair. `WorkGraphStore.remove_edge` never caught up:
it still read and `DELETE`d by `(from_node, to_node)` alone, so removing
EITHER kind at a coexisting pair deleted BOTH — an ordinary "drop this
prerequisite" call could silently erase a packet's required parentage,
or vice versa. The two edge-lifecycle events had the same gap: both
`work_graph.edge_upserted` and `work_graph.edge_removed` used
`aggregate_id=f"{from_node}->{to_node}"` with no `kind` in the payload
either, so a 'parent' and a 'prerequisite' event for the identical
endpoint pair were indistinguishable in the ledger, and
`orientation._durable_scope`'s `work_edge` branch resolved scope by
`(from_node, to_node)` alone — able to silently alias one kind's event
onto the other's (potentially differently-owned) row.

**`WorkGraphStore.remove_edge`/`remove_edge_in`** (the latter new,
mirroring the existing `upsert_node_in`/`upsert_edge_in` split so a
removal can compose with other same-transaction writes) both gain a
`kind: str = "prerequisite"` parameter. The default preserves every
existing caller's exact prior behavior unchanged (`rg` found exactly
two call sites, both in `tests/test_orientation.py`, both relying on
the default). Both the pre-delete owner read and the `DELETE` itself
now filter on the exact `kind` — exactly one triple is ever affected,
its sibling (identical endpoints, the OTHER kind) is untouched byte for
byte, and removing an already-absent exact `(from_node, to_node, kind)`
triple is a no-op: zero rows deleted, no event appended, the sibling
(if any) still untouched.

**Event identity.** Both `work_graph.edge_upserted`
(`WorkGraphStore.upsert_edge_in`) and `work_graph.edge_removed`
(`remove_edge_in`) now use `aggregate_id=f"{from_node}->{to_node}#{kind}"`
(e.g. `packet:p->issue:I#parent`) and carry `"kind": kind` in the
payload alongside the existing `from_node`/`to_node`/`project_key`
fields. `rg` for every writer (`project_work_graph.py`'s own two) and
every reader (`orientation.py`'s `_durable_scope`; `role_topology.py`'s
`"->".join(cycle)` is an unrelated cycle-detection key, not an
aggregate id, and was left alone) confirmed these are the only two
writers and the only reader.

**`orientation._durable_scope`'s `work_edge` branch** now splits the
aggregate id's `to_node` half on `#` to recover the `kind` suffix, and
queries `work_edges` with `AND kind = ?` when present. A historical
event recorded before this correction has no `#<kind>` suffix at all —
`partition("#")` leaves it empty — and the branch falls back to the
old, kind-agnostic `(from_node, to_node)` lookup, so replay of
pre-existing events keeps resolving exactly as it did before this
correction; only new events get the kind-exact resolution.

**Tests added:**
- `tests/test_project_work_graph.py::TestRemoveEdgeKindAware` (new
  class): coexisting parent+prerequisite at identical endpoints ->
  removing the prerequisite leaves the parent graph-visible
  (`build_graph`'s `parent_node_id`) and only changes readiness
  (`prerequisites`/dependency readiness); the inverse (removing the
  parent leaves the prerequisite, and the readiness it drives,
  unchanged); the untouched default (`kind="prerequisite"`) for every
  pre-existing caller; idempotent removal of an absent exact kind (both
  a real sibling kind and a wholly invented one) leaves everything
  byte-for-byte unchanged with no new event; and the
  `edge_upserted`/`edge_removed` events' `aggregate_id` and payload
  both carry the exact kind.
- `tests/test_orientation.py::test_durable_scope_for_work_edge_resolves_by_exact_kind_never_aliasing_sibling`:
  two rows at the identical endpoint pair, each a different kind owned
  by a different project (constructed directly, bypassing the
  ownership proof, purely to isolate scope resolution) — an aggregate
  id naming one kind resolves exactly that row's owner, never the
  other's; a legacy (no-suffix) aggregate id falls back to the old
  lookup; a malformed aggregate id (no `->` at all) resolves nothing,
  unchanged from before.
- `tests/test_orientation.py::test_orientation_detects_assignment_graph_and_candidate_transitions`
  (pre-existing, updated): the `upsert_edge`/`remove_edge` sequence's
  asserted `aggregate_id` now includes the `#prerequisite` suffix the
  default `kind` produces.

## Caveats

- **Tick wiring shipped** (this supersedes the "not wired" caveat this
  doc previously carried): `graph_lifecycle.tick` calls
  `backfill_packet_parent_edges_in` first, on the same connection, before
  its `work_node_bindings` repair loop runs, so the graph read that same
  tick already sees any newly-backfilled parent edges. When it inserts at
  least one edge, the tick's result list includes
  `{"repair": "packet_parent_edges", "inserted": n}` alongside its other
  repair entries — see `tests/test_graph_lifecycle.py::test_tick_backfills_missing_packet_parent_edges_once`
  and this correction's own
  `test_tick_backfills_parent_edge_even_when_endpoint_already_exists_as_prerequisite`.
  No separate command or migration is needed; every `tick()` sweep (the
  `work-graph reconcile` CLI branch and the daemon `_maintenance()` loop)
  converges every project it touches on having a parent edge for each of
  its packets.
- The issue→roadmap-Milestone half of the "parentage" fact family in this
  doc's §2 table is a separate, not-yet-started vertical — only the
  packet→issue half is delivered here.
- Vocabulary: new docstrings/CLI text in this vertical use "task"/"subtask"
  (a packet is a subtask of its parent issue task) per the task-model's
  issue-facing vocabulary; no existing identifier was renamed.
- **Superseded by packet 3 (above):** migration 0109's single-parent
  unique index no longer merely enforces the invariant going forward —
  its version-109 compatibility step (`db._quarantine_duplicate_parent_facts`)
  now deterministically resolves a pre-109 database's legally-duplicate
  `kind='parent'` rows (same child, distinct historical parent endpoints)
  from the packet's own durable identity BEFORE the index is installed,
  quarantining every discarded duplicate as an auditable `events` row
  rather than silently dropping it, and refuses with a typed
  `MigrationBlocked` (zero writes) for the genuinely ambiguous case it
  cannot resolve. `build_graph`'s own read-time fail-closed handling
  (`parent_node_id=None`, `parked_reason="multiple parent facts"`) is
  retained as a second, independent line of defense — for a
  schema-109-or-later database that reaches this shape some other way
  (e.g. the unique index dropped by direct row surgery, as
  `tests/test_project_work_graph.py::test_build_graph_fails_closed_on_historical_multiple_parent_facts`
  stages) — never as the ONLY handling for the ordinary pre-109 upgrade
  path anymore.
