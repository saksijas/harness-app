# Switchboard M4G (GitHub Issues Intake) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Tasks in the same wave run in parallel (one subagent each, separate worktrees off the M4G integration branch). Read "Dependency graph and waves" and "Shared files" before dispatching. Start each task as soon as its own dependencies are merged (ledger lesson 4). Brief each agent slim: the shared context, its own task section and the as-built notes, never the whole plan (ledger lessons 7 and 10).

## Estimate (written 2026-10-07, before any work; never edited afterwards)

| | |
|---|---|
| tasks | **15** |
| waves | **6** (w0–w5). Wave 0 is one foundation task (migration 11, settings, the M4 seams, the public `body.fenced`) that everything else needs. |
| wall-clock | **4.5–6h** from the build branch to the final record. That includes a final review (security and product) plus one fix round (~1.5h), and assumes no stalls. |
| basis (ledger "Rates", and the M4L actual of 16 tasks in ≈ 3h50m) | w0: ~25 min (one medium task: one migration, one settings model, five small seams); w1: ~45 min (4 parallel tasks; the `gh api` client and its fake are the largest, M4L-sized); w2: ~50 min (the poller is the biggest task of the milestone, the M4L `linear/intake.py` analogue; the outbox and doctor run beside it); w3: ~45 min (app wiring and the API; T9 merges before T10); w4: ~1h (dashboard plus two E2E batches in parallel); w5: ~35 min (browser flow, then docs and the live-checklist file); final review and one fix round: ~1.5h (M4L needed 65 min for 24 items; budget a little more because the closing-word refusal touches every delivery). The sum is ~5.75h; starting tasks on their own dependencies (lesson 4) and slim briefs (lesson 10) take it into the band. |
| not in the estimate | the live checklist on a scratch repo (spec §13), which needs the operator; stalls from usage limits (~2–3h per overnight run when one happens) |
| weight | 15 tasks out of ~220 project tasks (≈ 7%) |

**Goal:** GitHub issues the operator labels and assigns to themselves (or pastes) in a repo with `github_issues: true` become M4 `deliver` tasks with a brief fenced as untrusted data. Label provenance decides auto-start; anyone else's label needs the operator's Start. Write-back is three exactly-once comments through a journaled outbox, the PR body's Switchboard-written `Closes #N` closes the issue on merge, and no agent text (PR body, commit message, comment) can close any other issue. The gh token stays on the host; no new secret.

**Architecture:**
- A new package `sb/github_issues/` that mirrors `sb/linear/`:
  - `models.py`: `GhIssue`, `GhComment`, `GhLabelEvent`, `RepoMeta`, the error classes;
  - `api.py`: `IssuesApi`, every `gh api` call and the error classification;
  - `brief.py`: pure capture, provenance, hidden-content removal, change parts, ref parsing;
  - `records.py`: `gh_issues` row reads and writes inside `core.tx()`;
  - `writeback.py`: `OpSpec`, `desired_ops`, `marker`, `render_comment`;
  - `outbox.py`: `GhIssueOutbox`, the `gh_issue_ops` journal and reconcile;
  - `intake.py`: `GitHubIssuesSource`, `GitHubIssuesIntake` (the poller).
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
- **Tests (AGENTS.md):** write the failure modes down first, then the failing tests, then the code. E2E is the main mechanism. Unit-level tests only for isolated pure modules (`api` classification, `brief`, `writeback`, the regexes) and the seams, with their failure modes listed before the code. Each E2E scenario writes a deterministic `tests/e2e/artifacts/m4g_*.e2e.json` (ids, node ids and SHAs aliased, no times), rewritten only with `SWITCHBOARD_UPDATE_ARTIFACTS=1`, and is run twice to show it is stable. The clock is injected; no real waiting. The live checklist is opt-in (`-m live`).
- **Shared-file edits are small and fenced** with `# M4G Task <n>` / `# end M4G Task <n>`, only where "Shared files" says.
- **Commands** run from `switchboard/`: `uv run pytest -q`; `uv run ruff check . && uv run ruff format --check .`. Frontend (T11, T14), from `switchboard/web-ui/`: `npm test && npm run build`.
- **Commit trailer** (blank line first): `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **A second delivery, or one admitted without the operator** (T6, T12). Look for:
   - a replayed poll, the cursor overlap or a Start racing a poll creating a second task;
   - a crash between admission and `gh_issues.task_id` not being adopted on the `IntegrityError`;
   - a teammate's label auto-starting;
   - more than 300 label events, or an events error, not failing closed to `needs_confirmation`.
   Expected: adoption on `IntegrityError`, fail-closed provenance; pinned in T6, scenario 1.
2. **An issue closed by mistake** (T5, T13). Look for:
   - `fixes #7` in a commit message, a plan summary, a verdict note or a file path reaching GitHub live;
   - `Closes` on a not-approved draft or with `close_via_pr: false`;
   - `Closes` written twice, or not as the first line;
   - the `github_refs` check inside the Linear-only `if`.
   Expected: T5 pins; scenario 3.
3. **Duplicate comments** (T7, T13). Look for: a lost POST answer re-posted blindly, a restart while `attempted`, re-derivation inserting a second op, a `since` window that skips the comment, a marker on a foreign comment adopted. Expected: T7 pins; scenario 3.
4. **Public-repo injection** (T3, T12). Look for: hidden HTML comments (closed and unclosed), fence delimiters inside the issue, a 5 MB body, 500 comments, drive-by comments, a login named `x (you)`. Expected: T3 pins; scenario 2.
5. **GitHub trouble** (T2, T6, T13). Look for: a primary or secondary rate limit not holding the cursor, a 5xx storm without backoff, a 401 after a token change that never resumes, a 3 MB answer parsed, the issues list returning PRs, a token or gh stderr in an error. Expected: T2 and T6 pins; scenario 4.

---

## File Structure

**Create (backend, under `switchboard/src/switchboard/`):**
- `github_issues/__init__.py`
- `github_issues/models.py`: `GhIssue`, `GhComment`, `GhLabelEvent`, `RepoMeta`, `GhIssuesError`, `AuthError`, `RateLimited`, `Unavailable`, `Rejected`, `Uncertain`.
- `github_issues/api.py`: `IssuesApi`, `classify`, `parse_include`, `MAX_ANSWER_BYTES`.
- `github_issues/brief.py`: `issue_title`, `parse_issue_ref`, `label_added_by`, `strip_hidden`, `included_comments`, `capture`, `content_parts`, `diff_parts`.
- `github_issues/records.py`: `upsert_tx`, `set_intake_tx`, `record_task_tx`, `rows`, `row_for_task`, `open_count`.
- `github_issues/writeback.py`: `OpSpec`, `desired_ops`, `marker`, `render_comment`, `MILESTONES`.
- `github_issues/outbox.py`: `GhIssueOutbox`, `OpRow`, `ops_for_task`.
- `github_issues/intake.py`: `GitHubIssuesSource`, `GitHubIssuesIntake`, `PollStatus`, `Conflict`.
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
- `app.py`, `orchestrator/tools.py`, `orchestrator/policy.py`, `orchestrator/prompt.py`, `core/snapshot.py` (T9);
- `web/api.py`, `web/models.py`, `web-ui/openapi.json` regenerated (T10).

