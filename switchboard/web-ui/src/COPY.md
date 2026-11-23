# Switchboard copy guide

<!-- 083 T2 -->Visual and component rules are in [`../DESIGN.md`](../DESIGN.md); this file is wording only.<!-- end 083 T2 -->

Every visible string follows these rules. Statuses come from one vocabulary
(`lib/status.ts` and `sb/status.py`), identical on every surface.

## Rules

1. Lead with what's happening and what (if anything) you need to do. Polaris: explain what's wrong and what to do.
2. Sentence case, contractions, active voice (Mailchimp).
3. Agents are named by role/persona ("Builder"), and accounts and model IDs are subtext.
4. Relative time ("4 min ago"); absolute on hover/long-press.
5. No internal identifiers in primary text (run ids, event names, absolute paths). Put them in "Details."
6. Never blame the user, and no exclamation marks in errors. Personality is fine in empty states, never in errors (Polaris: errors "are not the place for hyperbole").
7. Status labels come from one fixed vocabulary (below), identical on every surface.

## Status vocabulary

| Status | Comes from | Label | Ring (tone + icon) |
|---|---|---|---|
| `up_next` | task `queued` | Up next | neutral outline, clock |
| `starting` | run `starting` | Starting… | working, pulsing, dots |
| `working` | run `running`, heartbeat current | Working | working, spinning, spinner |
| `waiting` | run `idle` (its turn is over, waiting on the orchestrator) | Waiting | neutral, pause |
| `needs_you` | run `waiting`, or an open question or approval on the run | Needs you | attention, hand |
| `stuck` | run `failed`, or task start failed | Stuck | danger, alert |
| `ready` | task delivered, PR open | Ready to review | success, eye |
| `done` | run `done`/`stopped` with nothing to review, or PR merged/closed | Done | success, check |
| `quiet` | run `running`, heartbeat `stale` | Quiet for {n} min | attention, dim, moon |
| `failed` | a task whose step failed (`stage.reason` `error`), or its PR's checks fail (P2e Task 3) | Failed | danger, x |
| `draft` | a task not started (P2e Task 3) | Draft | neutral, edit |
| `cancelled` | a cancelled task, or a PR closed without merging (P2e Task 3) | Cancelled | neutral, x |

**Tasks (P2e Task 3).** `statusOfTask(task)` reads `TaskOut.stage.reason` (sb/web/task_stage.py) and gives one pill in strict priority: needs you > stuck > failed > working > waiting (capacity, then Up next) > draft > ready > done > cancelled. `rollUp(pills)` picks the worst. `sentenceOfTask(task)` is the one status sentence ("Waiting for you to approve the plan.", "Builder is fixing review notes (round 2 of 3)."). `<StatusPill>` shows any of them; `<StageStepper>` shows the pipeline.

A colour never carries a status alone: every ring has an icon, and the label is always text or `aria-label`.

## Helpers

- `roleName(role)` (`lib/status.ts`): "Builder", "Planner", ... for a run's role.
- `statusLabel(status, minutes)` (`lib/status.ts`): the table above.
- `relativeTime(iso, now)` (`lib/chatTime.ts`): "just now", "4 min ago", "2 h ago", "Mon", "28 Sep". Put `fullStamp(iso)` in the `title`.
- `<SnapshotStatus>` (`components/SnapshotStatus.tsx`, 083 S2): a page read from a server snapshot says "As of 3 min ago · Refresh" (the age from `relativeTime`, `fullStamp` in the `title`), and "Refreshing…" while a refresh runs. A failed refresh says "Couldn't refresh: <reason>. Retry" (after the age when there is one), also when the snapshot was never filled.
- `short_title` (`sb/core/models.py`, `TaskOut.short_title`): the card title; the detail page keeps the full text.

## The PR row (P2e Task 4)

`components/PrRow.tsx` says a pull request's state in one word with a glyph: "Open", "Draft", "Merged", "Closed", "Watching paused". Its checks are counts: "3 of 3 passed", "1 failing", "1 of 3 passed, the rest running"; with nothing counted, "Checks passed", "Checks failing", "Checks running", "No checks", "Checks not read yet". Comments read "2 open comments". The actions are "Re-watch", "Stop" (with Undo) and "Open on GitHub".

