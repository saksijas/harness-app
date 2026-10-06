# 011 — Match the Symphony-style lifecycle

**Status:** idea. Folded into 005 and 006 (006 shipped as M4R, PR #21). Research-checked 2026-10-06; the new items are under "Next".
**Added:** 2026-10-05. The source is the operator's own notes: OpenAI's open orchestrator for Codex, about 27.5k stars by the operator's count.
**Verified 2026-10-06:** the repository is `openai/symphony` (https://github.com/openai/symphony), Apache-2.0, ★ 27,571, 2,867 forks, 8 open issues, v0.0.3 released 2026-09-15 (GitHub API, 2026-10-06). It is a spec (`SPEC.md`) plus an Elixir reference implementation, labelled "a low-key engineering preview for testing in trusted environments". Full evidence, with file and line references at commit `be10a1b`: [radar report](../research/reports/2026-10-06-symphony-and-uber-gateway.md).

## What the operator means by Symphony-style

- **The loop:** poll Linear, Issues or Jira, use one worktree per issue, run the agent, use hooks for handoff and review, restart on a stall, and a human merges the PR.
- **The parts that matter:**
  - stall detection
  - fatal vs non-fatal hooks
  - tracker tokens staying on the host, so the agent never holds them

## What Symphony does, checked against its code (2026-10-06)

The operator's loop above is close, with two corrections:
- **Handoff and review are not hooks.** Symphony has only four workspace hooks (`after_create`, `before_run`, `after_run`, `before_remove`). Handoff is the agent moving the ticket to `Human Review` through a tracker tool, and its "completion bar" is prose in the prompt that the orchestrator never checks (`elixir/WORKFLOW.md:265-273`).
- **The agent merges, not a human.** A human moves the ticket to `Merging`, then the agent squash-merges with its `land` skill (`elixir/WORKFLOW.md:249-251`, `.codex/skills/land/SKILL.md:97-98`). Switchboard's operator-merges rule is stricter.

The three parts that matter, as built there:
- **Stall detection:** one signal, time since the last Codex event (default 5 min). A stall kills the run and retries with exponential backoff (10 s doubling to 5 min, no jitter), with no attempt cap and no question to a human. If the last event was an input or approval request, the issue is parked as `blocked` and not restarted. No time or cost cap exists (`SPEC.md:823-829`, `797-801`; `orchestrator.ex:608-635`, `1232-1243`).
- **Fatal vs non-fatal hooks:** fixed by phase, not per hook. `after_create` and `before_run` are fatal; `after_run` and `before_remove` are logged and ignored. They are shell strings from the repo's `WORKFLOW.md`, unsandboxed, and nothing lets an agent register one. The spec is silent on agent-written CLI hook files (`SPEC.md:903-926`, `1760-1769`).
- **Tracker tokens:** tracker tools run in the host process, and the agent child has the adapter's secret env names `unset` (`SPEC.md:1101-1117`; `codex/app_server.ex:221-251`). Only tracker tokens are covered; its sample workflow gives the agent the host environment (`inherit=all`) and lets it push and merge.
- It has no prompt-injection model and no egress allowlist (only Codex's network on/off switch).

## Mapping

| Symphony lifecycle | Switchboard |
| --- | --- |
| Tracker polling | Linear (M4L); GitHub Issues → 010. Symphony's adapter contract is two reads (`fetch_issues_by_states`, `fetch_issues_by_ids`), see Next |
| One worktree per issue | Built (M1/M4: `sb/<task>` worktrees, a detached review checkout) |
| Handoff and review hooks | Built (M4 steps, gates and an independent reviewer). In Symphony these are prompt rules, not hooks. Fatal vs non-fatal setup hooks → 006 (shipped; the same phase defaults plus a per-hook flag) |
| Restart on stall | Shipped in M4R (006): ahead of Symphony (several measured signals, one restart then a question, caps, counts kept in the database) |
| Human merges | Built (exactly one PR; the operator merges). Symphony: the agent merges after a human approves |
| Tokens stay on the host | Built (GitHub, Linear). A test for every source → 005. Symphony covers tracker tokens only |

## Not copied

Their UI. Switchboard keeps the phone UX tighter.

Also not copied (2026-10-06): unlimited retries and one-signal stall rule, unsandboxed shell hooks from the repo, agent-side merge, and trust in the deployer for approval and sandbox policy.

## Next

Done 2026-10-06: the radar check of numbers and hooks ([report](../research/reports/2026-10-06-symphony-and-uber-gateway.md)). It found no contradiction with what M4R built. Gaps worth adopting, each small:

1. **Tracker reconciliation of running work (S).** Every tick, re-fetch the Linear state of every running task, and again before any restart. Stop a run whose issue was cancelled or left the active states (`SPEC.md:803-811`, `831-839`). First check whether M4L already does this.
2. **Operator-triggered config reload (S to M).** Symphony hot-reloads `WORKFLOW.md` and keeps the last good config on an error (`SPEC.md:562-578`). M4R needs a daemon restart to fix a hook. Add a reload button or command with last-known-good, keeping the rules that agents cannot change config and that an open task keeps its repo's hooks. Needs its own follow-up, since 006 is shipped.
3. **GitHub Issues intake (010):** reuse the two-read adapter contract, and refresh running tasks with full snapshots, not only a state string (`SPEC.md:1186-1228`) (S, inside 010).
4. **Park on an input request (S, check first).** Symphony parks a run whose last event was an input or approval request instead of restarting it (`orchestrator.ex:608-623`). M4R has no such cause. Worth doing only if a Switchboard runtime can raise such a request that Core does not auto-deny; not checked.

Unverified: Symphony's star growth over time, and the OpenAI announcement page (it returned 403). The "500% more landed PRs" figure is a vendor claim.
