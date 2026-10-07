<!-- Draft written by a Switchboard platform run on 2026-10-07 (delivery t_d1a1a36276ae, approved plan) and recovered from its workspace or run log. Not reviewed: check it against main before building. -->

# Plan: Dashboard: agents on the left, chat on the right, plain-English live activity

**On a phone:** The home page puts agents on the left and the orchestrator chat on the right; on a phone they become two tabs, Agents and Chat.
Each agent row expands to show what it is doing in plain English ("Reading quota.py", "Waiting for you to approve a git command"). Commands, greps and JSON never appear there.
The server writes that sentence and the browser shows it as text only. Vitest, pytest and the m4/m5 browser flows cover it.

## Operator decisions (asked and answered)

1. **Inbox and Queue:** they go in the left column **below the agents**, as foldable sections that start open. Nothing is removed.
2. **Phone (390 px):** **two tabs, "Agents" and "Chat"**. The page **opens on Agents**, and the Agents tab shows a count of agents waiting on you.
3. **Expanded agent:** shows the **current plain-English line, the last 5 steps in plain English with times**, a link to the full run, and, when it is waiting, a link to the approval.
4. **Queued tasks:** shown as **"queued" rows at the bottom** of the agents panel, in queue order. Reordering stays in the Queue section.

## What changes and why

The operator wants the chat next to the agents and wants to see what each agent is doing "in plain human text, no greps or JSON". Today the home page (`/`, `pages/Overview.tsx`) has three columns: Inbox, Agents and Queue. Each run row shows `describeEvent(run.latest)`, which prints the raw tool name and its summary (`Bash: grep -rn …`) in a monospace, truncated line. The chat only lives at `/chat`.

### Server: one plain-English sentence per activity

Python already has the raw tool input and already redacts it (`activity.py`), so the sentence is built there. The browser only picks a ready-made string or falls back to a fixed constant.

- **New module `switchboard/src/switchboard/plain_activity.py`.** Every function returns one line of at most 120 characters. Each line is cleaned of control and bidi characters (reuse `workflow.body._CONTROL`, as `channels/tool_text.py` does), passed through `activity.redact`, then through `activity.one_line`.
  - `describe_tool(name, tool_input) -> str`. Only basenames, host names and agent-written descriptions are used. Commands, patterns, file contents and argument values never are.
    - `Read` → "Reading `<basename>`"
    - `Grep` / `Glob` → "Searching the code"
    - `Edit` / `MultiEdit` → "Editing `<basename>`"
    - `Write` → "Writing `<basename>`"
    - `NotebookEdit` → "Editing a notebook"
    - `Bash` with a `description` that passes `_plain()` → that description. Otherwise, by the first word of the command:
      - git → "Using git"
      - pytest, vitest, jest, `npm|pnpm test`, `uv run pytest` → "Running the tests"
      - ruff, eslint, tsc, mypy → "Checking the code"
      - ls, cat, find, head, tail, wc, tree → "Looking through the files"
      - npm, pnpm, uv, pip with install or add → "Installing packages"
      - anything else → "Running a command"
    - `WebFetch` → "Reading a web page on `<host>`"
    - `WebSearch` → "Searching the web"
    - `Task` / `Agent` → "Handing part of the work to a helper", plus ": `<description>`" when the description passes `_plain()`
    - `TodoWrite` → the `activeForm` (or `content`) of the first `in_progress` todo if it passes `_plain()`, else "Updating its to-do list"
    - `AskUserQuestion` → "Asking you a question"
    - `Skill` → "Using the `<skill>` skill" (the skill name is cleaned)
    - `mcp__<server>__<tool>` → "Using `<server>`"
    - anything else → "Using a tool"
  - `describe_message(text) -> str`: the first sentence of the first non-empty line of the agent's text. Leading Markdown (`#`, `*`, `-`, `>`, numbering, backticks) is stripped. If `_plain()` rejects it, or it is empty, the result is "Thinking it through".
  - `_plain(text) -> bool`: rejects text that looks technical. That means any of `{ } [ ] \` $ < > | ; = \\`, any of `&&`, `://`, `--`, a run of 3 or more `/`-separated segments, or fewer than 2 letters-only words.
  - `describe_waiting(question) -> str`:
    - permission or approval, Bash with a git first word → "Waiting for you to approve a git command"
    - permission or approval, other Bash → "Waiting for you to approve a command"
    - permission or approval, Edit or Write → "Waiting for you to approve an edit to `<basename>`"
    - permission or approval, any other tool → "Waiting for you to approve the use of `<tool label>`", where the label is the MCP server name or the plain tool name
    - decision → "Waiting for your answer to a question"
    - failure → "Stopped: waiting for you to decide what to do"
    - any other kind → "Waiting for you"
  - `describe_run(run, latest_event, pending_question) -> str`, the panel's headline, checked in this order:
    1. pending question → `describe_waiting`
    2. status `starting` → "Starting up"
    3. status `idle` → "Finished its turn; ready for you to look"
    4. status `failed` → "Stopped after an error"
    5. latest event `run.tool` → `data["activity"]` if it is a string, else `describe_tool(data["tool"], {})`. Old events have no input, so they get the generic line, never the summary.
    6. latest event `run.message` → `data["activity"]` if it is a string, else `describe_message(data["text"])`
    7. otherwise → "Getting started"
