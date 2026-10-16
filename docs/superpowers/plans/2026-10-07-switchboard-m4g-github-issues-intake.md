# Switchboard M4G (GitHub Issues Intake) Implementation Plan

> **Superseded, never built.** Follow-up 010 shipped as Phase 2b (PR #63) from its own
> [Phase 2b plan](../plans/2026-10-14-switchboard-p2b-github-issues.md) (migration 17). This
> plan is kept for the record of the M4G design; where it and Phase 2b differ, the
> shipped code and the Phase 2b plan win.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Tasks in the same wave run in parallel (one subagent each, separate worktrees off the M4G integration branch). Read "Dependency graph and waves" and "Shared files" before dispatching. Start each task as soon as its own dependencies are merged (ledger lesson 4). Brief each agent slim: the shared context, its own task section and the as-built notes, never the whole plan (ledger lessons 7 and 10).

## Estimate (written 2026-10-07, before any work; never edited afterwards)

| | |
|---|---|
| tasks | **15** |
| waves | **6** (w0–w5). Wave 0 is one foundation task (migration 11, settings, the M4 seams, the public `body.fenced`) that everything else needs. |
| wall-clock | **4.5–6h** from the build branch to the final record. That includes a final review (security and product) plus one fix round (~1.5h), and assumes no stalls. |
| basis (ledger "Rates", and the M4L actual of 16 tasks in ≈ 3h50m; restated 2026-10-08 in review, before any build work, for the test-first order; the band is unchanged) | w0: ~25 min (one medium task: one migration, one settings model, five small seams); w1: ~50 min (4 parallel tasks; the `gh api` client and its fake are the largest; T5 writes its closing-word E2E on M4's World first); w2: ~55 min (the M4G World, the app wiring and the discovery passes, the biggest task of the milestone; doctor beside it); w3: ~50 min (admission with its race scenarios; poll resilience); w4: ~1h (the identity refresh, the outbox core with its reconcile scenarios, the orchestrator tool); w5: ~1h (the outbox in the daemon and the dashboard with its browser flow in parallel, then docs); final review and one fix round: ~1.5h (M4L needed 65 min for 24 items; budget a little more because the closing-word refusal touches every delivery). The sum is ~6.5h; starting tasks on their own dependencies (lesson 4) and slim briefs (lesson 10) take it into the band. |
| not in the estimate | the live checklist on a scratch repo (spec §13), which needs the operator; stalls from usage limits (~2–3h per overnight run when one happens) |
| weight | 15 tasks out of ~220 project tasks (≈ 7%) |

**Goal:** GitHub issues the operator labels and assigns to themselves (or pastes) in a repo with `github_issues: true` become M4 `deliver` tasks with a brief fenced as untrusted data. Label provenance decides auto-start; anyone else's label needs the operator's Start. Write-back is three exactly-once comments through a journaled outbox, the PR body's Switchboard-written `Closes #N` closes the issue on merge, and no agent text (PR body, commit message, comment) can close any other issue. The gh token stays on the host; no new secret.

**Architecture:**
- A new package `sb/github_issues/` that mirrors `sb/linear/`:
  - `models.py`: `GhIssue`, `GhComment`, `GhLabelEvent`, `RepoMeta`, the error classes;
  - `api.py`: `IssuesApi`, every `gh api` call and the error classification;
  - `brief.py`: pure capture, provenance, hidden-content removal, change parts, ref parsing;
  - `records.py`: `gh_issues` row reads and writes inside `core.tx()`;
  - `source.py`: `GitHubIssuesSource` (the `IntakeSource`; its secrets; `closing_reference` for publication);
  - `writeback.py`: `OpSpec`, `desired_ops`, `marker`, `render_comment`;
  - `outbox.py`: `GhIssueOutbox`, the `gh_issue_ops` journal and reconcile;
  - `intake.py`: `GitHubIssuesIntake`: discovery passes, admission, the identity refresh, the poll status, all under one `poll_lock`.
- `sb/web/github_issues_api.py` and `switchboard github issues status` in `github_cli.py`.
- Migration 11 adds `gh_issues`, `gh_issue_ops` and `tasks.github_issue`.
- M4, M4L, M4S and M5 files get small fenced edits only (`# M4G Task <n>` … `# end M4G Task <n>`).

**Tech Stack:** Python 3.13, asyncio, sqlite3, pydantic v2, FastAPI, the existing `gh` runner (`core/github.py` `Runner`) and `tests/fakes/fake_gh.py`, React/TS/Vite (web-ui), Playwright, pytest. No new dependency.

**Spec:** [`docs/superpowers/specs/2026-10-07-switchboard-m4g-github-issues-intake-design.md`](../specs/2026-10-07-switchboard-m4g-github-issues-intake-design.md). It has the operator intent I1–I5, the unattended decisions G1–G20 and the acceptance criteria AC1–AC10, all listed for review, and six open questions with recommended picks.

**Code on disk this plan was written against:** `main` at `67fa3c9` (v1.0.0; M1–M5 merged). Names used here:
- `workflow/intake.py`: `Brief`, `BriefMessage`, `IntakeSource`, `SOURCES`, `register_source`, `unregister_source`, `admit_delivery`, `start_delivery`, `AdmissionRefused`;
- `core/models.py`: `Task`, `agent_title`, `LINEAR_IDENTIFIER_RE`;
- `workflow/prompting.py`: `BRIEF_LABELS`, `brief_fence`, `FIXUP_KINDS`, `fence`;
- `workflow/body.py`: `BodyInputs`, `neutralise`, `_fenced`, `title`, `render`;
- `workflow/publication.py`: `body_rows`, `linear_identity`, `PublishStep`;
- `workflow/gitops.py`: `FreezeRefusal`, `commit_messages`, `other_linear_refs`;
- `workflow/core_steps.py`: the freeze block with the M4L wave-1 fix (7a) inside `if view.task.linear_id:`;
- `core/github.py`: `GitHubAuth`, `github_auth`, `TOKEN_ENVS`, `Runner`, `run_cmd`;
- `workflow/github_pr.py`: `_gh`, `gh_json_strict`, `gh_login`, `GhUncertain`, `LOGIN_RE`;
- `channels/render.py`: the plan-gate head `🧭 {agent_title(task)} · delivery`;
- `linear/intake.py`, `linear/outbox.py`, `linear/records.py`, `linear/writeback.py`: the patterns to mirror;
- `tests/e2e/m4_harness.py` `World`, `tests/e2e/m4l_harness.py` `LinearWorld`;
- `tests/fakes/fake_gh.py` (`fake_state.json`, `fail`, `forbidden`);
- `tests/test_rule_of_two.py`: `SOURCE_NAMES`, `app_sources`, `test_tracker_tokens_never_reach_a_worker`;
- `core/migrations.py`: `MIGRATIONS`, the latest version 10 (M5).

**The code wins.** If a later merge moved a name, find the named behaviour, keep the intent, and record the mapping in the M4G execution record.

## Global Constraints

- **Never delete anything.** Files, rows, tables, columns, branches, worktrees and settings stay. States only move forward. `body._fenced` stays (T1 adds a public wrapper; existing callers are left alone).
- **Additive migration 11** on the M3a mechanism, "or the next free version when the build starts; the code wins" (drafts for follow-ups 007 and 008 may also want 11). Record the number actually taken in the execution record. `store.SCHEMA` stays frozen.
- **Core is the only SQLite writer.** Each state change and its event share one `core.tx()`, with compare-and-set on the row's state. SQLite stays on the event-loop thread; `gh` runs as a subprocess through `Runner`.
- **The token stays inside gh.** Core never reads `hosts.yml` contents, only an `os.stat` fingerprint for the auth pause. `gh` stderr is never echoed. No error message, event, op row or API answer may contain a token.
- **Exactly one mutation:** `POST repos/{slug}/issues/{n}/comments`. Any other method or path in `IssuesApi` is a `ValueError`.
- **Issue text reaches agents only inside the `brief_github_issue_untrusted` fence.** Telegram and the orchestrator see `agent_title` and `owner/repo#N` only.
- **GitHub never blocks M4.** Nothing in the engine waits on the poller or the outbox.
- **Tests (AGENTS.md):** write the failure modes down first, then the failing tests, then the code. E2E is the main mechanism. **Every behaviour task writes its E2E scenario first, through a real entry point, and runs it to see it fail before any implementation step** ("Test-first map" below says which scenario and entry point each task owns). Unit-level tests only for isolated pure modules (`api` classification, `brief`, `writeback`, the closing-word parser) and the T1 seams, with their failure modes listed before the code. Each E2E scenario writes a deterministic `tests/e2e/artifacts/m4g_*.e2e.json` (ids, node ids and SHAs aliased, no times), rewritten only with `SWITCHBOARD_UPDATE_ARTIFACTS=1`, and is run twice to show it is stable. The clock is injected; no real waiting. The live checklist is opt-in (`-m live`).
- **Shared-file edits are small and fenced** with `# M4G Task <n>` / `# end M4G Task <n>`, only where "Shared files" says.
- **Commands** run from `switchboard/`: `uv run pytest -q`; `uv run ruff check . && uv run ruff format --check .`. Frontend (T14), from `switchboard/web-ui/`: `npm test && npm run build`.
- **Commit trailer** (blank line first): `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **A second delivery, or one admitted without the operator** (T6, T7). Look for:
   - a replayed poll, the cursor overlap, a repeated page, or a Start, poll and manual pick racing, creating a second task;
   - two issues racing for the last slot both admitted (`max_open` counted outside `poll_lock`);
   - a crash between admission and `gh_issues.task_id` not being adopted on the `IntegrityError`;
   - a teammate's label auto-starting;
   - more than 300 label events, or an events error, not failing closed to `needs_confirmation`.
   Expected: one `poll_lock` over every entry point, adoption on `IntegrityError`, fail-closed provenance; scenarios `m4g_intake`.
2. **An issue that discovery never reaches** (T6). Look for: page offsets instead of the keyset; a pass not saved after each page; the cursor moved by an unfinished pass, or past the pass's start; a tie group of 50+ looping or skipped; no sweep. Expected: `m4g_discovery` (201 equal timestamps, a restart between passes, a failed later page).
3. **An issue closed by mistake** (T5, T12). Look for:
   - any closing target in a commit message that the parser misses: a second reference after `,`, `and` or `&`, a long number cut short, a URL form;
   - the own issue hiding another target in the same clause;
   - `Closes` on a not-approved draft, with `close_via_pr: false`, after a transfer, or when the publication-time re-read failed;
   - `Closes` written twice, or not as the first line;
   - the `github_refs` check inside the Linear-only `if`.
   Expected: T5's parser pins and `m4g_closing_words`; `m4g_writeback`.
4. **Duplicate or obsolete comments** (T12, T13). Look for: a POST while a search is incomplete; a search capped at a few pages then a POST; Retry resetting `posts`; a spent budget with a lost answer marked `failed` without a complete search; a new POST for a milestone made obsolete by a cancel or a transfer during an in-flight call; a marker on a foreign comment adopted. Expected: `m4g_writeback`, `m4g_writeback_daemon`.
5. **A stale view of the issue** (T11). Look for: a closed, unlabelled, unassigned or transferred issue noticed only through pickup; a waiting row left in Needs you after its issue closed; Start admitting an issue closed since it was seen. Expected: `m4g_lifecycle`.
6. **Public-repo injection** (T3, T7). Look for: hidden HTML comments (closed and unclosed), fence delimiters inside the issue, a 5 MB body, 500 comments, drive-by comments, a login named `x (you)`. Expected: T3 pins; `m4g_brief`.
7. **GitHub trouble** (T2, T10, T13). Look for: a rate limit not holding the pass, a 5xx storm without backoff, a 401 that never resumes, a 3 MB answer parsed, a token or gh stderr in an error. Expected: T2 pins; `m4g_resilience`, `m4g_writeback_daemon`.

---

## File Structure

**Create (backend, under `switchboard/src/switchboard/`):**
- `github_issues/__init__.py`
- `github_issues/models.py`: `GhIssue`, `GhComment`, `GhLabelEvent`, `RepoMeta`, `Moved`, `GhIssuesError`, `AuthError`, `RateLimited`, `Unavailable`, `Rejected`, `Uncertain`.
- `github_issues/api.py`: `IssuesApi`, `classify`, `parse_include`, `MAX_ANSWER_BYTES`.
- `github_issues/brief.py`: `issue_title`, `parse_issue_ref`, `label_added_by`, `strip_hidden`, `included_comments`, `capture`, `content_parts`, `diff_parts`.
- `github_issues/records.py`: `upsert_tx`, `set_intake_tx`, `record_task_tx`, `mark_detached_tx`, `rows`, `row_for_task`, `tracked_rows`, `waiting_rows`, `open_count`.
- `github_issues/source.py`: `GitHubIssuesSource`.
- `github_issues/writeback.py`: `OpSpec`, `desired_ops`, `marker`, `render_comment`, `MILESTONES`.
- `github_issues/outbox.py`: `GhIssueOutbox`, `OpRow`, `ops_for_task`.
- `github_issues/intake.py`: `GitHubIssuesIntake`, `Pass`, `PollStatus`, `Conflict`.
- `web/github_issues_api.py`: the router.

**Modify (backend, fenced):**
- `core/migrations.py` (T1: version 11);
- `config.py` (T1);
- `core/models.py` (T1: `Task.github_issue`, `GITHUB_ISSUE_LABEL_RE`, `agent_title`);
- `workflow/intake.py` (T1);
- `workflow/prompting.py` (T1: `BRIEF_LABELS`; T5: `FIXUP_KINDS["github_refs"]`);
- `workflow/body.py` (T1: public `fenced`; T5: `BodyInputs.closes`, `render`);
- `workflow/publication.py`, `workflow/gitops.py`, `workflow/core_steps.py` (T5);
- `channels/render.py` (T5: a pin test only; edit only if the head is not already built from `agent_title`);
- `doctor.py`, `github_cli.py` (T8);
- `app.py` (T6: the intake; T12: the outbox; T13: the `on_delivered` kick and the shared pause);
- `orchestrator/tools.py`, `orchestrator/policy.py`, `orchestrator/prompt.py`, `core/snapshot.py` (T9);
- `web/api.py`, `web/models.py`, `web-ui/openapi.json` regenerated (T6, T7, T12, each in its own fence).

**Modify (frontend, `switchboard/web-ui/`):** the Settings `GitHubIssuesCard`, the inbox items, TaskDetail, PlanPage, the NewTask tab, `e2e/m4g.spec.ts`, a Playwright config and `npm run e2e:m4g` (T14).

**Create (tests, `switchboard/tests/`):**
- isolated pins (pure modules and the T1 seams): `test_m4g_migration.py`, `test_m4g_seams.py`, `test_m4g_api.py`, `test_m4g_brief.py`, `test_m4g_writeback.py`, `test_docs_m4g.py`;
- E2E (written first by the task that owns the behaviour): `e2e/test_m4g_seams_flow.py` (T1, on M4's `World`), `e2e/m4g_harness.py`, `e2e/test_m4g_harness_smoke.py`, `e2e/test_m4g_closing_words.py`, `e2e/test_m4g_discovery.py`, `e2e/test_m4g_intake.py`, `e2e/test_m4g_brief.py`, `e2e/test_m4g_doctor.py`, `e2e/test_m4g_orchestrator.py`, `e2e/test_m4g_resilience.py`, `e2e/test_m4g_lifecycle.py`, `e2e/test_m4g_writeback.py`, `e2e/test_m4g_writeback_daemon.py`, `e2e/m4g_server.py`, and the artifacts `e2e/artifacts/m4g_{seams,closing_words,discovery,intake,brief,doctor,orchestrator,resilience,lifecycle,writeback,writeback_daemon,browser}.e2e.json`;
- live: `live/test_m4g_live.py` (opt-in `-m live`).

**Modify (tests, fenced):** `tests/fakes/fake_gh.py` (T2); `tests/test_rule_of_two.py` (T6: `github_issue` in `SOURCE_NAMES` and `app_sources`).

**Docs (T15):** the execution record `docs/superpowers/plans/2026-10-07-switchboard-m4g-github-issues-intake-execution.md`; `switchboard/README.md`; `switchboard/deploy/README.md`; `switchboard/config.example/switchboard.yaml` and `repos.yaml`; the roadmap's M4G "As built"; `docs/superpowers/plans/README.md`; follow-ups 010 (shipped) and 011 (a line saying the GitHub part is done) and the follow-ups index; the ledger's M4G actuals.

## Task index

| task | wave | depends on | files (main) |
|---|---|---|---|
| T1: Migration 11, settings, models, M4 seams, public `body.fenced` | w0 | — | `core/migrations.py`, `config.py`, `core/models.py`, `workflow/intake.py`, `workflow/prompting.py`, `workflow/body.py` |
| T2: The `gh api` client, error classification and the fake | w1 | T1 | `github_issues/models.py`, `github_issues/api.py`, `tests/fakes/fake_gh.py` |
| T3: Brief, provenance and change parts (pure) | w1 | T1 | `github_issues/brief.py` |
| T4: Write-back derivation and comment text (pure) | w1 | T1 | `github_issues/writeback.py` |
| T5: Closing words: the parser, the freeze refusal, the PR body line | w1 | T1 | `workflow/body.py`, `publication.py`, `gitops.py`, `core_steps.py`, `prompting.py`; `tests/e2e/test_m4g_closing_words.py` |
| T6: The M4G World, app wiring and discovery passes | w2 | T2 | `github_issues/records.py`, `source.py`, `intake.py`, `app.py`, `web/github_issues_api.py`, `tests/e2e/m4g_harness.py` |
| T7: Admission: provenance, capacity, Start, manual pick, the brief | w3 | T3, T6 | `github_issues/intake.py`, `records.py`, `web/github_issues_api.py` |
| T8: Doctor and CLI status | w2 | T2 | `doctor.py`, `github_cli.py` |
| T9: Orchestrator tool and snapshot | w4 | T7 | `orchestrator/*`, `core/snapshot.py` |
| T10: Poll resilience: backoff, rate limits, the 401 pause | w3 | T6 | `github_issues/intake.py` |
| T11: Lifecycle: the identity refresh and Start's re-read | w4 | T7, T10 | `github_issues/intake.py`, `records.py` |
| T12: The outbox: journal, complete search, budget, Retry, the closing line | w4 | T4, T5, T7 | `github_issues/outbox.py`, `source.py`, `app.py`, `web/*` |
| T13: The outbox in the daemon: kicks, shared pauses, competing changes | w5 | T11, T12 | `github_issues/outbox.py`, `app.py` |
| T14: Dashboard, with its browser flow first | w5 | T7, T11, T12 | `web-ui/*`, `tests/e2e/m4g_server.py` |
| T15: Docs, config examples, live checklist, execution record | w5 (last) | everything | docs, `tests/live/test_m4g_live.py`, `tests/test_docs_m4g.py` |

## Dependency graph and waves

```text
wave 0   T1                                                  (foundation; lands first)
          │
wave 1   T2   T3   T4   T5                                   (each needs only T1)
          │    │    │    │
wave 2   T6 ◄─ T2          T8 ◄─ T2                          (T6: the M4G World and the real entry points)
          │
wave 3   T7 ◄─ T3 T6       T10 ◄─ T6                         (T7 merges first: both fence intake.py)
          │                 │
wave 4   T9 ◄─ T7    T11 ◄─ T7 T10    T12 ◄─ T4 T5 T7
          │                 │           │
wave 5   T13 ◄─ T11 T12    T14 ◄─ T7 T11 T12,   then T15 ◄─ everything (last)
```

The draft this plan comes from had T4 depending on T5 inside wave 1 (T4 used `body.fenced`, which T5 made public). The rename is now in T1, so **no wave-1 task depends on another wave-1 task** (see "Spec points found inexact"). In review the order changed so that **the world and the real entry points (T6) come before the behaviour they drive**, and every behaviour task writes its own E2E scenario first.

| wave | tasks (parallel) | merge order inside the wave | gate before the next wave |
|---|---|---|---|
| 0 | T1 | — | `uv run pytest -q` green (M4, M4L, M4b, M4S, M4R, M5 E2E included); `m4g_seams` stable over two runs |
| 1 | T2, T3, T4, T5 | any (T5 owns its fenced regions in `body.py` and `prompting.py`, separate from T1's) | full suite green; `m4g_closing_words` stable over two runs; M4, M4L and M5 artifacts unchanged |
| 2 | T6, T8 | any (separate files) | full suite green; `m4g_discovery` and `m4g_doctor` stable over two runs |
| 3 | T7, T10 | T7, then T10 (separate fenced functions in `intake.py` and `m4g_harness.py`) | full suite green; `m4g_intake`, `m4g_brief`, `m4g_resilience` stable |
| 4 | T9, T11, T12 | any (T11 is `intake.py`/`records.py`; T12 is `outbox.py`/`source.py`/`app.py`/`web`; T9 is the orchestrator) | full suite green; `m4g_orchestrator`, `m4g_lifecycle`, `m4g_writeback` stable |
| 5 | T13, T14, then T15 | T13 and T14 any; T15 last | T15's final verification |

Each task's subagent works on its own branch from the merged result of its dependencies and merges back with `git merge --no-ff`. Merge waves on a side branch while the gate runs on the integration branch (lesson 11). A wave review (the closing-word parser, discovery passes and admission races) runs after wave 3 merges, overlapping wave 4. The final review (security: the mutation path, the token, injection; product: notices, comments, banners) runs on wave 5's result.

## Test-first map

Every behaviour task's **Step 1** writes the scenario below and **Step 2** runs it and sees it fail (a missing route, a missing row, a wrong outcome). That is before any implementation step. The scenario turns green within the same task. Only the pure modules (T2's classification and fake, T3, T4) keep isolated tests alone, with their failure modes written first, as AGENTS.md allows.

| task | first failing test | real entry point it drives |
|---|---|---|
| T1 | `e2e/test_m4g_seams_flow.py` on M4's `World` (+ isolated pins) | the daemon booting on an M5-era database, `run_cli(["doctor"])` loading the config, `intake.admit_delivery`, the Planner prompt and the plan-gate Telegram head |
| T2, T3, T4 | isolated pins of pure modules and the boundary fake | — |
| T5 | `e2e/test_m4g_closing_words.py` on M4's `World` (+ pure parser pins) | the real freeze and publish steps of an M4 delivery |
| T6 | `e2e/test_m4g_harness_smoke.py`, `e2e/test_m4g_discovery.py` | the lifespan poll coroutine, `POST /api/github-issues/poll`, `GET /api/github-issues/issues` |
| T7 | `e2e/test_m4g_intake.py`, `e2e/test_m4g_brief.py` | the poll, `POST …/issues/{id}/start`, `POST …/deliver`, the Planner prompt |
| T8 | `e2e/test_m4g_doctor.py` | `run_cli(["doctor"])`, `run_cli(["github", "issues", "status"])` |
| T9 | `e2e/test_m4g_orchestrator.py` | an orchestrator wake calling `deliver_github_issue` |
| T10 | `e2e/test_m4g_resilience.py` | the poll under `fake_gh` faults, `GET /api/github-issues` |
| T11 | `e2e/test_m4g_lifecycle.py` | the poll, the task and plan pages' API, Start |
| T12 | `e2e/test_m4g_writeback.py` | the plan gate, the publish step, the pump, `POST …/ops/{id}/retry`, a restart |
| T13 | `e2e/test_m4g_writeback_daemon.py` | `on_delivered`, the pump racing a cancel or a refresh through `hold` |
| T14 | `web-ui/e2e/m4g.spec.ts` (+ vitest) | the browser against `m4g_server.py` |

**Competing actions** (each written in its task's Step 1, through the real entry points, interleaved with `fake_gh`'s `hold` gate):

| race | task | scenario | expected |
|---|---|---|---|
| Start, poll and manual pick of one issue | T7 | `test_race_start_poll_manual_pick_one_task` | exactly one task; the others see it |
| two issues for the last slot | T7 | `test_race_two_issues_last_slot` | one task, one `waiting_slot`; `max_open` respected |
| a poll racing "Poll now" | T6 | `test_poll_409_while_running` | one poll; the other answers 409 |
| close while awaiting confirmation, then Start | T11 | `test_closed_while_awaiting_confirmation_then_start_admits_nothing` | 409, no task |
| cancel while a search is held on GitHub | T13 | `test_cancel_while_search_held_existing_comment_settled`, `…_nothing_found_skipped` | an existing comment is settled `succeeded`; otherwise `skipped`; no new POST |
| transfer while a search is held | T13 | `test_transfer_while_search_held_skipped` | `skipped`, no POST |
| a lost POST, a restart and Retry | T12 | `test_sixth_post_lost_then_budget_retry_restart_one_comment` | exactly one comment |

## Shared files (who edits what)

Every edit in a shared file is fenced `# M4G Task <n>` / `# end M4G Task <n>`.

| file | Task (wave): region |
|---|---|
| `core/migrations.py` | T1 (0): appends version 11 |
| `config.py` | T1 (0): `GitHubIssuesSettings`, `Settings.github_issues`, `RepoConfig.github_issues` and the validators |
| `core/models.py` | T1 (0): `Task.github_issue`, `GITHUB_ISSUE_LABEL_RE`, the `agent_title` branch |
| `workflow/intake.py` | T1 (0): `Brief.source`, `admit_delivery`'s `github_issue`, `Brief.markdown()` |
| `workflow/body.py` | T1 (0): the public `fenced` wrapper. T5 (1): `BodyInputs.closes` and the first line in `render` |
| `workflow/prompting.py` | T1 (0): `BRIEF_LABELS["github_issue"]`. T5 (1): `FIXUP_KINDS["github_refs"]`. Two separate fences. |
| `workflow/core_steps.py`, `workflow/gitops.py`, `workflow/publication.py`, `channels/render.py` | T5 (1) only |
| `tests/fakes/fake_gh.py` | T2 (1) only, one fenced block |
| `tests/test_rule_of_two.py` | T6 (2) only, one fenced block |
| `doctor.py`, `github_cli.py` | T8 (2) only |
| `github_issues/intake.py` | T6 (2) creates it (discovery). T7 (3): admission functions. T10 (3): the error handling around a poll. T11 (4): the identity refresh and Start's re-read. Separate fenced functions. |
| `github_issues/records.py` | T6 (2) creates it. T7 (3) and T11 (4) append fenced functions. |
| `github_issues/source.py` | T6 (2) creates it. T12 (4): `closing_reference`. |
| `github_issues/outbox.py` | T12 (4) creates it. T13 (5): kicks, shared pauses, competing-change checks. |
| `app.py` | T6 (2): the intake. T12 (4): the outbox. T13 (5): the `on_delivered` kick and the shared pause. Three fences. |
| `orchestrator/tools.py`, `policy.py`, `prompt.py`, `core/snapshot.py` | T9 (4) only |
| `web/github_issues_api.py` | T6 (2) creates it (status, issues, poll). T7 (3): start, deliver. T12 (4): op retry. |
| `web/api.py`, `web/models.py`, `web-ui/openapi.json` | T6 (2), T7 (3), T12 (4), each in its own fence; each regenerates `openapi.json` |
| `web-ui/*` (pages, components, tests, e2e) | T14 (5) only |
| `tests/e2e/m4g_harness.py` | T6 (2) creates it. T7, T10 (3), T11, T12 (4), T13, T14 (5) append fenced blocks. |
| docs (`docs/superpowers/*`, READMEs, `config.example/*`) | T15 (5) only |

---

### Task 1: Migration 11, settings, models, M4 seams, public `body.fenced`

**Files:**
- Modify: `switchboard/src/switchboard/core/migrations.py` (append version 11)
- Modify: `switchboard/src/switchboard/config.py`
- Modify: `switchboard/src/switchboard/core/models.py`
- Modify: `switchboard/src/switchboard/workflow/intake.py`
- Modify: `switchboard/src/switchboard/workflow/prompting.py`
- Modify: `switchboard/src/switchboard/workflow/body.py`
- Test (E2E, first): `switchboard/tests/e2e/test_m4g_seams_flow.py`, artifact `switchboard/tests/e2e/artifacts/m4g_seams.e2e.json`
- Test (isolated pins, failure modes first): `switchboard/tests/test_m4g_migration.py`, `switchboard/tests/test_m4g_seams.py`

**Interfaces:**
- Produces:
  - the two tables, three indexes and one column of spec §8;
  - `GitHubIssuesSettings`, `Settings.github_issues`, `RepoConfig.github_issues: bool = False`;
  - `Task.github_issue: str | None`;
  - `agent_title(task)` → `"GitHub issue acme/web#12"`;
  - `Brief.source` Literal gains `"github_issue"`; `admit_delivery` sets `tasks.github_issue = brief.external_label` when `brief.source == "github_issue"`;
  - `BRIEF_LABELS["github_issue"] = "brief_github_issue_untrusted"`;
  - `body.fenced(text, cap) -> str`, a public wrapper over `_fenced` (T4 and T5 call it).
- Consumes: nothing new.

```python
# core/migrations.py (fenced M4G Task 1). Version 11: M5 took 10. If another
# follow-up took 11 first, use the next free version; never renumber an
# applied migration.
(
    11,
    (
        "ALTER TABLE tasks ADD COLUMN github_issue TEXT",
        "CREATE TABLE gh_issues ("
        " node_id TEXT PRIMARY KEY, repo TEXT NOT NULL, slug TEXT NOT NULL,"
        " number INTEGER NOT NULL, url TEXT NOT NULL, title TEXT NOT NULL,"
        " state TEXT NOT NULL, state_reason TEXT,"
        " assigned_to_operator INTEGER NOT NULL, labelled INTEGER NOT NULL,"
        " label_added_by_operator INTEGER, label_event_id TEXT, label_actor TEXT,"
        " intake TEXT NOT NULL, reason TEXT, fix TEXT,"
        " task_id TEXT REFERENCES tasks(id), gh_updated_at TEXT NOT NULL,"
        " captured_json TEXT, content_sha256 TEXT, changed_at TEXT,"
        " changes_json TEXT NOT NULL DEFAULT '[]', detached TEXT,"
        " notified_json TEXT NOT NULL DEFAULT '[]',"
        " first_seen_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
        " refreshed_at TEXT)",
        "CREATE UNIQUE INDEX gh_issue_task ON gh_issues(task_id)"
        " WHERE task_id IS NOT NULL",
        "CREATE INDEX gh_issues_intake ON gh_issues(intake, first_seen_at)",
        "CREATE INDEX gh_issues_slug ON gh_issues(slug, number)",
        "CREATE TABLE gh_issue_ops ("
        " id TEXT PRIMARY KEY,"
        " node_id TEXT NOT NULL REFERENCES gh_issues(node_id),"
        " task_id TEXT NOT NULL REFERENCES tasks(id), kind TEXT NOT NULL,"
        " milestone TEXT NOT NULL, op_key TEXT NOT NULL UNIQUE,"
        " state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,"
        " next_attempt_at TEXT, request_json TEXT NOT NULL, receipt_json TEXT,"
        " error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
        " posts INTEGER NOT NULL DEFAULT 0, reconcile_json TEXT)",
        "CREATE INDEX gh_issue_ops_due ON gh_issue_ops(state, next_attempt_at)",
    ),
),
```

```python
# config.py (fenced M4G Task 1)
GITHUB_LOGIN_RE = re.compile(r"^[A-Za-z0-9-]{1,39}$")


class GitHubIssuesSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    label: str = Field(default="switchboard", min_length=1, max_length=50)  # no comma
    operator_login: str | None = None          # None: the gh login (GITHUB_LOGIN_RE)
    poll_seconds: int = Field(default=60, ge=15, le=3600)
    auto_start: bool = True
    require_own_label: bool = True
    max_open: int = Field(default=3, ge=1, le=20)
    max_comments: int = Field(default=30, ge=0, le=100)
    comments_from: Literal["collaborators", "all"] = "collaborators"
    write_back: bool = True
    close_via_pr: bool = True

# Settings:   github_issues: GitHubIssuesSettings = Field(default_factory=GitHubIssuesSettings)
#   model validator: enabled and gh_config_dir is None ->
#   "github_issues needs gh_config_dir (switchboard github login)"
# RepoConfig: github_issues: bool = False
#   model validator: github_issues and github is None ->
#   "repo <alias>: github_issues needs `github: owner/name`"
```

```python
# core/models.py (fenced M4G Task 1)
GITHUB_ISSUE_LABEL_RE = re.compile(
    r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}#[0-9]{1,7}$"
)

# agent_title(task, source=None): after the Linear branch,
#   if task.github_issue is not None or source == "github_issue":
#       label = task.github_issue or ""
#       return f"GitHub issue {label}" if GITHUB_ISSUE_LABEL_RE.fullmatch(label) else "GitHub issue"
```

```python
# workflow/body.py (fenced M4G Task 1)
def fenced(text: str, cap: int) -> str:
    """Public name for `_fenced` (M4G): neutralised agent text in a fence
    longer than any backtick run inside. `_fenced` stays for its callers."""
    return _fenced(text, cap)
```

Failure modes to pin:
1. migration 11 on a fresh database and on an M5 database (version 10, with rows in `tasks`, `workflows`, `linear_issues`) → every table, index and column exists (including `gh_issues.refreshed_at`, `gh_issue_ops.posts` defaulting to 0, and `gh_issue_ops.reconcile_json`), nothing else changed, `PRAGMA user_version == 11`;
2. running it twice is a no-op; a database at version 12 is refused as today (`SchemaTooNew`);
3. `github_issues.enabled: true` without `gh_config_dir` → the exact error text;
4. `github_issues: true` on a repo without `github` → the exact error text;
5. `poll_seconds` 14 and 3601, `max_open` 0 and 21, `max_comments` 101 → field errors; a `label` with a comma and an `operator_login` of `bad login` → errors;
6. an unknown key under `github_issues:` → error (extra forbid); an unknown top-level repo key is still ignored;
7. `agent_title` of a task with `github_issue="acme/web#12"` → `GitHub issue acme/web#12`; with `"acme/web#12; rm"` → `GitHub issue`; a Linear task still gets `Linear issue ENG-1` (M4L's tests stay green); a plain task gets its title;
8. `BRIEF_LABELS["github_issue"] == "brief_github_issue_untrusted"`, and `brief_fence(md, "github_issue")` returns it;
9. `admit_delivery` with a `github_issue` brief stores `tasks.github_issue`; a Linear brief still stores only `linear_id`;
10. `body.fenced(text, cap) == body._fenced(text, cap)` for a text with a backtick run and an `@mention`.

E2E first (`test_m4g_seams_flow.py`, on M4's `World`, through real entry points; the M4G World does not exist yet):
- E1. `test_daemon_boots_on_m5_database_and_migrates` → a world started on a copied M5-era state dir (version 10, with tasks and workflows) → the daemon boots, `PRAGMA user_version == 11`, the old tasks are listed by `GET /api/tasks` unchanged;
- E2. `test_bad_github_issues_config_refused_at_load` → `run_cli(["doctor"])` with `github_issues.enabled: true` and no `gh_config_dir`, and with `github_issues: true` on a repo without `github` → the exact error texts, exit non-zero;
- E3. `test_github_issue_brief_through_admission_and_plan_gate` → a delivery admitted through `intake.admit_delivery` with a `github_issue` brief for `acme/web#12` → `tasks.github_issue` stored; the Planner's prompt holds the brief only inside `brief_github_issue_untrusted`; the plan-gate Telegram head reads `🧭 GitHub issue acme/web#12 · delivery`; a Linear and a conversation delivery in the same world keep their labels and heads.

The artifact records the schema version, the config errors, the fence labels and the Telegram heads (aliased).

- [ ] **Step 1: Write the failing tests**: the E2E scenarios E1–E3 first, then the isolated pins (`test_m4g_migration.py` with the M5 migration test's fixture pattern; `test_m4g_seams.py` parametrized over failure modes 3–10).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/e2e/test_m4g_seams_flow.py tests/test_m4g_migration.py tests/test_m4g_seams.py -q`. Expected: FAIL (no migration 11, unknown setting, unknown brief source).
- [ ] **Step 3: Implement** the migration, the settings, the model field, `agent_title`, the intake seam, the label and `body.fenced`.
- [ ] **Step 4: Run tests.** Run: `cd switchboard && SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest tests/e2e/test_m4g_seams_flow.py -q` once, then without the variable twice (artifact stable), then `uv run pytest -q && uv run ruff check . && uv run ruff format --check .`. Expected: PASS (M4L's `agent_title` tests included).
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/core/migrations.py switchboard/src/switchboard/config.py switchboard/src/switchboard/core/models.py switchboard/src/switchboard/workflow/intake.py switchboard/src/switchboard/workflow/prompting.py switchboard/src/switchboard/workflow/body.py switchboard/tests/test_m4g_migration.py switchboard/tests/test_m4g_seams.py switchboard/tests/e2e/test_m4g_seams_flow.py switchboard/tests/e2e/artifacts/m4g_seams.e2e.json
git commit -m "feat(switchboard): M4G migration 11, github_issues settings and the brief seams

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 2: The `gh api` client, error classification and the fake

**Files:**
- Create: `switchboard/src/switchboard/github_issues/__init__.py`, `github_issues/models.py`, `github_issues/api.py`
- Modify: `switchboard/tests/fakes/fake_gh.py` (one fenced `# M4G Task 2` block)
- Test: `switchboard/tests/test_m4g_api.py`

**Interfaces:**
- Produces:

```python
# github_issues/models.py
@dataclass(frozen=True)
class GhIssue:
    node_id: str; slug: str; number: int; url: str; title: str; body: str
    state: Literal["open", "closed"]; state_reason: str | None
    labels: tuple[str, ...]; assignees: tuple[str, ...]
    author: str; author_association: str; repository_url: str; updated_at: str

@dataclass(frozen=True)
class GhComment:
    id: int; node_id: str; author: str; author_type: str   # "User" | "Bot"
    author_association: str; body: str; created_at: str; updated_at: str; url: str

@dataclass(frozen=True)
class GhLabelEvent:
    id: int; event: Literal["labeled", "unlabeled"]; label: str; actor: str; created_at: str

@dataclass(frozen=True)
class RepoMeta:
    default_branch: str; has_issues: bool; permissions: dict[str, bool]

@dataclass(frozen=True)
class Moved:                      # a transferred issue's old path (spec §2.4)
    slug: str; number: int        # where it went, parsed from Location or repository_url

class GhIssuesError(Exception): ...
class AuthError(GhIssuesError): ...
class RateLimited(GhIssuesError):
    def __init__(self, reset_at: datetime, why: str) -> None: ...
class Unavailable(GhIssuesError): ...
class Rejected(GhIssuesError):
    def __init__(self, status: int | str, why: str) -> None: ...   # "MALFORMED" for shape errors
class Uncertain(GhIssuesError): ...       # modelled on github_pr.GhUncertain
```

```python
# github_issues/api.py
MAX_ANSWER_BYTES = 2 * 1024 * 1024

class IssuesApi:
    def __init__(self, auth: GitHubAuth, runner: Runner = run_cmd, *, clock=utcnow) -> None: ...
    async def list_updated(self, slug: str, *, label: str, assignee: str,
                           since: str | None, page: int,
                           per_page: int = 50) -> tuple[list[GhIssue], int, str]: ...
        # (issues with PRs dropped, the raw item count before dropping, the Date header)
    async def issue(self, slug: str, number: int) -> GhIssue | Moved: ...
        # a 301, or an answer whose repository_url names another repo -> Moved
    async def comments(self, slug: str, number: int, *, since: str | None = None,
                       page: int = 1, per_page: int = 100) -> list[GhComment]: ...
    async def label_events(self, slug: str, number: int, *,
                           max_pages: int = 3) -> list[GhLabelEvent] | None: ...  # None: too many
    async def repo_meta(self, slug: str) -> RepoMeta: ...
    async def label_exists(self, slug: str, label: str) -> bool: ...
    async def user_exists(self, login: str) -> bool: ...
    async def create_comment(self, slug: str, number: int, body: str) -> GhComment: ...  # the only POST
    async def viewer_login(self) -> str: ...   # delegates to github_pr.gh_login
    last_rate: tuple[int | None, datetime | None]   # (remaining, reset_at) of the last answer
```

Every call goes through one private `_call(method, path, *, input_body=None)` built on the `_gh` pattern of `workflow/github_pr.py` (same `GH_BASE_ENVS`, same runner type):

```text
gh api --include --method=<GET|POST> \
  -H Accept:application/vnd.github+json -H X-GitHub-Api-Version:2022-11-28 <path> \
  [--input=<tmpfile>]           # the POST only; never -f body=…
```

`_call` refuses any method other than GET, and any POST whose path is not `repos/{slug}/issues/{n}/comments` with a slug matching `RepoConfig.github`'s shape and an integer number (`ValueError`).

**Classification** (`classify(status, headers, body, *, method, timed_out)`):

| answer | class |
|---|---|
| 2xx with JSON | ok |
| 301 with a `Location` (a transferred issue, `GET issue` only) | `Moved(slug, number)`, a result, not an error |
| 401, or a body `message` "Bad credentials" | `AuthError` |
| 403/429 with `x-ratelimit-remaining: 0` | `RateLimited(reset_at = x-ratelimit-reset)` |
| 403/429 with `retry-after` | `RateLimited(now + retry-after)` |
| other 403, 404, 410, 422 | `Rejected(status)` |
| 5xx, timeout, not JSON, more than 2 MB | `Unavailable` for GET, `Uncertain` for the POST |

**Fake `gh`** (`tests/fakes/fake_gh.py`, fenced `# M4G Task 2`). New keys in `fake_state.json`:

```python
{
  "issues": {"acme/web": [{"node_id", "number", "title", "body", "state", "state_reason",
                           "labels", "assignees", "user", "author_association",
                           "updated_at", "pull_request"?, "repository_url"?}]},
  "comments": {"acme/web#12": [{"id", "node_id", "user", "user_type",
                                "author_association", "body", "created_at", "updated_at"}]},
  "events": {"acme/web#12": [{"id", "event", "label", "actor", "created_at"}]},
  "repo_meta": {"acme/web": {"default_branch", "has_issues", "permissions", "labels"}},
  "users": ["mustafa", "alice", "sb-bot"],
  "issues_write": False,             # True: POST …/issues/{n}/comments is allowed
  "transfers": {"acme/web#12": "acme/other#3"},   # old path answers 301; the issue moves
  "fail": {"issues": {"list" | "issue" | "comments" | "events" | "post":
           "ratelimit" | "secondary" | "401" | "500" | "timeout_after_post" | "garbage"
           | [<one of those, or "ok">, ...]}},     # a list: one entry per call, in order
  "fail_page": {"list": 3},          # fail only this page of the issues list (once)
  "hold": {"comments" | "post" | "issue" | "list": "<gate file path>"},
                                     # park that call until the test creates the gate file
  "calls": [],                       # every `gh api` method and path, for assertions
}
```

- It answers `GET repos/{slug}/issues?…` (with `labels`, `assignee`, `since`, `page` filtering and PRs mixed in), `GET repos/{slug}/issues/{n}`, `…/comments`, `…/events`, `GET repos/{slug}`, `GET repos/{slug}/labels/{label}`, `GET users/{login}`, `GET user`, with `--include` output (status line, headers, blank line, JSON).
- `POST repos/{slug}/issues/{n}/comments` is allowed only when `issues_write` is true; `timeout_after_post` applies the comment and then sleeps past the timeout.
- The list honours `per_page`, `page` and `since` (≥, sorted by `updated_at` ascending, ties in a stable order), so the E2E can build tie groups larger than a page.
- `hold` releases the state lock while parked (the existing "release before a long sleep" rule), so other calls and the test go on.
- Any other non-GET `api` call, and `gh issue close|edit|comment|reopen`, append their argv to `forbidden` and exit 1 (the existing rule).

**Failure modes / failing tests** (`test_m4g_api.py`, one per row and line):
1. `test_classify_ok`, `test_classify_401`, `test_classify_bad_credentials_body`, `test_classify_primary_rate_limit` (reset from the header), `test_classify_secondary_rate_limit` (`retry-after: 30` → now + 30 s), `test_classify_403_other_is_rejected`, `test_classify_404_410_422_rejected`, `test_classify_5xx_get_unavailable`, `test_classify_5xx_post_uncertain`, `test_classify_timeout_post_uncertain`, `test_classify_not_json`, `test_classify_over_2mb`;
2. `test_list_drops_pull_requests` → an item with `pull_request` is absent;
3. `test_node_id_not_string_rejected` → `Rejected("MALFORMED")`;
4. `test_issue_url_outside_slug_rejected` → a URL not under `https://github.com/acme/web/issues/` is `Rejected("MALFORMED")`;
5. `test_errors_never_carry_token_or_stderr` → with a `ghp_` canary in the fake's stderr and env, no exception message contains it;
6. `test_create_comment_other_path_raises` and `test_non_get_method_raises` → `ValueError`;
7. `test_post_uses_input_file` → the recorded argv has `--input=` and no `-f`; a body starting with `--method=DELETE` is posted as text;
8. `test_label_events_too_many_pages_is_none` → 301 events → `None`;
9. `test_viewer_login_uses_gh_login` → the fake's `GET user`;
10. `test_transferred_issue_is_moved` → a 301 with `Location`, and a followed answer with another `repository_url`, both give `Moved("acme/other", 3)`;
11. `test_fail_list_applies_per_call` → `["timeout_after_post", "ok"]` fails the first POST only;
12. `test_hold_parks_until_gate` → a held call returns only after the gate file exists.

- [ ] **Step 1: Write the failure modes as tests** (above), using `fake_gh` through the real `run_cmd`.
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_m4g_api.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `models.py`, `api.py` and the fake block.
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_m4g_api.py tests/e2e -q`. Expected: PASS (every existing fake_gh user unchanged).
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/github_issues/__init__.py switchboard/src/switchboard/github_issues/models.py switchboard/src/switchboard/github_issues/api.py switchboard/tests/fakes/fake_gh.py switchboard/tests/test_m4g_api.py
git commit -m "feat(switchboard): M4G gh api issues client with strict error classification, and the fake

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 3: Brief, provenance and change parts (pure)

**Files:**
- Create: `switchboard/src/switchboard/github_issues/brief.py`
- Test: `switchboard/tests/test_m4g_brief.py`

**Interfaces:**
- Produces:

```python
BODY_CAP, COMMENT_CAP, TOTAL_CAP = 20_000, 4_000, 30_000
COLLABORATOR_ROLES = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
HIDDEN_NOTE = "(hidden HTML comment removed by Switchboard)"

def issue_title(issue: GhIssue) -> str: ...                    # cleaned, ≤ 200
def parse_issue_ref(text: str, repos: Sequence[RepoConfig]) -> tuple[str, int]: ...
    # "o/r#12", "alias#12", "https://github.com/o/r/issues/12" -> (slug, 12); else ValueError
def label_added_by(events: list[GhLabelEvent] | None, label: str) -> GhLabelEvent | None: ...
    # newest "labeled" for the label (casefolded); None when events is None or none found
def strip_hidden(text: str) -> tuple[str, int]: ...            # (text, removed count)
def author_display(login: str, *, association: str, user_type: str, operator_login: str) -> str: ...
def included_comments(comments: list[GhComment], *, operator_login: str, gh_login: str,
                      max_comments: int, comments_from: str) -> tuple[list[GhComment], int, int]: ...
    # (kept, omitted_older, omitted_non_collaborators); own marker comments excluded
def capture(issue: GhIssue, comments: list[GhComment], *, repo: RepoConfig,
            operator_login: str, gh_login: str, max_comments: int,
            comments_from: str, now: datetime) -> Brief: ...
def content_parts(issue: GhIssue, kept: list[GhComment]) -> dict[str, str]: ...  # part -> sha256
def diff_parts(old: dict, new: dict) -> list[str]: ...         # ["title", "body", "comments: +2"]
```

- Consumes: T1 (`Brief.source="github_issue"`).

Rules (spec §4.3, §4.4):
- `request = f"GitHub issue {slug}#{n}: {short_title}. {url}"`;
- the author is `login (you)`, `login (bot)` or `login (<association lower-cased>)`, with `(` and `)` stripped from the login first;
- HTML comments removed, an unclosed `<!--` to the end of the text, with `HIDDEN_NOTE` once;
- caps 20k / 4k / 30k characters, newest comments kept, "(N earlier comments omitted)" and "(N comments from non-collaborators omitted)" lines;
- a comment by `gh_login` whose body contains `<!-- switchboard:op ` is excluded.

**Failure modes / failing tests:**
1. `test_unclosed_html_comment_cut_to_end` → `"a <!-- b"` → `"a "` plus the note;
2. `test_closed_html_comments_removed_once_noted` → two comments removed, one note;
3. `test_fence_delimiter_kept_verbatim` → `<<<END DATA brief>>>` in the body is unchanged here (the fence neutralises it; T7's `m4g_brief` pins that);
4. `test_login_cannot_claim_you` → login `x (you)` shows as `x you (none)`;
5. `test_collaborators_drop_none_and_first_timers` → `NONE` and `FIRST_TIME_CONTRIBUTOR` dropped, the count line written; the operator's own `NONE` comment kept;
6. `test_comments_from_all_keeps_everyone_marked`;
7. `test_own_marker_comments_excluded` and `test_marker_from_other_login_kept`;
8. `test_caps` → a 5 MB body is cut at 20,000; 500 comments → 30 kept and the omitted line; the total stays ≤ 30,000 with the body kept;
9. `test_label_added_by_newest` → `labeled` by mustafa, `unlabeled`, then `labeled` by alice → alice; the label name matches casefolded;
10. `test_label_events_none_is_unverified` → `None` → `None`;
11. `test_parse_issue_ref_forms` → each form parses; `o/r#12x`, `o/r#`, `https://github.com/o/r/pull/12` and an unknown alias raise `ValueError`;
12. `test_diff_parts` → title change, body change, `comments: +2`.

- [ ] **Step 1: Write the failing tests** (above).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_m4g_brief.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `brief.py`.
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_m4g_brief.py -q && uv run ruff check .`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/github_issues/brief.py switchboard/tests/test_m4g_brief.py
git commit -m "feat(switchboard): M4G issue brief capture, label provenance and hidden-content removal

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 4: Write-back derivation and comment text

**Files:**
- Create: `switchboard/src/switchboard/github_issues/writeback.py`
- Test: `switchboard/tests/test_m4g_writeback.py`

**Interfaces:**
- Produces:

```python
MILESTONES = ("plan_approved", "pr_opened", "stopped")

@dataclass(frozen=True)
class OpSpec:
    kind: Literal["comment"]
    milestone: Literal["plan_approved", "pr_opened", "stopped"]
    op_key: str               # f"comment:{node_id}:{milestone}"
    request: dict[str, Any]   # {"slug", "number", "body"}

def op_key(node_id: str, milestone: str) -> str:
    return f"comment:{node_id}:{milestone}"

def marker(op_key: str) -> str:
    return f"<!-- switchboard:op {op_key} -->"

def desired_ops(core: Core, task_id: str, *, settings: GitHubIssuesSettings,
                dashboard_url: str) -> list[OpSpec]: ...

def render_comment(milestone: str, *, plan_summary: str | None, criteria: Sequence[str],
                   pr_url: str | None, pr_number: int | None, draft: bool,
                   not_approved: bool, base: str | None, default_branch: str | None,
                   stop_reason: str | None, task_id: str, dashboard_url: str,
                   op_key: str) -> str: ...
```

- Consumes: T1 (`body.fenced`, `body.neutralise`).

Derivation (spec §6.1): `plan_approved` when `workflows.approved_plan_id` is set; `pr_opened` when the workflow is `delivered` with a `succeeded` `pr` publication op; `stopped` when the workflow is `cancelled` or `manual` and a `plan_approved` op exists in `gh_issue_ops`. `write_back: false` → `[]`.

Comment text (spec §6.4): first line `**Switchboard**`; agent text (summary ≤ 1,000 characters, up to 10 criteria ≤ 200 each) through `body.fenced`; the PR line variants (closes on merge / draft not approved / base ≠ default branch); the task line; the marker last.

**Failure modes / failing tests:**
1. `test_agent_text_cannot_close_or_mention` → a summary `Fixes #7 @alice https://github.com/o/r/issues/9` renders with joiners: no `#7`, `@alice` or `github.com/` survives intact outside the marker;
2. `test_write_back_off_derives_nothing`;
3. `test_derive_twice_same_keys`;
4. `test_stopped_without_plan_approved_derives_nothing`;
5. `test_base_not_default_adds_wont_close_line`;
6. `test_not_approved_draft_line`;
7. `test_marker_is_last_line_and_first_line_is_switchboard`;
8. `test_criteria_capped_at_10`.

- [ ] **Step 1: Write the failing tests** (above; `desired_ops` against a Core fixture with workflow rows, as `test_m4l_writeback`-style unit tests did).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_m4g_writeback.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `writeback.py`.
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_m4g_writeback.py -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/github_issues/writeback.py switchboard/tests/test_m4g_writeback.py
git commit -m "feat(switchboard): M4G write-back derivation and neutralised comment text with op markers

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 5: Closing words: the parser, the freeze refusal, the PR body line

**Files:**
- Modify: `switchboard/src/switchboard/workflow/body.py` (`BodyInputs.closes`, `render`)
- Modify: `switchboard/src/switchboard/workflow/publication.py` (`body_rows`, a `github_issue_identity` beside `linear_identity`, the `closing_reference` call)
- Modify: `switchboard/src/switchboard/workflow/gitops.py` (`_KEYWORD`, `_REF`, `_SEP`, `other_github_closes`)
- Modify: `switchboard/src/switchboard/workflow/core_steps.py` (the freeze check)
- Modify: `switchboard/src/switchboard/workflow/prompting.py` (`FIXUP_KINDS["github_refs"]`, its own fence)
- Pin only: `switchboard/src/switchboard/channels/render.py`
- Test (E2E, first): `switchboard/tests/e2e/test_m4g_closing_words.py`, artifact `switchboard/tests/e2e/artifacts/m4g_closing_words.e2e.json`
- Test (pure parser and body pins): `switchboard/tests/test_m4g_seams.py` (appended, in its own section)

**Interfaces:**
- Produces:
  - `BodyInputs.closes: tuple[str, int] | None = None`, the string `"Closes"` or `"Refs"`. `render` writes `f"{word} #{n}"` as the body's **first line**, raw, never neutralised, once.
  - `body_rows`, for a `github_issue` source, asks the registered source: `await intake.SOURCES["github_issue"].closing_reference(task, draft_not_approved=…)` (spec §6.5; T12 implements it). **No source registered → `("Refs", n)`.** A `None` answer → no line. The identity line reads `brief source github_issue acme/web#12`.
  - `gitops.other_github_closes(text: str, *, own: tuple[str, int] | None, slug: str | None) -> list[str]`: sorted, unique, every closing target other than `own`, normalised `owner/repo#N` (or `#N` when `slug` is None).

```python
# gitops.py (fenced M4G Task 5): a clause is a keyword then a reference list (spec §7.6).
_KEYWORD = re.compile(r"(?i)(?<![\w-])(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)(?![\w-]):?")
_REF = re.compile(
    r"(?i)(?:"
    r"https?://github\.com/(?P<u_owner>[A-Za-z0-9-]+)/(?P<u_repo>[A-Za-z0-9._-]+)"
    r"/issues/(?P<u_num>[0-9]+)(?:/|#[^\s,&]*)?"
    r"|(?:(?P<owner>[A-Za-z0-9-]+)/(?P<repo>[A-Za-z0-9._-]+))?#(?P<num>[0-9]+)"
    r"|gh-(?P<gh_num>[0-9]+)"
    r")(?![\w-])"               # whole: no letter, digit, _ or - right after (never truncates)
)
_SEP = re.compile(r"(?i)\s*(?:,\s*and\b|,|\band\b|&)\s*")


def _clauses(text: str) -> Iterator[list[re.Match[str]]]:
    """Every closing clause: the references after one keyword, in order."""
    for kw in _KEYWORD.finditer(text):
        pos = kw.end()
        while pos < len(text) and text[pos] in " \t":
            pos += 1
        first = _REF.match(text, pos)
        if first is None:
            continue
        refs, pos = [first], first.end()
        while (sep := _SEP.match(text, pos)) and (nxt := _REF.match(text, sep.end())):
            refs.append(nxt)
            pos = nxt.end()
        yield refs
```

Each reference becomes `(owner/repo casefolded, int(number))`. `#N` and `GH-N` take `slug`. Every one not equal to `own` is reported; numbers over 7 digits are kept whole and reported as written.

```python
# core_steps.py freeze block, after "# end M4L wave-1 fixes (7a)" and OUTSIDE
# `if view.task.linear_id:` (fenced M4G Task 5):
messages = await asyncio.to_thread(
    gitops.commit_messages, repo, measured.base_sha, measured.head_sha
)
own = _own_github_issue(view.task)          # ("acme/web", 12) or None
if others := gitops.other_github_closes(messages, own=own, slug=repo.github):
    raise gitops.FreezeRefusal(
        "github_refs",
        "commit messages must not close other issues: " + ", ".join(others[:20]),
    )
```

`commit_messages` is read once and shared with the Linear check when both run (T5 may hoist it above the Linear `if`, inside its own fence, if that keeps M4L's behaviour byte-identical).

- Consumes: T1.

**Failure modes / failing tests:**
- E2E first (`test_m4g_closing_words.py`, on M4's `World`, through the real freeze and publish steps):
  1. `test_conversation_delivery_fixes_7_refused_then_reworded` → freeze refusal `github_refs`, the fix-up run rewords, freeze passes, the PR is opened;
  2. `test_issue_delivery_fixes_12_comma_7_refused` → a delivery admitted through `intake.admit_delivery` with a `github_issue` brief for `acme/web#12` commits `Fixes #12, #7` → refused **before publication**, then reworded and published;
  3. `test_issue_delivery_fixes_12_and_other_7_refused` → the same with `Fixes #12 and acme/other#7`;
  4. `test_issue_delivery_fixes_own_only_passes` → `Fixes #12` passes;
  5. `test_no_source_registered_writes_refs` → with GitHub issues off, the PR body's first line is `Refs #12`.
  The artifact records the refusal kinds and reasons, the fix-up count, the final commit subjects and the PR body's first line.
- Pure pins (`test_m4g_seams.py`):
  6. `test_body_without_closes_is_byte_identical` → a golden render of today's body for a conversation delivery and a Linear delivery;
  7. `test_closes_first_line_exactly_once` → `Closes #12` is line 1, appears once, and comes before `<details>`; `None` from the source → no line;
  8. `test_agent_closes_in_summary_still_broken`;
  9. `test_parser_catches` → `fixes #7`, `Fixes: o/r#7`, `resolved GH-7`, `closes https://github.com/o/r/issues/7`, `Fixes #12, #7`, `Fixes #12 and o/r#7`, `fixes #12 & #7`, `Closes #12, and #7` each report the other target;
  10. `test_parser_passes` → a bare `#7`, `prefix #7`, `see #7`, `fixes #12` (own) and `fixes #12x` report nothing;
  11. `test_parser_long_numbers_whole` → `fixes #12345678` reports `acme/web#12345678`, never `#1234567`; `fixes #123` with own `#12` reports `#123`;
  12. `test_no_slug_counts_everything_as_other`;
  13. `test_linear_delivery_gets_linear_refs_first` → a Linear delivery naming both another Linear issue and `fixes #7` is refused with `linear_refs`;
  14. `test_plan_gate_head_uses_agent_title` → `🧭 GitHub issue acme/web#12 · delivery`.

- [ ] **Step 1: Write the E2E scenarios** (1–5) and the pure pins (6–14).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/e2e/test_m4g_closing_words.py tests/test_m4g_seams.py -q`. Expected: FAIL (no refusal, no closing line).
- [ ] **Step 3: Implement** the seams.
- [ ] **Step 4: Write the artifact and check it is stable.** Run: `cd switchboard && SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest tests/e2e/test_m4g_closing_words.py -q`, then twice without the variable. Then `uv run pytest -q`. Expected: PASS; M4, M4L and M5 artifacts unchanged (`git status --short switchboard/tests/e2e/artifacts` shows only the new file).
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/body.py switchboard/src/switchboard/workflow/publication.py switchboard/src/switchboard/workflow/gitops.py switchboard/src/switchboard/workflow/core_steps.py switchboard/src/switchboard/workflow/prompting.py switchboard/tests/test_m4g_seams.py switchboard/tests/e2e/test_m4g_closing_words.py switchboard/tests/e2e/artifacts/m4g_closing_words.e2e.json
git commit -m "feat(switchboard): M4G closing-word parser, github_refs refusal for every delivery, and the PR body's closing line

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 6: The M4G World, app wiring and discovery passes

**Files:**
- Create: `switchboard/src/switchboard/github_issues/records.py`, `github_issues/source.py`, `github_issues/intake.py`, `switchboard/src/switchboard/web/github_issues_api.py`
- Modify: `switchboard/src/switchboard/app.py` (fenced T6), `web/api.py` (include the router), `web/models.py` (`GitHubIssuesStatusOut`, `GitHubIssueRowOut`), `switchboard/web-ui/openapi.json` (regenerated)
- Modify: `switchboard/tests/test_rule_of_two.py` (fenced: `github_issue` in `SOURCE_NAMES` and in the `app_sources` fixture)
- Create (E2E, first): `switchboard/tests/e2e/m4g_harness.py`, `test_m4g_harness_smoke.py`, `test_m4g_discovery.py`, artifact `m4g_discovery.e2e.json`

**Interfaces:**
- Produces:

```python
class GitHubIssuesSource:                      # source.py
    name = "github_issue"
    secret_envs: tuple[str, ...] = core.github.TOKEN_ENVS
    def secret_dirs(self, config: Config) -> tuple[Path, ...]:
        return (config.gh_config_dir,) if config.gh_config_dir else ()
    def capture(self, *args, **kwargs) -> Brief: ...           # brief.capture (T7 uses it)
    async def on_delivered(self, task: Task, receipt: dict) -> None: ...  # T13 kicks the pump

@dataclass(frozen=True)
class Pass:                                    # intake.py; kv['github_issues.pass.<alias>']
    kind: Literal["incremental", "sweep"]
    floor: str | None          # cursor − 5 min; None for a sweep or a first pass
    key: str | None            # the next request's since
    tie_page: int              # page inside a tie group at `key`, from 1
    seen_at_key: tuple[str, ...]   # node ids handled whose updated_at == key (≤ 500)
    tie_verify: int            # re-reads of the current tie group so far (0..3)
    newest: str | None
    started: str               # GitHub's Date header on the pass's first answer

class GitHubIssuesIntake:
    MAX_PAGES = 4
    PER_PAGE = 50
    SWEEP_MINUTES = 60
    def __init__(self, core: Core, config: Config, engine: DeliveryEngine,
                 api_factory: Callable[[], IssuesApi | None],
                 clock: Callable[[], datetime]) -> None: ...
    poll_lock: asyncio.Lock                    # every entry point holds it (spec §5.5)
    async def poll_once(self, *, force: bool = False) -> PollStatus: ...
    async def forever(self) -> None: ...
    def kick(self) -> None: ...
    def status(self) -> PollStatus: ...
```

  App wiring (fenced T6): `build(..., github_issues_autopoll: bool = True)`; when `github_issues.enabled`, construct `IssuesApi` and the intake, `register_source(GitHubIssuesSource())`, `unregister_source` on shutdown, the `forever` loop in the lifespan, `app.state.github_issues`. Routes: `GET /api/github-issues` (cached 30 s), `GET /api/github-issues/issues`, `POST /api/github-issues/poll` (409 while a poll runs).
  World (`m4g_harness.py`): `GitHubIssuesWorld(World)`, as `m4l_harness.LinearWorld` does. It has the `fake_gh` issue state, `operator_login`, an enabled repo `acme/web` (alias `web`), a disabled repo `acme/off`, and these helpers:
  - `add_issues(n, updated_at=…)`, `label(issue, by)`, `assign`;
  - `poll()`, which runs the same coroutine the lifespan loop runs;
  - `restart()`, which rebuilds the app on the same state dir;
  - `fail_page(n)`, `hold(call)`, `release(call)`;
  - `rows()`, `calls()`.
- Consumes: T1, T2.

Behaviour (spec §2.2): discovery passes with the keyset, the tie group and its re-read, the per-page save in the page's transaction (the durable continuation), the 4-page cap, the cursor moved only by a finished pass to `min(newest, started)`, and the hourly sweep. An unfinished pass is always resumed, never restarted from the cursor. In T6 a seen issue is recorded as a row with intake `new`; T7 decides it.

**Failure modes / failing tests** (E2E first, through `POST /api/github-issues/poll`, `GET /api/github-issues/issues` and `world.poll()`, the lifespan's own coroutine):
1. `test_smoke_world_boots_and_one_issue_one_row` (`test_m4g_harness_smoke.py`);
2. `test_disabled_registers_nothing` → `enabled: false` → no source in `intake.SOURCES`, no loop, `GET /api/github-issues` says how to enable;
3. `test_replay_and_overlap_no_duplicates` → two polls and `POST /poll` → one row per issue;
4. `test_201_equal_timestamps_all_seen` → 201 issues with one `updated_at`, polled through `POST /poll` → all 201 rows in `GET /issues` after the bounded passes (the group's 5 pages, then its re-read, over at most 3 polls); the second poll never asks for page 1 of the first pass again; the cursor moves only when the pass finished;
5. `test_restart_between_passes_resumes` → `restart()` after the first poll → the next `POST /poll` goes on from the saved pass; all 201 seen, no request repeated beyond the unfinished page;
6. `test_failed_later_page_replayed_nothing_lost` → page 3 fails once → the poll reports the error, the pass stays at page 3, the next poll repeats it; all issues seen, each once;
6a. `test_tie_member_closed_mid_paging_hides_nothing` → in a 120-issue tie group, one member on page 1 is closed after page 1 is read (`hold("list")` between pages) → the re-read finds the member that shifted back; all 119 still-eligible issues are seen;
6b. `test_backlog_larger_than_cap_progresses_every_poll` → 600 issues with spread timestamps → each successful poll advances the saved pass by 4 pages; all seen within 3 polls;
7. `test_update_mid_pass_does_not_hide_an_issue` → an issue updated between two pages of a pass reappears later; every other issue is still seen;
8. `test_sweep_after_an_hour` → the clock moves 61 minutes → the next pass has no `since`;
9. `test_pr_with_label_ignored`;
10. `test_disabled_repo_never_called` → no `calls` for `acme/off`;
11. `test_poll_409_while_running` → `hold("list")`, then `POST /poll` → 409;
12. `test_every_registered_source_is_in_the_tracker_test`, `test_tracker_tokens_never_reach_a_worker[github_issue-*]` (the M4S tests, extended by the fenced block).

The artifact records, per poll: the requests (path, `since`, `page`), the pass state after each page, the cursor, and the node ids seen (aliased). It records no intake decisions; those are T7's.

- [ ] **Step 1: Write the world and the scenarios** (above).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/e2e/test_m4g_harness_smoke.py tests/e2e/test_m4g_discovery.py tests/test_rule_of_two.py -q`. Expected: FAIL (no intake, 404 routes).
- [ ] **Step 3: Implement** `records.py`, `source.py`, `intake.py` (discovery), the wiring, the routes and the `test_rule_of_two.py` block; regenerate `openapi.json` with `cd switchboard && uv run switchboard openapi --out web-ui/openapi.json`.
- [ ] **Step 4: Write the artifact and check it is stable** (`SWITCHBOARD_UPDATE_ARTIFACTS=1` once, then twice without), then `uv run pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/github_issues/records.py switchboard/src/switchboard/github_issues/source.py switchboard/src/switchboard/github_issues/intake.py switchboard/src/switchboard/web/github_issues_api.py switchboard/src/switchboard/app.py switchboard/src/switchboard/web/api.py switchboard/src/switchboard/web/models.py switchboard/web-ui/openapi.json switchboard/tests/test_rule_of_two.py switchboard/tests/e2e/m4g_harness.py switchboard/tests/e2e/test_m4g_harness_smoke.py switchboard/tests/e2e/test_m4g_discovery.py switchboard/tests/e2e/artifacts/m4g_discovery.e2e.json
git commit -m "feat(switchboard): M4G world, app wiring and keyset discovery passes that resume and never skip

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 7: Admission: provenance, capacity, Start, manual pick, the brief

**Files:**
- Modify: `switchboard/src/switchboard/github_issues/intake.py` (fenced T7: `_consider`, `_admit`, `start_issue`, `deliver`), `github_issues/records.py` (fenced), `web/github_issues_api.py` (fenced: start, deliver), `web/models.py` (fenced), `web-ui/openapi.json`
- Modify: `switchboard/tests/e2e/m4g_harness.py` (fenced T7: `start(issue)`, `paste(ref)`, `race(*actions)` built on `hold`)
- Create (E2E, first): `switchboard/tests/e2e/test_m4g_intake.py`, `test_m4g_brief.py`, artifacts `m4g_intake.e2e.json`, `m4g_brief.e2e.json`

**Interfaces:**
- Produces: `GitHubIssuesIntake.start_issue(node_id) -> str` (`Conflict` when the row is not `needs_confirmation`/`waiting_slot`); `deliver(ref, *, start, via) -> str`; `records.open_count(core)`; `POST /api/github-issues/issues/{node_id}/start` (409 wrong state or no slot; 422 "<reason>; fix: <fix>"); `POST /api/github-issues/deliver {issue, start}`; the notices for `needs_confirmation` and `refused` (once per issue per reason, `notified_json`).
- Consumes: T3 (`capture`, `label_added_by`, `parse_issue_ref`), T6.

Behaviour (spec §5): provenance from the newest `labeled` event (fail closed), `max_open` counted **inside** `poll_lock`, the manual pick (no label or assignee needed; the repo must be enabled), adoption on the `task_sources` `IntegrityError`. Start and the manual pick hold `poll_lock` (§5.5).

**Failure modes / failing tests** (E2E first, through the poll, the routes and the Planner prompt):
- `test_m4g_intake.py`:
  1. `test_operator_label_admits_one_task_and_plan_step`;
  2. `test_replay_creates_nothing`;
  3. `test_integrity_error_adopted` → a crash injected between admission and `gh_issues.task_id` → the next poll records it; no second task;
  4. `test_label_by_other_needs_confirmation_one_notice_then_start`;
  5. `test_events_too_long_or_unreadable_needs_confirmation`;
  6. `test_full_slot_waits_oldest_first` → `max_open: 1`; the second issue waits until the first is cancelled;
  7. `test_manual_pick_disabled_repo_422_with_fix`, `test_manual_pick_admits_without_label`, `test_manual_pick_respects_max_open`;
  8. `test_start_wrong_state_409`;
  9. **`test_race_start_poll_manual_pick_one_task`** → `race(start(i), poll(), paste(i))` with the first call held on GitHub → exactly one task; the others see it (409 "already started", or the existing task);
  10. **`test_race_two_issues_last_slot`** → `max_open: 1`, two issues admitted by a poll and a Start at once → one task, one `waiting_slot`;
  11. `test_operator_login_unset_uses_gh_login`;
  11a. **`test_failed_later_page_replay_no_duplicate_tasks`** → `max_open: 20`, 120 labelled issues by the operator, page 2 fails once after page 1's issues were admitted → `POST /poll` again → the page is replayed; no issue lost (120 rows), exactly 20 tasks, `task_sources` has no duplicate;
  11b. **`test_equal_timestamp_backlog_admitted_over_restart`** → 201 issues with one `updated_at`, `restart()` between bounded passes → all 201 rows, exactly `max_open` tasks, the rest `waiting_slot`, no task twice.
- `test_m4g_brief.py`:
  12. `test_prompt_has_issue_text_only_in_untrusted_fence` (an injected `<<<END DATA …>>>` neutralised);
  13. `test_hidden_html_comment_absent_and_noted`;
  14. `test_drive_by_and_own_comments_omitted`;
  15. `test_plan_run_is_read_only`.

- [ ] **Step 1: Write the scenarios and the harness helpers.**
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/e2e/test_m4g_intake.py tests/e2e/test_m4g_brief.py -q`. Expected: FAIL (rows stay `new`, routes 404; the T6 world and `POST /poll` already exist, so the scenarios run and fail on outcomes).
- [ ] **Step 3: Implement** admission, the routes and the notices; regenerate `openapi.json`.
- [ ] **Step 4: Write the artifacts and check they are stable**, then `uv run pytest -q` (T6's `m4g_discovery` must not change). Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/github_issues/intake.py switchboard/src/switchboard/github_issues/records.py switchboard/src/switchboard/web/github_issues_api.py switchboard/src/switchboard/web/models.py switchboard/web-ui/openapi.json switchboard/tests/e2e/m4g_harness.py switchboard/tests/e2e/test_m4g_intake.py switchboard/tests/e2e/test_m4g_brief.py switchboard/tests/e2e/artifacts/m4g_intake.e2e.json switchboard/tests/e2e/artifacts/m4g_brief.e2e.json
git commit -m "feat(switchboard): M4G admission with label provenance, capacity, Start and manual pick under one lock

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 8: Doctor and CLI status

**Files:**
- Modify: `switchboard/src/switchboard/doctor.py` (`github_issues_checks`, fenced), `switchboard/src/switchboard/github_cli.py` (`switchboard github issues status`, fenced)
- Create (E2E, first): `switchboard/tests/e2e/test_m4g_doctor.py`, artifact `m4g_doctor.e2e.json`

**Interfaces:**
- Produces: `async def github_issues_checks(config: Config, *, api: IssuesApi | None) -> list[Check]` and the `github issues status` subcommand (exit 0 when every line is ok, 1 otherwise).
- Consumes: T2 (`repo_meta`, `label_exists`, `user_exists`).

Doctor lines (spec §10.4):
- `github issues`: off, or on with the repo count;
- per repo: `issues` (`has_issues`), `label` (exists), `permissions` (`pull` true; issue write when known, otherwise a warning naming "Issues: read and write"), `base` (`default_branch` equals the repo's base);
- `github issues operator` (`GET /users/{login}`).

The CLI prints the same lines plus the last poll, the backoff or auth pause and the failed ops, read from `kv` and `gh_issue_ops` (a read-only database open, as doctor does).

**Failure modes / failing tests** (E2E first, through `run_cli` on M4's `World` with `fake_gh` states):
1. `test_off_reports_off`;
2. `test_has_issues_false_fails_with_fix`;
3. `test_missing_label_fails`;
4. `test_unknown_operator_login_fails`;
5. `test_permissions_unknown_warns_with_permission_name`;
6. `test_base_differs_warns_closes_wont_close`;
7. `test_cli_exit_codes` → 0 all ok, 1 on any failure;
8. `test_cli_never_prints_token` → a `ghp_` canary in the env and the fake's stderr is absent from stdout and stderr.

- [ ] **Step 1: Write the scenarios.**
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/e2e/test_m4g_doctor.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Write the artifact and check it is stable**, then `uv run pytest tests/e2e/test_m4g_doctor.py tests/test_doctor.py -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/doctor.py switchboard/src/switchboard/github_cli.py switchboard/tests/e2e/test_m4g_doctor.py switchboard/tests/e2e/artifacts/m4g_doctor.e2e.json
git commit -m "feat(switchboard): M4G doctor lines and switchboard github issues status

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 9: Orchestrator tool and snapshot

**Files:**
- Modify: `switchboard/src/switchboard/orchestrator/tools.py`, `policy.py`, `prompt.py` (fenced): `deliver_github_issue(issue: str, start: bool = False)`
- Modify: `switchboard/src/switchboard/core/snapshot.py` (fenced): `github_issues: {open, max_open, waiting, needs_you}`
- Create (E2E, first): `switchboard/tests/e2e/test_m4g_orchestrator.py`, artifact `m4g_orchestrator.e2e.json`

**Interfaces:**
- Produces: the tool (it calls T7's `deliver` under `poll_lock`) and the snapshot key.
- Consumes: T7.

**Failure modes / failing tests** (E2E first, through an orchestrator wake):
1. `test_idle_wake_only_drafts` → `start=true` in a `run_idle` wake → a draft, no plan step;
2. `test_user_wake_starts`;
3. `test_snapshot_counts` → `open`, `max_open`, `waiting`, `needs_you` match the rows, as `owner/repo#N` labels only;
4. `test_no_issue_text_in_wake_or_snapshot` → a canary in the issue body is absent from both.

- [ ] **Step 1: Write the scenarios.**
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/e2e/test_m4g_orchestrator.py -q`. Expected: FAIL (unknown tool).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Write the artifact and check it is stable**, then `uv run pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/orchestrator/tools.py switchboard/src/switchboard/orchestrator/policy.py switchboard/src/switchboard/orchestrator/prompt.py switchboard/src/switchboard/core/snapshot.py switchboard/tests/e2e/test_m4g_orchestrator.py switchboard/tests/e2e/artifacts/m4g_orchestrator.e2e.json
git commit -m "feat(switchboard): M4G deliver_github_issue and the orchestrator snapshot

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 10: Poll resilience: backoff, rate limits, the 401 pause

**Files:**
- Modify: `switchboard/src/switchboard/github_issues/intake.py` (fenced T10: the error handling around a poll, `PollStatus` in `kv['github_issues.poll']`, the auth fingerprint)
- Modify: `switchboard/tests/e2e/m4g_harness.py` (fenced T10: `touch_hosts_yml()`)
- Create (E2E, first): `switchboard/tests/e2e/test_m4g_resilience.py`, artifact `m4g_resilience.e2e.json`

**Interfaces:**
- Produces: `PollStatus` (`last_ok_at`, `last_error`, `failures`, `backoff_until`, `rate_remaining`, `rate_reset_at`, `auth_failed_fingerprint`, `gh_login`, `operator_login`); the notice once per auth pause.
- Consumes: T6.

Behaviour (spec §2.3, §3): `RateLimited` holds the saved pass until `max(reset_at, now + backoff)`; `Unavailable` backs off `poll_seconds × 2^(n−1)` up to 30 minutes; `AuthError` records the `os.stat` fingerprint of `<gh_config_dir>/hosts.yml` (inode, size, mtime_ns, or "absent") and pauses until it changes or `POST /poll`. Core never opens the file.

**Failure modes / failing tests** (E2E first, through the poll and `GET /api/github-issues`):
1. `test_primary_rate_limit_holds_pass_until_reset`;
2. `test_secondary_rate_limit_waits_retry_after`;
3. `test_three_5xx_backoff_60_120_240`;
4. `test_401_pauses_one_notice_fingerprint_resumes` → `hosts.yml` is never opened (a patched `open` asserts it);
5. `test_force_poll_lifts_pause_for_one_try`;
6. `test_token_canary_nowhere` → after the 401 rows, no event, row, log or `/api/github-issues` answer contains the fake's `ghp_` canary.

- [ ] **Step 1: Write the scenarios.**
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/e2e/test_m4g_resilience.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Write the artifact and check it is stable**, then `uv run pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/github_issues/intake.py switchboard/tests/e2e/m4g_harness.py switchboard/tests/e2e/test_m4g_resilience.py switchboard/tests/e2e/artifacts/m4g_resilience.e2e.json
git commit -m "feat(switchboard): M4G poll backoff, rate-limit waits and the 401 pause

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 11: Lifecycle: the identity refresh and Start's re-read

**Files:**
- Modify: `switchboard/src/switchboard/github_issues/intake.py` (fenced T11: `_refresh_tracked`, `_refresh_waiting`, change detection, Start's and the manual pick's re-read), `github_issues/records.py` (fenced: `tracked_rows`, `waiting_rows`, `mark_detached_tx`, `refreshed_at`)
- Modify: `switchboard/tests/e2e/m4g_harness.py` (fenced T11: `close`, `unassign`, `unlabel`, `transfer`, `edit_body`)
- Create (E2E, first): `switchboard/tests/e2e/test_m4g_lifecycle.py`, artifact `m4g_lifecycle.e2e.json`

**Interfaces:**
- Produces: the refresh of spec §2.4 (20 tracked and 20 waiting rows per poll, least recently refreshed first; the answer table there), the banners' fields (`changed_at`, `changes`, `detached`), and `start_issue`/`deliver` re-reading the issue before admitting (409 with the reason; the row `closed`).
- Consumes: T7, T10 (the refresh's errors go through T10's handling).

**Failure modes / failing tests** (E2E first, through the poll, `GET /api/tasks/{id}` and Start):
1. `test_closed_unassigned_unlabelled_transferred_each_banner` → four issues admitted; after capture one is closed, one unassigned, one unlabelled, one transferred. The real filtered list omits all four, yet each task shows its `detached` reason and its delivery goes on;
2. `test_body_edit_changed_banner_once`;
3. **`test_closed_while_awaiting_confirmation_then_start_admits_nothing`** → Start → 409 "is closed on GitHub", no task, the row `closed`;
4. `test_unlabelled_while_waiting_leaves_needs_you`;
5. `test_transferred_while_waiting_closed_with_target`;
6. `test_refresh_is_bounded_and_rotates` → 45 tracked rows → 20 per poll, all refreshed within 3 polls;
7. `test_refresh_rate_limited_keeps_order`.

- [ ] **Step 1: Write the scenarios.**
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/e2e/test_m4g_lifecycle.py -q`. Expected: FAIL (no banner, Start admits).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Write the artifact and check it is stable**, then `uv run pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/github_issues/intake.py switchboard/src/switchboard/github_issues/records.py switchboard/tests/e2e/m4g_harness.py switchboard/tests/e2e/test_m4g_lifecycle.py switchboard/tests/e2e/artifacts/m4g_lifecycle.e2e.json
git commit -m "feat(switchboard): M4G refresh of tracked and waiting issues by identity, and Start re-reads the issue

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 12: The outbox: journal, complete search, budget, Retry, the closing line

**Files:**
- Create: `switchboard/src/switchboard/github_issues/outbox.py`
- Modify: `switchboard/src/switchboard/github_issues/source.py` (fenced T12: `closing_reference`), `app.py` (fenced T12: construct the outbox; the pump runs after each poll under `poll_lock`; `app.state.github_issues_outbox`), `web/github_issues_api.py` (fenced: `POST /api/github-issues/ops/{op_id}/retry`), `web/models.py` (fenced: `GitHubIssueOpOut`, `GitHubIssueLinkOut`, `TaskDetailOut.github_issue`), `web/api.py` (fenced: the task detail field), `web-ui/openapi.json`
- Modify: `switchboard/tests/e2e/m4g_harness.py` (fenced T12: `pump()`, `ops()`, `comments_on(issue)`, `retry(op)`)
- Create (E2E, first): `switchboard/tests/e2e/test_m4g_writeback.py`, artifact `m4g_writeback.e2e.json`

**Interfaces:**
- Produces:

```python
@dataclass(frozen=True)
class OpRow:
    id: str; node_id: str; task_id: str; kind: str; milestone: str; op_key: str
    state: str; attempts: int; posts: int; next_attempt_at: str | None
    reconcile: dict | None; receipt: dict | None; error: str | None

class GhIssueOutbox:
    BACKOFF_MINUTES = (1, 2, 4, 8, 16)
    MAX_POSTS = 6                     # per budget; Retry gives a fresh budget
    SEARCH_PAGES_PER_PUMP = 3
    def __init__(self, core: Core, config: Config, *, clock, dashboard_url: str) -> None: ...
    def derive(self) -> int: ...                       # INSERT … ON CONFLICT(op_key) DO NOTHING
    async def pump(self, api: IssuesApi) -> int: ...   # caller holds poll_lock
    def retry(self, op_id: str, *, by: str) -> OpRow: ...   # failed -> pending; attempts 0; posts kept

def ops_for_task(core: Core, task_id: str) -> list[OpRow]: ...

# source.py (fenced T12)
async def closing_reference(self, task: Task, *, draft_not_approved: bool) -> tuple[str, int] | None:
    """Re-reads the issue by identity (spec §6.5): ("Closes", n), ("Refs", n), or None."""
```

- Consumes: T4 (`desired_ops`, `marker`, `render_comment`), T5 (the `closing_reference` call in `body_rows`), T7.

Rules (spec §6.2):
- `posts` rises, in the transaction that sets `attempted`, before each POST.
- **When `posts > 0`, a complete search comes before any POST**, in any state: `attempted`, `uncertain`, or `pending` after Retry. The search reads every page of the issue's comments since `created_at − 1 min` until a short page, at most 3 pages per pump, and saves its place in `reconcile_json`. While it is incomplete the op stays `uncertain` and nothing is posted.
- Found on the gh login's comment → `succeeded`. Found only on another login's → `failed` "marker on a foreign comment". Complete and absent → POST if the op has budget and is still wanted.
- After the 6th POST, a lost answer stays `uncertain`; only a complete absent search makes it `failed`.
- Retry: `failed` → `pending`, `attempts` 0, `posts` kept.
- `AuthError`, `RateLimited` and `Unavailable` propagate to the poller's handling (T10); a saved search keeps its place.

**Failure modes / failing tests** (E2E first, through the plan gate, the publish step, `world.pump()`, the retry API and `world.restart()`):
1. `test_plan_approved_one_comment_with_marker`;
2. `test_pr_body_first_line_closes_once_summary_broken` → `Closes #12` once, first; the plan summary's `Fixes #7` broken;
3. `test_pr_opened_one_comment`;
4. **`test_transferred_before_publication_no_closing_line`** → the issue is transferred after the plan gate → the PR body has no `Closes`/`Refs` line aimed at #12, and the row is detached;
5. `test_publication_read_fails_writes_refs`;
6. `test_timeout_after_post_reconciled_one_comment`;
7. `test_restart_while_attempted_adopted`;
8. **`test_marker_past_third_page_adopted_without_second_post`** → 350 comments, then the lost POST's comment last → two pumps of searching, then `succeeded`; `calls` show one POST;
9. **`test_sixth_post_lost_then_budget_retry_restart_one_comment`** → `fail.issues.post = ["500"] × 5 + ["timeout_after_post"]` → the 6th POST lands on GitHub, its answer lost → `uncertain` (not `failed`). Then `restart()` and `POST …/ops/{id}/retry` (409 if not `failed`; the op settles by search either way) → exactly one comment on the issue and one `succeeded` op;
10. `test_six_definite_failures_failed_then_retry_succeeds`;
11. `test_marker_on_foreign_comment_fails_not_reposted`;
12. `test_not_approved_draft_refs_and_comment`;
13. `test_cancel_after_approval_one_stopped_comment`;
14. `test_base_not_default_wont_close_comment`;
15. `test_forbidden_stays_empty`.

- [ ] **Step 1: Write the scenarios and the harness helpers.**
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/e2e/test_m4g_writeback.py -q`. Expected: FAIL (no ops, `Refs` fallback).
- [ ] **Step 3: Implement** the outbox, `closing_reference`, the wiring and the routes; regenerate `openapi.json`.
- [ ] **Step 4: Write the artifact and check it is stable**, then `uv run pytest -q`. Expected: PASS (`m4g_closing_words` unchanged).
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/github_issues/outbox.py switchboard/src/switchboard/github_issues/source.py switchboard/src/switchboard/app.py switchboard/src/switchboard/web/github_issues_api.py switchboard/src/switchboard/web/models.py switchboard/src/switchboard/web/api.py switchboard/web-ui/openapi.json switchboard/tests/e2e/m4g_harness.py switchboard/tests/e2e/test_m4g_writeback.py switchboard/tests/e2e/artifacts/m4g_writeback.e2e.json
git commit -m "feat(switchboard): M4G comment outbox with complete searches before any resend, and the live closing line

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 13: The outbox in the daemon: kicks, shared pauses, competing changes

**Files:**
- Modify: `switchboard/src/switchboard/github_issues/outbox.py` (fenced T13: the compare-and-set on `(id, state, posts)` after every call, obsolete-op handling), `github_issues/source.py` (fenced: `on_delivered` kicks the pump), `app.py` (fenced T13: the kick; the pump obeys the poller's backoff and auth pause)
- Modify: `switchboard/tests/e2e/m4g_harness.py` (fenced T13: `cancel(task)`, `held(call)` context)
- Create (E2E, first): `switchboard/tests/e2e/test_m4g_writeback_daemon.py`, artifact `m4g_writeback_daemon.e2e.json`

**Interfaces:**
- Produces: the competing-change rules of spec §6.2. After every GitHub call the pump re-reads the op and the workflow:
  - a found or returned comment → `succeeded`, always;
  - nothing found and the op no longer wanted (a cancel or take-over made `pr_opened` obsolete, or the issue was transferred) → `skipped`, never a new POST.
- Consumes: T11 (transfer detection), T12.

**Failure modes / failing tests** (E2E first, through `on_delivered`, the pump and the engine's cancel, interleaved with `hold`):
1. `test_github_down_delivery_still_delivered_ops_sent_later`;
2. `test_auth_pause_stops_pump_and_resumes`;
3. **`test_cancel_while_search_held_existing_comment_settled`** → the lost POST's comment is on GitHub; the search is held; the delivery is cancelled; release → `succeeded`, no new POST;
4. **`test_cancel_while_search_held_nothing_found_skipped`** → the same without the comment → `skipped`, no POST; the `stopped` op is derived;
5. **`test_transfer_while_search_held_skipped`** → a refresh marks the issue transferred while the search is held → `skipped`, no POST;
6. `test_telegram_texts_exact` → the plan-gate head `🧭 GitHub issue acme/web#12 · delivery` and M4's "PR opened" notice, nothing else.

- [ ] **Step 1: Write the scenarios.**
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/e2e/test_m4g_writeback_daemon.py -q`. Expected: FAIL (a POST after cancel; no kick).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Write the artifact and check it is stable**, then `uv run pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/github_issues/outbox.py switchboard/src/switchboard/github_issues/source.py switchboard/src/switchboard/app.py switchboard/tests/e2e/m4g_harness.py switchboard/tests/e2e/test_m4g_writeback_daemon.py switchboard/tests/e2e/artifacts/m4g_writeback_daemon.e2e.json
git commit -m "feat(switchboard): M4G outbox kicks, shared pauses, and no obsolete comment after a cancel or transfer

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 14: Dashboard, with its browser flow first

**Files:**
- Create (E2E, first): `switchboard/web-ui/e2e/m4g.spec.ts`, `switchboard/web-ui/playwright.m4g.config.ts`, `switchboard/tests/e2e/m4g_server.py`, artifact `switchboard/tests/e2e/artifacts/m4g_browser.e2e.json`
- Modify: `switchboard/web-ui/package.json` (`"e2e:m4g": "npm run build && playwright test -c playwright.m4g.config.ts"`), `switchboard/tests/e2e/m4g_harness.py` (a fenced browser-world block)
- Modify (web-ui, mirroring M4L Task 12): the Settings page (`GitHubIssuesCard`), the inbox items, `TaskDetail`, `PlanPage`, `NewTask`; the generated API types; vitest tests beside each component

**Interfaces:**
- Produces:
  - `GitHubIssuesCard`: "signed in as sb-bot, operator mustafa", the repos with their doctor results, last poll, backoff or auth pause, the fix line when off, "Poll now";
  - inbox items: "acme/web#12 labelled by alice — Start", and refused issues with their fix;
  - TaskDetail: "From GitHub acme/web#12", the changed and detached banners, a row per op with Retry when `failed`;
  - PlanPage: the same banner;
  - NewTask: a "From GitHub issue" tab with the paste field.
- Consumes: T7, T11, T12 (the routes and fields).

Browser flow (spec §12), at phone and laptop viewports:
1. Settings shows "signed in as sb-bot, operator mustafa".
2. The inbox shows "acme/web#2 labelled by alice — Start".
3. Start → the plan gate.
4. Approve → the task shows "From GitHub acme/web#2" and the comment row "plan approved · succeeded".
5. After the scripted delivery, the PR link.

Failure cases first: Start on a full slot shows the 409 text; Start on an issue closed since it was listed shows "is closed on GitHub"; a pasted URL from a disabled repo shows the fix. Output: screenshots `m4g-inbox.png` and `m4g-task.png`, and `m4g_browser.e2e.json` (the visible texts per step, aliased).

**Failure modes / failing tests** (vitest, written with the flow):
1. the card renders the off state with the fix line, and the auth pause with its fix;
2. Start shows the 409 and 422 texts as given;
3. a `failed` op row shows Retry; other states do not;
4. the banner shows the change parts and the "Request changes" hint, and the detached reason;
5. the paste tab refuses an empty field and shows the 422 text;
6. no issue title or body is rendered as HTML (text only).

- [ ] **Step 1: Write the browser flow, the server and the vitest tests.**
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard/web-ui && npm test; npm run e2e:m4g`. Expected: FAIL (no card, no inbox item).
- [ ] **Step 3: Implement** the components.
- [ ] **Step 4: Run.** Run: `cd switchboard/web-ui && npm test && npm run build && npm run e2e:m4g` (once with `SWITCHBOARD_UPDATE_ARTIFACTS=1`, then twice without). Expected: PASS, artifact stable.
- [ ] **Step 5: Commit**

```bash
git add switchboard/web-ui/src switchboard/web-ui/e2e/m4g.spec.ts switchboard/web-ui/playwright.m4g.config.ts switchboard/web-ui/package.json switchboard/tests/e2e/m4g_server.py switchboard/tests/e2e/m4g_harness.py switchboard/tests/e2e/artifacts/m4g_browser.e2e.json
git commit -m "feat(switchboard): M4G dashboard with its phone and laptop browser flow

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 15: Docs, config examples, live checklist, execution record

**Files:**
- Modify: `switchboard/README.md` (a "GitHub issues" section: enabling a repo, the label and assignee rule, provenance and Start, the three comments, `Closes #N`, the `github_refs` refusal for every delivery, the open questions' current picks).
- Modify: `switchboard/deploy/README.md` (the M4G upgrade: migration 11 or the number taken, the token's "Issues: read and write" permission, the doctor lines).
- Modify: `switchboard/config.example/switchboard.yaml` (the `github_issues:` block with defaults) and `switchboard/config.example/repos.yaml` (`github_issues: true` on the example repo).
- Modify:
  - `docs/superpowers/specs/2026-10-01-switchboard-roadmap.md` (an M4G "As built");
  - `docs/superpowers/plans/README.md` (the execution record link; the migration number actually taken);
  - follow-up `010` (status `shipped (M4G, PR #n)`), follow-up `011` (a line saying the GitHub part of its mapping is done), and the follow-ups index;
  - `docs/superpowers/ledger.md` (M4G actuals against this estimate, the gap and its cause).
- Create: `docs/superpowers/plans/2026-10-07-switchboard-m4g-github-issues-intake-execution.md`
- Create: `switchboard/tests/test_docs_m4g.py`, `switchboard/tests/live/test_m4g_live.py` (opt-in `-m live`; spec §13 items 1–10; results recorded in the execution record with real output, never invented)

Docs guards (the failing tests):

```python
# switchboard/tests/test_docs_m4g.py
from pathlib import Path

from switchboard.config import GitHubIssuesSettings

ROOT = Path(__file__).resolve().parents[1]


def test_config_example_documents_github_issues():
    s = (ROOT / "config.example" / "switchboard.yaml").read_text()
    assert "github_issues:" in s
    for key in GitHubIssuesSettings.model_fields:
        assert key in s, key
    assert "github_issues: true" in (ROOT / "config.example" / "repos.yaml").read_text()


def test_readme_states_the_rules():
    text = (ROOT / "README.md").read_text()
    for needle in ("github_issues: true", "Closes #", "Refs #", "github_refs",
                   "needs confirmation", "operator_login"):
        assert needle in text, needle


def test_deploy_readme_covers_the_upgrade():
    text = (ROOT / "deploy" / "README.md").read_text()
    for needle in ("migration 11", "Issues: read and write", "github issues"):
        assert needle in text, needle
```

The execution record has the M4R record's shape: the branch and commits per wave; what was built per task; the "code wins" mapping; the migration number actually taken; deviations and why; the wave review and the final review with their fix rounds; the live checklist results, **pending the operator** until run; open items; the post-implementation cleanup proposal.

- [ ] **Step 1: Write the failing docs guards.** Run: `cd switchboard && uv run pytest tests/test_docs_m4g.py -q`. Expected: FAIL.
- [ ] **Step 2: Write the docs** (command-first, short, like the existing READMEs).
- [ ] **Step 3: Final verification** (from `switchboard/`):
  - `uv run pytest -q && uv run ruff check . && uv run ruff format --check .`;
  - `cd web-ui && npm test && npm run build && npm run e2e:m4l && npm run e2e:m4g`;
  - `uv run switchboard openapi --out "$TMPDIR/m4g-openapi.json" && diff "$TMPDIR/m4g-openapi.json" web-ui/openapi.json` (no output);
  - `uv run pytest tests/e2e -q` twice (artifacts stable).
- [ ] **Step 4: Commit**

```bash
git add switchboard/README.md switchboard/deploy/README.md switchboard/config.example switchboard/tests/test_docs_m4g.py switchboard/tests/live/test_m4g_live.py docs/superpowers/specs/2026-10-01-switchboard-roadmap.md docs/superpowers/plans/README.md docs/superpowers/followups docs/superpowers/ledger.md docs/superpowers/plans/2026-10-07-switchboard-m4g-github-issues-intake-execution.md
git commit -m "docs(switchboard): M4G GitHub issues docs, config examples, live checklist and execution record

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

## M4 and M4L interfaces this plan relies on (the code wins)

| name (file) | used by | if it differs |
|---|---|---|
| `IntakeSource`, `SOURCES`, `register_source`, `unregister_source`, `admit_delivery`, `Brief.source` (`workflow/intake.py`) | T1, T5, T6, T7 | find where `admit_delivery` sets `linear_id` and add `github_issue` beside it |
| `agent_title`, `LINEAR_IDENTIFIER_RE` (`core/models.py`) | T1 | keep the Linear branch first; add the GitHub branch after it |
| `BRIEF_LABELS`, `brief_fence`, `FIXUP_KINDS["linear_refs"]` (`workflow/prompting.py`) | T1, T5 | add the new keys beside the Linear ones, each in its own fence |
| `neutralise`, `_fenced`, `BodyInputs`, `render`, `title` (`workflow/body.py`) | T1, T4, T5 | the public `fenced` wraps whatever the private helper is called |
| `body_rows`, `linear_identity` (`workflow/publication.py`) | T5, T12 | add `github_issue_identity` beside `linear_identity`; `body_rows` asks the registered source for `closing_reference` (async; if `body_rows` is sync, `PublishStep` resolves it first and passes it in) |
| `FreezeRefusal`, `commit_messages`, `other_linear_refs` (`workflow/gitops.py`) | T5 | `other_github_closes` mirrors `other_linear_refs` |
| the M4L wave-1 fix (7a) freeze block (`workflow/core_steps.py`) | T5 | the GitHub check goes after it, outside its `if` |
| `GitHubAuth`, `github_auth`, `TOKEN_ENVS`, `Runner`, `run_cmd` (`core/github.py`) | T2, T6 | reuse; never read the token |
| `_gh`, `gh_json_strict`, `gh_login`, `GhUncertain`, `LOGIN_RE` (`workflow/github_pr.py`) | T2 | `IssuesApi._call` follows `_gh`; `viewer_login` calls `gh_login` |
| the plan-gate head `🧭 {agent_title(task)} · delivery` (`channels/render.py`) | T5, T13 | if the head no longer comes from `agent_title`, T5 adds the GitHub branch where the Linear one is |
| `linear/intake.py` (`poll_lock`, `_discover` and its saved `_Pass`, `_refresh_tracked`, `_refresh_waiting`), `linear/outbox.py` (its lock, reconcile before send), `linear/records.py`, `linear/writeback.py` | T4, T6, T7, T11, T12, T13 | patterns only; no edit to `linear/` |
| `World`, `run_cli` (`tests/e2e/m4_harness.py`), `LinearWorld` (`tests/e2e/m4l_harness.py`) | T5, T6, T8 (and every task that appends to `m4g_harness.py`) | subclass M4's `World`; never edit the other harnesses |
| `fake_gh.py` state file, `fail`, `forbidden` | T2 (and every E2E task through it) | add the issue keys in one fenced block |
| `SOURCE_NAMES`, `app_sources`, `test_tracker_tokens_never_reach_a_worker` (`tests/test_rule_of_two.py`) | T6 | add `github_issue` wherever the M4S test lists sources |
| `MIGRATIONS`, latest version 10 (`core/migrations.py`) | T1 | take the next free version; record it |

## Spec points found inexact against the code, and how this plan resolves them

1. **Wave dependency bug in the draft.** The draft's T4 (wave 1) used `body.fenced`, but its T5 (also wave 1) was the task that made `body._fenced` public, so two wave-1 tasks depended on each other. **The rename moves to T1 (wave 0):** T1 adds a public `body.fenced` that wraps `_fenced`. `_fenced` is not deleted; its existing callers are left alone. No wave-1 task now depends on another wave-1 task.
2. **The `github_refs` freeze placement.** On `main` the Linear commit-message check sits inside `if view.task.linear_id:` in `core_steps.py` (the M4L wave-1 fix 7a fence, around lines 415–433). The GitHub check must run for **every** delivery (G18b), so T5 places it **after** the Linear check and **outside** that `if`. The slug comes from `RepoConfig.github`; when a repo has no slug, every closing-keyword match counts as "other" (spec Assumption 7).
3. **Reuse, don't duplicate.** `viewer_login` reuses `github_pr.gh_login`; the `gh api` wrapper follows the `_gh` and `gh_json_strict` patterns and the `Runner` type; `GhUncertain` is the model for `Uncertain`. The draft described these as new code.
4. **Migration number.** 11 is the next free number on `main` at `67fa3c9`. The drafts for follow-ups 007 and 008 may also want 11. The plan says "11, or the next free version when the build starts; the code wins", and T15 records the number taken.
5. **Commit trailer.** `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>` (as the draft had); M4L's and M4R's `(1M context)` form is not used.
6. **Follow-up 011.** T15 adds a line to 011 saying the GitHub part of its mapping is done. The docs PR that added this plan did not touch 011.
7. **The plan-gate head.** The draft said T5 changes `channels/render.py` so the head reads "Plan for GitHub issue o/r#12". On `main` the head is built from `agent_title` (`🧭 {agent_title(task)} · delivery`), so T1's `agent_title` branch already gives "🧭 GitHub issue acme/web#12 · delivery". T5 adds a pin test and edits `render.py` only if the head stops coming from `agent_title`; the E2E Telegram expectation uses the real head.
8. **The M4S tracker-token test needs the source's name.** `test_every_registered_source_is_in_the_tracker_test` compares registered sources with `SOURCE_NAMES`, so the new source must be added there. The draft assumed the test covered it "automatically"; T6 adds it in a fenced block.

## Decisions made in this plan (not fixed by the spec)

- **File names** follow M4L: `…-m4g-github-issues-intake-design.md` and `…-m4g-github-issues-intake.md` (the draft had `…-m4g-github-issues-design.md`).
- **T1 owns the `body.fenced` rename** (correction 1).
- **Migration number 11** (correction 4).
- **One `IssuesApi._call` for every call**, so the classification and the one-mutation rule live in one place and one test file.
- **The poller owns pauses and backoff for the outbox too.** `AuthError`, `RateLimited` and `Unavailable` from the pump propagate to the poller, which records them in one `github_issues.poll` status; there is one pause, not two.
- **The fingerprint is `os.stat` only** (inode, size, mtime_ns): enough to see `switchboard github login` rewrite `hosts.yml`, and it never opens the file.
- **`commit_messages` may be hoisted** above the Linear `if` (inside T5's fence) so both checks share one git call, provided M4L's behaviour stays byte-identical.
- **A transferred issue gets no closing line at all**, and its unsent `pr_opened` op is `skipped`, because the number no longer points at it. Publication re-reads the issue itself (`closing_reference`), so a transfer the refresh has not seen yet is still caught; a failed re-read writes `Refs`, never `Closes`.
- **Keyset discovery** (review, correction cycle 1): REST page numbers over a fixed `since` can skip an issue for good when another changes mid-pass, so passes move a keyset and save themselves after every page, like M4L's `_discover` saves its GraphQL cursor (spec §2.2).
- **A complete search before any resend** (review): a bounded search followed by a POST could post twice; `posts` survives Retry, and a spent budget with a lost answer stays `uncertain` until a complete search settles it (spec §6.2).
- **The identity refresh** (review): the pickup query cannot report closed, unlabelled, unassigned or transferred issues, so tracked and waiting rows are re-read by slug and number, and Start re-reads before admitting (spec §2.4, §5.3).
- **Test-first order** (review): the world and the real entry points come in T6, before the behaviour they drive. Each behaviour task writes its E2E first ("Test-first map"), and the former E2E-only tasks are folded into the behaviour tasks that own their scenarios, so the count stays 15.

## Self-review

**Spec coverage (acceptance criteria → tasks).**
- AC1 → T6 (discovery, replay), T7 (one task, adoption, races);
- AC2 → T7 (needs confirmation, Start), T11 (Start re-reads; a closed waiting issue admits nothing);
- AC3 → T6 (a disabled repo is never called), T7 (the manual pick refused with the fix);
- AC4 → T3, T7 (`m4g_brief`);
- AC5 → T12 (complete search, budget, Retry, restart), T13 (competing cancel and transfer);
- AC6 → T5 (the line, the fallback), T12 (`Closes`/`Refs`, transfer before publication);
- AC7 → T5 (`m4g_closing_words`: `Fixes #12, #7`, `Fixes #12 and acme/other#7`, whole numbers);
- AC8 → T10 (poll backoff, pauses), T13 (write-back outage and shared pauses);
- AC9 → T2 (errors), T6 (the M4S canary test), T8 (CLI), T10 (events, rows, API);
- AC10 → T5–T14: every E2E task writes its `m4g_*.e2e.json` and runs it twice.

Spec sections → tasks:
- §1–§2 → T2, T6, T10, T11;
- §3 → T2, T6, T8, T10;
- §4 → T1, T3, T7, T11;
- §5 → T7, T9, T11;
- §6 → T4, T5, T12, T13;
- §7 → T2, T3, T5;
- §8 → T1;
- §9 → T1, T15;
- §10 → T6, T7, T8, T9, T12, T14;
- §11 → T6, T11, T12, T13;
- §12 → the "Test-first map" (scenario 1 T5, 2 T6, 3–4 T7, 5 T11, 6 T10, 7 T12, 8 T13, 9 T8 and T9, browser T14);
- §13 → T15;
- §14 → the shared-files table;
- §15 → Review Focus;
- §16 → T15 (roadmap, follow-ups).

Every G1–G20 maps to at least one of these sections. Follow-up 010's I1–I5:
- I1 → T1, T3, T6, T7;
- I2 → T4, T5, T12, T13;
- I3 → T4, T5;
- I4 → T2, T6, T10;
- I5 → T6, T7, T12.

**Test-first check.** Every non-pure behaviour task (T1 and T5–T14) has a runnable E2E scenario through a real entry point in its Step 1, run to failure in its Step 2, before its implementation step (the "Test-first map"). T1 runs on M4's `World` because the M4G World comes in T6; T5 and T8 do too. The pure modules (T2's classification and fake, T3, T4) keep isolated tests with failure modes first. The competing-action table lists every race scenario and the task that writes it first.

**Placeholder scan.** No "TBD". Code is given for the load-bearing parts: migration 11, `GitHubIssuesSettings` and `RepoConfig.github_issues`, `GITHUB_ISSUE_LABEL_RE`, `body.fenced`, the models and the `IssuesApi` method list, the classification table, the `fake_gh` state keys, `Pass`, `OpSpec`, `OpRow`, `marker()`, the closing-word parser (`_KEYWORD`, `_REF`, `_SEP`, `_clauses`) and the freeze check. Tests are named per failure mode.

**Name consistency.** Source `github_issue`; fence label `brief_github_issue_untrusted`; column `tasks.github_issue`; tables `gh_issues` and `gh_issue_ops`; event subject `gh_issue`; `kv` keys `github_issues.cursor.<alias>`, `github_issues.pass.<alias>`, `github_issues.sweep.<alias>` and `github_issues.poll`; settings `github_issues`; refusal kind `github_refs`; fences `# M4G Task <n>`; artifacts `m4g_*.e2e.json`.

**Task count.** 15 tasks (T1–T15), matching the estimate and the ledger row "M4G GitHub Issues intake | 15".

**Known risks, stated rather than hidden.**
- **No live run behind this plan.** The REST shapes, the `--include` layout on errors, the rate-limit header names, the events endpoint's `actor`, and `Closes #N` on a non-default base come from GitHub's documentation and reasoning, not from a host. Each fails safe: strict parsing fails closed, provenance fails closed to `needs_confirmation`, and the live checklist (T15) runs before first real use.
- **The `github_refs` refusal touches every delivery.** A false positive costs one fix-up run; the parser needs a closing keyword immediately before a reference list, and T5 pins what passes.
- **Residual races the design accepts** (spec §15): a tie group of 50+ changing while it is paged (caught by the hourly sweep), and a comment deleted while a long search is paging (at most one duplicate).
- **The draft was written without being reviewed.** This plan was checked against `main` at `67fa3c9` and lists its corrections above; anything else the build finds goes into the execution record under "code wins".
