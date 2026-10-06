# INFRA-543 candidate notes: `explain issue` and `board`

Parent: INFRA-542. In seven days agents read `state.db` with raw `sqlite3`
4,709 times. This slice gives them two read-only commands to use instead.

**Read-only.** Neither command changes lifecycle state, runs a migration or
has any external effect. Both open `<state-dir>/state.db` with
`mode=ro`. They refuse with exit 1 when the file is missing or when its
schema generation differs from `bundled_migration_max()`. Every read goes
through the same `_ReadOnlyDashboardDatabase` wrapper that `orientation`
uses. `test_board_and_explain_never_write` pins this: the per-table row
counts and the sha256 of every `state.db*` file are identical before and
after running both commands, in text and JSON form.

## What shipped

- `src/hermes_orchestrator/explain.py` (new). Pure read functions that return
  frozen dataclasses:
  - `load_project_facts`
  - `explain_issue`
  - `build_board`
  - `project_keys`
  - `issue_project`
  - `derive_next`, which both commands share
  - `render_issue` and `render_board`, the text renderers
- `src/hermes_orchestrator/cli.py`:
  - Two new parsers: `explain issue <id> [--json]` and
    `board [--project P] [--json]`.
  - One handler, `_explain_or_board`, dispatched before settings load, the
    same way `orientation` is.
- `tests/test_explain.py` (new, 20 tests). One real migrated fixture holds an
  issue for every lifecycle stage and every stuck shape, each with distinct
  linked identities. The tests drive `cli.main` directly. They cover:
  - the stage, reason and command for each issue
  - the board sections
  - the output staying under 40 lines and ending in `Next:`
  - the zero-writes proof
  - a query-count test showing no N+1
  - a test that every emitted `Next:` command parses against today's
    argparse, including its flags

| Fixture | Shape | Stage | Next |
|---|---|---|---|
| DEMO-1 | queued, no prerequisites | queued_ready | none; the daemon dispatches it |
| DEMO-2 | queued, prerequisite `issue:DEMO-1` | queued_not_ready | `explain issue DEMO-1` |
| DEMO-3 | in_development, active claim on cell-dev (max-a) | claimed | `candidate submit DEMO-3` |
| DEMO-4 | review, pending CANDIDATE_READY wake, published PR #44 | in_review | none |
| DEMO-10 | review approved, settlement recorded | in_review | none; approved reviews are Merger-only to settle |
| DEMO-5 | done, merged under 24h ago, settled, CI resolved | merged (board) / done | none |
| DEMO-6 | admission blocked | blocked | none |
| DEMO-7 | **stuck:** claim on a cell with an open `account_switch.begun` | blocked | `account-switch resume --switch-id …` |
| DEMO-8 | **stuck:** merged and settled, harness claim still open, no disposition | blocked | `completion-dispose DEMO-8 --project demo --disposition <…> --decided-by <name>` |
| DEMO-9 | **stuck:** review reconciliation_required, settlement failed | blocked | `merge-reconcile … --resolve` |
| DEMO-12 | claimed; review corrections_required; one acked correction on the lease branch (a resolved one and a foreign-branch one are ignored) | claimed | `candidate submit DEMO-12 --correction <id>` |
| DEMO-13 | claimed; two unresolved corrections | claimed | `candidate submit DEMO-13 --correction <correction_id>` |
| DEMO-14 | in_development; corrections_required on sha A; newer candidate B with a delivered wake; correction resolved | in_review (B) | none |
| DEMO-11 | done, merged 3 days ago | not on the board | none |

## Read sources per field

| Field | Source |
|---|---|
| admission state, priority | `admitted_issues` |
| graph node, prerequisites, ready/eligible, parked reason, project pause | `scheduler.graph_snapshot` (one call per project; SAVEPOINT only, so safe on a read-only connection) |
| claim | `work_claims` where `state='active'` |
| owning seat (role, account, session, busy) | `project_cells` where `state='active'`, joined in Python to the active claims |
| worktree / lease | `worktree_leases` where `state != 'reclaimed'` |
| open wakes | `wake_deliveries` where state is not `completed` or `rejected`. A state in `PENDING_CANDIDATE_WAKE_STATES` (pending/claimed/delivered/admitted -- the same set `project_driver.batch_status` counts as pending) reads "awaiting merger verdict"; any other non-terminal state (`deferred`, `stalled`, `review_held`, `publication_refused`) is named directly, e.g. "wake publication_refused". |
| open packets | `lead_assignments` (live states) and `subagent_packets` (open states) |
| candidate shas | the lease's `submitted_candidate_sha`, plus wake `candidate_sha`, plus review `reviewed_sha`, deduplicated |
| PR (harness-owned only) | `candidate_pull_requests` whose `head_sha` is one of the issue's candidate shas. Only Harness publications are recorded here, so a foreign PR never appears. |
| review verdicts | `reviews`, all rows for the issue; the latest drives `Next:` |
| unresolved corrections | `lead_corrections` in `lead_outbox.UNRESOLVED_CORRECTION_STATES` (pending, acknowledged), one query per project, narrowed to the lease branch. This is the same set `active_correction_ids_in` binds `candidate submit` against. |
| settlement | `merge_settlements` (`settlement_id == review_id`) |
| CI ledger | `ci_merge_ledger` rows whose `merge_sha` is a merged review's `merge_sha`. Read directly, because `CiWindow` requires a CI status port. |
| fences: account switch | `account_switch.open_switch_identity_in`, once per active cell and once per claim cell |
| fences: project pause | `WorkGraph.pause` from the same graph snapshot |
| projection drift | `terminal_ownership.projection_drift_issues` (one call per project) |
| undispositioned residuals | `residual_completion.observe_residuals` plus `completion_barrier.evaluate_barrier_in` -- the SAME pure classifier `CompletionBarrier.check_in` uses (latest applied disposition via `ResidualDispositionStore.latest_applied`, coverage binding, then resolution), so `explain` never runs a second, possibly-disagreeing Done/residual decision |