The task page's stage cards say where a stage is in a few words: "not started", "approved v2", "v2 waiting for you", "fixing review notes", "2 of 2 passed", "changes requested (1)", "not opened yet". The header's sentence comes from `sentenceOfTask` and its one button from `next_action`.

## Applied in Phase 0

| Before | After | Where | State |
|---|---|---|---|
| `{role} · {account} · {time}` run meta lines | `{roleName(role)} · {relative time}`; account under Details | `pages/Agents.tsx`, `components/Crew.tsx`, `pages/RunDetail.tsx`, `pages/TaskDetail.tsx` (run rows: role as link text, run id/runtime/account/branch under Details) | already applied (Tasks 5, 11, 16, 17); TaskDetail applied here. The old `components/Inbox.tsx` groups were replaced by Task 15's `pages/Inbox.tsx` |
| "Delivered PRs" | "Ready to review" | `pages/Inbox.tsx` section label | already applied (Task 15); the status label (Task 2) |
| "Failures" | "Stuck" | the unified Inbox has no Failures group; stuck items show the "Stuck" status | not applicable (Task 15 removed the group; status label already applied, Task 2) |
| "egress" | "Internet access" | `components/EffectiveSetup.tsx` (inside the run's Details) | applied here |
| "usage weekly {n}%" | "{n}% of weekly limit used · resets {weekday}" | `components/CapacityBar.tsx` (Settings account cards, Home strip) | already applied (Task 22) |
| "health: ok" | "Healthy" / "Can't reach account — Check now" | `components/HealthDot.tsx` | already applied (Task 22) |
| `{provider} · {status}` on an account card | `{provider} · {email} · {status}` ("claude · me@example.com · ready"); no email known yet: `{provider} · {status}` | `pages/Settings.tsx` | account emails (2026-11-20) |
| New task mode help | build: "Makes the change in its own copy of the repo and commits it"; plan: "Investigates and proposes, changes nothing"; review: "Reads a PR and comments" | `lib/modes.ts` (modes `code`, `plan`, `review`; `review_stack` and `deliver` keep their longer help) | applied here |
| "What should the agent do?" | "Describe what you want done — the more context, the better" | `pages/NewTask.tsx` textarea placeholder | applied here as the placeholder; the label stays because unit tests and Playwright flows find the field by it |
| New task, Existing PR | label "Existing PR (optional)"; empty: "Paste a PR's link to continue it instead of planning a new task."; filled: "No plan step and no new Linear ticket. The orchestrator reads this PR, then fixes review comments, finishes the work or fixes failing checks, and pushes to its branch. Clear this field to plan a new task instead." | `pages/NewTask.tsx` (Deliver mode only) | applied here |
| "Interrupt and send" | "Send now (interrupts current step)" | `pages/RunDetail.tsx` | already applied (Task 11) |
| UTC or absolute times in list rows | relative, absolute in `title` | `relativeTime` in `lib/chatTime.ts`; `pages/Agents.tsx`, `pages/Inbox.tsx`, `components/LinearCard.tsx`, `components/NoticePill.tsx` | applied here (helper new). RunDetail already uses "just now" / "N min ago" (Task 11) |
| Telegram one-line heads use `short_title` | not applicable | `sb/channels/render.py` heads | not applicable: no head repeats the full title in its body (the body is the plan, question or failure text and ends in a Details link), so each head keeps `agent_title(task)` |
| Raw ids in primary text (rule 5) | role names and "Open run" / "Open task"; ids, phase, branch, event kinds under Details | `components/QuestionCard.tsx` links, `pages/TaskDetail.tsx` (header, run rows, event log, activity headings), `components/WorkflowTimeline.tsx` (branch, finding id, publication step words) | applied here (C29) |

<!-- 086 T9 -->
## 086 words (operator UX)

The words 086 added, by surface. Core's words (the monitor's checks, the lane's refusals, a card's heading and lines) are Core's: the web and Telegram show them as text.

