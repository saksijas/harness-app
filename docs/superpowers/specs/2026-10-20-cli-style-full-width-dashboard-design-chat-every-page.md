# CLI-style full-width dashboard: design (Chat + every page)

Status: approved by the operator in brainstorming (2026-10-20). No code yet.
Mockups (static HTML, inline CSS, open in a browser at any width):

| File | What it shows | Decision |
|---|---|---|
| `.switchboard/mockups/chat-a-slim.html` | Slim chat: sans font, name labels, tinted own lines | rejected |
| `.switchboard/mockups/chat-b-hybrid.html` | **Hybrid CLI**: `›`/`●` markers, time gutter, sans prose, monospace tables, status lines, `❯` prompt and footer | **chosen** |
| `.switchboard/mockups/chat-c-terminal.html` | Full terminal: everything monospace, like Claude Code | rejected (hard to read on a phone) |
| `.switchboard/mockups/app-a-fluid.html` | Fluid pages: no max-width, same structure, 120ch prose cap | **chosen** |
| `.switchboard/mockups/app-b-panes.html` | Side-by-side panes at ≥1800px | rejected for now (possible follow-up) |

## 1. Intent

The operator's words: *"I don't see much. Cleaner, with more data and messages visible. On a big screen
half of the screen is dark; chat should take over all of it. Maybe remove the boxes. Put crew on the
side or remove it. I'm used to a CLI look where it formats messages. If I ask for ETA and progress I get
a nice response from Claude CLI."* Added mid-session: *every page* should use the full width (the
operator's screen is about 3400px wide), and options should be shown as mockups.

Success means:
- On any desktop width, nothing sits in a centred island. Chat and every page run edge to edge, and only prose has a readable measure.
- Chat shows more messages and data at once, without bubbles, avatars or boxed cards.
- An "ETA / progress?" question gets a compact, Claude-CLI-style answer: a bold lead, a table and notes, with numbers that come from Core data, not from the model's guesses.
- Inbox gets no chat. It only gets the same full-width rule as every other page.

### What the operator's screenshots show (described by the orchestrator; I could not open them)
- **Current Chat (1–3):** a left rail; Chat | Decisions tabs; an "Orchestrator" card with a header and search; a centred "1 question needs you" pill; a "Today · 21 messages" divider; a narrow centred column with avatar, name, time and "via Telegram"; an attention bar above a large rounded composer; a separate right-hand "Crew" card; about half the screen empty.
- **Target (4, Claude Code CLI):** monospace, edge to edge, `●` before each assistant message, a bold lead sentence, bold section labels, bordered tables (Phase / Tasks / Share / Done / ETA from now, with cells like `✅ 100%` and `🔄 87%`), a "Notes on the estimate:" dash list, dim status lines, "Jump to bottom", a `❯` prompt, and a dim status footer (model, context %, branch, agents, PR, elapsed and tokens).
- **Task page (5):** the same narrow centred column: "Needs you" header, Pause/Stop, Details, Work with run steps, and a Decision card with radio options.

## 2. Root causes in the code (as of `2f8dc54`)

| Symptom | Cause |
|---|---|
| Dark half on wide screens | `main { max-width: 1400px; margin: 0 auto }` (`web-ui/src/styles.css:111`); thread, status and composer are capped at `780px` (`:471`, `:785`, `:844`, `:860`, dock `:3113`); the Crew column is a fixed `320px` (`:2413`) |
| Dark band under the chat | `.chat-page[data-wide="true"] .chat { height: calc(100dvh - 168px) }` (`:3213`) |
| Other pages narrow | `--page-max: 72rem` on Home, Tasks, Task and Issues; `.run` at 780px (`:2642`); `.inbox-page` at 720px (`:2457`) |
| Chrome | Tabs **and** an "Orchestrator" header; a `surface-1` box; accent bubbles; avatars; bordered compact cards; a needs-you pill |
| Replies not formatted | `orchestrator/prompt.py:48`: *"Keep it short: a few plain lines, no tables, no Markdown formatting."* The renderer (`lib/markdown.tsx`) has no tables |
| No real ETA | The snapshot (`core/snapshot.py`) has no times for runs, and only the current step kind for deliveries |
| Telegram constraint | One reply goes to both channels: `telegram.send_to_user` records the text and posts it as plain text, never with a parse_mode (`channels/telegram.py:433-449`) |

## 3. Design

### 3.1 App-wide layout: fluid pages (App A)
- Delete the width caps: `main` 1400px, `--page-max` usage (Home, Tasks, Task, Issues, `.home-page`, `.tasks-page`, `.task-page`), `.run` 780px and `.inbox-page` 720px. The token `--page-max` goes away.
- Desktop page padding becomes `--s5` (24px) on the sides. Phones keep their current padding.
- Pages keep their current grid structure. The Task page keeps its main column plus the `--panel-w` Details column, the Home page keeps its side panel, and Settings keeps its sub-nav.
- A new token `--measure: 120ch` is the only width cap, applied to **prose blocks only**: `.markdown`, plan text, run summaries, decision bodies, report prose and `.page-header` descriptions. Lists, tables, code, logs and stepper rows use the full width.
- Inbox: the width change only. No chat is added (operator instruction).

### 3.2 Chat layout (desktop ≥1024px)
```
│rail│ Chat · Decisions (1)                                                   ⌕ │  ← one 36px top bar
│    │── Today · 21 messages ──                                                 │
│    │17:20 › where are we on M4? progress and ETA                              │
│    │17:21 ● **M4 delivery is about 52% done …** (prose wraps at 120ch)        │
│    │        ┌Phase──┬Tasks┬Share┬Done────┬ETA┐  (tables/code may go wider)    │
│    │      Worked for 21s · status, pr_watch_status · via Telegram             │
│    │      ◐ Push the branch for chat · $ git push                  [Allow a]  │
│    │─ dock: 1 of 1 ◐ Edit the app for chat · /work/app/src/app.py [Review →] ─│
│    │ ❯ Message the orchestrator…                                    + 📎  ↑   │
│    │ orchestrator on · claude-a 42% · ●3 working · ◐1 needs you · ○2 queued … crew ▸ │
```
- **Edge to edge.** The Chat route fills `100dvh` as a flex column: top bar, thread (the only scroller), dock, prompt, footer. No hardcoded `calc()` height and no outer `surface-1` box. The page background is the chat.
- **One top bar:** the tablist `Chat · Decisions (n)` plus the search icon. The "Orchestrator" `h1` becomes `sr-only`, so the heading stays in the a11y tree. The "N questions need you" pill is removed, because the footer carries the count and jumps to the oldest open decision (`scroll.revealWaiting`).
- **Thread:** full width with `--s5` side padding. Prose is capped at `--measure`, left-aligned. Tables, code blocks and decision rows may use the full width.
- **Bottom stack:** the dock (one framed row, as today), then the **`❯` prompt** (the existing `Composer` restyled as a full-width strip with top and bottom rules; `+`, attach, paste/drop and Enter-to-send unchanged), then the **CLI footer**.
- **CLI footer** (`components/chat/ChatFooter.tsx`, new), in monospace at `--fs-xs` and `--text-3`:
  - The fields are:
    - `orchestrator on|off`, from the conversation page's `orchestrator_on`.
    - The tightest account's usage %: the same `GET /api/accounts` `capacity[]` row that Home's `CapacityStrip` picks as "tightest" (`components/CapacityBar.tsx`). Hidden when there is no reading or it is stale.
    - `● N working · ○ N queued`, from `useCrew`. Between them, `◐ N need you`: the open decisions in the thread, the same `waiting` count the old pill showed, with the pill's accessible name ("2 questions need you").
    - `N PRs watched`, from `usePrWatches()` (live ones only), linking to the newest.
    - `last reply Xm` on the right, from the newest orchestrator message.
    - `crew ▸`.
  - The counts open the Crew drawer. "need you" jumps to the oldest open decision.
  - Fields with no data are left out, never shown as `0` noise (except the three crew counts).

