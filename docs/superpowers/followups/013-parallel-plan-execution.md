# 013 — Parallel plan execution: Switchboard runs a whole plan the way its own milestones were built

**Status:** ready
**Added:** 2026-10-05, by the operator ("save that rule even in the platform that we are building").

## The rule (learned building M4–M4S)

Run independent work in parallel wherever the dependencies allow:
- **Tasks:** every unblocked task runs at once, each in its own worktree. One integrator merges.
- **Dependencies:** a task starts as soon as *its own* dependencies merge, not when the whole wave finishes.
- **Milestones:** the next milestone's early tasks start on the current integration branch, and the earlier milestone is merged in as it lands.
- **Reviews:** a read-only review of merged work overlaps the next wave's build.
- **Checks:**
  - **Light per task:** each task runs its own tests, the touched suites and E2E.
  - **Full suite once per wave:** the integrator runs it, as the gate.
  - Per-task full suites, run at the same time on one machine, were the biggest slowdown (8–13 min each, seven at once).
- **Merges:** shared-file edits are fenced so merges are mechanical. An appended-block conflict keeps both blocks. As-built notes after every merge tell later tasks the real interfaces.

**The evidence** is in the ledger and the execution records:
- M4b overlapping M4L saved about 3h.
- Starting tasks on their own dependencies saved 30–60 min per wave.
- Waiting between milestones and running per-agent full suites cost hours.

## In Switchboard

Today a delivery is one task: plan → build → checks → review → PR. Big work is still a series of separate deliveries the operator starts by hand.

**Done looks like:**
1. **A plan with tasks.** An approved plan can declare tasks, each with its dependencies and the files it owns. The planner writes this. The operator approves it at the plan gate, with the dependency graph shown on the phone.
2. **An integration branch** per plan. Core owns it. Each task is a child delivery on its own worktree, branched from the integration branch once its dependencies have merged.
3. **Parallel scheduling within capacity.** Core starts every unblocked task, up to the account and run limits (M3c capacity, and later quota follow-up 007).
4. **Light checks per task, full gate per wave.**
   - Each task's validation runs only the repo's "task" checks.
   - When a wave's tasks have merged, Core runs the repo's full "gate" checks on the integration branch.
   - A failed gate stops new starts and asks the operator.
5. **Core merges, with deterministic rules.** Core merges each reviewed task into the integration branch. A non-trivial conflict becomes a fix-up task for a builder, or a question to the operator. An LLM never resolves a conflict silently.
6. **As-built notes:** Core records each merged task's summary, interfaces and changed files, and every dependent task's prompt includes them (fenced).
7. **Overlapping reviews:** a read-only review of the merged wave runs while the next wave builds.
8. **One PR at the end:** the integration branch, reviewed as a whole, published as exactly one PR (M4's rule). Stacked PRs per milestone are an option.
9. **Work report (follow-up 001):** waves, timings, merges, gates and stalls on the phone.

## Ties to other follow-ups

- **M4R stall recovery:** per-task stall handling applies unchanged.
- **005 / M4S:** each task keeps its role isolation and egress.
- **007 quota:** decides how wide a wave can go.
- **008 evals:** measure whether parallel plans are faster without more corrections.

## Open questions

- Should the plan schema for tasks (dependencies, owned files) be a new structured section of the plan output, or a separate "task graph" output?
- Should conflicting edits to one shared file be serialised automatically?
- Should the default maximum wave width be the run limit, or lower?

**Draft plans (agent-written, not reviewed):** [plans/followups/README.md](../plans/followups/README.md)
