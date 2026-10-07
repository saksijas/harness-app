<!-- Recovered draft. A Switchboard plan-mode run wrote this to its worktree's .switchboard/plan.md; the worktree was removed, and the text was recovered from the run's final message. Not reviewed. -->

# Brainstorm + plan followup 015: port Harness prompts

Task t_1863363474c9 · done

I didn't write the plan file. You asked me to stay read-only partway through, so I stopped before creating `.switchboard/plan.md`. The full design and plan are below, ready to be saved as that file. I only read files: nothing was edited or committed, and I didn't ask you anything.

I classified this as **architectural**: it touches several templates, the prompt composer, a persona slot and settings. I followed the brainstorming and writing-plans structure, but skipped their "save to docs and commit" steps and the approval gates.

---

# 015 Design: port the Harness prompts

## 1. What you asked for

**Your words (in 015):** port the useful Harness ideas into Switchboard's own prompts, personas and orchestrator, as items W1 to W8. Break none of the seven rules in the table, and leave the reference files where they are. "If only one slice is picked up, take W1 and W3 together."

**Done means:**
- The Builder works to the same contract and checklist the reviewer uses.
- The plan is sharper.
- Model tiers can be chosen per role.
- The reviewer checks against target documents.
- The orchestrator sequences work and escalates in a fixed shape.
- Every fence, validation and no-push rule is unchanged.
- An E2E artifact proves it.

**What I assumed:** listed in §6.

## 2. How the code works today

- **Templates:** `switchboard/src/switchboard/workflow/prompts/*-v1.md`. They are loaded and hashed by `prompting.load`, filled by `compose` (Core values go in slots, everything else in fences). Each step records `template` and `template_sha256` in its input (`agent_steps.py:696`).
- **Composers:** `prompting.py:371-676`. Their only callers are in `agent_steps.py:395-608` (`launch_for`, `_build_prompt`, `_review_prompt`). The stack templates are in `workflow/stack/prompts.py`.
- **Checklist:** read only for review steps, by `_git_facts` (`agent_steps.py:913`). That uses `gitops.show_at(repo, base_sha, rel, CHECKLIST_CAP=20_000)`; stacks read it at `trusted_base_sha`.
- **Repo instructions:** read at `wf.start_sha`, the trusted base (`agent_steps.py:940`). They are always the last fence.
- **Fence labels per role:** pinned in `security/rule_of_two.py:82` `ROLE_INPUTS`, and a test fails on any drift. The builder role has no `checklist` label today.
- **Restart:** `prompting._step_original` re-checks the recomposed prompt's sha against `load(name)`. `restart_prompt` finds the plan by an exact `fence("plan")` / `fence("criteria")` match (`prompting.py:899`). A build template that renamed these labels would duplicate the plan.
- **Personas:**
  - `engine.PERSONA_SLOT = {"plan","build","review"}` is keyed by step kind. Corrections and fix-ups are `build` steps that differ only by `purpose`.
  - Delivery personas come from `intake.resolve_personas` and `ROLE_MODES`, through `DeliveryPersonas`, `web/models.DeliveryPersonasIn` and the orchestrator `create_delivery` schema (`tools.py:102`, `:376`, `:452`).
  - Every seed has `model: null`, so it falls back to `Settings.claude_model = claude-opus-5-5`.
- **Orchestrator:**
  - `orchestrator/prompt.py` holds `_PROMPT` and `_QUESTION_PROMPT`.
  - `ClaudeBrain.options` uses one `self.model` but already knows its `session_kind`, so a routine-question model is easy to add.
  - There is no explicit sequencing bullet today, only `reorder_queue`.
- **Tests:**
  - `tests/test_prompting.py` lists `TEMPLATES` and asserts names like `"plan-v1"`. It also checks the review contract phrases (`:329`).
  - E2E artifacts pin only `restart-v1` (`test_m4r_hang.py:152`, `test_m4r_recovery.py:187`), not the build or review template names.
- **Repo files:** this repo has no `docs/review-checklist.md`. `config.example/repos.yaml:112` already shows `checklist: docs/review-checklist.md` as a commented example.

## 3. Options

**A. Ship W1 to W8 all at once.** One big change, including the new critique step kind. Rejected: W8 is L-sized and 015 itself says to wait for evidence from 001 and 008.

**B. Two PRs: prompts first, then models (recommended).**
- **PR 1:** W1, W2, W3, W4, W6, W7. This is template, composer and config work only, with no change to the workflow shape.
- **PR 2:** W5 (the `fix` slot and `orchestrator_routine_model`). It only adds the plumbing; defaults stay the same.
- **W8:** deferred, as 015 says.