The board issues a fixed set of queries per project: one graph snapshot and
one query per table above. `test_board_is_a_fixed_number_of_queries` adds 20
queued issues and asserts that the SQL statement count does not change.

## `Next:` derivation (`derive_next`, first match wins)

| # | Condition | Stage | Command |
|---|---|---|---|
| 1 | no admission row | not_admitted | none |
| 2 | open account-switch fence on the issue's cell | blocked | `account-switch resume --switch-id <id>` |
| 3 | project paused and issue queued | blocked | none |
| 4 | latest review `reconciliation_required`, or its settlement `failed` and not `revoked_for_rework:` | blocked ("settlement failed after merge attempt") | `merge-reconcile --project P --issue I --event E --pr N --resolve` |
| 5 | admission `done` | done | none |
| 6 | admission `qa` / `post_merge_acceptance` | merged | none |
| 7 | merged review, residuals blocking, no disposition | blocked | `completion-dispose I --project P --disposition <same_scope\|new_scope\|obsolete> --decided-by <name>` |
| 8 | merged review, projection drift | merged | none; the daemon converges it |
| 9 | merged review, CI ledger pending or unresolved, or settlement still `merged` | merged | `ci-settle --project P` |
| 10 | merged review, otherwise | merged | none |
| 11 | admission `blocked` / `paused` | blocked | none (reason from the parked reason) |
| 11a | an open CANDIDATE_READY wake whose candidate sha is not the latest review's `reviewed_sha` (an older verdict is history), whatever the admission row says | in_review | none; the merger owns it |
| 12 | latest review `approved` | in_review | none; the reason names the review id ("approved; the Merger/daemon settles it (merge-settle --review <id> is Merger-only)") -- `explain` never prints a command that performs the merge |
| 13 | latest review `blocked` | blocked | none |
| 14 | admission `review` with an open CANDIDATE_READY wake | in_review | none; the merger owns it |
| 14b | admission `review` with no wake and no live verdict | blocked | none |
| 15 | `in_development` with an active claim and one unresolved correction on the lease branch | claimed (the reason names the correction) | `candidate submit I --correction <id>` |
| 15a | the same, with several unresolved corrections | claimed (the reason lists them) | `candidate submit I --correction <correction_id>`; the lead picks, `explain` never does |
| 15c | `in_development` with an active claim and no unresolved correction | claimed | `candidate submit I` |
| 15b | `in_development` with no claim | blocked | none |
| 16 | `queued`, dependency not ready | queued_not_ready | `explain issue <first issue prerequisite>` |
| 16b | `queued`, ready | queued_ready | none; the daemon dispatches it |
| 17 | anything else | blocked | none |

"none" is printed as `Next: no supported command; ask the Coordinator`.
Every command is built with `command_names.render`. The test suite parses
each command against the real parsers (`cli._parser()` and
`account_switch._build_arg_parser()`), flags included, so a command that
does not exist fails the tests.

## Review correction f2ce4221dc40435f946cb9d29c17febe

Three fixes on top of the initial slice, all read-only, none changing
`CompletionBarrier.check_in`'s writes or result:

- **One shared Done/residual decision.** `check_in`'s pure classification
  (latest applied disposition, coverage binding, resolution) was split out
  into `completion_barrier.evaluate_barrier_in`, a function that writes
  nothing. `check_in` now calls it and keeps its own event append; `explain`
  calls the SAME function instead of running its own newest-disposition
  query, so the two surfaces can never disagree about Done/residual state.
- **One definition of a pending candidate wake.** `project_driver`'s
  `PENDING_CANDIDATE_WAKE_STATES` (pending/claimed/delivered/admitted) is now
  the single source both `batch_status.pending_candidates` and `explain`'s
  wake reason count against. The non-existent `'superseded'` exclusion was
  dropped, and any other non-terminal wake state (`deferred`, `stalled`,
  `review_held`, `publication_refused`) is reported by its own name rather
  than folded into "awaiting merger verdict".
- **Never print a merge-performing command.** An approved, unsettled review
  no longer emits `merge-settle --review <id>` as the `Next:` command
  (`merge-settle` executes the merge, and the Merger is the sole merge
  authority). The command is `None`; the reason names the review id and
  states settlement is Merger-only.

## Deferred and caveats

- Residuals are observed per issue, and only for issues that have a merged
  review and are not yet `done`, `qa` or `post_merge_acceptance`.
  `observe_residuals` has no batch form. This is the only per-issue read,
  and it is bounded by the number of merged-but-unfinished issues.
- Seats cover active cells only, plus the claim holders. Stopped cells
  that still hold a claim show `seat=none`.
- The `completion-dispose` command keeps `<…>` placeholders: the
  disposition and the decider are Coordinator decisions and cannot be
  derived.
- `queue-add` is never suggested, because it requires an operator
  instruction.
- Not shown: `control_operations`, seat packets, decision inbox,
  reviewer-seat and QA detail, and foreign (non-Harness) PRs.
- There is no registry, refusal contract or role card, as the brief
  requires.
- The project has no configured type checker. `explain.py` was checked
  one-off with `uv run --with mypy mypy --strict --follow-imports=silent`,
  which reported no issues.
