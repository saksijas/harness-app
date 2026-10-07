# 008 — Private evals

**Status:** idea.
**Added:** 2026-10-05, by the operator: "drop SWE-bench Verified".

## Done looks like

- **Task set.** A set of 20–50 real Switchboard tasks, taken from our own repos and history, each with an acceptance check. Each task records its brief, its repo SHA, and what counts as done.
- **One command** re-runs the set after any change to prompts, the harness, personas or runtimes. It records pass/fail, correction cycles, time and cost per task in the ledger style, and compares against the last run.
- **Results are local.** Nothing is uploaded, and live quota is spent only when the operator starts a run.
- **Gate.** Prompt and harness PRs (including 009's) cite the eval delta.

**Draft design and plan (agent-written, not reviewed):** [plans/followups/2026-10-07-followup-008-private-evals-draft.md](../plans/followups/2026-10-07-followup-008-private-evals-draft.md)
