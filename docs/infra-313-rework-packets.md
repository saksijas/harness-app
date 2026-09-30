# INFRA-313 rework packets (slice B)

Companion to `docs/infra-313-slot-refill.md` (slice A, the freed-slot
refill wake). This section covers the other half of the diagnosis
(`infra313-diagnosis.md`, sections 2 and 4): after a reviewer return the
issue is `in_development` (graph state `running`, never
`dispatch_eligible`) and the rework existed only as a `lead_corrections`
row plus a `HERMES_CORRECTION_READY` wake -- `select_dispatch` never saw
it, `work-context` forced `wait_reason=None` behind it. Now every
correction delivery plans one graph-visible **rework packet**.

## Operation: correction delivery plans the rework packet

- **Entry point.** `LeadCorrectionOutbox.deliver_in` -- the one insert
  every `corrections_required` verdict runs through
  (`ReviewService.record_verdict_in` / `_settle_rework_in_one_transaction`,
  `escalate_ci_failure_in`, the QA rejection path), on the verdict's own
  settlement connection; `deliver` for a legacy non-transactional lead.
  Nothing in `return_corrections_to_lead` changed: the return still moves
  the issue to `in_development` post-commit, and the graph then derives
  the packet under a running issue.
- **State change.** In the SAME transaction as the `lead_corrections`
  insert: one `subagent_packets` row `rework:<correction_id>` (`planned`,
  `cell_id`/`session_id` = the project's active development cell,
  `worktree` = the issue lane's live `worktree_leases.path`,
  `allowed_files` = the correction's path-like `required_tests` (else the
  declared test names, else one sentinel path), `resource_note` prefixed
  `correction_rework:` naming correction, source, reviewed sha, branch,
  PR and lane), its `kind='parent'` edge, the ledger's own
  `subagent_packet.planned` event, one `lead_correction.rework_planned`
  event (correction <-> packet <-> lane), and the plan outcome on the
  `lead_correction.queued` payload (`rework_packet`). The packet is
  planned through `SubagentPackets.create`'s public signature only,
  with the ledger's `Database` dependency satisfied by a SAVEPOINT scope
  over the delivery's open connection (`lead_outbox._ConnectionScope`).
- **Identity.** The packet id is a pure function of the correction id.
  Replay is decided by that id: an existing row (any state) is
  `replayed=True`, zero writes.
- **Retry and recovery.** A replayed delivery (dedup on the pending row,
  or the reconstruction path in `record_verdict_in`) finds the packet and
  writes nothing; if an earlier delivery was refused (no lane yet) the
  replay converges on the packet once the lane exists. A caller
  transaction that fails after `deliver_in` rolls the packet, its edge and
  its events back with the correction.
