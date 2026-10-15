# Switchboard Phase 4 (better reviews and builders) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fewer correction cycles and stronger reviews, with every prompt change measured by the Phase 3 evals, and parallel plans so that big work runs as one delivery:
- The Builder sees what the reviewer will hold it to, follows turn discipline, and works from a sharper plan. Corrections can run on a cheaper persona.
- Review mechanics move into Core: code-only triage, a `checked` list covering every checklist item, a refutation pass, a post-filter and a forced coverage pass.
- A Core guard stops agents from ending a turn on "shall I...?".
- An approved plan can declare tasks. Core runs them as parallel child deliveries, merges them into one integration branch, gates each wave, and publishes exactly one PR.
- The PR reviewer bot, opt-in auto-merge and an optional pre-submit critic close out 002a and 015 W8.

**Architecture:** Everything lands in the existing daemon. Prompt work ships as new `-v2` templates; `-v1` files stay byte-identical. Review passes are extra turns in the same review session, driven by Core through `RunManager.send` (the pattern output follow-ups already use). The pass number is kept in `step.input`. Parallel plans are a new long-running Core step `execute` in M4's delivery recipe, placed between `plan_gate` and `freeze`. Each plan task is a child delivery (`tasks.parent_id`) that ends in `integrate` instead of `publish`. Core merges with `git merge-tree` and `commit-tree`. The parent's own branch is the integration branch, so M4's freeze → validate → review → publish produces the one PR unchanged. Readiness and waves are derived from the dependency edges and never stored.

**Tech Stack:** Python 3.13 + uv, SQLite (`sb/core/migrations.py`), pydantic, FastAPI, React + Vite web-ui with Playwright, pytest E2E worlds, `switchboard eval` (Phase 3).

**Spec:**
- The roadmap's Phase 4 section and items 015 (W1–W8), CC4, CC8, 013, the 016 salvage rows and 002a (formerly P2.6), on branch `switchboard-p5a`: `docs/superpowers/followups/README.md`.
- The roadmap plan's P4.1–P4.7 lines: [`2026-10-13-switchboard-roadmap-plan.md`](2026-10-13-switchboard-roadmap-plan.md).
- Drafts: [015 draft](followups/2026-10-07-followup-015-port-harness-prompts-draft.md) (its §4 is the design for W1–W7, with the open questions answered in Decisions below), [013 summary](followups/2026-10-07-followup-013-parallel-plan-execution-summary.md), [002 summary](followups/2026-10-07-followup-002-deferred-from-m4-summary.md).
- Research: [control-center review](../research/reports/2026-10-13-control-center-review.md) (CC4, CC8, and the lesson "measure before adding context"), and the [T3 Code review](../research/reports/2026-10-14-t3code-review.md) (T5 and T9 are not taken; see D33).
- Harness reference files under `docs/superpowers/reference/harness/` (the merge incident model for D31, and the 315, 477 and 280 docs for Tasks 11, 12 and 14).

Paths: `sb/` = `switchboard/src/switchboard/`, `tests/` = `switchboard/tests/`, `web-ui/` = `switchboard/web-ui/`. Line numbers below are from `main` at `efaf188d` and move once 2b, 2c, 2e and 5a merge; search for the named symbol.

## Global Constraints