- **Store the sentence on new events.**
  - `core/service.py`: `record_run_tool(run_id, tool, summary, activity=None)` and `record_run_message(run_id, text, activity=None)`. Add `activity=` to the event data only when it is given. Existing callers and tests keep working.
  - `core/runs.py` `tool_use` passes `activity=describe_tool(tool, tool_input)`, and `message` passes `activity=describe_message(text)`.
  - The heartbeat and checkpoint keep using `(tool, summary)` unchanged.
  - Fence the edits as `# Dashboard agents panel`.
- **Overview API** (`web/models.py` `ActiveRunOut`, `web/api.py` `overview()`):
  - add `activity: str`, from `describe_run`, using the run's pending question, which `core.pending_questions()` already loads
  - add `persona: str | None`, the `name` from the run's `persona_json` snapshot, or None when it is NULL or unreadable
  - add `repo: str`, the task's `repo`; today's `titles` map becomes a task map
  - `latest` stays as it is, so the run page and other readers are unaffected
- **Regenerate the API schema:** `uv run switchboard openapi --out web-ui/openapi.json`, then `gen:api` in `web-ui/`. `tests/test_openapi.py` and `schema.test.ts` enforce it.

### Web UI: layout, panel, plain text

- **`web-ui/src/lib/plainActivity.ts`** (new):
  - `plainActivity(event)` returns `event.data.activity` when it is a non-empty string. Otherwise it returns a fixed constant chosen by `event.kind`, and for `run.tool` by a small tool-name map that mirrors the generic Python lines ("Reading a file", "Searching the code", "Running a command", "Using a tool"). For `run.status` it returns "Now `<plain status>`". It never returns `data.summary`, `data.text`, `data.tool` or any JSON.
  - `runState(run)` returns `"waiting on you" | "running" | "idle" | "failed"`: waiting on you when `pending_question_id` is set, running for starting/running/waiting, otherwise idle or failed.
  - Plain status words for the badge.
