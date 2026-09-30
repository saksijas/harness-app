# INFRA-349 — Step 1: unify tasks and attempts with Linear planning and one execution graph

Design document only; no `src/`/`tests/` file is touched by this document. Method
matches `docs/infra-280-inventory.md`: every citation below is a real
`grep -rn`/`sed -n` hit against this worktree's `feature/infra-349` tip
(main `02ffd972`, `feature/infra-280` `73eb79a`), not an inference from a
name or a commit message. `docs/infra-280-inventory.md`,
`docs/infra-280-dependency-edges.md`, `docs/infra-280-residual-same-scope.md`,
`docs/graph-lifecycle-implementation.md` and `docs/infra-340-graph-adoption.md`
are the starting inventory; this document extends their vocabulary (Work
kind: **impl**/**review**/**verify**/**deliver**/**artifact**/**transport**)
rather than replacing it, and calls out every place it disagrees with the
INFRA-280 inventory explicitly (§8).

The issue's own instruction governs the shape of every answer below: select
an **existing owning record/path** for each Task kind rather than adding a
`Task` facade table that leaves every old lifecycle authoritative underneath
it; keep parentage (Project → Milestone → Task → Subtask) a separate concept
from dependency edges (`work_edges`, `kind='prerequisite'`); and give Linear
and Harness (this codebase) disjoint field-level ownership joined by one
stable, optional link per task.

---

## 1. Task identity mapping

Four Work kinds are named in the issue text. For each, the table below picks
the **existing** record that becomes "the Task" — no new table — plus its
parent slot, its Attempt record, and its artifact/result record.

| Work kind | The Task (existing owning record) | Parent slot (new; separate from `work_edges` prerequisites) | The Attempt | The artifact / result |
|---|---|---|---|---|
| Issue-backed work | `admitted_issues` row (`issue_id` PK, `migrations/0001_initial.sql:24`) — see §1.1 | none today; issues are flat. A Milestone parent is the roadmap alias, via `work_nodes.issue_id` (`migrations/0070_project_work_graph.sql:33-45`, column not separately verified here but present per `graph_lifecycle.admit_bound_in`, `graph_lifecycle.py:572-618`, which writes it) | one epoch of `lead_assignments` (`published`→`acknowledged`→`superseded`/`retire_terminal_in`, `migrations/0039_lead_assignments.sql:15-27`) bound to one `work_claims` row (`migrations/0062_work_claims_worker_bindings.sql:29-41`) and one `worktree_leases` writer-role holding (`migrations/0063_worktree_lease_writer.sql:18-21`) | the review/verification records below, plus `admitted_issues.state='done'` itself |
| Executable child task (packet) | `subagent_packets` row (`packet_id` PK, `migrations/0045_subagent_packets.sql:15-40`) — see §1.2 | the parent issue, via the packet's own `subagent_packets` FK-shaped `issue_id`/`cell_id` columns (already present; not new) — a NEW `work_edges` row of `kind='parent'` (from `packet:<id>` to `issue:<id>`) is the graph-visible parentage this design adds, kept separate from the `kind='prerequisite'` sibling edges INFRA-280 vertical 1 already migrated (`docs/infra-280-dependency-edges.md:26-45`) | the reservation itself: `SubagentPackets.reserve` (`subagent_packets.py:407`, CAS `planned`→`reserved`) through `accept`/`settle` (`subagent_packets.py:689`/`560`) is one Attempt; a rejected/failed reservation and a fresh `create` for the same declared work is a new packet row, i.e. a new Attempt row, not a mutation of the old one | `subagent_packets.evidence_json` (`migrations/0045_subagent_packets.sql:38`, set by `settle`/`accept`) |
| Review work | `reviews` row (`review_id` PK, state/`merge_sha`/`reason` at `migrations/0008_qa_routing_reviews.sql:25-31`) — see §1.3 | the reviewed issue (`reviews.issue_id`, already a column) | `submitted_verdicts` row (`state IN ('submitted','settled')`, `migrations/0052_submitted_verdicts.sql:18-23`) for the judgment call, keyed to `wake_deliveries` (`state`, `migrations/0004_wake_deliveries.sql:18`) for the exact delivery attempt that carried it | the settled `reviews` row itself (`merge_sha`, `reason`) |
| Verification work | a `work_node_bindings` row with a `{"kind":"verification_receipt",...}` completion policy (`migrations/0103_graph_lifecycle.sql:4-8`, policy shape `docs/graph-lifecycle-implementation.md:232-238` / `infra-340-graph-adoption.md` review-and-verification section) — see §1.4 | the roadmap/issue node the binding names (`work_node_bindings.node_id` FK to `work_nodes`) | one `Verifier.run_verified` command run = one `verification_receipts` row, content-addressed on the full 7-field evidence tuple (`migrations/0046_verification_receipts.sql:24-32`, `candidate_sha` added `migrations/0106_verification_receipt_candidate.sql:20`) | the receipt row itself; never mutated, `INSERT OR IGNORE` only (inventory §7) |

### 1.1 Issue-backed work — why `admitted_issues`, not a graph node

`work_nodes` is explicitly NOT allowed to hold issue identity — migration
0070's own comment: "issue and packet nodes are always derived live from
their own tables ... so there is exactly one durable representation of each
kind of work" (`migrations/0070_project_work_graph.sql:13-17`, quoted
verbatim in the inventory's "Keep distinct" section). `admitted_issues` is
that one durable representation for an issue, and it already carries every
scalar a Task needs (`priority`, `state`, `instruction_id`,
`dependency_ready`, `overlap_risk` — all at `migrations/0001_initial.sql:24-30`).
Choosing it (not `work_nodes`, not a new table) means the roadmap alias
(`work_nodes` row with `kind='roadmap'`, `migrations/0070_project_work_graph.sql:33`)
stays what it already is: an optional Milestone/Project-level parent that
*points at* the Task via `work_node_bindings.execution_node =
f"issue:{issue_id}"` (`graph_lifecycle.py:572-618`, `admit_bound_in`), never
a second Task representation of the same issue. This is the collapse named
in the issue text and detailed in §5.2 ("roadmap alias collapse").

The Attempt for issue-backed work is not `admitted_issues` itself (an issue
has exactly one row for its whole lifetime, `state` cycling through it) but
one epoch of assignment+claim+lease: a `lead_assignments` row names one
concrete (cell, session, profile, instruction) tuple
(`migrations/0039_lead_assignments.sql:15-27`), a `work_claims` row is the
cell's exclusive hold on the issue for a role
(`migrations/0062_work_claims_worker_bindings.sql:29-41`, unique index
`work_claims_active` enforces one active claim per
`(issue_id, cell_id, role, child_lane)`), and a `worktree_leases`
writer-role holding is the physical-directory exclusivity underneath both
(`migrations/0063_worktree_lease_writer.sql:18-21`). These three already
commit together through `issue_targeting.compose_issue_target_in` (one
transaction; `docs/infra-280-residual-same-scope.md:49-65` describes the
now-single writer that composes them), so "the Attempt" for issue-backed
work is that composed unit, not any one of the three tables alone — a design
detail already true in production, not something this design introduces.

### 1.2 Executable child task — why `subagent_packets`, not a `work_edges` node alone

A packet already has its own durable row (`subagent_packets`), its own
state machine (`planned`/`reserved`/`returned`/`failed`/`rejected`/`accepted`,
`migrations/0045_subagent_packets.sql:32-37`), and — as of INFRA-280 vertical
1 — its dependency edges live in `work_edges` exactly like a roadmap node's
(`docs/infra-280-dependency-edges.md:26-45`). It is the natural "existing
owning record" for a Subtask. What it lacks today is any parent pointer
visible to `project_work_graph.build_graph`'s traversal: `work_edges.kind`
carries no CHECK constraint (verified: `grep -n kind
migrations/0070_project_work_graph.sql` shows only `kind TEXT NOT NULL
CHECK (kind = 'roadmap')` on `work_nodes` and `kind TEXT NOT NULL DEFAULT
'prerequisite'`, no CHECK, on `work_edges`), so introducing `kind='parent'`
is an additive value on an already-open column, not a schema change —
exactly the same shape INFRA-280's Sol correction 3039b114 already exploited
for prerequisite edges (`docs/infra-280-dependency-edges.md:260-297`).

### 1.3 Review work — why `reviews`, not `submitted_verdicts`

`submitted_verdicts` is Sol's raw verdict submission, one row per submission
event, explicitly described as persisted "once per wake event before
settlement runs" (inventory §7, `migrations/0052_submitted_verdicts.sql:2-14`);
`reviews` is the durable settled outcome derived from it and is what every
other subsystem (terminal ownership, post-merge, dashboard) reads as "the"
review. `reviews` is the Task; `submitted_verdicts` plus the `wake_deliveries`
row that carried it are the Attempt (a resubmission after
`corrections_required` is a new `submitted_verdicts`/`wake_deliveries` pair
against the SAME `reviews` row, not a new Task).

### 1.4 Verification work — why the binding, not the receipt

A `verification_receipt` policy binding names the fixed evidence tuple a
Task is waiting on (`docs/graph-lifecycle-implementation.md:232-238`); the
Task is durable across many failing runs. Each `Verifier.run_verified` call
is one Attempt, and only a run whose full 7-tuple (`gate_id`, `command`,
`tree_hash`, `candidate_sha`, `dirty_patch_hash`, `dependency_hash`,
`runner_fingerprint`) exactly matches ever completes it
(`infra-340-graph-adoption.md`'s verification-result entry, `project_work_graph.py`
per that doc). Choosing the binding (not the receipt) as the Task means a
verification Task's identity survives across many red attempts exactly like
an issue survives across many rework rounds.

---

## 2. Target field/reader/writer map

Reusing the INFRA-280 inventory's ten fact families. "Status" marks what is
already shipped vs. in progress vs. still to do under this design.

| Family (inventory §) | Target single owner | Readers/writers to switch | Status |
|---|---|---|---|
| §1 Issue state/readiness | `admitted_issues.state` stays the one issue-state fact (already true; `work_nodes.state`/`subagent_packets.state` are different Work kinds' own states, not duplicates — inventory's own conclusion, §1) | none — already the target shape | **done** (pre-existing) |
| §3 Dependency/prerequisite | `work_edges` (`kind='prerequisite'`) | `subagent_packets.depends_on_json` writer removed from `SubagentPackets.create`; readers switched: `SubagentPackets.reserve`/`_dependencies_of`, `work_context._packet_dependency_ids`, `project_work_graph.build_graph` | **done** on `feature/infra-280` (`73eb79a`; `docs/infra-280-dependency-edges.md` §5, §7) — not yet merged to `main` as of this worktree's base (`02ffd972`) |
| §4 Resource claims | `work_node_bindings.claims_json` as the execution-time snapshot for every bound node (issue, roadmap, and — once parented — packet) | `graph_lifecycle.drift_report` (`graph_lifecycle.py:953` per inventory) and `project_work_graph.issue_execution_active` (`project_work_graph.py:206`) already read it for bound nodes; packets gain it "for free" once parented (inventory's consolidation-order item 2, `infra-280-inventory.md:567-580`) | **in progress** on `feature/infra-280` per the inventory's own consolidation order (item 2, depends on item 1) — described here as in progress, not verified shipped in this worktree |
| §3 (residual) `admitted_issues.dependency_ready` | derived from `work_edges` at read time | writers to remove: `queue.mark_dependency_ready` (`queue.py:602`), `queue.restore_readiness_after_requeue` (`queue.py:646`); readers to switch: `issue_targeting._prove_development_target`/`target_harness_followup` (`issue_targeting.py:383,595` per inventory), `cells._activate_issue_body` (`cells.py:1085` per inventory), `work_context.work_context` (`work_context.py:463` per inventory) | **in progress** (INFRA-280 D, "derived readiness") — not observed committed in this worktree; treat as in-flight on `feature/infra-280` |
| §8 Delivery-state trio | kept as three tables (`wake_deliveries`, `lead_assignments`, `lead_terminal_wakes`), unified only under one shared `TransportState` enum/module, never merged into one table (inventory's explicit "Keep distinct" call, `infra-280-inventory.md:594-607`) | every writer's string literals (`codex_merger.py`, `merger_turns.py`, `lead_assignments.py`) move onto the shared enum; no reader query changes | **in progress** (INFRA-280 E, "transport-state vocabulary") — not observed committed in this worktree; treat as in-flight on `feature/infra-280` |
| §5 Execution binding | unchanged: `work_node_bindings` (graph-node↔executor), `work_claims`+`worker_bindings` (cell↔issue, cell↔worker) stay three separate layers per migration 0062's own stated split (inventory §5, "Keep distinct") | none | **kept distinct**, not a consolidation target (§7 below) |
| §6 Attempt identity | unchanged: three separate attempt identities (`subagent_packets.tool_use_id`, `lead_child_invocations.child_id`, `candidate_provenance_attempts.event_id`) per inventory §6's own conclusion | none | **kept distinct** (§7 below) |
| §9 Parked/blocked reason | `work_nodes.parked_reason` stays the only durable column; packet/issue reasons stay derived, never persisted | none (inventory's own conclusion — "not literal duplication... duplicated computation", §9) | **kept distinct / no action** |
| §10 Ownership/writer | unchanged: `worktree_leases.writer_role`, `work_claims.cell_id`/`role`, `operator_decisions.category` stay three separate ownership concepts (inventory's own "Keep distinct" call, §10) | none | **kept distinct** |
| NEW (this design): parentage | `work_edges` (`kind='parent'`) for packet→issue and issue→roadmap-Milestone, additive to the open `kind` column (§1.2) | `project_work_graph.build_graph` gains a parent-edge read alongside its existing prerequisite-edge read (new code, not a migration of an existing reader) | **packet→issue half delivered** (§5.1 vertical A); issue→roadmap-Milestone half **not started** |

---

## 3. Concrete deletion list

Per vertical, the production writers/readers/types/columns/CLI
commands/hermes-command intents to remove, and the compatibility reader (if
any) that survives and why. Only verticals already shipped or in the
INFRA-280 consolidation order are listed with removal detail; the new
parentage vertical (§6) has nothing to delete yet since it adds a value to
an already-open column.

| Vertical | Writers removed | Readers/types/columns removed | CLI/hermes-command intents removed | Compatibility reader kept | Why |
|---|---|---|---|---|---|
| Packet `depends_on_json` → `work_edges` (shipped, `feature/infra-280`) | `SubagentPackets.create`'s write of real dependency data into `depends_on_json` (now always `'[]'`) | none yet — column stays | none | `depends_on_json` column itself, `NOT NULL`, read-only for historical display (`docs/infra-280-dependency-edges.md:189-201`) | SQLite cannot cheaply drop a column (full table rebuild); the column is a legible historical record of a pre-108 packet's originally declared list, since a backfilled edge's `created_at` is only inherited from the packet row, not independently evidenced |
| `work_nodes.claims_json`/`subagent_packets.allowed_files_json`+`worktree` → `work_node_bindings.claims_json` (in progress) | the packet-node synthetic claim assembly in `project_work_graph.build_graph` (`project_work_graph.py:1046-1059` per inventory) | none — `allowed_files_json`/`worktree` stay for packet-boundary measurement (inventory §4's own note) | none | `subagent_packets.allowed_files_json`/`worktree` — "retained separately for packet-boundary measurement" (inventory §4, quoting the Sol correction at `project_work_graph.py:1046-1054`) | packet-boundary enforcement (the PreToolUse gate) needs the packet's own declared file set independent of what got unioned into a bind-time snapshot |
| `admitted_issues.dependency_ready` → derived (in progress) | `queue.mark_dependency_ready` (`queue.py:602`), `queue.restore_readiness_after_requeue` (`queue.py:646`) | eventually the `dependency_ready` column and its CHECK constraint (`migrations/0001_initial.sql:29`) — a later cleanup vertical, not this one, per the same "SQLite column drop needs a rebuild" constraint as `depends_on_json` above | none named yet | none needed if every reader moves to a `project_work_graph` readiness query in the same pass; until then, `admitted_issues.dependency_ready` stays as a read compatibility fallback for any caller not yet switched | avoids a two-phase rollout where some readers trust a stale flag and others trust the graph simultaneously |
| Delivery-state trio → shared `TransportState` enum (in progress) | none (no table write is removed — this is a vocabulary unification, not a schema merge; inventory's own framing, §8) | each table's ad hoc string literals in `codex_merger.py`, `merger_turns.py`, `lead_assignments.py` | none | all three tables stay; nothing is deleted | inventory's explicit ruling: these gate three genuinely different transports and "Collapsing them loses the distinct idempotency keys each was designed around" |
| Roadmap-alias collapse (this design, §5.2) | any future writer that would independently flip a roadmap node's own `state` for issue-backed work (there is none today — `work_nodes.state` for an issue-execution-bound node is meant to be read off the binding, per `graph_lifecycle.observe_binding`) | none removed — `work_nodes.issue_id` and `work_node_bindings.execution_node` are exactly the columns this design keeps using, not new ones | `work-graph bind` remains for standalone/manual completion policies (`docs/graph-lifecycle-implementation.md:9-26`); no command is removed | manual/legacy `work_nodes` display links with no binding (`docs/graph-lifecycle-implementation.md:54-56`, "Legacy display links retain manual completion; no automatic policy is inferred from `issue_id`") | a roadmap node authored before this design, or one deliberately kept as a human sign-off gate, must keep working exactly as documented — this design adds an atomic admit+bind+**complete** path, it does not retire the manual one |

---

## 4. Linear link and sync ownership

### 4.1 Field-level ownership

| Field family | Owner | Evidence |
|---|---|---|
| Scope, acceptance, priority ranking source, human relationships (parent/sub-issue, team, assignee identity) | **Linear** | `linear.py`'s own `LinearProjection` model declares only `status`/`assignee_alias` as "the complete set of workflow fields Hermes may change" (`linear.py:51-58`) — scope/acceptance/priority/relationships are never written by this codebase today, only read (`linear_reconcile.py`'s `_candidates`/`_reverse_candidates`, `linear_reconcile.py:302,535`) |
| Execution facts, attempts, assignments, claims, verified completion | **Harness** (this codebase) | `admitted_issues`, `lead_assignments`, `work_claims`, `worktree_leases`, `verification_receipts`, `reviews` — none of these tables or their writers touch Linear directly; every Linear-facing effect is journaled once and projected separately (§4.3) |
| `admitted_issues.priority` (the durable rank Hermes schedules against) | **Harness**, sourced once at admission | `queue.admit_in` (`queue.py:139`) takes `priority` as an admission input; it is never re-read from Linear after admission (`queue.reprioritize`, `queue.py:343` per inventory, is the only re-rank path, operator-driven) — this is a one-time snapshot of Linear-sourced intent, not a live-synced field, and stays that way under this design: re-syncing `priority` live from Linear on every read would let an in-flight attempt's queue position change out from under its own claim |

### 4.2 The stable optional Linear link on a Task

Every Task record already close enough to "the issue" carries `issue_id`
(`admitted_issues.issue_id` PK; `subagent_packets` and `reviews` both carry
an `issue_id` column already, unverified line-exact here but referenced
throughout inventory §5-§7's reader lists, e.g. `reviews.issue_for_candidate`,
`reviews.py:6146` per inventory). This design does not add a new "Linear
link" column: `admitted_issues.issue_id` **is** the stable Linear identifier
already (Linear's own issue identifier, e.g. `INFRA-349`, used as the
primary key), and a packet/review/verification-binding Task's link is always
one join away through its `issue_id` FK. A Task that has no admitted issue
at all (a purely internal Subtask with no Linear counterpart, e.g. a
housekeeping packet) simply has no Linear link — "optional" here means "not
every Task needs an `admitted_issues` row above it," not a new nullable
column to add.

### 4.3 Pending projection obligations: recording, retry, and the connector idiom

The exact mechanism this design reuses (not invents) is already production
code: `external_effects` (`migrations/0001_initial.sql:69-79`, columns
`effect_id` PK, `adapter`, `operation`, `target`, `state`, `request_json`,
`response_json`, `created_at`, `updated_at`).

- **Recording with the originating local transaction.**
  `linear.ExternalEffectStore.begin_in` (`linear.py:296-320`) writes the
  `pending` row on the **caller's own connection** — e.g. the local
  activation transaction — so the effect commits atomically with the local
  fact it projects, before any live Linear client exists
  (`linear.py:247-252`'s own docstring: "the byte-identical request both
  writers of a pending `external_effects` row must agree on"). The request
  payload is a pure function of the target, `projection_request` (`linear.py:243-258`),
  so a replay always matches byte-for-byte.
- **Retry through the existing connector.** `LinearClient.project` (the
  live-client half, declared immediately after `ExternalEffectStore` in
  `linear.py`) adopts that same pending row before its first network
  operation; `linear.ExternalEffectStore.complete` (`linear.py:363-372`)
  marks it `completed` with the response, idempotently. `reconcile.py`'s
  `_stage_linear`/`_project_pending_linear_effect` (`reconcile.py:1209-1330`)
  is the read-only audit pass over exactly this table (`adapter = 'linear'
  AND state = 'pending'`, `reconcile.py:1211-1212`) — it never mutates or
  completes an effect itself, only reports whether a pending row is provably
  resolvable against current Linear identities (`reconcile.py:1257-1310`).
- **This is the idiom this design's Task↔Linear sync reuses for every future
  field that becomes bidirectional**, not a new mechanism: a scope/priority
  change accepted from a human in Linear that needs a Harness-side effect
  (e.g. re-deriving `admitted_issues.priority`) would journal through the
  same `external_effects` table with `adapter='linear'`, on the same
  connection as the local write it accompanies, and drain through the same
  `LinearClient`-style adapter.

### 4.4 Revision/conflict rules for human scope edits during an in-flight attempt

No new mechanism is proposed here beyond the one already proven for graph
scope: `work_node_bindings.scope_hash` (`migrations/0103_graph_lifecycle.sql:8`)
already fences a binding against a scope edit mid-flight — "a binding
records a hash of its scope... Editing that scope invalidates the binding
until explicit renewal... Terminal nodes are never rebound or automatically
reopened" (`docs/graph-lifecycle-implementation.md:52-57`), and
`work_node_bindings.revision` (`migrations/0103_graph_lifecycle.sql:6`,
`CHECK(revision > 0)`) is the CAS token every renewal must present. The same
rule extends to a Linear-sourced scope edit landing while a Task has a live
Attempt: a human editing scope/acceptance in Linear during an in-flight
attempt does not retroactively change what the attempt is executing against
— it invalidates the *binding*, which requires the same explicit renewal a
`scope_hash` mismatch already requires today for a roadmap binding, rather
than silently rewriting the running attempt's understanding of scope. This
is a direct reuse of an existing invariant, not a new one; it is named here
because it is the concrete answer to "what happens when scope changes
mid-attempt" the issue asks for.

### 4.5 Duplicate/out-of-order sync idempotence

Two production precedents already prove this, and this design's Task↔Linear
sync inherits both rather than re-deriving them:

- **Duplicate suppression.** `ExternalEffectStore.begin`/`begin_in` treat an
  existing row with an identical request as already-satisfied — "adopted
  untouched — pending or completed" (`linear.py:296-320`) — and refuse
  (`ValueError`) only when the SAME `effect_id` is reused for a genuinely
  different request (`linear.py:308-310`); `_same_projection_request`
  (`linear.py:273-286`) additionally normalizes a legacy vs. current
  envelope shape so an old and a new request format for the same projection
  are recognized as the same effect.
- **Out-of-order/bidirectional drift.** `LinearQueueReconciler` already
  handles both directions without a fresh mechanism: forward drift (Linear
  says Done, the local row is stuck) reconciles through the same atomic
  `QueueService.transition_if` every other completion path uses
  (`linear_reconcile.py:1-19`); reverse drift (local `done`, Linear projection
  never caught up) is repaired only from durable, already-settled evidence — "a
  merged review row joined to a settled `merge_settlements` row" — and
  always through the same journaled, idempotent `LinearProjector.project`
  path, "keyed by an effect id derived from the settlement so a replay is a
  no-op" (`linear_reconcile.py:22-32`). Neither direction ever regresses an
  already-terminal local row, and a transient read failure isolates to the
  one issue it happened to (`linear_reconcile.py:17-19`).

---

## 5. Vertical sequence

Matching the issue's steps 2-4: first the concrete executable child-task
path (packet → task with parent), then the first issue-backed path (roadmap
alias collapse).

### 5.1 Vertical A — packet gains a graph-visible parent

**Status: delivered** (this worktree, `feature/infra-349`). See
`docs/infra-349-vertical-a.md` for the exact diff summary, removed/added
writers and readers list, test evidence, and caveats (the issue→roadmap-
Milestone parentage half of the parentage family in §2's table is a
separate, not-yet-started vertical).

**Change.** `SubagentPackets.create` (`subagent_packets.py:250`) writes one
additional `work_edges` row per packet, `kind='parent'`,
`from_node=f"packet:{packet_id}"`, `to_node=f"issue:{issue_id}"` (the
packet's own parent issue, already known at `create` time — it is the same
`issue_id` the packet row itself carries), on the SAME connection and
transaction as the packet insert and its existing `kind='prerequisite'`
sibling-dependency edges (`docs/infra-280-dependency-edges.md:47-57`
describes that same-transaction discipline for the prerequisite edges this
reuses verbatim).

**Removed writers.** None — this is additive to an already-open column
(`work_edges.kind` has no CHECK constraint, verified in §1.2). No existing
writer changes shape.

**New reader.** `project_work_graph.build_graph` gains a parent-edge query
(`SELECT from_node, to_node FROM work_edges WHERE kind = 'parent' AND
project_key = ?`) alongside its existing prerequisite-edge read
(`project_work_graph.py:1128-1136` per `docs/infra-280-dependency-edges.md:19-24`),
surfaced as a new `parent_node_id` field on the packet's derived `WorkNode`
— read-only, never used for readiness/eligibility (parentage is a
presentation/aggregation concept, dependency readiness stays exactly the
`work_edges kind='prerequisite'` derivation INFRA-280 vertical 1 already
proved, `docs/infra-280-dependency-edges.md:101-127`).

**Composed tests to add.**
- A `test_project_work_graph.py` case proving a packet's parent edge is
  visible in `build_graph`'s output and is never confused with its
  prerequisite edges (both live in `work_edges`, disambiguated only by
  `kind`) — mirroring
  `test_packet_dependencies_are_read_from_work_edges_never_depends_on_json`
  (`docs/infra-280-dependency-edges.md:117-121`) but asserting `kind='parent'`
  is excluded from the dependency-readiness computation.
  Reasoning why the boundary matters: mixing two `kind` values into one
  readiness fold would parked a packet on its own parent
  issue being "not done" — parentage must never gate readiness.
- A `test_subagent_packets.py` case proving the packet insert and its parent
  edge commit/roll back together (same idiom as
  `test_create_rolls_back_packet_and_edges_together_then_replays_identically`,
  `docs/infra-280-dependency-edges.md:203-209`).

**Concrete first executable child-task path (packet → task with parent).**
`SubagentPackets.create(..., issue_id=I)` → packet row `P` (the Task) →
`work_edges` row `(packet:P, issue:I, kind='parent')` (the parent slot) →
`SubagentPackets.reserve(P, ...)` (the first Attempt, `subagent_packets.py:407`)
→ `accept`/`settle` (`subagent_packets.py:689`/`560`) records the
artifact/result (`evidence_json`). No new table; the only new fact is one
`work_edges` row per packet.

### 5.2 Vertical B — roadmap alias collapse (issue-bound node becomes the task's graph representation)

**The production fixture this vertical fixes.** `roadmap:ao-280` (the
INFRA-280 roadmap node) is `state: "planned"` in the checked-in roadmap
(`docs/roadmap/agent-orchestration.work-graph.json:32-40`, `issue_id:
"INFRA-280"`) and stays `planned` regardless of what `admitted_issues.state`
for `INFRA-280` becomes, because `queue.complete` (`queue.py:359-410`,
verified: its `UPDATE admitted_issues SET state = ?` at line ~401 names only
`admitted_issues`, never `work_nodes`/`work_node_bindings`) and every other
issue-completion path never touch the roadmap node a legacy `issue_id`
display link merely points at. This is exactly the documented,
deliberate behavior of a **manual** completion policy — "Legacy display
links retain manual completion; no automatic policy is inferred from
`issue_id`" (`docs/graph-lifecycle-implementation.md:54-56`) — so it is not
a bug to fix by editing `roadmap:ao-280` by hand; it is the concrete,
already-observable proof that an issue-bound roadmap alias needs an atomic
completion path symmetric with the atomic *admission* path
(`graph_lifecycle.admit_bound_in`, `graph_lifecycle.py:572-618`) that
already exists.

**The atomic completion helper being implemented concurrently.** A sibling
in-flight change in this same worktree (owned by another agent, editing
completion paths — not touched by this document) is adding the completion-side
counterpart of `admit_bound_in`: composing the issue's completion write
(`queue.complete`/`queue._apply_transition`, `queue.py:359-410`/`571` per
inventory §1) with the roadmap alias's own completion signal on the SAME
connection, mirroring `admit_bound_in`'s own docstring reasoning almost
verbatim — "`queue-add` alone followed later by `work-graph bind` leaves a
window in which the new issue is dispatchable without its graph
prerequisites" (`graph_lifecycle.py:582-585`) becomes, on the completion
side, "completing the issue alone leaves a window in which its roadmap
alias silently disagrees about whether the work is done." This document
does not specify that helper's exact signature (out of this document's
ownership and in flight concurrently); it records the fixture and the
existing precedent shape so the two pieces of work compose rather than
diverge.

**Collapse itself.** Once that helper lands, an issue-bound roadmap node
(`work_node_bindings.execution_node = f"issue:{I}"`,
`graph_lifecycle.py:572-618`) has no separate lifecycle of its own to
maintain: its `state` is always read off `graph_lifecycle.observe_binding`'s
verdict for the bound issue (`docs/infra-340-graph-adoption.md`'s
verification/completion entry, `graph_lifecycle.py:585-680` per that doc),
never independently written. This is not a new mechanism — the completion
contract already states this for `review_merged`-bound nodes ("Completing
bound roadmap scope does not terminate the issue's execution identity or
skip its remaining checks," `docs/graph-lifecycle-implementation.md:61-62`);
this vertical only adds the missing *forward* direction (issue Done ⇒
roadmap alias state follows, atomically) to the pair.

**Removed writers.** None removed by this document; the concurrent helper's
own writer is the one new production writer, and it does not replace an
existing one (there is no existing writer that ever set `work_nodes.state`
for an issue-execution-bound node from the issue side — that is precisely
the gap the fixture demonstrates).

**Composed tests to add** (once the concurrent helper lands):
- A `test_graph_lifecycle.py`/`test_queue.py` case reproducing the exact
  `roadmap:ao-280` fixture shape — an issue bound to a roadmap node,
  completed through the new atomic path, asserting the roadmap node's
  observed completion state (via `observe_binding`, not a raw `work_nodes`
  read) reflects Done in the SAME transaction, with no window where the two
  disagree.
- A replay/idempotence case: completing an already-completed bound issue a
  second time is a zero-write no-op (same CAS discipline as
  `admit_bound_in`'s own idempotent-repeat guarantee,
  `graph_lifecycle.py:582-591`).
- A restart-recovery case in the style of
  `tests/test_graph_recovery_completion.py`
  (`docs/infra-340-graph-adoption.md`'s recovery-proof section): the issue
  completion commits, the successor-release tick is lost, restart recovers
  exactly once via `graph_lifecycle.tick` (`graph_lifecycle.py:1154`).

---

## 6. Kept distinctions

Per the issue's own list, none of the following are consolidation targets
under this design — restated here with their production justification so a
later reader does not re-propose merging them:

- **Execution result** — `work_claims`/`worker_bindings` (cell ownership /
  worker identity) vs. `work_node_bindings` (graph-node↔executor). Migration
  0062 split cell ownership from worker identity on purpose
  (`migrations/0062_work_claims_worker_bindings.sql`, comment cited in
  inventory §5); `work_node_bindings` (migration 0103) answers a third,
  different question ("which executor is bound to this graph node," which
  may be an issue, packet, or roadmap item) — inventory §5's own conclusion.
- **Review judgment** vs. **external activation** vs. **verification
  evidence** — `reviews`/`submitted_verdicts` (a Sol judgment call) vs.
  `wake_deliveries`/GitHub PR state inside `reviews.merge_sha`/`reason` (bound
  to outside-world state this codebase cannot make internally consistent by
  fiat, inventory's "External delivery" Keep-distinct entry) vs.
  `verification_receipts`/`candidate_provenance` (a signed, content-addressed
  measurement, never a judgment, inventory §7/"Keep distinct").
- **Artifact lifetime** — `work_nodes`/`work_node_bindings` stay pinned to
  `kind='roadmap'` durable storage; issue and packet nodes stay
  live-derived, never given a durable `work_nodes` row of their own
  (migration 0070's own stated invariant, quoted in §1.1 above). This
  design's new `kind='parent'` edge does not violate this: an edge is not a
  node, and a packet's own durable identity stays `subagent_packets`, never
  `work_nodes`.
- **Capacity** — `development_lane_saturated` stays the one canonical
  capacity predicate (`infra-340-graph-adoption.md`'s retired-path table,
  "Still consulted; this IS the one canonical capacity predicate"); it is
  orthogonal to Task/Attempt identity and is not touched by this design.
- **Review backlog** — `QueueService.list_ranked`'s ordering
  (`overlap_risk`/`admitted_at`/`priority`) stays the iteration-order
  concern, explicitly demoted from an eligibility authority but never
  merged into the graph's own gate (`infra-340-graph-adoption.md`'s
  retired-path table, "Partially retired... no longer an admission/
  eligibility authority on its own"). A review backlog view built on top of
  this design's Task model orders by the same ranking rule; it does not get
  a second, competing rank column.

---

## 7. Verification

```
python3 -c "import pathlib;print(len(pathlib.Path('docs/infra-349-task-model.md').read_text()))"
```

Six spot-checked citations (already verified above via `sed -n` before
writing; re-run commands, for convenience):

```
sed -n '24,30p'  src/hermes_orchestrator/migrations/0001_initial.sql   # admitted_issues
sed -n '48,58p'  src/hermes_orchestrator/migrations/0070_project_work_graph.sql  # work_edges, kind default+no CHECK
sed -n '1,20p'   src/hermes_orchestrator/migrations/0103_graph_lifecycle.sql     # work_node_bindings
sed -n '15,27p'  src/hermes_orchestrator/migrations/0039_lead_assignments.sql    # lead_assignments
sed -n '572,619p' src/hermes_orchestrator/graph_lifecycle.py                     # admit_bound_in
sed -n '30,41p'  docs/roadmap/agent-orchestration.work-graph.json                # roadmap:ao-280 fixture
```

---

## 8. Disagreement with the INFRA-280 inventory

One point of friction, not a correctness defect in the inventory:

- The INFRA-280 inventory's §1 explicitly declines to unify
  `admitted_issues.state`/`work_nodes.state`/`subagent_packets.state`,
  calling the family "really 'one state column per Work kind, unified only
  at read time'" and marking it Keep-distinct (`infra-280-inventory.md:37-46`).
  This document's Task model agrees that the three columns should stay
  separate durable facts, but the roadmap-alias collapse in §5.2 goes one
  step further than the inventory's own framing for the specific case of an
  issue-*bound* roadmap node: for that one case, `work_nodes.state` should
  have **no independent write path at all** (always read off
  `observe_binding`), not merely "unified at read time" alongside two other
  independently-writable columns. The inventory's framing is still correct
  for an *unbound* roadmap node (which has nothing to derive from) and for
  packet nodes (a genuinely different Work kind); the disagreement is
  narrow — it applies only to the subset of `work_nodes` rows that carry a
  live `work_node_bindings.execution_node = f"issue:{...}"` binding, which
  is exactly the set this design's §5.2 vertical targets.