- **Starts after 2b, 2c, 2e and 5a are merged to `main`.** The branch is `switchboard-p4`, and task worktrees are `p4-t<n>`.
- **Testing (AGENTS.md):** E2E first. Every task's test is a scenario in `P4World` (`tests/e2e/p4_harness.py`, built in Task 2, which extends M4's `World` and `Agents`). Each scenario writes a deterministic `tests/e2e/artifacts/p4_<name>.e2e.json` and compares it with the committed file. Its docstring lists the failure modes first. A pure function may get a table test, written **before** its code. No unit tests written after code.
- **Commands (from `switchboard/`):** `uv run pytest -q tests/e2e/<file>.py`, `uv run ruff check .`. Artifacts: `SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest -q tests/e2e/<file>.py`. Web: `pnpm test`, `pnpm build`, `pnpm e2e`. The controller runs the full `uv run pytest -q` once per wave.
- **Eval gate (AGENTS.md review checklist):** any task that touches the set's `gate_paths` ends with an **Eval step**:
  1. `switchboard eval run --kind <delivery|review> --split dev --max-usd 20 --yes` on the task branch;
  2. `switchboard eval report RUN --against $B0` (B0 is Task 1's baseline for that kind);
  3. `switchboard eval cite RUN --against $B0`, with the block pasted into the execution record under the task. The Phase 4 PR description collects all of them.

  A label of **worse** blocks the merge (D2).
- **Rules every prompt port keeps (015).** A change that weakens any of these is rejected:
  - Untrusted text goes in `<<<DATA label: ...>>>` fences after Core's instructions (`prompting.fence`).
  - Agent output is Core-validated.
  - A verdict carries the full binding (`repository`, `branch`, `reviewed_sha`, `base_sha`, `evidence_digest`, `step_id`).
  - The reviewer is a fresh, read-only session on another account.
  - Receipts are Core's.
  - No web tools and no `Task` subagents.
  - The Builder never pushes.
- **Templates:** never edit a `-v1` file (Task 2 pins their sha256). The restart path depends on the `plan` and `criteria` fence labels, which keep their exact names.
- **Helpers (2c):** reviewers, the critic and wave reviews never get `request_agent`. Their tool profiles stay read-only.
- **Operator text:** Core values only (`agent_title`), never a raw task or PR title.
- **Doctor:** every WARN or FAIL line ends with `; fix: …`.
- **Config:** new models use `extra="forbid"`; repo paths go through `_relative_inside`; anything read from the repo is read at a trusted SHA (`base_sha` or `start_sha`), never at the candidate.
- **Migrations:** additive, numbered in **merge order**, because `migrate` applies by `user_version` and a lower number merged later would be skipped:
  - **20** Task 11 (`validations.scope`, `validations.reused_from`);
  - **21** Task 13 (`verdicts.checked_json`, `verdicts.dropped_json`, `verdicts.pipeline`);
  - **22** Task 16 (`plans`, `plan_tasks`, `plan_gates`);
  - **23** Task 21 (`merge_ops`).
- **Fences:** `# P4 Task <n>` … `# end P4 Task <n>` on every shared-file edit. The hot files are `engine.py`, `agent_steps.py`, `prompting.py`, `config.py`, `doctor.py`, `web/api.py`, `web/models.py`, `core/runs.py` and `security/rule_of_two.py`.
- **Single writer:** every write goes through `Core.tx()`; IO runs in `asyncio.to_thread`.
- **Defaults:** every behaviour change that has not yet been measured ships **off** or as the current behaviour. Task 24 flips defaults only on eval evidence.

## Review Focus

1. **A step that crosses the template switch.** A build or review that started on `-v1` and is then retried, restarted after a stall, or adopted after a daemon restart must recompose as `-v2`. The `plan` and `criteria` fences must stay, and the recorded `template_sha256` must match the text that was sent. Pinned in Task 2 (`test_restart_across_template_upgrade`).
2. **A candidate that weakens its own review.** It edits `docs/review-checklist.md`, a target document, `review.risk_paths` targets, the validation safety map or `.gitattributes`. Expected: each is read at `base_sha` or `start_sha`, so the edit has no effect on this delivery. Pinned in Task 7 (`test_builder_checklist_from_start_sha`), Task 9 (`test_target_doc_from_base`), Task 11 (`test_safety_map_from_base`) and Task 16 (`test_gitattributes_cannot_merge_union`).
3. **A multi-pass review interrupted part-way.** The daemon restarts or the session dies between the draft and the refutation, or the reviewer writes the final verdict without the refutation. Expected: the pass is durable in `step.input`, the restart resumes at the right pass, there are never more than 3 passes, and the accepted verdict is always the post-filtered one. Pinned in Task 15 (`test_refute_pass_survives_restart`).
4. **A parallel plan that merges wrongly.** Two tasks change one file, a worker moves the integration ref, or a child is cancelled after its dependants started. Expected: a conflict that is not append-only goes back to a builder, the integration head comes from the DB and never from a ref, and dependants of a cancelled task wait and ask. Pinned in Task 16 (`test_conflict_goes_to_builder`, `test_integration_head_not_from_ref`) and Task 17 (`test_cancelled_dependency_asks`).
5. **The stop guard firing on a good turn.** A turn that ends on a quoted question, or a valid output followed by a harmless "?", must be nudged at most once per run, and the step must then proceed exactly as without the guard. Pinned in Task 4 (`test_stop_guard_once`).

---

## Decisions (made for this plan; change any)

| # | Question | Pick | Cost if wrong |
| --- | --- | --- | --- |
| D1 | There is no eval set yet (`switchboard/evals/set.yaml` is missing on main) | Task 1 builds one if the operator hasn't by then (L-P3). It harvests harness-app, accepts every scoreable candidate, holds out every third by sorted id, and runs a baseline B0 plus an A/A rerun for each kind | About $80 of quota, and a set the operator did not hand-pick |
| D2 | When does a gated task merge? | When its label against B0 is not **worse**. "Insufficient evidence" is allowed and recorded. Default flips (Task 24) need **better**, or **no clear change** at a lower median cost | A small regression hidden in the noise ships. The noise floor in each report shows how big that could be |
| D3 | Eval runs per task or per wave? | Per task for prompt and persona changes (Tasks 7, 8, 9, 10, 13+15 as one, 18, 22). Harness-only tasks (11, 12, 14, 16, 17, 19) share one delivery eval at the wave D and wave F gates | A harness regression is found a wave late |
| D4 | Template versioning | Task 2 creates every `-v2` as a byte copy of its `-v1` and switches the composers. Owning tasks then change the `-v2` content. In-flight runs keep their composed text; retries and restarts recompose with `-v2` | none known |
| D5 | Builder checklist (015 OQ1) | The full checklist, read at `wf.start_sha` with the same 20 KB cap (`CHECKLIST_CAP`). Initial builds and corrections get it; fix-ups do not | A larger prompt per build. The starter list is about 2 KB |
| D6 | Who sees the skipped-cases statement? (015 OQ2) | Only the Builder writes it, in `build.json` `summary_plain`. The first review never sees it (anchoring), so W6's "reviewed on that basis" line is dropped | The reviewer re-flags a case that was skipped on purpose: one extra cycle |
| D7 | The `fix` slot default (015 OQ2), and the tiers | No `fix` key means the Builder persona. Seeds keep `model: null`, and the Planner does not get Fable by default. Doctor INFO and the docs recommend the tiers. Task 10 measures a Sonnet fix persona and records the result without flipping | Savings arrive only after the operator acts |
| D8 | The routine-question model | A flat setting `orchestrator_routine_model: str \| None = None`; None means `orchestrator_model` | none |
| D9 | Starter checklist (015 OQ3) | For this repo only, plus a commented example in `config.example/`. At most 40 lines | Other repos start empty |
| D10 | Target documents | Reviewers only (delivery and stack), not the Builder. At most 5 paths, 20 KB each | The Builder misses a spec it could have read; it has the plan |
| D11 | CC8 placement | A Core turn-end guard in `RunManager.turn_finished` that works for both runtimes. Not an SDK hook: agents never register hooks. It fires once per run, and only for workflow step runs. There is no "away from keyboard" mode because none exists; deliveries are unattended anyway | One extra turn on a false positive |
| D12 | CC4 scope | First reviews of deliveries use `switchboard.verdict/2` under `review.pipeline: checked` (per repo, default `classic`). Re-reviews keep `verdict/1` and the prior-set scope. Stack reviews get it in Task 18 | Re-reviews miss new coverage. They are scoped to the delta by design |
| D13 | Checklist item ids | Core numbers each top-level `- ` bullet of the chosen checklists `c1..cN` in reading order, at most 60. Nested bullets belong to their parent | Reordering a checklist renumbers it; ids are per review, never stored across reviews |
| D14 | Triage buckets | `migration`, `state`, `security`, `prompt`, `ui`, `docs`, `tests`, from built-in globs. A repo may override them with `review.risk_paths` and add `review.checklists: {bucket: path}` | Wrong globs pick the wrong checklists. Built-in defaults are tested on this repo's tree |
| D15 | CC4 severity words | "high" = `Critical`, "medium" = `Important`. Below 0.5 confidence, or refuted, the finding moves to `dropped` (kept and shown, never deleted). A `Critical` with `proof: none` is capped at `Important` | A true finding dropped at 0.45. It stays visible on the dashboard |
| D16 | Pass budget | Draft, then refute (only when there are draft findings), then one forced coverage pass (only when there are zero findings and items not reached). At most 3 turns. Output retries are counted separately | none known |
| D17 | 013 rollout | `plans.enabled: false` by default. Width is `min(plans.max_width (3), max_concurrent_runs)`. A plan on the LangGraph executor runs as a single build (tasks ignored, with a note on the gate) | LangGraph users get no parallel plans |
| D18 | The 013 shape | `execute` is a new Core step in M4's recipe (`plan_gate` approve → `execute` when the plan has ≥ 2 tasks). The parent's `wf.branch` is the integration branch. Children are `deliver` workflows with `finish: integrate` | none known |
| D19 | Merge rules | `merge-tree --write-tree` with repo attributes switched off. Refuse while `.git/info/attributes` is non-empty or a merged tree sets a `merge=` attribute. An append-only conflict at one spot keeps both blocks (dependency order, then task key). Any other conflict sends the child a `conflicts` fix-up onto the integration head, and it is checked and reviewed again | One more builder turn for conflicts a human would call trivial |
| D20 | A failed wave gate | Pause new starts and merges, and ask `fix` (a fix-up child whose packets are the gate receipts), `retry_gate` or `cancel` | Merges that would have been safe wait |
| D21 | What a wave is | A dependency level, used for gates only. A task starts as soon as its own dependencies have merged | none |
| D22 | Two independent tasks owning one file | Core refuses the plan output with a follow-up to the planner: add a dependency or merge the slices | One planner turn |
| D23 | Wave reviews | A read-only review of the merged wave, run beside the next wave's builds. Its findings are notes fenced into the final review (`wave_notes_untrusted`), never packets | A defect is fixed late, in the final correction cycle |
| D24 | Light checks (016 row 315) | `scope: task\|gate\|both`, plus `select: changed_tests` and a `validation.safety_map`. Any gap means the full command. No testmon (it needs instrumentation in the sandbox) | Light checks are less light |
| D25 | Evidence reuse (315) | A passed validation on the same `tree_sha` and `config_digest` is reused by a later validate of type full. Receipts are referenced (`reused_from`), never copied | none known |
| D26 | Host pressure (016 row 477) | Available-memory share from `/proc/meminfo` (Linux) or `vm_stat` + `hw.memsize` (macOS). Yellow under 20%, red under 10%. It worsens at once and relaxes after 3 calm samples. Yellow and red hold **new** run starts (all kinds) and never kill. An unknown reading counts as green, with a doctor WARN | Bad thresholds stall work. They are settings |
| D27 | Heavy-command permit | Validation commands with `heavy: true` (the default for `scope: gate\|both`) take a host-wide permit, `validation.heavy_permits` (default 1). Agents' own commands cannot be gated without the tool gateway (012) | Agent-run test suites still overlap |
| D28 | `hygiene()` (016) | Applies to Switchboard's own prose in PR bodies and notices. It leaves code spans, fenced blocks, URLs and `path:line` alone | A glossary miss leaves internal jargon |
| D29 | 002a PR reviewer bot | A 5-minute job finds review requests for the operator's login on registered repos and creates a **draft** one-PR stack review (the operator taps Start). Posting to GitHub needs `review_bot.post: true` **and** a "Post to GitHub" tap per review, as one `COMMENT` review (never approve or request changes) | One more tap |
| D30 | 002a reviewer-fix | **Not built.** 015's rule says the reviewer stays read-only. W5's cheap `fix` persona covers the same cost | Trivial findings still cost a correction cycle |
| D31 | 002a auto-merge | Built **off** per repo (`publish.auto_merge: false`). Only Switchboard's own delivery PRs, and only when the head has an approved verdict, its required CI is green, no human thread is unresolved (2a watcher) and the head is unchanged. Follows the Harness incident model: `attempted` is recorded before the call, an unknown result is reconciled from GitHub, nothing is retried blind | An unwanted merge once it is turned on. Doctor warns while history is under 20 delivered PRs |
| D32 | 015 W8 critic | Task 22 starts with a go/no-go from data: build only if the median `cycles_used` is ≥ 2 or correction spend is ≥ 30% of delivery spend over the last 30 days (work report) or in B0. If neither holds, the task records "not built: evidence" and stops. If it is built, it is off by default | The critic waits even if it would help |
| D33 | T3 Code T5 (per-turn checkpoints) and T9 (viewed marks) | Not in Phase 4; Phase 4's table does not list them | none |
| D34 | Naming | Fence `# P4 Task <n>`, artifacts `p4_*.e2e.json`, world `P4World` | none |
| D35 | PR shape | One Phase 4 PR from `switchboard-p4`, like Phases 2a and 3. It may be split into 4a (reviews and builders) and 4b (parallel plans) at the end if the diff is too big to review | none |

## File map

| File | Task |
| --- | --- |
| `switchboard/evals/set.yaml`, `switchboard/evals/tasks/**` (if absent), execution record | 1 |
| `tests/e2e/p4_harness.py`, `sb/workflow/prompts/*-v2.md` (copies), `sb/workflow/prompting.py`, `sb/workflow/stack/prompts.py`, `tests/e2e/test_p4_templates.py` | 2 |
| `docs/review-checklist.md`, `switchboard/config.example/review-checklist.example.md`, `config.example/repos.yaml` | 3 |
| `sb/core/stop_guard.py`, `sb/core/runs.py` (`turn_finished`), `sb/workflow/prompts/stopguard-v1.md`, `sb/config.py` | 4 |
| `sb/orchestrator/prompt.py` | 5 |
| `sb/workflow/hygiene.py`, `sb/workflow/body.py`, `sb/prwatch/notices.py` | 6 |
| `build-v2.md`, `correction-v2.md`, `fixup-v2.md`, `prompting.build_prompt/correction_prompt`, `agent_steps._git_facts`, `rule_of_two.py` | 7 |
| `plan-v2.md`, `revision-v2.md` | 8 |
| `review-v2.md`, `rereview-v2.md`, `stackpr-v2.md`, `stackcombined-v2.md`, `config.ReviewConfig`, `doctor.py`, `web/models.py` | 9 |
| `engine.PERSONA_SLOT` / `persona_slot`, `intake.DeliveryPersonas`, `web/models.py`, `web/api.py`, `web/workflow_api.py`, `orchestrator/tools.py`, `orchestrator/claude_brain.py`, `config.py`, `doctor.py`, web-ui Deliver picker | 10 |
| `config.ValidationCommand/ValidationConfig`, `sb/workflow/selection.py`, `core_steps.ValidateStep`, migration 20 | 11 |
| `sb/core/pressure.py`, `sb/core/permits.py`, `core/runs.py` (admission), `workflow/validation.py`, `doctor.py` | 12 |
| `sb/workflow/triage.py`, `sb/workflow/checklist.py`, `schemas.VerdictV2`, `review-v3.md`, `review.check_verdict_v2`, `core_steps.accept_verdict`, migration 21 | 13 |
| `schemas.PlanV2`, `sb/plans/graph.py`, `plan-v3.md`, `revision-v3.md`, `agent_steps.read` (plan), plan gate text, `config.PlansSettings` | 14 |
| `sb/workflow/review_passes.py`, `refute-v1.md`, `coverage-v1.md`, `agent_steps.read` (review), `evals/review/replay.py` | 15 |
| `sb/plans/{store,merge,children}.py`, `engine.RECIPE` / `CORE_KINDS` / `STEP_RUNNERS`, `sb/plans/execute.py`, migration 22 | 16 |
| `sb/plans/scheduler.py`, `sb/plans/gate.py`, `sb/plans/as_built.py`, `build-v2`'s `as_built_untrusted` fence | 17 |
| `stackpr-v3.md`, `stackcombined-v3.md`, `schemas.StackVerdictV2`, `stack/verdicts.py`, `stack/steps.py` | 18 |
| `sb/plans/wave_review.py`, `wavereview-v1.md`, `report/model.py`, `execute.py` (finish) | 19 |
| `sb/reviewbot/{job,post}.py`, `prwatch/gh_reads.py` (allowlist), `web/api.py`, Telegram buttons | 20 |
| `sb/publish/automerge.py`, migration 23, `config.PublishConfig`, `doctor.py` | 21 |
| `engine` step `critique`, `schemas.CritiqueOut`, `critique-v1.md`, `personas_seed.yaml` (`critic`) | 22 |
| `web-ui/src/pages/PlanPage.tsx`, `web-ui/src/components/PlanGraph.tsx`, `DeliveryStages.tsx` | 23 |
| `HOW-IT-WORKS.md`, `README.md`, `CHANGELOG.md`, `AGENTS.md`, roadmap README, execution record, defaults | 24 |

## Waves

| Wave | Tasks (dependencies) | Runs in parallel |
| --- | --- | --- |
| A | 1, 2, 3, 4, 5, 6 | all |
| B | 7 (2, 3), 8 (2), 9 (2), 10 (2), 11, 12 | all |
| C | 13 (9, 3), 14 (8) | both |
| D | 15 (13), 16 (14, 11) | both. **Gate:** one delivery eval for the harness tasks 11, 12, 14 |
| E | 17 (16, 11, 12), 18 (15) | both |
| F | 19 (17), 20 (18), 21 (2a watcher only), 22 (15, 7) | all. Task 21 merges last in the wave (migration 23) |
| G | 23 (19), 24 (all) | 23, then 24 |

**Shared-file hot spots and owners within a wave:**
- Wave B: `prompting.py` is edited by Tasks 7, 9 and 10. Each fences its own composer.
- Wave B: `config.py` is edited by 9, 10, 11 and 12. Each appends its own fenced block.
- Wave B: `agent_steps._git_facts` is edited by Tasks 7 and 9. Task 7 introduces `GitFacts` and merges first; Task 9 appends the `target_docs` read.
- Wave D: `agent_steps.read` is edited by Task 15 (review) only. Task 14 lands its plan-read change in wave C.
- Wave D: `engine.py` is edited by Task 16 only.

**Sizes and weights:** T1 M, T2 M, T3 S, T4 M, T5 S, T6 S, T7 M, T8 S, T9 M, T10 M, T11 M, T12 M, T13 L, T14 M, T15 L, T16 L, T17 L, T18 M, T19 M, T20 M, T21 M, T22 M (or S if no-go), T23 M, T24 M. Weights: S = 1, M = 2, L = 4, giving 52, plus 4 for the final review: **56**.

---

### Task 1: Eval baseline and the gate procedure (controller)

**Files:**
- Create (only if absent): `switchboard/evals/set.yaml`, `switchboard/evals/tasks/**`
- Modify: `docs/superpowers/plans/2026-10-15-switchboard-p4-execution.md` (created here)

**Interfaces:**
- Produces: the run ids `B0_delivery`, `B0_review`, `AA_delivery` and `AA_review`, recorded in the execution record. Every Eval step uses them as `$B0`.
- `set.yaml` `gate_paths` (if this task creates it):
  - `switchboard/src/switchboard/workflow/prompts/**`
  - `switchboard/src/switchboard/workflow/prompting.py`
  - `switchboard/src/switchboard/workflow/stack/prompts.py`
  - `switchboard/src/switchboard/personas_seed.yaml`
  - `switchboard/src/switchboard/orchestrator/prompt.py`
  - `switchboard/src/switchboard/workflow/{review,agent_steps,core_steps,engine}.py`
  - `switchboard/src/switchboard/workflow/review_passes.py`, `triage.py` and `checklist.py`
  - `switchboard/src/switchboard/plans/**`

- [ ] **Step 1:** If L-P3 already produced a set and a baseline, record their ids and skip to Step 5.
- [ ] **Step 2:** From `switchboard/` on the merged `main`, run `uv run switchboard eval harvest --repo harness-app --since 180d --limit 60`. Then run `eval accept` for every candidate that `harvest-report.md` lists as scoreable. Expected: ≥ 10 delivery and ≥ 10 review tasks. If there are fewer, record "insufficient set" and continue: every later label will read "insufficient evidence", which D2 allows.
- [ ] **Step 3:** Set `split: held_out` on every third task by sorted id, then run `eval freeze` and `eval check`. Expected: exit 0.
- [ ] **Step 4:** Run `eval run --kind delivery --split dev --max-usd 20 --yes` twice (B0, then the A/A run), and the same with `--kind review`. Then run `eval report AA --against B0`. Expected: "no clear change" or "insufficient evidence" for both kinds.
- [ ] **Step 5:** Write the execution record header: the four run ids, the noise floor lines and the D2 rule. Commit with `docs(switchboard): P4 Task 1 eval baseline`.

### Task 2: `P4World`, `-v2` template copies and `-v1` pins

**Files:**
- Create: `tests/e2e/p4_harness.py`, `tests/e2e/test_p4_templates.py`, and `sb/workflow/prompts/{plan,revision,build,correction,fixup,review,rereview,stackpr,stackcombined}-v2.md` (byte copies of `-v1`)
- Modify: `sb/workflow/prompting.py`, `sb/workflow/stack/prompts.py`

**Interfaces:**
- `prompting.TEMPLATES: dict[str, str]` maps each role to its current template name, for example `{"plan": "plan-v2", "build": "build-v2", ...}`. Every composer reads its name from it. Later tasks bump entries, each in its own fence.
- `prompting.V1_SHA256: dict[str, str]`: the sha256 of every `-v1` file at `efaf188d`.
- `P4World(tmp_path, monkeypatch, **config_over)`: an M4 `World` with these helpers:
  - `repo_file(path, text)` commits to the fixture repo's default branch, so the change is visible at `base_sha`;
  - `prompt_of(run) -> str` is the prompt the fake runtime received;
  - `template_of(step) -> (name, sha256)`;
  - `eval_note(name)`, a no-op marker that keeps artifact keys stable.

- [ ] **Step 1: Write the failing scenarios.**
  - `test_v1_files_are_frozen`: for each name in `V1_SHA256`, `load(name).sha256 == V1_SHA256[name]`.
  - `test_steps_record_v2`: a full delivery (plan → build → review → PR) records `-v2` names, and each `template_sha256 == load(name).sha256`.
  - `test_restart_across_template_upgrade`: a build started with `TEMPLATES["build"]="build-v1"` is monkeypatched to `build-v2` and stalls. The restart prompt names `build-v2` and keeps the `plan` and `criteria` fences (Review Focus 1).

  Artifact: `p4_templates`.
- [ ] **Step 2:** Run `uv run pytest -q tests/e2e/test_p4_templates.py`. Expected: FAIL (`TEMPLATES` is undefined).
- [ ] **Step 3:** Copy the nine `-v1` files to `-v2`, add `TEMPLATES` and `V1_SHA256`, and route every composer and the two stack composers through `TEMPLATES`. Update the existing contract-phrase tests (`tests/test_prompting.py`, `tests/test_stack_prompts.py`) to load the `-v2` names.
- [ ] **Step 4:** Regenerate the artifacts, then run `uv run pytest -q tests/e2e/test_p4_templates.py tests/test_prompting.py tests/test_stack_prompts.py tests/e2e/test_m4_restart_steps.py` and `uv run ruff check .`. Expected: PASS. M4 artifacts that embed template names change only in those names (review each diff before regenerating).
- [ ] **Step 5: Eval step (delivery):** expect "no clear change", since the content is identical. Commit with `feat(switchboard): P4 Task 2 v2 templates and P4World`.

### Task 3: Starter review checklist (015 W2)

**Files:**
- Create: `docs/review-checklist.md`, `switchboard/config.example/review-checklist.example.md`
- Modify: `switchboard/config.example/repos.yaml` (a commented `review.checklist:` line)

**Interfaces:**
- Produces: a checklist with at most 40 lines, written as top-level `- ` bullets (Task 13 numbers these, D13). It contains the twelve classes in 015 W2, in order:
  1. A rename is applied everywhere (grep the old spelling).
  2. New durable state only when nothing existing derives the signal.
  3. Reuse the existing typed helper.
  4. A refusal names the command that really clears it.
  5. One shared check, not two (launch vs retry).
  6. Sibling writes go in one transaction.
  7. Tests change in the same candidate.
  8. The lifecycle doc is updated when a state, refusal or command changes.
  9. A rollback reuses the forward path.
  10. A gate on one path is on every equivalent path.
  11. A cache is invalidated on every mutation.
  12. An accepted gap gets a named follow-up.

  It ends with four worked examples, as nested bullets under one final item: identity by timestamp; a delete keyed on the pair only; an authorizing row checked outside the compare-and-set; insert-or-ignore reporting success.

- [ ] **Step 1: Write the failing scenario.** `tests/e2e/test_p4_checklist.py::test_starter_checklist_reaches_review`: P4World with `review.checklist: docs/review-checklist.md` and the file committed at base. The review prompt's `checklist` fence equals the file. Its top-level bullet count is 13 and its line count is ≤ 40. Artifact: `p4_checklist`.
- [ ] **Step 2:** Run it. Expected: FAIL (the file is missing).
- [ ] **Step 3:** Write the two files and the `repos.yaml` comment.
- [ ] **Step 4:** Run it and ruff. Expected: PASS.
- [ ] **Step 5:** Commit with `docs(switchboard): P4 Task 3 starter review checklist`. No Eval step: the file is not under `gate_paths`. The operator turns it on in their own `repos.yaml`.

### Task 4: Stop guard, no "shall I...?" (CC8)

**Files:**
- Create: `sb/core/stop_guard.py`, `sb/workflow/prompts/stopguard-v1.md`, `tests/test_stop_guard_table.py` (a pure-function table test, written first), `tests/e2e/test_p4_stop_guard.py`
- Modify: `sb/core/runs.py` (`RunManager.turn_finished`), `sb/config.py` (`DeliverySettings.stop_guard: bool = True`)

**Interfaces:**
- `stop_guard.ends_unresolved(text: str) -> Literal["question", "offer"] | None`. It looks at the last non-empty paragraph, with code fences and `> ` quotes removed:
  - `"question"` when it ends with `?` and contains an offer to the operator (`shall i|should i|do you want|would you like|want me to|let me know if|which would you prefer`);
  - `"offer"` when it proposes work in the conditional (`i recommend|i suggest|i could|we could|next step would be|if you want, i`) and is not followed by a sentence in the past tense ("I did", "done", "added");
  - `None` otherwise.
- `turn_finished(run_id, summary)` gains a guard before `_notify("run_idle")`. It acts only when all of these hold: the run has a `step_id`, it is not a helper child (2c), `settings.delivery.stop_guard` is on, no `run.stop_guard` event exists for this run, and `ends_unresolved(summary)` is not None. Then it records the event `run.stop_guard {reason}`, sends `compose("stopguard-v1", {"out_dir": ...}, [])` with `source="switchboard"`, and returns without notifying idle.
- The text of `stopguard-v1.md` (fixed Core text): "Your turn ended on a question or an offer. No one will answer it: decide. If the work is in the approved plan, do it now. Otherwise record it as a risk or note in your output file. Then end your turn with one sentence naming your output file."

- [ ] **Step 1: Write the table test first.** At least 12 rows: real offers; a quoted question in a code fence or `>` quote (None); "Done. Should I...?" after a past-tense summary ("offer" only when the question is the last paragraph); an empty text (None); a non-English question (None, documented).
- [ ] **Step 2: Write the failing scenario.** `test_stop_guard_once`:
  - a build turn ends with "Shall I also add tests?": exactly one nudge is sent, and the run is not read until the next turn;
  - the next turn ends with the same text: no second nudge, and the output is read normally;
  - a manual (non-step) run is never nudged;
  - `stop_guard: false` means no nudge;
  - a restart between the event and the send leaves the run idle, and the engine reads its output.

  Artifact: `p4_stop_guard` (Review Focus 5).
- [ ] **Step 3:** Run both. Expected: FAIL.
- [ ] **Step 4:** Implement `ends_unresolved`, the guard and the template.
- [ ] **Step 5:** Run both, plus `tests/e2e/test_m4_delivery.py` and `tests/e2e/test_m4r_hang.py` (guard and heartbeat must not interact). Expected: PASS.
- [ ] **Step 6: Eval step (delivery).** Commit with `feat(switchboard): P4 Task 4 stop guard (CC8)`.

### Task 5: Orchestrator sequencing and structured escalation (015 W7)

**Files:**
- Modify: `sb/orchestrator/prompt.py`
- Test: `tests/e2e/test_p4_orchestrator_prompt.py`

**Interfaces:**
- `_PROMPT` gains one bullet after the create-tasks bullet, verbatim: "When you choose what to start next or reorder the queue: urgent hotfixes first, then the order the user stated, then oldest first; say in one line which rule you applied."
- `_QUESTION_PROMPT`'s escalate bullet becomes: "... (escalate_question, with a note in plain lines: the question; why it is the user's call; the facts you verified; the options with their trade-offs; your recommendation; what waits on the answer; under 1000 characters)."