This gets the cheapest cut in correction cycles (W1 with W3) out first. It also keeps the riskier session-resume logic (W5) in a review of its own.

**C. W1 and W3 only.** Smallest, but it leaves the plan, the review and the orchestrator gains for later with no saving: they are independent S-sized edits.

## 4. Design (option B)

### 4.1 Versioning (all template work)
- Add new `-v2` files: `plan`, `revision`, `build`, `correction`, `fixup`, `review`, `rereview`, `stackpr`, `stackcombined`. Never edit or delete a `-v1` file, so recorded hashes still resolve.
- Composers switch to v2. A retry or restart recomposes with v2; a run already in flight keeps its text.
- New test: pin the sha256 of every `-v1` file, so an edit to one fails.
- `build-v2` keeps the `plan` and `criteria` fence labels exactly, so restart's `PLAN_IN_ORIGINAL` still works.
- `restart-v1` and `followup-v1` are unchanged.

### 4.2 W1: the Builder sees the contract and the checklist
- `build-v2.md` and `correction-v2.md` get a short block, "What the independent reviewer will hold you to":
  - for each changed operation: its production entry point, with a test through it;
  - the state changes it makes and the transaction they commit in;
  - its identity checks: exact ids and SHAs, never a timestamp;
  - its retry and recovery;
  - refusal means zero writes;
  - the cases that apply (the six from review-v1), skipping one only when the operation cannot reach it, with no invented callers;
  - the E2E run named; no capability removed that the plan doesn't name.
- The same block adds: "The repository checklist, when there is one, is the `checklist` data section; read it before you start and again before you finish."
- The same block also adds: "In `summary_plain`, name the cases you skipped for each changed operation, and why."
- `build_prompt` and `correction_prompt` take `checklist: str | None`. The fence order becomes plan, criteria, brief, **checklist**, operator_note, repo_instructions (still last). The correction prompt gets the checklist after `correction_set`.
- `_git_facts` also reads the checklist for `build` steps whose purpose is `initial` or `correction`, at `wf.start_sha`, the same trusted base as repo instructions. It uses the same 20 KB cap. Fix-ups get none.
- `rule_of_two.ROLE_INPUTS["builder"]` gains `"checklist"`.
- **Anchoring:** the skipped-cases statement goes in `build.json` `summary_plain`, which the first review never reads (M4 §6.1). So I **don't** add W6's line "a candidate that names its skipped cases is reviewed on that basis": the reviewer can't see that statement, and showing it would undo narrative isolation (014). See open question 2.

### 4.3 W2: a starter checklist
- New `docs/review-checklist.md` (about 30 lines; the draft is in Task 2).
- An example copy at `switchboard/config.example/review-checklist.example.md`.
- The operator turns it on with `review.checklist: docs/review-checklist.md` in their own `repos.yaml`, which is not in the repo.
- It takes effect for deliveries whose base contains the file. Growth works as today: the reviewer proposes lines in `notes`, and the operator merges them.

### 4.4 W3: Builder turn discipline
Goes in `build-v2`, `correction-v2` and `fixup-v2` (in the fix-up, only the turn lines):
- "Find the root cause before you change code; make the smallest correct change and match the surrounding code; report trade-offs in `summary_plain`."
- "Run installs, builds and tests in the foreground with a timeout; never end your turn while a command you started is still running."
- "Commit after each meaningful step (never push)."
- "If you must stop before the work is done, commit what works and say in `summary_plain` what is unfinished and the command that resumes it."
- "Run formatters only on the files you changed."

The rule "Do not push, do not open a pull request" stays word for word.

### 4.5 W4: a sharper plan
`plan-v2` and `revision-v2` change only the description of `plan.md`. It now asks for:
1. the three-line phone summary;
2. the root cause (for a defect) or the requirement;
3. the exact files and the change in each;
4. slices: each the smallest independent change, naming the files it owns and what it depends on, with coupled shared-file changes kept in one slice;
5. the tests that prove each slice, E2E first;
6. the risks.

New rule: "Work only the issue in the brief. Never broaden into related issues it names or links; list them under risks as possible follow-ups."

`switchboard.plan/1` is unchanged.

### 4.6 W6: target documents and two review lines
- **Config:** `ReviewConfig.target_documents: list[str] = []`, at most 5 entries. Each is checked like `checklist` with `_relative_inside`.
- **Reading:**
  - review steps: read at `binding.base_sha`;
  - stack steps: read at `trusted_base_sha`;
  - each document capped at 20 KB.
