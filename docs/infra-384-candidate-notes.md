# INFRA-384 candidate notes: CI failure groups

Base: `origin/main` at `e5e763cf`. INFRA-384 is delivered in slices. S1
is commit `9e422e13`; slices S2 and S3 are the next commit on the same
branch.

## Coordinator decisions (2026-09-24)

1. Post-merge CI only. Pre-merge PR-head CI is out of scope and is never
   a merge gate (optimistic CI, fix forward).
2. A single-group failure stays with the Merger's routine CI repair.
   Multi-group failures, and any group that survives one Merger repair,
   go to the Builder.
3. The deterministic group signature is authority + job + test module or
   error class. The Builder may merge or split groups, and each merge or
   split is journaled as an event.
4. A group gets at most 2 surviving repairs, then it escalates to the
   Coordinator. Every stop names a clearing CLI.

## Slices

| Slice | Scope | State |
| --- | --- | --- |
| S1 | Collect every failing check for the exact merge sha and group the failures by signature | done (`9e422e13`) |
| S2 | One correction carrying N group packets, one rework packet per group | this candidate |
| S3 | Routing and custody handoff: single group to the Merger, multi-group or a surviving group to the Builder (decision 2) | this candidate |
| S4 | Late-failure reconciliation, reassessment of a surviving group, the cap of 2 then Coordinator escalation (decision 4), journaled Builder merge/split (decision 3) | this candidate |
| S5 | End-to-end production-composed regression (two groups, capacity, restart/duplicate, superseded run), and parallel group starts through isolated scratch checkouts | this candidate |

## S1 outcome

- **Collect every failure.** `CiWindow._reconcile` no longer stops at the
  first failing authority for a merged item. It now reads every
  configured authority for the exact merge sha and collects each
  `(authority, CiCheck)` whose outcome is `failure`. The provider
  adapters are unchanged. GitHub rerun dedup still keeps the highest
  `run_id` per check identity (`github.py`), and INFRA-446 still
  reclassifies a cancelled-only CircleCI failure as success before it
  reaches the window, so a superseded run's failure never reaches the
  groups. The item loop still stops at the first failed item.
- **Group.** A new pure module, `src/hermes_orchestrator/ci_failure_groups.py`,
  splits each failing check's evidence lines into failing jobs. It
  parses CircleCI `job ...` lines under their `workflow ...` line, and
  GitHub `check ... run ...` lines. A cancelled job is context, not a
  cause. A failed workflow that names no failing job is itself the unit.
  Each unit gets a signature `(authority, job, test_module, error_class)`.
  The test module and error class are regex matches on the unit's own
  evidence line. When neither matches, the signature is authority + job.
  GitHub matrix legs (`test (ubuntu, 3.12)`) share the job `test`. Units
  are grouped by signature. Groups are ordered by configured authority
  order, then job, test module and error class. Each group carries a
  `group_key` (the first 12 hex digits of sha256 over the canonical
  signature JSON), its evidence lines, a reproduction command
  (`python -m pytest <module>` or `re-run <authority> <job> for merge
  <sha>`), and `required_tests`, which uses the existing rule, now
  shared through `required_tests_for`. A check whose failures all share
  one signature keeps its whole evidence and reason verbatim.
- **Store.** The ledger's `packet_json` keeps today's packet for the
  first failing authority as its top-level fields, byte for byte, so
  every existing reader works unchanged: `failure_packet`,
  `_stored_failure`, the INFRA-446 packet-evidence proof, the CI repair
  wake registration, lead_outbox and the Merger wake. There are two
  shapes:
  - One group: the packet adds `group_key` and `failure_signature`.
  - Two or more groups: the packet adds `failure_groups`, a list with
    one full packet object per group. Each object has the same fields as
    today's packet plus `group_key`, `failure_signature` and
    `reproduction`.

  `ci_window.failure_group_packets(packet_json)` and
  `CiWindow.failure_groups(project_key, merge_sha)` read both shapes
  back. A packet written before INFRA-384 reads back as `()`.
- **Not changed (S2/S3).** Routing, custody, the one repair wake per
  merge sha, lead_outbox packet planning, and the Merger CI-repair wake
  are all unchanged. A multi-group failure still goes to the Merger's
  routine repair with the first authority's packet, exactly as today,
  until S3 routes it.

## Review contract (docs/review-contract.md)

### 1. Changed operation: failure recording in `CiWindow._reconcile`

- **Entry point.** `CiWindow.reconcile_at_intake` and the event-bound
  reconciliation (the intake gate), and the periodic
  `CiSettlementTick.tick_project`, which calls `reconcile_at_intake`.
- **State change.** The only write is the existing compare-and-set
  `UPDATE ci_merge_ledger SET state='failed', reason, packet_json`,
  guarded by `state = 'unresolved'` (and, when event-bound, by the
  claim). It is one statement in one transaction, as before, and the
  `reason` column is unchanged: it is still the first failing
  authority's reason. The only new content is the extra keys in
  `packet_json`. A second authority is now read after the first one
  fails. If that read raises, the existing observation-error journaling
  (`ci_window.observation_failed`, deduplicated) records it, and the
  item still fails on the failure already collected.
- **Identity checks.** Unchanged: the exact merge sha, the configured
  authorities, and the provider's exact-revision and head-sha filtering.
  Grouping is pure over the fetched evidence.
- **Retry and recovery.** `packet_json` is written once. A replayed
  reconcile finds the stored failure and short-circuits with zero CI
  calls and zero writes, so the groups are byte-identical. A crash
  before the compare-and-set commits leaves the row `unresolved`, and
  the next boundary recomputes the groups from a fresh read. The groups
  are deterministic for the same evidence.
- **Refusal behavior.** No new refusals. A lost compare-and-set is
  handled exactly as before (`_require_ownership`).

### 2. Cases

| Case | Test (`tests/test_ci_failure_groups.py`) |
| --- | --- |
| Normal success: two independent failures in different authorities give two groups | `test_two_failing_authorities_produce_two_groups`, `test_tick_groups_independent_failures_and_skips_a_superseded_run` |
| Related failures coalesce | `test_related_failures_in_one_authority_coalesce`, plus the pure coalesce and matrix tests |
| Backward compatibility: one failure is today's packet plus two fields | `test_single_failure_is_todays_packet_plus_group_fields`, `test_tick_single_failure_registers_todays_packet` |
| Duplicate or replay | `test_replayed_reconcile_writes_nothing_and_rereads_nothing`, and the second tick in the tick test |
| Stale input: a superseded rerun's failure is not grouped | `test_tick_groups_independent_failures_and_skips_a_superseded_run`, which runs through the real GitHub adapter |
| Competing mutation | Unchanged compare-and-set. Existing `test_ci_window.py` stale-owner and two-connection tests still pass |
| Interrupted external action, follow-on transition | Skipped. S1 adds no external effect and no new transition |

## Existing-pattern search

I searched for an existing grouping or signature mechanism: `signature`,
`group_key`, `fingerprint`, and `failure_group` in `src/`. The hits are unrelated
configuration and revision fingerprints (`baseline.py`,
`completion_barrier.py`). The review contract's baseline "failure
signature" is prose only. The one
analogous shape is `circleci.packet_evidence_proves_no_job_failed`,
which also parses the stored evidence lines. The new parser reuses the
same line shapes rather than adding a new representation. The packet
shape extends `packet_json` in place, and there is no new table or
column.

## Caveats

- Evidence lines today carry job and check names and statuses only, with
  no log excerpts. In practice most signatures are authority + job. The
  test-module and error-class fields fill in when a line names them.
