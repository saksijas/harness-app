# Changelog

All notable changes to Switchboard are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **091 native tasks** (per repo: `task_mode: native`; composed stays the default). A task is one
  long-lived Claude session in a worktree, set up like the operator's own terminal session: the
  original checkout's `.claude` linked in (`agent_setup_from`), his user-level hooks, skills and
  plugins (`native:` in `switchboard.yaml`), full access, its own `git push` and `gh pr create`.
  It publishes a plan PR, is woken by a review, CI, a conflict, a merge or an operator message (one
  message at a time, only from OWNER, MEMBER or COLLABORATOR associations, which include read-only org members, or `native.agent_reviewers`), builds when a
  person approves the plan PR, and parks between. Reviewers get one Slack DM per PR with its title.
  The floor: a command reader (Pair's guard in a native mode) and a `pre-push` hook per worktree
  refuse a force push, a delete, a push to the default branch, an unscanned or secret-carrying push
  and `gh pr merge`. It stops mistakes, not a session that runs evasive code: **turn on branch
  protection on the default branch, unbypassable by your own login, before switching a repo;
  native mode is for private repos with trusted writers.** The orchestrator gains
  `create_issue` (a team key or name); Linear keys and identifiers may start with a digit
  (`1ALL-4708`); `change_config` refuses the `native` block and a repo's `task_mode` and
  `agent_setup_from`. The task card shows a phase (`Designing` to `Done`, `Fixing`, `Needs you`), four one-line notices go to Telegram, and the operator's `status` read lists each open native task. Migrations 58 and 59. README "Native tasks (091)"; HOW-IT-WORKS 5y.
- **079 reviewer wiki, stage 1** (off by default: `pr-review.yaml` `wiki`, `wiki.builder`).
  Dated fact pages with sources, per repository, product or entity, in their own git repository
  under `<state>/pr-review/data/wiki`. `switchboard wiki commit` runs eight code checks (scope,
  format, index, log, links, citations, secrets and PII, rule phrasing) and commits, or puts the
  tree back at HEAD and keeps the change in `git stash`. Up to 5 committed pages (4,000
  characters) picked by paths, keywords and named entities go, fenced, into the 077 reviewer's
  and composed build agents' prompts.
- **080 review post-filter** (off by default: `pr-review.yaml` `postfilter`, `review.postfilter`).
  control-center's post-filter rules that Switchboard lacked, on both review surfaces: a nit is
  dropped, a duplicate is dropped (the more severe kept), and a finding with no path is anchored
  at the `file:line` its evidence or text starts with. On the 077 PR reviewer this runs before the
  verifiers, so neither costs a verifier call. On CC4's task review, a code change with no findings
  gets the forced third pass, which asks for the 3 most likely defects.
- **082 Ticket judge and launch guard.** Off by default (`linear.ticket_judge`): before a
  pasted or chat task starts, up to 6 open tickets of the repo's Linear team from the last
  60 days are found by keyword overlap and a tool-less judge decides; an available ticket
  named with confidence 0.7 or more is reused, otherwise a ticket is created; Linear down
  starts the task without one. The New task form's Check Linear previews the choice
  (`POST /api/tasks/ticket-preview`). The launch guard (on, `compose.launch_guard`)
  re-checks a target branch inside the admission transaction and refuses a second open
  task's session on the same branch just before its run starts.
- **073 Human QA hand-off** (off by default, `repos.yaml` `qa`: testers with GitHub logins,
  an optional `preview_url` template). `finish(pr)` asks the testers on the PR (one comment
  @mentioning them, with the PR and preview links) and waits. The task card shows
  068's "⏳ Waits: QA Ana". The tester answers `/qa pass` or `/qa fail <notes>` on the PR, and the
  PR watch reads it. A pass lets `finish(pr)` close the task, ready for the operator's merge.
  A fail sends the notes to the builder, and the next head is asked again. Migration 45
  (`compose_qa`).
- **037 cost on the board.** Each board card ends its meta line with what its task and its
  helper children have cost so far (`cost_usd` on `GET /api/board`), only when it is priced:
  a cost with no price is never shown as $0.
- **055 review conversation on GitHub** (off by default, `review.github_conversation`). Core posts
  a composed task's review verdict on its PR as a COMMENT review: one inline comment per finding
  and a `verdict: approve|changes at <sha>` line, once per PR and reviewed SHA. The builder answers
  in each thread with `delta #n at <sha>` or `disagree #n`. The same reviewer then rechecks only the
  deltas, and Core resolves the threads it accepts and replies where it follows up. After
  `review.github_rounds` rounds (default 3, a crew knob [1..5]) the operator gets one question.
  The operator's own PR comments count as findings. `finish(pr)` waits while findings are open,
  and the crew captain check waits for the approval. Migration 39.
- **056 token spend.** Agents → Spend and `switchboard spend [--day|--week]`: tokens and dollars
  per agent, role, task, account and UTC day or week, each with its source, the top spenders
  with their task links and a 7-day trend. Orchestrator turns, the PR judge, the labeller and
  Ask now record their tokens (migration 38, `agent_usage`); the judge recorded nothing before,
  and the orchestrator chat no longer adds the SDK's running total every turn. A task at 3x
  the median cost of its kind gets one quiet note. `budget.daily_usd` / `budget.weekly_usd`
  (off by default) drain crew when crossed (or hold new starts with crew off); lift it on Home.
  `budget_mode: frugal|normal|wild`, also a switch on Home. crew's nightly metrics gain spend
  per role and tokens per merged PR by role.

### Changed

- **054 on crew v1.2 (`crew 0.1.2`, saksijas/crew#7).** A knob's Pin is now crew's own pin, not
  collapsed bounds, so a trial running on it ends. The Knobs card shows crew's latest trial
  (on trial until when, or kept or reverted with its numbers). At start Switchboard registers
  `docs/protocol/protocol.yaml` with `crew rules register`, so crew's learner can propose edits
  to the rule files. Proposals are matched by crew's `crew:proposal` label, not the branch. The
  nightly scorecard is one `crew metric put --batch` call. `switchboard doctor` needs crew
  0.1.2 or later while crew is on.

### Added

- **The protocol loop (054).** With crew on, Switchboard reports a daily scorecard to crew at
  22:30 UTC (`crew metric put switchboard.<name>`). The scorecard covers the gate k/n, fix
  rounds per delivery, findings by class, restacks and conflicts, stops by reason, interrupts,
  tokens per merged PR and time to merge. It is shown on Home's Scorecard tile and by
  `switchboard scorecard`. Eight defaults are registered with crew as knobs with bounds:
  - the Ask cap;
  - the retry limit;
  - the 030 hand-off;
  - stall minutes;
  - `max_concurrent_runs`;
  - the PR judge's model;
  - two helper caps.

  crew can trial them, and code reads each one through `knobs.value`. Security and Rule-of-Two
  settings can never be knobs. Settings → Advanced → Knobs lists them, with a Pin.
  `docs/protocol/protocol.yaml` versions the rule files. crew's rule-proposal PRs are labelled
  `protocol` and get one comment with the 008 eval result, or "eval pending: no account".
  Switchboard never merges them. Migration 37.
- **Switchboard runs under crew (052).** Off by default (`crew: {enabled, bin, timeout_s,
  home}`; doctor reports crew's version). With it on, every run joins crew as a session, starts,
  compose spawns and helper requests ask crew first (drain, stop-all, the lane's WIP cap; a
  refusal is a plain reason, crew down refuses), every stop and failure sends crew its reason
  code (`done`, `rotate:context`, `stale`, `limit`, `manual`, `error:<kind>`), and a PR Core
  opens is marked `crew ready`. Drain, Undrain and Stop all are on Home (with crew's captain
  queue), Telegram (`/drain`, `/undrain`, `/stopall`) and the orchestrator (`crew_drain`,
  `crew_undrain`, `crew_stop_all`, on your own message only). Stop-all interrupts every running
  run. Merges stay manual. Migration 36. It needs crew v1.1 (`crew 0.1.1`, saksijas/crew#6) with
  `wip_scope: lane`. crew counts each lane's WIP, a PR on crew's captain list goes to its captain
  queue, and a stop-all from your shell interrupts within a second (crew's stop-all file).
- **The 034 gate and interrupts per day (034).** Switchboard keeps the gate's eight live checks
  (034's six plus 030's L1 and L3), each with pass or fail, a note, an evidence link, who and
  when. You record them on Home's new Gate tab, with Telegram `/gate`, or by telling the
  orchestrator (on your own message only). A Gate tile on Home shows "Gate k/n" and today's
  interrupts against the target of 5, with the last 7 days. `switchboard gate` prints the same.
  Migration 35.
- **Context hand-off before auto-compact (030).** A composed build agent whose session
  passes `compose.context_handoff_percent` (60 by default, 0 turns it off) of its context
  window is asked once to commit and end its turn with a `RESUME NOTE`. Core then stops
  that run (`rotate:context`) and continues the same agent in a fresh session with its
  own prompt, the diff and the note. Claude reports context use per model call; Codex
  only when its app-server reports the window. At most 5 hand-offs per agent.
- **Install an MCP server from chat (049).** Ask the orchestrator to install one (a URL, a
  command, a pasted `.mcp.json` snippet or an npm/PyPI package; `npx`/`uvx` lines become
  packages Core installs and pins). A card in Chat takes the keys as password fields, lists the
  tools Core's probe found and installs on one **Approve**; the orchestrator, a repo's jams or its
  builders load it at their next session, checked against its pin every time. Read-only tools run
  unasked, the rest ask. Values never reach chat, the database, events or the API. `remove_mcp`,
  Settings → Integrations and `switchboard doctor` cover the rest. Claude only. Migration 33.
- **Failures classified against the base commit (028).** A required check that fails in a
  `test` helper is run once at the base commit (cached per repo, base and command) and, when the
  base passes, once more at the head. It reads as a regression, inherited ("not yours to fix"),
  flaky or a broken command; only regressions read as failures to fix. The operator is told once
  per base about inherited failures (a quiet line) and once about a broken command (a config
  error). The task page's helper card shows the counts. Migration 34.

- **Every task explains itself (050).** Each task page and agent view opens with Core's card:
  what it is doing, what it has done, and why it stopped (the error in plain words, the failing
  command and its exit code, who stopped it). **Explain** adds a model summary. **Retry** reruns
  the failed part (a composed task's failed agent is respawned on its branch), 3 per task.
  **Resume** continues a stopped run in its session or unpauses a task. **Start over** opens a
  new attempt from fresh main, keeps the approved plan by default, and closes the old task and
  its PRs. The orchestrator has the same three as tools, on your message only. No migration.

- **Orchestrator chat sessions (051).** New session (in Chat, or `/new` on Telegram) starts a
  clean thread; earlier threads sit on the side, grouped by day, with search, rename and archive.
  Sending in a past thread makes it current and resumes its own Claude session, or continues in a
  fresh one seeded with the thread's last 40 messages. Telegram always talks to the current
  session. Tasks, decisions and notices stay global. The old chat is "Before sessions".
  Migration 31.

- **Agents for every agent (048).** Agents' first tab, **All agents**, lists every agent
  Switchboard starts. Runs are listed, and so are the new agent sessions (migration 32):
  orchestrator turns, asks, and the PR judge and labeller folded under *Short runs*. Each agent
  opens to its live transcript. **Ask** answers a side question about any agent in its own
  session, with packed, fenced context, and never interrupts it. Limits: one open ask per
  agent, 40 a day. **Steer** messages a live run after a confirm. Settings > General > **Chat
  look** adds a terminal look (monospace, `●` / `❯` / `⎿` markers): Auto makes it the look on a
  desktop, and phones stay hybrid.

- **Jam (047).** A chat about one repo with a read-only agent, apart from the orchestrator
  chat. Spec / Note / Roadmap item buttons turn the conversation into versioned drafts;
  Publish opens a draft PR through Core (the plan docs PR's path), Send as task posts the
  draft to the orchestrator, Download .md saves it. Stored jams sit on the side, grouped by
  repo; reopening one resumes its session, or continues in a fresh one seeded with the
  recap and drafts. Archive is read-only until Unarchive. Migration 30.

- **Workers' questions go to the orchestrator first.** A manual run's decision and failure
  questions, like routine ones, wait for the orchestrator while it is up (body
  `orchestrator_first`) and reach you only when it escalates them, with a one-line `why`
  and a `recommendation` that lead the Telegram card (Core's own escalations say why too:
  the orchestrator is off, or did not answer in `delivery.routine_answer_minutes`). It may
  answer a decision, or retry a failure once per task (never stop one, never on a task
  Core started). The budget cap and the agent-config Allow stay yours at once. Question
  and task wakes get `github_read`, `github_prs`, `linear_read`, the connectors' reads
  and three new tools: `fetch_ref` (a PR head, branch or tag into
  `refs/switchboard/fetch/...` of a clone), `gh_api` (a GET of a registered repo's API)
  and `place_file` (a clone's file into an agent's checkout under
  `.switchboard/fetched/`). `escalate_question` and a worker wake's `ask_operator` need
  the why and the recommendation. A composed agent's checkout fetches its task's PR and
  branch and the ones its brief links before it starts. Settings > Integrations counts
  the questions the orchestrator answered against the ones that reached you
  (`GET /api/question-routing`).

- **Any repo, from one message (follow-up 041).** The orchestrator's `add_repo`, on your
  own message only and logged with it, clones and registers a GitHub repo the daemon's
  login can push to (refused otherwise, nothing cloned): over Switchboard's own git path,
  alias from the repo name, `validation: {commands: []}`, `linear_team` on the new entry
  only when no repo has the team; `full_access`, `yolo` and `auto_approve_plan` inherited.
  `deliver_linear_issue(repo=)` delivers an unmapped team's issue in the repo the issue or
  your message names. `auto_approve_plan` (off by default; `switchboard.yaml`, per repo in
  `repos.yaml`) approves the Deliver plan gate with no question
  (`workflow.plan_auto_approved`; Linear and GitHub still hear "plan approved"; SENSITIVE
  in `change_config`; doctor WARNs per repo). With `linear.require_own_label: false` the
  Linear poller also takes open issues assigned to you that have no label. The
  orchestrator prompt now tells it to add a repo the link or the issue names, never one a
  worker asked for.
- **Agents get gh on full-access repos.** Every non-Pair agent run is signed in with the
  daemon's gh login (`gh_config_dir`; operator token names blanked): planners, reviewers,
  stack reviewers, helpers, composed read agents and Scout read PRs, reviews, threads,
  issues and CI logs of every registered repo themselves; builders also comment on, edit
  (title, body, labels), reply to and resolve review threads of, and re-run CI of their
  task's own PR, after Core confirms the thread or run belongs to it. `git push`, `gh pr
  create|ready|merge`, merge and ref writes and token reads are denied in every non-Pair
  agent shell, Claude and Codex, with "Core publishes". Prompts tell agents to read GitHub
  themselves; doctor's `agents gh` line names the login and the accepted risk (agents'
  sandboxes can read the gh login file, until 036). A full-access Codex builder gets no gh
  until its PreToolUse hook is proven live (L-GH-5). Runtime events are redacted before
  they are stored. Existing behaviour change: a full-access build run no longer sees your
  `GH_TOKEN` (gh is the daemon's login there). Under skip-permissions mode these denials
  and the gh guard still apply (they come before it); everything else stays bypassed.
- **Skip-permissions mode, on by default** (`skip_permissions` in `switchboard.yaml`, per
  repo in `repos.yaml`; laptop and server). Every Claude run of a repo (planner, builder,
  fix, reviewer, stack reviewer, manual, helpers, Scout, Pair, composed agents, eval
  instances) and the orchestrator's sessions start in `bypassPermissions`, what
  `claude --dangerously-skip-permissions` sets. Switchboard's own denials are gone (edits
  and reads outside the worktree, `.git`/`.claude` writes, the
  changed-skill check, `dangerouslyDisableSandbox` and excluded commands, the Pair guards,
  the orchestrator's read confinement); pushes, PR create/ready/merge, gh token reads and
  the gh guard stay (agents gh); `AskUserQuestion` and connector writes still reach
  you (the orchestrator's write on your own message runs, logged). The sandbox, egress, the
  closed tool list and Core's gates stay; Codex is untouched. Each run records one
  `run.runtime.skip_permissions` event. Doctor WARNs per repo and for the orchestrator (the
  risk: an injected agent can edit outside its worktree and push with whatever credentials
  it reaches), the Rule of Two names the unguarded roles without failing, and Settings >
  Permission grants lists each value (`GET /api/grants` `skip_permissions`). Eval scores
  from runs under it are not comparable with earlier ones. Off: `skip_permissions: false`.
- **Improve learns from what agents had to ask you** (the asks check, `improve.asks_*`). Daily,
  in code, it counts what you answered yourself over the last 14 days: permission requests you
  allowed or denied, gates and failures you ended by hand (`manual`) or cancelled, composed tasks
  you stopped at a cap, and questions handed to you (decisions, escalated routine questions, a
  composed task's questions). Answers by a grant, the orchestrator or Core never count; connector
  write approvals are left out. A pattern seen 3 times becomes an idea in the new first group of
  Settings > Improve, "From what agents asked you", with a Core-written title and scrubbed
  evidence, and counts in the weekly notice. A permission you keep allowing that a grant may cover
  offers **Make this grant** (`POST /api/improve/findings/{id}/grant`): Core recomputes the offer
  from the counted requests and the current config, makes your grant (revocable in Settings >
  Permission grants), marks the idea done and answers the waiting requests it covers; a second
  tap makes nothing, and Start refuses a grant idea. The network, web tools, outside the worktree,
  Codex and connector writes are never offered. Every other asks idea is titled by the cheap
  labeller on spare quota (`prompts/asks-label-v1.md`, fenced; it can never add an offer) and is
  started like any idea. Migration 26 rebuilds `improve_findings` to add the `asks` source.
- **Full-access mode, on by default on a macOS laptop** (opt-in elsewhere; `full_access` in `switchboard.yaml`,
  per repo in `repos.yaml`; ignored while `worker_user` is set). A full-access repo's build
  runs (Deliver builder and fix steps, manual build tasks, composed build agents) run with no
  Bash sandbox, no egress allowlist, full network and the web tools, with your environment
  (HOME, PATH tools, the pnpm store, docker, your SSH agent and gh login), and nothing is
  asked; Codex build runs get `dangerFullAccess` with approvals off. Model keys stay blanked
  (but an account's own `model_key_env`), `CLAUDE_CONFIG_DIR` stays the run's account,
  `AskUserQuestion` still reaches you, connector writes still ask and a composed agent's push
  is still denied. Validation runs unsandboxed and online (`network: true` is honoured;
  receipts say `none (full access)`); the `.git/config` gate warns once per repo and file
  (`repo.git_config_warned`) instead of refusing. Planners, reviewers, helpers, Scout, Pair
  and evals keep the sandbox. Doctor WARNs per full-access repo (the risk: an injected agent
  runs as you and could push outside Core) and the Rule of Two names them "not confined
  (full access)". Settings > Permission grants lists each repo's value (`GET /api/grants`
  `full_access`). Operator step: a repo whose checks need an online install (jo-loans:
  `pnpm install --frozen-lockfile`) gets it as a `network: true` validation command in the
  live `repos.yaml`.
- **The orchestrator does your chores, on your own message** (each logged with your exact
  message, `operator_ask.acted`): `host_command` (one `/bin/zsh -lc` command as the daemon
  user, one at a time, killed on timeout, log `host-commands/<id>.log`, output fenced; `git
  push` and `gh pr create|ready|merge` refused), `trust_git_config` (review, then record with
  the shown sha256 as `orchestrator`), `restart_daemon` (now when idle, else once idle;
  `cancel`; re-execs `switchboard serve`, then says "Restarted."), `answer_question` for any
  waiting question with your answer (a routine one it escalated too; never a plan approval),
  `amend_delivery cancel_question` (re-plan past a waiting question, dismissed by
  `operator_ask`), `push_branch` on a stuck delivery (with `open_pr`, its PR opens before the
  review passed and says so), and Read/Glob/Grep on the config, worktrees and logs in your
  own session. Read-only from any wake: `integrations_status` and `github_prs`. With Linear
  off, the Linear tools point the orchestrator at its claude.ai Linear connector.

- **Settings changes from chat** (`change_config`, migration 24 `config_changes`). When your
  own message asks, the orchestrator changes `switchboard.yaml` through Core at once: the
  whole file is validated with the daemon's own loader, a hand edit made meanwhile refuses it,
  the old file is kept as `switchboard.yaml.bak-<UTC>-change-<id>`, comments and key order
  are kept, and a `config.changed` event records the keys, the changed leaves, the message
  that asked and the backup. One quiet notice (Unread, no push) shows the whole diff and the
  backup path, with "This changes a security setting" first for flagged leaves. Never from a
  worker-event wake; never for Core's deny set (CLI and binary paths, credential dirs, worker
  isolation, hooks, plugins, the state and repo roots, the web login and binding), which a
  test keeps complete for every path-typed setting. Takes effect on the next restart.
- **CLI-style Chat, delivery 3: Chat rows read like a CLI transcript (time gutter, `›`/`●`,
  no avatars, left-aligned; prose at 15px within 120ch); notices are dim monospace lines;
  decision rows in the thread are borderless with an attention tick; the prompt shows `❯`.**
  A group's first row carries the time and the marker (`›` yours, `●` the orchestrator's);
  grouped rows leave both empty, and screen readers still hear the sender on every row. Your
  lines are plain text on a faint tint, a Telegram group says "via Telegram" on a dim line,
  and attachments sit on the left. A notice is "ⓘ text · 2 min ago" in the body column (a
  settings diff keeps every line). Decision rows have no box and a 2px attention tick while
  open; their buttons are 32px with a mouse and 44px on touch. The dock keeps its frame. The
  Look world gains a Telegram line, a grouped long reply and a notice (`seed_cli_rows`). E2E:
  `web-ui/e2e/look-cli-chat.spec.ts`, `tests/e2e/test_look_cli_chat.py`. Plan:
  `docs/superpowers/plans/2026-10-21-cli-chat-delivery-3.md`.
- **CLI-style Chat, delivery 2: every page full width; Chat edge to edge with one top bar,
  a CLI status footer and a Crew drawer (`c`).** The page caps are gone (`main` 1400px,
  `--page-max`, `.run` 780px, `.inbox-page` 720px); only prose keeps a measure
  (`--measure: 120ch`), and the tokens gain `--fs-chat` and `--fs-mono`. Chat is one screen
  tall at every width: the Chat · Decisions tabs and the search share one top bar (the
  "Orchestrator" heading is for screen readers only, the needs-you pill is gone), then the
  thread, the dock, the prompt strip and a monospace footer (orchestrator on/off, the
  tightest account's % left, working / need you / queued, PRs watched, last reply,
  `crew ▸`); "need you" jumps to the oldest open decision. The Crew panel (desktop) and
  Crew row (phone) are replaced by a Crew drawer (from the right on a desktop, a bottom
  sheet on a phone), opened from the footer or with `c`. The `sb.crewCollapsed` preference
  is no longer read. E2E: `web-ui/e2e/look-wide.spec.ts`, `web-ui/e2e/look-cli-chat.spec.ts`.
  Plan: `docs/superpowers/plans/2026-10-20-cli-chat-delivery-2.md`.
- **CLI-style Chat, delivery 1: shared size tokens and a Chat test world** (nothing on screen
  changes). Six tokens in the dashboard's token block (`--gutter` 16px, 24px from 1024px;
  `--line-gap`, `--turn-gap`, `--glyph-col`, `--footer-h`, `--drawer-w`), pinned by
  `src/tokens.test.ts`. The Look server's `POST /_test/cli_chat_world` seeds turns with tables,
  hostile text and a long word, a crew per browser project, three open decisions and Deliver
  history with fixed step times. E2E: `tests/e2e/test_look_cli_chat.py`,
  `web-ui/e2e/look-cli-chat.spec.ts`. Design: `docs/superpowers/specs/2026-10-20-cli-style-full-width-dashboard-design-chat-every-page.md`.
- **Design mockups on question and plan cards, and on Telegram.** A planner that asks
  about UI (or plans it) draws the options as self-contained SVG, PNG or HTML files in
  `.switchboard/mockups/` and names the path in an option, the question or `plan.md`
  (plan-v1, revision-v1, the read-only rule of manual runs and the Planner seed say so).
  Core copies each named file when the question is raised or the plan accepted: plain
  files only (no `..`, sub-folder, absolute path, symlink, hard link or FIFO), the type
  from the bytes, 8 files, 2 MB each and 8 MB in all; anything else is a one-line
  problem. Migration 23 adds `mockups`; the copies live in `<state dir>/mockups/`.
  The dashboard shows a thumbnail under each option, the question, the plan gate card
  and the plan page (SVG and PNG as images, HTML in an empty-`sandbox` iframe; click or
  Enter enlarges), served by `GET /api/mockups/{id}` under a sandboxing CSP, `nosniff`
  and same-origin CORP. Telegram gets them first as photos (headless Chrome or Chromium
  draws SVG and HTML in a sandboxed frame with script off and the network blocked;
  sources and captions pass the secret scan), then the question with a "🖼 N mockups
  above" or "on the dashboard" line. Config `mockups: {telegram, browser}`; doctor adds
  a `mockup renderer` line (WARN without a browser). E2E:
  `tests/e2e/test_mockups.py`, `tests/test_mockup_render_chrome.py`,
  `web-ui/e2e/mockups.spec.ts` (`pnpm e2e:mockups`).
- **The orchestrator controls deliveries.** When you ask it in your own message, it can now:
  - steer or interrupt a delivery's running Planner or Builder (`send_to_run`, `interrupt_run`; each steer is recorded);
  - pause and resume a delivery (`pause_delivery`, `resume_delivery`; a pause survives restarts);
  - cancel a task or run that has a question waiting (`dismiss_question: true` on `close_task` and `stop_run`; the question is cancelled, never answered);
  - point a new delivery at an existing branch or open PR of the repo (`create_delivery` `target`; fast-forward pushes only, and that PR is updated instead of a new one);
  - read any task's plan and notes, cancelled ones too (`read_task_notes`; notes are kept under `<state>/notes/` before a worktree goes);
  - get real step timings and an ETA (`progress`);
  - amend a delivery after approval (`amend_delivery`, then continue or re-plan).

  Permission, approval, decision and failure questions, and every plan approval, stay yours: a re-plan goes back to your plan gate. No migration. E2E: `tests/e2e/test_orch_control.py`. See [What the orchestrator controls](HOW-IT-WORKS.md#5-questions-gates-and-the-orchestrator).
- **Attachments in the dashboard chat.** Attach any file with the paperclip, paste an image
  (Cmd/Ctrl+V) or drop files on the composer: up to 10 a message, 20 MB each, refused in the
  browser and by the server. Core stores each file under `worktree_root/_attachments/`
  (migration 21 records its size, sha256 and a kind read from its bytes) and serves it back
  sandboxed: only real raster images open inline. The orchestrator reads images, PDFs and text
  with its Read tool (allowed for that folder only); a delivery made from the conversation
  carries the files in its brief, and Core copies them, checked by sha256, into the plan, build
  and review checkouts' git-excluded `.switchboard/attachments/`. Uploads never sent are removed
  after 24 hours. E2E: `tests/e2e/test_attachments.py`, `web-ui/e2e/attachments.spec.ts`.
- **Subscription connectors** (Linear, Notion, ... linked to your Claude or ChatGPT
  account) for the orchestrator's own session and, per repo with `connectors: true`, its
  planner and builder runs on Claude or Codex. Only the names `switchboard.yaml`
  `connectors:` lists load; reads (`connectors.read_tools`) run unasked and every write
  waits for your Allow or Deny, in yolo repos too, with no "Always allow": a card in the
  chat and on Telegram for the orchestrator, a `connector_write` permission question for a
  Claude worker. Codex connectors are read-only for now (writes off until the deploy
  guide's live check C5 confirms Codex asks before every app call). Migration 22 adds `connector_approvals` (the input kept as a sha256 only).
  Server mode adds the `sb-mcp` egress namespace and the connector hosts to opted-in
  builder namespaces (`sb-ro` is unchanged): install the updated `sb-netns-exec` and
  `egress-setup`, then re-run egress. Doctor adds a `connectors` line and an accepted-risk
  WARN per opted-in repo; Settings → Integrations lists the connectors. See
  [Connectors](HOW-IT-WORKS.md#connectors) and the deploy guide's
  [upgrade note](switchboard/deploy/README.md#upgrading-for-connectors).

### Changed

- **CI is manual-only.** `.github/workflows/ci.yml` no longer runs on pull requests or
  pushes to main; start it with `gh workflow run ci`. The touched tier is unchanged.

<!-- 031 Task 14 -->
- **Composed tasks replace Deliver (031 Task 14).** Work that should end in a PR is a
  composed task: the orchestrator composes it (`open_task`; an issue too, with `issue`),
  its agents build it and Core opens the PR. `compose.enabled` is on by default on a
  laptop (unset reads as on there, off on a server; `true` is still refused in server
  mode until roadmap 036, so a server has no automated workflow until then), and
  `compose.intake` is on by default: Linear, GitHub issues and Improve start composed
  tasks, draft picks make composed drafts, and with either key off they admit nothing.
  The dashboard's Deliver mode and `POST /api/tasks/<id>/start-delivery` admit and start
  composed tasks. `auto_approve_plan` now approves a composed task's plan
  (`compose.plan_auto_approved`, one Unread item). `switchboard eval run` runs composed
  tasks only (`--workflow b`).
- **Open deliveries are retired at the upgrade.** The first boot cancels every open
  delivery (its runs stopped, its questions cancelled) and posts one Unread
  `deliver.retired` item listing them; their worktrees, branches and PRs are kept.
  Finished deliveries stay readable as history (task page, Home, report, digest).

### Removed

- **Deliver** (031 Task 14): the plan -> plan gate -> build -> validate -> review ->
  publish recipe, its plan page decisions and `PUT /api/workflows/<id>/plan`, and the
  orchestrator tools `create_delivery`, `deliver_linear_issue`, `deliver_github_issue`
  and `amend_delivery`. Its prompt texts move to `docs/reference/deliver-prompts/` as
  reference. Review evals (`eval run --kind review`) are retired with it.
- **Pair mode** (never live): the `pair` kind and the `pair.*` settings (a `pair:` block
  is accepted and ignored for one release; doctor WARNs), and migration 27 drops the
  `pair_state` and `pair_messages` tables.
- The M4 and M5 browser flows, which drove a delivery; the Linear and GitHub issue
  browser flows end at Start. The M4R phone flow (a stall, Continue, the cap and Extend)
  and M4's long-path cap card move to a manual run (`pnpm run e2e:m4r`).
<!-- end 031 Task 14 -->

### Fixed

- A builder's test run no longer corrupts the shared repository. Full-access build runs
  (Claude and Codex) keep the git config pin (hooks, fsmonitor and replace refs off,
  credential helpers reset) but no longer export `GIT_DIR`, `GIT_COMMON_DIR` or
  `GIT_WORK_TREE`, so a test's `git init`/`git config`/`git commit` in a temp dir stays
  there instead of writing `core.worktree`, `core.bare`, branches and commits into the shared
  `.git`. Sandboxed build runs, Pair authors and read-only runs keep the whole pin. The
  test suite (`tests/conftest.py`) drops any inherited `GIT_DIR`/`GIT_WORK_TREE`/`GIT_CONFIG_*`
  before a test runs, as `testsel touched` and CI already did. When the `.git/config` guard
  sees `core.worktree` or `core.bare = true` in a changed file, its warning and doctor say
  it looks like a leaked git pin and not to trust the change (key names only, never values).
- Scout's draft "Add Scout radar report" delivery now carries the report; its Request
  section was empty. A brief with no transcript now shows its request in the task body (the
  report stays inside its `scout_report_untrusted` fence, never as an operator line).

## [1.1.0] - 2026-10-15

PRs #30 to #62, merged 2026-10-06 to 2026-10-15 (#52 never reached main); database schema 20.
Two PRs carry more than their titles: #51 also brought the Phase 1 code, and #61 brought the
stacked Phase 2b, 2c and 5a branches (#63, #64, #65). The release notes are in
[docs/superpowers/releases/v1.1.0.md](docs/superpowers/releases/v1.1.0.md).

### Added

- **Yolo mode and permission grants.** `yolo: true` on a repo stops the permission
  questions for its Claude runs, inside the sandbox. A permission grant is the narrower
  form (a repo, roles, request kinds and an optional expiry), made on the dashboard's
  Settings card, with `/grants` in Telegram, through `/api/grants` or with
  `switchboard grants list|add|revoke`. The orchestrator can only propose a grant
  (`propose_grant`); your tap creates it. Migration 11 adds the `permission_grants` table.
  ([#35](https://github.com/saksijas/harness-app/pull/35))
- **Approval cards in chat and Telegram:** plain words, the exact command, and **Allow**,
  **Deny** and **Always allow** (which makes a permission grant). Cards of the same kind,
  role and repo are batched. ([#40](https://github.com/saksijas/harness-app/pull/40))
- **A friendlier chat:** grouping, local times, a docked composer, folding and search.
  ([#43](https://github.com/saksijas/harness-app/pull/43))
- **An agents panel** beside the chat, with plain-English live activity. ([#44](https://github.com/saksijas/harness-app/pull/44))
- **A warm theme** (mint, lavender, coral, honey, cream) with rounded cards and a pill
  composer, replacing #43's soft blue/green theme. ([#45](https://github.com/saksijas/harness-app/pull/45))
- The chat sends on Enter; Shift+Enter is a new line. ([#30](https://github.com/saksijas/harness-app/pull/30))
- **Chat polish** (one meaning per colour, a compact approval card, a path chip, then a
  deep-space dark palette and error-styled failed runs) and the agents panel on the Chat page.
  ([#46](https://github.com/saksijas/harness-app/pull/46), [#47](https://github.com/saksijas/harness-app/pull/47), [#48](https://github.com/saksijas/harness-app/pull/48))
- **Repolish: a phone-first, chat-first dashboard** ([#49](https://github.com/saksijas/harness-app/pull/49)). Design, plans and execution records:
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
- **API (repolish):** `EventOut.step`, `RunDetailOut.plan`, `TaskOut.short_title` and `origin`,
  `ActiveRunOut.short_title` and `minutes_since_output`, `DeliveredOut.short_title` and `task_status`,
  `OverviewOut.needs_you` (`pending_questions` stays for older clients), `MessageOut.kind`,
  `GET /api/inbox/items` and `POST /api/inbox/items/{key}/snooze|clear|restore`.
- **Schema (repolish):** migration 12 adds `messages.kind` (null means chat; `notice` for health and warning
  messages). Older rows read null.
- **Phase 1: capacity, cost and isolation.** Run identity variables and per-task port leases
  with a workspace sweep (018), usage windows with one capacity view and auto-move on a limit
  (007), a job runner and the spare-quota `backlog`, the prompt-cache `cache-ttl` check, the
  work `report` and `digest` (001), and the `isolation` doctor lines. Migrations 13 to 15. It
  landed in [#51](https://github.com/saksijas/harness-app/pull/51) with the phased follow-up plan; see the
  [execution record](docs/superpowers/plans/2026-10-13-switchboard-p1-execution.md).
- **Phase 2a: one correct PR watcher** (017). Core watches every delivery PR, and any PR you
  name, in code: one notice per condition, Send to builder as a fix delivery on the PR's
  branch, a Haiku judge bound to the head SHA, `switchboard pr`, `/watch` and `/watches`, and
  `audit pr-watchers`. Migration 16. ([#54](https://github.com/saksijas/harness-app/pull/54))
- **Phase 3: evals** (008). Frozen tasks harvested from merged PRs, isolated headless runs,
  offline scoring against hidden tests, and `eval report` comparisons with a sign test and a
  noise floor. ([#60](https://github.com/saksijas/harness-app/pull/60))
- **Phase 2e: the UI overhaul.** Home, Tasks, Chat and Settings; every task shows its
  pipeline and one next action; light and dark themes on design tokens; Notice, confirm
  dialogs and Undo; capacity bars with pace. Its stacked branches landed with it:
  **GitHub issues intake** (010, off by default, migration 17), **helper agents**
  (`request_agent`, migration 18) and the **learning loop** (Miner, Scout, a bucket list and
  proposals on spare quota under a weekly dollar cap, migration 19). ([#61](https://github.com/saksijas/harness-app/pull/61))

### Changed

- **The dashboard uses pnpm** (lockfile, scripts, docs and doctor's fix line). A server needs
  `corepack enable` once. ([#36](https://github.com/saksijas/harness-app/pull/36))
- The repolish made the dashboard dark only; the Phase 2e overhaul (#61) brought back light
  and dark themes.
- Repolish: the New task page is a sheet over Chat; `/app/tasks/new` still works and opens it.
- Repolish: Telegram question heads read the role and short title instead of the run id.
- Repolish: "Edit freely" in the permission presets grants read and edit-in-worktree only; read-only commands
  still ask.

### Removed

- Repolish: the old Inbox groups component and the Chat agents drawer.

### Fixed

- Account status is probed live (no stale "ready" or duplicate), and the Settings cards fit
  the screen. ([#33](https://github.com/saksijas/harness-app/pull/33))
- Permission questions read as a sentence and a command, not raw JSON. ([#34](https://github.com/saksijas/harness-app/pull/34))
- A plan-mode run's `.switchboard/plan.md` is kept when its worktree is removed. ([#39](https://github.com/saksijas/harness-app/pull/39))
- The orchestrator falls back to a ready Claude account when its own is at its limit, and
  doctor's `orchestrator account` line says which one it uses. ([#42](https://github.com/saksijas/harness-app/pull/42))

### Docs

- Follow-up 017 (one correct PR watcher owned by Core), this machine's PR-watcher audit,
  and its proposed merge trigger (a merged docs PR drafts build deliveries for its plans;
  built in Phase 2a, #54).
  ([#31](https://github.com/saksijas/harness-app/pull/31), [#32](https://github.com/saksijas/harness-app/pull/32), [#38](https://github.com/saksijas/harness-app/pull/38))
- The follow-up plans the platform wrote: recovered drafts for 003, 007, 008, 010, 015 and
  016, then every delivery plan and summary, with an index
  ([docs/superpowers/plans/followups/](docs/superpowers/plans/followups/README.md)).
  ([#37](https://github.com/saksijas/harness-app/pull/37), [#41](https://github.com/saksijas/harness-app/pull/41))
- This release's docs PR: the docs brought back in line with the code (schema 19, the hook
  lists, the live checklist ranges, pnpm, every CLI command) and the
  ["Upgrading to v1.1"](switchboard/deploy/README.md#upgrading-to-v11) note.
- The worktree resource isolation radar and follow-up 018 ([#50](https://github.com/saksijas/harness-app/pull/50)); the follow-ups folded into
  one phased plan, `docs/superpowers/followups/README.md` ([#51](https://github.com/saksijas/harness-app/pull/51)).
- Phase plans: 2a PR watcher ([#53](https://github.com/saksijas/harness-app/pull/53)), 2b GitHub issues ([#55](https://github.com/saksijas/harness-app/pull/55)), 2c helper agents ([#56](https://github.com/saksijas/harness-app/pull/56)),
  2d and 2e with the T3 Code and UI reviews ([#57](https://github.com/saksijas/harness-app/pull/57)), the learning loop as Phase 5a ([#58](https://github.com/saksijas/harness-app/pull/58)),
  Phase 3 evals ([#59](https://github.com/saksijas/harness-app/pull/59)), and Phases 4, 5b, 6 and 7 ([#62](https://github.com/saksijas/harness-app/pull/62)).

### Security

- Yolo and grants lift only the permission question, inside the sandbox. They never cover
  web tools, edits or reads outside the worktree, writes to `.git` or `.claude`, a changed
  skill, an excluded command, Codex approvals or the orchestrator's own session, and every
  operator gate and Core's publication are unchanged. Each call they answer is a
  `permission.auto_allowed` event, and `switchboard doctor` WARNs `yolo <alias>` and
  `grant <id>` while one is on. **Neither yolo nor "Always allow" has had a live security
  review yet.**

### Known limits

- **The live checklists are still pending**, now including item 22 (yolo and grants). None
  has run on a real server, against real GitHub or Linear, or with real accounts. The PR
  watcher, helper agents and the learning loop are on by default and have not run live
  either.
- **There is no CI yet.** The test results are the ones recorded in each PR.

### Upgrading

Back up the database first, then follow
["Upgrading to v1.1"](switchboard/deploy/README.md#upgrading-to-v11): install the code
(`corepack enable` once for pnpm), back up, install the changed `sudoers` and
`sb-netns-exec`, restart, run `switchboard doctor`. The database migrates itself to schema 20
(migrations 11 to 20), and a v1.0.0 build refuses it, so a rollback needs the backup.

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

[1.1.0]: https://github.com/saksijas/harness-app/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/saksijas/harness-app/releases/tag/v1.0.0
