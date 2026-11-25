# Switchboard delivery ledger

The project's running record of **what each milestone was estimated at and what it
actually took**. It exists so planning gets better over time: compare the estimates with
the actuals, find the pattern, and correct the next estimate.

Rules (from the `delivery-ledger` skill, `.claude/skills/delivery-ledger/SKILL.md`):

- **Before work starts**, write the estimate:
  - tasks
  - waves
  - wall-clock hours
  - the weight in the project (share of the total)
- **Never edit an estimate afterwards.** A revised estimate is a new dated line.
- **When a milestone ships**, add the actuals and the main causes of any gap. The gap goes into **Lessons**.
- **Actuals come from recorded facts:** git timestamps, PR times, test counts. Never from memory or an agent's own story.
- Times are wall-clock, from build start (plan committed or build branch created) to PR opened.
  - Idle time where nothing was running is noted, not hidden.
  - Stalls, where agents stopped on limits or account switches, are counted, because they are real cost.

## Project progress

The weight of a milestone is the number of tasks in its plan. It is checked against a
judgement of size; the two agreed within about 2% on 2026-10-05.

| milestone | tasks | done | status |
| --- | --- | --- | --- |
| M1 core | 12 | 12 | shipped (PR #1) |
| M2 Telegram + orchestrator | 14 | 14 | shipped (PR #2) |
| M2b dashboard | 16 | 16 | shipped (PR #3, #4) |
| M3a runtimes | 11 | 11 | shipped (PR #5) |
| M3b personas | 12 | 12 | shipped (PR #6) |
| M3c accounts and GitHub | 14 | 14 | shipped (PR #7) |
| M4 delivery | 27 | 27 | shipped (PR #8 plan, #9 build) |
| M4L Linear intake | 16 | 16 | shipped (PR #12) |
| M4b PR-stack review | 21 | 21 | shipped (PR #13) |
| M4S security hardening | 21 (18 planned + 3 added) | 21 | shipped (PR #20) |
| M4R stall recovery | 17 | 17 | shipped (PR #21) |
| M5 LangGraph | 19 (18 planned + 1 split out; plus 3 budgeted review and fix tasks) | 19 | shipped (PR #27; plan PR #22) |
| cleanup | ~3 (not planned in advance) | ~3 | done (PR #28) |
| release v1.0.0 | ~2 (not planned in advance) | 0 | in progress (CHANGELOG, release notes, version 1.0.0) |
| **total** | **~205** | **~203** | **≈ 99%** of tasks (2026-10-06, M5 and the cleanup shipped; the release is in progress) |

## Milestones

### Backfilled: M1 to M4 (actuals only; no estimate was written down)

**Active time** is the sum of the gaps between consecutive commits on the milestone's PR,
counting only gaps of 90 minutes or less. A gap over 90 minutes starts a new session and
is counted as idle. The method under-counts slightly: it misses the work before the first
commit and the review that happens before a merge. **Calendar** is first commit → last
commit.

| milestone | tasks | commits | +lines | calendar | **active** | min / task | sessions | notes |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| M1 core | 12 | 32 | 5 893 | 2.0h | **2.0h** | 10 | 1 | |
| M2 Telegram + orchestrator | 14 | 30 | 15 450 | 19.2h | **2.4h** | 10 | 2 | overnight idle between sessions |
| M2b dashboard | 16 | 24 + 9 | 32 245 | 3.0h | **3.0h** | 11 | 1 | includes the follow-up PR #4 |
| M3a runtimes | 11 | 26 | 20 318 | 1.7h | **1.7h** | 9 | 1 | |
| M3b personas | 12 | 61 | 15 920 | 50.3h | **3.2h** | 16 | 2 | about 2 days idle between sessions |
| M3c accounts and GitHub | 14 | 71 | 26 098 | 3.0h | **3.0h** | 13 | 1 | |
| M4 spec and plan | — | (PR #8) | — | ~1h | **~1h** | — | 1 | spec, plan and plan review |
| M4 delivery | 27 | 85 | 55 650 | 11.3h | **11.3h** (~8.5–9h without stalls) | 25 (≈ 19–20 without stalls) | 1 | unattended overnight; see the breakdown |

**What the backfill shows:**
- **M1–M3c** ran at about **9–16 minutes per task** of active time, and each milestone took **2–3h**.
- **M4 cost about twice as much per task.** Its tasks were larger (the engine, publication, sandboxed validation). It had two security fix rounds with Criticals. About 2.5h went to stalls.
- **Commits per task rose** from about 2.5 (M1–M2) to 5 (M3b–M3c), then about 3 (M4). Review and fix rounds became a bigger share of the work from M3b on.
- **Rule of thumb for estimates, until real estimate-vs-actual data exists:** 10–15 min per task for small or medium tasks, 20–25 min per task for M4-sized tasks. Add 1.5–2h for the final review and fixes, and add a stall buffer for unattended runs.

**M4 breakdown** (merge timestamps on `switchboard-m4`):

| stretch | time | what happened |
| --- | --- | --- |
| spec and plan | ~1h | including the plan review |
| wave 1 → wave-1b fixes | 21:06 → 00:49 (~3.7h) | security review found a Critical (replace refs) |
| → waves 2–3 | 00:49 → 03:11 (~2.4h) | **stall: usage limit and account switch** |
| wave 3 | 03:11 → 04:02 (~50m) | 6 tasks |
| wave 4 | 04:02 → 05:48 (~1.75h) | dashboard and E2E |
| wave 5 | 05:48 → 06:22 (~35m) | E2E and browser flow |
| final review, 2 fix rounds | 06:22 → 08:12 (~1.8h) | Critical macOS sandbox escape |

### M4L Linear intake (first milestone with an estimate)

| | |
| --- | --- |
| **estimate** (2026-10-05 ~09:30 EDT, mid-build, after 2 of 6 waves) | remaining ~3–4h; total build ≈ 5–6h from 08:15 |
| **actual** | build branch 08:15 → final merge 11:54, record 12:03 EDT: **≈ 3h50m wall-clock**, including two usage-limit pauses and two review/fix rounds. PR #12. |
| **gap and cause** | **~35% under the estimate.** M4L's tasks were small (most took ~15–25 min). Waves started as soon as their own dependencies merged, not when the whole previous wave was done. M4b ran in parallel on the same machine, so the per-agent pace was slower but there was no idle time. The usage-limit pauses cost less than feared, because agents kept running through them. |

Breakdown (merge timestamps):

| stretch | time |
| --- | --- |
| Task 1 | 08:15 → 08:36 (~20m) |
| wave 1 (5 tasks) | 08:36 → 09:00 (~25m) |
| wave 2 (3 tasks), wave-1 security fixes | 09:00 → 09:39 (~40m) |
| waves 3–5 (Tasks 10–16) | 09:39 → 10:44 (~65m) |
| final reviews (security + product) and 24-item fix round | 10:44 → 11:47 (~65m) |
| follow-up fix, verification, record | 11:47 → 12:03 (~15m) |

Size: 16 tasks, 3 review rounds (wave-1 security, final security, final product), 3 production bugs found by E2E or reviews before release. Full suite grew from 3020 to 3570 tests.

### M4b PR-stack review

| | |
| --- | --- |
| **estimate** (2026-10-05 ~09:30 EDT) | 21 tasks, ~6 waves, **5–7h** wall-clock including final review, no stalls |
| actual (2026-10-08) | **~5.0h wall-clock** from the spec commit (`6db4486`, 17:29 EDT) to the final gate (`e8c260a`, 22:31 EDT), one sitting. Build itself ~4.7h. 130 commits, 210 files, +21.1k/−3.4k. **27 planned tasks + 4 unplanned fix tasks** (m4 chat scroll C21, m4b/m5 C28, polish wave C33, final fix wave) + 3-way final review. Fix rounds: 14 tasks needed at least one (T1, T2, T5×2, T14, T15, T16, T20×2, T21, T22, T23, T24, T25, T7, T26). Stalls: one network outage (ENOTFOUND) stalled 4–5 agents ~1–1.5h. Tokens: not measured this run. |
| gap and cause | **About 2h under the 6.5–7.5h estimate.** Causes: (1) maximum parallelism, up to 6 agents in separate worktrees, with merges and reviews overlapping the next wave; (2) Sonnet for most tasks, Opus only for the engine, security-sensitive and large pages; (3) the controller ran the browser gates mid-build and caught 4 regressions early (sheet animation, chat scroll, stale nav, missing redaction check), so the final review found no structural issues, only 1 Critical (a hotkey chord could allow a permission) fixed in one wave. Cost: many fix rounds (14 tasks), because the briefs were written before the code they depended on existed. |

### M4S security hardening

| | |
| --- | --- |
| **estimate** (2026-10-05, before any work; plan `plans/2026-10-05-switchboard-m4s-security.md`) | 18 tasks, 6 waves (0–5), **5.5–7h** wall-clock including the final security review and one fix round (~2h), no stalls |
| basis | waves: 0 ~25m (3 quick fixes), 1 ~50m (5 small or medium tasks), 2 ~1h (proxy, MCP pinning), 3 ~1h (root deploy scripts, M4-sized), 4 ~1h (doctor, 2 E2E), 5 ~25m (docs); starting tasks on their own dependencies (lesson 4) takes ~6.7h down to the band |
| not included | the live checklist on the server (needs the operator: root, real accounts); stalls |
| weight | 18 of ~184 tasks (≈ 10%) |
| actual | **21.6h calendar** (first commit 2026-10-05 13:37 EDT → PR 2026-10-06 ~11:30 EDT), **~6.2h active** by commit gaps (understates parallel work), 4 sessions. Idle or stalled: 1.8h (Oct 5 15:55), 4.3h (usage limit, Oct 5 18:48), 9.2h (usage limit then overnight Mac sleep, Oct 5 23:06), plus a usage limit and an operator pause on Oct 6. Per stretch: build waves 0–5 (Tasks 1–21) Oct 5 13:37 → Oct 6 09:02; full gate 16m47s; final security and product reviews ~1h; fix round A–E, C2, C2b ~2h; final docs and gate ~1h. **Tokens: ~1.0B across 33 agents** (≈ 96% cache re-reads). |
| gap and cause | ~3x the estimate in calendar time; active time near the top of the band. Causes: (1) scope grew 18 → 21 tasks (research report: setting sources, exfil scan, orchestrator queue gating); (2) the final security review was NOT READY (2 Critical, 7 Important), so the "one fix round" became 5 parallel fix agents plus 2 follow-ups; (3) two usage limits and one overnight sleep stalled every agent (~15h idle); (4) token cost: every agent read the whole plan, spec and notes and ran on Opus, so a docs task cost 77M tokens. |

### M4R stall recovery

| | |
| --- | --- |
| **estimate** (2026-10-05, before any work; plan `plans/2026-10-05-switchboard-m4r-stall-recovery.md`) | 17 tasks, 6 waves (0–5), **5.5–6.5h** wall-clock including the final review (security and product) and one fix round (~1.75h), no stalls |
| basis | waves: 0 ~35m (migration, settings, protocol), 1 ~1h (7 parallel tasks: runtime signals, usage, heartbeat, checkpoint, hook runner with a root-script mode, hook guard), 2 ~1h (step stall policy, M4-sized engine work; manual stalls; hook lifecycle), 3 ~1h (caps, doctor, first E2E batch), 4 ~1h (Telegram and dashboard surfaces with a phone flow, second E2E batch), 5 ~25m (docs); starting tasks on their own dependencies (lesson 4) takes ~6.9h down to the band |
| not included | the live checklist (real accounts, the server, a 25-minute test run); waiting for M4S to land if it has not; stalls |
| weight | 17 of ~201 tasks (≈ 8.5%) |
| actual | **~22h calendar** (first commit 2026-10-05 14:36 EDT → PR 2026-10-06 ~12:45 EDT). It overlapped M4S the whole way: both ran on one machine and one account, so they share the same stalls (1.7h, 4.2h, and 9.2h usage limit plus overnight sleep on Oct 5, and a usage limit and an operator pause on Oct 6). **~6.7h active** by commit gaps over the combined range (understates parallel work). Per stretch: waves 0–3 Oct 5 14:36 → Oct 6 08:51 (Tasks 1–12, 14, 15); wave 4 (Tasks 13, 16) and Task 17 by ~10:15; full gate at `94a7b08` 16m37s; final reviews ~1h; fix round P, S-A, S-B ~35m in parallel; M4S merge, its regression and fix R ~1h; final gate ~25m. **Tokens: ~610M across 27 agents.** |
| gap and cause | ~3.4x the estimate in calendar time; active time in the band. Causes: (1) the shared stalls (~15h idle); (2) merging M4S in late exposed one real regression (Restore used `git checkout`, which M4S forbids in task worktrees), which cost a bisect and a fix; (3) the final security review found two guard bypasses (Important), so the fix round had three agents, not one. Cheaper than M4S per task (~36M vs ~48M tokens per task) after the switch to slim briefs and Sonnet for docs and UX fixes. |

### M5 LangGraph

| | |
| --- | --- |
| **estimate** (2026-10-05 ~09:30 EDT) | 18 tasks, ~6 waves, **5–6h** wall-clock including final review, no stalls |
| **revised estimate** (2026-10-06, before any work; plan and spec revised against `dbcbc62` after M4S and M4R) | **19 build tasks** (0–18) plus 3 budgeted review and fix tasks (19 security review, 20 product review, 21 fix round): 22 listed; **8 waves** (0–7); **8–10h active** including the reviews (~1h, parallel) and one fix round (~1.75–2h); **+3h stall buffer** for one usage-limit stall → **11–13h calendar**; **~0.45–0.65B tokens** (12 Opus agents at ~25–40M with slim briefs, 10 Sonnet agents at ~5–15M, controller ~50–100M) |
| basis (2026-10-06) | critical path T2 30m → T4 40m (after T1) → T7 60m → T8 75m → T10 45m → T12 parity 90m (two passes over every `test_m4*` E2E, now including M4S and M4R) → reviews 60m → fix round 105m → final gate 40m ≈ 9.1h. Larger than the first estimate because the drift audit added three design rulings in the engine (node-scoped locks, a no-progress guard, Core-recorded thread ends), a `close` node, eight security requirements, a parity pass over twice as many scenarios, and a budgeted fix round (rates: every final security review so far found real issues). Starting on own dependencies (T7 without T3, T14/T15 early) is already in the path. |
| not included (2026-10-06) | the network fetch Task 1 needs (`langgraph-checkpoint-sqlite` is not in the uv cache); the live checklist (the host); an overnight sleep; a second fix round if the security review finds a Critical (+1–2h) |
| weight (2026-10-06) | 19 of ~205 tasks (≈ 9%) |
| actual | **~4.1h wall-clock** for the whole build, both final reviews and the fix round: 2026-10-06 12:54 EDT (pins, `3a5e7fb`) → ~17:00 (fix round merged, `95a335c`). One sitting, no gap over 90 min, with one usage-limit pause inside it. The final gate (~45 min) and the PR come on top. Per stretch: wave 0 (T0–T2, controller ran `uv lock` online once) 12:55–13:25; waves 1–2 (T3–T7, T18) to ~14:25; wave 3 (T8) and the engine wave review with its fix (5 findings) to ~15:15; wave 4 (T9–T11) and wave 5 (T12–T16) to ~16:20 (with the pause); T17 docs, the security and product reviews and fix groups A/B/C in parallel to ~17:00. **Tokens: ~325M across 29 agents**, the planning agents included (re-plan 27M, drift audit 22M). The biggest agent was 27M; build agents averaged ~11M. |
| gap and cause | **About half the estimate in time, and about half to two thirds of it in tokens.** Causes: (1) **slim briefs.** Each agent got the 79-line shared context, its own task section and the as-built notes, never the 2,800-line plan; per-agent tokens fell from ~30M (M4S) to ~11M. (2) **Sonnet** for 12 of 29 agents: docs, E2E-only, dashboard and mechanical work. (3) **Waves merged on a side branch** (`m5-w1`) while the gate ran on the integration branch, so no wave waited on a gate. (4) **Bugs found early:** the wave review after T8 and the controller's single fix agent kept the E2E tasks free of engine edits, and no E2E task found an engine bug. (5) **Fewer stalls:** one usage-limit pause, resumed cleanly. The estimate's 3h stall buffer and the second fix round were not needed. |

### Repolish (phone-first, chat-first dashboard; PR #49)
| | |
| --- | --- |
| **estimate** (2026-10-08 ~21:50 UTC, before any build) | Phases 0–1: **13 tasks**, 5 waves (plan `2026-10-08-switchboard-repolish-p01.md`). Phases 2–5: **~14 tasks (not planned yet)**, ~4 waves. Total **~27 tasks, ~9 waves**. At the M5 rate (~13 min and ~11M tokens per task, waves in parallel worktrees): **~5–6h active** including one final review and one fix round (~1.5–2h); **+1.5h stall buffer** → **6.5–7.5h wall-clock**; **~0.3–0.4B tokens**. Phases 2–5 spec+plan by a fork in parallel with wave 1 (~45 min, off the critical path). |
| basis | critical path T1/T2 → T4 → T5/T6 → T7 → T12 (browser flow over every old Playwright suite) → Phases 2–5 waves → final review → fixes. Front-end heavy: more Sonnet. |
| weight | ~27 of ~232 tasks (≈ 12%) |
| actual | |
| gap and cause | |

### CLI-style Chat (PR #83; plan `2026-10-20-switchboard-cli-style-chat.md`)
| | |
| --- | --- |
| **estimate** (2026-10-20, before delivery 1's build) | Delivery 1 (tokens and the Chat test world, plan `2026-10-20-cli-chat-delivery-1.md`): **2 tasks**, 1 agent, **~1.5h** wall-clock including the full checks; deliveries 2–5 not estimated yet (nine tasks in the five-delivery plan) |
| basis | one token test and one fenced token block; one seed with a pytest E2E and a small Look spec; at the M5 rate (~13 min a task) plus the full `pytest`, `e2e:look` and build runs (~45 min) |
| weight | 9 tasks for the five deliveries (2 of them in delivery 1); the project total was not recounted |
| actual | |
| gap and cause | |

### 047 Jam (PRs #139–#142; plan `2026-11-03-jam-plan.md`)
| | |
| --- | --- |
| **estimate** | **no estimate recorded before the build** (a slip). Written afterwards, 2026-11-03 14:37 CET, from the rates: 9 tasks at ~13 min plus a review and fix round of 1.5–2h, so **~3.5–4h**, ending about 17:30–18:00 CET |
| actual | **~1h10m wall-clock** (plan from ~13:58 CET; first build commit 14:05; last task commit 14:46; four stacked PRs open about 15:06). One fork agent built natively, with no subagents (a fork cannot start them), and reviewed each task before the next. **~0.5M reported tokens.** One stop at the 200-turn limit, which resumed by itself with no stall time |
| tests | unit tests; three E2E worlds with committed artifacts (`jam_session`, `jam_distil`, `jam_publish`); the plan docs PR E2E; vitest 1353 passed; Look at phone and desktop width, light and dark, with axe. **The touched tier was not completed:** it selected 340 files because `core/runs.py` and the persona seed are imported nearly everywhere, and it was stopped at 6% after about 45 min. Its 5 early failures were fixed; 1 failure (`evals/set.yaml` missing) is the same on main. Not live-checked: a real Claude resume and a real `gh pr create` |
| gap and cause | about 3x faster than the rate. A spec split into small fenced tasks and one agent holding the whole context cost far less than per-task subagents re-reading context. The cost moved into checks: no full touched tier and no live check |
| weight | 9 tasks of the 8-item build queue (047, 051, 048, 050, 049, 028, 030, 034; about 53 tasks) ≈ 17% |

### 051 Orchestrator chat sessions (spec PR #138)
| | |
| --- | --- |
| **estimate** (2026-11-03 ~15:15 CET, before the plan) | **~6 tasks** in 2 slices (data and brain; UI), stacked on 047's #142 for the sidebar. One agent with per-task review. **~1.5–2h** wall-clock (plan 15 min, build ~1h at the 047 rate with some margin, review and fixes 30–45 min); **+30 min** if `orchestrator/agent.py`'s session paths need more than the kv mirror |
| basis | the 047 actual (~8 min a task with one agent, natively) and the M5 rate (~13 min a task) as the upper bound |
| weight | ~6 of ~53 queue tasks ≈ 11% |
| actual | |
| gap and cause | |

### Build queue, 2026-11-03 (one item at a time, one agent per item, light tests)
Actual wall-clock is from the plan or first build commit to the last PR opened, taken from git and the PRs. Estimates written before the build are marked "(pre)"; the others were written after the build started.

| item | tasks | estimate | actual | PRs | notes |
| --- | --- | --- | --- | --- | --- |
| 047 Jam | 9 | 3.5–4h (post) | ~1h10m | #139–#142 | see its own section |
| 051 Chat sessions | 5 | 1.5–2h (pre) | ~35 min | #145, #146 | 6 fix rounds; conflicted with the nav PR, restacked by the main session |
| Nav reorganization | ~3 | not estimated | ~15 min | #147 | Sonnet; a stash mix-up across worktrees, nothing lost |
| 048 Agents + terminal look | 9 | 1.5–2h (pre) | ~40 min | #149–#151 | restack onto 051 by one agent (~8 min) |
| 050 Situation card, Retry, Resume, Start over | 10 | 1.5–2h (pre) | ~35 min | #152–#154 | left two pinned tests red on main (tool count, prompt hash); fixed inside 049's stack |
| 049 MCP install from chat | 12 | ~2h (pre) | ~55 min | #156–#160 | security self-review found and fixed 5 leaks |
| 028 Failure classes | 5 | ~45 min (pre) | ~15 min | #161 | stacked on 049 so migrations 33 and 34 land in order |
| 030 Context hand-off | 4 | ~45 min (pre) | ~15 min | #162 | design change: a new run instead of reviving a stopped one |
| 053 Look specs green | — | not estimated | ~1h40m | #163, #164 | 33 failures → 0, 8 product bugs fixed; about 10 full Look runs at 4–5 min each |
| 034 Gate (code part) | 8 | ~45 min (pre) | ~20 min | #165 | the 8 live checks are the operator's |

**Gap and cause:** the actuals ran about 2.5–3× faster than the estimates. One agent per item built natively and reviewed each task before the next, with specs and plans written in the morning and light tests. The cost moved to three places:
- **Integration.** Restacks after squash merges, migration ordering, and pinned tests broken by one PR and fixed in another. The main session did this captain work by hand, about 1h in total.
- **Look runs.** These were the slowest checks.
- **No live checks.** Nothing was checked live (the 034 gate).

**Tokens:** about 0.2–0.5M reported per item agent, about 3.5M for the day across agents.

### 091 Native tasks (plan `2026-11-25-091-native-tasks.md`, branch `091/build`)
| | |
| --- | --- |
| **estimate** (2026-11-25 18:22) | 9 tasks, 4 waves, weight 22 (L3 ×3, M2 ×3, S1 ×3, final 4); build ready ≈ 00:15–01:30 with a 20–30% stall buffer |
| actual | 18:10–23:15, about 5h05 wall-clock, no stalls. Wave 1 35 min; Wave 2 2h05 (Task 3 took 5 fix rounds); Wave 3 50 min; Wave 4 25 min; final review 26 min, fix wave and follow-ups 1h40 |
| gap and cause | About 1h–2h15 under the buffered estimate. Over in Wave 2 by ~1h: the plan's hand-written command reader was the wrong design and needed five rounds and a pre-push hook. Under elsewhere: parallel worktrees per wave, and waves started before the previous gate finished. |

## Rates (update as data comes in)

- **A clean wave** of 3–6 parallel tasks: **~25–50 min** for small tasks (M4L), **~1–1.75h** for M4-sized tasks.
- **Final review plus fixes:** **~1.5–2h** per milestone. Every final security review so far has found at least one Critical or several Important items, so budget for it rather than hoping.
- **Stalls:** **~2–3h** lost in one overnight run (M4). Without a stall watch, a stall lasts until a human notices. M4S: ~15h idle across two usage limits and one overnight sleep.
- **Security fix round:** M4S's took **~2h with 5 parallel fix agents** after a NOT READY verdict; budget 2–3h when the review finds a Critical.
- **Tokens per task agent:** **35–80M** (120–220 calls, each re-reading a 300–450k context) with full-document briefs on Opus; slim briefs on Sonnet ran **140–280k** reported tokens for a docs task (M4R Task 17, M4S final docs).
- **M5 (slim briefs, Sonnet for 12 of 29 agents, waves merged on a side branch):** ~11M tokens per agent on average; 19 build tasks plus a wave review, two final reviews and a 3-group fix round in **~4h** wall-clock. Use this as the rate for well-planned milestones: about **13 minutes and 11M tokens per task**.
- **The build queue of 2026-11-03:** about **15–55 min per item** (4–12 tasks) with one agent per item, plus about 10–20 min of the main session's captain work per item when stacks or migrations interact. Look-heavy work runs at about 4–5 min per full suite run.
- **One agent built natively with small fenced tasks (047 Jam, 2026-11-03):** about **8 min a task including per-task review**, and ~0.5M reported tokens for 9 tasks. It is much cheaper than per-task subagents, but the touched tier is not a 5-minute check when shared modules change.

## Lessons

1. **Write the estimate before starting.** M1–M4 can only be backfilled, so there is nothing to calibrate against yet. Started with M4L.
2. **Stalls cost more than slow tasks.** Watch actively for agents that make no progress (follow-up 001).
3. **Security reviews find real Critical issues in most milestones.** Budget a fix round every time.
4. **Start each task as soon as its own dependencies are merged**, instead of waiting for the whole previous wave, saved ~30–60 min per wave in M4L.
5. **Running two milestones in parallel works** when the later one's early waves don't touch the files the earlier one is still changing. Merge the earlier milestone into the later one as it lands. M4b's waves 0–2 overlapped M4L's waves 3–5 and saved about 3h.
6. **Final reviews keep finding real issues even after wave reviews**: M4L 0 Critical but 4 Important, M4b 1 Critical. Keep budgeting a fix round.
7. **Token cost is context size × calls, not the number of parallel agents.** Give each agent only its plan section and the notes it needs, put docs, E2E-only and mechanical work on a cheaper model, and start a fresh agent instead of resuming a bloated one (M4S: ~1.0B tokens; a docs task alone cost 77M).
8. **Merging parallel fix agents needs a check of shared helpers.** M4S fix A's published-text scan relied on a flag that fix D changed; the merge's touched-suite run caught it. Run each fix's own tests after merging the next one.
9. **Merge an earlier milestone's final fixes into a later one before the later one's gate, not after.** M4R's Restore called `git checkout` in a task worktree, which a late M4S fix forbids; the M4R tests caught it only after the merge. Merge as each fix group lands.
10. **Brief the agents slim, and keep engine fixes with one agent.** Give every agent the shared context, its own task section and the as-built notes. E2E agents report engine bugs and never patch them, and one agent fixes them all. M5 ran at about half the estimate in time and a third of M4S's tokens per agent.
11. **Merge waves on a side branch while the gate runs on the integration branch,** then fast-forward. No wave waits for a 20–30 minute gate.
12. **The touched tier is not always light.** A change to `core/runs.py` or the persona seed selects about 340 test files. That ran 45+ min and was stopped at 6% (047). Plan tasks so shared-module changes are small and fenced, and say up front which test files prove them, instead of relying on the touched tier.
13. **Record the estimate before the build, every time.** 047 started without one and had to be estimated afterwards.
14. **Squash merges break stacks.** After the bottom of a stack is squash-merged, rebase the next branch with `--onto origin/main <old base>`, never a plain rebase. Merging a stack top-down (each PR into its base, the bottom one into main last) avoids the problem entirely.
15. **A PR that changes a pinned list must update the pin in the same PR.** 050 added three orchestrator tools and left the tool-count and prompt-hash pins red on main. Pin tests belong in each item's named tests.
16. **Order migrations by stacking.** Two open PRs with migrations 33 and 34 are stacked, so 34 can never land first.
17. **Do not plan a guard as a deny-list reader of shell lines.** 091's floor was bypassed in every review round until the push rules moved to where git itself runs them (a `pre-push` hook). Enforce at the boundary that sees the real effect; keep a reader only for clear early refusals.
