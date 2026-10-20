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
    - `● N working · ◐ N need you · ○ N queued`, from `useCrew`.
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

**Telegram** (`channels/render.py`, a new pure `plain_for_telegram(text) -> str`, called only at `telegram.py:449` before `truncate`):
- `**x**` / `__x__` become `x`, and a bold label line stays as its own line.
- A pipe table becomes one line per body row, `• <cell1> — <cell2> · <cell3> · …`. The header and delimiter rows are dropped.
- `#` headings lose their hashes. Lists, backticks and emoji stay. Text inside code fences is left as it is.
- The stored message keeps the original Markdown, so the web renders it in full. Notices are untouched.

## 4. Phased deliveries

Each item is one delivery. 1–4 can run in parallel; 5 needs 4 merged, because the prompt must not ask for tables before both channels render them.

| # | Delivery | Main files | Depends on |
|---|---|---|---|
| 1 | **Full-width shell and fluid pages** (§3.1) | `styles.css` (`main`, `.home-page`, `.tasks-page`, `.task-page`, `.issues-page`, `.run`, `.inbox-page`, tokens fence: drop `--page-max`, add `--measure`), page-level prose classes | — |
| 2 | **Chat layout, footer and Crew drawer** (§3.2, §3.4, §3.5) | `pages/ChatPage.tsx`, `pages/Chat.tsx` (head, pill, bottom stack), new `components/chat/ChatFooter.tsx`, new `components/CrewDrawer.tsx`, `components/CrewRow.tsx` (keep `useCrew` and its helpers, drop panel and row), `chat/Composer.tsx` (prompt styling), `lib/hotkeys` map (`c`), `styles.css` (new fenced block; remove `.chat-page` grid, `.crew-panel`, `.crew-row`, the `calc()` heights, the 780px caps) | 1 for the `main` cap (or it fences its own Chat override) |
| 3 | **Look-B rows and borderless decisions** (§3.3) | `chat/MessageRow.tsx` (gutter, marker, no avatar), `WorkingIndicator.tsx` and `NoticePill.tsx` (dim-line variants for chat), compact variants in `ApprovalCard.tsx`, `QuestionCard.tsx`, `DecisionCard.tsx`, `TaskDraftCard.tsx` (styling only), `styles.css` (one fenced block; `--fs-chat` token), `tokens.test.ts` (`FONT_OK`) | 2 (same files: `Chat.tsx`, `styles.css`) |
| 4 | **Markdown tables and Telegram plain text** (§3.6, web plus channel) | `lib/markdown.tsx` and its test, `channels/render.py` (`plain_for_telegram`), `channels/telegram.py:449` | — |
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
