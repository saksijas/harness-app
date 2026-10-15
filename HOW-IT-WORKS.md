# How Switchboard works

This is the long version of the [README](README.md)'s "How it works": what the platform does, how its pieces fit, what happens at each step of a delivery, how it stays safe and alive, and what was built in each milestone. Commands, setup and configuration live in [switchboard/README.md](switchboard/README.md) and [switchboard/deploy/README.md](switchboard/deploy/README.md). Every milestone's design, plan and execution record are linked [at the end](#further-reading).

## Contents

1. [What Switchboard is](#1-what-switchboard-is)
2. [The pieces](#2-the-pieces)
3. [A delivery, step by step](#3-a-delivery-step-by-step)
4. [Stack review](#4-stack-review)
   - [4a. The PR watcher](#4a-the-pr-watcher)
   - [4b. Improve: Switchboard working on itself](#4b-improve-switchboard-working-on-itself)
5. [Questions, gates and the orchestrator](#5-questions-gates-and-the-orchestrator)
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

## 4b. Improve: Switchboard working on itself

Your accounts have a weekly allowance of work, and whatever is left when the week ends is lost. Improve spends some of that leftover on making Switchboard better. It never changes anything by itself: it finds ideas, and you choose which to act on.

**Three helpers look for ideas**

- **The Miner** reads the logs the coding agents leave on this machine (their session transcripts) and looks for waste: the same few commands run in session after session, the same file read at the start of every session, a call that keeps failing, a failure of one kind that keeps coming back, or a long stretch of look-only steps that a small script could do instead. A pattern has to show up in at least 3 sessions (a failing call, 3 times in one) before it counts. The Miner is plain code and never asks a model. Before anything is stored, private details are scrubbed: your home folder shows as `~`, and common secret forms (GitHub, OpenAI-style, AWS and Slack tokens, and any long run of letters and digits) are replaced with `<secret>`, and reads of known credential files (SSH, cloud, `.env`, `.netrc`, `.npmrc`, `.pypirc`, Git, Docker and Kubernetes credentials) are not counted. Redaction catches common forms, not every possible secret. Only short patterns, counts and the first 8 characters of a session id are kept, never the raw text.
- **Scout** looks for new tools and ideas on the web. It can only search the web and open web pages: it cannot read or change any file on this machine or run commands. What it finds shows only on the Improve page; it never reaches the orchestrator or Telegram. Its answer is treated as plain information, never as orders, and the report it writes arrives as a draft you can start, like any other job. You can also paste ideas from somewhere else (for example another assistant) into the Paste box on the Improve page, or run `switchboard improve ingest <file or ->`. Pasted ideas are never sent to a model; they just become ideas on the page.
- **The UX reviewer** checks the dashboard the way someone who is not an engineer would. It opens a demo copy at phone and desktop size and runs an automatic accessibility check (for example text that is too faint or buttons without a name). Only serious and critical accessibility problems are filed. A second step, where a model looks at the screenshots, is not switched on yet.

**A cheap model gives each idea a title**

The Miner's findings get a plain title, a kind and an estimate of the time saved. A small, cheap model does this, and it only sees the scrubbed patterns. The kinds are: a script, a rule, a document change, a screen change (`ui`), a wording change (`copy`), and changes to how agents are told to behave (prompt or instructions). Web pages, transcripts and pasted text cannot be trusted, so they are kept in a marked-off box whenever a model reads them, and any title that comes from them is cleaned and cut to 80 characters. Nothing in a page or a paste can start work.

**Only leftover quota, under a weekly cap**

A model step runs only when the account's weekly allowance is nearly over with some unused, and no delivery is waiting. There is also a dollar limit, `improve.max_usd_per_week` (5.00 by default), counted across all three helpers. A step that would go over is skipped and tried again later. A running Scout's spend is only counted once its run ends, so each Scout run carries a hard spending limit set to what is left of the week's limit, which Claude Code enforces itself and stops the run at; it also has a time limit (`improve.scout_max_minutes`, 30) and runs on a capped model and effort (`improve.scout_model`, `improve.scout_effort`: Sonnet, medium by default). Mining and screenshots cost nothing, so they run whenever due: the Miner and Scout weekly, the UX reviewer monthly. When at least one new idea is waiting, you get one notice a week that says how many.

**The bucket list**

Your own wish list is a plain text file called `bucket-list.md` in Switchboard's data folder. Write one wish per line as `- [ ] what you want`. You can add `repo:name` (which project) and `persona:name` (which kind of worker) to a line; without them the first project and the usual builder are used. Switchboard turns each open line into a to-do and works through them when quota is spare. This is the one place where something starts without you pressing Start, because you wrote the line yourself. Edit the list on the Improve page or with `switchboard improve bucket edit` (also `show` and `sync`). Syncing twice makes no duplicates, a line you delete leaves a job already running alone, and a line over 500 characters is refused with a note.

**The Improve page**

It lives at Settings → Improve (not a main tab). It shows the new ideas in plain words, your bucket list, a box to paste ideas, and what was spent this week.

- **Start** makes a draft delivery and starts it, like anything else you ask for.
- **Changes to how agents behave** (prompt and instruction ideas) are asked twice: "This change isn't measured yet (Phase 3 evals). Start anyway?" That means no test exists yet that can tell whether the change helps; the tests Phase 3 adds will.
- **Dismiss** hides an idea. When the job an idea started is delivered, the idea is marked done by itself. If that job failed or was cancelled, the idea can be started again or dismissed, but only through the API for now; the page does not offer it yet.
- There is no kind of idea about permissions or access.

**What is not there yet**

- On a server, Scout has no internet. It stays idle until you set up an allowed route out to the internet for it, because opening the network to an agent that reads untrusted web pages is your call.
- The model step of the UX reviewer (above).
- Still to be planned: a way for agents to send feedback about their own tools, and regular maintenance jobs (dependency checks, flaky tests, dead code). Changes to agent prompts that are judged by tests come after Phase 3.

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
| **Phase 5a Learning loop** | the Miner, Scout and pasted ideas, cheap labelling, the UX reviewer (accessibility only for now), a markdown bucket list, proposals you start (prompt changes asked twice), a spare-quota schedule under a weekly dollar cap, and Settings → Improve | PR #TBD |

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
- **Next:** the [follow-ups](docs/superpowers/followups/README.md), from 007 onwards: a quota scheduler across accounts, private evals, an improvement lane, GitHub Issues intake, parallel plan execution inside Switchboard, a tool gateway, further prompt-injection hardening, and self-maintenance and self-improvement. Phase 5a's next items, CC6 `send_feedback` and the 004 job catalogue, are still to be planned. Follow-ups 015 and 016 (porting the useful Harness prompts and agent roles, and salvaging what the cleanup removed) are ready to plan.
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