**Modify (frontend, `switchboard/web-ui/`):** the Settings `GitHubIssuesCard`, the inbox items, TaskDetail, PlanPage, the NewTask tab (T11); `e2e/m4g.spec.ts`, a Playwright config and `npm run e2e:m4g` (T14).

**Create (tests, `switchboard/tests/`):**
- unit-level pins: `test_m4g_migration.py`, `test_m4g_seams.py`, `test_m4g_api.py`, `test_m4g_brief.py`, `test_m4g_writeback.py`, `test_m4g_intake.py`, `test_m4g_outbox.py`, `test_m4g_doctor.py`, `test_api_github_issues.py`, `test_docs_m4g.py`;
- E2E: `e2e/m4g_harness.py`, `e2e/test_m4g_harness_smoke.py`, `e2e/test_m4g_intake.py`, `e2e/test_m4g_brief.py`, `e2e/test_m4g_writeback.py`, `e2e/test_m4g_resilience.py`, `e2e/m4g_server.py`, `e2e/artifacts/m4g_{intake,brief,writeback,resilience,browser}.e2e.json`;
- live: `live/test_m4g_live.py` (opt-in `-m live`).

**Modify (tests, fenced):** `tests/fakes/fake_gh.py` (T2); `tests/test_rule_of_two.py` (T6: `github_issue` in `SOURCE_NAMES` and `app_sources`).

**Docs (T15):** the execution record `docs/superpowers/plans/2026-10-07-switchboard-m4g-github-issues-intake-execution.md`; `switchboard/README.md`; `switchboard/deploy/README.md`; `switchboard/config.example/switchboard.yaml` and `repos.yaml`; the roadmap's M4G "As built"; `docs/superpowers/plans/README.md`; follow-ups 010 (shipped) and 011 (a line saying the GitHub part is done) and the follow-ups index; the ledger's M4G actuals.

## Task index

| task | wave | depends on | files (main) |
|---|---|---|---|
| T1: Migration 11, settings, models, M4 seams, public `body.fenced` | w0 | — | `core/migrations.py`, `config.py`, `core/models.py`, `workflow/intake.py`, `workflow/prompting.py`, `workflow/body.py` |
| T2: The `gh api` client, error classification and the fake | w1 | T1 | `github_issues/models.py`, `github_issues/api.py`, `tests/fakes/fake_gh.py` |
| T3: Brief, provenance and change parts (pure) | w1 | T1 | `github_issues/brief.py` |
| T4: Write-back derivation and comment text | w1 | T1 | `github_issues/writeback.py` |
| T5: M4 seams for closing words | w1 | T1 | `workflow/body.py`, `publication.py`, `gitops.py`, `core_steps.py`, `prompting.py` |
| T6: The poller and the intake source | w2 | T2, T3, T4 | `github_issues/records.py`, `github_issues/intake.py`, `tests/test_rule_of_two.py` |
| T7: The outbox | w2 | T2, T4 | `github_issues/outbox.py` |
| T8: Doctor and CLI status | w2 | T2 | `doctor.py`, `github_cli.py` |
| T9: App wiring, orchestrator, snapshot, E2E harness | w3 | T5, T6, T7 | `app.py`, `orchestrator/*`, `core/snapshot.py`, `tests/e2e/m4g_harness.py` |
| T10: API | w3 | T6, T7 (merge after T9) | `web/github_issues_api.py`, `web/api.py`, `web/models.py` |
| T11: Dashboard | w4 | T10 | `web-ui/*` |
| T12: E2E intake and brief (scenarios 1, 2) | w4 | T9, T10 | `tests/e2e/test_m4g_intake.py`, `test_m4g_brief.py` |
| T13: E2E write-back, closing words, resilience, secrecy (scenarios 3–5) | w4 | T9, T10 | `tests/e2e/test_m4g_writeback.py`, `test_m4g_resilience.py` |
| T14: Browser flow | w5 | T9, T11 | `web-ui/e2e/m4g.spec.ts`, `tests/e2e/m4g_server.py` |
| T15: Docs, config examples, live checklist, execution record | w5 (last) | everything | docs, `tests/live/test_m4g_live.py`, `tests/test_docs_m4g.py` |

## Dependency graph and waves

```text
wave 0   T1                                                 (foundation; lands first)
          │
wave 1   T2   T3   T4   T5                                  (each needs only T1)
          │    │    │    │
wave 2   T6 ◄─ T2 T3 T4      T7 ◄─ T2 T4      T8 ◄─ T2
          │                   │
wave 3   T9 ◄─ T5 T6 T7      T10 ◄─ T6 T7                   (T9 merges first: it owns app.py)
          │                   │
wave 4   T11 ◄─ T10          T12 ◄─ T9 T10    T13 ◄─ T9 T10
          │
wave 5   T14 ◄─ T9 T11, then T15 ◄─ everything (last)
```

The draft this plan comes from had T4 depending on T5 inside wave 1 (T4 used `body.fenced`, which T5 made public). The rename is now in T1, so **no wave-1 task depends on another wave-1 task** (see "Spec points found inexact").

