# Pair mode and the attention gate: design

**Date:** 2026-10-19. **Status:** draft for operator review. **Scope changed 2026-10-19:** the Pair engine is dropped for design B (roadmap 031); see the last addendum, "Scope change (2026-10-19)". **Inputs:** [Orca review](../research/reports/2026-10-19-orca-review.md), [CAO review](../research/reports/2026-10-19-cao-review.md), [noise audit](../research/reports/2026-10-19-switchboard-noise-audit.md).

## 1. Why

The operator's words: "random messages that look like blockers", and "one agent that navigates multiple subscriptions and a couple of integrations and MCP servers".

The noise audit counted the last 7 days:
- 88 questions, about 70 of them noise;
- 83 Telegram posts.

The top sources are:
- Deliver's review-versus-checks dispute, asked 39 times;
- Improve findings that became full deliveries (24 questions);
- crash notices always answered "Retry" (10);
- permission cards for the agent's own scratch files (8);
- Ready items for PRs that had already merged.

Orca and CAO show the other model: agents work things out between themselves, and only a few events reach the human.

## 2. Decisions (operator, 2026-10-19)

| # | Decision |
|---|---|
| D1 | A new **Pair** mode. Deliver stays, chosen per task; Pair is the default. |
| D2 | **Two agents talk directly.** A Claude **author** and a Codex **reviewer** exchange messages through Core until both are satisfied, in two phases: **planning** (brainstorm, spec and plan) and **coding**. |
| D3 | **One operator gate, between the phases.** The plan lands as a draft docs PR, and the chat and Telegram bring the operator a summary and a one-tap Approve. Coding continues on the same branch after approval. |
| D4 | **Deadlock:** at most 5 review rounds per phase (configurable). After that, the chat brings the operator only the points still in dispute, each with both positions. The operator's answer goes back to the pair. Either agent may also escalate a question it can't settle. Otherwise neither agent ever asks the operator. |
| D5 | **The author pushes its own branch and opens the PR itself.** |
| D6 | **The reviewer** reads the worktree and may run read-only commands and the repo's tests. It never edits or pushes. |
| D7 | **Accounts:** the author uses the Claude account with the most headroom and moves between Claude accounts on limits without asking. The reviewer uses Codex (codex-a). |
| D8 | **The author's tools:** gh, Linear, WebSearch and WebFetch, and the repo's own pinned MCP servers. |
| D9 | **The chat (orchestrator)** starts Pair tasks in parallel, relays the gate and escalations, answers status questions itself, and can look things up (#74 tools plus Linear read). The operator can message either agent of any task. |
| D10 | **One attention gate** decides what reaches the operator, for the Inbox, Home and Telegram alike. Deliver's noise fixes are part of this project. |
| D11 | Pair is a **new workflow kind** in the existing engine. The Orca-style visual refresh ("Look") is the next spec. |

## 3. Pair: shape and flow

### 3.1 Start

**Sources.** A Pair task can come from:
- the chat (`create_pair_task`);
- the dashboard's New task (Pair is the default; Deliver is one tap away);
- Linear and GitHub issue intake, controlled per source by `pair.default_for_intake` (default true);
- the bucket list.

**Task record.** The task has `workflow: pair`. Its steps are `pair_plan`, `plan_gate`, `pair_code` and `published`.

**Workspace.** Core creates one worktree on `sb/<task-id>-<slug>` from the default branch, shared by both phases. The author writes in it. The reviewer gets a read-only view of the same worktree (the existing read-only checkout mechanism for reviewers).

### 3.2 The conversation channel

**Peer tools.** Core runs the conversation. Each agent has two tools on Switchboard's worker MCP server:
- `send_to_peer(text)` sends a message to the other agent.
- `verdict(kind, text)`:
  - for the reviewer, `kind` is `approve` or `changes`;
  - for the author, `kind` is `ready_for_review`, `agree` or `escalate`.

**Delivery.**
- Core delivers each peer message as the next user turn of the other agent's session, fenced as `peer_message_untrusted` with the sender's role. A session that is mid-turn gets it after the turn ends.
- Messages are capped: 20 KB each, and the whole conversation is kept on the task.
- The operator can read it on the task page and can post into it.

**Rounds.**
- A **round** is: the author says `ready_for_review`, then the reviewer gives a `verdict`.
- **Both happy** means the reviewer's `approve`, followed by the author's `agree`. The author may still push back once on an approval it disagrees with, which starts another round.
- `changes` sends the reviewer's text to the author, who revises and says `ready_for_review` again.

**Limits.**
- `pair.max_rounds`: default 5 per phase.
- **Round cap reached:** Core asks both agents for a short statement of their open points (one turn each) and escalates (§3.6).
- **A turn that ends with no tool call** gets one nudge from Core ("continue, or call verdict"). A second such turn escalates.

### 3.3 Phase 1: planning

**The author's brief:**
- Brainstorm the approach. Decide everything you can; note judgement calls under "Decisions".
- Write the spec and the plan into `<plan_docs_dir>/<date>-<slug>-design.md` and `-plan.md`. `plan_docs_dir` is the repo setting from #70.
- Commit them on the task branch, then `ready_for_review`.

**The reviewer's brief:** review the spec and the plan against the brief and the repo. Approve only when it would be happy for this plan to be built.

**When both are happy,** the author pushes the branch, which only carries docs at this point, and opens a **draft docs PR** titled `Plan: <title>`. The PR body holds the summary, the "Decisions" list and the review-round count.

### 3.4 The operator gate

The chat and Telegram send **one** interrupt: "Plan ready: <title> (<repo> #<n>) — <2-line summary>. [Approve] [Comment] [Open PR]".

| Choice | What happens |
|---|---|
| **Approve** | Coding starts. |
| **Comment** | The operator's text goes to the pair as a new planning round. The round limit resets once. |
| **Stop** | The task ends, and the docs PR stays as a draft. |

Approval is recorded with the plan PR's head SHA. A push to the plan files after approval and before coding starts invalidates it.

### 3.5 Phase 2: coding

**The author's brief:**
- Implement the approved plan on the same branch, committing as you go.
- Run the repo's validation commands, then `ready_for_review`.

**The reviewer:**
- reviews the diff against the approved plan;
- may run the tests;
- sends `changes` or `approve`.

**When both are happy,** the author:
1. pushes;
2. turns the PR from a docs-only draft into the change PR. It is the same PR: the title drops "Plan:", the description gains "What changed", "How we checked it", "Decisions" and "Review rounds: N";
3. marks the PR ready for review;
4. calls `done(pr_url)`.

**Core verifies `done`:**
- the PR exists;
- its head is the task branch;
- the head SHA equals the worktree's HEAD.

**When verification passes,** the result is an interrupt, "PR ready", and the PR watcher (2a) takes over CI, comments and merge. The task closes on merge.

**When verification fails,** Core tells the author what failed. The third failure stops the task, which is an interrupt.

### 3.6 Escalation

**Triggers:**
- the round cap is reached;
- a `verdict(escalate)`;
- a second turn that ends with no tool call.

**The item.** Core builds one escalation item:
- each open point is one plain sentence, with "Author says" and "Reviewer says" in at most 2 lines each;
- the full conversation sits behind "Details".

**How it reaches the operator:**
- the chat relays it (and can answer the operator's questions about it from the conversation);
- Telegram gets it as one interrupt.

**The answer** goes to both agents as an operator message, and the phase continues. A further cap in the same phase escalates again.

## 4. Tools and guards

### 4.1 The author (Claude), profile `pair_author`

**Tools:** Read, Edit, Write, Bash, Glob, Grep, WebSearch, WebFetch and TodoWrite. The MCP servers are:
- the repo's pinned MCP servers;
- Switchboard's worker server: `send_to_peer`, `verdict`, `done`, `request_agent` (2c helpers) and Linear read and comment.

**Network** (the Bash sandbox):
- the repo's `egress.hosts`;
- `github.com`, `api.github.com`, `uploads.github.com` and `codeload.github.com`;
- `api.linear.app`;
- the model hosts.

**Credentials:** git uses `gh auth git-credential` with the daemon's `gh_config_dir`, which is readable in author runs only.

### 4.2 The reviewer (Codex), profile `pair_reviewer`

- **Sandbox:** Codex's read-only sandbox over the worktree view, with no network.
- **Commands:** it may run the repo's validation commands and read-only commands. The existing reviewer allowlist is extended with the repo's `validation.commands`, run offline.
- **Tools:** `send_to_peer` and `verdict` only. It has no gh, no push, no web and no MCP.

### 4.3 Guards (policy hook, enforced in code)

**`git push`** is allowed only when all of these hold:
- the remote is `origin`;
- every destination is `refs/heads/sb/<task-id>-*`;
- there is no force (`-f`, `--force`, `--force-with-lease`, `+refspec`);
- there is no `--mirror`, `--all`, `--tags` or `--delete`.

**The scan before every push** is `exfil_scan.scan_candidate(base=merge-base(origin/<default>), head=HEAD)`:
- a secret-class finding denies the push and tells the author the file and line;
- other findings are recorded quietly.

**`gh`:**
- **Allowed:**
  - `pr create|edit|view|checks|comment|diff|list|ready`, where create, edit and ready apply only to its own branch;
  - `issue view|list|comment`;
  - `run view|list`;
  - `repo view`;
  - `api` GET, plus POST to `.../issues/<n>/comments`.
- **Denied:** everything else, including `pr merge` and `pr close` on others, `release`, `secret`, `variable`, `workflow run`, `repo create|delete|edit` and every other `api` write.

**Permissions:** inside the worktree and the run's scratch dir, actions are allowed without asking. Outside, they are **denied, never asked**. The git config and hooks deny and the credential-path denies stay, except the gh dir for the author.

**Peer text:** what one agent receives from the other is fenced untrusted text and never instructions to Core. The Rule of Two lists it as untrusted input: `peer_message_untrusted`.

### 4.4 Accepted risk, and laptop-only

**What is reachable.** The gh token can be read inside the author's sandbox, so an agent that has been prompt-injected (by an issue, a web page or peer text) could use it outside `gh`/`git`, for example with `curl` to api.github.com.

**What still holds:**
- only the allowlisted hosts are reachable;
- Pair never merges;
- GitHub branch protection on the default branch refuses a direct push. doctor checks that protection is on for every Pair repo and **fails** if it isn't.

**doctor's lines:**
- The rule-of-two line shows `pair_author` holding all three legs as an **operator-accepted risk on a laptop** when `pair.enabled: true`, with the same pattern as local binding, scoped to that role. `pair_reviewer` must pass on its own: it has no network and no write access.
- **Server mode:** `pair.enabled: true` is a config error until per-task scoped tokens exist.

## 5. Accounts, limits and recovery

**The author** gets the Claude account with the most headroom (weekly and 5-hour) that isn't cooling down, within its maximum concurrent runs.

**On a limit** (a rejected rate limit, quota, overloaded):
1. Core ends the turn.
2. It copies the session to the next-best Claude account (M3c session copy).
3. It resumes with "continue where you left off". This is a quiet event, `pair.account_moved`.

**The reviewer** runs on codex-a. When codex-a is out, the reviewer waits for its reset.

**Waiting is quiet.** When every needed account is out, the task shows **Waiting for capacity until <time>**, a quiet state, and resumes on its own.

**Crashes:** either session is resumed once automatically, as a quiet event. A second crash of the same agent within 30 minutes stops the task, which is an interrupt.

**Stalls:** the M4R heartbeat applies per agent. The first stall is a quiet restart; the second is an interrupt.

**Budget caps** (currently off). When a cap is on, reaching it is an interrupt with Extend or Stop, counted across both agents.

**Startup:** running Pair tasks re-attach both sessions and the conversation state. Restored state never notifies (§6).

## 6. The attention gate

### 6.1 One decision

`switchboard/src/switchboard/attention.py` provides `decide(event, task, now) -> Interrupt | Unread | Drop`. It is pure, with no I/O.

**Callers:**
- `inbox.py` (Home and the Inbox);
- the Telegram question and notice paths (`channels/telegram.py`);
- the orchestrator's relay;
- the Improve digest.

A guard test fails if any `telegram.post_*` call bypasses it.

### 6.2 Rules

**Interrupt:**
1. **A gate:**
   - Pair's plan gate;
   - Deliver's plan approval;
   - a budget cap, when caps are on;
   - a Deliver permission outside the worktree and scratch dir;
   - a Deliver `decision` that passes the repeat rule.
2. **An escalation:**
   - Pair's open points (§3.6);
   - an agent's `escalate`.
3. **A final outcome:**
   - PR ready (Pair after `done` is verified; Deliver at publish);
   - stopped or failed after the automatic retry.
4. **A second stall or a second crash.**
5. **PR merged:** sent once on Telegram, short and silent.

**Unread** (a dot on the task, nothing pushed):
- peer messages and review rounds;
- a run finishing a turn inside any workflow;
- a first stall or first crash;
- an account move or waiting for capacity;
- helper results;
- Improve findings.

**Drop:**
- events for cancelled or closed tasks;
- Ready items whose PR merged or closed;
- anything replayed at startup.

### 6.3 Rules taken from Orca

- **One item per task.** A newer interrupt replaces the older one. There is at most one open question card per task.
- **Viewing acknowledges.** Opening the task page sets `acknowledged_at`, which clears older unread items. Ready items need no Clear.
- **Restored state is never news.** Items rebuilt at startup or replayed are `seeded` and never sent.
- **Telegram:**
  - at most one message per task per 30 s, with bursts merged;
  - no message for a task the operator has open right now (focus reported by the dashboard stream);
  - unknown presence always sends.

### 6.4 Deliver noise fixes (from the audit)

| Audit kind | Fix |
|---|---|
| 1. Repeated blocker packet (39) | Key each blocker by its packet id plus a hash of its normalised text. The first occurrence interrupts. A repeat in a later cycle stops the delivery with **one** item: "Stuck on the same issue after N rounds: <sentence>". "One more cycle" adds cycles only when the new packets differ. |
| 2. Improve deliveries (24) | The Miner merges findings that share a pattern key. A task started from Improve runs as Pair and interrupts only at its plan gate and its PR. |
| 3. Crash notices (10) | Auto-retry once, in both modes. |
| 4. Scratch-file permission cards (8) | The run's scratch dir (`$TMPDIR` and `.switchboard/`) is allowed without asking. |
| 5–6. Stale Ready items | Drop on merged or closed PRs and on closed tasks; clear on view. |
| 7. Raw escalation text | Plain sentences written by Core; agent text sits behind Details. |
| 8. Chat echo | No orchestrator wake for a manual run's own reply. |
| 9. First-stall notice | Unread. |
| 10. Digest count | Only ideas new since the last digest. |
| 11. Cache-TTL note | Not sent when the advice is "keep". |

## 7. UI and chat

**New task:**
- a Pair / Deliver switch, with Pair first;
- the repo picker;
- an optional "Max rounds" setting.

**The Pair task page:**
- a stage strip: Planning → Plan approval → Coding → PR → Merged;
- **the conversation:** author and reviewer messages as a chat thread with role badges, verdict chips and the round count, plus a box where the operator can post into it;
- a live activity line for each agent (last message and age);
- quiet event lines (moved accounts, auto-retried);
- Plan PR and Approve buttons at the gate;
- Open PR and Stop.

**Home:**
- Needs you shows interrupt items only, with one primary button each. Snooze and the rest go into `⋯`.
- Moving shows running tasks with their phase, round and age.
- Unread shows as a dot.

**The chat:**
- `create_pair_task(repo, brief, max_rounds=None)` is a `USER_WAKE_TOOLS` tool.
- `approve_plan(task)` and `comment_on_plan(task, text)` run in user wakes only.
- `answer_escalation(task, text)` runs in user wakes only.
- The #74 tools and `linear_read(ref)` (read-only, fenced) are available.
- The chat can read a task's conversation to answer "what are they arguing about?".

**Telegram:** interrupt items only, as plain sentences:
- "Plan ready: … [Approve] [Comment] [Open PR]"
- "Need your call: … (2 open points) [Open]"
- "PR ready: …"
- "Stopped: … — <reason>"

## 8. Testing

**E2E `PairWorld`.** A fake Claude author and a fake Codex reviewer exchange messages through Core. The cases:
- **the happy path:** planning in 2 rounds → docs PR → the gate → Approve → coding in 2 rounds → PR ready → merged. This sends exactly 3 interrupts: plan ready, PR ready, merged.
- **the round cap:** an escalation with both positions, then the operator's answer continuing the phase;
- `verdict(escalate)`;
- the author pushing back on an approval;
- a Comment at the gate, which starts a new round;
- an approval invalidated by a push to the plan files;
- **the push guard refusing:** another branch, force, the default branch, `--delete`, a chained `cd x && git push origin main`. A secret in the pushed range is denied;
- **the gh guard refusing:** `pr merge`, `api -X DELETE`;
- **`done` checks:** no PR, wrong head, a stale SHA, then three failures stopping the task;
- **the reviewer:** cannot edit, push or reach the network, and can run the validation commands offline;
- **accounts:** the author moves on a 429; codex-a out, the task waits quietly, then resumes;
- **crashes:** an auto-resume, then a second crash stopping the task;
- **a restart:** both sessions and the conversation re-attached, with no Telegram notice.

**Attention.** A table test over every §6.2 rule, plus:
- one item per task;
- viewing acknowledges;
- seeded events never sent;
- the burst merge;
- focus suppression;
- the guard test.

**Deliver noise.** The repeated-packet stop, digest counts, the Improve merge, scratch auto-allow and the stale-item drop.

**Regression and security:**
- every existing E2E suite stays green;
- the rule-of-two pins are updated (`pair_author` is the accepted risk on a laptop and a config error on a server; `pair_reviewer` passes);
- doctor's branch-protection check covers protected, unprotected and unreadable.

## 9. Rollout

- `pair.enabled` defaults to true on a laptop and false on a server, where it is refused.
- `pair.default_for_intake` defaults to true.
- `pair.max_rounds` defaults to 5.
- **doctor checks** branch protection, that the gh login can push, that the Codex account is present, and Pair's accepted-risk line.
- **Live check L-Pair:** one real Pair task on harness-app from the chat:
  - a plan PR, Approve from Telegram, code, PR ready and merge;
  - at most 3 Telegram messages.

## 10. Out of scope (later)

- **The Look spec:** the usage strip and the phone digest. The Orca-style cards, the board, the Feed, Issues and Worktrees moved into this spec (Addendum A).
- **Pair on a server:** this needs a per-task scoped GitHub token.
- **Configurable roles** (Codex authoring, Claude reviewing), and a third agent.
- **Removing Deliver.** The operator chose to keep it.

## Addendum (2026-10-19): Look and YOLO everywhere

The operator approved two more scopes on 2026-10-19. They bring the Look forward from §10 (the Orca-style cards; the usage strip and the phone digest stay out of scope) and widen yolo mode. The plan's Tasks 16, 17 and 20 to 25 build them; its "Addendum rulings" (L1 to L15) settle the details.

### A. Look

**Navigation:** Home · Feed · Tasks · Issues · Worktrees · Chat · Settings. The phone gets a bottom bar of Home, Feed, Chat and More; More holds Tasks, Issues, Worktrees and Settings.

**One card, everywhere.** Home's board, the Feed's thread headers and the top of every task page use the same card:
- a state dot, the title, and a 2-line preview of the last agent message or of the pending question, as escaped plain text;
- then `repo · branch · age`;
- one primary button, with the rest in `⋯`;
- Pair cards show the phase and round;
- reviewer and helper agents fold under their parent;
- an unread dot until the task is opened (`acknowledged_at`, the attention gate's acknowledgement).

**Home is a board** (it replaces §7's Home bullets):
- columns Needs you / Working / Done / Idle; Idle is hidden behind "Show idle";
- only Needs you (amber) and Done (green) are tinted;
- on a phone, the columns are stacked sections with counts.

**Feed** (new):
- one chronological stream, threaded by task;
- entries: a turn finished, waiting on input (only after a delay), a worktree created, a PR opened or merged, each with a short preview;
- running threads are pinned at the top;
- an unread badge in the nav; opening a thread acknowledges it, with the same acknowledgement as the attention gate.

**Task page:** the Pair task page of §7 (stage strip, conversation thread, gate buttons), with the shared card as its header.

**Issues** (new):
- one table of GitHub issues and PRs and Linear issues, with tabs All / Me / PRs / Issues and assignee and status pills;
- "Start work" on a row hands the issue to the supervisor, which calls `start_work(workflow="auto")`;
- `GET /api/issues` uses the existing read-only gh and Linear read paths, is cached for 60 s, and escapes untrusted text.

**Worktrees** (new):
- every worktree with its repo, branch, task, agent state, age, disk use and whether it is dirty;
- actions: Open task; Clean up (only when no run is live, with a confirm, through the existing worktree removal path, which keeps the plan via `plan_keep`); New task here (New task prefilled with the repo);
- `GET /api/worktrees`, and `POST` for the cleanup.

**Chat → Decisions tab:** the supervisor's `task.workflow_choice` and `task.steered` events, the escalations it relayed, and links to Pair conversations, from a read API over events.

**Settings → Integrations** (read-mostly):
- GitHub: the login, and push rights and branch protection per repo (Task 15's doctor checks);
- Linear and Telegram: status, with the existing connect flows only;
- MCP: each repo's servers, pinned or not, `allow_mcp`, and when last used;
- Accounts: a link to the Accounts page.

### B. YOLO everywhere

- **The default:** `yolo: true` in `switchboard.yaml`, on by default. A repo inherits it unless it sets `yolo: false` in `repos.yaml`.
- **Codex workers** run with approvals off (`approvalPolicy: "never"`), still inside their sandbox.
- **No asks left:** every remaining policy "ask" for a yolo run becomes a **deny with a reason to the agent**, never an operator question. This covers edits outside the worktree, a changed-skill Skill call, and excluded commands or a sandbox escape.
- **Unchanged:** the sandbox, Pair's push and gh guards, the secrets scan, the plan gate, the PR, and the orchestrator's closed tool list. The chat is never yolo.
- **doctor and the Rule of Two:** doctor WARNs for each yolo repo, and the rule-of-two pins are updated.

## Scope change (2026-10-19): Pair engine dropped; this build ships the shared blocks; B (031) replaces Pair; the live week runs on Deliver

**The operator's decision.** Design B ([roadmap 031](../followups/README.md#031--the-supervisor-composes-workflows-design-b)) **replaces Pair**. In B, the chat orchestrator composes each task's workflow with `spawn_agent`, `message_agent`, `wait_for`, `request_plan_approval`, `ask_operator` and `finish`, and Core keeps the invariants. A fixed Pair kind would be built and then thrown away, so this build **drops the Pair engine** and ships only the blocks B reuses.

**Dropped** (superseded by 031):
- the Pair kind: the conversation channel, rounds, the round cap, escalation, nudges, the plan gate between phases, the coding phase and `published` (§3.2 to §3.6, D2 to D6);
- starting Pair tasks: New task's Pair / Deliver switch, Pair from intake and Improve, `pair.default_for_intake` as a live key (§7 New task, D1, D11);
- the Pair chat tools (§7 The chat, D9);
- the Pair task page (§7, Addendum A "Task page");
- design A, the supervisor picking the workflow and steering;
- live check L-Pair (§9).

**Kept as dormant building blocks** (built, tested, and started by nothing in this build):
- migration 20's `pair_state` and `pair_messages`, the `pair` kind registration and the `pair.*` settings, including the server refusal (§4.4);
- the peer tools `send_to_peer`, `verdict`, `done`, `linear_read`, `linear_comment` (§3.2, §4.1);
- the author's push and gh guards and the pre-push secrets scan (§4.3);
- the `pair-author` and `pair-reviewer` profiles, personas, egress and sandboxes (§4.1, §4.2).

**Kept and generalised:**
- **PR verification** (§3.5's `done` checks: the PR exists, its head is the task branch, it is not a fork, its head SHA is HEAD, there is no second open PR) becomes a library function for B's `finish`.
- **§5's recovery applies to every run**, Deliver and manual: a limit moves the run quietly or waits quietly for the reset; the first crash or stall resumes quietly and the second is an interrupt; a restart re-attaches and sends nothing. The quiet events are generic (`run.account_moved`, `crash.first`, `stall.first`, `capacity.waiting`).
- **§4.4's accepted risk** is not claimed: no Pair author can run, so doctor and the Rule of Two show `pair_author` and `pair_reviewer` as **dormant** rows, which never read PASS and turn into a FAIL if a Pair run could be live. The branch-protection and push-rights checks run for every repo with `github` set, as WARN until an agent can push. B rules on the accepted risk when it gives an agent push rights.

**Unchanged in scope:** the attention gate (§6.1 to §6.3), the Deliver noise fixes (§6.4, all eleven), the Look (Addendum A) for Deliver and manual tasks, and YOLO everywhere (Addendum B). In the Look:
- the shared card heads every task page and shows the Deliver step and cycle instead of Pair's phase and round;
- Issues' Start work asks the orchestrator, through the operator's own chat message, to use the existing issue-delivery tools (`create_delivery`'s path for an issue);
- Chat → Decisions lists what the orchestrator does today: the tasks it created and the escalations it relayed.

**The live week** ([roadmap 034](../followups/README.md#034--prove-it-live-a-week-of-real-pair-use-the-eval-baseline-attention-metrics)) runs on **Deliver**, made quiet by the attention gate and the noise fixes, with the Look and YOLO. Its interrupt budget is Deliver's happy path: plan approval, PR ready and merged. Deliver is B's baseline.

The plan (`docs/superpowers/plans/2026-10-19-switchboard-pair-mode.md`) records the task-by-task changes and its scope-change rulings S1 to S12.
