# INFRA-280 — First bounded vertical: packet `depends_on_json` → `work_edges`

Implements vertical 1 of `docs/infra-280-inventory.md`'s consolidation order
("Packet `depends_on_json` → `work_edges`"). Scope, exactly: migrate packet
dependency storage onto the shared `work_edges` representation, remove the
old writer, and make readiness/eligibility/parked-reason for a packet a pure
derivation over durable edges — never a second persisted "ready" flag.

## 1. What was duplicated (see inventory §3 for the full writer/reader list)

Before this vertical, `subagent_packets.depends_on_json` was a private,
per-row JSON array — a packet's own prerequisite packet ids, resolved by
application code (`SubagentPackets.reserve`, `_released_in_cell`, `_record`,
`work_context._planned_packets`/`_released_packets`) independently of
`work_edges`, the durable graph-level prerequisite table migration 0070
introduced explicitly to hold "prerequisite edges between any two node
identities... since issue-level prerequisites do not exist anywhere else in
the schema" (`migrations/0070_project_work_graph.sql:9-11`).
`project_work_graph.build_graph` already had to reconcile the two at read
time: it derived `packet_prereq_edges` from `depends_on_json`
(`project_work_graph.py:1008,1026`, pre-change) and unioned that set with
rows read straight from `work_edges` (`project_work_graph.py:1128-1136`,
pre-change) — one prerequisite fact, two independent stores, reconciled by a
runtime `set()` union on every graph build.

## 2. Representation

A packet dependency is now exactly one `work_edges` row:

| column | value |
|---|---|
| `from_node` | `packet:<dependency packet id>` |
| `to_node` | `packet:<packet id>` |
| `project_key` | the packet's own `project_key` |
| `kind` | `'prerequisite'` (Sol correction 3039b114: the SAME default `WorkGraphStore.upsert_edge_in` already writes for every other prerequisite edge — never a packet-specific kind; see §7) |
| `created_at` | the packet's own creation timestamp |

`from_node`/`to_node` use the exact vocabulary
`project_work_graph.packet_node_id` already produces (`f"packet:{id}"`), so
issue, roadmap, and packet prerequisites are indistinguishable to
`build_graph`'s edge-reading code — one query, one derivation rule, for
every kind of work. `subagent_packets.py` duplicates the tiny
`_packet_node_id`/`_dependency_packet_id` helpers rather than importing
`project_work_graph` (which already imports `MAX_ACTIVE_CHILDREN` from
`subagent_packets` — importing back would cycle).

**Writer.** `SubagentPackets.create` (`subagent_packets.py`) writes the
packet row and its `work_edges` prerequisite rows on the **same connection,
inside the same transaction** — the `with self._database.transaction() as
connection:` block already used for the packet insert now also runs one
`INSERT INTO work_edges (...)` per declared dependency before the
`subagent_packet.planned` event is journaled. A failure anywhere after the
packet insert (proven in `tests/test_subagent_packets.py::
test_create_rolls_back_packet_and_edges_together_then_replays_identically`
by making the event journal write itself raise) rolls back the packet row
**and** every edge together — there is no window where one exists without
the other.

**Readers**, all switched to read `work_edges` instead of `depends_on_json`,
identifying a packet dependency by its endpoints (`from_node LIKE
'packet:%'`, `to_node = 'packet:<id>'`) and project ownership (`project_key
= ?`) rather than by `kind` — there is only one durable prerequisite
meaning, the same `kind='prerequisite'` every other edge uses (§7):

- `SubagentPackets.reserve` — the "every dependency is `accepted`" CAS guard.
- `SubagentPackets._released_in_cell` (backs `released_dependents`/
  `released_planned`) — the dependency-release sweep.
- `SubagentPackets._record` — the ONE place the public `SubagentPacket.
  depends_on` dataclass field is built; every other reader in this codebase
  (`handoff_summary`, `lead_wakes._sweep_released_packets`, `cli.
  _packet_payload` via `dataclasses.asdict`) already goes through this
  field, so they render edge-derived dependencies with **no code change of
  their own** — proven for the CLI surface in `tests/test_cli.py::
  test_hermes_command_create_packet_payload_renders_edge_derived_depends_on`.
- `project_work_graph.build_graph` — no longer derives a
  `packet_prereq_edges` list from `depends_on_json` at all; the packet-node
  loop no longer selects the column, and the edge section reads `work_edges`
  exclusively (`edge_pairs = {(from_node, to_node) for row in edge_rows}`,
  a single `SELECT ... FROM work_edges WHERE project_key = ?`).
