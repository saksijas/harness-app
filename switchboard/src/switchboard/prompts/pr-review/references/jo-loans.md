# jo-loans review checklist

Multi-tenant CRE lending platform. **Production lenders that matter:** TableFunder (TF), GenStone, Futures, HouseMax (HM). **Test lenders** (never use them as examples, and ignore issues that exist only for them): KeyStone, Atlas, "GenStone testing". Money and tenant findings name a real `Lender > credit box` (e.g. `TableFunder > CB1`, `GenStone > Navigator`), in `lenderExample`.

## Pass: pricing
- State which price each term is on (par, base, adjusted, final). Prove each spread, fee, LLPA, buy-down and YSP applies **once**; a save handler that re-derives what the adapter already computed is suspect.
- Compute the before and after value for one concrete production box, e.g. "note rate 6.125% → 6.25%", "loan amount $336k vs cap $240k".
- Reprice, clone and revalidate paths must carry the saved offer's **own** choices: credit box, package, locked config version, spread, fees. Never published defaults, and never the viewer's session.
- A new DSCR rule in a shared formula applies to every lender family. If it is not universal, it belongs at the adapter or registration layer. Check which families consume the formula.
- **Pinned vs live.** Under an active lock or a pinned `configId`, every input to one computation (base rate, base price, curve, LLPAs) comes from the pinned config (`loanConfig.rateConfig`), never from the live `dscrLoanProduct` or the latest rate sheet.
  - Both records use the same field names, so a wrong read looks right. For each new or moved pricing read, name the record it comes from, and compare it with how the existing resolver reads the same field (`rateConfig?.X ?? dscrLoanProduct.X`).
  - Ask for the test: publish a newer sheet, reprice the locked loan with a buy-down, and assert the rate did not move.
  - `docs/features/rate-locks.md` and `loan-sizing.md` state the rule.
