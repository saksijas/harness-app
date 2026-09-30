# INFRA-470 candidate notes

The evidence and root cause are in `docs/infra-470-diagnosis.md`.

In short: 11 `acknowledged` `ci_failure` corrections on 10 `done`
pr2-reboot issues. The ticket named 7 issues. Both Done writers
(`QueueStore.complete` and the transition-to-DONE used by
`linear_reconcile`) settle an issue's rework packets and claims. Neither
writer touches the correction row itself, and no later writer can reach
that row. INFRA-454 covers none of the 11.

## What changed

One step was added to the existing `ci-settle` pass
(`CiSettlementTick.tick_project`). The daemon runs the same tick. The
step calls the new `ReviewService.retire_terminal_issue_ci_corrections`
and runs before the INFRA-446 reclassification loop. That ordering means
1ALL-3316 stops being refused `escalation_not_restorable` on every tick.

This change adds no command, table, state, event type or daemon step.

`CiSettlementReport` has two new fields:
- `retired_corrections`
- `correction_holds`

The `ci-settle` human line prints both. `--json` carries them through
`dataclasses.asdict`.

## Per-operation contract

- **Entry point.** `hermes-orchestrator ci-settle --project <key>`
  (`command_names`), or the daemon's CI settlement tick.
- **Selection.** A correction is selected when all of these hold:
  - it is a `lead_corrections` row with `source = 'ci_failure'`, in
    `pending` or `acknowledged`;
  - its issue is `done` in the same project;
  - the issue has a `review.ci_escalated` event.

  `escalate_ci_failure_in` is the only writer of `ci_failure`
  corrections, and it always journals that event.
- **Authority.** Two durable facts, both read under the write lock:
  - The issue is `done`. An operator Done, a Linear Done, or a merge
    already made that decision.
  - No merge that escalated the issue still has a `failed` ledger row. A
    newer integration head superseded the failure (`corrected` with
    `successful_successor`, the live shape of all 11), or the ordinary
    repair path resolved it.
- **State change.** One transaction per correction:
  1. If the correction still has an active replacement reservation,
     `release_correction_reservation_in` releases it
     (`lead_correction.reservation_released`). No replacement can land for
     a done issue.
  2. `resolve_correction_by_recovery_in` compare-and-sets the row to
     `resolved`, with:
     - `resolution_reason = 'issue_terminal'`;
     - `corrective_merge_sha` = the escalated merge;
     - `custody_id = 'issue-terminal:<merge>'`.

     That call journals exactly one `lead_correction.resolved` event and
     settles the rework packet if one is still `planned`.

  The review stays `qa_rejected` and the issue stays `done`. The ledger
  row, the wake and the Linear state are not touched, and no rework is
  planned.
- **Identity.** Exact `correction_id`, plus the row's own
  `(project, issue, branch, reviewed_sha, payload digest)`, which the
  recovery function re-proves. The merge named in the event is the
  escalation whose `reviewed_sha` equals the correction's. If none
  matches, it is the issue's newest escalation.
- **Retry.** A resolved row is no longer selected, so a replay writes
  zero events. A reopened issue (not `done`) is never selected.
- **Refusal / hold.** Every hold writes nothing. Each code has a clearing
  path:
  - `ci_failure_current`: a merge that escalated the issue is still
    `failed`. It clears itself: `reconcile_at_intake` on the same tick
    supersedes the row once a newer head lands, and the next pass retires
    the correction. Any existing path that moves that ledger row out of
    `failed` clears it the same way.
  - `competing_mutation`: another writer changed the row or its
    reservation first. The next pass re-reads it.

  Per the INFRA-446 pattern, a failure raised by the step itself is
  caught, printed, and never stops the tick.

## Decisions (operator)

1. **Active reservations are released, not treated as holds.** Four of
   the 11 have one:
   - 1ALL-3005 (9875b8a2), 1ALL-3358 (37261437) and 1ALL-3360 (31a87a26)
     were never submitted.
   - 1ALL-3208 (a85f7eb5) was registered, then reopened by the operator.

   `resolve_correction_by_recovery_in` refuses while a reservation is
   active (INFRA-375 40365d03), so it does not race Fable work in flight.
   On a `done` issue, that in-flight work cannot land. If the replacement
   registers first, the row is `resolved` and is not selected here. If
   this pass wins, the replacement's own
   `prove_correction_binding`/`retire_correction_in` refuses
   `correction_not_active` with zero writes.

   The alternative was to hold on the reservation and require
   `candidate-withdraw`. That would add a fail-closed state whose clearing
   command expects a candidate that no longer has an issue to submit
   against. **Recommendation: release** (implemented).
