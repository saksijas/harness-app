# INFRA-408 candidate notes

Development-cap refusals must hold, not retry-loop; merged reviews must
self-heal to Done.

This round is mostly deletion. Two production checks and one whole
mechanism are removed; one three-line read change and one one-line wiring
call are added.

## Root cause

`residual_completion._observe_work_nodes` (`src/hermes_orchestrator/residual_completion.py:668`)
reported the roadmap node bound to `issue:<id>` as a blocking residual of
the very issue whose Done write completes it. `queue.py`'s Done branch
completes that node through `graph_lifecycle.complete_bound_node_in`
(`src/hermes_orchestrator/graph_lifecycle.py:6394`) in the SAME
transaction as the `admitted_issues` update, so for a `manual` policy the
issue reaching Done IS how the node reaches Done. Reporting it made the
issue's completion its own prerequisite:
`completion_barrier.CompletionBarrier.check_in` held the issue at
`review`, the node stayed `planned`, and the only way out was a human
running `completion-dispose --disposition obsolete`. That is the gap that
stranded 1ALL-3434, 3340, 3042, 2986 and 3027 on 2026-09-20.

The fix skips exactly that one node, through a rule shared with the
completer rather than a second copy of it:

- `graph_lifecycle._issue_done_settles_bound_node` (`graph_lifecycle.py:6306`)
  — the policy branch extracted out of `complete_bound_node_in`.
- `graph_lifecycle.node_settled_by_issue_completion_in` (`graph_lifecycle.py:6357`)
  — the node id the issue's own Done write will complete, or `None`.
- `residual_completion._observe_work_nodes` skips that exact `node_id`
  and nothing else.

A node with a `verification_receipt` policy, a `review_merged` policy
still short of its proof, a sibling node with no binding, or a second
bound node is genuinely outstanding after the issue completes and still
blocks.

## What was deleted, and why

### 1. The new issue-count development cap (all of it)

Removed from `project_work_graph.py`: `_find_development_cap_conflict`,
`DEVELOPMENT_CAP_PREFIX`, `MAX_DEVELOPMENT_LANES`, the
`MAX_BUILDER_EXECUTION_SLOTS` import, the `occupying_issue_ids`
computation and its call in the eligibility loop. The file is now
byte-identical to `main`.

Evidence that adding it was wrong:

- **No issue-count cap exists on main.** Since INFRA-359 the only live
  capacity predicate is `execution_occupancy.worker_slots_saturated` —
  live `lead_children` executions plus unpaired `subagent_packets`
  reservations. `cells.development_lane_saturated` (`cells.py:588`) is a
  thin alias of it that ignores `issue_id` entirely.
- **It was the reverted bug.** The candidate counted admitted issues in
  `in_development` OR `review`. `cells.py:513-525` records in so many
  words why that pair was abandoned: "counting it treated three issues in
  aggregate review, a held review and a completed diagnostic as five
  executing Builder attempts and refused every refill at 6/6."
- **It contradicted the lead contract.** `prompts/claude-lead.md:20-22`:
  capacity is active workers; "unresolved issues, acknowledged
  assignments, held reviews, pending corrections and retained claims
  consume no slot."
- **It contradicted the seat's other capacity rule.**
  `lead_wakes.commit_work_ready` (`lead_wakes.py:1115-1121`) still
  measures workers, and the candidate did not touch it, so the seat would
  have carried two disagreeing rules.
- **It was fail-closed with no clearing command.** A `review`-state issue
  frees its lane only when the *Merger* merges it. Nothing the blocked
  Builder can run clears the park. Six candidates queued for review would
  permanently block the seventh.
- **Its own test edits proved it.**
  `tests/test_cli.py::test_intake_poll_idle_dispatch_refills_behind_six_non_executing_issues`
  — the live PR2 shape INFRA-358 was written for — had to be moved off
  the SIX-issue boundary to five to keep passing.

Every INFRA-359 case the previous worker re-pointed is restored to its
original seeding and assertions and passes unmodified from main:
`tests/test_cells.py` (3), `tests/test_cli.py` (2, including the
six-issue boundary), `tests/test_graph_claims_capacity.py` (3, plus the
`_open_builder_worker` helper).

`_OCCUPYING_ISSUE_RAW_STATES` was NOT deleted: it predates this branch
(`project_work_graph.py:181`) and still names the lifecycle window
`running_all_drafts` treats as claim-holding.

### 2. The idle-dispatch worker-cap precheck (only that one)

- `cli._dispatch_idle_lead` (~`cli.py:13235`) — the precheck the issue
  asked to delete. It measured workers, which an issue dispatch does not
  take, and because it answered before the graph read and wrote nothing,
  the only thing it could do with a busy seat was return and be asked
  again at the next turn boundary: the 1ALL-3361 loop. DELETED.
