# INFRA-540 candidate notes: auto-admit dependency-ready graph steps

Base: `main` at `e5e763cf`. The first commit is `56b5937c`. The critique
fixes and the opt-in change are one commit on top of it.

## Outcome

Before this change, dispatch drew only from `admitted_issues`, and the
only thing that wrote that table was `queue-add`. A Builder could
therefore sit idle while its project's work graph held planned,
dependency-ready steps.

The daemon now runs a per-project step, `graph_auto_admit.GraphAutoAdmit.tick`,
inside the existing per-project maintenance loop. When an opted-in
project's admitted-and-unclaimed work falls below its low-water mark,
the step admits the project's next ready graph steps until the mark is
reached.

## Entry point

- `cli._run_daemon(..., graph_auto_admit=...)`, inside `_maintenance()`.
- It runs in the existing `for project_key in projects:` loop, before
  `wakes.commit_work_ready`. That ordering lets the same tick's
  work-ready wake see what was just admitted.
- It is held while the daemon is inspection-only (`_daemon_execution_allowed()`,
  INFRA-330).
- A raised exception is printed and costs that project one tick. It does
  not affect the rest of maintenance.
- The production daemon command composes it from four pieces:
  - `runtime.queue`: the same `QueueService` that `queue-add` uses;
  - `WorkGraphStore(runtime.database, events=EventStore(...))`;
  - `runtime.linear_reads`: the live runtime's existing reconciler
    `LinearIssueReader`. It is now exposed on `Runtime`, so no second
    reader and no second Keychain read are needed;
  - `configured_low_water` and `configured_slot_limit`.

  A non-live runtime has no reader, so it composes no step.

## Low-water mark (opt-in per project)

- The mark is set per project as `ProjectConfig.auto_admit_low_water`
  in `config/projects.yaml`, where the rest of the per-project policy
  lives.
- If the key is absent (`None`, the default), the step is **off** for
  that project. `0` is also off. Negative values are refused by
  validation. The step runs only when the value is `n > 0`.
- The step is opt-in because `ProjectConfig` is `extra="forbid"`: the
  live `projects.yaml` cannot carry the key until this ships. A
  default-on build would therefore flood pr2-reboot on its first tick,
  before anyone could turn the step off.
- After activation, the lead sets `auto_admit_low_water: 12` for
  agent-orchestration. 12 is 2 × the six-slot Builder cap.

## State change and side effects

A tick for one project runs these steps:

1. **Check the mark.** Count the unclaimed work: `admitted_issues` rows
   with `state='queued'` and no `work_claims` row with `state='active'`.
   If the count is at or above the mark, return with zero reads and zero
   writes. A mark of 0 always returns here.
2. **Build the graph.** Use `scheduler.graph_snapshot`, the same snapshot
   that `work_context` uses for `ready_backlog`/`graph_parked` and that
   dispatch uses. If `graph.pause` is set, return with zero writes.
3. **Pick candidates.** A candidate is a roadmap node that meets all of
   these conditions:
   - `state == "ready"`, meaning stored `planned` with every prerequisite
     done;
   - `authorized`;
   - not `optional`;
   - it has an `issue_id`;
   - no `admitted_issues` row exists for that issue, in any state.

   If there are no candidates, return with zero reads.
4. **Read Linear once for all candidates.** The read is
   `LinearIssueReader.get_issues`. It is batched per team key, with up to
   100 issue numbers per request, using one
   `issues(filter:{team:{key:{eq}}, number:{in}})` GraphQL query per
   batch.
   - If the read raises, the tick stops. Nothing is admitted and nothing
     is marked until Linear answers again. That is one failed request per
     tick, not one per candidate.
   - A candidate that Linear did not return is skipped.
5. **Rank the candidates.** Sort by plan priority (1–4 first, unset
   last), then Linear priority (Urgent first, none last), then graph
   creation order (`created_at`, `node_id`).
6. **Walk the ranked list.**
   - Linear status `Done`: call
     `WorkGraphStore.set_state(node, "done", expected_state="planned")`.
     This is one transaction that writes the `work_nodes` row plus a
     `work_graph.node_state` event.
   - `Canceled`/`Cancelled`/`Duplicate`: the same call with `"cancelled"`.
   - Any other status: admit the step until the unclaimed count reaches
     the mark. Each admission is one `QueueService.admit` transaction.
     It writes an `admitted_issues` row with
     `instruction_id = "graph-auto-admit:<issue>"` and
     `priority = plan priority, else Linear priority, else 4`, plus an
     `issue.admitted` event whose payload has
     `requested_by = "graph-auto-admit"`.

