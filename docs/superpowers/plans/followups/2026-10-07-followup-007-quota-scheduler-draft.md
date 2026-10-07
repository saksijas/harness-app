<!-- Recovered draft. A Switchboard plan-mode run wrote this to its worktree's .switchboard/plan.md; the worktree was removed, and the text was recovered from the run's final message. Not reviewed. -->

# Brainstorm + plan followup 007: quota scheduler

Task t_4fe1d1cff8fa · done

# Follow-up 007 (quota scheduler): design and plan

I wrote this file before your read-only message arrived: `.switchboard/plan.md` (under `.switchboard/`, nothing else). I've made no other writes, no commits and no git changes, and nothing was run or tested. The full design and plan are below; this answer is the current version. In the file, Risk 6 has a half-finished sentence; the wording here is the right one. The superpowers brainstorming and writing-plans skills weren't available in this session, so I followed their structure by hand.

## Part A: Design

### What already exists (checked in the code, `main` at `28b4a9c`)

- **Accounts and cooldowns:** each account has typed cooldowns (5-hour, weekly, other) and usage windows (`core/account_state.py`, `core/cooldowns.py`). A cooldown only ever gets longer.
- **Choosing an account:** `capacity.select_account` skips accounts that are off, cooling, busy or over 90% used. If every account is over 90%, the least used one runs anyway, even at 100%.
- **A 429 during a run:** the run fails and the operator gets a question that offers "retry on another account". The move itself is solid: Claude's transcript is copied, it survives a restart, and a reviewer never lands on a builder account. But the README says it is "only ever your choice", so nothing moves without a tap.
- **Usage readings:** Codex usage comes from a probe every 30 minutes. Claude usage isn't read at all.
- **Free Claude data we throw away:** the Claude SDK's rate-limit event already carries `rate_limit_type` (five_hour, seven_day, …) and `utilization` (0 to 1). Switchboard keeps only the status and reset time. The event is sent only when the status changes, so the reading is coarse.
- **Two kinds of Codex 429:** "usage limit exceeded" and "rate limit exceeded" are both treated as the same `rate_limit`.
- **Telegram and dashboard:** `/status` shows no accounts. Waiting for capacity never sends a Telegram message (decision D15 from M4, checked by `test_m4_capacity.py`).

### Gaps

| Gap | Problem |
|---|---|
| G1 | Claude windows are blind until a 429 arrives |
| G2 | Codex windows are up to 30 minutes old |
| G3 | An account at 100% still gets picked when all accounts are over 90% |
| G4 | A 429 always waits for a tap on the phone |
| G5 | A short throttle is treated like an empty quota (30-minute cooldown plus a question) |
| G6 | Paused runs never come back by themselves |
| G7 | There is no single capacity view |
| G8 | Nothing tells you when a whole provider is out |
| G9 | Handing a step to the other provider (not in "Done looks like") |

### Decisions

**1. Where Claude usage comes from.** Recommended: keep the type and utilization fields from the SDK event Switchboard already receives.
- A `rejected` event cools the account right away.
- Rejected option: 016's usage census. It reads the stored login token against an undocumented OAuth usage endpoint, which breaks the documented "never read the token" rule. It should be its own security follow-up.
- Rejected option: running a tiny `claude -p` turn. It spends quota to measure quota.

