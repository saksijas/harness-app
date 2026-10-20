# Plan: CLI-style Chat, delivery 2: full-width shell, Chat layout, CLI footer and Crew drawer

Status: approved by the operator (2026-10-20). Design: [CLI-style full-width dashboard](../specs/2026-10-20-cli-style-full-width-dashboard-design-chat-every-page.md). Five-delivery plan: [2026-10-20-switchboard-cli-style-chat.md](2026-10-20-switchboard-cli-style-chat.md). Delivery 1: [2026-10-20-cli-chat-delivery-1.md](2026-10-20-cli-chat-delivery-1.md).

**As built (notes added with the code):**
- The safe-area CSS-text check lives in `src/tokens.test.ts` ("CLI Chat safe area"): it reads `styles.css` from disk, which the node environment allows and jsdom does not.
- `look-wide.spec.ts` accepts `max-width: 100%` on code blocks: that is their existing overflow guard, not the prose measure.
- `tokens.test.ts` spells the removed page-cap token's name in two parts, so `grep -rn "page-max" web-ui/src` finds nothing.
- The crew panel's hostile-text and fallback-name tests moved to the drawer; its collapse tests went with the collapse.

**Summary (phone):**
1. Every page goes edge to edge (page caps gone, `--page-max` gone); only prose keeps a `--measure: 120ch` cap; `--fs-chat`/`--fs-mono` join the tokens.
2. Chat becomes one screen-tall flex column: one top bar (tabs + search), thread, dock, prompt, then a monospace CLI status footer.
3. The Crew panel (desktop) and Crew row (phone) are replaced by a Crew drawer, opened from the footer or the `c` key.

Sources: spec `docs/superpowers/specs/2026-10-20-cli-style-full-width-dashboard-design-chat-every-page.md` (§3.1, §3.2, §3.4, §3.5, §5 D1/D2); master plan `docs/superpowers/plans/2026-10-20-switchboard-cli-style-chat.md` (Task 1 remainder, Task 2, Task 3); delivery 1 plan `docs/superpowers/plans/2026-10-20-cli-chat-delivery-1.md`. The master plan's code blocks are the starting point; this file lists where the Builder must **deviate** from them, and those deviations win.

All paths below are relative to `switchboard/` unless they start with `docs/`.

---

## 0. Ground rules for this delivery

