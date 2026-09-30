# INFRA-280 — Derived dependency readiness (issue-level)

Implements the vertical named in `docs/infra-280-inventory.md` §1/§3:
`admitted_issues.dependency_ready` is a persisted boolean written at
admission and by two dedicated setters, and read as a gate/rank input by
five-plus independent clauses across `queue.py`, `project_driver.py`,
`cli.py`, `dashboard_sources.py`, and `work_context.py`. Since
INFRA-336/338/340 the project work graph
(`scheduler.graph_snapshot`/`project_work_graph.build_graph` over
`work_edges` + `work_node_bindings`) is already the authority dispatch
itself uses for eligibility; the persisted flag was a second, independently
maintained "is this issue ready" fact — a competing ready flag. This
vertical makes every in-scope reader derive readiness from the graph
instead, and stops the two writers that ever set the flag to an
operator/admission-supplied value.

**Sol correction 042423cd (packet 2, reviewing candidate 6b16b70)
completed the vertical.** The packet that first landed this derivation
(§§1-2 below) left `cells.py`'s commit-time activation re-proof,
`issue_targeting.py`'s two target-composition predicates, `lane_intent.
py`'s `_runnable_issue`, and `service.py`'s worker-criticality query
still reading the raw column (§4 of the prior revision of this
document explained why, and was wrong to accept it: see the rewritten
§4 below). That left a live split-brain: a queued row with a stale
`dependency_ready = 0` and no graph prerequisite was ranked/selected as
ready by every already-migrated reader, then refused at the exact
same-assignment ACK the migration exists to make succeed. §§4-5 below
now describe the completed cutover.

## 1. The one derivation

`project_work_graph.issue_dependency_readiness(reader, project_key, *,
now) -> dict[str, DependencyReadiness]` (`project_work_graph.py:1707-1783`).

`DependencyReadiness` is a frozen dataclass: `ready: bool`, `reason: str |
None`. The function calls `build_graph` (inside its own `SAVEPOINT`, so a
standalone caller still gets one consistent snapshot and a caller already
inside a transaction composes safely) and, for every **issue** node,
projects `WorkNode.dependency_ready` straight through: `ready=True,
reason=None` when the node is dependency-ready, otherwise one of the same
three shapes `build_graph` itself would report for a parked planned/ready
node — `"cycle with ..."`, `"unresolved prerequisite ..."`, or `"waiting on
..."` — computed from the graph's own `cycles`/`unresolved` records and each
prerequisite node's state, never a second copy of that logic.

"Dependency-ready" here means exactly "not parked on a prerequisite edge in
`work_edges`" — the SAME prerequisite-edge authority `selected_issue_ids`/
dispatch already uses. It is deliberately **narrower** than
`WorkNode.dispatch_eligible`: a lease, authorization, or resource conflict
never appears here, and a roadmap alias's own unresolved prerequisite (a
different node than the issue) is also out of scope — a caller that needs
full dispatch eligibility still calls `build_graph`/`scheduler.graph_snapshot`
directly, exactly as it already did (`cli._dispatch_idle_lead`,
`work_context`'s `ready_backlog`/`graph_parked` narrowing, and
`cells._activate_issue_body`'s graph re-proof all keep their existing
`graph_snapshot`/`build_graph` calls unchanged).

## 2. Readers switched to the derivation

- **`queue.list_ranked`** (`queue.py:760-798`, helper
  `_dependency_readiness_by_project` at `queue.py:799-812`). Was `ORDER BY
  priority ASC, dependency_ready DESC, admitted_at ASC, overlap_risk ASC,
  issue_id ASC` in SQL; now fetches rows without the column in the query,
  derives readiness once per distinct project among the ranked rows (this
  method spans every project), and sorts in Python on `(priority, not
  ready, admitted_at, overlap_risk, issue_id)` — byte-identical ordering
  rule, graph-derived input.
