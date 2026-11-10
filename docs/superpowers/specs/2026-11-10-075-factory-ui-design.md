# 075: small Factory UI items

Date: 2026-11-10. Status: built on top straight away (operator rule: no
approval round). Source: [followups 075](../followups/README.md#075--small-factory-ui-items).

075 lists four S items taken from the control-center Factory. This spec says
what each one means in Switchboard, what is built and what is left out.

## (a) A reload bar when a newer web build is deployed

**Today.** The service worker takes over a new build at once (`skipWaiting`,
`clientsClaim`), but an open page keeps running the old bundle until the next
navigation. On a phone the installed app can stay open for days. Nothing
says it is out of date.

**Change.**
- `vite build` gives every build an id and writes `dist/version.json`
  (`{"build": "<id>"}`). The same id is compiled into the bundle as
  `__BUILD_ID__`. `vite` (dev) and vitest use the id `dev`.
- The app shell reads `/app/version.json` (`cache: "no-store"`) every 5
  minutes and when the tab becomes visible again. When the served id differs
  from its own, it shows one bar: "A newer version of Switchboard is ready."
  with a **Reload** button. A failed read shows nothing. A `dev` page never
  checks.
- **Reload loads the new build the first time** (`reloadToNewBuild`). The
  installed service worker answers the navigation from its precache, so a
  plain `location.reload()` while the new worker is still installing would
  load the old shell again. Reload first calls `registration.update()`. When
  a new worker is installing or waiting, it posts `SKIP_WAITING` (harmless:
  the build's `sw.js` already skips waiting on install) and waits for
  `controllerchange` (`clientsClaim`), at most 10 s, and only then reloads.
  With no worker, no update found or a failed check, it reloads at once. The
  button reads "Reloading…" and is disabled meanwhile.
- The daemon needs no change. `dashboard.py` already serves every file
  outside `assets/` with `Cache-Control: no-cache`, and the service worker
  precaches only `js, css, html, png, webmanifest`, so `version.json` always
  comes from the network.
- `scripts/check-sw.mjs` also checks that `dist/version.json` exists and that
  its id is in the built bundle.

## (b) Telegram only when the operator must act

**Today.** The attention gate (`attention.py`, HOW-IT-WORKS 5b) already
sends Telegram only Interrupts. Two interrupt kinds are news, not a call to
act: `pr.merged` (sent silently) and `prwatch.closed` (a PR closed without a
merge).

**Change.** Both move to `UNREAD_KINDS`. They stay in the app: the task's
Feed line and its unread dot. The phone stays quiet, and they stop counting
as interrupts per day. They are still `CLOSE_EXEMPT` / `DONE_EXEMPT`, so a
finished task keeps them as unread news instead of dropping them.
The PR watcher's PR-ended path (`prwatch/poller.py`) closed every item of
the task (`close_for_task_tx`) after it recorded the notice, in the same
transaction. That was fine for an unsent interrupt, which the close skips,
but it would close the new unread item at once. The notice is now recorded
after the close, in the same transaction, so it stays the task's unread news
until the operator opens the task (`POST /api/tasks/{id}/ack`).

**Kept as pushes, and why.** Questions, approvals, grants, proposals and
`pr.ready` / `review.ready` all need a decision or a merge. `chat.reply`
answers the operator's own message. The task-less notices (`core.notice`,
`advice.change`, `config_error`, `repo.git_config_warned`) stay pushes too:
an unread item needs a task to sit on (the Feed and the dot are per task), so
moving them would hide them from the app as well. `task.stopped`,
`stall.second` and `crash.second` come with a question the operator must
answer.

`SILENT_KINDS` (only `pr.merged`) is left in place. It no longer matters for
new items, but it keeps old `pr.merged` interrupt rows readable.

## (c) Questions grouped by topic, with deadlines and auto-answers: left out

Switchboard keeps one open question per task (the engine's
one-pending-question rule, `compose/questions.ONE_OPEN`). The Home board shows
one card per task, and Telegram already batches a task's permission questions
into one message. So there is nothing to group by topic in the app.
Deadlines with auto-answers would need new durable state (a deadline and a
default answer per question), a tick sweep with recovery, and Core answering
in the operator's name. That is M or more, and a risk call about
autonomy. **Follow-up:** "075c question deadlines and auto-answers" in
followups 075.

## (d) Every server button shows that it works

**Today.** Most mutation buttons already disable themselves while pending.
Two shared places do not:
- `DecisionCard` choices (approval, question and connector cards) look the
  same while the answer is in flight. `ApprovalCard` and `QuestionCard` drop
  a second tap in code, but nothing shows it. `ConnectorApprovalCards` does
  not even drop it, so a double tap sends twice.
- The task card's primary button (`TaskCard` `Primary`: Stop, Deny push,
  Dismiss…) shows no pending state.

**Change.**
- `DecisionCard` takes `busy`. While it is set, every choice and the compact
  row's action are disabled, the choices carry `aria-busy`, and a polite
  status reads "Sending…". The resolved line, once the refetch shows the
  answer, is "done"; each caller already shows the error. `ApprovalCard`,
  `ChatQuestionCard` and `ConnectorApprovalCards` pass their own
  busy (`isPending || isSuccess`, matching their existing guard).
- `TaskCard`: while its mutation runs, the primary button is disabled with
  `aria-busy` and reads "Working…". Stop, the one action with no message of
  its own, says "Stop sent" when it succeeds. Errors stay in the card
  (`ErrorNotice`, unchanged).

**Left out:** "slow calls run as tasks" (a server-side job model for long
calls) and a sweep of every other mutation button. **Follow-up:** "075d slow
calls as tasks" in followups 075.

## Not taken

As 075 says: the Slack freeze detector, Morning/WatchDawg error triage and
the Russian-to-English translation (jo-specific).

## Decisions

- (b) A task-less kind stays a push: unread has no home in the app without a
  task.
- (c) Left out whole (see above). The orchestrator was told on 2026-11-10.
- (a) Polling, not the event stream: the stream is per daemon, and a web
  build can change without a daemon restart.
