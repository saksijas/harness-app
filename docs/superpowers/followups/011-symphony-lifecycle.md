# 011 — Match the Symphony-style lifecycle

**Status:** idea. Folded into 005 and 006.
**Added:** 2026-10-05. The source is the operator's own notes: OpenAI's open orchestrator for Codex, about 27.5k stars by the operator's count, not verified here.

## What the operator means by Symphony-style

- **The loop:** poll Linear, Issues or Jira, use one worktree per issue, run the agent, use hooks for handoff and review, restart on a stall, and a human merges the PR.
- **The parts that matter:**
  - stall detection
  - fatal vs non-fatal hooks
  - tracker tokens staying on the host, so the agent never holds them

## Mapping

| Symphony lifecycle | Switchboard |
| --- | --- |
| Tracker polling | Linear (M4L); GitHub Issues → 010 |
| One worktree per issue | Built (M1/M4: `sb/<task>` worktrees, a detached review checkout) |
| Handoff and review hooks | Built (M4 steps, gates and an independent reviewer). Fatal vs non-fatal setup hooks → 006 |
| Restart on stall | → 006 |
| Human merges | Built (exactly one PR; the operator merges) |
| Tokens stay on the host | Built (GitHub, Linear). A test for every source → 005 |

## Not copied

Their UI. Switchboard keeps the phone UX tighter.

## Next

Run the research radar on it (`docs/superpowers/research/radar-prompt.md`, topic "agent orchestration") to verify the numbers and hooks.
