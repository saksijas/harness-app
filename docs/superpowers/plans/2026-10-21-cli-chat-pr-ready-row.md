# Chat: PR-ready buttons on the same line as their text

**In short:** in the Chat thread, a "PR ready: …" row shows its title and its three buttons on one line.
**How:** CSS for the delivery card in the thread only; a long title is cut with "…", and buttons wrap only when they can't fit.
**Proof:** a new Look test (seeded with two live PRs) checks the single row at desktop width and the wrap on a phone, and the screenshots are refreshed.

Mockup: `.switchboard/mockups/pr-ready-one-row.svg` (before, after on desktop, after on a phone).

## What changes and why

The operator's screenshot shows each "PR ready: <title>" row in Chat with Review / Open PR / Ask for
changes on a second line, right-aligned. They want the title on the left and the buttons at the right
end of the **same** row.

Today the delivery card is the full (non-compact) `DecisionCard`
(`switchboard/web-ui/src/components/DecisionCard.tsx:175`), built in `Chat.tsx:342-371`:

```
article.action-card.action-delivery
  header.action-head   (avatar, StatusRing, h3.action-title)
  div.action-choices   (3 buttons; margin-top, justify-content:flex-end)  ← a block below the header
```

Both children are block-level, so the choices always start a new line (`styles.css:2381-2387`).

The change:

1. **In the Chat thread only** (`.chat .messages li.approval-item .action-card.action-delivery:not(.resolved)`),
   make the card a wrapping flex row:
   - card: `display:flex; flex-wrap:wrap; align-items:center; column-gap: var(--s3); row-gap: var(--s1)`;
   - `.action-head`: `flex: 1 1 12rem; min-width: 0` (basis 12rem: the buttons drop below only when
     12rem of title plus the buttons no longer fit, so the title shrinks first);
   - `.action-title`: one line, `white-space:nowrap; overflow:hidden; text-overflow:ellipsis`
     (replaces `overflow-wrap:anywhere` in this scope);
   - `.action-choices`: `flex: none; margin-top: 0` and, when it has wrapped, the same
     `justify-content:flex-end` as today, so the wrapped buttons stay right-aligned;
   - with a mouse (`@media (pointer: fine)`), the three buttons are `min-height: 32px` to match
     the slim decision rows of CLI Chat Task 5 (`styles.css:3330-3332`); on touch they keep
     `var(--tap)` (44px).
   On a 390px phone the body column is ~290px, narrower than the three 44px buttons, so the
   buttons wrap below the title there. That is the "last resort" the brief allows.
2. **Full title on hover:** `DecisionCard` renders `<h3 className="action-title" title={title}>`,
   so a title cut by the ellipsis can still be read. The accessible name doesn't change
   (the h3 text is the full title either way).

Not changed: the resolved ("Closed · …") one-line card, compact question rows, the dock, the
Decisions panel, Home/Inbox cards, the tokens, the borderless thread frame of delivery 3, and the
card's roles and names (`article "PR ready"`, `heading /^PR ready:/` used by `e2e/rp.spec.ts:412`).
No component restructuring; the other `DecisionCard` kinds (plan gate, question, grant, task draft)
render exactly as before, because the CSS is scoped to `.action-delivery` inside `.chat .messages`.

## Files and modules

| File | Change |
|---|---|
| `switchboard/web-ui/src/styles.css` | New fenced block `/* CLI Chat Task 6: … */ … /* end CLI Chat Task 6 */` at the end of the file, after the CLI Chat Task 5 block. |
| `switchboard/web-ui/src/components/DecisionCard.tsx` | `title={title}` on the `h3.action-title` (one attribute, line 205). |
| `switchboard/tests/e2e/look_server.py` | `# CLI Chat Task 6` block: `seed_cli_ready(core)` seeds two **live** deliveries (delivered workflow, PR receipt, PR watch still watching, so `delivered(live_only=True)` keeps them): `CLI_READY_LONG = "Look-B message rows and borderless decisions in the CLI chat thread, with a title long enough to be cut"` and `CLI_READY_SHORT = "Notebooks"`. Copy `p2e_home_world.seed`'s shape (`_Seed.workflow(..., "delivered")`, `.delivered(tid, wf, n)`, `.watch(tid, url, n)` without `state="stopped"`), PR numbers not used elsewhere (e.g. 81, 82). Called from `cli_chat_world` after `seed_cli_rows`: `cli_ids["ready"] = seed_cli_ready(core)` returning `{"long": task_id, "short": task_id}`. Update the module docstring's CLI Chat world description. |
| `switchboard/web-ui/e2e/look-cli-chat.spec.ts` | `CliWorld.ready: Record<"long" \| "short", string>`; a new test (below). |
| `switchboard/web-ui/e2e/screens/look-cli-chat-ready-{dark,light}-{desktop,phone}.png` | New screenshots from the new test. |
| `switchboard/web-ui/e2e/screens/look-*.png` | Every screenshot the Look run rewrites (the two live PRs now show in later Chat/Home/wide shots). Commit what the run produces. |
| `docs/superpowers/plans/2026-10-21-cli-chat-pr-ready-row.md` | This plan, copied in (the orchestrator asked for it, as deliveries 1–3 had one). |