- A later authority that is still running when an earlier one fails is
  not waited for. Its later failure is a late arrival (S4).

## S2 and S3 outcome

- **S2: one correction, N group packets.** `CorrectionPacket` gains two
  optional fields, `group_key` and `reproduction`. `lead_outbox.
  packet_to_dict` writes them only when set, so every other stored
  packet and its `payload_sha256` are byte-identical to before. The
  strict stored-packet schema (`packet_schema_violation`) admits them
  and requires each to be a non-empty string. `escalate_ci_failure_in`
  reads `CiWindow.failure_group_correction_packets` and, for two or
  more groups, delivers ONE `ci_failure` correction with one packet per
  group. Each packet carries its group's evidence, `required_tests`,
  `group_key` and `reproduction`. `LeadCorrectionOutbox.
  plan_rework_packets_in` plans one rework packet per group,
  `rework:<correction_id>:<group_key>`, through the same planner as the
  single `rework:<correction_id>` packet: the same lane, cell, replay
  and refusal rules. Each group packet's scope and `verification` are
  its own group's `required_tests`, and its `red_test` is the group's
  reproduction. The embedded correction id is parsed up to the first
  `:` (`rework_correction_id`, and both parses in
  `project_work_graph`). `rework_packet_rows_in` lists every packet of
  one correction. `settle_rework_packet_in` retires them all, and
  `work_context` reports each of them (`rework_packets`).
- **S3: routing.** `CiSettlementTick.tick_project` adds one step
  between wake registration and delivery, `_route_to_builder`. It looks
  only at a wake the Merger never received (`pending`, no claim, no
  dispatch receipt) for a merge that is still `failed`. The wake goes to
  the Builder when its failure has two or more groups, or when one of
  its groups also failed on the merge this merge repaired
  (`CiWindow.surviving_group_keys`: the merge is the successor of a
  `reviewer_ci_repair` binding, and group keys hash the signature only,
  so they compare across merges). Every other wake is delivered to the
  Merger exactly as today.
- **S3: custody.** The Builder route is `ci-repair-escalate`'s own
  transaction, now also exposed as
  `ReviewService.escalate_ci_failure_to_builder`:
  `escalate_ci_failure_in` (review CAS `merged` to `qa_rejected`, issue
  to `in_development`, the journaled Linear intent, the `ci_failure`
  correction, and the lease writer returned to fable) plus the wake CAS
  to `escalated`, now with `undelivered_only=True`. After commit it runs
  the lead notification and `complete_ci_escalation`, as the CLI does.
  For a surviving group on a Merger repair merge, the existing
  origin-lane rebinding applies to every packet. `bind_failure_to_
  origin_lane_in` now keeps the stored `group_key`,
  `failure_signature` and `failure_groups` when it rewrites the packet.

## Review contract, S2 and S3

### 3. Changed operation: `LeadCorrectionOutbox.deliver_in` rework planning

- **Entry point.** Every correction delivery (`deliver_in`, and the
  replay of a pending row) and `plan_rework_packet_in`.
- **State change.** For a multi-group correction there is one
  `subagent_packets` row per group, created through `SubagentPackets.
  create` in the delivery transaction, and one `lead_correction.
  rework_planned` event each (payload adds `group_key`). The
  queued event adds `rework_packets`. Every other correction is
  unchanged.
- **Identity checks.** The same lane lease, development cell and
  on-disk worktree proof as the single packet. The packet id binds
  correction id and group key.
- **Retry and recovery.** An existing packet row is a typed zero-write
  replay, per group. A group that could not be planned is planned on
  the next delivery replay.
- **Refusal behavior.** The same typed refusals, per group. The
  correction is still delivered.

### 4. Changed operation: `CiSettlementTick._route_to_builder`

- **Entry point.** The periodic `CiSettlementTick.tick_project` (daemon
  loop, `merge_flow.py` composition).
- **State change.** One transaction on the review service's database:
  everything `ci-repair-escalate` writes, with the wake CAS
  `pending` (unclaimed, undispatched) to `escalated`.
- **Identity checks.** The ledger row is still `failed`
  (`escalate_ci_failure_in`); a `merged` review owns the origin; the
  issue can return to development; the wake has no claim and no
  dispatch receipt at the moment of the CAS (`undelivered_only`).
- **Retry and recovery.** The wake leaves `pending`, so a replayed tick
  never reconsiders it, and the review CAS allows one handoff. The
  post-commit Linear projection is replayed by
  `reconcile_returned_projections`, as for the CLI.
- **Refusal behavior.** Any refusal (no merged review, the ledger row
  no longer failed, a lost wake CAS) raises inside the transaction, so
  it rolls back with zero writes. The tick records
  `(merge_sha, code)` in `CiSettlementReport.builder_route_refusals`,
  and the wake stays with the Merger's ordinary delivery in the same
  pass. The clearing CLI for that stop is the existing
  `hermes-orchestrator ci-repair-escalate --project P --merge-sha S
  --reason R`, which accepts a `pending` or `delivered` wake.

### 5. Cases

| Case | Test (`tests/test_ci_failure_routing.py`) |
| --- | --- |
| One group goes to the Merger, unchanged | `test_a_single_group_failure_stays_with_the_merger_routine_repair` |
| Two groups: one Builder correction with two packets, custody moved | `test_two_groups_route_to_the_builder_as_one_correction_once` |
| Duplicate or replay: second tick and a direct re-escalation | same test (second half) |
| A group that survived one Merger repair goes to the Builder, bound to the origin lane | `test_a_group_that_survives_one_merger_repair_routes_to_the_builder` |
| A new group on a repair merge stays with the Merger | `test_a_new_single_group_on_the_repair_merge_stays_with_the_merger` |
| Competing mutation at the custody CAS: the Merger claims the wake first | `test_a_competing_merger_claim_at_the_custody_cas_rolls_the_route_back` |
| S2 planning, fetch/ack, replay, settle | `test_a_multi_group_correction_plans_one_rework_packet_per_group` |
| Backward compatibility of stored packets | `test_an_ungrouped_or_single_group_correction_keeps_one_rework_packet`, `test_the_stored_packet_schema_admits_only_non_empty_group_fields` |
| Interrupted external action | The only external effect is the journaled Linear projection, already recovered by the existing sweep |

## Existing-pattern search, S2 and S3

The Builder route reuses `escalate_ci_failure_in` and
`mark_ci_repair_escalated_in`, the transaction `ci-repair-escalate`
composes. The per-group packets reuse `packets_json`, the strict
fetch/ack digest, the `rework:<id>` convention and the single-packet
planner. No table, column or migration is added.

## Caveats, S2 and S3

- Group rework packets are planned on the issue lane, the only
  worktree proven at delivery time. The work graph parks a second
  packet on a busy lane, so groups run one at a time rather than in
  parallel isolated worktrees. The Builder can still split them with
  `scratch-worktree add` and its own packets.
- A Builder route refusal falls back to the Merger's routine repair
  for that failure, and is re-tried on each tick while the wake stays
  undelivered.
- Left to S4: the cap of 2 surviving repairs per group, then
  Coordinator escalation; late failures from an authority still running
  when another failed; reassessment of a surviving group; journaled
  Builder merge/split of groups. `surviving_group_keys` looks one repair
  back only.

## S4 outcome

- **Repair cap.** `CiWindow.surviving_repair_counts` walks the repair
  chain backwards from a failed merge. Each hop is a Merger repair
  (`reviewer_ci_repair`) or a Builder rework (`fable_rework`, found
  through the forward walk). A group's count is the number of
  consecutive predecessors whose failure has the same group, including
  groups a Builder regroup folded in (`member_keys`) or split from
  (`parent_key`). `surviving_group_keys` (S3) is now "count >= 1".
  When a group reaches `CI_GROUP_REPAIR_CAP = 2`, the settlement tick
  holds the wake. It is routed to neither the Merger nor the Builder,
  and it is filed once with the Coordinator.
