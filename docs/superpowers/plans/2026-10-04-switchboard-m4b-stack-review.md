# Switchboard M4b (Read-Only Review of an Existing PR Stack) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Tasks in the same wave run in parallel (one subagent each, separate worktrees off the M4b integration branch); read "Dependency graph and waves" and "Shared files" before dispatching.

**Goal:** The operator hands Switchboard an ordered list of pull-request URLs from one registered repository (dashboard, orchestrator chat, API or CLI). Core snapshots every PR (base and head SHAs, through its own read-only GitHub path), verifies the supplied dependency order, and runs one read-only reviewer per PR on that PR's incremental diff and one on the combined stack, each in its own detached checkout. The result is per-PR and cross-stack findings with `file:line` and commit SHAs, bound to the snapshot; a moved PR head marks the snapshot stale, and a rerun takes a new snapshot and keeps the old one. Nothing is ever written to GitHub.

**Architecture:** A second workflow kind, `review_stack`, on M4's Core-owned step machine. A small plug-in seam (`workflow/kinds.py`) lets `DeliveryEngine` hand `decide`, agent-step start/read, gates and finish to a `StackKind` object, while every M4 delivery path stays as it is. A new package `workflow/stack/` holds: URL parsing and repository matching; a read-only GitHub module (only `gh pr view` and `git fetch` into `refs/switchboard/stack/<snapshot>/…`, both allowlisted in code); the snapshot measurement (order verification with a suggested order, diff bases, ancestry, commits, files, agent-config paths, a digest); the `switchboard.stack_verdict/1` schema (M4's verdict plus `scope`, `pr_number`, `commit`, `prs`, `snapshot_id`, `snapshot_digest`) and its Core checks; the two prompt templates; the Markdown export; stack records and transitions (migration: `stack_reviews`, `stack_snapshots`, `stack_snapshot_prs`, `stack_findings`); `StackKind` with `StackSteps` (an M4 `AgentSteps` subclass) and the freshness check; and intake (create, start, rerun). The snapshot is taken synchronously before any row is written, so a wrong order is a 422 / tool error with nothing recorded.

**Tech Stack:** Python 3.13, asyncio, sqlite3, FastAPI (async routes), pydantic v2, claude-agent-sdk 0.2.162, codex-cli 0.159.3, gh 2.74.2 (`pr view --json` only), git ≥ 2.38, React + TypeScript + Vite + TanStack Query + openapi-typescript, vitest, Playwright, pytest.

**Spec:** `docs/superpowers/specs/2026-10-04-switchboard-m4b-stack-review-design.md` (decisions U1-U23 under "Decisions made unattended — review"). Builds on the M4 plan `docs/superpowers/plans/2026-10-04-switchboard-m4-delivery.md`: every M4 name used below (`DeliveryEngine`, `AgentSteps`, `StepLaunch`, `RunManager.start_step`, `transitions.*_tx`, `records.*`, `WorkflowView`, `outputs.read_step_output`, `worktrees.add_detached`, `gitops.*`, `questions.raise_tx`, `prompting.compose`/`fence`, `body.neutralise`, `intake.slug_for`, `github_pr.gh_json_strict`, `fake_gh.py`, `World`, `Agents`, `Transcript`, `WakeContext`) is the one that plan defines.

**Code on disk this plan was written against:** branch `switchboard-m4-plan` at `796555f` (M4 designed and planned, not implemented; M3c merged). M4b is executed on top of the merged M4 and M4L branches. Where the merged M4 code names something differently from the M4 plan, follow the merged code and keep the intent; record each such adaptation in the execution record. Line numbers below for files that exist today were read at `796555f`; M4 files are referenced by function name only.

## Global Constraints