- **Refusal behavior.** Typed VALUES, never exceptions -- the correction
  is always delivered exactly as before: `rework_lane_missing` (no live
  lease), `rework_cell_missing` (no active development cell),
  `rework_worktree_unprovable` (lane path not a directory, the ledger's
  own identity refusal), `rework_packet_refused` (any other ledger
  refusal, detail verbatim). Zero packet writes (the SAVEPOINT rolls the
  ledger's partial writes back); the refusal is journaled on the queued
  event and re-derived read-only by `work-context`
  (`rework_packet_refusal_in`).

## Operation: correction resolution settles the rework packet

- **Entry points.** `retire_correction_in` (called by
  `codex_merger.register_wake` when the replacement candidate registers)
  and `resolve_correction_by_recovery_in` (the CI-repair recovery). Both
  now call `settle_rework_packet_in` in their own transaction, after the
  correction CAS.
- **State change.** A still-`planned` rework packet is retired through
  `SubagentPackets.retire` (`planned -> rejected`, one
  `subagent_packet.retired` event whose reason names the retiring
  candidate/recovery). A packet the lead already reserved (or returned)
  is left to its own settlement lifecycle; a terminal one is untouched.
  The outcome carries `rework_packet_state`.
- **Replay.** A replayed retirement/recovery reads the packet state and
  writes nothing.
- **Issue terminal without retirement.** `build_graph` already derives a
  planned packet under a terminal issue as `cancelled` (`obsolete: issue X
  is done`), so it can never be selected. Slice C makes that durable:
  `QueueService.complete` and the shared Done write path
  `_apply_transition` (every `transition`/`transition_if`/
  `transition_if_in` caller, including merge settlement) call
  `retire_rework_packets_for_issue_in` beside `close_for_issue_in`, in
  the SAME transaction as the Done write -- each still-`planned` rework
  packet under the issue is retired once through the ledger's CAS
  (`planned -> rejected`, one `subagent_packet.retired` event with
  reason `issue.completed`); a reserved/returned packet keeps its own
  lifecycle; the idempotent Done re-entry (`ACCEPTED_NOOP`, or
  `complete` on a Done issue) never reaches the branch, so a replay
  writes nothing.

## work-context

Each `pending_corrections` entry now carries `rework_packet` (ledger
state, `live`, and the SAME graph snapshot's `graph_state`,
`parked_reason`, `dispatch_eligible`, `selected`) or `null` with
`rework_refusal`. `wait_reason` is no longer forced to `null` by a pending
correction whose rework packet the graph PARKED: the packet's parked
reason is reported (`rework packet rework:<id> (correction <id>) is
parked: <reason>`). A packet-less, settled or eligible rework keeps
today's behaviour (the correction is the lead's own to act on).

## Selection: the rework packet is the parent's continuation (slice C)

The rework packet is planned on the issue lane. INFRA-371 (Fable
correction 00c02a8b, Critical) makes `_find_cross_executor_conflict`
refuse an ORDINARY child packet whose worktree is its own parent's live
lease -- two writers on one checkout while the parent executes -- and
that rule is unchanged for ordinary packets. A reviewer-return rework
packet is a different thing: by construction it is the parent issue's
OWN continuation, the lead's next execution on the issue lane after the
reviewer returned it. The issue is `in_development` (graph state
`running`, holding its lane claims) but nothing executes on the lane --
the review returned, and the issue's reservations/executions are
settled. Treating it as a cross-executor conflict made it unselectable
forever; slice B pinned that with
`test_the_lane_rework_packet_is_parked_by_the_parent_lane_rule_before_capacity`,
now replaced by `TestReworkContinuation`.

### The continuation predicate

`project_work_graph.continuation_lane_identity` (a pure function)
classifies a packet as its parent's continuation when ALL of:

1. its id starts with `rework:` (`REWORK_PACKET_ID_PREFIX`);
2. its stored `resource_note` starts with `correction_rework:`
   (`REWORK_PACKET_NOTE_PREFIX`; `tests/test_lead_outbox.py` pins both
   spellings equal to `lead_outbox`'s markers);
3. its STORED typed worktree identity equals -- by
   `worktree_identities_equal`, never path text -- one of the parent
   issue's live `worktree_leases` identities (a `wt:legacy:` lease is
   skipped: it can never be the proven lane);
4. the correction its id embeds (`rework:<correction_id>`) names a REAL
   `lead_corrections` row for the packet's own `project_key`/`issue_id`,
   in a state the rework packet can still continue -- `pending` or
   `acknowledged` (`execution_occupancy.ACTIVE_CORRECTION_STATES`, the
   same states `lead_outbox.retire_correction_in` requires to resolve
   one; a `resolved` or missing correction, or one filed under a
   DIFFERENT issue, is not live). `build_graph` proves this with ONE
   batched, indexed query over every `rework:`-shaped packet id in the
   project (`live_rework_correction_issue`), on its own read connection,
   never a query per candidate and never a new transaction; the
   predicate itself stays a pure function taking the precomputed
   `correction_is_live` flag -- defense-in-depth against a future
   caller (or a hand-seeded/corrupted row) that reuses the `rework:` /
   `correction_rework:` shape without a live correction behind it, since
   only `lead_outbox.plan_rework_packet_in` mints that shape today;