- **Late failures.** A failure recorded while another required
  authority had no terminal result stores `pending_authorities` in
  `packet_json`. Each tick reads those authorities for failed merges
  and folds a late result into the stored failure. A new group is
  appended to `failure_groups`, and if the failure already became a
  Builder `ci_failure` correction, the group is planned under that
  correction as `rework:<correction_id>:<group_key>`. The Builder
  escalation now records `correction_id` in the failed row's packet
  (rebound packets already carried it).
- **Reassessment.** When a Builder escalation carries a group that
  survived a repair, the packet evidence, tests and reproduction come
  from the fresh merge under the same `group_key`. `required_correction`
  starts with "Reassess the root cause: failure group K failed again
  after N repair(s); the evidence is from merge S."
- **Builder merge/split.** `hermes-orchestrator ci-failure-regroup`.
- No migration. Everything is JSON keys in the existing
  `ci_merge_ledger.packet_json`, plus the existing `events`,
  `operator_decisions` and `subagent_packets` tables. The checkout's
  migration maximum is unchanged by this slice.

## Review contract, S4

### 6. Changed operation: the repair-cap hold in `CiSettlementTick._route_to_builder`

- **Entry point.** `CiSettlementTick.tick_project`, with
  `coordinator=CiGroupCapCoordinator(...)` wired in `merge_flow.py`.
- **State change.** The first capped tick writes one `operator_decisions`
  row through the existing `request_coordinator_action`: category
  `coordinator_action`, role `merger`, blocker
  `ci_failure_group_repair_cap`, `paused_scope`
  `ci_failure_group_cap:<merge_sha>`, the project's active development
  cell as context. That call also writes its inbox wake and event. The
  repair wake is not touched.
- **Identity checks.** The hold is keyed on (project, issue, merger
  role, `paused_scope`). The issue is the latest review of the merge
  or of its originating merge.
- **Retry and recovery.** Later ticks read the same decision:
  `pending` or `rejected` keeps the hold, and no second decision is
  filed. `approved` releases this one failure to the S3 route, and
  the wake reason names the decision. A later merge whose group fails
  again gets its own decision.
- **Refusal behavior.** No development cell gives `refused:no_development_cell`,
  an unknown issue gives `refused:no_issue`, and a filing error gives
  `refused:<Exception>`. Each of these files no decision and keeps the
  failure held; it is never routed past the cap. The report lists
  every hold in `coordinator_holds`. Since critique finding 7, each
  refusal also journals one `ci_failure_groups.hold_refused` event
  naming its clearing step (contract 13).
- **Clearing CLI.** `hermes-orchestrator hermes-command --json
  '{"intent":"apply_operator_decision","decision_id":"<id>","status":"approved"|"rejected","answer":"...","source_message":"..."}'`.
  Approving sends the failure to the Builder on the next tick. After
  rejecting, the Coordinator's manual handoff is the existing
  `ci-repair-escalate --project P --merge-sha S --reason R`.

### 7. Changed operation: late-failure reconciliation (`ReviewService.reconcile_late_ci_failures`)

- **Entry point.** `CiSettlementTick.tick_project`, before failed items
  are read. The step is fail-soft.
- **State change.** In one transaction per merge:
  - a compare-and-set of `packet_json` that appends new groups and
    drops settled authorities from `pending_authorities`;
  - one `ci_failure_groups.late_failure_reconciled` event;
  - through `LeadCorrectionOutbox.plan_group_packets_in`, one planned
    packet per new group under the existing correction.

  The correction row, its `packets_json` and its ack digest are not
  changed.
- **Identity checks.** The row is still `failed`, and its `packet_json`
  is byte-equal to the one the providers were read against. A group
  key the failure already has (or already answers to) is never added
  twice. The packet id is `rework:<correction_id>:<group_key>`.
- **Retry and recovery.** Provider reads happen outside the transaction.
  A read error leaves the authority pending for the next tick. After a
  success, the authority is no longer pending, so a replay reads
  nothing and writes nothing.
- **Refusal behavior.** If no terminal result arrived, the row left
  `failed`, or the packet changed since the read, the call returns
  `None` with zero writes, and the next tick reads again.

### 8. Changed operation: reassessment (`CiWindow.reassessed_packets`, used by `escalate_ci_failure_in`)

- **Entry point.** Every Builder escalation: the S3 tick route and
  `ci-repair-escalate`.
- **State change.** Only the `required_correction` text of a packet
  whose group survived a repair changes, inside the existing escalation
  transaction.
- **Identity checks, retry, refusal.** These are the escalation's own.
  The count is derived from the ledger, so a replay derives the same
  text.

### 9. Changed operation: `hermes-orchestrator ci-failure-regroup`

- **Entry point.** `hermes-orchestrator ci-failure-regroup --project P
  --merge-sha S --correction-id C --expected-groups K1,K2 (--merge K1
  --merge K2 | --split K --part 0,1 --part 2) --reason R [--json]`.
  It calls `ReviewService.regroup_ci_failure`, which calls
  `CiWindow.regroup_failure_in`.
- **State change.** One transaction:
  - a compare-and-set of `failure_groups` in `packet_json`;
  - one `ci_failure_groups.regrouped` event (correlation id C; payload
    operation, request digest, before/after/created keys, reason);
  - one planned `rework:C:<new key>` packet per created group.

  A merged group's key is derived from its sorted member keys, and it
  keeps `member_keys`. A split part's key is derived from
  (parent key, tests), and it keeps `parent_key`. The same request
  always derives the same keys.
- **Identity checks, all before any write:**
  - the ledger row is `failed` (`ledger_not_failed`);
  - its stored `correction_id` equals C (`correction_mismatch`);
  - the current group keys equal `--expected-groups` (`stale_groups`);
  - the operation is well formed (`invalid_regroup`): exactly one of
    merge or split; a merge names two or more current keys; the split
    parts partition every required-test index; the result has no
    duplicate key.
- **Retry and recovery.** If a `regrouped` event with the same request
  digest exists and its `after_keys` are still current, the command
  returns `replayed: true` with zero writes.
- **Refusal behavior.** It exits 1 and prints `{"error","code"}` with
  zero writes. A lost compare-and-set (`competing_mutation`) rolls back
  the whole transaction.

### 10. Cases

| Case | Test (`tests/test_ci_failure_reconcile.py`) |
| --- | --- |
| Cap reached: filed once, wake held (neither Merger nor Builder), replay files nothing, cleared by `hermes-command apply_operator_decision`, then routed to the Builder with the reassessment note | `test_a_group_that_survives_two_repairs_is_held_for_the_coordinator` |
| Cap refusal: no development cell, so the failure is held and nothing is filed | `test_a_capped_failure_without_a_development_cell_stays_held` |
| Late failure joins the existing correction as one more group packet, with no second correction; the replay tick is zero-write | `test_a_late_authority_failure_joins_the_existing_correction_once` |
| Late read against a changed packet (competing mutation): zero writes, the next tick reconciles | `test_a_late_read_against_a_changed_failure_writes_nothing` |
| Merge then split through the CLI, journaled, packets planned, exact replay is zero-write | `test_the_builder_merges_then_splits_groups_journaled_and_idempotent` |
| Stale groups, foreign correction, unknown merge, invalid split: refused through the CLI with zero writes | `test_a_stale_or_foreign_regroup_is_refused_with_zero_writes` |
| Competing mutation at the regroup compare-and-set rolls back | `test_a_regroup_that_loses_the_packet_cas_rolls_back` |