- [ ] **Step 1: Write the failing scenario.** `test_orchestrator_prompt_rules`: the system prompts of a user session and a routine-question session (via `session_system_prompt`) contain both sentences exactly. A scripted escalate over 1000 characters is cut by the existing note cap and never refused. Artifact: `p4_orchestrator_prompt`.
- [ ] **Step 2:** Run it. Expected: FAIL.
- [ ] **Step 3:** Edit both prompts. Keep 2b's GitHub bullet in place.
- [ ] **Step 4:** Run it and `tests/e2e/test_m4s_orchestrator_wake.py`. Expected: PASS.
- [ ] **Step 5: Eval step:** none of the eval kinds exercises the orchestrator. Record "not measured: orchestrator" in the execution record. Commit with `feat(switchboard): P4 Task 5 orchestrator sequencing and escalation (W7)`.

### Task 6: Plain-language hygiene for PR bodies (016 salvage)

**Files:**
- Create: `sb/workflow/hygiene.py`, `tests/test_hygiene_table.py` (written first)
- Modify: `sb/workflow/body.py` (`render`), `sb/prwatch/notices.py`

**Interfaces:**
- `hygiene(text: str) -> str` is pure and idempotent (`hygiene(hygiene(x)) == hygiene(x)`). It rewrites the glossary words, whole words only: packet → finding, candidate → version, correction set → requested fixes, verdict → review result, receipt → check result. Bare step and run ids (`stp_…`, `run_…`) are removed. Text inside backticks, fenced blocks, URLs and `path:line` tokens is never touched.
- `body.render` applies `hygiene` to Switchboard's own section prose only, never to the `_line`, `_code` or `_fenced` outputs of untrusted text.

