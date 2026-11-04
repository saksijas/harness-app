# Switchboard

This repository holds **Switchboard**, a phone-first orchestrator for Claude and Codex
coding agents. You hand it work from Telegram, the web dashboard or Linear. It plans the
work, waits for your approval and builds it in an isolated git worktree. It then runs the
repo's checks in a sandbox, has a second agent review the result and opens exactly one
pull request. While agents work, every question or permission request they raise reaches
your phone as a message with buttons.

Switchboard lives in [`switchboard/`](switchboard/), and its documentation lives in
[`docs/superpowers/`](docs/superpowers/). For a detailed walk-through of how the platform
works (every step of a delivery, the safety model, stall recovery, the engine and its
executors, and what each milestone built), read **[HOW-IT-WORKS.md](HOW-IT-WORKS.md)**.

## Contents

- [The idea](#the-idea)
- [What it can do today](#what-it-can-do-today)
- [Quick start: run locally](#quick-start-run-locally)
- [Deploy to a server](#deploy-to-a-server)
- [How it works](#how-it-works)
- [Documentation map](#documentation-map)
- [Development](#development)
- [Repository layout](#repository-layout)
- [Status and safety notes](#status-and-safety-notes)

## The idea

The goal, from the [design spec](docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md):
take a task from creation to an open, reviewed PR **using only a phone**, while Claude and
Codex agents work in parallel on a server.

These rules shape the whole design:

- **Phone first.** Telegram plus a mobile web dashboard. Questions arrive with buttons, and
  the run blocks until you answer that exact question.
- **Core is the only writer.** A plain-Python Core with no LLM owns all state in one SQLite
  file: tasks, runs, questions, accounts and an append-only event log. Agents and the
  orchestrator ask Core to act. They never write state themselves.
- **Validated outputs, not agent claims.** A phase is done only when Core has checked the
  files it produced. Core measures the check results itself. A review verdict counts only
  if it names the exact commit, base and evidence that were reviewed.
- **Operator gates.** The plan gate always asks you before any code is written. Changes to
  agent or CI configuration (`.claude/`, `AGENTS.md`, `.mcp.json`, `.github/` and so on)
  also wait for you.
  The orchestrator may answer only routine questions.
- **Independent review.** The reviewer runs in its own read-only checkout, on a different
  session and account from the builder. By default the builder is Claude and the reviewer
  is Codex.
- **Exactly one PR.** Core alone pushes (never with force) and creates the PR. It records
  each step in a journal before it runs it, so a crash or retry can never open a second
  PR.
- **External text is untrusted.** Agents see Linear issues and PR descriptions only inside
  marked data fences. Switchboard never follows a URL from them.
- **The Rule of Two.** No role holds untrusted input, sensitive access and a way to
  communicate or change things outside at once. On a server each role runs in its own
  network namespace whose only exit is an allowlisting proxy, so nothing is reachable
  unless you listed it.

## What it can do today

**v1.1.0** is the current release. v1.0.0, the first, includes every milestone below, and
v1.1.0 adds what is listed under "Since v1.0.0" (see the [CHANGELOG](CHANGELOG.md)). Each
milestone has a spec, a plan and an execution record (see the
[documentation map](#documentation-map)).

- **M1 Core:** tasks, runs in per-task worktrees, durable questions, phone web pages.
- **M2 Telegram and orchestrator:** a Telegram bot (long polling) and one long-lived
  orchestrator agent with a closed tool list. Agents run as a separate OS user.
- **M2b Dashboard:** a React dashboard you can install on your phone (PWA). It has an inbox
  (*Needs you*, *Ready to inspect*, *Failures*), live run activity, steering, chat and the
  queue.
- **M3a Runtimes:** Codex workers next to Claude, one writer per workspace and versioned
  schema migrations.
- **M3b Personas:** editable worker profiles (Planner, Builder, Reviewer, Stack Reviewer)
  and task modes. Each repo's own `CLAUDE.md`, `AGENTS.md` and skills reach the agents
  (since M4S as data read at a trusted commit, never from the checkout).
- **M3c Accounts and repos:** account login and health checks, cooldowns, "retry on
  another account", `repo add` from GitHub, and read confinement on a laptop.
- **M4 Delivery:** ask in chat for work "delivered as a PR". You get a plan gate, then
  build, sandboxed validation, an independent review, up to 5 correction cycles and one PR.
- **M4L Linear intake:** Linear issues labelled `switchboard` become deliveries.
  Switchboard writes back to the issue (comments and forward-only state changes) when the
  plan is approved, when the PR opens and when a delivery stops.
- **M4b Stack review:** a read-only review of an existing stack of GitHub PRs, per PR and
  across the stack, with freshness checks and a Markdown export.
- **M4S Security hardening (the Rule of Two):** per-role network namespaces with
  allowlisting proxies on a server (nothing reachable unless a repo lists it), offline
  validation, CI config behind your allow, fixed tool profiles with no web tools, pinned
  MCP servers, repo instructions as data from a trusted commit, no credentials in worker
  environments, a pre-PR exfiltration scan, and a Rule-of-Two check per role in the tests
  and in `switchboard doctor`.
- **M4R Stall recovery:** a Core-measured heartbeat, one automatic restart from a
  checkpoint, a question on the second stall, caps on agent time, tokens and cost, and
  operator hooks that agents cannot register
  ([roadmap](docs/superpowers/specs/2026-10-01-switchboard-roadmap.md#as-built-m4r)).
- **M5 LangGraph executor (opt-in):** the same deliveries and stack reviews can run as a
  LangGraph graph inside the daemon, with Core still in charge and the graph's position in
  its own file (the "graph saves"). The default stays the Python executor; a workflow keeps
  the executor it was admitted with; `switchboard backup` and a one-way repair back to
  Python come with it
  ([roadmap](docs/superpowers/specs/2026-10-01-switchboard-roadmap.md#as-built-m5)).

**Since v1.0.0** (v1.1.0, PRs #30 to #62):

- **Yolo mode and permission grants:** `yolo: true` on a repo, or a narrower grant (repo,
  roles, request kinds, expiry), lets Claude runs skip the permission question inside the
  sandbox; the gates stay. See [Yolo mode](switchboard/README.md#yolo-mode).
- **Full-access mode (on by default on a macOS laptop):** build runs and validation run like your
  own Claude in yolo mode, with no sandbox, full network and your environment (SSH agent and
  gh login included); `full_access: false` on a repo turns it off. The orchestrator does
  your chores on your message (a host command, trusting a `.git/config`, a restart,
  answering a question, pushing a stuck delivery), each logged with it. See
  [Full-access mode](switchboard/README.md#full-access-mode).
- **Approval cards** in the chat and on Telegram: plain words, the exact command, and
  Allow, Deny and Always allow.
- **Orchestrator account failover:** the orchestrator moves to a ready Claude account when
  its own is at its limit.
- **Kept plans:** a plan-mode run's `plan.md` survives its worktree.
- **Jam:** a chat about one repo with a read-only agent, kept apart from the orchestrator; turn it into a spec, a note or a roadmap item, published as a draft PR or sent as a brief. Stored jams sit on the side and resume their session ([how it works](HOW-IT-WORKS.md#5c-jam-thinking-out-loud-about-one-repo)).
- **Context hand-off (030):** a composed build agent near its context limit (60% by default) commits, writes a resume note and continues in a fresh session of itself, before the model's auto-compact ([how it works](HOW-IT-WORKS.md#3b-composed-tasks-design-b)).
- **Chat sessions:** New session (or `/new` on Telegram) gives the orchestrator chat a clean thread; past threads sit on the side and continue their own Claude session when you send in them ([how it works](HOW-IT-WORKS.md#5-questions-gates-and-the-orchestrator)).
- **The dashboard:** rebuilt phone-first (the repolish, then the Phase 2e overhaul): Home,
  Tasks, Chat and Settings, every task with its pipeline and one next action, light and dark
  themes, an agents panel with live activity in plain English. It now builds with pnpm.
- **Phase 1, capacity and isolation:** per-task port leases and run identity variables, one
  capacity view with auto-move on a limit, a spare-quota backlog, the work report and digest.
- **The PR watcher (Phase 2a):** Core watches every delivery PR in code, with one notice per
  condition and Send to builder as a fix delivery on the PR's branch.
- <!-- 055 -->**The review conversation on GitHub (055, off by default):** Core posts a composed
  task's review verdict on its PR (inline findings, a `verdict: … at <sha>` line), the builder
  answers in the threads, and the same reviewer rechecks the deltas, up to
  `review.github_rounds` ([HOW-IT-WORKS §5j](HOW-IT-WORKS.md#5j-the-review-conversation-on-github)).<!-- end 055 -->
- **GitHub issues intake (Phase 2b, off by default),** **helper agents** a worker can ask for
  (Phase 2c; a `test` helper's failed checks are classified against the base commit, 028), **evals** on frozen tasks (Phase 3) and the **learning loop** on spare quota
  (Phase 5a).

**Next:** the [phased follow-up plan](docs/superpowers/followups/README.md). Phase 0 is
yours: prove v1.0.0 and every shipped phase live. Then Phase 4 (better reviews and builders,
with parallel plan execution, 013), the rest of Phase 5 (the learning loop), Phase 6
(security and tools, with the tool gateway, 012) and Phase 7 (salvage and leftovers). Their
plans are in [docs/superpowers/plans/](docs/superpowers/plans/README.md).

- **015 shipped** the Harness rules that cut correction rounds into composed agents
  ([HOW-IT-WORKS §5q](HOW-IT-WORKS.md#5q-what-a-composed-agent-is-held-to-the-harness-port)).
- **015 and 016,** from the Harness cleanup (#28), now in Phases 4 and 7:
  [port the useful Harness prompts and agent roles](docs/superpowers/followups/README.md#015--port-the-useful-harness-prompts-and-agent-roles)
  and [what the cleanup removed that Switchboard can still use](docs/superpowers/followups/README.md#016--harness-salvage-the-rest).
- The platform's own draft plans for several follow-ups are in the
  [follow-up plans index](docs/superpowers/plans/followups/README.md), unreviewed.

## Quick start: run locally

These steps run the whole app on a laptop in **laptop mode**: agents run as you, with no
separate OS users. They condense
[switchboard/README.md, "Run it locally"](switchboard/README.md#run-it-locally) and the
[laptop-mode appendix](switchboard/deploy/README.md#appendix-laptop-mode). Run every
`switchboard` command from the `switchboard/` directory.

**1. Install the prerequisites:**

- Python 3.13 and [uv](https://docs.astral.sh/uv/)
- Node.js 22.12 or later (only to build the dashboard)
- git 2.38 or later (needed for deliveries)
- the `claude` CLI, and `codex` too if you want Codex workers or reviews
- the GitHub CLI `gh`
- Tailscale (the dashboard accepts requests only through `tailscale serve`)

**2. Install and configure:**

```bash
cd switchboard
uv sync
cp -r config.example ~/switchboard-config   # then edit the three files
```

In `~/switchboard-config/switchboard.yaml`:

- Remove `bind_socket`, `worker_user` and `worker_cli`. The daemon then listens on
  `bind_host:bind_port` (127.0.0.1:8700).
- Set `db_path` and `worktree_root` to local directories.
- Set `tailscale_login` to your Tailscale login.

Then set the account paths in `accounts.yaml` to local directories. `repos.yaml` can stay
`repos: []`, because `repo add` fills it. The three files are described in
[switchboard/README.md, "Run it locally"](switchboard/README.md#run-it-locally).

**3. Build the dashboard:**

```bash
cd web-ui && pnpm install --frozen-lockfile && pnpm run build && cd ..
```

**4. Sign in.** The daemon does not need to be running for these steps:

```bash
uv run switchboard github login --config ~/switchboard-config     # the daemon's own gh login
uv run switchboard account login claude-a --config ~/switchboard-config   # each alias in accounts.yaml
uv run switchboard repo add owner/name --config ~/switchboard-config      # clone and register a repo
uv run switchboard linear login --config ~/switchboard-config     # optional: Linear intake (M4L)
```

**5. Check the setup:**

```bash
uv run switchboard doctor --config ~/switchboard-config
```

Every line is PASS, WARN or FAIL, and each problem comes with a fix. Some laptop-mode
lines FAIL by design. For example, `codex read isolation` fails because Codex on a laptop
runs as you. `--canary` also proves the home-directory read block, using one real model
turn.

**6. Start the daemon and open the dashboard:**

```bash
uv run switchboard serve --config ~/switchboard-config
tailscale serve --bg 8700     # in another terminal
```

Open `https://<laptop>.<tailnet>.ts.net/app/`. A plain `localhost:8700` tab gets 403,
because only Tailscale adds the login header. To work on the UI with hot reload, see
[switchboard/README.md, "Run it locally"](switchboard/README.md#run-it-locally)
(`VITE_DEV_LOGIN=... pnpm run dev`).

**7. Telegram (optional).** Create a bot with @BotFather, send it a message from your
private chat with it, and put your chat id in `telegram_chat_id`. Then put the token in
`SWITCHBOARD_TELEGRAM_TOKEN`, or in a `chmod 600` file named by `telegram_token_file`
(the safer choice on a laptop). Without `telegram_chat_id`, Telegram is off, and so is the
orchestrator unless you set `orchestrator_enabled: true`. You then talk to the
orchestrator on the dashboard's Chat page. Details:
[switchboard/README.md, "Telegram"](switchboard/README.md#telegram).

**8. Make a repo deliverable.** A delivery needs a `validation:` block (the commands to
run) on the repo in `repos.yaml`. Linear intake also needs a `linear_team`. See
[deploy step 6, "Delivery repos"](switchboard/deploy/README.md#delivery-repos-m4) and
[step 6c](switchboard/deploy/README.md#6c-linear-m4l-optional).

The full command list is in
[switchboard/README.md, "Command line"](switchboard/README.md#command-line), or run
`uv run switchboard --help`.

## Deploy to a server

The target is a Debian or Ubuntu box with systemd and Tailscale.
[switchboard/deploy/README.md](switchboard/deploy/README.md) is the complete, step-by-step
guide. In short:

1. **Packages:** git, bubblewrap, socat, nftables, uv, Node (build only), the pinned
   Codex CLI and `gh`.
2. **Users:** the daemon runs as `switchboard`. Claude agents run as `sbworker` and Codex
   agents as `sbcodex`, sharing only the group `sbwork`. Agents cannot read the database,
   the API socket, the GitHub login or the Linear key. The egress proxies run as `sbproxy`
   (M4S).
3. **Application:** clone to `/opt/switchboard/app`, run `uv sync --frozen --no-dev`,
   copy the Claude CLI out of the SDK and build the dashboard.
4. **Wrappers and sudoers:** install them **before you start or upgrade the daemon**. An
   old sudoers file makes Codex reviews fail. Always run `visudo -cf` first. Since M4S
   this includes the root launcher `sb-netns-exec`, `egress-setup`, `egress-probe` and
   three systemd unit templates.
5. **Accounts, GitHub, repos and Linear:** run `account login`, `github login`,
   `repo add` and `linear login` as the daemon user, plus the root `chattr +i` steps that
   `repo add` prints.
6. **Configuration:** files in `/etc/switchboard` (root-owned) and the Telegram token in
   `/etc/switchboard/env`.
7. **systemd:** install `deploy/switchboard.service` and run
   `systemctl enable --now switchboard`.
8. **Access through Tailscale only:** `tailscale serve` to the Unix socket, never Funnel.
   Every request must carry your Tailscale login.
9. **Egress (M4S):** `switchboard egress render` as the daemon user, then `sudo
   /usr/local/libexec/switchboard/egress-setup`, then load the nftables backstop
   ([step 6d](switchboard/deploy/README.md#6d-egress-m4s)).
10. **Verify:** `switchboard doctor` as root, then the
   [verification checklist](switchboard/deploy/README.md#11-verification-checklist).

**Upgrading:** follow ["Updating"](switchboard/deploy/README.md#updating) and the
section for each milestone you cross
([M4](switchboard/deploy/README.md#upgrading-to-m4),
[M4L](switchboard/deploy/README.md#upgrading-to-m4l),
[M4b](switchboard/deploy/README.md#upgrading-to-m4b),
[M4S](switchboard/deploy/README.md#upgrading-to-m4s),
[M5](switchboard/deploy/README.md#upgrading-to-m5),
[v1.1](switchboard/deploy/README.md#upgrading-to-v11)). The database migrates itself. M4S
needs root steps in a fixed order (a database backup first, then a new user, the units,
sudoers, `egress-setup`, the nftables backstop last); a rollback needs that backup. M5
needs only the new code and environment, then `switchboard backup` **before** the
restart (an M4R build refuses the schema-10 database, so a rollback needs that backup).
v1.1 adds migrations 11 to 20 (permission grants, the PR watcher, GitHub issues, helper
agents, the learning loop and more), changes `sudoers` and `sb-netns-exec`, and builds the
dashboard with pnpm: run `corepack enable` once, reinstall those two files, and back up
before the restart again, because a v1.0.0 build refuses the schema-19 database.

## How it works

```text
 Telegram / dashboard chat ─┐                  Linear issue (label "switchboard")
   "deliver: ..."           │                   polled every 60 s, fenced as untrusted
                            ▼                                    │
                     orchestrator agent ──► Core (SQLite, the only writer) ◄──┘
                                              │
   plan ──► PLAN GATE (you: approve / change / edit / cancel)
                                              │
   build (Claude, own worktree, branch sb/<task>)
     ──► freeze a clean candidate (base + head SHA)
     ──► validate: the repo's commands in a sandbox, results measured by Core
     ──► review: a second agent (Codex by default), read-only, other account
            │ corrections_required / failed checks: back to build (cap 5, then you decide)
            ▼ approved
   publish: Core pushes sb/<task> (never forced) and opens EXACTLY ONE PR
     ──► "PR opened" on Telegram; Linear gets a comment and moves to "In Review"
```

Telegram receives only what needs you: the plan gate, failures, agent-config questions,
escalated questions and "PR opened". Validation results and review rounds appear on the
dashboard.

**Stack review (M4b)** is a second workflow on the same engine and is read-only on
GitHub. Paste PR links, bottom of the stack first. Switchboard snapshots the stack and
checks the order. It reviews each PR against the PR below it and then the whole stack.
You get findings per PR and across the stack, a "stale" badge when a PR moves, and a
Markdown export. It never pushes, comments, approves or merges.

More detail:

- **[HOW-IT-WORKS.md](HOW-IT-WORKS.md): the full explanation of the platform**
- [Deliveries](switchboard/README.md#deliveries-m4)
- [Linear intake](switchboard/README.md#linear-intake-m4l)
- [Stack review](switchboard/README.md#stack-review-m4b)
- [Security and the Rule of Two](switchboard/README.md#security)

## Documentation map

All links are relative to the repository root.

| document | what it covers | for |
| --- | --- | --- |
| [switchboard/README.md](switchboard/README.md) | Full product reference: components, runtimes, personas, accounts, deliveries, Linear, stack review, Telegram, dashboard, CLI, tests | operators, developers |
| [switchboard/deploy/README.md](switchboard/deploy/README.md) | Server install step by step, isolation model, upgrades per milestone, live checklists, laptop-mode appendix | whoever deploys |
| [switchboard/config.example/](switchboard/config.example/) | Commented examples of `switchboard.yaml`, `accounts.yaml` and `repos.yaml` | setup |
| [switchboard/web-ui/package.json](switchboard/web-ui/package.json) | Dashboard scripts: build, tests, browser E2E | UI developers |
| [HOW-IT-WORKS.md](HOW-IT-WORKS.md) | Detailed walk-through: every step of a delivery, the safety model, stall recovery, the engine and its executors, what each milestone built | anyone new |
| [Design spec](docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md) | The original goal, requirements, architecture and "As built" notes for M1–M3a | anyone new |
| [Roadmap](docs/superpowers/specs/2026-10-01-switchboard-roadmap.md) | Milestones M2b–M5, ownership model and "As built" summaries; it overrides the design spec where they differ | planning |
| Milestone designs: [M4](docs/superpowers/specs/2026-10-04-switchboard-m4-delivery-design.md), [M4L](docs/superpowers/specs/2026-10-04-switchboard-m4l-linear-intake-design.md), [M4b](docs/superpowers/specs/2026-10-04-switchboard-m4b-stack-review-design.md), [M4S](docs/superpowers/specs/2026-10-05-switchboard-m4s-security-design.md), [M4R](docs/superpowers/specs/2026-10-05-switchboard-m4r-stall-recovery-design.md), [M5](docs/superpowers/specs/2026-10-04-switchboard-m5-langgraph-design.md), [dashboard chat UI](docs/superpowers/specs/2026-10-07-switchboard-dashboard-chat-ui-design.md) | Detailed designs, including the decisions made during unattended runs | reviewers |
| [Plans index](docs/superpowers/plans/README.md) | Every milestone plan and its **execution record** (what was built, decisions, open items) | developers |
| [Delivery ledger](docs/superpowers/ledger.md) | Estimated time compared with actual time per milestone, and lessons learned | planning |
| [Follow-ups](docs/superpowers/followups/README.md) | The phased roadmap after the first release, one section per item, with a status | operator |
| [Follow-up plans](docs/superpowers/plans/followups/README.md) | Draft plans and delivery plans the platform wrote for the follow-ups (unreviewed) | operator, planning |
| [Release notes](docs/superpowers/releases/) | The notes for each release ([v1.0.0](docs/superpowers/releases/v1.0.0.md), [v1.1.0](docs/superpowers/releases/v1.1.0.md)) | operator |
| [Research radar](docs/superpowers/research/README.md) | How to track what the wider agent ecosystem adopts; prompt and report template | operator, agents |
| [AGENTS.md](AGENTS.md) | Rules for coding agents in this repo (E2E-first testing, parallel execution of milestone builds) | agents |

Plans and execution records per milestone:

| milestone | plan | execution record |
| --- | --- | --- |
| M1 core | [plan](docs/superpowers/plans/2026-09-30-switchboard-m1-core.md) | [record](docs/superpowers/plans/2026-09-30-switchboard-m1-core-execution.md) |
| M2 Telegram + orchestrator | [plan](docs/superpowers/plans/2026-09-30-switchboard-m2-telegram-orchestrator.md) | [record](docs/superpowers/plans/2026-09-30-switchboard-m2-telegram-orchestrator-execution.md) |
| M2b dashboard | [plan](docs/superpowers/plans/2026-10-01-switchboard-m2b-dashboard.md) | [record](docs/superpowers/plans/2026-10-01-switchboard-m2b-dashboard-execution.md) |
| M3a runtimes | [plan](docs/superpowers/plans/2026-10-01-switchboard-m3a-runtime-foundation.md) | [record](docs/superpowers/plans/2026-10-01-switchboard-m3a-runtime-foundation-execution.md) |
| M3b personas | [plan](docs/superpowers/plans/2026-10-02-switchboard-m3b-personas.md) | [record](docs/superpowers/plans/2026-10-02-switchboard-m3b-personas-execution.md) |
| M3c accounts and repos | [plan](docs/superpowers/plans/2026-10-02-switchboard-m3c-accounts-repos.md) | [record](docs/superpowers/plans/2026-10-02-switchboard-m3c-accounts-repos-execution.md) |
| M4 delivery | [plan](docs/superpowers/plans/2026-10-04-switchboard-m4-delivery.md) | [record](docs/superpowers/plans/2026-10-04-switchboard-m4-delivery-execution.md) |
| M4L Linear intake | [plan](docs/superpowers/plans/2026-10-04-switchboard-m4l-linear-intake.md) | [record](docs/superpowers/plans/2026-10-04-switchboard-m4l-linear-intake-execution.md) |
| M4b stack review | [plan](docs/superpowers/plans/2026-10-04-switchboard-m4b-stack-review.md) | [record](docs/superpowers/plans/2026-10-04-switchboard-m4b-stack-review-execution.md) |
| M4S security hardening | [plan](docs/superpowers/plans/2026-10-05-switchboard-m4s-security.md) | [record](docs/superpowers/plans/2026-10-05-switchboard-m4s-security-execution.md) |
| M4R stall recovery | [plan](docs/superpowers/plans/2026-10-05-switchboard-m4r-stall-recovery.md) | [record](docs/superpowers/plans/2026-10-05-switchboard-m4r-stall-recovery-execution.md) |
| M5 LangGraph executor | [plan](docs/superpowers/plans/2026-10-04-switchboard-m5-langgraph.md) | [record](docs/superpowers/plans/2026-10-04-switchboard-m5-langgraph-execution.md) |

## Development

**Tests** (from `switchboard/`):

```bash
uv run pytest -q           # unit and end-to-end tests
uv run ruff check .
SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest -q tests/e2e   # rewrite E2E artifacts after an intended change
```

- The E2E scenarios in `switchboard/tests/e2e/` drive the real app on a throwaway state
  directory. Fakes stand in only at the edges: a bare git repo instead of GitHub, a fake
  `gh`, a fake Linear server, and scripted agents.
- Each scenario compares against a deterministic artifact in
  `switchboard/tests/e2e/artifacts/*.e2e.json`.
- Live tests against real Claude or Codex are opt-in (`-m live`). See
  [switchboard/README.md, "Tests"](switchboard/README.md#tests).

**Dashboard** (from `switchboard/web-ui/`):

```bash
pnpm run check                    # tsc --noEmit and vitest run
pnpm run build
pnpm exec playwright install chromium  # once
pnpm run e2e                      # browser flow against the real daemon; also e2e:m4, e2e:m4l, e2e:m4b
```

After an API change, run `uv run switchboard openapi --out web-ui/openapi.json` and then
`pnpm run gen:api` in `web-ui/`.

**Testing rules** ([AGENTS.md](AGENTS.md)):

- Prefer E2E tests as the main testing tool.
- Do not write unit tests after the code.
- Every E2E run leaves a repeatable artifact.
- If you must test a part in isolation, first list how it could fail, then write the code.

**How milestones are built:**

1. A spec (design) in `docs/superpowers/specs/`.
2. A plan of numbered tasks in `docs/superpowers/plans/`, run in parallel waves by agents
   in separate worktrees, with security reviews between waves.
3. An execution record next to the plan: what was built, the decisions made and the open
   items.
4. A PR per milestone, often stacked on the previous one. The README, the deploy guide and
   the roadmap's "As built" section are updated in the same PR. `switchboard/tests/test_docs_*.py`
   checks that the docs mention what the code does.

## Repository layout

```text
.
├── switchboard/              Switchboard
│   ├── src/switchboard/      core/, workflow/ (delivery + stack review), runtimes/,
│   │                         orchestrator/, channels/ (Telegram), linear/, web/, CLI
│   ├── web-ui/               React + Vite dashboard (PWA)
│   ├── tests/                unit tests, e2e/ scenarios + artifacts, fakes/, live/
│   ├── deploy/               systemd unit, sudoers, worker wrappers, sandbox profile
│   └── config.example/       switchboard.yaml, accounts.yaml, repos.yaml
├── docs/superpowers/
│   ├── specs/                design spec, roadmap, milestone designs
│   ├── plans/                milestone plans and execution records; followups/ holds the follow-up plans
│   ├── followups/            the phased roadmap after the first release (one README)
│   ├── research/             research radar: prompt and report template
│   ├── releases/             release notes per version
│   ├── reference/            kept Harness prompts, roles and docs (follow-ups 015, 016)
│   └── ledger.md             estimated vs actual time per milestone
├── .claude/skills/           delivery-ledger: how milestone work is planned and reported
├── CHANGELOG.md              what is in each release
├── HOW-IT-WORKS.md           detailed walk-through of the platform
├── README.md                 this file
└── AGENTS.md                 agent rules for this repo
```

## Status and safety notes

- **Not deployed live yet.** Every milestone is built and green in its E2E suite, but none
  has run on the real server or against real GitHub or Linear. The deploy guide has a live
  checklist for [M4, M4L, M4b, M4S, M4R and M5](switchboard/deploy/README.md#11-verification-checklist),
  and each execution record lists what is still unverified.
- **Agents can run arbitrary code** (tests run repo code). On a server this is contained:
  separate OS users, the Claude Code sandbox, per-role network namespaces whose only exit
  is an allowlisting proxy (M4S), a 0700 state directory and a 0600 API socket.
  `switchboard doctor` checks all of it, including a Rule-of-Two line.
- **Laptop mode is weaker.** Agents run as you. Home read confinement covers Claude's
  sandboxed Bash only, best effort, and so does egress (no namespaces on a laptop:
  doctor's `egress` line says what holds). On macOS, validation runs under
  `sandbox-exec`, also best effort, and that live check has not been run on a Mac yet. Use
  a server for real isolation.
- **Yolo mode and "Always allow" are opt-in** and lift only the permission question, inside
  the sandbox; doctor WARNs while one is on. Neither has had a live security review yet
  ([Yolo mode](switchboard/README.md#yolo-mode)).
- **Full-access mode is on by default on a macOS laptop** and lifts the sandbox itself: a
  full-access agent runs as you, with your SSH agent, gh login and credentials, and could
  push outside Core. Doctor WARNs per repo; `full_access: false` turns it off
  ([Full-access mode](switchboard/README.md#full-access-mode)).
- **Access is through Tailscale only.** There is no other login, and Funnel must never be
  used.
- Question text, including code excerpts, passes through Telegram's servers. This is an
  accepted trade-off.
