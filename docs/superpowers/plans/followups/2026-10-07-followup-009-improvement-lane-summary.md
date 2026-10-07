<!-- Draft written by a Switchboard platform run on 2026-10-07 (planner t_88689ae8dfca, summary only: its full plan file was lost) and recovered from its workspace or run log. Not reviewed: check it against main before building. -->

# Brainstorm + plan followup 009: improvement lane

t_88689ae8dfca · done · plan

## Longest run message

The design and the implementation plan for follow-up 009 are written to **`.switchboard/plan.md`**. Nothing was committed or pushed, and no product source was changed. The file uses the format of the existing `docs/superpowers/specs` and `plans` documents and is ready for the docs PR.

**The design:**
- **The lane is a flag on a normal delivery** (a new `lane` column, migration 11). Core sets it when the delivery is admitted; agents can't change it. Plan gate, validation, review, the agent-config gate and publication work as today. I rejected a separate workflow kind (it would copy the whole delivery recipe) and sandbox-only limits (sandboxes differ by OS and runtime).
- **Core checks paths when it freezes a candidate.** Both executors use the same freeze step, so one check covers both. It reads the whole git diff; the existing file list is cut at 200 files, which would let a path slip through.
- **What the lane allows:** `CLAUDE.md`, `.claude/CLAUDE.md` and `AGENTS.md` at the root, plus `.md` files under `.claude/skills/<name>/` or `.agents/skills/<name>/`. Matching is exact-case, and only regular files count: no symlinks, executables or submodules. Switchboard's own code, prompts and persona seeds are always outside the lane, which covers "the orchestrator never rewrites its own code".
- **A path outside the lane** sends the builder back to revert it, the same way the Linear-refs check does. This uses no correction cycle; after the fix-up cap, you get a question. A git read error fails the step and never lets the candidate through.
- **The agent-config gate always asks.** Every allowed path already triggers it, and a second check fails the step if any changed path wouldn't. Only your answer counts. The gate message gets one extra "Improvement lane" line.
- **Evidence:** Core computes signals from data it already records:
  - recurring review findings
  - repeated corrections
  - your plan rejections and plan edits
  - recurring freeze fix-ups
  - denied config changes

  You (or the orchestrator, as a draft) pick signals, and Core writes the brief with the evidence. Proposing the same set twice returns the existing delivery. The PR gets an "Improvement lane" section listing the evidence, and an eval-delta field that stays "none recorded" until 008 exists.
- **How you use it:** `switchboard improve signals` on the CLI, two API routes, two orchestrator tools so it works from Telegram, and a `lane` option on `create_delivery`.

**The plan:** 10 tasks in 4 waves, estimated at 3–4 hours including a final review and fix round. End-to-end tests come first for every task. A Review Focus section names the five failure modes I think are most likely to bite.

Things I found while reading the code, which the plan already handles:
- The fix-up prompt raises an error for an unknown refusal kind, so the new `lane_paths` kind needs a fix-up text. Task 3 adds it.
- Workflow questions can only be answered by you, so the plan gate is already safe for the lane.

**Open questions for you** (all listed at the end of the file):
1. Allow nested `CLAUDE.md` and `AGENTS.md` files in subdirectories? Assumed no.
2. Allow `.claude/rules/*.md`? Assumed no.
3. Allow skill files that aren't Markdown (scripts, references)? Assumed no.
4. Count `.codex/skills` as well as `.agents/skills`? Assumed no.
5. Add a `self-improvement` PR label? Assumed no; adding a label fails if it doesn't exist in the repo.
6. Is 3 deliveries in 30 days the right threshold, and should open proposals be capped?
7. Allow lane deliveries from Linear issues? Assumed no.
8. May the orchestrator draft proposals on its own, or only when you ask? Assumed it may draft, but only starts one from your message.
9. Once 008 exists, should a lane PR be blocked without an eval delta, or only cite one when there is one? The plan does the latter.

One unrelated thing: git printed a warning that the shared repo has a `.git/info/grafts` file. Grafts change what history git shows, so it's worth checking whether that file is meant to be there.