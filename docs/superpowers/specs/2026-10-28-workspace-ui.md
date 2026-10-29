# Workspace UI: an Orca-style sidebar, live sessions and worktree panel

**In short:** a new **Workspace** place in the dashboard. On the left is a tree of repos, then worktrees and branches, then agent sessions, each with a live state dot and an age. In the middle is the selected agent's full live transcript, rendered as markdown, plus a composer with Stop and Take over. On the right is the worktree panel: branch, ahead/behind, changed files with diffs, commits, and the PR with its checks. On a phone the three panes become three screens.
**How:** the transcript Switchboard keeps today is too thin, because tool inputs and results are reduced to one redacted line on purpose. So the first slice records a separate, redacted, per-run **transcript** from the runtime callbacks the daemon already receives. Everything else reads rows and git state that already exist, through a few new read endpoints and one per-run SSE stream.
**Proof:** E2E worlds with committed artifacts for the API, a Look Playwright spec at phone and desktop width with screenshots and axe, and vitest only for the pure pieces (markdown, diff, transcript merge), with tests written first.

Research: `docs/superpowers/research/reports/2026-10-19-orca-review.md` (§2 sidebar detail, state vocabulary, mobile Chat UI).

Status: **plan only. Nothing is built until the orchestrator says so.**

---

## 1. What exists today (investigated)

| Data | Where | Good enough for the workspace? |
|---|---|---|
| Agent text | `events` kind `run.message` (`Core.record_run_message`, `core/service.py`), written from `RunManager.message` (`core/runs.py:2361`) with the **full** text of each assistant message (Claude `TextBlock`s joined, Codex `agentMessage`) | Yes. It is not truncated |
| Operator messages | `run.message` with the text prefixed `[operator] ` / `[orchestrator] ` (`RunManager.send`, `core/runs.py:4532`), plus `run.turn_source` | Yes, but the prefix should become a structured field |
| Step prompt | `run.step_prompt` event | Yes |
| Tool calls | `run.tool` {tool, summary, tool_id}. `summary` is **one redacted line ≤200 chars** (`activity.summarize_tool`). Write/Edit/MCP inputs are reduced to a path or argument names **on purpose** | **No.** No input, so no diffs and nothing to expand |
| Tool results | `run.runtime.tool_result` {tool_id, is_error} only (`runtimes/claude_signals.py:95`, `codex_signals.py:57`) | **No.** No output |
| Plan | `run.plan` (TodoWrite items, `steps.plan_items`) and `GET /tasks/{id}/plan/live` | Yes |
| Plain steps | `steps.step_dict` (one line per event), used by the Timeline and the SSE | Yes, for collapsed rows |
| Run state | `runs.status` (starting, running, waiting, idle, failed, done, stopped), `last_activity_at`, a pending question, `hapi.run_heartbeat` (quiet minutes) | Yes |
| Permission mode | Claude: `permission_mode="bypassPermissions"` when `spec.skip_permissions` (`runtimes/claude.py:726`) and the `run.runtime.skip_permissions` / `run.runtime.full_access` events. Codex: sandbox and approvals from the setup. `RunDetailOut.setup` | Yes, needs one derived field |
| Live events | `GET /api/events/stream` (`web/stream.py`): every `events` row, polled at 0.5 s, `Last-Event-ID` resume, `reset` past 1000 rows, at most 8 streams | Yes, for invalidating the tree and for live `run.message` |
| Paged run activity | `GET /api/runs/{id}/activity?before&limit` (`web/api.py:638`) | Yes (the legacy fallback) |
| Changed files | `GET /api/runs/{id}/files` → `worktrees.changed_files` (base = merge base with the default branch, committed, uncommitted and untracked, with +/− counts), behind `guard_git_config` + `guarded` | Yes. There is no per-file diff and no commit list yet |
| Worktrees | `GET /api/worktrees` (`web/worktrees_api.py`): rows of kind task / workspace / leftover with dot, state word, age, disk, dirty, live_run; `POST /api/worktrees/cleanup`. Page `web-ui/src/pages/Worktrees.tsx` | Yes, as the source of the tree's middle level |
| Composed agents | `compose_agents` (agent_id = child task, run_id, ordinal, capability, state queued/running/idle/waiting/stopped/done, branch). `compose_agents.message` behind the `message_agent` tool (`compose/tools.py:409`) | Yes. These are nested sessions |
| Send, interrupt, stop | `POST /api/runs/{id}/send` {text, mode queue/interrupt}, `/interrupt`, `/stop` (`web/api.py:681-702`) | Yes |
| Take over | `workflow/control.pause` / `resume` (orchestrator `pause_delivery`, Telegram). `_take_over_tx` adopts a steer hold. **No web endpoint** | Needs an endpoint |
| PR and checks | the task card (`web/cards.py`, `PrOut`), `pr_watches` (`PrWatchLineOut`: checks passed/failing/total), `composed_tasks.pr_url` | Mostly. A per-check list needs `gh_json` |
| Task notes | `core/task_notes.py`: brief, plans, step outputs, reviews, `live/` `.switchboard/` notes, agents' docs; ≤64 KB pages | Yes, as a "Notes" tab in the worktree panel (slice 9, optional) |
| Markdown | `web-ui/src/lib/markdown.tsx`: text-only (no HTML sink, `security.test.ts`), headings, paragraphs, lists, fenced code, inline code, em/strong, https links | Partly. It lacks tables, blockquotes, file:line links, and diagram-safe whitespace |