**2. What a 429 does.** Recommended: Core answers the existing failure question itself.
- `failed()` still raises the question, marked `auto`. Core answers it through the normal answer path (`by="quota"`), either at once ("retry on another account") or later when capacity frees.
- This reuses all of the existing move code: transcript copy, restart safety, held messages, builder exclusion (which refuses the move if it can't tell), and the M4R "no silent stop" rule.
- The operator can still answer first, and their answer wins.
- An `auto` question is hidden from Telegram.
- Rejected option: a new `paused` run status. It would touch every consumer of run status.

**3. Quota versus throttle.**
- **Quota** means a window is used up. Signs: limit wording in the error, a `rejected` event, a full window in the probe, or Codex `usageLimitExceeded`. Result: today's cooldown, then move to another account, else resume when an account frees.
- **Throttle** is everything else. Result: no cooldown; resume on the same account after 30 s, 2 min, then 5 min (±20% jitter). Three throttles within 15 minutes become a quota limit.
- The login probe still runs first, so a logout is never retried as a limit.

**4. Pausing before the 429.** A fresh window at 100% with a reset time ahead refuses the account. Below 100%, the 90% setting stays a preference.

**5. "Whole provider is out" notice.**
- A provider is out when no account can run because of limits. "Busy", "logged out" and "disabled" don't count.
- If anything is waiting, Switchboard opens an episode and sends **one** Telegram notice listing every waiting item with its resume time: paused runs, steps waiting for capacity, and queued tasks.
- The episode closes when any account frees, and a new episode sends a new notice.
- This deliberately breaks D15 for this one case. The `m4_capacity` test result file changes.

**6. Capacity view.**
- One function, `quota.capacity_view`, reports for each account:
  - the 5-hour and weekly used %, remaining % and reset time;
  - where each reading came from, and how old it is;
  - the cooldown, runs in use out of the maximum, and whether it can run now.
- For each provider it adds how many accounts can run, the next free time, and whether the provider is out.
- It feeds three surfaces:
  - **API:** a new `GET /capacity`, plus new optional fields on `/accounts`.
  - **Dashboard:** a Capacity card on the Overview page.
  - **Telegram:** a Capacity block at the end of `/status`, one line per account.

**7. Handing a step to the other provider (G9):** out of scope; a separate follow-up.

**New state:**
- Migration 11 (M5 used 10): table `quota_waits` (run, question, provider, throttle or quota, attempt, resume time, outcome) and table `capacity_episodes` (one open per provider).
- A new `quota:` settings block: `auto_move`, `auto_resume`, `max_auto_moves` (2 per run per 5 hours), the backoff list, the throttle tries and window, `empty_notice`, and `codex_live_probe_minutes`.

### Acceptance criteria (each one is an end-to-end test that writes a result file)

**Capacity view**
- AC1: `/capacity` lists every account of both providers: 5-hour and weekly used %, remaining %, reset time, source and age. An unknown window shows as empty, never 0.
- AC2: Telegram `/status` ends with a Capacity block, one line per account, naming the reset time of every cooling account and every window at or above 90%.
- AC3: a Claude warning event (5-hour window at 85%) shows in the view as 85% from Claude's event, with no probe.

**429s**
- AC4: a quota 429 on a build run cools the account and continues the same run on a free Claude account with the transcript copied. No Telegram message is sent, and the move is recorded as automatic (`auto: true`).
- AC5: a review run never moves onto a builder account. If only builder accounts are free, it pauses and resumes on its own account after that account resets.
- AC6: a throttle sets no cooldown and resumes on the same account after the backoff. Three throttles in 15 minutes become a quota limit and a move.
- AC7: after the move limit (2 per run per 5 hours) is reached, the next limit asks the operator normally, on Telegram.
- AC8: with both switches off, behaviour and the existing result files are exactly as in v1.0.0.
- AC9: the operator's answer wins over Core's.
- AC10: a daemon restart during a wait or a move never moves a run twice.

**Whole provider out**
- AC11: with every Codex account cooling and 2 queued tasks, 1 paused run and 1 waiting review, exactly one notice lists all four. Ten more ticks send nothing.
- AC12: when capacity returns, paused runs resume first, then waiting steps, then queued tasks, within the run limit. A later second episode sends a second notice.
- AC13: the notice is re-sent after a restart if it wasn't delivered, and an episode that spans a restart is not announced again.
- AC14: a provider that is only busy never sends a notice.

**Selection and global**
- AC15: a fresh Codex window at 100% with a future reset refuses the account, even when every other account is over 90%.
- AC16: pytest, ruff and the web-ui tests are green, and the new result files are committed.

## Part B: Plan

**Estimate:** 12 tasks in 5 waves, about 3.5 to 4.5 hours including a final review and one fix round. Each task works on its own branch off `switchboard-007-quota`, and edits to shared files are fenced with `# 007 Task n`. As AGENTS.md asks, each task writes its failure modes first and is tested end to end. Unit tests are only for the pure classifier and the view builder.

**Wave 0**
- **T1 – check the facts.** This is the only task that may change the plan.
  - Does the locked Codex app-server send live rate-limit updates during a turn? This decides T4's path.
  - Do Codex errors tell `usageLimitExceeded` apart from `rateLimitExceeded`?
  - Save one real Claude rate-limit event as a test fixture.
  - Is a new answerer `by="quota"` safe? List every place that reads `by`.
- **T2 – foundation.** Migration 11, `QuotaSettings` in `config.py`, a new `core/quota.py` with types and helpers for waits and episodes, and a sample block in `config.example`.

**Wave 1** (in parallel)
- **T3 – Claude usage.**
  - `claude_signals.rate_limit_data` keeps the type and utilization.
  - A fenced hook in `record_runtime_event` calls `quota.record_claude_window`. It maps five_hour to the 5-hour window and seven_day to weekly, ignores overage, and merges with the other window.
  - A `rejected` event cools the account through `apply_limit`.
  - Usage windows get an optional `source` field; old rows still load.
- **T4 – live Codex usage.**
  - Path A, if Codex sends live updates: record them as they arrive.
  - Path B, if not: probe each busy Codex account every 10 minutes from the daemon tick, using the existing probe rules.
- **T5 – quota or throttle.**
  - The Codex error code goes at the start of the failure detail.
  - `cooldowns.classify_429` is a pure function.
  - Throttle attempts are counted from `quota_waits`, so they survive a restart.
- **T6 – selection and view.**
  - The 100% rule goes into `select_account`.
  - `capacity_view` and `format_capacity_lines` are pure functions.

**Wave 2**
- **T7 – automatic move** (one agent owns `runs.py`). In `RunManager.failed`, on a quota limit with another account free and under the move limit:
  - raise the question marked `auto`;
  - don't post it to Telegram (`operator_facing` returns false for it);
  - answer it as Core with "retry on another account";
  - record the move as automatic.

**Wave 3**
- **T8 – automatic resume and backoff** (same agent).
  - A throttle, or a quota limit with no free account, opens a wait row and an `auto` question in one transaction.
  - At the start of each queue pass, `resume_waits` either closes the wait (if the operator already answered) or answers it as Core once a slot and an account are free.
  - The dashboard shows "paused (quota), resumes at X" (a new optional `paused` field on runs).
- **T9 – episode notice.**
  - A per-tick check of each provider opens or closes episodes.
  - The notice goes through the existing Telegram notice path, so it is re-sent after a restart.
  - At most 10 items, then "and N more". Linear task titles are cleaned before display.
  - The `m4_capacity` test's description and result file are updated.
- **T10 – surfaces.** `GET /capacity`, the new account fields, the regenerated OpenAPI schema and types, the Capacity block in `/status`, the Capacity card on Overview, and the paused banner on the run page.

**Wave 4**
- **T11 – end-to-end tests.** A new `m007_harness` built on the M4R harness. Seven scenarios, each with its own result file:

  | Scenario | Covers |
  |---|---|
  | `m007_capacity_view` | AC1–AC3 |
  | `m007_auto_move` | AC4, AC5, AC7, AC8 |
  | `m007_backoff` | AC6 |
  | `m007_empty_runtime` | AC11–AC14 |
  | `m007_override` | AC9 |
  | `m007_restart` | AC10 |
  | `m007_selection_full` | AC15 |

  The `m4_capacity` diff is reviewed by hand: the only allowed change is the one notice.
- **T12 – docs and checks.**
  - Rewrite the README's Cooldowns, Selection and Retry-on-another-account sections, and add a Capacity section.
  - Add two doctor warnings: auto-move on a provider with a single account, and a reviewer provider with fewer than 2 accounts.
  - Set 007's status, and add new follow-ups for handing steps to the other provider (G9) and for the usage census.

### Risks

1. **Runs now move without a tap.** One `quota:` block switches it off. There is a move limit, and every move shows on the dashboard.
2. **D15 changes for this one case.** `empty_notice: false` restores the old silence.
3. **Claude readings are coarse.** The CLI reports only on status changes, so the view shows each reading's source and age, and selection uses only fresh readings.
4. **Codex may send no live data.** Then path B adds one process start per busy account every 10 minutes.
5. **A Codex move loses context.** It starts a fresh thread with a handoff prompt, as the operator's move does today.
6. **Reviews can get stuck.** An automatic move adds an account to the build's builder set. With only 2 Claude accounts, a build that moved once leaves no Claude account a reviewer may use, and builders are never eligible, so the review waits until the operator acts. The doctor warns about this, and the notice says "only builder accounts free".
7. **Core now answers questions.** The history must show "answered automatically (quota)".
8. **`runs.py` contention.** One agent owns it.

### Assumptions

- A1: Claude usage comes only from SDK events; no token is read.
- A2: Automatic move and resume are on by default.
- A3: Only a 100% window refuses an account.
- A4: "Out" means out because of limits, not busy, logged out or disabled.
- A5: Handing a step to the other provider is out of scope.
- A6: Opus- or Sonnet-only weekly caps count as the weekly window and still cool the whole account. 016's monthly-spend cap is deferred.
- A7: An automatic move sends no Telegram message.
- A8: There is no "capacity is back" message.
- A9: Milestone name M6Q, migration 11.
- A10: Long-lived setup tokens and login-expiry warnings (016 item 5) are out.

### Open questions

1. Should automatic move and resume be on by default, or opt-in?
2. Is one notice per episode right, or do you also want a line per automatic move, or a "capacity is back" line?
3. Is reading Claude's rate-limit events enough for now, or should the token-reading usage census be the next security item?
4. When a build has used both Claude accounts, should the Claude review wait for you, switch to a reviewer on the other provider, or be allowed on the builder account that wrote the least?
5. Should handing a step to the other provider be its own follow-up, opt-in per persona?
6. Should an Opus-only weekly cap still block the whole account in this milestone?
7. Are a 30 s, 2 min, 5 min backoff and 3 tries in 15 minutes right? Real throttle data from the overnight runs would settle it.