### 3.3 Message rendering rules (look B)
- **Row grid:** `[time gutter 52px][marker 18px][body]`.
  - **Your line:** `›` in `--accent`, body in `--text-2` with a faint full-row tint, plain text (`pre-wrap`).
  - **Orchestrator line:** `●` in `--text`, body through the safe Markdown renderer.
  - Consecutive messages from the same sender (today's `buildRows` first/last grouping) drop the time and the marker. The sr-only "You:" / "Orchestrator:" prefix stays on every row.
- **Fonts:** prose in sans at a new token `--fs-chat: 15px` on desktop (16px on coarse pointers). This needs `tokens.test.ts`'s `FONT_OK` extended; it is a deliberate exception to Pair Task 26's "no body font shrinks". Monospace (`--mono`) is used for the time gutter, tables, code, every dim status line, the day rule, the prompt and the footer.
- **Rhythm:** 2px between grouped rows, 10px between groups.
- **Markdown inside replies:**
  - The bold lead renders as normal `strong`.
  - **Bold section labels** are a `strong` paragraph on its own line.
  - Headings, if any, render at `--fs-chat` bold with 8px above and 2px below.
  - Lists: 2px between items, 18px indent.
  - Inline code: monospace on a faint background.
  - Code blocks: `--surface-2`, 13px monospace, scroll sideways, square corners.
  - **Tables:** monospace, `1px` borders at `rgb(text / .18)`, `2px 10px` cells, header in `--text-2`, and their own sideways scroll.
- **Dim status lines** (monospace, `--text-3`, indented to the body column):
  - After a finished turn: `Worked for 21s · status, pr_watch_status · via Telegram`. This replaces the `WorkingIndicator` bubble; while working it reads `✻ Working… 8s · checked status, started a run ▸`, which expands to the tool lines.
  - Notices: `● Agent "Live build desktop" finished · 13m 23s` or `ⓘ <notice text> · 17:01`. This replaces `NoticePill`.
  - Resolved decision: `✓ Allowed pytest -q · 17:22`.
  - Unread: `── 3 new ──` in `--success`.
  - Failed send: `--danger` marker, then `Not sent: <reason> · Retry · Discard` inline.
- **Decision rows in the thread** (approval, group, question, grant, delivery, draft): the `compact` variants lose their border and background. Each is one line with the kind icon, title, `·` detail (monospace for commands and paths) and the action button on the right (32px desktop / 44px touch). Open ones have a 2px `--attention` left tick. The dock keeps its framed single row, and `a`/`d`, prev/next and "hidden part opens instead of answering" are unchanged.
- **Unchanged behaviour:** open-at-latest, the unread position, day groups (now as the `── Today · 21 messages ▾ ──` rule), Load older, search and jump-to-hit, Show more fold, copy (at the end of the first row, on hover; always on touch), attachments (left-aligned), the polite live announcement, and Jump to latest (`Jump to bottom ↓`, a centred text link above the dock).

### 3.4 Crew
- `CrewPanel`, `CrewRow`, `readCollapsed`, `sb.crewCollapsed` and the `.chat-page` grid columns are removed.
- `CrewDrawer` (`components/CrewDrawer.tsx`, new) is built on the existing `Sheet`. It opens on the right on desktop and as a bottom sheet on phones. Its content is today's crew list (`useCrew`, `crewOrder`, avatars and status pills, notes). It keeps `j/k` inside the list, and tapping a needs-you item closes the drawer and reveals the question in the thread (`revealQuestion`).
- It opens from the footer's `crew ▸` or counts, or with the **`c`** hotkey (Chat scope, ignored while typing; listed in the keyboard map).

### 3.5 Phones (<1024px)
- Same look B. The time gutter is narrower (40px), and a time shows only on the first row of a group. Prose stays at 16px.
- The avatar row above the chat is gone. The footer shortens to `● 3 · ◐ 1 · ○ 2 · crew ▸` and opens the bottom sheet.
- The phone layout keeps the exact-one-screen flex column (`fix-m4-scroll` rules), the tab bar, the dock and the composer safe-area padding. Every control stays ≥44px.

### 3.6 Status answers, ETA data and Telegram
**Snapshot** (`core/snapshot.py`; the times use `core.clock()`):
- `runs[]` gain `elapsed_min` (now − `runs.created_at`) and `idle_min` (now − `last_activity_at`).
- `deliveries[]` gain:
  - `stage`: one of `plan|build|check|review|pr`, mapped from the open step kind with the same five stages as `DeliveryStages.tsx`.
  - `stage_n` (1–5) and `stage_total: 5`.
  - `elapsed_min` (since the workflow started) and `stage_elapsed_min` (since the open step's `started_at`).
  - `left_typical_min`: the median of the current stage's kind minus `stage_elapsed_min` (floored at 1), plus the medians of the stages still to come. It is `null` when any needed median is `null`.
- A new top-level `typical: {plan: 12, build: 34, validate: 6, review: 9, …}` holds median minutes per `workflow_steps.kind` over steps with `finished_at` in the last 30 days and `status = succeeded`, or `null` below **5** samples. It is one grouped SQL query, with medians computed in Python.

**Prompt** (`orchestrator/prompt.py`): replace the rule at `:48-51` with:
> The user sees only what you send with reply_to_user. Keep it short. You may use light Markdown: a
> bold lead sentence, bold section labels on their own line, `-` lists, backticks for config keys, file
> names, commands and identifiers, and tables of at most 5 columns and 10 rows. No `#` headings, no
> HTML, no images. When the user asks about progress, status or an ETA, answer as: one bold line
> (overall state and time left), then a table (one row per run or delivery: name, stage `n/5`,
> elapsed, left), then optionally "Notes on the estimate:" as a short list. Take times only from the
> status snapshot: say "~N min (typical)" from `left_typical_min`, and "no estimate yet" when it is
> null. Never invent a time.

The TL;DR rule stays. `tests/test_claude_brain.py` pins the prompt text and is updated with it.

**Web** (`lib/markdown.tsx`): add a `table` block for GFM pipe tables: a header row, then a `|---|` delimiter row (with optional `:` alignment), then body rows. Cells go through `inline()`, a row with a different cell count is padded or cut, and anything that isn't a valid table stays a paragraph. It stays text-only and keeps the `security.test.ts` guarantees.

**Telegram** (a new pure `plain_for_telegram(text) -> str` in its own module `channels/plain_text.py`, because `render.py` is already 962 lines; called only at `telegram.py:449` before `truncate`):
- `**x**` / `__x__` become `x`, and a bold label line stays as its own line.
- A pipe table becomes one line per body row, `• <cell1> — <cell2> · <cell3> · …`. The header and delimiter rows are dropped.
- `#` headings lose their hashes. Lists, backticks and emoji stay. Text inside code fences is left as it is.
- The stored message keeps the original Markdown, so the web renders it in full. Notices are untouched.

## 4. Phased deliveries

Each item is one delivery. 1 goes first, because it adds the shared tokens (`--measure`, `--fs-chat`, `--fs-mono`) and the Look seed. After it, 2 and 4 can run in parallel. 3 needs 2. 5 needs 4, because the prompt must not ask for tables before both channels render them.

| # | Delivery | Main files | Depends on |
|---|---|---|---|
| 1 | **Full-width shell and fluid pages** (§3.1) | `styles.css` (`main`, `.home-page`, `.tasks-page`, `.task-page`, `.issues-page`, `.run`, `.inbox-page`, tokens fence: drop `--page-max`, add `--measure`), page-level prose classes | — |
| 2 | **Chat layout, footer and Crew drawer** (§3.2, §3.4, §3.5) | `pages/ChatPage.tsx`, `pages/Chat.tsx` (head, pill, bottom stack), new `components/chat/ChatFooter.tsx`, new `components/CrewDrawer.tsx`, `components/CrewRow.tsx` (keep `useCrew` and its helpers, drop panel and row), `chat/Composer.tsx` (prompt styling), `lib/hotkeys` map (`c`), `styles.css` (new fenced block; remove `.chat-page` grid, `.crew-panel`, `.crew-row`, the `calc()` heights, the 780px caps) | 1 for the `main` cap (or it fences its own Chat override) |
| 3 | **Look-B rows and borderless decisions** (§3.3) | `chat/MessageRow.tsx` (gutter, marker, no avatar), `WorkingIndicator.tsx` and `NoticePill.tsx` (dim-line variants for chat), compact variants in `ApprovalCard.tsx`, `QuestionCard.tsx`, `DecisionCard.tsx`, `TaskDraftCard.tsx` (styling only), `styles.css` (one fenced block; `--fs-chat` token), `tokens.test.ts` (`FONT_OK`) | 2 (same files: `Chat.tsx`, `styles.css`) |
| 4 | **Markdown tables and Telegram plain text** (§3.6, web plus channel) | `lib/markdown.tsx` and its test, new `channels/plain_text.py` (`plain_for_telegram`), `channels/telegram.py:449` | 1 (tokens) |
| 5 | **Snapshot timing, typical ETA and prompt rules** (§3.6 backend) | `core/snapshot.py`, `orchestrator/prompt.py`, `tests/test_claude_brain.py` | 4 |

Fence shared-file edits (`# chat-cli Task <n>` / `/* chat-cli Task <n> */`) so merges stay mechanical (AGENTS.md).

## 5. Testing (E2E first, per AGENTS.md)

Before writing code, each delivery lists its failure modes (below) and turns them into E2E checks with a committed artifact.

- **D1:** Look run `e2e/look-*.spec.ts` (phone 390×844 and desktop 1280×800) plus a **new 2560×1200 desktop project** for Home, Tasks, Task, Run, Issues, Worktrees, Settings and Chat. The spec asserts that the main content's right edge is within `--s5` of the viewport edge, and that a `.markdown` block's width is ≤120ch. Screens go to `e2e/screens/look-cli-*.png`, committed and never compared.
  - Failure modes: horizontal overflow on phones; sticky Details panel height; settings sub-nav stretching; long unbroken strings (URLs, paths) overflowing now that there is no cap.
- **D2:** extend `e2e/look-chat.spec.ts` (world `tests/e2e/look_server.py`). Check the following at 1280 and 2560:
  - The thread fills from the top bar to the dock with no gap under the footer.
  - The Crew drawer opens from the footer and with `c`; `j/k` work; tapping a needs-you item reveals the question.
  - The footer counts match `/api/overview`.
  - The phone has no avatar row and the bottom sheet opens.

  Failure modes: `c` firing while typing; focus lost when the drawer closes; the dock and footer covering the last message; iOS safe area.
- **D3:** the same Look spec with a seeded conversation (grouped turns, a notice, a failed send, an approval, a resolved approval, a delivery card, a long folded reply, an attachment). Assert the markers, the absence of `.avatar`, a monospace computed font on the status lines, decision rows with no border, `a`/`d` still answering the docked card, and fold, search hit and copy still working.
  - Existing unit tests that assert the old classes are updated, not deleted blindly: `ChatUi.test.tsx`, `ChatPolish.test.tsx`, `WarmTheme.test.tsx`, `CrewRow.test.tsx`, `m5Styles.test.ts`, `tokens.test.ts`.
- **D4:** a Python E2E in the attention/Telegram world (`tests/e2e/test_attention_telegram.py` style) sends a reply containing a bold lead, a table, a list and a code fence. The artifact `tests/e2e/artifacts/chat_cli_telegram.e2e.json` holds the exact posted Telegram text and the stored message text, which must be the original. The web side gets a Look seed with a table reply, checked for sideways scrolling on the phone.
  - Failure modes: pipes inside backticks treated as cells; a table inside a code fence converted; an unclosed table at the end; truncation cutting mid-row; HTML in cells (must stay text).
- **D5:** an E2E world with fixed clock-seeded runs and finished `workflow_steps` (4 samples, then 5) produces `tests/e2e/artifacts/snapshot_timing.e2e.json`. It shows `typical` going from null to a value, and `left_typical_min` for a delivery in each stage.
  - Failure modes: an open step with no `started_at`; negative elapsed from clock skew (floor at 0); manual runs without a step; a stack review counted as a delivery (it must not be).
- **Every delivery:** `uv run pytest -q` and `uv run ruff check .` from `switchboard/`; `pnpm check` and the relevant `pnpm e2e:*` from `web-ui/`. If `switchboard/evals/set.yaml` exists at build time and lists `orchestrator/prompt.py` in `gate_paths`, D5's PR carries an **Eval delta** block (`switchboard eval cite RUN`). It is absent at `2f8dc54`.

## 6. Risks and open points

- **Model compliance:** the orchestrator may still invent ETAs or produce wide tables. Mitigation: the prompt's "only from the snapshot" rule, a hard 5×10 table limit, and Telegram's line conversion degrading gracefully. Watch the first week of replies; this is an eval candidate.
- **Telegram readability:** a table becomes bullet lines, so a very wide table becomes long lines. That's acceptable; the cap is 5 columns.
- **The "typical" ETA is crude:** medians per step kind ignore task size and correction cycles. The answer always says "(typical)" and the notes explain it. A per-repo or per-persona median is a possible follow-up.
- **Lines on wide screens:** only prose is capped (`--measure`). If tables or logs feel too wide at 3400px, add a `max-width` per component, not a page cap.
- **Test churn:** chat unit tests assert many old classes. D2 and D3 must update them in the same PR.
- **Pair Task 26's "no body font shrinks" rule** is deliberately broken for desktop chat prose only (15px). Phones stay at 16px.
- **Follow-ups not in scope:** App B panes (`app-b-panes.html`) for the Task page at ≥1800px, a density toggle, and a live, self-updating status card.

---

# CLI-style full-width dashboard: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to carry out this plan task by task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every dashboard page runs edge to edge. Chat reads like a Claude-CLI transcript (look B) with a CLI footer and a Crew drawer. "ETA / progress" answers are compact tables grounded in Core timing data, and Telegram gets a clean plain-text copy.

**Architecture:** The work is a restyle in place (approach 1 of the design).
- Chat keeps its data flow (`pages/Chat.tsx`: thread merge, sends, turns, dock, hotkeys).
- The layout moves into `ChatPage`, the CSS goes into fenced blocks, and there are three new small components: `Crew`, `CrewDrawer` and `ChatFooter`.
- Markdown gains tables on the web, and a pure Python converter makes Telegram's copy.
- The snapshot gains timing from `runs` and `workflow_steps`, through a new `core/timing.py`, and the prompt asks for the status-answer shape.

**Tech stack:** React 19 + TypeScript + Vite, vitest and Testing Library, Playwright Look specs (`pnpm e2e:look`), Python 3 + FastAPI + SQLite, pytest E2E worlds (`tests/e2e/`).

**Spec:** the design above, in this file (sections 1–6). Mockups are in `.switchboard/mockups/`; look B is `chat-b-hybrid.html` and the app layout is `app-a-fluid.html`.

## Global Constraints

- The only width cap is `--measure: 120ch`, on prose blocks. No page, column or composer `max-width` survives Task 1 (except `max-width: 100%` overflow guards).
- Sizes are tokens only. `styles.css` after `/* end tokens */` may use only `font-size: var(--fs-*)`, `--r-*` radii and the 640/1024 breakpoints (`src/tokens.test.ts`). New tokens: `--measure: 120ch`, `--fs-chat: 15px`, `--fs-mono: 13px`.
- Every colour comes from the existing tokens. `src/themeContrast.test.ts` must still pass in light and dark.
- Touch targets are ≥44px on coarse pointers. Desktop controls are ≥24px and normally 32px.
- Message, agent and Markdown text stays React text. There is no `dangerouslySetInnerHTML` (`src/security.test.ts`), only `https://` links become anchors, and HTML in a table cell stays text.
- The stored message keeps the orchestrator's original text. Only Telegram's posted copy is converted, and notices are never converted.
- Every ETA comes from the snapshot's `typical` numbers and is labelled "(typical)". Without one, the answer says "no estimate yet".
- Inbox gets no chat.
- Fence edits in shared files: `// chat-cli Task N` … `// end chat-cli Task N` in TS, `/* chat-cli Task N */` … `/* end chat-cli Task N */` in CSS, `# chat-cli Task N` … `# end chat-cli Task N` in Python.
- Checks per task:
  - From `switchboard/web-ui/`: `pnpm check` (tsc and vitest), plus the named `pnpm e2e:*` config.
  - From `switchboard/`: `uv run pytest -q <files>` and `uv run ruff check .`.
  - Committed Look screens go in `web-ui/e2e/screens/` (never compared). Python E2E artifacts go in `tests/e2e/artifacts/*.e2e.json`; rewrite them with `SWITCHBOARD_UPDATE_ARTIFACTS=1` only after an intended change.

## Review Focus

1. **Pipes that are not table cells:** `a | b` prose with no delimiter row, `|` inside backticks, and a table inside a code fence must all stay as written, on the web (Task 6) and in Telegram (Task 7).
2. **A table wider than a phone** must scroll inside its own box; the page and the thread never scroll sideways (Task 6 Look spec).
3. **`c` typed in the composer or search box** must type the letter, not open Crew. While the drawer is open, `a`/`d` must not answer the dock (Task 3).
4. **Clock skew, missing `started_at`, malformed timestamps:** elapsed values are never negative and never crash the snapshot (Task 8).
5. **Long replies to Telegram:** conversion happens before `truncate`, so the posted text stays ≤3500 UTF-16 units and still ends with the link (Task 7).

---

## Delivery 1: full-width shell and fluid pages

### Task 1: Remove the page caps, add the measure and the shared tokens, seed the CLI chat world

**Files:**
- Modify: `web-ui/src/styles.css`
  - the tokens fence `:7-40`: `--page-max` goes; `--measure`, `--fs-chat` and `--fs-mono` are added
  - `main` `:111-115`; `.home-page` `:2334`; `.tasks-page` `:2337`; `.inbox-page` `:2457`; `.run` `:2642`; `.task-page` `:3025`; `.issues-page` `:3233`
  - a new fenced block at the end
- Modify: `web-ui/src/tokens.test.ts:12` (`FONT_OK`)
- Modify: `tests/e2e/look_server.py` (a new seed and route, fenced)
- Create: `web-ui/e2e/look-wide.spec.ts`

**Interfaces:**
- Produces:
  - CSS tokens `--measure`, `--fs-chat`, `--fs-mono`.
  - The Look route `POST /_test/chat_cli_world`, which returns `{ask, reply, prose, notice}` (message ids). It calls `chat_world` first, so `board_world` is seeded too.
  - The constants `STATUS_REPLY` and `LONG_PROSE` in `look_server.py`.

- [ ] **Step 1: List the failure modes at the top of the new spec, then write it.**

```ts
// web-ui/e2e/look-wide.spec.ts
import { expect, test, type Page } from "@playwright/test";
import { checkPage, needChromium, seed } from "./look";

// chat-cli Task 1: every page uses the full width; only prose keeps a measure.
// The world is tests/e2e/look_server.py /_test/chat_cli_world (chat_world,
// board_world, then a status reply with a too-wide table, a long paragraph
// and a notice).
//
// Ways it can fail, written first:
// 1. a page keeps a max-width and centres (dark margins on a 2560px screen);
// 2. prose runs the full width (no measure);
// 3. a long word, URL or path makes a page scroll sideways once nothing caps it;
// 4. the task page's sticky Details panel grows past the screen;
// 5. a phone page changes at all (it must only lose caps it never reached).

needChromium();

const WIDE = { width: 2560, height: 1200 };

/** The gap between the right edge of main's widest child and the window. */
async function rightGap(page: Page): Promise<number> {
  return page.evaluate(() => {
    const kids = [...document.querySelector("main")!.children].filter((e) => e.getBoundingClientRect().width > 0);
    return window.innerWidth - Math.max(...kids.map((e) => e.getBoundingClientRect().right));
  });
}

/** --measure in px, in the body font. */
async function measurePx(page: Page): Promise<number> {
  return page.evaluate(() => {
    const probe = document.createElement("p");
    probe.style.cssText = "position:absolute;visibility:hidden;width:var(--measure)";
    document.body.append(probe);
    const w = probe.getBoundingClientRect().width;
    probe.remove();
    return w;
  });
}

test("every page uses the full width; prose keeps its measure", async ({ page, request }, info) => {
  const who = info.project.name;
  await seed<Record<string, string>>(request, "/_test/chat_cli_world");
  const board = (await seed<Record<string, Record<string, string>>>(request, "/_test/board_world"))[who]!;
  const routes = ["/", "/tasks", `/tasks/${board.building}`, "/runs/r_chat_grant", "/issues", "/worktrees", "/settings/general", "/chat"];
  if (who === "desktop") await page.setViewportSize(WIDE);
  for (const route of routes) {
    await page.goto(`/app${route}`);
    await expect(page.locator("main > *").first()).toBeVisible();
    await checkPage(page, `wide${route}`); // 3, 5
    if (who !== "desktop") continue;
    expect(await rightGap(page), `${route}: right margin`).toBeLessThanOrEqual(24 + 2); // 1
    const widest = await page.evaluate(() =>
      Math.max(0, ...[...document.querySelectorAll(".markdown > p")].map((p) => p.getBoundingClientRect().width)),
    );
    expect(widest, `${route}: prose measure`).toBeLessThanOrEqual((await measurePx(page)) + 1); // 2
    if (route.startsWith("/tasks/")) {
      const bottom = await page.locator(".details-panel").evaluate((e) => e.getBoundingClientRect().bottom);
      expect(bottom, "Details fits the screen").toBeLessThanOrEqual(WIDE.height); // 4
    }
    await page.screenshot({ path: `e2e/screens/look-cli-wide${route.replace(/\W+/g, "-")}-desktop.png` });
  }
});
```

- [ ] **Step 2: Add the seed and the route to `tests/e2e/look_server.py`.** The seed goes after `seed_chat`; the route goes after the Pair Task 26 route in `make_app`. Also add a line about it to the module docstring.

```python
# chat-cli Task 1
STATUS_REPLY = "\n".join((
    "**M4 delivery is about 52% done, with roughly 17 hours of build time left (typical).**",
    "",
    "**Phases**",
    "",
    "| Phase | Tasks | Share | Done | ETA from now |",
    "|---|---|---|---|---|",
    "| 1 Core | 6 | 20% | ✅ 100% | — |",
    "| 2 Telegram | 5 | 25% | ✅ 100% | — |",
    "| 3 Dashboard | 8 | 35% | 🔄 37% | ~11h |",
    "| 4 Polish | 4 | 20% | ⏳ 0% | ~6h |",
    "| 5 " + "internationalisation-" * 6 + "end | 1 | 0% | ⏳ 0% | `src/switchboard/channels/plain_text.py` |",
    "",
    "Notes on the estimate:",
    '- "Typical" is the median of the last 30 days\' build steps (14 steps).',
    "- 2 runs are working now; review cycles are not included.",
))
LONG_PROSE = "This reply is one long paragraph that must wrap at the measure. " * 12


def seed_chat_cli(core: Core) -> dict[str, str]:
    """After chat_world: a question, a status reply with a table (one row far
    too wide for a phone), one long paragraph and a notice. {ask, reply,
    prose, notice}: message ids."""
    ask = core.record_message("user_to_orch", "web", "where are we on M4? progress and ETA")
    reply = core.record_message("orch_to_user", "telegram", STATUS_REPLY)
    prose = core.record_message("orch_to_user", "web", LONG_PROSE)
    notice = core.record_message(
        "orch_to_user", "web", 'Agent "Live build desktop" finished · 13m 23s', kind="notice"
    )
    return {"ask": ask.id, "reply": reply.id, "prose": prose.id, "notice": notice.id}


# end chat-cli Task 1
```

```python
    # chat-cli Task 1
    cli_ids: dict[str, str] = {}

    @control.post("/chat_cli_world")
    async def chat_cli_world() -> dict[str, str]:
        """After chat_world (and so board_world): the newest messages are this world's."""
        if not cli_ids:
            await chat_world()
            cli_ids.update(seed_chat_cli(core))
        return cli_ids

    # end chat-cli Task 1
```

- [ ] **Step 3: Run the spec to see it fail on the margins.**
  Run: `cd switchboard/web-ui && pnpm e2e:look -- look-wide.spec.ts`
  Expected: the desktop project fails with `/: right margin` (the gap is about 1100px). Phone passes.

- [ ] **Step 4: Change the tokens fence in `styles.css`.** In `:root` (line 35), replace `--page-max: 72rem;` with `--measure: 120ch;`, and add `--fs-chat: 15px; --fs-mono: 13px;` to the type line (32). Then run `grep -rn "page-max" src` and replace every use. The known uses are the rules edited in Step 5. If a test pins `--page-max`, update it to `--measure`.

- [ ] **Step 5: Remove the caps, editing in place.**
  - `main { padding: 12px; max-width: 1400px; margin: 0 auto; }` becomes `main { padding: 12px; }`.
  - `.home-page`: delete `max-width: var(--page-max); margin-inline: auto;`.
  - `.tasks-page { max-width: var(--page-max); margin-inline: auto; }`: delete the whole rule.
  - `.inbox-page`: delete `max-width: 720px; margin-inline: auto;`.
  - `.run`: delete `max-width: 780px; margin-inline: auto;`.
  - `.task-page`: delete `max-width: var(--page-max); margin: 0 auto;`.
  - `.issues-page`: delete `max-width: var(--page-max); margin-inline: auto;`.

  Then append this block at the end of the file:

```css
/* chat-cli Task 1: pages run edge to edge (spec §3.1); only prose keeps a
   readable measure. Lists, tables, code, logs and steppers use the width. */
@media (min-width: 1024px) {
  main { padding: var(--s4) var(--s5); }
}
.markdown > :is(p, ul, ol, h3, h4, h5, h6),
.page-header p,
.action-body,
.run-details p { max-width: var(--measure); }
main { overflow-wrap: anywhere; }
/* end chat-cli Task 1 */
```

- [ ] **Step 6: Allow the new type tokens.** In `src/tokens.test.ts:12`:

```ts
const FONT_OK = /^(var\(--fs-(xs|sm|md|lg|xl|chat|mono)\)|inherit|1em|max\(16px, 1em\))$/;
```

- [ ] **Step 7: Run the checks.**
  Run: `cd switchboard/web-ui && pnpm check && pnpm e2e:look`
  Expected: everything passes. `look-wide` passes in both projects, and the other Look specs are unchanged. If `look-chat`'s row count rises, that's expected (the thread is wider).

- [ ] **Step 8: Commit.**

```bash
git add web-ui/src/styles.css web-ui/src/tokens.test.ts web-ui/e2e/look-wide.spec.ts web-ui/e2e/screens/look-cli-wide-*.png tests/e2e/look_server.py
git commit -m "feat(web-ui): every page runs edge to edge; prose keeps a 120ch measure (chat-cli Task 1)"
```

---

## Delivery 2: Chat layout, CLI footer and Crew drawer

### Task 2: Crew module, Crew list and drawer

**Files:**
- Create: `web-ui/src/components/Crew.tsx`. It holds everything shared from `CrewRow.tsx` (`CrewItem`, `noteOf`, `noteFor`, `crewOrder`, `revealQuestion`, `useCrew` (now exported), `Avatar` (now exported), `labelOf`, `onOpen`), plus the new `crewCounts` and `CrewList`.
- Create: `web-ui/src/components/CrewDrawer.tsx`
- Modify: `web-ui/src/components/CrewRow.tsx`. It keeps only `CrewRow`, `CrewPanel` and `readCollapsed`, importing the rest from `./Crew`. Task 3 deletes the file.
- Modify: `web-ui/src/components/Sheet.tsx`, which gains a `direction` prop.
- Rename: `web-ui/src/components/CrewRow.test.tsx` → `web-ui/src/components/Crew.test.tsx` (`git mv`). Keep the row and panel tests until Task 3.

**Interfaces:**
- Produces:
  - `export function useCrew(): { items: CrewItem[]; pending: boolean; error: Error | null; retry: () => void }`
  - `export type CrewCounts = { working: number; needsYou: number; queued: number }`
  - `export function crewCounts(items: CrewItem[]): CrewCounts`
  - `export function CrewList({ onPicked }: { onPicked?: () => void })`
  - `export function CrewDrawer({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void })`
  - `Sheet` accepts `direction?: "bottom" | "right"` (default `"bottom"`).

- [ ] **Step 1: Write the failing tests** in `Crew.test.tsx`, after the existing first `describe` (change its import to `./Crew`):

```tsx
import { CrewDrawer } from "./CrewDrawer";
import { crewCounts, crewOrder, noteOf } from "./Crew";

describe("crew counts (chat-cli Task 2)", () => {
  it("working, needs you and queued, by status", () => {
    const mk = (status: string) => ({ id: status, status, at: "" } as never);
    const items = ["working", "starting", "quiet", "needs_you", "stuck", "up_next", "waiting"].map(mk);
    expect(crewCounts(items)).toEqual({ working: 3, needsYou: 2, queued: 2 });
  });
});

describe("crew drawer (chat-cli Task 2)", () => {
  it("lists the crew in order and j/k move inside it", async () => {
    mockMatchMedia(true);
    routes();
    const user = userEvent.setup();
    renderPage(<CrewDrawer open onOpenChange={() => undefined} />, { path: "/", route: "/*" });
    const dialog = await screen.findByRole("dialog", { name: "Crew" });
    const links = await within(dialog).findAllByRole("link");
    expect(links.map((a) => a.getAttribute("aria-label"))).toEqual([
      "Stuck one, Needs you", "Broken one, Stuck", "Calm one, Working", "Later task, Up next",
    ]);
    links[0]!.focus();
    await user.keyboard("j");
    expect(links[1]).toHaveFocus();
    await user.keyboard("k");
    expect(links[0]).toHaveFocus();
  });
  it("a needs-you pick closes the drawer and scrolls to the card in the thread", async () => {
    mockMatchMedia(true);
    routes();
    const user = userEvent.setup();
    const closed = vi.fn();
    const card = document.createElement("li");
    card.dataset.key = "c:q_new";
    document.body.append(card);
    renderPage(<CrewDrawer open onOpenChange={closed} />, { path: "/", route: "/*" });
    const dialog = await screen.findByRole("dialog", { name: "Crew" });
    await user.click(within(dialog).getByRole("link", { name: "Stuck one, Needs you" }));
    expect(scrollIntoView).toHaveBeenCalled();
    expect(closed).toHaveBeenCalledWith(false);
    card.remove();
  });
});
```

- [ ] **Step 2: Run them to see them fail.**
  Run: `cd switchboard/web-ui && pnpm vitest run src/components/Crew.test.tsx`
  Expected: FAIL with `Failed to resolve import "./Crew"`.

- [ ] **Step 3: Create `Crew.tsx`.** Move the shared code out of `CrewRow.tsx` unchanged; it keeps its `// repolish Task 17` / `C33` / `P2e Task 3` comments. Export `useCrew` and `Avatar`. Add:

```tsx
// chat-cli Task 2: the footer's counts and the drawer's list (spec §3.4).
export type CrewCounts = { working: number; needsYou: number; queued: number };

export function crewCounts(items: CrewItem[]): CrewCounts {
  const n = (...statuses: Status[]) => items.filter((i) => statuses.includes(i.status)).length;
  return { working: n("working", "starting", "quiet"), needsYou: n("needs_you", "stuck"), queued: n("up_next", "waiting") };
}

/** The crew as a list: needs you first; j/k move between rows while focus is
 * inside it; a pick runs `onPicked` (the drawer closes) after its own open. */
export function CrewList({ onPicked }: { onPicked?: () => void }) {
  const { items, pending, error, retry } = useCrew();
  const [selected, setSelected] = useState(-1);
  const root = useRef<HTMLDivElement>(null);
  const onKeyDown = (event: KeyboardEvent<HTMLElement>) => {
    if (event.key !== "j" && event.key !== "k") return;
    if (event.metaKey || event.ctrlKey || event.altKey || isTyping(event.target)) return;
    const rows = Array.from(root.current?.querySelectorAll<HTMLElement>("ul.crew-list > li") ?? []);
    if (rows.length === 0) return;
    event.preventDefault();
    const here = rows.findIndex((row) => row.contains(event.target as Node));
    const from = here === -1 ? selected : here;
    const next = from === -1 ? 0 : step(from, event.key === "j" ? 1 : -1, rows.length);
    setSelected(next);
    rows[next]!.querySelector<HTMLElement>("a")?.focus();
  };
  return (
    <div className="crew-drawer-body" ref={root} onKeyDown={onKeyDown}>
      {pending && <ListSkeleton rows={3} />}
      {error && <ErrorNotice error={error} onRetry={retry} />}
      {!pending && !error && items.length === 0 && <p className="muted">No agents running.</p>}
      <ul className="crew-list">
        {items.map((item, i) => (
          <li key={item.id} className={i === selected ? "selected" : undefined} data-status={item.status}>
            <Link
              to={item.href}
              className="crew-card"
              aria-label={labelOf(item)}
              onClick={(event) => {
                onOpen(item)(event);
                onPicked?.();
              }}
            >
              <Avatar item={item} />
              <span className="crew-text">
                <span className="crew-name">{item.name}</span>
                <span className="crew-state">{item.pill.word}</span>
                <span className="crew-note">{item.note}</span>
              </span>
            </Link>
          </li>
        ))}
      </ul>
    </div>
  );
}
// end chat-cli Task 2
```

- [ ] **Step 4: Give `Sheet` a direction.** In `Sheet.tsx`, add the prop `direction = "bottom"` (type `"bottom" | "right"`). Pass `direction={direction}` to `Drawer.Root`, and use `className={direction === "right" ? "new-sheet sheet-right" : "new-sheet sheet-bottom"}`. `NewTaskSheet.tsx:54-60` already uses this pair, and `.sheet-right` exists (`styles.css:2266`).

- [ ] **Step 5: Create `CrewDrawer.tsx`.**

```tsx
// chat-cli Task 2: the crew in a drawer (spec §3.4): from the right on a
// desktop, from the bottom on a phone. Opened by Chat's footer or `c`.
import { useIsDesktop } from "./AppShell";
import { CrewList } from "./Crew";
import { Sheet } from "./Sheet";

export function CrewDrawer({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const desktop = useIsDesktop();
  return (
    <Sheet open={open} onOpenChange={onOpenChange} title="Crew" direction={desktop ? "right" : "bottom"}>
      <CrewList onPicked={() => onOpenChange(false)} />
    </Sheet>
  );
}
```

- [ ] **Step 6: Run the tests.**
  Run: `cd switchboard/web-ui && pnpm check`
  Expected: PASS, including the old row and panel tests (they still import `CrewRow`/`CrewPanel` from `./CrewRow`).

- [ ] **Step 7: Commit.**

```bash
git add web-ui/src/components/Crew.tsx web-ui/src/components/CrewDrawer.tsx web-ui/src/components/CrewRow.tsx web-ui/src/components/Sheet.tsx web-ui/src/components/Crew.test.tsx
git commit -m "feat(web-ui): Crew module, Crew list and Crew drawer (chat-cli Task 2)"
```

### Task 3: Chat edge to edge: one top bar, the CLI footer, the drawer in place of the panel and row

**Files:**
- Create: `web-ui/src/components/chat/ChatFooter.tsx`
- Modify: `web-ui/src/pages/ChatPage.tsx`, rewritten as below.
- Modify: `web-ui/src/pages/Chat.tsx`
  - New props `searching`, `onSearching`, `onCrew`.
  - `chat-head` (`:527-539`) becomes an `sr-only` h1.
  - The `need-wrap` pill (`:555-562`) is removed.
  - `<ChatFooter>` goes after `<Composer>`.
- Modify: `web-ui/src/components/CapacityBar.tsx:191`: export `tightest`.
- Delete: `web-ui/src/components/CrewRow.tsx`. Move its tests out of `Crew.test.tsx`: delete the "crew row on phones" and "crew panel on desktop" describes, since Task 3's tests replace them.
- Modify: `web-ui/src/styles.css`
  - Delete `.chat-page[data-wide="true"]` grid rules (`:2413-2414`), the `.chat` `height: calc(100dvh - 120px)` (`:372`), the `.chat-page[data-wide="true"] .chat` height (`:3213`), and the `.crew-wrap`, `.crew-row`, `.crew-item`, `.crew-panel*` and `.crew-head`/`.crew-toggle` rules (`:2416-2421`, `:2437-2454`).
  - Keep `.crew-avatar`, `.crew-ring`, `.crew-name`, `.crew-note`, `.crew-state`, `.crew-list`, `.crew-card` and `.crew-text`.
  - `ChatPage` no longer sets `data-wide`, so the phone rules keyed on it (`.chat-page[data-wide="false"]…` at `:2792-2795`) are dead. Delete them; the new block's unscoped `.chat-panel, .chat-page` and `.chat` flex rules replace them. The `.shell-phone .shell-main:has(.chat-page|.chat-shell)` rules stay.
  - Add a fenced block.
- Modify: `web-ui/src/pages/ChatPolish.test.tsx:151` (class `need-pill` becomes `foot-link`).
- Modify: `web-ui/e2e/m4.spec.ts:138` (`.crew-row` becomes the footer's crew button).
- Create: `web-ui/src/pages/ChatCli.test.tsx`; `web-ui/e2e/look-chat-cli.spec.ts`

**Interfaces:**
- Consumes: `useCrew`, `crewCounts` (Task 2); `CrewDrawer` (Task 2); `useBoard(idle)` and `usePrWatches()` (`api/queries.ts:960`, `:772`); `relativeTime(iso)` (`lib/chatTime.ts:79`); `useHotkeys(handlers, enabled, info)` (`lib/hotkeys.ts:134`).
- Produces:
  - `export function ChatFooter(props: { off: boolean; waiting: number; lastReplyAt: string | null; onNeedYou: () => void; onCrew: () => void })`
  - `export function Chat(props: { searching: boolean; onSearching: (open: boolean) => void; onCrew: () => void })`
  - DOM: `.chat-topbar`, `.chat-footer[role=group][aria-label=Status]`, footer buttons `crew ▸` and `N question(s) need(s) you`.

- [ ] **Step 1: Write the failing unit tests** in `web-ui/src/pages/ChatCli.test.tsx`:

```tsx
// chat-cli Task 3: Chat edge to edge with a CLI footer and a Crew drawer.
//
// Failure modes, written first:
// 1. the crew panel or row still renders (the drawer must replace both);
// 2. the footer's crew button or `c` does not open the drawer;
// 3. `c` typed into the composer opens the drawer instead of typing;
// 4. "need you" does not jump to the oldest open decision (the pill's job);
// 5. the search toggle is lost with the header.
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { approvalCard } from "../components/ApprovalCard.test";
import { activeRun, message, overview } from "../test/fixtures";
import { json, mockApi, mockMatchMedia, renderPage } from "../test/utils";

const scrollIntoView = vi.fn();
beforeEach(() => {
  Element.prototype.scrollIntoView = scrollIntoView as unknown as Element["scrollIntoView"];
  scrollIntoView.mockClear();
});
afterEach(() => vi.unstubAllGlobals());

function routes() {
  return mockApi({
    "GET /api/overview": () => json(overview({ runs: [activeRun({ id: "r_1", short_title: "Calm one", title: "Calm one", status: "running" })] })),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
    "GET /api/conversation": () =>
      json({ messages: [message({ direction: "orch_to_user", text: "Hi" })], orchestrator_on: true, next_before: null }),
    "GET /api/approvals": () => json({ cards: [approvalCard({ question_id: "q_1", offer: null, group: "a" })], groups: [], notices: [] }),
  });
}

describe.each([["desktop", true], ["phone", false]] as const)("chat-cli layout on %s", (_name, desktop) => {
  it("no crew panel or row; the footer opens the drawer", async () => {
    mockMatchMedia(desktop);
    routes();
    const user = userEvent.setup();
    renderPage(<App />, { path: "/chat", route: "/*" });
    const footer = await screen.findByRole("group", { name: "Status" });
    expect(screen.queryByRole("complementary", { name: "Crew" })).toBeNull();
    expect(screen.queryByRole("navigation", { name: "Crew" })).toBeNull();
    await user.click(within(footer).getByRole("button", { name: "crew ▸" }));
    expect(await screen.findByRole("dialog", { name: "Crew" })).toBeVisible();
  });
});

describe("chat-cli keys and jumps", () => {
  it("c opens the crew, but typed into the composer it is a letter", async () => {
    mockMatchMedia(true);
    routes();
    const user = userEvent.setup();
    renderPage(<App />, { path: "/chat", route: "/*" });
    const box = await screen.findByRole("textbox", { name: "Message to the orchestrator" });
    await user.click(box);
    await user.keyboard("c");
    expect(box).toHaveValue("c");
    expect(screen.queryByRole("dialog", { name: "Crew" })).toBeNull();
    await user.clear(box);
    box.blur();
    await user.keyboard("c");
    expect(await screen.findByRole("dialog", { name: "Crew" })).toBeVisible();
  });
  it("need you jumps to the open decision", async () => {
    mockMatchMedia(true);
    routes();
    const user = userEvent.setup();
    renderPage(<App />, { path: "/chat", route: "/*" });
    await user.click(await screen.findByRole("button", { name: "1 question needs you" }));
    expect(scrollIntoView).toHaveBeenCalled();
  });
  it("the search toggle lives in the top bar", async () => {
    mockMatchMedia(true);
    routes();
    const user = userEvent.setup();
    renderPage(<App />, { path: "/chat", route: "/*" });
    await user.click(await screen.findByRole("button", { name: "Search chat" }));
    expect(await screen.findByRole("searchbox")).toBeVisible();
  });
});
```

Check the `searchbox` role against `components/chat/ChatSearch.tsx`. If its input is `type="text"`, use `getByRole("textbox", { name: <its label> })` instead. Keep the assertion and change only the query.

- [ ] **Step 2: Run them to see them fail.**
  Run: `pnpm vitest run src/pages/ChatCli.test.tsx`
  Expected: FAIL. No `group "Status"` exists, and the desktop case finds `complementary "Crew"`.

- [ ] **Step 3: Create `components/chat/ChatFooter.tsx`.**

```tsx
// chat-cli Task 3: the CLI footer under the prompt (spec §3.2). One dim
// monospace line; fields with no data are left out. On a phone only the
// counts and "crew ▸" show (.wide-only hides the rest).
import { useBoard, usePrWatches } from "../../api/queries";
import { relativeTime } from "../../lib/chatTime";
import { type CapacityAccount, tightest } from "../CapacityBar";
import { crewCounts, useCrew } from "../Crew";

export function ChatFooter({
  off,
  waiting,
  lastReplyAt,
  onNeedYou,
  onCrew,
}: {
  off: boolean;
  waiting: number;
  lastReplyAt: string | null;
  onNeedYou: () => void;
  onCrew: () => void;
}) {
  const counts = crewCounts(useCrew().items);
  const capacity = (useBoard(false).data?.capacity ?? []) as CapacityAccount[];
  const left = capacity.map(tightest).filter((n): n is number => n !== null);
  const least = left.length > 0 ? Math.min(...left) : null;
  const watches = usePrWatches().data ?? [];
  const newest = watches[0];
  const need = `${waiting} ${waiting === 1 ? "question needs" : "questions need"} you`;
  return (
    <div className="chat-footer" role="group" aria-label="Status">
      <span className="wide-only">{off ? "orchestrator off" : "orchestrator on"}</span>
      {least !== null && <span className="wide-only">{least}% left</span>}
      <button type="button" className="foot-link working" onClick={onCrew} aria-label={`${counts.working} working`}>
        ● {counts.working}<span className="wide-only"> working</span>
      </button>
      <button type="button" className="foot-link need" onClick={onNeedYou} disabled={waiting === 0} aria-label={need}>
        ◐ {waiting}<span className="wide-only"> need you</span>
      </button>
      <button type="button" className="foot-link" onClick={onCrew} aria-label={`${counts.queued} queued`}>
        ○ {counts.queued}<span className="wide-only"> queued</span>
      </button>
      {newest && /^https:\/\//.test(newest.url) && (
        <a className="wide-only foot-link" href={newest.url} target="_blank" rel="noreferrer noopener">
          {watches.length} {watches.length === 1 ? "PR" : "PRs"} watched
        </a>
      )}
      <span className="foot-spacer" />
      {lastReplyAt && <span className="wide-only">last reply {relativeTime(lastReplyAt)}</span>}
      <button type="button" className="foot-link" onClick={onCrew}>
        crew ▸
      </button>
    </div>
  );
}
```

In `CapacityBar.tsx:191`, change `function tightest(` to `export function tightest(`.

- [ ] **Step 4: Rewrite `pages/ChatPage.tsx`.** Keep `ChatTabs` as it is; replace the imports and `ChatPage`:

```tsx
// repolish Task 17: the crew replaces the agents drawer (spec §13.1).
// chat-cli Task 3: one top bar (tabs and search), the chat edge to edge, and
// the crew in a drawer (footer, or `c`) in place of the panel and the row.
import { useState } from "react";
import { useSearchParams } from "react-router"; // Pair Task 24
import { CrewDrawer } from "../components/CrewDrawer";
import { DecisionsList } from "../components/DecisionsList"; // Pair Task 24
import { SearchIcon } from "../components/icons";
import { useHotkeys } from "../lib/hotkeys";
import { Chat } from "./Chat";

const CREW_KEYS = { scope: "chat" as const, labels: { c: "Open the crew" } }; // chat-cli Task 3

export function ChatPage() {
  const [params, setParams] = useSearchParams(); // Pair Task 24
  const tab = params.get("tab") === "decisions" ? "decisions" : "chat";
  const pick = (id: string) => setParams(id === "chat" ? {} : { tab: id }, { replace: true });
  const [searching, setSearching] = useState(false);
  const [crew, setCrew] = useState(false);
  useHotkeys({ c: () => setCrew(true) }, tab === "chat" && !crew, CREW_KEYS);
  return (
    <div className="chat-shell">
      <div className="chat-topbar">
        <ChatTabs tab={tab} onPick={pick} />
        {tab === "chat" && (
          <button
            type="button"
            className="icon-button"
            aria-label="Search chat"
            title="Search chat"
            aria-expanded={searching}
            onClick={() => setSearching((s) => !s)}
          >
            <SearchIcon />
          </button>
        )}
      </div>
      <div role="tabpanel" id={`chat-panel-${tab}`} aria-labelledby={`chat-tab-${tab}`} className="chat-panel">
        {tab === "decisions" ? (
          <DecisionsList />
        ) : (
          <div className="chat-page">
            <Chat searching={searching} onSearching={setSearching} onCrew={() => setCrew(true)} />
          </div>
        )}
      </div>
      <CrewDrawer open={crew} onOpenChange={setCrew} />
    </div>
  );
}
```

`HotkeyInfo` is `{ scope; labels }` (see `Chat.tsx:22`). If the type requires the `HotkeyInfo` annotation, import the type and annotate `CREW_KEYS: HotkeyInfo`.

- [ ] **Step 5: Change `pages/Chat.tsx`.** Make each change inside `// chat-cli Task 3` fences:
  - The signature becomes `export function Chat({ searching, onSearching, onCrew }: { searching: boolean; onSearching: (open: boolean) => void; onCrew: () => void })`. Delete the local `const [searching, setSearching] = useState(false);` (`:401`), and in `pick` (`:404-409`) replace `setSearching(false)` with `onSearching(false)`.
  - The header block `:527-539` becomes `<h1 id="chat-heading" className="sr-only">Orchestrator</h1>`. The section keeps `aria-labelledby="chat-heading"`, and the search button now lives in `ChatPage`.
  - Delete the `{waiting > 0 && (<div className="need-wrap">…</div>)}` block (`:555-562`).
  - After `<Composer … />` (`:617`), add:

```tsx
      {/* chat-cli Task 3 */}
      <ChatFooter
        off={off}
        waiting={waiting}
        lastReplyAt={newestReply?.created_at ?? null}
        onNeedYou={() => scroll.revealWaiting()}
        onCrew={onCrew}
      />
      {/* end chat-cli Task 3 */}
```

  - Import `ChatFooter` from `../components/chat/ChatFooter`, and drop `HelpCircleIcon` and `SearchIcon` if they're no longer used.

- [ ] **Step 6: Delete `components/CrewRow.tsx`** with `git rm`. Remove the "crew row on phones" and "crew panel on desktop" describes from `Crew.test.tsx`, then `grep -rn "CrewRow\|CrewPanel\|readCollapsed" src e2e` and fix every hit.

- [ ] **Step 7: Add the layout CSS.** Make the deletions listed under Files, then append:

```css
/* chat-cli Task 3: Chat edge to edge (spec §3.2): top bar, thread, dock,
   prompt and footer; only the thread scrolls. */
@media (min-width: 1024px) {
  .shell-main:has(.chat-shell) { height: 100dvh; }
  .shell-main:has(.chat-shell) > main { flex: 1; min-height: 0; padding: 0; display: flex; flex-direction: column; }
}
.chat-shell { flex: 1; min-height: 0; gap: 0; }
.chat-topbar { flex: none; display: flex; align-items: center; gap: var(--s2); padding: 0 var(--s5); border-bottom: 1px solid var(--border); }
.chat-topbar .chat-tabs { flex: 1; border-bottom: 0; }
.chat-topbar .icon-button { width: 32px; height: 32px; min-height: 32px; padding: 0; justify-content: center; border-color: transparent; background: transparent; color: var(--text-2); }
.chat-panel, .chat-page { flex: 1; min-height: 0; display: flex; flex-direction: column; }
.chat { flex: 1; min-height: 0; height: auto; background: transparent; border: 0; border-radius: 0; }
.messages, .jump-wrap, .chat-status, .decision-dock { max-width: none; }
.chat-scroll { padding-inline: var(--s5); }
.composer { width: auto; max-width: none; margin: 0 var(--s5); border-radius: 0; border-inline: 0; background: transparent; }
.decision-dock { margin-inline: var(--s5); }
.chat-footer { flex: none; display: flex; flex-wrap: wrap; align-items: center; gap: var(--s1) var(--s3);
  padding: var(--s1) var(--s5) var(--s2); font-family: var(--mono); font-size: var(--fs-xs); color: var(--text-3); }
.chat-footer .foot-link { min-height: 24px; padding: 0; border: 0; background: none; color: inherit; font: inherit; cursor: pointer; text-decoration: none; }
.chat-footer .foot-link:hover { color: var(--text); }
.chat-footer .working { color: var(--working); }
.chat-footer .need { color: var(--attention); }
.chat-footer .need:disabled { color: var(--text-3); cursor: default; }
.chat-footer .foot-spacer { flex: 1; }
.crew-drawer-body { padding-top: var(--s2); }
@media (max-width: 1023.98px) {
  .chat-footer .wide-only { display: none; }
  .chat-topbar, .chat-scroll, .chat-footer { padding-inline: var(--s3); }
  .composer, .decision-dock { margin-inline: var(--s3); }
}
@media (pointer: coarse) {
  .chat-footer .foot-link { min-height: var(--tap); min-width: var(--tap); }
}
/* end chat-cli Task 3 */
```

The phone keeps the existing one-screen rules at `styles.css:2786-2796` and `:3208-3212`. Leave them as they are.

- [ ] **Step 8: Update the old tests.**
  - `ChatPolish.test.tsx:151`: `expect(pill).toHaveClass("foot-link");`
  - `e2e/m4.spec.ts:138`: `await expect(page.getByRole("group", { name: "Status" }).getByRole("button", { name: "crew ▸" })).toBeVisible();`
  - The specs that assert `heading "Orchestrator"` (`look-chat.spec.ts:55`, `m4.spec.ts:123`, `m5.spec.ts:181`) keep working, because a 1px `sr-only` heading counts as visible to Playwright. If one fails, change only that assertion to `toBeAttached()`.

- [ ] **Step 9: Write the Look spec** `web-ui/e2e/look-chat-cli.spec.ts`:

```ts
import { expect, test } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// chat-cli Tasks 3-5: Chat as a CLI transcript (spec §3.2-3.5). World:
// tests/e2e/look_server.py /_test/chat_cli_world.
//
// Ways the layout can fail, written first:
// 1. the thread does not reach the right edge, or a dark band sits under the footer;
// 2. the crew panel or the phone's crew row is still there;
// 3. the drawer does not open from the footer, or Escape leaves it open;
// 4. `c` in the composer opens the drawer;
// 5. footer controls under 44px on a phone.

needChromium();

test("Chat runs edge to edge with a CLI footer and a Crew drawer", async ({ page, request }, info) => {
  const who = info.project.name;
  await seed<Record<string, string>>(request, "/_test/chat_cli_world");
  if (who === "desktop") await page.setViewportSize({ width: 2560, height: 1200 });
  await page.goto("/app/chat");
  const footer = page.getByRole("group", { name: "Status" });
  await expect(footer).toBeVisible();
  const box = await page.evaluate(() => ({
    right: document.querySelector(".chat-scroll")!.getBoundingClientRect().right,
    bottom: document.querySelector(".chat-footer")!.getBoundingClientRect().bottom,
    vw: innerWidth,
    vh: innerHeight,
  }));
  if (who === "desktop") {
    expect(box.vw - box.right, "thread to the right edge").toBeLessThanOrEqual(1); // 1
    expect(box.vh - box.bottom, "no band under the footer").toBeLessThanOrEqual(1); // 1
  }
  await expect(page.getByRole("complementary", { name: "Crew" })).toHaveCount(0); // 2
  await expect(page.getByRole("navigation", { name: "Crew" })).toHaveCount(0);
  const crew = footer.getByRole("button", { name: "crew ▸" });
  await crew.click(); // 3
  const drawer = page.getByRole("dialog", { name: "Crew" });
  await expect(drawer.getByRole("link").first()).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(drawer).toHaveCount(0);
  if (who === "desktop") {
    await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
    await page.keyboard.press("c");
    await expect(drawer).toBeVisible();
    await page.keyboard.press("Escape");
    const text = page.getByRole("textbox", { name: "Message to the orchestrator" }); // 4
    await text.click();
    await text.press("c");
    await expect(text).toHaveValue("c");
    await expect(drawer).toHaveCount(0);
    await text.fill("");
  } else {
    const small = await footer.locator("button").evaluateAll((els) =>
      els.map((e) => e.getBoundingClientRect()).filter((r) => r.height < 44 || r.width < 44).length,
    );
    expect(small, "footer tap targets").toBe(0); // 5
  }
  await checkPage(page, "chat-cli");
  await shoot(page, "cli-chat-layout", "dark", who);
});
```

- [ ] **Step 10: Run everything.**
  Run: `cd switchboard/web-ui && pnpm check && pnpm e2e:look && pnpm e2e:m4 && pnpm e2e:m5`
  Expected: PASS. Look at the screenshots `e2e/screens/look-cli-chat-layout-dark-*.png` next to `.switchboard/mockups/chat-b-hybrid.html`: the layout should match, with the row styling coming in Task 4.

- [ ] **Step 11: Commit.**

```bash
git add -A web-ui/src web-ui/e2e
git commit -m "feat(web-ui): Chat edge to edge with a CLI footer and a Crew drawer (chat-cli Task 3)"
```

---

## Delivery 3: look-B rows and borderless decisions

### Task 4: Message rows: time gutter, `›` and `●` markers, no avatars or labels

**Files:**
- Modify: `web-ui/src/components/chat/MessageRow.tsx:128-185` (the `MessageRow` render)
- Modify: `web-ui/src/styles.css` (a new fenced block at the end)
- Modify: `web-ui/e2e/look-chat-cli.spec.ts` (a second test)
- Modify, only where they assert the removed `.avatar` or `.msg-meta.who`: `src/pages/ChatUi.test.tsx`, `src/components/chat/WarmTheme.test.tsx`, `src/m5Styles.test.ts`. Find them with `grep -rn "avatar\|msg-meta\|who-name" src --include=*.test.*`.

**Interfaces:**
- Consumes: `MessageView` and the `first`/`last` props (unchanged), `clock()` and `fullStamp()` (`lib/chatTime.ts`).
- Produces the DOM per row: `li.msg.(mine|theirs)` > `.msg-gutter` (a `time` on the first row of a group, an empty `span` otherwise), `.msg-mark` (aria-hidden: `›` or `●` on the first row), `.msg-body`, and `p.msg-dim` "via Telegram" on the first row of a Telegram group. The `li.msg` class stays (`look-chat.spec.ts` counts it).

- [ ] **Step 1: Add the failing Look test** to `look-chat-cli.spec.ts`:

```ts
// Ways the rows can fail, written first:
// 6. an avatar, a name label or a right-hand bubble survives;
// 7. the marker is missing, or a grouped row repeats it;
// 8. the time gutter is not monospace;
// 9. a reply's paragraphs run past the measure at 2560px.
test("rows read like a CLI: time gutter, markers, no avatars", async ({ page, request }, info) => {
  const who = info.project.name;
  await seed<Record<string, string>>(request, "/_test/chat_cli_world");
  if (who === "desktop") await page.setViewportSize({ width: 2560, height: 1200 });
  await page.goto("/app/chat");
  const reply = page.locator("li.msg.theirs", { hasText: "This reply is one long paragraph" });
  const mine = page.locator("li.msg.mine", { hasText: "where are we on M4?" });
  await expect(page.locator(".messages .avatar, .messages .msg-meta.who")).toHaveCount(0); // 6
  await expect(mine.locator(".msg-mark")).toHaveText("›"); // 7
  await expect(page.locator("li.msg.theirs", { hasText: "M4 delivery" }).locator(".msg-mark")).toHaveText("●");
  await expect(reply.locator(".msg-mark")).toHaveText(""); // grouped under the reply above
  const left = await mine.evaluate((e) => e.getBoundingClientRect().left - e.parentElement!.getBoundingClientRect().left);
  expect(left, "your lines start at the left").toBeLessThanOrEqual(1); // 6
  const font = await mine.locator(".msg-gutter").evaluate((e) => getComputedStyle(e).fontFamily);
  expect(font).toMatch(/mono/i); // 8
  if (who === "desktop") {
    const p = await reply.locator(".markdown > p").first().evaluate((e) => e.getBoundingClientRect().width);
    expect(p, "measure").toBeLessThan(1400); // 9: 120ch at 15px is about 1080px
  }
  await checkPage(page, "chat-cli-rows");
  await shoot(page, "cli-chat-rows", "dark", who);
});
```

The status reply and the long prose are both `orch_to_user` and seconds apart, so `buildRows` groups them and the prose row is not `first`. If the grouping window splits them, assert the prose row's marker is `●` instead and record why in the spec comment.

- [ ] **Step 2: Run it to see it fail.**
  Run: `pnpm e2e:look -- look-chat-cli.spec.ts`
  Expected: FAIL at 6 (`.avatar` count 1+).

- [ ] **Step 3: Rewrite the `MessageRow` render** (`MessageRow.tsx:128-185`). Keep `classes`, `via`, `who` and `send` as they are; the return becomes:

```tsx
  // chat-cli Task 4: look B (spec §3.3): a time gutter and a marker on a
  // group's first row, the body beside them; no avatar, no name label.
  return (
    <li className={classes} data-key={message.key}>
      {first ? (
        <time className="msg-gutter" dateTime={message.at} title={fullStamp(message.at)}>
          {clock(message.at)}
        </time>
      ) : (
        <span className="msg-gutter" />
      )}
      <span className="msg-mark" aria-hidden="true">
        {first ? (message.mine ? "›" : "●") : ""}
      </span>
      <div className="msg-body">
        <span className="sr-only">{who}: </span>
        {message.attachments && message.attachments.length > 0 && <MessageFiles files={message.attachments} />}
        {(message.text || !message.attachments?.length) && (
          <div className={folded ? "msg-text folded" : "msg-text"}>
            {message.mine ? message.text : <Markdown text={message.text} />}
          </div>
        )}
        {foldable && (
          <button type="button" className="msg-fold" aria-expanded={!folded} onClick={onToggleFold}>
            {folded ? "Show more" : "Show less"}
          </button>
        )}
        {first && via && <p className="msg-dim">via Telegram</p>}
        {send && send.status !== "failed" && <p className="msg-state">Sending…</p>}
        {send?.status === "failed" && (
          <div className="msg-state">
            <p role="alert">Not sent: {send.error}</p>
            <div className="actions">
              <button type="button" onClick={onRetry}>
                Retry
              </button>
              <button type="button" onClick={onDiscard}>
                Discard
              </button>
            </div>
          </div>
        )}
        {!message.mine && !send && (
          <span className="msg-copy">
            <CopyButton text={message.text} />
          </span>
        )}
      </div>
    </li>
  );
  // end chat-cli Task 4
```

Update the component's doc comment to match: look B, every row left-aligned, and your lines plain text on a faint tint. Remove `SparkleIcon` from the imports, and remove `last` from the destructuring if it's no longer used. Keep it in the props type, since `Chat.tsx` still passes it.

- [ ] **Step 4: Add the row CSS:**

```css
/* chat-cli Task 4: look B rows (spec §3.3, mockup chat-b-hybrid.html). */
.chat .messages li.msg { display: grid; grid-template-columns: 52px 18px minmax(0, 1fr); align-items: baseline;
  align-self: stretch; max-width: none; gap: 0; margin: 2px 0; padding: 0; border: 0; border-radius: 0; }
.chat .messages li.msg.first { margin-top: 10px; }
.chat .msg-gutter { font-family: var(--mono); font-size: var(--fs-xs); color: var(--text-3); }
.chat .msg-mark { font-family: var(--mono); color: var(--text); }
.chat .messages li.mine .msg-mark { color: var(--accent); }
.chat .messages li.mine .msg-body { display: block; }
.chat .messages li.mine .msg-text { background: color-mix(in srgb, var(--text) 4%, transparent); color: var(--text-2);
  padding: 0 var(--s2); border-radius: 0; }
.chat .messages li.mine.failed .msg-mark { color: var(--danger); }
.chat .messages li.mine.failed .msg-text { border: 0; border-left: 2px solid var(--danger); background: var(--danger-surface); }
.chat .msg-text { font-size: var(--fs-chat); line-height: 1.45; }
.chat .msg-text .markdown :is(h3, h4, h5, h6) { font-size: var(--fs-chat); margin: var(--s2) 0 2px; }
.chat .msg-text .markdown :is(ul, ol) { padding-left: 18px; margin: 0 0 var(--s1); }
.chat .msg-text .markdown li + li { margin-top: 2px; }
.chat .msg-text .markdown pre { border-radius: 0; font-size: var(--fs-mono); overflow-x: auto; background: var(--surface-2); }
.chat .msg-dim { margin: 0; font-family: var(--mono); font-size: var(--fs-xs); color: var(--text-3); }
.chat .messages li.day button { font-family: var(--mono); }
@media (pointer: coarse) { .chat .msg-text { font-size: var(--fs-md); } }
@media (max-width: 1023.98px) { .chat .messages li.msg { grid-template-columns: 40px 16px minmax(0, 1fr); } }
/* end chat-cli Task 4 */
```

- [ ] **Step 5: Fix the unit tests that assert the old markup.** Only where they check `.avatar`, `.msg-meta.who` or a right-aligned mine bubble, assert the new markers instead. Example: `expect(row.querySelector(".msg-mark")?.textContent).toBe("●")`. Do not delete tests about behaviour (fold, copy, retry, time titles).

- [ ] **Step 6: Run the checks.**
  Run: `pnpm check && pnpm e2e:look`
  Expected: PASS. `themeContrast.test.ts` passes because no colour tokens changed.

- [ ] **Step 7: Commit.**

```bash
git add -A web-ui/src web-ui/e2e
git commit -m "feat(web-ui): Chat rows in look B: time gutter, markers, no avatars (chat-cli Task 4)"
```

### Task 5: Dim status lines and borderless decision rows

**Files:**
- Modify: `web-ui/src/components/NoticePill.tsx` (add `NoticeLine`)
- Modify: `web-ui/src/pages/Chat.tsx:478-485` (a notice row renders `NoticeLine`)
- Modify: `web-ui/src/styles.css` (a fenced block)
- Modify: `web-ui/e2e/look-chat.spec.ts`, step 5 of that spec (tap targets: phone only)
- Modify: `web-ui/e2e/look-chat-cli.spec.ts` (a third test)

**Interfaces:**
- Produces: `export function NoticeLine({ text, at }: { text: string; at: string })`, which renders `p.notice-line[role=note]`. `li.notice-row` stays (`look-chat.spec.ts` counts it).

- [ ] **Step 1: Add the failing Look test:**

```ts
// Ways the status lines and decisions can fail, written first:
// 10. a notice is still a pill, or not monospace;
// 11. a decision row in the thread keeps its box (border or background);
// 12. an open decision has no attention tick;
// 13. the dock loses its single framed row.
test("status lines are dim monospace; decisions are slim rows", async ({ page, request }, info) => {
  await seed<Record<string, string>>(request, "/_test/chat_cli_world");
  await page.goto("/app/chat");
  const notice = page.locator(".messages li.notice-row .notice-line", { hasText: "finished · 13m 23s" });
  await expect(notice).toBeVisible(); // 10
  await expect(page.locator(".messages .notice-pill")).toHaveCount(0);
  expect(await notice.evaluate((e) => getComputedStyle(e).fontFamily)).toMatch(/mono/i);
  const row = page.locator(".messages li.approval-item[data-waiting='true'] .action-card.compact").first();
  const s = await row.evaluate((e) => {
    const c = getComputedStyle(e);
    return { top: c.borderTopWidth, left: c.borderLeftWidth, leftColour: c.borderLeftColor, bg: c.backgroundColor };
  });
  expect(s.top).toBe("0px"); // 11
  expect(s.bg).toBe("rgba(0, 0, 0, 0)");
  expect(s.left).toBe("2px"); // 12
  expect(s.leftColour).not.toBe("rgba(0, 0, 0, 0)");
  await expect(page.getByRole("region", { name: "Needs your answer" }).locator(".compact-row")).toHaveCount(1); // 13
  await checkPage(page, "chat-cli-lines");
  await shoot(page, "cli-chat-lines", "dark", info.project.name);
});
```

- [ ] **Step 2: Run it to see it fail.**
  Run: `pnpm e2e:look -- look-chat-cli.spec.ts`
  Expected: FAIL at 10 (no `.notice-line`).

- [ ] **Step 3: Add `NoticeLine`** to `NoticePill.tsx`:

```tsx
// chat-cli Task 5: in the thread a notice is one dim line (spec §3.3).
export function NoticeLine({ text, at }: { text: string; at: string }) {
  return (
    <p className="notice-line" role="note">
      <span aria-hidden="true">ⓘ </span>
      {text}
      {" · "}
      <time dateTime={at} title={new Date(at).toLocaleString()}>
        {relativeTime(at)}
      </time>
    </p>
  );
}
// end chat-cli Task 5
```

In `Chat.tsx:482`, replace `<NoticePill text={notice.text} at={notice.at} />` with `<NoticeLine text={notice.text} at={notice.at} />`, and update the import. `NoticePill` stays exported for any other user (check with `grep -rn NoticePill src`).

- [ ] **Step 4: Add the CSS:**

```css
/* chat-cli Task 5: dim monospace status lines and slim decision rows in the
   thread (spec §3.3); the dock keeps its frame. */
.chat .messages li.notice-row,
.chat .messages li.approval-item,
.chat .messages li.working-row { justify-content: flex-start; padding-left: 70px; margin: 2px 0; }
.chat .notice-line, .chat .working-indicator, .chat .messages li.unread-divider {
  margin: 0; font-family: var(--mono); font-size: var(--fs-xs); color: var(--text-3); }
.chat .working-bubble { min-height: 0; padding: 0; border: 0; background: none; }
.chat .working-head { min-height: 24px; font-size: var(--fs-xs); }
.chat .messages .action-card.compact { border: 0; border-left: 2px solid transparent; border-radius: 0;
  background: transparent; padding: 0 0 0 var(--s2); }
.chat .messages li.approval-item[data-waiting="true"] .action-card.compact { border-left-color: var(--attention); }
.chat .messages .action-card.resolved { color: var(--text-3); font-family: var(--mono); font-size: var(--fs-xs); }
@media (pointer: fine) {
  .chat .messages .compact-action, .chat .messages .compact-toggle { min-height: 32px; }
}
@media (max-width: 1023.98px) {
  .chat .messages li.notice-row, .chat .messages li.approval-item, .chat .messages li.working-row { padding-left: 56px; }
}
/* end chat-cli Task 5 */
```

- [ ] **Step 5: Apply the 44px rule to touch only** in `look-chat.spec.ts`. The design keeps desktop controls at 32px (P2e Task 1: "44px hit areas on touch only"). Wrap check 5 as follows:

```ts
    // 5. tap targets (touch only: desktop controls are 32px, P2e Task 1 / chat-cli Task 5)
    if (who === "phone") {
      const small = await page.evaluate(() =>
        [...document.querySelectorAll(".compact-action, .compact-toggle, .dock-steps button")]
          .map((e) => e.getBoundingClientRect())
          .filter((r) => r.height < 44 || r.width < 44).length,
      );
      expect(small, "tap targets under 44px").toBe(0);
    }
```

- [ ] **Step 6: Run the checks.**
  Run: `pnpm check && pnpm e2e:look`
  Expected: PASS, and `look-chat` still finds at least 5 rows on desktop and 3 on the phone.

- [ ] **Step 7: Commit.**

```bash
git add -A web-ui/src web-ui/e2e
git commit -m "feat(web-ui): dim monospace status lines and slim decision rows (chat-cli Task 5)"
```

---

## Delivery 4: tables on the web, plain text on Telegram

### Task 6: Markdown pipe tables

**Files:**
- Modify: `web-ui/src/lib/markdown.tsx`: the `Block` union, `parse`, `blocks`, and the doc comment's "Supported" list.
- Modify: `web-ui/src/lib/markdown.test.tsx`: new failure modes 6–10 in the header, and the tests.
- Modify: `web-ui/src/styles.css` (a fenced block)
- Create: `web-ui/e2e/look-md-table.spec.ts`

**Interfaces:**
- Consumes: `--fs-mono` (Task 1); the seed `/_test/chat_cli_world` and `STATUS_REPLY` (Task 1).
- Produces: a table block renders as `div.md-table-wrap[role=group][aria-label=Table][tabindex=0]` > `table.md-table` > `thead th[scope=col]` and `tbody td`. The row rule, shared with Task 7, is:
  - A header line whose trimmed form starts and ends with `|`, followed by a delimiter line matching `/^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$/`.
  - The body is the following lines that start and end with `|`.
  - Cells split on `|` outside backticks, and outer pipes are dropped.

- [ ] **Step 1: Write the failing tests** in `markdown.test.tsx`. Add these failure modes to the header comment first:
  - 6\. a pipe inside backticks splits a cell;
  - 7\. `a | b` prose with no delimiter row becomes a table;
  - 8\. a table inside a fence is parsed;
  - 9\. HTML in a cell becomes an element;
  - 10\. a short or long row drops or invents text.

```tsx
const TABLE = [
  "**Lead**",
  "| Phase | Done | Note |",
  "|---|:---:|---|",
  "| 1 Core | ✅ 100% | `a|b` |",
  "| 2 <b>x</b> | 🔄 37% |",
  "| 3 | 1 | 2 | extra |",
  "after",
].join("\n");

test("a pipe table: header, body rows, cells through inline", () => {
  const { container } = render(<Markdown text={TABLE} />);
  const table = container.querySelector("table.md-table")!;
  expect([...table.querySelectorAll("th")].map((th) => th.textContent)).toEqual(["Phase", "Done", "Note"]);
  const rows = [...table.querySelectorAll("tbody tr")].map((tr) => [...tr.querySelectorAll("td")].map((td) => td.textContent));
  expect(rows).toEqual([
    ["1 Core", "✅ 100%", "a|b"], // 6: the code span keeps its pipe
    ["2 <b>x</b>", "🔄 37%", ""], // 9 and 10: padded, HTML as text
    ["3", "1", "2"], // 10: cut to the header's width
  ]);
  expect(table.querySelector("b")).toBeNull();
  expect(table.querySelector("td code")?.textContent).toBe("a|b");
  expect(container.querySelector(".md-table-wrap")).toHaveAttribute("tabindex", "0");
  expect(container.textContent).toContain("after");
});

test("pipes without a delimiter row, and tables inside fences, stay text", () => {
  const { container } = render(<Markdown text={"a | b | c\nnext\n\n```\n| x | y |\n|---|---|\n| 1 | 2 |\n```"} />);
  expect(container.querySelector("table")).toBeNull(); // 7, 8
  expect(container.querySelector("p")?.textContent).toContain("a | b | c");
  expect(container.querySelector("pre code")?.textContent).toContain("| 1 | 2 |");
});
```

- [ ] **Step 2: Run them to see them fail.**
  Run: `pnpm vitest run src/lib/markdown.test.tsx`
  Expected: FAIL, because `table.md-table` is null.

- [ ] **Step 3: Implement it in `markdown.tsx`.** Add to the `Block` union: `| { kind: "table"; head: string[]; rows: string[][] }`. Add the regexes and helpers after `FENCE`:

```tsx
// chat-cli Task 6: GFM pipe tables (rows start and end with "|"; a delimiter
// row under the header). Telegram's copy uses the same rule
// (switchboard/channels/plain_text.py).
const ROW = /^\s*\|.*\|\s*$/;
const DELIM = /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$/;
const tableAt = (lines: string[], i: number) => ROW.test(lines[i] ?? "") && DELIM.test(lines[i + 1] ?? "");

/** A row's cells: split on "|" outside backticks; the outer pipes go. */
function cells(line: string): string[] {
  const s = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  const out: string[] = [];
  let cur = "";
  let tick = false;
  for (const ch of s) {
    if (ch === "`") tick = !tick;
    if (ch === "|" && !tick) {
      out.push(cur.trim());
      cur = "";
    } else cur += ch;
  }
  out.push(cur.trim());
  return out;
}

const fit = (row: string[], n: number) => [...row, ...Array<string>(Math.max(0, n - row.length)).fill("")].slice(0, n);
// end chat-cli Task 6
```

In `parse`, put this right after the heading branch, before the list branch:

```tsx
    // chat-cli Task 6
    if (tableAt(lines, i)) {
      const head = cells(line);
      const rows: string[][] = [];
      i += 2;
      while (i < lines.length && ROW.test(lines[i] ?? "")) {
        rows.push(fit(cells(lines[i] ?? ""), head.length));
        i += 1;
      }
      out.push({ kind: "table", head, rows });
      continue;
    }
    // end chat-cli Task 6
```

In the paragraph loop's `break` condition (`:69`), add `|| tableAt(lines, i)`. In `blocks`:

```tsx
      case "table": // chat-cli Task 6
        return (
          <div key={n} className="md-table-wrap" role="group" aria-label="Table" tabIndex={0}>
            <table className="md-table">
              <thead>
                <tr>{b.head.map((c, k) => <th key={k} scope="col">{inline(c)}</th>)}</tr>
              </thead>
              <tbody>
                {b.rows.map((r, k) => (
                  <tr key={k}>{r.map((c, j) => <td key={j}>{inline(c)}</td>)}</tr>
                ))}
              </tbody>
            </table>
          </div>
        );
```

- [ ] **Step 4: Add the CSS:**

```css
/* chat-cli Task 6: tables in Markdown (spec §3.3): monospace, bordered,
   scrolling inside their own box. */
.md-table-wrap { max-width: 100%; overflow-x: auto; margin: var(--s1) 0 var(--s2); }
.md-table { border-collapse: collapse; font-family: var(--mono); font-size: var(--fs-mono); font-variant-numeric: tabular-nums; }
.md-table th, .md-table td { border: 1px solid color-mix(in srgb, var(--text) 18%, transparent);
  padding: 2px var(--s3); text-align: left; vertical-align: top; white-space: nowrap; }
.md-table th { color: var(--text-2); font-weight: 600; }
/* end chat-cli Task 6 */
```

- [ ] **Step 5: Write the Look spec** `web-ui/e2e/look-md-table.spec.ts`:

```ts
import { expect, test } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// chat-cli Task 6: the status reply's table. Ways it can fail, written first:
// 1. the table renders as a paragraph of pipes;
// 2. its too-wide row scrolls the page or the thread sideways on a phone;
// 3. the box that scrolls is not reachable by keyboard (axe).
needChromium();

test("a wide table scrolls inside its own box", async ({ page, request }, info) => {
  await seed<Record<string, string>>(request, "/_test/chat_cli_world");
  await page.goto("/app/chat");
  const wrap = page.locator("li.msg", { hasText: "M4 delivery" }).locator(".md-table-wrap");
  await expect(wrap.locator("th").first()).toHaveText("Phase"); // 1
  if (info.project.name === "phone") {
    expect(await wrap.evaluate((e) => e.scrollWidth > e.clientWidth), "the table scrolls").toBe(true); // 2
  }
  const over = await page.evaluate(
    () => [document.documentElement, document.querySelector(".chat-scroll")!].some((e) => e.scrollWidth > e.clientWidth),
  );
  expect(over, "page or thread scrolls sideways").toBe(false); // 2
  await checkPage(page, "md-table"); // 3
  await shoot(page, "cli-md-table", "dark", info.project.name);
});
```

- [ ] **Step 6: Run the checks.**
  Run: `pnpm check && pnpm e2e:look`
  Expected: PASS, including `src/security.test.ts`.

- [ ] **Step 7: Commit.**

```bash
git add web-ui/src/lib/markdown.tsx web-ui/src/lib/markdown.test.tsx web-ui/src/styles.css web-ui/e2e/look-md-table.spec.ts web-ui/e2e/screens/look-cli-md-table-*.png
git commit -m "feat(web-ui): Markdown pipe tables, text-only (chat-cli Task 6)"
```

### Task 7: Telegram's plain-text copy

**Files:**
- Create: `src/switchboard/channels/plain_text.py`
- Modify: `src/switchboard/channels/telegram.py:449` (`send_to_user`)
- Test: `tests/test_plain_text.py` (pure function; failure modes written first); `tests/e2e/test_chat_cli_telegram.py` plus `tests/e2e/artifacts/chat_cli_telegram.e2e.json`

**Interfaces:**
- Produces: `plain_for_telegram(text: str) -> str`. It is pure, idempotent on plain text, and never raises.

- [ ] **Step 1: Write the failure modes and tests** in `tests/test_plain_text.py`:

```python
"""chat-cli Task 7: the orchestrator's light Markdown as Telegram plain text.

Ways it can fail, written first:
1. ** stays visible, or a bold marker inside backticks is stripped;
2. a table's header or delimiter row is posted, or a row loses cells;
3. a "|" inside backticks splits a cell;
4. a table or ** inside a code fence is converted;
5. prose with pipes but no delimiter row becomes bullets;
6. __init__.py or snake_case loses its underscores;
7. plain text changes at all (it must come back identical);
8. an unclosed fence converts the rest of the message.
"""

from switchboard.channels.plain_text import plain_for_telegram


def test_bold_goes_but_code_keeps_it() -> None:  # 1
    assert plain_for_telegram("**M4 is 52% done.** See `a**b**`") == "M4 is 52% done. See `a**b**`"


def test_table_becomes_one_bullet_per_row() -> None:  # 2, 3
    text = "\n".join((
        "**Phases**",
        "| Phase | Done | Note |",
        "|---|:---:|---|",
        "| 1 Core | ✅ 100% | `a|b` |",
        "| 3 **Dash** | 🔄 37% | ~11h |",
        "after",
    ))
    assert plain_for_telegram(text) == "\n".join((
        "Phases",
        "• 1 Core — ✅ 100% · `a|b`",
        "• 3 Dash — 🔄 37% · ~11h",
        "after",
    ))


def test_fences_are_left_alone() -> None:  # 4, 8
    fenced = "```\n| x | y |\n|---|---|\n**k**\n```\n**done**"
    assert plain_for_telegram(fenced) == "```\n| x | y |\n|---|---|\n**k**\n```\ndone"
    unclosed = "```\n**k**\n| x | y |\n|---|---|"
    assert plain_for_telegram(unclosed) == unclosed


def test_prose_pipes_and_underscores_stay() -> None:  # 5, 6
    text = "a | b | c\nedit __init__.py and snake_case_name; __really__ yes"
    assert plain_for_telegram(text) == "a | b | c\nedit __init__.py and snake_case_name; really yes"


def test_plain_text_is_unchanged() -> None:  # 7
    text = "Started.\n- one\n- two\n\n<b>x</b> stays"
    assert plain_for_telegram(text) == text
    assert plain_for_telegram("x\r\ny") == "x\ny"


def test_headings_lose_their_hashes() -> None:
    assert plain_for_telegram("### Next\nbody") == "Next\nbody"
```

- [ ] **Step 2: Run them to see them fail.**
  Run: `cd switchboard && uv run pytest -q tests/test_plain_text.py`
  Expected: FAIL with `ModuleNotFoundError: switchboard.channels.plain_text`.

- [ ] **Step 3: Create `src/switchboard/channels/plain_text.py`:**

```python
"""chat-cli Task 7: the orchestrator's light Markdown as plain text for
Telegram, which gets no parse_mode (spec §3.6). The stored message keeps the
Markdown (the dashboard renders it); only the posted copy is converted.
Pure: no I/O, never raises. The table rule is the dashboard's
(web-ui/src/lib/markdown.tsx): rows start and end with "|", and a delimiter
row sits under the header."""

import re

_FENCE = re.compile(r"^\s*(```|~~~)")
_ROW = re.compile(r"^\s*\|.*\|\s*$")
_DELIM = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
_HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$")
_STARS = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
# underscores only at word edges: __init__.py and snake_case stay
_UNDERS = re.compile(r"(?<![\w])__(?=\S)(.+?)(?<=\S)__(?![\w])")
_CODE = re.compile(r"`[^`]*`")


def _unbold(text: str) -> str:
    """Bold markers go, except inside code spans."""
    out: list[str] = []
    last = 0
    for m in _CODE.finditer(text):
        out.append(_UNDERS.sub(r"\1", _STARS.sub(r"\1", text[last : m.start()])))
        out.append(m.group(0))
        last = m.end()
    out.append(_UNDERS.sub(r"\1", _STARS.sub(r"\1", text[last:])))
    return "".join(out)


def _cells(line: str) -> list[str]:
    """Split on "|" outside backticks; the outer pipes go."""
    s = line.strip()
    s = s[1:] if s.startswith("|") else s
    s = s[:-1] if s.endswith("|") else s
    cells: list[str] = []
    cur: list[str] = []
    tick = False
    for ch in s:
        if ch == "`":
            tick = not tick
        if ch == "|" and not tick:
            cells.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    cells.append("".join(cur).strip())
    return cells


def _bullet(cells: list[str]) -> str:
    first, *rest = [_unbold(c) for c in cells]
    rest = [c for c in rest if c]
    return f"• {first} — {' · '.join(rest)}" if rest else f"• {first}"


def plain_for_telegram(text: str) -> str:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    fence: str | None = None
    i = 0
    while i < len(lines):
        line = lines[i]
        if fence is not None:
            out.append(line)
            if line.strip().startswith(fence):
                fence = None
            i += 1
            continue
        if m := _FENCE.match(line):
            fence = m.group(1)
            out.append(line)
            i += 1
            continue
        if _ROW.match(line) and i + 1 < len(lines) and _DELIM.match(lines[i + 1]):
            i += 2  # the header and the delimiter row are not posted
            while i < len(lines) and _ROW.match(lines[i]):
                out.append(_bullet(_cells(lines[i])))
                i += 1
            continue
        if h := _HEADING.match(line):
            out.append(_unbold(h.group(1)))
        else:
            out.append(_unbold(line))
        i += 1
    return "\n".join(out)
```

- [ ] **Step 4: Run the tests.**
  Run: `uv run pytest -q tests/test_plain_text.py`
  Expected: PASS.

- [ ] **Step 5: Wire it in at `channels/telegram.py:449`.** Add `from switchboard.channels.plain_text import plain_for_telegram` to the imports, fenced. Then:

```python
        # chat-cli Task 7: Telegram gets plain text; the record keeps the
        # Markdown (the dashboard renders it). Notices are Core's own text.
        body = text if kind == "notice" else plain_for_telegram(text)
        self.post(truncate(body, f"{self.base_url}/"), item=item, message_id=mid)
        # end chat-cli Task 7
```

- [ ] **Step 6: Write the E2E test** `tests/e2e/test_chat_cli_telegram.py`:

```python
"""chat-cli Task 7: a status reply through the real TelegramChannel.

Ways it can fail, written first:
1. the stored message loses its Markdown (the dashboard would show bullets);
2. the posted copy keeps "|---|" or "**";
3. a long converted reply passes Telegram's limit or loses the link;
4. a notice is converted.
"""

from pathlib import Path
from typing import Any

from switchboard.channels.render import utf16_len
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.p2_harness import P2World

REPLY = "\n".join((
    "**M4 is about 52% done, ~17h left (typical).**",
    "",
    "| Run | Stage | Elapsed | Left |",
    "|---|---|---|---|",
    "| Live build desktop | 3/5 check | 18m | ~10m |",
    "| Export for phone | queued | — | no estimate yet |",
    "",
    "Notes on the estimate:",
    "- median of the last 30 days' steps",
))


def test_status_reply_is_markdown_on_the_web_and_plain_on_telegram(tmp_path: Path, monkeypatch: Any) -> None:
    w = P2World(tmp_path, monkeypatch, orchestrator=False)
    w.start()
    try:
        tg = w.app.state.telegram
        w.call(tg.send_to_user, REPLY, wake="user_message")
        w.call(tg.send_to_user, "**Claude login** expired", kind="notice")
        w.call(tg.send_to_user, REPLY + "\n" + "| x | y | z | w |\n" * 400, wake="user_message")
        w.call(tg.flush)
        stored = [m.text for m in w.call(w.core.recent_messages)]
        posted = [m["text"] for m in w.telegram.sent]
        assert REPLY in stored  # 1
        assert "|---|" not in posted[0] and "**" not in posted[0]  # 2
        assert posted[1] == "**Claude login** expired"  # 4
        assert utf16_len(posted[2]) <= 3500 and posted[2].endswith("/")  # 3
        w.record("reply", stored=REPLY, posted=posted[0])
        w.record("notice", posted=posted[1])
        w.record("long", units=utf16_len(posted[2]), tail=posted[2][-40:])
        write_world_artifact(w, "chat_cli_telegram", "p2")
    finally:
        w.stop()
```

Check against `test_attention_telegram.py:43-46` and its use of `w.call(w.app.state.telegram.flush)`. If `P2World` needs Telegram turned on explicitly, construct it the way that test does, and keep the assertions. If `recent_messages` returns newest first, keep the `in` check as written.

- [ ] **Step 7: Run it and write the artifact.**
  Run: `SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest -q tests/e2e/test_chat_cli_telegram.py && uv run pytest -q tests/e2e/test_chat_cli_telegram.py tests/test_telegram_channel.py && uv run ruff check .`
  Expected: PASS. Open the artifact and confirm the bullets read cleanly: `• Live build desktop — 3/5 check · 18m · ~10m`.

- [ ] **Step 8: Commit.**

```bash
git add src/switchboard/channels/plain_text.py src/switchboard/channels/telegram.py tests/test_plain_text.py tests/e2e/test_chat_cli_telegram.py tests/e2e/artifacts/chat_cli_telegram.e2e.json
git commit -m "feat(switchboard): Telegram gets a plain-text copy of Markdown replies (chat-cli Task 7)"
```

---

## Delivery 5: timing in the snapshot, typical ETA, prompt rules

### Task 8: Snapshot timing and typical step times

**Files:**
- Create: `src/switchboard/workflow/stages.py`, moving `STAGES` and `_STAGE_OF_STEP` out of `web/task_stage.py:32-41`.
- Modify: `src/switchboard/web/task_stage.py:32-41`, which now imports them from `workflow/stages.py`.
- Create: `src/switchboard/core/timing.py`
- Modify: `src/switchboard/core/snapshot.py`, in the runs entries (`:148-162`) and `_deliveries` (`:328-362`).
- Test: `tests/e2e/test_snapshot_timing.py`, plus `tests/e2e/artifacts/snapshot_timing.e2e.json`

**Interfaces:**
- Produces:
  - `workflow.stages`: `STAGES: tuple[str, ...]`, `STAGE_OF_STEP: dict[str, str]`, `TIMED_KINDS: tuple[str, ...] = ("plan", "build", "freeze", "validate", "review", "publish")`. This is recipe order (`workflow/engine.py:225-237`) without `plan_gate`.
  - `core.timing`:
    - `minutes_since(stamp: str | None, now: datetime) -> int | None`
    - `typical_minutes(core: Core, now: datetime) -> dict[str, int | None]`
    - `left_typical(kind: str | None, step_min: int | None, typical: dict[str, int | None]) -> int | None`
  - Snapshot keys:
    - `runs[].elapsed_min`, `runs[].idle_min`
    - `deliveries[].stage`, `deliveries[].stage_n`, `deliveries[].stage_total`, `deliveries[].elapsed_min`, `deliveries[].stage_elapsed_min`, `deliveries[].left_typical_min`
    - top-level `typical`

- [ ] **Step 1: Write the E2E test** `tests/e2e/test_snapshot_timing.py`:

```python
"""chat-cli Task 8: the status snapshot's timing (spec §3.6).

Ways it can fail, written first:
1. typical is given from fewer than 5 finished steps;
2. a step older than 30 days, or one that failed, counts;
3. elapsed goes negative when a stamp is in the future (clock skew);
4. a missing or malformed started_at crashes the snapshot;
5. the plan gate (waiting on the operator) gets a time left;
6. a stack review is counted as a delivery.
"""

from datetime import timedelta
from pathlib import Path
from typing import Any

from switchboard.core.snapshot import status_snapshot
from switchboard.core.store import iso
from tests.e2e.m2b_deliveries import _Rows
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.p2_harness import P2World


def _finished(w: P2World, rows: _Rows, wf: str, kind: str, minutes: int, days_ago: int = 1, state: str = "succeeded") -> None:
    sid = rows.step(wf, kind, state)
    end = w.clock() - timedelta(days=days_ago)
    w.core.conn.execute(
        "UPDATE workflow_steps SET started_at = ?, finished_at = ? WHERE id = ?",
        (iso(end - timedelta(minutes=minutes)), iso(end), sid),
    )


def test_snapshot_timing(tmp_path: Path, monkeypatch: Any) -> None:
    w = P2World(tmp_path, monkeypatch, orchestrator=False)
    w.start()
    try:
        def seed() -> None:
            core = w.core
            # history: build 4 times (no typical yet), review 5 times; one old and one failed
            hist_task = core.create_task("history", "app", workflow="deliver").id
            hist = _Rows(core, "hist")
            wf = hist.workflow(hist_task, "done", cycles=0)
            for m in (30, 40, 50, 60):
                _finished(w, hist, wf, "build", m)
            for m in (8, 9, 10, 11, 12):
                _finished(w, hist, wf, "review", m)
            _finished(w, hist, wf, "review", 999, days_ago=40)  # 2
            _finished(w, hist, wf, "review", 999, state="failed")  # 2
            # live: one delivery in review for 4 minutes, one at its plan gate,
            # one whose open step has a malformed started_at
            for key, kind, started in (
                ("rev", "review", iso(w.clock() - timedelta(minutes=4))),
                ("gate", "plan_gate", iso(w.clock() - timedelta(minutes=30))),
                ("bad", "build", "not-a-date"),
            ):
                task = core.create_task(f"live {key}", "app", workflow="deliver").id
                rows = _Rows(core, key)
                live = rows.workflow(task, "active", cycles=0)
                sid = rows.step(live, kind, "running")
                core.conn.execute("UPDATE workflow_steps SET started_at = ? WHERE id = ?", (started, sid))
            # a run whose last activity is in the future (skew)
            core.conn.execute(
                "INSERT INTO runs (id, task_id, runtime, role, account, status, last_activity_at, created_at)"
                " VALUES ('r_skew', ?, 'claude', 'builder', 'fake', 'running', ?, ?)",
                (hist_task, iso(w.clock() + timedelta(minutes=5)), iso(w.clock() - timedelta(minutes=12))),
            )

        w.call(seed)
        snap = w.call(status_snapshot, w.core)
        assert snap["typical"]["build"] is None  # 1
        assert snap["typical"]["review"] == 10  # 2: the old and the failed one are out
        by_title = {d["title"]: d for d in snap["deliveries"]}
        rev = by_title["live rev"]
        assert (rev["stage"], rev["stage_n"], rev["stage_total"]) == ("review", 4, 5)
        assert rev["stage_elapsed_min"] == 4
        assert rev["left_typical_min"] is None  # publish has no typical yet
        assert by_title["live gate"]["left_typical_min"] is None  # 5
        assert by_title["live bad"]["stage_elapsed_min"] is None  # 4
        skew = next(r for r in snap["runs"] if r["run_id"] == "r_skew")
        assert skew["idle_min"] == 0 and skew["elapsed_min"] == 12  # 3
        w.record("typical", typical=snap["typical"])
        w.record("deliveries", rows=sorted(
            ([d["title"], d["stage"], d["stage_n"], d["stage_elapsed_min"], d["left_typical_min"]] for d in snap["deliveries"]),
            key=lambda r: r[0],
        ))
        w.record("run", elapsed=skew["elapsed_min"], idle=skew["idle_min"])
        write_world_artifact(w, "snapshot_timing", "p2")
    finally:
        w.stop()
```

`P2World` may already contain deliveries from its own setup, so the test reads only its own titles. Check that `_Rows.workflow`'s raw `INSERT` fits this world's schema; if a column differs, use the world's own helper. For failure mode 6, if the world has a stack review, also assert its title is absent from `deliveries`. Otherwise mode 6 stays covered by the existing `wf.kind == "deliver"` filter (`snapshot.py:337`) and `tests/test_stack_snapshot.py`.

- [ ] **Step 2: Run it to see it fail.**
  Run: `uv run pytest -q tests/e2e/test_snapshot_timing.py`
  Expected: FAIL with `KeyError: 'typical'`.

- [ ] **Step 3: Create `workflow/stages.py`, and import from it in `task_stage.py`:**

```python
"""chat-cli Task 8: a delivery's five stages and the order of its timed steps,
shared by the task page (web/task_stage.py) and the status snapshot."""

STAGES = ("plan", "build", "check", "review", "pr")
STAGE_OF_STEP = {
    "plan": "plan",
    "plan_gate": "plan",
    "build": "build",
    "freeze": "build",
    "validate": "check",
    "review": "review",
    "publish": "pr",
}
# The steps that do work, in recipe order (workflow/engine.py RECIPE). The plan
# gate waits on the operator, so it has no typical time.
TIMED_KINDS = ("plan", "build", "freeze", "validate", "review", "publish")
```

In `web/task_stage.py`, replace the two definitions with `from switchboard.workflow.stages import STAGE_OF_STEP as _STAGE_OF_STEP, STAGES  # chat-cli Task 8`.

- [ ] **Step 4: Create `core/timing.py`:**

```python
"""chat-cli Task 8: elapsed minutes and typical step times for the status
snapshot (spec §3.6). Whole minutes, never negative; a missing or malformed
stamp is None, never an error."""

from datetime import datetime, timedelta
from statistics import median

from switchboard.core.service import Core

WINDOW = timedelta(days=30)
MIN_SAMPLES = 5


def _at(stamp: str | None) -> datetime | None:
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp)
    except ValueError:
        return None


def minutes_since(stamp: str | None, now: datetime) -> int | None:
    then = _at(stamp)
    if then is None:
        return None
    return max(0, int((now - then).total_seconds() // 60))


def typical_minutes(core: Core, now: datetime) -> dict[str, int | None]:
    """Median minutes per timed step kind over succeeded steps that finished
    in the last 30 days; None below MIN_SAMPLES."""
    from switchboard.workflow.stages import TIMED_KINDS

    marks = ",".join("?" * len(TIMED_KINDS))
    rows = core.conn.execute(
        "SELECT kind, started_at, finished_at FROM workflow_steps"
        f" WHERE kind IN ({marks}) AND state = 'succeeded'"
        " AND started_at IS NOT NULL AND finished_at IS NOT NULL",
        TIMED_KINDS,
    ).fetchall()
    samples: dict[str, list[float]] = {k: [] for k in TIMED_KINDS}
    for row in rows:
        start, end = _at(row["started_at"]), _at(row["finished_at"])
        if start is None or end is None or end < now - WINDOW or end < start:
            continue
        samples[row["kind"]].append((end - start).total_seconds() / 60)
    return {
        k: max(1, round(median(v))) if len(v) >= MIN_SAMPLES else None
        for k, v in samples.items()
    }


def left_typical(
    kind: str | None, step_min: int | None, typical: dict[str, int | None]
) -> int | None:
    """Minutes left: the open step's typical less its elapsed (at least 1),
    plus the typical of every timed step after it. None at the plan gate,
    with no open step, or when any needed typical is None."""
    from switchboard.workflow.stages import TIMED_KINDS

    if kind not in TIMED_KINDS:
        return None
    needed = [typical.get(k) for k in TIMED_KINDS[TIMED_KINDS.index(kind) :]]
    if any(n is None for n in needed):
        return None
    first, *rest = (int(n) for n in needed if n is not None)
    return max(1, first - (step_min or 0)) + sum(rest)
```

The 30-day filter runs in Python on parsed datetimes, not as a string comparison in SQL, so stamps with different offsets still compare correctly.

- [ ] **Step 5: Extend the snapshot** (`core/snapshot.py`). In `status_snapshot`, take `now = core.clock()` once and add these to each run dict:

```python
                # chat-cli Task 8
                "elapsed_min": minutes_since(r.created_at, now),
                "idle_min": minutes_since(r.last_activity_at, now),
                # end chat-cli Task 8
```

In `_deliveries`, compute `typical` once and extend each row:

```python
    # chat-cli Task 8
    from switchboard.workflow.stages import STAGE_OF_STEP, STAGES

    now = core.clock()
    typical = typical_minutes(core, now)
    # end chat-cli Task 8
    ...
        stage = STAGE_OF_STEP.get(step.kind) if step else None  # chat-cli Task 8
        step_min = minutes_since(step.started_at, now) if step else None
        rows.append(
            {
                ...  # the existing keys, unchanged
                # chat-cli Task 8
                "stage": stage,
                "stage_n": STAGES.index(stage) + 1 if stage else None,
                "stage_total": len(STAGES),
                "elapsed_min": minutes_since(wf.created_at, now),
                "stage_elapsed_min": step_min,
                "left_typical_min": left_typical(step.kind if step else None, step_min, typical),
                # end chat-cli Task 8
            }
        )
```

Add `"typical": typical,  # chat-cli Task 8` to `_deliveries`' returned dict, and import `left_typical`, `minutes_since` and `typical_minutes` from `switchboard.core.timing` at the top. `Step` and `Workflow` are dataclasses built from `SELECT *` (`records.py:66`, `:360-367`); confirm they expose `started_at` and `created_at`. If one doesn't, read the column with a one-row `SELECT` in `_deliveries` instead of changing the dataclass.

- [ ] **Step 6: Run the checks and write the artifact.**
  Run: `SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest -q tests/e2e/test_snapshot_timing.py && uv run pytest -q && uv run ruff check .`
  Expected: PASS.
  - If a committed artifact that embeds the snapshot changes (`git status tests/e2e/artifacts`), read the diff. Only the new keys may differ, with clock-driven values; then rerun that test with `SWITCHBOARD_UPDATE_ARTIFACTS=1` and commit it.
  - Check `snapshot.format_status` (Telegram `/status`) output is unchanged: `tests/e2e/test_p2_final.py`.

- [ ] **Step 7: Commit.**

```bash
git add src/switchboard/workflow/stages.py src/switchboard/web/task_stage.py src/switchboard/core/timing.py src/switchboard/core/snapshot.py tests/e2e/test_snapshot_timing.py tests/e2e/artifacts/
git commit -m "feat(switchboard): snapshot timing and typical step times for ETA answers (chat-cli Task 8)"
```

### Task 9: The orchestrator's format rule

**Files:**
- Modify: `src/switchboard/orchestrator/prompt.py:48-51` (the first rule) and add `FORMAT_RULE`.
- Modify: `tests/test_claude_brain.py:298` (the needle) plus one new test.

**Interfaces:**
- Consumes: the snapshot keys from Task 8; table rendering on both channels (Tasks 6 and 7, merged first).
- Produces: `FORMAT_RULE: str`, formatted into `_PROMPT` as `{format_rule}`, next to `{tldr_rule}`.

- [ ] **Step 1: Write the failing test** in `tests/test_claude_brain.py`, next to the TL;DR test (`:593`):

```python
def test_format_rule_allows_light_markdown_and_grounds_etas(tmp_path) -> None:
    from switchboard.orchestrator.prompt import FORMAT_RULE, system_prompt

    text = system_prompt([RepoConfig(alias="app", path=tmp_path / "repo")])
    assert text.count(" ".join(FORMAT_RULE.split())) == 1
    for needle in ("light Markdown", "at most 5 columns and 10 rows", "No # headings", "left_typical_min",
                   "(typical)", "no estimate yet", "Never invent a time"):
        assert needle in FORMAT_RULE, needle
    assert "no tables" not in text.lower()
```

In `test_system_prompt_is_stable_and_states_the_rules` (`:298`), replace the needle `"No Markdown".lower()` with `"light Markdown".lower()`.

- [ ] **Step 2: Run them to see them fail.**
  Run: `uv run pytest -q tests/test_claude_brain.py`
  Expected: FAIL with `ImportError: cannot import name 'FORMAT_RULE'`.

- [ ] **Step 3: Change the prompt.** In `_PROMPT`, replace lines 48-51 (from "- The user sees only what you send with reply_to_user. Keep it short: …" through "(`remote_plugin`, `config.toml`).") with:

```text
- {format_rule}
```

Then add, after `TLDR_RULE`:

```python
# chat-cli Task 9 (spec §3.6): light Markdown both channels render (the
# dashboard as Markdown, Telegram as plain text), and status answers in one
# shape with times taken only from the status snapshot.
FORMAT_RULE = (
    "The user sees only what you send with reply_to_user. Keep it short. You may "
    "use light Markdown: a bold lead sentence, bold section labels on their own "
    "line, - lists, backticks for config keys, file names, commands and "
    "identifiers (`remote_plugin`, `config.toml`), and tables of at most 5 "
    "columns and 10 rows. No # headings, no HTML, no images. When the user asks "
    "about progress, status or an ETA, answer as: one bold line (overall state and "
    "time left), then a table with one row per run or delivery (name, stage as "
    "stage_n/stage_total, elapsed, left), then optionally \"Notes on the "
    "estimate:\" as a short list. Take times only from the status snapshot: "
    "elapsed_min, stage_elapsed_min, and left_typical_min written as \"~N min "
    "(typical)\"; when left_typical_min is null write \"no estimate yet\". Never "
    "invent a time."
)
# end chat-cli Task 9
```

In `system_prompt` (`:173`), pass `format_rule=FORMAT_RULE` to `_PROMPT.format(...)`, next to `tldr_rule=TLDR_RULE`. If `question_system_prompt` reuses the reply rule, check whether it contains the old sentence (`grep -n "no tables" src/switchboard/orchestrator/prompt.py`). If it does, use `FORMAT_RULE` there too.

- [ ] **Step 4: Run the checks.**
  Run: `uv run pytest -q tests/test_claude_brain.py tests/test_prompting.py && uv run pytest -q && uv run ruff check .`
  Expected: PASS.

- [ ] **Step 5: Eval delta.** If `switchboard/evals/set.yaml` exists and its `gate_paths` cover `orchestrator/prompt.py`, run the eval set. Then put the `switchboard eval cite RUN` output in the PR description as an **Eval delta** block (AGENTS.md review checklist). The file was absent at `2f8dc54`.

- [ ] **Step 6: Commit.**

```bash
git add src/switchboard/orchestrator/prompt.py tests/test_claude_brain.py
git commit -m "feat(switchboard): light Markdown and grounded ETA answers in the orchestrator prompt (chat-cli Task 9)"
```

---

## Plan self-review (done while writing)

- **Spec coverage:**
  - §3.1 → Task 1.
  - §3.2 → Task 3.
  - §3.3 → Tasks 4, 5 and 6.
  - §3.4 → Tasks 2 and 3.
  - §3.5 → Tasks 3 to 5 (phone branches, the `wide-only` footer, the 40px gutter, 16px text on coarse pointers).
  - §3.6 → Tasks 6, 7, 8 and 9.
  - The Inbox width → Task 1.
  - The `c` hotkey in the keyboard map → Task 3, through `useHotkeys(..., CREW_KEYS)`, which registers its label.
- **Deliberate deviations from §3.3:**
  - The working indicator keeps its existing labels ("Working… n steps", "Worked for Ns") and is restyled as a dim monospace line. It does not get a new "✻" text, which avoids churn in `WorkingIndicator.test.tsx`.
  - "via Telegram" sits on its own dim line under the group's first row, not after the turn's "Worked for" line.
- **Types:** `crewCounts`, `CrewList({onPicked})`, `CrewDrawer({open,onOpenChange})`, `ChatFooter({off,waiting,lastReplyAt,onNeedYou,onCrew})`, `Chat({searching,onSearching,onCrew})`, `plain_for_telegram(str) -> str`, `minutes_since`, `typical_minutes` and `left_typical` are used with the same names and signatures everywhere.
- **Review Focus coverage:**
  1. Pipes that aren't cells: Task 6 Step 1 and Task 7 Step 1.
  2. A wide table on a phone: Task 6 Step 5.
  3. `c` while typing: Task 3 Steps 1 and 9.
  4. Clock skew and missing stamps: Task 8 Step 1.
  5. A long reply over Telegram's limit: Task 7 Step 6.
