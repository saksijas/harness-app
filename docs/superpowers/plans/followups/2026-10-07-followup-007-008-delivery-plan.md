<!-- Draft written by a Switchboard platform run on 2026-10-07 (delivery t_5387bf259d5f, approved plan) and recovered from its workspace or run log. Not reviewed: check it against main before building. -->

# Plan: docs PR with the specs and plans for follow-ups 007 (quota scheduler) and 008 (private evals)

**Summary (phone):**
1. Docs only: write 2 design specs and 2 implementation plans, one of each per follow-up, under `docs/superpowers/`.
2. Set 007 and 008 to "planned, not built" in their follow-up files and in the follow-up index. Link the new docs from the plans README.
3. No product code, tests, config or ledger changes. Everything goes into one PR.

---

## 1. What changes and why

The operator asked for a **docs PR** ("dc PR", 18:41), after the orchestrator suggested putting
007 and 008 together in one PR. The Planner runs for 007 and 008 are finished, but their outputs
(run summaries `r_3dc553be9cd9`, `r_3e143e77bf74`) can't be read. The orchestrator confirmed
this. So the Builder **re-derives the designs** from the follow-up files, the restored Harness
reference docs, the existing specs and plans, and the code on `main` (`67fa3c9`). The designs
must match the orchestrator's summary. Each spec must list its assumptions and open questions.
Those questions are for the operator to settle when a build is picked. They aren't settled here.

Files written (all new except the last three):

| file | kind |
|---|---|
| `docs/superpowers/specs/2026-10-07-switchboard-quota-scheduler-design.md` | new, 007 design |
| `docs/superpowers/plans/2026-10-07-switchboard-quota-scheduler.md` | new, 007 implementation plan |
| `docs/superpowers/specs/2026-10-07-switchboard-private-evals-design.md` | new, 008 design |
| `docs/superpowers/plans/2026-10-07-switchboard-private-evals.md` | new, 008 implementation plan |
| `docs/superpowers/followups/007-quota-scheduler.md` | edit: Status line + links |
| `docs/superpowers/followups/008-private-evals.md` | edit: Status line + links |
| `docs/superpowers/followups/README.md` | edit: index rows 007, 008 (status column) |
| `docs/superpowers/plans/README.md` | edit: one sentence linking the two specs and plans in the Switchboard paragraph |

**Nothing else changes.** Not touched: `switchboard/` code, tests, config examples, `ledger.md`,
and any other follow-up. The ledger estimate goes in when a build is picked. Each plan still
carries its own written-before-work estimate (ledger skill rule).

## 2. Conventions to follow (read these first)

- **Spec shape:** `specs/2026-10-05-switchboard-m4r-stall-recovery-design.md`:
  - Title `# Switchboard <name>: <subtitle> (design)`.
  - Then a `Status:` paragraph that names the base commit (`main` at `67fa3c9`) and links the plan.
  - Then `Inputs:` and a `Paths:` note (`sb/` = `switchboard/src/switchboard/`).
  - Then Goals, Non-goals, Operator scope (binding), "What exists today" (a table with
    file:line evidence), the design sections, and the decisions taken without the operator
    ("Decisions made unattended — review", numbered, each with its alternatives).
  - Add a final **"Assumptions and open questions"** section. The brief requires it.
  - Keep the two specs much shorter than M4R's 1,000 lines. Target 250–450 lines each.
- **Plan shape:** `plans/2026-10-05-switchboard-m4r-stall-recovery.md`:
  - The "For agentic workers" header.
  - **Estimate (written 2026-10-07, before any work; never edited afterwards)**, with tasks,
    waves, wall-clock, the basis from the ledger "Rates" section, what isn't in the estimate,
    and the weight against ~205 project tasks.
  - Goal, Architecture, Tech Stack, Spec link, and "Code on disk this plan was written against"
    with the named functions. Add the "if a name moved, the code wins" line.
  - Global Constraints.
  - Dependency graph and waves, Shared files with fences (`# Q7 Task <n>` / `# E8 Task <n>`,
    AGENTS.md "Fence shared-file edits").
  - Then tasks with checkbox steps. **E2E first** (AGENTS.md): each task's tests are the
    milestone World's scenarios, written before the code, and each writes a committed
    `tests/e2e/artifacts/*.e2e.json`. Run commands from `switchboard/`:
    `uv run pytest -q`, `uv run ruff check .`.
  - Keep each plan at 400–900 lines. The tasks are real tasks, but give a short code sketch
    only where a name or contract must be pinned. No full implementations.