- `work_context._released_packets` (via a new `_packet_dependency_ids`
  helper) — the lead's own compact "released_packets" work-context key.
- `packet_admission.PacketAdmission._guard` needed **no code change**: it
  already composed dispatch eligibility exclusively through
  `scheduler.graph_snapshot`/`project_work_graph.build_graph`, so once
  `build_graph` reads edges only, `_guard` does too, automatically.

**hermes_tools.py / lead_wakes.py / cli.py.** `hermes_tools.
CreatePacketCommand.depends_on` is only the *input* field for
`create_packet` (unchanged — it is the caller's declared dependency list,
passed straight into `SubagentPackets.create(depends_on=...)`); it never
stored or read the column. `lead_wakes.LeadTerminalWakes.
_sweep_released_packets` and `cli._packet_payload`
(`dataclasses.asdict(packet)`) both already rendered off the
`SubagentPacket.depends_on` dataclass field, so they required no source
change — only the new CLI append test proving the payload is genuinely
edge-derived, not stale. `role_topology.py`'s `depends_on` is a wholly
unrelated concept (a role-template dependency graph for validating
`role-topology.yaml`, not the packet ledger) — out of scope, confirmed by
`grep -rn depends_on` and left untouched.

## 3. Derivation rule (readiness / eligibility / parked reason)

No new "ready" flag is persisted anywhere. `project_work_graph.build_graph`
already had a generic, kind-agnostic derivation (unchanged by this vertical,
now simply fed by edges from one source instead of two):

- **dependency readiness** — `draft.dependency_ready = all(drafts[prereq]
  .raw_state == "done" for prereq in draft.prerequisites)`, where
  `prerequisites` is populated purely from `work_edges` rows resolved
  against the live node set.
- **dispatch eligibility** — `WorkNode.dispatch_eligible`, dependency
  readiness composed with authorization and resource-claim conflicts.
- **parked reason** — for a node with unmet prerequisites, `f"waiting on
  {', '.join(unmet)}"`, e.g. `"waiting on packet:<dependency packet id>"`
  (`project_work_graph.py`, unchanged derivation, now edge-only input).

Proven directly in `tests/test_project_work_graph.py::TestDependencyRelease::
test_packet_dependencies_are_read_from_work_edges_never_depends_on_json`,
which seeds a packet whose `depends_on_json` is empty but whose real
prerequisite exists only as a `work_edges` row, and shows `build_graph`
still derives `dependency_ready=False` and `parked_reason="waiting on
packet:<id>"` from the edge alone. Cross-checked at the admission layer in
`tests/test_packet_admission.py::
test_admit_refusal_is_backed_by_the_same_edge_derived_graph_parked_reason`,
which shows `scheduler.graph_snapshot`'s node for a blocked dependent
carries the identical derived parked reason that `PacketAdmission.admit`'s
own refusal is consistent with.

(`SubagentPackets.reserve` also keeps its own explicit, redundant
dependency-acceptance check — pre-existing behavior from INFRA-274/338, not
introduced here — which runs *before* `_guard`'s graph read and so is what
callers actually observe as the `"dependency <id> is not accepted"` refusal
message; it now reads the same `work_edges` rows instead of
`depends_on_json`. This duplication of *mechanism* (not of *storage*) is
unchanged by this vertical and is not a persisted flag — both checks derive
the same fact live, from the same edges, on every call.)

## 4. Migration `0108_packet_dependency_edges.sql`

Resumable backfill, in the same transaction as every other migration:

```sql
INSERT OR IGNORE INTO work_edges (from_node, to_node, project_key, kind, created_at)
SELECT
    'packet:' || dependency.value,
    'packet:' || subagent_packets.packet_id,
    subagent_packets.project_key,
    'prerequisite',
    subagent_packets.created_at
FROM subagent_packets, json_each(subagent_packets.depends_on_json) AS dependency
WHERE json_valid(subagent_packets.depends_on_json)
  AND dependency.value IS NOT NULL
  AND dependency.value != '';
```

`json_each` walks each row's `depends_on_json` array directly; a packet with
no dependencies (`'[]'`) contributes no rows. `INSERT OR IGNORE` against
`work_edges`'s own `(from_node, to_node)` primary key makes the statement
itself idempotent — re-running it (a fresh migration replay, or a resumed
process that re-derives the same backfill after an interruption) converges
on the identical edge set with zero duplicate-key errors.

