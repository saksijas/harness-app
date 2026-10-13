# Switchboard Phase 1: execution record

Companion to the [roadmap plan](2026-10-13-switchboard-roadmap-plan.md) (Phase 1, Tasks 1-10) and the
[roadmap](../followups/README.md). The plan says what was intended; this record says what was built, how the
build ran, what the reviews and gates found, and what is still open. Where the plan and the code differ, the code
is what is described here.

Phase 1 is capacity, cost and isolation: run identity env, a port lease and workspace sweep, the operator
copy-list and serial repos, doctor lines and a cookbook (018); usage windows and one capacity view, auto-move on a
limit and a provider-out notice (007); a job runner and the spare-quota backlog (CC2); the prompt-cache TTL check
(CC10); the work report and digest (001). It ships as one PR from `switchboard-p1` (Phase 1 PR, number not known
when this was written). Base `1c21a91`; 27 commits and 12 merge commits to `b3e3b44`.

## Method

- **Subagents, not Switchboard.** The build ran through Claude Code subagents (Sonnet implementers, Opus final
  review) with a controller and a ledger. It did not run through Switchboard deliveries. The plan asked for a
  `switchboard digest --format md` of the build; it does not apply, because Switchboard saw no deliveries and the
  digest would be empty (R18).
- **Parallel worktrees.** Each task had its own branch (`p1-tN`) and worktree cut from the integration branch
  `switchboard-p1`. Shared files were edited inside `# P1 Task <n>` fences; the pre-flight scan found one real
  conflict (three migrations), settled by R1.
- **Per task:** an implementer, a review of the net range, fix rounds until clean, then a merge commit by the
  controller. Weights: S=1, M=2, L=3, final review 4 (total 26 for Phase 1).
- **Tool time limit.** The tool kills one command after a time limit (exit 144), so neither an implementer nor the
  controller could run the full suite in one command. Implementers ran their own suites, E2E and ruff. The
  controller gate ran `tests/e2e` and `tests/test_*.py` in 8 parallel groups (about 5 minutes); `tests/live` is
  excluded.

## Waves

| Wave | Tasks | Cut from | How it ran |
| --- | --- | --- | --- |
| A | 1, 5, 7, 9 | `1c21a91` | All four in parallel. Merged 7, 9, 1, 5 (`cd75736`, `d2542bd`, `7fc0808`, `670a877`). |
| B part 1 | 2, 3, 8 | `7fc0808` | In parallel. Task 8 merged first (`729dae2`), then 3 (`e4fc954`) and 2 (`89309be`). |
| B part 2 | 6, 10 | `670a877` | Waited for Task 5 (the capacity view). Task 6 merged `f4f8963`, Task 10 last (`b6e1188`). |
| C | 4 | `89309be` | Docs, doctor and cookbook; merged `feca3d8` after the gate rerun. |

**Rate-limit interruption.** The usage limit hit on 2026-10-13 while Tasks 2, 6 and 10 were building, and the
agents stopped with uncommitted work. After the operator switched accounts, the controller resumed with the ledger
as the source of truth: it read each task's report file and `git log`, then resumed those agents with context.
Task 8 was complete and waiting for its merge, and Task 3 was in a fix round; both carried on from the ledger.
Nothing was lost.

## Tasks

### Task 1: run identity env (018, part 1)

- **Commits.** `5637bd2`; merged `7fc0808`.
- **Built.** `core/workspace_env.py` (`identity_for`, `identity_env`, the six names `SB_RUN_SLUG`,
  `SB_WORKTREE`, `SB_REPO_ROOT`, `SB_DB_NAME`, `COMPOSE_PROJECT_NAME` and `SB_PORT_BASE`), passed to hooks and checks
  as argv prefixes and to agents through `RunSpec.env`, and into the three `env_keep` lines of `deploy/sudoers` and
  `deploy/sb-netns-exec`. Checks keep their receipts stable (the prefix is `CommandSpec.env_prefix`).

### Task 2: port lease and workspace sweep (018, part 2)

- **Commits.** `a411c76`, `3e42a64`, fix `052b8a0`; merged `89309be`.
- **Built.** Migration 15 `port_leases`; a block of 10 ports per task, leased before `after_create` and freed in
  `close_task`; `PortsExhausted` makes a delivery wait with a plain note instead of failing; a startup sweep, and
  after review the same sweep every 10 minutes as a job, with a `workspace.kept` event when removal fails.

### Task 3: operator copy-list and serial repos (018, part 3)

- **Commits.** `f808f68`, fix `f6e95c7`; merged `e4fc954`.
- **Built.** `workspace.copy` in repo config (regular files only, validated first, nothing copied on any bad entry);
  copied once per workspace before `after_create`, also for manual runs; `concurrency: serial` holds a second
  delivery until the first ends and then admits it (R9).