**Why a new transcript store, and not Claude's JSONL:** `core/session_move.py` states the rule: *the daemon never reads a transcript*. In server mode the session files live in sbworker's account dirs, which the daemon cannot read. The daemon does receive every SDK message in `ClaudeRuntime._pump` (`runtimes/claude.py:822`) and every Codex `item/*` notification. So the transcript is recorded from there.

**Why not widen `events`:** `events` feeds Telegram, the Feed, the miner, the inbox and the global SSE, and its tool summaries are redacted and bounded by design (`activity.py`). Full tool I/O goes in its own table, served only to the dashboard.

## 2. Data sources (new)

### 2.1 `run_transcript` table (migration 27)

```
run_transcript(
  run_id TEXT NOT NULL REFERENCES runs(id),
  seq INTEGER NOT NULL,              -- per run, from 1
  at TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('user','assistant','tool_use','tool_result','system')),
  source TEXT,                       -- user: operator | orchestrator | core | step
  tool TEXT, tool_id TEXT,           -- tool_use / tool_result
  is_error INTEGER,                  -- tool_result
  body TEXT NOT NULL,                -- markdown text, or the redacted JSON input/output
  body_bytes INTEGER NOT NULL,       -- size before any cap
  PRIMARY KEY(run_id, seq))
```

- **Writers** (all in `RunManager` callbacks, never raising into the agent stream, the same as `_report_tool`):
  - `message` → `assistant` (full text);
  - `send` → `user` with `source` (the prefix moves into a field; `run.message` keeps its prefix for old readers);
  - the step prompt → `user` source `step`;
  - `tool_use` → `tool_use` with the **full input**, redacted (below);
  - a **new callback** `tool_result(run_id, tool_id, content, is_error)`:
    - Claude: `UserMessage` `ToolResultBlock`s in `_pump`;
    - Codex: `item/completed` for `commandExecution` (`aggregatedOutput`, exit code), `fileChange` (its `changes`, unified diffs) and `mcpToolCall` (result);
    - the fake runtime: scripted.
