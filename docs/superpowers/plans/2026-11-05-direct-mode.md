# Direct mode Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** On the operator's own message, a composed task can skip the plan approval (an audited waiver) and the orchestrator builds directly.

**Architecture:** One waiver writer in compose/approval.py that `_plan_refusal` honours; `open_task`/admission take `plan: skip` and a new `waive_plan` tool calls it, all gated on `operator_ask.asked(wake)`. COMPOSE_RULES gains the direct-mode rule.

**Tech Stack:** Python 3.12, SQLite (Core), pytest, ruff.

**Spec:** docs/superpowers/specs/2026-11-05-direct-mode-design.md

## Global Constraints

- Waiver only on `operator_ask.asked(wake)`; refusal text `plan: skip is the operator's own message only (this wake: <kind>): request_plan_approval instead`.
- `plan_approved_by="operator_message"`; event `compose.plan_waived` with `message_id`.
- Floor unchanged: secrets scan, no force-push, no main/default branch, CI-config question.
- Same PR: chat-prompt hash, tool-count pins, every tool pin file, rule-of-two pins, protocol.yaml version bump.
- No migration.

## Review Focus

1. A waived task whose agent commits a secret: the push is still refused (E2E world).
2. A worker wake calling `waive_plan` or `open_task plan: skip`: refused, nothing written (Task 2 tests).
3. Intake (`admit_brief` from github_issue / linear) passing `plan: skip`: refused before any write (Task 1 test).
4. A waived task that later records a plan: the waiver is cleared, the plan needs approval (Task 1 test).
5. Start-over of a waived task does not try to keep a plan that does not exist (Task 1: `keep` needs `plan_ref`).

---

### Task 1: The waiver in Core (approval.py, admit.py)

**Files:** Modify `switchboard/src/switchboard/compose/approval.py`, `compose/admit.py`, `compose/notebook.py` (`_plan_line`), `core/situation.py` (plan line), `core/recovery.py` (keep needs plan_ref). Test: `switchboard/tests/test_compose_plan_waiver.py`.

**Interfaces (produces):**
- `approval.WAIVED_BY = "operator_message"`, `approval.WAIVE_EVENT = "compose.plan_waived"`, `approval.WAIVE_REFUSED` (format `kind`).
- `approval.waiver_refusal(wake: Any) -> str | None`
- `approval.waive_plan_tx(core, task_id, *, message_id: str) -> bool` (False when already waived)
- `approval.is_waived(c: records.ComposedTask) -> bool`
- `admit.admit_composed(..., plan: str = "ask", wake: Any = None)`; `admit.admit_brief(..., plan="ask", wake=None)`.

- [ ] Tests: waived task passes `publish_refusal` at any SHA; non-user wake → `waiver_refusal` text; `admit_composed(plan="skip")` without the operator's wake → `Admitted.error`, no task; with it → waiver + event with message_id; `admit_brief(origin="github_issue", plan="skip")` → AdmissionRefused; `record_plan_tx` after a waiver clears it; idempotent second waive writes no second event.
- [ ] Run (fail), implement, run (pass), commit.

### Task 2: `open_task plan` and the `waive_plan` tool + every pin

**Files:** `compose/tools.py` (open_task plan arg; `waive_plan`), `orchestrator/tools.py` (TOOL_SPECS entry, guarded binding), `orchestrator/policy.py` (`waive_plan` last in TOOL_NAMES, USER_WAKE_TOOLS), `orchestrator/prompt.py` (tool list), `security/probe.py` (variant), pins: test_m4s_wake, test_compose_wake_classes, test_orchestrator_tools, test_orchestrator_stack, test_claude_brain, test_hook_guard, test_orchestrator_delivery, test_orchestrator_persona_tools, test_compose_prompt (hash), rule-of-two, e2e artifact m4s_tools. Test: `tests/test_compose_plan_waiver.py` (tool cases).

- [ ] Tests: `waive_plan` on a user wake with message id → ok and waived; on `task_event`/`run_idle` → refused; `open_task` with `plan: "skip"` → task waived; bad `plan` value → ToolInputError.
- [ ] Implement; update pins; run pin suites; commit.

### Task 3: The direct-mode rule (compose/prompt.py) + protocol

**Files:** `compose/prompt.py`, `docs/protocol/protocol.yaml` (version 3), `tests/test_compose_prompt.py`.

- [ ] Test: COMPOSE_RULES (whitespace-normalised, lowercased) contains "direct mode", "plan: skip", "waive_plan", "look at this", "just fix", "no plan", "push_branch to that pr's branch", "without the trigger", and the plan rule now reads "unless the plan is waived".
- [ ] Implement, run, commit.

### Task 4: E2E world `tests/e2e/test_direct_mode.py`

- [ ] Operator message with a PR link → open_task(target pr, plan skip), github_read, note, spawn build; no `request_plan_approval`; agent commits; task-event wake `push_branch` → pushed to the PR's head branch; `compose.plan_waived` with the message id.
- [ ] `plan: skip` / `waive_plan` from a task-event wake → refused; intake brief with skip → refused.
- [ ] Operator message without trigger (plain open_task) → task-event push refused "no approved plan".
- [ ] Waived task, secret committed → push refused "secret".
- [ ] Commit; docs (execution record, HOW-IT-WORKS, README); PR.