- **`project_driver._ranked_runnable`** (`project_driver.py:120-171`) and
  **`replenishment_targets`** (`project_driver.py:174-201`, called from
  `batch_status` at `project_driver.py:221,284` with a shared `now`). Was
  `AND dependency_ready = 1` in SQL; now filters the SQL-ranked rows in
  Python against `issue_dependency_readiness`. Both gained an optional
  `now: datetime | None = None` (defaulting to `datetime.now(UTC)`) so the
  existing unscoped caller (`lead_wakes.py:989`, out of this vertical's file
  ownership) keeps working with no call-site change.
- **`cli._dispatch_idle_lead`** (`cli.py:11085-11097`). Was `not
  issue.dependency_ready` (the `QueuedIssue` dataclass field, itself sourced
  from the raw column by `QueueService._row_to_issue`); now computed once
  before the ranked loop via `issue_dependency_readiness` and checked per
  candidate — `QueuedIssue.dependency_ready` is deliberately never read
  here anymore.
- **`work_context.work_context`** (`work_context.py:510-520,553-554`). Each
  reported assignment's `"dependency_ready"` was `bool(row["dependency_ready"])`
  from a `lead_assignments a JOIN admitted_issues i` read; the join no
  longer selects the column at all, and the assignment dict now also
  carries a new `"dependency_parked_reason"` key (`None` when ready) — the
  "show the derived value and the parked reason" half of the design.
- **`dashboard_sources.TaskProvider.idle_notes`** (`dashboard_sources.py:1397-1462`).
  Was a single-row `SELECT ... ORDER BY priority ASC, dependency_ready DESC,
  ... LIMIT 1`; now fetches every `queued`/`blocked` candidate row for the
  idle project and picks the top one in Python using the same ranking key
  (readiness derived, not read), so the `"dependency-blocked"` hold string
  is produced from `issue_dependency_readiness` instead of the column.

All five switched readers call the same `issue_dependency_readiness`
function; none re-derive the three reason shapes independently.

**Correction 042423cd added four more** (see §4 for the full account
of why these were previously left on the column):

- **`cells._activate_issue_body`** (`cells.py:1082-1136`, the FRESH,
  non-replay branch of the shared commit-time activation body). Was
  `if not int(issue_row["dependency_ready"]): return False, None,
  None`; now a lazily-imported `issue_dependency_readiness(connection,
  project_key, now=datetime.fromisoformat(stamp))` call on the SAME
  open `BEGIN IMMEDIATE` connection the CAS below commits on, checked
  per issue. `_graph_selected_issue` (`scheduler.graph_snapshot`/
  `selected_issue_ids`) immediately below is UNCHANGED and remains the
  stronger final gate (roadmap-alias prerequisites, leases,
  authorization, capacity) -- this new check only removes the
  column as a SEPARATE, weaker, disagreeing gate ahead of it.
- **`issue_targeting._prove_development_target`** (`issue_targeting.
  py:452-463`, the ordinary `target_issue`/`compose_issue_target`
  predicate) and **`issue_targeting.target_harness_followup`**
  (`issue_targeting.py:664-676`, the harness-lane follow-up
  composition Sol's finding did not name by line but which read the
  identical column the identical way). Both replaced `if not
  int(issue_row["dependency_ready"])` with the same
  `issue_dependency_readiness(connection, project_key, now=datetime.
  now(UTC))` call on the caller's open transaction.
- **`lane_intent._runnable_issue`** (`lane_intent.py:511-536`). Was
  `... AND dependency_ready = 1 ...` in SQL; now fetches every queued
  candidate in the same priority/admission/id order and returns the
  first one `issue_dependency_readiness` reports ready, preserving the
  exact ranking rule.
- **`service.OrchestratorService._worker_states`** (`service.py:466-
  532`). `WorkerState.dependency_critical` was a plain
  `count(*) ... WHERE dependency_ready = 0` correlated subquery; the
  SQL no longer selects the column at all, and criticality is now
  "the graph reports at least one of this project's admitted issues
  not ready," computed once per distinct project among the active
  cells in the same tick.

## 3. Writers