Cases skipped:
- The S4 cap test withholds the S3 Builder route for one tick, so the
  Merger repairs twice, as it would when the route refuses. The real
  Builder-rework path to the cap is covered by the critique test
  `test_a_fable_rework_that_fails_again_reaches_the_cap` (section 16).
- There is no test for an interrupted external action. S4 adds no
  external effect; its provider reads are read-only and are retried.

## Existing-pattern search, S4

- **Coordinator escalation.** I searched `coordinator_actions.py`
  (`request_coordinator_action`, `CoordinatorActionRequest`),
  `operator_decisions.py` and `DecisionInbox.resolve`, and reused
  them. Resolving a Merger decision already journals
  `coordinator_action.resolved` and continues the Merger.
- **Clearing CLI.** The existing `hermes-command`
  `apply_operator_decision`; for manual handoff, `ci-repair-escalate`.
- **Journal.** The existing `events` table (`EventInput`). No new
  table.
- **Packets.** The existing `rework:<id>:<group_key>` planner
  (`_plan_one_rework_packet_in`).

## Caveats, S4

- Superseded by critique findings 2 and 3 (sections 11-16): a late
  group on a Merger-delivered wake now files a Coordinator notice and
  is not counted as surviving that repair, and a regroup retires the
  replaced keys' planned packets. New groups still become extra
  packets; the correction's `packets_json` and digest are unchanged.
- Approving a cap hold releases that one failure to S3 routing. If the
  Builder route then refuses, the S3 fallback (the Merger's routine
  repair) applies, and the next failure of the same group is held
  again.
- With no Coordinator port wired, a direct `CiSettlementTick`
  construction keeps the S3 behavior.

## Pre-submission critique corrections

Commits on top of S4, never rebased. Finding 6 was not implemented, by
Coordinator decision.

- **F1.** A wake the Merger already received (it has a `thread_id`,
  even after `reopen_ci_repair_for_live_binding` put it back to
  `pending`) is never taken by the Builder route.
- **F2.** A group a late authority adds is stored with `"late": true`.
  It does not count as surviving a Merger repair of that merge, because
  the Merger never saw it. When the wake was already delivered to the
  Merger, the tick files one Coordinator notice and custody stays with
  the Merger.
- **F3.** A regroup retires the replaced keys' planned rework packets
  in its own transaction. If one is reserved or returned, the regroup
  is refused with `packet_in_flight` and zero writes.
- **F4.** A cap test through a real Builder rework, with the
  Coordinator port wired by the same factory `build_merge_flow` uses.
- **F5.** Packets added to an existing correction (a late group or a
  regroup) wake the lead through `LeadCorrectionOutbox.notify`.
  `rework_packet_state_in` is the aggregate across all the
  correction's packets.
- **F7.** A refused cap hold journals one deduplicated
  `ci_failure_groups.hold_refused` event naming the clearing step.
- **Cleanup.** `CiGroupCapCoordinator` and
  `request_merger_coordinator_action` share `active_development_cell`,
  and the decision reads share `_coordinator_action_row`.
  `build_merge_flow` wires the port through
  `ci_group_cap_coordinator(database, events)`.

## Review contract, critique corrections

### 11. Changed operation: the Builder route filter (`CiSettlementTick._route_to_builder`, `mark_ci_repair_escalated_in(undelivered_only=True)`)

- **Entry point.** `CiSettlementTick.tick_project`.
- **State change.** None of its own: the filter decides whether the
  existing escalation transaction runs at all.
- **Identity checks.** A wake with a `thread_id` is Merger custody and
  is skipped by the tick. The escalation CAS also requires
  `thread_id IS NULL`, so a race cannot move it either.
- **Retry and recovery.** A reopened wake is redelivered to the Merger
  by the existing delivery path, on its current channel.
- **Refusal behavior.** The wake stays with the Merger. The manual
  handoff is `ci-repair-escalate`, which is unchanged.

### 12. Changed operation: late-group marking and the late-group notice (`CiWindow.merge_late_failures_in`, `CiWindow.surviving_repair_counts`, `CiSettlementTick._late_group_notices`)

- **Entry point.** `CiSettlementTick.tick_project`, right after the S4
  late reconcile, which now returns its `LateFailureMerge` outcomes.
- **State change.**
  - Each added group entry carries `"late": true` inside the same
    `packet_json` compare-and-set as before. A merged group is late
    only when all its members are late.
  - For an outcome that added groups, has no Builder correction, and
    whose wake has a `thread_id` and is `pending` or `delivered`, the
    tick files one `coordinator_action` decision:
    - blocker `ci_failure_late_group`;
    - role `merger`;
    - `paused_scope` `ci_failure_late_group:<merge_sha>`;
    - its inbox wake and event, all through `request_coordinator_action`.

    The repair wake is not touched.
- **Identity checks.** `surviving_repair_counts` ignores a late group
  only across a `reviewer_ci_repair` hop. A `fable_rework` hop still
  counts it, because the Builder's correction received the late packet.
  The notice is keyed on project, issue, merger role and
  `paused_scope`, and `request_coordinator_action` dedups a pending
  one.
- **Retry and recovery.** A replay tick reconciles nothing, so it files
  nothing. The notice is fail-soft; an error is reported as
  `refused:<Exception>` in `late_group_notices` and never blocks the
  tick.
- **Refusal behavior.**
  - No development cell gives `refused:no_development_cell`.
  - An unknown issue gives `refused:no_issue`.

  In both cases nothing is filed. The late group is still recorded,
  and the Merger keeps custody.
- **Clearing CLI.** `hermes-command apply_operator_decision` resolves
  the notice. To hand the failure to the Builder, use `ci-repair-escalate`.

### 13. Changed operation: the refused cap hold journal (`CiGroupCapCoordinator.journal_refusal`)

- **Entry point.** `CiSettlementTick._coordinator_hold`, for every
  refused hold (`no_issue`, `no_development_cell`, an exception).
- **State change.** In one transaction, at most one
  `ci_failure_groups.hold_refused` event (aggregate `ci_repair`,
  merge sha) with the project, merge, code and clearing text.
- **Identity checks.** If the newest such event for the merge has the
  same code, nothing is written. A different code journals again.
- **Retry and recovery.** Replays keep one event per stop. The hold
  itself is re-evaluated every tick, so clearing the cause releases it.
- **Refusal behavior.** The journal is fail-soft. The failure stays held.
- **Clearing, per code.**
  - `no_development_cell`: seat a development cell; the next tick files
    the hold, which is then cleared with `apply_operator_decision`.
  - `no_issue`: repair the failure by hand and record it with
    `hermes-orchestrator ci-repair-merged --project P --merge-sha S
    --corrective-merge-sha X --corrective-head H --pr N --branch B`.
  - An exception: retry, or the same `ci-repair-merged`.

### 14. Changed operation: regroup packet retirement (`ReviewService.regroup_ci_failure`, `LeadCorrectionOutbox.retire_group_packets_in`)

- **Entry point.** `hermes-orchestrator ci-failure-regroup`, unchanged.
- **State change.** In the regroup's single transaction, after the
  `failure_groups` CAS, each replaced key's `planned` packet moves to
  `rejected` through `SubagentPackets.retire`, which writes its own
  `subagent_packet.retired` event. Then the created keys' packets are
  planned as before. After commit, if any packet was newly planned,
  the lead is notified (contract 15).
- **Identity checks.** A replaced key's packet is
  `rework:C:<key>`, or the single `rework:C` whose packet names that
  key. Terminal packets are left as they are.
