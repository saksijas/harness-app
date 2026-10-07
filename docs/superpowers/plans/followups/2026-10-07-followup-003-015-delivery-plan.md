<!-- Draft written by a Switchboard platform run on 2026-10-07 (delivery t_e8fda8d96e98, approved plan) and recovered from its workspace or run log. Not reviewed: check it against main before building. -->

# Plan: docs PR with the specs and plans for follow-ups 003 (self-improvement) and 015 (port Harness prompts)

**Summary (phone):**
1. Docs only. Write 2 design specs and 2 implementation plans under `docs/superpowers/`, one spec and one plan for each follow-up.
2. In the follow-up files, the follow-ups index and the plans README, mark 003 and 015 as "planned: spec and plan written, not built".
3. No product code, tests, config, ledger or other follow-ups change. Everything goes in one PR.

---

## 1. What changes and why

The operator wants finished Planner work shipped as a PR ("as plans are done ship them on PR and
close the agents"). The Planner runs for 003 (`r_43e9294615de`) and 015 (`r_d08a79556787`) have
finished, but the orchestrator can't read their run summaries.

**The original text survives as recovered drafts.** They are untracked files in sibling worktrees,
not on `main` (all three copies are identical, md5 `0baa87cb…` for 003):

- `/Users/mustafamahmutovic/switchboard-worktrees/harness-app/t_41df2ea635fa.plan/docs/superpowers/plans/followups/2026-10-07-followup-003-self-improvement-draft.md`
- `/Users/mustafamahmutovic/switchboard-worktrees/harness-app/t_41df2ea635fa.plan/docs/superpowers/plans/followups/2026-10-07-followup-015-port-harness-prompts-draft.md`
- The same files exist under `t_0c449997185d.plan/` and `t_e477f0386478.plan/`.

**If the Builder can read them, they are the primary source.** Turn each draft into a spec and a
plan in this repo's format: re-check every code name against `main` (`67fa3c9`), and drop the
draft's "I didn't write any file" preamble and its task header. If the Builder can't read them,
§4 and §6 below hold the full design, condensed from the drafts. That is enough to write the
documents from the follow-up files and the code. **Do not link to the draft files.** They are
not on `main`, and a separate PR may or may not add them.

### Files (4 new, 4 edited; nothing else)

| file | kind |
|---|---|
| `docs/superpowers/specs/2026-10-07-switchboard-msi-self-improvement-design.md` | new: 003 design |
| `docs/superpowers/plans/2026-10-07-switchboard-msi-self-improvement.md` | new: 003 implementation plan |
| `docs/superpowers/specs/2026-10-07-switchboard-f015-harness-prompts-design.md` | new: 015 design |
| `docs/superpowers/plans/2026-10-07-switchboard-f015-harness-prompts.md` | new: 015 implementation plan |
| `docs/superpowers/followups/003-self-improvement.md` | edit: Status line, plus one line linking the spec and plan |
| `docs/superpowers/followups/015-port-harness-prompts.md` | edit: Status line, plus one line linking the spec and plan |
| `docs/superpowers/followups/README.md` | edit: the status cell of index rows 003 and 015 |
| `docs/superpowers/plans/README.md` | edit: one sentence in the Switchboard paragraph linking the four new docs |

**Not touched:** `switchboard/` (code, tests, config examples), `ledger.md`, `HOW-IT-WORKS.md`,
`CHANGELOG.md`, `reference/harness/` (015 says those files stay as they are), every other
follow-up, and the "Order" section of the follow-ups README. The ledger estimate is entered when
a build is picked. Each plan carries its own estimate, written before any work.

## 2. Conventions to follow (read these first)

- **Spec shape:** model it on `docs/superpowers/specs/2026-10-05-switchboard-m4r-stall-recovery-design.md`.
  - Title: `# Switchboard <TAG>: <subtitle> (design)`.
  - A `Status:` paragraph. It says the design was written 2026-10-07 by a Switchboard Planner run
    and re-checked against `main` at `67fa3c9`, that it is not built, and it links the plan.
  - `Inputs:` (the follow-up, the specs it builds on, the code) and a `Paths:` note
    (`sb/` = `switchboard/src/switchboard/`, `tests/` = `switchboard/tests/`).
  - Sections: Goals, Non-goals, "What exists today" (a table with `sb/...` file and function
    evidence), Options (with the recommended one marked and the reason), the design sections,
    Errors and security, Acceptance criteria.
  - **"Assumptions and open questions"** as the last section, numbered, each with the default in
    brackets. The brief requires it.
  - Add the line "**If a name moved, the code wins.**"
  - Target length: 250–450 lines per spec.
- **Plan shape:** model it on `docs/superpowers/plans/2026-10-05-switchboard-m4r-stall-recovery.md`.
  - The "> **For agentic workers:**" header.
  - `## Estimate (written 2026-10-07, before any work; never edited afterwards)`: a table with
    tasks, waves, wall-clock, the basis from `ledger.md` "Rates" (about 13 min and 11M tokens per
    task for a well-planned milestone, plus the final review), what the estimate leaves out, and
    the weight against the project task count.
  - Goal, Architecture, Tech Stack, a Spec link, and "Code on disk this plan was written against:
    `main` at `67fa3c9`" with the names it uses, plus the "the code wins" line.
  - Global Constraints, the Dependency graph and waves, and Shared files with fences
    (`# MSI Task <n>`, `# F015 Task <n>`).
  - Tasks with checkbox steps. **E2E first** (AGENTS.md): each task's tests are scenarios in the
    milestone's World, written before the code. Each writes a committed
    `tests/e2e/artifacts/*.e2e.json`. Isolated tests come only after the failure modes are written
    down. Run commands from `switchboard/`: `uv run pytest -q`, `uv run ruff check .`.
  - Target length: 400–900 lines per plan. Use short code sketches only where a name or a
    contract must be pinned. No full implementations.
- **Milestone tags (provisional until the operator places them in the roadmap; say so in each spec):**
  `MSI` for 003, `F015` for 015. These are the tags the original Planner drafts used.
- **Prose:** plain, short sentences, operator-facing, matching the existing docs. Refer to the
  operator as "the operator". Name code by its `sb/…` path and function.

## 3. Code facts checked on `main` (`67fa3c9`); use them, and re-check anything new

- Migrations: the latest is **10** (`sb/core/migrations.py`, `MIGRATIONS`). MSI takes the next
  free number, 11 unless another follow-up lands first. Never renumber an applied migration.
- `sb/workflow/gitops.py`: the gated paths are hard-coded (`AGENT_CONFIG_DIRS`, `AGENT_CONFIG_FILES`,
  `GATED_DIRS`, `GATED_FILES`, around lines 635–690), with `_is_agent_config` at line 695.
- `sb/workflow/github_pr.py`: `create_pr` builds `gh pr …` args with no `--label`. `view_pr` exists
  (`pr view … --json`).
- `sb/workflow/engine.py:90`: `PERSONA_SLOT = {"plan": "plan", "build": "build", "review": "review"}`.
- `sb/security/rule_of_two.py:82`: `ROLE_INPUTS`. M4S Task 19 appends `repo_instructions_untrusted`
  to it (line 149).
- `sb/workflow/agent_steps.py`: `CHECKLIST_CAP = 20_000` (line 69), `_git_facts` (line 913).
- `sb/config.py`: `ReviewConfig.checklist` (lines 187–195, `_relative_inside`), `PublishConfig`
  (line 198), `Settings.claude_model` and `orchestrator_model` (both `claude-opus-5-5`).
- `sb/orchestrator/prompt.py`: `_PROMPT` (line 17) and `_QUESTION_PROMPT` (line 127).
- Templates in `sb/workflow/prompts/`: `build, correction, fixup, followup, plan, rereview, restart,
  review, revision, stackcombined, stackpr` (all `-v1`).
- These exist: `sb/web/auth.py`, `sb/core/{hook_guard,repo_guard,mcp_pins}.py`,
  `sb/runtimes/{sandbox,egress,home_confine,env}.py`, `sb/security/`, `sb/egress/`,
  `sb/workflow/{publication,exfil_scan,intake,kinds}.py`, `sb/workflow/stack/{prompts,steps}.py`,
  `sb/orchestrator/{claude_brain,tools}.py`, `sb/personas_seed.yaml`, `switchboard/deploy/`.
- E2E worlds: `tests/e2e/m4_harness.py` (`World`) and the m4b, m4l, m4r, m4s and m5 worlds.
  Artifacts go in `tests/e2e/artifacts/`.

Anything the drafts name that isn't listed here (for example `workflows.cycles_used`,
`verdicts.packets_json`, `IntakeSource`, `admit_delivery`, `_step_original`, `PLAN_IN_ORIGINAL`,
`resolve_personas`, `ROLE_MODES`, `DeliveryPersonasIn`, `ClaudeBrain.options`'s `session_kind`):
the Builder greps for it before naming it in a "What exists today" table or the "Code on disk"
list. When something can't be found, describe the behaviour, not the name, and say so.

## 4. Content of the MSI spec (003 self-improvement)

Keep the draft's structure. In short:

- **What the operator asked for (from 003):** Switchboard improves its own repo through its own
  pipeline. Ideas come from recorded evidence, not from an agent's opinion. Each proposal has its
  evidence, expected gain, size and risk. Proposals go to the dashboard and to follow-up drafts,
  and nothing starts on its own. One tap starts a normal delivery with the plan gate, and
  sensitive areas need an extra confirmation. A self-delivery never runs on the instance it
  changes, and the operator always merges. Self-PRs are labelled `self-improvement`. A later pass
  checks whether the signal moved.
- **What exists today (table):** where each 003 signal source already lives in Core's SQLite.
  That covers correction cycles and rebuilds, slow steps and capacity waits, stalls and
  heartbeats, usage and budgets, operator friction (request-changes feedback, manual takeovers,
  cancels, plan versions, repeated answers), failures (failure `error_kind`, hook runs,
  validation receipts that fail then pass, which indicates a flaky test), review findings (verdict
  packets: severity, file, summary, **no category field**), and the radar and backlog (files in
  the repo). Then the three gaps:
  1. Nothing ranks the signals.
  2. Nothing stores proposals.
  3. There are no self-hosting guard rails: gated paths are hard-coded, PRs carry no labels, and
     no workflow records the daemon build it ran on.
- **Options:**
  - A: an agent reads a database dump (cheap, but it is opinion and can be steered).
  - **B (recommended): fixed Python detectors, then an Improver agent drafts proposals that must
    cite signal ids, which Core verifies.**
  - C: detectors with template text and no LLM (B falls back to this when no agent is available).
  - The delivery side reuses the existing `deliver` workflow through a new intake source.
- **Architecture:** a new read-only workflow kind `improve`:
  - `improve_mine` (a Core step) runs the detectors and the outcome check. With nothing over
    threshold it finishes "quiet" with no agent run.
  - `improve_propose` (an agent step, Improver persona, read-only) receives a fenced signal digest
    and writes `proposals-1.json`.
  - Core checks the output: schema, cited ids exist, quoted counts match, at most N proposals.
  - The results go to the improvement inbox on the dashboard, with Deliver, Save as follow-up and
    Dismiss (with a reason).
  - Deliver creates an `ImprovementSource` and calls `admit_delivery` on the self repo. From there
    it is the normal plan gate, build, freeze (per-repo gated paths raise the agent-config gate,
    which names its label), offline validation, review with a stricter checklist, then
    publication with a journaled, non-fatal `label` op. The operator merges and redeploys.
  - The next pass finds the merge (`view_pr`), waits for the first daemon start whose build
    contains it, and records the outcome.
- **Components (one subsection each):**
  1. Detectors, pure Python: `correction_cycles`, `slow_steps`, `stall_causes`, `capacity_wait`,
     `output_retries`, `plan_changes`, `cancels_takeovers`, `repeated_answers`, `failure_kinds`,
     `hook_failures`, `flaky_checks`, `review_findings_by_area`, `radar_items`, `backlog_ready`.
     Each has a fingerprint, `refs`, and a Core-written `summary_plain`. Thresholds and
     `min_samples` come from config.
  2. The `improve` kind and the Improver persona: prompt `improve-v1.md`, schema
     `proposals-1.json`, the citation check, and suppression by fingerprint.
  3. Migration 11: `improvement_passes`, `improvement_signals`, `proposals` (with its status
     machine), `proposal_outcomes`, and `workflows.daemon_build`.
  4. Proposal actions: operator only, refused for the orchestrator in Core. Deliver requires
     `self_hosted` and a free slot under `max_active_deliveries`, plus `confirm_sensitive` when
     Core marks areas sensitive. Save as follow-up is queued, and "File follow-ups" makes one
     docs-only delivery. Dismiss suppresses for `suppress_days`.
  5. Self-hosting guard rails:
     - `RepoConfig.self_hosted` (at most one repo).
     - `RepoConfig.gated_paths [{glob, label}]` with the self-repo defaults the draft lists
       (deploy, config.example, sudoers, security/egress, sandbox/egress/home_confine/env
       runtimes, publication/exfil_scan/gitops/github_pr, hook_guard/repo_guard/mcp_pins, web
       auth, the self-review checklist).
     - A `doctor` line `self-hosting` that fails when the self repo's clone or a worktree under
       it contains the installed daemon or its state dir.
     - `PublishConfig.labels`.
     - `docs/superpowers/self-review-checklist.md` as the self repo's `review.checklist`.
     - Self-deliveries are admitted at the back of the queue.
  6. Close the loop: `daemon.started` events with version and build SHA (a `BUILD_SHA` file or
     `SWITCHBOARD_BUILD_SHA`), the `settle_days` window, and outcomes `moved`, `not_moved`,
     `regressed` or `insufficient_data` (with a `build_exact` flag). There is an Improvement
     ledger page and `switchboard improve ledger --markdown`.
  7. Interfaces: the `switchboard improve run|list|show|ledger` CLI, the API routes, the
     dashboard inbox (agent text marked `[agent-written]`), and one Telegram message per pass
     with proposals (none for a quiet pass).
- **Errors and security:**
  - Injection through evidence: the input is fenced and bounded, and a forged proposal still has
    to pass the citation check, the Core-computed sensitive confirmation, the plan gate, the
    measured gated-path gate, independent review and the operator's merge.
  - A Rule-of-Two entry for the Improver role.
  - Quota: a quiet pass makes no agent call, one pass is open at a time, and the number of active
    self-deliveries is capped.
  - Pass failure uses the usual failure question.
  - A crash between the PR and the label: the publication journal adds the label once.
- **Acceptance criteria:** the draft's 11 items, from "a quiet pass records zero signals" to
  "every existing E2E artifact is byte-identical and repos without the new fields behave as
  before".
- **Assumptions and open questions:** the draft's A1–A7 as assumptions, and its 8 open questions
  with defaults: weekly on; caps 3/10/1; add `orchestrator/` and `channels/telegram*` to the
  sensitive list; checklist only, no new reviewer persona; a review-finding `category` later;
  ledger and follow-up files only through a delivery; dashboard-only approval in v1; MSI first,
  with 009 as a later lane. Also add:
  - the milestone tag `MSI` and its place in the order;
  - the migration number collision with 007–010;
  - the overlap with the 009 improvement-lane design that another docs PR is writing (the path
    allowlist, the agent-config gate);
  - 015's watch-list item "Approve the same recovery twice, then automate", fed into MSI as a
    possible detector, out of scope for v1.

## 5. Content of the MSI plan

- **Estimate:** 15 tasks in 5 waves (0–4, plus the final gate). The draft's basis is about 3–4 h
  active. Recompute it with the ledger rates (13 min per task, about 11M tokens) plus the final
  review and fix round (~1.5–2 h), and show the arithmetic. Leave out live checks that need the
  operator (a real self-repo registration and a redeploy).
- **Tasks, as in the draft:**
  - T1: spec and detector failure modes.
  - T2: migration 11 and records.
  - T3: config.
  - T4: `msi_harness.py` world, with a history seeder and a fake gh with `label create` and
    `pr edit --add-label`.
  - T5: detectors.
  - T6: per-repo gated paths.
  - T7: the label publication op.
  - T8: the daemon build stamp.
  - T9: the `improve` kind.
  - T10: triggers (tick, CLI, API).
  - T11: proposal actions and `ImprovementSource`.
  - T12: dashboard and Telegram.
  - T13: close the loop.
  - T14: doctor and docs.
  - T15: the gate and the final security review.
- **Dependencies:** T1 → {T2, T3, T4} → {T5, T6, T7, T8} → T9 → T10 → {T11, T12, T13} → {T14, T15}.
- **E2E scenarios** are listed in each task before the code, with artifact names `msi_*.e2e.json`:
  `msi_signals`, `msi_gated_paths`, `msi_label`, `msi_label_crash`, `msi_pass_quiet`,
  `msi_pass_proposals`, `msi_evidence_forgery`, `msi_pass_suppressed`, `msi_pass_failure`,
  `msi_schedule`, `msi_deliver`, `msi_sensitive`, `msi_dismiss_suppress`, `msi_caps`,
  `msi_orchestrator_refused`, `msi_followups_file`, `msi_close_loop`.
- **Shared files to fence (`# MSI Task <n>`):** `sb/core/migrations.py`, `sb/config.py`,
  `sb/workflow/kinds.py`, `sb/workflow/gitops.py`, `sb/workflow/publication.py`, `sb/app.py`,
  `sb/security/rule_of_two.py`, `sb/doctor.py`, `sb/personas_seed.yaml`.
- **Risks:** the draft's six: thin data; noisy before/after measurements; gated-path globs going
  stale; the permission the label op needs; the migration number; `improve` runs on the Python
  executor only in v1, and doctor says so.

## 6. Content of the F015 spec (015 port Harness prompts)

Keep the draft's structure. In short:

- **What the operator asked for:** port W1–W8 from 015. Break none of the seven rules in 015's
  "Rules every port must keep" table; copy that table into the spec as a binding constraint. The
  reference files stay where they are. "If only one slice is picked up, take W1 and W3 together."
- **The per-file verdict:** the spec carries 015's "One row per Harness file" table forward. Use
  a condensed copy with the file, its verdict and the W item it feeds, so the spec stands on its
  own and gives a verdict for every file in `docs/superpowers/reference/harness/` that 015
  covers. Link to 015 for the reasoning. The Builder lists the directory
  (`prompts/`, `prompts/agents/`, `config/`, `config/review-checklists/`, `skills/`, the two
  top-level docs) and confirms that every file 015 rated has a row. The 45 restored docs under
  `reference/harness/docs/` belong to 016, and the spec says so.
- **What exists today:** the templates, and how `prompting.load` and `compose` record the
  template name and sha256. The composers and their callers. The checklist is read for review
  only, at `base_sha` (`_git_facts`, `CHECKLIST_CAP`); stacks read it at `trusted_base_sha`.
  Repo instructions come at the trusted base and are always the last fence. `ROLE_INPUTS` pins
  the fence labels, and the builder has no `checklist` label. Restart finds the plan by exact
  `plan` and `criteria` fences. `PERSONA_SLOT` is keyed by step kind (corrections and fix-ups
  are `build` steps). Every persona seed has `model: null` and falls back to
  `Settings.claude_model`. The orchestrator has `_PROMPT` and `_QUESTION_PROMPT` with no
  sequencing bullet. In the tests, `test_prompting.py` pins the template names and contract
  phrases, and E2E artifacts pin only `restart-v1`. This repo has no `docs/review-checklist.md`
  (`config.example/repos.yaml` shows it commented out).
- **Options:**
  - A: everything at once (rejected: W8 is size L, and 015 says to wait for evidence from 001
    and 008).
  - **B (recommended): two PRs. PR 1 is W1, W2, W3, W4, W6 and W7 (templates, composers,
    config). PR 2 is W5 (the `fix` slot and the routine model, plumbing only, defaults
    unchanged). W8 is deferred.**
  - C: W1 and W3 only.
- **Design sections:**
  - **4.1 Versioning.** New `-v2` files for plan, revision, build, correction, fixup, review,
    rereview, stackpr and stackcombined. The `-v1` files are never edited, and a test pins their
    sha256. `build-v2` keeps the `plan` and `criteria` fence labels exactly. `restart-v1` and
    `followup-v1` are unchanged.
  - **4.2 W1.** A "What the independent reviewer will hold you to" block in `build-v2` and
    `correction-v2`. The `checklist` fence goes to the Builder: it is read at `wf.start_sha`
    with the 20 KB cap, it is not given to fix-ups, and it comes before
    `repo_instructions_untrusted`. `ROLE_INPUTS["builder"]` adds `checklist`. The Builder's
    skipped cases go in `summary_plain` only, which the first review never reads (M4 §6.1), so
    W6's "reviewed on that basis" line is **not** added.
  - **4.3 W2.** The starter `docs/review-checklist.md` (about 30 lines; the draft's Task 2 text)
    plus an example copy in `config.example/`. The operator turns it on in their own `repos.yaml`.
  - **4.4 W3.** Turn-discipline lines: root cause, smallest correct change, match the
    surrounding code, report trade-offs; run commands in the foreground with a timeout and never
    end a turn with one still running; commit after each meaningful step and **never push**; if
    stopping early, commit and state what is unfinished and the command that resumes it; run
    formatters on changed files only. "Do not push, do not open a pull request" stays word for
    word.
  - **4.5 W4.** `plan-v2` and `revision-v2` describe `plan.md` as: the phone summary; the root
    cause or requirement; the exact files and changes; slices with the files each owns and its
    dependencies; tests (E2E first); risks. They add the no-broadening line.
    `switchboard.plan/1` is unchanged.
  - **4.6 W6.** `ReviewConfig.target_documents` (at most 5, `_relative_inside`), read at the
    base and fenced as `target_document`, with the path as the first line. It goes to the
    review, re-review and both stack templates, the `ROLE_INPUTS` for the reviewer and stack
    reviewer, a `doctor` existence check, and the web repo view. The rule says to check against
    the target document itself, and adds "do not invent adversarial identities or hypothetical
    callers".
  - **4.7 W7.** The orchestrator's sequencing bullet (urgent hotfixes, then the operator's
    stated order, then oldest; name the rule applied) and the six-part escalation note (at most
    1000 characters).
  - **4.8 W5 (PR 2).** `persona_slot(step)` returns `fix` for correction, fixup and rebuild
    purposes only when a `fix` key is present. `DeliveryPersonas.fix` is optional, and with no
    key nothing changes. A correction resumes the previous session only when the persona is the
    same; otherwise it starts a fresh session. `Settings.orchestrator_routine_model` applies to
    `routine_question` sessions. The seeds keep `model: null`. A docs tier table and a `doctor`
    INFO line. No fallback to another model.
  - **4.9 Not in scope.** W8, the watch list, and any change to schemas, binding, receipts, tool
    profiles or publication.
- **Errors and security:** go through the seven rules one by one and say why each port leaves it
  intact. Fences: Core data in fences, before repo instructions. Validation: schemas unchanged.
  The reviewer stays independent and the first review stays isolated (no `summary_plain`).
  Receipts stay Core's. Tool profiles are untouched. The no-push rule stays word for word.
- **Acceptance criteria:** the draft's 10 items. Change "byte-identical to `28b4a9c`" to
  "byte-identical to `67fa3c9`".
- **Assumptions and open questions:** the draft's 9:
  1. the two-PR split, with W8 deferred;
  2. skipped cases hidden from the first review;
  3. the Builder's checklist cap equals the reviewer's;
  4. with no `fix` key, the slot uses the Builder persona;
  5. the Planner seed stays `model: null`, with no Fable by default;
  6. the starter checklist covers this repo only, plus an example copy;
  7. target documents go to reviewers only;
  8. the tag `F015`;
  9. the flat setting `orchestrator_routine_model`.

  Also add: the dashboard Deliver picker for the `fix` slot is not yet traced to a file, and the
  build's first PR 2 task finds it (grep `web-ui/src` for the Deliver persona pickers).

## 7. Content of the F015 plan

- **Estimate:** 11 tasks (7 for PR 1, 4 for PR 2). PR 1 runs in 3 waves: wave 1 is T1, T2, T4
  and T6 on separate files; wave 2 is T3 then T5, which both touch `prompting.py`,
  `agent_steps.py` and `rule_of_two.py`, so they run in sequence or with fences; wave 3 is T7.
  PR 2 is T8 → {T9, T10} → T11. Show the arithmetic from the ledger rates. Most tasks are size S,
  and the final review is lighter than for an engine milestone.
- **The draft's file table**, with paths re-checked (`sb/…`), and its tasks:
  - T1: E2E `tests/e2e/test_f015_prompts.py`, written first and failing. It uses the M4 World.
    A base-commit checklist contains `BASE-MARKER`. The Builder appends `BRANCH-EDIT` on the
    branch. For each step it records the template name, whether the sha matches, the fence
    labels, `well_fenced`, and that the base marker is present and the branch edit absent. The
    artifact is `f015_prompts.e2e.json`.
  - T2: the starter checklist.
  - T3: Builder templates and composers (W1, W3), with the failure-mode list written first in
    the test docstring.
  - T4: the plan templates (W4).
  - T5: review templates and target documents (W6).
  - T6: the orchestrator prompt (W7). The `m4s_orchestrator_wake` artifact is checked, not
    blindly regenerated.
  - T7: green, artifacts and docs.
  - T8: E2E `test_f015_models.py` and `f015_models.e2e.json`.
  - T9: the routine model.
  - T10: the `fix` slot.
  - T11: full suite and docs.
- **Global constraints:** never edit a `-v1` file. Every fence stays before
  `repo_instructions_untrusted`. No template tells an agent to push. Regenerate an artifact only
  for the scenario it belongs to (`SWITCHBOARD_UPDATE_ARTIFACTS=1`), and read its diff.
- **Shared files to fence (`# F015 Task <n>`):** `sb/workflow/prompting.py`,
  `sb/workflow/agent_steps.py`, `sb/security/rule_of_two.py`, `sb/config.py`, `sb/doctor.py`,
  `sb/web/models.py`.
- **Risks:** the draft's list: longer prompts; the contract drifting between build-v2 and
  review-v2 (a shared phrase test); the anchoring leak; the rule-of-two pins and m4s artifacts;
  restart's dependence on fence labels; for PR 2, resuming across personas, a cheaper model
  needing more cycles, and the untraced picker.
- **The plan's own last task** sets 015 to `shipped (F015, PR #n)` when it is built. This docs PR
  only sets "planned".

## 8. Follow-up and index edits

- `followups/003-self-improvement.md` line 3 and `followups/015-port-harness-prompts.md` line 3:
  replace the `**Status:**` line with exactly
  `**Status:** planned (spec and plan written 2026-10-07; not built, no milestone yet).`
  Under the `**Added:**` line, add one line:
  `**Spec and plan:** [design](../specs/…-design.md), [plan](../plans/….md).`
  Keep the rest of each file as it is.
- `followups/README.md`: in the index rows for 003 and 015, set the status cell to
  `planned (spec + plan, not built)`, with "spec" and "plan" linked to the new files. Change no
  other row, column or section. This wording matches the sibling docs PR for 007 and 008, so the
  index reads the same.
- `plans/README.md`: append one sentence to the Switchboard paragraph (the long first paragraph,
  after the M5 links and before "Migrations: …"):
  "[003 self-improvement design](../specs/…) and its [plan](…) (MSI); [015 Harness prompt ports
  design](../specs/…) and its [plan](…) (F015). Both written 2026-10-07, not built."