- `cli.continue_work` (~`cli.py:9353`) — **KEPT (correction 51a77167).**
  An earlier round of this candidate deleted this refusal too and said of
  it "No test covered it". That was false: two tests pin it,
  `tests/test_cli.py::test_continue_work_refuses_when_the_development_lane_is_saturated`
  and
  `tests/test_cli.py::test_continue_work_honours_a_narrowed_configured_slot_limit`,
  and the second carries INFRA-358 correction b17f2a24 P2 — continuation
  honours the SAME authoritative configured limit as dispatch and refill
  (`max_slices=1` refuses). Both failed on the earlier head 3a2e320b. The
  Reviewer offered (a) restore the refusal or (b) keep the deletion and
  rewrite both tests for a new contract; this candidate takes **(a)**:
  `continue_work` is an operator intent, not the per-turn offer loop the
  issue was filed for, so nothing about the 1ALL-3361 loop needs it gone;
  restoring it regresses no test and preserves b17f2a24 P2's intent
  unchanged; and (b) would let every `continue_work` call at a full cap
  commit a wake with no per-issue dedupe (the wake's turn key carries the
  request id). Both tests pass again, unmodified.

`cells.development_lane_saturated` itself is kept (its unit cases are
unchanged); `continue_work` is its one production caller that refuses
issue work. The worker cap still governs where a worker is actually taken:
`SubagentPackets.reserve`, the packet branch of
`project_work_graph.build_graph`, and `scheduler.select_dispatch`'s
worker headroom.

### 3. `graph_lifecycle.repair_merged_issue_completions`

Deleted with `MERGED_COMPLETION_REPAIR`, `MERGED_COMPLETION_REPAIR_LIMIT`
and its `tick` wiring. `ReviewService.reconcile_terminal_ownership`
(`reviews.py:5598-5652`) already reads the SAME `projection_drift_issues`
candidates and re-drives `_project_after_merge(reconciling=True)`, which
reaches Done through the completion barrier, settles the lane through the
custodian chain, returns the merged writer, and journals the Linear Done
projection as a durable `ExternalEffectStore` row that
`reconcile_post_merge_projections` replays on outage.

