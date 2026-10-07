# 003 — Self-improvement: Switchboard improves its own code and product

**Status:** idea
**Added:** 2026-10-05, by the operator

## The problem (operator's words, condensed)

The operator wants a section where Switchboard improves its own codebase and product, using itself.

## The idea

Switchboard is just another repo. Register `harness-app` with itself and let the same
pipeline deliver its own improvements: plan gate, build, sandboxed checks, independent
review, one PR, operator merges. Nothing merges without the operator.

What's new is mostly **where the work comes from**. Improvement ideas are generated from
evidence Switchboard already records, not from an agent's opinion:

| Source | Signal | Example proposal |
| --- | --- | --- |
| Its own runs | Steps that ran over their usual time, retries, stalls, correction cycles, capacity waits | "Review step averages 3 correction cycles on X repo; the checklist misses Y" |
| Operator friction | Questions you answered the same way repeatedly, cancels, "take over manually", edits to plans | "You always change Z in plans; make it a planner rule" |
| Failures | Invariant breaks, internal failures, flaky tests, recovered crashes | "Recovery path P fired 4 times this week" |
| Reviews | Recurring finding classes in the final reviews (the execution records list them) | "3 of 4 milestones had a sandbox finding; add a standing check" |
| Research radar | Trends from the research instructions (see `../research/`) | "Tool T is now the common way to do U" |
| Follow-ups backlog | Items in this directory | — |

## What done looks like

1. **Improvement inbox.** A weekly (or on-demand) "improvement pass" reads the signals above. It writes at most N proposals, each with:
   - the evidence (linked rows and counts)
   - the expected gain
   - a size estimate
   - the risk

   Proposals land in the dashboard and as `followups/NNN-*.md` drafts. Nothing starts on its own.
2. **One tap to deliver.** Approving a proposal creates a normal delivery against Switchboard's own repo, with the usual plan gate. Security-sensitive areas need an extra explicit confirmation: sandbox, git pin, auth, publication, the agent-config gate.
3. **Self-hosting guard rails.**
   - A self-delivery never runs on the instance it's changing. It builds on a branch, the operator merges, and the operator redeploys.
   - The daemon's own config, sudoers and deploy files are always behind the agent-config gate.
   - Self-PRs are labelled `self-improvement`.
4. **Close the loop.** After a shipped improvement, the next pass checks whether the signal actually moved, for example fewer correction cycles. It records that in the ledger.

## Open questions

- Should the pass run on a schedule or only on request?
- Should proposals be capped per week?
- Which areas need the extra confirmation beyond the plan gate? The list above is a first cut.
- Should it use a dedicated reviewer persona for self-PRs, for example a stricter checklist?

## Related

- 001: the work report and stall detector, which produce much of the evidence
- 004: self-review and maintenance
- `../research/`: outside trends

**Draft design and plan (agent-written, not reviewed):** [plans/followups/2026-10-07-followup-003-self-improvement-draft.md](../plans/followups/2026-10-07-followup-003-self-improvement-draft.md)
