# 009 — Improvement lane (skills and agent instructions only)

**Status:** idea. This is the first, narrow step of 003.
**Added:** 2026-10-05, by the operator.

## Done looks like

- **Scope.** An agent may open a PR that edits **only** skills, `CLAUDE.md` and `AGENTS.md`, and the operator approves it. The orchestrator never rewrites its own code.
- **Enforcement.** The path allowlist is enforced by Core at freeze. Any other path refuses the candidate, and the agent-config gate always asks.
- **Evidence.** Proposals come from 003's signals (repeated corrections, operator edits, recurring review findings) and cite 008's eval delta when one exists.

**Draft plans (agent-written, not reviewed):** [plans/followups/README.md](../plans/followups/README.md)
