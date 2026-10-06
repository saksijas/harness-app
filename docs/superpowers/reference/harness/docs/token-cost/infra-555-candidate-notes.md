# INFRA-555 candidate notes

Token S3: per-task cost telemetry in the daily census, the direct-change
slice of the INFRA-552 token-baseline methodology. Extends the operator's
read-only reconnaissance script
(`~/.local/share/hermes-orchestrator/operator-tools/token-baseline.py`,
67 lines, NOT tracked in this repo -- read but never edited, per the
issue's constraint) into a tracked, tested module and CLI.

## What changed

* `src/hermes_orchestrator/token_census.py` (new): the tested library.
  `scan_transcript_turns` re-parses a transcript into one `Turn` per
  deduped assistant usage line (per-`requestId` dedup, same rule
  `baseline_scorecard.scan_usage` uses for its whole-file totals, but
  kept at turn granularity here -- cache-write-cause classification and
  context-size percentiles both need a timestamp and cache breakdown
  per turn, not just a file sum). `classify_cache_write` buckets each
  cache-write turn into one of the parent methodology's five causes
  (`incremental`, `full_rewrite_after_ttl`, `prefix_invalidation`,
  `compaction`, `large_addition`) from the gap since the previous turn
  and how the context/cache-read/write sizes moved -- see that
  function's docstring for the exact rule and "Caveats" below for what
  it cannot know for certain. `resolve_project` maps a transcript's
  encoded `projects/<cwd>/...` directory to a project alias via the
  longest matching `repo_path` basename from `config/projects.yaml`.
  `merged_candidates_by_project` joins merged candidates per project
  from `control_operations` rows with `kind = 'review.settled'` and
  `result_json.outcome == 'merged'`, over a read-only (`mode=ro` URI)
  SQLite connection. `build_census`/`render_markdown` assemble the
  weighted-cost-by-(project, role) table, children's cost share, the
  cache-write-cause share table, and context-size p50/p90 into the
  markdown file.
* `operator-tools/token-census.py` (new): a thin CLI wrapper (argparse:
  `--days`, `--out`, `--claude-home`, `--db`, `--projects-config`,
  `--seat-map`) that defers all accounting to the library module above.
* `tests/test_token_census.py` (new, 27 tests): unit tests for
  `percentile`, `classify_seat`, every branch of
  `classify_cache_write`, `resolve_project`/`load_project_repo_names`,
  and `merged_candidates_by_project` against a real migrated temp state
  db (built through `ControlOperations.record`, then read back over a
  `mode=ro` connection -- proving the read-only join works against the
  actual schema, not a mock); an end-to-end `build_census`/
  `render_markdown` fixture with a parent (coordinator) transcript and
  a child (sub-agent) transcript whose second turn arrives 400 seconds
  (>5 minutes) after the first with a near-full cache rewrite, matching
  the acceptance criteria's named scenario; and a `run_census`
  integration test that writes the actual markdown file.

## Why `review.settled`, not `ci_merge_ledger`

`ci_merge_ledger` (migration `0007_ci_merge_ledger.sql`) is, by its own
docstring, a "durable ledger of merged candidates whose CircleCI outcome
is **not yet resolved**" -- rows exist only until CI settles, then the
table is not the historical record any more. A `review.settled`
control-operation receipt (`reviews.py`
`_review_settled_receipt_in`/`control_operations.py`) is written with
`permanent=True` and carries `project_key` as its own column plus
`result_json.outcome == "merged"` for a successful merge -- it survives
for as long as the census needs to look back, so it is the durable join
source the issue asks to pick.

## Deploy step (not done here -- read-only against
`~/.local/share/hermes-orchestrator` and `~/Library/LaunchAgents` was a
hard constraint)

