# Switchboard Phase 5a (the learning loop, stage A): execution record

Companion to the [Phase 5a plan](2026-10-14-switchboard-p5a-learning-loop.md) and the [roadmap](../followups/README.md). The plan says what was intended. This record says what was built, how the build ran, what the reviews and gates found, and what is still open. Where the plan and the code differ, this record describes the code.

Phase 5a is the first slice of "Switchboard working on itself": it finds ideas on spare quota and the operator chooses which to act on. Nothing changes by itself. It was once called 2d. It ships as one PR (#65) from `switchboard-p5a`, the top of a stack: main (with Phase 3), then 2e (#61), 2b (#63), 2c (#64), then 5a. Its migration is 19, after 2b's 17 and 2c's 18.

## What was built

| Task | What | Size | Notes |
| --- | --- | --- | --- |
| 1 | Migration 19 (`improve_findings`, `improve_spend`), `ImproveSettings`, `improve/store.py`, `ImproveWorld` | S | Spend weeks are ISO weeks in UTC; a naive time is refused |
| 2 | The bucket list: `improve/bucket.py`, `switchboard improve bucket show/edit/sync`, `GET/PUT /api/improve/bucket` | M | A markdown checklist; each line becomes a backlog item; a finished item is ticked in the file; saves carry an etag, so a stale save is refused |
| 3 | The transcript Miner: `improve/miner.py` | L | Reads Claude and Codex session logs on this machine and looks for repeated commands, repeated first reads, failing calls and long look-only stretches. Stores only redacted shapes |
| 4 | Labelling with a cheap model: `improve/label.py`, shared `core/model_call.py` | M | `model_call.py` is the shared tool-less model call (ruling X2); the Phase 2a judge moved onto it with its behaviour unchanged |
| 5 | Scout and pasted ideas: `improve/scout.py`, `prompts/scout-v1.md`, the Scout persona | L | Scout searches the web and opens pages, nothing else. Its answer is data: each idea is stored as `new`, links must be https and are stored as plain text |
| 6 | The UX reviewer: `improve/ux.py`, `improve/demo.py`, `web-ui/scripts/ux-capture.mjs` | M | Opens a demo copy of the dashboard at phone and desktop size and runs axe. The model step is not switched on yet (R12) |
| 7 | From finding to work: `improve/proposals.py` | M | Start makes an ordinary delivery draft; prompt and instruction changes need a second, separate yes; a finished delivery marks the finding done |
| 8 | The Improve page at Settings → Improve, with its API | M | A Settings group, not a fifth tab (R13) |
| 9 | Scheduling on spare quota: `improve/schedule.py`, `improve/spare.py` | M | Four jobs (Miner, Scout, UX, bucket list) under one spare-quota gate and a weekly dollar cap |
| 10 | Docs: HOW-IT-WORKS §4d, followups (L-P5a, 024), roadmap | S | |

Not built, still to plan: CC6 `send_feedback` (plan Task 11) and the 004 job catalogue (plan Task 12).

## Method

- **Subagents.** Implementers ran on Sonnet. Reviews ran on Opus for the privacy and security-heavy tasks (3, 5, 7) and the final review, Sonnet for the rest, and Haiku for scoped re-reviews. Small fix rounds were sometimes checked by the controller reading the diff and its new test, instead of a third re-review; each such case is a ruling with its cost if wrong.
- **Parallel worktrees.** Each task had its own `p5a-tN` branch with fenced edits to shared files (`# P5a Task N`). Five phases (2b, 2e, 3, 2c, 5a) were built at the same time, so cross-phase rulings X1 to X5 fixed migration numbers, the shared model call, the UI order and the merge order.
- **Dependency-driven starts.** Tasks 2, 3 and 6 ran together; Tasks 5 and 7 started as soon as Task 2 merged; Task 4 waited for Task 3; Task 8 waited for the 2e components (X3, X5).
- **A rate-limit pause** on 2026-10-14 around 14:40 ET stopped every agent; each was resumed where it was.
- **Stacking.** Per X5, 2e merged into 5a first. At the end, 5a merged `switchboard-p2c` (which carries 2c, 2b, the newer 2e and main), and the whole stack had one full final test here.

## Gates

| Gate | Head | Result |
| --- | --- | --- |
| Merge check after 2e | `026e2a96` | One p5a test failed once in four runs (name not captured); ruff and vitest 971 green |
| Gate run 1 | `e3c46fa9` | tsc, ruff, vitest 971, e2e p2e/p5a/m4/m4l/m4b/m4r/m5/p1/p2/m2b green. rp failed on a stale `rp_browser` artifact (the new Settings → Improve row); regenerated. The full pytest did not start (an unsupported `--timeout` flag) |
| Gate run 2 | before `eabcf6c5` | Full pytest 7,081 passed, 8 failed. Seven were persona-list tests that Task 5's Scout preset broke; one was the known `test_stack_kind` flake. The p5a flake was named: `test_p5a_label::test_waits_without_account_or_spare` (1 in 15) |
| Gate fix | `eabcf6c5` | Scout hidden from the orchestrator (R14); persona tests updated; p5a tests now touch the database only on the daemon loop (0 of 30 failures sequential, 0 of 30 under load) |
| Gate run 3 | `eabcf6c5` | Full pytest 7,087 passed, 2 failed: both `test_account_health` timeout tests, which pass 3 of 3 alone (load, three suites on the machine). Gate green |
| Final fixes | `42d4efa8` | Full pytest 7,093 passed, 1 failed (the `test_heartbeat` planted-repo flake, 3 of 3 alone). P5a E2E 43 passed |
| Final fixes, round 2 | `cd493663` | Rule-of-two exemption made conditional; toast layer above dialogs |
| **Full stacked run** | `e960af66` + fixes | main + 2e + 2b + 2c + 5a, one full test for the whole stack; see below |

### The full stacked run

Run on 2026-10-15 on the merge commit `e960af66` (5a merged with `switchboard-p2c`), with the fixes below on top. The Playwright suites ran one after another while the full pytest ran, so the machine was loaded.

| Suite | Result |
| --- | --- |
| `uv run pytest -q` | 7,454 passed, 12 failed, 25 skipped, 39 deselected (live), in 1 h 50 min |
| `uv run ruff check .` | clean |
| `tsc --noEmit` | clean |
| vitest | 1,065 passed, 1 failed (of 1,066; 95 files) |
| e2e:p2e | 47 passed, 1 skipped |
| e2e:p2b | 2 failed, then 2 passed after the fix |
| e2e:p2c | 8 passed |
| e2e:p5a | 2 passed |
| e2e:m4 | 2 passed |
| e2e:m4l, m4b, m4r, m5 | 1 passed each |
| e2e:rp | 4 passed |
| e2e:p1 | 4 passed |
| e2e:p2 | 2 passed |
| m2b (`playwright test m2b.spec.ts`) | 1 passed |

What failed, and why:
- **11 Phase 3 eval tests** (`test_p3_eval_run` 6, `test_p3_review_evals` 5): a real merge bug. The newer 2e added a `tool_id` argument to the runtime's `tool_use` callback; Phase 3's eval `ToolLog` wrapper did not take it, so every eval run with a tool call failed. `ToolLog.tool_use` now takes `tool_id` and passes it on (`# P5a x P3`). Both files then passed (15 of 15). The fix was then moved down the stack to 2e (#61, `018d343f`), where the bug first appears, so each PR is green on its own.
- **e2e:p2b, both projects:** the p2b spec looked for the plan bar as a `toolbar`; the newer 2e made it a `group`. The spec now uses `group`; both projects then passed. This fix was also moved down to 2b (#63).
- **`test_m4r_long_command`:** a known load flake; passed 3 of 3 alone.
- **vitest `ChatUi.test` "older long replies fold":** time of day. The run started at 00:47; this test and "a group shows its sender and time once" fail just after local midnight. Both passed 3 of 3 alone at 01:01, and 3 of 3 with the clock moved to another time zone (item 024).
- In an earlier vitest run during the merge, `themeContrast` failed because 2b's `.github-error` used the retired `--warn` token; fixed in the merge commit.

Screenshots: the committed 2e, 2c and 5a screenshots predated the newer 2e screens, so 76 that show real layout changes were kept from this run; 8 that differed only by run-to-run noise (under 0.2% of pixels, same size) were restored. No E2E JSON artifact changed.

## What the reviews found

The reviews caught a real bug in 8 of the 10 tasks:

- **Task 1:** the spend week was not computed in UTC, so a week could split at local midnight.
- **Task 2:** a stale dashboard save could re-add finished work; adding an item and its mapping were two transactions (a crash left a duplicate); a sync and a concurrent save could lose one of them.
- **Task 3 (privacy):** six ways a secret survived redaction: a flag with the value attached, JWTs, email addresses, other users' home paths, secret files named as first reads, and a too-coarse retry key. Subagent session ids could also collide.
- **Task 5:** malformed Scout JSON turned report bullets into findings; the 2,000-character cut dropped every finding; Scout could become the default planner; its spend was counted only at collect, with no budget and no timeout.
- **Task 6:** the spare-quota gate ignored a waiting delivery, and the capture result was parsed without defence.
- **Task 7:** a start and a dismiss at the same time could make two deliveries; a cancelled draft was reused forever; a finding whose delivery failed stayed stuck as started. Fix round 2 caught one more stuck case (a restart that relinked a draft).
- **Task 9:** Scout bypassed the shared spend gate; the Miner walked files on the event loop; one failing step stopped the rest; the smoke test did not test the default settings.
- **Task 10:** the docs claimed restart and dismiss of a started idea were on the page (they are API-only) and that Scout could read local notes.

**The final review** (Opus) found no Critical issue and five Important ones, all fixed:
- **Scout had Read on top of the web tools.** With untrusted web pages (A), the repository (B) and a way out (C, WebFetch), all three Rule-of-Two legs were present. Scout now has WebSearch and WebFetch only, and the policy denies everything else outright (R15).
- **Scout's spend was not bounded by the weekly cap,** because usage arrives only at the end of a turn. Each Scout run now carries the SDK's hard budget, on a capped model and effort (R16).
- **Scout's idle summary woke the orchestrator** and sat in snapshots, so web text could reach Telegram. Scout runs no longer wake the orchestrator and are left out of snapshots (R17).
- **A started Scout or pasted idea gave the builder only its title.** The brief now carries the cleaned summary and link inside the fenced block (R18).
- **The 2c merge steps were not recorded.** They are now in the ledger and were followed in the stack merge below.

The re-review of those fixes found two more: the rule-of-two exemption for Scout's web tools was unconditional (a Scout that regained Read would still read as safe), and toasts sat under every dialog's scrim (sonner's toast section had no z-index). Both were fixed in `cd493663` with tests that fail without the fix.

### The stack merge (`switchboard-p2c` into 5a)

The merge had 23 conflicting files. Every conflict kept both phases' intent:
- **Migrations:** 17 (2b), 18 (2c), then 19 (5a) last; 19's CHECK keeps `'agent'`.
- **Safety in the policy and the Claude runtime:** both 5a's web-only Scout deny (`allowed_tools`) and 2c's helper deny-by-default (`helper_tool`, `helper`) are passed and checked.
- **Personas:** `persona_resolve` keeps both filters (not Scout, not a helper preset). The preset order is Planner, Builder, Reviewer, Stack Reviewer, Helper Reviewer, Helper Researcher, Scout; the tests and the m3b artifact follow it.
- **Scout never asks for helpers (new, `# P5a x P2c`):** 2c's `_helper_allowed` refuses a Scout run, so Scout gets neither the `switchboard_worker` server nor `request_agent`, and the policy denies `request_agent` to Scout's profile anyway. A pin test covers all three and fails without the fix.
- **Two models named `HelperOut`:** 5a's Improve page model is now `ImproveHelperOut`, so the API schema keeps 2c's helper row type.
- **2e retired the `--warn` colour token;** 2b's GitHub error line now uses `--attention`, as the Linear one does.
- **Docs:** HOW-IT-WORKS is numbered 4a PR watcher, 4b GitHub issues, 4c Evals, 4d Improve; the followups' Phase 0 row adds L-P5a and the Phase 7 row lists 024 and 027.
- **After the full run:** Phase 3's eval `ToolLog` takes 2e's `tool_id`, and the p2b browser spec finds the plan bar as a `group` (see the gates).
- **Scout's prompt test** now names roadmap item 009, because 010 shipped in 2b and left the roadmap.
- `openapi.json` and `schema.d.ts` were regenerated.

## Rulings

Every ruling is in the ledger with its cost if wrong. The ones that change behaviour:
- **R6:** starting a finding is claimed atomically in the database, and every state write checks the state it expects; a finding whose delivery failed may be dismissed or restarted.
- **R7:** Scout's network stays closed on servers until the operator sets up an allowed route out.
- **R9:** Scout's full answer is read uncut (up to 64 KB) from its run's record, rather than giving Scout a Write tool.
- **R10:** a finding left in `starting` by a crash is mapped at startup by its delivery: live to `started`, delivered to `done`, none or dead to `new`.
- **R12:** the UX reviewer's model step stays off until the shared model call takes images.
- **R13:** Improve is a Settings group at `/settings/improve`.
- **R14:** Scout shows in the Personas list but is hidden from the orchestrator and from persona pickers.
- **R15 to R18:** Scout is web-only, hard-budgeted, never wakes the orchestrator, and a started idea's brief carries its summary and link.
- **R19:** the toast z-index fix lands in this PR, the top of the stack, rather than in 2e.

## Still open

- **Live checks (Phase 0, L-P5a):** a real Scout run on spare quota (on a server, after an allowed route out is set up); a real Miner report from real transcripts with only redacted shapes; a UX run with a real browser; start one finding, dismiss one, and check the weekly notice arrives once.
- **Deferred minors** are collected as roadmap item 024: the UX model step, restart and dismiss from the page, Scout on servers, the weekly-cap overshoot when calls overlap, Miner redaction gaps in shell-built commands, Scout spend lost when its process dies mid-turn, and two time-of-day `ChatUi` tests.
- **Next:** CC6 `send_feedback` and the 004 job catalogue (the rest of 5a), then stage 5b.
