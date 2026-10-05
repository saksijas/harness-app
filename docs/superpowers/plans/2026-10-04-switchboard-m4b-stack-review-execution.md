# Switchboard M4b: execution record

Companion to the [M4b stack review design](../specs/2026-10-04-switchboard-m4b-stack-review-design.md),
the [M4b plan](2026-10-04-switchboard-m4b-stack-review.md), the
[roadmap](../specs/2026-10-01-switchboard-roadmap.md) ("As built (M4b)"), the
[M4 execution record](2026-10-04-switchboard-m4-delivery-execution.md) and the
[M4L execution record](2026-10-04-switchboard-m4l-linear-intake-execution.md). The plan
says what was intended; this record says what was built, where it deviates and why, what
was found, and what is still open. Where the plan and the code differ, the code is what
is described here. Keep it up to date when M4b code changes.

> **Placeholders.** The final review (security and product) and its fix round were not
> known when this record was written (Task 21, at `22b3843`). "Final review and fix
> round" is a placeholder the controller fills in; the open items marked "open; final
> fix round" are updated there.

## Method

- **Branches.** The spec and plan were written on `switchboard-m4b-plan` (`d294c10`, off
  the M4 plan branch) and brought onto the build branch as `a510d87`. The build branch
  `switchboard-m4b` is `630452e` (M4L's waves 0-2 plus its wave-1 security fixes and
  fixture fix) plus `a510d87`. Every task ran in its own git worktree and branch
  (`m4b-t<N>`) and was merged by the controller with `--no-ff`. This record and the docs
  were written on `m4b-t21` off `22b3843` (every code task merged), after merging
  `switchboard-m4l` once more (`afed5ec`, bringing M4L Task 16's docs `f13557a`; the
  plans README conflict resolved by hand) so the shared docs files are edited after
  M4L's.
- **Built in parallel with M4L.** M4b started while M4L's waves 3-5 (app wiring, API,
  dashboard, E2E, docs) were still running. M4b's waves 0-1 touch no file M4L was still
  editing; M4L's state through its Task 15 (`b2f0bcb`) was merged into M4b at
  `ca7b881` right after M4b's wave 1, and M4b's waves 3+ (which share `app.py`,
  `web/api.py`, `web/models.py`, the orchestrator, `web-ui/src/**` and the E2E harness
  with M4L) started after that.
- **Unattended.** The operator authorised the unattended run on 2026-10-04 ("finish M4
  → M4L → M4b as stacked PRs, then start M5; I merge in the morning") and was asleep.
  Every open decision was made by the controller or the agent as the simplest safe call
  and recorded here (the spec's U1-U23 were already unattended decisions). The plan
  predates M4's final fix wave and M4L, so before wave 1 the controller ran a drift
  audit of the plan against the merged code (`m4b-drift.md` in the session scratchpad)
  and gave its binding rulings S1-S7 and the design rulings (below) to every agent.
- **Process rules** (a controller briefing, `m4b-briefing.md`, given to every agent):
  failure modes first, tests before code, E2E as the primary mechanism; never delete
  anything (unused code marked UNUSED); never weaken an assertion (a deliberate change
  is listed below); `/usr/bin/git` and the node path to vitest (a shell hook rewrites
  `git` and `vitest`); fenced `# M4b Task <n>` blocks in shared files; migration 6; no
  live Claude, Codex, gh, GitHub or Linear; M4's wake rules for every orchestrator tool;
  the M3 security rulings must not regress; M4b is read-only toward GitHub.
- **Parallel waves** from the plan's dependency graph. Merge times
  (`git log --format='%ci %s' a510d87..22b3843 | grep Merge`, all 2026-10-05, -0400):

  | wave | tasks | merged |
  | --- | --- | --- |
  | 0 | T1 | `6d1e309` 10:13:26 |
  | 1 | T2 (first), T3, T4, T5, T6, T7, T8, T9 | T2 `7575766` 10:33:23; T3 `d0669ed`, T4 `c0bf8af`, T5 `da67ab5`, T6 `3b08f08`, T7 `04ffcac`, T8 `b4c4f79`, T9 `d0e739e` 10:33:24 |
  | M4L | `switchboard-m4l` at `b2f0bcb` (M4L through Task 15) | `ca7b881` 10:33:29 |
  | 2 | T10, T11 | T10 `0a62385` 10:55:11, T11 `427eaad` 10:55:11 |
  | 3 | T12, T15, T14, T13 | T12 `16c208e` 11:10:44, T15 `ab8f497` 11:10:45, T14 `90ab6c1` 11:14:52, controller fix `abbfecd` 11:16:03, T13 `35d65ce` 11:29:15 |
  | 4 | T16, T17, T19, T18 | T16 `442ea8e` 11:23:37, T17 `d6627ea` 11:38:29, T19 `8111449` 11:40:58, T18 `22b3843` 11:45:00 |
  | 5 | T20, T21 | T20 `8cd7d22` 11:32:32; T21 this branch, `m4b-t21` |

  Wave 1's agents ran only their own and the touched tests plus the E2E suite (machine
  load); the controller ran the full suite once at the wave gate. Every wave-1 task was
  held until Task 2 (the engine seam) was ready, then the eight merged in plan order
  (T2 first) within one second. Task 15 was merged together with Task 12 (it was built
  without the HTTP API, which was not on its branch). Task 16 merged while Task 13 was
  still running (no shared file). Task 20 started as soon as Task 16 merged and merged
  before the wave-4 E2E tasks (its browser flow does not depend on them). The three
  wave-4 E2E tasks each appended a fenced block to `tests/e2e/m4b_harness.py`; T19's
  and T18's merges rebuilt that file as HEAD plus their block.
- **Reviews.** No per-task or per-wave review was run in M4b: the controller checked
  each task's report, diff and tests before merging, and the final review (two
  read-only reviewers over the whole branch; see "Final review and fix round") covers
  every task. The drift audit's rulings took the place of a plan review.
