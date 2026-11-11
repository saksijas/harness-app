# platform review checklist

Read the merge-base copy of `.claude/skills/platform-review/SKILL.md` among your guidance files. Its tier and readiness rules are this repo's law:
- Re-derive the tier from the diff. A table, migration, package, app, permission code, config kind, event type, auth path, `*.contract.ts` or `@jo/types` entity makes it tier 3, whatever the body says.
- Report a missing gate (tier line, stated evidence, live ticket, overlapping PRs) as one `scope` finding. You give no verdict beyond the text verdict.

## Pass: migrations (`packages/db/drizzle`, `packages/db/src/schema`)
- Every new `.sql` file has a `meta/_journal.json` entry whose `when` is greater than every existing entry, and whose `idx` is monotonic.
- An enum `ADD VALUE` is not used by a later migration in the same deploy batch, because deploy migrates in one transaction.
- A new column that code reads as a state discriminator (`IS NULL` / `IS NOT NULL`) ships with a backfill or a legacy-row test.
- Date-ranged partitions have at least 60 days of runway, or the test template calls the runtime partition creator.

## Pass: deploy-surface
- Every required config key read on an app's boot path exists in that app's infra env or secrets. That includes keys read only inside a branch that a newly injected secret turns on.
- Every new AWS SDK call has its IAM action on the running role. Catch-and-log around provisioning calls hides a missing permission.
- The change leaves each deployable able to boot. Watch for unbundled `.ts` exports, several Temporal `workflowsPath` bundles in one process, and changed default ports or hosts that infra already sets.
- A module with a CLI entry guard (`import.meta.url` compared with the process path) must not be reachable from a bundled server entry: the bundler can inline it and the guard then runs at boot. Keep reusable logic in a guard-free module and the CLI wrapper imported by nothing.
- A secret or vendor key read from a new env var is projected into every deploy manifest that runs the code: api, workers and preview environments, not only the one the author tested.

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

## Pass: auth-tenant
- Area gates built from section predicates are tested with a tenant org admin holding `*` and `isPlatform=false`.
- Every load by id in an action path filters by organization and compares it to the actor.
- **Confined session kinds** (preview, impersonation, "view as"): a session confined only by having no grants still passes every route that checks authentication but not grants. Enumerate those routes and require each to refuse or be safe for that kind; prefer deny-by-default at the route adapter with an explicit admit list, and a test that walks every registered route with that session. Check which host and path the session cookie lands on, that it never replaces the user's own session, and that an exit path restores it. One leaking route found means sweep them all.
- After routes move to a new authorization model, every leftover guard still matches the design (for example, the request host must no longer decide access) and every input it reads is actually populated by a caller.

## Pass: ui-primitives
- `packages/ui/src/styles/global.css` and theme files are app-wide, never "playground-scoped". Flag duplicate `html[data-theme=…]` blocks, `background` shorthand overriding `background-clip`, and light-only colour tokens without a dark override.
- Dialog and modal layout needs a real-browser (WebKit) check. `flex: 1` inside a fit-content `<dialog>` collapses in Safari.
- Components that wrap native `<dialog>`, a MutationObserver or custom-element upgrade need async-event tests or a real browser; happy-dom events are synchronous.
- Fetches triggered by render or mount need a single-flight guard and a timeout.

## Pass: ui-state and workflow gates (`apps/web`)
- For each terminal UI state of a gate (signed, skipped, declined), check the server's resolution rule. If the gate can stay unresolved in that state, the UI offers the action that resolves it.
- A state fold that maps a failure status to "in progress" has something that retries it, and Retry handles every failure state the UI shows it for.
- A save path that sanitises or strips invalid fields refuses the field the user is changing with a visible error; it never silently saves defaults. Ask for a test that sends an invalid patch.
- `refresh()` on a cache with sequence-fenced reads waits for the newest read, not the one it started if that read was superseded.
- A render that replaces interactive elements by `innerHTML` on blur or change can eat the next click. Redraw only when the content changes.
- Hit-testing: when handles and an overlay share a stacking context, the handle stays the hit target where the overlay's hit bands overlap it.

## Pass: side-effects and seeds
- A re-run that changes nothing publishes no event and writes no audit or provenance row. Test it against legacy rows with NULL provenance.
- Seeds, deploy jobs and ops scripts that allocate config versions leave operator drafts alone, and every publisher of the same scope (including the product's own publish path) takes the same lock.

## Always
- **Review by real content.** A PR titled "docs" or "spec" that carries code is reviewed as code.
- **Oversized PRs.** Above 10k added lines, review migrations, config, authz and contracts first.
- **Fixes are code.** A commit that answers an earlier finding is reviewed for its own failure modes. Require a behaviour test, not an attribute test.
- **Duplicates.** A second implementation of something that already exists on `staging` is a finding.
- **Integration branches.** A PR into a long-lived demo or integration branch ships to preview users. Review it to the same bar as `staging`, and on a very large PR cover auth, contracts and side-effects seam by seam before UI.
