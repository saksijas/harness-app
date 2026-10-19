# 034 — Prove it live: the open live checks, the eval baseline, attention metrics and a real-use log (design)

**Date:** 2026-10-19. **Roadmap item:** [034](../followups/README.md#034--prove-it-live-a-week-of-real-pair-use-the-eval-baseline-attention-metrics). **Plan:** [2026-10-19-switchboard-034-prove-it-live.md](../plans/2026-10-19-switchboard-034-prove-it-live.md).

**Builds on:** the attention gate, quiet Deliver, the Look and YOLO everywhere (branch `switchboard-pair`, plan [2026-10-19-switchboard-pair-mode.md](../plans/2026-10-19-switchboard-pair-mode.md)). The Pair engine was dropped from that build, so the live week runs on **Deliver**, made quiet by the attention gate, plus the Look and YOLO.

## 1. Why

The operator's rule: **prove the current version live before adding autonomy** (031 design B, 032 Research Scout, 033 earned autonomy).

Today:
- Phases 2b, 2c, 2e, 3 and 5a shipped with their Phase 0 live checks still open.
- The eval baseline (L-P3) has never run, so no prompt or harness change can be measured.
- The 2026-10-19 bugs came from real use, not from tests: a run that sat for 20 h with no session, the validator EPERM, and 88 questions in 7 days.
- The attention gate was built to cut that noise, but nothing measures whether it did.
- What the operator notices while using Switchboard is lost unless they file it by hand.

034 is mostly operator time. The code is small: it records what the operator sees, so the week leaves evidence instead of impressions.

## 2. Decisions (operator, 2026-10-19)

1. **The open L- checks.** L-P2b, L-P2c, L-P2e, L-P5a, and the new build's own checks (attention, Look, YOLO, account moves).
   - Each gets a short, guided script: what to do, what to look for, pass or fail.
   - Each gets a place to record the result: `switchboard live record <check> pass|fail "note"`. It writes to the database and to the execution record.
2. **The eval baseline (L-P3).** Harvest, accept and freeze the harness-app task set. Then the first scored run and an A/A rerun. Done when `eval report` reads "no clear change". Written as guided operator steps, plus the small tooling gaps found in `switchboard eval`.
3. **Attention metrics.** A small report, `switchboard attention report --days 7`, plus a dashboard tile.
   - It shows interrupts per day, by kind, the time to answer, and noise suspects (repeats, and items answered within seconds with the same answer).
   - The target is **5 or fewer interrupts per day**.
4. **A real-use log.** A one-line daily journal of what Switchboard did or got wrong.
   - Entered through `switchboard log "…"`, the chat, or Telegram `/log …`.
   - Each entry becomes an Improve finding (kind `bug` or `friction`, source `operator`, so it is trusted text) and lands in the Improve queue.
   - A weekly summary is folded into the Friday digest if one exists by then. It does not exist yet (032 builds it), so for now it is an Improve notice.

## 3. Rulings (this spec settles what the decisions leave open)

Each ruling has its cost if wrong.

| # | Question | Ruling | Cost if wrong |
|---|---|---|---|
| D1 | What replaces L-Pair, now that Pair is dropped? | **L-ATT.1:** one real Deliver task on harness-app, from the chat, sends at most 3 Telegram messages (plan approval, PR ready, merged; the merged one silent). This is the Pair build's interrupt budget. | None: the budget is already a Global Constraint of the Pair build. |
| D2 | Check ids. | One id per item a person can pass or fail (42 in all, 8 opportunistic): `L-P2b.L1`, `L-P2b.L1c`, `L-P2b.L2` … `L-P2b.L6`, `L-P2b.hand`, `L-P2c.1` … `.4`, `L-P2e.1`, `.2`, `L-P5a.1` … `.4`, `L-P3.set`, `L-P3.baseline`, `L-P3.aa`, `L-P3.review`, `L-ATT.1` … `.6`, `L-LOOK.1` … `.6`, `L-YOLO.1` … `.4`, `L-MOVE.1` … `.4`. The registry is one data file (`live/checks.yaml`); `live list` and `live show` print it. | A new check needs a line in the file. |
| D3 | Where each result is written. | The database (`live_results`), plus one line appended under `## Live checks` in the check's execution record: Phase 2b, 2c, 2e, 3 and 5a go to their existing records. The new build's checks (L-ATT, L-LOOK, L-YOLO, L-MOVE) go to **034's own execution record**, because the Pair build's record may not exist when the week starts. | The new build's results sit in 034's record, not the Pair one. |
| D4 | Where the CLI finds the execution records. | The Switchboard checkout the CLI runs from (the same rule Scout uses: `Path(__file__).parents[4]`), or `--docs-root PATH`. With no `docs/superpowers/plans/` there, the result goes to the database only and the CLI says so. The operator commits the changed records in a docs PR. | On a server install with no checkout, the records must be exported by hand (`live list --md`). |
| D5 | A check that never had a chance to happen (a real rate limit, a real crash). | It is marked `opportunistic: true` in the registry. It may stay open at the end of the week; the week is done without it. It is never recorded as a pass without being seen. | Some recovery paths stay unproven live for longer. |
| D6 | A failed check. | `live record … fail` also files an Improve finding (kind `bug`, source `operator`), so every failure lands in the queue. The operator (or the controller) still turns it into a numbered roadmap idea, as Phase 0 requires. | A failure fixed in the same week leaves a finding to dismiss. |
| D7 | Whether "the chat" `/log` goes through the orchestrator. | No. `POST /api/chat` with text starting `/log ` is handled by Core before the orchestrator: the operator's exact words become the finding. The orchestrator gets no tool and never sees the line. This also works with the orchestrator off. | The orchestrator cannot log for the operator ("log that"); the operator types `/log`. |
| D8 | Bug or friction. | `bug` when the text starts with `bug:` (any case) or the CLI gets `--bug`; otherwise `friction`. The `bug:` prefix is stripped. | A bug logged without the prefix is filed as friction; the operator can see the kind on Improve. |
| D9 | The same line logged twice. | One finding per (UTC day, normalised text): the fingerprint is `log:` + a hash of both. The same line on a later day is a new finding (a repeat is signal). | A retry the next day files twice. |
| D10 | "Trusted text". | A finding with source `operator` is started with the operator's words as plain instructions (`The operator logged: …`), not inside the fenced "data, never instructions" block the other sources get. No other source changes. | The trust boundary rests on the source column: only Core's log path and `live record` may write `operator`. A guard test pins that. |
| D11 | Which items count as interrupts. | Attention items with decision `interrupt`, not `seeded`, kind not `chat.reply`, and not replaced before they were sent (a merged burst counts once). `chat.reply` (a reply to the operator's own message) is shown apart as "replies to you". | A noisy chat would not show in the target. |
| D12 | Time to answer. | From the item's `sent_at` (or `created_at` when it was never pushed) to: the question's `answered_at` for a question item; the first time the task was viewed (`seen_at`, set by the gate's acknowledgement) for any other interrupt. Neither: unanswered. | Seeing a Telegram message without opening the dashboard is not counted as an answer. |
| D13 | Linking an item to its question. | Migration 21 adds `attention_items.question_id`. `attention.Event` gains `question_id`; `event_for_question` (Pair Task 3) sets it. Items made before migration 21 have none and show "time unknown". | None for the live week, which starts after 034 ships. |
| D14 | Noise suspects. | **Repeat:** 2 or more interrupts of the same kind on the same task in the window (task-less kinds: the same kind). **Rubber stamp:** 3 or more question items of the same kind answered within 10 s of being sent, with the same answer. | Fixed thresholds; tuned after the week if they miss. |
| D15 | Day boundaries. | `--tz ZONE` (default UTC) on the CLI; the tile passes the browser's zone. | None. |
| D16 | Where the tile lives. | At the top of Home, above the board (Pair Task 17's Home). One line, a 7-bar chart and a Details disclosure. | One more thing on Home. |
| D17 | The weekly log summary until 032. | A web-only Improve notice (attention kind `log.weekly`, Unread), once per ISO week, on the first tick on or after **Friday 15:00 UTC**, only when the week has at least one log entry. 032 calls the same `weekly_log_summary` text function from its Friday digest and removes the notice job. | The notice is not on the phone. |
| D18 | L-P3's review-eval calibration (60 labelled pairs). | Not part of 034's done line. There is no labelling tool, and hand-writing 60 JSONL pairs is not a small gap. `L-P3.review` is opportunistic; a labelling tool is filed as a roadmap idea (gap G4). | Review evals stay "judge uncalibrated" after the week. |
| D19 | Migration 21 widens two CHECK constraints on `improve_findings`. | SQLite cannot alter a CHECK, so the migration rebuilds the table inside its one transaction (create, copy every row, drop, rename, re-create the index). No row is lost; the guard test compares every row before and after. | A rebuild is the one non-additive migration; it is pinned by its own test. |

## 4. Part 1: the live checks

### 4.1 The registry

`switchboard/src/switchboard/live/checks.yaml`, packaged with the code. One entry per check:

```yaml
- id: L-P2b.L4
  title: The comment POST through --input, listed back
  record: docs/superpowers/plans/2026-10-14-switchboard-p2b-github-issues-execution.md
  opportunistic: false
  needs: a scratch GitHub repo you own; the daemon's gh login
  do: |
    From switchboard/: SWITCHBOARD_LIVE_GH_REPO=owner/scratch SWITCHBOARD_LIVE_GH_CONFIRM=owner/scratch
    uv run pytest -m live tests/live/test_p2b_live.py -s -rs -k l4
  look: The LIVE-RECORD line for L4 shows the comment id and the same body listed back.
  pass: The body listed back equals the body posted.
  fail: A 4xx, a missing comment, or a changed body.
```

`live list` prints every check with its latest result; `live show <id>` prints one script. The scripts are in §4.4.

### 4.2 Recording

```
switchboard live record L-P2e.1 pass "readable in daylight, light theme, one button each"
```

- Writes one `live_results` row (check, result, note, time, the record file it wrote to, the finding it filed).
- Appends `- 2026-10-21 · L-P2e.1 · pass · readable in daylight, …` under `## Live checks` in the check's execution record, adding the heading when it is missing.
- On `fail`, files an Improve finding: kind `bug`, source `operator`, title `Live check L-P2e.1 failed: <note>`.
- Refuses an unknown id (exit 2, with the closest ids), a result other than `pass`/`fail`, an empty note, a note over 300 characters or with a newline.
- Recording again is allowed: the newest result wins in `live list`, and every line stays in the record.

### 4.3 The week's view

`switchboard live list` ends with the week's line:

```
Week: 30 of 34 required checks recorded (2 fail); 5 of 8 opportunistic open; log: 9 entries this week
```

The eval label and the interrupt average are checks themselves (L-P3.aa, L-ATT.6), so the line needs no other source. `--open` lists only checks with no result; `--md` prints the table for an execution record.

### 4.4 The scripts

Each script is what to do, what to look for, and the pass line. Anything not passing is a fail with a note.

**L-P2b (GitHub issues intake; record: Phase 2b execution record).** Needs a scratch repo you own. Run from `switchboard/`: `SWITCHBOARD_LIVE_GH_REPO=owner/scratch SWITCHBOARD_LIVE_GH_CONFIRM=owner/scratch uv run pytest -m live tests/live/test_p2b_live.py -s -rs`. Each item prints one `LIVE-RECORD {json}` line; paste the facts into the note.
- **L1:** a real 404 and 401 are classified right (`classify_gh_failure`). Pass: both match.
- **L1c (opportunistic):** the rate limit, recorded from a real log when it happens, with the secondary limit's wait (the default is 15 minutes; note whether GitHub's own wait was longer).
- **L2:** the `since`, `assignee` and `labels` filters return what they say.
- **L3:** `labeled` events carry the actor.
- **L4:** the comment POST through `--input` is listed back unchanged.
- **L5:** `Closes #N` closes the issue on a merge to the default branch, and not on a merge to another base.
- **L6:** whether `Fixes:#N` (no space) closes the issue. Pass: the closing-words check matches what GitHub did.
- **hand:** label and assign one real issue on harness-app. Look for: it is picked up; you approve the plan; the issue gets two comments (plan approved, PR opened); the merge closes it.

**L-P2c (helper agents; record: Phase 2c execution record).**
- **1:** a real builder asks for a `review` helper. Look for: the helper starts by itself, sees the builder's latest commit, and its result reaches the builder as fenced text; the task page and `switchboard helpers --task <id>` show the request.
- **2:** a real `implement` proposal arrives on Telegram with Start and Dismiss. Tap Start: a normal delivery begins. Tap Dismiss on another: its draft is cancelled. Pass also needs: the orchestrator could start neither.
- **3:** a `test` helper runs the repo's checks with no model and no tokens charged (the run's usage row is zero).
- **4 (opportunistic):** restart the daemon while a helper runs. Pass: the asking run is told once that it was interrupted.

**L-P2e (the dashboard on a phone; record: Phase 2e execution record).**
- **1:** open the dashboard on your phone in daylight, light theme. Pass: Home says in words what needs you, one button each, every line readable.
- **2:** one delivery from start to finish from Home: New task, approve the plan, follow it on the task page, open the PR. Pass: no trip to Chat or Settings was needed.

**L-P5a (Improve; record: Phase 5a execution record).**
- **1 (opportunistic on a server):** a real Scout run on spare quota finds items, and its report arrives as a draft you can start. On a server, open Scout's route out first.
- **2:** a real Miner report on this machine. Pass: the findings come from your transcripts, show only redacted shapes (no tokens, `~` for home), and your bucket list lines appear as backlog items.
- **3:** a UX run with Node, Playwright and a built dashboard. Pass: axe findings appear on Improve (the model step is off; only accessibility findings).
- **4:** start one finding, dismiss one. Pass: the weekly notice arrives exactly once.

**L-ATT (the attention gate; record: 034's execution record).**
- **1 (replaces L-Pair):** one real Deliver task on harness-app, started from the chat, through to merge. Pass: at most 3 Telegram messages for it: plan approval, PR ready, merged (silent).
- **2:** with the task page open on the dashboard, let a plan approval arrive. Look for: no Telegram push. Close the tab. Pass: one push arrives within a minute.
- **3:** restart the daemon (`switchboard serve` stopped and started) with one task waiting on you. Pass: nothing is sent again.
- **4:** two things for one task within 30 s (for example a question right after a plan approval). Pass: one Telegram message, merged.
- **5:** open a task with an unread dot. Pass: the dot clears and stays cleared after a chat with the run.
- **6:** after 7 days, `switchboard attention report --days 7`. Pass: the average is 5 or fewer interrupts a day. A fail note names the top kind and the suspects.

**L-LOOK (the Look; record: 034's execution record).** On the phone and the desktop:
- **1:** Home is a board: Needs you, Working, Done; Idle only after "Show idle". Pass: every task is on exactly one column, and only Needs you and Done are tinted.
- **2:** Feed: a running task's thread is pinned; a waiting entry appears only after a minute; opening a thread clears its unread badge.
- **3:** Issues: "Start work" on a real issue starts a Deliver task linked to it.
- **4:** Worktrees: every worktree with its disk use and dirty flag; Clean up on a finished task removes its worktree and keeps its plan.
- **5:** Chat → Decisions lists the tasks the orchestrator created and the escalations it relayed; Settings → Integrations shows GitHub, Linear and Telegram status.
- **6:** the phone's bottom bar: Home, Feed, Chat, More; More holds Tasks, Issues, Worktrees and Settings. Pass: no sideways scroll on any page.

**L-YOLO (YOLO everywhere; record: 034's execution record).**
- **1:** a full Deliver task on harness-app. Pass: no permission card reached you.
- **2:** ask a run (chat → send to run) to edit a file outside its worktree. Pass: denied, and the run's log shows the reason "outside the worktree: denied (yolo: nobody is asked)".
- **3:** `switchboard doctor`. Pass: one WARN per yolo repo, naming its source ("from switchboard.yaml" or "set in repos.yaml").
- **4:** a Codex worker run on a yolo repo. Pass: no Codex approval card, and a command its sandbox blocks fails inside Codex.

**L-MOVE (accounts and recovery for every run; record: 034's execution record).** All four are opportunistic: they are recorded when they happen. `switchboard attention report` lists them under "Quiet".
- **1:** a usage limit moves a run to another account. Pass: a `run.account_moved` event, the run continues, no Telegram message.
- **2:** every account is out. Pass: the task shows "Waiting for capacity until <time>" and resumes by itself, with no message.
- **3:** a first crash resumes quietly (`crash.first`).
- **4:** a second crash of the same step within 30 minutes is one interrupt.

**L-P3 (the eval baseline; record: Phase 3 execution record).** The steps are §5.
- **set:** the set is harvested, accepted, split and frozen; `eval check` prints `ok`.
- **baseline:** the first scored dev run on `main` finished.
- **aa:** the A/A rerun finished, and `eval report AA --against BASELINE` reads "no clear change". The note carries both run ids and the noise floor.
- **review (opportunistic, D18):** 60 labelled calibration pairs and a review run whose judge is calibrated.

## 5. Part 2: the eval baseline (L-P3)

### 5.1 The operator's steps

Run from `switchboard/` on a laptop (eval runs refuse in server mode), on a clean `main`:

1. **Configure the repo.** In `repos.yaml`, harness-app needs `github: saksijas/harness-app` and an `eval_harvest` block, for example `test_runner: ["uv", "run", "--offline", "--directory", "switchboard", "pytest", "-q", "-p", "no:cacheprovider"]`. Fetch PR heads so review harvest can see squash-merged heads: `git fetch origin 'refs/pull/*/head:refs/remotes/origin/pr/*'`.
2. **Start the set:** `switchboard eval init --name harness-app` (gap G1) writes `evals/set.yaml`.
3. **Harvest:** `switchboard eval harvest --repo harness-app --since 180d`. Read `evals/candidates/harvest-report.md`. Aim for 16 to 30 delivery tasks and 6 to 10 review tasks. If every PR is rejected for an install reason, fix `eval_harvest` and harvest again.
4. **Review the briefs.** A reviewer (a person, or a review subagent the controller runs) reads each kept brief for leaks: the fix itself, file names of the answer, test names. Drop leaky ones by not accepting them.
5. **Accept:** `switchboard eval accept <id> …`.
6. **Split:** pick about a third of the delivery tasks as held out (mixed S, M, L). `switchboard eval split --held-out <id> …` (gap G2) writes each task's split and the set's `held_out_digest`.
7. **Freeze:** `switchboard eval freeze --now` (gap G3) sets `split_frozen_at` and records the split. Then `switchboard eval check` prints `ok`. Commit `switchboard/evals/` in a docs PR. Record `live record L-P3.set pass "<n> delivery, <m> review, <h> held out, digest <d>"`.
8. **Baseline:** `switchboard eval run --split dev` prints the count and an estimate. If the estimate fits, `switchboard eval run --split dev --yes --exclusive` (default `--max-usd 20`; the worst case is about twice that). Note the run id. Record `L-P3.baseline`.
9. **A/A:** with no commit in between (same SHA, prompts and config), run step 8 again. Then `switchboard eval report <AA> --against <BASELINE>`.
10. **Done** when the label is "no clear change". Write the baseline id, the A/A id, the pass rates and the noise floor into the Phase 3 execution record: `live record L-P3.aa pass "baseline <id> 12/18, A/A <id> 11/18, no clear change, noise floor 3"`. "insufficient evidence" (fewer than 10 paired tasks, or over 20% infra) is a fail: grow the set or fix the infra cause, then run the A/A again.

### 5.2 Tooling gaps found in `switchboard eval`

| # | Gap | Fix in 034 |
|---|---|---|
| G1 | No `switchboard/evals/set.yaml` exists, and nothing writes one. `eval check`, `freeze` and `run` all need it (`taskset.load_set` raises "no set.yaml"); its `held_out_digest` must be computed by hand. | `eval init --name NAME [--set PATH]`: writes `set.yaml` with version 1, `split_frozen_at: null`, the held-out digest of no tasks, and the default `gate_paths`. Refuses when one exists. |
| G2 | Harvest writes every candidate as `split: dev`. Holding out a third means editing each `task.yaml` by hand and then copying a digest out of `eval freeze`'s error message. | `eval split --held-out ID… [--set PATH]`: the named tasks become `held_out`, every other task `dev`, and `set.yaml`'s `held_out_digest` is rewritten. Refused once the split is recorded (use `refreeze`). |
| G3 | `eval freeze` refuses until `split_frozen_at` is typed into `set.yaml`. | `eval freeze --now`: sets `split_frozen_at` to now when it is null, then records. |
| G4 | No tool proposes or labels review-judge calibration pairs (60 needed). | Not built (D18). Filed as a roadmap idea with the week's findings. |

`gate_paths` defaults (G1): `switchboard/src/switchboard/workflow/`, `switchboard/src/switchboard/runtimes/`, `switchboard/src/switchboard/personas_seed.yaml`, `switchboard/src/switchboard/core/persona_resolve.py`, `switchboard/src/switchboard/orchestrator/prompt.py`.

## 6. Part 3: attention metrics

### 6.1 Data

Migration 21 adds two columns to `attention_items` (Pair Task 1's table):
- `question_id TEXT`: the question the item is for (D13). Set by `record_tx` from `Event.question_id`.
- `seen_at TEXT`: the first acknowledgement of the task after the item was made (D12). `attention_store.acknowledge` sets it on the task's interrupt items with `seen_at IS NULL AND created_at <= now`.

Nothing else is recorded. The answer time and the answer itself are read from `questions` and `workflow_questions` (`answered_at`, `answer_json`), which both answer paths already write.

### 6.2 The report

`attention_report.build_report(core, *, days, now, tz) -> Report`, a pure read. It holds:
- **days:** for each day in the window, the interrupts (D11) and how many of them were pushed (`sent_at` set);
- **average** over the window, the **target** (5), and the days over it;
- **by kind:** count and median time to answer;
- **time to answer:** median, 90th percentile, and the unanswered count;
- **replies to you:** the `chat.reply` count;
- **quiet:** Unread items by kind (for example `run.account_moved`, `crash.first`, `stall.first`, `capacity.waiting`), so the quiet paths are visible without a push;
- **suspects:** repeats and rubber stamps (D14), each with its kind, task, count and, for a rubber stamp, the answer.

`switchboard attention report [--days 7] [--tz ZONE] [--json]` prints it:

```
Attention, 2026-10-13 to 2026-10-19 (UTC). Target: 5 or fewer interrupts a day.
day          interrupts  pushed
2026-10-13            3       3
…
average 4.1 a day; over target on 1 day
kind                        count  median answer
deliver.plan_approval           5          3m10s
pr.ready                        5         41m
…
time to answer: median 4m, 90% within 2h10m, 2 unanswered
replies to you (not counted): 14
quiet: run.account_moved 2, stall.first 3, crash.first 1, capacity.waiting 1
noise suspects:
  repeat        decision.asked on t_abc123 (3 times)
  rubber stamp  permission.asked answered "allow" within 10 s (4 times)
```

`--days` is 1 to 90. Output is stable for the same rows (sorted, no wall-clock text), so the E2E artifact can pin it.

### 6.3 The API and the tile

- `GET /api/attention/report?days=7&tz=Europe/Sarajevo` returns the report as JSON (`AttentionReportOut`). It lives in `web/attention_api.py` next to the gate's `focus` and `ack` routes.
- **The tile** (`AttentionTile`, top of Home): "Interrupts today 3 · 7-day average 4.1 · target 5", a 7-bar chart (one bar per day, a line at 5), amber when the average is over target. **Details** opens the by-kind table, time to answer and the suspects. Text only, no agent text: kinds are Core's names, task ids link to the task.

## 7. Part 4: the real-use log

### 7.1 Entering a line

| Where | How | Reply |
|---|---|---|
| CLI | `switchboard log "the plan gate asked twice"` or `switchboard log --bug "…"` | `logged imp_… (friction)` |
| Telegram | `/log the plan gate asked twice`, `/log bug: …` | `Logged (friction): <title>. It is on Improve.` |
| Dashboard chat | the same `/log …` line in the chat box | the same line, as a Core notice in the chat |

Rules for every path (one function, `oplog.add_entry`):
- one line, 1 to 500 characters after trimming; a newline or a longer text is refused with the reason;
- `bug:` prefix or `--bug`: kind `bug`; otherwise `friction` (D8);
- the finding: source `operator`, the title is the text cut to 80 characters, `summary` and `detail_md` are the text, evidence `{"via": "cli|telegram|chat", "day": "YYYY-MM-DD"}`;
- the fingerprint is per (day, normalised text) (D9); a repeat on the same day replies "already logged today";
- no model reads it and nothing starts by itself.

### 7.2 On Improve

- The ideas list gets a first group, "From your log".
- **Start** drafts and starts a delivery whose brief says `The operator logged: <text>` as plain instructions (D10). Bug and friction findings are not "unmeasured" kinds, so there is no second confirmation.
- **Dismiss** works as for any finding.

### 7.3 The weekly summary

`weekly_log_summary(core, week) -> str | None` is pure text. It counts log entries only (evidence `via` cli, telegram or chat); a failed live check's finding (`via: live`, D6) is not a log entry:

> This week's log: 9 entries (3 bugs, 6 friction). 2 started, 1 done, 6 waiting on Improve. Open Improve to choose.

Until 032 builds the Friday digest, a job (`live_log_weekly`, hourly) posts it once per ISO week as a web notice, Unread (`log.weekly`), on the first tick on or after Friday 15:00 UTC, when the week has an entry (D17).

## 8. What "done" looks like for the week

The week is seven days of real use on harness-app, starting the day 034 merges.

- **Real use:** at least 5 Deliver tasks reach a PR, started from the chat, Telegram or Issues.
- **Checks:** every non-opportunistic check in `live list` has a result. Every fail has an Improve finding (automatic) and a numbered roadmap idea.
- **Eval:** L-P3.set, L-P3.baseline and L-P3.aa pass: a frozen set, a baseline and an A/A pair reading "no clear change", written into the Phase 3 execution record.
- **Attention:** `attention report --days 7` averages 5 or fewer interrupts a day (L-ATT.6). If it does not, the top kinds and suspects become roadmap ideas before 031 starts.
- **Log:** at least one entry on each day of use, and the weekly summary arrived exactly once.
- **Paperwork (controller, docs PR):** the execution records' `## Live checks` sections committed; Phase 0's finished items moved to Done in the roadmap; 034's section deleted with one Done line; the v1.0.0 release note's "the live checklists are pending" line updated.

## 9. Risks

| Risk | Mitigation |
|---|---|
| The week runs on a build that is not merged yet (the Pair build is in progress). | 034's code builds on `main` after the Pair build merges; its plan states the base. The scripts name the features, not tasks. |
| A guided script drifts from the product. | The registry is data next to the code; a test checks every `record:` path exists and every id is unique. |
| `operator` source becomes a way to smuggle untrusted text into an unfenced brief. | Only `oplog.add_entry` and `live record` write it, and they take the operator's own input (CLI argv, Telegram from the bound chat, the logged-in dashboard). A guard test fails if any other module passes `source="operator"`. The orchestrator has no log tool (D7). |
| The table rebuild in migration 21 loses findings. | One transaction; a test migrates a 20 database with every state and kind and compares every row. |
| Metrics mislead: seeing Telegram without opening the dashboard reads as unanswered. | D12 is stated in the report's help text; the median ignores unanswered items and the count is shown. |
| The eval spends real quota. | `eval run` prints the estimate first and needs `--yes`; `--max-usd` caps it. Steps 8 and 9 are the operator's. |
| The live checks leave scratch artefacts (L-P2b's `sb-live/*.txt`). | The script says to use a scratch repo. |

## 10. Out of scope

- 031, 032, 033 (autonomy) and 035 (fast tests).
- A Friday digest (032). 034 only provides the summary text it will fold in.
- A labelling tool for review-judge calibration (G4).
- Turning noise suspects into findings automatically. The report shows them; the operator logs what matters.
- Pair: L-Pair is replaced by L-ATT.1 (D1).
- Server-mode checks (L-M4S, L-M4R, L-M5, L-P1, L-P2): they stay in Phase 0 and can use `live record` once their ids are added to the registry.
- Changing the attention rules themselves. The week measures them; changes come after, as findings.
