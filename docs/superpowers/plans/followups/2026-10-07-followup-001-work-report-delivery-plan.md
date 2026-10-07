<!-- Draft written by a Switchboard platform run on 2026-10-07 (delivery t_0c449997185d, approved plan) and recovered from its workspace or run log. Not reviewed: check it against main before building. -->

# Plan: docs PR with the spec and plan for follow-up 001 (work report and digest)

**Summary (phone):**
1. Docs only: one design spec and one 12-task implementation plan for what is left of 001 (a per-delivery work report and a digest).
2. Mark 001 as "planned, not built" in its follow-up file and in the follow-ups index.
3. No product code, tests, config or ledger changes. One commit, one new PR.

---

## 1. What changes and why

The operator's workflow (19:04–19:05): after a brainstorm, write a spec. Then write a plan with
superpowers writing-plans. Commit both as one new PR. Once that PR is approved or merged, the
unbuilt specs and plans get queued for building. This PR is step 3 of that workflow for follow-up 001.

**The source is lost.** The 001 Planner run (`r_99c922032f62`) wrote
`.switchboard/001-work-report-design.md` in its worktree. That worktree is gone, and the
orchestrator confirmed it has neither the file nor the run's final message. So the Builder
**re-derives the design** and makes it match the orchestrator's summary on every point:

- What is left of 001: a **per-delivery work report** and a **digest**. The report is a completion
  breakdown with links, plus why anything was slow or blocked.
- **The M4R stall detector stays as it is.** The report only reads what M4R records.
- A **new read-only package, `sb/report/`**, builds each report **on demand** from rows
  Switchboard already records.
- **Nothing is stored separately and there is no backfill**, so the report also works for
  past deliveries.
- **The only schema change is one new index.**
- **The plan has 12 tasks.**
- **The spec lists its assumptions and open questions.**

Files (two new, two edited):

| file | kind |
|---|---|
| `docs/superpowers/specs/2026-10-07-switchboard-work-report-design.md` | new: the 001 design |
| `docs/superpowers/plans/2026-10-07-switchboard-work-report.md` | new: the 001 implementation plan (12 tasks) |
| `docs/superpowers/followups/001-work-report.md` | edit: the Status line, plus one line linking the spec and plan |
| `docs/superpowers/followups/README.md` | edit: the status cell of index row 001 |

**Nothing else changes.** These stay untouched: everything under `switchboard/`, `ledger.md`,
`plans/README.md` (several parallel docs PRs edit its one long Switchboard line, so leaving it
alone avoids conflicts), every other follow-up, and `plans/followups/` (the recovered drafts;
001 has none there).

## 2. Conventions to follow (read these first)

