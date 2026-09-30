# Agent-centered design publication record

Date: 2026-09-12

Scope: Documentation and planning only. Runtime implementation and acceptance remain future work.

## Published project documents

- [Agent-centered Harness contract v2](https://linear.app/jo-solutions/document/agent-centered-harness-contract-v2-d9cf9252117b)
- [Migration and open-work plan](https://linear.app/jo-solutions/document/agent-centered-harness-migration-and-open-work-plan-609ef79f1486)
- [Implementation refactoring audit](https://linear.app/jo-solutions/document/harness-implementation-refactoring-audit-c361e5bb11d8)

The [project](https://linear.app/jo-solutions/project/agent-orchestration-122a2fd8fb31) and
[initiative](https://linear.app/jo-solutions/initiative/harness-architecture-d5493a438b45) link to
these documents and identify v2 as the target for future work. The initiative's old plan is
retained under an explicit historical heading.

All 28 open issue descriptions received the scope and acceptance directives in the
[alignment payload](2026-09-12-linear-plan-alignment.json). Read-back verified every directive,
preserved prior description, title, status and assignee. No issue was created, closed, retitled
or dispatched by this change. INFRA-318/319 were created independently during the review and
were included before publication.

Linear automatically renders issue references as links and may add related-issue associations.
No existing relationship was removed. No blocking-relation mutation was requested; the new
INFRA-318 → INFRA-314 production dependency was already present on INFRA-318 before publication.

## Repository changes and limits

Source review used remote main `f8f44c9370fbbd00125047547d3d4ec37379b554` and inspected the
additional selected-runtime source at `6189f77479fb2734c07aad1305d0569e14b087a1`.
The documentation changes were authored on `codex/agent-centered-design` in an isolated
state-root worktree and were adopted into main on 2026-09-21 under INFRA-418. Publishing the
Linear plan did not itself merge or deploy them, and adopting them deploys no runtime change.

The repository contains the [new contract](../specs/2026-09-12-agent-centered-harness-contract.md),
[migration plan](2026-09-12-agent-centered-harness-migration.md),
[audit](2026-09-12-harness-implementation-refactoring-audit.md), revised active workstream plans,
and explicit supersession/navigation updates to earlier specs and indexes. Archived evidence,
the operational work-graph JSON, active Candidate checkouts and runtime source remain unchanged.

The Linear migration document embeds the revised workstream plans and exact issue directives
so it is readable without the local branch. Source-code links resolve to the inspected main
Commit; historical-document links refer to that snapshot. Future publication should regenerate
these appendices from their local sources rather than edit independent copies.

Verification includes Markdown/link/fragment validation, diff whitespace checks, complete
28-issue coverage and title checks, full normalized Linear document read-back, and preservation
checks for historical text. Runtime tests and live recovery were not performed for this
documentation-only change; the audit and plan do not claim runtime correctness or completion.
