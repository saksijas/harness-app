# Switchboard roadmap

The plan for everything after the first release (v1.0.0, which is M1 to M5). This one file is the whole plan: eight phases, each with a short "why", a table of its items, and one section per item. Specs and plans still live in `../specs/` and `../plans/` once an item is picked up. Draft plans that agents wrote per item are in [`../plans/followups/`](../plans/followups/README.md) and are linked from each item.

**Implementation plan:** [phases 0–7, with Phase 1 in detail](../plans/2026-10-13-switchboard-roadmap-plan.md).

## How it works

- **Items are sections inside phases.** A heading like `### 017 — One correct PR watcher` is the item. Grep for the ID.
- **IDs are never reused.** Old IDs 001 to 018 keep their numbers. Ideas taken from another project carry a `CC` number (CC1 to CC11, from the [control-center review](../research/reports/2026-10-13-control-center-review.md)).
- **New ideas** get the next number (019 and up) and go into the right phase. Write the problem in the operator's words, what "done" looks like, and the open questions.
- **Status** is one of: `idea` (written down only), `ready` (clear enough to plan), `planned (Mx)` (in a milestone's spec and plan), `in progress`. **Size** is S (a task or less), M (a few tasks), L (a milestone).
- **A dropped item stays** in its phase with the status `dropped` and the reason. It is not deleted.
- **When an item ships,** delete its section from the plan in the same PR and add one line to the "Done" list at the bottom. **When a whole phase is done,** delete the phase. Git history holds the rest.

## Phases

| Phase | Theme | Items | Size | Status |
| --- | --- | --- | --- | --- |
| [0](#phase-0-prove-v100-live) | Prove v1.0.0 live | L-M4S, L-M4R, L-M5 | S (spends quota) | pending the operator |
| [1](#phase-1-capacity-cost-and-isolation) | Capacity, cost and isolation | 018, 007, CC2, CC10, 001 | M | 018 ready; 001 ready (stall half shipped in M4R); 007, CC2, CC10 idea |
| [2](#phase-2-the-pr-loop) | The PR loop | 017 (with CC1), CC9, 010, 002a | M to L | idea |
| [3](#phase-3-measure) | Measure | 008 (with CC5) | L | idea |
| [4](#phase-4-better-reviews-and-builders) | Better reviews and builders | 015, CC4, CC8, 013, 016 salvage | S to L | 015 and 013 ready; CC4, CC8 idea |
| [5](#phase-5-the-learning-loop) | The learning loop | 004, CC3, CC6, CC7, 009, 003 | L | idea |
| [6](#phase-6-security-and-tools) | Security and tools | CC11, 014, 012, 002b | S to L | 012 ready; CC11, 014, 002b idea |
| [7](#phase-7-salvage-and-leftovers) | Salvage and leftovers | 016, 002c | S each | 016 ready; 002c idea |

## Old file to new place

| Old file | Now |
| --- | --- |
| 001 work report | [001](#001--work-report), phase 1 (ready; stall half shipped in M4R) |
| 002 deferred from M4 | split: [002a](#002a--pr-reviewer-bot-reviewer-fix-and-auto-merge) phase 2; [002b](#002b--per-account-os-users-within-one-runtime) phase 6; [002c](#leftovers-from-002-and-011) phase 7 |
| 003 self-improvement | [003](#003--self-improvement), phase 5 |
| 004 self-maintenance | [004](#004--self-review-cleanup-and-maintenance), phase 5 |
| 005 security hardening (M4S) | shipped (M4S, PR #20); removed, see Done |
| 006 stall recovery (M4R) | shipped (M4R, PR #21); removed, see Done |
| 007 quota scheduler | [007](#007--quota-scheduler-across-claude-and-codex-accounts), phase 1 |
| 008 private evals | [008](#008--private-evals), phase 3 |
| 009 improvement lane | [009](#009--improvement-lane), phase 5 |
| 010 GitHub Issues intake | [010](#010--github-issues-intake), phase 2 |
| 011 Symphony lifecycle | folded into M4S, M4R and 010; open gaps kept in [002c](#leftovers-from-002-and-011); removed, see Done |
| 012 tool gateway | [012](#012--tool-gateway), phase 6 |
| 013 parallel plan execution | [013](#013--parallel-plan-execution), phase 4 |
| 014 injection hardening | [014](#014--prompt-injection-hardening-beyond-m4s), phase 6 |
| 015 port Harness prompts | [015](#015--port-the-useful-harness-prompts-and-agent-roles), phase 4 |
| 016 Harness salvage | split: [reviews, builders, test selection](#016-salvage-items-reviews-builders-and-test-selection) phase 4; [the rest](#016--harness-salvage-the-rest) phase 7 |
| 017 PR watcher | [017](#017--one-correct-pr-watcher-owned-by-core), phase 2 |
| 018 worktree resource isolation | [018](#018--per-worktree-resource-isolation), phase 1 |

## Order

1. **Phase 0**, in parallel with anything: it is the operator running checklists.
2. **Phase 1** first: isolation (018) and capacity (007, CC2) make parallel work safe, and the work report (001) makes a night readable.
3. **Phase 2** then **phase 3**: one correct PR watcher, then the measuring stick. Phases 4 and 5 change prompts and models, and 008 judges them.
4. **Phase 4**, then **phase 5** (learning loop on spare quota and measured evals).
5. **Phase 6** whenever security work is due; run CC11 (a small audit) early. **Phase 7** is pulled from as needed.

The earlier order (operator, 2026-10-05) is done: M4b, M4S, M4R and M5 all shipped.

**Already built (no follow-up needed): the plan artifact.** The approved plan is stored (M4), and the reviewer checks the PR against the plan and its acceptance criteria (`workflow/prompts/review-v1.md`).

**Skipped for now (operator):**
- full Temporal or LangGraph beyond M5's opt-in
- hosted sandboxes (bubblewrap is enough)
- more review bots
- ACP, until a client the operator needs speaks it

Outside signals for these live in [../research/](../research/README.md) (the research radar). The latest outside review is the [control-center review](../research/reports/2026-10-13-control-center-review.md).

---

## Phase 0: prove v1.0.0 live

**Why this phase.** v1.0.0 is green in every end-to-end world, but none of its live checklists has run on a real server with real accounts. Nothing later should be built on top of behaviour nobody has seen live. This phase is the operator's, not an agent's: run the checklists, record the result in each execution record, and file what breaks as new numbered ideas.

**Status:** pending the operator (all three checklists). Size: S each, but they spend live quota.

| ID | Item | Status | Size | Depends on |
| --- | --- | --- | --- | --- |
| L-M4S | M4S live checklist, L1 to L28 (plus L-A1 and L-D1 to L-D3) | pending the operator | S | a server with the egress setup |
| L-M4R | M4R live checklist, L1 to L13 | pending the operator | S | a server with real accounts |
| L-M5 | M5 live checklist, L1 to L5 | pending the operator | S | a server, LangGraph opt-in on |

### L-M4S: security hardening, L1 to L28

- **Where:** the deploy README's "M4S live checklist" (step 11) and checklist item 19: [switchboard/deploy/README.md](../../../switchboard/deploy/README.md).
- **Record:** [M4S execution record](../plans/2026-10-05-switchboard-m4s-security-execution.md), "Live checklist". L25 to L28 are from final fix B (for example L28: the proxy under 300 idle connections). Fix A's row was renamed L-A1; L-D1 to L-D3 are fix D's.
- **Design and plan:** [design](../specs/2026-10-05-switchboard-m4s-security-design.md), [plan](../plans/2026-10-05-switchboard-m4s-security.md).
- **Why it must be live:** the egress namespace, the proxy, the sudoers file and the canary for credential isolation can only be proven on the real host. Laptop mode is best effort and `doctor` says so.

### L-M4R: stall recovery, L1 to L13

- **Where:** the deploy README's M4R checklist (items `(L1)` to `(L12)` there; the live test is `switchboard/tests/live/test_m4r_live.py`).
- **Record:** [M4R execution record](../plans/2026-10-05-switchboard-m4r-stall-recovery-execution.md) ("pending the operator"; the open items are listed there).
- **Design and plan:** [design](../specs/2026-10-05-switchboard-m4r-stall-recovery-design.md), [plan](../plans/2026-10-05-switchboard-m4r-stall-recovery.md).

### L-M5: LangGraph, L1 to L5

- **Where:** the deploy README; the live test is `switchboard/tests/live/test_m5_live.py`.
- **Record:** [M5 execution record](../plans/2026-10-04-switchboard-m5-langgraph-execution.md) ("Live checklist (L1-L5): pending the operator").
- **Design and plan:** [design](../specs/2026-10-04-switchboard-m5-langgraph-design.md), [plan](../plans/2026-10-04-switchboard-m5-langgraph.md).

### Done looks like

- Each checklist item has a pass or fail line in its execution record, with the date.
- A failure becomes a numbered idea (019 and up) in the right phase, never a silent edit to the record.
- The v1.0.0 release note's line "the live checklists are pending" ([release notes](../releases/v1.0.0.md)) can then be updated.
- Item 004's "live checklist re-run" job later repeats this on a schedule ([phase 5](#004--self-review-cleanup-and-maintenance)).

---

## Phase 1: capacity, cost and isolation

**Why this phase.** Parallel builders and unattended nights hit three limits first: two runs on one repo collide on ports and databases, accounts run out of quota without anyone planning for it, and the operator cannot tell afterwards why a night was slow. Fix those before adding more parallel work (phase 2 on).

| ID | Item | Status | Size | Depends on |
| --- | --- | --- | --- | --- |
| [018](#018--per-worktree-resource-isolation) | Per-worktree resource isolation | ready | M | none |
| [007](#007--quota-scheduler-across-claude-and-codex-accounts) | Quota scheduler across Claude and Codex accounts | idea | M | none (016 usage census helps) |
| [CC2](#cc2--spend-spare-weekly-quota-bucket-list) | Spend spare weekly quota ("bucket list") | idea | S to M | 007 |
| [CC10](#cc10--prompt-cache-ttl-check) | Prompt-cache TTL check | idea | S | 004-style scheduled job (phase 5) for the monthly run |
| [001](#001--work-report) | Work report: completion breakdown with links, and why anything was slow or blocked | ready (stall half shipped in M4R) | M | 006 (shipped) |

---

### 018 — Per-worktree resource isolation

**Status:** ready. **Added:** 2026-10-13, by the operator (research radar). **Report:** [2026-10-13 radar](../research/reports/2026-10-13-worktree-resource-isolation.md).

**Asked for.** Worktrees isolate files only. Two builders in parallel on the same repo can still collide on a fixed port, one shared local database or one Docker compose stack. Every peer tool (Conductor, Codex app, Claude Code, worktrunk, Symphony) solves this the same way: hooks create per-workspace resources from variables the tool hands them. Switchboard has the hook phases; it lacks the variables.

**Today (checked in code, 2026-10-13).**
- **Hook phases:** `after_create`, `before_run`, `after_run`, `before_publish`, `before_remove`, operator config only, with a fatal flag (M4R).
- **Hook env:** hooks already get `SB_HOOK_PHASE`, `SB_TASK_ID` and `SB_REPO` (`switchboard/src/switchboard/core/hooks.py:18`, `:88`). The radar could not see this. There is no slug, worktree path, port, DB name or compose project, and validation commands and the agent env don't get them.
- **Network namespace:** the builder netns is `sb-b-<alias>`, one per **delivery repo**, not per account as the radar inferred (`switchboard/src/switchboard/egress/render.py:12`, `:64`). Builders on the same repo therefore share a loopback, so the port collision is real.

**Done looks like (smallest first; W numbers are from the report).**
1. **W1 Run identity env.** Core adds `SB_RUN_ID`, `SB_RUN_SLUG` (DB-safe: `[a-z0-9_]`, at most 48 chars, hash suffix, as in worktrunk's `sanitize_db`), `SB_WORKTREE`, `SB_REPO_ROOT`, `SB_DB_NAME` and `COMPOSE_PROJECT_NAME=sb-<slug>` to every workspace hook, validation command and agent env. No behaviour change.
2. **W2 + W6 Port lease.** `SB_PORT_BASE`: a block of 10 ports leased from a configured range (for example 20000 to 29999), stored in SQLite with the run. It is freed on terminal state, and the startup sweep frees it and runs `before_remove` for runs that ended while Core was down (fold into the 10-12 G5 sweep). Use a lease, not a hash or a probe, because those race or collide.
3. **W3 Copy-list.** `repos.yaml` `workspace.copy: [.env.test]` is copied by Core at create. The repo's `.worktreeinclude` is never used. Doctor warns when a copied file matches secret patterns.
4. **W4 Cookbook + doctor.** Hook recipes for a SQLite copy, a Postgres `TEMPLATE` DB and `compose -p`. Doctor warns on hard-coded ports in hooks or checks, and on an `after_create` that creates resources without a matching `before_remove`.
5. **W5 `concurrency: serial` per repo** for repos with a resource that can't be isolated.
6. **Teardown kills the process group or cgroup,** so a dev server that changed process group can't keep its port open (Conductor's warning).

**Not now.**
- **W7 Docker/compose inside offline validation:** the Docker socket is root-equivalent, so it needs an M4S decision first.
- **W8 per-run netns:** touches the locked M4S design.
- Ephemeral cloud DB branches (need egress during checks), devcontainers, direnv/mise.

**Open question.** Do the worker OS users already share the pnpm and uv caches inside bwrap, and are they writable? (Unverified.)

**Plans:** none yet. Fits 013's parallel waves ([phase 4](#013--parallel-plan-execution)).

---

### 007 — Quota scheduler across Claude and Codex accounts

**Status:** idea. Much of it is already built; this item covers the gaps. **Added:** 2026-10-05, by the operator.

**Asked for.** One scheduler across Claude and Codex accounts that knows which key is free, backs off on 429s, and pauses tasks when the 5-hour window is empty.

**Today (M3c and M4).**
- **Already built:** accounts per runtime with usage thresholds; cooling-down accounts with reset times; account choice and fallback at each start; steps wait for capacity and name the account and its reset time, with no event churn (M4 final fix).
- **Not yet:** 429 backoff inside a running turn, proactive tracking of the 5-hour and weekly windows from real usage, one view across both providers, and handing a step to another provider when the operator allows it.

**Done looks like.**
- **Capacity view.** One view (dashboard and Telegram `status`) shows every account's window, used and remaining capacity, and reset time.
- **429s.** A 429 mid-run marks the account as cooling and resumes on another eligible account, never a builder account for review.
- **Empty windows.** When the whole runtime is empty, waiting tasks are listed once in Telegram with their resume time.

**Salvage rows that target 007** (in [016](#1-accounts-credentials-and-quota)): the Claude usage census (percent-used without running `claude`), long-lived setup tokens, login-expiry warning and safe renewal, the credential-diagnosis checklist, and the `monthly_spend` and model-specific limit families. Host memory and disk thresholds (016 section 3, host pressure) are also input here.

**Plans:** [draft](../plans/followups/2026-10-07-followup-007-quota-scheduler-draft.md) · [delivery plan, with 008](../plans/followups/2026-10-07-followup-007-008-delivery-plan.md).

---

### CC2 — Spend spare weekly quota ("bucket list")

**Status:** idea. **Value:** high. **Effort:** S to M. **Source:** control-center, `app/src/server/bucket/window.ts`, `scheduler.ts` ([review](../research/reports/2026-10-13-control-center-review.md)).

An ordered backlog of low-priority jobs that runs only when the weekly reset is 24 hours away or less and usage is 85% or lower. The decision is a small pure function (`window.ts`), and stale usage data keeps the gate closed. In Switchboard this is the natural customer of 007's real usage numbers, and the home for the cheap maintenance jobs in [004](#004--self-review-cleanup-and-maintenance) and the error mining in [CC3](#cc3--error-mining).

**Done looks like.**
- A pure function `window_open(now, reset_at, used_pct, data_age)` with an E2E for each edge: far from reset, near reset but over 85%, stale data (closed), exactly at the limits.
- An ordered backlog the operator edits from the phone. Jobs run one at a time on the account with spare quota, and never delay a delivery.
- Each run is recorded in the work report ([001](#001--work-report)).

---

### CC10 — Prompt-cache TTL check

**Status:** idea. **Value:** low to medium. **Effort:** S. **Source:** [github.com/kuzyakiev/agents](https://github.com/kuzyakiev/agents), `claude/skills/1h_subagent_check` (`SKILL.md` and `cache_ttl_analyze.py`).

A script that measures from transcripts whether a 1-hour prompt-cache TTL for subagents would pay (1h writes cost 2x; 5m writes cost 1.25x).

**Measured on this laptop, 2026-10-13, over 14 days** (46,934 calls; 38 main and 922 subagent transcripts):
- Total cost with 1h TTL: **+3.5%**. Subagents +5.8% (Opus subagents +4.6%, Sonnet +11.3%).
- 264 cache expiries after gaps of 5 to 60 minutes; 63M tokens rewritten.
- **Decision: do NOT enable `CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL=1h`.**
- Caveat: Sonnet 5.5 is missing from the script's price table, so it was priced as Opus.

**For Switchboard.**
- Run the script monthly on the agent accounts' transcripts, as a 004-style scheduled job.
- Re-check after runtime changes (a new default model, a new session pattern, a change in how long steps wait).
- Add Sonnet 5.5 to the price table before trusting the Sonnet line.

---

### 001 — Work report

**Status:** ready (its stall half shipped in M4R, see 006(https://github.com/saksijas/harness-app/pull/21)). **Added:** 2026-10-05, by the operator, after the overnight M4 run. Size: M.

**The problem (operator's words, condensed).** The operator left an unattended overnight run. It did its tasks, but slowly, and in the morning they could not tell why until they asked. They want a breakdown with links and data when work completes, and if something was blocked or went wrong, an explanation shown up front.

**The motivating case.** The plan was M4, then M4L, M4b and M5 as stacked PRs. By morning only M4 had shipped (PR #9), and nothing up front said why. The final security review found a Critical issue (a macOS sandbox escape), which cost two fix rounds and a full re-verification. Agents stalled at a usage limit and an account switch, and the controller waited for completion notices instead of noticing the stall, so hours went by.

**Done looks like.** Switchboard produces a **work report**: one per delivery and one digest per period (for example "since you were last active", or a morning digest), readable on the phone in under a minute.
1. **Completed.** For each delivery or milestone: PR link and state; commits (count and range, linked); test and verification counts (Core-measured receipts, not agent claims); review verdicts with findings counts; artifacts; wall time split by step (plan, build, validate, review, corrections, publish).
2. **Slow.** Steps that took much longer than usual, with the recorded cause. Causes come from what Core recorded, never an agent's own story: waiting for capacity (which account, until when); usage limit; account switch; retries; correction cycles (count, and what the review asked for); a validation infrastructure error; an agent idle with no output.
3. **Blocked.** Anything waiting on the operator or stuck: the question, since when, what it blocks, and the one action that unblocks it (a link to the question card).
4. **Issues and feedback.** Failures and invariant breaks and their outcome; stalls detected *while they happen*; anything that should be a bug report or process change, pre-filled.
5. **Delivery.** Telegram: a short summary with links. Dashboard: the full report page. Process: the same data in the execution record when a milestone ends.

**Notes.**
- Most of the data already exists in M4 as recorded rows: steps, runs, events, receipts, verdicts, publication ops and questions. This is mainly a read model plus rendering, plus a stall detector, the one new behaviour.
- **The stall half shipped in M4R:** Core measures a heartbeat per run, records each stall with its cause (`stalls`), sends the first-stall notice and asks on the second, and keeps per-task usage (`run_usage`, `task_budgets`) and hook runs (`hook_runs`). The report reads those tables and the `run.stalled`, `stall.*`, `budget.*` and `hook.ran` events; the task page's Health card and `GET /api/tasks/<id>/health` are its per-task half. **What is left is the read model and the digest.**
- Operator-facing text must use Switchboard's own titles for untrusted sources (M4L ruling D2).

**Salvage rows that target 001** (in [016](#016--harness-salvage-the-rest)): per-block token cost analysis (the "why was it costly" half), bounded-memory transcript readers, `explain` and `stuck` commands (one read-only "why is this task here and what unblocks it"), PR-body plain-text hygiene (also in [phase 4](#016-salvage-items-reviews-builders-and-test-selection)), and a Mermaid export of the plan graph for the report.

**Open questions.**
- **Answered (P1 Task 10).** Digest timing: on demand (`/digest`, `switchboard digest`) and when the operator comes back: their first Telegram message after `digest_after_silence_hours` (default 8) of silence gets the digest before the reply. No fixed-hour digest.
- **Answered (P1 Task 10).** Scope: Switchboard deliveries only, not the controller's own build waves.

**Plans:** [delivery plan](../plans/followups/2026-10-07-followup-001-work-report-delivery-plan.md) · [summary](../plans/followups/2026-10-07-followup-001-work-report-summary.md).

---

## Phase 2: the PR loop

**Why this phase.** Switchboard opens exactly one PR and then stops looking at it. Agents fill the gap with ad hoc watch loops that are nearly all flawed and expensive. One correct watcher owned by Core is the base for everything after it: reacting to comments, re-reviews, other intake sources, and later reviewing or merging PRs.

| ID | Item | Status | Size | Depends on |
| --- | --- | --- | --- | --- |
| [017](#017--one-correct-pr-watcher-owned-by-core) | One correct PR watcher owned by Core (design from CC1) | idea | M | none |
| [CC9](#cc9--delta-re-review) | Delta re-review | idea | S | 017 |
| [010](#010--github-issues-intake) | GitHub Issues intake | idea | M | 017 shares the GitHub event plumbing |
| [002a](#002a--pr-reviewer-bot-reviewer-fix-and-auto-merge) | PR reviewer bot, reviewer-fix, auto-merge (from 002) | idea | L | 017, 015 |

---

### 017 — One correct PR watcher, owned by Core

**Status:** idea. **Added:** 2026-10-07, by the operator. **Design:** CC1 (below).

**Asked for.** Agents keep being asked to "watch" or "babysit" a PR until CI is green and the review comments are handled. Each session writes its own watcher loop from scratch, and almost every one has a flaw. The operator shared an audit of another machine's agent history: **227 watchers** in about 12 weeks, **223 (98%)** with at least one flaw and **166** with a serious one, costing **about $570 to $720 at API prices (about 0.6B tokens)** on empty polls and rewriting watchers.

| flaw | count |
| --- | --- |
| hides `gh` errors (a failed call reads as "nothing new") | 203 |
| stops before late checks start (CI that queues after the first poll) | 98 |
| reads only the first page of comments | 50 |
| watches checks only, ignoring review comments | 45 |
| skips comments posted during a polling gap ("since" window) | 23 |
| never stops after the PR merges or closes | 13 |
| watches comments only, ignoring checks | 10 |
| misses inline (review-thread) comments | 8 |

**Audit on this machine (2026-10-07),** run from a `jo-loans` Claude Code session (the full agent reports and token-counting scripts sat in that session's temporary scratchpad; copy them somewhere permanent if needed).
- **Nobody asked for any of it.** The operator never asked an agent to babysit a PR; agents built pollers unprompted.
- **About 10 separate implementations** (9 built, 1 proposed), none reusing another: 7 Claude Code sessions with ad hoc pollers (31 scripts; sessions `710e8089`, `bff23b48`, `0c034b45`, `8da82f82`, `0daafbd0`, `b7fc8e29`, `1050f55a`); Harness "CI custody" (about 20k lines of code plus 32k lines of tests, 6 stacked layers: `ci_window`, `ci_settlement`, `github`, `operator_notify`, `ci_watch_followup`, `watches`); its copy in harness-app (imported 2026-09-30, deleted 2026-10-06); and this proposal.
- **All 9 that ran had visible flaws.** The session pollers hit the 10-minute Bash cap and were killed, ended silently or expired, claimed green too early, put duplicate watchers on one PR, reported stale results, and none stops on merge or close or reads review comments. Harness gave a **false "CI green" on `jo-loans`** (configured `ci: none`, so PRs #4069, #4101, #4104, #4106, #4130 and #4133 were marked resolved without CI ever being checked); has no timeout or backoff by default and watches never expire; misses runs that finish between ticks and ignores the branch's required checks; and refused the `jo-loans` watch on 2026-10-05.
- **Cost at API prices** (cache writes estimated): about $69 for the 7 pollers (lower bound); about $97 for all CI-status checks across 36 sessions; about $6 to $9 for the Hermes side; about $7 for writing this proposal. Most of it is **cache reads**: every poll tick re-reads a large session context. Harness's CI custody cost was not measured.

**Requirements this adds:** a hard **timeout**; **stop on merge or close**; **wait for the branch's required checks**, and treat a repo with no CI as "no CI", never "green"; **run outside the main agent session**, so no model re-reads its context per poll.

**Today.** Core already owns the PR: it pushes the branch, opens exactly one PR and journals both (M4). Nothing follows the PR afterwards (CI, new review comments, merge or close). The pieces exist: M4b reads PRs, checks and stack state through Core's GitHub layer; M4R has a heartbeat and tick loop; M5 has durable graph waits.

**Done looks like.**
1. **A Core PR watcher.** After publication, and on demand for any PR (`switchboard pr watch <url>` or "watch PR #n" in chat), Core polls through its own GitHub layer, with backoff and rate-limit awareness. It never uses a model for polling.
2. **Correct by construction.** Each listed flaw has a test: a `gh` or API error is a visible watcher state, never "no news"; waiting continues until required checks have **started and finished**, including late-queued ones; all pages of comments are read (issue comments, review comments, inline review threads, review states); comments are tracked by id, not by a time window; it stops by itself on merge, close, or the operator's "stop".
3. **Reacting.** New review comments or failed checks raise **one** Telegram and dashboard notice, deduped by condition, not by delivery (016's 2,307-duplicates lesson). For a Switchboard delivery the operator chooses: "Send the comments to the builder as a correction" (an existing M4 correction cycle, under the usual gates), "Take over", or "Ignore". An agent is woken only when there is something to act on.
4. **Agents stop re-inventing it.** Personas and the orchestrator get a `watch_pr` tool and an instruction: never write a polling loop for PR state; ask Core to watch it.
5. **The audit.** A one-off `switchboard audit pr-watchers` (or a radar task) reads local Claude Code and Codex history, counts from-scratch watcher loops, classifies flaws with the list above, estimates tokens and dollars wasted, and writes a report to `docs/superpowers/research/reports/`. It reads only session logs, never credentials, and output is redacted.
6. **A merge starts the next step.** When a watched docs PR merges, Core lists the specs and plans under `docs/superpowers/` without a build (a plan counts as built once its execution record exists or a delivery references it) and creates a **draft** build delivery for each; the operator taps **Start delivery**. Deliveries still start only from the operator. Asked for 2026-10-07: brainstorm, spec, writing-plans, plan, one docs PR, and on merge queue the builds.

**From control-center: the fix-watch design (CC1).** Value high, effort M. Source: control-center `app/src/server/jobs/fixwatch.ts`, `fixstate.ts`, `ghwatcher.ts`, `prompts/jobs/gh-watcher.md` ([review](../research/reports/2026-10-13-control-center-review.md)). This becomes the design for 017:
- **Code alone polls** each posted PR every 5 minutes: `gh pr view` for state and head, all review comments, and a compare from the commented commit to the head. Backoff 5, 10, 20, 40 minutes; park the watch after 5 errors. Replies already present at restart are set aside, so a restart does not re-judge old threads.
- **Only a thread with a new reply** queues a judgement to ONE long-lived cheap model session (Haiku), FIFO, one at a time. It rules each finding **fixed / not_fixed / unclear**, answering into a file bound to the head sha (a file for another head is refused). **Fixed is sticky.** The diff it sees is capped at 200 lines.
- **The watch stops** when all findings are fixed or the PR is merged or closed.
- This keeps the "no model for polling" rule above: the model is used only to judge a reply, never to poll.

**Open questions.**
- **Delivery PRs vs any PR.** Watching any PR on demand implies reading third-party repos; the M4b read-only rules apply.
- **GitHub webhooks vs polling.** On a laptop, polling only. A server could add webhooks later.
- **Where it lives.** A standalone milestone, or part of 010, which needs the same GitHub event plumbing.

**Related:** 001 (watcher outcomes feed the report), 002a, 010, 013 (watching many PRs), 016 (dedupe lesson; the HTTP timeout that made merges look failed). Also the dashboard chat UI spec uses a merge event from this item: [spec](../specs/2026-10-07-switchboard-dashboard-chat-ui-design.md).

**Plans:** none yet.

---

### CC9 — Delta re-review

**Status:** idea. **Value:** medium. **Effort:** S after 017. **Source:** control-center `app/src/server/jobs/delta-rereview.ts`.

After new commits land on a watched PR: a commit counts as a **fix** if its message names a finding key, or every change sits near a posted finding. Otherwise, once enough new lines have accumulated and a quiet period has passed, start a **re-review** of the new work. Capped per day. **Off by default.** Builds on 017's watcher and head tracking, and on the M4 re-review step (`rereview-v1.md`).

---

### 010 — GitHub Issues intake

**Status:** idea. **Added:** 2026-10-05, by the operator ("same path as Linear, so Symphony doesn't own that surface").

**Done looks like.**
- **Intake.** A `GitHubIssuesSource` behind M4's `IntakeSource` seam, mirroring M4L: label plus assignee pickup, with label provenance checked from the issue timeline; needs-confirmation for issues labelled by someone else; a fenced brief and a Switchboard-made title for agents.
- **Write-back.** A journaled outbox for comments, a "PR opened" link and closing via the PR. Magic-word breaking is applied to other issues.
- **Token on the host.** The gh token stays on the host and agents never hold it, as today.
- **Reuse.** M4L's poller, outbox and E2E patterns. Also reuse Symphony's two-read adapter contract (`fetch_issues_by_states`, `fetch_issues_by_ids`) and refresh running tasks with full snapshots, not only a state string (`SPEC.md:1186-1228`) (S, inside this item).

**Plans:** [draft](../plans/followups/2026-10-07-followup-010-github-issues-intake-draft.md) · [delivery plan](../plans/followups/2026-10-07-followup-010-delivery-plan.md).

---

### 002a — PR reviewer bot, reviewer-fix and auto-merge

**Status:** idea. **Source:** M4 execution record ("Open items for M4L, M4b and M5" and "Final review and fix wave"), split from old item 002. Its other parts are in [phase 6](#002b--per-account-os-users-within-one-runtime) and [phase 7](#leftovers-from-002-and-011). Each can become its own item when picked up.

- **PR reviewer bot.** A separate milestone: review PRs that Switchboard did not open. It needs 017's watcher and the M4b read-only rules, and CC4's review pipeline ([phase 4](#cc4--review-pipeline-in-code)).
- **Reviewer-fix.** The M4 spec section 6.7 deferral: the reviewer applies a small mechanical correction itself. Harness limited this to roughly 3 files, 50 changed lines and 30 minutes. Stays deferred while the reviewer is read-only forever (015 rule).
- **Auto-merge.** Out of scope so far; revisit once there is enough live history of delivered PRs. **Required reading first:** the Harness merge incident model (a [merge with unknown outcome](../reference/harness/docs/merge-and-ci/merge-unknown-outcome.md) and [249 CI custody](../reference/harness/docs/merge-and-ci/infra-249-ci-custody.md); code at `git show f93f54b^:src/hermes_orchestrator/{github,gh_merge_transport,ci_settlement}.py`). httpx's default 5 s timeout killed three of three merge calls on the client while GitHub completed them, so the merge looked failed. Fix: record `attempted` before the call, treat an unclassifiable result as a bounded wait and reconcile from GitHub; a merged head's owner until CI is green; a cancelled workflow is not a failed merge; group CI failures by root-cause signature. Switchboard never merges today, so this is dormant. Size M.

**Plans:** [summary](../plans/followups/2026-10-07-followup-002-deferred-from-m4-summary.md).

---

## Phase 3: measure

**Why this phase.** Phases 4 and 5 change prompts, models and review rules. Without a way to re-run real work and compare, every such change is a guess (control-center's own wiki experiment showed no gain and leaked earlier reviews). Build the measuring stick before the changes it judges.

| ID | Item | Status | Size | Depends on |
| --- | --- | --- | --- | --- |
| [008](#008--private-evals) | Private evals (with the CC5 method) | idea | L | 001 (cost and time data), 007 helps |

---

### 008 — Private evals

**Status:** idea. **Added:** 2026-10-05, by the operator: "drop SWE-bench Verified".

**Done looks like.**
- **Task set.** 20 to 50 real Switchboard tasks from our own repos and history, each with an acceptance check. Each task records its brief, its repo SHA, and what counts as done.
- **One command** re-runs the set after any change to prompts, the harness, personas or runtimes. It records pass/fail, correction cycles, time and cost per task in the ledger style, and compares against the last run.
- **Results are local.** Nothing is uploaded, and live quota is spent only when the operator starts a run.
- **Gate.** Prompt and harness PRs (including 009's) cite the eval delta.

**From control-center: the eval method (CC5).** Value high, effort M to L. Source: control-center `app/src/server/eval/` and `docs/research/review-upgrade/README-eval.md` ([review](../research/reports/2026-10-13-control-center-review.md)).
- **Blind re-runs.** Re-run real review jobs on an old commit, blind to the outcome.
- **Contamination check.** Scan transcripts and flag runs that read the existing PR comments as "contaminated"; they do not count.
- **Matching.** Code only proposes match pairs (a new finding against a known one); a model judges each pair, calibrated against an Opus reference on 60 pairs.
- **Outcome table.** Each finding ends as posted / dismissed / fixed.
- **Provenance.** Each run is labelled with a hash of its prompts, and posted comments carry a release marker, so a result ties to the exact prompt set.
- **Lesson (measure before adding context).** Their wiki ablation found that injecting a wiki gave no gain and leaked earlier reviews. Any "add context to the reviewer" idea (015 W1, CC7 memory) should be measured with this method first.

**Salvage rows that target 008** (in [016](#016--harness-salvage-the-rest)): the controlled-comparison design from Harness (matched arms, held-out split with a digest, config fingerprints, "insufficient evidence" under 20 deliveries), the child-mix replay harness for cheaper subagent models, and the experiment rules (one variable per trial, a 90-minute trial).

**Ties.** 013 uses this to check that parallel plans are faster without more corrections; 015 W5 (model tiers) must be measured here before defaults change.

**Plans:** [draft](../plans/followups/2026-10-07-followup-008-private-evals-draft.md) · [delivery plan, with 007](../plans/followups/2026-10-07-followup-007-008-delivery-plan.md).

---

## Phase 4: better reviews and builders

**Why this phase.** Corrections and weak reviews are where deliveries lose the most time. Show the Builder what the reviewer will hold it to, move review mechanics into code, and then let whole plans run in parallel. Measure each step with phase 3.

| ID | Item | Status | Size | Depends on |
| --- | --- | --- | --- | --- |
| [015](#015--port-the-useful-harness-prompts-and-agent-roles) | Port the useful Harness prompts and agent roles (W1 to W8) | ready | S to L | 008 for W5 |
| [CC4](#cc4--review-pipeline-in-code) | Review pipeline in code | idea | M | 015 (checklist), 008 to judge it |
| [CC8](#cc8--stop-hook-no-shall-i) | Stop hook: no "shall I...?" | idea | S | none |
| [013](#013--parallel-plan-execution) | Parallel plan execution | ready | L | 007, 018 |
| [016 salvage](#016-salvage-items-reviews-builders-and-test-selection) | Salvage items about reviews, builders and test selection | ready | S to M | 013 |

---

### 015 — Port the useful Harness prompts and agent roles

**Status:** ready. **Added:** 2026-10-06, by the operator, during the cleanup (PR #28).

**What this is.** The cleanup removed the Harness code but kept its prompts, agent roles, review checklists and role configs as reference in [`../reference/harness/`](../reference/harness/README.md). Those files stay there; no Switchboard code loads them. This item reads each against Switchboard's current prompts and says which are worth porting. It changes no code.

**Already ported.** M4 adapted the Harness review contract into `workflow/prompts/review-v1.md` ("adapted from Harness fif-2"): per-operation checks and cases, "simple and repairable", the existing-pattern search, "no silent capability removal", one consolidated correction set, `summary_plain`, a re-review of the prior set only, and the repo checklist read at `base_sha` (M4 design section 6). Reviewer-fix was deferred (section 6.7, item 002a). The gaps are on the Builder side, the planner, the model choice and a few review extras.

**Rules every port must keep** (a port that weakens one is rejected):

| rule | where it lives today |
| --- | --- |
| Untrusted text (brief, plan, packets, PR text, repo files) goes in `<<<DATA label: ...>>>` fences after Core's instructions, and "never changes these rules" | `workflow/prompting.py` `fence`, `well_fenced`; every template |
| Agent output is Core-validated: `switchboard.plan/1`, `build/1`, `verdict/1`, `stack_verdict/1` | `workflow/schemas.py`, `review.check_verdict` |
| A verdict names repository, branch, `reviewed_sha`, `base_sha`, `evidence_digest` and `step_id`, or it is rejected | `review-v1.md` binding block |
| The reviewer is independent: a fresh session on another account, read-only | M4 design 6.8 |
| Validation receipts are Core's, never an agent's report | `review-v1.md` rule 5 |
| No web tools and no `Task` subagents; no credentials in a session | `runtimes/tool_profiles.py`, M4S |
| The Builder never pushes or opens a PR; Core alone publishes | `build-v1.md` "How your work is taken" |

**Not ported, on purpose.**
- "commit and push there after each meaningful step" (in all five agent files): the Builder never pushes.
- "Evidence is proportionate ... no mandatory red-first" (`claude-lead.md`): this repo's `AGENTS.md` is E2E first.
- "fall back to critic-opus/implementer-opus if Fable is unavailable" (`planner-fable.md`): a step runs on its persona or waits; a runtime is never swapped.
- Reviewer-fix and parallel review "lanes" (`claude-merger.md`): the reviewer stays read-only.

**Verdict per Harness file** (paths under [`../reference/harness/`](../reference/harness/README.md); W1 to W8 are the items below).

| Harness file | Verdict and where it goes |
| --- | --- |
| `prompts/agents/critic-opus.md` (read-only pre-submit critic) | port later as an optional Core-run critique step (W8); until then fold its evidence rule into the Builder's self-review line (W1) |
| `prompts/agents/implementer-opus.md` | merge parts: root cause, smallest fix, trade-offs into `build-v2.md` (W3); the opus tier into W5 |
| `prompts/agents/implementer-sonnet.md` | merge parts: "exactly the scoped change, minimal diff" into `correction-v2.md` and `fixup-v2.md` (W3); the sonnet tier becomes the fix persona slot (W5) |
| `prompts/agents/inspector-haiku.md` | merge parts: only the idea of a cheapest tier, for the orchestrator's routine-question sessions (W5); no helper persona (sessions have no `Task` tool) |
| `prompts/agents/planner-fable.md` | merge parts: root cause, exact files, proving tests into `plan-v2.md` (W4); "strongest model for plans only" into W5; skip the Fable fallback |
| `prompts/claude-lead.md` | merge parts: child briefs name the review contract so the Builder writes to it (W1); smallest independent slices and coupled shared-file changes to one owner (W4); tier table (W5); skip cells, packets, wake signals, handoff, command card, Stop hook, panel labels |
| `prompts/codex-lead.md` | skip: identical to `claude-lead.md` except delegation |
| `prompts/claude-coordinator.md` | merge parts: intake sequencing and structured escalation (W7); skip seat commands, binding drift, the progress log, the drills (E2E worlds cover them) |
| `prompts/hermes-orchestrator.md` | skip: duplicate; no Hermes runtime |
| `prompts/claude-merger.md` | merge parts: "Target documents" from the INFRA-581 addendum (W6); contract already ported; skip the queue, slot, hold, aggregate and CI-custody machinery (Core owns publication; 002a and 013 own the rest) |
| `prompts/codex-merger.md` | skip: duplicate |
| `prompts/claude-harness.md` | skip: Harness-only seat; Switchboard tests those classes in code |
| `prompts/review-contract.md` | merge parts (small): "do not invent adversarial identities or hypothetical callers" and "a candidate that names the skipped cases and why is reviewed on that basis" into `review-v2.md` (W6) and `build-v2.md` (W1) |
| `review-contract-doc.md` | merge parts: section 3 (seven real defects) as worked examples in a starter checklist (W2); section 4 as W8; section 6 on the watch list |
| `hermes-control-PROTOCOL.md` | skip: cmux and Claude channel machinery |
| `skills/hermes-orchestrator-intake/SKILL.md` | skip (Core does it in code); keep one line, the no-broadening rule, in `plan-v2.md` (W4) |
| `config/roles.yaml` | skip the seat topology; merge `model_tier` per role into W5 |
| `config/roles.topology.example.yaml` | skip |
| `config/policies.yaml` | skip for prompts; two ideas go to the watch list |
| `config/playbooks.yaml` | skip: empty in Harness; M4R covers it |
| `config/model-tiers.yaml` | **port** (W5). INFRA-476: "Fable should only be used for implementation plans. Opus and below should be used for implementation" |
| `config/review-checklists/agent-orchestration.md` | merge parts: the nine generic classes into a starter checklist; let the Builder read it (W1, W2); drop the INFRA-400 doc and `reference_docs` lines |
| `config/review-checklists/pr2-reboot.md` | merge parts: the generic classes (W2); skip the fee, CircleCI and `test:capture` items |

The five `config/*.yaml` reference copies were first saved empty by mistake and restored in `06b20a9`; every reference file now matches its original in git byte for byte.

**Worth porting.** Ordered by value for effort. Size: **S** a prompt or template edit, **M** a setting, slot or config field with wiring, **L** a new step kind or a new Core measurement. Ship prompt changes as new `-v2` templates and never edit a `-v1` file: each step records its template name and sha256, and in-flight steps keep their composed text.

| # | improvement | target | size | risk to a Switchboard rule |
| --- | --- | --- | --- | --- |
| **W1** | **Show the Builder what the reviewer will hold it to.** Today `build_prompt` and `correction_prompt` carry no contract and no checklist; only the reviewer sees them. Add the short contract (entry point, state change and transaction, identity checks, retry and recovery, refusal means zero writes, applicable cases only, E2E run, no silent removal) and the repo's `review.checklist` (read by Core at `base_sha`, fenced) to the Builder's data. The Builder states, per changed operation, the cases it skipped and why | `build-v2.md`, `correction-v2.md`; `prompting.build_prompt` and `correction_prompt` take `checklist` as `review_prompt` does | S | None. Static Core text plus base-branch data in a fence. The statement goes in `build.json` `summary_plain`, which the first review does not read (M4 6.1, anchoring); receipts stay Core's. Expect fewer correction cycles |
| **W2** | **A starter review checklist from Harness's recurring classes.** A rename is applied everywhere, grep the old spelling; new durable state only when nothing existing derives the signal; reuse the existing typed helper; a refusal names the command that really clears it; one shared check, not two (launch vs retry); sibling writes in one transaction; tests change in the same candidate; update the lifecycle doc when a state, refusal or command changes; a rollback reuses the forward path; a gate on one path is on every equivalent path; invalidate a cache on every mutation; an accepted gap gets a named follow-up. Add three or four of contract-doc section 3's defects as worked examples (identity by timestamp, delete keyed on the pair only, authorizing row checked outside the compare-and-set, insert-or-ignore reporting success). At most about 40 lines | `docs/review-checklist.md` for this repo (`review.checklist`), and a commented example beside `config.example/repos.yaml` | S | None. Read at `base_sha`, so a candidate cannot weaken it. The reviewer proposes lines in `notes`, the operator merges; 009's allowlist can later include the file |
| **W3** | **Builder turn discipline.** Never end a turn with a command still running; run installs, builds and tests in the foreground with a timeout; if you must stop early, commit what exists and write what is unfinished and the command that resumes it. Root cause, smallest correct fix, match surrounding code, report trade-offs. Formatters on explicit files only. The resume note also feeds `restart-v1.md` after an M4R stall | `build-v2.md`, `correction-v2.md`, `fixup-v2.md`. Exclude "commit and push" | S | None. Does not touch fences, validation or the no-push rule |
| **W4** | **A sharper plan.** `plan.md` states the root cause (defect) or the requirement; the exact files and changes; slices, each the smallest independent change, with the files it owns and what it depends on (coupled shared-file changes in one slice); the tests that prove each, E2E first; the risks. Add "work only the issue in the brief; never broaden into related issues it names" | `plan-v2.md`, `revision-v2.md`. `switchboard.plan/1` is unchanged; slices live in `plan.md` until 013 gives them a schema | S | None. Plan output stays Core-validated; the scope line also helps injection hardening (014) |
| **W5** | **Model tiers as persona defaults.** Plan on the strongest model, build on the default, bounded corrections and fix-ups on a cheaper one, routine-question sessions on the cheapest (haiku mechanical, sonnet bounded multi-file, opus implementation, fable plans, ambiguity and security). Today all personas and `orchestrator_model` use `claude-opus-5-5` | a `fix` persona slot beside plan, build and review (`engine.PERSONA_SLOT`, the Deliver pickers); `model:` in the Planner seed; an `orchestrator.routine_model` setting. Seeds only reach new databases, so existing ones edit in the dashboard and `doctor` hints | M | Capability and fences are enforced in code, so none weakens. A cheaper model may need more cycles, so measure with 008 before changing defaults. No fallback to another model when one is missing (the step waits) |
| **W6** | **Review against target documents, and two prompt lines.** A repo lists `review.target_documents`, read at `base_sha` like the checklist and fenced. Rule: "check the candidate's actual behaviour against the target document itself, not only against the issue text". Also "do not invent adversarial identities or hypothetical callers", and "a candidate that names the skipped cases and why is reviewed on that basis" | `review-v2.md`, `rereview-v2.md`, the two stack templates; `RepoConfig.review`; a `doctor` check | S to M | None. Same trust as the checklist. Existing contract-phrase tests must move with the templates |
| **W7** | **Orchestrator: sequencing and structured escalation.** "Urgent hotfixes first, then operator-stated priority, then oldest; say which rule you applied". Escalation shape: question, why it is the operator's call, facts, options with trade-offs, a recommendation, what waits. The note field is free text (at most 1000 characters), read on a phone | `orchestrator/prompt.py`: the queue bullet in `_PROMPT`, the escalate bullet in `_QUESTION_PROMPT` | S | None. The orchestrator still cannot answer decision, permission or approval questions, worker text stays fenced, and the prompt stays short and stable for caching |
| **W8** | **An optional pre-submit critic.** For risky changes only (shared lifecycle state, a migration, a multi-step external effect), a read-only critique step between build and freeze: its own persona slot and a Core-validated `switchboard.critique/1`; findings go back to the Builder as a pass that is not a review. Not a second reviewer for trivial changes, not a recursive chain, not a standing worker. It is a Core step, since sessions have no `Task` tool | a new step kind and persona role in `workflow/engine.py` and `core/personas.py`; `critique-v1.md` | L | Medium. It must never approve and never replace the independent review on another account; Core classifies "risky", not the Builder. Do it only if 001 or 008 show correction cycles are the main cost |

If only one slice is picked up, take **W1 and W3 together**: they change only the Builder's prompts and are the cheapest cut in correction cycles.

**Watch list (not now).**
- **Baseline receipts** (contract doc section 6, "A baseline is evidence, never a skip or xfail list"): Core runs the required commands once at `base_sha`, keeps counts and failure signatures, and shows the reviewer which failures are new; makes "never lower the E2E pass count" mechanical. Size L. Wait for evidence that red-on-base or lowered counts happen. Required receipts stay required.
- **Reviewer-fix** stays deferred (002a).
- **Aggregate ordering rules** ("designate, then each member's submit-review, then integrate ... then finalize ... merge"; cumulative heads, leased push, `exclude` returns a member as a correction, an idempotent `reconcile`): input to 013's integration branch.
- **Heavy-command permit** (`command-permit run --class heavy`, at most two per seat, a host-wide typecheck lock): input to 013.
- **Memory and disk thresholds** (`policies.yaml` yellow and red): input to 007. Nothing under `switchboard/src` checks free disk or memory today.
- **"Approve the same recovery twice, then automate"** (`stall_consultations_before_automation: 2`): input to 003.

**Open questions.**
- Should W1 also give the Builder the repo checklist when it grows past about 40 lines, or only the first N bytes?
- Should the `fix` slot (W5) default to the Builder persona, so nothing changes until the operator picks a cheaper one?
- Is a starter checklist (W2) wanted for other registered repos, or only this one?

**Plans:** [draft](../plans/followups/2026-10-07-followup-015-port-harness-prompts-draft.md) · [delivery plan, with 003](../plans/followups/2026-10-07-followup-003-015-delivery-plan.md).

---

### CC4 — Review pipeline in code

**Status:** idea. **Value:** high. **Effort:** M. **Source:** control-center `app/src/server/jobs/triage.ts`, `checked-defects.ts`, `second-pass.ts`, `postfilter.ts`, `config/findings.schema.json`, `config/review-checklists/` ([review](../research/reports/2026-10-13-control-center-review.md)).

Move the mechanics of a review out of the prompt and into Core:
- **Triage in code only:** sort the diff into risk buckets and choose which checklists apply, with no model.
- **Checked list:** the reviewer must report every checklist item in a `checked` list: either checked (with method and result) or not reached (with a reason). A checked item that names a defect **automatically becomes a draft finding**.
- **Second pass:** in the same session, try to refute each finding.
- **Post-filter:** drop findings with confidence below 0.5, and cap an unproven "high" at medium.
- **Forced third pass:** zero findings while checklist items remain unchecked forces a third pass.
- **Finding format:** a plain-terms summary for product readers first, with the technical details folded below it (fits `summary_plain`).

Fits on top of 015 W2 (the starter checklist) and the verdict schema in `workflow/schemas.py`. Judge it with 008's blind re-runs before making it the default.

---

### CC8 — Stop hook: no "shall I...?"

**Status:** idea. **Value:** medium. **Effort:** S. **Source:** control-center `scripts/hooks/stop-reeval-guard.py`.

If an agent's turn ends with "shall I...?" or a recommendation it did not carry out, block the stop once and make the agent decide. Nudge harder in an away-from-keyboard window. For Switchboard this is a hook in the Builder's turn discipline (015 W3) and must respect the rule that agents never register hooks (hooks live in operator config behind the agent-config gate).

---

### 013 — Parallel plan execution

**Status:** ready. **Added:** 2026-10-05, by the operator ("save that rule even in the platform that we are building").

**The rule (learned building M4 to M4S).** Run independent work in parallel wherever the dependencies allow:
- **Tasks:** every unblocked task runs at once, each in its own worktree. One integrator merges.
- **Dependencies:** a task starts as soon as *its own* dependencies merge, not when the whole wave finishes.
- **Milestones:** the next milestone's early tasks start on the current integration branch, and the earlier milestone is merged in as it lands.
- **Reviews:** a read-only review of merged work overlaps the next wave's build.
- **Checks:** light per task (its own tests, touched suites and E2E); the full suite once per wave, run by the integrator as the gate. Per-task full suites run at the same time on one machine were the biggest slowdown (8 to 13 min each, seven at once).
- **Merges:** shared-file edits are fenced so merges are mechanical. An appended-block conflict keeps both blocks. As-built notes after every merge tell later tasks the real interfaces.
- **Evidence:** M4b overlapping M4L saved about 3 h; starting tasks on their own dependencies saved 30 to 60 min per wave; waiting between milestones and per-agent full suites cost hours.

**In Switchboard.** Today a delivery is one task: plan, build, checks, review, PR. Big work is a series of separate deliveries the operator starts by hand.

**Done looks like.**
1. **A plan with tasks.** An approved plan can declare tasks, each with its dependencies and the files it owns. The planner writes this; the operator approves it at the plan gate, with the dependency graph shown on the phone.
2. **An integration branch** per plan, owned by Core. Each task is a child delivery on its own worktree, branched from the integration branch once its dependencies have merged.
3. **Parallel scheduling within capacity.** Core starts every unblocked task, up to the account and run limits (M3c capacity, and 007).
4. **Light checks per task, full gate per wave.** Each task's validation runs only the repo's "task" checks; when a wave's tasks have merged, Core runs the repo's full "gate" checks on the integration branch. A failed gate stops new starts and asks the operator.
5. **Core merges, with deterministic rules.** A non-trivial conflict becomes a fix-up task for a builder, or a question to the operator. An LLM never resolves a conflict silently.
6. **As-built notes:** Core records each merged task's summary, interfaces and changed files; every dependent task's prompt includes them (fenced).
7. **Overlapping reviews:** a read-only review of the merged wave runs while the next wave builds.
8. **One PR at the end:** the integration branch, reviewed as a whole, published as exactly one PR (M4's rule). Stacked PRs per milestone are an option.
9. **Work report (001):** waves, timings, merges, gates and stalls on the phone.

**Ties.** M4R stall handling applies per task unchanged; M4S role isolation and egress per task; 007 decides how wide a wave can go; 008 measures whether parallel plans are faster without more corrections; 018 isolates ports and databases for parallel builders on one repo.

**Open questions.**
- Should the plan schema for tasks (dependencies, owned files) be a new structured section of the plan output, or a separate "task graph" output?
- Should conflicting edits to one shared file be serialised automatically?
- Should the default maximum wave width be the run limit, or lower?

**Plans:** [summary](../plans/followups/2026-10-07-followup-013-parallel-plan-execution-summary.md).

---

### 016 salvage items: reviews, builders and test selection

Rows from the Harness salvage audit ([full audit in phase 7](#016--harness-salvage-the-rest)) that belong with this phase. Same table format: size S = a task or less, M = a few tasks, L = a milestone. Paths with `f93f54b^:` are read with `git show f93f54b^:<path>`.

| Harness path(s) | What it was | Worth reusing in Switchboard | Target | Size | Verdict |
| --- | --- | --- | --- | --- | --- |
| [315 impact testing](../reference/harness/docs/testing-and-docs/infra-315-impact-testing.md); `f93f54b^:src/hermes_orchestrator/impact_testing.py`, `tests/test_impact_testing.py` | Pytest-testmon test selection, expanded by a hand-kept "mandatory safety map", bound to a SHA-chained baseline, with exactly one authoritative full-suite run per final SHA whose evidence is reused. Every gap falls back to the full suite | 013's "light checks per task, full gate per wave" needs a rule for what light means. This is a tested one, and the SHA-bound evidence reuse stops a full suite running twice on one commit | 013 | M | restored doc, port idea |
| [477 host pressure](../reference/harness/docs/operations-and-recovery/infra-477-diagnosis.md); `f93f54b^:src/hermes_orchestrator/{resources,admission,command_permits}.py` | Green, yellow and red admission with hysteresis (worsens at once, relaxes after N calm samples); hold new children and never kill running ones; the available-memory floor read yellow six minutes before the kernel pressure level did; host-wide exclusive permits per command class (typecheck, full pytest) with an evidence ledger | Switchboard limits runs by a count (`max_concurrent_runs`). 013 found concurrent full suites the biggest slowdown. A host permit for the full suite and a pressure gate for new workers are the two fixes | 013 / 007 | M | restored doc, port idea |
| [280 derived readiness](../reference/harness/docs/design-lessons/infra-280-derived-readiness.md), [280 inventory](../reference/harness/docs/design-lessons/infra-280-inventory.md) | A stored `dependency_ready` flag competed with the graph's own answer, and five readers disagreed. The fix derives readiness from the graph everywhere; the inventory lists every duplicated fact | Direct input to 013 and M5: task readiness and wave membership must be derived from the dependency edges, never stored | 013 | S | restored doc |
| `f93f54b^:src/hermes_orchestrator/{completion_barrier,residual_completion,acceptance}.py` | Do not project Done while review corrections, open claims or running children remain; operator acceptance gates | A delivery in Switchboard ends at the operator's PR review, so this is covered. Revisit for 013's plan completion | 013 | S | skip |
| `f93f54b^:src/hermes_orchestrator/{plain_text,publication_narrative}.py`, `docs/infra-455-candidate-notes.md` | A pure, idempotent `hygiene()` that rewrites internal phrasing in PR bodies and comments into plain language and glosses bare ticket IDs, leaving code, URLs and `path:line` untouched | Switchboard's `workflow/body.py` is pure and the PR is read by the operator and sometimes others. One function applied to the body is a cheap upgrade | 001 | S | port idea |
| `f93f54b^:src/hermes_orchestrator/{review_holds,aggregate_*,merger_*,codex_merger,reviews,merge,ci_window,circleci}.py`, `docs/review-ordering-holds.md`, `docs/infra-{288,445}-*.md` | The Merger: holds, stacked and aggregate PRs, CircleCI merge windows | Harness-only. M4b covers stack review read-only | none | none | skip |
| `f93f54b^:schemas/{review-verdict,correction-packet}.json` | JSON schemas for the verdict and correction packets | Already carried into `workflow/schemas.py` | none | none | skip |

---

## Phase 5: the learning loop

**Why this phase.** Once Switchboard can measure itself (phase 3) and run cheap work on spare quota (phase 1), it can mine its own failures and maintain itself. Start narrow (instructions and skills only, never its own code), keep every change behind the operator, and check that each change moved a number.

| ID | Item | Status | Size | Depends on |
| --- | --- | --- | --- | --- |
| [004](#004--self-review-cleanup-and-maintenance) | Self-review, cleanup and maintenance jobs | idea | L | a job table (016), CC2 |
| [CC3](#cc3--error-mining) | Error mining (first concrete piece of 003) | idea | M | CC2, 004 job table |
| [CC6](#cc6--send_feedback-tool-for-agents) | `send_feedback` tool for agents | idea | S to M | none |
| [CC7](#cc7--capped-operator-memory) | Capped operator memory | idea | M | 008 to judge it |
| [009](#009--improvement-lane) | Improvement lane (skills and agent instructions only) | idea | M | 008, CC3 |
| [003](#003--self-improvement) | Self-improvement: Switchboard improves its own code and product | idea | L | 001, 004, 008, 009 |

---

### 004 — Self-review, cleanup and maintenance

**Status:** idea. **Added:** 2026-10-05, by the operator.

**The problem.** Code rots: dependencies age, tests get flaky, docs drift, unused code piles up. Every milestone so far needed a final review that found real security issues. That review should not happen only at milestone ends, or only when someone remembers.

**Done looks like.** Scheduled **maintenance jobs**. Each is a Switchboard workflow (read-only by default) that ends in a short report when nothing needs doing, or a proposal delivered as a normal PR after the operator approves it.

| Job | Cadence | Output |
| --- | --- | --- |
| **Security self-review**: the same focus as the milestone final reviews (key and token paths, untrusted text, authority, git integrity, sandbox) over the code changed since the last pass | weekly + after each merged milestone | findings with file:line, scenario, fix; Critical ones ping Telegram |
| **Dependency check**: outdated or vulnerable Python/npm deps, CLI versions (claude-agent-sdk, codex-cli, gh) | weekly | one bundled update PR, full suite + E2E run |
| **Flaky-test hunt**: tests that failed then passed, slowest tests, wall-clock waits | weekly | a list + fix PR for the worst offender |
| **Dead code and UNUSED markers**: anything marked UNUSED, unreferenced modules, stale fixtures | monthly | a deletion proposal (never deletes without approval) |
| **Docs drift**: README, deploy README, config examples and doctor checks vs the code (the `test_docs_*` tests cover some of it) | after each milestone | doc fix PR |
| **Ledger update**: fill actuals from git and PR data, refresh rates | after each milestone | ledger PR |
| **Live checklist re-run** (opt-in, spends quota) | monthly or before a release | pass/fail per item |
| **Prompt-cache TTL check** (CC10, [phase 1](#cc10--prompt-cache-ttl-check)) | monthly | the measured delta; keep or change the TTL setting |
| **Error mining** (CC3, below) | weekly, on spare quota | labelled clusters and a prompt-edit proposal |

**Rules.**
- Jobs run under their own low-priority capacity, so they never block deliveries.
- Every job is read-only until the operator approves a proposal. Deletion follows the standing rule: propose, approve, then delete.
- Each job's report follows the work-report format (001): what was checked, what was found, links, time spent.
- A job that finds nothing says so in one line. No noise.

**Open questions.**
- What should each job's cadence be, and should the security self-review always ping Telegram or only on Critical?
- Which persona runs reviews: Codex by default, like deliveries?
- Should the dependency job open PRs on its own, or only propose?

**Related.** 003 (same pipeline, different input); the post-implementation cleanup after M5 is the first manual run of the dead-code job; suite speed and the macOS sandbox in [phase 7](#leftovers-from-002-and-011).

**Salvage rows that target 004** (in [016](#016--harness-salvage-the-rest)): the daemon-owned job table (needed first), the dead-man's switch and per-kind notification limits, the database integrity job and startup timing, worktree reclaim rules (before any reclaim exists), generated reference docs with a `--check`, legacy-upgrade tests, the durable-identifiers rule, and the atomic-transitions checklist for the next outbox.

**Plans:** [summary](../plans/followups/2026-10-07-followup-004-self-maintenance-summary.md).

---

### CC3 — Error mining

**Status:** idea. **Value:** high. **Effort:** M. **Source:** control-center `app/src/server/bucket/error-mining/` ([review](../research/reports/2026-10-13-control-center-review.md)). The first concrete piece of 003.

- **Code scans** 7 days of transcripts for failed tool calls, clusters the error lines, and counts the tokens wasted per cluster.
- **A cheap model (Haiku) labels** each cluster: fixable by instruction / environment / noise.
- **A stronger model edits** `CLAUDE.md` and prompt files for the "fixable by instruction" clusters, behind a size guard: at most 40 lines added, and the file stays at or below 120 lines. The diff is kept, and only its own files are committed.
- Runs as a spare-quota job (CC2). The transcript readers must be bounded-memory (016: a 30 to 120 MB transcript read whole cost 4 to 5 GB). Edits go through 009's lane (operator approves; path allowlist enforced by Core).

---

### CC6 — `send_feedback` tool for agents

**Status:** idea. **Value:** medium to high. **Effort:** S to M. **Source:** control-center `app/src/server/mcp/feedback-tools.ts`, `feedback/triage.ts`, `prompts/jobs/feedback-triage.md`.

- Agents get a `send_feedback(kind, text)` tool (in Switchboard's own in-process tool, so no new MCP server).
- **Batches** go to a triage session with **no tools and no MCP**; items are fenced as untrusted text.
- A **code guard** downgrades any risky "taken" to "needs the operator".
- **Fixes are off by default.**
- This is an input signal for 003 and 009 ("operator friction" and "agent friction").

---

### CC7 — Capped operator memory

**Status:** idea. **Value:** medium. **Effort:** M. **Source:** control-center `app/src/server/memory.ts`, `prompts/memory/`. Also matches the Harness `operator_memory.py` (016: one capped markdown file per role, four fixed sections, versioned in a config repo, composed into every prompt).

- A **6,000-character file per role** with sections **Rules / Facts / Patterns / Inbox**.
- Dismissing a finding with "remember this" (or a chat line marked remember) **appends to the Inbox**.
- An **idle session folds the Inbox** into the other sections later.
- **Committed on every write.**
- **Measure before shipping:** CC5's lesson is that extra context can give no gain and leak earlier reviews. Judge it with 008.

---

### 009 — Improvement lane

**Status:** idea. The first, narrow step of 003. **Added:** 2026-10-05, by the operator.

**Done looks like.**
- **Scope.** An agent may open a PR that edits **only** skills, `CLAUDE.md` and `AGENTS.md`, and the operator approves it. The orchestrator never rewrites its own code.
- **Enforcement.** The path allowlist is enforced by Core at freeze. Any other path refuses the candidate, and the agent-config gate always asks.
- **Evidence.** Proposals come from 003's signals (repeated corrections, operator edits, recurring review findings), from CC3's error mining, and cite 008's eval delta when one exists.

**Salvage:** the Harness capped operator memory (CC7) is the substrate this lane edits.

**Plans:** [summary](../plans/followups/2026-10-07-followup-009-improvement-lane-summary.md).

---

### 003 — Self-improvement

**Status:** idea. **Added:** 2026-10-05, by the operator.

**The problem.** The operator wants a section where Switchboard improves its own codebase and product, using itself.

**The idea.** Switchboard is just another repo. Register `harness-app` with itself and let the same pipeline deliver its own improvements: plan gate, build, sandboxed checks, independent review, one PR, operator merges. Nothing merges without the operator. What is new is **where the work comes from**: evidence Switchboard already records, not an agent's opinion.

| Source | Signal | Example proposal |
| --- | --- | --- |
| Its own runs | Steps that ran over their usual time, retries, stalls, correction cycles, capacity waits | "Review step averages 3 correction cycles on X repo; the checklist misses Y" |
| Operator friction | Questions you answered the same way repeatedly, cancels, "take over manually", edits to plans | "You always change Z in plans; make it a planner rule" |
| Failures | Invariant breaks, internal failures, flaky tests, recovered crashes | "Recovery path P fired 4 times this week" |
| Reviews | Recurring finding classes in the final reviews (the execution records list them) | "3 of 4 milestones had a sandbox finding; add a standing check" |
| Research radar | Trends from the research instructions (see [`../research/`](../research/README.md)) | "Tool T is now the common way to do U" |
| Follow-ups backlog | Items in this plan | none |
| Agent errors and feedback | Clustered failed tool calls (CC3), agent `send_feedback` (CC6) | "This error costs 2M tokens a week; add one line to the prompt" |

**Done looks like.**
1. **Improvement inbox.** A weekly (or on-demand) "improvement pass" reads the signals. It writes at most N proposals, each with the evidence (linked rows and counts), the expected gain, a size estimate and the risk. Proposals land in the dashboard and as new numbered ideas in this plan. Nothing starts on its own.
2. **One tap to deliver.** Approving a proposal creates a normal delivery against Switchboard's own repo, with the usual plan gate. Security-sensitive areas need an extra explicit confirmation: sandbox, git pin, auth, publication, the agent-config gate.
3. **Self-hosting guard rails.** A self-delivery never runs on the instance it is changing: it builds on a branch, the operator merges, and the operator redeploys. The daemon's own config, sudoers and deploy files are always behind the agent-config gate. Self-PRs are labelled `self-improvement`.
4. **Close the loop.** After a shipped improvement, the next pass checks whether the signal moved (for example fewer correction cycles) and records it in the ledger.

**Open questions.** Schedule or on request only? Cap proposals per week? Which areas need the extra confirmation beyond the plan gate (the list above is a first cut)? A dedicated reviewer persona for self-PRs, for example a stricter checklist?

**Salvage rows that target 003** (in [016](#016--harness-salvage-the-rest)): self-update with a health probe and rollback (the missing last step of 003 and 009), the per-block token-cost analyser (evidence), and the Harness idea "approve the same recovery twice, then automate" ([015 watch list](#015--port-the-useful-harness-prompts-and-agent-roles)).

**Related.** 001 (work report and stall detector produce much of the evidence), 004, and the research radar.

**Plans:** [draft design and plan](../plans/followups/2026-10-07-followup-003-self-improvement-draft.md) · [delivery plan, with 015](../plans/followups/2026-10-07-followup-003-015-delivery-plan.md).

---

## Phase 6: security and tools

**Why this phase.** M4S and M4R made the builder credential-free and sandboxed. What remains is the next layer: the gaps real 2026 attacks used, one host-side door for external tools, and a check that Switchboard does not repeat another project's weak spots. Run the audit item (CC11) early; it is small.

| ID | Item | Status | Size | Depends on |
| --- | --- | --- | --- | --- |
| [CC11](#cc11--dont-repeat-control-centers-weak-spots) | Don't repeat control-center's weak spots (audit) | idea | S | none |
| [014](#014--prompt-injection-hardening-beyond-m4s) | Prompt-injection hardening beyond M4S | idea | S to M each | none |
| [012](#012--tool-gateway) | Tool gateway: one host-side door for every external tool (CLI first) | ready | L | M4S (shipped) |
| [002b](#002b--per-account-os-users-within-one-runtime) | Per-account OS users within one runtime | idea | M | none |

---

### CC11 — Don't repeat control-center's weak spots

**Status:** idea. **Size:** S. **Source:** the 2026-10-13 control-center review ([report](../research/reports/2026-10-13-control-center-review.md)).

Their review found four problems:
- **(a) Web auth fails open.** A request without the edge header is admin, while agents on the same box run with permission checks skipped, so a prompt-injected PR could `curl` the local admin API.
- **(b) PR review sessions get none of their untrusted-input isolation.**
- **(c) Tests default to the production DB, and 37 DB tests silently skip.**
- **(d) A 3.5k-line god service and free-text job status.**

**Action (audit, then fix what it finds).**
- Audit that Switchboard's dashboard and API cannot be called by agent processes (over loopback or the tailnet) without auth, and that auth fails closed.
- Audit that no test can touch `~/switchboard-state` (tests use the throwaway state dir in the E2E worlds; add a guard that fails if the real path is opened).
- Check reviewer sessions get the same fencing and isolation as builders (they should: M4S roles).
- Watch (d) as a size and typed-status rule: keep job and step status typed, and split any module that keeps growing.

---

### 014 — Prompt-injection hardening beyond M4S

**Status:** idea (three items moved into M4S; the rest wait here). **Added:** 2026-10-05, from the operator's research radar report [`2026-10-05-prompt-injection-mcp-security`](../research/reports/2026-10-05-prompt-injection-mcp-security.md).

The report confirms M4S matches where the field has converged (Rule of Two, a builder with no credentials, a deterministic publisher, egress allowlists, MCP pins). It names the gaps real 2026 attacks used: Comment and Control, Clinejection and GitInject (report findings 2 to 4 and 9).

**Moved into M4S (controller ruling, 2026-10-05; done).**
1. **Agent setting sources pinned per role.** No project settings sources, auto-memory off, Codex project config untrusted. Repo instructions come only from the **base-branch** copy, read by Core and put into the prompt as fenced data (GitInject: config-file injection beats 7 of 9 models).
2. **A pre-PR exfiltration scan of the diff** before the deterministic `gh` step: secret patterns after decoding base64 and hex, high-entropy blobs, new URLs and domains, env or `ps`-shaped dumps. A hit escalates to the operator.
3. **Credential isolation, proven by a canary.** The builder's shell must not read its own agent CLI's credentials or any other process's `/proc/*/environ`; where the sandbox can't guarantee it, the gap goes on the live checklist.

**Still open (report "Candidate follow-ups").**

| Idea | Size | Report |
| --- | --- | --- |
| Reviewer narrative isolation: judge the diff first with no builder summary, then check the builder's claims against the diff | S to M | #9 (Sevra-Bench) |
| Strip and flag hidden content in Linear/PR text (HTML comments, zero-width, bidi, tag chars, collapsed `<details>`), and show the operator an "agent view" | S | #10 |
| Approvals bound to the hash of the plan, diff or command, with expiry; no blanket "always allow" for state-changing steps | S | #12 |
| Append-only, hash-chained tool-call audit log per run (OWASP MCP08) | S to M | #11 |
| MCP pin drift: re-hash on `tools/list_changed`, show the operator a readable diff, one-tap rollback | S | #6, #15 |
| Install-script quarantine (`--ignore-scripts` by default) and vetting of new dependencies against advisory and malware DBs | M | #5 |
| Per-PR short-lived GitHub App tokens on Core | M | #2 |
| An end-to-end injection replay suite: seeded malicious issues, PR stacks, `CLAUDE.md` and tool descriptions run against the real pipeline | M | #13 |
| Size caps on untrusted input (denial-of-wallet). Partly built: M4L briefs are capped at 32k characters | S | GitInject |

Tool gateway items (Code Mode CLI, response projection and redaction) are in [012](#012--tool-gateway). Salvage rows that target 014 (in [016](#016--harness-salvage-the-rest)): the shell-command review gate (compare with `hook_guard.py`), the HTTP timeouts test, and the confirmed-command trust model of the Harness remote console (shape for hash-bound approvals and the replay suite).

**Plans:** [summary](../plans/followups/2026-10-07-followup-014-injection-hardening-summary.md).

---

### 012 — Tool gateway

One host-side door for every external tool (CLI first).

**Status:** ready. Builds on M4S. Research-checked 2026-10-06. **Added:** 2026-10-05, by the operator. Sources:
- Uber Engineering, "Designing MCP Gateway: Uber's MCP Management Platform", https://www.uber.com/us/en/blog/designing-mcp-gateway/ (the operator pasted the full text; Uber reports "over 800 MCP servers and over 5000 tools").
- An X thread: "I've changed all the MCPs for a CLI, much faster" and "one CLI replaces 10 MCPs... token usage is much lower".

**Verified 2026-10-06** ([radar report](../research/reports/2026-10-06-symphony-and-uber-gateway.md)): the Uber article exists at that URL, dated **2026-10-01** on the page, eight named authors. The 800 and 5,000 figures are Uber's own claim from one post. Every Uber design point below was found in the page text. Two differences: (1) the article has no audit log (only "built-in observability and security"); the audit line per call is Switchboard's own requirement; (2) Uber's policy is per caller actor type (human, service, agent), never "role"; per-role is Switchboard's refinement. The article does not mention prompt injection or sandboxing; it trusts tool responses apart from PII redaction. Switchboard keeps its rule: responses from outside are untrusted and fenced. Still unverified: the X thread's claims, and the "1,000 tools / 40% fewer tokens" figures some third-party pages quote.

**The idea in Switchboard terms.** Switchboard is already a small version of Uber's gateway: credentials stay on the host (agents never hold GitHub or Linear tokens; Core makes those calls), and workers run strict MCP with only Switchboard's own in-process tool. This item makes the pattern general:
- **One gateway, run by Core on the host.** Every external tool an agent may use goes through it: Linear read, GitHub read, docs search, internal APIs later.
- **CLI first.** Agents call a small `sb-tool <tool> <args>` command over a local socket, the way they use `git` and `gh`. No tool schemas in the context window, fewer tokens than MCP. MCP remains an adapter where a client needs it.
- **Per-role policy at the gateway, not in the prompt.** Which role may call which tool with which arguments (M4S allowlists), plus rate limits, an audit log per call, and secrets that stay on the host.
- **Discovery on demand (the "Omni MCP" idea).** `sb-tool list` and `sb-tool help <tool>` load only the tool needed. Skills already work this way.
- **One place to pin and review.** A registry of tools with owner, version and hash replaces per-repo MCP servers; it fits M4S hash pinning and simplifies egress (agents reach the gateway; the gateway reaches the world).

**Trade-offs.** CLI vs MCP: CLIs are cheaper in tokens and agents know shells well, but a raw CLI bypasses tool-level permission prompts, so the gateway must be the enforcement point. Scale: Uber needed AutoCrawler for thousands of APIs; Switchboard has a handful, so a hand-written registry is enough.

**Done looks like.**
- **Gateway.** A Core-owned gateway with a CLI shim in every worker sandbox; the only route to external tools, enforced by M4S egress.
- **First tools.** `linear issue`, `gh pr view` (read-only) and a docs-search tool, each with per-role policy and an audit trail in the task timeline.
- **No secrets in workers.** Tests show no credential is readable inside a worker and every call is logged and attributed to a run.

**What Uber's article adds, and what Switchboard takes.**

| Uber's design | Take for Switchboard |
| --- | --- |
| **Code Mode is their default for coding agents** (`aifx`: `mcp list`, `mcp search`, `mcp call`; no MCP server installed; agents write output to files and grep) | **Yes, the core of 012.** `sb-tool list / search / call` writes results to the run's `.switchboard/` scratch and the agent greps the file. Tool schemas never enter the context |
| **Omni MCP:** `discover_server`, `discover_tools`, `get_tool_schema`, `invoke_tool`; incremental discovery | **Yes, as the MCP adapter** for clients that only speak MCP. Same four verbs, same policy behind them |
| **"Discovery doesn't imply exposure."** Every tool starts disabled; owner reviews and enables; description changes are approved config diffs with rollback | **Yes.** Registry tools start disabled; the operator enables a tool for a role; description and policy changes are diffs behind the operator's approval (like the agent-config gate), with a recorded version to roll back to |
| **Tool-level authorisation per caller actor,** server-level policy with per-tool overrides | **Yes, per role** (planner, builder, reviewer, stack reviewer, orchestrator) and per tool, recorded in the persona snapshot |
| **Redaction of PII and sensitive data in tool responses** | **Yes:** reuse `activity` redaction on every gateway response; outside responses are untrusted and fenced |
| **Response Projection:** the agent asks for only the fields it needs | **Later.** Start with file output plus grep |
| **Third-party servers:** the gateway relays the user token and exchanges it; the agent holds neither | **Already our rule;** the gateway generalises it |
| **Hot config reload** | **Yes:** the registry is Core data. A running session keeps the version it started with (see "Next", item 1) |
| **AutoCrawler:** IDL scanning plus LLM-written descriptions | **No.** A hand-written registry is enough |

**Revised first slice.**
1. **Registry and gateway.** A Core-owned tool registry (owner, version, hash, disabled by default, per-role enablement, diff and approve) and a gateway on a local socket that only workers can reach.
2. **The `sb-tool` CLI** in worker sandboxes with `list`, `search` and `call`; output goes to a file under `.switchboard/` and the command prints the file's path.
3. **First tools:** Linear issue read, `gh pr view` (read-only), and docs search, each with redaction and an audit line in the task timeline.
4. **M4S egress.** Workers reach the gateway and the model APIs only; the gateway is the one process that reaches tool backends.

**How it fits the operator** (solo, one server, a few repos, phone-first). Take the idea, not Uber's platform. It gives: (1) agents never hold keys, so a tricked agent can't leak one; (2) cheaper, faster agents, since a tool is looked up only when needed and results are grepped from a file; (3) one place to add a tool, enabled per role, with no per-repo MCP configs to sync, pin or audit; (4) each external call as a line in the task timeline on the phone; (5) simple egress. **Not needed at this scale:** AutoCrawler (5 to 15 hand-written tools), owner workflows, response projection.

**Realistic first version** (one small milestone after M4S): `sb-tool` with `list`, `search`, `call`, output to a file; tools `linear issue <id>`, `gh pr view` and `gh pr diff` (read-only), `docs search`, plus one tool the operator actually uses (Sentry, logs, a DB, Vercel or Slack; to choose).

**Usable today, outside Switchboard,** for the operator's own Claude Code and side agents: prefer CLIs over MCP servers where one exists (`gh`, the Linear CLI, `psql` with a read-only user); one short skill per CLI covering how to call it and to write large output to a file and grep it; keep credentials out of project config (shell environment or keychain). This is Uber's Code Mode at personal scale.

**Open:** which external tools does the operator actually use? Those become the first registry entries.

**Next** (from the 2026-10-06 radar check against Uber's article and OpenAI Symphony's host-side tool model, `SPEC.md` section 10.5 at commit `be10a1b`; [report](../research/reports/2026-10-06-symphony-and-uber-gateway.md)). Symphony hides the token from the agent as 012 does, but in what was read has no per-role policy, no per-call audit and no discovery step (not searched exhaustively), and its tools are broad passthroughs such as raw GraphQL (`linear_graphql`). Small gaps to adopt:
1. **Pin the registry per run (S).** Record the registry version and hash in the persona snapshot when a run starts and use it for the whole run (Symphony binds tool specs "to one session snapshot", `SPEC.md:1096-1098`). This replaces "read per call" for running sessions; each audit line can name the version.
2. **Tool metadata (S).** Each entry states whether the tool can change external state, its scope and its error behaviour (`SPEC.md:1115-1120`). Start with a read-only flag.
3. **Fail fast on an unknown tool (S).** `sb-tool call <unknown>` returns a structured error at once and the run continues (`SPEC.md:1083-1089`, `1113-1114`).
4. **Server-level default with per-tool overrides (S, optional).** A "linear: read" group per role keeps config short; skip until the registry has more than a handful of entries.

Not adopted: AutoCrawler, and Uber's trust in tool responses. Response Projection stays "Later" (it probably adds schema tokens to every call; my inference, not Uber's figure).

**Salvage rows that target 012** (in [016](#016--harness-salvage-the-rest)): the CLI-redesign lesson (fix the noun-verb naming rule and where hook entry points live before `sb-tool` lands), generated per-role command cards plus the 223 `--help` lookups measurement, and secrets by Keychain reference plus the "check live evidence of where a tool is granted" lesson.

**Plans:** [summary](../plans/followups/2026-10-07-followup-012-tool-gateway-summary.md).

---

### 002b — Per-account OS users within one runtime

**Status:** idea. **Source:** M4 execution record, split from old item 002.

Today all accounts of a runtime share one worker user. Give each account its own OS user, so one account's files and processes cannot be read by another. Related to the credential-isolation canary in 014 and to the long-lived setup-token question in 016 (is a worker holding a long-lived model token acceptable under M4S?).

---

## Phase 7: salvage and leftovers

**Why this phase.** Small or speculative items that no earlier phase needs, plus the salvage map of what the Harness cleanup removed. Pull an item forward into an earlier phase when something starts to hurt, and give it its own number then.

| ID | Item | Status | Size | Depends on |
| --- | --- | --- | --- | --- |
| [016](#016--harness-salvage-the-rest) | Harness salvage map (usage census, job table, notifications, drain and reboot recovery, self-update rollback, `explain` and `stuck`, and more) | ready | S to L each | varies |
| [002c](#leftovers-from-002-and-011) | Leftovers from 002 and 011 (agent-config `@path` imports, macOS sandbox, `step_id`, suite speed, Symphony gaps) | idea | S each | none |

---

### Leftovers from 002 and 011

**Status:** idea. **Source:** the M4 execution record (old item 002) and the 2026-10-06 Symphony radar check (old item 011, now removed; its lifecycle items shipped in M4S, M4R and M4L).

From 002:
- **Agent-config gate gaps** (M4 final security review M8). The gate misses files that `CLAUDE.md` imports with `@path`, and edits made through a symlink that already existed at base. (Small, security-relevant; pull forward into phase 6 if it bites.)
- **macOS validation sandbox.** Best effort today: allow-default with denials. Move to a deny-default profile, or run validation in a VM or container on the Mac.
- **Validation `step_id` in `ValidationOut`.** The timeline currently infers which step a validation belongs to.
- **Suite speed.** The full suite takes 7 to 13 minutes. Consider `pytest-xdist`.

From 011 ("Next", gaps worth adopting from OpenAI Symphony, checked against its code at commit `be10a1b`; [radar report](../research/reports/2026-10-06-symphony-and-uber-gateway.md)). The 011 verdicts: the operator-merges rule is stricter than Symphony's agent-side merge; stall handling shipped in M4R ahead of Symphony; do not copy unlimited retries with one stall signal, unsandboxed repo shell hooks, agent-side merge, or trust in the deployer for approval and sandbox policy. Open gaps, each small:
1. **Tracker reconciliation of running work (S).** Every tick, re-fetch the Linear state of every running task, and again before any restart. Stop a run whose issue was cancelled or left the active states (`SPEC.md:803-811`, `831-839`). First check whether M4L already does this.
2. **Operator-triggered config reload (S to M).** Symphony hot-reloads `WORKFLOW.md` and keeps the last good config on an error (`SPEC.md:562-578`). M4R needs a daemon restart to fix a hook. Add a reload button or command with last-known-good, keeping the rules that agents cannot change config and that an open task keeps its repo's hooks.
3. **Park on an input request (S, check first).** Symphony parks a run whose last event was an input or approval request instead of restarting it (`orchestrator.ex:608-623`). M4R has no such cause. Worth doing only if a Switchboard runtime can raise such a request that Core does not auto-deny; not checked.
4. GitHub Issues adapter reuse: see [010](#010--github-issues-intake).

Unverified: Symphony's star growth over time, and the OpenAI announcement page (it returned 403). The "500% more landed PRs" figure is a vendor claim.

---

### 016 — Harness salvage: the rest

**Status:** ready. **Added:** 2026-10-06, by the operator, during the Harness cleanup (PR #28 and after). The prompts, agent roles, review checklists and role/policy configs are 015's; this item audits everything else that was deleted. Rows that belong to reviews, builders, test selection and parallel plans are in [phase 4](#016-salvage-items-reviews-builders-and-test-selection); the merge-incident row is in [002a](#002a--pr-reviewer-bot-reviewer-fix-and-auto-merge).

**The problem.** The cleanup removed about 1,400 Harness files: the `hermes_orchestrator` Python package (279 modules and 140 SQL migrations), 494 test files and fixtures, the TypeScript control channel, the `config/` examples, the operator tools and about 320 docs. Most was Harness-only machinery. Some holds things Switchboard lacks: how to read Claude usage, how to renew logins, a job table, notifications that survive a dead daemon, reboot and drain runbooks, host-pressure admission, test selection, an eval design, and a long list of incidents with the lesson learned. Nothing was lost (it is all in git), but nobody will search 1,400 deleted files. This is the map.

**What done looks like.**
- The operator reads the **Top items** and picks. A picked item becomes its own numbered idea in the right phase (or joins 004, 007, 008, 012, 013 or 014) and then goes through the usual spec and plan.
- Each **restored doc** is read from `../reference/harness/docs/` when its item is planned, so the plan starts from the incident and measurement, not from memory.
- Nothing is ported as code. The Harness code stays in git (`f93f54b^`) as a read-only reference. Agents write the code, and tests are E2E first.

**How to read the tables.**
- **Code and unrestored docs** are in git: `git show f93f54b^:<path>`; list with `git ls-tree -r --name-only f93f54b^ -- <path>`. `f93f54b^:` is written once per row, and `{a,b}` means several files in the same folder.
- **Restored docs** are links into `../reference/harness/docs/<group>/` (45 restored, 12 subfolders; see that folder's README). Private strings were redacted; technical content is unchanged.
- **Size:** S = a task or less; M = a few tasks; L = a milestone. **Verdict:** `restored doc` (read it), `port idea`, `skip`. **Target:** an existing item number, or `new:` for an idea not written yet.

#### 1. Accounts, credentials and quota

| Harness path(s) | What it was | Worth reusing in Switchboard | Target | Size | Verdict |
| --- | --- | --- | --- | --- | --- |
| [586 usage census](../reference/harness/docs/accounts-and-usage/infra-586-usage-census.md); `f93f54b^:src/hermes_orchestrator/{usage_census,account_credentials}.py`, `config/jobs.example.yaml` | A 15-minute job that reads every Claude account's usage meters with one HTTP GET to the OAuth usage endpoint (an access-only copy of the stored login), never by running `claude`. A typed status per account. Capacity rows from the 5-hour and weekly meters | Switchboard's README says Claude reports no usage, so `usage_skip_percent` works for Codex only. This gives Claude the same percent-used signal and the proactive window view 007 asks for. Rules worth copying: read accounts one at a time, never refresh a token another process may hold (compare grant digests), never print or keep a token | 007 | M | restored doc, port idea |
| [587 grant](../reference/harness/docs/accounts-and-usage/infra-587-grant.md); `f93f54b^:src/hermes_orchestrator/{account_credentials,account_grant}.py` | One long-lived `claude setup-token` token per account, stored once in the Keychain and handed to a seat as `CLAUDE_CODE_OAUTH_TOKEN` at launch. The grant never touches login directories or running processes | On a server the login directory's refresh token is what expires and races. One non-rotating token per account removes the race and the "login expired overnight" failure. Needs a check against M4S ("workers hold no credential"): the token sits in the worker's environment, like the login does today | 007 | M | restored doc, port idea |
| [388 credential renewal](../reference/harness/docs/accounts-and-usage/infra-388-credential-renewal.md), [388 login expiry](../reference/harness/docs/accounts-and-usage/infra-388-watchdog-login-expiry.md); `f93f54b^:src/hermes_orchestrator/{credential_renewal,native_supervisor}.py`, `config/credential_renewal.example.yaml` | A single owner that renews near-expiry logins. Verified facts: only one small real `claude -p` turn rotates an expired access token; `claude auth status` never refreshes; two refreshers on one grant revoke each other; login expiry is a credential fact, never a usage limit | Switchboard learns about a logout only when a probe or a run fails. The facts here are what a "login expires in N hours" warning (Telegram, `account list`) and a safe renewal need. The one-owner rule also protects session moves | 007 / 004 | M | restored doc, port idea |
| [434 diagnosis](../reference/harness/docs/accounts-and-usage/infra-434-diagnosis.md), [433 diagnosis](../reference/harness/docs/accounts-and-usage/infra-433-diagnosis.md), [406 interim stored logins](../reference/harness/docs/accounts-and-usage/infra-406-interim-stored-logins.md); `f93f54b^:src/hermes_orchestrator/{stored_login_drift,identity_notice,seat_login_adoption,keychain}.py` | Credentials as a first-class system: canonical stores that only one process may write, seat stores, an identity fingerprint checked on every use, a notice when a stored login changed account with no deliberate login, and why `verify-account` once refused a freshly logged-in account | Switchboard already has `duplicate login` and `login changed`. The diagnosis is a checklist of what else went wrong (secrets on argv, a read that refreshes, a mirror that outlived its login) to run against `account_health.py` once | 007 | S | restored doc |
| [provider caps](../reference/harness/docs/accounts-and-usage/provider-caps.md); `f93f54b^:src/hermes_orchestrator/{seat_capacity,claude}.py` (`classify_limit_text`) | Three Claude limit families decided by one classifier of the exact provider wording: a model-specific weekly cap, the 5-hour session cap, and `monthly_spend`, a hard cap with **no** reset time that only an operator or a newer provider reading clears | Switchboard's cooldowns are `weekly`, `session` and `other` (8 days at most). A monthly-spend cap would land in `other` and be assumed to clear within 8 days though it needs the operator, and a model-specific cap would block the whole account. Add the two families and the "reset clock in the message is not the clearance horizon" rule | 007 | S | restored doc, port idea |
| `f93f54b^:config/providers.example.yaml`, `src/hermes_orchestrator/provider_routes.py`; archive INFRA-192 plan | An opt-in Bedrock route; the default route scrubs every other provider's variables | Not wanted now. If a Bedrock or Vertex account kind is ever added, the scrub-by-default rule is the part to keep | 007 | S | skip |
| `f93f54b^:config/{accounts,profiles,seats}.example.yaml`, `src/hermes_orchestrator/{profiles,codex_accounts}.py` | Harness account, profile and seat files | Switchboard has `accounts.yaml` with provider and config dir, and cooldowns, selection and retry-on-another-account | none | none | skip |

#### 2. Cost and tokens

| Harness path(s) | What it was | Worth reusing in Switchboard | Target | Size | Verdict |
| --- | --- | --- | --- | --- | --- |
| [436 context diagnosis](../reference/harness/docs/token-cost/infra-436-diagnosis.md), [438 model tiers](../reference/harness/docs/token-cost/infra-438-candidate-notes.md), [555 per-task census](../reference/harness/docs/token-cost/infra-555-candidate-notes.md); `f93f54b^:src/hermes_orchestrator/{token_census,token_cost}.py`, `operator-tools/token-census.py` | A transcript analyser. Exact per-block cost (size times the API calls in its subtree), de-duplication by `(message id, request id)` because Claude writes one line per content block with the same usage, cache-write causes (TTL rewrite, prefix invalidation, compaction), cost weights (output 5x, cache read 0.1x) | Switchboard records cost per run from SDK totals (M4R) but cannot say *why* a run was expensive. This is the method for the "why was it slow or costly" half of 001, and for 003's evidence | 001 / 003 | M | restored doc, port idea |
| [557 child mix](../reference/harness/docs/token-cost/infra-557-child-mix-baseline.md); `f93f54b^:src/hermes_orchestrator/{child_mix,child_replay}.py`, `operator-tools/child-{mix,replay}.py` | Classify subagent tasks, measure the baseline, replay 15-20 real briefs per class on a cheaper model, then roll out per class | The only measured route to cheaper subagent models. Fits the persona and model choices Switchboard already has. The replay harness is also the shape of 008 | 008 | L | restored doc, port idea |
| `f93f54b^:docs/infra-{435,553,554}-candidate-notes.md` | Context ceiling through `CLAUDE_CODE_AUTO_COMPACT_WINDOW` (200k default), and a guidance line "never keep a child open across a wait longer than 5 minutes" | Switchboard sets no context ceiling. A persona-level ceiling and the long-wait line are small and cheap | 001 / personas | S | port idea (git only) |
| `f93f54b^:src/hermes_orchestrator/operator_memory.py` | The operator's standing memory: one capped markdown file per role, four fixed sections, versioned in the config repo (atomic write plus a one-path commit), composed into every prompt | Persona text today lives in the database. A capped, committed, per-role memory file is the substrate 009's improvement lane edits | 009 / 003 | S | port idea |

#### 3. Jobs, notifications, recovery and operations

| Harness path(s) | What it was | Worth reusing in Switchboard | Target | Size | Verdict |
| --- | --- | --- | --- | --- | --- |
| [559 daemon is the one background system](../reference/harness/docs/operations-and-recovery/infra-559-candidate-notes.md); `f93f54b^:src/hermes_orchestrator/{background_jobs,jobs_migration}.py`, `config/jobs.example.yaml` | A daemon-owned job table: `interval_seconds` (60 or more) or `daily_at`, one process group per job, timeout kills the whole group, per-job `output.log`, no second scheduler (the existing daemon tick drives it) | 004's maintenance jobs, a usage census, backups and an integrity check all need a scheduler. This is a small one with the failure modes already thought through. Without it each job is a cron or a systemd timer to babysit | 004 | M | restored doc, port idea |
| `f93f54b^:config/notifications.example.yaml`, `src/hermes_orchestrator/operator_notify.py` | Off-screen notifications by kind (decision needed, merged green, integration red, seat stalled, worker shortfall, daemon down, dashboard down, host pressure), each with its own minimum gap, each linking to the dashboard. The notifier also runs **outside** the daemon on a timer, so a dead daemon is still reported | Switchboard's Telegram notices cannot say "the daemon is down", because the daemon sends them. A tiny external check plus per-kind rate limits fix both that and notice spam | 004 / new: dead-man's switch | S | port idea |
| [330 wind-down](../reference/harness/docs/operations-and-recovery/infra-330-system-winddown.md); `f93f54b^:src/hermes_orchestrator/{system_winddown,daemon_restart}.py` | A durable `on / winding_down / off / blocked / resuming` state. Admission closes, work reaches checkpoints, "off" is claimed only when the remaining-work inventory is empty, and one predicate gates every automatic start | Switchboard has no drain mode. Server maintenance, a kernel update or a reboot today means killing runs and relying on reconcile. A drain-and-resume command is the safe version | new: drain and resume (builds on 006) | M | restored doc, port idea |
| [reboot-surviving recovery](../reference/harness/docs/operations-and-recovery/reboot-surviving-seat-recovery.md), [297 post-reboot](../reference/harness/docs/operations-and-recovery/infra-297-post-reboot-recovery.md); `f93f54b^:src/hermes_orchestrator/host_boot.py`, `tests/test_channel_restore.py` | Reboot incidents. PIDs recorded before a reboot are untrustworthy (compare the host boot time with the record's time); identity must be a content digest, not stat fields that change on remount or restore; recover the surviving process before replacing it; status picks the active binding, not the highest generation | Switchboard reconciles at startup (README, M4) but has no reboot runbook, and no E2E that simulates a reboot. These are the exact cases to write that E2E and runbook from | new: reboot runbook and E2E (builds on 006) | M | restored doc, port idea |
| [616 daemon startup](../reference/harness/docs/operations-and-recovery/infra-616-daemon-startup.md); `f93f54b^:src/hermes_orchestrator/{integrity_check,reconcile}.py` | Startup took 50-120 s on a 253 MB database. Fix: a cheap `quick_check` at startup, the full `integrity_check` as a periodic background job on a read-only connection, and per-stage timing events | Switchboard's startup already probes in the background, but it has no database integrity job and no per-stage startup timing. The measurement method (copy the DB with `.backup`, time each stage) is reusable | 004 | S | restored doc, port idea |
| [runtime re-attempt](../reference/harness/docs/operations-and-recovery/runtime-reattempt.md); `f93f54b^:src/hermes_orchestrator/{activation,daemon_restart}.py` | Self-host activation: after a merge to its own main the daemon makes a detached checkout, starts the applier, probes the new daemon, and rolls back to the prior runtime if it never proves healthy. Terminal intents are named (`rolled_back`, `refused`, `ambiguous`) and nothing retries on its own | Switchboard updates by hand (deploy README, "Updating"). 003 and 009 let agents change Switchboard, so a probed, rolled-back self-update is the missing last step | 003 / 009 | L | restored doc, port idea |
| [atomic transitions](../reference/harness/docs/operations-and-recovery/atomic-transitions.md); `f93f54b^:src/hermes_orchestrator/{events,lead_outbox}.py` | The standard for a write: a stable identity plus the expected revision, checked at write time. Two shapes: the event journal as the aggregate, and a row-state outbox | The Linear outbox and the reservation rows already follow it. The doc is a short review checklist for the next outbox (notifications, jobs) | 004 | S | restored doc |
| `f93f54b^:src/hermes_orchestrator/transcript_lines.py` | Bounded-memory readers for Claude JSONL transcripts. Reading a 30-120 MB transcript whole cost 4-5 GB per hook call and exhausted a 24 GB host | Needed the day Switchboard scans transcripts (session move already copies them; the 001 and 003 analysers will read them) | 001 | S | port idea |
| `f93f54b^:src/hermes_orchestrator/deploy/{launchd,lifecycle,tailscale}.py`, `docs/operations/remote-access.md`, archive INFRA-235 live acceptance | Fail-closed launchd install and uninstall with a write-ahead journal, compensation, zero-residue proof, a generated runbook from the same inventory as the installer, "Funnel must never be enabled" | Switchboard's deploy is systemd and `doctor`, and is tested (`test_deploy.py`). Only the "runbook generated from the installer's inventory" idea is new, and it is small | none | S | skip |

#### 4. Worktrees

| Harness path(s) | What it was | Worth reusing in Switchboard | Target | Size | Verdict |
| --- | --- | --- | --- | --- | --- |
| [432 live-process rule](../reference/harness/docs/worktrees/infra-432-candidate-notes.md), [471 reclaim diagnosis](../reference/harness/docs/worktrees/infra-471-diagnosis.md), [428 slice D](../reference/harness/docs/worktrees/infra-428-slice-d-notes.md); `f93f54b^:src/hermes_orchestrator/{worktrees,worktree_recovery,stray_report,scratch_worktrees}.py`; git-only: `docs/infra-{386,558}-candidate-notes.md` | Worktree reclaim rules from incidents. A cleanup removed a checkout six test processes were running from. So: refuse removal while any running process's executable or cwd is inside it (a lease table is not enough); archive unretained commits before removal; defer with a typed reason and backoff, never remove on doubt; name the holder when git refuses; a daily report-only inventory of strays | Switchboard keeps every worktree today ("Take over keeps the worktree"). The day it reclaims them (004 "dead code and stray" jobs), these are the rules that cost Harness a production incident | 004 | M | restored doc, port idea |

#### 5. Merge, CI, review and pull-request text

| Harness path(s) | What it was | Worth reusing in Switchboard | Target | Size | Verdict |
| --- | --- | --- | --- | --- | --- |
| `f93f54b^:src/hermes_orchestrator/{codex_ponytail_guard,checkout_guard,resume_gate}.py`, `docs/infra-{461,463,473}-candidate-notes.md` | A review gate on shell commands: a wrapper that runs a shell is gated, never bypassed, and never refused outright | Switchboard's `hook_guard.py` (M4R) is the same idea. Compare the two once in the next security pass | 014 | S | port idea (git only) |

#### 6. Testing and docs drift

| Harness path(s) | What it was | Worth reusing in Switchboard | Target | Size | Verdict |
| --- | --- | --- | --- | --- | --- |
| [548 generated reference docs](../reference/harness/docs/testing-and-docs/infra-548-candidate-notes.md), [441 pinned schema](../reference/harness/docs/testing-and-docs/infra-441-candidate-notes.md); `f93f54b^:src/hermes_orchestrator/reference_docs.py`, `tests/test_reference_docs.py` | CLI, state and event reference generated from the real parser, migrations and a source scan, with a `--check` that fails CI when stale. And a lesson: main went red because a test pinned `CURRENT_SCHEMA` as a literal | The mechanical half of 004's docs-drift job. The Switchboard `test_docs_*` tests cover prose, not generated tables | 004 | S | restored doc, port idea |
| `f93f54b^:tests/e2e/{harness,fakes,seat_boundary}.py`, `tests/e2e/test_*.py` | The Harness E2E harness: recording fakes at the true external boundaries, one artifact per scenario | Switchboard's `tests/e2e/m*_harness.py` already is this | none | none | skip |
| `f93f54b^:tests/e2e/{test_rehearsal_resume_parity,test_wind_down_resume}.py` | Scenario: a resumed run reaches the same verdict as an uninterrupted one. Wind-down, resume, fresh state | A "resume parity" assertion would strengthen the M4R and M5 restart E2Es | 006 follow-on | S | port idea |
| `f93f54b^:tests/test_http_client_timeouts.py` | Builds each transport's own client and asserts an explicit, non-default timeout | Switchboard sets timeouts already. The test makes it stay true (one test per client) | 014 | S | port idea |
| `f93f54b^:tests/test_legacy_upgrade.py`, `tests/fixtures/{historical_*,*_probe}.sql`, `tests/test_live_database.py` | Forward-only upgrade of a database from older releases, built from historical migration fixtures, plus probes for bare-add-column, rollback and lock timeouts | Switchboard has one test per migration. A fixture database per shipped release, upgraded end to end, is the safer test before a release | 004 | S | port idea |
| `f93f54b^:tests/deploy/test_journal_durability.py`, `tests/fixtures/{claude_stream,codex_rpc}.jsonl`, `tests/fixtures/watchdog/` | A write-ahead claim survives a crash; recorded real-stream fixtures | Switchboard has `tests/fakes` and golden files | none | none | skip |
| `f93f54b^:tests/remote/dashboard_fixtures.py`, `tests/remote/test_dashboard_scale_browser.py` | Code-generated sample dashboards, including a 401-task "scale" fixture, driven in headless Chromium at 1280x900 and 390x844, with reduced motion | Switchboard has Playwright per milestone. A scale fixture for the graph and task lists is the missing case | M5 dashboard | S | port idea |

#### 7. CLI and operator surface

| Harness path(s) | What it was | Worth reusing in Switchboard | Target | Size | Verdict |
| --- | --- | --- | --- | --- | --- |
| [CLI redesign](../reference/harness/docs/cli-and-operator-surface/cli-redesign.md); `f93f54b^:src/hermes_orchestrator/command_aliases.py` | An agent-built CLI grew to 147 top-level commands (180 leaves). The redesign: 16 nouns and 35 noun-verb commands, hook entry points hidden, a one-release alias layer | A cost to avoid. Switchboard's CLI is still small. Before 012 adds `sb-tool`, fix the naming rule (noun-verb) and where hook entry points live | 012 | S | restored doc |
| [543 explain and board](../reference/harness/docs/cli-and-operator-surface/infra-543-candidate-notes.md); `f93f54b^:src/hermes_orchestrator/explain.py` | Agents read the database with raw `sqlite3` 4,709 times in 7 days. Fix: two read-only commands (`explain issue`, `board`) opened with `mode=ro`, each ending in the derived next action; a test proves they never write | `switchboard explain TASK`: why a task is where it is and what unblocks it, one read-only call for the operator, the orchestrator and agents. Part of the 001 "why" report | 001 | M | restored doc, port idea |
| [544 refusal registry and `stuck`](../reference/harness/docs/cli-and-operator-surface/infra-544-candidate-notes.md); `f93f54b^:src/hermes_orchestrator/refusals.py` | One registry of refusal codes, each with a meaning and a runnable clearing command (or a "pending" reason). `stuck` lists every blocked item with its clear | Doctor and `account list` already print one `fix:` line. This extends the rule to every task block and question, so "blocked" always comes with the command that clears it | 001 / 006 follow-on | M | restored doc, port idea |
| [545 command cards](../reference/harness/docs/cli-and-operator-surface/infra-545-candidate-notes.md), [547 `--help` measurement](../reference/harness/docs/cli-and-operator-surface/infra-547-help-lookup-measure.md); `f93f54b^:src/hermes_orchestrator/capabilities.py` | Per-role command cards of 40 lines or fewer, generated from the real argparse parser. And a measurement: 223 `--help` lookups in 7 days, but 12 typed MCP tools would cover only 15% of them, so they were not built | Data for 012's CLI-versus-MCP question, and a way to keep per-persona tool cards from drifting from the real CLI | 012 | S | restored doc, port idea |
| [563 decision dedupe](../reference/harness/docs/cli-and-operator-surface/infra-563-candidate-notes.md); `f93f54b^:src/hermes_orchestrator/{decision_inbox,operator_decisions}.py` | 2,307 pending decisions for one stuck seat: the dedupe key named each delivery, not the condition. Fix: one open decision per condition, auto-resolved with a receipt when the condition clears | Check Switchboard's question keys for the same trap (a failure question per retry). Cheap to test with one E2E | 006 follow-on | S | restored doc, port idea |
| [183 remote-control decomposition](../reference/harness/docs/remote-and-approvals/infra-183-remote-control-decomposition.md); `f93f54b^:src/hermes_orchestrator/remote/{commands,policy,auth}.py`, archive INFRA-179 plan | A phone console's trust model: a closed intent enum, deny by construction, two-step confirm with an exact phrase, 120 s expiry, claim before execute, idempotency keys, audit in the same transaction; an acceptance suite for forbidden intents, expiry, CSRF, rate limits and replay | Shape of 014's "approvals bound to a hash, with expiry", and of its injection replay suite, for Telegram actions that change state | 014 | M | restored doc, port idea |
| `f93f54b^:docs/operations/photon.md`, `src/hermes_orchestrator/remote/photon*.py`, `tests/remote/test_photon*.py` | An iMessage command gateway (closed ASCII grammar, sender identity from transport metadata only) | Harness-only transport; Switchboard uses Telegram with a chat allow-list. The grammar and metadata rules are covered by 183 | none | none | skip |

#### 8. Design lessons

| Harness path(s) | What it was | Worth reusing in Switchboard | Target | Size | Verdict |
| --- | --- | --- | --- | --- | --- |
| [400 durable identifiers](../reference/harness/docs/design-lessons/infra-400-diagnosis.md) | Model and tool names had leaked into durable values compared by code (CAS predicates, dedup keys). The plan separates durable identifiers from display text and migrates in two rollout states with dual reads | A schema rule for Switchboard before `runtime` or model names harden into keys, and a safe way to rename them later | 004 | S | restored doc |
| [327 current intent](../reference/harness/docs/design-lessons/infra-327-current-intent.md); `f93f54b^:src/hermes_orchestrator/intent_revision.py` | A human correction must become the controlling revision before any automatic continuation runs, and each continuation records which intent it continues. Otherwise an old goal resumes after a correction or restart | Check against M4R's restart and "Continue", and 013's continuation after a plan edit | 006 follow-on | S | restored doc |
| [architecture](../reference/harness/docs/design-lessons/architecture.md) | Harness components, the daemon tick and the table owners | Only as orientation for reading the other restored docs | none | none | restored doc |

#### 9. Evals

| Harness path(s) | What it was | Worth reusing in Switchboard | Target | Size | Verdict |
| --- | --- | --- | --- | --- | --- |
| [305 baseline](../reference/harness/docs/evals-and-baselines/infra-305-baseline.md); `f93f54b^:src/hermes_orchestrator/{baseline,baseline_scorecard}.py`, `config/baseline.example.yaml` | A controlled comparison design: tasks with fixed start commits, matched arms (native agent versus Harness) under the same model, tools, acceptance and budget, development versus held-out split with a digest that proves the held-out set did not move, config fingerprints so trials only match when identical, and an honest "insufficient evidence" under 20 deliveries | The design 008 needs, already argued through. Take the matched-arms, held-out digest and fingerprint rules; skip the Harness fixtures | 008 | L | restored doc, port idea |
| `f93f54b^:docs/archive/plans/2026-09-06-pr2-throughput-experiments.md`, `docs/infra-605-pr2-manifest.md`, `src/hermes_orchestrator/{rehearsal,rehearsal_cli,milestone_store}.py`, `config/rehearsals/*.yaml` | Experiment rules (one variable per trial, a 90-minute trial) and a resumable verification pipeline keyed by content-addressed phase inputs | The experiment rules help 008. The rehearsal pipeline is specific to one customer database | 008 | S | skip |

#### 10. Dashboard and graph

| Harness path(s) | What it was | Worth reusing in Switchboard | Target | Size | Verdict |
| --- | --- | --- | --- | --- | --- |
| [work graph visual](../reference/harness/docs/dashboard-and-graph/work-graph-visual.md); `f93f54b^:src/hermes_orchestrator/work_graph_render.py` | A pure, deterministic Mermaid export of the work graph (same graph gives byte-identical text; id map from node to Mermaid-safe id), with an optional renderer to text or SVG | A Mermaid export of a delivery or plan graph is a cheap way to put a plan into a PR comment, a Telegram message or the work report | 013 / 001 | S | restored doc, port idea |
| [560 visual comparison](../reference/harness/docs/dashboard-and-graph/infra-560-visual-comparison.md) | A checklist comparing the built dashboard to a mockup: layered graph, inspector, list lens, themes, 390 px with no horizontal scroll, no demo data, `Unavailable (reason)` when a read fails | A UI acceptance checklist for the M5 dashboard | M5 dashboard | S | restored doc |

#### 11. Tools, MCP and secrets

| Harness path(s) | What it was | Worth reusing in Switchboard | Target | Size | Verdict |
| --- | --- | --- | --- | --- | --- |
| [511 standard MCP](../reference/harness/docs/tools-and-secrets/infra-511-candidate-notes.md), [556 MCP only where needed](../reference/harness/docs/tools-and-secrets/infra-556-candidate-notes.md); `f93f54b^:config/mcp.example.yaml`, `src/hermes_orchestrator/{standard_mcp,keychain}.py` | MCP servers declared once with a pinned package version; credentials only by Keychain reference (`keychain_env`), read when the server starts, never on disk, argv or in a log. And a lesson: the first attempt to scope Notion to one role was a no-op, because the live evidence showed the access came from a different config layer | Secrets by reference is the rule 012's gateway needs. The 556 lesson: check live evidence of where a tool is actually granted before writing the filter | 012 / 014 | S | restored doc, port idea |
| `f93f54b^:operator-tools/{child-mix,child-replay,token-census}.py`, `tools/{harness_rename_inventory,launch_contract_tokens}.py` | Thin CLI wrappers over modules above, a rename inventory, and a launch-prompt token estimator (characters divided by 4) | Wrappers are covered by their modules. The prompt-size estimator is a ten-line check for persona prompts | 015 | S | skip |

#### Top items (the ones worth picking first)

1. **Claude usage without running `claude` (usage census).** Switchboard gains real 5-hour and weekly percent-used for Claude accounts, so selection and 007's capacity view work for both providers, and Telegram can warn before a cap instead of after. Safety rules for reading tokens come with it. Doc: 586. Target 007, M.
2. **A daemon-owned job table.** Switchboard gains one small scheduler (interval or daily, own process group, timeout, per-job log) for 004's maintenance jobs, the usage census, backups and a database integrity check, with no cron or timers to babysit. Doc: 559. Target 004, M.
3. **A dead-man's switch and per-kind notification limits.** Switchboard gains a message when the daemon itself is dead (an external timer sends it), and no more notice spam, because each kind has a minimum gap. Code: `operator_notify.py`. Target 004, S.
4. **Host permits and host-pressure admission.** Switchboard gains parallel plan waves without seven full suites at once (013's biggest slowdown), and workers that are held, never killed, when memory is low, with hysteresis so it does not flap. Docs: 477. Target 013 and 007, M.
5. **Long-lived setup tokens and a login-expiry warning.** Switchboard gains one non-rotating token per server account instead of login directories that expire and race, plus a "logs in N hours" warning. Docs: 587, 388. Target 007, M.
6. **Drain-and-resume and a reboot runbook with an E2E.** Switchboard gains a safe way to do server maintenance (admissions close, runs checkpoint, off only when the inventory is empty) and a tested recovery after a reboot, using the boot-time and content-digest lessons. Docs: 330, 297, reboot recovery. Target: new, builds on 006, M.
7. **Self-update with a health probe and rollback.** Switchboard gains the missing last step of 003 and 009: an agent-written change deploys itself and rolls back by itself if the new daemon is not healthy. Doc: runtime re-attempt. Target 003 and 009, L.
8. **Impact-driven test selection with SHA-bound evidence reuse.** Switchboard gains a defined meaning of "light checks" for 013 and no duplicated full suites on one commit. Doc: 315. Target 013, M.
9. **A controlled eval design.** Switchboard gains 008's method already argued through: matched arms, a held-out split with a digest, config fingerprints, "insufficient evidence" rules, and a replay harness for cheaper subagent models. Docs: 305, 557. Target 008, L.
10. **`explain`, `stuck` and question dedupe.** Switchboard gains one read-only "why is this task here and what unblocks it" command, a clearing command for every blocked state (the doctor `fix:` rule extended), and one open question per condition. Docs: 543, 544, 563. Target 001 and a 006 follow-on, M.

Also worth a look soon, because each is small: the `monthly_spend` and model-specific limit families (provider caps), worktree reclaim rules before any reclaim exists (432, 471), the merge unknown-outcome model before 002 (merge-unknown-outcome), and the generated-reference-docs check (548).

#### Skipped (large groups dropped as Harness-only)

- **Seats, cmux and the lead lifecycle** (`cells`, `cmux*`, `lead_*`, `seat_*`, `project_teams`, `orchestrator_workspace`, handoffs, rotation, `channel_*`; dozens of modules, `config/{cmux,seats}.example.yaml`). Switchboard runs workers through SDK and app-server sessions, with no terminal panes to keep alive.
- **The Merger and review machinery** (`merge*`, `reviews`, `merger_*`, `codex_merger`, `codex_queue`, `aggregate_*`, `ci_window`, `circleci`, `review_holds`; the biggest files in the package). A Merger owning pull requests is the opposite of Switchboard's "you merge".
- **The TypeScript control channel** (`channels/hermes-control/`, 21 files; its `PROTOCOL.md` is already kept for reference). An MCP hub between a lead seat and the daemon; Switchboard has no equivalent seat.
- **Role topology, role packages, channel trust, config adoption, Photon and the remote console** (`role_*`, `channel_trust`, `config_adoption`, `remote/*`; docs `roles-topology`, `channel-trust`, `config-adoption`, `photon`). Specific to Harness's seat model, config repo and iMessage transport. The one reusable part, the confirmed-command trust model, is in 183.
- **140 SQL migrations** (`src/hermes_orchestrator/migrations/`). The Harness schema history. Only the upgrade-test technique is kept (section 6).
- **About 280 unrestored docs.** Roughly 130 `infra-*-candidate-notes.md` and diagnosis files for Merger, seat, cmux, channel and graph work; all 60 files under `docs/archive/` (delegation plans, live acceptance evidence, the foundation-phase plans, the 2026-08-26 system design); `docs/reference/{cli,state,events}.md` (generated Harness references); `work-lifecycle`, `seat-lifecycle`, `candidate-queue`, `reviewer-seat`, `duo-check`, `packet-boundaries` and similar runbooks; the two `roadmap/*.work-graph.json`. Still in git at `f93f54b^`.
- **Test files for the above** (nearly all of the 389 test files). Only the techniques in section 6 are worth keeping.
- **Root files** (`README.md`, `HOW-IT-WORKS.md`, `AGENTS.md`, `NOTICE`, `pyproject.toml`, `uv.lock`, `.hermes/`). Replaced by Switchboard's own.

**Open questions.**
- Which items go into a milestone first? The cheapest value is the job table, the dead-man's switch and the small items above; the biggest is the usage census and host pressure.
- Should the job table be built before 004, as its own small milestone, so 004 and the usage census both land on it?
- For long-lived setup tokens: is a worker holding a long-lived model token acceptable under M4S, or must it stay in the login directory?

**Plans:** [summary draft](../plans/followups/2026-10-07-followup-016-harness-salvage-draft.md) · [Part A delivery plan](../plans/followups/2026-10-07-followup-016-part-a-delivery-plan.md). Reference folder: [reference/harness](../reference/harness/README.md).

## Done (removed from this plan)

- **005 Security hardening (M4S):** shipped, [PR #20](https://github.com/saksijas/harness-app/pull/20). [Design](../specs/2026-10-05-switchboard-m4s-security-design.md), [execution record](../plans/2026-10-05-switchboard-m4s-security-execution.md).
- **006 Stall recovery (M4R):** shipped, [PR #21](https://github.com/saksijas/harness-app/pull/21). [Design](../specs/2026-10-05-switchboard-m4r-stall-recovery-design.md), [execution record](../plans/2026-10-05-switchboard-m4r-stall-recovery-execution.md).
- **011 Symphony-style lifecycle:** folded into 005, 006 and 010 (the radar check is in the [Symphony and Uber report](../research/reports/2026-10-06-symphony-and-uber-gateway.md); open gaps are in 002c).