**Navigation (086 T4).** Phone tabs: Inbox, Runs, New, Activity, More (a sheet: Chat, Jam, Settings). The New tab's accessible name is "New task". The desktop rail: Inbox, Runs, Activity, Chat, Jam, Settings. The `g` shortcuts: "Go to Inbox", "Go to Runs", "Go to Activity". The Runs page's section nav: "Runs sections".

**Plan gate (086 T1).** The bar ("Plan decision"): "Approve", "Read to the end to approve" (disabled, with "Scroll to the end of the plan to approve it."), "Request changes", "Stop" (asks "Stop this task? This cancels the task and stops its agents."). The sheet: "Request changes", "What should change in the plan?", "Send". A refusal: "A newer version of this plan was asked. Showing it now." or "This plan was already answered. Showing its state now." An older version: "Read the latest version". Telegram keeps "Comment" (R10).

**Permission prompt (086 T2).** "Deny", "Allow once", "More options"; opened: Core's offer ("Always allow … for Builder on app"), "Covers: …", "Revoke it in Settings › Repositories", "Always allow". "Destructive" (a danger badge), "Needs: {kind}", "Agent's note (its own words): …", "Note to the agent (optional)". While Core's card loads: "Loading the exact command…". When it cannot be read: "Showing the agent's request; the exact command could not be loaded".

**Changes (086 T3).** "Changes", "N files · M files outside the plan" (cut lists: "… in the first 200"), the badge "Outside the plan", "Compared with plan vN (path). The flag is a hint for review; it blocks nothing.", "No approved plan to compare with", "Unified" / "Split", "No changes yet" / "Files show here once an agent changes something on this branch.", "Couldn't load the changes", "Couldn't read the branch: …", "Showing the first N of M files.", "new, not committed", "The diff is long; only its first lines are shown." The task page's link: "Changes · 12 files · 2 outside the plan".

**Telegram (086 T5).** Behind `telegram.merge_button`: "Merge" on a PR-ready notice; after a tap "✓ Merge pressed: Core merges this head once GitHub allows it." or "✓ This merge is already under way."; no watch yet: "The PR is not watched yet. Try again in a minute, or merge from the dashboard."; a button posted before the flag went off: "That button is no longer valid." Behind `telegram.always_behind_more`: "Deny", "Allow once", "More…", then "Always allow {offer}" and "Back"; no offer: "There is no Always allow for this request."

**Spend bars (086 T6).** "$x of $y", "Near cap" (at 80 %), "Over cap" (at 100 %), "no cap" (a cap of 0), "Some usage has no price". Task health: "190.5 min of 180 min" (the unit on both sides).

**Notification monitor (086 T7).** The banner (on `fail` only): "Notifications are not going out: {first failing check}." with the link "Check them". The panel: "Notifications", status words OK, Info, Warning, Failing; "Send a test", "One test a minute. Try again shortly.", "Last test: Sent 12:01:04 (1.2 s)", "Not sent after 60 s", "Not sent (dropped)", "Telegram refused the test". Core's checks: "Telegram is on" / "Telegram is off"; "Telegram replies are being read" / "Telegram replies are not being read (last read N min ago)" (or "(never read)", "(the reader stopped)"); "Telegram sends go out" / "Telegram sends are failing ({status class})"; "Nothing is waiting to be sent" / "N notifications not sent for over 10 min"; "Every question reached the notifier" / "N questions never reached the notifier"; "Telegram refused nothing today" / "Telegram refused N messages today" (plus "(N dropped, re-sent at the next restart)"); "The notification monitor is running" / "The notification monitor is not running". The test message: "Switchboard test: notifications reach you."

**Web push (086 T8).** Settings › General: "Notify this device", "Stop notifying this device", an "On" badge, "A notification says only how many things need you, and opens the inbox.", "Add Switchboard to your Home Screen first." ("Then open it from the Home Screen and come back here to turn on notifications."), "This browser cannot show notifications.", "Web push is not set up in the config file.", and Core's refusal "At most 20 devices. Stop notifying one first." The push itself: title "Switchboard", body "1 needs you" / "N need you".
<!-- end 086 T9 -->