- **Retry and recovery.** An exact replay returns `replayed: true`
  before this step, so nothing is retired twice.
- **Refusal behavior.** If a replaced packet is `reserved` or
  `returned`, `ReworkPacketInFlight` becomes
  `FailureRegroupRefused(code="packet_in_flight")` inside the
  transaction. It exits 1, prints `{"error","code"}` naming the
  packet ids, and makes zero writes. It is cleared once the lead
  settles that packet (it is accepted, rejected or failed).

### 15. Changed operation: lead notification and aggregate packet state (`ReviewService._notify_added_packets`, `rework_packet_state_in`)

- **Entry point.** After commit of `reconcile_late_ci_failures`
  (per outcome with a correction) and of `regroup_ci_failure`.
- **State change.** None durable. `LeadCorrectionOutbox.notify` runs
  the existing listeners (the lead wake path).
- **Identity checks.** It notifies only when a packet was newly
  planned, not on a replay.
- **Retry and recovery.** The notify is fail-soft; the packets are
  durable, so the lead's own polling still finds them.
- **Refusal behavior.** None.
- **Aggregate state.** `reserved` > `returned` > `planned` > `failed` >
  `accepted` > `rejected`. So `rejected` means every packet settled,
  never only the first.

### 16. Cases

| Case | Test |
| --- | --- |
| F1: a reopened Merger wake is redelivered to the Merger and never routed to the Builder | `tests/test_ci_failure_routing.py::test_a_reopened_merger_wake_is_never_routed_to_the_builder` |
| F2: a late group on a delivered Merger wake files one notice, keeps custody, and failing again on the Merger's repair counts 0 and stays with the Merger | `test_a_late_group_on_a_delivered_merger_wake_is_noticed_not_counted` |
| F3: after merge then split, only the live keys' packets are planned (retired events 2, then 3) | `test_the_builder_merges_then_splits_groups_journaled_and_idempotent` |
| F3 and F5: a regroup over a reserved packet is refused `packet_in_flight` with zero writes; the aggregate state is `reserved` though the first packet is `planned` | `test_a_regroup_over_an_in_flight_packet_is_refused_with_zero_writes` |
| F4: Merger repair, then Builder route, rework-bound merge, fails again, cap filed | `test_a_fable_rework_that_fails_again_reaches_the_cap` |
| F5: a late packet on a Builder correction notifies the lead once; the replay does not | `test_a_late_group_packet_notifies_the_lead` |
| F7: no cell, so one refusal event names the clearing step, the replay keeps one, and after seating a cell the hold is filed | `test_a_capped_failure_without_a_development_cell_stays_held` |
| F7: no issue, so one refusal names `ci-repair-merged`; running it clears the hold | `test_a_capped_failure_with_no_issue_is_journaled_and_cleared_by_hand` |
| Wiring: `build_merge_flow` wires `CiGroupCapCoordinator` | `test_build_merge_flow_wires_the_repair_cap_coordinator` |

Unless another file is named, the tests are in
`tests/test_ci_failure_reconcile.py`. Mutation check: removing the
late filter fails the F2 test (`{lint: 1}`), and removing the in-flight
check fails the F3 refusal test. The F1 test fails without its fix.

## Caveats, critique corrections

- The F4 test binds the rework with `CiWindow.close_failure_for_rework`
  directly, which is the call merger_turns makes at REWORK_READY
  admission. The candidate is then merged through the harness's
  FABLE_READY submit. The lineage follows the bound event id, so the
  count is real. The full REWORK_READY admission path is not driven.
- The F4 test uses the Coordinator port from the same factory
  `build_merge_flow` uses, plus a separate assertion that
  `build_merge_flow` wires it. It does not run a whole
  `build_merge_flow` tick.
- A group is marked late whether or not the wake was delivered. The
  count exemption applies only across a Merger repair hop.
- The late-group notice is informational. Resolving it does not move
  custody; the Coordinator's handoff to the Builder is
  `ci-repair-escalate`.
- Proportionality (always storing `failure_groups`) was not done. A
  single-group packet keeps its top-level fields because the S1-S3
  readers, the late-merge and regroup CAS on `packet_json`, and the
  ledger rows already written all use that shape. Changing it needs a
  reader for both shapes plus a data migration, so it is not low-risk.

## S5 outcome

S5 adds the end-to-end regression `tests/test_ci_failure_groups_end_to_end.py`
and fixes the defect it found: two group packets of one correction could
not start in parallel.

The regression drives these production entry points in order:

1. `CiSettlementTick.tick_project`, which collects, groups and routes
   the failure, then materializes each group's checkout and plans its
   packet.
2. `LeadCorrectionOutbox`, which delivers the correction and plans the
   group packets.
3. The lead's intake (`fetch` and `acknowledge`).
4. `work_context`, which is the service behind
   `work-context --session`.
5. `PacketAdmission.admit`, which is the graph reservation guard.
6. `LeadChildTracker.child_started` and `child_completed`, wired to
   `SubagentPackets`, and then `SubagentPackets.accept`.
7. `MergerTurnService._close_bound_failure`, the REWORK_READY
   admission step.
8. The FABLE_READY review and merge.
9. `tick_project` again, on the rework merge.

Only GitHub, CI, Linear and the checkout materializer are faked. The
materializer fake creates the directory under `tmp_path`. The real one,
`scratch_worktrees.ensure_scratch_worktree`, is tested against real git
in `tests/integration/test_worktree_cleanup.py`. The database is a real
migrated `Database`.

**The defect.** Both group packets were planned with the issue lane as
their worktree. The work graph allows one packet per lane at a time, so
`PacketAdmission.admit` refused the second with `lane busy with packet
rework:<correction_id>:<first key>`.

**The fix (Coordinator option 1).** Each group packet
`rework:<correction_id>:<group_key>` now runs in its own checkout under
the project's scratch root, `ProjectConfig.scratch_worktree_root`:

- Path: `<scratch root>/<issue>-rework-<correction id[:8]>-<group key>`.
- Branch: `<correction branch>-rework-<correction id[:8]>-<group key>`,
  started from the issue lane's branch.
- INFRA-585 superseded this naming: the tick now creates ONE checkout
  per correction, `<issue>-rework-<correction id[:8]>` on branch
  `<correction branch>-rework-<correction id[:8]>`, shared by every
  group packet of it (they serialize there). A pre-INFRA-585 per-group
  checkout is still judged by its own packet when the sweep reclaims it.
- The packet brief (`resource_note`) names the checkout and its branch.
  It says the child commits the group fix there, and the lead
  cherry-picks that commit onto the issue branch in the lane.

A packet whose worktree differs from the lane is an ordinary packet,
not a lane continuation, so the graph admits the siblings together.
The packet keeps its group identity, so the cap and regroup logic are
unchanged. A single-packet correction `rework:<correction_id>` stays
exactly as before: one continuation packet on the lane.

The checkout is created by the settlement tick, outside any
transaction, with the implementation that `scratch-worktree add` uses.
That implementation moved out of `cli.py` into
`src/hermes_orchestrator/scratch_worktrees.py`, and the CLI now calls
it too. The planner itself stays pure. It refuses with
`rework_group_checkout_missing` and writes nothing when the checkout
directory does not exist.

INFRA-585 correction 9c01fce3 packet 4 supersedes this: the tick no
longer creates the checkout and the planner no longer refuses a missing
one. The checkout is created at the first reservation of a group packet.
See "Lazy group checkout (packet 4)" at the end of this file. Section 17
below describes the S5 design as it was.

## Review contract, S5

