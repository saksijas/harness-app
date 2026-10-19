# Switchboard noise audit: 2026-10-19

Agent: Claude Opus 5.5 (read-only audit). Window: 2026-10-12 to 2026-10-19 10:05 UTC. In practice the activity runs from 2026-10-15; Telegram is live from 2026-10-16 16:32.
Sources: `~/switchboard-state/switchboard.db` (opened read only), `GET /api/home` and `GET /api/inbox/items`, and the code at `switchboard/src/switchboard` on `main` (a1d6f876).

## Summary

In 7 days the operator got **88 questions** (59 run questions and 29 workflow questions), **83 Telegram posts** from Core, **6 notices**, **31 orchestrator chat replies**, and today **5 Inbox items**. About **70 of the 88 questions** (roughly 80%) are noise: repeats of one root cause, a retry Core could make itself, a rubber-stamp, or stale items.

| # | Kind (where it shows) | 7d count | Looks like a blocker? | Really needs you? | Verdict | Fix | Size |
|---|---|---|---|---|---|---|---|
| 1 | Receipt and validator-environment dispute loop: builder `❓` decisions, escalated "Routine question", and `🧭 Delivery stopped (blockers / cycle_cap)` | 17 + 7 + 15 = **39** | yes (❓, ⛔, "stopped") | once per root cause | **Top noise**: repeats and duplicates | Merge, dedupe by packet, fix the config gap | M |
| 2 | Improve (Miner) deliveries: plan approvals, planner questions, crash retries | 7 + 6 + 4 + 7 = **24** (+5 answered by the orchestrator) | yes | no; the operator cancelled 10 of 11 | Noise | Merge findings, quiet channel | M |
| 3 | `Run failed (crash)`: daemon restart or a transient error | **10** | red "stopped after an error" | no: all 9 answers were Retry | Noise | Auto-retry once | S |
| 4 | Permission cards for the agent's own scratch files | **8** | ❓ "Needs: outside its workspace" | no: all were allowed, median 0.1 min | Noise | Auto-allow own scratch | S |
| 5 | Stale Inbox "PR ready … draft, not approved" for merged PRs | **2** (open since 10-16) | no (ready) | no | Stale | Drop merged or done | S |
| 6 | Stale "Plan ready" for plan-only tasks | **2** (open since 10-16; came back after a clear) | no, but read as "paused" | no | Stale | Close the task or clear on Open | S |
| 7 | Escalated routine question wording | 12 | ❓ | 5 real, 7 avoidable | Raw text leaks | Rephrase | S |
| 8 | Orchestrator chat echo of a manual run's reply | **4** | no | no | Duplicate | Skip the wake | S |
| 9 | First-stall notice `⏸ … stalled … Restarted once` | 2 | yes (⏸) | no: already handled | Looks like a blocker | Make quiet | S |
| 10 | Weekly Improve digest | 2 | no | no (the 2nd one is a repeat) | Stale count | Count this week only | S |
| 11 | Prompt-cache TTL monthly note | 1 | no | no ("keep 5m", +0.0%) | Says nothing | Drop when "keep" | S |
| 12 | Real: operator plan approvals (5), planner decisions (4), PR opened, merged and next (5), budget cap (1), second-stall question (1), jo-loans validator (1 of 3) | ~17 | yes or no | **yes** | Keep | Rephrase the raw `error_kind` only | S |

## How messages reach the operator (the rules)

- **Telegram questions.** `channels/telegram.py:233-242` subscribes to `question`, `workflow_question` and `question_escalated`. `post_question` (`telegram.py:344`) posts every question for which `operator_facing` (`channels/render.py:129`) is true: **every non-routine kind** (decision, failure, permission, approval) and a routine question only once escalated. No rule checks for repetition, task kind (Improve) or auto-recoverability.
- **Telegram notices.** These are rows recorded as `messages(direction='core_to_user', channel='telegram')`, sent through `post_recorded` / `notice` (`telegram.py:354-371`). They carry `question_id` for questions and `kind='notice'` for PR-watch, Improve and plan notices. The send itself has no event kind; the row is `message.recorded`.
- **Inbox and Home.** `inbox.py:159` `_all`. A pending question becomes `question`, `approval` or `stuck` (failure questions, red). An idle manual run becomes `finished` or "Plan ready". `delivered()` (`web/workflow_api.py:449`) gives "PR ready". The tones come from `web-ui/src/lib/status.ts:70` (stuck is danger red) and `InboxList.tsx:44`.
- **Decision questions.** Claude's `AskUserQuestion` always becomes kind `decision` (`runtimes/claude.py:661`), and `core/models.py:8` makes that kind operator-only. **A builder's question never passes through the orchestrator first.**