- **Redaction:** every string in an input or result goes through `activity.redact` (the same regexes and token shapes as the summaries). Edit/Write content is kept, because diffs need it, but redacted. This depends on slice 0: before it, `redact` takes super-linear time on some inputs, and it has no input cap.
- **Size** (revised after slice 0):
  - text messages are never capped. They are not redacted either, the same as `run.message` today;
  - each string of a tool input, and each tool result, is at most `REDACT_CAP = 256 KiB` (UTF-8 bytes), because `redact` never looks past that (§2.3). Text past the cap is **dropped, never stored raw**. The kept part ends with the cap's marker, and `body_bytes` gives the original size;
  - the whole stored body (the JSON of a tool input with several strings) is at most `TRANSCRIPT_BODY_CAP = 1 MiB`. That cut applies only to text that is already redacted, and it adds the same kind of marker;
  - the UI reads the marker and `body_bytes` and says "output was 14.2 MB; the first 256 KB was kept". "Never truncated" holds for everything the agent *says*. Tool output that big is shown honestly instead of silently cut.
- **Retention:** rows go with the run's task when its worktree is swept (`workspace_sweep.sweep_task`) plus `transcript_keep_days` (default 30) for closed tasks. One `DELETE` in the existing 10-minute sweep.
- **Old runs** (before migration 27) have no rows. The session view falls back to `run.message` + `run.tool` events and shows one line: "Tool details were not recorded for this run."

### 2.2 Session state (one derived word, one place)

`web/workspace_api.py: session_state(run, pending_question, heartbeat)` → one of:

