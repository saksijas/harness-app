# Direct mode: execution record

Spec: `docs/superpowers/specs/2026-11-05-direct-mode-design.md`.
Plan: `docs/superpowers/plans/2026-11-05-direct-mode.md`.
Branch `direct/s1`, built natively with TDD on 2026-11-05, one PR.

## Tasks

| Task | What | Commit | Fix rounds |
|---|---|---|---|
| 1 | The waiver in Core: `approval.waive_plan_tx`, `is_waived`, `waiver_refusal`; `_plan_refusal` passes a waived task; `admit_composed` / `admit_brief` take `plan` and `wake`; notebook, situation and start-over read it | 21e14dc9 | 0 |
| 2 | `open_task plan: ask/skip`, the `waive_plan` user-wake tool, every tool pin | b1678230 | 1 (below) |
| 3 | COMPOSE_RULES direct-mode rule; chat prompt hash; protocol v3 | 3d822aa6 | 0 |
| 4 | E2E world; a waived task's adopted PR branch pushes from a task-event wake | 265f00af | 1 (below) |
| docs | HOW-IT-WORKS, README, this record; the replay fix | last commit | - |

## Review record (gap / slip / integration, and the lesson)

- **Task 2, slip:** `waive_plan` first checked `waiver_refusal` alone; the M4S
  classification test requires every user-wake tool to call
  `_needs_user_message`. Fixed by calling it first. Lesson: a new user-wake tool
  goes through `_needs_user_message`, whatever its own check.
- **Task 2, slip (caught by ruff F821):** `plan` was read after the replay
  branch of `_open_plain`, so a replayed `open_task plan: skip` would have
  raised NameError. Moved up; the E2E test
  `test_the_same_open_task_again_returns_the_waived_task` pins it. Lesson: run
  ruff before the E2E world, not after.
- **Task 4, plan gap:** the spec assumed `open_task`'s PR target already let
  the orchestrator push to that PR's branch. It does only on the operator's own
  message (B-R27): a task-event wake's push to `feature/login` was refused as
  "not a branch push_branch pushes to". Fix: `publish.push_composed` also allows
  the adopted target when the task's plan is waived (the operator named the PR
  in the waiving message). The floor runs unchanged; the control test
  `test_an_adopted_pr_without_the_waiver_is_not_pushed_from_a_worker_wake`
  keeps B-R27 for every other task. Lesson: for "push to an existing PR",
  check which wake the push happens on, not only that the target is accepted.
- **Task 4, integration:** `github_read` is not faked in the compose world, so
  the context read in the E2E is `fetch_ref pr:N`; the rule still names
  `github_read` and `gh_api`.

## Pins changed (same PR)

- Chat prompt hash (`tests/test_compose_prompt.py`): `waive_plan` in the tool list.
- Tool count 54 -> 55 (`test_claude_brain`, `test_orchestrator_persona_tools`).
- Tool positions and lists: `test_m4s_wake`, `test_compose_wake_classes`,
  `test_orchestrator_tools`, `test_orchestrator_stack`, `test_hook_guard`,
  `test_orchestrator_delivery`, `security/probe.py` variants,
  `tests/e2e/artifacts/m4s_tools.e2e.json`.
- Rule of two: passes unchanged with the new tool (the probe calls it with
  every target and it is refused off the operator's message).
- `docs/protocol/protocol.yaml` version 2 -> 3 (`test_protocol` pin).

## Not live-checked

No real Telegram/chat message, real GitHub PR or real Claude orchestrator was
used: the trigger words are a prompt rule, measured only by the pinned text,
and whether the live model follows it is unproven until a live run.