- **Fences:** one `target_document` fence per document. The first line inside each fence is the path, written by Core.
- **Wiring:** add `target_document` to `ROLE_INPUTS` for `reviewer` and `stack_reviewer`. `doctor` checks each file exists, as it does for `checklist` (`doctor.py:1503`). `web/models.py:271` shows the list.
- **review-v2, rereview-v2 and both stack templates:**
  - "When `target_document` sections are present, check the candidate's actual behaviour against the target document itself, not only the brief and criteria."
  - The capability-removal rule adds "or a target document".
  - Item 2 adds "Do not invent adversarial identities or hypothetical callers."
- Move the existing contract-phrase tests to the v2 templates.

### 4.7 W7: orchestrator
- **`_PROMPT`:** a new bullet after the create-tasks bullet: "When you choose what to start next or reorder the queue: urgent hotfixes first, then the order the user stated, then oldest first; say in one line which rule you applied."
- **`_QUESTION_PROMPT`:** the escalate bullet becomes: "...escalate_question, with a note in plain lines: the question; why it is the user's call; the facts you verified; the options with their trade-offs; your recommendation; what waits on the answer. Keep it under 1000 characters."
- The prompt isn't versioned, so the cache prefix just resets once.

### 4.8 W5 (PR 2): model tiers as plumbing
- **The `fix` slot:**
  - `wf.personas` may hold `"fix"`. A new `persona_slot(step)` returns `"fix"` for a build step whose resolved purpose (including a retry's `purpose_of_retry` and a restart's original purpose) is `correction`, `fixup` or `rebuild`, when `"fix"` is present. Otherwise it returns `PERSONA_SLOT[kind]`.
  - It is used at `agent_steps.py:407`, `agent_steps.py:947` and `engine.py:1829`.
- **No key, no change:** with no `"fix"` key, the Builder persona is used. Existing workflows and databases behave exactly as before.
- **Admission:**
  - `DeliveryPersonas.fix: str | None`. An explicit choice must have role `build`, capability `build`, not be archived, and run on an available runtime; then it is stored. With no choice, no key is stored.
  - This is handled outside the `ROLE_MODES` loop, so its default differs.
  - Wired through `DeliveryPersonasIn`, `web/api.py:399`, `workflow_api.py:311`, the `create_delivery` schema, the reopen path at `intake.py:800`, and the dashboard Deliver picker.
- **Resume rule (new):** a correction resumes the previous build session only when the previous run's persona id equals this step's persona. Otherwise it starts a fresh session with no handoff, because the correction prompt carries everything it needs. This never moves a session across runtimes or models.
- **`Settings.orchestrator_routine_model: str | None = None`:** `ClaudeBrain.options` uses it when `session_kind == "routine_question"`, and otherwise `orchestrator_model`. `app.py:63` passes it.
- **Defaults unchanged:**
  - The seeds keep `model: null`; no Fable on the Planner by default.
  - A docs table and a `doctor` INFO line recommend the tiers: plan on the strongest model, build on the default, fix on a cheaper one, routine questions on the cheapest.
  - No fallback when a model is missing: the step waits, as today.

### 4.9 Not in scope
- W8 (the critic step).
- The watch-list items.
- Any change to schemas, binding, receipts, tool profiles or publication.

## 5. Acceptance criteria
1. Every delivery agent step records a `-v2` template name, and its `template_sha256` equals `load(name).sha256`. The `-v1` files are byte-identical to `28b4a9c`.
2. With `review.checklist` set, build and correction prompts carry a `checklist` fence read at the workflow's start SHA. If the Builder edits the checklist on the task branch, the next correction prompt still shows the base version. Fix-up prompts have no checklist fence.
3. Build and correction prompts carry the contract phrases listed in 4.2, outside any fence. Every prompt passes `well_fenced`, and `repo_instructions_untrusted` is still the last fence.
4. The build, correction and fix-up prompts contain the W3 lines and still forbid pushing. No template tells the agent to push.
5. The plan and revision prompts ask for root cause or requirement, exact files, slices with owned files and dependencies, proving tests and risks, and contain the no-broadening line. `plan.json` validation is unchanged.
6. `review.target_documents`:
   - its files appear as `target_document` fences in review, re-review and both stack review prompts, read at the base;
   - `doctor` flags a missing file;
   - review-v2 contains the target-document rule and "hypothetical callers".