<!-- 087 T9 -->
## 087 words (doc pages)

The docs page (`/app/docs/:docId`, `pages/DocPages.tsx`) and its links. Core's words (the reasons, the banner, the export refusals, the share line, the paused sentence, "plan v2") come from the API and are shown as text.

**Rows.** Page names: "Briefing", "Spec", "Review", "Questions brief". States, an icon and a word each: "Ready", "Making", "Queued", "Waiting" (a reason that starts "waiting:"), "Paused" (the job is paused), "Failed", "Skipped", "Held back". Under the name: "Made {relative time}", Core's reason ("waiting: today's cap", "waiting: no Claude account is free", "the version's cap", "a newer version", "no outside questions", the validator's reasons), "Held back: N findings", "Waits until the job runs again." "Open" (a new tab; its name "Open the briefing in a new tab"). Findings: a badge per kind ("internal host", "secret", …) and "{kind} in {place}" (never the matched text); a soft-flagged brief also shows Core's banner ("Not for sharing yet: 1 finding (internal host in Q1 context)").

**Header.** The doc's title, then "{plan v2} · {repo} · ${usd}" and " · older version". The one primary action: "Make pages" (only when Core says `make` takes the version). "This is an older version." with "Open the latest". Paused: "Doc pages are paused", Core's sentence, "Agents settings".

**Share.** "Share", "Export writes the page to a folder after checking it again. Then ask Claude Code to publish the file as a claude.ai artifact. Switchboard never publishes a page itself.", then per ready page Core's line ("To share: ask Claude Code to publish page dp_… (`switchboard doc-pages export dp_… --out ~/Desktop`)") with "Copy command" / "Copied", or the "Export refused" badge and Core's refusal.

**Versions.** "Versions", "This version · latest", "This version · older version", "Latest", "Older version".

**Empty and error.** "No pages yet" ("Pages are made when a plan is asked for approval or a jam output is published. Make pages asks for them now." or "Doc pages are off for this repo."), "Doc pages are off" ("Turn them on with doc_pages.enabled in the config, and doc_pages: {enabled: true} on the repo." with "Back to the task" / "Back to the jam"), "Could not load the pages", "Could not make the pages", "Not a doc" ("This link does not name a doc's pages.", "Go to Tasks"). The toast: "Pages asked for. They are made in the background."

**Links.** The task page: "Pages · briefing · review · questions" (the ready pages of the latest plan version with pages; " (plan v1, older version)" when they are older). A jam output, per version: the same line ("Pages · not ready yet" before any is ready), or "Make pages" on a draft, then "Pages asked for".
<!-- end 087 T9 -->

<!-- 088 T10 -->
## 088 words (Crew desk)

The Crew desk (`/app/crew`, `pages/CrewDesk.tsx`): the platform crew's asks. crew's own words (a refusal, the "not read" parts, an alarm line) are shown as text.

**Page.** "Crew desk", the tab "Asks" (nav "Crew desk sections"); the rail and More place "Crew desk" with the badge "{n} crew asks need you" (your T2, past due and alarms); the shortcut `g d` "Go to Crew desk". "As of {age} · Refresh", "Next sitting 17:00 ET · in 3 h", "Whose asks". "Not read: …", "Stale" ("Stale since {time} · {reason}. Showing the read before it.").

**Groups.** "Needs you", "Past due", "Open", "Alarms", "Decided without you", each with its count.

