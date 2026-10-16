# Switchboard roadmap: inbox, personas, reviewed PRs, then LangGraph

Status: accepted direction (2026-10-01). Extends the
[Switchboard design spec](2026-09-30-phone-first-agent-workload-design.md); where the two
differ on milestones M2b–M5, this document wins. Earlier research inputs: Harness account
handling and personas (`.superpowers/m3/accounts-research.md`,
`.superpowers/m3/personas-research.md`, not committed).

## Recommendation and research findings

**Build on Switchboard. Finish the product workflow first, then introduce the MIT LangGraph
library in M5.**

The design spec already establishes the goal: manually submit tasks, talk to one
orchestrator, run Claude and Codex workers, answer questions from the phone, and receive
reviewed PRs.

The code already provides FastAPI, SQLite state, account capacity, worktrees, persistent
questions, Telegram, orchestration tools, and live dashboard APIs. The React/Vite dashboard
is partially implemented. Starting another Next.js/FastAPI skeleton would duplicate that
foundation.

| Option | What the research establishes | Decision for our product |
|---|---|---|
| Native Claude + Codex | Claude is implemented. Codex app-server provides resumable threads, streamed execution, approvals, and user-input requests. [Official protocol](https://learn.chatgpt.com/docs/app-server) | Primary worker runtimes |
| LangGraph | Supports persistent workflows and interrupts. Resuming interrupted nodes can replay side effects, so checkpoints alone do not prevent duplicate operations. [Interrupt documentation](https://docs.langchain.com/oss/python/langgraph/interrupts) | Add in M5 for workflow execution |
| deepagents | Supplies planning, filesystem, delegation, and context-management capabilities on LangGraph. [Project](https://github.com/langchain-ai/deepagents) | Reference for persona instructions and delegation; defer another worker loop |
| Agno AgentOS | Provides FastAPI serving, sessions, approvals, tracing, durable execution, and a Claude Agent SDK adapter. [Documentation](https://docs.agno.com/agent-os/introduction) | Credible replacement candidate, but substantial overlap with our existing core |
| TrueForge | MIT harness with model calls, MCP, skills, sandboxing, approvals, sessions, UI, and SDKs. [Project](https://github.com/truefoundry/trueforge) | Useful reference for agent configuration; replacement would change our execution model |

The missing value is **reliable task delivery and a usable operator experience**. Framework
popularity does not answer whether a review covers the commit being published, whether a
restart duplicates a PR, or whether two workers can edit the same checkout.

Licensing: the [LangGraph library is MIT](https://github.com/langchain-ai/langgraph/blob/main/LICENSE);
[`langgraph-api` declares Elastic-2.0](https://pypi.org/project/langgraph-api/0.15.0.dev5/).
M5 uses library execution and our API, without Agent Server.

## Product and ownership

```text
Web inbox / Telegram
        ↓
Orchestrator → typed Core actions → workflow executor
                    ↓                    ↓
              SQLite + events     Claude / Codex
                    ↓                    ↓
              questions, outputs, reviews, PR receipts
```

- **Core owns commitments:** tasks, phase transitions, capacity reservations, questions,
  workspace ownership, and external-operation receipts.
- **Orchestrator coordinates:** interprets instructions, dispatches work, answers explicitly
  routine questions, and summarizes progress.
- **Workers execute:** native sessions retain their coding tools and conversation history.
- **Personas configure behavior:** instructions, skills, role, preferred runtime/model, and a
  bounded permission profile.
- **Workflow executor advances recipes:** plain Python initially; LangGraph in M5.

Task modes are separate from personas. A task chooses `deliver`, `plan`, `code`, `review`, or
`review_stack`; a persona determines how its assigned phase runs. Standalone planning and
review tasks end with their artifacts rather than creating a PR.

## Implementation milestones

### M2b — Finish the operator surface

Complete the existing React/Vite dashboard: task creation/detail, run activity, orchestrator
chat, steering, interruption, stopping, and settings.

Present one inbox with **Needs you**, **Ready to inspect**, and **Failures**. Keep drafts and
queued tasks visible alongside it. Task detail shows phase history, worker identity, outputs,
validation evidence, review findings, and the resulting PR (the parts that exist before M4 —
phases, runs, activity — now; outputs, validation and reviews as M4 adds them).

Preserve the implemented Tailscale authentication and same-origin protections. Reconcile
documentation with actual authentication behavior before extending it (no Google sign-in and
no Web Push, per the 2026-10-01 operator decisions).

### M3 — Codex workers and editable personas

- Implement Codex behind the existing `WorkerRuntime` interface. Switchboard owns its
  app-server subprocesses and threads; do not depend on controlling desktop-owned chats.
- Normalize both runtimes into the existing activity, message, question, completion, and
  failure callbacks. Persist Codex thread IDs for resume.
- Extend `RunSpec` with resolved instructions, skills, model, and permission profile. Remove
  Claude-specific model selection from shared run management.
- Add persona CRUD and seed Planner, Builder, Reviewer, and Stack Reviewer. Snapshot the
  resolved persona configuration on each run; edits affect future runs.
- Enforce role capabilities in runtime policy. Planning and review cannot modify product
  source; builders can edit their task workspace.
- Add durable execution reservations so manual starts, queue pumping, and recipe advancement
  cannot create competing writers.
- Account handling adopted from Harness research: an `account login` helper with
  verification and duplicate-account detection, startup/periodic login health checks,
  provider reset times for cooldowns, usage-aware selection, and resuming a rate-limited run
  on another account.

#### As built (M3b)

Personas, task modes and repo-native setup ([plan](../plans/2026-10-02-switchboard-m3b-personas.md),
[execution record](../plans/2026-10-02-switchboard-m3b-personas-execution.md)). The
account items above (login helper, health checks, usage-aware selection) remain for M3c.

- **Schema**: migration version 2 on the M3a mechanism. New `personas` table (name unique
  case-insensitively: clash-checked NFKC + casefold; stored as entered; unique
  `seed_key`; `archived`, never deleted); defaulted columns `tasks.mode` (`code`),
  `tasks.persona_id`, `runs.persona_json`, `runs.setup_json`. Pre-M3b rows keep working:
  tasks are `code`, runs have NULL snapshots.
- **Presets** (committed YAML, seeded once per database by `seed_key`): Planner (Claude,
  read-only), Builder (Claude, build), Reviewer (Codex, read-only), Stack Reviewer
  (Claude, read-only).
- **Modes** `deliver | plan | code | review | review_stack` pick the role; the persona picks
  runtime, model, effort and instructions; capability is the stricter of the two. A `qa`
  persona may have either capability. A NULL-persona `code` task runs as the Builder
  (Claude); a pre-M3b Codex task keeps running with no persona unless a Codex build
  (or `qa`) persona exists. Without an explicit persona a new task gets the mode's first
  persona whose runtime has a configured account, else the first in creation order. A
  persona's role cannot change while open tasks name it.
- **Per-run snapshot**: persona and composed setup are frozen on the run at start; edits
  affect future runs; resumes (also after a restart) read the snapshot. Resumed runs
  re-check their plugins.
- **Artifacts path**: `<worktree>/.switchboard/`, excluded from git through `info/exclude`.
- **Capabilities enforced per runtime**: `runtimes/policy.py` `decide()` for both. Claude
  read-only: in-process `PreToolUse` hook plus `can_use_tool`. Codex read-only: `read-only`
  thread sandbox and `readOnly` turn policy (commands write nothing, not even `TMPDIR`);
  `.switchboard/` file changes arrive as approvals that Codex applies outside the sandbox,
  so the path check (`lstat`, `nlink == 1`, inside `.switchboard/`) is the only limit.
  `Skill` is auto-allowed for both capabilities; `.codex/` and `.agents/` joined
  `PROTECTED_DIRS`.
- **Git pin**: read-only and build runs of both runtimes run git pinned to the repo's real
  `.git` (`GIT_DIR`, `GIT_COMMON_DIR`, `GIT_WORK_TREE`, forced `core.fsmonitor=false` and
  `core.hooksPath=/dev/null`; read-only runs also drop system/global config). A tampered
  admin-dir `commondir`, `extensions.worktreeConfig` or any unsafe pin refuses the run.
  Repo hooks never run for agent commits. Sudoers keeps 14 `GIT_*` names for both workers;
  `codex-worker` validates them, so Codex repos must live under `/srv/switchboard/repos`.
- **Repo first**: the repo's CLAUDE.md/AGENTS.md, skills, hooks and settings load as the CLIs
  load them; `skills=` is never set; `setting_sources` stays `["project"]`; a `roles:` mapping
  to a repo skill replaces the persona's fallback skills and plugins; `enabledPlugins: false`
  is honoured; hooks are reported, never stripped.
- **System prompt**: every new Claude session gets the `claude_code` preset with the
  composed instructions appended (M2/M3a workers ran with an empty one). Codex gets them
  as `developerInstructions`.
- **MCP default off** (`allow_mcp` per repo): Claude `--strict-mcp-config`; Codex turns off
  every project-layer server from `config/read`, fails closed, notes what it turned off, and
  sends `skill_mcp_dependency_install = false`.
- **Plugins**: only from the operator's `plugin_dir`; no `hooks/`, `.mcp.json`, root
  `settings.json`, hook/MCP/LSP declarations or escaping symlinks. The stock `superpowers`
  plugin must be copied without `hooks/`. Codex personas take no plugins.
- **Codex trust**: Codex itself trusts the main repo path in the account's `config.toml` on
  any workspace-write thread start, so after one build run the account trusts the repo.
  `switchboard codex-trust` and doctor's `codex trust` check cover accounts that have not.
- **What M3c must keep**: `capacity.pick_account(core, provider, preferred)` (persona
  `preferred_accounts`), and the `RunSpec` fields `instructions`, `skills`, `plugins`,
  `capability`, `effort`, `allow_mcp`, `disable_mcp`, `legacy_setup`. A runtime with no
  configured account is refused at task creation; disabling every account of a provider
  is capacity: its tasks stay queued (and "Start now" queues them) until one is enabled.
  The queue is FIFO per runtime: a runtime waiting for an account holds back only its own
  later tasks; a full daemon (the global run limit) holds back the whole queue.

#### As built (M3c)

Accounts, GitHub repos and laptop read confinement
([plan](../plans/2026-10-02-switchboard-m3c-accounts-repos.md),
[execution record](../plans/2026-10-02-switchboard-m3c-accounts-repos-execution.md)).
This closes the M3 account items above. Nothing here was verified against a real provider
yet (the execution record lists each item).

- **Accounts.** Migration version 3 adds per-account health, fingerprint, usage, a typed
  cooldown and an operator `disabled` flag; existing accounts start `unknown` and behave
  as before until probed. `switchboard account login|list|check|disable|enable` (with
  `--accept-login` and `--clear-cooldown`; `--config` defaults to `$SWITCHBOARD_CONFIG`,
  else `/etc/switchboard`; one `fix:` line per status). The login runs the provider's own
  CLI as the account's owner (server Codex: `codex login --device-auth`, the only login
  argv `codex-worker` accepts). A health monitor probes at startup (in the background,
  never blocking startup) and every `health_interval_minutes`, each probe under its own
  timeout. Only a definite "not logged in" disables; duplicates (two aliases, one
  provider login) and drift (a login that changed) are excluded from selection until
  fixed. Fingerprints: Claude `oauthAccount.accountUuid` (through `claude-worker
  --sb-fingerprint` on a server), Codex the `account/read` email (two workspaces on one
  email are not told apart). The monitor re-enables only a probe-confirmed logout; a
  login failure read from run text alone waits for the operator. Cooldowns: a rate limit
  is probed first, then typed weekly / session / other from Codex reset times or Claude's
  429 text, local time stored as UTC, session at most 5 hours and others 8 days,
  fallbacks 7 days / 1 hour / 30 minutes, extend-only, doubling for repeated limits with
  no reset time. Selection (`capacity.select_account`; `pick_account` kept) passes over
  accounts at or above `usage_skip_percent` while another is under it, still picks one
  when all are over, and records every refusal reason in events and the waiting note.
  "Retry on another account" is an operator-only failure action on the same runtime:
  Claude copies the session transcript (`claude-worker --sb-session-copy` on a server;
  appends when moving back), Codex starts a fresh thread with a handoff prompt; messages
  sent during a move are held, a restart mid-move asks again. No Keychain swapping, no
  automatic switching or re-login.
- **GitHub and repos.** gh runs only for the daemon with its own `gh_config_dir` (0700,
  daemon-owned, `--insecure-storage` on a headless server); the token reaches only Core's
  git through `gh auth git-credential` scoped to github.com, with inherited helpers and
  askpass cleared; every `GH_*` / `GITHUB_*` name is scrubbed from workers and the dir is
  in the sandbox `denyRead`. `switchboard repo add|list` and the dashboard's Add repo
  clone, harden and append to the repo list (text-preserving, backups kept, failed clones
  moved aside), which the daemon re-reads additively on its tick. On a server the list is
  `Settings.repos_file` in the daemon's state dir, so `/etc/switchboard` stays
  root-owned, and no task starts on a repo until root has set `chattr +i` on its
  `.git/config` and `.git/hooks` (both the CLI and the dashboard print the two lines).
  The orchestrator never registers a repo; it asks the operator.
- **Laptop read confinement** (`home_confinement: auto`, `home_read_allow`): Claude's
  sandboxed Bash gets `denyRead: [$HOME]` with `allowRead` for worktrees, repos,
  toolchains and operator extras, credential locations always denied inside them. Best
  effort: the CLI's own tools, Codex and the macOS Keychain are not confined; `doctor
  --canary` checks the deny with one real model turn and, on macOS, whether a Claude
  Keychain item exists.
- **Dashboard.** Settings shows each account's health with "Check now" (30-second
  minimum interval) and the Add repo picker; a failure question's "Retry on another
  account" is a button that opens one button per account; Telegram's single button
  means the best other account.
- **Open for M4**: see the execution record ("Open items for M4"): the live checks of the
  Claude and Codex probe shapes, the canary, `gh`, a real account move and device-code
  login on a host; push and PR creation use the same GitHub path.

### M4 — Automatic task-to-reviewed-PR delivery

Design: [M4 delivery design](2026-10-04-switchboard-m4-delivery-design.md) (2026-10-04;
it wins over this section where they differ).

```text
Conversation → Plan → Plan gate (operator) → Build → Validate → Independent review
                                               ↑                         ↓
                                               └─────── Corrections ─────┘ (max 5)
                                                                         ↓
                                                                  Open reviewed PR
```

- Intake is a conversation with the orchestrator (Telegram or dashboard chat): the
  orchestrator creates a `deliver` task whose brief is that conversation (captured by Core),
  and a Planner writes the plan. The intake interface takes a second source (Linear, M4L).
- The plan gate always asks the operator to approve or edit the plan before building.
- Start explicitly admitted tasks automatically through the recipe. After the plan gate, ask
  only for unresolved product decisions, permissions, or failures.
- Record structured phase outputs. An idle session or prose summary does not establish phase
  completion.
- Freeze a clean committed candidate with base/head SHAs and validation evidence. Review it
  in a separate session and workspace.
- Default to Claude planning/building and Codex reviewing; allow explicit persona overrides.
  Never silently substitute an unavailable runtime.
- Bind the verdict to the candidate SHA. Every correction produces a new candidate and
  requires fresh validation and review.
- Allow five correction cycles (operator decision 2026-10-04; this section said three), then
  raise a failure question for the operator.
- Publish automatically after approval by the reviewer and successful required validation.
  Core performs branch publication and PR creation, records receipts, and reconciles
  uncertain outcomes before retrying.
- Mark delivery complete when the reviewed PR is open. Automatic merge remains outside this
  release.

Add routine-question support in both runtimes. Only questions explicitly classified as
routine may be answered by the orchestrator.

#### As built (M4)

Delivery from chat to one reviewed PR
([design](2026-10-04-switchboard-m4-delivery-design.md),
[plan](../plans/2026-10-04-switchboard-m4-delivery.md),
[execution record](../plans/2026-10-04-switchboard-m4-delivery-execution.md)). Built
unattended by parallel waves on `switchboard-m4`; all fourteen E2E scenarios green with
deterministic artifacts. Nothing was run against real GitHub, Codex experimental APIs or
the server sandbox yet (the deploy README's "M4 live checklist").

- **Workflow model.** Migration 4: `workflows`, `workflow_steps`, `workspaces`,
  `step_outputs`, `candidates`, `validations` and `validation_receipts`, `verdicts`,
  `publication_ops`, `workflow_questions`, `task_sources`; `tasks.workflow` (existing
  tasks stay `manual`) and `runs.step_id`, with the `runs_task` and `runs_step`
  indexes. A Core-owned step machine in plain Python (`workflow/engine.py`: a pure
  `decide(view)` table, a locked `advance` loop, compare-and-set transitions); step
  state `waiting` is derived from the run, never stored; every M4 event has subject
  type `workflow`.
- **Intake and the plan gate.** The orchestrator's `create_delivery` (the conversation
  captured by Core as the brief; planning starts at once only in a user-message wake,
  D14) and the dashboard's Deliver mode feed one `intake.admit_delivery` behind an
  `IntakeSource` interface (M4L adds Linear there). Admission refuses with reason and
  fix (repo, slug, validation block, sandbox, gh login cached 60 s, personas, reviewer
  independence). The plan gate is always asked (D2): Telegram Approve / Request changes
  / Open plan / Cancel delivery, the dashboard plan page with operator edits as new
  versions that never answer the gate.
- **Build, freeze, validation.** The Builder works on `sb/<task>`; Core freezes a
  candidate from a clean committed tree against the target SHA read with `ls-remote`
  (C1), with fix-ups that cost no cycle (`fixup_cap`). Validation is two-phase
  (preflight decides infrastructure errors), sandboxed with no unsandboxed mode
  (bubblewrap as `sbworker` through `check-worker` on a server, bubblewrap or
  `sandbox-exec` on a laptop, best effort on macOS), every command runs, and receipts
  are measured by Core into an evidence digest.
- **Review and corrections.** Codex reviews by default in a read-only checkout at the
  candidate SHA, never on the Builder's session or account (D3, D7); the prompt is the
  Harness review contract adapted (`review-v1.md`), the verdict is bound to head SHA,
  base SHA, evidence digest and step. Agent-configuration changes are gated before any
  review. Corrections are one consolidated set; every correction is a new candidate; 5
  cycles (D4), then the cap question: one more cycle, publish draft (not approved, D12),
  take over (manual: the task becomes a draft), cancel.
- **Publication.** Core pushes `<sha>:refs/heads/sb/<task>` with an explicit refspec,
  never forced, journaled before dispatch and reconciled by `ls-remote`; the PR is
  create-or-adopt through `gh` with the daemon's own config dir, exactly one per branch
  and base; approved PRs open ready for review unless the repo sets `publish.draft`
  (D13). The "PR opened" notice row is written in the delivering transaction and sent
  once, also after a crash. Remote git reads only `<state>/git/remote.gitconfig`; every
  daemon git call ignores replace refs and grafts.
- **Routine questions and Telegram.** Claude step runs get `ask_orchestrator` (an
  in-process MCP server); Codex gets it only with `delivery.codex_routine_tool` (off by
  default until live check (c)). Core lets the orchestrator answer only pending,
  non-escalated routine questions; unanswered ones escalate after 10 minutes. Telegram
  carries only what needs the operator plus "PR opened" (D15).
- **Dashboard and API.** The delivery timeline, the plan page, the Delivered inbox
  section, workflow question cards, Deliver mode, repo delivery settings;
  `TaskDetailOut.delivery`, `/api/workflows/{id}` read models, `PUT .../plan`, `POST
  /api/tasks/{id}/start-delivery`.
- **Open for M4L / M4b / M5**: see the execution record ("Open items for M4L, M4b and
  M5"). M4L (Linear intake) is next, before M4b.

### M4L — Linear intake

A small milestone right after M4 that reuses the delivery pipeline unchanged. Design:
[M4L spec](2026-10-04-switchboard-m4l-linear-intake-design.md); plan:
[M4L plan](../plans/2026-10-04-switchboard-m4l-linear-intake.md) (16 tasks in six waves).
Written unattended (2026-10-04); every product decision is listed in the spec's "Decisions
made unattended — review" (U1-U23).

- **Intake:** Switchboard polls Linear every 60 s (Tailscale only, so no webhooks) for
  issues assigned to the operator with the label `switchboard`, routes each to one repo by
  `linear_team` (+ optional `linear_project`) in `repos.yaml`, and admits it through M4's
  `admit_delivery` with the issue's title, description and comments as the brief, fenced as
  untrusted text. The operator can also paste an issue id/URL or say "deliver ENG-123".
- **Admission:** planning starts by itself when the operator's own Linear user added the
  label (planning is read-only; the plan gate always asks); a label added by someone else
  waits for a Start tap. At most 3 Linear deliveries are open at a time. One delivery per
  issue, enforced by the database.
- **Write-back:** journaled and idempotent like M4 publication, and never blocking a
  delivery: on plan approval a comment and "In Progress"; on PR opened the PR attached, a
  comment and "In Review" (not for a not-approved draft); a comment when a delivery is
  stopped after that. Forward-only state moves; nothing at pickup or per review round.
- **Auth:** a personal API key in a daemon-only file (`switchboard linear
  login|status|logout`), with the gh token's rules: scrubbed from workers, denied to
  sandboxes and the check-worker, checked by doctor.

This replaces the earlier sketch's "Linear state is never changed, and nothing starts because
an issue was assigned" (operator intent 2026-10-04: state transitions and auto-started
planning; spec §16).

#### As built (M4L)

Linear issues as delivery briefs
([design](2026-10-04-switchboard-m4l-linear-intake-design.md),
[plan](../plans/2026-10-04-switchboard-m4l-linear-intake.md),
[execution record](../plans/2026-10-04-switchboard-m4l-linear-intake-execution.md)).
Built unattended by parallel waves on `switchboard-m4l` (off M4's final head); the
product decisions are the spec's U1-U23, unchanged except where the execution record's
rulings D1-D5 and the wave-1 security fixes say otherwise. Five E2E scenarios and a
browser flow are green with deterministic artifacts; nothing has run against real
Linear yet (the deploy README's "M4L live checklist").

- **Data and config.** Migration 5: `linear_issues` (one row per issue seen, intake
  state, reason and fix, change flags) and `linear_ops` (the write-back journal); a
  per-install secret in `kv`. `linear_config_dir` (off when unset, decided at startup)
  and the `linear:` block; `RepoConfig.linear_project` beside the M1 `linear_team`.
- **Key.** A personal API key in a daemon-only file (`switchboard linear
  login|status|logout`, logout moves it aside), read per poll with the gh token's rules:
  `LINEAR_*` scrubbed from workers, the dir in every sandbox deny list and masked in
  `check-worker`, `lin_api_` redacted, doctor `linear*` lines.
- **Intake.** One Linear loop in the daemon (poll then pump): issues assigned to the
  key's user with the `switchboard` label, routed by `linear_team` / `linear_project`,
  admitted through M4's `admit_delivery` (one delivery per issue by the `task_sources`
  unique index). Planning starts by itself only when the key's own user added the label
  (fail closed to a Start button when the history cannot tell); `max_open` 3. Manual
  pick by id/URL on the dashboard and `deliver_linear_issue` for the orchestrator (M4's
  tool model: starts only in a user-message wake).
- **Untrusted text.** The brief is fenced as `brief_linear_issue_untrusted`; agents, the
  orchestrator and Telegram see the Switchboard-made title "Linear issue ENG-1"
  (ruling D2); PR titles and agent text break other Linear identifiers, and a commit
  naming another issue is a fix-up, so Linear's GitHub integration cannot be steered.
- **Write-back.** Derived from recorded rows at plan approved, PR opened and stopped;
  journaled, reconciled first, forward-only states, comment ids keyed by the install
  secret; never blocks a delivery.
- **Surfaces.** `/api/linear*` routes, the Settings card, inbox *From Linear*, task and
  plan banners, New task's From Linear; Telegram adds only per-issue "needs you" /
  "not started" notices and one per rejected key.
- **Open:** see the execution record ("Open items"; the final review fixes are recorded
  there).

### M4b — Read-only existing PR-stack review

Accept an ordered list of PR URLs from one configured repository. Snapshot each PR's
base/head SHA and verify the supplied dependency order.

Review each PR's incremental diff and the combined stack. Return per-PR findings and
cross-stack findings with file locations and commit references.

Use isolated review workspaces. Do not push changes, post GitHub comments, or merge. Changed
PR heads mark results stale; rerunning creates a new review snapshot.

Design: [M4b stack review design](2026-10-04-switchboard-m4b-stack-review-design.md)
(2026-10-04, written unattended; it wins over this section where they differ) and its
[plan](../plans/2026-10-04-switchboard-m4b-stack-review.md) (21 tasks in six waves). It
stacks after M4L but depends only on M4. In short:

- **A second workflow kind on M4's engine** (`review_stack`) through a small kind seam;
  new tables only for snapshots, snapshot PRs and findings (one migration, the next number
  after M4L's).
- **Intake** from the dashboard ("Review stack"), the orchestrator chat ("review this
  stack: <urls>", starting only from a user message), the API, and the CLI (drafts only).
  Full `https://github.com/<owner>/<repo>/pull/<n>` URLs, bottom first, 1-8 PRs, one
  registered repo.
- **Synchronous snapshot before any row is written**: `gh pr view` per PR and one fetch of
  `refs/pull/<n>/head` and the base branches into `refs/switchboard/stack/<ss>/` (never
  deleted). The order is verified (each base is the previous PR's head branch and the
  previous head is an ancestor); a wrong order is refused with the suggested order; a stack
  that was not restacked is refused with the fix.
- **Diff boundaries**: the previous PR's head for each PR (the merge base with its base
  branch for the bottom PR); the combined range from the bottom's diff base to the top head.
- **One reviewer run per PR, then one combined run**, sequentially, each in its own
  detached read-only checkout (`<task>.pr<n>`, `<task>.stack`). Default persona: the M3b
  Stack Reviewer (Claude, read-only) for every run, overridable, never substituted; M4's
  Codex-reviews default does not apply because there is no Switchboard builder to stay
  independent of. A stack that changes agent configuration asks the operator first.
- **Output**: `switchboard.stack_verdict/1` = M4's verdict plus `scope`, `pr_number`,
  `commit`, `prs`, `snapshot_id`, `snapshot_digest`; Core checks the binding, that each file
  and line exist at the right head, and that each commit is in the right range. Findings are
  stored per snapshot.
- **Staleness**: checked when the review finishes and when the operator reads or exports it
  (at most once a minute); stale is sticky; a rerun is a new snapshot, task and workflow
  under the same review, and the old snapshot is kept.
- **Read-only in code**: allowlisted `gh pr view` and snapshot-only fetch refspecs, an AST
  guard against publication imports, M4's publish step refusing other kinds, and every E2E
  artifact proving no forbidden `gh` call and unchanged remote refs.
- **Results**: a phone-first page per review (per PR, cross-stack, notes, history), one
  Telegram notice ("ready" or "stale" + link) plus questions that block it, and a Markdown
  export to paste into GitHub by hand.

#### As built (M4b)

Read-only review of an existing PR stack
([design](2026-10-04-switchboard-m4b-stack-review-design.md),
[plan](../plans/2026-10-04-switchboard-m4b-stack-review.md),
[execution record](../plans/2026-10-04-switchboard-m4b-stack-review-execution.md)).
Built unattended by parallel waves on `switchboard-m4b`, started from M4L's state at
`630452e` while M4L was still finishing (M4L merged in as it landed). The plan predated
M4's final fix wave and M4L, so a drift audit came first and the controller's rulings
S1-S7 (security) and the design rulings for Tasks 2, 10 and 13 were given to every
agent. Six E2E scenarios and a browser flow are green with deterministic artifacts, each
proving no forbidden `gh` call and unchanged remote refs; nothing has run against real
GitHub yet (the deploy README's "M4b live checklist").

- **Data and config.** Migration 6 (`stack_reviews`, `stack_snapshots`,
  `stack_snapshot_prs`, `stack_findings`); the `stack_review:` block (seven keys);
  `WORKFLOW_KINDS` gains `review_stack`, M4's records gain `completed`, the stack step,
  agent, gate and review kinds; `create_workflow_tx(kind=)` and `admit_tx(first_step=,
  first_input=)` keep M4's defaults.
- **Kind seam.** `workflow/kinds.py`: a lazily resolved kind table on M4's engine.
  Agent starts still go through M4's `_start_agent_step` (busy waits, failure
  questions), failure actions are filtered per kind (no "take over"), persona slots
  `pr`/`stack`, the kind also answers `waiting_reason`, and recovery is spawned per
  kind. Publication refuses non-delivery workflows; `start-delivery` and the
  orchestrator's `start_run` refuse a stack draft; no review-type step (stack kinds
  included) gets `ask_orchestrator` (S4).
- **Reading GitHub (read-only).** `gh` is allowlisted to `pr view` and `api user`; the
  snapshot fetch goes through M4's pinned remote with the engine's `RemoteAuth` (S1)
  into `refs/switchboard/stack/<ss>/` only; an AST guard keeps the package away from
  publication, push and authed git. Measurement uses M4's pinned readers,
  `verify_objects` per range (`bad_objects`), `refuse_shallow` and M4's agent-config
  rule with symlinks (S2).
- **Intake.** URLs strictly parsed (bottom first, 1-8, one registered repo), personas
  never substituted, the synchronous snapshot with one retry for a moved PR or a lagging
  pull ref; refusals carry a kind, reason, fix and (for `wrong_order`) the suggested
  order; a per-message duplicate guard for chat. Dashboard, chat
  (`create_stack_review`, `rerun_stack_review`), API and a draft-only CLI (U17).
- **Review.** `StackKind`: the agent-config gate (`stack_config`, Allow/Cancel, on
  Telegram too) and S7's re-check at launch; one per-PR run then one combined run, each
  in a read-only checkout; prompts `stackpr-v1` / `stackcombined-v1` with every
  PR-author value fenced (S3); `switchboard.stack_verdict/1` checked against the
  snapshot (binding, file and line at the PR head, commit in range).
- **Results.** The review page, inbox *Ready to inspect*, one Telegram notice (a
  recorded message row, so a restart re-sends it), the Markdown export (S5: only
  Switchboard-built PR links live) on the page, API and CLI; findings rendered as plain
  text (S6). Freshness on finish and on read (60 s cache, Check now every 10 s), stale
  sticky, reruns as new snapshots under the same review.
- **Unattended decisions.** U1-U22 hold as built. U23 resolved to migration 6. U11's
  notice is a recorded message row (M4's model) instead of `notified_at`
  (`stack_snapshots.notified_at` is UNUSED). U10 gained S7's launch re-check.
- **Open:** see the execution record ("Open items"; the final review fixes are recorded
  there).

### M4S — Security hardening (the Rule of Two)

Added 2026-10-05 by the operator ("ship before more features"; follow-up 005). It comes after
M4b and before M4R and M5. Design:
[2026-10-05-switchboard-m4s-security-design.md](2026-10-05-switchboard-m4s-security-design.md);
plan: [2026-10-05-switchboard-m4s-security.md](../plans/2026-10-05-switchboard-m4s-security.md)
(18 tasks, six waves).

No role may hold untrusted input, sensitive access and external communication or state
change at once without a human in the loop. Validation was already separate and offline;
**builder egress is the main gap.**

- **Server egress.** One network namespace per role class (`sb-ro` for read-only roles and
  the orchestrator, `sb-b-<alias>` per delivery repo for builders), with only `lo` inside.
  Each namespace has a socket-activated, CONNECT-only allowlisting proxy: model hosts only
  for read-only roles, plus the repo's pinned `egress.hosts` for builders. There are no
  wildcards and no DNS inside the namespace. A root launcher enters the namespace and an nft
  rule is the backstop. Laptops are best effort, and doctor says so.
- **Validation** is always offline; `network: true` is refused.
- **Repo and CI config.**
  - `.github/`, other CI systems and operator-machine automation join the agent-config gate.
  - Build runs get the `PreToolUse` policy hook.
  - Repo MCP servers load only when pinned by definition and content hash; a Codex
    account's own servers are off.
- **Tools.** Per-role tool profiles are recorded in the persona snapshot. WebFetch,
  WebSearch and Codex web search are off.
- **Orchestrator.** It steers runs only from user-message wakes.
- **Credentials.** Workers hold no git or SSH credentials: doctor checks it, the agent
  sockets are scrubbed, and the git credential helpers are reset.
- **Tests.** Rule-of-Two tests per role, and a tracker-token test per intake source.
- **Migration 8.** M4b's final fix round took 7 (the trusted checklist SHA), so M4S takes 8,
  M4R takes 9 and M5 takes 10.

#### As built (M4S)

Security hardening, the Rule of Two
([design](2026-10-05-switchboard-m4s-security-design.md),
[plan](../plans/2026-10-05-switchboard-m4s-security.md),
[execution record](../plans/2026-10-05-switchboard-m4s-security-execution.md)). Built by
parallel waves on `switchboard-m4s` (from M4b's final state at `97b6fa6`), in parallel with
the M4R build; 18 planned tasks plus three added during the build (Task 19 from the
operator's research report, Task 20 from an M4R finding, Task 21 from the Rule-of-Two
evaluator's own finding). Nothing has run on a real server yet (the deploy README's "M4S
live checklist", L1-L28).

- **Gate.** CI and automation config (`.github/`, the other CI systems, pre-commit, husky,
  devcontainer, VS Code, direnv) joined the agent-config gate for deliveries and stack
  reviews; the questions say "agent or CI configuration".
- **Orchestrator.** `send_to_run`, `interrupt_run` and `stop_run`, and (Task 21)
  `create_task` with `queue` and `close_task` of a task with an open run or a worktree,
  need a user-message wake; `orchestrator/policy.py` classifies every tool.
- **Tools.** Fixed per-role profiles in the persona snapshot (`tools=`); no WebFetch,
  WebSearch or Task tool; Codex web search off with a pre-start check and a run-failing
  backstop; the `PreToolUse` hook on build runs too.
- **Egress.** `egress/hosts.py` (the one exact-hostname validator), `egress/proxy.py` (a
  CONNECT-only allowlisting proxy refusing IP literals and private, tailnet and metadata
  addresses), `egress/render.py`, `runtimes/egress.py` (a namespace per run, the readiness
  check, sandbox domains, `httpProxyPort`), the root launcher `sb-netns-exec`,
  `egress-setup`, `egress-probe`, three systemd unit templates (the proxy reads its hosts
  through `LoadCredential=`, systemd 248), a fourth sudoers rule and the nft backstop.
  No default Bash host: each repo lists `egress.hosts`.
- **Validation** always offline; `network: true` refused at admission, at the step and by
  `check-worker`; the old opt-ins are UNUSED.
- **MCP.** Pins by definition and content hash (migration 8's `mcp_pins`, `switchboard repo
  mcp-pin`); Claude always strict; every Codex layer's servers off unless pinned.
- **Credentials.** Agent sockets, askpass and (Task 19) model API keys scrubbed;
  `credential.helper=` reset in the build pin; doctor's `worker credentials`;
  `model_key_env` as an explicit, doctor-warned opt-in.
- **Repo context (Task 19).** `setting_sources=[]` for every Claude role, auto-memory
  off, Codex projects untrusted; the repo's instructions given as fenced data read at a
  trusted commit.
- **Git (Tasks 13 and 20).** The laptop `.git/config` guard (migration 8's `repo_guards`,
  `switchboard repo trust-git-config`); daemon git never enters a nested repository, runs
  no merge driver and re-hashes every object it verifies; agent starts refused while a
  worktree holds a nested repository.
- **Publication (Task 20).** A pre-PR exfiltration scan of everything the push would
  upload; findings stop publication with an operator question (`exfil_scan.ignore_paths`
  for fixtures).
- **Rule of Two as code.** `security/rule_of_two.py` and `security/probe.py`, used by the
  per-role tests, the `m4s_rule_of_two` scenario and doctor's `rule of two` line.
- **Doctor.** Thirteen security lines (egress, credentials, MCP, validation network, the
  guard, the Rule of Two) plus `model key env <alias>`.
- **Divergences.** E4 replaced the operator's `network: true` opt-in (validation stays
  offline); Task 19 replaced `setting_sources=["project"]` with `[]` (spec divergence 7);
  migration 8, not 7.
- **Open:** see the execution record ("Open items and accepted risks"; the final review
  is recorded there).

### M4R — Stall recovery

Follow-up 006, after M4S and before M5. Design:
[2026-10-05-switchboard-m4r-stall-recovery-design.md](2026-10-05-switchboard-m4r-stall-recovery-design.md);
plan: [2026-10-05-switchboard-m4r-stall-recovery.md](../plans/2026-10-05-switchboard-m4r-stall-recovery.md)
(17 tasks, six waves). The decisions made unattended are listed in the design (R1-R25) for review.

- **Heartbeat.** Core measures each run's last output, last tool call, running tools, last
  worktree change and process CPU. Six causes: silent, tool hung, tool overrun, session gone,
  no progress, tool loop (plus a usage-limit label). A long quiet command with CPU advancing
  is not a stall. Thresholds are settings.
- **First stall.** Recorded, the run stopped, the step restarted once in the same worktree in
  a fresh session from a checkpoint: the approved plan, the current diff and the stalled
  step's own context. The operator gets a notice.
- **Second stall.** One question: Continue (restart from checkpoint), Scrap, Take over, with
  the recorded cause and the one action most likely to unblock it.
- **Caps.** Usage recorded from both runtimes. Per-task agent time, tokens and cost; a cap
  reached stops the run and asks (Extend, publish draft, take over, cancel), never silently.
- **Hooks.** Operator config only (`repos.yaml` workspace hooks, `switchboard.yaml` event
  hooks), fatal or non-fatal per hook with the outside reviewer's defaults. Workspace hooks
  run in the offline validation sandbox. Builder-written agent-CLI hooks never load in a
  later session without the operator.
- **Migration 9.** M4b took 7 and M4S takes 8, so M4R takes 9 and M5 moves to 10.

#### As built (M4R)

Stall recovery, caps and operator hooks
([design](2026-10-05-switchboard-m4r-stall-recovery-design.md),
[plan](../plans/2026-10-05-switchboard-m4r-stall-recovery.md),
[execution record](../plans/2026-10-05-switchboard-m4r-stall-recovery-execution.md)).
Built unattended by parallel waves on `switchboard-m4r`, started from M4S's waves 0-1 at
`f68d051` while M4S's later waves ran, with M4S merged in as it landed (`6310c5d`). M4S's
final fix round came after M4R branched, so it still has to be merged in. Nine E2E
scenarios and a browser flow are green with deterministic artifacts. Nothing has run
against real accounts or the server yet: the live checklist L1-L13 (deploy README, "M4R
live checklist") is pending the operator.

- **Data and config.** Migration 9 (`run_heartbeats`, `stalls`, `run_usage`,
  `task_budgets`, `budget_extensions`, `hook_runs`, `hook_allows`), so M5 takes 10. New
  blocks `heartbeat:` (ten keys), `budget:` (five) and `hooks.events`, and `hooks:` per
  repo.
- **Heartbeat.** Both runtimes report tool open/close, usage and the agent's process id
  (`runtimes/claude_signals.py`, `codex_signals.py`). `core/heartbeat.py` judges every run
  each tick from last output, last tool, open tools, process CPU (`core/procprobe.py`:
  `/proc` on Linux, `ps` on macOS) and a git fingerprint of the worktree. Six causes plus
  the `usage_limit` label.
- **Stalls.** The first stall of a step stops the run and restarts the step once, in the
  same worktree, in a fresh session, from a checkpoint (`workflow/checkpoint.py`, template
  `restart-v1`: the approved plan, the capped diff and the stalled step's own context, all
  agent text fenced). The second asks once: Take over, Continue (restart from
  checkpoint), Scrap the delivery, the most likely action first. The count is in the
  database per lineage. Manual runs restart once the same way. A stalled step run ends
  `stopped`, not `failed`, and a usage limit never restarts by itself.
- **Caps.** Usage is recorded per segment as deltas (`core/usage.py`); agent time, tokens
  and cost per task, checked every tick and before an agent step starts. A cap interrupts
  the run, stops it and asks one question per task: Extend by 50% and continue, publish
  the draft, take over, cancel. Codex cost is counted only with `budget.codex_usd_per_mtok`.
- **Hooks.** Workspace hooks (`after_create`, `before_run`, `after_run`, `before_publish`,
  `before_remove`) run offline in the validation sandbox through the new `check-worker
  hook` mode; event hooks run an operator script with a fixed JSON payload on stdin. Fatal
  or not per hook, with the outside reviewer's defaults. Agents cannot register hooks: the
  guard (`core/hook_guard.py`) compares the four hook files with the base before every
  start or resume in a build worktree and asks (restore, allow, take over, cancel).
- **Surfaces.** The task page's Health card, one heartbeat line on the run page,
  `GET /api/tasks/{id}/health`, stall, cap and hook-config question cards with shared
  labels, one first-stall Telegram notice. Eight doctor lines (`heartbeat settings`,
  `process probe`, `budget caps`, `codex cost`, `hooks config`, `hook sandbox`, `config
  ownership`, `account hooks`).
- **Found by the E2E, fixed.** Usage was counted twice across runs that resume one
  session, so the caps fired early; the Claude segment is now the session id and Core
  looks up a segment's last total across the task's runs. The execution record lists the
  other production bugs and the open items.
- **Open:** see the execution record ("Open items"; the final review fixes are recorded
  there).

### M5 — LangGraph workflow execution

Runs after M4S and M4R. Its migration is 10 (M4b took 7, M4S takes 8, M4R takes 9).

Introduce `langgraph` and its SQLite checkpointer inside the existing daemon.

- Implement delivery and stack-review graphs using the M4 phase contracts.
- Graph state contains workflow version, task/step IDs, output references, and
  waiting-question references. Core remains authoritative for lifecycle and permissions.
- Nodes request Core operations and await recorded outcomes; they do not hold a native worker
  session inside a long-running node.
- Persist operation identities before dispatch. Replayed nodes reuse existing runs and
  publication receipts.
- Bridge graph interrupts to existing durable questions. An accepted answer schedules graph
  resumption; it does not bypass Core checks.
- Assign the executor and workflow version at task admission. Existing Python workflows
  finish under their original executor; new workflows use LangGraph after acceptance checks
  pass.
- Keep checkpoints in a separate SQLite file and include it with Core state in
  backup/recovery procedures.

#### As built (M5)

LangGraph workflow execution
([design](2026-10-04-switchboard-m5-langgraph-design.md),
[plan](../plans/2026-10-04-switchboard-m5-langgraph.md),
[execution record](../plans/2026-10-04-switchboard-m5-langgraph-execution.md)). Built
unattended by parallel waves on `switchboard-m5`, from the plan branch (M4R already merged
to `main`, PR #21) at `3a5e7fb`. The default executor is still **Python**: LangGraph is
opt-in with `delivery.executor: langgraph`, and `main` runs exactly as before until an
operator sets it. All 117 M4, M4L, M4b, M4S and M4R E2E scenarios also run under
LangGraph with byte-identical Core artifacts, and the ten restart points, the rulings and
the graph saves worlds each have a scenario with a deterministic artifact. Nothing has run
on a real host yet: the live checklist (deploy README, "M5 live checklist") is pending the
operator. The final reviews and the fix round are recorded in the execution record.

- **Seam and pinning.** `workflow/executors.py`: `PythonExecutor` is M4's `_advance` under
  `_wf_lock`, unchanged; `engine.advance` hands a LangGraph workflow to
  `workflow/graph/executor.py`. `admit_tx` writes `workflows.executor`,
  `executor_version` and the reason in its compare-and-set; a workflow never changes
  executor on its own, and an executor or graph version this daemon lacks is a waiting
  reason, never a substitution. Acceptance runs at start only when needed.
- **Graphs.** `deliver/1` and `review_stack/1` (`workflow/graph/spec.py`): one node per
  phase of the recipe plus `await_outcome`, `failure`, `finish` and `close`. Every node
  and the router is `async def`, reads the view from Core and asks the engine what to do;
  graph state is ids only. An acting node takes the workflow lock itself (ruling X1), the
  executor holds a per-thread invocation lock, and no-progress and double-conflict guards
  live in the executor's per-invocation progress (X2). A terminal workflow's thread is
  ended by Core (X3); `TaskClosed` runs in a `close` node (X4). One Core action per node
  execution, saves with `durability="sync"`.
- **Questions.** A pause is a graph interrupt at `await_outcome`, resumed with
  `{"cause": "kick"}` only when its wait key changes; answers never travel through the
  graph. Core validates and applies each answer first.
- **Graph saves.** LangGraph's checkpoints are called graph saves everywhere
  (`graph-saves.sqlite`, `workflow/graph/saves.py`, `delivery.graph_saves`, doctor line
  `graph saves`); "checkpoint" stays M4R's restart checkpoint. A separate file with its own
  connection, inside the state dir, 0600, a strict serializer (no `json` or pickle tag is
  ever revived), integrity checks and SQLite's online backup. A save that is missing, older
  or newer than Core changes nothing; a thread that cannot be read is superseded by a new
  generation (`wf_...:g2`), its rows kept.
- **Data and config.** Migration 10 (`workflows.executor_version`, `graph_threads`, one
  index), additive, so M5 is the next free number after M4R's 9. `delivery.executor` and
  `delivery.graph_saves`.
- **Dependencies.** `langgraph` 1.0.10, `langgraph-checkpoint` 4.0.1,
  `langgraph-checkpoint-sqlite` 3.0.3 and `langchain-core` 1.6.7, all MIT and pinned with
  `==`; 24 new distributions in the lock, each licence-checked; `langgraph-api` and the
  other server distributions refused; tracing forced off; no `langchain*`, `langsmith` or
  `langgraph_sdk` import and no pickle in `switchboard/`; every LangGraph import lazy and
  inside `workflow/graph/`.
- **Operator surface.** `switchboard backup` (online, allowlisted, 0700/0600, a manifest;
  run as the daemon user), `switchboard workflow executor <wf_id> python` (the one-way
  repair, picked up within one tick), five doctor lines (`langgraph`, `langgraph tracing`,
  `graph saves`, `executor`, `graph threads`; read-only and immutable, so doctor never
  creates root-owned SQLite files), `GET /api/executor`, `GET /api/workflows/{id}/graph`,
  the dashboard's executor chip, graph panel and Settings section, and the deploy
  README's step 6e (dependencies, offline install, backup and recovery, upgrade order).
- **Not changed.** No git call, no subprocess, no listener, no outbound connection, no
  orchestrator wake, tool or text, no Telegram message and no question kind; M4S's and
  M4R's surfaces are called unchanged. Core stays the only writer of `switchboard.db`.
- **Found along the way, fixed.** M5's doctor work exposed a bug in shipped M4S: doctor's
  read-only database open could leave root-owned `-wal` and `-shm` files that lock the
  daemon out (PR #23). The wave-1 gate exposed a security bypass of M4R's
  heartbeat: its git probe ran without the laptop `.git/config` guard (PR #24). The
  engine's wave review found five issues in the seam, graphs and executor, fixed in
  `424a92f`.
- **Open:** see the execution record ("Open items" and "For the final review"); the
  default executor stays `python` until real deliveries have run on LangGraph.

### M4G — GitHub Issues intake

Follow-up 010, after v1.0.0 (M1–M5 merged). **Superseded, never built:** 010 shipped as
Phase 2b (PR #63) from the [Phase 2b plan](../plans/2026-10-14-switchboard-p2b-github-issues.md)
(migration 17); this section and its documents are kept for the record. Design:
[2026-10-07-switchboard-m4g-github-issues-intake-design.md](2026-10-07-switchboard-m4g-github-issues-intake-design.md);
plan: [2026-10-07-switchboard-m4g-github-issues-intake.md](../plans/2026-10-07-switchboard-m4g-github-issues-intake.md)
(15 tasks, six waves). GitHub issues take the same path as Linear issues: a
`GitHubIssuesSource` behind M4's intake seam picks up open issues in repos with
`github_issues: true` that carry the `switchboard` label and are assigned to the operator,
auto-starts planning only when the operator added the label (anyone else's label waits for a
Start tap), and hands agents a brief fenced as untrusted data with a Switchboard-written title.
It reuses the M4L patterns (poller, intake states, journaled outbox, E2E worlds) in a parallel
`github_issues/` package, adds no new secret (the gh token stays on the host), and takes
migration 11. Write-back is three exactly-once comments (plan approved, PR opened, stopped);
the PR body's `Closes #N` closes the issue on merge, and a `github_refs` freeze refusal stops
any delivery's commit messages from closing other issues. The decisions made unattended are
listed in the design (G1–G20) for review, with six open questions.

## Interfaces, verification, and defaults

Extend task creation with mode and persona selections; expose persona CRUD, task outputs,
reviews, and delivery receipts through the existing `/api` contract. Add versioned migrations
for personas, workflow steps, outputs, candidate-bound verdicts, execution reservations, and
publication operations. Preserve existing tasks as manual workflows.

Write E2E scenarios before implementation, using real Core/API/workspace behavior and fakes
only at external boundaries. Each scenario produces deterministic `*.e2e.json` evidence.
Cover:

- Claude/Codex dispatch, persona snapshots, steering, approvals, and restart recovery.
- Competing starts and exclusive workspace ownership.
- Corrections, failed validation, stale verdicts, and exactly one published PR.
- Stack diff boundaries, dependency errors, and stale PR heads.
- M5 restart after dispatch/publication but before checkpointing, proving no duplicate
  effects.
- Browser task submission through reviewed-PR inspection, with repeatable screenshots and
  traces.

Defaults: one operator, existing server deployment, native account sessions, editable presets
without cross-task persona memory, automatic PR publication, read-only stack review, and no
automatic merge.

## Open point (resolved 2026-10-04)

The earlier spec placed Linear integration in M4 (pick assigned issues, link, comment). The
operator decided (2026-10-04) that Linear is not in M4: it is M4L, the milestone right after
M4, reusing the delivery pipeline.
