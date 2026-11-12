# 086 Operator UX: the behaviour half of the UI research

**Date:** 2026-11-12. **Roadmap:** 086, shipped (see Done in [the follow-ups](../followups/README.md); its own follow-ups are [086 follow-ups](../followups/README.md#086-follow-ups--what-the-operator-ux-left-out)). **Base:** `main` at `665c0e23` (083 in, 012 in). **Builds on:** 083's `web-ui/src/components/ui/` kit, `web-ui/DESIGN.md`, `web-ui/AGENTS.md`, `.claude/rules/ui.md`, `.claude/rules/css-tokens.md`, the `switchboard-ui` skill. **Source:** the operator's UI research (pasted 2026-11-11, committed as [research/2026-11-11-ui-research.md](../research/2026-11-11-ui-research.md)), sections A2 (agent-harness patterns), A3 (mobile and PWA) and A7 (component rules). **Operator:** approved ("go for it"), not available for questions. Every choice below is a ruling: `Ruling Rn: what — why — cost if wrong`. **Migration:** 51. **Plan:** [2026-11-12-086-operator-ux.md](../plans/2026-11-12-086-operator-ux.md).

## Problem

083 gave Switchboard the Jo look. It did not change what the operator does on a screen. The research names seven behaviours that the look alone does not deliver: a plan read as a document before it is approved, a permission prompt that leads with the exact command, a diff view that flags files the plan did not name, a phone layout built around tabs, sheets and one sticky action bar, one-tap approvals in Telegram with web push as a pointer, spend shown against its caps, and a monitor that says when notifications stop going out.

## What exists today (read before deciding anything)

Much of the plumbing is already built. 086 is mostly reshaping, plus three new back-end pieces (plan scope, the monitor, web push).

| Bullet | Today | Gap |
|---|---|---|
| Plan gate | `/tasks/:id/plan` shows a composed task's kept plan copy (`ComposedPlan.tsx`, `GET /api/tasks/{id}/plan`, plan view spec). The pending plan question renders as a `QuestionCard` **after** the text, with Approve, Comment and Stop. Core refuses an approval of a replaced plan (`compose/kind.py`: `plan_question_id != q.id` raises Conflict). | No sticky bar. Approve sits at the end of a long read, where a scroll-tap can land on it. "Request changes" is a bare textarea. |
| Permission prompt | Two layouts. The inbox `QuestionCard` shows a client-side `ToolRequest` summary, then Allow (primary) and Deny (danger), with no Always. The chat `ApprovalCard` uses Core's card (`core/approvals.py`, `GET /api/approvals`) with Allow, Deny and "Always allow" in plain sight. "Always" is `approvals.always_allow`: Core recomputes the offer and calls `grants.create`. | One prompt, from Core's card, with Deny then Allow once, and Always behind a disclosure. |
| Diff view | `GET /api/worktrees/detail?task_id=` lists the changed files with +/− counts. `GET /api/worktrees/diff?task_id=&path=` returns one file's unified diff (the path must be in the changed list). `workspace/FileDiff.tsx` shows it unified, inside the Sessions panel. | No per-task Changes page, no split view, and no comparison with the plan. |
| Phone layout | Bar: Home, Agents, Chat, More (Jam, Settings). A floating "New task" button. A rail at 1024 px and up. vaul `Sheet` and `StickyActionBar` exist. `StaleBanner` shows "Reconnecting…". | The tab set the item names: Inbox, Runs, New, Activity, More. |
| Telegram | Inline buttons already answer questions (`a:` data), plan approvals, grant proposals (`g:`), connector writes (`c:`), PR watches (`pw:`), batches (`b:`). `_from_operator` accepts only the configured private chat whose sender id is the chat id. Answers are compare-and-set. Approval cards show "Always allow" (`a:<id>:w`) beside Allow and Deny. | No Merge button. Always is one tap away. Web Push was dropped in M2b ("user decision"). `PushConfig` and `push_subscriptions` are kept but unused. `http-ece` and `py-vapid` are still pinned. `check-sw.mjs` refuses a push handler. |
| Spend | `GET /api/spend/controls`: today and week against `daily_usd` and `weekly_usd`. `GET /api/tasks/{id}/health`: a composed task's minutes, tokens and cost against its caps (`TaskBudgetOut`). `SpendCard` shows "$x of $y" as text. | Bars. |
| Notifications | Event → `attention.decide` → `attention_items` row → `TelegramChannel.post` (gate: unread and drop never sent; `push="none"` while the operator watches the task; `hold` parks it) → the in-memory outbox → `send_loop` → `mark_sent`. | Nothing watches it. Silent drops are listed in §7. |

## Rules this keeps

- **Agents never approve.** No agent path reaches the new buttons or endpoints. Every answer goes through `RunManager.answer` (compare-and-set) or `merge_lane.press` (head-bound).
- **Core decides; the client shows.** The command lines, the Always offer, the destructive mark and the "outside the plan" flags are all Core's. The client sends ids and a head, never a grant shape.
- **Jo wins on taste.** Radii, the font and the accent stay 083's (U11). The research's 6/10 radii, system font and teal accent are not adopted.
- **Tokens only, flat, 44 px targets** (`--tap`). `pnpm lint:css` is blocking. Status is always an icon plus a word.
- **Telegram stays plain text.** No `parse_mode`. Agent text is data. `outgoing()`'s exfil scan still runs on every message.

Ruling R1: Jo's look wins wherever the research's taste differs (radii, font, accent, tint percentages) — the operator chose Jo in 083 U11 — cost if wrong: one token pass later; the behaviours do not depend on it.

## Flags

| Setting | Default | What it changes |
|---|---|---|
| `telegram.merge_button` | `false` | A Merge button on a composed task's "PR ready" notice (§5). |
| `telegram.always_behind_more` | `false` | Telegram approval cards show Deny and Allow once, then "More…"; "Always allow" appears only after More (§2, §5). |
| `push:` block plus `SWITCHBOARD_VAPID_PRIVATE_KEY` | absent | Web push to the devices that subscribed (§5). Without the block, no endpoint answers and no job runs. |

The web changes (§1 to §4, §6, §7) carry no flag. They change only what the operator sees, never what an agent or Telegram does. The monitor (§7) is read-only, apart from one Telegram notice on a health change.

Ruling R2: the two Telegram flags live in a new `TelegramSettings` (`telegram:` in `switchboard.yaml`), next to the existing `telegram_chat_id` — the brief puts Telegram button behaviour behind default-off flags, and grouping them keeps `config.py` edits in one class — cost if wrong: a rename of two keys.

---

## §1 Plan gate as a document

**Problem.** The plan page is already a document, but its decision sits after the last line. On a phone, a flick that ends on the card can tap Approve. "Comment" reads as optional chat, not as a request to change the plan.

**Failure modes (written first).**
1. Approve is tapped by accident, mid-scroll or at the end of a fling.
2. The operator approves version 2 while version 3 was just asked: an old plan gets built.
3. The question was answered elsewhere (Telegram, another tab, Core's auto-approve). The bar stays and a tap errors.
4. "Request changes" is sent empty, or sent twice by a double tap.
5. The bar covers the plan's last lines, or sits under the phone tab bar or the home indicator.
6. The plan is shorter than the screen, so "read to the end" never fires and Approve never arms.
7. An older version (`?version=1`) shows an active bar.
8. Keyboard users cannot reach the bar, or focus falls to `<body>` once it goes away.

**Decisions.**

Ruling R3: the document is the existing plan page (`/tasks/:id/plan`). 086 replaces its end-of-read `QuestionCard` with a `StickyActionBar` — the page already shows Core's verified copy, version history and state, so a second page would duplicate it — cost if wrong: none; the page stays where it is.

Ruling R4: the bar holds Approve (primary), Request changes (secondary) and Stop (ghost with the `danger` modifier, behind the existing confirm). "Request changes" sends Core's existing `comment` action, so there is no new action — A2's three actions, and `PLAN_ACTIONS` already has `approve`, `comment` and `stop` — cost if wrong: a relabel.

Ruling R5: "Request changes" opens a `Sheet`, bottom on a phone and right on a desktop, with a labelled textarea (max `COMMENT_MAX` 2000) and one primary "Send". Empty text keeps Send disabled, and a sent request disables it until the answer settles — A2 ("opens a text sheet"), A7 (vaul on touch) — cost if wrong: a dialog instead of a sheet on desktop.

Ruling R6: Approve arms only once the end of the plan has been on screen. An `IntersectionObserver` watches a sentinel after the last block. A plan that fits on one screen arms at once, and so does a browser without `IntersectionObserver`. Until it arms, the button reads "Read to the end to approve" and is disabled, with `aria-describedby` saying why. Request changes and Stop are never gated — A2 "never put Approve where a scroll-tap can hit it" — cost if wrong: one extra scroll for an operator re-approving a plan they know.

Ruling R7: the bar shows only on the latest version while `PlanOut.question_id` is set and that question is pending. An older version shows "Read the latest version". An answered plan shows its state pill, and the bar unmounts (`StickyActionBar` already moves focus to the `h1`) — fixes failure modes 3 and 7 — cost if wrong: none.

Ruling R8: Approve sends `{action: "approve"}` to that question id, as today. A 409 (Core: "a newer plan was asked") shows "A newer version of this plan was asked. Showing it now." and refetches the plan. Core's `plan_question_id` check is the guard, and 086 adds no client-side guard — Core already refuses it (failure mode 2) — cost if wrong: none; the server is the guard.

Ruling R9: the inbox card and Telegram keep their plan buttons. The document is where reading happens, and the one-tap paths stay — the research puts approvals in Telegram (A3), and removing the inbox's Approve would cost every quick approval a tap — cost if wrong: an unread approval stays possible, as it is today.

Ruling R10: the web says "Request changes". Telegram keeps "Comment" in 086 — changing Telegram's words is a Telegram behaviour change, outside these flags — cost if wrong: two words for one action until a follow-up aligns them.

**API changes.** None. `PlanOut` already carries `question_id`, `version`, `versions` and `verified`.

**Tests.**
- Vitest `PlanGateBar.test.tsx`, failure modes first: disabled until the sentinel intersects; armed at once with no observer; the 409 message and refetch; the bar unmounts when the question is answered and focus goes to the `h1`; an empty Send is disabled; a double tap sends once; Stop asks before it sends; no bar on `?version=1`.
- E2E `tests/e2e/test_086_plan_gate.py` on `ComposeWorld` (artifact `plan_gate_086.e2e.json`): plan v1 asked, then v2 asked. Approving v1's question through the web API is refused with nothing written. A Telegram tap on v1's Approve gets the refusal text. Approving v2 records `plan_approved_by = operator`. A comment through the API lands in the notebook as an open point.
- Playwright (T9): the plan page at 390 px and 1280 px, light and dark. The bar is visible above the tab bar. Approve is disabled before scrolling and enabled after. axe is clean. Baselines `e2e/__screenshots__/086/plan-gate-*`.

**Out of scope.** Inline comments on plan lines. Editing the plan. The old Deliver plan gate (history only, 031 Task 14). Telegram wording.

---

## §2 Permission prompts

**Problem.** The inbox prompt shows the client's guess at the command, puts Allow first, and has no Always. The chat card has Always in plain sight, where a tap meant for Allow can grant a whole kind of tool.

**Failure modes (written first).**
1. The prompt shows a command other than the one Core will allow (a client-side summary that differs from Core's).
2. Always grants more than Core's offer: other roles, other repos, other kinds, or a shape the client built.
3. Always is reached by accident: the default focus, a/d keys, a tab stop while closed, or a tap meant for Allow.
4. A destructive command gets the same calm Allow as a read.
5. The card read fails or is slow, and the prompt shows nothing it can be answered from.
6. The question was answered by a grant, by Telegram or by a batch while the prompt was open. Allow then errors or writes twice.
7. Two prompts drift apart (inbox and chat) and their tests cover only one.
8. A question that is not a card (no run, Codex approval) shows a disclosure that cannot work.

**Decisions.**

Ruling R11: one `PermissionPrompt` component renders both the inbox's permission and approval question and the chat's approval card, from Core's card (`core/approvals.Card`). It is read through a new `GET /api/approvals/{question_id}` — A2 "show the exact command", and one component cannot drift (failure modes 1 and 7) — cost if wrong: one extra read per prompt.

Ruling R12: the layout is the heading (Core's sentence), the exact lines in a mono block (Core's `lines`, React text, horizontal scroll inside the block), the agent's note marked "Agent's note (its own words)", then the actions: Deny (secondary), then Allow once (primary). A visible "Note to the agent (optional)" field stays above them. The a and d keys stay Allow once and Deny. No key reaches Always — A2's order, A7 — cost if wrong: a reorder.

Ruling R13: Always sits behind a disclosure button, "More options" (`aria-expanded`, closed by default, not in the tab order while closed). Opened, it shows Core's `offer.label`, the kinds it covers, "Revoke it in Settings › Repositories", and one button, "Always allow". The button calls the existing `POST /api/approvals/{question_id}/always`. Core recomputes the offer (`approvals.offer_for`) and creates exactly `grants.create(repo=offer.repo, roles=[offer.role], kinds=offer.kinds)`. The client sends only the id — the brief: map to the existing grants model exactly (failure modes 2 and 3) — cost if wrong: none; the server path is the one the chat uses today.

Ruling R14: Core marks a card `destructive` from a fixed pattern list in `core/approvals.py`: `rm` with `-r` or `-f`, `git push` with `--force`, `-f` or `--force-with-lease`, `git reset --hard`, `git clean -f`, `git branch -D`, `git checkout --` over paths, `DROP`, `TRUNCATE` and `DELETE FROM` without `WHERE` (SQL), `mkfs`, `dd of=`, `chmod -R` and `chown -R`. A destructive Allow once gets the `danger` modifier, and the disclosure is not shown. The mark is style only: it never blocks and never changes a grant — A2 "a destructive allow gets the danger colour". Grants are kind-wide, so "always allow Bash" offered on an `rm -rf` invites a broad grant — cost if wrong: the operator grants from Settings for that kind.

Ruling R15: when the card read fails, the prompt falls back to today's `ToolRequest` summary with Deny and Allow once, labelled "Showing the agent's request; the exact command could not be loaded", and no disclosure — the operator can still unblock the agent (failure mode 5) — cost if wrong: a summary instead of the exact lines during an outage.

Ruling R16: no offer (`offer: null`, which covers web tools, changed skills, edits outside the worktree and Codex approvals) means no disclosure (failure mode 8). A batch's "Allow all N" is unchanged.

**API changes.**
- `GET /api/approvals/{question_id}` returns `CardOut`. 404 when it is not a card (`approvals.is_card` false) or not found.
- `CardOut` gains `destructive: bool`.
- `openapi.json` and `schema.d.ts` are regenerated.

**Tests.**
- E2E `tests/e2e/test_086_permission_prompt.py` on `M4SWorld` (as `test_chat_approvals.py`; artifact `permission_prompt_086.e2e.json`). The card read returns Core's lines, the offer and `destructive`. Always through the API creates a grant equal to the offer (repo, roles, kinds compared field by field), answers every waiting question it covers, and nothing else. A destructive `rm -rf build/` card is marked. A non-card question is a 404. Always on an answered question is refused with nothing written.
- Vitest `PermissionPrompt.test.tsx`, failure modes first: Deny comes before Allow once in the DOM; the disclosure is closed and Always is not focusable; a and d never press Always; a destructive card shows danger and no disclosure; a failed card read shows the fallback and no disclosure; `offer: null` shows no disclosure; an answer while open collapses the prompt to the answered line. `ApprovalCard.test.tsx` and `QuestionCard.test.tsx` are kept green.
- Playwright (T9): an inbox prompt, closed and opened, phone and desktop, light and dark; axe.

**Out of scope.** New grant kinds. Per-command grants. Telegram's prompt layout (the flag in §5 covers its Always).

---

## §3 A diff view

**Problem.** The operator sees what a task changed only inside Sessions, one file at a time, unified only, with nothing telling them a file was not in the plan.

**Failure modes (written first).**
1. A file the plan names is flagged (a false alarm), because the plan wrote a path relative to a subproject (`src/x.ts` against `switchboard/web-ui/src/x.ts`) or with a `:line` suffix.
2. A file the plan never named is not flagged, because a too-broad pattern (`*`, `src/`) matched it.
3. The plan text is hostile: a pattern built to make matching slow, or a huge plan.
4. No approved plan (a manual run, a plan not yet approved, a plan task's own branch), and the flags read as "everything is outside".
5. The split view misaligns lines, or the diff makes the page scroll sideways.
6. A big diff freezes the phone.
7. A path in the list is used to read a file outside the task's changed set.
8. Generated churn (lockfiles, `openapi.json`, artifacts) is flagged on every task, and the flag is learned to be ignored.

**Decisions.**

Ruling R17: a new page `/tasks/:taskId/changes` ("Changes"), fed by the existing `GET /api/worktrees/detail` and `GET /api/worktrees/diff`. No new git code — the reads, their guards and the changed-file allowlist exist (failure mode 7) — cost if wrong: none.

Ruling R18: unified diff below 1024 px. At 1024 px and up, split by default, with a "Unified / Split" toggle remembered per browser (`localStorage`, every read and write in try/catch). The split is built in the client from the unified text (`lib/splitDiff.ts`: a `-` run and the `+` run after it pair line by line, the shorter side padded), bounded by `DIFF_MAX_LINES`. Long lines scroll inside the diff block, never the page — A2, A7 — cost if wrong: a server-side split later.

Ruling R19: the expected set is the paths named in the composed task's approved plan text. `compose/plan_scope.py` is pure. It takes backticked tokens that look like repo-relative paths (a `/` or a file extension, no spaces, no scheme), strips `./` and a `:line` or `:line-line` suffix, and keeps globs (`*`, `**`) and folders (ending in `/`). A changed file F is in scope when some P equals F, or F ends with `/` + P on a path-component boundary, or P is a folder prefix of F (or of a suffix of F), or P is a glob that matches F or a suffix of F. A pattern that is only `*`, `**`, `/` or a top-level folder of one character is dropped — failure modes 1 and 2 — cost if wrong: a false flag or a missed one, which is advisory only (R22).

Ruling R20: bounds. At most 500 patterns, each at most 200 characters with at most 4 wildcards, over at most 1 MiB of plan text (the kept copy's cap). Globs are compiled once per plan blob and cached by blob sha (at most 32 entries) — failure mode 3 — cost if wrong: a plan with more than 500 named paths flags some files wrongly.

Ruling R21: the flag needs an approved plan of a composed task (`plan_approved_at` set; auto-approved counts). The task is the composed task or one of its build agents (`records.agent(...).task_id`). Otherwise every file's `outside_plan` is `null`, and the page says "No approved plan to compare with" — failure mode 4 — cost if wrong: none.

Ruling R22: the flag is advisory. Each flagged row gets a `Badge` (attention, icon plus "Outside the plan"), and the header says "N files outside the plan". It never blocks a review, a merge or a publish — the GitHub heuristic the research cites is a reviewer's hint, not a gate — cost if wrong: a later gate is a new decision.

Ruling R23: always in scope, never flagged: `pnpm-lock.yaml`, `uv.lock`, `package-lock.json`, `**/openapi.json`, `**/schema.d.ts`, `**/docs/tokens.md`, `**/*.e2e.json`, `**/__screenshots__/**` — failure mode 8 — cost if wrong: an unexpected lockfile change is not flagged.

Ruling R24: the task page links to it ("Changes · 12 files · 2 outside the plan") when the task has a branch. Files load collapsed. A file's diff is fetched when it is opened. A list past 100 files uses `VirtualList` — failure mode 6, DESIGN §10 — cost if wrong: none.

**API changes.**
- `FileChangeOut` gains `outside_plan: bool | None = None`. `/runs/{id}/files` leaves it `null`.
- `WorktreeDetailOut` gains `plan: {version, path} | None`: the approved plan the flags were computed against.
- `openapi.json` and `schema.d.ts` are regenerated.

**Tests.**
- `tests/test_086_plan_scope.py` (a pure system tested in isolation, so its failure modes come first, per `AGENTS.md`): the suffix, `:line`, glob and folder cases; the dropped broad patterns; the bounds; the always-in-scope list; a backtracking-shaped pattern finishes under 50 ms.
- E2E `tests/e2e/test_086_changes.py` on `ComposeWorld` (artifact `changes_086.e2e.json`). An approved plan names `src/a.py` and `docs/`. The build agent changes `src/a.py`, `docs/x.md` and `src/b.py`. Only `src/b.py` is flagged. Before approval, every flag is `null`. A manual run is `null`. The diff route still refuses a path outside the changed list.
- Vitest `splitDiff.test.ts` (pairing, padding, hunks, cap) and `Changes.test.tsx` (header counts, badge, no-plan line, the toggle with storage throwing).
- Playwright (T9): Changes unified at 390 px and split at 1280 px, light and dark; no sideways page scroll; axe.

**Out of scope.** Comments on diff lines. Per-plan-task expected sets (the whole plan's set is used). The Sessions panel's `FileDiff`, which is unchanged. A PR's GitHub diff.

---

## §4 Phone layout

**Problem.** The phone's tabs are places (Home, Agents, Chat), not jobs. New is a floating button over content. Activity hides behind a Home tab.

**Failure modes (written first).**
1. Two tabs show active at once (Inbox and Activity share `/`), or none does on a detail page.
2. A badge moves, and the needs-you count is lost or doubled.
3. A tab or the bar is under 44 px, or sits under the home indicator (`env(safe-area-inset-bottom)`).
4. `StickyActionBar` overlaps the tab bar, or the content's last line hides behind both.
5. New, as a tab, navigates away and loses the page under it, or opens the sheet twice.
6. Chat, moved into More, loses its unread state or its keyboard shortcut.
7. Desktop shots change when only the phone was meant to (083 baselines).

**Decisions.**

Ruling R25: phone tabs are Inbox (`/`, the needs-you badge), Runs (`/agents`, the moving dot), New (a button that opens the New task sheet over the current page), Activity (`/?view=activity`, the unread badge) and More (a sheet: Chat, Jam, Settings). These are the item's words. Chat moves into More on a phone — 086 and A3 name exactly these five — cost if wrong: Chat is one more tap on a phone (see "Needs the operator").

Ruling R26: the desktop rail at 1024 px and up uses the same table and words: Inbox, Runs, Activity, Chat, Jam, Settings. New stays the page-header button on desktop. The rail and the bar read one `Tab` list, with `phone` and `rail` flags per entry — A3 (rail at ≥1024), and one vocabulary — cost if wrong: two lists.

Ruling R27: Inbox owns `/` without `view=activity`, plus `/questions*` and `/tasks/new`. Activity owns `/?view=activity`. Active state reads the pathname and the search. Runs owns `AGENTS_PATHS` as today — failure mode 1 — cost if wrong: none.

Ruling R28: the floating "New task" button goes on phones, because New is a tab. `NewTaskButton` renders nothing on a phone — failure mode 5 — cost if wrong: a page header without its New on a phone, which the tab replaces.

Ruling R29: the Agents page's heading becomes "Runs", so the tab and the page agree. Its own tabs (Tasks, Sessions, Worktrees, Issues) stay. The `g` shortcuts keep their keys, and their labels read "Go to Inbox", "Go to Runs" and "Go to Activity" — A3's words — cost if wrong: a relabel (see "Needs the operator").

Ruling R30: the bar's height stays `--tabbar-h` (56 px), inside `--safe-b`. Each tab is at least `--tap` wide and tall. `StickyActionBar` keeps its existing offset above the bar. There is no pull-to-refresh: SSE plus the existing `StaleBanner` cover it (A3) — failure modes 3 and 4 — cost if wrong: none.

**API changes.** None.

**Tests.**
- Vitest `AppShell.test.tsx` (extended): five phone tabs in order; exactly one `aria-current` per route (`/`, `/?view=activity`, `/agents`, `/tasks/t1`, `/chat` → More); New opens the sheet once and leaves the URL alone; the badges sit on Inbox and Activity; More lists Chat, Jam and Settings; no FAB on a phone.
- Playwright (T9): nav at 390 px (tab bar, More open) and 1280 px (rail), light and dark; each tab's box is at least 44 × 44; axe. The 083 full-page shots hide `.tabbar` already, so 083 baselines change only where the FAB was (regenerated in T4, listed in its PR).

**Out of scope.** Haptics (unavailable on iOS Safari, A3). Swipe between tabs. Reordering Home's board.

---

## §5 Telegram one-tap approvals, and web push as a pointer

**Problem.** Telegram already carries one-tap answers for questions, plans, grants and connectors. The one approval it lacks is the merge press of a reviewed PR (071's lane, web only). Its approval cards put "Always allow" one tap from a wrong grant. Away from Telegram, an installed PWA cannot tell the operator anything waits.

**Failure modes (written first).**
1. Someone other than the operator taps: a group the bot was added to, a forwarded message, another user who found the bot, an inline-mode message with no chat.
2. A stale button acts: the question was answered, the plan replaced, or the PR's head moved since the notice.
3. A replayed or double tap merges twice, or presses twice.
4. A flag turned off still leaves live buttons on old messages.
5. The 64-byte `callback_data` limit cuts a head sha and the press binds the wrong head.
6. More / Always edits the wrong message, or Always on Telegram grants something other than Core's offer.
7. Push leaks task titles or agent text to a lock screen or a push service.
8. Push turns the daemon into an SSRF client (an endpoint URL pointing inside the network).
9. A dead subscription (410) is retried forever. Push storms on a burst of questions.
10. iOS: the notification opens the app without going to its URL (WebKit 268797), or permission is asked without a tap.
11. The service worker gains a fetch handler and starts answering `/api`.

**Decisions.**

Ruling R31: the new one-tap is Merge, on the "PR ready" notice of a composed task (`compose/finish.py`), behind `telegram.merge_button` (default off). Every other approval kind already has buttons — the gap the survey found — cost if wrong: one more notice kind to wire later.

Ruling R32: the callback is `mg:<task_id>:<head>`. `task_id` is `t_` plus 12 hex, and `head` is the full 40-character sha finish verified (`compose.finished`'s `head_sha`), so the data is 58 bytes. A tap resolves the task's live PR watch (`prwatch.store`, the composed task's watch) and calls `merge_lane.press(core, settings, watch_id, head, by="operator", via="telegram")`. Every refusal is the lane's fixed text. A head that moved is `head_moved`, with nothing written. When there is no watch yet, the reply is "The PR is not watched yet. Try again in a minute, or merge from the dashboard." — failure modes 2, 3 and 5. 071 D2 and D3 make the same press twice one row — cost if wrong: none; the lane is the guard.

Ruling R33: the sender check stays `_from_operator`: the chat type is `private`, and the chat id equals the sender id equals the configured `telegram_chat_id`. A callback with no `message` (inline mode) has no chat, so it is refused. The handler checks the flag again at tap time, and a button posted before the flag was turned off answers "That button is no longer valid." — failure modes 1 and 4 — cost if wrong: none.

Ruling R34: stale question buttons are already refused by compare-and-set (`AlreadyAnswered`, `plan_question_id`, `wq.StaleAnswer`). 086 adds no new guard there, only E2E coverage of each refusal — failure mode 2 — cost if wrong: none.

Ruling R35: with `telegram.always_behind_more` on, an approval card's keyboard is row 1 "Deny", "Allow once" (`a:<id>:n`, `a:<id>:y`), then row 2 "More…" (`a:<id>:m`). More edits that message's keyboard (a new `TelegramApi.edit_message_reply_markup`) to "Always allow <offer label>" (`a:<id>:w`) and "Back" (`a:<id>:b`). `w` still calls `approvals.always_allow`, which recomputes the offer, so it is the web's exact grant. More and Back on an answered question get the already-answered text and edit nothing. The edit targets the tapped message's own id, and the card's row is checked to match it. With the flag off, today's keyboard is unchanged — failure mode 6, and the brief's disclosure rule — cost if wrong: a two-tap Always on Telegram.

Ruling R36: web push is built. M2b's "no Web Push" decision is superseded by the operator's 086 item, written 2026-11-11 ("PWA push points to the inbox"). It is off unless `push:` (the existing `PushConfig`) and `SWITCHBOARD_VAPID_PRIVATE_KEY` are both set. The pinned `http-ece` and `py-vapid` do the encryption and the signing — the operator's newer item wins, and default-off keeps M2b's behaviour for anyone who does not opt in — cost if wrong: the code sits unused (see "Needs the operator").

Ruling R37: a push is a pointer, never content. The title is "Switchboard", the body "N need you" (N = the needs-you count), and the URL `<base_url>/app/`, which is the inbox. There are no task titles, agent text or ids. The payload is Declarative Web Push JSON (`web_push: 8030`, `notification.navigate`, `app_badge`), which Safari 18.4+ shows without the service worker, and the service worker's `push` handler shows the same JSON elsewhere — failure modes 7 and 10, A3 — cost if wrong: a less useful notification; the inbox is one tap away.

Ruling R38: a job (`push_notify`, every 30 s) sends when a new blocking interrupt item (`attention_items`: decision `interrupt`, blocking, not seeded, not closed) appeared since kv `push.last_at`, at most one push per 2 minutes, coalesced. It skips while any dashboard stream is connected (`Presence` has a stream), because the operator is looking at the dashboard then — failure mode 9 — cost if wrong: a missed buzz while a forgotten tab stays open on a desktop.

Ruling R39: subscriptions are accepted only for `https` endpoints on the push services' hosts: `fcm.googleapis.com`, `*.push.services.mozilla.com`, `web.push.apple.com`, `*.notify.windows.com`. A 404 or 410 deletes the subscription. Any other error is logged by status code only. Sends go through `httpx` with a 10 s timeout and no redirects — failure mode 8 — cost if wrong: a new push host needs a one-line change.

Ruling R40: subscribing starts only from a tap on "Notify this device" in Settings › General. On iOS outside a Home Screen install (`navigator.standalone` false), the button explains "Add Switchboard to your Home Screen first" instead of asking. "Stop notifying this device" unsubscribes, and the server deletes the row — A3 — cost if wrong: none.

Ruling R41: the service worker imports exactly one script, `push-sw.js`, through workbox `importScripts`. That script adds only `push` and `notificationclick` listeners: open or focus `/app/`, and nothing else. `check-sw.mjs` changes from "no push" to "exactly this script, no fetch handler, no runtime caching" — failure mode 11 — cost if wrong: none.

**API changes.**
- `GET /api/push/config` returns `{enabled, vapid_public_key}`. 404 when push is off.
- `POST /api/push/subscribe` with `{endpoint, keys: {p256dh, auth}}` returns 201 (`Core.save_push_subscription`). 422 for a refused endpoint.
- `DELETE /api/push/subscribe` with `{endpoint}` returns 204.
- No Telegram API surface changes. The callback prefixes `mg:` and `a:…:m|b` are new data.
- `openapi.json` and `schema.d.ts` are regenerated.

**Tests.**
- E2E `tests/e2e/test_086_telegram.py` on `ComposeWorld` (it has the fake Bot API and `tap`-style helpers; when its fake GitHub lacks the merge writes, use `P2World` with Telegram bound, as `test_071_merge_lane.py` does; artifact `telegram_086.e2e.json`). With the flag off, the PR-ready keyboard is unchanged. With it on, there is a Merge button with 58-byte data. A tap from another chat id, from a group chat, and with no message: each writes nothing and is logged by chat id only. A tap after the head moved gets the `head_moved` text and no request. A good tap makes one `merge_requests` row with `via = telegram`. A second tap makes the same row. The flag turned off after posting means a refused tap. `always_behind_more`: More edits the keyboard, Back restores it, Always creates the offer's grant field by field, and More on an answered question edits nothing. The plan v1-after-v2 tap is refused (shared with §1).
- E2E `tests/e2e/test_086_push.py` (artifact `push_086.e2e.json`). Push off: the routes return 404 and no job is registered. Push on: an `http://` or private-host endpoint gets 422. A blocking question leads to one push to a local fake push service. The body decrypts (`http_ece`, the test's key pair) to the pointer JSON, and a check asserts the task title is absent. Three questions in 30 s make one push. 410 deletes the subscription. A connected stream means no push.
- Vitest: `checkSw.test.ts` (the import is allowed and a fetch handler is refused), and the General "Notify this device" states (unsupported, iOS not installed, subscribed, error).

**Out of scope.** Notification action buttons (iOS has none, A3). Slack buttons. A Merge button on Deliver-era or manual PR watches (the lane refuses them, 071 D2). Push content beyond the count.

---

## §6 Spend bars against caps

**Problem.** Spend shows as "$3.20 of $10.00". A cap that is about to hold new starts reads the same as one that is far off.

**Failure modes (written first).**
1. A cap of 0 (off) draws a full bar, or divides by zero.
2. The bar is coloured below the threshold (noise), or a colour is the only signal.
3. Unpriced usage reads as $0 and the bar understates.
4. Numbers jitter as they update.
5. Screen readers get nothing.

**Decisions.**

Ruling R42: bars appear only where a cap exists: today against `daily_usd` and this week against `weekly_usd` (`SpendCard`), and a composed task's minutes, tokens and cost against its caps (`TaskHealthCard`, `TaskBudgetOut`). Accounts have no dollar cap, so `CapacityBar` stays their bar. There is no new API — A2 "against a cap" — cost if wrong: a per-run cap is a new setting later.

Ruling R43: the fill is neutral (`--text-3`) below 80 %. At 80 % and up it is attention, with the icon and the word "Near cap". At 100 % and up it is danger, with "Over cap" (the bar is clamped and the number is not). A cap of 0 shows "no cap" and no bar. When the cost is incomplete (`cost_complete` false, or `unpriced > 0`), the bar has a "some usage has no price" line — A2 "colour only past a threshold", DESIGN §7 — cost if wrong: a threshold tweak.

Ruling R44: `SpendBar` is a new `components/ui/` primitive (`label`, `used`, `cap`, `format`) with `role="meter"`, `aria-valuemin`, `aria-valuemax`, `aria-valuenow` and `aria-valuetext`, and tabular numbers. Its height is a new token, `--bar-h: 4px`, in `tokens.css`, with its own `primitives/spend-bar.css` — DESIGN §6 ladder rung 5, said in the PR — cost if wrong: none.

**API changes.** None.

**Tests.**
- Vitest `SpendBar.test.tsx`: cap 0; 79, 80, 100 and 140 %; the meter attributes; the incomplete line. `SpendCard.test.tsx` and the TaskHealthCard tests are updated.
- Playwright (T9): the gallery's SpendBar states, and Home's Spend card at both widths, light and dark.

**Out of scope.** New caps (per run, per account). Forecasts.

---

## §7 An end-to-end monitor of the notification pipeline

**Problem.** When a notification does not go out, nothing says so. The operator learns from silence.

**Where it can drop silently today** (read from `channels/telegram.py`, `attention_store.py`, `prwatch/notices.py`):
- A message Telegram rejects (not retryable, after a retry without buttons) is marked sent and logged: `mark_sent`, "dropping it".
- An exception in `send_loop` drops the message ("message dropped"). Its items stay unsent until the next start's `resend_undelivered`.
- The outbox and the held texts are in memory, so a stop before sending loses them until the next start. The notice path is "at most once".
- `TransportError` retries forever, with a backoff up to 60 s. Everything queued behind it waits.
- `poll_loop` failing means taps and replies are never read. Nothing tells the operator.
- A pending, operator-facing question that never got an attention item is seeded only at the next start.
- With Telegram unconfigured, nothing is sent and nothing says so.

**Failure modes of the monitor (written first).**
1. False alarms: an item held while the operator watches the task, or inside a 30 s burst, reads as stuck.
2. The monitor reports a broken Telegram through Telegram.
3. The monitor itself fails quietly (its job raises).
4. A heavy query on the 618 MB DB every minute.
5. The test message spams, or bypasses the real gate and so proves nothing.

**Decisions.**

Ruling R45: the monitor reads the pipeline's own records: `attention_items`, `questions`, and kv heartbeats the channel writes (`notify.telegram.poll_ok_at`, `send_ok_at`, `send_error_at`, `send_error`, the last as a status class only, never text). The only synthetic traffic is the operator's "Send a test" — failure mode 5 — cost if wrong: none.

Ruling R46: migration 51 adds `attention_items.outcome TEXT`, with the values `sent`, `rejected`, `withheld` and `dropped` (`NULL` for older rows). `_mark_sent` takes the outcome. A rejected message is `rejected`, the exfil notice `withheld`, and a `send_loop` exception `dropped`, with those items stamped so a restart re-sends them, as today. An index on `(decision, sent_at, closed_at)` serves the unsent check — failure mode 4, and the first two silent drops — cost if wrong: one nullable column.

Ruling R47: checks and thresholds are fixed in `core/notify_watch.py`, with no settings:

| Check | Fail when | Words |
|---|---|---|
| configured | no token or chat id | "Telegram is off" (info, not a failure) |
| reading | `poll_ok_at` older than 3 min | "Telegram replies are not being read (last read N min ago)" |
| sending | `send_error_at` newer than `send_ok_at` and older than 2 min | "Telegram sends are failing (<status class>)" |
| unsent | an interrupt, not seeded, not closed, `sent_at` NULL, older than 10 min, its task not focused | "N notifications not sent for over 10 min" |
| unrouted | a pending operator-facing question older than 2 min with no attention item | "N questions never reached the notifier" |
| rejected | `outcome` `rejected` or `dropped` in the last 24 h | "Telegram refused N messages today" (warn) |

Overall: `ok`, `warn` or `fail`, and the API computes it on read — failure mode 1 (focus and the 10 min window cover holds and bursts) — cost if wrong: a threshold tweak.

Ruling R48: the surfaces. `GET /api/notify/health` returns the checks. The `AppShell` shows a warning `Notice` banner on `fail` ("Notifications are not going out: <first failing check>. Check them" → Settings › Integrations), and the banner never shows for `warn` or info. Integrations › Telegram gets a panel with each check, the last test, and "Send a test". A job (`notify_watch`, every 60 s) records `notify.health_changed` on each change. It posts one Telegram notice on ok → fail only when the sending check passes (for example, reading failed) — failure mode 2. The banner is the channel that does not depend on Telegram — cost if wrong: a failure seen only on the dashboard and, once T8 is on, by web push.

Ruling R49: "Send a test" (`POST /api/notify/test`, at most one a minute, otherwise 429) records a task-less `notify.test` interrupt (added to `INTERRUPT_KINDS`) with a `core_to_user` message, "Switchboard test: notifications reach you.", through `attention_store.record_tx` and `notices.post`. That is the real gate and the real outbox. The panel shows "Sent 12:01:04 (1.2 s)", or "Not sent after 60 s" — failure mode 5 — cost if wrong: none.

Ruling R50: the job wraps its body (`JobRunner` stamps `last_run` even on a raise). The health route reports `job_last_run`, and a monitor job older than 5 min is itself a `fail`, "The notification monitor is not running" — failure mode 3 — cost if wrong: none.

Ruling R51: Telegram only. The Slack channel (077) and web push delivery stats are follow-ups — Telegram is the operator's channel, and the brief names it — cost if wrong: Slack drops stay silent.

**API changes.**
- `GET /api/notify/health` returns `{status, checks: [{id, status, words, since}], last_test, job_last_run}`.
- `POST /api/notify/test` returns 202 `{item_id}`, 429 when sent too soon, and 409 when Telegram is off.
- `openapi.json` and `schema.d.ts` are regenerated.

**Tests.**
- E2E `tests/e2e/test_086_notify_monitor.py` on a world with the fake Bot API (`ComposeWorld`; artifact `notify_monitor_086.e2e.json`). Healthy means `ok`. A 400 rejection gives `outcome = rejected` and `warn`. The fake answers transport errors for 3 min of the world's clock, which gives `fail` sending, the banner state in the API, and no Telegram notice. A dead poll for 4 min gives `fail` reading and exactly one Telegram notice. A question with its item deleted gives `unrouted`. An item held for a focused task is not `unsent`. "Send a test" goes out and shows its seconds, and a second test inside a minute gets 429. A stopped job gives `fail`.
- Vitest `NotifyBanner.test.tsx` (fail shows, warn hides, the link) and the Integrations panel (each check, the test button's busy and 429 states).

**Out of scope.** Delivery receipts (Telegram has none for bots). Slack. Alerting by e-mail or SMS.

---

## Cross-cutting

**Playwright.** Ruling R52: a new config, `web-ui/playwright.ux.config.ts`, is a copy of `playwright.jo.config.ts` (fixtures, frozen clock, the phone and desktop projects) with `snapshotPathTemplate: e2e/__screenshots__/086/{arg}-{projectName}{ext}`, `testMatch: ux-*.spec.ts`, and a script `e2e:ux`. A spec can add its own `/api` fixtures on top of `jo-fixtures.ts`. `snapshotPathTemplate` is per config, so extending the jo config would move 083's baselines — cost if wrong: one more config file.

**Client data.** Ruling R53: new hooks live in per-feature files (`src/api/approvals.ts`, `changes.ts`, `notify.ts`, `push.ts`), as `src/api/spend.ts` does, so `queries.ts` is not a shared file in the waves — cost if wrong: hooks found in two places.

**Generated files.** Ruling R54: `web-ui/openapi.json` and `src/api/schema.d.ts` are regenerated (`uv run switchboard openapi --out web-ui/openapi.json` from `switchboard/`, then `pnpm gen:api`), never hand-merged. A task that merges after another API task rebases and regenerates them. This is the one exception to "no two tasks in a wave edit one file" — cost if wrong: one regeneration per merge.

**Words.** New operator text goes into `src/COPY.md` in T9: Inbox, Runs, Activity, Request changes, Allow once, More options, Outside the plan, Near cap, Over cap, the monitor's phrases, and "Notify this device".

**Docs.** `HOW-IT-WORKS.md` gets the Changes page, the monitor and web push. `docs/components.md` gets `PermissionPrompt`, `SpendBar`, `PlanGateBar` and `DiffView`. The followups README marks 086 built.

## Needs the operator (defaults in force until they answer)

1. **Chat moves into More on the phone (R25).** Default: as the item says. Undo: put Chat back in the bar in place of Activity, a one-line change to the `Tab` table.
2. **"Runs" replaces "Agents" in the nav and the page heading (R29).** Default: "Runs". Undo: a relabel.
3. **Web push reverses M2b's "no Web Push" (R36).** Default: built, off unless the operator adds `push:` and the VAPID key. Undo: delete the T8 files. Nothing else depends on them.
4. **Telegram's Always behind More and the Merge button (R35, R31)** stay off until the operator turns them on.