**Resumability proof** (`tests/test_db.py::
test_migration_0108_backfill_resumes_cleanly_after_interruption`): stages a
schema-107 database with three packets (`pkt-a` ← `pkt-b` ← `pkt-c`, plus
`pkt-a`←`pkt-c`), copies it, and on the copy runs *only* the backfill
`INSERT OR IGNORE` directly (leaving `schema_migrations` at 107) — the most
realistic shape a process killed between the backfill write and the
migration's own `COMMIT` would leave behind, since the whole migration is
one `BEGIN IMMEDIATE ... COMMIT` block and SQLite's own atomicity means a
real mid-transaction crash leaves nothing durable at all; this test proves
the *statement's own* idempotency, which is what makes a resumed run safe
regardless of exactly when the previous attempt stopped. `Database.open` on
that copy then applies migration 0108 in full: no error, no doubled edge,
`schema_migrations` correctly advances to 108. A companion test,
`test_migration_0108_backfills_work_edges_from_depends_on_json`, proves the
backfill's actual content against a schema-107 database seeded fresh (not
pre-backfilled). A third, `test_migration_0108_adds_no_schema_objects_only_
backfills_edges`, proves the migration is DATA-only — `sqlite_master` DDL is
byte-for-byte unchanged after upgrading 107 → 108.

## 5. Writer removed / remaining compatibility obligation

**Removed:** `SubagentPackets.create`'s write of real dependency data into
`depends_on_json`. As of this vertical, every new packet's
`depends_on_json` is unconditionally `'[]'` — the column is never again the
live representation of a packet's dependencies.

**Not removed (explicit, bounded compatibility obligation for a later
cleanup vertical):** the `depends_on_json` column itself stays on
`subagent_packets`, `NOT NULL`, for **historical readability only** — a
pre-108 packet's originally declared dependency list stays legible straight
off its row without joining `work_edges` (whose `created_at` for a
backfilled edge is only inherited from the packet row, not independently
evidenced). SQLite requires a full table rebuild to drop a column, which is
out of scope for a first bounded vertical; dropping it is named here as the
remaining obligation for whichever later cleanup vertical retires it. No
code in `src/hermes_orchestrator` reads the column any more (verified by
`grep -rn depends_on_json src/hermes_orchestrator` — the only hits left are
migration 0108 itself, the `create()` INSERT's literal `'[]'`, and
docstrings/comments referencing the historical column by name).

## 6. Test coverage added

- `tests/test_subagent_packets.py` — atomic packet+edge write
  (`test_create_writes_dependency_edges_in_the_same_transaction`); a failure
  injected after the packet/edge writes rolls both back, and a subsequent
  replay succeeds identically
  (`test_create_rolls_back_packet_and_edges_together_then_replays_identically`).
- `tests/test_packet_admission.py` — the graph-derived parked reason behind
  an admission refusal
  (`test_admit_refusal_is_backed_by_the_same_edge_derived_graph_parked_reason`).
- `tests/test_project_work_graph.py` — packet prerequisite edges appear in
  the graph and are read from `work_edges` alone, never a persisted flag
  (`test_packet_dependencies_are_read_from_work_edges_never_depends_on_json`);
  existing `seed_packet` fixture now writes matching `work_edges` rows
  alongside its (now purely historical) `depends_on_json` value.
- `tests/test_db.py` — schema max pinned to 108; lineage list extended;
  0108 adds no schema objects; backfill content proof; interruption/resume
  proof.
- `tests/test_work_context.py` — `_insert_packet` fixture now writes
  matching `work_edges` rows; `_released_packets` derivation unchanged from
  the caller's perspective.
- `tests/test_cli.py` (append-only) — one new end-to-end test through
  `hermes-command create_packet` proving the JSON payload's `depends_on`
  is edge-derived, plus the one pre-existing, unavoidably-affected
  `schema_version == 107` literal in `test_init_creates_runtime_database`
  bumped to 108 (see caveats).

## Caveats

- `tests/test_cli.py:140` (`test_init_creates_runtime_database`) hardcodes
  the accepted schema maximum and was edited in place (`107` → `108`)
  despite the file's append-only instruction — this one line is
  mechanically forced by adding migration 0108 (any consolidation vertical
  that adds a migration breaks it) and is explicitly exercised by the
  task's own verification command (`-k "... or init_creates_runtime_
  database"`). No other existing content in `tests/test_cli.py` was
  modified.