**`queue.admit_in`** (`queue.py:186-219`) and **`queue.reactivate`**
(`queue.py:294-330`) no longer write `request.dependency_ready` — the
`INSERT`/`UPDATE` now write the literal `1` (the column's own schema
default, `NOT NULL DEFAULT 1`, `migrations/0001_initial.sql:29`) and the
journaled event payload reports `True` to match what was actually written.
`QueueService._matches_request` (`queue.py:841-849`, the idempotent-replay
comparison `admit_in` uses) no longer compares `dependency_ready` — it is
no longer a meaningful admission input to replay-match against.

**No CLI command or `hermes_tools` intent exists to refuse.** The design
brief named "the `queue-set-dependency`-style command" and "the
`set_dependency_ready` intent" as the writers to convert into refusals, both
explicitly qualified "if present". A full grep of `cli.py` and
`hermes_tools.py` for `dependency`/`dependency_ready` (done before writing
any code, see the session's own tool history) found **no such command or
intent in either file** — `cli.py`'s `queue-add` parser has no
`--dependency-ready` flag, and `AdmissionRequest.dependency_ready` is never
set to anything but its own default `True` at any of the three
`AdmissionRequest(...)` call sites in `src/` (`cli.py`, `hermes_tools.py`,
`residual_dispositions.py`). There is nothing to remove or refuse in either
file beyond the `admit_in`/`reactivate` non-write above.

**`queue.mark_dependency_ready` and `queue.restore_readiness_after_requeue`
are REMOVED OUTRIGHT (INFRA-349 correction b1fa03ad).** Correction
042423cd (above) first neutralized them into no-op-safe compatibility
writers — their SQL unchanged, still flipping the column and journaling
`issue.dependency_ready`, but documented as deciding nothing downstream.
Sol's follow-up review found that "no-op-safe" was not the same as "no
supported path writes or journals the column": `PostMerge.
_advance_successor` (`post_merge.py:318`) still called
`mark_dependency_ready` unconditionally after every merge, and
`remote/serve.py`'s `_retry_handler` still called
`restore_readiness_after_requeue` and used its `None`/non-`None` return
to decide the `retry` remote command's own success or failure — a real
"command outcome depends on the historical value" gap, not merely an
inert write. Correction b1fa03ad closed this completely:

1. `QueueService.mark_dependency_ready`, `QueueService.
   restore_readiness_after_requeue`, and the private
   `_has_requeue_provenance` helper they alone used are deleted from
   `queue.py`. The `issue.dependency_ready` event type they alone ever
   journaled no longer exists anywhere in `src/`.
2. `PostMerge._advance_successor` (`post_merge.py`) no longer touches
   `QueueService` at all — the successor release is a graph fact (the
   merged issue's node reaching `done`, already recorded by
   `graph_lifecycle.complete_bound_node_in` on that Done transition),
   so the method only journals its own `merge.advanced` event and
   invokes `replenish` when wired.
3. `remote/serve.py`'s `_retry_handler` now decides retry applicability
   from graph-authoritative facts: a queued issue whose graph readiness
   (via the new `QueueService.dependency_readiness`, a thin read-only
   wrapper over `project_work_graph.issue_dependency_readiness`)
   reports ready is already dispatchable and retry succeeds
   idempotently (nothing to repair); a queued issue the graph reports
   not-ready, or any non-queued/non-retryable state, refuses with the
   same static `retry_not_applicable` reason code as before. Retry
   applicability is never again inferred from whether a stale
   historical column happened to be repairable.

`tests/test_queue.py`, `tests/test_post_merge.py`, and the new
`tests/remote/test_serve.py` prove the column and the
`issue.dependency_ready` event are untouched by every one of these
paths; `tests/test_dependency_ready_cutover.py::
test_only_documented_compatibility_sites_still_read_the_historical_column`
is the durable static guard that the removed names and event string
never reappear anywhere in `src/`.

## 4. `cells.py`, `issue_targeting.py`, `lane_intent.py`, `service.py` —
completed in correction 042423cd

The packet that first landed this vertical (§§1-3 above, commit
6b16b70) reached exactly this same point — `cells._activate_issue_
body`'s commit-time re-proof switched to `issue_dependency_readiness`
— and then **reverted the edit**, reasoning that
`tests/test_cells.py::
test_activate_admitted_issue_refuses_a_dependency_not_ready_issue`
(which directly sets `dependency_ready = 0` via raw SQL with **no
graph prerequisite edge** and asserted activation was REFUSED) could
not be edited to match because `tests/test_cells.py` was not in that
packet's owned-tests list, and treated the file-ownership grant for
`cells.py` ("readiness reads only") as optional because Design point
1's reader list did not name `cells._activate_issue_body` by name.

**Sol's review (correction 042423cd) rejected that reasoning.** The
old test encoded the exact split-brain bug this vertical exists to
remove: `queue.list_ranked`/`project_driver`/`cli._dispatch_idle_lead`/
`dashboard_sources`/`work_context` (§2) already ranked and selected
such an issue as READY, so a caller acting on their word would reach
`cells._activate_issue_body` and be refused anyway — durable-graph-said-
yes, column-gate-said-no, forever. Leaving `cells.py` on the column was
not a safe compatibility choice, it was leaving the actual defect in
place. The acceptance criterion is explicit that "the retired persisted
column must not remain a live writer or execution gate" for "every
scheduling and commit-time eligibility reader" — `cells.py` and
`issue_targeting.py` are commit-time eligibility readers by the
criterion's own words, not an optional extra.

This correction:

- Re-applied the `cells._activate_issue_body` switch (§2), and
  **rewrote the outdated test** to assert the CORRECT behavior instead
  of reverting the source: `test_activate_admitted_issue_refuses_a_
  dependency_not_ready_issue` became `test_activate_admitted_issue_
  ignores_a_stale_dependency_ready_column` (activation now SUCCEEDS on
  a stale `dependency_ready = 0` with no graph prerequisite), and a new
  companion `test_activate_admitted_issue_refuses_an_unmet_graph_
  prerequisite` was added (a real issue-to-issue `work_edges` edge
  refuses activation with zero writes even with `dependency_ready = 1`)
  — closing the exact gap the old test's existence had been hiding.
- Applied the identical switch to **both** `issue_targeting.py`
  predicates: `_prove_development_target` (the one Sol's finding cited
  by line number) and `target_harness_followup` (the harness-lane
  follow-up composition, reading the identical column the identical
  way one function down — not named by line in the finding, but
  unambiguously the same defect, in the same file, this vertical
  already owns). `tests/test_issue_targeting.py::
  test_followup_refuses_not_ready_or_cross_project_or_pending_decision`'s
  "not dependency-ready" case was rewritten the same way (a real
  prerequisite edge, column left at its ready default) rather than
  left encoding the old, now-incorrect refusal.
- Applied it to `lane_intent._runnable_issue` and `service.
  OrchestratorService._worker_states` (§2), neither of which needed a
  test rewrite (no existing test asserted the old column-gated
  behavior for `service.py`; `tests/test_lane_intent.py::
  test_observe_lane_no_cell_and_ready_issue_is_empty_runnable_with_
  top_priority` DID rely on the column to exclude a candidate and was
  rewritten to use a real prerequisite edge instead, with a new
  converse test — `test_observe_lane_runnable_issue_ignores_a_stale_
  dependency_ready_column` — added alongside it).
- Found and fixed one more instance of the SAME bug this correction's
  own changes newly exposed: `tests/test_cli.py::
  test_intake_poll_never_dispatches_a_held_or_ineligible_lane
  [dependency-blocked]` seeded a stale column with no graph
  prerequisite and asserted the Stop-hook idle boundary
  (`cli._dispatch_idle_lead`, already graph-derived from an earlier
  packet) dispatched NOTHING. Before this correction, that assertion
  passed only because `issue_targeting._prove_development_target`'s
  now-fixed column check silently vetoed the composition the graph had
  already selected — the split-brain stall, camouflaged as a passing
  test. `_seed_idle_dispatch` gained an `unmet_prerequisite` flag (a
  real `work_edges` edge) and the parametrize case now uses it,
  preserving the `"dependency-blocked"` test id's intent (something
  genuinely blocks the issue) while testing the true blocking
  mechanism. `cli.py`/`test_cli.py` are not in this correction's owned-
  file list; this was the minimum targeted edit to keep the suite
  honest, with no `ruff format` run on either file.

`_graph_selected_issue` (`cells.py`, unchanged) remains the stronger
final gate in `_activate_issue_body`, immediately after the now-fixed
readiness check — nothing about the stronger gate needed to change,
since it was already graph-derived.

## 5. What remains (the compatibility surface)

Updated by INFRA-349 correction b1fa03ad: the two remaining writers and
the one remaining outcome-deciding reader flagged below (mark_dependency_ready
/restore_readiness_after_requeue, and `_retry_handler`'s decision) are now
closed — see §3. What remains genuinely is read-only reporting only.

As of correction 042423cd, **every scheduling and commit-time
eligibility reader named by the acceptance criterion derives
readiness from the graph**: `queue.list_ranked`, `project_driver.
_ranked_runnable`/`replenishment_targets`, `cli._dispatch_idle_lead`,
`dashboard_sources.TaskProvider.idle_notes`, `work_context.
work_context` (§2, original packet), plus `cells._activate_issue_body`,
`issue_targeting._prove_development_target`, `issue_targeting.
target_harness_followup`, `lane_intent._runnable_issue`, and `service.
OrchestratorService._worker_states` (§2 addendum, this correction). The
`rg -n "dependency_ready" src/` proof below, and `tests/
test_dependency_ready_cutover.py::
test_no_execution_reader_or_writer_treats_the_column_as_authority`
(a durable static regression guard), both confirm this.

- **The column stays.** `admitted_issues.dependency_ready` is not dropped —
  no migration was needed or added (no backfill, no column removal; main's
  migration max stays 0108). It keeps its `NOT NULL DEFAULT 1` and is
  kept, per the design, "for historical readability."
- **`queue.mark_dependency_ready`/`restore_readiness_after_requeue`
  are gone (INFRA-349 correction b1fa03ad; see §3).** The only
  remaining WRITERS of the column are `admit_in`/`reactivate`, and
  both always write the literal schema default (`1`), never a
  computed decision — see the "Consequence to flag explicitly" bullet
  below, unchanged.
- **`remote/serve.py`'s `_retry_handler`** no longer makes any decision
  from the column at all — see §3 item 3. Retry applicability now comes
  from `QueueService.dependency_readiness` (the graph), so no command
  outcome anywhere depends on the historical value any more.
- **Read-only reporting/evidence surfaces** (never gate anything,
  correctly left alone): `cli.py`'s `queue-list` (`ORDER BY priority
  ASC, dependency_ready DESC, ...` is a DISPLAY sort tie-breaker over
  a widened, non-dispatch listing, and `_issue_payload` reports the
  column's raw value for operator visibility) and `_dispatch_idle_lead`'s
  own docstring cross-reference; `scheduler.Scheduler.plan`'s
  `PlannedAction.evidence["dependency_ready"]` (an audit annotation on
  an action already selected by `queue.list_ranked`'s graph-derived
  ranking, never itself a predicate); `domain.py`'s
  `AdmissionRequest.dependency_ready`/`QueuedIssue.dependency_ready`
  dataclass fields (the column's typed carrier, read by the reporting
  surfaces above); `followup_unwind.py` (explicitly leaves the column
  untouched when returning an issue to `queued`, never reads or
  branches on it); `residual_dispositions.py`'s `FollowUpSpec`
  docstring (describes `AdmissionRequest`'s own inert default, writes
  nothing); `lead_wakes.py`/`intent_revision.py` (docstring prose only,
  no live code reads the column in either file).
- **Consequence to flag explicitly (unchanged from the original
  packet):** since `admit_in`/`reactivate` write the schema default
  (`1`/ready) regardless of `request.dependency_ready`, every reader
  above that might have expected an admission-time `dependency_ready =
  0` gate now always sees `1` for anything admitted or reactivated —
  a grep of every `AdmissionRequest(...)` construction in `src/` found
  **zero** production call sites that ever pass
  `dependency_ready=False`, so this is a real behavior narrowing but,
  as far as `src/` is concerned, affects no live admission path today —
  only the out-of-band operational fixup (§3) and direct test/SQL
  manipulation ever produced a `0` row in the first place.

## 6. Tests

- `tests/test_project_work_graph.py::TestIssueDependencyReadiness` — direct
  unit coverage of the derivation itself: ready with no prerequisites,
  waiting-on an undone issue prerequisite (and recovery once it is `done`),
  a two-issue cycle, an unresolved prerequisite naming a missing node, and
  one test that seeds the column OPPOSITE the derived value to prove it is
  never consulted.
- `tests/test_queue.py::test_rank_is_priority_then_readiness_then_age` —
  rewritten to gate readiness on a real roadmap prerequisite edge instead
  of the `dependency_ready` admission flag (which no longer has any writer
  effect), with the column left at its opposite (`True`) value.
- `tests/test_queue.py` — `mark_dependency_ready`/
  `restore_readiness_after_requeue` fixtures updated to produce a
  genuinely not-ready row via a direct SQL clear (`_clear_dependency_ready`
  helper) instead of `admit(request(..., dependency_ready=False))`, since
  admission no longer honors that field; `test_reactivate_done_issue_when_linear_is_non_terminal`
  updated to expect the reactivated row's column at `True` (with the
  request's `dependency_ready=False` now proving it is ignored) and the
  journaled event payload updated to match.
- `tests/test_project_driver.py::test_runnable_excludes_a_graph_unresolved_prerequisite_and_recovers` —
  `batch_status.runnable` and `replenishment_targets` both exclude a
  queued issue with an unresolved issue-to-issue prerequisite (column set
  opposite) and both recover once the prerequisite reaches `done`.
- `tests/test_dashboard_sources.py::test_idle_notes_reports_dependency_blocked_from_the_graph` —
  split out of the old `dependency_ready`-parametrized case into its own
  test using a real roadmap prerequisite edge (column set opposite); the
  parametrize's other two cases (`operator-decision`, `capacity-limited`)
  are unchanged.
- `tests/test_work_context.py::test_work_context_assignment_dependency_ready_is_graph_derived` —
  an assignment's `dependency_ready`/`dependency_parked_reason` reflect a
  real issue-to-issue prerequisite edge (column set opposite) and update
  once the prerequisite is `done`; the pre-existing
  `test_work_context_reports_assignment_worktree_dependencies_capacity_and_corrections`
  gained an assertion on the new `dependency_parked_reason` key.
  `test_ready_backlog_...`/`test_graph_parked_issue_...` (INFRA-340) were
  re-verified unchanged — they exercise a *roadmap-alias* prerequisite,
  which `issue_dependency_readiness` deliberately does not cover (§1), so
  their existing `graph_snapshot`/`selected_issue_ids` narrowing in
  `work_context.py` (untouched) still does the work it always did.
- `tests/test_cli.py` — the original packet appended no test here. This
  correction had to: `test_intake_poll_never_dispatches_a_held_or_
  ineligible_lane[dependency-blocked]` was rewritten (see §4) once the
  `issue_targeting.py` fix made the split-brain it had been silently
  relying on go away.

No migration was added; `tests/test_db.py` was not touched (nothing to
pin).

**Correction 042423cd added:**

- `tests/test_dependency_ready_cutover.py` (new file) —
  `test_stale_dependency_ready_column_never_refuses_a_graph_ready_issue`
  and `test_ready_dependency_ready_column_never_admits_an_unmet_graph_
  prerequisite`: the two required end-to-end regressions, driving the
  REAL `issue_targeting.compose_issue_target` -> `acknowledge_target`
  target/ACK pair (which composes through the fixed `_prove_
  development_target` and activates through the fixed
  `cells._activate_issue_body`) against a real `Database` — a stale
  `dependency_ready = 0` with no prerequisite succeeds all the way to
  `in_development`, and `dependency_ready = 1` with a genuine unmet
  `work_edges` prerequisite refuses with a verified zero-write snapshot
  (events, `lead_assignments`, `worktree_leases`, `work_claims`,
  `admitted_issues.state` all unchanged). A third test,
  `test_no_execution_reader_or_writer_treats_the_column_as_authority`,
  is a durable static guard (not a one-time audit) asserting the
  specific column-gated `SELECT`/`if` shapes never reappear in
  `cells.py`, `issue_targeting.py`, `lane_intent.py`, or `service.py`.
- `tests/test_cells.py` — `test_activate_admitted_issue_refuses_a_
  dependency_not_ready_issue` renamed and rewritten to `test_activate_
  admitted_issue_ignores_a_stale_dependency_ready_column` (asserts
  SUCCESS now); new `test_activate_admitted_issue_refuses_an_unmet_
  graph_prerequisite` (a real issue-to-issue prerequisite refuses with
  zero writes, column left at `1`).
- `tests/test_issue_targeting.py` —
  `test_followup_refuses_not_ready_or_cross_project_or_pending_
  decision`'s "not dependency-ready" case rewritten to use a real
  prerequisite edge (`target_harness_followup`'s own predicate, not
  covered by the new cutover file's `compose_issue_target` path).
- `tests/test_lane_intent.py` —
  `test_observe_lane_no_cell_and_ready_issue_is_empty_runnable_with_
  top_priority` rewritten to exclude its blocked candidate via a real
  prerequisite edge instead of the column; new converse test
  `test_observe_lane_runnable_issue_ignores_a_stale_dependency_ready_
  column` (toggling only the column changes nothing).
- `tests/test_service.py` — two new tests exercising
  `OrchestratorService._worker_states` directly against a real
  `Database` (no prior coverage existed for this method):
  `test_worker_states_dependency_critical_ignores_a_stale_dependency_
  ready_column` and `test_worker_states_dependency_critical_derives_
  from_an_unmet_graph_prerequisite`.
- `tests/test_queue.py` — new
  `test_mark_dependency_ready_never_changes_list_ranked`: `list_ranked`
  produces the identical ranked order whether or not
  `mark_dependency_ready` has run, proving the writer decides nothing.

**Correction b1fa03ad (this correction) added/changed:**

- `tests/test_queue.py` — every `mark_dependency_ready`/
  `restore_readiness_after_requeue`-specific test is replaced (those
  methods no longer exist): a removal-proof
  (`test_mark_dependency_ready_and_restore_readiness_after_requeue_are_removed`),
  and direct unit coverage of the new `QueueService.dependency_readiness`
  read-only convenience — ignoring a cleared historical column,
  reporting a genuine unresolved roadmap prerequisite regardless of the
  column, the requeue/pause-hold scenario that used to trigger the
  repair (now proven to read the graph and touch nothing), the
  newly-admitted-dependency-gate scenario (same), and project scoping.
  Every new test also asserts zero `issue.dependency_ready` events and
  an unchanged column.
- `tests/test_post_merge.py` — the `_clear_ready` docstring and every
  `dependency_ready is True` assertion after a `merge.advanced` release
  (self-host and non-self-host paths alike) are rewritten to `is False`
  (or, for tests that already expected `False`, left as-is): the column
  is proven UNCHANGED by every `_advance_successor` path, while
  `merge.advanced` is still proven to journal exactly once, restart-safe.
- `tests/remote/test_serve.py` (new file) — direct unit coverage of
  `_retry_handler` against a real `QueueService`/`Database` (no
  existing `tests/remote/*.py` file covered it): requeuing a
  blocked/paused issue; a queued, graph-ready issue succeeding
  idempotently with the column left exactly as seeded (parametrized
  over both column values); a queued issue with a genuine graph
  prerequisite refusing with `retry_not_applicable` regardless of the
  column (parametrized the same way); a non-retryable state refusing;
  and a combined guard that no path journals `issue.dependency_ready`.
- `tests/test_dependency_ready_cutover.py` — new
  `test_only_documented_compatibility_sites_still_read_the_historical_column`:
  a durable static guard scanning every `src/hermes_orchestrator/**/*.py`
  file for the removed writer names and the removed event string (both
  must be absent everywhere), confirming the only two remaining column
  writes (`admit_in`'s `INSERT`, `reactivate`'s `UPDATE`) are unchanged
  literal-schema-default writes, and confirming the two remaining
  SELECT-side readers (`cli.py`'s `_issue_payload`, `scheduler.py`'s
  `PlannedAction` evidence annotation) never gate an `if`/`WHERE` on
  the column.

## 7. Verification

Host-wide `pgrep -f '[p]ytest tests/'` was confirmed clear before each
run below (original packet, commit 6b16b70):

```
.venv/bin/python -m pytest tests/test_queue.py tests/test_project_driver.py \
  tests/test_dashboard_sources.py tests/test_work_context.py \
  tests/test_scheduler.py tests/test_project_work_graph.py tests/test_cells.py \
  tests/test_db.py tests/test_lead_intake.py tests/test_intent_revision.py \
  -q -p no:cacheprovider \
  --deselect tests/test_dashboard_sources.py::test_work_graph_fact_edges_mark_prerequisite_release
# 676 passed, 1 deselected in ~41s -- EXIT=0

.venv/bin/python -m pytest tests/test_cli.py -k "queue or dispatch or work_context or dependency" \
  -q -p no:cacheprovider
# 58 passed, 503 deselected in ~7s -- EXIT=0

.venv/bin/ruff check <every touched .py file>
# All checks passed!
```

The deselected `test_work_graph_fact_edges_mark_prerequisite_release`
failure is pre-existing, unrelated to `dependency_ready` (it asserts on
`_work_graph_fact_or_missing`'s edge/eligibility reporting for a
packet-to-roadmap prerequisite).

**Correction 042423cd's own verification** (host-wide `pgrep -f
'[p]ytest tests/'` confirmed clear before each run):

```
.venv/bin/python -m pytest tests/test_dependency_ready_cutover.py tests/test_cells.py \
  tests/test_issue_targeting.py tests/test_lane_intent.py tests/test_service.py \
  tests/test_queue.py tests/test_project_work_graph.py tests/test_scheduler.py \
  tests/test_project_driver.py tests/test_work_context.py -q -p no:cacheprovider
# 609 passed -- EXIT=0

.venv/bin/python -m pytest tests/test_cli.py -k "queue or dispatch or work_context or dependency" \
  -q -p no:cacheprovider
# 58 passed, 504 deselected -- EXIT=0

.venv/bin/python -m pytest tests/test_dashboard_sources.py -q -p no:cacheprovider \
  --deselect tests/test_dashboard_sources.py::test_work_graph_fact_edges_mark_prerequisite_release
# 67 passed, 1 deselected -- EXIT=0

.venv/bin/ruff check <every touched .py file, including tests/test_cli.py>
# All checks passed!

git diff --check
# (no output -- clean)

rg -n "dependency_ready" src/
# see §5 for the full classified listing
```

**Pre-existing, out-of-scope failures found and NOT fixed** (all
reproduce identically in isolation, in files this correction does not
own, and none touch `dependency_ready`/graph readiness):
`tests/test_completion_barrier.py` (5 tests, `same_scope` disposition
checks), `tests/test_intent_continuity.py::
test_september_13_stale_goal_sequence_cannot_resume_superseded_work`
(a `children.completed` control-operation refresh assertion), and
`tests/test_merger_turns.py::
test_issue_scoped_retry_loads_a_not_loaded_thread_before_proving_idle`
(a merger-thread idle-status sequencing assertion). Separately,
`tests/test_post_merge.py` has 7 pre-existing failures (all
`queue.get(...).dependency_ready is False` assertions) that ARE about
this column, but predate this correction: `queue.admit_in`/
`reactivate` stopped honoring `request.dependency_ready` in the
ORIGINAL packet (commit 6b16b70, §3), and `tests/test_post_merge.py`
(not in either packet's file ownership) was never updated to match.
None of these eight files were touched by this correction (confirmed
via `git diff --stat`), and none are in its owned-file list.
