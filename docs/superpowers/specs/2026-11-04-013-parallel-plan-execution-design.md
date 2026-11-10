# 013 Parallel plan execution

**Date:** 2026-11-04. **Roadmap:** 013. **Operator:** "don't wait on me". **Base:** `revlearn/s1` (PR #180, top of the #175–#180 stack). **Migration:** 43.

## Problem

013's rule, learned building M4 to M4S: run independent work in parallel wherever the dependencies allow. Every unblocked task runs at once, a task starts as soon as its own dependencies merge, checks are light per agent, and the controller gates.

In Switchboard today a composed task (031) builds a plan one step at a time: the orchestrator spawns a builder, waits, wakes, reviews, pushes, opens a PR, spawns the next builder. Each of those steps is an orchestrator wake (057 measured about $1.89 each), and nothing runs in parallel unless the orchestrator chooses to. The 2026-10-07 draft (parent and child deliveries, an integration branch, Core merging with `merge-tree`, wave gates, wave reviews) was written for the Deliver workflow, which 031 replaced. This spec fits 013 to today's design: composed tasks, stacked PRs (#131), crew WIP caps (052), wake cost (057), reviewer fallback (038), capacity and Spend (056).

## Decisions

**D1. The plan declares its tasks.** A composed plan may contain one fenced block with the info string `switchboard-tasks`. Its body is a YAML list; each item has `key` (`[A-Za-z0-9_-]{1,32}`, unique), `title` (at most 120 characters), `brief` (what the builder is told, at most 6000 characters) and `depends_on` (a list of keys, default empty). Core parses it when `request_plan_approval` records the plan, and refuses the request (the orchestrator sees why) when the block is malformed, names an unknown key, has a cycle, has more than 12 tasks or more than one block. **A plan without the block runs exactly as today.** Readiness is derived from the edges every time (Harness 280: never a stored `ready` flag).

**D2. One stack, one base per task.** A task with several dependencies stacks on the one that has all the others below it; the plan is refused when no such dependency exists ("a task stacks on one branch: its other dependencies must be below that one"). So the graph is a tree of branches and every task has exactly one base. *Cut:* merging two branches for a task; that is a fix-up the operator or orchestrator does by hand.

**D3. Core runs ready tasks itself.** Once the plan is approved (by the operator, or `auto_approve_plan`), Core's plan runner starts every ready task: a `build` agent on Claude (the existing `spawn`, with all of 031's guards, ceiling and capacity) whose brief is the task's brief with a short Core header, and whose checkout is its base:
- no dependency: the approved plan commit (the plan file sits on the default branch's history, so every branch contains it and the publish gate's plan check holds);
- otherwise: the dependency's pushed tip.

Starts are bounded by, in order: `compose.max_parallel_builders` (default **2**, 1..4, a 054 knob), the free run slots (`max_concurrent_runs`, 054's knob, minus active runs) and an account Claude can run on now (`capacity.select_account`), and, when crew is on, crew's gate for a builder (`crew check`, 052's WIP caps; a crew refusal starts nothing). When nothing can start, the task's notebook gets **one** Core line saying why (repeated only when the reason changes). The runner re-checks on every agent end, approval and merge, and on the daemon's 10 s tick.

**D4. Built means pushed and opened.** When a plan builder ends a turn, Core treats the task as built: it pushes the agent's branch to `sb/<task>-<key>` (the existing `push_composed`, so the floor holds: the secrets scan, fast-forward only, the CI question) and opens its PR (`open_pr` with `branch` and `base`: the dependency's `sb/<task>-<key>`, or the default branch). The PR is watched at once. *Change to stacked PRs:* `open_pr` for a plan task may base on any PR head of the task's stack (a tree), not only the top; the orchestrator's own `open_pr` keeps the linear rule.

**D5. Approval starts the dependents.** A task is approved when the PR watcher sees an `APPROVED` review on its PR, or the PR merges. Core then starts the tasks that depended on it, on its pushed tip.

**D6. A squash merge restacks.** When a task's PR merges and its head is not an ancestor of the default branch (a squash or rebase merge), each dependent that has **not been pushed yet** is restacked by Core before its push: `git rebase --onto <default tip> <old base> <branch>` in the dependent's own worktree, replaying only the branch's own commits. A dependent that has not started yet starts from the default tip instead. A rebase that conflicts is aborted, the task is marked failed and the orchestrator is woken. *Cut:* a dependent already pushed is never force-pushed (Core's floor: no force-push); stacked PRs' existing retarget moves its PR to the default branch (now for every PR on that head, not just the next one) and the notice carries the exact `--onto` command.

The publish gate learns one thing for this: a commit whose history contains the default-branch tip a plan task was restacked onto, where that tip holds the approved plan file byte for byte, passes as if it contained the plan commit (the plan reached the default branch through a squash).

**D7. No per-task orchestrator wakes (057).** Plan builders are not counted by `wait_for` conditions or Core's end-of-turn wait, and their idles and ends do not check the task's wait. The orchestrator is woken only for:
- the plan approval itself (the operator's answer; its line says Core runs the N tasks);
- a failure: an agent failure (as today), a refused or asked push, a refused PR, a restack conflict (`compose.plan_task_failed`);
- the end: every plan task approved or merged (`compose.plan_done`, listing the PRs in stack order for `finish`).
While the plan runs and nothing else is busy, Core arms no wait and raises no idle question. `finish` skips the verification of a plan task's PR that already merged.

**D8. Shown and measured.** `GET /api/tasks/{id}/plan-tasks` (the composed task's id or one of its agents') returns the tasks with their state, dependencies, agent, branch and PR, and the run's numbers. The task page and the agent page show it as a small list (indented by depth, a state chip each). Spend gains `plans` and the Scorecard `plan_wall_min`, `plan_serial_min` and `plan_tokens_per_pr` for the day:
- wall-clock: first start to the last task approved or merged;
- serial: the sum of each task's build time (start to built), what one builder at a time would have taken (an estimate, labelled so);
- tokens per merged PR: the plan builders' counted tokens over the plan's merged PRs.

## States

`pending` → `building` (agent spawned) → `built` (pushed, PR open) → `approved` → `merged`; any → `failed`. A failed task stops its dependents (they stay `pending`); the orchestrator decides (respawn by hand, re-plan or finish).

## Not in v1

Integration branches and Core merges (the stack replaces them), wave gates and wave reviews, as-built notes, a review agent per task (the PR's own review: crew or the operator), Codex builders, re-planning a running plan (a new plan request is refused while any task has started), force-pushing a restack.

## Ties

031 (spawn, publish gate, finish), stacked PRs (tree bases, retarget), 052 (crew gate), 054 (knob), 057 (no wakes), 038 (unchanged: no review agents here), 056 (Spend), 054 Scorecard.