| state | from | dot |
|---|---|---|
| `running` | status starting/running, output within the heartbeat's quiet threshold | working (spinner) |
| `quiet` | running, no output past the threshold (Orca's honest "No recent update") | neutral, with the "quiet 12 min" text |
| `waiting` | a pending question, or status waiting | attention (amber "?") |
| `idle` | status idle (finished its turn) | neutral |
| `failed` | status failed | danger |
| `ended` | done / stopped | success / neutral |

The tree, the session header and the phone list all use this one function (Orca: one glyph per state everywhere).

### 2.3 Redaction: linear time and an input cap (slice 0)

**Found while starting slice 1.** I timed `activity.redact` on input built by repeating one unit:

| Input | 25 KB | 50 KB | 100 KB |
|---|---|---|---|
| dotted `a.b-c.` | 14.1 s | 116.4 s | 376.4 s |
| log lines, JSON, plain words, base64 without separators | ≤0.003 s | ≤0.007 s | ≤0.018 s |

- The cause is two patterns in `src/switchboard/activity.py`:
  - `_SECRETS[2]`: `(?i)\b([A-Z0-9_.-]*(?:TOKEN|SECRET|PASS|…|_KEY)[A-Z0-9_.-]*\s*[=:]\s*)(…)`. It has a star on each side of an alternation and restarts at every word boundary. On 6 KB of dotted text it takes 1.57 s.
  - `_SECRETS[1]`: the URL `user:pass@` pattern. It is also super-linear, but milder (0.05 s on 6 KB).
- Inputs that trigger it are long runs of `[A-Za-z0-9_.-]` broken by `.` or `-`: base64url and JWTs, `sha512-…` lockfile hashes, long hostnames and dotted module lists, and minified files.
- Python's `re` holds the GIL, so a worker thread doesn't help: one such tool result would freeze the daemon's event loop.
- Today's callers pass only short strings (tool summaries ≤200 chars, `record_runtime_event` data, hook reasons, `codex_rpc` stderr, `repo_registry`), so the bug is real but harmless until the transcript passes it large bodies.

**Fix 1: linear patterns, same matches.**
- Rewrite `_SECRETS[2]` and `_SECRETS[1]` so their run time is linear in the input and their output is **byte-for-byte the same** as today's on every input the tests try.
- The approach for `_SECRETS[2]`: one pass finds each candidate `NAME\s*[=:]\s*VALUE`, where NAME is a run of `[A-Za-z0-9_.-]` that starts at a word boundary, the same as today. A replacement callback then checks whether NAME holds one of the secret words (case-insensitive) and hides VALUE only when it does. Each character is visited a bounded number of times.
- `_SECRETS[1]` is rewritten the same way: bounded classes and no nested stars, so a failed match never rescans.
- The old patterns stay in the test file only, as the reference implementation.

**Fix 2: an input cap of 256 KiB inside `redact`.**
- `redact(text)` never runs its patterns on more than `REDACT_CAP = 256 KiB` (UTF-8 bytes). Every caller gets the bound, not only the transcript.
- Longer text is cut **before** redaction, as follows:
  1. cut at `REDACT_CAP` bytes, on a character boundary (never broken UTF-8);
  2. if there is a newline in the last 64 KiB before the cut, cut back to it, so a `"password": "two words` or `NAME=value` line is never half-kept;
  3. otherwise drop the trailing run of non-whitespace characters, which could be the front of a token cut in half. A body that is one giant blob is then dropped completely, leaving only the marker;
  4. redact what is left;
  5. append the marker `\n[switchboard: <N> bytes past the 256 KB redaction limit were not kept]`.
- Text past the cap is never returned and never stored, raw or redacted.
- A private key that begins before the cut is still hidden: `_PRIVATE_KEY` already runs to `\Z` when there is no END line.
- Text at or under the cap behaves exactly as it does today.

## 3. New endpoints

All are under `/api`, same-origin checked (`web/auth.py`), and in `openapi.json` (regenerate `src/api/schema.d.ts`).

| Method and path | Returns | Notes |
|---|---|---|
| `GET /workspace/tree` | `{repos: [{alias, default_branch, worktrees: [{key, kind: main\|task\|workspace\|leftover, path, branch, task_id, task_title, dirty, ahead, behind, sessions: [{run_id, agent_id?, role, runtime, state, age_seconds, last_line, permission_mode}]}]}]}` | `main` is the repo's own checkout (read-only row). Worktree rows reuse the `list_worktrees` query (factor it out of `worktrees_api.py`). Sessions: the runs of the task and of its composed agents (`compose_agents`), newest first, ended runs folded behind "n earlier". `last_line` = `steps.clean` of the newest `run.message` (as cards do). Ahead/behind are cached 60 s like disk and dirty. SQLite on the loop, git in a thread |
| `GET /runs/{id}/transcript?before=&limit=` | `{entries: [...], next_before, legacy: bool}` | Paged newest-last, limit ≤200. Tool bodies over 16 KB come as `preview` (first 16 KB) + `body_url` |
| `GET /runs/{id}/transcript/{seq}/body` | `text/plain` | The full stored body for an expanded tool card |
| `GET /runs/{id}/transcript/stream` | SSE | **Per-run stream**, the same protocol as `web/stream.py`: `retry`, `id: <seq>`, `Last-Event-ID` resume, `reset` when too far behind, pings, lifetime. Plus `event: state` frames when the session state changes. Its own `EventStreams`-style slot pool (`max_streams=16`), so one phone and two desktop tabs never starve the global stream. Implementation: generalize `EventStreams` over a `fetch(after, batch)` and `last()` pair, so one class serves both |
| `POST /runs/{id}/send` | exists | The composer. For a composed agent's run it goes through `compose_agents.message` (keeps the agent's state right); else `RunManager.send` |
| `POST /runs/{id}/interrupt`, `/stop` | exist | Stop = interrupt the turn (session kept). "End session" in the menu = `/stop` |
| `POST /tasks/{id}/take-over` / `/hand-back` | `{paused, by}` | **New.** `control.pause(..., by="operator", via="dashboard")` / `control.resume`. Only for a delivery or a composed task; a manual task has nothing to take over (the button is hidden). 409 while publishing (`control.publishing`) |
| `GET /worktrees/detail?task_id=` (or `?repo=` for main) | `{branch, base, ahead, behind, files: [FileChangeOut], commits: [{sha, subject, author, at}], pr: {url, number, state, checks: [{name, state, url}]} \| null}` | `changed_files` as `/runs/{id}/files` does, behind `guard_git_config` + `guarded`. Commits: `git log base..branch` ≤100. PR: the task's PR (card / `composed_tasks.pr_url`); checks from the PR watch if one exists, else `gh pr checks --json` through `gh_json`, cached 60 s |
| `GET /worktrees/diff?task_id=&path=` | `{path, diff, binary, bytes}` | One file's `git diff base -- path` (plus untracked as all-added). The path must be in that task's changed-file list (never a free path). Capped at 1 MiB with the size shown |
| `GET /worktrees/file?task_id=&path=&line=` | `{path, text, start_line}` | For file:line links: a window of ±200 lines. The path is resolved under the worktree with no symlink escape (the same safe walk as `task_notes` `live/`) |