The admission authority stays `admitted_by="operator"`, which is the only
value `admit` accepts. The system follow-up admission in
`residual_dispositions.py` uses it the same way. `requested_by`
(INFRA-399) records who actually asked.

`WorkGraphStore.set_state` gains an optional `expected_state`. When it is
given, the `UPDATE` applies only while the stored state still equals it.
On a miss it raises `ValueError` and writes nothing. Existing callers
omit it, so their unconditional operator write is unchanged.

`LinearIssue` gains an optional `priority` field, and `_ISSUE_QUERY`
now also selects `priority`. Linear's `0` ("No priority") parses as
`None`. `Runtime` gains `linear_reads`.

## Identity and revision checks

- **Already admitted.** The check runs twice: once when candidates are
  picked, and again inside `admit`'s `BEGIN IMMEDIATE` transaction. The
  second check is the `issue_id` primary key plus the existing
  `AdmissionDenied("issue X is already admitted")` pre-check.
- **Graph marks.** Every mark is a compare-and-set on `state='planned'`.
  An operator's concurrent `blocked` hold, or any other state change, is
  never overwritten. A refused mark, including the existing refusal for
  a node bound to an issue whose own state disagrees, is recorded as
  skipped. It never aborts the tick.
- **Project registered and not decommissioned.** `admit` refuses
  otherwise, and the step records the refusal as skipped.

## Retry and recovery

- **Replay.** An admitted step now has a row, and a marked step is no
  longer `planned`. The second tick therefore finds nothing to do. Test
  (e) checks this: zero new rows and zero new events.
- **Linear or credential outage.** One failed read stops the tick with
  no write. The next tick retries once.
- **Crash between admissions.** Each admission or mark is its own
  transaction. The next tick recomputes everything from durable state.

## Refusal behavior

- These outcomes are recorded in `AutoAdmitReport.skipped` and write
  nothing:
  - `AdmissionDenied` or `IdempotencyConflict` from `admit`;
  - a `ValueError` from a fenced `set_state`;
  - an issue that Linear did not return.

  In each case the loop continues with the next step.
- If a concurrent operator `queue-add` of the same issue commits first,
  this step is the loser. It refuses, and the issue ends with exactly one
  row and one `issue.admitted` event.

## Cases chosen (tests/test_graph_auto_admit.py, all through `_run_daemon(once=True)` unless noted)

The fixtures resolve the mark through `configured_low_water` over a
`ProjectConfig` that sets `auto_admit_low_water` explicitly.

| Case | Test |
| --- | --- |
| Normal success: below the mark, admitted in priority order up to the mark, one batched read | `test_below_mark_admits_ready_steps_in_priority_order`, `test_claimed_queued_rows_do_not_count_toward_the_mark` |
| Urgent issue far down the graph order (no plan priorities) is admitted first | `test_urgent_issue_far_down_the_graph_is_admitted_first` |
| Done step is marked done, not admitted; a cancelled step is marked cancelled | `test_done_bound_step_is_marked_done_not_admitted` |
| Blocked, unauthorized, and operator-removed steps are not admitted; a paused project admits nothing | `test_blocked_paused_and_operator_removed_steps_are_not_admitted`, `test_paused_project_admits_nothing` |
| Step whose dependencies are not ready is not admitted | `test_step_with_unready_dependency_is_not_admitted` |
| Duplicate or replay: second tick is a no-op | `test_second_tick_is_a_no_op` |
| At or above the mark; mark 0; key absent | `test_at_or_above_mark_admits_nothing`, `test_mark_zero_turns_the_step_off`, `test_project_without_the_key_admits_nothing`, `test_low_water_is_opt_in_per_project` |
| Competing mutation: concurrent manual admit gives one admission | `test_concurrent_manual_admit_yields_one_admission` |
| Competing mutation: an operator blocks the step mid-tick; the hold is kept and the tick continues | `test_operator_block_during_the_tick_is_never_overwritten`, `test_set_state_expected_state_is_a_compare_and_set` (direct) |
| Interrupted external action: outage stops after one read, with no write, and the next tick converges | `test_outage_stops_the_reads_after_one_failure`, `test_unreachable_linear_skips_without_writing` |
| Issue not returned by Linear is skipped | `test_issue_linear_does_not_return_is_skipped` |
| Batched reader: per-team batching, parsing, failure raises (direct, with `httpx.MockTransport`) | `test_reader_batches_issue_reads_per_team`, `test_reader_batch_failure_raises`, `test_linear_issue_parses_priority` |