- **`web-ui/src/components/AgentsPanel.tsx`** (new). Built from the agents part of `Overview.tsx`, and it keeps that part's filter, `/`, `j`/`k` and `Enter` hotkeys.
  - **Order:** waiting on you, then running, then idle, then failed, then queued tasks in queue order from `overview.queue`.
  - **Collapsed row:** title (links to `/runs/:id` for runs and `/tasks/:id` for queued tasks), a status badge, `persona · repo` (queued rows look up the persona name with the existing `usePersonas` hook by `persona_id`, else "default persona"), and the one-line `run.activity` in normal text, not the monospace `.latest` style.
  - **Expand:** a disclosure button with `aria-expanded` and `aria-controls`, labelled "Show what `<title>` is doing". Queued rows have none.
  - **Expanded body:** the current line, then "Recent steps": the last 5 `run.tool` and `run.message` events from `GET /api/runs/{id}/activity?limit=…`, fetched only while expanded. Each shows `plainActivity(event)` and its time, plus links to "Open the run" and, when waiting, the approval.
  - **Live updates:** a live `run.*` event for an expanded run invalidates `keys.activity(id)`. The overview already refreshes on run events.
  - **Waiting on you stands out:** the row gets class `needs-you` (accent border and background) and a prominent link, "Review and approve", to `/questions/<pending_question_id>`. The link replaces today's small "question waiting".
  - All agent-derived strings are React text children. No `dangerouslySetInnerHTML`, no Markdown and no `title=` HTML. `security.test.ts` already scans for this; extend it if it lists files.
- **`pages/Overview.tsx`** becomes the two-pane dashboard:
  - **Left pane:** `<AgentsPanel>`, then `<Inbox>` and the Queue/Drafts section, each wrapped in `<details open>` with the heading in `<summary>`. Keep the existing `h2` and `h3` text and the `region` names ("Needs you", "Delivered" and so on), because every e2e flow navigates by them.
  - **Right pane:** `<Chat />`, imported unchanged from `pages/Chat.tsx`.
  - **Phone tabs:**
    - a `role="tablist"` labelled "Dashboard" with two `role="tab"` buttons, "Agents" and "Chat"
    - the Agents tab shows a count of waiting-on-you runs when there are any
    - the two panes are `role="tabpanel"`
    - the selected tab lives in the URL as `?pane=chat`, with no parameter meaning agents, so Back works and a link can open the chat
  - **Width:** under 900 px only the selected pane is shown (class on the wrapper plus CSS). At 900 px and wider the tablist is hidden and both panes show.
- **`styles.css`**, fenced `/* Dashboard agents panel */ … /* end */`:
  - `.dashboard` grid with left 2fr and right 3fr at 900 px and wider, and one column below that
  - `.tabs` hidden at 900 px and wider
  - the agent rows' `.needs-you`, `.agent-activity` (wrapping text with `overflow-wrap: anywhere`, never `nowrap`) and the steps list
  - a right pane that is sticky with its own height (`max-height: calc(100dvh - header)`) so the chat stays in view while the agent list scrolls
  - the old `.panes` 3-column rule stays for any other page that uses it
  - nothing may be wider than 390 px
- **`Chat.tsx` is not edited.** The separate Chat page delivery (day groups, fold, Latest, filter, toolbar) is not on `main` or any `sb/` branch yet. This work embeds `<Chat />` and leaves its internals alone, so whichever lands second rebases with only `styles.css` and maybe `Overview.tsx` imports to merge. Before starting, the Builder rebases on the newest `main`. If the Chat delivery has merged by then, keep its features as they are; do not re-implement them. If it brings its own scroll container or "Latest" button, size that container in the right pane instead of adding a second scroller.
- `/chat` stays as the full-page chat, and the nav is unchanged.

## Files

| Area | File | Change |
|---|---|---|
| server | `switchboard/src/switchboard/plain_activity.py` | new |
| server | `switchboard/src/switchboard/core/service.py` | `activity=` on `record_run_tool`, `record_run_message` |
| server | `switchboard/src/switchboard/core/runs.py` | pass the sentence in `tool_use`, `message` |
| server | `switchboard/src/switchboard/web/models.py`, `web/api.py` | `ActiveRunOut.activity/persona/repo` |
| schema | `switchboard/web-ui/openapi.json`, `web-ui/src/api/schema.d.ts` | regenerated |
| web | `web-ui/src/lib/plainActivity.ts` (+ test) | new |
| web | `web-ui/src/components/AgentsPanel.tsx` (+ test) | new |
| web | `web-ui/src/pages/Overview.tsx`, `Overview.test.tsx` | two panes, tabs, foldable Inbox/Queue |
| web | `web-ui/src/styles.css` | fenced dashboard section |
| web | `web-ui/src/test/fixtures.ts` | `activeRun` gets `activity`, `persona`, `repo` defaults |
| e2e | `switchboard/tests/e2e/m4_server.py`, `m5_server.py` | new test controls (below) |
| e2e | `web-ui/e2e/m4.spec.ts`, `m5.spec.ts` | new steps |
| e2e | `switchboard/tests/e2e/artifacts/m4_browser.e2e.json`, `m5_browser.e2e.json` | regenerated |
| tests | `switchboard/tests/test_plain_activity.py`, `tests/test_api_dashboard.py` | new and extended |

