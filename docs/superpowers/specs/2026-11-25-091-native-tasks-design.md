# 091 · Native tasks: a task is the operator's own session, run unattended

**Status:** spec for review. Direction set in session 2026-11-25; two choices were the
operator's (§11, D1 and D2), the rest are defaults recorded in §11 for him to change.
**Effort:** L (one new lane, one wake path, three orchestrator changes; nothing removed
in this round).

## 1. The request

The operator, 2026-11-25:

> I want to fix and change how this thing behaves entirely. How I work per agent and task:
> I give a definition, I give the task and describe it. After jamming I run superpowers
> brainstorming and write up a plan, then publish the plan and send it for review. Once it
> gets its review it should be able to pick it up, fix, or start a new branch and do
> development. […] I can do all of it through the orchestrator and jamming, where I get
> my final prompt and idea to send to the orchestrator, either to create a Linear ticket
> or to send a Linear ticket down to an agent. The agent should be able to run and produce
> work without me interacting unless it needs my attention, similar to how the crew
> protocol works. […] I think we put too many guardrails there, where we should use the
> Claude directory from the original repo, for example `Repos/jo-solutions/jo-loans`.

And: "go through my sessions and understand how I work; that is how the orchestrator
should work with each session/task."

## 2. How the operator works today (from his sessions, Nov 17–25)

Read from about ten of his Claude Code sessions on jo-loans, platform and the reviewer
agent.

1. **One long-lived session per topic.** He resumes it by name or id. It survives
   compaction and runs overnight.
2. **It starts from a pointer:** "get familiar with X", or a PR, Linear, Notion or Slack
   link, or a pasted call transcript. The agent explores with subagents.
3. **Jam:** short corrections, domain facts, screenshots, pasted threads.
4. **Design:** brainstorming, engineering articles published as artifacts, then spec and
   plan as a docs-only PR.
5. **Review:** PR links with a one-line description go to named people on Slack, and the
   agent reviewer posts on the PR. Results come back as "Approved: #… / Comment, no
   blockers: #…".
6. **After review:** "fix these comments and prepare for merge", or "put this into build,
   it has been approved". Then a worktree, executing-plans, TDD, parallel subagents per
   PR, stacked or draft PRs, and the repo's `.claude/protocols/delivery-gates.md`.
7. **Attention:** the agent stops only for an owner decision, asked as a question with a
   recommendation. He answers in a few words. Otherwise he asks "eta", "give me PR
   links", "what's approved but not merged".
8. **The repo's own `.claude` and his user-level plugins do the steering.**

Steps 5 to 7 are the manual part: he carries review results back into the session, asks
for status, and relays messages. Those are what Switchboard should take over.

## 3. What Switchboard does today, and where it differs

| Area | Today | Source |
|---|---|---|
| Repo setup | A task run loads nothing from the checkout (`setting_sources=[]`). CLAUDE.md and up to 20 rules reach the agent as fenced data that "never overrides Switchboard". Skills, commands, hooks and settings are ignored. | `runtimes/repo_context.py`, `workflow/repo_instructions.py` |
| User setup | Runs use `~/switchboard-accounts/<account>`, whose `skills/` and `plugins/` are empty real directories. Superpowers comes from `~/switchboard-plugins`, copied without its hooks. | `runtimes/claude.py:885` |
| jo-loans `.claude` | Gitignored, so a worktree does not contain it: 7 skills, 10 commands, 15 rules, hooks, `protocols/delivery-gates.md`, 4 templates. | jo-loans `.gitignore:105` |
| Publishing | An agent's `git push` and `gh pr create` are denied; Core publishes. No off-switch outside the crew lane. | `runtimes/policy.py:969-990` |
| Plan | A committed file, approved through a Telegram or dashboard question (jo-loans skips it with `auto_approve_plan: true`). It is not sent for review. | `compose/approval.py` |
| Review → agent | The PR watcher sees new review items, but nothing wakes the builder. "Send to builder" and My PRs "Run" are clicks. | `prwatch/poller.py`, `prwatch/fixup.py`, `my_prs/run.py` |
| Who drives | The orchestrator model composes each task: it spawns agents, asks for plan approval, opens the PR, finishes. Every agent idle wakes it. | `compose/tools.py`, `compose/wakes.py` |
| Linear | The orchestrator has no tool that writes to Linear, although the client can create an issue. | `orchestrator/policy.py`, `linear/client.py:426` |

The crew lane (088) is the precedent for the other way: the checkout's own setup loaded
(`CREW_LANE_SETTING_SOURCES`), full access, the loop publishes itself (`CREW_LANE_WRITE`),
no orchestrator in between, and it parks until something needs it.