**Cards.** The name first, then the id ("the ledger's database (NEW-100)"); a verdict ask with no name takes the PR's title. "asked 5 h ago · due {date}", "Open NEW-100 in Linear"; another person's: "Theirs to rule." with "Default: {answer}" and "Options: A · B" as text. Your own ask: "Options" (one radio per option; crew's default is marked "Default" and starts picked), then "Or write your own answer" ("Your answer" when there are no options), then "Submit answer" and "Skip". Picking an option clears the box and typing clears the pick, so one answer goes out. "Pick for Apply defaults".

**Verdict card.** "Approve PR #7 for the money-path class.", crew's own line under it, "by {login} · +12 −3 · 2 files · asked at {sha} · head {sha}", "Description" ("Show more" / "Show less"; "The PR has no description."), "Files" (ten, then "and {n} more"), "Open PR #7 on GitHub", "Approve verdict". "The PR's details are not read yet. Refresh to read them." and "The PR changed since this ask, so the approval will be refused." show on the card too.

**Results.** Toasts "Ruled on Linear and posted to #slop.", "Ruled on Linear. Slack not posted." with "Retry Slack", "Applied {n} defaults.", "Skipped until it changes.", "Verdict approved on GitHub." A refusal stays on the card: "Crew refused" and crew's reason; a failed call "Could not rule". The bar: "Apply defaults (n)", "Clear".

**Verdict dialog.** "Approve the verdict?", "#7 {title}", "Class: {class}", "Asked at {sha} · head {sha}", "+12 −3 · 2 files", "The PR's details are not read yet.", "The PR changed since this ask, so the approval will be refused.", "This approves the PR on GitHub under your own login.", "Keep it" / "Approve verdict".

**Empty and error.** "Nothing to rule on" / "Nothing for {person}" ("New asks show here after the next read.", "Refresh"); "Could not load crew asks." with Retry; "Could not refresh".
<!-- end 088 T10 -->

<!-- 088 T18 -->
**Tabs.** "Asks", "Loops", "Fleet", "Tick log" (089: now "Supervisor", "Asks", "Fleet"; see 089 below).

**Loops** (089: the tab and its table are gone; the host controls, the states, the roles, the context bar and "Start" live on as the Supervisor tab and the agent page). "Your crew" with "Running", "Paused" or "Stopped"; "Pause my crew", "Stop my crew now" (asks "Stop your crew now?", "Each of your loops stops now and stays off until you start it.", "Keep it" / "Stop my crew now"), "Resume" with "Resume runs the tick again. Loops you stopped stay off until you start them." Toasts "Your crew is paused.", "Your crew is stopped.", "Your crew is running.". The table ("Your loops"; rows under five loops): "Loop", "State", "Context", "Next step", "Account", "Actions". States: "Starting", "Running", "Idle", "Waiting", "Parked" (with crew's condition), "Stopped" (with crew's code), "Not started". Roles: "Builder", "Reviewer", "Planner", "QA", …. The context bar: "Context 123k of 300k" ("Near cap" from 80 %). "{account} · 42% used". "Start" (named "Start {loop}"), toast "Starting {loop}.". Errors: "Could not load your loops.", "Could not start the loop", "Could not change your crew". Empty: "No loops" ("Your loops show here once crew_platform.loops names them in the config.").

**Loop detail.** "All loops", the loop's name, its state, role and account, the context bar, "Next step", "Working on", "Last line", "Run: {state} · started {age}", the transcript. No message box. No run: "Not run on this host yet" ("Its transcript shows here once the tick or Start runs it."). Unknown: "Not one of your loops" ("{name} is not in your crew's policy.").

**Fleet.** "As of {age}", one group per person with its count; each loop: crew's state word ("Live", "Parked", "Stopped"), its name, then role · host · work · last line · age. Read-only. "No fleet read yet" ("The fleet shows here after the next read.", "Your loops"); "Could not load the fleet.".

**Tick log.** "Tick lines": the age, then crew's line, newest first. "No ticks yet" ("Lines show here after your crew's tick runs.", "Your loops"); "Could not load the tick log.".
<!-- end 088 T18 -->

<!-- 089 -->
## 089 words (Crew desk: supervisor, agents, ticks)

**Tabs.** "Supervisor" (`/crew`, the default), "Asks" (`/crew/asks`; the Telegram summary's link goes here), "Fleet". The 088 Loops and Tick log links open Supervisor (a loop's link opens its agent page). Fleet's empty action is "Supervisor".

**Supervisor.** "{person} · Supervisor", then "Your crew" and its controls (088 T18's words). "Needs attention {n}": one row per item, a badge word then the text: "Needs you" / "Past due" (the ask's name, to its group on Asks), "Alarm" (crew's line), "Tick failed" ("{agent}: {line}" or the line), "Stopped" ("{agent}: {code}", an error or host stop), "Parked" ("{agent}: {condition}"), "Waiting" ("{agent} is waiting"), "Held" ("{agent}: {code}", stopped by `off` or a request). Empty: "Nothing needs you" ("Asks, stopped agents and failed ticks show here."). "Agents {n}": a card per agent: its short name ("b1"), role and state; what it is doing (crew's work, else the run's last line, else why it is not running; none: "Nothing in hand"); "Last tick {age} · {line}". Empty: "No agents hosted" ("Your agents show here once crew_platform.loops names them in the config.", "See the fleet"). "Latest ticks": the newest ten tick lines, each with its agent's link; empty "No ticks yet" ("Lines show here after your crew's tick runs.").

**Agent page** (`/crew/agent/{name}`, 088's loop detail). "Supervisor" back link, "{short name} · {role}", the state with crew's condition or code, "Working on {work}", the account, "Start" when held. "Needs attention {n}" (this agent's items; empty "Nothing needs you", "A stop, a park or a failed tick of this agent shows here."). "Ticks": this agent's tick lines, newest first; empty "No ticks yet" ("Lines show here after your crew's tick names this agent."). Then 088's context bar, "Next step", "Last line" and transcript. Unknown: "Not one of your loops" with "Supervisor".
<!-- end 089 -->

<!-- 090 Task 7 -->
## 090 words (My PRs)

My PRs (`/my-prs`, a tab of Runs after "PR reviews"; `pages/MyPrs.tsx`, `components/my-prs/*`): your open PRs on the configured repo, read from a snapshot.

**Page.** "My PRs", the repo, "As of {age} · Refresh" (a failed read: "Couldn't refresh: {reason}. Retry"), a tally "{n} open · {n} changes requested · {n} review needed · {n} approved · {n} draft". Loading: "Reading your PRs" (never "No open PRs" before the read is done). Empty: "No open PRs" ("You have no open PRs on {repo}.", "Refresh"). Off (404): "My PRs is off" ("Set my_prs.repo in the config to list your open PRs here.").

**Buckets**, in this order, each with its count, empty ones left out: "Changes requested", "Review needed", "Approved", "No review yet", "Draft".

**Card.** "#5143" (a link to the PR) and the title; chips for kind ("Code", "Spec or plan", "Docs only"), review ("Changes requested", "Review needed", "Approved", "No review"), CI ("CI green", "CI failing", "CI running", "CI not run") and base ("Mergeable", "Conflicts", "Behind main", "Stacked on #5142"). One status line: "Agent on it: {task} ({status})" while the task is open, "Last run: {task} ({status})" once it ended, "Review re-requested from ana 2 min ago", "Agent finished without pushing", "Agent stopped; review not re-requested" (the task was cancelled or stopped at its cap), "Review was not re-requested", "Could not re-request review: {reason}", "Pinged Ana 2 h ago", "Ping failed for Ana 2 h ago".

**Actions.** Changes requested: "Run" (a refusal shows its reason and links the task already on it); no Run while an agent is on it, or while the reviewers were asked again and have not answered (the server's refusal: "Review was re-requested at {time}; waiting for the reviewers"). A failed re-request, or a stopped agent: "Re-request review", toast "Review requested again.". Review needed: "Ping".

**Ping.** Sheet "Ping about #5143"; "Who to ping" (a checkbox per person, the mapped reviewers picked), "Slack person for {login}" (a reviewer with no match, "Pick a person"; the pick is remembered), "Add a person", "Note (optional)", "Send ping", "Close". A repeat within 4 h: the server's "Pinged Ana 1 h ago" with "Ping again" and "Cancel". Toast "Pinged Ana.". A Slack error stays on its person ("Ana Li: user_not_found"). Off: "Ping is off. Slack token lacks im:write: add it to the user token and reinstall." (the button is disabled and the line shows above Review needed); "Reading Slack people…" while they load or before Slack was read once (info, not a warning); "Ping is off. Slack could not be read." when that first read failed (the scopes are only judged after a read).
<!-- end 090 Task 7 -->