- **Spec shape:** the shape of `specs/2026-10-05-switchboard-m4r-stall-recovery-design.md`, at roughly 300–450 lines
  (not M4R's 1,000):
  - The title is `# Switchboard W1: work report and digest (design)`.
  - A `Status:` paragraph says: "design, written 2026-10-07 off `main` at `f3b392d`; re-derived because the Planner
    run's design file was lost; not built". It links the plan.
  - `Inputs:` (follow-up 001, the M4R spec §11 data model and its non-goal that hands the digest
    to 001, the code on `main`) and `Paths:` (`sb/` = `switchboard/src/switchboard/`).
  - Then come Goals, Non-goals, "What exists today" (a table with `sb/` path and function evidence),
    the design sections, "Decisions made unattended — review" (numbered, each with its
    alternatives), Risks, and a final **"Assumptions and open questions"** section, which the brief requires.
- **Plan shape:** the shape of `plans/2026-10-05-switchboard-m4r-stall-recovery.md`, at roughly 500–900 lines:
  - The "For agentic workers" header, word for word in the M4R style.
  - **Estimate (written 2026-10-07, before any work; never edited afterwards)**, a table with
    tasks, waves, wall-clock, basis, what is not in the estimate, and weight.
  - Goal, Architecture, Tech Stack, Spec link, and "Code on disk this plan was written against"
    (`main` at `f3b392d`) with the named functions, then the line "If a name moved, the code wins".
  - Global Constraints, Review Focus, File Structure, Task index, Dependency graph and waves,
    Shared files (fences `# W1 Task <n>` … `# end W1 Task <n>`, per AGENTS.md).
  - The tasks, with checkbox steps. Each task writes its failing E2E scenario or test first,
    then the code (AGENTS.md). Give a short code sketch only where a name or contract must be
    pinned, never full implementations.
  - Commands run from `switchboard/`: `uv run pytest -q`, `uv run ruff check .`. Frontend:
    `cd web-ui && pnpm test && pnpm build` (web-ui uses pnpm since PR #36).
- **Working name `W1`** (work report, follow-up 001). Use it in fences, test prefixes
  (`test_w1_*.py`), the world (`tests/e2e/w1_harness.py`) and artifacts
  (`tests/e2e/artifacts/w1_*.e2e.json`). The spec says the name is provisional until the operator
  places 001 in the roadmap. This matches the sibling docs PRs (Q7 for 007, E8 for 008).
- **Prose:** plain, short sentences, written for the operator. Name code by `sb/…` path and
  function. Match the existing docs.

## 3. Content of the spec

### 3.1 Goals (from follow-up 001, "What done looks like")

1. **One report per delivery**, built on demand, readable on a phone in under a minute, with five
   sections: **Completed, Slow, Blocked, Issues and feedback, Delivery**.
2. **One digest per period**: every delivery that changed in the window, with the blocked ones
   listed first.
3. **Causes come only from what Core recorded**, never from an agent's own story.
4. **Read-only:** building a report writes nothing (no rows, no events). Nothing is stored
   separately and nothing is backfilled, so deliveries from before W1 get a report too, with
   honest gaps ("not recorded").

### 3.2 Non-goals (say why for each)

- Changing the M4R stall detector, its notices or its tables. The report only reads `stalls`,
  `run_usage`, `task_budgets`, `hook_runs` and the `run.stalled` / `stall.*` / `budget.*` /
  `hook.ran` events.
- A stored report, a report table or a backfill job.
- An automatic push digest on a timer or on "when I come back". v1 is on demand; the push is an
  open question.
- The controller's own build process (subagent waves). v1 covers Switchboard deliveries only,
  and the spec lists this as an open question.
- Filing bug reports anywhere. The pre-filled text is shown to copy; filing it through
  follow-up 010 (GitHub Issues) is a later step.
- Manual tasks (`tasks.workflow = 'manual'`, no `workflows` row) as full reports. The digest
  counts them in one line.

### 3.3 "What exists today" table (each fact with its evidence; the Builder checks each one with `grep`)

| fact | where |
|---|---|
| A delivery is a `workflows` row (one per task), with ordered `workflow_steps` (kind, purpose, state, `created_at`/`started_at`/`finished_at`) | `sb/core/migrations.py` migration 4; `sb/workflow/records.py` `WORKFLOW_STATUSES`, `TERMINAL`, `STEP_KINDS`, `PURPOSES` (incl. `restart`), `steps_of`, `load_view` |
| Every step transition and workflow change bumps `workflows.updated_at` | `sb/workflow/transitions.py` `_touch` and its callers (`cas_step_tx`, `set_status_tx`, …) |
| Candidates carry base/head SHA, files changed, insertions and deletions; validations and receipts carry per-check status, exit code, duration, timeout and `infra_error` | migration 4 (`candidates`, `validations`, `validation_receipts`); `sb/workflow/validation.py` (`validation.finished`, status `infra_error`) |
| Review verdicts carry correction packets and notes (counts) and a `summary_plain` that the agent writes | migration 4 `verdicts`; `records.verdicts_of`, `accepted_verdict` |
| The PR receipt lives in the `workflow.delivered` event (url, number, head_sha, draft, not_approved) and in `publication_ops` | `sb/workflow/transitions.py` `deliver_tx`; `records.ops_of` |
| Questions: workflow questions (one pending per workflow) and run questions | migration 4 `workflow_questions`; store `questions`; `records.pending_question` |
| Time in each state comes from `step.state` events (from/to); correction cycles from `workflow.cycle`; account switches from `run.account_switched`; rate limits from `run.runtime.rate_limit` | `sb/workflow/transitions.py`; `sb/core/service.py`; `sb/core/stalls.py` `RATE_LIMIT_EVENT` |
| M4R records stalls with a cause and the one action that unblocks it; usage, budgets and hook runs | migration 9; `sb/core/stalls.py` `CAUSES`, `_UNBLOCK`; `sb/core/usage.py` `budget`, `top_runs`; `sb/web/health_api.py` `task_health` |
| Events are indexed by subject, not by time; `workflows` is indexed by status, not by time | `store.SCHEMA` `events_subject`; migration 4 `workflows_status` |
| Operator-facing text must use Switchboard's titles for untrusted sources | `sb/core/models.py` `agent_title`; `sb/core/snapshot.py` `shown_title`, `non_user_titles` (M4L ruling D2) |
| Telegram today: `/status`, `/inbox`, `/stop`, `/grants`; on delivery, one "PR opened" notice row | `sb/channels/telegram.py` `_command`; `sb/workflow/publication.py` (the `notice=` passed to `deliver_tx`) |
| The task page already has the M4R Health card | `web-ui/src/components/TaskHealthCard.tsx`; `GET /api/tasks/{id}/health` |
| The latest migration is 11 (yolo grants), so W1 takes 12 | `sb/core/migrations.py` |

### 3.4 Design sections

1. **The picture.** `sb/report/` sits beside `sb/core`. It imports `records`, `stalls`, `usage` and
   `caps` read helpers and never `core.tx()`. All reads for one report share one snapshot
   (`BEGIN DEFERRED`, as `records.load_view` does). Inputs: `core`, a `task_id` or a window, and
   `now` (injected). Output: frozen dataclasses. Renderers turn them into Telegram text, markdown
   and JSON.
2. **Timeline** (`report/timeline.py`). For each step, it builds spans by state from the step row and
   its `step.state` events. Phases: plan (plan, plan_gate), build (build, freeze), validate,
   review, corrections (any step whose purpose is correction, fixup, revision, rebuild, retry or
   restart), publish. It adds operator wait from `workflow.status` → `waiting_operator`. Wall time is
   split by phase **and** by "working / waiting for capacity / waiting for the operator".
3. **Completed** (`report/completed.py`):
   - the PR link and state (`workflow.delivered`, `publication_ops`);
   - the commit range as a compare link from the candidate's base and head SHAs, with files and
     insertions/deletions (the commit count is an open question: it isn't a recorded row);
   - checks: passed, failed, required and advisory counts, and duration from receipts (Core-measured);
   - review verdicts with their findings counts (`packets_json`, `notes_json` lengths);
   - artifacts: links to the accepted plan, the review outputs and the validation evidence digest;
   - wall time by phase;
   - tokens and cost from `usage.budget`, with "incomplete" when `cost_complete` is 0.
4. **Slow** (`report/slow.py`).
   - **Usual time:** the median duration of the same phase across the last N (20) delivered
     workflows. These come from `workflows` by `updated_at`, which is why the index exists.
   - A phase is **slow** when it took more than 2× its median *and* at least 15 minutes more,
     with at least 5 samples. Without a baseline, only cause-backed rows show.
   - **Each slow row names its recorded cause:**

     | cause | recorded as |
     |---|---|
     | waiting for capacity | `waiting_capacity` spans, with the account and its reset |
     | usage limit | `run.runtime.rate_limit` rejected, or stall cause `usage_limit` |
     | account switch | `run.account_switched` |
     | retries | steps with purpose `retry` |
     | restart after a stall | purpose `restart`, from the `stalls` row |
     | correction cycles | `workflow.cycle`: the count and which verdict asked |
     | validation infrastructure error | `validation.finished` with status `infra_error` |
     | agent idle | stall causes `silent` / `no_progress` |

   - "What the review asked for" is the agent-written verdict summary. The **dashboard** shows it
     as text; **Telegram** never shows it and shows the findings count instead.
5. **Blocked** (`report/blocked.py`). Covers pending workflow and run questions (including M4R cap
   and stall questions). Each row shows the question kind, since when, what it blocks (the step
   and phase) and the one action: a link to the question card (`channels/render.question_link`,
   `<base_url>/q/<id>`, the same link Telegram uses). For a stall question, it also shows the recommended action from
   `stalls.recommended`.
6. **Issues and feedback** (`report/issues.py`):
   - failed steps (with their error) and their outcome;
   - stalls (cause, outcome, restarted or asked);
   - failed or uncertain publication ops;
   - fatal hook failures and refused hooks;
   - `workflow.close_failed`;
   - `run.policy_refused`.
   Each issue gets a **pre-filled bug-report text** built only from Core values. It is shown to
   copy, not filed.
7. **Digest** (`report/digest.py`).
   - **Window:** `since` defaults to 24 h before `now`, and `/digest 12` or `--since` overrides it.
   - **Selection:** every open workflow (`workflows_status`) plus every workflow with
     `updated_at >= since` (the new index).
   - **Order:** blocked first, then slow, then completed.
   - **Totals:** delivered, open, cancelled, stalls, operator waits, tokens and cost.
   - Manual tasks appear as one count line.
8. **Delivery surfaces:**
   - **Telegram:**
     - `/report <task id>` gives the short summary (about 6 lines) and a dashboard link;
     - `/digest [hours]`;
     - the existing "PR opened" notice gains one summary line (wall time, cycles, the number of
       slow and blocked items) plus the report link. It is a fenced edit of the `notice=` text in
       `sb/workflow/publication.py`. Nothing new is stored, because that notice row already
       exists.
     - Telegram text holds Core values only: `agent_title`, step labels, counts, durations,
       aliases and links.
   - **Dashboard:** a Report card on the task page next to the Health card, and a Digest page
     (`/digest`).
   - **API:** `GET /api/tasks/{id}/report` and `GET /api/digest?since=`, behind the `/api` guards
     and in `openapi.json`.
   - **CLI:** `switchboard report <task> [--json|--md]` and `switchboard digest [--since]`.
     The markdown form is what goes into an execution record when a milestone ends.
9. **Data: migration 12, one index.** `CREATE INDEX workflows_updated ON workflows(updated_at)`.
   It serves the digest window and the slow baseline. Nothing else in the schema changes. The spec
   explains why the other readers are already covered: `events_subject`, `one_workflow_per_task`,
   `workflow_step_seq`, `candidate_seq`, `verdicts_candidate`, `stalls_task`, `run_usage_task`,
   `hook_runs_task`. It also notes `publication_ops` and answered `workflow_questions` have no
   `workflow_id` index. Those stay small per delivery and are read once per report, so v1
   doesn't index them; this is recorded as an assumption.
10. **Read-only guarantee.** Report and digest code never calls `core.tx()`, `_event` or
    `record_message`. E2E scenarios compare `conn.total_changes` and per-table row counts
    before and after building reports. The one write W1 adds is the existing notice row's
    longer text.
11. **E2E scenarios (written first)**, in the world `tests/e2e/w1_harness.py` (built on
    `M4RWorld` in `m4r_harness.py`), each with a committed `w1_*.e2e.json` artifact:
    1. A clean delivery: Completed holds the PR, the range link, check counts, verdict counts
       and wall time by phase; Slow and Blocked are empty.
    2. A slow delivery: a capacity wait on a cooling account, a usage-limit stall, an account
       switch, one correction cycle and a validation `infra_error` retry. Each appears with its
       recorded cause.
    3. Blocked: a pending plan-approval question and a cap question. Each appears with since
       when, what it blocks and the card link, and `/digest` lists them first.
    4. Issues: a failed non-fatal hook, a stall restart and an uncertain publication op. Each
       appears in Issues with pre-filled text that holds no agent text.
    5. The digest across a window: three deliveries, one outside the window. The window
       selects the right two plus the open one, and nothing is written.
    6. A past delivery: a schema-11 database with M4-era rows (no M4R rows) migrates to 12. The
       report renders with "not recorded" gaps, with no errors and no backfill.
    7. Untrusted text: a Linear task and an agent-written verdict summary. Telegram shows
       `Linear issue ENG-1` and never the summary; the JSON marks agent-written fields.
    8. Telegram: the "PR opened" notice carries the summary line, and `/report` and `/digest`
       reply.

    Plus one Playwright flow (`web-ui/e2e/w1.spec.ts`) at a phone viewport: the Report card and
    the Digest page.
12. **Decisions made unattended — review** (each with its alternatives):
    - D1: on demand, never stored (alternative: a materialised report table);
    - D2: one index on `workflows(updated_at)` (alternatives: `events(at)`, or no index);
    - D3: the slow rule (2× median, +15 min, ≥5 samples, last 20 deliveries);
    - D4: the digest is on demand with a 24 h default;
    - D5: the Telegram summary is appended to the existing "PR opened" notice (alternative: a
      second message);
    - D6: deliveries only;
    - D7: bug text is shown to copy, not filed;
    - D8: the working name W1.
13. **Risks:**
    - Report latency on a large database. The bound is one snapshot of per-delivery indexed
      reads, plus a digest capped at 50 deliveries with "and N more".
    - Agent text leaking to Telegram. Mitigated by the renderer whitelist and scenario 7.
    - Slow-rule noise with few samples.
    - Old rows missing fields (scenario 6).
    - Drift of the cited names before the build: the code wins.
14. **Assumptions and open questions** (the last section). At least these:
    - The original Planner design was lost, so this is a re-derivation. The operator should
      check it against what they remember of the brainstorm.
    - Digest timing: on demand (assumed), a fixed hour, or "when I come back" (the first message
      after N hours of silence). From follow-up 001.
    - Should the digest also cover the controller's build process? Assumed no. From follow-up 001.
    - The slow rule's thresholds and baseline window.
    - Commit count: it needs a read-only `git rev-list` or a new column. v1 shows only the range
      link.
    - Test counts: receipts count checks (commands), not individual tests. Is parsing the test
      output wanted?
    - The Telegram summary: appended to "PR opened" (assumed), or a separate message. Should a
      cancelled delivery also send a summary?
    - Pre-filled bug reports: copy only (assumed), or filed through 010 later.
    - Manual tasks in the digest: one count line (assumed).
    - No index on `publication_ops(workflow_id)` (assumed fine at current volumes).
    - The milestone name and its place in the follow-ups "Order".

## 4. Content of the plan (12 tasks)

**Estimate block:**
- 12 tasks in 6 waves (0–5).
- Basis: the ledger's M5 rate (about 13 min and 11M tokens per task, well-planned) plus a final
  review and fix round of about 1.5–2 h (ledger "Rates", lessons 3 and 6). That gives about
  **3.5–4.5 h** wall-clock.
- Not in the estimate: a live check with the operator's real Telegram, stalls, and waiting for an
  operator answer on the open questions.
- Weight: 12 of about 217 project tasks (about 205 plus these 12), roughly 5.5%.
- Show the arithmetic the way M4R does.

**Global Constraints:**
- Never delete anything.
- Migration 12 is additive; if another migration lands first, take the next free number and
  record it.
- `sb/report/` never writes: no `core.tx()`, no `_event`, no `record_message`.
- Causes only from Core-recorded rows.
- No agent text in Telegram.
- E2E first, with artifacts rewritten only with `SWITCHBOARD_UPDATE_ARTIFACTS=1`.
- Fenced shared-file edits.
- The commit trailer.

**Shared files to fence** (`# W1 Task <n>`):
- `sb/core/migrations.py` (T1);
- `sb/cli.py` (T9);
- `sb/web/api.py` or the app router registration, plus `sb/web/models.py` (T9);
- `sb/channels/telegram.py` with its `HELP` (T10);
- `sb/workflow/publication.py`, the notice text (T10);
- `web-ui/src/pages/TaskDetail.tsx` and `web-ui/src/App.tsx` (T11);
- `web-ui/openapi.json`, regenerated with `switchboard openapi` (T9).

**Tasks** (each begins with its failing test or scenario):

| # | task | wave | depends on |
|---|---|---|---|
| T1 | Migration 12 (`workflows_updated`) and its test `test_migration_12.py`; the `sb/report/` package skeleton with the frozen models (`DeliveryReport`, `Completed`, `SlowItem`, `BlockedItem`, `Issue`, `Digest`); the `tests/e2e/w1_harness.py` world with scenario builders, built on `M4RWorld` | 0 | — |
| T2 | E2E scenarios 1–7 as failing tests (`test_w1_report.py`, `test_w1_digest.py`, `test_w1_past.py`, `test_w1_untrusted.py`), artifacts not yet committed | 1 | T1 |
| T3 | `report/timeline.py`: step spans from step rows and `step.state` events, phases, capacity and operator waits | 1 | T1 |
| T4 | `report/completed.py`: PR, range link, checks from receipts, verdict counts, artifacts, usage | 2 | T3 |
| T5 | `report/slow.py`: the baseline over the last 20 delivered workflows (uses the index) and the cause table | 2 | T3 |
| T6 | `report/blocked.py` and `report/issues.py`, with the pre-filled bug text (Core values only) | 1 | T1 |
| T7 | `report/build.py` (`delivery_report(core, task_id, now)`) and `report/digest.py` (`digest(core, since, now)`): one read snapshot each, read-only assertions; scenarios 1–7 go green and their artifacts are committed | 3 | T4, T5, T6 |
| T8 | `report/render.py`: Telegram short text (a whitelist of Core values, `agent_title`), markdown, JSON | 1 | T1 |
| T9 | CLI `switchboard report` and `switchboard digest` (`report_cli.py`), API `GET /api/tasks/{id}/report` and `GET /api/digest`, pydantic models, regenerated `openapi.json`, `test_openapi` | 4 | T7, T8 |
| T10 | Telegram `/report` and `/digest`, `HELP`, and the summary line on the "PR opened" notice; scenario 8 | 4 | T7, T8 |
| T11 | Dashboard: a `ReportCard` next to `TaskHealthCard`, a `Digest` page and route, vitest, and Playwright `w1.spec.ts` at a phone viewport (`playwright.w1.config.ts`) | 5 | T9 |
| T12 | Docs: the README section (report, digest, commands), the 001 status set to shipped and its index row, `test_docs_w1.py`, the W1 execution record and the ledger row | 5 | T9, T10 |

**Review Focus:**
- Writes from the report path.
- Agent text reaching Telegram.
- A slow cause that isn't backed by a row.
- Time arithmetic across restarts and capacity waits.
- Old databases without M4R rows.

## 5. Follow-up and index edits

- In `followups/001-work-report.md`, replace the Status line (line 3) with:
  `**Status:** planned (spec and plan written 2026-10-07; not built, no milestone yet). Its stall half shipped in M4R (see [006](006-stall-recovery-m4r.md)).`
  Below the `**Added:**` line, add:
  `**Spec:** [work report design](../specs/2026-10-07-switchboard-work-report-design.md) · **Plan:** [12 tasks](../plans/2026-10-07-switchboard-work-report.md)`.
  Keep the rest of the file. The phrase "stall half" must stay in the file, because
  `tests/test_docs_m4r.py::test_followup_006_is_shipped_and_001_notes_its_stall_half` asserts it.
- In `followups/README.md`, set row 001's status cell to:
  `planned ([spec](../specs/2026-10-07-switchboard-work-report-design.md) + [plan](../plans/2026-10-07-switchboard-work-report.md), not built; stall half shipped in M4R)`.
  The index must not contain `planned (M4R)` (the same test). Leave the status vocabulary and the
  "Order" section alone.

## 6. Order of work

1. Read the inputs:
   - follow-up 001 and 006;
   - the M4R spec (non-goals, §11, §12) and the M4R plan, as templates;
   - the code named in §3.3. Check every name with `grep -n` on `main` at `f3b392d`.
2. Write the spec.
3. Write the plan with superpowers:writing-plans (the skill is available to the Builder), in
   the M4R plan format.
4. Edit the follow-up file and the index.
5. Verify (§7).
6. Create the branch `switchboard-followup-001-docs` from `main`.
7. Make one commit, `docs(switchboard): spec and plan for follow-up 001 (work report and digest)`,
   ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
8. Open one PR with the same title. The PR body:
   - says this is docs only, and that the design was re-derived because the Planner's file was lost;
   - lists the spec's open questions;
   - ends with `🤖 Generated with [Claude Code](https://claude.com/claude-code)`.

## 7. Tests and verification

This PR is docs only, so it adds no tests and no E2E. AGENTS.md's E2E-first rule applies to the
**plan's contents** (§4), not to this PR. Before opening the PR, check:

- `git diff --name-only origin/main` lists exactly the 4 files in §1.
- Every relative link in the 4 changed files resolves. Run a loop over the `](…)` targets with
  `test -e`, resolved from each file's folder; it must print nothing.
- Every `sb/…` path and `web-ui/…` path named in the spec and plan exists today, except the files
  the plan creates. Spot-check the functions with `grep -n`:
  - `_touch`, `deliver_tx`, `load_view`, `steps_of`, `verdicts_of`, `ops_of`, `pending_question`;
  - `agent_title`, `shown_title`, `task_health`, `budget`, `top_runs`;
  - `CAUSES`, `RATE_LIMIT_EVENT`, `_command`.
- Migration 12 is still the next free number in `sb/core/migrations.py`.
- From `switchboard/`, `uv run pytest -q tests/test_docs_m4r.py` and `uv run ruff check .` both
  pass. This is a sanity check that the follow-up edits still satisfy the existing docs test.
- The spec has "What exists today", "Decisions made unattended — review" and a final
  "Assumptions and open questions" section. The plan has the Estimate block dated 2026-10-07,
  exactly 12 tasks (`### Task 1` … `### Task 12`), a waves section, shared-file fences, and the E2E
  scenarios task before the code tasks it covers.

## 8. Risks

- **The original design is lost.** The re-derived one may differ from what the run proposed:
  the exact index, the task split and the surfaces. Mitigation: match the orchestrator's summary
  point by point, cite code evidence, and put every unconfirmed choice under open questions in
  the spec.
- **The "one index" claim must hold.** If the Builder finds a reader that needs a second index,
  it records that as an assumption or open question. It doesn't add a second index to the
  design silently.
- **Docs test coupling.** `test_docs_m4r.py` asserts "stall half" in 001 and forbids
  `planned (M4R)` in the index. The edits in §5 keep both.
- **Conflicts with parallel docs PRs.** The 007+008, 003+015, 009, 010 and 016 PRs also edit
  `followups/README.md`, in other rows. Row 001 is first and touches no other line, so a rebase
  stays mechanical. `plans/README.md` is deliberately left alone.
- **Status vocabulary.** `planned` normally means "in a milestone", so the parenthetical
  "not built, no milestone yet" makes this explicit, as the 007/008 PR does.
- **Docs drift.** The names cited are from `f3b392d`. The plan carries the "the code wins" rule.