No endpoint takes a free path or a raw git argument.

## 4. Components (web-ui)

New route `/workspace` with nested `/workspace/s/:runId` and `/workspace/w/:key` (key = task id or `main:<repo>`). The selection lives in the URL, so a link to a session works on a phone.

```
pages/Workspace.tsx              layout: 3 panes (desktop) / 1 screen (phone)
components/workspace/
  WorkspaceTree.tsx              repos → worktrees → sessions; collapsible; keyboard (↑↓←→, Enter)
  TreeSessionRow.tsx             StateDot + role/agent + last line + age (Orca AgentChildRowContent)
  StateDot.tsx                   the one glyph per state (§2.2); a label for screen readers
  SessionView.tsx                header (title, state, permission chip, runtime/account) + Transcript + Composer
  Transcript.tsx                 virtual list; stick-to-bottom; "Jump to latest (n new)" pill
  TranscriptEntry.tsx            user / assistant (Markdown) / system rows
  ToolCard.tsx                   collapsed: the plain step (steps.ts); expanded: input + result, lazy body
  EditDiff.tsx                   Edit/MultiEdit old→new, Write as all-added, Codex fileChange diffs
  SessionComposer.tsx            reuses chat/Composer.tsx; Send (queue) / Interrupt and send; Stop; Take over / Hand back
  PermissionChip.tsx             "Asks you" / "Skips permissions" / "Full access" / Codex sandbox word
  WorktreePanel.tsx              tabs: Changes · Commits · PR (· Notes)
  FileDiff.tsx                   unified diff, line numbers, wrap toggle
  FileView.tsx                   the file:line target, line highlighted
lib/
  transcript.ts                  merge pages + SSE frames by seq (dedupe, gaps → refetch), legacy mapping
  diff.ts                        a line diff of old/new strings (Myers, capped) for Edit inputs
  markdown.tsx                   extended (below)
  fileLinks.ts                   find `path:line[:col]` and `path#Lline` in text; resolve against the worktree