### 17. Changed operation: group checkout materialization and planning (`CiSettlementTick._plan_group_checkouts`, `LeadCorrectionOutbox._plan_one_rework_packet_in`)

- **Entry point.** `CiSettlementTick.tick_project` calls
  `_plan_group_checkouts` after `_route_to_builder` and before repair
  delivery. The step runs only when `materialize_group_checkout` is
  wired, which `build_merge_flow` does with
  `scratch_worktrees.GroupCheckoutMaterializer` (nomination source
  `ci_failure_group`). The outbox is wired with `scratch_root`, the
  project's `scratch_worktree_root`. `test_merge_flow.py::
  test_built_flow_wires_ci_group_checkouts_to_the_project_scratch_root`
  pins both.
  1. `ReviewService.owed_ci_group_checkouts(project)` is read-only. It
     finds each `failed` ledger row bound to a still-unresolved
     correction (`packet_json.correction_id`). For that row, a current
     group (`CiWindow.failure_groups`) is owed when it has no
     `rework:<id>:<key>` packet in any state. A correction whose
     ordinary rework preconditions fail (`rework_packet_refusal_in`: no
     live lane lease, no development cell, lane not a directory) is
     skipped; `work_context` already reports that refusal.
  2. For a single-packet correction, only groups that joined later are
     owed: groups marked `late`, and regroup products with
     `parent_key` or `member_keys`. These are the groups
     `_plan_added_groups_in` already plans. The lane packet covers the
     original group.
  3. `ReviewService.plan_ci_group_packets` plans the ready groups in
     one transaction through the existing `plan_group_packets_in`, then
     notifies the lead after commit (`_notify_added_packets`).
- **Base.** The checkout starts from the lane lease's branch, named by
  `LeadCorrectionOutbox.group_checkout`. A lane that names no branch
  raises `GroupCheckoutRefused("rework_group_base_missing")`: the group
  is refused typed, no checkout is made, and nothing ever falls back to
  `origin/<integration>`. The tick never fetches (`start_point` is
  always given, and `GroupCheckoutMaterializer.prepare` refuses without
  one).
- **Side effect ordered before the transaction.** For each owed group
  the materializer runs first and outside any transaction, in two
  halves. `prepare` is git only and runs in a worker thread
  (`await asyncio.to_thread`), so the daemon loop never blocks on git.
  It runs `git worktree add`, or reuses the checkout. `record` runs on
  the loop thread (the database connection is bound to it) and writes
  one `worktree.cleanup_candidate` nomination (source
  `ci_failure_group`, with `correction_id`, `group_key`, `packet_id`)
  in its own short transaction. Only after it returns does the planning transaction
  open. The step runs after the route because the correction id, and
  so the checkout's path and branch, is minted inside the route's
  transaction. Delivery (`deliver_in`), late-failure reconciliation
  and regroup still call the planner inside their own transactions.
  There the planner refuses the group packet typed, with zero packet
  writes, and the tick's step plans it on the same pass.
- **Identity.** The packet id is `rework:<correction_id>:<group_key>`,
  unchanged. The checkout's path and branch are pure functions of
  `(issue, correction id, group key)` (`LeadCorrectionOutbox.
  group_checkout`), so every tick names the same checkout. The packet's
  `worktree` is the checkout path. `worktree_identity` is computed from
  that real directory when the row is written, so a packet row can
  only exist once its checkout exists. The `rework_packet.planned`
  event records `worktree`, `lane` and `checkout_branch`.
- **Replay.** `prepare_scratch_checkout` reuses an existing path only
  when it is its own worktree root (`git rev-parse --show-toplevel`
  equals the path), on the expected branch, with a clean status;
  `record` does not nominate it again for the same source. A packet that already exists is not owed, so a replayed
  tick touches no checkout and writes nothing.
- **Crash recovery.** A crash after `git worktree add` but before the
  nomination leaves a real checkout. The next tick reuses it and writes
  the missing nomination, so the cleanup sweep knows it. A crash after
  the nomination but before planning leaves a nominated checkout. The
  group is still owed, so the next tick reuses the checkout and plans
  the packet. An interrupted `git worktree add` that left an EMPTY
  directory is recovered: `git worktree prune`, the empty directory is
  removed, and the create runs again (reusing the branch if the add
  had created it). Any other existing path that is not a reusable
  checkout (a stray non-empty directory, a checkout on another branch,
  a dirty one) is answered with one `ci_failure_group.conflict`
  nomination, then `ScratchWorktreeConflict`. The conflict nomination
  carries no reclaim evidence, so the settled-group rule below never
  removes such a path; the ordinary sweep rules still apply.
- **Reclaim.** The untracked sweep (`cli._reclaim_untracked_worktrees`)
  reclaims a clean checkout nominated with source `ci_failure_group`
  once its packet is terminal (`accepted`, `rejected`, `failed`) or its
  correction is resolved (`scratch_worktrees.group_checkout_settled`),
  journaling `retained_kind = "ci_failure_group:<reason>"`. It checks
  before the `no_new_work` and integration-containment rules, because
  neither ever holds for a group checkout: the lead cherry-picks the
  fix and the issue squash-merges, so the checkout's HEAD is never in
  `origin/<integration>`. Removal is the sweep's existing
  `git worktree remove` (no `--force`) plus `git worktree prune`; the
  group branch is kept. While the packet is live, the existing
  obligation check (`report_remaining`, nonterminal packet) defers it.
- **Refusal.** When the materializer raises (a git failure, or
  `ScratchWorktreeConflict`), that group is reported as
  `(correction_id, group_key, "group_checkout_failed")` on
  `CiSettlementReport.group_checkout_refusals`. A missing base is
  reported as `rework_group_base_missing`, a planner refusal with its
  own `REWORK_*` code. Nothing is planned for the group and no packet
  is written. The next tick retries. The other groups of the same
  correction are still planned.
- **Visibility.** Every refusal is journaled once per
  `(correction, group, code)` as `lead_correction.rework_group_refused`
  (`correlation_id = "<group>:<code>"`), so a persistent refusal is
  visible without an event per tick. `work_context` reports, for each
  pending correction, `rework_group_refusals`: every owed group
  (the correction's group packets, plus any group named by a refusal
  event) with no packet, with its latest journaled code or
  `rework_group_checkout_missing`. When the correction has no packet at
  all, `rework_refusal` is that code.

### 18. Cases

| Case | Test |
| --- | --- |
| Two root-cause groups: collected, grouped, and routed to the Builder with no Merger dispatch; one checkout per group, off the lane, started from the lane branch | `test_two_ci_failure_groups_rework_through_graph_admission_to_green` (via `_two_group_failure`) |
| One rework packet per group, confirmed at intake by count and digest | same |
| Both packets are graph-visible and dispatch-eligible in `work_context` | same |
| Each packet starts through `PacketAdmission` and settles through the child tracker; rework is bound at REWORK_READY, merges, and CI goes green with no Coordinator decision | same |
| Both packets are admitted and both children run at the same time (two active workers) | `test_both_group_packets_start_in_parallel` (the strict xfail is removed) |
| A replayed tick plans nothing, touches no checkout and writes no event; the brief names the checkout and the cherry-pick | `test_a_replayed_tick_reuses_each_group_checkout_with_zero_writes` |
| The git half runs in a worker thread and the nomination on the loop thread | `_two_group_failure` (thread names recorded by the fake) |
| A materialization failure refuses typed with zero packet writes; delivery's own planning refused `rework_group_checkout_missing`; each refusal is journaled once, not again on the next failing tick; `work_context` reports `group_checkout_failed` per group; the next tick plans both and the report clears | `test_a_group_checkout_failure_plans_nothing_and_the_next_tick_retries` |
| A lane that names no branch refuses `rework_group_base_missing`: no checkout, no packet | `test_a_lane_without_a_branch_refuses_the_group_base_typed` |
| A correction with no live lane is skipped by the group step: no checkout, no refusal | `test_a_correction_without_a_lane_is_skipped_by_the_group_step` |
| A single-group correction is one continuation packet on the lane, with no checkout | `test_a_single_group_correction_stays_on_the_lane_with_checkouts_wired` |
| A late group gets its own checkout and packet on the same tick | `test_a_late_group_gets_its_own_checkout_on_the_same_tick` |
| A group survives twice through real rework admission, then is held for the Coordinator | `test_a_group_that_survives_two_reworks_through_admission_escalates` |
| Real git: create from the lane branch, nominate once, replay reuses with zero writes; the fix is cherry-picked onto the issue branch and squash-merged into `main` (HEAD not contained); the sweep keeps it while the packet is reserved and reclaims it once accepted, branch kept | `tests/integration/test_worktree_cleanup.py::test_a_ci_group_scratch_checkout_is_idempotent_and_reclaimed_once_settled` |
| Real git: a group checkout with no packet stays while its correction is pending (`no_new_work`) and is reclaimed once it resolves | `::test_a_ci_group_checkout_of_a_resolved_correction_is_reclaimed` |
| Real git crash shapes: an empty directory (branch already created, or a registered checkout emptied) is pruned and recreated; a stray non-empty directory, a wrong-branch checkout and a dirty checkout each get one conflict nomination and are refused, untouched | `::test_an_interrupted_group_checkout_is_recovered_or_nominated_and_refused` |
| `build_merge_flow` wires the scratch root and the materializer over the same database and projects | `tests/test_merge_flow.py::test_built_flow_wires_ci_group_checkouts_to_the_project_scratch_root` |
| `scratch-worktree add` still behaves as before through the shared helper | the existing `-k scratch` tests in `tests/test_cli.py` and `tests/integration/test_worktree_cleanup.py` |

## Existing-pattern search, S5

- The checkout is created by the same code as `scratch-worktree add`
  (INFRA-428 slice C). It was moved from `cli._scratch_worktree_add`
  into `scratch_worktrees.create_scratch_checkout` and
  `nominate_scratch_checkout`. No new git path was added.
- Cleanup reuses the existing `worktree.cleanup_candidate` nomination
  and the INFRA-386 untracked sweep.
- Planning reuses `plan_group_packets_in` and `_notify_added_packets`
  from S4. The refusal reuses the typed `ReworkPacketPlan`.

## Caveats, S5

- The settlement tick runs `git worktree add` in a worker thread, one
  call per owed group, awaited in turn (not concurrently). This runs
  once per group, not once per tick, because a planned group is no
  longer owed. It never fetches.
- The group checkout starts from the lane's local branch, so it
  includes the lane's committed work but not uncommitted edits. The
  cherry-pick back onto the issue branch is the lead's step. No code
  enforces it, and the brief states it.
- The group branch stays after its checkout is reclaimed (only
  `git worktree remove`, never `git branch -D`). Nothing deletes these
  branches yet; they accumulate one per group until an operator prunes
  them.
- Reclaim trusts the packet state: a packet accepted before the lead
  cherry-picked its commit still frees the checkout. The commit is not
  lost (the branch is kept), but the lead must cherry-pick from the
  branch, not the checkout.
- `rework_group_refusals` in `work_context` reads the correction's
  stored group packets and the refusal events. A late or regrouped
  group that has never been refused and not yet planned (the tick has
  not run since it appeared) is not listed.
- Delivery, late reconciliation and regroup still record a typed
  `rework_group_checkout_missing` refusal for each group before the
  tick plans it. The `lead_correction.queued` event shows this, and the
  lead is notified a second time when the tick plans the packets.
- Compositions that do not wire `scratch_root` (tests and older
  callers) keep every packet on the lane, as before.
- `_close_bound_failure` is called directly as the unbound method with
  the real window and outbox. A full `MergerTurnService` is not built.
- A group packet's `allowed_files` and `required_tests` come from the
  S2 scope over the failure's evidence lines. They are CircleCI text,
  not clean repository paths. This is pre-existing S2 behaviour.
- These tests also fail on the base commit:
  - `tests/integration/test_codex_merge_acceptance.py::test_prior_ci_failure_blocks_intake_with_critical_packet`
    and `::test_ordinary_merge_also_settles_the_lane`;
  - `tests/test_merge_flow_routing.py::test_corrections_required_settles_on_the_codex_project_with_both_stacks`;
  - `tests/test_correction_reservation_replay.py` tests `d` and `e`
    (`EmissionBlocked: custody no longer held`). I confirmed these on a
    `git archive` snapshot of the base commit.

- A crash after the group checkout is created but before it is
  nominated, followed by the correction resolving before the next tick,
  leaves the checkout un-nominated: the group step skips resolved
  corrections, so the sweep never reclaims it. It is a leak only (the
  branch and any commits survive); remove it with `git worktree remove`.
- The packet's `worktree` is stored resolved, so the sweep's
  `packet_pending` hold matches the resolved path `git worktree list`
  reports even when the scratch root sits under a symlink.

## INFRA-585 correction 9c01fce3 (Reviewer)

Operator decisions 15 to 19 of 2026-09-27 apply.

- **Real uncommitted work is never reclaimed while its issue is open
  (decision 15, packet 2).** The registered sweep defers `dirty` when a
  checkout's dirt is not regenerable and its issue is not `done`, whatever
  retention evidence HEAD has. An unregistered directory has no issue, so
  it is never `done`: its unregenerable dirt always defers `dirty` and is
  never archived. Regenerable dirt and the `issue_done` path still archive
  (when needed) and remove.
- **The last recheck proves content, not only paths (packet 1).** With an
  archive receipt the tree is archived again and must return the same
  digest. Without one, a dirty tree is classified again and must still be
  regenerable with the same set. A lease acquired since the sweep's read
  defers `state_changed:<state>` (packet 6(b)).
- **One `git fetch --prune <remote>` per sweep (decision 18, packet
  6(e)).** It refreshes every `refs/remotes/<remote>/*` ref before any is
  read, so no stale tracking ref of any branch stands as retention
  evidence. The cost is one full-remote fetch per sweep (per repository
  for the unregistered sweep) instead of an integration-branch fetch plus
  one own-branch fetch per checkout.
- **Class F runs on every maintenance tick (packet 5).** The daemon tick
  prunes unreferenced `state_dir/checkouts/<sha>` for the self-host
  project with no disk pressure. It is skipped on a tick whose pressure
  pass is due, because that pass runs the same prune. The referenced set
  is decided once per pass, not per candidate.
- **`reclaim_on_yellow: false` also disables the automatic reclaim at
  red (decision 19).** The pressure pass is one switch for every level
  at or below yellow. `worktree-cleanup --now` still runs regardless.

### Deferred, and where

- Decision 16, follow-up: the checkouts of unfinished applies
  (`refused` / `rolled_back` / `ambiguous`) are kept forever by
  `_referenced_checkout_shas`, while their runtimes are pruned. Bound them
  by age or by `keep_generations`.
- Decision 17, follow-up: recovery archives in
  `worktree_recovery_archive_dir` are written before anything is freed
  and are never pruned. Give them bounded retention.
- Lane rehearsal database clones (about 7 GB each) are not reclaimed by
  any class here.
- Docker images and build cache are not reclaimed by any class here.
- The `work_node_active` deferral for merged issues is unchanged: a lease
  whose issue is `done` still defers while its work node runs (live case:
  lease 1ALL-3661, issue done, node `roadmap:pr2:1all-3661` still
  running).
- `sol_writer` custody is unchanged.
- `_group_checkout_broken` only matches legacy per-group nominations that
  carry a `packet_id`. Nominations since the per-correction checkout
  carry only `correction_id`, so they never match it.

### Lazy group checkout (packet 4)

The settlement tick no longer creates the correction's checkout. The
first reservation of a group packet creates it.

- **Planning.** `CiSettlementTick._plan_group_checkouts` plans the owed
  groups directly. The materialize step, the `materialize_group_checkout`
  parameter and its `build_merge_flow` wiring are removed.
  `LeadCorrectionOutbox._plan_one_rework_packet_in` no longer has the
  nomination gate. For a group packet it calls `SubagentPackets.create`
  with `premint_repository_identity=<project key>`.
- **The pre-minted identity.** `create` then resolves the path with
  `graph_lifecycle.resolve_planned_checkout_for_write`, which does not
  read the filesystem. The identity is the one live durable identity
  that other rows already hold for the path's realpath (a sibling group
  packet). If there is none, it is `premint_worktree_identity(project,
  realpath)`, a uuid5 formatted as `wt:phys:<uuid>`. `checkout_key` is
  the realpath, which is what the sweep and `group_checkout_settled`
  match on. Every other packet still resolves through
  `resolve_checkout_for_write`, so a missing path is still refused.
- **Reservation.** Both `SubagentPackets.reserve` and `adopt` call
  `checkout_provisioner` before their transaction. The CLI Agent-tool
  gate (`_admission_factory`) and the hermes-command ledger (which
  `adopt_packet` uses) wire it to
  `scratch_worktrees.GroupCheckoutProvisioner`. For a
  `rework:<id>:<key>` packet at exactly its correction's
  `group_checkout` path, the provisioner does one of two things:
  - it reuses a checkout that is on disk and nominated;
  - otherwise it runs `GroupCheckoutMaterializer.prepare` and `record`,
    which is `ensure_scratch_worktree`: reuse, recover an empty
    directory, or create. A directory the sweep removed is recreated at
    the same path.

  Inside the transaction, before `allowed_files` is measured,
  `_prove_checkout_in` computes the checkout's identity with
  `resolve_checkout_for_write`. A fresh marker is seeded from the live
  packet rows, so it gets the pre-minted value. The result must equal
  the row's `worktree_identity`.
- **Legacy effect (correction 68b5e572).** Suppose a correction is
  still unresolved and still owes a group at upgrade time. It gets a
  second, per-correction checkout beside its old per-group ones. The
  old per-group packets keep their paths. The provisioner skips them,
  because their path is not the correction's `group_checkout` path. The
  sweep judges each old checkout by its own nominated packet.
- **Race: sweep removal versus late planning. With lazy creation it is
  harmless.**
  - A group packet planned after the sweep's read is a `packet_pending`
    obligation. `_recheck_before_removal` reads it again, so the sweep
    defers.
  - If the directory is already gone, nothing depends on it: planning
    never reads the path, and the next reservation recreates the
    checkout at the same path. The fresh marker is seeded with the same
    durable identity, so the proof passes.
  - The window that remains is between the recheck and
    `git worktree remove`. The eager design had the same window, and
    the next reservation now recovers from it.

#### Review contract, packet 4

**Planning: `LeadCorrectionOutbox._plan_one_rework_packet_in`, for a group packet.**

- **Entry point.** `CiSettlementTick.tick_project` →
  `_plan_group_checkouts` → `ReviewService.plan_ci_group_packets` →
  `plan_group_packets_in`. `deliver_in`, late reconciliation and
  regroup also reach it inside their own transactions.
- **State change.** One `subagent_packets` row, carrying the pre-minted
  `worktree_identity` and `checkout_key = realpath`. Also its
  `work_edges` and `subagent_packet.created` /
  `lead_correction.rework_planned` events, all in the caller's
  transaction. There is no git work, no nomination and no filesystem
  read or write.
- **Identity checks.** The packet id is `rework:<correction>:<key>`
  (a replay is a CAS on the primary key). The identity is the path's
  single live durable identity, or the deterministic pre-mint. More
  than one distinct live identity refuses.
- **Retry and recovery.** A replayed tick or delivery finds the packet
  and writes nothing. Because the pre-mint is deterministic, re-planning
  after every sibling is terminal gets the same identity again.
- **Refusal.** A missing lane branch returns
  `rework_group_base_missing`. Conflicting durable identities return
  `rework_worktree_unprovable`. Any other ledger refusal returns
  `rework_packet_refused`. In every case zero packet writes are made
  and the refusal is journaled once per `(correction, group, code)`.
  `rework_group_checkout_missing` is no longer produced; it survives
  only as the label of historical events.

**Reservation: `SubagentPackets.reserve` / `adopt` with `checkout_provisioner`.**

- **Entry point.** The Agent-tool gate `PacketAdmission.admit`
  (`cli._admission_factory`) and the hermes-command `adopt_packet`.
- **State change and side effects.**
  - Before the transaction, the provisioner may run
    `git worktree add`, or recover an empty directory, and writes the
    `ci_failure_group` nomination in its own short transaction.
  - Then the ordinary reservation transaction runs: the CAS, the
    `subagent_packet.reserved` event, and `after`. When the marker was
    seeded, it also appends one `subagent_packet.identity_reseeded`,
    deduplicated per identity.
- **Identity checks.** The provisioner acts only when the packet's
  `worktree` realpath equals its correction's `group_checkout` path.
  Inside the transaction and before measurement, the checkout's
  computed identity must equal the row's stored `worktree_identity`.
- **Retry and recovery.**
  - A later reservation reuses a nominated checkout without git.
  - An empty leftover directory is recovered.
  - A removed checkout is recreated at the same path, and its fresh
    marker gets the same identity.
  - A crash after `git worktree add` but before the nomination is
    reused, and nominated, by the next reservation.
- **Refusal.** Both refusals are typed, and the packet stays `planned`
  with zero packet-ledger writes:
  - `checkout_unprovisioned` (`PacketCheckoutUnprovisioned`) is raised
    before the transaction when any of these hold:
    - a conflicting path, with the clearing command named;
    - a held branch;
    - a git failure;
    - the lane branch is gone and the path is missing;
    - the correction is no longer unresolved and the path is missing.
  - `checkout_identity_mismatch` (`PacketCheckoutIdentityMismatch`) is
    raised inside the transaction and rolled back.

  `PacketAdmission` counts either refusal as a dispatch conflict, as it
  counts every `PacketRefused`.

- **Clearing a stray directory.** A stray directory at the checkout
  path is cleared with the command the refusal names,
  `scratch-worktree remove`. That command no longer counts the group's
  still-`planned` rework packets (`rework:<id>:<key>` at that path) as
  holding the directory. They never ran, and planning never wrote there.
  Without this exception the named command would always refuse, because
  planning happens before the checkout exists. A packet in any other
  nonterminal state still refuses the removal.

#### Caveats, packet 4

- The provisioner runs before capacity, prerequisite and guard checks.
  So a reservation refused for another reason can still leave a created
  (and nominated) checkout behind. The next reservation reuses it.
- A conflict at the checkout path now reaches the lead as the
  Agent-tool gate's refusal reason. It no longer appears as a
  `rework_group_refusals` entry in `work_context`, because the tick
  never meets the conflict.
- The repository identity in the pre-mint is the project key.
- The provisioner runs `git worktree add` in the hook process that
  reserves, not in a daemon worker thread.
