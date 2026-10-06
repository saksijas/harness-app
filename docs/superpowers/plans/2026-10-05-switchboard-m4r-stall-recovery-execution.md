# Switchboard M4R: execution record

Companion to the [M4R stall recovery design](../specs/2026-10-05-switchboard-m4r-stall-recovery-design.md),
the [M4R plan](2026-10-05-switchboard-m4r-stall-recovery.md), the
[roadmap](../specs/2026-10-01-switchboard-roadmap.md) ("As built (M4R)") and the
[M4S execution record](2026-10-05-switchboard-m4s-security-execution.md). The plan says
what was intended; this record says what was built, where it deviates and why, what was
found, and what is still open. Where the plan and the code differ, the code is what is
described here. Keep it up to date when M4R code changes.

> **Filled in.** Task 17 wrote this record on `m4r-t17` off `94a7b08`, the merge of
> Task 16. On 2026-10-06 the controller filled in "Wave review", "Final review" and
> "Final counts". "First deliveries' real usage" waits for real deliveries. The live
> checklist (L1-L13) is **pending the operator**: nothing in it has run, and no result
> below is invented.

## Method

- **Branches.** The spec and plan were written unattended on `switchboard-m4r-plan` and
  merged to `main` as PR #16 (`e794dc7`). The build branch `switchboard-m4r` starts at
  `f68d051` (M4S's waves 0-1 plus `main` with the M4R plan). **M4R was built on M4S's
  integration branch before M4S's fix round**: `switchboard-m4s` was merged in once while
  M4R ran (`6310c5d`, 2026-10-05 15:24 EDT), and M4S's later waves, its security and
  product review fixes and its docs (Task 18) are not in M4R. Merging them is an open
  item below. Every task ran in its own git worktree and branch (`m4r-t<N>`) and was
  merged by the controller with `--no-ff`. This record and the docs were written on
  `m4r-t17` off `94a7b08` (every code task merged: Tasks 1-16).
- **Built in parallel with M4S**, on the operator's "max parallelism" order
  ([M4S record](2026-10-05-switchboard-m4s-security-execution.md), "Method"). The two
  milestones shared the machine and the usage limits. M4R's findings fed one of M4S's
  added tasks (Task 20: Task 8's planted-object finding and Task 5's exposed
  `git_fingerprint`; the M4S record credits Task 6).
- **Process rules** (AGENTS.md and the standing rules): failure modes written down
  before code, tests before code, E2E as the primary mechanism with a deterministic
  `*.e2e.json` artifact per scenario; fenced `# M4R Task <n>` blocks in shared files so
  merges stay mechanical; never delete anything (unused code is marked UNUSED); never
  weaken an assertion (each deliberate change is listed under "Tests changed on
  purpose"); `/usr/bin/git`; credential contents never read or printed; Core the only
  SQLite writer.
- **Waves**, each task started once its own dependencies had merged. Times are EDT from
  `git log --reverse --format='%ci %h %s' switchboard-m4s..94a7b08 | grep Merge`; dispatch
  times are in the controller's log, not in git. Two tasks finished early and were
  **held** until their dependency merged: T4 (done 14:52, merged after T5) and T10 (done
  15:49, merged with T9).

  | wave | tasks | merged |
  | --- | --- | --- |
  | 0 | T1 | `656c5a5` 2026-10-05 14:37:30 |
  | 1 | T3, T2, T6, T7, T5, T4, T8 | T3 `d77e140` 14:55:10; T2 `a492395` 14:55:49; T6 `c631285` 15:03:51; T7 `f6e4ce7` 15:06:23; T5 `9a80e18`, T4 `630ad49`, T8 `11cc7e0` all 15:20:36 |
  | M4S in | `switchboard-m4s` into `switchboard-m4r` | `6310c5d` 15:24:58 |
  | 2 | T9, T10, T11 | T9 `9be3033` and T10 `7c6b860` 15:59:26; T11 `44b5b06` 23:06:52 (`8117650` 18:41:09 merged M4R into it first) |
  | 3 | T14, T15, T12 | T14 `d511971` 2026-10-06 08:37:51; T15 `8e13a1c` 08:48:55; T12 `e3ac46a` 08:51:24 |
  | 4 | T13, T16 | T13 `826446a` 09:52:16; T16 `94a7b08` 10:02:31 |
  | 5 | T17 | this branch, `m4r-t17` |

  Wall clock from the first M4R commit (`08e0faf`, 14:36 on 10-05) to the last merge
  (`94a7b08`, 10:02 on 10-06) is 19h26m. Part of it is waiting, not building: see
  the next point. The estimate, the actuals and the gap are in the project ledger
  (`docs/superpowers/ledger.md`), which the controller fills in.
- **Interruptions** (shared with M4S; its record has the detail): session limit 1 (about
  16:00 EDT, reset 17:40) stopped T11 mid-task, resumed at 17:40, committed 18:41;
  session limit 2 (about 19:13, reset 22:40) cut T12, T14, T15 and the controller, so T11
  merged only at 23:06; the laptop then slept overnight until `caffeinate` at 08:22 on
  10-06, after which T14, T15 and T12 finished and merged between 08:37 and 08:51. T13
  and T16 (wave 4) ran in the morning.
- **Reviews.** No per-task review is recorded for M4R. Findings made during tasks are
  under "Production bugs found". No wave review was run; the final
  reviews are under "Final review".
- **Live tests: none run.** No real account, server, root, `hidepid` mount or provider
  quota; see "Live checklist".

## What shipped

Commits (`git log --no-merges switchboard-m4s..94a7b08`). "Merged" is the merge commit on
`switchboard-m4r`. Counts are test functions collected at `94a7b08`.

| task | commit (merged) | scope | tests |
| --- | --- | --- | --- |
| 1 | `08e0faf` (`656c5a5`) | **migration 9** (seven tables, five indexes); `HeartbeatSettings`, `BudgetSettings`, `CodexPrices`, `WorkspaceHook`, `EventHook`, `HooksSettings`, `RepoConfig.hooks`, `Settings.heartbeat`/`.budget`/`.hooks`; `UsageSample`, the `tool_state` and `usage` callbacks, `session_pid`; `FakeRuntime` gains `open_tool`, `close_tool`, `report_usage`, `die`, pids | `test_migration_9.py` 15, `test_m4r_config.py` 84, `test_fake_runtime_m4r.py` 10 |
| 2 | `b5b1d5b` (`a492395`) | `runtimes/claude_signals.py`: tool open/close, usage running totals, the rate-limit note, the CLI pid | `test_claude_signals.py` 18; live L1 `tests/live/test_claude_signals_live.py` |
| 3 | `bc10b2f` (`d77e140`) | `runtimes/codex_signals.py`: item open/close, `thread/tokenUsage/updated`, the process group | `test_codex_signals.py` 23 |
| 4 | `d44797c`, `bafd51f` (`630ad49`) | `core/usage.py`: deltas per segment, `task_budgets`, agent time, `budget()` and `cap_reached()`; reconciled with T2/T5 after both landed | `test_usage.py` 39 |
| 5 | `41b04b3` (`9a80e18`) | `core/heartbeat.py`, `core/procprobe.py`: the monitor, the six rules, the git fingerprint, the process probe, `stall_handler` | `test_heartbeat.py` 42, `test_procprobe.py` 30 |
| 6 | `293861e` (`c631285`) | `workflow/checkpoint.py` (`capture_diff`, `previous_session`, `approved_plan`, `manual_checkpoint`), `restart-v1.md`, `prompting.restart_prompt` | `test_checkpoint.py` 34 |
| 7 | `c8fb5f2` (`f6e4ce7`) | `core/hooks.py`: workspace hook runner, event hook pool, the path rules; `check-worker` **hook mode** | `test_hooks.py` 45, `test_deploy.py` (the hook mode's refusals) |
| 8 | `74b08b8` (`11cc7e0`) | `core/hook_guard.py`: the worktree hook guard, `hook_config` question and actions, a test pins that `POST /repos` refuses a `hooks` key (it already did: unknown keys are refused) | `test_hook_guard.py` 29 |
| 9 | `cc69622` (`9be3033`) | `core/stalls.py`: the step stall policy, purpose `restart`, `RunManager.stall_stop`, the first-stall notice, the second-stall question | `test_stall_policy.py` 16 |
| 10 | `44c302a` (`7c6b860`) | the manual run policy in `core/runs.py`: first stall resumes from a checkpoint, second asks | `test_manual_stall.py` 28 |
| 11 | `afd2931`, `213533c` (`44b5b06`) | `workflow/hook_lifecycle.py`: hooks at setup, each run, publish and release; the event pool wired into the engine; a refused restart marks its stall row | `test_hook_lifecycle.py` 12 |
| 12 | `c396b31` (`e3ac46a`) | `core/caps.py`: cap stops, the cap question, Extend, one question per task | `test_budget_caps.py` 9 |
| 13 | `8784f8e` (`826446a`) | surfaces: stall, cap and hook-config question rendering and labels (Telegram and dashboard), the Health card, the heartbeat line, `GET /api/tasks/{id}/health`, the M4R browser flow | `test_api_m4r.py` 8, `test_m4r_render.py` 12, vitest, `npm run e2e:m4r` |
| 14 | `dc170d2` (`d511971`) | eight doctor lines (`doctor.py` block at the end) | `test_doctor.py` additions |
| 15 | `5776731` (`8e13a1c`) | E2E scenarios 1-6 and `tests/e2e/m4r_harness.py` | 11 E2E |
| 16 | `515f942`, `f64e981` (`94a7b08`) | E2E scenarios 7-9 (usage and caps, hooks, hook guard); production fix for usage counted twice across runs | 10 E2E |
| 17 | this branch (`m4r-t17`) | docs: the M4R sections in the switchboard and deploy READMEs, step 7 and item 20, the M4R live checklist, "Upgrading to M4R", the config examples, the roadmap's "As built (M4R)", the plans index, follow-ups 001, 006 and the index, this record, `tests/test_docs_m4r.py`, `tests/live/test_m4r_live.py`; `test_docs_m3c.py`'s pending set and strict xfail removed | `test_docs_m4r.py` 8; `tests/live/test_m4r_live.py` (13 skipped by default) |

**Final counts:** see "Final counts" under "Final review".

## The migration number

**Migration 9**, as planned. M4b's final fix C1 took 7 (the trusted checklist SHA) and
M4S took 8 (`mcp_pins`, `repo_guards`), so M4R is the next free number and M5 moves to
10. The roadmap, the plans README and the deploy README say so. `core/migrations.py` has
one fenced block, `# M4R Task 1`. Additive only: `run_heartbeats` (a snapshot,
overwritten in place), `stalls`, `run_usage`, `task_budgets`, `budget_extensions`,
`hook_runs`, `hook_allows` (append-only). Rollback: the old package ignores the tables.

## "Code wins": the M4S names

The plan's table of M4S interfaces it relied on, and what the code did:

| name | as built |
| --- | --- |
| M4S's migration number (8) | 8 as expected; M4R took 9 |
| M4S's settings models in `config.py` | M4R's models block sits between M4b's and M4S Task 4's, and its fields are at the end of `RepoConfig` and `Settings`, each in its own `# M4R Task 1` fence |
| `runtimes/claude.py` `_open`, M4S's tools, hook, strict MCP, egress env | untouched; Task 2's logic is in the new `claude_signals.py` and touches `claude.py` only for `_pump`, the tool reports and `session_pid` |
| `runtimes/codex.py` `_on_notification` with the `webSearch` backstop | backstop kept; the open/close and usage branches are in `codex_signals.py`, called beside it |
| `check-worker` "network must be 0" | the hook mode takes network `0` only (`hook <worktree> <cwd> <timeout 1..3600> 0 -- <argv>`) |
| `workflow/validation.py` runners after M4S Task 9 | `CommandSpec.mode` is `check` or `hook`; the hook runner reuses `engine.check_runner` |
| `sb-netns-exec` launcher (server) | the probe follows the pid's descendants; the server's session pid is a root-owned sudo hop, so `os.kill(pid, 0)` raising `PermissionError` counts as alive |
| `tests/e2e/m4_harness.World`, `m4s_harness` | `m4r_harness.py` subclasses M4's `World`; no other harness was edited |

## Rulings

- **R8 for manual runs.** A manual run's first stall sends the first-stall notice too
  (Task 10's ruling, wired at the Task 9 merge; Task 15 found it unsent and fixed it).
- **Reconcile before merge.** T4 was held until T5 landed and then reconciled with T2's
  sample shape; it found and fixed a per-turn double count (`bafd51f`).
- **The Task 16 segment change** (the Claude segment is the session id) changed
  deliberate assertions; see "Tests changed on purpose".

## Decisions as built and deviations

Each is a place where the code differs from the spec or the plan, or fills a gap.

1. **Claude `seq`** is a strictly increasing epoch microsecond value, not 1..n, and
   all-zero samples are not sent (Task 2). Codex `seq` restarts per session; Task 4 stores
   a repeated `seq` after a restart under the next one as a delta.
2. **Claude segment names.** Planned random per connection (`<run>:<8 hex>`); Task 2 built
   `<run>:<session id>`; Task 16 made it the **session id** (see "Production bugs found").
3. **A stalled step run ends `stopped`**, with `{error_kind: stalled, reason: stalled,
   cause}`, not `failed` as the spec's §4 sentence reads; a manual run's second stall is
   `failed(stalled)` with its question in one transaction. `usage_limit` never restarts.
4. **Agent time** adds at most `MAX_TICK_GAP_SECONDS` (30) per tick (spec §7.2 said the
   elapsed tick time), so a sleep or an outage adds 30 s, not hours.
5. **Claude cost** is a running total per segment in both sample kinds. A dropped sample
   is an event `run.usage_dropped {reason, segment, seq}`; `run_usage.cost_source` is
   `reported`, `estimated` or `none`.
6. **Codex tools** are `commandExecution`, `fileChange` and `mcpToolCall` (not
   `dynamicToolCall`); open tools are closed at turn end; `cache_write_tokens` is 0 and
   reasoning tokens are inside output. File-change items open before approval, so
   open-tool ages restart after the run was `waiting`.
7. **Heartbeat details.** `no_progress` only counts while the last git probe succeeded;
   CPU flat means under 0.2% of a core; a missing session yields only `session_gone`
   (after the grace); `kill(pid, 0)` raising `PermissionError` is alive; all clocks
   restart after `waiting`; the git probe uses `--ignore-submodules=all` and excludes
   `.switchboard/`.
8. **Checkpoint.** An unreadable diff still restarts (event `run.checkpoint_unread`); a
   worktree pin that cannot hold is a launch failure (`WorktreeError`); build restarts use
   the workflow's `start_sha`.
9. **`check-worker` hook timeout** is validated as `^[1-9][0-9]{0,3}$` before any
   arithmetic (bash reads `0600` as octal and evaluates expressions; fixed in Task 7),
   then bounded to 3600.
10. **Event hook path rules are stricter than the spec's sentence:** every directory of
    the command's path must be root- or daemon-owned and not group- or world-writable.
    Homebrew's group-writable `/usr/local/bin` is refused.
11. **The hook guard reads the base from raw objects** and re-hashes them against their
    names, so a planted object does not defeat it (the finding below). Manual run reopen is
    refused (stop only); a fresh manual start is not guarded (plan scope).
12. **Step stalls are labelled `usage_limit`** also when the account is in an M3c cooldown
    or unusable, because Codex never sends a rate-limit note (`stalls.account_limit()`,
    Task 15).
13. **API shape.** The heartbeat is on `RunDetailOut`, not `RunOut`; minutes are counted
    on the server clock; `/health` is its own endpoint (not a field of task detail); hook
    runs are capped at the newest 50 with a total count.
14. **Labels.** `stall.retry` is "Continue (restart from checkpoint)", `stall.stop` is
    "Stop: the worktree is kept for you", `budget.retry` and `budget.extend_budget` are
    "Extend by {percent}% and continue" ("Extend and continue" without a percent), and
    `stall.requeue` ("Back to the queue") and `stall.retry_other_account` ("Continue on
    another account") are new. The workflow kind's own label wins (a stack review still
    says "Cancel review"). Token units are millions with one decimal from 100,000 up.
15. **Run-question heads use `agent_title`**, which closes a Linear-title leak that M4's
    run questions had (Task 13). `render.action_label` is marked UNUSED.
16. **Lineage.** A restart after a cap on a correction keeps the correction's lineage
    (spec §5.1). Only purpose `restart` keeps it.
17. **A fatal `delivered`, `cancelled` or `failed` event hook** is a `ValidationError` at
    load. PyYAML reads an unquoted `on:` as the boolean true, so `EventHook` accepts that
    spelling.
18. **Doctor's `hook sandbox`** on a server makes `<worktree_root>/_doctor/t_000000000000`
    as root (to run `check-worker hook` against a build-worktree-shaped path) and leaves
    it there.
19. **E2E scenario 8** runs as a Linear delivery (`M4RLinearWorld`), as spec §15 asks:
    the event payload's `title` is the `agent_title`.

## Tests changed on purpose

| test | change | why |
| --- | --- | --- |
| assertions on Claude usage segment names | `r_1:s-1` became `s-1` (Task 16) | the segment is the session id, so a resumed session in a later run continues its totals; see the first bug below |
| `test_docs_m3c.py::test_the_m4r_doctor_lines_are_documented` | the strict xfail and `DOCS_PENDING_M4R_T17` removed (Task 17) | Task 14 had counted the eight lines as documented until the docs existed; they are documented now, so the test is a plain guard |
| Claude per-turn usage cases | the reconcile commit (`bafd51f`, Task 4) pins the real sample shapes and counts a per-turn delta once | a turn was counted twice |
| `test_m4r_render.py` manual cap and stall keyboards (final review fix P) | three long labels in one row became one row each, `[["Continue ..."], ["Stop ..."], ["Back to the queue"], ["Continue on another account"]]` | a label over 16 characters gets its own row; Scrap and Stop never share a row with Take over or Continue |
| `test_m4r_render.py` hook questions (fix P, security review 4) | "Allow these hooks" is no longer a Telegram button of the `hook_config` question | Telegram shows counts, never the hooks; Allow is the dashboard's (its test is unchanged) |
| `test_m4r_render.py`, `TaskHealthCard.test.tsx`, `QuestionCardM4r.test.tsx` token text (fix P) | "0.5M", "0.9M", "0.4M" became "500,000", "900,000", "360,000" tokens | millions only from 1,000,000 (a 100k cap read "0.1M of 0.1M") |
| `test_checkpoint.py` (two assertions, fix P) | `stopped making progress` became `was stopped by Switchboard` | a cap restart is not "no progress"; the opening names no cause |
| `tests/e2e/test_m4r_tool_loop.py` (two assertions, fix P) | the sentence "Say what to do differently in the note." became "Open Details to add a note for the restart." | Telegram cannot take a note |

## E2E artifacts

`tests/e2e/artifacts/m4r_*.e2e.json`, sha1 prefixes at `94a7b08` (they do not change in
Task 17). Final review fix P regenerated six: `m4r_hang`, `m4r_tool_loop`,
`m4r_usage_caps`, `m4r_hooks`, `m4r_hook_guard` and `m4r_browser` (the keyboards Telegram
was sent, the hook fix line, the note sentence, token numbers under a million, the forged
Allow tap); the rows below are the regenerated ones. Final fix R regenerated
`m4r_hook_guard` again: the new `restore_dirs` world; the `restore` world's worktree status
(Restore no longer stages the settings file, it leaves the index alone); and the `allow`
world, whose committed entry at the M4S merge (`cea63b9`) had lost fix P's
`forged_allow_tap` and `telegram_keyboard` (the S-A merge kept S-A's older artifact, so
that world failed against it too):

| scenario | test | artifact | sha1 |
| --- | --- | --- | --- |
| 1 hang | `test_m4r_hang.py` (2) | `m4r_hang` | `0fca9ad4f443` |
| 2 long command (Codex) | `test_m4r_long_command.py` (2) | `m4r_long_command` | `152d210129b3` |
| 3 tool loop and no progress | `test_m4r_tool_loop.py` (2) | `m4r_tool_loop` | `f0166ebfbc7c` |
| 4 session gone and usage limit | `test_m4r_session_gone.py` (1) | `m4r_session_gone` | `232d30ac47ee` |
| 5 manual run | `test_m4r_manual.py` (1) | `m4r_manual` | `5da561f6078f` |
| 6 recovery | `test_m4r_recovery.py` (2) | `m4r_recovery` | `cae9d293560a` |
| 7 usage and caps | `test_m4r_usage_caps.py` (5) | `m4r_usage_caps` | `f992abc8d3af` |
| 8 hooks | `test_m4r_hooks.py` (2) | `m4r_hooks` | `6049056b9a8f` |
| 9 hook guard | `test_m4r_hook_guard.py` (5; world `skill` added by M4R final fix S-A, world `restore_dirs` by final fix R) | `m4r_hook_guard` | `5881e5a694d9` (was `154f14404129`, before that `64000e80dfb0`) |
| 10 phone (Playwright) | `web-ui/e2e/m4r.spec.ts`, `tests/e2e/m4r_server.py` | `m4r_browser` | `cac918267a4a` |
| harness smoke | `test_m4r_harness_smoke.py` (1) | `m4r_harness_smoke` | `e7da37598684` |

Scenarios 1-6 use `FakeRuntime`, a fake process probe and the scripted clock (the test
calls the tick; the clock moves at most 30 s per tick). Scenario 7 runs the real
`ClaudeRuntime` against a scripted SDK client and the real Codex app-server path.
Scenario 9's agent CLI fake loads project hook files and only executes `touch`.

## Production bugs found

1. **Usage counted twice across runs (Task 16, found by E2E scenario 7).** Corrections,
   fix-ups, rebuilds and retries resume the previous run's session, and the first report
   of a resumed session carries cumulative totals. Core compared totals only within one
   run, and the Claude segment name included the run id, so the second run counted the
   first run's tokens again and the caps fired early. Fix: the Claude segment is the
   session id (`claude_signals.py`), and Core looks up a segment's last total across the
   task's runs (`usage.py`). The tests' segment names changed, on purpose.
2. **Claude per-turn usage double count (Task 4 reconcile, `bafd51f`).** Found when T4
   was reconciled with T2's real sample shapes after both landed; the commit counts Claude
   per-turn deltas once and pins the real shapes.
3. **Bash arithmetic injection in `check-worker hook` (Task 7).** The timeout reached
   bash arithmetic, which reads `0600` as octal and evaluates expressions; the value is
   matched against `^[1-9][0-9]{0,3}$` first.
4. **`git rev-list --verify-objects` misses a planted tree or blob (Task 8).** The guard's
   base read re-hashes raw objects against their names instead, and the finding went to
   M4S Task 20 (`verify_objects` re-hashing every object), whose record lists it closed.
5. **Step stalls not labelled `usage_limit` (Task 15).** Codex never sends a rate-limit
   note, so an account in an M3c cooldown looked like a silent run; `stalls.account_limit()`
   now reads the account state. Also: a manual run's first stall sent no notice (the R8
   ruling) until Task 15 wired it.
6. **A Linear-title leak in run-question heads (Task 13).** They used the issue's title;
   they use `agent_title`.
7. **Restore hook files never restarted the step after the M4S merge (final fix R, found
   by E2E scenario 9).** `hook_guard.restore` ran `git checkout <base> -- <file>` in the
   build worktree; M4S Task 20's `daemon_git` refuses every command that writes a task
   worktree or its index (`WORKTREE_WRITERS`), so the restore raised, the retried step
   failed with a `start_failed` question, and no build run started. Restore now writes
   the base's bytes from the guard's verified object reads with descriptor-relative calls
   that never follow a symlink (no git in the worktree, the index untouched), and also
   puts `.claude/{skills,agents,commands}` back to the base (fix S-A guards those; new or
   unlike entries are removed, changed or missing files rewritten, refused before any
   change past the guard's caps). The guard also compares Claude's `enabledPlugins` and
   `extraKnownMarketplaces`. The CLI's nested `.claude/skills` discovery needs the
   `projectSettings` source, which no session loads since M4S Task 19
   (`--setting-sources=`); `test_hook_guard_skills.py` pins the argv and the CLI's gate.

## Live checklist

**Pending the operator.** Nothing below has run: no real Claude or Codex account, no
server, no `hidepid` mount, no sudo hop, no Telegram. The steps are in deploy/README.md
("M4R live checklist"); the opt-in tests are `tests/live/test_claude_signals_live.py` (L1)
and `tests/live/test_m4r_live.py` (L2, L6). Paste real output in the "Result" column when
it runs, with the date and the host. A mismatch is an open item, never an adjusted fake.

| # | check | expected | how | result |
| --- | --- | --- | --- | --- |
| L1 | Claude usage shape: two turns and a resume | running totals per connection; `usage` per query | `test_claude_signals_live.py` | pending the operator |
| L2 | Codex `thread/tokenUsage/updated` fields | `tokenUsage.total` and `.last`, four count fields | `test_m4r_live.py -k l2` | pending the operator |
| L3 | a 25-minute CPU-bound command (Codex) | no stall; Health card shows the open tool, CPU advancing | by hand | pending the operator |
| L4 | a 15-minute command in the foreground and background (Claude) | record Claude's Bash timeout; no stall | by hand | pending the operator |
| L5 | `git commit` with no `-m`, or `read` | `tool_hung` within `tool_idle_minutes`; the restart works; Telegram notice | by hand | pending the operator |
| L6 | the process probe across users on the server | CPU advances for sbworker's and sbcodex's trees; no `hidepid` | `test_m4r_live.py -k l6` as the daemon user | pending the operator |
| L7 | Claude: a builder edits `.claude/settings.json` hooks mid-session | not loaded mid-session; the next build start is refused | by hand | pending the operator |
| L8 | Codex: does app-server load `.codex/hooks.json`, and re-read it mid-thread? | record; the guard covers start and resume either way | by hand | pending the operator |
| L9 | server: an `after_create` hook through `check-worker hook` | runs as sbworker, worktree writable, `curl` fails | by hand | pending the operator |
| L10 | a 50 000-token cap on a small delivery | the cap question reaches Telegram; Extend continues from the checkpoint | by hand | pending the operator |
| L11 | an event hook that writes its stdin to a file | the payload is exactly the nine keys; a failing script leaves the delivery green | by hand | pending the operator |
| L12 | doctor on the server and the laptop | every M4R line ok or an accepted WARN | by hand | pending the operator |
| L13 | laptop (final fix S-B): a Claude builder's `sleep 600 &` and `nohup sleep 600 &`, then a stop; again with the CLI killed mid-turn | both in the CLI's process group (`ps -o pid,pgid,sess`); none left after the stop or the kill; a command in a group of its own is an open item | by hand | pending the operator |

Things the live run is most likely to change (each fails safe today): the Claude usage
shape (L1: an unparsed shape records an event and leaves caps on what is known), whether a
quiet Codex command session outlives its item and reads as `silent` (Task 3's note, L4),
the CPU reading across users (L6: a missing reading falls back to `tool_overrun`) and
whether a CLI re-reads hooks mid-session (L7, L8: the guard runs at every start and
resume).

## First deliveries' real usage

Pending the first real deliveries. Usage was never recorded before M4R, so the cap defaults (180 agent-minutes,
20,000,000 tokens, 60 dollars) are guesses. After the first real deliveries, copy each
task's `GET /api/tasks/<id>/health` budget (used, cap, extended, `cost_complete`) here
and into the ledger, and tune `config.example/switchboard.yaml`.

## Open items and accepted risks

1. **M4S's fix round is not merged into M4R.** M4R branched from M4S's waves 0-1 and took
   one merge (`6310c5d`). Before the PR, merge `switchboard-m4s` (its fix rounds and
   Task 18) in. Known collision points: `deploy/README.md` and `README.md` (both add
   sections; M4S adds checklist item 19, M4R's is item 20), the config examples (both
   append at the end of `config.example/switchboard.yaml`), the roadmap, the plans README,
   `config.py` fences, `doctor.py` (`run_checks` is rebound at the end of M4R's block) and
   `publication.py`. Migration 8 and 9 do not collide.
2. **`questions_for` orders questions created at the same timestamp randomly** (the E2E
   helper), which can make an assertion about the order of two same-instant questions flaky.
3. **Claude usage after a `/clear` lands on the base segment**, a possible double count
   (Task 16's finding; L1 shows what the real CLI does).
4. **Flaky tests:** `test_stack_kind::test_a_crash_inside_the_findings_write_leaves_nothing`,
   and one E2E after the Task 12 merge that passed on rerun twice.
5. **Wording for cap restarts: fixed in the final review (fix P).** `restart-v1` and the
   manual checkpoint no longer name a cause in their opening ("was stopped by
   Switchboard"); Core's account of the cause follows (Task 12's gap).
6. **A manual run is capped again after Take over (by design: the budget is cumulative).**
   After Take over on a capped delivery the manual run is over the same cap at the next
   tick (Task 12's gap); the cap's Extend, or raising `budget:`, is the way on.
7. **An expired rate-limit window: reworded in the final review (fix P).** The manual
   policy still labels the stall `usage_limit` within `silent_minutes` (Task 15), but the
   question says "its limit window has passed; Continue should work now" instead of
   "limited until <past time>".
8. **A logged-out (unusable) account: reworded in the final review (fix P).** The question
   says "<account> is logged out: run `switchboard account login <account>`" and promises
   no reset; the stored stall cause is still `usage_limit` (a `logged_out` cause would
   need a migration and the dashboard's tables).
9. **`channels/render.action_label` is UNUSED** since Task 13 (kept, per the no-delete
   rule; see the cleanup proposal). `labelled` is live: five call sites in
   `channels/render.py` use it.
10. **Doctor leaves `_doctor/` on the server**, a root-owned directory under the worktree
    root (`hook sandbox`).
11. **Laptop event hooks need a non-group-writable directory chain** (decision 10).
12. **The cap defaults are guesses** (R14, K6); see "First deliveries' real usage".
13. **No live run** (K1-K5 stand until L1-L12 run).
14. **Not built, candidates for follow-ups** (spec §20; not numbered here): per-repo cap
    overrides, networked setup hooks in the builder's namespace, a Codex price table so
    dollar caps need no configuration, an orchestrator digest of stalls (follow-up 001's
    read model and digest).
15. **Scrap has no confirmation step.** "Scrap the delivery" (and Cancel on the cap and
    hook questions) cancels at one tap, on Telegram and the dashboard (final review; not
    built).
16. **Reset times are shown in UTC only** ("2026-10-06 09:30 UTC"), never in the
    operator's zone (final review; not built).
17. **Spec §6.1's "(plan, N changed files)" is not built.** The first-stall notice does not
    say what the step had produced (final review; not built).

## Wave review

None was run. The M4R waves were merged on the controller's per-task checks (each
task's tests, the touched suites, E2E and ruff) and one full-suite gate at `94a7b08`, the
last code wave: 5352 passed, 19 skipped, 1 xfailed, 0 failed (16m37s). The final reviews
below covered the whole branch.

## Final review

Both reviews ran read-only at `0191c85` on M4R's own range (`1293378..0191c85`), after
the gate above.

### Security review: READY WITH FIXES

Nothing M4R adds is a regression. Its main new control, the worktree hook guard, had two
working bypasses, each shown by a probe that failed.

| # | finding | severity | fixed by |
| --- | --- | --- | --- |
| 1 | The guard missed hooks declared in skill and agent frontmatter (`.claude/skills/*/SKILL.md`, `.claude/agents/*.md`); `Skill` was auto-allowed and the CLI runs hook commands outside `decide` | Important (Critical on a laptop) | S-A: any new, changed or removed file under `.claude/{skills,agents,commands}/**` refuses the start; `decide("Skill")` asks when the worktree differs from the base; Claude `env`/`sandbox`, Codex `model_providers`/`sandbox_mode` compared. R: `enabledPlugins` and `extraKnownMarketplaces` compared; nested skill folders are not loaded at all, because every session passes `--setting-sources=` (M4S Task 19), now pinned by a test against the bundled CLI |
| 2 | A fresh manual start after Take over was not guarded | Important | S-B: `_start` guards the task's live build worktree and refuses with the stop-only `hook_config` question |
| 3 | The guard ran before the workspace claim; Claude runs had no process-group kill on a laptop | Minor | S-B: claim first, then guard; laptop Claude CLIs lead their own process group, killed (TERM, then KILL) when the session ends (live check L13) |
| 4 | Telegram offered "Allow these hooks" without showing them | Minor | P: Allow is on the dashboard only; a forged tap answers nothing |
| 5 | `cli_pid` returned a reaped pid, which PID reuse could keep "alive" | Minor | S-B: `None` once the process has exited |

Checked and fine: who can register hooks, event hooks (absolute, root-owned, `env -i`,
`cwd=/`, nine Core-written stdin fields), the guard's symlink, FIFO and hard-link rules,
the heartbeat and process probe, restart prompts (fenced, template hash), usage scoping
per task, `/api/tasks/{id}/health`, and `check-worker`'s hook mode.

### Product review: READY WITH FIXES

The product reviewer ran 20 M4R E2E scenarios, vitest (301), migration 9 on a v8
database, and doctor on fresh and upgraded configs. Fixed by P:

- **P1:** the rollback claim was false (`SchemaTooNew`); step 0 is now a database backup.
- **P2:** the cleanup proposal listed the live `labelled` among the unused code.
- **P3:** long Telegram labels shared one row; a label over 16 characters now gets its own
  row, and Cancel and Stop are alone.
- **P4:** a hook fix needs a daemon restart; the `hook_failed` detail and the README say so.
- **P5:** a finished run's heartbeat kept counting.
- **P6:** a stall question asked for a note Telegram cannot take.
- **P7:** a logged-out account read as a usage limit.
- **Minors:** the expired window text, tokens in millions only from 1,000,000, the
  restart template wording, README fixes, and the health card's error state.

### Fix round

| fix | commit | merged | what |
| --- | --- | --- | --- |
| P | `5ea19c7` | `6a6ef3b` | product P1-P7, the minors, security finding 4 |
| S-A | `11588f3` | `cea63b9` | security finding 1 (skills, agents, commands; `decide("Skill")`) |
| S-B | `f13c521` | `d57b59d` | security findings 2, 3, 5 |
| R | `eb86126` | `cf35f57` | the restore regression below; Restore covers skills, agents and commands; plugins compared; nested skills pinned off |

**M4S merged in** at `4c3e892` (M4S final, PR #20). Conflicts:
- `publication.py`: M4S's exfil scans run before M4R's `before_publish` hooks, so an
  Allow-and-retry does not run the hooks twice.
- `claude.py`: both `model_key_envs` and `own_session`.
- Labels and test blocks: both sides kept.
- READMEs: a three-way merge.

**A regression the merge exposed:** "Restore hook files" ran `git checkout <base> --
<file>` in the build worktree. M4S Task 20's `daemon_git` refuses any command that writes
a task worktree, so Restore failed and no build run started.
`test_m4r_hook_guard_restore` caught it, and a bisect put it at `4c3e892`. Fix R:
- Restore now writes the base content through the guard's verified object reads.
- It never follows a symlink and replaces a hard link.
- A restored file now shows as an unstaged change.

### Final counts

Controller, 2026-10-06:

- **Full suite at `cf35f57`** (every fix and M4S final merged): 6281 passed, 25 skipped,
  24 deselected (live), **4 failed**. Each failure was a test that predated a deliberate
  change merged since:
  - `test_m4b_recovery` (2): fix P puts Cancel on its own Telegram row.
  - `test_codex_signals` (the MCP case): M4S fix A fails a run that calls an unpinned
    server.
  - `test_heartbeat`'s nested-filter control: M4S Task 20 hardened `_git_raw`.
  - All four were fixed in `0a8e7b7`; the only artifact change was `m4b_recovery`'s row
    split. After it, those three files pass (68 tests).
- **`tests/e2e`:** 120 passed, with no artifact drift.
- **ruff:** clean. **OpenAPI:** the generated schema equals `web-ui/openapi.json`.
- **Web UI:** vitest 308 passed. Browser flows `e2e`, `e2e:m4`, `e2e:m4l`, `e2e:m4b` and
  `e2e:m4r`: 1, 2, 1, 1 and 1 passed.
- **Live checklist (L1-L13):** pending the operator.

## Post-implementation cleanup proposal

Propose only; nothing below is deleted. The standing rule: propose what to delete, delete
only after the operator approves.

- **Branches and worktrees, after the PR merges:** `m4r-t1` to `m4r-t17`, the integration
  branch `switchboard-m4r`, `switchboard-m4r-plan`, and the matching directories under
  `.claude/worktrees/` (git shows that directory untracked). Everything on them is in
  `switchboard-m4r`'s history.
- **UNUSED code:** `channels/render.py`'s `action_label` (marked UNUSED since Task 13) and
  its tests, once the dashboard and Telegram have run a release on the shared labels.
- **Fences:** the `# M4R Task <n>` comment fences in shared files can stay until M5 has
  rebuilt the engine around them; remove them with M5's own cleanup.
- **Scratch:** `/tmp/m4r-openapi.json` (the OpenAPI diff), the controller's briefing and
  notes files for M4R, and the E2E harness's throwaway state directories.
- **Server:** keep `<worktree_root>/_doctor/` (doctor reuses it); it is not scratch.
- **Kept on purpose:** follow-up 006 (marked shipped), every artifact under
  `tests/e2e/artifacts/m4r_*`, this record.
