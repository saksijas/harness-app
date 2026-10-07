# 010 — GitHub Issues intake

**Status:** idea.
**Added:** 2026-10-05, by the operator ("same path as Linear, so Symphony doesn't own that surface").

## Done looks like

- **Intake.** A `GitHubIssuesSource` behind M4's `IntakeSource` seam, mirroring M4L:
  - label plus assignee pickup, with label provenance checked from the issue timeline
  - needs-confirmation for issues labelled by someone else
  - a fenced brief and a Switchboard-made title for agents
- **Write-back.** A journaled outbox for comments, a "PR opened" link and closing via the PR. Magic-word breaking is applied to other issues.
- **Token on the host.** The gh token stays on the host and agents never hold it, as today.
- **Reuse.** Uses M4L's poller, outbox and E2E patterns.

**Draft design and plan (agent-written, not reviewed):** [plans/followups/2026-10-07-followup-010-github-issues-intake-draft.md](../plans/followups/2026-10-07-followup-010-github-issues-intake-draft.md)
