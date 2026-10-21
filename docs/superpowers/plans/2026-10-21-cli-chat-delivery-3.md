# Plan: CLI-style Chat, delivery 3: look-B message rows, dim status lines, borderless decisions

Status: approved by the operator (2026-10-21). Design: [CLI-style full-width dashboard](../specs/2026-10-20-cli-style-full-width-dashboard-design-chat-every-page.md). Five-delivery plan: [2026-10-20-switchboard-cli-style-chat.md](2026-10-20-switchboard-cli-style-chat.md) ("Delivery 3", Tasks 4 and 5). Delivery 1: [2026-10-20-cli-chat-delivery-1.md](2026-10-20-cli-chat-delivery-1.md). Delivery 2: [2026-10-20-cli-chat-delivery-2.md](2026-10-20-cli-chat-delivery-2.md).

**As built (notes added with the code):**
- **The notice's direction.** The seed records the notice as `orch_to_user` with `kind="notice"`, the way `app.py`'s `send_notice` records one without Telegram. `plan_ready`'s `core_to_user` never reaches the thread, because `/api/conversation` returns only `user_to_orch` and `orch_to_user`.
- **The time gutter is 64px on a desktop, not 52px.** An en-US time ("10:31 PM") at `--fs-xs` mono is about 58px wide, so in 52px it ran into the marker. Under 1024px the gutter stays 40px, and "PM" wraps under the time; a 24-hour time fits on one line. The rows Look test checks that the time stays clear of the marker (failure mode 13).
- **`NoticePill` is gone.** Chat was its only user. `NoticeLine` lives in the same file (`components/NoticePill.tsx`), its tests replaced the pill's, and the `.notice-pill*` CSS went with it. The multi-line rule is now `.chat .notice-line.multiline .notice-text { white-space: pre-wrap; }`.
- **`SparkleIcon` is gone** from `icons.tsx`: the avatar was its only user.
- **The `❯` prompt is top-aligned, not centred.** It uses `align-self: flex-start` with the textarea's 10px block padding and line height, so it stays on the first line when the text wraps; with `center` it would drift to the middle of a multi-line message.
- **The decision-row rule covers every card in the thread** (`.chat .messages li.approval-item .action-card`), not only `.compact` ones, because the Look test checks every card there. The attention tick is on open compact rows only.
- **A card notice (`li.approval-item.notice`)** keeps the body-column indent: only its block and right padding go to 0.
- **Unit tests made independent of the time of day.** `ChatUi.test.tsx`'s group test and the new `ChatCli.test.tsx` fold test use minutes-ago times. Times an hour old fall into yesterday's collapsed day just after midnight.
- **Other test updates:**
  - `ChatApprovals.test.tsx`'s order test now allows the time and the marker at the start of a row's text.
  - `ChatPolish.test.tsx` checks the gutter time and the `●` marker instead of the "Orchestrator" name row.
- **The copy button** stays at the row's right end. At 2560px it sits far from a short reply, as the plan expected.

**Summary (phone):**
1. Chat rows read like a CLI: a monospace time gutter, `›` (yours) / `●` (orchestrator) on a group's first row, no avatars or name labels, all left-aligned, prose within the 120ch measure, "via Telegram" as a dim line.
2. Notices become one dim monospace line. Decision rows in the thread lose their box and keep a 2px attention tick while open. The dock keeps its frame.
3. The prompt gains a `❯` marker (the operator approved this on 2026-10-21). Everything is tested first in `look-cli-chat.spec.ts` on a small seed added to `/_test/cli_chat_world`.

Sources:
- Spec: `docs/superpowers/specs/2026-10-20-cli-style-full-width-dashboard-design-chat-every-page.md`, §3.3 and §3.5.
- Master plan: `docs/superpowers/plans/2026-10-20-switchboard-cli-style-chat.md`, "Delivery 3", Tasks 4 and 5.
- What delivery 2 actually shipped: `docs/superpowers/plans/2026-10-20-cli-chat-delivery-2.md`.

The master plan's code blocks are the starting point. Where this file deviates from them, this file wins.

Mockup: `.switchboard/mockups/d3-rows-and-prompt.html` (the thread, and prompt option A, which was chosen).

All paths are relative to `switchboard/` unless they start with `docs/`.

---

## 0. Ground rules

- **Fences.** Use `CLI Chat Task <n>`, not the master plan's `chat-cli Task <n>`:
  - `// CLI Chat Task 4` … `// end CLI Chat Task 4` (TS), `/* CLI Chat Task 4 */` (CSS) and `# CLI Chat Task 4` (Python) for the rows and their seed.
  - `CLI Chat Task 5` for the notice lines, the decision rows and the `❯` prompt marker.