- **Never delete anything**: files, tables, columns, rows, branches, refs, worktree directories of closed tasks, scratch dirs, settings, events. Snapshot refs under `refs/switchboard/stack/<snapshot id>/` are never deleted. Review checkouts are released with M4's release path (`git worktree remove --force`, the `workspaces` row keeps `released_at`) only when their task closes. Unused code is marked `UNUSED` and stays.
- **Additive migration** on the M3a mechanism: one new entry in `core/migrations.py` whose version is one more than the last version on the base branch (5 if M4L added no migration, else M4L's + 1; Task 1 reads it). `store.SCHEMA` stays frozen. Pre-M4b rows are untouched.
- **Read-only toward GitHub, enforced in code** (spec §9): stack code calls only `github_read.pr_view` (argv built in that module and checked against an allowlist before it runs) and `github_read.fetch_stack` (refspecs built and checked in that module, destination always `refs/switchboard/stack/<ss>/…`). No module under `workflow/stack/` imports `gitops.push_sha`, `gitops.ls_remote`, `github_pr.create_pr`, `github_pr.list_prs`, `github_pr.gh_text` or `workflow.publication` (an AST test). M4's `PublishStep` refuses non-`deliver` workflows. Every M4b E2E artifact records `forbidden_gh_calls: []` and `remote_refs_unchanged: true`.
- **Core is the only SQLite writer**; every state change and its event share one `core.tx()` (which cannot nest: use the `*_tx` helpers inside one `with core.tx():`). Compare-and-set on every state change. **SQLite never leaves the event-loop thread**; git, `gh` and file reads run in `asyncio.to_thread` or asyncio subprocesses (M4 rule).
- **Every FastAPI route is `async def`**; access stays Tailscale-only (`require_login` + `require_same_origin`).
- **The M3/M4 security rulings must not regress**: every daemon git call through `worktrees._run_git` / `github.run_git_authed` (pinned `GIT_DIR`/`GIT_COMMON_DIR`, hooks and fsmonitor off, explicit `https://github.com/<slug>.git` URL and refspecs, nothing written to `.git/config`); reviewers resolve to capability `read_only` (Claude `PreToolUse` + `can_use_tool`, Codex `read-only` sandbox), their git is `readonly_git_env` with M4's `safe.directory` pair; MCP stays fail-closed (M3b/M4); the GitHub token never reaches a worker (`GH_*`/`GITHUB_*` scrubbed, the gh dir in `denyRead`, 0700).
- **SHAs, not refs**: snapshot PR rows, checkouts, bindings and findings use SHAs Core fetched and measured; a reviewer is never asked to resolve a branch name.
- **Untrusted text**: PR titles, descriptions and author names from GitHub and every agent-written field are data: fenced in prompts (`prompting.fence`), React text in the dashboard (M4's text-only `Markdown`), `body.neutralise`d in the export, `truncate`d on Telegram.
- **No silent substitution**: an unavailable runtime or persona is a refusal at admission or a capacity wait, never another runtime (B6).
- **Tests (AGENTS.md)**: failure modes first, failing tests before code, E2E as the main mechanism, no unit tests after code. Fakes only at external boundaries: FakeRuntime, the Claude SDK FakeClient, the scripted Codex app-server, M4's fake `gh` (extended here with `pr view <n> --repo` and forbidden-command recording), a bare "GitHub" remote behind `insteadOf` with real `refs/pull/<n>/head` refs, an injected clock. Each M4b E2E scenario writes a deterministic `tests/e2e/artifacts/m4b_*.e2e.json` (ids and SHAs aliased by `Transcript`), rewritten only with `SWITCHBOARD_UPDATE_ARTIFACTS=1`.
- **Frontend**: `web-ui/` conventions (typed `api/client.ts`, TanStack Query hooks in `api/queries.ts`, `openapi.json` + `schema.d.ts` regenerated with `uv run switchboard openapi --out web-ui/openapi.json && (cd web-ui && npm run gen:api)`, vitest + testing-library). No `dangerouslySetInnerHTML`. `npm run build` and `npm test` stay green.
- **Shared-file edits are small and fenced**: `# M4b Task <n>` ... `# end M4b Task <n>` (TypeScript `// M4b Task <n>`). A task touches a shared file only where the "Shared files" table says.
- **Commit trailer** (blank line first): `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>`. Commands run from `switchboard/`: `uv run pytest -q`; `uv run ruff check . && uv run ruff format --check .`; frontend from `switchboard/web-ui/`: `npm test && npm run build`.

## Review Focus

1. **Anything written to GitHub.** A `gh` subcommand other than `pr view`, a `git push`, a fetch refspec whose destination is a branch or a remote-tracking ref, an import path from stack code to publication, a stack workflow reaching `PublishStep`. Expected: allowlists that raise before anything runs, an AST test over `workflow/stack/`, the M4 publication guard, and E2E artifacts that prove `forbidden_gh_calls == []` and unchanged remote refs. Pinned in Tasks 2 and 4; exercised by Tasks 17-19.
2. **A wrong or unverifiable order accepted.** A PR whose base is not the previous head branch, a fork below the top, a closed or merged PR, a stack that was not restacked, a `refs/pull` that lags its branch, a head that moved between `gh pr view` and the fetch. Expected: refused before any row is written, with the reason, the fix and (when the PRs form one chain) the suggested order; the race and lag checks repeat once. Pinned in Tasks 3, 5 and 11; exercised by Task 18.
3. **Findings attributed to the wrong place or snapshot.** A per-PR reviewer reading the top of the stack, a packet whose file or line does not exist at its PR's head, a commit outside the PR's range, a verdict for another step, PR or snapshot, a cross-stack packet naming one PR. Expected: one checkout per PR head, field-by-field binding checks that are never "corrected", location and commit checks against the snapshot, findings rows keyed by snapshot, step and output. Pinned in Tasks 6 and 10; exercised by Task 17.
4. **Stale results presented as current.** A moved head after completion, a head moved during the review, a retargeted base, a GitHub error read as "current", a stale snapshot flipping back. Expected: freshness at finish and on read (cached 60 s, "Check now" ≥ 10 s apart), `unknown` on errors, stale sticky, the export opening with the stale block, reruns creating a new snapshot and superseding the old. Pinned in Tasks 9 and 10; exercised by Task 18.
5. **Untrusted PR content.** Agent config in a PR head loaded by the reviewer without the operator, a PR description closing a prompt fence, raw HTML or `@mentions` in an exported finding. Expected: the `stack_gate` before any run, `fence`, neutralised export, text-only rendering. Pinned in Tasks 7, 8 and 10; exercised by Tasks 17 and 19.
6. **M4 regressions.** The kind seam changing a delivery's `decide`, `_perform`, `fail_step`, `queued_runtime` or recovery. Expected: `kind_for("deliver") is None` and every M4 path untouched; the full M4 suite (unit and `m4_*` E2E) green after Task 2 and at every wave gate.

---

## File Structure

Create (backend, under `switchboard/src/switchboard/`):
- `workflow/kinds.py` - the `WorkflowKind` protocol, the lazily resolved `KINDS` table, `kind_for`, `KindNotBuilt`, `recover_kinds`.
- `workflow/stack/__init__.py` - package marker (empty).
- `workflow/stack/types.py` - `PrRef`, `PrMeta`, `Commit`, `SnapshotPr`, `TakenSnapshot`, `StackRefused` and `REFUSAL_KINDS`; the row dataclasses `StackReviewRow`, `SnapshotRow`, `SnapshotPrRow`, `FindingRow`; `StackView`.
- `workflow/stack/urls.py` - `PR_URL_RE`, `split_items`, `parse_pr_url`, `parse_pr_list`, `repo_for`.
- `workflow/stack/github_read.py` - `PR_FIELDS`, `BRANCH_RE`, `ReadOnlyViolation`, `pr_view`, `pr_views`, `parse_meta`, `pull_ref`, `base_ref_name`, `refspecs`, `check_refspecs`, `fetch_stack`.
- `workflow/stack/snapshot.py` - `order_problems`, `suggest_order`, `Moved`, `RefLag`, `measure_stack`, `commits_in`, `snapshot_digest`, `RepoGitFacts` (`exists_at`, `line_count`, `in_range`).
- `workflow/stack/verdicts.py` - `PrFacts`, `SnapshotFacts` (`from_taken`, `from_rows`), `binding_for`, `pr_step_input`, `combined_step_input`, `next_step`, `check_stack_verdict`.
- `workflow/stack/prompts.py` - `render_binding`, `render_stack_table`, `render_commits`, `render_files`, `render_findings`, `pr_review_prompt`, `combined_review_prompt`.
- `workflow/prompts/stack-pr-review-v1.md`, `workflow/prompts/stack-combined-review-v1.md` - versioned templates (packaged by M4's existing glob).
- `workflow/schemas/stack-verdict-1.json` - generated from `StackVerdictOut`, committed.
- `workflow/stack/export.py` - `MAX_EXPORT`, `permalink`, `commit_link`, `compare_link`, `render_markdown`.
- `workflow/stack/records.py` - row readers, `facts_for`, `load_stack_view`, `reviews_page`, `ready_reviews`.
- `workflow/stack/transitions.py` - `create_review_tx`, `set_draft_task_tx`, `clear_draft_task_tx`, `insert_snapshot_tx`, `record_findings_tx`, `set_freshness_tx`, `mark_notified_tx`, `supersede_snapshot_tx` and their one-transaction wrappers.
- `workflow/stack/freshness.py` - `Freshness`, `compare`, `merge`, `check`, `refresh`.
- `workflow/stack/kind.py` - `StackKind` (`decide`, `persona_key`, `allowed_actions`, `raise_gate`, `finish`, `recover`), `notice_text`.
- `workflow/stack/steps.py` - `StackSteps(AgentSteps)` (`workspace_for`, `launch_for`, `read`).
- `workflow/stack/intake.py` - `StackPersonas`, `StackAdmission`, `StackCreated`, `resolve_personas_static`, `resolve_personas`, `check_stack_admission`, `take_snapshot`, `create_draft`, `create_stack_review`, `start_stack_review`, `rerun_stack_review`.
- `web/stack_api.py` - `stack_router(manager, engine) -> APIRouter`, `review_out(...)`.
- `stack_cli.py` - `switchboard stack-review add|list|export`.

Modify (backend; every edit fenced): `core/migrations.py` (the M4b version), `core/models.py` (`WORKFLOW_KINDS`), `config.py` (`StackReviewSettings`, `Settings.stack_review`), `workflow/records.py` (constants), `workflow/transitions.py` (`create_workflow_tx(kind=)`, `admit_tx(first_step=, first_input=)`), `workflow/engine.py` (kind dispatch, `fail_step` action filter, `recover` hook, `queued_runtime` persona key), `workflow/agent_steps.py` (the output-kind map used by `reject`, if it has one), `workflow/questions.py` (gate `stack_config`), `workflow/publication.py` (kind guard), `workflow/schemas.py` (stack models and table entries), `workflow/outputs.py` (label normalisation for `stack_verdict`), `web/models.py` (stack models, `TaskDetailOut.stack_review_id`, `InboxOut.stack_reviews`), `web/api.py` (include `stack_router`, task detail and inbox fields), `orchestrator/tools.py`, `orchestrator/policy.py`, `orchestrator/prompt.py`, `core/snapshot.py`, `cli.py` (one `add_parsers` call).

Create (frontend, under `switchboard/web-ui/src/`): `pages/StackReviewPage.tsx`, `components/StackRequestForm.tsx`, `components/StackFinding.tsx`, `lib/stack.ts` (URL splitting and severity counts for display), their tests; `web-ui/e2e/m4b.spec.ts`, `web-ui/playwright.m4b.config.ts`. Modify: `api/types.ts`, `api/queries.ts`, `api/schema.d.ts` + `openapi.json` (regenerated), `pages/NewTask.tsx`, `pages/TaskDetail.tsx`, `components/Inbox.tsx`, `App.tsx` (one route), `package.json` (one script).

Create (tests, under `switchboard/tests/`): `test_migration_m4b.py`, `test_workflow_kinds.py`, `test_stack_urls.py`, `test_stack_github_read.py`, `test_stack_snapshot.py`, `test_stack_verdicts.py`, `test_stack_prompts.py`, `test_stack_export.py`, `test_stack_records.py`, `test_stack_kind.py`, `test_stack_intake.py`, `test_api_stack.py`, `test_orchestrator_stack.py`, `test_stack_cli.py`, `test_docs_m4b.py`, `stack_fixtures.py` (a git stack builder for unit tests); `e2e/m4b_harness.py`, `e2e/test_m4b_harness_smoke.py`, `e2e/test_m4b_stack_review.py`, `test_m4b_cross_stack.py`, `test_m4b_wrong_order.py`, `test_m4b_stale_head.py`, `test_m4b_rerun.py`, `test_m4b_recovery.py`, `e2e/m4b_server.py` and their `artifacts/m4b_*.e2e.json`; `live/test_m4b_live.py` (opt-in). Modify: `fakes/fake_gh.py` (fenced: `pr view <n> --repo`, forbidden-command recording).

Docs: `docs/superpowers/specs/2026-10-01-switchboard-roadmap.md` (M4b as built), `docs/superpowers/plans/README.md`, `docs/superpowers/plans/2026-10-04-switchboard-m4b-stack-review-execution.md`, `switchboard/README.md` (Stack reviews), `switchboard/config.example/switchboard.yaml` (`stack_review:`).

## Task index

- Task 1: Migration, configuration, stack types and the M4 constants and signatures M4b needs (wave 0)
- Task 2: Workflow kinds: the engine seam, action filter, recovery hook and publication guard (wave 1)
- Task 3: PR URL parsing and repository matching (wave 1)
- Task 4: Read-only GitHub access: `pr view`, the snapshot fetch, allowlists and the fake gh (wave 1)
- Task 5: Snapshot measurement: order verification, suggested order, diff bases, digest (wave 1)
- Task 6: The stack verdict schema, bindings, step inputs and Core checks (wave 1)
- Task 7: Stack review prompt templates and composers (wave 1)
- Task 8: Markdown export (wave 1)
- Task 9: Stack records and transitions (wave 1)
- Task 10: StackKind: decide, review steps, the gate, finish, freshness, recovery (wave 2)
- Task 11: Intake: admission, synchronous snapshot, create, start and rerun (wave 2)
- Task 12: API: stack-review routes, read models, export, inbox and task detail (wave 3)
- Task 13: Orchestrator: `create_stack_review`, `rerun_stack_review`, prompt and status snapshot (wave 3)
- Task 14: CLI: `switchboard stack-review add|list|export` (wave 3)
- Task 15: M4b E2E harness: the stacked bare remote, the fake gh stack view, agents (wave 3)
- Task 16: Dashboard: Review stack request, stack review page, inbox, task link (wave 4)
- Task 17: E2E correct stack and cross-stack finding (scenarios 1, 5) (wave 4)
- Task 18: E2E wrong order, stale head and rerun (scenarios 2, 3, 4) (wave 4)
- Task 19: E2E gate, restart and capacity (scenario 6) (wave 4)
- Task 20: Browser flow: request → results → export → stale → rerun (wave 5)
- Task 21: Docs, config example, roadmap and execution record (wave 5, last)

## Dependency graph and waves

```text
wave 0   T1 ─────────────────────────────────────────────────────────────┐
           │                                                             │
wave 1   T2  T3  T4  T5  T6  T7  T8  T9          (each needs only T1)    │
           │   │   │   │   │   │   │   │                                 │
wave 2   T10 ◄─ T2 T4 T5 T6 T7 T9                                         │
         T11 ◄─ T3 T4 T5 T6 T9   (kicks the engine; StackKind is resolved │
                                  lazily, so T11's tests do not need T10)│
           │                                                             │
wave 3   T12 ◄─ T8 T9 T10 T11     T13 ◄─ T10 T11                          │
         T14 ◄─ T3 T8 T9 T11      T15 ◄─ T4 (fake gh) T11 (+ M4 World)    │
           │                                                             │
wave 4   T16 ◄─ T12                                                       │
         T17 T18 T19 ◄─ T12 T13 T15                                       │
           │                                                             │
wave 5   T20 ◄─ T16 T15 (and the wave 4 E2E green)                        │
         T21 ◄─ everything (last) ◄──────────────────────────────────────┘
```

| wave | tasks (parallel) | merge order inside the wave | gate before the next wave |
|---|---|---|---|
| 0 | T1 | — | `uv run pytest -q` green (the whole M4 suite included) |
| 1 | T2, T3, T4, T5, T6, T7, T8, T9 | T2 first (engine seam), then any | full suite green; every `m4_*` artifact unchanged |
| 2 | T10, T11 | T10 then T11 | full suite green |
| 3 | T12, T13, T14, T15 | T12 (API router), then T13, T14, T15 | full suite green; `npm test` green; OpenAPI regenerated |
| 4 | T16, T17, T18, T19 | any (each E2E task owns its files; harness additions appended) | every `m4b_*.e2e.json` committed and stable on two consecutive runs |
| 5 | T20, then T21 | T20 then T21 | the final verification in Task 21 |

Each task's subagent works on its own branch from the merged result of the previous wave and merges back with `git merge --no-ff`; a conflict outside a fenced block means a task strayed from the table below and is fixed by the task that strayed.

## Shared files (who edits what)

Every edit in a shared file is fenced `# M4b Task <n>` / `# end M4b Task <n>`.

| file | Task (wave): region |
|---|---|
| `core/migrations.py` | T1 (0): appends the M4b version |
| `core/models.py` | T1 (0): `WORKFLOW_KINDS` gains `review_stack` |
| `config.py` | T1 (0): `StackReviewSettings` after `DeliverySettings`; `Settings.stack_review` |
| `workflow/records.py` | T1 (0): status and step-kind constants |
| `workflow/transitions.py` | T1 (0): `create_workflow_tx(kind=)`, `admit_tx(first_step=, first_input=)` |
| `workflow/engine.py` | T2 (1): `__init__` (`_kinds`), `advance` (decide), `_perform` (routing), `fail_step` (action filter), `queued_runtime` (persona key), `recover` (`recover_kinds`) |
| `workflow/agent_steps.py` | T2 (1): only the output-kind map `reject` uses, if there is one |
| `workflow/questions.py` | T2 (1): the `stack_config` gate in `validate` |
| `workflow/publication.py` | T2 (1): the kind guard at the top of `PublishStep.run` |
| `workflow/schemas.py` | T6 (1): stack models after `VerdictOut`; `SCHEMAS`/`FILES`/`SCHEMA_IDS` entries |
| `workflow/outputs.py` | T6 (1): `stack_verdict` joins the kinds whose Harness labels are normalised |
| `tests/fakes/fake_gh.py` | T4 (1): `pr view <n> --repo`, the `stack` state block, forbidden-command recording |
| `web/models.py` | T12 (3): stack models; `TaskDetailOut.stack_review_id`; `InboxOut.stack_reviews` |
| `web/api.py` | T12 (3): `include_router(stack_router(manager, engine))`; `task` fills `stack_review_id`; `inbox` fills `stack_reviews` |
| `orchestrator/tools.py`, `orchestrator/policy.py`, `orchestrator/prompt.py`, `core/snapshot.py` | T13 (3) only |
| `cli.py` | T14 (3): one `stack_cli.add_parsers(sub)` call and its dispatch |
| `tests/e2e/m4b_harness.py` | T15 (3) creates; T17-T19 (4) may append helpers at the end only |
| `web-ui/src/**` | T16 (4) only; T20 (5): `e2e/m4b.spec.ts`, `playwright.m4b.config.ts`, `package.json` script |

---
### Task 1: Migration, configuration, stack types and the M4 constants and signatures M4b needs

**Files:**
- Modify: `switchboard/src/switchboard/core/migrations.py` (append the M4b version to `MIGRATIONS`)
- Modify: `switchboard/src/switchboard/core/models.py` (`WORKFLOW_KINDS`, added by M4 Task 1)
- Modify: `switchboard/src/switchboard/config.py` (after `DeliverySettings`; `Settings`)
- Modify: `switchboard/src/switchboard/workflow/records.py` (constants, fenced at the end of the constants block)
- Modify: `switchboard/src/switchboard/workflow/transitions.py` (`create_workflow_tx`, `admit_tx`)
- Create: `switchboard/src/switchboard/workflow/stack/__init__.py` (empty), `workflow/stack/types.py`
- Test: `switchboard/tests/test_migration_m4b.py`

**Interfaces:**
- Consumes: M4 Task 1 (migration 4 tables, `models.WORKFLOW_KINDS`, `DeliverySettings`), M4 Task 2 (`records` constants, `transitions.create_workflow_tx`, `admit_tx`, `insert_step_tx`, `Conflict`), `core.worktrees.FileChange`.
- Produces:
  - Migration `STACK_VERSION` (= the last version on the base branch + 1; the test finds it by the table it creates).
  - `models.WORKFLOW_KINDS = ("manual", "deliver", "review_stack")`.
  - `config.StackReviewSettings` and `Settings.stack_review`.
  - `records`: `WORKFLOW_STATUSES` and `TERMINAL` gain `"completed"`; `STEP_KINDS` gains `"stack_gate", "review_pr", "review_combined"`; `AGENT_KINDS` gains `"review_pr", "review_combined"`; `GATE_KINDS = ("plan_gate", "stack_gate")` (new).
  - `transitions.create_workflow_tx(core, *, task_id, personas, cycle_cap, branch, base_ref, repo_slug, kind: str = "deliver") -> str`; `transitions.admit_tx(core, wf_id, *, by, via, start_sha, message_id, first_step: str = "plan", first_input: dict | None = None) -> str` (returns the first step's id). Both wrappers (`create_workflow`, `admit`) follow.
  - `workflow/stack/types.py` (below).

Migration (one statement per entry; additive):

```python
    (
        # M4b Task 1: stack reviews (M4b spec §11). Additive only. The version is
        # one more than the last entry on the base branch (5 without an M4L
        # migration); never renumber an applied migration.
        5,
        (
            "CREATE TABLE stack_reviews ("
            " id TEXT PRIMARY KEY, repo TEXT NOT NULL, repo_slug TEXT NOT NULL,"
            " prs_json TEXT NOT NULL, personas_json TEXT NOT NULL,"
            " draft_task_id TEXT REFERENCES tasks(id),"
            " created_by TEXT NOT NULL, created_via TEXT NOT NULL,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE INDEX stack_reviews_created ON stack_reviews(created_at)",
            "CREATE TABLE stack_snapshots ("
            " id TEXT PRIMARY KEY,"
            " review_id TEXT NOT NULL REFERENCES stack_reviews(id),"
            " seq INTEGER NOT NULL, task_id TEXT NOT NULL REFERENCES tasks(id),"
            " workflow_id TEXT NOT NULL REFERENCES workflows(id),"
            " digest TEXT NOT NULL, base_ref TEXT NOT NULL, base_sha TEXT NOT NULL,"
            " combined_base_sha TEXT NOT NULL, top_head_sha TEXT NOT NULL,"
            " agent_config_paths_json TEXT NOT NULL DEFAULT '[]',"
            " freshness TEXT NOT NULL DEFAULT 'current',"
            " freshness_json TEXT NOT NULL DEFAULT '[]', checked_at TEXT,"
            " notified_at TEXT, superseded_by TEXT, taken_at TEXT NOT NULL)",
            "CREATE UNIQUE INDEX stack_snapshot_seq ON stack_snapshots(review_id, seq)",
            "CREATE UNIQUE INDEX stack_snapshot_task ON stack_snapshots(task_id)",
            "CREATE UNIQUE INDEX stack_snapshot_workflow ON stack_snapshots(workflow_id)",
            "CREATE TABLE stack_snapshot_prs ("
            " snapshot_id TEXT NOT NULL REFERENCES stack_snapshots(id),"
            " position INTEGER NOT NULL, number INTEGER NOT NULL, url TEXT NOT NULL,"
            " title TEXT NOT NULL, author TEXT NOT NULL, state TEXT NOT NULL,"
            " is_draft INTEGER NOT NULL, is_cross_repo INTEGER NOT NULL,"
            " base_ref TEXT NOT NULL, base_sha TEXT NOT NULL,"
            " head_ref TEXT NOT NULL, head_sha TEXT NOT NULL,"
            " diff_base_sha TEXT NOT NULL, commits_json TEXT NOT NULL,"
            " commits_total INTEGER NOT NULL, files_json TEXT NOT NULL,"
            " files_total INTEGER NOT NULL, insertions INTEGER NOT NULL,"
            " deletions INTEGER NOT NULL,"
            " agent_config_paths_json TEXT NOT NULL DEFAULT '[]',"
            " body_excerpt TEXT NOT NULL DEFAULT '',"
            " PRIMARY KEY (snapshot_id, position))",
            "CREATE UNIQUE INDEX stack_snapshot_pr_number"
            " ON stack_snapshot_prs(snapshot_id, number)",
            "CREATE TABLE stack_findings ("
            " id TEXT PRIMARY KEY,"
            " snapshot_id TEXT NOT NULL REFERENCES stack_snapshots(id),"
            " step_id TEXT NOT NULL REFERENCES workflow_steps(id),"
            " output_id TEXT NOT NULL REFERENCES step_outputs(id),"
            " ref TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, scope TEXT NOT NULL,"
            " pr_number INTEGER, prs_json TEXT NOT NULL DEFAULT '[]',"
            " commit_sha TEXT, reviewed_sha TEXT NOT NULL, severity TEXT,"
            " file TEXT, line_start INTEGER, line_end INTEGER,"
            " summary_plain TEXT NOT NULL, body_json TEXT NOT NULL,"
            " created_at TEXT NOT NULL)",
            "CREATE INDEX stack_findings_snapshot ON stack_findings(snapshot_id)",
        ),
    ),
```

(Replace the literal `5` with the right number before committing if M4L added a migration; the comment stays.)

Configuration (`config.py`, after `DeliverySettings`, fenced):

```python
class StackReviewSettings(BaseModel):
    """M4b stack reviews (spec §11)."""

    model_config = ConfigDict(extra="forbid")

    max_prs: int = Field(default=8, ge=1, le=20)
    freshness_cache_seconds: int = Field(default=60, ge=10, le=3600)
    check_min_seconds: int = Field(default=10, ge=1, le=600)  # "Check now" spacing
    snapshot_timeout_seconds: int = Field(default=120, ge=10, le=600)
    max_commits_per_pr: int = Field(default=250, ge=10, le=1000)
    max_files_per_pr: int = Field(default=200, ge=10, le=1000)
    max_body_excerpt: int = Field(default=8000, ge=0, le=32000)
```

and in `Settings` (fenced): `stack_review: StackReviewSettings = Field(default_factory=StackReviewSettings)`.

`workflow/stack/types.py`:

```python
"""Plain data for M4b stack reviews (spec §1.2). No IO here."""

from dataclasses import dataclass, field
from typing import Any

from switchboard.core.worktrees import FileChange

REFUSAL_KINDS = (
    "bad_url", "too_many", "duplicate", "mixed_repos", "not_registered",
    "ambiguous_repo", "repo_guard", "github_off", "persona", "not_open",
    "wrong_order", "not_a_stack", "fork_below_top", "ref_lag", "not_restacked",
    "empty_pr", "moved_while_reading", "github_error", "git_error",
    "not_draft", "running", "not_found",
)
CONFLICT_KINDS = ("not_draft", "running")  # the API answers 409 for these


class StackRefused(Exception):
    """A stack request Core will not run. Nothing was written."""

    def __init__(self, kind: str, reason: str, fix: str = "",
                 suggestion: tuple[int, ...] | None = None) -> None:
        assert kind in REFUSAL_KINDS, kind
        super().__init__(f"{reason}; fix: {fix}" if fix else reason)
        self.kind, self.reason, self.fix, self.suggestion = kind, reason, fix, suggestion

    def to_detail(self) -> dict[str, Any]:
        return {"kind": self.kind, "reason": self.reason, "fix": self.fix,
                "suggested_order": list(self.suggestion) if self.suggestion else None}


@dataclass(frozen=True)
class PrRef:
    owner: str
    name: str
    number: int
    url: str  # canonical: https://github.com/<owner>/<name>/pull/<number>

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True)
class PrMeta:
    """`gh pr view` of one PR, parsed strictly (github_read.parse_meta)."""

    number: int
    url: str
    title: str
    author: str
    state: str  # OPEN | CLOSED | MERGED
    is_draft: bool
    is_cross_repo: bool
    base_ref: str
    head_ref: str
    head_sha: str
    body: str


@dataclass(frozen=True)
class Commit:
    sha: str
    subject: str


@dataclass(frozen=True)
class SnapshotPr:
    position: int  # 1 = bottom
    meta: PrMeta
    base_sha: str  # tip of meta.base_ref when fetched
    diff_base_sha: str
    commits: tuple[Commit, ...]
    commits_total: int
    files: tuple[FileChange, ...]
    files_total: int
    insertions: int
    deletions: int
    agent_config_paths: tuple[str, ...]

    @property
    def number(self) -> int:
        return self.meta.number

    @property
    def head_sha(self) -> str:
        return self.meta.head_sha


@dataclass(frozen=True)
class TakenSnapshot:
    id: str
    repo_slug: str
    prs: tuple[SnapshotPr, ...]
    base_ref: str
    base_sha: str
    combined_base_sha: str
    top_head_sha: str
    agent_config_paths: tuple[str, ...]
    digest: str


@dataclass(frozen=True)
class StackReviewRow:
    id: str
    repo: str
    repo_slug: str
    prs: tuple[dict[str, Any], ...]  # [{"number", "url"}] in the operator's order
    personas: dict[str, str]  # {"pr": id, "stack": id}
    draft_task_id: str | None
    created_by: str
    created_via: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class SnapshotRow:
    id: str
    review_id: str
    seq: int
    task_id: str
    workflow_id: str
    digest: str
    base_ref: str
    base_sha: str
    combined_base_sha: str
    top_head_sha: str
    agent_config_paths: tuple[str, ...]
    freshness: str  # current | stale | unknown
    changes: tuple[dict[str, Any], ...]
    checked_at: str | None
    notified_at: str | None
    superseded_by: str | None
    taken_at: str


@dataclass(frozen=True)
class SnapshotPrRow:
    snapshot_id: str
    position: int
    number: int
    url: str
    title: str
    author: str
    state: str
    is_draft: bool
    is_cross_repo: bool
    base_ref: str
    base_sha: str
    head_ref: str
    head_sha: str
    diff_base_sha: str
    commits: tuple[Commit, ...]
    commits_total: int
    files: tuple[dict[str, Any], ...]  # {"path", "added", "deleted"}
    files_total: int
    insertions: int
    deletions: int
    agent_config_paths: tuple[str, ...]
    body_excerpt: str


@dataclass(frozen=True)
class FindingRow:
    id: str
    snapshot_id: str
    step_id: str
    output_id: str
    ref: str
    kind: str  # packet | note
    scope: str  # pr | stack
    pr_number: int | None
    prs: tuple[int, ...]
    commit_sha: str | None
    reviewed_sha: str
    severity: str | None
    file: str | None
    line_start: int | None
    line_end: int | None
    summary_plain: str
    body: dict[str, Any]
    created_at: str


@dataclass(frozen=True)
class StepVerdict:
    """One accepted stack verdict, for display (from step_outputs.body_json)."""

    step_id: str
    scope: str
    pr_number: int | None
    verdict: str
    summary_plain: str


@dataclass(frozen=True)
class StackView:
    review: StackReviewRow
    snapshot: SnapshotRow | None
    prs: tuple[SnapshotPrRow, ...]
    findings: tuple[FindingRow, ...]
    verdicts: tuple[StepVerdict, ...]
    workflow_status: str | None
    step_states: dict[str, str] = field(default_factory=dict)  # "pr:12"/"stack" -> state
    history: tuple[SnapshotRow, ...] = ()
    persona_label: str = ""
```

`transitions` (fenced): `create_workflow_tx` takes `kind: str = "deliver"` and writes it instead of the literal `'deliver'` (a `kind` outside `models.WORKFLOW_KINDS[1:]` is a `ValueError`); `admit_tx` takes `first_step: str = "plan"` (one of `"plan"`, `"stack_gate"`, `"review_pr"`, else `ValueError`) and `first_input: dict | None = None`, and its last line becomes `return insert_step_tx(core, wf_id, first_step, input=first_input)`. The `admit` wrapper passes the keywords through.

Failure modes to pin: (1) a database at the previous version with workflows, steps, outputs and a held reservation migrates with every row intact, and a second run is a no-op; (2) the unique indexes refuse a second snapshot with the same `(review_id, seq)`, a second snapshot for one task or workflow, a second PR row with the same number in one snapshot, and a second finding with the same `ref`; (3) `create_workflow_tx` without `kind` still writes `deliver`; `kind="review_stack"` writes it; `kind="nonsense"` is a `ValueError` before any write; (4) `admit_tx` without `first_step` inserts `plan` exactly as before (an M4 delivery is unchanged); with `first_step="review_pr", first_input={...}` the first step has that kind and input; any `first_step` outside `("plan", "stack_gate", "review_pr")` (for example `"publish"`) is a `ValueError` before any write; (5) `records.TERMINAL` contains `completed` and M4's `decide` still treats `delivered`/`manual`/`cancelled` as before (an M4 `test_engine_decide.py` run stays green); (6) config: `stack_review: {max_prs: 0}`, `{max_prs: 21}`, an unknown key are refused with the field named; a config without `stack_review` loads with the defaults; (7) `StackRefused("nonsense", ...)` is an `AssertionError` (a typo in a refusal kind fails in tests, not in production); `str()` is "`<reason>; fix: <fix>`" and `to_detail()` carries the suggestion as a list.

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_migration_m4b.py
import sqlite3

import pytest
from pydantic import ValidationError

from switchboard.config import StackReviewSettings
from switchboard.core.migrations import MIGRATIONS, migrate
from switchboard.workflow import records, transitions
from switchboard.workflow.stack.types import StackRefused


def stack_version() -> int:
    for version, statements in MIGRATIONS:
        if any("CREATE TABLE stack_reviews" in s for s in statements):
            return version
    raise AssertionError("no M4b migration")


def test_stack_migration_is_last_and_additive(tmp_path):
    assert stack_version() == MIGRATIONS[-1][0]
    conn = sqlite3.connect(tmp_path / "db.sqlite")
    migrate(conn, MIGRATIONS[:-1])  # M4 (and M4L) only
    conn.execute(
        "INSERT INTO tasks (id, title, repo, body, status, created_at, updated_at)"
        " VALUES ('t_1', 'x', 'app', '', 'draft', 'now', 'now')"
    )
    before = conn.execute("SELECT * FROM tasks").fetchall()
    migrate(conn)
    migrate(conn)  # second run: no-op
    assert conn.execute("SELECT * FROM tasks").fetchall()[0][:5] == before[0][:5]
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"stack_reviews", "stack_snapshots", "stack_snapshot_prs", "stack_findings"} <= tables


def test_stack_unique_indexes(core_db):
    core, conn = core_db  # fixture from tests/workflow_fixtures.py (M4 Task 11)
    ...  # insert a review, a snapshot (seq 1), then assert IntegrityError for
    # (review_id, seq) twice, a second snapshot on the same task, the same PR
    # number twice in one snapshot, and the same finding ref twice


def test_admit_first_step_default_and_stack(core_db):
    core, _ = core_db
    wf = transitions.create_workflow(core, task_id=make_task(core), personas={"plan": "p"},
                                     cycle_cap=5, branch="sb/t", base_ref="main",
                                     repo_slug="octo/app")
    first = transitions.admit(core, wf, by="operator", via="api", start_sha="a" * 40,
                              message_id=None)
    assert records.get_step(core, first).kind == "plan"
    wf2 = transitions.create_workflow(core, task_id=make_task(core), personas={"pr": "p"},
                                      cycle_cap=0, branch="", base_ref="",
                                      repo_slug="octo/app", kind="review_stack")
    assert records.get_workflow(core, wf2).kind == "review_stack"
    s = transitions.admit(core, wf2, by="operator", via="api", start_sha="b" * 40,
                          message_id=None, first_step="review_pr",
                          first_input={"position": 1})
    assert records.get_step(core, s).input == {"position": 1}
    with pytest.raises(ValueError):
        transitions.create_workflow(core, task_id=make_task(core), personas={}, cycle_cap=0,
                                    branch="", base_ref="", repo_slug="o/a", kind="nonsense")


def test_constants():
    assert "completed" in records.TERMINAL and "completed" in records.WORKFLOW_STATUSES
    assert {"review_pr", "review_combined"} <= set(records.AGENT_KINDS)
    assert "stack_gate" in records.STEP_KINDS and "stack_gate" in records.GATE_KINDS


def test_stack_settings_bounds():
    assert StackReviewSettings().max_prs == 8
    for bad in ({"max_prs": 0}, {"max_prs": 21}, {"nope": 1}):
        with pytest.raises(ValidationError):
            StackReviewSettings(**bad)


def test_refusal_shape():
    r = StackRefused("wrong_order", "PR #12 is first", "bottom first", suggestion=(11, 12))
    assert str(r) == "PR #12 is first; fix: bottom first"
    assert r.to_detail()["suggested_order"] == [11, 12]
    with pytest.raises(AssertionError):
        StackRefused("nonsense", "x")
```

(`make_task` and `core_db` are small helpers appended to `tests/workflow_fixtures.py` in a `# M4b Task 1` block; `migrate(conn, migrations)` takes the list to apply (`core/migrations.py:94`). Fill in the `...` body: four `pytest.raises(sqlite3.IntegrityError)` blocks with literal inserts.)

- [ ] **Step 2: Run to verify failure**

Run: `cd switchboard && uv run pytest tests/test_migration_m4b.py -q`
Expected: FAIL (`ModuleNotFoundError: switchboard.workflow.stack`, then missing tables).

- [ ] **Step 3: Implement** the migration entry, the config model, the constants, the two keyword arguments and `types.py` as above.

- [ ] **Step 4: Run tests**

Run: `cd switchboard && uv run pytest tests/test_migration_m4b.py tests/test_migration_4.py tests/test_workflow_records.py tests/test_engine_decide.py -q && uv run ruff check src tests`
Expected: PASS (the M4 tests unchanged).

- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/core/migrations.py switchboard/src/switchboard/core/models.py switchboard/src/switchboard/config.py switchboard/src/switchboard/workflow/records.py switchboard/src/switchboard/workflow/transitions.py switchboard/src/switchboard/workflow/stack switchboard/tests/test_migration_m4b.py switchboard/tests/workflow_fixtures.py
git commit -m "feat(switchboard): M4b migration, stack review settings and types

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 2: Workflow kinds: the engine seam, action filter, recovery hook and publication guard

**Files:**
- Create: `switchboard/src/switchboard/workflow/kinds.py`
- Modify: `switchboard/src/switchboard/workflow/engine.py` (fenced `# M4b Task 2` blocks: `DeliveryEngine.__init__`, `advance`, `_perform`, `fail_step`, `queued_runtime`, `recover`)
- Modify: `switchboard/src/switchboard/workflow/agent_steps.py` (only if `reject` maps step kinds to output kinds: add `review_pr`/`review_combined` → `stack_verdict`)
- Modify: `switchboard/src/switchboard/workflow/questions.py` (`validate`: gate `stack_config`)
- Modify: `switchboard/src/switchboard/workflow/publication.py` (`PublishStep.run`: kind guard)
- Test: `switchboard/tests/test_workflow_kinds.py`

**Interfaces:**
- Consumes: M4 Task 11 (`DeliveryEngine`, its action classes `StartAgentStep`, `ReadOutput`, `RaiseGate`, `RunCoreStep`, `StepRunEnded`, `RaiseFailure`, `Finish`, `Wait`, `decide`, `fail_step`, `queued_runtime`, `recover`), M4 Task 9 (`questions.validate`), M4 Task 15 (`PublishStep`), Task 1 (constants).
- Produces (`workflow/kinds.py`):

```python
"""Workflow kinds other than M4's delivery (M4b spec §1.4).

A kind decides its own recipe and runs its own agent steps, gates and finish;
everything else (run start and completion, reservations, capacity, output
follow-ups, failure questions, the generic answer applier, recovery of runs)
is M4's. `kind_for(engine, "deliver")` is None: the delivery path never
changes. Kinds are resolved lazily, so a daemon built before a kind's module
exists waits with a reason instead of crashing."""

import importlib
import logging
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from switchboard.workflow.records import Step, WorkflowView

log = logging.getLogger(__name__)

KINDS: dict[str, str] = {
    "review_stack": "switchboard.workflow.stack.kind:StackKind",
}


class KindNotBuilt(RuntimeError):
    pass


class WorkflowKind(Protocol):
    name: str
    steps: Any  # an AgentSteps (M4) subclass: start(view, step), read(view, step)
    allowed_actions: tuple[str, ...]

    def decide(self, view: "WorkflowView") -> Any: ...
    def persona_key(self, step_kind: str) -> str | None: ...
    async def raise_gate(self, view: "WorkflowView", step: "Step") -> None: ...
    async def finish(self, view: "WorkflowView", status: str) -> None: ...
    async def recover(self) -> None: ...


def kind_for(engine: Any, wf_kind: str) -> WorkflowKind | None:
    if wf_kind == "deliver":
        return None
    cache: dict[str, WorkflowKind] = engine._kinds
    if wf_kind in cache:
        return cache[wf_kind]
    target = KINDS.get(wf_kind)
    if target is None:
        raise KindNotBuilt(f"unknown workflow kind {wf_kind!r}")
    module, _, attr = target.partition(":")
    try:
        cls = getattr(importlib.import_module(module), attr)
    except (ImportError, AttributeError) as exc:
        raise KindNotBuilt(f"workflow kind {wf_kind!r} is not built in this daemon") from exc
    cache[wf_kind] = kind = cls(engine)
    return kind


async def recover_kinds(engine: Any) -> None:
    """Startup: each built kind finishes what its last run left half done."""
    for name in KINDS:
        try:
            kind = kind_for(engine, name)
        except KindNotBuilt as exc:
            log.warning("%s", exc)
            continue
        try:
            await kind.recover()
        except Exception:
            log.exception("recovery of workflow kind %s failed", name)
```

- Produces (engine edits, all fenced):

```python
# DeliveryEngine.__init__ (end)
        self._kinds: dict[str, Any] = {}  # M4b Task 2: kinds.kind_for cache

# DeliveryEngine.advance, replacing `action = decide(view)`
                # M4b Task 2: a kind other than deliver decides for itself.
                try:
                    kind = kinds.kind_for(self, view.workflow.kind)
                except kinds.KindNotBuilt as exc:
                    self._waiting[wf_id] = str(exc)
                    log.error("workflow %s: %s", wf_id, exc)
                    return
                action = kind.decide(view) if kind is not None else decide(view)
                # end M4b Task 2

# DeliveryEngine._perform, first lines
        # M4b Task 2: a kind runs its own agent steps, gates and finish;
        # StepRunEnded and RaiseFailure fall through to M4's generic handling.
        kind = kinds.kind_for(self, view.workflow.kind)
        if kind is not None:
            if isinstance(action, StartAgentStep):
                return await kind.steps.start(view, records.get_step(self.core, action.step_id))
            if isinstance(action, ReadOutput):
                return await kind.steps.read(view, records.get_step(self.core, action.step_id))
            if isinstance(action, RaiseGate):
                return await kind.raise_gate(view, records.get_step(self.core, action.step_id))
            if isinstance(action, Finish):
                return await kind.finish(view, action.status)
            if isinstance(action, RunCoreStep):
                raise RuntimeError(f"workflow kind {kind.name} has no core step {action.kind}")
        # end M4b Task 2

# DeliveryEngine.fail_step, before the transaction
        # M4b Task 2: a kind offers only the actions it can apply.
        kind = kinds.kind_for(self, view.workflow.kind)
        if kind is not None:
            actions = [a for a in actions if a in kind.allowed_actions] or ["cancel"]
            plan = {a: p for a, p in (plan or {}).items() if a in actions}
        # end M4b Task 2

# DeliveryEngine.queued_runtime: the persona key of the open step
        # M4b Task 2
        kind = kinds.kind_for(self, wf.kind)
        key = kind.persona_key(step.kind) if kind is not None else STEP_PERSONA[step.kind]
        # end M4b Task 2

# DeliveryEngine.recover, after core_steps.recover and before advancing workflows
        await kinds.recover_kinds(self)  # M4b Task 2
```

(`STEP_PERSONA` stands for whatever mapping M4's `queued_runtime` uses today, `{"plan": "plan", "build": "build", "review": "review"}`; keep its name.)

`questions.validate` (fenced): the branch that checks `action ∈ body["actions"]` for `body["gate"] == "agent_config"` also covers `"stack_config"`.

`PublishStep.run` (fenced, first lines):

```python
        # M4b Task 2: only a delivery publishes (M4b spec §9).
        if view.workflow.kind != "deliver":
            return await self.e.fail_step(
                view, step, error_kind="internal",
                detail=f"a {view.workflow.kind} workflow never publishes",
                actions=["cancel"])
        # end M4b Task 2
```

Failure modes to pin: (1) a `deliver` workflow takes exactly the M4 path: `kind_for(engine, "deliver") is None`, and every `m4_*` E2E artifact is byte-identical after this task; (2) an unknown kind or a kind whose module is missing makes `advance` return with the waiting reason ("workflow kind 'review_stack' is not built in this daemon"), logs once per advance, and never raises out of `advance` (which would fail the step); (3) with a test kind registered (monkeypatched `KINDS` entry pointing at a class in the test module), `StartAgentStep`/`ReadOutput`/`RaiseGate`/`Finish` reach the kind's methods with the open step, `StepRunEnded` reaches M4's generic handler, `RunCoreStep` raises (and `advance` turns that into a failure question through `_fail_unexpected`); (4) `fail_step` for a kind with `allowed_actions = ("retry_step", "cancel")` called with `["retry_step", "manual", "cancel"]` raises a question offering exactly `retry_step`, `cancel`, and its `plan` keeps only those keys; an empty intersection still offers `cancel`; (5) `queued_runtime` for a waiting `review_pr` step returns the runtime of `personas["pr"]`; (6) `recover_kinds` calls each built kind's `recover` once and survives a kind whose `recover` raises; (7) `validate` accepts `{"action": "allow"}` on a `stack_config` gate whose actions are `["allow", "cancel"]` and refuses `deny`; the orchestrator (`by="orchestrator"`) is still refused; (8) a publish step on a `review_stack` workflow (inserted by hand) fails with the internal error, no op row and no `gh` call.

- [ ] **Step 1: Write the failing tests** (`tests/test_workflow_kinds.py`, using M4's `world` fixture: a `FakeKind` class in the test module records calls; `monkeypatch.setitem(kinds.KINDS, "review_stack", "tests.test_workflow_kinds:FakeKind")`; a workflow created with `kind="review_stack"` and admitted with `first_step="review_pr"`; one test per failure mode above.)

```python
class FakeKind:
    name = "review_stack"
    allowed_actions = ("retry_step", "cancel")

    def __init__(self, engine):
        self.engine, self.calls = engine, []
        self.steps = self

    def decide(self, view):
        from switchboard.workflow.engine import Finish, StartAgentStep, Wait
        s = view.open_step
        if s is None:
            return Finish("completed") if view.workflow.status == "active" else Wait("done")
        return StartAgentStep(s.id) if s.state == "pending" else Wait("x")

    def persona_key(self, step_kind):
        return {"review_pr": "pr", "review_combined": "stack"}.get(step_kind)

    async def start(self, view, step):
        self.calls.append(("start", step.kind))
        from switchboard.workflow import transitions
        transitions.close_and_next(self.engine.core, step.id, "succeeded", None)

    async def read(self, view, step):
        self.calls.append(("read", step.kind))

    async def raise_gate(self, view, step):
        self.calls.append(("gate", step.kind))

    async def finish(self, view, status):
        self.calls.append(("finish", status))
        from switchboard.workflow import transitions
        transitions.set_status(self.engine.core, view.workflow.id, "completed")

    async def recover(self):
        self.calls.append(("recover",))
```

- [ ] **Step 2: Run to verify failure**

Run: `cd switchboard && uv run pytest tests/test_workflow_kinds.py -q`
Expected: FAIL (`ModuleNotFoundError: switchboard.workflow.kinds`).

- [ ] **Step 3: Implement** `kinds.py` and the fenced edits above.

- [ ] **Step 4: Run tests**

Run: `cd switchboard && uv run pytest tests/test_workflow_kinds.py tests/test_engine_decide.py tests/test_agent_steps.py tests/test_publication.py tests/test_workflow_questions.py -q && SWITCHBOARD_UPDATE_ARTIFACTS= uv run pytest tests/e2e -q -k m4_ && git status --short tests/e2e/artifacts`
Expected: PASS; no artifact changed.

- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/kinds.py switchboard/src/switchboard/workflow/engine.py switchboard/src/switchboard/workflow/agent_steps.py switchboard/src/switchboard/workflow/questions.py switchboard/src/switchboard/workflow/publication.py switchboard/tests/test_workflow_kinds.py
git commit -m "feat(switchboard): M4b workflow kinds seam in the delivery engine

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 3: PR URL parsing and repository matching

**Files:**
- Create: `switchboard/src/switchboard/workflow/stack/urls.py`
- Test: `switchboard/tests/test_stack_urls.py`

**Interfaces:**
- Consumes: Task 1 (`PrRef`, `StackRefused`), M4 Task 12 (`intake.slug_for(repo) -> str`, raising `AdmissionRefused`), `Config.repos`.
- Produces:

```python
"""Pull-request URLs for stack reviews (M4b spec §2.2). Pure, except
repo_for, which reads each registered repo's slug (git config; blocking)."""

import re
from collections.abc import Sequence

from switchboard.config import Config, RepoConfig
from switchboard.workflow import intake
from switchboard.workflow.stack.types import PrRef, StackRefused

PR_URL_RE = re.compile(
    r"https://github\.com/"
    r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/"
    r"(?P<name>[A-Za-z0-9._-]{1,100})/pull/(?P<number>[1-9][0-9]{0,8})"
    r"(?:/(?:files|commits|checks)(?:/[^\s?#]*)?)?/?(?:[?#]\S*)?"
)
_SPLIT = re.compile(r"[\s,]+")
URL_HELP = "use links like https://github.com/owner/repo/pull/12, bottom of the stack first"


def split_items(items: Sequence[str]) -> list[str]:
    """One item may hold several URLs (a pasted block); Telegram wraps links in <>."""
    words: list[str] = []
    for item in items:
        for word in _SPLIT.split(item.strip()):
            word = word.strip().removeprefix("<").removesuffix(">")
            if word:
                words.append(word)
    return words


def parse_pr_url(text: str) -> PrRef:
    m = PR_URL_RE.fullmatch(text)
    if m is None or m["name"] in (".", ".."):
        raise StackRefused("bad_url", f"not a GitHub pull request URL: {text[:200]!r}",
                           URL_HELP)
    owner, name, number = m["owner"], m["name"], int(m["number"])
    return PrRef(owner, name, number, f"https://github.com/{owner}/{name}/pull/{number}")


def parse_pr_list(items: Sequence[str], *, max_prs: int) -> list[PrRef]:
    words = split_items(items)
    if not words:
        raise StackRefused("bad_url", "no pull request URLs", URL_HELP)
    if len(words) > max_prs:
        raise StackRefused("too_many", f"{len(words)} pull requests; at most {max_prs}",
                           "review a shorter stack, or raise stack_review.max_prs")
    refs = [parse_pr_url(w) for w in words]
    slugs = sorted({r.slug.casefold() for r in refs})
    if len(slugs) > 1:
        raise StackRefused("mixed_repos", "the pull requests are in different repositories: "
                           + ", ".join(slugs), "a stack lives in one repository")
    seen: set[int] = set()
    for r in refs:
        if r.number in seen:
            raise StackRefused("duplicate", f"PR #{r.number} is listed twice",
                               "list each PR once")
        seen.add(r.number)
    return refs


def repo_for(config: Config, refs: Sequence[PrRef], *,
             alias: str | None = None) -> tuple[RepoConfig, str]:
    """The registered repo whose slug is the PRs' repository (case-insensitive)."""
    want = refs[0].slug.casefold()
    matches: list[tuple[RepoConfig, str]] = []
    for repo in config.repos:
        try:
            slug = intake.slug_for(repo)
        except intake.AdmissionRefused:
            continue  # a repo with no usable slug cannot be this one
        if slug.casefold() == want:
            matches.append((repo, slug))
    if alias is not None:
        matches = [m for m in matches if m[0].alias == alias]
    if not matches:
        raise StackRefused("not_registered", f"{refs[0].slug} is not a registered repository"
                           + (f" (as {alias!r})" if alias else ""),
                           f"switchboard repo add {refs[0].slug}, or the dashboard's Add repo")
    if len(matches) > 1:
        raise StackRefused("ambiguous_repo", f"{refs[0].slug} is registered as "
                           + ", ".join(m[0].alias for m in matches),
                           "name the repo alias in the request")
    return matches[0]
```

Failure modes to pin: (1) accepted: the plain URL; with `/files`, `/commits`, `/commits/<sha>`, `/checks`, a trailing `/`, `?w=1`, `#discussion_r1`; wrapped in `<…>`; several in one string separated by spaces, commas or newlines; (2) refused `bad_url`: `http://`, `www.github.com`, `github.com/...` without scheme, `/issues/12`, `/pull/0`, `/pull/12abc`, an owner starting with `-`, a name `..`, a 40-digit number, `owner/repo#12`, a `javascript:` string, an empty list; the message never echoes more than 200 characters; (3) `too_many` at `max_prs + 1`; `duplicate` for the same number twice even with different suffixes; `mixed_repos` for `Octo/App` and `octo/other` but not for `Octo/App` and `octo/app` (GitHub slugs are case-insensitive); (4) `repo_for`: zero matches → `not_registered` with the `repo add` fix; two aliases on one slug → `ambiguous_repo`, resolved by `alias`; a repo whose slug cannot be read is skipped, not an error; the matching is case-insensitive and returns the registered slug's spelling.

- [ ] **Step 1: Write the failing tests** (`tests/test_stack_urls.py`: parametrised accept/refuse tables for (1)-(3); `repo_for` with a `Config` built in the test from two temp repos whose `github:` keys are set, plus one with neither key nor origin.)
- [ ] **Step 2: Run to verify failure** — `cd switchboard && uv run pytest tests/test_stack_urls.py -q` → FAIL (module missing).
- [ ] **Step 3: Implement** `urls.py` as above.
- [ ] **Step 4: Run tests** — `uv run pytest tests/test_stack_urls.py -q && uv run ruff check src/switchboard/workflow/stack tests/test_stack_urls.py` → PASS.
- [ ] **Step 5: Commit** — `git add switchboard/src/switchboard/workflow/stack/urls.py switchboard/tests/test_stack_urls.py && git commit -m "feat(switchboard): M4b pull request URL parsing and repo matching"` (with the trailer).

---

### Task 4: Read-only GitHub access: `pr view`, the snapshot fetch, allowlists and the fake gh

**Files:**
- Create: `switchboard/src/switchboard/workflow/stack/github_read.py`
- Modify: `switchboard/tests/fakes/fake_gh.py` (fenced `# M4b Task 4`)
- Test: `switchboard/tests/test_stack_github_read.py`

**Interfaces:**
- Consumes: M4 Task 6 (`github_pr.gh_json_strict(auth, args, *, timeout, runner)`, `GhUncertain`, `GhFailed`), M4 Task 4 (`gitops.remote_url(slug)`, `gitops.HEX40`), M3c (`github.GitHubAuth`, `run_git_authed`, `run_cmd`, `Runner`), `worktrees._git`, `worktrees.WorktreeError`, Task 1 (`PrMeta`, `StackRefused`).
- Produces:

```python
"""The only GitHub access stack reviews have (M4b spec §9): `gh pr view` and a
`git fetch` into refs/switchboard/stack/<snapshot>/. Both build their own
argv from validated values and check it against an allowlist before it runs;
anything else is a ReadOnlyViolation, which is a bug, never a user error."""

import asyncio
import re
from collections.abc import Mapping, Sequence
from typing import Any

from switchboard.config import RepoConfig
from switchboard.core import github, worktrees
from switchboard.workflow import gitops
from switchboard.workflow.github_pr import GhUncertain, gh_json_strict
from switchboard.workflow.stack.types import PrMeta, StackRefused

PR_FIELDS = ("number,url,title,author,state,isDraft,isCrossRepository,"
             "baseRefName,headRefName,headRefOid,body")
BRANCH_RE = re.compile(
    r"^(?!-)(?!.*\.\.)(?!.*@\{)(?!.*//)(?!.*\.lock(?:/|$))[A-Za-z0-9._/-]{1,200}(?<![/.])$")
SNAP_RE = re.compile(r"^ss_[0-9a-f]{12}$")
_FORBIDDEN = frozenset({
    "create", "comment", "review", "merge", "edit", "close", "reopen", "ready",
    "lock", "unlock", "delete", "api", "--web", "-w", "-X", "--method", "--body",
    "--add-label", "--remove-label",
})
_PULL_SRC = re.compile(r"^refs/pull/[1-9][0-9]{0,8}/head$")


class ReadOnlyViolation(RuntimeError):
    pass


def check_gh_args(args: Sequence[str]) -> None:
    if list(args[:2]) != ["pr", "view"] or any(a in _FORBIDDEN for a in args[2:]):
        raise ReadOnlyViolation(f"stack reviews may only run `gh pr view`, not {list(args[:3])}")


def _bad(number: int) -> GhUncertain:
    return GhUncertain(f"GitHub answered something unexpected for PR #{number}")


def parse_meta(data: Any, *, number: int, slug: str) -> PrMeta:
    if not isinstance(data, dict) or data.get("number") != number:
        raise _bad(number)
    url, author = data.get("url"), data.get("author")
    want = f"https://github.com/{slug}/pull/{number}".casefold()
    fields = (data.get("title"), data.get("state"), data.get("baseRefName"),
              data.get("headRefName"), data.get("headRefOid"))
    if (not isinstance(url, str) or url.casefold() != want
            or not isinstance(author, dict) or not isinstance(author.get("login"), str)
            or not all(isinstance(f, str) for f in fields)
            or data.get("state") not in ("OPEN", "CLOSED", "MERGED")
            or not isinstance(data.get("isDraft"), bool)
            or not isinstance(data.get("isCrossRepository"), bool)
            or not gitops.HEX40.fullmatch(data["headRefOid"])
            or not BRANCH_RE.fullmatch(data["baseRefName"])
            or not BRANCH_RE.fullmatch(data["headRefName"])):
        raise _bad(number)
    body = data.get("body") or ""
    if not isinstance(body, str):
        raise _bad(number)
    return PrMeta(number=number, url=url, title=data["title"][:500],
                  author=author["login"][:100], state=data["state"],
                  is_draft=data["isDraft"], is_cross_repo=data["isCrossRepository"],
                  base_ref=data["baseRefName"], head_ref=data["headRefName"],
                  head_sha=data["headRefOid"], body=body)


async def pr_view(auth: github.GitHubAuth, slug: str, number: int, *,
                  runner: github.Runner = github.run_cmd, timeout: float = 30.0) -> PrMeta:
    args = ["pr", "view", str(number), "--repo", slug, "--json", PR_FIELDS]
    check_gh_args(args)
    data = await gh_json_strict(auth, args, timeout=timeout, runner=runner)
    return parse_meta(data, number=number, slug=slug)


async def pr_views(auth: github.GitHubAuth, slug: str, numbers: Sequence[int], *,
                   runner: github.Runner = github.run_cmd, concurrency: int = 4) -> list[PrMeta]:
    gate = asyncio.Semaphore(concurrency)

    async def one(n: int) -> PrMeta:
        async with gate:
            return await pr_view(auth, slug, n, runner=runner)

    return list(await asyncio.gather(*(one(n) for n in numbers)))


def pull_ref(snap_id: str, number: int) -> str:
    return f"refs/switchboard/stack/{snap_id}/pull/{number}"


def base_ref_name(snap_id: str, position: int) -> str:
    return f"refs/switchboard/stack/{snap_id}/base/{position}"


def refspecs(snap_id: str, metas: Sequence[PrMeta]) -> list[str]:
    specs: list[str] = []
    for position, m in enumerate(metas, 1):
        specs.append(f"+refs/pull/{m.number}/head:{pull_ref(snap_id, m.number)}")
        specs.append(f"+refs/heads/{m.base_ref}:{base_ref_name(snap_id, position)}")
    return specs


def check_refspecs(snap_id: str, specs: Sequence[str]) -> None:
    if not SNAP_RE.fullmatch(snap_id):
        raise ReadOnlyViolation(f"bad snapshot id {snap_id!r}")
    prefix = f"refs/switchboard/stack/{snap_id}/"
    for spec in specs:
        src, sep, dst = spec.removeprefix("+").partition(":")
        branch = src.removeprefix("refs/heads/")
        ok_src = _PULL_SRC.fullmatch(src) or (
            src.startswith("refs/heads/") and BRANCH_RE.fullmatch(branch))
        if not sep or not ok_src or not dst.startswith(prefix) or ".." in dst:
            raise ReadOnlyViolation(f"refspec {spec!r} is not a stack snapshot fetch")


def fetch_stack(auth: github.GitHubAuth, repo: RepoConfig, slug: str, snap_id: str,
                metas: Sequence[PrMeta], *, timeout: float = 120.0) -> Mapping[str, str]:
    """Blocking: fetch every PR head and base branch into the snapshot's refs and
    return {destination ref: commit sha}. Raises worktrees.WorktreeError."""
    specs = refspecs(snap_id, metas)
    check_refspecs(snap_id, specs)
    args = ["fetch", "--no-tags", "--no-write-fetch-head", "--quiet",
            gitops.remote_url(slug), *specs]
    assert args[0] == "fetch"
    github.run_git_authed(auth, repo.path, args, timeout=timeout)
    out: dict[str, str] = {}
    for spec in specs:
        dst = spec.partition(":")[2]
        out[dst] = worktrees._git(repo.path, "rev-parse", "--verify", "--quiet",
                                  f"{dst}^{{commit}}").strip()
    return out
```

Fake gh (`tests/fakes/fake_gh.py`, fenced): a state block `"stack": {"remote": "<bare repo path>", "slug": "octo/app", "prs": {"11": {"title", "author", "state", "isDraft", "isCrossRepository", "baseRefName", "headRefName", "body"}}}`; `pr view <number> --repo <slug> --json <fields>` answers from it with `headRefOid` = `git --git-dir <remote> rev-parse refs/pull/<n>/head` at call time and `url` = `https://github.com/<slug>/pull/<n>`, honours `fail.view` (`"error"` → exit 1, `"timeout"` → sleep 120 s, `"garbage"` → prints `{}`), and records every call; any of `pr create|comment|review|merge|edit|close|reopen|ready`, `api` with `-X`/`--method` other than GET, or `repo edit` appends the argv to `state["forbidden"]` and exits 1 (M4's own `pr create` stays allowed: the E2E publication scenarios use it; the M4b harness turns `pr create` into a forbidden command by setting `state["read_only"] = true`).

Failure modes to pin: (1) `check_gh_args` refuses `pr create`, `pr comment`, `pr review --approve`, `pr merge`, `pr edit --add-label`, `pr view --web`, `api -X POST`, `api repos/...`, and `pr view 1 --comment` before any process starts (assert the runner was never called); (2) `parse_meta` refuses a reply for another number, another repo's URL, a missing `headRefOid`, a 39-hex SHA, a `baseRefName` of `../x`, `-x`, `a..b`, `refs@{1}`, `x.lock`, an unknown state, `isDraft: "false"`, `author: null`; a `null` body is `""`; a 1 MB body is kept whole here (capped later); (3) `pr_views` keeps the input order whatever order the replies arrive in, runs at most 4 at once, and one failure fails the whole call; (4) `refspecs` puts every destination under `refs/switchboard/stack/<ss>/`, and `check_refspecs` refuses a destination `refs/heads/main`, `refs/remotes/origin/x`, a source `refs/heads/../x`, a missing `:`, a snapshot id `ss_../`; (5) `fetch_stack` against a local bare repo with `refs/pull/11/head` (via an `insteadOf` HOME, as M4's gitops tests do) writes exactly the snapshot refs, nothing under `refs/heads`, `refs/remotes` or `.git/config` (compare `git for-each-ref` and the config bytes before/after), and returns the SHAs; a missing `refs/pull/<n>/head` is a `WorktreeError`; (6) the fake gh refuses and records mutating commands when `read_only` is set.

AST guard (in the same test file):

```python
def test_stack_package_never_reaches_publication():
    import ast
    from pathlib import Path

    import switchboard.workflow.stack as pkg

    banned = {"push_sha", "ls_remote", "create_pr", "list_prs", "gh_text",
              "publication", "PublishStep", "body_render"}
    for path in Path(pkg.__file__).parent.glob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or "", *(a.name for a in node.names)]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.Attribute):
                names = [node.attr]
            elif isinstance(node, ast.Constant) and node.value == "push":
                names = ["push"]
            hit = {n.rsplit(".", 1)[-1] for n in names} & (banned | {"push"})
            assert not hit, f"{path.name}: {hit}"
```

- [ ] **Step 1: Write the failing tests** (`tests/test_stack_github_read.py`: a `Runner` stub recording argv for (1)-(3); a bare repo fixture with `update-ref refs/pull/11/head` for (5); the fake gh driven as a subprocess for (6); the AST guard.)
- [ ] **Step 2: Run to verify failure** — `cd switchboard && uv run pytest tests/test_stack_github_read.py -q` → FAIL.
- [ ] **Step 3: Implement** `github_read.py` and the fake gh block.
- [ ] **Step 4: Run tests** — `uv run pytest tests/test_stack_github_read.py tests/test_github_pr.py -q && uv run ruff check src tests` → PASS.
- [ ] **Step 5: Commit** — `feat(switchboard): M4b read-only GitHub access for stack snapshots` (with the trailer).

---

### Task 5: Snapshot measurement: order verification, suggested order, diff bases, digest

**Files:**
- Create: `switchboard/src/switchboard/workflow/stack/snapshot.py`
- Create: `switchboard/tests/stack_fixtures.py` (a local git stack builder: `build_stack(tmp_path) -> Stack` with a repo, branches `stack-a/b/c` on `main`, fixed commit dates, and `metas(...)` returning matching `PrMeta`s; reused by Tasks 6, 10, 11)
- Test: `switchboard/tests/test_stack_snapshot.py`

**Interfaces:**
- Consumes: Task 1 (types), Task 4 (`pull_ref`, `base_ref_name`) — import by name; if Task 4 is not merged in this worktree yet, the two one-line helpers are duplicated in the test, not in the module — M4 Task 4 (`gitops.is_ancestor(repo, a, b)`, `gitops.agent_config_paths(paths)`, `gitops.show_at(repo, sha, path, cap)`, `gitops.exists_at(repo, sha, path)`, `gitops.HEX40`), M4 Task 5 (`validation.canonical`), `worktrees._git`, `worktrees._numstat`, `worktrees._DIFF`.
- Produces:

```python
"""Measure a stack from fetched refs (M4b spec §3, §4). Blocking git; call
from asyncio.to_thread. order_problems/suggest_order are pure."""

import hashlib
from collections.abc import Mapping, Sequence

from switchboard.config import RepoConfig
from switchboard.core import worktrees
from switchboard.workflow import gitops
from switchboard.workflow.stack.github_read import base_ref_name, pull_ref
from switchboard.workflow.stack.types import (
    Commit, PrMeta, SnapshotPr, StackRefused, TakenSnapshot,
)
from switchboard.workflow.validation import canonical

LINE_CAP = 2 * 1024 * 1024


class Moved(Exception):
    """A PR head changed between `gh pr view` and the fetch (retry once)."""

    def __init__(self, number: int) -> None:
        super().__init__(number)
        self.number = number


class RefLag(Exception):
    """A base branch tip is not the previous PR's head (retry once)."""

    def __init__(self, number: int, prev: int) -> None:
        super().__init__(number, prev)
        self.number, self.prev = number, prev


def _chain(nums: Sequence[int]) -> str:
    return ", ".join(f"#{n}" for n in nums)


def suggest_order(metas: Sequence[PrMeta]) -> tuple[int, ...] | None:
    """The one chain these PRs form, bottom first, or None."""
    by_head: dict[str, PrMeta] = {}
    for m in metas:
        if not m.is_cross_repo:
            if m.head_ref in by_head:
                return None  # two PRs from one branch
            by_head[m.head_ref] = m
    roots = [m for m in metas if by_head.get(m.base_ref) in (None, m)]
    if len(roots) != 1:
        return None
    child: dict[int, PrMeta] = {}
    for m in metas:
        if m is roots[0]:
            continue
        parent = by_head.get(m.base_ref)
        if parent is None or parent is m or parent.number in child:
            return None  # not stacked on a listed PR, or a branch point
        child[parent.number] = m
    chain = [roots[0]]
    while chain[-1].number in child and len(chain) <= len(metas):
        chain.append(child[chain[-1].number])
    if len(chain) != len(metas) or any(m.is_cross_repo for m in chain[:-1]):
        return None
    return tuple(m.number for m in chain)


def order_problems(metas: Sequence[PrMeta]) -> StackRefused | None:
    """The supplied order, checked on metadata alone (spec §3.3)."""
    for m in metas:
        if m.state != "OPEN":
            return StackRefused(
                "not_open", f"PR #{m.number} is {m.state.lower()}; remove it from the list",
                "the next PR's base is probably the default branch now; check it on GitHub")
    for k in range(1, len(metas)):
        prev, cur = metas[k - 1], metas[k]
        if prev.is_cross_repo:
            return StackRefused(
                "fork_below_top", f"PR #{prev.number} comes from a fork, so no PR can be "
                f"stacked on it", "a fork PR can only be the top of the stack")
        if cur.base_ref != prev.head_ref:
            reason = (f"PR #{cur.number}'s base is `{cur.base_ref}`, but the PR before it "
                      f"(#{prev.number}) has head `{prev.head_ref}`")
            order = suggest_order(metas)
            if order is not None and order != tuple(m.number for m in metas):
                return StackRefused("wrong_order", f"{reason}. Did you mean {_chain(order)}?",
                                    "list the PRs bottom first", suggestion=order)
            pairs = "; ".join(f"#{m.number} {m.base_ref} ← {m.head_ref}" for m in metas)
            return StackRefused("not_a_stack", f"{reason}; these PRs do not form one stack "
                                f"({pairs})", "list only PRs that build on each other")
    return None


def commits_in(repo: RepoConfig, base: str, head: str, limit: int) -> tuple[tuple[Commit, ...], int]:
    total = int(worktrees._git(repo.path, "rev-list", "--count", f"{base}..{head}").strip())
    out = worktrees._git(repo.path, "log", "--reverse", "--format=%H%x00%s",
                         f"{base}..{head}")
    commits = []
    for line in out.splitlines()[:limit]:
        sha, _, subject = line.partition("\0")
        commits.append(Commit(sha, subject[:200]))
    return tuple(commits), total


def snapshot_digest(slug: str, prs: Sequence[SnapshotPr]) -> str:
    doc = {"repo": slug, "prs": [
        {"position": p.position, "number": p.number, "base_ref": p.meta.base_ref,
         "base_sha": p.base_sha, "head_ref": p.meta.head_ref, "head_sha": p.head_sha,
         "diff_base_sha": p.diff_base_sha} for p in prs]}
    return "sha256:" + hashlib.sha256(canonical(doc)).hexdigest()


def measure_stack(repo: RepoConfig, slug: str, snap_id: str, metas: Sequence[PrMeta],
                  refs: Mapping[str, str], *, max_commits: int = 250,
                  max_files: int = 200) -> TakenSnapshot:
    prs: list[SnapshotPr] = []
    for position, m in enumerate(metas, 1):
        head = refs[pull_ref(snap_id, m.number)]
        tip = refs[base_ref_name(snap_id, position)]
        if head != m.head_sha:
            raise Moved(m.number)
        if position == 1:
            diff_base = worktrees._git(repo.path, "merge-base", tip, head).strip()
        else:
            prev = prs[-1]
            if tip != prev.head_sha:
                raise RefLag(m.number, prev.number)
            if not gitops.is_ancestor(repo, prev.head_sha, head):
                raise StackRefused(
                    "not_restacked", f"PR #{m.number} is not based on the current head of "
                    f"PR #{prev.number} (`{prev.head_sha[:7]}`)",
                    "restack the PRs above it (for example `git rebase --update-refs`), "
                    "push, and try again")
            diff_base = prev.head_sha
        if diff_base == head:
            raise StackRefused("empty_pr", f"PR #{m.number} has no commits of its own",
                               "remove it from the list")
        commits, total = commits_in(repo, diff_base, head, max_commits)
        files = worktrees._numstat(
            worktrees._git(repo.path, "diff", *worktrees._DIFF, diff_base, head))
        prs.append(SnapshotPr(
            position=position, meta=m, base_sha=tip, diff_base_sha=diff_base,
            commits=commits, commits_total=total, files=tuple(files[:max_files]),
            files_total=len(files), insertions=sum(f.added or 0 for f in files),
            deletions=sum(f.deleted or 0 for f in files),
            agent_config_paths=tuple(gitops.agent_config_paths([f.path for f in files])),
        ))
    paths = tuple(sorted({p for pr in prs for p in pr.agent_config_paths}))
    return TakenSnapshot(
        id=snap_id, repo_slug=slug, prs=tuple(prs), base_ref=metas[0].base_ref,
        base_sha=prs[0].base_sha, combined_base_sha=prs[0].diff_base_sha,
        top_head_sha=prs[-1].head_sha, agent_config_paths=paths,
        digest=snapshot_digest(slug, prs))


class RepoGitFacts:
    """The git questions check_stack_verdict asks (Task 6's GitFacts protocol)."""

    def __init__(self, repo: RepoConfig) -> None:
        self.repo = repo

    def exists_at(self, sha: str, path: str) -> bool:
        return gitops.exists_at(self.repo, sha, path)

    def line_count(self, sha: str, path: str) -> int | None:
        text = gitops.show_at(self.repo, sha, path, LINE_CAP)
        if text is None:
            return None  # binary, over the cap, or missing: lines are not checked
        return text.count("\n") + (0 if not text or text.endswith("\n") else 1)

    def in_range(self, sha: str, base: str, head: str) -> bool:
        if not gitops.HEX40.fullmatch(sha):
            return False
        return gitops.is_ancestor(self.repo, sha, head) and not gitops.is_ancestor(
            self.repo, sha, base)
```

(`gitops.is_ancestor` must return False, not raise, for an unknown object; if M4's raises `WorktreeError` there, `in_range` catches it and returns False.)

Failure modes to pin: (1) the correct order `[a, b, c]` → no problem; `[b, a, c]` → `wrong_order` with `suggestion (a, b, c)` and both refs in the reason; three PRs on `main` (siblings) → `not_a_stack`; a branch point (two PRs on `stack-a`) → `not_a_stack`; a cycle (`a ← b`, `b ← a`) → `not_a_stack` without looping; (2) a closed or merged PR anywhere → `not_open` before any order check; (3) a fork PR at the top is fine; a fork PR in the middle → `fork_below_top`; (4) `measure_stack` on the fixture stack: PR 1's `diff_base` is `merge-base(main, a)` even after `main` moved (a commit on `main` after `stack-a` branched); PRs 2 and 3 use the previous head; commits and files are exactly each PR's own; the combined base is PR 1's diff base and the top head is `c`; (5) amend `stack-a` without rebasing `stack-b` → `not_restacked` naming #12 and the new head; (6) a base branch tip that is not the previous head (simulate GitHub lag by pointing the snapshot base ref elsewhere) → `RefLag`; a pull head unlike `headRefOid` → `Moved`; (7) a PR with no commits beyond its base → `empty_pr`; (8) the digest changes when any head, base or ref name changes and is stable across runs (canonical JSON); (9) more than `max_commits` commits keeps the oldest `max_commits` and the true total; (10) agent-config paths per PR and their union (`.claude/settings.json` in PR 3 only); (11) `RepoGitFacts.in_range` is True for PR 2's own commits and False for PR 1's commits, for the head of PR 3, for a non-hex string and for an unknown SHA; `line_count` counts a file without a trailing newline correctly and returns None for a binary file.

- [ ] **Step 1: Write the failing tests** (`tests/test_stack_snapshot.py` and `tests/stack_fixtures.py`; the fixture writes `refs/switchboard/stack/<ss>/pull/<n>` and `/base/<k>` with `update-ref` so no network or gh is needed.)

```python
# switchboard/tests/test_stack_snapshot.py (excerpt)
from switchboard.workflow.stack import snapshot
from tests.stack_fixtures import build_stack


def test_wrong_order_suggests_the_chain(tmp_path):
    st = build_stack(tmp_path)
    a, b, c = st.metas()
    r = snapshot.order_problems([b, a, c])
    assert r.kind == "wrong_order" and r.suggestion == (11, 12, 13)
    assert "`stack-a`" in r.reason and "Did you mean #11, #12, #13?" in r.reason


def test_measure_uses_previous_heads_and_bottom_merge_base(tmp_path):
    st = build_stack(tmp_path, main_moves_after_a=True)
    taken = snapshot.measure_stack(st.repo, "octo/app", st.snap_id, st.metas(), st.refs())
    p1, p2, p3 = taken.prs
    assert p1.diff_base_sha == st.sha("main~1")  # the fork point, not the moved tip
    assert (p2.diff_base_sha, p3.diff_base_sha) == (p1.head_sha, p2.head_sha)
    assert [c.subject for c in p2.commits] == ["b: add lock"]
    assert taken.combined_base_sha == p1.diff_base_sha and taken.top_head_sha == p3.head_sha


def test_not_restacked(tmp_path):
    st = build_stack(tmp_path)
    st.amend("stack-a")
    try:
        snapshot.measure_stack(st.repo, "octo/app", st.snap_id, st.metas(), st.refs())
    except snapshot.StackRefused as r:
        assert r.kind == "not_restacked" and "#12" in r.reason
    else:
        raise AssertionError("accepted a stack that was not restacked")
```

- [ ] **Step 2: Run to verify failure** — `uv run pytest tests/test_stack_snapshot.py -q` → FAIL.
- [ ] **Step 3: Implement** `snapshot.py` and `stack_fixtures.py`.
- [ ] **Step 4: Run tests** — `uv run pytest tests/test_stack_snapshot.py -q && uv run ruff check src tests` → PASS.
- [ ] **Step 5: Commit** — `feat(switchboard): M4b stack snapshot measurement and order verification` (with the trailer).

---
### Task 6: The stack verdict schema, bindings, step inputs and Core checks

**Files:**
- Modify: `switchboard/src/switchboard/workflow/schemas.py` (fenced `# M4b Task 6` after `VerdictOut`; table entries)
- Modify: `switchboard/src/switchboard/workflow/outputs.py` (fenced: `stack_verdict` joins the kinds whose Harness labels are normalised)
- Create (generated, committed): `switchboard/src/switchboard/workflow/schemas/stack-verdict-1.json`
- Create: `switchboard/src/switchboard/workflow/stack/verdicts.py`
- Test: `switchboard/tests/test_stack_verdicts.py`

**Interfaces:**
- Consumes: M4 Task 3 (`Strict`, `SHA_RE`, `DIGEST_RE`, `ContractCheck`, `SCHEMAS`, `FILES`, `SCHEMA_IDS`, `write_json_schemas`, `normalise_verdict_label`, `outputs.read_step_output`, `Read`), Task 1 (`TakenSnapshot`, `SnapshotRow`, `SnapshotPrRow`).
- Produces (`schemas.py`, fenced):

```python
# M4b Task 6: stack review verdicts (M4b spec §7).
class StackPacket(Strict):
    id: str = Field(pattern=r"^p[0-9]{1,3}$")
    scope: Literal["pr", "stack"]
    pr_number: int | None = Field(default=None, ge=1)
    prs: list[int] = Field(default_factory=list, max_length=20)
    commit: str | None = Field(default=None, pattern=SHA_RE)
    severity: Literal["Critical", "Important"]
    file: str | None = Field(default=None, min_length=1, max_length=500)
    line_start: int | None = Field(default=None, ge=1)
    line_end: int | None = Field(default=None, ge=1)
    evidence: str = Field(min_length=1, max_length=4000)
    acceptance_criterion: str = Field(min_length=1, max_length=2000)
    required_correction: str = Field(min_length=1, max_length=4000)
    required_tests: list[Annotated[str, Field(max_length=1000)]] = Field(
        min_length=1, max_length=20)
    summary_plain: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def _lines(self) -> Self:
        if (self.line_start is None) != (self.line_end is None):
            raise ValueError("line_start and line_end are both set or both null")
        if self.line_start is not None:
            if self.file is None:
                raise ValueError("lines need a file")
            if self.line_start > self.line_end:
                raise ValueError("line_start must be <= line_end")
        return self


class StackNote(Strict):
    pr_number: int | None = Field(default=None, ge=1)
    file: str | None = Field(default=None, min_length=1, max_length=500)
    line: int | None = Field(default=None, ge=1)
    text: str = Field(min_length=1, max_length=2000)


class StackVerdictOut(Strict):
    schema_: Literal["switchboard.stack_verdict/1"] = Field(alias="schema")
    step_id: str = Field(max_length=40)
    repository: str = Field(max_length=200)
    snapshot_id: str = Field(max_length=40)
    snapshot_digest: str = Field(pattern=DIGEST_RE)
    scope: Literal["pr", "stack"]
    pr_number: int | None = Field(ge=1)
    reviewed_sha: str = Field(pattern=SHA_RE)
    base_sha: str = Field(pattern=SHA_RE)
    verdict: Literal["approved", "corrections_required"]
    summary_plain: str = Field(min_length=1, max_length=4000)
    contract_checks: list[ContractCheck] = Field(default_factory=list, max_length=40)
    packets: list[StackPacket] = Field(default_factory=list, max_length=50)
    notes: list[StackNote] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def _structure(self) -> Self:
        ids = [p.id for p in self.packets]
        if len(set(ids)) != len(ids):
            raise ValueError("packet ids must be unique")
        if self.verdict == "approved" and self.packets:
            raise ValueError("an approved verdict has no packets")
        return self


SCHEMAS["stack_verdict"] = StackVerdictOut
FILES["stack_verdict"] = ("verdict.json",)
SCHEMA_IDS["stack_verdict"] = "switchboard.stack_verdict/1"
# end M4b Task 6
```

(Match M4's `Strict` conventions: if M4 wrote its SHA checks as `field_validator`s instead of `pattern=`, use the same style. `write_json_schemas` writes `stack-verdict-1.json`; if it has a file-name table, add the entry there.)

- Produces (`workflow/stack/verdicts.py`):

```python
"""Bindings, step inputs and Core checks for stack verdicts (M4b spec §7.2).
Pure except through the GitFacts the caller passes in."""

import re
from dataclasses import dataclass
from typing import Any, Protocol

from switchboard.workflow.stack.types import SnapshotPrRow, SnapshotRow, TakenSnapshot

BINDING_KEYS = ("repository", "snapshot_id", "snapshot_digest", "scope", "pr_number",
                "reviewed_sha", "base_sha")
PATH_TOKEN = re.compile(r"[\w./-]+\.\w+(:\d+)?")


class GitFacts(Protocol):
    def exists_at(self, sha: str, path: str) -> bool: ...
    def line_count(self, sha: str, path: str) -> int | None: ...
    def in_range(self, sha: str, base: str, head: str) -> bool: ...


@dataclass(frozen=True)
class PrFacts:
    number: int
    position: int
    head_sha: str
    diff_base_sha: str


@dataclass(frozen=True)
class SnapshotFacts:
    id: str
    digest: str
    repo_slug: str
    combined_base_sha: str
    top_head_sha: str
    prs: dict[int, PrFacts]  # by PR number
    order: tuple[int, ...]  # PR numbers bottom first

    @classmethod
    def from_taken(cls, t: TakenSnapshot) -> "SnapshotFacts":
        prs = {p.number: PrFacts(p.number, p.position, p.head_sha, p.diff_base_sha)
               for p in t.prs}
        return cls(t.id, t.digest, t.repo_slug, t.combined_base_sha, t.top_head_sha, prs,
                   tuple(p.number for p in t.prs))

    @classmethod
    def from_rows(cls, slug: str, s: SnapshotRow, prs: list[SnapshotPrRow]) -> "SnapshotFacts":
        by = {p.number: PrFacts(p.number, p.position, p.head_sha, p.diff_base_sha)
              for p in prs}
        order = tuple(p.number for p in sorted(prs, key=lambda p: p.position))
        return cls(s.id, s.digest, slug, s.combined_base_sha, s.top_head_sha, by, order)


def binding_for(f: SnapshotFacts, scope: str, pr_number: int | None = None) -> dict[str, Any]:
    if scope == "pr":
        pr = f.prs[pr_number]
        reviewed, base = pr.head_sha, pr.diff_base_sha
    else:
        pr_number, reviewed, base = None, f.top_head_sha, f.combined_base_sha
    return {"repository": f.repo_slug, "snapshot_id": f.id, "snapshot_digest": f.digest,
            "scope": scope, "pr_number": pr_number, "reviewed_sha": reviewed,
            "base_sha": base}


def pr_step_input(f: SnapshotFacts, position: int) -> dict[str, Any]:
    number = f.order[position - 1]
    return {"snapshot_id": f.id, "position": position, "count": len(f.order),
            "pr_number": number, "binding": binding_for(f, "pr", number)}


def combined_step_input(f: SnapshotFacts) -> dict[str, Any]:
    return {"snapshot_id": f.id, "count": len(f.order), "binding": binding_for(f, "stack")}


def next_step(step_kind: str, step_input: dict[str, Any]) -> tuple[str, int | None] | None:
    """The recipe (spec §1.3), from the step's own input: (kind, position) or None."""
    count = step_input["count"]
    if step_kind == "stack_gate":
        return ("review_pr", 1)
    if step_kind == "review_pr":
        position = step_input["position"]
        if position < count:
            return ("review_pr", position + 1)
        return ("review_combined", None) if count >= 2 else None
    return None  # review_combined: finished


def check_stack_verdict(*, step_id: str, step_kind: str, binding: dict[str, Any],
                        body: dict[str, Any], facts: SnapshotFacts,
                        git: GitFacts) -> list[str]:
    problems: list[str] = []
    if body.get("step_id") != step_id:
        problems.append(f"`step_id` is {body.get('step_id')!r}; it must be exactly "
                        f"{step_id!r}")
    for key in BINDING_KEYS:
        if body.get(key) != binding[key]:
            problems.append(f"`{key}` is {body.get(key)!r}; it must be exactly "
                            f"{binding[key]!r} (copy it from the Binding block)")
    if problems:
        return problems  # a foreign verdict: nothing else in it is meaningful
    packets, verdict = body["packets"], body["verdict"]
    if verdict == "corrections_required" and not packets:
        problems.append("corrections_required needs at least one packet; use approved "
                        "when there are no blocking findings")
    for p in packets:
        problems += _packet(p, step_kind, binding, facts, git)
    for i, n in enumerate(body["notes"], 1):
        problems += _note(i, n, facts, git)
    return problems


def _packet(p: dict[str, Any], step_kind: str, binding: dict[str, Any],
            facts: SnapshotFacts, git: GitFacts) -> list[str]:
    pid, out = p["id"], []
    if step_kind == "review_pr" and (p["scope"] != "pr" or p["prs"]
                                     or p["pr_number"] != binding["pr_number"]):
        return [f"packet {pid}: in this PR review every packet has scope \"pr\", pr_number "
                f"{binding['pr_number']} and prs []; put problems in other PRs in notes"]
    if p["scope"] == "stack":
        prs = set(p["prs"])
        if len(prs) < 2 or not prs <= facts.prs.keys():
            out.append(f"packet {pid}: a stack packet names at least two PRs of this stack "
                       f"in prs (from {list(facts.order)})")
        if p["pr_number"] is not None and p["pr_number"] not in prs:
            out.append(f"packet {pid}: pr_number must be null or one of prs")
        sha, base, head = facts.top_head_sha, facts.combined_base_sha, facts.top_head_sha
    else:
        pr = facts.prs.get(p["pr_number"])
        if pr is None:
            return [f"packet {pid}: pr_number must be one of {list(facts.order)}"]
        if p["prs"]:
            out.append(f"packet {pid}: prs must be [] for scope \"pr\"")
        sha, base, head = pr.head_sha, pr.diff_base_sha, pr.head_sha
    file = p["file"]
    if file is not None:
        if not git.exists_at(sha, file):
            out.append(f"packet {pid}: `{file}` does not exist at {sha}")
        elif p["line_end"] is not None:
            lines = git.line_count(sha, file)
            if lines is not None and p["line_end"] > lines:
                out.append(f"packet {pid}: `{file}` has {lines} lines at {sha}; line_end "
                           f"{p['line_end']} is past the end")
    elif not PATH_TOKEN.search(p["evidence"]):
        out.append(f"packet {pid}: a packet without a file must cite a path in evidence")
    commit = p["commit"]
    if commit is None:
        if p["scope"] == "pr" and file is not None:
            out.append(f"packet {pid}: commit is required: the commit in {base}..{head} "
                       f"that introduced the problem")
    elif not git.in_range(commit, base, head):
        out.append(f"packet {pid}: commit {commit} is not in {base}..{head}")
    return out


def _note(i: int, n: dict[str, Any], facts: SnapshotFacts, git: GitFacts) -> list[str]:
    if n["pr_number"] is not None and n["pr_number"] not in facts.prs:
        return [f"note {i}: pr_number must be one of {list(facts.order)}"]
    if n["file"] is None:
        return []
    sha = facts.prs[n["pr_number"]].head_sha if n["pr_number"] else facts.top_head_sha
    return [] if git.exists_at(sha, n["file"]) else [
        f"note {i}: `{n['file']}` does not exist at {sha}"]
```

Failure modes to pin (a `FakeGit` implementing `GitFacts` from dicts; `facts` built by hand): (1) every binding field wrong in turn (`repository`, `snapshot_id`, `snapshot_digest`, `scope`, `pr_number`, `reviewed_sha`, `base_sha`, `step_id`) is one problem naming the expected value, and no packet is checked; (2) `approved` with a packet is a schema error (Task 3's reader) and `corrections_required` with none is a problem; (3) in a `review_pr` step a `stack` packet, a packet for another PR or a non-empty `prs` is refused with the "put it in notes" hint; (4) in `review_combined`: `stack` with one PR, with a PR outside the stack, with `pr_number` not in `prs` → refused; `pr` with any stack PR → accepted; (5) a file missing at the packet's SHA, a `line_end` past the end, a null file without a path in evidence → refused; a binary or 3 MB file (line count None) is not line-checked; (6) a `pr` packet with a file and no commit → refused; a commit of PR 1 on a PR 2 packet → refused with the range; a `stack` packet without a commit → accepted; with a commit outside the combined range → refused; (7) notes for an unknown PR or a missing file → refused; (8) `next_step`: `review_pr` 1 of 3 → `review_pr` 2; 3 of 3 → `review_combined`; 1 of 1 → None; `review_combined` → None; `stack_gate` → `review_pr` 1; (9) `pr_step_input`/`combined_step_input` bindings round-trip through `check_stack_verdict` with a matching body; (10) the reader: `outputs.read_step_output("stack_verdict", ws, step_id)` reads `verdict.json`, applies the strict model (an extra key, a `scope` of `"repo"`, a 39-hex commit, duplicate packet ids → problems) and normalises `REWORK_REQUIRED`; (11) the committed `stack-verdict-1.json` equals `json_schema("stack_verdict")` (a model edit without regenerating fails).

- [ ] **Step 1: Write the failing tests** (`tests/test_stack_verdicts.py`, one test per failure mode; a helper `body(**over)` builds a valid verdict from a binding.)
- [ ] **Step 2: Run to verify failure** — `uv run pytest tests/test_stack_verdicts.py -q` → FAIL.
- [ ] **Step 3: Implement** the schema block, the reader line, `verdicts.py`; regenerate the JSON schema with `uv run python -c "from pathlib import Path; from switchboard.workflow.schemas import write_json_schemas; write_json_schemas(Path('src/switchboard/workflow/schemas'))"`.
- [ ] **Step 4: Run tests** — `uv run pytest tests/test_stack_verdicts.py tests/test_outputs.py -q && uv run ruff check src tests` → PASS.
- [ ] **Step 5: Commit** — `feat(switchboard): M4b stack verdict schema and Core checks` (with the trailer).

---

### Task 7: Stack review prompt templates and composers

**Files:**
- Create: `switchboard/src/switchboard/workflow/prompts/stack-pr-review-v1.md`, `stack-combined-review-v1.md`
- Create: `switchboard/src/switchboard/workflow/stack/prompts.py`
- Test: `switchboard/tests/test_stack_prompts.py`

**Interfaces:**
- Consumes: M4 Task 7 (`prompting.compose(name, slots, data) -> Composed`, `fence`, `ROUTINE_ON`, `ROUTINE_OFF`, `MAX_DATA`, the review contract text of `review-v1.md`), M4 Task 3 (`outputs.out_dir_rel`), Task 1 (`SnapshotPrRow`, `Commit`, `FindingRow`).
- Produces (`workflow/stack/prompts.py`):
  - `render_binding(binding: dict) -> str` (one `key: value` line each, JSON scalars: `pr_number: null`, strings quoted).
  - `render_stack_table(prs: Sequence[SnapshotPrRow], current: int | None) -> str` (`#11  main ← stack-a  1a2b3c4..5d6e7f8  3 commits, 4 files` with `<- this PR` on the current one; full SHAs in a second line per PR).
  - `render_commits(pr) -> str` (`<sha> <subject>`; "… and N more" past the stored list), `render_files(files, total) -> str` (`path +A -D`, "… and N more").
  - `render_findings(findings: Sequence[FindingRow]) -> str` (`[#12 Critical core/queue.py:41-58] <summary_plain>` per packet; notes omitted).
  - `pr_review_prompt(*, step_id, binding, pr: SnapshotPrRow, prs, checklist: str | None, routine: bool, max_body: int) -> Composed` (template `stack-pr-review-v1`; slots: `step_id`, `out_dir`, `pr_number`, `binding`, `diff_base`, `head`, `stack_table`, `commits`, `files`, `routine`; data: `pr_title`, `pr_description` (≤ `max_body_excerpt`), `checklist` when set).
  - `combined_review_prompt(*, step_id, binding, prs, files: str, checklist, findings, routine) -> Composed` (template `stack-combined-review-v1`; slots: `step_id`, `out_dir`, `binding`, `combined_base`, `top_head`, `stack_table`, `files`, `routine`; data: `pr_titles`, `per_pr_findings`, `checklist`).

`stack-pr-review-v1.md` (the combined template follows the same layout with the combined instructions of spec §6.2; each under 120 lines):

```markdown
You are reviewing one pull request of a stack for Switchboard. You review; you do not change
anything. Nothing you write is posted to GitHub: the operator reads your findings.

This review: PR #$pr_number, the commits in `$diff_base..$head`. Your step id is `$step_id`.
Your working directory is a read-only checkout at this PR's head (`$head`). Use
`git diff $diff_base $head`, `git log $diff_base..$head` and read files in the checkout.

The stack, bottom first:
$stack_table

This PR's commits:
$commits

This PR's files:
$files

Binding (copy these values exactly into verdict.json):
$binding

Review the changes this PR's commits introduce. For every changed operation check: its real
production entry point; its state changes and side effects and in which transaction; identity
and revision checks; retry and recovery; that a refusal writes nothing. Consider the normal
case, a duplicate or replay, stale input, an interrupted external action, a competing change,
and what happens next in the lifecycle. Prefer simple, repairable designs; flag fail-closed
states with no way to clear them; a new mechanism needs a reason no existing pattern fits; a
changed command covered by an end-to-end test with no end-to-end run named is a finding;
silent removal of a capability is a finding. Each PR should be correct on its own: a PR that
only works together with a later one is a finding.

Find every material problem now and report them as one set. Problems that belong to another
PR of the stack go in `notes` with that PR's number. Non-blocking remarks go in `notes`.

Write exactly one file, `$out_dir/verdict.json` (schema `switchboard.stack_verdict/1`), then
end your turn with one sentence:
{"schema": "switchboard.stack_verdict/1", "step_id": "$step_id", <the Binding values>,
 "verdict": "approved" | "corrections_required",
 "summary_plain": "One paragraph for a product reader.",
 "contract_checks": [{"item": "refusal means zero writes", "result": "pass", "note": ""}],
 "packets": [{"id": "p1", "scope": "pr", "pr_number": $pr_number, "prs": [],
              "commit": "<the 40-hex commit in $diff_base..$head that introduced it>",
              "severity": "Critical" | "Important", "file": "path/at/head.py",
              "line_start": 10, "line_end": 12, "evidence": "with path:line references",
              "acceptance_criterion": "…", "required_correction": "…",
              "required_tests": ["…"], "summary_plain": "plain paragraph"}],
 "notes": [{"pr_number": null, "file": null, "line": null, "text": "…"}]}

Rules:
- `approved` means no packets. Lines refer to the file at this PR's head.
- $routine
- Do not write anywhere but `$out_dir/`. A file for another step id is ignored.

$data
```

Failure modes to pin: (1) a PR description containing `<<<END DATA pr_description>>>` cannot close its fence; a title with `$binding` is not substituted (data goes through `fence`, never through `Template.substitute`); (2) the binding block appears verbatim, outside every fence, with `pr_number: null` for the combined prompt; (3) every contract phrase of M4 spec §6.2 that `review-v1.md` carries ("real production entry point", "refusal", "duplicate or replay", "stale input", "interrupted external action", "fail-closed", "end-to-end") appears in both stack templates (a test reads `review-v1.md` and checks the shared phrases, so a contract edit in M4 is not silently left out); (4) a 1 MB PR description is capped at `max_body_excerpt` with "(truncated)"; the whole prompt stays under `MAX_DATA` per fence; (5) `routine=False` produces no mention of `ask_orchestrator`; (6) the combined prompt lists every per-PR finding id, `file:line` and PR inside the `per_pr_findings` fence and says not to repeat them; (7) the template sha256 is recorded through `Composed` and changes when the file changes.

- [ ] **Step 1: Write the failing tests** (`tests/test_stack_prompts.py`).
- [ ] **Step 2: Run to verify failure** — `uv run pytest tests/test_stack_prompts.py -q` → FAIL.
- [ ] **Step 3: Implement** the two templates and `prompts.py`.
- [ ] **Step 4: Run tests** — `uv run pytest tests/test_stack_prompts.py tests/test_prompting.py -q && uv run ruff check src tests` → PASS.
- [ ] **Step 5: Commit** — `feat(switchboard): M4b stack review prompt templates` (with the trailer).

---

### Task 8: Markdown export

**Files:**
- Create: `switchboard/src/switchboard/workflow/stack/export.py`
- Test: `switchboard/tests/test_stack_export.py`

**Interfaces:**
- Consumes: M4 Task 6 (`body.neutralise(text, cap)`), Task 1 (`StackView`, `SnapshotPrRow`, `FindingRow`, `StepVerdict`).
- Produces:

```python
"""The stack review as Markdown to paste into GitHub by hand (M4b spec §10.3).
Pure: rows in, text out. Agent and GitHub text is neutralised."""

from collections.abc import Sequence

from switchboard.workflow.body import neutralise
from switchboard.workflow.stack.types import FindingRow, SnapshotPrRow, StackView

MAX_EXPORT = 60_000


def permalink(slug: str, sha: str, file: str, start: int | None, end: int | None) -> str:
    anchor = "" if start is None else f"#L{start}" + ("" if end in (None, start) else f"-L{end}")
    return f"https://github.com/{slug}/blob/{sha}/{_path(file)}{anchor}"


def commit_link(slug: str, sha: str) -> str:
    return f"https://github.com/{slug}/commit/{sha}"


def compare_link(slug: str, base: str, head: str) -> str:
    return f"https://github.com/{slug}/compare/{base}...{head}"


def _path(file: str) -> str:
    from urllib.parse import quote
    return quote(file, safe="/._-")


def _loc(f: FindingRow) -> str:
    if f.line_start is None:
        return f.file or ""
    return f"{f.file}:{f.line_start}" + ("" if f.line_end == f.line_start else f"-{f.line_end}")


def _finding(slug: str, f: FindingRow) -> list[str]:
    head = f"- **{f.severity}**"
    if f.scope == "stack":
        head += " PRs " + ", ".join(f"#{n}" for n in f.prs)
    if f.file:
        head += f" [`{neutralise(_loc(f), 300)}`]({permalink(slug, f.reviewed_sha, f.file, f.line_start, f.line_end)})"
    if f.commit_sha:
        head += f" in [`{f.commit_sha[:7]}`]({commit_link(slug, f.commit_sha)})"
    head += " — " + neutralise(f.summary_plain, 1000)
    b = f.body
    details = " · ".join(
        f"{label}: {neutralise(str(b.get(key, '')), 1000)}"
        for label, key in (("Evidence", "evidence"), ("Acceptance", "acceptance_criterion"),
                           ("Correction", "required_correction")))
    tests = "; ".join(neutralise(t, 300) for t in b.get("required_tests", []))
    return [head, "  <details><summary>Details</summary>", "",
            f"  {details} · Tests: {tests}", "  </details>"]


def render_markdown(view: StackView, *, pr: int | None = None) -> str:
    snap, slug = view.snapshot, view.review.repo_slug
    if snap is None:
        return f"## Switchboard stack review: {slug}\n\nNot started yet.\n"
    chain = " → ".join(f"#{p.number}" for p in view.prs)
    lines = [f"## Switchboard stack review: {slug} {chain}", "",
             f"Snapshot `{snap.id}` taken {snap.taken_at} on `{snap.top_head_sha[:7]}` "
             f"(base `{neutralise(snap.base_ref, 200)}`). Reviewed by "
             f"{neutralise(view.persona_label, 200)}. Read-only: Switchboard posted nothing "
             f"to GitHub.", ""]
    if snap.freshness == "stale":
        changed = "; ".join(
            f"PR #{c['pr']} {c['field']} `{str(c.get('was', ''))[:7]}` → "
            f"`{str(c.get('now', ''))[:7]}`" for c in snap.changes
            if c.get("field") in ("head", "base"))
        lines += [f"> **Stale:** {changed} after this review. Rerun before relying on these "
                  f"findings.", ""]
    elif snap.freshness == "unknown":
        lines += ["> Freshness could not be checked; the PRs may have changed.", ""]
    if view.workflow_status not in ("completed", None):
        lines += [f"> This review is {view.workflow_status}; some sections may be missing.", ""]
    for p in view.prs:
        if pr is not None and p.number != pr:
            continue
        lines += _pr_section(slug, p, view)
    if pr is None:
        lines += _stack_section(slug, view)
        lines += _notes(view)
    text = "\n".join(lines).rstrip() + "\n"
    if len(text) > MAX_EXPORT:
        text = text[: MAX_EXPORT - 80].rsplit("\n", 1)[0] + "\n\n(truncated; the full review is on the dashboard)\n"
    return text


def _pr_section(slug: str, p: SnapshotPrRow, view: StackView) -> list[str]:
    found = [f for f in view.findings
             if f.kind == "packet" and f.scope == "pr" and f.pr_number == p.number]
    verdict = next((v for v in view.verdicts if v.scope == "pr" and v.pr_number == p.number), None)
    title = neutralise(p.title, 200)
    lines = [f"### PR #{p.number} — {title} (`{p.head_sha[:7]}`, range "
             f"[`{p.diff_base_sha[:7]}..{p.head_sha[:7]}`]({compare_link(slug, p.diff_base_sha, p.head_sha)}), "
             f"{p.commits_total} commits)", ""]
    if verdict is None:
        lines += ["Not reviewed in this snapshot.", ""]
        return lines
    lines += [_counts(found) + " " + neutralise(verdict.summary_plain, 2000), ""]
    for f in found:
        lines += _finding(slug, f)
    return lines + [""]


def _stack_section(slug: str, view: StackView) -> list[str]:
    found = [f for f in view.findings if f.kind == "packet" and f.scope == "stack"]
    verdict = next((v for v in view.verdicts if v.scope == "stack"), None)
    if verdict is None and not found:
        return []
    lines = ["### Cross-stack", ""]
    if verdict is not None:
        lines += [_counts(found) + " " + neutralise(verdict.summary_plain, 2000), ""]
    for f in found:
        lines += _finding(slug, f)
    return lines + [""]


def _notes(view: StackView) -> list[str]:
    notes = [f for f in view.findings if f.kind == "note"]
    if not notes:
        return []
    out = ["### Notes"]
    for n in notes:
        where = " ".join(x for x in (f"PR #{n.pr_number}" if n.pr_number else "",
                                     f"`{neutralise(_loc(n), 300)}`" if n.file else "") if x)
        text = neutralise(n.summary_plain, 1000)
        out.append(f"- {where} — {text}" if where else f"- {text}")
    return out + [""]


def _counts(found: Sequence[FindingRow]) -> str:
    if not found:
        return "**No blocking findings.**"
    crit = sum(f.severity == "Critical" for f in found)
    imp = len(found) - crit
    parts = [f"{crit} critical" if crit else "", f"{imp} important" if imp else ""]
    return "**Changes suggested** — " + ", ".join(x for x in parts if x) + "."
```

(For a note row, `summary_plain` holds the note text; Task 9 writes it so.)

Failure modes to pin: (1) a finding whose `summary_plain` is `<img src=x onerror=alert(1)> @octocat fixes #1` exports with `&lt;img`, a zero-width joiner after `@` and after `#`; a PR title with `](javascript:alert(1))` cannot form a link (escaped brackets come from `neutralise`; assert no `](javascript:` substring); (2) a stale snapshot's export starts (after the header) with the stale block naming every changed PR; `unknown` gets its own line; (3) `?pr=12` renders only PR #12's section, no cross-stack section, no notes; (4) a PR without a verdict (a cancelled review) says "Not reviewed in this snapshot"; (5) permalinks use the finding's `reviewed_sha` (PR head for `pr`, top head for `stack`), `#L41-L58`, `#L7` for a one-line range and no anchor without lines; a path with spaces is URL-quoted; (6) 500 findings stay under `MAX_EXPORT` with the truncation line; (7) the output is byte-identical for the same rows (golden file `tests/golden/stack_export.md`, regenerated only with `SWITCHBOARD_UPDATE_ARTIFACTS=1`).

- [ ] **Step 1: Write the failing tests** (`tests/test_stack_export.py`; rows built by hand.)
- [ ] **Step 2: Run to verify failure** — FAIL (module missing).
- [ ] **Step 3: Implement** `export.py`.
- [ ] **Step 4: Run tests** — `uv run pytest tests/test_stack_export.py -q && uv run ruff check src tests` → PASS.
- [ ] **Step 5: Commit** — `feat(switchboard): M4b stack review Markdown export` (with the trailer).

---

### Task 9: Stack records and transitions

**Files:**
- Create: `switchboard/src/switchboard/workflow/stack/records.py`
- Create: `switchboard/src/switchboard/workflow/stack/transitions.py`
- Test: `switchboard/tests/test_stack_records.py`

**Interfaces:**
- Consumes: Task 1 (tables, types), M4 Task 2 (`records.get_workflow`, `steps_of`, `get_output`, `transitions.Conflict`, the `_wrap` helper pattern), `Core.tx()`, `Core._event`, `Core.now()`, `store.new_id`, `persona_store.get_persona`.
- Produces (`stack/records.py`; plain `SELECT`s on the loop):
  - row mappers `review_row(row) -> StackReviewRow`, `snapshot_row(row) -> SnapshotRow`, `snapshot_pr_row(row) -> SnapshotPrRow`, `finding_row(row) -> FindingRow`.
  - `get_review(core, review_id) -> StackReviewRow` (raises `NotFound`), `reviews_page(core, limit=50) -> list[StackReviewRow]` (newest first), `review_for_task(core, task_id) -> StackReviewRow | None` (through a snapshot or `draft_task_id`).
  - `get_snapshot(core, ss_id)`, `snapshots_of(core, review_id) -> list[SnapshotRow]` (newest first), `latest_snapshot(core, review_id) -> SnapshotRow | None`, `snapshot_for_workflow(core, wf_id) -> SnapshotRow | None`.
  - `snapshot_prs(core, ss_id) -> list[SnapshotPrRow]` (by position), `snapshot_pr(core, ss_id, position) -> SnapshotPrRow`.
  - `findings_of(core, ss_id) -> list[FindingRow]` (by step seq, then ref).
  - `step_verdicts(core, wf_id) -> list[StepVerdict]` (accepted `stack_verdict` outputs of the workflow's steps).
  - `facts_for(core, ss: SnapshotRow) -> SnapshotFacts` (Task 6's `from_rows`; imported lazily so this task does not wait for Task 6).
  - `load_stack_view(core, review_id, snapshot_id: str | None = None) -> StackView` (one `BEGIN DEFERRED` read; `persona_label` = "<pr persona name> (<runtime>)", plus " / <stack persona>" when they differ; `step_states` keyed `pr:<n>` and `stack`).
  - `ready_reviews(core, *, since: str, limit=20) -> list[tuple[StackReviewRow, SnapshotRow]]` (latest snapshots whose workflow is `completed` and `taken_at >= since`, for the inbox).
- Produces (`stack/transitions.py`; every `*_tx` asserts `core.conn.in_transaction` and writes its event on subject `("stack_review", review_id)` unless stated; each has a one-transaction wrapper):
  - `create_review_tx(core, *, repo: str, slug: str, refs: Sequence[PrRef], personas: dict[str, str], by: str, via: str) -> str` (`sr_…`; event `stack.created` with the PR numbers).
  - `set_draft_task_tx(core, review_id, task_id)`; `clear_draft_task_tx(core, review_id, task_id) -> bool` (CAS `draft_task_id = task_id → NULL`).
  - `insert_snapshot_tx(core, *, review_id, seq, task_id, wf_id, taken: TakenSnapshot, max_body: int) -> str` (the snapshot row with `freshness = 'current'`, `checked_at = taken_at = now`, and one `stack_snapshot_prs` row per PR, `body_excerpt` = the body capped at `max_body` with "(truncated)"; event `stack.snapshot` on the workflow subject with the digest and `[{number, head_sha}]`).
  - `record_findings_tx(core, *, snapshot_id, step_id, output_id, body: dict, facts: SnapshotFacts) -> list[str]` (one row per packet (`ref = f"{output_id}/{p['id']}"`, `reviewed_sha` = the PR head for `pr`, top head for `stack`) and per note (`ref = f"{output_id}/n{i}"`, `kind = "note"`, `scope = "pr"` when `pr_number` is set else `"stack"`, `summary_plain` = the note text, `severity` NULL); event `stack.findings` with counts only).
  - `set_freshness_tx(core, ss_id, *, status: str, changes: Sequence[dict], checked_at: str) -> None` (event `stack.freshness` with `status` and `changes`; `status` ∈ `current|stale|unknown`).
  - `mark_notified_tx(core, ss_id) -> bool` (CAS `notified_at IS NULL`).
  - `supersede_snapshot_tx(core, ss_id, by_ss_id) -> None` (CAS `superseded_by IS NULL`; event `stack.superseded`).

Failure modes to pin: (1) every writer outside a transaction is an `AssertionError`; (2) `insert_snapshot_tx` and the PR rows are one transaction: a failing PR insert (duplicate number) leaves no snapshot row; (3) `clear_draft_task_tx` twice: the second returns False and changes nothing (two starts of one draft cannot both admit); (4) `record_findings_tx` for a verdict with 3 packets and 2 notes writes 5 rows with stable refs, the right `reviewed_sha` per scope, and never edits an existing row (a second call with the same output id is an `IntegrityError` on `ref`, which the caller's transaction rolls back); (5) `supersede_snapshot_tx` twice is a `Conflict`; (6) `load_stack_view` of a draft has `snapshot None` and `prs ()`; of a two-snapshot review shows the newest by default and the requested one with `snapshot_id`, with `history` holding both; (7) `facts_for` round-trips with `SnapshotFacts.from_taken` of the same snapshot (same digest, same per-PR heads and bases); (8) events never carry PR bodies or finding text.

- [ ] **Step 1: Write the failing tests** (`tests/test_stack_records.py`, using the `core_db` helper from Task 1 and a `TakenSnapshot` built by hand.)
- [ ] **Step 2: Run to verify failure** — FAIL.
- [ ] **Step 3: Implement** both modules (wrappers through the same `_wrap` pattern as M4's `transitions.py`).
- [ ] **Step 4: Run tests** — `uv run pytest tests/test_stack_records.py -q && uv run ruff check src tests` → PASS.
- [ ] **Step 5: Commit** — `feat(switchboard): M4b stack review records and transitions` (with the trailer).

---
### Task 10: StackKind: decide, review steps, the gate, finish, freshness, recovery

**Files:**
- Create: `switchboard/src/switchboard/workflow/stack/kind.py`
- Create: `switchboard/src/switchboard/workflow/stack/steps.py`
- Create: `switchboard/src/switchboard/workflow/stack/freshness.py`
- Modify (append only, fenced `# M4b Task 10`): `switchboard/tests/workflow_fixtures.py` (a `stack_world` fixture: M4's `world` plus a local bare remote holding the fixture stack of `tests/stack_fixtures.py` with `refs/pull/<n>/head`, the fake gh `stack` block, and `world.stack.admit(...)` that inserts a review, task, workflow and snapshot directly through Task 9's transitions and `transitions.admit` — Task 11's intake is not needed here)
- Test: `switchboard/tests/test_stack_kind.py`

**Interfaces:**
- Consumes: Task 2 (`kinds` seam; the engine action classes), Task 4 (`github_read.pr_views`), Task 5 (`RepoGitFacts`), Task 6 (`SnapshotFacts`, `next_step`, `pr_step_input`, `combined_step_input`, `check_stack_verdict`), Task 7 (composers), Task 9 (records, transitions), M4 Task 11 (`AgentSteps` and its `start`, `reject`, `complete_tx`; `DeliveryEngine.manager`, `config`, `github`, `gh_runner`, `notify_operator`, `notify_workflow_question`, `kick`), M4 Task 8 (`StepLaunch`, `RunManager.close_session`, `close_task`), M4 Task 9 (`questions.raise_tx`), M4 Task 4 (`worktrees.add_detached`, `gitops.show_at`), M4 Task 3 (`outputs.read_step_output`), M4 Task 2 (`records`, `transitions`).
- Produces (`stack/kind.py`):

```python
"""The stack-review recipe on M4's engine (M4b spec §1.3, §6, §8)."""

import logging
from typing import Any

from switchboard.workflow import records, transitions
from switchboard.workflow.engine import (
    Finish, RaiseFailure, RaiseGate, ReadOutput, StartAgentStep, StepRunEnded, Wait,
)
from switchboard.workflow import questions
from switchboard.workflow.stack import freshness, records as srec, transitions as stx
from switchboard.workflow.stack.steps import StackSteps
from switchboard.workflow.stack.verdicts import next_step, pr_step_input

log = logging.getLogger(__name__)
REVIEW_KINDS = ("review_pr", "review_combined")
PERSONA_KEY = {"review_pr": "pr", "review_combined": "stack"}


class StackKind:
    name = "review_stack"
    allowed_actions = ("retry_step", "cancel", "allow")

    def __init__(self, engine: Any) -> None:
        self.e = engine
        self.steps = StackSteps(engine, self)

    def persona_key(self, step_kind: str) -> str | None:
        return PERSONA_KEY.get(step_kind)

    def decide(self, view: records.WorkflowView):
        """Pure; first match wins (the stack column of the decide table below)."""
        wf, s, r = view.workflow, view.open_step, view.run
        if wf.status == "draft":
            return Wait("not admitted")
        if wf.status in records.TERMINAL:
            return Wait(wf.status)
        if view.question is not None or wf.status == "waiting_operator":
            return Wait("waiting for the operator")
        if s is None:
            last = view.last_step
            if last is not None and last.state == "failed":
                return RaiseFailure(last.id)
            if (last is not None and last.kind in REVIEW_KINDS and last.state == "succeeded"
                    and next_step(last.kind, last.input) is None):
                return Finish("completed")
            return Wait("no open step")
        if s.kind == "stack_gate":
            return RaiseGate(s.id)
        if s.state == "pending":
            return StartAgentStep(s.id)
        if s.state == "waiting_capacity":
            return Wait("capacity")
        if r is None:
            return StartAgentStep(s.id)  # adopts a run carrying the step id
        if r.status in ("idle", "done"):
            return ReadOutput(s.id)
        if r.status == "stopped":
            return StepRunEnded(s.id, "stopped")
        if r.status == "failed":
            return Wait("the run's failure question")
        return Wait("reviewer working")

    async def raise_gate(self, view, step) -> None:
        core = self.e.core
        snap = srec.get_snapshot(core, step.input["snapshot_id"])
        facts = srec.facts_for(core, snap)
        paths = step.input["paths"]  # [{"pr": 13, "paths": [".claude/settings.json"]}]
        listed = "; ".join(f"PR #{p['pr']}: " + ", ".join(p["paths"][:10]) for p in paths)
        with core.tx():
            if not transitions.cas_step_tx(core, step.id, ("pending",), "running"):
                return
            questions.raise_tx(core, wf_id=view.workflow.id, step_id=step.id,
                               kind="approval", body={
                "gate": "stack_config",
                "detail": f"This stack changes agent configuration ({listed}). The reviewer "
                          f"will load these files from the PR heads. Allow?",
                "summary_plain": "A PR in this stack changes files that configure the "
                                 "reviewing agent (settings, hooks or instructions).",
                "paths": [f"#{p['pr']} {x}" for p in paths for x in p["paths"]][:50],
                "actions": ["allow", "cancel"],
                "plan": {"allow": {"next": "review_pr", "purpose": "initial",
                                   "input": pr_step_input(facts, 1), "cycle": False,
                                   "extend_cap": False, "rebuild": False}},
            })
        self.e.notify_workflow_question(view.workflow.id)

    async def finish(self, view, status: str) -> None:
        core = self.e.core
        snap = srec.snapshot_for_workflow(core, view.workflow.id)
        fresh = await freshness.check(self.e, snap)
        merged = freshness.merge(snap, fresh)
        with core.tx():
            if not transitions.set_status_tx(core, view.workflow.id, "completed",
                                             expect=("active",)):
                return  # someone else finished or cancelled it
            stx.set_freshness_tx(core, snap.id, status=merged.status,
                                 changes=merged.changes, checked_at=merged.checked_at)
        await self._close_and_notify(view.task.id, snap.id)

    async def _close_and_notify(self, task_id: str, ss_id: str) -> None:
        core = self.e.core
        if core.get_task(task_id).status not in ("done", "cancelled"):
            await self.e.manager.close_task(task_id, "done")  # after_close releases checkouts
        snap = srec.get_snapshot(core, ss_id)
        if snap.notified_at is None and self.e.notify_operator is not None:
            self.e.notify_operator(notice_text(core, self.e.config, snap))
        stx.mark_notified(core, ss_id)

    async def recover(self) -> None:
        """A completed review whose task is still open or whose notice was not sent."""
        core = self.e.core
        for wf in records.workflows_with_status(core, ("completed",)):
            if wf.kind != self.name:
                continue
            snap = srec.snapshot_for_workflow(core, wf.id)
            task = core.get_task(wf.task_id)
            if snap is not None and (task.status not in ("done", "cancelled")
                                     or snap.notified_at is None):
                await self._close_and_notify(task.id, snap.id)


def notice_text(core, config, snap) -> str:
    """The one Telegram message per snapshot (spec §10.2)."""
    review = srec.get_review(core, snap.review_id)
    prs = srec.snapshot_prs(core, snap.id)
    nums = ", ".join(f"#{p.number}" for p in prs)
    link = f"{config.settings.base_url.rstrip('/')}/app/stack-reviews/{review.id}"
    if snap.freshness == "stale":
        changed = ", ".join(sorted({f"#{c['pr']}" for c in snap.changes
                                    if c.get("field") in ("head", "base")}))
        return (f"Stack review finished, but PR {changed} changed during it; results are "
                f"stale. Rerun: {link}")
    found = [f for f in srec.findings_of(core, snap.id) if f.kind == "packet"]
    crit = sum(f.severity == "Critical" for f in found)
    stack = sum(f.scope == "stack" for f in found)
    counts = (f"{crit} critical, {len(found) - crit} important, {stack} cross-stack"
              if found else "no blocking findings")
    return f"Stack review ready: {review.repo_slug} {nums} — {counts}. {link}"
```

(`config.settings.base_url` is the dashboard base URL (`config.py:310`), the one `render.question_link` uses.)

**The decide table** (`StackKind.decide`; `S` = open step, `R` = its newest run):

| condition | action |
|---|---|
| workflow `draft` | `Wait("not admitted")` |
| workflow terminal (`completed`, `cancelled`, also `delivered`/`manual` which never occur) | `Wait(<status>)` |
| a pending workflow question, or `waiting_operator` | `Wait("waiting for the operator")` |
| no `S`, last step `failed` | `RaiseFailure(last)` |
| no `S`, last step a review kind `succeeded` with no next step | `Finish("completed")` |
| no `S` | `Wait("no open step")` |
| `S` `stack_gate` | `RaiseGate` (raises once: the CAS `pending → running` guards it) |
| `S` review kind `pending` | `StartAgentStep` |
| `S` review kind `waiting_capacity` | `Wait("capacity")` |
| `S` review kind, no `R` | `StartAgentStep` (M4's `start` adopts a run carrying the step id) |
| `R` `idle`/`done` | `ReadOutput` |
| `R` `stopped` | `StepRunEnded(S, "stopped")` (M4's generic handler fails the step with a question) |
| `R` `failed` | `Wait("the run's failure question")` |
| `R` starting/running/waiting | `Wait("reviewer working")` |

- Produces (`stack/steps.py`):

```python
"""Review steps of a stack review: checkouts, launches, verdict acceptance."""

import asyncio
from pathlib import Path

from switchboard.core import worktrees
from switchboard.core.runs import StepLaunch
from switchboard.workflow import outputs, records, transitions
from switchboard.workflow.agent_steps import AgentSteps
from switchboard.workflow import gitops
from switchboard.workflow.stack import prompts, records as srec, transitions as stx
from switchboard.workflow.stack.snapshot import RepoGitFacts
from switchboard.workflow.stack.verdicts import (
    check_stack_verdict, combined_step_input, next_step, pr_step_input,
)

CHECKLIST_CAP = 20 * 1024


class StackSteps(AgentSteps):
    def __init__(self, engine, kind) -> None:
        super().__init__(engine)
        self.kind = kind

    async def workspace_for(self, view, step) -> tuple[str, Path]:
        core, task = self.engine.core, view.task
        snap = srec.get_snapshot(core, step.input["snapshot_id"])
        if step.kind == "review_pr":
            pr = srec.snapshot_pr(core, snap.id, step.input["position"])
            name, sha, ws_kind = f"{task.id}.pr{pr.number}", pr.head_sha, "review_pr"
        else:
            name, sha, ws_kind = f"{task.id}.stack", snap.top_head_sha, "review_stack"
        for ws in records.live_workspaces(core, task.id):
            if ws.kind == ws_kind and ws.sha == sha:
                return ws.id, Path(ws.path)  # a retry or recovery reuses its checkout
        repo = self.engine.config.repo(task.repo)
        root = self.engine.config.settings.worktree_root / repo.alias
        path, k = root / name, 1
        while path.exists():  # never adopt a directory without a live row
            k += 1
            path = root / f"{name}-{k}"
        await asyncio.to_thread(worktrees.add_detached, repo, path, sha)
        ws_id = transitions.add_workspace(core, task_id=task.id, kind=ws_kind,
                                          path=str(path), sha=sha)
        return ws_id, path

    def launch_for(self, view, step, ws_path: Path):
        core, wf = self.engine.core, view.workflow
        snap = srec.get_snapshot(core, step.input["snapshot_id"])
        prs = srec.snapshot_prs(core, snap.id)
        persona_id = wf.personas[self.kind.persona_key(step.kind)]
        routine = self.routine_for(persona_id)  # M4 AgentSteps helper (Claude: True)
        repo = self.engine.config.repo(view.task.repo)
        checklist = None
        if repo.review.checklist:
            checklist = gitops.show_at(repo, snap.combined_base_sha, repo.review.checklist,
                                       CHECKLIST_CAP)
        if step.kind == "review_pr":
            pr = next(p for p in prs if p.position == step.input["position"])
            composed = prompts.pr_review_prompt(
                step_id=step.id, binding=step.input["binding"], pr=pr, prs=prs,
                checklist=checklist, routine=routine,
                max_body=self.engine.config.settings.stack_review.max_body_excerpt)
        else:
            composed = prompts.combined_review_prompt(
                step_id=step.id, binding=step.input["binding"], prs=prs,
                checklist=checklist, findings=srec.findings_of(core, snap.id),
                routine=routine)
        launch = StepLaunch(step_id=step.id, persona_id=persona_id, mode="review_stack",
                            workspace=ws_path, branch=None, prompt=composed.text)
        return launch, composed

    async def read(self, view, step) -> None:
        core, run = self.engine.core, view.run
        ws = records.get_workspace(core, step.workspace_id)
        got = await asyncio.to_thread(outputs.read_step_output, "stack_verdict",
                                      Path(ws.path), step.id)
        problems = list(got.problems)
        snap = srec.get_snapshot(core, step.input["snapshot_id"])
        facts = srec.facts_for(core, snap)
        if not problems:
            git = RepoGitFacts(self.engine.config.repo(view.task.repo))
            problems = await asyncio.to_thread(
                check_stack_verdict, step_id=step.id, step_kind=step.kind,
                binding=step.input["binding"], body=got.body, facts=facts, git=git)
        if problems:
            return await self.reject(view, step, run, got, problems)  # M4: follow-ups
        nxt = next_step(step.kind, step.input)
        if nxt is None:
            next_kind, next_input = None, None
        elif nxt[0] == "review_pr":
            next_kind, next_input = "review_pr", pr_step_input(facts, nxt[1])
        else:
            next_kind, next_input = "review_combined", combined_step_input(facts)
        await self.engine.manager.close_session(run.id)
        with core.tx():
            out = transitions.record_output_tx(
                core, wf_id=view.workflow.id, step_id=step.id, run_id=run.id,
                kind="stack_verdict", schema=got.schema, author="agent", status="accepted",
                body=got.body, text=None, sha256=got.sha256, problems=[])
            stx.record_findings_tx(core, snapshot_id=snap.id, step_id=step.id,
                                   output_id=out, body=got.body, facts=facts)
            self.complete_tx(view, step, run, outcome="succeeded", next_kind=next_kind,
                             purpose="initial", input=next_input, output_id=out)
```

(`routine_for(persona_id)` stands for the M4 logic that decides whether a run's prompt mentions `ask_orchestrator` (Claude: always; Codex: only when the dynamic tool was registered); if M4 computes it inline in `launch_for`, factor it into that helper in a fenced block of `agent_steps.py` under this task.)

- Produces (`stack/freshness.py`):

```python
"""Is a snapshot still what GitHub has? (M4b spec §8.1)"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from switchboard.core.github import GitHubError
from switchboard.workflow.stack import github_read, records as srec, transitions as stx
from switchboard.workflow.stack.types import SnapshotPrRow, SnapshotRow


@dataclass(frozen=True)
class Freshness:
    status: str  # current | stale | unknown
    changes: tuple[dict[str, Any], ...]
    checked_at: str


def compare(prs: list[SnapshotPrRow], metas: list) -> list[dict[str, Any]]:
    out = []
    for p, m in zip(prs, metas, strict=True):
        if m.head_sha != p.head_sha:
            out.append({"pr": p.number, "field": "head", "was": p.head_sha, "now": m.head_sha})
        if m.base_ref != p.base_ref:
            out.append({"pr": p.number, "field": "base", "was": p.base_ref, "now": m.base_ref})
        if m.state != p.state:
            out.append({"pr": p.number, "field": "state", "was": p.state, "now": m.state})
    return out


def merge(old: SnapshotRow, new: Freshness) -> Freshness:
    """Stale is sticky (U13); unknown never hides an earlier stale."""
    if old.freshness == "stale" and new.status != "stale":
        return Freshness("stale", old.changes, new.checked_at)
    return new


async def check(engine, snap: SnapshotRow) -> Freshness:
    now = engine.core.now()
    if engine.github is None:
        return Freshness("unknown", ({"field": "github", "now": "not configured"},), now)
    prs = srec.snapshot_prs(engine.core, snap.id)
    slug = srec.get_review(engine.core, snap.review_id).repo_slug
    try:
        metas = await github_read.pr_views(engine.github, slug, [p.number for p in prs],
                                           runner=engine.gh_runner)
    except GitHubError as exc:  # GhUncertain and GhFailed are GitHubErrors
        return Freshness("unknown", ({"field": "error", "now": str(exc)[:200]},), now)
    changes = compare(prs, metas)
    stale = any(c["field"] in ("head", "base") for c in changes)
    return Freshness("stale" if stale else "current", tuple(changes), now)


async def refresh(engine, ss_id: str, *, force: bool = False) -> SnapshotRow:
    """On read (cached) and on "Check now" (force, still spaced)."""
    core, cfg = engine.core, engine.config.settings.stack_review
    snap = srec.get_snapshot(core, ss_id)
    wf = records.get_workflow(core, snap.workflow_id)
    if wf.status not in records.TERMINAL:
        return snap  # a running review is checked when it finishes
    age = _age(core.now(), snap.checked_at)
    if age is not None and age < (cfg.check_min_seconds if force
                                  else cfg.freshness_cache_seconds):
        return snap
    fresh = merge(snap, await check(engine, snap))
    stx.set_freshness(core, ss_id, status=fresh.status, changes=fresh.changes,
                      checked_at=fresh.checked_at)
    return srec.get_snapshot(core, ss_id)


def _age(now: str, then: str | None) -> float | None:
    if then is None:
        return None
    return (datetime.fromisoformat(now) - datetime.fromisoformat(then)).total_seconds()
```

(add `from switchboard.workflow import records` at the top; `core.now()` is the injected clock's ISO string.)

Failure modes to pin: (1) `decide` per row of the table above, as a pure table test over hand-built `WorkflowView`s, including: no open step after `review_pr` 3 of 3 → `Finish`; after `review_pr` 1 of 1 → `Finish`; after `review_pr` 2 of 3 with no open step (impossible except by DB edit) → `Wait("no open step")`; (2) the full recipe on `stack_world` with three PRs: `review_pr` 1, 2, 3 then `review_combined`, each run started with mode `review_stack` (capability `read_only`) in its own checkout `<task>.pr<n>` / `<task>.stack` at the right SHA (checked with `git -C <path> rev-parse HEAD`), persona from `personas["pr"]` / `["stack"]`, no `ensure_worktree` call, the task's own worktree unset; (3) a verdict accepted writes the output, the findings and the next step in one transaction; a crash injected inside `record_findings_tx` leaves no output row, no finding and the step still open (the next `advance` re-reads the same file); (4) a bad verdict gets M4's follow-ups with the problems from `check_stack_verdict`, then a failure question offering exactly `retry_step` and `cancel` (Task 2's filter); `retry_step` reuses the same checkout; (5) the gate: a snapshot with agent-config paths admitted with `first_step="stack_gate"` raises one `approval` question (no run started), `allow` opens `review_pr` 1 with its binding, `cancel` cancels the workflow and closes the task `cancelled`; a second `advance` while the gate is pending raises nothing new; (6) finish: freshness `current` when gh agrees; `stale` with the changed PR when the fake gh's head moved; `unknown` when gh fails; the workflow `completed`, the task `done`, every `.pr<n>` and `.stack` checkout released (directories gone, rows kept with `released_at`), branches and snapshot refs untouched, exactly one notice with the counts and the link; (7) recovery: a `completed` workflow whose task is still open (crash after the finish transaction) is closed and notified once on `engine.recover()`; one already notified is not notified again; (8) `refresh`: within 60 s of the last check returns the row without a gh call; after 60 s calls gh once; `force` within 10 s does nothing; a running review is never checked by `refresh`; a stale snapshot whose head moved back stays stale; (9) `queued_runtime` while `review_combined` waits for capacity is the stack persona's runtime; (10) a Codex persona with role `review_stack` chosen for `pr` runs per-PR reviews on Codex in their own checkouts (the per-workspace runtime lock does not object, since each checkout is new), and the prompt carries `ROUTINE_OFF` when the dynamic tool was not registered.

- [ ] **Step 1: Write the failing tests** (`tests/test_stack_kind.py`; the agents act through M4's `world.agent` helpers, writing `verdict.json` with the binding from the step input.)
- [ ] **Step 2: Run to verify failure** — `uv run pytest tests/test_stack_kind.py -q` → FAIL (`KindNotBuilt` waits; module missing).
- [ ] **Step 3: Implement** `kind.py`, `steps.py`, `freshness.py`.
- [ ] **Step 4: Run tests** — `uv run pytest tests/test_stack_kind.py tests/test_workflow_kinds.py tests/test_agent_steps.py -q && uv run ruff check src tests` → PASS.
- [ ] **Step 5: Commit** — `feat(switchboard): M4b stack review recipe, review steps and freshness` (with the trailer).

---

### Task 11: Intake: admission, synchronous snapshot, create, start and rerun

**Files:**
- Create: `switchboard/src/switchboard/workflow/stack/intake.py`
- Test: `switchboard/tests/test_stack_intake.py`

**Interfaces:**
- Consumes: Task 3 (`parse_pr_list`, `repo_for`), Task 4 (`pr_views`, `fetch_stack`), Task 5 (`order_problems`, `measure_stack`, `Moved`, `RefLag`), Task 6 (`SnapshotFacts`, `pr_step_input`), Task 9 (records, transitions), Task 1 (`transitions.create_workflow_tx(kind=)`, `admit_tx(first_step=)`), M4 Task 12 (`intake.AdmissionRefused` is not raised here: every refusal is a `StackRefused`), M4 Task 6 (`github_pr.gh_login`, `GhFailed`, `GhUncertain`), M4 Task 11 (`DeliveryEngine.kick`, `manager.repo_guard`, `manager.unavailable_reason`), `persona_resolve.default_persona`, `persona_store.get_persona`, `Core._insert_task`, `store.new_id`.
- Produces:

```python
"""Stack review intake (M4b spec §2, §3, §8.2). Every refusal is a
StackRefused raised before any row is written."""

import asyncio
import json
from dataclasses import dataclass
from typing import Any, Sequence

from switchboard.core import persona_resolve, persona_store
from switchboard.core.github import GitHubError
from switchboard.core.store import new_id
from switchboard.core.worktrees import WorktreeError
from switchboard.workflow import records, transitions
from switchboard.workflow.github_pr import gh_login
from switchboard.workflow.stack import github_read, snapshot, urls
from switchboard.workflow.stack import records as srec, transitions as stx
from switchboard.workflow.stack.types import PrRef, StackRefused, TakenSnapshot
from switchboard.workflow.stack.verdicts import SnapshotFacts, pr_step_input

KEYS = ("pr", "stack")


@dataclass(frozen=True)
class StackPersonas:
    pr: str | None = None  # persona ids; None = the review_stack default
    stack: str | None = None


@dataclass(frozen=True)
class StackAdmission:
    repo: Any  # RepoConfig
    slug: str
    refs: tuple[PrRef, ...]
    personas: dict[str, str]
    runtimes: dict[str, str]


@dataclass(frozen=True)
class StackCreated:
    review_id: str
    task_id: str
    workflow_id: str
    snapshot_id: str | None
    started: bool


def resolve_personas_static(core, chosen: StackPersonas) -> tuple[dict[str, str], dict[str, str]]:
    """Role and archive checks only (drafts, the CLI). Defaults are resolved
    without availability, so an unavailable default is refused, never swapped."""
    ids, runtimes, default = {}, {}, None
    for key in KEYS:
        pid = getattr(chosen, key)
        if pid is None:
            default = default or persona_resolve.default_persona(core, "review_stack")
            if default is None:
                raise StackRefused("persona", "no persona can review stacks",
                                   "unarchive the Stack Reviewer or create a persona with "
                                   "role review_stack")
            p = default
        else:
            try:
                p = persona_store.get_persona(core, pid)
            except persona_store.NotFound:
                raise StackRefused("persona", f"persona {pid!r} does not exist",
                                   "pick one from the persona list") from None
            if p.archived:
                raise StackRefused("persona", f"persona {p.name!r} is archived",
                                   "pick an active persona")
            if p.role != "review_stack":
                raise StackRefused("persona", f"persona {p.name!r} has role {p.role}; a "
                                   "stack review needs role review_stack",
                                   "pick a stack reviewer persona")
        ids[key], runtimes[key] = p.id, p.runtime
    return ids, runtimes


def resolve_personas(engine, chosen: StackPersonas) -> tuple[dict[str, str], dict[str, str]]:
    ids, runtimes = resolve_personas_static(engine.core, chosen)
    for key in KEYS:
        reason = engine.manager.unavailable_reason(runtimes[key])
        if reason:
            raise StackRefused("persona", reason, "add an account for that runtime, or pick "
                               "a stack reviewer persona on another runtime")
    return ids, runtimes


async def check_stack_admission(engine, items: Sequence[str], *, repo_alias: str | None,
                                personas: StackPersonas) -> StackAdmission:
    cfg = engine.config.settings.stack_review
    refs = urls.parse_pr_list(items, max_prs=cfg.max_prs)
    repo, slug = await asyncio.to_thread(urls.repo_for, engine.config, refs, alias=repo_alias)
    problem = await engine.manager.repo_guard.problem(repo)
    if problem:
        raise StackRefused("repo_guard", problem, "see `switchboard doctor`")
    if engine.github is None:
        raise StackRefused("github_off", "GitHub is not configured",
                           "set gh_config_dir and run `switchboard github login`")
    try:
        await gh_login(engine.github, runner=engine.gh_runner)
    except GitHubError:
        raise StackRefused("github_off", "the GitHub login does not answer",
                           "`switchboard github login`, then `switchboard doctor`") from None
    ids, runtimes = resolve_personas(engine, personas)
    return StackAdmission(repo, slug, tuple(refs), ids, runtimes)


async def take_snapshot(engine, adm: StackAdmission, snap_id: str) -> TakenSnapshot:
    cfg = engine.config.settings.stack_review
    numbers = [r.number for r in adm.refs]
    try:
        async with asyncio.timeout(cfg.snapshot_timeout_seconds):
            for attempt in (1, 2):
                try:
                    metas = await github_read.pr_views(engine.github, adm.slug, numbers,
                                                       runner=engine.gh_runner)
                except GitHubError as exc:
                    raise StackRefused("github_error", f"could not read the PRs: {exc}",
                                       "check `switchboard doctor` and try again") from None
                refused = snapshot.order_problems(metas)
                if refused is not None:
                    raise refused
                try:
                    refs = await asyncio.to_thread(github_read.fetch_stack, engine.github,
                                                   adm.repo, adm.slug, snap_id, metas)
                    return await asyncio.to_thread(
                        snapshot.measure_stack, adm.repo, adm.slug, snap_id, metas, refs,
                        max_commits=cfg.max_commits_per_pr, max_files=cfg.max_files_per_pr)
                except snapshot.Moved as exc:
                    if attempt == 2:
                        raise StackRefused("moved_while_reading", f"PR #{exc.number} changed "
                                           "while Switchboard was reading it",
                                           "try again in a minute") from None
                except snapshot.RefLag as exc:
                    if attempt == 2:
                        raise StackRefused("ref_lag", f"GitHub has not caught up with PR "
                                           f"#{exc.prev}'s branch yet (PR #{exc.number} is "
                                           "based on it)", "try again in a minute") from None
                except WorktreeError as exc:
                    raise StackRefused("git_error", f"git could not read the stack: "
                                       f"{str(exc)[:300]}", "check `switchboard doctor` "
                                       "and try again") from None
    except TimeoutError:
        raise StackRefused("github_error", f"reading the stack took longer than "
                           f"{cfg.snapshot_timeout_seconds} s", "try again") from None
    raise AssertionError("unreachable")


def _title(adm: StackAdmission) -> str:
    return f"Stack review: {adm.slug} " + ", ".join(f"#{r.number}" for r in adm.refs)


def _new_task_and_workflow_tx(core, adm: StackAdmission) -> tuple[str, str]:
    task_id = new_id("t")
    body = "Pull requests, bottom first:\n" + "\n".join(f"- {r.url}" for r in adm.refs)
    core._insert_task(task_id, _title(adm)[:200], adm.repo.alias, body=body, linear_id=None,
                      runtime=adm.runtimes["pr"], queued=False, mode="review_stack",
                      persona_id=adm.personas["pr"], workflow="review_stack")
    wf_id = transitions.create_workflow_tx(core, task_id=task_id, personas=adm.personas,
                                           cycle_cap=0, branch="", base_ref="",
                                           repo_slug=adm.slug, kind="review_stack")
    return task_id, wf_id


def _admit_snapshot_tx(core, *, review_id: str, seq: int, task_id: str, wf_id: str,
                       taken: TakenSnapshot, max_body: int, by: str, via: str,
                       message_id: str | None) -> str:
    ss = stx.insert_snapshot_tx(core, review_id=review_id, seq=seq, task_id=task_id,
                                wf_id=wf_id, taken=taken, max_body=max_body)
    facts = SnapshotFacts.from_taken(taken)
    if taken.agent_config_paths:
        first = "stack_gate"
        first_input = {"snapshot_id": ss, "count": len(taken.prs), "paths": [
            {"pr": p.number, "paths": list(p.agent_config_paths)}
            for p in taken.prs if p.agent_config_paths]}
    else:
        first, first_input = "review_pr", pr_step_input(facts, 1)
    transitions.admit_tx(core, wf_id, by=by, via=via, start_sha=taken.combined_base_sha,
                         message_id=message_id, first_step=first, first_input=first_input)
    return ss


def create_draft(core, config, items: Sequence[str], *, repo_alias: str | None,
                 personas: StackPersonas, by: str, via: str) -> StackCreated:
    """No network (the CLI uses this): URLs, repo, personas' roles. Starting
    re-checks everything."""
    refs = urls.parse_pr_list(items, max_prs=config.settings.stack_review.max_prs)
    repo, slug = urls.repo_for(config, refs, alias=repo_alias)
    ids, runtimes = resolve_personas_static(core, personas)
    adm = StackAdmission(repo, slug, tuple(refs), ids, runtimes)
    with core.tx():
        review_id = stx.create_review_tx(core, repo=repo.alias, slug=slug, refs=refs,
                                         personas=ids, by=by, via=via)
        task_id, wf_id = _new_task_and_workflow_tx(core, adm)
        stx.set_draft_task_tx(core, review_id, task_id)
    return StackCreated(review_id, task_id, wf_id, None, False)


async def create_stack_review(engine, items: Sequence[str], *, repo: str | None = None,
                              personas: StackPersonas = StackPersonas(), by: str, via: str,
                              start: bool, message_id: str | None = None) -> StackCreated:
    adm = await check_stack_admission(engine, items, repo_alias=repo, personas=personas)
    if not start:
        return create_draft(engine.core, engine.config, items, repo_alias=repo,
                            personas=personas, by=by, via=via)
    taken = await take_snapshot(engine, adm, new_id("ss"))
    core = engine.core
    with core.tx():
        review_id = stx.create_review_tx(core, repo=adm.repo.alias, slug=adm.slug,
                                         refs=adm.refs, personas=adm.personas, by=by, via=via)
        task_id, wf_id = _new_task_and_workflow_tx(core, adm)
        ss = _admit_snapshot_tx(core, review_id=review_id, seq=1, task_id=task_id,
                                wf_id=wf_id, taken=taken, by=by, via=via,
                                message_id=message_id,
                                max_body=engine.config.settings.stack_review.max_body_excerpt)
    engine.kick(wf_id)
    return StackCreated(review_id, task_id, wf_id, ss, True)


async def start_stack_review(engine, review_id: str, *, by: str, via: str,
                             message_id: str | None = None) -> StackCreated:
    core = engine.core
    rv = srec.get_review(core, review_id)
    if rv.draft_task_id is None:
        raise StackRefused("not_draft", "this stack review has already started",
                           "use Rerun for a new snapshot")
    adm = await check_stack_admission(engine, [p["url"] for p in rv.prs], repo_alias=rv.repo,
                                      personas=StackPersonas(**rv.personas))
    taken = await take_snapshot(engine, adm, new_id("ss"))
    wf = records.workflow_for_task(core, rv.draft_task_id)
    with core.tx():
        if not stx.clear_draft_task_tx(core, review_id, rv.draft_task_id):
            raise StackRefused("not_draft", "this stack review has already started",
                               "use Rerun for a new snapshot")
        ss = _admit_snapshot_tx(core, review_id=review_id, seq=1, task_id=rv.draft_task_id,
                                wf_id=wf.id, taken=taken, by=by, via=via,
                                message_id=message_id,
                                max_body=engine.config.settings.stack_review.max_body_excerpt)
    engine.kick(wf.id)
    return StackCreated(review_id, rv.draft_task_id, wf.id, ss, True)


async def rerun_stack_review(engine, review_id: str, *, by: str, via: str,
                             message_id: str | None = None) -> StackCreated:
    core = engine.core
    rv = srec.get_review(core, review_id)
    latest = srec.latest_snapshot(core, review_id)
    if rv.draft_task_id is not None or latest is None:
        raise StackRefused("not_draft", "this stack review has not started yet",
                           "start it first")
    if records.get_workflow(core, latest.workflow_id).status not in records.TERMINAL:
        raise StackRefused("running", "a review of this stack is running",
                           "wait for it, or cancel its task first")
    adm = await check_stack_admission(engine, [p["url"] for p in rv.prs], repo_alias=rv.repo,
                                      personas=StackPersonas(**rv.personas))
    taken = await take_snapshot(engine, adm, new_id("ss"))
    with core.tx():
        now_latest = srec.latest_snapshot(core, review_id)
        if now_latest is None or now_latest.id != latest.id:
            raise StackRefused("running", "another rerun of this stack just started",
                               "open the review page")
        task_id, wf_id = _new_task_and_workflow_tx(core, adm)
        ss = _admit_snapshot_tx(core, review_id=review_id, seq=latest.seq + 1,
                                task_id=task_id, wf_id=wf_id, taken=taken, by=by, via=via,
                                message_id=message_id,
                                max_body=engine.config.settings.stack_review.max_body_excerpt)
        stx.supersede_snapshot_tx(core, latest.id, ss)
    engine.kick(wf_id)
    return StackCreated(review_id, task_id, wf_id, ss, True)
```

(`StackRefused` raised inside `with core.tx():` rolls the whole transaction back: `Core.tx()` rolls back on any exception. A refusal after the fetch leaves only the snapshot refs, which are harmless and kept, U21.)

Failure modes to pin: (1) every refusal kind of spec §3.3 reachable from intake (driven through the fake gh and the local bare remote of `stack_world`) writes no `stack_reviews`, `tasks`, `workflows`, `stack_snapshots` or event rows (row counts before/after); (2) `wrong_order` carries the suggestion through `to_detail()`; (3) a moved head between `pr view` and the fetch (the fake gh answers an old `headRefOid` once) is retried and succeeds; twice is `moved_while_reading`; a lagging branch is retried once, then `ref_lag`; (4) the snapshot timeout (fake gh `timeout` with `snapshot_timeout_seconds: 10` and an injected short runner timeout) is `github_error` and leaves nothing; (5) `create_stack_review(start=True)` writes review, task (`mode review_stack`, `workflow review_stack`), workflow (`kind review_stack`, `active`), snapshot (seq 1) and its PR rows and the first step in one transaction, then kicks the engine; with agent-config paths the first step is `stack_gate`; (6) `start=False` writes a draft with `draft_task_id` and no snapshot; `start_stack_review` takes the snapshot, admits the draft's own workflow and clears `draft_task_id`; a second start is `not_draft`; a start whose stack is now out of date leaves the draft unchanged; (7) `rerun_stack_review` while the latest workflow is active is `running` (409); after completion it creates seq 2 with a new task and workflow and sets `superseded_by` on seq 1; two concurrent reruns: exactly one succeeds (the in-transaction re-check or the `(review_id, seq)` unique index), the other gets `running`; (8) personas: the default is the Stack Reviewer for both keys; with no Claude account the request is refused naming `claude`, even though a Codex `review_stack` persona exists (no swap); an explicit persona with role `review` is refused; an archived one is refused; (9) a repo whose RepoGuard fails (server mode without `chattr +i`) is refused `repo_guard`; GitHub off is `github_off`.

- [ ] **Step 1: Write the failing tests** (`tests/test_stack_intake.py` on `stack_world`.)
- [ ] **Step 2: Run to verify failure** — FAIL.
- [ ] **Step 3: Implement** `intake.py`.
- [ ] **Step 4: Run tests** — `uv run pytest tests/test_stack_intake.py -q && uv run ruff check src tests` → PASS.
- [ ] **Step 5: Commit** — `feat(switchboard): M4b stack review intake, snapshot, start and rerun` (with the trailer).

---
### Task 12: API: stack-review routes, read models, export, inbox and task detail

**Files:**
- Create: `switchboard/src/switchboard/web/stack_api.py` (`stack_router(manager, engine) -> APIRouter`, `review_out(core, engine, view) -> StackReviewOut`)
- Modify: `switchboard/src/switchboard/web/models.py` (fenced: the models below; `TaskDetailOut.stack_review_id: str | None = None`; `InboxOut.stack_reviews: list[StackReviewItemOut] = []`)
- Modify: `switchboard/src/switchboard/web/api.py` (fenced: `router.include_router(stack_router(manager, engine))` next to M4's `workflow_router`; `task` fills `stack_review_id` from `srec.review_for_task`; `inbox` fills `stack_reviews` from `srec.ready_reviews(since=now - 7 days)`)
- Modify (generated): `switchboard/web-ui/openapi.json`, `switchboard/web-ui/src/api/schema.d.ts`
- Test: `switchboard/tests/test_api_stack.py`; `tests/test_openapi.py` stays green after regeneration

**Interfaces:**
- Consumes: Task 8 (`export.render_markdown`, `permalink`, `commit_link`, `compare_link`), Task 9 (`load_stack_view`, `reviews_page`, `ready_reviews`, `review_for_task`), Task 10 (`freshness.refresh`), Task 11 (`create_stack_review`, `start_stack_review`, `rerun_stack_review`, `StackPersonas`), Task 1 (`StackRefused`, `CONFLICT_KINDS`), M4 Task 17 (`PersonaRefOut`, `StepOut`), M4 Task 11 (`engine.waiting_reason`), `records.pending_question`.
- Produces (`web/models.py`, fenced):

```python
class StackFindingOut(BaseModel):
    id: str
    ref: str
    kind: str  # packet | note
    scope: str  # pr | stack
    pr_number: int | None
    prs: list[int]
    commit_sha: str | None
    reviewed_sha: str
    severity: str | None
    file: str | None
    line_start: int | None
    line_end: int | None
    summary_plain: str
    details: dict[str, Any]  # evidence, acceptance_criterion, required_correction, required_tests
    permalink: str | None
    commit_url: str | None


class StackPrOut(BaseModel):
    position: int
    number: int
    url: str
    title: str
    author: str
    state: str
    is_draft: bool
    is_cross_repo: bool
    base_ref: str
    base_sha: str
    head_ref: str
    head_sha: str
    diff_base_sha: str
    compare_url: str
    commits: list[dict[str, str]]
    commits_total: int
    files: list[dict[str, Any]]
    files_total: int
    insertions: int
    deletions: int
    agent_config_paths: list[str]
    step_state: str | None  # pending | running | succeeded | ... | None (not reached)
    verdict: str | None
    summary_plain: str | None
    findings: list[StackFindingOut]
    notes: list[StackFindingOut]


class StackCombinedOut(BaseModel):
    step_state: str | None
    verdict: str | None
    summary_plain: str | None
    findings: list[StackFindingOut]
    notes: list[StackFindingOut]


class StackSnapshotOut(BaseModel):
    id: str
    seq: int
    task_id: str
    workflow_id: str
    workflow_status: str
    digest: str
    taken_at: str
    base_ref: str
    base_sha: str
    combined_base_sha: str
    top_head_sha: str
    agent_config_paths: list[str]
    freshness: str
    changes: list[dict[str, Any]]
    checked_at: str | None
    superseded_by: str | None
    waiting_reason: str | None
    question_id: str | None
    prs: list[StackPrOut]
    combined: StackCombinedOut | None  # None for a single-PR review


class StackSnapshotSummaryOut(BaseModel):
    id: str
    seq: int
    taken_at: str
    freshness: str
    workflow_status: str
    findings: int
    critical: int


class StackReviewOut(BaseModel):
    id: str
    repo: str
    repo_slug: str
    prs: list[dict[str, Any]]  # [{"number", "url"}]
    personas: dict[str, PersonaRefOut]
    draft_task_id: str | None
    created_at: str
    snapshot: StackSnapshotOut | None
    history: list[StackSnapshotSummaryOut]


class StackReviewItemOut(BaseModel):
    id: str
    repo_slug: str
    numbers: list[int]
    created_at: str
    latest: StackSnapshotSummaryOut | None


class StackPersonasIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pr: str | None = None
    stack: str | None = None


class NewStackReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prs: list[Annotated[str, Field(min_length=1, max_length=2000)]] = Field(
        min_length=1, max_length=40)
    repo: str | None = None
    personas: StackPersonasIn | None = None
    start: bool = True
```

- Produces (routes, all `async def`, under the existing `require_login` + `require_same_origin`):

| route | result | errors |
|---|---|---|
| `POST /api/stack-reviews` (`NewStackReviewIn`) | 201 `StackReviewOut` | 422 `{"detail": StackRefused.to_detail()}`; 409 for `CONFLICT_KINDS` |
| `GET /api/stack-reviews?limit=50` | `list[StackReviewItemOut]` (newest first, `limit` 1..200) | — |
| `GET /api/stack-reviews/{id}?snapshot=ss_…` | `StackReviewOut`; calls `freshness.refresh(engine, ss)` first (cached 60 s; only for terminal workflows) | 404 unknown review or a snapshot of another review |
| `POST /api/stack-reviews/{id}/start` | `StackReviewOut` | 422 / 409 as above |
| `POST /api/stack-reviews/{id}/rerun` | `StackReviewOut` (the new snapshot) | 409 `running`, 422 others |
| `POST /api/stack-reviews/{id}/check` | `StackReviewOut` after `refresh(force=True)` | 404 |
| `GET /api/stack-reviews/{id}/export.md?snapshot=&pr=` | `text/markdown; charset=utf-8`, `Content-Disposition: inline; filename="stack-review-<id>.md"` | 404 unknown review, snapshot or PR |

`review_out` maps a `StackView`: per PR, `findings` = packets with `scope == "pr"` and that `pr_number`, `notes` = notes with that `pr_number`; `combined` = `stack`-scope packets and notes without a PR (None when the snapshot has one PR); `step_state` from `view.step_states`; `permalink`/`commit_url`/`compare_url` from Task 8's helpers; `waiting_reason` from `engine.waiting_reason(wf)`; `question_id` from `records.pending_question`. Persona refs as M4's `PersonaRefOut`.

Failure modes to pin: (1) a refused request answers 422 with `kind`, `reason`, `fix` and `suggested_order`, and the row counts are unchanged; `running`/`not_draft` are 409; (2) `GET` of an unknown id is 404; `?snapshot=` of another review's snapshot is 404 (never leaked); (3) the `GET` freshness refresh calls gh at most once a minute (two GETs within 60 s → one `pr view` round); a running review's `GET` never calls gh; `POST /check` twice within 10 s → one round; (4) the export of a stale snapshot starts with the stale block; `?pr=99` (not in the snapshot) is 404; the media type is `text/markdown`; (5) a manual task's `GET /api/tasks/{id}` has `stack_review_id: null` and is otherwise unchanged; a stack task's detail has the review id (draft and started); (6) `GET /api/inbox` lists completed reviews of the last 7 days in `stack_reviews` with finding counts, and the stack gate in `questions` with its task title (M4's `/inbox` code); (7) every response is built from rows only (no git at request time) except `refresh`'s gh call; (8) `openapi.json` regenerated matches `uv run switchboard openapi`.

- [ ] **Step 1: Write the failing tests** (`tests/test_api_stack.py` on `stack_world` through `TestClient`.)
- [ ] **Step 2: Run to verify failure** — FAIL.
- [ ] **Step 3: Implement** the models, the router, the two fenced `api.py` edits; regenerate: `uv run switchboard openapi --out web-ui/openapi.json && (cd web-ui && npm run gen:api)`.
- [ ] **Step 4: Run tests** — `uv run pytest tests/test_api_stack.py tests/test_openapi.py tests/test_api_workflow.py -q && (cd web-ui && npm test && npm run build)` → PASS.
- [ ] **Step 5: Commit** — `feat(switchboard): M4b stack review API, export and inbox` (with the trailer; includes the regenerated `openapi.json` and `schema.d.ts`).

---

### Task 13: Orchestrator: `create_stack_review`, `rerun_stack_review`, prompt and status snapshot

**Files:**
- Modify: `switchboard/src/switchboard/orchestrator/tools.py` (`TOOL_SPECS`, two new tools; fenced)
- Modify: `switchboard/src/switchboard/orchestrator/policy.py` (`TOOL_NAMES`; fenced)
- Modify: `switchboard/src/switchboard/orchestrator/prompt.py` (`_PROMPT`: one rule, the tool list line, and the `review_stack` sentence of the `create_task` bullet; fenced)
- Modify: `switchboard/src/switchboard/core/snapshot.py` (`stack_reviews` in the status snapshot; fenced)
- Test: `switchboard/tests/test_orchestrator_stack.py`

**Interfaces:**
- Consumes: Task 11 (`create_stack_review`, `rerun_stack_review`, `StackPersonas`), Task 9 (`reviews_page`, `latest_snapshot`, `findings_of`), Task 1 (`StackRefused`), M4 Task 16 (`WakeContext`, `OrchestratorTools(..., engine=, wake=)`, the user-message rule), M3b persona name lookup used by `create_task` (`persona_store.find_by_name` or the helper `create_task` uses; reuse it).
- Produces:
  - Tool `create_stack_review` — schema (`additionalProperties: false`): `pr_urls: array of string (1..20, each ≤ 2000)`, `repo?: string`, `personas?: {pr?: string, stack?: string}` (persona **names**, resolved like `create_task`'s), `start?: boolean` (default true). Start is honoured only when `wake.kind == "user_message"`; otherwise it creates a draft and returns `"note": "created as a draft: stack reviews start only from a user message; the operator can press Start"`. Result: `{"review_id", "task_id", "snapshot_id", "started", "prs": [numbers], "link"}`. A `StackRefused` is a tool error whose text is `"<reason>; fix: <fix>"` plus `"; suggested order: #11, #12, #13"` when present.
  - Tool `rerun_stack_review` — `review_id: string`; only in a user-message wake (else a tool error "a rerun starts only from a user message or the dashboard"); result as above.
  - `TOOL_NAMES` gains both, in `TOOL_SPECS` order.
  - Prompt rule (one bullet, replacing nothing else): "When the user asks to review a stack of pull requests ("review this stack: <links>"), call create_stack_review with the links in the order the user gave them (bottom first); never reorder them yourself. If it fails with a suggested order, tell the user and ask before retrying with that order. Stack reviews are read-only: Switchboard never posts to GitHub, so never offer to comment, approve or merge." The `create_task` bullet's mode list drops `review_stack` from the modes the model should pick ("for a stack of PRs use create_stack_review").
  - Status snapshot: `stack_reviews` (at most `LIST_CAP`): reviews whose latest snapshot's workflow is active or waiting, or completed in the last 24 hours: `{id, repo, numbers, status, freshness, findings, critical}`.

Failure modes to pin: (1) `create_stack_review(start=true)` in a `user_message` wake starts it (snapshot taken, workflow active, `admitted_via` carrying the message id); in a `run_idle`, `question` or `events` wake it creates a draft with the note; (2) a wrong order returns a tool error with the suggested order and writes nothing; the model's retry with the suggested order succeeds (asserted through the scripted brain in Task 18); (3) unknown persona names are a tool error listing the stack-reviewer names; (4) `rerun_stack_review` outside a user-message wake is refused; inside one it reruns; (5) `tests/test_orchestrator_tools.py::test_tools_never_touch_sql` stays green (the tools call `stack.intake` and `stack.records` functions only); (6) the orchestrator gets no wakes for stack-review step runs or completions (M4's `_describe` rules already drop step-run idles and workflow questions; asserted here for the stack kind); (7) the snapshot entry carries counts, never finding text.

- [ ] **Step 1: Write the failing tests** (`tests/test_orchestrator_stack.py`, the tools driven directly with a `WakeContext`.)
- [ ] **Step 2: Run to verify failure** — FAIL.
- [ ] **Step 3: Implement** the tools, policy names, prompt and snapshot block.
- [ ] **Step 4: Run tests** — `uv run pytest tests/test_orchestrator_stack.py tests/test_orchestrator_tools.py tests/test_orchestrator_policy.py tests/test_orchestrator.py -q` → PASS.
- [ ] **Step 5: Commit** — `feat(switchboard): M4b orchestrator stack review tools` (with the trailer).

---

### Task 14: CLI: `switchboard stack-review add|list|export`

**Files:**
- Create: `switchboard/src/switchboard/stack_cli.py`
- Modify: `switchboard/src/switchboard/cli.py` (fenced: `stack_cli.add_parsers(sub)` after `repo_cli.add_parsers`, and its dispatch)
- Test: `switchboard/tests/test_stack_cli.py`

**Interfaces:**
- Consumes: Task 11 (`create_draft`, `StackPersonas`), Task 9 (`reviews_page`, `load_stack_view`, `latest_snapshot`, `findings_of`), Task 8 (`render_markdown`), `config.load_config`, `add_config_argument`, `store.connect`, `Core`, `migrations.migrate`, the M3b persona name lookup.
- Produces:
  - `switchboard stack-review add <url>… [--repo ALIAS] [--persona-pr NAME] [--persona-stack NAME] [--config DIR]` → creates a **draft** with `create_draft(..., by="operator", via="cli")` (no network from the CLI); prints `created stack review sr_… (draft): octo/app #11, #12, #13` and `start it: <base_url>/app/stack-reviews/sr_…`; a `StackRefused` prints `error: <reason>` and `fix: <fix>` (and `suggested order: …` when present) and exits 2.
  - `switchboard stack-review list [--limit N]` → one line per review: `sr_…  octo/app  #11 #12 #13  <status>  <freshness>  <findings> findings (<critical> critical)`.
  - `switchboard stack-review export <review id> [--snapshot ss_…] [--pr N]` → `render_markdown` on stdout (rows only; freshness as last recorded, and the export says when it was checked: the CLI never calls GitHub).

Failure modes to pin: (1) `add` with a wrong-repo URL, a duplicate, too many URLs or an unknown persona name exits 2 with the fix line and writes nothing; (2) `add` never runs `gh` or `git fetch` (assert with a `PATH` that has no `gh` and a repo with no remote access); (3) `add` against a database another process holds open works (WAL, as `task add`); (4) `export` of an unknown id exits 2; of a draft prints "Not started yet."; (5) `list` on an empty database prints nothing and exits 0.

- [ ] **Step 1: Write the failing tests** (`tests/test_stack_cli.py`, calling `cli.main([...])` with a temp config dir, like `test_cli.py`.)
- [ ] **Step 2: Run to verify failure** — FAIL.
- [ ] **Step 3: Implement** `stack_cli.py` and the `cli.py` hook.
- [ ] **Step 4: Run tests** — `uv run pytest tests/test_stack_cli.py tests/test_cli.py -q` → PASS.
- [ ] **Step 5: Commit** — `feat(switchboard): M4b stack-review CLI (drafts, list, export)` (with the trailer).

---

### Task 15: M4b E2E harness: the stacked bare remote, the fake gh stack view, agents

**Files:**
- Create: `switchboard/tests/e2e/m4b_harness.py`
- Test: `switchboard/tests/e2e/test_m4b_harness_smoke.py` (boots, builds the default stack, requests a review from the dashboard API, and reaches `review_pr` 1 running; stays as the harness's regression test)

**Interfaces:**
- Consumes: M4 Task 18 (`World`, `Agents`, `ScriptedBrain`, `Clock`, `Tick`, `Transcript`-based `write_artifact`), Task 4 (the fake gh `stack` block and `read_only` flag), Task 11/12 (the API).
- Produces (`tests/e2e/m4b_harness.py`):

```python
"""M4b E2E harness: M4's World plus a stacked "GitHub" remote.

Determinism: every commit uses the injected clock's date and a fixed author,
so SHAs are stable; refs/pull/<n>/head are written with update-ref exactly as
GitHub keeps them; the fake gh reads headRefOid from the bare remote at call
time, so moving a head moves both. Artifacts alias sr_/ss_/sf_/t_/wf_/st_ ids
and every SHA; times are never written.

Failure modes this harness exists to expose: a stack request that writes rows
on refusal; a reviewer started in the wrong checkout or at the wrong SHA; a
finding bound to the wrong PR, commit or snapshot; a stale head reported as
current; any write to GitHub (forbidden gh calls, moved remote refs)."""

DEFAULT_STACK = (
    {"number": 11, "branch": "stack-a", "base": "main", "title": "Add the queue",
     "author": "alice", "files": {"core/queue.py": QUEUE_A}, "message": "a: add queue"},
    {"number": 12, "branch": "stack-b", "base": "stack-a", "title": "Add the queue lock",
     "author": "bob", "files": {"core/lock.py": LOCK_B, "core/queue.py": QUEUE_B},
     "message": "b: add lock"},
    {"number": 13, "branch": "stack-c", "base": "stack-b", "title": "Expose the lock in the API",
     "author": "alice", "files": {"api/routes.py": ROUTES_C, "tests/test_routes.py": TEST_C},
     "message": "c: expose lock"},
)


class StackRemote:
    def __init__(self, world: "StackWorld") -> None: ...
    def build(self, specs=DEFAULT_STACK) -> None:
        """Commit each PR's files on its branch (from its base branch) in a scratch
        clone, push the branches to the bare remote, `update-ref refs/pull/<n>/head`,
        and register each PR in the fake gh state's `stack.prs`."""
    def push_to(self, number: int, files: dict[str, str], message: str) -> str: ...
    def amend(self, number: int, files: dict[str, str]) -> str:
        """Rewrite the PR's head commit without restacking the PRs above it."""
    def set_state(self, number: int, state: str) -> None: ...
    def set_base(self, number: int, base: str) -> None: ...
    def add_fork_pr(self, number: int, base: str, files: dict[str, str]) -> None:
        """isCrossRepository: true; only refs/pull/<n>/head exists in the base repo."""
    def url(self, number: int) -> str: ...
    def refs(self) -> dict[str, str]:  # git for-each-ref of the bare remote
        ...
    def sha(self, number: int) -> str: ...


class StackWorld(World):
    def __init__(self, tmp_path, monkeypatch, *, stack=DEFAULT_STACK,
                 accounts=("claude-a", "codex-a"), stack_review: dict | None = None,
                 **kw) -> None:
        """M4's World with the fake gh in read_only mode and a StackRemote built."""
    def request(self, numbers, *, start=True, personas=None, raw=None) -> Response:
        """POST /api/stack-reviews with the URLs of `numbers` (or `raw` strings)."""
    def review(self, review_id: str | None = None, **params) -> dict: ...
    def review_id(self) -> str: ...
    def stack_step(self, kind: str, pr: int | None = None, state: str | None = None) -> dict | None: ...
    def export(self, **params) -> str: ...
    def row_counts(self) -> dict[str, int]:  # stack_reviews, tasks, workflows, stack_snapshots, events
        ...
    def gh_calls(self) -> list[str]:  # "pr view", "auth git-credential", ... (shapes only)
        ...
    def forbidden_gh_calls(self) -> list[list[str]]: ...
    def stack_facts(self) -> dict:
        """Artifact facts: snapshots (seq, freshness, digest alias, PR rows with
        base/head/diff-base aliases), steps (kind, position, state), checkouts
        (name, sha alias, released), findings (ref alias, scope, pr, commit alias,
        file:line, severity), Telegram texts (first line), gh call shapes,
        forbidden calls, remote_refs_unchanged."""
    def write_artifact(self, name: str) -> None: ...


class StackAgents(Agents):
    def stack_verdict(self, run: dict, *, verdict: str | None = None, packets=(),
                      notes=(), override: dict | None = None) -> None:
        """Write verdict.json in the run's checkout, echoing the binding from the
        step's input. Placeholders resolved from the snapshot rows: "@HEAD_12@",
        "@BASE_12@", "@TOP@", "@COMMIT_12_1@" (the first commit of #12), so tests
        never spell a SHA. verdict defaults to approved/corrections_required by
        whether packets were given."""
```

Failure modes to pin (the smoke test): (1) the fake gh refuses `pr create` in this world and records it as forbidden; (2) `refs/pull/<n>/head` in the bare remote equals the branch tip after `build`, and `push_to` moves both; (3) two runs of the smoke test produce byte-identical artifacts; (4) the daemon's fetch reaches the bare remote only through `https://github.com/` + `insteadOf` (the clone's own `origin` is renamed `unused`, as in M4's harness).

- [ ] **Step 1: Write the smoke test** (`test_m4b_harness_smoke.py`), run it red.
- [ ] **Step 2: Implement** `m4b_harness.py`.
- [ ] **Step 3: Run twice** — `SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest tests/e2e/test_m4b_harness_smoke.py -q && uv run pytest tests/e2e/test_m4b_harness_smoke.py -q` → PASS, artifact stable.
- [ ] **Step 4: Commit** — `test(switchboard): M4b E2E harness with a stacked bare remote` (with the trailer).

---
### Task 16: Dashboard: Review stack request, stack review page, inbox, task link

**Files:**
- Create: `switchboard/web-ui/src/lib/stack.ts` (`splitUrls(text) -> string[]` mirroring Task 3's splitting for the preview; `counts(findings)`; `shortSha`), `src/components/StackRequestForm.tsx`, `src/components/StackFinding.tsx`, `src/pages/StackReviewPage.tsx`
- Create tests: `src/lib/stack.test.ts`, `src/components/StackRequestForm.test.tsx`, `src/components/StackFinding.test.tsx`, `src/pages/StackReviewPage.test.tsx`
- Modify: `src/api/types.ts` (aliases), `src/api/queries.ts` (`useStackReview(id, snapshot?)`, `useStackReviews()`, `useCreateStackReview()`, `useStartStackReview(id)`, `useRerunStackReview(id)`, `useCheckStackReview(id)`; keys), `src/pages/NewTask.tsx` (mode Review stack renders `StackRequestForm` instead of the title/body fields), `src/pages/TaskDetail.tsx` (a link "Open stack review" when `t.stack_review_id`), `src/components/Inbox.tsx` ("Ready to inspect" lists `stack_reviews`), `src/App.tsx` (route `/stack-reviews/:reviewId`), `src/lib/modes.ts` (`review_stack.help` = "Reviews an existing stack of pull requests, bottom first, one PR at a time and then as a whole. Read-only: nothing is posted to GitHub."), `src/test/fixtures.ts`
- Test: the files above plus fixture updates for `NewTask.test.tsx`, `TaskDetail.test.tsx`, `Inbox.test.tsx`

**Interfaces:**
- Consumes: Task 12's schema (`StackReviewOut`, `StackSnapshotOut`, `StackPrOut`, `StackCombinedOut`, `StackFindingOut`, `StackReviewItemOut`, `NewStackReviewIn`), M4's `Markdown`, `ActivityFeed`, `QuestionCard`, `api`/`unwrap`, the persona list query.
- Produces: `StackRequestForm({ onCreated })`, `StackFinding({ finding })`, `StackReviewPage()`.

`StackRequestForm`: a textarea labelled "Pull request links, bottom of the stack first", a live preview list (`#11 → #12 → #13` from `splitUrls`), two persona selects (role `review_stack`, the seeded Stack Reviewer preselected for both), an optional repo select shown only after a 422 `ambiguous_repo`, and "Review". A 422 shows `reason` and `fix` in an alert; with `suggested_order` it adds a button "Use #11, #12, #13" that rewrites the textarea in that order (it never submits by itself). A 201 navigates to `/stack-reviews/<id>`.

`StackReviewPage` (phone-first, one column):

```tsx
/** One stack review. Header: repo, PR chips in order, freshness badge, snapshot
 * time, persona; actions Check now / Rerun / Export. Body: progress (the running
 * step's live activity or its waiting reason, or the pending gate question),
 * one card per PR, the cross-stack section, history. All GitHub and agent text
 * is React text; summary_plain goes through the text-only Markdown renderer. */
export function StackReviewPage() {
  const { reviewId = "" } = useParams();
  const [params] = useSearchParams();
  const review = useStackReview(reviewId, params.get("snapshot") ?? undefined);
  if (review.isLoading) return <p className="muted">Loading…</p>;
  if (review.error || !review.data) return <p role="alert">Stack review not found.</p>;
  const r = review.data;
  const s = r.snapshot;
  return (
    <main className="stack-review">
      <StackHeader review={r} />
      {!s && <DraftNotice review={r} />}
      {s && <Progress snapshot={s} />}
      {s && s.prs.map((pr) => <PrCard key={pr.number} pr={pr} slug={r.repo_slug} />)}
      {s?.combined && <CombinedCard combined={s.combined} />}
      {r.history.length > 1 && <History review={r} current={s?.id} />}
    </main>
  );
}
```

`StackHeader`: chips `#11 → #12 → #13` linking to the PR URLs (`rel="noreferrer noopener"`); the freshness badge (`current` green, `stale` red "stale: #12 changed", `unknown` grey "could not check"); "Check now" (disabled 10 s after a click), "Rerun" (confirm sheet: "Take a new snapshot and review the stack again?"; a 409 shows "A review of this stack is running"), "Export" (opens a sheet with the Markdown in a read-only `<textarea>` and "Copy", plus a per-PR export select). `PrCard`: title, author, `base ← head`, range with a compare link, commit list folded, files folded, the step state ("waiting", "reviewing", "reviewed"), the verdict ("No blocking findings" / "Changes suggested: 1 critical, 1 important"), `StackFinding` per finding, notes. `StackFinding`: severity badge, `summary_plain`, `file:line` as an anchor to `permalink` (only when it starts with `https://github.com/`), the commit short SHA linking to `commit_url`, the technical fields in `<details>`. A stale snapshot shows a banner above the cards: "PR #12 changed after this review. Findings may no longer apply. Rerun".

Failure modes to pin: (1) a finding `summary_plain` or PR title containing `<img src=x onerror=alert(1)>` and a `javascript:` link renders as text (no `img`/`script` elements, no anchor whose href does not start with `https://github.com/`); (2) a 422 `wrong_order` shows the suggestion button, which reorders the textarea and does not submit; (3) the page polls (TanStack `refetchInterval` 5 s while the workflow is active, off when terminal) and updates live through the PR cards; (4) at 360 px nothing scrolls horizontally (long SHAs and paths wrap with `overflow-wrap: anywhere`); (5) "Check now" is disabled for 10 s after use; Rerun asks for confirmation and handles 409; (6) a single-PR review has no cross-stack card; a draft shows "Not started" with a Start button; (7) a pending `stack_gate` question renders through `QuestionCard` with the paths and Allow / Cancel.

- [ ] **Step 1: Write the failing tests** (vitest + testing-library, `mockApi` fixtures for a running, a completed current, a stale and a draft review.)
- [ ] **Step 2: Run to verify failure** — `cd switchboard/web-ui && npm test` → FAIL.
- [ ] **Step 3: Implement** the components, page, route and edits.
- [ ] **Step 4: Run** — `npm test && npm run build` → PASS.
- [ ] **Step 5: Commit** — `feat(switchboard): M4b dashboard stack review request and results page` (with the trailer).

---

### Task 17: E2E correct stack and cross-stack finding (scenarios 1, 5)

**Files:**
- Create: `switchboard/tests/e2e/test_m4b_stack_review.py`, `switchboard/tests/e2e/test_m4b_cross_stack.py`
- Create (generated, committed): `switchboard/tests/e2e/artifacts/m4b_stack_review.e2e.json`, `m4b_cross_stack.e2e.json`
- Modify (append only, fenced `# M4b Task 17`): `switchboard/tests/e2e/m4b_harness.py` if a helper is missing

**Interfaces:**
- Consumes: Task 15's `StackWorld`, `StackAgents`; everything else through its public surface (HTTP API, the Telegram fake, the bare remote, the fake gh state).
- Produces: two committed artifacts.

These E2E files are the acceptance tests of the spec (§14, "written first"): their assertions were fixed by the spec before any code; each wave-4 task writes them, runs them red against the integrated branch, and fixes what they expose in the owning module (fenced `# M4b Task 17 fix` blocks, listed in the execution record).

Scenario 1 - **correct stack** (`m4b_stack_review`, B1-B3, spec §3, §5, §6, §9):

```python
# switchboard/tests/e2e/test_m4b_stack_review.py
"""Three stacked PRs → snapshot → three per-PR reviews in their own checkouts →
combined review → completed, current; nothing written to GitHub.

Failure modes: a wrong diff base for the bottom PR after main moved; a reviewer
in the wrong checkout or at the wrong SHA; a reviewer that is not read-only or
not the Stack Reviewer; a finding without its commit; more than one Telegram
message; any gh call but `pr view`; a moved ref in the remote."""

from tests.e2e.m4b_harness import StackAgents, StackWorld


def test_m4b_stack_review(tmp_path, monkeypatch):
    w = StackWorld(tmp_path, monkeypatch)
    w.remote.commit_on_main({"README.md": "moved\n"})  # main moves after stack-a branched
    before = w.remote.refs()
    c = w.start()
    a = StackAgents(w)
    resp = w.request([11, 12, 13])
    assert resp.status_code == 201, resp.text
    r = resp.json()
    s = r["snapshot"]
    p11, p12, p13 = s["prs"]
    assert p11["diff_base_sha"] == w.remote.fork_point("stack-a")  # not main's new tip
    assert (p12["diff_base_sha"], p13["diff_base_sha"]) == (p11["head_sha"], p12["head_sha"])
    assert s["combined_base_sha"] == p11["diff_base_sha"] and s["top_head_sha"] == p13["head_sha"]
    for n, pr in ((11, p11), (12, p12), (13, p13)):
        step = w.wait(lambda n=n: w.stack_step("review_pr", pr=n, state="running"), f"#{n}")
        run = w.run_of(step)
        assert run["worktree"].endswith(f".pr{n}") and w.git_head(run["worktree"]) == pr["head_sha"]
        spec = w.fake("claude").started[-1][0]
        assert spec.capability == "read_only" and run["persona"]["name"] == "Stack Reviewer"
        assert f"{pr['diff_base_sha']}..{pr['head_sha']}" in w.fake("claude").started[-1][1]
        if n == 12:
            a.stack_verdict(run, packets=[{
                "id": "p1", "scope": "pr", "pr_number": 12, "commit": "@COMMIT_12_1@",
                "severity": "Important", "file": "core/lock.py", "line_start": 3,
                "line_end": 5, "evidence": "core/lock.py:3 releases before the write",
                "acceptance_criterion": "the lock is held across the write",
                "required_correction": "release after the write",
                "required_tests": ["E2E: two writers"], "summary_plain": "The lock is released too early."}])
        else:
            a.stack_verdict(run)
        a.finish(run)
    comb = w.wait(lambda: w.stack_step("review_combined", state="running"), "combined")
    assert w.run_of(comb)["worktree"].endswith(".stack")
    a.stack_verdict(w.run_of(comb))
    a.finish(w.run_of(comb))
    done = w.wait(lambda: w.review()["snapshot"]["workflow_status"] == "completed" and w.review(), "done")
    assert done["snapshot"]["freshness"] == "current"
    f = done["snapshot"]["prs"][1]["findings"][0]
    assert f["commit_sha"] == w.remote.commits(12)[0] and f["reviewed_sha"] == p12["head_sha"]
    assert f["permalink"].endswith(f"/blob/{p12['head_sha']}/core/lock.py#L3-L5")
    assert w.task(r["snapshot"]["task_id"])["status"] == "done"
    assert all(not w.path_exists(ws) for ws in w.checkouts())  # released, rows kept
    assert len(w.telegram_texts()) == 1 and w.telegram_texts()[0].startswith("Stack review ready")
    assert set(w.gh_calls()) <= {"pr view", "auth git-credential", "api user"}
    assert w.forbidden_gh_calls() == [] and w.remote.refs() == before
    w.write_artifact("m4b_stack_review")
```

(`commit_on_main`, `fork_point`, `commits`, `git_head`, `checkouts`, `path_exists`, `task` are harness helpers; add any that Task 15 did not provide in a fenced block at the end of `m4b_harness.py`.)

Scenario 5 - **cross-stack finding** (`m4b_cross_stack`, B2, spec §7): `StackWorld(stack_review={...}, delivery={"output_retries": 4})`; the three per-PR reviews approve; the combined reviewer writes in turn (a) a `stack` packet with `prs: [13]`, (b) a `stack` packet on `api/nope.py`, (c) a `pr` packet on #12 with `commit: "@COMMIT_11_1@"`, (d) a `stack` packet on `api/routes.py` with `line_end` past the end of the file → each rejected; the run receives a follow-up whose text names the expected value (the follow-up texts, aliased, are in the artifact); then (e) a valid `stack` packet `prs: [11, 13]`, `pr_number: 13`, `commit: "@COMMIT_13_1@"`, `file: "api/routes.py"`, lines 4-9 → accepted; the API's `combined.findings[0]` has `scope: stack`, `prs: [11, 13]`, `reviewed_sha` = the top head; `GET /export.md` contains "### Cross-stack" with the top-head permalink and the commit link and, for #12, "**No blocking findings.**"; `GET /export.md?pr=12` contains only "### PR #12"; the export text is stored in the artifact (aliased).

- [ ] **Step 1: Write both scenario files** exactly as specified (they fail first).
- [ ] **Step 2: Run red** — `cd switchboard && uv run pytest tests/e2e/test_m4b_stack_review.py tests/e2e/test_m4b_cross_stack.py -q` → FAIL; fix what they expose in the owning modules (fenced `# M4b Task 17 fix`).
- [ ] **Step 3: Generate the artifacts** — `SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest tests/e2e/test_m4b_stack_review.py tests/e2e/test_m4b_cross_stack.py -q`.
- [ ] **Step 4: Prove them stable** — run the two files twice without the variable → PASS both times.
- [ ] **Step 5: Commit** — `test(switchboard): M4b E2E stack review and cross-stack findings with artifacts` (with the trailer).

---

### Task 18: E2E wrong order, stale head and rerun (scenarios 2, 3, 4)

**Files:**
- Create: `switchboard/tests/e2e/test_m4b_wrong_order.py`, `test_m4b_stale_head.py`, `test_m4b_rerun.py` and their `artifacts/m4b_*.e2e.json`

Scenario 2 - **wrong order and dependency errors** (`m4b_wrong_order`, spec §2.2, §3.3, §4.2). Each refusal is recorded in the artifact as `{case, status, kind, reason (aliased), fix, suggested_order}` and each asserts `w.row_counts()` unchanged:
- `[12, 11, 13]` → 422 `wrong_order`, `suggested_order [11, 12, 13]`; resubmitting in that order → 201.
- The scripted brain, on a user message "review this stack: <#12> <#11> <#13>", calls `create_stack_review`, gets the tool error with the suggestion and replies with it (the reply is in the artifact); the operator answers "yes" and the brain retries with the suggested order → started.
- Three PRs all on `main` → `not_a_stack`; `set_state(11, "MERGED")` → `not_open`; a URL of `octo/other` mixed in → `mixed_repos`; only `octo/other` URLs → `not_registered`; `#11` twice → `duplicate`; nine URLs → `too_many`; `https://github.com/octo/app/issues/11` → `bad_url`.
- `amend(11)` without restacking → `not_restacked` naming #12.
- `add_fork_pr(14, base="stack-b")` as the top → accepted (scenario stops after the snapshot: `cancel` through `POST /api/tasks/{id}/close`); the fork PR in the middle → `fork_below_top`.
- `create_stack_review(start=true)` through `w.brain.call_in_wake("run_idle", ...)` → a draft only, then `POST /start` starts it.

Scenario 3 - **stale head** (`m4b_stale_head`, B4, spec §8.1): run scenario 1's flow to completion (`current`); `push_to(12, …)`; `GET` within 60 s of the finish check → still `current` and the gh call count unchanged; advance the clock 61 s → `GET` → `stale`, `changes == [{"pr": 12, "field": "head", "was": <old>, "now": <new>}]`; the export starts with "> **Stale:** PR #12 head"; no new Telegram message; `POST /check` within 10 s → no gh call. Stickiness (U13): on a fresh completed review, `set_base(13, "main")` → after the cache window `stale` with a `base` change; `set_base(13, "stack-b")` (back) → after the next window still `stale`, the change list unchanged. Variant B: `push_to(13, …)` after `review_pr` 2 succeeds and before the combined run → completion notice is the stale variant naming #13, `freshness == "stale"`. Variant C: the fake gh `fail.view = "error"` at finish → `unknown`, notice is the "ready" text (findings exist) and the page says "could not check".

Scenario 4 - **rerun** (`m4b_rerun`, B4, spec §8.2): after scenario 3's stale state, `POST /rerun` → 200 with `snapshot.seq == 2`, new `task_id`, `workflow_id`, PR #12's new head, fresh checkouts `<task2>.pr11`…; `history` lists seq 1 (`stale`, its finding count) and seq 2; seq 1's `superseded_by` is seq 2's id; `GET ?snapshot=<seq 1>` still returns its findings; a second `POST /rerun` while seq 2 is running → 409 `running`; the rerun completes (agents approve) → `current`; `amend(11)` then `POST /rerun` → 422 `not_restacked` and no seq 3; the refs of both snapshots exist in the daemon's repo (`refs/switchboard/stack/<ss1>/…`, `…/<ss2>/…`) and nothing was deleted.

Steps 1-5 as in Task 17 (commit message `test(switchboard): M4b E2E dependency errors, staleness and reruns with artifacts`).

---

### Task 19: E2E gate, restart and capacity (scenario 6)

**Files:**
- Create: `switchboard/tests/e2e/test_m4b_recovery.py` and `artifacts/m4b_recovery.e2e.json`

Scenario 6 - **gate, restart and capacity** (`m4b_recovery`, spec §5.2, §12, B6):
- A stack whose #13 adds `.claude/settings.json` (with a `hooks` block) → `POST` 201 with `snapshot.agent_config_paths == [".claude/settings.json"]`; the first step is `stack_gate`; `w.fake("claude").started == []`; Telegram has the gate question (first line in the artifact) with Allow / Cancel buttons; `GET /api/inbox` lists it under questions.
- `allow` via Telegram callback → `review_pr` 1 starts.
- Restart during the #12 run (`World.restart()` while the run is `running`) → the run is resumed with the restart prompt, the step stays `running`, the agent then writes the verdict and finishes → accepted once.
- Restart between #13's `turn_finished` and the output read (the listener patched off for one turn) → on start, recovery reads the verdict; exactly one output row and one set of findings for that step.
- Before the combined run, set the only Claude account cooling (weekly, until T+3 h) → `review_combined` is `waiting_capacity`, the review page's `waiting_reason` names the account and reset time, no Codex run starts even though `codex-a` is free, no Telegram message; advance the clock past the reset and tick → it runs on `claude-a`; completion as usual.
- Restart after the finish transaction but before `close_task` (raise once in a patched `RunManager.close_task`) → on start `StackKind.recover` closes the task and sends the notice exactly once.
- A second world: `cancel` on the gate → workflow `cancelled`, task `cancelled`, no run ever started, the page shows the snapshot with "cancelled".

Steps 1-5 as in Task 17 (commit message `test(switchboard): M4b E2E agent-config gate, restart recovery and capacity with artifacts`).

---

### Task 20: Browser flow: request → results → export → stale → rerun

**Files:**
- Create: `switchboard/tests/e2e/m4b_server.py` (the real daemon for Playwright on a `StackWorld`, like `m4_server.py`)
- Create: `switchboard/web-ui/e2e/m4b.spec.ts`, `switchboard/web-ui/playwright.m4b.config.ts`
- Modify: `switchboard/web-ui/package.json` (one script: `"e2e:m4b": "npm run build && playwright test -c playwright.m4b.config.ts"`)
- Create (generated, committed): `switchboard/tests/e2e/artifacts/m4b_browser.e2e.json`; screenshots `m4b-request.png`, `m4b-results.png`, `m4b-stale.png` and the trace go to `web-ui/test-results/m4b/` (git-ignored) and are listed in the execution record

**Interfaces:**
- Consumes: Task 15's `StackWorld`, Task 16's pages, the `m4_server.py` pattern for test controls.
- Produces (test controls, test server only): `GET /_test/health`; `POST /_test/agent/verdict {packets?}` and `/finish` acting on the open review step's run through `StackAgents`; `POST /_test/push {number}` (moves a PR head); `POST /_test/clock {seconds}`; `POST /_test/finish {steps}` → `{match, rendered}` writing `m4b_browser.e2e.json`.

The flow (`m4b.spec.ts`; `devices["Pixel 7"]` for steps 1-4, desktop for 5-7):
1. Open `/app/tasks/new`, choose "Review stack", paste the three URLs in the order #12, #11, #13, tap Review → the alert shows the reason and "Use #11, #12, #13"; tap it; the preview reads `#11 → #12 → #13`. Screenshot `m4b-request.png`.
2. Tap Review → the stack review page; PR #11 "reviewing".
3. `/_test/agent/verdict` + `/finish` three times (one finding on #12), then once more for the combined review → the cards fill live; "Changes suggested: 1 important" on #12; "No blocking findings" on the others. No horizontal scroll (`document.documentElement.scrollWidth <= innerWidth`). Screenshot `m4b-results.png`.
4. Tap Export → the sheet's text starts with "## Switchboard stack review: octo/app #11 → #12 → #13"; Copy.
5. `/_test/push {number: 12}`, `/_test/clock {seconds: 61}`, tap Check now → the badge reads "stale: #12 changed" and the banner appears. Screenshot `m4b-stale.png`.
6. Tap Rerun, confirm → the page shows snapshot 2 running and History lists snapshot 1 (stale).
7. `POST /_test/finish` with the visible texts per step → `match: true`.

Failure modes the flow exposes (module docstring of `m4b_server.py`): the order suggestion not reachable on a phone; the page not updating live; raw HTML from a finding executing; the export sheet missing the stale block; Check now hammering GitHub; Rerun not superseding.

- [ ] **Step 1: Write the spec and server**; run `npm run e2e:m4b` red.
- [ ] **Step 2: Fix** what it exposes (fenced `// M4b Task 20 fix`).
- [ ] **Step 3: Generate and prove stable** — `SWITCHBOARD_UPDATE_ARTIFACTS=1 npm run e2e:m4b`, then twice without it.
- [ ] **Step 4: Commit** — `test(switchboard): M4b browser flow for stack reviews with artifact` (with the trailer).

---

### Task 21: Docs, config example, roadmap and execution record

**Files:**
- Modify: `switchboard/README.md` (a "Stack reviews" section: what to paste, bottom first, what Switchboard checks, the refusals and their fixes, what the reviewer sees, the results page, Telegram (one message), export, staleness and reruns, read-only guarantee, the CLI)
- Modify: `switchboard/config.example/switchboard.yaml` (a commented `stack_review:` block with every key and one line each)
- Modify: `docs/superpowers/specs/2026-10-01-switchboard-roadmap.md` (M4b "As built": one paragraph per area and the unattended decisions U1-U23 by number with any that changed during implementation)
- Modify: `docs/superpowers/plans/README.md` (the execution record link)
- Create: `docs/superpowers/plans/2026-10-04-switchboard-m4b-stack-review-execution.md`
- Create: `switchboard/tests/test_docs_m4b.py`
- Create: `switchboard/tests/live/test_m4b_live.py` (opt-in `-m live`)

Docs guards (the failing tests):

```python
# switchboard/tests/test_docs_m4b.py
from pathlib import Path

from switchboard.config import StackReviewSettings

ROOT = Path(__file__).resolve().parents[1]


def test_config_example_documents_every_stack_review_key():
    text = (ROOT / "config.example" / "switchboard.yaml").read_text()
    assert "stack_review:" in text
    for key in StackReviewSettings.model_fields:
        assert key in text, key


def test_readme_explains_stack_reviews():
    text = (ROOT / "README.md").read_text()
    for needle in ("Stack reviews", "bottom first", "not_restacked", "wrong_order",
                   "read-only", "export", "stale", "Rerun", "switchboard stack-review add"):
        assert needle in text, needle
```

The live checklist (`tests/live/test_m4b_live.py`, opt-in; results recorded in the execution record with real output, never invented): (a) `gh pr view <n> --repo <scratch> --json <PR_FIELDS>` on gh 2.74.2 against a scratch repo with a real three-PR stack: every field present with the expected type, `isCrossRepository` false for same-repo PRs; (b) `fetch_stack` with the daemon's credential helper writes only `refs/switchboard/stack/…` (compare `for-each-ref` before and after); (c) a fork PR's `refs/pull/<n>/head` fetches through the base repo; (d) a `.pr<n>` review checkout on the host: `git status` as `sbworker` (Claude) and `sbcodex` (Codex) succeeds with the read-only env (`safe.directory`), and the reviewer cannot write outside `.switchboard/`; (e) one real Stack Reviewer run on a tiny stack produces an accepted `stack_verdict` (record the model and the follow-up count).

Execution record (same shape as the M3c/M4 records): branch and commits per wave, method (parallel subagents per wave, merge order), the M4 name adaptations (where the merged M4 code differs from the M4 plan), what was built per task, deviations and why, review findings and the fix wave, the live checklist results, open items (parallel per-PR steps, reviewing out-of-date stacks with a warning, per-finding freshness, GitHub Enterprise), and the post-implementation cleanup proposal (the operator's standing rule: propose what to delete, delete only after approval).

- [ ] **Step 1: Write the failing docs guards**; run `cd switchboard && uv run pytest tests/test_docs_m4b.py -q` → FAIL.
- [ ] **Step 2: Write the docs** (command-first, short, like the existing README).
- [ ] **Step 3: Final verification** (from `switchboard/`): `uv run pytest -q && uv run ruff check . && uv run ruff format --check .`; `cd web-ui && npm test && npm run build && npm run e2e && npm run e2e:m4 && npm run e2e:m4b`; `cd .. && uv run switchboard openapi --out /tmp/m4b-openapi.json && diff /tmp/m4b-openapi.json web-ui/openapi.json` (no output); `SWITCHBOARD_UPDATE_ARTIFACTS= uv run pytest tests/e2e -q` twice (every `m4_*` and `m4b_*` artifact stable); `grep -rn "push_sha\|create_pr" src/switchboard/workflow/stack` (no output).
- [ ] **Step 4: Commit**

```bash
git add switchboard/README.md switchboard/config.example switchboard/tests/test_docs_m4b.py switchboard/tests/live/test_m4b_live.py docs/superpowers/specs/2026-10-01-switchboard-roadmap.md docs/superpowers/plans/README.md docs/superpowers/plans/2026-10-04-switchboard-m4b-stack-review-execution.md
git commit -m "docs(switchboard): M4b stack review docs, config example, roadmap and execution record

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

## Spec points found inexact against the plan's base, and how this plan resolves them

1. **M4 is not implemented.** Every M4 interface here is the M4 plan's name. Task 1 and Task 2 are the only tasks that edit M4 internals, in small fenced blocks; each says what to do if the merged M4 differs (follow the code, keep the intent, record it).
2. **`admit_tx` always inserts a `plan` step and `create_workflow_tx` always writes `deliver`** (M4 Task 2). Task 1 adds keyword arguments with the old defaults instead of a parallel stack-only admission, so M5 sees one admission path.
3. **M4's engine has one recipe.** Rather than branching inside `decide` and `AgentSteps` on the workflow kind, Task 2 adds a lazily resolved kind table (the pattern M4 already uses for `STEP_RUNNERS`), so the stack code lives in its own package and a daemon without it waits with a reason.
4. **M4's failure questions offer `manual`.** For a stack review there is nothing to take over; Task 2 filters actions per kind in `fail_step` (one place) instead of editing every M4 call site.
5. **M4's `recover` only advances `active` workflows.** A stack review that completed but crashed before closing its task would stay open forever; Task 2 adds a per-kind `recover` hook and Task 10's `StackKind.recover` closes and notifies.
6. **The migration number depends on M4L.** M4L is planned in parallel and may add a migration; Task 1 takes the next free number on its base branch (spec U23).
7. **The M3b `review_stack` task mode already exists** and creates a manual task on a fresh branch. It is kept for API compatibility (U4); the dashboard and the orchestrator move to the new flow (Tasks 13, 16).
8. **`gh pr view` field names are unverified live** (as for M4). Parsing is strict and fails closed; the live checklist (a) runs before the first real review.
9. **Telegram and the brief's "review ready + link" only.** Blocking questions (the gate, step failures) also need the operator; Task 10 sends them as M4 does (U11).

## Decisions made in this plan (not fixed by the spec)

- **Stack types and row dataclasses live in one module** (`stack/types.py`, Task 1) so the wave-1 tasks (export, records, verdicts) can run in parallel without importing each other.
- **The recipe is computed from each step's own input** (`position`, `count`), so `StackKind.decide` stays pure without loading the snapshot (Task 6, Task 10).
- **The combined reviewer may also report a single-PR finding** (`scope: "pr"`) it found; per-PR reviewers may not report other PRs except in notes (Task 6).
- **Line numbers are checked against the file at the packet's SHA** (a 2 MB read cap; larger or binary files are not line-checked). M4's verdict check does not do this; stack reviews need it because a per-PR reviewer can easily cite the top-of-stack line numbers (Task 5, Task 6).
- **A commit is required for every `pr` packet that names a file** and must be in that PR's range; for `stack` packets it is optional (Task 6).
- **Freshness: cache 60 s on read, 10 s minimum between "Check now"s, no check while a review runs** (Tasks 1, 10, 12).
- **Notes are stored as findings with `kind = "note"`** (one table, one export path) (Task 9).
- **Checkout names**: `<task>.pr<number>` and `<task>.stack`, with a `-k` suffix only when the path exists without a live row (Task 10).
- **The CLI creates drafts and exports; it never contacts GitHub** (Task 14, U17).
- **The orchestrator's `create_stack_review` takes persona names**, like `create_task`; the API takes ids (Tasks 12, 13).
- **The fake gh refuses `pr create` in M4b worlds** (`read_only`), so a regression that reaches publication fails loudly in every M4b scenario (Tasks 4, 15).
- **Export is capped at 60 000 characters**, under GitHub's 65 536-character comment limit (Task 8).

## Self-review

**Spec coverage.** §1 model and the M4 seam → T1, T2, T10; §2 intake (validation, surfaces) → T3, T11, T12, T13, T14, T16; §3 snapshot, order verification, suggestion, races → T4, T5, T11; §4 diff boundaries and out-of-date stacks → T5; §5 workspaces and the agent-config gate → T10 (checkouts, gate), T11 (first step); §6 review runs, persona default, prompts, output failures → T6, T7, T10, T11; §7 output contract, rules, storage → T6, T9, T10; §8 staleness and reruns → T10 (freshness, finish), T11 (rerun), T12 (refresh on read, check); §9 read-only guarantees → T2 (publication guard), T4 (allowlists, AST guard, fake gh), every E2E artifact; §10 results UX (dashboard, Telegram, export, orchestrator) → T8, T10 (notice), T12, T13, T16; §11 data model → T1, T9; §12 recovery → T2, T10, T19; §13 security → Global Constraints and the tasks above; §14 E2E scenarios 1-6 → T17 (1, 5), T18 (2, 3, 4), T19 (6); browser flow → T20; live checklist → T21; §15 M5 interfaces → T2 (kinds), T6 (`next_step`), T10 (`decide`); U1-U23 → the tasks named in the spec table. No gap found.

**Placeholder scan.** No "TBD"/"TODO". Load-bearing code is written out: the migration, settings and types; the kind seam and every engine edit; URL parsing and repo matching; the read-only GitHub module with its allowlists and the AST guard; order verification, the suggestion and the measurement; the schema, bindings, step inputs and the verdict checks; the prompt template; the export; `StackKind`, `StackSteps`, freshness; intake, start and rerun; the API models and route table; scenario 1 in full. Tasks 9, 12-14, 16 and 18-19 give exact signatures and behaviours with assertions listed as failure modes rather than full code, because they are straightforward row mapping, routing or UI over the code above; each listed fact is one assertion. The `...` in Task 1's test is a named list of four literal inserts.

**Type consistency** (checked across tasks): `PrMeta`/`SnapshotPr`/`TakenSnapshot` (T1) are what T4 returns, T5 measures and T11 stores; `SnapshotFacts.from_taken`/`from_rows` (T6) feed `binding_for`, `pr_step_input`, `combined_step_input` (T6) used by T10 and T11, and `check_stack_verdict` (T6) used by T10 with `RepoGitFacts` (T5) as its `GitFacts`; `pull_ref`/`base_ref_name` (T4) are the keys `measure_stack` (T5) reads; `StackRefused.to_detail()` (T1) is the API's 422 body (T12) and the tool error (T13); step input keys `snapshot_id`, `position`, `count`, `pr_number`, `binding` (T6) are what `StackKind.decide`/`next_step` (T10), `StackSteps.workspace_for`/`launch_for` (T10) and the harness's `stack_verdict` (T15) read; `StackView` (T1) is built by `load_stack_view` (T9) and consumed by `render_markdown` (T8) and `review_out` (T12); `WorkflowKind` (T2) is implemented by `StackKind` (T10) with `steps`, `allowed_actions`, `decide`, `persona_key`, `raise_gate`, `finish`, `recover`; `pr_review_prompt(..., max_body=)` (T7) matches its call in T10.

**Review Focus coverage.** (1) writes to GitHub → T2, T4, T15, every scenario's artifact; (2) wrong orders → T3, T5, T11, T18; (3) attribution → T6, T10, T17; (4) staleness → T9, T10, T12, T18; (5) untrusted content → T7, T8, T10 (gate), T16, T17, T19; (6) M4 regressions → T1, T2 (M4 suite and `m4_*` artifacts at every wave gate).

**Known risks, stated rather than hidden.**
- **M4 and M4L are not merged yet.** This plan names M4's planned interfaces; the first wave will find renames. They are adapted in fenced blocks and listed in the execution record. If M4's engine shape changed substantially (for example no lazily resolved runner table), Task 2 adapts the seam, not the stack package.
- **gh JSON shapes are unverified live**; strict parsing fails closed, and the live checklist runs before the first real review.
- **GitHub's `refs/pull/<n>/head` can lag a push by seconds**; the race and lag checks retry once and then ask the operator to try again.
- **Sequential reviews make an 8-PR stack take nine runs.** Acceptable for M4b; parallel steps are an M5 candidate.
- **Refusing out-of-date stacks** can be strict for someone else's stack; the message names the fix, and a warning mode is listed as an open item.