7. The orchestrator prompts contain the sequencing rule and the six-part escalation shape.
8. Rule-of-two labels are updated, and `uv run pytest -q` and `uv run ruff check .` pass.
9. (PR 2)
   - A delivery with an explicit `fix` persona runs its correction step on that persona in a fresh session, with no resume.
   - A delivery without one behaves exactly as today, and its existing artifacts are unchanged.
   - A routine-question session uses `orchestrator_routine_model` when set.
10. The new artifacts `f015_prompts.e2e.json` (and `f015_models.e2e.json` for PR 2) are committed and reproduce.

---

# Implementation plan: 015 Harness prompt ports

> **For agentic workers:** use superpowers:subagent-driven-development or superpowers:executing-plans. Fence shared-file edits with `# F015 Task <n>`. Run from `switchboard/`: `uv run pytest -q` and `uv run ruff check .`.

- **Goal:** W1 to W4, W6 and W7 in PR 1; W5 plumbing in PR 2.
- **Architecture:** new `-v2` templates; composer arguments added; checklist and target documents read at trusted SHAs and fenced; an optional `fix` persona slot.
- **Tech stack:** Python, pydantic config, string.Template prompts, pytest E2E worlds.

## Files

| file | change |
| --- | --- |
| `src/switchboard/workflow/prompts/{plan,revision,build,correction,fixup,review,rereview,stackpr,stackcombined}-v2.md` | new |
| `src/switchboard/workflow/prompting.py` | composers use v2; `checklist` and `target_documents` arguments |
| `src/switchboard/workflow/stack/prompts.py` | v2 names; target documents |
| `src/switchboard/workflow/agent_steps.py` | `_git_facts` reads for build steps and target documents; `persona_slot` (PR 2) |
| `src/switchboard/workflow/stack/steps.py` | read target documents |
| `src/switchboard/config.py` | `ReviewConfig.target_documents`; `Settings.orchestrator_routine_model` (PR 2) |
| `src/switchboard/doctor.py` | target-document check; tier INFO line (PR 2) |
| `src/switchboard/web/models.py` | repo view; `DeliveryPersonasIn.fix` (PR 2) |
| `src/switchboard/security/rule_of_two.py` | builder `checklist`; reviewer and stack_reviewer `target_document` |
| `src/switchboard/orchestrator/prompt.py` | W7 |
| `src/switchboard/orchestrator/claude_brain.py`, `app.py` | routine model (PR 2) |
| `src/switchboard/workflow/intake.py`, `engine.py`, `orchestrator/tools.py`, `web/api.py`, `web/workflow_api.py`, dashboard Deliver picker | fix slot (PR 2) |
| `docs/review-checklist.md`, `switchboard/config.example/review-checklist.example.md`, `config.example/repos.yaml` | W2 |
| `tests/e2e/test_f015_prompts.py`, `tests/e2e/artifacts/f015_prompts.e2e.json` | new E2E |
| `tests/e2e/test_f015_models.py`, `tests/e2e/artifacts/f015_models.e2e.json` | new E2E (PR 2) |
| `tests/test_prompting.py`, `tests/test_stack_prompts.py`, `tests/test_rule_of_two.py`, orchestrator prompt tests | updated |
| `docs/superpowers/followups/015-port-harness-prompts.md`, `followups/README.md` | status set to `planned` |

## PR 1

**Task 1: write the E2E scenario first (it fails)**
- [ ] In `tests/e2e/test_f015_prompts.py`, use the M4 `World`. The repo's base commit holds `docs/review-checklist.md` containing `BASE-MARKER` and `docs/target.md`. `repos.yaml` sets `review.checklist` and `review.target_documents: [docs/target.md]`.
- [ ] Script the run:
  - the fake Builder's first build also appends `BRANCH-EDIT` to the checklist on the task branch;
  - the fake reviewer returns one packet;
  - the correction runs, then the re-review approves.
- [ ] From the recorded prompts (the fake runtime's launch prompts; add recording to the World if it doesn't already capture `StepLaunch.prompt`), record for each step:
  - `kind`, `purpose`, `template`;
  - whether its sha matches;
  - the ordered fence labels and `well_fenced`;
  - whether `BASE-MARKER` appears and whether `BRANCH-EDIT` does not.
- [ ] Write `f015_prompts.e2e.json` and compare it with the committed artifact. Run it and confirm it fails: the templates are v1 and the build prompt has no checklist fence.

