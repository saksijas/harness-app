# Active worker capacity and child executions (INFRA-359)

Operator contract (2026-09-16): "Those slots shouldn't be held for work
that's unresolved. We should be limiting based on active workers and keep
work that's in progress moving through a queue." and "The builders should
aim to fill the maximum number of slots that they can based on the graph."

This document is the design contract every INFRA-359 slice implements
against. Section numbers are referenced from child briefs and from the
review contract (`docs/review-contract.md`).

## 1. What a worker slot is

A Builder execution slot is consumed by exactly two kinds of durable fact,
counted per project (the project's active cells and the sessions bound to
them):

1. **A current native child execution** -- a `lead_children` row in state
   `started`. After migration 0113 one row is one execution of one child
   (`execution` sequence per `child_id`), so a child Claude Code resumed
   for new work has its own live row while its earlier completion stays
   in history.
2. **An atomic launch reservation** -- a `subagent_packets` row in state
   `reserved` (the PreToolUse `Agent` gate's reservation) or a
   `lead_children` row in state `reserved` (the PreToolUse `SendMessage`
   resume gate's reservation), until the execution it launched is bound
   to the same invocation id.

A reservation and the execution it launched are the same worker only
when they carry the same invocation id (section 7.3 is the exact rule;
the cardinality pairing this section first proposed was rejected by
correction d1dc74cc and is gone):

    workers(session) = |{T : reserved packet with tool_use_id T}
                        ∪ {T : execution in (reserved, started) bound to T}|
                     + |executions in (reserved, started) with NULL T|

An execution that is not yet bound counts as its own worker until
exact evidence binds it. A resumed execution is reserved by the
SendMessage gate and counts from that moment. Multiple concurrent
workers on one issue count separately.

Consuming **zero** slots, by contract: admitted/unresolved issues in any
lifecycle state, acknowledged or published assignments, held or pending
reviews, pending or acknowledged corrections, retained work claims,
worktree leases, `returned`/`planned`/`completed` packets, and an idle
lead. The lead's own turn is not a countable worker: there is no durable
invocation for it and a process's existence is never evidence that work
is running, so direct lead execution is deliberately uncounted and
documented as such.

The cap is unchanged: `execution_occupancy.resolve_slot_limit`
(`ThroughputPolicy.max_slices`, the implementer role's `max_slices`, and
the contract bound of six, narrowing only). `SubagentPackets.reserve`
enforces it inside its own `BEGIN IMMEDIATE` transaction against this
same count, so six concurrent invocations are admitted and a seventh is
refused atomically, including several workers for one issue.

## 2. Child execution lifecycle (lead_children after 0113)

Correction d1dc74cc replaced the start, stop and evidence rules below
with the identity-based rules of sections 7.1 and 7.2; where the two
disagree, section 7 is authoritative. The column and index description
remains current (plus the `reserved` state and the
`lead_children_reserved` index).

Columns: `session_id, child_id, execution, state, started_at,
completed_at, tool_use_id, stop_observed`. Primary key `(session_id,
child_id, execution)`. Partial unique index on `(session_id,
tool_use_id)` where not NULL: one invocation binds at most one execution.

Native facts, captured on Claude Code 2.1.273 in an isolated fixture
(`docs/infra-359-native-hook-capture.md`,
`tests/fixtures/native_subagent_hooks/`): SubagentStart carries
`agent_id` and no invocation id; SubagentStop carries `agent_id` and
`last_assistant_message` and NO `tool_use_id` (the docs list one; the
live build does not send it). The invocation id is on PreToolUse
(`Agent`, and `SendMessage` whose `tool_input.to` names the agent). A
resume is exclusively `SendMessage(to=agent_id)`: it fires SubagentStart
again with the SAME `agent_id`, the runtime only restarts a child that
has stopped, and the resumed execution's completion arrives in the
parent transcript as a `<task-notification>` whose `<task-id>` is the
agent id and `<tool-use-id>` is the SendMessage call's id. The first,
synchronous Agent call leaves a `tool_result` naming `agentId` and its
`tool_use_id` (launch result).

Transitions, all in `LeadChildTracker`:

- **start** (`child_started`). Gates unchanged. No open execution ->
  insert execution `max+1` (or 1), `started`, `tool_use_id` NULL. An
  open execution exists -> the runtime restarted a child that had
  stopped, so that execution's stop was lost or is late: close it in
  the same transaction (`completed`, `stop_observed = 0`, one
  `lead_child.execution_superseded` event, reason
  `restarted_before_stop`) and open the next execution. The worker
  count is unchanged by this close (the child never freed its slot), so
  it emits no refill/continuation effect and no replenish.
- **stop** (`child_completed`, identity-less). Cases, in order:
  1. exactly one open execution and NO execution of this child with
     `stop_observed = 0`: settle it (today's CAS, with every
     continuation/refill/replenish effect).
  2. exactly one open execution AND an older execution with
     `stop_observed = 0`: the stop is ambiguous (the late old stop or
     the current one). If the open execution is bound to an invocation
     the transcript already shows a `<task-notification>` for, settle
     the open execution; otherwise absorb the stop as the missing old
     one (`stop_observed = 1` on the oldest such row, one
     `lead_child.stop_absorbed` event, zero refill) and leave the open
     execution for evidence. Convergence is guaranteed: a resume always
     completes with a notification naming its invocation.
  3. no open execution and an execution with `stop_observed = 0`:
     absorb as in 2.
  4. no open execution, nothing to absorb: the child ran without an
     observed start (lost SubagentStart). For a bound session record one
     recovered execution directly in state `completed`
     (`lead_child.execution_recovered`), no refill; an unbound session
     writes nothing.
  Known limit, stated rather than hidden: a re-delivered duplicate of a
  stop that was already observed cannot be told from the current stop
  by the payload alone, so case 1 settles on it; the next evidence pass
  re-proves the child through its notification/liveness and the ledger
  converges without a ghost.
- **evidence** (`bind_invocations`, `reconcile_stale_children`, the
  Stop hook and the daemon sweep). Launch results bind `(child ->
  tool_use_id)` to that child's execution 1 when unbound (the
  launch record pairs `agentId` with the launching id explicitly). A
  `<task-notification>` `(child, T, status)`: T bound to an execution ->
  settle it if open (stop_observed = 1); T unbound and the child has an
  open execution -> bind and settle it; T unbound and no open execution
  -> record a recovered completed execution bound to T. Ambiguity is a
  `tool_use_id` shared by two children in one session, or a second
  distinct candidate for an execution already bound; journaled once as
  `lead_child.invocation_ambiguous`, never resolved by guessing.
  Liveness reconciliation (`inactive:<age>`, `legacy:no-artefacts`) is
  unchanged and applies per open execution.

Every count that used to read `state = 'started'` rows keeps reading
them; a row is now an execution, which is exactly the entity those
reads meant. Readers that list *children* use `DISTINCT child_id`.

`_settle_child_packets` settles a reserved packet by a completed
execution's bound `tool_use_id` first and falls back to the transcript
scan only for unbound completions. Resumes pass no PreToolUse `Agent`
gate, so a resumed execution holds no packet and is counted from its
row alone (section 1); gating resumes at `SendMessage` is a documented
follow-up, not part of this delivery.

## 3. Consumers of the capacity count

`execution_occupancy` exposes ONE predicate, `active_workers(reader,
project_key) -> ActiveWorkers` (`count`, per-session and per-issue
detail), and `worker_slots_saturated(reader, project_key, limit)`.
`occupying_issue_ids`, `occupied_slot_count`,
`issue_occupies_execution_slot` and `execution_slots_saturated` are
removed together with `cells._OCCUPYING_ISSUE_STATES`-era wording.

Issue dispatch no longer consumes a slot and is no longer refused for
"lane saturated": `cells._activate_issue_transaction`,
`issue_targeting` (development and harness targets), `Scheduler.plan`
and `select_dispatch`, `project_work_graph.build_graph` eligibility,
`project_driver` replenishment/headroom, `work_context`, `lead_wakes`
work-ready and `dashboard_sources` all read the worker count. What each
does with it:

- **pacing**: the number of new issue dispatches or packet launches
  selected in one pass is bounded by `limit - active_workers`, so queued
  work advances exactly as workers free up and never waits on unresolved
  issues. Ownership (one lease per issue), dependency readiness, graph
  authorization, file/writer claims, resource ceilings, pause/off and
  review custody remain the only refusals.
- **reporting**: `work_context.capacity.work_slices` is
  `{cap, active: workers, available}`; `workstreams` reports admitted
  nonterminal issues on their own axis and never as capacity.
- **graph**: `WorkGraph.occupied_execution_slots` becomes the issue ids
  that have at least one active worker, plus `active_worker_count`.

## 4. Fill to the cap (operator clarification)

After a dispatch, a worker completion or failure, a dependency release
or a recovery, the Builder selects and launches authorized, eligible
graph work repeatedly until `limit` workers are active or no further
safe work exists. It does not stop after one launch while capacity and
independent work remain, and does not wait for siblings or for Merger
review before refilling a freed slot. The lead prompt
(`prompts/claude-lead.md`) states this; the refill machinery is the
existing `children.refill`/`children.completed` continuation path,
`_replenish` in the child stop hook and `LeadTerminalWakes
.commit_work_ready` -- no second queue or scheduler. When slots stay
idle, `work_context.wait_reason` names the concrete graph or resource
blocker.

## 5. Applicable review-contract cases

- Normal success: six free slots and six eligible independent packets
  reserve six; a seventh reservation refuses `active child limit
  reached` with zero writes.
- Duplicate / replay: a duplicate SubagentStart is a no-op; a duplicate
  or delayed SubagentStop for a settled invocation writes one
  `stop_ignored` event and changes no row.
- Stale input: a stop naming an invocation bound to a completed
  execution never settles a newer execution (partial unique index +
  CAS).
- Interrupted external action: a start whose stop hook is lost converges
  through notification evidence or liveness reconciliation; a stop whose
  start was lost is recorded as a recovered completed execution.
- Competing mutation: two concurrent `reserve` calls for the last slot
  -- exactly one wins under `BEGIN IMMEDIATE`.
- Follow-on lifecycle: a genuine final completion releases one slot and
  `commit_work_ready` refills automatically; a live resumed execution
  refuses `acquire_restart_claim`/`require_no_active_children`.

## 6. Scope boundary (roadmap update, 2026-09-16)

INFRA-359 (roadmap node `roadmap:ao-359`, bound to `issue:INFRA-359`)
owns active-worker counting and filling graph-eligible capacity. INFRA-313
owns the reviewer-return path: a returned correction becoming queued,
ready graph work that ordinary Builder selection picks up, instead of
being marked running and handled only through a pushed correction
packet. INFRA-313 depends on this contract and consumes it. Nothing in
this delivery builds that return path: a correction notification is
advisory, and neither a notification nor unresolved ownership reserves a
worker slot (section 1). The interface INFRA-313 consumes is
`execution_occupancy.active_workers` / `worker_slots_saturated` and the
existing refill machinery named in section 4.

## 7. Correction d1dc74cc — exact invocation identity everywhere

The Merger returned eight packets against `aaa5f9f`. Their common root:
sections 1 and 2 paired records by cardinality and per-child evidence,
and the launch boundary did not gate resumes. This section replaces the
pairing rule of section 1 and the evidence rules of section 2. Every
worker is an invocation, identified by its PreToolUse `tool_use_id`;
nothing is ever paired by count, order, timestamp, child id or session
membership.

### 7.1 Durable identities

- **Agent launch**: the PreToolUse `Agent` gate reserves a
  `subagent_packets` row with `tool_use_id = T`. The SubagentStart that
  follows carries only `agent_id`; the agent's own metadata file
  (`agent-<agent_id>.meta.json` beside `agent_transcript_path`, field
  `toolUseId`, captured in `tests/fixtures/native_subagent_hooks/`)
  names the spawning invocation exactly. `child_started` reads it when
  present and creates execution 1 bound to `T`; when absent the row is
  created unbound and the launch result (`toolUseResult.agentId` with
  its `tool_result.tool_use_id`) binds execution 1 later. Until bound,
  the reservation and the execution count as two workers (conservative,
  never merged by guess).
- **Resume**: the PreToolUse `SendMessage` gate (new hook matcher
  `SendMessage`, CLI `resume-gate`) runs when `tool_input.to` names a
  child this session has executions for. In one `BEGIN IMMEDIATE`: the
  session's bound cell must be active; if the child has an open
  (`started`) execution the message goes to a running child and no
  reservation is written (one `lead_child.resume_unreserved` event);
  otherwise `active_workers(project).count >= limit` refuses with exit
  2 and zero writes, else it inserts the child's next execution in
  state `reserved` bound to the SendMessage `tool_use_id`. Replay is a
  structural no-op (`lead_children_invocation` and
  `lead_children_reserved` indexes). A `to` that is not a managed child
  of this session (`main`, a teammate, a cross-session name) is allowed
  without a write. The SubagentStart for that child moves the
  `reserved` row to `started` (exact: one reserved row per child).
- **Stop**: SubagentStop carries no invocation id. A child runs at most
  one execution at a time, so the open execution is the exact target:
  one open execution -> settle it. No open execution -> the stop is a
  replay: one `lead_child.stop_ignored` event, no row. The only other
  state is the restart-before-stop case below.
- **Notification** `(child, T, status)`: settles the execution bound to
  `T` if open; already completed -> no-op; `T` bound to no execution of
  that child -> `lead_child.notification_unbound`, no lifecycle write.
  A `T` claimed by two children in one session is ambiguity: journaled
  once, and NEITHER child's execution is completed by it.
- **Launch result** `(child, T)`: binds execution 1 of `child` when
  unbound; execution 1 bound to a different `T` is ambiguity, journaled,
  no write. Two distinct invocations for one child (`T1` launch, `T2`
  resume) are the expected history and never ambiguous.

### 7.2 Start rules (identity-based)

`child_started(session, child, *, spawn_tool_use_id)` where
`spawn_tool_use_id` is the metadata `toolUseId` or `None`:

1. a `reserved` execution exists for the child -> CAS it to `started`.
2. an open execution exists and `spawn_tool_use_id` equals its bound
   id, or both are unbound and no reservation exists -> identical replay,
   no-op, no row, no event beyond one `lead_child.start_replayed`.
3. an open execution exists and `spawn_tool_use_id` is a different,
   non-null id -> the runtime restarted a child whose stop was lost:
   close the open one (`completed`, `stop_observed = 0`,
   `lead_child.execution_superseded`) and open the next bound to the
   new id, one transaction, no refill effect.
4. no open or reserved execution -> open execution `max+1` bound to
   `spawn_tool_use_id` (may be NULL).

A stop arriving while an execution with `stop_observed = 0` exists and
one open execution is running is the only ambiguous stop; it is absorbed
by the superseded row (`stop_observed = 1`, `lead_child.stop_absorbed`)
and the open execution is settled by its own notification or the next
stop. This case exists only for rule 3.

### 7.3 Worker count (exact)

Per session bound to an ACTIVE `project_cells` row of the project:

    workers(session) = |{T : reserved packet with tool_use_id T}
                        ∪ {T : execution in (reserved, started) bound to T}|
                     + |executions in (reserved, started) with NULL T|

A reservation and an execution collapse to one worker only when they
carry the same `T`. Reservations on inactive cells are not counted, and
`SubagentPackets._reserve_in` refuses (typed, zero writes) when the
packet's exact `(cell_id, session_id)` is not an active cell, so a
reservation can never exist that the count ignores.

### 7.4 Gates and settlement

- `PacketAdmission` receives the project's resolved limit
  (`configured_slot_limit(settings, project_key)`) from the CLI factory
  and threads the same integer into its graph proof and into
  `reserve(limit=...)`.
- `adopt` at the cap succeeds only when a `started` execution in the
  same session is already bound to the adopted `tool_use_id` (zero
  delta); any other adoption at the cap refuses with zero writes.
- Packet settlement is coupled to execution completion: whenever an
  execution bound to `T` becomes `completed` (stop, notification,
  liveness reconciliation), the reserved packet with `tool_use_id = T`
  in that session is settled in the SAME transaction through
  `SubagentPackets.settle_by_invocation_in(connection, *, session_id,
  tool_use_id, outcome)`; replay is a no-op. `reconcile_stale_children`
  additionally settles any reserved packet whose `T` is bound to an
  already-completed execution (recovery after a crash between the two
  writes). No packet is ever settled by child or session guess.
- `Scheduler.select_dispatch` spends ONE budget,
  `limit - active_worker_count`, across packet, issue and bound-roadmap
  picks in priority order.
- `DashboardSources` is built with the loaded `Settings` at the real
  CLI entry point so it reports the configured limit.
- The `children.completed` summary partitions child ids: a child with
  any `started` (or `reserved`) execution is outstanding; only a child
  with none is completed.

## 8. Correction 138928fb — immutable history, exact resume identity, terminal packets

Four packets against `d7b07d7`. This section amends section 7.

### 8.1 Migration history is immutable (P1)

Migration 0113 is restored byte-for-byte to the reviewed content of
`aaa5f9f` (state `started|completed`, `stop_observed`, the
`sole_invocations` backfill, the `lead_children_live` and
`lead_children_invocation` indexes). A new forward migration 0114
rebuilds `lead_children` with `state IN ('reserved', 'started',
'completed')` and creates `lead_children_reserved` (unique
`(session_id, child_id)` where `state = 'reserved'`), copying every row
and every identity unchanged, inside one transaction. It applies both
to a database that recorded the former 0113 and to a fresh install
(which runs 0113 then 0114); replay writes nothing. Schema version is
114.

### 8.2 Resume gate identity (P2)

`decide_resume` distinguishes three session shapes on its own
transaction: an active managed cell (gate proceeds); NO managed history
at all for the session (no `project_cells` row and no `lead_children`
row names it) -> allowed, `unmanaged_session`, zero writes; a FORMERLY
managed session (a `project_cells` row in a non-active state, or any
`lead_children` row, names it while no active cell does) -> refused,
typed `stale_managed_session`, exit 2, zero writes.

Replay is exact: a `reserved` execution for the child whose
`tool_use_id` equals the incoming SendMessage id -> allowed `replay`,
zero writes. A `reserved` execution bound to a DIFFERENT id -> refused,
typed `reservation_held_by_other_invocation`, zero writes (a different
invocation is never replay). An execution already bound to the incoming
id in any state -> allowed `replay`.

### 8.3 Start rules driven by the reservation, not the spawn id (P2)

`agent-<id>.meta.json` is written once at the Agent spawn and carries
the ORIGINAL Agent invocation for every later SubagentStart of that
child, so the spawn id can only ever identify execution 1. Rules, one
transaction each, gates unchanged:

1. a `reserved` execution exists for the child: if an open execution
   also exists, its stop was lost (the runtime only restarts a stopped
   child): close it `completed`, `stop_observed = 0`,
   `lead_child.execution_superseded`; then CAS the reserved row to
   `started`. No refill effect.
2. no reservation and an open execution exists -> replay, no row, one
   `lead_child.start_replayed` event, whatever the spawn id says.
3. no reservation and no open execution: open execution `max+1`.
   `tool_use_id` is the spawn id ONLY when this is execution 1 (no prior
   executions); otherwise NULL (an ungated resume on a stale profile,
   counted conservatively). A spawn id already bound elsewhere in the
   session is ambiguity: journal once, open unbound.

The spawn id never closes an execution. Stale metadata during a
resumed start is therefore inert.

### 8.4 Terminal outcome for a boundary-refused packet (P3)

When `settle_by_invocation_in` refuses with a boundary violation, the
completion transaction calls `SubagentPackets.quarantine_by_invocation_in
(connection, *, session_id, tool_use_id, reason)`, which CASes that
exact reserved packet to `failed` with one
`subagent_packet.quarantined` event carrying the offending paths, so the
violation stays visible, the packet is no longer reserved, and the
ended worker frees exactly one slot. `reconcile_stale_children`'s
recovery sweep applies the same rule to a reserved packet bound to an
already-completed execution, so an interruption between the two writes
converges on the next sweep; replay is a no-op and never touches
another packet.

### 8.5 Zero-delta adoption through the production handler (P4)

`reservation_guard_in` accepts `adopting=(packet_id, tool_use_id)`.
`build_graph(..., adopting_packet=(packet_id, tool_use_id))` proves on
the same connection that a `started` execution in an ACTIVE session of
the project is bound to that id and, for that ONE packet node only,
evaluates capacity as `active_worker_count - 1`. Initial reservations
and every other node keep the full count. The CLI `adopt_packet`
handler passes the packet id and the command's `tool_use_id` into the
guard; `SubagentPackets.adopt`'s own transaction remains the final
compare-and-set (a stale, different or competing identity refuses there
with zero writes).

## 9. Correction 9ed4d43f — convergent migration, stale identity, typed refusals

Four packets against `94df376`. This section amends sections 7 and 8.

### 9.1 Migration application converges under a competing open (P1)

`Database._apply_migrations` snapshots `schema_migrations` before any
migration script takes its own `BEGIN IMMEDIATE`, so two synchronized
opens both see the same version as unapplied. The loser's script fails
at the version insert with a uniqueness error after having rerun the
rebuild inside its own transaction. The entry point now converges: when
a migration script raises `sqlite3.IntegrityError` naming
`schema_migrations.version`, the connection rolls back the script's
open transaction, re-reads `schema_migrations` for that EXACT version,
and treats the migration as applied only if that row now exists (a
proven same-version competing commit). Any other error, and a
uniqueness error whose version row is absent, re-raises unchanged. The
migrations themselves are untouched; 0114 stays non-destructive on
rollback because its rebuild copies rows and the original table is
dropped only inside the same transaction. The applied-version snapshot
is read through one method so a test can synchronize two opens at that
exact point.

### 9.2 Canonicalization preserves managed history (P2)

`cli._canonical_session` translates a payload session with no active
cell to the seat authenticated from cwd/surface ONLY when that session
has no durable managed history at all. A session named by any
`project_cells` row (any state) or any `lead_children` row is returned
unchanged, so `decide_resume` sees the formerly managed identity and
refuses it as `stale_managed_session` with zero writes, and no hook can
rewrite a stale managed payload onto a replacement seat. The history
predicate is one shared function (`lead_children.has_managed_history
(connection, session_id)`) used by both `_canonical_session` and
`decide_resume`'s never-managed / formerly-managed classification.

### 9.3 Typed boundary violation; transient refusals defer (P3)

`SubagentPackets` raises `PacketBoundaryViolation(PacketRefused)` for
an out-of-claim settlement (the case that journals
`subagent_packet.boundary_violation`) and plain `PacketRefused` for
every other refusal (unreadable worktree, measurement failure, stale
CAS). `_settle_packet_in` quarantines ONLY on `PacketBoundaryViolation`.
On any other `PacketRefused` the execution completion still commits,
the packet stays `reserved`, and one `lead_child.packet_settlement_deferred`
event records the exact invocation and reason; the existing recovery
sweep in `reconcile_stale_children` (a reserved packet bound to a
completed execution) retries `settle_by_invocation_in` on the next pass
with the same typed split, so a readable retry settles exactly once and
releases exactly one slot, and a proven violation quarantines exactly
once.

### 9.4 Live pairing is an adoption precondition (P4)

In `SubagentPackets._reserve_in` with `is_adopt`, a `started` execution
bound to the adopted `tool_use_id` in the packet's session on an ACTIVE
cell is a precondition proven on the same transaction as the
`planned -> reserved` CAS: absent (completed, missing, replaced, or on
another session) -> typed `PacketRefused("adopt refused: invocation ...
is not a started execution of this session")`, zero packet, event or
dispatch-window writes, regardless of available capacity; present ->
the adoption is occupancy-neutral and skips the capacity check. The
production graph guard keeps exempting only that packet when the same
proof holds; below the cap the guard allows and the transaction remains
the authority that refuses.
