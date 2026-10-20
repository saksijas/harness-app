# 031 design B: runbook and estimates (built by Switchboard itself)

**Date:** 2026-10-21. **Plan:** [2026-10-19-switchboard-031-orchestrator-composes.md](2026-10-19-switchboard-031-orchestrator-composes.md). **Pre-flight:** [2026-10-19-switchboard-031-preflight.md](2026-10-19-switchboard-031-preflight.md) (158 rows checked, F1–F30; the plan already carries every ruling). **Spec:** [../specs/2026-10-19-orchestrator-composes-workflows-design.md](../specs/2026-10-19-orchestrator-composes-workflows-design.md).

The operator runs this build through Switchboard (Deliver), not through an outside agent session. Each plan task is one Switchboard delivery, one branch and one PR off main. The operator merges each PR, and a wave starts when the waves it waits on are merged.

## Base (W0): done

- Merged to main: #84 (`change_config`, migration 24), #88 (orchestrator control, t_82c55ee3b3dd), #90 (`push_branch`), #91, #93. Main is at `868e2d18`.
- **F26 re-check against main:**
  - migration 24 is the latest, so B's first migration is **25**;
  - `core/config_changes.py` has `DENIED`, `SENSITIVE` and `sensitive_keys()`;
  - `orchestrator/push_branch.py` has `push_task_branch(core, config, task, ...)`;
  - the CI question kind the plan calls `CI_KIND` is `orchestrator/push_ci.py`'s `GATE_KIND = "gate.push_ci"`.

## How to start a task in the app

Create one delivery per task, in wave order, on repo `harness-app`. Give it this brief, with N filled in:

> Implement **Task N** of `docs/superpowers/plans/2026-10-19-switchboard-031-orchestrator-composes.md` exactly. The plan is already written and reviewed. Your plan step only restates Task N's steps; do not redesign. Read the plan's Global Constraints, Interfaces B consumes, Rulings, Pre-flight rulings and Task N; do not read other tasks except their Interfaces blocks. Fence every shared-file edit `# 031 Task N` … `# end 031 Task N`. Follow AGENTS.md: tests first, E2E in `switchboard/tests/e2e`, committed artifacts. Never run real Chrome in tests (`--deselect tests/test_mockup_render_chrome.py::test_a_real_browser`).

Tasks in the same wave can run at the same time, as separate deliveries. Their shared files are fenced, so the merges stay mechanical. When the second PR of a wave conflicts after the first merges, ask the orchestrator to update its branch from main.

## Waves and estimates

Weights: S = 1, M = 2, L = 3; 33 points in all. The ETAs assume the last build's pace, about 2 to 3 hours per wave including review, with an average of one fix round per task. More fix rounds than that mean the plan had gaps; record them.

| Wave | Tasks | Waits on | Share of the build | ETA from the wave's start |
|---|---|---|---|---|
| W0 | base | — | — | ✅ done |
| W1 | 1 Foundation (M) | W0 | 6% | ~2 h |
| W2 | 2 Notebooks (M), 3 Plan approval and questions (M) | 1 | 12% | ~2–3 h |
| W3 | 4 Wake rules, connectors, `open_task` (L) | 2, 3 | 9% | ~2–3 h |
| W4 | 5 Publish (L), 6 Spawn, message, stop (L) | 5: 3, 4; 6: 2, 4 | 18% | ~3–4 h |
| W5 | 7 Wake routing and pause (L), 10 Prompt, doctor, notebook UI (M) | 5, 6 | 15% | ~3 h |
| W6 | 8 Turn rules and budgets (M), 9 Restart (M), 13 Intake (S) | 8: 7; 9: 6, 7; 13: 3, 4, 5, 7 | 15% | ~2–3 h |
| W7 | 11 Invariant world (M), 12 Eval set and gate (L) | 11: 2–10; 12: 5–8 and 11 | 15% | ~3–4 h |
| Live | the operator turns `compose.enabled` on; the live week (034) runs on B | W7 merged | — | 7 days |
| W8 | 14 Remove Deliver (L), **gated** | eval PASS and the live week | 9% | ~3 h |

**B usable** (end of W7): about 20 hours of building, so roughly 1.5 to 2 days if each wave starts as soon as its PRs are merged. **Deliver removed:** about 1.5 weeks, because the live week sits in between.

## Per-task progress

| Task | Size | Wave | Share | Delivery / PR | Status | Fix rounds |
|---|---|---|---|---|---|---|
| 1 | M | W1 | 6% | | ⏳ | |
| 2 | M | W2 | 6% | | ⏳ | |
| 3 | M | W2 | 6% | | ⏳ | |
| 4 | L | W3 | 9% | | ⏳ | |
| 5 | L | W4 | 9% | | ⏳ | |
| 6 | L | W4 | 9% | | ⏳ | |
| 7 | L | W5 | 9% | | ⏳ | |
| 10 | M | W5 | 6% | | ⏳ | |
| 8 | M | W6 | 6% | | ⏳ | |
| 9 | M | W6 | 6% | | ⏳ | |
| 13 | S | W6 | 3% | | ⏳ | |
| 11 | M | W7 | 6% | | ⏳ | |
| 12 | L | W7 | 9% | | ⏳ | |
| 14 | L | W8 | 9% | | ⏳ gated | |

Each finished task gets one review-record comment on its PR: the fix rounds; each finding tagged plan gap, slip or integration; and the lesson. Fix rounds grade the plan: zero or one is good, more means the spec or plan missed something.

## Watch for

- **Migration numbers.** Task 1 takes 25 and Task 14 takes 26. Anything else that merges to main first and adds a migration moves them.
- **The app builds itself.** A delivery that changes Deliver, the orchestrator or the push path is running on the old code while it does so. Restart the daemon only between waves, after merging, never in the middle of a wave.
- **Interfaces from the base.** Task 5's brief must use `GATE_KIND = "gate.push_ci"` for the plan's `CI_KIND`.