## 9. Order of work

1. Read the inputs:
   - the two recovered drafts (§1), if readable;
   - follow-ups 003, 015, 009, 001 and 004 (for cross-references);
   - the M4 delivery spec §3, §4.4 and §6, and the M4R spec and plan (as format templates);
   - `docs/superpowers/reference/harness/` (list every file for the 015 verdict table);
   - `docs/superpowers/ledger.md` "Rates";
   - the code in §3.
2. Write the MSI spec, then the MSI plan, checking every `sb/…` name against `main`.
3. Write the F015 spec, then the F015 plan, checking the same way.
4. Make the edits in §8.
5. Verify (§10). Commit, one commit per follow-up or a single commit, using conventional style:
   `docs(switchboard): specs and plans for follow-ups 003 (self-improvement) and 015 (Harness prompt ports)`.
   Open one PR with that title. The body says the PR is docs only and that no code changed,
   lists both specs' open questions, and ends with the attribution line from the session's
   system-reminder.

## 10. Tests and verification

This PR is docs only, so it adds no tests and no E2E artifacts. AGENTS.md's E2E-first rule
applies to the **contents** of the two plans (each task names its E2E scenario and artifact
before its code), not to this PR. Before opening the PR:

- `git diff --name-only origin/main...HEAD` lists exactly the 8 files in §1.
- Every relative link in the 8 files resolves. Loop over the `](…)` targets, resolve each from
  its file's folder, and check `test -e`; nothing is missing.