**Task 2: the starter checklist (W2)**
- [ ] Create `docs/review-checklist.md`:
  ```
  # Review checklist
  Read by the Builder before it submits and by the Reviewer before its verdict
  (Switchboard reads it at the base commit). The Reviewer proposes new lines in
  `notes`; the operator merges them. Keep it at or under ~40 lines.

  ## Recurring classes
  - A rename or wording change is applied everywhere, tests and comments too: grep the old spelling.
  - New durable state (table, column, status) only when nothing existing already derives the signal.
  - A new refusal or failure path reuses the existing typed helper, not a parallel one-off.
  - A refusal's fix line names a command that really clears that cause.
  - One shared check, not two copies (launch vs retry, API vs CLI vs Telegram).
  - Writes that must agree commit in one transaction.
  - A gate on one path is on every equivalent path.
  - A cache or derived value is invalidated on every mutation of its inputs.
  - A rollback or inverse reuses the forward path's writes.
  - Tests and E2E artifacts change in the same candidate as the behaviour they cover.
  - A changed state, refusal or command updates its doc (spec, README, doctor hint).
  - An accepted gap gets a named follow-up in docs/superpowers/followups/.

  ## Worked examples (the question that would have caught it)
  - Identity by timestamp: settlement retired a row published after the merge. Which rows belong to this exact epoch, by durable id?
  - Delete keyed on the pair only: removing one edge deleted another on the same endpoints. What is the full identity of the fact removed?
  - Authorizing row checked outside the compare-and-set: a stale binding committed. Is the authorizing read inside the same CAS as the write?
  - Insert-or-ignore reporting success: a wrong row stayed durable. Does the write tell exact-existing, missing and conflicting apart?
  ```
- [ ] Copy it to `config.example/review-checklist.example.md` and point the comment at `repos.yaml:112` to it. Commit.

**Task 3: Builder templates and composers (W1 and W3)**
- [ ] First, write down the failure modes in `test_prompting.py`'s docstring:
  - the checklist lands after repo instructions;
  - a fix-up gets the checklist;
  - a v1 file was edited;
  - the plan fence is renamed and breaks restart;
  - the contract drifts between the build and review templates;
  - a push instruction appears.
- [ ] Add the tests for those failure modes:
  - pin the v1 sha256 values;
  - `TEMPLATES` includes the v2 names;
  - the contract phrases appear in build-v2 and correction-v2;
  - the checklist fence comes before `repo_instructions_untrusted`;
  - a fix-up has no checklist;
  - no template contains "push" except "Do not push";
  - restart of a v2 build still uses `PLAN_IN_ORIGINAL`.
- [ ] Write `build-v2.md`, `correction-v2.md` and `fixup-v2.md`: the v1 text plus the blocks in 4.2 and 4.4, at most 120 lines each.
- [ ] Change `prompting.build_prompt` and `correction_prompt`: add `checklist: str | None = None` and switch the names to v2. Switch `fixup_prompt` to v2.
- [ ] Change `agent_steps._git_facts`: for build steps with purpose `initial` or `correction`, read the checklist at `view.workflow.start_sha`. Pass it through `_build_prompt`.
- [ ] Add `"checklist"` to the builder entry in `rule_of_two.ROLE_INPUTS`. Update `test_rule_of_two` and, if it changes, the `m4s_rule_of_two` artifact.
- [ ] Run `pytest -q tests/test_prompting.py tests/test_agent_steps.py tests/test_checkpoint.py tests/test_rule_of_two.py`, then the E2E. Commit.

**Task 4: plan templates (W4)**
- [ ] Write `plan-v2.md` and `revision-v2.md` as in 4.5. Switch the composers. Update `test_plan_prompt_shape` and add a test for the scope line. Commit.

**Task 5: review templates and target documents (W6)**
- [ ] Add `ReviewConfig.target_documents` with a validator (at most 5 entries, `_relative_inside` on each). Add the `doctor` existence check at the default branch and show the list in the web repo view.
- [ ] Add `target_documents: Sequence[tuple[str, str]] = ()` (path, text) to the `review_prompt`, `rereview_prompt`, `pr_review_prompt` and `combined_review_prompt` composers. They fence each one as `target_document` after the checklist.
- [ ] Read the documents in `agent_steps._git_facts` (at `binding.base_sha`) and `stack/steps.py` (at `trusted_base_sha`), 20 KB cap each.
- [ ] Write `review-v2`, `rereview-v2`, `stackpr-v2` and `stackcombined-v2` with the lines in 4.6.
- [ ] Add `target_document` to `ROLE_INPUTS` for `reviewer` and `stack_reviewer`.
- [ ] Move the contract-phrase tests and add "hypothetical callers" and "target document". Run `test_stack_prompts` and the m4b E2E worlds. Commit.

