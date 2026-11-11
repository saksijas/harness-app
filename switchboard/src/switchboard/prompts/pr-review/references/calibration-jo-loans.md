# jo-loans calibration

Updated only by merged calibration PRs (spec §7.2). The evidence for each line lives in `data/analysis/jo-loans/` and `data/fix-pairs/jo-loans/`.

The design-drift lines below come from jo-loans' written UI rules (`packages/gui/CLAUDE.md`, `docs/review/ui-patterns.md`), not from review history. A calibration window with no human design comments is not evidence to drop them; only a change to those jo-loans files is.

## False-positive patterns (do NOT report)
- House-style rules raised as findings: `||` → `??`, `as` casts, classes, component or file length.
- Tenant-leak or race claims where the caller is already scoped to the actor's lender, or where the write re-checks ownership atomically (e.g. an `updateMany` whose WHERE includes id and lender). Trace first.
- "This pattern is unique/wrong" when the codebase does it the same way nearly everywhere (e.g. un-awaited `inngest.send`). Count first.
- "This will fail typecheck" without running or reading the types.
- Date arithmetic claims (e.g. "in the future") without checking the current date.
- Praise-only comments.
- The Inngest `priority.run` string form (a CEL expression) is valid.
- Design drift on lines the diff doesn't add or change, or "this file already has palette colours" as a finding of its own.
- Layout utilities (`flex`, `gap-*`, `w-*`) on a container, read as restyling a `@jo/gui` component.
- A pattern that only CRE or Mission Control code uses, cited as precedent either way.

## Known misses (look harder)
- A field's source or meaning changed, but only some of its writers or readers moved.
- Server-side reprice, clone or regeneration using published defaults, another credit box's config, or the viewer's session instead of the offer's own saved choices.
- Spreads, fees, LLPAs or buy-downs applied twice across the sizer, save handler and snapshot.
- Lender revenue visible to borrowers or self-serve users.
- Legacy rows and old config vintages breaking a newly strict reader.
- Notifications firing on every save instead of on a state change.
- Values round-tripped through JSON or URLs arriving as strings.
- Very large PRs approved without per-seam review.
- A defect fixed at one call site while its siblings (the other send action, the other self-serve form, the other create path) keep it. Each sibling then surfaces as a new blocker in a later round.
- A notification retargeted to a new group that silently drops the subscribers who received it before.
- A new column on a shared save helper written as `?? null`, so saves that omit it erase the stored value.
- A strict schema added for one event type that breaks a shared consumer parsing the whole envelope.
- A widened value type handled by most readers but not by the external API serializer or an export.
- An "exactly one related row" fallback that fails when duplicates exist, and a picker query with no lender scope.
- An audit row with a foreign key to the entity being deleted, written after the delete, its error swallowed.
- An env gate praised as safe while production has no value behind it.
- Cross-lender writes by id flagged by another bot and left unaddressed. Re-raise them; another reviewer's flag is not a fix.
- A review approved on one head, then a design-changing push merged without another look.
- Approving a large aggregate PR with "no additional verified defect" after covering a fraction of its seams.
- A change to a shared `@jo/gui` component's look (badge or button colours, a token) reviewed as an ordinary code change and approved, when it moves every screen that uses it. Escalate it.
- New fields or toggles added to an existing card with a heading, divider, font or spacing their siblings don't have.
- A new `*-card.tsx` or empty-state component inside an app, approved because it's "built from shared primitives".
- **Pricing and sizing rules written in TypeScript instead of sizer config** (the config-not-code pass). This covers lender-name branches, per-lender defaults, and price or cash-to-close formulas added after the sizer.
  - From March to October 2026, 66 merged PRs did this and 34 of the rules are still on main. Reviews flagged 5 of them.
  - Four of those five reviews asked for a named constant, so the rule stayed in code.
  - The Configure-offer leg math (#3780, #4640) now exists in at least seven places.
- **A pricing input read from the live product (`dscrLoanProduct`) while the rest of the computation reads the pinned config.** The TableFunder buy-down (#2137 → #4629) priced 4 locked loans off the newest sheet for 201 days.
- **A parity test that pins a "MEASURED" production value that differs from the authored config.** The bug becomes the expected value.
- **An approval posted before the review's own findings.** The PR then merged with all of them unresolved (#3655).
- **A year of fixes traced to their origin.** 196 fixes merged between 2025-10-29 and 2026-10-29 were traced back to the PR that introduced each bug (the 90 earlier pairs plus 106 in the `2026-10-29` batch of `data/fix-pairs/jo-loans.jsonl`). The defective hunk had no review comment in 148 of them. The misses this pass has to look harder for:
  - A producer changed while a consumer outside the diff wasn't. That is a new driver or enum value, a newly priced input, a reshaped stored value, or a renamed function whose old name was reused. This was the largest class: 50 of 196.
  - A bot flagged the exact defect and the PR merged anyway (22). This includes BLOCKING labels, a "potential PII leakage" comment, and a "fetching all records for sorting" comment.
  - A config, sheet or template resolved by lender instead of by credit box, and a fork that copied other scopes' rows.
  - A silent fallback on missing input: `?? 0`, "Tier 2", the 780+ FICO bucket, today's date, or all products.
  - Serverless work that was never awaited, a server file importing from a `"use client"` module, and an `include` copied into a `create()`.
  - A vendor contract taken from a mocked test: WorkOS `emailVerified`, Velocify field ids, a negative Inngest priority.
  - A bot or Harness review that called the wiring "sound" or "correct" without tracing it (#3201, #2401).
