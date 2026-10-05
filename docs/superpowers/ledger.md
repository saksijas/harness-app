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
| M4b PR-stack review | 21 | 21 | final fix round (PR #13) |
| M4S security hardening | 18 | 0 | planned (spec and plan written) |
| M4R stall recovery | 17 | 0 | planned (spec and plan written) |
| M5 LangGraph | 18 | 0 | planned |
| cleanup and release | ~5 (not planned yet) | 0 | — |
| **total** | **~201** | **143** | **≈ 71%** (2026-10-05, M4b done; M4S and M4R added) |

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
| actual | |
| gap and cause | |

### M4S security hardening

| | |
| --- | --- |
| **estimate** (2026-10-05, before any work; plan `plans/2026-10-05-switchboard-m4s-security.md`) | 18 tasks, 6 waves (0–5), **5.5–7h** wall-clock including the final security review and one fix round (~2h), no stalls |
| basis | waves: 0 ~25m (3 quick fixes), 1 ~50m (5 small or medium tasks), 2 ~1h (proxy, MCP pinning), 3 ~1h (root deploy scripts, M4-sized), 4 ~1h (doctor, 2 E2E), 5 ~25m (docs); starting tasks on their own dependencies (lesson 4) takes ~6.7h down to the band |
| not included | the live checklist on the server (needs the operator: root, real accounts); stalls |
| weight | 18 of ~184 tasks (≈ 10%) |
| actual | |
| gap and cause | |

### M4R stall recovery

| | |
| --- | --- |
| **estimate** (2026-10-05, before any work; plan `plans/2026-10-05-switchboard-m4r-stall-recovery.md`) | 17 tasks, 6 waves (0–5), **5.5–6.5h** wall-clock including the final review (security and product) and one fix round (~1.75h), no stalls |
| basis | waves: 0 ~35m (migration, settings, protocol), 1 ~1h (7 parallel tasks: runtime signals, usage, heartbeat, checkpoint, hook runner with a root-script mode, hook guard), 2 ~1h (step stall policy, M4-sized engine work; manual stalls; hook lifecycle), 3 ~1h (caps, doctor, first E2E batch), 4 ~1h (Telegram and dashboard surfaces with a phone flow, second E2E batch), 5 ~25m (docs); starting tasks on their own dependencies (lesson 4) takes ~6.9h down to the band |
| not included | the live checklist (real accounts, the server, a 25-minute test run); waiting for M4S to land if it has not; stalls |
| weight | 17 of ~201 tasks (≈ 8.5%) |
| actual | |
| gap and cause | |

### M5 LangGraph

| | |
| --- | --- |
| **estimate** (2026-10-05 ~09:30 EDT) | 18 tasks, ~6 waves, **5–6h** wall-clock including final review, no stalls |
| actual | |
| gap and cause | |

## Rates (update as data comes in)

- **A clean wave** of 3–6 parallel tasks: **~25–50 min** for small tasks (M4L), **~1–1.75h** for M4-sized tasks.
- **Final review plus fixes:** **~1.5–2h** per milestone. Every final security review so far has found at least one Critical or several Important items, so budget for it rather than hoping.
- **Stalls:** **~2–3h** lost in one overnight run (M4). Without a stall watch, a stall lasts until a human notices.

## Lessons

1. **Write the estimate before starting.** M1–M4 can only be backfilled, so there is nothing to calibrate against yet. Started with M4L.
2. **Stalls cost more than slow tasks.** Watch actively for agents that make no progress (follow-up 001).
3. **Security reviews find real Critical issues in most milestones.** Budget a fix round every time.
4. **Start each task as soon as its own dependencies are merged**, instead of waiting for the whole previous wave, saved ~30–60 min per wave in M4L.
5. **Running two milestones in parallel works** when the later one's early waves don't touch the files the earlier one is still changing. Merge the earlier milestone into the later one as it lands. M4b's waves 0–2 overlapped M4L's waves 3–5 and saved about 3h.
6. **Final reviews keep finding real issues even after wave reviews**: M4L 0 Critical but 4 Important, M4b 1 Critical. Keep budgeting a fix round.