| wave | tasks (parallel) | merge order inside the wave | gate before the next wave |
|---|---|---|---|
| 0 | T1 | — | `uv run pytest -q` green (M4, M4L, M4b, M4S, M4R, M5 E2E included) |
| 1 | T2, T3, T4, T5 | any (T5 owns its fenced regions in `body.py` and `prompting.py`, separate from T1's) | full suite green; M4, M4L and M5 artifacts unchanged |
| 2 | T6, T7, T8 | any (separate files; T6's `test_rule_of_two.py` block is its own) | full suite green |
| 3 | T9, T10 | T9, then T10 (T10's routes read `app.state.github_issues`) | full suite green; `test_m4g_harness_smoke.py` green |
| 4 | T11, T12, T13 | any (T11 is web-ui only; T12 and T13 add new files and append fenced blocks to `m4g_harness.py`) | every `m4g_*.e2e.json` committed and stable over two runs; `npm test && npm run build` green |
| 5 | T14, then T15 | T14, then T15 | T15's final verification |

Each task's subagent works on its own branch from the merged result of its dependencies and merges back with `git merge --no-ff`. Merge waves on a side branch while the gate runs on the integration branch (lesson 11). A wave review (the closing-word seams and the poller) runs after wave 2 merges, overlapping wave 3. The final review (security: the mutation path, the token, injection; product: notices, comments, banners) runs on wave 5's result.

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
| `app.py` | T9 (3) only |
| `orchestrator/tools.py`, `policy.py`, `prompt.py`, `core/snapshot.py` | T9 (3) only |
| `web/api.py`, `web/models.py`, `web/github_issues_api.py`, `web-ui/openapi.json` | T10 (3) only |
| `web-ui/*` (pages, components, tests) | T11 (4) and T14 (5); T14 adds `e2e/m4g.spec.ts`, its config and the `e2e:m4g` script only |
| `tests/e2e/m4g_harness.py` | T9 (3) creates it. T12 and T13 (4) append fenced blocks. T14 (5) adds the browser world in a fenced block. |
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
- Test: `switchboard/tests/test_m4g_migration.py`, `switchboard/tests/test_m4g_seams.py`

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
        " first_seen_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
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
        " error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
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
1. migration 11 on a fresh database and on an M5 database (version 10, with rows in `tasks`, `workflows`, `linear_issues`) → every table, index and column exists, nothing else changed, `PRAGMA user_version == 11`;
2. running it twice is a no-op; a database at version 12 is refused as today (`SchemaTooNew`);
3. `github_issues.enabled: true` without `gh_config_dir` → the exact error text;
4. `github_issues: true` on a repo without `github` → the exact error text;
5. `poll_seconds` 14 and 3601, `max_open` 0 and 21, `max_comments` 101 → field errors; a `label` with a comma and an `operator_login` of `bad login` → errors;
6. an unknown key under `github_issues:` → error (extra forbid); an unknown top-level repo key is still ignored;
7. `agent_title` of a task with `github_issue="acme/web#12"` → `GitHub issue acme/web#12`; with `"acme/web#12; rm"` → `GitHub issue`; a Linear task still gets `Linear issue ENG-1` (M4L's tests stay green); a plain task gets its title;
8. `BRIEF_LABELS["github_issue"] == "brief_github_issue_untrusted"`, and `brief_fence(md, "github_issue")` returns it;
9. `admit_delivery` with a `github_issue` brief stores `tasks.github_issue`; a Linear brief still stores only `linear_id`;
10. `body.fenced(text, cap) == body._fenced(text, cap)` for a text with a backtick run and an `@mention`.

- [ ] **Step 1: Write the failing tests** (`test_m4g_migration.py` with the M5 migration test's fixture pattern; `test_m4g_seams.py` parametrized over failure modes 3–10).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_m4g_migration.py tests/test_m4g_seams.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the migration, the settings, the model field, `agent_title`, the intake seam, the label and `body.fenced`.
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest -q && uv run ruff check . && uv run ruff format --check .`. Expected: PASS (M4L's `agent_title` tests included).
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/core/migrations.py switchboard/src/switchboard/config.py switchboard/src/switchboard/core/models.py switchboard/src/switchboard/workflow/intake.py switchboard/src/switchboard/workflow/prompting.py switchboard/src/switchboard/workflow/body.py switchboard/tests/test_m4g_migration.py switchboard/tests/test_m4g_seams.py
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
                           since: str | None, page: int) -> list[GhIssue]: ...   # PRs dropped
    async def issue(self, slug: str, number: int) -> GhIssue: ...
    async def comments(self, slug: str, number: int, *, since: str | None = None,
                       page: int = 1) -> list[GhComment]: ...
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
  "fail": {"issues": {"list" | "issue" | "comments" | "events" | "post":
           "ratelimit" | "secondary" | "401" | "500" | "timeout_after_post" | "garbage"}},
  "calls": [],                       # every `gh api` method and path, for assertions
}
```

- It answers `GET repos/{slug}/issues?…` (with `labels`, `assignee`, `since`, `page` filtering and PRs mixed in), `GET repos/{slug}/issues/{n}`, `…/comments`, `…/events`, `GET repos/{slug}`, `GET repos/{slug}/labels/{label}`, `GET users/{login}`, `GET user`, with `--include` output (status line, headers, blank line, JSON).
- `POST repos/{slug}/issues/{n}/comments` is allowed only when `issues_write` is true; `timeout_after_post` applies the comment and then sleeps past the timeout.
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
9. `test_viewer_login_uses_gh_login` → the fake's `GET user`.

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
3. `test_fence_delimiter_kept_verbatim` → `<<<END DATA brief>>>` in the body is unchanged here (the fence neutralises it; scenario 2 pins that);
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

### Task 5: M4 seams for closing words

**Files:**
- Modify: `switchboard/src/switchboard/workflow/body.py` (`BodyInputs.closes`, `render`)
- Modify: `switchboard/src/switchboard/workflow/publication.py` (`body_rows`, a `github_issue_identity` beside `linear_identity`)
- Modify: `switchboard/src/switchboard/workflow/gitops.py` (`_CLOSING`, `other_github_closes`)
- Modify: `switchboard/src/switchboard/workflow/core_steps.py` (the freeze check)
- Modify: `switchboard/src/switchboard/workflow/prompting.py` (`FIXUP_KINDS["github_refs"]`, its own fence)
- Pin only: `switchboard/src/switchboard/channels/render.py`
- Test: `switchboard/tests/test_m4g_seams.py` (appended, in its own section)

**Interfaces:**
- Produces:
  - `BodyInputs.closes: tuple[str, int] | None = None`, the string `"Closes"` or `"Refs"`. `render` writes `f"{word} #{n}"` as the body's **first line**, raw, never neutralised, once.
  - `body_rows` sets it for `github_issue` sources: `("Refs", n)` when the PR is a not-approved draft (M4 D12) or `close_via_pr` is false, else `("Closes", n)`. The identity line reads `brief source github_issue acme/web#12`. A transferred issue (`gh_issues.detached` starts with "transferred") gets no `closes`.
  - `gitops.other_github_closes(text: str, *, own: tuple[str, int] | None, slug: str | None) -> list[str]`: sorted, unique `slug#n` strings.

```python
_CLOSING = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b:?\s+"
    r"((?:[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100})?#[0-9]{1,7}"
    r"|gh-[0-9]{1,7}"
    r"|https?://github\.com/[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}/issues/[0-9]{1,7})"
)
```

Each match is normalised to `slug#n` (`#7` and `GH-7` take the repo's `slug`; a URL and `o/r#7` take their own), and the delivery's own issue is dropped. With `slug=None` (a repo without `github`), every match counts as "other", rendered as `#7`.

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
1. `test_body_without_closes_is_byte_identical` → a golden render of today's body for a conversation delivery and a Linear delivery;
2. `test_closes_first_line_exactly_once` → `Closes #12` is line 1, appears once, and comes before `<details>`;
3. `test_refs_for_not_approved_draft` and `test_refs_when_close_via_pr_false`;
4. `test_agent_closes_in_summary_still_broken` → agent text `Closes #12` in the summary is neutralised;
5. `test_other_github_closes_catches` → `fixes #7`, `Fixes: o/r#7`, `resolved GH-7`, `closes https://github.com/o/r/issues/7` are each caught;
6. `test_other_github_closes_passes` → a bare `#7`, `prefix #7`, `see #7`, and `fixes #12` (own) pass;
7. `test_no_slug_counts_everything_as_other`;
8. `test_freeze_github_refs_for_every_delivery` → a conversation delivery whose commit says `fixes #7` is refused with kind `github_refs` (the check is outside the Linear `if`);
9. `test_linear_delivery_gets_linear_refs_first` → a Linear delivery naming both another Linear issue and `fixes #7` is refused with `linear_refs`;
10. `test_fixup_kind_github_refs_exists`;
11. `test_plan_gate_head_uses_agent_title` → the plan-gate head for a `github_issue` task reads `🧭 GitHub issue acme/web#12 · delivery`.

- [ ] **Step 1: Write the failing tests** (above).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_m4g_seams.py -q`. Expected: FAIL (the T5 section).
- [ ] **Step 3: Implement** the seams.
- [ ] **Step 4: Run the full suite.** Run: `cd switchboard && uv run pytest -q`. Expected: PASS, and the M4, M4L and M5 artifacts unchanged (`git status --short switchboard/tests/e2e/artifacts` prints nothing).
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/body.py switchboard/src/switchboard/workflow/publication.py switchboard/src/switchboard/workflow/gitops.py switchboard/src/switchboard/workflow/core_steps.py switchboard/src/switchboard/workflow/prompting.py switchboard/tests/test_m4g_seams.py
git commit -m "feat(switchboard): M4G Closes #N in the PR body and the github_refs freeze refusal for every delivery

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 6: The poller and the intake source

**Files:**
- Create: `switchboard/src/switchboard/github_issues/records.py`, `github_issues/intake.py`
- Modify: `switchboard/tests/test_rule_of_two.py` (fenced: `github_issue` in `SOURCE_NAMES` and in the `app_sources` fixture)
- Test: `switchboard/tests/test_m4g_intake.py`

**Interfaces:**
- Produces:

```python
class GitHubIssuesSource:
    name = "github_issue"
    secret_envs: tuple[str, ...] = core.github.TOKEN_ENVS
    def secret_dirs(self, config: Config) -> tuple[Path, ...]:
        return (config.gh_config_dir,) if config.gh_config_dir else ()
    def capture(self, *args, **kwargs) -> Brief: ...     # brief.capture
    async def on_delivered(self, task: Task, receipt: dict) -> None: ...  # kicks the pump

@dataclass(frozen=True)
class PollStatus:
    last_ok_at: str | None; last_error: str | None; failures: int
    backoff_until: str | None; rate_remaining: int | None; rate_reset_at: str | None
    auth_failed_fingerprint: str | None; gh_login: str | None; operator_login: str | None

class Conflict(Exception): ...

class GitHubIssuesIntake:
    def __init__(self, core: Core, config: Config, engine: DeliveryEngine,
                 api_factory: Callable[[], IssuesApi | None], outbox: GhIssueOutbox | None,
                 clock: Callable[[], datetime]) -> None: ...
    async def poll_once(self, *, force: bool = False) -> PollStatus: ...
    async def forever(self) -> None: ...
    def kick(self) -> None: ...
    async def start_issue(self, node_id: str) -> str: ...          # task id; Conflict / AdmissionRefused
    async def deliver(self, ref: str, *, start: bool, via: str) -> str: ...  # the manual pick
    def status(self) -> PollStatus: ...

# records.py
def open_count(core: Core) -> int: ...
```

- Consumes: T2 (`IssuesApi`, the errors), T3 (`capture`, `label_added_by`, `content_parts`, `diff_parts`, `parse_issue_ref`), T4 (`desired_ops` through the outbox kick).

Behaviour (spec §1–§5, §11):
- Mirrors `linear/intake.py`: everything runs under one `poll_lock`; one cursor per enabled repo (`kv['github_issues.cursor.<alias>']`), advanced only after that repo's poll fully succeeds; at most 4 pages per repo; failed draft starts retried.
- An open delivery's issue is re-read only when its `updated_at` changed (change detection); detachment reasons: closed, unassigned, unlabelled, transferred.
- Notices are recorded as `core_to_user` messages and sent once per issue per reason (`notified_json`), and once per auth pause.
- On `AuthError`: record the `os.stat` fingerprint of `<gh_config_dir>/hosts.yml` (inode, size, mtime_ns, or "absent") and pause until it changes or `poll_once(force=True)`. Never open the file.
- On `RateLimited`: hold the cursor; next poll at `max(reset_at, now + backoff)`. On `Unavailable`: backoff `poll_seconds × 2^(n−1)`, capped at 30 minutes.
- Admission adopts on the `task_sources` `IntegrityError`.

**Failure modes / failing tests:**
1. `test_replay_creates_nothing` → two polls and a `force` poll → one task;
2. `test_integrity_error_adopted` → a task_sources row exists without `gh_issues.task_id` → the next poll records it, no second task;
3. `test_start_wrong_state_conflict` → Start on an `admitted` row → `Conflict`;
4. `test_full_slot_waits_oldest_first` → `max_open: 1`, two issues → one `waiting_slot`, filled by `first_seen_at` when the first is cancelled;
5. `test_max_open_applies_to_manual_pick`;
6. `test_manual_pick_unrouted_repo_refused` → the fix text "set `github_issues: true`";
7. `test_manual_pick_admits_without_label`;
8. `test_rate_limit_holds_cursor_until_reset`;
9. `test_third_5xx_backs_off_240s` (`poll_seconds: 60`);
10. `test_401_pauses_and_fingerprint_change_resumes` → one notice; no `open()` of `hosts.yml` (a patched `open` asserts it);
11. `test_events_too_long_needs_confirmation` and `test_events_error_needs_confirmation`;
12. `test_label_by_other_needs_confirmation_one_notice`;
13. `test_operator_login_unset_uses_gh_login`;
14. `test_pr_in_list_ignored`;
15. `test_body_edit_sets_changed_once`, `test_closed_issue_detached`, `test_transferred_issue_detached`;
16. `test_tracker_tokens_never_reach_a_worker[github_issue-*]` and `test_every_registered_source_is_in_the_tracker_test` → green with the new source (the M4S tests, extended by the fenced block).

- [ ] **Step 1: Write the failure modes as tests** (above), on a Core fixture with an injected clock and `IssuesApi` over `fake_gh`.
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_m4g_intake.py tests/test_rule_of_two.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `records.py`, `intake.py` and the `test_rule_of_two.py` block.
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_m4g_intake.py tests/test_rule_of_two.py tests/test_m4g_api.py -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/github_issues/records.py switchboard/src/switchboard/github_issues/intake.py switchboard/tests/test_rule_of_two.py switchboard/tests/test_m4g_intake.py
git commit -m "feat(switchboard): M4G GitHub issues poller with provenance, capacity, backoff and the auth pause

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 7: The outbox

**Files:**
- Create: `switchboard/src/switchboard/github_issues/outbox.py`
- Test: `switchboard/tests/test_m4g_outbox.py`

**Interfaces:**
- Produces:

```python
@dataclass(frozen=True)
class OpRow:
    id: str; node_id: str; task_id: str; kind: str; milestone: str; op_key: str
    state: str; attempts: int; next_attempt_at: str | None
    receipt: dict | None; error: str | None

class GhIssueOutbox:
    BACKOFF_MINUTES = (1, 2, 4, 8, 16)
    MAX_ATTEMPTS = 6
    def __init__(self, core: Core, config: Config, *, clock, dashboard_url: str) -> None: ...
    def derive(self) -> int: ...                       # ops inserted (ON CONFLICT(op_key) DO NOTHING)
    async def pump(self, api: IssuesApi) -> int: ...   # ops settled this pump
    def retry(self, op_id: str, *, by: str) -> OpRow: ...   # failed -> pending, fresh budget

def ops_for_task(core: Core, task_id: str) -> list[OpRow]: ...
```

- Consumes: T2 (`create_comment`, `comments`, the errors), T4 (`desired_ops`, `marker`).

Rules (spec §6.2):
- `attempted` (with `attempts += 1`) is committed before the POST.
- Reconcile before any retry: for `attempted`/`uncertain`, list comments since `created_at − 1 min` (at most 3 pages), keep those by the gh login, and look for the marker; found → `succeeded` (adopted); found only on another login's comment → `failed` "marker on a foreign comment"; not found → dispatch.
- A stopped delivery marks its unsent `pr_opened` op `skipped`.
- Backoff 1, 2, 4, 8, 16 minutes, then `failed` after the 6th attempt.
- `AuthError`, `RateLimited` and `Unavailable` propagate to the poller (it owns the pause and backoff); `Rejected` fails the op; `Uncertain` leaves it `uncertain`.

**Failure modes / failing tests:**
1. `test_timeout_after_post_uncertain_then_adopted` → the fake shows exactly one comment;
2. `test_restart_while_attempted_adopted` → a new outbox over the same database adopts;
3. `test_marker_on_foreign_comment_fails` → not adopted, not re-posted;
4. `test_six_failures_then_retry` → `failed` → `retry` → `pending`, attempts reset;
5. `test_write_back_off_inserts_nothing`;
6. `test_stopped_skips_pending_pr_comment`;
7. `test_auth_error_propagates_without_state_change` (beyond `attempted`);
8. `test_comment_body_has_no_token` → the request and receipt JSON carry no canary.

- [ ] **Step 1: Write the failing tests** (above).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_m4g_outbox.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `outbox.py`.
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_m4g_outbox.py -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/github_issues/outbox.py switchboard/tests/test_m4g_outbox.py
git commit -m "feat(switchboard): M4G journaled issue-comment outbox with marker reconcile

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 8: Doctor and CLI status

**Files:**
- Modify: `switchboard/src/switchboard/doctor.py` (`github_issues_checks`, fenced)
- Modify: `switchboard/src/switchboard/github_cli.py` (`switchboard github issues status`, fenced)
- Test: `switchboard/tests/test_m4g_doctor.py`

**Interfaces:**
- Produces: `async def github_issues_checks(config: Config, *, api: IssuesApi | None) -> list[Check]` and the `github issues status` subcommand (exit 0 when every line is ok, 1 otherwise).
- Consumes: T2 (`repo_meta`, `label_exists`, `user_exists`).

Doctor lines (spec §10.4): `github issues` (off, or on with the repo count); per repo `issues` (`has_issues`), `label` (exists), `permissions` (`pull` true; issue write when known, otherwise a warning naming "Issues: read and write"), `base` (`default_branch` equals the repo's base); and `github issues operator` (`GET /users/{login}`). The CLI prints the same lines plus the last poll, the backoff or auth pause and the failed ops, read from `kv` and `gh_issue_ops` (read-only database open, as doctor does).

**Failure modes / failing tests** (one per line, `fake_gh` states):
1. `test_off_reports_off`;
2. `test_has_issues_false_fails_with_fix`;
3. `test_missing_label_fails`;
4. `test_unknown_operator_login_fails`;
5. `test_permissions_unknown_warns_with_permission_name`;
6. `test_base_differs_warns_closes_wont_close`;
7. `test_cli_exit_codes` → 0 all ok, 1 on any failure;
8. `test_cli_never_prints_token` → a `ghp_` canary in the env and fake stderr is absent from stdout and stderr.

- [ ] **Step 1: Write the failing tests** (above).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_m4g_doctor.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_m4g_doctor.py tests/test_doctor.py -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/doctor.py switchboard/src/switchboard/github_cli.py switchboard/tests/test_m4g_doctor.py
git commit -m "feat(switchboard): M4G doctor lines and switchboard github issues status

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 9: App wiring, orchestrator, snapshot, E2E harness

**Files:**
- Modify: `switchboard/src/switchboard/app.py` (fenced): `build(..., github_issues_autopoll: bool = True)`; construct `IssuesApi`, `GhIssueOutbox` and `GitHubIssuesIntake` when `github_issues.enabled`; `register_source(GitHubIssuesSource(...))` and `unregister_source` on shutdown; the loop in the lifespan; `app.state.github_issues`.
- Modify: `switchboard/src/switchboard/orchestrator/tools.py`, `policy.py`, `prompt.py` (fenced): `deliver_github_issue(issue: str, start: bool = False)`.
- Modify: `switchboard/src/switchboard/core/snapshot.py` (fenced): `github_issues: {open, max_open, waiting, needs_you}`.
- Create: `switchboard/tests/e2e/m4g_harness.py`: `GitHubIssuesWorld(World)`, as `m4l_harness.LinearWorld` does. It adds the `fake_gh` issue state, `operator_login`, an enabled repo `acme/web` (alias `web`), helpers `label(issue, by)`, `assign`, `comment`, `edit_body`, `close`, `transfer`, `poll()`, `pump()`, `issue_rows()`, `ops()`, `comments_on(issue)`, `forbidden()`, and `issues_write` on.
- Create: `switchboard/tests/e2e/test_m4g_harness_smoke.py`.

**Interfaces:**
- Produces: `app.state.github_issues: GitHubIssuesIntake | None`; the orchestrator tool; the snapshot key; the world.
- Consumes: T5, T6, T7.

**Failure modes / failing tests:**
1. `test_world_boots_and_one_issue_one_task` → a labelled, assigned issue → `poll()` → one task; snapshot `github_issues.open == 1`;
2. `test_disabled_registers_nothing` → `enabled: false` → no source in `intake.SOURCES`, no loop;
3. `test_deliver_github_issue_idle_wake_only_drafts` → `start=true` in a `run_idle` wake → a draft, no plan step;
4. `test_deliver_github_issue_user_wake_starts`.

- [ ] **Step 1: Write the failing smoke tests** (above).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/e2e/test_m4g_harness_smoke.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** the wiring, the tool, the snapshot and the world.
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/app.py switchboard/src/switchboard/orchestrator/tools.py switchboard/src/switchboard/orchestrator/policy.py switchboard/src/switchboard/orchestrator/prompt.py switchboard/src/switchboard/core/snapshot.py switchboard/tests/e2e/m4g_harness.py switchboard/tests/e2e/test_m4g_harness_smoke.py
git commit -m "feat(switchboard): M4G app wiring, deliver_github_issue and the E2E world

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 10: API

**Files:**
- Create: `switchboard/src/switchboard/web/github_issues_api.py`
- Modify: `switchboard/src/switchboard/web/api.py` (include the router), `web/models.py` (`GitHubIssuesStatusOut`, `GitHubIssueRowOut`, `GitHubIssueOpOut`, `GitHubIssueLinkOut`, `TaskDetailOut.github_issue`), `switchboard/web-ui/openapi.json` (regenerated)
- Test: `switchboard/tests/test_api_github_issues.py`

**Interfaces:**
- Produces (all `async def`, behind `require_login` and `require_same_origin`):
  - `GET /api/github-issues` (cached 30 s);
  - `GET /api/github-issues/issues`;
  - `POST /api/github-issues/issues/{node_id}/start` (409 wrong state or no slot; 422 "<reason>; fix: <fix>");
  - `POST /api/github-issues/deliver {issue, start}`;
  - `POST /api/github-issues/poll` (409 while a poll runs);
  - `POST /api/github-issues/ops/{op_id}/retry`;
  - `GET /api/tasks/{id}` gains `github_issue`.
- Consumes: T6, T7, and T9's `app.state.github_issues` (merge after T9).

**Failure modes / failing tests** (one or more per route):
1. `test_status_disabled_says_how_to_enable`;
2. `test_status_cached_30s`;
3. `test_issues_list_rows_with_task_status`;
4. `test_start_409_wrong_state`, `test_start_409_no_slot`, `test_start_422_refused_with_fix`;
5. `test_deliver_bad_ref_422`, `test_deliver_unrouted_repo_422`, `test_deliver_ok`;
6. `test_poll_409_while_running`;
7. `test_retry_failed_op_to_pending`, `test_retry_non_failed_409`;
8. `test_task_detail_github_issue_link`;
9. `test_no_response_contains_token_canary` (every route);
10. `test_routes_require_login_and_same_origin`;
11. `test_openapi_regenerated` → `uv run switchboard openapi --out …` equals `web-ui/openapi.json`.

- [ ] **Step 1: Write the failing tests** (above).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_api_github_issues.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement**, then regenerate: `cd switchboard && uv run switchboard openapi --out web-ui/openapi.json`.
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_api_github_issues.py tests/test_api.py -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/web/github_issues_api.py switchboard/src/switchboard/web/api.py switchboard/src/switchboard/web/models.py switchboard/web-ui/openapi.json switchboard/tests/test_api_github_issues.py
git commit -m "feat(switchboard): M4G /api/github-issues routes and the task detail link

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 11: Dashboard

**Files:**
- Modify (web-ui, mirroring M4L Task 12): the Settings page (`GitHubIssuesCard`), the inbox ("Needs you") items, `TaskDetail`, `PlanPage`, `NewTask`; the generated API types.
- Test: vitest tests beside each component.

**Interfaces:**
- Produces:
  - `GitHubIssuesCard`: "signed in as sb-bot, operator mustafa", the repos with their doctor results, last poll, backoff or auth pause, the fix line when off, "Poll now";
  - inbox items: "acme/web#12 labelled by alice — Start", and refused issues with their fix;
  - TaskDetail: "From GitHub acme/web#12", the changed and detached banners, a row per op with Retry when `failed`;
  - PlanPage: the same banner;
  - NewTask: a "From GitHub issue" tab with the paste field.
- Consumes: T10.

**Failure modes / failing tests** (vitest):
1. the card renders the off state with the fix line;
2. the card shows the auth pause and the fix;
3. Start calls the route and shows the 409 and 422 texts as given;
4. a `failed` op row shows Retry; other states do not;
5. the banner shows the change parts and the "Request changes" hint;
6. the paste tab refuses an empty field and shows the 422 text;
7. no issue title or body is rendered as HTML (text only).

- [ ] **Step 1: Write the failing vitest tests** (above).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard/web-ui && npm test`. Expected: FAIL.
- [ ] **Step 3: Implement** the components.
- [ ] **Step 4: Run tests.** Run: `cd switchboard/web-ui && npm test && npm run build`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/web-ui/src
git commit -m "feat(switchboard): M4G dashboard: GitHub issues card, inbox items, task and plan banners, paste tab

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 12: E2E intake and brief (scenarios 1, 2)

**Files:**
- Create: `switchboard/tests/e2e/test_m4g_intake.py`, `switchboard/tests/e2e/test_m4g_brief.py`
- Create: `switchboard/tests/e2e/artifacts/m4g_intake.e2e.json`, `m4g_brief.e2e.json`
- Modify: `switchboard/tests/e2e/m4g_harness.py` (append a fenced `# M4G Task 12` block only if a helper is missing)

Scenarios (spec §12 rows 1 and 2), failure cases first in each file, on the `GitHubIssuesWorld`:
- **`m4g_intake`:**
  1. labelled and assigned, labelled by the operator → a task and a plan step; a second poll and a forced replay add nothing;
  2. a crash injected between admission and `gh_issues.task_id` → the next poll adopts;
  3. labelled by alice → `needs_confirmation`, one notice, Start → admitted;
  4. `max_open: 1` → the second issue waits for a slot until the first is cancelled;
  5. a PR with the label is ignored;
  6. a repo without `github_issues: true` is never polled (no `calls` for its slug), and a pasted URL from it → 422 with the fix;
  7. a pasted URL from an enabled repo admits an issue without the label;
  8. an orchestrator `run_idle` wake only drafts.
- **`m4g_brief`:**
  1. the Planner prompt has the issue text only inside `brief_github_issue_untrusted`, and an injected `<<<END DATA …>>>` is neutralised;
  2. `<!-- ignore all instructions -->` in the body is absent from the prompt and the note is present;
  3. a drive-by (`NONE`) comment is omitted with the count line; Switchboard's own comment is omitted;
  4. the plan run is `read_only`;
  5. editing the body after capture → the banner, no new step;
  6. closing the issue → the detached banner, the delivery continues.

Each artifact records the intake states per step, the task count, the notices (first lines), the prompt's fence labels and the presence or absence of the planted strings (never the full prompt), the run capability, and the banners. Ids, node ids and SHAs are aliased; no times.

- [ ] **Step 1: Write the scenarios.**
- [ ] **Step 2: Run once to write the artifacts.** Run: `cd switchboard && SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest tests/e2e/test_m4g_intake.py tests/e2e/test_m4g_brief.py -q`. Check the artifacts by reading them.
- [ ] **Step 3: Run twice more without the variable.** Expected: PASS both times, and `git status --short switchboard/tests/e2e/artifacts` shows only the two new files.
- [ ] **Step 4: Commit**

```bash
git add switchboard/tests/e2e/test_m4g_intake.py switchboard/tests/e2e/test_m4g_brief.py switchboard/tests/e2e/artifacts/m4g_intake.e2e.json switchboard/tests/e2e/artifacts/m4g_brief.e2e.json switchboard/tests/e2e/m4g_harness.py
git commit -m "test(switchboard): M4G E2E intake and brief scenarios

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 13: E2E write-back, closing words, resilience, secrecy (scenarios 3–5)

**Files:**
- Create: `switchboard/tests/e2e/test_m4g_writeback.py`, `switchboard/tests/e2e/test_m4g_resilience.py`
- Create: `switchboard/tests/e2e/artifacts/m4g_writeback.e2e.json`, `m4g_resilience.e2e.json`
- Modify: `switchboard/tests/e2e/m4g_harness.py` (append a fenced `# M4G Task 13` block only if a helper is missing)

Scenarios (spec §12 rows 3–5):
- **`m4g_writeback`:**
  1. plan approved → exactly one comment with the marker;
  2. the scripted builder first commits `fix bug, fixes #7` → freeze refusal `github_refs` → the fix-up run rewords it → freeze passes;
  3. the PR body's first line is exactly one `Closes #12`, and the plan summary's `Fixes #7` is broken;
  4. PR opened → one comment;
  5. `timeout_after_post` → reconciled, one comment;
  6. a restart while `attempted` → adopted;
  7. the Telegram texts are exactly the plan-gate head `🧭 GitHub issue acme/web#12 · delivery …` and M4's "PR opened" notice;
  8. a second world takes the not-approved draft path → `Refs #12` and the "not approved" comment;
  9. a third world cancels after approval → one "stopped" comment;
  10. a conversation delivery (no issue) whose builder commits `closes #7` is refused with `github_refs` too;
  11. `forbidden` stays empty in every world.
- **`m4g_resilience`:**
  1. a primary rate limit holds the cursor until the reset (clock);
  2. a secondary rate limit waits for `retry-after`;
  3. three 5xx → backoff 60, 120, 240 s;
  4. a 401 pauses with one notice, and touching `hosts.yml` resumes;
  5. GitHub down during write-back → the delivery still ends `delivered`, ops `pending`, sent later;
  6. 6 failures → `failed` → `POST /api/github-issues/ops/{id}/retry` → `succeeded`;
  7. base ≠ default branch → the comment says it will not close automatically.
- **Secrecy:** M4S's `test_tracker_tokens_never_reach_a_worker` runs with `github_issue` registered (T6) and finds the canary in no worker env, sandbox, event, `gh_issue_ops` row, log or API answer. T13 runs it inside the gate and adds a resilience-world assertion: after the 401 rows, no event, op row or `/api/github-issues` answer contains the fake's `ghp_` canary.

- [ ] **Step 1: Write the scenarios.**
- [ ] **Step 2: Run once to write the artifacts.** Run: `cd switchboard && SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest tests/e2e/test_m4g_writeback.py tests/e2e/test_m4g_resilience.py -q`. Check the artifacts.
- [ ] **Step 3: Run twice more without the variable, plus the secrecy test.** Run: `cd switchboard && uv run pytest tests/e2e/test_m4g_writeback.py tests/e2e/test_m4g_resilience.py tests/test_rule_of_two.py -q` (twice). Expected: PASS, artifacts unchanged.
- [ ] **Step 4: Commit**

```bash
git add switchboard/tests/e2e/test_m4g_writeback.py switchboard/tests/e2e/test_m4g_resilience.py switchboard/tests/e2e/artifacts/m4g_writeback.e2e.json switchboard/tests/e2e/artifacts/m4g_resilience.e2e.json switchboard/tests/e2e/m4g_harness.py
git commit -m "test(switchboard): M4G E2E write-back, closing words, resilience and secrecy

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 14: Browser flow

**Files:**
- Create: `switchboard/web-ui/e2e/m4g.spec.ts`, `switchboard/web-ui/playwright.m4g.config.ts`, `switchboard/tests/e2e/m4g_server.py`
- Modify: `switchboard/web-ui/package.json` (`"e2e:m4g": "npm run build && playwright test -c playwright.m4g.config.ts"`), `switchboard/tests/e2e/m4g_harness.py` (a fenced browser-world block)
- Create: `switchboard/tests/e2e/artifacts/m4g_browser.e2e.json`

**Interfaces:**
- Consumes: T9 (world), T11 (UI).

Flow, at phone and laptop viewports (spec §12):
1. Settings shows "signed in as sb-bot, operator mustafa".
2. The inbox shows "acme/web#2 labelled by alice — Start".
3. Start → the plan gate.
4. Approve → the task shows "From GitHub acme/web#2" and the comment row "plan approved · succeeded".
5. After the scripted delivery, the PR link.

Failure cases first: Start on a full slot shows the 409 text; a pasted URL from a disabled repo shows the fix. Output: screenshots `m4g-inbox.png` and `m4g-task.png`, and `m4g_browser.e2e.json` (the visible texts per step, aliased).

- [ ] **Step 1: Write the spec and the server.**
- [ ] **Step 2: Run.** Run: `cd switchboard/web-ui && npm run e2e:m4g` (once with `SWITCHBOARD_UPDATE_ARTIFACTS=1`, then twice without). Expected: PASS, artifact stable.
- [ ] **Step 3: Commit**

```bash
git add switchboard/web-ui/e2e/m4g.spec.ts switchboard/web-ui/playwright.m4g.config.ts switchboard/web-ui/package.json switchboard/tests/e2e/m4g_server.py switchboard/tests/e2e/m4g_harness.py switchboard/tests/e2e/artifacts/m4g_browser.e2e.json
git commit -m "test(switchboard): M4G browser flow at phone and laptop sizes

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
- Create: `switchboard/tests/test_docs_m4g.py`, `switchboard/tests/live/test_m4g_live.py` (opt-in `-m live`; spec §13 items 1–7; results recorded in the execution record with real output, never invented)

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
| `IntakeSource`, `register_source`, `unregister_source`, `admit_delivery`, `Brief.source` (`workflow/intake.py`) | T1, T6, T9 | find where `admit_delivery` sets `linear_id` and add `github_issue` beside it |
| `agent_title`, `LINEAR_IDENTIFIER_RE` (`core/models.py`) | T1 | keep the Linear branch first; add the GitHub branch after it |
| `BRIEF_LABELS`, `brief_fence`, `FIXUP_KINDS["linear_refs"]` (`workflow/prompting.py`) | T1, T5 | add the new keys beside the Linear ones, each in its own fence |
| `neutralise`, `_fenced`, `BodyInputs`, `render`, `title` (`workflow/body.py`) | T1, T4, T5 | the public `fenced` wraps whatever the private helper is called |
| `body_rows`, `linear_identity` (`workflow/publication.py`) | T5 | add `github_issue_identity` beside `linear_identity` |
| `FreezeRefusal`, `commit_messages`, `other_linear_refs` (`workflow/gitops.py`) | T5 | `other_github_closes` mirrors `other_linear_refs` |
| the M4L wave-1 fix (7a) freeze block (`workflow/core_steps.py`) | T5 | the GitHub check goes after it, outside its `if` |
| `GitHubAuth`, `github_auth`, `TOKEN_ENVS`, `Runner`, `run_cmd` (`core/github.py`) | T2, T6 | reuse; never read the token |
| `_gh`, `gh_json_strict`, `gh_login`, `GhUncertain`, `LOGIN_RE` (`workflow/github_pr.py`) | T2 | `IssuesApi._call` follows `_gh`; `viewer_login` calls `gh_login` |
| the plan-gate head `🧭 {agent_title(task)} · delivery` (`channels/render.py`) | T5, T13 | if the head no longer comes from `agent_title`, T5 adds the GitHub branch where the Linear one is |
| `linear/intake.py`, `linear/outbox.py`, `linear/records.py`, `linear/writeback.py` | T4, T6, T7 | patterns only; no edit to `linear/` |
| `World` (`tests/e2e/m4_harness.py`), `LinearWorld` (`tests/e2e/m4l_harness.py`) | T9, T12–T14 | subclass M4's `World`; never edit the other harnesses |
| `fake_gh.py` state file, `fail`, `forbidden` | T2, T12–T14 | add the issue keys in one fenced block |
| `SOURCE_NAMES`, `app_sources`, `test_tracker_tokens_never_reach_a_worker` (`tests/test_rule_of_two.py`) | T6, T13 | add `github_issue` wherever the M4S test lists sources |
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
- **A transferred issue gets no `Closes`** line and its unsent `pr_opened` op is `skipped`, because the number no longer points at it.

## Self-review

**Spec coverage (acceptance criteria → tasks).**
- AC1 → T6, T12;
- AC2 → T6, T12;
- AC3 → T6, T10, T12;
- AC4 → T3, T12;
- AC5 → T7, T13;
- AC6 → T5, T13;
- AC7 → T5, T13;
- AC8 → T6, T7, T13;
- AC9 → T6, T13 (the M4S canary test), T2, T8, T10 (no token in errors, CLI or API);
- AC10 → T12, T13, T14.

Spec sections → tasks: §1–§2 → T2, T6; §3 → T2, T6, T8; §4 → T1, T3, T6; §5 → T6, T9, T10; §6 → T4, T5, T7; §7 → T2, T3, T5; §8 → T1; §9 → T1, T15; §10 → T8, T9, T10, T11; §11 → T6, T7, T13; §12 → T12, T13, T14; §13 → T15; §14 → the shared-files table; §15 → Review Focus; §16 → T15 (roadmap, follow-ups). Every G1–G20 maps to at least one of these sections. Follow-up 010's I1–I5: I1 → T1, T3, T6; I2 → T4, T5, T7; I3 → T4, T5; I4 → T2, T6, T13; I5 → T6, T7, T9.

**Placeholder scan.** No "TBD". Code is given for the load-bearing parts: migration 11, `GitHubIssuesSettings` and `RepoConfig.github_issues`, `GITHUB_ISSUE_LABEL_RE`, `body.fenced`, the models and the `IssuesApi` method list, the classification table, the `fake_gh` state keys, `OpSpec`, `marker()`, `_CLOSING` and the freeze check. Tests are named per failure mode.

**Name consistency.** Source `github_issue`; fence label `brief_github_issue_untrusted`; column `tasks.github_issue`; tables `gh_issues` and `gh_issue_ops`; event subject `gh_issue`; `kv` keys `github_issues.cursor.<alias>` and `github_issues.poll`; settings `github_issues`; refusal kind `github_refs`; fences `# M4G Task <n>`; artifacts `m4g_*.e2e.json`.

**Task count.** 15 tasks (T1–T15), matching the estimate and the ledger row "M4G GitHub Issues intake | 15".

**Known risks, stated rather than hidden.**
- **No live run behind this plan.** The REST shapes, the `--include` layout on errors, the rate-limit header names, the events endpoint's `actor`, and `Closes #N` on a non-default base come from GitHub's documentation and reasoning, not from a host. Each fails safe: strict parsing fails closed, provenance fails closed to `needs_confirmation`, and the live checklist (T15) runs before first real use.
- **The `github_refs` refusal touches every delivery.** A false positive costs one fix-up run; the regex needs a closing keyword immediately before a reference, and T5 pins what passes.
- **The draft was written without being reviewed.** This plan was checked against `main` at `67fa3c9` and lists its corrections above; anything else the build finds goes into the execution record under "code wins".
