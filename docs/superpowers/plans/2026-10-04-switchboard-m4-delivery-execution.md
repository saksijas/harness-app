# Switchboard M4: execution record

Companion to the [M4 delivery design](../specs/2026-10-04-switchboard-m4-delivery-design.md),
the [M4 plan](2026-10-04-switchboard-m4-delivery.md), the
[roadmap](../specs/2026-10-01-switchboard-roadmap.md) ("As built (M4)") and the
[M3c execution record](2026-10-02-switchboard-m3c-accounts-repos-execution.md). The plan
says what was intended; this record says what was built, where it deviates and why, what
the reviews found, and what is still open. Where the plan and the code differ, the code is
what is described here. Keep it up to date when M4 code changes.

> **Placeholders filled.** Task 24's browser flow, the final test counts and the final
> review with its fix wave were not known when this record was first written; they are
> filled in below (sections kept where the markers were).

## Method

- Branches: the spec and plan on `switchboard-m4-plan` (off `main` at `cf99afb`, M3c merged
  as PR #7; spec `8dd58fc`, operator answers `b3575cd`, plan `796555f`, plan revised after
  review `adc83a3`; PR #8). The build branch `switchboard-m4` is off `adc83a3`. Every task
  ran in its own git worktree and branch (`m4-t<N>`, fix rounds `m4-t1-fixes`,
  `m4-w1b-fixes`, security and wave-3 fixes on the integration branch itself) and was
  merged by the controller. This record and the docs were written on `m4-t25` off
  `bed93d9` (every task merged except Task 24, whose browser flow was still running).
- **Unattended.** The operator authorised an unattended run on 2026-10-04 ("finish M4 →
  M4L → M4b as stacked PRs, then start M5; I merge in the morning") and was asleep. Every
  open decision was made by the controller or the agent as the simplest safe call and
  recorded (the plan's "Rulings from the plan review", the spec's "Plan review rulings",
  this record). Nobody asked the operator anything after the plan review.
- **Parallel waves** from the plan's dependency graph (redrawn by plan-review ruling I14):
  implementer, then a separate read-only reviewer (per task or per wave), then a fix agent.
  A controller-maintained briefing (`m4-briefing.md` in the session scratchpad) told every
  agent the process rules: failure modes first, tests before code, E2E as the primary
  mechanism; never delete anything (unused code marked UNUSED); never weaken an assertion
  (a deliberate test change is listed); `/usr/bin/git` and the node path to vitest (a shell
  hook rewrites `git` and `vitest`); fenced `# M4 Task <n>` blocks in shared files; no
  live Claude, Codex, gh, GitHub or Linear; the M3 security rulings must not regress.
  - Wave 0: Task 1 (`a6286b5`).
  - Wave 1: Task 2 alone first, then Tasks 3, 4, 6, 7, 8, 10 in parallel off `a6286b5`;
    Task 5 (needs 2) and Task 9 (needs 8 and 2) off `2eef923`. Reviews: T1; T3+T4+T6
    (security); T2+T7+T8+T10. Fix rounds: `m4-t1-fixes`, `m4-w1b-fixes`, the security
    fixes on `switchboard-m4`. Wave 1 complete at `ceeab3d` (2587 passed).
  - Wave 2: Task 11a (`f3dbd4a`), then 11b (`32c06c0`, carrying 11a's review fixes as
    `a604b69`), then Tasks 12 and 13a off `a604b69`; 11b's review fixes `7a15fbd`. Merged
    at `c4cb669` (2765 passed).
  - Wave 3: Task 18 first (stubs `d545397`, harness `4a27ae6`), then 13b, 14, 15, 16, 17
    off `c4cb669`; reviews A (T14+T15, security) and B (T13b+T16+T17); one combined fix
    agent (`6b03fbc`..`084bb2d`).
  - Wave 4 (started early, off `9fb66c1`): Task 19 (dashboard) and Task 20 (E2E 1, 2, 13,
    14); then Tasks 21, 22, 23 off `2dad4f8`. Merged at `fe358f0` (T19, T20, T21), `6fd96f1`
    (T22) and `bed93d9` (T23): **all fourteen scenarios green, 41 E2E passed, 0 xfail**.
  - Wave 5: Task 24 (browser flow, merged `0574ecd`), Task 25 (this record and the docs,
    `7544aa1`), the final review and its two fix rounds (see "Final review and fix wave").
- **Account-switch stalls.** The run hit the usage limit once (2026-10-04 night) with the
  security fix agent, `m4-w1b-fixes`, `m4-t5` and a finished `m4-t9` in flight. The
  controller recorded the state in its notes (what was merged, what to collect, the merge
  order and the README renumbering the merge needed), switched accounts and resumed: each
  in-flight agent's branch was collected, nothing was redone or lost. Background `pytest`
  runs could hang on `test_ctrl_c_in_repo_add` (SIGINT is ignored in background jobs), so
  full suites ran in the foreground from then on.
- Live tests: **none run** (see "Live results"). No provider quota was spent.

## What shipped

Commits (`git log --oneline adc83a3..bed93d9`). "Merged" is the merge commit on
`switchboard-m4`; review verdicts are the separate reviewer's; "fix commits" answer that
review. A task without a recorded review was covered by a wave review only where it says
so, and otherwise by the final review (two read-only reviewers over the whole branch; see
"Final review and fix wave"). Tasks 5, 9, 12, 13a and 19 had no separate review: the final
security review covered 5, 12 and 13a (C1, I3, I4, M2, M4 below), the final product review
covered 9 and 19 (I4 and the minors below).

| task | commits (merged) | scope | review verdict | fix commits |
| --- | --- | --- | --- | --- |
| 1 | `a6286b5` | migration 4 (workflow tables, `tasks.workflow`, `runs.step_id`, `runs_task`/`runs_step`), model fields, in-transaction Core helpers, `DeliverySettings`, `RepoConfig.github/validation/review/publish` | ready with fixes (I1: `reload_repos`' `model_copy` skipped the server-mode `check_worker_cli` rule; minors: `_tx` NotFound, explicit guards, `SLUG_RE`, checklist path, absolute `validation_log_dir`, warn on unknown keys) | `fdd1e67` (merged `8a914fd`) |
| 2 | `57b0d8b` | `workflow/records.py`, `transitions.py`: row types, `load_view`, compare-and-set transitions | ready (minors) | in `1a67304` |
| 3 | `2c41a3b` (`de473cd`) | output contracts (`schemas.py`, generated JSON Schemas), the untrusted `.switchboard/out` reader | security review: a huge integer's `ValueError` escaped the reader | `c026031` |
| 4 | `dd91399` (`17240e3`) | `gitops.py`: start branch, detached workspaces, freeze measurement, SHA push, `ls-remote` target | **not ready**: Critical, a builder could plant `refs/replace` (or grafts) so review and validation saw a benign commit while the push sent the real one (confirmed); remote calls read the daemon's global git config (`push.followTags` pushed a worker tag; a laptop `insteadOf` rewrote the URL) | `43a033d` |
| 6 | `be6e8ae` (`836deb9`) | PR body (neutralised, not-approved variant), `gh` PR wrappers, fake gh | security review: Markdown injection in the body; the fake gh diverged from gh | `b332880` |
| 7 | `97dd8a7` (`16d6740`) | eight versioned prompt templates, `prompting.py` with fenced DATA sections | ready with fixes | in `1a67304` |
| 8 | `af3c3ee` (`609a16b`) | step launches, per-workspace runtime lock, `WorkflowGuard`, `start_step_or_wait` | ready with fixes (I1 fix-up `pushed`, I3 step prompt on retry, I4b close contract, I5 start refusals) | `1a67304` (merged `ceeab3d`) |
| 10 | `626e9e8` (`2eef923`) | doctor `git version`, `delivery sandbox`, `delivery <alias>`; sudoers `check-worker` rule; `safe.directory` for read-only runs | ready (docs fix: I6) | `4f4a039` |
| 9 | `a8bfd30` (`2cf7431`) | workflow questions, inbox, Telegram plan gate and notices, restart resend | no separate review recorded | |
| 5 | `ba01bd9` (`e7c470a`) | validation executor, `check-worker` / `check-worker-cli` / `check-worker.sb`, receipts | no separate review recorded | |
| security | `43a033d`, `c026031`, `b332880` | Task 4, 3, 6 security review findings | | |
| 11a | `f3dbd4a` | `engine.py`: `decide`, `advance`, guard, failures, recovery that only kicks | ready with fixes (I1 close vs an in-flight start; I2 busy-workspace waits never woke; M1-M9) | `a604b69` |
| 11b | `32c06c0` | agent steps, plan gate, the shared `world` fixture, engine wiring in `app.build` | ready with fixes (C1 an adopted run never got its workspace: stuck, no question; I1 invariant breaks retried silently; I2 `TaskClosedError` escaped `pump_queue`) | `7a15fbd` |
| 12 | `7d56ea7` (`9c99f87`) | `intake.py`: `IntakeSource`, `ConversationSource`, admission, `repo add` writes `github:` | no separate review recorded | |
| 13a | `0e9dfd8` (`c4cb669`) | routine questions: Claude `ask_orchestrator` MCP tool, Core-only answers, escalation | no separate review recorded | |
| 18 | `d545397`, `4a27ae6` | the fourteen scenario stubs (`xfail(strict=True)`), the E2E harness, the smoke artifact | | |
| 13b | `239f4e0` (`25be2b2`) | Codex `ask_orchestrator` dynamic tool behind `delivery.codex_routine_tool` | review B: ready | `6d3c4d9` (review B M2) |
| 14 | `b288f83` (`0c82cd9`) | `core_steps.py` (freeze, validate, agent-config gate, verdicts, corrections, the cap), `review.py` | review A: ready with fixes (I1 a symlinked `.claude`/`.codex`/`.agents` bypassed the agent-config gate; I2 `CLAUDE.local.md`, `AGENTS.override.md` missing; M1, M4, M6) | `6b03fbc`, `9f501a5` |
| 15 | `fac3341` (`091f146`) | `publication.py`: journaled SHA push, create-or-adopt PR, reconciliation, `deliver_tx` | review A: ready with fixes (I3 the PR head was not compared after create; M2 push after cancel; M3 fork PR denial of service; M5, M7) | `0e5803c` |
| 16 | `2d5dad1` (`545c6ba`) | orchestrator `create_delivery`, `answer_question`, `escalate_question`, `WakeContext` | review B: ready with fixes (I1 `close_task` cancelled under a pending workflow question; I2 `send_to_run`/`interrupt_run` on step runs; I3 in-memory dedupe) | `dbfc74d` |
| 17 | `e8f0326` (`9fb66c1`) | API: delivery read models, plan edit, start-delivery, deliver tasks, repo settings | review B: ready, minors | `084bb2d` |
| 19 | `1049965` (`8aa9999`) | dashboard: timeline, plan page, workflow question cards, Delivered inbox, Deliver form, repo settings | no separate review recorded | |
| 20 | `10339fe`, `2dad4f8` (in `fe358f0`) | E2E scenarios 1, 2, 13, 14 | no production bug | |
| 21 | `92d22a9` (`fe358f0`) | E2E scenarios 3, 4, 5, 6, 12 | no production bug | |
| 22 | `b559a67`, `5fa16e2` (`6fd96f1`) | E2E scenarios 7, 8, 9 | **one production bug**, fixed in `b559a67` | |
| 23 | `d845596` (`bed93d9`) | E2E scenarios 10, 11 | | |
| 24 | `bbc648e` (`0574ecd`) | browser flow `m4.spec.ts`, `m4_server.py`, `m4_browser.e2e.json`: the real engine at 390 px, chat -> plan edit v2 -> approve -> one correction cycle -> PR #1 -> Delivered; `npm run e2e:m4` | controller check: passed; one cosmetic finding (the gate card said "Open the plan (v1)" after v2) | `433ef0f` |
| 25 | this branch (`m4-t25`) | READMEs, deploy README, config example, roadmap "As built (M4)", plans index, this record, `tests/test_docs_m4.py` | final review: security not ready, product ready with fixes | security `16b68e7`..`084c614`; product `929a33e`..`937bf83` (merged `539392f`) |

Test counts along the way (`uv run pytest -q` from `switchboard/`): 2207 at Task 1, 2457
after the first wave-1 merges, 2492 with the security fixes, 2587 at `ceeab3d` (wave 1),
2655 at Task 11a, 2690 at Task 11b, 2765 at `c4cb669` (wave 2; the suite grew from about 3
to 12-13 minutes). E2E at `bed93d9`: 41 passed, 0 xfail. **Final counts at `539392f`:** full suite 3020 passed, 17 skipped, 9 deselected (live) in 6.6 min; E2E 41 passed (artifacts identical
over two runs on the product branch, and the merged run matched every committed artifact);
web-ui vitest 187 passed (20 files), `npm run build` clean, `npm run e2e` 1 passed, `npm
run e2e:m4` 2 passed; `ruff check .` clean; OpenAPI regenerated and guarded by
`tests/test_openapi.py`.

## Rulings during execution

The plan's own rulings (C1, I1-I16 and the minor items of the plan review, all
unattended) are in the plan ("Rulings from the plan review") and the spec ("Plan review
rulings"); they are not repeated here. Operator decisions before the run: Linear is not in
M4 (M4L right after); 5 correction cycles; Codex reviews by default, persona overrides
allowed, never a silent substitute; the plan gate is always asked; D12-D15 (publish draft
at the cap, ready-for-review PRs with a per-repo switch, planning from chat, Telegram only
for what needs the operator plus "PR opened").

1. **Reload rule** (Task 1 review I1): `check_worker_rule(settings, repos)` runs in the
   model validator and in `reload_repos` on the candidate list; a reload that adds a
   `validation:` block on a server without `delivery.check_worker_cli` keeps the old
   list. Task 5 refuses (`infra_error`) when `worker_user` is set and the hop is missing,
   and doctor's `delivery sandbox` FAILs it.
2. **Replace refs and grafts** (Task 4 security review, Critical): every daemon git call
   sets `GIT_NO_REPLACE_OBJECTS=1` and `GIT_GRAFT_FILE=/dev/null`; worker pins force
   `core.useReplaceRefs=false` (read-only pair 3, build pair 2) and read-only runs carry
   both variables. `.git/shallow` refuses a freeze. Consequence: the sudoers `env_keep`
   grows to 22 `GIT_*` names (`GIT_CONFIG_KEY/VALUE_3..5`, the two variables), and
   **sudoers must be reinstalled before the daemon** (deploy README, "Upgrading to M4").
3. **Remote git config** (Task 4 security review I): `ls-remote`, fetch and push read
   `<state>/git/remote.gitconfig` (created empty, 0600) instead of `~/.gitconfig`, with
   `push.followTags=false`, submodule recursion off and `--no-recurse-submodules`; the
   target is fetched into `refs/switchboard/target/<base>`, refused as a symref.
4. **PR body and gh** (Task 6 security review): agent text in the body is fenced (fence
   longer than any backtick run), single-line fields escape CommonMark punctuation; every
   non-zero `gh pr create` is `GhUncertain` (reconcile, never a blind retry); `pr list`
   filters by `--author`.
5. **`safe.directory` is belt and braces** (Task 10 review I6): git skips the ownership
   check whenever `GIT_DIR` is set, and every run pins it; the pairs (4 and 5 after ruling
   2 renumbered them) only matter for a git command without the pin. M3b checklist 13
   stays live-only.
6. **Engine carry-overs** (wave 1 reviews, into Task 11a): done/cancelled tasks are
   terminal (finish the close, replay `workflow.close_failed`); a `run_stopped` with
   reason `close` is ignored; start refusals become failure questions; steps start
   through `start_step_or_wait`; `retry_step` restates the step's own recorded prompt
   (`run.step_prompt`), never the build prompt, and fails closed without one.
7. **Checklist source** (into Task 14): the review checklist is read at the base SHA
   (the `ls-remote` target), never at the candidate; a `dirty_paths` timeout is a clear
   refusal (`status_timeout` fix-up).
8. **Publication carry-overs** (into Task 15): reconcile after any uncertain `gh` result;
   a rebuild after a partial push gets `fixup_prompt(pushed=True)` ("merge, do not
   rebase: <sha> is already on GitHub").
9. **Invariant breaks are asked** (Task 11b review I1): a missing row the engine needs
   (approved plan, start SHA, verdict, workspace) is `InvariantBroken`, asked at once as
   an internal failure with `retry_step`; `Conflict` stays for lost compare-and-set races,
   and a second Conflict with an unchanged progress fingerprint is asked too.
10. **Agent configuration** (review A I1/I2): a committed path that is `.claude`, `.codex`
    or `.agents` itself, or a symlink whose target falls in the agent-config set, counts;
    `CLAUDE.local.md` and `AGENTS.override.md` join the list (casefolded). A stale-verdict
    retry and the review launch re-check the allow.
11. **One PR, one head** (review A I3, M3): a PR whose head is not the candidate SHA fails
    the op with `pr_refused` (manual / cancel), never delivered; the "everyone" PR list
    keeps only PRs whose `headRepositoryOwner` is the slug's owner (a fork PR with the same
    branch name cannot block delivery).
12. **The orchestrator keeps out** (review B I1-I3): `close_task` is refused while the
    delivery's workflow question is pending; `send_to_run`/`interrupt_run` refuse step
    runs (`stop_run` unchanged); the duplicate-delivery guard reads Core (an open
    workflow whose brief carries the wake's message id) under a per-message lock.
13. **Codex initialize fallback** (review B M3, a note): with the routine tool on and
    `experimentalApi` refused, the fallback catches only `CodexRpcError`; a crash or
    timeout of the app-server still fails the start, by design. The event is
    `run.runtime.routine_tool {registered, thread}`, and a resumed Codex thread serves
    `ask_orchestrator` only if its start registered it (`6d3c4d9`).
14. **Recovery posts the lost notice** (Task 22, `b559a67`): see "Production bugs the E2E
    caught".
15. **Name collision** (Task 23 merge): the harness's `to_build` from Task 22 and Task 23
    collided; Task 23's became `to_build_gated`.
16. **Foreground suites** (after the account switch): full suites run in the foreground;
    a background run can hang on `test_ctrl_c_in_repo_add`.

## Decisions as built

The plan's "Decisions made in this plan" hold as built; in short, with where they live:

1. Strict pydantic models are the output validators; JSON Schemas are generated from them
   and committed (`workflow/schemas.py`, `workflow/schemas/`).
2. Step state `waiting` is derived from the run's status, never stored.
3. Agent steps, Core step runners, the verdict acceptor, `return_to_builder_tx`, recovery
   hooks and intake sources are plug-in tables resolved lazily in `engine.py`; a missing
   one fails with "not built in this daemon".
4. Workflow questions carry a precomputed per-action `plan`, applied by one generic
   applier inside the answer's transaction; answers are re-validated in that transaction.
5. `Core.pending_questions()` stays run-only; `all_pending_questions()` covers both
   tables; `Core.answer_question` refuses workflow questions.
6. Step runs' failure questions offer `retry`/`stop` (+ another account), never `requeue`;
   another account for a review run never offers a Builder account (I5).
7. The routine tool is for step runs only; manual runs are unchanged.
8. Validation is two-phase, every command runs, an infrastructure error never costs a
   cycle; receipts are deterministic under test (injected clock and monotonic).
9. Laptops sandbox validation too (bubblewrap on Linux, `sandbox-exec` on macOS, best
   effort); there is no unsandboxed mode.
10. All M4 events have subject type `workflow`; the API merges them into the task
    timeline (workspace events keep the task, with paths dropped in the read model).
11. Operator plan edits are new versions (author `operator`) on the pending gate and never
    answer it; Telegram's gate has Approve, Request changes (or a reply), Edit (dashboard
    only), Open plan and Cancel delivery.
12. A `deny` on the agent-config question goes through `return_to_builder_tx` (a cycle);
    at the cap it raises the cap question again.
13. `publish_draft` publishes the latest frozen candidate whatever its state, only after
    the operator answered that exact cap question, always as a draft, with an explicit
    agent-config allow first when it changes agent configuration (I6).
14. Caps are settings: `fixup_cap` 2 per candidate, `rebuild_cap` 2 per workflow,
    `output_retries` 2, `max_correction_cycles` 5 (copied onto the workflow at admission).
15. The start SHA is fetched when a delivery starts, not when the draft is created; the
    gh login check at admission is cached 60 s.
16. Publication: 3 push and 3 PR attempts with backoff, then a question; the PR body file
    is kept in `<state>/publication/`; validation logs in
    `<state>/validation/<id>/<seq>.log`, the first 5 MB.
17. The orchestrator gets no wakes for step-run idles or workflow questions; its snapshot
    lists deliveries and pending, non-escalated routine questions (fenced as worker data).
18. SQLite never leaves the event-loop thread; git, sandbox and file IO go to threads.
19. E2E agents act only when the test says; the harness reaches the bare "GitHub" remote
    only through Switchboard's own `remote.gitconfig` (the HOME global config maps
    github.com to a decoy).
20. `manual` makes the task a draft in the same transaction (I13); a manual start of a
    former delivery locks per worktree.
21. Publication refuses a foreign PR head and checks the delivery is still open right
    before each push attempt; `deliver_tx` refuses a superseded or published candidate.

## Deviations from the plan

- Branching and waves as in "Method"; Task 5 and Task 9 started off `2eef923`, Task 19 and
  Task 20 started before wave 3's reviews finished.
- Task 1: the config models are defined before `RepoConfig`; `test_account_state`'s
  version assertion became `LATEST_VERSION >= 3`; more validation than planned (slug
  limits, `.git` refused in paths, absolute `validation_log_dir`, unknown-key warnings).
- Task 3: a string-aware depth scan; one-name path guards; `step_id` must match
  `^st_[0-9a-f]{12}$`.
- Task 4: the plan's `conflicts()` treated `merge-tree` exit 1 as a conflict always (git
  also exits 1 for a missing object): it now needs a tree id and paths. Every local read
  of worker commits runs without global/system config; `ensure_worktree_at` validates the
  task id. Then ruling 2 and 3.
- Task 5: the macOS profile allows reads of the checkout after the denies (last match
  wins), writes to `/private/var/folders` (per-user temp; best effort, documented),
  blocks `mach-lookup` of the security daemon; Linux laptops mask the credential
  locations; a `cwd` resolving outside the checkout is refused; the process group is
  killed after exit too. `sandbox_problem`'s signature is kept for doctor;
  `runner_for`/`RefusingCheckRunner` are what Tasks 11b and 14 use.
- Task 6: PR titles HTML-escape `<` (shows `&lt;`), kept as the plan wrote it.
- Task 7: an `out_dir_rel` `ImportError` fallback is marked UNUSED (Task 3 merged);
  `operator_note` on every composer but `followup`; packets need stable refs
  (`vd_…/p1`).
- Task 8: `manual_lock_path` for taken-over deliveries; guard-owned tasks are tried once
  per pump; the builder exclusion lives in both `_other_accounts` and
  `_move_to_other_account` (fail closed).
- Task 9: Telegram's plan gate has an Edit button (dashboard only) beyond the plan's
  list; the inbox lists both question tables with task id and title.
- Task 10: `codex-worker` checks the resolved path; after ruling 2 the `safe.directory`
  pairs are 4 and 5 (the plan said 3 and 4) and the sudoers keeps 22 `GIT_*` names; the
  `m3b_flow` artifact gained the new env names.
- Task 11a: busy-workspace waits are kicked again after `busy_retry_seconds`; workflow
  locks are reference counted (11b fixes).
- Task 12: no orchestrator file touched (`create_delivery` is Task 16's); `repo add`
  writes `github:`, so the `m3c_flow` artifact gained `github` lines.
- Task 13a: the policy's `decide` takes `worker_tool=`, so a repo MCP server that happens
  to be named `switchboard_worker` is never auto-allowed; `RunManager.answer` carries the
  orchestrator check.
- Task 14: a `corrections_required` verdict stays accepted when its candidate is
  superseded (`rereview_of` links the re-review); `status_timeout` joined `FIXUP_KINDS`.
- Task 15: test rows built with raw SQL (`world.publishable`, I14); recovery turns ops a
  crash left `attempted` into `uncertain`.
- Task 16: 12 tools; `create_task(mode=deliver)` is refused in favour of
  `create_delivery`; user wakes carry the `[m_…]` message id, so the `m2_flow` artifact
  was regenerated (aliased ids).
- Task 17: refusals are a detail object `{reason, fix, message, task_id?}`; event
  `plan.edited`; `TaskDetailOut.delivery` (I8).
- Task 18: harness names fixed for Task 16 (`create_delivery`, `answer_question`,
  `escalate_question`, `OrchestratorTools.in_wake(kind)`); 32 `xfail` stubs; a smoke
  artifact `m4_harness_smoke`; the fake Codex app-server gained a `{"write": ...}` turn
  step.
- Task 19: validation per step is inferred in the timeline (no `step_id` on
  `ValidationOut`); the M2b browser flow's step 9 checks the timeline and plan page at
  390 px against seeded deliveries (`tests/e2e/m2b_deliveries.py`, `POST
  /_test/deliveries`).
- Task 22: scenario 7 adds a lost-push-response adoption, a pending push onto a remote
  already at the SHA and a rewritten target; scenario 9 adds the `undelivered_messages`
  ordering case (Task 9's carry-over).
- Task 23: the harness brain answers routine questions inside merged `[events]` wakes
  (Task 16's note: such wakes were not answered by the harness brain before).
- Task 25 (this task): the docs guards are `tests/test_docs_m4.py` (the M3c style). The
  plan's `tests/live/test_m4_live.py` was **not** written: this task was scoped to docs,
  the config example, the deploy README and docs tests; the live checklist is the deploy
  README's "M4 live checklist" (step 11) and an open item below. The plan's live items
  (a) and (b) are one item there, and two items the run surfaced were added: (d) now
  includes the Claude MCP tool timeout during a 10-minute routine wait, and (h) a Codex
  read-only `apply_patch` of the verdict file.

## Tests changed deliberately

Each by a ruling or a reviewed behaviour change; no assertion was weakened.

- Task 1: `test_account_state` ("this build is version 3" → `LATEST_VERSION >= 3`).
- Security fixes (`43a033d`): the fixture's `insteadOf` moved to the remote config; the
  target ref name; the push argv; pin pair counts and indices; the sudoers comment; the
  `m3b_flow` artifact (four new env names). `b332880`: `create`'s `GhFailed` →
  `GhUncertain` (two tests); the gh fixture declares its `sb/t_1` branch.
- `1a67304`: `test_prompting`'s conflicts fix-up passes `pushed=False` (now required).
- Task 10: the `m3b_flow` artifact gained `GIT_CONFIG_KEY/VALUE_3/4`.
- Task 11b fixes (`7a15fbd`): `test_adopts_a_run_started_before_a_crash` starts the run in
  the registered workspace (the real order) and finishes to the plan gate; its old setup
  moved to a new test.
- Task 12: the `m3c_flow` artifact (`github` lines).
- Task 14: `test_engine_core`'s "not built" half names a missing module explicitly.
- Task 16: the M2 tests that pinned the old tool list, wake text and `create_task`
  refusal; the `m2_flow` artifact.
- Wave 3 fixes (`dbfc74d`): `test_start_refused_after_creation_returns_the_task`,
  `test_snapshot_lists_deliveries_and_routine_questions` (fenced text),
  `test_routine_wake_names_the_brief_and_the_approved_plan` (no wake for a step run's
  permission question).
- Task 17: `test_api_dashboard`'s expected repos dict (delivery settings).
- Task 19: the `m2b_flow` artifact (step 9 additions).

## E2E artifacts

Every scenario runs on `tests/e2e/m4_harness.py` (the real `build()` app, a bare git repo
as GitHub, fake gh on `PATH`, scripted agents and brain, an injected clock) and writes a
deterministic artifact compared on every run (`SWITCHBOARD_UPDATE_ARTIFACTS=1`
regenerates). sha1s at `539392f` (the final fix wave changed six; the earlier sha1 is
shown for those, and why is under "Final review and fix wave"):

| scenario | test | artifact | sha1 |
| --- | --- | --- | --- |
| harness smoke | `test_m4_harness_smoke.py` | `m4_harness_smoke.e2e.json` | `907fc37619ef7d9265a07bb79735799deaf8e6ca` |
| 1 plan gate | `test_m4_plan_gate.py` | `m4_plan_gate.e2e.json` | `7ad61ec71087b6c5806f97b96c09c8e7a9c3e3ac` |
| 2 happy path | `test_m4_delivery.py` | `m4_delivery.e2e.json` | `ec884b16e4a34a2e06b2b8aa7b45dccef1020846` (was `a704112` at `bed93d9`) |
| 3 corrections | `test_m4_corrections.py` | `m4_corrections.e2e.json` | `4bb826bae600f7e8067f19bcea85b1ffa11569e9` |
| 4 failed validation | `test_m4_validation.py` | `m4_validation.e2e.json` | `747026a4dc7d5911a032006a19c84c0dc67ff1a4` |
| 5 stale verdict | `test_m4_stale_verdict.py` | `m4_stale_verdict.e2e.json` | `9f877ef6d24863c772537ff7686d4336da0673af` |
| 6 cap reached | `test_m4_cap.py` | `m4_cap.e2e.json` | `ce0615fe3195178695a03db6aee83ceb0dc8c51b` (was `6544003` at `bed93d9`) |
| 7 exactly one PR | `test_m4_one_pr.py` | `m4_one_pr.e2e.json` | `b717f71bb915eab80de6ab9b41f950bc2ca79d95` |
| 8 restart mid-publication | `test_m4_restart_publication.py` | `m4_restart_publication.e2e.json` | `0d9974b8053f41f93121cd4d5c8812cffa25306b` |
| 9 restart mid-steps | `test_m4_restart_steps.py` | `m4_restart_steps.e2e.json` | `2b9801df1c6c391d72f5889675fb76a74e512f59` |
| 10 routine questions | `test_m4_routine.py` | `m4_routine.e2e.json` | `c7fd796efdf3713e907db0b7079bd2531e4d016d` (was `3a68d89` at `bed93d9`) |
| 11 capacity | `test_m4_capacity.py` | `m4_capacity.e2e.json` | `3957d12392d826b5b59879466416f394aa2e69cb` (was `a2d63f3` at `bed93d9`) |
| 12 agent-config gate | `test_m4_agent_config.py` | `m4_agent_config.e2e.json` | `aed2cc4f6ae0023eb7a33492139a394226de6ff3` (was `a8bce6f` at `bed93d9`) |
| 13 admission, independence | `test_m4_admission.py` | `m4_admission.e2e.json` | `35935fa745bd8829817b85a3d2640d392331af66` (was `e7b801e` at `bed93d9`) |
| 14 M3 carry-overs | `test_m4_carryovers.py` | `m4_carryovers.e2e.json` | `7f49d81e50fcf157acb3930ebdda18ec6f0193c7` |
| browser flow (Task 24) | `web-ui/e2e/m4.spec.ts` | `m4_browser.e2e.json` | `5a684bbf3fea7da4e8ea157f3e50bceec958acbf` (and the screenshots `m4-plan-gate.png`, `m4-timeline.png`, `m4-pr.png` and the trace in `web-ui/test-results/m4/`, not committed) |

Earlier artifacts M4 changed deliberately (sha1 at `bed93d9`): `m2_flow.e2e.json`
`ec5394a3335934f8cd1b776b4ad1839d26d18822` (Task 16, aliased message ids),
`m2b_flow.e2e.json` `a3f3119d12f1097f057c14b8c22544e93aede7ef` (Task 19, step 9),
`m3b_flow.e2e.json` `b76a519dc9bd38264b42a3f8e8f2b03a7ffbfaac` (Task 10 and the security
fixes, env names; `561cb7cb7fd6ed9d22320c6e53dc124d385dc511` at `539392f` after the final
security fixes added the `core.commitGraph` pin), `m3c_flow.e2e.json` `45e381cf703ae970f7086c7adfaabd2f309b2663` (Task
12, `github` lines). When the wave-3 fixes merged with Tasks 19 and 21 (`fe358f0`) the
E2E suite was 24 passed, 16 xfail (Tasks 22 and 23's stubs) with no artifact changed.

What the scenarios show, in short (the harness smoke flow: chat → conversation admission
→ plan run → one Telegram gate message → restart → approve → build): (1) request changes,
a revised plan, an operator edit, approving the edited version, a stale approve 409, and
`create_delivery` from a non-user wake only drafting; (2) the whole recipe to one
ready-for-review PR and one "PR opened" notice; (3) a correction set verified alone on
re-review; (4) a failed required command returns to the builder with every failure; (5) a
superseded candidate's verdict is never used; (6) the cap question and each of its
actions, including a not-approved draft PR; (7) one PR after a lost create response, a
foreign PR, an already-pushed SHA and a rewritten target (refused); (8) restarts between
every publication effect, one PR and one notice each time; (9) restarts during a build
turn, before the output read, during freeze and validation, with the plan gate and
routine questions pending; (10) routine questions answered, escalated, auto-escalated,
and the Codex tool off/on/refused; (11) a review waiting for a cooling Codex account and
FIFO per runtime; (12) the agent-config gate (allow, deny, at the cap); (13) admission
refusals and reviewer independence; (14) the M3 carry-overs (`create_task` refused after
creation returns the task id, `/queue` on a locked task, a read-only review run's
`safe.directory` entries, the `runs_task` index).

## Production bugs the E2E caught

- **The lost "PR opened" notice** (Task 22, scenario 9, `test_m4_restart_notice_order`,
  red before `b559a67`). `engine.recover()` ran only the intake write-back for a
  delivered workflow whose task was already closed. `resend_undelivered` skips a notice
  row older than the newest row Telegram stamped, so a "PR opened" row queued behind a
  later message (`close_task` awaits between `deliver_tx` and the post) and lost at a
  restart was never sent. Fix: recovery calls `finish_delivered` for every delivered
  workflow; it skips the close of a closed task, posts the recorded row unless it was
  stamped, and runs the write-back once.
- Tasks 20, 21 and 23 found no production bug.

## Live results

**None run.** No provider quota was spent, and nothing touched real GitHub, Codex
experimental APIs or the server. Each item is in the deploy README's "M4 live checklist"
(step 11); record the real output here, and a mismatch as an open item rather than
adjusting a fake.

- (a) gh fetch, push and PR against real GitHub (`ls-remote`, fetch, the explicit-refspec
  push, adoption of an already-pushed SHA, `gh pr list/create/view` reply shapes).
- (c) Codex `initialize` with `experimentalApi`, `thread/start` with `dynamicTools`, one
  `item/tool/call` round trip (codex-cli 0.159.3). Until it passes,
  `delivery.codex_routine_tool` stays false.
- (d) The Claude in-process `switchboard_worker` MCP server under `--strict-mcp-config`,
  and whether the CLI's MCP tool timeout survives a 10-minute routine wait.
- (e) `check-worker` preflight and run under bubblewrap on the server as `sbworker`
  (`--unshare-net` blocks `curl`, the masks hold).
- (f) `sandbox-exec` on the operator's Mac (network, writes, credential reads, Keychain
  lookup, the profile parses).
- (g) `safe.directory` with the git pin (`git status` as `sbcodex` / `sbworker` in plan
  and review checkouts).
- (h) A Codex read-only `apply_patch` writing the verdict under `.switchboard/out/`.
- The full delivery of checklist item 16 on the host (Telegram gate, one PR, one notice).

## Open items and unverified

- Everything under "Live results".
- `tests/live/test_m4_live.py` (the plan's opt-in live module) does not exist yet.
- Choices for the operator (small, not done; each is one line to change):
  - **"(draft)" in the "PR opened" notice for `publish.draft` repos.** Today the notice
    says "PR opened (draft, not approved): …" only for a not-approved draft; an approved
    delivery on a `publish.draft: true` repo opens a draft PR but the notice reads plain
    "PR opened: …" (the dashboard's PR receipt shows the draft badge).
  - **The waiting-capacity step flickers between pending and waiting**: a step waiting
    for an account alternates between the two states while it waits (step state
    `waiting` is derived, not stored; decision 2). Either derive it from the recorded
    capacity wait as well, or accept it.
  - **Cap question wording after an agent-config deny**: the detail reads "The operator,
    who denied the change to agent configuration still requires 1 correction(s) after 1
    correction cycles." (`m4_agent_config.e2e.json`). Reword (and fix the plural).
- Cosmetic (Task 21): a not-approved draft from a validation failure lists its packet
  under "Unresolved review findings" in the PR body.
- Found while writing these docs: an admission refusal for a runtime without an account
  says "add a … account (`switchboard account add`)", a command that does not exist
  (accounts are added in `accounts.yaml`, then `switchboard account login`).
- `switchboard task add --mode deliver` creates a plain task, not a delivery; there is no
  CLI to start one (chat or dashboard only).
- One early hang of scenario 9 (suspected `stop_while_blocked` race) was seen once and
  not reproduced.
- The suite grew to about 12-13 minutes (no single test over 14 s: git-heavy volume plus
  concurrent agents); consider `pytest-xdist`.
- Task 19: the timeline infers which step a validation belongs to; add `step_id` to
  `ValidationOut`.
- Validation commands run with `--clearenv` and no git pin: a validation command that
  itself runs git in the check checkout does not get `core.useReplaceRefs=false` (open
  question from the security fixes; the receipts and the review do not depend on it).
- A `plan.md` containing NUL is accepted (noted with the security fixes).
- PR titles show `&lt;` for `<` (Task 6, as planned).
- Still open from M3c: `account check` does not show which alias a duplicate matches;
  `ruff format --check` is not clean for pre-existing files; `visudo` and `shellcheck`
  were not run on the Mac (run `visudo -cf` on the host).

## Open items for M4L, M4b and M5

- **M4L (Linear intake), next.** Spec and plan `abe380f` on `switchboard-m4l-plan` (16
  tasks; U1-U23 unattended decisions); it plugs a Linear source in behind
  `intake.IntakeSource` (`capture`, `on_delivered` write-back, which recovery already
  runs once per delivered workflow). Base its build on `switchboard-m4`'s final head.
- **M4b (read-only PR-stack review).** Spec and plan `d294c10` on `switchboard-m4b-plan`
  (21 tasks), a second workflow kind on this engine. That plan branch is off the M4 plan,
  not the M4L plan: build it on the M4L build branch and bring the plan commit over.
- **M5 (LangGraph).** Spec and plan `17f1479` on `switchboard-m5-plan` (18 tasks; python
  executor by default, LangGraph opt-in after acceptance). Same stacking note. It relies
  on what M4 provides (spec §18): durable step and op identities persisted before
  dispatch, receipts, questions as the interrupt bridge.
- Later, outside these: the PR reviewer bot (its own milestone), reviewer-fix (spec 6.7,
  deferred), auto-merge (out), per-account OS users within one runtime.

## Final review and fix wave

Two read-only reviewers ran over the whole branch at `bed93d9` (with Tasks 24 and 25
merged on top at `0574ecd` before the fixes): one for security and runtime, one for
product, API, UI and docs. The operator was asleep; every ruling below was the
controller's, recorded here for review.

### Security and runtime: not ready

Suites at `bed93d9`: 305 passed, 1 skipped (the requested slices). Findings and fixes, all
on `switchboard-m4`:

- **C1 (Critical), macOS validation escape.** The `sandbox-exec` profile started from
  `(allow default)`, so a check command could `open <checkout>/X.app` and launchd ran it
  outside the sandbox (probed: it wrote into a denied directory; it could have read the gh
  token and forged an answer to `publish_draft`). Fix `16b68e7`: mach-lookup is an
  allowlist (user/group lookups, notifications, logging; DNS and certificates only with
  the network opt-in); LaunchServices, `lsd.*`, the quarantine resolver,
  `coreservicesd`, AppleEvents, the pasteboard and the security daemons are denied
  explicitly; `(deny appleevent-send)`; exec of open/launchctl/osascript/automator/
  shortcuts denied. A darwin test runs the escape five ways and a control under the old
  profile proves the test escapes without the fix. Doctor reports macOS validation as a
  best-effort WARN. **Residual risk:** the profile is still allow-default with denials,
  so other vectors may exist; the server (bwrap via `check-worker`) is the supported
  sandbox.
- **I1, commit-graph substitution.** A worker could plant `.git/objects/info/commit-graph`
  so Core's diff, the agent-config gate and the reviewer saw a different tree from the
  one pushed (confirmed on git 2.54). Fix `c85c015`: `core.commitGraph=false` in the
  central git config (`_SAFE`, `READONLY_GIT_CONFIG` pair 4, `BUILD_GIT_CONFIG` pair 3),
  so every daemon and agent git call inherits it; freeze runs `rev-list --objects
  --verify-objects` and refuses a mismatch as an `objects` fix-up. A test plants a
  commit-graph and shows the diff, gate, check checkout, reviewer diff and pushed tree
  agree. The reviewer had not line-checked the git calls outside publication and core
  steps; the fix agent listed them: everything goes through `_SAFE` or the pinned envs,
  and `review.py`, `snapshot.py` and `web/workflow_api.py` make no git calls.
- **I2, orchestrator authority in non-user wakes.** Fix `963ae17`: enforced in the tools,
  not the prompt. A routine wake allows only `status`, `answer_question`,
  `escalate_question`, `reply_to_user`; `create_task(start=True)`, `start_run` and
  `close_task` on a delivery need a user-message wake; `answer_question` only in that
  question's wake or a user wake; a call outside any wake is refused.
- **I3, Linux laptop bwrap.** Fix `aca2f42`: `--unshare-ipc`, a tmpfs over
  `/run/user/<uid>`, `/dev/null` over docker/containerd/podman sockets, and a separate
  `validation.linux_network` opt-in (an existing `macos_network` never opens Linux).
  Argv-level tests only (no Linux host here).
- **I4, process environment reads on macOS.** No SBPL filter blocks
  `sysctl(KERN_PROCARGS2)` for another process (probed), so a check can read the
  daemon's launch environment. Fix `5385f9f`: optional `telegram_token_file`
  (regular, not a symlink, owner-only; refused otherwise), denied to the sandbox.
  **Residual risk:** `GOOGLE_CLIENT_SECRET` and the VAPID key in the environment have the
  same exposure on a macOS laptop.
- **Minors** (`963ae17`, `084c614`, `16b68e7`, `c85c015`): M1 PR reconciliation also
  lists our own PRs outside the author search (search lag caused a spurious `pr_failed`);
  M2 review steps get no `ask_orchestrator`; M3 the snapshot carries routine question ids
  only, no worker text; M4 the duplicate-delivery guard matches any status, an empty
  message id starts nothing; M6 a Claude step whose `.mcp.json` declares
  `switchboard_worker` (or is unreadable) gets no routine tool; M7 remote calls refuse
  `url.*`, `http.*`, `credential.*`, `include*` keys in the repo's `.git/config` (doctor
  names them); M9 `check-worker`'s mkdir runs inside bwrap; M10 timed-out macOS check
  children are found by an `SB_CHECK_ID` marker and killed (a child that scrubs its
  environment escapes this; the server relies on the wrapper timeout); M11
  `advice.graftFileDeprecated=false`, `worktree prune`/`branch --list` without global
  config.
- **Accepted risks.** M7: on a laptop a Codex build run can still write `.git/config` and
  hooks (no separate OS user); mitigated as above plus `hooksPath=/dev/null`,
  `fsmonitor=false`, `commitGraph=false` on every daemon call. M8: the agent-config gate
  misses files imported through `CLAUDE.md` `@path` and edits through a symlink that
  already existed at base; the reviewer still sees the full diff. Left for M4b/M5.
- **Deploy.** Reinstall sudoers **before** the daemon: `env_keep` gains
  `GIT_CONFIG_KEY_6`/`VALUE_6` (24 `GIT_*` names); `codex-worker` admits 1 to 7 pairs and
  `core.commitGraph=false`; `check-worker.sb` is the new profile.
- Tests changed on purpose: pin pair counts and positions; direct tool-call fixtures run
  in a user wake (`user_wake_context()`); snapshot tests expect no question text; "Linux
  needs no network opt-in" became "needs `linux_network`"; the macOS exact-env test allows
  `SB_CHECK_ID`. Artifacts regenerated: `m4_routine` (Codex routine scenarios use a Codex
  planner since reviewers lost the tool) and `m3b_flow` (the new pin).

### Product, API, UI and docs: ready with fixes

The reviewer migrated a real M3c database (rows intact, queued tasks and pending
questions still work) and checked every operator decision against the code. Fixes on
`m4-final-product` (`929a33e`..`937bf83`, merged `539392f`):

- **I1** `test_m4_routine` failed when the Codex review finished before the test waited
  for `running`: the test now waits for a started review step (`929a33e`).
- **I2** a step waiting for capacity flipped `waiting_capacity -> pending -> back` on
  every pump, writing an event each time (about 52k per delivery over a 3-day weekly
  cooldown). `start_waiting_step` now checks pickability and a free slot without writing;
  1000 pumps add 0 events (new step "1b" in `m4_capacity`). The task detail carries the
  newest 500 timeline events with `delivery.events_truncated` (`e19b94b`).
- **I3** `switchboard task add --mode deliver` made a plain build task with no gate,
  review or PR; it now exits 2 before writing (`ad36c05`).
- **I4** long paths in the cap card overflowed a phone by 1463 px; they wrap, with a new
  Playwright check (`fae8e61`).
- **Minors:** plan page Cancel with confirmation, a single stale banner, the gate link
  shows the latest version (`433ef0f`); one action-label table
  (`channels/action_labels.json`) for Telegram and the dashboard, `publish_anyway`
  confirmed, https-only PR links (`ba49d6f`); "PR opened (draft)" for draft repos
  (`4882cf4`); cap wording per source with plurals, validation drafts headed
  "Unresolved validation failures" (`2144aa8`); the admission refusal names `switchboard
  account login ALIAS`, the Ctrl-C test runs only in the foreground of a terminal, an
  explicit `is_error` pin in the persona tools test (`98e2de7`).
- Artifacts changed and why: `m4_capacity` (step 1b), `m4_cap` (labels, detail sentence,
  draft heading), `m4_agent_config` (detail sentence), `m4_admission` (fix line),
  `m4_delivery` ("PR opened (draft)").

### Not done

- `tests/live/test_m4_live.py` was not written and no live test ran (no provider quota
  spent). The live checklist is in the M4 PR body.
- `ruff format --check` is still not clean for pre-existing files.

## Post-implementation cleanup proposal

The operator's standing rule: propose what to delete, delete only after approval. Nothing
below has been deleted.

- `workflow/prompting.py`: the `out_dir_rel` `ImportError` fallback (marked UNUSED).
- `doctor._delivery_sandbox`'s `ImportError` branch ("not built: this switchboard has no
  validation sandbox") and the engine's "not built in this daemon" plug-in fallbacks: every
  plug-in is built now (keep them if M4L/M4b still plug in late).
- The merged task branches (`m4-t1`..`m4-t25`, `m4-t1-fixes`, `m4-w1b-fixes`) and their
  worktrees, and the session scratchpad (briefing, controller notes).