2. **The escalated wake is left `escalated`.** The ticket body says to
   retire it with the correction. That was not done, for three reasons:
   - On the live database, every correction resolved through the ordinary
     handoff also leaves its wake `escalated` (1ALL-3355, 3434, 3032,
     3469), so `escalated` is already the settled end state.
   - Only two paths read an `escalated` wake. `ci_repair_custody.begin`
     reads it only when the ledger row is `failed`. INFRA-375's recovery
     requires an `in_development` issue.
   - Retiring the wake here would add a second convention that nothing
     reads.
3. **`pending` corrections are included, not only `acknowledged`.** The
   reason is the same. A `pending` one also holds INFRA-322's finalizer
   (`_pending_correction`) forever on a done issue. Live count: 0.

## Live dry-run (backup copy only)

The method was run on a scratch copy of the read-only backup through
`ReviewService.retire_terminal_issue_ci_corrections`. No command ran
against the live file. Results:

- It retires exactly the 11 rows (2115f51c, b049abb8, 265134eb,
  0eff2cd2, 057405c5, 678dcc3c, 3d6a3850, e32000f0, 61408071, f400610d,
  cec90cba).
- It holds nothing.
- It journals 15 events: 11 `lead_correction.resolved` and 4
  `lead_correction.reservation_released`.
- It leaves 1ALL-3538 and 1ALL-3567 `acknowledged`.
- The replay writes 0 events.

## Tests

Each test is built from the live shape: a genuine preview-job failure
(`Update Platform Preview Deployment … failed`), escalated,
`acknowledged`, the ledger superseded by a `successful_successor`, and
the issue completed by the operator through `QueueStore.complete`.

`tests/test_ci_settlement.py`:
- `test_a_done_issues_acknowledged_ci_correction_retires_issue_terminal`:
  the reserved-but-never-submitted case (1ALL-3358/3360). It checks the
  resolved row, one `issue_terminal` event, the released reservation,
  that the review, issue and ledger are unchanged, and that the replay
  writes zero events.
- `test_a_ci_correction_on_an_in_development_issue_is_untouched`: the
  1ALL-3538/3567 shape. Zero events.
- `test_a_done_issue_whose_ci_failure_is_still_current_keeps_its_correction`:
  the ledger row is still `failed`, so the correction is held
  `ci_failure_current` with zero correction events. After supersession,
  the next pass retires it.

`tests/test_cli.py`:
- `test_ci_settle_retires_a_done_issues_acknowledged_ci_failure_correction`:
  runs through the real `ci-settle` entry point on the production-shaped
  merge flow, with the wake `escalated` through
  `mark_ci_repair_escalated_in`. The replay leaves the ledger, wakes,
  reviews, corrections and event count unchanged.

Before the fix (source reverse-applied), 4 of the 4 new tests fail:

- The two positive tests (the ci_settlement one and the CLI one) fail
  with `'acknowledged' == 'resolved'`.
- The in_development guard test and the `ci_failure_current` test fail
  only on the new report fields. Their state assertions come first and
  pass, because they pin behaviour that already existed: a correction on
  an `in_development` issue, or one with a still-`failed` row, must not
  move.

## Suite results

Run through the heavy lock wrapper.

**Branch at 4cf4e8e7.** The run covered every suite that references the
CI settlement tick or report, plus `tests/test_cli.py`:
`tests/integration/test_deferred_wake_redrive.py`, `test_ci_settlement`,
`test_ci_window`, `test_codex_merger`, `test_development_cap_hold`,
`test_merge_flow_routing`, `test_merger_session`, `test_reviews`,
`test_same_sha_retry`, `test_stacked_candidates` and `test_cli`.

Result: 1582 passed, 4 failed. None of the failures is new:
- The two known `test_cli` failures:
  - `..._title_only_suffix_change`
  - `..._genuine_mismatch_after_partial_settlement`
- Two that fail identically on a clean `origin/main` worktree
  (`b791b75d`, since removed):
  - `test_codex_merger.py::test_ponytail_guard_binds_nowhere_but_the_managed_sol_boundary`
    (`claude.py` imports `codex_ponytail_guard`)
  - `test_same_sha_retry.py::test_attested_administrative_condition_recovers_the_exact_legacy_shape`
    (`'completed' == 'pending'`)

**After merging `origin/main` (`b791b75d`, which touched `cli.py` and
`test_cli.py`).** `test_ci_settlement` + `test_cli`: 822 passed, and only
the same two known `test_cli` failures.

`ruff check` passes on every changed `.py` file. No existing file was
reformatted.
