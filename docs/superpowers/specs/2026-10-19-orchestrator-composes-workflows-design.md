# Design B: the orchestrator composes workflows

**Date:** 2026-10-19, revised 2026-10-20. **Status:** spec approved in conversation; on 2026-10-20 the operator moved B ahead of 034 (prove it live) and 035 (fast tests). It is built now, behind a switch beside Deliver, and the live week runs on B. **Roadmap:** item 031.

**Inputs:**
- [CAO review](../research/reports/2026-10-19-cao-review.md)
- [Orca review](../research/reports/2026-10-19-orca-review.md)
- [Attention and shared blocks spec](2026-10-19-pair-mode-and-attention-design.md), including its addenda

## 1. Why

**The operator's goal:** a more AI-native Switchboard.

**What it means:**
- Today, Core runs fixed workflows as state machines (Deliver), and the LLM only proposes.
- In CAO, an LLM supervisor decides the workflow, but it holds no invariants.
- Design B keeps Core's invariants and hands the *shape* of the work to the orchestrator.

**In the operator's words (2026-10-20):** "my one agent is orchestrator and navigating other agents that are building tasks". Today the operator does this by hand, with many Claude Code sessions. B makes it the product.

**The order (revised 2026-10-20):**
1. The shared blocks shipped (PR #79: the attention gate, guards, agent tools, account moves, YOLO, the Look UI).
2. The work already built or in flight lands next: task t_82c55ee3b3dd (orchestrator control over deliveries), `push_branch` and `change_config` (PR #84). B builds on them (§9).
3. B is built now, behind `compose.enabled`, beside Deliver. Deliver keeps running until B passes its gate.
4. The live week (034) runs on B, with the switch on. The fast test suite (035) follows; it no longer gates B.

"Prove before autonomy" still holds where it matters: B replaces Deliver only after the eval gate and the live week (§7).

## 2. Decisions (operator, 2026-10-19)

| # | Decision |
|---|---|
| B1 | **The one chat orchestrator** composes every task's workflow. There is no per-task supervisor. |
| B2 | On a **wake from worker events**, it may act only inside a task the operator started: spawn, message, stop, wait, finish, ask. It may not start new tasks or touch other tasks. On a **wake from the operator's message** it may do anything in §3, including starting tasks. |
| B3 | **Free composition.** There are no recipes and no Pair or Deliver code paths. |
| B4 | **Revised 2026-10-20.** The **plan approval is mandatory** before a publish the orchestrator starts on its own (any wake that is not the operator's message). Core enforces it, and the orchestrator cannot remove it. When the operator's own message asks for the publish ("push it", "open the PR"), that message is the approval for that publish. The orchestrator judges whether the message asked for it and which task it named; Core does no keyword or name check, and records the operator's exact stored message beside each such publish for audit. |
| B5 | **Task notebooks plus fresh turns** keep the context small. One task's worker text never sits next to another's. |
| B6 | Once it passes its gate (§7), B **replaces Deliver directly**. The Pair engine was dropped from the shared-blocks build. |
| B7 | **(2026-10-20) The orchestrator acts on the operator's request.** When the operator's own message asks for something (push, change config, cancel, steer, a Linear or Notion write, a permission grant), the orchestrator does it directly, with no extra tap. Connector tools load in the operator's chat and in agent (task-event) wakes (pre-flight F7, operator, 2026-10-20); a connector write or grant the orchestrator wants on its own asks the operator's Allow, and one the operator's own message asked for runs directly. Core keeps only a thin floor (§4), in Core, not in the prompt, and records the operator's message beside each act it allowed. |
| B8 | **(2026-10-20) No per-task agent cap.** Capacity, accounts and budgets bound how many agents run, as they do for every run. |
| B9 | **(2026-10-20) Reuse what is built.** `push_branch`, `change_config` and task t_82c55ee3b3dd's control pieces are consumed, never rebuilt (§9). |

## 3. Orchestrator tools (new)

**Starting and steering agents:**
- **`spawn_agent(task, brief, runtime, capability, account=None) -> agent_id`.** `capability` is one of `read`, `review`, `build` or `research`.
  - Every agent is capped by the task's ceiling: the same repo, its own worktree branch, and every Core guard (the push and gh guards, the secrets scan, the sandbox, the profiles from the shared blocks).
  - **Agents never publish.** Core publishes, through the orchestrator's `push_branch` and `open_pr` (below).
  - **Agents never ask the operator** (pre-flight F11, operator). A permission an agent lacks is denied with "ask the orchestrator"; a child's budget is the parent's; its failures wake the orchestrator, which re-briefs it, re-spawns it, or asks the operator one question for the task.
  - `research` agents get web tools and no repo writes.
- **`message_agent(agent_id, text)`** sends text to an agent. **`stop_agent(agent_id)`** stops one.
- **`wait_for(task, until, timeout)`** ends the turn. `until` is `any_idle`, `agent:<id>` or `all_idle`. Core wakes the orchestrator when the condition holds or the timeout expires.

**Approval and questions:**
- **`request_plan_approval(task, plan_ref)`** sends one interrupt through the attention gate. The operator's answer wakes the orchestrator. Core refuses any push, PR or `finish(pr)` on a task without an approved plan whose SHA matches.
- **`ask_operator(task, question, options)`** sends one interrupt per task (attention gate rules).

**Publishing (Core runs it):**
- **`push_branch(task, target_branch=None)`** (built on branch `orchestrator-push-branch`): Core pushes an agent's committed branch to the task's branch, fast-forward only, after the scans.
- **`open_pr(task, title, body, draft=False)`**: Core opens the task's PR from its pushed branch.

**Finishing:**
- **`finish(task, outcome, pr_url=None)`** ends the task. Core verifies the PR with the shared `done` verification: the PR exists, its head is the task branch, and the SHA matches.

**Tool classes:**
- Every tool above that acts is allowed on an operator wake, and runs at once (B7).
- On a worker-event wake, an acting tool is allowed only for a task the operator started (`task.started_by = operator`).
- Read tools (status, `github_read`, `linear_read`, notebook reads) are ungated, as today.

## 4. What Core keeps (invariants)

The orchestrator can never switch these off:
- the push and gh guards, the secrets scan and the sandbox;
- accounts, capacity and budgets;
- the attention gate;
- the plan approval before a publish the orchestrator starts on its own (B4);
- PR verification;
- the Rule of Two check.

**The thin floor (B7).** Even on the operator's own message, Core:
- refuses a push that the secrets scan flags;
- refuses a force-push, and any push to main or the default branch;
- refuses a config change to a CLI binary, credential, hook, root, auth or binding key, or a worker isolation key (`change_config`'s deny set);
- **asks the operator once** before a push that touches `.github/workflows` or other agent or CI configuration (the CI-path gate): one Allow/Deny question per (task, target, SHA), the same for manual and composed tasks (pre-flight F1). Allow pushes that exact commit; Deny pushes nothing.

Everything else the operator asks for runs directly. The checks above the floor (non-secret scan findings, `sb/*`-only targets) still refuse on any wake that is not the operator's message.

**Peer text:** what agents write reaches the orchestrator fenced and summarised, never as instructions.

## 5. Task notebooks

**What one holds.** Core keeps one notebook per task:
- the goal;
- the approved plan reference;
- live agents (role, runtime, account, state);
- decisions, each with a one-line reason;
- open points;
- the last 3 agent summaries (fenced).

**The size cap is 8 KB.** Older entries are folded into a one-paragraph history.

**Who writes it:**
- Core writes its own events.
- The orchestrator appends decisions through a `note(task, text)` tool. Its text is capped at 300 characters per decision.

**Wakes.** Each task wake is a fresh orchestrator turn that loads only the notebooks for the tasks involved. A chat message opens a fresh session only when it names a composed task (operator, 2026-10-20); it then loads the named tasks' notebooks plus the message and a short chat tail. Any other chat message continues the chat as today.

## 6. Running, recovery and limits

**What wakes the orchestrator:**
- the operator's message;
- a `wait_for` condition;
- an `ask_operator` or plan-approval answer;
- an invariant event: a push denied by the guard, a crash after the automatic retry, an account move, a second stall.

**What Core handles alone.** Crash auto-resume, account moves, first stalls, the secrets scan and attention all happen without the orchestrator. It sees only notebook lines.

**Limits:**
- no per-task agent cap (B8): agents beyond the free run slots or an account's `max_runs` wait in the queue;
- at most 40 orchestrator turns per task (turns caused by the operator's message do not count), after which it must call `ask_operator` or `finish`;
- `wait_for` timeouts;
- budgets as today.

A runaway task always ends as one interrupt.

**Restart.** Notebooks plus Core's run state are enough to resume. The orchestrator gets a "resume task X" wake with the notebook, never its old transcript.

## 7. Measurement and rollout

**E2E world.** A fake orchestrator brain is scripted to spawn and coordinate fake agents. The tests assert that every invariant holds whatever the brain does:
- no publish without an approved plan;
- no agent above the task's ceiling, and no agent publishing;
- no acting tool on another task from a worker wake;
- the caps;
- the restart resume.

**Rollout.** B ships behind `compose.enabled` (off by default), beside Deliver. The operator turns it on for the live week (034), which runs on B.

**Gate.** The eval set is harvested from merged PRs (at least 10 held-out tasks), frozen, and written to `switchboard/evals/set.yaml`, whose `gate_paths` cover both orchestrator prompt modules (pre-flight F24, operator). On it, B must match or beat Deliver on success rate, cost and interrupts per task. It also needs the live week on B. Then B replaces Deliver: Deliver's state machine is removed in a cleanup PR, and its prompts become reference material for the orchestrator.

## 8. Out of scope

- The Research Scout (032) and preference learning (033). They build on B's `spawn_agent`.
- Per-task scoped GitHub tokens (036), needed for B on a server.

## 9. Built elsewhere, consumed by B (2026-10-20)

**`push_branch`** (branch `orchestrator-push-branch`). Core pushes a task's committed branch to an `sb/*` branch, fast-forward only, after the secrets and exfil scans and the CI-path gate. B makes it the only push path for composed tasks.

**`change_config`** (PR #84, branch `orchestrator-config-propose`). It applies a `switchboard.yaml` change directly on an operator wake, with Core's deny set (migration 24). B uses it unchanged; `compose.*` keys are flagged as security settings.

**Task t_82c55ee3b3dd** ("Give the orchestrator real control over runs and deliveries"; branch `sb/t_82c55ee3b3dd`). It completes inside Deliver and merges before B's first wave.

| # | Ask | Under B |
|---|---|---|
| 1 | Steer or interrupt delivery step runs | Deliver-only; left alone. B's `message_agent` (queue or interrupt) and `stop_agent` replace it for composed tasks. |
| 2 | Pause and resume a delivery | Consumed: the same tools, `pause_delivery` and `resume_delivery`, accept a composed task. B adds only the composed branch (interrupt the live agents, hold wakes and spawns). |
| 3 | Cancel a task with a pending question | Consumed: `finish(cancelled)` and `close_task` use its `dismiss_question` path (`question.dismissed`). |
| 4 | Point a delivery at an existing branch or PR | Consumed: `open_task` takes the same `target` and resolves it with its `targets` module. |
| 5 | Read another task's plan and notes, cancelled tasks included | Consumed: `read_task_notes` and the notes keep. B adds its approved plan and its agents' notes to what is kept. |
| 6 | Per-step timings for ETAs | Consumed: `progress`. B adds a composed section (per-agent times). |
| 7 | Amend the brief or plan after approval | Deliver-only; left alone. Under B the operator's message reaches agents through `message_agent`, and a changed plan is a new `request_plan_approval`. |