Stay inside the web UI files and the Look world; nothing in the 031 tasks' files.

## Order of work

1. **Seed first.** Add `seed_cli_ready` to `look_server.py` and wire it into `cli_chat_world`.
2. **Write the Look test (it must fail on today's CSS).** In `look-cli-chat.spec.ts`, after the
   CLI Chat Task 5 test, add `test("PR-ready rows keep their buttons on the title's line", …)`
   with its failure list written first, in the file's style (continue the numbering, 24+):
   - 24. at desktop width the buttons sit on a second line under the title;
   - 25. a long title wraps to more lines, or pushes the buttons off the row, instead of ending in "…";
   - 26. on a phone the title loses its single line, or a button is outside the card, or the page
     scrolls sideways;
   - 27. the card loses its name ("PR ready"), its `PR ready:` heading or one of its three buttons;
   - 28. desktop buttons are not 32px, or phone ones are under 44px.

   Shape: `seed<CliWorld>(request, "/_test/cli_chat_world")`; per scheme (dark, light), and on
   desktop at 1280×800 **and** 2560×1200 (as the Task 5 test does), go to `/app/chat`; find each
   card by `page.locator('li[data-key="d:<task id>"] article[aria-label="PR ready"]')`
   (Chat keys delivery cards `d:<task_id>`, `DecisionCard.tsx:293`; verify the `li`'s `data-key`
   while building, and fall back to `getByRole("article", { name: "PR ready" }).filter({ hasText })`
   if needed); `scrollIntoViewIfNeeded`.
   - Desktop, both cards (24): every button's bounding box vertically overlaps the h3's box
     (`button.top < h3.bottom && button.bottom > h3.top`), every button is right of the h3
     (`button.left >= h3.right`), and the last button's right edge is within 1px of the card's right edge.
   - Desktop, long card (25): the h3's computed `white-space` is `nowrap`,
     `textOverflow` is `ellipsis`, `scrollWidth > clientWidth` (it is cut), its height is one line
     (≤ 1.6 × its computed line-height), and its `title` attribute is the full text.
     The short card: `scrollWidth <= clientWidth` (not cut).
   - Phone (26): the h3 is one line high; every button is inside the card's box; `checkPage` passes.
     (Do not assert that phone buttons wrap; assert only what the brief requires.)
   - Both (27): `getByRole("heading", { name: /^PR ready:/ })` inside the card, three buttons named
     Review, Open PR, Ask for changes.
   - (28): button heights as in the Task 5 test (`Math.round(h) === 32` desktop, `>= 44` phone).
   - `checkPage(page, \`cli chat ready ${at}\`)`; `shoot(page, "cli-chat-ready", scheme, who)` at
     the default size (2560 for desktop, as `cli-chat-lines` does).

   Run `pnpm run e2e:look -- -g "PR-ready"` from `switchboard/web-ui/`: it must **fail** on 24/25/28
   before the CSS lands. Note the failure output.
3. **CSS.** Add the CLI Chat Task 6 block to `styles.css`, and `title={title}` to the h3.
   Re-run the new test until it passes in both projects and both schemes.
4. **Full Look run.** `pnpm run e2e:look` (all `look-*.spec.ts`; one world serves phone then desktop,
   so the two live PRs also appear in later specs). If an existing Look assertion counts items that
   now include the two deliveries (Home's Ready or Inbox rows, Chat card counts, the footer's
   "need you" count), update that expectation to the new number and say so in the commit message;
   don't change product code to make it pass. Commit the rewritten `e2e/screens/look-*.png`.
5. **Other suites that read the card.** `pnpm run check` (tsc + vitest: `DecisionCard.test.tsx`,
   `Chat` tests must stay green without edits), `pnpm run e2e:rp` (the `PR ready` heading at
   `rp.spec.ts:412`) and `pnpm run e2e:p2e`. From `switchboard/`: `uv run ruff check .` (look_server.py).
6. Copy this plan to `docs/superpowers/plans/2026-10-21-cli-chat-pr-ready-row.md`, commit, and open the PR with the screenshots
   `look-cli-chat-ready-dark-desktop.png` and `look-cli-chat-ready-dark-phone.png` linked in its description.

## Tests

- **E2E first (the one that proves the change):** the new Look test in
  `switchboard/web-ui/e2e/look-cli-chat.spec.ts`, against the real Look daemon world with two
  seeded live deliveries. Its artifacts are the committed `look-cli-chat-ready-*.png` screenshots.
- **Kept green, unchanged:** `src/components/DecisionCard.test.tsx` (delivery card behaviour: one card
  per task, the three buttons' actions, Closed), `e2e/rp.spec.ts`, the CLI Chat Task 5 Look test (borderless
  decision rows; its box check iterates every `.action-card` in the thread, so the delivery cards must stay
  borderless and transparent, which this change does not touch).
- No new unit test: the change is layout, which jsdom cannot measure (AGENTS.md: prefer E2E).

## Risks

- **The world grows for every later Look spec.** The two live PRs show on Home, in the Decisions
  panel and in the wide shots for the desktop run (the phone run seeds the world first). Some existing Look
  assertions may count them. Mitigation: step 4: fix only counts that legitimately changed, and say which ones.
- **Selector scope.** The CSS must not reach `.action-delivery` outside `.chat .messages` (Home/Inbox),
  nor plan-gate/question/draft cards. The scoped selector guards this; the full Look run shows the other pages.
- **flex-wrap timing.** If `.action-head` gets `flex-basis:auto`, the buttons wrap before the title truncates.
  The basis must be a fixed length (12rem) with `min-width:0`; test 24 at 1280px catches a regression.
- **Ellipsis needs a constrained width chain.** `h3` already has `flex:1; min-width:0` inside a flex
  `.action-head`. Without `min-width:0` on the head as well, the ellipsis never shows; test 25 catches it.
- **Vertical alignment.** 32px buttons beside a 28px avatar and a 15px title: `align-items:center`
  on the card keeps them centred. Check the screenshots by eye.
- **Parallel 031 work.** Stay out of non-web-UI product files; `look_server.py` is test-only and fenced.

## Build notes (where the build differs from the plan above)

- **An open card shows the full title (review correction, operator's choice).** Chat used to title a
  delivery card `PR ready: <short_title>`, and the server's `short_title` is at most 28 characters
  (`core/models.py`, `SHORT_MAX`), so it never needed cutting on desktop and hovering only repeated it.
  `deliveryCards` now titles an open card `PR ready: <full task title>`: the row cuts it with "…" and
  the h3's `title` attribute holds all of it. A Closed card keeps the short title (its layout is
  unchanged), and "Ask for changes" still uses the short title. One `DecisionCard.test.tsx`
  expectation changed with it (the heading is the full title and carries it on hover). The seeded
  long title is 292 characters, so the Look test asserts the cut at 2560, 1280 and 800 with a mouse
  and on the phone, and compares the heading and its tooltip with the known full titles
  (`ready_titles` from `/_test/cli_chat_world`). At 800px the buttons still keep the cut title's
  line, which proves the title shrinks before the buttons wrap.
- **Delivered now.** `_Seed` stamps workflows at the fixed `AT` (2026-10-04), whose day the thread
  folds, so `seed_cli_ready` sets the two workflows' `updated_at` (the card's time) to now: the cards
  are today's last rows, as in the screenshot.
- **`.action-choices` is `flex: 0 1 auto; min-width: 0; margin-left: auto`** rather than `flex: none`:
  line breaking still uses its full width (so the wrap timing is the same), but a wrapped group can
  shrink to the card and wrap its own buttons instead of overflowing, and `margin-left: auto` keeps it
  right-aligned on its own line (`justify-content` alone does nothing for a group as wide as its buttons).
- **32px with a mouse needs `padding-block: 0`** as the compact buttons have: the base button's 6px
  padding makes it 38px.
- **One existing Look test changed its setup.** "Crew drawer: a needs-you pick…" scrolls the thread
  to the top so the picked card starts off screen. The open PR-ready cards above that card are now one
  row each, so at 2560×1200 it showed from the top (row 21 of 50, 822px down) and the precondition
  failed. The test now scrolls the card just past the top edge when it still shows; what it checks
  after the pick is unchanged. No count assertion needed updating.