**Task 6: orchestrator (W7)**
- [ ] Add the two bullets in 4.7. Update any test that pins the prompt text (`test_claude_brain`, `test_orchestrator_*`). Check that the `m4s_orchestrator_wake` artifact doesn't change; if it does, review the change before regenerating it. Commit.

**Task 7: green and documented**
- [ ] Run `SWITCHBOARD_UPDATE_ARTIFACTS=1` only for `f015_prompts`. Read its diff: v2 names, the checklist on the build and correction steps from base, none on fix-ups, target documents on the review steps.
- [ ] Run the full `uv run pytest -q` and `uv run ruff check .`.
- [ ] Set 015 to `planned (F015)` and update the README index. Commit.

**Waves (PR 1):**
- **Wave 1:** Task 1, Task 2, Task 4 and Task 6, all on separate files.
- **Wave 2:** Task 3, then Task 5. Both edit `prompting.py`, `agent_steps.py` and `rule_of_two.py`, so they run one after the other or with fenced edits.
- **Wave 3:** Task 7.

## PR 2 (W5)

**Task 8: E2E first.** `test_f015_models.py` covers:
- (a) a delivery with an explicit cheaper `fix` persona: the correction step's persona is the fix persona, with no `resume_session`;
- (b) a delivery without one: the correction resumes the Builder, as today;
- (c) a routine question with `orchestrator_routine_model` set: the brain options' model equals it.

It writes `f015_models.e2e.json`.

**Task 9: routine model.**
- [ ] Add the `Settings` field.
- [ ] Add a `ClaudeBrain` argument and use it in `options()`.
- [ ] Wire it in `app.py`.
- [ ] Update `test_claude_brain`.

**Task 10: the fix slot.**
- [ ] `persona_slot(step)` and its three call sites.
- [ ] `DeliveryPersonas.fix` and its admission checks.
- [ ] The web, tools and dashboard pickers, and the reopen path.
- [ ] The resume rule: resume only on the same persona.
- [ ] A docs tier table and a `doctor` INFO line.
- [ ] Run the m4 correction, capacity and restart E2E worlds unchanged.

**Task 11: full suite, ruff, artifact review, docs.**

## Risks
- **Longer, costlier prompts:** up to 20 KB of checklist on every build and correction. That is the same cap as review, and the starter list is about 2 KB.
- **The contract drifting** between build-v2 and review-v2: guarded by a shared phrase test.
- **Anchoring and isolation:** the Builder's skipped-cases statement must never reach the first review. It stays in `summary_plain` only.
- **Rule-of-two pins and the m4s artifacts** move with the label changes. Review each change before regenerating.
- **Restart** depends on the exact `plan` and `criteria` fences. Guarded by a test.
- **(PR 2)**
  - Resuming a session across personas: avoided by the fresh-session rule.
  - A cheaper fix model may need more cycles: defaults stay the same until 008 has measured it.
  - The dashboard picker is front-end work I haven't traced; I haven't checked its file.

---

## 6. Assumptions and open questions

1. **Scope:** two PRs (PR 1: W1–W4, W6, W7; PR 2: W5), and W8 deferred. Is that the split you want?
2. **Skipped cases:** the Builder states them in `summary_plain` only, hidden from the first review, so I dropped W6's "reviewed on that basis" line. Should the reviewer see them instead (for example, in the test module's docstring, which is in the diff)?
3. **Builder's checklist cap:** the same 20 KB cap and read path as the reviewer's, with no "first N bytes" rule (015's open question 1).
4. **`fix` slot default:** no key means the Builder persona, so nothing changes until you pick one (015's open question 2).
5. **Planner model:** the seed stays `model: null`, with no Fable by default, because an account without access would leave plan steps waiting. Should the Planner seed get `claude-fable-5-1`?
6. **Starter checklist:** for this repo, plus an example file, only (015's open question 3).
7. **Target documents:** shown to reviewers only, not the Builder. Should the Builder see them too?
8. **Fence and artifact tag:** `F015` (`# F015 Task n`, `f015_*.e2e.json`).
9. **Setting name:** `orchestrator_routine_model` is a flat `Settings` field, matching `orchestrator_model`, instead of 015's `orchestrator.routine_model`.
