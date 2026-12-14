# Switchboard

Phone-first orchestration of coding agents. You talk to an orchestrator agent over
Telegram; it creates tasks and starts Claude agents, each in its own git worktree. Every
question or permission request an agent raises reaches your phone as a Telegram message
with buttons (and the dashboard); the run blocks until that exact question is answered.

Status: **v1.1.0** (see the [CHANGELOG](../CHANGELOG.md); v1.0.0 was the first release, and
v1.1.0 adds [yolo mode and permission grants](#yolo-mode),
[approval cards](#approval-cards-chat-and-telegram), the PR watcher, GitHub issues intake,
helper agents, evals, the learning loop and the rebuilt dashboard): milestone
**M4S** (security hardening, the Rule of Two: per-role network namespaces with allowlisting
proxies on a server, offline validation, CI config behind the operator's allow, pinned
MCP servers, fixed tool profiles, repo instructions as data from a trusted commit, a pre-PR
exfiltration scan; see [Security](#security)), on top of M4b's read-only review of an existing stack of GitHub PRs (see
[Stack review](#stack-review-m4b)), M4L's Linear issues as delivery briefs,
with journaled write-back (see [Linear intake](#linear-intake-m4l)), Phase 2b's GitHub issues the same way (see [GitHub issues intake](#github-issues-intake-phase-2b)), M4's automatic delivery (a chat
request becomes a planned, approved, built, validated, independently reviewed pull
request; see [Deliveries](#deliveries-m4)), M3c's account login, health checks, cooldowns,
"retry on another account", GitHub repo registration and laptop home read confinement,
M3b's personas, task modes and repo-native agent setup, M3a's runtime foundation (Codex
workers, one writer per task workspace, versioned schema migrations) and M2b's
dashboard, Telegram, orchestrator, worker isolation and deployment. M4R's stall recovery,
caps and hooks (see [Stalls, caps and hooks](#stalls-caps-and-hooks-m4r)) and M5's opt-in
LangGraph executor (see [Workflow executor](#workflow-executor-m5); the default stays
Python) sit on top of those.

- Design: [docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md](../docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md); M4: [delivery design](../docs/superpowers/specs/2026-10-04-switchboard-m4-delivery-design.md); M4L: [Linear intake design](../docs/superpowers/specs/2026-10-04-switchboard-m4l-linear-intake-design.md); M4b: [stack review design](../docs/superpowers/specs/2026-10-04-switchboard-m4b-stack-review-design.md); M4S: [security design](../docs/superpowers/specs/2026-10-05-switchboard-m4s-security-design.md); M5: [LangGraph design](../docs/superpowers/specs/2026-10-04-switchboard-m5-langgraph-design.md); repolish: [design](../docs/superpowers/specs/2026-10-08-switchboard-repolish-design.md)
- Plans: [M1](../docs/superpowers/plans/2026-09-30-switchboard-m1-core.md), [M2](../docs/superpowers/plans/2026-09-30-switchboard-m2-telegram-orchestrator.md), [M2b](../docs/superpowers/plans/2026-10-01-switchboard-m2b-dashboard.md), [M3a](../docs/superpowers/plans/2026-10-01-switchboard-m3a-runtime-foundation.md), [M3b](../docs/superpowers/plans/2026-10-02-switchboard-m3b-personas.md), [M3c](../docs/superpowers/plans/2026-10-02-switchboard-m3c-accounts-repos.md), [M4](../docs/superpowers/plans/2026-10-04-switchboard-m4-delivery.md), [M4L](../docs/superpowers/plans/2026-10-04-switchboard-m4l-linear-intake.md), [M4b](../docs/superpowers/plans/2026-10-04-switchboard-m4b-stack-review.md), [M4S](../docs/superpowers/plans/2026-10-05-switchboard-m4s-security.md), [M5](../docs/superpowers/plans/2026-10-04-switchboard-m5-langgraph.md), repolish [Phases 0-1](../docs/superpowers/plans/2026-10-08-switchboard-repolish-p01.md) and [Phases 2-5](../docs/superpowers/plans/2026-10-08-switchboard-repolish-p25.md)
- Roadmap: [docs/superpowers/specs/2026-10-01-switchboard-roadmap.md](../docs/superpowers/specs/2026-10-01-switchboard-roadmap.md)
- What was built, decisions and open issues: execution records for [M1](../docs/superpowers/plans/2026-09-30-switchboard-m1-core-execution.md), [M2](../docs/superpowers/plans/2026-09-30-switchboard-m2-telegram-orchestrator-execution.md), [M2b](../docs/superpowers/plans/2026-10-01-switchboard-m2b-dashboard-execution.md), [M3a](../docs/superpowers/plans/2026-10-01-switchboard-m3a-runtime-foundation-execution.md), [M3b](../docs/superpowers/plans/2026-10-02-switchboard-m3b-personas-execution.md), [M3c](../docs/superpowers/plans/2026-10-02-switchboard-m3c-accounts-repos-execution.md), [M4](../docs/superpowers/plans/2026-10-04-switchboard-m4-delivery-execution.md), [M4L](../docs/superpowers/plans/2026-10-04-switchboard-m4l-linear-intake-execution.md), [M4b](../docs/superpowers/plans/2026-10-04-switchboard-m4b-stack-review-execution.md), [M4S](../docs/superpowers/plans/2026-10-05-switchboard-m4s-security-execution.md) and [M5](../docs/superpowers/plans/2026-10-04-switchboard-m5-langgraph-execution.md); repolish [Phases 0-1](../docs/superpowers/plans/2026-10-08-switchboard-repolish-p01-execution.md) and [Phases 2-5](../docs/superpowers/plans/2026-10-08-switchboard-repolish-p25-execution.md)
- Deploying on a server: [deploy/README.md](deploy/README.md)

## How it works

- **Core** (`src/switchboard/core/`) owns all state in one SQLite file: tasks, runs,
  questions, messages, accounts and an append-only event log. Answers are
  compare-and-set, so the first answer from any channel wins.
- **RunManager** starts tasks in per-task worktrees (branch `sb/<task_id>`), picks an
  account with free capacity, queues tasks when none is free, detects stalled runs, and
  recovers runs after a restart.
- **Claude runtime** (`src/switchboard/runtimes/claude.py`) runs each task as a Claude
  Agent SDK session. AskUserQuestion calls become decision questions; tool calls outside
  the auto-allow policy become permission questions.
- **Telegram** (`src/switchboard/channels/`) long-polls the bot (no webhook). Questions
  arrive as one plain-text message with buttons (Allow/Deny, the failure actions, or the
  options of a single-choice question) and a link to the web page; a tap or a reply
  answers through core, with no model in between. `/status`, `/inbox` and
  `/stop <run_id>` bypass the orchestrator; any other text goes to it. At most one
  message per second is sent, and long text is cut with a link to the web page.
  A question or plan gate with design mockups sends them first as photos (one, or an
  album of up to 8; SVG and HTML drawn by a headless Chrome or Chromium, see
  `mockups:` in `config.example/switchboard.yaml`), then the text with a
  "🖼 N mockups above" or "on the dashboard" line.
- **Orchestrator** (`src/switchboard/orchestrator/`) is one long-lived Claude session
  with a closed tool list (`status`, `create_task`, `reorder_queue`, `start_run`,
  `send_to_run`, `interrupt_run`, `stop_run`, `close_task`, `reply_to_user`, and since
  M4 `answer_question`, `escalate_question`, since M4b `create_stack_review` and
  `rerun_stack_review`, and `watch_pr`, `pr_watch_status`, `sync_repo`, `github_read`,
  `push_branch`, since 031 `open_task` and a composed task's tools; 031 Task 14 removed
  `create_delivery`, `deliver_linear_issue`, `deliver_github_issue` and
  `amend_delivery` with Deliver) plus
  read-only Read/Glob/Grep inside your repos. It wakes for your messages and when runs
  go idle, with a status snapshot each time. It cannot answer permission, approval,
  decision or failure questions, nor resume a run that has one pending: those come to
  you directly from core. The only questions it may answer are workers' routine
  questions, which only Deliver's steps asked (none since 031 Task 14). What it may do depends on what woke it
  (M4 final security review, enforced in the tools): starting work (`create_task` with
  `start`, `start_run`) and closing a delivery need a wake caused by your message (with a
  known message id), and since M4S so do steering a run (`send_to_run`, `interrupt_run`,
  `stop_run`), queueing a task (`create_task` with `queue`) and closing a task that has an
  open run or a worktree on disk (see [Security](#security)); during a routine question's wake (or a merged wake holding one)
  only `status`, `answer_question`, `escalate_question` and `reply_to_user` run, and it
  may answer a routine question only in that question's own wake or while handling your
  message. It has no shell and no GitHub of its own: `sync_repo` has Core fetch a
  registered repo's default branch and fast-forward the clone (never a merge, reset or
  force; a diverged branch, uncommitted tracked changes or an unknown repo are refused),
  `github_read` has Core read one PR or issue of a registered repo through the
  allowlisted read-only `gh` calls (its text fenced, capped at 20 KB), and `watch_pr`
  hands a PR to the PR watcher. `sync_repo` and `watch_pr` need your message;
  `github_read` only reads. Workers never push; `push_branch` has Core push a
  manual task's committed `sb/<task>` branch to an `sb/*` branch with your GitHub
  login, **without asking you**. The floor: no secret (Deliver's pre-PR scan), no
  force-push, nothing to `main` or the default branch. Agent or CI configuration always
  asks you once: an Allow/Deny question per commit (Telegram, the task card, the
  Inbox); Allow pushes exactly that commit, Deny nothing. It refuses
  protected branches and open deliveries' branches. Other scan findings do not block
  your own request; the Feed notice lists them. Uncommitted files are never pushed. One
  attempt, no retry loop. It posts a quiet Feed item naming the open PR of that
  branch. From a worker's event it acts only for a manual task you started, only to
  its own `sb/<task>`, and any finding refuses (see [HOW-IT-WORKS](../HOW-IT-WORKS.md)).
  The status snapshot lists routine question ids only, never their text. Its
  session id is kept across restarts. After two consecutive
  errors on one event the session is reset and re-seeded (you are told); while it keeps
  failing you get a single "orchestrator is unavailable" note, and a "recovered" note
  once it works again. Your messages that arrive during such an outage are kept, not
  dropped: they are handled (flagged as a retry) once it recovers, or after a restart.
- **Web** (`src/switchboard/web/`) serves a typed JSON API under `/api` (including
  `POST /api/chat` to the orchestrator and the live event stream
  `GET /api/events/stream`), the chat's attachments (`POST /api/attachments?name=…`
  takes a file of any type as the raw body, at most 20 MB, 413 over it;
  `GET /api/attachments/{id}` serves it, inline only for PNG, JPEG, GIF and WebP;
  `DELETE /api/attachments/{id}` drops an upload not yet sent; `POST /api/chat`
  sends at most 10 `attachment_ids`), design mockups (`GET /api/mockups/{id}`: the copy
  Core took of a file an agent named under `.switchboard/mockups/`, served under a
  sandboxing CSP; `QuestionOut.mockups` and `PlanVersionOut.mockups` list them), the
  dashboard under `/app/`, and the M1 phone pages
  (`/inbox`, `/q/<id>`, `/run/<id>`, `/task/<id>`, `/new`). Every request must carry
  `Tailscale-User-Login` matching your login, which `tailscale serve` adds (see
  [Access](#access)).
- **Dashboard** (`web-ui/`, React + Vite + TypeScript): the laptop and phone UI, built
  once and served by the daemon (see [Dashboard](#dashboard)).

## Runtimes

A task runs on one of two runtimes, each with accounts of its own provider in
`accounts.yaml`. Since M3b the task's persona decides the runtime (see
[Personas](#personas-modes-and-repo-native-setup)); a `runtime` passed to the API or the
orchestrator only has to agree with it. The M1 `/new` page starts Claude tasks.

- **Claude** (`runtimes/claude.py`): the Claude Agent SDK. On the server it runs as
  `sbworker` (`worker_cli`); model from `claude_model`.
- **Codex** (`runtimes/codex.py`): `codex app-server --listen stdio://` over JSON-RPC,
  one child per run; model from `codex_model` (unset = Codex's own default). On the
  server it runs as its own user `sbcodex` through `codex_worker_cli` /
  `codex_worker_user`; on a laptop (`codex_cli`, default `codex`) it runs as you and the
  read risk documented in [deploy/README.md](deploy/README.md) ("Codex isolation")
  remains. Codex runs with approval policy `on-request` and the `workspace-write`
  sandbox limited to the worktree (and the repo's `.git`), network off, web search off
  (M4S), `/tmp` and
  `$TMPDIR` excluded; each run's `TMPDIR` is its own `<worktree>/.switchboard/tmp`. A
  read-only role (plan, review) gets the `read-only` sandbox instead (see below).
  Approvals become permission questions. A Codex command approval asks to run the
  command outside the sandbox (network on, writes beyond the worktree), so it is never
  auto-allowed: `auto_allow_commands` applies to Claude only. File changes inside the
  worktree are auto-allowed like Claude's; network and sandbox-widening requests are
  always declined; an approval Codex withdraws (`serverRequest/resolved`) is cancelled
  on Home.

Both runtimes produce the same callbacks (`runtimes/base.py`: `RunSpec` in,
`RuntimeCallbacks` out), so questions, activity and stall detection do not care which
one runs.

**One writer per workspace.** A task has one worktree and at most one run on it. A
second start of the same task is refused (`already has a run in progress`: HTTP 409,
tool error, or a skipped queue pump tick); so is a start on a runtime the daemon does
not have (409 / tool error). Claims are journaled in the `reservations`
table and as `reservation.*` task events, and reconciled at startup, so a crash
between the claim and the run never blocks the task for good.

**Schema.** `store.SCHEMA` is frozen; every later change is an entry in
`core/migrations.py` keyed on `PRAGMA user_version` (additive only, one transaction per
migration). A database newer than the code is refused with a clear error.

## Personas, modes and repo-native setup

**Personas** are editable worker profiles stored in the database: name, role (`plan`,
`build`, `review`, `review_stack`, `qa`), runtime, model (blank = the runtime default),
effort, instructions (the role text), skills, plugins, capability and preferred
accounts. Four presets are seeded once per database: **Planner** (Claude, read-only),
**Builder** (Claude, build), **Reviewer** (Codex, read-only) and **Stack Reviewer**
(Claude, read-only). After that the database is the source of truth: edit them on the
dashboard's Personas page (`/app/personas`) or through `/api/personas`. A renamed,
edited or archived preset is never recreated. Personas are archived, never deleted: an
archived persona cannot be chosen for a new task, but a task that already names it still
runs with it. Each run stores a **snapshot** of its persona and of its composed setup
when it starts, so an edit affects future runs only (a resumed run, also after a
restart, keeps its snapshot). A persona's role cannot change while a task that is not
done or cancelled names it (409 with the count): archive it and create a new one.

**Modes.** A task has a mode: `deliver | plan | code | review | review_stack`. Existing
(pre-M3b) tasks are `code`. The mode picks the role (`plan` needs a `plan` persona,
`code`/`deliver` a `build` one or a `qa` one, `review` a `review` one, `review_stack` a
`review_stack` one); the persona picks runtime, model and instructions. Without an
explicit persona a task gets the mode's first non-archived persona, preferring one
whose runtime has a configured account (with no Codex account, a Claude review persona
you created beats the Codex Reviewer). Capability is the stricter of the two: `plan`,
`review` and `review_stack` are read-only whatever the persona says. A `qa` persona may have either capability. A pre-M3b `code` task with no
persona now runs as the Builder (Claude); a pre-M3b Codex task keeps running with no
persona unless a Codex `build` (or `qa`) persona exists.

**Plan mode: Plan ready and Open docs PR.** A manual `plan` task's Planner is read-only,
so its design and plan go in `.switchboard/plan.md` (its instructions say so, and that a
skill's "write the spec to docs and commit" step means that file). When the run goes idle
with a readable plan (no symlink, at most 1 MiB), Home and the Inbox read **Plan ready**
with the task's title and open the task; with Telegram set up, one notice goes there per
new plan content (keyed by its sha256, so a re-idle without changes stays quiet). The task
page (and the run page's Result) shows the plan as plain text, read live through
`GET /api/tasks/{id}/plan/live`. **Open docs PR** on the task page (it asks first) has
Core, never the agent, commit the plan to `<plan_docs_dir>/<YYYY-MM-DD>-<slug>.md` (the
slug from the plan's first `#` heading, else the task title) on `sb/<task>-plan` off the
default branch, push it and open a draft PR titled with the heading
(`POST /api/tasks/{id}/plan/docs-pr`). It reuses the publish step's parts: the
secret-class scan over the file, title and body (a finding refuses, nothing pushed), the
explicit-refspec push with no force, and the same listing that keeps one PR per branch. A
second click adds a commit to the same branch and PR; an unchanged plan pushes nothing.
The PR shows as a row on the task page. A repo without `github:`, or a task without a
plan, is refused in plain words. `plan_docs_dir` in `repos.yaml` is optional (a relative
path inside the repo, no `..`); without it the repo's own rule in its root `AGENTS.md`
or `CLAUDE.md` (e.g. "plans under docs/superpowers/plans/") decides, else
`docs/superpowers/specs` when the default branch has that folder, else `docs/plans`.
A composed task's build agent is told the same folder, and its plan approval checks it.

**Role capabilities** are enforced in code, not by prompt text:

- `build`: the M2 policy (edits in the worktree and `auto_allow_commands` are
  auto-allowed). Changes from M2: `Skill` tool calls with a plain skill name are
  auto-allowed (both capabilities), and edits under `.codex/` and `.agents/` now ask, like
  `.claude/` and `.git`. Since M4S build runs get the same in-process `PreToolUse` hook
  as read-only runs, so a repo's `permissions.allow` (`Bash(curl:*)`, `WebFetch`) cannot
  pre-approve a call.
- `read_only`: writes only under `<worktree>/.switchboard/` (plans, notes, reviews;
  `.switchboard/` is excluded from git through `info/exclude`). Every other edit is
  denied, not asked; an existing artifact must be a plain file with one link (no
  symlink, no hard link to source). Bash is auto-allowed only for a short read-only list
  with per-command allowed options (no `grep -r`; `rg` searches recursively); anything
  else goes to you. Claude: an in-process `PreToolUse` hook plus `can_use_tool`, so a
  repo's own `permissions.allow` cannot widen the role. Codex: the `read-only` kernel
  sandbox (`sandboxPolicy: readOnly`): commands write nothing at all, not even the run's
  private `TMPDIR`. File-change approvals inside `.switchboard/` are accepted, and Codex
  applies them outside the sandbox, so that path check is the only limit; anything else
  is declined with a run note. A command approval is titled "... can write product
  source".

**Repo first, as data (M4S).** The repository's own instructions (`CLAUDE.md`,
`.claude/CLAUDE.md`, `AGENTS.md`, `AGENTS.override.md`, `.claude/rules/*.md` and the
role's mapped `SKILL.md`) still reach every agent, but Core reads them at a trusted
commit (a delivery's start SHA, a stack review's trusted merge base, the default branch
for a manual run) and gives them to the agent fenced as `repo_instructions_untrusted`
(at most 32 KiB per file, about 40 000 characters in all). Nothing loads from the
checkout itself, which a builder or a PR author can write: Claude sessions of every role
pass `setting_sources=[]` (so no `CLAUDE.md`, rules, skills, project settings `env` or
hooks load) and turn auto-memory off; Codex threads mark the checkout and the repository
untrusted (`project_doc_max_bytes = 0`, `skills.include_instructions = false`). Before
M4S the checkout's setup loaded as the CLIs load it (the project setting source).
Switchboard adds the role on top and never sets `skills=`. In `repos.yaml`:

```yaml
repos:
  - alias: platform
    path: /srv/switchboard/repos/platform
    roles: {plan: platform-spec, build: platform-implement, review: platform-review}
    allow_mcp: false
```

`roles:` maps a persona role to the repo's own skill; the run is told to use it and the
persona's fallback skills and plugins are dropped. Since M4S the mapped `SKILL.md` reaches
the agent inside the `repo_instructions_untrusted` fence, read at the trusted commit, for
both runtimes. `enabledPlugins: false` in the repo's `.claude/settings.json` turns a
persona plugin off. Repo hooks no longer run (no project settings load); the run's Setup
and `switchboard repo setup [ALIAS]` still report them, and a hook whose binary is missing
is still a warning (doctor PASS with WARNING), an open item of M4S.

**System prompt.** Every new Claude session gets Claude Code's own system prompt (the
SDK's `claude_code` preset) with the composed instructions appended: persona text, the
repo-first rule, the mapped repo skill or the persona's skills, and the read-only rule.
M2 and M3a workers ran with an empty system prompt (the SDK sends
`--system-prompt ""` for `system_prompt=None`); a resumed pre-M3b session keeps its old
options. Codex gets the same composed text as `developerInstructions`.

**MCP is off by default** (`allow_mcp: false` per repo). Claude runs always use
`--strict-mcp-config`, so the repo's `.mcp.json` (and user and plugin MCP servers) are
ignored. Codex runs turn off every MCP server of every layer of Codex's own
configuration (read with `config/read`; the run is refused if that view cannot be read
or has a shape Switchboard does not know), the account's own `config.toml` included since
M4S, post a run note naming what was turned off, and send
`features.skill_mcp_dependency_install = false`. With `allow_mcp: true` (M4S) only the
servers you pinned with `switchboard repo mcp-pin <alias>` load, after a check of their
definition and command file at every start (see [Security](#security)). MCP tool calls
are never auto-allowed.

<!-- 049 Task 12 -->
**Install an MCP server from chat (049).** Ask the orchestrator ("install the Sentry MCP
for the jam on app"): its `install_mcp` tool drafts the server from a URL, an absolute
command, a pasted `.mcp.json` snippet (its values are dropped; rotate a secret you pasted)
or an npm/PyPI package (an `npx`/`uvx` line becomes one: Core installs it with
`--ignore-scripts` / wheels only under `<state_dir>/mcp-packages/` at an exact version and
pins the binary). Only your own message starts one, and it must name the server, its host or
its package. A card in Chat shows what will run, one password field per env or header key and
the tools Core's probe listed; **Approve** pins it (`mcp_pins`, under `@orchestrator`,
`@jam:<alias>` or `@builders:<alias>`) and the scope's next Claude session loads it, checked
against the pin at every open. Read-only tools (`readOnlyHint`) run unasked, every other tool
asks. Values live in a 0600 file per install, never in chat, the database, events or the API.
`remove_mcp` drafts a removal on the same card; Settings → Integrations lists what is
installed and `switchboard doctor` checks it (`mcp installs`). Claude only (a Codex run gets a
note); OAuth servers are not supported yet. Migration 33.
<!-- end 049 Task 12 -->

**Plugins** come only from the operator-owned `plugin_dir` (`switchboard.yaml`; Claude
only, loaded with `--plugin-dir`). A plugin is rejected if it has `hooks/`, `.mcp.json`
or a root `settings.json`, if its `plugin.json` declares `hooks`, `mcpServers` or
`lspServers`, if a Markdown file's frontmatter declares hooks or MCP servers, or if a
symlink points outside it. The stock `superpowers` plugin ships `hooks/` and is
therefore rejected as installed: copy it without hooks (deploy/README.md, Plugins). A
plugin that cannot load is dropped from the run with a reason (shown in the run's
Setup); a resumed run re-checks its plugins. Codex personas take no plugins.

**Codex trust (M4S: untrusted by design).** Codex reads a repo's `AGENTS.md`,
`.codex/config.toml` and skills only for a trusted project. Every Codex thread now marks
the checkout and the repository untrusted, which beats an account's own `trusted` entry,
so none of them load from a checkout; the agent gets the base branch's `AGENTS.md` as data.
No trust entry is needed: `switchboard codex-trust` still prints the old blocks, but adding
them changes nothing, and doctor's `codex trust <repo>/<account>` passes with "untrusted by
design". A managed or unknown config layer that trusts the repo refuses the run.

**Dashboard and orchestrator.** New task has a Mode select and a Persona select (filtered
to what fits the mode; the server derives the runtime from the persona). Run detail has
a Setup section: persona, mapped repo skill and whether the runtime sees it, plugins
loaded and dropped with reasons, the MCP policy, warnings, the repo's setup and the
instructions sent. The orchestrator's `create_task` takes `mode` and `persona` (by
name), and its status snapshot lists the personas (at most 20, with `personas_total`)
and the mode and persona of each queued task and run.

**Accounts.** A runtime with no account configured is refused when a task is created
(422; nothing is created). When every configured account of a provider is disabled
(`unusable`) or cooling down, that is capacity, not a refusal: "Start now" queues the
task (201 with a `note` saying it waits for a usable account) and the queue keeps it
queued until `switchboard account enable`, a re-login the health check verifies, or the
cooldown ending makes one usable. The
queue is FIFO per runtime: a task waiting for an account of its runtime (disabled,
cooling down or busy) holds back only that runtime's later tasks, and the other
runtime's tasks keep starting. When every global run slot is taken, the whole queue
waits in order.

## Native tasks (091)

<!-- 091 docs -->
A native task is one long-lived Claude session in a worktree of the repo, set up the way your own terminal session is. Switchboard starts or resumes it, wakes it when a review, a CI result or a merge lands, carries its questions to you and shows where each task stands. It does not compose the steps. A repo uses it with `task_mode: native`; composed tasks stay the default, and a task keeps its kind for life.

```yaml
# repos.yaml
- alias: app
  task_mode: native                      # composed (default) | native
  agent_setup_from: ~/Repos/example/app  # the original checkout, whose .claude is linked in
  reviewers: [ana-dev]                   # who its PRs ask; open_task(reviewers=[...]) overrides
# switchboard.yaml
native:
  default_mode: composed        # what a repo without task_mode uses
  user_setup_from: ~/.claude    # your hooks, agents, commands, rules, CLAUDE.md and skills
  plugins: [superpowers@superpowers-marketplace]   # your installs, loaded whole, hooks included
  model: null                   # else claude_model
  effort: null
  agent_reviewers: [harness-reviewer]   # logins that may wake a session besides OWNER/MEMBER/COLLABORATOR
  ping_reviewers: true          # one Slack DM per reviewer per PR
```

`task_mode`, `agent_setup_from` and the whole `native:` block are edited by hand. The orchestrator's `change_config` refuses them, because they decide where a full-access session loads code from. Claude only; a Codex native lane is not built.

**Before you switch a repo: protect its default branch.** Turn on branch protection on the default branch (required reviews, no force push, no deletion) before you set `task_mode: native`, set so that your own login cannot bypass it (the session pushes and calls GitHub as you; admin bypass, or a rule you may skip, lets it through). Native mode is for private repos whose writers you trust. The floor below stops mistakes and lexically disguised pushes to the default branch, force pushes, deleted branches and commits that were not scanned. A session that deliberately runs code to evade it (a script file, an obfuscated `gh pr merge`) can still push or merge. Branch protection is the wall behind the floor, and Switchboard does not check for it yet.

**What the session gets.** The repo's `.claude` (and `.mcp.json`, `CLAUDE.local.md` when git ignores them) from `agent_setup_from`, linked entry by entry into the worktree, without `worktrees`, `logs` and `*.lock`; a tracked entry wins, and the links are kept out of `git status`. Your user-level setup from `native.user_setup_from`, linked into the run's account directory without replacing anything it has, and the plugins named in `native.plugins`, loaded whole from your own installs. Your `hooks` and `env` from its `settings.json` ride in through `--settings`. Setting sources `user`, `project` and `local`, all tools, `AskUserQuestion`, full access and skip-permissions, the repo's `.mcp.json` and your servers plus Switchboard's `park` tool. It publishes with your own `git` credential helper and `gh` login. The system prompt is Claude Code's own plus a short task protocol: understand, design (brainstorming, then a plan), publish the plan PR and request the reviewers, address reviews, build when the plan is approved, ask you only for a decision that is yours, and park when it waits.

**What the lane drops and keeps.** Dropped: persona tool lists and prompts, the fenced repo-instructions block, strict MCP, the plugin scan, the hook guard and env check, Core-only publishing, the plan-approval question, `review.required_before_pr`, the QA hand-off, and the orchestrator's turn cap. Kept: the floor, the launch guard (two tasks cannot share a branch), the env scrub of Switchboard's secrets, the daily and weekly caps, transcripts, and the stall checker (it skips a parked task).

**The floor.** Two parts, one rule set: no force push, no push to the default branch, no delete, no push of a secret, and no `gh pr merge` (merging is yours).
- A command reader on the session's Bash calls, built on the Pair publish guard in a native mode. It reads each line with Core's lexer and refuses a line it cannot read only when the line carries a publishing word (push, merge but not merge-base, `gh api`, graphql and the like), with the rule and the reason. Read-only lines (`git diff $(git merge-base ...)`, `gh api repos/{owner}/{repo}/...`, a commit message that names `core.hooksPath`) are not its. A GraphQL mutation is allowed, and recorded, only when everything it calls is one of `resolveReviewThread`, `unresolveReviewThread`, `addPullRequestReviewThreadReply`, `addComment`, `requestReviews`, `markPullRequestReadyForReview`, `convertPullRequestToDraft` and `minimizeComment`; any other mutation is refused as a merge. A query is a read. It owns merges and the visible ways to switch the hook off.
- A `pre-push` hook Switchboard installs for each native worktree in `<state dir>/native/hooks/<task id>/`, set through the session's git environment. It sees what git is about to send, whatever the spelling, and refuses a push to the default branch, a force push or delete, a ref that is not a branch, a remote that is not the repo's origin and a commit that carries a secret or could not be scanned. The repo's own hooks still run after it.
- Git config: only `branch.<name>.remote` and `branch.<name>.merge` writes are allowed (a session's `git push -u` must not lock out the next task). Any other write to the shared config, and any remote edit, is refused.
- Switching the hook off in plain sight is refused: `--no-verify`, a hooks path in `-c` or `--config-env`, a `GIT_CONFIG*` variable, an unset `GIT_*` variable, and a command that drops the environment (`env -i`, `env -`, `env --ignore-environment`, `exec -c`). A script that does the same is out of the reader's sight; branch protection is the wall.
- What the floor does not cover (the trust boundary). The session reads more than the PR wakes hand it: the Linear issue, the links in it and anywhere else (web tools are on), and PR comments the wake filter ignores; any of that can carry instructions. A plain command outside the floor's rules still runs as you: `gh workflow run`, `gh release create`, `gh pr review --approve` on another PR, `gh secret set`, closing PRs, `gh auth token`. Only branch protection your own login cannot bypass stands behind it.

**Wakes.** Each PR the session opens is recorded with a role: **plan** when every changed file is under `docs/`, under the repo's `plan_docs_dir`, or is any `.md` file, else **implementation**; a PR whose head the session's own pushes did not send (as the pre-push hook recorded them) is not recorded. The PR watcher turns what it finds into wakes, one message at a time, deduplicated by event. A wake resumes the same session.
- Who can wake it: a review or comment from a person with an OWNER, MEMBER or COLLABORATOR association (which includes read-only org members), or a login in `native.agent_reviewers`. Never the PR's author (the session, which posts as your `gh` login) and never Switchboard's own login. Anyone else is shown on the task and wakes nothing.
- Starting the build: a person's approval of the plan PR, or the plan PR's merge. An agent reviewer's approval (or a bot's) is delivered as an ordinary review and does not start it. You cannot approve your own session's plan PR on GitHub (it is authored by your login): merge the plan PR, or tell the session to build through the orchestrator (`message_agent`).
- Also woken by: failed CI on the head, a conflict with the base, a PR merged or closed (a merged plan PR starts the build; a plan PR closed without merge is reported as such; an implementation PR merged or closed is reported), and your message through the orchestrator or the task page. A passing CI run or an approval of an implementation PR wakes nothing; the task reads "ready to merge".
- A wake never restarts a run you or the orchestrator stopped; it waits, with the reason shown on the task. Under stop-all only your own messages get through.
- Closing: a task closes when at least one implementation PR is merged and none is open. The plan PR is ignored. A task that never opened a PR is closed by you.
- A session that goes idle without parking or asking gets one nudge, then shows **Needs you: stopped without a reason** with one Telegram notice.

**Status and notices.** The task card shows one phase, first match wins: `Done` (the task is closed); `Ready to merge` (an open implementation PR, and every open one is approved with checks passed); `In review` (an open implementation PR); `Building` (the plan is approved, or the task is direct); `Plan in review` (an open plan PR); else `Designing`. `Fixing` replaces the phase while the session works on a turn a wake began. `Needs you: <why>` replaces both and comes from these sources, in this order: an open question (its summary, up to 120 characters), the session stopping without a reason, the newest wake that could not be delivered (its reason, until a later delivery), a park nothing can end (the session parked with `operator` in `waiting_on`, or with no PR watch running and no wake waiting; its park reason, with one Telegram notice per park), and, while the task has no run, why its start failed (the newest `native.start_failed` or `native.setup_failed` reason). A start that fails is answered as `not started: <reason>` by `open_task`, `create_task`, the dashboard form and both issue intakes; the task stays and its Start retries. Neither shows on a closed task. The phase is read from stored rows, never from GitHub. Four notices, one Telegram line each, once per PR, through the attention gate: `Plan PR opened: <url>`; `PR opened: <url>` (an implementation PR, and any PR that was a draft and turns ready); `Plan approved by <login>; building: <task title>` (`the merge` stands for the login when the plan PR was merged before anyone approved it); `Ready to merge: <url>`. The operator's own chat gets each open native task in `status` (`native`: phase, fixing, needs_you and each PR with its role, state, review and checks), so "eta", "give me the PR links" and "what's approved but not merged" are answered from it.

**Review ping.** When a non-draft native PR is recorded (or a recorded draft is marked ready), each reviewer gets one Slack DM, as you, with the link and the PR title. One per reviewer per PR, ever: the My PRs page's four-hour repeat window is not used. No Slack token, no Slack match for a login, or a Slack error means no ping and one `native.ping_skipped` event per reviewer, with the reason; nothing asks and nothing retries.

**Orchestrator.** `open_task` on a native repo admits a native task and starts the session with your final prompt, the Linear issue, the reviewers and `direct` when you waived the plan. A native session starts only on your own act: an issue someone else labelled (with `require_own_label: false`) is admitted as a draft with the intake's "waiting for you" notice, and starts on your Start. `create_issue(team, title, description)` creates a Linear issue; `team` is a key or a name. Linear team keys and issue identifiers may start with a digit (`1ALL-4708`). `message_agent`, `stop_agent`, `ask_operator` and the read tools work as before; `spawn_agent`, `request_plan_approval`, `open_pr`, `finish` and `wait_for` refuse on a native task: "<tool> does not apply: <task> is a native task and its own session drives it. Use message_agent to tell it something." Start over of a native task is refused; open a new task.

**Left out of this round:** a Codex native lane, removing the composed flow, auto-merge and Switchboard's own Linear write-back. See [the follow-ups](../docs/superpowers/followups/README.md).

Spec: `docs/superpowers/specs/2026-11-25-091-native-tasks-design.md`. Plan: `docs/superpowers/plans/2026-11-25-091-native-tasks.md`.
<!-- end 091 docs -->

## Accounts and repos (M3c)

**Logging in.** `switchboard account login <alias>` runs the provider's own login in your
terminal (on a server as the worker user that owns the account directory, through the
wrappers; Codex there uses `codex login --device-auth`), then probes it and records the
login's fingerprint. A second alias logged into the same provider account is flagged
`duplicate login`; an alias whose login changed since it was verified is `login changed`.
Neither is picked until fixed. Each status comes with one `fix:` command
(deploy/README.md, step 5, has the table).

**Health checks.** The daemon probes every account once at startup and every
`health_interval_minutes` (default 30), in the background (startup never waits), each
probe under `probe_timeout_seconds`. Claude: `claude auth status --json` plus the
account's `oauthAccount.accountUuid`; Codex: `account/read` (whose email is the
fingerprint: two workspaces on one email are not told apart) and
`account/rateLimits/read`. Only a definite "not logged in" disables an account; a
timeout or garbage is a `probe error` and changes nothing. A probe-confirmed logout is
re-enabled by the monitor once a later probe sees the account logged in again; a login
failure judged from a run's error text alone waits for you (`account login` / `enable`).
Notices reach you on Telegram (or the Chat page).

**Cooldowns.** A rate limit is probed first (a logout is not a limit), then typed
`weekly`, `session` (5-hour) or `other`. Reset times come from Codex's
`account/rateLimits/read` or Claude's 429 text; a time without a zone is your local zone,
stored as UTC. Session cooldowns end within 5 hours, the others within 8 days; without a
usable time: 7 days, 1 hour, 30 minutes. A cooldown only ever extends; a repeated limit
without a reset time doubles the last one.

**Selection.** Accounts at or above `usage_skip_percent` (default 90; Codex reports usage,
Claude does not) are passed over while another is under it, and the least used still
runs when all are over. Why each other account was not picked goes into the run's events
and into the "waiting for a usable account" note.

<!-- 078 -->**Orchestrator replay after a limit reset.** While every Claude account the
orchestrator can use is at its limit, its wakes are kept instead of dropped: user
messages (as before) and every wake Core can re-derive (`run_idle`, `task_start_failed`,
`question`, merged `events`, `routine_question`, `plan_run`, composed `task_event`). The
non-user ones are stored in the kv key `orch.kept_wakes`, so a restart replays them too.
A limit hit mid-turn arms a timer at that account's reset (+5 s; it checks again at
least hourly); when it fires and any account is usable the kept wakes are replayed,
after dropping each whose subject moved on (task closed, question answered, run no longer
idle or idle since a later turn, failed task no longer a draft), each kept over 12
hours ago, and duplicates (folded already when kept; at most 200 kept, the oldest
dropped). The all-down timer replays nothing while no account is usable. One
quiet Feed notice (never Telegram) says "Recovered after the <account> limit reset:
replayed N wakes (M dropped as stale)." `orchestrator_replay_after_limit` (default
`true`) turns it off: then only user messages and composed task wakes are kept, in
memory.<!-- end 078 -->

<!-- fullaccess accounts -->**Fallback.** `account_fallback` (default `true`): no delivery
step waits while any account is free. With none of the persona's runtime's accounts
ready, the step runs on a ready account of the other runtime, with that runtime's default
model (`claude_model` / `codex_model`); a checkout that already ran on one runtime stays
on it. A review prefers an account the build never used, then the other runtime, and
last the builder's own account in a fresh session (its verdict records the
`review.same_account` workflow event). Each fallback is a `run.account_fallback` event:
the wanted runtime, the runtime and account it got, `same_account`, `cause`
(`capacity`, `workspace` or `unavailable`) and why the others were refused. Cooldowns and usage
windows past their reset time count as reset. Set it to `false` to keep the strict
waits.<!-- end fullaccess accounts -->

<!-- 038 -->**Reviewer fallback.** A composed review agent on Codex runs on Claude, on an
account no build agent of its task used (the author's only when no other is free), when
every Codex account is out (disabled, cooling down, over the usage limit), when Codex's
only free accounts are `shared`, or after `review.fallback_after_min` (default 10) of
waiting for a busy one; a running review waiting for Codex's limit to reset moves after
the same wait (a new review agent of the same commit). It is marked "same-vendor
review" (title, notebook, situation card, the GitHub review body). A review pinned to an
account never moves. `review.fallback: wait` keeps the wait. Mark an account another tool
also drains as shared, for example:

```yaml
# accounts.yaml
- alias: codex-a
  provider: codex
  config_dir: /path/to/codex-a
  shared: true
  shared_reason: the jo-reviewer PR bot uses the same ChatGPT account
```

`switchboard doctor` then prints `review fallback  codex-a: shared with another tool (…);
reviews prefer Claude`.<!-- end 038 -->

<!-- CC8 -->**No "shall I…?" at turn end.** When a build or plan turn (a composed build
agent, a manual build run, a planner) ends asking permission ("Shall I add tests?",
"Want me to…", "Let me know if you want me to…"), listing options without picking one, or
recommending something it did not do, Core sends one message into the same session:
"You ended by asking permission for work that's in scope. Decide and do it now, or say
exactly what you need from the operator and why only they can decide." At most once a turn
and three times a run (five, with a stronger text, when no dashboard is open); recorded
as a `run.nudged` event. Reviewers, read agents, helpers, jams, a turn that asked through
AskUserQuestion and a run with a pending question are never nudged. It is no orchestrator
wake. Off with:

```yaml
turn_end:
  nudge: false            # default true
  max_nudges_per_run: 3
  max_nudges_away: 5
```
<!-- end CC8 -->

<!-- 029 -->**A pass that admits a failure is not a pass.** When a composed review agent
approves but its own text admits a failure ("could not verify the migration", "fails on
CI", "pre-existing bug", "caveat", "skipped"), Core does not accept it: the verdict tool
answers, in the same session, with the line quoted, asking for a finding or an
explanation. The next verdict is taken as it is; one that still admits a failure (or a
bounce left unanswered, or a third on the task) is shown flagged "admits" in the
notebook, on the situation card and on GitHub (no `verdict: approve` line), never as a
clean approve. A failure 028 classified as inherited is fine. A builder whose summary says
"all tests pass" next to an admitted failure gets one message too. No orchestrator wake;
`admission.bounced` / `admission.outcome` events count it. Off with:

```yaml
review:
  admission_check: false   # default true
```
<!-- end 029 -->

<!-- CC4 -->**The review pipeline in code (off by default).** With it on, Core triages a
composed review's diff into risk buckets and lists their checklist items in the reviewer's
prompt. The verdict reports each one in `checked`. Core sends a verdict with findings back
once, in the same session, to refute them. It drops findings below confidence 0.5, records
an unproven Critical as Important, and forces a third pass when nothing was found while
items are unchecked. A finding's plain-words summary comes first. On with:

```yaml
review:
  pipeline: true   # default false
```
<!-- end CC4 -->

<!-- 069 -->**The review loop guard (off by default).** On a re-review, Core declines a
non-blocking finding on code unchanged since the task's first reviewed head (no changed
line near it, no changed name it mentions, not a repeat), with a reason. Critical,
security, data-loss, money and failing-test findings are never declined. The task card
lists each decline with Reopen, which sends it to the orchestrator. On with:

```yaml
review:
  loop_guard: true   # default false
```
<!-- end 069 -->

<!-- 076 -->**Review before PR (per repo, off by default).** A composed task's `open_pr` is
refused until a review agent's latest verdict at the PR head's SHA passed: an approve that
does not admit a failure, or `changes` with only process demands. An approve of an older
SHA is stale, and a `changes` at the head refuses until a review of a new head passes. Each
PR of a stack needs a review of its own head. The refusal names the SHA and the
`checkout_ref` to review. Core's plan tasks (013) are exempt; 076b reviews them. On in `repos.yaml`:

```yaml
repos:
  - alias: app
    review:
      required_before_pr: true   # default false
```
<!-- end 076 -->

<!-- 076b -->**A review per plan task before its PR (per repo, off by default).** When Core runs a
plan's tasks (013), it pushes each task's branch and then spawns a composed review agent at
that pushed head. The task shows `reviewing`, and its PR opens only once a review of its own
passes that head. Another task's review never counts, even at the same commit. On a `changes`,
Core sends the findings to that task's own builder, and the builder's next push is reviewed again.
Once the `review.github_rounds` cap is used up, or on an escalate or an approve that admits a
failure, the task is parked (`failed`, no PR) and the operator is asked one question. The tick
re-checks every `reviewing` task, so a verdict that lands across a restart is still acted on.
On in `repos.yaml`:

```yaml
repos:
  - alias: app
    review:
      per_plan_task: true   # default false
```
<!-- end 076b -->

<!-- 002a -->**Reviewer-fix (off by default).** A composed review's `changes` verdict may carry a
small mechanical `fix` for the findings it names: a diff of at most 3 files and 50 changed lines that only modifies files
already in the change, never agent config. The reviewer stays read-only. Core builds the fix
as a separate commit on the reviewed head (author `Switchboard reviewer-fix`). It writes
nothing in any worktree. The notebook tells the orchestrator which idle build agent
fast-forwards to it, and a fresh review checks only the fix. A fix out of bounds is refused:
no commit is built, and its findings go to the builder as ordinary findings. On with:

```yaml
review:
  reviewer_fix: true   # default false
```
<!-- end 002a -->

<!-- 071 -->**The merge lane.** A task's reviewed PR has a Merge button on its PR row. Press it
once and Core carries the PR in: it checks the head, merges main in when the PR is behind,
waits for the required checks, and then merges with the first allowed method (or enqueues
the PR in a merge queue). A press still waiting after 10 minutes shows "⚠ Merge blocked" and
its reason. Agents never merge. The settings are `pr_watch.merge_lane` (default true),
`merge_blocked_minutes` (10) and `merge_lease_minutes` (6).
<!-- end 071 -->

<!-- 042 -->**A code graph for builders and planners.** A repo with `code_graph: true` in
`repos.yaml` (`add_repo` writes it) gives its Claude builders, planners and composed build
and read agents graphify's MCP server (`code_graph`: `query_graph`, `get_node`,
`get_neighbors`, `get_community`, `god_nodes`, `graph_stats`, `shortest_path`) over a
structural graph of their own worktree, built with no model (`GRAPHIFY_BACKEND=none`) into
`graphify-out/` (git-excluded). Core rebuilds it under a lock when the code changed, at
most once per `rebuild_debounce_s` (a crew knob). Reviewers, helpers, Scout, jams, Codex
and orchestrator wakes never get it. Install graphify once; without it a run just has no
graph and `switchboard doctor`'s `code graph` line says why:

```bash
uv tool install --force 'graphifyy[mcp]==0.9.32'
```

```yaml
code_graph:
  enabled: true            # default
  rebuild_debounce_s: 30   # 10..300
```
`runs.code_graph` (1 loaded, 0 offered but unavailable) lets Spend compare tokens per build
with and without it.
<!-- end 042 -->

<!-- review-outcome learning -->**What the reviews were worth.** When a 055 review
conversation ends (and again at the merge), Core records each finding's outcome: `fixed`,
`withdrawn` (the reviewer dropped it after the builder disagreed: a likely false
positive), `stood`, or `late` (first raised in a later round on a file round 1 already
saw: missed earlier), with severity, file kind and the reviewer's runtime and account.
054's nightly crew batch gets the false-positive rate, miss rate, rounds per PR and review
tokens per merged PR, in total and per reviewer runtime, plus 029's admission bounces.
The weekly brief lists the top withdrawn and late patterns with PR links (Home shows a
summary card):

```bash
switchboard review learn --config ... [--week 2026-W45] [--out docs/protocol/learning/2026-W45.md]
```

Nothing rewrites review instructions: changes still come only as crew rule proposals you
approve.
<!-- end review-outcome learning -->
<!-- 079 -->
**Reviewer wiki (079, off by default).** Dated fact pages with sources, in their own git
repository under `<state>/pr-review/data/wiki`. Edit pages there, then commit through the
gate; a change that fails a check is set aside in `git stash`, never committed. With
`pr-review.yaml` `wiki: true` (the 077 reviewer) or `wiki.builder: true` (composed build
agents), up to 5 committed pages picked for the PR or brief go into the prompt, fenced:

```bash
switchboard wiki init --config ...
switchboard wiki check --config ...
switchboard wiki commit -m "what changed" --config ...
switchboard wiki select --repo platform --path src/pricing/fee.ts --text "fee floor" --config ...
```
<!-- end 079 -->

**Retry on another account.** A run that fails on a rate limit or a login problem gets
a failure question that also offers "Retry on another account" (dashboard: a button that
opens one button per account; Telegram: one button meaning the best other account). It
is only ever your choice. The run stays on its runtime and keeps its worktree; a Claude
session's transcript is copied to the new account (on a server through `claude-worker
--sb-session-copy`; moving back appends), a Codex run starts a fresh thread with a
handoff prompt. Messages you send during the move are delivered after it; a restart
mid-move asks you again instead of resuming on the old account.

**GitHub and repos.** GitHub is the daemon's alone: `gh` with its own `gh_config_dir`
(0700, the daemon user's), used only by Core's git (clone; since M4 a delivery's fetch
and push) and Core's `gh pr` calls, through `gh auth git-credential`; every `GH_*` / `GITHUB_*` variable is scrubbed from workers and
the gh dir is denied to their sandbox. `switchboard repo add owner/name` (or Settings >
Add repo on the dashboard) clones into `repos_root`, hardens the clone and appends it to
the repo list, which the daemon re-reads within about 10 seconds. On a server the list
lives at `repos_file` (e.g. `/var/lib/switchboard/repos.yaml`) so `/etc/switchboard` stays
root-owned, and no task starts on a new repo until root ran the two `chattr +i` lines
that `repo add` and the dashboard print. <!-- 041 -->The orchestrator registers a repo only
with `add_repo`, on your own message, when the message or a Linear issue it links names
the GitHub repo, and only one the daemon's GitHub login can push to: Core clones it over
its own git path (`<state>/git/remote.gitconfig`), writes `validation: {commands: []}`
and, on that new entry only, `linear_team` when no repo has the team yet; `full_access`,
`yolo` and `auto_approve_plan` are inherited. It never adds a repo a worker asked for.<!-- end 041 -->

<!-- M3c github login -->
**GitHub login.** `switchboard github login --config <dir>` signs the daemon in: it picks
`gh_config_dir` (default: `/srv/switchboard/gh` on a server, `<state dir>/gh` on a
laptop), creates it 0700, runs gh's own login there (browser or one-time code, works over
SSH; no `GH_TOKEN` / `GITHUB_TOKEN` passed on), verifies it, prints `signed in as
<login>` (never the token) and adds `gh_config_dir` to `switchboard.yaml`, or prints the
line to add when the file is root's. On a server run it as the daemon user (`sudo -u
switchboard switchboard github login`); root and other users are refused with that
command. `switchboard github status` shows the login, scopes and problems with `fix:`
lines; `switchboard github logout --yes` signs out and keeps the directory. Settings on
the dashboard shows "GitHub: signed in as …" or the command to run (`GET /api/github`);
the login never goes through the browser. Doctor's GitHub fix line is the same command.
<!-- end M3c github login -->

**Laptop read confinement.** Without `worker_user`, `home_confinement: auto` (default)
gives Claude's sandboxed Bash `denyRead` on your home with `allowRead` for worktrees,
registered repos, toolchain directories and `home_read_allow`; credential locations
(`~/.ssh`, `~/.aws`, `~/.claude`, `~/.codex`, `~/.config/gh`, ...) stay denied inside
them. Best effort: the CLI's own tools, Codex and the macOS Keychain are not confined.
`switchboard doctor --canary` proves the deny with one real sandboxed `cat` (one model
turn); deploy/README.md, "Appendix: laptop mode", has the details.

## Deliveries (M4, retired)

<!-- 031 Task 14 -->
Deliver, the fixed plan -> plan gate -> build -> validate -> review -> publish recipe,
is gone: composed tasks ([Composed tasks (design B)](#composed-tasks-design-b)) replace
it. Its prompt texts are kept as reference in `docs/reference/deliver-prompts/`. What
remains:

- **New work.** Asking in chat for work "delivered as a PR" makes the orchestrator call
  `open_task` (`create_delivery`, `deliver_linear_issue`, `deliver_github_issue` and
  `amend_delivery` are removed). The dashboard's New task **Deliver** mode
  (`POST /api/tasks` with `mode: "deliver"`) admits a composed task, and
  `POST /api/tasks/<id>/start-delivery` starts a composed draft (422 with reason and
  fix; 409 when the task is not a draft composed task).
- **Open deliveries at the upgrade.** The first boot of this build cancels every open
  delivery (draft, active or waiting for you): its runs are stopped, its questions
  cancelled, and one Unread "deliver.retired" item lists the tasks. Its worktree, its
  branch and its PR are kept (the startup sweep skips them), so you can reopen the work
  as a composed task (`open_task` with `target`) or clean it up on the Worktrees page.
  Its Linear or GitHub issue hears nothing of the retirement and stays linked to the
  cancelled task, so `open_task` with that `issue` refuses it ("already delivered"):
  reopen it with `target` (its branch or PR), which keeps no issue link.
- **History.** Finished deliveries read as history: the task page's timeline, Home's PR
  links, the report and the digest still show them, and no engine path starts them.
  `GET /api/workflows/<id>`, `GET /api/workflows/<id>/candidates`,
  `GET /api/workflows/<id>/publication` and `GET /api/workflows/<id>/outputs/<id>`
  serve their rows; the plan edit route and the plan page's decisions are gone.
- **Settings.** The `delivery:` block is still read where its keys still act:
  `max_correction_cycles` is a composed task's cycle cap, `codex_routine_tool` gates
  `request_agent` for Codex runs, `output_retries` an agent step's output follow-ups
  (stack review), `executor` and `graph_saves` the stack review's executor, and
  `check_worker_cli` the validation sandbox. `fixup_cap` and `rebuild_cap` act on nothing.
- **The plan gate.** A composed task's plan is approved through the orchestrator's
  question to you, or at once by `auto_approve_plan` (see
  [Auto-approve plans](#auto-approve-plans)).
<!-- end 031 Task 14 -->

## Linear intake (M4L)

Linear issues become composed tasks (031 Task 14; Deliver's deliveries before, see
[Composed tasks](#composed-tasks-design-b)), with the issue as the goal instead of the
chat. The "delivery" wording below is the intake's. Core polls
Linear (`src/switchboard/linear/`, migration 5: `linear_issues`, `linear_ops`); nothing
reaches Switchboard from Linear except through that poll, and Linear never controls a
delivery once it runs.

**Setup.** Linear is off until `linear_config_dir` is set in `switchboard.yaml`:

```bash
switchboard linear login --config DIR      # laptop: asks for the key without echo
sudo -u switchboard /opt/switchboard/app/switchboard/.venv/bin/switchboard linear login \
  --config /etc/switchboard                # server: as the daemon user (deploy/README.md, step 6c)
switchboard linear status --config DIR     # who the key is, the mapping, the last poll
switchboard linear logout --yes --config DIR   # moves the key aside; revoke it in Linear too
```

`linear login` takes a personal API key (linear.app → Settings → Security & access →
Personal API keys), asked without echo or read from one line of stdin with
`--key-stdin` (never from argv or the environment), asks Linear who it belongs to, and
only then writes it to `<linear_config_dir>/api_key` (0600 in a 0700 dir; default
`/srv/switchboard/linear` on a server, `<state dir>/linear` on a laptop). An existing
key is moved aside (`api_key.replaced-<stamp>`), never deleted; `logout` moves it to
`api_key.disabled-<stamp>`. It prints the Linear user and workspace, never the key, and
adds `linear_config_dir` to `switchboard.yaml` (or prints the line when the file is
root's). On a server root and every user but the daemon user are refused with the exact
`sudo -u` command. Restart the daemon once to turn Linear on; after that the key is
read on every poll, so a new key needs no restart. Then give each repo that should take
Linear work its team in the repo list: `linear_team: ENG` and, when two repos share a
team, `linear_project: <name or id>`. A repo without `linear_team` never gets Linear
work. The key is the gh token's twin: `LINEAR_*` and `SWITCHBOARD_LINEAR_*` are
scrubbed from every worker, the dir is denied to the sandboxes (and masked in
`check-worker`), and `lin_api_…` is redacted from activity.

**How the label works.** Every `linear.poll_seconds` (60) Switchboard asks Linear for
open issues **assigned to the key's user** that carry the label **`switchboard`**
(`linear.label`, any case). Each is routed to exactly one repo by `linear_team` /
`linear_project` (none or several: "unroutable", with the fix). Then:

- the key's own user added the label (read from the issue's history) → planning starts
  by itself (`linear.auto_start`). Planning is read-only and the plan gate always asks,
  so this costs tokens, never code.
- someone else added it, or the history cannot tell (too long, renamed label) →
  **needs you**: a **Start** button on Home and one Telegram notice. With
  `linear.require_own_label: false` any labelled, assigned issue starts (weaker: anyone
  who can label and assign in your workspace starts planning).
- <!-- 041 -->with `linear.auto_start: true` and `linear.require_own_label: false`, open
  issues assigned to the key's user **without** the label are taken too (Linear only).
  An issue of a team mapped to no repo stays unroutable for the poller; in chat,
  `open_task` with `issue` and `repo` (after `add_repo` when needed) starts it in the
  repo the issue or your message names.<!-- end 041 -->
- at most `linear.max_open` (3) Linear deliveries are open at once (draft, active or
  waiting for you); further issues wait for a slot, oldest first, with no task made
  (counted on the Settings card, not listed under *Needs you*).
- one delivery per issue, ever (the database enforces it); a cancelled delivery's issue
  is not picked up again.

You can also pick any issue of a mapped team without the label or assignee: paste
`ENG-123`, its UUID or its `linear.app/<your workspace>/issue/...` URL into New task's
**From Linear** (`POST /api/linear/deliver`), or say "deliver ENG-123" in chat (the
orchestrator's `open_task` with `issue`, which runs only while handling your message;
in any other wake it is refused). A pick or **Start** that is refused (no free slot, an
unmapped team, M4's admission checks) stores nothing: the refusal, with its fix, is the
answer, and a row waiting for you keeps waiting. A labelled issue that cannot start
(unroutable, or refused by M4's admission checks) is listed with its reason and fix and
re-checked every poll, so fixing the repo list lets it through; one that is closed,
unlabelled or unassigned in Linear meanwhile leaves the list.

**The brief.** Core captures the issue once, at admission: title, description and the
newest `linear.max_comments` (30) comments with their authors ("(you)" for the key's
user, "(bot)" for bots), without Switchboard's own comments, empty ones or system
entries, capped (description 20 000, comment 4 000, total 30 000 characters; "N earlier
comments omitted"). It is anyone-in-the-workspace text, so agents see it only inside a
`brief_linear_issue_untrusted` data fence, and the task title they, the orchestrator and
the Telegram plan gate see is Switchboard's own "Linear issue ENG-123" (the real title
stays inside the fence; the dashboard shows it as plain text). Switchboard never fetches
a URL from an issue. An edit after capture is flagged, never acted on: the task and plan
pages say "The Linear issue changed after the brief was captured (…)"; use Request
changes at the plan gate to take it in. An issue moved to Done, unassigned or unlabelled
during a delivery gets a banner too, and the delivery continues.

**What is written back.** Only at three milestones, journaled like M4's publication
(each operation recorded before it is sent, reconciled before any retry, exactly once;
1, 2, 4, 8, 16 minutes between attempts, `failed` after 6 with a **Retry** button on the
task page):

| milestone | on the issue |
| --- | --- |
| plan approved | a comment (the plan summary and up to 10 acceptance criteria, in code blocks) and the state `linear.started_state` ("In Progress"); Deliver's only, so not written since 031 Task 14 |
| PR opened | the PR attached ("PR #n: <title>", "Ready for review" / "Draft" / "Draft — not approved …"), a comment with the URL, and the state `linear.review_state` ("In Review"), except for a not-approved draft |
| stopped (cancelled or taken over) after a plan-approved write-back reached Linear | one comment, no state change |

Nothing is written at pickup, at the plan gate or per review round. Comments are posted
as the key's user and start with **Switchboard**; their ids are derived from a secret
of this install, and an id someone else took fails the operation visibly. State moves
are forward only (never backwards, never Done; a missing state name or an issue already
further is `skipped` with the reason). `linear.write_back: false` writes nothing,
`linear.write_state: false` only comments. Linear trouble never holds up a delivery:
it still ends with its PR, and the write-backs follow when Linear answers. The PR body's
identity block says `brief source linear ENG-123 (<issue url>)`; no magic words, and
other identifiers of a configured team key (case-sensitive) and `linear.app/` links in
the PR title and agent-written text (fenced summaries and code-span paths included)
are broken so Linear's GitHub integration cannot link or close them (validation
commands, check names, the identity block and every non-Linear PR body are left
exactly as M4 writes them). A commit message naming another
issue of a configured team, or any linear.app link, is sent back to the builder as a
fix-up.

**What reaches Telegram.** No new milestone messages: the plan gate (headed "🧭 Linear
issue ENG-123 · delivery") and "PR opened" are M4's. Added: one notice per issue that
needs you ("Linear ENG-123 (labelled by Ana) is waiting for you: <link>") or cannot
start ("Linear ENG-123 was not started: <reason>. Fix: <fix>."), and one per rejected
key ("Linear rejected the API key; Switchboard stopped reading Linear. Fix: switchboard
linear login"). A rejected key (HTTP 401 or `AUTHENTICATION_ERROR`, confirmed by a
second "who am I" query) pauses polling and write-back until the key file changes in any
way (a new key, or the same key written again by `linear login`) or you press **Poll
now**. A permission refusal (`FORBIDDEN`, HTTP 403) is about one request: that
write-back fails with a Retry button, or that issue is refused with the reason. Outages
and rate limits back off (doubling from the poll interval up to 30 minutes, never
earlier than Linear's reset time). "PR opened" for a Linear delivery names the issue:
"PR opened for ENG-123: …".

**Dashboard and API.** Settings has a **Linear** card ("Linear: signed in as …", the
last and next poll and backoff, the issues waiting for a slot, the repo → team (project)
mapping table, **Poll now**, or the login command when off); Home's *Needs you* has
**From Linear** (Start, and the reasons issues cannot start), and a Linear delivery's
plan gate there is "Linear issue ENG-123"; a Linear task's
page shows "From Linear ENG-123", the changed/detached banners and its write-back rows;
New task has **From Linear**. The orchestrator's status snapshot lists Linear
identifiers only (open, waiting, needs you).

- `GET /api/linear`: status (`on`, signed in, viewer, workspace, last and next poll,
  error, backoff, open / max open, waiting); with Linear off, how to turn it on
- `GET /api/linear/issues`: the issues Switchboard has seen, with intake state, reason,
  fix and task
- `POST /api/linear/issues/<id>/start`: start an issue that needs you (201; 409 without
  a slot)
- `POST /api/linear/deliver`: the manual pick (`{issue, start}`)
- `POST /api/linear/poll`: poll now (409 while a poll runs)
- `POST /api/linear/ops/<id>/retry`: retry a failed write-back
- `GET /api/tasks/<id>`: a Linear task also has `linear` (identifier, intake, URL,
  changes, detached, write-back ops); `GET /api/repos` has each repo's `linear_team` and
  `linear_project`

With Linear off every route but `GET /api/linear` is 409 "Linear is off".

## GitHub issues intake (Phase 2b)

GitHub issues become composed tasks (031 Task 14; Deliver's deliveries before, see
[Composed tasks](#composed-tasks-design-b)), started from an issue instead of a chat
message or a Linear issue. The code is `src/switchboard/github_issues/` (migration 17: `gh_issues`,
`gh_issue_ops`, `tasks.github_issue`). It talks to GitHub only through the daemon's `gh`
login: every call is a read through an allowlist, plus one write, **posting an issue
comment**. Switchboard never closes, edits or labels an issue.

**Setup.** It is off until you turn it on in `switchboard.yaml` and per repo:

```
switchboard github login --config DIR     # the daemon's gh login; sets gh_config_dir
# switchboard.yaml
github_issues:
  enabled: true
# repos.yaml, on each repo that takes issues (it also needs `github: owner/name`)
github_issues: true
switchboard github issues status --config DIR   # is the intake healthy (reads only)
```

`switchboard github issues status` prints the same lines as doctor's `github issues`
checks (Issues turned on, the label, the operator login, push permission, the base
branch), the last poll, any backoff or pause and failed comment ops. Exit 0 means nothing
is failing (a WARN is not); exit 1 means a FAIL line or a pause. Every WARN or FAIL ends
with `; fix: ...`. `github_issues.enabled` without `gh_config_dir` is refused at startup.

**What is picked up.** Every `github_issues.poll_seconds` (60) Switchboard lists the open
issues of each enabled repo that carry `github_issues.label` (`switchboard`) and are
assigned to the operator (`operator_login`, default: the gh login). Pull requests are
dropped. Then:

- the label's actor is read from the issue's events. If the operator added it, planning
  starts by itself (`auto_start`). If someone else did, or the history is unclear or too
  long, the issue waits for you (`require_own_label`); press Start;
- at most `max_open` (3) GitHub deliveries are open at once; more issues wait for a slot;
- one issue is never delivered twice: a replayed poll or a Start racing a poll adopts the
  existing task;
- an issue closed, unassigned, unlabelled or edited after the brief was captured never
  changes the running delivery. It shows as a note on the task;
- or name an issue yourself: `owner/repo#12`, `alias#12` or an issue URL, through the
  API (`POST /api/github-issues/deliver`) or in chat (the orchestrator's
  `open_task` with `issue`, which works only while it handles your message; in any other
  wake it refuses and creates nothing).

**What agents read.** The issue title, body, comments, labels and logins are written by
anyone who can touch the repo, so they reach agents only inside a
`brief_github_issue_untrusted` fence, never as instructions. Hidden HTML comments are
removed (with a note), the fence's own delimiters are neutralised and the caps apply
(`body_cap_chars`, `comment_cap_chars`, `brief_cap_chars`). Only the newest
`max_comments` (30) comments from collaborators are included (`comments_from`), with a
note of how many were left out. The orchestrator and Telegram see only the fixed label
`GitHub issue owner/repo#12` (the task's `agent_title`), never the issue's own title. The
dashboard shows the captured brief to you as plain text, never rendered as markdown or HTML.

**What Switchboard writes back.** With `write_back` on (default), one comment per
milestone, each carrying a hidden marker so a retry or a restart never posts it twice:

| Milestone | Comment |
| --- | --- |
| plan approved | the plan summary and up to 10 acceptance criteria, in code blocks; Deliver's only, so not written since 031 Task 14 |
| PR opened | the PR link, and whether merging closes the issue |
| stopped (after a plan comment was sent) | one line: no pull request will follow |

A lost answer is checked against the marker before posting again. After 6 failed
attempts (about 31 minutes of GitHub trouble) a comment is `failed` and waits for you:
`POST /api/github-issues/ops/<id>/retry`. A delivery never waits for GitHub: it ends with
its PR, and pending comments follow when GitHub answers. A rate limit waits (a secondary
limit with no stated wait: 15 minutes); a rejected gh login pauses polling and comments
with one notice until the login changes (`switchboard github login`).

**Closing the issue.** The PR body carries one line written by Switchboard, `Closes #N`
(`Refs #N` for a draft that review did not approve, or with `close_via_pr: false`), so
merging closes the issue. GitHub closes only on a merge to the default branch; when the PR
targets another base, the "PR opened" comment says the issue will not close
automatically. No agent
text can close anything: closing words, `#N` and `@login` in agent text are broken, and
**every delivery's commit messages are refused at the freeze** (reason `github_refs`) if
they close any issue, including the delivery's own. Above 1,000 commits the check
refuses too ("squash the branch"). The builder is sent back to reword.

**Settings** (`github_issues:` in `switchboard.yaml`; per repo `github_issues: true`):

| Field | Default | Meaning |
| --- | --- | --- |
| `enabled` | false | the intake runs |
| `label` | `switchboard` | the opt-in label |
| `operator_login` | the gh login | who must be assigned and add the label |
| `poll_seconds` | 60 | poll interval (15 to 3600) |
| `auto_start` | true | start planning without a tap |
| `require_own_label` | true | auto-start only when the operator added the label |
| `max_open` | 3 | open GitHub deliveries at once (1 to 20) |
| `max_comments` | 30 | newest comments in the brief (0 to 100) |
| `comments_from` | `collaborators` | `collaborators` or `all` |
| `write_back` | true | post the milestone comments |
| `comment_dashboard_link` | false | add the task's dashboard link to each comment (it names your private host, so it is off by default) |
| `close_via_pr` | true | `Closes #N` in the PR body |
| `body_cap_chars` | 20000 | cap on the issue body (at least 200) |
| `comment_cap_chars` | 4000 | cap on one comment (at least 200) |
| `brief_cap_chars` | 30000 | cap on the whole brief (at least 200) |

**API.** `GET /api/github-issues` (on or off, with the fix, last and next poll, backoff or
pause), `GET /api/github-issues/issues`, `POST /api/github-issues/issues/<node_id>/start`,
`POST /api/github-issues/deliver` (`{issue, start}`), `POST /api/github-issues/poll`,
`POST /api/github-issues/ops/<id>/retry`. With the intake off every route but the first
is 409 "GitHub issues are off". Live checks: `tests/live/test_p2b_live.py` (L1 to L6,
needs a scratch repo; see the roadmap's L-P2b).

## Stack review (M4b)

Stack reviews: give Switchboard an existing stack of GitHub pull requests (each PR built
on the one below it) and it reviews each PR on its own, then the whole stack, and
shows the findings per PR and across the stack. It is **read-only on GitHub**: it
never pushes, comments, approves or merges, and never runs the PRs' code. A stack
review is a second workflow kind (`review_stack`) on M4's engine (migration 6:
`stack_reviews`, `stack_snapshots`, `stack_snapshot_prs`, `stack_findings`); the code is
in `src/switchboard/workflow/stack/`.

**How to request one.** Paste full `https://github.com/<owner>/<repo>/pull/<n>` links,
**bottom first** (the PR on the default branch first), 1 to `stack_review.max_prs` (8),
all in one registered repo (`switchboard repo add`), with the daemon's gh login
(`switchboard github login`). A single PR is allowed (no whole-stack run then).

- **Dashboard**: New task, mode **Review stack**: paste the links ("Pull request links,
  bottom of the stack first"), check the **Order** preview, optionally pick the
  per-PR and whole-stack reviewer, then **Review**. A refusal shows its reason and
  `Fix:`; a wrong order offers a "Use #11, #12, #13" button that only reorders the
  links (you press Review again).
- **Chat**: "review this stack: <links>". The orchestrator calls `create_stack_review`
  with your order and never reorders it; on a wrong order it tells you the suggested
  order and asks before retrying. `rerun_stack_review` reruns a finished one. Like
  `open_task`, both start work only while handling your message, and one
  message makes at most one stack review.
- **CLI**: `switchboard stack-review add <url>… [--repo ALIAS] [--persona-pr NAME]
  [--persona-stack NAME]` creates a **draft** only and contacts nothing (no `gh`, no
  fetch); it prints the review's link, where **Start** reads the stack. A refusal exits
  2 with `error:` / `fix:` lines (and `suggested order:`), writing nothing.
- **API**: `POST /api/stack-reviews` (`{prs, repo?, personas?: {pr?, stack?}, start}`;
  `start: false` makes a draft).

The default reviewer for every run is the **Stack Reviewer** persona (Claude,
read-only); any persona with role `review_stack` can be picked per key (`pr`, `stack`),
and an unavailable one is refused, never swapped. The M3b `review_stack` task mode
(`task add --mode review_stack`, `POST /api/tasks`) still makes a plain manual task.

**What Switchboard checks before any row is written** (within
`stack_review.snapshot_timeout_seconds`): `gh pr view` of every PR and one fetch of
`refs/pull/<n>/head` and the base branches into `refs/switchboard/stack/<snapshot>/`
(never deleted, so the reviewed objects stay), the fetched objects verified. Each
refusal has a kind, a reason and a fix:

| kind | when | fix |
| --- | --- | --- |
| `bad_url`, `too_many`, `duplicate`, `mixed_repos` | not PR links, more than `max_prs`, a PR twice, two repos | the link list |
| `not_registered`, `ambiguous_repo`, `repo_guard`, `github_off` | the repo is not registered, is registered twice, or is not usable; no gh login | `switchboard repo add`, `--repo`, the named fix |
| `not_open` | a PR is merged or closed | remove it |
| `wrong_order` | each base must be the previous PR's head branch | the suggested order (`Did you mean #11 → #12 → #13?`) |
| `not_a_stack`, `fork_below_top` | the PRs do not build on each other; a fork PR below the top | list only one stack; a fork PR can only be the top |
| `not_restacked` | a PR is not based on the current head of the PR below it | restack (for example `git rebase --update-refs`), push, try again |
| `empty_pr` | a PR has no commits of its own | remove it |
| `ref_lag`, `moved_while_reading` | GitHub's `refs/pull/<n>/head` lags a push, or a PR moved while being read | try again shortly |
| `github_error`, `git_error`, `bad_objects`, `shallow_repo` | gh or git failed, a fetched object does not verify, a shallow clone | `switchboard doctor`; `git fetch --unshallow` |
| `persona` | no usable `review_stack` persona | restore the Stack Reviewer, or pick one |

**What the reviewer sees.** One run per PR, bottom first, then one whole-stack run,
one at a time, each in its own detached read-only checkout (`<task>.pr<n>` at the PR's
head, `<task>.stack` at the top). Each PR is reviewed against the head of the PR below
it (the bottom PR against its merge base with the base branch); the whole-stack run
covers the bottom's diff base to the top and gets the per-PR findings as data. PR
titles, descriptions (the first `max_body_excerpt` characters), authors, branch names,
commit subjects and file paths are the PR authors' text: agents see them only inside
data fences. A stack that changes agent configuration (`.claude/`, `.codex/`,
`.agents/`, `.mcp.json`, `CLAUDE.md`, `AGENTS.md`, symlinks into them included) asks
first, on Telegram and the dashboard: **Allow these changes** or **Cancel delivery**
(M4's shared labels; Cancel ends the review). No review run starts without that allow.
CI and automation paths (`.github/` and the rest of [Deliveries](#deliveries-m4)' CI
list) do not ask here: a stack review never runs CI. Verdicts
are `switchboard.stack_verdict/1`; Core checks the binding to the snapshot, that each
file and line exists at that PR's head, and that each commit is in the PR's range.

**Results.** The review page (`/app/stack-reviews/<id>`): a header with the PR links,
the freshness badge, **Check now**, **Rerun** and **Export**; progress and any pending
question; one card per PR ("No blocking findings" or "Changes suggested: …") with its
commits, files and findings; the whole-stack card; History (earlier snapshots). All
GitHub and agent text is plain text; the only links are Switchboard-built
`https://github.com/` links. Completed reviews appear under Home's *Ready to
review* for 7 days, and a stack task's page links "Open stack review". Telegram gets
one message when a review (or a rerun) finishes, "Stack review ready: octo/app #11, #12, #13 — 1 critical, 2
important, 1 cross-stack. <link>" (or "… changed during it: the results are stale.
Rerun: <link>"), plus only the questions that block it (the agent-config gate, step
failures). The orchestrator's status snapshot lists stack reviews as ids, numbers and
counts only.

**Freshness, Check now.** A finished review is checked against GitHub (`gh pr view`
only) when it finishes and when you open or export it, at most once per
`stack_review.freshness_cache_seconds` (60); **Check now** forces a check, at most once
per `check_min_seconds` (10). A moved head or a retargeted base makes the snapshot
**stale** (the badge says "stale: #12 changed" and a "Stale review" banner offers
Rerun); stale is sticky, and every finding of that snapshot counts as stale. A PR
merged after the review is shown but is not stale. A check that fails is "could not
check", never current. A running review is not checked.

**Rerun and restack.** **Rerun** (or `POST /api/stack-reviews/<id>/rerun`, or the
chat) takes a new snapshot, task and workflow under the same review and link; the old
snapshot stays in History. It is refused (409) while a review of the stack runs. If a
PR moved without the PRs above it being rebased, the rerun is refused as
`not_restacked`: restack (`git rebase --update-refs`), push, and rerun.

**Export.** Markdown to paste into a GitHub comment by hand: **Export** on the page
(the whole stack or "PR #n only", Copy or "Download export.md"),
`GET /api/stack-reviews/<id>/export.md?snapshot=&pr=`, or `switchboard stack-review
export <id> [--snapshot ss_…] [--pr N] [--out FILE]` (from the database; it adds the
freshness as last recorded and never calls GitHub). It is capped at 60 000 characters;
PR and agent text is neutralised (no live links, images or mentions), and only the
Switchboard-built PR links are live.
<!-- M4S final fix A -->
Before any export is handed out, the leak scan (the pre-PR scan's secret detectors,
encoded forms included) reads it; with a finding the export is withheld: a notice with
the redacted findings instead of the text (the CLI exits 1). Read the review on the
dashboard; export it anyway, only if every finding is expected, with
`switchboard stack-review export <id> --allow-findings`.
<!-- end M4S final fix A -->

```bash
switchboard stack-review add https://github.com/octo/app/pull/11 \
  https://github.com/octo/app/pull/12 https://github.com/octo/app/pull/13   # a draft
switchboard stack-review list [--limit N]          # id, repo, PRs, status, freshness, findings
switchboard stack-review export sr_… [--pr 12] [--out review.md]
```

API (all under the Tailscale login like the rest):

- `POST /api/stack-reviews`: create (201; 422 with `{kind, reason, fix,
  suggested_order}`, 409 for `not_draft` / `running`, 404 for `not_found`)
- `GET /api/stack-reviews`: reviews, newest first (`limit`, default 50)
- `GET /api/stack-reviews/<id>`: one review (`snapshot=` for an earlier one); refreshes
  freshness as above
- `POST /api/stack-reviews/<id>/start`: start a draft
- `POST /api/stack-reviews/<id>/rerun`: a new snapshot
- `POST /api/stack-reviews/<id>/check`: Check now
- `GET /api/stack-reviews/<id>/export.md`: the Markdown export (`snapshot=`, `pr=`)
- `GET /api/tasks/<id>`: a stack task also has `stack_review_id` (and no delivery)

Without the delivery engine, create, start, rerun and Check now are 409 "stack reviews
are not running"; reads and exports answer from the database without a check.

**Read-only, in code.** `gh` runs only `pr view <n> --repo=<slug> --json=…` and `api
user`, checked before any process starts; git only fetches into
`refs/switchboard/stack/…` through M4's pinned remote; an AST guard keeps the stack
package away from publication, push and authed git; M4's publish step refuses any
non-delivery workflow; every M4b E2E artifact records no forbidden `gh` call and
unchanged remote refs. Nothing in the live checklist has run against real GitHub yet
(deploy/README.md, step 11).

## Stalls, caps and hooks (M4R)

A run that stops making progress is found by Core from facts it measured itself, never
from the agent's own story. A stalled step restarts once from a checkpoint and then asks.
A task that uses too much time, too many tokens or too much money stops and asks. The
operator can run their own scripts at fixed points of a delivery, and
agents cannot register hooks. Migration 9 adds `run_heartbeats`, `stalls`, `run_usage`, `task_budgets`,
`budget_extensions`, `hook_runs` and `hook_allows` (additive). The code is in
`core/heartbeat.py`, `procprobe.py`, `stalls.py`, `usage.py`, `caps.py`, `hooks.py`,
`hook_guard.py` and `workflow/checkpoint.py`. Every threshold below is a setting with
the default shown; the keys are in `config.example/switchboard.yaml`. Nothing has run
against real accounts or the server yet (deploy/README.md, item 20 and the "M4R live
checklist").

**What counts as a stall.** Every tick (10 seconds) Core judges each running run from
what it measured: the last output, the last tool call, which tools are open and the CPU
of their processes, and the last change in the worktree (git, probed every 60 seconds,
ignoring `.switchboard/`). The first match wins:

| cause | when | what to do |
| --- | --- | --- |
| `never_started` | the run is starting or running with no session id for 300 s (`heartbeat.session_start_seconds`; Pair Task 18) | nothing: it is a crash, restarted once by itself; a second time asks the crash question |
| `session_gone` | the agent process is gone, or the runtime has no session, for 120 s mid-turn | Continue; if it repeats, `switchboard doctor` |
| `tool_overrun` | a tool has been open for 90 min (`tool_max_minutes`), whatever its CPU | Take over; for a long suite, raise `tool_max_minutes` |
| `tool_hung` | a tool is open and its processes used no CPU for 15 min (`tool_idle_minutes`) | Take over: it likely waits for input or a lock |
| `silent` | no open tool, and no output, tool call or change for 20 min (`silent_minutes`, else `stall_minutes`) | Continue |
| `tool_loop` | the last 12 tool calls (`loop_window`) hold at most 2 distinct actions (`loop_distinct_max`), with no change and no agent message | Continue, with a note |
| `no_progress` | a build run has had 45 agent-minutes (`no_progress_minutes`) with no change to the worktree; time inside an open tool does not count | Continue, with a note |

A command that is quiet but still using CPU is not a stall. If the account has an active
cooldown, is unusable or reported a rejected rate limit in the last `silent_minutes`, the
label becomes `usage_limit` and the measured cause is kept as `underlying`. Where the
host cannot measure process CPU (no `/proc`, a `/proc` mounted with `hidepid`, or Claude's
private pid attribute moved), only `tool_overrun` applies to open tools; doctor says so.

**First stall.** It is recorded (a `stalls` row, `run.stalled`), the run is stopped and the
step restarts once, in the same worktree, in a fresh session (purpose `restart`, template
`restart-v1`). The prompt carries what happened, the approved plan, the current diff
(`git diff --stat` in full, `git status`, and at most 24 KiB of diff) and the stalled
step's own prompt, last summary and last ten tool names; everything the agent wrote is
fenced as untrusted. Telegram gets nothing: the first stall is Unread, a dot on the
task (Pair Task 4, noise fix 9). With `heartbeat.notify_first_stall: true` (default
`false`) the web's messages also get one notice with no buttons ("⏸ Build of "<title>"
stalled: … Restarted once from the checkpoint"). A restart that cannot start (a fatal
hook, the hook guard) is recorded as `restart_refused` and asks. A manual run restarts
once the same way, from its task's prompt, the worktree diff and its last summary.

**Second stall.** The count is in the database per lineage (a chain of restarts), so a
daemon restart does not reset it. The step closes and ONE workflow question asks
(`error_kind: stalled`): the cause, the numbers Core measured and the action most likely
to unblock it, listed first. **Take over** makes the task manual and keeps the worktree.
**Continue (restart from checkpoint)** restarts again and takes an optional note that goes
into the checkpoint; another stall asks again. **Scrap the delivery** cancels it. For a
`usage_limit`, a delivery's question names the free account and its Continue runs the step
there (never on the limited one), or says when the limit resets when none is free; a
limited account never restarts by itself. A limit whose reset time has passed says "its
limit window has passed; Continue should work now". An account that is logged out is not
a limit: the question says "<account> is logged out: run `switchboard account login
<account>`" and promises no reset (the stall row's cause still reads `usage_limit`). A
manual run's second stall offers Continue, **Stop: the worktree is kept for you** and
**Back to the queue**, and a manual run's question adds **Continue on another account**
when one is free. `heartbeat.auto_restart: false` makes every stall ask.

<!-- Pair Task 14 -->
**Crashes retry once.** `auto_retry_crash` (top level of `switchboard.yaml`, default
`true`): the first crash of a run's step (or of a manual task) resumes its session, or
starts it again as a new run when it had no session yet, with no question; a second crash
of the same step asks the failure question. A question the run was waiting on is
cancelled when it crashes. `auto_retry_crash: false` asks at the first crash, as before.
<!-- end Pair Task 14 -->

<!-- Pair Task 18 -->
**A run that never got a session.** `heartbeat.session_start_seconds` (default 300,
30..1500; Pair Task 11: a larger value, valid before, now fails to load, so it stays
under the 30-minute crash window): a run that is starting or running with no session id for that long (the
agent CLI never reported one, so it holds an account slot and does nothing) is
`never_started`. It takes the crash path above, not the stall path: the first time it is
restarted as a new run, quietly; a second time for the same step asks the crash question
(one interrupt), however long the restart waited in the queue (Pair Task 11). A second
`never_started` crash for the same task and step asks at once, with no time window:
other crashes count as the second only within 30 minutes of the first. A run being moved to another account or reopened is never judged.

**A check that cannot run as configured.** A required validation command that fails
with EPERM or EACCES (or a sandbox deny), exits 126 or 127 (a missing tool) or exits 64
(a usage error) is the validator's problem, not the change's: it is a `config_error`,
not a correction. No cycle is spent and the builder is not asked. You get one plain
sentence ("The jo-loans check `store-copy` can't run as configured: …. Fix it in the
validator, then Retry."; paths are cut to their last part and SHAs dropped) with Retry
(re-runs the checks only), Manual and Cancel. Another delivery that meets the same error
while it is open does not ask again: its check waits ("Waiting on a config fix", an
unread dot), and runs again when you answer Retry, Manual or Cancel on the open one, or
its task closes. `switchboard doctor` lists the open ones (`validation config`, WARN).
<!-- end Pair Task 18 -->

**Where to look.** The task page has a Health card: three bars against the caps, the stall
list (cause, detail, outcome) and the hook runs; the run page has one heartbeat line ("last
tool 2 min ago · last change 14 min ago · running: Bash 6 min, CPU advancing"; the
open tool and the CPU show only while the run is starting or running).
`GET /api/tasks/<id>/health` returns the same (budget, stalls, the newest 50 hook runs
with their output fenced) and the run's detail has its `heartbeat`. Telegram never gets
tool summaries or arguments, file names, agent text or Linear titles: only the task's
title, tool names, counts, durations, account aliases and times.

**Caps and Extend.** Usage is recorded from both runtimes as deltas per session segment
(a total that goes down is never subtracted; a resumed session's totals are not counted
twice). Claude reports cost; Codex reports tokens only, so a task's dollar figure is
complete only when `budget.codex_usd_per_mtok` prices Codex, and the Health card marks
it incomplete otherwise. The caps are per task, all its runs together:

| setting | default | counts |
| --- | --- | --- |
| `budget.max_task_minutes` | 180 | agent time (a run starting or running; waiting on you is not counted) |
| `budget.max_task_tokens` | 20,000,000 | input, output and cache-write tokens |
| `budget.max_task_cost_usd` | 60.0 | Claude's reported cost plus Codex's estimate |
| `budget.extend_percent` | 50 | what Extend adds to the cap that was reached |

A cap of 0 is off (doctor WARNs). The defaults are guesses; the execution record lists the
first deliveries' real usage for tuning them. Caps are checked every tick and before an
agent step starts. At a cap Core interrupts the run (up to 30 seconds), stops it and asks
one question per task (a second cap reached meanwhile adds nothing new). It names the cap,
what was used and allowed, and the three most expensive runs. **Extend by 50% and
continue** adds a `budget_extensions` row for the kind that was reached and restarts the
step from the checkpoint; **Publish the draft** appears only when a candidate exists;
**Take over** and **Cancel** are there too. A manual run gets Extend or Stop. Nothing
stops silently.

**Hooks.** Operator config only: workspace hooks in `repos.yaml` (per repo, `hooks:`) and
event hooks in `switchboard.yaml` (`hooks.events`). Switchboard reads no hook from a repo
file, the database, an API body or an orchestrator tool; `POST /repos` refuses a `hooks`
key, and no orchestrator tool writes config. A hook is an argv list, never a shell string.
A fatal hook that fails fails the step with a `hook_failed` question (`retry_step`,
`manual`, `cancel`; `retry_validation` for `before_publish`) and the run does not start or
the push does not happen. A non-fatal one is recorded in `hook_runs`, shows a warning on the
Health card, and the work goes on. <!-- M4R final fix P (P4) -->To fix a failed hook: edit
the config, restart the daemon, then Retry (the question's detail says "To fix it: edit
repos.yaml, restart the daemon, then Retry."). An open task keeps its repo's hooks until
the daemon restarts (a changed `repos.yaml` entry reaches only repos with no open task),
so the restart is not optional; event-hook edits also need a restart (`switchboard.yaml`
is read at start). <!-- end M4R final fix P -->The defaults follow one policy:

| point | what runs | fatal? | configurable |
| --- | --- | --- | --- |
| checkout (build worktree, detached checkouts) | Core | fatal | no |
| `after_create` | workspace hooks, once after the build worktree is created | fatal by default | yes |
| `before_run` | workspace hooks, before every build run starts, restarts and correction cycles included | fatal by default | yes |
| required checks | validation `required: true` | gate: a failure is a correction cycle and the candidate cannot publish | M4, unchanged |
| optional lint | validation `required: false` | non-fatal: advisory | M4, unchanged |
| `after_run` | workspace hooks, after a build run ends (done, failed or stopped) | non-fatal by default | yes |
| `before_publish` | workspace hooks, on the frozen candidate's check checkout, before Core pushes | fatal by default | yes |
| push and PR | Core | fatal | no |
| `before_remove` | workspace hooks, before a worktree is released | non-fatal by default | yes |
| events `stalled`, `cap_reached`, `question`, `delivered`, `cancelled`, `failed` | event hooks | non-fatal by default; `fatal: true` only on `stalled`, `cap_reached`, `question` (a step is open) | yes |

Workspace hooks run in the offline validation sandbox (server: `check-worker hook`, as
`sbworker`; laptop: bwrap or `sandbox-exec`), with the build worktree writable, while no
agent run is in it, and with a fixed environment plus `SB_HOOK_PHASE`, `SB_TASK_ID` and
`SB_REPO`. A missing sandbox fails the hook's step as `infra`, fatal or not. A failed hook's
output is repo code's output: the dashboard shows it fenced, Telegram never gets it. Event
hooks run your script as the daemon user with a near-empty environment and ONE JSON object
on stdin written by Switchboard (never agent text, tool summaries or a Linear title), in
the background, at most 4 at a time, so a slow hook never delays the engine; how to write
one is in deploy/README.md ("Writing an event hook"). A fatal `delivered`, `cancelled` or
`failed` hook is a config error.

**Agents cannot register hooks.** Claude and Codex read hook definitions from the working
directory when a session starts (`.claude/settings.json`, `.claude/settings.local.json`,
`.codex/hooks.json`, the `hooks` table of `.codex/config.toml`), so a builder that writes
one would run it in its next session: a correction cycle, a retry, a restart. Before every
start or resume in a build worktree Core compares the hook definitions in those four files
with the same files at the base commit (the canonical event, matcher and command, not the
file bytes). If they differ, nothing starts and a `hook_config` question lists the added or
changed hooks (the command cut to 200 characters on the dashboard, counts only on
Telegram): **Restore hook files** (the base's bytes from verified objects, written without
git and leaving the index alone, so a restored file shows as an unstaged change; a new hook
file is moved aside as `<file>.switchboard-moved-<n>`, never deleted; under
`.claude/{skills,agents,commands}`, which the guard compares file by file, whatever is new
or unlike the base is removed and changed or missing files are rewritten), **Allow these hooks** (records the
fingerprint for this task: you registered the hook, the agent did not; on the dashboard
only, because Telegram shows counts and never the hooks, so Telegram has Restore, Take
over, Cancel and the Details link), Take over or Cancel. Read-only runs are unchanged (their checkouts are the base, or a candidate behind
M4's agent-config gate). A fresh manual run's start is not guarded. Account-level hook files
(`CLAUDE_CONFIG_DIR/settings.json`, `CODEX_HOME/config.toml`) are operator config; doctor
lists any hooks in them as INFO.

## Workflow executor (M5)

M5 adds a second executor for deliveries and stack reviews: **LangGraph**, used as a
library inside the daemon (no LangGraph server, no new listener, no telemetry). **The
default is `python`, M4's own loop, and nothing changes unless you opt in**: set
`delivery.executor: langgraph` in `switchboard.yaml` and restart. Migration 10 adds
`workflows.executor_version`, the `graph_threads` table and one index (additive). The code
is in `workflow/executors.py` (the seam and `PythonExecutor`), `workflow/graph/` (`deps`,
`saves`, `acceptance`, `spec`, `state`, `build`, `executor`, `observe`), `backup_cli.py`,
`workflow_cli.py` and `web/executor_api.py`. Nothing has run on a real host yet (deploy/README.md,
step 6e and the "M5 live checklist").

**What LangGraph changes.** A delivery's recipe (plan, gate, build, validate, review,
publish) or a stack review's is drawn as a graph: one node per phase, routed by what Core
has recorded. The graph's position is saved after every node in its own SQLite file,
`graph-saves.sqlite` (the **graph saves**, `delivery.graph_saves`, always inside the state
dir). A question that waits for you is a pause in the graph; your answer is validated and
applied by Core first, and only then does the graph move. The dashboard shows an executor
chip on a workflow and, for a LangGraph one, a collapsed graph panel (the current node and
the history of saves); `GET /api/executor` and `GET /api/workflows/<id>/graph` serve them,
and Settings shows the executor and the acceptance result.

**What it does not change.** Core (`switchboard.db`) stays the only writer of workflow
state and the only thing that decides an action. Graph state holds ids only; no node and
no router reads it to choose what to do, each one asks Core. A save that is lost, older
or newer than Core changes nothing Core has recorded. The same performers run the same
operations, so a delivery's git calls, publication, Telegram messages, questions, runtime
policy, egress, scans, hooks and caps are exactly M3's to M4R's: M5 adds no git call, no
orchestrator wake, tool or text, no Telegram message and no question kind. After a crash
the graph decides again from Core and nothing is done twice (one run per step, one push,
one PR, one notice; the `m5_restart_points` scenarios).

**Pinned.** A workflow keeps the executor it was admitted with, and a LangGraph one its
graph version (`deliver/1`, `review_stack/1`), for life. Changing the setting affects new
workflows only. A Python workflow is never touched by the graph executor, and a LangGraph
one is never run by Python on its own: if its executor or graph version is unavailable it
waits, and the reason shows on the dashboard and in doctor.

**Acceptance, only when needed.** At start the daemon checks LangGraph (the import, the
exact pins, MIT licences and no server distribution, tracing off, a usable graph saves
file, and a self-test on an in-memory graph), but only when the setting is `langgraph` or
an active workflow is pinned to it; otherwise LangGraph is not even imported. If the
acceptance fails, new workflows are admitted on Python with the failed check as the
reason, and a delivery is never refused because LangGraph is unavailable. **Known gap:**
that fallback is quiet: the failure shows in Settings (the executor section) and in
doctor's `executor` line, but not on the task's executor chip (which says Python, as for
any Python workflow) and not in Telegram. After setting `langgraph` and after every
upgrade, read the `executor` line once.

**On and off.** On: set `delivery.executor: langgraph`, restart, and check doctor's
`executor` line says new deliveries use LangGraph. Off: set `delivery.executor: python`
and restart; workflows already pinned to LangGraph keep their executor and finish on it.

**The repair.** `sudo -u switchboard switchboard workflow executor <wf_id> python` moves
one LangGraph workflow to the Python executor (one way, never back; the daemon picks it up
within one tick). Use it when doctor says workflows pinned to LangGraph are waiting and you
would rather finish them on Python than fix LangGraph first. It exits 2 with one line
unless run as the state dir's owner.

**Backups.** `sudo -u switchboard switchboard backup --config DIR --out DIR` copies, while
the daemon runs, the graph saves, then Core's database (SQLite's online backup, never
`cp`), then `publication/` and `repos.yaml`, with a `manifest.json`; nothing else, so no
`gh` token, Linear key or git credential. A backup is a secret (0700/0600). `--out` must
belong to you (or root), may not be inside the state dir or a worktree, and on a laptop must
be under `$HOME` and outside what sandboxed agents can read; a refused `--out` prints one
line with the fix. Any pair of
graph saves and Core database is restorable, because Core is authoritative. To restore:
stop the daemon, move `switchboard.db` and `graph-saves.sqlite` aside **with their `-wal`
and `-shm` files** (never delete), copy both back from the backup at 0600 owned by the
daemon user, start, run `switchboard doctor`. Copying only `switchboard.db` over a live one
while a stale `-wal` remains gives a mixed restore with no error. After restoring a backup
taken before a PR was opened, Telegram sends "PR opened" a second time for that PR (it is
created once). The full steps (deploy/README.md, "Restoring from a backup (M5)"), the upgrade order (back up after installing and before the
restart; an M4R build refuses a schema-10 database) and the five doctor lines (`langgraph`,
`langgraph tracing`, `graph saves`, `executor`, `graph threads`) are in deploy/README.md,
step 6e and "Upgrading to M5".

## Pair mode (retired)

<!-- 031 Task 14 -->
Pair mode never went live, and design B does not use it: it is retired. Migration 27
drops its tables (`pair_state`, `pair_messages`), nothing creates a `pair` task, and a
`pair:` block in `switchboard.yaml` is accepted and ignored for one release (doctor
WARNs `pair`: "pair.* is retired; remove it").
<!-- end 031 Task 14 -->

<!-- 031 Task 1 -->
## Composed tasks (design B)

Design B (roadmap 031) lets the chat orchestrator compose a task's workflow itself.
<!-- 031 Task 14 -->Since 031 Task 14 it is the only way work becomes a PR: it
replaced Deliver ([Deliveries (M4, retired)](#deliveries-m4-retired)). Unset,
`compose.enabled` is on for a laptop and off for a server (when `worker_user` is set);
an explicit `true` in server mode is refused until per-task scoped tokens exist
(roadmap 036), so a server has no automated workflow until then.<!-- end 031 Task 14 -->
Both keys are sensitive for `change_config`: the orchestrator's change notice flags
them first.

```yaml
compose:
  enabled: null    # null: on for a laptop, off for a server; true is refused when worker_user is set
  intake: true     # with enabled: Linear, GitHub issues and Improve start composed tasks
  context_handoff_percent: 60  # 030: a build agent past this share of its window hands off; 0 off, at most 95
```
<!-- end 031 Task 1 -->
<!-- 031 Task 10 -->
With `compose.enabled: true`, `switchboard doctor` treats GitHub more strictly, since
Core now pushes and opens PRs for the orchestrator: each repo's `github push rights`
and `github branch protection` lines FAIL instead of WARN. It also adds `compose
research` (research agents have no Bash and no checkout) and `compose build` (build
agents have no web tools), and the `rule of two` line counts the composed agents'
rows. While it is off those rows are printed as "compose is off" and never fail.
<!-- end 031 Task 10 -->

<!-- 031 Task 13 -->
**Intake (`compose.intake`).** With `compose.enabled` and `compose.intake` both on
(the default on a laptop), the intake sources start composed tasks: a labelled Linear or
GitHub issue the poller admits, your Start on an issue that waits for you, a pick that
starts (`start=true`: the dashboard's, or the orchestrator's on your message), and an
Improve Start. Each becomes one composed task on the issue's repo (the finding's for
Improve) with its `task_sources` row, its issue row linked as before, and one
`compose.resume` wake: the orchestrator composes the work from the goal. The goal is
one Core line and the captured issue inside the brief's untrusted data fence
(`brief_github_issue_untrusted`, `brief_linear_issue_untrusted`), cut so that the
whole goal stays within 2000 characters with the fence closed; the full brief stays in
`task_sources`. A replayed poll or a second pick of one issue makes no second task and
no second wake. Without an orchestrator the task is still admitted, and the next start
gives it its resume wake.

- **Drafts.** <!-- 031 Task 14 -->A draft pick (`start=false`) makes a composed
  draft; starting it later gives it its resume wake.<!-- end 031 Task 14 -->
- **Who started it.** `started_by` is `operator` when you acted: your own label (the
  label event names your login), a Start, a pick or an Improve choice. A label someone
  else added, or one Switchboard can't attribute, is admitted only with
  `require_own_label: false`, and then the task is `core`-started: no wake but your
  message can act on it, so its resume turn ends in one "nothing is running" question.
- **Write-back.** When the task finishes with a PR, the source hears it as it hears a
  delivery's: the GitHub issue gets one "Pull request opened" comment, the Linear issue
  the PR attachment, the comment and the review state, and an Improve finding is marked
  done. A composed task has no Deliver plan, so no "plan approved" comment is written,
  and a cancelled one writes nothing back.

<!-- 031 Task 14 -->With `intake` off, or `enabled` off, those sources admit
nothing (Deliver, which they started before, is gone).<!-- end 031 Task 14 -->
<!-- end 031 Task 13 -->

<!-- 031 Task 12 -->
**The eval gate (`eval run --workflow b`, `eval gate`).** B was to replace Deliver only
after it passed a gate against Deliver on a frozen, harvested set (`switchboard/evals/set.yaml`,
at least 10 held-out tasks; HOW-IT-WORKS §4c). `compose.enabled` needs no change for it:
the eval copy turns compose on inside its own instance.

```
switchboard eval run --workflow b --split held_out --repeat 2 --yes   # composed tasks
switchboard eval gate B_RUN --against DELIVER_RUN                     # PASS 0, FAIL 1, refused 2
```

<!-- 031 Task 14 -->Since Deliver is gone, `eval run` always runs composed tasks
(`--workflow b` is the default and only choice), and `eval gate` compares against a
Deliver run recorded before the upgrade.<!-- end 031 Task 14 -->

`--workflow b` runs each delivery task as a composed task whose pushes and PR are captured
in the attempt's state directory, never sent to GitHub. Every row (both workflows) gains
`interrupts`: the times the attempt interrupted you, without `pr.ready` and `pr.merged`.
`eval gate` passes when B's success rate is at least Deliver's, its median cost at most
Deliver's x 1.10 and its mean interrupts at most Deliver's, over the same tasks and
repeats; it refuses runs that do not pair (another set, split or repeat count, a run not
finished, fewer than 10 paired tasks, a Deliver run from before `interrupts`).

A task's `answers` may now set `ci_question` (B only): `allow` (the default; `approve`
also works) or `deny` (`refuse`), the eval operator's answer to the CI question of a push
that touches agent or CI files. Deny ends the attempt `gated`. Deliver's
`agent_config_gate` keeps its own default, refuse.

```yaml
answers:
  agent_config_gate: refuse   # Deliver: approve | refuse (default refuse)
  ci_question: allow          # B: allow | deny (default allow)
```
<!-- end 031 Task 12 -->

<!-- 013 -->
### Plan tasks in parallel (013)

A plan can name its tasks, and Core then runs them in parallel as their dependencies
allow: each ready task gets its own builder, is pushed and opened as a PR stacked on its
dependency, and an approved (or merged) PR starts the tasks that waited for it. Declare
them in the plan file:

````markdown
```switchboard-tasks
- key: A
  title: Schema
  brief: Add the users table and its migration.
- key: B
  title: API
  brief: Add the login API on the new table.
  depends_on: [A]
```
````

```yaml
compose:
  max_parallel_builders: 2   # plan builders of one task at once (1-4; a crew knob)
```

The orchestrator is woken only when a task fails and once at the end, to finish with the
PRs. A squash merge restacks the dependents that are not pushed yet; Core never
force-pushes one that is. See [HOW-IT-WORKS](../HOW-IT-WORKS.md#plan-tasks-run-in-parallel-013).
<!-- end 013 -->

<!-- 075c -->
### Question deadlines and low-risk auto-answers (075c)

`ask_operator` may carry `deadline_minutes` (1 to 1440), `default_answer` (one of its
options) and `risk` (`low` or `normal`; normal by default). The question card shows the
countdown and the default. At half the deadline Core sends one reminder (always, even with
auto-answer off). A question that reaches its deadline without a reminder (the daemon was
down, or the laptop slept through both points) is never answered then: you get a reminder
and a fresh 15 minutes first. The card's "Core may answer with it" note comes from the
server (`auto_answer_eligible`: the setting on and outside the exclusion list), never from
the agent's label.

```yaml
questions:
  auto_answer_low_risk: false   # on: Core answers a low-risk question with its default
```

On, at the deadline Core answers with the default through the same compare-and-set an
answer of yours takes (your earlier answer wins), records `question.auto_answered` (who,
what, why) and posts one quiet line: "Auto-answered '<q>' with '<default>' (deadline
passed). Reply to change it." Your later answer (the card, a Telegram reply to that line or
to the question) reaches the task as a correction; Core's answer stays on record. Core
never trusts the agent's label alone: permission questions, plan approvals, CI/config
Allows, caps, failures, routine questions and anything worded about push, merge or publish,
money, data, deletes, credentials, permissions, plans or CI/config are never auto-answered
(`workflow/deadlines.py`, `question.deadline_passed` records why).

**Residual risk.** The exclusion list for a free-text ask is only a list of words. "Proceed
with step 4?" labelled low can be answered "Yes" when step 4 is a push or a delete, and no
question kind can catch that. The real safeguards are the gates further down, which Core's
answer never opens:

- A plan waiver needs the operator's own answer: `waive_plan_on_answer_tx` refuses
  `answered_by: core`.
- The push-to-CI Allow is a separate question store.
- Merges stay yours.
- Permissions are their own question kind.
- The secrets scan, no force-push and nothing pushed to the default branch still hold.

Turn `auto_answer_low_risk` on only if you accept that a low-risk ask may move work forward
in your name, up to those gates.
<!-- end 075c -->

### Slow calls run as jobs (075d)

A few dashboard actions call something slow (crew's CLI, `git` and `gh` for a jam's
publish, a fetch for its refresh). With `slow_calls_as_jobs: true` in `config.yaml`
(default off) they answer `202 {job_id}` at once and run in the background as a
**job**: a row in `jobs` (`queued`, `running`, then `done` or `failed`, with `result`
or `error`). Converted: `POST /api/crew/{action}`, `POST /api/jams/{id}/outputs/{o}/publish`,
`POST /api/jams/{id}/refresh`. Their usual 404 and 409 checks still answer inline.

- `GET /api/jobs/{id}` reads a job. `result` is what the inline call would have
  answered; a call that failed with an HTTP error keeps it as `result: {status, detail}`.
- `job.started` and `job.finished` (subject `job`) go out on `/api/events/stream`; the
  page waits for `job.finished` and polls `GET /api/jobs/{id}` every 2 s as a fallback
  (a reconnect, a missed event).
- A second identical request while one runs joins the running job.
- A job still `running` when the daemon starts is `failed` ("interrupted by restart").
- Every mutation button in the dashboard shows it is working (disabled, dimmed,
  `aria-busy`) and shows its error under the button (`useAction`, `ActionButton`).

`PYTHONPATH=. uv run pytest scripts/time_mutations.py -s -q` times the mutation
endpoints (p50 and p95) on the E2E world; the numbers are in
`docs/superpowers/specs/2026-11-11-075d-slow-calls-as-jobs-design.md`.

## Telegram

Create a bot with @BotFather, open **the private chat with the bot** and send it a
message, then put your chat id in `telegram_chat_id`. Only that private chat is served:
a message or button press is accepted only when the chat is private, its id is
`telegram_chat_id` and the sender is you. Groups are ignored (any member could press
Allow), and ignored updates are logged by chat id only, never their text.

The bot token comes from `SWITCHBOARD_TELEGRAM_TOKEN`, never from YAML, and is
removed from the process environment at startup so no agent inherits it. Or (M4 final
security review) set `telegram_token_file` to a file only you can read (`chmod 600`;
a symlink, a directory or a group/world-readable file is refused at startup and by
doctor): removing the variable does not erase the daemon's launch environment, which a
process running as you can still read (on a macOS laptop, a validation command too),
so on a laptop the file is the safer choice. Validation sandboxes deny reading it. Without
`telegram_chat_id` Telegram is off, and the orchestrator is off too unless
`orchestrator_enabled: true`. Then you talk to it on the dashboard's Chat page
(`POST /api/chat`), where its replies and its "reset"/"unavailable" notes appear too.
With Telegram on, the Chat page shows the messages of both channels.

Since M4, Telegram carries only what needs you plus "PR opened" (see
[Deliveries](#deliveries-m4), "What reaches Telegram"); a routine question reaches it
only once escalated, and a restart re-sends pending delivery questions once. M4L adds
only the Linear notices that need you (see [Linear intake](#linear-intake-m4l), "What
reaches Telegram"). M4b adds one message when a stack review finishes ("ready" or
"stale") and the stack questions that block it (see [Stack review](#stack-review-m4b)).

034 adds `/gate`: the gate checklist (k/n, each check's newest result, the interrupts of the
last 7 days). `/gate <id> pass|fail [link] [note]` records a result as you (a pass needs
the link). The same checklist is Home's Gate tab and `switchboard gate`; see
HOW-IT-WORKS §5f.

052 adds crew's controls, when `crew.enabled` is on: `/drain [reason]` (nothing new starts),
`/undrain`, `/stopall` (every running run is interrupted; nothing starts) and `/stopall off`.
The same controls and crew's captain queue are Home's Fleet section; see HOW-IT-WORKS §5g.

054 (with `crew.enabled` on) adds Home's Scorecard tile (the day's gate k/n, fix rounds,
findings, restacks, stops, interrupts, tokens per merged PR, time to merge), sent to crew each
night at 22:30 UTC, and Settings → Advanced → Knobs, which lists the defaults crew may tune
within bounds, with crew's latest trial and a Pin (crew's own pin) to keep one fixed. At start
Switchboard registers `docs/protocol/protocol.yaml` with crew, so crew's learner can propose
edits to those rule files. Its PRs (label `crew:proposal`) are labelled `protocol` and get one
eval comment. Switchboard never merges them. It needs crew 0.1.2 or later. See HOW-IT-WORKS §5h.

<!-- 086 T9 -->
086 (operator UX) adds two button flags under `telegram:` in `switchboard.yaml`, both
`false` by default:

- `telegram.merge_button`: a composed task's single-PR "PR ready" notice gets a **Merge**
  button (with `pr_watch.merge_lane` on too). Its data is `mg:<task>:<head>`; a tap
  from your private chat presses the merge lane at that head, so a moved head, an
  unwatched PR, a repeat tap or a tap from anywhere else writes nothing new. Once the flag
  is off, an old button answers "That button is no longer valid."
- `telegram.always_behind_more`: an approval card shows **Deny** and **Allow once**,
  then **More…**, which edits that card's buttons to **Always allow <offer>** and
  **Back**. A batch has no Always row. Always grants exactly Core's offer.

The **notification monitor** (`GET /api/notify/health`, a `notify_watch` job every
minute) checks that Telegram is configured, its replies are read, its sends go out,
no interrupt waits unsent for over 10 minutes, every question reached the notifier, and
how many messages Telegram refused today. A failure shows as a banner on every dashboard
page ("Notifications are not going out: … Check them"); Settings › Integrations ›
Telegram lists each check and has **Send a test** (one a minute). One Telegram notice
goes out when the health turns to failing, only while sending works, at most one an hour.

**Web push** (off unless configured): a `push:` block (`vapid_public_key`, `subject`)
plus the private key in `SWITCHBOARD_VAPID_PRIVATE_KEY` (raw base64url or DER; removed
from the environment at start). Then Settings › General › **Notify this device**
subscribes a browser (on iOS only from the Home Screen app). A push says only "N need
you" and opens the inbox, at most one per 2 minutes, never while a dashboard is open.
Only `https` endpoints of the browsers' push services are accepted, at most 20 devices.
There is no key generator command; HOW-IT-WORKS "Operator UX (086)" has a by-hand
recipe. A key that does not match `vapid_public_key` refuses startup.
<!-- end 086 T9 -->

<!-- 087 T9 -->
**Doc pages** (087, off by default) make a briefing, a spec page, a review and a questions
brief from a composed task's plan when it is asked for approval, and from a jam output when
it is published. Turn them on in `switchboard.yaml` and opt a repo in, in `repos.yaml`:

```yaml
# switchboard.yaml
doc_pages:
  enabled: true
  daily_usd: 3.0         # every doc's calls in a UTC day; then pages wait until midnight
  per_version_usd: 1.5   # one doc version; then its remaining pages are skipped

# repos.yaml, on the repo
doc_pages:
  enabled: true
  customers: [Example Customer]   # the brief's own customer is fine; any other is held back
  deny_terms: [Zephyrline]        # never in a brief
```

Before you switch `enabled` on:

1. Rebuild the dashboard with its new dependency, the vendored Mermaid build the daemon draws
   figures with: `cd switchboard/web-ui && pnpm install --frozen-lockfile && pnpm run build`.
2. Have Google Chrome or Chromium on the host (`mockups.browser` names another one). Without a
   browser, or without the Mermaid build, each figure is shown as its source.
3. Run the live check once from `switchboard/`:
   `uv run pytest -m live tests/live/test_087_doc_pages_live.py`, with
   `SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR` set to a logged-in Claude config dir (one real call per
   page kind, about four Sonnet calls; skipped without it).

A version that has spent `per_version_usd` keeps its skipped pages until you raise it: the docs
page says so, and Make pages then puts them back.

The pages are on the dashboard at `/app/docs/<doc id>` (linked from the task page, the jam's
outputs and the one Telegram notice). `switchboard doc-pages export PAGE_ID --out ~/Desktop`
re-checks a ready page and writes it; then ask Claude Code to publish the file as a claude.ai
artifact. Switchboard never publishes a page itself. HOW-IT-WORKS "Doc pages (087)" has the rest.
<!-- end 087 T9 -->

## PR review from Slack

Someone mentions the bot with a PR link in your review channel. Switchboard reviews the PR and posts a review on GitHub under the daemon's `gh` login: a COMMENT by default, or, with `review_event: verdict`, an approval or a change request. It replaces the Harness Slack reviewer (`com.josystem.harness-pr-review`); the cutover steps are in [the 077 cutover runbook](../docs/superpowers/plans/2026-11-11-077-cutover.md). Design: [spec](../docs/superpowers/specs/2026-11-11-077-pr-reviewer-bot-design.md).

```
@bot https://github.com/acme/app/pull/123
@bot <PR link> profile:claude context: docs/specs/foo.md, packages/pricing/README.md
@bot re-review            (in the thread, after the author pushes)
@bot re-review full       (the whole PR again, not only what changed)
@bot <PR link> review-emoji    (reactions only, no thread replies)
@bot <PR link> review-silent   (no reactions, no replies)
```

The grammar is `@bot <PR link> [profile:x] [context: paths] [review-thread|review-emoji|review-silent]`, or `re-review [full]` inside a thread. A re-review keeps the thread's mode.

**What the thread shows.** 👀, then `reviewing ...`, then `💬 N finding(s) · <status> · review ↗`, or ⚠️ with the reason. `review-emoji` drops the replies and ends with one reaction on the mention (✅ ready, 💬 changes needed, 🔁 head already reviewed, 🙋 gated, 🧪 dry run); `review-silent` shows nothing at all. A failure (❌), a refused mention (🚫) and a mention that does not parse (❓) are never quiet.

**Statuses.**
- `posted`: the review is on GitHub.
- `duplicate`: this head was already reviewed by this release.
- `blocked`: the output guard saw something secret-shaped. Nothing was posted and the body was not stored.
- `failed`: the detail says why. A merged or closed PR ends `refused` and no model is called.

**Review statuses.** `blocking` means the author has a commit to make; `gated` means the merge waits on something no commit clears: a hand-written sign-off, a named verdict (security, migration, money path, binding widening), a design call from `rules.<repo>.escalation`, a `Holds:` question, or a release-order wait ("a `v*` tag must contain #NNNN"). A review is `changes-needed` (a confirmed blocking finding, even with gates open), `incomplete`, `gated` (only gates are left; the body says **Nothing to code**) or `ready`. The body lists each gate as `G1`, `G2`… with who clears it and whether that person is a requested reviewer on GitHub; escalation owners are named as plain logins, never `@login`, so the review does not notify them. A gated finding is never an inline thread. Agents that act on reviews read the line `<!-- switchboard-pr-review status=… blocking=… gated=… gated-not-requested=… legacy-status=… -->` above the head marker and act on `blocking` only; `legacy-status` carries the name before the split (`merge-ready`, `needs-changes`, `needs-human`) for one release, and stored runs with the old names are still read.

**Gates clear without a new round.** A mention or `re-review` on a head whose last review is `gated` does not review the PR again. Switchboard reads the PR's reviews and their states, sign-off comments, requested reviewers and, for a release-order gate, which tags contain the named PR, and one tool-less verifier call (repo checklist, no checkout) says which gates those clear; it cannot add findings, and a gate it clears without evidence stays open. Something cleared: a short **Switchboard gate re-check** is posted (`ready` approves with `review_event: verdict`). Nothing changed: nothing is posted and the thread hears which gates are still open. Every re-check judges all the gates of the last full review again, so a dismissed approval opens its gate again. A new commit makes the next request a normal incremental review; `re-review full` always reviews.

**Posting.** With `review_event: comment` (the default) every review is a COMMENT. With `review_event: verdict`: `ready` APPROVEs, `changes-needed` (a confirmed blocking finding) REQUESTs CHANGES, `incomplete` and `gated` stay COMMENT, and so does your own PR (GitHub refuses a verdict on it). A fix plus a `re-review` that comes back `ready` approves and replaces the earlier change request. Re-reviews are incremental: earlier findings are reported resolved, still open or obsolete, and only files whose change differs get full depth (`re-review full` reads everything). Several requests queued for one PR fold into the newest.

**Logins.** Reviews use the accounts in `accounts.yaml` through `accounts:` in `pr-review.yaml`: Codex first, then the next login, then Claude (`fallback: any`). When a call hits a usage limit it moves to the next login and the limit is written into that account's cooldown, so the limit is shared with builders: a busy review day can push builders onto another login and the other way round. If every login is held the review fails with the earliest reset and `re-review` after that works. A Claude login also needs its own token: run `switchboard account review-token <alias>` (stored in the Keychain as `switchboard-review-token/<alias>`); a Claude account without one is skipped. A Codex account that another tool also drains should carry `shared: true` until the Harness job is retired.

**Set up (once).**
1. Create the Slack app from the Harness manifest (Socket Mode, `connections:write` app token, bot token), invite it to the channel and copy the channel id.
2. Store both tokens; each command prompts without echoing:
   ```sh
   security add-generic-password -s hermes-orchestrator-slack -a app -w
   security add-generic-password -s hermes-orchestrator-slack -a bot -w
   ```
3. Copy `config.example/pr-review.yaml` to `pr-review.yaml` in the config directory. Fill in `slack.channels`, `slack.requesters` (Slack member ids, or `["*"]`), `repos`, `rules` and `accounts`; each served repository needs `prompts/pr-review/references/<name>.md` and `calibration-<name>.md`.
4. `gh auth login` as the daemon's user, with access to every served repository.
5. `switchboard pr-review doctor --config DIR`; read any `warn` and decide (Codex is a `warn` if you have none); only a `fail` blocks. Its `reviewer` line is the daemon's own state (running, Slack connected, last event), or `could not check` when the daemon is not running.
6. Set `slack.dry_run: true` to try it in Slack without posting, or run `switchboard pr-review run <PR> --dry-run --config DIR` without Slack.
7. Set `enabled: true`. The daemon restarts on the config change (with `self_update` off, run `switchboard restart`) and connects to Slack; the PR reviews page then reads `Slack: connected` and `Reviewer: running`. Mentions from the last `slack.catch_up_hours` that were never handled are picked up. The page lists requests whenever `pr-review.yaml` exists, so CLI dry runs show while the reviewer is off.

**Operating it.**

| Want | Command |
|---|---|
| Recent requests | the dashboard's Agents, **PR reviews** page, or `switchboard pr-review list [--state failed] --config DIR` |
| One request: runs, calls, findings, posted body | `switchboard pr-review show <request id> --config DIR` |
| Review one PR from the terminal | `switchboard pr-review run <PR> [--dry-run] [--full] [--force] --config DIR` |
| Replay a merged or closed PR (posts nothing) | `switchboard pr-review run <PR> --replay --config DIR` (implies `--dry-run --force --full`) |
| Tokens per day, repo, scope and role; the shell commands Codex ran | `switchboard pr-review usage --days 7 --config DIR` |
| What the reviews teach (findings' fates, refuted candidates, late findings) | `switchboard pr-review learn --days 7 [--out DIR] --config DIR` |
| Prove the sandbox and the logins | `switchboard pr-review doctor --config DIR`; `doctor --live` makes one small real call per login (run after every `claude` or `codex` upgrade) |
| Compare with the Harness bot before cutover | `switchboard pr-review shadow --days 14 --config DIR` |

**What keeps a review contained.**
- **Sandbox.** Claude runs `--restricted --tools Read,Grep,Glob` with an empty per-run config directory under a `sandbox-exec` profile; Codex runs under a generated read-only, no-network permission profile. Your home directory is denied (`isolation.sandbox: required`), and each call's login copy lives in a private directory deleted when the call ends. No GitHub or Slack token is in a session's environment.
- **Instruction files removed.** `CLAUDE.md`, `AGENTS.md`, `.claude/` and `.codex/` are deleted from the PR head before any session starts; the target repository's guidance is read at the merge base instead.
- **Output guard.** A body with anything secret-shaped is `blocked` and never posted.
- **Single instance.** One daemon owns the Slack connection and the queue; two requests for one PR run one after the other, with `limits.review_concurrency` reviews at a time.
- **Restart drain.** A daemon restart waits up to `drain_minutes` (bounded by `self_update.max_wait_minutes`) for reviews in flight, so self-update can be delayed by up to 20 minutes while a review runs; the drain is logged and shown on Home. A review cut off anyway is requeued and finishes after the restart.

## Dashboard

The dashboard (`/app/`; `/` redirects there once it is built) follows the device's light or
dark setting (Settings > General > Appearance can force one, and the choice is kept on that
device). It has **four places**: Home, Tasks, Chat and Settings (a tab bar on phones, a rail on
a laptop), and a **+ New** button that starts a task. [HOW-IT-WORKS "The dashboard"](../HOW-IT-WORKS.md#the-dashboard)
describes the layout in plain words, with screenshots. The old links still work: `/inbox` and
`/questions` go to Home (`/app/`), `/agents` to Tasks with the *Moving* view
(`/tasks?view=moving`), `/personas` to Settings > Agents (`/settings/agents`), and a redirect keeps
the query string and the hash. Everything shows a task by its **short title** (at most 28
characters, made from the full title; the task and run pages keep the full one) and one status
vocabulary: Needs you, Working, Waiting, Stuck, Failed, Done and Cancelled (plus Draft).
Nothing puts a raw id in primary text; ids live under **Details**.

- **Home** (`/app/`): four answers, top to bottom. *Needs you* (approvals, questions, failures,
  stuck runs, a PR whose checks fail, issues From Linear; its count is every row listed under it),
  *Moving* (tasks being worked on), *Ready* (PRs being watched, deliveries, finished runs, stack
  reviews; a task is listed once, under Moving or under Ready) and a capacity strip: how much each
  account has left, and its state in a word when it cannot take work ("cooling until 11:00 PM",
  "needs login"), those accounts first. The tab badge counts *Needs you*. It reads `GET /api/home`
  and `GET /api/inbox/items`, and only links and opens; a row's primary button opens the page
  where you answer. It refreshes live, a PR watch's checks and comments too.
  - **Snooze** an item for an hour, until this evening or until tomorrow morning (a snooze lasts
    at most 7 days and ends early when the item has new activity). **Clear** removes a delivery, a
    stack review, a finished run or a paused run (a question or a failure cannot be cleared; a
    clear also ends on new activity). Both show a toast with **Undo**.
  - By touch, swipe a row right to open it and left to snooze it for an hour. By keyboard, `j`
    and `k` select, `Enter` opens, `e` clears, `h` snoozes for an hour and `u` undoes.
- **Tasks** (`/app/tasks`): every task in one section, with its status pill and one next step:
  *Needs you*, *Moving* (with *Up next*, the queue, inside it; folded on a phone), *Snoozed* and
  *Done* (the newest 50, with the full count). A task leaves for *Done* only by **Done** or
  Cancel, or when its PR merges or closes. The queue reorders by drag handle on a laptop,
  long-press on a phone, or its row menu. Filter with `/`, by repository, or *Watching PRs* (the
  PR watches, each with **Stop**).
  - A row's **⋯** menu: **Pin** (pinned tasks come first) or Unpin, **Move to top**, **Snooze**
    for an hour, until this evening or until tomorrow, and **Done**; a snoozed task offers
    **Wake**. Snooze, pin and top are kept on the server, so every device sees them.
  - **Done** waits out a 5-second **Undo** before it closes the task (leaving the page sends it
    at once); a delivery already closed when its PR opened moves to *Done* at once, with Undo.
  - By touch, swipe a row right to open it and left to snooze it for an hour.
<!-- 056 -->
- **Agents > Spend** (`/app/agents/spend`): who burned what today or this week (UTC): totals,
  the top spenders with their agent and task links, by role, by account and the last 7 days.
  Home's **Spend** card shows today and the week against `budget.daily_usd` /
  `budget.weekly_usd` (off by default; crossing one drains crew, or holds new starts with crew
  off, until you **Lift** it) and the **Budget mode** switch (frugal, normal, wild). API:
  `GET /api/spend`, `GET /api/spend/controls`, `POST /api/spend/mode`, `POST /api/spend/lift`.
<!-- end 056 -->
<!-- 057 -->
  The card's **Orchestrator wakes** row counts today's composed-task wakes, their average
  dollars, and the events Core folded into another wake or handled without one (roadmap 057:
  coalesced wakes, waits that wake only for a decision, quiet usage limits, a loop guard with
  one operator question, and a slim Sonnet session for routine wakes).
<!-- end 057 -->
<!-- 048 -->
- **Agents > All agents** (`/app/agents`): every agent Switchboard started. That means runs, and
  the agent sessions that are not runs: orchestrator turns, asks, and (folded under *Short runs*)
  the PR judge and the labeller. Live agents come first, and role, repo and state filters are kept
  in the URL. `/app/agents/<id>` shows one agent's transcript, the asks about it and a composer.
  **Ask** (the default) answers a side question in its own session and never interrupts the
  agent. **Steer** messages a live run, after a confirm. API: `GET /api/agents`,
  `GET /api/agents/{id}`, `GET /api/agents/{id}/transcript` (+ `/stream`, `/{seq}/body`),
  `POST /api/agents/{id}/ask`, `GET /api/agents/{id}/asks`. In `switchboard.yaml`,
  `agents.ask_model` (default `claude-sonnet-5-5`) is the Ask model and `agents.ask_per_day`
  (default 40) caps asks across all agents per UTC day. Settings > General > **Chat look** picks
  Auto (terminal on a desktop, hybrid on a phone), Terminal or Hybrid for this device. See
  [HOW-IT-WORKS §5d](../HOW-IT-WORKS.md#5d-agents-every-agent-ask-and-the-terminal-look).
<!-- end 048 -->
<!-- 050 -->
- **The task card**: every task page (and the agent view of a run) opens with what is going on,
  in Core's words: doing now, done so far, and why it stopped (the error in plain words, the
  failing command and its exit code, who stopped or paused it). **Explain** adds a model summary.
  **Retry** reruns the failed part on the same branch (a composed task's failed agent is
  respawned), at most `tasks.retry_limit` (default 3) times per task. **Resume** continues a
  stopped or paused task. **Start over** makes a new attempt from fresh main, keeping the approved
  plan by default, cancels the old task and closes its open PRs with a link to the new one. API:
  `GET /api/tasks/{id}/situation`, `POST /api/tasks/{id}/retry`, `/resume`, `/start-over`,
  `POST /api/agents/{id}/explain`; orchestrator tools `retry_task`, `resume_task`,
  `start_over_task` (on your own message only). See
  [HOW-IT-WORKS §5e](../HOW-IT-WORKS.md#5e-every-task-explains-itself-retry-resume-start-over).
<!-- end 050 -->
- **Chat** (`/app/chat`): the orchestrator conversation, Telegram and dashboard messages alike;
  "Load older" pages back.
  - A **crew row** (phones) or **crew panel** (laptop) shows every agent as an avatar with a
    status ring and a one-line note; tapping an agent opens its run, or the question it waits on.
  - **Notices** (health and orchestrator warnings) are small pills, not chat bubbles. They are stored as
    their own message kind (`messages.kind = "notice"`, schema version 12); replies and your
    messages have no kind. Stall and Linear messages still have no kind, so they show as chat
    bubbles.
  - Questions, approvals, a delivered PR ("PR ready") and task drafts the orchestrator wrote are
    **action cards**: one frame, at most three choices, and once answered the card collapses to
    one line ("You allowed this - 3:41 PM"). A PR card offers Review, Open PR and Ask for changes;
    a draft card offers Start, Edit and Later (Edit opens the sheet with the draft filled in and
    cancels the old draft only if it is still a draft).
  - A **working indicator** shows typing, "Working... n steps" (a fixed plain sentence for each
    tool, never a command) and "Worked for ..." once the orchestrator replies. Replies open with a
    one-sentence summary.
  - The composer's **+** opens **New task** as a sheet (full height on phones, a side sheet on a
    laptop). `/app/tasks/new` shows Home with the sheet open. New task has template chips
    (while title and description are empty), a Mode select, a Persona select and the repository;
    start now, queue, or save as a draft.
- **Run page** (`/app/runs/<id>`) reads as a story: a header with a status sentence ("Builder needs
  you.", "Builder - editing the config. Started 4 min ago."), then the **Plan** (a checklist from the agent's
  own to-do list, with "Step k of n"), then the **Work** (a grouped plain-English timeline, newest
  last; the *Show raw log* switch shows every event, redacted), then the **Result** (files
  changed, grouped by folder), and a composer at the bottom: Send queues your message, and
  *Send now (interrupts current step)* in the menu interrupts. **Pause** interrupts; **Stop**
  asks first. **Details** holds the repo, run id, worker (role, runtime, account, branch),
  heartbeat and effective setup. Answering a question records the run's move back to running,
  so the timeline shows "Waiting for you" and then the run carrying on.
- **Question page** (`/app/questions/<id>`): one pending question as a card. `a` and `d` allow or
  deny the open permission or approval; an answer that no longer counts (409) leaves a notice
  naming the question until you dismiss it.
- **Task detail** (`/app/tasks/<id>`): the task's runs with the worker behind each, the newest
  run's activity, and its status history.
- **Settings** (`/app/settings`) is six pages, General, Repositories, Agents, Accounts,
  Integrations and Advanced: a grouped list on a phone, a sub-nav on a laptop.
  - *General*: who you are signed in as (via Tailscale), the build version and **Appearance**
    (System, Light or Dark, kept on this device).
  - *Repositories*: **Add repo** registers a GitHub repo (a picker of what the daemon's gh login
    sees, or a typed `owner/name`), follows the clone, and shows the root `chattr +i` lines when
    the server needs them; each repo's delivery settings.
  - *Agents*: list, create, edit, archive and restore personas (see
    [Personas](#personas-modes-and-repo-native-setup)).
  - *Accounts* (Settings › Accounts, `/app/settings/accounts`): each account's health in plain
    words, a capacity bar per usage window ("58% left", a pace word, when it resets), its state
    when it cannot take work, the fix line and **Check now** (a press within 30 seconds of the
    last probe answers from it; enable, disable and login stay on the CLI).
  - *Repositories* also holds the permission presets: a **preset** per repository over the grants below it: *Ask me first* (no
    standing grants), *Edit freely* (read and edit in the worktree; commands still ask), *Edit
    and run* (adds commands) and *Custom*, each for a duration you pick. A preset only revokes and
    creates ordinary grants, shown as chips with "n min left" and Revoke; it never touches an
    all-repo grant or a yolo repo. A yolo repo reads *Auto (default)* (inherited from `switchboard.yaml`) or *Auto (repos.yaml)* and its picker is
    disabled; an all-repo grant makes the repo read *Custom*. "Customize by role" keeps the
    per-role grant editor.
  - *Integrations* (it replaces Connections; `/settings/connections` redirects): GitHub (with each repo's push and protection checks), Linear, GitHub issues, Telegram status and MCP servers.
  - *Advanced*: the workflow engine settings (python or LangGraph, see [Workflow executor](#workflow-executor-m5)).
- **Command palette and keyboard map.** `Cmd-K` (`Ctrl-K`) opens a palette to jump to a page,
  a task or a PR, or to run an action: start a task or a delivery, **stop watching** a PR (with
  the same 5-second Undo as the PR row; the stop is sent when it ends) and **approve a plan**
  (it asks first, inside the palette, with Cancel selected, so Enter twice approves nothing). It
  never pauses or stops a run and never grants a permission. `?` opens the keyboard map; both
  read one registry, so the map always lists the keys that work.
- **Failure questions** offer "Retry on another account" after a rate limit or a login
  failure: the button opens one button per account that can take the run.
- **Deliveries** (M4): the delivery timeline on the task page, the plan page
  (`/app/tasks/<id>/plan`: approve, request changes, edit), delivery cards in the
  chat and Home's *Ready* (a delivery links to its task page, which has the PR link), workflow question cards, New task's Deliver mode and each
  repo's delivery settings under Settings (see [Deliveries](#deliveries-m4)).
- **Linear** (M4L): the Linear card under Settings, *From Linear* in Home's *Needs
  you* (Start), the Linear badge, banners and write-back rows on a Linear task's page
  and plan page, and New task's From Linear (see [Linear intake](#linear-intake-m4l)).
- **Stack reviews** (M4b): New task's **Review stack** mode (the PR-link request), the
  review page (`/app/stack-reviews/<id>`: per-PR and whole-stack findings, freshness,
  Check now, Rerun, Export, History), completed reviews under Home's *Ready*, and
  "Open stack review" on a stack task's page (see [Stack review](#stack-review-m4b)).
- **Installable** (PWA): add it to the home screen or install it from the browser. The
  service worker caches the app shell only and never answers `/api` requests. <!-- 086 T9 -->Telegram
  is the notification channel; web push is an opt-in pointer ("N need you", opens the
  inbox) once `push:` and `SWITCHBOARD_VAPID_PRIVATE_KEY` are set (see
  [Telegram](#telegram)). The service worker then imports only `push-sw.js`.<!-- end 086 T9 -->

A dot in the header shows whether the event stream is live (green), connecting (amber) or
offline (red); a banner appears under the header when it is not live. Pages update without
a reload.

**API additions** (the repolish; the typed client is regenerated, see below):

- `EventOut.step`: each activity event carries a plain-English `step` (`EventStepOut`: `kind`,
  `icon`, `text`, `group`, and `resets_at` for rate limits; null on events that are not on a run),
  also on live frames. The raw `kind` and
  `data` stay for the raw log.
- `RunDetailOut.plan`: the agent's to-do list (`[{text, state: pending|active|done}]`), or null.
- `TaskOut.short_title`, `ActiveRunOut.short_title` and `DeliveredOut.short_title` (computed, at
  most 28 characters); `DeliveredOut.task_status`.
- `TaskOut.origin`: `dashboard`, `orchestrator`, `workflow` or `linear` (null on tasks made
  before it existed; `telegram` is reserved and unused).
- `ActiveRunOut.minutes_since_output`: the heartbeat's quiet minutes, on `/api/overview`.
- `GET /api/inbox/items?cleared=` returns `{items}`: each has `key` (`kind:subject`), `kind`
  (`approval`, `question`, `stuck`, `delivery`, `stack_review`, `finished`, `paused`), `section`,
  `title`, `detail`, `at`, `role`, `href`, `primary` (the button text) and the ids it points
  at (`run_id`, `question_id`, `task_id`). `POST /api/inbox/items/{key}/snooze`
  (`{until}`, an aware time; capped at 7 days), `.../clear` and `.../restore` return 200; a bad
  key or time is 422, an unknown key 404 and clearing an item that cannot be cleared 409. They
  write `inbox.snoozed`, `inbox.cleared` and `inbox.restored` events.
- `OverviewOut.needs_you`: the count behind the badge. `pending_questions` stays for older
  clients.
- `MessageOut.kind`: `notice` for health and warning messages, null for chat. Schema
  version 12 adds the `messages.kind` column; older rows read null.

Build it (Node.js 22.12 or later; Node is needed only to build, not at runtime):

```bash
cd switchboard/web-ui
pnpm install --frozen-lockfile
pnpm run build    # type-checks, builds web-ui/dist, checks the service worker
```

The daemon serves `web-ui/dist` under `/app/` (`dashboard_dir` in `switchboard.yaml`
overrides the location). Without a build it still starts: `/` then shows the M1 inbox
(always at `/inbox`) and `/app/` is 404. After changing the API:
`uv run switchboard openapi --out web-ui/openapi.json`, then `pnpm run gen:api` in
`web-ui/` (the typed client is generated from it; `tests/test_openapi.py` and the Vitest
schema test fail while either is stale).

## Crew desk (088)

<!-- 088 docs -->
The Crew desk (`/crew`, the Asks tab today) is where you rule on your crew protocol's asks and verdicts, and where Switchboard hosts your crew loops as the host actuator. It is off by default.

```yaml
# switchboard.yaml
crew_platform:
  enabled: true
  repo: platform              # a repos.yaml alias: the platform checkout that holds scripts/crew/crew.py
  person: mustafa             # whose asks the desk shows
  email: you@example.com      # crew's policy `email`: how the controls find this host's loops
  python: /usr/bin/python3    # absolute; runs crew.py and the bridge (stdlib only, 3.10+)
  env_file: /abs/path/crew.env   # optional, absolute
  gh_config_dir: /abs/path/gh    # optional, absolute: GH_CONFIG_DIR for crew's gh calls
  refresh_minutes: 10         # 2..120: how often the desk re-reads crew (also the latency of Stop now reaching the desk)
  tick_minutes: 5             # 1..60: how often crew's own tick runs here
  timeout_s: 60               # 5..600 per crew.py call
  loops:                      # how many of each role to host (0..8), optional account per role
    builder: {count: 1, account: main}
    reviewer: {count: 1, account: codex-a}   # 089: a Codex account runs the loop on Codex
    # a role may also name `model` and `effort` (low, medium, high, xhigh, max);
    # `each` sets any of the three for one loop, by its number:
    # reviewer: {count: 3, account: claude-b, each: {3: {account: claude-a, model: claude-fable-5-2, effort: low}}}
```

**One loop's account, model and effort.** A role's `account`, `model` and `effort` apply to all its loops; `each.<n>` overrides any of them for loop `<n>` (`reviewer3`), and what it leaves out stays the role's. The model and effort are frozen into the run when it starts, over the persona's; a loop with neither set keeps the persona's. A loop that is resumed stays on the account its last run used.

<!-- 089 -->**A loop on a Codex account** runs on Codex: the `danger-full-access` sandbox with approvals `never` (the crew lane's full access and skip-permissions), the same crew keys and `CREW_STATE_DIR`, and a question it asks (`requestUserInput`) declined unanswered, never put to you. crew's tick sees it like a Claude loop (`claude agents --json` lists its Codex thread id as `sessionId`; `--bg --resume` resumes that thread, or starts a fresh one with crew's launch prompt when Codex no longer has it). crew cannot read a Codex loop's context (it reads Claude transcripts), so its tick warns `context unread` and never rotates it at the ceiling. With no account named, a loop runs on any Claude account.<!-- end 089 -->

**Where the keys come from.** `LINEAR_API_KEY`, `SLACK_USER_TOKEN` and `CIRCLE_TOKEN` are read from the daemon's environment first, then from `env_file`, once per job. They reach only the `crew.py` subprocess and `crew_loop` runs, never any other run. `switchboard doctor` prints each key's source (`env`, `env_file` or missing), never its value.

**The principle.** Switchboard runs crew's code from the platform checkout and never changes the protocol. It copies no regex, kind rule or tick decision: reads and rulings go through a Switchboard-owned bridge that imports `crew.py`, and the tick is crew's own `agent --tick --apply`. When crew renames or reshapes something the bridge needs, the desk shows "not read: protocol changed (...)", doctor names the missing function, and nothing is written. Switchboard follows the protocol; it does not move it. A ruling is written as `ruled <subject>: <answer> (<Name>, in writing)`, and the name comes from your Slack token, not config.

**The crew lane's risk.** Loops run as you: your own credentials, full access, skip-permissions, and no `AskUserQuestion`. Nothing sends a message into a running loop (no Steer). Switchboard's own safety rules do not bound what a crew loop can do; crew's protocol does. Turn it on only for a host and an account you accept that for.

**Controls** (the Crew desk's Loops tab, Telegram `/crew pause|stop|resume`, and `POST /api/crew-platform/host/{pause|stop|resume}`):
- **Pause**: the tick runs nothing more; live loops keep running.
- **Stop now**: every live loop is stopped and recorded in crew as `off`, then the host is stopped.
- **Resume**: the tick runs again. It does not restart loops you stopped: crew holds an `off` until the person starts it, so use the loop's own **Start**.
- **Start** (per loop): starts a loop crew is holding.

**Do not also run crew's own scheduled tick on this host.** Switchboard shares crew's state dir (`<state>/crew`), tick lock and records; two ticks would fight over them. Doctor warns when it sees one.

Spec: `docs/superpowers/specs/2026-11-17-088-crew-inbox-design.md`. Plan and record: `docs/superpowers/plans/2026-11-17-088-crew-in-switchboard.md`, `...-execution.md`.
<!-- end 088 docs -->

## Access

Tailscale only; there is no other login. Every request (API, dashboard, M1 pages) must
carry the `Tailscale-User-Login` header equal to `tailscale_login`; `tailscale serve`
adds it for you, anything else gets 403. `GET /api/me` returns the login the daemon
saw. State-changing requests from another site are rejected (same-origin check on
`Sec-Fetch-Site`/`Origin`), and so is the event stream. Expose the daemon only with
`tailscale serve`, never Funnel. The `auth` section in
`config.example/switchboard.yaml` is an unused leftover kept commented out (no Google
sign-in). <!-- 086 T9 -->The `push` section turns on web push (086); see [Telegram](#telegram).<!-- end 086 T9 -->

## Run it locally

```bash
cd switchboard
uv sync
cp -r config.example ~/switchboard-config   # then edit the three files
export SWITCHBOARD_TELEGRAM_TOKEN=<bot token>   # only if telegram_chat_id is set
uv run switchboard serve --config ~/switchboard-config
```

For a laptop, remove `bind_socket`, `worker_user` and `worker_cli` from
`switchboard.yaml` (agents then run as you, listening on `bind_host:bind_port`) and set
`worktree_root`, `db_path` and the repo and account paths to local directories. Build
the dashboard once (`cd web-ui && pnpm install --frozen-lockfile && pnpm run build`), then open it through
`tailscale serve --bg 8700` (`https://<laptop>.<tailnet>.ts.net/app/`) so the login
header is added; a plain browser tab on `localhost:8700` gets 403.

To work on the UI with hot reload, run the daemon as above and, in `web-ui/`,
`VITE_DEV_LOGIN=<your tailscale_login> pnpm run dev`, then open
`http://localhost:5173/app/`. The Vite dev server proxies `/api` to the daemon on
`127.0.0.1:8700` (`SWITCHBOARD_URL` overrides) and adds `Tailscale-User-Login:
$VITE_DEV_LOGIN` itself, so only use it on your own machine.

The bash sandbox works on macOS (seatbelt) and Linux (bubblewrap, plus `socat`), and
sessions refuse to start when it is unavailable. Set `sandbox.enabled: false` only on a
laptop where it is not available (since M4S it is a config error in server mode, and on a
laptop the sandbox is the only limit on what commands reach).

Configuration (`config.example/`):

| file | contents |
| --- | --- |
| `switchboard.yaml` | database, worktree root, Tailscale login, caps, stall minutes, models, `account_fallback`, bind socket or address, web base URL, Telegram chat id, orchestrator switch, model and account, worker user and wrapper, Codex settings, optional `plugin_dir`, sandbox, optional `dashboard_dir`; Pair: `auto_retry_crash`; M3c: `claude_cli`, `probe_timeout_seconds`, `health_interval_minutes`, `usage_skip_percent`, `session_copy_timeout_seconds`, `gh_cli`, `gh_config_dir`, `repos_root`, `worker_group`, `repos_file`, `home_confinement`, `home_read_allow`; M4: the `delivery:` block (`max_correction_cycles`, `output_retries`, `fixup_cap`, `rebuild_cap`, `routine_answer_minutes`, `codex_routine_tool`, `check_worker_cli`, `validation_log_dir`); M4L: `linear_config_dir` and the `linear:` block (`label`, `poll_seconds`, `auto_start`, `require_own_label`, `max_open`, `max_comments`, `write_back`, `write_state`, `started_state`, `review_state`); M4b: the `stack_review:` block (`max_prs`, `freshness_cache_seconds`, `check_min_seconds`, `snapshot_timeout_seconds`, `max_commits_per_pr`, `max_files_per_pr`, `max_body_excerpt`); M4R: `heartbeat:` (ten thresholds and switches; Pair Task 18 adds `session_start_seconds`), `budget:` (the per-task caps, `extend_percent`, `codex_usd_per_mtok`; 056: `daily_usd`, `weekly_usd`, `frugal_model`; and top-level `budget_mode`) and `hooks.events` (operator event hooks); 057: `compose.wake_coalesce_s` (90), `compose.wake_skip_routine`, `compose.limit_quiet`, `compose.wake_rewake_s` (60), `compose.max_wakes_per_hour` (6), `compose.wake_slim` and `orchestrator_wake_model` (`claude-sonnet-5-5`), each defaulting to the cheaper wake; 055: `review:` (`github_conversation`, off by default, and `github_rounds`, 3; 038: `fallback`, `claude` or `wait`, and `fallback_after_min`, 10); M4S: the `egress:` block (`mode`, `staging_dir`, `model_hosts`) and `sandbox.network_allowed_domains: []`; `sandbox.allow_local_binding` (sandboxed commands may listen on localhost ports, macOS only, off by default; doctor WARNs) |
| `accounts.yaml` | Claude and Codex accounts: alias, provider, config directory (a logged-in `CLAUDE_CONFIG_DIR` / `CODEX_HOME`), max concurrent runs; M4S: optional `model_key_env` (the account's own provider key from the daemon's environment; doctor WARNs); 038: optional `shared` and `shared_reason` (another tool drains it: reviews prefer Claude) |
| `repos.yaml` | repos cloned on this machine: alias, path, default branch, commands the agent may run without asking, `roles:` (repo skills per persona role), `allow_mcp`; M4: `github:` (owner/name), `validation:` (`commands:` with `name`, `run` argv, `cwd`, `timeout_seconds`, `required`; `network` and the laptop opt-ins `macos_network` / `linux_network` are refused or UNUSED since M4S: validation is offline), `review.checklist`, `review.required_before_pr` (076), `publish.draft`; M4L: `linear_team` (the Linear team key), `linear_project`; M4R: `hooks:` (workspace hooks per phase); M4S: `egress.hosts` (the exact hosts the repo's builder may reach), `exfil_scan.ignore_paths` (fixture paths the pre-PR scan skips). `switchboard repo add` appends to it (at `repos_file` when set) |

**Changing settings from chat.** Ask the orchestrator to change a setting in your own
message and it calls `change_config` with dotted keys (`connectors.claude`) and a
one-line reason; Core changes `switchboard.yaml` at once, with no tap. Only a wake caused
by your own message can do this: in any other wake (a run going idle, a question, a
worker's text) the tool is refused. Core applies the change in memory and validates the
whole result with the daemon's own loader. It refuses, with the reason the orchestrator
sees: an unknown key, an invalid value, an empty change, a no-op, a value or reason with
an invisible or control character, a change that would add, drop or repeat a comment, any
key of `accounts.yaml` or `repos.yaml`, and the keys it never changes from chat (Core's
deny set, `config_changes.DENIED`; you edit them by hand): executables and CLI paths
(`claude_cli`, `worker_cli`, `codex_cli`, `codex_worker_cli`, `gh_cli`,
`delivery.check_worker_cli`, `mockups.browser`, `code_graph.server`,
`code_graph.builder`), credential and config dirs
(`gh_config_dir`, `linear_config_dir`, `telegram_token_file`, `home_read_allow`), worker
isolation (`worker_user`, `codex_worker_user`, `worker_group`, `home_confinement`),
`hooks`, `plugin_dir`, the state, worktree and repo roots (`db_path`, `worktree_root`,
`repos_root`, `repos_file`, `eval_dir`, `delivery.validation_log_dir`,
`delivery.graph_saves`, `egress.staging_dir`, `dashboard_dir`), and the web login and
binding (`tailscale_login`, `bind_host`, `bind_port`, `bind_socket`, `web_base_url`,
`auth`, `push`, `telegram_chat_id`, `github_issues.operator_login`). A whole block over a
denied key (`delivery`, `mockups`) is refused too. Then Core re-reads the file and refuses
if it changed meanwhile (checked again just before the replace), copies the old file to
`switchboard.yaml.bak-<UTC stamp>-change-<id>`, and writes the new one atomically with
comments and key order kept (ruamel.yaml). A `config.changed` event records the keys, the
leaves that changed, the flagged ones, your message that asked, the backup and both
SHA-256s (migration 24, `config_changes`). You get one quiet notice in the chat (an Unread
badge, no Telegram push): "This changes a security setting" first when a changed leaf is
`yolo`, under `sandbox`, `egress` or `connectors`, a GitHub or Linear intake trust switch,
`budget`, a cap, `max_concurrent_runs` or an account key (decided from the leaves that
change, so a whole block flags as its children would), then the reason, the whole diff,
the backup path and "It takes effect on the next daemon restart": the daemon reads
`switchboard.yaml` only at startup.

**Restarts and self-update (060).** `switchboard restart --config DIR` or `POST
/api/admin/restart` restarts the daemon in place: the same graceful shutdown as
SIGTERM, then `os.execv` of the same argv (same terminal, environment and `uv run`
wrapper; no launchd). Running agents do not hold it (recovery re-attaches them); a run
that is `starting`, a start in flight, a push or publish and a host command do, for at
most `self_update.max_wait_minutes` (10), then it restarts anyway. With `self_update`
on (default: a macOS laptop; off with `worker_user`), every `poll_seconds` (120) the
daemon also restarts itself when a file of its config (`switchboard.yaml`,
`accounts.yaml`, the repo list) changed and the new config loads, and when origin's
default branch moved ahead of its own checkout (on that branch, no tracked change):
it fast-forwards, runs `uv sync --locked` first when `pyproject.toml` or `uv.lock`
changed, and says "Restarted (pulled main a1b2c3d..e4f5a6b, 2 commits)." or
"Restarted (repos.yaml changed)." in the chat. A config that does not load, or a failed
sync, is not applied: one attention notice, and the daemon keeps running. Changed web
UI sources are named in that line when a built dist is served (`pnpm run build`
rebuilds it; no restart needed for the dist).

## Command line

```bash
switchboard serve --config DIR
switchboard restart --config DIR                    # 060: the running daemon restarts in place
switchboard task add --config DIR --repo app --title "..." [--body "..."] [--queue] \
  [--mode plan|code|review|review_stack] [--persona NAME]
switchboard pr-review run PR_URL --config DIR [--dry-run] [--full] [--replay]  # 077: review one PR now; --dry-run posts nothing; --replay reviews a merged PR as a dry run
switchboard pr-review list --config DIR [--state failed]  # recent PR review requests
switchboard pr-review show REQUEST_ID --config DIR  # runs, calls, findings, the posted body
switchboard pr-review usage --config DIR [--days 7]  # tokens and shell commands per day, repo, role
switchboard pr-review learn --config DIR [--days 7] [--out DIR]  # what became of each finding
switchboard pr-review doctor --config DIR [--live]  # tokens, gh, knowledge, logins, sandbox, reviewer state
switchboard pr-review shadow --config DIR --days 14  # replay Harness's reviews, compare (cutover)
switchboard wiki init --config DIR  # 079: start the reviewer wiki (<state>/pr-review/data/wiki)
switchboard wiki check --config DIR  # run the gate's eight checks on the working tree
switchboard wiki commit -m "what changed" --config DIR  # gate, then commit or stash the change
switchboard wiki select --repo NAME [--path P ...] [--text T] --config DIR  # pages a PR would get
switchboard account review-token ALIAS [--remove]   # the Claude token PR reviews use
switchboard account login ALIAS                     # provider login, then verify (needs a terminal)
switchboard account list [--json]                   # status, usage and fix line; never probes
switchboard account check [ALIAS] [--accept-login]  # probe now
switchboard account disable ALIAS [--reason TEXT]   # stop using it until `enable`
switchboard account enable ALIAS [--clear-cooldown] # clear disable / a run's switch-off
switchboard persona list --config DIR [--all]      # seeds the presets on a new database
switchboard repo add owner/name [--alias A] [--default-branch B]   # clone and register
switchboard repo list                               # registered repos
switchboard repo setup --config DIR [ALIAS]        # what a worker finds in each repo
switchboard repo mcp-pin ALIAS [--runtime claude|codex] [--yes] [--list] [--unpin NAME]  # pin MCP servers (M4S)
switchboard repo trust-git-config ALIAS [--yes]    # laptop: trust a changed .git/config (M4S)
switchboard egress render [--out DIR]              # server: hosts files for egress-setup (M4S)
switchboard egress status                           # server: namespaces, hosts sha, proxy sockets
switchboard codex-trust --config DIR               # old Codex trust blocks; not needed since M4S
switchboard linear login [--key-stdin]              # store the daemon's Linear key (M4L)
switchboard linear status                           # who the key is, mapping, last poll
switchboard linear logout --yes                     # move the key aside (never deleted)
switchboard stack-review add URL... [--repo A] [--persona-pr N] [--persona-stack N]  # a draft (M4b)
switchboard stack-review list [--limit N]           # stack reviews, newest first
switchboard stack-review export ID [--snapshot SS] [--pr N] [--out FILE] [--allow-findings]  # Markdown
switchboard backup --config DIR --out DIR          # online backup of Core and the graph saves (M5; as the daemon user)
switchboard workflow executor WF_ID python          # move a LangGraph workflow to python, one way (M5; as the daemon user)
switchboard grants list [--json]                    # permission grants in force and waiting proposals (yolo mode; as the daemon user)
switchboard grants add --repo ALIAS|* [--roles *|LIST] [--kinds *|LIST] [--minutes N] [--reason TEXT]  # run without asking
switchboard grants revoke GRANT_ID                  # ask again
switchboard crew-loop list [--json]                 # 088: crew loops this host runs (as the daemon user)
switchboard crew-loop launch LOOP --prompt-file F [--account A] [--resume-note N] [--resume SESSION]  # waits up to 60 s; prints the id; exit 3: no room; the account defaults to crew_platform.loops' for the role
switchboard crew-loop stop ID --code C              # waits up to 60 s
switchboard crew-loop policy                        # writes <state>/crew/agent/policy.json (crew's own shape) from crew_platform.loops
switchboard crew-loop auth [--json]                 # 088 R3: {"loggedIn": ...}: a Claude account (089: or an account crew_platform.loops names) is usable; with loops configured the daemon runs crew's own `agent --tick --apply` every crew_platform.tick_minutes with <state>/crew/bin/claude (a shim onto these commands) first on PATH, each line a `crew.tick` event; remove crew's own cron/launchd tick (doctor warns)
switchboard gate [--json]                           # 034: the gate checklist (k/n) and interrupts per day (read-only)
switchboard scorecard [--day YYYY-MM-DD] [--json]   # 054: one UTC day's scorecard and the metrics crew gets (read-only)
switchboard spend [--day|--week] [--json]           # 056: token spend by agent, role, task and account (read-only)
switchboard review learn [--week YYYY-Www] [--json] [--out FILE]  # the week's review-learning brief (read-only)
switchboard github login|status|logout [--daemon-user USER] [--yes]  # the daemon's gh login (M3c; logout needs --yes)
switchboard github issues status                    # GitHub issues intake (Phase 2b; off by default)
switchboard pr watch PR | list [--all] | stop|rewatch|check WATCH_ID  # the PR watcher (Phase 2a; PR is a URL or owner/repo#12)
switchboard audit pr-watchers [--days N] [--out FILE] [--root DIR]  # hand-written PR polling loops in agent history
switchboard backlog add --repo A [--persona P] PROMPT | list | move ID POS | rm ID  # the spare-quota backlog (Phase 1)
switchboard cache-ttl [--root DIR] [--json]         # what a 1h prompt-cache TTL would save (Phase 1)
switchboard report TASK                             # what one task did, in 12 lines (Phase 1)
switchboard digest [--since T] [--until T] [--format text|md]  # what happened since a moment (Phase 1)
switchboard helpers [--task TASK]                   # helper agents and their requests (Phase 2c)
switchboard improve bucket show|edit|sync | ingest SOURCE  # the learning loop's bucket list and pasted ideas (Phase 5a)
switchboard eval check|freeze|refreeze|harvest|accept|run|report|list|cite|outcomes|gate ...  # evals (Phase 3; `eval run` spends quota; 031 Task 12: `run --workflow b`, `gate`)
switchboard doctor --config DIR [--env-file FILE] [--daemon-user USER] [--python PATH] [--canary]
switchboard openapi [--out FILE]                   # the API schema for web-ui
switchboard doc-pages list [--task T | --jam J]    # 087: doc pages by doc, state and whether export takes each
switchboard doc-pages export PAGE_ID --out DIR     # 087: re-check a ready page and write it (and questions.md) to DIR
```

Every subcommand's `--config` defaults to `$SWITCHBOARD_CONFIG`, else `/etc/switchboard`
when that directory exists (otherwise it is required); printed `fix:` lines carry the
`--config` they were run with (on a server, run them as the daemon user with the full
path: deploy/README.md, step 5). The `account` commands exit 0 when fine, 1 when an account
needs a fix (or the login failed), 2 on a usage error (unknown alias, no terminal, nothing
to accept) or when the database cannot be opened; each command's `--help` lists its own.
`repo add` refuses a repo already registered under another alias. A missing default
`repos.yaml` is an empty repo list. `doctor --canary` is for laptop mode; in server mode
it prints a note and runs no canary. `account enable` never revives a login
that needs a fix (needs login, duplicate, changed login) and keeps a cooldown unless
`--clear-cooldown` (it warns: the limit hits again). `task add --mode deliver` is
refused (exit 2, nothing written): create deliveries from the dashboard or chat (no CLI
command in M4). `stack-review add` makes a draft only and never contacts GitHub (no `gh`,
no fetch: start it on the dashboard or in chat); a refusal exits 2 with `error:`/`fix:`
lines and writes nothing. `stack-review list` and `export` read the database only (the
export's freshness line says when GitHub was last checked); every line they print has
control and bidi characters removed. `repo add` needs `gh_config_dir`,
`repos_root` (and `worker_group` on a server); it prints the root `chattr +i` steps and,
with Codex accounts, a note that no Codex trust entry is needed (M4S).

`backup`, `workflow executor` (M5) and `grants` open Core or its copy, so each refuses with one
line and exit 2, writing nothing, unless run as the state dir's owner (a root-run open
of a WAL database would leave root-owned `-wal` and `-shm` files the daemon cannot
write); `backup` also refuses an `--out` an agent can read.

`task add` resolves the persona like the API (any case; an active persona wins over an
archived one of the same name) and refuses, creating nothing, a persona that does not fit
the mode, an unknown one, or a runtime with no configured account (`--mode review` picks
the Reviewer, a Codex persona, unless a review persona on a runtime with a configured
account exists). `repo setup` says "path does not exist" for a repo whose path is gone.
`codex-trust` prints a
`[projects."<repo>"] trust_level = "trusted"` block per repo on stdout and a note on
stderr: since M4S the blocks are not needed and change nothing, because every Codex
thread marks the checkout and the repository untrusted (kept for older setups).

M4S commands. `repo mcp-pin <alias>` (the daemon user, like `repo add`) reads the repo's
`.mcp.json` (`--runtime claude`) and `.codex/config.toml` (`--runtime codex`; default
both) at `refs/remotes/origin/<default branch>`, never a worktree, prints each server
with its command and hashes and asks before it writes the pins (`--yes` skips the
question); `--list` shows the live pins and `--unpin NAME` supersedes one (the row is
kept). It exits 0 done, 1 refused, declined or nothing to unpin, 2 unknown repo or
database; a repo with `allow_mcp: false` is refused with that fix. `repo trust-git-config
<alias>` (laptop only) shows what changed in the repo's `.git/config` against the copy
Switchboard recorded, notes M4's remote-config refusals that trusting does not lift, asks
(`--yes` skips the question after your own review) and records the new hash: 0 recorded
or nothing to do, 1 declined or refused (an include, `extensions.worktreeConfig`, a
symlink), 2 unknown repo or server mode. `egress render [--out DIR]` writes the hosts
files for `egress-setup` (`--out`, else `egress.staging_dir`, else
`/srv/switchboard/egress-staging`) and prints the root step; `egress status` says per
namespace whether a run would start in it now and its proxy socket's state (exit 1 when
any is not ready). On a laptop both print the best-effort note and exit 0. `egress proxy`
is the proxy itself, run by systemd as `sbproxy` (deploy/README.md, step 6d).

`doctor` runs on the host, as root, and checks worker isolation: the Telegram token is
present, the dashboard is built (`index.html` and `sw.js` in `dashboard_dir`, else FAIL
with the `pnpm install --frozen-lockfile && pnpm run build` fix), the sandbox is on with safe settings, no shell or interpreter is excluded from
the sandbox, `worker_cli --version` works as the daemon user, clone roots are not
group-writable and each repo's `.git/config` and `.git/hooks` are protected (immutable on
Linux), and the worker user cannot
read the database, list the state directory or connect to the API socket (or port). Each
probe runs first as root (the control) and then as the worker user; only an explicit
denial after a successful control passes. `--python` (default `/usr/bin/python3`) runs
those probes as root, so it must be a root-owned interpreter that nobody else can write.
Since M3b it also reports each repo's setup (`repo setup <alias>`: FAIL only when
`roles:` names a skill the repo lacks; a missing hook binary is a WARNING in a PASS), the
plugin directory (`plugin dir`: FAIL when missing, writable by group or others anywhere
inside, or holding an unusable plugin; `plugin dir readable by worker` on a server), and
`codex trust <repo>/<account>` for repos with `AGENTS.md` or `.codex/` (since M4S a PASS:
untrusted by design, no trust entry needed). `repo permissions` also FAILs a repo whose `.git/config`
enables `extensions.worktreeConfig`, has `include.path`/`includeIf` entries, or a
planted `.git/commondir`. Since M3c: `claude homes` (server: every Claude account dir is
directly under `/srv/switchboard/accounts`, owned by the worker user, 0700) and
`accounts dir`; with `gh_config_dir` set, `github auth`, `gh config dir`, `github env`
(FAIL when a GitHub token name is in doctor's own environment or the `--env-file`; it
does not read the systemd unit) and the worker probes `gh config isolation`; `repos
file` (only its owner can write it, and the owner is the daemon user or root); in laptop
mode `home read confinement`, `home
canary` (WARN "not run" unless `--canary`) and, with `--canary` on macOS, `claude
keychain`. Since M4: `git version` (FAIL below git 2.38 once a repo has a `validation:`
block), `delivery sandbox` (laptop: bubblewrap or `sandbox-exec` works; server: the
check-worker hop is set, both wrappers are root-owned and `sudo -l` lets the daemon run
`check-worker` as the worker user) and one `delivery <alias>` per repo (the GitHub slug
and its match with the origin, the review checklist on the default branch, (M4S) any
`network: true` command, the gh login; "manual tasks only" without `validation:`). Since M4L:
`linear` (one PASS "off" line without `linear_config_dir`, and nothing else), `linear
env` (FAIL when a `LINEAR_*` / `SWITCHBOARD_LINEAR_*` name is set), `linear key` (0600 in
a 0700 dir, daemon-owned; only the fingerprint is printed), `linear auth` (two read-only
queries: who the key is and the workspace), `linear mapping` (each `linear_team` is a
team with both state names, and the label exists) and, on a server, `linear config
isolation` / `sbcodex linear config isolation`. Since M4S (deploy/README.md, "Doctor
lines (M4S)"): on a server `egress namespaces`, `egress probe`, `egress backstop` and
`worker credentials`; on a laptop `egress` (always a WARN saying what is and is not
enforced), `git credential helper` and `git config guard`; in both modes `upload-capable
hosts`, `sandbox domains`, `validation network`, `codex account mcp` (with a Codex
account), `mcp pins`, `rule of two` and, per account with `model_key_env`,
`model key env <alias>` (WARN); the `sandbox` line says the sandbox is required in server
mode. A WARN line
is a PASS to read. It exits 1 if any line is `FAIL`.

## Security

Agents can run arbitrary code: an auto-allowed command that runs repo code (a test
runner) plus auto-allowed edits in the worktree allow it by design. On the host,
Switchboard contains that code: agents (and the orchestrator) run as a separate OS user
(`worker_user`, through the `worker_cli` sudo wrapper) inside the Claude Code bash
sandbox, the database is in a 0700 directory, and the API listens on a 0600 Unix socket.
`switchboard doctor` checks all of it; see [deploy/README.md](deploy/README.md), which
also records the accepted risk that a worker can rewrite refs in the repo's `.git`. On a
laptop without `worker_user`, agents run as you and can reach the local API; M3c's
home read confinement keeps Claude's sandboxed Bash out of your home's credential
locations, best effort (see [Accounts and repos](#accounts-and-repos-m3c)).

<!-- skip permissions -->
### Skip-permissions mode

Skip permissions is **on by default**, on a laptop and on a server. The
`skip_permissions` key in `switchboard.yaml` (default `true`) is inherited by every repo
unless its `repos.yaml` entry sets `skip_permissions: false` (or `true` while the global
is `false`). It starts **every Claude run** of the repo in permission mode
`bypassPermissions`, which is what `claude --dangerously-skip-permissions` sets: planner,
builder, fix, reviewer, stack reviewer, manual runs, helpers, Scout, Pair, composed
agents and eval instances. The global key also starts **the orchestrator's** sessions
that way. Codex is untouched (it keeps its yolo and full-access approval settings).

Under it **nothing is asked and Switchboard denies almost nothing**: edits and reads
outside the worktree, writes to `.git` and `.claude`, a `Skill` call while the worktree's skills changed, `dangerouslyDisableSandbox` and
excluded commands, the Pair guards, and the orchestrator's read confinement (it may Read
any file the daemon user can). Two things still reach you: `AskUserQuestion` (a
decision) and **connector writes** (each waits for your Allow; the orchestrator's write on
your own message runs and is logged with it, `operator_ask.acted`). Helpers, Scout, Pair
and composed agents still have no one to ask, so their `AskUserQuestion` stays denied. Publishing
and the gh rules stay too ([GitHub for agents](#github-for-agents)): `git push`, `gh pr
create|ready|merge` and gh token reads are still denied, and gh writes still pass the gh
guard; they come before skip-permissions.

What stays: each run's Bash sandbox (or none, under [full access](#full-access-mode)),
the egress allowlist, the closed tool list, strict MCP, no setting sources, the
credential scrub, `CLAUDE_CONFIG_DIR`, the worktree git pin, and every Core-side gate
(plan, agent/CI config, exfil scan, hooks, stall and cap questions); Core alone
publishes through its own token. Each Claude run records one
`run.runtime.skip_permissions` event when it starts; there is no per-call
`permission.auto_allowed` audit under it, so the transcript is the trail.

**The risk, plainly.** Any agent, a reviewer or a planner reading an untrusted issue or
PR included, can edit outside its worktree, rewrite `.git`, and run `git push` or `gh`
with whatever credentials it can reach. On a full-access laptop that is your SSH agent
and `gh` login, so a prompt injection has a direct path to publishing outside Core. The
orchestrator can read your credential files and quote them in chat. Pair's pre-push
secrets scan and push guard are skipped too (Pair runs cannot start in this build).
Connector writes and Core's gates are the walls left. Eval scores from runs under it
are not comparable with earlier ones. Doctor prints `WARN skip_permissions <alias>` per
repo and `WARN skip_permissions orchestrator`, and the Rule of Two names every unguarded
role ("not guarded (skip permissions)") without failing. Settings > Permission grants
lists each value and where it comes from.

Turn it off for a repo with `skip_permissions: false` in `repos.yaml`, or for every repo
and the orchestrator with `skip_permissions: false` in `switchboard.yaml`. The yolo,
full-access and grant rules below then apply exactly as written.
<!-- end skip permissions -->

<!-- fullaccess -->
### Full-access mode

Full access is **on by default on a macOS laptop**. The `full_access` key in `switchboard.yaml`
(unset: on on macOS, off on Linux, where an explicit `true` opts in and doctor WARNs) is inherited by every repo unless its `repos.yaml` entry sets
`full_access: false`. It applies only when `worker_user` is unset: a server ignores it
and keeps its worker users, sandbox and egress namespaces (doctor says
`full_access ignored (server mode)`).

A full-access repo's **build runs** (Deliver builder and fix steps, manual build tasks,
composed build agents) work like your own Claude in yolo mode:

- no Bash sandbox and no egress allowlist: any command, full network, and the web tools
  (`WebFetch`, `WebSearch`);
- your environment as it is: `HOME`, `PATH` tools, the default pnpm store, docker, your
  SSH agent and your `gh` login (with `gh_config_dir` set, `gh` is signed in as the
  daemon's login instead and your token names are blanked: see
  [GitHub for agents](#github-for-agents));
- nothing is asked: Bash, edits and reads anywhere, changed skills.

Codex build runs get the same: sandbox `dangerFullAccess`, approvals `never` and your
environment. Each such run records one `run.runtime.full_access` event when it starts,
and its build prompt tells the agent it has full access and that Core publishes.

**Validation** of a full-access repo runs the repo's real commands the same way: no
`sandbox-exec` or bubblewrap, your `HOME`, the network open, so `network: true` commands
are admitted and run (for example `pnpm install --frozen-lockfile`). Receipts say
`none (full access)`. **The `.git/config` gate only warns** on a full-access repo: a
change records `repo.git_config_warned` and sends you one notice per repo and file
("changed since trusted; ask the orchestrator to review and trust it"), and the work goes
on. A `.git/config` git itself cannot use (a symlink, a recorded file gone) still refuses.

**The risk, plainly.** A full-access agent runs as you, with your SSH agent, your `gh`
login, `~/.ssh`, your cloud credentials and docker. A prompt injection in an issue, a PR
or a repo file could copy them out, or push and open PRs outside Core. Only the prompt
and the independent review stand in the way. Doctor prints one `WARN full_access <alias>`
per repo, naming the risk and the off switch.

What stays: model keys are still blanked (but an account's own `model_key_env`), so a run
bills its account login; `CLAUDE_CONFIG_DIR` stays the run's account; Core's own secrets
stay out; the git config pin stays (hooks, fsmonitor and replace refs off, credential
helpers reset), but the repo-location variables (`GIT_DIR`, `GIT_COMMON_DIR`,
`GIT_WORK_TREE`) are not exported, so a command's own `git init` elsewhere (a test suite's)
never writes the shared `.git`, and the `.git/config` warning names a leaked pin
(`core.worktree`, `core.bare = true`) when it sees one; `AskUserQuestion` still reaches
you; connector writes still ask; with `skip_permissions: false`, a composed agent's
`git push` is still denied (031) and planners, reviewers, helpers, Scout and Pair runs
keep today's rules (under [skip-permissions mode](#skip-permissions-mode) nothing is
denied). Evals keep the sandbox. Turn it off for a repo with `full_access: false` in `repos.yaml`
(that repo is back to [yolo mode](#yolo-mode)), or for all with `full_access: false` in
`switchboard.yaml`. Settings > Permission grants lists each repo's value and where it
comes from.

**The orchestrator's chores.** On your own chat message, and logged with that message
(`operator_ask.acted`), the orchestrator does what it used to ask you to do:
`host_command` (one shell command as the daemon user, one at a time, its output fenced;
`git push` and `gh pr create|ready|merge` are refused), `trust_git_config` (shows the
change, then records it with the sha256 it showed), `restart_daemon` (now when idle, else
once idle; `cancel` drops it), `answer_question` for any waiting question with your
answer (plan approval stays yours), `push_branch` on a manual task's commits (031 Task
14: Deliver's stuck deliveries, and `amend_delivery`, are gone), and Read/Glob/Grep on the config, the worktrees and the logs. `integrations_status` and
`github_prs` are read-only and run in any wake. When Linear is off in Switchboard it reads
issues with its claude.ai Linear connector instead.
<!-- end fullaccess -->

### GitHub for agents
<!-- agents gh -->
On a **full-access repo** (laptop only), every agent run but a Pair run gets `gh`, signed
in with the daemon's own login (`gh_config_dir`, the one `switchboard github login`
set up), so agents read GitHub themselves instead of asking you to paste it:

| Level | Who | What |
|---|---|---|
| `read` | Planner, Reviewer, Stack Reviewer, helpers, composed read, review and research agents, Scout | `gh pr view/diff/checks/list`, `gh issue view/list`, `gh run view/list` (`--log`, `--log-failed`), `gh repo view`, `gh auth status`, `gh api` GETs under `repos/<registered repo>/…`, and `gh api graphql` queries, for every repo in `repos.yaml` with `github` set |
| `act` (adds to `read`) | Builder runs (build, fix, correction, fix-up deliveries), never a helper | On the task's **own PR** only, always naming its repo (`gh pr comment 7 -R octo/app --body ...`; a bare number or branch is refused, since gh would pick the repo from the shell's folder): `gh pr comment`, `gh pr edit` (title, body, labels), replies to its review comments, a PR conversation comment, resolving or unresolving its review threads (GraphQL), and `gh run rerun` of its CI. Core confirms with the daemon's login that a thread or a workflow run belongs to that PR before the command runs |
| never | every non-Pair run, with gh or not | `git push` in any form, `gh pr create\|ready\|merge`, merge and ref writes through `gh api`, any other gh write, and reading the login (`gh auth token`, `gh auth status -t`, the gh dir, `hosts.yml`) |

**Core publishes.** A denied push or PR command is told so ("Core publishes: it pushes
this task's branch and opens or merges its PR…"); Core's own push and PR stay as they
were. Each allowed or denied write is recorded (`run.runtime.gh_write`, `agent.gh_write`),
each run's access too (`run.runtime.gh_access`), and every runtime event's text is
redacted before it is stored. Prompts say "read it yourself" with the same answer the
run's spec has, and a builder's names its PR (or says it has none yet).

Codex runs get the login through the thread's shell policy. Their gh commands need
network, so they escalate; a whole-line gh read (optionally piped into `jq`, `head`,
`tail` or `grep`) is approved unasked, anything else holding gh is declined. A
full-access Codex builder would need a PreToolUse hook (it has no approvals): until that
hook is proven on the pinned codex-cli (live check L-GH-5), it gets no gh and its token
names are blanked; doctor says so.

Doctor's `agents gh` line names the login agents use and the full-access repos, WARNs
when `gh_config_dir` is unset, gh is not signed in or no repo is full access, and lists
the accepted risk: **agents' sandboxes can read the daemon's gh login file** (an
injected shell could read the token and call the API outside the guard). The guard, the
blanked token names and the redaction keep the token out of transcripts and logs.
Follow-up 036 (a per-task GitHub App token) removes the risk: `core/agent_gh.py`'s
`GhCredential` is the seam it swaps, with no runtime change.
<!-- end agents gh -->

<!-- 041 -->
### Auto-approve plans

`auto_approve_plan` (off by default) in `switchboard.yaml` is inherited by every repo
unless its `repos.yaml` entry sets it. <!-- 031 Task 14 -->On, a composed task's plan
is approved as soon as the orchestrator records it: no question, no Telegram message,
`plan_approved_by: auto_approve_plan`, a `compose.plan_auto_approved` event, one line in
the task's notebook and one Unread item. Publishing still checks the approved plan's
blob, and the secrets scan and the CI question still hold (Deliver's plan gate, which
this setting approved before, is gone). You still merge every PR; the secret scan, no
force-push and nothing pushed to the default branch all stay. `change_config` flags it
SENSITIVE and doctor WARNs `auto_approve_plan <alias>` per repo. With
`linear.require_own_label: false`, an issue someone else labelled is admitted
`core`-started: it gets no wake, so nothing is planned or built until you act on it.
<!-- end 031 Task 14 -->
<!-- end 041 -->

<!-- direct mode -->
### Direct mode (no plan when you point at the work)

Send the orchestrator a GitHub PR or issue link, or say "look at this", "just fix", "no
plan" or "go", and it skips the plan: `open_task` with `plan: skip` (on the PR's branch
for a PR link) or `waive_plan {task}` for an existing task. Only your own message can
waive a plan; Core records `plan_approved_by: operator_message` and a
`compose.plan_waived` event with your message id, and refuses `skip` from any other wake
(agents, task events, Linear, GitHub issue intake, the PR watcher). The orchestrator then
reads the PR (description, diff, review comments, CI, linked issue), notes what done
means, spawns build agents and a reviewer, and pushes to the existing PR's branch. The
secrets scan, no force-push, no main or default branch and the CI-config question all
still hold.
<!-- PR form -->
**From the New task form.** In the Deliver mode, **Existing PR** takes a PR of the repo (`#12`, `alias#12`, `owner/repo#12` or its link; a PR link in the title or text fills it until you edit it). The task opens on that PR's branch with the plan waived, as direct mode does: the audit event is `compose.plan_waived` with `via: dashboard`. Its goal tells the orchestrator to read the PR first (description, diff, review comments, checks, any plan in it) and then do the first thing it needs: fix the review comments, fix the failing checks, build the plan's next steps, or finish with nothing to do. It pushes to the PR's branch and never opens another PR. Clear the field to plan a new task that only mentions the PR. A closed PR, another repo's PR, or a branch an open task already uses is refused before anything is written. No intake source (Linear, a GitHub issue, Improve) can waive this way.
<!-- end PR form -->
<!-- end direct mode -->

### My PRs

<!-- 090 -->**My PRs.** The My PRs tab under Runs lists your open PRs in the configured repo, grouped by bucket: changes requested, review needed, and the rest. Each card shows the PR's kind, review state, CI and base. Reads come from a snapshot refreshed every 5 minutes, so the page never waits on `gh`.

- **Run** (on Changes requested). It opens a composed task on the PR through the New task form's PR path, with the plan waived. Once the agent has pushed and the task is finished, Core re-requests review from the reviewers (people, not bots or Apps) who requested changes. A daemon job does this every 5 minutes, whether or not anyone has the page open, so a Run that ends overnight is settled without a visit. If the agent finishes without pushing, nothing is requested. If the agent was stopped (cancelled, or stopped at its cap), nothing is requested and the card says "Agent stopped; review not re-requested". If the re-request fails, the card shows the error. In both cases the card offers **Re-request review**. After a re-request, Run stays hidden until a reviewer asks for changes again, because GitHub keeps the PR in Changes requested until then.
- **Ping** (on Review needed). It sends a Slack DM to the people you pick, as you, with the PR link and an optional note. Reviewers are preselected from a saved GitHub-to-Slack pick or an email match; you can add anyone else. A repeat to the same person within 4 h asks you to confirm first.

Config, in `switchboard.yaml`:

```yaml
my_prs:
  repo: <alias>   # a repo alias from repos.yaml; unset means My PRs is off
```

Ping needs `SLACK_USER_TOKEN`. It is resolved like the crew desk's: the daemon env first, then `crew_platform.env_file`. The token needs the user scopes `im:write`, `users:read` and `users:read.email`. Without them Ping is disabled and the page says which scope is missing.<!-- end 090 -->

### Yolo mode

Yolo is **on by default** (Pair Task 20). The `yolo` key in `switchboard.yaml`
(default `true`) is the global default; every repo in `repos.yaml` inherits it unless
its entry sets `yolo: false` (or `yolo: true` while the global default is `false`).
A yolo repo's Claude runs (builder, planner, reviewer, stack reviewer and manual runs)
are never asked anything. It works like `claude --dangerously-skip-permissions`, but
only inside the sandbox. Every Bash command runs without asking, chained ones
included, and so do edits inside the worktree.

With `skip_permissions: false` (see [skip-permissions mode](#skip-permissions-mode),
under which none of this is denied), what used to ask is now **denied with a reason to
the agent**, never asked of you:
edits or reads outside the worktree, writes to `.git`/`.claude`, a `Skill` call while
the worktree's skills changed, a command in `sandbox.excluded_commands` or with
`dangerouslyDisableSandbox`, and any command while the sandbox is off. The agent reads
the reason ("denied (yolo: nobody is asked); ...") and works around it or reports the
blocker in its result.

Codex build runs of a yolo repo run with approvals off (`approvalPolicy: "never"`)
inside their sandbox (`workspaceWrite`, no network): nothing is asked and no command
leaves the sandbox. A read-only Codex role keeps on-request approvals, because its
`.switchboard/` artifacts arrive only as file-change approvals (decided by Switchboard,
never asked); its requests to run a command outside the sandbox are declined, never
asked.

These still hold:
- the Claude Bash sandbox, the egress allowlist, the credential scrub and read
  confinement;
- web tools stay denied;
- `AskUserQuestion` still reaches you (a decision, not a permission ask);
- Pair is retired (031 Task 14), and its push and gh guard (`runtimes/pair_guard.py`)
  now checks a composed build agent's commands: its pushes and
  `gh pr create|ready|merge` are denied ("agents never publish"). Core does every push
  itself; what keeps any other yolo run's own commands from reaching GitHub is the
  sandbox's network allowlist (`sandbox.network_allowed_domains`, empty by default).
  Adding `github.com` to that list removes that wall, though a worker still
  gets no GitHub token and no SSH agent to push with;
- every operator gate (plan, agent/CI config, exfil scan, hooks, stall and cap
  questions) is unchanged, and Core alone publishes.

Yolo never covers the orchestrator (its tool list is closed), but
[skip-permissions mode](#skip-permissions-mode) does, by default. To be asked again, set
`skip_permissions: false` and `yolo: false` on the repo in `repos.yaml`, or both in
`switchboard.yaml`.

**Permission grants** are the narrower form. A yolo repo has the config-level grant
`yolo:<alias>` (repo, all roles, all requests); its reason says whether it was set in
`repos.yaml` or inherited from `switchboard.yaml`. A grant has:
- a repo alias or `*`;
- roles, or `*`: `planner`, `builder`, `reviewer`, `stack_reviewer`, `manual`;
- request kinds, or `*`: `bash`, `edit_in_worktree`, `read` (inside the worktree),
  `other_tool` (MCP tools), `bash_read` (Bash commands Core classifies as read-only
  inside the worktree, a narrower part of `bash`);
- an optional expiry.

Core decides inside the policy check, before a question is raised. No model is
involved, and the decision is deterministic and instant. A grant never covers the
list above that a yolo run is denied (outside a yolo repo, those still ask), Codex approvals, or the orchestrator's own session. Grants are
made or revoked in four places:
- the dashboard's Settings > **Permission grants** card (active grants with Revoke,
  and a "+ Grant" form);
- `/grants` in Telegram (Revoke buttons);
- `GET`/`POST`/`DELETE /api/grants`;
- `switchboard grants list|add|revoke`.

The orchestrator never decides a request. When you ask it to stop bothering you, it
calls `propose_grant`. You then get the proposal in plain words ("Allow Bash for
Planner runs on app without asking?") with **Grant**, **Grant for 1 hour** and **No**.
Only your tap creates the grant. A new grant also answers the permission questions it
covers that are already waiting.

**Settings are different: they change when you ask.** Ask the orchestrator to change a
setting ("add Linear and Notion to your connectors") and it calls `change_config`; Core
validates and writes it at once and posts a quiet notice with the diff. Some keys are
never changed this way; see "Changing settings from chat" under Configuration.

Each call a grant answers is a `permission.auto_allowed` event on the run's timeline,
with the grant id, the tool and a short summary. `switchboard doctor` prints a
`WARN yolo <alias>` line per yolo repo (naming its source: "from switchboard.yaml" or
"set in repos.yaml") and a `WARN grant <id>` line per stored grant
(and, separately, an `orchestrator account` line naming the account the orchestrator uses,
a WARN while it has fallen back to another one).
Its `rule of two` line names them too: the evaluator counts the lost "operator answers
asked calls" gate and a read-only role's Bash writes. Still, no role holds all three
legs, because the sandbox's egress stays the operator's list. On a laptop without
`worker_user` the commands run as you.

### Approval cards (chat and Telegram)

Permission questions appear in the orchestrator chat, live and in time order, as cards.
Telegram shows the same words and buttons. A card shows:
- **who and for what**: the role and the task's title;
- **what it needs**: Core's kind label ("reads code", "edits files in its workspace",
  "runs code (tests, builds)", "network", "outside its workspace", or "runs a command"
  when Core cannot be sure). Core's classifier
  (`runtimes/approval_kind.py`) works it out from the tool and the command. A chained
  command counts as its most dangerous part. The agent's own description sits beside
  it, marked "Agent's note (its own words)", and never replaces it;
- **the exact command or path**, always visible.

Its buttons always act on Core's question id:
- **Allow** / **Deny**;
- **Always allow `<kind>` for `<role>` on `<repo>`**. This makes a permission grant
  through the operator's path: reads become `read` + `bash_read` (read-only commands
  inside the worktree, the narrow kind), edits become `edit_in_worktree`, and any other
  command becomes `bash`. It then answers every waiting question the grant covers and
  posts a confirmation line. It is never offered for the network, for anything outside
  the workspace, for a Codex run, or for anything on the "still ask" list above.

Waiting cards that share a kind, a role and a repo become one card, for example "2
Planner requests to read code" with **Allow all 2** and **Review each**. On Telegram,
a batch's members are fixed when it is posted, so "Allow all" never answers a later
question. An answered card collapses to one line on both surfaces: "Allowed by you ·
14:02", "Auto-allowed by grant: …" or "Denied by you · 14:03".

In the chat, `a` / `d` answer the newest waiting card while the message box is empty
and not focused. The orchestrator may add one line above a card. That line is its reply
during the wake about that one question. It only adds words and never answers anything.
No model is called per card. `GET /api/approvals`, `POST /api/approvals/answer` and
`POST /api/approvals/{id}/always` serve the dashboard.

### The Rule of Two (M4S)

No role may hold all three of these at once without a human in the loop: **untrusted
input** (text someone else wrote: a Linear issue, a PR, repo files, another agent's
output), **sensitive access** (writing the product, reading secrets or other tasks' data)
and **external communication or state change**. Since M4S every role lacks at least one
leg, enforced by the network or the runtime, never by a prompt:

| role | untrusted input | sensitive access | external, after M4S |
| --- | --- | --- | --- |
| Planner (read-only) | the brief (Linear text fenced), repo content | reads the checkout, writes `.switchboard/` only | none: no web tools, `sb-ro` reaches the model hosts only, MCP only when pinned |
| Builder (`build`) | brief, plan, review packets, repo content | writes the worktree and the repo's `.git` | only the hosts you listed: `sb-b-<alias>` reaches the model hosts plus the repo's `egress.hosts`, whatever command runs; CI config needs your Allow; validation is offline; Core alone pushes, after review, and you merge |
| Reviewer (Codex by default) | the builder's diff, packets | limited (Codex runs as its own user on a server) | none: web search disabled with a run-failing backstop, `sb-ro`, the account's own MCP servers off |
| Stack Reviewer | PR titles, bodies, commits and code from any GitHub author | limited, as the Planner | none: as the Planner; it posts nothing |
| orchestrator | worker messages, routine questions, run summaries | steers runs, reads the repos | gated: every tool that starts, queues, steers or closes work needs a wake caused by your user message |
| validation | runs builder-written code | a throwaway checkout, secrets masked | none: always offline, `network: true` refused |

`src/switchboard/security/rule_of_two.py` derives each role's legs from the options the
real runtimes build (tools, hooks, MCP servers, sandbox domains, network access, web
search, the egress plan) and from the orchestrator's tools probed in a non-user wake. The
per-role tests and the `m4s_rule_of_two` scenario apply one regression per leg (WebFetch
in the build profile, no build hook, Codex web search on, `github.com` in `sb-ro`, an
ungated `send_to_run`, an unpinned MCP server) and require the evaluator to catch each.
`switchboard doctor`'s `rule of two` line runs the same evaluator over your configuration
with capturing fakes; no CLI starts.

### What M4S enforces

- **Egress: nothing is reachable by default.** On a **Server** every agent CLI runs in its
  role's network namespace, whose only interface is `lo`: `sb-ro` (planner, reviewers,
  stack reviewer, orchestrator, account probes and logins) or `sb-b-<alias>` (the
  builders of a delivery repo). Its only way out is the namespace's allowlisting proxy,
  which tunnels `CONNECT host:443` to exact hostnames: the model hosts
  (`egress.model_hosts`) everywhere, plus the repo's `egress.hosts` for builders. No
  wildcard, IP, other port or DNS, and no name that resolves to a private or tailnet
  address. Only root widens a list (`switchboard egress render`, then `sudo
  /usr/local/libexec/switchboard/egress-setup`), and a run refuses to start while its
  namespace or hosts are missing or stale. An nft rule drops anything a worker user sends
  from the host namespace, and Claude's Bash sandbox gets the same hosts as a second
  layer. An upload-capable host you list (`github.com`, `registry.npmjs.org`, …) works;
  doctor names it (`upload-capable hosts`). deploy/README.md, step 6d, has the setup.
- **Validation is offline** everywhere: a `network: true` command is refused at
  admission, by the validation step and by `check-worker`.
- **Changes to agent or CI configuration need your Allow.** Besides M4's set (`.claude/`,
  `CLAUDE.md`, `AGENTS.md`, `.mcp.json`, …), `.github/`, `.gitlab-ci.yml` and the other CI
  systems' files, `.pre-commit-config.yaml`, `.husky/`, `.devcontainer/`, `.vscode/` and
  `.envrc` (any depth, symlinks into them included) stop a delivery before review; the
  question says what follows for each kind (agents follow instructions after merge, CI
  runs its files). M4's agent set alone stops a stack review before any run: a stack
  review never runs CI.
- **Tools per role.** Fixed profiles in code, recorded in each run's persona snapshot
  and passed as `tools=`: WebFetch, WebSearch and the Task tool are in none, and the
  policy denies the web tools as a backstop. Codex web search is disabled on every
  thread; a configuration that turns it on refuses the run, and a `webSearch` item fails
  it. Build runs get the `PreToolUse` policy hook, so a repo's allow rules cannot
  pre-approve a call.
- **MCP servers load only when pinned.** Claude runs are always strict and a Codex
  account's own servers are always off. With `allow_mcp: true`, `switchboard repo mcp-pin
  <alias>` pins each server's definition and the sha256 of its command and file
  arguments, read at the default branch; every start re-checks them, and a launcher that
  downloads code cannot be pinned.
- **Repo context is data.** Claude sessions pass `setting_sources=[]` and turn
  auto-memory off; Codex threads mark the repo untrusted. The repo's `CLAUDE.md`,
  `AGENTS.md`, rules and mapped skill reach agents fenced as
  `repo_instructions_untrusted`, read at a trusted commit, never from the checkout a
  builder or a PR author wrote.
- **Credentials.** Workers hold no git or SSH credential: `SSH_AUTH_SOCK`,
  `SSH_AGENT_PID`, `SSH_ASKPASS`, `GIT_ASKPASS` and `GPG_AGENT_INFO` are scrubbed, build
  runs reset every git credential helper (`credential.helper=`), and doctor's `worker
  credentials` FAILs on a key, a credential file or a helper in a worker's home. Model
  API keys are scrubbed too: a worker logs in from its account dir, unless the account
  names its own provider's key in `model_key_env` (doctor WARNs `model key env <alias>`).
  Tracker tokens (gh, Linear, Telegram) never reach a worker: every intake source
  declares its secrets, and an E2E runs every source with planted canaries.
- **Pre-PR exfiltration scan.** Before the first push of a delivery, Core scans
  everything the push would upload that GitHub does not hold (each new commit's added
  lines, messages and paths) for secrets, encoded secrets, high-entropy blobs, new URL
  hosts and env or `ps` dumps. A finding (shown without the matched text) stops
  publication with a question: **Allow publish**, **Back to the builder** or cancel.
  `exfil_scan.ignore_paths` in `repos.yaml` skips fixture paths.
- **No nested repositories.** Daemon git never enters a nested repository a worker adds to
  the index (`--ignore-submodules=all` on every work-tree compare), runs no merge driver
  and re-hashes every object it verifies; an agent start is refused while the worktree
  holds a nested repository, because the CLI's own `git status` would enter it.
- **The orchestrator** steers runs, queues tasks and closes a task with a run or a
  worktree only while handling your user message; worker text in any other wake cannot.
- **Laptop `.git/config` guard.** A changed `.git/config` refuses worktrees and agent
  starts until you review it and run `switchboard repo trust-git-config <alias>`.

### Server and laptop

| guarantee | Server | Laptop |
| --- | --- | --- |
| a builder reaches the model hosts and its repo's `egress.hosts` only | enforced (namespace and proxy, every process of the run) | Claude Bash only; the CLIs' own connections and approved escapes are not confined |
| read-only roles and the orchestrator reach the model hosts only | enforced (`sb-ro`) | Claude Bash: no host; Codex's sandbox is offline; the CLIs are not confined |
| DNS cannot go around the proxy | enforced (only `lo`) | no proxy |
| validation offline | enforced | enforced (bubblewrap, `sandbox-exec`) |
| no web tools, Codex web search off | enforced | enforced |
| repo allow rules cannot pre-approve | enforced | enforced |
| MCP: pinned servers only | enforced | enforced |
| CI config needs your Allow | enforced | enforced |
| orchestrator steering needs your message | enforced | enforced |
| workers hold no git or SSH credential | checked by doctor, plus scrub and helper reset | scrub and helper reset; the Keychain stays reachable to a determined command (doctor WARNs when a git host is allowed) |
| workers cannot read Core's secrets | enforced (0700 dirs, `denyRead`, masks) | Claude Bash `denyRead` and home confinement; Codex reads everything (accepted) |
| `.git/config` cannot change between runs | `chattr +i` (doctor) | the hash guard (`trust-git-config`) |

**Laptop mode is best effort**: doctor's `egress` line says exactly what holds, and
server mode is the one to use for unattended work such as Linear intake.
`switchboard doctor` reports every line above. The accepted risks (the model endpoints,
upload-capable hosts, a macOS process reading another's launch environment, Codex on a
laptop) and what remains open are in deploy/README.md, "Accepted risks (M4S)".

## Tests

<!-- CI touched tier -->
While developing, run the touched tier from `switchboard/`; the full suite is the gate:

```bash
uv run sb-test touched            # touched tests, ruff, web checks
uv run sb-test touched --dry-run  # what it would run, and why
uv run sb-test full               # the whole pytest suite in parallel, then ruff (035)
uv run sb-test full --record-durations  # the same, and refresh tests/durations.json
uv run sb-test full --rerun       # run even when this clean tree passed before (016 salvage)
```

`sb-test` is `python -m switchboard.devtools.testsel`. Both tiers run pytest under
pytest-xdist (`-n auto --dist load --maxschedchunk 2`; `--workers N` overrides, `0` is
one process; the touched tier from 8 files). Every worker, and a serial run, gets its
own world (`tests/conftest.py`): `HOME`, `TMPDIR` and the XDG dirs under
`/tmp/sbt-<worker>-*`, removed at the end, with CI's git identity as the global
config and the real uv cache. The longest files start first
(`switchboard.devtools.testorder`, from `tests/durations.json`), and `pytest-timeout`
(900 s per test) is a hang net, not a budget. `full` writes its junit report to
`.sb-test/` (git-ignored). Nothing is retried: a flake is fixed at its cause.

<!-- 016 salvage -->
`full` holds the repository's full-suite permit (an OS file lock in the git common dir,
`sb-test/full.lock`, shared by every worktree), so two full suites never run at once on
one checkout's repository: a second one prints `full: waiting for the full-suite permit
(held by pid N in PATH since T)` and starts when the first ends. A pass on a clean tree
(nothing uncommitted, no pytest arguments, no `PYTEST_ADDOPTS`, the same tree when the
run ends as when it started) is recorded by tree SHA in
`sb-test/full-evidence.json`; a later `full` on the same tree, from any worktree,
prints `full: already passed at COMMIT` and runs nothing (`--rerun` runs it anyway,
and `--record-durations` or a set `PYTEST_ADDOPTS` always runs). A failure, a dirty
tree, a tree that changed during the run or a narrowed run records nothing.
<!-- end 016 salvage -->
<!-- 016s-a -->
With `SB_TEST_TYPECHECK_PERMIT=1`, the web plan's `tsc --noEmit` also takes a per-repository
`typecheck` permit (`sb-test/typecheck.lock`, same mechanism), so only one typecheck runs
per repository at a time; a second prints `typecheck: waiting for the typecheck permit`.
Off by default.
<!-- end 016s-a -->

It compares the branch with `main` (else `origin/main`; `--base REF` picks another) and
adds the staged, unstaged and untracked files; `--changed F...` names the files instead
(paths from the git root, else from the current directory). It runs pytest on the selected files, then `ruff check .`, then
the web plan (`--no-web` skips it), and prints one summary line with the wall time. Exit
codes: 0 passed; otherwise the first failing step's code; 2 for a usage error, a missing
base, or a `web-ui/` change without `web-ui/node_modules`; 3 escalated (nothing ran: run
`uv run sb-test full`).

What a changed file selects:
- a test file: itself, and the tests that import it;
- a `tests/` helper: every test that imports it, also through other helpers, and the
  tests (or the users of a helper) naming its file, such as a fake started by path;
- a `src/switchboard/` module: its importers (for a package `__init__`, the importers of
  anything under it), the importers of the modules that load it with `importlib`
  (`DYNAMIC_EDGES`), and the world smoke tests. The fan-out cap: a module named in
  `KEY_SUITES` (`core/runs.py`, `core/service.py`, `core/store.py`, `config.py`, the
  persona seed) selects its key suites and the smoke set instead, and any other module
  with more than `FANOUT_CAP` (60) importing tests selects only its direct importers and
  the smoke set; both print `capped:`, and `sb-test full` covers the rest;
- package data (prompts, templates, JSON): the tests naming the file, the importers of
  the modules naming it, else the importers of its package;
- anything else (docs, workflows, golden files): the tests naming the file;
- `web-ui/`: tsc and vitest for app files; one build and the matching Playwright config
  for a spec, a Playwright config, or a `tests/e2e/*_server.py` world (or a helper it
  imports);
- escalation (exit 3): `pyproject.toml`, `uv.lock`, any `tests/**/conftest.py`,
  `tests/__init__.py`, `tests/e2e/__init__.py`, `tests/e2e/m4_harness.py`,
  `web-ui/package.json`, `web-ui/pnpm-lock.yaml`.

E2E artifacts are still committed: regenerate the ones your change touches with
`SWITCHBOARD_UPDATE_ARTIFACTS=1`.

### CI

`.github/workflows/ci.yml` is the full gate. It runs only when started by hand
(`workflow_dispatch`: `gh workflow run ci --ref <branch>` or the Actions tab); pull
requests and pushes to `main` do not trigger it. It runs on Linux only (`ubuntu-latest`;
macOS-only tests skip themselves), and a new run on the same ref cancels the stale one.
Jobs:
- `ruff`: `uv run ruff check .`;
- `pytest`: 8 shards, each running the files from
  `python -m switchboard.devtools.testsel shard --index I --total 8` (every collectable
  test file once, split by size, `tests/e2e/` weighted 3x), without
  `tests/test_mockup_render_chrome.py::test_a_real_browser` (it needs a real Chrome);
- `web`: `pnpm install --frozen-lockfile`, `tsc --noEmit`, `vitest run`, `pnpm run build`;
- `playwright`: every `web-ui/playwright*.config.ts`, in four groups, on that build.

The pytest and Playwright jobs fail when a test leaves the checkout changed (`git status
--porcelain`; the screenshots in `web-ui/e2e/screens/` are exempt: committed, never
compared). Nothing is retried. To change the shard count, edit the `shard` matrix and
`--total` together; `tests/test_ci_workflow.py` checks that they agree and that every
Playwright config is in a group.

### Validation command

For the operator's `validators/harness-app.sh` (the sandbox has no network):

```bash
cd "$WORKTREE/switchboard"
UV_OFFLINE=1 uv run --locked python -m switchboard.devtools.testsel touched --base main --no-web
```

`--no-web` is needed unless the validator provides `web-ui/node_modules`. Exit 3 fails
validation by design: the operator starts CI by hand (`gh workflow run ci --ref
<branch>`) and retries after it passes. In `repos.yaml`, the
`validation.commands` entry keeps `cwd: switchboard`, and `timeout_seconds` drops to 600.

### Full suite and live tests

```bash
uv run sb-test full       # full suite, parallel (the gate); `uv run pytest -q` is the serial control
uv run ruff check .
SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR=~/.claude uv run pytest -m live -v   # real Claude session, uses your subscription
SWITCHBOARD_LIVE_CODEX_HOME=<throwaway copy of a logged-in CODEX_HOME> \
  uv run pytest tests/live/test_codex_live.py tests/live/test_persona_setup_live.py \
  -m live -q -s   # real Codex (Claude too with SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR); per CLI upgrade
SWITCHBOARD_LIVE_CONFIG=<laptop config dir> uv run pytest -m live \
  tests/live/test_home_confinement_live.py   # real sandboxed `cat` of $HOME (one model turn)
```
<!-- end CI touched tier -->

`tests/fakes/` holds the scripted fake Codex app-server (a real subprocess speaking the
protocol) used by the Codex runtime tests and the M3a flow.

`tests/e2e/test_m1_flow.py`, `test_m2_flow.py`, `test_m3a_flow.py` (Codex runtime,
competing starts, restart recovery) and `test_m3b_flow.py` (personas, modes, read-only
roles, repo setup) drive the whole app and compare against
`tests/e2e/artifacts/m1_flow.e2e.json`, `m2_flow.e2e.json`, `m3a_flow.e2e.json` and
`m3b_flow.e2e.json`; set
`SWITCHBOARD_UPDATE_ARTIFACTS=1` to regenerate them after an intended change.

M4's fourteen delivery scenarios (`tests/e2e/test_m4_*.py`, one artifact each,
`tests/e2e/artifacts/m4_*.e2e.json`) run on `tests/e2e/m4_harness.py`: the real app
on a throwaway state dir, a bare git repo standing in for GitHub (reached only through
Switchboard's own `remote.gitconfig`), a fake `gh` on `PATH`, scripted agents and a
scripted orchestrator brain, an injected clock. They cover the plan gate, the happy
path, corrections, failed validation, stale verdicts, the cap, the agent-config gate,
exactly one PR, restarts mid-publication and mid-steps, routine questions, capacity
waits, admission and the M3 carry-overs. The M4 live checklist (deploy/README.md, step
11) has no automated live test yet.

M4L's five scenarios (`tests/e2e/test_m4l_*.py`: intake, brief, write-back, resilience,
auth and secrecy, plus a harness smoke; artifacts `tests/e2e/artifacts/m4l_*.e2e.json`,
where `m4l_linear_login` comes from `tests/test_linear_cli.py`) run on `tests/e2e/m4l_harness.py`, M4's harness
plus `tests/fakes/fake_linear.py`, an in-process Linear GraphQL server behind
`httpx.MockTransport` (strict about the queries it accepts, with fault injection). `pnpm
run e2e:m4l` runs the M4L browser flow (`tests/e2e/m4l_server.py`). Nothing has run
against real Linear yet: the M4L live checklist is in deploy/README.md (step 11).

M4b's six stack review scenarios (`tests/e2e/test_m4b_*.py`: stack review, cross-stack
findings, wrong order, stale head, rerun, recovery, plus a harness smoke; artifacts
`tests/e2e/artifacts/m4b_*.e2e.json`) run on `tests/e2e/m4b_harness.py`: M4's world
with a three-PR stack on the bare "GitHub" remote (`refs/pull/<n>/head` written by
`update-ref`), the fake gh in read-only mode (any mutating `gh` call is recorded as
forbidden, and every scenario asserts there was none and that the remote refs did not
change) and scripted stack reviewers. `pnpm run e2e:m4b` runs the M4b browser flow
(`tests/e2e/m4b_server.py`, artifact `m4b_browser.e2e.json`). Nothing has run against
real GitHub yet: the M4b live checklist is in deploy/README.md (step 11).

M4S's scenarios (`tests/e2e/test_m4s_*.py`, artifacts `tests/e2e/artifacts/m4s_*.e2e.json`)
run on `tests/e2e/m4s_harness.py`: the CI config gate, the orchestrator's wake rules,
tools and hooks per role, the laptop `.git/config` guard, egress (the real proxy on a
loopback port with a fake resolver and a recording upstream, the root scripts with stub
`ip`, `setpriv`, `systemctl` and `nft`), MCP pins, tracker secrets per intake source, the
Rule of Two per role with one regression per leg, repo instructions as data, a credential
canary that runs the real Claude CLI against a fake model API, and the pre-PR
exfiltration scan. Nothing has run on a real server yet: the M4S live checklist (L1-L28)
is in deploy/README.md (step 11).

M4R's scenarios (`tests/e2e/test_m4r_*.py`; artifacts
`tests/e2e/artifacts/m4r_*.e2e.json`; 031 Task 14 deleted the eight that drove a
delivery's steps, so the manual run and the harness smoke remain, and limits, crashes
and stalls are `tests/e2e/test_run_recovery.py`'s) run on `tests/e2e/m4r_harness.py`: M4's
world with a scripted clock that a test advances (the tick is called by the test, never
by wall time), a fake process probe with scripted CPU per pid, scripted agents, and hook
commands through `DirectCheckRunner`; the usage and caps scenario runs the real Claude
runtime against a scripted SDK client and the real Codex app-server path. `pnpm run
e2e:m4r` runs the M4R browser flow (`tests/e2e/m4r_server.py`, artifact
`m4r_browser.e2e.json`): a manual run's second-stall card, Continue, the Health card, the
cap card and Extend, on a phone-sized screen, and a cap card with long paths that must fit
it (031 Task 14: the flow drove a delivery's build before; the scenarios run on manual
runs). `tests/test_docs_m4r.py` checks these docs and the
config examples. The M4R live checklist (deploy/README.md, item 20) has an opt-in
`tests/live/test_m4r_live.py` for the items a test can drive (`-m live`, spends no quota
unless run); nothing has run against real accounts or the server yet.

M5's scenarios (`tests/e2e/test_m5_*.py`; artifacts
`tests/e2e/artifacts/m5_*.e2e.json`; 031 Task 14 deleted those that drove a delivery's
graph, so the stack-review graph, the parity smoke and the harness smoke remain) run on `tests/e2e/m5_harness.py`: M4's
world with `World(executor="langgraph")`, the real graph saves file, in-process crash
arms and a guard that fails any non-loopback socket. Each LangGraph run also writes a
graph companion, `tests/e2e/artifacts/m5_graph/<name>.graph.e2e.json`. **Parity:**
`SWITCHBOARD_E2E_EXECUTOR=langgraph uv run pytest -q tests/e2e` runs every M4 to M4R
scenario under LangGraph, and each must reproduce its committed Core artifact byte for
byte. (031 Task 14: the M5 browser flow, a delivery on LangGraph, went with Deliver.)
`tests/test_docs_m5.py` checks these docs and the config example.
The M5 live checklist (deploy/README.md, step 11) has an opt-in
`tests/live/test_m5_live.py` for the items a test can drive (`-m live`); nothing has run
on a real host yet.

Dashboard tests (from `web-ui/`):

```bash
pnpm exec vitest run                     # components, live events, generated types
pnpm exec tsc --noEmit                   # or both at once: pnpm run check
pnpm exec playwright install chromium    # once
pnpm run e2e                        # build, then the browser flow against the real daemon
```

`pnpm run e2e` starts `tests/e2e/m2b_server.py` (the real app; fakes only for the agent
runtime and the orchestrator's model) and drives the dashboard in Chromium: Home,
a new task, the agent's live activity, a question answered from the keyboard, the idle
run under Ready to review, the chat, and queue reordering on a phone-sized screen. It
compares the transcript with `tests/e2e/artifacts/m2b_flow.e2e.json`
(`SWITCHBOARD_UPDATE_ARTIFACTS=1` rewrites it); screenshots land in
`web-ui/test-results/` and are not compared. Without Chromium the flow is skipped with
a message; with `CI` set, a missing Chromium fails the run instead.
`tests/test_deploy.py` checks the files in `deploy/` (and runs `shellcheck` on the
wrappers when it is installed).

<!-- 016s-a -->
## Host pressure: disk, load and checkpoints (016s-a)

On top of the memory floor (`settings.host_pressure`), two more signals can hold new
workers; all are off until set. `yellow_free_disk_gib` / `red_free_disk_gib` watch free
disk (the lower of the state dir and the worktrees root); `yellow_load_ratio` /
`red_load_ratio` watch the one-minute load per core. The worst level across memory, disk
and load wins, with the same hysteresis (`calm_samples`), and the hold message names the
cause (`host is under pressure (red: disk: 3.0 GiB free, host_pressure)`).

`checkpoint_on_red: true` sends every running builder one message on each entry into red:
"The host is under pressure (CAUSE). Commit your work now and stop at a clean point; you'll
be resumed." Nothing is killed or interrupted. Spec:
`docs/superpowers/specs/2026-11-11-016s-a-host-pressure-rest-design.md`.
<!-- end 016s-a -->