- **Seed.** Every Look test seeds `POST /_test/cli_chat_world` (never `/_test/chat_cli_world`).
  - The world has no Telegram message, no two orchestrator replies in a row and no notice. Task 4 therefore adds a small seed, `seed_cli_rows`.
  - The *existing* route calls it, right after `seed_cli_chat`, inside the same `if not cli_ids:`, and stores its ids under `cli_ids["rows"]`.
  - So the route stays the only one. A second call still returns the same object, and delivery 1's `again == world` check holds.
  - Do **not** change `CLI_TURNS` or `seed_cli_chat`: `test_look_cli_chat.py` pins that the CLI turns come last.
- **Look spec file.** Add the new tests to `web-ui/e2e/look-cli-chat.spec.ts` as the 4th and 5th `test(...)`.
  - Do **not** create `look-chat-cli.spec.ts`. It would sort before `look-chat.spec.ts`, which must read the thread before the CLI world exists.
- **Tokens.** Use the shipped tokens:
  - `--fs-chat` (15px; it already becomes `--fs-md` on `pointer: coarse` inside the token fence), `--fs-mono`, `--measure`, `--gutter`, `--glyph-col` (2ch), `--line-gap` (4px) and `--turn-gap` (12px).
  - The operator settled 4px/12px/2ch over the spec's 2px/10px/18px (delivery 1 note at the top of the master plan).
  - Add no new token to the token fence. The `ALLOWED` list in `tokens.test.ts` stays empty.
- **Out of scope:**
  - Markdown tables and Telegram plain text (delivery 4).
  - ETA, snapshot timing and prompt rules (delivery 5).
  - The spec's "Worked for 21s · …" finished-turn line, `✓ Allowed …` resolved-line text, `── 3 new ──` text and the inline failed-send line. This delivery only restyles those as the master plan's Task 5 does (dim monospace). No new copy.
  - No Python source change (only the test seed), no API, no migration.
- **Tests first** (AGENTS.md): each task writes its failing Look test (with the failure modes listed at the top) and its unit tests before the code.

---

## 1. What changes and why

| Area | Today | After | Why |
|---|---|---|---|
| Your line | Mint bubble on the right (`align-self: flex-end`, 85% / `min(70%, 42rem)`), time under the group's last bubble | Left-aligned grid row `[time 52px][› 2ch][body]`. `›` in `--accent`. Body plain text (`pre-wrap`) in `--text-2` on a faint full-row tint (`color-mix(in srgb, var(--text) 4%, transparent)`). Time on the group's **first** row | Spec §3.3 look B |
| Orchestrator line | Sparkle avatar, "Orchestrator" label and inline time on the first row | Same grid. `●` in `--text`. Markdown body. No avatar, no visible name | Spec §3.3 |
| Grouped rows | Label/avatar dropped | Gutter and marker empty. The sr-only "You: " / "Orchestrator: " prefix is on **every** row | Spec §3.3 |
| Rhythm | 3px / 6px ad hoc | `--line-gap` between grouped rows, `--turn-gap` above a group's first row | Operator-settled tokens |
| Type | Body `--fs-md` | `.msg-text` at `--fs-chat` (15px desktop, 16px coarse via the token). Gutter, marker, day rule and dim lines in `--mono` | Spec §3.3, §3.5 |
| Telegram | " · via Telegram" inline in the label or after the time | `p.msg-dim` "via Telegram" (mono, `--fs-xs`, `--text-3`) on the first row of a Telegram group | Brief |
| Phones | Same bubbles | Gutter 40px, the rest the same. Prose 16px | Spec §3.5 |
| Notices | Centred `NoticePill` | `NoticeLine`: `p.notice-line[role=note]` "ⓘ text · 2m ago", dim mono, indented to the body column. Multi-line notices (settings diffs) keep every line (`pre-wrap`) | Spec §3.3; keeps the config-change diff readable |
| Decision rows in the thread | Bordered/filled `.action-card.compact`, 44px buttons everywhere | No border, no background, no radius. 2px left tick: `--attention` while waiting, transparent otherwise. Body-column indent. Buttons 32px on `pointer: fine`, 44px on touch. Card notices (`li.approval-item.notice`) are dim lines too | Spec §3.3 |
| Dock | Framed single row | Unchanged (every rule is scoped to `.chat .messages`) | Spec §3.3 |
| Working row / unread divider | Bubble / bold `--fs-sm` | Dim mono `--fs-xs` (CSS only, no copy change) | Master plan Task 5 |
| Prompt | Strip with `+`, attach, textarea, send | Plus a `❯` (mono, `--accent`, `aria-hidden`) right before the textarea. Nothing moves, and no behaviour changes | Operator, 2026-10-21 (delivery 2 deferred it here) |