### Task 4: doctor lines and isolation cookbook (018, part 4)

- **Commits.** `a1e59c3`, fixes `d62416a`, `5b702e3`; merged `feca3d8`.
- **Built.** Three `isolation` WARN lines per repo in `doctor`, the [isolation cookbook](../reference/isolation-cookbook.md),
  a HOW-IT-WORKS paragraph, and the roadmap corrections (018 removed with a Done line, item 019, the cgroup gap in
  phase 7). The cookbook was corrected twice: hooks and checks are always offline, and the Postgres recipe is a
  throwaway cluster inside the check, Linux only.

### Task 5: usage windows and one capacity view (007, part 1)

- **Commits.** `ed73982`, fix `b9358e9`; merged `670a877`.
- **Built.** Claude rate-limit events become usage windows (`windows_from_rate_limit`, `account_state.merge_usage`);
  `core/capacity_view.py` gives one view for Telegram `/status`, the status snapshot and `GET /api/accounts`
  (field `capacity`); `AccountsCapacity.tsx` in Settings; `pnpm e2e:p1`. There is no `GET /status` route, so the
  field lives on `/api/accounts`. The tests were written after the code (a disclosed process slip); RED was
  confirmed afterwards by removing the source.

### Task 6: auto-move and provider-out notice (007, part 2)

- **Commits.** `9d2f7d0`, fix `e74abea`; merged `f4f8963`.
- **Built.** `auto_move_on_limit` (default on): a rate-limited run moves to another account through the existing
  retry path, recording `run.auto_moved`. A provider-out notice fires once per episode when every enabled account
  of a runtime is cooling. The spare-quota gate now uses `window_age(..., "weekly", ...)` (R7), and capacity
  freshness uses each window's own `seen_at`. The e2e conftest pins `TZ=UTC`.

### Task 7: job runner and spare-quota backlog (CC2)

- **Commits.** `96c35f3`, fixes `6fc4dbe`, `0130ff2`; merged `cd75736`.
- **Built.** `jobs/runner.py` (`Job`, `JobRunner`; a failing job waits its interval and records `job.failed`);
  `jobs/spare_quota.py` (`window_open`, job every 10 minutes) starting the top backlog item pinned to an account
  whose weekly window is open; `switchboard backlog add|list|move|rm` and Telegram `/backlog`; migration 13.

### Task 8: prompt-cache TTL check (CC10)

- **Commits.** `7bc41c7`, fixes `2ef594d`, `da4ad67`; merged `729dae2`.
- **Built.** `tools/cache_ttl.py` (streaming analysis, `PRICES`), `switchboard cache-ttl [--root] [--json] [--now]`
  and a monthly job with a three-line Telegram notice. The source repo has no licence, so it is a fresh
  implementation from the method (R8).

### Task 9: work report read model (001, part 1)

- **Commits.** `fc3cbf0`, fix `462d52f`; merged `d2542bd`.
- **Built.** `report/{model,digest}.py`: `build_task_report` (step times, a slow rule of 2x the median or 30 minutes,
  causes only from rows) and `build_digest`; migration 14 (`workflows(updated_at)`). Titles use `agent_title` and
  are cleaned.

### Task 10: report and digest surfaces (001, part 2)

- **Commits.** `a381348`, fix `14113d3`; merged `b6e1188`.
- **Built.** `report/render.py`, `GET /api/tasks/{id}/report` and `GET /api/digest`, CLI `report` and
  `digest --since --until --format md|text`, Telegram `/report`, `/digest` and a digest on the first message after
  8 hours of silence, `ReportPage.tsx`, and a "PR opened" notice with the agent title and a one-line summary
  (which regenerated the m4, m4l, m4s and m5 artifacts).

## Reviews and fix rounds

| Task | Review | Findings (Important) | Fix rounds | Result |
| --- | --- | --- | --- | --- |
| 1 | Approved, spec ok | none | 0 | clean |
| 2 | Needs fixes | a swallowed `release_worktree` failure kept worktree and lease until restart with no signal | 1 | clean |
| 3 | Needs fixes | manual-run copy not retried; no manual-run scenario; serial check not atomic | 1 | clean |
| 4 | Approved, then a real gap found by the controller | cookbook said hooks reach a host Postgres, but hooks run offline | 2 (cookbook, then trap order and quoting) | clean |
| 5 | Needs fixes | `merge_usage` refreshed the age of a kept weekly window; idle `/status` fallback lost | 1 | clean |
| 6 | Needs fixes | provider-out fired when accounts were busy or disabled, not limited | 1 | clean |
| 7 | Needs fixes | a failed run wedged the backlog | 1, then a revert of formatting churn | clean |
| 8 | Needs fixes | a non-object JSON line crashed `analyze`; `RecursionError` not caught | 1 | clean |
| 9 | Needs fixes | a tautological `wall_seconds` assert | 1 | clean |
| 10 | Approved | three minors hardened: report failure must not fail a delivery, digest failure must not swallow a reply, `pr_summary` short (R14) | 1 | clean |
| Gate fix (cache_ttl) | Re-review | none | 0 | clean |
| Gate fix 2 | No task review (R15) | none | 0 | covered by the final review |
| Final review (Opus) | Merge with fixes | see below | 1 wave + 1 targeted fix | clean |