- Every `sb/…` path named as existing in the four new docs exists (`test -e`). New files that a
  plan proposes are clearly marked "new".
- Spot-check the functions with `grep -n`: `_is_agent_config`, `create_pr`, `view_pr`,
  `PERSONA_SLOT`, `ROLE_INPUTS`, `CHECKLIST_CAP`, `_git_facts`, `orchestrator_model`,
  `_QUESTION_PROMPT`, and the latest migration (10).
- Each spec has an "Assumptions and open questions" section. Each plan has an Estimate block
  dated 2026-10-07, a waves section, and E2E scenarios listed before the code steps in each task.
- The F015 spec's verdict table covers every file 015 rated (cross-check against
  `ls -R docs/superpowers/reference/harness` outside `docs/`).
- From `switchboard/`: `uv run pytest -q tests/test_docs_m4r.py tests/test_docs_m4.py
  tests/test_docs_m5.py` and `uv run ruff check .` still pass. These tests read the follow-ups
  index and the docs folder. No full suite is needed for a docs-only diff.
- No ledger, CHANGELOG or `switchboard/` change (`git diff --stat`).

## 11. Risks

- **Source fidelity.** If the Builder can't read the recovered drafts, it writes from §4–§7 of
  this plan, which may lose detail. Mitigation: those sections carry every decision, default and
  open question from the drafts. Anything not confirmed goes under open questions.
- **Merge conflicts with the sibling docs PRs** (007/008, 004, 009, 012, 013, 014, and possibly
  a "recovered drafts" PR). All of them edit `followups/README.md` and `plans/README.md`.
  Mitigation: touch only rows 003 and 015 and append one sentence. If there's a conflict, rebase
  on `main` and keep both sides.
- **Stale code names.** The drafts were written against `28b4a9c` or an unknown base, and some
  names may have moved by `67fa3c9`. Mitigation: §3 checks, the "the code wins" line, and the
  grep spot-checks.
- **Status vocabulary.** `planned` normally means "in a milestone". The text "not built, no
  milestone yet" makes the state explicit, and `test_docs_m4r`'s index assertion is unaffected.
- **Overlap with 009 (the improvement lane).** Another docs PR is designing it, and the two share
  the agent-config gate and per-repo path ideas. The MSI spec names the overlap as an open
  question and doesn't settle it.
- **The design promises nothing is built.** The status lines, the PR body and each spec's Status
  paragraph all say "not built", so nobody reads the docs as shipped behaviour.
