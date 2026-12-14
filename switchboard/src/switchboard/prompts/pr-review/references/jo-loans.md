# jo-loans review checklist

Multi-tenant CRE lending platform. **Production lenders that matter:** TableFunder (TF), GenStone, Futures, HouseMax (HM). **Test lenders** (never use them as examples, and ignore issues that exist only for them): KeyStone, Atlas, "GenStone testing". Money and tenant findings name a real `Lender > credit box` (e.g. `TableFunder > CB1`, `GenStone > Navigator`), in `lenderExample`.

**The team's rules come first.** jo-loans' `docs/review/domain-invariants.md` (rules A1–G5) is in your guidance when it exists at the merge base (it was added 2026-11-30). Apply it, and cite a rule by its id in a finding ("breaks B7"). This checklist adds what the invariants don't hold: reviewer method, lessons from missed defects, and owner rulings made after the invariants were last updated. A bullet below tagged with an id, e.g. "(A3)", adds checks to that invariant; apply both. Where this checklist and an invariant disagree, a dated owner ruling here wins until the repo document is updated. One example: the sizer rulings of 2026-12-09 are stricter than B10 of 2026-11-30.

## Pass: pricing
- State which price each term is on (par, base, adjusted, final). Prove each spread, fee, LLPA, buy-down and YSP applies **once**; a save handler that re-derives what the adapter already computed is suspect.
- **Explanations name the value that was priced.** An LLPA reason, refusal message, dialog row or label that describes a computation reads the same input the computation used:
  - the estimated FICO, not the bucket midpoint;
  - the investor lock, not the customer lock;
  - the capped price, not the uncapped one;
  - the floored rate.

  Quote the rendered copy and the priced value side by side for one production box. QA found 11 such defects; the review missed 3 of them on PRs it had reviewed, and passed #4801 as merge-ready while the card header showed the capped price and Final Price showed the uncapped one (ONE-1829, ONE-1728, ONE-1880).
- Compute the before and after value for one concrete production box, e.g. "note rate 6.125% → 6.25%", "loan amount $336k vs cap $240k".
- Reprice, clone and revalidate paths must carry the saved offer's **own** choices: credit box, package, locked config version, spread, fees. Never published defaults, and never the viewer's session.
- A new DSCR rule in a shared formula applies to every lender family. If it is not universal, it belongs at the adapter or registration layer. Check which families consume the formula.
- **Pinned vs live (A3).** Under an active lock or a pinned `configId`, every input to one computation (base rate, base price, curve, LLPAs) comes from the pinned config (`loanConfig.rateConfig`), never from the live `dscrLoanProduct` or the latest rate sheet.
  - Both records use the same field names, so a wrong read looks right. For each new or moved pricing read, name the record it comes from, and compare it with how the existing resolver reads the same field (`rateConfig?.X ?? dscrLoanProduct.X`).
  - Ask for the test: publish a newer sheet, reprice the locked loan with a buy-down, and assert the rate did not move.
- **A number someone was shown moves only on purpose (A8).** When the diff can change a figure a borrower or lender has already seen (a saved offer, a sent package, a lock confirmation, an export):
  - Ask for a main-vs-head replay on the newest prod copy: per-lender counts of offers whose figures change, and two or three named offers with before → after. When nothing should move, the replay must reproduce today's numbers exactly. Until it is in the PR, it is a Not verified item on a money path, which holds the verdict.
  - Each intended move names its approver with a link to their written record (Linear or Slack). A reviewer's question is not an approval.
  - `docs/features/rate-locks.md` and `loan-sizing.md` state the rule.
