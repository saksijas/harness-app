# Operator-authorized Harness execution roadmap

The operator explicitly directs that the ENTIRE Harness system execute and test this roadmap: Orchestrator -> managed Implementer -> managed Merger -> CI/merge/activation -> ordinary PR2 validation. The Codex observer must not substitute direct subagents or manual implementation. This directive supersedes older paused or completed tasks in your chat. Continue autonomously; do not stop at a plan or acknowledgment.

## Authoritative inputs

Worktree: `/Users/josystem/hermes-orchestrator/.worktrees/pr2-throughput-controls`, branch `experiment/pr2-throughput-controls`.
Approved spec: `docs/superpowers/specs/2026-09-06-role-runtime-experimentation-design.md` at commit `1da6cda`. Operator has approved it; its Proposed label is stale.
Committed plan suite at `2ae5caf`:
- `docs/superpowers/plans/2026-09-06-neutral-bindings.md`
- `docs/superpowers/plans/2026-09-06-role-packages.md`
- `docs/superpowers/plans/2026-09-06-pr2-controls-validation.md`
Existing detailed throughput plan: `docs/superpowers/plans/2026-09-06-pr2-throughput-experiments.md`. Self-review plan details against code before execution; prioritize PR2 delivery and small candidate-sized changes.

## Execution scope and authorization

Own admission, managed seat startup/recovery, project work allocation, candidate routing, consolidated corrections, sole-PR Merger path, CI/merge and verified runtime activation. Use existing supported Harness controls, no new orchestration protocol and no manual SQLite ownership edits. Implementer works through managed bounded child slices; up to six project-scoped slices across operator-facing workstreams, no cell per issue. Hermes is a replaceable Orchestrator runtime; Harness is the neutral kernel.

Use the existing Linear project currently returned by API as Agent Orchestration (project c106e1e9-3a95-4036-9588-6461b3098aa7; user calls it Harness). INFRA-215 is the existing throughput outcome and is explicitly authorized. Record material roadmap follow-ups there; create only independently prioritizable operator-facing outcomes, not child slice issues. Explicit user authority covers admitting and completing this approved roadmap.

Preserve/reconcile inherited uncommitted edits in prompts/claude-lead.md, prompts/codex-merger.md, src/hermes_orchestrator/{codex_merger,merger_turns,verdicts,work_context}.py, tests/{test_codex_merger,test_lead_prompt,test_merger_prompt,test_verdicts,test_work_context}.py. They provide readable empty-review state (neutralize remaining Hermes wording), workstream vs slice capacity, and project Implementer prompt. No direct subagent edits were made before observer stopped those agents. Other primary-checkout dirty files are unrelated and must survive. Obtain worktree ownership through the supported Harness path; if it requires another managed issue worktree, preserve and carry this exact branch's work through that path without concurrent writers.

## Live observations to revalidate

At 2026-09-07 ~03:41 UTC, exact PR2 session bdbd1b97-a817-45e9-a36d-3da25ca8a977 survived as PID 25488, active cell 3c63019b-440f-4e96-b1d8-d7d8d2896277. Eight lead_children started rows remained (down from handoff eleven), 56 completed; waiting continuation 8f01a900a619422aa0b9c1d7bd587638. Do not equate age/issue Done with child completion. Diagnose exact hook/runtime evidence, missed completions, packet state and worktree leases. The existing LeadChildTracker.child_completed only queues children.completed once every sibling is done; production hook builds tracker without replenish callback. Implement durable exact-session completion-driven refill, idempotent and without polling/wake storms. Preserve exact surviving-session adoption and current correction reopening after Done.

PR2 OLD-3041, OLD-3139 and OLD-2663 were previously Done, with active/checkpointed leases and no pending corrections; refresh current truth. Typechecking must serialize host-wide, no unmanaged children, no red-memory incidents or lost ownership. Establish immutable versioned role-package/policy snapshots per generation and candidate attribution before comparing two variants. Keep only repeated candidate-to-merge improvement with guardrails; do not claim live acceptance from unit tests.

## Completion and reporting

Drive implementation to commit-ready child returns, issue-sized candidates, bounded Merger corrections/CI/PR/merge, activation and live validation without repeated operator nudges. Record status/evidence in Linear and normal Harness durable state. Report next automatic action and any concrete system gap. The observing Codex goal stays active until roadmap and live evidence are complete.