Skipped cases:

- **Stale input.** The tick takes no revision, sha, or token from a
  caller. It recomputes everything from durable state on every tick.
- **Follow-on lifecycle transition.** An auto-admitted row is an
  ordinary `queued` row that the existing claim, dispatch, and complete
  paths already cover.

## Reuse searches

- **Queue insert path.** I searched `INSERT INTO admitted_issues` and
  `def admit` across `src/`. `QueueService.admit`/`admit_in` is the only
  admission path, and it is reused as is. The system-admission
  precedent is `residual_dispositions.py`.
- **Operator removal.** I searched the CLI, event types, and
  `DELETE FROM admitted_issues` for a queue-remove command and found
  none. Rows are never deleted, so "removed by the operator" means any
  existing row.
- **Readiness.** `scheduler.graph_snapshot` and `build_graph` are reused,
  the same path as `work_context.ready_backlog`/`graph_parked`.
  `dispatch_eligible` is not usable as the filter, because unbound
  roadmap nodes are parked with "missing execution binding" by design.
- **Linear.**
  - I searched the schema and `src/` for a Linear cache or projection
    table and found none.
  - I searched `linear.py`/`linear_reconcile.py` for a batch read path
    (`issues(`, `get_issues`, `batch`) and found none.
  - I therefore added `get_issues` to the existing `LinearIssueReader`,
    with the same fields and parser as `_ISSUE_QUERY`/`_parse_issue`.
  - The daemon uses the reconciler's existing reader instance, now
    exposed as `Runtime.linear_reads`.
  - The terminal-status vocabulary is `queue._LINEAR_TERMINAL_STATUSES`.
- **Marking done.** `WorkGraphStore.set_state` is reused, extended with
  an optional compare-and-set. No second write path is added.
- **Slot cap.** `configured_slot_limit` is reused, for the graph
  snapshot.
- **Daemon loop.** The existing per-project loop in `_maintenance()` is
  extended.
- **Per-project config.** `ProjectConfig` is extended.

## Verification

Commands were run from the worktree:
`uv run pytest <files> -q -p no:randomly`, and
`uv run ruff check` on every changed file.

**Commit 1 (`56b5937c`):**
- **Queue, graph, daemon, and adjacent batch:** 607 passed, 7 failed.
  The failures are 3 in `test_queue_add_bound.py` and 4 in
  `test_work_graph_cli.py`, all
  `build_graph()/graph_snapshot() missing ... 'slot_limit'`.
- **`test_cli.py`:** 795 passed, 4 failed.
- **Other `_run_daemon` callers:** 327 passed, 1 failed
  (`test_reviewer_seat_flip::test_candidate_ready_exits_one_for_a_real_seat_handoff_failure`).
- Every one of those failures reproduces on base `e5e763cf` with the
  same signature.

**Commit 2:**
- **`tests/test_graph_auto_admit.py`:** 21 passed.
- **`test_graph_auto_admit`, `test_queue`, `test_project_work_graph`,
  `test_slot_refill_end_to_end`, `test_supervisor`, `test_post_merge`,
  `test_linear`, `test_linear_reconcile`, `test_config`,
  `test_work_context`, `test_runtime`, `test_residual_dispositions`:**
  648 passed.

## Caveats

- **Marking cancelled goes beyond the brief.** The brief asks only for
  Done steps to be marked. A Cancelled or Duplicate step is also marked
  `cancelled` (fenced), so it stops being a candidate.
- **The batch read matches by team key and issue number.** An issue that
  has since moved to another team, or that is archived or deleted, is
  not returned. Its step is skipped on every tick until the graph is
  corrected. The single-issue `issue(id:)` lookup would follow a moved
  identifier, but the batched filter does not.
- **Every candidate is read.** One tick below the mark reads every
  candidate, at `ceil(n/100)` requests per team. It also marks every
  Done or Cancelled candidate it finds, not just enough to fill the
  window.
- **Actor.** The event's `actor` stays `operator`. `requested_by` is what
  distinguishes automatic admissions from manual ones.