```

**Markdown (extend the existing text-only renderer; no HTML sink, no new parser dependency):**
- GFM tables;
- blockquotes;
- `---` rules;
- nested lists (two levels);
- task lists `- [ ]`;
- **box diagrams**: a paragraph whose lines contain box-drawing characters (`─│┌┐└┘├┤┬┴┼╭╮╯╰═║` and ASCII `+--+`, `|`) renders as a `<pre>` in the mono font with whitespace kept, never reflowed;
- **file links**: `src/x.py:42` → a link to `/workspace/w/<task>?file=src/x.py&line=42` (only for paths that look relative to the worktree, never absolute outside it);
- the final recap renders like any message (headings are kept at their real levels inside the transcript, h2 down).

Long code blocks scroll sideways inside their block; the page never scrolls sideways.

**Virtual scroll:** add `@tanstack/react-virtual` (the same family as react-query, about 5 KB, dynamic row measurement). The alternative is a hand-written windowing hook. Recommended: the dependency, since variable-height markdown rows are the hard part. The list keeps the DOM small, but nothing is dropped. Find-in-transcript (`/` key) searches the data, not the DOM, and scrolls to the hit (as `chatSearch.ts` does).

**Live updates:**
- The tree: the global `/api/events/stream` already arrives. `keysFor` gains `keys.workspaceTree` for `run.status`, `run.message` (throttled to one refetch every 2 s), `task.*` and `workflow.paused` / `workflow.resumed`.
- The open session: its per-run transcript stream.

**Shell:**
- Desktop rail: Workspace goes after Tasks (`AppShell.tsx` `TABS`).
- Phone: Workspace goes in More (`MORE_TABS`) at first. The open question in §8 asks whether it should replace Feed in the bar.

## 5. Layout

**Desktop (≥1024 px):**

```
┌ rail ┬──── tree 280px ────┬────────── session ──────────┬── worktree 360px ──┐
│      │ harness-app        │ ● Builder · running · 4m    │ sb/t_1397… ↑3 ↓0   │
│      │  ⎇ main            │ [Skips permissions] claude-c│ Changes Commits PR │
│      │  ⎇ sb/t_1397… ●    │                             │  M web/api.py +12−3│
│      │     ● build  4m    │  ## Plan …   (markdown)     │  A plans/x.md  +80 │
│      │     ○ review 1h    │  ▸ Read api.py              │                    │
│      │  ⎇ sb/t_88a… ?     │  ▾ Edit api.py  (diff)      │                    │
│      │ jo-loans           │  …                          │                    │
│      │                    │ ┌ composer ────────────────┐│                    │
│      │                    │ │ Message the builder…  ⏎  ││                    │
│      │                    │ └ Stop · Take over ────────┘│                    │
└──────┴────────────────────┴─────────────────────────────┴────────────────────┘
```

- Below 1280 px the worktree panel becomes a toggle (`⌘\`) that overlays from the right.
- The tree and the panel have resizable widths, saved in localStorage.

**Phone (390×844, touch):** three screens and real navigation, no hidden panes.

1. `/workspace`: the tree as a list.
   - Repos are sticky section headers. Worktree rows are 56 px with the dot, the branch, ↑↓ and the session count. Tapping a row expands its sessions inline.
   - A filter chip row: All · Needs you · Running. "Needs you" puts waiting sessions first.
2. `/workspace/s/:runId`: the session full screen.
   - Header (44 px): back, state dot, role and task title (one line, "…"), and a ⋯ menu (Stop, End session, Take over / Hand back, Open worktree).
   - The permission chip sits under the header and scrolls away.
   - The transcript fills the screen. Tool cards are collapsed by default and are 44 px tap targets.
   - The composer is sticky at the bottom:
     - it respects `env(safe-area-inset-bottom)`, and `visualViewport` resize keeps it above the keyboard;
     - it grows to 6 lines;
     - Send is a 44 px button; a long-press on it gives "Interrupt and send".
   - A segmented control in the header switches **Transcript | Worktree**, so the worktree panel is one tap away.
3. `/workspace/w/:key`: the worktree panel full screen.
   - Tabs; a diff opens as its own screen with sideways scroll inside the diff only, plus a wrap toggle.
   - file:line links open `FileView` with the line in the middle.

Each screen keeps its scroll position on back (react-router scroll restoration keyed by route).

## 6. Tests

Following `AGENTS.md`: E2E first, artifacts committed, failure modes written before code, and unit tests only for pure pieces, written **before** the code.

**Redaction, slice 0** (`switchboard/tests/test_activity.py`, extended). `redact` is a pure function, so it is tested in isolation, with the failure modes written first:
1. **Same behaviour.** The rewritten patterns change what is hidden on some input:
   - a golden corpus pins today's `redact` output, captured from the current code **before** the rewrite. It holds every case already in `tests/test_activity.py` plus new edge cases: names with `.`/`-`/`_`, `_KEY` suffixes, quoted values, `=` vs `:`, URL user:pass with and without `@`, several secrets on one line, mixed case;
   - a differential test runs the old patterns, kept in the test file, against the new ones on a seeded generated corpus of a few thousand strings. The strings are built from the characters that matter (`A-Za-z0-9_.-=:"'/@ \n`) and the secret words. Both must give identical output.
