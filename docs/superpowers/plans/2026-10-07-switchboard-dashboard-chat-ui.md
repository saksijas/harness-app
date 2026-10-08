# Switchboard dashboard chat UI: friendlier chat and soft theme (plan, as built)

> **For agentic workers:** the build is done (phases 1 and 2, front end only). Phase 3 is the next
> step and is only outlined (§9). Read the spec first:
> [`specs/2026-10-07-switchboard-dashboard-chat-ui-design.md`](../specs/2026-10-07-switchboard-dashboard-chat-ui-design.md).

**Goal.** A dashboard chat that reads like a messenger on a 390 px phone, in a lighter,
eye-comfortable palette (soft blue and green) that still follows the device's dark mode.

**Architecture.** Front end only (`switchboard/web-ui`, React, pnpm). Pure TypeScript modules hold the
rules (days, grouping, folding, opening position, optimistic send, search) so they are tested without
a DOM; the page `Chat.tsx` wires them; presentational pieces live in `src/components/chat/`. No API,
migration or Python change.

**Tech stack.** React 19, TanStack Query, Vitest + Testing Library, Playwright (the M2b, M4 and M5
browser flows).

**Base.** `origin/main` at `7d0df08` (PR #40 merged), branch `switchboard-chat-ui`.

## 1. Inputs, all unreviewed drafts from Switchboard's own agents

| input | used for |
|---|---|
| the design spec (`t_24a0fa8d13cb`) | layout, grouping, behaviour, accessibility, findings F1-F8 |
| its delivery plan (`t_24a0fa8d13cb`) | the E2E-first test list, the shared-file fences |
| the research summary (`t_d4c0dbc8b37c`) | folding, day collapse, search, opening position, phases 1-3, decisions A-H |
| the theme plan (`t_e56e012b82fa`) | the palette and token names |

The spec's own §9a and part of its D2 (prompt cards and notices as typed chat rows) need an API
change; that is phase 3 and was skipped on purpose.

## 2. Merge decisions

| # | where the drafts disagree or are silent | decision |
|---|---|---|
| M1 | **Palette.** Spec §5 puts the operator's bubble in blue and the orchestrator's in green. The theme plan puts the operator in soft green. | **The theme plan's palette.** Your messages are soft green (`--ok-soft`, edge `--ok-edge`) bubbles on the right; the orchestrator's replies sit on a soft blue (`--accent-soft`) surface. Token values are the theme plan's (`--bg #eaf2f7`, `--panel #f7fafc`, `--accent #2b67a0`, dark `--bg #1b2530` ...). |
| M2 | **Token names.** Spec: `--field-edge`, `--bubble-*`, `--on-danger`. Theme plan: `--control-border`, `--accent-soft`, `--ok-soft`, `--on-accent` on accent and danger fills. | The theme plan's names (the existing ~100 `var(--...)` uses keep working). From the spec only `--notice-bg` and `--alert-bg` were added, with the spec's values, re-checked against the theme palette. `--ok-edge` (decorative) is new. No `--on-danger`: `--on-accent` passes on `--danger` in both modes (6.15 / 7.39). |
| M3 | **Layout and behaviour.** | The spec's: full-height column, docked composer, opening at the newest message, sticky day separators, 5-minute grouping, local `HH:MM`, "via Telegram" tag only. The research's additions on top: folding, day collapse, search, unread divider, "N questions need you", Latest, optimistic send. |
| M4 | **Orchestrator replies.** Research: full width, no narrow bubble. Spec: left bubble up to 85%. | Full width on a soft blue surface (corners joined inside a group). Your bubble is at most 85% (70% / 42 rem from 900 px). |
| M5 | **Markdown.** Spec §4 said non-goal; research says light Markdown. | Light, safe Markdown for the orchestrator only, using the existing text-only `lib/markdown.tsx` (React elements only; raw HTML stays visible text; only `https://` links, `rel="noreferrer noopener"`, `target="_blank"`). Links inside the thread use `--text` with an underline, never `--accent` (the spec's 4.32:1 limit does not arise with the theme palette, but the rule is kept). Your own messages stay plain text. |
| M6 | **"Never fold your newest reply."** Ambiguous. | The newest orchestrator reply, **and** your newest message, and every approval card, are never folded. Fold is past 14 lines, with long lines counted as wrapped (80 characters per line). |
| M7 | **Day collapse.** Research: keep the latest active day, unread and waiting days open. | Open by default: today, the latest day with a server-confirmed message, any day with an unread reply or a waiting approval. Everything else is collapsed to its sticky header (with a message count). The reader's own toggles win. A message you have just sent (not yet confirmed) does not count as the latest active day, so yesterday does not fold away when you send the first message after midnight. |
| M8 | **Unread.** The browser keeps the newest reply seen (`localStorage`, guarded; per viewer only). | The chat opens at the divider "N new" before the first unread reply, else at the bottom. Replies that arrive while the chat is open are not "unread"; they count on the Latest button. A first visit has no unread. |
| M9 | **Optimistic send.** Spec: the failed text stays in the box. Research: show at once, Retry. | Show at once ("Sending..."), keep it until the server's copy arrives (matched one for one by words, with a one-minute grace), and on failure keep it with the reason, **Retry** and **Discard**. The composer is not locked while sending. |
| M10 | **Search.** | Over the loaded messages only, said so on screen, case-insensitive plain text (not a regular expression). A result opens its day, unfolds the message, scrolls to it and outlines it for 2.5 s. |
| M11 | **Approval cards (PR #40).** | Kept as they are (Allow, Deny, Always allow, batching, "Review each", collapse, `a`/`d`), restyled as outlined cards (2 px accent border) with 48 px buttons. They sit in the same flat time-ordered list as messages. Times in cards are local. |
| M12 | **Contrast.** | Every text pair passes AA in both modes, tested from the stylesheet (§5). The primary-button fix: `button.primary` and `.count` use `--on-accent` (5.91 / 7.97 on `--accent`). |
| M13 | **Shared-file fences.** | Colour tokens in `/* Theme: soft palette ... end Theme: soft palette */`; chat rules in `/* Chat UI ... end Chat UI */`. No colour literal may sit outside the theme fence (tested). |
| M14 | **Phase 3 (message-type API).** | Skipped. See §9. |

## 3. What was built (phases 1 and 2)

| file | what |
|---|---|
| `src/styles.css` | the theme fence (tokens, `:focus-visible` ring), `button.primary` and `.count` on `--on-accent`, control borders on `--control-border`, the chat block |
| `index.html`, `vite.config.ts` | `theme-color` for light and dark, manifest colours |
| `src/lib/chatTime.ts` | local day keys, `HH:MM`, "Today / Yesterday / date" by calendar arithmetic (DST-safe) |
| `src/lib/chatModel.ts` | rows: day separators, unread divider, grouping flags, day collapse, fold rules, opening position |
| `src/lib/chatSend.ts` | optimistic send state, reconcile, retry |
| `src/lib/chatSearch.ts` | search over loaded messages |
| `src/lib/chatSeen.ts` | the newest reply seen (guarded `localStorage`) |
| `src/components/chat/MessageRow.tsx`, `Composer.tsx`, `ChatSearch.tsx`, `useThreadScroll.ts` | bubble, docked growing composer (Enter / Shift+Enter / IME guard kept), search panel, scroll behaviour (open, pin within 80 px, keep place on "Load older", Latest) |
| `src/pages/Chat.tsx` | wiring; the approval items now carry a key and a waiting count |
| `src/components/ApprovalCard.tsx` | local times |

## 4. Tests (failures written down first, per AGENTS.md)

Each test file starts with its failure modes. They were written and run red before the code.

| file | covers |
|---|---|
| `src/lib/chatTime.test.ts` | a message after local midnight is on the new day; the 25-hour and 23-hour DST days; year end; locale clock |
| `src/lib/chatModel.test.ts` | grouping (5-minute window to the millisecond, sender, card, divider, midnight); day collapse and its exceptions; fold rules (14-line boundary, protected messages); opening position |
| `src/lib/chatSend.test.ts` | optimistic send, one-for-one reconcile, failed send keeps text, Retry, grace timeout; search (case, plain text, newest first, snippet) |
| `src/themeContrast.test.ts` | every text pair in both modes (4.5:1), primary button and count pill, control border and focus ring (3:1), no colour literal outside the fence, soft light page, green/blue bubble tokens, 48 px approval buttons |
| `src/pages/ChatUi.test.tsx` | a hostile message renders inert; optimistic send, Retry, Discard; opening position (bottom, unread divider); pin and Latest; fold; day collapse; search jump; one time per group, no raw channel names; the "N questions need you" strip |
| `src/pages/Chat.test.tsx`, `ChatApprovals.test.tsx` | updated to the new structure (flat list with day separators; a failed send stays in the thread); approvals behaviour unchanged |
| Playwright `m2b.spec.ts`, `m4.spec.ts`, `m5.spec.ts` | chat text now read from `.msg-text` (was `li p`); M4 and M5 also assert the newest message and the composer are in the viewport |

**Artifacts.** The browser flows record only the message text, and `.msg-text` yields the same
strings as `li p` did, so `m2b_flow`, `m4_browser` and `m5_browser` regenerate byte for byte: no
artifact changed.

## 5. Contrast (computed by `themeContrast.test.ts`, WCAG 2.x)

Text pairs, minimum over the six surfaces (page, panel, soft blue, soft green, notice, alert):

| pair | light | dark |
|---|---|---|
| `--text` | 11.69 | 9.97 |
| `--muted` | 5.08 | 5.67 |
| `--accent` (links) | 4.80 | 5.79 |
| `--ok` | 4.79 | 6.48 |
| `--warn` | 4.95 | 6.52 |
| `--danger` | 4.99 | 5.37 |
| `--on-accent` on `--accent` / `--danger` | 5.91 / 6.15 | 7.97 / 7.39 |
| `--control-border` on page / panel (3:1) | 3.38 / 3.65 | 3.90 / 3.38 |

## 6. Fixes outside the chat, needed for the required checks

- `playwright.config.ts`: `pnpm run e2e` also picked up `m5.spec.ts`, which needs the M5 server and
  failed at its first step against the M2b server. It is now ignored there like M4*, and runs under
  `pnpm run e2e:m5`.
- `docs/superpowers/plans/2026-10-04-switchboard-m4-delivery-execution.md`: a row for
  `m4_keep_plans.e2e.json` (PR #39 added the artifact; `test_docs_m4.py` requires every `m4_*`
  artifact to be listed).

## 7. Checks

```
cd switchboard/web-ui && pnpm install --frozen-lockfile && pnpm exec vitest run && pnpm run build \
  && pnpm run e2e && pnpm run e2e:m4 && pnpm run e2e:m5
cd switchboard && uv run pytest -q tests/test_docs_*.py tests/e2e -k "m4 and not m4s" && uv run ruff check .
```

Results at the commit: vitest 474 passed (417 before: +57); `e2e`, `e2e:m4` (2), `e2e:m5` (1) pass;
pytest 123 passed (docs 89 passed); ruff clean; artifacts unchanged.

## 8. Known limits

- jsdom has no layout: scroll position is tested with stubbed sizes, and the real-browser check is the
  Playwright viewport assertions in M4 and M5 (newest message and composer in view, page not scrolling).
- Search covers only loaded messages (stated on screen, with a hint to use Load older).
- The "unread" marker is per browser (`localStorage`), so a second device has its own.
- Approval cards and notices still come from the approvals API, not the conversation: Telegram-only
  prompts, "PR opened" and account notices are not in the chat yet (phase 3).

## 9. Next step: phase 3, the message-type API

Not built. It needs the backend of spec §9a: `kind`, `ref` and `ref_type` on `MessageOut`, a migration
for `messages.kind` and `messages.ref`, `Core.conversation` including `core_to_user` prompt rows (once
per prompt, `web` channel when Telegram is off), notices written with kind `notice`, grant decisions
recording their surface, regenerated OpenAPI and `schema.d.ts`. The front end is ready for it: rows
are keyed entries with a sender, so a `notice` row type is one more entry kind, and the day, group and
fold rules already treat cards as their own group.

## Warm theme (2026-10-07)

Replaces the soft blue and green values from #43 with a warm palette, keeping the token fence
(`styles.css`, now "Theme: warm palette") and `themeContrast.test.ts`. Only token values and component
styles changed; the chat behaviour is the same. Dark mode still follows the device (warm charcoal
`#1c1b1a` page, `#232220` cards, `#2c2a28` borders).

| Role | Reference | Used | Why |
| --- | --- | --- | --- |
| Operator bubble (`--mine`, white text) | `#1D9E75` | `#168564` | white on `#1D9E75` is 3.39:1; `#168564` is 4.59:1 |
| Coral accent (`--accent`: links, primary text, count pill) | `#D85A30` | `#A9431F` light, `#F0916D` dark | white on `#D85A30` is 3.87:1; text on cream needs 4.5:1 (dark mode uses a light coral with dark text) |
| Send button (`--send`, icon only) | `#D85A30` | `#D85A30` (unchanged) | an icon needs 3:1: the white arrow is 3.87:1 |
| Lavender (`--lav`, avatar icon and text) | `#7F77DD` | `#5B53B8` light, `#B4AEF2` dark | `#7F77DD` is about 3.0:1 on its tint; `#5B53B8` is 5.1:1 |
| Honey (`--honey`, borders only) | `#EF9F27` | unchanged; text uses `--warn` `#7A4C00` / `#F0B85A` | honey text on cream fails; the tile icon and "Waiting" chip use `--warn` on `--notice-bg` |
| Cream (`--bg`) | `#F1EFE8` | unchanged | page; cards use `#FBFAF6` |

Components: your messages are solid mint bubbles; orchestrator replies are plain text beside a round
lavender avatar with an inline SVG sparkle, and a Copy button (copies the reply text only; Retry and
attachments are not built). The composer is a pill with a round coral arrow-up send button (named
"Send"; the disabled state uses the border colour). Approval cards have a honey shield tile, **Deny**
(outlined) then **Allow** (filled mint; "Always allow" and "Allow all N" keep Core's wording), and an
answered card is one line with a Done or Denied chip. The jump-to-latest button is a round arrow
button named "Latest" (the unseen count is its badge). Icons live in `components/icons.tsx` (inline
SVG, no dependency). The new tokens (`--mine`, `--lav`, `--send`, `--shadow` and so on) are checked by
`themeContrast.test.ts`; `WarmTheme.test.tsx` covers Copy, the send button state and the approval
buttons' question ids. No screenshots are committed.

## Chat polish (2026-10-07)

Keeps the dark palette; the operator's values go in the token fence as new tokens (`--honey-bg`,
`--pill-bg`, `--card-edge`, `--nav-*`, `--chip-*`, `--faint`, `--sub`, `--send-idle*`) with light-mode
twins in the same spirit (cream page, honey, mint and coral keep their meanings). One meaning per colour:
honey is waiting and questions (Questions badge, the "N questions need you" pill, the approval border and
shield), mint is running, done and the active tab underline, coral is the send button (only with text) and
errors.

| Spec | Used | Why |
| --- | --- | --- |
| `#636366` (timestamps, parent path) | `#89898c` (`--faint`) | `#636366` is 2.65:1 on the card; `#89898c` is the nearest grey that passes 4.5:1 on page, card and chip |
| `#8E8E93` (subtitle), `#FAC775` on `#633806` / `#3A2A0E`, `#F2F2F7` on `#2C2C2E`, `#1D9E75` underline | unchanged | all pass (4.9, 6.4, 8.9, 12.5:1; the underline is non-text, 4.1:1) |
| `#3A3A3C` idle send, muted arrow `#8E8E93` | unchanged | the arrow is an icon: 3.5:1 |
| Light: honey badge `#F6DFAE` / `#5C3500`, pill `#F9EBC9`, card border `#D2A455`, active tab `#E8E4D8` + mint `#168564` | derived | text pairs checked by `themeContrast.test.ts` |

Layout: the thread, status lines and composer are a 780px centred column; the header, banner and nav stay
full width. The approval card is a 14px-radius honey-edged card: a 30px honey shield circle, "<Agent> wants
to <verb>" (from Core's `kind`, refined by `tool` for an outside file; never agent text), "<task> · <repo> ·
<time>", an "Outside workspace" pill, a path chip (filename, then the parent cut in the middle; the chevron
shows the full path with a copy button; the cut is display only, in `lib/path.ts`), and Deny `D` / Allow
`A` right-aligned below it (the letters are `aria-hidden`; "Always allow" and "Allow all N" keep Core's words
and are quieter). The `a` / `d` hint line is gone; the keys are unchanged. Messages carry the time on the
name row (the time of the group's first message) and a ghost copy icon (hover or focus; always visible
on touch). "Search chat" is a 32px magnifier button with a tooltip. The questions banner is a centred pill
that scrolls to the oldest pending card.

Inbox (operator follow-up): `/` is the Inbox again (Inbox, Agents, Queue, Drafts) with #44's plain-English
agent rows, no embedded chat and no Agents/Chat tabs; `Dashboard.tsx` and its tests are removed. The chat is
only on the Chat tab, so `a` / `d` are live only there and `j` / `k` / `/` / Enter still work on the Inbox.
The Inbox is a 1100px centred grid with 14px cards, the same badge and tab tokens, and status chips:
honey waiting, mint working, coral failed.

## Chat polish 2 (2026-10-07)

Dark mode only; light keeps its look (new tokens get light values equal to the old surfaces). Spec -> used:

| Token | Spec | Used | Why |
| --- | --- | --- | --- |
| page `--bg` | #0A0A0F | #0a0a0f | kept |
| chat panel `--panel` | #0F0F15 | #0f0f15 | kept |
| cards, input, code `--card`/`--chip-bg` | #16161E | #16161e | kept |
| raised/hover `--raised` | #1E1E28 | #1e1e28 | kept |
| borders | #24242E / #34343F | #24242e / #34343f | kept |
| text | #F4F4F8 | #f4f4f8 | kept |
| secondary `--muted`/`--sub` | #9A9AA8 | #9a9aa8 | kept (6.5:1 on cards) |
| muted `--faint` (timestamps, divider text) | #5E5E6B | #888896 | spec is 3.1:1 on the page and 2.8:1 on cards; #888896 is the nearest grey passing 4.5:1 on every surface incl. raised |
| user bubble `--mine` | #178A66 | #178665 | white on spec is 4.32:1; #178665 is 4.53:1 |
| `--control-border` (buttons, not the input) | n/a | #6a6a7c | old warm grey replaced by a cool one, still 3:1 |
| input resting border `--input-border` | #24242E | #24242e | kept as specified; this is below 3:1 non-text contrast, a deliberate operator choice (the focus ring and placeholder carry the affordance) |
| inline code `--code-bg`/`--code-text` | #1E1E28 / #CECBF6 | same | kept (10.6:1) |
| error card edge/chip | #4A1B0C / #F5C4B3 | same | kept (9.2:1) |
| accents mint/lavender/coral/honey | unchanged | unchanged | |

Orchestrator prompt: one line asks for backticks around config keys, file names, commands and identifiers. Markdown: `_`/`__` only open or close emphasis at a word edge.
