# Changelog

All notable changes to Switchboard are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Repolish (PR #49): a phone-first, chat-first dashboard.** Design, plans and execution records:
  [spec](docs/superpowers/specs/2026-10-08-switchboard-repolish-design.md),
  [Phases 0-1](docs/superpowers/plans/2026-10-08-switchboard-repolish-p01-execution.md),
  [Phases 2-5](docs/superpowers/plans/2026-10-08-switchboard-repolish-p25-execution.md).
  - Four tabs (Chat, Inbox, Agents, Settings): a tab bar on phones, a rail on a laptop. Old links
    redirect (`/chat`, `/questions`, `/personas`). Dark only; one status vocabulary; short task titles;
    plain-language copy with no raw ids in primary text.
  - The run page reads as a story: status sentence, plan (from the agent's own to-do list), a grouped
    plain-English timeline with a *Show raw log* switch, files changed by folder, and a composer
    (Send queues; *Send now* interrupts).
  - One Inbox for everything that waits on you, with snooze, clear and undo, by swipe and by keyboard;
    the tab badge counts *Needs you*.
  - A crew row (phones) and crew panel (laptop) in Chat; notices as pills; one action-card frame for
    questions, approvals, delivered PRs and task drafts; a working indicator; replies that open with a
    summary.
  - Agents shows *Up next* (reorder by handle or long-press) and *Done today*, and "Quiet for N min".
  - Settings in six pages, with plain-word connection, repository and account cards, usage meters, and
    permission **presets** (Ask me first, Edit freely, Edit and run, Custom) over grants.
  - New task opens as a sheet from the composer's **+**, with template chips; the orchestrator's task
    drafts appear as cards with Start, Edit and Later.
  - `Cmd-K` command palette and a `?` keyboard map from one hotkey registry.
- **API:** `EventOut.step`, `RunDetailOut.plan`, `TaskOut.short_title` and `origin`,
  `ActiveRunOut.short_title` and `minutes_since_output`, `DeliveredOut.short_title` and `task_status`,
  `OverviewOut.needs_you` (`pending_questions` stays for older clients), `MessageOut.kind`,
  `GET /api/inbox/items` and `POST /api/inbox/items/{key}/snooze|clear|restore`.
- **Schema:** migration 12 adds `messages.kind` (null means chat; `notice` for health and warning
  messages). Older rows read null.

### Changed

- The dashboard has no light theme any more.
- The New task page is a sheet over Chat; `/app/tasks/new` still works and opens it.
- Telegram question heads read the role and short title instead of the run id.
- "Edit freely" in the permission presets grants read and edit-in-worktree only; read-only commands
  still ask.

### Removed

- The old Inbox groups component and the Chat agents drawer.

## [1.0.0] - 2026-10-06

The first release. Switchboard is a phone-first orchestrator for Claude and Codex coding
agents: you hand it work from Telegram, the web dashboard or Linear, it plans the work,
waits for your approval, builds it in an isolated git worktree, validates it in a sandbox,
has a second agent review it and opens exactly one pull request. It was built as
milestones M1 to M5 (PRs #1 to #28, merged from 2026-10-01 to 2026-10-06). The platform is
explained in [HOW-IT-WORKS.md](HOW-IT-WORKS.md), and every milestone has a spec, a plan and
an execution record (see [docs/superpowers/plans/](docs/superpowers/plans/README.md)).

### M1 Core

- Core: a plain-Python state owner with no LLM. One SQLite file holds tasks, runs, durable
  questions and an append-only event log, and a single writer changes it. Answers are
  compare-and-set, so the first answer from any channel wins. ([#1](https://github.com/saksijas/harness-app/pull/1))
- Tasks run as Claude Agent SDK sessions, each in its own git worktree on branch
  `sb/<task>`. An agent's question or permission request blocks the run until that exact
  question is answered.
- Phone web pages to see what waits on you and to answer it.

### M2 Telegram and orchestrator

- A Telegram bot (long polling) that sends every question with buttons. ([#2](https://github.com/saksijas/harness-app/pull/2))
- One long-lived orchestrator agent with a closed tool list. It drafts tasks and answers
  routine questions, and it never edits code.
- Agents run as a separate OS user, with the systemd unit, sudoers file and wrappers that
  isolate them from the daemon.

### M2b Dashboard

- A React dashboard you can install on your phone (PWA), served only through
  `tailscale serve`. ([#3](https://github.com/saksijas/harness-app/pull/3), [#4](https://github.com/saksijas/harness-app/pull/4))
- An inbox (*Needs you*, *Ready to inspect*, *Failures*), live run activity, steering, chat
  and the queue.
- #4 carries the final-review fixes and the execution record.

### M3a Runtimes

- The Codex runtime (through its app-server protocol) next to Claude. ([#5](https://github.com/saksijas/harness-app/pull/5))
- Reservations: one writer per task workspace.
- Worker isolation for Codex (its own OS user) and versioned schema migrations.

### M3b Personas

- Editable worker profiles (Planner, Builder, Reviewer, Stack Reviewer) and task modes that
  pick which personas a task uses. ([#6](https://github.com/saksijas/harness-app/pull/6))
- Read-only roles for planning and review.
- Repo-native setup: each repo's own `CLAUDE.md`, `AGENTS.md` and skills reach the agents.

### M3c Accounts and repos

- Several Claude and Codex logins, each with a concurrency limit, a health check and
  cooldowns when it hits a usage limit. ([#7](https://github.com/saksijas/harness-app/pull/7))
- "Retry on another account", and a builder and reviewer that never share an account.
- GitHub login for the daemon, `repo add` from GitHub, and read confinement on a laptop.

### M4 Delivery

- Delivery from chat to a reviewed PR: plan, a plan gate you answer, build, sandboxed
  validation, an independent review (Codex by default) and up to 5 correction cycles.
  ([#8](https://github.com/saksijas/harness-app/pull/8) spec and plan, [#9](https://github.com/saksijas/harness-app/pull/9) build)
- Core measures the validation results itself, and a review verdict counts only if it
  names the exact commit, base and evidence it reviewed.
- Core alone pushes (never with force) and opens exactly one PR. It records each step in a
  journal first, so a crash or retry cannot open a second PR.
- Changes to agent configuration (`.claude/`, `AGENTS.md`, `.mcp.json`) wait for your
  allow, and so does the plan itself: nothing is built before you approve it.

### M4L Linear intake

- Linear issues labelled `switchboard` become deliveries, polled every 60 seconds. ([#12](https://github.com/saksijas/harness-app/pull/12))
- Issue text reaches agents only inside marked data fences, and Switchboard never follows a
  URL from it.
- Journaled write-back: a comment and a forward-only state change when the plan is
  approved, when the PR opens and when a delivery stops.

### M4b Stack review

- A read-only review of an existing stack of GitHub PRs, per PR (against the PR below it)
  and across the stack. ([#13](https://github.com/saksijas/harness-app/pull/13))
- A "stale" badge when a PR moves after the snapshot, and a Markdown export.
- It never pushes, comments, approves or merges. The same PR adds the root README.

### M4S Security hardening (the Rule of Two)

- No role holds untrusted input, sensitive access and a way out at once. On a server each
  role runs in its own network namespace whose only exit is an allowlisting proxy.
  ([#15](https://github.com/saksijas/harness-app/pull/15) plan, [#20](https://github.com/saksijas/harness-app/pull/20) build)
- Offline validation, fixed tool profiles with no web tools, MCP servers pinned by hash,
  CI configuration (`.github/`) behind your allow, and repo instructions read as data from
  a trusted commit.
- No credentials in worker environments, and a pre-PR exfiltration scan of commits and
  of the text that leaves the machine.
- A Rule-of-Two check per role in the tests and in `switchboard doctor`.

### M4R Stall recovery

- A Core-measured heartbeat that recognises six causes of a stall. ([#16](https://github.com/saksijas/harness-app/pull/16) plan, [#21](https://github.com/saksijas/harness-app/pull/21) build)
- One automatic restart from a checkpoint, then a question to you on the second stall.
- Caps on agent time, tokens and cost per task (defaults 180 minutes, 20M tokens, $60). A
  cap asks; nothing stops silently.
- Operator hooks (workspace and event hooks) and a hook guard, so agents cannot register
  hooks of their own.

### M5 LangGraph executor

- An opt-in LangGraph executor inside the daemon. Core still decides every step, and the
  graph's position lives in its own file (`graph-saves.sqlite`). The default stays the
  Python executor. ([#22](https://github.com/saksijas/harness-app/pull/22) plan, [#27](https://github.com/saksijas/harness-app/pull/27) build)
- A workflow keeps the executor it was admitted with. Crash recovery is tested at ten
  points, and all 117 M4-era scenarios give identical records under both executors.
- `switchboard backup` (online copy of Core and the graph saves), and a one-way repair that
  moves a stuck workflow back to Python.
- A dashboard executor chip and graph panel, and five new doctor lines. The database moves
  to schema 10.

### Fixes

- **Doctor's read-only database open never creates WAL side files.** On a stopped database
  it used to create root-owned `-wal` and `-shm` files that locked the daemon out. ([#23](https://github.com/saksijas/harness-app/pull/23))
- **The heartbeat's git probe goes through the `.git/config` guard** (security, see below).
  ([#24](https://github.com/saksijas/harness-app/pull/24))

### Docs and research

- [HOW-IT-WORKS.md](HOW-IT-WORKS.md), a detailed walk-through of the platform. ([#26](https://github.com/saksijas/harness-app/pull/26))
- The follow-ups backlog, the delivery ledger and its skill, follow-ups 003 to 011 and the
  build order. ([#10](https://github.com/saksijas/harness-app/pull/10), [#11](https://github.com/saksijas/harness-app/pull/11), [#14](https://github.com/saksijas/harness-app/pull/14))
- The M4S and M4R plans ([#15](https://github.com/saksijas/harness-app/pull/15), [#16](https://github.com/saksijas/harness-app/pull/16)) and the M5 plan ([#22](https://github.com/saksijas/harness-app/pull/22)).
- The parallel execution rule (`AGENTS.md`, the delivery-ledger skill and follow-up 013).
  ([#17](https://github.com/saksijas/harness-app/pull/17))
- The research radar: the prompt-injection and MCP security report, its digest and
  follow-up 014 ([#18](https://github.com/saksijas/harness-app/pull/18), [#19](https://github.com/saksijas/harness-app/pull/19)), and the Symphony and Uber MCP gateway
  comparison with M4R ([#25](https://github.com/saksijas/harness-app/pull/25)).

### Cleanup

- Removed the old Harness project (1,336 files), leaving a Switchboard-only repository. ([#28](https://github.com/saksijas/harness-app/pull/28))
- Kept what Switchboard can still use under `docs/superpowers/reference/harness/`, and
  recorded the plan for it: follow-up 015 (which prompts and agent roles to port) and
  follow-up 016 (45 docs restored, the rest mapped to git history).

### Security

Each milestone ended with a security review before it shipped. What they caught, all fixed
before release:

- **M4S:** a Codex token that could be published (a reviewer could read its account's
  `auth.json` and a diff could steer it into the verdict summary that Core posts), and a
  DNS bypass (workers reached the D-Bus and systemd-resolved sockets and could resolve
  names outside the allowlist). Both were Critical.
- **M4R:** two hook-guard bypasses. The guard missed hooks declared in skill and agent
  frontmatter, and a fresh manual start after "Take over" was not guarded.
- **[#24](https://github.com/saksijas/harness-app/pull/24):** the heartbeat's git probe bypassed the laptop `.git/config` guard, so a filter
  a build planted could run as the operator at the next probe.
- **M5:** the engine review found five issues (two Important, three Minor), and the final
  security review found six more, all Minor (among them a WebSocket upgrade parsed before
  login and a backup that could copy itself). All eleven were fixed.

### Known limits

- **The live checklists are pending.** Every milestone is green in its end-to-end suite,
  but none has run on a real server, against real GitHub or Linear, or with real accounts.
  The checklists are in the [deploy README](switchboard/deploy/README.md#11-verification-checklist).
- **Laptop mode is best effort.** Agents run as you, and home read confinement and egress
  limits cover Claude's sandboxed Bash only. Use a server for real isolation.
- **LangGraph is opt-in.** The default executor is Python until you set
  `delivery.executor: langgraph`.
- **Accepted risks** (domain fronting, CI running builder code before you merge, upload-capable
  hosts and the rest) are listed with their mitigations in the
  [deploy README](switchboard/deploy/README.md#accepted-risks-m4s).

### Upgrading

Back up the database first, with `switchboard backup`:

```bash
sudo -u switchboard switchboard backup --config /etc/switchboard --out /var/backups/switchboard
```

Then follow ["Upgrading to M5"](switchboard/deploy/README.md#upgrading-to-m5) in the deploy
README: install the new code, back up, restart, run `switchboard doctor`. The database
migrates itself (schema 10), and an older build refuses it, so a rollback needs the backup.
If you are crossing earlier milestones too, follow the section for each one, listed under
["Updating"](switchboard/deploy/README.md#updating).

[1.0.0]: https://github.com/saksijas/harness-app/releases/tag/v1.0.0
