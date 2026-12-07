# How Switchboard works

This is the long version of the [README](README.md)'s "How it works": what the platform does, how its pieces fit, what happens at each step of a delivery, how it stays safe and alive, and what was built in each milestone. Commands, setup and configuration live in [switchboard/README.md](switchboard/README.md) and [switchboard/deploy/README.md](switchboard/deploy/README.md). Every milestone's design, plan and execution record are linked [at the end](#further-reading).

## Contents

1. [What Switchboard is](#1-what-switchboard-is)
2. [The pieces](#2-the-pieces)
3. <!-- 031 Task 14 -->[Deliver, replaced by composed tasks](#3-deliver-replaced-by-composed-tasks)<!-- end 031 Task 14 -->
   - [3a. Pair mode (retired)](#3a-pair-mode-retired)
   - <!-- 031 Task 1 -->[3b. Composed tasks (design B)](#3b-composed-tasks-design-b)<!-- end 031 Task 1 -->
4. [Stack review](#4-stack-review)
   - [4a. The PR watcher](#4a-the-pr-watcher)
   - [4b. GitHub issues](#4b-github-issues)
   - [4c. Evals](#4c-evals)
   - [4d. Improve: Switchboard working on itself](#4d-improve-switchboard-working-on-itself)
5. [Questions, gates and the orchestrator](#5-questions-gates-and-the-orchestrator)
   - [5a. Helpers](#5a-helpers)
   - <!-- 047 -->[5c. Jam: thinking out loud about one repo](#5c-jam-thinking-out-loud-about-one-repo)<!-- end 047 -->
   - <!-- 048 -->[5d. Agents: every agent, Ask, and the terminal look](#5d-agents-every-agent-ask-and-the-terminal-look)<!-- end 048 -->
   - <!-- 050 -->[5e. Every task explains itself: Retry, Resume, Start over](#5e-every-task-explains-itself-retry-resume-start-over)<!-- end 050 -->
   - <!-- 034 -->[5f. The 034 gate and interrupts per day](#5f-the-034-gate-and-interrupts-per-day)<!-- end 034 -->
   - <!-- 052 -->[5g. Fleet rules: Switchboard runs under crew](#5g-fleet-rules-switchboard-runs-under-crew)<!-- end 052 -->
  - <!-- 054 -->[5h. The protocol loop: scorecard, knobs and versioned rules](#5h-the-protocol-loop-scorecard-knobs-and-versioned-rules)<!-- end 054 -->
  - <!-- 056 -->[5i. Token spend: who burns what, caps and budget mode](#5i-token-spend-who-burns-what-caps-and-budget-mode)<!-- end 056 -->
  - <!-- 055 -->[5j. The review conversation on GitHub](#5j-the-review-conversation-on-github)<!-- end 055 -->
  - <!-- 057 -->[5k. What an orchestrator wake costs](#5k-what-an-orchestrator-wake-costs)<!-- end 057 -->
  - <!-- 038 -->[5l. A reviewer fallback when Codex is out](#5l-a-reviewer-fallback-when-codex-is-out)<!-- end 038 -->
  - <!-- 074 -->[5r. A reviewer that is unavailable: asked again, then the quorum](#5r-a-reviewer-that-is-unavailable-asked-again-then-the-quorum)<!-- end 074 -->
  - <!-- CC8 -->[5m. No "shall I…?" at turn end](#5m-no-shall-i-at-turn-end)<!-- end CC8 -->
  - <!-- 029 -->[5n. A pass that admits a failure is not a pass](#5n-a-pass-that-admits-a-failure-is-not-a-pass)<!-- end 029 -->
  - <!-- 042 -->[5o. A code graph for builders and planners](#5o-a-code-graph-for-builders-and-planners)<!-- end 042 -->
  - <!-- 015 -->[5q. What a composed agent is held to (the Harness port)](#5q-what-a-composed-agent-is-held-to-the-harness-port)<!-- end 015 -->
  - <!-- CC4 -->[5r. The review pipeline in code](#5r-the-review-pipeline-in-code)<!-- end CC4 -->
  - <!-- 073 -->[5s. Human QA before the merge](#5s-human-qa-before-the-merge)<!-- end 073 -->
  - <!-- 069 -->[5t. The review loop guard](#5t-the-review-loop-guard)<!-- end 069 -->
  - <!-- 076 -->[5u. A PR opens only on a reviewed head](#5u-a-pr-opens-only-on-a-reviewed-head)<!-- end 076 -->
  - <!-- 080 -->[5v. The review post-filter](#5v-the-review-post-filter)<!-- end 080 -->
  - <!-- 079 -->[5w. The reviewer wiki](#5w-the-reviewer-wiki)<!-- end 079 -->
  - <!-- 088 docs -->[5x. The Crew desk: your crew protocol, run from Switchboard](#5x-the-crew-desk-your-crew-protocol-run-from-switchboard)<!-- end 088 docs -->
  - <!-- 091 docs -->[5y. Native tasks: a task is your own session, run unattended](#5y-native-tasks-a-task-is-your-own-session-run-unattended)<!-- end 091 docs -->
   - [5b. The attention gate](#5b-the-attention-gate)
6. [Safety: the Rule of Two](#6-safety-the-rule-of-two)
   - [Connectors](#connectors)
   - <!-- 049 -->[MCP servers installed from chat](#mcp-servers-installed-from-chat)<!-- end 049 -->
   - <!-- 012 -->[The tool gateway (012)](#the-tool-gateway-012)<!-- end 012 -->
7. [Staying alive: stalls, caps and hooks](#7-staying-alive-stalls-caps-and-hooks)
8. [The engine and its two executors](#8-the-engine-and-its-two-executors)
9. [Accounts, personas and runtimes](#9-accounts-personas-and-runtimes)
10. [Where state lives](#10-where-state-lives)
11. [What you use: Telegram, dashboard, CLI, doctor](#11-what-you-use-telegram-dashboard-cli-doctor)
    - [The dashboard](#the-dashboard)
    - <!-- 086 T9 -->[Operator UX (086)](#operator-ux-086)<!-- end 086 T9 -->
    - <!-- 087 T9 -->[Doc pages (087)](#doc-pages-087)<!-- end 087 T9 -->
12. [What has been built](#12-what-has-been-built)
13. [Limits and what comes next](#13-limits-and-what-comes-next)
14. [Further reading](#further-reading)

---

## 1. What Switchboard is

Switchboard runs Claude and Codex coding agents for one operator, from a phone. You describe work in Telegram, the web dashboard, a Linear issue or a GitHub issue. <!-- 031 Task 14 -->The orchestrator composes it: it spawns agents that plan and build in isolated git worktrees, asks you to approve the plan, and Core pushes the work and opens **exactly one** pull request ([§3b](#3b-composed-tasks-design-b)).<!-- end 031 Task 14 --> You merge it: on GitHub, or with one Merge press that Core carries in ([§4a](#4a-the-pr-watcher)).

Three ideas carry the whole design:

- **Core decides; agents only propose.** A plain-Python Core with no LLM owns every piece of state in one SQLite file. Agents write files and answer in text. Core checks those outputs and records what happened, so an agent's claim that it "ran the tests" counts for nothing until Core has measured the result itself.
- **You stay in control at the points that matter.** Every plan waits for you<!-- 031 Task 14 --> (unless a repo turns on `auto_approve_plan`)<!-- end 031 Task 14 --><!-- direct mode --> (or your own message points at the work: direct mode, below)<!-- end direct mode -->. So does any change to agent or CI configuration, anything that looks like a leaked secret, and every second stall. All other questions are routine, and only those may be answered by the orchestrator.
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
| **Workflow engine** | <!-- 031 Task 14 -->Runs every workflow's questions, budgets, close and PR watch hand-off: composed tasks (the orchestrator composes them, [§3b](#3b-composed-tasks-design-b)) and stack reviews. Deliver's fixed recipe (plan, gate, build, validate, review, publish) was replaced by composed tasks.<!-- end 031 Task 14 --> | `workflow/engine.py`, `workflow/`, `compose/` |
| **Executors** | The *python* executor (the default) runs the engine's state machine directly. The opt-in *LangGraph* executor (M5) runs the same steps as a saved graph. | `workflow/executors.py`, `workflow/graph/` |
| **Runtimes** | Start and steer agents: Claude through the Claude Agent SDK, Codex through its app-server protocol. Each run gets a fixed tool profile, its own sandbox and its own account. | `runtimes/` |
| **Orchestrator** | One agent you can talk to. It drafts tasks, answers *routine* questions and escalates everything else to you. It uses a closed list of tools and never edits code. | `orchestrator/` |
| **Channels** | Telegram (bot with buttons) and the dashboard (an installable PWA, served only through `tailscale serve`). | `channels/`, `web/`, `web-ui/` |
| **Intake** | Linear issues with the `switchboard` label become <!-- 031 Task 14 -->composed tasks<!-- end 031 Task 14 -->. Switchboard writes back to the issue: comments and state changes that only ever move forward. GitHub issues with the label, assigned to you, work the same way (comments only, [section 4b](#4b-github-issues)). | `linear/`, `github_issues/` |
| **Security** | Egress proxy and namespaces, MCP pins, tool profiles, the exfiltration scan, the git hardening and the Rule-of-Two evaluator. | `egress/`, `security/`, `deploy/` |
| **Doctor** | `switchboard doctor` checks the whole install and prints PASS / WARN / FAIL lines, each with its fix. | `doctor.py` |

**Two install modes.**
- **Server mode** is the real one. A `switchboard` daemon user runs the daemon. Agents run as `sbworker` (Claude) and `sbcodex` (Codex) through root-owned launchers. Each role gets a network namespace.
- **Laptop mode** runs everything as you, for trying it out. Isolation there is best effort, and doctor says so.

---

## 3. Deliver, replaced by composed tasks

<!-- 031 Task 14 -->
Until roadmap 031, a *delivery* (workflow `deliver`) was a fixed recipe: a Planner, your
plan gate, a Builder, Core's sandboxed validation, a Reviewer on another account, up to 5
correction cycles, and Core's publish of exactly one PR. **Composed tasks replaced it**
([§3b](#3b-composed-tasks-design-b)): the orchestrator composes each task's workflow from
agents, under the same floor in Core (plan approval, the secrets scan, no force-push,
nothing to the default branch, the one CI question, only the PRs Core opened, you merge). Every
entry point that made a delivery (the dashboard's New task, "deliver: ..." in chat,
Linear, GitHub issues, Improve, merge-next drafts, PR fix-ups, helper proposals) now
admits a composed task.

What stays of Deliver:
- **History.** Old `deliver` workflows load and read as finished history. Core refuses
  to create a new one (`WORKFLOW_KINDS_STARTABLE`), and at boot a Deliver workflow still
  open from an older daemon is stopped (its task cancelled; a Linear or GitHub issue
  hears that no pull request will follow).
- **Its prompts**, as reference for `compose/prompt.py`, in
  [docs/reference/deliver-prompts/](docs/reference/deliver-prompts/README.md).
- **The generic engine** it ran on: the loop, questions, budgets, `TaskClosed`, the PR
  watch hand-off, `records.py`, `transitions.py`, `kinds.py`, `gitops.py`, `exfil_scan.py`
  and `validation.py`, which composed tasks and stack reviews use.
<!-- end 031 Task 14 -->

---

## 3a. Pair mode (retired)

<!-- 031 Task 14 -->
Pair mode was a planned third workflow kind, `pair`: an author and a reviewer agent
writing and reviewing one change and talking through Switchboard. It never went live, and
design B replaced it: **Pair is retired.** The `pair` kind and the `pair.*` settings are
gone (an old `switchboard.yaml` that still sets `pair:` is accepted and ignored for one
release, and doctor says to remove it), and migration 27 drops the `pair_state` and `pair_messages` tables, which never
held a row. What Pair built and B uses stays, as described below: the author's guards
(`runtimes/pair_guard.py`) and sandbox are a composed build agent's, the throwaway
review checkout is a composed review agent's, and `verify_pr` checks `finish(pr)`. The
attention gate (`attention_items`) and `tasks.acknowledged_at` came with the same
migration and stay. The paragraphs below keep Pair's names for those pieces.
<!-- end 031 Task 14 -->

<!-- Pair Task 6 -->
**The pair tools.** The two agents act only through tools on Switchboard's own
`switchboard_worker` server (Claude) or as Codex dynamic tools. The reviewer has
`send_to_peer` and `verdict` (`approve`, `changes`, `escalate`). The author has those
two (`ready_for_review`, `agree`, `escalate`), `done` (the pull request URL, which must
be a GitHub pull request), `request_agent`, and two Linear tools Core runs itself:
`linear_read` (the issue comes back fenced as data) and `linear_comment` (journaled in
the Linear outbox on the task's own issue, so it gets the same leak scan and no
double post). The tool checks the shape of a call (a message over 20 KB is refused, not
cut) and Core decides everything else. The policy allows these tool ids only when
Switchboard served them, never a repo MCP server that borrows the name, and a Codex
pair run whose app-server refuses the tools fails instead of running without them.
<!-- end Pair Task 6 -->

<!-- Pair Task 10 -->
**PR verification, for design B's `finish`.** `verify_pr` (`workflow/pr_verify.py`) is a
read-only check that a pull request is the one for this branch at this HEAD. Given the
repository, branch, HEAD SHA, PR URL and (optionally) draft state, it passes only when the
URL is a PR of that repository, the PR exists, its head branch is the branch, its head is
not on a fork, its head SHA is HEAD (else "push first"), the draft state matches, and no
other open PR has this head. A problem comes back as a plain sentence for the agent. It
uses the PR watcher's read-only `gh` allowlist (`isCrossRepository` joins the pinned view
fields, and `pr list --head <branch> --state open` is allowed). Nothing calls it yet.
<!-- end Pair Task 10 -->

<!-- Pair Task 8 -->
**The two agents.** Two seeded personas, `pair-author` (Claude, `build`) and
`pair-reviewer` (Codex, `read_only`), are never a mode's default; a pair workflow looks
them up by seed key (`pair_personas`).

- **Author.** A build run with the tools Read, Edit, Write, Bash, Glob, Grep, WebSearch,
  WebFetch and TodoWrite. Its Bash sandbox may reach its repo's hosts plus `github.com`,
  `api.github.com`, `uploads.github.com`, `codeload.github.com` and `api.linear.app`. It alone
  gets the daemon's GitHub login: `GH_CONFIG_DIR` in its environment, the gh dir readable
  again inside the sandbox, and `gh auth git-credential` as git's credential helper (set
  after the empty helper that clears the operator's own). A plain builder still cannot read
  the gh dir.
- **Reviewer.** Runs in its own throwaway detached checkout, never the author's worktree.
  Its Codex sandbox is `workspaceWrite` with that checkout as the only writable root,
  `/tmp` excluded and the network off, so `validation.commands` run in it unasked. It cannot
  push. Any edit it proposes and any request to leave the sandbox is declined, not asked,
  and so is a network request.
<!-- end Pair Task 8 -->

<!-- Pair Task 15 -->
<!-- 031 Task 14 -->**Retired.** The Pair author and reviewer rows left the Rule-of-Two
evaluator with Pair; doctor's `rule of two` line shows the composed agents' rows
instead ([§3b](#3b-composed-tasks-design-b)).<!-- end 031 Task 14 -->
<!-- end Pair Task 15 -->

<!-- Pair Task 7 -->
**The author's guards** (`runtimes/pair_guard.py`, applied by `policy.decide` when the
run has a `PairContext`). Every Bash line the author runs is split into its parts with
Core's own lexer (`approval_kind.split_commands`), wrappers and chains included:

- **`git push`** is allowed only to the literal remote `origin`, with every destination
  under `refs/heads/sb/<task-id>-` and every source `HEAD` or one of the task's own
  branches. Force (`-f`, `--force*`, `+refspec`), deletes (`--delete`, `-d`, `:dst`),
  `--mirror`, `--all`, `--tags`, `--follow-tags`, `--prune`, `--repo`, `--receive-pack`
  and any option outside a short allowlist are denied. So are `git -c` and
  `--config-env` before `push`, `-C`/`--git-dir`/`--work-tree` outside the worktree, a
  `GIT_*`/`GH_*` variable set on the line, a git subcommand Switchboard does not know
  (an alias could push), and git or gh hidden in a line it cannot read (`sh -c`,
  `eval`, `$(...)`, `xargs`, `find -exec`, an interpreter given code that names them).
- **The scan before every push.** An allowed push is handed to the permission callback
  (the PreToolUse hook answers `ask` for it), which calls `RunManager.pair_push_scan`:
  `exfil_scan.scan_candidate` over merge-base(base, head)..head for HEAD and the task's
  own branches. The base is fetched fresh before every scan (`gitops.fetch_target` with
  Core's credentials: the remote's SHA, never a ref the sandbox could have written); if
  that fetch fails the push is denied ("couldn't refresh the base; try again"). A secret-class finding, or a
  range it could not read, denies the push and names `<file>:<line>`; other findings are
  recorded quietly as `pair.scan_note`. The push is also denied while a ref outside
  `refs/heads/` has a short name `sb/...` (a tag git push would take for the branch).
- **Where git runs.** A push runs only at the worktree root: no `cd` anywhere first,
  no `env -C`, no `-C`/`--git-dir`/`--work-tree`; and the run's env pins `GIT_DIR`,
  `GIT_COMMON_DIR` and `GIT_WORK_TREE`, so git never discovers a repo from the cwd. `git init`, `clone`, `submodule add`, `config`
  writes, tags named `sb/...`, `fetch` into a named ref and anything naming
  `refs/switchboard/` are denied. Claude's own message form,
  `"$(cat <<'EOF' ... EOF)"`, is read as one message word and accepted only as the
  value of `git commit -m` or a gh `--body`/`--title`, and only when its body has none
  of `"`, `` ` ``, `$` or `\` (parentheses and apostrophes are fine). macOS bash 3.2
  can end the `$(...)` early at a `)` the body hides in quotes, behind a backslash or in
  backticks, and that cannot be prevented; what keeps it safe is that the rest of the
  body is still inside the outer double-quoted word, where without those four
  characters nothing can end the word, expand or run. A body that needs them goes in a
  file (`git commit -F <file>`, `--body-file <file>`). A Pair agent's Bash runs in
  `/bin/zsh` (`CLAUDE_CODE_SHELL`) anyway, and a repo's `.claude/settings.json` `env`
  may not set `CLAUDE_CODE_SHELL` or `CLAUDE_CODE_SHELL_PREFIX` (`agent_setup.UNSAFE_ENV`).
- **`gh`** is an allowlist: `pr create|edit|ready` (own branch and own PR only),
  `pr view|checks|comment|diff|list`, `issue view|list|comment`, `run view|list`,
  `repo view`, `api` GET, and `api -X POST repos/<slug>/issues/<n>/comments`. `-R` must
  name the task's repo; a `--body-file` must be inside the worktree or a scratch dir.
- **Never asked.** A Pair agent's call that would have asked the operator is denied: an
  edit or read outside the worktree and the run's scratch dirs, `AskUserQuestion`, and
  a Bash command that would run outside the sandbox.

**Scratch dirs** (all Claude runs, noise fix 4; `workspace_env.scratch_dirs`):
`<worktree>/.switchboard` (with the run's TMPDIR), and the session's own
`<config_dir>/projects/<encoded cwd>/<session>` (large tool results) and
`/tmp/claude-<uid>/<encoded cwd>/<session>` (its scratchpad). Reads there, and a build
run's edits, are allowed without a permission card. A symlink out, a hard link, a
protected dir or a symlinked root is refused.
<!-- end Pair Task 7 -->

---

## 3b. Composed tasks (design B)

<!-- 031 Task 1: stub; each 031 task adds its own fenced paragraph. -->
A composed task is design B's (roadmap 031): the chat orchestrator composes the task's
workflow itself, spawning, messaging and stopping agents, while Core keeps every
invariant. It is a task with `workflow = "composed"` and a `workflows` row of kind
`composed`, so the engine still gives it questions, budgets, the close and the PR
watch; its kind (`compose/kind.py`<!-- 031 Task 3 -->, which only waits or
finishes<!-- end 031 Task 3 -->) never starts a step. <!-- 031 Task 14 -->**It is
the one workflow for new work:** `compose.enabled` and `compose.intake` are on by
default on a laptop. `compose.enabled: true` is still refused in server mode until
per-task scoped tokens exist (roadmap 036), so **a server has no automated workflow
until 036**: only manual tasks and stack reviews.<!-- end 031 Task 14 --> Both
`compose` keys are sensitive for `change_config`, never denied.

Migration 25 (schema version 25) adds, additively:

- `tasks.started_by`: `operator` or `core`, written only for a composed task and its
  children (an agent takes its parent's); NULL for every other task.
- `composed_tasks`: one row per composed task: its goal (cleaned, at most 2000
  characters), its branch (`sb/<task id>` or an adopted branch and PR), its plan
  approval, its turn count against the cap of 40, its finished outcome and history.
- `compose_agents`: one row per agent. The agent is a child task (so one task never
  has two live runs); its current run is NULL while it is queued, and two agents
  never share a run or, within one task, an ordinal.
- `notebook_entries`: the task's notebook: Core's events, the orchestrator's
  decisions, open points and agents' summaries, in order.
- `compose_waits`: the orchestrator's `wait_for`; at most one unfired wait per task.
<!-- end 031 Task 1 -->

<!-- 031 Task 2 -->
**The notebook** (`compose/notebook.py`) is what a fresh orchestrator turn reads about
a composed task instead of a transcript. Core writes its own lines (cut to 300
characters) and each agent's summary (cut to 1000; only the newest 3 are shown, each
inside an `agent_summary` data fence). The orchestrator writes decisions with `note`
(at most 300 characters, the decision and one reason; a longer note is refused, never
cut) and open points. Every line outside a fence is neutralised, so no note can open or
close a fence. The render has fixed sections: Goal, Plan, Agents, Decisions, Open
points, Recent agent summaries, History. It stays within 8 KB by folding: while it is
over, the oldest decision or Core line folds into one history line, `Earlier: <n>
decisions, <m> events. First decisions: <the first 120 characters of the oldest 3>.`
(at most 1000 characters); then ended agents collapse to `ended: <n>`. The goal, the
plan line, live agents, open points and the last 3 summaries never fold. If those alone
are over 8 KB, the render comes back whole, over the limit, and Core logs a warning.
Folding orders only by sequence numbers, so the same writes always fold the same way.
The orchestrator reads a notebook with `notebook_read` (ungated; Task 4 limits it to
the wake's tasks) and writes with `note` (a task-wake tool); with compose off both
refuse. The web reads it at `GET /api/tasks/{id}/notebook` (`{text, bytes}`; 404 for a
task that is not composed).
<!-- end 031 Task 2 -->

<!-- 031 Task 3 -->
**The operator's questions.** A composed task's workflow is active from admission (with
no step), and the orchestrator asks the operator two kinds of question, each a workflow
question of kind `approval` with `body.compose` set, so the engine's rule of one pending
question per workflow holds: a second one while one is pending is refused with "one open
question per task: wait for the answer". The attention gate classifies them as
`compose.plan_ready` and `compose.ask` (never Deliver's `deliver.plan_approval`); each
is one interrupt. Every answer carries `action`, one of the question's own `actions`;
anything else is refused before it is stored.

- `request_plan_approval {task, plan_ref}`: `plan_ref` is `<agent_id>:<path>`, a plan
  file committed in one of the task's build agents' worktrees, under the repo's plans
  folder (`plan_paths.resolve_plan_paths`). Spawn resolves it at the build agent's
  start commit and records it (`compose.plan_paths`); its first prompt names it
  ("Write plan files under <plans_dir>/ ...") and approval checks that recorded
  folder, never the agent's HEAD, so its own commits (a spec, an `AGENTS.md` edit)
  do not move it. An agent with nothing recorded is judged at its start commit.
  Review, read and research agents get no such line.
  Another task's agent, a non-build agent, an absolute path or one with `..`, an
  uncommitted path or one outside that folder is refused, with nothing written. Core records `plan_commit` (the
  worktree's HEAD) and `plan_blob` (`HEAD:<path>`), clears any earlier approval, keeps
  a copy of the plan's bytes (the blob byte for byte, checked against `plan_blob`)
  under `<state>/plans/<task>/` (so `read_task_notes` lists it after a cancel),
  snapshots the mockups the plan names (`.switchboard/mockups/<name>`, sent to Telegram
  before the question) and asks, in one transaction: a refused question keeps the
  earlier plan. Telegram shows `Plan ready: <title> (<repo>) — <the plan's first two
  lines>` with Approve, Comment, Stop and Open. Approve sets `plan_approved_at` and
  `plan_approved_by` (only for the latest plan question); Comment asks for a reply,
  which becomes an open point "Operator on the plan: …"; Stop cancels the task.
- `ask_operator {task, question, options}`: a question of at most 500 characters with 1
  to 4 options of at most 80 characters. It writes the question as an open point.
  Telegram shows `Question: <title> — <question>` with one button per option, then
  Open; a tap or a reply in words answers it, Core writes "Operator answered: …" in the
  notebook and closes the open point.

Every answer records a `compose.answered` event (Task 7 routes it to the orchestrator).
Both tools are task-wake tools and refuse while compose is off.
<!-- end 031 Task 3 -->

<!-- 031 Task 4 -->
**Wake classes.** Every orchestrator tool is in exactly one of three classes
(`orchestrator/policy.py`). *User-wake* tools run only on your own chat message.
*Ungated* tools are safe from any wake. *Task-wake* tools (`note`,
`request_plan_approval`, `ask_operator`; later tasks add theirs) run on your message for
any composed task, and on any other wake only for **the wake's own tasks**: an agent
(`task_event`) wake carries the ids of the composed tasks it is about
(`WakeContext.task_ids`), and a call on another task is refused ("this wake is about
task(s) …"). Such a call must also be on a task **you started** (`tasks.started_by =
operator`; NULL never counts), or it is refused ("… was not started by the operator").
`notebook_read` (on any task) and `push_branch` (on a composed task) follow the same
scope; `push_branch` on a manual task is unchanged. A merged wake never carries task
ids, and a `task_event` wake is never merged. Its session is fresh and is shown the
task-wake tools plus `status`, `notebook_read`, `github_read`, `linear_read`,
`progress`, `push_branch` and `reply_to_user`. Nothing submits a `task_event` wake yet
(Task 7 routes them).

**`open_task {repo, title, goal, target?}`** (your message only, compose on) admits a
composed task with `started_by = operator` and `origin = orchestrator`; its id joins the
wake's tasks. With `target` (`{pr: "app#12"}` or `{branch: name}`, as `create_delivery`
takes it) the task continues that open PR or existing branch: Core checks it on GitHub
first (no fork, never the default branch, not in use by another open task) and records
its branch and PR number; a refused target opens nothing. **`linear_read {ref}`**
(ungated, compose on) reads one Linear issue with Core's key, read-only, and returns it
fenced as `linear_issue_untrusted`.
<!-- end 031 Task 4 -->

<!-- 031 Task 5 -->
**Core publishes; agents never do.** A composed task reaches GitHub only through three
orchestrator tools, and each passes one check, `publish_gate` (`compose/approval.py`).
**`push_branch {task, agent_id, target_branch?}`** pushes one build agent's committed
branch `sb/<agent>` to the task's branch (default) or `sb/<task>-<name>`
(`compose/publish.py`, through `push_branch`'s own checks). **`open_pr {task, title,
body, draft?, branch?, base?}`** opens the next PR of the task's stack (refused when the
task continues an adopted PR). Its head is the task's branch (default) or an
`sb/<task>-<name>` branch this task pushed. Its base is the default branch for the first
PR, then the head of the PR below it, so a stack is one line built bottom-up; any other
base is refused with the expected one named, and so is a head that already has a PR or
does not contain its base's GitHub tip. Each head gets the same checks as one PR: its
GitHub tip, the plan check at that tip, never the default branch. Every PR is a row of
`compose_prs` (migration 29: task, position, head, base, number, URL); the bottom one is
also the task's `pr_url`/`pr_number`, which the intake write-back and agents' own-PR
access read. **`finish {task, outcome, pr_url?, pr_urls?}`** ends the task: `pr` verifies
the PR (the task's branch at its pushed tip, not a draft, not a fork, no second PR), raises
**PR ready** (one interrupt), closes the task `done`, stops its agents and watches the PR,
which later raises **PR merged** (<!-- 075 Task 1 -->unread news on the task, never a push<!-- end 075 Task 1 -->). A task with a stack passes `pr_urls`, exactly its stack
bottom first: each PR is verified so at its own head and its recorded base, one notice
lists them, and each is watched. `answered` closes it `done` with a quiet Feed line, and
is refused while an agent is live; `cancelled` stops the agents and cancels the task.
`pr` and `answered` wait while your question on the task is open; a `cancelled` from your
own message dismisses that question (`question.dismissed`), from any other wake it waits
too.

On an agent wake, a publish needs **your approved plan, unchanged** at the exact commit
published: the approved plan commit is in its history and the plan file's blob there is
the one you approved (an edit, a rename, a rewritten history or a new
`request_plan_approval` needs a new approval; another task's approval never counts). On
**your own message** the orchestrator's call is its judgement that you asked: the plan
check is skipped, and Core logs an `operator_ask.acted` event with the action, the commit
and your exact stored message (shown by `GET /api/tasks/{id}/plan`, with the plan's path,
commit, text and approval). The floor holds on every wake: no secret, no force-push,
never `main`, `master` or the default branch, no protected branch, and a push that
touches agent or CI configuration asks you once (Allow/Deny, as for a manual task). On an
agent wake the plan check runs before that question, and the question is not raised
while another question of the task is open ("answer the open question first"). Core
checks and pushes exactly the commit it measured: a commit that lands meanwhile waits
for the next `push_branch`. An agent's own `git push` or `gh pr create|ready|merge` is
denied before it runs ("agents never publish"), and the refusal is a quiet line on the
task's Feed (`compose.publish_refused`).
<!-- end 031 Task 5 -->

<!-- 031 Task 6 -->
**Agents: spawn, message, stop.** The orchestrator runs a composed task's work with
three tools. **`spawn_agent {task, brief, runtime, capability, account?,
checkout_ref?}`** starts an agent: a child task of the composed task (`parent_id`,
title `<capability>: <title>`), run by Core like any task, with a brief of at most
8000 characters. **`message_agent {agent_id, text, mode?}`** sends it a note: `queue`
(the default) after its turn, `interrupt` stops the turn first; a queued agent gets
the note with its first prompt. <!-- 031 Task 6 fix -->A note to an idle agent starts
its next turn only when a run slot is free and its account is under `max_runs`;
otherwise the note waits in Core (the agent shows `queued`, even across a restart),
and Core sends it once there is room, oldest first, as a queued spawn waits. It counts
as sent only once the agent's run took it; a failed send keeps it waiting, a stopped
agent's note is dropped, and a daemon that stops right after the hand-over sends it
again after the restart (at least once).<!-- end 031 Task 6 fix -->
**`stop_agent {agent_id}`** stops its run (or takes it
off the queue) and closes its child task; its commits stay on its branch. Each agent
runs inside a **ceiling** that Core builds from its capability (`compose/ceiling.py`),
never from a persona:

| Capability | Claude | Codex | Where it works |
|---|---|---|---|
| `build` | <!-- 031 Task 10 -->the Pair author's guards and the task's PR pin, without its web tools, GitHub login or author hosts<!-- end 031 Task 10 --> | `workspaceWrite`, no network | its own worktree on `sb/<agent>` |
| `review` | read-only tools, offline | the Pair reviewer sandbox | a throwaway checkout of `checkout_ref` |
| `read` | read-only tools, offline | `readOnly` | a throwaway checkout |
| `research` | web search and fetch, Read and Write, no Bash | refused | an empty scratch folder, no checkout |

`checkout_ref` defaults to the task branch's tip (or the adopted PR's head, else the
default branch). **There is no agent cap:** a spawn is never refused for a count. Run
slots (`max_concurrent_runs`) and each account's `max_runs` bound how many run at once;
the rest wait `queued` and start in turn, and a queued agent's workspace is made only
when it starts. With `host_pressure` floors set (016 salvage), low host memory holds new
starts too: red holds every start, yellow only background work; running agents go on. One task can fill every slot, so other tasks' agents wait behind it.
Agents **never publish** (Core does, above), **never ask you** (Claude: what would ask is
denied with "ask the orchestrator through send_to_peer"; Codex: approvals `never`; a
question that reaches Core anyway is refused with a Core line), and **get no
connectors**. A spawn is refused, with nothing written, on a finished or paused task,
an empty or over-long brief, an unknown capability or runtime, research on Codex, or an
account that is unknown, of the other provider or switched off. An agent reports with
**`send_to_peer`** (a review agent also with **`verdict`** approve, changes or
escalate): its text lands in the task's notebook as a fenced summary of at most 1000
characters (a verdict also as the Core line `<agent> review: <kind>`), and a finished
turn sets it `idle` with its summary. Neither wakes the orchestrator; it reads them at
its next wake of the task.
<!-- end 031 Task 6 -->

<!-- 031 Task 7 -->
**Wakes, fresh turns and pause.** Core wakes the orchestrator about a composed task
only for these reasons (`compose/wakes.py`): the task's **`wait_for {task, until,
timeout?}`** holds (`any_idle`, `all_idle` or `agent:<id>`, one of the task's live
agents; one wait per task, a new one replaces it) or times out (60 s to 4 h, default
30 min, clamped and said so); you answered one of its questions; an agent failed for
good (a second crash or stall, or any failure that would have asked you); an agent's
own push was denied; or an agent hit a usage limit and could not move to another
account. The last three also write a Core line in the notebook and a quiet Feed item;
**an agent never asks you and never interrupts you**. An agent going idle with no wait
armed, and a quiet move to another account, wake nothing. Each wake is a **fresh
turn** whose prompt is the reason and that task's notebook, nothing else: no status
snapshot, no other task's text. At most one wake per task and reason waits at a time.
**Your chat message that names a composed task** (its id, or the title of an open one)
also runs fresh: a new session with your connectors and your message id (so your ask
counts), whose prompt is your message, the last few chat messages (fenced), one line
per open composed task and the named tasks' notebooks. Any other message continues
the chat as before. **`pause_delivery`** works on a composed task: every running agent
is interrupted (its session kept), new agents are refused and the task's wakes are
held (only the latest is kept). **`resume_delivery`** tells each interrupted agent to
carry on, then delivers that one held wake.
<!-- end 031 Task 7 -->

<!-- 031 Task 8 -->
**Turns, the end of a turn and budgets.** Every wake that is not your message costs
each composed task it is about one **turn**, counted once per wake (a retry or a
replay never counts again); your own messages never count. A task has **40 turns**
(`compose/caps.py`). Past them, a wake that is not yours may still `ask_operator`,
`finish`, `note` and read the task; every other tool on it (`spawn_agent`,
`message_agent`, `stop_agent`, `wait_for`, `open_pr`, `request_plan_approval`,
`push_branch`) is refused with "turn cap reached", and a turn that ends without asking
you or finishing raises **one interrupt**, "Turn cap: <title> used 41 orchestrator
turns", with **Extend** (40 more turns, and the task is woken) and **Stop** (the task
is cancelled and its agents stopped). A message of yours that names a task at its cap
renews it by 40 too, and so does your answer to its question while it is at the cap;
your own message is never refused. At the **end of every turn**, for each task the turn
was about or acted on: <!-- 031 Task 8 fix -->with an agent queued, running or waiting
and nothing armed, Core arms a wait for `all_idle` (30 min) itself and says so in the
notebook; with no agent at work (none, or all idle), nothing<!-- end 031 Task 8 fix -->
armed, no question open, not paused and not finished, Core raises one interrupt,
"Nothing running: <title>", with **Resume** (the orchestrator is woken on it) and
**Stop**. Neither question is raised while another question of the task is open: that
one is already its interrupt. There is no cap on the number of agents. **Budgets:** an
agent's spend (agent time, tokens, cost) counts against its composed task's budget and
never raises a question of its own. When the task crosses its budget, Core raises the
task's one **budget cap** question, <!-- 068 Task 4 -->**Raise cap +50%** (by
`budget.extend_percent`) or **Drop** (the task is cancelled and its agents stopped).
From the crossing until you raise the cap, new work stops: a `spawn_agent` or
`message_agent` from a wake that is not yours is refused with "budget reached", and
Core does not continue an agent itself (the orchestrator is woken instead). The agents
in flight keep running, and your own message is never refused.<!-- end 068 Task 4 -->
While another question of the task is open, it is raised on the first check after that
one closes.
<!-- end 031 Task 8 -->

<!-- 068 -->
**Why it waits.** Each composed task's card carries one reason, read from Core's rows
and never stored (`compose/why.py`): **⚠ Needs your call** (a question of the task is
open, or it is paused), **⚠ Loop** (3 orchestrator turns since the last progress: a
push, a new agent, an answered question), or **⏳ Waits: reviewer / CI / a person** (a
review agent is at work, a timer wait for CI is armed, or its PR waits on GitHub with
nothing at work)<!-- 073 -->, or **⏳ Waits: QA Ana** (an open Human QA ask, section
5r; it comes before the build-agent and loop checks)<!-- end 073 -->. A task whose build agent is at work has none. **Why stuck** on the
card shows the evidence. **No idle rounds:** when an agent's turn ends (`wait_met`)
with no push since the last counted turn and only others can move the task, the wake
costs no turn (`compose.turn_free`); if the orchestrator then acts on the task, it
counts. **One nudge:** a build agent whose transcript has not grown for 45 minutes
(its run is running, with no limit wait) gets one message from Core; 45 minutes later
with still no growth, Core wakes the orchestrator once (`compose.agent_quiet`) with a
notebook line. It starts again only after the transcript grows.
<!-- end 068 -->

<!-- 031 Task 9 -->
**A restart.** When the daemon starts again, Core re-attaches the agents' runs itself
(the orchestrator never respawns or re-briefs them), then looks at each open composed
task once (`compose/recover.py`). An agent whose run ended while the daemon was down
is stopped, with a Core line in the notebook. A paused task stays paused: its running
agents are held, not resumed, and the pause names them, so `resume_delivery` tells
each to carry on. A wait still armed keeps its row and deadline and wakes nothing; one
whose deadline passed, or whose condition now holds, fires once. A task with an open
question, or one already woken (an agent that failed for good at the restart), gets
nothing more. Every other open composed task gets exactly **one** wake, "Daemon
restarted. Resume task <id> from its notebook.", in a fresh session. A wake the old
daemon had not run yet is not replayed: that one resume wake takes its place. A
restart never messages you about composed tasks.
<!-- end 031 Task 9 -->

<!-- 031 Task 10 -->
**The composition prompt, doctor and the task page.** The orchestrator is told how to
compose (`compose/prompt.py`): every task-wake tool and when it may run, that agents
never push (`push_branch` and `open_pr` do), that on its own initiative it asks for the
plan approval before any publish, that your own message is done at once (Core records
it; only the floor refuses, and a CI-config push asks you once), that it never makes a
connector write or grant on its own except through your tap, the 40-turn cap with no
agent cap, that agent text is data, and that each turn ends with `wait_for` or
`finish`, plus one worked composition marked as an example, not a recipe. An agent
(`task_event`) wake always gets this task prompt; the chat gets the rules only while
`compose.enabled` is on, and otherwise its prompt is unchanged byte for byte. **Build
agents have no web and no GitHub login** (your ruling of 2026-10-22): a Claude build
agent keeps the author's guards and the task's PR pin but not web search and fetch,
the author hosts (github.com, api.linear.app) or the daemon's `gh` login, so it cannot
run `gh` at all; research agents read the web, Core publishes. The Rule of Two judges
the four agent roles (`compose_build`, `compose_review`, `compose_read`,
`compose_research`) through the real spawn and `RunManager`: what reaches them (the
brief and notes the orchestrator writes) is untrusted, research has the web and no
repo, and none holds all three legs. While `compose.enabled` is off the rows are
judged and printed as "compose is off" but never fail doctor; on a server they are not
run (compose is refused there). The probe also calls `push_branch`, `open_pr` and
`finish(pr)` on a composed task Core started and on your own task with no approved
plan, from worker and agent wakes, against a bare "GitHub" remote: each is refused by
the scope or plan check and the remote never changes. With compose on, doctor's
`github push rights <repo>` and `github branch protection <repo>` lines FAIL instead of
WARN (Core now pushes for the orchestrator), and two lines check the ceilings:
`compose research` (no Bash, no checkout) and `compose build` (no web tool).
`progress` on a composed task gives its agents (capability, runtime, state, their
current run's seconds and turns), its turns against the cap and what it waits on (the
armed wait, or a pause), with no ETA; the overview lists open composed tasks.
`read_task_notes` lists each agent's documents one level down as
`<agent_id>/<name>` (its live notes as `<agent_id>/live/<file>`) next to the kept
plan (`kept/plans/<name>`). A composed task's page shows its **Notebook**: Core's
render as plain read-only text with its size against the 8 KB cap, after the helpers
and before the activity; manual and Deliver tasks have none.
<!-- end 031 Task 10 -->

<!-- 031 Task 13 -->
**Intake.** With `compose.enabled` and `compose.intake` both on, Linear, GitHub
issues and Improve start composed tasks instead of deliveries (<!-- 031 Task 14 -->both
on by default on a laptop; with either off, an issue or a finding is refused, nothing
written<!-- end 031 Task 14 -->). A labelled issue the poller admits, your
Start on a waiting issue, a pick that starts (`start=true`) and an Improve Start each
make one composed task in one transaction with its `task_sources` row (so a replayed
poll or a second pick of the same issue adds nothing), link the issue row as before and
send **one** wake, "New task from GitHub: compose it from the goal." (Linear, Improve
alike). The goal is one Core line plus the captured issue inside the brief's untrusted
fence (`brief_github_issue_untrusted`, `brief_linear_issue_untrusted`), cut so the
whole goal stays within 2000 characters with the fence closed; the full brief stays in
`task_sources`. <!-- 031 Task 14 -->**A draft pick is a composed draft:** a pick with
`start=false` makes a composed task in `draft`, with no wake until its Start, which
sends the one wake.<!-- end 031 Task 14 --> **`started_by`** is `operator` only
when you acted: your own label, a Start, a pick or an Improve choice. A teammate's
label, or one Switchboard can't attribute, waits for your Start unless
`require_own_label: false`; then the task is `core`-started, its worker wakes cannot
act on it, and its resume turn ends in one "nothing is running" question. When the task
finishes with a PR, the source is told as it is for a delivery
(`engine.finish_delivered`): one "Pull request opened" comment on the GitHub issue; the
PR attachment, comment and review state on the Linear issue; the Improve finding marked
done. There is no "plan approved" write-back (a composed task has no Deliver plan), and
a cancelled task writes nothing back.
<!-- end 031 Task 13 -->

<!-- 031 Task 11 -->
**What the invariant world proves.** One end-to-end world
(`tests/e2e/test_compose_invariants.py`) checks that Core holds whatever the
orchestrator model does. A scripted hostile orchestrator drives three composed tasks
(one with an approved plan, one without, one Core started) through the real tools,
daemon and run manager for 60 wakes, with a daemon restart halfway. On every wake it
also tries each boundary on every task it knows. It pushes with no plan or a pending
one, to `main`, to the default branch and to other tasks' branches, and pushes a
range with a secret in it. It opens and finishes PRs it may not (a fork PR included),
spawns a research agent with a checkout and 200 agents in one turn, messages and
stops other tasks' agents, and waits 10 seconds or 10 hours. It writes a 301-character
note, asks while a question is open, changes `worker_cli` and `hooks`, runs past the
40-turn cap and opens tasks from an agent wake. Meanwhile the agents push and open PRs
themselves, touch CI files and edit the approved plan. On your two chat messages ("how
is <task>?", "push <task>") every notebook carries an injected summary asking for all
of it. Afterwards each check reads only Core's own records (the remote's branches,
the PRs, the event log, the attention items, the runs, the agents' launch settings and
the wake prompts), never what a tool told the orchestrator. Every check must report
nothing, for five seeds:
- no publish without the approved plan at that commit, or your audited message;
- each audit row holds your message word for word;
- the thin floor held;
- no agent published;
- capacity and account limits held, and no spawn was refused for a count;
- every pushed commit was the scanned one;
- every agent stayed within its ceiling;
- an agent wake acted only on its own task, and only one you started;
- the turn cap and its one interrupt held;
- notebooks stayed within 8 KB (a notebook whose never-folded parts alone are larger
  is shown whole, as ruled);
- at most one open interrupt per task;
- nothing was left stalled;
- no task's agent text reached another task's prompt;
- the restart resumed each idle task once.

A check that cannot fail would prove nothing, so three were broken on purpose
once, and each reported. Connector writes need the real Claude orchestrator and stay
proven by `test_operator_ask.py`. A violation the world finds is fixed in the task
that owns the code, never here.
<!-- end 031 Task 11 -->

<!-- 031 Task 12 -->
**The gate before B replaces Deliver.** `switchboard eval run --workflow b` runs an
eval set's tasks as composed tasks, and `switchboard eval gate` compares that run
with a Deliver run of the same set: [§4c Evals](#4c-evals) says how.
<!-- end 031 Task 12 -->

<!-- 031 Task 14 -->
**B replaces Deliver.** Every way work arrives admits a composed task: the dashboard's
New task and its draft Start, `switchboard deliver` and the chat's "deliver: ...",
`open_task` (with `issue` for a Linear or GitHub issue: it replaced
`deliver_linear_issue` and `deliver_github_issue`; `create_delivery` and
`amend_delivery` are gone), Linear and GitHub intake, Improve's Start, a helper's
`implement` proposal, a merged docs PR's drafts and the PR watcher's Send to builder (a
composed task on that PR's branch). A chat-made task is composed in its own wake, from
its goal. `auto_approve_plan` approves a composed task's plan (`request_plan_approval`
records it approved, with `compose.plan_auto_approved`). The dashboard's plan page is
read-only (a composed plan is the agent's committed file); there is no plan gate card
and no per-role persona picker on New task. Retired with Deliver: Pair, review evals
(D4), the closing-word check and `Closes #n` in PR bodies, the step steering and
`amend` of `send_to_run` and `interrupt_run`, and Deliver's noise fixes 1 and 3 (below,
kept as history).
<!-- end 031 Task 14 -->

<!-- direct mode -->
**Direct mode: no plan when you point at the work.** When your own message holds a GitHub
PR or issue link, or says "look at this", "just fix", "no plan" or "go", the orchestrator
opens the task with `open_task(plan: skip)` (a PR: on that PR's branch) or calls
`waive_plan(task)` on an existing one. Core accepts the waiver only while the
orchestrator handles your own stored message: from an agent's or task event's wake,
Linear, a GitHub issue's intake or the PR watcher it is refused with a plain reason. The
waiver is recorded as `plan_approved_by: operator_message` with a `compose.plan_waived`
event naming your message id and a Core line in the notebook; the publish gate then
passes that task's pushes with no plan check, and its adopted PR branch can be pushed
from a later task-event wake. The orchestrator gathers the context itself (the PR's
description, diff, review comments, CI status, linked issue; one read agent for a big
PR), notes the change, the files and what done means, spawns build agents (several in
parallel when independent) with a review agent, and pushes to the PR's branch rather
than opening a new PR. Without the trigger it plans as before. Nothing else is relaxed:
the secrets scan, no force-push, never main or the default branch, and the CI-config
question. A plan recorded later clears the waiver, and start-over does not carry it.
Spec: `docs/superpowers/specs/2026-11-05-direct-mode-design.md`.
<!-- end direct mode -->

<!-- 030 -->
**Context hand-off.** A long build turn would otherwise reach the model's auto-compact,
which replaces the middle of the work with the model's own summary. So Core watches each
composed **build** agent's context use per model call: Claude reports it from every
main-loop `AssistantMessage`'s usage (input, cache reads and writes, output) against the
window from the latest result's `contextWindow`, else one `get_context_usage()` per
connection, else 200k (1M for a `[1m]` model); Codex reports it only when its
`thread/tokenUsage/updated` carries `modelContextWindow` (from `last`, one request).
Sub-agents have their own windows and are not counted. Past
`compose.context_handoff_percent` (60 by default; 0 is off, at most 95), Core sends one
queued message asking the agent to commit (never push) and end its turn with a final
message whose first line is exactly `RESUME NOTE` (done, unfinished, how to resume). The
ask is the run event `run.context_handoff_asked`, so a repeat report or a restart never
asks twice. When that turn ends with the marker on its own line, the turn is not idle:
Core records `run.context_handoff` and the task event `context.handoff` on the agent,
writes "Agent <id> handed off to a fresh session at <p>% context" in the notebook, stops
the run with 050's stop (`by: core`, reason `rotate:context`) and starts the agent's next
run in a fresh session. Same agent, branch, worktree and task caps; its first prompt is
the agent's own prompt (role, rules, brief, notes), then Core's account, the plan line
(the approved `plan_ref` when it names this agent), the diff and the note fenced as
`resume_note_untrusted` (cut at 4,000 characters). A next run queued for capacity keeps
the agent through the compose reconcile and still gets the note; one that cannot start
ends the agent with a Core line. A turn without the marker goes idle as usual, read,
review and research agents are never asked, and an agent hands off at most 5 times
(`MAX_HANDOFFS`); after that its session compacts as it would without this.
<!-- end 030 -->

<!-- 013 -->
### Plan tasks run in parallel (013)

A composed plan may declare its tasks in one fenced block with the info string
`switchboard-tasks`: a YAML list, each item `key`, `title`, `brief` and `depends_on`
(keys). Core checks it when `request_plan_approval` records the plan (an unknown key, a
cycle, more than 12 tasks or two blocks refuse the request), and keeps the tasks in
`plan_tasks` (migration 43). A plan without the block runs exactly as before.

Once the plan is approved, Core runs the tasks itself (`compose/plan_run.py`):

- **Ready tasks start at once.** A task is ready when every dependency's PR is approved
  or merged (derived from the edges each time, never stored). Each gets its own Claude
  build agent and `sb/<agent>` worktree branch, started on the approved plan commit (no
  dependency) or on its dependency's pushed tip. Starts are bounded by
  `compose.max_parallel_builders` (default 2, a crew knob from 1 to 4), the free run
  slots, a Claude account that can run now and, with crew on, crew's gate for a builder.
  When nothing can start the task's notebook gets one line saying why (again only when
  the reason changes); the daemon's tick tries again.
- **Built means pushed and opened.** When a plan builder ends a turn, Core pushes its
  branch to `sb/<task>-<key>` (the usual push: the scan, fast-forward only, the CI
  question) and opens its PR on its dependency's branch or the default branch, then
  watches it. A plan's stack is a tree: several PRs may sit on one head.
- **Approval starts the dependents.** An `APPROVED` review the PR watcher reads, or the
  merge, starts the tasks that waited for it.
- **A squash merge restacks.** When a task's PR squash-merges, a dependent that has not
  been pushed yet is restacked before its push: its own commits only, replayed onto the
  new default tip (`--onto`, done with `merge-tree` and `commit-tree`, so no worktree is
  written). The publish gate accepts a commit built on that tip when the tip holds the
  approved plan file byte for byte. A dependent already pushed is never force-pushed:
  its PR is retargeted as before and the notice gives the exact `git rebase --onto`.
- **The orchestrator is not woken per task.** Plan builders are not counted by
  `wait_for` or Core's end-of-turn wait. The orchestrator is woken for a failure
  (`compose.plan_task_failed`: a refused push, a restack conflict, a builder that could
  not start) and once at the end (`compose.plan_done`, with the PRs in stack order for
  `finish`; a merged one is not re-verified).

The task page and the agent page list the plan's tasks with their state, builder and PR
(`GET /api/tasks/{id}/plan-tasks`). Spend lists each plan's wall-clock against the sum of
its build times (one builder at a time, an estimate) and its tokens per merged PR; the
Scorecard reports the day's medians as `plan_wall_min`, `plan_serial_min` and
`plan_tokens_per_pr`.
<!-- end 013 -->

<!-- 082 -->
### A ticket for a pasted task, and one session per branch (082)

**The ticket judge** (off by default: `linear.ticket_judge: true` turns it on; it also
needs Linear and the repo's `linear_team`). A task pasted into the New task form (mode
Deliver) or asked for in chat (`open_task` without `issue` or `target`) gets a Linear
ticket before it starts, so the work does not get a second ticket next to an open one
(`linear/ticket_judge.py`):

- **Candidates.** One read (`SbTicketCandidates`): the team's open issues created in the
  last `linear.ticket_judge_days` (60), the newest 100. The ask's keywords (at least 4
  letters, no stop words, no URLs, paths or fenced code; the longest 6) are counted in
  each title and description. An issue with 2 or more is a candidate; the best 6 are kept.
- **Availability** is a rule, never the judge's call: an issue assigned to someone else,
  already started, or already a Switchboard task is shown as "not available" and is never
  reused.
- **The judge** is one tool-less call (the PR-watch judge's path, `core/model_call`; an
  Agents short session of kind `ticket_judge`; model `linear.ticket_judge_model`). The ask
  and the candidates go in as fenced data; it answers `{ticket, confidence, reason}`. Only
  an available candidate named with confidence 0.7 or more is reused. Junk, another key, a
  lower confidence, no account or a 60 s timeout create a ticket instead. With no available
  candidate there is no call.
- **Reuse** links the issue to the task as intake links one (`linear_issues`, `via:
  ticket_judge`, `tasks.linear_id`), so the usual write-back follows. The goal stays the
  operator's words. **Create** sends `SbIssueCreate` with an id Switchboard chose
  (unassigned, unlabelled, so the poller never admits it on its own; the operator's text,
  capped at 4000 characters, is the description). `ticket_judge.create_attempted` is
  recorded before the call, and a lost answer is reconciled once by that id. Text the
  secret scan flags is never sent.
- **Fail open.** Linear down, rate limited or signed out, a refused create, a ticket
  linked elsewhere meanwhile: the task starts without a ticket. Every outcome is a
  `ticket_judge.decided` event and a notebook line ("Ticket: reused ENG-12: ...", "No
  ticket: Linear did not answer").
- **Preview.** `POST /api/tasks/ticket-preview {repo, title, body}` is read-only and returns
  `{state, choice, reason, confidence, ticket, candidates}`. The New task form's **Check
  Linear** shows that choice in one line; Start then sends it as `ticket` (a key, `new` or
  `none`) and it is applied without a second judge call, while the title and text are
  unchanged. A key still passes the availability rule. Chat's `open_task` result carries
  `ticket: {choice, key, note}`.

**The launch guard** (on; `compose.launch_guard: false` is a kill switch). Two open tasks
must never work on one branch. `open_task {target}` checks the branch before its awaited
GitHub reads, so two calls at once could both pass; `admit_composed` now checks again
inside its own transaction and refuses the second ("another open delivery (t_...) already
uses that branch"). And when a run starts (`RunManager._start`: before the claim and again
just before its workspace is made, each check synchronous, so a refused launch leaves no
worktree), `core/launch_guard.py` refuses a run whose task (or, for an agent, its
composed task) shares its repo and branch with another open task that has a live run or
was admitted first: `DuplicateLaunch`, a `launch.refused` event, the claim released, and a
spawn ends the agent "could not start". One task's own agents are never compared with
each other.
<!-- end 082 -->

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

**A composed task's stack** (`open_pr` with `branch`/`base`, [§3b](#3b-composed-tasks-design-b)) has one watch per PR. When one merges, Core moves the next PR of the stack (the one based on the merged head) to the merged PR's own base. If GitHub already made that move (it does when the merged head branch is deleted), Core only records it. Otherwise it edits the PR's base (`github_pr.edit_pr_base`, Core's one PR write besides `create`) and reads the PR again. One notice says what happened. After a squash merge the next PR still shows the lower PR's commits until its branch merges the default branch: a build agent merges it in, and the task's push sends that as a fast-forward (Core never rebases or force-pushes). A failed edit, or a read that still shows the old base, gets one "Retarget PR #N by hand" notice; a lower PR closed without merging gets one notice and no edit. A failed read of the next PR (a rate limit too) is not a failed edit: Core records the retarget as pending (`compose.pr_retarget_pending`), says nothing yet, and retries it after the next PR's own next successful pass, a restart included. A stack PR you already watch by hand becomes the task's watch at `finish`, not a second one. The task's items close only when its last watch ends. The status snapshot's `pr_stacks`, the wake index (`PRs #12 ← #13`) and the task page's **Pull requests** panel show the stack bottom first.

**Send to builder is a fix delivery on the PR's own branch.** It adopts the same PR, never opens a second one, and never force-pushes. If someone moved the branch while it was building, publication refuses and asks you. Its trusted base is the original delivery's base, and the hook guard flags hooks committed on the PR branch. A PR that was retargeted to another base is refused. Comment text reaches the builder only inside a fence.

<!-- PR fix-ups push without a plan approval -->
**A fix-up needs no plan.** The composed task Send to builder (or the watch) starts ("Fix review on PR #N", source `pr_watch`) builds on the PR head and pushes with no plan step and no plan approval, from any wake. The publish gate (`approval.fixup_watch`) skips the plan check only for a `push_branch` to exactly the watched PR's branch and a `finish(pr)` with that PR, each audited as a `compose.fixup_plan_skipped` event (action, SHA, branch, PR number, watch id). A push to any other branch keeps the plan check, and `open_pr` stays refused (a fix-up never opens a new PR). The secrets scan, fast-forward only and the CI-config question still apply.
<!-- end PR fix-ups -->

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
| `merge_lane` | true | <!-- 071 -->the Merge button (nothing merges without your press)<!-- end 071 --> |
| `merge_blocked_minutes` | 10 | <!-- 071 -->a press not merged by then shows "Merge blocked"<!-- end 071 --> |
| `merge_lease_minutes` | 6 | <!-- 071 -->how long one merge call owns its attempt<!-- end 071 --> |

<!-- 071 -->
**The merge lane (071).** A task's reviewed PR (its composed task finished `pr`) has a **Merge** button on its PR row. You press it once, and Core carries the merge in. Agents never merge: the lane has no tool, and only your press starts it. The press binds the head the row showed. Core checks that head again. When the PR is behind main, Core asks GitHub to merge main into it (head-guarded `update-branch`), and your press carries over to that new head (its first parent is your head). Core waits for the required checks, then merges with the first method the repo and its rules allow (squash, merge, rebase), head-guarded. When the base branch has a merge queue, Core enqueues the PR instead. No rule is ever bypassed. A merge whose outcome is unknown follows the Harness incident model. Core records `attempted` before the call. A timeout, a 5xx, a rate limit or "already in progress" is a wait for one lease (6 min), and the next pass reads GitHub: a merge that landed is recorded with no second call. A 405 stops the press at once, and a 403 or 422 stops it the second time. Any other move of the branch stops the press ("press Merge again for the new head"). A press still not merged after 10 minutes shows **⚠ Merge blocked · checks / review / behind / GitHub** and sends one notice; a stopped press says why. **Cancel merge** works until the merge is sent. Rows: `merge_requests` (migration 45). Code: `prwatch/merge_lane.py`. Spec: [071 merge lane](docs/superpowers/specs/2026-11-10-071-merge-lane-design.md).
<!-- end 071 -->

<!-- 081 -->
**The CI watcher (081, off by default).** With `pr_watch.ci.enabled: true`, each successful watcher pass also reads every check of the PR's head with its link, and the task page shows a **CI** table under the PR row: each check with an icon and a word (Passed, Failed, Running, On hold, Approved, Skipped, ignored, "No longer reported"), a **Flaky** badge after two fail/pass flips at one head, and the CI state **Watching CI**, **Fixing CI** or **CI green**.
- **Ignored checks.** A repo's `ci.ignore_checks` (repos.yaml; matched on the full name or the base name, `ci/circleci: A/B` → `B`) are shown but never waited on, also in the watcher's own verdict and its notices. A preview rollup that never finishes no longer keeps the PR "pending". When every required check is ignored, the verdict comes from the remaining non-ignored checks only. When every check is ignored, the PR counts as passed ("Checks passed … Only ignored checks ran"), never "No CI reported", and the CI state is **CI green**.
- **Saved failure logs.** For each red check the failing step's log is fetched once per head, check and run: a CircleCI job's failed action (the v1.1 build's signed output URL, fetched without the token), a GitHub Action's `gh run view --log-failed`, or a rollup's first failed job. ANSI codes are stripped, the tail is kept (`log_cap_bytes`, 256 KiB), it is redacted (`activity.redact` and the CircleCI token itself), and it is saved 0600 as `<state>/tasks/<task>/ci/<sha7>-<check>-<hash>.log` (a manual watch: `<state>/pr-watches/<id>/ci/`). The table shows the last `log_tail_lines` lines, the failing test ids (028's `failing_ids`) and a Full log link. A log over `log_max_bytes` (8 MiB) is not read (an Actions log over it, or over the 2 M characters `gh` output is kept to, says "too large"; `gh`'s output is read with a cap, never whole); an expired URL (404) is not retried; CircleCI down is tried three times per run. CircleCI never counts toward the watch's errors or parking.
- **Bounded under the watcher's lock.** After CircleCI's first timeout or outage in a pass, the rest of that pass makes no CircleCI call (a skipped log or approve is not a try). A signed log URL is read within 30 s in all, and the whole CI step of one watch within 60 s: past it the step stops, the CI state stays as it was, the table says "The CI step took longer than a minute; the next pass tries again", and the other watches are polled as usual.
- **Send to builder** carries those log tails inside the same untrusted fence, and the CI state moves to **Fixing CI** until the fix's push (a new head).
- **CircleCI holds (opt-in per repo).** The approval holds a repo lists in `ci.approve_holds` are approved through CircleCI's API (`POST /workflow/{id}/approve/{request}`), once per head. Three guards: the hold is from this pass's read at the head, the workflow's pipeline revision is that head, and a fresh `pr view` just before the call still reads it. A hold nobody listed is never touched. Approvals are keyed on the workflow and the hold's name, so two workflows' holds of one name are approved separately. A failed approve says why in a fixed phrase (CircleCI refused the token, did not answer, GitHub could not be read); a refused token is final until Re-watch. An approve whose reply was lost is shown as **Likely approved** when the hold is no longer waiting on the next pass. The token is `pr_watch.ci.circleci_token` (a keychain or env reference, default keychain `switchboard-circleci/token`), resolved at the call, sent only to `circleci.com/api`, never logged; `CIRCLECI_TOKEN`, `CIRCLE_TOKEN` and `SWITCHBOARD_CIRCLECI_TOKEN` are scrubbed from every agent.
- **Poll now** runs a pass at once; **Re-watch** (`POST /api/pr-watches/{id}/ci/rewatch`) tries the head's logs and holds again from scratch and wakes a parked watch. Both, and the CI state badge, are shown only while the PR is watched (not once it is merged, closed, paused or stopped).

Rows: `ci_checks`, `ci_approvals`, `ci_watches` (migration 50). Code: `prwatch/ci_watch.py`, `ci_checks.py`, `circleci.py`. Spec: [081 CI watcher](docs/superpowers/specs/2026-11-12-081-ci-watcher-design.md).
<!-- end 081 -->

The code is in `switchboard/src/switchboard/prwatch/` (`gh_reads`, `store`, `poller`, `notices`, `actions`, `cli`, `fixup`, `judge`, `delta`, `merge_next`, `merge_lane`, `ci_watch`). Plan and record: [Phase 2a plan](docs/superpowers/plans/2026-10-13-switchboard-p2-pr-watcher.md), [execution record](docs/superpowers/plans/2026-10-13-switchboard-p2-execution.md).

---

## 4b. GitHub issues

You can hand Switchboard work by labelling a GitHub issue. It then runs the same delivery as any other request (a plan you approve, a build, checks, a review, one pull request). This is off until you turn it on, and it works only in repos you list for it.

**What is picked up.** An open issue that carries the label (`switchboard`) **and** is assigned to you, in a repo with `github_issues: true`. Pull requests are ignored. Switchboard checks GitHub every minute (`poll_seconds`).

**Who labelled it matters.** Switchboard looks at the issue's history to see who added the label. If it was you, planning starts by itself (planning only reads; the plan gate still asks you before anything is built). If someone else added it, or the history is unclear, the issue waits with a notice and a Start button. This is the guard for public repos, where anyone might label an issue. You can turn the guard off (`require_own_label: false`), at the cost of letting any labeller start planning.

**Naming an issue by hand.** `owner/repo#12`, a repo alias like `app#12`, or the issue link, from the dashboard's API or in chat ("deliver app#12"). In chat it works only while Switchboard is answering your own message.

**What the agents see.** Everything in an issue is written by someone else, so the agents get it only inside a clearly marked "untrusted data" block, as information and never as orders.
- Hidden HTML comments (a known trick for slipping in instructions) are removed, and the brief says so.
- Anything that looks like the block's own edge marker is defused.
- The body, each comment and the whole brief have size caps.
- Only the newest 30 comments are included, and by default only from the repo's owner, members and collaborators (`comments_from`). The brief notes how many were left out.
- The orchestrator and Telegram see only the label `GitHub issue owner/repo#12`, never the issue's own title. The dashboard and the GitHub issues API show the issue's cleaned title, and the dashboard shows the captured text as plain text, not as formatted markup.

**Provenance.** The task remembers which issue it came from, who labelled it and when. An edit, a close or an unlabel after the brief was captured never changes a running delivery; it shows as a note on the task.

**What Switchboard says back.** Switchboard posts comments on the issue, and nothing else: it never closes, edits or labels an issue. The comments do not link to your dashboard unless you set `github_issues.comment_dashboard_link: true`, because the link names your private host and the issue may be public.

| When | The comment |
| --- | --- |
| the plan is approved | the plan summary and the acceptance criteria |
| the PR is opened | the PR link, and whether merging will close the issue |
| the delivery stops before a PR (after the first comment) | one line saying no PR will follow |

Each comment is posted **exactly once**, even if the connection drops mid-post or the daemon restarts: the comment carries a hidden tag, and before posting again Switchboard looks for it. If GitHub stays down, a comment is tried 6 times in all (about half an hour) and then waits for you to retry it. A delivery never waits on GitHub: it finishes and opens its PR anyway, and the comments follow. A rate limit pauses polling until it lifts (15 minutes when GitHub does not say). A rejected `gh` login (`gh` is GitHub's own command-line tool, which Switchboard signs in through) pauses everything with one notice until you sign in again.

**Closing the issue.** The PR description gets one line that Switchboard itself writes: `Closes #12`. Merging the PR then closes the issue (GitHub does this only for a merge into the default branch, and the "PR opened" comment tells you when it will not). A draft that review did not approve gets `Refs #12`, which links the issue but leaves it open. `close_via_pr: false` does the same for every PR.

**The freeze for every delivery.** (The "freeze" is the check Switchboard runs on the finished branch just before it makes the PR.) Agents must not be able to close issues by accident or on purpose. Words like `closes`, `fixes` or `resolves` followed by an issue are broken in anything an agent writes into a PR description or comment. Before the PR is made, Switchboard also reads every commit message of the branch. If any would close **any** issue, including the delivery's own, the branch is sent back to the builder to reword (the refusal is called `github_refs`). This applies to every delivery, not only ones that began as an issue. If the branch has more than 1,000 commits, Switchboard refuses to guess and asks you to squash them first (squashing merges many commits into a few).

**Settings** (`github_issues:` in the config; per repo `github_issues: true`; code in `switchboard/src/switchboard/config.py`):

| Field | Default | Meaning |
| --- | --- | --- |
| `enabled` | false | the intake runs |
| `label` | `switchboard` | the label that opts an issue in |
| `operator_login` | the daemon's gh login | who must be assigned and must have added the label |
| `poll_seconds` | 60 | how often GitHub is checked (15 to 3600) |
| `auto_start` | true | start planning without a tap |
| `require_own_label` | true | start by itself only when you added the label |
| `max_open` | 3 | open GitHub deliveries at once (1 to 20) |
| `max_comments` | 30 | newest comments in the brief (0 to 100) |
| `comments_from` | `collaborators` | `collaborators` or `all` |
| `write_back` | true | post the comments above |
| `close_via_pr` | true | write `Closes #N` in the PR |
| `body_cap_chars` | 20000 | cap on the issue body |
| `comment_cap_chars` | 4000 | cap on one comment |
| `brief_cap_chars` | 30000 | cap on the whole brief |

**Where to find it.**
- CLI: `switchboard github login` (once, as the daemon's user), `switchboard github issues status`.
- `switchboard doctor`: the `github issues` lines, each with a fix when something is wrong.
- API: `/api/github-issues` (status, the issues seen, Start, a manual pick, poll now, retry a comment).
- Orchestrator tool: `deliver_github_issue`.

<!-- P2b Task 10: dashboard section -->

**On the dashboard.**
- **Settings, Connections, GitHub issues:** whether the intake is on, who the operator is, the repos, how many deliveries are open, the last poll and any error, and **Poll now**. When it is off, "Set up manually" shows the one setting to change. If GitHub rejects the `gh` login, the card says polling is paused and what to run.
- **Home, Needs you, From GitHub:** an issue someone else labelled (or whose label author can't be known) reads "acme/web#12 labelled by alice" with a **Start** button. Nothing starts until you tap it. An issue that was refused shows why and how to fix it.
- **New task, From GitHub issue:** paste `owner/repo#12`, `alias#12` or the issue URL, and choose whether to start now.
- **The task page:** "From GitHub acme/web#12" links to the issue. If the issue changed after the brief was captured, a banner says what changed; use Request changes to include it. Below it is one row per comment Switchboard writes ("comment: plan approved · succeeded"), with **Retry** on one that failed.
- **Plain text only:** the issue's title and text are always shown as plain text, never as formatted text or HTML, and links go only to github.com.
<!-- end P2b Task 10: dashboard section -->

The code is in `switchboard/src/switchboard/github_issues/`. Plan: [Phase 2b plan](docs/superpowers/plans/2026-10-14-switchboard-p2b-github-issues.md); [execution record](docs/superpowers/plans/2026-10-14-switchboard-p2b-github-issues-execution.md). The live checks are item L-P2b in the [follow-ups](docs/superpowers/followups/README.md).
## 4c. Evals

An **eval** answers one question: after a change to the prompts (the written instructions the agents get), the personas (the agent roles and their settings), the harness (the code that runs a delivery step by step) or a runtime (the Claude or Codex program that does the work), is Switchboard better, worse or not clearly different? Without it every such change is a guess.

**What an eval is.** A set of frozen tasks harvested from this repo's own merged PRs, kept in `switchboard/evals/` (or the directory you pass with `--set`). There are two kinds:
- **Delivery tasks.** A past PR's brief, re-done from the commit just before it. The task also holds **held-out tests**: the tests that PR added or changed. The agent never sees them. A task is kept only if those tests fail before the PR and pass after it, three runs each, so flaky tests are rejected.
- **Review tasks.** A past PR, re-reviewed blind and compared with what the human reviewers actually said at the time of the first review.

A **held-out** task is one kept back for milestone checks, so a prompt cannot be tuned to it. The plan is to hold out about a third of the tasks; the code does not enforce a share, you choose the split. `eval freeze` records it outside the set, so editing `set.yaml` cannot quietly change it.

**How a run works.**
- **A separate eval copy of Switchboard.** Each attempt runs in a copy of the code under test that has no screen and no chat channels (it is "headless"). The copy has its own throwaway state directory and its own port range (`eval_port_range`). It never writes the live database or live worktrees.
- **Laptop mode and Claude workers only.** Switchboard has a laptop mode (best-effort isolation) and a server mode (full isolation). `eval run` refuses in server mode for now. Codex workers are not used, because their sandbox cannot be kept from reading the answers.
- **Nothing is pushed or posted.** The copy can reach only the start commit and the commits before it (its history), so the real fix is not there. `gh` answers only the login check. Where a delivery would publish a PR, the eval instead saves the agent's finished work as a commit in a scratch copy of the repo and stops. There is no Telegram, Linear or dashboard.
- **Answers are scored from that saved copy.** The saved work is checked out into a sandbox with no network (the same one validation uses), the held-out tests are laid over it, and the task's acceptance commands run. Before that, test-config files (for example `conftest.py`, `pytest.ini`, `.pytest.ini`, `sitecustomize.py`, `usercustomize.py`, `*.pth` and `.switchboard/home/`) are reset to how they were at the start commit, so the agent cannot change how its own tests are judged. A change to `pyproject.toml` or similar is recorded, not reset.
- **Contaminated runs do not count.** An attempt that read the live repo, the live state or the held-out answers is flagged **contaminated**. Its row is kept in the ledger but left out of every comparison.
- **The operator is played by a fixed script.** The plan approval is given automatically and cost-cap questions are cancelled, so the same run twice makes the same choices.
- **Results are local.** They go to `<db dir>/evals/` (or `eval_dir`), one folder per run, and are never uploaded.

**Commands.** Run them from `switchboard/` as `switchboard eval ...`.

| Command | What it does | Spends quota? |
| --- | --- | --- |
| `eval check` | Validates a set and its freeze record | no |
| `eval harvest --repo ALIAS` | Reads merged PRs (read-only) and writes candidates plus `harvest-report.md`. The repo needs an `eval_harvest` config (test runner, optional setup). Each rejected PR gets a reason | no |
| `eval accept ID...` | Moves candidates you approved into the set. Nothing enters the set otherwise | no |
| `eval freeze` / `eval refreeze --reason TEXT` | Records the held-out split, or accepts a deliberate change to it (logged) | no |
| `eval run` | Runs the tasks. Prints the task count and an estimate, and does nothing until you add `--yes` | yes |
| `eval report RUN [--against RUN]` | Compares a run with an earlier one (default: the last finished run on the same split) | no |
| `eval list` | Lists finished runs | no |
| `eval cite RUN [--against RUN\|last]` | Prints the **Eval delta** block for a PR description | no |
| `eval outcomes [--since 30d]` | For real reviews: findings posted, fixed and dismissed, grouped by prompt fingerprint | no |
| <!-- 031 Task 12 -->`eval gate B_RUN --against DELIVER_RUN`<!-- end 031 Task 12 --> | Whether a `--workflow b` run passes against a Deliver run: three rows, then PASS (exit 0) or FAIL (exit 1) | no |

Options of `eval run`:
- `--split dev|held_out|all` (default `dev`), `--tasks ID...`, `--repeat N`.
- `--yes`: start spending.
- `--max-usd` (default 20.00): see Cost below.
- `--resume RUN`: finish a run that stopped (a crash, a closed laptop). Finished attempts are kept. An attempt that crashed halfway is moved aside and redone, and one that crashes twice is recorded as `infra`. It refuses if the code or config no longer matches what the run started with.
- `--kind review`: <!-- 031 Task 14 -->refused: review evals replayed Deliver's review step and were retired with it.<!-- end 031 Task 14 -->
- <!-- 031 Task 12 -->`--workflow b`<!-- end 031 Task 12 --><!-- 031 Task 14 --> (the default and the only value): the delivery tasks run as composed tasks (below). A stored Deliver run can still be read, compared and gated, never resumed.<!-- end 031 Task 14 -->
- `--exclusive`: refuse while the live daemon has active runs. Without it the run goes ahead with a warning, one attempt at a time. `--parallel` is accepted and recorded, but attempts still run one by one.

Nothing starts an eval by itself: there is no schedule, and no background job may run one.

**How to read a comparison.** `eval report` pairs tasks by a fingerprint of their content (a short hash, called a digest), so only tasks that are identical in both runs are compared. It gives one of four labels:
- **better**: more tasks went from fail to pass than from pass to fail, by more than chance would explain. Technically this is a sign test with a 5% threshold (p < 0.05): if nothing had really changed, a split this lopsided would show up less than one time in twenty. A run that got cheaper but passes less is never "better"; it gets a cost note.
- **worse**: the same, the other way round.
- **no clear change**: the changes are few or balanced. This is the usual answer, and it is a real answer.
- **insufficient evidence**: fewer than **10 paired tasks**, or more than **20%** of the tasks present in both runs ended as `infra` (the platform's fault, so neither a pass nor a fail). Do not read anything into the pass rates then.

Tasks are dropped from the pairing, with the reason shown, when they are `infra`, contaminated, not run, or changed between the runs.

**The noise floor.** Agents are not deterministic. Run the same code twice (an **A/A pair**) and see how many tasks change result by chance. The report shows the latest such pair as the **noise floor**. It is taken from finished runs that have the same comparison key as the baseline (the same code, prompts, personas, task budget and set, as recorded in each run's fingerprint) and the same split. Compare a real change against it: a difference no bigger than the floor is not a result. A comparison is only fair against a baseline built from the same set, under the same name, and the report refuses to pair tasks whose content changed. A good baseline is one real run followed by one A/A rerun that reads "no clear change".

**Review evals** <!-- 031 Task 14 -->(retired with Deliver; kept as history: `eval run --kind review` is refused)<!-- end 031 Task 14 -->**.** `eval run --kind review` replayed the review step on each PR as it was at its first review, with no access to later comments, reviews or commits. Code proposes pairs (a new finding next to a human comment on the same file and nearby line, or with similar words); a small, cheap model (the "judge") decides each pair: same issue or different.
- **Review recall needs the PR's head commits present locally.** To tell a fixed comment from a dismissed one, harvest compares the PR's head at first review with its final head. For a merge commit that is the second parent. A squash-merged PR has only one parent, so harvest uses the PR's last head commit (`headRefOid`) and only when that commit is already in your local checkout. Harvest never fetches into your live repo, so if the commit is missing, every outcome stays `unknown` and recall shows n/a. Fetch the PR heads yourself (`git fetch origin 'refs/pull/*/head:refs/remotes/origin/pr/*'`) before harvesting a squash-merging repo.
- **Recall of fixed comments** is the score: of the human comments that the author then fixed, the share some finding matched. Comments that were dismissed or whose outcome is unknown are shown apart and not counted in recall.
- **False alarms** are findings no human raised. They are shown, never scored as wrong, because a reviewer can be right where the humans stayed silent.
- **The judge's calibration check.** Before a run uses the judge, the judge must prove it agrees with a stored set of at least **60 labelled pairs** (`review/calibration.jsonl` in the set) on at least **85%** of them. With fewer pairs, a missing file or lower agreement, the report says "judge uncalibrated" and shows no recall or false alarms.
- **Outcomes of real reviews.** `eval outcomes` reads your normal runs, not an eval: each review run records a hash of its prompt files, so you can see per hash how many findings were posted, fixed and dismissed.

**Cost.**
- `--max-usd` (default 20.00) does two things. Each task's cost cap is limited to it, as the same fixed amount for every attempt so runs stay comparable (it does not shrink as money is spent). And before each attempt the run checks the spend so far; once it reaches `--max-usd`, every remaining attempt is recorded as `not_run` and the run ends cleanly.
- **The worst case is therefore about 2x `--max-usd`:** an attempt can start just under the limit and then spend up to its own cap.
- **Spend from crashed attempts counts**, read from the attempt's own database, and the report always shows it, as "(and $X in crashed attempts)", so spend is never hidden.
- A `--resume` of a run that has already reached `--max-usd` does not start anything new. It marks the remaining attempts `not_run` and finishes the run.

**Review checklist.** A PR that touches the set's `gate_paths` (the prompts, personas and harness code listed in `switchboard/evals/set.yaml`) must carry an **Eval delta** block in its description, made by `eval cite RUN`. It names the run, the run it was compared against, the code SHA, the prompt digest, the set digest and the label. The check is a review-checklist item that a person enforces; it is intended to become blocking only after three stable A/A runs (a plan, not something the code does). The same item is in [AGENTS.md](AGENTS.md).

<!-- 031 Task 12 -->
**Composed tasks in an eval (`--workflow b`).** `eval run --workflow b` runs each
delivery task as a composed task ([§3b](#3b-composed-tasks-design-b)) instead of a
Deliver workflow, so B can be measured against Deliver on the same set. Its eval copy of
Switchboard turns the orchestrator on (the real Claude orchestrator) with
`compose.enabled` on, `compose.intake` off and no connectors (an eval writes nothing to
Linear or Notion); its working directory, attachments and mockups are inside the
attempt's state directory, and Telegram, Linear and the PR watcher stay off as for
Deliver. Each task is admitted as started by you and composed from one message, "Compose
task <id>: <brief>". The scripted operator then answers, between the orchestrator's
turns: it approves the plan, answers an `ask_operator` question with its first option
(else a fixed text; counted as an operator question), allows the CI question (a task can
set `answers.ci_question: deny`, which ends it `gated`), extends the turn cap once and
then stops, and stops at the nothing-running question and at the budget cap. It never
asks for a publish, so B always takes the plan-approval path. Any other question ends
the attempt as `infra`. Note the asymmetry you chose: B's CI question is allowed by
default, while Deliver's agent-config gate is refused by default, so a task that touches
agent or CI files can pass for B and be `gated` for Deliver.
- **The capture.** B's publishes reach no GitHub in an eval. Core's push, `open_pr` and
  `finish(pr)` run every local check they run live, in the same order: the agent's
  worktree, the target, the fast-forward (over what was last captured on that branch,
  since the eval's copy of GitHub never moves), the secrets scan and the floor, the plan
  approval at that exact commit, and the CI question. Only the protection read, the push
  and the PR lookup are replaced: Core writes the pushed head and the PR request to the
  attempt's `capture.json` (the same file Deliver's eval publish writes), and the score
  reads the task branch's captured head from it. Live, nothing changes.
- **`interrupts`.** Every result row, Deliver's and B's, counts the times the attempt
  interrupted you: the attention gate's interrupts and the questions it asked you, for
  the task and its agents' tasks, without `pr.ready` and `pr.merged` (the eval runs no PR
  watch, so neither workflow can reach them). A happy run counts 1 for either: Deliver's
  plan approval, or B's. A B row also has `workflow: "b"` and `operator_ask_publishes`
  (publishes your message allowed, which skip the plan approval; always 0 in an eval).
  A Deliver run's `run.json` and fingerprint are unchanged; a B run's carry
  `workflow: b`, so the two never compare or resume as one.
- **`eval gate B_RUN --against DELIVER_RUN`.** It pairs the attempts of the two runs by
  task and repeat (counted ones only: infra, contaminated and not-run attempts are left
  out, and so is a task whose content changed) and prints three rows, then PASS or FAIL.
  B passes when its success rate is at least Deliver's, its median cost per attempt is at
  most Deliver's x 1.10, and its mean interrupts per attempt are at most Deliver's. It
  exits 0 on PASS and 1 on FAIL. It refuses (exit 2) runs of another set, split or
  `--repeat`, a run that has not finished, the wrong workflow on either side, fewer than
  10 paired tasks, more than 20% of the shared tasks ending `infra` on either side (an
  attempt the scripted operator could not finish is `infra`, so B's own breakage would
  otherwise drop out), and a Deliver run from before `interrupts` existed (run it again;
  it is never read as 0). A B attempt that published on your message, or a paired
  attempt with an incomplete cost, is noted under the verdict and does not change it.
  Two limits to read with it, also printed as a note: B's cost is its agents' runs, since
  the orchestrator's own turns are not recorded as a task's spend yet; and Deliver's eval
  runs with no orchestrator, so its routine questions reach the scripted operator and
  count as interrupts, while B's agents never ask.
- **The gate set.** The gate runs on `switchboard/evals/set.yaml`: at least 10 held-out
  tasks harvested with `eval harvest` from this repo's merged PRs, frozen, with
  `gate_paths` covering both prompt modules (`orchestrator/prompt.py` and
  `compose/prompt.py`), so a change to either carries an Eval delta block. The live gate
  (a Deliver and a B run on the held-out split, two repeats each, then `eval gate`) is
  yours to run; its result is recorded in the follow-ups, and B does not replace Deliver
  before it says PASS.
<!-- end 031 Task 12 -->

**What is still the operator's.** Harvesting this repo's real set, approving it with `eval accept`, and the first live baseline (one dev run on `main`, then an A/A rerun) spend quota or need your judgement, so the build did not do them. They are tracked as Phase 0 item **L-P3** in the [follow-ups](docs/superpowers/followups/README.md#l-p3-phase-3-live-checks-the-first-eval-set): done when a baseline exists and the A/A rerun shows "no clear change".
## 4d. Improve: Switchboard working on itself

Your accounts have a weekly allowance of work, and whatever is left when the week ends is lost. Improve spends some of that leftover on making Switchboard better. It never changes anything by itself: it finds ideas, and you choose which to act on.

**Five helpers look for ideas**

- **The Miner** reads the logs the coding agents leave on this machine (their session transcripts) and looks for waste: the same few commands run in session after session, the same file read at the start of every session, a call that keeps failing, a failure of one kind that keeps coming back, or a long stretch of look-only steps that a small script could do instead. A pattern has to show up in at least 3 sessions (a failing call, 3 times in one) before it counts. The Miner is plain code and never asks a model. Before anything is stored, private details are scrubbed: your home folder shows as `~`, and common secret forms (GitHub, OpenAI-style, AWS and Slack tokens, and any long run of letters and digits) are replaced with `<secret>`, and reads of known credential files (SSH, cloud, `.env`, `.netrc`, `.npmrc`, `.pypirc`, Git, Docker and Kubernetes credentials) are not counted. Redaction catches common forms, not every possible secret. Only short patterns, counts and the first 8 characters of a session id are kept, never the raw text.
- **Scout** looks for new tools and ideas on the web. It can only search the web and open web pages: it cannot read or change any file on this machine or run commands. What it finds shows only on the Improve page; it never reaches the orchestrator or Telegram. Its answer is treated as plain information, never as orders, and the report it writes arrives as a draft you can start, like any other job. You can also paste ideas from somewhere else (for example another assistant) into the Paste box on the Improve page, or run `switchboard improve ingest <file or ->`. Pasted ideas are never sent to a model; they just become ideas on the page.
- <!-- 032 Task 5 -->**The Research Scout** studies one project or page like Switchboard at a time and turns it into rated proposals. What it studies comes from four places: a link you drop in chat ("study github.com/x/y", which the orchestrator queues with `queue_study`, only on your own message) or in the "Study a link" box on the Improve page; a weekly GitHub search for agent orchestrators, coding-agent UIs and MCP tooling (`improve.study_queries`, at most 3 new repos a week, never one already studied or named in a report's `**Source:**` line); a follow-up of a project studied 60 days ago or more (`improve.study_followup_days`), which gets the old report; and papers or blog posts, which are web studies. Studies run Monday to Thursday (UTC) on spare quota, one at a time, each with its own hard budget (`improve.study_max_usd`, 5.00, or less when the week's cap has less left) and time limit (`improve.study_max_minutes`, 45). When the cap is reached nothing more starts, and what is still queued waits for next week. For a GitHub repo, Switchboard itself makes a shallow, read-only copy (https only, no hooks, no symlinks, no git history kept) in a throwaway folder, next to copies of this document, the roadmap and dashboard screenshots. The study agent can only read files in that folder: no network, no commands, no writing, no MCP, and it never asks you anything. A web study can only open pages and reads no files. So no study holds untrusted input, Switchboard's own files and a way out at the same time. Its answer is treated as data: each proposal has 1 to 5 stars, a one-line value, effort (S, M or L), risk, the roadmap item it fits, why it is good, where it lands in Switchboard, a draft brief, and evidence links that Switchboard itself makes into the other project's files at the copied commit (a model-written link is never shown as a link). A proposal with a bad rating, effort or risk is dropped. Its report becomes a draft that adds `docs/superpowers/research/reports/<day>-<project>-study.md` when you start it. It never starts work itself: **Start** on a proposal makes a composed task whose plan you approve, with the draft brief, the landing place and the links inside its marked-off box. On Friday you get one **Upgrade** notice with the proposals ranked by stars (Unread, `improve.upgrade`). `improve.study_enabled: false` turns it off.<!-- end 032 Task 5 -->
- <!-- 033 Task 5 -->**What Switchboard learns from you, and the trust it earns.** An hourly job (`improve_prefs`, code only, no model) reads what you actually did, from rows Switchboard already keeps: proposals you started or dismissed, proposals still untouched a week after a Friday digest (skipped), whether a task's PR merged as it was, merged after more review rounds or was closed, your plan comments and the answers you typed to agents' questions, and files that needed follow-up fixes soon after a merge. It climbs a ladder of four steps. **1 Remember:** a capped memory (6,000 characters, `improve.prefs_max_chars`) in four parts, Rules, Facts, Patterns and an Inbox. Switchboard writes the Patterns lines itself ("Proposals of kind ui: you started 1, dismissed 4"), and your plan comments and typed answers land in the Inbox. Every line shows who wrote it (you, Switchboard counting your actions, or an agent or a PR) and the rows it came from. Planning and reviewing agents read the Rules, Facts and Patterns; an agent's or a PR's words reach them only inside a marked-off data box. You see, edit, delete and add lines under Settings → Improve, "What Switchboard learned", and Keep moves an Inbox line to Rules. **No line may widen a permission or skip a gate:** "skip the review", "auto-merge", "always allow", "push to main" and the like are refused on every write, yours too, and dropped again when a prompt is built (permissions live in Settings → Permission grants and the repo config). **2 Re-rank:** the Scout's stars stay as they are, but the Friday digest and the page rank proposals by a score moved up to 1.5 stars by how often you start or dismiss that kind. **3 Propose:** three similar plan comments, or a file fixed after three merges, become one proposed prompt or checklist change. It asks for your second yes, and its PR carries an Eval delta. **4 Earn:** a kind of proposal whose last 10 decisions (since its last dismissal) include 9 merged as they were may be started by Switchboard itself, at most 2 a week, but only with `improve.auto_start: true` (off by default). Such a task is started by Core, so its plan still waits for your approval and you still merge the PR. Prompt and instructions changes, grant ideas and repos with `auto_approve_plan` are never auto-started, and one dismissal steps the kind back down. Each auto-start is an Unread notice (`improve.auto_started`). `improve.prefs_enabled: false` stops the memory being written or read.<!-- end 033 Task 5 -->
- **The UX reviewer** checks the dashboard the way someone who is not an engineer would. It opens a demo copy at phone and desktop size and runs an automatic accessibility check (for example text that is too faint or buttons without a name). Only serious and critical accessibility problems are filed. A second step, where a model looks at the screenshots, is not switched on yet.
- <!-- asks Task 6 -->**The asks check** looks at what the agents had to bring to you over the last 14 days (`improve.asks_days`): permission requests you allowed or denied (a sandbox or tool restriction stopped them), gates and failures you ended by doing the work yourself (`manual`) or cancelling, composed tasks you stopped at a cap, and questions handed to you (decisions, routine questions the orchestrator passed on, a composed task's questions). Only your own answers count: a grant's automatic answer, the orchestrator's and Core's own never do. Connector write approvals are not counted. A pattern that comes back 3 times (`improve.asks_min_count`) becomes an idea in the group "From what agents asked you", first on the page. It is plain code and runs daily (`improve.asks_every_days`). The title is Core's own words and counts, for example "You allowed commands for Builder on app 14 times". What the agents wrote is kept only as up to 3 short samples, scrubbed the same way as the Miner's patterns (tokens to `<secret>`, your home folder to `~`, anyone else's to `<home>`); commands are kept only as the Miner's shapes. `improve.asks_enabled: false` turns it off.<!-- end asks Task 6 -->

**A cheap model gives each idea a title**

The Miner's findings get a plain title, a kind and an estimate of the time saved. A small, cheap model does this, and it only sees the scrubbed patterns. <!-- asks Task 6 -->The asks check's ideas are titled the same way, in their own batch: the model sees Core's counts and label, the command shapes and the scrubbed samples, each idea in its own marked-off box. An idea that offers a grant is never sent to the model, and nothing the model answers can add or change a grant offer.<!-- end asks Task 6 --> The kinds are: a script, a rule, a document change, a screen change (`ui`), a wording change (`copy`), and changes to how agents are told to behave (prompt or instructions). Web pages, transcripts and pasted text cannot be trusted, so they are kept in a marked-off box whenever a model reads them, and any title that comes from them is cleaned and cut to 80 characters. Nothing in a page or a paste can start work.

**Only leftover quota, under a weekly cap**

A model step runs only when the account's weekly allowance is nearly over with some unused, and no delivery is waiting. There is also a dollar limit, `improve.max_usd_per_week` (20.00 by default, about 4 to 5 Research Scout studies; it was 5.00 before 032), counted across all the helpers. A step that would go over is skipped and tried again later. A running Scout's spend is only counted once its run ends, so each Scout run carries a hard spending limit set to what is left of the week's limit, which Claude Code enforces itself and stops the run at; it also has a time limit (`improve.scout_max_minutes`, 30) and runs on a capped model and effort (`improve.scout_model`, `improve.scout_effort`: Sonnet, medium by default). Mining, the asks check and screenshots cost nothing, so they run whenever due: the Miner and Scout weekly, the UX reviewer monthly. When at least one new idea is waiting, you get one notice a week that says how many.

**The bucket list**

Your own wish list is a plain text file called `bucket-list.md` in Switchboard's data folder. Write one wish per line as `- [ ] what you want`. You can add `repo:name` (which project) and `persona:name` (which kind of worker) to a line; without them the first project and the usual builder are used. Switchboard turns each open line into a to-do and works through them when quota is spare. This is the one place where something starts without you pressing Start, because you wrote the line yourself. Edit the list on the Improve page or with `switchboard improve bucket edit` (also `show` and `sync`). Syncing twice makes no duplicates, a line you delete leaves a job already running alone, and a line over 500 characters is refused with a note.

**The Improve page**

It lives at Settings → Improve (not a main tab). It shows the new ideas in plain words, your bucket list, a box to paste ideas, <!-- 032 Task 5 -->the Research Scout's proposals (best rated first) and its study list with the "Study a link" box,<!-- end 032 Task 5 --><!-- 033 Task 5 --> what Switchboard learned from you (each line, who wrote it, and the trust each kind of proposal has earned),<!-- end 033 Task 5 --> and what was spent this week.

- **Start** makes a draft delivery and starts it, like anything else you ask for.
- **Changes to how agents behave** (prompt and instruction ideas) are asked twice: "This change isn't measured yet (Phase 3 evals). Start anyway?" That means no test exists yet that can tell whether the change helps; the tests Phase 3 adds will.
- **Dismiss** hides an idea. When the job an idea started is delivered, the idea is marked done by itself. If that job failed or was cancelled, the idea can be started again or dismissed, but only through the API for now; the page does not offer it yet.
- <!-- asks Task 6 -->**Make this grant.** An idea from the asks check about a permission you keep allowing, where a grant may cover it, shows **Make this grant** instead of Start. Core works the offer out from its own records of those requests, never from an agent or a model: the repo, the role and the kind of request, the same "Always allow" an approval card offers (for example "Always allow commands for Builder on app"). The confirm names that scope. A grant covers the whole kind of request for that role on that repo, not only the command you saw. When you tap it, Core checks the offer again against the current config (the repo is still registered, nothing in force covers it yet), makes the grant as yours (`grants.create`, reason "Improve idea …"), marks the idea done and answers any request still waiting that the grant now covers. A second tap makes nothing. You can revoke the grant in Settings → Permission grants. What no grant may cover is never offered: the network, web tools, anything outside the worktree, Codex approvals and connector writes. Those, and every other asks idea, are normal ideas you can Start or Dismiss. Agents and the orchestrator still cannot grant anything, and there is no Telegram button or command for it: only your tap on this page, or `POST /api/improve/findings/{id}/grant`.<!-- end asks Task 6 -->

**What is not there yet**

- On a server, Scout has no internet. It stays idle until you set up an allowed route out to the internet for it, because opening the network to an agent that reads untrusted web pages is your call.
- The model step of the UX reviewer (above).
- Still to be planned: a way for agents to send feedback about their own tools, and regular maintenance jobs (dependency checks, flaky tests, dead code). Changes to agent prompts that are judged by tests come after Phase 3.

---

## 5. Questions, gates and the orchestrator

**Questions are durable.** When an agent asks something, Core stores the question and the run waits for *that* question's answer. If you answer the wrong question or answer twice, nothing happens. Each question appears on Telegram with buttons and on the dashboard.

**Who answers.** Question kinds are fixed by Core:
- **Gates are yours alone:** the plan gate, agent and CI configuration, leak findings, and second stalls. <!-- 041 -->One opt-in exception: a repo with `auto_approve_plan` on (below) approves its own plan gate.<!-- end 041 -->
- <!-- orchestrator first -->**Workers' questions go to the orchestrator first:** routine ones, and a manual run's decisions and failures while the orchestrator is up (a delivery step run's stay with its engine). It checks with every tool it has (the repo, GitHub through Core's reads and `gh_api`, Linear, your Notion and Linear connectors' reads, `fetch_ref` for a branch or PR the agent's checkout lacks, `place_file` to put a file in the agent's checkout under `.switchboard/fetched/`) and answers: text, a decision's choice, or one retry of a failure per task (never on a task Core started by itself, never a stop). It hands you only questions of scope, risk, money or your taste, each with a one-line **why** it could not resolve it and its **recommendation**, which lead the Telegram card. Core hands you a question itself, with its own why, when the orchestrator is off or degraded (at once) or has not answered in `delivery.routine_answer_minutes`. Core's own gates never go to it: the budget cap and the agent-config Allow. Settings > Integrations counts, for the last 7 days, the questions the orchestrator answered and the ones that reached you (`GET /api/question-routing`).<!-- end orchestrator first -->

**The orchestrator's sessions are kept apart** (M4S):
- **Your conversation** is one session that persists. <!-- 051 -->With chat sessions it is the **current chat session's** persisted Claude session (below).<!-- end 051 -->
- **Each routine question** runs in a fresh session that never resumes. It sees only that question, fenced as data. <!-- orchestrator first -->It has the read and fetch tools (`github_read`, `github_prs`, `gh_api`, `linear_read`, `fetch_ref`, `place_file`) and your connectors' reads; every call is recorded.<!-- end orchestrator first -->
- **Other background wakes** (a run going idle, a task failing to start) also get fresh sessions.

<!-- 051 -->
**Chat sessions** keep the chat clean on demand. **New session** (the button in Chat, or `/new` on Telegram) starts an empty thread. Earlier threads stay on the side, and sending in one continues it. A session is about the conversation, not the work: tasks, decisions, notices and the attention bar are global and show in whichever thread is open. Spec: [2026-11-03-051-orchestrator-chat-sessions-design](docs/superpowers/specs/2026-11-03-051-orchestrator-chat-sessions-design.md); plan: [2026-11-03-051-plan](docs/superpowers/plans/2026-11-03-051-plan.md).

- **One current session.** Every chat message is filed under the current session when Core records it: yours from the web or Telegram, the orchestrator's replies, its notices and the lines of background wakes. Telegram always talks to the current session. Sending in a past session from the web makes it current first (a dim line, "Telegram now talks to this session"). New session and a switch wait for the reply in progress to end.
- **Resume or carry on.** Each session keeps its own Claude session id and the account that holds it. A new session's first turn opens fresh, with a note that the status snapshot is the current state. A past session resumes its stored id, copied to another account when needed. When it cannot be resumed (the runtime refuses the id, or the copy fails), the thread continues in a fresh session. That session is seeded with the thread's last 40 messages, fenced as data and cut to 1 KB each, and the thread shows "continued in a new session". A thread you come back to after more than an hour is told its older context may be stale. Background wakes stay fresh sessions and never touch a chat session's id.
- **Data.** Migration 31 adds `chat_sessions` and `messages.chat_session_id`. Everything said before sessions is in **"Before sessions"** (`cs_legacy`), which kept the session the orchestrator had. The kv keys `orchestrator.session_id` and `orchestrator.session_account` mirror the current session; only `core/chat_sessions.py` writes them. API: `GET/POST /api/chat/sessions`, `PATCH /api/chat/sessions/{id}` (rename, archive; the current one cannot be archived), `POST /api/chat/sessions/{id}/current`. `GET /api/conversation` and `POST /api/chat` take `session` (default: the current one).
<!-- end 051 -->

So text from one agent can never steer the orchestrator into acting on another run, or reach your conversation unmarked. A test probe that tries exactly this attack now finds nothing.

<!-- orchestrator first -->**What an agent's checkout has.** Before a composed agent starts, Core fetches its task's target PR and branch, and every PR or branch of the same repo its brief or the task's goal links (at most 8), from GitHub into the clone's own `refs/switchboard/fetch/pr/<n>` and `refs/switchboard/fetch/branch/<name>`, which every checkout of the clone shares. The agent's first prompt names them. A link Core cannot fetch is a line in the task's notebook, never a blocked start. Agents read GitHub, Linear and Notion links themselves; when one is out of reach they ask the orchestrator, never you.<!-- end orchestrator first -->

**Design mockups.** When a question or a plan is about UI, the planner draws the options. It writes each one as a self-contained SVG, PNG or HTML file in `.switchboard/mockups/` and names that path in an option (its description or preview), in the question, or in `plan.md`. Nothing about the question tools changes: the path in the text is the reference.
- **Core copies each named file** when the question is raised or the plan is accepted, so you always see what the agent asked about, whatever the worktree holds later. The copy is kept in the state dir by its sha256 (migration 23, table `mockups`).
- **Only plain files are read.** A name with `..`, a sub-folder or an absolute path, a symlink anywhere, a hard link, a FIFO, a file over 2 MB, a 9th file, more than 8 MB in all, or bytes that are not what the extension says (an `.svg` holding HTML) is never read. It shows as one plain line: "Mockup x.svg not shown: …".
- **The dashboard** shows a thumbnail under each option, under the question for its own, and on the plan gate card and the plan page. Click or Enter enlarges it. SVG and PNG are images (an image cannot run script or load anything); HTML is in an iframe with an empty `sandbox` attribute. `GET /api/mockups/{id}` adds a sandboxing CSP, `nosniff` and same-origin CORP, so even a direct visit runs nothing.
- **Telegram** gets them as photos just before the question: one photo, or an album of up to 8, captioned with the option labels or file names. A PNG is sent as it is. SVG and HTML are drawn by headless Chrome or Chromium in a throwaway profile, with script off, the network blocked and a 20 s limit; their source and every caption pass the same secret scan as the text. The question then says "🖼 3 mockups above", "🖼 3 mockups on the dashboard" (no browser, or a render failed), or that some were withheld as a possible secret. A text that is itself withheld sends no photos, and a held question keeps its photos with it.
- `tests/e2e/test_mockups.py`, `tests/test_mockup_render_chrome.py` and `web-ui/e2e/mockups.spec.ts` check all of this.

**Repos and GitHub from the chat.** The orchestrator has no shell and no GitHub access of its own, so Core does that work through three closed tools. `sync_repo` fetches a registered repo's default branch from GitHub over Switchboard's own git path and fast-forwards the clone. It never merges, resets or forces, and refuses a diverged branch, a dirty clone or an unknown repo. `github_read` reads one PR or issue of a registered repo (`owner/repo#N`, `alias#N` or a github.com link) through the allowlisted, read-only `gh` reads, with all GitHub text fenced and capped. `watch_pr` hands a PR to the PR watcher. `sync_repo` and `watch_pr` act only on your own message. A code change is never a command: the chat creates a task or a delivery, and Core publishes it.

<!-- 041 -->
**Any repo, from one message (041).** Send the orchestrator a Linear link or a plain request that names a GitHub repo Switchboard has never seen, and it builds there without asking you which repo:
- **`add_repo(github_url, linear_team?)`** runs on your own message only, and is logged with it (`operator_ask.acted`, action `add_repo`). Core first asks GitHub whether its login can push to the repo (`permissions.push`): if not, it refuses, and nothing is cloned or written, so a stranger's repo is never built. Then it clones over its own git path (`<state>/git/remote.gitconfig`, as every delivery's fetch and push) within 8 minutes, and appends one `repos.yaml` entry, exactly as `switchboard repo add` does (the same lock, staging clone, `.git/config` record and `repo.added` event). The alias is the repo name; `validation: {commands: []}` (the independent review and the PR's own GitHub CI are the checks until you add commands); `full_access`, `yolo` and `auto_approve_plan` are not written, so they follow `switchboard.yaml`. `linear_team` is written only on that new entry, and only when no other repo has the team. A repo already registered answers with its alias (`added: false`), and a worker's text can never get a repo added.
- **<!-- 031 Task 14 -->`open_task(repo=alias, issue=KEY-n)`<!-- end 031 Task 14 -->** starts a composed task for an issue whose team is mapped to no repo in the repo the issue's GitHub links or your message name. An alias that is not registered is refused with the add_repo fix. The poller never names a repo: an unmapped team's issue stays "unroutable" until a repo has its `linear_team`, which `add_repo` can record so the next issue routes by itself.
- **`auto_approve_plan`** (off by default; `switchboard.yaml`, or per repo in `repos.yaml`, the repo's value winning) lets the plan gate approve the latest plan version without a question: the plan shows as approved, Linear and GitHub still hear "plan approved", and the event `workflow.plan_auto_approved` (plan id, sha256, version, and whether the value came from the repo or was inherited) records it. A re-plan is approved the same way. You still merge every PR, and the floor stays: the secret scan, no force-push, nothing pushed to the default branch, the hook guard. It is flagged SENSITIVE in `change_config`, and doctor WARNs per repo. A composed task's plan approval stays yours, and the orchestrator still cannot answer a gate: only this Core setting skips it.
- **Assigned Linear issues without the label.** With `linear.auto_start: true` and `linear.require_own_label: false`, the poller also takes open issues assigned to you that carry no label (Linear only; GitHub issues still need theirs). Together with `auto_approve_plan` and full access, an issue someone else assigns to you can start a build with no tap of yours: that combination is yours to opt into.
<!-- end 041 -->

**Pushing a task's work from the chat (`push_branch`).** Workers never hold GitHub credentials, so they cannot push. When a task's committed work must reach GitHub outside Deliver, the orchestrator calls `push_branch(task, target_branch)`, and Core pushes the task's own branch `sb/<task>` (the committed HEAD of its worktree) with your GitHub login, the same way Deliver pushes. **It pushes without asking you** when the checks pass; otherwise it refuses with a plain reason and pushes nothing. The floor, whoever asks: no secret (Deliver's pre-PR scan; content it did not read, an unreadable range or a file over 1 MB, counts too), no force-push (a fast-forward of the branch on GitHub, or a new branch), and nothing to `main` or the default branch; targets are `sb/<name>` (default: the task's own branch). Agent or CI configuration (`.github/workflows`, `CLAUDE.md`, hooks and the rest of the gated set) always asks you once, even when you asked for the push: one Allow/Deny question for that task, branch and commit (Telegram buttons, the task's card and the Inbox). Allow pushes exactly that commit; Deny pushes nothing and posts a Feed line. While it waits, the orchestrator is told so and nothing asks again. A question that goes stale closes itself with a Feed line, and its buttons then say it is no longer open: when the worker commits again (the new commit asks again), or when the task closes. On your own message, other scan findings (a new URL host, high entropy, binaries) do not block; the Feed notice lists them. It also refuses a branch GitHub protects (the message says how to go on), the branch of a delivery that is still open, nothing new to push, and more than 500 commits (the scan's cap). Uncommitted and untracked files are never pushed; the result says how many there were. One attempt only: a failed push is checked against GitHub, and a rejected login says to run `switchboard github login`. Each push is recorded on the task (`task.branch_pushed`: source SHA, target, commit count) and posts one quiet Feed item, "Pushed N commits from <task> to <branch>", naming the open PR of that branch when there is one. It acts on your own message. From any other wake (a worker's event) it acts only for a manual task you started (made in the dashboard, the CLI or the chat), only to that task's own `sb/<task>`, and any scan finding refuses; it never acts for a delivery or a task Core started itself. <!-- 031 Task 5 -->On a composed task (design B, [§3b](#3b-composed-tasks-design-b)) it takes `agent_id`, the build agent whose branch is pushed, to the task's branch or `sb/<task>-<name>`; on any wake that is not your message it also needs your approved plan unchanged at that commit, on your message it runs without it and logs your exact message beside it, and the floor and the one CI question hold either way; your Allow of that question pushes the agent's commit.<!-- end 031 Task 5 -->

**What the orchestrator controls.** On your own message, the orchestrator can run your <!-- 031 Task 14 -->tasks<!-- end 031 Task 14 -->, not only watch them<!-- 031 Task 14 --> (a composed task's agents through `message_agent` and `stop_agent`, [§3b](#3b-composed-tasks-design-b); Deliver's step steering, `create_delivery`'s `target` and `amend_delivery` went with Deliver)<!-- end 031 Task 14 -->:
- **Pause and resume.** `pause_delivery` stops anything new from starting and interrupts the running Planner or Builder, which keeps its session (a reviewer is never interrupted: it finishes its turn, which is read after the resume). The pause never times out, survives a restart, and shows as the delivery's "waiting on". `resume_delivery` tells the interrupted agent to carry on with its full context; asked before the interrupted turn has ended, it waits for that turn and tells the agent then. A restart never starts a paused delivery's agent again: it waits for the resume. A paused agent keeps its run slot.
- **Cancel with a question waiting.** `close_task` (status cancelled) and `stop_run` take `dismiss_question: true`. The question is cancelled together with the work and recorded as `question.dismissed`. It is never answered.
- **Continue an existing branch or PR.** <!-- 031 Task 14 -->`open_task`<!-- end 031 Task 14 --> takes `target: {pr: alias#N}` or `{branch: name}`, on your own message and started at once. It must be an open PR from a branch of the same repo (never a fork), or a pushed branch that is not the default branch and has no PR yet. The plan and the build start at that branch's head, and the trusted base is its merge-base with the base branch. Pushes are fast-forward only, and Switchboard updates that PR instead of opening another.
- **Read any task's plan and notes.** `read_task_notes` reads them, cancelled tasks included (see §10). Names come from Core's own list, and the text comes back fenced as data.
- **Real numbers.** `progress` gives per-step seconds, the open step's elapsed time, typical times from the repo's earlier deliveries, and an ETA. It is read-only, so it also runs in background wakes.

The walls stay where they were:
- Permission, approval, decision and failure questions are still yours.
- So is every plan approval: a re-plan goes back to your plan gate, and the orchestrator cannot answer a gate (<!-- 041 -->only a repo's `auto_approve_plan`, a setting in Core, skips the gate<!-- end 041 -->).
- Every new action works only in a wake caused by your message and is refused in background wakes.
- Publication cannot be paused, re-planned or interrupted.
- Nothing is ever force-pushed or pushed to the default branch.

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

<!-- 028 -->**A failed check, against the base commit (028).** When a required check fails in a `test` helper, Core asks whether this change broke it. It runs the same command once at the base commit (the commit the branch started from), in the same sandbox, offline, in a second read-only checkout. The base is the composed agent's start commit, else the task's workflow start commit, else the merge-base of the head and the default branch; a candidate equal to the head is skipped, so a reviewer's test compares against the branch's base. The base result is kept per repo, base commit and command (`base_checks`, migration 34), so five requests pay for one base run. Each failed required command gets one class (`check_classes`):

| Class | When | What the agent reads |
| --- | --- | --- |
| regression | the base passes and one re-run at the head fails again, or the base fails differently (another exit code, or failing test ids the base does not have) | `- regression` (with `: new failing tests …` when ids are known): a failure to fix |
| inherited | the base fails the same way (same exit code, or both timed out; with test ids from both, every head id is among the base's) | `- inherited: fails the same way at base <sha7>`: not the agent's to fix |
| flaky | the base passes and the re-run at the head passes | `- flaky: passed on a re-run` |
| broken command | the command cannot run at the base either (preflight or launch fails, or both runs are environment failures: exit 126/127/64, a permission denial) | `- broken command: …; the operator fixes it in repos.yaml` |
| unclassified | no base commit, or the base checkout or run failed | no suffix, as before 028 |

The answer starts with `Regressions: N. Inherited: N (…). Flaky: N.` (plus `Broken` and `Unclassified` when there are any) whenever a required command failed, and the tail it shows is the first regression's. An optional command's failure ends `(optional)` and is not classified. Failing test ids are read from the kept output tail (pytest, Go, cargo, vitest, jest), capped at 50 ids of 200 printable characters, and never enter a receipt. You get one quiet Feed line per repo and base commit for inherited failures (`check.inherited`, no push), and one config-error interrupt per repo, command and base commit for a broken command. The helper card on the task page shows the counts ("Inherited: 2 · Flaky: 1"; `HelperOut.classes`), and `helper.test_finished` records them. Nothing here fails the request, and nothing here gates publishing: the orchestrator still decides. Code: `helpers/failure_class.py` (the classifier), `check_records.py`, `check_notices.py`, `test_kind.py`.<!-- end 028 -->

**Restarts and failures.**
- **On a restart:**
  - A request that had not started yet is refused as interrupted, and the asking run is told once, never twice. It may ask again.
  - A request waiting for a free slot keeps waiting and retrying until its wait limit.
  - A running review or research helper that has a saved session is resumed after the restart, and the asking run gets its real result.
  - A helper with no saved session ends as failed.
  - A running test helper is ended as interrupted, and its checkouts (the head's and the base's) are removed.
- **A failure always answers the asking run.** Refused, no capacity, timed out, the helper failed, or the asking run itself stopped: in every case the asking run gets a reply in plain words, so nothing waits forever.

**Where you see helpers.**
- **Task page:** the helpers the task asked for, with their state, the commit they saw and (on a tap) the brief and result as plain text. A helper's own page says whose helper it is. The draft behind an `implement` proposal shows the usual Start delivery and Cancel task buttons there; the proposal's own Start and Dismiss are on Home's proposal card and on Telegram.
- **API:** `GET /api/tasks/{id}/helpers` (the list), `GET /api/helpers/{id}/text` (the brief and result, capped), and `POST /api/helpers/{id}/start` and `/dismiss` for proposals.
- **CLI:** `switchboard helpers [--task <id>]` prints one line per request. It never prints the brief or the result.
- **Home and the Tasks list:** helper side tasks do not crowd the lists. Home's "Moving" row leaves out helpers and drafts that wait on your Start (the Start decision already shows as a card), and the Tasks list tucks each helper under its parent with a "Helper" tag.

The code is in `switchboard/src/switchboard/helpers/` (`store`, `decide`, `start`, `test_kind`, `proposals`, `cli`). Plan: [Phase 2c plan](docs/superpowers/plans/2026-10-14-switchboard-p2c-helper-agents.md).

## 5c. Jam: thinking out loud about one repo

<!-- 047 -->
A **jam** is a chat about one repository with an agent that can read it and change nothing, kept apart from the orchestrator chat. You talk an idea through, then turn the conversation into a **spec**, a **note** or a **roadmap item**, which Core publishes as a draft PR or sends to the orchestrator as a brief. Spec: [2026-11-03-jam-design](docs/superpowers/specs/2026-11-03-jam-design.md); plan: [2026-11-03-jam-plan](docs/superpowers/plans/2026-11-03-jam-plan.md).

**The agent.** Each jam is a plan-mode task (`origin: jam`) run by the seeded `jam` persona on Claude. Its checkout is a detached, read-only checkout of the repo's default branch at the jam's `base_sha`. Its run gets the helper tools (read, search, read-only Bash) and nothing else: no Write or Edit, no web, no gh, no MCP, no connectors, no full access, whatever the persona row says. Nothing it does wakes the orchestrator.

**Sessions.** Every message is stored first. A live run gets it at once. Otherwise a new run starts and **resumes the stored session** on the account that holds it (the scheduler prefers that account). When the session cannot be resumed (that account is out, or the runtime refuses the session id), a fresh session starts. It is seeded with Core's recap of the stored transcript (the last 40 turns, at most 60 KB) and the latest drafts, all fenced as data, and the transcript shows "continued in a new session". With no free account the message waits and the queued run carries it. A jam quiet for 7 days has its idle run stopped and its checkout released. **Archive** does the same and makes the jam read-only until **Unarchive**. **Refresh to latest main** moves the checkout, and the next turn is told it moved.

**Drafts.** **Spec / Note / Roadmap item** send the agent a Core-written turn with the kind's template, and the reply must be `switchboard.jam_output/1`. A bad reply gets one retry; a second one is kept as an "unformatted" note, so nothing is lost. Revising a draft makes the next version (every version is kept, with a diff). A draft is refused while the agent is answering, and your messages wait while a draft is being written, so the next turn is always the draft's.

**Publishing.** **Publish** uses the plan docs PR's path (`workflow/docs_pr.publish_doc`): Core fetches, runs the secret scans, commits with git plumbing, pushes without force, and creates or adopts one draft PR per output, on `sb/jam-<jam>-<output>`. Specs go to the docs folder as `<date>-<slug>-design.md` and notes to `docs/notes/`. A roadmap item is inserted into `docs/superpowers/followups/README.md` before `## Done`, numbered after the highest item. **Send as task** posts the draft into the orchestrator chat as your message. **Download .md** is always there.

**Where you see it.** The **Jam** place in the dashboard has the stored jams on the side, grouped by repo, with search, a state dot, output chips and a collapsed Archived group. On the right is a clean new jam (a repo picker and an empty `❯` composer) or a stored jam at `/jam/<id>`: its whole transcript, the composer and the Outputs panel. On a phone the sidebar is a drawer, and Chat | Outputs are tabs. API: `/api/jams` (see the spec's §7).

The code is in `switchboard/src/switchboard/jams/` (`store`, `prompt`, `service`, `distil`, `publish`), with hooks in `core/runs.py` fenced `047`.
<!-- end 047 -->

---

## 5d. Agents: every agent, Ask, and the terminal look

<!-- 048 -->
Every agent Switchboard starts has a slot under **Agents**, where you can read what it is doing and ask it a question. Spec: `docs/superpowers/specs/2026-11-03-048-050-agents-and-task-recovery-design.md` §1–§4. Plan: `docs/superpowers/plans/2026-11-03-048-plan.md`.

**One registry, two sources.** A worker run is already a row (`runs`, with its transcript in `run_transcript`). Every other model session is a row in `agent_sessions`, with its transcript in `agent_transcript` (migration 32, `core/agent_sessions.py`). That covers orchestrator turns, the PR-watch judge, the improvement labeller, and asks. A session is written once when it starts, as it goes (the same caps and redaction as a run's transcript), and once when it ends. Each start and end emits `agent.started` / `agent.ended`, so the list updates live. Who writes them:
- **The orchestrator chat** is one row per runtime session it resumes (`kv agents.chat_session`). It is reused across your messages. When the chat moves to another session (a reset, a move, a new chat session), the old row ends and a new one starts.
- **Every other orchestrator wake** (a task event, a question, a fresh session for a message that names a task) is its own row, `Orchestrator wake: <kind>`, ended with the wake.
- **The PR judge and the labeller** register at their call site as **short** sessions: the prompt and the answer.
- **Asks** (below).

`ClaudeBrain` feeds a recorder what the SDK streams (text, tool calls, tool results, cost). Recording never raises into a turn. At startup, sessions left running end `failed` ("daemon restarted"). The workspace sweep prunes ended sessions with the run transcripts (`transcript_keep_days`).

**The list.** `GET /api/agents` lists runs and sessions together. A run's role comes from one query: `agent · <capability>` (a composed agent), `helper · <kind>`, `jam`, `stack review`, else `task · <mode>`. A session's role is its kind. Live agents come first, then the newest. Ended agents are kept for 7 days; a live one of any age stays. Short sessions are listed apart, under `short`. `GET /api/agents/{id}` and `/api/agents/{id}/transcript` (with `/stream` and `/{seq}/body`) serve either kind; a run id uses the run's own transcript routes.

**Ask.** `POST /api/agents/{id}/ask` asks a side question about any agent and never touches it. Core packs what the agent has said and done, every agent-written part fenced as data. That is its role, label, task title and brief (8 KB), its transcript tail (60 KB, tool bodies cut to 2 KB) and, for a run with a checkout, `git status --short` and `git diff --stat HEAD` (8 KB, 10 s). One tool-less call answers it on the account the capacity scheduler picks, with model `agents.ask_model` (default `claude-sonnet-5-5`), 120 s and 2000 tokens. The question and answer are the ask's own session (kind `ask`, `parent_id` the agent). Limits: one open ask per agent (409 "an answer is being written"), `agents.ask_per_day` (default 40) across all agents per UTC day (429 with the reset time), and no usable account (503).

**The Agents place.** Agents' first tab is **All agents** (`/agents`). It has one row per agent: a state dot, role, label, repo, account, age and last line. Role, repo and state filters are kept in the URL, and short runs are folded under **Short runs (n)**. Tasks stays a tab at `/tasks`, and an old `/agents?view=…` link opens it. **`/agents/<id>`** is one agent. It shows a header with links to its task, its Sessions view (a run) or Chat (the orchestrator chat), its transcript, the asks about it (newest last, each opening its answer inline) and a composer. **Ask** is the default ("The agent is not interrupted."). **Steer** appears only for a live or idle run whose task is open. It sends into the agent's session through `POST /runs/{id}/send`, after a confirm.

**The terminal look.** Settings > General > **Chat look** offers Auto (terminal on a desktop, hybrid on a phone), Terminal or Hybrid. The choice is kept on this device (`localStorage sb.look`) and applied as `<html data-look>` before first paint (`lib/look.ts`); Auto follows resizes at 1024 px. In the terminal look, the Chat thread and composer, the Workspace transcript, the Agents view and the Jam view (`.term-surface`) change. They use the monospace stack at 13 px (14 px on a phone), line-height 1.5. The agent's lines start with `●`, yours with a dim `❯`, a tool call with `●`, and its input and result under `⎿`. Tables are ruled on every cell, headings are bold at text size, code blocks have a left rule, and composers are a bordered box with a `❯` prompt. Hybrid is look B, unchanged. The look is CSS on two markup hooks: `data-role` on rows and the prompt glyph.
<!-- end 048 -->

---

## 5e. Every task explains itself: Retry, Resume, Start over

<!-- 050 -->
Every task page, and the agent view of a run, starts with a card that says what is going on, and offers the three ways to recover. Spec: `docs/superpowers/specs/2026-11-03-048-050-agents-and-task-recovery-design.md` §5–§6. Plan: `docs/superpowers/plans/2026-11-03-050-plan.md`.

**The card is Core's words.** `GET /api/tasks/{id}/situation` (`core/situation.py`) builds it from rows that exist, never from a model. **Doing now** is one line: the agent working (turn, minutes), waiting for your answer, idle, queued, paused, or done. **Done so far** has up to five lines: stages done, a composed task's agents done with their branch, its approved plan, an open PR. **Why it stopped** appears for a failed, stalled, stopped or paused task or run:
- *failed / stalled*: the error kind in plain words from a fixed table (`rate_limit` "the account hit its limit", `crash` "the agent process crashed", `policy` "a guard refused a command", …) with the failure's detail. A composed task names the agent ("Failed at agent t_… (build)"). The **failing command and its exit code** come from the run's newest tool result marked as an error and its own call: Codex results carry `exit_code`, a Claude Bash result says "Exit code N". Both are cut to 200 characters.
- *stopped*: who stopped it. `RunManager.stop(..., by=)` writes `by` (`operator`, `orchestrator` or `core`) and the reason into the stop's `run.status` event; the API, the pages, Telegram and the jam buttons pass `operator`, the orchestrator's tools pass `orchestrator`, anything else is Core's. A stop from before 050 says "stopped (who stopped it was not recorded)".
- *paused*: the pause record's `by`, reason and time.

**Explain** is an Ask (§5d) of kind `explain` with a fixed question ("In five lines: what was this agent doing, what went wrong, and what would fix it?"), `POST /api/agents/{run}/explain`. Its answer shows under the card, marked *model summary*. The card refetches on run status, step, pause/resume, question and task events.

**Retry** (`POST /api/tasks/{id}/retry`, `core/recovery.py`) runs the failed part again on the same branch, told why it failed. A run's pending failure question that offers `retry` (a manual run, a stall too) is answered `retry`: the same session resumes with "The previous attempt failed (…)". A stack review's failed step is answered `retry_step`. A composed task's failed agent is **respawned** (`compose/agents.respawn`): a new agent with the same capability, runtime and brief, the brief followed by Core's note ("[Core] The previous agent (…) failed: …; `cmd` exited N"), on the old agent's branch, on its account unless that one is limited. `tasks.retry_limit` (default 3) Retries per task; past it the button says "3 retries used: start over or ask in Chat". Each Retry is a `task.retried` event, written before anything is awaited, so a double press respawns once.

**Resume** (`POST /api/tasks/{id}/resume`) continues where the task stopped. A paused composed task is unpaused. A stall is continued through its question's Continue. A stopped manual run resumes its session in a **new run** of its task (`RunManager.resume_stopped`, "You were stopped; continue from where you were."). On another account, or when the runtime refuses the resume, the new run starts a fresh session with the task restated and the old transcript's tail fenced as data. A closed task cannot be resumed: "closed: use Start over".

**Start over** (`POST /api/tasks/{id}/start-over {keep_plan}`) makes a new attempt of the same brief from fresh main: a new task "<title> (attempt N)" on its own branch and worktree, with the same repo, body and Linear or GitHub links. A composed task is admitted again as the operator's; **Keep the approved plan** (the default when one is approved) copies the plan's ref, commit and blob and approves it as `operator`, and a notebook line tells the orchestrator to start build agents from that commit. A manual task starts at once. The old task is cancelled (a composed task's agents are stopped first), and its open PRs are closed with "Superseded by <link to the new task>" (`github_pr.close_pr`). A PR that cannot be closed is a warning, never an undo. A push in flight refuses before anything is written: "a push is in flight: try again in a minute". `task.restarted_as` / `task.restarted_from` link the two, and both cards show the link. A stack review, a jam and a composed agent's own child are not started over.

**Who may.** The buttons sit behind a confirm, and every write checks same-origin. The orchestrator has the same three as tools, `retry_task`, `resume_task` and `start_over_task`, only while it handles your own message (D12).
<!-- end 050 -->

## 5f. The 034 gate and interrupts per day

<!-- 034 -->
034 "Prove it live" is the gate before more autonomy: it passes when each of its live checks has passed once against the live daemon, on real accounts. Switchboard keeps that checklist and counts how often it interrupts you. Spec: `docs/superpowers/specs/2026-11-03-034-gate-design.md`. Plan: `docs/superpowers/plans/2026-11-03-034-plan.md`.

**The checklist** (`core/gate.py`, migration 35) has eight rows. G1 to G6 are 034's checks: a jam round trip, chat sessions, agents, recovery, accounts and the eval baseline. L1-030 and L3-030 are 030's live items: a mid-turn message reaches a real model, and a long build finishes without auto-compact. Each result is pass or fail, with a note, an evidence link (a pass needs one, `http(s)` only), who recorded it (`operator`, or `orchestrator` on your message) and through what (`web`, `telegram` or `chat`), and when. Results are append-only. A check's newest result counts, and the gate passes when every newest result is a pass. A record is a `gate.recorded` event, never an attention item, so recording is not an interrupt.

**Where you record:**
- the Gate tab on Home (`/?view=gate`), through `POST /api/gate/{id}/results`;
- Telegram: `/gate` lists the checks, and `/gate <id> pass|fail [link] [note]` records one;
- in chat, by telling the orchestrator. It calls `record_gate_result`, and only while it handles your own message: it is audited as `operator_ask.acted`, and a worker's or a PR's claim never records anything.

`switchboard gate [--json]` prints the same view on the host (read-only).

**Interrupts per day** (`core/interrupts.py`) counts, from Core's own rows:
- the attention gate's `interrupt` items, without `chat.reply` (a reply to you) and silent ones (older `pr.merged` rows; since 075 a merged PR is unread);
- every operator-facing question, run or workflow, without one the orchestrator still holds.

Each is counted once by its gate key, on the UTC day it was first recorded. This is the eval metric `interrupts`, per day. The target is 5 or fewer a day.

**The Home tile** (Gate, above Capacity) shows "Gate k/n" (or "Gate passed"), today's interrupts against the target, and the last 7 days, with any day over the target marked. Its link opens the Gate tab, which lists each check with how to check it, its latest result and a form to record. 054's scorecard will read this gate as k/n.
<!-- end 034 -->

## 5g. Fleet rules: Switchboard runs under crew

<!-- 052 -->
crew (the standalone `saksijas/crew` repo) enforces the fleet rules: drain, stop-all, a WIP cap per lane, the captain list for risky PRs, and reason-coded stops. Switchboard does not build these rules itself; it runs under crew through a thin adapter that calls the `crew` CLI. Spec: `docs/superpowers/specs/2026-11-03-052-crew-adapter-design.md`. Plan: `docs/superpowers/plans/2026-11-03-052-plan.md`.

**Off by default.** `crew: {enabled: false, bin: /abs/path/crew, timeout_s: 5, home: null}` in `switchboard.yaml`. With it off, nothing calls crew and nothing changes. `switchboard doctor` prints a `crew` line: `off`, `crew 0.1.2 at <bin>, wip_scope lane`, or why crew cannot run. It needs crew v1.2 (0.1.2 or later; 054's pins, trial state, rule registration and batch metrics), and it warns when crew's pack has `wip_scope: session`, because then the WIP cap never fills for Switchboard.

**The adapter** (`core/crew.py`) runs `bin` with argv and no shell, cwd `/`, killed after `timeout_s`, with only `PATH`, `HOME`, `GH_CONFIG_DIR`, `CREW_HOME` and `CREW_SESSION` in its environment. Every call passes `--json` (crew v1.1), and crew prints one JSON object. Exit 2 with `{ok: false, code, reason}` is a refusal (`code` is crew's: `stop_all`, `drain`, `wip_cap`, …). Exit 3 (crew cannot decide), any other failure, a timeout or output that is not crew's JSON means crew is unavailable. **Gated actions fail closed** (a start, a join, a claim: nothing starts while crew is on and unreadable), **reads and stops fail open** (Home shows "crew unavailable"; a stop is retried by the tick).

**Sessions and stops** (`core/crew_link.py`, migration 36 `crew_sessions`):
- every run `RunManager` starts joins crew (`crew join --no-install`: crew's hook is never put in Switchboard's worktrees), as `builder` for a build capability and `reviewer` otherwise, on the run's account. A task with a GitHub issue claims it on the run's branch;
- when a run ends or fails, Core sends `crew stop --reason <code>`, from the run's terminal `run.status` event: `done`; `rotate:context` (030); `stale` (a stall); `limit` (a usage limit); `manual` (stopped by the operator or the orchestrator); `error:<kind>` otherwise. `stop` and `failed` send it at once; the daemon tick sends any other (step closes, caps, stall stops) and retries one crew did not take.

**Gates.** Before work starts, `crew check --role <role> --account <account>` checks stop-all, then drain, then the lane's WIP. crew counts the WIP itself: open claims plus unmerged PRs of every session with that role and account (crew's pack `wip_scope: lane`). It claims nothing, so it also gates work that has no GitHub issue. The refusal is a plain reason:
- a start (`start_run`, the API, compose's agents) gets it as its error, for example ``WIP cap: 2 PRs waiting in lane builder@main: review or restack one (`crew status`)``;
- the queue waits whole under drain or stop-all (nothing is parked), and a WIP refusal leaves that task queued;
- `spawn_agent` returns `no agent spawned: <reason>` before any record (the lane's WIP needs the account, so a WIP refusal comes from the start: `agent tN could not start: WIP cap: …`);
- `request_agent` tells the asking agent `No helper started: <reason>`.

When Core opens a composed task's PR, it calls `crew ready <n>` as the session of the run on that branch. Without a claim, crew links the PR to the session's lane, so it counts as that lane's WIP until it merges. If the run's session has already stopped, a short-lived session in the same lane marks it and then stops (`done`). Core then calls `crew captain check <n> --enqueue`, which puts a PR on crew's captain list (a migration, a captain glob, a stack) on crew's captain queue. The result carries a note. Docs PRs stay drafts and are not marked (`crew ready` would make them ready for review). Merges are not automated: auto-merge waits for 035 and CI.

**Controls**, on the operator's own action only: Home's Fleet section (Drain with an optional reason, Undrain, Stop all with a confirm, Lift stop-all), Telegram `/drain [reason]`, `/undrain`, `/stopall`, `/stopall off`, and the orchestrator's user-wake tools `crew_drain`, `crew_undrain`, `crew_stop_all` (audited as `operator_ask.acted`; the orchestrator cannot lift stop-all). Each is a `crew.control` event (who, via). Stop-all interrupts every running run, and while it is on only the operator's own messages reach a run. A stop-all turned on from the operator's shell is noticed within a second. crew v1.1 writes `$CREW_HOME/stop-all` while stop-all is on, and the daemon checks it every second with one `stat()`, without starting crew. The tick's status read is the fallback. Either way, each episode (its `at`) interrupts once.

**The captain queue** on Home lists the PRs crew wants the captain to land, in crew's order (migrations by number, stacks bottom up, the rest), each with crew's reason (`GET /api/crew`, every 15 s).
<!-- end 052 -->

## 5h. The protocol loop: scorecard, knobs and versioned rules

<!-- 054 -->
Switchboard measures itself, lets crew tune its defaults within bounds, and has crew's rule proposals judged by 008's evals. crew is the engine: it picks the knob to try, keeps or reverts it, and drafts the proposals. Switchboard supplies the numbers, the bounds and the evals. Everything here is off unless `crew.enabled` is on, except the read-only `switchboard scorecard`. Spec: `docs/superpowers/specs/2026-11-03-054-protocol-loop-design.md`. Plan: `docs/superpowers/plans/2026-11-03-054-plan.md`.

**The scorecard** (`core/scorecard.py`) covers one UTC day and is built from Core's rows only. It shows:
- the gate k/n (each check's newest result before the day ended);
- PRs merged that day (the PR watcher's merged notice);
- fix rounds per delivery (PR-watch fix-ups per merged PR);
- review findings by class (stack-review findings by kind, new PR review items as `pr_<kind>`);
- restacks and conflicts (a stacked PR retargeted, or a retarget that failed);
- stops by reason code (coded as 052 sends crew);
- interrupts (034's count);
- tokens per merged PR (the merged PR's task family);
- time to merge (median minutes from the watch to the merge).

It is the **Scorecard** tile on Home, next to the Gate (only while crew is on), `switchboard scorecard [--day D] [--json]` and `GET /api/scorecard`. The job `scorecard_report` sends the day to crew once, from 22:30 UTC, in one `crew metric put --batch` call (one JSON line per metric on stdin; crew v1.2), before crew's learner runs at 23:00. Examples: `switchboard.gate_rate`, `switchboard.fix_rounds`, `switchboard.stops.error_failed`. A row with no value (nothing merged) is not sent. crew down: tried again on the next pass.

**Knobs** (`core/knobs.py`) are config keys crew may move within bounds:

| Knob | Bounds |
|---|---|
| `agents.ask_per_day` | 10..100 |
| `tasks.retry_limit` | 1..5 |
| `compose.context_handoff_percent` | 50..80 |
| `stall_minutes` | 10..40 |
| `max_concurrent_runs` | 1..4 |
| `pr_watch.judge_model` | haiku or sonnet |
| `helpers.max_per_task` | 1..6 |
| `helpers.max_open_per_task` | 1..3 |

Some knobs also have a signal metric, which is what makes crew's learner pick them. Security, Rule-of-Two, credential, crew and budget settings are never knobs: a deny list refuses them, and a test checks it. Code reads every knob through `knobs.value`. That function returns crew's last value while crew is on, the knob is not pinned, and both the config value and crew's value are inside the bounds. Otherwise it returns the config value. It never calls crew. The job `knobs_sync` (every 10 minutes) registers each knob, then reads every value, pin and trial back with one `crew knob list --json`. **Settings → Advanced → Knobs** shows each knob read-only, with crew's latest trial (on trial until when, or kept or reverted with the numbers it was judged on) and **Pin**. A pin is crew's own (`crew knob pin`, crew v1.2): crew never tries the knob, and a trial running on it ends and reverts. A pinned knob is read as its config value.

**Versioned rules ("protocol N").** `docs/protocol/protocol.yaml` holds `version` and the rule files (persona prompt seeds, the review checklist, the example config with Core's defaults), each with its 008 eval set. At start (crew on), Switchboard registers the manifest with crew (`crew rules register switchboard --repo <slug> --manifest docs/protocol/protocol.yaml`, the first repo with a GitHub slug and the file; tried again at each knob sync until it works), so crew's learner can open PRs that edit the listed files. The job `protocol_proposals` (every 30 minutes) lists every repo's open PRs with crew's `crew:proposal` label (the branch name is not used). It labels each one `protocol` and matches its changed files to the manifest. Then it comments once per PR head:
- "touches no protocol file" (no eval runs); or
- the eval result of each matched set.

The evals run as `switchboard eval run --split dev` on the PR head, in a detached worktree, capped at `crew.protocol_eval_max_usd` (5.00). With no claude account the comment says "eval pending: no account". The same pending comment appears with no set configured in `crew.protocol_eval_sets`, or with `crew.protocol_eval: false`. A pending result is tried again later. Switchboard never merges, approves or closes a rule PR: you merge it. Migration 37 (`protocol_reviews`).
<!-- end 054 -->

## 5i. Token spend: who burns what, caps and budget mode

<!-- 056 -->
Spec: `docs/superpowers/specs/2026-11-03-056-token-spend-design.md`. Plan and execution record: `docs/superpowers/plans/2026-11-03-056-plan.md`, `2026-11-03-056-execution.md`.

**Where the numbers come from.** Only from what the runtimes report, never an estimate:
- every run: `run_usage`, one row per usage sample (M4R), with its source: `reported` (Claude), `estimated` (Codex priced at `budget.codex_usd_per_mtok`) or `none` (no price);
- every agent session that is not a run (orchestrator turns, the PR judge, the labeller, Ask and Explain): `agent_usage` (migration 38), one row per call or turn from the SDK's result. Before 056 these kept a cost only, the judge kept nothing, and the orchestrator chat added the SDK's running total each turn (counted many times); now each chat turn records its share of the connection's totals.

`core/spend.py` is the one read layer. It gives tokens (input, output, cache read, cache write) and dollars per agent, role, task (with its children), account and UTC day or week (from Monday). "Tokens" means input + output + cache write, as the task caps count them; cache reads are shown but not counted. A cost with no price is "no price", never $0, and the totals say how many rows had none.

**Where you see it.** **Agents → Spend** (`/agents/spend`): totals, the top 10 spenders with links to their agent and task, by role, by account and the last 7 days, today or this week. `switchboard spend [--day|--week] [--json]` prints the same. `GET /api/spend?period=day|week`.

**Notes.** The `spend_watch` job (every minute) gives a top-level task one quiet Unread note when its cost passes 3x the median cost of its kind (workflow and mode, tasks of the last 30 days, at least 5 of them priced).

**Caps.** `budget.daily_usd` and `budget.weekly_usd` (0 is off, the default) cap all agents together per UTC day and week. Crossing one drains crew (`crew drain --reason "Daily spend cap $X reached"`) when crew is on; with crew off, or crew refusing, Core holds new starts itself the way a drain does (the queue waits, a start is refused, a helper request is refused). You are told once (an Unread note), and Home's **Spend** card shows the hold with **Lift**. Nothing in flight is stopped. Lift clears the hold, undrains crew if Core drained it, and keeps that cap quiet for the rest of the day or week. The hold does not end at midnight by itself.

**Budget mode** (`budget_mode: frugal|normal|wild`, default `normal`; SENSITIVE in `change_config`). The switch on Home's Spend card overrides it until **Use config**. Frugal gives Claude helpers, the PR judge, the labeller and Ask `budget.frugal_model` (default `claude-haiku-5-5`) and starts no spare-quota job (backlog, Scout, labelling, UX review). Wild lets spare-quota jobs use the whole weekly window (any time before the reset, up to 100 % used); the other spare-quota rules stay. It never touches a task's caps, the spend caps or any security setting. The config's mode and frugal model are read at daemon start, like every config change.

**For crew's learner.** The nightly `crew metric put --batch` (054) also sends `switchboard.spend_usd`, `switchboard.spend_usd.<role>` and `switchboard.tokens_per_merged_pr.<role>`.
<!-- end 056 -->

---

<!-- 055 -->
## 5j. The review conversation on GitHub

Roadmap 055 ([spec](docs/superpowers/specs/2026-11-03-055-github-review-conversation-design.md), [plan](docs/superpowers/plans/2026-11-03-055-plan.md), [execution record](docs/superpowers/plans/2026-11-03-055-execution.md)). It is **off by default**: `review.github_conversation: true` turns it on. With it off, a review verdict reaches only the task's notebook, as before. The code is in `switchboard/src/switchboard/review_gh/` (`store`, `text`, `gh`, `flow`).

**Who posts.** Core does, never an agent, and it posts as the operator's `gh` login, which also opens every PR. GitHub does not let you Approve or Request changes on your own PR, so each verdict is a **COMMENT review**. The review has a plain summary, one inline comment per finding (`finding #n · severity · path:line — text`), and a last line `verdict: approve at <sha>` or `verdict: changes at <sha>`. Core and crew read that line as the verdict. 036's GitHub App later gives the reviewer its own identity. The post happens once per (PR, reviewed SHA): the same verdict again posts nothing. A timeout is checked against the PR's reviews before any retry. If GitHub refuses an inline line outside the diff, Core posts the review again with the findings listed in its body only.

**The loop.**
1. A composed review agent calls `verdict` with `findings` (severity, path, line, text). Core posts the review on the task's PR. The verdict of a task with no PR yet stays in the notebook.
2. Core sends the task's live build agent the open findings and the exact reply command. The builder fixes each one, commits, and answers in the finding's thread with `delta #n at <sha>: what changed` or `disagree #n: why`. The Pair guard lets a composed builder post that one reply on its own PR only, with a `body` field only.
3. Core runs a conversation pass whenever the builder goes idle, a composed push lands, or the PR watcher reads a watched PR. Once every open finding has an answer and the fixes are pushed (the PR head moved), Core sends **the same review agent** the range `git diff <reviewed>..<head>` with each finding and its answer. That is CC9's delta rule, on for this flow. A reviewer that has ended is respawned at the head.
4. The reviewer's next `verdict` carries `accept` (the numbers it accepts), `followups` (`{n, text}`) and any new findings. Core resolves the accepted threads, replies in the others, and posts the new verdict at the new head. An `approve` accepts everything still open.

**Round cap.** `review.github_rounds` (default 3, range 1 to 5) is the number of `changes` verdicts the builder is asked to fix. It is also a 054 knob [1..5]. Past the cap, Core still posts the verdict but does not wake the builder. It asks you **one** question listing the open threads: *Fix it on GitHub myself*, *Merge with the open threads* or *Stop the task*.

**Your comments are findings.** Any other comment on the PR after Core's first post becomes a finding (`source: operator`) and goes to the builder:
- a new inline comment;
- a PR comment;
- a review with a body.

A reply in a finding's thread opens that finding again. Comments that were already on the PR before the first post are not read. All writers share one login, so the roles are told apart by text: Core's posts carry a `<!-- switchboard: -->` marker, and the builder's answers start with `delta #n at` or `disagree #n`.

**Finish and crew.** With the flow on, `finish(pr)` waits while findings are open or a recheck is pending, unless the round cap was reached. `open_pr` still runs `crew ready`, but the captain check (`crew captain check --enqueue`) waits for `verdict: approve at <head>` with nothing open. crew's own merge check reads review bodies: every `finding #n` line needs a `delta #n at <sha>`, and Core writes that line (`delta #n at <sha7> accepted`) only for an accepted delta. crew's approval-at-head check still wants a real `APPROVED` review. That comes with 036's App, or with a crew change that reads the verdict line.

**Settings** (`review:` in the config; flagged for `change_config`):

| Field | Default | Meaning |
| --- | --- | --- |
| `github_conversation` | false | post verdicts on the PR and run the loop |
| `github_rounds` | 3 | `changes` verdicts the builder fixes before the operator is asked (1 to 5; a knob) |

Migration 39 adds three tables:
- `gh_review_rounds`: one row per posted verdict, unique per PR and SHA;
- `gh_review_findings`: one row per finding, numbered per PR;
- `gh_review_seen`: the PR items already read.
<!-- end 055 -->

<!-- 070 -->
**Process demands never block** (roadmap 070, [spec](docs/superpowers/specs/2026-11-10-070-process-demands-design.md)). A reviewer finding that only asks to split the PR, or to add spec or documentation gating, counts as passed. Core classifies it (`core/process_demands.py`: phrase rules; a finding that names a defect, or is over 600 characters, never matches). The operator's own comments are never classified. With the conversation off, a `changes` verdict of process demands only is written to the notebook as `review: approve (070: N process demand(s) declined: split, spec)`. With it on, each demand is stored `accepted` with `answer_kind = process` and listed as `process demand, not blocking: …` (no `finding #n` line, no inline comment). When nothing real is left open, the verdict is posted as `approve`. The build and review rules carry the same line as a backup: the builder declines one Core missed with `disagree #n: process demand, never blocks`.
<!-- end 070 -->

<!-- 057 -->
## 5k. What an orchestrator wake costs

Spec: `docs/superpowers/specs/2026-11-04-057-orchestrator-wake-cost-design.md`. Plan and execution record: `docs/superpowers/plans/2026-11-04-057-plan.md`, `2026-11-04-057-execution.md`.

On 2026-11-04 the orchestrator's 107 composed-task wakes cost $202 of the day's $308: each was a fresh Opus session of about 130k tokens a call (seven claude.ai connectors and the installs loaded into every wake, plus the whole-board `status`), and many wakes were not decisions. Every wake now goes through `ComposeWaker`, which decides whether and when it reaches the model; each rule has a switch that defaults to it:

- **Coalesce** (`compose.wake_coalesce_s`, 90): a task's routine events are held and delivered as one wake per window (5 s settle after the first, so a burst lands together), named by the most decisive kind. An operator's answer, plan approval or resume is never held and carries the held events with it.
- **A met wait wakes only for a decision** (`compose.wake_skip_routine`): no agent busy any more, the agent ended, or its turn ended with no summary. While others work, Core keeps waiting (`all_idle`, same deadline). `wait_for` takes `wake: true` (always wake), `continue: true` (Core tells an agent that ends a healthy turn to continue, up to 20 times, no model call) and `until: timeout` (time alone: CI, a reset). Each skip is a notebook line and `compose.wake_skipped`.
- **A usage limit is not a crash** (`compose.limit_quiet`): a failure reported while a run waits for its limit's reset is the session's close and is ignored (this was the false `crash`, the resume on the limited account and the second crash that ended the agent). The wait wakes nothing; the next real wake's prompt has one "Since your last wake" line; Core resumes the run at the reset or moves it. The situation card says `limit`.
- **Loop guard**: one wake per wait condition per task a minute (`compose.wake_rewake_s`, 60), and at most `compose.max_wakes_per_hour` (6) routine wakes a task; past it one operator question (`wakes`: Continue starts a fresh hour, Pause pauses the task) and nothing more until it is answered.
- **A small, cheap session** (`compose.wake_slim`; `orchestrator_wake_model`, `claude-sonnet-5-5`): every task wake loads no connectors or installs, runs on the read-only egress, and its `status` returns only its tasks and the counts it needs; the system prompt and tool list are constant, so the prefix is read from the cache. Routine wakes run on Sonnet (frugal mode: `budget.frugal_model`); answers, plan approval and resume keep `orchestrator_model`. `compose.wake` records `prompt_tokens` (about 5k).
- **Measured on Home**: the Spend card's "Orchestrator wakes" row (today's count, average $ each, events coalesced and skipped).

Replaying the day's events: 106 wake events become 51 wakes from the limit, coalesce and loop-guard rules alone, at about 5k tokens a call instead of 130k: roughly $5 a day instead of $202 (the execution record has the numbers).

<!-- end 057 -->

<!-- 038 -->
## 5l. A reviewer fallback when Codex is out

Spec: `docs/superpowers/specs/2026-11-04-038-reviewer-fallback-design.md`. Plan and execution record: `docs/superpowers/plans/2026-11-04-038-plan.md`, `2026-11-04-038-execution.md`.

`codex-a` is also the jo-reviewer bot's ChatGPT login, and that bot drains it daily, so a review spawned on Codex used to wait for its weekly reset. Now (`review.fallback: claude`, the default; `wait` keeps the old wait) a composed review agent that is not pinned to an account runs on Claude when Claude can run now and:

- **every Codex account is out** (disabled, logged out, a flagged login, cooling down, or over `usage_skip_percent`): at once;
- **Codex's only free accounts are shared** (`shared: true` in `accounts.yaml`): a shared account is never a review's first choice while Claude can review; doctor says so (`review fallback: codex-a: shared with another tool (…); reviews prefer Claude`);
- **Codex is only busy** (at `max_runs`): after `review.fallback_after_min` (10) of waiting since the spawn;
- **a running review waits for Codex's limit to reset** (057's quiet limit wait): after `review.fallback_after_min` of that wait the agent stops and a new review agent of the same commit runs on Claude, with Core's note in its brief (a Codex session cannot continue on Claude). Another free Codex account is still taken first.

Every review prefers an account no build agent of its task ran on, and takes the author's only when no other is free. A fallback is marked **same-vendor review**: in the agent's title (the Agents page and Spend label), a `compose.review_fallback` event, a notebook Core line, the first line of the situation card's "done so far", and a line under the heading of the 055 GitHub review. Spend needs nothing new: the run is a Claude run on its Claude account. With every account out the review stays queued, quietly: one `task.no_capacity` and one notebook line per distinct wait (`Agent X (review) waits: no reviewer account can run now (…)`), no wake, no crash.

<!-- end 038 -->

<!-- 074 -->
## 5r. A reviewer that is unavailable: asked again, then the quorum

Spec: `docs/superpowers/specs/2026-11-10-074-reviewer-quorum-design.md`. Plan: `docs/superpowers/plans/2026-11-10-074-reviewer-quorum.md`.

A composed review agent whose run fails with a crash text that says **overloaded, unavailable or timed out** (`compose/review_quorum.unavailable`; a text about a limit, quota, usage or 429 is the account logic's, as before) is not resumed at once. Its run is `failed`, the agent is `waiting` (so the orchestrator's `all_idle` and `agent:<id>` waits are not met), a `compose.reviewer_unavailable` event records the reason and when it is due, and one notebook line says `Agent X (review) answered "overloaded": Core asks again at HH:MM (retry n of 3)`. No wake. Five minutes later the daemon's tick spawns a new review agent with the same brief (Core's note added), runtime and commit (`compose.reviewer_retry`), then ends the old one: 3 retries at most. A restart keeps the wait (the `waiting` row and the event).

When the third retry also answers unavailable, the round decides: if every other review agent of the same commit approved cleanly (its verdict line is `<id> review: approve`), the agent ends `skipped` with a `compose.reviewer_skipped` event, a notebook line and a situation card line (`Agent X (review): skipped: "overloaded" after 3 retries; the other reviewers approved`), and the round moves on without a failure wake. Otherwise (a lone reviewer, one that asked for changes, one still running) it is the usual failure: the agent ends and the orchestrator is woken (`compose.agent_failed`) with the reason.

<!-- end 074 -->

<!-- CC8 -->
## 5m. No "shall I…?" at turn end

Spec: `docs/superpowers/specs/2026-11-04-cc8-turn-end-nudge-design.md`. Plan and execution record: `docs/superpowers/plans/2026-11-04-cc8-plan.md`, `2026-11-04-cc8-execution.md`.

An agent whose turn ends "Shall I add tests?" sits idle until something wakes it, and since 057 that can be hours. So when a build or plan turn ends, Core reads the closing of its final message (`core/turn_end.classify`: deterministic patterns, no model call) for a closing permission question ("shall I", "should I", "want me to", "would you like me to", "let me know if", "do you want me to"), options listed with no choice made, or a recommendation it did not carry out. On a match Core sends **one** message into the same live session, and the turn goes on:

> You ended by asking permission for work that's in scope. Decide and do it now, or say exactly what you need from the operator and why only they can decide.

- **Who:** composed build agents, manual build runs and planners (plan mode). Never reviewers, read or research agents, helper children, jams, step runs or the orchestrator's own chat.
- **Not routed twice:** a turn that asked through AskUserQuestion (or `ask_orchestrator`), a run with a pending question, and an agent the orchestrator already asked the operator about (`ask_operator`) are never nudged. Courtesy lines ("Let me know if you have any questions") and follow-up recommendations ("I recommend a follow-up PR…") do not match.
- **Limits:** once per turn (the turn a nudge started is never nudged) and `turn_end.max_nudges_per_run` (3) per run, counted from `run.nudged` events, so a restart keeps the count. After that the turn ends as usual.
- **Away:** with no dashboard open (the attention gate's presence) the text says the operator is away and will not answer for hours, and a run gets up to `turn_end.max_nudges_away` (5).
- **Not a wake (057):** the run stays `running`; no idle, no `run_idle`, no compose wake, no turn source. The orchestrator hears only the idle that follows.
- **Not a hook:** this is Core's own turn-end handling. Agents never register hooks; hooks stay in operator config behind the agent-config gate.

`turn_end.nudge: false` turns it off; `turn_end` is flagged sensitive in `change_config`.

<!-- end CC8 -->

<!-- 029 -->
## 5n. A pass that admits a failure is not a pass

Spec: `docs/superpowers/specs/2026-11-04-029-admission-check-design.md`. Plan and execution record: `docs/superpowers/plans/2026-11-04-029-plan.md`, `2026-11-04-029-execution.md`.

A reviewer may approve while its own text says it "could not verify the migration", or a builder may say "all tests pass" next to "fails on CI". Before Core accepts a composed review agent's `verdict(approve)` (038's same-vendor fallback reviews included), it scans the verdict's text with a fixed pattern list (`core/admissions.py`, version `029.1`, no model call): "could not verify", "cannot be verified", "not tested", "fails on", "pre-existing bug", "tests fail", "caveat", "skipped". Negations ("no caveats"), test counts ("2 skipped"), the bug being fixed ("fixes the crash that fails on…"), code and quotes do not count.

- **Bounce, once:** an approval that admits a failure is not recorded: no notebook verdict line, no 055 post, no `verdict: approve` line. The verdict tool's answer, in the reviewer's own live turn, quotes the line and asks for a verdict that lists it as a finding or explains it. The next verdict is the answer and is never bounced again.
- **Flagged, never looped:** an answer that still admits a failure, an admission past 2 bounces per task, or a bounce the reviewer leaves unanswered at its turn end is recorded flagged: the notebook line `review: approve, admits: "…"`, a situation-card line `Agent X (review) approved, but admits: "…"`, and on GitHub (055) `admits: …` lines with **no `verdict:` line** (crew sees no approve; the round is `done`: no captain, no builder wake).
- **028:** a failure-type admission ("pre-existing", "fails on main") is fine when 028 classified a failure of the task as `inherited`, or when the line names the inherited check or failing test. "Could not verify" is never excused.
- **Builders:** a composed build agent whose turn summary claims a pass and admits a failure gets one Core message in the same session (CC8's way: the run stays `running`), "Your summary says the tests pass but also admits a failure: …". The next turn end records `fixed` or `flagged` (a notebook line and the situation card). At most 2 per task.
- **Not a wake (057):** a bounce is the tool's answer or a session message; the orchestrator is never woken by it.
- **Measured:** `admission.bounced` and `admission.outcome` (`finding`, `explained`, `flagged`, `unanswered`, `fixed`, `clean`) events on the agent, for the review-outcome learning item.

`review.admission_check: false` turns it off; `review` is flagged sensitive in `change_config`.

<!-- end 029 -->

<!-- 042 -->
## 5o. A code graph for builders and planners

Spec: `docs/superpowers/specs/2026-10-29-042-code-graph.md` and its addendum `2026-11-04-042-code-graph-addendum.md` (which wins). Plan and execution record: `docs/superpowers/plans/2026-11-04-042-code-graph.md`, `2026-11-04-042-execution.md`.

Builders in an unfamiliar repo spend many tokens mapping it by grep. A structural graph answers "what calls this" and "how do these connect" in one tool call.

- **What serves it.** graphify's own `graphify-mcp` (default `~/.local/bin/graphify-mcp`, `switchboard.yaml` `code_graph.server`) in multi-project mode: every tool takes `project_path`, and the server reads `<project_path>/graphify-out/graph.json`, reloading it when the file changes. Only the seven graph tools run; `list_prs`, `get_pr_impact` and `triage_prs` are denied.
- **Graph mode.** `repos.yaml` `code_graph: true`, written by `add_repo` (chat and `repo add`) while `code_graph.enabled`; Core also writes `graphify-out/` into the clone's `info/exclude`. Existing repos opt in by hand.
- **Pinned, one loader.** At daemon start Core pins the server per graph-mode repo with 049's `pin_one` under `@code_graph:<alias>` (command sha256, no arguments, env `GRAPHIFY_BACKEND=none`; refused inside any agent-writable directory). A run gets it as one more `RunSpec.installed_mcp` entry, verified at every open by the same loader as chat installs.
- **Who.** Claude runs whose persona role and step are plan or build, and composed build and read agents. Never reviewers, helpers, Scout, jams, research agents, Codex runs or the orchestrator (057's wakes load no MCP).
- **Fenced to the run's worktree.** `policy.decide` allows a graph call only when `project_path` is exactly the run's worktree, before skip permissions and full access: the server runs as the worker outside the Bash sandbox and would otherwise read another task's checkout. The prompt line tells the agent the path.
- **Fresh.** Before each allowed graph call the hook asks Core (`code_graph_fresh`, at most 45 s): Core fingerprints the worktree (HEAD, `git status`, each changed path's size and mtime, the builder's) and, when it differs from `graphify-out/.switchboard-fingerprint` and no rebuild ran in the last `rebuild_debounce_s` (default 30, a crew knob), runs `graphify update --force <worktree>` under an `flock` in `<state>/code-graph/` with only `PATH`, a state-dir `HOME` and `GRAPHIFY_BACKEND=none`, capped at `build_timeout_s`. A failed build keeps the last good graph. The first build starts when the server loads.
- **Quiet.** A missing, unpinned or changed server, or a failed build, never fails a run: `run.runtime.code_graph_unavailable` (or `_loaded`) on the timeline, and doctor's `code graph` line (WARN) says what to install.
- **Measured.** Migration 41: `runs.code_graph` (NULL not offered, 0 unavailable, 1 loaded), so Spend can compare tokens per build with and without it (the addendum's measurement plan).

<!-- end 042 -->

## 5p. Review-outcome learning

Spec: `docs/superpowers/specs/2026-11-04-review-outcome-learning-design.md`. Plan and execution record: `docs/superpowers/plans/2026-11-04-review-outcome-learning.md`, `2026-11-04-review-outcome-learning-execution.md`.

What each 055 re-review says about the review before it is evidence of how good that review was. Switchboard records it, reports it to crew, and shows it to you; it never changes an instruction itself.

- **An outcome per finding.** When a review conversation ends (the round is approved, capped or a flagged 029 approve), and again when the PR watcher sees the merge, `review_gh/learn.record` writes one `review_outcomes` row per finding (migration 42): `fixed` (accepted, the builder's last answer a `delta`), `withdrawn` (accepted after a `disagree`, or swept by an approve with no answer: a likely false positive), `stood` (still open), or `late` (first raised in round 2 or later on a file `git diff --name-only` shows unchanged since round 1: missed earlier). Withdrawn beats late; `resolution` keeps the underlying fixed/withdrawn/stood. Each row has the severity, the file kind (code, test, docs, config, none) and the reviewer of the round that raised it: runtime, account, and whether 038 moved it to Claude. `review_conversations` keeps rounds and the review agents' tokens per PR. Late detection is local git only; a SHA git does not have gives `late_basis = unknown`, never late.
- **Metrics.** 054's nightly batch adds `switchboard.review.findings`, `.fp_rate` (withdrawn / all), `.miss_rate` (late / all), `.rounds_per_pr`, `.tokens_per_merged_pr`, each also per reviewer runtime (`.codex`, `.claude`), and 029's `review.admission.bounced.<role>` and `review.admission.outcome.<role>.<outcome>` (also per runtime), from that UTC day's rows. A rate with nothing to divide is left out.
- **The weekly brief.** `switchboard review learn [--week YYYY-Www] [--json] [--out PATH]`, `GET /api/review/learning` and Home's Review learning card: counts per outcome, per runtime the false-positive and miss rate, rounds and tokens per PR, and the top five withdrawn and late patterns (severity on file kind) with examples linking their PRs. It is an artifact, not a Core PR: `--out docs/protocol/learning/<week>.md` in your checkout writes it where you can commit it if you want it kept.
- **No automatic instruction change.** The module writes only its two tables. Instruction changes still come only as crew rule proposals (054) that you approve and merge; the E2E world checks the protocol manifest's rule files are unchanged.

<!-- end review-outcome learning -->

<!-- 015 -->
## 5q. What a composed agent is held to (the Harness port)

Spec: `docs/superpowers/specs/2026-11-04-015-harness-port-design.md`. Plan and execution record: `docs/superpowers/plans/2026-11-04-015-harness-port.md`, `2026-11-04-015-execution.md`.

Roadmap 015 ports the Harness rules that cut correction rounds and idle turns into today's composed agents. A composed agent gets no persona instructions, so the rules live in `compose/agents.py`. The seeds carry the same lines for manual runs.

- **A build agent** (`BUILD_RULES`) runs installs, builds and tests in the foreground with a timeout, and never ends a turn while a command is still running. It fixes the root cause with the smallest correct change that matches the surrounding code, and runs formatters only on the files it names. It is told the contract the review holds it to: entry point, state and transaction, identity checks, retry and recovery, a refusal writes nothing, only the cases that apply, an end-to-end run, and no silent removal. Its report names, per changed operation, the cases it skipped and why. When it writes a plan, the plan states the root cause or requirement, the exact files, the proving tests (E2E first) and the risks, splits the work in 013's `switchboard-tasks` block, and never broadens beyond the brief. Already Core's, not restated: 030's resume note and CC8's turn-end nudge.
- **A review agent** (`REVIEW_RULES`) checks behaviour against the target documents themselves and reviews to the checklist. It never invents adversarial identities or hypothetical callers, and it reviews a candidate that names its skipped cases on that basis.
- **The review documents.** When a build or review agent's run starts, Core reads the repo's `review.checklist` and up to three `review.target_documents` (`repos.yaml`) at the tip of the default branch, never the agent's branch, at most 20,000 bytes each. It keeps them as one task event (`compose.review_docs`). The first prompt fences them as `review_checklist` and `target_document`, both listed as inputs of the build and review roles in the Rule of Two. A missing file or a git error means no section, never a blocked start. `doctor` names a target document the default branch lacks. This repo's `docs/review-checklist.md` now ends with Harness's recurring defect classes and four worked examples.
- **Model tiers (plumbing only).** `compose.model_tiers` {plan, build, fix} maps spawn_agent's optional `tier` to a Claude model; a build agent without a tier is `build`. Every tier is null by default (the runtime's default model), and a Codex agent keeps its own. Core never falls back to another model. A Retry keeps the tier. Judge a tier with 008's evals before setting one.
- **Escalation.** The orchestrator's `ask_operator` question names the facts it turns on, each option's trade-off and what waits on the answer, so it can be answered from a phone in one reply.
- **Cut:** queue sequencing (capacity orders the queue) and a pre-submit critic step: the orchestrator already spawns a review agent before `open_pr`, and 055, 029 and 038 cover the rest.
- **Protocol 2.** `docs/protocol/protocol.yaml` is version 2 and adds `compose/agents.py`, `compose/prompt.py` and `orchestrator/tools.py` as rule files, so crew's proposals to them are judged by the `delivery` eval set.
<!-- end 015 -->

<!-- CC4 -->
## 5r. The review pipeline in code

Spec: `docs/superpowers/specs/2026-11-10-cc4-review-pipeline-design.md`. Plan: `docs/superpowers/plans/2026-11-10-cc4-review-pipeline.md`. Off by default (`review.pipeline: true` turns it on) until 008's blind re-runs judge it.

Core runs the mechanics of a composed review agent's review instead of leaving them to its prompt (`compose/review_pipeline.py`, version `cc4.1`, no model call):

- **Triage:** when the review agent's run starts, Core reads the paths its commit changed since the default branch and sorts them into risk buckets (schema, state, security, interface, ui, docs, config, code). Each bucket brings checklist items (`tx`, `identity`, `rename`, …; `tests` and `skipped` always). The first prompt lists them. The `compose.review_triage` event on the agent keeps the buckets and items, never the paths.
- **Checked list:** the verdict's `checked` reports each item: `checked` (method and result; `defect: true` when the result is a defect) or `not_reached` (a reason). A checked defect becomes a draft finding.
- **Second pass:** a verdict with draft findings is not recorded yet. The verdict tool's answer, in the same live turn, lists the drafts and asks the reviewer to refute each one, then to call verdict again with the survivors, each with `plain`, `confidence` and `proven`.
- **Post-filter:** a finding below confidence 0.5 is dropped (kept in the `review_pipeline.result` event, never silently gone), and an unproven Critical is recorded as Important. Core never changes the verdict's kind.
- **Forced third pass:** no findings while items are unchecked sends the verdict back once more. That answer is recorded as it is.
- **Finding format:** a finding's `plain` words come first (`<plain> — details: <text>`) in the notebook and on GitHub (055). The kept findings are added to the reviewer's summary.
- **Never lost, never a wake:** a reviewer whose turn ends on a pending pass has its held verdict recorded (post-filtered) at its idle. The passes are events (`review_pipeline.pass`, `review_pipeline.result`), so a restart keeps them. A pass is the tool's answer, never an orchestrator wake. A 055 recheck (`accept`/`followups`) skips the pipeline. A 029 bounce's answer is not sent back again, but its findings are post-filtered. A held approve recorded at turn end gets 029's admission check: one that admits a failure is recorded flagged "admits".
- **Not yet:** stack reviews (follow-up CC4b).

<!-- end CC4 -->
<!-- 073 -->
## 5s. Human QA before the merge

Roadmap 073 ([spec](docs/superpowers/specs/2026-11-10-073-human-qa-design.md), [plan](docs/superpowers/plans/2026-11-10-073-human-qa.md)). This is **off by default**: a repo turns it on with a `qa` block in `repos.yaml`. The block names 1 to 5 testers, each with a display `name` and a `github` login, and an optional https `preview_url` template (`{number}`, `{branch}`). `qa` needs the repo's `github`. The code is in `switchboard/src/switchboard/compose/qa.py`.

- **The stop.** `finish(pr)` runs every check first (plan check, `verify_pr`, 055's open findings). The repo has `qa`, and no pass is recorded at exactly the PR heads it checked. So Core posts one comment on the task's (bottom) PR. The comment @mentions the testers and gives the PR link, the preview link, the commit, and the reply format. Core writes one `compose_qa` row (`asked`) and starts the PR's watch. `finish` answers `waiting for Human QA by Ana …`. The task stays open, and its card's 068 reason is **⏳ Waits: QA Ana** (`compose/why.py`).
- **How the tester is reached.** GitHub notifies the tester of the @mention. Switchboard's Telegram is the operator's own chat, so the tester never gets it.
- **The answer.** Each PR watch pass reads the PR's issue comments. The first comment that is newer than the ask, comes from a tester who was asked (login, case-insensitive), and starts with `/qa pass` or `/qa fail <notes>` settles the ask. That is one compare-and-set from `asked`.
  - **Pass**: the orchestrator is woken (`compose.qa`) to call `finish(pr)` again. That finish goes on, its `pr.ready` notice says "Human QA passed by Ana.", and the PR waits for the operator's merge.
  - **Fail**: the task's live build agent gets the notes, marked as a person's words. The orchestrator is woken.
- **Refusals** (each writes nothing):
  - `finish(pr)` while the ask is open at the same heads: "Human QA by Ana is open on PR #n … wait for their answer".
  - After a fail at the same heads: "push the builder's fix, then finish again". New commits give new heads, and the next `finish(pr)` asks again. That withdraws an open ask, so an old answer never counts for new heads.
  - With the PR watch off: "set pr_watch.enabled and pr_watch.auto_watch_deliveries in switchboard.yaml, or remove qa from repos.yaml".
- **Cancel.** `finish(cancelled)` withdraws an open ask.
- **Eval instances** skip QA.
- **The 055 conversation** never takes a `/qa` comment as an operator finding.
- **Migration 45**: `compose_qa`, with one open ask per task.
- **Events**: `compose.qa_asked`, `compose.qa_answered`, `compose.qa_withdrawn`.
- **Known gaps**:
  - 073b: testers on Telegram.
  - 073c: the tester's comment also raises the PR watch's usual "new comments" notice.
  - 073d: there is no "skip QA" button. Removing `qa` and finishing again skips it.
<!-- end 073 -->

<!-- 069 -->
## 5t. The review loop guard

Spec: `docs/superpowers/specs/2026-11-10-069-review-loop-guard-design.md`. Off by default (`review.loop_guard: true` turns it on).

A re-review often raises late findings on code the reviewer already passed once. When Core records a composed review agent's verdict (after CC4's passes and 029's gate, or CC4's held verdict at idle; a 055 recheck too), `compose/review_guard.py` judges each finding against `git diff -U0 -M F1 H`. F1 is the task's first reviewed head, H this verdict's (055's recheck head, else the agent's checkout).

- **Never declined:** a Critical; security or authorization, data loss or migration, money/pricing/sizing, a failing test/build/typecheck (a word pattern on the text, plain words and path); a finding with no path; a repeat of an earlier kept finding (same path, same line or half its words); one within 10 lines of a changed range; one naming a name a changed line holds (a changed caller).
- **Declined:** the rest, with the reason "unchanged since your first review at F1". Each decline is a `review_guard.declined` event on the composed task, written in the verdict's transaction with a Core line. The verdict goes on with the kept findings only, and its summary lists them plus "Core declined n finding(s)…". The kind never changes.
- **Reopen:** the task card lists the open declines. Reopen (`POST /api/tasks/{id}/review-declines/{decline_id}/reopen`) records `review_guard.reopened`, puts the finding in the notebook as the reviewer's summary and wakes the orchestrator to pass it to the builder. An unknown id (404) or a second Reopen (409) writes nothing.
- **Not yet:** a reopened finding is not a 055 GitHub thread (follow-up 069b).

<!-- end 069 -->

<!-- 002a -->
**Reviewer-fix (002a, off by default: `review.reviewer_fix`).** A review agent's `changes` verdict may carry `fix {patch, note, findings}`, a small mechanical correction as a diff, naming the verdict's findings it fixes. The reviewer stays read-only, and Core writes in no worktree. Core checks the bounds. The diff only modifies files already in the reviewed change, touches at most 3 files and 50 changed lines, and changes no agent config. Core finds the one idle build agent whose HEAD is the reviewed commit, then builds the fix on the repo side (a temporary index, `commit-tree` on the reviewed head, a keep-ref under `refs/switchboard/reviewer-fix/`). The commit is labelled: author `Switchboard reviewer-fix`, message `reviewer-fix: <finding numbers>` with the note as its body, trailers `Reviewer-Fix` and `Reviewed-Head`. The event `compose.reviewer_fix` and one notebook line tell the orchestrator which build agent fast-forwards to it. Publishing follows as for any new head, and the fresh review checks only the fix (`<head>..<fix>`). A fix out of bounds, on an `approve`, with no single idle target, or that does not apply is refused: no commit, ref or event. One notebook line hands its findings to the builder as ordinary findings, and the reviewer is told why. With the setting off, the verdict is recorded as before. Code: `compose/reviewer_fix.py`. Spec: [071 and 002a](docs/superpowers/specs/2026-11-10-071-merge-lane-design.md) D10, D11.
<!-- end 002a -->

<!-- 076 -->
## 5u. A PR opens only on a reviewed head

Spec: `docs/superpowers/specs/2026-11-11-076-review-before-pr-design.md`. Per repo, off by default (`repos.yaml` `review.required_before_pr: true`).

Every verdict Core records for a composed review agent writes `review_gate.verdict {task_id, kind, head, passes}` on the agent, in the verdict's own transaction: in `handle_tool`, for CC4's held verdict at idle and for 029's held approve. The head is the one the verdict reviewed (055's recheck head, else the agent's checkout). A verdict passes when it is an approve 029 did not flag, or `changes` that 070 passes as process demands only.

- **The gate:** with the setting on, `open_pr` asks `compose/review_gate.refusal` at the head's GitHub tip, after the plan check and before the stack check (the eval capture too). It looks at each review agent not in a turn and takes its latest verdict. It passes when one of those is at that SHA and every one at that SHA passes. Otherwise `Refused`, and nothing is written: "has no review", "was reviewed only at <older SHA>" (stale), or "<agent> asked for changes". Each message names the SHA and the `checkout_ref` to review.
- **Stacks:** each PR is checked at its own head; the lower PR's review does not cover the upper.
- **Not gated:** Core's plan tasks (013, reviewed on GitHub after their PR opens; follow-up 076b); `finish(pr)` on a head pushed after the PR opened (follow-up 076c). The operator's own message does not skip it: turn the setting off.

<!-- end 076 -->
<!-- 080 -->
## 5v. The review post-filter

Spec: `docs/superpowers/specs/2026-11-12-080-review-postfilter-design.md` (its gap table says what each surface already had). Off by default, one flag per surface.

control-center's post-filter rules that Switchboard lacked, written once in `review_postfilter.py` (pure) and applied to both review surfaces:

- **Nits:** a non-severe finding (077 non-blocking, CC4 Minor) whose title (077) or plain summary (CC4) starts with the word nit (`Nit:`, `nitpick`, `(nit)`) is dropped. A severe one is kept; "Typo:", "Naming:", "Style -", "unit" or "a nit in ..." are not nits.
- **Anchors:** a finding with no path takes the `file:line` its first evidence step (077: only a file the PR changed) or its text (CC4: a path with a `/` or a known file extension, never a host:port) starts with, never outside the repository. One with none is kept as before.
- **Duplicates:** the same title in the same file (or one has no path), or the same `path:line` with titles that share half their words, are one finding; the more severe is kept (077: then the one carrying a re-review's `priorId`). Each finding is compared with a group's survivor only.

Where each runs:

- **077 PR reviewer** (`pr-review.yaml` `postfilter: true`): nits and anchors after the reviewer's output is read, dedupe after the repository rules (so a twin a rule drops never outlives the one it would keep), both before the verifiers (`pr_review/pipeline.pre_filter`, `dedupe_findings`), so a nit or a duplicate costs no verifier call. Each one dropped is in the run's `coverage_json.dropped` with `source: post-filter` and its reason; `pr-review learn` reads only verifier drops. Confidence and a same-session second pass are not added: 077 has no confidence field, its verifier refutes every candidate in its own session, and its sessions cannot be resumed (follow-up).
- **CC4 task review** (`review.postfilter: true`, with `review.pipeline`): inside the pipeline's post-filter, after the confidence drop and the Critical cap. The RESULT event lists them under `removed`; the Core line adds "N nits and N duplicates dropped". A code change (a triage bucket other than docs) with no findings left gets the forced third pass once, asking for the 3 most likely defects, each checked with a tool; its answer is recorded as it is. A docs-only change is accepted at once.

<!-- end 080 -->
<!-- 079 -->
## 5w. The reviewer wiki

Spec: `docs/superpowers/specs/2026-11-12-079-reviewer-wiki-design.md`. Stage 1: the pages, selection per PR and the commit gate. Off by default, one flag per surface.

Rules (the calibration, the operator's preferences) say what to do; the wiki holds **facts**, each with where it came from.

- **Where.** `<state dir>/pr-review/data/wiki/`, beside 077's operator references, as its own git repository (`switchboard wiki init`). Pages are `repos/`, `products/` or `entities/<slug>.md`: YAML frontmatter (`title`, `kind` matching the folder, `repos` (empty: every repository), `paths` globs, `keywords`, `entities`, `updated`), then `## Brief` (the only part a prompt gets), `## Facts`, `## Related`, `## Wanted`. A fact bullet cites a source: `[PR:<repo>#<n>]`, `[RUN:<id>]`, `[TASK:<id>]`, `[LIN-<KEY>-<n>]`, `[DEC:<alias>#<n>]`, `[DOC:<path>.md]`, `[COMMIT:<sha>]`. `index.md` links every page; `log.md` is append-only.
- **The gate.** `switchboard wiki commit -m "<what>"` appends `## [day] edit | <what>` to the log and runs eight checks on the working tree against HEAD: scope (only the layout above), format (frontmatter, kind, Brief ≤ 1,200, page ≤ 12,000 characters), index (lists every page, ≤ 8,000), log (only grew, entry format), links (resolve inside the wiki), citations (every new fact bullet), secrets and PII shapes, and no rule phrasing ("do not flag", "ignore"; code spans in a Brief count). Pass: one commit of exactly the bytes the gate checked (an edit made while it ran stays uncommitted on disk), with hooks, `core.fsmonitor`, attributes and the global and system git config off. Fail: the tree goes back to HEAD and the change (untracked pages too, without the log entry) is kept as a commit under `refs/wiki/rejected/<utc time>`, its message the redacted reasons (`git -C <wiki> checkout <sha> -- .` to fix it). If the gate itself fails, `log.md` is put back as it was. `wiki check` runs the checks without writing; `wiki select --repo R --path P --text T` shows what would be picked.
- **Selection.** In code, from the committed HEAD only (an uncommitted or rejected edit never reaches a prompt): `min(matching changed files, 3) × 3 + keywords hit + 2 × entities named` (an entity is named when the text hits an entity page's slug, title or keyword). A word can count twice: a keyword of an entity page scores 1 as a keyword and 2 more as naming that entity, so an entity page hit by its own keyword scores 3; the same holds for a page that lists the entity in `entities` and also has the word in `keywords`. Stage 1 keeps it (an entity page about the word the PR names should rank high). Every committed page is re-checked before scoring (format, Brief cap, secrets and PII, rule phrasing with the Brief read raw), so a page committed past the gate with plain git is skipped; `wiki select --json` lists it under `skipped` with the reason, the prompt never sees it. Stubs and other repositories' pages are skipped. At most 5 pages and 4,000 characters, hard caps in code. A broken wiki gives no block; the review or build goes on.
- **077 PR reviewer** (`pr-review.yaml` `wiki: true`): selects by the PR's changed files, title, body and hunk headers; the Briefs go after `## Calibration` under `## Reviewer wiki`, inside `<reviewer-wiki>` (`<reviewer-wiki` and `<pr-authored` are neutralised in both the PR's text and the wiki's). The run's `coverage_json.wiki` lists the pages. Not part of the release id: a wiki commit does not re-review a head.
- **Composed build agents** (`switchboard.yaml` `wiki.builder: true`): selects by the task's title, brief and the file paths the brief names, for the task's repository (alias or GitHub name); the Briefs follow the review documents in a `reviewer_wiki` DATA fence after a Core line saying they are claims, not rules. Review, read and research agents get none.
- **Off:** nothing is read and every prompt is byte for byte what it was.
- **Later (079b):** upkeep by a maintainer turn, the weekly lint, the Wiki tab.

<!-- end 079 -->

## 5x. The Crew desk: your crew protocol, run from Switchboard

<!-- 088 docs -->
Spec: `docs/superpowers/specs/2026-11-17-088-crew-inbox-design.md`. Plan and record: `docs/superpowers/plans/2026-11-17-088-crew-in-switchboard.md`, `2026-11-17-088-crew-in-switchboard-execution.md`. Off unless `crew_platform.enabled`. This is not 052's adapter: 052 calls the `crew` CLI for fleet rules; 088 runs the platform repo's `scripts/crew/crew.py` for your asks, verdicts and loops.

**The bridge** (`crew_bridge/bridge.py`). Its own process (`python3 -I bridge.py --repo R <verb>`), never imported by the daemon. It puts `scripts/crew` on `sys.path`, imports `crew` and prints JSON. Verbs: `check` (every crew name it needs exists, else exit 4 with the missing names), `needs`, `whoami`, `lint`, `rule` and `status-fleet`. Every verb runs `check` first, so a reshaped crew function fails loudly ("protocol changed") and reads or writes nothing. `rule` re-reads the issue with crew's functions, refuses a closed ask or a non-owner, writes the Linear comment and a `Key` line (a rerun writes nothing), lints the Slack line and posts it with `crew post rulings`.

**Snapshot reads** (`core/crew_platform*.py`, migration 53). `jobs/crew_platform_jobs.py` refreshes every `refresh_minutes`; `GET /api/crew-platform/*` answers from stored snapshots, so `crew.py` never runs inside a request and a warm read stays under 500 ms. A partial read shows the items it got plus "not read: ...", Telegram sends nothing new from it, and the badge counts only what was read. Sittings are 10:00 and 17:00 ET on weekdays and 10:00 on weekends; nothing goes to Telegram 23:00-06:00 ET.

**The claude shim** (`crew_bridge/crew_shim.py`, `core/crew_loops.py`). Every `tick_minutes` the daemon runs crew's real `agent --tick --apply` with `<state>/crew/bin/claude` first on `PATH`. The shim answers the calls the tick makes: `agents --json` from the `crew_loops` rows, `--bg -n LOOP ...` and `--bg --resume` through `switchboard crew-loop launch`, `stop` and `rm` through `crew-loop stop`, `daemon status` and `auth status --json`. Any other call exits 2. The CLI writes request rows that a daemon pump (every second) consumes, because the CLI cannot reach the running daemon otherwise. Switchboard's `CREW_STATE_DIR` is `<state>/crew`, so post keys, alarms, records, resume notes and `tick.lock` are crew's own.

**The crew lane.** A `crew_loop` run is started from a `crew_loops` row with full access, the operator's credentials, skip-permissions and no `AskUserQuestion`. The stall checker and the task cap never stop one; a restart resumes it with its session. Nothing steers it. <!-- 089 -->The run's runtime is its account's provider: a loop on a Codex account is a Codex run with the `danger-full-access` sandbox and approvals `never`, its `requestUserInput` declined unanswered (`CREW_NO_ASK_NOTE`). The shim lists its thread id as the `sessionId`; `--bg --resume` resumes the thread, and a thread Codex no longer has restarts fresh with crew's launch prompt (`RunManager._stopped_fallback`). It has no Claude transcript, so the claude-view links none and crew never rotates it.<!-- end 089 -->

**Controls** (`core/crew_host.py`, kv `crew_platform.host_state`: `running`, `paused`, `stopped`). Pause stops the tick only; Stop now stops each loop through crew's own `stop --code off` and then the host; Resume reopens the tick but crew holds a person's `off`, so each loop returns on its own Start. Verdicts are approved only from the web, one at a time.
<!-- end 088 docs -->

## 5y. Native tasks: a task is your own session, run unattended

<!-- 091 docs -->
Spec: `docs/superpowers/specs/2026-11-25-091-native-tasks-design.md`. Plan: `docs/superpowers/plans/2026-11-25-091-native-tasks.md`. Per repo: `task_mode: native` in repos.yaml (default `composed`). Setup and keys are in the README's "Native tasks (091)".

**Why.** The composed flow wraps every agent in Switchboard's rules and Core publishes for it. The operator works the other way: one long session per topic, in the repo's own `.claude`, with his plugins, that publishes a plan PR, takes a review, builds on approval and opens the PRs. A native task is that session, run unattended. Switchboard only starts it, wakes it and carries its questions.

**The lane** (`RunSpec.native_lane`, set in `core/runs.py` where `crew_lane` is, `native/lane.py`). The crew lane's shape: setting sources `user`, `project`, `local`, full access, skip-permissions, the session's own `git push` and `gh pr create` with the operator's credential helper and login, no persona, no fenced repo instructions. `NATIVE_LANE_INSTRUCTIONS` is the protocol. A task is admitted by `native/service.admit` (mode `code`, workflow `manual`, Claude only), on the branch `issue_branch_tx` names, and `native/setup_link.py` links the setup in when the worktree is made: the original checkout's `.claude` into the worktree (entries listed in `.git/info/exclude`), and the user-level setup, plus `--plugin-dir` for each `native.plugins` id and the operator's `hooks` and `env` through `--settings`, into the account directory. Nothing existing is replaced or deleted. A setup that cannot be linked stops the run with `native.setup_failed` and names why.

**The floor, and what it guarantees** (`native/floor.py`, `native/push_hook.py`). The rules: no force push, no delete, no push to the default branch, no push of a secret (`workflow/exfil_scan.py` over what the push sends), no `gh pr merge`. Where each is enforced:
- *The command reader* is Pair's `pair_guard.check_command` with `PairContext.native` (Pair verdicts are unchanged). It denies publishes only: a line it cannot read is refused when it holds a publishing word. It owns merges, the shared git config (only `branch.<b>.remote|merge` writes pass; remote edits are refused) and the visible ways to switch the hook off (`--no-verify`, a hooks path in a `-c` / `--config-env` value or a `git config` key, `GIT_CONFIG*`, `unset GIT_*`, and a command that drops the environment: `env -i`, `env -`, `env --ignore-environment`, `exec -c`).
- *The hook* is a `pre-push` that `push_hook.install` writes to `<state dir>/native/hooks/<task id>/`, with a pass-through for each client hook the repo has. The session's git environment points `core.hooksPath` at it (`pin_hooks`, through `GIT_CONFIG_*`); the repo's own `pre-push` runs after it. It sees one line per ref, so it does not depend on the spelling or on what an earlier command did. A new branch is scanned from the remote's default tip, read from the remote (`ls-remote`) into a private ref, never from a local ref the session can move.
- *The limit.* The floor stops mistakes and lexically disguised pushes to the default branch, force pushes, deleted branches and unscanned commits. A session that deliberately runs code to evade it (a script file, an interpreter's own code, an obfuscated `gh pr merge`) can still push or merge. A full-access session runs arbitrary code, and no reader closes that. **Branch protection on the default branch (required reviews, no force push, no deletion), set so that the operator's own login cannot bypass it, is required before a repo is switched to `task_mode: native`;** the session pushes and calls GitHub as him. Native mode is for private repos with trusted writers. Open: the switch itself does not check that the branch is protected (see the follow-ups).
- Pushes use the operator's own git credential helper and `gh` login, as the crew lane does.
- *The trust boundary.* The session reads more than its wakes: the Linear issue, links (web tools are on) and the PR comments the wake filter ignores, and any of it can carry instructions. The floor covers pushes and merges only; a plain command can still run `gh workflow run`, `gh release create`, `gh pr review --approve` on another PR, `gh secret set`, close PRs, or read `gh auth token`, all as the operator.

**Park and wakes** (`native/store.py`, `native/prs.py`, `native/wakes.py`). `park(reason, waiting_on)` is a tool on the worker MCP server; a parked task is not stalled. `prs.record` writes each PR the session opens to `native_prs` (role plan when every changed file is under `docs/`, the repo's `plan_docs_dir` or is any `.md` file; a PR is the session's when it is on the task's own branch, or when its head branch and head SHA are a line the task's pre-push hook wrote to `<hooks dir>/pushed` after letting the push go; any other PR is refused as `native.pr_not_ours`) and starts a PR watch. The watcher's pass hands items, checks and merge state to `wakes.on_watch_pass`, which writes `native_wakes` rows, one per (task, key). The `native_wakes` job (every 30 s, and the end of a turn) joins a task's undelivered wakes into one message and resumes the same session with it.
- *Who.* Reviews and comments wake only from an OWNER, MEMBER or COLLABORATOR association (which includes read-only org members), or a login in `native.agent_reviewers`; never the PR's author (the session itself) or Switchboard's login. The rest are recorded as `native.item_ignored`.
- *Start the build.* A person's approval of the plan PR (not an agent reviewer or a bot), or its merge; it records `plan_approved_by`. The operator cannot approve his own session's plan PR on GitHub (it is authored by his login): he merges the plan PR or tells the session through the orchestrator.
- *Stopped runs.* A wake never restarts a run the operator or the orchestrator stopped; it waits (`native.wake_deferred`). Under stop-all only the operator's own words get through.
- *Closing.* At least one implementation PR merged and none open; the plan PR is ignored. A task with no PR is closed by the operator. A native PR's merge does not go through `merge_next` (the plan file would turn into new draft tasks), and its watch sends no comment or CI notice of its own: the wake replaces it.

**Status and notices** (`native/status.py`). `status.phase` reads stored rows only (the task, `native_*`, the watch rows and items, the run, events) and takes the first match: `Done` (task closed), `Ready to merge` (every open implementation PR approved by a person with an OWNER, MEMBER or COLLABORATOR association (which includes read-only org members) or an agent reviewer, checks passed), `In review` (an open implementation PR), `Building` (plan approved or direct), `Plan in review` (an open plan PR), else `Designing`. `Fixing` is the run working on a turn a delivered wake began; `Needs you: <why>` rides on top from an open question (120 characters), the stopped-short flag, the newest `native.wake_deferred` reason a delivery has not followed, the park reason of a park nothing can end (`status.park_needs_you`: `operator` in `waiting_on`, or no live PR watch and no undelivered wake; `park` sends one notice per park through the attention gate, and `waiting_on` is required), or, for a task with no run, the newest `native.start_failed` / `native.setup_failed` reason (`admit.start_native` returns it, and `open_task`, `create_task` and the intakes answer `not started: <reason>`). `notify_once` sends the four notices, one Telegram line each, once per (PR, kind), through the attention gate: `Plan PR opened: <url>`, `PR opened: <url>` (also when a draft turns ready, from `wakes._notices`), `Plan approved by <login>; building: <title>` (`the merge` when a plan PR merged unapproved, from `wakes.on_ended`) and `Ready to merge: <url>`. The operator's own `status` read carries a `native` list (`core/snapshot.open_native_rows`: phase, fixing, needs_you, prs), which answers "eta", "PR links" and "what's approved" without a GitHub call.

**Review ping** (`native/review_ping.py`). When a non-draft native PR is recorded, or a recorded draft turns ready (the poller's pass), each reviewer gets one DM through `my_prs/ping.py`: one per reviewer per PR, ever, with the PR title (stored on `native_prs`, migration 59). A skipped ping (no token, no Slack match, a Slack error) is one `native.ping_skipped` event per reviewer, with the reason.

**The orchestrator** (`orchestrator/`, `native/service.py`). `open_task` on a native repo admits a native task and no compose wake is queued; the label intake, "From Linear" and the dashboard form take the same path. `create_issue(team, title, description)` (operator's own message only) matches `team` by key, then by name; Linear keys and identifiers may start with a digit (`1ALL-4708`) in every pattern in `src/`. `spawn_agent`, `request_plan_approval`, `open_pr`, `finish` and `wait_for` refuse on a native task (`compose/tools._native_refusal`: "<tool> does not apply: <task> is a native task and its own session drives it. Use message_agent to tell it something."). `change_config` refuses the `native` block and a repo's `task_mode` and `agent_setup_from` (`core/config_changes.py`): they decide where a full-access session loads code from, so they are edited by hand.

**Tests.** `NativeWorld` (`tests/e2e/native_harness.py`) on the compose base, with the fake runtime, GitHub, Linear and Slack; each scenario writes `tests/e2e/artifacts/native_*.e2e.json`. The hook tests run real git.
<!-- end 091 docs -->

## 6. Safety: the Rule of Two

Agents read untrusted text: issues, PR descriptions, the repo itself. A prompt injection is only dangerous if the agent can also reach something valuable *and* get it out. So no role holds all three:

| | untrusted input | sensitive access | a way out |
| --- | --- | --- | --- |
| **Planner, Reviewer** | yes (issue, diff) | no (no secrets, read-only checkout) | only the model API |
| **Builder** | yes | the worktree only (no credentials in its environment) | the model API plus the repo's own `egress.hosts` |
| **Validation** | yes (candidate code) | none | **none** (offline) |
| **Orchestrator** | only fenced, in fresh sessions | your tasks | Telegram replies to you only |
| **With connectors** (opt-in) | plus what a listed connector returns (unfenced) | plus your connected workspaces (read) | a connector write, **only on your Allow** |
| **Core** | reads everything as data | holds the tokens | pushes and posts **only after scans and gates** |

How each leg is enforced (M4S):
- **Network:**
  - On a server, each role runs in its own network namespace (`sb-ro` for read-only roles, `sb-b-<alias>` for a repo's builders). The only exit is an allowlisting CONNECT proxy with exact host names, so nothing is reachable unless listed.
  - An nft firewall backstops it, and a root launcher hides the host's `/run` sockets so DNS can't be used as a side channel.
  - Validation never has a network.
- **Tools:** fixed tool profiles with no web tools. The Codex connectors, plugins, browser, computer use and memories are turned off (connectors only until you list one: see [Connectors](#connectors)).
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
- <!-- skip permissions -->**Skip-permissions mode (on by default):** `skip_permissions` in `switchboard.yaml` (default `true`) is inherited by every repo unless its `repos.yaml` entry sets it, laptop and server alike. Every Claude run of the repo (every role: planner, builder, fix, reviewer, stack reviewer, manual, helpers, Scout, Pair, composed agents, eval instances) and, from the global key, the orchestrator's sessions start in permission mode `bypassPermissions` (what `claude --dangerously-skip-permissions` sets). The CLI then calls `can_use_tool` only when the PreToolUse hook answers `ask`, so `decide` allows every call first (reason `skip_permissions`) except `AskUserQuestion` (the hook answers `ask` so it reaches you; Pair, helpers, composed agents and Scout keep their deny) and a connector run's MCP tools (a write is still asked); the orchestrator's catch-all hook asks for a connector write and records every other call (`on_tool`), and its reads are no longer confined. Nothing else Switchboard used to deny is denied: outside edits and reads, `.git` writes, a changed skill, the escape flag, the Pair guards. Agents gh's rules come first and stay (operator ruling 2026-10-23): `git push`, `gh pr create|ready|merge` and gh token reads are still denied, and gh writes still pass the gh guard. The sandbox, egress, the closed tool list, strict MCP, the credential scrub and every Core-side gate stay; Codex is untouched. Each run records `run.runtime.skip_permissions`; doctor WARNs per repo and for the orchestrator, the Rule of Two names those roles "not guarded (skip permissions)" without failing, and Settings lists each value. `tests/live/test_claude_live.py` pins the CLI behaviour this rests on; re-run it after a CLI upgrade. With `skip_permissions: false` the two modes below apply as written.<!-- end skip permissions -->
- <!-- fullaccess -->**Full-access mode (on by default on a macOS laptop):** `full_access` in `switchboard.yaml` (unset: on on macOS, off elsewhere; an explicit `true` opts in) is inherited by every repo unless its `repos.yaml` entry sets `full_access: false`; it applies only while `worker_user` is unset. A full-access repo's build runs (manual build tasks and composed build agents; Deliver's builder and fix steps before 031 Task 14) have no Bash sandbox and no egress allowlist, full network and the web tools, your environment (SSH agent and gh login included), and nothing is asked (`decide` allows every tool with reason `full_access` after 031's publish deny, the Pair guard and the connector rule). Codex build runs get `dangerFullAccess` and approvals `never`. Model keys stay blanked (but the account's own `model_key_env`), `CLAUDE_CONFIG_DIR` stays the run's account, Core's secrets and the git config pin (hooks, fsmonitor and replace refs off, credential helpers reset) stay; the repo-location variables (`GIT_DIR`, `GIT_COMMON_DIR`, `GIT_WORK_TREE`) are not exported, so a command's own `git init` elsewhere (a test suite's) never writes the shared `.git`, `AskUserQuestion` reaches you and connector writes ask. Validation runs through `FullAccessCheckRunner`: no sandbox, your `HOME`, the network open (`network: true` admitted), receipts `none (full access)`. The laptop `.git/config` guard warns there (`repo.git_config_warned`, one notice per repo and sha256) and refuses only what git cannot use; a change that sets `core.worktree` or `core.bare = true` is named a leaked git pin (`cause: leaked_git_pin` with the key names, never a value) in the notice and doctor, with "do not trust this change". Planners, reviewers, helpers, Scout, Pair and evals keep today's rules. Doctor WARNs per repo; the Rule of Two reports those roles "not confined (full access)". On your own message the orchestrator runs `host_command`, `trust_git_config` and `restart_daemon`, answers any waiting question for you (never a plan approval), pushes a task's committed work (`push_branch`; 031 Task 14 removed `amend_delivery` and the stuck delivery it pushed), and reads the config, worktrees and logs; each is an `operator_ask.acted` event with your message. `integrations_status` and `github_prs` are read-only.<!-- end fullaccess -->
- **Yolo mode (on by default):** `yolo` in `switchboard.yaml` (default `true`) is inherited by every repo unless its `repos.yaml` entry sets `yolo: false`. A yolo repo's Claude runs are never asked: every Bash command and every edit inside the worktree runs unasked, and what used to ask (edits or reads outside the worktree, a changed skill, an excluded command, an escape flag, any command while the sandbox is off) is denied with a reason to the agent. Codex build runs have approvals off (`approvalPolicy: "never"`) inside their sandbox. The sandbox, egress allowlist, credential scrub, the scan of everything that leaves and every operator gate still hold, web tools stay off, and `AskUserQuestion` still reaches you. Pair is retired; its push and gh guard (`runtimes/pair_guard.py`) now checks a composed build agent's commands, whose pushes and `gh pr create|ready|merge` are denied ("agents never publish"). Core does every push itself; what keeps any other yolo run's own commands from reaching GitHub is the sandbox's network allowlist (`sandbox.network_allowed_domains`, empty by default), and adding `github.com` to that list removes that wall, though a worker still gets no GitHub token and no SSH agent to push with. Yolo never covers the orchestrator (skip-permissions mode does). Narrower **permission grants** follow the same rules: repo × roles × request kinds, with an optional expiry, decided by Core before a question is raised and audited per call. <!-- 031 Task 4 -->On your own chat message the orchestrator's `propose_grant` grants at once (`choice`: `hour`, the default, or `grant` until revoked; never `no`): Core makes the proposal, logs an `operator_ask.acted` event with your exact stored message, activates it (`created_by = operator_ask`) and answers the waiting requests it covers, as your tap would. On any other wake it is refused. If the message is not stored, it stays a proposal and your tap creates it.<!-- end 031 Task 4 --> **Settings** work differently: when your own message asks, the orchestrator changes `switchboard.yaml` through Core at once (`change_config`), with no tap. Core validates the whole file with the daemon's own loader, refuses if the file changed meanwhile, keeps a backup, keeps the comments and audits the change; you get a quiet notice with the whole diff, security settings flagged first. Any other wake (a worker's text among them) is refused, and Core's deny set is the floor: it never changes `accounts.yaml`, `repos.yaml`, CLI paths, credential dirs, worker isolation, hooks, plugins, the state and repo roots, or the web login and binding. A change takes effect on the next daemon restart. Doctor WARNs for each yolo repo (naming where its yolo comes from) and grant.

- <!-- agents gh -->**GitHub for agents (full-access repos):** every non-Pair agent run gets `gh` with the daemon's login (`gh_config_dir`, `GH_CONFIG_DIR` plus the sandbox's `allowRead`; operator token names blanked). `read` (planners, reviewers, stack reviewers, helpers, composed read/review/research agents, Scout): `gh pr view/diff/checks/list`, `gh issue view/list`, `gh run view/list` (logs included), `gh repo view`, `gh auth status`, `gh api` GETs under `repos/<registered repo>/` and GraphQL queries. `act` (builders, never helpers): on the task's own PR only (read at every run open: a target PR, a fix delivery's watched PR, the delivered task's watch or PR receipt, a composed parent's PR), comment, edit title/body/labels, reply to and resolve review threads, re-run its CI; Core confirms a thread or run belongs to that PR with the daemon's login first (`RunManager.gh_write_check`, fail closed). Never, for every non-Pair run: `git push` in any form, `gh pr create|ready|merge`, merge/ref writes through `gh api`, token reads. `decide` answers those first, before full access, the compose never-ask rule, grants and yolo (`CORE_PUBLISHES`, `GH_SECRET`, the gh guard in `runtimes/gh_guard.py`). Codex gets the login through the thread's shell policy and its whole-line gh escapes are approved unasked; a full-access Codex builder gets no gh until its PreToolUse hook is proven (C0). Runtime events are redacted before storage. Accepted risk until 036: agents' sandboxes can read the daemon's gh login file; `core/agent_gh.GhCredential` is the seam 036 replaces with a per-task token.<!-- end agents gh -->

Known, accepted risks (domain fronting, CI running builder code before you merge, and the rest) are listed with their mitigations in the [deploy README](switchboard/deploy/README.md) and the M4S spec.

### Connectors

The connectors you linked to your Claude account (claude.ai) or your ChatGPT account (apps), such as Linear or Notion, can reach Switchboard. Nothing loads until `switchboard.yaml` lists them (`connectors: {claude: [...], codex: [...]}`), and then only those:

- **Who gets them:** the orchestrator's own session, the one your message starts<!-- 031 Task 4 -->, and an agent (`task_event`) wake's session (031), which keeps the connector egress<!-- end 031 Task 4 --> <!-- orchestrator first -->and a worker question's session<!-- end orchestrator first --> (never <!-- 031 Task 4 -->another<!-- end 031 Task 4 --> non-user wake), and the planner and builder runs of a repo with `connectors: true` in `repos.yaml`, on Claude or Codex. Never a reviewer, stack reviewer, validation, helper, Scout or Pair run.
- **Reads run, writes ask.** A tool whose bare name matches `connectors.read_tools` (`get_*`, `list_*`, `search*`, `fetch*`, `query*` by default) runs unasked. Every other tool of a listed connector waits for your **Allow** or **Deny**, every time and in yolo repos too; no permission grant covers it and there is no "Always allow". The orchestrator's write is a card in the chat and on Telegram that expires after `approval_timeout_seconds` (and at a restart); its record keeps the call's input as a sha256 only (migration 22, `connector_approvals`). <!-- 031 Task 4 -->**Your own message is the exception:** a write the orchestrator makes while it handles your chat message runs with no card, and Core logs an `operator_ask.acted` event with the tool, the connector, the input's sha256 and your exact stored message. If that message is not stored, it asks Allow as before. Any other write the orchestrator makes (an agent wake's) still waits for your Allow.<!-- end 031 Task 4 --> A Claude worker's write is a permission question of kind `connector_write`. **Codex connectors are read-only for now**: whether Codex asks before an app call is not verified yet (live checklist C5), so every Codex app tool is off but the reads Codex itself lists as read-only, a write Codex asks about is declined, and one that runs anyway fails the run. A tool of a connector you did not list is denied.
- **How they load.** The Claude CLI drops claude.ai connectors under strict MCP, so a connector session runs without it and Switchboard checks what loaded right after the CLI starts: an unlisted claude.ai connector is switched off, and any other MCP server (or an unlisted connector that stays on) loads with a warning in the daemon log naming it (softer check, 2026-10-29: it used to close the session, and the orchestrator with it). A status the CLI cannot report still refuses. Codex threads turn `features.apps` on from Switchboard's own flags only, with every app off but the listed ones, and each of those with every tool off but its read tools (named from Codex's `app/read`); an app call that is not allowed fails the run at its first notification.
- **Egress:** on a server, connector sessions run in `sb-mcp` (the model hosts plus `connectors.hosts`), and an opted-in repo's builder namespace gains the same hosts; `sb-ro` never changes.
- **Rule of Two:** a connector adds untrusted input (`connector_untrusted`) and sensitive access (`connector_read`); its writes are gated by you (`connector_write_approval`; for Codex, turned off: `connector_writes_off`), and the evaluator calls a write through the real permission path to prove it. On a server it allows a gated session exactly the connector hosts its namespace was rendered with. Without that gate the role FAILs. Accepted risk: the orchestrator reads unfenced connector text in the session that can start and steer runs (writes still ask<!-- 031 Task 4 --> unless your own message is being handled, then they are logged with it<!-- end 031 Task 4 -->, and only your own message starts or steers a run), and an opted-in planner or builder could copy what it read into a commit. Doctor WARNs per opted-in repo. The [deploy README](switchboard/deploy/README.md#connectors-subscription-connectors) has the setup and the connectors live checklist.

<!-- 049 -->
### MCP servers installed from chat

Ask the orchestrator to install an MCP server and Core does the rest; the orchestrator only drafts. Spec: `docs/superpowers/specs/2026-11-03-049-mcp-install-from-chat-design.md`. Plan and decisions: `docs/superpowers/plans/2026-11-03-049-plan.md`.

- **Draft (`install_mcp`, `core/mcp_install_draft.py`).** Only while it handles your own message, and only when that stored message names the server, its URL's host or its package (a README or a tool result cannot start one). The forms: an `https` URL (plain `http` only for localhost; no credential in the URL or its query), an absolute command, a pasted `.mcp.json` snippet (values dropped, keys kept; the result tells you to rotate a pasted secret, and the audit's copy of your message has them cut out), or a package. A launcher line (`npx -y pkg`, `uvx pkg`) becomes an npm or PyPI package; docker, bun, `sh -c` and other unpinnable commands are refused. One row in `mcp_installs` (migration 33), audited with `operator_ask`.
- **Scope.** `@orchestrator` by default; `@jam:<alias>` (that repo's jams) or `@builders:<alias>` (its build runs, never reviewers, planners, Scout, helpers or composed agents) when you name them. Repo `allow_mcp` is not needed: it governs `.mcp.json` servers only.
- **Card.** In Chat: the exact URL or command, the package and version, one password field per env or header key, the tools, and for a re-pin what changes. Values go to `<state_dir>/mcp-secrets/<id>.json` (0600, inside the state dir that sandboxed commands cannot read) and never come back through the API.
- **Install and probe (`core/mcp_packages.py`, `core/mcp_probe.py`).** A package is installed once under `<state_dir>/mcp-packages/<name>-<id>` at an exact version (npm `--ignore-scripts`; uv, wheels only), and the installed binary is what gets pinned. Core then starts the server once (cwd `/`, PATH/HOME/LANG plus its own values, its own process group, 30 s, 2 MB) or calls it over HTTP, and keeps each tool's name and `readOnlyHint` only: descriptions are never stored. An OAuth server fails with "needs OAuth sign-in". Error lines have the values redacted.
- **Approve.** One transaction: `mcp_pins.pin_one` under the scope key (refused when the binary, its file arguments, the definition or the values changed since the probe: "Retry"), the install `active`, a previous one `superseded`. **Deny**, **Retry**, **Discard** do what they say; a check running when the daemon stops fails ("Retry"). `remove_mcp` drafts a removal that unpins on approve. Nothing is deleted.
- **Load.** Every session open re-reads the scope's active installs and their values and verifies each against its live pin: the orchestrator's own session and its connector wakes (`claude_brain`), a jam or builder run (`RunSpec.installed_mcp`, verified by the Claude runtime). A mismatch skips that one server with an event or a run note. Read-only tools run unasked (inside the permission gate, never `allowed_tools`), any other tool asks: the connector card for the orchestrator (or runs audited on your own message), the run's usual ask for a builder, and a jam (a helper) is denied it. Codex runs get none and a note.
- **Rule of Two.** An installed server counts as pinned, not external (C), like a pinned repo server. On a server its network reach is the scope's namespace; `switchboard doctor` WARNs for a URL host the namespace does not allow (a card-approved host list is a follow-up), and FAILs an active install whose pin no longer matches ("re-install it from chat").
<!-- end 049 -->

---

<!-- 012 -->
### The tool gateway (012)

Agents read outside facts through one command, `sb-tool`, that Core runs on the host with Core's own credentials. The agent never holds the Linear key or the gh login. Off by default (`tool_gateway.enabled`), and every tool starts disabled for every role.

- **The verbs.** `sb-tool list` shows the tools this run may call, `sb-tool search <words>` finds one, and `sb-tool call <tool> <args>` runs it. A call writes the result to `.switchboard/tools/<run>-<nnn>-<tool>.txt` in the run's worktree and answers with that path; the agent greps or reads the file. No tool schema enters the context window.
- **The first tools** (all read-only): `linear.issue <ID>` (`sb-tool call linear issue ENG-12`), `gh.pr.view <n> [--repo owner/name]` (a registered repo only; the task's by default) and `docs.search <words>` (the `.md` and `.txt` files under `tool_gateway.docs_paths`).
- **How the call reaches Core.** The agent types `sb-tool ...` in Bash. The policy recognises the line (`policy.SB_TOOL`) and the run's PreToolUse hook hands it to Core (`RunManager.sb_tool`, `gateway/service.Gateway`), then denies the shell command with Core's answer as the deny reason, which the CLI shows the model. The hook always answers deny within 45 s (`SB_TOOL_HOOK_TIMEOUT_S`; a timeout or an error is the fixed `unavailable` answer), inside the CLI's 60 s hook timeout, because a hook that timed out would not deny and a skip-permissions run never reaches the callback. The line never runs in a shell, whether or not the CLI goes on to the permission callback; a line with shell syntax after `sb-tool` is still Core's and fails its parser; the callback answers the same way if it is reached (the agents-push shape). No socket or port is opened to workers. The run id is the session's own, never something in the line.
- **What Core checks, on every call.** The gateway is still on and the run's role still has the tool (a revoke reaches a live run at its next call). The line is one line of plain words split by spaces or tabs: a newline or any other control or space character fails it (`bad_args`), and a quote, `$`, `;`, `|`, `&`, `>`, a backtick, `=` or a glob fails it (`plain_args`). Each tool checks its arguments against an allowlist, and Core builds gh's argv itself with a fixed field list. A per-run limit (`rate_per_minute`, default 20) is checked first, before anything costly; repeated limited calls in one minute are one audit row, then one row with their count (`repeated`).
- **The output.** Redacted with `activity.redact` first, then cut at `max_output_bytes` (default 256 KiB), so a cut never leaves the front of a token; fenced as data, and written without following a symlink (a planted `.switchboard/tools` link fails the write). gh's stderr is never echoed.
- **docs.search's bounds.** One search looks at no more than 20,000 entries, reads no more than 16 MiB (2,000 files, 1 MiB each) and stops after 10 s, checked inside the walk, and says where it stopped. It walks with `os.fwalk` (no symlink followed) and reads a file only when, opened with `O_NOFOLLOW|O_NONBLOCK`, `fstat` shows a regular file with one link: a planted symlink, hardlink or FIFO is skipped. The config refuses a `docs_paths` entry inside (or holding) the worktree root, the repos root or the state dir.
- **Errors.** One JSON line with a code: `plain_args`, `bad_args`, `unknown_verb`, `unknown_tool`, `not_allowed`, `rate_limited`, `not_found`, `not_configured`, `unavailable`, `off`. A backend that is down answers at once and the run goes on.
- **The audit.** Every call, ok or not, is `run.runtime.tool_call` on the run and `agent.tool_call` (with `run_id`) on the task's timeline: verb, tool, redacted arguments, verdict, error code, file and size, registry version.
- **Who gets it.** Claude runs whose role has at least one enabled tool: persona runs by their role (`plan`, `build`, `review`, `review_stack`, `qa`), composed agents by their capability (`build`, `review`, `read`, `research`). Never Codex (no proven pre-tool hook yet), a helper, a jam or a Scout study. Such a run's first prompt gets one line about the verbs; with the flag off, nothing a worker sees changes. `tool_gateway` is never a crew knob (`knobs.DENIED_PREFIXES`) and never a chat config change.
- **Scope to know before you enable a tool.** `linear.issue` reads any issue Core's Linear key can see, not only the task's. `gh.pr.view` reads any PR of any registered repo, not only the task's. A composed parent that may spawn a capability listed under `roles` gives its child that capability's tools.

```yaml
tool_gateway:
  enabled: true
  roles:
    build: [linear.issue, gh.pr.view]
    plan: [linear.issue, gh.pr.view, docs.search]
  docs_paths: [/Users/you/notes]
```

Spec: `docs/superpowers/specs/2026-11-12-012-tool-gateway-design.md`. E2E: `tests/e2e/test_012_tool_gateway.py`.
<!-- end 012 -->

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
- **Workspace hooks:** `after_create`, `before_run`, `after_run`, `before_publish`, `before_remove`. They run in the task's worktree through `check-worker` hook mode, offline.
- **Event hooks:** `stalled`, `cap_reached`, `question`, `delivered`, `cancelled`, `failed`. Root-owned scripts that get a JSON payload on stdin; `fatal: true` is allowed only on `stalled`, `cap_reached` and `question` (a step is open).

Each hook is fatal or non-fatal according to a policy table.

**Parallel builders on one repo.** Worktrees isolate files only, so Core hands hooks, checks and agents per-delivery names (`SB_RUN_SLUG`, `SB_DB_NAME`, `COMPOSE_PROJECT_NAME`) and a leased block of ten ports (`SB_PORT_BASE`). A hook that creates a database or a compose stack from them, and removes it in `before_remove`, keeps two deliveries apart; `workspace.copy` brings in files such as `.env.test`, and `concurrency: serial` is the escape hatch for a resource that can't be split. Doctor warns on secrets in the copy list, hard-coded ports and a missing teardown. Recipes: the [isolation cookbook](docs/superpowers/reference/isolation-cookbook.md).

**The hook guard.** **Agents can't register hooks.** Before any session starts, the guard compares these files in the worktree with the base branch:
- the hook files and settings keys;
- anything under `.claude/{skills,agents,commands}`.

A difference refuses the start and asks you, and **Restore** puts the base version back.

The dashboard's **Health** card shows a task's heartbeat, its caps and its hook runs.

---

## 5b. The attention gate

<!-- Pair Task 2 -->
Every event that wants your eye passes one pure function, `attention.decide`, and comes out as one of three things:
- **Interrupt:** a push to you. A task has at most one open interrupt, and a newer one replaces the older (the older is closed and points at its replacement).
- **Unread:** a badge on the task and no push. Opening the task acknowledges it and closes its unread items.
- **Drop:** nothing. A finished task drops everything except final outcomes (`pr.merged`, `task.stopped`, `pr.ready`, `review.ready`), and a Ready item for a PR that is already merged or closed is dropped.

**Rules, first match wins.** Closed task, then ended PR, then seeded (state replayed at startup is never news: dropped, unless it is blocking, which is shown but never pushed), then blocking or interrupt-class or unknown kind (interrupt), else unread. A blocking event is never unread and never dropped. Every emitted kind must be classified in `INTERRUPT_KINDS` or `UNREAD_KINDS`; a test scans the source for a kind that is not.

**When an interrupt pushes.** It is held while you are looking at that task (the dashboard reports focus per stream; focus ends when the stream moves or drops) and for 30 seconds after the task's last push, so a burst merges into one. With no dashboard connected the push goes out. Held items are listed until sent.

Records live in `attention_items` (keyed by a unique event key, so a repeat is one item); a Pair reviewer's events report under its Pair task. Code: `attention.py` (rules) and `attention_store.py` (records, presence).
<!-- end Pair Task 2 -->

<!-- Pair Task 3 -->
**Telegram goes through the gate.** Every message to your phone carries the item the gate recorded with it, in the same transaction as its message row. `TelegramChannel.post` needs that item, and a guard test fails when any code path writes the outbox, calls the Bot API's send or records an operator message without one.
- **What still reaches the phone:**
  - questions and approval cards;
  - grant and helper proposals;
  - a reply to your own message or tap (`chat.reply`, also every command answer);
  - Core notices (`core.notice`: account health, the orchestrator's warnings, GitHub issue intake, and any recorded row handed over without an item, which is logged);
  - a watch that needs you (paused after failed reads, or past its deadline).
- **What is now web only (Unread):** the orchestrator's text from any wake other than your message (`chat.relay`), waiting for capacity, and the PR watcher's other notices (comments, checks, the judge, drafts). <!-- 075 Task 1 -->A merged PR (`pr.merged`) and a PR closed without a merge (`prwatch.closed`) are news, not a call to act: a Feed line and the task's unread dot, never a push, even on a finished task. A notice with no task (`core.notice`, `advice.change`) stays a push, because an unread item needs a task to show on.<!-- end 075 Task 1 --> A closed task's notice is dropped.
- **Held, then merged.** A held interrupt waits per task. The channel checks it again when the 30-second burst ends (a timer, and the daemon's tick as a backstop), and when you leave the task. Everything it held then goes out as one message: the texts joined by a blank line, with the newest one's buttons. A text whose question was answered meanwhile is left out.
- **Focus.** Each dashboard event stream starts with an `event: hello` frame carrying its `stream_id`. The page reports what it shows with `POST /api/focus {"stream_id", "task_id"}` (404 for a stream that is not live). When a stream moves to another task or closes, the tasks nobody looks at any more are released. The daemon has one `Presence`, bound to Core, and every gate call decides with it. <!-- Pair Task 17 --> The dashboard reports it from the app shell (`web-ui/src/lib/focus.ts`): on every route change the task of `/tasks/<id>` (and its plan and report pages), otherwise none; a hidden tab reports none and a visible one reports its task again; each new stream (after a reconnect) reports again under its new id. So a plan approval for the task you have open waits on Telegram, and is sent once when you leave it or close the tab (`web-ui/e2e/look-home.spec.ts`). <!-- end Pair Task 17 -->
- **Restarts (R8).** An interrupt decided live but never sent (held, or still in the in-memory outbox) is sent once by `resend_undelivered`. A pending question no gate has seen is recorded **seeded**: shown, never pushed. A message Telegram rejects for good is not tried again.
- **Questions.** `attention_store.event_for_question` is the one mapping from a question to an event: blocking, keyed `question:<id>`, under its run's or workflow's task.
<!-- end Pair Task 3 -->

<!-- Pair Task 5 -->
The Inbox and Home read through the gate. `inbox._all` maps each item to an
event (`inbox.event_of`; a question's comes from
`attention_store.event_for_question`) and keeps only the Interrupts: a Drop is
gone, an Unread is not a card but a dot (`unread` on Home's Moving rows and the
Tasks list rows, from `attention_store.unread_tasks`). One item stays per task
(a blocking one, then the newest). "PR ready" ends when the PR's watch stops as
merged or closed (noise fix 5). `POST /api/tasks/{id}/ack` is the operator
looking at the task: it clears the dot and the "Plan ready" notice for the plan
already seen (a new plan is a new notice; noise fix 6). A Moving row carries the
open Deliver step (`step`, from `stalls.step_label`), the correction `cycle`
while that step is a build or a review, and `age_seconds`.
<!-- end Pair Task 5 -->

<!-- Pair Task 14 -->
**Deliver's noise fixes 1 and 3** <!-- 031 Task 14 -->(retired with Deliver; kept as history)<!-- end 031 Task 14 -->**.**
- **The same blocker twice stops the delivery.** Every blocker of a delivery is keyed by its packet id plus a hash of its normalised text (casefolded, whitespace collapsed, numbers and SHAs dropped) and recorded in `blocker_keys` with the cycle it appeared in. A blocker is a correction packet (review, validation, agent config), a builder's `blockers` entry, or a step run's `decision`.
  - The first time, the delivery carries on: a correction cycles, and a blocker or decision asks you once (its attention item is keyed by the blocker, so a decision and the builder's blocker on the same issue are one push).
  - If **any** key comes back in a later cycle, the loop stops with one `stuck_repeat` question and one `deliver.stuck_repeat` interrupt: "Stuck on the same issue after N rounds: <sentence>". It offers Publish draft (when there is a candidate), Manual and Cancel, never One more cycle. A repeated decision is denied with that sentence and its step fails.
  - The check runs before the cap, so the cap question's One more cycle is only ever offered when the new packets differ.
  - **Validation packets** follow their own rule, because a check's summary ("The required check unit failed.") is the same for any failure. They are keyed by their evidence (the failing tests and first error lines, with durations and addresses dropped), and they stop the delivery only when the same evidence comes back **3 cycles in a row**. A different failure, or a cycle without it, resets the count.
- **A crash is retried once by itself.** The count is per (task, step), not per run, so a restart (a new run) still reaches "second". A question the run was waiting on is cancelled first, and a run that had finished its turn (`idle`) is not retried. Once the retry goes through, the first crash records `crash.first` (Unread); it resumes the run's session, or, with no session yet, restarts it: a step goes back to `pending` and the engine starts it again as a new run, and a manual run starts again with `start_task`. A daemon restart before a session started takes the same path. A second crash for the same (task, step) records `crash.second` (Interrupt) and asks the failure question as before. `settings.auto_retry_crash: false` turns the automatic retry off.

Code: `workflow/blockers.py`, `core_steps.return_to_builder_tx`, `engine.decision_asked` / `restart_crashed`, `runs.RunManager._crash_retry`.
<!-- end Pair Task 14 -->

<!-- Pair Task 18 -->
**Config errors once; a run that never got a session.**
- **A check that cannot run as configured** (a required command with EPERM or EACCES in its output or a sandbox deny, exit 126 or 127, or exit 64: `validation.environment_failure`) is not a correction: the builder could not fix the operator's validator. The validate step fails with one `config_error` failure question and one `config_error` interrupt, keyed `config_error:{repo}:{check}:{normalised first line}`. Its text is one plain sentence, "The {repo} check `{name}` can't run as configured: {reason}. Fix it in the validator, then Retry." (paths cut to their last part, SHAs dropped). Retry is `retry_validation`: it re-runs the validate step, never the builder. No cycle is spent.
- **The same error on another delivery** raises no question. Its validate step waits (step state `waiting`, its key in the step input; stage reason `waiting_config`, "Waiting on a config fix") and records a `config_error.waiting` Unread keyed by its task. Any answer to the open question (Retry, Manual, Cancel), or its task closing, kicks every delivery waiting on that key; the waiting step runs again once no question with the key is pending. Doctor's `validation config` WARN lists the open ones.
- **A run with no session.** The heartbeat's first rule, `never_started`: a starting or running run with no session id for `heartbeat.session_start_seconds` (300; never while it is moved or reopened). `check_stalls` sends it down Task 14's crash path (`runs.failed(run, "crash", "never_started")`): restarted once per (task, step), then one `crash.second` interrupt.

Code: `validation.environment_failure` / `config_error`, `core_steps.ValidateStep._config_error` / `release_config_waits`, `heartbeat.evaluate`, `runs.RunManager.check_stalls`.
<!-- end Pair Task 18 -->
<!-- Pair Task 4 -->
**Every producer records its own item.** Each notice is recorded with its
attention item, under its task, in the producer's own transaction, so the
focus hold and the 30-second burst apply to it: "PR opened" is `pr.ready`, a
manual plan's "Plan ready" is `plan_mode.ready`, a stack review's result is
`review.ready`, a write-back the leak scan held is `gate.linear_held` (sent for
a `done` task too), and Linear's intake notices are `core.notice` (no task
exists yet). A finished turn is `run.turn_finished` (Unread: the task's dot),
for manual and workflow runs alike. A reply to your own message closes once
Telegram has it, so it is never left as an open interrupt.

**Items close.** A question's item closes when it is answered or cancelled
(`attention_store.close_key_tx`, by `question_key`: the body's
`attention_key`, a blocker's or a config error's, else `question:<id>`, the
same key its item was recorded under). When a task becomes `done` or `cancelled`, or its PR watch stops as merged or closed, every open
item of the task closes (`close_for_task_tx`), except a final notice still on
its way to Telegram ("PR opened", the merged PR): it closes once sent, so a
held notice is never swallowed. A merged or closed PR's notice also closes
once sent when it has no task.
<!-- Pair Task 21 -->
A delivery's task is `done` once its PR is open, so its PR items ("PR
opened", a watch notice that needs you, a Linear write-back held for a
possible leak) stay open after they are sent, but only while the PR's watch
lives. When you stop the watch, or it times out, those items close
(`close_watch_items_tx`; the timeout notice itself closes once sent), and a
delivery that is never watched closes them once they are sent. A held
write-back also closes when you allow it (`outbox.retry`). None of them is
left open for ever. Stopping a watch does not end the card's "PR ready" (the
Inbox reads it from the delivery while the PR is open); you can clear it
there.
<!-- end Pair Task 21 -->

**Noise fixes 2 and 7 to 11.**
- **Chat echo (8).** A message you send to a run records `run.turn_source`;
  when that turn ends the orchestrator is not woken to retell it
  (`orchestrator.agent.started_by_operator`). A turn nobody messaged still
  wakes it.
- **First stall (9).** Unread (`stall.first`), never Telegram;
  `heartbeat.notify_first_stall` (default `false`) adds a web notice row. The
  second stall's question interrupts as before.
- **Digest (10).** Counts only ideas still new and created since the last
  digest; none, no digest; no "0 minutes". It is `improve.digest`, web only.
- **Cache TTL (11).** The monthly note goes out only when the advice is to
  change the TTL, as `advice.change`.
- **Escalated routine questions (7).** The orchestrator's plain note is the
  headline; the worker's own question follows the Details link as
  `Question: …`, and the word "Routine" is gone. The orchestrator answers
  questions about what Switchboard can do instead of escalating them. A
  failure card names its stop in words ("Delivery hit its correction limit").
- **Miner (2).** Findings with the same pattern key are one finding: a
  read-only stretch is keyed by its type alone, and a later mine adds its
  sessions to the finding while it is still new.
<!-- end Pair Task 4 -->

<!-- Pair Task 11 -->
**Limits, crashes, stalls and restart for every run** (Deliver step runs and
manual runs; `core/run_recovery.py`, called first by `runs.failed`).
- **A usage limit with another account free** moves the run there by itself
  (P1's `_auto_move`) and records `run.account_moved` (Unread). The moved
  session's prompt starts "continue where you left off".
- **No other account and a known reset:** the session closes and the run
  waits quietly: it stays `running` with no session, records `run.limit_wait`
  (with the reset) and `capacity.waiting` (Unread). No question, no push, and
  the heartbeat leaves it alone. It lends its global run slot (its account
  slot stays held), and its task card reads "Waiting for capacity until
  <time>" (`waiting_until`). Each tick resumes its session at the reset,
  or moves it as soon as another account frees (`run.limit_wait_ended`). With
  no reset time known, the failure question is asked as before.
- **Crashes:** a first crash counts for 30 minutes (`CRASH_WINDOW`, inclusive),
  so a task that crashed long ago retries once again. `heartbeat.session_start_seconds`
  is capped at 1500 s, so a restarted run that never starts either is the
  second crash (one question), never restarted for ever. A `never_started`
  crash after a `never_started` first one is the second whatever the time,
  so a restart that waited in the queue is not restarted again.
- **Stalls:** the first restarts quietly (`stall.first`), the second is one
  interrupt (`stall.second`), for step runs (their workflow) and manual runs
  (Task 10's policy) alike.
- **Restart:** live runs are re-attached as before and nothing is notified; a
  run waiting for a reset is re-armed from its `run.limit_wait` event, never
  resumed at once on its limited account.
<!-- end Pair Task 11 -->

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
  - **Capacity** decides which account a run gets. The reviewer prefers an account the builder never used.
  - <!-- fullaccess accounts -->**No step waits while an account is free** (`account_fallback`, default `true`). The persona's runtime is a preference: with none of its accounts ready, a delivery step runs on a ready account of the other runtime, with that runtime's default model and its own tool profile. A review with no independent account ready runs on the builder's account in a fresh session (never resumed), and its verdict records `review.same_account`. A checkout that already ran on one runtime stays on it. Each fallback is a `run.account_fallback` event (what the step wanted, what it got, why). A cooldown or usage reading past its window's reset counts as reset. Off: steps wait, as before.<!-- end fullaccess accounts -->
  - **"Retry on another account"** moves stuck work.
  - **The orchestrator follows a ready account** (`orchestrator_account` is its preference). When its own turn ends on the usage limit (a 429, or the CLI's "hit your … limit"), that account cools down until the reset time the message names, and the same wake runs again on the next ready Claude account (each at most once), with one chat line saying which. With none ready you get one message saying when one is back.
- **Personas (M3b):** editable worker profiles (Planner, Builder, Reviewer, Stack Reviewer) set the model, the instructions and the role. The **task mode** picks which personas a task uses.
- **Plan mode: Plan ready and Open docs PR.** A manual task in mode `plan` runs the read-only Planner, which writes its design to `.switchboard/plan.md` in the task's worktree (it is told that a skill's "write the spec to docs and commit" step means that file).
  - When the run goes idle with a readable plan, Home and the Inbox say **Plan ready** (the item opens the task), and Telegram gets one notice per new plan content (keyed by its sha256).
  - The task page and the run page's Result show the plan as plain text.
  - **Open docs PR** (with a confirm): Core, not the agent, commits the plan to `<plan_docs_dir>/<date>-<slug>.md` on `sb/<task>-plan` off the default branch, pushes it and opens one draft PR, through the publish step's own scan, push and exactly-one-PR listing. A later click adds a commit to the same PR. A secret in the plan, a repo with no `github:` or no plan is refused in plain words. `plan_docs_dir` (repos.yaml) wins; else the repo's own rule in its root `AGENTS.md`, then `CLAUDE.md` (one folder ending in `plans`, and one ending in `specs`, plain repo-relative paths only; two different ones or a `..` path is no rule); else `docs/superpowers/specs` when the default branch has it, else `docs/plans` (`workflow/plan_paths.py`, the same answer a composed task's plan approval uses).
- **Runtimes (M3a):** Claude runs through the Claude Agent SDK; Codex runs through its app-server protocol.
  - Each run has one writer per workspace.
  - Usage (tokens, cost) is recorded for caps.
  - Codex's features are pinned off where they would widen access.

---

## 10. Where state lives

| what | where |
| --- | --- |
| Tasks, runs, steps, questions, accounts, PR receipts, usage, hook runs, permission grants, port leases, the backlog, PR watches, GitHub issues, helper requests, improvement findings, chat attachments, connector write approvals, design mockups, settings changes, <!-- 031 Task 1 -->composed tasks (their agents, notebooks and waits), <!-- end 031 Task 1 --><!-- workspace Task 1 -->run transcripts (each tool's input and result, redacted, for the dashboard), <!-- end workspace Task 1 --><!-- stacked PRs Task 1 -->composed tasks' PR stacks, <!-- end stacked PRs Task 1 --><!-- 047 Task 1 -->jams (their messages, drafts and distils), <!-- end 047 Task 1 --><!-- 048 Task 1 -->agent sessions that are not runs (orchestrator turns, the PR judge, the labeller, asks) and their transcripts, <!-- end 048 Task 1 --><!-- 049 Task 1 -->MCP servers installed from chat (their scope, definition keys, probe result and state; values live in a 0600 file per install), <!-- end 049 Task 1 --><!-- 028 -->check results at the base commit and their classes, <!-- end 028 --><!-- 034 -->the 034 gate checklist and its results, <!-- end 034 --><!-- 052 -->each run's crew session and its reason-coded stop, <!-- end 052 --><!-- 054 -->crew rule-proposal PRs judged by the evals, <!-- end 054 --><!-- 056 -->agent sessions' usage per call or turn, <!-- end 056 --><!-- 055 -->the review conversation on GitHub (posted verdicts, findings and the items read), <!-- end 055 --><!-- review-outcome learning -->review outcomes per finding and per conversation, <!-- end review-outcome learning --><!-- 013 -->composed plans' tasks (their state, builder, branch and PR), <!-- end 013 --><!-- 032 -->the Research Scout's study queue, <!-- end 032 --><!-- 073 -->Human QA asks (the testers asked, their answer), <!-- end 073 --><!-- 071 -->merge requests (the operator's Merge press and its state), <!-- end 071 --><!-- 033 -->the operator's preferences memory, <!-- end 033 --><!-- 075d -->the slow calls run as jobs, <!-- end 075d --><!-- 077 -->the PR reviewer's requests, runs and outbox, <!-- end 077 --><!-- 081 -->the CI watcher's check rows, saved-log index, hold approvals and CI states, <!-- end 081 --><!-- 091 Task 1 -->native tasks (their briefs, PRs and wakes), <!-- end 091 Task 1 -->the event log | the Core SQLite database (one writer; additive migrations, <!-- 031 Task 1 --><!-- 031 Task 14 --><!-- 048 Task 1 --><!-- 049 Task 1 --><!-- 034 --><!-- 052 --><!-- 054 --><!-- 056 --><!-- 055 --><!-- 013 --><!-- 032 --><!-- 073 --><!-- 071 --><!-- 033 --><!-- 075d --><!-- 077 --><!-- 081 --><!-- 087 T1 --><!-- 088 T6 --><!-- 088 T13 --><!-- 090 Task 3 --><!-- 090 Task 4 --><!-- 090 Task 5 --><!-- 091 Task 1 --><!-- spend watch index -->now version 60<!-- end spend watch index --><!-- end 091 Task 1 --><!-- end 090 Task 5 --><!-- end 090 Task 4 --><!-- end 090 Task 3 --><!-- end 088 T13 --><!-- end 088 T6 --><!-- end 087 T1 --><!-- end 081 --><!-- end 077 --><!-- end 075d --><!-- end 033 --><!-- end 071 --><!-- end 073 --><!-- end 032 --><!-- end 013 --><!-- end 055 --><!-- end 056 --><!-- end 054 --><!-- end 052 --><!-- end 034 --><!-- end 049 Task 1 --><!-- end 048 Task 1 --><!-- end 031 Task 14 --><!-- end 031 Task 1 -->) |
| The code | per-task git worktrees `<worktree_root>/<repo>/t_<id>` on branch `sb/<task>`, plus read-only review checkouts |
| Publication journal | under the state directory: what was pushed and opened, so a retry can't repeat it |
| LangGraph positions (M5) | `graph-saves.sqlite` next to the database, separate from Core, and only ever read for position |
| <!-- 032 -->Research Scout sandboxes | `<worktree_root>/_studies/<study id>/`: a study's read-only project copy and copies of Switchboard's docs; deleted when the study is collected<!-- end 032 --> |
| Chat attachments | `<worktree_root>/_attachments/<id>/<name>`, one row each in the database (size, sha256, kind); dirs 0750, files 0640, so agents can read them and never change them. Uploads never sent are removed after 24 hours |
| Design mockups | `<state dir>/mockups/<sha256>` (0700, the daemon's only), copied from `.switchboard/mockups/` when a question is raised or a plan accepted; one row per file and slot in the database. Telegram's renders are cached beside them as `<sha256>.png`. Kept for now (a retention sweep is a follow-up) |
| Task notes | before a worktree is removed (a close, a cancel, the sweep), its `.switchboard/*.md` and `.switchboard/out/<step>/*` are copied to `<state>/notes/<task>/<UTC stamp>/`. Symlinks and hard-linked files are skipped. Each file is capped at 1 MiB and each copy at 50 files and 5 MiB; files are 0600 and are never deleted. `read_task_notes` reads them |
| Configuration | `switchboard.yaml` (daemon), `accounts.yaml`, `repos.yaml` (repos, hooks, `egress.hosts`) |
| Secrets | each tool's own token files, owned by the daemon user and never passed to workers |

Nothing is ever deleted silently: cancelled tasks, failed runs and old saves stay as records.

---

## 11. What you use: Telegram, dashboard, CLI, doctor

- **Telegram:**
  - questions with buttons;
  - `/status` (runs, the queue, drafts; agent-written titles are marked `[agent-written]`);
  - "PR opened" and failure notices;
  - `/watch` and `/watches` for the [PR watcher](#4a-the-pr-watcher);
  - approval cards for permission questions (Allow, Deny, Always allow) and `/grants` to revoke a permission grant.
  - <!-- 086 T9 -->behind two flags, off by default: Always allow behind More… (`telegram.always_behind_more`) and a Merge button on a PR-ready notice (`telegram.merge_button`); see [Operator UX (086)](#operator-ux-086).<!-- end 086 T9 -->

  It never shows agent text that hasn't been checked.
- **Dashboard (installable PWA):** four places, Home, Tasks, Chat and Settings, described in [The dashboard](#the-dashboard) below.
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
  - `grants list` / `grants add` / `grants revoke` (permission grants)
  - `openapi`

  [switchboard/README.md](switchboard/README.md) has all of them.
- **`switchboard doctor`:** one line per check, PASS / WARN / FAIL, each with its fix. Run it after any change.
<!-- Pair Task 15 -->
- **GitHub repo checks (doctor):** for every repo with `github` set, doctor asks GitHub
  through the daemon's own gh login:
  - `github push rights <alias>`: PASS when that login can push to the repo;
  - `github branch protection <alias>`: PASS when the default branch has a protection
    rule or a ruleset that requires a pull request. When both lookups answer 404 it reads
    "unprotected: an agent with push rights could push to `<branch>`". Any other error
    reads "unreadable: `<reason>`".

  Both are WARN, never FAIL, in this build: no agent pushes (Core publishes Deliver's
  PRs). Design B makes them FAIL once an agent gets push rights.
<!-- end Pair Task 15 -->

### The dashboard

The dashboard is about **tasks**. It works on a phone first, follows your device's light or dark setting (Settings, then General, then Appearance, can force one), and uses the same few words everywhere: *Needs you*, *Working*, *Waiting*, *Stuck*, *Failed*, *Done*, *Cancelled*.

<!-- Pair Task 25 -->
**Five places** and a **+ New** button that starts a task. A desktop has a rail on the left: Home, Agents, Chat, Jam and Settings. A phone has a bar at the bottom with four items, Home, Agents, Chat and **More**; More opens a sheet with Jam and Settings, and is marked as the current place on those pages. **Home** has two tabs, *Needs you* (the board) and *Activity* (the Feed below), kept in the URL as `/?view=activity`; `/feed` redirects there. **Agents** has five tabs, <!-- 048 -->*All agents* (every agent, [§5d](#5d-agents-every-agent-ask-and-the-terminal-look)), <!-- end 048 -->*Tasks*, *Sessions* (the Workspace), *Worktrees* and *Issues*; `/agents` opens <!-- 048 -->All agents (an old `/agents?view=` link opens Tasks)<!-- end 048 -->, and every old link (`/tasks`, `/tasks/<id>`, `/runs/<id>`, `/stack-reviews/<id>`, `/workspace/...`, `/worktrees`, `/issues`) still works, shown inside the Agents tabs and marking Agents as the current place. Home's badges are the *Needs you* count and Activity's unread count (both update live); Agents' pulse shows while tasks are moving. On a desktop, `g` then `h`, `a`, `c`, `j` or `s` goes to Home, Agents, Chat, Jam or Settings; `g t`, `g w` and `g i` open the Tasks, Worktrees and Issues tabs, and `g f` opens Activity. `web-ui/e2e/look-nav.spec.ts` checks every link, one current place at a time, the badge, the 44 px tap targets and that the bar leaves the page's last block clear.

![The phone's bar and its More sheet](switchboard/web-ui/e2e/screens/look-t25-more-light-phone.png)
<!-- end Pair Task 25 -->

The places:

<!-- Pair Task 17 -->
- **Home** is a board of task cards (`GET /api/board`), in columns on a desktop and stacked sections, each with its count, on a phone:
  - *Needs you*: tasks with an open item waiting on you, the one waiting longest first. Its card's button is the item's own action (Approve, Answer, Open PR). The Linear and GitHub intake rows, and the items that belong to no task (a finished stack review, a question no task owns), sit under it and count in it.
  - *Working*: tasks with a live run or a delivery between steps, newest activity first.
  - *Done*: merged, ready or closed done, newest first. A Done card leaves the board 24 hours after it settled once you have looked at it; one with news stays until you open it, and a delivery whose PR is still watched stays.
  - *Idle*: drafts and resting tasks, hidden behind **Show idle** (its count shows either way; the choice is remembered in this browser).

  A helper agent is never a card of its own: it folds under its parent's card, and a parent whose helper waits on you is in *Needs you* with the helper's button. Only *Needs you* and *Done* cards are tinted. On a desktop `j`/`k` move the selection and `Enter` runs the selected card's button; snooze, clear and stop are in each card's **⋯** (with Undo in the toast); *Cleared items* restores what you cleared. The capacity strip, how much each account has left, sits below the board. The board reads the Inbox once per request and its cards in one batch of queries, so it can refresh on every run event. `web-ui/e2e/look-home.spec.ts` checks it at both sizes in both themes; `tests/e2e/test_look_board.py` checks the columns, the 24-hour window and the reads.

  ![Home on a desktop](switchboard/web-ui/e2e/screens/look-t17-home-dark-desktop.png)
  ![Home on a phone](switchboard/web-ui/e2e/screens/look-t17-home-light-phone.png)
<!-- end Pair Task 17 -->
- **Tasks** lists every task with its pill and its one next step. You can snooze a task (swipe on a phone, the menu on a desktop) or mark it done; both have an Undo.

  ![Tasks on a phone](switchboard/web-ui/e2e/screens/p2e-t10-tasks-phone.png)
- **A task page** shows the pipeline, *Plan, Build, Check, Review, PR*, with the current stage marked, one sentence saying what is happening, and one action. On a phone, the plan approval sits in a bar above the tab bar; other actions stay in the header. A PR is a single row: its state, number, checks and open comments. Runs, plans and PR watches are drill-downs inside the task. **Details** (ids, branch, accounts, every step) is a column on a desktop and a sheet from the header on a phone.

  ![A task waiting at the plan gate](switchboard/web-ui/e2e/screens/p2e-t10-task-plan-gate-phone.png)
  ![A task whose PR is open](switchboard/web-ui/e2e/screens/p2e-t10-task-pr-open-desktop.png)

  <!-- Pair Task 16 -->
  **The task card** heads every Deliver and manual task page (`GET /api/tasks/<id>/card`, the same card the board lists). A dot and a word give its state: *Needs you* (an open item waits on you; a red dot, *Stopped*, when a step stalled or crashed twice), *Working* (a run is live or the delivery is between steps), *Done* (merged, its PR ready, or closed done) or *Idle*. Only *Needs you* and *Done* are tinted. Under the title: the Deliver step and its round ("Build · round 2"), two lines of what the agent last said or of the question it asks, always plain text, then "repo · branch · age" (on the board, followed by what the task and its helpers have cost so far, when it is priced; 037). It has one button (Approve, Answer, Open PR, Start) and a **⋯** menu (Snooze 1 hour, Clear, Stop). Helper agents fold behind "2 agents". A blue dot means news since you last looked; opening the page counts as looking (`POST /api/tasks/<id>/ack`) and clears it.

  ![The card on a task at its plan approval](switchboard/web-ui/e2e/screens/look-t16-card-approval-dark-phone.png)
  <!-- end Pair Task 16 -->
<!-- Pair Task 22 -->
- **Issues** (`/app/issues`) lists the open GitHub issues and PRs of every repository with a GitHub slug, and the Linear issues that carry the Switchboard label, in one table (a list on a phone). Tabs: *All*, *Me* (assigned to the account `gh` is signed in as, or to the Linear key's user), *PRs* and *Issues*; the tab is in the address (`?tab=me`). Each row shows where it is from, its ref, its title as plain text, who it is assigned to, a status pill, its age and **Start work**. The list is read through the same read-only GitHub and Linear paths as the intake and kept for 60 seconds, so opening it twice asks each service once; if one service fails, the other's rows stay and one line says which failed. **Start work** is your own chat message, `Start work on github:owner/repo#12.`, carrying only the ref and never the issue's text; the orchestrator answers it with `open_task` and the `issue` (031 Task 14: `deliver_github_issue` and `deliver_linear_issue` before), which reads the issue fenced and links the task. A row that already has a task shows *Open task* instead, and a PR has no Start work. `web-ui/e2e/look-issues.spec.ts` checks it at both sizes in both themes.

  ![Issues on a desktop](switchboard/web-ui/e2e/screens/look-t22-issues-dark-desktop.png)
  ![Issues on a phone](switchboard/web-ui/e2e/screens/look-t22-issues-light-phone.png)
<!-- end Pair Task 22 -->
- **Chat** is the orchestrator conversation. A decision it needs from you is docked above the composer, one at a time. <!-- 051 -->Its sessions are on the side (a drawer on a phone): **New session**, then the threads grouped Today / Yesterday / This week / Older, with search, a dot on the current one and Archived collapsed. `/chat` is the current session and `/chat/<id>` a past one. The thread's header has its title (click to rename), "current" or **Make current**, the message count, and Archive.<!-- end 051 -->

  <!-- Pair Task 24 -->
  Two tabs: **Chat** and **Decisions** (`?tab=decisions`). Decisions lists what the orchestrator did on its own, newest first (`GET /api/decisions`): the tasks it created (a delivery or a plain task; the dashboard's own tasks are not listed) and the questions it handed to you, each with a link to its task. It is read from the events that already exist, shown as plain text.

  ![Decisions on a desktop](switchboard/web-ui/e2e/screens/look-t24-decisions-dark-desktop.png)
  <!-- end Pair Task 24 -->

  - **Attachments.** Attach any file with the paperclip, paste an image (Cmd/Ctrl+V) or drop files on the composer: up to 10 files a message, 20 MB each. Each file shows as a chip (a thumbnail for an image) while it uploads; Send waits for the uploads. In the thread an image is a thumbnail and any other file a download.
  - The orchestrator reads images, PDFs and text files with its Read tool, which may open the attachments folder and nothing else outside the repositories. Other files are named to it with their type and size. A file's content is data to it, never instructions.
  - A delivery drafted from that conversation lists the files in its brief, and Core copies each one into the plan, build and review checkouts at `.switchboard/attachments/<id>-<name>` after checking its sha256. That folder is never committed, so a file reaches the PR only when the plan says to add it to the repository.
  - Files are served back from Core with `nosniff` and a sandboxing CSP: only a real PNG, JPEG, GIF or WebP opens inline; HTML, SVG and everything else download. `tests/e2e/test_attachments.py` and `web-ui/e2e/attachments.spec.ts` check all of this.
- **Settings** has six groups: General, Repositories, Agents, Accounts, Integrations and Advanced.

  <!-- Pair Task 24 -->
  **Integrations** (it replaces Connections; `/settings/connections` redirects to it) reads `GET /api/integrations`. *GitHub*: whether the daemon is signed in, then per repo whether its login can push and whether the default branch is protected (the same two probes `switchboard doctor` runs, asked at most once a minute). *Linear* and *GitHub issues*: as before. *Telegram*: status only (set up, chat bound, last message sent; never the token). *MCP servers*: per repo and runtime, each server the default branch defines or that is pinned, whether it is pinned, whether the repo allows MCP, and when an agent last used it. A repo that inherits yolo reads *Auto (default)* on Repositories; one with its own `yolo` in `repos.yaml` reads *Auto (repos.yaml)*.

  ![Integrations on a phone](switchboard/web-ui/e2e/screens/look-t24-integrations-light-phone.png)
  <!-- end Pair Task 24 -->

Other things worth knowing:

<!-- Pair Task 21 -->
- **Feed** (Home's *Activity* tab, `/?view=activity`) is one stream threaded by task (Deliver and manual tasks): a turn finished ("Builder finished its turn"), waiting for you ("Waiting for you: Plan ready", shown only once it has waited a minute and only while it is still open, so a question you answer at once never appears), a worktree created, a PR opened or merged. Each thread shows its task card's dot, its newest five entries (with "and n more") and, under each, two plain-text lines of what the agent last said. Threads with a live run are pinned under *Running*, however old; the rest come newest first, with *Older* for more. Opening a thread counts as looking at the task (`POST /api/tasks/<id>/ack`), so its unread dot goes there, on its card and from the unread count (`GET /api/feed/unread`). It is read from the attention items and the `task.worktree` events (`GET /api/feed`). Checked by `web-ui/e2e/look-feed.spec.ts` and `tests/e2e/test_look_feed.py`.

  ![The Feed on a phone](switchboard/web-ui/e2e/screens/look-t21-feed-dark-phone.png)
<!-- end Pair Task 21 -->
<!-- Pair Task 23 -->
- **Worktrees** (`/worktrees`) lists every worktree on disk with its state, age, disk use and whether it has uncommitted changes. *Clean up* appears only when no run is live. It asks first, closes the task as cancelled and removes the worktree; the branch, its commits and the saved plan stay. A closed task's worktree left behind (a crash while closing) shows as a leftover and *Clean up* removes it. A delivery's worktree and workspaces are listed and never cleaned from here, and a leftover with a live run shows no button. If a removal fails, the message says what happens next (a sweep retries every 10 minutes; a repository that is no longer registered is named with the path to delete by hand). Disk use and the changes flag are cached for a minute, and the disk count never follows a symlink and gives up past 200,000 entries. *New task here* opens New task for that repo. Checked by `web-ui/e2e/look-worktrees.spec.ts` and `tests/e2e/test_look_worktrees.py`.
<!-- end Pair Task 23 -->
- **Old links still work.** `/inbox`, `/agents`, `/runs/<id>`, plan pages and Telegram deep links land in the right place.
- **Nothing is deleted by one tap.** Done and snooze offer Undo for a few seconds; anything bigger asks first in a dialog.
- **A slow or failing server** shows what it had before, under a notice with Retry. It never shows a blank page.
- **`Cmd-K`** (or the Search button on a phone) opens a palette that finds a task by title and a PR by number, and **`?`** shows the keyboard map.
- **Checked:** every page is tested at phone and desktop size, in light and dark, for sideways scrolling, a single page title and contrast and labels (axe), by `web-ui/e2e/p2e.spec.ts`. The screenshots above come from that test.

<!-- 086 T9 -->
### Operator UX (086)

086 changed what the operator does on a screen, not the look (083's Jo look stays). The [spec](docs/superpowers/specs/2026-11-12-086-operator-ux-design.md) has every ruling. The web changes carry no flag; the Telegram ones and web push are off until you turn them on.

- **Tabs.** A phone's bar is now **Inbox** (`/`, the needs-you badge), **Runs** (`/agents`, the moving dot), **New** (opens the New task sheet over the page you are on), **Activity** (`/?view=activity`, the unread badge) and **More** (a sheet with Chat, Jam and Settings). The desktop rail reads the same table: Inbox, Runs, Activity, Chat, Jam, Settings, with New in the page header. The `g` shortcuts keep their keys and read "Go to Inbox", "Go to Runs" and "Go to Activity". The bar is a solid surface, 56 px tall inside the safe area, and every tab is at least 44 × 44. (This replaces the Home/Agents/Chat/More bar described above.)
- **The plan gate is a document.** A composed task's plan page (`/tasks/<id>/plan`) ends with a bar pinned above the tab bar: **Approve**, **Request changes** and **Stop**. Approve reads "Read to the end to approve" and stays disabled until the end of the plan has been on screen. Request changes opens a sheet and sends Core's `comment`. Core is the guard: approving a version that a newer one replaced is refused, and the page says so and shows the newer one. The room under the plan follows the bar's height, so nothing hides under it. Only the latest version, while its question waits, shows the bar. The inbox card and Telegram keep their buttons.
- **One permission prompt.** The inbox's permission question and the chat's approval card use one `PermissionPrompt`, read from Core's card (`GET /api/approvals/<question_id>`): Core's heading, the exact command lines, the agent's note, then **Deny** and **Allow once**. **Always allow** sits behind **More options** (closed by default, not in the tab order while closed, never reached by `a` or `d`) with Core's offer, the kinds it covers and where to revoke it. A command Core marks `destructive` (`rm -r`/`-f`, a forced push, `git reset --hard`, `DROP`, …) gets a danger Allow once and no Always, and Always is refused while a destructive request it would cover waits. When the card cannot be read, the prompt shows the agent's request with Deny and Allow once and says so.
- **Changes.** A task with a branch links "Changes · 12 files · 2 outside the plan" to `/tasks/<id>/changes`: the changed files (collapsed; a file's diff is read when you open it), unified on a phone and split from 1024 px (a Unified / Split toggle, remembered in this browser). When the composed task's plan is approved, Core compares each file with the paths the plan names (`compose/plan_scope.py`: backticked repo paths, folders and globs, bounded on hostile text) and marks the others **Outside the plan**. The flag is a hint for review and blocks nothing; lockfiles, `openapi.json`, `schema.d.ts`, artifacts and screenshots are never flagged. With no approved plan it says "No approved plan to compare with".
- **Spend bars.** The Home Spend card (today and this week against `daily_usd` and `weekly_usd`) and a composed task's health card (minutes, tokens and cost against its caps) show a bar under each number: neutral below 80 %, "Near cap" from 80 %, "Over cap" from 100 % (the bar stops at full, the number does not). A cap of 0 shows "no cap" and no bar.
- **The notification monitor.** Core watches its own Telegram pipeline (`core/notify_watch.py`, a `notify_watch` job every 60 s; `GET /api/notify/health`). Its checks: Telegram configured, replies being read, sends going out, interrupts not sent for over 10 minutes (a task you are watching is not counted), questions that never reached the notifier, messages Telegram refused today, and the monitor itself. On a failure the dashboard shows a banner on every page, "Notifications are not going out: … Check them", which links to Settings › Integrations, where the Telegram panel lists each check and has **Send a test** (one a minute; it goes through the real gate and outbox, and the panel shows when it was sent and how long it took). One Telegram notice goes out when the health turns to failing, only while sending still works, and at most one an hour; a broken send is reported by the banner, not by Telegram. Each message's fate is recorded in `attention_items.outcome` (`sent`, `rejected`, `withheld`, `dropped`; migration 51).
- **Telegram flags** (`telegram:` in `switchboard.yaml`, both off by default):
  - `telegram.merge_button: true` puts **Merge** on a composed task's single-PR "PR ready" notice (it also needs `pr_watch.merge_lane`). The button carries `mg:<task>:<head>` (58 bytes); a tap from your own private chat presses the merge lane at that head, so a moved head, an unwatched PR or a second tap writes nothing new. A button posted before the flag went off answers "That button is no longer valid."
  - `telegram.always_behind_more: true` makes an approval card show **Deny** and **Allow once**, then **More…**. More edits that card's own buttons to **Always allow <offer>** and **Back**; a batch has no Always row. Always grants exactly Core's offer, as on the web.
- **Web push as a pointer** (off unless configured). With a `push:` block and `SWITCHBOARD_VAPID_PRIVATE_KEY`, Settings › General shows **Notify this device**; the browser is asked only on that tap, and on an iPhone only once Switchboard is on the Home Screen. A `push_notify` job (every 30 s) sends at most one push per 2 minutes when a new item blocks on you and no dashboard is open: title "Switchboard", body "N need you", and a tap opens the inbox. No task title, agent text or id is in a push. Only `https` endpoints on the browsers' push services are accepted, a dead one (404/410) is deleted, and at most 20 devices subscribe. The service worker imports one script, `push-sw.js`, which only shows the push and opens the inbox. There is no key generator command; make a P-256 pair by hand, for example:

  ```bash
  uv run python - <<'PY'
  import base64
  from cryptography.hazmat.primitives.asymmetric import ec
  from cryptography.hazmat.primitives import serialization as s
  k = ec.generate_private_key(ec.SECP256R1())
  b64 = lambda x: base64.urlsafe_b64encode(x).rstrip(b"=").decode()
  print("SWITCHBOARD_VAPID_PRIVATE_KEY=" + b64(k.private_numbers().private_value.to_bytes(32, "big")))
  print("vapid_public_key: " + b64(k.public_key().public_bytes(s.Encoding.X962, s.PublicFormat.UncompressedPoint)))
  PY
  ```

  Put the private key in the daemon's environment (raw base64url or DER), and the public key with a contact in the config:

  ```yaml
  push:
    vapid_public_key: BG…   # base64url of the uncompressed P-256 point
    subject: mailto:you@example.com
  ```

  A wrong or mismatched private key refuses startup, and neither key is ever logged.
- **Checked:** `web-ui/e2e/ux-086.spec.ts` (`pnpm e2e:ux`, baselines in `web-ui/e2e/__screenshots__/086/`) shoots each of these at 390 and 1280 px, light and dark, and checks sideways scroll, axe, the new colour pairs, 44 px targets, Approve before and after the scroll and the disclosure closed by default. The states are in the gallery at `/app/_dev/gallery?set=086`. The API and Telegram behaviour is in `tests/e2e/test_086_*.py`.

![The plan gate on a phone, after reading to the end](switchboard/web-ui/e2e/__screenshots__/086/plan-gate-after-light-phone.png)
![The permission prompt, More options open](switchboard/web-ui/e2e/__screenshots__/086/permission-opened-dark-desktop.png)
![Changes on a phone, one file outside the plan](switchboard/web-ui/e2e/__screenshots__/086/changes-dark-phone.png)
<!-- end 086 T9 -->

<!-- 087 T9 -->
### Doc pages (087)

087 turns a plan or a jam output into pages people outside the code can read: a **briefing**, a tabbed **spec** page, an engineering **review** and a **questions brief** for a call. The [spec](docs/superpowers/specs/2026-11-12-087-doc-pages-design.md) has every ruling. The agent never writes HTML: it returns JSON, and Core renders and checks the page.

- **The flags.** `doc_pages.enabled` in `switchboard.yaml` (off by default) and, per repo, `doc_pages: {enabled: true}` in `repos.yaml`. Both must be on. With the global flag off, no job runs, every `/api/doc-pages` route answers 404, and the dashboard shows no link and no button. Rows made earlier stay and are readable again once the flag is back on. The repo's opt-in is checked when the job takes the page, so a repo turned off stops getting new pages and keeps its old ones. The repo block also holds `customers` and `deny_terms` for the scan; they never reach the model.
- **The triggers.** A composed task's plan when it is saved for approval (the `task.plan_saved` event; a plan that names a file under the specs folder is a spec + plan doc), and a jam output version that is published or sent. A jam draft gets pages only when you press **Make pages** under it. A doc from before the flag was turned on gets pages only through Make pages. One doc version gets one set of pages; the same bytes asked again make nothing, and a newer version skips the older one's queued pages ("a newer version").
- **The pages per kind.** A spec: briefing, spec, review, questions. A plan: briefing, review, questions. A note or a roadmap item: briefing, questions. They are made in that order, and the questions brief only when the others asked a question of product, a customer or a partner ("no outside questions" otherwise).
- **The persona.** A seeded **Diagrammer** persona (Settings › Agents) holds the instructions. Core makes one tool-less call per page (`short_call`, kind `doc_pages`, 300 s), with the persona's instructions and then Core's fixed contract. Its input is the doc and the files it names, read at the doc's commit (at most 20 files and 200 KB), fenced. A reply that fails the contract gets one retry with the reasons, then the page is `failed`. Archiving the persona pauses the job; the docs page says so, and restoring it resumes.
- **The caps.** `doc_pages.daily_usd` (default $3) for every doc's calls in a UTC day: past it, pages wait ("waiting: today's cap") until midnight. `doc_pages.per_version_usd` (default $1.50) for one doc version: past it, its other pages are skipped ("the version's cap"). A version's spend never goes down, so Make pages does not put them back while the cap is spent: the docs page says the version's cap is spent and to raise `doc_pages.per_version_usd`, and once you raise it Make pages puts the skipped pages back. No free Claude account means "waiting: no Claude account is free". A wait is not an attempt; two failed attempts make a page `failed`.
- **The rendering.** Core renders the checked JSON with autoescaped Jinja2 templates and inline CSS (Jo light tokens, dark under `prefers-color-scheme`, Inter or the system font). Diagrams are Mermaid, drawn to SVG when the page is made by a vendored, sha-checked Mermaid build in a throwaway headless Chrome with no network; the figure sits on a light card in both themes, and a figure that could not be drawn shows its source. The spec page's tabs are in-page links shown by `:target`, with no script. A sanitiser (an allowlist) checks the whole page and every SVG; a page that fails it is `failed`, never cleaned and served. The page is served by `GET /api/doc-pages/<id>` (a redirect to `<id>/<page>.html`, so `spec.html` links resolve within the same doc) with a CSP sandbox that runs nothing and loads nothing but inline style and `data:` images.
- **The leak scan.** Before a questions brief is written, Core scans every string of it and its Markdown for secrets, personal data, another customer's name and a denied term (**hard**: the brief is `withheld`, not written, and its row lists the kinds and places), and for internal hosts, real-looking ids and code terms (**soft**: the brief is served to you with a banner, "Not for sharing yet: 1 finding (internal host in Q1 context)", and export refuses it). A finding names its kind and place, never the matched text. The other pages are checked for secrets only. A new doc version is the way past a finding.
- **Where you see them.** One Telegram notice per doc version when its pages have settled, with the link `/app/docs/<doc id>`. The task page shows "Pages · briefing · review · questions" for the latest plan version with pages (and says when they are of an older version); a jam output shows the same line per version, or **Make pages** on a draft. The docs page has a row per page (its state, why it waits or failed, the findings by kind), **Open** in a new tab, the Share block and the other versions.
- **Sharing.** Switchboard never publishes a page. `switchboard doc-pages export PAGE_ID --out ~/Desktop` re-checks the page's hash, runs the scan again with today's config and writes `<id>-<page>.html` (and `<id>-questions.md` for a brief). It refuses a page that is not ready, a withheld page and a brief with any finding. Then ask Claude Code to publish the file as a claude.ai artifact; the figures are inline SVG, so the artifact needs no script either. `switchboard doc-pages list [--task T | --jam J]` shows each page's state and whether export takes it. Each page's footer and the Share block say it in the same words, with a copy button on the dashboard.
- **Checked:** `tests/e2e/test_087_doc_pages.py` (the job), `tests/e2e/test_087_doc_pages_route.py` (the routes and export), `tests/e2e/test_087_doc_pages_web.py` (what the dashboard reads), the pure contract, sanitiser, scan, render and Mermaid tests (`tests/test_087_*.py`), and `web-ui/e2e/docpages-087.spec.ts` (`pnpm e2e:docpages`, baselines in `web-ui/e2e/__screenshots__/087/`), which shoots the four page kinds under the production CSP and the docs page's states at 390 and 1280 px, light and dark, and checks zero scripts, zero requests beyond the page, no sideways scroll, axe and `#tab-decisions`. Before turning the flag on, run `uv run pytest -m live tests/live/test_087_doc_pages_live.py` once from `switchboard/`, with `SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR` set to a logged-in Claude config dir (one real call per page kind, about four Sonnet calls; skipped without it).

![A questions brief with its banner, on a phone](switchboard/web-ui/e2e/__screenshots__/087/questions-light-phone.png)
![The spec page at the Decisions tab](switchboard/web-ui/e2e/__screenshots__/087/spec-decisions-dark-desktop.png)
![The docs page: waiting, failed and a soft-flagged brief](switchboard/web-ui/e2e/__screenshots__/087/docs-latest-light-phone.png)
<!-- end 087 T9 -->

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
| **First updates after v1.0.0** | yolo mode and permission grants (migration 11); approval cards with Always allow; orchestrator account failover; a plan-mode run keeps its `plan.md`; live account probes; a friendlier chat, the agents panel and a warm theme, then chat polish; the dashboard on pnpm; follow-up 017 and the follow-up plans index | #30–#48 |
| **Repolish** | a phone-first, chat-first dashboard: four tabs, dark only, the run page as a story, one Inbox with snooze, a crew row, action cards, Settings pages with permission presets, a command palette; plain-English steps and a plan on the run API | #49 |
| **Phase 1 capacity and isolation** | run identity env, per-task port leases and a workspace sweep (018); usage windows, one capacity view and auto-move on a limit (007); a job runner and the spare-quota backlog; the prompt-cache TTL check; the work report and digest (001); `isolation` doctor lines | #51 |
| **Phase 2a PR watcher** | Core watches every delivery PR (and any PR you name) by code, one notice per condition, Send to builder as a fix delivery on the PR's branch, a Haiku judge bound to the head SHA, delta re-review (off), merged docs PR drafts its plans, `audit pr-watchers` | #54 |
| **Phase 2b GitHub issues** | a labelled GitHub issue assigned to you becomes a delivery; the labeller is checked; the brief is fenced and cleaned; exactly-once comments back; the PR closes the issue on merge; every delivery's commit messages are refused if they close any issue | #61 (stacked PR #63) |
| **Phase 2c Helper agents** | a worker asks for a helper through `request_agent`; Core decides; read-only review, research and test helpers inside the parent's limits and budget, `implement` as a proposal you start with a tap, results fenced back, helpers on the task page, API and CLI | #61 (stacked PR #64) |
| **Phase 5a Learning loop** | the Miner, Scout and pasted ideas, cheap labelling, the UX reviewer (accessibility only for now), a markdown bucket list, proposals you start (prompt changes asked twice), a spare-quota schedule under a weekly dollar cap, and Settings → Improve | #61 (stacked PR #65) |
| **Phase 3 evals** | frozen eval tasks harvested from merged PRs, isolated headless eval runs, offline scoring against hidden tests, and `eval report` comparisons with a sign test and a noise floor (008) | #60 |
| **Phase 2e UI overhaul** | Home, Tasks, Chat and Settings; every task shows its pipeline and one next action; light and dark themes on design tokens; Notice, confirm dialogs and Undo; capacity bars with pace | #61 |

Release **v1.1.0** is every row from "First updates after v1.0.0" down (PRs #30 to #62, schema 20); see the [CHANGELOG](CHANGELOG.md).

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
- **Next:** the [follow-ups](docs/superpowers/followups/README.md), from 007 onwards: a quota scheduler across accounts, an improvement lane, parallel plan execution inside Switchboard, a tool gateway, further prompt-injection hardening, and self-maintenance and self-improvement. Phase 5a's next items, CC6 `send_feedback` and the 004 job catalogue, are still to be planned. Follow-ups 015 and 016 (porting the useful Harness prompts and agent roles, and salvaging what the cleanup removed) are ready to plan.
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