- [ ] **Step 1:** Write the table test, ≥ 10 rows, including idempotence, a code span containing "packet", a URL with `candidate` in its path, and `core/runs.py:12`.
- [ ] **Step 2: Write the failing scenario.** `tests/e2e/test_p4_hygiene.py::test_pr_body_plain`: a delivery with one correction cycle publishes a PR whose body has no `packet`, `candidate` or `stp_` outside code spans. Artifact: `p4_hygiene`.
- [ ] **Step 3:** Run both. Expected: FAIL.
- [ ] **Step 4:** Implement, then regenerate the M4 one-PR artifacts after reviewing their diff.
- [ ] **Step 5:** Run both, plus `tests/e2e/test_m4_one_pr.py` and `tests/e2e/test_m4s_published_text.py`. Expected: PASS. Commit with `feat(switchboard): P4 Task 6 PR body hygiene`.

### Task 7: The Builder sees the contract and checklist; turn discipline (015 W1 + W3)

**Files:**
- Modify: `build-v2.md`, `correction-v2.md`, `fixup-v2.md`, `sb/workflow/prompting.py` (`build_prompt`, `correction_prompt`), `sb/workflow/agent_steps.py` (`_git_facts`, `_build_prompt`), `sb/security/rule_of_two.py` (`ROLE_INPUTS["builder"]` += `"checklist"`)
- Test: `tests/e2e/test_p4_builder.py`

**Interfaces:**
- `build_prompt(..., checklist: str | None = None)` and `correction_prompt(..., checklist: str | None = None)`. Fence order: plan, criteria, brief, **checklist**, operator_note, repo_instructions (still last). For a correction: correction_set, **checklist**, operator_note, repo_instructions.
- `_git_facts(view, step) -> GitFacts`, a frozen dataclass `GitFacts(checklist: str | None, delta: list[str] | None, target_docs: list[tuple[str, str]] = ())`. It replaces the tuple; the callers in `start` and the adoption path change with it, and Task 9 fills `target_docs`. It also reads the checklist for `build` steps whose purpose is `initial` or `correction`, at `view.workflow.start_sha`, capped at `CHECKLIST_CAP`. Fix-ups and rebuilds get `None`.
- `build-v2.md` and `correction-v2.md` gain the block "What the independent reviewer will hold you to". It is the eight-item contract from the 015 draft §4.2, word-aligned with `review-v2.md` items 1–3, so Task 9 can keep a shared-phrase test. It also adds: "The repository checklist, when there is one, is the `checklist` data section: read it before you start and again before you finish", and "In `summary_plain`, name for each changed operation the cases you skipped and why".
- The W3 lines (015 draft §4.4) go into `build-v2`, `correction-v2` and `fixup-v2` (the fix-up gets only the turn lines), with "Commit after each meaningful step (never push)". The existing "Do not push, do not open a pull request" sentence stays word for word.

- [ ] **Step 1: Write the failing scenarios.**
  - `test_builder_gets_contract_and_checklist`: the build and correction prompts contain the contract block and a `checklist` fence equal to the base file. The fix-up prompt has neither.
  - `test_builder_checklist_from_start_sha`: the builder edits `docs/review-checklist.md` on its branch, and the correction prompt still shows the start-SHA text (Review Focus 2).
  - `test_shared_contract_phrases`: each of the eight contract phrases appears in both `build-v2.md` and `review-v2.md`.
  - `test_no_push_sentence_kept`.

  Artifact: `p4_builder`.