## Kind by kind: noise, examples, fix

### 1. Receipt and validator dispute loop (the top offender, 39 prompts)

- **What:** reviewers keep raising packets such as "Packet p1 can only close with Core receipts (full pytest, … pnpm run check …)". Core's validator for harness-app runs only lint and doc tests, and the `test` helper was refused for `limit` 9 times on 10-16. All 23 verdicts in the window were `corrections_required`. The builder cannot satisfy the packet, so each cycle produces:
  (a) a builder `decision` (`claude.py:661`), then
  (b) the builder's `blockers` output, which becomes a workflow `failure` (`workflow/agent_steps.py:1106-1125`), then
  (c) at the cap, a `cycle_cap` failure (`workflow/core_steps.py:270-277`). **One more cycle** extends the cap by just 1, so the next cycle asks again.
- **Examples:** "Docs PR: spec and plan for followup 010" (a docs-only PR) produced **10 workflow failures between 15:28 and 16:59 on 10-16**: q_0f809828, q_c9c130b4, q_f55f360d, q_42aafdd2, q_fe4f2c0e, q_665a3959, q_91155681, q_ab36e358, q_3fcec7f4 and q_259d1a2e, each answered in 0.1 to 5 min. On top of those came 4 builder decisions (q_bd8f94b0, q_ca1c5067, q_5da5578c "came back with the same p5 packet", q_432cee85 "come back a fourth time") and 2 escalated routine questions.
- **Duplicates:** q_5da5578c (decision, 16:49:19) and then q_91155681 (blockers, 16:50:10) cover the same packet p5. q_b34ca9eb (16:49:33) and then q_6cb19092 (16:50:30) are the same pair for docs drift. The same pattern repeated on "In-app Connect" (q_dd6ffcb0, q_d6311e7f, q_cf069dee, q_1ff8a170, q_b8b88e58, q_fe4b9dc8, then cancel) and on "File upload" (q_f545802c, q_799fca2b, q_f183ff1a, q_54e22685, q_ccdf76ac "cycle 4 of 5").
- **Same pattern, different root:** the jo-loans `store-copy` validator fails with ".git/info/exclude: Operation not permitted": q_b05bb5d9 (10-18), q_a02b7100 and q_f449a409 (10-19). The last one is **pending now** and is the only Needs you item on Home. The operator's answers were "tyr again" and "huh skip the blocker", and it came back anyway.
- **Real part:** one item per root cause ("Core can't produce receipt X for repo Y: add it to the validator, or waive it").
- **Fix (M):**
  1. Fingerprint packets by `(workflow, packet ref, summary)`. When a correction cycle returns an already-disputed packet unchanged, raise **one** question ("waive packet / publish draft / cancel") instead of rerunning the build. This goes in `core_steps.py` around the cycle step (≈270).
  2. While a builder decision about the same step is pending or was just answered, fold its `blockers` failure into it (`agent_steps.py:1106`).
  3. Let **One more cycle** take N cycles, or ask "until clean".
  4. Root cause: give the harness-app validator the checks the reviewer demands, or tell the reviewer prompt that checks missing from Core's receipt list are "not available" rather than blocking (`workflow/prompting.py:631` renders `(no receipts)`).
  5. The jo-loans validator's sandbox needs write access to `.git/info` (a config fix).

### 2. Improve (Miner) deliveries (24 prompts plus 10 duplicate findings)

