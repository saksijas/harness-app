# Switchboard follow-ups

Feature ideas and upgrades for after the first release (v1.0.0, which is M1 to M5). The operator
drops ideas here, and each one waits until it is picked into a milestone.

## How to use this directory

- **One idea, one file:** `NNN-short-name.md`, numbered in the order it was added.
- **Status line** at the top of each file. It is one of:
  - `idea`: written down only
  - `ready`: the problem and acceptance criteria are clear enough to plan
  - `planned (Mx)`: in a milestone's spec and plan
  - `shipped (Mx, PR #n)`
- **Format:** keep each file short. State the problem in the operator's words, what "done" looks like, and any open questions. Specs and plans still live in `../specs/` and `../plans/` once an idea is picked up.
- **History:** never delete a file. Mark it `dropped` with the reason instead.

## Index

| # | title | status | source |
| --- | --- | --- | --- |
| [001](001-work-report.md) | Work report: completion breakdown with links, and why anything was slow or blocked | ready (stall half shipped in M4R) | operator, 2026-10-05, after the overnight M4 run |
| [002](002-deferred-from-m4.md) | Items deferred from M4 (PR reviewer bot, reviewer-fix, auto-merge, per-account OS users, agent-config `@path` imports) | idea | M4 execution record |
| [003](003-self-improvement.md) | Self-improvement: Switchboard proposes and delivers its own improvements from run evidence, operator friction and the research radar | idea | operator, 2026-10-05 |
| [004](004-self-maintenance.md) | Self-review, cleanup and maintenance: scheduled security self-review, dependency, flaky-test, dead-code and docs-drift jobs | idea | operator, 2026-10-05 |
| [005](005-security-hardening-m4s.md) | Security hardening (M4S): network egress allowlist, MCP pinned by hash, per-role tool allowlists, Rule-of-Two check | shipped (M4S, PR #20) | operator, 2026-10-05 |
| [006](006-stall-recovery-m4r.md) | Stall recovery (M4R): heartbeat, one automatic restart, second stall asks, wall-time and cost caps, fatal vs non-fatal hooks | shipped (M4R, PR #21) | operator, 2026-10-05 |
| [007](007-quota-scheduler.md) | Quota scheduler across Claude and Codex accounts (gaps on top of M3c capacity) | idea | operator, 2026-10-05 |
| [008](008-private-evals.md) | Private evals: 20–50 real Switchboard tasks re-run after harness changes | idea | operator, 2026-10-05 |
| [009](009-improvement-lane.md) | Improvement lane: agent PRs that only edit skills, CLAUDE.md and AGENTS.md | idea | operator, 2026-10-05 |
| [010](010-github-issues-intake.md) | GitHub Issues intake, the same path as Linear | idea | operator, 2026-10-05 |
| [011](011-symphony-lifecycle.md) | Match the Symphony-style lifecycle (folded into 005, 006, 010) | idea | operator, 2026-10-05 |
| [012](012-tool-gateway.md) | Tool gateway: one host-side, CLI-first door for every external tool (per-role policy, audit, discovery on demand); sized for a solo operator, with a "use it today" section | ready | operator, 2026-10-05 (Uber MCP Gateway; MCP→CLI thread) |
| [013](013-parallel-plan-execution.md) | Parallel plan execution: tasks with dependencies run in parallel waves, light checks per task, a full gate per wave, Core merges, overlapping reviews, one PR | ready | operator, 2026-10-05 |
| [014](014-injection-hardening-after-m4s.md) | Prompt-injection hardening beyond M4S (from the 2026-10-05 radar): reviewer narrative isolation, hidden-content stripping, hash-bound approvals, audit log, MCP drift, install quarantine, per-PR tokens, injection replay suite | idea | operator research, 2026-10-05 |
| [015](015-port-harness-prompts.md) | Port the useful Harness prompts and agent roles: a verdict per Harness file, and eight improvements (the Builder sees the review contract and checklist, a starter checklist, Builder turn discipline, a sharper plan, model tiers, target documents, orchestrator sequencing, an optional critic). The files stay in `../reference/harness/` | ready | operator, 2026-10-06, during the cleanup |
| [016](016-harness-salvage.md) | Harness salvage: what the cleanup removed that Switchboard can still use (usage census, job table, notifications, drain and reboot recovery, host pressure, self-update rollback, test selection, eval design, `explain` and `stuck`); 45 docs restored under `reference/harness/docs/`, the rest mapped to git | ready | operator, 2026-10-06, during the Harness cleanup |
| [017](017-pr-watcher.md) | One correct PR watcher owned by Core (no more agent-written babysit loops), plus an audit of this machine's agent history for re-invented watchers and their cost | idea | operator, 2026-10-07 (audit of another machine: 227 watchers, 98% flawed, ~$570–720 wasted) |
| [018](018-worktree-resource-isolation.md) | Per-worktree resource isolation: run identity env for hooks, checks and agents, a leased port block, an operator copy-list, isolation recipes and doctor checks, serial repos | ready | operator research radar, 2026-10-13 |

## Order (operator, 2026-10-05)

1. Finish M4b (PR #13). Done.
2. **005 Security hardening (M4S)**: "ship before more features". Done (PR #20).
3. **006 Stall recovery (M4R)**. Done (PR #21).
4. **M5 LangGraph**, as planned (the operator chose to keep it). Done (PR #27).
5. Now: 007 quota, 008 evals, 009 improvement lane, 010 GitHub Issues. 001, 003 and 004 follow as they fit. 015 and 016 (from the Harness cleanup, PR #28) are ready to plan.

**Already built (no follow-up needed): the plan artifact.** The approved plan is stored (M4), and the reviewer checks the PR against the plan and its acceptance criteria (`workflow/prompts/review-v1.md`).

**Skipped for now (operator):**
- full Temporal or LangGraph beyond M5's opt-in
- hosted sandboxes (bubblewrap is enough)
- more review bots
- ACP, until a client the operator needs speaks it

Outside signals for these live in [../research/](../research/README.md) (the research radar).