- A test constant or comment that calls a value "measured" or "matches prod", and says it differs from the authored config, is a finding. It is not an expected value.
- The polysizer engine and pricing DAG are frozen. Data problems are fixed in authored sources and generators, not engine code. `packages/database/scripts/fixtures/` is generated; it is never hand-edited.
- Never invent or backfill data to hide an empty state.
- **A new pricing input reaches every place that stores the result.** When the PR starts pricing a term the old path set to a fixed value, find every save path that still writes the fixed value: quick-size offers, packages, conversion, clone. Example: the quick sizer started pricing the broker spread, while `add-quick-size-offers.ts` still stored `discountSpreadInBps: 0`. TableFunder offers then swung 0 → 225 bps on Update offer (#1104 → #3657).
- **Config resolves at the narrowest scope: credit box, then lender, then global.** A config, sheet or template looked up by `lenderId` alone is a finding wherever a lender has more than one box. For example, GenStone Anchor offers were cloned onto the Horizon config (#1209 → #2781).
  - A filter on a field a box can override runs after the overrides are resolved, never in the `WHERE`.
  - A fork or copy routine re-links only rows in the destination's scope, never other lenders' rows or global rows (#1302 → #1651: 1,682 documents blocked).
- **Silent defaults on missing pricing input are a finding.** This covers `?? 0`, a fallback tier ("Tier 2"), a best-bucket FICO for a blank score, today's date for a purchase date, and "all products" when the selected one is ineligible. Each one prices a real loan wrong without an error. Ask what the user sees when the input is missing (#1817 → #2310, #1228 → #2771, #2505 → #4179).
- When a rule becomes a toggle or config, search the flow for older hardcoded guards that still enforce it ahead of the new check (#1864 → #2372).

## Pass: config-not-code
Lenders change pricing and sizing in Settings → Sizers, not through a deploy. That covers published sizer config: formula rows, tables, `productsConfig` blocks, field configurations and `skipWhen`. `docs/features/loan-sizing.md` says it directly: "the shared engine is not customized per credit box; authored configuration … own[s] the behavior." A rule written in TypeScript is one engineering has to change and deploy every time a lender asks.

Run this pass whenever the diff touches pricing, sizing, fees or eligibility code outside the authored config sources. That includes `packages/loan`, `packages/polysizer*`, `packages/lender`, the sizer components in `packages/shared-components`, `packages/external-api`, and `apps/*` quick-size, manual-pricing, loan-exceptions, soft-lock, loan-offer and jo-tools.

Flag added lines that do any of these:
- **Branch on lender, brokerage or credit-box identity** to change pricing, sizing, eligibility, fees, required inputs, or which pricing controls show. That includes a name, slug or env id, `isFuturesLender` / `isGenstoneLender`, or a list of box names.
- **Hold a business value in code.** Examples:
  - a rate step;
  - a price floor or cap (`100 - discountSpreadInBps / 100`);
  - an LTV or LTC default or ladder;
  - a bps or fee amount (225 bps for TableFunder, $995, $2,495);
  - reserve months, a YSP split, or a seasoning day count.

  A named TS constant does not fix it. Earlier reviews that asked for "a constant instead of a magic number" are why these rules are still in code.
- **Compose price, cash to close or fees after the sizer has run.** This happens in manual pricing, Configure offer, custom adjustments, lock extension, exceptions, receipts, previews and Jo Tools. Every new copy of "price − bps / 100, cash to close + bps × loan amount" is a formula a lender can't change, and it drifts from the other copies.
- **Branch on product, purpose or loan type** to pick pricing behaviour that a table keyed on that dimension, or a `skipWhen`, could express.

How to report it:
- **Category and title:** `debt-added`, with a title that starts "Hardcoded pricing rule:".
- **Severity:** `non-blocking`, unless the rule is also wrong; then it is a `pricing` finding of its own.
- **Body:** name the rule in business words and the production lender it binds (e.g. `TableFunder` brokerages). Name its config home: a formula row, a table keyed on the dimension, a `productsConfig` block, or a per-lender setting. Then ask whether a lender would ever want it different.
- **One finding per rule.** Count first and list every copy. Grep head for existing copies (below), and say whether the PR adds a new copy or extends one.

Report it as a finding, not only under Tech debt, whenever the PR's own lines add, copy or change the rule. Changing a value counts (TableFunder spread 250 → 225 bps), and so does a new copy of existing math. Tech debt is only for existing copies near the diff that the PR leaves untouched.

Not a finding:
- authored config sources (`packages/database/scripts/**`, seed and sizer-migration scripts, `packages/polysizer-config`);
- lender-agnostic engine mechanics that read their values from config;
- unit conversions, rounding to cents, and display formatting;
- lender branches that don't touch pricing or sizing (branding, copy, routing).

Known copies on main (2026-10-29). A diff touching these extends a hardcoded rule:
- **Leg math (lock extension, custom adjustment, manual pricing):**
  - `packages/loan/src/offer-pricing-math.ts`
  - `packages/loan/src/manual-reconfigure-service.ts`
  - `packages/loan/src/loan-offer-service.ts` (extension and broker floor)
  - `apps/lender-portal/components/loan-application/soft-lock/soft-lock-utils.ts`
  - `.../manual-pricing/preview-pricing.ts`
  - `.../loan-exceptions/exception-offer-display.ts` and `dscr-calculator.ts`
  - `packages/shared-components/src/components/dscr-loan-sizer/utils.ts`
  - `apps/lender-portal/lib/jo-tools/core/sizing-plan.ts`
- **Broker minimum price `100 − spread / 100`:**
  - `.../forms/loan-offer/build-dscr-live-host-context.ts`
  - `sizing-plan.ts`
  - `loan-offer-service.ts`
  - `packages/loan/src/legacy-request-from-inputs.ts`
- **Per-lender spread defaults:** `packages/lender/src/lender/get-default-brokerage-discount-spread-in-bps.ts`
- **Cash to close and fees:**
  - `packages/loan/src/closing-costs-math.ts`
  - the processing-fee aliases in `packages/loan/src/constants.ts`
  - `bridge-offer-referral-fold.ts`
- **Futures-only sizing inputs and gates:**
  - `apps/lender-portal/components/quick-size/**`
  - `packages/loan/src/bridge-sizer/utils/bridge-purchase-price-required.ts`
  - the manual-pricing page's Futures block
- **Bridge defaults and ladders:**
  - `packages/shared-components/src/components/bridge-loan-sizer/get-max-initial-ltv.ts`
  - `packages/loan/src/bridge-sizer/utils/step-generator.ts`

## Pass: rollout
- Deploy order: does code that needs new data ship before the data exists?
- `NOT NULL` or strict readers need a backfill that runs first. Check the **oldest real data**, such as legacy rows and old config vintages, not only fresh fixtures.
- Flags: what is the default, and what is the rollback path?
- Is this PR the **first runtime writer** of a field? Who reads it, and what did they assume before?

## Pass: auth-tenant
- Every server action authenticates in middleware (`authActionClient`); a new bare `actionClient` is a finding.
- Tenant, lender and staff ids come from the session (`ctx.subject`), never from `parsedInput`.
- Every load by id is scoped to the caller's lender or organization.
- Judge each exported action on its own: a guarded sibling in the same file proves nothing about the others.
- Redirects, callback URLs and absolute links are built from a configured origin, never from `Host` or `X-Forwarded-Host`.
- Lists and pickers fed by a new query filter by lender, product and archived or inactive state.
- Trace the caller before claiming a leak.
- Webhook handlers reject a request when the signature header or the secret is missing. "Verify only if both are present" accepts forged events. Check the vendor's documented signing scheme (#1835 → #2569).
- Borrower PII (SSN, extraction payloads, document fields) is never written to logs. A bot "potential PII leakage" comment on a logger call is a finding until it is fixed (#1176 → #2307).
- A new optional parameter guarded by an early return (`userId?` … `if (!userId) return`) silently disables every caller that doesn't pass it. List the callers (#1368 → #1606).

## Pass: audience
Lender revenue (spread, YSP, broker comp, margins) and lender-specific UI must never reach borrowers, self-serve borrowers or other lenders. Require a test that proves the gate.

## Pass: side-effects
- Notifications, emails and events fire only on a real state change, never on every save. Recipients are deduplicated.
- A change to who receives a notification says whether the new audience is added to the old one or replaces it. Existing subscribers (alert lists, shared inboxes) who would stop receiving it are a finding unless the spec says so.
- An audit or activity row that references an entity is written before that entity is deleted, or keeps the id in metadata instead of a foreign key. "The logger swallows the error" hides the lost row; it is not a safety net.

## Pass: boundaries
- Values that cross JSON, URL or search params come back as strings; numeric and date handling must survive that.
- Async UI state needs a latest-wins guard. A cache or snapshot key built from data that loads asynchronously changes when it arrives; ask what the key is during the loading window.
- A shared save or upsert helper that gains a field: callers that do not send it must leave the stored value alone. `field ?? null` on a partial save wipes it.
- Server code that writes Prisma JSON nulls imports `Prisma` from the server entry; the browser entry's `DbNull` serialises as `{}`.
- **Runtime-only Next.js and serverless failures.** Typecheck, lint and mocked tests pass on all of these:
  - work started after the response without `await` or `after()`, which the platform freezes (#889 → #1752: documents silently never extracted);
  - a server file importing from a `"use client"` module (#2401 → #2466);
  - a non-async export from a `"use server"` file;
  - an async call inside a template literal, which renders `[object Promise]` (#1333 → #2470).
- **A query result copied into a write.** A relation added to `include` is carried into `create()` or `update()` data and throws. It is often added on a reviewer's request (#3388 → #3501: clones dropped offers while reporting success).
- **Self-defeating writes.** These are:
  - setting a field, then calling a helper that only acts while that field is unset (#1748 → #1912: the next task was never created);
  - a `useEffect` that writes state it depends on, or a slider that rewrites the form mid-drag;
  - a prop rebuilt on every render that resets a child.
- **Parsers and validators must accept real stored and extracted data.** That covers phone formats beyond E.164, date formats beyond one pattern, and bps in 12.5 steps against `.int()` or an `Int` column. Ask for a test built from real samples (#1744 → #2879).
- A list for a whole lender that loads every row and then sorts or paginates in memory is a finding. The TableFunder dashboard grew to about 40 s (#856 → #1981).

## Pass: deploy-surface
- A new required env var exists in `infrastructure/` / `infra/` env and secret definitions for every app that reads it. On the client it is read with `getPublicEnv()`, never `process.env.NEXT_PUBLIC_*`.
- A new AWS call has its IAM permission.
- Changed ports, hosts or Pulumi resources don't break the other apps that share them.
- A scheduled job or CronJob that calls an HTTP route: the route exists at head and no other scheduler already runs it.
- An env-gated secret or config on a shipped feature: say what happens in production if the gate is off there.

## Pass: contracts
- External API, webhook and integration payloads: every consumer of a changed field or shape is updated, or the change is additive.
- A schema made stricter (`.strict()`, a new required field) is checked against every consumer that parses with it. A consumer that parses a larger envelope against a strict schema throws at runtime.
- A value whose type or range widens (number to number or string, a new enum value or output type) is checked in every switch and serializer keyed on it, external API and exports included, not only the ones the diff touches.
- A changed tRPC or router input or output is checked against every client that calls it.
- **A vendor API call is checked against the vendor's documentation, not against a mocked response.** Cite the doc for each field the PR sends. Vendors often reject a request, or return 200 and do nothing:
  - WorkOS rejected `emailVerified: false` for users who were already verified, so lender-admin email edits failed for 12 days (#3503 → #4362).
  - Velocify answered 200 to fields sent by title instead of id, and dropped the GenStone referral leads (#3513 → #4546).
  - Inngest's `priority.run` with a negative value is a fixed delay, not a lower priority (#2260 → #4435).
- **Renames:** a function renamed while its old name is reused for something else compiles cleanly at every old caller. List those callers (#1103 → #1532: supporting documents lost their extraction results for 3 months).
- **A stored shape that is wrapped or reshaped** (a raw value becomes `{value, confidence}`) is checked in every engine that reads it: rules, verification, exports. Checking the backfill isn't enough (#1176 → #1383).

## Pass: design-drift
The rules live in jo-loans, and you read them among your guidance files: `packages/gui/CLAUDE.md` (which component does which job, plus button variants, layouts and tokens) and `docs/review/ui-patterns.md` (the drift table and its BLOCK/CONCERN severities). Review against those merge-base copies, not against taste. If this list and `ui-patterns.md` disagree, `ui-patterns.md` wins.
- **Scope:** `.tsx` and `.css` under `apps/lender-portal`, `apps/borrower-portal`, `apps/worker-portal`, `packages/shared-components` and `packages/gui`, excluding tests and stories (`*.test.tsx`, `*.stories.tsx`). Non-test `.ts` files under the three portals are in scope for the palette-colour row only (colour maps in helpers). A diff with no JSX, `className`, colour class or component change has nothing to check: say so in one line and move on.
- **The tripwire baseline:** apply the `ui-drift-baseline.json` rule in `ui-patterns.md` to any diff of `packages/shared-components/src/tripwire/ui-drift-baseline.json`.
  - A raised count is `blocking`. So is a new file key, unless the same PR renames or moves that file and the new key's counts are the same or lower than the old key's. The tripwire names such moves in its failure message.
  - A new `INTENTIONAL_PALETTES` entry in `scan-ui-drift.ts` counts as a raised baseline and is `blocking`. If the PR argues the file is a palette the user picks from, that is a deliberate exception to a written UI rule, so escalate it.
- **New, not moved:** only lines the PR writes are in scope. Untouched legacy code is never a finding.
  - Before you count, pair each added (`+`) line with removed (`-`) lines, ignoring whitespace.
  - A line that is only re-indented, re-wrapped by the formatter, or moved to another file or component unchanged is old code, and so is old drift inside a block the PR only wraps or moves.
  - Say in the finding how you decided a line is new.
- **Severity:** a BLOCK row is `blocking` and a CONCERN row is `non-blocking`. Category is `design-drift`. Each finding states what you saw (`file:line`), the `@jo/gui` component or variant the guidance names, and the fix.
- **What to check** (the table rows, in short):
  - a raw `<button>`, `<input>` or `<select>` in product UI → `Button`, `Input`, `Select`;
  - a `className` that restyles a `@jo/gui` component's colour, border, radius, height, padding or font → a variant or size, or extend the component;
  - a legacy `Button` variant → `default` / `outline` / `secondary` / `ghost` / `destructive` / `link`;
  - a hand-rolled card `div`, or a new `Card`, `BoxCard` or `CollapsibleCard` → `BentoBox`;
  - a card, badge, empty-state, confirm-dialog or tab-bar component created inside `apps/*` → the `@jo/gui` one, or add it to `@jo/gui`;
  - a page frame other than `Page` + `ContentHeader`;
  - a settings page with its own Save button, per-card save or autosave → `SaveBar`;
  - tabs that aren't `TabsList variant="line"`;
  - Tailwind palette colours, hex or arbitrary colours → theme tokens;
  - new content in an existing screen styled unlike its siblings (font, spacing, alignment, control size).
- **Count first:** one finding per pattern, listing every site, not one finding per line.
- **Not drift:**
  - layout utilities (`flex`, `grid`, `gap-*`, `w-*`) on a container;
  - classes that copy the siblings' styling as "Adding to an existing screen" asks, e.g. a `FieldLabel` given the same classes as the labels next to it. Matching siblings wins over the `className`-restyle row;
  - a primitive's own implementation inside `packages/gui`;
  - anything under `apps/cre-*` or Mission Control.

### Escalate design drift (`escalations`, verdict `needs-human`)
Add one `escalations` line per trigger the PR meets. Name the screens affected and the component you expected, so the owner can decide in one read:
- **A new visual pattern** with no match in `@jo/gui` or `@jo/shared-components`: a new `packages/gui` component, or an app component with a look of its own that the PR argues can't be shared.
  - A wrapper that only adds behaviour (drag and drop, keyboard, data) around existing components is not a new pattern.
- **A deliberate exception to a written UI rule** that the PR argues for. That means a reference layout (settings = Alerts, page = `Page` + `ContentHeader`, tabs = underline) or a drift-table row. Report the drift finding too.
- **A change to how a shared `@jo/gui` component looks** (variant styles, tokens in `styles.css`) that moves existing screens. An opt-in variant or prop that leaves the default unchanged doesn't count.
- **A change to an existing screen's layout** (a new region, column or side panel; sections moved) when the description neither links nor embeds a design or a before/after screenshot.
  - A design that is only mentioned ("per the Figma") doesn't count.
  - Data-driven content, such as which board lanes or table rows render, is not layout.

- **A change to the UI rules themselves** that loosens them: `packages/gui/CLAUDE.md`, `docs/review/ui-patterns.md`, the tripwire scanner, or a raised count in its baseline. Tightening them, or lowering a baseline count after a migration, doesn't count.

Harness adds the count trigger (five or more verified design-drift findings) itself, so don't write a line for it. Escalating doesn't replace the findings: report every drift finding as usual.

## Always
- **Field meaning or source changed:** list every writer and reader (Prisma models, services, actions, mappers, snapshots, exports such as boarding tapes). Any left on the old shape is a finding.
  - **The same goes for a new value of an existing thing:** a driver, enum member, discriminator, rule field, include or event. Grep every consumer outside the diff, and name each one you checked.
  - This was the most common miss in a year of fixes, at 50 of 196 traced bugs. The consumer that was never updated is almost never in the diff.
- **Open bot findings on changed lines.** Before the verdict, read every unresolved CodeRabbit, Codex, Cursor or jo-engineering finding on a line the PR changes.
  - Verify each one yourself. If it holds, report it as your own finding, with the bot's comment as evidence.
  - In 22 of 196 traced bugs, a bot flagged the defective hunk before merge and the PR merged anyway, sometimes with a BLOCKING or Major label.
  - A bot approval that calls something "correct" or "sound" is not evidence that it is.
- **Package boundaries:** apps do not call Prisma directly from `apps/*/actions/`; domain logic lives in `@jo/loan`, `@jo/lender` or `@jo/borrower`. `@jo/database` scripts must not create a cycle with `@jo/loan`.
- **Delivery rules:**
  - a new capability or a user-facing flow change needs a merged spec and plan;
  - a behaviour change updates `docs/features/` in the same PR;
  - the PR names its spec.
- **Audit log:** lock-extension lifecycle actions (extend, unlock-reset, re-lock) write an audit-log entry, not only an activity event.
- **Identifiers:** tables, boxes, sizers and configs are identified by machine ids or keys, never nicknames.