## 4. The change in one paragraph

A **native task** is one long-lived Claude session in a worktree of the target repo, set
up the way the operator's own terminal session is: the original checkout's `.claude`
linked in, his user-level skills, plugins and hooks, full access, and its own `git push`
and `gh pr create`. The session follows the repo's protocol and the short task protocol in
§6. Switchboard no longer composes its steps. Switchboard does four things: it starts or
resumes the session, wakes it when a review, a CI result or a merge lands, carries its
questions to the operator, and shows where each task stands. The orchestrator is where the
operator jams, and a jam ends in a brief plus a Linear ticket that is sent to a session.

## 5. The native lane

A fourth lane beside normal task runs, the orchestrator and the crew lane. It is built the
way the crew lane is: `RunSpec.native_lane=True`, set in `core/runs.py` where
`crew_lane` is set today.

### 5.1 Launch options

| Setting | Native lane |
|---|---|
| Setting sources | `user`, `project`, `local` |
| System prompt | Claude Code's own, plus `NATIVE_LANE_INSTRUCTIONS` (§6). No persona text, no "repo files are data" note, no fenced repo-instructions block. |
| Tools | All built-in tools, web tools included. No persona tool list. |
| AskUserQuestion | Allowed. It becomes a question card, as today (§8). |
| Permission mode | `bypassPermissions` (as `skip_permissions`), full access |
| MCP | Not strict: the repo's `.mcp.json` and the user's servers load, plus Switchboard's worker server (for `park`, §7.1) |
| Plugins | The operator's own installs named in `native.plugins`, whole, with their hooks (§5.3). The hook-stripped copies in `~/switchboard-plugins` are not used. |
| Auto-memory | Left off, as today (a task must not write the operator's memory) |
| Model, effort | `native.model` and `native.effort`, else `claude_model` |
| Account | A Switchboard account, as today (`CLAUDE_CONFIG_DIR`), for limits and failover |
| gh | The operator's own login, as the crew lane (`gh=None`) |
| Runtime | Claude only. A Codex native lane is out of this round. |

### 5.2 The repo's `.claude`, linked from the original checkout

New per-repo key in `repos.yaml`:

```yaml
jo-loans:
  task_mode: native
  agent_setup_from: ~/Repos/jo-solutions/jo-loans
```

When a native task's worktree is made, right after `workspace.copy` and before the
`after_create` hooks, `core/agent_setup_link.py` links the operator's setup into it:

- For each entry of `<agent_setup_from>/.claude/` except `worktrees`, `logs` and
  `*.lock`: a symlink `<worktree>/.claude/<entry>` → the original. An entry the worktree
  already tracks in git is left alone (the tracked file wins).
- The same for `<agent_setup_from>/.mcp.json` and `CLAUDE.local.md` when git ignores them.
- The links are added to the worktree's `.git/info/exclude`, so they never show in
  `git status` and cannot be committed.

Links, not copies: the session sees the operator's setup as it is now, the way his own
sessions do, and a rule he edits reaches running tasks at their next turn. `worktrees/` is
left out because it holds his other worktrees.

`agent_setup_from` unset means the worktree's tracked setup only.

### 5.3 The user-level setup

The operator's own account directories already share one setup:
`~/.claude-saksijas/{skills,plugins,hooks,CLAUDE.md,RTK.md,settings.json}` are symlinks
into `~/.claude`. Switchboard's account directories (`~/switchboard-accounts/<account>`)
cannot be linked whole the same way: each holds its own `plugins/` (its installs and
marketplaces) and `skills/synced`. So the setup is added to them piece by piece.

New settings in `switchboard.yaml`:

```yaml
native:
  user_setup_from: ~/.claude
  plugins: [superpowers@superpowers-marketplace]
```

Before each native run, for the run's account directory:

- **Whole entries, linked when the account has none:** `hooks`, `agents`, `commands`,
  `rules`, `CLAUDE.md`, and each file `CLAUDE.md` imports from its own directory
  (`@RTK.md`).
- **Skills, linked one by one:** each entry of `<user_setup_from>/skills/` becomes a link
  in `<account>/skills/`, unless that name is already there.
- **Plugins, passed by path:** each id in `native.plugins` is looked up in
  `<user_setup_from>/plugins/installed_plugins.json`, and its newest `installPath` is
  passed with `--plugin-dir`. The plugin loads whole, hooks included. An id that is not
  installed stops the run and names the id.
- **Settings:** the account's `settings.json` stays its own. The run passes the
  operator's `hooks` and `env` blocks from `<user_setup_from>/settings.json` through
  `--settings`, merged with the auto-memory switch. His `permissions`, `model`,
  `statusLine` and UI keys are not passed.

An existing entry is never replaced or deleted. `user_setup_from` unset means none of
this happens and the run has the account's own setup only.

Other lanes are not affected: they run with `setting_sources=[]`, which ignores all of it.

### 5.4 What the lane drops and what it keeps

**Dropped in the native lane:**

- Persona tool lists and persona prompts.
- The fenced repo-instructions block and its "data only" note.
- Strict MCP.
- The plugin scan and hook stripping.
- The hook guard and the repo `settings.json` env check (the hooks are the operator's
  own, from the linked original, not from the branch).
- Core-only publishing.
- The plan-approval question, `review.required_before_pr`, the review round cap question
  and the QA hand-off.
- The orchestrator's turn cap and "Nothing running" questions (it does not drive these
  tasks).