---

## 2. Files

### Web UI (`web-ui/`)
- `src/components/chat/MessageRow.tsx`: new render (master plan Task 4 Step 3) and doc comment; drop `SparkleIcon`.
- `src/components/NoticePill.tsx`: add `NoticeLine`. If `grep -rn "NoticePill" src` then finds only its own test, delete `NoticePill` and move its tests to `NoticeLine` (see Task 5).
- `src/components/NoticePill.test.tsx`: `NoticeLine` tests.
- `src/pages/Chat.tsx`: `:487-494` notice row → `NoticeLine` (fenced).
- `src/components/chat/Composer.tsx`: the `❯` span (fenced).
- `src/styles.css`:
  - Delete the dead rules in place (Task 4 Step 5).
  - Add two new fenced blocks at the end: `/* CLI Chat Task 4 */` and `/* CLI Chat Task 5 */`.
- Unit tests to update (assertions, not deletions):
  - `src/pages/ChatUi.test.tsx:363-395` ("a group shows its sender and time once").
  - Any other test that `grep -rn "avatar\|msg-meta\|who-name\|msg-when\|when-inline\|notice-pill" src` finds in a `*.test.*` file (ignore `crew-avatar`/`action-avatar`/`DecisionCard avatar` props).
- E2E:
  - `e2e/look-cli-chat.spec.ts`: two new tests.
  - `e2e/look-chat.spec.ts:131-137`: tap targets on the phone only (master plan Task 5 Step 5).
- Screens (committed, never compared): `e2e/screens/look-cli-chat-rows-{dark,light}-{phone,desktop}.png`, `e2e/screens/look-cli-chat-lines-{dark,light}-{phone,desktop}.png`.

### Python (test world only)
- `tests/e2e/look_server.py`:
  - A `# CLI Chat Task 4` block after `# end CLI Chat Task 2` with `CLI_ROWS_*` constants and `seed_cli_rows(core) -> dict[str, str]`.
  - Inside the CLI Chat Task 2 route: one fenced line calling it.
  - A sentence for it in the module docstring.
- `tests/e2e/test_look_cli_chat.py`: a new `test_rows` scenario (written first) that writes the `rows` world into `tests/e2e/artifacts/look_cli_chat.e2e.json`. The other worlds in that file stay byte-identical.

### Docs
- `docs/superpowers/plans/2026-10-21-cli-chat-delivery-3.md`: a copy of this plan, with a status line and an "As built" list (as delivery 2 has).
- `docs/superpowers/plans/README.md`: after the delivery 1 link, add "the [delivery 2 plan](2026-10-20-cli-chat-delivery-2.md) (…; PR #92) and the [delivery 3 plan](…)". Delivery 2 is missing from the index today.
- `CHANGELOG.md` `[Unreleased]`: a "CLI-style Chat, delivery 3" entry next to delivery 2's.

---

## 3. Order of work

### Task 4: look-B rows (and their seed)

**Step 1: the seed, test first.**
1. In `tests/e2e/test_look_cli_chat.py`, add `test_rows`. Its failure modes go in the module docstring list as 7–9:
   - (7) the rows world not after the CLI turns, or a direction, channel or kind swapped;
   - (8) the lead reply and the long prose not within one grouping window (5 min), so they would not group;
   - (9) the notice stored as a reply (no `kind: "notice"`).
   It runs `world()` and then `w.call(seed_cli_rows, w.core)`. It asserts via `/api/conversation?limit=200` that the last four messages are exactly the rows, in order:
   - direction, channel and text of each, and `kind == "notice"` on the last;
   - the lead and prose replies `created_at` ≤ 5 minutes apart.
   It ends with `write_world_artifact(w, ARTIFACT, "rows")` and records ids, directions, channels, kinds and texts, never times.
2. Run `uv run pytest -q tests/e2e/test_look_cli_chat.py`: it fails on the import.
3. In `look_server.py`, in the `# CLI Chat Task 4` block:
   ```python
   CLI_ROWS_PHONE = "CLI rows: sent from my phone"
   CLI_ROWS_LEAD = "CLI rows: the lead reply of a group."
   CLI_ROWS_PROSE = ("This reply is one long paragraph that must wrap at the measure. " * 12).strip()
   CLI_ROWS_NOTICE = 'CLI rows: agent "Export build" finished · 13m 23s'
   ```
   `seed_cli_rows(core)` records the following, and returns `{"phone", "lead", "prose", "notice"}` ids:
   - `user_to_orch`/`telegram` PHONE;
   - `orch_to_user`/`web` LEAD;
   - `orch_to_user`/`web` PROSE;
   - the notice, `core.record_message("core_to_user", "web", CLI_ROWS_NOTICE, kind="notice")`. Copy the direction that `core/plan_ready.py:141` uses. *(As built: `orch_to_user`; see the notes at the top.)*
   In `cli_chat_world()`, inside `if not cli_ids:`, after `cli_ids.update(seed_cli_chat(core, fake))`, add `cli_ids["rows"] = seed_cli_rows(core)  # CLI Chat Task 4`.