- A test constant or comment that calls a value "measured" or "matches prod", and says it differs from the authored config, is a finding. It is not an expected value.
- The polysizer engine and pricing DAG are frozen. Data problems are fixed in authored sources and generators, not engine code. `packages/database/scripts/fixtures/` is generated; it is never hand-edited.
- **A published sizer version is never changed in place** (sizer owner ruling, 2026-12-09; supersedes B10 where they differ). Each receipt stores a hash of the sizer version it was priced with, including all its formulas (`SizerReceipt.fingerprints`), and the receipt check compares it with the current row. A script, migration or code path that adds, removes, renames or edits formulas, inputs or outputs on an existing published `SizerVersion` breaks the hash on every receipt priced with it: each one then looks silently tampered with, with no record of who changed what or why. One case: #5469's sponsor-liquidity part appended 5 formulas to 45 published Genstone DSCR versions, which would have made 286 receipts stale; the prod run was held.
  - **Any logic change goes into a new version.** Changed math, a new formula, or a new input that pricing reads is `blocking`, with no exception. Ask for the script to publish a new version and leave the published ones alone. Never prescribe a fix that writes into a published version.
  - **Only three edits may stay in place:**
    - a DAG name renamed to carry its type (`ltc` → `ltcPercent`);
    - removing a DAG node that nothing reads;
    - moving a hardcoded display calculation into the DAG with no change in logic.
  - Each of the three needs both:
    - (a) the **Sizer-team sign-off** below, approving the historical change and the hash recalculation. Missing, it is `gated`;
    - (b) a dry run plus a check script that reprices the affected receipts on the old and the patched version and shows the same numbers, listing the old and new hashes. Missing, it is `blocking`: the author adds it.
  - A script that restores or repairs sizer config proves the restored rows reproduce the hashes stored on their receipts.