and, evaluated by `build_graph` right after (`_lane_occupant`):

5. no OTHER packet of the same issue occupies that lane: none in
   `reserved`/`returned` state (the same claim-holding set every
   conflict check consults) and none still bound to a live
   `lead_children` execution (`reserved`/`started`, joined by session
   and `tool_use_id` exactly as `execution_occupancy.active_workers`
   pairs them) whose stored identity is the lane.

Outcome, in the packet branch of `build_graph`, before the
packet-vs-packet rule:

| Predicate | Derivation |
| --- | --- |
| 1-4 hold, 5 fails | parked typed `lane busy with packet <id>` (`LANE_BUSY_PREFIX`): visible waiting work of the issue, never a `worktree conflict`; eligible again once the occupant settles. |
| 1-5 hold | the parent issue node (and any roadmap alias bound to it) is exempt from `_find_cross_executor_conflict` (`continuation_of`); `_find_packet_conflict` and every OTHER running node/lease are still checked; then the capacity branch: `child slots exhausted (n/limit)` at the cap, else `dispatch_eligible` and in `graph.eligible` / `select_dispatch(...).selected` (a packet before issues, under the shared worker headroom). |
| any of 1-4 fails | ORDINARY packet -- every existing rule unchanged, including INFRA-371's parent-lane refusal. |

Two continuations on one free lane are both eligible; `select_dispatch`'s
exclusive-claim bookkeeping selects exactly one, and once it is reserved
the other is parked `lane busy`.

### Reservation (`PacketAdmission.admit` / `SubagentPackets.reserve`)

There is exactly one reservation predicate: `reservation_guard_in`
builds this same graph on the reservation's own connection and refuses
with the node's `parked_reason` verbatim, so a continuation the graph
admits is reservable on the parent's lane (state `reserved`, bound to
the launch `tool_use_id`; the existing `LeadChildTracker.child_started`
path pairs the execution with it and the worker count stays one).
`reserve` adds no lease/holder lookup of its own -- its remaining checks
are session/cell, capacity (`active child limit reached (n)`, the CAS's
own typed park that fires before the guard), prerequisites and the
measurement. INFRA-371's write-boundary identity rule
(`SubagentPackets.create`) already planned the packet; its holder
authority (`graph_lifecycle._exclusive_holders_in`) is consulted by lease
registration and binding, not by `reserve`, and excludes the issue's own
lease (`except_issue`) where it is.

### Proof (production entry points, real `Database`)

* `tests/test_project_work_graph.py::TestReworkContinuation` -- free
  slot eligible+selected (`graph_snapshot`/`select_dispatch`), every
  slot occupied `child slots exhausted (1/1)`, second rework packet
  `lane busy with packet rework:corr-1` and free again after settlement,
  live child execution keeps the lane busy, ordinary child (and a
  `rework:` id without the note) still `worktree conflict with running
  node issue:<id>`, a rework packet off the issue lane is ordinary,
  a `rework:` id naming no real correction (or one filed under a
  DIFFERENT issue) is ordinary -- `worktree conflict with running node
  issue:<id>`, never a new refusal type -- byte-identical after reopen.
* `tests/test_packet_admission_graph.py::TestReworkContinuationAdmission`
  -- `admit` reserves the continuation and `child_started` pairs it;
  capacity and lane-busy refusals with zero writes; the INFRA-371
  ordinary-child refusal beside an admitted continuation
  (`TestSameIssueWorktreeIdentity` unchanged).
* `tests/test_queue.py::test_transition_to_done_settles_the_planned_rework_packet_once`,
  `::test_complete_settles_the_planned_rework_packet_and_leaves_a_reserved_one`.
* `tests/test_lead_outbox.py::test_the_rework_markers_are_the_graphs_continuation_markers`.