2. **Linear time.** With the cap bypassed (the patterns called directly on 1 MiB), each of these takes under 1 s on CI:
   - dotted text (`a.b-c.` repeated);
   - JWT-like text (`eyJ…` base64url segments joined by `.`);
   - `sha512-…` lockfile integrity lines;
   - long hostnames.

   One more check: 1 MiB takes no more than 8 times as long as 256 KiB. That is a loose bound, so the test isn't flaky on CI, but cubic growth (64 times) fails it.
3. **The cap:**
   - text at or under 256 KiB is unchanged by the cap;
   - longer text ends with the marker, which gives the right count of bytes not kept, and the output is never more than the cap plus the marker;
   - a token (`ghp_…`, `sk-…`), a `NAME=value` or a `"password": "…"` that straddles the cut never appears, neither whole nor in part;
   - a private key that starts before the cut is hidden up to the marker;
   - one 1 MiB blob without whitespace becomes the marker only;
   - multi-byte characters at the cut never give broken UTF-8;
   - nothing past the cap is ever in the output.

**API, E2E world** (`switchboard/tests/e2e/`, a new `ws_harness.py` built on the Look world, which already makes real git worktrees in `look_server.py` `/_test/worktrees_world`):
- The fake runtime gains scripted `tool_result`s and an Edit with old/new strings.
- Scenarios, each writing `tests/e2e/artifacts/workspace-*.e2e.json`:
  1. `transcript-capture`: a run says a 40 KB markdown message, edits a file, and runs a command with 2 MB of output, with a fake token both inside the first 256 KB and past it. The artifact shows:
     - the message whole;
     - the edit input whole;
     - the output cut to its first 256 KiB with the redaction-limit marker, and `body_bytes` = 2 MB;
     - the token redacted where it is kept, and absent past the cap;
     - nothing in `events` beyond today's rows.
  2. `transcript-stream`: SSE resume from `Last-Event-ID`, `reset` past the backlog, a `state` frame on a turn end, a slot refused at the cap.
  3. `tree`: two repos, main plus three task worktrees, a composed task with two agents, and a leftover. It checks the states (one each of running, quiet, waiting, idle, failed), ahead/behind and the folded ended runs.
  4. `worktree-detail`: files, commits, a diff of a changed file, the diff of an unlisted path refused (404), a `file` read through a symlink refused, and checks from a PR watch.
  5. `take-over`: pause a delivery from the dashboard, send to its step run, hand back; 409 while publishing; hidden or refused for a manual task.
  6. `legacy-run`: a run with only `run.message` / `run.tool` events is served with `legacy: true`.

**Playwright** (`web-ui/e2e/look-workspace.spec.ts` in `playwright.look.config.ts`, phone and desktop, light and dark, axe, screenshots `e2e/screens/look-workspace-*.png`). Failure modes, written first:
1. a message cut, or a heading, list or box diagram mangled (a seeded 300-line recap with a box diagram is checked line by line);
2. a tool card that won't expand, or an Edit without a diff;
3. a file:line link that goes nowhere, or a path outside the worktree that becomes a link;
4. a live message that doesn't appear within 2 s, or that appears twice after a reconnect;
5. the view jumping to the bottom while the operator reads scrollback (the "Jump to latest" pill shows instead);
6. 2000 entries that make the page slow (the DOM stays under 150 rows, and scrolling to the top loads older pages);
7. a composer that the phone keyboard covers, Send under 44 px, or a message sent twice on a double tap;
8. Stop or Take over without a confirm, or Take over shown on a manual task;
9. sideways scroll of the page on a phone (only diffs and code scroll sideways);
10. a state dot that disagrees between the tree and the session header.

**Vitest** (pure, written first, each with its failure list at the top of the file):
- `markdown.test.tsx` (extended: tables, box diagrams, file links, unclosed fences, 1 MB input under 200 ms, no HTML sink);
- `transcript.test.ts` (merge pages and frames by seq, duplicates, gaps, a reset, legacy mapping);
- `diff.test.ts` (Edit old/new, CRLF, huge inputs capped with a note);
- `fileLinks.test.ts`.

**Checks:** `uv run python -m switchboard.devtools.testsel touched` per slice. CI runs the full gate.