4. `SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest -q tests/e2e/test_look_cli_chat.py`, then run it again without the flag. `git diff tests/e2e/artifacts/look_cli_chat.e2e.json` must show only the new `rows` world.

**Step 2: the failing Look test** "Chat rows read like a CLI: time gutter, markers, no avatars", the 4th test in `look-cli-chat.spec.ts`.
- Extend the `CliWorld` type with `rows: Record<"phone" | "lead" | "prose" | "notice", string>`.
- Failure modes at the top:
  - 11. an avatar, a name label or a right-hand bubble survives;
  - 12. a marker is missing or wrong, or a grouped row repeats the time or the marker;
  - 13. the gutter or marker is not monospace, or prose is not `--fs-chat`;
  - 14. a reply's paragraph runs past the measure at 2560px;
  - 15. the sr-only sender prefix is missing on a grouped row;
  - 16. "via Telegram" missing on a Telegram group's first row, or shown on a web row;
  - 17. the `❯` prompt marker is missing, is read by screen readers, or renames the textbox.
- Per project (phone 390×844; desktop at 2560×1200), dark and light. Find rows by `li[data-key="m:<id>"]`: check the real key format in `Chat.tsx` `entries` and use it. Fall back to `hasText` only where an id is not the key.
  - (11) `.messages .avatar, .messages .avatar-slot, .messages .msg-meta` count 0. For the phone row, the lead row and the "One more thing." row: `li.left − ol.messages.left ≤ 1` **and** `ol.right − li.right ≤ 1` (full-width rows, no bubble).
  - (12) `.msg-mark` text: phone row `›`, "One more thing." `›`, "Make the button blue." `""`, lead `●`, prose `""`. The lead and phone rows have `time.msg-gutter[datetime]`. The prose and "Make the button blue." rows have no `time` and an empty `.msg-gutter`. Each `.msg-mark` has `aria-hidden="true"`.
  - (13) Make a probe with `font-family: var(--mono)` and compare its computed `fontFamily` to `.msg-gutter` and `.msg-mark`. The lead row's `.msg-text` `fontSize` is `15px` on desktop and `16px` on the phone.
  - (14) Desktop only. Put a probe `<div style="width:var(--measure)">` inside the prose row's `.msg-text` and read its width W. The prose `.markdown > p` width must be ≤ W + 1 and ≥ W − 20, so it really wraps at the measure. This replaces the master plan's `< 1400`.
  - (15) Every row's `.sr-only` starts with "You:" / "Orchestrator:" (prose row and "Make the button blue." included).
  - (16) The phone row has a `p.msg-dim` "via Telegram" whose font is the mono probe's. The lead row has no `.msg-dim`.
  - (17) `form.composer .composer-prompt` has text `❯`, `aria-hidden="true"` and the mono font. `getByRole("textbox", { name: "Message to the orchestrator" })` count 1.
  - `checkPage(page, "cli chat rows <scheme> <who>")` and `shoot(page, "cli-chat-rows", scheme, who)`, with the thread scrolled so the rows world is in view.
- Run `pnpm e2e:look -- look-cli-chat.spec.ts`: it fails at (11). If the shared harness can't run a single file this way, run the whole look config.

