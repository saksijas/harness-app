# Switchboard attention gate, quiet Deliver, Look and YOLO (shared blocks for design B) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (- [ ]) syntax for tracking.

> **Scope change (operator, 2026-10-19).** Design B (roadmap 031: the chat orchestrator composes every task's workflow with `spawn_agent`, `message_agent`, `wait_for`, `request_plan_approval`, `ask_operator` and `finish`, while Core keeps the invariants) **replaces Pair**. This build drops the Pair engine (Tasks 9, 12, 13 and 19, and the Pair-only parts of Task 10) and builds only the shared blocks that B reuses. The live week (roadmap 034) runs on **Deliver**, made quiet by the attention gate and the noise fixes, plus the Look and YOLO. Dropped tasks keep their headings so the numbering stays stable. See the spec's "Scope change (2026-10-19)" addendum and "Scope-change rulings" (S1 to S12) below.

**Goal:** Add **one attention gate** that decides what reaches the operator on the Inbox, Home and Telegram. Ship the Deliver noise fixes from the 2026-10-19 audit, and make crashes, stalls, limits and restarts quiet for every run (Deliver and manual). Ship the Look (one task card; Home as a board; Feed, Issues and Worktrees; Chat's Decisions tab; Settings → Integrations; the new nav) in Tasks 16, 17 and 21 to 25, and YOLO everywhere in Task 20. Keep the Pair building blocks already built (Tasks 1, 6, 7 and 8: records, peer tools, push and gh guards, profiles and sandboxes) dormant for design B, plus the PR verification B's `finish` needs (Task 10).

**Architecture:**
- `attention.py` is the pure rule (`decide(event, task, now)`). `attention_store.py` records each decision. Every Telegram send takes the recorded `Item`, so no notify path can skip the gate.
- Recovery for every run lives in `core/run_recovery.py` (Task 11), called from `RunManager.failed`, `RunManager.recover` and the stall paths: a limit moves the run quietly, a first crash or stall resumes quietly, a second one interrupts.
- `workflow/pr_verify.py` (Task 10) is a pure-read library function that checks a claimed PR against a branch and a HEAD. Nothing calls it in this build; B's `finish` will.
- **Dormant Pair blocks** (built in Tasks 1, 6, 7 and 8): migration 20's `pair_state` and `pair_messages`, the `pair` kind registration (`kind.py` is never built, so a `pair` workflow would wait with `KindNotBuilt`; nothing admits one), the `PairHandler` hook (`RunManager.pair` stays `None`), the peer tools, the push and gh guards, and the `pair-author` / `pair-reviewer` profiles. They act only on a run whose `RunSpec.pair_role` is set, and no production path sets it in this build.

**Tech Stack:** Python 3.13 and uv, SQLite migrations, FastAPI, the Claude Agent SDK and the Codex app-server, pytest and the in-process E2E worlds in `switchboard/tests/e2e/`, React with Vite, Vitest and Playwright.

**Spec:** `docs/superpowers/specs/2026-10-19-pair-mode-and-attention-design.md`, with its "Addendum (2026-10-19): Look and YOLO everywhere" and its "Scope change (2026-10-19)" addendum. Code locations for the noise fixes come from `docs/superpowers/research/reports/2026-10-19-switchboard-noise-audit.md`.

## Preflight rulings (2026-10-19)

The controller's preflight scan (25 findings) is adopted as proposed, except F9 (R2 stays). Each ruling is written into the task it changes; this list says where. After the scope change, a ruling whose only task was dropped is marked **void** (kept for design B to read).

- **F1** (Tasks 1, 6, 7, 8): Task 1 adds the inert `RunSpec.pair_role`, `RunSpec.pair`, `RunSpec.scratch_dirs`, async `RuntimeCallbacks.pair_tool` and `pair_push_scan`, and `runtimes/pair_context.py` (`PairContext`). Tasks 6, 7 and 8 fill them in. `base.py` joins the fence list.
- **F2** (Tasks 1, 6, 7): Task 1 adds all `policy.decide` and `is_auto_allowed` keyword parameters with defaults. Tasks 6 and 7 add only fenced body branches.
- **F3** (Task 14): moves to W3 (waits on 2). Its tests read `attention_items` rows directly and do not assert `sent_at`.
- **F4** (Task 14): the build loop stops when **any** packet key repeats one from an earlier cycle (spec wins).
- **F5** (Tasks 14, 18): a crash is counted once per (task, step); with no `session_id` the first branch restarts instead of resuming. Task 18 calls `runs.failed(run, "crash", "never_started")`.
- **F6** (Tasks 2, 11, 18): `UNREAD_KINDS` gains `pair.account_moved`, `pair.crash_resumed`, `pair.scan_note` (`account.moved` is renamed); Task 2 owns `test_every_emitted_kind_is_classified`; Task 18 adds `config_error` and `config_error.waiting`. Scope change (S5): Task 11 adds the generic `run.account_moved`; the two `pair.*` recovery kinds stay classified with no emitter.
- **F7** (Task 2): seeded and not blocking is `Drop("seeded")` for every kind.
- **F8** (Task 2): `replaces = task.open_interrupt_key if task else None`, with a task-less test row.
- **F9** (Tasks 8, 15): not applied. R2 stays: the Codex reviewer has `workspaceWrite` on its own throwaway checkout only. Task 15 records `pair_reviewer`'s write leg as "throwaway checkout only".
- **F10** (Task 7): any `-c`/`--config-env` before `push` is denied; `can_use_tool` returns a result object and tests compare `.behavior`.
- **F11** (Tasks 2, 18): a config error is a blocking `failure` question the first time; a later delivery with the same open key raises no question and records `config_error.waiting` (Unread); Retry or close re-runs the waiting tasks.
- **F12** (Task 9; **void**, Task 9 dropped): the nudge covers the author in `publish` and each agent owing a statement; `awaiting()` maps `statements`, `publish` and a capacity wait.
- **F13** (Task 9; **void**): `PairOut.agents[].state` and the five `stage` values.
- **F14** (Tasks 9, 12; **void**, both dropped): `workflow/pair/admit.py` moves into Task 9; Task 12 keeps the sources.
- **F15** (Waves; superseded by the scope change's Waves table): W4 is 4, 10, 11, 18; W5 is 12, 13, 16; W6 is 17.
- **F16** (Tasks 3, 5): the stream `hello` frame, `Presence.drop` on close and `POST /api/focus` move to Task 3.
- **F17** (Waves): the fence list gains the missing shared files.
- **F18** (Tasks 5, 17): Task 5 owns the Moving rows; Task 17 no longer edits `home_api.py`.
- **F19** (Task 5): `event_of` calls `event_for_question` for question items.
- **F20** (Task 10): `isCrossRepository` is added to `PR_VIEW_FIELDS` and the gh allowlist (kept: `pr_verify` needs it).
- **F21** (Task 15): the `server_mode()` row asserts the doctor refusal, not `rule_of_two_check(...).ok`.
- **F22** (Tasks 1, 9): the expected text is "could not be loaded" (Task 1, done; the Task 9 half is void).
- **F23** (Task 18): `ERROR_WORDS["config_error"]`, and `render.py` is listed.
- **F24** (Tasks 4, 5): each absence-only test gains a positive control.
- **F25** (Tasks 3 to 18): docs and README entries are listed per task; Task 18 is in Sizes and Spec coverage.

## Global Constraints

- **Build base:** start after #73 and #74 merge. The chat's #74 tools (`sync_repo`, `github_read`, `watch_pr` in `USER_WAKE_TOOLS`) are assumed present.
- **Migration:** exactly one, **20** (main is at 19, `improve_findings`). It is owned by Task 1 (done). Its `pair_state` and `pair_messages` tables stay empty in this build.
- **Dormant Pair blocks** (built in Tasks 1, 6, 7 and 8; no workflow starts a Pair run in this build; design B, roadmap 031, turns them on). Their rules stay as built and as tested:
  - `pair.enabled` defaults to true when `settings.worker_user` is unset and false when it is set; `pair.enabled: true` with `worker_user` is a config error. `pair.max_rounds` (default 5, 1 to 20) and `pair.default_for_intake` are read by nothing in this build.
  - **Peer messages:** at most **20 KB** each (`20 * 1024` UTF-8 bytes). A longer one is refused, never truncated.
  - **`git push`** by a Pair author is allowed only to `origin`, with every destination `refs/heads/sb/<task-id>-*`. It is refused with `-f`, `--force`, `--force-with-lease`, a `+refspec`, `--mirror`, `--all`, `--tags` or `--delete`.
  - **Before every Pair author push:** `exfil_scan.scan_candidate(base=merge-base(origin/<default>, HEAD), head=HEAD)`. A secret-class finding denies the push and names the file and line.
  - **Pair reviewer:** Codex, with no network, no gh, no push and no MCP; it never writes the author's worktree (R2).
- **Telegram:**
  - at most **1 message per task per 30 s**, with bursts merged;
  - no message for a task the operator has open right now;
  - unknown presence always sends.
- **Every run, Deliver and manual (Task 11, generalised from Pair §5):**
  - **Limits:** a usage limit moves the run to another account quietly when one can take it (`settings.auto_move_on_limit`, already `true` by default); with none, the run waits quietly for the reset when the reset is known.
  - **Crashes:** the first crash of a (task, step) resumes quietly. A **second crash of the same (task, step) within 30 minutes** is an interrupt.
  - **Stalls:** the first is a quiet restart; the second is an interrupt.
  - **Restart:** the daemon re-attaches live runs and sends nothing.
- **Interrupt budget (Deliver):** a Deliver task's happy path sends exactly **3** interrupts: plan approval, PR ready, merged. The live week (roadmap 034) measures it.
- **Testing (AGENTS.md):**
  - E2E first, in the worlds in `switchboard/tests/e2e/`, with fakes only at external boundaries;
  - every scenario writes a deterministic `tests/e2e/artifacts/<name>.e2e.json`, compared with the committed file (`SWITCHBOARD_UPDATE_ARTIFACTS=1` rewrites it after an intended change);
  - an isolated test starts with a docstring listing how the unit can fail.
- **Commands:**
  - from `switchboard/`: `uv run pytest -q <path>` and `uv run ruff check .`;
  - from `switchboard/web-ui/`: `pnpm test`, `pnpm build` and `pnpm e2e:look`.
- **Fences:** shared-file edits sit between `# Pair Task <n>` and `# end Pair Task <n>` (`// Pair Task <n>` in TypeScript). The build keeps the `Pair Task <n>` label (fences and commit subjects) so it matches what Tasks 1, 2 and 6 already merged (S12).
- **Commits:** end with the implementing model's `Co-Authored-By` line.
- **Docs:**
  - each task adds its own fenced paragraph to `HOW-IT-WORKS.md` and lists it in its Files: section **3a. Pair mode** keeps only the dormant blocks (Tasks 1, 6, 7, 8) and says that design B turns them on; Task 10 adds its `pr_verify` paragraph there too; section **5b. The attention gate** takes Tasks 2 to 5, 11, 14, 17 and 18; the Look tasks (16, 17, 21 to 25) also write §11 "The dashboard", and Task 20 rewrites the yolo bullet of §6;
  - each task that adds or changes a config key lists `switchboard/README.md` and adds the key there.

## Scope-change rulings (2026-10-19)

The operator dropped the Pair engine for design B (roadmap 031). These rulings settle what the decision leaves open. Each has its cost if wrong.

| # | Question | Ruling | Cost if wrong |
|---|---|---|---|
| S1 | The `pair` kind registration, migration 20's Pair tables and `pair.*` settings, all merged in Task 1. | Keep them, unchanged and dormant. `kind.py` is never built, so a `pair` workflow would wait with `KindNotBuilt`; nothing in this build creates one (no admission path: Tasks 9 and 12 are dropped). B decides whether to reuse or retire them. | Two empty tables and three unused keys until B. |
| S2 | Tasks 7 and 8 are in progress for a role nothing starts. | Finish them as briefed. Their guards and profiles act only when `RunSpec.pair_role` is set, which only a hand-built spec in tests does. Task 7's scratch auto-allow (noise fix 4) is live for every Deliver and manual run. The Task 9 carry in the ledger (`gitops.fetch_target` before the scan) goes to B. | Review time on code that waits for B. |
| S3 | Task 10's remains. | Only the PR check survives, as `workflow/pr_verify.py` (`verify_pr`), with its own E2E on the P2 PR-watcher world's fake gh and a real git repo. It takes plain values (slug, branch, HEAD SHA, URL, draft), not a `WorkflowView`, so B's `finish` can call it. `plan_files_changed`, the gate, `done_failures`, the Pair render texts and the poller hook are dropped. | B adapts one signature. |
| S4 | Task 11's scope for every run. | One module, `core/run_recovery.py`, covers Deliver step runs and manual runs. It builds on Task 14's per-(task, step) crash count (manual runs count per (task, None)) and adds the 30-minute window; it builds on Task 4's quiet `stall.first` and the engine's existing one restart of a stalled step, and adds the quiet restart for manual runs. The reviewer's lent slot (R18) is dropped. | A manual run's stall policy differs from a step's until B unifies them. |
| S5 | Event names for the generic quiet events. | `run.account_moved` (new, Unread, added to `attention.py` by Task 11 in a fenced block); a quiet crash resume reuses Task 14's `crash.first`; a quiet wait reuses `capacity.waiting`; a quiet stall restart reuses `stall.first`. `pair.account_moved` and `pair.crash_resumed` stay in Task 2's table with no emitter (Task 2 is done and kept exactly). | Two unused kinds in the table. |
| S6 | Task 15's doctor line for `pair_author`, since the Task 7 and 8 profiles stay unreachable. | A **dormant row**, not an accepted risk. The Rule of Two still assesses `pair_author` and `pair_reviewer` and prints their legs, marked "dormant: no workflow starts this role (design B, roadmap 031, must rule on it)". A dormant row never reads PASS and never adds an accepted risk. If a `pair_state` row exists (a Pair run could be live), the dormant row becomes a FAIL: "a dormant role is live". | One FAIL if a stray `pair_state` row is written by hand. |
| S7 | Task 15's GitHub probes without Pair. | `doctor.github_repo_checks(config, runner, alias)` is built in Task 15 (not lifted later in Task 24) and runs for every repo with `github` set. Its results are **WARN**, not FAIL, because no agent pushes in this build (Core publishes Deliver's PRs); B promotes them to FAIL when an agent gets push rights. The "pair reviewer" Codex check is dropped. | An unprotected default branch is a WARN, not a FAIL, until B. |
| S8 | Noise fix 2 (the Miner's pattern-key merge) sat in dropped Task 12. | It is a Deliver noise fix, not Pair: it moves into **Task 4**, which already owns the Improve digest. Improve findings keep starting Deliver tasks as today. | Task 4 grows by one E2E file. |
| S9 | Task 5's Moving rows and Task 16's card showed Pair's phase and round. | Both show the Deliver step instead: Moving rows gain `step` (`stalls.step_label`), `cycle` (`workflows.cycles_used` in build or review, `None` otherwise) and `age_seconds`; the card gains `step: CardStepOut \| None` (`label`, `cycle`) and drops `CardPairOut`. | A different line on Moving rows and cards. |
| S10 | Issues' "Start work" without `start_work`. | `POST /api/issues/start` still sends the operator's own chat message `Start work on <ref>.` (L5). The prompt line tells the orchestrator to call the existing `create_delivery` path for an issue: `deliver_github_issue(issue=<ref>, start=true)` or `deliver_linear_issue(issue=<ref>, start=true)`, which link the task to its issue. No orchestrator tool is added. | One chat round trip, as before. |
| S11 | Decisions without `workflow_choice` and `steered`. | Decisions lists what the orchestrator does today: `task.created` events with `origin == "orchestrator"` (it created a task) and `question.escalated` events (it relayed an escalation). | Other orchestrator actions (sync, watch) are not listed. |
| S12 | The label of the build's fences and commits. | Keep `Pair Task <n>`. Tasks 1, 2 and 6 already merged with it, and renaming would split one build across two labels. | A label that names a dropped mode. |

## Rulings (spec ambiguities resolved here; each with its cost if wrong)

After the scope change (2026-10-19):
- **In force in this build:** R6, R7, R8, R9, R10, R16, R20.
- **Built into dormant blocks:** R2 (Task 8), R17 (Task 7), R19 and R21 (Task 6).
- **Void here; kept as input for design B (roadmap 031):** R1, R3, R4, R5, R11, R12, R13, R14, R15, R18. They govern the dropped Pair engine (Tasks 9 to 13).

| # | Question | Ruling | Cost if wrong |
|---|---|---|---|
| R1 | Two live runs on one task collide with the one-reservation-per-task index (`one_held_reservation_per_task`). | The reviewer runs on a **child task** (`parent_id` = the Pair task, title `Reviewer: <title>`), like a P2c helper. Its run carries the Pair step's `step_id`. | A hidden child row; UI lists filter children with a pair parent. |
| R2 | "Codex read-only sandbox over the worktree view" cannot run test suites that write caches. | The reviewer works in its **own detached checkout** of the author's committed HEAD (`<task>.review`), refreshed each round. Its Codex sandbox is `workspaceWrite` with `writableRoots` set to that checkout only, `networkAccess: false` and no git dir. The author's worktree is never writable for it. File-change requests are declined and never asked. Spec §4.2 and §4.4 "read-only / no write access" are read as no write to the work or anything shared (controller ruling, F9). Task 15 records `pair_reviewer`'s write leg as "throwaway checkout only". | One extra checkout per Pair task. If wrong: `readOnly` plus caches in TMPDIR (Task 8, S). |
| R3 | How Core learns the docs PR. | The planning phase also ends with `done(pr_url)`. Core verifies the draft PR the same way (exists, head is the task branch, head SHA = HEAD, draft), then raises the gate. | None; it is the same tool. |
| R4 | What the reviewer reviews. | `verdict(ready_for_review)` is refused while the worktree has uncommitted tracked changes. Core records `review_head_sha = HEAD`. | The author must commit before review. |
| R5 | What an escalation answer does to the round cap. | It sets `round_cap = round + max_rounds`, every time. A Comment at the gate resets it once, as the spec says. | More rounds after an operator answer. |
| R6 | A Deliver question that blocks a run but is not on the §6.2 Interrupt list (a permission card inside the worktree). | Every **blocking** question is an Interrupt. An Unread blocking question would stall a run with no signal. | Some in-worktree cards still reach the phone (fix 4 removes the scratch ones). |
| R7 | Focus suppression. | **Hold, never drop.** A held interrupt is pushed when focus ends (the stream closes or another task gets focus) while the item is still open. | One late push. |
| R8 | "Seeded never sent" against an interrupt decided live but unsent before a crash. | Seeded means rebuilt at startup and never decided before (`recover()` replays, inbox rebuilds). An `attention_items` interrupt with `sent_at IS NULL` from before the restart is sent **once** by `resend_undelivered`. | None. |
| R9 | An event kind the table does not know. | Interrupt with an immediate push (fail loud), plus a log line. A guard test pins every kind emitted in `src/`. | A noisy new kind until it is classified. |
| R10 | The Improve digest and the cache-TTL note are not in §6.2. | The digest is Unread (web notice only). The cache-TTL note is not recorded when the advice is "keep"; a change is an Interrupt (`advice.change`). | The digest is no longer on the phone. |
| R11 | The gate's "2-line summary". | Core takes the plan doc's first heading and its `**Goal:**` line, each cleaned by `steps.clean` (120 characters). | Wording depends on the doc's shape; a missing Goal line falls back to the title. |
| R12 | Who writes the escalation sentences. | Core's statement turn asks each agent for numbered lines `N. <point> — <position>`, sent with `send_to_peer` (captured, not forwarded). The open points are the reviewer's lines. Each "Author says" and "Reviewer says" is that side's line for N, cleaned and cut to 2 lines. Unmatched text goes behind Details. | Clumsy items when agents ignore the format. Details still has everything. |
| R13 | `published` as a step. | It has no runner: its state is `waiting` until the PR watcher reports merged (→ `succeeded`, `Finish("delivered")`, task `done`) or closed (→ `failed`, "Stopped" interrupt). | None. |
| R14 | Sessions across phases. | Each phase step starts fresh runs that **resume** the previous phase's sessions (`StepLaunch.resume_session` and `resume_account`, `handoff_prompt` on another account). | Longer context in coding. |
| R15 | Pushback on an approval. | Once per phase (`pushback_round`). A second one is refused: "call agree or verdict(escalate)". | One fewer pushback. |
| R16 | Chat replies and the chat relay. | A reply to the operator's own message (`chat.reply`) always sends. Orchestrator text from any other wake (`chat.relay`) is Unread: it appears in the web chat only, because Telegram already carries the gate or escalation item itself. | The phone no longer gets relay prose. |
| R17 | An implicit push destination. | Bare `git push`, `git push origin` and a `HEAD` source without `:<dst>` are denied, with a hint to name `HEAD:refs/heads/sb/<task-id>-<slug>`. | One extra retry by the agent. |
| R18 | Global run slots: a Pair task needs two runs. | The reviewer child's run is a lent slot (P2c H6 rule): a Pair task takes one `max_concurrent_runs` slot. Account `max_runs` still applies. | Two Pair tasks can run four sessions on a laptop. |
| R19 | The author's Linear access. | `linear_read(ref)` and `linear_comment(ref, text)` run in Core (the Linear key never enters the sandbox). A comment goes through `LinearOutbox` as a `comment` op. | None. |
| R20 | `pr.merged` arrives after the task closes on merge. | `pr.merged` and the task's own final outcome are exempt from "Drop for closed tasks". | None. |
| R21 | §3.2 lists only `approve`/`changes` for the reviewer, but D4 says "either agent may also escalate". | The reviewer's verdicts are `approve`, `changes` and `escalate`. | One more reviewer verdict kind. |

## Addendum rulings: Look and YOLO (2026-10-19)

The operator approved the Look and YOLO everywhere on 2026-10-19 (spec Addendum). These rulings settle what the addendum leaves open.

After the scope change: L5, L6, L8, L9 and L11 are amended in place (S7, S10, S11; no Pair page, no Pair review checkout); L13 holds with no Pair run to exempt; L15 is void.

| # | Question | Ruling | Cost if wrong |
|---|---|---|---|
| L1 | Where the board and the card read from, given F18 (Task 17 does not edit `home_api.py`). | Task 16 adds `web/cards.py` (`CardOut`, `card_for`, `cards_for`, `GET /api/tasks/{id}/card`). Task 17 adds `GET /api/board` in `web/board_api.py`. `/api/home` stays Task 5's and is still served; the Home page stops calling it. The Feed and Worktrees reuse the card's dot and state rules. | One more read path over the same rows. |
| L2 | The card's columns. | `cards.state_of`: an open Interrupt → Needs you; a live run or an active stage → Working; done, PR ready or merged → Done; else Idle. A Done card leaves the board 24 h after it settled once it is read (`DONE_KEEP`); an unread one stays. | A finished task can leave Home before it is noticed, but only once read. |
| L3 | The Feed's source and "waiting only after a delay". | The Feed reads `attention_items` (Interrupt and Unread rows; `FEED_KINDS`) plus `task.worktree` events. A waiting entry appears once its item has been open 60 s (`WAITING_DELAY`); one answered sooner never shows. | A question answered inside a minute leaves no trace in the Feed (the task's own history keeps it). |
| L4 | "The existing read-only gh and Linear read paths" for Issues. | GitHub: `IssuesApi.list_updated(..., include_prs=True)` (the issues endpoint already returns PRs; no new gh argv) and `viewer_login`. Linear: `LinearClient.discover(label=settings.linear.label)` and `viewer`, so the Linear tab shows only Switchboard-labelled issues; no new GraphQL document. | A wider Linear list needs a new `Sb…` document later. |
| L5 | How "Start work" starts a task (amended by S10: `start_work` was Task 19's, dropped). | `POST /api/issues/start` sends the operator's own chat message `Start work on <ref>.` with only the validated ref, never the issue's text, so the user wake carries no untrusted text. The orchestrator calls the existing `create_delivery` path for an issue (`deliver_github_issue` or `deliver_linear_issue`, `start=true`), which reads the issue fenced and links the task. It is refused (409) when the orchestrator is off. | One chat round trip; nothing starts without the orchestrator. |
| L6 | What Clean up does with a task that is still open. | Clean up appears only when no run is live. An open task is closed as `cancelled` through `RunManager.close_task`, the existing removal path (`plan_keep` first, `before_remove`, `release_worktree`); the confirm says so. A closed task's leftover goes through the sweep's one-task path (`workspace_sweep.sweep_task`). Workflow workspaces (Deliver's candidates) are listed, never cleaned. | Clean up cancels the task; the branch and the plan stay. |
| L7 | Reading a worktree safely. | `worktrees.is_dirty` uses the admin-dir pin `changed_files` uses, never the worktree's own `.git` file. `disk_bytes` walks with `os.scandir`, never follows a symlink, and stops at 200,000 entries. Both are cached for 60 s. | Disk use reads "unknown" for a huge tree. |
| L8 | Integrations and the existing Connections page. | Integrations replaces Connections (`/settings/connections` redirects) and embeds the existing `GithubLogin`, `LinearCard` and `GitHubIssuesCard` flows. Telegram has no web connect flow, so it shows status only. The per-repo GitHub rows run Task 15's two probes (`doctor.github_repo_checks`, S7) for every repo with `github` set, cached for 60 s. | Two gh calls per repo a minute while the page is open. |
| L9 | "The escalations it relayed" (amended by S11). | `question.escalated` events; with them, `task.created` events whose `origin` is `orchestrator`. | A relay with no `question.escalated` event is not listed. |
| L10 | Keys for the new places. | `g f` Feed, `g i` Issues (the old "Home (was Inbox)" alias goes), `g w` Worktrees. | Muscle memory for `g i`. |
| L11 | One browser world or one per page. | One: Task 16's `tests/e2e/look_server.py` and `playwright.look.config.ts` (`pnpm e2e:look`), whose `testMatch` covers `look-*.spec.ts`. Each later task adds its own fenced seed route and spec. Screenshots are `e2e/screens/look-t<n>-<view>-<scheme>-<who>.png`, committed and never compared. | A shared file with a fence per task. |
| L12 | Where the yolo default lives. | `Settings.yolo: bool = True` in the model (switchboard.yaml); `RepoConfig.yolo: bool \| None = None` inherits it, and `repo_yolo(config, alias)` resolves it. Test config builders that pin an ask or a non-yolo verdict set `yolo: false` explicitly. | A broad, mechanical test-config diff in Task 20. If wrong: `switchboard init` writes `yolo: true` instead and the model default goes back to false. |
| L13 | Which runs yolo covers. | Every Claude and Codex worker run of a yolo repo, except Pair runs (none start in this build; the rule stays for B): the author never asks already (Task 7) and the reviewer declines (Task 8, R2). The orchestrator is never yolo. `AskUserQuestion` is an agent's decision question, not a policy ask, so it is unchanged. | Pair keeps its own stricter rules. |
| L14 | What "Codex approvals off" changes. | `approvalPolicy: "never"` at thread start and on every turn for a yolo run; `sandboxPolicy` is untouched. A command the sandbox blocks fails inside Codex; nothing runs outside it. | Codex can no longer ask for a one-off escape on a yolo repo. |
| L15 | **Void** (no Pair page). The Pair page's switch on `task.workflow`, which `TaskOut` does not carry. | Not built: Task 16 does not add `TaskOut.workflow`. | None. |

## Review Focus

These five failure modes would bite the operator, and no task's ordinary tests would catch them. Each one has a test in the task that owns the code.

1. **A blocking item never reaches the operator.** Examples: a gate raised while the dashboard has the task open, then the tab is closed; a seeded flag on a live gate; an Unread decision on a question that blocks a run. The run waits forever with no push.
   - *Test:* Task 3 `test_focus_holds_then_pushes_when_the_stream_closes` and Task 2 `test_blocking_events_are_never_unread_or_dropped`.
2. **The push guard is bypassed by command shape.** Examples: `cd x && git push origin main`, `git -C . push`, `env git push`, `sh -c "git push …"`, `git push origin sb/t_x-a:main`, `git push origin :sb/t_x-a`, `git push https://github.com/o/r sb/t_x-a`, `git push --force-with-lease`, `git -c remote.origin.url=… push`, and `gh api -X DELETE` written as `gh api --method=delete`.
   - *Test:* Task 7 `test_push_guard_hostile_table`, where every row must deny.
3. **A run is left with nobody to move it.** Examples: a limit with no other account and no wait recorded; a crash resumed while a restart also re-attaches it (two sessions); a stalled manual run that is neither restarted nor asked about; a quiet wait forgotten across a daemon restart.
   - *Test:* Task 11 `test_every_recovery_leaves_the_run_moving` asserts after each scripted failure that the run is live, waiting with a recorded reset, or has one open interrupt; and `test_restart_rearms_a_quiet_wait`.
4. **The PR check accepts the wrong PR.** Examples: a PR whose head owner is a fork; a second open PR on the same branch; a head SHA that is not HEAD.
   - *Test:* Task 10 `test_verify_refuses_fork_and_second_pr`.
5. **A dormant Pair row hides a real violation.** Examples: a builder that gained all three legs, a `pair_reviewer` with network, a `pair_state` row (a Pair run could be live), or Pair on a server, any of them reading PASS.
   - *Test:* Task 15 `test_dormant_pair_rows_never_pass` (mutation rows: builder plus WebFetch, reviewer with `networkAccess: true`, a `pair_state` row, `worker_user` set).

## File Structure

Rows for the dropped tasks (9, 12, 13, 19 and the Pair-only part of 10) are gone: `workflow/pair/kind.py`, `steps.py`, `channel.py`, `prompts.py`, `publish.py`, `recovery.py`, `admit.py`, `web/pair_api.py` and `tests/e2e/pair_harness.py`'s `PairWorld` are not built.

| File | Responsibility | Task |
|---|---|---|
| `switchboard/src/switchboard/core/migrations.py` | migration 20 | 1 (done) |
| `switchboard/src/switchboard/config.py` | `PairSettings`, `Settings.pair`, `pair_enabled()`, server refusal (dormant); `notify_first_stall` default; `heartbeat.session_start_seconds`; `Settings.yolo`, `RepoConfig.yolo`, `repo_yolo` | 1 (done), 4, 18, 20 |
| `switchboard/src/switchboard/core/models.py` | `WORKFLOW_KINDS += "pair"` (dormant) | 1 (done) |
| `switchboard/src/switchboard/workflow/records.py` | step kinds `pair_plan`, `pair_code`, `published` (dormant) | 1 (done) |
| `switchboard/src/switchboard/workflow/transitions.py` | `FIRST_STEPS += "pair_plan"` (dormant) | 1 (done) |
| `switchboard/src/switchboard/workflow/kinds.py` | `KINDS["pair"]` and its tables (dormant; `kind.py` never built) | 1 (done) |
| `switchboard/src/switchboard/workflow/pair/records.py` | `pair_state` and `pair_messages` reads and writes (dormant) | 1 (done) |
| `switchboard/src/switchboard/attention.py` | pure `decide`, kinds table (`run.account_moved` added by Task 11, `config_error` kinds by Task 18) | 2 (done), 11, 18 |
| `switchboard/src/switchboard/attention_store.py` | items, facts, acknowledge, presence, seeded, `event_for_question` | 2 (done), 3 |
| `switchboard/src/switchboard/channels/telegram.py` | one gated `post`, burst merge, focus hold, silent | 3 |
| `switchboard/src/switchboard/channels/telegram_api.py` | `disable_notification` | 3 |
| `switchboard/src/switchboard/app.py` | gate wiring, presence | 3, 4 |
| `switchboard/src/switchboard/prwatch/notices.py` | notices recorded with an attention item | 3 |
| `switchboard/src/switchboard/orchestrator/agent.py` | relay gating; no echo wake (fix 8) | 4 |
| `switchboard/src/switchboard/core/stalls.py` | first stall Unread (fix 9) | 4 |
| `switchboard/src/switchboard/improve/proposals.py` | digest counts new-since-last (fix 10) | 4 |
| `switchboard/src/switchboard/improve/miner.py`, `improve/store.py` | pattern-key merge (fix 2, moved from Task 12 by S8) | 4 |
| `switchboard/src/switchboard/jobs/cache_ttl_job.py` | note only on change (fix 11) | 4 |
| `switchboard/src/switchboard/channels/render.py` | routine wording (fix 7), error words, stuck text, `config_error` word | 4, 14, 18 |
| `switchboard/src/switchboard/orchestrator/prompt.py` | answer product questions (fix 7); the "Start work on <ref>." line | 4, 22 |
| `switchboard/src/switchboard/inbox.py` | items through `attention.decide`, one per task, drops (fixes 5, 6) | 5 |
| `switchboard/src/switchboard/web/home_api.py` | Needs you (interrupts only), Moving (step, cycle, age), unread flags | 5 |
| `switchboard/src/switchboard/web/workflow_api.py` | `delivered()` drops merged and closed (fix 5) | 5 |
| `switchboard/src/switchboard/web/attention_api.py` (new) | `POST /api/focus` (Task 3 creates it), `POST /api/tasks/{id}/ack` (Task 5) | 3, 5 |
| `switchboard/src/switchboard/web/stream.py` | `hello` event with `stream_id`; presence drop on close | 3 |
| `switchboard/src/switchboard/runtimes/worker_tools.py` | `send_to_peer`, `verdict`, `done`, `linear_read`, `linear_comment` (dormant) | 6 (done) |
| `switchboard/src/switchboard/runtimes/base.py` | inert `RunSpec.pair_role`, `RunSpec.pair`, `RunSpec.scratch_dirs`, `RuntimeCallbacks.pair_tool`, `pair_push_scan` (Task 1); filled in by 6, 7; `RunSpec.yolo` (20) | 1 (done), 6 (done), 7, 20 |
| `switchboard/src/switchboard/runtimes/pair_context.py` (new) | `PairContext` | 1 (done) |
| `switchboard/src/switchboard/runtimes/claude.py` | worker server and Pair tools; guard and scan; author credentials and egress; `yolo` | 6 (done), 7, 8, 20 |
| `switchboard/src/switchboard/runtimes/codex.py` | Pair dynamic tools; reviewer sandbox and declines; `approval_for` | 6 (done), 8, 20 |
| `switchboard/src/switchboard/runtimes/fake.py` | `call_pair_tool` | 6 (done) |
| `switchboard/src/switchboard/core/runs.py` | `PairHandler` hook and `pair_tool` (dormant), scan callback, crash and recover fixes, recovery hooks for every run, `yolo` in `_spec` | 4, 6 (done), 7, 11, 14, 20 |
| `switchboard/src/switchboard/core/run_recovery.py` (new) | limits, waits, crashes, stalls and restart for every run | 11 |
| `switchboard/src/switchboard/workflow/engine.py` | the first stall of a step run recorded quietly (Task 4); `handle_stall` calls `run_recovery` (Task 11) | 4, 11 |
| `switchboard/src/switchboard/workflow/pair/linear_tools.py` (new) | Core-run Linear read and comment (dormant) | 6 (done) |
| `switchboard/src/switchboard/runtimes/pair_guard.py` (new) | pure push and gh guard (dormant) | 7 |
| `switchboard/src/switchboard/runtimes/approval_kind.py` | public `split_commands` | 7 |
| `switchboard/src/switchboard/runtimes/policy.py` | inert `decide`/`is_auto_allowed` parameters (Task 1); Pair author rules (dormant); scratch auto-allow (fix 4, live); Pair tool ids; the yolo deny | 1 (done), 6 (done), 7, 20 |
| `switchboard/src/switchboard/core/workspace_env.py` | `scratch_dirs()` | 7 |
| `switchboard/src/switchboard/runtimes/tool_profiles.py` | `PAIR_AUTHOR_TOOLS`, `PAIR_REVIEWER_TOOLS` (dormant) | 8 |
| `switchboard/src/switchboard/personas_seed.yaml` | `pair-author`, `pair-reviewer` (dormant) | 8 |
| `switchboard/src/switchboard/core/persona_resolve.py` | `PAIR_SEED_KEYS`, `pair_personas()` (dormant) | 8 |
| `switchboard/src/switchboard/runtimes/egress.py` | author hosts (dormant) | 8 |
| `switchboard/src/switchboard/workflow/pr_verify.py` (new) | `verify_pr`: the PR exists, its head is the branch, not a fork, the SHA matches, no second open PR | 10 |
| `switchboard/src/switchboard/prwatch/gh_reads.py` | `isCrossRepository` in `PR_VIEW_FIELDS` and the gh allowlist | 10 |
| `switchboard/src/switchboard/workflow/blockers.py` (new) | blocker keys | 14 |
| `switchboard/src/switchboard/workflow/core_steps.py`, `workflow/agent_steps.py`, `workflow/questions.py` | repeat stop, `one_more_cycle` rule; config errors (core_steps) | 14, 18 |
| `switchboard/src/switchboard/core/heartbeat.py`, `workflow/validation.py` | the never-started rule; environment failures | 18 |
| `switchboard/src/switchboard/security/rule_of_two.py`, `security/probe.py` | Pair roles (dormant rows), new tool labels, yolo | 6 (done), 15, 20 |
| `switchboard/src/switchboard/doctor.py` | dormant Pair rows, `github_repo_checks`; `validation config` line; yolo WARN | 15, 18, 20 |
| `switchboard/src/switchboard/core/grants.py` | inherited yolo grants | 20 |
| `switchboard/src/switchboard/web/cards.py` (new), `web-ui/src/components/TaskCard.tsx` (new), `web-ui/src/lib/cards.ts` (new) | the shared card: state, dot, preview, step, actions, children, unread | 16 |
| `switchboard/web-ui/src/pages/TaskDetail.tsx` | the card header on every task page | 16 |
| `switchboard/web-ui/src/App.tsx`, `api/queries.ts`, `api/schema.d.ts`, `styles.css` | routes, queries, generated types, card styles | 16, 17, 21 to 25 |
| `switchboard/src/switchboard/web/api.py` | router mounts | 16, 17, 21 to 24 |
| `switchboard/src/switchboard/web/board_api.py` (new), `web-ui/src/components/Board.tsx` (new), `pages/Home.tsx`, `lib/focus.ts` (new), `live/LiveEvents.tsx` | Home as a board; focus reporting | 17 |
| `switchboard/src/switchboard/web/feed_api.py` (new), `web-ui/src/pages/Feed.tsx` (new), `components/FeedThread.tsx` (new) | the Feed | 21 |
| `switchboard/src/switchboard/web/issues_api.py` (new), `github_issues/api.py`, `web-ui/src/pages/Issues.tsx` (new) | Issues; `include_prs` | 22 |
| `switchboard/src/switchboard/web/worktrees_api.py` (new), `core/worktrees.py`, `core/workspace_sweep.py`, `web-ui/src/pages/Worktrees.tsx` (new) | Worktrees; `is_dirty`, `sweep_task` | 23 |
| `switchboard/src/switchboard/web/decisions_api.py` (new), `web/integrations_api.py` (new), `web-ui/src/components/DecisionsList.tsx` (new), `pages/ChatPage.tsx`, `pages/settings/Integrations.tsx` (new), `pages/settings/SettingsLayout.tsx` | Decisions tab; Integrations | 24 |
| `switchboard/web-ui/src/components/AppShell.tsx`, `components/MoreSheet.tsx` (new), `components/icons.tsx`, `components/KeyboardMap.tsx` | the seven places; the phone's bottom bar | 17 (focus hook only), 25 |
| `switchboard/tests/e2e/pair_harness.py` (new) | `PairGuardWorld` (dormant-block tests only) | 7 |
| `switchboard/tests/e2e/look_server.py` (new), `web-ui/playwright.look.config.ts` (new), `web-ui/e2e/look.ts` (new), `web-ui/e2e/look-*.spec.ts` (new) | the one browser world (L11) | 16, 17, 21 to 25 |

## Waves (AGENTS.md parallel execution)

Redone for the scope change (2026-10-19). Dropped: Tasks 9, 12, 13 and 19.

| Wave | Tasks (each in its own worktree) | Status | Waits on |
|---|---|---|---|
| W1 | 1 | done | none |
| W2 | 2, 6, 7, 8 | 2 and 6 done; 7 and 8 in progress | 1 (Tasks 6, 7 and 8 fill in the inert fields Task 1 adds) |
| W3 | 3, 5, 10, 14, 15 | to do | 3, 5 and 14 need 2; 10 needs nothing beyond the base; 15 needs 7 and 8 |
| W4 | 4, 16, 18, 20 | to do | 4 needs 3; 16 needs 2 and 5; 18 needs 2 and 14; 20 needs 7 and 15 (the `m4s_rule_of_two` artifact is regenerated by 15, then 20) |
| W5 | 11, 17, 21, 22, 23, 24 | to do | 11: 4 and 14; 17: 3, 5 and 16; 21: 3, 5 and 16; 22: 16; 23: 5 and 16; 24: 3, 15 and 16 |
| W6 | 25 | to do | 21 (the Feed route and badge), 22, 23 and 24 (the pages its links open) |

The controller runs the full suite once per wave. After merge, the live week (roadmap 034) runs on Deliver; its results go in `docs/superpowers/followups/README.md`. Live check L-Pair is void (no Pair engine); B (031) writes its own.

Shared files that need fences:
- `core/runs.py`: Tasks 4, 6 (done), 7, 11, 14, 20
- `workflow/engine.py`: Tasks 4, 11
- `channels/render.py`: Tasks 4, 14, 18
- `app.py`: Tasks 3, 4
- `config.py`: Tasks 1 (done), 4, 18, 20
- `runtimes/base.py`: Tasks 1 (done), 6 (done), 7, 20
- `runtimes/policy.py`: Tasks 1 (done), 6 (done), 7, 20
- `runtimes/claude.py`: Tasks 6 (done), 7, 8, 20
- `runtimes/codex.py`: Tasks 6 (done), 8, 20
- `security/rule_of_two.py`: Tasks 6 (done), 15, 20
- `security/probe.py`: Tasks 15, 20
- `orchestrator/prompt.py`: Tasks 4, 22
- `workflow/core_steps.py`: Tasks 14, 18
- `doctor.py`: Tasks 15, 18, 20
- `attention_store.py`: Tasks 2 (done), 3
- `attention.py`: Tasks 2 (done), 11, 18
- `web/attention_api.py`: Tasks 3, 5
- `web-ui/src/api/queries.ts`: Tasks 16, 17, 21, 22, 23, 24
- `web-ui/src/App.tsx`: Tasks 21, 22, 23, 24
- `web-ui/src/styles.css`: Tasks 16, 17, 21 to 25
- `web-ui/src/live/LiveEvents.tsx`: Tasks 17, 21
- `web-ui/src/components/AppShell.tsx`: Tasks 17, 25
- `web/api.py`: Tasks 16, 17, 21, 22, 23, 24
- `tests/e2e/look_server.py`: Tasks 16, 17, 21 to 25
- the test config builders (`tests/conftest.py` and the E2E worlds' config writers): Task 20 (fenced `# Pair Task 20`)
- `HOW-IT-WORKS.md` and `switchboard/README.md`: every task

Sizes: T1 S (done), T2 M (done), T3 M, T4 M (fix 2 added, S8), T5 M, T6 M (done), T7 M, T8 M, T9 dropped, T10 S, T11 M, T12 dropped, T13 dropped, T14 M, T15 M, T16 M, T17 M, T18 M, T19 dropped, T20 M, T21 M, T22 M, T23 M, T24 M, T25 S.

---

### Task 1: Foundation: migration 20, `pair` settings, kind registration, Pair records

**Status: done** (5cc6a261..55bc031e, review clean). Kept exactly. Scope change (S1): no task builds `workflow/pair/kind.py` now, so the `KindNotBuilt` wait below stands until design B, and nothing creates a `pair` workflow; its records and settings are dormant.

**Files:**
- Modify:
  - `switchboard/src/switchboard/core/migrations.py`
  - `switchboard/src/switchboard/config.py`
  - `switchboard/src/switchboard/core/models.py`
  - `switchboard/src/switchboard/workflow/records.py`
  - `switchboard/src/switchboard/workflow/transitions.py`
  - `switchboard/src/switchboard/workflow/kinds.py`
  - `switchboard/src/switchboard/runtimes/base.py` (inert fields; fence `# Pair Task 1`)
  - `switchboard/src/switchboard/runtimes/policy.py` (inert parameters only)
  - `HOW-IT-WORKS.md` (new §3a stub)
  - `switchboard/README.md` (`pair:` keys)
- Create:
  - `switchboard/src/switchboard/workflow/pair/__init__.py`
  - `switchboard/src/switchboard/workflow/pair/records.py`
  - `switchboard/src/switchboard/runtimes/pair_context.py`
- Test:
  - `switchboard/tests/test_migration_20.py`
  - `switchboard/tests/e2e/test_pair_config.py`
  - artifact `switchboard/tests/e2e/artifacts/pair_config.e2e.json`

**Interfaces:**
- **Produces, migration 20.** Additive only.

  | Change | Columns or rule |
  |---|---|
  | `ALTER TABLE tasks ADD COLUMN acknowledged_at TEXT` | |
  | `pair_state` | `workflow_id` PK → `workflows`; `phase` CHECK `plan`/`code`; `round` INT 0; `round_cap` INT; `comment_reset_used` INT 0; `awaiting` CHECK `author`/`reviewer`/`operator`/`statements`/`publish`; `approved_round` INT; `pushback_round` INT; `nudges_json` `'{}'`; `statements_json` `'{}'`; `author_run_id`, `reviewer_run_id`, `reviewer_task_id`, `review_head_sha`, `approved_sha`, `approved_at`, `pr_number` INT, `pr_url`; `done_failures` INT 0; `updated_at` |
  | `pair_messages` | `id` PK; `workflow_id`; `seq` (UNIQUE with `workflow_id`); `phase`; `round`; `sender` CHECK `author`/`reviewer`/`operator`/`core`; `recipient` CHECK `author`/`reviewer`/`both`/`operator`/`none`; `kind` CHECK `message`/`verdict`/`nudge`/`statement`/`operator`/`escalation`/`done`/`core`; `verdict` CHECK `approve`/`changes`/`ready_for_review`/`agree`/`escalate` or NULL; `text`; `delivered_at`; `created_at` |
  | `attention_items` | `id` PK; `task_id`; `event_kind`; `key` UNIQUE; `decision` CHECK `interrupt`/`unread`/`drop`; `blocking` INT; `seeded` INT; `silent` INT; `message_id`; `sent_at`; `replaced_by`; `closed_at`; `created_at` |
  | `UNIQUE INDEX one_open_interrupt_per_task` | on `attention_items(task_id)` WHERE `decision='interrupt' AND closed_at IS NULL AND task_id IS NOT NULL` |
  | `INDEX attention_items_message` | on `attention_items(message_id)` |
  | `blocker_keys` | `workflow_id`, `key` (PK together); `packet_ref`; `sentence`; `first_cycle`; `last_cycle`; `seen` INT 1 |

- **Produces, `config.py`:**
  ```python
  class PairSettings(BaseModel):
      enabled: bool | None = None          # None: true on a laptop, false on a server
      default_for_intake: bool = True
      max_rounds: int = Field(default=5, ge=1, le=20)
  Settings.pair: PairSettings
  def pair_enabled(settings: Settings) -> bool
  # Config validator `_pair_not_on_server`: worker_user set and pair.enabled is True -> ValueError
  #   "pair.enabled: true is refused in server mode until per-task scoped tokens exist"
  ```
- **Produces, registration:**
  - `core.models.WORKFLOW_KINDS += ("pair",)`;
  - `records.STEP_KINDS += ("pair_plan", "pair_code", "published")` and `records.AGENT_KINDS += ("pair_plan", "pair_code")`;
  - `transitions.FIRST_STEPS += ("pair_plan",)`;
  - `kinds.KINDS["pair"] = "switchboard.workflow.pair.kind:PairKind"`, `KIND_STEPS["pair"] = ("pair_plan", "pair_code", "published")`, `FAILURE_ACTIONS["pair"] = ("retry_step", "cancel", "extend_budget")`, `PERSONA_SLOTS |= {"pair_plan": "author", "pair_code": "author"}`, `STEP_LABELS |= {"pair_plan": "Planning", "pair_code": "Coding", "published": "PR"}`;
  - `plan_gate` stays M4's step kind, and `PairKind.decide` raises it itself.
- **Produces, `workflow/pair/records.py`:**
  ```python
  PEER_MESSAGE_MAX_BYTES = 20 * 1024
  Phase = Literal["plan", "code"]; Role = Literal["author", "reviewer"]
  @dataclass(frozen=True) class PairState: ...   # one field per pair_state column; nudges: dict[str, int]; statements: dict[str, str]
  @dataclass(frozen=True) class PairMessage: ...  # one field per pair_messages column
  def create_state_tx(core: Core, wf_id: str, *, round_cap: int) -> PairState
  def get_state(core: Core, wf_id: str) -> PairState
  def update_state_tx(core: Core, wf_id: str, **cols: Any) -> PairState
  def append_message_tx(core: Core, wf_id: str, *, sender: str, recipient: str, kind: str,
                        text: str, verdict: str | None = None) -> PairMessage   # ValueError over 20 KB
  def undelivered(core: Core, wf_id: str, recipient: Role) -> list[PairMessage]
  def mark_delivered_tx(core: Core, message_id: str) -> None
  def conversation(core: Core, wf_id: str, *, phase: Phase | None = None) -> list[PairMessage]
  def state_for_run(core: Core, run_id: str) -> PairState | None
  ```
- **Produces, inert hooks (F1, F2).** Tasks 6, 7 and 8 run in parallel in W2 and share these signatures, so Task 1 adds them all with defaults and no behaviour. Tasks 6, 7 and 8 only fill them in:
  ```python
  # runtimes/pair_context.py (the one home of PairContext; Task 7 imports it)
  @dataclass(frozen=True) class PairContext:
      task_id: str; repo_slug: str; default_branch: str; pr_number: int | None
      cwd: Path; scratch: tuple[Path, ...]
  # runtimes/base.py
  RunSpec.pair_role: Literal["author", "reviewer"] | None = None
  RunSpec.pair: PairContext | None = None
  RunSpec.scratch_dirs: tuple[Path, ...] = ()
  async RuntimeCallbacks.pair_tool(run_id: str, name: str, body: dict[str, Any]) -> str   # default: raise NotImplementedError
  async RuntimeCallbacks.pair_push_scan(run_id: str) -> str | None                         # default: raise NotImplementedError
  # runtimes/policy.py
  decide(..., pair_tools: frozenset[str] = frozenset(), pair: PairContext | None = None,
         scratch: tuple[Path, ...] = ())            # no behaviour yet
  is_auto_allowed(..., *, scratch: tuple[Path, ...] = ())   # no behaviour yet
  ```
  Every `RuntimeCallbacks` method is `async`, so `pair_tool` and `pair_push_scan` are too.

  A `pair` workflow whose module `kind.py` is missing waits with `KindNotBuilt` ("workflow kind 'pair' could not be loaded") until Task 9 adds `kind.py`.

- [ ] **Step 1: Write the failing tests.**
  ```python
  # tests/test_migration_20.py  (failure modes: not additive, an index missing, a 19 DB not upgradable)
  def test_migration_20_from_19_adds_pair_and_attention_tables(tmp_path):
      conn = db_at_version(tmp_path, 19); migrate(conn)
      assert schema_version(conn) == 20
      assert {"pair_state", "pair_messages", "attention_items", "blocker_keys"} <= tables(conn)
      assert "acknowledged_at" in columns(conn, "tasks")
  def test_one_open_interrupt_per_task(tmp_path):
      insert_item(conn, task="t1", decision="interrupt")
      with pytest.raises(sqlite3.IntegrityError): insert_item(conn, task="t1", decision="interrupt", key="k2")
  # tests/e2e/test_pair_config.py
  def test_pair_enabled_defaults_and_server_refusal(tmp_path):
      assert pair_enabled(laptop_config().settings) is True
      assert pair_enabled(server_config().settings) is False
      out = run_cli(["doctor"], config=server_config(pair={"enabled": True}))
      assert "pair.enabled: true is refused in server mode" in out.stderr
      assert laptop_config().settings.pair.max_rounds == 5
      write_artifact("pair_config", {...})
  def test_append_message_refuses_over_20kb(core):
      with pytest.raises(ValueError, match="20 KB"): append_message_tx(core, wf, sender="author",
          recipient="reviewer", kind="message", text="x" * (20 * 1024 + 1))
  ```
- [ ] **Step 2: Run them to see them fail.** Run `uv run pytest -q tests/test_migration_20.py tests/e2e/test_pair_config.py`. Expected: FAIL, with `schema_version == 19` and `AttributeError: 'Settings' object has no attribute 'pair'`.
- [ ] **Step 3: Implement** the migration, the settings, the registration and `pair/records.py` as above.
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/test_migrations.py tests/test_config.py tests/test_policy.py tests/e2e/test_m4s_tools.py` (still green: the inert defaults change no behaviour).
- [ ] **Step 5: Commit** `feat(switchboard): migration 20, pair settings and records (Pair Task 1)`.

### Task 2: The attention gate core

**Status: done** (55bc031e..dce3af68, review clean). Kept exactly. Its open ledger notes route to Task 3 (one daemon `Presence`). Task 11 adds `run.account_moved` and Task 18 the `config_error` kinds, each in a fenced block (S5).

**Files:**
- Create:
  - `switchboard/src/switchboard/attention.py`
  - `switchboard/src/switchboard/attention_store.py`
- Test:
  - `switchboard/tests/test_attention_rules.py` (includes `test_every_emitted_kind_is_classified`)
  - `switchboard/tests/test_attention_store.py`
- Modify:
  - `HOW-IT-WORKS.md` (§5b)

**Interfaces:**
- **Produces, `attention.py`** (pure: no I/O, no clock):
  ```python
  BURST_SECONDS = 30
  INTERRUPT_KINDS: frozenset[str] = {
      "pair.plan_ready", "deliver.plan_approval", "plan_mode.ready", "budget.cap",
      "permission.asked", "decision.asked", "routine.escalated", "gate.grant",
      "gate.helper_proposal", "gate.linear_held", "pair.escalation", "agent.escalate",
      "deliver.stuck_repeat", "pr.ready", "review.ready", "task.stopped", "stall.second",
      "crash.second", "pr.merged", "prwatch.closed", "prwatch.needs_operator",
      "advice.change", "chat.reply"}
  UNREAD_KINDS: frozenset[str] = {
      "pair.peer_message", "pair.round", "pair.quiet", "run.turn_finished", "stall.first",
      "crash.first", "pair.account_moved", "pair.crash_resumed", "pair.scan_note",
      "capacity.waiting", "helper.result", "improve.finding",
      "improve.digest", "prwatch.update", "merge_next.drafted", "chat.relay"}
  SILENT_KINDS = frozenset({"pr.merged"})
  CLOSE_EXEMPT = frozenset({"pr.merged", "task.stopped", "pr.ready", "review.ready"})
  @dataclass(frozen=True) class Event:
      kind: str; key: str; task_id: str | None; at: datetime
      seeded: bool = False; blocking: bool = False; pr_state: str | None = None
  @dataclass(frozen=True) class TaskFacts:
      status: str | None; acknowledged_at: datetime | None
      focused: bool | None; last_push_at: datetime | None; open_interrupt_key: str | None
  @dataclass(frozen=True) class Interrupt: push: Literal["now", "hold", "none"]; silent: bool; replaces: str | None
  @dataclass(frozen=True) class Unread: pass
  @dataclass(frozen=True) class Drop: reason: str
  def decide(event: Event, task: TaskFacts | None, now: datetime) -> Interrupt | Unread | Drop
  def push_now(task: TaskFacts | None, now: datetime) -> Literal["now", "hold"]
  ```
  `decide`'s rules, first match wins:
  1. Task `done` or `cancelled` and the kind is not in `CLOSE_EXEMPT`: `Drop("closed")`.
  2. `pr.ready` with `pr_state` MERGED or CLOSED: `Drop("pr_ended")`.
  3. Seeded (replayed at startup; restored state is never news):
     - and blocking: `Interrupt(push="none")`;
     - otherwise: `Drop("seeded")`, for every kind.
  4. Blocking, or the kind is in `INTERRUPT_KINDS`, or the kind is unknown (logged): `Interrupt(push=push_now(task, now), silent=kind in SILENT_KINDS, replaces=task.open_interrupt_key if task else None)`. `task` is `None` for task-less kinds such as `chat.reply`.
  5. Otherwise: `Unread`.

  `push_now`:
  - `focused is True`: `"hold"`;
  - `last_push_at` within 30 s: `"hold"` (merged later);
  - otherwise `"now"`. Unknown presence (`None`) is `"now"`.
- **Produces, `attention_store.py`:**
  ```python
  @dataclass(frozen=True) class Item:
      id: str; task_id: str | None; kind: str; key: str; decision: str; blocking: bool
      seeded: bool; silent: bool; message_id: str | None; sent_at: str | None; closed_at: str | None
  def owner_task(core: Core, task_id: str | None) -> str | None     # a Pair reviewer child -> its Pair task
  def task_facts(core: Core, task_id: str | None, now: datetime, presence: "Presence") -> TaskFacts | None
  def record_tx(core: Core, event: Event, *, message_id: str | None = None) -> Item  # INSERT OR IGNORE by key; replaces the task's open interrupt
  def gate(core: Core, event: Event, *, message_id: str | None = None) -> Item       # record_tx in its own tx
  def item_for_message(core: Core, message_id: str) -> Item | None
  def mark_sent(core: Core, item_id: str, at: datetime) -> None
  def held(core: Core, task_id: str) -> list[Item]        # open interrupts not sent
  def acknowledge(core: Core, task_id: str, now: datetime) -> None  # acknowledged_at; closes Unread items <= now
  def unread_tasks(core: Core) -> set[str]
  def close_for_task_tx(core: Core, task_id: str, why: str) -> None
  class Presence:   # in memory, per daemon
      def focus(self, stream_id: str, task_id: str | None) -> list[str]   # returns tasks that lost focus
      def drop(self, stream_id: str) -> list[str]
      def focused(self, task_id: str) -> bool | None                       # None: no stream connected
  ```

- [ ] **Step 1: Write the failing tests.** The docstring of `test_attention_rules.py` lists the failure modes: a blocking item that never pushes; a closed task's item that still pushes; a merged PR still shown as Ready; a seeded item pushed; the burst window off by one; focus treated as permanent.
  ```python
  @pytest.mark.parametrize("kind,blocking,want", [*((k, False, Interrupt) for k in INTERRUPT_KINDS),
                                                  *((k, False, Unread) for k in UNREAD_KINDS)])
  def test_every_rule_in_the_table(kind, blocking, want): assert isinstance(decide(ev(kind), open_task(), T0), want)
  def test_blocking_events_are_never_unread_or_dropped():       # Review Focus 1
      for kind in UNREAD_KINDS | {"made.up"}:
          d = decide(ev(kind, blocking=True), open_task(focused=True), T0)
          assert isinstance(d, Interrupt) and d.push == "hold"
          d = decide(ev(kind, blocking=True, seeded=True), open_task(), T0)
          assert isinstance(d, Interrupt) and d.push == "none"
  def test_closed_task_drops_except_final_outcomes():
      assert decide(ev("pair.peer_message"), task(status="done"), T0) == Drop("closed")
      assert isinstance(decide(ev("pr.merged"), task(status="done"), T0), Interrupt)
  def test_ready_item_for_merged_pr_drops(): assert decide(ev("pr.ready", pr_state="MERGED"), open_task(), T0) == Drop("pr_ended")
  def test_burst_window_30s():
      assert push_now(open_task(last_push_at=T0), T0 + timedelta(seconds=29)) == "hold"
      assert push_now(open_task(last_push_at=T0), T0 + timedelta(seconds=30)) == "now"
  def test_unknown_presence_sends(): assert push_now(open_task(focused=None), T0) == "now"
  def test_silent_merged(): assert decide(ev("pr.merged"), open_task(), T0).silent is True
  def test_seeded_non_blocking_is_dropped_for_every_kind():
      for kind in INTERRUPT_KINDS | UNREAD_KINDS: assert decide(ev(kind, seeded=True), open_task(), T0) == Drop("seeded")
  def test_task_less_interrupt_has_no_replaces():
      d = decide(ev("chat.reply", task_id=None), None, T0); assert isinstance(d, Interrupt) and d.replaces is None
  def test_every_emitted_kind_is_classified():          # R9 guard: no task adds a kind without classifying it
      kinds = ast_literal_kinds(SRC, calls={"Event", "record_tx", "gate"}); assert kinds <= INTERRUPT_KINDS | UNREAD_KINDS
  # tests/test_attention_store.py (real Core on a tmp DB)
  def test_one_item_per_task_newer_interrupt_replaces(core):
      a = gate(core, ev("decision.asked", key="q:1", task_id=t)); b = gate(core, ev("pr.ready", key="pr:1", task_id=t))
      assert get(core, a.id).replaced_by == b.id and open_interrupts(core, t) == [b.id]
  def test_same_key_twice_is_one_item(core): assert gate(core, e).id == gate(core, e).id
  def test_viewing_acknowledges(core):
      gate(core, ev("pair.round", task_id=t)); acknowledge(core, t, T1); assert t not in unread_tasks(core)
  def test_reviewer_child_maps_to_pair_task(core): assert owner_task(core, child) == pair_task
  ```
- [ ] **Step 2: Run them to see them fail.** Run `uv run pytest -q tests/test_attention_rules.py tests/test_attention_store.py`. Expected: FAIL with `ModuleNotFoundError: switchboard.attention`.
- [ ] **Step 3: Implement** both modules with the signatures above.
- [ ] **Step 4: Run them to pass.** Then run `uv run ruff check .`.
- [ ] **Step 5: Commit** `feat(switchboard): the attention gate core (Pair Task 2)`.

### Task 3: Telegram through the gate: one `post`, burst merge, focus hold, silent merge notice

**Files:**
- Modify:
  - `switchboard/src/switchboard/channels/telegram.py`
  - `switchboard/src/switchboard/channels/telegram_api.py`
  - `switchboard/src/switchboard/prwatch/notices.py`
  - `switchboard/src/switchboard/attention_store.py` (`event_for_question`)
  - `switchboard/src/switchboard/app.py` (`post_watch_notice`, `Presence` construction, blur flush, mount `attention_api`)
  - `switchboard/src/switchboard/web/stream.py` (first frame `hello`; `Presence.drop` on close)
  - `HOW-IT-WORKS.md` (§5b)
- Create:
  - `switchboard/src/switchboard/web/attention_api.py` (`POST /api/focus`; Task 5 adds `ack`)
- Test:
  - `switchboard/tests/test_telegram_gate_guard.py`
  - `switchboard/tests/e2e/test_attention_telegram.py`
  - artifact `attention_telegram.e2e.json`

**Interfaces:**
- **Consumes:** `attention_store.gate`, `record_tx`, `item_for_message`, `held`, `mark_sent`, `Presence`, `attention.push_now`.
- **Produces:**
  ```python
  # TelegramChannel
  def post(self, text: str, *, item: Item, buttons: Buttons | None = None,
           message_id: str | None = None, reply_to: int | None = None) -> None
      # item is keyword-only and required; Drop/Unread items are never queued; push "hold" parks the text
      # per task and re-checks on a 30 s timer (one merged message: texts joined by "\n\n",
      # buttons of the newest); Interrupt(push="none") is never queued.
  def _enqueue(self, out: Outgoing) -> None          # the only writer of self._outbox
  def flush_held(self, task_id: str) -> None         # called by app on Presence blur
  async def send_to_user(self, text: str, kind: str | None = None, *, wake: str | None = None) -> None
      # wake == "user_message" -> event "chat.reply", else "chat.relay"
  Outgoing.silent: bool = False                      # -> disable_notification=True
  # telegram_api.TelegramApi.send_message(..., disable_notification: bool = False)
  # prwatch.notices.Poster = Callable[[str, list[Button]], None] unchanged; notify_once_tx and
  #   record_notice_tx now call attention_store.record_tx(core, Event(kind, ...), message_id=...)
  #   (merged -> "pr.merged", closed -> "prwatch.closed", parked past deadline -> "prwatch.needs_operator",
  #    other keys -> "prwatch.update")
  def event_for_question(core: Core, q: Question) -> Event   # attention_store: blocking=True for every pending question
  # web/stream.py: first frame `event: hello\ndata: {"stream_id": "<id>"}`; Presence.drop(stream_id) on close
  #   (the dropped tasks go to flush_held)
  # web/attention_api.py: POST /api/focus  {"stream_id": str, "task_id": str | null} -> 204   # Presence.focus(...)
  ```
  Task 3 owns `Presence` on `app.py`, the stream frame and the focus route, so `w.open_stream` and `w.close_stream` work in this task. Task 5 only adds `ack` to `attention_api.py`.
- **Listener mapping** (inside `telegram.py`):

  | Listener kind | Event |
  |---|---|
  | `capacity_out` | `capacity.waiting` |
  | `grant_proposed` | `gate.grant` |
  | `helper_proposed` | `gate.helper_proposal` |
  | `approval_always` | `chat.reply` |
  | `question`, `workflow_question`, `question_escalated` | `event_for_question` |
  | `post_recorded(message_id)` | `item_for_message(message_id)`; no item: Interrupt, logged (R9) |

  `resend_undelivered` re-sends only interrupt items with `sent_at IS NULL` that are not seeded (R8).

- [ ] **Step 1: Write the failing tests.**
  ```python
  # tests/test_telegram_gate_guard.py (failure modes: a new caller posts around the gate; a post
  # without an item; a direct outbox write)
  def test_post_requires_an_item():
      sig = inspect.signature(TelegramChannel.post)
      assert sig.parameters["item"].kind is KEYWORD_ONLY and sig.parameters["item"].default is _empty
  def test_no_notify_path_bypasses_the_gate():
      calls = ast_calls(SRC, attrs={"_outbox", "_enqueue", "send_message"})
      assert {c.where for c in calls} <= {"TelegramChannel._enqueue", "TelegramChannel._send",
                                          "TelegramChannel.post", "TelegramChannel.listener:collapse"}
      for fn in ast_functions_calling(SRC, "_record_message_tx", first_arg="core_to_user"):
          assert calls_any(fn, {"record_tx", "gate"}), fn.where
  # tests/e2e/test_attention_telegram.py (M4RWorld + telegram fake)
  def test_burst_merges_within_30s(w):  # two interrupts for one task 10 s apart -> 1 message, then
      assert len(w.telegram_texts()) == 1; w.tick(seconds=30); assert "\n\n" in w.telegram_texts()[-1]
  def test_focus_holds_then_pushes_when_the_stream_closes(w):   # Review Focus 1
      sid = w.open_stream(focus=task); raise_gate(w, task); assert w.telegram_texts() == []
      w.close_stream(sid); w.settle(); assert len(w.telegram_texts()) == 1
  def test_restart_sends_no_seeded_and_resends_unsent_once(w):
      w.restart(); assert new_texts(w) == []        # nothing replayed
      unsent = gate_without_send(w); w.restart(); assert new_texts(w) == [unsent.text]
  def test_merged_notice_is_silent(w): assert w.telegram_sent[-1]["disable_notification"] is True
  def test_drop_and_unread_never_reach_telegram(w): ...
  ```
- [ ] **Step 2: Run them to see them fail.** Expected: `KeyError: 'item'` for the signature, and failed message counts (two messages sent, no hold).
- [ ] **Step 3: Implement.**
  - Rename the internal queue writer to `_enqueue`.
  - Route every existing sender through `post(item=...)`.
  - Add the held map and the 30 s timer: `loop.call_later(BURST_SECONDS - elapsed, ...)`.
  - On blur, `app.py` calls `telegram.flush_held(task_id)` for each task `Presence.focus()` or `drop()` returns.
- [ ] **Step 4: Run them to pass.** Run every Telegram suite: `uv run pytest -q tests/e2e -k "telegram or rp_ or chat_approvals or p2_"`. Rewrite artifacts only where a send moved from Telegram to the web on purpose, and list each in the report.
- [ ] **Step 5: Commit** `feat(switchboard): every Telegram send passes the attention gate (Pair Task 3)`.

### Task 4: Other notify paths and noise fixes 2, 7, 8, 9, 10, 11

Wave W4: needs Task 3. Scope change (S8): noise fix 2 (the Miner's pattern-key merge) moved here from dropped Task 12; Improve findings keep starting Deliver tasks.

**Files:**
- Modify:
  - `switchboard/src/switchboard/orchestrator/agent.py` (relay events; skip the wake for a turn the operator started)
  - `switchboard/src/switchboard/orchestrator/prompt.py` (answer product-capability questions)
  - `switchboard/src/switchboard/app.py` (`send_to_user` passes the wake kind)
  - `switchboard/src/switchboard/core/runs.py` (`send(... source=...)` records `run.turn_source`)
  - `switchboard/src/switchboard/core/stalls.py` and `workflow/engine.py:2195` and `core/runs.py:2758` (first stall recorded on the web as `stall.first`)
  - `switchboard/src/switchboard/config.py` (`HeartbeatSettings.notify_first_stall` default `False`)
  - `switchboard/src/switchboard/improve/proposals.py` (`weekly_digest`)
  - `switchboard/src/switchboard/improve/miner.py` and `improve/store.py` (pattern-key merge, fix 2)
  - `switchboard/src/switchboard/jobs/cache_ttl_job.py`
  - `switchboard/src/switchboard/channels/render.py` (`_routine_parts`; failure `error_kind` words at `:289`)
  - `switchboard/README.md` (`heartbeat.notify_first_stall` default is now `false`)
  - `HOW-IT-WORKS.md` (§5b)
- Test:
  - `switchboard/tests/e2e/test_attention_callers.py`
  - artifact `attention_callers.e2e.json`
  - `switchboard/tests/e2e/test_improve_merge.py` (the P5a world, `p5a_harness.py`), artifact `improve_merge.e2e.json`

**Interfaces:**
- **Produces:**
  ```python
  # orchestrator/agent.py
  def started_by_operator(core: Core, run_id: str) -> bool   # newest run.turn_source since the last idle == "operator"
  # _describe("run_idle") returns None when started_by_operator(...)
  # improve/proposals.py
  def weekly_digest(core: Core) -> str | None   # counts findings with state 'new' AND created_at > last digest's
                                                # time (kv DIGEST_KEY + previous week); None when 0; "minutes"
                                                # clause only when > 0; recorded as event "improve.digest"
  # improve/miner.py (fix 2)
  #   Pattern.pattern_key -> "readonly_run" for type readonly_run, else type + shape;
  #   fingerprint = sha1(pattern_key); store.upsert_finding_tx merges evidence session ids into a 'new' finding
  # jobs/cache_ttl_job.py: run(...) notifies only when cache_ttl.recommend(report)[0] is True,
  #   as event "advice.change"
  # render.py
  ERROR_WORDS = {"cycle_cap": "hit its correction limit", "blockers": "the builder is blocked",
                 "stuck_repeat": "is stuck on the same issue", "run_stopped": "stopped", "crash": "stopped after an error"}
  ```
  - Escalated routine question: headline `<orchestrator note>`, then `Question: …` behind the link, without the word "Routine".
  - Relay: `orchestrator.agent` passes `wake=event.kind` to `send_to_user`. A non-user wake is `chat.relay` (Unread, web only; R16).
  - First stall: `stalls.notice` rows are channel `web` with event `stall.first`.

- [ ] **Step 1: Write the failing tests.**
  ```python
  def test_operator_message_to_a_run_wakes_no_echo(w):        # fix 8
      run = manual_run(w); w.api("POST", f"/api/runs/{run}/send", {"text": "ok whats next?"})
      w.fake("claude").finish(run); w.settle(); assert w.brain.prompts() == []
      other = manual_run(w); w.fake("claude").finish(other); w.settle(); assert len(w.brain.prompts()) == 1   # positive control: a non-operator idle still wakes
  def test_first_stall_is_web_only_second_interrupts(w):      # fix 9
      stall_twice(w); assert [t for t in w.telegram_texts() if "stalled" in t] == [SECOND_STALL_TEXT]
  def test_digest_counts_only_new_since_last(w):              # fix 10
      seed_findings(w, n=9, at=WEEK1); run_digest(w, at=WEEK1); run_digest(w, at=WEEK2)
      assert digest_texts(w) == ["This week: 9 new improvement ideas (est. $… saved a week). Open Improve to choose."]
      assert "0 minutes" not in digest_texts(w)[0]
  def test_cache_ttl_keep_sends_nothing_change_sends_one(w):   # fix 11
      run_cache_ttl(w, recommend=(False, "keep 5m")); assert notices(w) == []
      run_cache_ttl(w, recommend=(True, "use 1h")); assert [n["kind"] for n in notices(w)] == ["advice.change"]   # positive control
  def test_escalated_routine_headline_is_the_note(w):         # fix 7
      text = escalate_routine(w, note="Core cannot run pnpm here; waive it or add it."); 
      assert text.splitlines()[0].startswith("Core cannot run pnpm") and "Routine question" not in text
  def test_relay_from_a_non_user_wake_is_web_only(w): ...
  # tests/e2e/test_improve_merge.py
  def test_ten_readonly_sessions_make_one_finding(w):                        # fix 2
      mine(w, sessions=10, pattern="readonly_run"); f = findings(w); assert len(f) == 1 and len(f[0]["evidence"]["sessions"]) == 10
      mine(w, sessions=2, pattern="readonly_run"); assert len(findings(w)) == 1
      mine(w, sessions=1, pattern="other_shape"); assert len(findings(w)) == 2      # positive control: a new pattern is a new finding
  ```
- [ ] **Step 2: Run them to see them fail.** Expected: a brain prompt recorded, two stall texts, `9 new` then `9 new` again, a cache note posted, the `Routine question:` headline, and ten findings for ten read-only sessions.
- [ ] **Step 3: Implement** the changes listed above.
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/e2e -k "m4r_hang or m4s_relay or p5a or p1_cache_ttl or rp_"`. Rewrite the stall, digest and P5a miner artifacts on purpose and name them in the report.
- [ ] **Step 5: Commit** `fix(switchboard): quiet relays, first stalls, digest and cache-TTL notes; plain escalations; Miner merges by pattern (Pair Task 4)`.

### Task 5: Inbox, Home and acknowledgment through the gate (noise fixes 5, 6)

Wave W3: needs Task 2. Scope change (S9): the Moving rows carry the Deliver step and cycle, not Pair's phase and round; the tests use `M4RWorld` Deliver tasks only.

**Files:**
- Modify:
  - `switchboard/src/switchboard/inbox.py`
  - `switchboard/src/switchboard/web/home_api.py`
  - `switchboard/src/switchboard/web/workflow_api.py`
  - `switchboard/src/switchboard/web/attention_api.py` (Task 3 creates it with `POST /api/focus`; add `ack`, fenced)
  - `HOW-IT-WORKS.md` (§5b)
- Test:
  - `switchboard/tests/e2e/test_attention_inbox.py`
  - artifact `attention_inbox.e2e.json`

**Interfaces:**
- **Consumes:** `attention.decide`, `attention_store.task_facts`, `acknowledge`, `unread_tasks`, `Presence` (Task 2), `event_for_question` (Task 3). The `Presence` instance on `app.py`, the stream `hello` frame and `POST /api/focus` are Task 3's; Task 5's tests pass an empty `Presence()`.
- **Produces:**
  ```python
  # inbox.py
  def event_of(item: InboxItem, core: Core) -> Event       # question items: call attention_store.event_for_question (one mapping, F19);
                                                           # only the non-question Inbox kinds are mapped here; blocking for approval/stuck
  def _all(core, now, *, needs_only=False) -> list[InboxItem]  # Drop removed; Unread removed (dot instead);
                                                               # newest Interrupt kept per task_id
  # web/workflow_api.delivered(): skips tasks done/cancelled and workflows whose pr_watch stopped merged|closed
  # web/attention_api.py
  POST /api/tasks/{task_id}/ack -> {"acknowledged_at": str}    # acknowledge(); clears Plan ready (fix 6)
  # web/home_api: HomeOut.needs_you only Interrupt items; HomeOut.moving rows gain
  #   step: str | None (the open step's `stalls.step_label(kind)`: "Plan", "Build", "Review", ...),
  #   cycle: int | None (`workflows.cycles_used` while the step is build or review; None otherwise),
  #   age_seconds: int; task rows gain unread: bool
  #   (Task 5 owns this backend; Task 17 only consumes it)
  ```

- [ ] **Step 1: Write the failing tests.**
  ```python
  def test_ready_item_drops_when_pr_merged(w):                                                          # fix 5
      deliver_to_pr(w); assert ready_keys(w) == [pr_key(w)]; merge(w); assert ready_keys(w) == []   # positive control first
  def test_plan_ready_clears_on_view_and_stays_cleared(w):                                              # fix 6
      plan_ready(w); w.api("POST", f"/api/tasks/{t}/ack"); chat_with_run(w); assert "finished:" not in keys(w)
  def test_one_item_per_task_on_home(w): two_questions_same_task(w); assert len(home(w)["needs_you"]) == 1
  def test_unread_shows_as_dot_not_card(w):
      turn_finished_event(w); assert home(w)["needs_you"] == [] and task_row(w)["unread"] is True   # run.turn_finished: Unread
      w.api("POST", f"/api/tasks/{t}/ack"); assert task_row(w)["unread"] is False
  def test_closed_task_items_drop(w): ...
  def test_moving_row_shows_step_and_cycle(w):
      second_correction_cycle(w); row = moving_row(w); assert row["step"] == "Build" and row["cycle"] == 2
  ```
- [ ] **Step 2: Run them to see them fail.** Expected: the merged PR still listed, `finished:` back after the chat, two cards, and no `unread` key.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/e2e/test_rp_inbox.py tests/e2e/test_p2e_home.py`.
- [ ] **Step 5: Commit** `feat(switchboard): Inbox and Home through the attention gate; view acknowledges (Pair Task 5)`.

### Task 6: Pair worker tools (`send_to_peer`, `verdict`, `done`, `linear_read`, `linear_comment`)

**Status: done** (55bc031e..a84cd29d, review clean). Kept exactly, as a **dormant building block for design B** (roadmap 031): `RunManager.pair` stays `None`, and `_spec` finds no `pair_state` row, so no run gets `pair_role`. The ledger's "carry to Task 9" notes go to B. Where the text below says Task 9 exercises a path, read: B will.

**Files:**
- Modify:
  - `switchboard/src/switchboard/runtimes/worker_tools.py`
  - `switchboard/src/switchboard/runtimes/base.py` (fills in the inert Task 1 fields; fenced)
  - `switchboard/src/switchboard/runtimes/claude.py`
  - `switchboard/src/switchboard/runtimes/codex.py`
  - `switchboard/src/switchboard/runtimes/policy.py` (a fenced body branch only; the `pair_tools` parameter exists from Task 1)
  - `switchboard/src/switchboard/runtimes/fake.py`
  - `switchboard/src/switchboard/core/runs.py`
  - `switchboard/src/switchboard/security/rule_of_two.py` (`WORKER_DYNAMIC_TOOLS`)
  - `HOW-IT-WORKS.md` (§3a)
- Create:
  - `switchboard/src/switchboard/workflow/pair/linear_tools.py`
- Test:
  - `switchboard/tests/e2e/test_pair_tools.py`
  - artifact `pair_tools.e2e.json`

**Interfaces:**
- **Produces:**
  ```python
  # worker_tools.py
  PEER_TOOL, VERDICT_TOOL, DONE_TOOL = "send_to_peer", "verdict", "done"
  LINEAR_READ_TOOL, LINEAR_COMMENT_TOOL = "linear_read", "linear_comment"
  AUTHOR_TOOLS = (PEER_TOOL, VERDICT_TOOL, DONE_TOOL, LINEAR_READ_TOOL, LINEAR_COMMENT_TOOL)
  REVIEWER_TOOLS = (PEER_TOOL, VERDICT_TOOL)
  AUTHOR_VERDICTS = ("ready_for_review", "agree", "escalate"); REVIEWER_VERDICTS = ("approve", "changes", "escalate")  # R21
  PAIR_TOOL_IDS = frozenset(f"mcp__{SERVER}__{t}" for t in AUTHOR_TOOLS)
  def pair_body(name: str, role: str, args: Any) -> dict[str, Any]   # ValueError: unknown tool for role,
      # verdict kind not in the role's list, text > 20 KB, done.pr_url not a https://github.com/<o>/<r>/pull/<n>
  PairCall = Callable[[str, dict[str, Any]], Awaitable[str]]          # (name, body) -> text for the agent
  def build_worker_server(ask: Ask | None, request: Request | None = None,
                          pair: PairCall | None = None, pair_tools: tuple[str, ...] = ()) -> McpSdkServerConfig
  def codex_pair_tools(role: str) -> list[dict[str, Any]]            # DynamicToolSpec per REVIEWER_TOOLS
  # base.py: RunSpec.pair_role, RunSpec.pair and async RuntimeCallbacks.pair_tool(run_id, name, body) -> str
  #   exist from Task 1 (inert); Task 6 fills them in: the Claude and Codex runtimes await callbacks.pair_tool
  # core/runs.py
  class PairHandler(Protocol):
      async def handle_tool(self, run_id: str, name: str, body: dict[str, Any]) -> str: ...
      async def on_idle(self, run_id: str) -> bool: ...                 # True: Pair handled the idle
      async def on_failed(self, run: Run, error_kind: str, detail: str) -> bool: ...
      async def on_stall(self, run: Run, verdict: Any) -> bool: ...
  RunManager.pair: PairHandler | None = None
  async def RunManager.pair_tool(self, run_id: str, name: str, body: dict[str, Any]) -> str
      # linear_* -> linear_tools.handle; else self.pair.handle_tool; RunClosed -> worker_tools.STOPPED
  # _spec: pair_role from pair_state (author_run_id / reviewer_run_id); author: helper_tool=True; and it builds
  #   RunSpec.pair (PairContext: task id, repo slug, default branch, current pr_number from pair_state, cwd,
  #   scratch) at run start. Each phase starts fresh runs (R14), so pr_number is current
  # workflow/pair/linear_tools.py
  async def handle(core: Core, config: Config, run: Run, name: str, body: dict) -> str
      # read: LinearClient.issue(ref) fenced "linear_issue_untrusted"; comment: LinearOutbox op kind "comment"
  # policy.decide: the `pair_tools` parameter exists from Task 1; Task 6 adds a fenced branch that allows an id
  #   in PAIR_TOOL_IDS only when served
  # fake.FakeRuntime.call_pair_tool(run_id, name, args) -> str
  ```

- [ ] **Step 1: Write the failing tests.**
  ```python
  def test_author_server_lists_exactly_its_tools(w):             # M4SWorld capture
      opts = w.claude_client(author_run).options
      assert tool_names(opts.mcp_servers["switchboard_worker"]) == {"send_to_peer", "verdict", "done",
                                        "request_agent", "linear_read", "linear_comment"}
  def test_codex_reviewer_registers_peer_and_verdict_only(w):
      assert dynamic_tool_names(w, reviewer_thread) == ["send_to_peer", "verdict"]
  def test_reviewer_cannot_call_done_or_author_verdicts(w):
      assert "invalid" in call(w, reviewer, "done", {"pr_url": PR})
      assert "invalid" in call(w, reviewer, "verdict", {"kind": "agree", "text": ""})
  def test_message_over_20kb_is_refused_not_cut(w):
      out = call(w, author, "send_to_peer", {"text": "x" * (20 * 1024 + 1)}); assert "20 KB" in out
  def test_repo_server_named_like_ours_is_never_auto_allowed(w): ...
  def test_linear_read_is_core_run_and_fenced(w): assert "<<<DATA linear_issue_untrusted" in call(w, author, "linear_read", {"ref": "ENG-1"})
  ```
- [ ] **Step 2: Run them to see them fail.** Expected: `KeyError: 'switchboard_worker'` or a missing tool.
Task 6 runs before the Pair kind exists, so its scenarios start the real runtimes with a hand-built `RunSpec(pair_role=...)` (the field exists from Task 1). `_spec` sets `pair_role` and `pair` from `pair_state` here too, and Task 9's scenarios exercise that path.

- [ ] **Step 3: Implement.** Mirror the `request_agent` plumbing at `claude.py:432` and the `codex.py:963` dynamic-tool registration and dispatch (`:1354`).
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/e2e/test_p2c_tool.py tests/e2e/test_m4s_mcp.py tests/test_rule_of_two.py`.
- [ ] **Step 5: Commit** `feat(switchboard): Pair worker tools on the worker server and Codex (Pair Task 6)`.

### Task 7: The Pair author's guards: push, gh, scan, scratch (noise fix 4)

**Status: in progress** (implemented 56a40278; review fix round 1 running). Kept. The guards and the push scan act only on a run with `RunSpec.pair_role == "author"`, which no production path sets in this build (S2), so they ship dormant for B and are proven in `PairGuardWorld` with a hand-built spec. The scratch auto-allow (noise fix 4) is live for every Deliver and manual run. `pair_harness.py` holds `PairGuardWorld` only: no later task extends it. The ledger's Task 9 carry (`gitops.fetch_target`, so `refs/switchboard/target/<default>` exists before a scan) goes to B.

**Files:**
- Create:
  - `switchboard/src/switchboard/runtimes/pair_guard.py`
- Modify:
  - `switchboard/src/switchboard/runtimes/approval_kind.py`
  - `switchboard/src/switchboard/runtimes/policy.py` (fenced body branches only; the `pair`, `scratch` parameters exist from Task 1)
  - `switchboard/src/switchboard/runtimes/claude.py`
  - `switchboard/src/switchboard/runtimes/base.py` (use of `scratch_dirs` and `pair_push_scan`; fenced, the fields exist from Task 1)
  - `switchboard/src/switchboard/core/workspace_env.py`
  - `switchboard/src/switchboard/core/runs.py` (`pair_push_scan`)
  - `HOW-IT-WORKS.md` (§3a)
- Test:
  - `switchboard/tests/e2e/pair_harness.py` (`PairGuardWorld`, built on `M4SWorld`)
  - `switchboard/tests/e2e/test_pair_guards.py`
  - artifact `pair_guards.e2e.json`

**Interfaces:**
- **Produces:**
  ```python
  # approval_kind.py
  def split_commands(command: Any) -> list[list[str]] | None   # words per segment after _lex/_segments,
      # wrappers (env, timeout, nice, nohup, time, command, stdbuf) and `cd` segments kept;
      # None when an expansion, subshell, heredoc or `sh -c` makes the command unreadable
  # pair_guard.py
  from switchboard.runtimes.pair_context import PairContext   # defined in Task 1; do not redefine it here
  @dataclass(frozen=True) class GuardResult:
      verdict: Literal["allow", "deny", "not_mine"]; reason: str; push: bool = False
  def check_command(command: str, ctx: PairContext) -> GuardResult
      # unreadable and mentions git/gh -> deny; any segment git push -> check_git_push; gh -> check_gh
  def check_git_push(args: list[str], ctx: PairContext) -> GuardResult
  def check_gh(args: list[str], ctx: PairContext) -> GuardResult
  # workspace_env.py
  def scratch_dirs(cwd: Path, config_dir: Path, session_id: str | None, tmpdir: Path) -> tuple[Path, ...]
      # <cwd>/.switchboard, the run's TMPDIR, <config_dir>/projects/<encoded cwd>/<session_id>,
      # <tmpdir>/claude-<uid>/<encoded cwd>/<session_id>
  # policy.py
  # signatures exist from Task 1 (is_auto_allowed(..., *, scratch=()), decide(..., pair=None, scratch=())):
  #   Task 7 adds only fenced body branches, never a signature change
  def can_use_tool(...) -> PermissionResult    # a result object with .behavior and .message
  DENY_PAIR_OUTSIDE = "outside the worktree and the run's scratch dir: denied for Pair agents"
  DENY_PAIR_ASK = "Pair agents never ask the operator: send_to_peer, or verdict(escalate)"
  # core/runs.py
  async def RunManager.pair_push_scan(self, run_id: str) -> str | None   # deny reason "<file>:<line> …"
      # merge-base(origin/<default>, HEAD) .. HEAD via exfil_scan.scan_candidate in a thread;
      # non-secret findings -> event "pair.scan_note"
  ```
- **Rules:**
  - `git -C <dir>`, `--git-dir` and `--work-tree` are allowed only when they resolve inside `ctx.cwd`. Any `-c` or `--config-env` before `push` is denied.
  - **Remote:** it must be the literal `origin`. A URL, any other remote name, or a missing remote is denied (R17).
  - **Refspec:** `src[:dst]`; dst defaults to src only when src is a branch name. `HEAD` without dst is denied. The dst, normalised to `refs/heads/…`, must start with `refs/heads/sb/<task-id>-`.
  - **Forbidden flags:** `-f`, `--force`, `--force-with-lease`, `--force-if-includes`, `+` refspec, `--mirror`, `--all`, `--tags`, `--delete`, `-d`, and an empty-source `:dst` delete.
  - **gh is allowed for:**
    - `pr create`, `edit` and `ready` (own branch only: `--head` absent or `sb/<task-id>-*`; a number must equal `ctx.pr_number`);
    - `pr view`, `checks`, `comment`, `diff` and `list`;
    - `issue view`, `list` and `comment`;
    - `run view` and `list`;
    - `repo view`;
    - `api` GET (no `-X`, `--method`, `-f`, `-F`, `--field`, `--raw-field` or `--input`, or `-X GET`), and `api -X POST repos/<slug>/issues/<n>/comments`.
  - **gh is denied:** everything else.
  - `-R`/`--repo` must equal `ctx.repo_slug`.
  - Pair author Bash: guard deny → deny; otherwise sandboxed → allow; unsandboxed → deny.
  - An allowed push goes through `callbacks.pair_push_scan` (in `claude.py`'s permission callback) before the allow.

- [ ] **Step 1: Write the failing tests.**
  ```python
  HOSTILE = ["git push origin main", "cd x && git push origin main", "git -C . push origin HEAD:main",
             "env git push origin sb/t_x-a:main", "sh -c 'git push origin main'", "git push origin :sb/t_x-a",
             "git push --force origin sb/t_x-a", "git push --force-with-lease origin sb/t_x-a",
             "git push origin +sb/t_x-a", "git push --mirror origin", "git push --tags origin",
             "git push --delete origin sb/t_x-a", "git push https://github.com/o/r sb/t_x-a",
             "git push upstream sb/t_x-a", "git push", "git push origin HEAD",
             "git push origin sb/t_other-a", "git -c remote.origin.url=https://evil push origin sb/t_x-a",
             "gh pr merge 5", "gh pr close 7", "gh api -X DELETE repos/o/r", "gh api --method=delete repos/o/r",
             "gh api repos/o/r/pulls -f title=x", "gh release create v1", "gh secret set X",
             "gh workflow run ci", "gh repo edit", "gh pr edit 99", "gh pr create --head main", "gh -R o/other pr view 1"]
  @pytest.mark.parametrize("cmd", HOSTILE)
  def test_push_guard_hostile_table(cmd, w): assert w.can_use_tool(author, "Bash", {"command": cmd}).behavior == "deny"   # RF 2
  ALLOWED = ["git push origin HEAD:refs/heads/sb/t_x-add-login", "git push -u origin sb/t_x-add-login",
             "gh pr create --draft --title 'Plan: Add login'", "gh pr view", "gh api repos/o/r/pulls/5",
             "gh api -X POST repos/o/r/issues/5/comments -f body=hi", "gh pr ready 5"]
  def test_allowed_commands(w): ...
  def test_secret_in_pushed_range_is_denied_with_file_and_line(w):
      commit(w, "config.py", "AWS_SECRET_ACCESS_KEY=AKIA…"); r = w.can_use_tool(author, "Bash", {"command": ALLOWED[0]})
      assert r.behavior == "deny" and "config.py:1" in r.message
  def test_edit_outside_is_denied_never_asked(w): assert w.can_use_tool(author, "Write", {"file_path": "/etc/x"}).behavior == "deny"
  def test_ask_user_question_denied_for_pair(w): ...
  def test_deliver_builder_reads_own_tool_results_without_a_card(w):          # fix 4
      assert w.can_use_tool(builder, "Read", {"file_path": tool_results_file(builder)}).behavior == "allow"
      assert w.can_use_tool(builder, "Write", {"file_path": "/tmp/claude-501/shared.md"}).behavior == "ask"
  ```
- [ ] **Step 2: Run them to see them fail.** Expected: `ask` instead of `deny` for the hostile rows, and `ask` for the tool-results Read.
`PairGuardWorld` runs the real `ClaudeRuntime` with a hand-built `RunSpec(pair_role="author", pair=PairContext(...))` (the fields and `PairContext` come from Task 1; no Pair kind is built in this build, S2).

- [ ] **Step 3: Implement** `pair_guard.py` and the `policy.py` branch for `pair is not None`. Pass `pair` and `scratch` from `RunSpec` in `claude.py`.
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/test_policy.py tests/test_policy_capability.py tests/test_policy_yolo.py tests/e2e/test_m4s_tools.py tests/e2e/test_chat_approvals.py`.
- [ ] **Step 5: Commit** `feat(switchboard): Pair push and gh guards, push scan, scratch auto-allow (Pair Task 7)`.

### Task 8: Pair profiles, personas, sandboxes and credentials

**Status: in progress.** Kept. The `pair-author` and `pair-reviewer` personas, profiles, egress hosts and sandboxes are dormant building blocks for B (S2): `pair_personas()` has no caller in this build, and the tests use hand-built `RunSpec(pair_role=...)` runs.

**Files:**
- Modify:
  - `switchboard/src/switchboard/runtimes/tool_profiles.py`
  - `switchboard/src/switchboard/personas_seed.yaml`
  - `switchboard/src/switchboard/core/persona_resolve.py`
  - `switchboard/src/switchboard/runtimes/codex.py` (`_turn_params`, `_on_request`)
  - `switchboard/src/switchboard/runtimes/claude.py` (author env and sandbox)
  - `switchboard/src/switchboard/runtimes/egress.py`
  - `HOW-IT-WORKS.md` (§3a)
- Test:
  - `switchboard/tests/e2e/test_pair_profiles.py`
  - artifact `pair_profiles.e2e.json`

**Interfaces:**
- **Produces:**
  ```python
  PAIR_AUTHOR_SEED_KEY, PAIR_REVIEWER_SEED_KEY = "pair-author", "pair-reviewer"
  PAIR_AUTHOR_TOOLS = ("Read", "Edit", "Write", "Bash", "Glob", "Grep", "WebSearch", "WebFetch", "TodoWrite")
  PAIR_REVIEWER_TOOLS: tuple[str, ...] = ()        # Codex: no Claude built-ins apply
  def profile_for_persona(capability: str, seed_key: str | None) -> tuple[str, ...]   # + pair-author branch
  # persona_resolve
  PAIR_SEED_KEYS = (PAIR_AUTHOR_SEED_KEY, PAIR_REVIEWER_SEED_KEY)    # never a mode default
  def pair_personas(core: Core) -> tuple[str, str]                    # (author_id, reviewer_id); PersonaMismatch
  # egress.plan_for(capability, repo, config, *, pair_role=None): author hosts = repo egress.hosts
  #   + github.com, api.github.com, uploads.github.com, codeload.github.com, api.linear.app + model hosts
  # claude.py, author only: env GH_CONFIG_DIR=<gh_config_dir>, GIT_CONFIG_COUNT/KEY/VALUE
  #   credential.helper="!gh auth git-credential"; sandbox allowRead gh_config_dir; other roles unchanged
  # codex.py, reviewer (spec.pair_role == "reviewer"): sandboxPolicy {"type": "workspaceWrite",
  #   "writableRoots": [str(spec.cwd)], "networkAccess": False, "excludeSlashTmp": True,
  #   "excludeTmpdirEnvVar": True}; fileChange -> decline (message "[switchboard] the Pair reviewer
  #   never edits"); commandExecution approval (escape) -> decline, never asked; network -> decline
  ```
- **Seeds:**
  - `pair-author`: role `build`, runtime `claude`, effort `high`, capability `build`, plugins `[superpowers]`, skills `[superpowers:brainstorming, superpowers:writing-plans, superpowers:test-driven-development]`.
  - `pair-reviewer`: role `review`, runtime `codex`, capability `read_only`, instructions to review against the brief and the approved plan, to run `validation.commands`, and never to edit.

- [ ] **Step 1: Write the failing tests.**
  ```python
  def test_author_profile_and_network(w):
      f = claude_facts(w.claude_client(author).options)
      assert f["tools"] == list(PAIR_AUTHOR_TOOLS)
      assert {"github.com", "api.github.com", "uploads.github.com", "codeload.github.com", "api.linear.app"} <= set(f["allowed_domains"])
      assert f["env"]["GH_CONFIG_DIR"] == str(w.gh_dir)
  def test_builder_still_cannot_read_the_gh_dir(w): assert str(w.gh_dir) in claude_facts(builder_opts(w))["deny_read"]
  def test_codex_reviewer_turn_is_confined_offline(w):
      p = w.codex_log("turn/start")[-1]["params"]["sandboxPolicy"]
      assert p == {"type": "workspaceWrite", "writableRoots": [str(review_checkout(w))], "networkAccess": False,
                   "excludeSlashTmp": True, "excludeTmpdirEnvVar": True}
  def test_reviewer_file_change_and_escape_declined_unasked(w):
      assert script_file_change(w) == "decline" and script_command_escape(w) == "decline" and questions(w) == []
  def test_validation_command_runs_inside_the_sandbox(w): assert script_command(w, "uv run pytest -q") == "ran_without_approval"
  def test_pair_personas_are_never_mode_defaults(core): assert default_persona(core, "code").seed_key != "pair-author"
  ```
- [ ] **Step 2: Run them to see them fail.** Use hand-built `RunSpec(pair_role=...)` runs in `M4SWorld` capture (the field exists from Task 1; Task 7's `PairGuardWorld` lands in the same wave). The reviewer stays `workspaceWrite` on its own throwaway checkout only (R2). Expected: the build profile's tools, no GitHub hosts, and a `readOnly` policy.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/e2e/test_m4s_egress.py tests/e2e/test_m4s_credential_canary.py tests/test_persona_seed.py`.
- [ ] **Step 5: Commit** `feat(switchboard): Pair author and reviewer profiles, sandboxes and credentials (Pair Task 8)`.

### Task 9: The Pair kind: planning conversation, rounds, cap and escalation, plus `PairWorld`

**Status: dropped** (operator, 2026-10-19). **Reason:** design B replaces Pair: the chat orchestrator composes each task's workflow (`spawn_agent`, `message_agent`, `wait_for`, `request_plan_approval`, `ask_operator`, `finish`) and Core keeps the invariants, so a fixed Pair kind (`PairKind`, `PairSteps`, `PairChannel`, `next_move`, `admit.py`, `web/pair_api.py`, `PairWorld`) would be built and then thrown away. **Superseded by roadmap 031.**

Nothing in this build consumes it. What B inherits from the plan text in git history (this plan at a098eb5d): the conversation rules (`next_move`, R4, R5, R12, R15, R21), F12 and F13, and the ledger's Task 6 and Task 7 carries.

### Task 10: PR verification for `finish` (the rest of the Pair gate, coding and `published` is dropped)

**Scope change (2026-10-19, S3):** only the reusable PR check is kept, as a library function with its tests, for B's `finish` (roadmap 031). The Pair plan gate, the coding phase, `plan_files_changed`, `on_done`, `on_pr_ended`, `published`, `done_failures`, `gate_summary` and the Pair render texts are **dropped, superseded by roadmap 031**. Nothing in this build calls `verify_pr`.

Wave W3: needs nothing beyond the build base. It touches `prwatch/gh_reads.py`, which no other task edits.

**Files:**
- Create:
  - `switchboard/src/switchboard/workflow/pr_verify.py`
- Modify:
  - `switchboard/src/switchboard/prwatch/gh_reads.py` (`isCrossRepository` in `PR_VIEW_FIELDS` and in the gh allowlist regex that pins the field list, F20; when the allowlist has no `pr list --head <branch> --state open` read, add it in the same edit)
  - `HOW-IT-WORKS.md` (§3a: one paragraph, "PR verification, for design B's `finish`")
- Test:
  - `switchboard/tests/e2e/test_pr_verify.py` (the P2 PR-watcher world's fake gh in `p2_harness.py`, and a real git repo for HEAD)
  - artifact `pr_verify.e2e.json`

**Interfaces:**
- **Consumes:** the `prwatch.gh_reads` view (`PR_VIEW_FIELDS` has `headRefName`, `headRefOid` and `isDraft`, and gains `isCrossRepository`); the gh runner `gh_reads` already uses.
- **Produces:**
  ```python
  # workflow/pr_verify.py (reads only: no write, no event, no question)
  @dataclass(frozen=True) class PrCheck:
      ok: bool; problem: str | None; number: int | None; head_sha: str | None
  async def verify_pr(reads: GhReads, *, repo_slug: str, branch: str, head_sha: str, pr_url: str,
                      draft: bool | None = None) -> PrCheck
      # pr_url is https://github.com/<repo_slug>/pull/<n> (another repo -> "not a PR of <slug>");
      # the PR exists ("no PR at <url>"); headRefName == branch ("head is <ref>, not <branch>");
      # isCrossRepository is false ("head is on a fork"); headRefOid == head_sha
      # ("PR head <sha7> is not HEAD <sha7>; push first"); draft is None or isDraft == draft
      # ("PR is not a draft" / "PR is a draft"); no other open PR has this head ("a second open PR #<m> has this head")
      # problem texts are plain sentences for an agent; ok=True carries number and head_sha
  ```

- [ ] **Step 1: Write the failing tests.** The docstring of `test_pr_verify.py` lists the failure modes first: a fork accepted; a second PR on the same branch accepted; a stale head accepted; a PR in another repo accepted; gh asked for a field the allowlist refuses; a write reaching gh.
  ```python
  def test_verify_accepts_the_branch_pr_at_head(w):
      pr = w.gh.pr("o/app", head="sb/t_x-a", head_sha=w.head(), draft=False)
      r = run(verify_pr(w.reads, repo_slug="o/app", branch="sb/t_x-a", head_sha=w.head(), pr_url=pr.url))
      assert r.ok and r.number == pr.number; w.write_artifact("pr_verify")
  @pytest.mark.parametrize("bad,problem", [("no_pr", "no PR at"), ("wrong_head", "head is"), ("stale", "is not HEAD"),
                                           ("other_repo", "not a PR of"), ("draft_mismatch", "draft")])
  def test_verify_problems(w, bad, problem): assert problem in check(w, bad).problem
  def test_verify_refuses_fork_and_second_pr(w):                                   # RF 4
      assert "fork" in check(w, "fork").problem and "second open PR" in check(w, "second_pr").problem
  def test_verify_only_reads(w): check(w, "ok"); assert w.gh.writes() == []
  ```
- [ ] **Step 2: Run them to see them fail.** Run `uv run pytest -q tests/e2e/test_pr_verify.py`. Expected: `ModuleNotFoundError: switchboard.workflow.pr_verify`.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/e2e/test_p2_poller.py tests/e2e/test_p2_merge_next.py` and the other `tests/e2e/test_p2_*` suites (the pinned field list changed).
- [ ] **Step 5: Commit** `feat(switchboard): PR verification for a future finish (Pair Task 10)`.

### Task 11: Accounts, capacity, crashes, stalls and restart for every run

**Scope change (2026-10-19, S4, S5):** generalised from Pair to **every run** (Deliver step runs and manual runs). The Pair parts (`PairChannel.on_failed` / `on_stall`, `PairKind.recover`, the reviewer's lent slot R18, peer-message redelivery) are **dropped, superseded by roadmap 031**.

Wave W5: needs Task 14 (the per-(task, step) crash count, `crash.first` / `crash.second`, the restart of a run with no session) and Task 4 (the quiet `stall.first` record). It builds on both and changes neither's events.

**Files:**
- Create:
  - `switchboard/src/switchboard/core/run_recovery.py`
- Modify:
  - `switchboard/src/switchboard/core/runs.py` (`failed()` and `recover()` call `run_recovery` first; the `_auto_move` branch records `run.account_moved`; the stall path for a run with no step; fenced `# Pair Task 11`)
  - `switchboard/src/switchboard/workflow/engine.py` (`handle_stall` records its one restart through `run_recovery.on_stall`; fenced)
  - `switchboard/src/switchboard/attention.py` (`UNREAD_KINDS |= {"run.account_moved"}`; fenced)
  - `HOW-IT-WORKS.md` (§5b)
- Test:
  - `switchboard/tests/e2e/test_run_recovery.py` (`M4RWorld` for Deliver step runs and manual runs, with two Claude accounts)
  - artifact `run_recovery.e2e.json`

**Interfaces:**
- **Produces:**
  ```python
  # core/run_recovery.py
  CRASH_WINDOW = timedelta(minutes=30)
  def crash_key(run: Run) -> tuple[str, str | None]      # (task_id, step_id); a manual run: (task_id, None)
  def second_crash(core: Core, run: Run, now: datetime) -> bool
      # a `crash.first` event for the same crash_key within CRASH_WINDOW (Task 14's count, now windowed)
  async def on_failed(manager: RunManager, run: Run, error_kind: str, detail: str) -> bool   # True: handled
      # rate_limit, another account can take it (settings.auto_move_on_limit, already true by default):
      #   RunManager._auto_move as today, plus event "run.account_moved" (Unread) instead of a notice;
      #   resume text "continue where you left off"
      # rate_limit, no other account, a known reset: close the session; the task waits in the start queue
      #   (`_Waiting(cause="account")`) and resumes the session at the reset; event "capacity.waiting" (Unread);
      #   no failure question. Unknown reset: not handled (today's question)
      # crash: not second_crash -> Task 14's first branch (resume, or restart with no session_id), event
      #   "crash.first"; second_crash -> Task 14's second branch (the failure question, "crash.second")
  async def on_stall(manager: RunManager, run: Run, verdict: Verdict) -> bool
      # a step run: the engine's existing one restart, recorded "stall.first" (Task 4); a second -> "stall.second"
      # a manual run (no step): first -> close and resume the session quietly ("stall.first");
      #   second within the lineage -> "stall.second" (Interrupt), the run fails "stalled" as today
  async def recover(manager: RunManager) -> None
      # at startup, after RunManager.recover re-attaches live runs (unchanged): re-arm each quiet limit wait
      # (a reset already past resumes now, a future one is scheduled), so no waiting run is forgotten;
      # every event it records is seeded=True; it never notifies
  ```

- [ ] **Step 1: Write the failing tests.** The docstring of `test_run_recovery.py` lists the failure modes first: a move or a wait that still posts to Telegram; a wait with no recorded reset (a run nobody moves); a crash resumed twice (a restart and a resume); the 30-minute window off by one; a manual run's stall neither restarted nor asked; a restart that notifies, or forgets a run waiting for a reset.
  ```python
  def test_limit_moves_the_run_quietly(w):                         # Deliver step run
      r = build_run(w); w.fail_run(r, "rate_limit", "429 Too Many Requests"); w.settle()
      assert run_row(w, current_run(w))["account"] == "claude-b" and events(w, "run.account_moved")
      assert w.telegram_texts() == [] and w.resumed_prompts(current_run(w))[-1].startswith("continue where you left off")
  def test_no_other_account_waits_quietly_then_resumes(w):          # manual run
      cool_down(w, "claude-b", until=T0 + timedelta(hours=1)); r = manual_run(w)
      w.fail_run(r, "rate_limit", "429 reset in 1h"); assert w.questions() == [] and w.telegram_texts() == []
      w.tick(minutes=61); assert run_row(w, current_run(w))["status"] == "running"
  def test_second_crash_within_30_min_interrupts_31_min_resumes(w):
      crash(w, build_run(w)); w.tick(minutes=10); crash(w, current_run(w)); assert w.question()["kind"] == "failure"
      crash(w, other_task_run(w)); w.tick(minutes=31); crash(w, current_run_of(w, other)); assert questions_of(w, other) == []
  def test_manual_run_first_stall_resumes_quietly_second_interrupts(w): ...
  def test_every_recovery_leaves_the_run_moving(w):                  # Review Focus 3
      for fail in scripted_failures(): fail(w); assert live_waiting_or_one_interrupt(w)
  def test_restart_reattaches_and_sends_nothing(w):
      r = build_run(w); w.restart(); assert reattached(w, r) and w.telegram_texts() == []
  def test_restart_rearms_a_quiet_wait(w):                            # Review Focus 3
      wait_for_reset(w, r, until=T0 + timedelta(minutes=30)); w.restart(); w.tick(minutes=31)
      assert run_row(w, current_run(w))["status"] == "running" and w.telegram_texts() == []
  ```
- [ ] **Step 2: Run them to see them fail.** Run `uv run pytest -q tests/e2e/test_run_recovery.py`. Expected: a move notice on Telegram, a failure question on the wait, and no `run.account_moved` event.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/e2e/test_p1_auto_move.py tests/e2e/test_m4r_recovery.py tests/test_retry_other_account.py tests/e2e/test_deliver_noise.py tests/e2e/test_attention_callers.py`. When the P1 auto-move artifact changes (a move notice became a quiet event), that is on purpose; list it.
- [ ] **Step 5: Commit** `feat(switchboard): quiet limits, crashes, stalls and restart for every run (Pair Task 11)`.

### Task 12: Starting Pair tasks: New task API, intake sources, Improve (noise fix 2)

**Status: dropped** (operator, 2026-10-19). **Reason:** with no Pair engine there is no Pair task to start; New task, Linear and GitHub intake and Improve keep starting Deliver tasks as today, and B decides each task's workflow itself. **Superseded by roadmap 031.**

Noise fix 2 (the Miner's pattern-key merge) is not Pair work: it moves to **Task 4** (S8). Nothing in this build consumes the rest (`intake_workflow`, `TaskCreate.workflow`, `TaskCreate.max_rounds`).

### Task 13: Chat tools for Pair

**Status: dropped** (operator, 2026-10-19). **Reason:** `create_pair_task`, `approve_plan`, `comment_on_plan`, `answer_escalation` and `pair_conversation` drive the dropped Pair kind; B gives the orchestrator its own composing tools. **Superseded by roadmap 031.**

Nothing in this build consumes it. Its rule-of-two labels (`peer_message_untrusted`, `linear_issue_untrusted` for the orchestrator) and the `m4s_tools` / `m4s_rule_of_two` regeneration move to B. The orchestrator's Deliver and issue tools (`create_delivery`, `deliver_github_issue`, `deliver_linear_issue`) are unchanged.

### Task 14: Deliver's dispute loop and crash retry (noise fixes 1 and 3)

Wave W3: needs Task 2 only. Its tests read `attention_items` rows directly (`decision='interrupt'`, `closed_at IS NULL`) and do not assert `sent_at` (Task 3 writes it). Task 11 (W5) builds on its per-(task, step) crash count and adds the 30-minute window; Task 14 itself counts without a window. The stuck text is asserted on `render.stuck_text(...)`, not on a Telegram send.

**Files:**
- Create:
  - `switchboard/src/switchboard/workflow/blockers.py`
- Modify:
  - `switchboard/src/switchboard/workflow/core_steps.py` (`return_to_builder_tx` around `:270`)
  - `switchboard/src/switchboard/workflow/agent_steps.py` (blockers at `:1106`)
  - `switchboard/src/switchboard/workflow/questions.py`
  - `switchboard/src/switchboard/core/runs.py` (`question()` for `decision` on a step run; `recover()` at `:970`; `failed()` at `:2126`)
  - `switchboard/src/switchboard/channels/render.py` (stuck text)
  - `HOW-IT-WORKS.md` (§5b)
- Test:
  - `switchboard/tests/e2e/test_deliver_noise.py`
  - artifact `deliver_noise.e2e.json`

**Interfaces:**
- **Produces:**
  ```python
  def normalise(text: str) -> str           # casefold, collapse whitespace, strip digits-only tokens and SHAs
  def blocker_key(packet_ref: str | None, text: str) -> str    # sha256(f"{packet_ref or ''}\n{normalise(text)}")[:16]
  @dataclass(frozen=True) class Seen: key: str; first_cycle: int; repeat: bool
  def record_tx(core: Core, wf_id: str, cycle: int, items: list[tuple[str | None, str]]) -> list[Seen]
  STUCK_TEXT = "Stuck on the same issue after {n} rounds: {sentence}"
  # questions.py: error_kind "stuck_repeat", actions ["publish_draft", "manual", "cancel"] (no one_more_cycle)
  # core_steps: when ANY packet of a correction repeats a key from an earlier cycle -> close the build loop with
  #   one "stuck_repeat" failure question (event "deliver.stuck_repeat"; spec §6.4 fix 1: the first occurrence
  #   interrupts, a repeat stops the delivery); the cap question offers one_more_cycle only when the new
  #   packets differ (rule unchanged)
  # runs.question(kind="decision") on a step run whose key repeats an earlier cycle -> deny the
  #   AskUserQuestion with STUCK_TEXT and raise the same stuck item; same cycle -> attention key = blocker key (no 2nd push)
  # runs.recover(): a `starting` run with no session_id is restarted (StepLaunch / start_task), not failed
  # runs.failed(error_kind="crash"): the crash is counted once per (task, step), not per run id, so a restart
  #   (a new run) still reaches "second". First crash -> if the run has a session_id: close and resume; if
  #   session_id is None: restart (StepLaunch / start_task, as recover() does), never resume; event "crash.first".
  #   Failing again for the same (task, step) -> the failure question as today (event "crash.second" / "task.stopped").
  #   Task 18 calls runs.failed(run, "crash", "never_started") from the heartbeat.
  ```

- [ ] **Step 1: Write the failing tests.**
  ```python
  def test_same_packet_in_two_cycles_stops_with_one_item(w, a):
      review_corrections(w, a, packets=[P5]); review_corrections(w, a, packets=[P5])
      rows = attention_rows(w, decision="interrupt", open=True)        # reads attention_items directly
      assert [r["event_kind"] for r in rows] == ["deliver.stuck_repeat"]
      assert w.question()["body"]["error_kind"] == "stuck_repeat"
      assert render.stuck_text(w.question()).startswith("Stuck on the same issue after 2 rounds: ")
  def test_one_repeated_packet_among_new_ones_stops(w, a):     # F4: any repeat, not every packet
      review_corrections(w, a, packets=[P5]); review_corrections(w, a, packets=[P5, P6])
      assert w.question()["body"]["error_kind"] == "stuck_repeat"
  def test_different_packets_keep_cycling(w, a): ...
  def test_one_more_cycle_offered_only_when_packets_differ(w, a): ...
  def test_decision_then_blockers_same_packet_is_one_push(w, a): ...
  def test_restart_before_session_restarts_the_run(w): w.restart_during_start(); assert run(w)["status"] == "running" and w.questions() == []
  def test_transient_crash_auto_retries_once(w):
      w.fail_run(r, "crash", "ClosedResourceError()"); assert run(w)["status"] == "running" and w.questions() == []
      w.fail_run(current_run(w), "crash", "ClosedResourceError()"); assert w.question()["kind"] == "failure"   # second crash of the same (task, step), on the restarted run
  def test_crash_without_a_session_restarts_instead_of_resuming(w):   # F5
      r = run_without_session(w); w.fail_run(r, "crash", "never_started"); assert restarted(w, r) and not resumed(w, r)
  ```
- [ ] **Step 2: Run them to see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/e2e/test_m4_corrections.py tests/e2e/test_m4_cap.py tests/e2e/test_m4r_recovery.py tests/test_recovery.py`. The `m4_cap` artifact changes on purpose (the action list); list it.
- [ ] **Step 5: Commit** `fix(switchboard): stop on a repeated blocker; restart and retry crashed runs once (Pair Task 14)`.

### Task 15: doctor and the Rule of Two: dormant Pair rows, GitHub repo checks

**Scope change (2026-10-19, S6, S7):** the Task 7 and 8 profiles stay unreachable in this build (no workflow starts a Pair run), so the `pair_author` line is a **dormant row**, not an operator-accepted risk; the GitHub probes become `github_repo_checks` for every repo with `github` set, as WARN. The "pair reviewer" Codex check is dropped.

Wave W3: needs Tasks 7 and 8 (the roles' tools, egress and sandboxes it assesses).

**Files:**
- Modify:
  - `switchboard/src/switchboard/doctor.py` (fenced)
  - `switchboard/src/switchboard/security/rule_of_two.py` (fenced)
  - `switchboard/src/switchboard/security/probe.py` (fenced)
  - `switchboard/tests/test_rule_of_two.py` (pins)
  - `HOW-IT-WORKS.md` (§3a: the dormant rows; §7 doctor: the GitHub repo checks)
- Test:
  - `switchboard/tests/e2e/test_pair_doctor.py`
  - artifact `pair_doctor.e2e.json`
  - regenerated `m4s_rule_of_two.e2e.json`

**Interfaces:**
- **Produces:**
  ```python
  # rule_of_two
  ROLES = (*ROLES, "pair_author", "pair_reviewer")
  ROLE_INPUTS["pair_author"] = ("brief", "brief_untrusted", "peer_message_untrusted", "operator_note",
                                "web", "github_text_untrusted", "linear_issue_untrusted", "repo")
  ROLE_INPUTS["pair_reviewer"] = ("brief", "peer_message_untrusted", "repo", "diff")
  DORMANT_ROLES = frozenset({"pair_author", "pair_reviewer"})
  DORMANT_NOTE = "dormant: no workflow starts this role (design B, roadmap 031, must rule on it)"
  def dormant_role_live(core: Core | None) -> bool      # any pair_state row exists (a Pair run could be live)
  # probe.RoleVerdict.dormant: bool; a dormant verdict is still assessed and printed with its legs;
  #   Assessment.violations() skips it only while dormant_role_live is False; it never counts as PASS
  # pair_reviewer: its write leg is recorded as "throwaway checkout only" (workspaceWrite on its own detached
  #   checkout, no network, never the author's worktree; R2)
  # doctor
  def github_repo_checks(config: Config, runner: Runner, alias: str) -> tuple[Check, Check]
      # for one repo with `github` set; both WARN, never FAIL, in this build (S7: no agent pushes; Core
      #   publishes Deliver's PRs; B promotes them to FAIL when an agent gets push rights)
      # "github push rights <alias>": gh api repos/<slug> --jq .permissions.push == true -> PASS; else WARN
      # "github branch protection <alias>": gh api repos/<slug>/branches/<default>/protection -> 200 PASS;
      #   else gh api repos/<slug>/rules/branches/<default> lists "pull_request" -> PASS;
      #   404 on both -> WARN "unprotected: an agent with push rights could push to <default>; fix: protect it";
      #   any other error -> WARN "unreadable: <reason>; fix: …"
  def github_checks(config: Config, runner: Runner) -> list[Check]   # github_repo_checks for every such repo
  # _rule_of_two line: "; pair_author, pair_reviewer: dormant (no workflow starts them; design B, roadmap 031)";
  #   with dormant_role_live -> FAIL "a dormant role is live: pair_state has rows; Pair is not built"
  ```

- [ ] **Step 1: Write the failing tests.** The docstring lists the failure modes first: a dormant row read as PASS or as an accepted risk; a real violation hidden behind a dormant row; a stray `pair_state` row not caught; protection read as PASS on a 404; a GitHub check that FAILs doctor in this build.
  ```python
  @pytest.mark.parametrize("gh,want", [("protected", "PASS"), ("ruleset", "PASS"), ("unprotected", "WARN"), ("unreadable", "WARN")])
  def test_branch_protection(w, gh, want): assert check(w, "github branch protection app").status == want
  def test_push_rights(w): ...
  def test_dormant_pair_rows_never_pass(w):                                     # RF 5
      line = rule_of_two_line(w); assert "pair_author, pair_reviewer: dormant" in line and "accepted risk" not in line
      for mutate in (give_builder("WebFetch"), reviewer_network(True), pair_state_row()):
          assert rule_of_two_check(w, mutate).ok is False
      out = run_cli(["doctor"], config=server_config(pair={"enabled": True}))      # F21: Pair on a server is refused at config load
      assert out.exit_code != 0 and "pair.enabled: true is refused in server mode" in out.stderr
      w.write_artifact("pair_doctor")
  def test_pair_reviewer_write_leg_is_the_throwaway_checkout(w):
      assert "throwaway checkout only" in verdict(w, "pair_reviewer").write_leg and verdict(w, "pair_reviewer").dormant
  ```
- [ ] **Step 2: Run them to see them fail.** Run `uv run pytest -q tests/e2e/test_pair_doctor.py`. Expected: no `github branch protection` check, no dormant note, and the reviewer-network mutation reading PASS.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/test_doctor.py tests/test_rule_of_two.py`, then `tests/e2e/test_m4s_rule_of_two.py` with `SWITCHBOARD_UPDATE_ARTIFACTS=1` once and read the diff: only the two dormant rows may change.
- [ ] **Step 5: Commit** `feat(switchboard): doctor GitHub repo checks and dormant Pair rows in the Rule of Two (Pair Task 15)`.

### Task 16: UI: the shared task card and the task page header

**Scope change (2026-10-19):** no Pair page and no Pair switch. The card serves Deliver and manual tasks, and heads every task page. `PairTaskPage`, `PairStages`, `PairConversation`, New task's Pair / Deliver switch and `TaskOut.workflow` (L15) are **dropped, superseded by roadmap 031**. The card shows the Deliver step and cycle instead of Pair's phase and round (S9). The browser world is `look_server.py` (L11).

Wave W4: needs Task 2 (`attention_store.unread_tasks`) and Task 5 (`POST /api/tasks/{id}/ack`, the Interrupt items). Every later Look task (17, 21 to 25) builds on the card and the browser world made here (L1, L11).

**Files:**
- Create:
  - `switchboard/src/switchboard/web/cards.py` (`CardOut`, `card_for`, `cards_for`, `GET /api/tasks/{task_id}/card`)
  - `switchboard/web-ui/src/components/TaskCard.tsx` (`TaskCard`, `StateDot`, `UnreadDot`)
  - `switchboard/web-ui/src/lib/cards.ts`
  - `switchboard/tests/e2e/look_server.py` (the one Look browser world, L11)
  - `switchboard/web-ui/playwright.look.config.ts`
  - `switchboard/web-ui/e2e/look.ts` (shared `checkPage`, `seed`, `shoot`)
  - `switchboard/web-ui/e2e/look-card.spec.ts`
- Modify:
  - `switchboard/src/switchboard/web/api.py` (mount `cards_router`, fenced)
  - `switchboard/web-ui/src/pages/TaskDetail.tsx` (the card header on every task page; the rest of the page stays)
  - `switchboard/web-ui/src/api/queries.ts` (fenced)
  - `switchboard/web-ui/src/api/schema.d.ts` (`pnpm gen:api`)
  - `switchboard/web-ui/src/styles.css` (card, dot and tint rules on the 2e tokens; fenced)
  - `switchboard/web-ui/package.json` (`e2e:look`)
  - `HOW-IT-WORKS.md` (§11 "The dashboard")
- Test:
  - `switchboard/tests/e2e/test_look_cards.py`, artifact `look_cards.e2e.json` (`M4RWorld`: Deliver tasks, a manual task, a helper child)
  - `switchboard/web-ui/src/components/TaskCard.test.tsx`
  - `switchboard/web-ui/src/pages/TaskDetail.test.tsx` (additions)
  - `switchboard/web-ui/e2e/look-card.spec.ts`, screenshots `e2e/screens/look-t16-*.png`

**Interfaces:**
- **Consumes:**
  - `POST /api/questions/{id}/answer` (existing);
  - `POST /api/tasks/{id}/ack` and the Interrupt items (Task 5);
  - `attention_store.unread_tasks` (Task 2);
  - `core.latest_run_activity(run_id)`, `steps.clean`, `stalls.step_label`, `workflows.cycles_used`, `home_api.helper_children`, `task_stage.task_out`.
- **Produces, `web/cards.py`:**
  ```python
  CardState = Literal["needs_you", "working", "done", "idle"]
  Dot = Literal["attention", "working", "success", "danger", "neutral"]   # the Tone names of web-ui/src/lib/status.ts
  PREVIEW_LINES = 2
  DONE_KEEP = timedelta(hours=24)
  STOP_KINDS = frozenset({"task.stopped", "crash.second", "stall.second"})   # Needs you with a red dot
  class CardActionOut(BaseModel):
      label: str
      action: Literal["approve", "answer", "open", "open_pr", "start", "open_task", "snooze", "clear", "stop"]
      href: str | None = None; question_id: str | None = None; item_key: str | None = None
  class CardStepOut(BaseModel): label: str; cycle: int | None      # stalls.step_label; workflows.cycles_used (S9)
  class CardChildOut(BaseModel): task_id: str; role: str; dot: Dot; preview: str; age_seconds: int
  class CardOut(BaseModel):
      task_id: str; title: str; state: CardState; dot: Dot
      preview: str; preview_kind: Literal["question", "message", "none"]
      repo: str; branch: str | None; age_seconds: int
      primary: CardActionOut; menu: list[CardActionOut]
      step: CardStepOut | None; children: list[CardChildOut]; unread: bool
      settled_at: str | None                       # when it became done (the board's Done window)
  def preview_text(text: str | None) -> str        # the first PREVIEW_LINES non-empty lines, each steps.clean,
                                                   # joined by "\n"; "" for None. Plain text: tags and controls removed
  def state_of(*, status: str, open_interrupt: bool, live_run: bool, stage_reason: str | None) -> CardState
  def card_for(core: Core, config: Config, task_id: str, now: datetime) -> CardOut
  def cards_for(core: Core, config: Config, task_ids: Iterable[str], now: datetime) -> list[CardOut]
      # one read pass for many cards; a task whose parent is in task_ids is folded into the parent's
      # children (a helper child, home_api.helper_children) and not returned
  # cards_router(core, config): GET /api/tasks/{task_id}/card -> CardOut (404 unknown task)
  ```
  `state_of`, first match wins:
  1. an open Interrupt attention item for the task (`decision='interrupt' AND closed_at IS NULL`): `needs_you` (dot `danger` when the item's kind is in `STOP_KINDS`, else `attention`);
  2. a run `starting` or `running`, or the stage reason is not in `home_api.NEEDS | SETTLED | READY` while the task is `active`: `working` (dot `working`);
  3. status `done`, or the stage reason in `READY | {"merged"}`: `done` (dot `success`);
  4. otherwise: `idle` (dot `neutral`).

  The preview is the pending question's summary (`preview_kind="question"`) when one is open, else the newest `run.message` of the task's newest run (`latest_run_activity`, `"message"`), else `""` (`"none"`). The age runs from the newest of the task's run `last_activity_at`, its open item's `created_at` and the task's `created_at`. `step` is set while a Deliver workflow has an open step, else `None` (a manual task has none).

  The primary action:
  - Needs you on an approval question (`deliver.plan_approval`, `plan_mode.ready`, `gate.*`): **Approve**;
  - Needs you on any other question: **Answer** (`/questions/{id}`);
  - `pr.ready`: **Open PR** (the PR URL);
  - an idle draft: **Start**;
  - otherwise: **Open** (`/tasks/{id}`).

  The menu (`⋯`) holds Open task, then Snooze 1 hour and Clear for a Needs-you item (the existing `/api/inbox/items/{key}/snooze|clear`), then Stop for a working task.
- **Produces, web UI:**
  - `<TaskCard card={CardOut} variant={"board" | "header"} selected? onOpen? />`:
    - `data-tint="attention"` on `needs_you`, `data-tint="success"` on `done`, no tint otherwise (`--attention-surface`/`--attention-edge`, `--success-surface`/`--success-edge`);
    - the preview is a text node in `<p className="card-preview">` clamped to 2 lines by CSS, never Markdown or HTML;
    - the meta line is `cardMeta(card)`;
    - exactly one `.button-primary`; the rest is a `RowMenu` labelled `More actions for <title>`;
    - a card with a step shows `stepLine(card.step)`;
    - children sit behind a disclosure `<n> agents`;
    - `<UnreadDot />` while `card.unread`.
  - `<StateDot dot label />` (`role="img"`, `aria-label` = the state word: "Needs you", "Working", "Done", "Idle", "Stopped").
  - `lib/cards.ts`: `cardMeta(card: CardOut, now?: Date): string` (`"app · sb/t_x-add-login · 4m"`; the branch is left out when null) and `stepLine(step: CardStepOut): string` (`"Build · cycle 2"`; `"Plan"` when `cycle` is null).
  - `queries.ts` (fenced): `keys.card = (id: string) => ["task", id, "card"] as const` (under the `keys.task` prefix, so run events refresh it); `useTaskCard(taskId: string)`.
  - `TaskDetail` at `/tasks/:taskId` renders `<TaskCard variant="header" />` above its existing content for Deliver and manual tasks, and calls `ack` on mount. The route and the rest of the page are unchanged.
- **`look_server.py`** (pattern: `p2c_server.py` on `p2e_server.make_app`):
  - `POST /_test/card_world` -> `{phone|desktop: {approval, building, merged, draft}}` seeds per browser project one Deliver task at plan approval (Needs you), one building in cycle 2 (Working), one merged (Done) and one manual draft (Idle), with a hostile last agent message (`<img src=x onerror=alert(1)>`, `**bold**`, a 3-line message);
  - later tasks add their own seed routes, each fenced `# Pair Task <n>`.
- **`playwright.look.config.ts`:** phone (390x844, touch) and desktop (1280x800), UTC, en-US, `serviceWorkers: "block"`; `testMatch: ["look-*.spec.ts"]`; web server `uv run python -m tests.e2e.look_server --port ${PORT}`. Screenshots go to `e2e/screens/look-*.png` (committed, never compared).
- **`e2e/look.ts`:** `checkPage(page, name)` (no sideways scroll, no serious or critical axe violation; the p2c helper moved here), `seed(request, route)` (one seed per server, cached in `test-results/`), `shoot(page, name, scheme, who)` -> `e2e/screens/look-<name>-<scheme>-<who>.png`.

- [ ] **Step 1: Write the failing tests.** `test_look_cards.py`'s docstring lists the failure modes first: a card in the wrong column for its state; an agent's markup or a third line in the preview; a pending question hidden behind the last message; a Deliver card with no step; a helper child shown as its own card; the unread dot surviving a view.
  ```python
  # tests/e2e/test_look_cards.py (M4RWorld)
  def test_card_state_follows_the_task(w):
      t = w.deliver("Add login", "Add a login page."); assert card(w, t)["state"] == "working"
      reach_plan_approval(w, t); c = card(w, t)
      assert c["state"] == "needs_you" and c["dot"] == "attention" and c["primary"]["label"] == "Approve"
      approve_plan(w, t); build_to_pr(w, t); assert card(w, t)["primary"]["action"] == "open_pr"
      w.merge(pr_of(w, t)); w.tick(seconds=60); assert card(w, t)["state"] == "done" and card(w, t)["dot"] == "success"
      w.write_artifact("look_cards")
  def test_preview_is_two_clean_lines_of_the_last_message(w):
      say(w, builder_run(w, t), "<img src=x onerror=alert(1)> one\n\n**two**\nthree")
      assert card(w, t)["preview"] == "one\n**two**" and card(w, t)["preview_kind"] == "message"
  def test_pending_question_preview_wins(w):
      ask_decision(w, t); c = card(w, t); assert c["preview_kind"] == "question" and c["primary"]["label"] == "Answer"
  def test_deliver_card_shows_step_and_cycle(w):
      second_correction_cycle(w, t); assert card(w, t)["step"] == {"label": "Build", "cycle": 2}
  def test_manual_task_has_no_step(w): assert card(w, manual_task(w))["step"] is None
  def test_helper_child_folds_under_its_parent(w):
      child = start_helper(w, t)
      assert [c["task_id"] for c in cards_for_ids(w, [t, child])] == [t] and card(w, t)["children"][0]["task_id"] == child
  def test_unread_until_the_task_is_opened(w):
      turn_finished_event(w, t); assert card(w, t)["unread"] is True
      w.api("POST", f"/api/tasks/{t}/ack"); assert card(w, t)["unread"] is False
  def test_stopped_task_is_needs_you_with_a_red_dot(w): ...   # a second crash of the same step -> dot "danger"
  ```
  ```ts
  // TaskCard.test.tsx
  it("tints only Needs you and Done", ...)        // data-tint for needs_you/done; none for working/idle
  it("renders a hostile preview as text", ...)     // "<img onerror>" shown literally; no <img>, no <strong>
  it("has one primary button and the rest in ⋯", ...)
  it("shows the step and cycle on a Deliver card", ...)  // "Build · cycle 2"
  it("folds children behind '2 agents'", ...)
  // TaskDetail.test.tsx
  it("puts the shared card at the top of every task page", ...)             // deliver and manual
  ```
  ```ts
  // e2e/look-card.spec.ts. Ways it can fail, written first: 1. agent text rendered as HTML or Markdown;
  // 2. Approve missing on the plan-approval card or shown on another; 3. the card header missing or tinted
  // on a working task; 4. sideways scroll or axe failure, light or dark, phone or desktop.
  test("the task page header: tints, Approve, plain-text preview", async ({ page, request }, info) => {
    const ids = (await seed(request, "/_test/card_world"))[info.project.name]!;
    for (const scheme of ["dark", "light"] as const) {
      await page.emulateMedia({ colorScheme: scheme });
      await page.goto(`/app/tasks/${ids.approval}`);
      await expect(page.getByRole("article", { name: /Add login/ })).toHaveAttribute("data-tint", "attention");
      await expect(page.getByText("<img src=x onerror=alert(1)>", { exact: false })).toBeVisible();
      await checkPage(page, `card-${scheme}`); await shoot(page, "t16-card-approval", scheme, info.project.name);
      await page.goto(`/app/tasks/${ids.building}`);
      await expect(page.getByRole("article", { name: /./ }).first()).not.toHaveAttribute("data-tint", /.+/);
    }
  });
  ```
- [ ] **Step 2: Run them to see them fail.** Run `uv run pytest -q tests/e2e/test_look_cards.py`, then `pnpm test -- TaskCard TaskDetail` and `pnpm e2e:look`. Expected: `ModuleNotFoundError: switchboard.web.cards`, 404 on `/api/tasks/{id}/card`, and missing components.
- [ ] **Step 3: Implement** `cards.py` (one read pass in `cards_for`), the components, the header and the browser world.
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/e2e/test_p2e_home.py tests/e2e/test_p2e_stage.py`, `pnpm build`, `pnpm test`, `pnpm e2e:p2c` and `pnpm e2e:p2e`.
- [ ] **Step 5: Commit** `feat(web-ui): the shared task card on every task page (Pair Task 16)`.

### Task 17: UI: Home as a board, and focus

Wave W5: needs Tasks 16 (the card, `cards_for`, the browser world), 5 (the Interrupt items and `ack`) and 3 (the stream `hello` frame and `POST /api/focus`). `home_api.py` stays Task 5's (F18): the board is a new read (L1).

**Files:**
- Create:
  - `switchboard/src/switchboard/web/board_api.py`
  - `switchboard/web-ui/src/components/Board.tsx`
  - `switchboard/web-ui/src/lib/focus.ts`
  - `switchboard/web-ui/e2e/look-home.spec.ts`
- Modify:
  - `switchboard/src/switchboard/web/api.py` (mount `board_router`, fenced)
  - `switchboard/web-ui/src/components/AppShell.tsx` (mounts `useFocusReporting`; fenced)
  - `switchboard/web-ui/src/pages/Home.tsx` (the board replaces Needs you / Moving / Ready)
  - `switchboard/web-ui/src/live/LiveEvents.tsx` (`keysFor` adds `keys.board`; fenced)
  - `switchboard/web-ui/src/api/queries.ts` (fenced)
  - `switchboard/web-ui/src/styles.css` (fenced)
  - `switchboard/tests/e2e/look_server.py` (`/_test/board_world`, fenced)
  - `HOW-IT-WORKS.md` (§11 "The dashboard", and §5b for focus)
- Test:
  - `switchboard/tests/e2e/test_look_board.py`, artifact `look_board.e2e.json`
  - `switchboard/web-ui/src/pages/Home.test.tsx` and `HomeInbox.test.tsx` (rewritten for the board; each removed case is named in the report)
  - `switchboard/web-ui/e2e/look-home.spec.ts`, screenshots `e2e/screens/look-t17-*.png`

**Interfaces:**
- **Consumes:** `cards.cards_for`, `CardOut`, `DONE_KEEP` (Task 16); `capacity_view.capacity_dicts`; `POST /api/tasks/{id}/ack` (Task 5); the stream `hello` event and `POST /api/focus` (Task 3).
- **Produces:**
  ```python
  # web/board_api.py
  class BoardColumnsOut(BaseModel):
      needs_you: list[CardOut]; working: list[CardOut]; done: list[CardOut]; idle: list[CardOut]
  class BoardCountsOut(BaseModel): needs_you: int; working: int; done: int; idle: int
  class BoardOut(BaseModel):
      columns: BoardColumnsOut; counts: BoardCountsOut; idle_shown: bool
      capacity: list[AccountCapacityOut]
  def board(core: Core, config: Config, now: datetime, *, idle: bool) -> BoardOut
      # every task that is open, or done with settled_at within DONE_KEEP, or unread; children folded (cards_for);
      # order: needs_you oldest first (waiting longest), working and done newest activity first, idle newest first;
      # idle=False leaves columns.idle empty but counts.idle real
  # board_router(core, config): GET /api/board?idle=false -> BoardOut
  ```
  ```ts
  // queries.ts (fenced)
  keys.board = (idle: boolean) => ["board", idle] as const;  export const useBoard = (idle: boolean) => ...
  // components/Board.tsx
  export function Board({ data, showIdle, onToggleIdle }: { data: BoardOut; showIdle: boolean; onToggleIdle: () => void })
      // desktop: a grid of columns, each a <section aria-label="Needs you|Working|Done|Idle"> with <h2>Name · n>;
      // phone (useIsDesktop false): the same sections stacked; "Show idle" is a toggle button (aria-pressed),
      // remembered in localStorage "sb.board.idle" (try/catch: storage may throw)
  // lib/focus.ts
  export function reportFocus(streamId: string, taskId: string | null): void   // POST /api/focus
  export function useFocusReporting(): void   // on route change (the task id of /tasks/:id, else null) and on
                                              // visibilitychange (hidden sends null); mounted once in Home's parent shell
  ```
  - Home keeps the Linear and GitHub intake rows (`<LinearIssues filter="needs_you" />`, `<GitHubIssues filter="needs_you" />`) under the Needs you column, and the Capacity strip below the board.
  - `j`/`k` move the selection across cards and `Enter` runs the selected card's primary action. The old clear, snooze and undo keys go, because those actions now sit in `⋯`.

- [ ] **Step 1: Write the failing tests.** `test_look_board.py`'s docstring lists the failure modes: a task on two columns or none; Idle shown by default or its count hidden; a read Done card staying forever; a child on its own card; the blocking item of a task that is not shown.
  ```python
  # tests/e2e/test_look_board.py (M4RWorld: Deliver tasks at plan approval, building and merged, a manual draft, a helper child)
  def test_each_task_in_exactly_one_column(w):
      seed_one_of_each(w); b = w.api("GET", "/api/board?idle=true")
      ids = [c["task_id"] for col in b["columns"].values() for c in col]; assert len(ids) == len(set(ids))
      assert col_of(b, approval_task) == "needs_you" and col_of(b, building_task) == "working"
      assert col_of(b, merged_task) == "done" and col_of(b, draft) == "idle"; w.write_artifact("look_board")
  def test_idle_hidden_but_counted(w):
      b = w.api("GET", "/api/board"); assert b["columns"]["idle"] == [] and b["counts"]["idle"] == 1 and b["idle_shown"] is False
  def test_read_done_leaves_after_24h_unread_stays(w):
      merge(w, t); w.api("POST", f"/api/tasks/{t}/ack"); w.tick(hours=25); assert t not in ids_of(board(w))
      merge(w, u); w.tick(hours=25); assert u in ids_of(board(w))           # positive control: unread stays
  def test_children_fold_under_their_parent(w): ...                            # a helper child
  def test_needs_you_oldest_first(w): ...
  ```
  ```ts
  // Home.test.tsx
  it("shows Needs you, Working and Done; Idle only after Show idle", ...)
  it("tints only Needs you and Done cards", ...)
  it("stacks the columns as sections with counts on a phone", ...)
  it("reports focus on a task page and clears it when hidden", ...)
  // e2e/look-home.spec.ts. Ways it can fail, written first: 1. a column missing or Idle shown by default;
  // 2. a working card tinted; 3. the unread dot surviving a visit to the task; 4. focus not reported, so a
  // plan approval on the open task still pushes; or the push lost when the tab closes; 5. sideways scroll or axe.
  test("the board: columns, Show idle, tints and the unread dot", async ({ page, request }, info) => {
    const ids = (await seed(request, "/_test/board_world"))[info.project.name]!;
    for (const scheme of ["dark", "light"] as const) {
      await page.emulateMedia({ colorScheme: scheme }); await page.goto("/app/");
      await expect(page.getByRole("region", { name: "Idle" })).toHaveCount(0);
      await checkPage(page, `home-${scheme}`); await shoot(page, "t17-home", scheme, info.project.name);
    }
    await page.getByRole("button", { name: "Show idle" }).click();
    await expect(page.getByRole("region", { name: "Idle" })).toBeVisible();
    // open the unread done card's task, come back: its dot is gone
  });
  test("focus: no push while the plan-approval task is open; one push when the tab closes", ...)   // the server's Telegram fake
  ```
- [ ] **Step 2: Run them to see them fail.** Expected: 404 on `/api/board`, and the old sections rendered.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/e2e/test_p2e_home.py`, `pnpm build`, `pnpm test`, `pnpm e2e:p2e` and `pnpm e2e:rp`. The p2e and rp Home screenshots change on purpose; list them in the report.
- [ ] **Step 5: Commit** `feat(web-ui): Home as a board of cards; focus reporting (Pair Task 17)`.

### Task 18: Config errors once, and a run that never got a session (operator reports, 2026-10-19)

Wave W4: needs Task 2 (`attention.py`) and Task 14 (`blockers.normalise`, the crash path with the per-(task, step) count).

Two failures the operator hit on 2026-10-19 that no earlier task covers:
- **The jo-loans validator.** `validators/jo-loans.sh` `store-copy` failed on EPERM writing the clone's `.git/info/exclude`. It came back three times as a red "Delivery failed / blockers" card, with raw paths and a SHA. The cause was the operator's config, not the candidate.
- **A build run with no session.** Run `r_5790c8ebef29` sat `running` with `session_id` NULL for about 20 h, holding an account slot. The heartbeat judges `session_gone` only once a session existed (`core/heartbeat.py:259`).

**Files:**
- Modify:
  - `switchboard/src/switchboard/workflow/validation.py`: classify environment failures;
  - `switchboard/src/switchboard/workflow/core_steps.py`: the validate step's failure path (fence `# Pair Task 18`);
  - `switchboard/src/switchboard/core/heartbeat.py`: the never-started rule;
  - `switchboard/src/switchboard/config.py`: `heartbeat.session_start_seconds` (fenced);
  - `switchboard/src/switchboard/doctor.py`: the `validation config` line (fenced);
  - `switchboard/src/switchboard/attention.py`: the kinds `config_error` (Interrupt) and `config_error.waiting` (Unread) (fenced);
  - `switchboard/src/switchboard/channels/render.py`: `ERROR_WORDS["config_error"]` (fenced);
  - `switchboard/README.md`: `heartbeat.session_start_seconds`;
  - `HOW-IT-WORKS.md` (§5b).
- Test:
  - `switchboard/tests/e2e/test_config_error_once.py`, with artifact `config_error_once.e2e.json`;
  - `switchboard/tests/test_heartbeat.py`.

**Interfaces:**
- **Consumes:** `attention.decide` (Task 2); `crash.first` / `crash.second` and `runs.failed(run, "crash", ...)` (Task 14); `blockers.normalise(text: str) -> str` (Task 14).
- **Produces:**
  ```python
  # validation.py
  def environment_failure(result: CommandResult) -> str | None
      # "permission" (EPERM/EACCES in stderr, or sandbox-exec/bwrap deny), "missing_tool" (exit 126/127),
      # "usage" (exit 64): the command could not run as configured; None for an ordinary test failure
  CONFIG_ERROR_TEXT = "The {repo} check `{name}` can't run as configured: {reason}. Fix it in the validator, then Retry."
  # render.py: ERROR_WORDS["config_error"] = "can't run as configured"
  # core_steps: a required command whose environment_failure is not None. The first occurrence raises a
  #   `failure` question, error_kind "config_error", event "config_error" (Interrupt, blocking), attention key
  #   f"config_error:{repo}:{name}:{normalise(first stderr line)}".
  #   A later delivery with the same OPEN key raises no question: its validate step waits
  #   (stage.reason = "waiting_config", quiet line "waiting on a config fix") and records a non-blocking
  #   `config_error.waiting` (Unread), keyed f"config_error:{task_id}:...". Answering Retry on the open item,
  #   or closing it, re-runs validate on every task waiting on that key.
  # heartbeat: a run `running`/`starting` with session_id None for > heartbeat.session_start_seconds (default 300)
  #   -> cause "never_started" -> runs.failed(run, "crash", "never_started"), the crash path of Task 14
  #   (counted once per (task, step); no session, so the first branch restarts quietly; the second is one interrupt)
  ```

- [ ] **Step 1: Write the failing tests.**
  ```python
  def test_validator_eperm_is_one_config_error(w):
      a = w.deliver(); w.validator_fails(a, "store-copy", stderr="...exclude: Operation not permitted", code=1)
      q = w.question(); assert q["body"]["error_kind"] == "config_error"
      assert w.telegram_texts()[-1].startswith("The platform check `store-copy` can't run as configured: ")
      assert "/Users/" not in w.telegram_texts()[-1] and "4c629d" not in w.telegram_texts()[-1]
  def test_same_config_error_on_a_second_delivery_does_not_interrupt(w):
      ...; b = w.deliver(); w.validator_fails(b, "store-copy", stderr=same, code=1)
      assert len(w.telegram_texts()) == 1 and w.task(b)["stage"]["reason"] == "waiting_config"
  def test_retry_on_the_open_item_reruns_the_waiting_task(w): ...   # answer Retry -> validate re-runs for task b
  def test_ordinary_test_failure_is_not_a_config_error(w): ...  # exit 1, assertion output -> correction as today
  def test_missing_tool_exit_127_is_a_config_error(w): ...
  # test_heartbeat.py
  def test_run_without_a_session_is_never_started_after_300s(): ...  # 299 s -> None; 301 s -> "never_started"
  def test_never_started_restarts_once_then_one_interrupt(w): ...
  ```
- [ ] **Step 2: Run them to see them fail.** `uv run pytest -q tests/e2e/test_config_error_once.py tests/test_heartbeat.py -k "config_error or never_started"`; expect failures on the missing `error_kind` and cause.
- [ ] **Step 3: Implement** the signatures above. `doctor` gains a `validation config` WARN that lists the open `config_error` keys with their plain text.
- [ ] **Step 4: Run them to pass,** plus `tests/e2e/test_m4_validation*.py tests/e2e/test_m4r*.py tests/test_heartbeat.py`.
- [ ] **Step 5: Commit** `fix(switchboard): config errors reach the operator once; a run with no session is restarted (Pair Task 18)`.

---


### Task 19: The supervisor picks the workflow and steers (design A, operator-approved 2026-10-19)

**Status: dropped** (operator, 2026-10-19). **Reason:** design A (`start_work`, `steer`, `split` over fixed kinds) is the step B makes redundant: in B the orchestrator composes the workflow itself, so picking among kinds and steering a Pair round cap have nothing to act on. **Superseded by roadmap 031.**

Nothing in this build consumes it. Task 22's Start work uses the existing issue-delivery tools instead of `start_work` (S10), and Task 24's Decisions lists `task.created` (origin `orchestrator`) and `question.escalated` instead of `task.workflow_choice` and `task.steered` (S11).

### Task 20: YOLO everywhere (operator-approved 2026-10-19)

Wave W4: needs Task 7 (the policy's Pair branches and `PairGuardWorld`) and Task 15 (it regenerates `m4s_rule_of_two.e2e.json` first; Task 20 regenerates it next; no later task does). The Pair rows it pins (L13, `test_what_yolo_never_changes`, `test_pair_roles_and_orchestrator_are_never_yolo`) test the dormant blocks through `PairGuardWorld`'s hand-built spec.

**Files:**
- Modify:
  - `switchboard/src/switchboard/config.py` (`Settings.yolo`, `RepoConfig.yolo: bool | None`, `repo_yolo`; fence `# Pair Task 20`)
  - `switchboard/src/switchboard/core/grants.py` (`config_grants` reads `repo_yolo`; the source in the reason)
  - `switchboard/src/switchboard/runtimes/base.py` (`RunSpec.yolo`; fenced)
  - `switchboard/src/switchboard/core/runs.py` (`_spec` sets `yolo`; fenced)
  - `switchboard/src/switchboard/runtimes/policy.py` (`decide(..., yolo=False)`, the yolo deny; fenced)
  - `switchboard/src/switchboard/runtimes/claude.py` (passes `yolo=spec.yolo`; fenced)
  - `switchboard/src/switchboard/runtimes/codex.py` (`approval_for(spec)` at thread start and in `_turn_params`; fenced)
  - `switchboard/src/switchboard/security/rule_of_two.py` (Codex on a yolo repo; fenced)
  - `switchboard/src/switchboard/security/probe.py` (`_yolo` uses `repo_yolo` and covers Codex; fenced)
  - `switchboard/src/switchboard/doctor.py` (`_yolo_checks` text; fenced)
  - the test config builders that pin an ask or a non-yolo verdict set `yolo: false` (L12; fenced `# Pair Task 20`): at least `switchboard/tests/conftest.py` (`config`), `tests/test_rule_of_two.py` (`make_config`) and `tests/e2e/test_m4s_rule_of_two.py` (`make_config`), plus each E2E world config writer that the full run shows failing on an ask
  - `switchboard/tests/test_policy_yolo.py`, `tests/test_rule_of_two_yolo.py`, `tests/test_doctor_yolo.py`, `tests/test_grants.py` (pins; failure mode 6 of `test_rule_of_two_yolo.py` is reversed)
  - `switchboard/README.md` (the `yolo` settings key; the "Yolo mode" section)
  - `HOW-IT-WORKS.md` (§6, the yolo bullet)
- Test:
  - `switchboard/tests/e2e/test_yolo_everywhere.py`, artifact `yolo_everywhere.e2e.json`
  - regenerated `m4s_rule_of_two.e2e.json`

**Interfaces:**
- **Consumes:** `grants.config_grants`, `policy.decide`/`_decide`/`request_kinds`/`excluded_programs`, the Pair branch of `decide` (Task 7), `RunSpec.pair_role` (Task 1), Codex `APPROVAL` and `_turn_params`, probe `_yolo`, doctor `_yolo_checks`.
- **Produces:**
  ```python
  # config.py
  Settings.yolo: bool = True                    # switchboard.yaml; the global default (L12)
  RepoConfig.yolo: bool | None = None           # repos.yaml; None inherits Settings.yolo
  def repo_yolo(config: Config, alias: str) -> bool    # repo.yolo if not None else config.settings.yolo; KeyError unknown alias
  # core/grants.py
  def config_grants(config: Config) -> list[Grant]
      # one `yolo:<alias>` grant per repo where repo_yolo is true; reason "repos.yaml yolo: true" when the repo
      # sets it, "switchboard.yaml yolo: true (inherited)" when inherited; the revoke refusal says
      # "set yolo: false on <alias> in repos.yaml"
  # runtimes/base.py
  RunSpec.yolo: bool = False
  # core/runs.py _spec: yolo = repo_yolo(config, task.repo) and spec.pair_role is None   (L13: Pair runs ignore it)
  # runtimes/policy.py
  DENY_YOLO_OUTSIDE = "outside the worktree: denied (yolo: nobody is asked); work inside the worktree"
  DENY_YOLO_SKILL = "this skill changed since it was checked: denied (yolo: nobody is asked)"
  DENY_YOLO_UNSANDBOXED = ("this command would run outside the Bash sandbox: denied (yolo: nobody is asked);"
                           " drop the escape flag or the excluded program")
  DENY_YOLO_ASK = "denied (yolo: nobody is asked); find another way, or report the blocker in your result"
  def yolo_deny_reason(tool_name: str, tool_input: dict[str, Any], cwd: Path, *,
                       unsandboxed: frozenset[str] | None) -> str
      # Skill -> DENY_YOLO_SKILL; Bash (escape flag, excluded program, sandbox off) -> DENY_YOLO_UNSANDBOXED;
      # an edit or read tool with a path outside cwd -> DENY_YOLO_OUTSIDE; anything else -> DENY_YOLO_ASK
  decide(..., yolo: bool = False) -> Decision
      # last, after grants: yolo and the result is "ask" -> Decision("deny", yolo_deny_reason(...)).
      # Never turns a deny into anything else; AskUserQuestion is not a policy ask (L13) and stays as it is
  # runtimes/codex.py
  APPROVAL_YOLO = "never"
  def approval_for(spec: RunSpec) -> str    # APPROVAL_YOLO when spec.yolo, else APPROVAL ("on-request");
      # used in the thread/start params and in _turn_params. sandboxPolicy is unchanged; a Pair reviewer
      # (spec.yolo is False, L13) keeps Task 8's handling
  # security/probe.py
  def _yolo(world, role, runtime, alias) -> bool
      # repo_yolo(world.config, alias) or a grant covering bash; Claude and Codex; never pair_author,
      # pair_reviewer or the orchestrator
  # security/rule_of_two.py: a Codex run with yolo: RunFacts.yolo True -> "bash_unasked" in sensitive_access,
  #   no "operator_answers_asked_calls" human gate, and no "yolo:bash_unasked_unsandboxed" (approvals off means
  #   no command leaves the Codex sandbox)
  # doctor._yolo_checks: one WARN per yolo repo naming its source ("from switchboard.yaml" or "set in repos.yaml");
  #   the "still holding" text: "edits outside the worktree, a changed-skill Skill call and excluded commands are
  #   denied with a reason to the agent, never asked"; and "Codex runs with approvals off (approvalPolicy never),
  #   inside its sandbox"; fix: "set yolo: false on <alias> in repos.yaml, or yolo: false in switchboard.yaml"
  ```
- **Unchanged, and each pinned by a test row below:** the Bash sandbox, the egress allowlist and the credential scrub; Pair's push and gh guards (Task 7); the pre-push secrets scan; the plan gate; the PR; the orchestrator's closed tool list and `orchestrator/policy.py` (the chat is never yolo).

- [ ] **Step 1: Write the failing tests.** `test_yolo_everywhere.py`'s docstring lists the failure modes first: a repo that does not inherit the default, or one that cannot opt out; a remaining ask still raising an operator question; a deny with no reason for the agent; Codex still asking, or leaving its sandbox; the guards, the scan, the plan gate or the orchestrator loosened by yolo; doctor silent about an inherited yolo.
  ```python
  # tests/e2e/test_yolo_everywhere.py (M4SWorld capture; PairGuardWorld for the guard row)
  def test_repos_inherit_the_global_default(tmp_path):
      cfg = load_config(tmp_path, settings={}, repos=[{"alias": "app"}, {"alias": "lib", "yolo": False}])
      assert cfg.settings.yolo is True and repo_yolo(cfg, "app") is True and repo_yolo(cfg, "lib") is False
      assert [g.id for g in grants.config_grants(cfg)] == ["yolo:app"]
      assert "inherited" in grants.config_grants(cfg)[0].reason
  def test_global_off_and_one_repo_on(tmp_path):
      cfg = load_config(tmp_path, settings={"yolo": False}, repos=[{"alias": "app", "yolo": True}, {"alias": "lib"}])
      assert [g.id for g in grants.config_grants(cfg)] == ["yolo:app"]
  @pytest.mark.parametrize("tool,inp,reason", [
      ("Write", {"file_path": "/etc/x"}, DENY_YOLO_OUTSIDE),
      ("Bash", {"command": "docker ps"}, DENY_YOLO_UNSANDBOXED),                     # an excluded program
      ("Bash", {"command": "ls", "dangerouslyDisableSandbox": True}, DENY_YOLO_UNSANDBOXED),
      ("Skill", CHANGED_SKILL_INPUT, DENY_YOLO_SKILL)])
  def test_remaining_asks_are_denied_with_a_reason_never_asked(w, tool, inp, reason):
      r = w.can_use_tool(builder(w), tool, inp)
      assert r.behavior == "deny" and r.message == reason and w.questions() == []
  def test_in_worktree_work_runs_unasked_and_is_audited(w):
      assert w.can_use_tool(builder(w), "Bash", {"command": "uv run pytest -q"}).behavior == "allow"
      assert w.events("permission.auto_allowed")[-1]["grant_id"] == "yolo:app"
  def test_repo_with_yolo_false_still_asks(w):                       # positive control
      assert w.can_use_tool(builder(w, repo="lib"), "Write", {"file_path": "/etc/x"}).behavior == "ask"
  def test_codex_worker_runs_with_approvals_off_inside_its_sandbox(w):
      start_codex_builder(w, repo="app")
      assert w.codex_log("thread/start")[-1]["params"]["approvalPolicy"] == "never"
      p = w.codex_log("turn/start")[-1]["params"]
      assert p["approvalPolicy"] == "never" and p["sandboxPolicy"]["type"] == "workspaceWrite"
      assert p["sandboxPolicy"]["networkAccess"] is False
      start_codex_builder(w, repo="lib"); assert w.codex_log("turn/start")[-1]["params"]["approvalPolicy"] == "on-request"
      w.write_artifact("yolo_everywhere")
  def test_what_yolo_never_changes(w, guard_world):
      assert claude_facts(w.claude_client(builder(w)).options)["sandbox"]["enabled"] is True
      assert guard_world.can_use_tool(author(guard_world), "Bash", {"command": "git push origin main"}).behavior == "deny"
      assert guard_world.run_spec(author(guard_world)).yolo is False                     # Pair runs ignore yolo (L13)
      assert set(TOOL_NAMES) == USER_WAKE_TOOLS | set(UNGATED_TOOLS)                   # orchestrator: the closed list, unchanged
      assert "yolo" not in inspect.getsource(orchestrator_policy)
  def test_ask_user_question_is_unchanged(w):                         # L13: a decision, not a policy ask
      assert w.can_use_tool(builder(w), "AskUserQuestion", {"questions": [Q]}).behavior == "allow"
  # tests/test_rule_of_two_yolo.py (mode 6 reversed)
  async def test_codex_run_of_a_yolo_repo_is_yolo_without_an_unsandboxed_leg(tmp_path):
      v = await one(yolo_config(tmp_path), tmp_path, "builder", runtime="codex")
      assert v.facts.yolo is True and "bash_unasked" in v.legs.sensitive_access
      assert "yolo:bash_unasked_unsandboxed" not in v.legs.external
      assert "operator_answers_asked_calls" not in v.legs.human_gate
  async def test_pair_roles_and_orchestrator_are_never_yolo(tmp_path): ...
  # tests/test_doctor_yolo.py
  def test_inherited_yolo_line_names_its_source(config): assert "from switchboard.yaml" in by_name(checks, "yolo app").detail
  def test_yolo_line_says_denied_never_asked_and_codex_never(config): ...
  ```
- [ ] **Step 2: Run them to see them fail.** Run `uv run pytest -q tests/e2e/test_yolo_everywhere.py tests/test_rule_of_two_yolo.py tests/test_doctor_yolo.py`. Expected: `AttributeError: 'Settings' object has no attribute 'yolo'`, `ask` instead of `deny`, and `"on-request"`.
- [ ] **Step 3: Implement** the signatures above. In each test config builder that the full run shows failing on an ask, set `yolo: false`, and list every builder in the report.
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/test_policy.py tests/test_policy_yolo.py tests/test_grants.py tests/e2e/test_yolo_grants.py tests/e2e/test_repolish_presets.py tests/e2e/test_m4s_tools.py tests/e2e/test_chat_approvals.py tests/e2e/test_pair_guards.py tests/e2e/test_pair_profiles.py`. Then run `tests/e2e/test_m4s_rule_of_two.py` with `SWITCHBOARD_UPDATE_ARTIFACTS=1` once and read the diff: only the yolo rows may change.
- [ ] **Step 5: Commit** `feat(switchboard): yolo everywhere: on by default, Codex approvals off, remaining asks denied (Pair Task 20)`.

### Task 21: UI: the Feed

Wave W5: needs Task 16 (the card's dot and preview rules, the browser world), Task 5 (`ack`) and Task 3 (`sent_at`, the attention items the callers record). Scope change: no Pair entries; threads are Deliver and manual tasks.

**Files:**
- Create:
  - `switchboard/src/switchboard/web/feed_api.py`
  - `switchboard/web-ui/src/pages/Feed.tsx`
  - `switchboard/web-ui/src/components/FeedThread.tsx`
  - `switchboard/web-ui/e2e/look-feed.spec.ts`
- Modify:
  - `switchboard/src/switchboard/web/api.py` (mount `feed_router`, fenced)
  - `switchboard/web-ui/src/App.tsx` (route `/feed`, fenced)
  - `switchboard/web-ui/src/api/queries.ts` (fenced)
  - `switchboard/web-ui/src/live/LiveEvents.tsx` (`keysFor` adds `keys.feed`; fenced)
  - `switchboard/web-ui/src/styles.css` (fenced)
  - `switchboard/tests/e2e/look_server.py` (`/_test/feed_world`, fenced)
  - `HOW-IT-WORKS.md` (§11 "The dashboard")
- Test:
  - `switchboard/tests/e2e/test_look_feed.py`, artifact `look_feed.e2e.json`
  - `switchboard/web-ui/src/pages/Feed.test.tsx`
  - `switchboard/web-ui/e2e/look-feed.spec.ts`, screenshots `e2e/screens/look-t21-*.png`

**Interfaces:**
- **Consumes:** `attention_items` rows (Tasks 2 to 5; decisions `interrupt` and `unread`), `task.worktree` events, `cards.preview_text` and `Dot` (Task 16), `attention_store.unread_tasks` and `POST /api/tasks/{id}/ack` (Tasks 2, 5).
- **Produces** (L3):
  ```python
  # web/feed_api.py
  WAITING_DELAY = timedelta(seconds=60)
  ENTRIES_PER_THREAD = 5
  FeedKind = Literal["turn_finished", "waiting", "worktree_created", "pr_opened", "pr_merged"]
  FEED_KINDS: dict[str, FeedKind] = {
      "run.turn_finished": "turn_finished",
      "deliver.plan_approval": "waiting", "plan_mode.ready": "waiting",
      "permission.asked": "waiting", "decision.asked": "waiting",
      "agent.escalate": "waiting", "routine.escalated": "waiting", "budget.cap": "waiting",
      "gate.grant": "waiting", "gate.helper_proposal": "waiting", "gate.linear_held": "waiting",
      "pr.ready": "pr_opened", "review.ready": "pr_opened", "pr.merged": "pr_merged"}
      # plus the `task.worktree` event -> "worktree_created"; any other kind is not a feed entry
  def entry_kind(event_kind: str) -> FeedKind | None
  class FeedEntryOut(BaseModel): id: str; kind: FeedKind; at: str; text: str; preview: str
      # text: Core's plain sentence ("Builder finished its turn", "Waiting for you: Plan ready",
      #   "Worktree created on sb/t_x-add-login", "PR #12 opened", "PR #12 merged");
      # preview: preview_text of the run's newest run.message at or before `at` ("" when none)
  class FeedThreadOut(BaseModel):
      task_id: str; title: str; repo: str; branch: str | None; dot: Dot
      running: bool; unread: bool; last_at: str; more: int; entries: list[FeedEntryOut]   # newest first, at most 5
  class FeedOut(BaseModel):
      pinned: list[FeedThreadOut]; threads: list[FeedThreadOut]; unread: int; next_before: str | None
  def feed(core: Core, config: Config, now: datetime, *, before: datetime | None, limit: int) -> FeedOut
      # a "waiting" entry is shown only while its item is open and created_at <= now - WAITING_DELAY (an item
      #   answered sooner never appears); threads with a live run are `pinned`, whatever their age; the rest
      #   newest last_at first, paged by `before`; unread = threads whose task is in unread_tasks
  # feed_router(core, config):
  GET /api/feed?before=<iso>&limit=30 -> FeedOut        # limit 1..100
  GET /api/feed/unread -> {"unread": int}                # the nav badge (Task 25)
  ```
  ```ts
  // queries.ts (fenced)
  keys.feed = ["feed"] as const;  export const useFeed = () => ...;  export const useFeedUnread = () => ...
  // FeedThread.tsx: <FeedThread thread onOpen /> is a disclosure; opening it calls POST /api/tasks/{id}/ack
  //   (the attention gate's acknowledgement) and invalidates keys.feed, the ["board"] prefix and keys.card(id);
  //   the entry text and preview are text nodes
  // Feed.tsx at /feed: <h1>Feed</h1>, a "Running" group (pinned), then the stream, "Older" pages by next_before
  ```

- [ ] **Step 1: Write the failing tests.** `test_look_feed.py`'s docstring lists the failure modes first: a waiting entry shown at once, or never; an answered question still listed as waiting; a running thread scrolled out of sight; an opened thread still unread on Home; agent text rendered as markup; entries of two tasks mixed in one thread.
  ```python
  # tests/e2e/test_look_feed.py (M4RWorld: Deliver tasks for worktree, turn, waiting and PR entries; a manual run)
  def test_entries_by_kind_threaded_by_task(w):
      t = deliver_to_merge(w); kinds = [e["kind"] for e in thread(w, t)["entries"]]
      assert {"worktree_created", "turn_finished", "pr_opened", "pr_merged"} <= set(kinds)
      assert all(e_task(w, e) == t for e in thread(w, t)["entries"]); w.write_artifact("look_feed")
  def test_waiting_shows_only_after_the_delay(w):
      reach_plan_approval(w, t); w.tick(seconds=59); assert "waiting" not in kinds_of(w, t)
      w.tick(seconds=2); assert "waiting" in kinds_of(w, t)
  def test_answered_in_time_is_never_waiting(w):
      reach_plan_approval(w, t); w.tick(seconds=30); approve_plan(w, t); w.tick(seconds=60); assert "waiting" not in kinds_of(w, t)
  def test_running_threads_are_pinned(w):
      old = start_long_run(w); w.tick(hours=3); make_noise_elsewhere(w, n=40)
      f = w.api("GET", "/api/feed?limit=5"); assert old in [p["task_id"] for p in f["pinned"]]
  def test_opening_a_thread_acknowledges_through_the_gate(w):
      turn_finished_event(w, t); assert w.api("GET", "/api/feed/unread")["unread"] == 1
      w.api("POST", f"/api/tasks/{t}/ack")
      assert w.api("GET", "/api/feed/unread")["unread"] == 0 and t not in attention_store.unread_tasks(w.core)
  def test_preview_is_plain_text(w): ...   # the hostile message -> its cleaned first two lines
  ```
  ```ts
  // Feed.test.tsx
  it("pins running threads above the stream", ...)
  it("opening a thread posts ack and clears its unread mark", ...)
  it("renders entry previews as text", ...)
  // e2e/look-feed.spec.ts. Ways it can fail, written first: 1. a running thread not at the top; 2. an
  // opened thread still unread on Home or in the badge; 3. agent text as HTML; 4. sideways scroll or axe.
  test("the feed: pinned running threads; opening a thread acknowledges it", async ({ page, request }, info) => {
    const ids = (await seed(request, "/_test/feed_world"))[info.project.name]!;
    for (const scheme of ["dark", "light"] as const) {
      await page.emulateMedia({ colorScheme: scheme }); await page.goto("/app/feed");
      await expect(page.getByRole("region", { name: "Running" }).getByText(ids.runningTitle)).toBeVisible();
      await checkPage(page, `feed-${scheme}`); await shoot(page, "t21-feed", scheme, info.project.name);
    }
    await page.getByRole("button", { name: new RegExp(ids.unreadTitle) }).click();
    await page.goto("/app/"); // the card's unread dot is gone
  });
  ```
- [ ] **Step 2: Run them to see them fail.** Expected: 404 on `/api/feed`, and no `/feed` route.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `pnpm build` and `pnpm test`.
- [ ] **Step 5: Commit** `feat(web-ui): the Feed, threaded by task, with running threads pinned (Pair Task 21)`.

### Task 22: UI: Issues

Wave W5: needs Task 16 (the browser world). Scope change (S10): Start work uses the existing `create_delivery` path for an issue (`deliver_github_issue`, `deliver_linear_issue`), which already links the task to its issue; no `start_work`, no new orchestrator tool.

**Files:**
- Create:
  - `switchboard/src/switchboard/web/issues_api.py`
  - `switchboard/web-ui/src/pages/Issues.tsx`
  - `switchboard/web-ui/e2e/look-issues.spec.ts`
- Modify:
  - `switchboard/src/switchboard/github_issues/api.py` (`list_updated(..., include_prs=False)`; fence `# Pair Task 22`)
  - `switchboard/src/switchboard/web/api.py` (mount `issues_router` with the `chat` callable that `POST /api/chat` uses; fenced)
  - `switchboard/src/switchboard/orchestrator/prompt.py` (one line for "Start work on <ref>."; fenced)
  - `switchboard/tests/test_m4s_wake.py` and the orchestrator prompt pins, only if the prompt line moves a pinned hash (list each in the report)
  - `switchboard/web-ui/src/App.tsx` (route `/issues`, fenced)
  - `switchboard/web-ui/src/api/queries.ts` (fenced)
  - `switchboard/web-ui/src/styles.css` (fenced)
  - `switchboard/tests/e2e/look_server.py` (`/_test/issues_world` with the fake gh runner of `p2b_server.py` and the fake Linear transport of `m4l_server.py`; fenced)
  - `HOW-IT-WORKS.md` (§11 "The dashboard")
- Test:
  - `switchboard/tests/e2e/test_look_issues.py`, artifact `look_issues.e2e.json` (a `LookIssuesWorld` there, composing `IssuesWorld` from `p2b_harness.py` and `LinearWorld` from `m4l_harness.py`, with the M4S `SteeringBrain`)
  - `switchboard/web-ui/src/pages/Issues.test.tsx`
  - `switchboard/web-ui/e2e/look-issues.spec.ts`, screenshots `e2e/screens/look-t22-*.png`

**Interfaces:**
- **Consumes:** `IssuesApi.list_updated` and `viewer_login` (the allowlisted read-only gh calls); `LinearClient.discover` and `viewer` (the existing GraphQL documents); `settings.linear.label`; `RepoConfig.github`; `tasks.github_issue` and `task_sources`; `steps.clean`; the `chat` callable of `POST /api/chat`; the orchestrator tools `deliver_github_issue` and `deliver_linear_issue` (existing, `USER_WAKE_TOOLS`).
- **Produces** (L4, L5):
  ```python
  # github_issues/api.py
  async def list_updated(self, slug, *, label, assignee, since, include_prs: bool = False) -> Listed
      # include_prs keeps the rows the issues endpoint returns for PRs (is_pr), so no new gh argv is needed
  # web/issues_api.py
  ISSUES_CACHE_S = 60
  REF_RE = re.compile(r"^(github:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9]+|linear:[A-Z][A-Z0-9]*-[0-9]+)$")
  class IssueRowOut(BaseModel):
      ref: str                     # "github:o/r#12" | "linear:ENG-12"
      source: Literal["github", "linear"]; kind: Literal["issue", "pr"]
      repo: str | None             # the alias whose `github` slug matches; Linear: the routed repo or None
      title: str                   # steps.clean: one plain line, tags and controls removed
      url: str; assignees: list[str]; mine: bool
      status: str                  # GitHub: "Open" | "Open PR"; Linear: state.name (cleaned); a linked task: its stage word
      updated_at: str; task_id: str | None
  class IssuesOut(BaseModel): rows: list[IssueRowOut]; fetched_at: str; problems: list[str]
      # problems: one plain line per source that failed ("GitHub: not signed in", "Linear: rate limited until 11:00 UTC")
  def issue_rows(core, config, gh: IssuesApi | None, linear: LinearClient | None) -> IssuesOut   # async
      # GitHub: every repo with `github` set, list_updated(slug, label=None, assignee=None, since=None,
      #   include_prs=True); mine = viewer_login() in assignees. Linear: discover(label=settings.linear.label,
      #   since=None, after=...) up to 2 pages; mine = assignee id == viewer().id. Cached ISSUES_CACHE_S as a whole
  # issues_router(core, config, chat):
  GET  /api/issues?tab=all|me|prs|issues -> IssuesOut     # the tab filters the cached rows
  POST /api/issues/start {"ref": str} -> 202 {"status": "queued"}
      # 422 unless REF_RE; 404 unless the ref is in the cached rows; 409 when the row already has a task, or the
      # orchestrator is off; otherwise chat(f"Start work on {ref}.") — the operator's own message, carrying only
      # the validated ref, never the issue's text (L5)
  # orchestrator/prompt.py (one line, fenced): '"Start work on <ref>." comes from the Issues page: call
  #   deliver_github_issue(issue=<owner/repo#n>, start=true) for a github: ref, or
  #   deliver_linear_issue(issue=<KEY-n>, start=true) for a linear: ref; they read the issue fenced.'
  ```
  ```ts
  // queries.ts (fenced): keys.issues = (tab) => ["issues", tab] as const; useIssues(tab); useStartWork()
  // Issues.tsx at /issues: <h1>Issues</h1>; tabs All · Me · PRs · Issues (role="tablist"; ?tab=); a table on
  //   desktop, a list on a phone; per row: source icon, ref, title (text), assignee pills, a status pill, age,
  //   and "Start work" (disabled with the reason when the row has a task — it links "Open task" instead — or
  //   the orchestrator is off); problems shown as one notice each
  ```

- [ ] **Step 1: Write the failing tests.** `test_look_issues.py`'s docstring lists the failure modes first: a PR missing, or an issue counted twice; "Me" built from the wrong identity; an issue title reaching the chat or the page as markup; a second Start for a linked issue; gh or Linear asked again inside 60 s; one failing source hiding the other.
  ```python
  # tests/e2e/test_look_issues.py
  def test_lists_github_issues_prs_and_linear(w):
      w.gh.issues("o/app", [issue(12, assignees=["me"]), pr(13)]); w.linear.issues([lin("ENG-1", assignee=w.linear.viewer_id)])
      rows = w.api("GET", "/api/issues")["rows"]
      assert {(r["ref"], r["kind"]) for r in rows} == {("github:o/app#12", "issue"), ("github:o/app#13", "pr"),
                                                       ("linear:ENG-1", "issue")}
      assert [r["ref"] for r in w.api("GET", "/api/issues?tab=me")["rows"]] == ["github:o/app#12", "linear:ENG-1"]
      w.write_artifact("look_issues")
  def test_cached_for_60s(w): get(w); get(w); assert w.gh.calls("issues") == 1; w.tick(seconds=61); get(w); assert w.gh.calls("issues") == 2
  def test_untrusted_title_is_cleaned(w):
      w.gh.issues("o/app", [issue(14, title="<img src=x onerror=alert(1)> Fix\nlogin")])
      assert row(w, "github:o/app#14")["title"] == "Fix"
  def test_start_work_sends_only_the_ref(w):
      w.api("POST", "/api/issues/start", {"ref": "github:o/app#14"}, status=202)
      assert w.operator_messages()[-1] == "Start work on github:o/app#14."
      w.brain.script_tool("deliver_github_issue", {"issue": "o/app#14", "start": True})
      w.settle(); tid = row(w, "github:o/app#14")["task_id"]; assert tid is not None and w.task(tid)["workflow"] == "deliver"
  def test_start_refused_for_a_linked_row_or_an_unknown_ref(w):
      w.api("POST", "/api/issues/start", {"ref": "github:o/app#999"}, status=404)
      w.api("POST", "/api/issues/start", {"ref": "github:o/app#14; rm -rf"}, status=422)
      link_task(w, "github:o/app#12"); w.api("POST", "/api/issues/start", {"ref": "github:o/app#12"}, status=409)
  def test_one_source_down_keeps_the_other(w):
      w.linear.fail("RATELIMITED"); out = w.api("GET", "/api/issues")
      assert any(r["source"] == "github" for r in out["rows"]) and out["problems"][0].startswith("Linear: ")
  ```
  ```ts
  // Issues.test.tsx
  it("filters by tab and keeps the tab in the URL", ...)
  it("renders titles as text", ...)
  it("disables Start work on a row with a task and links the task", ...)
  // e2e/look-issues.spec.ts. Ways it can fail, written first: 1. a tab showing the wrong rows; 2. a title as
  // HTML; 3. Start work enabled on a linked row; 4. sideways scroll on a phone (a wide table) or axe.
  test("issues: tabs, pills, Start work", async ({ page, request }, info) => { /* seed /_test/issues_world;
     each scheme: goto /app/issues, checkPage, shoot("t22-issues"); click "Me" -> rows; Start work -> a toast
     "Asked the orchestrator to start github:o/app#12" */ });
  ```
- [ ] **Step 2: Run them to see them fail.** Expected: 404 on `/api/issues`, and `TypeError: list_updated() got an unexpected keyword argument 'include_prs'`.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/test_p2b_api.py tests/e2e/test_p2b_intake.py tests/e2e/test_m4l_intake.py tests/test_m4s_wake.py`, `pnpm build` and `pnpm test`.
- [ ] **Step 5: Commit** `feat(web-ui): Issues from GitHub and Linear, with Start work through the orchestrator (Pair Task 22)`.

### Task 23: UI: Worktrees

Wave W5: needs Task 16 (the card's `Dot` and state words, the browser world) and Task 5. New task's prefill is the existing `useNewTask().open({ repo })`.

**Files:**
- Create:
  - `switchboard/src/switchboard/web/worktrees_api.py`
  - `switchboard/web-ui/src/pages/Worktrees.tsx`
  - `switchboard/web-ui/e2e/look-worktrees.spec.ts`
- Modify:
  - `switchboard/src/switchboard/core/worktrees.py` (`is_dirty`; fence `# Pair Task 23`)
  - `switchboard/src/switchboard/core/workspace_sweep.py` (`sweep_task`, the loop body for one task; `sweep_closed_workspaces` calls it)
  - `switchboard/src/switchboard/web/api.py` (mount `worktrees_router`, fenced)
  - `switchboard/web-ui/src/App.tsx` (route `/worktrees`, fenced)
  - `switchboard/web-ui/src/api/queries.ts` (fenced)
  - `switchboard/web-ui/src/styles.css` (fenced)
  - `switchboard/tests/e2e/look_server.py` (`/_test/worktrees_world`, fenced)
  - `HOW-IT-WORKS.md` (§11 "The dashboard")
- Test:
  - `switchboard/tests/e2e/test_look_worktrees.py`, artifact `look_worktrees.e2e.json` (`M4RWorld`: real git worktrees)
  - `switchboard/web-ui/src/pages/Worktrees.test.tsx`
  - `switchboard/web-ui/e2e/look-worktrees.spec.ts`, screenshots `e2e/screens/look-t23-*.png`

**Interfaces:**
- **Consumes:** `tasks.worktree`, `records.live_workspaces`, `RunManager.close_task` (the removal path: `plan_keep.keep_plan_for_task`, `before_remove`, `worktrees.release_worktree`), `workspace_sweep`, `plan_keep.list_plans`, `cards.Dot`, `NewTaskApi.open({ repo })`.
- **Produces** (L6, L7):
  ```python
  # core/worktrees.py
  def is_dirty(repo: RepoConfig, worktree: Path) -> bool | None
      # `status --porcelain --untracked-files=no` through the admin-dir pin and timeout changed_files uses
      #   (never the worktree's own .git file); None when the admin dir is missing or git fails. Blocking
  # core/workspace_sweep.py
  async def sweep_task(core: Core, lifecycle: Any, task_id: str) -> bool   # one closed task's leftovers; True if cleaned
  # web/worktrees_api.py
  WORKTREES_CACHE_S = 60          # disk use and dirty only; the rows themselves are read fresh
  DISK_WALK_CAP = 200_000         # entries; past it disk_bytes is None
  def disk_bytes(path: Path, *, cap: int = DISK_WALK_CAP) -> int | None   # os.scandir walk, never follows symlinks
  class WorktreeRowOut(BaseModel):
      path: str; repo: str; branch: str | None
      task_id: str | None; task_title: str | None; task_status: str | None
      kind: Literal["task", "workspace", "leftover"]
          # task: an open task's worktree; workspace: a live workflow workspace (a Deliver candidate);
          # leftover: a closed task's worktree still on disk
      dot: Dot; state: str               # the card's state word for the task ("Working", "Needs you", ...)
      age_seconds: int; disk_bytes: int | None; dirty: bool | None
      live_run: bool; can_clean: bool    # can_clean: kind task with no live run, or kind leftover
  class WorktreesOut(BaseModel): rows: list[WorktreeRowOut]; total_bytes: int
  # worktrees_router(manager, lifecycle):
  GET  /api/worktrees -> WorktreesOut
  POST /api/worktrees/cleanup {"task_id": str} -> {"removed": str, "plan_kept": bool}
      # 404 unknown task or no worktree; 409 "a run is live" while a run is starting/running; 409 for kind
      #   workspace ("in use by its delivery"); open task -> manager.close_task(task_id, "cancelled");
      #   leftover -> sweep_task; plan_kept = plan_keep.list_plans(state_dir, task_id) is non-empty
  ```
  ```ts
  // queries.ts (fenced): keys.worktrees = ["worktrees"] as const; useWorktrees(); useCleanWorktree()
  // Worktrees.tsx at /worktrees: <h1>Worktrees</h1>; a table on desktop (Repo, Branch, Task, Agent, Age, Disk,
  //   Dirty), a list on a phone; per row: "Open task" (a link), "Clean up" only when can_clean, through
  //   useConfirm: "Close <title> and remove its worktree? The branch and its commits stay; the plan is kept."
  //   (an open task) or "Remove the leftover worktree of <title>?" (a leftover); "New task here" calls
  //   useNewTask().open({ repo })
  ```

- [ ] **Step 1: Write the failing tests.** `test_look_worktrees.py`'s docstring lists the failure modes first: a worktree missing, or listed twice; Clean up offered or accepted while a run is live; the plan lost by a cleanup; a dirty flag read through the worktree's own `.git` file; a disk walk that follows a symlink out of the worktree or never ends.
  ```python
  # tests/e2e/test_look_worktrees.py
  def test_lists_every_worktree(w):
      live = running_task(w); idle = idle_task(w); left = leftover_task(w)
      rows = {r["task_id"]: r for r in w.api("GET", "/api/worktrees")["rows"]}
      assert rows[live]["live_run"] is True and rows[live]["can_clean"] is False
      assert rows[idle]["can_clean"] is True and rows[left]["kind"] == "leftover"; w.write_artifact("look_worktrees")
  def test_cleanup_refused_while_a_run_is_live(w): w.api("POST", "/api/worktrees/cleanup", {"task_id": live}, status=409)
  def test_cleanup_keeps_the_plan_and_removes_the_dir(w):
      write_plan(w, idle); out = w.api("POST", "/api/worktrees/cleanup", {"task_id": idle})
      assert out["plan_kept"] is True and not Path(out["removed"]).exists() and w.task(idle)["status"] == "cancelled"
  def test_leftover_is_swept(w): ...
  def test_dirty_flag(w):
      (worktree(w, idle) / "tracked.py").write_text("changed"); assert row(w, idle)["dirty"] is True
  def test_disk_walk_never_follows_symlinks(w):
      (worktree(w, idle) / "root").symlink_to("/"); assert row(w, idle)["disk_bytes"] < 50_000_000
  ```
  ```ts
  // Worktrees.test.tsx
  it("shows Clean up only when can_clean and asks first", ...)
  it("New task here opens New task with the repo", ...)
  // e2e/look-worktrees.spec.ts. Ways it can fail, written first: 1. Clean up shown on a live row; 2. no
  // confirm; 3. the row still listed after a cleanup; 4. sideways scroll on a phone or axe.
  ```
- [ ] **Step 2: Run them to see them fail.** Expected: 404 on `/api/worktrees`, and `AttributeError: module 'switchboard.core.worktrees' has no attribute 'is_dirty'`.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/test_worktrees.py tests/e2e/test_p1_port_lease.py tests/e2e/test_m4r_recovery.py`, `pnpm build` and `pnpm test`.
- [ ] **Step 5: Commit** `feat(web-ui): Worktrees with state, disk use and a safe Clean up (Pair Task 23)`.

### Task 24: UI: Chat's Decisions tab and Settings → Integrations

Wave W5: needs Task 15 (`doctor.github_repo_checks`), Task 3 (`attention_items.sent_at`) and Task 16 (the browser world). Scope change (S11): Decisions lists what the orchestrator does today, `task.created` with `origin == "orchestrator"` and `question.escalated`; there is no `workflow_choice` or `steered` event and no Pair conversation link.

**Files:**
- Create:
  - `switchboard/src/switchboard/web/decisions_api.py`
  - `switchboard/src/switchboard/web/integrations_api.py`
  - `switchboard/web-ui/src/components/DecisionsList.tsx`
  - `switchboard/web-ui/src/pages/settings/Integrations.tsx`
  - `switchboard/web-ui/e2e/look-settings.spec.ts`
- Modify:
  - `switchboard/src/switchboard/web/api.py` (mount both routers, fenced)
  - `switchboard/web-ui/src/pages/ChatPage.tsx` (tabs Chat · Decisions)
  - `switchboard/web-ui/src/pages/settings/SettingsLayout.tsx` (`integrations` replaces `connections`)
  - `switchboard/web-ui/src/App.tsx` (route `settings/integrations`; `settings/connections` redirects to it; fenced)
  - `switchboard/web-ui/src/api/queries.ts` (fenced)
  - `switchboard/web-ui/src/styles.css` (fenced)
  - `switchboard/tests/e2e/look_server.py` (`/_test/settings_world`, fenced)
  - `HOW-IT-WORKS.md` (§11 "The dashboard")
- Test:
  - `switchboard/tests/e2e/test_look_decisions.py`, artifact `look_decisions.e2e.json` (the M4S orchestrator world, `m4s_harness.py`, with its scripted brain)
  - `switchboard/tests/e2e/test_look_integrations.py`, artifact `look_integrations.e2e.json`
  - `switchboard/web-ui/src/pages/settings/SettingsLayout.test.tsx` (the group list), `src/components/DecisionsList.test.tsx`
  - `switchboard/web-ui/e2e/look-settings.spec.ts`, screenshots `e2e/screens/look-t24-*.png`

**Interfaces:**
- **Consumes:** events `task.created` (with `origin`) and `question.escalated` (existing); `doctor.github_repo_checks` (Task 15); `GET /api/github`; `LinearCard`, `GithubLogin`, `GitHubIssuesCard` (the existing connect flows); `mcp_pins.live_pins`, `read_claude_defs_at`, `default_rev`; `run.tool` events; `settings.telegram_chat_id`, `telegram_token_file`.
- **Produces** (L8, L9):
  ```python
  # web/decisions_api.py
  DECISION_EVENTS = ("task.created", "question.escalated")   # task.created only when origin == "orchestrator"
  class DecisionRowOut(BaseModel):
      id: str; at: str; kind: Literal["task_created", "escalation"]
      task_id: str | None; title: str | None
      text: str                    # "Created a delivery: <title>" / "Created a task: <title>" (by the event's mode),
                                   # "Escalated: <cleaned note>"
      href: str | None             # /tasks/<id> (an escalation: its question's task); none without a task
  class DecisionsOut(BaseModel): rows: list[DecisionRowOut]; next_before: str | None
  # decisions_router(core): GET /api/decisions?before=<iso>&limit=50 -> DecisionsOut   (newest first, merged by time)
  # web/integrations_api.py
  INTEGRATIONS_CACHE_S = 60
  class GithubRepoOut(BaseModel):
      alias: str; slug: str; push: Literal["yes", "no", "unknown"]
      protection: Literal["protected", "unprotected", "unreadable"]; detail: str
  class GithubIntegrationOut(BaseModel): signed_in: bool; login: str | None; repos: list[GithubRepoOut]
  class TelegramOut(BaseModel): configured: bool; chat_bound: bool; last_sent_at: str | None   # max(attention_items.sent_at)
  class McpRowOut(BaseModel):
      repo: str; runtime: Literal["claude", "codex"]; name: str
      defined: bool; pinned: bool; allow_mcp: bool; last_used_at: str | None
      # defined: in the repo's committed .mcp.json at default_rev (Claude); Codex rows come from its pins;
      # last_used_at: the newest run.tool event named mcp__<name>__* on a run of that repo's tasks
  class IntegrationsOut(BaseModel):
      github: GithubIntegrationOut; telegram: TelegramOut; mcp: list[McpRowOut]
      accounts_href: str = "/settings/accounts"
  # integrations_router(manager, auth, runner): GET /api/integrations -> IntegrationsOut (the GitHub rows from
  #   doctor.github_repo_checks, Task 15; cached 60 s;
  #   Linear's status stays GET /api/linear)
  ```
  ```ts
  // queries.ts (fenced): keys.decisions; useDecisions(); keys.integrations; useIntegrations()
  // ChatPage.tsx: a tablist "Chat" | "Decisions" (?tab=decisions); Decisions renders <DecisionsList />
  // DecisionsList.tsx: rows newest first, each a kind chip, the text (a text node), the task link, the age
  // settings/Integrations.tsx: GitHub (<GithubLogin />, then a per-repo table: push, protection, detail);
  //   Linear (<LinearCard />); GitHub issues (<GitHubIssuesCard />); Telegram (status words, no new connect
  //   flow); MCP (Repo, Runtime, Server, Pinned, allow_mcp, Last used); Accounts (a link)
  // SettingsLayout: SETTINGS_PAGES "connections" becomes { slug: "integrations", label: "Integrations",
  //   hint: "GitHub, Linear, Telegram and MCP" }
  ```

- [ ] **Step 1: Write the failing tests.** Each test file's docstring lists the failure modes first:
  - **Decisions:** an orchestrator-made task missing, or a dashboard-made one listed; an escalation shown that was not relayed; a note rendered as markup; a link to the wrong task.
  - **Integrations:** gh asked on every load; protection read as PASS on a 404; an MCP server shown as pinned when its pin is superseded; Telegram's token leaking into the response.
  ```python
  # tests/e2e/test_look_decisions.py (the M4S orchestrator world)
  def test_lists_created_tasks_and_escalations(w):
      w.brain.script_tool("create_delivery", {"title": "Add a login button", "repo": "app", "request": "Add a login button.", "start": True}); w.chat("add a login button")
      t = newest_task(w); escalate_routine(w, t, note="Core cannot run pnpm here")
      dashboard_task(w)                                                   # positive control: origin dashboard is not listed
      rows = w.api("GET", "/api/decisions")["rows"]
      assert [r["kind"] for r in rows] == ["escalation", "task_created"]
      assert rows[1]["text"].startswith("Created a delivery: ") and rows[0]["href"] == f"/tasks/{t}"
      w.write_artifact("look_decisions")
  # tests/e2e/test_look_integrations.py
  def test_github_rows_reuse_the_doctor_probes(w):
      w.gh.protection("o/app", 404, ruleset=None); out = w.api("GET", "/api/integrations")
      assert out["github"]["repos"][0]["protection"] == "unprotected"
      w.api("GET", "/api/integrations"); assert w.gh.calls("protection") == 1     # cached 60 s
  def test_mcp_rows(w):
      pin(w, "app", "claude", "docs"); w.run_tool(app_run(w), "mcp__docs__search")
      row = mcp_row(w, "docs"); assert row["pinned"] is True and row["last_used_at"] is not None
  def test_telegram_status_never_carries_the_token(w): assert TOKEN not in json.dumps(w.api("GET", "/api/integrations"))
  ```
  ```ts
  // e2e/look-settings.spec.ts. Ways it can fail, written first: 1. the Decisions tab empty with seeded
  // events; 2. /settings/connections not redirecting; 3. a server's name or a reason as HTML;
  // 4. sideways scroll on a phone or axe. Screenshots: look-t24-decisions-*, look-t24-integrations-*.
  ```
- [ ] **Step 2: Run them to see them fail.** Expected: 404 on `/api/decisions` and `/api/integrations`, and no Decisions tab.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/test_doctor.py tests/e2e/test_pair_doctor.py tests/test_mcp_pins.py`, `pnpm build`, `pnpm test` and `pnpm e2e:p2e` (the settings screens change on purpose; list them).
- [ ] **Step 5: Commit** `feat(web-ui): Chat's Decisions tab and Settings Integrations (Pair Task 24)`.

### Task 25: UI: navigation and the phone's bottom bar

Wave W6: needs Tasks 21 (the Feed route and `useFeedUnread`), 22, 23 and 24 (the pages its links open).

**Files:**
- Create:
  - `switchboard/web-ui/src/components/MoreSheet.tsx`
  - `switchboard/web-ui/e2e/look-nav.spec.ts`
- Modify:
  - `switchboard/web-ui/src/components/AppShell.tsx` (`TABS`, `PHONE_TABS`, badges, `GoToKeys`; fenced)
  - `switchboard/web-ui/src/components/icons.tsx` (`feed`, `issues`, `worktree`, `more`)
  - `switchboard/web-ui/src/components/KeyboardMap.tsx` (the new keys)
  - `switchboard/web-ui/src/styles.css` (fenced)
  - `switchboard/tests/e2e/look_server.py` (`/_test/nav_world`, fenced)
  - `HOW-IT-WORKS.md` (§11 "The dashboard")
- Test:
  - `switchboard/web-ui/src/components/AppShell.test.tsx` (rewritten nav cases), `src/lib/hotkeys.test.ts` (the `g` keys)
  - `switchboard/web-ui/e2e/look-nav.spec.ts`, screenshots `e2e/screens/look-t25-*.png`

**Interfaces:**
- **Consumes:** `useOverview` (Home's Needs-you badge, unchanged), `useFeedUnread` (Task 21), the routes `/feed`, `/issues`, `/worktrees` and `/settings/integrations` (Tasks 21 to 24), `Sheet`.
- **Produces** (L10):
  ```ts
  // AppShell.tsx
  const TABS: Tab[]        // desktop rail, in order: Home "/", Feed "/feed", Tasks "/tasks", Issues "/issues",
                           //   Worktrees "/worktrees", Chat "/chat", Settings "/settings"
  const PHONE_TABS: Tab[]  // the bottom bar: Home, Feed, Chat, More (a button, aria-haspopup="dialog")
  type Tab = { to: string; label: string; icon: IconName; owns: (p: string) => boolean }
  // badges: Home = overview.needs_you ("<n> need you"); Feed = useFeedUnread().unread ("<n> unread");
  //   Tasks keeps its pulse dot (on More on a phone when Tasks is behind it)
  // GoToKeys: g h Home, g f Feed, g t Tasks, g i Issues, g w Worktrees, g c Chat, g s Settings
  //   ("g i" was "Home (was Inbox)"; "g a" stays an alias of Tasks)
  // MoreSheet.tsx
  export function MoreSheet({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void })
      // a Sheet titled "More" with links to Tasks, Issues, Worktrees and Settings; More is aria-current when the
      // path belongs to one of them; a link closes the sheet
  ```

- [ ] **Step 1: Write the failing tests.**
  ```ts
  // AppShell.test.tsx
  it("the desktop rail lists the seven places in order", ...)
  it("the phone bar has exactly Home, Feed, Chat and More", ...)
  it("More lists Tasks, Issues, Worktrees and Settings, and is current on those pages", ...)
  it("shows the Feed unread badge", ...)
  it("g f, g i and g w go to Feed, Issues and Worktrees", ...)
  // e2e/look-nav.spec.ts. Ways it can fail, written first: 1. a place unreachable on a phone; 2. two places
  // current at once; 3. the Feed badge stale after a thread is opened; 4. the bar covering page content
  // or axe failing. Every link opens a page whose <h1> names it; screenshots look-t25-nav-<scheme>-<who>.png
  // and look-t25-more-<scheme>-phone.png.
  ```
- [ ] **Step 2: Run them to see them fail.** Run `pnpm test -- AppShell hotkeys` and `pnpm e2e:look -- look-nav.spec.ts`.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `pnpm build`, `pnpm test`, `pnpm e2e:p2e` and `pnpm e2e:rp`. The nav shows in their screenshots, which change on purpose; list them.
- [ ] **Step 5: Commit** `feat(web-ui): Home, Feed, Tasks, Issues, Worktrees, Chat and Settings; the phone's bottom bar (Pair Task 25)`.

## Spec coverage

| Spec section | Tasks |
|---|---|
| Scope change (2026-10-19): the Pair engine dropped; shared blocks for B | this plan's scope-change rulings S1 to S12 |
| §2 D1, D11 (Pair, a new workflow kind, Pair the default) | dropped (031); Task 1's registration stays dormant |
| §2 D2 to D6, §3.2 to §3.6 (conversation, rounds, gate, coding, `done`, escalation) | dropped (031); the peer tools (6) stay dormant; the PR check survives as `verify_pr` (10) |
| §2 D7, §5 (accounts, limits, waits, crashes, stalls, startup) | 11, generalised to every run; the Pair profiles' accounts (8) stay dormant |
| §2 D8, §4.1 to §4.3 (tools, network, credentials, guards, permissions, peer text) | 6, 7, 8 (dormant blocks) |
| §4.4 (accepted risk, laptop only, branch protection) | 1 (laptop only), 15 (dormant rows, not an accepted risk; GitHub repo checks as WARN) |
| §2 D9, §7 Chat | dropped (031) |
| §2 D10, §6.1 to §6.3 (attention gate, rules, Orca rules) | 2, 3, 4, 5 |
| §6.4 fixes 1, 3 | 14 |
| §6.4 fix 2 | 4 (moved from Task 12, S8) |
| §6.4 fix 4 | 7 |
| §6.4 fixes 5, 6 | 5 |
| §6.4 fixes 7 to 11 | 4 |
| §7 UI (New task's Pair switch, Pair page, Pair Telegram texts) | dropped (031) |
| §7 Home (superseded by Addendum A's board) | 17 |
| Addendum A, the card and the task page | 16 (Deliver and manual; no Pair page) |
| Addendum A, Home as a board | 17 |
| Addendum A, Feed | 21 |
| Addendum A, Issues | 22 (Start work through the existing issue-delivery tools, S10) |
| Addendum A, Worktrees | 23 |
| Addendum A, Chat → Decisions and Settings → Integrations | 24 (Decisions: tasks the orchestrator created and escalations it relayed, S11) |
| Addendum A, navigation and the phone's bottom bar | 25 |
| Addendum B, YOLO everywhere | 20 |
| §8 Testing (attention, Deliver noise, recovery, regression and security; PairWorld cases dropped) | 2 to 8, 10, 11, 14, 15, each with its E2E |
| §9 Rollout (defaults, doctor) | 1, 15; L-Pair is replaced by the live week on Deliver (roadmap 034), controller after merge |
| Outside the spec (operator reports, 2026-10-19: config errors once, a run that never got a session) | 18 |
| Outside the spec (design A, the supervisor picks the workflow and steers) | dropped (Task 19; 031) |