## Integration bugs the gates caught

| Gate | Result | Cause | Fix |
| --- | --- | --- | --- |
| `d2542bd` (7 + 9) | 6,886 passed, 0 failed | none | none |
| `7fc0808` (+ 1) | 6,890 passed, 0 failed | none | none |
| `670a877` (Wave A) | 1 failed | `test_stack_kind.py::test_a_crash_inside_the_findings_write_leaves_nothing`, flaky on `main` too | accepted (R10), roadmap 019 |
| `f4f8963` (all but 4 and 10) | **89 failed** | Task 8's `cache_ttl` job runs on the first tick in every test world and sends a "0 calls" Telegram note, so message-count asserts failed and waits timed out | the job sends no note when it found 0 calls (`a1d7b4c`, R13) |
| `59e235a` | 3 failed | the known flake; `test_m4l_seams::test_retry_on_another_account_hands_off_without_the_title` (auto-move is on by default, so no question was asked); the `m3b_flow` artifact (manual runs now get `SB_PORT_BASE` from Task 2, but Task 1 had saved the artifact first) | test-only gate fix 2 (`ae3e95e`): the seams test sets `auto_move_on_limit` false, and the artifact gains one line |

## Final review and fixes

The Opus reviewer read `1c21a91..b6e1188` (37 commits, 129 files) and said merge with fixes.

- **Important 1 (blocking):** auto-move could move a pinned backlog run to an account that was not spare (007 with CC2).
- **Important 2:** the three Claude weekly windows collapsed into one, so a later Sonnet reading of 10% overwrote an
  overall 95%.
