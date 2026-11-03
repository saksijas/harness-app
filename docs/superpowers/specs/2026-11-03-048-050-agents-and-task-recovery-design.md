# 048 + 050: an Agents tab with a terminal look, and tasks that explain themselves and can be retried

**Date:** 2026-11-03. **Status:** design written by the agent under the operator's standing approval to work autonomously (brainstorming run self-directed: every open question answered with a default, listed in §9). No code yet.
**Roadmap items:** [048](../followups/README.md#048--an-agents-tab-for-every-agent-and-a-terminal-look-for-every-chat) and [050](../followups/README.md#050--every-task-explains-itself-and-can-be-retried-or-started-over).
**Related:** [Workspace UI spec](2026-10-28-workspace-ui.md) (transcript table, stream, `session_state`), [CLI-style chat spec](2026-10-20-cli-style-full-width-dashboard-design-chat-every-page.md) (look B, which §4 partly reverses), [047 Jam spec](2026-11-03-jam-design.md) (a jam is a manual task with runs, so it appears in Agents with no extra work).

## 1. Intent

In the operator's words:
- 048: *"I wanna be able to open agents and read properly what they are doing. Each agent that we spin up should have its slot in 'agents' and I can click and see what they are doing so I can ask questions or something. And entire chat system should be like terminal."*
- 050: *"We have those tasks but I don't see anything that describes or helps me understand what's going on, and if a task fails or is stopped I can't reset it or start all over again."*

**Success looks like:**
- Every agent started during a composed delivery, a helper request, a PR-watch check and a jam shows up in **Agents** within a second of starting (one live event, one query refetch). Asking one "what are you doing and why?" answers without a new turn in its own session.
- A failed composed or manual task shows a card such as *"Failed at agent build-2: `pytest` exited 1"* and three buttons. **Start over** gives a new task on a new branch within a few seconds, and both task pages link each other.

**Assumptions (operator may correct):** Agents is for reading and asking, the Workspace stays the place for files and diffs; the card is Core text, never model text, unless the operator presses Explain.

## 2. What exists today (investigated)

| Piece | Where | Gap |
|---|---|---|
| Runs of a task (manual, helper child, composed agent child, jam) | `runs` table, `core/service.py create_run` | `runs.task_id` is NOT NULL: agents without a task (orchestrator wakes, the PR-watch judge, the labeller) have no row |
| Full transcript of a run, page and SSE stream | `run_transcript` (migration 28), `web/transcript_api.py` | keyed by `runs(id)` only |
| State word | `web/workspace_api.py state_word / session_state` | per run only |
| Orchestrator turns | `orchestrator/agent.py` (`_attempt`, `_attempt_fresh`, `_attempt_fresh_user`), `ClaudeBrain.ask` | nothing kept but the final reply (user session) and one event per tool |
| Tool-less model calls (PR-watch judge, P5a labeller) | `core/model_call.py call_model` (judge also `ask_isolated`) | nothing kept |
| Steer a run | `POST /runs/{id}/send` (composed agents go through `compose_agents.message`) | no Ask |
| Look B chat rows (`›`, `●`, time gutter) | `components/chat/MessageRow.tsx`, `styles.css` | proportional font, no prompt glyph, no terminal mode |
| Theme choice on this device | `lib/theme.ts`, Settings > General | no look choice |
| Retry / resume | orchestrator tools only (`retry_step` as a question answer, `resume_delivery`) | nothing in the UI |

The Miner (`improve/miner.py`) never calls a model, so it is not an agent and is not listed. Eval attempts (`evals/runner.py`) run in their own throwaway instance databases in a separate CLI process, so the daemon cannot see them; they are out of scope (decision D5).

## 3. 048 part 1: one registry for every agent

### 3.1 Two sources, one list

- **Run agents**: every `runs` row. They already register themselves in `create_run` (one `run.created` event). Their role is derived in one SQL query (§3.3).
- **Session agents**: a new table for everything that is not a run. One write when it starts, one when it ends. A new kind of agent calls `agent_sessions.start(...)` and gets a slot; the UI needs no change.

### 3.2 Data (one migration, appended to `core/migrations.py`)

```sql
CREATE TABLE agent_sessions(
  id TEXT PRIMARY KEY,                -- "ag_<12 hex>"
  kind TEXT NOT NULL,                 -- orchestrator | judge | labeller | ask | explain (free text, new kinds need no migration)
  label TEXT NOT NULL,                -- "Orchestrator chat", "Orchestrator wake: task_event", "PR judge #123"
  parent_id TEXT,                     -- the agent an Ask/Explain is about (a run id or an ag_ id)
  task_id TEXT, repo TEXT,            -- when known
  account TEXT, model TEXT,
  status TEXT NOT NULL CHECK(status IN ('running', 'done', 'failed')),
  short INTEGER NOT NULL DEFAULT 0,   -- 1: a one-turn, tool-less call (listed folded, §3.4)
  cost_usd REAL,
  error TEXT,                         -- a failed session's reason, one line
  started_at TEXT NOT NULL, ended_at TEXT, last_line TEXT NOT NULL DEFAULT '');
CREATE INDEX agent_sessions_started ON agent_sessions(started_at);
CREATE INDEX agent_sessions_parent ON agent_sessions(parent_id) WHERE parent_id IS NOT NULL;
CREATE TABLE agent_transcript(        -- run_transcript's columns, keyed by agent_sessions(id)
  agent_id TEXT NOT NULL REFERENCES agent_sessions(id), seq INTEGER NOT NULL,
  at TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('user','assistant','tool_use','tool_result','system')),
  source TEXT, tool TEXT, tool_id TEXT, is_error INTEGER,
  body TEXT NOT NULL, body_bytes INTEGER NOT NULL, PRIMARY KEY(agent_id, seq));
```

`core/agent_sessions.py` owns both tables: `start(core, *, kind, label, parent_id=None, task_id=None, repo=None, account=None, model=None, short=False) -> str`, `append(core, agent_id, kind, body, **cols) -> int` (the same size and redaction rules as `core/transcript.py`, whose `text_body`/`tool_body` it reuses), `finish(core, agent_id, *, status, cost_usd=None, error=None)`, `prune(core, before)`. Each write emits one event `subject_type="agent"` (`agent.started`, `agent.ended`) so the UI's live stream refetches the list. `last_line` is updated by `append` for assistant text (`steps.clean`, first line). Rows older than `settings.transcript_keep_days` (existing, default 30) are pruned with the run transcripts. A session still `running` at daemon start is ended `failed` with error `daemon restarted` (one UPDATE in startup recovery).

### 3.3 Who writes session agents

| Agent | Where it registers | Transcript |
|---|---|---|
| Orchestrator, chat session | `Orchestrator._attempt`: one row per stored chat session id (`kv` key `agents.chat_session`), reused across user wakes, ended when the session is reset or moved | each wake: the prompt Core sent (`user`, `source="core"`), then what the brain streams |
| Orchestrator, fresh wakes (task events, questions, composed task wakes, fresh user sessions) | `_attempt_fresh`, `_attempt_fresh_user`: one row per wake, `label="Orchestrator wake: <kind>"`, `task_id` when the wake names one task | as above |
| PR-watch judge, P5a labeller | `model_call.call_model(..., agent=AgentTag(kind, label, task_id, repo))`, `short=1` | the prompt and the answer |
| Ask / Explain (§3.5) | `agent_ask.ask` | the question with its packed context, and the answer |

`ClaudeBrain.ask(prompt)` gets an optional `recorder` attribute (default `None`; the fake brains do not need it): for each `AssistantMessage` it appends text blocks (`assistant`) and tool calls (`tool_use`), for each `UserMessage` tool result block a `tool_result`. Recording never raises into the turn (it logs).

**Run role** (one query, `web/agents_api.py`): a composed agent's child task (`compose_agents.agent_id = runs.task_id`) is `agent · <capability>`; a helper child (`helper_requests.child_task_id`) is `helper · <kind>`; a task whose origin is `jam` is `jam`; a `review_stack` task is `stack review`; else `task · <mode>`.

### 3.4 API

- `GET /agents?role=&repo=&state=&limit=` → `{agents: AgentRowOut[], short: AgentRowOut[]}`. `AgentRowOut`: `id` (a run id `r_…` or `ag_…`), `source` (`run`|`session`), `role`, `label` (task title or session label), `repo`, `task_id`, `account`, `state` (the `session_state` word for runs; `running`/`ended`/`failed` for sessions), `started_at`, `ended_at`, `last_line`, `run_id` (null for sessions), `can_steer` (a live or idle run that is not closed), `cost_usd`. Live ones first (state not `ended`/`failed`), then the rest by start time, newest first; started within the last 7 days; `limit` default 200, max 500. Short sessions come in `short`, the newest 50.
- `GET /agents/{id}` → one `AgentRowOut` plus `task_id`, `parent_id`, `worktree`.
- `GET /agents/{id}/transcript?before=&limit=`, `GET /agents/{id}/transcript/stream`, `GET /agents/{id}/transcript/{seq}/body`: for a run id they are the existing run routes' functions (`transcript_api.page`, `run_feed`); for an `ag_` id the same shapes over `agent_transcript`, the state frame being the session status.

### 3.5 Ask: a side question that never touches the agent

`POST /agents/{id}/ask {"question": str (1..4000)}` → `202 {"ask_id": "ag_…"}`; the answer streams into the ask session's own transcript, which the UI opens inline (§3.6).

Core packs the context (`core/agent_ask.py`), every agent-written part through `workflow/prompting.fence`:
1. the agent's role, label, task title and brief (the task body, cut to 8 KB);
2. its transcript tail: the newest entries up to 60 KB, oldest first, tool bodies cut to 2 KB each;
3. for a run with a worktree: `git status --short` and `git diff --stat HEAD` (in a thread, 10 s timeout, cut to 8 KB);
4. the question.

The call is `model_call.call_model` (tool-less, empty temp dir, read-only egress), model `settings.agents.ask_model` (default `claude-sonnet-5-5`), timeout 120 s, `max_tokens` 2000, on the account `capacity.select_account` picks (decision D2). The system prompt says: answer from the context only, say when it does not show something, never claim to have run anything.

Limits: one open ask per agent (a second is 409 "an answer is being written"), `settings.agents.ask_per_day` (default 40) across all agents, counted from `agent_sessions` rows of kind `ask`/`explain` started today (UTC); past it 429 with the reset time. No usable account: 503 "no account can answer now".

### 3.6 The Agents tab (UI)

- Route `/agents` (today a redirect to `/tasks?view=moving`; the redirect goes) and `/agents/:id`. Nav entry **Agents** after Workspace, `g a` goes there (it said "Tasks (was Agents)"). On a phone it is under More.
- **List**: one row per agent: state dot (`StateDot`), role, label, repo, account, age, last line. Filters (role, repo, state) as chips, kept in the URL query. Live rows first. Short runs folded under **Short runs (n)**, closed by default. Rows refetch on `run.*` status events and `agent.*` events.
- **Agent view**: a header (role, label, state, account, links to the task and, for a run, the Workspace session), the 050 card (§5), the transcript (the Workspace `Transcript` component, given a transcript URL base instead of only a run id), and a composer with two modes:
  - **Ask** (default): posts to `/agents/{id}/ask`; the ask threads of this agent are listed above the composer, newest last, each opening its own transcript inline. The composer says "The agent is not interrupted."
  - **Steer**: today's `SessionComposer` send to `/runs/{id}/send`, shown only when `can_steer`, labelled "Changes what the agent does", with the existing confirm on send.
- The orchestrator chat session's view links to **Chat** for steering (the chat is how you talk to it).

## 4. 048 part 2: a terminal look

- `lib/look.ts` (as `lib/theme.ts`): `LookChoice = "auto" | "terminal" | "hybrid"`, kept on this device (`localStorage` key `sb.look`, default `auto`), applied as `<html data-look="terminal|hybrid">`; `auto` is `terminal` at `min-width: 1024px` and `hybrid` below, following resizes.
- Settings > General > **Chat look**: Auto (terminal on desktop, hybrid on phones) / Terminal / Hybrid.
- Under `[data-look="terminal"]`, the Chat thread, the Workspace transcript, the Agent view and any element with class `term-surface` (047's Jam view adds it) use the monospace stack (`ui-monospace, SFMono-Regular, Menlo, Consolas, monospace`) at 13px desktop/14px phone, line-height 1.5:
  - the agent's messages start with `●`, your messages with `❯` (dim), tool calls as `● Tool(summary)` lines with results under `⎿` in the dim colour;
  - Markdown tables get single-line borders on every cell; headings bold, no size change; code blocks no background, a left rule;
  - the composer shows a `❯` prompt glyph inside a bordered box, placeholder text dim.
- Hybrid is today's look B, unchanged. The look is CSS and two small markup hooks (`data-role` on rows, the prompt glyph span), so tests assert attributes, not pixels.

## 5. 050 part 1: the "what is going on" card

Every task page and every Agents view of a run shows a card at the top. **Core writes it from its own data, never a model.**

`GET /tasks/{id}/situation` returns `SituationOut`:
- `doing_now`: one line. Built from `web/task_stage.stage_of` (`StageOut.current` and `reason`) and `core/progress.progress` (live runs or agents, turns, elapsed). For example, *"Agent build-2 is running tests (turn 14, 6 min)"* or *"Waiting for your answer: plan approval"*.
- `done_so_far`: up to 5 lines: stages in `done`, agents in `done` with their branch, an open PR.
- `why_stopped`: present when the task or its latest run is `failed`, `stopped`, `stalled` or paused. It holds `{kind, text, command?, exit_code?, by?, at}`:
  - failed: `error_kind` and `detail` from the failure question body (`RunManager.failed`, `DeliveryEngine.fail_step`, or for a composed agent `ComposeRuntime._failed`'s notebook line). They are mapped to plain words by a fixed table, e.g. `rate_limit` → "the account hit its limit", `stalled` → "no output for N minutes", `crash` → "the agent process crashed", `policy` → "a guard refused a command".
  - `command` and `exit_code`: the newest `tool_result` with `is_error` in the run's transcript, with its `tool_use` input. Codex results carry `exit_code` (`runtimes/codex_signals.py`). For Claude Bash, the exit code is parsed from the result's "Exit code N" line when it is present. Both are shown cut to 200 characters.
  - stopped: `by` and the reason. **New:** `RunManager.stop(run_id, *, reason=None, by=None)` writes both into the `run.status` event (`by` is `operator`, `orchestrator` or `core`). Every existing caller passes its own `by`. Runs stopped before this change show "stopped (who stopped it was not recorded)".
  - paused: `workflow.paused.<wf_id>`'s `by`, `reason` and `at` (`workflow/control.py`).
- `actions`: which of **Retry**, **Resume** and **Start over** apply now (§6), each with `enabled` and a `why_not` line.

**Explain** sits on the card. It is an Ask (§3.5) with the fixed question "In five lines: what was this agent doing, what went wrong, and what would fix it?" (kind `explain`). Its answer shows under the card, marked "model summary".

The card refetches on `run.status`, `step.state`, `workflow.paused`/`resumed` and `question.*` events for the task.

## 6. 050 part 2: Retry, Resume, Start over

Three buttons on the card, each a Core action behind a confirm dialog. They are also the API `POST /tasks/{id}/retry`, `/resume` and `/start-over`, and orchestrator tools `retry_task`, `resume_task` and `start_over_task`. The tools are refused unless the orchestrator is handling the operator's own message (`_needs_user_message`). Every write checks same-origin.

**Retry**: run the failed part again on the same branch and worktree, with the failure fed in.
- Manual task with a pending failure question: answers it `{"action": "retry"}` (existing `_resume`, the same session told "The previous attempt failed (...)").
- `review_stack` step failure: answers its workflow question `{"action": "retry_step"}` (existing `apply_plan_tx`).
- Composed task, failed agent: **new** `compose_agents.respawn(manager, core, config, agent_id)` spawns a new agent with the same capability, runtime and brief. Its account is the same unless that account is limited, in which case `capacity.select_account` picks. Its checkout is the failed agent's branch, and its brief gets a fenced note: "the previous agent failed: <why_stopped.text>; <command> exited <code>". `composed` gets `retry_step` in its allowed failure actions (`workflow/kinds.py`), mapped to `respawn`.
- Limit: `settings.tasks.retry_limit` (default 3) Retries per task. Past that the button is disabled with "3 retries used: start over or ask in Chat".

**Resume**: continue a stopped or paused task where it was.
- Paused composed task: `control.resume(engine, task_id, by="operator", via="web")` (existing).
- Stalled step: the existing stall Continue (`core/stalls.py`, a `restart` step).
- Stopped manual run whose session id is known: **new** `RunManager.resume_stopped(run_id)` creates a new run on the same task. The new run resumes the old `session_id` with "You were stopped; continue from where you were." If the runtime refuses the resume, it falls back to the task prompt restated plus the transcript tail fenced as data.
- A closed task (`done`/`cancelled`) cannot be resumed; the button says "closed: use Start over".

**Start over**: a new attempt of the same brief from fresh main.
- The dialog asks **Keep the approved plan** (the default when one exists) or **Plan again**.
- Core creates a new task: same title with " (attempt N)", same repo, workflow, body or brief, origin, and Linear or GitHub issue links. For a composed task it uses `admit_composed(..., started_by="operator", brief=...)`. Keep the plan copies the old `composed_tasks` plan through `approval.record_plan_tx`, approved by `operator`. Its worktree and branch are new (`ensure_worktree` on the new task id, from the default branch).
- The old task is closed `cancelled` (`RunManager.close_task`). A `PublicationInProgress` refusal is shown as "a push is in flight: try again in a minute".
- The old task's open PRs (`compose/finish.pr_urls_of`, the delivery receipt) are closed with the comment "Superseded by <new task link>". This uses **new** `github_pr.close_pr(auth, *, slug, number, comment, runner)`, built like `edit_pr_base`. A failed PR close shows a warning but does not undo the start over.
- The two tasks link through task events `task.restarted_as {task_id}` and `task.restarted_from {task_id}`. Both task pages show the link, and the old task's card says "Started over as <title>".

## 7. Slices (one PR each, stacked within a chain)

Two chains. Each slice is one PR, and each PR is rebased on fresh main before it opens.

**Chain A (048):**
1. **A1 Registry**: migration (`agent_sessions`, `agent_transcript`), `core/agent_sessions.py`, recording in the orchestrator and in `model_call`, `GET /agents` and the transcript routes.
2. **A2 Agents tab and Ask**: `/agents` and `/agents/:id`, list, filters, short runs, agent view, `POST /agents/{id}/ask`, the Ask and Steer composer.
3. **A3 Terminal look**: `lib/look.ts`, Settings, CSS, and the markup hooks in Chat, Workspace, Agents and Jam.

**Chain B (050), after A2 (the card sits in the agent view):**
1. **B1 Situation card**: `GET /tasks/{id}/situation`, `stop(by=)` everywhere, the failing command and exit code, Explain.
2. **B2 Retry and Resume**: the API, `respawn`, `resume_stopped`, `retry_step` for composed tasks, the retry limit, the buttons.
3. **B3 Start over**: the new task, plan copy, `close_pr`, the links, and the three orchestrator tools.

## 8. Tests

- **E2E worlds** (fake runtime, fake gh, committed artifacts):
  1. a composed delivery with two agents, a helper, a PR-watch judge call and an orchestrator wake all appear in `GET /agents` with the right roles; the judge is under `short`;
  2. Ask on a running run returns an answer, and the run's own transcript gets no new rows; a second Ask while one is open is 409; the daily cap is 429;
  3. a failed manual run's card shows the error words, the failing command and its exit code; Retry answers the failure question; the run resumes the same session;
  4. a failed composed agent's Retry spawns one new agent on the old branch with the failure note; the fourth Retry is refused;
  5. a stopped manual run's Resume creates a new run that resumes the old session; a refused resume falls back to the restated prompt;
  6. Start over on a composed task with an open PR: a new task on a new branch, the plan copied and approved, the old task cancelled, the PR closed with the comment, and both links present;
  7. `stop(by=...)` from operator, orchestrator and core is shown on the card.
- **Vitest** (pure pieces, tests first): the error-kind word table, the card's action rules, the look resolver (`auto` by width), and the role chip text.
- **Playwright Look** at phone and desktop width, light and dark, with screenshots and axe: Agents list, agent view with an Ask thread, a failed task's card with the three buttons, and Chat in the terminal and hybrid looks.

## 9. Decisions made by the agent (operator may override)

| # | Decision | Why |
|---|---|---|
| D1 | Agents lists runs and a new `agent_sessions` table (orchestrator turns, judge, labeller, asks) instead of forcing every agent into `runs` | `runs.task_id` is NOT NULL and run rows carry workflow meaning; a side table keeps both clean |
| D2 | Ask uses a tool-less `call_model` with packed context on the account the capacity scheduler picks, model `claude-sonnet-5-5` | cheap, never touches the asked agent's session or account |
| D3 | Ask cap: one open per agent, 40 per day across all | the operator watches token use |
| D4 | Tool-less one-turn calls (PR judge, labeller) are listed folded under "Short runs" | answers the item's open question without hiding them |
| D5 | Eval attempts and the Miner are not listed | evals run in a separate process and database; the Miner calls no model |
| D6 | Look `auto`: terminal at ≥1024 px, hybrid below; a setting picks either everywhere; stored per device | the roadmap default; the 2026-10-20 phone readability concern stands |
| D7 | The card is Core text; the model only speaks through Explain, marked as such | the operator asked to understand what is going on; Core data cannot hallucinate |
| D8 | Retry limit 3 per task, then the button is disabled with a reason | the roadmap default |
| D9 | Start over offers "Keep the approved plan" first, "Plan again" second | the roadmap default |
| D10 | Start over closes the old task and its open PRs with a "Superseded by" comment | one live attempt per brief; the history stays |
| D11 | Who stopped a run is recorded from now on only; older runs say it was not recorded | no backfill source exists |
| D12 | Retry, Resume and Start over are also orchestrator tools, only on the operator's own message | the roadmap idea; keeps the Rule of Two |