- **Milestone labels:** Use `Q7` for 007 and `E8` for 008 as working names in fences and test
  file prefixes (`test_q7_*.py`, `q7_harness.py`; `test_e8_*.py`, `e8_harness.py`). Say in each
  spec that the name is provisional until the operator places it in the roadmap.
- **Prose style:** plain, short sentences, operator-facing. Match the existing docs. Name the
  code by `sb/…` path and function.

## 3. Content of the 007 spec (quota scheduler)

Base it on what is built. Put each fact in the "What exists today" table with its evidence:

| fact | where |
|---|---|
| Typed cooldowns `weekly` / `session` / `other`, with fallbacks, ceilings, escalation and only-extends | `sb/core/cooldowns.py` (module docstring; `apply_limit`, `FALLBACK`, `CEILING`) |
| Selection skips unusable, disabled, flagged, cooling and busy accounts. It prefers accounts under `usage_skip_percent` (default 90). Over-limit accounts run only when nothing else can | `sb/core/capacity.py` `select_account` (`skip_percent=90`), `Selection.over_limit`, `USAGE_FRESH` 6 h; `sb/config.py` `usage_skip_percent` |
| Usage windows are stored per account as `UsageWindow(kind, used_percent, resets_at)` | `sb/core/account_state.py` `UsageWindow`, `record_usage` |
| **Only Codex usage is read** (`account/rateLimits/read` probe in the health monitor). **Claude usage isn't read at all**: "Switchboard never reads the account's token, so there is no usage endpoint to ask" | `sb/core/health_monitor.py` (`record_usage` calls), `sb/core/account_health.py`, `sb/core/cooldowns.py` docstring |
| The Claude SDK already emits `RateLimitEvent`. Today only `status` and `resets_at` are kept, as a `run.runtime.rate_limit` timeline event | `sb/runtimes/claude_signals.py` `rate_limit_data`, `RATE_LIMIT_STATUSES` |
| A 429 fails the run, applies a typed cooldown, and raises a failure question. "Retry on another account" (`retry_other_account`) runs **only when the operator taps it** | `sb/core/runs.py` `failed` (rate_limit branch), `_other_accounts`; `sb/core/session_move.py` ("never automatic") |
| Review never runs on a builder's account | `sb/workflow/engine.py` `builder_accounts`, `excluded_accounts` |
| Steps wait for capacity with one `waiting_note` naming the account and its reset (M4 final fix) | `sb/core/capacity.py` `waiting_note` |
| M4R names a usage limit as a stall cause, and its unblock action is `retry_other_account` / `wait` | `sb/core/stalls.py` |
| `/status` and the dashboard show no per-account window or usage | `sb/core/snapshot.py` `status_snapshot`/`format_status` |

**Gaps to design (the scope):** These come from follow-up 007's "Not yet" and "Done looks like"
lists, plus follow-up 016's items for 007.

- **G1. Claude usage from the SDK.** Extend `rate_limit_data` to keep the `RateLimitEvent`
  `rate_limit_type` (5-hour vs weekly, plus the model-specific weekly cap) and `utilization`.
  Map these to `UsageWindow` (`five_hour`→`session`, `seven_day*`→`weekly`) and store them with
  `record_usage`, marked with the source `sdk` and the reading time. The data is passive: it
  updates only while a run on that account is streaming. The existing `USAGE_FRESH` rule ages
  it out. `allowed_warning` becomes an early warning.
  **Assumption:** the locked SDK (`claude-agent-sdk` 0.2.162) exposes those fields. The build's
  first task checks this, and if they're missing it falls back to status/reset-only.