- **Important 3:** the roadmap Done lines and this record were missing (the controller's closing step).
- **Fix-before-merge minors:** legacy windows without `seen_at` looked fresh; a pinned queued start lost its pin.

One fix wave (`400948d`, R16): the pin is durable in kv `backlog.pin.<task_id>` and survives `pump_queue`;
`UsageWindow.source` keeps the fullest weekly reading unless the new one has the same source; kept windows without
`seen_at` are stamped with the old `usage_at`; `_provider_out` is guarded; `_note_operator` moved inside the digest
`try`; the job runner spawns each due job as a task, with `drain()` and `shutdown()`. Re-review: 6 of 6 addressed, and
one new Important: a queued pinned task waiting on its account added its runtime to `waiting`, blocking every later
task of that runtime for the cooldown. A targeted fix (`b3e3b44`, R17) sends the pinned wait to `skipped`, writes the
pin inside `mark_started`'s transaction, and clears it on finish and remove. Re-review clean.

## Final gate

- **Python:** 6,929 passed, 25 skipped, 0 failed, on 8 groups (the mixed state during the `b3e3b44` commit). The gate
  of the merged tree `b6e1188` before the fixes: 6,925 passed.
- **ruff:** clean.
- **Web (on `b6e1188`, before the fixes):** `pnpm test`, `pnpm build` and `pnpm e2e:p1` (4/4 on phone and desktop)
  green. The fixes touched no web files.
- **Migrations:** 13 (`backlog`), 14 (`workflows(updated_at)`) and 15 (`port_leases`), additive.

## Known flaky test

`tests/test_stack_kind.py::test_a_crash_inside_the_findings_write_leaves_nothing` fails about 1 run in 3. It
failed 2 of 6 on the `main` checkout before Phase 1, so it is not a Phase 1 regression. It is roadmap item
[019](../followups/README.md#019--flaky-test-test_stack_kindpytest_a_crash_inside_the_findings_write_leaves_nothing).

## Open items

- The ten "fix soon" minors the final review deferred are roadmap item
  [020](../followups/README.md#020--phase-1-leftovers).
- Live check: the Claude SDK sandbox passes the run identity env to Bash commands (Phase 0, item L-P1).
- Deferred minors of single tasks, not scheduled: slow rule's 2x-median branch is untested (T9); capacity cause may
  name the wrong account and shows UTC (T9); stale-limit logic is duplicated in `AccountsCapacity.tsx` (T5); the
  Accounts card shows both a meter and the capacity list (T5, an operator call); copy TOCTOU between validate and copy
  (T3); serial release is poll-based (T3); no scenario removes a still-present kept worktree (T2); the sweep runs
  `before_remove` for unguarded manual tasks and that path is untested (T2); no notice when a runtime's only accounts
  are disabled (T6); a 100 KB fixture line could be generated (T8); `_digest_if_back` failure path has no scenario
  (T10); `spare_quota` checks a slot and then awaits `start_task`, so `pump_queue` can take it (mostly neutralised by
  the skip fix); a stale higher weekly reading of another type wins until reset (safe direction).
- The digest of the build is not produced (see Method).

## Rulings made during the build

Every `Ruling:` line in the ledger, in order. Each is the controller's call, with the cost if it was wrong.

| # | Ruling | Cost if wrong |
| --- | --- | --- |
| R1 | migrations renumbered in merge order — T7=13, T9=14, T2=15 (plan updated, commit 1c21a91) — migrate() skips a version below user_version | renumber again before merge, cheap. |
| R2 | T1 test strings use the world's repo alias in place of "app" — the plan's "app" was illustrative | none. |
| R3 | tasks run in parallel per wave in separate worktrees, not one at a time — operator rule (AGENTS.md, memory) overrides the skill | merge conflicts, resolved at wave merge. |
| R4 | a backlog task's `failed` run counts as ended, `idle` does not — idle waits for input | an idle backlog run blocks the backlog until answered. |
| R5 | revert Task 7's unrelated formatting churn (19 test/harness files in 6fc4dbe) before merge — parallel tasks edit those files; churn means conflicts | a few minutes of mechanical conflict resolution. |
| R6 | usage windows carry their own seen_at; age/staleness per window; usage_age_s = oldest shown window; new window_age(core, alias, kind, now) — the stale rule must not hide an old weekly percent | a little extra JSON per account. |
| R7 | Task 7's spare_quota gate uses accounts.usage_at as data_age; after Task 5 it must use window_age(..., "weekly", ...) — Task 6 owns that change since Task 7 is merged (load-bearing, carried into Task 6) | backlog may run on a stale weekly reading. |
| R8 | Task 8 uses the reviewed script's price table (verified against the claude-api pricing table 2026-10-06; Sonnet 5.5 = 2.0/0.1 added) and its expiry rules as facts — prices are facts, not code | the TTL verdict shifts by a few %. |
| R9 | serial "held" = the second delivery waits and is admitted automatically, not a 422 refusal — the spec says held; overnight Linear intake would lose work on a refusal | a bit more machinery than needed; implementer reports NEEDS_CONTEXT if it needs large new machinery. |
| R10 | Wave A gate passes with this pre-existing flake; it becomes a new roadmap item (019, test reliability) in the Phase 1 PR — the flake predates Phase 1 | a real Phase 1 regression hides behind it (unlikely: fails on main). |
| R11 | the sweep also runs every 10 min as a job on Task 7's runner, and close_task records workspace.kept — a long-lived daemon must not hold a leaked port block | one cheap periodic query. |
| R12 | conftest _utc_zone's monkeypatch.undo() raised from Minor into the fix round — it undoes other patches in the shared fixture for every E2E test | a few minutes of extra work. |
| R13 | cache_ttl sends no note when the analysis found 0 calls — a 0-calls note says nothing | the operator gets no monthly note on a box with no transcripts (fine). Fix on branch p1-fix-ttl off switchboard-p1, by the Task 8 implementer. |
| R14 | three Task 10 minors go into one fix round — report build failure must not fail a delivery after the PR exists; digest failure must not swallow the operator's reply; pr_summary collapsed to final verdict + correction count — they affect real deliveries/notices | a little extra work. |
| R15 | gate fix 2 merged without its own task review — test-only, one setting and one artifact line, verified by diff stat — the final whole-branch review covers it | caught at final review. |
| R16 | one fix dispatch covers Important 1+2, legacy seen_at, durable pin incl. pump_queue, plus cheap minors (guard _provider_out; _note_operator inside digest try; long jobs don't block the tick) — all small and touch delivery/notice paths | slightly larger fix diff. Deferred: lease lifetime of open backlog/manual tasks, transient port wait burns backlog item, time zone labels, Review Focus 2 CLI-cancel scenario, manual start port-wait note, _candidates scan, unregistered-repo warning, stale sudoers comment. |
| R17 | one small targeted fix after the final fix wave (skill says one wave) — pinned _Waiting goes to `skipped`, not `waiting`; plus clear the kv pin on finish/remove and write it inside mark_started's tx — shipping it would let backlog work block deliveries for days | one extra small dispatch + re-review. |
| R18 | the execution record skips the plan's `switchboard digest --format md` — the build ran through Claude Code subagents, not Switchboard deliveries, so the digest would be empty | none. |
