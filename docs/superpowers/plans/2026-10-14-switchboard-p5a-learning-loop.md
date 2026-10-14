# Switchboard Phase 5a (learning loop, stage A: self-improvement on spare quota) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Switchboard spends quota that would otherwise expire on improving itself. Three helpers produce findings:
- **Scout** finds new tools and ideas.
- **Miner** reads agent transcripts for waste worth turning into scripts or rules.
- **UX reviewer** judges the dashboard the way a non-engineer would.

Findings, and the operator's markdown **bucket list**, show on one dashboard page. Every change is a proposal the operator starts.

**Architecture:**
- **Spare quota only.** Every model call runs inside Phase 1's spare-quota window (`jobs/spare_quota.window_open`) and a weekly dollar cap.
- **Code first, model second.** Code does the counting (transcript patterns, screenshots, accessibility checks). A model only labels, judges or searches.
- **One findings table** holds what all three produce.
- **Kinds decide what can ship.** A finding becomes a draft delivery only when its kind is testable:
  - a script, a UI or copy change, or a doc change can ship;
  - prompt, CLAUDE.md or AGENTS.md changes stay as proposals marked "unmeasured until Phase 3 evals", and need an explicit second confirmation;
  - permissions and access rights are never a finding kind.

**Tech Stack:** Python 3.13 + uv, SQLite, `claude_agent_sdk` (tool-less calls as in Phase 2a's judge), Playwright 1.63 plus `@axe-core/playwright` (new dev dependency), React + Vite, pytest E2E worlds.

**Spec:** the operator's requests on 2026-10-14:
- A markdown bucket list worked through with unused tokens.
- "Go to all jsonl files, find something that was not effective, where we can move something to prompt or script to optimize it."
- "An agent that would constantly be working in background finding new tools or ideas (I have Grok for that so far)."
- "Self-improvement agents that can update UI, mechanics, access, readability to make it easier to use for any person, not only engineers."
- "UI, mechanics."

Related roadmap items: CC2 (spare quota, built), CC3 (error mining), 003 and 009 (self-improvement and improvement lane), 004 (job catalogue). This phase builds their safe, testable half early.

Paths: `sb/` = `switchboard/src/switchboard/`, `tests/` = `switchboard/tests/`, `web-ui/` = `switchboard/web-ui/`.

## Where this sits: Phase 5, stage A

Phase 5 (the learning loop) now has two stages:
- **5a, this plan: no evals needed.** The bucket list, Scout, the Miner, cheap labelling, the UX reviewer, the Improve page and the spare-quota schedule (Tasks 1–10 below). Two more items join, planned in detail when 5a starts, so they plug into the same findings table:
  - **Task 11, CC6 `send_feedback`:** an agent tool whose reports become `improve_findings` rows with `source='agent'`;
  - **Task 12, the 004 job catalogue:** security self-review, dependencies, flaky tests, dead code and docs drift as spare-quota jobs that write findings.
- **5b, after Phase 3 evals:** what changes agent behaviour:
  - prompt and CLAUDE.md proposals lose their "unmeasured" warning once an eval can score them;
  - CC7 operator memory;
  - the 009 improvement lane;
  - the rest of 003;
  - the CC10 follow-through (P5.7).

5a starts after Phase 2b and 2c merge (migration order 17, 18, 19). Its UI task (Task 8) waits for Phase 2e Tasks 1–5.

## Global Constraints

- **Testing (AGENTS.md):** E2E first, in `ImproveWorld` (`tests/e2e/p5a_harness.py`, Task 1, subclassing `M4RWorld`), with scripted model answers and synthetic transcript fixtures. Artifacts are `tests/e2e/artifacts/p5a_<name>.e2e.json`. Capture the RED run in each report.
- **Commands:** as in Phase 2b/2c. Web: `pnpm test`, `pnpm build`, `pnpm e2e:p5a`.
- **Migration:** exactly one, **19**, owned by Task 1. Merge order: Phase 2b (17), then 2c (18), then this PR (19). (This was "Phase 2d" until 2026-10-14; the operator folded it into the learning loop as stage 5a.)
- **Spare quota only:**
  - No scout, labelling or UX-judging model call runs unless `spare_quota.window_open(...)` is true for the account it would use **and** this week's improvement spend is under `improve.max_usd_per_week` (default 5.00).
  - A call that would cross the cap is skipped and recorded as `skipped: weekly cap`.
  - Mining and screenshots are code and always allowed.
- **Privacy:**
  - Transcripts are read as `.jsonl` only, never credentials.
  - Findings and reports hold patterns, counts, short redacted command shapes (paths under `$HOME` become `~`, tokens matching `gh[pousr]_…`/`sk-…` are dropped), and session id prefixes of 8 characters.
  - No raw transcript text is ever sent to a model. Labelling sees the redacted pattern shapes only.
- **Untrusted text:** web pages (Scout), transcripts (Miner) and pasted Grok text are untrusted. They reach a model only inside `prompting.fence`, and they reach the operator only as finding titles made of Core text plus a cut summary of at most 200 characters, shown as plain text.
- **Nothing ships by itself:**
  - Every finding is `new` until the operator acts.
  - **Start** creates a draft delivery through `admit_delivery` (`start=False`) and then starts it with the existing start path.
  - Kinds `prompt` and `instructions` need a second confirmation ("This change isn't measured yet (Phase 3 evals). Start anyway?").
  - There is no kind for permissions or access.
- **Fences:** `# P5a Task <n>`. **Commit trailer:** the implementing model's own line.

## Review Focus

1. **A web page or pasted text that tries to steer Scout or the operator** (instructions in a page, a fake "approved" finding, links that run code). Expected: Scout has read-only web tools and no write tools. Its output is parsed as data into findings, and a finding never starts work by itself. Pinned in Task 5 (`test_scout_output_is_data`).
2. **Secrets or private paths leaking from transcripts** into findings, reports, model prompts or the dashboard. Expected: redaction before storage and before any model call, so a canary token from a fixture appears nowhere. Pinned in Task 3 (`test_miner_redacts_and_never_sends_raw`).
3. **Burning money that isn't spare:** quota near the limit, a delivery waiting, the weekly cap reached. Expected: no model call. Code-only steps still run. Pinned in Task 9 (`test_spare_quota_and_weekly_cap`).
4. **A bucket-list file the operator edits by hand with odd content** (blank lines, nested bullets, emoji, a very long line, duplicate lines, a deleted line while its task runs). Expected: idempotent sync, no duplicate backlog items, a removed line leaves a running task alone, and over-long lines are refused with a note. Pinned in Task 2 (`test_bucket_list_sync`).
5. **The UX page for a non-engineer:** findings in plain words, no jargon in their titles, Start and Dismiss reachable at phone width, and the page itself passing axe with no serious or critical violations. Pinned in Task 8 (`p5a.spec.ts`).

---

## Decisions (made for this plan; change any)

| # | Question | Pick |
| --- | --- | --- |
| I1 | Where does the bucket list live? | `<state_dir>/bucket-list.md`, edited from the dashboard (a text box) or `switchboard improve bucket edit`. It isn't in a repo, so a non-engineer can edit it without git |
| I2 | Bucket-list format | One `- [ ] text` per item. Optional tags `repo:<alias>` and `persona:<name>` (default: the first repo, persona `builder`). `- [x]` lines are done. Other lines are ignored |
| I3 | Schedules | Miner weekly, Scout weekly, UX reviewer monthly. Each runs only when its turn comes **and** the spare-quota window is open, and is otherwise retried on the next window |
| I4 | Scout's tools | WebSearch and WebFetch (read-only), no file write or Bash. Prompt = `docs/superpowers/research/radar-prompt.md` plus the current roadmap item titles. The output is a JSON list of findings and a markdown radar report that Core writes under `docs/superpowers/research/reports/` as a draft-PR delivery, never a direct write to the repo |
| I5 | Grok | `switchboard improve ingest <file or ->` and a dashboard "Paste ideas" box turn pasted text into Scout findings through the same parser |
| I6 | Miner patterns | Repeated command sequences (the same 3 or more normalized Bash commands in 3 or more sessions), the same file read at the start of 3 or more sessions, retry loops (the same failing tool call 3 or more times in a session), failed tool calls by error class (CC3), and deterministic work done by a model (long runs of read-only commands with no edits) |
| I7 | Labelling model | `claude-haiku-5-5`, tool-less, fed redacted pattern shapes only. It returns `{title, kind: script|rule|doc|prompt|instructions, why, est_minutes_saved}` per pattern |
| I8 | UX reviewer | Core seeds a demo world, takes screenshots of the dashboard's main pages at 390×844 and 1280×800, runs axe, then makes one tool-less Sonnet call with the screenshots, the axe results and a plain-language rubric. It produces findings of kind `ui` or `copy` |
| I9 | Finding kinds that can start | `script`, `doc`, `ui`, `copy`, `rule`. `prompt` and `instructions` need a second confirmation. There are no `permission` or `access` kinds |
| I10 | Weekly cap | `improve.max_usd_per_week: 5.00` across all three helpers, with spend recorded per call |

## File map

| File | Task |
| --- | --- |
| `sb/core/migrations.py` (19), `sb/config.py` (`ImproveSettings`), `sb/improve/{__init__,store}.py`, `tests/e2e/p5a_harness.py` | 1 |
| `sb/improve/bucket.py`, `sb/jobs/backlog.py` (a `source` column via kv mapping, no schema change) | 2 |
| `sb/improve/miner.py` (reuses `tools/cache_ttl.py` and `tools/pr_watcher_audit.py` parsing) | 3 |
| `sb/improve/label.py`, `sb/improve/prompts/label-v1.md` | 4 |
| `sb/improve/scout.py`, `sb/improve/prompts/scout-v1.md`, `sb/personas_seed.yaml` (`scout`), `sb/runtimes/tool_profiles.py` (scout profile) | 5 |
| `sb/improve/ux.py`, `sb/improve/prompts/ux-v1.md`, `tests/e2e/p5a_demo_server.py`, `web-ui/package.json` (`@axe-core/playwright`) | 6 |
| `sb/improve/proposals.py` | 7 |
| `sb/web/improve_api.py`, `web-ui/src/pages/Improve.tsx` (+ components), the nav entry, `web-ui/e2e/p5a.spec.ts` | 8 |
| `sb/improve/schedule.py`, `sb/app.py` (jobs) | 9 |
| docs | 10 |

## Waves

A: 1. B: 2, 3, 6 (each needs 1). C: 4 (3), 5 (1), 7 (1). D: 8 (2, 7), 9 (3, 4, 5, 6). E: 10.

Sizes: T1 S, T2 M, T3 L, T4 M, T5 M, T6 L, T7 M, T8 L, T9 M, T10 S, final review. Weight 22 + 4 = 26.

---

### Task 1: Migration 19, settings, store, `ImproveWorld`

**Interfaces:**
- Migration 19:
  ```sql
  CREATE TABLE improve_findings(id TEXT PRIMARY KEY, source TEXT NOT NULL CHECK(source IN ('scout','miner','ux','bucket','paste')),
    kind TEXT NOT NULL CHECK(kind IN ('script','doc','ui','copy','rule','prompt','instructions','idea')),
    fingerprint TEXT NOT NULL UNIQUE, title TEXT NOT NULL, summary TEXT NOT NULL, detail_md TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}', est_usd_saved REAL, est_minutes_saved REAL,
    state TEXT NOT NULL CHECK(state IN ('new','started','dismissed','done')), task_id TEXT REFERENCES tasks(id),
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
  CREATE INDEX improve_findings_state ON improve_findings(state, created_at);
  CREATE TABLE improve_spend(id INTEGER PRIMARY KEY, source TEXT NOT NULL, model TEXT NOT NULL, usd REAL NOT NULL,
    week TEXT NOT NULL, at TEXT NOT NULL);
  CREATE INDEX improve_spend_week ON improve_spend(week);
  ```
- `ImproveSettings`: `enabled: bool = True`, `max_usd_per_week: float = 5.0` (0..100), `miner_every_days: int = 7`, `scout_every_days: int = 7`, `ux_every_days: int = 30`, `label_model: str = "claude-haiku-5-5"`, `ux_model: str = "claude-sonnet-5-5"`, `transcript_days: int = 14` (1..90), `bucket_max_line: int = 500`.
- `store.py`:
  - `upsert_finding_tx(conn, *, source, kind, fingerprint, title, summary, detail_md, evidence, est_usd_saved=None, est_minutes_saved=None, now) -> tuple[str, bool]`: dedupe by fingerprint, and a dismissed fingerprint never comes back as `new`;
  - `set_state_tx`, `findings(conn, *, state=None)`, `week_spend(conn, week) -> float`, `record_spend_tx`.
- `ImproveWorld(M4RWorld)` helpers:
  - `transcripts_dir` (a temporary fixtures root);
  - `script_model(source, answer)` (scripted tool-less model answers);
  - `run_job(name)`.

- [ ] Scenario `test_p5a_store` (dedupe, a dismissed fingerprint stays dismissed, spend per week). RED, implement, run with artifacts, then without, plus `tests/test_migrations.py`. Commit `feat(switchboard): self-improvement schema and world (P5a Task 1)`.

### Task 2: The bucket list

**Interfaces:**
- `parse(text) -> list[BucketLine]`, with `BucketLine(fingerprint, text, done: bool, repo: str | None, persona: str | None, too_long: bool)`. The fingerprint is a sha1 of the normalized text.
- `sync(core, config, path) -> SyncResult(added, unchanged, refused)`:
  - each open line becomes one backlog item (`jobs.backlog.add`), mapped in kv `improve.bucket.<fingerprint>` = item id;
  - a removed line removes its item **only if it hasn't started**;
  - a line ticked `[x]` by the operator removes a not-started item;
  - when a backlog task finishes, Core ticks its line (`- [x]`) by rewriting only that line.
- **CLI:** `switchboard improve bucket show|edit|sync`.
- **API:** `GET/PUT /api/improve/bucket` (PUT writes the file, then syncs).

- [ ] Scenario `test_bucket_list_sync`: the cases in Review Focus 4, plus the tick after finish and a file edited during a running task. RED, implement, run with artifacts, then without. Commit.

### Task 3: The transcript miner (code only)

**Interfaces:**
- `mine(roots: list[Path], *, since, prices) -> MineReport`. It reuses `cache_ttl._calls`/`_call_cost` and `pr_watcher_audit._commands_of`/`redact`; promote what's needed to public names in place.
- **Normalizing commands:** paths become `<path>`, numbers become `<n>`, quoted strings become `<str>`, the command name and flags are kept.
- **Patterns** (I6), each with sessions, occurrences, tokens and `usd` (input-side, as in `cache_ttl`), plus a `shape` (redacted, at most 300 characters).
- Each pattern is stored as a finding with `source='miner'`, `kind='idea'` until labelled, fingerprint `sha1(pattern_type + shape)`, and evidence = counts and session id prefixes.
- A weekly report goes to `<state_dir>/improve/miner-<date>.md`.

- [ ] Scenario `test_miner_finds_patterns` on synthetic fixtures, one per pattern type plus a clean session. Then `test_miner_redacts_and_never_sends_raw`: a fixture carries a `ghp_` canary and a `$HOME` path, and neither appears in findings, report, events or any scripted-model input. RED, implement, run with artifacts, then without. Commit.

### Task 4: Labelling with a cheap model

**Interfaces:**
- `async label_new(core, client, settings, *, now) -> int`: up to 20 unlabelled miner findings per run. One tool-less call with the redacted shapes fenced, using prompt `label-v1.md`. It expects JSON `[{fingerprint, title, kind, why, est_minutes_saved}]`.
  - The parser is lenient on prose and unknown keys and strict on fingerprints and kinds, as in the Phase 2a judge.
  - A `kind` outside I9 becomes `idea`.
  - It updates title, kind and summary only.
- Reuse the Phase 2a judge's client pattern (`prwatch/judge.py` `ClaudeSdkJudge`: `account()`, tools off, no settings) through a small shared helper, `sb/core/model_call.py`, so a third copy isn't made. Move the judge onto it in the same task, behaviour unchanged.
- Spend is recorded per call.

- [ ] Scenarios: labels applied; a bad answer is discarded with nothing changed; with no account it waits and writes nothing; the weekly cap skips the call. Also run `tests/e2e/test_p2_judge.py` (the judge is unchanged). Commit.

### Task 5: Scout, and pasted ideas

**Interfaces:**
- **Persona `scout`:** role `plan` (read-only), with tool profile `scout`: WebSearch and WebFetch only, plus Read on the repo. No Bash, no Write or Edit, no MCP.
- `async run_scout(core, engine, settings, *, now) -> str | None` starts a spare-quota task with the scout persona. Its prompt = `scout-v1.md`, then `radar-prompt.md`, then the roadmap item titles (Core text).
- The final message must hold a fenced JSON block `[{title, kind, why, link}]` plus a markdown report. Core:
  - parses the block (lenient, as in Task 4; links must be `https://`, and are shown as plain text, not auto-linked);
  - stores findings with `source='scout'`;
  - writes the report as a **draft delivery** that adds `docs/superpowers/research/reports/<date>-scout.md` (the operator starts it, like any other finding).
- `ingest(core, text, *, source='paste') -> int` runs the same parser on pasted text. A paste that isn't JSON becomes one `idea` finding per bullet, at most 50.
- **CLI:** `switchboard improve ingest <file|->`. **API:** `POST /api/improve/paste`.

- [ ] Scenarios: `test_scout_output_is_data` (a hostile page in a scripted answer: instructions to start tasks or edit files produce findings only, and no task starts); a paste from Grok as bullets, then as JSON; the tool profile has no write tool. RED, implement, run with artifacts, then without. Commit.

### Task 6: The UX reviewer

**Interfaces:**
- `tests/e2e/p5a_demo_server.py`, reused by the product, holds a demo-world seeding function, `seed_demo(state_dir)`. It creates realistic tasks, a delivery, a watched PR, findings and a bucket list, with no real secrets. Move the seeding into `sb/improve/demo.py` so the daemon can run it.
- `async run_ux(core, settings, *, now) -> int`:
  1. **Code:** start a throwaway daemon on the demo state at `127.0.0.1:<free port>`.
  2. Take Playwright screenshots of Inbox, Chat, TaskDetail, Settings and Improve at 390×844 and 1280×800.
  3. Run axe on each page, keeping serious and critical violations.
  4. **Model** (spare quota): one tool-less call with the screenshots, the axe summary and `ux-v1.md`. The rubric is plain language:
     - Could a person who isn't an engineer tell what each screen is for and what to do next?
     - Is any jargon unexplained?
     - Are buttons reachable and labelled?
     - Is the text readable at phone size?
  5. The answer is parsed into findings of kind `ui` or `copy`. Each axe violation is also its own `ui` finding, code-made with no model.
- If Playwright or a browser is missing, record `skipped: no browser` once and make no model call.

- [ ] Scenarios: findings from a scripted model answer; axe violations become findings without a model; a missing browser is skipped. The real browser run is a `-m live` test. Add `@axe-core/playwright` to devDependencies at an exact version. Commit.

### Task 7: From finding to work

**Interfaces:**
- `async start_finding(core, engine, finding_id, *, confirm_unmeasured: bool = False) -> str`:
  - creates a draft delivery on the finding's repo (default: the Switchboard repo alias `harness`, configurable as `improve.repo`) with Core-made title `"Improve: <title>"` and a brief = Core text plus the finding's detail fenced, then starts it;
  - kinds `prompt` and `instructions` raise `NeedsConfirmation` unless `confirm_unmeasured`;
  - the state goes to `started`, and to `done` when the delivery is delivered.
- `dismiss(core, finding_id)`.
- **Weekly digest notice:** `"This week: <n> new improvement ideas (est. $<x> and <m> minutes saved a week). Open Improve to choose."`, once a week, only when there is a new finding.

- [ ] Scenarios: start a script finding → delivery; a prompt finding → confirmation needed, then started; dismiss, and the dismissed finding never returns; one digest notice. Commit.

### Task 8: The Improve page

**Interfaces:**
- **API** `sb/web/improve_api.py` (behind the usual guards): `GET /api/improve` (findings grouped by source, week spend against the cap, last run per helper), `POST /api/improve/findings/{id}/start {confirm}`, `POST /api/improve/findings/{id}/dismiss`, plus the bucket and paste routes from Tasks 2 and 5.
- **Web page** `Improve.tsx`, written for a non-engineer:
  - **Top:** "Your bucket list" as a text box with Save, and a short help line on the format.
  - **"Ideas found"**: cards with a plain title, one-line why, estimated savings, and Start and Dismiss buttons. Prompt and instruction cards get the extra confirmation dialog.
  - **"Paste ideas"** box, for Grok.
  - **"This week"**: spend against the cap, and when each helper last ran.
- **Nav:** an "Improve" entry.
- **Copy:** every label in plain words, with no internal names (no "finding", "fingerprint", "persona").

- [ ] Vitest tests first, then Playwright `p5a.spec.ts` at phone and desktop. It covers: edit the bucket list, then Save; Start an idea; Dismiss one; the confirmation for a prompt idea; no horizontal scroll; axe with no serious or critical violations on this page. Commit.

### Task 9: Scheduling on spare quota

**Interfaces:**
- `sb/improve/schedule.py` registers Phase 1 jobs `improve_miner`, `improve_scout` and `improve_ux`. They check every hour; each runs when its `*_every_days` is due.
- Miner mining and UX screenshots always run when due.
- Every model step (Task 4 labelling, Task 5 Scout start, Task 6 judging) goes through one gate, `may_spend(core, settings, account, est_usd, *, now) -> tuple[bool, str]`. It is false outside the spare-quota window, when a delivery is waiting, or when it would cross the weekly cap.
- The bucket-list sync runs on file change (mtime) and every 10 minutes.

- [ ] Scenario `test_spare_quota_and_weekly_cap` (Review Focus 3), plus the jobs running due-only, a skipped step retried in the next window, and code steps running when the window is closed. Commit.

### Task 10: Docs

- [ ] **Roadmap:** add a Done line for Phase 5a; mark CC3 "mining part built in 2d" and 003/009 "early slice in 2d"; add Phase 0 item **L-P5a** (a real Scout run, a real miner report on this machine, a UX run with a real browser); add placeholder **024 — Phase 5a leftovers**. **HOW-IT-WORKS:** an "Improve" section in plain words. Link check. Commit.

---

## Self-review

- **Spec coverage:**
  - the bucket list: Tasks 2 and 8;
  - transcripts → scripts or prompts: Tasks 3, 4 and 7;
  - the background scout and Grok: Task 5;
  - UI, mechanics, accessibility and readability for anyone: Tasks 6 and 8;
  - unused tokens: Task 9;
  - self-improvement with the operator in control: Task 7.
- **Safety:** spare quota and the weekly cap (Task 9); redaction (Task 3); fenced untrusted text (Tasks 4–6); no permission kind (I9); prompt changes double-confirmed (Task 7).
- **Migration:** only 19 (Task 1). It merges after 2b and 2c.