- **Formulas come from the database, never from code.** Runtime pricing reads formulas from the published `SizerVersion` row. Code that builds, rebuilds or patches formulas on a request is `blocking` (e.g. "Bridge rebuilds its formulas from code on every request"). The authored config sources under Pass: config-not-code write to the database and are not this finding.
- **A new sizer or DAG concept is `gated` until a Sizer-team sign-off names it** (sizer owner ruling, 2026-12-09). It is `gated`, not `blocking`: no commit clears it, and a fixer agent that reads it as a bug loops (#5637: 23 review rounds). A new concept is a new kind of thing in the sizer model: a new field family on `SizerVersion`, `Sizer`, a LoanConfig or a box; a new formula source (e.g. a `boxFormulas` map read beside the DAG); a new node type; a new schema in `polysizer-config`; or a new resolution step in the engine. Praise for the layering does not answer it. List what the PR leaves open:
  - how the DAG shows it, and how a person edits it in Settings → Sizers or where it is locked;
  - how it affects receipts and their hashes, and what audit log it writes;
  - how DAG-save validation treats it, and whether a DAG formula can reference it.

  When the PR could reach its goal without the concept, say so.
- **Sizer-team sign-off** (for the two rules above). Sign-offs appear in the prompt's "Sign-off comments" block; nothing else counts. A sign-off is a PR comment or review by Mustafa (`saksijas`), Oleg (`kuzyakiev`) or Jesse (`j-paterson`) that:
  - starts with `Sizer sign-off (written by hand, not by an automated harness):`. Every member's harness posts under their own login, so the login alone proves nothing; the phrase is the person's statement;
  - names exactly what it approves after that phrase: the concept by name (e.g. "`boxFormulas` on Bridge LoanConfig"), or the historical change and its hash recalculation.

  None of these count: a comment with a Harness or pr-review header, a "Generated with" footer, a comment that reads like an agent loop's output, an approval with no text, or a reviewer's question. Quote the sign-off when it is present. Without it the finding stays `gated`, and its `fix` names who clears it: `saksijas`, `kuzyakiev` or `j-paterson`, never the PR's author.
- Never invent or backfill data to hide an empty state.
- **A new pricing input reaches every place that stores the result.** When the PR starts pricing a term the old path set to a fixed value, find every save path that still writes the fixed value: quick-size offers, packages, conversion, clone. Example: the quick sizer started pricing the broker spread, while `add-quick-size-offers.ts` still stored `discountSpreadInBps: 0`. TableFunder offers then swung 0 → 225 bps on Update offer (#1104 → #3657).
- **Config resolves at the narrowest scope: credit box, then lender, then global (A5, B7).** A config, sheet or template looked up by `lenderId` alone is a finding wherever a lender has more than one box. For example, GenStone Anchor offers were cloned onto the Horizon config (#1209 → #2781).
  - A filter on a field a box can override runs after the overrides are resolved, never in the `WHERE`.
  - A fork or copy routine re-links only rows in the destination's scope, never other lenders' rows or global rows (#1302 → #1651: 1,682 documents blocked).
- **Silent defaults on missing pricing input are a finding (B4).** This covers `?? 0`, a fallback tier ("Tier 2"), a best-bucket FICO for a blank score, today's date for a purchase date, and "all products" when the selected one is ineligible. Each one prices a real loan wrong without an error. Ask what the user sees when the input is missing (#1817 → #2310, #1228 → #2771, #2505 → #4179).
- When a rule becomes a toggle or config, search the flow for older hardcoded guards that still enforce it ahead of the new check (#1864 → #2372).
- **Receipt readers.** A read of `V2LoanOffer.sizerReceipt`, `sizerReceipt.context`, or a copy of `sizerReceiptId`: ask which mints carry no receipt. Configure offer and the older resize path create versions with `sizerReceiptId = null` and leave the head pointer on the pre-edit receipt. The read goes through the saved-offer readers in `sizer-receipt.ts`, with a test that edits the offer after pricing and asserts the surface no longer shows the pre-edit value (#3584 → #4641, #3715 → #4642).
- **An offer-describing surface reads one offer.** For a selector, export column, tape row, term sheet or vendor template that shows a fee, price, amount or LTV, every column comes from the selected offer's published version, its frozen fee snapshot or its receipt. A `DSCRSizerConfig` scalar (a deliberate 0 on fee-schedule products), an application request column (`requestedLoanAmount`) or a live loan value beside offer columns is a finding. This is the exception to "move every reader to the new source": a tape or a sent-offer document must not follow a live loan value (#3175 → #4746: $0 processing fee on 212 selected offers; #4185 → #4788: a TableFunder tape row of $636K / 75% / $170K; #1835 → #4861).
- **Package validity key (A7).** A change to `PACKAGE_PRICING_FIELD_KEYS`, the inputs of `createHashForPackage`, a writer of a field in that hash, or how the candidate rate and price set is generated for a live box (grid steps, range, rounding): list what the sizer consumes and check both directions. Every input that selects a matrix or box is in the key. A write that leaves the effective sizing input unchanged does not move the hash. An offer priced under the old setting can still be re-found by revalidation. Ask for a prod count of open offers that would flip before any publish (#3406 → #4509: a signed purchase package stayed current after a change to refinance; #4185 → #4676; #4614 → #4726: 108 packages on live lenders set INVALID with no rate change).
- **Rate units per product.** DSCR stores percent (0.2 = 20 bps); Bridge stores a fraction. A reader that formats or converts a stored rate or rate LLPA names the writer for each product, and each product's test fixture holds a value copied from what its writer stores (#2444 → #4870: LLPAs shown 100x too large; #3577 → #4976: 0.105%).
- **Client-computed money.** A server action that persists `cashToClose`, `totalFees` or `finalPrice` from a client calculator payload: list every component the stored offer version carries and confirm the calculator receives each. Ask for a test that a no-op save leaves Cash to Close unchanged (#3407 → #4640: 66,685 stored against 77,849.82).
- **Per-document values on multi-property loans.** A value extracted from one document (appraisal, insurance, rent) written to a loan-level field that feeds sizing: say what happens on a cross-collateral loan. Skip, or aggregate by a stated rule (#4185 → #4789: $170K written over an $848K estimate on an 8-property TableFunder loan).

## Pass: config-not-code
Lenders change pricing and sizing in Settings → Sizers, not through a deploy. That covers published sizer config: formula rows, tables, `productsConfig` blocks, field configurations and `skipWhen`. `docs/features/loan-sizing.md` says it directly: "the shared engine is not customized per credit box; authored configuration … own[s] the behavior." A rule written in TypeScript is one engineering has to change and deploy every time a lender asks.

Run this pass whenever the diff touches pricing, sizing, fees or eligibility code outside the authored config sources, and on any spec or plan that describes pricing or sizing behaviour. A plan that pins a code fallback with tests, finds a lender by name, or keeps a TypeScript overwrite after the sizer is the same finding (#4970, #4971, #4987, #4958). That includes `packages/loan`, `packages/polysizer*`, `packages/lender`, the sizer components in `packages/shared-components`, `packages/external-api`, and `apps/*` quick-size, manual-pricing, loan-exceptions, soft-lock, loan-offer and jo-tools.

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

**Authored config is code too (B9).** Moving a rule into config removes the type checker. For an authored or cloned sizer matrix, formula JSON or mapping preset, check:
- each enum-keyed row label is a string the request mapper sends (`PropertySubTypeLabels`, `CitizenshipStatusLabels`). A row named "Condominium" while the sizer sends "Condo" never applies (#1969 → #4709: a +0.150 adjustment lost on TableFunder and HouseMax for up to 7 months);
- each persisted formula output satisfies the save validator and the column's precision, with a clamp where it is built from an already-rounded amount (#4587 → #4991);
- each cloned formula that switches on product has an arm for every product of the new box; a default arm that labels every offer is a finding (#3756 → #4518);
- each preset target is a key the export emits for an ordinary loan (#3235 → #4845: `[TBD]` on closing documents for about 7 weeks);
- each rule an authored transform publishes carries the display copy the refusal renderer reads (`displayCopy`). A rule that falls back to its title shows lenders an internal name (ONE-1884, #5364);
- each new config setting has a reader in pricing or eligibility. A setting nothing reads is dead config that lenders believe applies (ONE-1727, ONE-1901).

A triage that calls these files low-risk is wrong: report them as `pricing` or `contract-drift`, not `debt-added`.

How to report it:
- **Category and title:** `debt-added`, with a title that starts "Hardcoded pricing rule:".
- **Severity:** `blocking` when the PR's own lines add, copy or change the rule: ask for authored config or a named refusal instead. `non-blocking` for an existing copy near the diff that the PR leaves untouched. If the rule is also wrong, that is a `pricing` finding of its own.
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

## Pass: specs-plans
Run this on `docs/specs`, `docs/plans` and hand-off records. In October and November 2026, 80 of 169 issues that a human reviewer raised and Harness did not were on these documents.
- **Production figures.** When the document cites production counts or config versions, name the dump it used and re-run the count on the newest one. A figure that moved is a finding (#4958: "The census source tables are two versions behind").
- **Named files, PRs and tickets.** Check each at its current head or state. A task that targets reverted code, waits on a closed ticket, or conflicts with a sibling plan on the same files is a finding (#5011, #4988, #5003).
- **Inventories and "today" claims.** Check each against the code. After a scope change, the summary tables, acceptance criteria and general statements must still agree with each other (#4987, #4966).
- **The end state as code.** Say what happens to old versions, locked loans and missing inputs once the plan ships (#5011, #4970).
- **A claim of "no production case"** needs evidence that can show absence; cite a live case when one exists (#4964, #4971).
- **Every deferral names a ticket.** "Follow-up", "PR 2" or "later" with no ticket is a finding (#4987, #5002).
- A dated spec under `docs/specs` is a record and is not edited after the fact. Do not report it as stale after a rename or a later decision; check `docs/features/` instead.

## Pass: rollout
- Deploy order: does code that needs new data ship before the data exists?
- `NOT NULL` or strict readers need a backfill that runs first. Check the **oldest real data**, such as legacy rows and old config vintages, not only fresh fixtures.
- Flags: what is the default, and what is the rollback path?
- Is this PR the **first runtime writer** of a field? Who reads it, and what did they assume before?
- A feature behind a per-lender flag: state what a lender with the flag off sees after the PR. An error fallback must not route every lender into the new path, and an analytics event must not count lenders with the feature off (#4309, #4736).
- **A removal is proved by a replay, not a count of routes.** When a PR removes an engine, a fallback or a routing arm so that older config vintages reach another path, a census of where rows route is not evidence. Ask for a replay of open offers per lender, box and vintage through revalidation, with refusals reported by reason (#4612 → #4744: 6,759 offers "routed to the catalog" and could not be priced there).
- **What closes a rollout or oldest-data finding** is a code change, or a replay or prod query that exercises the path. A count, a sign-off step in the ops section, "intentional" or "accepted as tech debt" does not close it: carry it as open.
- A data migration that skips some parents skips their child rows too. Say what happens to in-flight records (#4122, #4969).

## Pass: auth-tenant
- Every server action authenticates in middleware (`authActionClient`); a new bare `actionClient` is a finding.
- Tenant, lender and staff ids come from the session (`ctx.subject`), never from `parsedInput`.
- Every load by id is scoped to the caller's lender or organization.
- Judge each exported action on its own: a guarded sibling in the same file proves nothing about the others.
- **In the first review, list every server action and tRPC procedure the PR adds or changes, and state each one's lender check and loan-visibility check.** A pricing or settings permission without loan visibility, a session organization used to write its parent lender, or a task or child id not bound to the lender is a finding. These were found in round 2 or later on code that had been in the diff since round 1 (#4665, #4202, #4285, #4722).
- Redirects, callback URLs and absolute links are built from a configured origin, never from `Host` or `X-Forwarded-Host`.
- Lists and pickers fed by a new query filter by lender, product and archived or inactive state.
- Trace the caller before claiming a leak.
- A child id from the client is bound to **this loan**, not to the loan's entity or lender: entities are reused across loans (#3461 → #4536).
- **A permission that opens a blocked state** (data lock, closed status): grep the client gates that encode the old rule (`checkIfLoanApplicationIsSendable`, `getPreviewResizeBlockReason`, `getResizeBlockReason`). For each server action the PR opens, name the button that reaches it: enabled for a holder, a shown reason for a non-holder (#3741 → #4738).
- Webhook handlers reject a request when the signature header or the secret is missing. "Verify only if both are present" accepts forged events. Check the vendor's documented signing scheme (#1835 → #2569).
- Borrower PII (SSN, extraction payloads, document fields) is never written to logs. A bot "potential PII leakage" comment on a logger call is a finding until it is fixed (#1176 → #2307).
- A new optional parameter guarded by an early return (`userId?` … `if (!userId) return`) silently disables every caller that doesn't pass it. List the callers (#1368 → #1606).

## Pass: audience
Lender revenue (spread, YSP, broker comp, margins) and lender-specific UI must never reach borrowers, self-serve borrowers or other lenders. Require a test that proves the gate.

## Pass: side-effects
- (F1) Notifications, emails and events fire only on a real state change, never on every save. Recipients are deduplicated.
- A change to who receives a notification says whether the new audience is added to the old one or replaces it. Existing subscribers (alert lists, shared inboxes) who would stop receiving it are a finding unless the spec says so.
- For each new catch, fallback or background step, state what the user, the activity feed and the audit log show on failure. A catch that resolves as success defeats retries. A per-lender loop isolates each lender's error: one lender that keeps failing must not stop the run for every lender after it (#4181, #4202).
- An audit or activity row that references an entity is written before that entity is deleted, or keeps the id in metadata instead of a foreign key. "The logger swallows the error" hides the lost row; it is not a safety net.
- **Every refused human action writes an audit row.** When a save, lock, send, transfer, conversion or approval by staff or a borrower can now be refused, the refusal writes one audit row with the ids and the reason, outside the transaction that rolls back. A log line or a toast is not an audit row; a missing one is `blocking`.

- **Vendor calls in retried or polled Inngest steps.** For each vendor call in a function with retries or a self-re-enqueueing poller (DocLab, Velocify, Reggora), name the terminal answers and the retryable ones, and what ends the loop for each. A create or trigger call needs a claim persisted before the call and a `NonRetriableError` once the vendor has answered. A closed status table needs the vendor's documented list and a tested policy for an unknown value. "Retry-safe" is not evidence (#2686 → #4717; #3235 → #4773, #4780: 130+ generate calls for one package; #3513 → #4906: duplicate leads). A retry loop added on a reviewer's request needs the same review.
- **One action, paired records.** A frozen record (lock confirmation, audit row) or one of a pair of stored values (a fee row and `cashToClose`): trace the whole user action. Does anything reprice the offer after the record's transaction? Do the paired writers select the same packages? How many times does one action call the primitive that writes the row (`mintOfferChildVersion`), and with which actor? Ask for an action-level test: one edit on a loan with N offers gives N entries, the staff actor, and totals that agree (#3598 → #4666, #3312 → #4751, #4888 → #5248).
- **Proxy facts.** A notification, metric or status gated on `sentAt`, loan `status`, `sortingStatus` or `extractionFileId`: ask what fact the reader really wants. `sentAt` is never cleared, so several packages on one loan have it; the current one is the selected offer's package or the last-sent pointer. A new writer of `LoanApplication.status` breaks every reader that used DRAFT to mean "nothing sent" (#4734 → #5150, #1115 → #4854, #3837 → #4735, #3630 → #4718).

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
- **Shared selects.** A relation, a `_count` or a bare `include: true` added to `LOAN_APPLICATION_INCLUDE`, a pipeline or kanban select, or a report select: open `schema.prisma` and confirm an index on each key and filter column; select named display columns where the model carries JSON config; leave per-row JSON blobs out of list reads. These payloads reach client components that brokerage users open (#4995 → #5164: board p90 about 5 s → 14 s; #1115 → #5090: stage rule JSON in brokerage browsers; #4085 → #4787).
- A timer that calls `router.refresh()` skips a tick while the previous refresh is pending; a `connect` with an automatic caller joins the in-flight attempt (#4085 → #4787, #3092 → #5191).
- **Identifiers are not numbers.** An export or transform that turns a display string into a typed cell with `Number()`: ask which fields reaching it are identifiers (MERS MIN, loan numbers, EIN). More than 15 significant digits stays text. A vendor Number field gets a plain number, not display text (#4432 → #4650, #1835 → #4861).
- A required string behind a select or combobox whose form default is `""` carries `.trim().min(1)`; a required-message on `z.string()` fires only for `undefined` (#525 → #5228).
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
- **A library major upgrade changes schemas the diff does not touch.** On a zod (or other validation or serialization library) major upgrade, grep `packages/inngest/src/types.ts` for non-optional `z.any()` / `z.unknown()` keys and ask for each event to be tested through a JSON round trip: producers validate before transport, consumers after (#4615 → #4716: the rules-engine pass on field-change events did not run for 4 days).
- **Decision table.** When behaviour depends on an enum or on two or more switches, ask for the full table in the PR and a test per row. Flag `x !== ONE_MEMBER` over an enum, an override that skips the whole evaluator (`if (!override) { evaluate… }`), and a fallback to another owner or branch the table does not name. Examples: `citizenshipStatus` → Foreign National (#2067 → #4632: Permanent Residents priced as Foreign Nationals for about 7 months); lock-before-consent skipping required lock documents (#2461 → #4764); Include brokers × brokered loan in automatic sends (#4684 → #4911); session × claimed draft in self-serve (#3406 → #5206).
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
  - anything under `apps/cre-*` or Mission Control;
  - hex colours in a react-pdf `StyleSheet`, where theme tokens are unavailable (#4503);
  - a lender-picked palette map once an owner has accepted it: escalate once, do not report it again (#4385).

### Verdict class owners
For a `Verdict class:` line (the skill's Premise stage), name as owner the human reviewers requested on the PR; if none are requested, name the requester and say a money-path or migration owner must still be added. Money-path lines also say whether the prod-copy replay and the approver record (Pass: pricing) are in the PR.

### Escalate design drift (`escalations`, verdict `gated`)
Add one `escalations` line per trigger the PR meets. Name the screens affected and the component you expected, so the owner can decide in one read:
- **A new visual pattern** with no match in `@jo/gui` or `@jo/shared-components`: a new `packages/gui` component, or an app component with a look of its own that the PR argues can't be shared.
  - A wrapper that only adds behaviour (drag and drop, keyboard, data) around existing components is not a new pattern.
- **A deliberate exception to a written UI rule** that the PR argues for. That means a reference layout (settings = Alerts, page = `Page` + `ContentHeader`, tabs = underline) or a drift-table row. Report the drift finding too.
- **A change to how a shared `@jo/gui` component looks** (variant styles, tokens in `styles.css`) that moves existing screens. An opt-in variant or prop that leaves the default unchanged doesn't count.
- **A change to an existing screen's layout** (a new region, column or side panel; sections moved) when the description neither links nor embeds a design or a before/after screenshot.
  - A design that is only mentioned ("per the Figma") doesn't count.
  - Data-driven content, such as which board lanes or table rows render, is not layout.
- **An app-local presentational component**, even one the PR never calls a pattern: an option card, row, tile or oversized search field built from raw elements, or from `@jo/gui` components restyled through `className` (height, radius, shadow, background).
  - Example: `OptionCard` and the `h-12 rounded-xl shadow-xs` search `Input` on the new-loan Sponsor/Guarantor card (jo-loans #3694), where `Item` and `SearchInput` already existed.
- **UI in a PR that says it has none.** The title or description says docs only, indexes, backend or no application code, and the diff touches the design-drift scope.
  - Run this pass on the diff, never on the description. A squashed stack is reviewed on its full diff against `main`, including UI that merged into a stack branch without a review.
- **A change to the UI rules themselves** that loosens them: `packages/gui/CLAUDE.md`, `docs/review/ui-patterns.md`, the tripwire scanner, or a raised count in its baseline. Tightening them, or lowering a baseline count after a migration, doesn't count.

Harness adds the count trigger (five or more verified design-drift findings) itself, so don't write a line for it. Escalating doesn't replace the findings: report every drift finding as usual.

A design escalation is a merge hold (jo-loans `docs/review/ui-patterns.md` § "Visual sign-off"). Say so in the escalation line: the PR waits for glebovsky's approval on GitHub with before/after screenshots in the description. An engineer's approval doesn't clear it. Write the login plain, never `@glebovsky`: a mention emails him on every escalated PR, and the author requests his review anyway.

## Pass: ui-state
QA found more of these than any other kind of defect the review missed: a write that leaves another view stale, a widget default nobody tested, a value that changes on a round trip.
- **Every write names what refreshes.** For each mutation, server action or `router.refresh()` the PR adds or changes:
  - list every view that shows the written value: client `useQuery` keys, header chips, sibling cards, local component state;
  - name what updates each one after success: an invalidation, a refetch, or the returned row;
  - remember that `router.refresh()` re-renders server components only; it does not refetch client `useQuery` data.

  A view with no named update is a finding. Ask for a test that performs the write and asserts the other view without a reload (ONE-1905 on #5444: an archived quote stayed in the Quotes list until reload; ONE-1942, ONE-1859, ONE-1841).
- **Third-party UI widgets: name the default you inherit, and test through the widget.** This covers a new react-awesome-query-builder field or operator, a cmdk list, a sonner toast call, a drag-and-drop callback, and an input that commits on blur. Name the library default the code inherits and what the user sees:
  - raqb's `defaultOperator`, and `validateValues` on a half-filled value;
  - `toast.dismiss()` with no id;
  - a trailing `onDataChange`;
  - commit on blur.

  A test that sets the stored value directly and never drives the widget is a `test-gap` (ONE-1874 on #5394, ONE-1938 on #5454, ONE-1885).
- **Values survive the round trip.** For each field the PR saves and reloads, walk it: open, save unchanged, reopen. The stored value must not move. Name:
  - the stored unit and the displayed unit (fraction or percent);
  - how 0, false and blank stay distinct in the form, the export and the API;
  - whether the column's precision holds what the UI shows (`Decimal(5,3)` stores 1.75 points as 1.8);
  - where rounding happens: once, at the stated step.

  QA found 12 defects of this kind (ONE-1908 on #5278, ONE-1620, ONE-1896, ONE-1948).

## Pass: help-content
Help articles, What's new and release notes are product surface that lenders read. The CI link check only proves a slug exists.
- Every link resolves to a *published* article. A `draft` article 404s in the portal.
- Every menu, tab and setting name exists in the current navigation. A PR that renames UI greps `content/help` and the release notes for the old names, and fixes them in the same PR.
- Every claim of behaviour ("use is empty", "shows a Draft archived toast") is true in the code at head. Quote the line that does it.
- Removing inline links must not drop a lender-only article out of the Related cards, and anchors must still land after lazy images load.
- QA found 6 of these; the review missed 5 on PRs it had reviewed (ONE-1862 and ONE-1863 on #5360, ONE-1883 on #5402, ONE-1873 on #5381, ONE-1890 on #5420).
- Severity: `non-blocking`, except a link to a draft or deleted article on a page lenders open, which is `blocking`.

## Always
- **Field meaning or source changed (D2):** list every writer and reader (Prisma models, services, actions, mappers, snapshots, exports such as boarding tapes). Any left on the old shape is a finding.
  - **The same goes for a new value of an existing thing:** a driver, enum member, discriminator, rule field, include or event. Grep every consumer outside the diff, and name each one you checked.
  - This was the most common miss in a year of fixes, at 50 of 196 traced bugs. The consumer that was never updated is almost never in the diff.
- **Open bot findings on changed lines.** Before the verdict, read every unresolved CodeRabbit, Codex, Cursor or jo-engineering finding on a line the PR changes.
  - Verify each one yourself. If it holds, report it as your own finding, with the bot's comment as evidence.
  - In 22 of 196 traced bugs, a bot flagged the defective hunk before merge and the PR merged anyway, sometimes with a BLOCKING or Major label.
  - A bot approval that calls something "correct" or "sound" is not evidence that it is.
- **Package boundaries:** apps do not call Prisma directly from `apps/*/actions/`; domain logic lives in `@jo/loan`, `@jo/lender` or `@jo/borrower`. `@jo/database` scripts must not create a cycle with `@jo/loan`.
- **Delivery rules:**
  - a behaviour change updates `docs/features/` in the same PR;
  - **when the PR names a spec, compare the code with it:** the permission gate, the user-facing copy and the spec's out-of-scope list. A divergence is a finding unless the spec is updated in the PR (#4626, #4687, #4738);
  - a missing spec, or a spec and plan in the same PR, is never a thread and never blocking. Say it once in the first review's body, then drop it. Authors declined it on 24 threads across 10 PRs ("spec gating is not part of our process"), 13 of them one finding repeated on #5139.
- **Construct the second case.** Before endorsing a predicate or a write, name the second instance and say what the code does for it: the second sent package on the loan, the second call to the primitive in one action, the second property, the path that skips this gate. Reviews that read the right code and passed it praised structure ("the layering is right", "the audit writes sit where the writes happen") without doing this (#4734 → #5150, #4888 → #5248, #3837 → #4735, #4185 → #4789).
- **A Not verified item on a money or rollout path holds the verdict.** If it needs production data to settle, start its line with `Holds:` so the status is `gated`, never `ready`. On #5452 the deploy question for `offer-selected` was listed under Not verified, the PR was approved, and the notification shipped with placeholder text (ONE-1903). Carry it through every incremental round until someone answers it; do not let it drop (#4614 was `merge-ready` with the affected population listed under Not verified; #4995's unverified performance item vanished in a 40-minute re-review).
- **When a finding is accepted, list every other member of its class in the PR.** A fix at one sibling is where reviews stop (#3461 → #4536, #3211 → #4706, #3630 → #4718).
  - The sweep names every product family the mechanism serves: DSCR, Bridge, self-serve and quick size. For each one, say "checked at `path:line`" or why it does not apply. On #5434 the review flagged the lost cap refusal in the self-serve wrappers, but Bridge's "Request Exception" path dropped the same error (ONE-1906).
- **Ask whether the action should happen, not only whether its records agree.** When the send, the write or the charge is itself questionable for some setting, say so; do not prescribe making the copy match the send (#4684 → #4911: three findings on the same cell, each fixed as copy or attribution).
- **Answered findings stay answered.** A finding the author or an owner answered with a reason (declined, a product decision, a ticketed deferral) is not raised again on code that has not changed. Carry it as one line in the review body. 30 of 132 declined Harness threads repeated an earlier thread on the same PR (#5139 ×13, #5223 ×6, #4385 ×3).
- **A guard needs a test that can fail (G1).** For each new guard, filter or lock, name the test that fails when it is removed or negated. A success case that skips the new branch, or a lock test on one connection, does not count (#4469: "negating `borrowerIsOnLoan` would still pass this suite").
- **The title and description describe the diff.** After rework, check counts, gates claimed and release steps. The title becomes the squash commit subject (#5006, #5008).
- **Dormant code is removed, not shipped off.** A disabled feature that still ships a cron, a column and unreachable code is a finding (#4196).
- **Audit log:** lock-extension lifecycle actions (extend, unlock-reset, re-lock) write an audit-log entry, not only an activity event.
