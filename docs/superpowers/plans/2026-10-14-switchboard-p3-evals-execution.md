# Switchboard Phase 3 (evals): execution record

This record goes with the [Phase 3 plan](2026-10-14-switchboard-p3-evals.md) and the [roadmap](../followups/README.md).
- The plan says what was meant to be built.
- This record says what was actually built, how the build ran, what the reviews and gates found, and what is still open.
- Where the plan and the code differ, this record describes the code.

Phase 3 is the measuring stick: 008 (private evals) and CC5 (review evals). It is one PR from `switchboard-p3`, based on `b2af457`, the commit that merged the plan.

## What was built

| Task | What | Size | Notes |
| --- | --- | --- | --- |
| 1 | Task set format, `eval check`, `eval freeze`/`refreeze`, `P3World` | M | Freeze records are keyed by the set's path, and only `eval freeze` creates one (R2, R3) |
| 2 | `eval harvest` / `eval accept`: candidate tasks from merged PRs | L | Its own read-only gh allowlist (R1). Outcomes are `unknown` when they can't be known (squash merges, main merged in, a head that is not an ancestor). PR authors' own comments are dropped (R7). Each PR's head is read for squash-merged repos (R26) |
| 3 | Eval mirror, headless eval instance, EvalCapture | L | The mirror is fetched by SHA, with one ref. Publish is replaced by a capture. Laptop only (R5), Claude only (R9), own port range (R11) |
| 4 | Answer policy and scoring | L | Offline sandbox. Warm at start plus the reference deps (R10, R12). Scorer files reset (R13). Download caches only, with a foreign-path guard (R16, R18). Warm outputs are an allowlist (R19). Took 4 fix rounds; see below |
| 5 | Fingerprint, ledger, `eval run` | L | Resolved-path contamination check with a literal fallback (R9). `--max-usd` is clamped statically. Crashed spend counts (R22). The checkout identifies the run (R20) |
| 6 | `eval report`, `list`, `cite`: compare two runs | M | Exact sign test, at least 10 paired tasks, no more than 20% infra, noise floor from A/A runs. Reports always show crashed spend (R24) |
| 7 | Review evals: replay, contamination, match, judge, calibration | M | The judge runs through the shared `core/model_call.py` (byte-identical to Phase 5a's). Calibration needs 60 pairs at 85% agreement (R23) |
| 8 | Prompt-digest labels on runs; review outcomes; `eval outcomes` | M | Prompt files only, plus a separate persona digest (R4) |
| 9 | Docs: HOW-IT-WORKS "Evals", the AGENTS.md review checklist, roadmap | M | The harvest shortlist, accept, baseline and A/A run are operator steps (R25, L-P3) |

## Method

- **Subagents.** Implementers ran on Sonnet, with Opus for Tasks 2–5 and 7. Every task had its own review: Opus for Tasks 2, 3, 4, 5 and 7, and Sonnet or Haiku for the rest and for scoped re-reviews. One final whole-branch review ran on Opus.
- **Parallel with other phases.** Phase 3 ran alongside 2b, 2c, 2e and 5a, each on its own integration branch, with cross-phase rulings X1–X5. Tasks 2, 3 and 8 ran in parallel, and so did Tasks 6 and 7.
- **Gate.** The controller ran the full suite (`uv run pytest -q`), the eval E2E suites three times to catch flakes, and ruff. Phase 3 changes no UI.

## Gates

| Gate | Head | Result |
| --- | --- | --- |
| All code (Tasks 1–9) | `ae4d3c2f` plus the docs | 7,070 passed, 25 skipped, 0 failed (55 min). Eval E2E green 3 times out of 3. ruff clean |
| After the final fix | see the PR | Eval E2E plus the touched suites green, ruff clean |

## What the reviews found

The task reviews caught real bugs in 8 of the 9 tasks:

- **Task 1:** the freeze could be bypassed by editing `set.yaml`.
- **Task 2:** review outcomes counted main's changes as "fixed" on squash merges and on main-merged branches.
- **Task 3:**
  - the eval and live daemons shared a port range;
  - there was no refusal in server mode;
  - in laptop mode, Codex could read the live checkout.
- **Task 4:**
  - a copied venv imported the first candidate's code, so a later score could test the wrong code (**Critical**);
  - a planted `conftest.py` or `[pytest11]` plugin could force a pass;
  - the foreign-path guard flagged system shebangs;
  - warm outputs could delete candidate source.
- **Task 5:**
  - `../`, relative and `~` paths slipped past the contamination check, and so did paths in heredocs and MCP calls;
  - `--max-usd` was unbounded per attempt and across crashes;
  - warm facts made A/A keys differ.
- **Task 7:**
  - a review attempt hung forever on any question;
  - GitHub API paths that return the PR's final diff went undetected.
- **Task 8:** the outcomes read ignored `since`.

**The final review** found no Critical issues and three Important ones, all fixed in one round:
- compare, report and cite mixed delivery and review runs, and the baseline could be a later run;
- every harvested task's title was the fence header;
- on this squash-merged repo, review recall was always n/a (R26).

## Rulings

The PR description lists every ruling with its cost if wrong. The ones that change behaviour:

- **R5:** laptop mode only.
- **R9:** Claude workers only; runs that touch forbidden paths are contaminated.
- **R13:** scorer files are reset before acceptance.
- **R16, R18, R19:** each checkout warms itself; a guard catches foreign paths; warm outputs are an allowlist.
- **R20:** the checkout identifies the run but is not part of the comparison key.
- **R22, R24:** spend is never hidden, and a capped resume finishes the run.
- **R23:** calibration needs 60 pairs at 85% agreement.
- **R25:** the baseline is an operator step.
- **R26:** review outcomes on squash-merged repos come from the PR head.

## Still open

- **Live checks (Phase 0, L-P3):**
  - harvest harness-app and accept a shortlist (a reviewer checks each brief for leaks);
  - one dev run on `main`;
  - an A/A rerun.

  Done when a baseline exists and `eval report` on the A/A pair reads "no clear change". Add the baseline and its noise floor to this record.
- **Deferred minors** are collected in roadmap item 026.
- **Merge notes for the other phases:**
  - **2b:** add the GitHub issues off-switch to `eval_config` (R6).
  - **2c:** turn helpers off in eval runs so results stay deterministic.
