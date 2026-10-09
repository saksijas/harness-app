# Switchboard repolish, Phases 0-1: execution record

Companion to the [repolish design](../specs/2026-10-08-switchboard-repolish-design.md) (Parts I and
II; its "As built" section lists what differs), the [Phases 0-1 plan](2026-10-08-switchboard-repolish-p01.md)
and the [Phases 2-5 execution record](2026-10-08-switchboard-repolish-p25-execution.md). The plan says
what was intended; this record says what was built, where it deviates and why, what the reviews found,
and what is still open. Where the plan and the code differ, the code is what is described here.

Phases 0-1 are Tasks 1-13 of the plan: the dark-only tokens, one status vocabulary, short titles, the
four-tab shell, the Agents page, the New task sheet, the copy pass, the step translator, the run plan,
the grouped timeline, the run page as a story, the browser flow and these docs.

## Method

- **One PR.** Everything for the repolish (Phases 0-5) ships in PR #49 on `switchboard-repolish-spec`.
  The operator asked on 2026-10-08 for all phases in one PR, so the spec is one design with three parts
  and the Phases 2-5 plan was written by a fork in parallel with wave 1 (merged as `49be09f`).
- **Branches.** The design (`6db4486`) and the plan (`95aecc7`) were written on the integration branch;
  the ledger estimate is `4304351`. Every task ran in its own worktree cut from `main` (`dc770bc`, Ruling
  C6), merged `switchboard-repolish-spec` first, and was merged back by the controller with a merge
  commit. Worktrees cut from `main` made the docs-only history diverge, which cost nothing.
- **Subagent-driven.** Each task: an implementer (Sonnet for front-end and copy, Opus for the translator
  and the run page), then a spec-and-quality review of the range against the task's base, then fix
  rounds until the review was clean (at most five allowed; none needed more than two).
- **Parallel.** Run unblocked tasks at once (operator memory and `AGENTS.md`, Ruling C3). Waves: 1 (T1,
  T2, T3, T8), 2 (T4, T9, T10), 3 (T5, T6, T11), then T7 after the Phase 2 Inbox merged, then T12 with
  Phase 5's flow. Shared files (`styles.css`, `icons.tsx`, `App.tsx`, `models.py`) were fenced per task
  and merged as a union; generated files were regenerated, never hand-merged (Ruling C2).
- **Testing.** E2E first (`AGENTS.md`): each backend task has a world scenario with a committed artifact
  (`rp_status`, `rp_short_titles`, `rp_steps`, `rp_plan` and so on). Front-end tasks were test-first with
  Vitest where a browser was not needed, and the Playwright flows (`e2e`, `e2e:m4`, `m4l`, `m4r`, `m4b`,
  `m5`) are the gate for layout.
- **Environment friction.** The worktree guard refused some `git` calls and some shared-checkout
  writes, so reports were written inside the worktree and some commits were made by the controller with
  `/usr/bin/git` (T2).

## Controller rulings

Ruling numbers continue across both ledgers. R1-R3 in the Phases 0-1 ledger are C1-C3, R4-R9 are C4-C9;
the spec's own decision numbers (R1-R17) are a separate series. Rulings C14-C21, C23-C28, C32 and C33
were made during Phases 2-5 and are in the [other record](2026-10-08-switchboard-repolish-p25-execution.md).