- The Miner produced **10 findings with the same pattern**, "A long stretch of looking without changing anything (19 to 224 steps)" (`improve_findings` imp_8b1a4f … imp_608237). The fingerprint is per session (`improve/miner.py:626`, title at `:685`). Each finding became a delivery, and each delivery sent a Telegram plan approval (q_63cb04d9, q_33b01031, q_3e7fa36a, q_16e3368e, q_6c30dd76, q_1269487e, q_d66722e9). Its planner also asked "which session is this?" questions that nobody can answer: q_dc127fbe, q_689a2592, q_3ee83256 ("mostly a Miner false alarm"), q_e3cecb6e, q_74f098e7 and q_69e36800, plus q_26e578df, where the operator wrote "oh i have no clue".
- On 10-18 16:43 the operator said "disable all", and the orchestrator cancelled 10 of 11 Improve deliveries (m_5904ec7d).
- **Fix (M):** fingerprint `readonly_run` by pattern and shape, not by session (one finding, with sessions as evidence). Route Improve-task approvals and questions to the Improve page or a digest, not Telegram: a rule in `operator_facing` keyed on an Improve task (`persona_store`, or the task's `task_sources`). Give the planner the finding's evidence in its brief so it stops asking "which session".

### 3. `Run failed (crash)` after a daemon restart or a transient error (10)

- `core/runs.py:970` fails every `starting` run with no session as "daemon restarted before the session started". `runs.py:2237` then raises an operator `failure` question, shown red as "stopped after an error" in the Inbox. Examples: q_60272792, q_8f2fd822 and q_c672d682 (10-16 19:58:29-30, three at once); q_e4c94416, q_1d28da3b and q_8c9756c9 (10-18 16:32:41, three at once). Transient: q_63b8c84c and q_2551df95 (`ClosedResourceError()`), q_3f6dacd5 (`ENOTFOUND`). **9 of 9 answers were `retry`**, most within 0.3 min. q_2551df95 sat for 38 h.
- **Fix (S):** in `recover()` (`runs.py:970`), restart a run that never had a session instead of failing it. In `failed()` (`runs.py:2126`), auto-retry once for the `crash` kind when the detail is a known transient error (ClosedResourceError, ENOTFOUND or similar), and ask only if the retry also fails.

### 4. Permission cards for the agent's own scratch (8)

- All 8 cards were allowed, at a median of 0.1 min. They covered `Read` of its own `/private/tmp/claude-501/<worktree-slug>/<session>/tasks/*.output` (q_5c9f4d47, q_3d3532d5), its own account's `projects/<worktree>-plan/<session>/tool-results/*.txt` (q_c4779846), and its own task's `.switchboard/plan.md` (q_d6fccb9f). Three `Write`s to `/tmp/claude-501/*.md|mjs` came within 2 min (q_51f95de2, q_f6f81789, q_76e8165e), and a Grep that looks like it was in its own worktree was labelled "reads code" (q_2d429884).
- **Fix (S):** in `runtimes/policy.py` (`is_auto_allowed`, :61, asked at :697), auto-allow read and write under the run's own session temp dir and tool-results dir, and reads of its own task worktree's `.switchboard/`. Shared `/tmp/claude-501/` should stay a question, or better, point the run's TMPDIR at a per-run directory. Check why q_2d429884's own-worktree Grep was not inside `cwd`.

### 5 and 6. Stale Ready items that never clear

- `delivery:t_8c3348623fe9` "PR ready … PR #69 · draft, not approved" and `delivery:t_463d406f8cdd` "PR #68". Both PRs were **merged on 10-16** (`pr_watches` stopped/merged, tasks `done`). `delivered()` (`web/workflow_api.py:449`) lists every delivered workflow that has a PR receipt and never checks the PR state. **Fix (S):** leave out rows whose task is `done` or whose watch stopped as merged or closed, or show "merged" and clear the item automatically.
- `finished:r_ded60906fde5` (Cleanup task) and `finished:r_5bb2fd76d1da` (fork plan) show "Plan ready" with tasks still `active`. The operator cleared them on 10-15 14:00. They came back because chatting with the run is "newer activity" (`inbox.py:_visible`). On 10-16 18:27 the operator asked why "cleanup task is still on pause" and "fork is paused". **Fix (S):** move a plan-only task to `done`, or to a "plan delivered" state, once Plan ready has been opened. Alternatively, do not count operator-initiated chat turns as fresh activity (`inbox.py:236-250`, `core/plan_ready.py`).

### 7. Escalated routine questions: raw wording (12)

- `render.py:549-555` prints "Routine question: <the worker's raw question>", then "Context:", then "Escalated: <the orchestrator's note>". The same content appears twice, with ids such as `vd_2883ac7f9002/p5`, `sb/t_eb212d4d62bf` and `4c629d15de`. The operator's replies show the confusion: "huh? iok ok" (q_b35ae098), "a" (q_fbe000d7), "stack" (q_aaec2f88, which a planner then had to ask about again in q_13d9fe2f), "k" (q_5879d045), "ok what?" (q_25c23ac3), "tyr again" (q_b05bb5d9), "huh skip the blocker" (q_a02b7100).
- **Avoidable:** q_aaec2f88 (can a build stack on another branch: a product fact the orchestrator should know) and q_047fb355 (the cancelled delivery's findings: the orchestrator could summarize them). Five more were about receipt config (see 1).
- **Fix (S):** headline with the orchestrator's plain note, drop the word "Routine", and put the raw question behind the link. In `orchestrator/prompt.py:72`, tell the orchestrator to answer product-capability questions.
- **Related friction:** answers typed in chat do not reach the question ("I can't pass that on myself", m_5118bb3e, m_bc651f91). Let the orchestrator forward a chat reply to the single pending question on that task (M).

### 8. Orchestrator echo of a manual run's reply (4)

- `orchestrator/agent.py:308-330` wakes on every `run_idle` of a manual run, including turns the operator started by messaging the run. The orchestrator then retells the run's own reply in Chat: m_7d982947 (10-15 14:03), m_0635de7e (10-16 13:25:18, after "[operator] ok whats next?"), and m_70bc178e plus m_778145d5 (**32 s apart, same planner**, after two operator messages to the run). **Fix (S):** skip the wake when the idle turn was started by an operator message to that run.

### 9. First-stall notice (2)

- `core/stalls.py:568-577` posts "⏸ Build of "…" stalled: 50 agent-minutes without a worktree change (no_progress). Restarted once from the checkpoint." to Telegram (m_8f029389 10-16 17:52, m_92853b9c 10-16 23:35). Core has already acted on these. The second stall becomes a question, which is real (q_3ec143ad, `⛔`). **Fix (S):** record the first stall on the web and in the task timeline only. Send Telegram only for the second stall.

### 10 and 11. Digest and job notices

- `improve/proposals.py:195-215` counts **all** findings in state `new`, not the ones new this week. The 10-19 digest (m_abfde856) said "9 new improvement ideas … 0 minutes saved", but all 9 are from 10-15. **Fix (S):** count by `created_at` within the week, skip the digest when the count is 0, and leave out "0 minutes".
- `jobs/cache_ttl_job.py:16-41` (m_c1f22117) sends "expiries … 0 (0 tok) … +0.0% … keep 5m": a note with no action in it. **Fix (S):** notify only when the recommendation is to change the TTL.

### 12. Real messages (keep these, light polish)

- **Plan approvals for operator tasks:** q_d40e1b76, q_8344b295, q_2f95979e, q_e4cefac0, q_63f76822. **Planner decisions:** q_9c78acef, q_d5193045, q_5a48e7d5, q_d5bc7145. **Budget cap:** q_903e7754. **PR notices:** "PR opened", "PR #68 merged", "PR #69 merged" and "Drafted builds" (`prwatch/poller.py:274`, `merge_next.py:191`).
- **Polish (S):** `render.py:289` shows the raw `error_kind` ("Delivery stopped (cycle_cap)", "(blockers)"), and "PR opened" shows "review: corrections_required". Map these to words, for example "hit its correction limit" or "the reviewer still wants changes".
- **Minor:** Home capacity shows claude-a "1% left" from data 64 h old whose reset time has passed. `CapacityBar.tsx` marks it stale, but it should read "usage unknown" once `resets_at` has passed (S).

## Not noisy (checked)

`pr_watch.error` (2), `account.health` (10), `account.cooldown` (1), `task.no_capacity` (32) and helper refusals (9) raised no operator message. They are events only.

## Suggested order

1. Item 3 (auto-retry crash) and item 4 (scratch auto-allow): both S, removing 18 prompts.
2. Items 5, 6, 8 and 9: all S, covering stale items and echoes.
3. Item 1, the dispute loop: M. It is the biggest win, about 39 prompts a week, and it hits the real deliveries.
4. Item 2 (Improve): M. It is mostly dormant now that the deliveries are cancelled, but it will come back with the next Miner run.
5. Items 7, 10, 11 and 12: wording, all S.