## 7. Slices (one PR each, in order)

Fence shared-file edits with `# workspace Task <n>`.

0. **Redaction: linear patterns and a 256 KiB input cap** (§2.3).
   - Tests first: the golden corpus (captured from today's code before any change), the differential test, the timing tests on 1 MiB, and the cap tests.
   - Then rewrite `_SECRETS[2]` and `_SECRETS[1]`, and add `REDACT_CAP` with its cut and marker inside `activity.redact`.
   - Only `src/switchboard/activity.py` and `tests/test_activity.py` change. Every existing caller keeps its behaviour on input at or under 256 KiB, and none passes more today.
   - This must merge before slice 1.
1. **Transcript capture** (needs slice 0).
   - Migration 27 `run_transcript`;
   - `tool_result` on the runtime callbacks (Claude `_pump`, Codex `item/completed`, fake);
   - the writers in `RunManager`, with redaction through the capped `redact`: each tool string or result is at most 256 KiB plus the marker, and each body at most 1 MiB (§2.1);
   - the sweep and retention.
   - E2E: `transcript-capture`.
   - Nothing visible yet.
2. **Transcript read API and SSE.**
   - Generalize `EventStreams`;
   - `GET /runs/{id}/transcript`, `/{seq}/body`, `/transcript/stream`, the legacy fallback;
   - regenerate `openapi.json` and `schema.d.ts`.
   - E2E: `transcript-stream`, `legacy-run`.
3. **Session state and the tree API.**
   - `session_state`;
   - factor the worktree rows out of `worktrees_api.py`;
   - `GET /workspace/tree` with ahead/behind.
   - E2E: `tree`.
4. **Markdown upgrade.** Vitest first: tables, blockquotes, box diagrams, file links. This also improves Chat and plan pages. It can run in parallel with 1–3.
5. **Workspace shell and tree UI.**
   - The route, the rail and More entries, `WorkspaceTree`, `StateDot`, live invalidation, and the phone list with filters.
   - Look spec part 1 (failure modes 9, 10).
6. **Session view.**
   - `Transcript` with virtual scroll and stick-to-bottom, `TranscriptEntry`, `ToolCard`, `EditDiff`, the per-run SSE, find.
   - `@tanstack/react-virtual` is added here.
   - Look spec part 2 (1–6).
7. **Composer, Stop, Take over, permission chip.**
   - `POST /tasks/{id}/take-over` and `/hand-back`;
   - composed-agent routing in `/runs/{id}/send`;
   - `SessionComposer`, `PermissionChip`, the phone keyboard handling.
   - E2E: `take-over`. Look spec part 3 (7, 8).
8. **Worktree panel.**
   - `GET /worktrees/detail`, `/worktrees/diff`;
   - `WorktreePanel`, `FileDiff`, PR checks.
   - E2E: `worktree-detail`. Look screenshots.
9. **File view and links.** `GET /worktrees/file`, `FileView`, file:line links wired from markdown and diffs. Optionally a Notes tab from `task_notes`.
10. **Phone polish and the nav decision.** Scroll restoration, the segmented Transcript | Worktree switch, the safe areas, and the screenshots refreshed. Then a product review against the Orca screenshots.

Slices 0→1→2→6 are the critical path. 3→5, 4 and 8 can run in parallel once 1 has merged (8 touches only `worktrees_api.py` and new components).

## 8. Open questions for the operator

1. **"Projects" above repos.** Switchboard has repos only. Should the top level be repos (this plan), or a grouping by GitHub owner?
2. **Phone bar.** Should Workspace replace Feed in the bottom bar (Home · Workspace · Chat · More), or live in More?
3. **Retention.** Full tool I/O for 30 days after a task closes, capped at 256 KiB per tool string or result (1 MiB per body). Is that acceptable for disk, and is redacted tool output acceptable to keep at all?
4. **Take over semantics.** This plan pauses the delivery so the operator drives the run by hand, and Hand back resumes it. Should Take over also interrupt the current turn?
