<!-- Draft written by a Switchboard platform run on 2026-10-07 (delivery t_41df2ea635fa, approved plan) and recovered from its workspace or run log. Not reviewed: check it against main before building. -->

# Plan: docs PR for follow-up 016 Part A, new follow-ups 018–020, and the M6a spec and plan

**Summary:** This is a docs-only PR, with no product code.
**Part A:** follow-up 016's salvage items get homes in 001, 002, 003, 004, 007, 008 and 013, plus three new follow-ups. 016 moves to `planned (M6a)`.
**Part B:** a dated design spec and plan for "M6a, jobs and alerts": a job table, `db check`, a watchdog and the spend-cap cooldown fix. M6a is planned, not built. The PR is opened when the work is done.

---

## 1. What changes and why

The operator picked items from 016 (the Harness salvage map). The 016 Planner run (task `t_b03799526a05`, run `r_711c05dd8ebe`) put each Top item somewhere and sketched a first build slice. Its full design and plan files were lost with their worktree. Only the summary survives, in `docs/superpowers/plans/followups/2026-10-07-followup-016-harness-salvage-draft.md`. This PR writes that work down properly. Rebuild it from:
- that draft summary;
- `docs/superpowers/followups/016-harness-salvage.md` (its tables and Top items);
- the restored docs under `docs/superpowers/reference/harness/docs/`;
- the code on `main` at `f3b392d`, which this plan was checked against (section 5).

Do not try to recover the lost run's files. Rebuild from those sources.

**The operator's standing rule for this conversation:** every finished plan lands as an **open PR**. The Builder's work ends in one PR, published by the normal delivery pipeline. Nothing is left only in `.switchboard/`.

### Decisions already taken

- **Numbering (repo convention, not a product choice).** `017` is already used by `017-pr-watcher.md` (PR watcher, added 2026-10-07). The followups README says files are "numbered in the order it was added" and never deleted. So the three new follow-ups the brief calls 017/018/019 become:
  - **018: dead-man's switch and per-kind notice limits**
  - **019: drain-and-resume and reboot recovery**
  - **020: `explain` and `stuck`** (with question dedupe)

  The PR description must say this renumbering happened and why.
- **M6a scope (operator, 2026-10-07): "Core 3 + spend-cap fix".** M6a covers:
  - the daemon-owned job table;
  - `switchboard db check` as the first job;
  - the watchdog timer that messages Telegram when the daemon stops;
  - the monthly-spend cooldown fix in `core/cooldowns.py`.

  Per-kind notice gaps stay out of M6a and live in 018. M6a is 8 tasks.
- **Docs only.** Nothing under `switchboard/` changes: no code, tests, deploy files or web UI. The spec and plan describe code, files and tests that M6a will add later.

## 2. Files and modules involved

All paths are relative to the repo root. Follow-up links are written relative to `docs/superpowers/followups/`.

### Part A: follow-ups (edit 9 files, create 3)

| file | change |
| --- | --- |
| `docs/superpowers/followups/001-work-report.md` | add `## From 016` |
| `docs/superpowers/followups/002-deferred-from-m4.md` | add `## From 016` |
| `docs/superpowers/followups/003-self-improvement.md` | add `## From 016` |
| `docs/superpowers/followups/004-self-maintenance.md` | add `## From 016` |
| `docs/superpowers/followups/007-quota-scheduler.md` | add `## From 016` |
| `docs/superpowers/followups/008-private-evals.md` | add `## From 016` |
| `docs/superpowers/followups/013-parallel-plan-execution.md` | add `## From 016` |
| `docs/superpowers/followups/018-dead-mans-switch.md` | **new** |
| `docs/superpowers/followups/019-drain-and-reboot-recovery.md` | **new** |
| `docs/superpowers/followups/020-explain-and-stuck.md` | **new** |
| `docs/superpowers/followups/016-harness-salvage.md` | status → planned; new "Where each Top item went" section; links |
| `docs/superpowers/followups/README.md` | index rows for 016 and 018–020; the "Order" list |
| `docs/superpowers/plans/followups/README.md` | the 016 row's note points to the M6a spec and plan |

### Part B: M6a spec and plan (create 2, edit 3)

| file | change |
| --- | --- |
| `docs/superpowers/specs/2026-10-07-switchboard-m6a-jobs-and-alerts-design.md` | **new**: design spec |
| `docs/superpowers/plans/2026-10-07-switchboard-m6a-jobs-and-alerts.md` | **new**: implementation plan (8 tasks, 4 waves) |
| `docs/superpowers/plans/README.md` | append the M6a design and plan links to the Switchboard paragraph; add "M6a takes 12" to its migrations sentence |
| `docs/superpowers/specs/2026-10-01-switchboard-roadmap.md` | new `### M6a — Jobs and alerts` section after M5, in the M4R section's shape (links, bullets, migration number). No "As built" subsection yet |
| `docs/superpowers/ledger.md` | progress row `M6a jobs and alerts \| 8 \| 0 \| planned (spec and plan)`, an updated total row, and a `### M6a jobs and alerts` estimate block. This follows the repo's `delivery-ledger` skill: write the estimate before the build starts, and never edit it later |