- `SubagentPackets.reserve`'s own explicit dependency-acceptance check
  (pre-existing, not introduced here) still runs before the graph-derived
  `_guard`, so it is still what a caller observes first as the
  `"dependency <id> is not accepted"` refusal text; only its data source
  changed (edges, not the JSON column). Removing this duplication of
  *mechanism* was out of scope for this bounded vertical.
- A concurrent agent in this same worktree was observed editing
  `src/hermes_orchestrator/issue_targeting.py` (outside this vertical's
  owned files) during test runs; it stabilized on its own and is not
  touched by this change.
- Sol correction 3039b114 (INFRA-280 packet 3 rework, §7) left one
  assertion in `tests/test_cli.py` (outside this correction's owned files)
  still literally checking the edge's `kind` against the old
  packet-specific value this rework removes (see §7)
  (`test_hermes_command_create_packet_payload_renders_edge_derived_
  depends_on`, around line 35075). It now fails because the writer
  correctly produces `kind == "prerequisite"`. Fixing it is a one-line
  change in a file this correction does not own; needs a follow-up
  packet/commit.

## 7. Sol correction 3039b114 (packet 3 rework): one prerequisite meaning

An earlier fix for this same gap (Sol correction b5881159) introduced a
SECOND, packet-specific `kind` value distinct from the shared default, and
a compatibility step that translated pre-existing `kind='prerequisite'`
rows into it. That itself retained two interpretations of one dependency
fact: the already-supported `WorkGraphStore.upsert_edge_in`
(`project_work_graph.py:576-621`) defaults every prerequisite edge —
issue, roadmap, OR packet — to `kind='prerequisite'`, and its `ON
CONFLICT(from_node,to_node) DO UPDATE SET ... kind = excluded.kind` clause
updates an existing row's `kind` on any ordinary same-endpoint upsert.
After a clean schema-108 migration, calling that existing, unrelated graph
writer for the same `packet:<dependency> -> packet:<dependent>` pair a
packet dependency already used would silently flip the row's `kind` back
to `'prerequisite'` — `build_graph` still saw it (it reads every kind),
but `SubagentPackets.reserve`/`_dependencies_of` and
`work_context._packet_dependency_ids`, which filtered strictly on that
second, packet-specific `kind`, would immediately stop seeing it. The
Python-side compatibility step only ran BEFORE migration 108, so it could
never repair this ordinary POST-upgrade write.

**Fix: use the one existing meaning everywhere, remove the second one.**
Packet dependency edges now use the SAME `kind='prerequisite'`
`WorkGraphStore.upsert_edge_in` already writes by default — there is no
packet-specific `kind` left to drift out of sync with it, so a same-endpoint
graph upsert is a genuine no-op for every packet reader, not a silent
reclassification. A packet dependency is identified by its endpoints
(`from_node LIKE 'packet:%'`, `to_node = 'packet:<id>'`) and project
ownership (`project_key = ?`) instead:

- `SubagentPackets.create` writes `kind='prerequisite'` for each declared
  dependency (`subagent_packets.py`).
- `SubagentPackets.reserve`/`_dependencies_of` and
  `work_context._packet_dependency_ids` select
  `... WHERE to_node = ? AND from_node LIKE 'packet:%' AND project_key = ?`
  — no `kind` predicate at all.
- `project_work_graph.build_graph` is unchanged: it already read every
  `work_edges` row regardless of `kind`.

**What remains in the schema-108 compatibility step.** `work_edges` is
still globally keyed by `(from_node, to_node)` alone
(`0070_project_work_graph.sql`), so a pre-108 database can still hold a row
for the EXACT `packet:<dependency> -> packet:<dependent>` pair migration
0108's backfill is about to derive from `depends_on_json` — written earlier
by `WorkGraphStore.upsert_edge_in` under that same default. When it belongs
to the SAME project, 0108's own `INSERT OR IGNORE` is now correctly a
no-op for it with ZERO kind translation needed — the pre-existing row is
already the one meaning every reader expects. The only genuine hazard left
is that same pair owned by a DIFFERENT project: `db.
_refuse_cross_project_packet_dependency_edges`, registered in
`_COMPATIBILITY_STEPS[108]`, recomputes the exact `(from_node, to_node,
owner_project_key)` triples 0108's backfill would derive (same `json_each`
shape, read-only), looks up any existing `work_edges` row at that pair, and
collects every one whose `project_key` differs from the packet's own. If
any conflict is found, it raises `MigrationIncompatible` naming every
conflicting pair BEFORE any row anywhere is written — 0108's own `.sql`
script never runs, and the database stays at its pre-108 version,
byte-for-byte as found. This mirrors `upsert_edge_in`'s own live
cross-project guard (`project_work_graph.py:590-604`, Sol correction
93638ab7): `work_edges`'s shared `(from_node, to_node)` keyspace is never
silently re-homed to another project, at write time OR at migration time.
The step itself makes ZERO writes — there is nothing left to normalize.

