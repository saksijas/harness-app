# 016 salvage items: reviews, builders and test selection

**Date:** 2026-11-11. **Roadmap:** Phase 4, "016 salvage items" ([README](../followups/README.md#016-salvage-items-reviews-builders-and-test-selection)). **Base:** `main` at 053b1dec. **Plan:** [2026-11-11-016-salvage-reviews-builders.md](../plans/2026-11-11-016-salvage-reviews-builders.md). Approved up front by the operator (no approval round).

## The rows, and what is already shipped

| Row | Shipped already | Left, built here |
| --- | --- | --- |
| 315 impact testing | 035's touched tier (`devtools/testsel.py`) is the "what light means" rule: import graph selection, the hand-kept `KEY_SUITES` and `ESCALATE` lists (Harness's safety map), and any gap escalates to `sb-test full` | **SHA-bound evidence reuse**: one passing full run per tree, reused (D1) |
| 477 host pressure | nothing (runs are limited by a count only) | **a host permit for the full suite** (D2) and **a pressure gate for new workers** (D3) |
| 280 derived readiness | 013: `plan_graph.ready(rows)` derives readiness from `depends_on` and each dependency's state; `plan_tasks` stores no ready flag | nothing (skip) |
| completion barrier, acceptance | verdict skip | nothing |
| plain_text / publication_narrative | nothing | **`hygiene()` on the PR body** (D4) |
| the Merger | verdict skip | nothing |
| verdict and correction schemas | `workflow/schemas.py` | nothing |

## D1. One passing full run per tree

`sb-test full` records a pass in the git common dir (`sb-test/full-evidence.json`, shared by every worktree of the repository), keyed by the tree SHA of `HEAD`. Recording needs a clean tree (`git status --porcelain --untracked-files=all` empty), pytest exit 0 and ruff 0, and no extra pytest arguments. A later `full` on a clean tree with that tree SHA prints `full: already passed at <commit> (tree <tree>, <at>); pass --rerun to run it again`, runs nothing and exits 0. `--rerun` and `--record-durations` always run. A failure, a dirty tree or a narrowed run records nothing and says why. We key on the tree, not the commit, so a rebase that leaves the tree unchanged reuses the pass; the content is the same. The file keeps the newest 200 trees. An unreadable file counts as no evidence.

## D2. One full suite at a time per repository

`full` holds an OS lock (`flock`) on `sb-test/full.lock` in the git common dir. A second `full` prints `full: waiting for the full-suite permit (held by pid N in PATH since T)` and blocks. The OS releases the lock with the holder's process, so nothing goes stale. After it gets the permit, a waiter checks the evidence again: when the holder has just passed the same tree, the waiter runs nothing. That is Harness's "exactly one authoritative run per SHA".

The scope is the repository (the git common dir), not the whole host. Only this repository has the suite, and an agent's sandbox can write its own repository's `.git` but not a host-wide directory.

## D3. A pressure gate for new workers

**Requirement.** Concurrent workers can push the host into swap. Harness found that the available-memory floor turned yellow six minutes before the kernel's own pressure level did. It held new children and never killed running ones.

- `settings.host_pressure`: `yellow_free_gib`, `red_free_gib` (both unset by default: the gate is off), `calm_samples` (default 3).
- The daemon tick samples available memory: `MemAvailable` on Linux, `vm_stat` free plus inactive pages on macOS (as psutil does). An unreadable sample keeps the last level. The level worsens at once and relaxes one step only after `calm_samples` calmer samples in a row. A change is one `host.pressure` event.
- **Red** holds every new run start: `capacity.has_global_slot` is the one shared check for every starter (`global_slot_free`, compose's `room_for`), and 013's `plan_run.room` reports it as its blocked reason. **Yellow** holds background starts only (the Research Scout, studies, the spare-quota backlog), through `global_slot_free(background=True)`. Running workers are never stopped.
- The engine's wait reason and the plan's blocked line name the level and the free memory.

## D4. Plain language on the PR body

`workflow/plain_text.py` `hygiene(text)` ports Harness's function for Switchboard. It is pure and idempotent. It lifts fenced blocks (an unterminated one runs to the end), inline code, URLs and `path:line` out of the text first, then rewrites "per Linear", "as noted in Linear" and "this thread". It glosses the first bare ticket id (`ENG-42 (an internal work item)`, standards names such as `UTF-8` excepted) and the first bare task id (`t_… (a Switchboard task)`). Harness's ruling and Coordinator rules are dropped: Switchboard has neither. `publish.open_pr` applies it to the body, the one path every composed PR takes (the orchestrator's `open_pr` and 013's plan tasks), before the eval capture and before GitHub.

## Not here

- The disk floor and the load ratio of 477, red's checkpoint requests, and per-class permits other than the full suite. Follow-up: **016s-a** (named in the README row).
- A glossary of ticket titles for `hygiene` (Harness's `glossary`): a composed task has no Linear key list at `open_pr`.
