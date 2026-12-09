# platform review checklist

Read the merge-base copy of `.claude/skills/platform-review/SKILL.md` among your guidance files. Its tier and readiness rules are this repo's law:
- Re-derive the tier from the diff. A table, migration, package, app, permission code, config kind, event type, auth path, `*.contract.ts` or `@jo/types` entity makes it tier 3, whatever the body says.
- Report a missing gate (tier line, stated evidence, live ticket, overlapping PRs) as one `scope` finding. You give no verdict beyond the text verdict.
- **Verdict class owners.** Platform's required `verdict` check (`docs/protocol/merge.md` §3) already holds money-path, security, production-delete, migration and binding-widening PRs for a named person's approval at the head. For a `Verdict class:` line, name the class, say the `verdict` check's named person decides, and add production delete to the classes the skill lists.
- **Safety at volume.** For a parser, matcher, key handler or file intake, ask for a run over the real corpus or a fuzzer with the count (every fixture PDF, thousands of generated globs or keys), not a handful of unit cases.
- **Enforced, not just written.** When a PR adds or relies on a process gate (a required check, a ruleset, CODEOWNERS, a protocol rule), say whether GitHub or CI actually enforces it or it exists only in a doc.

## Pass: migrations (`packages/db/drizzle`, `packages/db/src/schema`)
- Every new `.sql` file has a `meta/_journal.json` entry whose `when` is greater than every existing entry, and whose `idx` is monotonic.
- An enum `ADD VALUE` is not used by a later migration in the same deploy batch, because deploy migrates in one transaction.
- A new column that code reads as a state discriminator (`IS NULL` / `IS NOT NULL`) ships with a backfill or a legacy-row test.
- Date-ranged partitions have at least 60 days of runway, or the test template calls the runtime partition creator.
- Partition upkeep runs on every way a database comes up (fresh, API-only, restored), not only where a job happened to run first (#75 → #1145).
- **A hand-written guard fails closed.** A CHECK on a JSONB key (`col->>'kind' IN (...)`) is NULL when the key is absent, and Postgres accepts a NULL CHECK: it must test type and presence. A BEFORE row trigger with an `IF NOT FOUND THEN RETURN NEW` path cannot see rows the same statement inserts later; an ownership check is an AFTER constraint trigger. When one constraint in a file is fixed, sweep its siblings (#1114 → #1307, #1238 → #2929).
- **Old pods run against the new schema.** The migration runs before the API and worker pods are replaced. A column dropped, retyped in place or moved to a new home in the same release as its new writer is a finding: expand in one release, contract in a later one, and until then the new writer also writes the old home (#2938, #3405).
- A keyset cursor or a fence token built from a timestamp keeps the column's full precision (Postgres microseconds, JavaScript milliseconds) and a unique tiebreak. `toISOString()` in a cursor or `extract(epoch …) * 1000` in a token is a finding (#132 → #3270, #2270 → #3639).

## Pass: vocabulary-renames
Run this when a PR renames deal-fact keys, thesis variables, stage names, task states or any value that is stored.
- List every column and published config version that keeps the old spelling, JSONB bags included, and every reader of each. Each reader converts on read through the key map (`canonicalFieldKey`, `canonicalCondition`, `withCanonicalConditions`), or the data is migrated, or the write is refused. A reader that uses the stored spelling as written is a finding.
- **A row count does not close a reader finding.** "No row has the old spelling today" says nothing about the next publish, restore or seed. The fix is in the reader (#1237 → #1541, #2251: both named before merge and closed on a zero-row count).
- A lookup by display name, or a helper that loses its targets in the rename, is a finding even when today's callers are tests (#1414 → #2994: production callers arrived one PR later).
- One PR, #1237, produced four separate fixes (#1541, #1655, #2043, #2251). When you find one unconverted reader, sweep them all.

## Pass: deploy-surface
- Every required config key read on an app's boot path exists in that app's infra env or secrets. That includes keys read only inside a branch that a newly injected secret turns on.
- Every new AWS SDK call has its IAM action on the running role. Catch-and-log around provisioning calls hides a missing permission.
- The change leaves each deployable able to boot. Watch for unbundled `.ts` exports, several Temporal `workflowsPath` bundles in one process, and changed default ports or hosts that infra already sets.
- A module with a CLI entry guard (`import.meta.url` compared with the process path) must not be reachable from a bundled server entry: the bundler can inline it and the guard then runs at boot. Keep reusable logic in a guard-free module and the CLI wrapper imported by nothing.
- A secret or vendor key read from a new env var is projected into every deploy manifest that runs the code: api, workers and preview environments, not only the one the author tested.
- A new top-level API mount that outside callers reach through the web origin (webhooks, callbacks) has its `handle` block in `apps/web/Caddyfile`. A URL shown to the user that the proxy does not forward is a finding (#99 → #2432: deliveries got 405).
- A dependency wired to a stub that throws, on a path that runs for every request or message, is a finding whatever the PR calls it (#132 → #2932: every inbound deal email ended `failed` from 2026-07-27 to 2026-11-16).

## Pass: contracts
- A vendor connector is written against the vendor's real spec and has a contract test on a recorded fixture.
- Every query parameter a link or `goto()` sets has a reader on the destination page.
- A changed loader filter is checked against the seed data it loads.
- A decision function transitions state for **every** outcome, not only the one the author tested.
- A user-correctable field round-trips: correct → recompute → the stored value changes, or the API rejects the change.
- A config that adds a required key to a declared shape (offer shape, form schema) has a producer that can emit that key. Trace the surface that fills the shape; a required key nothing can send blocks the flow. Ask for an end-to-end test that the new config's flow can submit.
- When a shared schema gains a non-scalar field, or a fallback widens the type of a value, grep the generic consumers (admin editors, serialisers, formatters) and confirm each round-trips the new type and never reaches `String(obj)`.
- When a second source starts feeding a view, every derived flag computed from the first source (empty states, warnings, conflict markers) reads the new source too.
- When values are normalised in a renderer, check the upstream code that compares or flags the same values (dedupe, conflict detection) runs on the normalised form.
- Every path that stores a user-typed percentage stores the unit its readers expect (fraction or whole percent). Test 5% on each path.
- A read path written as "every document role except X" is enumerated: no remaining role may describe a different entity (sponsor, comps, models) than the subject.
- Prompt and guidance strings are model input. A concrete example figure in one can leak into generated output.
- **Prompt, stored schema and validator agree.** For a key validated by a structured schema, the text the model receives names every required item key exactly as the schema does. Every rule a deterministic validator applies to model output is stated to the model and satisfiable from what the extractor stores. Ask for a test per value spelling (negatives, `745+`, table text), built from a real document and not a hand-written fixture. Every callee error code has a retry bucket (#392 → #3207, #2834; #2373 → #3178, #3562).
- **The other half of a contract ships in the same PR.** A new event type: open the consumer's subscription list and check the test drains the event through the registered consumer. A table written to stop an action (`notification_suppressions`): the action's send path reads it. Declared error codes: a handler throws each. A new defaulted parameter on a shared helper: grep every caller. A terminal review state: every later writer resets it (#203 → #1490, #133 → #1233, #217 → #1983, #418 → #1236).
- **A structured value is formatted by its named keys.** `Object.values(x).find(isNumber)`, a first-entry pick or a `String(value)` fallback is a finding: the figure then depends on key order (#692 → #773, #304 → #3415: a credit-box gate showed the loan amount as sponsor liquidity).
- **A route that drops keys and answers 200 is a finding.** Compare the keys a surface can send with what the route accepts (`CLIENT_WRITABLE_DEAL_FIELD_KEYS` after `canonicalFieldKey`); a control the route will drop must not be offered (#1919 → #3192).

## Pass: auth-tenant
- Area gates built from section predicates are tested with a tenant org admin holding `*` and `isPlatform=false`.
- Every load by id in an action path filters by organization and compares it to the actor.
- **Confined session kinds** (preview, impersonation, "view as"): a session confined only by having no grants still passes every route that checks authentication but not grants. Enumerate those routes and require each to refuse or be safe for that kind; prefer deny-by-default at the route adapter with an explicit admit list, and a test that walks every registered route with that session. Check which host and path the session cookie lands on, that it never replaces the user's own session, and that an exit path restores it. One leaking route found means sweep them all.
- After routes move to a new authorization model, every leftover guard still matches the design (for example, the request host must no longer decide access) and every input it reads is actually populated by a caller.
- **List each arm of an org-scoped `authorize`.** Every arm that returns true tests staff membership of that org or platform membership. A borrower link, a party admission or an invite never admits to an org-level read on its own (#44 → #1485, open about 137 days).
- **A public route that creates a session or writes credentials:** say what proves the caller is that user. An invite-accept that sets a password must refuse an address that already has an account (#44 → #2070: account takeover, open about 143 days; review only noted a missing rate limit).
- **A new value in an enum that generic routes take from the path** (a vendor, a kind, a role) is checked against every generic route, writes included. Filtering it out of the list read is not a gate (#1732 → #2046: any lender admin could configure the internal-only vendor).
- **A second door to an existing action** (a new route onto an engine action, a worker acting for a session, a tool-result replay) applies the first door's checks exactly: the extra permission code, the person checks and the same active-member test (#3071, #3312).

## Pass: ui-primitives
- `packages/ui/src/styles/global.css` and theme files are app-wide, never "playground-scoped". Flag duplicate `html[data-theme=…]` blocks, `background` shorthand overriding `background-clip`, and light-only colour tokens without a dark override.
- Dialog and modal layout needs a real-browser (WebKit) check. `flex: 1` inside a fit-content `<dialog>` collapses in Safari.
- Components that wrap native `<dialog>`, a MutationObserver or custom-element upgrade need async-event tests or a real browser; happy-dom events are synchronous.
- Fetches triggered by render or mount need a single-flight guard and a timeout.
- A parent that coordinates `jo-*` children reads their state by attribute, because a child that has not upgraded has no getters. App code sets a component's content through its property, never `textContent` or `innerHTML`, which detaches the node the component observes (#83 → #1602, #1454 → #1890).
- A keyboard shortcut matches the physical key on non-Latin layouts, ignores keys during IME composition, tolerates a `keydown` without `key`, and works from every text field in its scope (#2365, #2367; thin evidence: 4 PRs).

## Pass: ui-state and workflow gates (`apps/web`)
- For each terminal UI state of a gate (signed, skipped, declined), check the server's resolution rule. If the gate can stay unresolved in that state, the UI offers the action that resolves it.
- A state fold that maps a failure status to "in progress" has something that retries it, and Retry handles every failure state the UI shows it for.
- A save path that sanitises or strips invalid fields refuses the field the user is changing with a visible error; it never silently saves defaults. Ask for a test that sends an invalid patch.
- `refresh()` on a cache with sequence-fenced reads waits for the newest read, not the one it started if that read was superseded.
- A render that replaces interactive elements by `innerHTML` on blur or change can eat the next click. Redraw only when the content changes.
- A repaint that can run while a control inside it has focus (a live frame, a validation error, a reorder) keeps keyboard focus: `patchChildren` with stable keys, or a recorded control that is refocused. A drawer opened by a query param does not re-run the page init underneath it (#291 → #2205, #1886 → #2807, #3237).
- **A failed read is not an empty read.** A tile handle bound with `optional: { x: [] }` paints its fallback when the read fails. Where "failed" must look different from "none", the fallback is a sentinel compared by identity, with its own message and Retry (#2947, #2672).
- **Present, missing and empty are decided from every store that can hold the field** (`deal_facts`, an active extraction row, the rent roll, the ledger), and never painted while the slower read is pending (#286 → #1319, #658 → #778).
- A response that arrives after a newer one must not overwrite it: the read carries a generation or an abort signal owned by the function that also sets error and loading, and a successful delete or rename keeps a tombstone (#2653, #2730).
- Hit-testing: when handles and an overlay share a stacking context, the handle stays the hit target where the overlay's hit bands overlap it.

## Pass: side-effects and seeds
- A re-run that changes nothing publishes no event and writes no audit or provenance row. Test it against legacy rows with NULL provenance.
- Seeds, deploy jobs and ops scripts that allocate config versions leave operator drafts alone, and every publisher of the same scope (including the product's own publish path) takes the same lock.
- **Claim before the vendor call.** A side effect dispatches only after a compare-and-set claim (`claimInvocation`); an unconditional `markInFlight` after an open-or-get is a finding. A guard against a destructive write is re-checked inside the write transaction. A dedupe or workflow id lists every dimension. After a race fix, follow the loser one line further: "return the winner's row" must not then dispatch (#99 → #2269, #90 → #1146, #392 → #1144).
- **Lock, then read, then decide.** Transactions are READ COMMITTED. A status or token checked on an unlocked read and then written is a finding; so is a select that chose an id followed by a lock with no recheck. Two locks are taken wider first, in the order the existing writer uses (#3325, #2964, #3176).
- **No model, harness or network call inside a consumer's transaction or under a row lock.** When a PR makes one transaction's lifetime a shared bound (a commit horizon), list every handler that awaits a model or network call while holding `ctx.tx` (#1235 → #3438: 23 consumers stalled behind a three-minute model call).
- A send or order writes "requested" before the provider call and "sent" after the provider accepts, and a reconciler closes an attempt that has no invocation row (#3108, #2200).
- **A guess never goes through a human-provenance door.** A role inferred from a filename, a broker from a domain or a signer from the directory, written through a command such as `documents.setRole`, outranks the classifier for good. With no match the field stays unset; a recipient fallback is ordered, excludes archived contacts and is tied to the deal (#217 → #1294, #3140, #3144).

## Always
- **Review by real content.** A PR titled "docs" or "spec" that carries code is reviewed as code.
- **Oversized PRs.** Above 10k added lines, review migrations, config, authz and contracts first.
- **Fixes are code.** A commit that answers an earlier finding is reviewed for its own failure modes. Require a behaviour test, not an attribute test.
- **Duplicates.** A second implementation of something that already exists on `staging` is a finding.
- **Integration branches.** A PR into a long-lived demo or integration branch ships to preview users. Review it to the same bar as `staging`, and on a very large PR cover auth, contracts and side-effects seam by seam before UI.
- **A deferral is not a fix.** A defect on a money, tenant or data-loss path that the PR body, a self-review or an earlier review names and defers is a blocking finding until it has a ticket and a named owner in the PR body. Of 110 traced bugs, 13 were named before merge with no code fix and 7 more were written down as accepted gaps.
- **Diff-only is not enough.** In 37 of 110 traced bugs the missing change was in a reader, writer or caller outside the diff. For each changed producer, grep its consumers and name the ones you checked.
- **A change that only reaches new organizations** (role templates, seeded defaults, vendor catalogs, published config kinds) says how existing ones get it, per environment (#2447, #1732, #1765).