### Tests (`tests/test_db.py`, `tests/test_subagent_packets.py`)

- `test_migration_0108_same_project_pre_existing_prerequisite_edge_needs_
  no_translation` (`tests/test_db.py`) — stages a schema-107 database with
  `pkt-a` ← `pkt-b` via `depends_on_json` PLUS a pre-existing `work_edges`
  row for that exact pair already under `kind='prerequisite'`. After
  `Database.open` reaches 108: exactly one row survives for the pair,
  still `kind='prerequisite'`, `project_key` and the row's original
  `created_at` both preserved untouched. Then proves all three readers
  agree: (1) `build_graph` reports `dependency_ready=False`,
  `parked_reason="waiting on packet:pkt-a"`; (2)
  `work_context._packet_dependency_ids` returns `["pkt-a"]`; (3)
  `SubagentPackets.reserve("pkt-b", ...)` raises `PacketRefused` naming
  `pkt-a`. Then flips `pkt-a` to `accepted` and re-checks all three:
  `build_graph` now reports `dependency_ready=True` with no parked reason,
  and `reserve("pkt-b", ...)` now succeeds — the same durable CAS every
  real caller goes through, not a bypass.
- `test_migration_0108_refuses_a_cross_project_same_endpoint_collision`
  (`tests/test_db.py`) — same setup, but the pre-existing `work_edges` row
  is owned by `'other-project'` instead of the packets' own `'demo'`.
  `Database.open` raises `MigrationIncompatible` (message matches `"owned
  by another project"`). Verified afterwards on a fresh raw connection:
  `sqlite_master` DDL, the full `schema_migrations` ledger, and the
  conflicting `work_edges` row (project, kind, and `created_at`) are all
  byte-for-byte identical to before the attempt — `schema_migrations` max
  is still 107. No partial write anywhere.
- `test_upsert_edge_in_same_endpoints_never_diverges_from_packet_readers`
  (`tests/test_subagent_packets.py`) — the acceptance-criterion test: a
  fresh, post-108 packet dependency, then a plain
  `WorkGraphStore.upsert_edge_in` call with its own normal default for the
  SAME endpoints (exactly what an ordinary work-graph caller re-deriving
  structure would do). Proves the edge stays a single `kind='prerequisite'`
  row, and `build_graph`, `work_context._packet_dependency_ids`, and
  `SubagentPackets.reserve` all still agree the dependent is blocked, then
  all agree it is ready once the dependency is accepted.
- The pre-existing clean-backfill
  (`test_migration_0108_backfills_work_edges_from_depends_on_json`) and
  interrupted-replay (`test_migration_0108_backfill_resumes_cleanly_
  after_interruption`) tests from §4 above stay green, updated only to
  assert `kind == 'prerequisite'` instead of the old packet-specific value.

### Code touched

- `src/hermes_orchestrator/db.py` — replaced the earlier normalize-or-refuse
  compatibility function with `_refuse_cross_project_packet_dependency_
  edges`, registered in `_COMPATIBILITY_STEPS[108]`: same candidate-pair
  derivation, but only collects and raises on cross-project conflicts;
  makes zero writes (the old `UPDATE ... SET kind = ...` normalization
  branch and its `BEGIN IMMEDIATE`/`COMMIT` are gone).
- `src/hermes_orchestrator/migrations/0108_packet_dependency_edges.sql` —
  the backfill `INSERT`'s literal kind value changed to `'prerequisite'`;
  comments updated to match.
- `src/hermes_orchestrator/subagent_packets.py` — removed the old
  packet-specific kind constant; `create`'s edge INSERT and the
  `reserve`/`_dependencies_of` reader queries now use the literal
  `'prerequisite'` kind (the writer) and endpoint-prefix +
  `project_key` filtering with no `kind` predicate (the readers).
  `_dependencies_of` now takes `project_key` explicitly.
- `src/hermes_orchestrator/work_context.py` — `_packet_dependency_ids` now
  takes `project_key` explicitly and filters by endpoint prefix +
  `project_key`, not `kind`; `_planned_packets` now also selects
  `project_key` to supply it.
- `src/hermes_orchestrator/project_work_graph.py` — comment-only: no
  functional change (`build_graph`'s edge query never filtered by `kind`).