**Step 3: failing unit test updates** (vitest, before the code):
- `ChatUi.test.tsx:363` keeps its messages and its intent ("a group shows its time once; the channel is never the raw name"). Retitle it to drop "sender", and rewrite the asserts:
  - no visible "Orchestrator" or "You": `within(list).queryByText("Orchestrator")` and `queryByText("You")` are null;
  - every `li.msg` has a `.sr-only` prefix;
  - 3 `time` elements, `times[0]` `datetime` = **t1** (a group's first row), class `msg-gutter`, a `title`, outside `.msg-text`;
  - `.msg-mark` texts in order `["›", "", "●", "›"]`;
  - `p.msg-dim` "via Telegram" exactly once (on m_4's row);
  - no `api`/`web` text.
- Add one test in `src/pages/ChatCli.test.tsx` (`describe("CLI Chat Task 4: rows")`): a failed send row still has `.msg-mark` `›` and the Retry/Discard buttons, and a folded long reply still shows "Show more". The existing fold, copy, retry and time-title tests stay as they are.

**Step 4: `MessageRow.tsx`.** Use the master plan Task 4 Step 3 render, with these changes:
- `// CLI Chat Task 4` fences.
- `via` becomes `const telegram = message.channel === "telegram"`; render `{first && telegram && <p className="msg-dim">via Telegram</p>}`.
- Keep `last` in the props type, and drop it from the destructuring only if it is unused. `classes` still adds `last` (CSS and tests may use it), so it is probably still used.
- Doc comment: look B, every row left-aligned, your lines plain text on a faint tint, the orchestrator's safe Markdown, the time and marker on a group's first row, the sr-only sender on every row.
- Remove `SparkleIcon` from the import. Delete it from `icons.tsx` only if `grep` shows no other user.

**Step 5: CSS.**
- **Delete in place** (each only if a grep shows no other user outside the chat thread):
  - `.avatar-slot`, `.avatar` (`:527-541`);
  - the mine bubble rules `.messages li.mine`, `.messages li.mine .msg-body`, `.messages li.mine .msg-text` (`:486-508`), and `@media (min-width: 1024px) { .messages li.mine { max-width … } }` (`:587-591`);
  - `.msg-when` (`:510-515`);
  - `.msg-meta*`, `.theirs .msg-meta.when` (`:605-640`);
  - the duplicate `.messages li.theirs` flex rule (`:518-525`). Keep `position: relative` for `.msg-copy`.
  - in Pair Task 26's block: `.chat .messages li.mine .msg-text`, `.chat .messages li.theirs { gap }`, `.chat .avatar-slot, .chat .avatar` and `.chat .msg-meta.*` (`:3270-3274`);
  - `.msg.mine .msg-files { justify-content: flex-end; }` (`:2253`), since attachments are left-aligned now.
  - Keep `.messages li.msg.failed` / `.messages li.mine.failed .msg-text` and restyle them in the new block.
- **Append** `/* CLI Chat Task 4 */` … `/* end CLI Chat Task 4 */`, starting from master plan Task 4 Step 4, with these changes:
  - `.chat .messages { --time-col: 52px; }` and, at `max-width: 1023.98px`, `--time-col: 40px`. A local custom property, not a token. *(As built: 64px on a desktop; see the notes at the top.)*
  - Grid `grid-template-columns: var(--time-col) var(--glyph-col) minmax(0, 1fr)`.
  - `margin: var(--line-gap) 0 0`, and `li.msg.first { margin-top: var(--turn-gap) }`.
  - Drop the master plan's `@media (pointer: coarse) { .msg-text { font-size: var(--fs-md) } }`: the token already does it.
  - `.chat .msg-text .markdown pre` at `font-size: var(--fs-mono)`. `:not(pre) > code` keeps its faint background.
  - The failed row: `.msg-mark` in `--danger`, and `.msg-text` with `border: 0; border-left: 2px solid var(--danger); background: var(--danger-surface)`.
  - `.chat .messages li.day button { font-family: var(--mono); }`.
- Run `pnpm check`. `tokens.test.ts` must still have an empty `ALLOWED`, and `themeContrast.test.ts` must pass (no colour token changes).

**Step 6:** run `pnpm e2e:look -- look-cli-chat.spec.ts` (green), then the whole `pnpm e2e:look`, and commit.

### Task 5: dim status lines, borderless decision rows, the `❯` prompt

**Step 1: the failing Look test** "Status lines are dim monospace; decisions are slim rows", the 5th test in `look-cli-chat.spec.ts`.
- Failure modes:
  - 18. a notice is still a pill, not monospace, not dim, or not indented to the body column;
  - 19. a decision row in the thread keeps a box (top/right border, background or radius);
  - 20. an open decision has no attention tick, or a closed one has one;
  - 21. the dock loses its single framed row;
  - 22. desktop decision buttons are not 32px, or phone ones are under 44px;
  - 23. a decision row is not indented to the body column.
- Per project (desktop at 2560×1200 and 1280×800), dark and light:
  - (18) `.messages li.notice-row .notice-line` with the `rows.notice` text is visible. `.messages .notice-pill` count 0. Its font equals the mono probe's, and its `color` equals a `color: var(--text-3)` probe's. Its left equals the lead row's `.msg-body` left (±1).
  - (19) Over every `.messages li.approval-item .action-card` (`evaluateAll`): `borderTopWidth`, `borderRightWidth` and `borderBottomWidth` are `"0px"`, `backgroundColor` is `rgba(0, 0, 0, 0)` and `borderTopLeftRadius` is `"0px"`. Every `li.approval-item.notice` has a transparent background.
  - (20) Waiting ones (`li.approval-item[data-waiting="true"] .action-card.compact`) have `borderLeftWidth` `"2px"`, and `borderLeftColor` equals a `color: var(--attention)` probe's. Non-waiting ones have a transparent left colour (or 0 width).
  - (21) `getByRole("region", { name: "Needs your answer" }).locator(".compact-row")` count 1. The element that frames the dock (check the DOM: `.decision-dock` or its card) still has a non-zero border width.
  - (22) Visible `.messages .compact-action` heights: exactly 32 on desktop and ≥44 on the phone.
  - (23) The first waiting row's `.action-card` left equals the lead row's `.msg-body` left (±1).
  - `checkPage(page, "cli chat lines <at>")` and `shoot(page, "cli-chat-lines", scheme, who)` (desktop shot at 2560).
- Run it: it fails at (18).

**Step 2: unit tests first** (`NoticePill.test.tsx`; keep its failure-mode header, which now covers `NoticeLine`):
- "a multi-line notice line keeps every line, as text": `NoticeLine` with the `DIFF`. `role=note`, class contains `multiline`, no `img`, and `.notice-text` textContent equals `DIFF`.
- "a one-line notice line": class is exactly `notice-line`, and the text includes "Plan ready" and a relative time.
- If `NoticePill` is deleted, delete its two tests in the same commit. Otherwise keep them.
- `Chat.test.tsx`'s notice test (`:200-240`) must pass unchanged: `role=note`, not inside `li.theirs`, no grouping across it.

**Step 3: `NoticeLine`** (in `NoticePill.tsx`, `// CLI Chat Task 5` fences):
```tsx
export function NoticeLine({ text, at }: { text: string; at: string }) {
  return (
    <p className={text.includes("\n") ? "notice-line multiline" : "notice-line"} role="note">
      <span aria-hidden="true">ⓘ </span>
      <span className="notice-text">{text}</span>
      {" · "}
      <time dateTime={at} title={new Date(at).toLocaleString()}>{relativeTime(at)}</time>
    </p>
  );
}
```
- `Chat.tsx:491`: `<NoticePill …>` becomes `<NoticeLine …>`, with the import updated (`// CLI Chat Task 5` fences).
- Then `grep -rn "NoticePill" src`. If only the file and its test remain, delete `NoticePill`, its `.notice-pill*` CSS (`:2434-2460`) and the `.notice-pill.multiline` rules (`:3339-3349`). Move the multi-line rule to `.chat .notice-line.multiline .notice-text { white-space: pre-wrap; }` in the Task 5 block, and update the file's doc comment.

**Step 4: the `❯` prompt.** In `Composer.tsx`, right before the `<textarea>`, add `{/* CLI Chat Task 5 */}<span className="composer-prompt" aria-hidden="true">❯</span>{/* end CLI Chat Task 5 */}`.
- The `+` and attach buttons stay where they are.
- CSS: `.composer-prompt { flex: none; align-self: center; font-family: var(--mono); color: var(--accent); }`. Check that the textarea's 10px block padding lines the glyph up with the first line. *(As built: top-aligned; see the notes at the top.)*

**Step 5: CSS** `/* CLI Chat Task 5 */` … `/* end CLI Chat Task 5 */`, from master plan Task 5 Step 4, with these changes:
- Indent with `padding-left: calc(var(--time-col) + var(--glyph-col))`, not 70px/56px. The phone override goes away, because `--time-col` already changes.
- Add `.chat .messages li.approval-item { margin: var(--line-gap) 0 0; }`. Make `li.approval-item.notice` a dim line: `background: none; padding: 0; border-radius: 0; font-family: var(--mono); font-size: var(--fs-xs); color: var(--text-3)`.
- `.chat .messages .action-card.compact`: `border: 0; border-left: 2px solid transparent; border-radius: 0; background: transparent; padding: 0 0 0 var(--s2);`. Waiting ones get `border-left-color: var(--attention)`.
- Under `@media (pointer: fine)`, set `.chat .messages :is(.compact-action, .compact-toggle, .compact-row) { min-height: 32px; }`. Add `.compact-row` too, or the row stays 44px tall.
- The dim lines (`.notice-line`, `.working-indicator`, `li.unread-divider`): mono, `--fs-xs`, `--text-3`. The unread divider keeps `--success` for its text and rules (spec §3.3). Only its font and size change.
- `.chat .working-bubble { min-height: 0; padding: 0; border: 0; background: none; }` and `.chat .working-head { min-height: 24px; font-size: var(--fs-xs); }`. On `pointer: coarse` keep `.working-head` at `var(--tap)`: it is a button.
- `.chat .messages .action-card.resolved`: dim mono `--fs-xs`.

**Step 6: `look-chat.spec.ts` step 5**, phone only, exactly as in master plan Task 5 Step 5. Update the failure-mode 5 comment to "a tap target under 44px on touch".

**Step 7:** `pnpm check`, the full `pnpm e2e:look` and the other suites (section 4). Commit.

### Task 6: docs
- Copy this plan to `docs/superpowers/plans/2026-10-21-cli-chat-delivery-3.md` with "Status: approved by the operator (2026-10-21)", links to the spec, the master plan and deliveries 1 and 2, and "As built" notes.
- README index: delivery 2 and 3 links.
- CHANGELOG `[Unreleased]`: "CLI-style Chat, delivery 3: Chat rows read like a CLI transcript (time gutter, `›`/`●`, no avatars, left-aligned; prose at 15px within 120ch); notices are dim monospace lines; decision rows in the thread are borderless with an attention tick; the prompt shows `❯`".

Suggested commits:
1. `test(e2e): CLI Chat rows seed (CLI Chat Task 4)`
2. `feat(web-ui): Chat rows in look B: time gutter, markers, no avatars (CLI Chat Task 4)`
3. `feat(web-ui): dim status lines, slim decision rows and the ❯ prompt (CLI Chat Task 5)`
4. `docs: CLI-style Chat delivery 3 plan and changelog`

---

## 4. Tests and checks

E2E first (each is written and seen failing before its code):
- `cd switchboard/web-ui && pnpm e2e:look`:
  - `look-cli-chat.spec.ts`: the three existing tests unchanged and green, plus "rows" and "lines" on phone and desktop;
  - `look-chat.spec.ts` with the phone-only tap check, still ≥5 rows on desktop and ≥3 on the phone;
  - every other Look spec unchanged.
- `pnpm e2e:m4`, `pnpm e2e:m5`, `pnpm e2e:m2b` (they read `.msg-text` texts), `pnpm e2e:rp` (desktop `tapTargets` floor is 24px; run without the update flag; `tests/e2e/artifacts/rp_browser.e2e.json` must not change), `pnpm e2e:p2e` (dock `a`/`d` and the 44px/24px control rule), `pnpm e2e:mockups` (cards in the chat) and `pnpm e2e:attachments` (`li.msg.mine` thumbnails). Use the script names in `package.json`.
- `pnpm check` (tsc + vitest: `tokens.test.ts`, `themeContrast.test.ts`, `security.test.ts`, `NoticePill.test.tsx`, `ChatUi.test.tsx`, `ChatCli.test.tsx`, `Chat.test.tsx`, `WarmTheme.test.tsx`), then `pnpm build`.
- From `switchboard/`: `uv run pytest -q tests/e2e/test_look_cli_chat.py`, then `uv run pytest -q` and `uv run ruff check .`.
- No `switchboard/evals/set.yaml` gate path is touched. If the file exists, confirm `gate_paths` don't include `web-ui/` or `tests/e2e/look_server.py`. If they do, add the Eval delta block.

Artifacts:
- the committed screens `e2e/screens/look-cli-chat-rows-*.png` and `look-cli-chat-lines-*.png`;
- the `rows` world in `tests/e2e/artifacts/look_cli_chat.e2e.json`.

If Chromium can't start in the Builder's sandbox, use delivery 2's §7 approach (a wrapper config adding `--single-process --no-zygote`, one test per process, uncommitted). Report each failure against the base commit, as delivery 2 did.

---

## 5. Risks

- **Shared Look world.** The new rows are the last messages, so the delivery 2 layout test's "last row clears the dock" now checks the notice line. That is still correct, but re-run it. `look-chat.spec.ts` runs before the CLI world and doesn't see them. Don't hardcode counts: other specs add questions.
- **Telegram fake.** The Look server wires `TelegramChannel` once `board_world` runs. Recording an `orch_to_user`/`telegram`-channel message could push. The seed's orchestrator rows are on `web` and only *your* row is `telegram`. Check `/_test/pushes` users (board specs) still pass.
- **Grouping window.** The lead and prose rows must group (≤5 min, same sender, no divider between them). The unread divider sits before the *first* unread reply. If it lands between lead and prose, the prose row becomes `first`. The pytest pins the timing. In the Look test, if the divider splits them, assert what the DOM shows and record why in the spec comment (master plan Task 4 note).
- **Dead CSS deletion.** `.avatar`, `.msg-meta` and the mine-bubble rules may have users outside Chat (Inbox, cards). Delete a rule only after `grep -rn` on its class in `src` shows only Chat. Otherwise override inside the fence.
- **Copy button.** `.msg-copy` is absolutely positioned at the row's right edge. On a 2560px row that is far from short text. It keeps the existing hover/focus/touch rules, and this delivery doesn't move it. Note it in "As built" if it looks wrong in the screenshot.
- **Desktop 32px decision buttons** are deliberate (spec §3.3, P2e "44px on touch only"). `p2e.spec.ts`'s "never under 24px with a mouse" and `rp`'s 24px floor still hold, and phones keep 44px.
- **Multi-line notices** (settings-change diffs, #84) must keep every line and no cap once the pill goes. A unit test covers this, plus the `pre-wrap` rule.
- **`--fs-chat` at 15px** breaks Pair Task 26's "no body font shrinks" for desktop chat prose only. The spec accepts this, and phones stay 16px.
- **Test churn.** The `ChatUi` group test changes meaning (time on the first row, not the last). Update it rather than delete it, and keep the other behaviour tests (fold, copy, retry, search hit) as they are.
- **Merge.** Every edit is fenced. Delivery 4 (`lib/markdown.tsx`, tables) will touch `.msg-text .markdown` CSS next, so keep table and `pre` rules minimal here.

## 6. Builder validation report (correction cycle 1)

Candidate: code commit `f4d94ce2de9406c7f7ab9356b67b227e42eee2a0` (the commit after it adds only this section). Run on 2026-10-21 in the Builder's macOS sandbox. Base: `bbaf04a` (an exported copy, built and run the same way).

**How the browser suites were run.** As in [delivery 2 §7](2026-10-20-cli-chat-delivery-2.md#7-builder-validation-report-correction-cycle-1): Chromium starts in this sandbox only with `--single-process --no-zygote`, and then a second browser context in one worker crashes. So each suite ran through an uncommitted wrapper config that adds those two flags to the suite's own config, with **each test in its own Playwright process**: `npx playwright test -c <wrapper> --project=<project> e2e/<file>:<line>`, after one `pnpm build`. `SWITCHBOARD_UPDATE_ARTIFACTS` was unset for every run. m2b has no `e2e:m2b` script: it is `pnpm e2e` (`playwright.config.ts`, `testMatch: "m2b.spec.ts"`).

**Production build:** `pnpm build`: passed. **Unit:** `pnpm check`: 1192 passed (107 files).

| Suite | Tests at base | Tests at candidate | Passed | Skipped | Failed | Base result |
|---|---|---|---|---|---|---|
| `pnpm e2e:look` | 34 | 38 (+2 rows, +2 lines) | 34 | 0 | 4 (environment, see below) | 31 passed, 3 failed (same tests) |
| `pnpm e2e` (m2b) | 1 | 1 | 1 | 0 | 0 | 1 passed |
| `pnpm e2e:m4` | 2 | 2 | 2 | 0 | 0 | 2 passed |
| `pnpm e2e:m5` | 1 | 1 | 1 | 0 | 0 | 1 passed |
| `pnpm e2e:rp` (no update flag) | 4 | 4 | 4 | 0 | 0 | 4 passed |
| `pnpm e2e:p2e` | 48 | 48 | 47 | 1 (by design) | 0 | 47 passed, 1 skipped |
| `pnpm e2e:mockups` | 2 | 2 | 2 | 0 | 0 | 2 passed |
| `pnpm e2e:attachments` | 2 | 2 | 2 | 0 | 0 | 2 passed |

No test was removed. Both new tests pass on both projects, and each one runs dark and light in the same test: "Chat rows read like a CLI" (`look-cli-chat.spec.ts:366`) and "Status lines are dim monospace; decisions are slim rows" (`:478`, at 2560 and 1280 on desktop). The other `look-cli-chat` and `look-chat` tests pass on both projects. The rp run leaves `tests/e2e/artifacts/rp_browser.e2e.json` unchanged. The runs rewrite the screens; only the eight new `look-cli-chat-rows-*`/`look-cli-chat-lines-*` files are committed from this delivery.

**Failures and skips, each checked against the base:**
- `look-worktrees.spec.ts:100` "New task here…" (phone and desktop) fails on both commits. It seeds nothing itself and relies on an earlier test in the file having called `/_test/worktrees_world`, which one test per process cannot give it. With a temporary, uncommitted `await seed(request, "/_test/worktrees_world")` at its top it passes on both projects on the candidate.
- `look-card.spec.ts:19` (the task page's unread dot after the ack) is flaky in this sandbox on both commits, with the same assertion as in delivery 2. Rerun 6 times on the phone, it failed 5 times on the candidate and 4 on the base. In the suite runs it failed on both projects on the candidate, and on desktop only on the base. It does not touch Chat.
- `p2e.spec.ts:928` "1024px is the desktop layout…" skips itself on the phone project, on both commits; it passes on desktop.
