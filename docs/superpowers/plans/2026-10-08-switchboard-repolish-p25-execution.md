# Switchboard repolish, Phases 2-5: execution record

Companion to the [repolish design](../specs/2026-10-08-switchboard-repolish-design.md) (Part III; its
"As built" section lists what differs), the [Phases 2-5 plan](2026-10-08-switchboard-repolish-p25.md) and the
[Phases 0-1 execution record](2026-10-08-switchboard-repolish-p01-execution.md). The plan says what was
intended; this record says what was built, where it deviates and why, what the reviews found, and what is
still open. Where the plan and the code differ, the code is what is described here.

Phases 2-5 are Tasks 14-27: the Inbox server and page, Agents' Up next and Done today, the crew row,
notices, action cards, the working indicator, Settings in six pages with plain-word cards, permission
presets, task origin with draft cards and templates, the command palette and keyboard map, the second
browser flow and these docs.

## Method

- **Same PR, same method.** One PR (#49) on `switchboard-repolish-spec`. Each task ran in its own worktree
  cut from `main` (merging the integration branch first), got an implementer, a review of the net range
  against integration, and fix rounds until clean, and was merged by the controller with a merge commit.
  See the Phases 0-1 record for the method in full.
- **Early starts.** Tasks 17 and 19 started before Task 5 merged and merged its branch for `roleName`
  (C12). Task 14 and Task 18 (pure backend) started in wave 1 next to Phase 0-1 work.
- **Controller gates.** The controller ran the full suites on integration between waves: pytest, ruff,
  `pnpm check` and the Playwright flows. Three gate failures became their own tasks: m4 chat scroll (C21),
  m4b and m5 (C28), and the stale artifacts (C33).
- **Debug agents.** Two failures were handed to a dedicated debug agent with a fix and a review
  (C21, C28), instead of to a feature task.

## Controller rulings

Continues the [Phases 0-1 table](2026-10-08-switchboard-repolish-p01-execution.md#controller-rulings), which
holds C1-C13, C22 and C29-C31.

| # | Ruling | Cost if wrong |
| --- | --- | --- |
| C14 | `ActiveRunOut` gains a heartbeat (`minutes_since_output`, served on `/api/overview`) in Task 16, so Agents rows and crew rings can show "Quiet for N min". Both reviews had found "quiet" unreachable. | One extra field per run in the overview. |
| C15 | The Task 3 regression `test_manual_task_detail_has_null_delivery` (key set lacks `short_title`) is fixed by the Task 19 agent as a separate commit, `51b1338`. | None. |
| C16 | "Start now" is dropped from the queue menu: `POST /tasks/{id}/queue` only starts drafts, so it would always 409. | One menu item missing; the follow-up is a server "start queued task now". |
| C17 | Task 6 regression: two "New task" `h2`s on `/tasks/new` broke m2b's strict locator. The Task 16 agent drops `NewTask`'s own `h2` inside the sheet, as a separate follow-up commit (`644b586`). | None. |
| C18 | The New task sheet opens full height on phones, with no snap points: the snap transform made controls unstable (m4b) and the Task 6 review doubted snap points with the iOS keyboard. | Loses the half-height peek; a follow-up can bring it back. |
| C19 | The orchestrator's tool lines in "Working... n steps" use a fixed plain-sentence map with no ids or arguments (copy rule 5). | Less detail in the expanded list. |
| C20 | "No Markdown" stays (Telegram is plain text). The TL;DR rule is: summary sentence(s) first, then short paragraphs, no headings. | Longer replies lack headings. |
| C21 | A debug agent (systematic-debugging) reproduces and fixes the intermittent m4 chat-scroll failure on integration. | One extra agent. |
| C23 | The preset sentence wins: "Edit freely" drops `bash_read` (least privilege, R13 wording), although the plan's summary implied read-only commands. | Read-only commands ask under that preset. |
| C24 | Task 15's agent fixes Task 14's `inbox.py` titles and detail (it holds the context; Task 14 had merged). | None. |
| C25 | The `telegram` origin value is reserved and unused: Telegram goes through the orchestrator, so its tasks read `orchestrator`. | None. |
| C26 | Draft Edit creates a new task and cancels the old draft (the brief's fallback; there is no update endpoint). | The draft's history is split across two task ids. |
| C27 | The Linear origin row is skipped in `rp_origin` (`RPWorld` has no Linear fake); `test_m4l_intake` asserts `origin == "linear"` instead. | The Linear origin is not in the artifact. |
| C28 | A debug agent fixes the m4b ("reviewing" text) and m5 (Settings phone overflow 103px) failures on integration; both predated Task 15 and blocked the browser gate. | One extra agent. |
| C32 | Task 7's agent updates `test_message_events_carry_no_text` to allow the `kind` key (not text), as a separate commit (`f65ff8b`): Task 18 made `message.recorded` carry `kind`. | None. |
| C33 | A polish wave on the same agent as Tasks 12 and 26, before the final review: screenshots to `web-ui/screenshots/rp` (git-ignored), every tap target at least 44px, an empty notifications column, the oversized checkbox and radio (Task 1's global rule), the phone Settings list, the crew note following status, Inbox title wrap, and regenerated m4b, m5 and rp artifacts. | One more agent round. |

## Tasks

### Task 14: Inbox items on the server

- **Commits.** `bd63d10` feat, `0205633` fix 1; merged `6ed5602`.
- **Built.** `sb/inbox.py` (`InboxItem`, `inbox_items`, `needs_you_count`, `snooze`, `clear`, `restore`;
  snooze caps at 7 days), `sb/web/inbox_api.py` (`GET /api/inbox/items?cleared=`, `POST
  /api/inbox/items/{key}/snooze|clear|restore`), `OverviewOut.needs_you`, `sb/status.py:role_name`,
  events `inbox.snoozed|cleared|restored`. The `rp_inbox` scenario and artifact.
- **Deviations.** The brief's `choice` question kind does not exist (`decision`); a run holds one pending
  question, so the test's question sits on a separate manual run; a failed run with a pending or answered
  failure question is not shown as a separate "stuck" row; a stuck item from a run has `primary: None`;
  item `at` for a question is the later of its creation and its run's last activity, so the agent speaking
  ends a snooze.
- **Review.** Spec failed: routine orchestrator questions appeared in Needs you; a clear was permanent per
  key. Fix round 1 (five items): routine questions excluded until escalated; a clear ends on newer
  activity; per-source fault isolation; the latest rate-limit event wins; a workflow role of None handled.
- **Deferred minors.** Per-poll query cost; raw SQL beside the `Core` readers.

### Task 15: the one Inbox page

- **Commits.** `4ea28d2` feat, `377b61c` merge, `b608baf` fix 1; merged `0f3665e`.
- **Built.** `pages/Inbox.tsx` (Needs you, Ready to review, Heads up; swipe right opens, left opens the
  menu; keys `j k Enter e h u`; snooze 1 hour, this evening, tomorrow; Clear only for deliveries, stack
  reviews, finished and paused; toasts with Undo through `sonner` 2.0.8; a "Cleared items" filter; a zero
  state), `lib/useSwipe.ts`, `useInboxItems` and `useInboxAction`, the badge on `overview.needs_you`
  and `document.title`. The old `components/Inbox.tsx` is removed; the old flows were repointed.
- **Deviations.** `useSwipe` reads callbacks through a ref, resets on `pointercancel` and swallows the click
  that ends a swipe. The `InboxGroups.test.tsx` cases were ported one by one (a table is in the task report).
  The PR link moved off list rows to the task page. m4, m5, m4l and m4r artifacts regenerated.
- **Review.** Spec passed. Important: vague workflow titles and lost PR draft and stack-finding detail
  (`inbox.py`, C24); `.inbox-title` under 44px; m2b and m4b artifacts not regenerated. Fix round 1 fixed all
  four; m2b, m4, m4r and m4l pass.
- **Deferred minors.** `useSwipe` has no pointer capture for the mouse; the `Questions` component is
  unrouted but kept because tests import it.

### Task 16: Agents, Up next and Done today

- **Commits.** `47807b9` feat, `756a03b` (C16), `644b586` (C17), `1571613` (C18), `9d426e0` (m2b closes the
  sheet first); merged `c7df9ae`.
- **Built.** Queue reorder by handle (long-press on phones) and a row menu, "Done today", and `quiet`
  minutes from the new overview heartbeat (C14).
- **Deviations.** C14, C16, C17, C18. m2b passes; m4 failed on the chat scroll (C21) and m4b at first on
  a "reviewing" text (C28).
- **Review.** Clean after the pre-review fixes.
- **Deferred minors.** The handle is not keyboard-operable; native drag versus long-press may cancel;
  `swallowClick` can stick; the row menu does not close on outside click or Escape; `run_heartbeat` runs
  per open run per overview poll; "Done today" rows show role only.

### Task 17: the crew row and crew panel

- **Commits.** `0e43f75`; merged `0da6df8` after Task 5 (CSS union; `pnpm check` 63 files, 616 tests).
- **Built.** `components/CrewRow.tsx` (`crewOrder`, `noteOf`, `revealQuestion`): avatars with rings and a
  one-line note on phones, a crew panel on desktop. The old `ChatAgents` drawer and panel files are deleted;
  `sortAgents` is kept for the Agents page.
- **Review.** Spec passed, approved. Merge order mattered (C12).
- **Deferred minors.** `agents-panel.css` is orphaned; `readCollapsed` and `sb.crewCollapsed` are duplicated
  in ChatPage; the Chat `headerExtra` prop is dead; two old tests were not ported (needs-you nav fallback,
  live note change); `CrewRow` ignores load and error state; confirm the avatar `data-role` ids.

### Task 18: notices as their own message kind

- **Commits.** `272dcfd`; merged `79f4649` (`rp_harness` imports and CSS union).
- **Built.** Migration 12 (`messages.kind TEXT`, null means chat), `Message.kind`, `MessageOut.kind`,
  `send_notice` in `app.py` (Telegram when on, else a `web` row), `TelegramChannel.send_to_user(text,
  kind=None)`, `NoticePill`, the `rp_notices` scenario with `RPNoticeWorld`. `message.recorded` events carry
  `kind` (C32).
- **Deviations.** The migration pin tests assert `MIGRATIONS[-1][0]`, with a "(deliberate)" note. `ago()`
  and `NamedIcon` stand in for the brief's names. Full `tests/e2e` on the task branch: 179 passed.
- **Review.** Clean.
- **Deferred minors.** `test_this_build_refuses_a_version_11_database` is misnamed; the `NoticePill` time is
  static; `Chat.tsx` keeps a separate notices Map. "PR opened", stall and Linear core-to-user rows still
  render as orchestrator bubbles (kind None); Task 19's delivery cards cover "PR opened".

### Task 19: one action-card frame

- **Commits.** `22e1530` feat (after merging Task 5, `95e3d44`), `11ec003` fix, `51b1338` (C15); merged
  `0edfdf6`.
- **Built.** `components/ActionCard.tsx` (spec section 13.3 props, at most three choices, a collapsed
  one-line state "{text} - {time}", `deliveryCards`), `ApprovalCard` rendered through it, `ChatQuestionCard`
  in `QuestionCard.tsx`, delivery cards in the chat (Review, Open PR, Ask for changes), `DeliveredOut.short_title`
  and `DeliveredOut.task_status`.
- **Deviations.** Code won: `closed` comes from a new `task_status` on `DeliveredOut` (the overview's queue
  holds no done tasks); `ActionCardProps` has one extra optional field, `shortcut`, so the shipped keycap
  test stays; the avatar initial is CSS content; the `Key` helper is removed. Because Core closes a delivered
  task as done at PR open, a done task keeps its delivery card live.
- **Review.** Clean after the PR-opened row was moved onto the card.
- **Deferred minors.** Stale "done or cancelled reads Closed" comments; delivery cards never collapse after
  a merge or close; "deny with reason" is unreachable from chat (a two-choice approval has no More...); an
  unknown kind shows the raw kind as its title; question and delivery cards have an empty avatar; composer
  focus by aria-label lookup; choices keyed by label; no "Reply..." choice (the spec is silent).

### Task 20: working indicator and the TL;DR rule

- **Commits.** `c2fdf16` feat, `e7c47ac` (C19, C20), `accc3fb` fix 1, `5c53508` fix 2; merged `59f79a1`
  (CSS union).
- **Built.** `WorkingIndicator` (typing, "Working... n steps", "Worked for" line), orchestrator prompt rule
  for summary-first replies.
- **Deviations.** C19, C20. A "latest 500 live events" failure passed 3 of 3 in isolation (a load flake).
- **Review.** Important: the indicator stuck on "working" forever after a missed event (the 60 s clear was
  removed). Fix round 1 added a safety exit and turn-scoped events, but the re-review found a new clock-skew
  breakage (server timestamps against the browser clock). Fix round 2 anchored on server event ids and
  `created_at`. Clean after two rounds.
- **Deferred minors.** Before the operator's own copy is in the list, any unseen orchestrator reply ends the
  turn (small window; 60 s fallback); a Telegram-sent operator message moves the "Worked for" line.

### Task 21: Settings layout and routes

- **Commits.** `9c6f8f5` feat, `1c8d34b` fix 1, `e8bd726` merge, `0e73a3e`; merged `7f7b285`.
- **Built.** Settings in six pages (General, Connections, Repositories, Agents & personas, Permissions, Advanced), a
  grouped list on phones and a sub-nav on desktop; `/settings/*` routes.
- **Review.** Spec passed. Important: the placement test proved nothing, and m2b's overflow coverage was lost
  on Agents and Repositories. Fix round 1 repaired both and removed dead CSS.
- **Note.** The task report's "chat scrolls 76px" was not this task: the controller reproduced it on plain
  integration, passing intermittently (C21).
- **Deferred minor.** `/settings/general/x` shows Not found with General highlighted.

### Task 22: Connection, repository and account cards in plain words

- **Commits.** `f21de11` feat, `78ec234` fix 1; merged `d37c58e` (the grants mock kept from Task 23; CSS
  union; `pnpm check` 72 files, 716 tests).
- **Built.** Cards for connections, repositories and accounts with usage meters (`UsageMeter`), plain health
  copy, and a Linear command disclosure.
- **Review.** Spec passed. Important: the m2b artifact's `run_status` and `worker` regenerated as empty
  strings (stale selectors against Task 11's run page) with a duplicate files line; a raw Linear CLI command
  in primary text. Fix round 1 fixed these, plus health copy, orphan CSS and the `account_row` selector.
- **Deferred minor.** `account_row` no longer records the fix line. A vitest unhandled error from a
  `PermissionGrants` mock was resolved in the merge.

### Task 23: permission presets over grants

- **Commits.** `97455d7` feat, `8576e04` fix 1; merged `9e0d01a`.
- **Built.** `lib/presets.ts`, `PresetPicker`, `GrantChips` (kinds in words, "{n} min left"), one picker per
  repo above the old grants under "Customize by role"; the `repolish_presets` scenario and artifact.
- **Deviations.** `RepoOut` has no `yolo` field, so yolo is read from an active grant with `source: "config"`
  (`yolo:<alias>`). An all-repo grant (`repo: "*"`) makes a repo "Custom". Presets never revoke all-repo or
  config grants. Re-selecting a duration re-applies the preset.
- **Review.** Spec passed; the risks (revoke order, yolo, expiry) passed. Important (plan-mandated): "Edit
  freely" granted `bash_read` while saying commands still ask. Settled by C23. Fix round 1 also revoked
  regardless of expiry, a 44px select, a pill token and a disabled "Custom" duration. That a `bash` grant covers
  `bash_read` was verified at `policy.py:538,577-582`.
- **Deferred minor.** The presets E2E replicates the calls in Python instead of driving the picker (Task
  26's browser flow covers the UI).

### Task 24: task origin, draft cards and templates

- **Commits.** `09e9c63` feat, `b864e23` fix 1 (merge `7da6f03`); merged `77c60dd` (NewTaskSheet kept the
  C28 route effect plus `open(prefill)`; `pnpm check` 76 files, 763 tests).
- **Built.** `Core.create_task(origin=)`, `task.created` carries `origin`, `Core.task_origins`,
  `TaskOut.origin` (`dashboard`, `orchestrator`, `workflow`, `linear`); `lib/templates.ts` and template chips
  in New task; `TaskDraftCard` (Start, Edit, Later) from orchestrator drafts; the `rp_origin` scenario.
- **Deviations.** `Task.origin` is filled in `get_task` and `list_tasks` from one query instead of at each
  `TaskOut` site. C25, C26, C27. No clean RED was captured for the backend. Template chips use
  `.template-chip` because `.chip` exists.
- **Review.** Spec passed. Important: the key-set test failed on `origin`; Edit could cancel a task that had
  already started (a stale `draftId`). Fix round 1: Edit re-reads and cancels only a still-draft original,
  `task_origins` chunks at 500 ids, Later stores its press time. The agent's own full non-e2e pytest showed
  1 failed and 6677 passed (the `kind` test, C32).
- **Deferred minors.** The route-change close (C28) bypasses the dismiss path that drops `draftId`; the old
  `sb.draftLater` marks were lost once.

### Task 25: command palette and keyboard map

- **Commits.** `26196fd` feat, `6306270` fix 1; merged `43a954b`.
- **Built.** `CommandPalette` on `cmdk` 1.1.1, `KeyboardMap` ("?"), one hotkey registry that both read; the
  palette never stops, pauses or grants (tested).
- **Review.** Spec passed with gaps. Important: palette items and input under 44px; queued tasks missing
  (spec section 15.1); registry labels with no-op handlers (drift risk). Fix round 1 also keyed the map by
  id, added phone-button and ended-run tests, and ran `pnpm build`; hotkeys now bind through the registry.
- **Deferred minors.** A handler key without a label would not bind (all current keys are labelled); chat
  composer keys beyond `a` and `d`.

### Task 26: the browser flow for Phases 2-5

- **Commits.** `2b5ea33` (with Task 12's `b95a9c1`, same agent and flow file).
- **Built.** `rp_server.py` controls (`POST /_test/inbox_world`: an approval, a question, a failed run, a
  delivery, a rejected rate limit, a notice with a canary and an orchestrator draft) and the second test in
  `web-ui/e2e/rp.spec.ts`. `e2e:rp` 4 of 4; no horizontal scroll; no canary leak; redaction restored; the old
  flows `e2e`, `m4`, `m4l`, `m4r` pass.
- **Findings at the gate.** Tap targets failed (51 elements on a phone, 52 on desktop); screenshots were wiped
  by a later m2b run (`test-results` at the root); m4b and m5 artifacts were stale (intended title changes).
  Settled by C33.

### Fixes outside a task

- **C21: phone chat scroll** (`3906d07`, fix `7d6b344`; merged `6612ca3`). Root cause: the phone `CrewRow`
  (100px) was not subtracted from `.chat`'s fixed height, so when the overview already listed agents the
  document grew by 76px (the intermittence). The banner was ruled out with logs. Fix: `.chat-page` is a flex
  column on phones. The review found the first fix still ignored the 37px connection banner; round 1 switched
  to a flex shell and added a banner-and-crew check to m4. `ChatPageFit.test.tsx` pins the stylesheet contract.
- **C28: m4b and m5** (`1423c16`, `25f3255`; merged `717fb46`). m5 was a spec race (measured before the phone
  layout); m4b was a Task 6 regression (the sheet stayed open after `StackRequestForm` navigated), fixed in
  `NewTaskSheet`. Deferred minor: no unit test for close-on-route-leave (m4b covers it).

### Task 27: docs

This record, the spec's "As built", the README dashboard section, the CHANGELOG and `HOW-IT-WORKS.md`.
`pending_questions` on the overview stays for older clients; `needs_you` drives the badge.

## Final counts

- Vitest: 76 files, 763 tests (`pnpm check`, includes `tsc`) at the Task 24 merge; later merges added the
  copy-pass tests.
- Python gate on integration (01:20, tree moved mid-run): 6859 passed, 2 failed. Both were resolved: the
  message-events test by C32 (`88d9164`), and the OpenAPI schema test passed at `88d9164` (the failure was a
  mid-run merge state). `uv run ruff check .` clean.
- Browser flows: `e2e`, `m4`, `m4l`, `m4r`, `rp` pass; `m4b` and `m5` pass on regenerated artifacts after C33.
- Migration: 12 (`messages.kind`), the only schema change in the repolish.

## Open items

- All "Deferred minors" above go to the final review triage.
- The polish wave (C33) lands after this record was drafted; the commit list in the spec's "As built" names
  what it changed.
- Server "start queued task now" (C16), and a half-height sheet on phones (C18).
- A `telegram` origin value is reserved but unused (C25).
- Remove at cleanup: `ActivityFeed.tsx`, `agents-panel.css`, the unrouted `Questions` component.
- The live checklists the operator keeps for real devices (iOS keyboard, long-press drag) are not part of this build.


## Final review, fix wave and gate (added at close)

- **Final review:** three Opus reviewers by area (backend; frontend core; settings, e2e, docs) over `309364c..f902ca4`.
  - **Critical B-C1:** the "g a" chord on Chat allowed the newest pending permission.
  - **Important:** keys firing behind modals; a notice ending the working turn; the 24px toast Undo; `/api/overview` rebuilding the whole inbox on every poll; three README errors.
- **One fix wave** (`7954f39..ffc53c1`, 18 commits) fixed every Critical, Important, pre-merge minor and safe delete, including:
  - a single guarded hotkey path, with `QuestionCard` moved onto the registry;
  - redaction in `steps.clean()`;
  - the Telegram approval heads without run ids;
  - a narrow needs-you count.
- **Re-review:** Opus, all items addressed, no new breakage.
- **Operator change merged into the PR** (`b3cb515`): Settings is one tab bar at every width; General became Access; `/settings` opens Agents & personas. The `rp_browser` artifact was regenerated for it (`e8c260a`).
- **Final gate on `e8c260a`:**
  - Python E2E: 185 passed. Python unit (fix wave): 6679 passed.
  - ruff: clean.
  - Vitest: 776 passed.
  - Playwright: `e2e:rp`, `e2e`, `e2e:m4`, `e2e:m4l`, `e2e:m4b`, `e2e:m4r`, `e2e:m5` all pass.
  - Tap-target failures: 0 on phone and desktop.
- **Deferred, still open:**
  - Done-today rows show only the role;
  - crew quiet wording differs from Agents;
  - Enter on a `<summary>` opens the item;
  - parallel tool calls can end a snooze early;
  - `messages.kind` is not an enum;
  - the toast Undo size is only checked by a stylesheet test;
  - `lib/format.ts` `ago` is dead code;
  - "Start now" for queued tasks needs a server change (C16);
  - `test_m4r_long_command` flaked once.
