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
- Design drift on lines the diff doesn't add or change, or "this file already has palette colours" as a finding of its own. The same holds in every category: behaviour that predates the PR and that the PR only joins or exposes goes under Tech debt, not Findings (#4731, #4416, #4616).
- A finding the author or an owner already answered with a reason, raised again on unchanged code. One line in the body; never a new thread.
- A missing or same-PR spec as a thread or a blocker.
- A defect no production row can reach, on a one-off script, backfill or internal tool. Count the rows on the production copy first; with zero, report it as Not verified at most. Authors refuted 12 such threads with counts ("0 of 18 published Bridge sizer versions", "0 lenders with a non-null …") (#4891, #4879, #4421).
- A suggested fix that adds a legacy compatibility path, a rollout gate or flag, a fallback, or a cap or alias list in code. The repo forbids each ("we keep one engine with no gate, flag or fallback"). Report the risk and let the author choose the fix (#4616, #4891, #4614, #4710).
- A choice the ticket, the PR description or a named owner already made, questioned as a defect. Read the description first (#5223, #4891, #4610).
- A dated spec or design record under `docs/specs` reported as stale after a rename or later decision (#4802, raised at least three times).
- A PR that its description places in a stack merged together, reviewed as if it merged alone; and a "missing" route or guard claimed without reading it at the reviewed head (#4115, #4683, #4508, #5082).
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
- A review approved on one head, then a design-changing push merged without another look. In October and November 2026, 177 of 362 PRs whose last Harness review was an approval had non-merge commits after the approved head, and all 17 PRs with a problem found after approval had later commits.
- **Round 1 misses code that is already in the diff.** 147 of 248 later-round blocking findings were on lines present at an earlier reviewed head, and 141 of them were acted on. Most are correctness (61), contract-drift (24) and pricing (22), on files the earlier rounds never commented on. Cover every changed file in round 1; an incremental round still re-reads unchanged files that a fix reaches. 157 PRs took 3 or more rounds (median 5, maximum 22).
- Specs, plans and hand-off records: stale production figures, contradictions with main or a sibling PR, self-contradiction after a scope change, deferrals with no ticket. 80 of 169 human-caught issues Harness missed were here.
- A catch or fallback that reports success, and a flag-off lender whose behaviour changes.
- A test that passes with the new guard negated.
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
- **44 more fixes traced to their origin (batch `2026-11-23`, 240 pairs in all).** Harness had reviewed the origin of 14 of them (12 PRs) and named the defect on none: 7 did not look there, 4 looked and passed it, 3 flagged the area with the wrong framing. What this pass has to look harder for:
  - Code outside the diff that changed meaning: a hash function, an event schema under a library upgrade, a client gate (#4676, #4716, #4738).
  - A concern closed by a count, a copy change or a footnote: a census of routes (#4612), a Not verified population under `merge-ready` (#4614), an unverified item dropped between rounds (#4995).
  - A surface that describes an offer following a live loan value (#4788), and a selector reading a config scalar instead of the offer's fee snapshot (#4746).
  - Authored config, cloned formulas and mapping presets triaged as low-risk (#4709, #4991, #4518, #4845).
  - Vendor calls inside retried or polled steps called "retry-safe" (#4717, #4773, #4780, #4906).
  - The second case never constructed: two sent packages, two mints per action, a multi-property loan (#5150, #5248, #4789).
  - Stale heads: 10 of the 12 origins had commits after the last Harness review, and for #4432 the defective file did not exist at the reviewed head. A split verdict (`needs-split`) was returned on three origins and none was split.
