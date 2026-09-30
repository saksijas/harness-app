# INFRA-508 candidate notes (review contract statements)

Per `docs/review-contract.md` section 1, for the one changed operation:
the operator-configurable ceiling on how many merges may sit with
unresolved post-merge CI before the window defers the next approved
verdict.

## 1. Entry point

The real production callers that read the ceiling, unchanged by this
candidate:

- `ReviewService._settle_proven`'s merge path (`reviews.py`, the
  `if not self._window.has_capacity(record.project_key):` gate ahead of
  the GitHub merge call) -- the ordinary single-review merge.
- `AggregatePrCoordinator` land (`reviews.py`, the analogous
  `if not self._window.has_capacity(project_key):` gate before
  `aggregate-pr land`'s merge boundary).

Both read the SAME `CiWindow` instance, constructed once by
`merge_flow.build_merge_flow` with
`max_unresolved=settings.policy.max_unresolved_ci_merges`. The
configuration entry point is `config.load_settings`, which validates
`config/policies.yaml` against `config.PolicyConfig`.

## 2. State change and side effects

None introduced. This candidate widens a Pydantic field's type
(`Literal[2]` -> `int` with `ge=1`) and raises the live default
(`config/policies.yaml`: `2` -> `8`). The merge-window mechanism itself
(`CiWindow.has_capacity`, `unresolved_items`, the ledger rows it reads)
is untouched -- no new table, column, event, or external call.

## 3. Identity and revision checks

Unaffected. `has_capacity` still compares the exact count of
`unresolved_items(project_key)` (rows keyed by `project_key` +
`merge_sha` in `ci_merge_ledger`) against `self._max_unresolved`; that
comparison's shape is unchanged, only the ceiling value an operator may
configure.

## 4. Retry and recovery

Unaffected. `has_capacity` is a pure read; nothing about replay,
crash-window recovery, or competing-mutation handling in `ci_window.py`
or `reviews.py` was touched.

## 5. Refusal behavior

Unaffected. The typed refusal reasons (`"unresolved merge window is
full"` / `"the unresolved merge window is full; rerun \`aggregate-pr
land\`..."`, both zero-write) are byte-for-byte the same strings, at the
same call sites, gated by the same predicate -- only the number of
concurrently-unresolved merges required to trigger them has changed
(from a fixed, un-raisable 2 to an operator-configured value, live: 8).
The NEW refusal surface this candidate adds is at config load time:
`max_unresolved_ci_merges: 0` (or negative) now fails Pydantic
validation with zero effect on any other state, which is exactly the
supported way to reject a bad value (see `test_max_unresolved_ci_merges_
rejects_non_positive_values`).

## Applicable cases (section 2)

| Case | Status |
| --- | --- |
| Normal success | Covered -- `test_raised_cap_keeps_merging_past_the_old_hard_coded_window` (`tests/test_merger_turns.py`): with the cap raised to 8, three still-CI-unresolved merges do not stop a fourth approved verdict from merging immediately through the real production entry point (`MergerTurnService.submit_review`). |
| Duplicate or replay | Skipped -- no new durable identity or write path; the pre-existing replay coverage (`test_full_window_keeps_the_approved_wake_waiting_and_redrives_it`) is untouched by this diff and still exercises the window-full wait/re-drive at whatever cap is configured. |
| Stale input | Covered, narrowly -- `test_max_unresolved_ci_merges_rejects_non_positive_values` (0 and -1 both refused at config load, zero writes). |
| Interrupted external action | Skipped -- no external effect boundary was touched. |
| Competing mutation | Skipped -- the CAS/claim mechanics in `ci_window.py` are unmodified. |
| Follow-on lifecycle transition | Skipped -- `resume_graph_blocked_settlements` and the window's own reopening (`has_capacity` after a resolution) are unmodified and already covered by the untouched existing suite. |

## Existing-pattern search (section 5)

No new mechanism was added -- this candidate widens an existing
Pydantic `Field` constraint (`Literal[2]` -> `Field(default=2, ge=1)`),
the same shape `resource_sample_freshness_minutes`, `channel_retention_
hours`, and several other `PolicyConfig` fields already use in this
same file. Nothing new to search for.

## Caveat for the operator

`config/policies.yaml` in this candidate's worktree is now
`max_unresolved_ci_merges: 8`. That value only takes effect for a
deployment once this candidate's checkout is the one running -- the
operator must confirm the LIVE orchestrator checkout's own
`config/policies.yaml` is bumped to at least 8 (or whatever value is
intended) once this candidate activates; merging code alone does not
retroactively rewrite an already-running checkout's config file.