- **Live tests: none run.** No real GitHub, `gh` or provider quota (see "Live
  checklist").

## What shipped

Commits (`git log --oneline --no-merges a510d87..22b3843 ^switchboard-m4l`). "Merged" is
the merge commit on `switchboard-m4b`. Each task is one commit; no task had a fix
commit.

| task | commit (merged) | scope | review verdict | fix commits |
| --- | --- | --- | --- | --- |
| 1 | `dd55ed7` (`6d1e309`) | migration 6 (`stack_reviews`, `stack_snapshots`, `stack_snapshot_prs`, `stack_findings`), `StackReviewSettings` / `Settings.stack_review`, `WORKFLOW_KINDS` + `review_stack`, records constants (`completed`, `stack_gate`, `review_pr`, `review_combined`, `GATE_KINDS`, `REVIEW_KINDS`), `create_workflow_tx(kind=)`, `admit_tx(first_step=, first_input=)`, `workflow/stack/types.py`, the `core_db`/`make_task` fixtures | no separate review; final review | |
| 2 | `4a77de5` (`7575766`) | `workflow/kinds.py` and the engine seam (decide, routing through `_start_agent_step`, action filter in `failure_body`, `_step_persona`, `waiting_reason`, spawned kind recovery); publication, `start_delivery` and `start_run` guards; the `stack_config` gate in `questions.validate`; S4 in `runs._routine_allowed` and `AgentSteps.routine` | no separate review; final review | |
| 3 | `3842dba` (`d0669ed`) | `workflow/stack/urls.py`: strict PR URL parsing, list rules, repo matching (`repo_for`, async `find_repo`) | no separate review; final review | |
| 4 | `1e4ff85` (`c0bf8af`) | `workflow/stack/github_read.py`: the `gh` allowlist, strict `parse_meta`, the snapshot fetch (S1), refspec checks, the AST guard; the fake gh's stack view and forbidden-command log | no separate review; final review | |
| 5 | `2ad6e92` (`da67ab5`) | `workflow/stack/snapshot.py`: order verification, suggested order, diff bases, digest, measurement with M4's pinned readers, `verify_objects` and `refuse_shallow` (S2); `RepoGitFacts`; `tests/stack_fixtures.py` | no separate review; final review | |
| 6 | `d93049a` (`3b08f08`) | `switchboard.stack_verdict/1` in `schemas.py` and `stack-verdict-1.json`; `workflow/stack/verdicts.py` (bindings, step inputs, `next_step`, `check_stack_verdict`) | no separate review; final review | |
| 7 | `f5e7107` (`04ffcac`) | `workflow/stack/prompts.py` and the templates `stackpr-v1`, `stackcombined-v1` (S3) | no separate review; final review | |
| 8 | `31f77bd` (`b4c4f79`) | `workflow/stack/export.py`: Markdown export (S5), URL builders, `tests/golden/stack_export.md` | no separate review; final review | |
| 9 | `f0db88d` (`d0e739e`) | `workflow/stack/records.py`, `workflow/stack/transitions.py`: readers, `load_stack_view`, CAS transitions, sticky stale | no separate review; final review | |
| 10 | `fad9a48` (`0a62385`) | `workflow/stack/kind.py` (`StackKind`: decide, gate, finish, recovery, the notice), `steps.py` (checkouts, S7 launch check, combined files, verdict acceptance), `freshness.py`; the stack branch in `channels/render.py`; the `stack_world` fixture | no separate review; final review | |
| 11 | `943bcb9` (`427eaad`) | `workflow/stack/intake.py`: admission, the synchronous snapshot, create / start / rerun, `create_draft`, the per-message guard, `StackSource` registered in `app.py` | no separate review; final review | |
| 12 | `42fd6ad` (`16c208e`) | `web/stack_api.py`, `web/stack_models.py`: the `/api/stack-reviews*` routes, `InboxOut.stack_reviews`, `TaskDetailOut.stack_review_id`; OpenAPI and `schema.d.ts` regenerated | no separate review; final review | |
| 15 | `d9d98c5` (`ab8f497`) | `tests/e2e/m4b_harness.py` (`StackWorld`, `StackRemote`, `StackAgents`) and the smoke artifact | no separate review; final review | |
| 14 | `6ad7cf6` (`90ab6c1`) | `stack_cli.py`: `switchboard stack-review add\|list\|export` | no separate review; final review | |
| controller | `abbfecd` | `tests/conftest.py`: an autouse fixture restoring `workflow.intake.SOURCES` after each test (order-dependent `test_intake` failures; the same block was sent to M4L's fix round as item 24) | | |
| 16 | `6c23b2b` (`442ea8e`) | dashboard: New task's Review stack request, the stack review page, inbox *Ready to inspect*, the task link, the `stack_config` card in `QuestionCard` (S6) | no separate review; two backend gaps noted (open items) | |
| 13 | `0ebea93` (`35d65ce`) | orchestrator: `create_stack_review`, `rerun_stack_review`, the prompt's stack rule, the status snapshot's `stack_reviews`; deliveries in the snapshot limited to `deliver` | no separate review; final review | |
| 20 | `10663dd` (`8cd7d22`) | browser flow `web-ui/e2e/m4b.spec.ts`, `tests/e2e/m4b_server.py`, `playwright.m4b.config.ts`, `npm run e2e:m4b`, `m4b_browser.e2e.json` | no separate review; no production bug; one cosmetic finding (open items) | |
| 17 | `73458ba` (`d6627ea`) | E2E scenarios 1 (`m4b_stack_review`) and 5 (`m4b_cross_stack`) | no separate review; no production bug | |
| 19 | `9257a10` (`8111449`) | E2E scenario 6 (`m4b_recovery`) | no separate review; no production bug | |
| 18 | `4c6f3af` (`22b3843`) | E2E scenarios 2 (`m4b_wrong_order`), 3 (`m4b_stale_head`), 4 (`m4b_rerun`) | no separate review; no production bug; the fake gh `headRefOid` gap | |
| 21 | this branch (`m4b-t21`) | README "Stack review (M4b)", deploy README (item 18, the M4b live checklist, Upgrading to M4b), the `stack_review:` example, roadmap "As built (M4b)", plans index, this record, `tests/test_docs_m4b.py` | final review: security *ready with fixes* (1 Critical), product *ready with fixes* | `m4b-final-fixes` (`681cb91`..`c431eef`) |

Test counts along the way (`uv run pytest -q` from `switchboard/`): each wave-1 task's
own count (T2 29 new tests plus 476 targeted, T3 92, T4 96, T5 32, T6 129, T8 32); **at
the wave-1 gate (`ca7b881`) 4005 passed, 8 failed**, the 8 being path-dependent artifact
drift from M4L's neutraliser (see "Production bugs"), not an M4b regression; T11 43; the
stack tests 569 passed at `427eaad`; T13 277 orchestrator tests passed; **M4b E2E 13
passed at `22b3843`**. **Final counts at `c63c80e`:** full suite 4261 passed, 17 skipped, 9 deselected (12m46s); `ruff check .` clean; E2E 65 passed, stable on two runs; web-ui vitest 284 passed, build ok, `e2e` 1, `e2e:m4` 2, `e2e:m4l` 1, `e2e:m4b` 1.

## Rulings

### Drift rulings S1-S7 (controller, binding, before wave 1)

The drift audit listed every place where the plan's view of M4 (and of M4L's changes)
differed from the merged code; names and line numbers were adapted by each task ("the
code wins"). These changed behaviour or an interface:

1. **S1, the fetch (Task 4).** The snapshot fetch goes through `gitops._remote(await
   engine.remote_auth(), …)` and reads refs back with `gitops._read`; never
   `run_git_authed` with the plain auth. The plan's direct call would have dropped
   three M4 security rulings (the daemon's own `remote.gitconfig`, M7's remote-config
   checks, the pinned env) and, in the E2E, hit the HOME decoy.
2. **S2, measuring untrusted commits (Task 5).** Every read of PR commits uses M4's
   pinned readers (read-only env, bounded timeout), `verify_objects` runs on each
   fetched range (a planted loose object under a GitHub commit's id is refused as
   `bad_objects`), `refuse_shallow` runs first (`shallow_repo`), and agent-config
   detection reuses M4's `agent_config_paths` plus `symlinks_into_agent_config`.
3. **S3, prompts (Task 7).** Every PR-author value (titles, descriptions, authors,
   branch names, commit subjects, file paths, diffs) goes inside a data fence; template
   slots carry only Switchboard-made values. The templates were renamed to pass M4's
   name check (`stackpr-v1`, `stackcombined-v1`).
4. **S4, no `ask_orchestrator` for review steps (Task 2).** `runs._routine_allowed` and
   `AgentSteps.routine` checked `kind == "review"` only; both now use `REVIEW_KINDS`, so
   `review_pr` and `review_combined` never get the tool (`routine=True` is refused by
   the composers).
5. **S5, an inert export (Task 8).** `neutralise` does not escape `[ ] ( ) ! *`; the
   export uses `body._line` for single-line values (plus a zero-width break for raw
   URLs, `www.` and bare SHAs), `body._code` for paths, branches and SHAs, and
   `body._fenced` for multi-line text, so links, images and backticks stay inert; only
   Switchboard-built `https://github.com/<slug>/pull/<n>` links are live.
6. **S6, plain text in the dashboard (Task 16).** Findings and summaries never go
   through the `Markdown` component (it turns any `[t](https://…)` into an anchor);
   links come only from API URL fields, `https://github.com/` only.
7. **S7, the gate re-checked at launch (Task 10).** A `review_pr` or `review_combined`
   step refuses to start when the snapshot has agent-config paths and this workflow's
   `stack_gate` has no answered `allow` (as M4 re-checks its gate at review launch), so
   a retried or hand-inserted step cannot skip the gate.

### Design rulings (controller)

- **Task 2.** Agent starts go through M4's `_start_agent_step` (with the kind's steps
  object), so busy workspaces wait and runtime errors become failure questions; the
  "take over manually" action is filtered in `failure_body` (which covers `fail_step`,
  `AgentSteps.reject` and `_raise_failure`); the persona slot is patched in
  `_step_persona` (not `queued_runtime`), so capacity waits do not flip every pump;
  `waiting_reason` goes through the kind; `decide` receives `TaskClosed`; the kind
  recovery hook is spawned; `intake.start_delivery` and the orchestrator's `start_run`
  refuse a stack draft with a clear reason (it was a 500 from `fetch_target`).
- **Task 10.** Notices are recorded `core_to_user` message rows in the finish
  transaction, posted by id (M4L's D1), so a restart re-sends them through
  `resend_undelivered`; `stack_snapshots.notified_at` is UNUSED. Task 10 adds the
  stack-gate rendering to `channels/render.py` (fenced), so Telegram shows the gate with
  buttons and failures read "Stack review stopped (…)". `launch_for` accepts
  `checklist=` and `delta=`; `read()` calls `_after_release`.
- **Task 13.** A per-message duplicate guard as M4 and M4L have (`stack.created` /
  `workflow.admitted` carry the message id, checked under the per-message lock and again
  in the transaction).
- **Ordering.** T12 after M4L T11, T13 after M4L T10, T16 after M4L T12, T20 after M4L
  T15, T21 after M4L T16. All held (M4L T16 was merged into this branch first).

### Controller fix during execution

- **`abbfecd`, the global source registry.** `workflow.intake.SOURCES` is
  process-global; `app.build()` registers the Linear and stack-review sources and only
  the lifespan shutdown removes them, so a test that built the app without shutting it
  down leaked a source into later tests (order-dependent `test_intake` failures after
  Task 11's `StackSource`). `tests/conftest.py` restores the registry after every test.

## Decisions as built and deviations

The plan's "Decisions made in this plan" hold as built, with these notes per task:

- **Task 1.** Migration 6 (M4 is 4, M4L 5); the final fix round adds the additive migration 7 (`trusted_base_sha`, C1). `StackReviewSettings` sits after M4L's
  `LinearSettings` and its fence, not after `DeliverySettings`. `create_workflow_tx`
  validates `kind` against `deliver` / `review_stack`. The `core_db` and `make_task`
  fixtures were added to `tests/workflow_fixtures.py` as the plan named them.
  `stack_snapshots.notified_at` is UNUSED (Task 10's ruling).
- **Task 2.** As the design ruling above. `KINDS` is resolved once per engine
  (`engine._kinds`); a daemon without the stack package waits with a reason
  (`KindNotBuilt`). Failure actions for a stack review are `retry_step` and `cancel`.
- **Task 3.** `repo_for` runs git (blocking) and is used by the CLI; `find_repo` is its
  async form for intake. Caps: 512 characters per URL, 32 000 per request; a refusal
  echoes at most 200 characters of input, repr-escaped.
- **Task 4.** The fetch passes `--no-recurse-submodules`, writes only under
  `refs/switchboard/stack/<ss>/{pull,base}/`, refuses symrefs before and after, and a
  plain `GitHubAuth` is a `TypeError`. `parse_meta` is strict (40-hex heads, M4's
  branch validator plus git's component rules, canonical URL; title capped at 500,
  author at 100). The fake gh's `read_only` worlds also forbid `pr create`.
- **Task 5.** Two refusal kinds added for S2 (`bad_objects`, `shallow_repo`). Known gap
  (as in M4): the base branch's history below the merge base is not object-verified.
- **Task 6.** Every key of `stack_verdict/1` is required (M4's style); snapshot ids are
  `ss_` plus 12 hex, so Task 9 creates them with `new_id("ss")` and Task 11 stores the
  row under `TakenSnapshot.id`; file paths are plain relative paths.
- **Task 7.** Template names as in S3; `routine=True` raises; bindings are checked
  against the PR or stack they are for.
- **Task 8.** As S5. A cut at 60 000 characters closes any open fence or `<details>`.
  An unknown `pr` renders the header only (the API returns 404 itself).
- **Task 9.** No `mark_notified_tx`. Stale is sticky in SQL. Events carry no untrusted
  text.
- **Task 10.** A completed review's workflow status is `completed` (new, terminal).
  Freshness: `head` and `base` changes make a snapshot stale; a `state` change (merged
  after the review) is recorded but informative (U18); a GitHub error is `unknown`.
  The gate question is an `approval` with gate `stack_config` and actions `allow` /
  `cancel`; on Telegram its buttons use M4's shared labels ("Allow these changes",
  "Cancel delivery"; "Cancel review" since the final fix round), headed "🧭 Stack review of N PRs on owner/repo". The one notice
  reads "Stack review ready: <slug> #a, #b — <counts>. <link>" or the stale variant.
- **Task 11.** Admission reuses M4's cached GitHub login check (`intake._check_github`)
  and checks `gitops.remote_config_problem` before any network call. `Moved` and
  `RefLag` are retried once; the whole snapshot is bounded by
  `snapshot_timeout_seconds`. The first step is `stack_gate` when the snapshot touches
  agent configuration, else the first `review_pr`. The task is mode and workflow
  `review_stack`, titled "Stack review: <slug> #11, #12, #13".
- **Task 12.** A stack task's detail has no delivery read model (`delivery` is set only
  for `deliver` workflows) and carries `stack_review_id` (omitted when none). With no
  engine, the write routes are 409 "stack reviews are not running". One refresh per
  snapshot at a time (a lock), so concurrent readers share one `gh` round.
- **Task 13.** M4's tool model (`@_guarded`, `_user_wake`, `_ok`/`_error`); persona
  names, not ids; a repeat in one message is `ALREADY_CREATED`; refusals are
  "stack review not created (<kind>): …" with the suggested order as PR numbers and an
  instruction to ask the user first. The prompt drops `review_stack` from
  `create_task`'s modes. The snapshot lists stack reviews (active, waiting, or completed
  in the last 24 h) with counts only, and `deliveries` lists only `deliver` workflows
  (it listed every workflow).
- **Task 14** (no notes file entry; from the code and the controller's notes). `add` is
  draft-only and seeds personas as `task add` does; persona names resolve like `task
  add` (any case, active wins); a refusal prints `error:` / `fix:` / `suggested order:`
  and exits 2; a database error exits 2 with the step-5 hint. `export` reads stored rows
  and **appends a freshness line** ("Freshness as last recorded: … (checked …). Exported
  by the CLI, which does not contact GitHub."); it adds `--out FILE`; an unknown `--pr`
  exits 2. Everything printed has control and bidi characters removed. The parser is
  added after `linear_cli` (the drift audit's placement).
- **Task 15.** `StackWorld` edits M4's YAML after `super().__init__` (M4's `World` has
  no config hook; M4L's approach); accounts `claude-a`, `codex-a` (M4's default adds
  `claude-b`); the helper is `gh_call_shapes`, so M4's module function `gh_calls` is not
  shadowed; no HTTP helpers (Task 12 was not on its branch).
- **Task 16.** `QuestionCard` gained the `stack_config` branch (the plan did not list
  the file). The review page polls every 5 s while the workflow runs.
- **Tasks 17-19.** Harness blocks appended (fenced): `request`, `review`, `export_md`,
  `git_head`, `path_exists`, `run_prompts`, `outside_fences`, `export_prose`,
  `inert_problems` (T17); `set_pr_state`, `pr_view_calls`, `restack` and the refusal
  helpers (T18); the restart and capacity helpers (T19). Clock moves use
  `w.clock.advance(timedelta(...))`; a run's persona is read from `persona_json`.
- **Task 20.** Its own server and config (`m4b_server.py`, `playwright.m4b.config.ts`,
  `npm run e2e:m4b`), excluded from `npm run e2e`. A rerun after a push needs a restack
  first (`not_restacked`), by design (U5).
- **Task 21 (this task).** The docs guards are `tests/test_docs_m4b.py`. M4b added no
  doctor check, so `DOCUMENTED_CHECKS` in `tests/test_docs_m3c.py` is unchanged. The
  plan's `tests/live/test_m4b_live.py` was **not** written: no live `gh` or GitHub was
  allowed in this run, so it could not be checked even once; the live checklist is the
  deploy README's "M4b live checklist" (step 11) and an open item. The plan's Step 3
  web-ui, OpenAPI and two-run artifact checks are repeated by the final review.

### The unattended decisions (U1-U23)

U1-U22 hold as built. U23 resolved to migration 6. U11's "sent once" record is the
recorded message row, not `notified_at`. U10 gained S7's launch re-check. U4: the M3b
`review_stack` task mode still makes a manual task through `task add` and `POST
/api/tasks`; the dashboard's Review stack mode and the orchestrator use the new flow.

## Tests changed on purpose

Each by a ruling or a reviewed behaviour change; no assertion was weakened.

- Task 1 (`dd55ed7`): `test_migration_4` (`WORKFLOW_KINDS` gains `review_stack`, M4's
  two kinds still first), `test_migration_5` (M4L's build pinned to versions up to 5 on a
  raw connection, since `connect` now migrates to 6).
- Task 6 (`d93049a`): `test_outputs`' committed-schema list gains `stack-verdict-1.json`.
- Task 13 (`0ebea93`): `test_claude_brain` (15 allowed tools),
  `test_orchestrator_persona_tools` (15 specs), `test_orchestrator_tools` (`TOOL_NAMES`
  gains the two stack tools), `test_orchestrator_linear` (`deliver_linear_issue` is now
  third from the end), `test_orchestrator_delivery` (the routine-wake blocked calls
  include both stack tools).
- Task 16 (`6c23b2b`): `web-ui/e2e/m2b.spec.ts` also checks the stack request at phone
  width (an addition).
- Task 20 (`10663dd`): `playwright.config.ts` ignores `m4b.spec.ts` as it does
  `m4.spec.ts` and `m4l.spec.ts`.
- `abbfecd`: an autouse fixture in `tests/conftest.py` (no assertion changed).
- Fenced additions only (no assertion changed): `tests/fakes/fake_gh.py` (Task 4),
  `tests/workflow_fixtures.py` (Tasks 1 and 10).
- No M4 or M4L E2E artifact changed: `git diff --stat b2f0bcb 22b3843 --
  switchboard/tests/e2e/artifacts switchboard/tests/golden` lists only the eight
  `m4b_*` files and `stack_export.md`, all new.

## E2E artifacts

Every scenario runs on `tests/e2e/m4b_harness.py` (`StackWorld`: M4's `World` with a
three-PR stack on the bare "GitHub" remote, `refs/pull/<n>/head` written by
`update-ref`, the fake gh in `read_only` mode, scripted stack reviewers) and writes a
deterministic artifact compared on every run (`SWITCHBOARD_UPDATE_ARTIFACTS=1`
regenerates). Every one ends with `forbidden_gh_calls == []` and the remote refs
unchanged. sha1 after the final fix round (`shasum`; at `22b3843` in brackets where the
fix round changed it, see "Final fix round" for why):

| scenario | test | artifact | sha1 |
| --- | --- | --- | --- |
| harness smoke (Task 15) | `test_m4b_harness_smoke.py` | `m4b_harness_smoke.e2e.json` | `f561561da93629a412d3c830fc2ab10100b1d155` |
| 1 stack review | `test_m4b_stack_review.py` | `m4b_stack_review.e2e.json` | `0a536a41d0ba6aaf94c1795fc3b8781224e56007` |
| 2 wrong order | `test_m4b_wrong_order.py` | `m4b_wrong_order.e2e.json` | `5a1115c3ef0027149f19595950c1843c3e2f4633` |
| 3 stale head | `test_m4b_stale_head.py` | `m4b_stale_head.e2e.json` | `53a328704cade161e98f48c18393d521113d6d0a` |
| 4 rerun | `test_m4b_rerun.py` | `m4b_rerun.e2e.json` | `cb703f835a0521b7f4b12d16395efd2bf90d74f5` (was `f9b3c69…`) |
| 5 cross-stack | `test_m4b_cross_stack.py` | `m4b_cross_stack.e2e.json` | `519ac08a703ee440f5b163307febbb0ff0f91a7d` |
| 6 recovery | `test_m4b_recovery.py` | `m4b_recovery.e2e.json` | `086c3663cbbcd3ee66ce6ed9509dc17cfe4acd0d` (was `dfed28b…`) |
| 7 trusted base (final fix C1) | `test_m4b_trusted_base.py` | `m4b_trusted_base.e2e.json` | `6386d12a64c0045e6144f85b2d2a00694f91fbc8` (new) |
| browser flow (Task 20) | `web-ui/e2e/m4b.spec.ts` | `m4b_browser.e2e.json` | `790aa974a36f7eb0064db45e2dc67b81c6d560c7` (was `e842d7a…`) |

The Markdown export's golden file is `tests/golden/stack_export.md` (Task 8).

What the scenarios show, in short: (smoke) create, gate allow, per-PR and combined
reviews, completion, one "Stack review ready" notice; (1) main moves after `stack-a`
branched, three per-PR reviews in their own read-only checkouts at each head, then the
combined review at the top, one notice, checkouts released, a hostile PR title,
description and commit subject staying inside the prompt's data fences, an inert
export; (2) wrong order and dependency refusals over the API and the orchestrator, the
suggestion relayed and retried on the user's yes, nothing written by a refusal; (3) a
stale head or base after completion (the cache window, Check now spacing, sticky stale,
stale during the review, `unknown` on a gh error); (4) a rerun superseding the stale
snapshot; (5) four wrong combined verdicts rejected in turn with a follow-up naming the
expected value, a valid stack packet over #11 and #13 in the cross-stack block, `?pr=12`
holding only #12, agent text inert in the export; (6) the stack gate on Telegram before
any run, Allow by button, a restart while #12 runs (resumed, one run, accepted once), a
restart before #13's output is read (read once, findings once), the combined review
waiting for the cooling `claude-a` (named with its reset, 0 events over 1000 queue
passes) and running after it, `close_task` failing after the finish transaction and
recovered on start with one notice, cancel at the gate, S7 refusing an ungated step;
(browser) request with the wrong order refused and the suggestion taken, results
filling live, export, #12 moves, Check now, stale, Rerun refused until #13 is restacked,
snapshot 2 running with History keeping snapshot 1 stale, at phone width, hostile text
staying text.

## Production bugs the E2E caught

**None.** Tasks 15 and 17-20 found no production bug in M4b.

- **The fake gh's `headRefOid` gap** (Task 18, a test fake, not production code). The
  fake gh reads an open PR's head live from the bare remote's `refs/pull/<n>/head`, but
  returns a closed or merged row as stored, and Task 15's rows carry no `headRefOid`; so
  `gh pr view` of a PR merged in a scenario would not parse. Task 18's `set_pr_state`
  writes the current head into the row when it changes a PR's state. The fake itself is
  unchanged (open item for the final fix round's judgement, not a product bug).
- **Path-dependent artifact drift** (seen at the wave-1 gate, an M4L bug, not M4b's):
  M4L's neutraliser put a zero-width joiner into a validation command when the checkout
  path contains letter-dash-digit, so 8 E2E artifacts differed in some worktree paths.
  Reported to M4L's final fix round (its security Minor 5).
- **The intake source registry leak** (`abbfecd`, a test isolation bug, above).

## Live checklist

**Not run.** No real GitHub, `gh` or provider was used, and nothing was sent to GitHub.
Each item is in the deploy README's "M4b live checklist" (step 11) and checklist item
18; record the real output here, and a mismatch as an open item with a fix in
`workflow/stack/github_read.py` (the fake changed to match), never a fake adjusted on
its own.

- (a) **`gh pr view` field shapes** on the host's gh against a scratch repo with a real
  three-PR stack: every field of `PR_FIELDS` present with the expected type,
  `isCrossRepository` false for same-repo PRs and true for a fork PR.
- (b) **The snapshot fetch** with the daemon's credential helper writes only
  `refs/switchboard/stack/…` (`for-each-ref` before and after), and pushes nothing.
- (c) **`refs/pull/<n>/head` fetch**: a same-repo and a fork PR's pull ref fetch
  through the base repo and match `headRefOid`; record how long the pull ref lags a push
  (`ref_lag`).
- (d) **Review checkouts on the host**: `git status` as `sbworker` (Claude) and
  `sbcodex` (Codex) in a `.pr<n>` checkout succeeds with the read-only env
  (`safe.directory`), and the reviewer cannot write outside `.switchboard/`.
- (e) **One real Stack Reviewer run** on a tiny stack produces an accepted
  `stack_verdict` (record the model and the follow-up count).
- (f) **The stack gate on real Telegram**: a stack touching `.claude/` raises the gate
  before any run, with both buttons; Allow starts the reviews, Cancel ends one.
- Checklist item 18's round trip on the host (wrong order relayed, review, one notice,
  stale after a push, rerun refused until restacked, export pasted into GitHub).

## Open items

- Everything under "Live checklist"; `tests/live/test_m4b_live.py` does not exist.
- ~~**`QuestionOut` lacks the workflow kind**, so the dashboard titles a stack review's
  failure question "Delivery failed" (Task 16).~~ **Fixed**: `QuestionOut.workflow_kind`
  (`2a96ef4`); the dashboard titles it "Stack review failed" (`ce38b17`).
- ~~**`StackSnapshotOut` lacks the running run's id**, so the review page cannot link the
  run that is reviewing now (Task 16).~~ **Fixed**: `StackSnapshotOut.run_id`
  (`aa866f1`); the review page and the task detail link the running run and show its
  activity (`ce38b17`).
- ~~**`body._fenced` HTML-escapes inside fenced code blocks**, so `<` in agent text shows
  as a literal `&lt;` when the export (and M4's PR bodies) is pasted into GitHub (Task
  20; cosmetic).~~ **Fixed** (`0aeaf85`).
- ~~**The S7 failure's Telegram heading uses the task title** ("🧭 Stack review: <slug>
  #… · stack review") instead of the "Stack review of N PRs on <slug>" head.~~
  **Fixed**: the heading reads slug and count from the Switchboard-written task title
  (`2a96ef4`).
- ~~The stack gate's Telegram and dashboard buttons use M4's shared labels, so its cancel
  button reads "Cancel delivery".~~ **Fixed**: `review_stack.cancel` "Cancel review" in
  `action_labels.json` (Telegram `2a96ef4`, dashboard `ce38b17`).
- The fake gh returns stored rows for closed and merged PRs (see "Production bugs");
  unchanged (a test fake; `set_pr_state` covers it).
- The base branch's history below the merge base is not object-verified (as in M4).
- From the plan: parallel per-PR steps (U7; an M5 candidate), reviewing out-of-date
  stacks with a warning instead of refusing (U5), per-finding freshness (U14), GitHub
  Enterprise hosts (U2 accepts `github.com` only).
- `stack_snapshots.notified_at` is UNUSED.
- Still open from M4 and M4L: see their records ("Open items").

## Final fix round (rulings from the read-only security and product reviews)

Branch `m4b-final-fixes` off `f355d08` (`switchboard-m4b` with every task, the docs and
the final M4L merged). Each item: a failing test or probe first, then the fix.

| item | commit | what changed |
| --- | --- | --- |
| C1 (critical) the gate saw only each PR's own diff | `681cb91` | `fetch_stack` also fetches `repo.default_branch` into `refs/switchboard/stack/<ss>/trusted` (same protected fetch; `check_refspecs` accepts exactly one `refs/heads/<safe branch>` spec there). `measure_stack(trusted=)` object-verifies `top --not trusted`, then adds the agent-config paths (symlink rule included) of `merge-base(trusted, top)..top` to the snapshot's `agent_config_paths`, so the gate asks (shown as "below #12 <path>") and S7 re-checks them. The checklist is read at `merge-base(trusted, combined_base)`, stored as `stack_snapshots.trusted_base_sha` (**additive migration 7**; NULL on older snapshots, which get no checklist). E2E `m4b_trusted_base`: #12 reviewed alone over an #11 that adds `.claude/settings.json` and rewrites `REVIEW.md`: the gate is raised before any reviewer, and the prompt carries main's checklist. The reviewer's probe (`probe_gate.py`) calls `measure_stack` without `trusted`, which is now a required keyword. |
| M1 | `5ab9b6f` | `GET /api/stack-reviews/{id}` and `/export.md` depend on `check_same_origin` (they run `gh pr view`). |
| M2 | `5ab9b6f` | the export carries `X-Content-Type-Options: nosniff`. |
| M3 | `2a96ef4` | the Telegram gate's path list drops control and bidi characters (`body._CONTROL`, the same set as `stack_cli._CONTROL`). |
| M4 | `2a96ef4` | an `invalid_output` stack failure carries `problem_count` and `problem_kinds` (binding, location, commit, scope, verdict, output); Telegram shows only those. The dashboard keeps the detail. |
| 6 labels | `2a96ef4`, `961d7bc`, `ce38b17` | "Cancel review" for stack questions (Telegram buttons and tap acknowledgement, dashboard buttons and confirm); `QuestionOut.workflow_kind`; stack failures titled "Stack review failed". `action_labels.json` gains `review_stack.cancel`; every delivery label is byte-identical. |
| 7 refused starts | `3afb449`, `ce38b17` | a start or rerun refused for `wrong_order`/`not_open` says "create a new stack review with #11, #12, #13" (or without the closed PR) and carries it as `suggested_order`; the dashboard's refusal offers "New stack review with …", which opens the request form prefilled in that order. A refused draft start records `stack.refused` (spec §11). |
| 8 run id, timeline | `aa866f1`, `ce38b17` | `StackSnapshotOut.run_id`; a stack task's detail page lists its steps (one per PR, then the whole stack) with the running review's live activity; the review page links it. |
| 9 error shapes | `aa866f1` | every stack API error is `{detail: {kind, reason, fix, suggested_order}}`: `not_found`, `not_running`, and `bad_request` for a malformed body or query (a route class, trimmed). |
| 10 Check now | `aa866f1`, `ce38b17` | `POST /check?snapshot=` checks the snapshot shown; a running review is 409 `running`, a check inside `check_min_seconds` 429 `too_soon` with Retry-After; the button is disabled while the review runs and shows the refusal; the stale banner's Rerun switches to the new snapshot. |
| 11 freshness labels | `ce38b17` | "changed" counts only head and base changes (as `notice_text`). |
| 12 live updates | `ce38b17` | workflow-subject events also invalidate the stack queries. |
| 13 request form | `ce38b17` | an unavailable picked persona is shown and refused (no silent substitution); cooling personas stay selectable (pinned by a test); "Reading the stack from GitHub…" while the snapshot is taken; the repository picker lists only repos registered for the links' slug. |
| 14 wording | `2a96ef4`, `aa866f1`, `ce38b17` | "Cancelled after PR #12" (spec §12); "Whole-stack review waiting…"; the S7 failure heading "🧭 Stack review of N PRs on owner/repo". |
| 15 `_fenced` | `0aeaf85` | no HTML escaping inside a fence (GitHub shows it literally); the fence-length rule and Linear-ref breaking are kept. No pytest E2E artifact (M4, M4L or M4b) and no golden file changed: none has `<`, `>` or `&` inside a fence. The browser flow's `m4b_browser.e2e.json` changed in exactly one line, inside the export's Evidence fence (`&lt;img …&gt;` became `<img …>`). |
| 16 test hygiene | `eeaf5ff` | one set of stack HTTP helpers (`post_stack`, `stack_call`, `get_stack`, `export_md`), one `restack` (also used by `m4b_server.py`), `_ticks` pumps the queue instead of sleeping 0.5 s. No artifact changed. |
| export Linear keys | `0aeaf85` | the two `test_stack_export` hostile-value tests had failed since the M4L merge (M4L's final ruling breaks Linear references only for configured keys). `render_markdown(linear_keys=)` takes every repo's `linear_team`; the API and CLI pass them. |

**Artifacts changed, and why:** `m4b_rerun.e2e.json` (the daemon's snapshot refs gain
`trusted`, C1); `m4b_recovery.e2e.json` ("Cancel review" twice, the S7 heading, the
"Whole-stack review waiting" reason; items 6 and 14); `m4b_browser.e2e.json` (one
string, "Open the running review's activity", item 8; and one Evidence line unescaped inside its fence, item 15); `m4b_trusted_base.e2e.json`
(new, C1). No M4 or M4L artifact changed.

**Tests changed on purpose in this round:** `test_stack_github_read` (the fetch's
exact ref map gains `trusted`); `test_migration_m4b` (the build migrates to 7; M4b's
own migration is still 6); `test_stack_kind`, `test_m4b_recovery` ("Cancel review",
the stack heading, "Whole-stack review"); `test_stack_intake` (a refused draft start
writes one `stack.refused` event); `test_api_stack`, `test_m4b_stale_head` (the
malformed-body 422 and an in-spacing Check now have the new shapes); `test_pr_body`,
`test_stack_export` (raw HTML is checked outside fences; the hostile export renders
with Linear key `ENG`); dashboard: `StackReviewPage.test.tsx` ("Cancel review"),
`LiveEvents.test.tsx` (workflow events refresh the stack views),
`StackRequestForm.test.tsx` (repos carry `github`).

**Deliberate deviations, recorded:**
- **No permalinks in the export (S5).** The pasted Markdown has only Switchboard's own
  pull links; a finding's location and commit are inert code spans. Blob permalinks and
  commit links stay in the API and on the dashboard, because a permalink carries a path
  an agent or a PR author chose.
- **Phone-only browser flow.** `web-ui/e2e/m4b.spec.ts` runs at phone width only (the
  operator's main device); `m2b.spec.ts` also checks the stack request at phone width.
  There is no desktop-width M4b browser flow.

## Final review and fix round

Two read-only reviewers ran over M4b's own changes at `22b3843`. Both returned *ready with fixes*.

**Security and runtime.**
- **Held:**
  - read-only toward GitHub (the gh allowlist, the checked refspecs, publication refusing other kinds)
  - git integrity (S1, S2)
  - untrusted PR text (S3, S5, S6)
  - authority (user-wake only, the per-message guard, S4, S7)
  - verdict binding and concurrency
- **C1 (Critical):** the agent-config gate measured only each PR's own diff. Config already on the bottom PR's base branch (for example #11 adding a `SessionStart` hook while only #12 was reviewed) loaded with no question asked, and the checklist was read from that untrusted base. A probe confirmed both.
- **Minor:**
  - M1: two GETs that call GitHub skipped the same-origin check
  - M2: the export had no `nosniff`
  - M3: bidi characters in Telegram gate paths
  - M4: reviewer-written text in Telegram failure detail

**Product, API, UI and docs.**
- **Held:**
  - every surface works end to end
  - migration 6 upgraded 10 real M4L databases cleanly
  - M4/M4L artifacts were unchanged
- **Important:**
  - stack reviews said "Cancel delivery"
  - a refused draft start or rerun was a dead end (a CLI draft in the wrong order could never start)
- **Minor:** 15 items, plus confirmation of the four known open items.

**Rulings.**
- **C1:** fetch the default branch as `refs/switchboard/stack/<ss>/trusted`, gate agent config over `merge-base(trusted, top)..top`, and read the checklist at `merge-base(trusted, combined_base)`. This needed a column for that SHA, so the fix added **migration 7**. M4S, planned for 7, therefore takes 8, and M5 takes 9 (roadmap updated).
- **Everything else:** as listed in "Final fix round" above.

**After the fixes:** `main` (M4L, follow-ups 001-012, the M4S plan, the ledger) was merged in at `c63c80e`. The new root README ships with this milestone too.

## Post-implementation cleanup proposal

The operator's standing rule: propose what to delete, delete only after approval.
Nothing below has been deleted.

- `stack_snapshots.notified_at` (UNUSED; dropping a column needs a migration, so only
  with the next schema change).
- The merged task branches (`m4b-t1`..`m4b-t21`) and their worktrees,
  `switchboard-m4b-plan`, and the session scratchpad (briefing, drift audit, notes).
