# How Switchboard works

This is the long version of the [README](README.md)'s "How it works": what the platform does, how its pieces fit, what happens at each step of a delivery, how it stays safe and alive, and what was built in each milestone. Commands, setup and configuration live in [switchboard/README.md](switchboard/README.md) and [switchboard/deploy/README.md](switchboard/deploy/README.md). Every milestone's design, plan and execution record are linked [at the end](#further-reading).

## Contents

1. [What Switchboard is](#1-what-switchboard-is)
2. [The pieces](#2-the-pieces)
3. [A delivery, step by step](#3-a-delivery-step-by-step)
4. [Stack review](#4-stack-review)
   - [4a. The PR watcher](#4a-the-pr-watcher)
5. [Questions, gates and the orchestrator](#5-questions-gates-and-the-orchestrator)
   - [5a. Helpers](#5a-helpers)
6. [Safety: the Rule of Two](#6-safety-the-rule-of-two)
7. [Staying alive: stalls, caps and hooks](#7-staying-alive-stalls-caps-and-hooks)
8. [The engine and its two executors](#8-the-engine-and-its-two-executors)
9. [Accounts, personas and runtimes](#9-accounts-personas-and-runtimes)
10. [Where state lives](#10-where-state-lives)
11. [What you use: Telegram, dashboard, CLI, doctor](#11-what-you-use-telegram-dashboard-cli-doctor)
12. [What has been built](#12-what-has-been-built)
13. [Limits and what comes next](#13-limits-and-what-comes-next)
14. [Further reading](#further-reading)

---

## 1. What Switchboard is

Switchboard runs Claude and Codex coding agents for one operator, from a phone. You describe work in Telegram, the web dashboard or a Linear issue. Switchboard plans it, waits for your approval and builds it in an isolated git worktree. Then it runs the repo's checks in a sandbox, has a second agent review the result and opens **exactly one** pull request. You merge it.

Three ideas carry the whole design:

- **Core decides; agents only propose.** A plain-Python Core with no LLM owns every piece of state in one SQLite file. Agents write files and answer in text. Core checks those outputs and records what happened, so an agent's claim that it "ran the tests" counts for nothing until Core has measured the result itself.
- **You stay in control at the points that matter.** Every plan waits for you. So does any change to agent or CI configuration, anything that looks like a leaked secret, and every second stall. All other questions are routine, and only those may be answered by the orchestrator.
- **No role can be turned against you.** Under the Rule of Two, no agent holds untrusted input, sensitive access and a way out at the same time (section 6).

---

## 2. The pieces

```text
   you (phone)
   ├── Telegram bot ───────────────┐   long polling; buttons for every question
   ├── dashboard (React PWA) ──────┤   inbox, runs, chat, settings; via tailscale serve
   └── Linear issue (label) ───────┤   polled every 60 s; text fenced as untrusted
                                   ▼
                    ┌──────────── daemon (one process, asyncio) ─────────────┐
                    │  orchestrator brain ── closed tool list, fresh sessions │
                    │        │ asks                                           │
                    │        ▼                                                │
                    │  CORE (SQLite, the only writer, event log)              │
                    │        │                                                │
                    │  workflow engine ── executor: python | langgraph (M5)   │
                    │        │ starts runs                                    │
                    │  runtimes: Claude (agent SDK) · Codex (app-server)      │
                    │  heartbeat · caps · hooks · capacity · accounts         │
                    └────────┼────────────────────────────────────────────────┘
                             ▼
      per-task git worktree (branch sb/<task>) · read-only review checkout
      worker OS users (sbworker, sbcodex) · per-role network namespace + proxy
                             ▼
                 GitHub: Core alone pushes and opens the PR (gh)
```

| piece | what it does | where |
| --- | --- | --- |
| **Core** | Owns tasks, runs, steps, questions, accounts and PR receipts in SQLite. Every change goes through one writer on the event loop, and is appended to the event log. | `switchboard/src/switchboard/core/` |
| **Workflow engine** | Turns "deliver this" into steps: plan, gate, build, validate, review, publish. It decides each next step from Core's records alone. | `workflow/engine.py`, `workflow/` |
| **Executors** | The *python* executor (the default) runs the engine's state machine directly. The opt-in *LangGraph* executor (M5) runs the same steps as a saved graph. | `workflow/executors.py`, `workflow/graph/` |
| **Runtimes** | Start and steer agents: Claude through the Claude Agent SDK, Codex through its app-server protocol. Each run gets a fixed tool profile, its own sandbox and its own account. | `runtimes/` |
| **Orchestrator** | One agent you can talk to. It drafts tasks, answers *routine* questions and escalates everything else to you. It uses a closed list of tools and never edits code. | `orchestrator/` |
| **Channels** | Telegram (bot with buttons) and the dashboard (an installable PWA, served only through `tailscale serve`). | `channels/`, `web/`, `web-ui/` |
| **Intake** | Linear issues with the `switchboard` label become deliveries. Switchboard writes back to the issue: comments and state changes that only ever move forward. | `linear/` |
| **Security** | Egress proxy and namespaces, MCP pins, tool profiles, the exfiltration scan, the git hardening and the Rule-of-Two evaluator. | `egress/`, `security/`, `deploy/` |
| **Doctor** | `switchboard doctor` checks the whole install and prints PASS / WARN / FAIL lines, each with its fix. | `doctor.py` |

**Two install modes.**
- **Server mode** is the real one. A `switchboard` daemon user runs the daemon. Agents run as `sbworker` (Claude) and `sbcodex` (Codex) through root-owned launchers. Each role gets a network namespace.
- **Laptop mode** runs everything as you, for trying it out. Isolation there is best effort, and doctor says so.

---

## 3. A delivery, step by step

A *delivery* is the main workflow: a task turned into one reviewed PR. These are its steps, what each one checks, and what you see.

**1. Intake.** The work arrives in one of three ways:
- You write "deliver: add retries to the uploader" in Telegram or the dashboard chat, and the orchestrator drafts it.
- You press **New task** on the dashboard.
- A teammate labels a Linear issue `switchboard`.

Linear text is wrapped in data fences. Agents read it as data, never as instructions, and Switchboard never follows a URL from it.

**2. Admission.** Before a delivery can start, Core checks that:
- the repo is configured;
- an account has capacity for each role;
- the repo's settings are valid.

It also picks the executor (python unless you turned LangGraph on) and **pins** it for this workflow's whole life. A task that can't start yet waits in the queue, and the dashboard says why.

**3. Plan.** The **Planner** persona reads the repo in a read-only role and writes a plan with acceptance criteria. Core accepts the plan only once the file exists and has the right shape.

**4. Plan gate (you).** Telegram shows the plan with four buttons:
- **Approve**
- **Change** (send it back with a note)
- **Edit** (on the dashboard)
- **Cancel**

No code is written before you approve.

**5. Build.** The **Builder** (Claude by default) works in its own worktree on branch `sb/<task>`. Several things watch it while it works:
- **Hooks:** workspace hooks you configured run around it, such as `after_create` and `before_run`.
- **Heartbeat:** watches it for stalls (section 7).
- **Caps:** count its time, tokens and cost.
- **Questions:** any question it raises reaches you, or the orchestrator if it's routine.

**6. Freeze.** When the builder says it's done, Core freezes a **candidate**: the base commit and head commit, re-verified object by object. If the candidate changes agent or CI configuration (`.claude/`, `AGENTS.md`, `.mcp.json`, `.github/`…), it waits for your **Allow** before going further.

**7. Validate.** Core runs the repo's own check commands (tests, lint) in a sandbox:
- **Offline:** the sandbox has no network access.
- **Sandboxed user:** on a server it runs as the worker user through `check-worker`.
- **Measured by Core:** the exit codes and logs are captured by Core, never reported by the agent.

**8. Review.** A second agent, the **Reviewer** (Codex by default), reviews the frozen candidate:
- in its own read-only checkout;
- in a different session, on a different account from the builder.

Its verdict counts only if it names the exact commit, base and evidence it reviewed.

**9. Corrections.** If the reviewer asks for changes or checks fail, the work goes back to the builder. Up to 5 correction cycles are allowed; after that, you decide.

**10. Publish.** Core alone publishes, recording each act in a journal before doing it:
- **Exfiltration scan:** it scans every new commit and the rendered PR title and body for secrets and data leaks. Any finding stops publication and asks you.
- **`before_publish` hooks:** they run next.
- **Push:** Core pushes `sb/<task>`, never with force.
- **Exactly one PR:** Core opens the PR. A crash or retry finds the journal entry and adopts the existing push or PR instead of making another.

**11. Notify and merge.** You get "PR opened" on Telegram. A Linear-sourced task gets a comment, and the issue moves to In Review. **You merge**; Switchboard never does.

Telegram only interrupts you for things that need you: the plan gate, failures, configuration and leak questions, escalated questions, stalls and caps, and "PR opened". Everything else shows on the dashboard.

---

## 4. Stack review

A **stack review** is a second, read-only workflow on the same engine.

1. You paste links to a stack of GitHub PRs, bottom first.
2. Switchboard takes a snapshot of the stack, checks its order, and reviews each PR against the PR below it, then the stack as a whole.
3. You get findings per PR and across the stack, plus a Markdown export. If a PR moves after the snapshot, it gets a "stale" badge.

A stack review never pushes, comments, approves or merges.

---

## 4a. The PR watcher

Switchboard opens one PR per delivery. The **PR watcher** keeps following it, and any other PR you name, until it is merged, closed or stopped. Code does the polling; no model is involved.

**What is watched.** Every delivery PR is watched as soon as it is published (`pr_watch.auto_watch_deliveries`). You can also watch any PR by hand: `switchboard pr watch <url or owner/repo#12>`, `/watch` on Telegram, or the `watch_pr` tool in the orchestrator chat.

**How it polls.**
- Every 5 minutes (`poll_seconds`), through a read-only `gh` allowlist. All pages of comments, reviews and checks are read.
- An error is a visible state on the watch line, never "nothing new". Errors back off 5, 10, 20, then 40 minutes, and the watch **parks** after 5 in a row; `rewatch` wakes it.
- A GitHub rate limit waits for its reset and does not count as an error.
- **Checks:** if no checks have appeared after a 10-minute grace, the state is "no CI", never "passed". A check that starts later still changes the state.

**When it stops.** On merge, on close, when you stop it, or after 14 days (`deadline_days`).

**What you hear.** One notice per condition, at most once: new review comments, failed checks, checks passed, no CI, a parked watch, a merge or close, the 14-day stop. The dedupe is a table keyed by watch and condition, so a restart repeats nothing. Notices carry Core's own text (the agent-written title, counts, short SHAs, check names); comment bodies never reach them. Buttons on Telegram and the dashboard:

| Button | What it does |
| --- | --- |
| **Send to builder** | starts a fix delivery with the review comments (see below) |
| **Ignore** | marks the comments as seen |
| **Stop watching** / **Re-watch** | ends or resumes the watch |
| **Start review** | on a delta re-review draft, starts the review |
| **Start delivery** | on a draft made by a merged docs PR, starts the build (merge-next, below) |

**Send to builder is a fix delivery on the PR's own branch.** It adopts the same PR, never opens a second one, and never force-pushes. If someone moved the branch while it was building, publication refuses and asks you. Its trusted base is the original delivery's base, and the hook guard flags hooks committed on the PR branch. A PR that was retargeted to another base is refused. Comment text reaches the builder only inside a fence.

**The judge is the only model call.** When commits land after a comment, a tool-less Haiku call (`judge_model`) rules each comment fixed, not fixed or unclear, from a diff capped at 200 lines. Calls run one at a time. The answer is bound to the PR head SHA: an answer for another head, with unknown ids or with bad JSON is discarded and logged. `fixed` is sticky. With no usable account the judge waits and writes nothing.

**Delta re-review** (new work on a watched PR that no comment explains) is **off by default** (`delta_enabled`). When on, it only creates a stack-review **draft**; you tap Start review.

**A merged docs-only PR drafts its unbuilt plans.** When a watched PR that changed only files under `docs/` merges, each plan it added with no execution record and no delivery referencing it becomes a draft build delivery, with a Start delivery button. Deliveries still start only from you (`merge_next_enabled`).

**Where to find it.**
- CLI: `switchboard pr watch | list | stop | rewatch | check`.
- Telegram: `/watch`, `/watches`.
- API and dashboard: `/api/pr-watches` and the PR watch list.
- Orchestrator tools: `watch_pr` and `pr_watch_status`.
- For your own sessions: paste the rule in [docs/superpowers/reference/pr-watch-rule.md](docs/superpowers/reference/pr-watch-rule.md) into your `CLAUDE.md`, so they stop writing polling loops.
- `switchboard audit pr-watchers` reads local session history, counts hand-written watcher loops, classifies their flaws and writes a redacted report under `docs/superpowers/research/reports/`.

**Settings** (`pr_watch:` in the config; code in `switchboard/src/switchboard/config.py`):

| Field | Default | Meaning |
| --- | --- | --- |
| `enabled` | true | the watcher runs |
| `auto_watch_deliveries` | true | watch each delivery PR when published |
| `poll_seconds` | 300 | poll interval (60 to 3600) |
| `backoff_minutes` | 5, 10, 20, 40 | wait after consecutive errors |
| `max_consecutive_errors` | 5 | errors before the watch parks |
| `checks_grace_minutes` | 10 | wait for checks to appear before "no CI" |
| `deadline_days` | 14 | hard stop for a watch |
| `body_cap_chars` | 4000 | cap on one stored comment body |
| `brief_cap_chars` | 30000 | cap on the fix delivery's brief |
| `judge_enabled` | true | run the judge |
| `judge_model` | `claude-haiku-5-5` | the judge's model |
| `judge_timeout_minutes` | 30 | give up on one judge call |
| `judge_diff_max_lines` | 200 | diff lines the judge sees |
| `delta_enabled` | false | delta re-review drafts |
| `delta_max_per_day` | 5 | cap on delta drafts per day |
| `delta_min_new_lines` | 20 | new lines before a delta counts |
| `delta_quiet_minutes` | 30 | quiet time after the last push |
| `delta_fix_margin_lines` | 12 | a commit this near a comment counts as its fix |
| `merge_next_enabled` | true | merged docs PR drafts its plans |

The code is in `switchboard/src/switchboard/prwatch/` (`gh_reads`, `store`, `poller`, `notices`, `actions`, `cli`, `fixup`, `judge`, `delta`, `merge_next`). Plan and record: [Phase 2a plan](docs/superpowers/plans/2026-10-13-switchboard-p2-pr-watcher.md), [execution record](docs/superpowers/plans/2026-10-13-switchboard-p2-execution.md).

---

## 5. Questions, gates and the orchestrator

**Questions are durable.** When an agent asks something, Core stores the question and the run waits for *that* question's answer. If you answer the wrong question or answer twice, nothing happens. Each question appears on Telegram with buttons and on the dashboard.

**Who answers.** Question kinds are fixed by Core:
- **Gates are yours alone:** the plan gate, agent and CI configuration, leak findings, and second stalls.
- **The orchestrator may answer only routine questions,** such as "which test file covers this?". Anything that changes scope, accepts risk or grants permission it must escalate to you.

**The orchestrator's sessions are kept apart** (M4S):
- **Your conversation** is one session that persists.
- **Each routine question** runs in a fresh session that never resumes. It sees only that question, fenced as data.
- **Other background wakes** (a run going idle, a task failing to start) also get fresh sessions.

So text from one agent can never steer the orchestrator into acting on another run, or reach your conversation unmarked. A test probe that tries exactly this attack now finds nothing.

---

## 5a. Helpers

A working agent can ask for a helper. The tool is called `request_agent`, and it takes a kind and a short brief. **Core decides, not the orchestrator and not the agent**: Core checks the rules below, starts the helper or says no, and tells the asking run what happened. A helper is its own small side task, linked to the task that asked.

**Who may ask.**
- Workers may: planner, builder and correction steps, and plain task runs.
- Reviewers never may. A reviewer has to judge the work on its own, so it gets no helpers, including when you start a review by hand yourself.
- A helper cannot ask for a helper. There is one level only.

**The kinds.**

| kind | what it is | how it starts |
| --- | --- | --- |
| `review` | an agent reads the parent's latest commit and reports problems | by itself, inside the limits |
| `research` | an agent reads the code and answers a question | by itself, inside the limits |
| `test` | Core runs the repo's own checks and reports pass or fail. **No model runs** and nothing is charged | by itself, inside the limits |
| `implement` | a separate piece of work that changes code | **only when you tap Start** |

- **Review, research and test helpers are read-only.** They have no editing tools, they cannot run any command that changes things, and they never push. They work in a read-only checkout (a separate copy of the code that they can look at but not change), so the parent's branch is never touched.
- **An implement helper becomes a proposal.** Core writes a draft (a task that is saved but not started) and shows you a proposal with Start and Dismiss, on Telegram and on Home's proposal card (the dashboard asks you to confirm Start). The orchestrator cannot start it, and telling the orchestrator "go ahead" in chat is not the tap. The asking run is told at once that it was proposed and carries on without waiting. If the asking run stops or fails while the proposal is still waiting, the draft is cancelled.

**The limits** (`helpers:` in the config; defaults shown):
- **Per task:** at most 3 requests ever (`max_per_task`; a proposal counts) and 1 open at a time (`max_open_per_task`). A further request is refused with a plain message saying the helper limit for the task is reached, and nothing starts.
- **Brief size:** a brief over the cap (`brief_cap_chars`, 4,000 characters) is refused, and the message tells the worker to shorten it and ask again.
- **Timeouts:** a review or research helper is stopped `timeout_minutes` (30 by default) after the request was made, and the asking run is told it timed out. A test helper's checks are not cut off at that moment: each check stops at its own per-command timeout, and the asking run is freed when the checks end. That time includes any time spent waiting for a free run slot. A request that cannot get a free slot within `wait_minutes` (10) is answered that there is no helper capacity now. Both clocks count from the time the request was stored, so **a timeout survives a restart**.
- A run slot is one of the limited places where an agent can run at the same time. A waiting parent is idle, so it lends both its run slot and its account to its own helper: even with a single account for that runtime, a review or research helper starts and the parent gets its result. The loan is for that parent's own helper only; no other task is helped by it.
- The whole feature can be turned off with `helpers.enabled: false`.

**Budgets.**
- A helper's spend and agent time (the minutes an agent is actually working) count toward the **parent task's** caps (time, tokens, cost), added to its own.
- The exception is an approved implement delivery: it is a delivery of its own, with its own caps.
- A parent already at or over a cap cannot ask for helpers. Core refuses the request at once instead of starting one and stopping it a moment later.

**What a helper sees and returns.**
- **It sees the latest commit** of the asking run's branch, and the result names the commit it saw. Uncommitted changes are invisible, so the tool tells the worker to commit first; with no commit yet, the request is refused with that advice. An `implement` proposal needs no commit.
- **What it sends back is data, not orders.** The result goes back to the asking run inside a fence (a labelled block that marks the text as untrusted data) and capped at 8,000 characters (`result_cap_chars`). The asking run's rules say fenced text is information only, so a helper cannot steer it. The parent's brief to the helper is fenced the same way. Your notices carry Core's own words and the task title, never the brief.

**Restarts and failures.**
- **On a restart:**
  - A request that had not started yet is refused as interrupted, and the asking run is told once, never twice. It may ask again.
  - A request waiting for a free slot keeps waiting and retrying until its wait limit.
  - A running review or research helper that has a saved session is resumed after the restart, and the asking run gets its real result.
  - A helper with no saved session ends as failed.
  - A running test helper is ended as interrupted.
- **A failure always answers the asking run.** Refused, no capacity, timed out, the helper failed, or the asking run itself stopped: in every case the asking run gets a reply in plain words, so nothing waits forever.

**Where you see helpers.**
- **Task page:** the helpers the task asked for, with their state, the commit they saw and (on a tap) the brief and result as plain text. A helper's own page says whose helper it is. The draft behind an `implement` proposal shows the usual Start delivery and Cancel task buttons there; the proposal's own Start and Dismiss are on Home's proposal card and on Telegram.
- **API:** `GET /api/tasks/{id}/helpers` (the list), `GET /api/helpers/{id}/text` (the brief and result, capped), and `POST /api/helpers/{id}/start` and `/dismiss` for proposals.
- **CLI:** `switchboard helpers [--task <id>]` prints one line per request. It never prints the brief or the result.
- **Home and the Tasks list:** helper side tasks do not crowd the lists. Home's "Moving" row leaves out helpers and drafts that wait on your Start (the Start decision already shows as a card), and the Tasks list tucks each helper under its parent with a "Helper" tag.

The code is in `switchboard/src/switchboard/helpers/` (`store`, `decide`, `start`, `test_kind`, `proposals`, `cli`). Plan: [Phase 2c plan](docs/superpowers/plans/2026-10-14-switchboard-p2c-helper-agents.md).

---

## 6. Safety: the Rule of Two

Agents read untrusted text: issues, PR descriptions, the repo itself. A prompt injection is only dangerous if the agent can also reach something valuable *and* get it out. So no role holds all three:

| | untrusted input | sensitive access | a way out |
| --- | --- | --- | --- |
| **Planner, Reviewer** | yes (issue, diff) | no (no secrets, read-only checkout) | only the model API |
| **Builder** | yes | the worktree only (no credentials in its environment) | the model API plus the repo's own `egress.hosts` |
| **Validation** | yes (candidate code) | none | **none** (offline) |
| **Orchestrator** | only fenced, in fresh sessions | your tasks | Telegram replies to you only |
| **Core** | reads everything as data | holds the tokens | pushes and posts **only after scans and gates** |

How each leg is enforced (M4S):
- **Network:**
  - On a server, each role runs in its own network namespace (`sb-ro` for read-only roles, `sb-b-<alias>` for a repo's builders). The only exit is an allowlisting CONNECT proxy with exact host names, so nothing is reachable unless listed.
  - An nft firewall backstops it, and a root launcher hides the host's `/run` sockets so DNS can't be used as a side channel.
  - Validation never has a network.
- **Tools:** fixed tool profiles with no web tools. The Codex connectors, plugins, browser, computer use and memories are turned off.
- **MCP servers** are pinned by hash on the default branch. A server that isn't pinned fails the run.
- **Repo instructions** (`CLAUDE.md`, `AGENTS.md`, skills) are read as data from a trusted commit, never from the agent's own checkout.
- **Credentials:** GitHub and Linear tokens never reach a worker. Model credentials are scrubbed from worker environments.
- **Leaving the machine:** everything that could leave is scanned first, decoded forms included: commits, PR text, Linear updates, exports and Telegram notices.
- **Git hardening:**
  - the daemon's git config is pinned;
  - objects are re-hashed;
  - submodules are ignored;
  - on a laptop, a guard refuses to run git after a build changed `.git/config`. That includes the heartbeat's own git probe since PR #24.
- **Checked continuously:** `switchboard doctor` runs a Rule-of-Two evaluator per role, and so do the tests.
- **Yolo mode (opt-in, per repo):** with `yolo: true` in `repos.yaml`, Claude runs of that repo run every Bash command without asking. The sandbox, egress allowlist, credential scrub and every operator gate still hold, and web tools stay off. Edits outside the worktree and changed skills still ask. Codex still asks, because its approvals run outside its sandbox. The orchestrator is never in yolo. Narrower **permission grants** follow the same rules: repo × roles × request kinds, with an optional expiry, decided by Core before a question is raised and audited per call. The orchestrator can only propose one; your tap creates it. Doctor WARNs for each yolo repo and grant.

Known, accepted risks (domain fronting, CI running builder code before you merge, and the rest) are listed with their mitigations in the [deploy README](switchboard/deploy/README.md) and the M4S spec.

---

## 7. Staying alive: stalls, caps and hooks

Agents hang, loop or go quiet. M4R makes Switchboard notice and recover (with you deciding the second time).

**Heartbeat.** Core watches each run and recognises six causes of a stall:
- **silent:** no output for too long;
- **hung tool:** a tool call that never returns;
- **long command:** a command running past its limit;
- **tool loop:** the same calls over and over;
- **no progress:** activity, but the worktree isn't changing;
- **session gone:** the agent's session disappeared.

It uses the runtimes' own signals, a process probe and a git fingerprint of the worktree.

**Stall policy:**
- **First stall:** Switchboard restarts the step automatically, once, from a checkpoint in a fresh session.
- **Second stall:** it asks you, with these buttons:
  - **Continue** (restart from the checkpoint)
  - **Take over** (you continue manually)
  - **Scrap**
  - **Stop** (the worktree is kept)
  - **Back to the queue**
  - **Continue on another account** (offered for manual runs)

**Caps.** Every task has caps on agent time, tokens and cost (defaults: 180 minutes, 20M tokens, $60). Reaching a cap **asks**: "Extend by 50% and continue", Take over, or stop. Nothing stops silently.

**Hooks.** You can run your own scripts at fixed points:
- **Workspace hooks:** `after_create`, `before_run`, `after_run`, `before_publish`. They run in the task's worktree through `check-worker` hook mode, offline.
- **Event hooks:** stalled, capped, delivered, failed. Root-owned scripts that get a JSON payload on stdin.

Each hook is fatal or non-fatal according to a policy table.

**Parallel builders on one repo.** Worktrees isolate files only, so Core hands hooks, checks and agents per-delivery names (`SB_RUN_SLUG`, `SB_DB_NAME`, `COMPOSE_PROJECT_NAME`) and a leased block of ten ports (`SB_PORT_BASE`). A hook that creates a database or a compose stack from them, and removes it in `before_remove`, keeps two deliveries apart; `workspace.copy` brings in files such as `.env.test`, and `concurrency: serial` is the escape hatch for a resource that can't be split. Doctor warns on secrets in the copy list, hard-coded ports and a missing teardown. Recipes: the [isolation cookbook](docs/superpowers/reference/isolation-cookbook.md).

**The hook guard.** **Agents can't register hooks.** Before any session starts, the guard compares these files in the worktree with the base branch:
- the hook files and settings keys;
- anything under `.claude/{skills,agents,commands}`.

A difference refuses the start and asks you, and **Restore** puts the base version back.

The dashboard's **Health** card shows a task's heartbeat, its caps and its hook runs.

---

## 8. The engine and its two executors

The **engine** knows every workflow's recipe and asks Core one question over and over: *given what's recorded, what's the next action?* That's `decide`. It then performs the action under the workflow's lock (`perform`). An *executor* is what drives that loop.

**The python executor** (the default since M4) is a plain state machine. On every *kick* (a run ended, you answered, a timer fired), it decides and performs until it has to wait.

**The LangGraph executor** (M5, opt-in) drives the same decide and perform calls through a LangGraph graph, saving its position after every step:

```text
 kick ──► executor ──► graph "deliver/1"
 (run ended,  │        plan ─► await_outcome ─► build ─► await_outcome ─► … ─► publish ─► finish
  an answer,  │               (pauses here; the save holds ids and position only)
  a timer)    └──► graph saves (graph-saves.sqlite: strict serializer, 0600, daemon-only)
```

- **Core still decides.** A graph node never acts on what its save says. It asks Core (`decide_for`) and acts (`perform`) under the workflow lock, exactly like the python executor. A save holds only ids and a position, so a tampered save can at worst cause a replay or a stall, never a wrong action.
- **Nodes:**
  - one *acting* node per phase of the recipe (plan, build, review, publish…);
  - **`await_outcome`**, which pauses until Core's state changes;
  - **`failure`**, **`finish`** and **`close`** (for a closed task).
- **Locks:**
  - At most one invocation of a workflow's graph runs at a time.
  - Each acting node takes the workflow lock itself (ruling X1). Between nodes, M4R's stall handler, the caps and the hook guard can still act, so nothing deadlocks.
  - A workflow waiting for a busy workspace runs no node and writes no save until the workspace is free (X2).
- **Crash recovery.** After a crash or restart, the graph resumes from its last save, and Core's records decide what really happened. Ten crash points (R1–R9 and R12) are tested: each one still ends with one run per step, one push, one PR and one notice.
- **Pinning and fallback:**
  - **Pinned for life:** a workflow keeps the executor and graph version it was admitted with, for example `langgraph · deliver/1`.
  - **Acceptance checks at every start:** the daemon checks LangGraph's version pins, licences, tracing (forced off, never phoning home), a self-test, and the graph saves file.
  - **Fallback:** if any check fails, new deliveries use python, and doctor says why.
  - **Manual move:** `switchboard workflow executor <wf> python` (run as the daemon user) moves a stuck workflow back to python.
- **Parity.** Every M4-era scenario (117 of them) was run under LangGraph and produced byte-identical records.
- **Backups.** `switchboard backup` copies the two databases, `publication/` and `repos.yaml` (0600, never into a worktree). A backup contains secrets, so it is kept accordingly. Restoring has its own steps (stop the daemon, move the live files and their `-wal`/`-shm` aside, copy both databases back): see `switchboard backup --help` and the deploy README's "Restoring from a backup (M5)".
- **What you see:** an executor chip and a graph panel on the task page (current node, what it's waiting on, recent saves), an executor section in Settings, and five doctor lines (`langgraph`, `langgraph tracing`, `graph saves`, `executor`, `graph threads`).

**Why this matters.** For today's workflows, LangGraph changes how a delivery is driven and observed, not what it does. It makes workflows durable and visible step by step, and it makes new workflow shapes cheap to add: branching, extra review loops, parallel steps. Later work builds on this, for example running a plan's tasks in parallel waves (follow-up 013).

---

## 9. Accounts, personas and runtimes

- **Accounts (M3c):** several Claude and Codex logins, each with a concurrency limit, a health check and cooldowns when it hits a usage limit.
  - **Capacity** decides which account a run gets. The builder and the reviewer never share one.
  - **"Retry on another account"** moves stuck work.
- **Personas (M3b):** editable worker profiles (Planner, Builder, Reviewer, Stack Reviewer) set the model, the instructions and the role. The **task mode** picks which personas a task uses.
- **Runtimes (M3a):** Claude runs through the Claude Agent SDK; Codex runs through its app-server protocol.
  - Each run has one writer per workspace.
  - Usage (tokens, cost) is recorded for caps.
  - Codex's features are pinned off where they would widen access.

---

## 10. Where state lives

| what | where |
| --- | --- |
| Tasks, runs, steps, questions, accounts, PR receipts, usage, hook runs, the event log | the Core SQLite database (one writer; additive migrations, now version 10) |
| The code | per-task git worktrees `<worktree_root>/<repo>/t_<id>` on branch `sb/<task>`, plus read-only review checkouts |
| Publication journal | under the state directory: what was pushed and opened, so a retry can't repeat it |
| LangGraph positions (M5) | `graph-saves.sqlite` next to the database, separate from Core, and only ever read for position |
| Configuration | `switchboard.yaml` (daemon), `accounts.yaml`, `repos.yaml` (repos, hooks, `egress.hosts`) |
| Secrets | each tool's own token files, owned by the daemon user and never passed to workers |

Nothing is ever deleted silently: cancelled tasks, failed runs and old saves stay as records.

---

## 11. What you use: Telegram, dashboard, CLI, doctor

- **Telegram:**
  - questions with buttons;
  - `/status` (runs, the queue, drafts; agent-written titles are marked `[agent-written]`);
  - "PR opened" and failure notices;
  - `/watch` and `/watches` for the [PR watcher](#4a-the-pr-watcher).

  It never shows agent text that hasn't been checked.
- **Dashboard (installable PWA):**
  - **Four tabs, dark only:** Chat, Inbox, Agents and Settings (old links redirect). Tasks go by a
    short title and one status vocabulary, with raw ids kept under Details.
  - **Chat:** the orchestrator conversation with a crew row of agents and their status, notices as
    pills, and action cards for questions, approvals, delivered PRs and task drafts. The **+**
    opens New task as a sheet, with templates.
  - **Inbox:** one list from the server: *Needs you*, *Ready to review* and *Heads up*. Snooze,
    clear and undo, by swipe or keyboard. The badge counts *Needs you*.
  - **Run pages** read as a story: status sentence, plan, a plain-English timeline (raw log one
    switch away), the files changed, and a composer. Details holds the heartbeat and setup.
  - **Task pages:** the timeline, Health card, executor chip and graph panel.
  - **Agents:** by status, plus the queue (*Up next*), *Done today* and drafts.
  - **Settings:** six pages, including permission presets over grants and the persona editor.
  - **`Cmd-K`** opens a command palette and **`?`** the keyboard map.
- **CLI** (run from `switchboard/`):
  - `switchboard serve` and `doctor`
  - `repo add` / `repo mcp-pin` / `repo trust-git-config`
  - `account login`
  - `egress render`
  - `stack-review export`
  - `pr watch` / `list` / `stop` / `rewatch` / `check`
  - `audit pr-watchers`
  - `backup`
  - `workflow executor` (move a workflow between executors)
  - `openapi`

  [switchboard/README.md](switchboard/README.md) has all of them.
- **`switchboard doctor`:** one line per check, PASS / WARN / FAIL, each with its fix. Run it after any change.

---

## 12. What has been built

| milestone | what it added | PR |
| --- | --- | --- |
| **M1 Core** | tasks, runs in per-task worktrees, durable questions, phone web pages | #1 |
| **M2 Telegram + orchestrator** | Telegram bot, one long-lived orchestrator with a closed tool list, agents as a separate OS user | #2 |
| **M2b Dashboard** | React PWA: inbox, live activity, steering, chat, queue | #3, #4 |
| **M3a Runtimes** | Codex next to Claude; one writer per workspace; schema migrations | #5 |
| **M3b Personas** | editable worker profiles and task modes; repo instructions and skills reach the agents | #6 |
| **M3c Accounts and repos** | login and health, cooldowns, retry on another account, `repo add`, laptop read confinement | #7 |
| **M4 Delivery** | plan gate → build → sandboxed validation → independent review → up to 5 corrections → exactly one PR | #8, #9 |
| **M4L Linear intake** | labelled Linear issues become deliveries, with write-back | #12 |
| **M4b Stack review** | read-only review of a PR stack, per PR and across it | #13 |
| **M4S Security (Rule of Two)** | namespaces and an allowlisting proxy, offline validation, tool profiles, MCP pins, the exfiltration scan, trusted repo instructions, orchestrator session isolation, the Rule-of-Two evaluator | #20 |
| **M4R Stall recovery** | heartbeat (6 causes), automatic restart once, second stall asks, caps on time, tokens and cost, operator hooks, the hook guard | #21 |
| fixes found during M5 | doctor never creates root-owned database files (#23); the heartbeat's git probe goes through the `.git/config` guard (#24, security) | #23, #24 |
| **M5 LangGraph executor** | opt-in LangGraph executor with Core still deciding, graph saves, crash recovery at 10 points, parity on every M4 scenario, backup, repair, dashboard graph | #22 (plan), #27 |
| **Cleanup** | the old Harness project removed (1,336 files), leaving a Switchboard-only repo; what is still useful is kept under `docs/superpowers/reference/harness/` | #28 |
| **Repolish** | a phone-first, chat-first dashboard: four tabs, dark only, the run page as a story, one Inbox with snooze, a crew row, action cards, Settings pages with permission presets, a command palette; plain-English steps and a plan on the run API | #49 |
| **Phase 2a PR watcher** | Core watches every delivery PR (and any PR you name) by code, one notice per condition, Send to builder as a fix delivery on the PR's branch, a Haiku judge bound to the head SHA, delta re-review (off), merged docs PR drafts its plans, `audit pr-watchers` | Phase 2a PR |
| **Phase 2c Helper agents** | a worker asks for a helper through `request_agent`; Core decides; read-only review, research and test helpers inside the parent's limits and budget, `implement` as a proposal you start with a tap, results fenced back, helpers on the task page, API and CLI | Phase 2c PR (#TBD) |

**By the numbers**, at Phase 2a's final gate:
- **Tests:** about 7,050 Python tests and about 760 dashboard tests pass (after the repolish).
- **End-to-end scenarios:** each one writes a deterministic artifact, and the browser flows run at phone width.
- **Final security reviews:**
  - M4S found two Critical issues: a Codex token that could be published, and a DNS bypass.
  - M4R found two hook-guard bypasses.
  - M5's engine review found five issues.

  All were fixed before shipping.
- **Planned and actual effort:** every milestone's estimate and real cost (time, tokens and stalls) is recorded in the [delivery ledger](docs/superpowers/ledger.md).

---

## 13. Limits and what comes next

- **Live checks are yours to run.** Each milestone ends with a live checklist that needs a real server, root and real accounts: M4S L1–L28 and M4R L1–L13, among others. Nothing in them has been run yet. The deploy README lists them.
- **Laptop mode is best effort.** Full isolation needs server mode.
- **Next:** the [follow-ups](docs/superpowers/followups/README.md), from 007 onwards: a quota scheduler across accounts, private evals, an improvement lane, GitHub Issues intake, parallel plan execution inside Switchboard, a tool gateway, further prompt-injection hardening, and self-maintenance and self-improvement. Follow-ups 015 and 016 (porting the useful Harness prompts and agent roles, and salvaging what the cleanup removed) are ready to plan.
- **Outside signals:** the [research radar](docs/superpowers/research/README.md) tracks them, for example a comparison with OpenAI's Symphony in PR #25.

---

## Further reading

- **Using it:**
  - [switchboard/README.md](switchboard/README.md): commands, configuration, deliveries, Linear, stack review, security, stalls, caps and hooks.
  - [switchboard/deploy/README.md](switchboard/deploy/README.md): server install, upgrades (back up first), doctor lines, accepted risks, live checklists.
- **Design:** the [original design](docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md), the [roadmap](docs/superpowers/specs/2026-10-01-switchboard-roadmap.md) and every milestone's spec in [docs/superpowers/specs/](docs/superpowers/specs/).
- **How it was built:** every plan and execution record (what was built, deviations, reviews, fixes, final counts) in [docs/superpowers/plans/](docs/superpowers/plans/README.md).
- **Effort:** the [delivery ledger](docs/superpowers/ledger.md), with estimates, actuals and lessons.
- **Ideas and research:** [follow-ups](docs/superpowers/followups/README.md) and the [research radar](docs/superpowers/research/README.md).