**Out of bounds:** `switchboard/**`, `CHANGELOG.md`, `README.md`, `HOW-IT-WORKS.md` and the `.claude/` files. Earlier docs PRs (#37, the 017 commits) touched none of these. Do not touch follow-ups other than the ones listed. 012 and 014 appear in 016's "Related" list but are not in this brief.

## 3. Order of work

Do Part A, then Part B, then the checks. One commit per numbered step is fine. Use the repo's style: `docs(switchboard): …` subject and the attribution trailer.

### Step 1: `## From 016` sections in the seven existing follow-ups

**Shape.** Put the section before `## Related` / `## Open questions` where those exist; otherwise put it just above the closing "Draft design and plan" line. Each section has:
- one intro line: `From [016 Harness salvage](016-harness-salvage.md), picked 2026-10-07.`
- a bullet per item. Each bullet gives:
  - the item;
  - its restored doc(s), linked as `../reference/harness/docs/<group>/<file>.md`, or `git show f93f54b^:<path>` when git-only;
  - one line on what it gives this follow-up.
- a short **Rules to keep** list, quoted from the doc's lessons in plain language.

Keep each section to about 10–25 lines. Copy the facts from 016's tables. Invent none.

| follow-up | items (016 section/row) | rules to keep (from 016 and the doc) |
| --- | --- | --- |
| **001** work report | token-cost method: [436](../reference/harness/docs/token-cost/infra-436-diagnosis.md), [438](../reference/harness/docs/token-cost/infra-438-candidate-notes.md), [555](../reference/harness/docs/token-cost/infra-555-candidate-notes.md) for "why was it costly"; bounded transcript reader (git: `src/hermes_orchestrator/transcript_lines.py`); plain-text `hygiene()` for PR bodies (git: `plain_text.py`, `publication_narrative.py`); Mermaid export ([work graph visual](../reference/harness/docs/dashboard-and-graph/work-graph-visual.md)); context ceiling (git: `docs/infra-{435,553,554}-candidate-notes.md`); `explain`, `stuck` and question dedupe now in **[020](020-explain-and-stuck.md)** | de-duplicate usage by `(message id, request id)`; never read a transcript whole (30–120 MB cost 4–5 GB per call); same graph → byte-identical Mermaid; hygiene never touches code, URLs or `path:line` |
| **002** deferred from M4 (auto-merge) | [merge with unknown outcome](../reference/harness/docs/merge-and-ci/merge-unknown-outcome.md), [249 CI custody](../reference/harness/docs/merge-and-ci/infra-249-ci-custody.md): required reading before auto-merge; timeouts test (git: `tests/test_http_client_timeouts.py`) | record `attempted` before the merge call; an unclassifiable result is a bounded wait and then a reconcile from GitHub, never "failed"; a cancelled workflow is not a failed merge; group CI failures by root-cause signature; every client sets an explicit timeout (httpx's default 5 s caused three false failures) |
| **003** self-improvement | self-update with health probe and rollback ([runtime re-attempt](../reference/harness/docs/operations-and-recovery/runtime-reattempt.md)); the token-cost method as evidence (436); operator memory per role (git: `operator_memory.py`) | terminal intents are named (`rolled_back`, `refused`, `ambiguous`) and nothing retries by itself; roll back to the prior runtime if the new daemon never proves healthy; memory files are capped, committed with an atomic one-path commit |
| **004** self-maintenance | the **job table** ([559](../reference/harness/docs/operations-and-recovery/infra-559-candidate-notes.md)) and the **integrity job** ([616](../reference/harness/docs/operations-and-recovery/infra-616-daemon-startup.md)) are now **M6a** (link the spec and plan); dead-man's switch → **[018](018-dead-mans-switch.md)**; worktree reclaim rules ([432](../reference/harness/docs/worktrees/infra-432-candidate-notes.md), [471](../reference/harness/docs/worktrees/infra-471-diagnosis.md), [428](../reference/harness/docs/worktrees/infra-428-slice-d-notes.md)); generated reference docs ([548](../reference/harness/docs/testing-and-docs/infra-548-candidate-notes.md), [441](../reference/harness/docs/testing-and-docs/infra-441-candidate-notes.md)); [atomic transitions](../reference/harness/docs/operations-and-recovery/atomic-transitions.md) as the outbox checklist; [400 durable identifiers](../reference/harness/docs/design-lessons/infra-400-diagnosis.md); legacy-upgrade test (git: `tests/test_legacy_upgrade.py`) | 004's jobs run on M6a's table, with no cron; never remove a worktree a running process uses (its exe or cwd is inside); archive unretained commits first; defer with a typed reason, never remove on doubt; generated docs get a `--check` that fails CI; never pin a schema version as a literal in a test; display names never become durable keys |
| **007** quota scheduler | [586 usage census](../reference/harness/docs/accounts-and-usage/infra-586-usage-census.md); [587 grant](../reference/harness/docs/accounts-and-usage/infra-587-grant.md); [388 renewal](../reference/harness/docs/accounts-and-usage/infra-388-credential-renewal.md), [388 login expiry](../reference/harness/docs/accounts-and-usage/infra-388-watchdog-login-expiry.md); [434](../reference/harness/docs/accounts-and-usage/infra-434-diagnosis.md), [433](../reference/harness/docs/accounts-and-usage/infra-433-diagnosis.md), [406](../reference/harness/docs/accounts-and-usage/infra-406-interim-stored-logins.md) as an `account_health.py` checklist; [provider caps](../reference/harness/docs/accounts-and-usage/provider-caps.md): the **`monthly_spend` half is fixed in M6a**, the **model-specific weekly cap stays here**; host pressure ([477](../reference/harness/docs/operations-and-recovery/infra-477-diagnosis.md)) shared with 013 | read accounts one at a time; never refresh a token another process may hold; never print or keep a token; only a real `claude -p` turn rotates an expired access token, and `claude auth status` never refreshes; login expiry is a credential fact, never a usage limit; the reset clock in a limit message is not the clearance time. **Open question carried here:** the census (Top item 1) and setup tokens (Top item 5) would reverse the rule in `core/cooldowns.py` that Switchboard never reads an account's token. Does the operator allow that? |
| **008** private evals | [305 baseline](../reference/harness/docs/evals-and-baselines/infra-305-baseline.md) (the design); [557 child mix](../reference/harness/docs/token-cost/infra-557-child-mix-baseline.md) (replay harness); experiment rules (git: `docs/archive/plans/2026-09-06-pr2-throughput-experiments.md`) | matched arms under the same model, tools, acceptance and budget; a held-out split with a digest that proves it did not move; config fingerprints, so trials match only when identical; "insufficient evidence" under 20 deliveries; one variable per trial |
| **013** parallel plans | host permits and pressure admission ([477](../reference/harness/docs/operations-and-recovery/infra-477-diagnosis.md)); impact test selection ([315](../reference/harness/docs/testing-and-docs/infra-315-impact-testing.md)); derived readiness ([280](../reference/harness/docs/design-lessons/infra-280-derived-readiness.md), [280 inventory](../reference/harness/docs/design-lessons/infra-280-inventory.md)); Mermaid plan graph ([work graph visual](../reference/harness/docs/dashboard-and-graph/work-graph-visual.md)) | readiness and wave membership come from the dependency edges, never from a stored flag; pressure worsens at once and relaxes only after N calm samples; hold new workers, never kill running ones; one host permit for the full suite; exactly one authoritative full-suite run per final SHA, and any gap falls back to the full suite |

For 001 and 007, also adjust any text that now contradicts the picks. For example, 007's "Not yet" list can point to the 016 section. Keep the edits minimal.

### Step 2: new follow-ups 018, 019, 020

Use the standard short format, like `007`, `010` and `017`:
- `# NNN — Title`
- `**Status:** …`
- `**Added:** 2026-10-07, from [016](016-harness-salvage.md) Top item N, picked by the operator.`
- `## The problem` (2–4 lines)
- `## Done looks like` (numbered or bulleted, checkable)
- `## Rules to keep (from Harness)`, linking the restored docs
- `## Open questions`
- `## Related`

Each file is about 25–45 lines.

- **018 — Dead-man's switch and per-kind notice limits.**
  - Status: `planned (M6a: the watchdog); per-kind notice limits: ready`.
  - **Problem:** Switchboard's Telegram notices come from the daemon, so it cannot say "the daemon is down". Repeated account and job notices can spam.
  - **Done, watchdog (link the M6a spec):** an external timer reads a file the daemon rewrites every tick and messages Telegram when it goes stale. It repeats at most every N minutes, says "back" on recovery and stays silent after a clean stop.
  - **Done, per-kind limits (not in M6a):** a minimum gap per notice kind (account notices, job notices). Questions and "PR opened" are never held back.
  - **Source:** `git show f93f54b^:src/hermes_orchestrator/operator_notify.py` and `config/notifications.example.yaml`.
  - **Open questions:** the gap defaults (the draft proposed 30 min for accounts and 60 min for jobs); a laptop (launchd) watchdog.
- **019 — Drain-and-resume and reboot recovery.**
  - Status: `ready`. Builds on 006.
  - **Done:** `switchboard drain` / `resume` with durable states `on / winding_down / off / blocked / resuming`. Admission closes, runs reach checkpoints, and "off" is claimed only when the remaining-work inventory is empty. One predicate gates every automatic start. Add a reboot runbook in the deploy README and an E2E that simulates a reboot. Add a "resume parity" assertion: a resumed run reaches the same verdict as an uninterrupted one (git: `tests/e2e/test_rehearsal_resume_parity.py`, `test_wind_down_resume.py`).
  - **Rules (from [330](../reference/harness/docs/operations-and-recovery/infra-330-system-winddown.md), [297](../reference/harness/docs/operations-and-recovery/infra-297-post-reboot-recovery.md), [reboot-surviving recovery](../reference/harness/docs/operations-and-recovery/reboot-surviving-seat-recovery.md) and [327 current intent](../reference/harness/docs/design-lessons/infra-327-current-intent.md)):**
    - a PID recorded before a reboot is untrustworthy, so compare the host boot time with the record's time;
    - identity is a content digest, not stat fields;
    - recover a surviving process before replacing it;
    - a human correction becomes the controlling revision before any automatic continuation.
  - Mention that once 019 exists, M6a's watchdog can tell a drain from a crash.
- **020 — `explain` and `stuck`.**
  - Status: `ready`. Feeds 001 and is a 006 follow-on.
  - **Done:** `switchboard explain TASK` is read-only (opened `mode=ro`) and ends with the derived next action. `switchboard stuck` lists every blocked item with the command that clears it. This extends the doctor `fix:` rule to every task block and question, with a refusal-code registry (meaning plus clearing command, or a "pending" reason). Add one open question per condition, auto-resolved with a receipt when the condition clears. Write an E2E that checks question keys for the "one question per retry" trap. Add a test that proves the read commands never write.
  - **Docs:** [543](../reference/harness/docs/cli-and-operator-surface/infra-543-candidate-notes.md), [544](../reference/harness/docs/cli-and-operator-surface/infra-544-candidate-notes.md), [563](../reference/harness/docs/cli-and-operator-surface/infra-563-candidate-notes.md).
  - **Evidence:** agents read the DB with raw `sqlite3` 4,709 times in 7 days. One stuck seat had 2,307 pending decisions.

### Step 3: update 016 and the indexes

- **`016-harness-salvage.md`:**
  - Status line → `**Status:** planned (M6a: job table, db check, watchdog, spend-cap fix; every other Top item mapped to a follow-up, see "Where each Top item went")`.
  - Add `## Where each Top item went (operator, 2026-10-07)` after "Top items". It is a 10-row table: item → home → status:

    | Top item | home | status |
    | --- | --- | --- |
    | 1 usage census | 007 | waits on the token question |
    | 2 job table | M6a | planned |
    | 3 dead-man's switch | M6a watchdog + 018 | gaps in 018 |
    | 4 host pressure | 013 and 007 | |
    | 5 setup tokens | 007 | waits on the token question |
    | 6 drain and reboot | 019 | |
    | 7 self-update | 003 | |
    | 8 test selection | 013 | |
    | 9 eval design | 008 | |
    | 10 explain and stuck | 020 | |

    Below the table, one line on the "Also worth a look" items:
    - `monthly_spend` → M6a;
    - model-specific cap → 007;
    - worktree reclaim → 004;
    - merge unknown-outcome → 002;
    - generated docs → 004.
  - Mark the answered open questions inline with "Answered 2026-10-07: …":
    - job table before 004: yes, as M6a;
    - which items first: 2, 3 and the spend-cap fix.

    Leave the token question open, pointing to 007.
  - Add the M6a spec and plan and 018–020 to `## Related`. Keep the existing "Draft design and plan" line.
- **`followups/README.md`:**
  - Set row 016's status to `planned (M6a)` and keep its title.
  - Append rows 018, 019 and 020 with title, status and source `operator, 2026-10-07, from 016`.
  - In "Order", add point 6: M6a (from 016) has its spec and plan; build next or with 007, at the operator's call. Say it plainly, without inventing priorities.
- **`plans/followups/README.md`:** in the 016 row's note, add "superseded by the [M6a spec](…) and [plan](…)".

### Step 4: M6a design spec

File: `docs/superpowers/specs/2026-10-07-switchboard-m6a-jobs-and-alerts-design.md`. Follow the shape of the M4R design (`specs/2026-10-05-switchboard-m4r-stall-recovery-design.md`), with these sections:
- `Status:` line, dated 2026-10-07, against `main` at `f3b392d`; link to the plan.
- **Inputs:** 016 Top items 2 and 3, the provider-caps doc, 559, 616, the operator's scope ruling of 2026-10-07.
- **Paths:** `sb/` = `switchboard/src/switchboard/`, `dep/` = `switchboard/deploy/`.

The required content of each section follows. Section names are a guide; the content is binding.

1. **Goals.**
   - G1: one daemon-owned scheduler, driven by the existing tick, with no cron.
   - G2: a slot runs at most once, even across a restart.
   - G3: a hung job never blocks the tick and dies with its whole process group.
   - G4: the operator hears when the daemon itself stops ticking, from outside the daemon.
   - G5: a monthly-spend cap is never treated as a 5-hour limit.
2. **Non-goals.**
   - per-kind notice gaps (018);
   - drain mode (019);
   - usage census and setup tokens (007; the token question);
   - model-specific caps (007);
   - a backup job with pruning (`backup` never prunes today);
   - a laptop launchd watchdog;
   - dashboard pages beyond a jobs list in the CLI;
   - adopting job children across a restart.
3. **Operator scope (binding, 2026-10-07):** job table, `db check` as the first job, the watchdog timer to Telegram, the spend-cap fix. Notice gaps excluded.
4. **What exists today**, with file:line evidence for the Builder to fill in from `main`:
   - **Tick:** `TICK_SECONDS = 10` at `sb/app.py:47`; `tick_forever` at `sb/app.py:396`; health checks run in their own loop at `sb/app.py:318`.
   - **Event hooks already do the risky parts:**
     - `hooks.check_command` (`sb/core/hooks.py:388`): the command is absolute, outside the agent roots, a regular file, not group- or world-writable, and owned by root or the daemon user, and so is every directory above it;
     - `EventHookPool._spawn` (`sb/core/hooks.py:706`): `start_new_session=True`, a clean `env`, `cwd="/"`, killpg on timeout and on exit, a bounded output tail.
   - **Migrations:** the last is 11 (yolo grants), so M6a takes **12**. Checked free on every local `sb/*` branch; recheck at build time.
   - **Cooldowns:**
     - `Kind = Literal["session", "weekly", "other"]` (`sb/core/account_state.py:22`);
     - the `_SESSION` regex matches `session limit` (`sb/core/cooldowns.py:97`);
     - `CEILING["session"] = 5h` (`:63`).
   - **The bug:** the real message is `You've hit your monthly spend limit · your session limit resets 12:20am (America/Chicago) · /usage-credits …` (provider-caps doc). It classifies as `session`, so the account cools for at most 5 hours and is picked and fails again.
   - **Clearing:** `account enable --clear-cooldown` (`sb/account_cli.py:348`) is the only clear.
   - **Telegram:** the token comes from `SWITCHBOARD_TELEGRAM_TOKEN` or `telegram_token_file`, and the chat is `telegram_chat_id` (`sb/config.py:26,793,799`). `TelegramApi` accepts an httpx `transport` (`sb/channels/telegram_api.py:40`), so the watchdog can be tested with a fake.
   - **Process start time:** `procprobe` has no start time today (`parse_stat` returns state, ppid and ticks).
   - **The systemd unit:** `KillMode=control-group` (`dep/switchboard.service`). Every job child dies when the daemon stops or restarts, so adoption is unnecessary on the server (decision D3).
   - **No `db` CLI exists.** `PRAGMA quick_check` is used today only for the graph saves (`sb/workflow/graph/acceptance.py:621`).
5. **Design: the job table.**
   - **Config.** `switchboard.yaml` `jobs:` holds a list of 0 to 20 entries:
     - `name` (slug, unique);
     - `command` (argv list; `command[0]` absolute, checked with `hooks.check_command`, the same rule as M4R event hooks);
     - exactly one of `interval_minutes` (≥ 1) or `daily_at` (`"HH:MM"`, local time);
     - `timeout_seconds` (1–86400, below the interval);
     - `enabled` (default true).

     pydantic forbids unknown keys. A bad `jobs:` entry fails config load like the rest of `switchboard.yaml`, which differs from Harness, where an invalid file was skipped. Record that as a decision. A command that `check_command` refuses at run time settles `refused`, is never run, and is reported by doctor.
   - **Durable state (migration 12).**

     Table `jobs`:
     - `name` PK, `schedule`;
     - `next_run_at`, `run_count`;
     - `last_started_at`, `last_finished_at`;
     - `last_outcome` ∈ {`running`, `exited`, `timed_out`, `spawn_failed`, `refused`, `lost`};
     - `exit_code`, `pid`, `deadline_at`;
     - `consecutive_failures`, `notified_failure` (0/1).

     Table `job_runs` holds the history: `id`, `job`, `started_at`, `finished_at`, `outcome`, `exit_code`, `duration_ms`, `output_tail`. Keep only the last 50 per job. Both tables are additive.
   - **The tick.** `JobRunner.tick(now)` is called from `tick_forever` in its own `try`, like the routine escalation.
     - It only claims and spawns. It never awaits a child.
     - Each child has a watcher task that enforces the deadline, kills the group, and settles.
     - **Claim:** a CAS `UPDATE` on `(name, run_count, next_run_at, last_outcome != 'running')` that sets `running`, `run_count+1`, `next_run_at = next_after(now)` and `deadline_at`. Commit before the spawn.
     - **Spawn:** `start_new_session=True`, an env holding only `PATH`, `HOME` (the daemon's home), `LANG`, and `SWITCHBOARD_CONFIG` pointing to the config dir; no secrets; `cwd="/"`.
     - **Output** goes to `<state_dir>/jobs/<name>/output.log`, rotated once to `.1` past 5 MiB. The tail goes to `job_runs`.
     - **Settle:** a CAS on `(name, run_count, 'running')`.
     - **Timeout:** SIGKILL to the group, then settle `timed_out`.
     - **Normal exit:** killpg whatever is left in the group, never a plain kill of the leader pid.
   - **Schedule maths.**
     - An interval job is due at the last claim plus the interval. A daily job is due at the first local `HH:MM` strictly after the last claim.
     - After downtime spanning several slots, the job runs exactly once to catch up.
     - A new interval job runs on the first tick. A new daily job waits for its time.
     - A schedule change recomputes from `last_started_at`.
   - **Restart (D3).** On daemon start, every `running` row is settled `lost` and its slot is **not** re-run. On the server, systemd already killed the group. On a laptop, if the recorded pid is alive **and** its start time matches the recorded one (add a `start_time(pid)` to `procprobe`: Linux `/proc/<pid>/stat` field 22, macOS `ps -o lstart=`), its group is killed. Otherwise it is left alone, because a recycled pid is never killed.
   - **Failure notices.** These avoid spam without 018:
     - one Telegram notice on the first failure of a streak (`timed_out`, a non-zero exit, `spawn_failed`, `refused`, `lost`): the name, outcome, tail line and log path;
     - one "recovered" notice on the next success;
     - nothing in between.

     They are sent through the daemon's existing `send_to_user`.
   - **Surfaces.** `switchboard jobs list [--json]` (read-only) shows each job's schedule, last outcome, last run and next run, and marks rows no longer configured. Doctor reports a refused job command.
6. **Design: `switchboard db check`.**
   - **Usage:** `switchboard db check --config <dir> [--full]`.
   - **Read-only:** it opens Core's DB, and the graph saves file when present, with a `file:…?mode=ro` URI.
   - **Checks:** `PRAGMA quick_check` by default, `integrity_check` with `--full`.
   - **Output:** one line per file: `ok`, or the first 5 problems.
   - **Exit codes:** 0 ok, 1 a problem found, 2 refusal (no state dir, not the state dir's owner; the same owner rule as `backup`).
   - **Never writes:** the E2E proves the DB's bytes and mtime don't change. It never creates `-wal`/`-shm` as another user (the owner rule).
   - **The first job:** the deploy README's example `switchboard.yaml` gains:

     ```yaml
     jobs:
       - name: db-check
         command: [/opt/switchboard/app/switchboard/.venv/bin/switchboard, db, check, --config, /etc/switchboard, --full]
         daily_at: "04:30"
         timeout_seconds: 1800
     ```

     It is not enabled by default in code (D5).
7. **Design: the watchdog.**
   - **The alive file.** At the end of each tick the daemon writes `<state_dir>/alive.json` atomically (tmp file, fsync, rename, mode 0600). It holds `pid`, `started_at`, `ticked_at`, `tick`, `version` and `state: "running"`. On a clean shutdown (lifespan `finally`) it writes `state: "stopped"`.
   - **The command.** `switchboard watchdog --config <dir>` is one-shot and never needs the daemon:
     - it reads `alive.json`;
     - it treats the daemon as **down** when the file is missing, unreadable, or `ticked_at` is older than `watchdog.down_after_minutes` (default 5) while `state == "running"`;
     - `state: "stopped"` → silent (D6);
     - **down** → a Telegram message to `telegram_chat_id` through `TelegramApi`, with the token from the same sources as the daemon: "Switchboard has not ticked since HH:MM (N min). Check: `systemctl status switchboard`, `journalctl -u switchboard -n 50`";
     - it repeats at most every `watchdog.repeat_minutes` (default 120);
     - when the file is fresh again after a notice → one "Switchboard is ticking again (down N min)";
     - its own memory is `<state_dir>/watchdog.json` (`last_notice_at`, `down_since`), written atomically;
     - with no Telegram configured → exit 2 with one line, sending nothing.
   - **Settings:** `switchboard.yaml` `watchdog:` with `down_after_minutes` (≥ 2) and `repeat_minutes` (≥ 10).
   - **Deploy:** new `dep/switchboard-watchdog.service` (`Type=oneshot`, `User=switchboard`, the same `EnvironmentFile` and `ExecStart … watchdog --config /etc/switchboard`) and `dep/switchboard-watchdog.timer` (`OnBootSec=5min`, `OnUnitActiveSec=2min`). Install steps and a live check go in the deploy README. Doctor reports whether the timer is enabled (server mode only).
8. **Design: the spend-cap fix.**
   - **New kind:** `spend` in `Kind`.
   - **Classifier:** `_SPEND = r"\bmonthly spend limit\b|\bspend limit\b"`, checked **before** weekly and session in `_kind`. Any message with `spend limit` is `spend`, whatever reset clock it quotes.
   - **Timing:** `FALLBACK["spend"] = CEILING["spend"] = MAX_COOLDOWN` (8 days). The quoted reset time is ignored for `spend` ("the reset clock in the message is not the clearance time").
   - **Probes:** a healthy probe never shortens it. This rule exists already; the E2E proves it holds for `spend`.
   - **Notice text:** "monthly spend cap: only you can clear it. Raise the cap, then `switchboard account enable <alias> --clear-cooldown`".
   - **Every place that renders a kind:** account status, the fix line, Telegram, the dashboard label in `web/`.
   - **Schema:** `cooldown_kind` is free TEXT, so there is no migration.
9. **Security.**
   - Job commands live in operator config only. They are behind the agent-config gate like `switchboard.yaml`, and agents can never register one (M4R H4).
   - Jobs get no secrets in their env.
   - `alive.json` and `watchdog.json` are 0600 in the 0700 state dir.
   - The watchdog sends only fixed text plus times; no task or agent text reaches it.
   - `db check` is read-only.
10. **Decisions made in this design (D1–D8), each with its alternative:**
    - D1: config in `switchboard.yaml`, not a separate `jobs.yaml`.
    - D2: a bad entry fails load.
    - D3: no adoption; settle `lost`.
    - D4: notices on the first failure and on recovery only.
    - D5: `db-check` as a documented example, not a built-in.
    - D6: clean stop is silent.
    - D7: the spend cooldown is 8 days and needs a manual clear.
    - D8: a systemd timer, not a second daemon.
11. **Assumptions (list them):**
    - "M6a" is the right name.
    - The job table comes before 004.
    - The server is Linux with systemd. The laptop has no watchdog in M6a.
    - The operator accepts a "not ticking" alert after an *unclean* stop until 019 exists.
    - The defaults: watchdog down after 5 min, repeat every 120 min, timer every 2 min; `db-check` daily at 04:30 with `--full`.
    - Model-specific caps wait for 007.
12. **Open questions (for the operator, at build time):**
    - Should a daily backup job with pruning join M6a? It needs a `--keep N` on `backup`.
    - Is the clean-stop silence right, or should the watchdog say "stopped" once?
    - Should job failure notices also go to the dashboard messages?
    - Laptop watchdog through launchd: when?
    - Should `jobs list` get a dashboard card in M6a or later?
13. **Tests (E2E first), scenario list E1–E8:** see this plan's section 4, Part B list. Also the live checklist L1–L4 (pending the operator):
    - L1: install the timer and stop the daemon with `kill -9` → a Telegram alert within about 7 min;
    - L2: start the daemon → "ticking again";
    - L3: `db-check` runs nightly and `jobs list` shows it;
    - L4: a real spend-cap message, if one is ever seen.
14. **Migration and compatibility:** migration 12 is additive. A config with no `jobs:` and no `watchdog:` behaves exactly as today, apart from the alive file being written.

### Step 5: M6a implementation plan

File: `docs/superpowers/plans/2026-10-07-switchboard-m6a-jobs-and-alerts.md`. Follow the M4R plan's shape and headings:
- the agentic-workers banner;
- `## Estimate (written 2026-10-07, before any work; never edited afterwards)`;
- Goal, Architecture, Tech Stack, Spec link;
- "Code on disk this plan was written against: `main` at `f3b392d`", plus the "code wins" rule;
- `## Global Constraints`, `## Review Focus`, `## File Structure`, `## Task index`, `## Dependency graph and waves`, `## Shared files (who edits what)`;
- `### Task N: …` sections with `- [ ]` steps, each starting with its E2E scenario (written first and failing), then code, then the touched suites, ruff and artifact update;
- `## Decisions made in this plan`, `## Self-review`.

**Tasks (8, 4 waves):**

| # | task | wave | depends on | E2E written first |
| --- | --- | --- | --- | --- |
| 1 | Migration 12 (`jobs`, `job_runs`); `JobSettings`/`WatchdogSettings` in `sb/config.py` (fenced `# M6a Task 1`); `tests/e2e/m6a_harness.py` World (extends the M4R world: injected clock, fake Telegram, real daemon in-process, a tmp script dir owned by the test user for job commands) and a smoke scenario | 0 | none | `test_m6a_harness_smoke.py` |
| 2 | `sb/core/jobs.py` `JobRunner`: claim CAS, spawn (own session, clean env, `cwd=/`), deadline watcher, killpg, log rotation, settle, `job_runs` capped at 50, startup `lost` settle; `procprobe.start_time(pid)` (Linux and macOS) | 1 | 1 | E1 runs on schedule, log and row; E2 hung job plus grandchild killed at timeout while the tick and stall check keep running; E3 restart inside the interval doesn't re-run, multi-slot downtime catches up once, claim-without-pid → `lost`, not re-run; E4 a refused command never runs |
| 3 | `sb/db_cli.py`: `switchboard db check [--full]` (read-only URI, owner rule, exit 0/1/2), registered in `cli.py` (fenced) | 0 | none | E5 ok on a healthy DB with bytes and mtime unchanged; a corrupted copy → exit 1 with a problem line; a wrong user → exit 2 |
| 4 | Spend-cap kind: `account_state.Kind`, `cooldowns._SPEND/_kind/FALLBACK/CEILING`, the reset clock ignored for `spend`, notice and fix-line text, the Telegram and web labels | 0 | none | E7 (on the M4 capacity world): a run fails with the spend message → the account cools `spend` for 8 days (not ≤5 h); the next task takes another account; a healthy probe doesn't shorten it; `account enable --clear-cooldown` clears it |
| 5 | Alive file: atomic `alive.json` at the end of each tick and `state: stopped` on clean shutdown (fenced in `sb/app.py`) | 1 | 1 | part of E6 setup: the file is fresh while ticking and reads `stopped` after a clean shutdown |
| 6 | Wire `JobRunner` into `tick_forever` (own `try`), first-failure and recovered notices via `send_to_user`, `switchboard jobs list [--json]`, doctor check of job commands | 2 | 1, 2 | E8 a failing job sends one notice across three failures and one "recovered"; `jobs list` output; doctor names a refused command; E5b the `db-check` job, configured as in the deploy README, runs daily and records `exited 0` |
| 7 | `sb/watchdog_cli.py`: `switchboard watchdog` (stale, missing, stopped, repeat, recovered, no-Telegram exit 2); `dep/switchboard-watchdog.{service,timer}`; doctor timer check (server); `test_deploy.py`-style unit-file assertions | 2 | 1, 5 | E6 fresh → silent; daemon killed (stale) → exactly one message through the fake transport; re-runs inside `repeat_minutes` silent; after it, one repeat; fresh again → one "ticking again"; clean stop → silent |
| 8 | Docs: README (jobs, watchdog, spend cap), HOW-IT-WORKS section, deploy README (example `jobs:`, timer install, live checklist L1–L4), `test_docs_m6a.py` in the style of `test_docs_m4r.py`; roadmap "As built"; then the full gate (`uv run pytest -q`, `uv run ruff check .`) and the final security and product reviews with one budgeted fix round | 3 | all | none new (docs test) |

- **Waves:** 0 = {1, 3, 4}; 1 = {2, 5}; 2 = {6, 7}; 3 = {8}.
- **Shared files:**
  - `sb/app.py`: Tasks 5 and 6, fenced.
  - `sb/config.py`: Task 1 only.
  - `sb/cli.py`: Tasks 3, 6 and 7, each one fenced `add_parsers` line.
  - `sb/doctor.py`: Tasks 6 and 7, fenced.
- **Artifacts:** `tests/e2e/artifacts/m6a_*.e2e.json`.
- **Estimate (from the ledger's Rates; M5 ran at ~13 min and ~11M tokens per task with slim briefs):**
  - 8 tasks, 4 waves;
  - **~2–2.5h** of build;
  - plus final reviews and one fix round (~1.5–2h);
  - **3.5–4.5h** wall-clock with no stalls;
  - **~0.1–0.15B tokens**;
  - weight 8 of ~213 (≈ 4%).

  Not in the estimate: the live checklist, and stalls.
- **Review focus:** the claim and settle CAS, killpg (never a bare kill), the recycled-pid rule, `check_command` reuse, `db check` never writes, watchdog message text has no untrusted text, the spend classifier ordering.

### Step 6: plans README, roadmap, ledger

- **`plans/README.md`:** append to the Switchboard paragraph: "[M6a jobs and alerts design](../specs/2026-10-07-…) (from follow-up 016: …) and its [M6a plan](2026-10-07-…) (8 tasks in four waves; not started)". Change the migration sentence to "… M5 10, yolo grants 11 and M6a 12". Check the yolo row's number against `migrations.py` (11).
- **Roadmap:** add a `### M6a — Jobs and alerts` section after M5's, linking the spec and plan, with 5 bullets (job table, db check, watchdog, spend cap, migration 12).
- **Ledger:**
  - progress table row `| M6a jobs and alerts | 8 | 0 | planned (spec and plan) |`;
  - update the total row (`~213`, done unchanged, recompute ≈ %) and add a dated note that the total grew;
  - add `### M6a jobs and alerts` with an **estimate** row copied from the plan's Estimate, plus basis, not included and weight rows. Leave actual and gap empty.

### Step 7: checks, then the PR

1. **Scope check:** `git diff --name-only origin/main...HEAD` lists only the files in section 2. Nothing under `switchboard/`.
2. **Link check (verification artifact):** run a throwaway script from `$TMPDIR`, not committed. It parses every Markdown link in the changed files, resolves relative paths from each file's directory, and checks for `#anchor`-free target existence. Paste its summary in the PR body, e.g. `checked N links in 16 files, 0 broken`.
3. **Content checks (grep):**
   - each of the 7 follow-ups has exactly one `## From 016`;
   - files 018/019/020 exist and start with `# 018 —` / `# 019 —` / `# 020 —`;
   - the README index has rows 018–020 and 016 says `planned (M6a)`;
   - the plan has exactly 8 `### Task N:` headings (`grep -cE '^##+ Task [0-9]+'` = 8, the ledger skill's weight rule);
   - the spec has an "Assumptions" and an "Open questions" section.
4. **Docs tests stay green:** `cd switchboard && uv run pytest -q tests/test_docs_*.py` and `uv run ruff check .`. These are expected unchanged; run them because the docs tests read repo docs.
5. **Publish:** commit with `docs(switchboard): follow-up 016 picks, follow-ups 018–020, M6a jobs-and-alerts spec and plan` and the attribution trailer. Open **one PR** (the operator's rule). The PR body gives:
   - a phone-length summary;
   - the 017 → 018–020 renumbering note;
   - the M6a scope ruling;
   - the link-check line;
   - "docs only; nothing under `switchboard/` changes".

## 4. Tests

This PR changes no behaviour, so there is no new E2E in this PR. Verification is:
- **(a)** the scope check (no file outside the docs list);
- **(b)** the link-check summary as a repeatable artifact in the PR body;
- **(c)** the grep content checks;
- **(d)** `uv run pytest -q tests/test_docs_*.py` and `uv run ruff check .` unchanged and green.

**For the M6a build the plan describes,** E2E comes first, per AGENTS.md. Every task starts with its scenario in the M6a World. The scenarios, in order:
- **E1** a job runs on its schedule (log, row, `job_runs`)
- **E2** a hung job and its grandchild are killed at the timeout, and the tick never blocks
- **E3** a restart doesn't double-run; downtime catches up once; a claim without a pid is `lost`, not re-run
- **E4** a refused command never runs
- **E5** `db check` is read-only; ok, corrupt and wrong-user cases
- **E5b** the `db-check` job end to end
- **E6** the watchdog: silent, alert, repeat, recovered, clean stop
- **E7** the spend cap: 8 days, another account, probe-safe, cleared only by hand
- **E8** notice on the first failure, then on recovery

Each writes `tests/e2e/artifacts/m6a_*.e2e.json`.

## 5. Facts checked against `main` at `f3b392d` (for the spec's "What exists today")

- **Follow-ups:** 001–017 exist; `017-pr-watcher.md` is taken.
- **Tick and loops:** `TICK_SECONDS = 10` (`sb/app.py:47`); `tick_forever` at `sb/app.py:396`; health checks in their own loop (`:318`).
- **Event hooks:** `hooks.check_command` at `sb/core/hooks.py:388`; `_spawn` (own session, clean env, killpg) at `:706`.
- **Migrations:** the last is 11 (yolo grants). No local `sb/*` branch has a 12.
- **Cooldowns:** `Kind` at `sb/core/account_state.py:22`; `_SESSION` matches `session limit` at `sb/core/cooldowns.py:97`; `CEILING` session 5 h at `:63`; `MAX_COOLDOWN` 8 days at `:49`.
- **Clearing:** `--clear-cooldown` at `sb/account_cli.py:348` and `account_state.py:457`.
- **Telegram:** `TelegramApi(transport=…)` at `sb/channels/telegram_api.py:40`; token env `SWITCHBOARD_TELEGRAM_TOKEN` and `telegram_token_file` at `sb/config.py:26,799`.
- **procprobe:** no process start time today.
- **systemd:** `KillMode=control-group` in `dep/switchboard.service`.
- **No `db` CLI.** `quick_check` exists only for the graph saves.
- **`backup` never prunes** (`sb/backup_cli.py` docstring).
- **Docs PRs** (#37, the 017 commits) touched only `docs/superpowers/**`. No CHANGELOG entry.

## 6. Risks

- **Numbering drift.** The brief and the draft say 017/018/019. Renumbering to 018/019/020 must be applied everywhere: the follow-up files, 016's mapping, the README, the 004 and 001 cross-links, and the PR body. A missed reference leaves a dangling link. The link check catches broken file links but not a wrong number in prose, so grep for `017` in the changed files and confirm each hit means the PR watcher.
- **Rebuilding a lost plan.** The 016 run's full design is gone. The spec must not claim facts the code doesn't show. Every "today" claim cites file:line from `main` (section 5), and anything not verified is marked as an assumption.
- **Spec too vague to build from.** Mitigation: the plan gives each task its E2E scenario, files and fences, and the spec lists the decisions D1–D8 with alternatives.
- **Migration number collision.** Another branch may take 12 before M6a builds. The plan says to recheck at build time and take the next free number.
- **Ledger edits.** The skill forbids editing estimates later. Add only new rows and the new section, and touch no existing estimate text. Recompute the total row carefully.
- **Scope creep in Part A.** Follow-ups 012 and 014 are mentioned in 016 but not in the brief. Leave them unchanged, and say so in the PR body.
- **Watchdog false alarms after a deliberate stop.** This is mitigated in the design by the clean-stop `stopped` state. An unclean stop still alerts until 019 (drain) exists. This is recorded as an assumption.
- **PR not opened.** The operator explicitly flagged plans that never became PRs. The Builder's last step is opening the PR, and the reviewer checks it exists.