## Order of work

The repo's AGENTS.md prefers e2e tests and says to list failure modes first.

1. **Failure modes (write them first, as the module docstring of `plain_activity.py` and the e2e server docstrings).** Each one becomes a check:
   1. a raw command, grep pattern, path beyond the basename, file content, JSON or tool-argument value shows in the panel
   2. a secret in a Bash `description` or todo text survives
   3. agent HTML becomes an element
   4. an old event without `activity` shows its `summary`
   5. a waiting run is not first, not highlighted, or has no approval link
   6. the expanded steps do not update live
   7. at 390 px the page is wider than the screen, both panes show at once, or the tabs do not switch
   8. at desktop width the chat is not on the right of the agents
   9. the Inbox regions ("Needs you", "Delivered") are missing, which would break the existing flows
2. **E2E first.**
   - **Test controls.** In `m4_server.py` and `m5_server.py`, add test-only controls on the open agent step's run:
     - `POST /_test/agent/activity {tool, input}` calls `w.manager.tool_use(run.id, tool, input)`
     - `POST /_test/agent/activity {message}` calls `w.manager.message(run.id, text)`
     - `POST /_test/agent/permission {tool, input}` starts `w.manager.question(run.id, "permission", {"tool": tool, "input": input})` as a background task and returns the question id once it is pending
     - Document each in the module docstring next to the existing controls.
   - **`m4.spec.ts`, new steps after step 1 (chat) and before step 2 (plan gate).** While the plan step runs:
     - go to Inbox (`/`) and check that the Agents tab is selected and the chat is not visible
     - post `Grep {pattern: "secret_[a-z]+", path: "/abs/src/quota"}`, then `Read {file_path: "/abs/src/quota.py"}`, then a message `"<img src=x onerror=alert(1)> Let me read the quota code."` and a Bash with `description: "Run the unit tests"`
     - expand the agent and check the live current line and the recent steps read "Reading quota.py", "Searching the code" and so on
     - check that no step text contains `grep`, `secret_`, `/abs/`, `{` or `<img`
     - raise a permission `Bash {command: "git push origin HEAD"}`; check the row shows the "waiting on you" badge, sorts first, reads "Waiting for you to approve a git command" and its "Review and approve" link opens `/questions/<id>`; Allow it there and come back
     - switch to the Chat tab: check the conversation is visible, the agents panel is not, and the URL has `?pane=chat`
     - call `checkPage` on each view (no overflow, no injected HTML)
     - record the visible texts in the artifact
   - **`m5.spec.ts`.** The flow already resizes to desktop. At desktop width:
     - check that the agents panel's bounding box is left of the chat's and both are visible
     - take a screenshot `m5-dashboard.png`
     - back at phone width, check there is no overflow and the tabs are present
   - **Artifacts.** Run with `SWITCHBOARD_UPDATE_ARTIFACTS=1` once the steps pass, then commit the two artifacts after reading the diff. The only changes should be the new steps and the order of facts they cause.