- **G2. One capacity view.** A single read model across both providers, shared by the dashboard
  (accounts/Settings) and Telegram `/status`. One line per account: alias, provider, the 5-hour
  and weekly used %, the reset times, cooling until (and its kind), and the source and age of
  the reading ("no reading" when there's none, never 0%).
- **G3. A 429 mid-run moves to another account.** On a `rate_limit` failure, Switchboard marks
  the account cooling (as today). When another eligible account of the same provider exists,
  it resumes the run there through the existing `session_move` path, never on a builder account
  for a review step. The design lists the bounds: at most one automatic move per run lineage per
  window, a recorded event, and a Telegram note. When no account is eligible, the operator gets
  the question as today. The spec states the default plainly, and records whether to keep a
  setting that preserves today's tap-only behaviour as an open question.
- **G4. An empty runtime is announced once.** When every account of a runtime is cooling or
  full, send one Telegram message listing the waiting tasks with their earliest resume time.
  Send it once per empty episode, not per task or per tick. Send a second note when capacity
  returns.
- **G5. Limit families (016 "provider caps").** Add `monthly_spend`: no reset, so it needs the
  operator, and is never assumed to clear within 8 days. Add a model-specific weekly cap that
  blocks only that model, if the runtime can choose another model. Otherwise it's recorded as
  weekly.
- **Non-goals (say why):**
  - Reading the OAuth usage endpoint (016 item 1, usage census). It reads tokens, which
    conflicts with "never reads the token" and with M4S. This is listed as an alternative and
    an open question.
  - Long-lived setup tokens and login-expiry warnings (016 item 5).
  - Host-pressure admission (016 / 013).
  - A Bedrock route.
  - Handing a step to the **other provider** (Claude↔Codex). The follow-up lists it "when the
    operator allows it". Design it only as an operator question action, or defer it. Pick one,
    and list it under open questions.
- **Data:** at most one migration. It adds the reading source/time to the usage storage and an
  "empty-runtime episode" record. The number is the next free one after M5's 10; the build
  checks `sb/core/migrations.py`.
- **Assumptions and open questions:** include at least these:
  - the SDK fields (G1);
  - the G3 default (automatic vs tap) and its per-window bound;
  - cross-provider handover;
  - whether a passive-only Claude reading is enough, or the usage census is wanted later;
  - the milestone name and its place in the order (follow-ups README "Order": 007 is next).

## 4. Content of the 007 plan

- **Estimate:** sized from the gaps. Expect about 10–14 tasks in 4–5 waves, ~4–6 h, using the
  ledger rates. Show the arithmetic as M4R does.
- **Wave 0:**
  - The SDK field check (a recorded fact, not a test).
  - The migration and settings.
  - The E2E world `tests/e2e/q7_harness.py`, built on `m4_harness.World`. Fakes only at the
    boundaries: the fake Claude runtime emits `RateLimitEvent`s with type and utilization, and
    the fake Codex probe returns windows.
- **E2E scenarios first** (each with its artifact):
  1. A Claude run's rate-limit events fill the capacity view. `/status` and the dashboard API
     show both providers.
  2. A 429 mid-build moves to the second account and finishes. The account is cooling with its
     kind and reset.
  3. A 429 on a review step never moves to a builder account. With no other account, the
     operator gets the question.
  4. All accounts empty: exactly one Telegram list with resume times, and one "capacity back"
     note.
  5. A `monthly_spend` limit stays until the operator acts.
- **Later waves:**
  - G1 runtime and recording;
  - G2 read model, then the Telegram and web surfaces (with a web-ui Playwright check where
    the dashboard repo already uses one);
  - G3 engine and runs change;
  - G4 notifier;
  - G5 cooldown kinds;
  - docs (README accounts section, config example).
- **Shared files to fence:** `sb/core/runs.py`, `sb/core/capacity.py`, `sb/core/snapshot.py`,
  `sb/runtimes/claude_signals.py`, `sb/config.py`.

## 5. Content of the 008 spec (private evals)

- **Goal (operator, follow-up 008):**
  - A private set of 20–50 real Switchboard tasks, each with an acceptance check, its brief,
    its repo SHA, and what counts as done.
  - **One command** re-runs the set after any change to prompts, the harness, personas or
    runtimes, and compares the results with the last run.
  - Results stay local. Live quota is spent **only when the operator starts a run**.
  - Prompt and harness PRs, including 009's, cite the eval delta.
  - This replaces SWE-bench Verified, which the operator dropped.
- **Method reused from `reference/harness/docs/evals-and-baselines/infra-305-baseline.md`**,
  as 016 item 9 recommends:
  - fixtures with a 40-hex start commit and explicit acceptance commands;
  - a development vs held-out split, with a `held_out_digest` that proves the held-out set
    didn't move;
  - a config **fingerprint** so that only matching runs compare;
  - repeats with ordinals, where every attempt counts, failures included;
  - missing costs reported as gaps, never as zero;
  - an honest "insufficient evidence" verdict below a stated rule.
  - **Skip** the native-vs-harness matched arms. Here the comparison is "this config vs the last
    config". Say so.
- **Task set:**
  - A manifest committed in this (private) repo. Propose `switchboard/evals/tasks.yaml`, and
    list the location as an open question.
  - Each entry has: id, repo, base SHA, brief, task mode, acceptance command(s), split,
    difficulty, source (the PR or plan task it came from).
  - Seed it from the shipped milestone tasks M1–M5. The acceptance check is the tests the
    original PR added, applied **after** the run and hidden from the agent. Note the risk of
    leakage through the repo history, and how the base SHA avoids it.
- **The run:**
  - `switchboard eval run [--only ids] [--repeat n]` runs each task as a real delivery through
    the daemon, in an **eval mode**: publication is off (no push, no PR, no Linear or GitHub
    writes), and the worktree is kept locally.
  - The command shows the cost of the last run and asks for confirmation before spending quota.
  - A per-run budget cap reuses the M4R caps.
  - The acceptance check runs in the validation sandbox, offline.
- **Recorded per task**, all from data Switchboard already keeps:
  - pass/fail;
  - correction cycles (workflow records);
  - wall time and agent time;
  - tokens and cost, with `cost_source`, from `sb/core/usage.py`;
  - stalls (`sb/core/stalls.py`);
  - operator questions.
- **Fingerprint:**
  - the harness git SHA;
  - a digest of `sb/workflow/prompts/*`;
  - the personas digest;
  - the runtime and SDK versions and models;
  - the relevant config digest;
  - the task-set digest.
- **Compare:** `switchboard eval compare [A] [B]` (default: the last two runs). It produces a
  per-task delta and a totals table in the ledger style, a flag when the fingerprints don't
  match, and "insufficient evidence" when the change is within noise or there are too few
  repeats.
- **Storage:** results go under the state dir (for example `<state>/evals/<run_id>/`) as JSONL
  plus a markdown report. Nothing is uploaded.
- **Gate:**
  - v1 is a **soft gate**: a short "eval delta" block that the PR body and 009's lane cite, and
    a line in the review checklist.
  - Automatic enforcement is an open question.
- **Non-goals:** public benchmarks, a hosted dashboard, LLM-judged acceptance, and running
  automatically on every PR.
- **Assumptions and open questions:** at least these:
  - where the manifest lives;
  - who curates the 20–50 tasks, and whether the build seeds ~20;
  - the repeat count and noise rule;
  - whether eval runs need a dedicated account or share the pool (quota contention with real
    work, linked to 007);
  - soft vs hard gate;
  - the milestone name.

## 6. Content of the 008 plan

- **Estimate:** about 10–14 tasks in 4–5 waves, ~4–6 h. Seeding the task set is listed
  separately, because it's operator time.
- **Wave 0:**
  - The manifest schema and loader.
  - The fingerprint.
  - The E2E world `tests/e2e/e8_harness.py`, built on the M4 World with fake runtimes. It uses
    a 2–3-task fixture set in a throwaway git repo.
- **E2E scenarios first** (each with its artifact):
  1. `eval run` with confirmation drives the fixture tasks to completion with publication off.
     It records pass/fail, cycles, time and cost, and makes no GitHub or Linear calls (the fakes
     assert zero).
  2. Without confirmation, nothing runs and no runtime is called (no quota spent).
  3. `eval compare` of two runs shows the delta, and flags a fingerprint mismatch when a prompt
     file changed.
  4. Editing a held-out task changes `held_out_digest`, and the comparison refuses it.
  5. A missing cost shows as a gap, not as 0.
- **Later waves:**
  - eval mode in the engine and publication (a fenced edit);
  - the runner;
  - the recorder;
  - compare and the report;
  - the CLI;
  - docs (README, how to cite the delta);
  - a seeding task that writes the first ~20 manifest entries from the M1–M5 history.

## 7. Follow-up and index edits

- In `007-quota-scheduler.md` and `008-private-evals.md`, replace the `**Status:**` line with:
  `**Status:** planned (spec and plan written 2026-10-07; not built, no milestone yet).`
  Add a line linking the spec and the plan. Keep the rest of each file, including 007's
  "Much of it is already built" note, which can move into a sentence below.
- In `followups/README.md`, set the status column of rows 007 and 008 to
  `planned (spec + plan, not built)`, each linking the spec. Leave the "Status line" vocabulary
  and the "Order" section alone.
- In `plans/README.md`, add one sentence to the Switchboard paragraph:
  "[007 quota scheduler design](…) and its [plan](…); [008 private evals design](…) and its
  [plan](…) (written 2026-10-07, not built)."

## 8. Order of work

1. Read the inputs: follow-ups 007, 008, 016 (rows 30–35, 117, items 1/5/9); `infra-305-baseline.md`;
   `reference/harness/docs/accounts-and-usage/{infra-586-usage-census,provider-caps}.md`; the M4R
   spec and plan (as templates); the code listed in §3.
2. Write the 007 spec, then the 007 plan, checking every file:function named against `main`.
3. Write the 008 spec, then the 008 plan, checking the same way.
4. Edit the two follow-up files, the follow-ups index, and the plans README.
5. Verify (§9), then commit and open one PR titled
   `docs(switchboard): specs and plans for follow-ups 007 (quota scheduler) and 008 (private evals)`.
   The PR body lists the open questions from both specs and says that no code changed.

## 9. Tests and verification

This PR is docs only, so it adds no tests and no E2E. AGENTS.md's E2E-first rule applies to the
**plans' contents** (§4, §6), not to this PR. Before opening the PR, check:

- `git diff --name-only origin/main` lists only the 8 files in §1.
- Every relative link in the changed files resolves. A small loop over `](…)` targets with
  `test -e` (resolved from each file's folder) prints nothing missing.
- Every `sb/…` path named in the two specs exists (`test -e`). Spot-check the functions with
  `grep -n` (`select_account`, `rate_limit_data`, `builder_accounts`, `waiting_note`,
  `apply_limit`, `record_usage`, `session_move`).
- From `switchboard/`, `uv run pytest -q tests/test_docs_m4r.py` and `uv run ruff check .`
  still pass. That's a sanity check that the docs folder edits broke nothing. No full suite is
  needed for a docs-only diff.
- Each spec has "Assumptions and open questions". Each plan has an Estimate block dated
  2026-10-07, a Waves section, and E2E scenarios listed before the code tasks.

## 10. Risks

- **The original Planner outputs are lost.** The re-derived designs may differ from what those
  runs proposed. Mitigation: match the orchestrator's summary, cite code evidence, and put every
  choice the operator hasn't confirmed under open questions.
- **SDK fields assumed** (`rate_limit_type`, `utilization` on `RateLimitEvent`). If 0.2.162
  lacks them, G1 falls back to status/reset only. The spec says so, and the plan's first task
  checks it.
- **G3 changes a deliberate M3c rule** (`session_move` "never automatic"). The spec must call
  this out as a change of behaviour that needs operator sign-off before build.
- **Eval runs spend real quota** and compete with real work (008 × 007). The spec makes
  confirmation and a budget cap mandatory, and lists a dedicated-account option.
- **Acceptance leakage:** tests that the original PR added could be visible in the repo history
  to an agent. Pinning the base SHA and applying the tests only after the run mitigates it. The
  spec states the residual risk.
- **Status vocabulary:** `planned` normally means "in a milestone". The parenthetical makes
  "no milestone yet" explicit.
- **Docs drift:** the code names come from `67fa3c9`. Both plans carry the "the code wins" rule.
