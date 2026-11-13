# Switchboard roadmap

The plan for everything after the first release (v1.0.0, which is M1 to M5). This one file is the whole plan: eight phases, each with a short "why", a table of its items, and one section per item. Specs and plans still live in `../specs/` and `../plans/` once an item is picked up. Draft plans that agents wrote per item are in [`../plans/followups/`](../plans/followups/README.md) and are linked from each item.

**Implementation plan:** [phases 0–7, with Phase 1 in detail](../plans/2026-10-13-switchboard-roadmap-plan.md).

## How it works

- **Items are sections inside phases.** A heading like `### 023 — A shared tracker base for Linear and GitHub issues` is the item. Grep for the ID.
- **IDs are never reused.** Old IDs 001 to 018 keep their numbers. Ideas taken from another project carry a `CC` number (CC1 to CC11, from the [control-center review](../research/reports/2026-10-13-control-center-review.md)).
- **New ideas** get the next number (019 and up) and go into the right phase. Write the problem in the operator's words, what "done" looks like, and the open questions.
- **Status** is one of: `idea` (written down only), `ready` (clear enough to plan), `planned (Mx)` (in a milestone's spec and plan), `in progress`. **Size** is S (a task or less), M (a few tasks), L (a milestone).
- **A dropped item stays** in its phase with the status `dropped` and the reason. It is not deleted.
- **When an item ships,** delete its section from the plan in the same PR and add one line to the "Done" list at the bottom. **When a whole phase is done,** delete the phase. Git history holds the rest.

## Phases

| Phase | Theme | Items | Size | Status |
| --- | --- | --- | --- | --- |
| [Next](#next-up-operator-priority-2026-11-03) | Operator priority | CC4 → 068–070 → 058 → 035 → 002a/071 (held since 2026-11-04) | M to L | 056, 055, 052, 054, 057, 038, CC8, 029, 042, 013, 015 shipped by 2026-11-07 |
| [0](#phase-0-prove-v100-live) | Prove v1.0.0 live | L-M4S, L-M4R, L-M5, L-P1, L-P2, L-P2b, L-P2e, L-P3, L-P2c, L-P5a | S (spends quota) | pending the operator |
| [2](#phase-2-the-pr-loop) | The PR loop | 2a, 2b, 2c and 2e shipped | M | done |
| [4](#phase-4-better-reviews-and-builders) | Better reviews and builders | 015, CC4, CC8, 029, 042, 013, 016 salvage, 002a, 068–083, 086 | S to L | 015, CC8, 029, 038, 042, 013, 028, 030, CC4, 032, 035, 037, 068–071, 073–082 and 083 (UI), 086 (operator UX) and 087 (doc pages) shipped; 016 salvage built; 072 in #221; 086 and 087 follow-ups open |
| [5](#phase-5-the-learning-loop) | The learning loop | 004, CC3, CC6, CC7, 009, 003, 043, 044, 045, 046 | L | 5a built; the rest planned |
| [6](#phase-6-security-and-tools) | Security and tools | CC11, 014, 012, 012b, 002b | S to L | 012 shipped; CC11, 014, 012b, 002b idea |
| [7](#phase-7-salvage-and-leftovers) | Salvage and leftovers | 016, 002c, 019, 020, 021, 022, 023, 024, 025, 026, 027, 039, 040 | S each | 016 ready; 002c, 019, 020, 021, 022, 023, 024, 025, 026, 027, 039, 040 idea |

## Old file to new place

| Old file | Now |
| --- | --- |
| 001 work report | shipped (Phase 1); removed, see Done |
| 002 deferred from M4 | split: [002a](#002a--pr-reviewer-bot-reviewer-fix-and-auto-merge) phase 4; [002b](#002b--per-account-os-users-within-one-runtime) phase 6; [002c](#leftovers-from-002-and-011) phase 7 |
| 003 self-improvement | [003](#003--self-improvement), phase 5 |
| 004 self-maintenance | [004](#004--self-review-cleanup-and-maintenance), phase 5 |
| 005 security hardening (M4S) | shipped (M4S, PR #20); removed, see Done |
| 006 stall recovery (M4R) | shipped (M4R, PR #21); removed, see Done |
| 007 quota scheduler | shipped (Phase 1); removed, see Done |
| 008 private evals | shipped (Phase 3); removed, see Done |
| 009 improvement lane | [009](#009--improvement-lane), phase 5 |
| 010 GitHub Issues intake | shipped (Phase 2b PR #63); removed, see Done |
| 011 Symphony lifecycle | folded into M4S, M4R and 010; open gaps kept in [002c](#leftovers-from-002-and-011); removed, see Done |
| 012 tool gateway | first version shipped, see Done; the rest is [012b](#012b--tool-gateway-the-rest), phase 6 |
| 013 parallel plan execution | [013](#013--parallel-plan-execution), phase 4 |
| 014 injection hardening | [014](#014--prompt-injection-hardening-beyond-m4s), phase 6 |
| 015 port Harness prompts | [015](#015--port-the-useful-harness-prompts-and-agent-roles), phase 4 |
| 016 Harness salvage | split: [reviews, builders, test selection](#016-salvage-items-reviews-builders-and-test-selection) phase 4; [the rest](#016--harness-salvage-the-rest) phase 7 |
| 017 PR watcher | shipped (Phase 2a PR); removed, see Done |
| 018 worktree resource isolation | shipped (Phase 1); removed, see Done |

## Order

0. **Next up (operator, 2026-11-03, late):** the queue before phase 4 shipped, including 052 (Switchboard runs under crew, #167) and 054 (protocol loop, #168). The operator said: "don't wait on me, just build". Next: **056 token spend**, then **055 review conversation on GitHub**, then **035** and the rest of phase 4, built here one at a time until the 034 gate passes; after that, by Switchboard itself. The 034 live checks are the operator's and run in parallel.
1. **Phase 0**, in parallel with anything: it is the operator running checklists.
2. **Phases 1, 2 and 3** have shipped (isolation, capacity, cost check and the work report; the PR watcher, GitHub issues intake and the UI overhaul; the evals); Phase 2c, helper agents, ships in the Phase 2c PR. Start at **phase 4**.
3. **Phase 3** is the measuring stick: phases 4 and 5 change prompts and models, and 008 (shipped) judges them.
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

## Next up (operator priority, 2026-11-03)

**Order since 2026-11-04 (updated 2026-11-10).** Building is held by the operator; the queue resumes at CC4.

**Why.** The operator wants to think out loud about one repo with an agent and come away with a spec or a note, outside the orchestrator chat. They also want to open any agent Switchboard started, read what it is doing, and ask it things, all in a terminal-style chat. After these came the phase 4 quality items 028 and 030 (both shipped) and [034](#034--prove-it-live-a-week-of-real-pair-use-the-eval-baseline-attention-metrics), the gate.

| ID | Item | Status | Size | Depends on |
| --- | --- | --- | --- | --- |
| [CC4](#cc4--review-pipeline-in-code) | Review pipeline in code (built fresh from main; `cc4/s1` never existed) | shipped (#209) | M | 015 (shipped) |
| [068](#068--why-is-it-waiting-stuck-classification-one-nudge-per-task-cost-cap) | Why is it waiting: stuck classification, one nudge, per-task cost cap | shipped (#202) | M | none |
| [069](#069--review-loop-guard-decline-late-findings-on-code-the-reviewer-already-saw) | Review loop guard | shipped (#213) | S–M | none |
| [070](#070--process-demands-never-block) | Process demands never block | shipped (#204) | S | none |
| 058 | App databases per worktree (staging dump → template DB; decisions recorded 2026-11-04) | ready | M | infra#1 |
| [035](#035--a-fast-test-suite-parallel-runs-tiers-no-known-flakes) | A fast test suite (saved agent af8bbb25e949bb97c) | shipped (#203) | S–M | none |
| [002a](#002a--pr-reviewer-bot-reviewer-fix-and-auto-merge) / [071](#071--merge-lane-one-merge-press-then-core-carries-it-in) | Auto-merge and reviewer-fix; 071 is its merge half | built (071 merge lane; reviewer-fix off by default) | L | CC4, 035 |

Shipped from the 2026-11-03 queue: 056 (#171), 055 (#173), 052 (#167), 054, then 057 (#175), 038 with CC8, 029, 042, review-outcome learning and 013 (#176 stack), 015 (#182). Their sections below stay until the next roadmap cleanup.

### 056 — Token spend: who burns what, with caps and a budget mode

**Status:** idea. **Added:** 2026-11-03, by the operator: *"i wanna keep track of token consumption. crew members consume a lot"*. **Effort:** M. **Folds in:** 037 (cost visibility for Pair), 045 (per-job cost detail) and 043 (budget mode). Their sections stay as references.

**Problem.** Capacity shows each account's usage windows, a task report shows a finished task's cost, and 054's scorecard shows tokens per merged PR. Nothing shows **who** burns tokens: which agent, role, task, account or day. Nothing warns when one task gets unusually expensive, and nothing slows the fleet when spend runs high. On 2026-11-03 this session's build agents alone used about 5M reported tokens (cache reads not counted).

**Idea.**
1. **Spend view** (Agents → Spend, plus `switchboard spend`). Tokens (input, output, cache read, cache write) and dollars per agent, role, task, account and day or week. It covers runs and every 048 agent session: orchestrator turns, judges, labellers, asks. The data comes from the runtime's own usage reports, never estimates, and each row says where it came from.
2. **Notes and caps.**
   - A quiet note on Home when a task passes 3× the median cost of its kind (037).
   - A daily and a weekly spend cap. Crossing one **drains crew** (052) and tells the operator once; it never kills work in flight.
3. **Budget mode** (043): frugal, normal or wild. Frugal gives helpers, judges and asks the cheaper model and starts no spare-quota jobs. It is one switch on Home and in config.
4. **For the learner:** tokens per merged PR and spend per role go to crew (054), so knob trials can move toward cheaper: the review model, helper caps, the Ask cap.

**Done looks like.** The operator opens Spend and sees today's top five spenders with their task links. A seeded task at 4× the median gets one note, and crossing a seeded daily cap drains crew once.

### 055 — Review conversation on GitHub between the crew members of a task

**Status:** idea. **Added:** 2026-11-03, by the operator: *"i wanna be go back n forth on reviews on gh between crew member on the task"*. **Effort:** M. **Order:** after 056.

**Problem.** The reviewer's verdict reaches Core as JSON and is never posted. The builder fixes it in a new round inside Core. The PR on GitHub shows none of this back-and-forth. The pieces exist but are not joined: the builder may reply in threads and resolve them (`gh_guard`), the PR watcher reads comments, CC9 delta re-review exists (off), and crew's `finding #n` and `delta #n at <sha>` grammar gates `crew merge`.

**Idea.**
1. The reviewer's verdict is posted as a **GitHub review with one inline comment per finding** (`finding #n · severity · path:line`), with the plain-words summary in the body.
2. Core wakes the builder with the open findings. The builder fixes each one and **replies in its thread**: `delta #n at <sha>: what changed`, or why it disagrees.
3. The **same reviewer session** rechecks only the deltas (CC9 on for this). It resolves the threads it accepts and replies where it doesn't.
4. The loop runs until approve or a round cap (default 3, a crew knob). Then the open threads go to the operator.
5. The operator can join any thread; their comment counts as a finding. crew refuses the merge, and the captain queue, while any finding lacks an accepted delta.

**Identity (operator, 2026-11-03): comments now, a GitHub App later.** GitHub blocks Approve and Request changes on the author's own PRs, and every PR is opened by the operator's `gh` login. So the reviewer posts as that login, with inline comments and a final `verdict: approve at <sha>` line, which Core and crew treat as the approval. Later, 036's GitHub App gives the reviewer its own identity, so it can really Approve or Request changes and count for branch protection.

**Done looks like.** On a real PR: two findings posted inline, two delta replies from the builder, one thread resolved and one follow-up, then approve at the new head. All of it is readable on GitHub, and `crew merge` is refused until both are answered.

### 052 — Fleet rules for Switchboard-built work

**Status:** idea. **Added:** 2026-11-03, by the operator, after reading another team's crew protocol (protocol 8: one ranked list, fix findings in the PR, builders self-merge green work with a merge captain for risky changes, a supervisor that sizes the fleet, reason-coded stops, drain and stop-everything controls). **Effort:** M. **Order:** after the 034 gate, before Switchboard builds Phase 4 onward unattended.

**Problem.** From Phase 4 on, Switchboard builds its own roadmap across three accounts. Today's single-session run showed what goes wrong without fleet rules:
- migration numbers collided (30, 31, 32);
- stacked PRs needed restacking after squash merges;
- stacks three deep waited on the operator's merges;
- follow-ups pile up as "leftovers" items (019–027) instead of being fixed in the PR.

Switchboard can pause one delivery (`pause_delivery`), but it has no global drain and no stop-everything control.

**Decision (operator, 2026-11-03): Switchboard uses crew.** The engine is the standalone private repo `saksijas/crew` ([spec PR crew#1](https://github.com/saksijas/crew/pull/1)): a `crew` CLI, Claude Code PreToolUse hooks, SQLite, `gh`, a `crew tick` supervisor, knob trials and rule proposals. 052 no longer builds these rules inside Switchboard. Switchboard **runs under crew** instead:
- its builder, reviewer and helper sessions join crew;
- Core asks crew before it claims, publishes or merges;
- 050's stop records carry crew's reason codes;
- `drain` and `stop-all` from crew are honoured by RunManager and the compose engine.

What stays in Switchboard is only the adapter. The rules below are what crew enforces.

**Idea.** Take the protocol's rules, not its format: each rule is a Core check, not a paragraph agents are trusted to follow.
1. **Drain and stop-everything.** `drain` finishes running turns and starts nothing new. `stop all` interrupts every run at once. Both are on the dashboard, Telegram and orchestrator tools, and only on the operator's own message. Every start, claim and merge checks them first.
2. **WIP cap per lane.** A builder with two of its own PRs waiting for a verdict or a merge starts nothing new. It reviews or restacks instead.
3. **Merge rules.** A green, approved, low-risk PR auto-merges, with the approval at its head and every finding rechecked. A **captain list** always goes to the operator or the main session: a migration, a security path (`security/`, the guards, tool pins), a stack, a change to `orchestrator/tools.py` or `core/runs.py`, and a production delete. Migrations land in number order as one chain. *Self-merge needs a trustworthy gate: 035's fast suite, or CI back on.*
4. **Fix findings in the PR.** A review finding is fixed in the same PR as a delta at a SHA and rechecked. A new item is filed only when the fix needs the operator's ruling, a migration or a contract change. A parent has at most 4 open children.
5. **Reason-coded stops.** Every stop carries a code: `limit`, `duplicate`, `stale`, `done`, `error`, `rotate:context` (030), `manual` or `off`. Each code has its own restart rule. This builds on 050's record of who stopped a run and why.
6. **Stale and orphaned work.** A claimed item with no PR for a working day goes back to the queue. An approved PR whose author run has been silent for 4 hours is adopted by another builder.
7. **One ranked list.** Items are ranked by whether they fix a failing check (tier 1), protect a passing check or CI health (tier 2), or are feature work (tier 3). A check that passed yesterday and fails today goes to the top the same day.

**Done looks like.** An E2E world with three builders on two accounts:
- the WIP cap holds;
- a migration PR waits for the captain;
- a green low-risk PR auto-merges;
- `drain` stops new starts within one tick, and `stop all` interrupts every run;
- a stale claim returns to the queue;
- every stop in the transcript carries a reason code.

**Open questions.**
- Auto-merge before 035, behind a local "touched plus named suites" gate, or only after it?
- Is the main session (an interactive Claude Code session) an allowed captain, or the operator only?

### 054 — Protocol loop: Switchboard measures, tunes and versions its own rules

**Status:** idea. **Added:** 2026-11-03, by the operator. **Effort:** M. **Order:** after 052, before Switchboard builds Phase 4. **Engine:** crew (052).

**Problem.** Phase 5a makes Switchboard *more efficient*: the Miner, the UX reviewer, Scout and the bucket list. Nothing checks whether it gets *closer to done*, and no setting is ever revisited once chosen. On 2026-11-03 the builds chose dozens of defaults that nobody will look at again:
- 048: the Ask cap of 40 a day and the Sonnet ask model;
- 050: the retry limit of 3;
- 030: the 60% hand-off point;
- the stall minutes;
- `max_concurrent_runs: 2`;
- the review model and the helper caps.

The ledger's lessons (the touched tier selecting 340 files, migration collisions, estimates written after the build started) stay prose that nobody acts on.

**Idea** (the Switchboard side; crew provides the engine):
1. **Scorecard.** Every day, from Core data only:
   - **the gate as k/n:** 034's live checks plus "tests and Look specs green on main";
   - fix rounds per delivery;
   - review findings by class;
   - restacks and conflicts;
   - stops by reason code;
   - interrupts per day (034);
   - tokens per merged PR;
   - time to merge.

   The scorecard is shown on Home and reported to crew as metrics.
2. **Knob registry.** Every tunable default is registered with crew with its bounds, for example `agents.ask_per_day: 40 [10..100]` and `tasks.retry_limit: 3 [1..5]`. Crew runs one 24-hour trial at a time and reverts on its own when the objective gets worse (k/n first, then tokens per merged PR).
3. **Versioned operating rules ("protocol N").** Persona prompts, review checklists and Core defaults form one versioned pack. Crew's learner turns incidents and ledger lessons into **rule PRs with evidence**. A prompt or instruction change is judged by 008's evals before it becomes the default (the Phase 5b rule), and the operator approves every one. CC3, 009, 003 and CC7 plug into this loop instead of each having their own.

**Done looks like.**
- The scorecard shows k/n every day.
- At least three of today's defaults are under crew trials, and one trial has been kept or reverted with its numbers.
- One rule PR came from a ledger lesson and was judged by evals before you merged it.

**Open questions.**
- Which defaults are knobs and which stay fixed? (Default: anything an agent picked as "D" or "P" in a plan is a knob candidate. Security and Rule-of-Two settings are never knobs.)
- Does the scorecard live in Switchboard's UI, in crew's status, or both? (Default: both, with Switchboard as the source.)

## Phase 0: prove v1.0.0 live

**Why this phase.** v1.0.0 is green in every end-to-end world, but none of its live checklists has run on a real server with real accounts. Nothing later should be built on top of behaviour nobody has seen live. This phase is the operator's, not an agent's: run the checklists, record the result in each execution record, and file what breaks as new numbered ideas.

**Status:** pending the operator (all five checklists). Size: S each, but they spend live quota.

| ID | Item | Status | Size | Depends on |
| --- | --- | --- | --- | --- |
| L-M4S | M4S live checklist, L1 to L28 (plus L-A1 and L-D1 to L-D3) | pending the operator | S | a server with the egress setup |
| L-M4R | M4R live checklist, L1 to L13 | pending the operator | S | a server with real accounts |
| L-M5 | M5 live checklist, L1 to L5 | pending the operator | S | a server, LangGraph opt-in on |
| L-P1 | Phase 1 live checks (from the Phase 1 build) | pending the operator | S | a server with real accounts |
| L-P2 | Phase 2a live checks (the PR watcher) | pending the operator | S | a server with real accounts and a real repo |
| L-P2b | Phase 2b live checks (GitHub issues intake) | pending the operator | S | a scratch GitHub repo you own and the daemon's gh login |
| L-P2e | Phase 2e live check (the new dashboard, on a phone) | pending the operator | S | a server with real accounts, a phone |
| L-P2c | Phase 2c live checks (helper agents) | pending the operator | S | a server with real accounts, Telegram and a real repo |
| L-P5a | Phase 5a live checks (the learning loop) | pending the operator | S | a server with real accounts, a browser |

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

### L-P1: Phase 1 live checks

- **Where:** the [isolation cookbook](../reference/isolation-cookbook.md) and the deploy README.
- **Record:** [Phase 1 execution record](../plans/2026-10-13-switchboard-p1-execution.md).
- **Items:**
  - Claude SDK sandbox passes the run identity env (`SB_RUN_SLUG`, `SB_WORKTREE`, `SB_PORT_BASE` and the rest) to Bash commands. The E2E worlds use fakes, so only a live run shows it (from Task 1's review).

### L-P2: Phase 2a live checks (the PR watcher)

- **Where:** the [HOW-IT-WORKS](../../../HOW-IT-WORKS.md) section "The PR watcher".
- **Record:** [Phase 2a execution record](../plans/2026-10-13-switchboard-p2-execution.md).
- **Items:**
  - One real delivery PR is watched to merge: it gets a watch on publication, the watch line follows the checks, and the watch stops by itself when you merge.
  - A real review comment on that PR raises its notice once (Telegram and dashboard), and a restart of the daemon does not raise it again.
  - "Send to builder" on that notice pushes a fix to the same PR branch. No new PR, no force-push.
  - The live judge call: `uv run pytest -m live tests/live/test_p2_judge_live.py` from `switchboard/`, with `SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR` set. Run it on the server too, where the CLI runs as `worker_cli`.
  - `switchboard audit pr-watchers` run once, with its report committed under [`docs/superpowers/research/reports/`](../research/reports/).

### L-P2b: Phase 2b live checks (GitHub issues intake)

- **Where:** the [HOW-IT-WORKS](../../../HOW-IT-WORKS.md) section "GitHub issues"; the live test is `switchboard/tests/live/test_p2b_live.py`.
- **Record:** [Phase 2b execution record](../plans/2026-10-14-switchboard-p2b-github-issues-execution.md).
- **How to run:** from `switchboard/`, `SWITCHBOARD_LIVE_GH_REPO=owner/scratch SWITCHBOARD_LIVE_GH_CONFIRM=owner/scratch uv run pytest -m live tests/live/test_p2b_live.py -s -rs`. Use a **scratch** repo you own: the test creates and closes issues, pushes branches and merges PRs, and its `sb-live/*.txt` files stay on the default branch. Each item prints one `LIVE-RECORD {json}` line for the execution record. A result that differs from what the code assumes becomes a fix or an open item, never a quietly adjusted fake.
- **Items:**
  - **L1:** the real stderr of a 404 and a 401 is classified right (`classify_gh_failure`). L1c, the rate limit, cannot be provoked without spending quota: record it from a real log when it happens, and with it the secondary limit's 15-minute default wait (a real run should show whether GitHub's own wait is longer).
  - **L2:** the `since`, `assignee` and `labels` filters of the issues list.
  - **L3:** label events (`labeled`) carry the actor, which is what provenance rests on.
  - **L4:** the comment POST through `--input`, then listed back.
  - **L5:** `Closes #N` closes the issue on a merge to the default branch and does not on a merge to another base.
  - **L6:** whether `Fixes:#N` (no space) closes an issue, so the closing-words check matches what GitHub matches.
  - Beyond the test file, by hand: label and assign one real issue, see it picked up, approve the plan, and check the two comments (plan approved, PR opened) and that the merge closes it.

### L-P2e: Phase 2e live check (the new dashboard)

- **Where:** the [HOW-IT-WORKS](../../../HOW-IT-WORKS.md) section "The dashboard".
- **Record:** [Phase 2e plan](../plans/2026-10-14-switchboard-p2e-ui-overhaul.md).
- **Items:**
  - Open the dashboard on your phone in daylight, in the light theme. Home says in words what needs you, with one button each, and every line is readable.
  - Do one delivery from start to finish from Home: New task, approve the plan, follow it on the task page, open the PR. Nothing needs a trip to Chat or Settings.

### L-P3: Phase 3 live checks (the first eval set)

- **Where:** [HOW-IT-WORKS](../../../HOW-IT-WORKS.md) section "Evals".
- **Record:** the Phase 3 execution record (added with the baseline).
- **Items:**
  - Harvest harness-app (`switchboard eval harvest --repo harness-app`), aiming at 16 to 30 delivery tasks and 6 to 10 review tasks. A reviewer checks each brief for leaks, then you approve the shortlist with `eval accept` and record the split with `eval freeze`.
  - Label at least 60 pairs for `review/calibration.jsonl` so the review judge can pass its gate.
  - One dev run on `main` (`eval run --yes`), then an A/A rerun. Both spend real quota.
  - Done when a baseline exists and `eval report` on the A/A pair reads "no clear change". Write the baseline and its noise floor into the execution record.

### L-P2c: Phase 2c live checks (helper agents)

- **Where:** the [HOW-IT-WORKS](../../../HOW-IT-WORKS.md) section "Helpers".
- **Plan:** [Phase 2c plan](../plans/2026-10-14-switchboard-p2c-helper-agents.md).
- **Items:**
  - A real builder asks for a `review` helper on a real task: the helper starts by itself, sees the builder's latest commit, and its result reaches the builder as fenced text. The task page and `switchboard helpers --task <id>` show the request.
  - A real `implement` proposal arrives on Telegram with Start and Dismiss. Tap Start: a normal delivery begins. Tap Dismiss on another: the draft is cancelled. The orchestrator cannot start either one.
  - A `test` helper runs the repo's own checks with no model and no tokens charged.
  - Restart the daemon while a helper runs: the asking run is told once that it was interrupted.

### L-P5a: Phase 5a live checks (the learning loop)

- **Where:** the [HOW-IT-WORKS](../../../HOW-IT-WORKS.md) section "Improve".
- **Record:** [Phase 5a plan](../plans/2026-10-14-switchboard-p5a-learning-loop.md) (its execution record is added when 5a merges).
- **Items:**
  - A real Scout run: it starts on spare quota, finds items, and its report arrives as a draft you can start. On a server, Scout's network stays closed until the operator sets up an allowed route out for it, so do that first.
  - A real Miner report on this machine: the findings come from your real transcripts, show only redacted shapes (no tokens, `~` for your home) and your own bucket list items appear as backlog items.
  - A UX run with a real browser (Node, Playwright and a built dashboard): axe findings appear on Improve. The model step is not switched on yet (see 024), so only accessibility findings are expected.
  - Start one finding, dismiss one, and check the weekly notice arrives once.

### Done looks like

- Each checklist item has a pass or fail line in its execution record, with the date.
- A failure becomes a numbered idea (019 and up) in the right phase, never a silent edit to the record.
- The v1.0.0 release note's line "the live checklists are pending" ([release notes](../releases/v1.0.0.md)) can then be updated.
- Item 004's "live checklist re-run" job later repeats this on a schedule ([phase 5](#004--self-review-cleanup-and-maintenance)).

---

## Phase 2: the PR loop

**Why this phase.** Switchboard opens exactly one PR and then stops looking at it. Agents fill the gap with ad hoc watch loops that are nearly all flawed and expensive. One correct watcher owned by Core is the base for everything after it: reacting to comments, re-reviews, other intake sources, and later reviewing or merging PRs. **2a (the PR watcher), 2b (GitHub Issues intake, 010) and 2e (the UI overhaul, Phase 2e PR #61) have shipped.** 2e followed the [Phase 2e plan](../plans/2026-10-14-switchboard-p2e-ui-overhaul.md) from the [UI review](../research/reports/2026-10-14-ui-review.md): Home · Tasks · Chat · Settings, every task shows its pipeline and one next action, light and dark, one component baseline. **2c, agents request helper agents, ships in the Phase 2c PR** ([Phase 2c plan](../plans/2026-10-14-switchboard-p2c-helper-agents.md): a worker tool `request_agent`; Core decides; read-only review, research and test helpers inside the parent's limits; write kinds as operator proposals; 8 tasks, migration 18 after 2b's 17; [execution record](../plans/2026-10-14-switchboard-p2c-helper-agents-execution.md)). The self-improvement loop first planned as "2d" moved into [Phase 5](#phase-5-the-learning-loop) as stage 5a.

---

## Phase 4: better reviews and builders

**Why this phase.** Corrections and weak reviews are where deliveries lose the most time. Show the Builder what the reviewer will hold it to, move review mechanics into code, and then let whole plans run in parallel. Measure each step with phase 3.

| ID | Item | Status | Size | Depends on |
| --- | --- | --- | --- | --- |
| [015](#015--port-the-useful-harness-prompts-and-agent-roles) | Port the useful Harness prompts and agent roles (W1 to W8) | shipped (#182) | S to L | 008 (shipped) for W5 |
| [CC4](#cc4--review-pipeline-in-code) | Review pipeline in code | shipped (#209) | M | 015 (checklist), 008 (shipped) to judge it |
| [CC8](#cc8--stop-hook-no-shall-i) | Stop hook: no "shall I...?" | shipped (#176 stack) | S | none |
| [029](#029--a-pass-that-admits-a-failure-is-not-a-pass) | A pass that admits a failure is not a pass | shipped (#176 stack) | S | none |
| [031](#031--the-supervisor-composes-workflows-design-b) | The supervisor composes workflows (design B) | shipped (replaced Deliver, 031 Task 14) | L | shared blocks build |
| [032](#032--research-scout-weekly-study-of-similar-projects-rated-proposals-friday-upgrade-digest) | Research Scout: weekly project studies, rated proposals, Friday upgrade digest | shipped (#210) | L | 031, Pair |
| [033](#033--learn-the-operators-preferences-then-earn-autonomy) | Learn the operator's preferences, then earn autonomy | built, PR pending | L | 032, CC7, 003 |
| [034](#034--prove-it-live-a-week-of-real-pair-use-the-eval-baseline-attention-metrics) | Prove it live: real Pair use, eval baseline, attention metrics | code shipped (#165); live checks pending the operator | M | Pair build |
| [035](#035--a-fast-test-suite-parallel-runs-tiers-no-known-flakes) | A fast test suite: parallel, tiers, no known flakes | shipped (#203) | S–M | none |
| [036](#036--pay-down-the-laptop-accepted-risks-a-per-task-scoped-github-token-pair-on-servers) | Per-task scoped GitHub token, Pair on servers | idea | L | Pair |
| [037](#037--cost-visibility-for-pair-per-task-and-per-week-spend-and-a-soft-unusually-expensive-note) | Cost visibility for Pair | shipped (#207) | S | Pair |
| [038](#038--a-reviewer-fallback-when-codex-is-out) | Reviewer fallback when Codex is out | shipped (#176) | S | Pair |
| [042](#042--grovekeeper-code-graph-for-unfamiliar-repos) | Grovekeeper code graph for unfamiliar repos (graph only) | shipped (#176 stack) | S | 041 (shipped) |
| [013](#013--parallel-plan-execution) | Parallel plan execution | shipped (#176 stack) | L | 007 (018 shipped) |
| [087](#087-follow-ups--what-doc-pages-left-out) | Doc pages: diagrams, briefings and question briefs | shipped (the 087 PR); follow-ups open | L | mockups, 047, 031, 082 (`model_call`) |
| [016 salvage](#016-salvage-items-reviews-builders-and-test-selection) | Salvage items about reviews, builders and test selection | shipped (#217); 016s-a open | S to M | 013 |
| [002a](#002a--pr-reviewer-bot-reviewer-fix-and-auto-merge) | PR reviewer bot, reviewer-fix, auto-merge (from 002) | reviewer-fix and the merge built with 071; the bot built as 077 (#223 stack) | L | CC4, 015 |
| [077](../specs/2026-11-11-077-pr-reviewer-bot-design.md) | PR reviewer bot: Slack mention, review on GitHub, replaces the Harness job ([cutover](../plans/2026-11-11-077-cutover.md)) | built (#223 stack); cutover pending | L | 002a, CC4 |
| [068](#068--why-is-it-waiting-stuck-classification-one-nudge-per-task-cost-cap) | Why is it waiting: stuck classification, one nudge, per-task cost cap | shipped (#202) | M | none |
| [069](#069--review-loop-guard-decline-late-findings-on-code-the-reviewer-already-saw) | Review loop guard: decline late findings on code the reviewer already saw | shipped (#213) | S–M | none |
| [070](#070--process-demands-never-block) | Process demands never block | shipped (#204) | S | none |
| [071](#071--merge-lane-one-merge-press-then-core-carries-it-in) | Merge lane: one Merge press, then Core carries it in | shipped (#215, with 002a reviewer-fix) | M–L | 002a (replaces its merge half) |
| [072](#072--e2e-proof-stage-with-annotated-screenshots) | E2E proof stage with annotated screenshots | idea | L | 058 |
| [073](#073--human-qa-hand-off) | Human QA hand-off | shipped (#211) | M | none |
| [074](#074--reviewer-quorum-and-unavailable-retry) | Reviewer quorum and "unavailable" retry | shipped (#206) | S | 038 |
| [075](#075--small-factory-ui-items) | Small Factory UI items | shipped (#208); 075c, 075d idea | S each | none |

---

### 068 — Why is it waiting: stuck classification, one nudge, per-task cost cap

**Status:** shipped (#202). **Size:** M. **Added:** 2026-11-10, by the operator ("there were amazing features here… we can implement on our own"). **Source:** control-center Factory, `docs/factory/DESIGN.md` §4.4 (`factory/idle-round.ts`, stuck-label, chat-info-intent).

**Problem.** jo-loans tasks sat idle for hours on 2026-11-06 and 2026-11-07 with nothing saying who held them; the operator asked "check whats the status with tasks as they are always stuck".

**Take:**
- Each waiting task carries one reason: **"⏳ Waits: reviewer / CI / a person"** when only others can move it, **"⚠ Needs your call"** when only the operator can, **"⚠ Loop"** when a round brought no progress.
- **No idle rounds:** a builder answer without a push, where only others can clear the gate, spends no round.
- **One nudge:** a builder with no transcript growth for 45 min is nudged once, then escalated.
- **Per-task cost cap:** over the cap, new work stops with "Raise cap +50%" and "Drop".
- A "Why stuck" popover on the task card shows the reason and its evidence.

### 069 — Review loop guard: decline late findings on code the reviewer already saw

**Status:** shipped (#213), off by default (`review.loop_guard`) ([spec](../specs/2026-11-10-069-review-loop-guard-design.md), [plan](../specs/2026-11-10-069-review-loop-guard-plan.md)). **Follow-up 069b:** a reopened finding as a 055 GitHub finding. **Size:** S–M. **Added:** 2026-11-10. **Source:** control-center `server/factory/review-loop.ts` (§4.3a). Their research on 35 PRs: 26 of 167 re-review rounds held only findings on code unchanged since the reviewer's first review.

**Take:** before a re-review brief reaches the builder, judge each non-blocking finding against `git diff -U0 -M F1 H` (F1 = the reviewer's first reviewed head). Unchanged code, no changed caller, not a repeat → Core declines it with a reason ("unchanged since your first review at F1"). Never declined: blocking findings, security or authorization, data loss or migration, money/pricing/sizing, a failing test/build/typecheck. Each decline is an event, and the task card lists them with a Reopen button. Fits CC4 and CC9 delta re-review.

### 070 — Process demands never block

**Status:** shipped (#204). **Size:** S. **Added:** 2026-11-10. **Source:** control-center exit rule §4.3 point 5 (`exit.ts processDemandOf`).

**Take:** a reviewer request to split the PR or to add spec or documentation gating counts as passed in the review gate; the builder declines it with one short reason. Matches the operator's 2026-11-07 rule "we dont need approvals on specs we can build on top of it".

### 071 — Merge lane: one Merge press, then Core carries it in

**Status:** idea. **Size:** M–L. **Added:** 2026-11-10. **Source:** control-center §6 and §6.1 (`factory/direct-merge.ts`).

**Built (2026-11-10)**, spec [2026-11-10-071-merge-lane-design](../specs/2026-11-10-071-merge-lane-design.md): `prwatch/merge_lane.py`, migration 45, the Merge button and the "Merge blocked" line on the PR row. **Follow-up 071b:** a Telegram Merge button and a `switchboard pr merge` CLI.

**Take:** the operator presses Merge once on a reviewed PR. Core then: re-checks the head equals the decided head; merges main in when `BEHIND` (the operator's Merge carries over when the new head's first parent is the decided head); waits for required checks; merges with the first allowed method, never bypassing a rule; enqueues instead when the repo has a merge queue. A decided PR the lane can't act on for 10 min shows "⚠ Merge blocked · checks / review / behind / GitHub", never silence. Stays within the operator-merges rule: the press is the operator's merge. Replaces the merge half of 002a.

### 072 — E2E proof stage with annotated screenshots

**Status:** idea. **Size:** L. **Added:** 2026-11-10. **Source:** control-center §4.8 (`server/factory/e2e.ts`, `scripts/e2e/annotate.js`, `prompts/jobs/factory-e2e.md`).

**Take:** an "E2E" button on a reviewed PR. An agent runs the PR branch on a fresh app DB (058), walks only the change in a browser, and takes numbered, PII-masked screenshots. Verdict `confirmed` → one PR comment with the images (stored on an orphan `e2e-evidence` branch of the repo, since GitHub has no comment-attachment API); `not_confirmed` → back to the builder with the evidence; `blocked` → the reason on the card. A suspected defect is checked against the last release on a baseline slot.

### 073 — Human QA hand-off

**Status:** shipped (#211) ([spec](../specs/2026-11-10-073-human-qa-design.md)); follow-ups 073b tester Telegram, 073c QA comment notice, 073d skip QA. **Size:** M. **Added:** 2026-11-10. **Source:** control-center §4.6 (`server/factory/qa.ts`).

**Take:** a "Human QA" stop between review and merge: Switchboard messages a named tester with the PR preview, waits for the answer, and moves the task on it, so the operator doesn't chase the tester by hand.

### 074 — Reviewer quorum and "unavailable" retry

**Status:** shipped (#206). **Size:** S. **Added:** 2026-11-10. **Source:** control-center §4.4 (`harness_unavailable`, `harness_retry`).

**Take:** a reviewer that answers "unavailable / overloaded / timed out" (not a quota text) is asked again 3 times, 5 min apart. If all fail and the other reviewers are clean, the round moves on with `reviewer_skipped` and the reason. Complements 038.

### 075 — Small Factory UI items

**Status:** shipped (#208). **Size:** S each. **Added:** 2026-11-10. **Source:** control-center feature commits 2026-10-16 to 2026-10-29.

- A reload bar when a newer web build is deployed (`feat(app)`).
- Telegram only when the operator must act (`feat(push)`).
- Questions grouped by topic with deadlines and auto-answers (`feat(questions)`).
- Every server button shows that it works; slow calls run as tasks (`feat(ui)`).

Not taken (jo-specific): the Slack freeze detector, Morning/WatchDawg error triage, the Russian-to-English translation.

**Built (2026-11-10)**, spec [2026-11-10-075-factory-ui-design](../specs/2026-11-10-075-factory-ui-design.md): (a) the reload bar (`dist/version.json`, `web-ui/src/lib/newerBuild.tsx`); (b) `pr.merged` and `prwatch.closed` became unread, so Telegram gets only what needs the operator; (d) `DecisionCard` `busy` and the task card's pending primary.

- **075c — Question deadlines and auto-answers.** idea, M. Left out of 075: Switchboard keeps one open question per task, so there is no topic to group by. A deadline with a default answer needs new durable state, a tick sweep with recovery, and Core answering in the operator's name (a risk call).
- **075d — Slow calls run as tasks.** idea, M. Left out of 075 (d): a server-side job model for long calls, and a sweep of the mutation buttons outside the decision and task cards.

### 076 — Review before PR: a PR opens only on a reviewed head

**Status:** built. **Size:** S. **Added:** 2026-11-11. **Source:** PRs #216, #217 and #218 opened without a review of their final heads. **Spec:** [076](../specs/2026-11-11-076-review-before-pr-design.md).

**Take:** with `repos.yaml` `review.required_before_pr` on, `open_pr` is refused until a composed review agent's latest verdict at the PR head's SHA passed (an approve 029 did not flag, or `changes` with only process demands). Each PR of a stack needs its own.

- **076b — A review per plan task before its PR.** idea, S. 013's plan tasks (`tree=True`) are exempt: Core opens their PRs at the builder's idle and they are reviewed on GitHub after.
- **076c — The gate at `finish(pr)`.** idea, S. A head pushed after the PR opened is not checked again before `finish`.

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
| **W5** | **Model tiers as persona defaults.** Plan on the strongest model, build on the default, bounded corrections and fix-ups on a cheaper one, routine-question sessions on the cheapest (haiku mechanical, sonnet bounded multi-file, opus implementation, fable plans, ambiguity and security). Today all personas and `orchestrator_model` use `claude-opus-5-5` | a `fix` persona slot beside plan, build and review (`engine.PERSONA_SLOT`, the Deliver pickers); `model:` in the Planner seed; an `orchestrator.routine_model` setting. Seeds only reach new databases, so existing ones edit in the dashboard and `doctor` hints | M | Capability and fences are enforced in code, so none weakens. A cheaper model may need more cycles, so measure with 008 (shipped) before changing defaults. No fallback to another model when one is missing (the step waits) |
| **W6** | **Review against target documents, and two prompt lines.** A repo lists `review.target_documents`, read at `base_sha` like the checklist and fenced. Rule: "check the candidate's actual behaviour against the target document itself, not only against the issue text". Also "do not invent adversarial identities or hypothetical callers", and "a candidate that names the skipped cases and why is reviewed on that basis" | `review-v2.md`, `rereview-v2.md`, the two stack templates; `RepoConfig.review`; a `doctor` check | S to M | None. Same trust as the checklist. Existing contract-phrase tests must move with the templates |
| **W7** | **Orchestrator: sequencing and structured escalation.** "Urgent hotfixes first, then operator-stated priority, then oldest; say which rule you applied". Escalation shape: question, why it is the operator's call, facts, options with trade-offs, a recommendation, what waits. The note field is free text (at most 1000 characters), read on a phone | `orchestrator/prompt.py`: the queue bullet in `_PROMPT`, the escalate bullet in `_QUESTION_PROMPT` | S | None. The orchestrator still cannot answer decision, permission or approval questions, worker text stays fenced, and the prompt stays short and stable for caching |
| **W8** | **An optional pre-submit critic.** For risky changes only (shared lifecycle state, a migration, a multi-step external effect), a read-only critique step between build and freeze: its own persona slot and a Core-validated `switchboard.critique/1`; findings go back to the Builder as a pass that is not a review. Not a second reviewer for trivial changes, not a recursive chain, not a standing worker. It is a Core step, since sessions have no `Task` tool | a new step kind and persona role in `workflow/engine.py` and `core/personas.py`; `critique-v1.md` | L | Medium. It must never approve and never replace the independent review on another account; Core classifies "risky", not the Builder. Do it only if 001 or 008 (shipped) show correction cycles are the main cost |

If only one slice is picked up, take **W1 and W3 together**: they change only the Builder's prompts and are the cheapest cut in correction cycles.

**Watch list (not now).**
- **Baseline receipts** (contract doc section 6, "A baseline is evidence, never a skip or xfail list"): Core runs the required commands once at `base_sha`, keeps counts and failure signatures, and shows the reviewer which failures are new; makes "never lower the E2E pass count" mechanical. Size L. Wait for evidence that red-on-base or lowered counts happen. Required receipts stay required. The cheaper half, re-running only failures at `base_sha`, is now item [028](#028--failures-classified-against-the-base-commit).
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

**Status:** shipped (#209): built for composed review agents, off by default (`review.pipeline`) until 008 judges it ([spec](../specs/2026-11-10-cc4-review-pipeline-design.md), [plan](../plans/2026-11-10-cc4-review-pipeline.md)). **Follow-up CC4b:** the same pipeline for stack review steps (their verdict is an output file, so the second pass needs the output follow-up path). **Value:** high. **Effort:** M. **Source:** control-center `app/src/server/jobs/triage.ts`, `checked-defects.ts`, `second-pass.ts`, `postfilter.ts`, `config/findings.schema.json`, `config/review-checklists/` ([review](../research/reports/2026-10-13-control-center-review.md)).

Move the mechanics of a review out of the prompt and into Core:
- **Triage in code only:** sort the diff into risk buckets and choose which checklists apply, with no model.
- **Checked list:** the reviewer must report every checklist item in a `checked` list: either checked (with method and result) or not reached (with a reason). A checked item that names a defect **automatically becomes a draft finding**.
- **Second pass:** in the same session, try to refute each finding.
- **Post-filter:** drop findings with confidence below 0.5, and cap an unproven "high" at medium.
- **Forced third pass:** zero findings while checklist items remain unchecked forces a third pass.
- **Finding format:** a plain-terms summary for product readers first, with the technical details folded below it (fits `summary_plain`).

Fits on top of 015 W2 (the starter checklist) and the verdict schema in `workflow/schemas.py`. Judge it with 008 (shipped)'s blind re-runs before making it the default.

---

### CC8 — Stop hook: no "shall I...?"

**Status:** idea. **Value:** medium. **Effort:** S. **Source:** control-center `scripts/hooks/stop-reeval-guard.py`.

If an agent's turn ends with "shall I...?" or a recommendation it did not carry out, block the stop once and make the agent decide. Nudge harder in an away-from-keyboard window. For Switchboard this is a hook in the Builder's turn discipline (015 W3) and must respect the rule that agents never register hooks (hooks live in operator config behind the agent-config gate).

---

### 029 — A pass that admits a failure is not a pass

**Status:** idea. **Value:** medium. **Effort:** S. **Added:** 2026-10-15. **Source:** agentico `internal/agent/report_integrity.go` ([review](../research/reports/2026-10-15-agentico-review.md)).

**Problem.** A reviewer may approve while its own text says it "could not verify" something, or that a failure is "pre-existing". A Builder summary may say "all tests pass" next to "fails on CI". Today nothing reads the two together.

**Idea.** Before Core accepts an approving `switchboard.review/1` verdict, it scans the verdict's text for admissions: "could not verify", "cannot be verified", "pre-existing bug", "fails on", "caveat", "skipped". An approval that admits a failure goes back to the same review session once, with the matched line quoted, for a verdict that either lists it as a finding or explains it. Builder summaries get the same check, shown as a note to the reviewer. The phrase list is Core text, versioned with the prompts.

**Done looks like.** A fixture verdict that says "approve" plus "could not verify the migration" never reaches the operator as a clean approval.

**Open questions.**
- Fits CC4's post-filter. Land it there, or alone first, as the cheaper step?
- Measure the false positives on Phase 3's review evals before turning it on.

---

### 031 — The supervisor composes workflows (design B)

**Status:** shipped (031 Tasks 1–14; Task 14 replaced Deliver, PR #120; spec: [orchestrator composes workflows](../specs/2026-10-19-orchestrator-composes-workflows-design.md)). The section stays until its leftovers are sorted. **Added:** 2026-10-19, by the operator, after the CAO review. **Effort:** L.

**Problem.** Core runs fixed workflows (Deliver, Pair) as state machines; the LLM supervisor only picks and steers (design A, Pair Task 19). The operator wants a more AI-native Switchboard.

**Idea.** Core keeps only invariants:
- security: the push and gh guards, the secrets scan, the Rule of Two;
- accounts and budgets;
- the attention gate;
- `done` verified against GitHub.

The supervisor gets `spawn_agent(role, runtime, brief)`, `message_agent`, `wait_for`, `ask_operator` and `finish`, and composes the workflow per task: two reviewers for risky work, a researcher first, parallel builders for a big plan. Pair and Deliver become recipes, not code paths.

**Building blocks from Pair:** the peer channel, `done` verification, the attention gate, account moves.

**Open questions:**
- How to keep the Rule of Two when untrusted worker text can wake a supervisor that starts agents.
- How to measure it against Pair with the Phase 3 evals.

Brainstorm after Pair lands.

---

### 032 — Research Scout: weekly study of similar projects, rated proposals, Friday upgrade digest

**Status:** shipped (#210) (shaped with the operator, 2026-10-19; spec `docs/superpowers/specs/2026-11-10-032-research-scout-design.md`, plan `docs/superpowers/plans/2026-11-10-032-research-scout.md`). Named follow-up **032a**: add the study roles to the Rule-of-Two probe (`security/probe.py`). **Effort:** L. **Order:** after 031 (design B).

**Problem.** The operator finds similar projects (agentico, Orca, CAO, T3 Code) and asks for a study, a comparison and roadmap items by hand. A dedicated LLM should do that every week and queue rated proposals, so the end of the working week can be spent upgrading Switchboard.

**Decisions (operator):**
- **Sources** (all four):
  - links dropped in chat ("study github.com/x/y");
  - automatic GitHub discovery (agent orchestrators, coding-agent UIs, MCP tooling; skip projects already studied);
  - follow-ups on past reports (new releases, new ideas);
  - papers and blogs (web fetch only).
- **Autonomy: research and propose only.** It never starts work. On Friday the operator taps Start on a proposal, which becomes a Pair task with its own plan gate.
- **Cadence:** research Monday to Thursday on spare quota; one Friday "Upgrade" digest through the attention gate, with the ranked list.
- **Budget:** `improve.max_usd_per_week` rises to $20 (about 4–5 deep studies). It stops at the cap and carries the rest over.

**Each study:**
- clones read-only into a throwaway sandbox;
- reads the README, docs, screenshots and code;
- compares against HOW-IT-WORKS, the roadmap and Switchboard's screenshots;
- writes a report in `docs/superpowers/research/reports/` (shipped as a docs PR the operator approves).

**Each proposal** is on the Improve queue with:
- a ⭐ 1–5 rating (value to the operator, effort S/M/L, risk, roadmap fit);
- "why it's good", with evidence links into the other project;
- where it lands in Switchboard;
- a draft brief ready for Pair.

**Rule of Two.** It reads untrusted code and READMEs (A) and Switchboard's own repo (B). So:
- no write access to anything real;
- network for git clone and web fetch only;
- its one output is untrusted proposals on the Improve page: it cannot start work, message anyone or write outside its sandbox;
- Pair re-plans every started proposal, so a poisoned README yields at most a bad proposal the operator skips.

**Builds on:** 5a Scout and Improve, Pair mode, the attention gate, and design B (031) for spawning study agents.

---

### 033 — Learn the operator's preferences, then earn autonomy

**Status:** built, PR pending (operator, 2026-10-19; spec `docs/superpowers/specs/2026-11-11-033-preferences-autonomy-design.md`, plan `docs/superpowers/plans/2026-11-11-033-preferences-autonomy.md`). Named follow-ups: **033a** follow-up fixes after a merge commit or fast-forward (only squash merges are read), **033b** folding the Inbox by a model (eval-judged), **033c** the e2e scenario. **Effort:** L. **Order:** after 032. **Builds on:** CC7 (capped operator memory), 003 (self-improvement), 032 (Research Scout), and the Phase 3 evals.

**Problem.** Proposals are reviewed by hand for now. Over time Switchboard should learn from what the operator actually did, so that it proposes, ranks and finally acts the way the operator would.

**Signals:**
- proposals started versus dismissed, and their ratings;
- PRs merged as-is, merged after changes, or closed;
- plan comments and escalation answers;
- follow-up fixes to the same files after a merge;
- what the Friday digest skips.

**A ladder of trust:**
1. **Remember.** A capped preferences memory (CC7). Each line cites its source events. Planner and reviewer agents read it, and the operator can see and edit it on the Improve page.
2. **Re-rank.** The 032 star scores are adjusted by the accept and dismiss rate per proposal kind.
3. **Propose its own changes.** A repeated correction pattern becomes a proposed prompt or checklist change. It is eval-gated (Phase 3) before it can ship (003).
4. **Earn autonomy.** For each category, a high accept rate with clean merges (for example 9 of the last 10) allows auto-start of that category. The operator still merges the PR, and one dismissal steps the category back down.

**Rule of Two.**
- Learned text is untrusted input when it comes from agent or PR text. It is trusted only when it comes from the operator's own words or actions.
- Memory lines carry their provenance.
- No learned rule may widen a permission or skip a gate.

---

### 034 — Prove it live: a week of real Pair use, the eval baseline, attention metrics

**Status:** code shipped (#165: the gate checklist G1–G6 plus L1-030 and L3-030, interrupts per day, the Gate tile and tab on Home, `switchboard gate`, Telegram `/gate`, and the `record_gate_result` tool). **Waiting on:** the operator running the eight live checks and recording them on the Gate tab. **Effort:** M (mostly operator time).

**Problem.** Phases 2b, 2c, 2e, 3, 5a and Pair shipped with their Phase 0 live checks still open, and the eval baseline (L-P3) has never run. The 2026-10-19 bugs came from real use, not from tests:
- a run that sat for 20 h without a session;
- the validator EPERM;
- 88 questions in 7 days.

**Gate (operator, 2026-11-03).** 034 is the gate before any more autonomy (052, and Switchboard building Phase 4 onward). It passes when every check below has passed once against the live daemon, on real accounts, and is recorded in its PR. Busy is not progress: 047, 051, 048 and 050 shipped on 2026-11-03 with none of these run.
1. A jam round-trip on a real repo: chat, distil a spec, revise, Publish, and a real PR opens. Reopening the jam resumes its stored session.
2. Chat sessions: New session, then switch back to yesterday's session; the brain resumes that session; Telegram `/new` works.
3. Agents: every agent of a real composed delivery shows up within a second; Ask on a live builder answers and leaves the builder's transcript untouched.
4. Recovery: a real failed task shows its card with the failing command; Retry, Resume and Start over each work once.
5. Accounts: all three subscriptions are healthy in Capacity, with readings less than 1 hour old.
6. The L-P3 eval baseline and an A/A run are recorded.

**Done looks like:**
- one week of real Pair tasks;
- L-Pair, L-P2e and L-P5a recorded;
- the L-P3 baseline and an A/A run;
- an attention dashboard counting interrupts per day, with a target of 5 or fewer.

---

### 035 — A fast test suite: parallel runs, tiers, no known flakes

**Status:** shipped (#203). **Effort:** S–M. **Order:** before 031.

**Problem.** The full suite takes about 2 h (7.5k tests, serial). Every build wave and every final gate pays that.

**Idea:**
- `pytest-xdist`, with per-world isolation checked;
- tiers: about 5 min for the touched-area tier, with the full run only at final gates;
- fix the known flakes (`test_m4r_long_command`, the `test_account_health` timeouts, the `test_stack_kind` crash-in-findings, the `test_heartbeat` planted repo, the time-of-day ChatUi tests, `test_routine[on]`, `test_m4l_auth_key`).

**Note (2026-10-23, CI on GitHub Actions).** The touched tier of the plan's Task 9 shipped as `switchboard.devtools.testsel` (`uv run python -m switchboard.devtools.testsel touched`), not as `sb-test --tier touched`. CI now exists (`.github/workflows/ci.yml`: the full suite in 8 serial shards, ruff, the web checks and every Playwright config), so the plan's "local only, no CI" constraint is superseded. The rest of 035 (the isolation guard, `sb-test`, xdist, durations, the flake fixes, quarantine) is still open.

---

### 036 — Pay down the laptop accepted risks: a per-task scoped GitHub token, Pair on servers

**Status:** idea. **Effort:** L.

**Problem.** The laptop now carries several accepted risks:
- YOLO everywhere;
- a gh token readable by the Pair author;
- local binding;
- Codex reading home.

That is fine while the operator watches. It is not fine unattended, which is where 032 and 033 lead.

**Idea:**
- a GitHub App installation token per task, scoped to one repo and to `sb/<task>-*` pushes, minted by Core, short-lived, and never the operator's gh login;
- with it, Pair runs in server mode, and doctor's accepted-risk lines go away.

**The seam (agents gh, 2026-10-23).** Agents on full-access repos now use gh with the
daemon's login (`gh_config_dir`): `core/agent_gh.py` decides who gets gh (`access_for`)
and with which credential (`GhCredential`, today `ConfigDirCredential`: `GH_CONFIG_DIR`
plus the sandbox's `allowRead` of that dir). This follow-up replaces the credential with a
minted per-task token, scoped to the task's repo; no runtime code changes. It also removes
the accepted risk doctor lists today ("agents' sandboxes can read the daemon's gh login
file").

**C0 (Codex hooks, codex-cli 0.159.3, 2026-10-23).** `thread/start` accepts a `hooks`
table in its config, but neither `hooks/list` nor `config/read` shows it, a user-layer
hook is listed `untrusted`, and no turn could prove a PreToolUse deny stops a shell
command (the Codex account was cooling down). So the switch stays on
(`agent_gh.CODEX_HOOKS_PROVEN = False`): full-access Codex builders get no gh, their
token names are blanked, and doctor says `codex full-access builders: no gh (codex hooks
unavailable)`. The hook (`runtimes/gh_hook.py`) and its thread config are built and
tested; flip the switch after live check L-GH-5 passes.

---

### 037 — Cost visibility for Pair: per-task and per-week spend, and a soft "unusually expensive" note

**Status:** shipped (#207). The note, the week on Home and the task page's cost came with 056 (#171); the board card's cost is [037's spec](../specs/2026-11-10-037-cost-visibility-design.md). **Effort:** S.

**Problem.** Pair runs two agents across up to 5 rounds per phase, and the budget caps are off.

**Idea:**
- per-task and per-week cost on the board and the task page;
- an Unread note when a task passes 3× the median cost of its kind (never an interrupt).

---

### 038 — A reviewer fallback when Codex is out

**Status:** idea. **Effort:** S.

**Problem.** The reviewer has one Codex account (codex-a). When it is out of quota, every Pair task waits.

**Idea:**
- when codex-a is out, review falls back to Claude on a *different* account from the author's, marked "same-vendor review" in the PR;
- it is configurable as `pair.reviewer_fallback: claude | wait`.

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

**Ties.** M4R stall handling applies per task unchanged; M4S role isolation and egress per task; 007 decides how wide a wave can go; 008 (shipped) measures whether parallel plans are faster without more corrections; 018 (shipped) isolates ports and databases for parallel builders on one repo.

**Open questions.**
- Should the plan schema for tasks (dependencies, owned files) be a new structured section of the plan output, or a separate "task graph" output?
- Should conflicting edits to one shared file be serialised automatically?
- Should the default maximum wave width be the run limit, or lower?

**Plans:** [summary](../plans/followups/2026-10-07-followup-013-parallel-plan-execution-summary.md).

---

### 016 salvage items: reviews, builders and test selection

Rows from the Harness salvage audit ([full audit in phase 7](#016--harness-salvage-the-rest)) that belong with this phase. Same table format: size S = a task or less, M = a few tasks, L = a milestone. Paths with `f93f54b^:` are read with `git show f93f54b^:<path>`.

**Built (2026-11-11):** [spec](../specs/2026-11-11-016-salvage-reviews-builders-design.md), [plan](../plans/2026-11-11-016-salvage-reviews-builders.md). The Verdict column says what each row became. **Follow-up 016s-a** (idea, S): the rest of 477, which is the free-disk floor, the load ratio, red's checkpoint requests and permits for other command classes (typecheck).

| Harness path(s) | What it was | Worth reusing in Switchboard | Target | Size | Verdict |
| --- | --- | --- | --- | --- | --- |
| [315 impact testing](../reference/harness/docs/testing-and-docs/infra-315-impact-testing.md); `f93f54b^:src/hermes_orchestrator/impact_testing.py`, `tests/test_impact_testing.py` | Pytest-testmon test selection, expanded by a hand-kept "mandatory safety map", bound to a SHA-chained baseline, with exactly one authoritative full-suite run per final SHA whose evidence is reused. Every gap falls back to the full suite | 013's "light checks per task, full gate per wave" needs a rule for what light means. This is a tested one, and the SHA-bound evidence reuse stops a full suite running twice on one commit | 013 | M | **built**: 035's touched tier was already the light rule (import graph, `KEY_SUITES` and `ESCALATE` as the safety map, a gap escalates to `sb-test full`); this adds the SHA-bound evidence: `sb-test full` records a pass of a clean tree and runs nothing on that tree again (`--rerun`) |
| [477 host pressure](../reference/harness/docs/operations-and-recovery/infra-477-diagnosis.md); `f93f54b^:src/hermes_orchestrator/{resources,admission,command_permits}.py` | Green, yellow and red admission with hysteresis (worsens at once, relaxes after N calm samples); hold new children and never kill running ones; the available-memory floor read yellow six minutes before the kernel pressure level did; host-wide exclusive permits per command class (typecheck, full pytest) with an evidence ledger | Switchboard limits runs by a count (`max_concurrent_runs`). 013 found concurrent full suites the biggest slowdown. A host permit for the full suite and a pressure gate for new workers are the two fixes | 013 / 007 | M | **built**: `sb-test full` holds one `flock` permit per repository (git common dir); `settings.host_pressure` (off by default) holds background starts on yellow and every new start on red, with hysteresis, never stopping a running worker (`core/host_pressure.py`). The rest is 016s-a |
| [280 derived readiness](../reference/harness/docs/design-lessons/infra-280-derived-readiness.md), [280 inventory](../reference/harness/docs/design-lessons/infra-280-inventory.md) | A stored `dependency_ready` flag competed with the graph's own answer, and five readers disagreed. The fix derives readiness from the graph everywhere; the inventory lists every duplicated fact | Direct input to 013 and M5: task readiness and wave membership must be derived from the dependency edges, never stored | 013 | S | skip: delivered by 013 (`plan_graph.ready` derives readiness from `depends_on`; `plan_tasks` stores no ready flag) |
| `f93f54b^:src/hermes_orchestrator/{completion_barrier,residual_completion,acceptance}.py` | Do not project Done while review corrections, open claims or running children remain; operator acceptance gates | A delivery in Switchboard ends at the operator's PR review, so this is covered. Revisit for 013's plan completion | 013 | S | skip |
| `f93f54b^:src/hermes_orchestrator/{plain_text,publication_narrative}.py`, `docs/infra-455-candidate-notes.md` | A pure, idempotent `hygiene()` that rewrites internal phrasing in PR bodies and comments into plain language and glosses bare ticket IDs, leaving code, URLs and `path:line` untouched | Switchboard's `workflow/body.py` is pure and the PR is read by the operator and sometimes others. One function applied to the body is a cheap upgrade | 001 | S | **built**: `workflow/plain_text.hygiene` runs on every composed PR body in `publish.open_pr` (no ruling or Coordinator rules; it glosses ticket and task ids) |
| `f93f54b^:src/hermes_orchestrator/{review_holds,aggregate_*,merger_*,codex_merger,reviews,merge,ci_window,circleci}.py`, `docs/review-ordering-holds.md`, `docs/infra-{288,445}-*.md` | The Merger: holds, stacked and aggregate PRs, CircleCI merge windows | Harness-only. M4b covers stack review read-only | none | none | skip |
| `f93f54b^:schemas/{review-verdict,correction-packet}.json` | JSON schemas for the verdict and correction packets | Already carried into `workflow/schemas.py` | none | none | skip |

---

### 002a — PR reviewer bot, reviewer-fix and auto-merge

**Status:** idea. **Source:** M4 execution record ("Open items for M4L, M4b and M5" and "Final review and fix wave"), split from old item 002. Its other parts are in [phase 6](#002b--per-account-os-users-within-one-runtime) and [phase 7](#leftovers-from-002-and-011). Each can become its own item when picked up.

- **PR reviewer bot.** A separate milestone: review PRs that Switchboard did not open. It needs 017's watcher and the M4b read-only rules, and CC4's review pipeline ([phase 4](#cc4--review-pipeline-in-code)).
- **Reviewer-fix.** The M4 spec section 6.7 deferral: the reviewer applies a small mechanical correction itself. Harness limited this to roughly 3 files, 50 changed lines and 30 minutes. Stays deferred while the reviewer is read-only forever (015 rule).
- **Auto-merge.** Out of scope so far; revisit once there is enough live history of delivered PRs. **Required reading first:** the Harness merge incident model (a [merge with unknown outcome](../reference/harness/docs/merge-and-ci/merge-unknown-outcome.md) and [249 CI custody](../reference/harness/docs/merge-and-ci/infra-249-ci-custody.md); code at `git show f93f54b^:src/hermes_orchestrator/{github,gh_merge_transport,ci_settlement}.py`). httpx's default 5 s timeout killed three of three merge calls on the client while GitHub completed them, so the merge looked failed. Fix: record `attempted` before the call, treat an unclassifiable result as a bounded wait and reconcile from GitHub; a merged head's owner until CI is green; a cancelled workflow is not a failed merge; group CI failures by root-cause signature. Switchboard never merges today, so this is dormant. Size M.

**Built (2026-11-10)** with 071, spec [2026-11-10-071-merge-lane-design](../specs/2026-11-10-071-merge-lane-design.md). The merge with an unknown outcome follows the Harness model in the merge lane (D5, D9). Reviewer-fix (D10, D11) is behind `review.reviewer_fix`, off until 008 judges it, and the reviewer stays read-only. Auto-merge is not built: 071's one press replaces it. The PR reviewer bot was built as 077 ([design](../specs/2026-11-11-077-pr-reviewer-bot-design.md), [cutover](../plans/2026-11-11-077-cutover.md)); the bot half closes once Harness is retired.

**Plans:** [summary](../plans/followups/2026-10-07-followup-002-deferred-from-m4-summary.md).

---

### 042 — Grovekeeper code graph for unfamiliar repos

**Status:** spec and plan: [2026-10-29-042-code-graph.md](../specs/2026-10-29-042-code-graph.md) (operator, 2026-10-29: graph only; the Obsidian memory, recall, nudge, exports and hooks are not taken). **Size:** S. **Added:** 2026-10-22. **Source:** [rshrpe/grovekeeper](https://github.com/rshrpe/grovekeeper).

**What it is.** A wrapper around Graphify: one structural code graph per git worktree (no LLM, `GRAPHIFY_BACKEND=none`), rebuilt under a lock whenever a content fingerprint changes, served through an MCP server to Claude Code and Codex. It also keeps an Obsidian project memory behind explicit approvals.

**Fit.** Our worktree-per-task model matches its graph-per-worktree. After 041's `add_repo` (shipped), planner and builder could query the graph instead of grepping a repo they have never seen.

**How to use it:** graph mode only, set by Core on `add_repo` (`harness.knowledgeMode graph` in the repo's git config) so it never asks; the MCP server pinned per repo (`repo mcp-pin`).

**Skip:** the Obsidian memory (needs the app and approvals, overlaps our task notes) and its git hooks (our hook guard would flag them).

**Risks:** exact upstream pins (`graphifyy==0.9.93`) and private upstream APIs; it refuses to start on any other version. Measure with the Phase 3 evals before keeping it.

---

## Control-center round 2 (operator picks, 2026-11-11)

**Why.** A second survey of Jo's control-center found four features Switchboard still lacks. The operator picked all four on 2026-11-11. The first round became 068–075. The survey also listed ideas that were not picked: browser notifications, "Ask DEV to check" on a finding, idle-session parking and remote servers.

**Also in flight on 2026-11-11 (Phase 4 leftovers):** 077 (the PR reviewer bot, replacing Harness's), 078 (recovery after a usage-limit reset), 016s-a, 076b, 075c (low-risk questions only, as the operator decided) and 075d.

| ID | Item | Status | Size | Depends on |
| --- | --- | --- | --- | --- |
| 079 | Reviewer wiki: sourced fact pages per repo, picked per PR | stage 1 shipped, see Done; the rest is 079b | L | 077, CC7 |
| 079b | Reviewer wiki, stage 2: upkeep, weekly lint, Wiki tab | idea | M–L | 079 |
| 080 | Review post-filter and a second pass | shipped; removed, see Done | S–M | 077, CC4 |
| 081 | CI watcher with saved failure logs and CircleCI holds | shipped; removed, see Done | M | 017, 071 |
| 082 | Ticket judge (duplicate tickets) and a launch guard | shipped (082 PR); removed, see Done | M | M4L, 010 |

### 079b — Reviewer wiki, stage 2

**Status:** idea. **Size:** M–L. **Added:** 2026-11-12 (079 stage 1). **Source:** control-center `app/src/server/wiki/` (`maintain.ts`, `feed.ts`, `lint.ts`, `weekly.ts`) and `pages/Wiki.tsx`. Stage 1 (pages, selection, the commit gate) is in Done.

**What.**
- **Upkeep.** A maintainer turn fed redacted 077 findings, runs, Linear and decision files as reviews settle. Design note in the [079 spec](../specs/2026-11-12-079-reviewer-wiki-design.md#out-of-scope-follow-ups): a composed build agent on the wiki repository, started after a run settles, with Core running `switchboard wiki commit` at its idle so the stage-1 gate rolls back a bad turn; the operator-line fence (control-center's check 2b) comes with it.
- **Weekly lint.** Contradictions, stale facts (by re-running a `verify:` query) and dismissal drift.
- **Wiki tab.** Edit, regenerate and accept.
- **More readers.** CC4 review agents and 077's verifier; an eval to measure the gain (CC5's lesson).


### 086 follow-ups — what the operator UX left out

**Status:** idea. **Size:** S–M each. **Added:** 2026-11-12 (086 shipped; see Done). **Source:** the [086 spec](../specs/2026-11-12-086-operator-ux-design.md) rulings R51 and §3 "Out of scope", and the 086 task reviews.

- **Slack in the notification monitor (R51).** The monitor watches only Telegram. The 077 Slack channel's sends, refusals and a dead socket stay silent; add its checks to `core/notify_watch.py` and the panel, and web push delivery counts (404/410 deletions, other errors by status) as an info check.
- **Per-plan-task expected sets (§3).** "Outside the plan" compares each file with the whole plan's paths. A composed task whose plan has numbered plan tasks (013) could compare each build agent's files with its own plan task's paths only.
- **The destructive check on the other grant routes (086 T2 review).** Settings grants, `grants_telegram`, the orchestrator's grant tools and improve asks call `apply_grants` without `destructive_covered`, so a grant made there can auto-allow a waiting `rm -rf`. Route them through the same check as Always.
- **`e2e/m4r.spec.ts` reads the old health bars.** Its `health()` reads `.bar-row > p` and `.fill`, which 086 T6 replaced with `SpendBar` (`.ui-spend-line`, `.ui-spend-fill`, `data-state`). m4r already fails on main (the phone cap card); move the locators when it is fixed, and regenerate its artifact.
- **The destructive scan reads only the first and last 10k characters of a command (086 final review).** A destructive part deeper in a command over 20k characters is not marked, and an Always grant is not refused for it. Suggested fix: scan the whole command, or refuse Always for any command over the cap.


### 087 follow-ups — what doc pages left out

**Status:** idea. **Size:** S–M each. **Added:** 2026-11-12 (087 shipped; see Done). **Source:** the [087 spec](../specs/2026-11-12-087-doc-pages-design.md) "Out of scope", and the 087 task reports and reviews.

- **The live check (one real call per page kind).** `tests/live/test_087_doc_pages_live.py` makes one real Diagrammer call per page kind and checks that the reply passes the contract, renders and passes the sanitiser. Run it before turning `doc_pages.enabled` on (it is skipped without a Claude login).
- **An iframe preview** of a page on the docs page, instead of Open in a new tab (spec "Out of scope"). The page's CSP already allows `frame-ancestors 'self'`.
- **Telegram figure photos.** The notice is text with a link; the mockups raster path could send a figure as a photo.
- **A tool-using diagrammer.** The persona makes one tool-less call per page (R8). A version that reads the repo itself would draw from more than the files the doc names.
- **Answer capture.** The questions brief has a ruled answer box per question; the answers given on a call could come back as decisions in the next doc version.
- **The jam distil parser has T2's flaws.** `jams/distil._candidates` scans for JSON the way `docpages/contract.py` did before T2's fix (nesting depth, duplicate keys, a reply that never closes). Port the linear scanner.
- **`exfil_scan._path_entropy` is quadratic** on a long path-like token, and **the `wiki/refs` email shape is quadratic** on long dotted input. Both are bounded by the leak scan's input cap (`SCAN_MAX`), but cost seconds on a 400 KB reply.
- **Leak-scan residuals (T6, pinned as tests).** A whole word in another script (an all-Cyrillic `Глобекс` or `Асме`) is not withheld, and a key with its halves swapped is only a soft `real_looking_id`. The operator reads every brief before export, so these are second-line gaps.
- **The 086 notify monitor test flakes across event loops.** `test_086_notify_monitor::test_healthy_test_message_and_a_rejection` failed once under xdist load ("Condition bound to a different event loop"); it passes alone.
- **The Mermaid render takes a screenshot it does not need (T4 review M4).** `mockup_render.flags` always adds `--screenshot`; a `screenshot=False` switch would cut the work per figure, keeping the mockups' callers byte-identical.
- **A sibling of a withheld or failed page still resolves (T8).** `/api/doc-pages/<withheld id>/briefing.html` serves the same doc's ready briefing. That is the same doc and the same rules; a reviewer may want the source row to be ready too.
- **The spec page repeats the audience line** on each question card inside an audience group (T5). Harmless; drop it when grouped.
- **A flag-off GET on every screen (final review M2).** With `doc_pages.enabled` off, the task page and a jam's outputs still call `GET /api/doc-pages` and get a 404 each time. Put the flag in the dashboard's settings payload and skip the call when it is off.
- **The brief's customer label is the model's (final review M5).** `audience_customer` on a questions brief is what the Diagrammer wrote; the leak scan checks it against the repo's `customers`, but the label shown is not Core's own choice. Have Core set it from the repo's `customers` (or the task's) and refuse a reply that names another.
- **Two orchestrator tool-order tests fail without 087 (seen on 087/build before the final fix).** `test_orchestrator_gate_tool.py::test_a_user_wake_tool` and `test_orchestrator_crew_tools.py::test_user_wake_tools_and_no_lift` expect `record_gate_result` fourth from the end of `policy.TOOL_NAMES`; `waive_plan` and `queue_study` (#185, #210) came after it. Not 087's; pin the order by name, not by index.

---

## The move to Hetzner (operator, 2026-11-11)

Switchboard moves to one Hetzner box built by `saksijas/infra` (spec and plan in infra#1). The Mac becomes a client. **The order:**
1. infra;
2. the move;
3. 085;
4. the reviewer cutover on the box;
5. 036, before the box runs unattended.

| ID | Item | Status | Size | Depends on |
| --- | --- | --- | --- | --- |
| 084 | Server logins: long-lived Claude token file, plus three login fixes | idea | S–M | none |
| 085 | The PR reviewer (077) on Linux | idea | M | 077 |

### 084 — Server logins

**Status:** idea. **Size:** S–M. **Added:** 2026-11-11. **Source:** infra spec §4.5 (where it was called "harness-app 059", a number since reused) and the login incidents of 2026-11-05 and 2026-11-06.

**What.**
- **Long-lived token.** On a server, sudo's `env_reset` strips `CLAUDE_CODE_OAUTH_TOKEN`. So `claude-worker` reads `<config_dir>/.oauth-token` (0600, owned by the worker user) and exports it, and the account probe treats that file as logged in. `switchboard account login <alias> --long-lived` runs `claude setup-token` and writes it.
- **Three login fixes:**
  1. `account check` sends a real request instead of reading the stored login, which reported a dead login as fine.
  2. The orchestrator switches accounts on a login error, not only on a usage limit.
  3. `account login` names the email that actually signed in and refuses a wrong one.

### 085 — The PR reviewer on Linux

**Status:** idea. **Size:** M. **Added:** 2026-11-11. **Source:** 077 is laptop-only (spec D4, D5; the deferred `daemon_hop`).

**What.**
- **Sandbox.** A bubblewrap sandbox for Claude review sessions replaces macOS `sandbox-exec`, with the same rules: the checkout and inputs read-only, home denied, no network except the model host, a fresh config dir per call. The doctor's sandbox probe gets the same check.
- **Secrets.** Slack tokens and review tokens come from root-owned 0600 files under `/etc/switchboard/secrets/`, through a new `{file: path}` secret reference next to `{keychain: ...}` and `{env: ...}`. `account review-token` writes the file on Linux.
- **GitHub.** `gh` runs as the daemon user (`daemon_hop`).

The tests run on Linux in CI, or in a container locally. 077's end-to-end scenarios pass with the bubblewrap sandbox.

---

## Phase 5: the learning loop

**Why this phase.** Switchboard spends quota that would otherwise expire on getting better. It finds what wastes tokens or confuses people, and proposes fixes; the operator decides. It runs in two stages:

- **5a, no evals needed. Starts after 2b and 2c merge.** [Phase 5a plan](../plans/2026-10-14-switchboard-p5a-learning-loop.md) (operator, 2026-10-14):
  - **Bucket list:** a markdown file, worked through on spare quota.
  - **Scout:** new tools and ideas, including pasted Grok output.
  - **Miner:** finds waste in agent transcripts and turns it into scripts or rules. This is CC3's mining part.
  - **UX reviewer:** checks the dashboard for people who aren't engineers.
  - **Improve page:** where findings and proposals show.
  - **Agent friction:** CC6 `send_feedback`.
  - **Maintenance jobs:** the 004 job catalogue.
  - **What can ship:** scripts, docs and UI changes, because tests prove them. Prompt and instruction changes stay proposals marked "unmeasured".
- **5b, after Phase 3 evals:** changes to how agents behave: prompt and CLAUDE.md edits judged by evals, CC7 operator memory, the 009 improvement lane, the rest of 003, and the CC10 follow-through.

Start narrow, keep every change reversible, and never let it merge its own work.

| ID | Item | Status | Size | Depends on |
| --- | --- | --- | --- | --- |
| [004](#004--self-review-cleanup-and-maintenance) | Self-review, cleanup and maintenance jobs (**5a**, job catalogue) | idea | L | a job table (016), CC2 |
| [CC3](#cc3--error-mining) | Error mining (**5a** Miner; instruction edits in 5b) | mining part built in 5a | M | CC2, 004 job table |
| [CC6](#cc6--send_feedback-tool-for-agents) | `send_feedback` tool for agents (**5a**) | idea | S to M | none |
| [CC7](#cc7--capped-operator-memory) | Capped operator memory (**5b**) | idea | M | 008 (shipped) to judge it |
| [009](#009--improvement-lane) | Improvement lane (skills and agent instructions only) (**5b**; early slice built in 5a) | idea | M | 008 (shipped), CC3 |
| [003](#003--self-improvement) | Self-improvement: Switchboard improves its own code and product (early slice built in **5a**, rest **5b**) | idea | L | 001, 004, 008 (shipped), 009 |
| [043](#043--budget-mode-frugal-normal-wild) | Budget mode: frugal, normal, wild (**5a**) | shipped inside 056 (#171) | S | CC2 (shipped) |
| [044](#044--wasted-token-attribution-in-the-miner) | Wasted-token attribution in the Miner (**5a**) | idea | S | CC3 mining (built) |
| [045](#045--per-job-cost-detail-and-a-re-price-command) | Per-job cost detail and a re-price command | idea | M | none; with 037 |
| [046](#046--bucket-hardening-stale-samples-settle-once-serial-starts) | Bucket hardening: stale samples, settle once, serial starts | idea | S | none |

---

### 043 — Budget mode: frugal, normal, wild

**Status:** idea. **Size:** S. **Added:** 2026-10-29 (control-center gap review). **Source:** control-center `app/src/server/state.ts`.

One operator dial in Settings and `switchboard.yaml` (`budget_mode`). The bucket and spare-quota scheduler (CC2), Scout and the Miner read it: **frugal** runs no spare-quota job and prefers cheaper models for helpers and judges; **normal** is today; **wild** lets spare-quota jobs use the whole window. It never touches a task's own caps or a gate. Flagged SENSITIVE in `change_config`.

### 044 — Wasted-token attribution in the Miner

**Status:** idea. **Size:** S. **Added:** 2026-10-29. **Source:** control-center `app/src/server/bucket/error-mining/scan.ts`.

The Miner prices a cluster by input tokens today. Control-center prices a failure as the failing call's output plus the next assistant turn, counted once for a batch of parallel failures. That ranks clusters by what they really cost, which is the number 003 and CC3's instruction edits need.

### 045 — Per-job cost detail and a re-price command

**Status:** idea. **Size:** M. **Added:** 2026-10-29. **Source:** control-center `srv/session-usage.ts`, `srv/prices.ts`, `srv/jobs/backfill-cost.ts`.

Price every run the way Claude Code's `/usage` does: subagent transcripts included, one entry per message id, 5-minute and 1-hour cache writes apart, one table per model; and `switchboard usage reprice` to re-price old runs when the table changes (the cache-TTL check found Sonnet priced as Opus). Feeds 037's per-task and per-week cost.

### 046 — Bucket hardening: stale samples, settle once, serial starts

**Status:** idea. **Size:** S. **Added:** 2026-10-29. **Source:** control-center `srv/bucket/window.ts`, `srv/bucket/runner.ts`.

Check `improve/spare.py` and `improve/schedule.py` first; take what is missing: a usage sample older than 3 hours keeps the window closed; a stage left running by a restart is settled once; two starts at the same moment are serialised.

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
| **Prompt-cache TTL check** (CC10, shipped in Phase 1) | monthly | the measured delta; keep or change the TTL setting |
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

**Status:** mining part built in 5a (the Miner clusters failed tool calls by error class; no instruction edits yet, those are 5b). **Value:** high. **Effort:** M. **Source:** control-center `app/src/server/bucket/error-mining/` ([review](../research/reports/2026-10-13-control-center-review.md)). The first concrete piece of 003.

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
- **Auto-fix lane (2026-10-29 gap review):** control-center's `feedback/jobs.ts` starts a fix job for a `taken` item only in safe categories; a risky topic is overruled to the operator. Take it with CC6, as a composed task draft that waits for the operator's Start.

---

### CC7 — Capped operator memory

**Status:** idea. **Value:** medium. **Effort:** M. **Source:** control-center `app/src/server/memory.ts`, `prompts/memory/`. Also matches the Harness `operator_memory.py` (016: one capped markdown file per role, four fixed sections, versioned in a config repo, composed into every prompt).

- A **6,000-character file per role** with sections **Rules / Facts / Patterns / Inbox**.
- Dismissing a finding with "remember this" (or a chat line marked remember) **appends to the Inbox**.
- An **idle session folds the Inbox** into the other sections later.
- **Committed on every write.**
- **Measure before shipping:** CC5's lesson is that extra context can give no gain and leak earlier reviews. Judge it with 008 (shipped).

---

### 009 — Improvement lane

**Status:** idea (early slice built in 5a: the Improve page and double-confirmed prompt proposals). The first, narrow step of 003. **Added:** 2026-10-05, by the operator.

**Done looks like.**
- **Scope.** An agent may open a PR that edits **only** skills, `CLAUDE.md` and `AGENTS.md`, and the operator approves it. The orchestrator never rewrites its own code.
- **Enforcement.** The path allowlist is enforced by Core at freeze. Any other path refuses the candidate, and the agent-config gate always asks.
- **Evidence.** Proposals come from 003's signals (repeated corrections, operator edits, recurring review findings), from CC3's error mining, and cite 008 (shipped)'s eval delta when one exists.

**Salvage:** the Harness capped operator memory (CC7) is the substrate this lane edits.

**Plans:** [summary](../plans/followups/2026-10-07-followup-009-improvement-lane-summary.md).

---

### 003 — Self-improvement

**Status:** idea (early slice built in 5a: findings from Scout, the Miner and the UX reviewer, started by the operator; <!-- asks Task 6 -->the code half of "Operator friction" built as the asks check<!-- end asks Task 6 -->). **Added:** 2026-10-05, by the operator.

**The problem.** The operator wants a section where Switchboard improves its own codebase and product, using itself.

**The idea.** Switchboard is just another repo. Register `harness-app` with itself and let the same pipeline deliver its own improvements: plan gate, build, sandboxed checks, independent review, one PR, operator merges. Nothing merges without the operator. What is new is **where the work comes from**: evidence Switchboard already records, not an agent's opinion.

| Source | Signal | Example proposal |
| --- | --- | --- |
| Its own runs | Steps that ran over their usual time, retries, stalls, correction cycles, capacity waits | "Review step averages 3 correction cycles on X repo; the checklist misses Y" |
| Operator friction | Questions you answered the same way repeatedly, cancels, "take over manually", edits to plans | "You always change Z in plans; make it a planner rule" <!-- asks Task 6 -->**Code half built:** the asks check (Improve, "From what agents asked you") counts the permissions you allowed or denied, the gates and failures you ended `manual` or `cancel`, and the questions handed to you; a repeated grantable allow offers Make this grant. Edits to plans are not read yet.<!-- end asks Task 6 --> |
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
| 012 | Tool gateway, first version (`sb-tool`) | shipped; removed, see Done | M | M4S (shipped) |
| [012b](#012b--tool-gateway-the-rest) | Tool gateway, the rest (Codex, registry data, more tools, MCP adapter) | idea | M each | 012 |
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

Tool gateway items (the rest of the Code Mode CLI, response projection) are in [012b](#012b--tool-gateway-the-rest). Salvage rows that target 014 (in [016](#016--harness-salvage-the-rest)): the shell-command review gate (compare with `hook_guard.py`), the HTTP timeouts test, and the confirmed-command trust model of the Harness remote console (shape for hash-bound approvals and the replay suite).

**Plans:** [summary](../plans/followups/2026-10-07-followup-014-injection-hardening-summary.md).

---

### 012b — Tool gateway, the rest

**Status:** idea. **Size:** M each. **Added:** 2026-11-12 (012's first version shipped, see Done). **Sources:** Uber Engineering, "Designing MCP Gateway" (2026-10-01; [radar report](../research/reports/2026-10-06-symphony-and-uber-gateway.md)); OpenAI Symphony `SPEC.md` section 10.5; the [012 spec](../specs/2026-11-12-012-tool-gateway-design.md#out-of-scope-this-version).

What the first version left out:
- **Codex.** A Codex run gets no `sb-tool` (no proven pre-tool hook, agents gh C0). A dynamic Codex tool behind the same gateway, or the hook once proven.
- **Registry as Core data.** Owner, version and hash per tool, description and policy changes as approved diffs with rollback, and the registry version pinned per run in the persona snapshot (Symphony's "one session snapshot"). Today the registry is code and the policy is `tool_gateway.roles`.
- **More tools.** `gh pr diff`, and the one the operator actually uses (Sentry, logs, a read-only DB, Vercel or Slack: to choose).
- **The MCP adapter** (Uber's Omni MCP verbs) for a client that only speaks MCP; **response projection** stays later.
- **Egress.** Route agents' remaining direct reads (full-access gh) through the gateway once 036 lands, so the gateway is the only process that reaches tool backends.
- **Live check.** Confirm on a real CLI that an agent reads the denied call's message and uses the file (the E2E plays the CLI).
- **Salvage rows that target 012** (in [016](#016--harness-salvage-the-rest)): the noun-verb naming rule, per-role command cards, secrets by Keychain reference.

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
| [002c](#leftovers-from-002-and-011) | Leftovers from 002 and 011 (agent-config `@path` imports, macOS sandbox, `step_id`, suite speed, Symphony gaps, cgroup per run) | idea | S each | none |
| [019](#019--flaky-test-test_stack_kindpytest_a_crash_inside_the_findings_write_leaves_nothing) | Flaky test `test_stack_kind.py::test_a_crash_inside_the_findings_write_leaves_nothing` | idea | S | none |
| [020](#020--phase-1-leftovers) | Phase 1 leftovers (ten small fixes from the final review) | idea | S each | none |
| [021](#021--phase-2a-leftovers) | Phase 2a leftovers (small fixes from the final review) | idea | S each | none |
| [022](#022--phase-2b-leftovers) | Phase 2b leftovers (small fixes from the final review) | idea | S each | none |
| [023](#023--a-shared-tracker-base-for-linear-and-github-issues) | A shared `tracker/` base for Linear and GitHub issues | idea | M | none |
| [024](#024--phase-5a-leftovers) | Phase 5a leftovers (UX model step, restart from the page, Scout on servers, cap overshoot, Miner redaction, lost Scout spend) | idea | S each | none |
| [025](#025--phase-2e-leftovers) | Phase 2e leftovers (small fixes from the final sweep) | idea | S each | none |
| [026](#026--phase-3-leftovers) | Phase 3 leftovers (placeholder) | idea | S each | none |
| [027](#027--phase-2c-leftovers) | Phase 2c leftovers (small fixes from the final review) | idea | S each | none |

---

### Leftovers from 002 and 011

**Status:** idea. **Source:** the M4 execution record (old item 002) and the 2026-10-06 Symphony radar check (old item 011, now removed; its lifecycle items shipped in M4S, M4R and M4L).

From 002:
- **Agent-config gate gaps** (M4 final security review M8). The gate misses files that `CLAUDE.md` imports with `@path`, and edits made through a symlink that already existed at base. (Small, security-relevant; pull forward into phase 6 if it bites.)
- **macOS validation sandbox.** Best effort today: allow-default with denials. Move to a deny-default profile, or run validation in a VM or container on the Mac.
- **Validation `step_id` in `ValidationOut`.** The timeline currently infers which step a validation belongs to.
- **Suite speed.** The full suite takes 7 to 13 minutes. Consider `pytest-xdist`.

From 018 (shipped): hooks and checks have their process group killed at the end of each command, so a hook can't keep a server running. The remaining gap is an agent process that calls `setsid` and so leaves the group; closing it needs a cgroup per run.

From 011 ("Next", gaps worth adopting from OpenAI Symphony, checked against its code at commit `be10a1b`; [radar report](../research/reports/2026-10-06-symphony-and-uber-gateway.md)). The 011 verdicts: the operator-merges rule is stricter than Symphony's agent-side merge; stall handling shipped in M4R ahead of Symphony; do not copy unlimited retries with one stall signal, unsandboxed repo shell hooks, agent-side merge, or trust in the deployer for approval and sandbox policy. Open gaps, each small:
1. **Tracker reconciliation of running work (S).** Every tick, re-fetch the Linear state of every running task, and again before any restart. Stop a run whose issue was cancelled or left the active states (`SPEC.md:803-811`, `831-839`). First check whether M4L already does this.
2. **Operator-triggered config reload (S to M).** Symphony hot-reloads `WORKFLOW.md` and keeps the last good config on an error (`SPEC.md:562-578`). M4R needs a daemon restart to fix a hook. Add a reload button or command with last-known-good, keeping the rules that agents cannot change config and that an open task keeps its repo's hooks.
3. **Park on an input request (S, check first).** Symphony parks a run whose last event was an input or approval request instead of restarting it (`orchestrator.ex:608-623`). M4R has no such cause. Worth doing only if a Switchboard runtime can raise such a request that Core does not auto-deny; not checked.
4. GitHub Issues adapter reuse: shipped in Phase 2b (see Done); the shared `tracker/` base is [023](#023--a-shared-tracker-base-for-linear-and-github-issues).

Unverified: Symphony's star growth over time, and the OpenAI announcement page (it returned 403). The "500% more landed PRs" figure is a vendor claim.

---

### 016 — Harness salvage: the rest

**Status:** ready. **Added:** 2026-10-06, by the operator, during the Harness cleanup (PR #28 and after). The prompts, agent roles, review checklists and role/policy configs are 015's; this item audits everything else that was deleted. Rows that belong to reviews, builders, test selection and parallel plans are in [phase 4](#016-salvage-items-reviews-builders-and-test-selection); the merge-incident row is in [002a](#002a--pr-reviewer-bot-reviewer-fix-and-auto-merge).

**The problem.** The cleanup removed about 1,400 Harness files: the `hermes_orchestrator` Python package (279 modules and 140 SQL migrations), 494 test files and fixtures, the TypeScript control channel, the `config/` examples, the operator tools and about 320 docs. Most was Harness-only machinery. Some holds things Switchboard lacks: how to read Claude usage, how to renew logins, a job table, notifications that survive a dead daemon, reboot and drain runbooks, host-pressure admission, test selection, an eval design, and a long list of incidents with the lesson learned. Nothing was lost (it is all in git), but nobody will search 1,400 deleted files. This is the map.

**What done looks like.**
- The operator reads the **Top items** and picks. A picked item becomes its own numbered idea in the right phase (or joins 004, 007, 008 (shipped), 012b, 013 or 014) and then goes through the usual spec and plan.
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
| [557 child mix](../reference/harness/docs/token-cost/infra-557-child-mix-baseline.md); `f93f54b^:src/hermes_orchestrator/{child_mix,child_replay}.py`, `operator-tools/child-{mix,replay}.py` | Classify subagent tasks, measure the baseline, replay 15-20 real briefs per class on a cheaper model, then roll out per class | The only measured route to cheaper subagent models. Fits the persona and model choices Switchboard already has. The replay harness is also the shape of 008 (shipped) | 008 (shipped) | L | restored doc, port idea |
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
| [305 baseline](../reference/harness/docs/evals-and-baselines/infra-305-baseline.md); `f93f54b^:src/hermes_orchestrator/{baseline,baseline_scorecard}.py`, `config/baseline.example.yaml` | A controlled comparison design: tasks with fixed start commits, matched arms (native agent versus Harness) under the same model, tools, acceptance and budget, development versus held-out split with a digest that proves the held-out set did not move, config fingerprints so trials only match when identical, and an honest "insufficient evidence" under 20 deliveries | The design 008 (shipped) needs, already argued through. Take the matched-arms, held-out digest and fingerprint rules; skip the Harness fixtures | 008 (shipped) | L | restored doc, port idea |
| `f93f54b^:docs/archive/plans/2026-09-06-pr2-throughput-experiments.md`, `docs/infra-605-pr2-manifest.md`, `src/hermes_orchestrator/{rehearsal,rehearsal_cli,milestone_store}.py`, `config/rehearsals/*.yaml` | Experiment rules (one variable per trial, a 90-minute trial) and a resumable verification pipeline keyed by content-addressed phase inputs | The experiment rules help 008 (shipped). The rehearsal pipeline is specific to one customer database | 008 (shipped) | S | skip |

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
9. **A controlled eval design.** Switchboard gains 008 (shipped)'s method already argued through: matched arms, a held-out split with a digest, config fingerprints, "insufficient evidence" rules, and a replay harness for cheaper subagent models. Docs: 305, 557. Target 008 (shipped), L.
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

### 019 — Flaky test `test_stack_kind.py::test_a_crash_inside_the_findings_write_leaves_nothing`

**Status:** idea. **Size:** S. **Added:** 2026-10-13, found during the Phase 1 gate.

**The problem.** The test fails about 1 run in 3 on main (as of 2026-10-13). A flaky test hides real failures and makes every gate a coin toss.

**Done looks like.** Find the race, fix it (the code or the test, whichever is wrong), and prove 50 consecutive passes of the test.

---

### 020 — Phase 1 leftovers

**Status:** idea. **Size:** S each. **Added:** 2026-10-13, from the Phase 1 final review ("fix soon" minors). Details are in the [Phase 1 execution record](../plans/2026-10-13-switchboard-p1-execution.md).

- **`_candidates` sweep scan is unbounded.** The workspace sweep scans every closed task with a worktree value every 10 minutes.
- **An unregistered repo warns every 10 minutes.** The sweep logs a warning with no event each time.
- **Stale sudoers comment.** The M4S comment still says "24 names".
- **Callback taps don't count as "back".** The digest-after-silence only counts text messages.
- **Lease lifetime of open backlog and manual tasks.** A task that stays open keeps its port block.
- **A transient port wait burns a backlog item.** The item is marked started although the run never began.
- **Times shown without a zone label.** Report and digest times carry no zone.
- **Review Focus 2 scenario.** No E2E for a CLI cancel while the daemon is down.
- **Manual start waiting for a port block shows no note.** The operator sees nothing.
- **Stale pin kv.** `backlog.pin.<task_id>` stays behind when a pinned task stops without finishing (inert).

**Done looks like.** Each bullet is fixed or dropped with a reason, with an E2E scenario where it changes behaviour.

---

### 021 — Phase 2a leftovers

**Status:** idea. **Size:** S each. **Added:** 2026-10-14, from the Phase 2a final review. Details are in the [Phase 2a execution record](../plans/2026-10-13-switchboard-p2-execution.md).

- **Watcher:**
  - A failed merge hook (017 item 6) is logged but never retried, because the watch has already stopped.
  - A crash between creating a draft and posting its notice leaves the draft without a Start button.
  - A resent notice (after a crash) carries no buttons.
  - The "at most once" wording in `notices.py` overstates: a crash between Telegram accepting a send and stamping it can duplicate the notice.
- **Counting and notices:**
  - `OPEN_ITEM_SQL` uses `TRIM`, which strips only spaces, so a review whose body is just a newline counts as open.
  - The comments notice still fires for an empty APPROVED review, while the open count stays 0.
  - The judge's root query doesn't exclude Switchboard's own login. That is harmless today, because Switchboard posts no comments.
  - A second reply at the same head, after a finished judgement of the same comments, is never judged (a no-duplicates rule in the plan).
  - A discarded judgement still moves its markers on.
- **Robustness:**
  - `poll_due`'s catch-all counts a failure from the row as it was before the pass.
  - API "check now" on a poisoned row created before the fix returns 500.
  - "Check now" runs the GitHub reads inside the HTTP request.
  - `exists_at` and the delta's `create_draft`/`repo_for` path do blocking work on the event loop.
  - `_pushed_head` scans every `publication_ops` row on each poll.
  - `reviews_page` is capped at 200.
- **Fix delivery:**
  - The hook question doesn't warn that `restore_hooks` reverts the PR's own committed hook files.
  - The `hook_guard.py` docstring still says Claude loads project settings.
  - The kv `workflow.checkout_sha.<task>` key is never dropped.
- **Tests and fakes:**
  - `fake_gh` keeps two stores for one PR (`pr_reads` and `prs`).
  - No E2E covers: the head-kv rollback or the below-minimum memo (delta); hostile plan names or refused admission (merge-next); the job wiring and `judge_enabled`; the live judge on the `worker_cli` path.
- **Audit (`audit pr-watchers`), whose heuristics are rough:**
  - `first_page_only` also flags `/reviews` and `gh pr view --comments`.
  - `_LOOP` treats a bare `for` or `watch` as a loop.
  - `_STATE` is unanchored.
  - `stops_early` looks only at the last poll.
  - It imports private helpers from `cache_ttl`.
  - It prints an absolute path.
- **Smaller:**
  - A stack refusal on Start review writes an event per tap.
  - The snapshot runs two queries per watch.
  - The jq constant isn't tied to its endpoint.
  - `pr_checks` duplicates `_gh`.
  - The file and compare caps are flagged only by list length.

### 022 — Phase 2b leftovers

**Status:** idea. **Size:** S each. **Added:** 2026-10-14, from the Phase 2b task reviews and final review. Details are in the [Phase 2b execution record](../plans/2026-10-14-switchboard-p2b-github-issues-execution.md). The final-review fixes (brief authors, `/inbox` titles, `Fixes:#7`, opt-in dashboard link, cap floors, reconcile lead, source titles, gh env, refused-row backoff) are done and not listed.

- **Live and merge items:**
  - Run the live checklist L1 to L6 (needs `SWITCHBOARD_LIVE_GH_REPO` and CONFIRM), and check GitHub's real behaviour for `Fixes:#7`.
  - Phase 3's `eval_config` must turn `github_issues` off.
- **Intake and polling:**
  - A label added late is not re-checked; a `needs_confirmation` row is re-read on every poll.
  - The cursor can oscillate between a cut window and the 5-minute overlap while more than 200 static rows sit in it (re-reads, nothing is lost).
  - Notes are overwritten per row. All pages are fetched on a long backlog.
  - A non-`AdmissionRefused` error inside `admit_delivery` may leave an unlinked `new` row.
  - Start and deliver wait on `poll_lock` instead of answering 409 at once.
  - The refused-row backoff lives in memory and restarts at 60 s after a daemon restart.
- **Write-back:**
  - `since = created_at - 1 min` uses the local clock (a host ahead of GitHub posts a duplicate); an edited comment whose marker is no longer last is posted again after a lost answer.
  - The in-flight set is per process (two daemons on one state dir are unprotected); the CAS losing path is proven by reading, not by a test.
  - A bare 429 or 408 without retry headers counts as an op attempt; 408 and 409 are counted as certain.
  - No scenario for 410 on POST or a read failure on the sixth attempt.
  - A configured draft on a non-default base drops the "as a draft" wording; a malformed succeeded PR receipt still allows `stopped`.
- **Brief and text:**
  - `body_cap_chars` larger than `brief_cap_chars` breaks the total cap; `strip_hidden` is not idempotent; the hidden note counts dropped comments.
  - `parse_issue_ref` strips whitespace and accepts `?`, `#` and trailing-slash tails.
  - Missing table cases: a foreign marker, nested `<!--`, a fenced comment, `http:` and trailing-path refs, small caps.
  - A zero-width joiner is inserted in the prose "Switchboard: opens" (cosmetic).
- **gh layer:**
  - The status regex takes the first `HTTP nnn` anywhere in stderr (anchor it to gh's form).
  - A `TMPDIR` with a space makes every POST raise `ValueError`.
  - Negative allowlist table entries now fail for the path reason.
  - The `server_mode` scenario patches config, not a full server config; the uid-0 branch is untested.
- **Tests and tidiness:**
  - `IssuesWorld` forces `enabled=True` over a caller's False (use `setdefault`).
  - The restart test waits a real 120 s fake sleep in a subprocess.
  - The rewritten `hosts.yml` canary may not be registered in `planted`; the `labelled by <login>` reason is not in the canary list.
  - The `edit_and_close` artifact no longer shows the transfer text.
  - The validator message says `gh_config_dir` twice with nested parentheses; the `agent_title` docstring lacks the GitHub branch; config uses `Any` typing in places.
  - `publication.py` fence comment is shortened to `# P2b`; a stale "read once" comment sits above `commit_count`; `pytest` is imported mid-file in one module; fences use `# P2b Task n` style inconsistently.
  - An over-cap commit range yields `github_refs` even for Linear deliveries (fails closed, acceptable).
- A delivery with more than 1,000 commits is refused for closing words ("squash the branch") instead of being read in pieces; none is expected.

---

### 023 — A shared `tracker/` base for Linear and GitHub issues

**Status:** idea. **Size:** M. **Added:** 2026-10-14, decision D6 of the [Phase 2b plan](../plans/2026-10-14-switchboard-p2b-github-issues.md).

`sb/github_issues/` was written as a mirror of `sb/linear/` (states, journal, outbox, brief, poller) on purpose, so that neither was reshaped while the other was new. Now that both exist, the common parts can move into one `tracker/` base.

**Done looks like.**
- The parts that really match (the outbox state machine, the notice dedupe, the fenced brief and provenance checks, the cursor and backoff rules) live once, and each tracker keeps only what is its own (the API, the field names, the wording).
- Every Linear and GitHub issues scenario passes with its artifact unchanged.
- It removes code; it adds no behaviour. If a part differs for a real reason, it stays separate.

---

### 024 — Phase 5a leftovers

**Status:** idea. **Size:** S each. **Added:** 2026-10-14, from the Phase 5a build. Details are in the [Phase 5a plan](../plans/2026-10-14-switchboard-p5a-learning-loop.md); the execution record joins it when 5a merges.

- **UX reviewer's model step.** It is not switched on: the shared model call cannot take images yet, so only axe (accessibility) findings are filed. Done looks like: images go through the model call and the judge runs in the spare window.
- **Restart or dismiss from the page.** Starting again, or dismissing, an idea whose delivery failed or was cancelled works through the API, but the Improve page does not offer it yet.
- **Scout on servers.** Its network is closed until an operator sets up an allowed route out for it, and the doctor does not yet report that.
- **Weekly cap overshoot when calls overlap.** The labelling and UX calls check the cap, then await the model, then record the spend, so two calls in flight together can both pass the check and go over the week's limit by up to one call's cost. Done looks like: a reservation recorded before the call and settled after it.
- **Miner redaction gaps in shell-built commands.** The Miner redacts common secret shapes, but a secret assembled by the shell (a variable expanded at run time, a value split across quoted pieces, base64 or other encodings) can slip past the shape check. Done looks like: a canary corpus of shell-built secrets the Miner is tested against, and any gaps closed.
- **Spend lost when a Scout process dies mid-turn.** Usage is recorded at turn end, so a Scout CLI that dies mid-turn leaves that turn's spend unrecorded; a resumed Scout's SDK limit is then computed from too low a spend and is slightly high (still bounded by the 30-minute limit). Done looks like: the spend of an unfinished turn recovered from the session, or the limit kept from the original start.
- **Time-of-day tests.** Two `ChatUi.test` tests, "a group shows its sender and time once" and "older long replies fold", fail just after local midnight and pass at any other hour (found during the 5a gates; pre-existing). Done looks like: the tests pin the clock.
- **To plan next, not built:** CC6 `send_feedback` (Task 11) and the 004 job catalogue (Task 12) are the rest of 5a and are still to be planned.

---

### 025 — Phase 2e leftovers

**Status:** idea. **Size:** S each. **Added:** 2026-10-14, from the Phase 2e final sweep. Details are in the Phase 2e [plan](../plans/2026-10-14-switchboard-p2e-ui-overhaul.md) and its review notes.

- **Capacity:** the tab badge and Home's "needs you" count can differ (checks failing); `USAGE_FRESH_S` copies the server constant; Settings calls `capacityOf` twice.
- **Task page:** the PR row on the task page lacks the watch's last error; no overflow menu on the phone action bar; Cancel in the phone sheet is untested; `Sheet` reuses the `.new-sheet` class.
- **Status:** an idle manual run reads "Ready to review" where its row says "Waiting"; `StatusPill` duplicates `StatusRing` markup; `CrewRow` resolves the status twice; stage and next action are computed per task with unbatched queries (add a 200-task timing check, index `pr_watches(task_id)`).
- **Touch targets:** several component rules force 44 px on every pointer (styles.css), so the desktop is denser than it could be; the tap check covers only button, input, select and textarea.
- **Undo and flush:** a hidden-tab flush does not await the refresh before resetting. `closeTaskPath` is pinned by its path string only, not against the schema's operation.
- **Settings:** the "Same as all" check is order-sensitive. Telegram's line cannot say whether Telegram is set up, because no endpoint reports it.
- **Stack reviews:** snapshots are still read per stack task.
- **Decisions dock (Task 6):** the decision card's `via` (how it reached the dock) is not shown or tested; Chat's dock has no "run is gone" state when the run behind a decision no longer exists.
- **Settings on a phone (Task 5):** `/settings/agents` is not asserted at phone width.
- **Home loading (Task 5):** `PreloadedReads` has no stable order for two rows with equal attempt and `created_at`.
- **Task-state artifact (Task 4):** `p2e_task_page.e2e.json` echoes the spec's own constants (states, sentences), so it cannot catch a wrong sentence by itself.
- **Capacity strip (Task 7):** `CapacityStrip` has no test for its stale and no-usage lines.
- **Command palette:** the `" "` nudge filters for one render.
- **Test world:** `p2e_tasks.py` puts every account on cooldown for the server's life; a pinned `SWITCHBOARD_E2E_P2E_PORT` keeps a stale seed.
- **Status priority (Task 3):** no test pins that a pending question outranks capacity (a task waiting on you and on an account must read "Needs you").
- **rp spec:** the desktop tap-target check exempts every `a`; the tab-bar check was loosened when it was split by project (phone and desktop).
- **Flaky test:** `NewTaskSheet.test.tsx` has a `waitFor` that flaked once (Task 4).
- **Delivered tasks:** with PR watches off, a delivered task has no "PR ready" row on Home (the Ready row needs an open watch).
- **Activity (Task 8):** a Codex tool result `declined` is not counted as an error; every `run.tool` event refetches the overview, the task views, Home and the Tasks list (refetch load on a chatty run).
- **Up next:** `QueueList`'s row menu is still a `<details>`, not a real menu.
- **Home listing (final review):** a workflow task with a "finished" item can be listed under both Moving and Ready; better rule: drop that non-actionable item from Ready.
- **Focus (final review):** the Tasks list's focus marker can go stale after a failed action and later pull focus to the old row.
- **Report page:** the https-only guard on the PR link has no vitest.

---

### 026 — Phase 3 leftovers

**Status:** idea (placeholder). **Size:** S each. **Added:** 2026-10-14, from the Phase 3 build. The final review and the baseline run will add the real list.

- Evals on the server box: `eval run` refuses in server mode today (laptop mode only).
- Codex workers in evals: the Codex sandbox cannot be kept from reading the answers.
- `--parallel` is recorded but attempts still run one at a time.
- A dashboard view of eval runs and comparisons (the CLI is the only view now).
- Make the Eval delta gate blocking, after three stable A/A runs.
- Decision E1's `evals: local` repo flag (keep a private repo's set under `<db dir>/evals/sets/<alias>/`) is not built; sets live in `evals/` only.
- Decision E5's `--personas-from-live` (copy live persona rows, read-only) is not built; evals use the seeded personas. A task's `personas` key is rejected by `eval check` until this exists.
- The review judge's pair loop is uncapped: the number of judge calls grows with findings times human comments, and only `--max-usd` bounds it.
- The review replay's reviewer grant role is set by hand (a manual grant); nothing derives it from the repo's config.

---

### 027 — Phase 2c leftovers

**Status:** idea. **Size:** S each. **Added:** 2026-10-14, from the Phase 2c build and its final review. Open items:

- A helper's state changes have no live dashboard event; the task page shows them on its next refresh.
- The dashboard's Start on an `implement` proposal is covered by pytest only, with no browser flow.
- An approved `implement` delivery cannot use helpers itself (the request is refused as `nested`).
- Lent slots also count a test helper's parent and a parent whose request is still `requested`, so a few more runs than expected may start while those wait.
- `helper_children` runs one `helper_of` query per child, so the Home and Tasks scan grows with history; make it one joined query.
- Closed helper children still count toward the Tasks list's `DONE_MAX`, and the done count can differ from the shown rows for orphan helper rows.
- Task 2: the unconditional `_set_run_status_tx` in `_helper_back_tx` relies on its caller's transaction check; an outcome delivered after commit is lost if `_deliver` fails; the `RunClosed`/`CancelledError` block is duplicated in `codex.py` and `claude.py`.
- Task 3: `_helper_early` entries leak when `try_start` returns early (harmless); Codex file-change approvals are not checked against the helper rule in `_decide`; a restarted child with no session loses its brief; lent slots can be taken by an unrelated queued task.
- Task 4: `recover_tests` skips `rmtree` when `release_worktree` raises (a disk leak) and lacks the `_TASK_ID` guard; the tail and cap edge when the summary alone fills the cap; a tick cannot cancel running checks.
- Task 5: the dismiss cancel-failure path is untested; the per-proposal lock map is never pruned; a closed parent with a finished run keeps its proposal.
- Task 6: enforcement of helper budgets happens only on the daemon tick.
- Task 7: Start is covered by pytest only; no live event for helper state.

**Done looks like.** Each bullet is fixed or dropped with a reason, with an E2E scenario where it changes behaviour.

---

### 039 — Retention for chat attachments

**Status:** idea. **Size:** S. **Added:** 2026-10-16, from the chat attachments build.

Sent attachments are kept for good, like briefs (staged ones are swept after 24 hours). At 20 MB × 10 a message they can grow `worktree_root`. Done looks like: a retention setting (age or total size) that removes the files of old messages whose deliveries are closed, keeps the rows with a "removed" mark, and a doctor line showing the folder's size. Open questions: what the chat shows for a removed file, and whether a delivery still open pins its files.

### 040 — Design mockups, the next steps

**Status:** idea. **Size:** S each. **Added:** 2026-10-20, from the design mockups build.

Questions and plans now carry the mockups an agent draws under `.switchboard/mockups/` (dashboard thumbnails, Telegram photos). Left for later:
- Copy an approved plan's mockups into the build worktree's `.switchboard/mockups/`, so the Builder sees what was approved.
- Run the renderer (headless Chrome) inside the read-only network namespace as the worker user on Linux, not as the daemon user.
- A retention sweep for old snapshots in `<state dir>/mockups/` (kept indefinitely today; content-addressed, 8 MB per question at most).
- Mockups on the M1 `/q/{id}` page and in the New Task form.

## Done (removed from this plan)

- **005 Security hardening (M4S):** shipped, [PR #20](https://github.com/saksijas/harness-app/pull/20). [Design](../specs/2026-10-05-switchboard-m4s-security-design.md), [execution record](../plans/2026-10-05-switchboard-m4s-security-execution.md).
- **006 Stall recovery (M4R):** shipped, [PR #21](https://github.com/saksijas/harness-app/pull/21). [Design](../specs/2026-10-05-switchboard-m4r-stall-recovery-design.md), [execution record](../plans/2026-10-05-switchboard-m4r-stall-recovery-execution.md).
- **018 Per-worktree resource isolation:** shipped in Phase 1. Run identity env (`SB_RUN_SLUG`, `SB_WORKTREE`, `SB_REPO_ROOT`, `SB_DB_NAME`, `COMPOSE_PROJECT_NAME`) for hooks, checks and agents; a per-task port lease (`SB_PORT_BASE`, a block of 10) with a startup and periodic sweep; `workspace.copy`; `concurrency: serial`; doctor `isolation` lines and the [isolation cookbook](../reference/isolation-cookbook.md). Hooks and checks already had their process group killed; an agent process that calls `setsid` needs a cgroup and moved to [phase 7](#leftovers-from-002-and-011).
- **007 Quota scheduler (usage windows, capacity view, auto-move on a limit, provider-out notice):** shipped in Phase 1 (Phase 1 PR). [Execution record](../plans/2026-10-13-switchboard-p1-execution.md).
- **CC2 Spend spare weekly quota ("bucket list"):** shipped in Phase 1 (Phase 1 PR). A job runner and `switchboard backlog` (also `/backlog` on Telegram) start low-priority items on an account whose weekly window is open. [Execution record](../plans/2026-10-13-switchboard-p1-execution.md).
- **CC10 Prompt-cache TTL check:** shipped in Phase 1 (Phase 1 PR). `switchboard cache-ttl` and a monthly job. [Execution record](../plans/2026-10-13-switchboard-p1-execution.md).
- **001 Work report:** shipped in Phase 1 (Phase 1 PR). Per-task report and digest on Telegram, the CLI, the API and the dashboard. [Execution record](../plans/2026-10-13-switchboard-p1-execution.md).
- **011 Symphony-style lifecycle:** folded into 005, 006 and 010 (the radar check is in the [Symphony and Uber report](../research/reports/2026-10-06-symphony-and-uber-gateway.md); open gaps are in 002c).
- **017 One correct PR watcher (with CC1):** shipped in Phase 2a (Phase 2a PR). Code polls every watched PR, a tool-less Haiku judge bound to the head SHA, "Send to builder" as a fix delivery on the PR's branch, the `watch_pr` tool and a paste-in rule, and `switchboard audit pr-watchers`; a merged docs PR drafts its unbuilt plans. [Execution record](../plans/2026-10-13-switchboard-p2-execution.md).
- **CC9 Delta re-review:** shipped in Phase 2a (Phase 2a PR), off by default (`pr_watch.delta_enabled`); it creates a draft only. [Execution record](../plans/2026-10-13-switchboard-p2-execution.md).
- **010 GitHub Issues intake:** shipped in Phase 2b ([PR #63](https://github.com/saksijas/harness-app/pull/63)). A labelled issue assigned to the operator, in a repo with `github_issues: true`, becomes a delivery; the label's actor is checked (an issue labelled by someone else waits for you); the brief is fenced and hidden HTML comments are removed; Switchboard posts up to three comments (plan approved, PR opened, stopped), each exactly once; the PR body's `Closes #N` closes the issue on merge (`Refs #N` for a draft that review did not approve); and every delivery's commit messages are refused if they close any issue. [Phase 2b plan](../plans/2026-10-14-switchboard-p2b-github-issues.md). Live checks: L-P2b.

- **Phase 2e UI overhaul:** shipped (Phase 2e PR #61). Home, Tasks, Chat and Settings; every task shows its pipeline and one next action; one look in light and dark (follows the device, or Appearance in Settings); a Notice, Undo and confirm dialog in place of `window.confirm`; a capacity bar per account; a command palette that finds tasks and PRs. [Plan](../plans/2026-10-14-switchboard-p2e-ui-overhaul.md).

- **008 Private evals (with CC5):** shipped in Phase 3 (Phase 3 PR #60). Delivery evals from merged PRs with held-out tests, blind review evals with a calibrated judge, `switchboard eval check|harvest|accept|freeze|run|report|list|cite|outcomes`, no migration. The first real set and the baseline are Phase 0 item L-P3. [Plan](../plans/2026-10-14-switchboard-p3-evals.md); [HOW-IT-WORKS, Evals](../../../HOW-IT-WORKS.md#4c-evals).

- **Phase 2c Helper agents:** shipped in Phase 2c (Phase 2c PR #64). A worker tool `request_agent`; Core decides; read-only `review`, `research` and `test` helpers (the test kind runs no model) inside the parent's limits and budget; `implement` as an operator proposal with a Start tap; results fenced back; helpers on the task page, API and CLI (`switchboard helpers`). [Plan](../plans/2026-10-14-switchboard-p2c-helper-agents.md), [HOW-IT-WORKS](../../../HOW-IT-WORKS.md).

- **Orchestrator control:** shipped (orchestrator control PR). On your own message the orchestrator steers and interrupts a delivery's Planner or Builder, pauses and resumes deliveries, cancels work that has a question waiting (the question is dismissed, never answered), continues an existing branch or PR, reads any task's plan and notes, reports real step timings, and amends a delivery after approval. Plan approval and every permission, decision and failure question stay yours. [HOW-IT-WORKS](../../../HOW-IT-WORKS.md#5-questions-gates-and-the-orchestrator).

- **Phase 5a, the learning loop (stage A):** built (PR #65). The operator's bucket list, Scout and pasted ideas, the transcript Miner (the mining part of CC3), cheap labelling, the UX reviewer (axe only for now), double-confirmed prompt proposals, the spare-quota schedule with a weekly dollar cap, and the Improve page at Settings → Improve. It is the early slice of 003 and 009. [Plan](../plans/2026-10-14-switchboard-p5a-learning-loop.md). CC6 and the 004 catalogue are still to come; leftovers are 024.

- **041 Any repo, no blockers:** shipped (the 041 PR). On the operator's own message the orchestrator's `add_repo` clones and registers a GitHub repo the daemon's login can push to (push rights checked first, `validation: {commands: []}`, `linear_team` on a new entry only, audited with the message); `deliver_linear_issue(repo=)` delivers an issue of an unmapped team in the repo the issue or the message names; `auto_approve_plan` (off by default, per repo, inherited from switchboard.yaml) approves the plan gate without a question; and with `require_own_label: false` the Linear poller also takes assigned issues with no label. The sandbox switch shipped as full-access mode (#104). [HOW-IT-WORKS](../../../HOW-IT-WORKS.md).

- **047 Jam:** shipped (PRs #139–#142). Jam is an open chat with a fresh, read-only agent about one repo. Stored jams sit in a sidebar, and the chat always opens on a clean new-jam screen. Clicking a stored jam resumes its stored session, or starts a fresh one seeded with a summary. Spec, Note and Roadmap item drafts are revised by chatting. Core publishes a draft as a PR after a secrets scan, or sends it to the orchestrator as a task. [Spec](../specs/2026-11-03-jam-design.md), [plan](../plans/2026-11-03-jam-plan.md), [execution record](../plans/2026-11-03-jam-execution.md).
- **051 Orchestrator chat sessions:** shipped (PRs #145, #146). Chat has a New session button and past sessions in a sidebar (the shared `SessionSidebar`). A past session resumes, or starts a fresh session seeded with a summary. Telegram `/new` works, and old messages are filed under "Before sessions". [Spec](../specs/2026-11-03-051-orchestrator-chat-sessions-design.md), [plan](../plans/2026-11-03-051-plan.md), [execution record](../plans/2026-11-03-051-execution.md).
- **Nav reorganization:** shipped (PR #147). The rail is Home (Needs you, Activity), Agents (Tasks, Sessions, Worktrees, Issues), Chat, Jam and Settings; old links redirect.
- **048 Agents tab and terminal look:** shipped (PRs #149–#151). The agent registry covers runs plus orchestrator turns, the judge, the labeller and asks. The All agents tab has an agent view with Ask (the agent is not interrupted) and Steer. The terminal look is on desktop and the hybrid look on phones, with a setting. [Spec](../specs/2026-11-03-048-050-agents-and-task-recovery-design.md), [plan](../plans/2026-11-03-048-plan.md), [execution record](../plans/2026-11-03-048-execution.md).
- **050 Every task explains itself; Retry, Resume, Start over:** shipped (PRs #152–#154). A situation card is built from Core data: doing now, done so far, why it stopped (the failing command and exit code), and Explain. Retry respawns a failed agent; Resume continues a stopped run; Start over makes a new attempt from fresh main, with the plan kept or replanned and the old PR closed. All three are also orchestrator tools, and `stop(by=)` records who stopped a run. [Plan](../plans/2026-11-03-050-plan.md), [execution record](../plans/2026-11-03-050-execution.md).
- **049 Install an MCP server from chat:** shipped (PRs #156–#160). It installs from a URL, a command, a snippet or a package, turning `npx` and `uvx` lines into pinned packages. An approve card takes the secrets as password fields; Core probes the server, pins it and loads it for the orchestrator, jams or builders. It also has `remove_mcp`, a doctor check and a Settings card. [Plan](../plans/2026-11-03-049-plan.md), [execution record](../plans/2026-11-03-049-execution.md).
- **028 Failures classified against the base commit:** shipped (PR #161). A failed check is re-run at the base commit and classed as a regression, inherited, flaky, a broken command or unclassified. Only regressions read as failures to fix; the operator is told once about inherited failures and broken commands. [Spec](../specs/2026-11-03-028-failure-classes-design.md), [execution record](../plans/2026-11-03-028-execution.md).
- **030 Context hand-off before auto-compact:** shipped (PR #162). At 60% context use the builder commits, writes a resume note and ends its turn; it then continues in a new run with a fresh session, recorded as a `rotate:context` stop. It works for Claude and for Codex's main thread. [Spec](../specs/2026-11-03-030-context-handoff-design.md), [execution record](../plans/2026-11-03-030-execution.md).
- **053 Look specs green:** shipped (PR #163, plus #164 for two vitest failures). The Look specs went from 33 failures to 0 and pass in any order. It fixed 8 product bugs: keyboard access to scrollable tables, heading levels, diff line numbers, messages to old runs, a confirm dialog answering on an outside click, the Details panel overflow, Chat on a phone, and the issues cache.
- **083 UI refactor: fast pages, the Jo look, enforced UI rules:** shipped (#235, follow-up #238). The slow reads were fixed (worktree cards only for worktrees on disk, snapshot reads with `as_of`, the batched scorecard). The bundle went from one 912 KB file to a 172 KB entry chunk. The platform Jo tokens and the `ui/` kit are applied on every page. Enforcement: `.claude/rules`, an after-edit hook, Stylelint that blocks the build, and 32 deterministic baselines with axe. [Plan](../plans/2026-11-11-083-jo-look-plan.md).
- **080 Review post-filter and a second pass:** shipped (off by default; `pr-review.yaml` `postfilter`, `review.postfilter`). Nits and duplicates dropped and path-less findings anchored on the 077 PR reviewer (before its verifiers) and on CC4's task review; CC4's forced third pass also asks a code change with no findings for its 3 most likely defects. The gap table against 077 and CC4 is in the [spec](../specs/2026-11-12-080-review-postfilter-design.md); 077's same-session pass waits on session resume.
- **081 CI watcher with saved failure logs and CircleCI holds:** shipped (off by default; `pr_watch.ci.enabled`, per repo `ci.ignore_checks` and `ci.approve_holds`). A CI table on the task page per check, the failing step's log saved redacted and capped per check, `ci_watching` / `ci_fixing` / `ci_green` with Poll now and Re-watch, and listed CircleCI holds approved head-guarded. The what-exists table against 017, 028 and 071 is in the [spec](../specs/2026-11-12-081-ci-watcher-design.md).
- **079 Reviewer wiki, stage 1:** shipped (off by default; `pr-review.yaml` `wiki`, `switchboard.yaml` `wiki.builder`). Dated, sourced fact pages in `<state>/pr-review/data/wiki` (its own git repository); up to 5 pages (4,000 characters) picked per PR by paths, keywords and named entities, fenced into the 077 reviewer's and composed build agents' prompts from the committed HEAD only; `switchboard wiki commit` runs eight code checks and commits or stashes the change. [Spec](../specs/2026-11-12-079-reviewer-wiki-design.md). Upkeep, lint and the tab are 079b.
- **082 Ticket judge and launch guard:** shipped (the 082 PR). Off by default (`linear.ticket_judge`): before a pasted or chat task starts, keyword overlap finds up to 6 open tickets of the repo's Linear team from the last 60 days and a tool-less judge decides; at confidence 0.7 or more an available ticket is reused, otherwise one is created (unassigned, unlabelled); Linear down starts the task without one. The New task form's Check Linear previews the choice. The launch guard (on) re-checks a target branch inside the admission transaction and, just before a run's row, refuses a second open task on the same branch. [Spec](../specs/2026-11-12-082-ticket-judge-design.md), [plan](../plans/2026-11-12-082-ticket-judge.md).
- **012 Tool gateway, first version:** shipped (off by default; `tool_gateway.enabled`, every tool disabled until listed per role in `tool_gateway.roles`). Claude agents call `sb-tool list | search | call` in Bash; the run's permission callback hands the line to Core (the agents-push channel, no socket), which runs `linear.issue`, `gh.pr.view` or `docs.search` with its own credentials, writes the capped, redacted, fenced result to `.switchboard/tools/` and answers with the path. Argv only with per-tool allowlists, a per-run rate limit, structured errors, and an audit line per call on the run and the task. [Spec](../specs/2026-11-12-012-tool-gateway-design.md), [plan](../plans/2026-11-12-012-tool-gateway.md). The rest is [012b](#012b--tool-gateway-the-rest).
- **086 Operator UX, the behaviour half of the UI research:** shipped (the 086 PR). The plan gate is a document with a sticky Approve / Request changes / Stop bar (Approve arms after the end was read); one `PermissionPrompt` from Core's card (Deny, Allow once, Always behind More options, `destructive` marking); a Changes page with unified and split diffs and files outside the approved plan flagged (`compose/plan_scope.py`); phone tabs Inbox, Runs, New, Activity, More and the same rail; spend bars against caps; a notification monitor with a dashboard banner and Send a test (migration 51); behind default-off flags, a Telegram Merge button and Always behind More…; web push as a pointer, off unless `push:` and the VAPID key are set. [Design](../specs/2026-11-12-086-operator-ux-design.md), [plan](../plans/2026-11-12-086-operator-ux.md). The follow-ups are [above](#086-follow-ups--what-the-operator-ux-left-out).
- **087 Doc pages:** shipped (the 087 PR). A plan asked for approval or a jam output published gets a briefing, a tabbed spec page, an engineering review and a questions brief, once per doc version. A seeded Diagrammer persona writes each as `switchboard.doc_page/1` JSON in one tool-less call; Core checks it, renders it with autoescaped templates, draws Mermaid to SVG in a fenced headless Chrome, sanitises the page and serves it with no script (migration 52). The questions brief passes a leak scan (hard findings hold it back; soft ones get a banner and export refuses it). `/app/docs/<doc id>` shows the pages and their states; `switchboard doc-pages export` writes a checked page for Claude Code to publish. Off by default, opt-in per repo, capped by day and by version. [Design](../specs/2026-11-12-087-doc-pages-design.md), [plan](../plans/2026-11-12-087-doc-pages.md). The follow-ups are [above](#087-follow-ups--what-doc-pages-left-out).
