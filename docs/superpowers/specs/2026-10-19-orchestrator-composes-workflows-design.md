# Design B: the orchestrator composes workflows

**Date:** 2026-10-19. **Status:** spec approved in conversation; implementation waits for roadmap 034 (prove it live) and 035 (fast tests). **Roadmap:** item 031.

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

**The order is the operator's rule** ("prove before autonomy"):
1. The shared blocks ship first (the attention gate, guards, agent tools, account moves, YOLO, the Look UI).
2. A live week on Deliver follows (034), along with a fast test suite (035).
3. Only then is B built.

## 2. Decisions (operator, 2026-10-19)

| # | Decision |
|---|---|
| B1 | **The one chat orchestrator** composes every task's workflow. There is no per-task supervisor. |
| B2 | On a **wake from worker events**, it may act only inside a task the operator started: spawn, message, stop, wait, finish, ask. It may not start new tasks or touch other tasks. On a **wake from the operator's message** it may do anything in §3, including starting tasks. |
| B3 | **Free composition.** There are no recipes and no Pair or Deliver code paths. |
| B4 | The **plan approval is mandatory** before anything that publishes. Core enforces it, and the orchestrator cannot remove it. |
| B5 | **Task notebooks plus fresh turns** keep the context small. One task's worker text never sits next to another's. |
| B6 | Once it passes its gate (§7), B **replaces Deliver directly**. The Pair engine was dropped from the shared-blocks build. |

## 3. Orchestrator tools (new)

**Starting and steering agents:**
- **`spawn_agent(task, brief, runtime, capability, account=None) -> agent_id`.** `capability` is one of `read`, `review`, `build` or `research`.
  - Every agent is capped by the task's ceiling: the same repo, the same `sb/<task>-*` branch, and every Core guard (the push and gh guards, the secrets scan, the sandbox, the profiles from the shared blocks).
  - `research` agents get web tools and no repo writes.
- **`message_agent(agent_id, text)`** sends text to an agent. **`stop_agent(agent_id)`** stops one.
- **`wait_for(task, until, timeout)`** ends the turn. `until` is `any_idle`, `agent:<id>` or `all_idle`. Core wakes the orchestrator when the condition holds or the timeout expires.

**Approval and questions:**
- **`request_plan_approval(task, plan_ref)`** sends one interrupt through the attention gate. The operator's answer wakes the orchestrator. Core refuses any push, PR or `finish(pr)` on a task without an approved plan whose SHA matches.
- **`ask_operator(task, question, options)`** sends one interrupt per task (attention gate rules).

**Finishing:**
- **`finish(task, outcome, pr_url=None)`** ends the task. Core verifies the PR with the shared `done` verification: the PR exists, its head is the task branch, and the SHA matches.

**Tool classes:**
- Every tool above that acts is allowed on an operator wake.
- On a worker-event wake, an acting tool is allowed only for a task the operator started (`task.started_by = operator`).
- Read tools (status, `github_read`, `linear_read`, notebook reads) are ungated, as today.

## 4. What Core keeps (invariants)

The orchestrator can never switch these off:
- the push and gh guards, the secrets scan and the sandbox;
- accounts, capacity and budgets;
- the attention gate;
- the plan approval before publishing;
- PR verification;
- the Rule of Two check.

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

**Wakes.** Each wake is a fresh orchestrator turn that loads only the notebooks for the tasks involved, plus the operator's message. There is no long-lived transcript.

## 6. Running, recovery and limits

**What wakes the orchestrator:**
- the operator's message;
- a `wait_for` condition;
- an `ask_operator` or plan-approval answer;
- an invariant event: a push denied by the guard, a crash after the automatic retry, an account move, a second stall.

**What Core handles alone.** Crash auto-resume, account moves, first stalls, the secrets scan and attention all happen without the orchestrator. It sees only notebook lines.

**Limits:**
- at most 4 live agents per task;
- at most 40 orchestrator turns per task, after which it must call `ask_operator` or `finish`;
- `wait_for` timeouts;
- budgets as today.

A runaway task always ends as one interrupt.

**Restart.** Notebooks plus Core's run state are enough to resume. The orchestrator gets a "resume task X" wake with the notebook, never its old transcript.

## 7. Measurement and rollout

**E2E world.** A fake orchestrator brain is scripted to spawn and coordinate fake agents. The tests assert that every invariant holds whatever the brain does:
- no publish without an approved plan;
- no agent above the task's ceiling;
- no acting tool on another task from a worker wake;
- the caps;
- the restart resume.

**Gate.** On the Phase 3 eval set, B must match or beat Deliver on success rate, cost and interrupts per task. It also needs a week of real use. Then B replaces Deliver: Deliver's state machine is removed in a cleanup PR, and its prompts become reference material for the orchestrator.

## 8. Out of scope

- The Research Scout (032) and preference learning (033). They build on B's `spawn_agent`.
- Per-task scoped GitHub tokens (036), needed for B on a server.