The new repair raced it and won: once it flipped the issue to `done`,
`projection_drift_issues` excluded it (`terminal_ownership.py:1319`),
`_project_after_merge` never ran, no effect row was created, and Linear
stayed "In Review" forever with no automatic path — the exact manual
`reconcile --linear` step `reconcile_terminal_ownership` exists to
remove. It was additionally un-wrapped in `tick` (a partially migrated
state DB would have killed every daemon maintenance pass), ran under no
system gate (so it could complete issues in a paused project and retire a
lead's planned rework packets underneath a legitimate continuation), and
journaled `issue.completed` with `actor="operator"`.

## The cadence finding, and the one line added

With the root cause fixed, the existing pass heals the whole shape — but
on main, with the Merger unreachable, nothing reached it:

- **Codex-routed project.** `MergerSession._recover`
  (`merger_session.py:2312-2332`) calls `resume_settlements()` inside
  `if opened:`. A dead App Server means `open()` returns False and the
  pass never runs at all. This is the live pr2-reboot condition that
  stranded the five issues.
- **Seat-routed project.** `SeatReviewDriver._settlements_step`
  (`merger_session.py:2531-2555`) resumes once per process per project,
  and afterwards only while `MergeSettlements.resumable(project)` is
  non-empty. An ALREADY-SETTLED settlement is not resumable, so drift
  appearing after the restart sweep waits for the next daemon restart.
- Under `once=True` neither driver is even constructed
  (`cli.py:4107-4131` and `cli.py:4193`).

Fix, with no new mechanism: `cli._run_daemon`'s `_maintenance` now calls
the existing `merge_flow.reviews.reconcile_terminal_ownership()` in its
owner-free part, immediately before the `ci_settlement` tick and
suppressed exactly like its neighbours. `ReviewService` reads and writes
the database alone — no App Server, no RPC, no session.

## Per-operation contract

### `residual_completion.observe_residuals` (changed read)

- **Entry point.** `completion_barrier.CompletionBarrier.check_in`, wired
  as `QueueService.residual_check`, on the completing transaction's own
  connection — reached from `queue.complete` (`queue-complete`,
  `completion-dispose`) and from `ReviewService._completion_pre_check`
  inside `_project_after_merge`.
- **State change.** None. This is a pure read; it returns one fewer
  blocking residual.
- **Identity.** The exact `node_id` returned by
  `node_settled_by_issue_completion_in`, resolved from
  `work_node_bindings.execution_node = 'issue:<id>'` joined to
  `work_nodes.issue_id = <id>` in the same project, ordered by `node_id`
  and bounded to one. Never a state, a title or a first row.
- **Retry/recovery.** Idempotent by construction: recomputed on every
  read from durable rows. Both the skip and `complete_bound_node_in`
  resolve through the same function, so within one transaction they
  always name the same node.
- **Refusal.** Unchanged. A node the issue's Done write does not settle
  (`verification_receipt`; `review_merged` short of its proof; unbound;
  a second binding) still blocks, and the barrier still holds the issue
  with `completion.scope_required` and zero writes to it.

### `cli._run_daemon` maintenance tick (added call)

- **Entry point.** The daemon maintenance tick, every
  `interval_seconds`, and any `--once` run.
- **State change.** Whatever `reconcile_terminal_ownership` already does,
  unchanged: per drifted issue, `_project_after_merge(reconciling=True)`
  (issue to Done through the completion barrier, ownership retired, lane
  settled through the custodian chain, writer returned, Linear Done
  projected through an `ExternalEffectStore` row); per legacy residue,
  `settle_issue_ownership_in`.
- **Identity.** `projection_drift_issues`' own predicate: the issue's
  newest `merged` review with a non-null `merge_sha`, plus a `settled`
  `merge_settlements` row whose `settlement_id` is that exact review id
  and whose `project_key`/`issue_id`/`candidate_sha`/`merge_sha` prove
  it. A contradictory settlement is excluded.
- **Retry/recovery.** Idempotent: a completed issue is no longer a drift
  candidate, and the pass is fail-soft per issue. The call is wrapped in
  `suppress(Exception)` so a contained failure never aborts the rest of
  the tick; the next tick retries.
- **Refusal.** The completion barrier. An issue with genuinely
  outstanding work stays at `review` and the barrier records
  `completion_held` / `scope_required`.

## What clears each remaining wait

| Wait | Cleared by |
| --- | --- |
| `completion.scope_required` on a held issue | finishing or disposing the named residual (`completion-dispose`), then the next reconcile pass — no operator needed once the residual is gone |
| A queued issue not selected this pass (zero worker headroom in `scheduler.select_dispatch`) | any of the seat's OWN children finishing; the node stays eligible and unparked, and the very next turn boundary composes the offer (proven in `tests/test_development_cap_hold.py`) |
| A merged, settled issue still at `review` | the daemon maintenance tick, now unconditionally, whether or not the Merger is reachable |

No new fail-closed state is introduced by this candidate; two are
removed.

## Skipped cases, and what is not covered

- **`verification_receipt` bound to an issue** — unreachable.
  `bind_node_in` binds that policy only to the non-dispatching executor
  `verification:<gate_id>`, never to `issue:<id>`, so no issue's own bound
  node can carry it. The code path still defers it.
- **Competing mutation on the residual read** — not applicable: it is a
  read, and the completing write's own compare-and-set is unchanged.
- **M3, `projection_drift_issues`' missing `project_key` match — left as
  pre-existing, deliberately.** `terminal_ownership.py:1307` joins
  `reviews r ON r.issue_id = ai.issue_id` without `r.project_key =
  ai.project_key`, and the "newest merged review" subquery does the same.
  `admitted_issues.issue_id` is the table's PRIMARY KEY
  (`migrations/0001_initial.sql:24`), so an issue belongs to exactly one
  project and a `reviews` row naming a different project for it is not a
  reachable shape — and `_SETTLEMENT_MATCHES_REVIEW_SQL` already matches
  `ms.project_key = r.project_key`. Adding the join condition would be a
  guard against a schema-impossible state with no test that can exercise
  it, against the operator rule preferring one simple check over layered
  guards. Flagged here rather than silently added.
- **The worktree writer under CircleCI custody.** The convergence test
  declares the no-CI project shape. Under `ci: circleci` INFRA-249's CI
  custody deliberately keeps the writer on `sol` until
  `settle_ci_outcomes` resolves the merged head; that hold is correct and
  is not what this issue is about.
- **The literal "offered at a full worker cap" acceptance.** The brief
  asked for the seventh issue to be offered while the WORKER cap is full.
  That is not the behaviour and was not changed here:
  `scheduler.select_dispatch` (`scheduler.py:457`) draws every
  worker-producing pick from `execution_slot_limit - active_worker_count`,
  so at zero headroom it selects no fresh dispatch — INFRA-359's
  deliberate PACING, with the node left eligible and unparked. Removing
  that would delete INFRA-359's own boundary
  (`tests/test_graph_claims_capacity.py::test_real_worker_saturation_paces_selection_not_eligibility`)
  and is out of scope. What the acceptance test proves instead is both
  halves of what the issue actually asks for: six non-executing issues
  never block the seventh offer (made exactly once over four boundaries),
  and a genuinely full worker cap writes NOTHING across four boundaries
  and composes the offer on the very next one after a single child
  finishes — a free wait that clears itself.
