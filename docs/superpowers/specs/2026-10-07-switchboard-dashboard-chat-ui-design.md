# Switchboard dashboard chat UI: a friendlier chat (design)

> **Built from this draft, with changes.** Switchboard's own agents wrote this spec; the
> operator's build merged it with the theme plan and the research summary. The merge decisions
> (the theme plan's palette wins over §5; this spec's layout and behaviour win; phase 3 / §9a is
> deferred) are recorded in [the plan](../plans/2026-10-07-switchboard-dashboard-chat-ui.md) §2.
> The text below is the draft, unedited.

Status: design (2026-10-07) on branch `sb/t_24a0fa8d13cb` off `main` (`8ac1317`, follow-up 017
merged). **Docs only: this spec and its plan change no product code.** The implementation plan is
[`plans/2026-10-07-switchboard-dashboard-chat-ui.md`](../plans/2026-10-07-switchboard-dashboard-chat-ui.md).
It is built by the four queued deliveries named in §12 (D1).

Inputs:
- the approved chat UI research, Switchboard run `r_e66715c5fb12`. **Its notes
  (`.switchboard/chat-ui-research.md` in that run's worktree) were unavailable**, so the findings
  below were re-derived from the code (§13);
- the code on `main` at `8ac1317` (`8ac1317649227f217b6506da4faddaa073ae6801`);
- the operator's decisions D1-D3 (2026-10-07, binding);
- the four queued deliveries `t_e56e012b82fa`, `t_613abcf99701`, `t_6a9373161ae9` and
  `t_d1a1a36276ae`;
- follow-up 017 §6 ([`followups/README.md`](../followups/README.md#017--one-correct-pr-watcher-owned-by-core)): a merged
  docs PR queues the builds.

Paths: `web/` = `switchboard/web-ui/src/`, `sb/` = `switchboard/src/switchboard/`. Line numbers are
at `8ac1317`. **If a later merge moves a name, the code wins**; the part planner keeps the intent.

## 1. Operator decisions (binding, 2026-10-07)

| # | decision |
|---|---|
| D1 | **One implementation plan in four parts**, one part per queued delivery. Each delivery builds its own part. **No separate build delivery** is created for this plan. The plan says so at the top, so that 017's merge trigger (when it exists) and any human see the four existing deliveries as its builds. |
| D2 | **Approval, question, grant and "PR opened" prompts appear in the dashboard chat as cards with actions.** The cards have the same choices as Telegram and reuse the existing question and grant APIs. An answer on either surface settles both. A card shows its answered state and where it was answered. |
| D3 | **Dark mode stays.** It follows the system setting and gets a soft dark palette that passes WCAG AA, which also fixes the Send button. |

## 2. Findings

Re-derived from the code at `8ac1317`. Ratios use the WCAG 2.x relative-luminance formula,
rounded to two decimals.

| id | finding | evidence | fixed in |
|---|---|---|---|
| F1 | **The chat opens at the oldest message, and the composer comes after the whole thread.** The page is one `<section>` with no scroll container and no scroll to the end, so on a phone the newest of the 50 messages sits at the bottom of the page, with the composer below them all. | `web/pages/Chat.tsx:84-93` (the `<ol>`), `:99-128` (the `<form>` after it); `web/styles.css:295-312` (no height, no overflow) | B |
| F2 | **The user and orchestrator bubbles are nearly identical.** Mine is `--bg` and theirs inherits the section's `--panel`: `#f7f7f8` against `#ffffff` is **1.07:1** in light mode, and `#0f1115` against `#171a21` is **1.09:1** in dark mode. Both sides have the same border (`--border`) and radius (12 px). Only the side of the screen differs. | `web/styles.css:2-3`, `:20-21`, `:140-147`, `:295-312`; `web/pages/Chat.tsx:86` | A (tokens), B (bubbles) |
| F3 | **Every message repeats a footer**, `"{channel} · HH:MM"`, and shows the raw channel name: `api` for dashboard sends, `web` for orchestrator replies when Telegram is off, `telegram` otherwise. | `web/pages/Chat.tsx:88-90`; `sb/app.py:298` (`web`), `:367` (`api`); `sb/channels/telegram.py:162` (`telegram`) | B |
| F4 | **Times are in UTC.** `created_at.slice(11, 16)` cuts the hour and minute out of the UTC ISO string, whatever the reader's time zone. | `web/pages/Chat.tsx:89` | B |
| F5 | **Approval, question, grant and "PR opened" prompts go only to Telegram.** They are `core_to_user` rows, and `Core.conversation` returns only `user_to_orch` and `orch_to_user`. With Telegram off, no row is written at all (the "PR opened" notice channel is `None` without Telegram). | `sb/core/service.py:954-965` (the `direction IN` filter at `:961-962`); `sb/channels/telegram.py:172` (grant), `:201` (notice), `:267-268` (question); `sb/workflow/publication.py:695`; `sb/workflow/transitions.py:1006-1007` | B |
| F6 | **Login and outage notices look like normal replies.** Account-health notices and the orchestrator's "session was reset" warnings go through `send_to_user` and are recorded as ordinary `orch_to_user` rows, so the chat draws them as orchestrator bubbles. | `sb/app.py:294-298` (`send_to_user`), `:302-315` (the monitor's `notify`), `:350-356` (`warn_user`); `sb/core/health_monitor.py:318-322` (`_say`); `sb/orchestrator/agent.py:636-639` (`_warn`), the reset texts at `:456` and `:618` | B |
| F7 | **The dark-mode Send button fails contrast.** White (`#fff`, hard-coded) on `--accent #7aa2ff` is **2.49:1**, below AA's 4.5:1; light mode is 6.04:1. | `web/styles.css:25`, `:337-341` | A |
| F8 | **"Load older" sits above the thread with no scroll anchoring**, and neither does the "Working: …" line below it. Once the chat opens at the latest message (F1), loading older messages must keep the reader's place. | `web/pages/Chat.tsx:78-82`, `:94-98` | B (anchoring), C (Latest control) |

Found while checking the palette (not a chat finding; Part A fixes it with the theme): the
Questions count badge is white on `--danger` (`web/styles.css:98-105`), which would be 2.28:1 on the
dark `--danger`. The new `--on-danger` token (§5) covers it.

## 3. Goals

1. The chat reads like a messenger on a 390 px phone.
2. The newest message and the composer are visible on open.
3. You can tell who said what at a glance.
4. Times are local.
5. Prompts can be acted on in the dashboard (D2).
6. System notices never pass for replies.
7. All text meets WCAG 2.2 AA in light and dark (D3).

## 4. Non-goals

- Rich text, markdown or auto-linking. Message text stays untrusted React text
  (`web/pages/Chat.tsx:9-10`).
- Attachments.
- Reactions.
- Changing the Telegram surface. Telegram keeps its messages, buttons and resend rules.
- Changing what the orchestrator does. Its tools, prompts and transcript stay as they are.

## 5. Design tokens

All tokens live in `:root` (light) and in `@media (prefers-color-scheme: dark) { :root { … } }`
(dark), replacing the two blocks at `web/styles.css:1-30`. `color-scheme: light dark` stays, so
dark mode follows the system setting (D3). The palette is soft blue (operator, primary actions)
and light green (orchestrator).

### 5.1 Light

| token | value | use | must pass (§5.4) |
|---|---|---|---|
| `--bg` | `#f4f8fb` | page | under `--text`, `--muted`, `--accent`, `--ok`, `--danger`, `--warn`, `--field-edge`, `--focus` |
| `--panel` | `#ffffff` | cards, the chat column | as `--bg` |
| `--text` | `#1d2733` | body text | ≥4.5 on every background |
| `--muted` | `#4d5967` | meta, labels, times | ≥4.5 on every background |
| `--border` | `#d5dfe9` | decorative dividers only (never the only edge of a control) | none (decorative) |
| `--field-edge` | `#7a8796` | input and textarea borders | ≥3 on `--panel`, `--bg` |
| `--accent` | `#2f6aad` | soft blue: primary buttons, links | ≥4.5 on `--panel`, `--bg` |
| `--on-accent` | `#ffffff` | label on `--accent` (fixes F7) | ≥4.5 on `--accent` |
| `--focus` | `#2f6aad` | 2 px focus ring | ≥3 on `--panel`, `--bg`, both bubbles |
| `--ok` | `#1f7a47` | success | ≥4.5 on `--panel`, `--bg` |
| `--danger` | `#b3372d` | errors | ≥4.5 on `--panel`, `--bg`, `--alert-bg` |
| `--on-danger` | `#ffffff` | label on `--danger` (the count badge) | ≥4.5 on `--danger` |
| `--warn` | `#8a5300` | warnings | ≥4.5 on `--panel`, `--bg`, `--notice-bg` |
| `--bubble-mine` | `#d3e5f9` | operator's bubble (soft blue) | under `--text`, `--muted`, `--focus` |
| `--bubble-mine-edge` | `#7fa6d4` | its border | none (decorative) |
| `--bubble-theirs` | `#e7f5ec` | orchestrator's bubble (light green) | under `--text`, `--muted`, `--focus` |
| `--bubble-theirs-edge` | `#8cc4a0` | its border | none (decorative) |
| `--notice-bg` | `#fdf3df` | system notice | under `--text`, `--muted`, `--warn` |
| `--alert-bg` | `#fbe7e5` | outage, failed send | under `--text`, `--muted`, `--danger` |

### 5.2 Dark

| token | value | use | must pass (§5.4) |
|---|---|---|---|
| `--bg` | `#121821` | page | as light |
| `--panel` | `#1a2230` | cards, the chat column | as light |
| `--text` | `#e6edf5` | body text | as light |
| `--muted` | `#b4c0cd` | meta, labels, times | as light |
| `--border` | `#2e3a4b` | decorative dividers only | none (decorative) |
| `--field-edge` | `#6b7a8f` | input and textarea borders | as light |
| `--accent` | `#8fb8ec` | soft blue: primary buttons, links | as light |
| `--on-accent` | `#0f1722` | label on `--accent` (fixes F7: dark text on the light accent) | as light |
| `--focus` | `#8fb8ec` | 2 px focus ring | as light |
| `--ok` | `#6fd39a` | success | as light |
| `--danger` | `#ff8a7e` | errors | as light |
| `--on-danger` | `#0f1722` | label on `--danger` | as light |
| `--warn` | `#f2bb63` | warnings | as light |
| `--bubble-mine` | `#22405f` | operator's bubble (soft blue) | as light |
| `--bubble-mine-edge` | `#4f7fb5` | its border | none (decorative) |
| `--bubble-theirs` | `#1c3328` | orchestrator's bubble (green) | as light |
| `--bubble-theirs-edge` | `#4a8a63` | its border | none (decorative) |
| `--notice-bg` | `#3a2f17` | system notice | as light |
| `--alert-bg` | `#3d1f1d` | outage, failed send | as light |

### 5.3 Spacing, radius and type (both modes)

| token | value | use |
|---|---|---|
| `--space-1` | `4px` | inside a meta line |
| `--space-2` | `8px` | bubble padding (block), gaps |
| `--space-3` | `12px` | bubble padding (inline), gap between groups |
| `--space-4` | `16px` | column padding, composer padding |
| `--radius-bubble` | `16px` | bubble corners (the joined side of a grouped bubble uses `4px`) |
| `--radius-card` | `12px` | cards, notices, the composer field |
| `--font-body` | `1rem` (16 px) | body and bubble text |
| `--font-meta` | `0.8125rem` (13 px) | times, sender labels, channel tags |
| `--font-title` | `1.1rem` | the chat header title (as `h2` today) |
| `--line-body` | `1.45` | body line height (as today) |

### 5.4 Contrast table (computed, WCAG 2.x)

Text pairs must be **≥4.5:1**. Non-text UI (field edges, focus ring) must be **≥3:1** (WCAG
1.4.11). Every pair below passes in both modes.

| foreground | background | kind | light | dark | minimum | result |
|---|---|---|---|---|---|---|
| `--text` | `--bg` | text | 14.15 | 15.10 | 4.5:1 | pass |
| `--text` | `--panel` | text | 15.11 | 13.53 | 4.5:1 | pass |
| `--text` | `--bubble-mine` | text | 11.76 | 9.05 | 4.5:1 | pass |
| `--text` | `--bubble-theirs` | text | 13.43 | 11.46 | 4.5:1 | pass |
| `--text` | `--notice-bg` | text | 13.71 | 11.13 | 4.5:1 | pass |
| `--text` | `--alert-bg` | text | 12.71 | 12.60 | 4.5:1 | pass |
| `--muted` | `--bg` | text | 6.69 | 9.64 | 4.5:1 | pass |
| `--muted` | `--panel` | text | 7.14 | 8.64 | 4.5:1 | pass |
| `--muted` | `--bubble-mine` | text | 5.56 | 5.78 | 4.5:1 | pass |
| `--muted` | `--bubble-theirs` | text | 6.35 | 7.31 | 4.5:1 | pass |
| `--muted` | `--notice-bg` | text | 6.48 | 7.11 | 4.5:1 | pass |
| `--muted` | `--alert-bg` | text | 6.01 | 8.05 | 4.5:1 | pass |
| `--on-accent` | `--accent` | text | 5.55 | 8.78 | 4.5:1 | pass |
| `--accent` | `--panel` | text | 5.55 | 7.78 | 4.5:1 | pass |
| `--accent` | `--bg` | text | 5.19 | 8.69 | 4.5:1 | pass |
| `--danger` | `--alert-bg` | text | 5.05 | 6.51 | 4.5:1 | pass |
| `--danger` | `--panel` | text | 6.00 | 6.99 | 4.5:1 | pass |
| `--danger` | `--bg` | text | 5.62 | 7.80 | 4.5:1 | pass |
| `--ok` | `--panel` | text | 5.34 | 8.71 | 4.5:1 | pass |
| `--ok` | `--bg` | text | 5.00 | 9.73 | 4.5:1 | pass |
| `--warn` | `--panel` | text | 6.33 | 9.17 | 4.5:1 | pass |
| `--warn` | `--bg` | text | 5.93 | 10.24 | 4.5:1 | pass |
| `--warn` | `--notice-bg` | text | 5.75 | 7.55 | 4.5:1 | pass |
| `--on-danger` | `--danger` | text | 6.00 | 7.88 | 4.5:1 | pass |
| `--field-edge` | `--panel` | non-text | 3.66 | 3.65 | 3:1 | pass |
| `--field-edge` | `--bg` | non-text | 3.43 | 4.08 | 3:1 | pass |
| `--focus` | `--panel` | non-text | 5.55 | 7.78 | 3:1 | pass |
| `--focus` | `--bg` | non-text | 5.19 | 8.69 | 3:1 | pass |
| `--focus` | `--bubble-mine` | non-text | 4.32 | 5.20 | 3:1 | pass |
| `--focus` | `--bubble-theirs` | non-text | 4.93 | 6.59 | 3:1 | pass |

For reference, today's values (F2, F7): `--bg` on `--panel` 1.07 / 1.09, white on `--accent` 6.04
/ 2.49.

**Decorative pairs (no minimum; listed so nobody relies on them):**

| pair | light | dark |
|---|---|---|
| `--bubble-mine-edge` on `--bubble-mine` | 1.97 | 2.56 |
| `--bubble-theirs-edge` on `--bubble-theirs` | 1.77 | 3.29 |
| `--bubble-mine` on `--panel` | 1.28 | 1.50 |
| `--bubble-theirs` on `--panel` | 1.12 | 1.18 |
| `--bubble-mine` on `--bubble-theirs` | 1.14 | 1.27 |

**Known limit:** `--accent` on `--bubble-mine` in light mode is **4.32:1**, below 4.5. So links or
accent text inside bubbles use `--text` with an underline, never `--accent`.

**Bubble sides differ by hue** (blue vs green), **side** (right vs left), a **sender label** and an
edge colour. They never differ by lightness alone, so colour is never the only cue (WCAG 1.4.1).
A bubble is not a control, so its edge needs no 3:1 (WCAG 1.4.11 covers controls and graphics
needed to understand content; the sender label carries that).

Disabled controls keep `opacity: 0.5` (`web/styles.css:348-351`); WCAG exempts inactive
components from 1.4.3 and 1.4.11.

## 6. Layout

- The chat is a **full-height column**: a header (the title "Orchestrator" and the orchestrator
  status), then a **scrolling message list**, then a **composer pinned to the bottom**
  (`position: sticky; bottom: 0`, with `padding-bottom: max(var(--space-2),
  env(safe-area-inset-bottom))`). The column is `height: 100dvh` minus the top bar, and the list is
  the only thing that scrolls (`overflow-y: auto`, `overscroll-behavior: contain`). **The page
  itself does not scroll** while the chat is open.
- It **opens at the newest message.** After the first page renders, the list scrolls to its end
  before first paint (`useLayoutEffect`).
- **While the reader is at the bottom** (within 80 px of the end), new messages keep the view
  pinned to the bottom.
- **When the reader has scrolled up**, new messages do not move the view.
- **"Load older"** sits at the top of the list and keeps the reader's place when older messages
  arrive: the list records `scrollHeight - scrollTop` before the merge and restores it after
  (scroll anchoring that works without browser `overflow-anchor` support, which Safari lacks).
- The "Working: …" line sits **between the list and the composer**, inside the column, so it never
  pushes the newest message out of view.
- The chat is a **self-contained component** (`ChatPane`, Part B), so Part D can place it as the
  right-hand pane next to the agents panel without changing it. `ChatPane` owns its scroll
  container and takes its height from its parent (`height: 100%`); the `/chat` route wraps it in a
  full-height page.

## 7. Bubbles and grouping

- **Sides.** Operator messages are on the right, in blue (`--bubble-mine`, `--bubble-mine-edge`);
  orchestrator replies are on the left, in green (`--bubble-theirs`, `--bubble-theirs-edge`).
- **Width.** Max bubble width is 85% on a phone and `min(70%, 42rem)` from 900 px up.
- **Grouping.** Consecutive messages from the same sender within **5 minutes** of the previous one
  form a group.
  - The sender label ("You" or "Orchestrator") appears once, at the top of the group (weight 600,
    `--font-meta`, `--muted`).
  - The time appears once, after the last bubble of the group.
  - The gap is 2 px inside a group and 12 px (`--space-3`) between groups.
  - Corners are less rounded on the joined side (4 px instead of 16 px): on the right side for
    mine, on the left for theirs.
  - A prompt card, a notice or an alert always ends a group.
- **Channel.** Shown only when the message didn't come from the dashboard, as a small tag
  ("via Telegram") in the group's meta line. The raw `api` and `web` names are never shown
  (fixes F3). Mapping: `telegram` → "via Telegram"; `api`, `web` → no tag; any other value → no
  tag.
- **Time.** Local `HH:MM` via `Intl.DateTimeFormat(undefined, { hour: "2-digit", minute:
  "2-digit" })` (browser locale and time zone), wrapped in `<time dateTime={created_at}
  title={full local date and time}>` (fixes F4). The title uses `{ dateStyle: "full", timeStyle:
  "short" }`.
- **Day separators** belong to Part C.

## 8. Phone typography

- Base size is 16 px (as today, `web/styles.css:14`). **The textarea stays ≥16 px**, so iOS Safari
  does not zoom into it on focus.
- Bubble text is `1rem` with line height 1.45.
- Meta and sender text is `0.8125rem` (13 px); sender labels are weight 600.
- Long words wrap (`overflow-wrap: anywhere` on bubble text, as today).
- The reference viewport is **390×844**. Nothing scrolls horizontally.
- Touch targets are **≥44×44 px**: Send, card buttons, Load older and Latest. (Today's buttons are
  `min-height: 40px`, `web/styles.css:325`; the chat's buttons get `min-height: 44px`.)

## 9. Message types

| type | how it looks | source | role / element | accessible name |
|---|---|---|---|---|
| **user** | right, blue bubble | `user_to_orch` (any channel) | `<li>` in the list | sender "You" (visually hidden when grouped) + text |
| **reply** | left, green bubble | `orch_to_user` with kind `reply` (or null) | `<li>` | sender "Orchestrator" + text |
| **prompt card** | full-width card, `--panel` with `--accent` left edge, heading, body, action buttons; answered state shows the choice and "answered on Telegram" or "answered here" | `core_to_user` with kind `prompt`: an operator-facing question (approval, decision, failure, routine once escalated, stall, cap), a grant proposal, or "PR opened" with its link | `<li>` holding an `<article aria-labelledby>` with an `<h3>` | the heading ("Approval needed", "Question", "Permission grant", "PR opened") |
| **notice** | centred, full width, `--notice-bg`, a "Notice" label and an icon (ⓘ, `aria-hidden`); never a bubble (fixes F6) | `orch_to_user` with kind `notice`: account login or health, orchestrator reset or outage | `<li>` with a visible "Notice" label | "Notice: " + text |
| **alert** | `--alert-bg`, `--danger` label | local only: a failed send, the orchestrator off or degraded | `<p>` outside the list; `role="alert"` only for a **new** failure; the standing "orchestrator is off" line is `role="status"` | its text |
| **working** | one muted line between the list and the composer | the `orchestrator.tool` live event (as today) | inside a `role="status"` region | "Working: …" |

**Prompt cards (D2).**
- A card has the **same choices as Telegram** and posts them through the **existing** endpoints:
  `POST /api/questions/{question_id}/answer` (`sb/web/api.py:509`) for questions and
  `POST /api/grants/{grant_id}/answer` (`sb/web/grants_api.py:103`) for grants. A "PR opened" card
  has one action, "Open PR", a link.
- The card's question body reuses `QuestionCard` (`web/components/QuestionCard.tsx:141`) with
  `showRunLink`; it is not a second implementation of the answer shapes.
- **Answered state.** A question card shows its answer and `answered_via` (`QuestionOut`,
  `sb/web/models.py:62-64`): `telegram` → "answered on Telegram", `api` or `web` → "answered here".
  A grant card shows its status and where it was decided (§9a).
- **An answer on either surface settles both.** Telegram already edits its message on any answer
  (`sb/channels/telegram.py:543`); the dashboard card refetches on the live `question.answered`,
  `grant.created` and `grant.declined` events. An expired or cancelled question shows "No longer
  needed" with no actions.

### 9a. Backend shape for F5 and F6

The Part B planner checks this against the code before building.

- **The conversation API returns typed messages.** `MessageOut` (`sb/web/models.py:86-92`) gains
  `kind: Literal["user", "reply", "notice", "prompt"]`, `ref: str | None` and
  `ref_type: Literal["question", "grant", "pr"] | None`. `kind` is derived for old rows:
  `user_to_orch` → `user`; `orch_to_user` with a null kind → `reply`; `core_to_user` → `prompt`.
- **A migration adds `messages.kind` and `messages.ref`** (both nullable `TEXT`; null kind means
  "chat"). Today only `question_id` exists. The migration takes the next free number at build time
  (11 is the latest at `8ac1317`, so 12 unless another lands first).
- **`Core.conversation` includes `core_to_user` rows** whose kind is `prompt`.
  - Prompts, grants and "PR opened" are recorded **once per prompt, even when Telegram is off**.
    Without Telegram, that row uses channel `web`.
  - The Telegram resend loop reads only `channel='telegram'` rows
    (`sb/channels/telegram.py:216-248`), so a `web` row never causes a resend.
  - When Telegram is on, the dashboard shows the Telegram row and **never a second copy**: one
    prompt is one `core_to_user` row, whichever channel.
  - Old `core_to_user` rows (null kind) stay out of the chat, so history doesn't fill with
    duplicates of rows the cards would have shown differently.
- **Notices are written with kind `notice`**: account health (`HealthMonitor._say`) and the
  orchestrator's `_warn`. Their direction stays `orch_to_user`, because the orchestrator's own
  transcript reads `orch_to_user` and that must not change.
- **Grant decisions record their surface.** Both surfaces call `grants.answer_proposal(...,
  by="operator")` today (`sb/web/grants_api.py:110`, `sb/channels/grants_telegram.py:83`), so a card
  can't say where a grant was decided. `answer_proposal` gains a keyword `via` (`"telegram"` or
  `"api"`) recorded in the `grant.created`/`grant.declined` event, and `GrantOut` gains
  `decided_via: str | None` read from that event.
- **The OpenAPI schema and `web/api/schema.d.ts` are regenerated**: `uv run switchboard openapi
  --out web-ui/openapi.json`, then `pnpm --dir web-ui gen:api` (`tests/test_openapi.py` fails
  otherwise).

## 10. Interactions

- **Enter** sends; **Shift+Enter** makes a new line; the **IME guard** stays
  (`web/pages/Chat.tsx:112-119`). All exist today and must be kept.
- The composer **grows from 1 to 6 lines**, then scrolls inside itself.
- **A failed send keeps the text** and offers **Retry** (in the alert).
- **Send is disabled** when the text is empty, a send is in flight, or the orchestrator is off.
- **A card's buttons lock** while its request is in flight. A choice is final after the server
  accepts it; a 409 (already answered elsewhere) shows the settled state, not an error.
- **Copying** works with the native selection; no custom menu.
- **Scrolling** uses `behavior: "auto"` under `prefers-reduced-motion: reduce`, else `"smooth"`
  for the Latest button only; opening and pinning never animate.

## 11. Accessibility (WCAG 2.2 AA)

- The contrast table (§5.4) applies.
- The list is an `<ol aria-label="Conversation">` (as today, so existing flows still find it).
- **One polite live region** announces new replies: a visually hidden `<div aria-live="polite">`
  outside the list that reads "Orchestrator: <first 140 chars>" for each new reply, and "New
  prompt: <heading>" for each new card. **The list itself is not live**, so history is never
  re-read when older messages load.
- Every bubble has an accessible sender: a visually hidden "You:" or "Orchestrator:" when the
  visible label is grouped away.
- The focus ring is a **2 px `--focus` outline with a 2 px offset** on every control
  (`:focus-visible`).
- Cards are `<article>` elements with a heading. Their buttons are named by action ("Approve",
  "Deny", "Grant", "Grant for 1 hour", "No", "Open PR").
- Colour is never the only cue: sides also differ by position and label; notices and alerts carry
  a text label.
- At 200% zoom and 320 px width, nothing is lost (WCAG 1.4.4, 1.4.10).
- `prefers-reduced-motion` is respected (§10).

## 12. Relation to the queued deliveries

The plan has one part per delivery (D1). Order: **A → (B ∥ D) → C.**

| part | delivery | builds (spec sections) | depends on | files it owns |
|---|---|---|---|---|
| A | `t_e56e012b82fa` Dashboard theme: lighter, eye-comfortable palette (soft blue and green) | §5 in full: every token, across the whole dashboard, replacing both `:root` blocks; `--on-accent` on primary buttons (F7); `--on-danger` on the count badge; `--field-edge` on inputs; the `:focus-visible` ring. **Goes first.** | nothing | `web/styles.css` (the token blocks and the `button.primary`, `.count`, input and focus rules), `web/themeContrast.test.ts` |
| B | `t_613abcf99701` Chat UI fixes from the research | §§6-11 except day separators and the Latest button; §9a (backend). F1-F6, F8 (anchoring). **After A.** | A's tokens | `web/pages/Chat.tsx`, new `web/components/chat/*`, `web/lib/chatTime.ts`, the chat block of `web/styles.css`; `sb/web/models.py` (`MessageOut`), `sb/core/service.py` (`conversation`), `sb/core/migrations.py`, `sb/app.py` (`send_to_user`), `sb/channels/telegram.py`, `sb/core/health_monitor.py`, `sb/orchestrator/agent.py`, `sb/core/grants.py`, `sb/web/grants_api.py`; `web-ui/openapi.json`, `web/api/schema.d.ts`; the chat-ui E2E files |
| C | `t_6a9373161ae9` Dashboard Chat: manageable long history | day separators; folding older days; a "Latest ↓" button with an unread count; a filter by type; a toolbar; "fresh start" (a visual divider, and a fresh orchestrator session if the open question below says so). F8 (Latest control). **After B**: needs B's scroll container, grouping and message types. | B | new `web/components/chat/ChatToolbar.tsx`, `DaySeparator.tsx`, `LatestButton.tsx`; fenced edits in `ChatPane.tsx` and `web/styles.css`; the fresh-start endpoint |
| D | `t_d1a1a36276ae` Dashboard: agents panel on the left, chat on the right | a two-pane layout from 900 px up, agents on the left and chat on the right; on a phone, tabs or stacking (its planner decides); plain-English activity lines. **After A, in parallel with B.** It embeds B's `ChatPane` without editing its internals. | A (and B's `ChatPane` export, see the plan) | `web/App.tsx` (routes, layout), new `web/pages/Workspace.tsx`, `web/components/AgentsPanel.tsx`, `web/lib/plainActivity.ts`; fenced layout rules in `web/styles.css` |

**Shared files** are `web/styles.css` and `web/App.tsx`. Each part fences its edits so merges stay
mechanical ([AGENTS.md](../../../AGENTS.md)):

```css
/* Chat UI Part A */
…
/* end Chat UI Part A */
```

and the same with `Part B`, `Part C` and `Part D`. In TSX, `{/* Chat UI Part D */}` … `{/* end Chat
UI Part D */}`; in Python, `# Chat UI Part B` … `# end Chat UI Part B`.

## 13. Assumptions

- **The research notes were unavailable**, so the findings were re-derived from the code. The
  Builder searched again on 2026-10-07: no worktree under `switchboard-worktrees/harness-app/`
  has `.switchboard/chat-ui-research.md`; `git log --all -- '*chat-ui*'` is empty; `git fetch
  origin` had no credentials in the sandbox. If the notes turn up, a finding that differs is
  reconciled in the part that fixes it.
- **The palette values are the planner's**, checked against AA (§5.4). The research's own hex
  values, if they turn up, may replace them only if the contrast table still passes.
- **`--on-danger` is an addition** to the token list the planner proposed. It covers the count
  badge, which would fail on the new dark `--danger`.
- **017's merge trigger is not built yet** (status: idea), so the four deliveries start from the
  operator as usual.
- Grouping uses a **5-minute** window.
- The **12- or 24-hour clock follows the browser locale.**
- The "PR opened" card's link is the `url` in the `workflow.delivered` event; Part B's planner
  checks whether `ref` should hold the workflow id instead.

## 14. Open questions

Non-blocking; the part planners settle them.

1. Should the chat remember the scroll position between visits, or always open at the latest
   message? (This spec: always the latest.)
2. Should "fresh start" (Part C) also reset the orchestrator session, or only add a divider?
3. On a phone, should Part D use tabs or stacked panes?
4. Should notices in the chat be collapsible when many repeat (for example, an account flapping)?
5. Should a "PR opened" card also show the CI state once follow-up 017 exists?