- [ ] **Step 2:** Run them. Expected: FAIL.
- [ ] **Step 3:** Edit the templates and composers, and wire `_git_facts`.
- [ ] **Step 4:** Run them plus `tests/e2e/test_m4s_rule_of_two.py` (its pins move with `checklist` in the builder's inputs; review the diff first) and `tests/e2e/test_m4_restart_steps.py`. Expected: PASS.
- [ ] **Step 5: Eval step (delivery).** Commit with `feat(switchboard): P4 Task 7 builder contract, checklist and turn discipline (W1, W3)`.

### Task 8: A sharper plan (015 W4)

**Files:**
- Modify: `plan-v2.md`, `revision-v2.md`
- Test: `tests/e2e/test_p4_plan_prompt.py`

**Interfaces:**
- `switchboard.plan/1` is unchanged. Only the description of `plan.md` changes. It asks, in order, for:
  1. the three-line phone summary;
  2. the root cause (for a defect) or the requirement;
  3. the exact files and the change in each;
  4. slices: each the smallest independent change, with the files it owns and its dependencies, and coupled shared-file changes kept in one slice;
  5. the tests that prove each slice, E2E first;
  6. the risks.
- A new rule: "Work only the issue in the brief. Never broaden into related issues it names or links; list them under risks as possible follow-ups."

- [ ] **Step 1: Write the failing scenario.** `test_plan_prompt_asks_for_slices`: the plan and revision prompts contain the six headings and the scope rule. A plan step's accepted output is unchanged by the switch (the same `plan/1` validation). Artifact: `p4_plan_prompt`.
- [ ] **Step 2:** Run it. Expected: FAIL.
- [ ] **Step 3:** Edit both templates.
- [ ] **Step 4:** Run it and `tests/e2e/test_m4_plan_gate.py`. Expected: PASS.
- [ ] **Step 5: Eval step (delivery).** Commit with `feat(switchboard): P4 Task 8 sharper plan (W4)`.

### Task 9: Target documents and two review lines (015 W6)

**Files:**
- Modify: `review-v2.md`, `rereview-v2.md`, `stackpr-v2.md`, `stackcombined-v2.md`, `sb/config.py` (`ReviewConfig.target_documents`), `sb/workflow/prompting.py` (`_review_data`), `sb/workflow/agent_steps.py` (`_git_facts` returns the documents too), `sb/workflow/stack/steps.py` (read at `trusted_base_sha`), `sb/security/rule_of_two.py`, `sb/doctor.py`, `sb/web/models.py`
- Test: `tests/e2e/test_p4_target_docs.py`

**Interfaces:**
- `ReviewConfig.target_documents: list[str] = Field(default_factory=list, max_length=5)`, each entry through `_relative_inside`.
- Consumes Task 7's `GitFacts`. This task fills `target_docs` in a fenced block at the end of `_git_facts`. Within wave B, Task 7 merges before Task 9.
- Fences: one `target_document` fence per document. Core writes the path as its first line. Each fence is capped at `CHECKLIST_CAP`.
- Template lines:
  - "When `target_document` sections are present, check the candidate's actual behaviour against the target document itself, not only the brief and criteria."
  - The capability-removal rule gains "or a target document".
  - Item 2 gains "Do not invent adversarial identities or hypothetical callers."
- Doctor gets the line `review target documents: <alias>`. It WARNs on a missing file, ending `; fix: commit it or remove it from review.target_documents`.

- [ ] **Step 1: Write the failing scenarios.**
  - `test_target_doc_from_base`: the doc is committed at base, and the candidate edits it. The review fence shows the base text (Review Focus 2).
  - `test_stack_target_doc`: a stack `review_pr` prompt carries it, read at `trusted_base_sha`.
  - `test_doctor_target_doc_missing`.
  - `test_review_lines_present`.

  Artifact: `p4_target_docs`.
- [ ] **Step 2:** Run them. Expected: FAIL.
- [ ] **Step 3:** Implement as above.
- [ ] **Step 4:** Run them plus `tests/e2e/test_m4b_trusted_base.py` and `tests/e2e/test_m4s_rule_of_two.py`. Expected: PASS.
- [ ] **Step 5: Eval step (review).** Commit with `feat(switchboard): P4 Task 9 target documents and review lines (W6)`.

### Task 10: Model tiers, the `fix` slot and the routine model (015 W5)

**Files:**
- Modify:
  - `sb/workflow/engine.py`: `persona_slot(step: Step, personas: Mapping[str, str]) -> str`, used wherever `PERSONA_SLOT[step.kind]` is read (`engine.py` around the slot lookup, `agent_steps.launch_for`, the restart path).
  - `sb/workflow/intake.py`: `DeliveryPersonas.fix: str | None = None`; admission validates role `build`, capability `build`, not archived, runtime available; an unset `fix` stores no key.
  - `sb/web/models.py` (`DeliveryPersonasIn.fix`), `sb/web/api.py`, `sb/web/workflow_api.py`, `sb/orchestrator/tools.py` (`create_delivery` schema), the reopen path in `intake.py`, and the web-ui Deliver persona picker (a "Fix" select after "Build").
  - `sb/config.py`: `Settings.orchestrator_routine_model: str | None = None`.
  - `sb/orchestrator/claude_brain.py`: routine-question sessions use it.
  - `sb/doctor.py`: INFO `model tiers` recommends plan on the strongest model, build on the default, fix on a cheaper one, routine on the cheapest.
- Test: `tests/e2e/test_p4_tiers.py`

**Interfaces:**
- `persona_slot` returns `"fix"` for a `build` step whose resolved purpose (counting `purpose_of_retry` and a restart's original purpose) is `correction`, `fixup` or `rebuild`, **and** `"fix"` is in the personas. Otherwise it returns `PERSONA_SLOT[step.kind]` or `kinds.PERSONA_SLOTS[step.kind]`.
- **Resume rule:** a correction resumes the previous build session only when the previous run's `persona_id` equals this step's persona. Otherwise it gets a fresh session with no handoff.

- [ ] **Step 1: Write the failing scenarios.**
  - `test_fix_slot_absent_is_builder`: no key, so every build step uses the Builder, as in M4.
  - `test_fix_slot_runs_corrections`: a fix persona on another model runs the correction in a fresh session (`step.builder_session` is not recorded as resumed), and the initial build stays on the Builder.
  - `test_fix_slot_refused_when_not_build`: a read-only persona as `fix` gives a 422.
  - `test_routine_model`: a routine-question session opens with `orchestrator_routine_model`.
  - `test_doctor_tiers_info`.

  Artifact: `p4_tiers`.
- [ ] **Step 2:** Run them. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run them plus `tests/e2e/test_m4_corrections.py`, `tests/e2e/test_m4_restart_steps.py` and `tests/e2e/test_m5_executor_pinning.py` (the LangGraph executor must read `persona_slot` too). Then `pnpm test` and `pnpm build`. Expected: PASS.
- [ ] **Step 5: Eval step (delivery), twice.** First as is (the default is unchanged). Then with `--personas-from-live` and a temporary live `fix` persona set to `claude-sonnet-5-5`. Record both labels and the median cost per task (D7). Do not change any seed. Commit with `feat(switchboard): P4 Task 10 fix persona slot and routine model (W5)`.

### Task 11: Check scopes, light test selection and evidence reuse (016 row 315)

**Files:**
- Create: `sb/workflow/selection.py`, `tests/test_selection_table.py` (written first)
- Modify: `sb/config.py` (`ValidationCommand.scope: Literal["task","gate","both"] = "both"`, `select: Literal["none","changed_tests"] = "none"`, `heavy: bool | None = None`; `ValidationConfig.safety_map: dict[str, list[str]]`), `sb/workflow/core_steps.py` (`ValidateStep`), `sb/core/migrations.py` (**20**: `ALTER TABLE validations ADD COLUMN scope TEXT NOT NULL DEFAULT 'full'`, `ADD COLUMN reused_from TEXT`)
- Test: `tests/e2e/test_p4_validation_scope.py`

**Interfaces:**
- `select_tests(changed: list[str], deleted: list[str], cmd: ValidationCommand, safety_map: Mapping[str, list[str]], test_globs: Sequence[str]) -> list[str] | None` is pure. None means run the full command. It returns None when there is any changed path that is neither a test nor matched by a `safety_map` glob, any deleted test, or a change to a config file (`pyproject.toml`, `conftest.py`, `pytest.ini`, lockfiles). Otherwise it returns the changed tests plus the mapped tests, sorted and deduplicated.
- A command with `select: changed_tests` must contain the literal argv word `{tests}`; the config is refused otherwise. On a light run, `{tests}` is replaced by the selected paths, or the whole argv runs unchanged when the selection is None.
- `ValidateStep` gets the mode `scope: "task" | "full"`. Normal deliveries always run `full`, so their behaviour is unchanged. Task 17 calls `task` for plan children. `full` runs commands with scope `both` or `gate`, with no selection. `task` runs `task` and `both`, with selection.
- **Reuse (D25):** before running `full`, look for a passed validation of type full with the same candidate `tree_sha` and `config_digest`. If found, record a validation with `reused_from=<id>` and status `passed`, and run nothing.
- The safety map is read from the repo config, which the operator owns. The changed list comes from Core's candidate measure, never from the agent.

- [ ] **Step 1:** Write the table test, ≥ 10 rows: a pure test change; a mapped source; an unmapped source (None); a deleted test (None); `conftest.py` (None); an empty change (None).
- [ ] **Step 2: Write the failing scenarios.**
  - `test_full_unchanged_for_delivery`: an M4 delivery's receipts are identical to before.
  - `test_task_scope_selects`: a task-scope run on a test-only change passes `{tests}` as that file.
  - `test_safety_map_from_base`: the candidate cannot add a safety map, because it is repo config (Review Focus 2).
  - `test_reuse_same_tree`: two validates on one tree run the commands once, and the second has `reused_from`.
  - `test_migration_20_existing_rows`: old rows read `scope='full'`.

  Artifact: `p4_validation_scope`.
- [ ] **Step 3:** Run them. Expected: FAIL.
- [ ] **Step 4:** Implement the config, selection, `ValidateStep` modes, reuse and migration 20.
- [ ] **Step 5:** Run them plus `tests/e2e/test_m4_validation.py`. Expected: PASS. Commit with `feat(switchboard): P4 Task 11 check scopes, selection and evidence reuse`.

### Task 12: Host pressure gate and the heavy-command permit (016 row 477)

**Files:**
- Create: `sb/core/pressure.py`, `sb/core/permits.py`, `tests/test_pressure_table.py` (written first)
- Modify: `sb/core/runs.py` (run admission: a new wait cause `host_pressure`), `sb/workflow/validation.py` (take a permit around a heavy command), `sb/config.py` (`Settings.pressure: PressureSettings(yellow_pct=20, red_pct=10, calm_samples=3)`, `ValidationConfig.heavy_permits: int = 1`), `sb/app.py` (sample on the 10 s tick), `sb/doctor.py`
- Test: `tests/e2e/test_p4_pressure.py`

**Interfaces:**
- `class MemorySource(Protocol): def available_share(self) -> float | None`, with `LinuxMeminfo` and `MacVmStat` implementations. None means unknown.
- `class Pressure: level: Literal["green","yellow","red"]; def observe(self, share: float | None) -> str`. It worsens at once and relaxes one level after `calm_samples` consecutive better samples. Unknown keeps the current level and counts as green on the first sample.
- Admission: at yellow or red, `RunManager` refuses to **start** a new run with the wait cause `host_pressure` ("host memory is low; new work waits"). Running runs are never touched.
- `permits.heavy(name) -> AsyncContextManager` is a process-wide semaphore of `heavy_permits`. A command is heavy when `heavy` is true, or when it is unset and the scope is `gate` or `both`.
- Doctor: `host pressure` shows the level and share. It WARNs when the reading is unknown, ending `; fix: …` with the platform's missing tool.

- [ ] **Step 1:** Write the pressure table test: the hysteresis sequences and unknown readings.
- [ ] **Step 2: Write the failing scenarios.**
  - `test_red_holds_new_runs`: a fake source at 8% means a second delivery waits with `host_pressure` while the first keeps running. Three calm samples at 30% (yellow → green needs three more) then let it start.
  - `test_heavy_permit_serialises`: two parallel validations with heavy commands never overlap (by start and end stamps).

  Artifact: `p4_pressure`.
- [ ] **Step 3:** Run them. Expected: FAIL.
- [ ] **Step 4:** Implement.
- [ ] **Step 5:** Run them plus `tests/e2e/test_m4_capacity.py` and `tests/e2e/test_p1_capacity_view.py` (the new wait cause shows there). Expected: PASS. Commit with `feat(switchboard): P4 Task 12 host pressure gate and heavy permit`.

### Task 13: Review pipeline in code, part 1: triage, checked list and draft findings (CC4)

**Files:**
- Create: `sb/workflow/triage.py`, `sb/workflow/checklist.py`, `sb/workflow/prompts/review-v3.md`, `tests/test_triage_table.py` and `tests/test_checklist_items_table.py` (written first)
- Modify: `sb/workflow/schemas.py` (`VerdictOutV2`, `CheckedItem`, `PacketV2`), `sb/workflow/review.py` (`check_verdict_v2`), `sb/workflow/core_steps.py` (`accept_verdict` stores `checked_json` and `pipeline`), `sb/workflow/prompting.py` (`review_prompt` picks `review-v3` when the repo's `review.pipeline == "checked"` and the step is a first review), `sb/config.py` (`ReviewConfig.pipeline: Literal["classic","checked"] = "classic"`, `risk_paths: dict[str, list[str]] | None`, `checklists: dict[str, str]`), `sb/core/migrations.py` (**21**: `verdicts.checked_json TEXT NOT NULL DEFAULT '[]'`, `verdicts.dropped_json TEXT NOT NULL DEFAULT '[]'`, `verdicts.pipeline TEXT NOT NULL DEFAULT 'classic'`)
- Test: `tests/e2e/test_p4_checked.py`

**Interfaces:**
- `triage.buckets(changed: list[str], risk_paths: Mapping[str, list[str]] | None) -> list[str]` is pure, sorted and uses the D14 defaults:
  - `migration`: `**/migrations*.py`, `**/migrations/**`
  - `state`: `**/core/**`, `**/store*.py`
  - `security`: `**/security/**`, `**/egress/**`, `**/runtimes/policy.py`, `deploy/**`
  - `prompt`: `**/prompts/**`, `**/prompting.py`, `**/personas_seed.yaml`
  - `ui`: `web-ui/**`
  - `docs`: `**/*.md`
  - `tests`: `tests/**`
- `checklist.items(texts: list[tuple[str, str]]) -> list[Item]`, where `Item(id: str, source: str, text: str)` and the ids are `c1..cN` (D13, at most 60). The base checklist comes first, then each bucket checklist in bucket order. Every file is read at `base_sha`.
- `review-v3.md`: `review-v2`'s contract plus a `checklist_items` fence rendered as `c<n> [source] text`, and the instruction to return `checked` for **every** id. A packet must name its `checklist_item` id or `null`.
- `schemas.VerdictOutV2`, `schema: "switchboard.verdict/2"`, is `VerdictOut`'s fields plus:
  - `checked: list[CheckedItem]` (≤ 60);
  - `pass_: Literal["draft","final","coverage"]` (alias `pass`);
  - packets are `PacketV2` = `Packet` + `checklist_item: str | None` + `confidence: float [0,1]` + `proof: Literal["test","reproduction","reading","none"]` + `refutation: str | None`.
- `CheckedItem(item: str, status: Literal["checked","not_reached"], method: str, result: Literal["ok","defect"] | None, reason: str, file: str | None, line_start: int | None, line_end: int | None, evidence: str | None)`.
- `check_verdict_v2(step, body, *, items, exists_at) -> list[str]` runs every rule of `check_verdict` and adds:
  - each item id appears exactly once in `checked`;
  - `not_reached` needs a `reason`;
  - `defect` needs `file`, lines and `evidence`, and must be named by a packet's `checklist_item` **or** becomes a draft finding (next bullet).
- `draft_findings(body, items) -> list[dict]`: every `defect` item not named by a packet becomes a draft packet `d<n>` built from the item (`severity: Important`, `confidence: 0.5`, `proof: "reading"`). Draft findings exist only between passes and are never accepted as-is (Task 15).
- **Until Task 15 lands**, `pass` must be `final`, and draft findings are added to the follow-up as "item cN names a defect: add a packet or change the result".

- [ ] **Step 1:** Write both table tests: bucket globs against this repo's real paths, override behaviour, the numbering of nested bullets, and the cap at 60.
- [ ] **Step 2: Write the failing scenarios.**
  - `test_classic_unchanged`: the default pipeline produces review-v2 and verdict/1, exactly as before.
  - `test_checked_requires_every_item`: a verdict missing `c3` gets a follow-up naming `c3`, and the corrected verdict is accepted with `checked_json` stored.
  - `test_defect_item_without_packet`: a follow-up names the item.
  - `test_bucket_checklist_from_base`: a `migration` change pulls `review.checklists.migration` at base, and the candidate's edit to it is ignored.

  Artifact: `p4_checked`.
- [ ] **Step 3:** Run them. Expected: FAIL.
- [ ] **Step 4:** Implement the schema, checks, triage, items, template, migration 21 and storage.
- [ ] **Step 5:** Run them plus `tests/e2e/test_m4_stale_verdict.py` and `tests/e2e/test_m4_corrections.py`. Expected: PASS.
- [ ] **Step 6:** No Eval step here: the default is classic, and Task 15 measures the whole pipeline. Commit with `feat(switchboard): P4 Task 13 code triage and checked list (CC4)`.

### Task 14: Plan tasks, part 1: `plan/2`, the derived graph, the plan gate view (013)

**Files:**
- Create: `sb/plans/__init__.py`, `sb/plans/graph.py`, `tests/test_plan_graph_table.py` (written first), `plan-v3.md`, `revision-v3.md`
- Modify: `sb/workflow/schemas.py` (`PlanOutV2`, `PlanTask`), `sb/workflow/agent_steps.py` (the plan read accepts `plan/1` or `plan/2` and runs `graph.problems`), `sb/workflow/prompting.py` (`TEMPLATES["plan"]` = `plan-v3` only when `settings.plans.enabled`), `sb/config.py` (`Settings.plans: PlansSettings(enabled=False, max_width=3, max_tasks=12)`), the plan gate question text and API (`sb/workflow/questions.py`, `sb/web/models.py`)
- Test: `tests/e2e/test_p4_plan_tasks.py`

**Interfaces:**
- `PlanTask(key: str (^[a-z][a-z0-9-]{0,23}$), title: str ≤ 120, depends_on: list[str], owns: list[str] (repo paths or globs, ≥ 1), touches: list[str], criteria: list[str] ≥ 1)`.
- `PlanOutV2` = `PlanOut` + `tasks: list[PlanTask]` (0 or 2..`max_tasks`), with `schema: "switchboard.plan/2"`.
- `graph.problems(tasks) -> list[str]` is pure: unknown dependency, cycle (named), duplicate key, two tasks owning one path with no dependency path between them (D22, naming both), or an `owns` entry outside the repo.
- `graph.levels(tasks) -> list[list[str]]` gives dependency levels (waves) and is never stored (016 row 280). `graph.ready(tasks, merged: set[str]) -> list[str]` returns tasks whose dependencies are all merged, sorted by level then key.
- `plan-v3.md` is `plan-v2` plus: "When the work splits into independent slices, also list them in `plan.json` `tasks` (each: key, title, depends_on, owns, touches, criteria). Use 0 tasks for work that is one slice."
- The plan gate text adds one line per wave: `Wave 1: a, b · Wave 2: c (after a)`. With `plans.enabled` false, or on the LangGraph executor, the gate says "runs as one build" (D17).

- [ ] **Step 1:** Write the graph table test: cycles, D22 ownership, levels and `ready`.
- [ ] **Step 2: Write the failing scenarios.**
  - `test_plan_tasks_off_is_m4`: `plans.enabled` false keeps `plan-v2` and a single build after approval.
  - `test_plan_tasks_validated`: a cyclic plan gets a follow-up naming the cycle, and the fixed plan reaches the gate with the wave lines.
  - `test_shared_owner_refused` (D22).
  - `test_langgraph_plan_single_build`.

  Artifact: `p4_plan_tasks`.
- [ ] **Step 3:** Run them. Expected: FAIL.
- [ ] **Step 4:** Implement.
- [ ] **Step 5:** Run them plus `tests/e2e/test_m4_plan_gate.py` and `tests/e2e/test_m5_rulings.py`. Expected: PASS. Commit with `feat(switchboard): P4 Task 14 plan tasks schema and derived graph (013)`.

### Task 15: Review pipeline in code, part 2: refute, post-filter, forced pass (CC4)

**Files:**
- Create: `sb/workflow/review_passes.py`, `sb/workflow/prompts/refute-v1.md`, `sb/workflow/prompts/coverage-v1.md`, `tests/test_postfilter_table.py` (written first)
- Modify: `sb/workflow/agent_steps.py` (`read` for review steps under `checked`), `sb/workflow/core_steps.py` (`accept_verdict` stores `dropped_json`), `sb/workflow/body.py` (the plain-terms finding format), `sb/evals/review/replay.py` (it drives the passes)
- Test: `tests/e2e/test_p4_review_passes.py`

**Interfaces:**
- `review_passes.next_pass(body: dict, items: list[Item], done: list[str]) -> Literal["refute","coverage"] | None`:
  - `"refute"` when the pass is `draft` and there are packets or draft findings;
  - `"coverage"` when there are zero packets, any `not_reached` items, and `"coverage"` is not in `done`;
  - None otherwise. A total of 3 turns is never exceeded (D16).
- `review_passes.postfilter(packets: list[dict]) -> tuple[list[dict], list[dict]]` returns (kept, dropped):
  - refuted or `confidence < 0.5` goes to dropped, with `dropped_reason`;
  - `Critical` with `proof == "none"` becomes `Important`, with `capped: true`.

  It is pure.
- The flow in `read` for a `checked` first review:
  1. The verdict passes `check_verdict_v2`.
  2. If `next_pass` is not None: CAS `step.input["review_passes"] += [kind]` and `step.input["draft"] = body` in one transaction. Then send `refute-v1` (with the draft packets and draft findings fenced as `draft_findings`) or `coverage-v1` (with the unreached ids) to the same run. Return without accepting.
  3. Otherwise, run `postfilter` and hand the filtered body to `accept_verdict`. An `approved` label with zero kept packets is valid. `corrections_required` with zero kept packets becomes `approved`, with a Core note "all findings were dropped by the filter" (the label is Core's).
- `refute-v1.md` asks the reviewer to try to refute each finding, set `confidence`, `proof` and `refutation`, turn each draft finding into a full packet or refute it, and write `verdict.json` with `pass: final`.
- `coverage-v1.md` asks it to check every `not_reached` item now, and write `pass: final`.
- A daemon restart between passes: `start`'s adoption path recomposes the original prompt, and `read` resumes from `step.input["review_passes"]` (Review Focus 3).
- **Packet format (`body.py`):** a finding in the PR body leads with `summary_plain`, and the technical fields sit inside `<details>`.
- `replay.py` sends the same pass turns to the eval reviewer, so review evals measure the whole pipeline.

- [ ] **Step 1:** Write the postfilter table test: the 0.5 boundary, refuted findings, the cap, and an empty input.
- [ ] **Step 2: Write the failing scenarios.**
  - `test_refute_drops_and_caps`: the draft has 3 packets and 1 defect item. The refute turn is sent, and the final has 1 refuted, 1 at 0.4 confidence and 1 Critical with no proof. The accepted verdict keeps 1 `Important` and stores 2 in `dropped_json`.
  - `test_forced_coverage_once`: a draft with zero packets and an unreached item triggers a coverage turn, and a second empty final is accepted without a 4th turn.
  - `test_refute_pass_survives_restart`: a restart after the CAS and before the send resumes and sends exactly one refute turn (Review Focus 3).
  - `test_final_without_refutation_rejected`: a `final` whose draft packets lack `confidence` gets a follow-up.
  - `test_review_eval_drives_passes` (in `P3World`).

  Artifact: `p4_review_passes`.
- [ ] **Step 3:** Run them. Expected: FAIL.
- [ ] **Step 4:** Implement.
- [ ] **Step 5:** Run them plus `tests/e2e/test_p3_review_evals.py` and `tests/e2e/test_m4_one_pr.py`. Expected: PASS.
- [ ] **Step 6: Eval step (review), with the set's repo override `review.pipeline: checked` for the eval instance.** Compare against `B0_review`, and record recall of fixed comments and false alarms. Commit with `feat(switchboard): P4 Task 15 refutation pass and post-filter (CC4)`.

### Task 16: Plan tasks, part 2: integration branch, child deliveries, Core merges (013)

**Files:**
- Create: `sb/plans/store.py`, `sb/plans/merge.py`, `sb/plans/children.py`, `sb/plans/execute.py`, `tests/test_append_merge_table.py` (written first)
- Modify: `sb/workflow/engine.py` (`CORE_KINDS += ("execute","integrate")`; `RECIPE[("plan_gate","approve")]` resolved by `next_after_gate(view)`, which returns `"execute"` for an approved `plan/2` with ≥ 2 tasks when plans are on; `RECIPE[("execute","integrated")] = "freeze"`; `RECIPE[("review","approved")]` resolves to `"integrate"` for a child; `STEP_RUNNERS` for both), `sb/core/migrations.py` (**22**)
- Test: `tests/e2e/test_p4_plan_merge.py`

**Interfaces:**
- **Migration 22:**
  - `plans(id, workflow_id UNIQUE, base_sha, integration_head, status, created_at, updated_at)`
  - `plan_tasks(plan_id, key, child_task_id, depends_json, owns_json, merged_sha, as_built_json, state, PRIMARY KEY(plan_id,key))`, where `state` is `pending|running|merged|failed|cancelled`. These are facts only; readiness is derived.
  - `plan_gates(id, plan_id, level, head_sha, validation_id, status, created_at)`
- `children.start_child_tx(core, plan, task_key) -> str` creates a task with `parent_id = parent task`, and a `deliver` workflow with `finish = "integrate"`, `start_sha = plan.integration_head`, the parent's personas and an approved plan output built from the parent's plan (`plan.md` plus a fenced section "your slice", the slice's criteria). Each child skips its own plan step and gate: its first step is `build`.
- `merge.merge_into(repo, head: str, child_sha: str, base: str) -> MergeResult`, one of `Merged(sha)`, `AppendOnly(sha, files)` or `Conflict(files)`:
  - it uses `git -c core.attributesFile=/dev/null merge-tree --write-tree` under M4S's `daemon_git` env, then `commit-tree` with Core's identity;
  - it raises `AttributesRefused` when `.git/info/attributes` is non-empty or either tree's `.gitattributes` sets `merge=` (D19).
- `merge.append_only(base_text, ours, theirs) -> str | None` is pure. It returns both insertions at one hunk, in dependency-then-key order, or None.
- The `integrate` step of a child takes the plan lock and merges the child's reviewed head into `plans.integration_head`:
  - Merged: CAS the new head and set `plan_tasks.merged_sha`.
  - Conflict: return the child to the builder with fix-up kind `conflicts`, `target_sha = integration_head`.
- The integration head lives only in the DB. `execute` writes `refs/heads/<wf.branch>` from it just before `freeze`, and never reads the ref back (Review Focus 4).
- `execute` (in this task, a minimal serial version that Task 17 makes parallel) starts the `ready` tasks one at a time and finishes `integrated` when all are merged. It then checks out the integration head in the parent's build worktree (clean, detached → branch) so that M4's freeze measures it unchanged.

- [ ] **Step 1:** Write the append-merge table test.
- [ ] **Step 2: Write the failing scenarios.**
  - `test_two_task_plan_one_pr`: an approved plan with `a` and `b` (b depends on a) builds and reviews each child, merges both, and the parent freezes, validates, reviews and publishes exactly one PR whose head contains both changes.
  - `test_conflict_goes_to_builder`: two children edit one line (D22 bypassed by owning different globs that overlap). The second gets a `conflicts` fix-up.
  - `test_append_only_keeps_both`.
  - `test_gitattributes_cannot_merge_union`: a child adds `.gitattributes` with `merge=union`, and the merge is refused with a question naming it (Review Focus 2).
  - `test_integration_head_not_from_ref`: a worker moves `refs/heads/<branch>`, and the next merge uses the DB head (Review Focus 4).
  - `test_migration_22`.

  Artifact: `p4_plan_merge`.
- [ ] **Step 3:** Run them. Expected: FAIL.
- [ ] **Step 4:** Implement.
- [ ] **Step 5:** Run them plus `tests/e2e/test_m4_delivery.py`, `tests/e2e/test_m4_one_pr.py` and `tests/e2e/test_m5_parity_smoke.py`. Expected: PASS. Commit with `feat(switchboard): P4 Task 16 integration branch and Core merges (013)`.

### Task 17: Plan tasks, part 3: parallel scheduling, wave gates, as-built notes (013)

**Files:**
- Create: `sb/plans/scheduler.py`, `sb/plans/gate.py`, `sb/plans/as_built.py`
- Modify: `sb/plans/execute.py`, `build-v2.md` (no text change; the fence `as_built_untrusted` is added by the composer), `sb/workflow/prompting.py` (`build_prompt(..., as_built: str | None = None)`), `sb/security/rule_of_two.py`
- Test: `tests/e2e/test_p4_plan_waves.py`

**Interfaces:**
- `scheduler.to_start(plan_rows, merged, running, width) -> list[str]` is pure: `graph.ready(...)` minus running, capped at `width - len(running)`. `width = min(plans.max_width, settings.max_concurrent_runs)`. Capacity, pressure (Task 12) and account limits still apply at run start.
- Children validate with `ValidateStep` `scope="task"` (Task 11).
- `gate.due(levels, merged, gates) -> int | None` returns the lowest level whose tasks have all merged and that has no gate row. `gate.run(plan, level)` runs `ValidateStep` `scope="full"` on the integration head and stores the `plan_gates` row. A failure sets the plan to `paused` and asks `fix` / `retry_gate` / `cancel` (D20). `fix` adds a child task `gate-fix-<level>` whose correction packets are the failed receipts (`review.validation_packets`).
- `as_built.record_tx(core, plan, key, child)` stores `{summary_plain, changed_files, diffstat}` from the child's accepted build report and its candidate. `as_built.render(plan, for_key) -> str` lists the notes of every merged task in `for_key`'s dependency closure. They go in the child's build prompt as the `as_built_untrusted` fence (worker-written: untrusted), and are added to `ROLE_INPUTS["builder"]`.
- A cancelled or failed child: its dependants never start. The plan asks `retry_task <key>` / `cancel` (Review Focus 4).

- [ ] **Step 1: Write the failing scenarios.**
  - `test_independent_tasks_run_together`: with `a` and `b` independent and `c` after `a`, a and b run at once (overlapping run stamps), c starts when a merges even though b is still running (D21), and the gate for level 0 runs after a and b merge.
  - `test_gate_failure_pauses`: no new starts or merges, the question is asked, and `fix` adds a gate-fix child.
  - `test_as_built_reaches_dependant`: c's prompt has a's note fenced, and not b's.
  - `test_cancelled_dependency_asks`.
  - `test_width_capped_by_runs`.

  Artifact: `p4_plan_waves`.
- [ ] **Step 2:** Run them. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run them plus `tests/e2e/test_m4r_recovery.py` (a daemon restart mid-wave resumes from rows, Review Focus 4) and `tests/e2e/test_m4_capacity.py`. Expected: PASS.
- [ ] **Step 5: Wave-level delivery eval (D3)** on the merged wave D+E head. Commit with `feat(switchboard): P4 Task 17 parallel tasks, wave gates and as-built notes (013)`.

### Task 18: Review pipeline for stack reviews (CC4 for M4b, input to 002a)

**Files:**
- Create: `stackpr-v3.md`, `stackcombined-v3.md`
- Modify: `sb/workflow/schemas.py` (`StackVerdictOutV2` with `checked`, `pass` and the `PacketV2` fields on stack packets), `sb/workflow/stack/verdicts.py` (`check_stack_verdict_v2`), `sb/workflow/stack/steps.py` (it reuses `review_passes.next_pass` and `postfilter`, and triage over the PR's files), `sb/workflow/stack/export.py` (dropped findings in a folded section)
- Test: `tests/e2e/test_p4_stack_checked.py`

**Interfaces:**
- It uses the same pass machine as Task 15, with `step.input["review_passes"]` on stack steps. Checklists are read at `trusted_base_sha`. `review.pipeline: checked` on the stack's repo turns it on.

- [ ] **Step 1: Write the failing scenarios.**
  - `test_stack_classic_unchanged`.
  - `test_stack_pr_refute_and_filter`: one PR review goes draft → refute → final, filtered, and the export shows the kept findings first and the dropped ones folded.
  - `test_combined_review_coverage`.

  Artifact: `p4_stack_checked`.
- [ ] **Step 2:** Run them. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run them plus `tests/e2e/test_m4b_stack_review.py` and `tests/e2e/test_m4b_recovery.py`. Expected: PASS.
- [ ] **Step 5: Eval step (review),** with the stack path if the review set has multi-PR tasks; otherwise record "not measured: no stack tasks". Commit with `feat(switchboard): P4 Task 18 checked pipeline for stack reviews`.

### Task 19: Wave reviews, one PR at the end, the work report (013)

**Files:**
- Create: `sb/plans/wave_review.py`, `sb/workflow/prompts/wavereview-v1.md`
- Modify: `sb/plans/execute.py`, `sb/workflow/prompting.py` (`review_prompt(..., wave_notes: str | None)`), `sb/report/model.py` (plan facts), `sb/workflow/body.py` (a "Plan" section: waves, tasks and gates)
- Test: `tests/e2e/test_p4_plan_finish.py`

**Interfaces:**
- When a gate passes, `wave_review.start(plan, level)` starts a read-only review run of `base_sha..gate.head_sha`. It uses the reviewer persona on an account no child build used (the M4 rule), has no `request_agent`, and its output is `switchboard.verdict/1` with `notes` only (packets refused). It runs beside the next wave and never blocks it.
- The final review (parent `review` step) gets every wave review's notes in one `wave_notes_untrusted` fence (D23), which is added to `ROLE_INPUTS["reviewer"]`.
- The parent's final `validate` reuses the last gate's evidence when the tree is the same (Task 11 reuse), so a full suite never runs twice on one tree.
- The work report and PR body gain: waves, per-task start, merge and duration, gates with result, conflicts sent to builders, and stalls.

- [ ] **Step 1: Write the failing scenarios.**
  - `test_wave_review_overlaps`: the level-0 wave review runs while a level-1 child builds, and its notes appear in the final review's fence.
  - `test_wave_review_packets_refused`.
  - `test_final_validate_reuses_gate`: zero commands run on the parent's validate.
  - `test_plan_pr_body_and_report`.

  Artifact: `p4_plan_finish`.
- [ ] **Step 2:** Run them. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run them plus `tests/e2e/test_p1_report_model.py` and `tests/e2e/test_p1_report_surfaces.py`. Expected: PASS.
- [ ] **Step 5: Wave-level delivery eval (D3).** Commit with `feat(switchboard): P4 Task 19 wave reviews and one PR per plan (013)`.

### Task 20: PR reviewer bot (002a)

**Files:**
- Create: `sb/reviewbot/__init__.py`, `sb/reviewbot/job.py`, `sb/reviewbot/post.py`
- Modify: `sb/prwatch/gh_reads.py` (allowlist: `gh api search/issues?q=review-requested:<login>+is:open+is:pr+repo:<slug>` read only), `sb/config.py` (`Settings.review_bot: ReviewBotSettings(enabled=False, every_minutes=5, post=False, auto_start=False)`), `sb/app.py` (registers the job), `sb/web/api.py`, the Telegram buttons ("Start review", "Post to GitHub")
- Test: `tests/e2e/test_p4_review_bot.py`

**Interfaces:**
- `job.run(core, now)`: for each registered repo, it lists open PRs requesting the operator's login (from `gh auth status`, cached). For each PR not seen at its current head (kv `reviewbot.seen.<slug>#<n>` = head sha), it creates a **draft** one-PR stack review through `stack_intake` and notifies the operator. With `auto_start: true` it starts the review itself.
- `post.post_review(core, stack_review_id) -> PostResult`. It is allowed only when `review_bot.post` is true, the review is finished, and the operator tapped "Post to GitHub" (an operator action, so the orchestrator cannot call it). It sends one `gh api repos/<slug>/pulls/<n>/reviews -f event=COMMENT -f body=<export>`. The body comes from `stack/export.py` (neutralised), with no inline comments. It records `attempted` before the call and reconciles by listing reviews on an unknown result.
- It never sends `APPROVE` or `REQUEST_CHANGES` (D29).

- [ ] **Step 1: Write the failing scenarios.**
  - `test_bot_drafts_on_request`: the fake gh lists 1 request, which gives one draft and one notice, and a second tick at the same head adds nothing.
  - `test_bot_new_head_new_draft`.
  - `test_post_needs_setting_and_tap`.
  - `test_post_comment_only`: the fake gh asserts `event=COMMENT`, and the body passes `exfil_scan`.
  - `test_post_unknown_outcome_reconciles`: a timeout followed by a list showing the review means no second post.

  Artifact: `p4_review_bot`.
- [ ] **Step 2:** Run them. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run them plus `tests/e2e/test_p2_surfaces.py` and `tests/e2e/test_m4s_published_text.py`. Expected: PASS. Commit with `feat(switchboard): P4 Task 20 PR reviewer bot (002a)`.

### Task 21: Opt-in auto-merge (002a)

**Files:**
- Create: `sb/publish/__init__.py`, `sb/publish/automerge.py`
- Modify: `sb/config.py` (`PublishConfig.auto_merge: bool = False`, `merge_method: Literal["squash","merge","rebase"] = "squash"`), `sb/core/migrations.py` (**23**: `merge_ops(id, workflow_id, pr_number, head_sha, state, attempted_at, outcome, detail, updated_at)`), `sb/prwatch/poller.py` (it calls `automerge.consider` after a poll), `sb/doctor.py`
- Test: `tests/e2e/test_p4_automerge.py`

**Interfaces:**
- `automerge.eligible(view, watch) -> str | None` returns None when eligible, or else the reason. All of these must hold:
  - the repo has `auto_merge` on;
  - it is a Switchboard delivery PR;
  - the latest accepted verdict is `approved` with `reviewed_sha == pr.head`;
  - every required check on that head is `success` (a `cancelled` run counts as pending, not failed);
  - there are no unresolved human threads (watch items not `fixed` or `dismissed`);
  - the PR is not a draft and not already merged.
- `automerge.consider(core, view, watch)`:
  1. Insert a `merge_ops` row with `state = attempted` **before** calling `gh pr merge <n> --<method> --match-head-commit <head>` with a 60 s timeout.
  2. On success, set `merged`.
  3. On a timeout or an unclassifiable error, set `unknown`, and the next poll reads the PR state: merged becomes `merged`, open at the same head becomes `failed` with the detail and one notice. There is never a blind retry.
- Doctor WARNs while `auto_merge` is on and fewer than 20 delivered PRs exist: `; fix: turn publish.auto_merge off until more history exists`.

- [ ] **Step 1: Write the failing scenarios.**
  - `test_off_by_default_never_merges`.
  - `test_merges_when_green_and_approved`.
  - `test_head_moved_no_merge`.
  - `test_cancelled_ci_waits`.
  - `test_timeout_reconciles_merged`: the fake gh times out but merges, so the state is `merged` with no second call.
  - `test_unresolved_thread_blocks`.

  Artifact: `p4_automerge`.
- [ ] **Step 2:** Run them. Expected: FAIL.
- [ ] **Step 3:** Implement, including migration 23 (merged last in wave F).
- [ ] **Step 4:** Run them plus `tests/e2e/test_p2_poller.py`. Expected: PASS. Commit with `feat(switchboard): P4 Task 21 opt-in auto-merge (002a)`.

### Task 22: Optional pre-submit critic (015 W8), conditional

**Files (only on "go"):**
- Create: `sb/workflow/prompts/critique-v1.md`
- Modify: `sb/workflow/schemas.py` (`CritiqueOut`, `switchboard.critique/1`: `step_id`, `findings: list[{file, line, evidence, suggestion}] ≤ 20`, `summary_plain`), `sb/workflow/engine.py` (agent kind `critique`; `RECIPE[("build","accepted")]` resolved to `"critique"` when `delivery.critic` is on, Core's triage of the candidate's changes hits `migration`, `state` or `security`, and no critique ran for this candidate; `RECIPE[("critique","accepted")] = "freeze"` when there are no findings, or else `"build"` with purpose `critique`, which uses no correction cycle and is capped at 1 per candidate), `sb/personas_seed.yaml` (seed `critic`, role `review`, capability `read_only`), `PERSONA_SLOT["critique"] = "critic"`
- Test: `tests/e2e/test_p4_critic.py`

- [ ] **Step 1: Go/no-go (D32).** Read the work report (`switchboard report --since 30d`) and B0's ledger. Compute the median `cycles_used` and the correction share of spend. If both are under the thresholds, write "W8 not built: <numbers>" in the execution record, commit with `docs(switchboard): P4 Task 22 critic no-go`, and stop here.
- [ ] **Step 2: Write the failing scenarios.**
  - `test_critic_off_default`.
  - `test_critic_risky_only`: a docs change skips it, and a migration change runs it.
  - `test_critic_never_approves`: its output cannot open a PR or skip review, and the review still runs on another account.
  - `test_critic_findings_one_pass`: one builder pass, no cycle used, and a second critique is not run.

  Artifact: `p4_critic`.
- [ ] **Step 3:** Run them. Expected: FAIL.
- [ ] **Step 4:** Implement.
- [ ] **Step 5:** Run them plus `tests/e2e/test_m4_corrections.py`. Expected: PASS.
- [ ] **Step 6: Eval step (delivery)** with `delivery.critic: true` in the eval instance. Commit with `feat(switchboard): P4 Task 22 optional pre-submit critic (W8)`.

### Task 23: Dashboard: the plan graph and the parent delivery page

**Files:**
- Create: `web-ui/src/components/PlanGraph.tsx`, `web-ui/src/components/PlanGraph.test.tsx`
- Modify: `web-ui/src/pages/PlanPage.tsx` (the gate shows the graph), `web-ui/src/components/DeliveryStages.tsx` (parent: waves, children, gates, merges), `sb/web/api.py` and `sb/web/models.py` (`GET /api/workflows/{id}/plan` returns tasks, derived levels, states, gates and the integration head), `web-ui/src/api/schema.d.ts` (regenerated)

**Interfaces:**
- `PlanView{tasks: [{key, title, level, depends_on, state, child_task_id, merged_sha}], gates: [{level, status, head_sha}], integration_head, width}`. The levels are computed by `graph.levels` per request.
- `PlanGraph` renders one row per wave with task chips and arrows from dependencies as text ("after a"), readable at phone width (16 px gutter, no horizontal scroll).

- [ ] **Step 1: Write the failing tests.** A Vitest `PlanGraph.test.tsx` (3 waves, chip states, no overflow at 375 px). A Playwright scenario `e2e/p4-plan.spec.ts` against the P4 server (gate → approve → parent page shows a running wave). The API scenario `tests/e2e/test_p4_plan_api.py` has artifact `p4_plan_api`.
- [ ] **Step 2:** Run `pnpm test` and `uv run pytest -q tests/e2e/test_p4_plan_api.py`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run `pnpm test`, `pnpm build`, `pnpm e2e` and the API scenario. Expected: PASS. Commit with `feat(switchboard): P4 Task 23 plan graph on the dashboard`.

### Task 24: Default flips by evidence, docs and the live checklist

**Files:**
- Modify: `HOW-IT-WORKS.md`, `README.md`, `CHANGELOG.md`, `AGENTS.md` (review checklist: add `review.pipeline` and plans), `switchboard/config.example/*`, `docs/superpowers/followups/README.md` (delete the shipped Phase 4 sections and add Done lines, following its own rules), the roadmap plan's Phase 4 row, the execution record (including the live checklist **L-P4**)

**Interfaces:**
- **Default flips (D2).** Each flip needs its cited eval in the execution record.
  - `review.pipeline` default becomes `checked` only if Task 15's review label is better, or no clear change with recall not lower.
  - `delivery.stop_guard` stays on unless Task 4's label was worse.
  - `plans.enabled` stays **off** until L-P4 passes.
  - The `fix` slot and tiers stay recommendations (D7).
  - `auto_merge` and the critic stay off.
- **L-P4:**
  1. One real delivery on `checked`.
  2. One real 2-task plan on harness-app with `plans.enabled: true`.
  3. One reviewer-bot draft on a real review request.
  4. The pressure gate observed yellow once (or not reached, recorded).

- [ ] **Step 1:** Write the flips that the evidence allows, each in its own commit with the Eval delta block in the message body.
- [ ] **Step 2:** Update the docs. HOW-IT-WORKS gets "Review pipeline", "Parallel plans", "Host pressure" and "Reviewer bot and auto-merge" sections. The roadmap README follows its "when an item ships" rule; 002a reviewer-fix stays listed as deferred (D30); W8 is listed as built or as no-go with its numbers.
- [ ] **Step 3:** Run the full `uv run pytest -q`, `uv run ruff check .`, `pnpm test`, `pnpm build` and `pnpm e2e`. Expected: PASS.
- [ ] **Step 4:** Commit with `docs(switchboard): Phase 4 docs, defaults and L-P4`. Open the Phase 4 PR with every Eval delta block in its description.

---

## Self-review notes

- **Coverage:**
  - 015: W1 and W3 → T7, W2 → T3, W4 → T8, W5 → T10, W6 → T9, W7 → T5, W8 → T22.
  - CC4: triage and checked list → T13; refute, filter, forced pass and the finding format → T15; stacks → T18.
  - CC8 → T4.
  - 013, items 1–9:
    1. the plan with tasks → T14;
    2. the integration branch → T16;
    3. parallel scheduling → T17;
    4. light and full checks → T11 and T17;
    5. Core merges → T16;
    6. as-built notes → T17;
    7. overlapping reviews → T19;
    8. one PR → T16 and T19;
    9. the work report → T19.

    The dashboard is T23.
  - 016 salvage: 315 → T11, 477 → T12, 280 → T14 (derived readiness), completion barrier → skipped (verdict "skip"), hygiene → T6, Merger and schemas → skipped (verdict "skip").
  - 002a: the bot → T20, auto-merge → T21, reviewer-fix → D30 (not built).
  - The eval requirement → T1 plus the Eval steps.
- **Open risks:**
  - The eval set may be too small for any label but "insufficient evidence" (D1, D2).
  - Review evals use Claude reviewers while the live default reviewer is Codex (Phase 3 refuses Codex workers), so CC4's measured effect may not carry over.
  - Task 16 changes M4's recipe and must keep LangGraph parity: `test_m5_parity_smoke` is in its run list, and D17 keeps plans off LangGraph.