- **Fences.** The operator settled on `CLI Chat Task <n>` (not `chat-cli Task <n>`). Use the master plan's task numbers:
  - `/* CLI Chat Task 1 */` for the remaining Task 1 work (tokens, page caps, prose measure). Put the new tokens **inside the existing Task 1 fence** in the first `:root`.
  - `// CLI Chat Task 2` … `// end CLI Chat Task 2` for the Crew module and drawer.
  - `// CLI Chat Task 3` / `/* CLI Chat Task 3 */` for the Chat layout and footer.
  - (Python's `# CLI Chat Task 2` in `look_server.py` is the delivery 1 seed. This delivery does not touch Python.)
- **Seed.** Reuse `POST /_test/cli_chat_world` (delivery 1). Wherever the master plan says `/_test/chat_cli_world`, use `/_test/cli_chat_world`. Do **not** add `seed_chat_cli`, `STATUS_REPLY`, `LONG_PROSE` or a second route. No change to `tests/e2e/look_server.py`.
- **Look spec file name.** Do **not** create `look-chat-cli.spec.ts`. It sorts *before* `look-chat.spec.ts` (`-` < `.`), and `look-chat.spec.ts` counts the thread from the chatter down, so it must run before the CLI world's turns exist. Put the delivery 2 layout test into the existing `web-ui/e2e/look-cli-chat.spec.ts` as a second `test(...)`. Put the full-width page test in a new `web-ui/e2e/look-wide.spec.ts` (sorts after `look-cli-chat`).
- **Parallel delivery.** "Give the orchestrator real control" runs at the same time. It is backend work. This delivery touches no Python source, no migration, no API model, no `core/*`, no `orchestrator/*` and no `web/*.py`. Keep it that way.
- **Out of scope:** message-row restyle (time gutter, `›`/`●`, borderless decisions, `WorkingIndicator`/`NoticePill` dim lines: delivery 3); Markdown tables and Telegram plain text (delivery 4); ETA, snapshot timing and prompt rules (delivery 5). The `❯` prompt restyle is limited to the strip layout below (full width, top rule, no rounded box). Glyphs and the prompt marker are delivery 3.
- **Tests first** (AGENTS.md): each step writes its failing E2E/Look check and unit test first, lists the failure modes at the top, then implements.

---

## 1. What changes and why

| Area | Today | After | Why |
|---|---|---|---|
| Page width | `main` 1400px centred; `--page-max: 72rem` on Home/Tasks/Task/Issues; `.run` 780px; `.inbox-page` 720px | No caps; desktop `main` side padding `var(--gutter)` (24px); `--page-max` token deleted | Spec §3.1: half the operator's 3400px screen is dark |
| Prose | uncapped inside capped pages | `max-width: var(--measure)` (120ch) on `.markdown > :is(p, ul, ol, h3, h4, h5, h6)`, `.page-header p`, `.action-body`, `.run-details p` | Readable lines once pages are wide |
| Tokens | delivery 1's six | plus `--measure: 120ch`, `--fs-chat: 15px` (16px / `var(--fs-md)` on `pointer: coarse`), `--fs-mono: 13px`; `FONT_OK` allows `chat` and `mono` | Spec §3.1/§3.3; delivery 3/4 use the type tokens |
| Chat chrome | Tabs **and** an "Orchestrator" header with search; a "N questions need you" pill | One top bar: tabs + search icon. `h1` is `sr-only`. Pill removed | Spec §3.2 |
| Chat height | `calc(100dvh - 120px)` / `calc(100dvh - 168px)`; 780px column; `surface-1` box | Desktop: `.shell-main` is `100dvh`, `main` a flex column with no padding, Chat a flex column where only `.chat-scroll` scrolls. No `calc()` heights, no 780px caps, no box | Spec §3.2: "dark band under the chat"; one-screen flex |
| Status | none | `ChatFooter` under the prompt, monospace `--fs-xs` `--text-3`: `orchestrator on/off`, tightest account `% left` (hidden if none/stale), `● N working`, `◐ N need you`, `○ N queued`, `N PRs watched` (live only, links to newest), `last reply …`, `crew ▸` | Spec §3.2 |
| "need you" | the pill called `scroll.revealWaiting()` | the footer's `◐` button does the same: scrolls to the **oldest** `[data-waiting="true"]` item; disabled at 0; accessible name "1 question needs you" / "N questions need you" | Spec §3.2 |
| Crew | `CrewPanel` (desktop aside, collapsible, `sb.crewCollapsed`), `CrewRow` (phone nav) | `CrewDrawer` on `Sheet`: right on desktop (`--drawer-w`), bottom on phones; `j/k` inside; a needs-you pick closes the drawer and reveals the question. Opens from footer counts/`crew ▸` or `c` (chat scope, ignored while typing, listed in the keyboard map) | Spec §3.4 |
| Phones | crew row above chat; `data-wide` rules | Same one-screen flex column (fix-m4-scroll), no crew row; footer shortens to `● 3 · ◐ 1 · ○ 2 · crew ▸`; every footer control ≥44px on coarse pointers | Spec §3.5 |

---

## 2. Files

### Web UI (`web-ui/`)
- `src/styles.css`: token fence (new tokens, delete `--page-max`); delete caps in place; delete dead Chat/Crew rules; two new fenced blocks at the end (Task 1 page layout, Task 3 Chat layout).
- `src/tokens.test.ts`: `FONT_OK`; extend the CLI Chat token describe.
- `src/components/Crew.tsx` (new): shared crew code moved from `CrewRow.tsx` + `crewCounts`, `CrewList`.
- `src/components/CrewDrawer.tsx` (new).
- `src/components/Sheet.tsx`: `direction?: "bottom" | "right"` (default `"bottom"`) and `className?: string` (appended to the content class).
- `src/components/CrewRow.tsx`: deleted (`git rm`) at the end of Task 3.
- `src/components/CrewRow.test.tsx` → `src/components/Crew.test.tsx` (`git mv`); row/panel describes deleted in Task 3.
- `src/components/chat/ChatFooter.tsx` (new).
- `src/components/CapacityBar.tsx`: `export function tightest`.
- `src/pages/ChatPage.tsx`: rewritten (top bar, drawer, `c` key).
- `src/pages/Chat.tsx`: props, `sr-only` h1, pill removed, footer added.
- `src/pages/ChatCli.test.tsx` (new).
- Existing tests to update (not delete blindly): `src/pages/ChatPolish.test.tsx:150-151`, `src/pages/ChatUi.test.tsx:346` (search now lives in `ChatPage`), any `ChatUi`/`Chat*` test asserting the `.chat-head` or the pill.
- E2E: `e2e/look-wide.spec.ts` (new), `e2e/look-cli-chat.spec.ts` (second test), `e2e/m4.spec.ts:133-139`, `e2e/rp.spec.ts:407-445` (crew section), and only if they fail, the `heading "Orchestrator"` assertions in `look-chat.spec.ts:55`, `look-cli-chat.spec.ts:52`, `look-nav.spec.ts` (h1 "Orchestrator"), `m4.spec.ts:123`, `m5.spec.ts:181` (switch only that assertion to `toBeAttached()`).
- Committed screens: `e2e/screens/look-cli-wide-*.png`, `e2e/screens/look-cli-chat-layout-{dark,light}-{phone,desktop}.png`.
- `src/COPY.md:54`: `components/CrewRow.tsx` → `components/Crew.tsx`.

### Python
- `tests/e2e/artifacts/rp_browser.e2e.json`: rewritten by the rp flow after the crew section changes (the `collapsed` fact goes; see Task 3 Step 9). No Python source changes.

### Docs
- `docs/superpowers/plans/2026-10-20-cli-chat-delivery-2.md`: a copy of this plan (as delivery 1 did).
- `CHANGELOG.md`: an `### Added`/`### Changed` line under `[Unreleased]`, next to delivery 1's entry.

---

## 3. Order of work

### Task 1 (remainder): full-width pages, `--measure`, `--fs-chat`, `--fs-mono`

1. **Failing Look spec `e2e/look-wide.spec.ts`.** Start from master plan Task 1 Step 1, with these changes:
   - Seed `/_test/cli_chat_world` (it calls `chat_world`, which seeds `board_world`), then `/_test/board_world` for `board.building`. Verify each route in the list exists in the world (`/runs/r_chat_grant`, `/tasks/${board.building}`); if one does not, pick an existing run/task id from the same worlds, never add a seed.
   - Failure modes at the top: (1) a page keeps a max-width and centres; (2) prose runs the full width; (3) a long word/URL/path makes a page scroll sideways; (4) the task page's sticky Details grows past the screen; (5) a phone page changes.
   - Desktop at 2560×1200: right gap of `main`'s widest child ≤ 24+2px for Home, Tasks, Task, Run, Issues, Worktrees, Settings, Inbox (`/inbox` if routed; check `App.tsx`) and Chat.
   - Measure check: instead of relying on a paragraph longer than 120ch (the world has none), assert that the computed `max-width` of the first `.markdown > p` on Chat equals the `--measure` probe width (±1px), and that `.markdown > pre`/tables are **not** capped (`max-width: none` or ≥ the thread width).
   - `checkPage` per route; screenshots `e2e/screens/look-cli-wide-<route>-desktop.png`.
   - Run `pnpm e2e:look -- look-wide.spec.ts`: desktop fails on the right margin.
2. **Failing token test.** In `src/tokens.test.ts`:
   - `FONT_OK = /^(var\(--fs-(xs|sm|md|lg|xl|chat|mono)\)|inherit|1em|max\(16px, 1em\))$/`.
   - Extend `TOKENS` in the "CLI Chat size tokens" describe with `--measure: 120ch`, `--fs-chat: 15px`, `--fs-mono: 13px` (once, in the first `:root`, inside the Task 1 fence, not in light blocks, not after the fence).
   - New `it`: `--page-max` appears nowhere in `styles.css`; `--fs-chat` has exactly one override, `@media (pointer: coarse) { :root { --fs-chat: var(--fs-md); } }`, inside the token fence.
   - Update the describe's comment to cover the new failure modes.
3. **Tokens.** In the Task 1 fence of the first `:root` add `--measure: 120ch; --fs-chat: 15px; --fs-mono: 13px;`. Next to the existing `--gutter` override (inside `/* CLI Chat Task 1 */` before `/* end tokens */`) add the coarse `--fs-chat` override. Delete `--page-max: 72rem;` from line 39. Update the header comment (lines 7-8) to list the new tokens.
4. **Remove the caps in place** (master plan Task 1 Step 5): `main` (drop `max-width: 1400px; margin: 0 auto`), `.home-page`, `.tasks-page` (delete the rule), `.inbox-page` (720px), `.run` (780px), `.task-page`, `.issues-page`. `grep -n "page-max" src` must return nothing afterwards.
5. **Append** a `/* CLI Chat Task 1 */` block: `@media (min-width: 1024px) { main { padding: var(--s4) var(--gutter); } }`, the prose `max-width: var(--measure)` selectors, `main { overflow-wrap: anywhere; }`.
6. `pnpm check`, `pnpm e2e:look`. Other Look specs must stay green; if a count-based Look spec shifts, change the spec's selector, never the world.

### Task 2: Crew module, Crew list and drawer

Follow master plan Task 2 Steps 1-7 with these changes:
1. `git mv src/components/CrewRow.test.tsx src/components/Crew.test.tsx`. Write the failing tests from master plan Step 1 (`crewCounts`, drawer order, `j/k`, needs-you pick closes and scrolls). Add one more: **focus returns** to the opener when the drawer closes with Escape (render a button that opens it, press Escape, expect the button focused).
2. `Crew.tsx`: move `CrewItem`, `noteOf`, `noteFor`, `crewOrder`, `revealQuestion`, `useCrew` (exported), `Avatar` (exported), `labelOf`, `onOpen` out of `CrewRow.tsx` unchanged with their fence comments; add `CrewCounts`, `crewCounts`, `CrewList` (master plan code). `CrewRow.tsx` keeps only `CrewRow`, `CrewPanel`, `readCollapsed`, importing from `./Crew`, until Task 3.
3. `Sheet.tsx`: `direction` and `className` props; `Drawer.Root direction={direction}`; content class `new-sheet sheet-${direction === "right" ? "right" : "bottom"}` plus `className`.
4. `CrewDrawer.tsx`: master plan code, passing `className="crew-drawer"`. CSS (in Task 3's block): `.sheet-right.crew-drawer { width: min(var(--drawer-w), 100vw); }`.
5. `pnpm check` green, commit.

### Task 3: Chat edge to edge, the CLI footer, the drawer in place of the panel and row

1. **Failing Look test** — a second `test(...)` in `e2e/look-cli-chat.spec.ts`, "Chat layout: one top bar, CLI footer, Crew drawer". Failure modes at the top (spec §5 D2 plus the review gaps):
   1. a second header/"Orchestrator" card or the needs-you pill survives;
   2. the thread does not reach the right edge, or a band sits under the footer (1280 **and** 2560);
   3. the last message is hidden behind the dock, prompt or footer (1280, 2560, phone);
   4. the crew panel or the phone's crew row is still there;
   5. the drawer does not open from the footer or with `c`, Escape leaves it open, or focus is lost on close;
   6. `c` typed in the composer opens the drawer;
   7. `a`/`d` answer the docked decision while the drawer is open;
   8. "need you" scrolls somewhere other than the oldest open decision;
   9. the footer counts disagree with `/api/overview`;
   10. on a phone: a footer control under 44px, or the footer under the tab bar / outside the safe area.

   Checks, for each project (phone 390×844, desktop at 1280×800 then 2560×1200), dark and light:
   - `page.locator(".chat-head, .need-pill")` count 0; exactly one `[role=tablist][aria-label="Chat views"]` and one "Search chat" button, both inside `.chat-topbar`. (1)
   - Desktop: `innerWidth - .chat-scroll.right ≤ 1`; `innerHeight - .chat-footer.bottom ≤ 1`; `document.documentElement.scrollHeight - innerHeight ≤ 0`. (2)
   - After load (opens at latest): the last `ol.messages > li` bottom ≤ the top of the first of `.decision-dock`/`form.composer` (whichever is higher), and it is `toBeInViewport()`. (3)
   - `complementary "Crew"` and `navigation "Crew"` count 0. (4)
   - Click `crew ▸` → `dialog "Crew"` with ≥1 link; Escape → count 0 and `crew ▸` is focused. Blur, press `c` → dialog visible. (5)
   - While the drawer is open: record `/api/approvals` (or the dock's "1 of N" text) and the conversation's waiting count, press `a`, then `d`, close the drawer, assert both unchanged and no `POST` to an answer route was made (`page.on("request")` filter on `/answer|/allow|/deny`; verify the actual route names in `api/queries.ts`). (7)
   - Composer: click, type `c` → value `c`, drawer count 0; clear. (6)
   - Click the footer's need-you button (name `/questions? needs? you$/`): the first `[data-waiting="true"]` item in DOM order (the oldest) is `toBeInViewport()`. (8)
   - Read `/api/overview`: working = runs with status running/starting(/quiet), queued = `queue` items with status `queued`; compare with the footer buttons' accessible names `N working` / `N queued` (compute from the API the same way `crewCounts` does over `useCrew` items; don't hardcode numbers — the Look world is shared). (9)
   - Phone: every `button`/`a` in the footer is ≥44×44; `.chat-footer.bottom ≤ .tabbar.top`; the drawer opens as a bottom sheet (`.sheet-bottom`). Desktop: drawer is `.sheet-right` and its width is 320px. (10)
   - `checkPage(page, …)`; `shoot(page, "cli-chat-layout", scheme, who)` (desktop shot at 2560).
   - Run: fails on (1).
2. **Failing unit tests** `src/pages/ChatCli.test.tsx`: master plan Task 3 Step 1, plus:
   - the search assertion uses `getByRole("searchbox", { name: "Search messages" })` (`ChatSearch` input is `type="search"`, label "Search messages");
   - "need you" with **two** open decisions: `scrollIntoView` is called on the older card (check `mock.contexts[0]` / `mock.instances` is the first `[data-waiting="true"]` element);
   - drawer open + `a` does not call the approvals answer route (check `mockApi` calls);
   - footer field rules: `% left` hidden when `/api/accounts` has no capacity or every window is stale (`isStale`); `PRs watched` counts only `state === "watching"` and links the newest; `last reply` hidden with no orchestrator reply; the three crew counts show even at 0;
   - the keyboard map lists `c` "Open the crew" in the chat scope while on Chat (`listHotkeys()`).
3. **`ChatFooter.tsx`**: master plan Step 3 code, with these corrections:
   - capacity from `useAccounts().data?.capacity` (the spec's `GET /api/accounts`; `api.py` `accounts()` returns `CapacityOut`), not `useBoard`; skip an account when `a.windows.some(isStale)`; then `tightest`.
   - PR watches: `watches.filter((w) => w.state === "watching")`; newest by `updated_at` (or the list's order if already newest-first — check `/api/pr-watches`); field hidden at 0; only `https://` URLs become links.
   - `◐` button `aria-label` is exactly the old pill's text ("1 question needs you" / "N questions need you"); disabled at 0.
   - working/queued buttons and `crew ▸` all call `onCrew`.
   - In `CapacityBar.tsx`, export `tightest` (and use the existing exported `isStale`).
4. **`ChatPage.tsx`**: master plan Step 4 code. `CREW_KEYS: HotkeyInfo = { scope: "chat", labels: { c: "Open the crew" } }`. Hotkey enabled only when `tab === "chat" && !crew`. (The global dispatcher already ignores page keys while typing and while any `[role=dialog][data-state=open]` is open; that is what keeps `a`/`d` off while the drawer is open — keep it so, don't add a second listener.)
5. **`Chat.tsx`** (inside `// CLI Chat Task 3` fences): props `{ searching?: boolean; onSearching?: (open: boolean) => void; onCrew?: () => void }` with defaults (`false`, no-op, no-op) so the many tests that render `<Chat />` still compile; delete the local `searching` state and use `onSearching(false)` in `pick`; header → `<h1 id="chat-heading" className="sr-only">Orchestrator</h1>`; delete the `need-wrap` block; add `<ChatFooter … />` after `<Composer>`; drop `HelpCircleIcon`/`SearchIcon` imports if unused. Update the doc comment at the top ("header" → "top bar in ChatPage", add the footer).
6. **Delete `CrewRow.tsx`** (`git rm`), delete the row/panel describes from `Crew.test.tsx`, `grep -rn "CrewRow\|CrewPanel\|readCollapsed\|crewCollapsed" src e2e` → only intentional hits. Update `COPY.md:54`.
7. **CSS** (`styles.css`):
   - Delete in place: `.chat` `height: calc(100dvh - 120px)` and its `background: var(--surface-1)` (`:379-387`); `.chat-head*` rules (`:389-430`, `:2859`); `.need-wrap`/`.need-pill` (`:432-455`, `:2861-2868`); the 780px caps on `.messages`, `.jump-wrap`, `.chat-status` (`calc(780px + 24px)`), `.composer`, `.decision-dock`; `.chat-page` grid and `data-wide`/`data-crew-collapsed` rules (`:2423-2425`); `.crew-wrap`, `.crew-row`, `.crew-item*`, `.crew-panel*`, `.crew-head*`, `.crew-toggle` (`:2427-2432`, `:2448-2453`, `:2462-2465`); `.chat-page[data-wide="false"]…` (`:2803-2806`); `.chat-page[data-wide="true"] .chat` (`:3224`). Keep `.crew-avatar`, `.crew-initial`, `.crew-ring`, `.crew-name`, `.crew-note`, `.crew-state`, `.crew-list`, `.crew-card`, `.crew-text`, and the `.shell-phone … :has(.chat-page|.chat-shell)` one-screen rules.
   - Append the `/* CLI Chat Task 3 */` block from master plan Step 7, with: side padding `var(--gutter)` instead of hardcoded `--s5`/`--s3` (drop the phone padding override that only restates the gutter); no `max-width: none` overrides (the caps are deleted in place instead); `.chat-topbar` 36px tall on desktop (`min-height: 36px` plus the tab buttons' own heights; on coarse pointers tabs and the search icon stay 44px); the search icon button's `:hover`/`[aria-expanded="true"]` styles moved from `.chat-head`; `.chat-topbar .icon-button` 44×44 on `pointer: coarse`; `.sheet-right.crew-drawer { width: min(var(--drawer-w), 100vw); }`; `.crew-drawer-body` padding.
   - **Safe area:** the footer is now the last thing on screen, so move `margin-bottom: max(8px, env(safe-area-inset-bottom))` off `.composer` and give `.chat-footer` `padding-bottom: max(var(--s2), var(--safe-b))` on desktop. On phones the tab bar already pads `--safe-b`; keep the footer above it (the phone `main` padding stays). Add a small check to `ChatCli.test.tsx` or `tokens.test.ts` that reads `styles.css` and asserts `.chat-footer` uses `var(--safe-b)` and `.composer` no longer uses `safe-area-inset-bottom` (a CSS-text check, since Chromium cannot fake the inset).
   - Footer: `font-family: var(--mono); font-size: var(--fs-xs)`; ≥24px controls on desktop, `var(--tap)` on `pointer: coarse`; `.wide-only` hidden below 1024px.
   - `pnpm check` (tokens test must still have an empty `ALLOWED`).
8. **Update old unit tests:** `ChatPolish.test.tsx:151` → `toHaveClass("foot-link")`; `ChatUi.test.tsx:346` renders `<ChatPage />` (or the `App` at `/chat`) for the "Search chat" click; any other test that clicks "Search chat" on a bare `<Chat />` gets the same change; tests that find the need-you button by name keep working (same accessible name).
9. **Update E2E specs:**
   - `m4.spec.ts:133-139`: `.crew-row` → `page.getByRole("group", { name: "Status" }).getByRole("button", { name: "crew ▸" })` visible; the no-document-scroll checks stay.
   - `rp.spec.ts` crew section (`:407-445`): open the drawer with the footer's `crew ▸`, read `notes`/`needsYouNotes` from `dialog "Crew"`, take `tapTargets` with the drawer open on the phone, close with Escape; delete the collapse/expand/reload block and the `collapsed` fact; update failure mode 7's comment ("the crew panel forgets it was collapsed" → "the drawer does not open from the footer"). Rewrite the artifact: `SWITCHBOARD_UPDATE_ARTIFACTS=1 pnpm e2e:rp` once, then `pnpm e2e:rp` without it; commit `tests/e2e/artifacts/rp_browser.e2e.json` and review its diff (only the crew step should change, plus any screenshot path).
   - `heading "Orchestrator"` assertions: run first; change to `toBeAttached()` only where one fails.
10. Run everything (section 5), look at the screenshots at 2560 against `.switchboard/mockups/app-a-fluid.html` / the spec's §3.2 sketch, commit.

### Task 4: docs
- Copy this plan to `docs/superpowers/plans/2026-10-20-cli-chat-delivery-2.md` with a status line (approved, link to spec, master plan and delivery 1).
- CHANGELOG under `[Unreleased]`: "CLI-style Chat, delivery 2: every page full width (prose capped at 120ch); Chat edge to edge with one top bar, a CLI status footer and a Crew drawer (`c`)". Note the removed `sb.crewCollapsed` preference.

---

## 4. Commits (suggested)
1. `feat(web-ui): every page runs edge to edge; prose keeps a 120ch measure (CLI Chat Task 1)`
2. `feat(web-ui): Crew module, Crew list and Crew drawer (CLI Chat Task 2)`
3. `feat(web-ui): Chat edge to edge with a CLI footer and a Crew drawer (CLI Chat Task 3)`
4. `docs: CLI-style Chat delivery 2 plan and changelog`

---

## 5. Tests and checks

E2E first (they are written before the code in each task):
- `cd switchboard/web-ui && pnpm e2e:look` — `look-wide.spec.ts` (new), `look-cli-chat.spec.ts` (delivery 1 test unchanged + the new layout test), and every other Look spec unchanged.
- `pnpm e2e:m4`, `pnpm e2e:m5`, `pnpm e2e:rp` (artifact rewritten once as above, then green without the update flag), `pnpm e2e:p2e` (dock) and `pnpm e2e:mockups` (cards in the chat) — they render Chat.
- `pnpm check` (tsc + vitest: `tokens.test.ts`, `themeContrast.test.ts`, `security.test.ts`, `Crew.test.tsx`, `ChatCli.test.tsx`, all `Chat*` tests).
- `pnpm build`.
- From `switchboard/`: `uv run pytest -q` and `uv run ruff check .` (no Python changes expected; run to confirm, and `tests/e2e/test_look_cli_chat.py` still matches its artifact).
- No `switchboard/evals/set.yaml` exists, so no Eval delta block.

Artifacts: committed screens `e2e/screens/look-cli-wide-*.png`, `e2e/screens/look-cli-chat-layout-*.png`; the updated `tests/e2e/artifacts/rp_browser.e2e.json`.

---

## 6. Risks

- **Shared Look world:** other specs add runs/questions; the footer-count check must derive expected values from `/api/overview` at check time, never hardcode. `look-chat.spec.ts` must keep running before the CLI world (hence no `look-chat-cli` file).
- **Desktop flex chain:** `.shell-main` / `main` / `.chat-shell` / `.chat-panel` / `.chat-page` / `.chat` all need `min-height: 0` and `flex: 1`; one missing link brings back page scroll or a band under the footer. The connection banner and `ConnectorApprovalCards` sit in the same column and must not push the footer off-screen (m4's offline-banner check covers phones; the Look test covers desktop at two heights).
- **Removing caps exposes overflow:** long words/URLs and the task page's sticky Details panel; `look-wide` checks both, and `main { overflow-wrap: anywhere }` is the guard. Tables and code must not inherit the prose measure.
- **`c` key:** must not fire while typing, with a modifier, during a `g` chord (`g c` goes to Chat), or while another dialog is open — all handled by the global dispatcher; the tests pin the typing and dock cases.
- **Dock keys with the drawer open:** relies on vaul's content carrying `role="dialog"` and `data-state="open"` (the dispatcher's `MODAL` selector). If vaul's markup differs, the Look check (7) fails; fix by checking the selector, not by adding a listener.
- **Safe area:** Chromium cannot emulate `env(safe-area-inset-bottom)`; covered by a CSS-text check plus the phone "footer above the tab bar" geometry check. iOS needs a manual look after merge.
- **Test churn:** ~15 tests render bare `<Chat />`; optional props keep them compiling; only search-button tests move to `ChatPage`. Update assertions, don't delete tests.
- **`rp_browser` artifact rewrite** could hide an unrelated regression; review the diff and keep it to the crew step.
- **Merge with the parallel "orchestrator real control" delivery:** this delivery stays in `web-ui/` and docs; if that delivery regenerates `web-ui/src/api/schema.d.ts`, there is no overlap because this one doesn't touch it.
- **Removed preference:** `sb.crewCollapsed` in users' localStorage becomes dead (harmless).

---

## 7. Builder validation report (correction cycle 1)

Candidate: code commit `f6926a9604ff31727643b04b357a6a1c824b024a` (the commit after it adds only this section). Run on 2026-10-20 in the Builder's macOS sandbox.

**How the browser suites were run.** Chromium cannot start normally in this sandbox: the Mach-port check-in is denied (`bootstrap_check_in … MachPortRendezvousServer: Permission denied`), and with `--single-process --no-zygote` (the flags `playwright.attachments.config.ts` already falls back to) a second browser context in one worker crashes (`browserContext.newPage: Target page, context or browser has been closed`). So each suite ran through an uncommitted wrapper config that adds those two flags to the suite's own config (`playwright.<suite>.config.ts`), with **each test in its own Playwright process**: `npx playwright test -c <wrapper> --project=<phone|desktop> e2e/<file>:<line>`, after one `pnpm build`. `SWITCHBOARD_UPDATE_ARTIFACTS` was unset for every run below.

**Production build:** `pnpm build` (tsc, vite build, `check-sw.mjs`): passed. **Unit:** `pnpm check`: 1188 passed.

| Suite (`pnpm e2e:<suite>`) | Tests at base `38f6584` | Tests at candidate | Passed | Skipped | Failed |
|---|---|---|---|---|---|
| look | 28 | 34 (+2 `look-wide`, +4 `look-cli-chat`) | 31 | 0 | 3 (environment, see below) |
| m4 | 2 | 2 | 2 | 0 | 0 |
| m5 | 1 | 1 | 1 (on a rerun; see below) | 0 | 0 |
| rp (no update flag) | 4 | 4 | 4 | 0 | 0 |
| p2e | 48 | 48 | 47 | 1 (by design) | 0 |
| mockups | 2 | 2 | 2 | 0 | 0 |

No test was removed; every new test passes on both projects (`look-wide` ×2; `look-cli-chat` "Chat layout" ×2 and "Crew drawer: a needs-you pick" ×2). The rp run without the flag matches the committed `tests/e2e/artifacts/rp_browser.e2e.json` (its diff from base is only the removed `collapsed` fact in the two crew steps).

**Failures and skips, each checked against the base commit** (a detached worktree of `38f6584`, built and run the same way):
- `look-worktrees.spec.ts:100` "New task here…" (phone and desktop): the test seeds nothing itself and relies on an earlier test in the file having called `/_test/worktrees_world`, which one-test-per-process cannot give it. It fails the same way on the base. With a temporary, uncommitted `await seed(request, "/_test/worktrees_world")` at its top it passes on both projects on the candidate.
- `look-card.spec.ts:19` (desktop in this run; phone in an earlier one): `getByRole('img', { name: 'Unread' })` still present after the task page's `POST /tasks/{id}/ack`. This is flaky in this sandbox on both commits with the same assertion: candidate 5 failures in 11 runs, base 3 in 6. It does not touch Chat, the crew or the footer, and the trace of a run shows the ack returning 200 before the card refetch.
- `m5.spec.ts:159` failed once with no assertion error (the browser did not start); the immediate rerun passed (1 passed, 10.3 s).
- `p2e.spec.ts:928` "1024px is the desktop layout…" skips itself on the phone project (`test.skip(info.project.name !== "desktop")`); it passes on desktop.