The existing `com.<operator>.usage-census` LaunchAgent
(`~/Library/LaunchAgents/com.<operator>.usage-census.plist`) runs
`operator-tools/usage-census.py` (a different, unrelated concern --
account `/usage` meter probing via `claude -p`) every 900s via
`/usr/bin/python3`. This module is NOT a natural fit inside that script
(different data source, different cadence intent -- a 1-day window vs.
the meter probe's own 15-minute refresh), so it should be its own
scheduled job, not folded into `usage-census.py`.

The operator or Coordinator should point a (new or repurposed)
LaunchAgent at this repo's checkout directly, e.g.:

```
ProgramArguments:
  /opt/homebrew/bin/uv
  run
  --project /Users/<operator>/Work/hermes-start-lane-recovery
  python
  /Users/<operator>/Work/hermes-start-lane-recovery/operator-tools/token-census.py
  --out
  /Users/<operator>/.local/share/hermes-orchestrator/usage/token-latest.md
  --db
  /Users/<operator>/.local/share/hermes-orchestrator/state.db
  --projects-config
  /Users/<operator>/Work/hermes-start-lane-recovery/config/projects.yaml
```

Point it at the repo checkout rather than copying the script standalone:
`operator-tools/token-census.py` imports `hermes_orchestrator.token_census`,
which resolves correctly when run via `uv run` inside a checkout (the
package is installed there) but would need `hermes_orchestrator` vendored
onto `PYTHONPATH` separately if the single file were copied out on its
own, the way the plain-stdlib `token-baseline.py`/`usage-census.py`
scripts could be.

`--seat-map` is optional and intentionally not shipped with a baked-in
table: the live script's `SEATS` dict keys session-id PREFIXES
(`"d1b20230": "coordinator"`, etc.) -- live, host-specific session UUIDs,
not portable source. An operator who wants the Coordinator/PR2
Builder/AO Builder/Reviewers split (rather than everything non-child
falling into "other") should write that table to a JSON file and pass
`--seat-map path/to/seats.json`.

## Caveats

* **Three projects share one `repo_path` basename.** `config/
  projects.yaml` on this host has `agent-orchestration`,
  `harness-runtime-environments`, and `harness-delivery-migration` all
  pointing at `repo_path: /Users/<operator>/hermes-orchestrator` (a
  documented, deliberate shape -- see `projects.example.yaml`'s own
  comment on it). `resolve_project` cannot tell these apart from the
  transcript path alone (all three encode to the same
  `hermes-orchestrator` substring); ties resolve to whichever alias
  sorts first when lengths are equal, which is `agent-orchestration` on
  this host's config. Cost attributed to the other two projects will
  show up under `agent-orchestration` instead. A future slice could
  disambiguate by reading each transcript's own `cwd` field (present in
  most Claude Code transcript lines) against `lead_worktree`/
  `worktree_root` instead of the encoded directory name, which IS
  per-project-distinct even when `repo_path` is not.
* **`classify_cache_write` is a documented heuristic, not a certainty.**
  The transcript records deduped token counts, not the underlying
  cache-hit decision the API made. Its docstring spells out the exact
  rule (gap vs. the 5-minute TTL, context-size ratios); a wrong
  classification biases the cause-share table, never the total weighted
  cost (every turn's cost is counted once regardless of its assigned
  cause).
* **No live `--seat-map` was shipped**, so the live sanity-check run
  below reports everything non-child as `"other"` rather than split by
  Coordinator/Builder/Reviewer. The role bucketing itself (children vs.
  everything else) is exercised by the test suite; the seat-prefix
  table is an operator input, not something this module can discover.
* **Merged-candidate counts join on `review_id` for dedup**; a
  `review.settled` receipt without one (should not happen in current
  `reviews.py`, but not schema-enforced) falls back to deduping on
  `created_at`, which could under-count two real merges recorded in the
  same second. Not observed in the live run below (42 distinct
  `review_id`s for 42 rows, independently verified with a standalone
  read-only query).

## Live read-only sanity check (2026-09-25T05:02:52Z, trailing 24h,
`--out` pointed at `/private/tmp/claude-501/infra-555-scratch/token-
latest.md`, never at live state)

```
221 transcript(s) scanned.

| project              | role     | weighted cost | merged candidates | cost / merged candidate |
|----------------------|----------|---------------:|-------------------:|--------------------------:|
| agent-orchestration   | children | 154,646,672    | 42                  | 3,682,064                 |
| agent-orchestration   | other    | 75,176,803     | 42                  | 1,789,924                 |
| pr2-reboot            | children | 206,305,505    | 1                   | 206,305,505               |
| pr2-reboot            | other    | 23,350,827     | 1                   | 23,350,827                |
| unknown               | children | 8,952,991      | 0                   | — (0 merged)               |
| unknown               | other    | 2,561,494      | 0                   | — (0 merged)               |

children's share of total weighted cost: 78.5%

cache-write causes: incremental 55.5%, full_rewrite_after_ttl 34.4%,
large_addition 0.0%, prefix_invalidation 3.2%, compaction 6.9%

context size: p50 104,500 tokens, p90 164,286 tokens
```

Independently verified the merge join with a standalone read-only query
against `control_operations`: 43 `review.settled` rows in the window, 42
with `outcome == "merged"` for `agent-orchestration` (42 distinct
`review_id`s, no duplicates) and 1 for `pr2-reboot` -- matches the
script's own counts exactly.

Headline: `pr2-reboot`'s single merged candidate carries a far higher
cost per merge (206M weighted-cost units) than `agent-orchestration`'s
average (3.7M) -- one data point, not yet a trend; children (sub-agent)
transcripts account for the large majority (78.5%) of weighted cost
fleet-wide, and just over a third of all cache-write tokens in the
window (34.4%) were full rewrites after the 5-minute TTL expired --
second only to plain incremental writes' 55.5% share -- both worth an
operator's attention as concrete inputs to the parent INFRA-552
baseline.