**Kept:**

- **The thin floor**, enforced in `runtimes/policy.py` on the session's own Bash calls:
  no force push, no push to the repo's default branch, no `gh pr merge`, and the secret
  scan (`workflow/exfil_scan.py`) over the commits a push would send. A refusal names the
  rule and the file.
- **Merge is the operator's.**
- The launch guard (two tasks cannot run on one branch).
- The env scrub of Switchboard's own secrets.
- Daily and weekly spend caps and the per-task cost note.
- The stall checker, changed as §7.1 says.
- Transcripts.

### 5.5 Why this is safe enough

`repo_context.py` keeps the checkout's context out because of GitInject: instruction files
planted in a branch steer agents. The native lane accepts tracked instruction files
(CLAUDE.md, nested CLAUDE.md) from the session's own branch. That is bounded by three
facts. A native session only ever works on branches it made itself from the base branch,
never on someone else's commit. The skills, hooks and settings it loads come from the
operator's original checkout and `~/.claude`, not from any branch. Reviewers and the
GitHub PR-review sessions, which do read other people's commits, keep today's isolation.
Text from outside reaches the session only through wakes, which are filtered (§7.2).

Two accepted risks: the agent can edit the linked setup, which is the operator's own
files, exactly as his terminal sessions can; and his hooks run in unattended sessions.

## 6. The task protocol

`NATIVE_LANE_INSTRUCTIONS` is appended to the system prompt. It is short on purpose: the
repo's own setup carries the detail. Draft:

