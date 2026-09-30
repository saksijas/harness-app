# INFRA-480 candidate notes

Diagnosis: docs/infra-480-diagnosis.md.

## Change

- `merge.py`: new `AggregatePrCoordinator._resolve_unlanded_intent_in` is the
  ONE spelling of "live head != intended head: clear the intent; report
  `intent_cleared` (live == prior) or `intent_superseded` naming the clearing
  command". Both `reconcile` (aggregate) and `_reconcile_repair` (CI-repair
  custody) call it; the repair call keeps its `custody_id`-scoped WHERE. The
  repair path no longer returns `head_drift`, so `CiRepairCustody.abandon`
  (which refuses a live intent) is accepted afterwards.
- `moved_branch_next_step` gains the `CUSTODY_REPAIR` case (restore the branch
  to the tracked head then `aggregate-pr prepare` again, or `ci-repair-abandon
  --pr N` then `ci-repair-begin` once the live head is reviewed). It never
  names `aggregate-pr redesignate` for a custody row, which does not apply.
- `cli.py`: `aggregate-pr integrate` human output for `already_contained` now
  says the membership was recorded (position, revision, nothing needed
  pushing); `already_stacked` keeps its old text.
- `docs/infra-288-stacked-candidates.md`: the reconcile rule's third bullet
  now describes supersede (and the one remaining `head_drift`: a pending
  exclusion rebuild, which names its `aggregate-pr exclude` replay).
- Push-path `AggregateLeaseLost` remedy: already fixed on main by INFRA-479
  (8f33f4b3) via `_moved_branch_next_step`; this candidate only pins it with
  an assertion in the push-path test.

No schema, no new state, no custody-semantics change. `head_drift` stays in
the CLI's non-zero set because the exclusion path still uses it.

## Tests (real git in temp dirs)

- `tests/test_merge.py::test_repair_reconcile_supersedes_a_drifted_intent_so_abandon_succeeds`
  -- moves the repair branch on a real bare remote; reconcile supersedes,
  only intent columns change, second reconcile is `no_intent`, and
  `CiRepairCustody.abandon` succeeds. Fails without the fix (`head_drift`).
- `tests/test_aggregate_integrate.py::test_already_contained_human_output_says_membership_was_recorded`
  -- non-`--json` integrate. Fails without the fix ("already stacked").
- `test_a_push_that_landed_then_was_built_on_records_the_contained_member`
  was refactored onto a shared helper that also asserts the push-path refusal
  names "otherwise restore the branch to the tracked head" (passes on main
  too: a regression pin, not a new behaviour).

Runs (lock wrapper):
- test_aggregate_integrate, test_aggregate_exclude,
  test_aggregate_integration_open, test_ci_repair_custody, test_merge,
  test_cli: 1075 passed, 2 failed -- the two known test_cli failures
  (title_only_suffix_change, genuine_mismatch_after_partial_settlement).
- test_aggregate_land, test_ci_settlement, test_merger_turns,
  test_stacked_candidates, test_reviews: 501 passed, 1 failed --
  `test_merger_turns.py::test_issue_scoped_retry_loads_a_not_loaded_thread_before_proving_idle`,
  on the standing pre-existing list (fable_ready wake assertion, unrelated).

`ruff check` clean on every changed .py file; no file was ruff-formatted.
