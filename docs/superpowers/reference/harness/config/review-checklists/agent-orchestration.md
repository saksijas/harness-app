# agent-orchestration review checklist

INFRA-541. Read before critique (Builder) or verdict (Reviewer). The
Reviewer appends one line under "Recurring classes" when a correction
reveals a new recurring class; keep this file at or under ~40 lines by
folding a new line into an existing bullet where it genuinely fits.

## Recurring classes

- Merged onto the CURRENT origin/main, with every conflicted doc/file
  actually reconciled hunk-by-hunk (docs/infra-400-diagnosis.md is a
  frequent repeat offender) rather than one side dropped wholesale.
- A rename or wording change (a role name, a spelling, a table/field
  name) is applied everywhere it appears, including tests and comments
  — grep the whole tree for the old spelling before resubmitting.
- New durable state (a table, a new status) is added only when nothing
  existing already derives the same signal; prefer deriving from an
  existing read/field over adding one.
- A new failure/refusal path reuses an EXISTING typed helper or
  mechanism (continuation/ceiling helpers, the held-mechanism, the
  holder_disposition_hint classifier) instead of a parallel one-off.
- A refusal's recovery/clearing detail names a command that actually
  clears that exact cause, kept in sync when the real recovery changes.
- Duplicate parallel logic (two predicates, two validation paths for
  launch vs retry) is collapsed to one shared check/helper.
- A write that must stay atomic with a sibling write (rebinding a
  group, writing engineVersion) happens in the SAME transaction, not a
  following one.
- Tests are updated in the same candidate as the behavior/rename they
  cover, not left asserting the old wording.
- Does this change a lifecycle state, refusal or command? Update the
  lifecycle doc (docs/work-lifecycle.md, docs/seat-lifecycle.md, or the
  generated docs/reference/*.md via
  `python -m hermes_orchestrator.reference_docs --write`).