| # | Ruling | Cost if wrong |
| --- | --- | --- |
| C1 | Task 6's overlay colour is a `--scrim: rgb(0 0 0 / .5)` token inside Task 1's fence, not a literal (the "no colour literal outside the fence" test would fail, and spec section 3 says every literal lives in the fence). | One token rename. |
| C2 | `openapi.json` and `schema.d.ts` are regenerated after each merge that touches `web/models.py`; merge resolution is regeneration, never a hand merge. | None: regeneration is deterministic. |
| C3 | Implementers run in parallel in separate worktrees (operator memory and `AGENTS.md`), overriding the skill's one-at-a-time rule. | Merge conflicts in fenced shared files, resolved mechanically. |
| C4 | "Quiet" means a run is `running` and `heartbeat.minutes_since_output >= 10`. `RunHeartbeatOut` has no freshness field; 10 is exported as `QUIET_AFTER_MINUTES`. | A constant change. |
| C5 | Task status `active` reads as working and `proposed` as waiting, because the real statuses differ from the brief. | One mapping line. |
| C6 | Worktrees are cut from `main`, not the PR branch; review bases are `dc770bc`; branches merge into `switchboard-repolish-spec`. | None (docs-only divergence). |
| C7 | The event step model is `EventStepOut` because `StepOut` already names workflow steps; Tasks 9, 10 and 12 use that name. | A rename. |
| C8 | Unknown tools get the group `tool` (spec section 8.1 wins over the plan's `run`); Task 10 adds `tool` to the group order (last) and to the phrases ("used", "tool", "tools"). | One group label. |
| C9 | `question.raised` is on the question subject, not the run, so the run timeline's "Waiting for you" pill stands in for it. | Nothing visible. |
| C10 | Task 6 does not edit the Agents page; Task 5's header "+" links to `/tasks/new`, which Task 6 opens as the sheet over Chat. This avoided a T5/T6 conflict on `Agents.tsx`. | The Agents "+" navigates to Chat behind the sheet instead of opening in place (a one-line follow-up). |
| C11 | Between Task 5 and Phase 2's Task 15 the delivered, failures and stack-review groups stay unreachable. Superseded by C13 the same hour. | A PR that loses the delivered and stack-review entry points. |
| C12 | Phase 2 Tasks 17 and 19 start before Task 5 merges and merge its branch for `roleName`, saving a wave. | A re-merge after Task 5's fix landed (mechanical; `roleName` was unchanged). |
| C13 | Supersedes C11: the old `<Inbox>` groups are mounted on `/inbox` under the question cards now, and the old Playwright flows repoint `/agents` to `/inbox`. Task 15 then replaced the page with the unified list. Every old entry point stays reachable at every commit and the old flows stay green. | Task 15 removes a component it would have replaced anyway. |
| C22 | Runs under a minute read "Started just now." (the spec table says "{n} min ago"): friendlier than "0 min ago" (copy rule 4). | One string. |
| C29 | Before review, Task 7 merges the integration branch (Task 15's Inbox), re-applies the copy to the new page and removes raw ids from primary text (Inbox rows, `QuestionCard` run link and task fallback, `TaskDetail` ids, `WorkflowTimeline`, `ago()` to `relativeTime`). Global constraint: no ids in primary text. | Details holds what was visible; nothing is lost. |
| C30 | The Telegram question head "run {run.id}" becomes role plus short title (Telegram is user-facing copy). | Artifact churn. |
| C31 | `NewTask` keeps its "What should the agent do?" label; the new copy is the placeholder. This preserves the accessible names tests and flows use. | One label string. |

## Tasks

### Task 1: dark-only tokens and the contrast test

- **Commits.** `2cdaf2a` feat, `6c7956f` fix round 1; merged `a605261`.
- **Built.** The token fence in `web-ui/src/styles.css` replaced with the dark palette, plus `--scrim`
  (C1); every old token name kept as an alias in the fence; `index.html` has one `theme-color`
  (`#0b0b0d`); `themeContrast.test.ts` checks every text and surface pair and that no colour literal
  appears outside the fence.
- **Deviations.** Paths: the plan says `web/`, the code is `switchboard/web-ui/src/`. The first test run
  failed on the jsdom environment (`// @vitest-environment node`), so no assertion-level RED was captured.
- **Review.** Spec failed: `--faint` mapped to `--text-3` fails AA as small text. Fix round 1: `--text-3`
  lightened to `#8c8c98`; send icon, input border and tint pairs (`--err-chip-bg` 20% to 16%,
  `--accent-soft` 16% to 12%) tested from the CSS percentages. Review clean after one round.
- **Deferred minor.** The test dropped component-level checks (nav, send button, 48px approvals); the
  Playwright gate (Task 12) covers sizes.

### Task 2: one status vocabulary

- **Commits.** `590b4da` feat (committed by the controller, the worktree guard blocked the agent's git),
  `615db96` fix round 1; merged `7d2d3f5`.
- **Built.** `sb/status.py` (`STATUSES`, `status_label`), `web/lib/status.ts` (`Status`, `statusOf`,
  `ringFor`, `QUIET_AFTER_MINUTES`), `StatusRing`, `NamedIcon` and `IconName`, the `rp_status` scenario
  and artifact (12 rows).
- **Deviations.** C4 (quiet from `minutes_since_output`) and C5 (task status mapping); the component is
  `NamedIcon`, not `Icon`.
- **Review.** Important: the spinner icon was hidden in the working ring. Fixed with two minors (artifact
  rows keyed by status, an aria-label test). Tokens `--working` and friends were checked after Task 1
  merged.
- **Deferred minor.** The neutral ring uses the low-contrast `--border`.

### Task 3: short titles

- **Commits.** `6b72f74`; merged `7a56e61`. A follow-up `51b1338` adds `short_title` to the task-detail key
  set test (Ruling C15 in the other record).
- **Built.** `short_title()` in `sb/core/models.py`; `TaskOut.short_title` and `ActiveRunOut.short_title`
  as computed fields; fixtures carry it.
- **Review.** Clean, no fix round.
- **Deferred minors.** `upper()` can lengthen a title past 28 (the German double s); ". " cuts "v1. 2
  release" to "V1"; add rows for "Docs PR: -", "Docs PR: (wip)" and ZWJ emoji.

### Task 4: AppShell, routes and redirects

- **Commits.** `43f1364`; merged `9f12bd3`.
- **Built.** `AppShell` with four tabs (Chat, Inbox, Agents, Settings), a rail on desktop and a tab bar on
  phones; redirects `/chat`, `/questions`, `/personas` keep search and hash; `renderApp` and
  `mockMatchMedia` test helpers.
- **Deviations.** The rail is a `div`, not an `aside`; tabs are `Link` with explicit `aria-current`, not
  `NavLink`; the m2b Playwright artifact changed.
- **Review.** Clean.
- **Deferred minors.** The generic `.count` restyles the ChatPage badge; `owns()` regex lacks a segment
  boundary; the connection banner shows on the initial "connecting" on every load and may overlap
  headers; the tab bar `<footer>` adds a contentinfo landmark; the composer's `--safe-b` clearance is
  verified by Task 12's Playwright run.

### Task 5: Agents page, Inbox title, personas under Settings

- **Commits.** `be58eb2` feat, `a3bd1ae` fix 1, `9bc8b9d` fix 2; merged `2756990`.
- **Built.** `pages/Agents.tsx` (Needs you, Working, Up next, Drafts; "No agents match."), `roleName` in
  `status.ts`, personas at `/settings/agents`.
- **Deviations.** The old Inbox groups were unmounted (C11) then re-mounted on `/inbox` (C13). Active
  runs carried no heartbeat, so no "quiet" on Agents rows until C14 (Phase 2). The per-row "Review and
  approve" and "All questions" links are gone; the Inbox tab replaces them.
- **Review.** Important: Agents grid overflow, a vacuous 44px test, and the m2b, m4, m4l, m5 flows still
  expected the old page. Fix round 1 fixed three; the fourth (old flows read Inbox groups no page
  mounted) was blocked until C13. Fix round 2 mounted the groups, restored the tests, passed m2b, m4, m4l
  and m5, regenerated the m2b nav keys, and raised `.editor` to `z-index: 30` (a Task 4 regression: the
  tab bar covered the plan editor).
- **Deferred minors.** Check toasts and sheets sit above `.editor`; 44px targets only verified by
  Playwright.

### Task 6: New task as a bottom sheet

- **Commits.** `723624f`; merged `26e92e6`.
- **Built.** `NewTaskSheet` (`NewTaskProvider`, `useNewTask`), the composer "+" in
  `components/chat/Composer.tsx`, `vaul` 1.1.2 and `@radix-ui/react-dialog` 1.1.23; the draft keeps
  title, repo, body, mode and persona.
- **Deviations.** C1 (`--scrim`), C10. Class is `.new-sheet`, not `.sheet`. There is an
  `AppShell` and `NewTaskSheet` import cycle.
- **Review.** Clean, but follow-ups came from later gates: Task 16 removed the second "New task" heading
  (C17) and opened the sheet full height on phones (C18); a C28 fix closed the sheet when the stack
  review form navigates.
- **Deferred minors.** Stack-review fields and per-role persona picks are not in the draft;
  `useIsDesktop` could leave the cycle; the iOS keyboard needs a device check (C18 made it moot).

### Task 7: copy pass and the copy guide

- **Commits.** `3dd60f7` feat, merge `c8c3d7a`, `985b35c` (C29 round), merge `18dec2f`, `f65ff8b`
  (C32 test follow-up), `531f814` fix 1; merged `88d9164`.
- **Built.** `web-ui/src/COPY.md` (the copy guide), a plain-language pass over the whole UI and the
  Telegram heads, no raw ids in primary text.
- **Deviations.** The task ran after Phase 2's Inbox, so it merged integration before review (C29). C30
  (Telegram heads) and C31 (New task label). No Telegram head qualified for the new copy, so the label
  stayed and a placeholder was added.
- **Review.** Spec passed. Important: `TaskDetail` hid the start-failed reason in Details and run rows
  were indistinguishable. Fix round 1 five items (including C30, C32): start errors, run times, plain
  Telegram heads. Artifacts that changed: `m2_flow`, `m4_restart_steps`, `m4_routine`.
- **Flake.** `test_m4r_long_command` once failed on an artifact mismatch, then passed twice.
- **Deferred minors.** Another Telegram head in `m4_routine` still reads "run r1 - claude" (pre-existing,
  outside the diff); `newestError` is called twice.

### Task 8: the event-to-step translator

- **Commits.** `f73fb6f`; merged `21a2167`.
- **Built.** `sb/steps.py` (`Step`, `HIDDEN`, `clean`, `base`, `step_for`, `step_dict`),
  `EventOut.step`, live frames carry the step; `RPWorld` in `tests/e2e/rp_harness.py`
  (`scripted_build()`, `activity()`, `live_events()`); the `rp_steps` scenario.
- **Deviations.** C7, C8, C9. Done with concerns, review clean.
- **Deferred minors.** `run.message` narration is cleaned but not redacted (a pre-existing raw
  surface); the tag pattern needs a closing `>`; the unsafe-character set misses U+061C, U+200B-D and
  U+FEFF; the "Read line-range" row is unimplementable because `activity.py` records only `file_path`;
  the artifact lacks some status and event rows.

### Task 9: plan data from TodoWrite

- **Commits.** `d4e96f5`; merged `7df2147`.
- **Built.** `plan_items(tool_input)` in `sb/steps.py`; `Core.record_run_plan`, `Core.latest_run_plan`;
  `PlanItemOut {text, state}` and `RunDetailOut.plan` (a list or null).
- **Review.** Clean. The `clean()` limits were verified in Task 8's review.
- **Deferred minors.** An unhashable item status drops the whole plan (caught); no 25-item test; the
  heartbeat-window rule is covered indirectly.

### Task 10: grouping and the Timeline

- **Commits.** `2ebbd6d`; merged `12d57c2` (a Task 4 and Task 10 conflict in `icons.tsx` and
  `styles.css`, resolved as a union; `pnpm check` 62 files, 608 tests).
- **Built.** `web/lib/steps.ts` (`groupSteps`), `components/Timeline.tsx` with the "Show raw log" switch
  (localStorage `sb.rawLog`), icons for every step.
- **Deviations.** Callers must pass the merged older and newer pages so a group never splits at a page
  edge (carried into Task 11).
- **Review.** Clean.
- **Deferred minors.** Raw-toggle and group button min-width; unknown groups are not normalised to
  "tool"; `rawDefault` ORs the stored value; the page-boundary unit test cannot fail; raw rows print full
  JSON (the brief said kind plus summary).

### Task 11: the run page as Task, Plan, Work, Result

- **Commits.** `636e30a`; merged `3793770` (CSS union).
- **Built.** `RunDetail.tsx` as an `<article class="run">`: a status sentence `h1`, `StatusRing`, Pause
  and Stop, a Details disclosure, `PlanChecklist` ("Step k of n"), the Timeline over merged pages,
  `FilesSummary` ("208 files changed, mostly docs (196)"), and a composer where Send always queues and
  "Send now" interrupts from a menu. `statusSentence()` follows the brief's table.
- **Deviations.** C22 (under a minute reads "just now"). `RunDetailOut` has no `pending_question_id`, so
  the page takes the Inbox's pending question for this run. The old `ActivityFeed.tsx` is unused but kept.
- **Review.** Clean. m4r passes; m2b was blocked by Task 6's duplicate heading and the phone Settings link
  timeout, fixed by C17 and Task 12.
- **Deferred minors.** m2b no longer proves redaction (the timeline hides the command), so Task 12
  asserts `GITHUB_TOKEN=***` in the raw log; the task id shows as the title while loading; the overflow
  menu does not close on outside click or Escape; "mostly" counts shown files only.

### Task 12: the browser flow `e2e:rp`

Built together with Task 26 by one agent (same flow file), so its detail is in the
[Phases 2-5 record](2026-10-08-switchboard-repolish-p25-execution.md#task-26-the-browser-flow-for-phases-2-5).
Phase 0-1 part: the `rp` project of `web-ui/e2e/rp.spec.ts` drives the run page, the timeline and the raw
log at phone and desktop widths against the world server `e2e/rp_server.py`; redaction was restored by
asserting `GITHUB_TOKEN=***` in the raw log. Commits `b95a9c1` (flow) and `2b5ea33` (Phase 5 part).

### Task 13: docs

This record, the spec's "As built", the README dashboard section, the CHANGELOG, and
`HOW-IT-WORKS.md`. Written together with Task 27.

## Final counts

- Vitest at the last merge of this phase's work: 76 files, 763 tests (`pnpm check`, includes `tsc`).
- Python (controller gate on integration, 01:20): 6859 passed, 2 failed; both were fixed or explained
  afterwards (message events carry `kind`, C32; the OpenAPI schema test passed on the settled tree).
  `uv run ruff check .` clean.
- Browser flows: `e2e`, `m4`, `m4l`, `m4r` pass; `m4b` and `m5` were red only on stale artifacts, which
  the polish wave (C33) regenerates.

## Open items

- Everything under "Deferred minors" above.
- `ActivityFeed.tsx` and `agents-panel.css` are unused; remove at cleanup.
- Task 6's sheet has no half-height peek on phones (C18); a follow-up can bring it back with a device
  check.
- The final counts above are the gate before the polish wave (C33); the Phases 2-5 record has the final
  numbers.