> You are the operator's own session for this task, run unattended by Switchboard. This
> checkout's agent setup and your user setup are your instructions; follow them as you
> would in the operator's terminal.
>
> 1. **Understand.** Read the brief, the Linear issue and everything they link. Explore.
> 2. **Design.** Use superpowers brainstorming, then writing-plans. The jam that produced
>    the brief was the conversation with the operator: do not wait for the approvals
>    those skills ask of a human partner. Where a choice has a repo convention or a safe
>    default, make it and record it under Decisions in the spec.
> 3. **Publish the plan.** Commit the spec and the plan on a docs-only branch, open a PR
>    with the repo's PR template, and request the reviewers the brief names. Then park.
> 4. **On a review:** address it, push, reply on the PR, and park again.
> 5. **On "plan approved":** start a new branch from the base branch and build the plan
>    (executing-plans or subagent-driven-development, TDD, the repo's gates). Open the
>    implementation PR or PRs, then park.
> 6. **Ask the operator** (AskUserQuestion, with your recommendation first) only for a
>    decision that is his: a change to what the brief asks for, security or data-loss
>    risk, an irreversible step, money, UI and wording taste.
> 7. **Park** (`park` tool) whenever you have nothing to do until a review, CI or a merge.
>    Say what you are waiting on. Never end a turn without parking or asking.
> 8. Never merge a PR, never force push, never push to the default branch.

A brief marked **direct** (the operator's existing plan waiver, `waive_plan`) skips steps
2 and 3: the session builds and opens the implementation PR.

## 7. Parking and wakes

### 7.1 Park

`park(reason, waiting_on)` is a tool on Switchboard's worker MCP server. `waiting_on` is a
list of PR URLs, or `operator`. It records the park on the task and returns; the session
then ends its turn. A parked task is not a stalled task: the stall checker skips it.

A session that goes idle without a park and without an open question gets one nudge
("You stopped without parking. Continue, or park and say what you wait on."). If it goes
idle again the same way, the task shows **Needs you: stopped without a reason**, with its
last message, and one Telegram notice goes out.

### 7.2 Wakes

Switchboard records each PR the session opens (from the allowed `gh pr create` call's
output) in `native_prs`, with a role: **plan** when the PR changes only files under the
repo's docs and plan folders, else **implementation**. Each one gets a PR watch, as
delivery PRs do today.

The PR watcher's pass already finds new review items, check results, merges and closes.
For a native task, each becomes a row in `native_wakes`:

| Event | Wake text given to the session |
|---|---|
| Review or comment by a person with write access, or a configured agent reviewer | "Review on <PR> by <login> (<state>): <link>" with the body |
| Approval of the **plan** PR by a person (not an agent reviewer), or its merge | "Plan approved by <login>. Start building." |
| CI failed on the head | "CI failed on <PR>: <failed checks>" |
| The PR conflicts with its base | "<PR> conflicts with <base>" |
| An implementation PR merged or closed | "<PR> merged" / "<PR> closed without merge" |
| A message from the operator (orchestrator `message_agent`, or the task page) | The message |

Rules:

- **One wake at a time.** Undelivered wakes for a task are joined into one message. A
  wake that arrives while the session is running waits until it goes idle.
- **Delivery** resumes the same session (`runtime.resume`, the session id the task
  keeps), so it has its whole history. Compaction is Claude Code's own.
- **Deduplication** by a key per event (`review:<gh id>`, `ci:<head7>`,
  `approved:<pr>`), unique per task.
- **Who can wake a session.** Review items count only from logins whose
  `author_association` is OWNER, MEMBER or COLLABORATOR, or that are listed in
  `native.agent_reviewers`. Anything else is shown on the task but does not wake it.
- **The session's own login never wakes it.** The session posts as the operator's gh
  login, so items by that login are its own replies (the PR watcher already skips
  them). The operator talks to a session through the orchestrator or the task page,
  not through a PR comment.
- **An agent reviewer's approval does not start the build** (D1). It is delivered as an
  ordinary review.
- **CI passing and an approval of an implementation PR do not wake the session.** They
  change the task's status to "Ready to merge" and send the existing "PR ready" notice.
- A task whose implementation PRs are all merged or closed is done: its last wake lets
  the session clean up, and the task closes when it parks with nothing to wait on.

### 7.3 Status

Derived from the PRs and the run state, read from the snapshot (a read never calls
GitHub):

`Designing` → `Plan in review` → `Building` → `In review` → `Ready to merge` → `Done`,
with `Fixing` while a wake is being handled and `Needs you` over any of them when a
question is open or the session stopped without a reason.

These are new `compose/why.py`-style labels on the existing task cards, with the task's
PR links. No new page in this round.

## 8. Attention

- **A question** is the session's own AskUserQuestion. It already becomes a question card
  with options and a text input, on the dashboard and Telegram, and the answer returns as
  the tool result. No deadline default is applied: a question the session chose to ask is
  an owner decision.
- **Stopped without a reason** (§7.1).
- **Notices, no answer needed:** plan PR opened, plan approved and build started,
  implementation PR opened, ready to merge. One Telegram line each, with the link.

Nothing else reaches the operator. In particular the orchestrator is not woken by a native
task's events.

## 9. The orchestrator

The orchestrator stays the one place the operator talks to. Three changes:

1. **`open_task` on a native repo admits a native task.** It makes the worktree, links
   the setup, and starts the session with the brief as its first prompt: the final prompt
   from the jam, the Linear issue, the reviewers, and `direct` when the plan was waived.
   No compose wake is queued. Every other way a task is admitted on a native repo
   (the Linear label intake, "From Linear", the dashboard form) goes the same way.
2. **A Linear tool, `create_issue(team, title, description)`**, on the operator's own
   message only, backed by `linear/client.py:create_issue`. A jam ends one of two ways:
   "create the ticket and send it" (`create_issue`, then `open_task(issue=…)`), or "send
   this ticket" (`open_task(issue=…)`, which exists).
3. **The prompt.** The chat prompt gains the jam's end: write the final prompt back to
   the operator, and on his word create or pick the ticket and open the task. It loses
   nothing: composed repos still use the compose rules.

For a native task the orchestrator keeps `message_agent`, `stop_agent`, `ask_operator`
and the read tools, so "eta", "give me PR links" and "what's approved but not merged" are
answered from the task and PR snapshot. `spawn_agent`, `request_plan_approval`,
`open_pr`, `finish` and `wait_for` refuse on a native task and say why.

### 9.1 Sending for review

- `repos.yaml` gains `reviewers: [<github login>, …]`, the default for the repo.
  `open_task(reviewers=[…])` replaces it for one task ("send it to Oleg").
- The brief names them, and the session requests them with `gh pr create --reviewer`.
- When a non-draft native PR is recorded, Switchboard sends each reviewer one Slack ping
  with the link and the PR title, through `my_prs/ping.py` (its "pinged recently" check
  stops a second one). No Slack token or no match for a login: no ping, one line on the
  task, no question.

## 10. Rollout, tests and what is left out

**Rollout.** `task_mode` is per repo and defaults to `composed`. jo-loans is switched
first. When native tasks have carried real tickets there for a week, the default flips,
and removing the composed machinery (the compose tools, the plan gate, the review
pipeline in Core) becomes its own follow-up, the way Deliver was retired.

**Tests** are E2E, in a new `NativeWorld` on the `ComposeWorld` base, with the fake Claude
runtime, fake GitHub, fake Linear and fake Slack. Each scenario writes
`tests/e2e/artifacts/native_*.e2e.json`:

1. **Launch.** A native task's run spec: setting sources, no fence, all tools,
   `--settings` carries the operator's hooks, the named plugins are passed by path; a
   composed repo's spec is unchanged.
2. **Setup links.** A gitignored `.claude` in the original checkout appears in the
   worktree as links, without `worktrees/`, and `git status` is clean. A tracked entry
   wins. The account directory gains the user-level links and keeps what it had; a
   plugin id that is not installed stops the run and names the id.
3. **Plan loop.** The session opens a docs-only PR and parks → status "Plan in review",
   one ping per reviewer. A "changes requested" review wakes it with the review text. An
   agent reviewer's approval is delivered but does not start the build. A person's
   approval wakes it with "Plan approved".
4. **Build loop.** The session opens an implementation PR and parks. CI failure wakes it.
   Approval and green CI give "Ready to merge" and no wake. Merge closes the task.
5. **Floor.** Force push, a push to the default branch, `gh pr merge` and a push carrying
   a planted secret are each refused with the rule named; an ordinary push is allowed and
   recorded.
6. **Stopping short.** Idle without park → one nudge → "Needs you". A parked task is not
   stalled.
7. **Wakes.** Two reviews while running arrive as one message; a repeated poll delivers
   nothing twice; a review from a login without write access does not wake.
8. **Orchestrator.** `create_issue` then `open_task` on a native repo starts a session
   with the brief; `spawn_agent` on that task refuses.

Then a **live proof** on jo-loans: one small real ticket, from jam to merged PR, with the
operator only answering questions and approving.

**Left out of this round:** a Codex native lane; deleting the composed flow; a new page
or card design; auto-merge; the crew-style `?` line on the Linear issue (the session can
still use the repo's Linear MCP server as his own sessions do); Switchboard's own Linear
write-back for native tasks (the task keeps its issue link, and the session updates the
ticket the way the repo's setup says); engineering articles as a
protocol step (the session uses the skill when the repo's setup or the brief asks).

## 11. Decisions

| # | Decision | Who |
|---|---|---|
| D1 | The session fixes plan-PR comments by itself and starts building when a person approves the plan PR. An agent reviewer's approval does not start the build. | Operator, 2026-11-25 |
| D2 | Reviewers are set at handoff (repo default, changeable in the jam). The session requests them on GitHub and Switchboard sends each one Slack ping. | Recommended default, not yet confirmed by the operator |
| D3 | The original checkout's `.claude` is linked into the worktree entry by entry, not copied; `worktrees/` is left out. | Default. Precedent: `workspace.copy` for untracked files; links so edits reach running tasks. |
| D4 | Switchboard's account directories get the operator's user-level setup from `~/.claude` entry by entry, his hooks included; plugins are named in `native.plugins` and passed by path. | Default. Precedent: `~/.claude-saksijas` links the same entries; the accounts' own `plugins/` and `skills/` are kept. |
| D5 | The session publishes itself with the operator's gh login. The thin floor stays: no force push, no default-branch push, no merge, secret scan on push. | Default. Precedent: the crew lane, and the floor Core already keeps on its own pushes. |
| D6 | Per-repo `task_mode`, jo-loans first, composed stays the default until a week of live use. | Default. Precedent: per-repo `yolo`, `full_access`; "prove before autonomy". |
| D7 | One session per task, resumed for every wake. | Default. It is how his own sessions run. |
| D8 | A question never times out to its recommended answer. | Default. The protocol already tells the session to decide what has a safe default. |
| D9 | Only people with write access and configured agent reviewers can wake a session. | Default, for the injection risk in §5.5. |
| D10 | Claude only. | Default: the request is about `.claude`. |