3. **pytest, `tests/test_plain_activity.py`.** Table-driven over every rule in `describe_tool`, `describe_message`, `describe_waiting` and `describe_run`, including:
   - secrets in descriptions or todos are redacted (reuse the credential cases in `test_activity.py`)
   - control and bidi characters are stripped
   - the 120-character cap
   - `_plain` rejects code-like text
   - legacy events without `activity` give the generic line
   - Extend `test_api_dashboard.py::test_overview_lists_open_runs_with_latest_activity` to cover `activity`, `persona`, `repo` and the waiting line.
   - Add a service test that `record_run_tool(..., activity=…)` stores the key, and that it is absent when not given.
4. **Server implementation** until pytest and ruff pass, then regenerate `openapi.json` and `schema.d.ts`.
5. **Vitest.** Write these before the components.
   - `plainActivity.test.ts`:
     - prefers `data.activity`
     - never returns `summary`, `text` or `tool` for any kind, including unknown kinds and non-string `activity`
     - `runState` covers every status, and a pending question wins
   - `AgentsPanel.test.tsx`:
     - collapsed rows show title, persona · repo and status
     - order is waiting, running, idle, failed, queued
     - a queued task appears as "queued" with its persona name
     - expanding fetches activity and lists 5 plain steps, and collapsing stops showing them
     - a live `run.tool` event for an expanded run refetches activity
     - `activity` set to `<img src=x onerror=…>` renders as text with no `img` element
     - an event with `summary: "grep -rn token"` and no `activity` never shows "grep"
     - the waiting row has the `needs-you` class and the "Review and approve" link to `/questions/q_9`
     - the filter and `j`/`k`/`Enter` still work, and typing in the embedded chat textarea does not trigger them
   - `Overview.test.tsx`, updated:
     - the tablist exists; "Agents" is selected by default and shows the waiting count
     - clicking "Chat" sets `aria-selected` and `?pane=chat`, and `?pane=chat` on load selects Chat
     - the Inbox and Queue headings and regions are still present inside open `<details>`
     - the chat (heading "Orchestrator") is rendered in the right pane
     - drop or adjust the old `Bash: npm test` expectation
6. **Web implementation** (`plainActivity.ts`, `AgentsPanel.tsx`, `Overview.tsx`, CSS) until the type check, Vitest and build pass.
7. **Full gate.**
   - From `switchboard/`: `uv run pytest -q` and `uv run ruff check .`
   - From `web-ui/`: `check`, `e2e:m4` and `e2e:m5`, plus `e2e:m2b`, `e2e:m4l`, `e2e:m4b` and `e2e:m4r`, because they all start at the Inbox. Use the package manager the rebased `package.json` uses: pnpm after PR #36, npm before it.
   - Fix any of those flows that break on the new layout. Use `region` and `heading` locators, and do not add test-only hooks to the product.

## Risks

- **Plain-English heuristics can still pass agent-written text** (Bash `description`, todo `activeForm`, the first sentence of a message). Mitigations: redaction, control-character stripping, the `_plain` filter, the 120-character cap and text-only rendering. It is shown only on the operator's own Tailscale-only dashboard, the same place the full run feed already shows raw summaries.
- **Merge conflict with the in-flight Chat page delivery**, mainly in `styles.css` and the chat's height and scroll in the right pane. It is contained by not touching `Chat.tsx` and by fencing the CSS. Whoever lands second has to check that the "Latest" and scroll behaviour works inside the pane.
- **Existing e2e flows (m2b, m4, m4b, m4l, m4r, m5) navigate the Inbox on `/` at phone width.** With tabs, the Inbox is inside the default Agents tab, so it is still visible, but anything they do on `/chat` is unaffected. Locators that assumed the old 3-column order or the `Latest activity of …` label need updating, and their artifacts may change.
- **Expanded rows fetch activity once per expanded run.** That is bounded by limit 5 and only fetched while open; the overview is still capped at 50 runs.
- **Old events have no `activity` and show generic lines** ("Running a command") until the run produces new events. This is intended and safer than showing the summary.
- **The hotkeys on the dashboard now share a page with the chat textarea.** `hotkeys.ts` already ignores editable targets, but the test above checks it.
