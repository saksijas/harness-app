# pr2-reboot review checklist

INFRA-541. Read before critique (Builder) or verdict (Reviewer). The
Reviewer appends one line under "Recurring classes" when a correction
reveals a new recurring class; keep this file at or under ~40 lines by
folding a new line into an existing bullet where it genuinely fits.

## Recurring classes

- Rebased/merged onto the CURRENT integration head (origin/polysizer-
  refactor-2), not a stale one; every file the merge/rebase touches is
  actually reconciled, not just re-added — re-run the rehearsal after.
- A merged PR's CircleCI failure is fixed before resubmission, not left
  for the next candidate to inherit.
- Two writers/paths that must agree (e.g. legacy vs native publish,
  hydration vs publish fee rules, TS vs receipt-of-record sums) share
  ONE computation path or an explicit named-change proof, never two
  independently maintained copies that can drift.
- A typed refusal (KnownError-style) is raised for every distinguished
  failure case, naming the cause, not a generic error or a silent null.
- Fees/config are classified against the product state IN FORCE AT THE
  RELEVANT DATE (publication, lock, etc.), never against "whatever is
  current" unless that is the stated rule.
- A cache/derived key is invalidated on every mutation that changes its
  inputs (e.g. every lock mutation that changes population), not just
  the primary write path.
- A permission/capability gate applied on one code path (extend/apply)
  is applied identically on every equivalent path (preview/quote,
  custom/waived), never only on the "main" one.
- test:capture / the relevant bundle regeneration is run and committed
  before resubmission when the change touches sizer/receipt bundles.
- An accepted scope gap (can't reconcile now) gets a named follow-up
  issue and a release-note line, not silence.
- A rollback/inverse path (e.g. rollback publish) reuses the SAME write
  path as the forward path, not a parallel one.
