# PR2 Throughput Experiments Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement this plan task by task.

**Goal:** Increase the rate at which the PR2 Fable lead turns ready work into reviewed, merged PR2 changes without exhausting memory, losing child ownership, or requiring operator nudges.

**Architecture:** Run sequential, reversible experiments against the live PR2 workload. Change one operating variable at a time, measure with data Hermes, Git, GitHub, and the agent transcripts already produce, and retain only changes that improve delivery without violating safety guardrails. Do not build a separate benchmark service or stop PR2 delivery for Harness work.

**Tech stack:** Python 3.13, SQLite, Claude Code hooks, Git worktrees, Linear, GitHub, pytest.

**Source issue:** [INFRA-215 — Let each Fable project lead advance up to six admitted issues](https://linear.app/jo-solutions/issue/INFRA-215/let-each-fable-project-lead-advance-up-to-six-admitted-issues)

## Operating rules

1. PR2 delivery remains the priority. Experiments run on ordinary PR2 work; they do not create a parallel Harness project or synthetic proof program.
2. Test one variable per trial. A trial lasts for one cohesive candidate or 90 minutes, whichever comes first.
3. Fable may use up to six implementation/discovery children, but typechecking is host-wide serial.
4. A cohesive plan-task or independently shippable Linear issue is the candidate unit. Do not submit every tiny edit, and do not hold several independent plan tasks for one giant candidate.
5. Hermes owns worker identity, capacity, and recovery. A Fable lead must not start new unmanaged children when its bound cell is inactive.
6. Sol reviews each candidate once, fixes bounded mechanical defects itself, and returns one consolidated correction set only when judgment-bearing implementation changes are required.
7. Use existing telemetry. Add instrumentation only when a primary metric cannot be derived from the existing event journal, resource samples, transcript, Git history, or GitHub state.
8. A failed trial rolls back its changed policy or implementation. It does not trigger a new protocol or architecture project.

## Baseline and scorecard

The initial observation window was approximately 23:00–02:40 UTC on 2026-09-06. Record its exact query inputs with the first experiment comment on INFRA-215.

| Measure | Observed baseline |
| --- | ---: |
| PR2 commits | 16 in about 3 hours |
| Fable Bash calls | 234 |
| Discovery Bash calls | 86 |
| Git-inspection Bash calls | 76 |
| Harness-control Bash calls | 44 |
| Test/typecheck Bash calls | 19 |
| Child-agent launches | 32 |
| Largest displayed context | about 965k tokens |
| Recent packet rows | 27, all still `planned` while children ran |
| Resource outcome | memory reached red pressure and the PR2 cell became inactive |

Commit count is diagnostic only; it must not be optimized directly. The experiment scorecard is:

### Primary outcomes

- Cohesive candidates submitted per active lead-hour.
- Median elapsed time from issue/plan-task start to candidate submission.
- Candidate-ready to Sol turn start.
- Sol turn start to merge or one consolidated correction response.

### Efficiency measures

- Lead shell calls per submitted candidate, split into implementation, verification, Git, discovery, and Harness control.
- Active implementation lanes divided by ready, independent lanes, capped at six.
- Time from a child completing to the lead filling the newly available lane.
- Lead context growth and peak displayed context.
- Operator prompts required to refill capacity, recover ownership, submit, or merge.

### Non-negotiable guardrails

- No concurrent typecheck processes on the host.
- No unmanaged child launch and no child that remains `planned` after it starts.
- No red memory incident caused by the trial; use the configured 4 GiB available-memory red boundary.
- No lost worktree ownership, duplicate writer, or inactive-cell bypass.
- No increase in CI failures, review correction rounds, or user-visible product regressions attributable to the trial.

### Retention threshold

Retain a change only when the guardrails pass and it produces at least one of:

- 25% lower candidate cycle time,
- 50% fewer discovery/control shell calls per candidate, or
- automatic lane refill within two minutes on at least 90% of eligible child completions.

Workload mix can make the percentages noisy. Record the issue and candidate unit beside every measurement and prefer repeated direction over one isolated win.

## Task 0: Restore a valid managed PR2 cell before measuring

The 21:49 screenshot established the immediate invalid starting condition: Hermes rejected packet creation with `no active cell for project pr2`, after which Fable deliberately launched six children without ledger entries. Coding continued, but capacity, crash recovery, and command serialization were no longer observable or enforceable.

**Files:**

- Modify: `prompts/claude-lead.md`
- Test: `tests/test_work_context.py`
- Test: `tests/test_lead_children.py`

- [ ] **Step 1: Capture the exact bound-session result**

Run the installed stable command for the active PR2 session and save the JSON in the INFRA-215 experiment comment:

```bash
/Users/josystem/.local/share/hermes-orchestrator/bin/hermes-orchestrator \
  --repo-root /Users/josystem/hermes-orchestrator \
  --state-dir /Users/josystem/.local/share/hermes-orchestrator \
  work-context --session bdbd1b97-a817-45e9-a36d-3da25ca8a977
```

- [ ] **Step 2: Recover through the supported lifecycle path**

Let the running daemon reconcile the exact PR2 seat. Do not edit SQLite or launch a replacement process manually. The prerequisite is complete only when `work-context` returns one active PR2 cell bound to the visible session and a managed child launch moves through its normal tracked state.

If one reconciliation attempt does not recover the cell, fix only the observed recovery defect and repeat this step. Do not proceed with a throughput trial while the cell is inactive.

- [ ] **Step 3: Make the unmanaged fallback impossible in the lead contract**

Amend `prompts/claude-lead.md` narrowly:

```text
If work-context reports that this session has no active bound cell, continue only
already-running issue work. Do not start a new child outside Hermes. Report the
single recovery blocker and resume intake when Hermes restores the binding.
```

Keep optional packet metadata nonblocking when the cell is healthy. The hard stop applies only to missing lifecycle ownership.

- [ ] **Step 4: Add regression coverage**

Add tests proving:

1. a recovered bound session can launch and track a child without operator input;
2. an inactive session is not counted as available capacity;
3. a started child cannot remain only in `planned` state;
4. a correction committed while the development cell is down stays pending, publishes to the same recovered session, and is confirmed without an operator fetch;
5. a current correction for an issue previously marked `done` reopens that issue to `In Development` instead of being terminally labeled `superseded`.

Run:

```bash
uv run pytest tests/test_work_context.py tests/test_lead_children.py -q
```

- [ ] **Step 5: Commit and run one live managed launch**

```bash
git add prompts/claude-lead.md tests/test_work_context.py tests/test_lead_children.py
git commit -m "fix: refuse unmanaged child fallback"
```

Success is one new PR2 child visible through Hermes from start through completion and one Sol correction completing the automatic Sol → Hermes → Fable round trip after a controlled cell restart. Failure invalidates later measurements.

## Task 0.5: Stop presenting an idle Sol turn as blocked

The current exact terminal report, `BLOCKED_ON_EXTERNAL_INTAKE`, is used to stop open-ended goal continuation when the review queue is empty. It is a machine-control outcome, not a real blocker, but Codex displays it as the task's human summary. That makes successfully completed review turns look unhealthy.

**Files:**

- Modify: `src/hermes_orchestrator/verdicts.py`
- Modify: `src/hermes_orchestrator/codex_merger.py`
- Modify: `src/hermes_orchestrator/merger_turns.py`
- Modify: `prompts/codex-merger.md`
- Test: `tests/test_verdicts.py`
- Test: `tests/test_codex_merger.py`
- Test: `tests/test_merger_prompt.py`
- Test: `tests/test_merger_turns.py`

- [ ] **Step 1: Write failing tests for the visible idle outcome**

Require the exact human-visible report:

```text
Review queue empty — waiting for the next Hermes assignment.
```

The parser must still treat that exact report as an idle turn with no verdict. Free-form variants must remain invalid so chat prose cannot become authoritative review data.

- [ ] **Step 2: Separate the visible report from the internal state name**

Rename the internal constant to describe an idle queue rather than an external block. Preserve the existing event-driven wake behavior: the turn ends, Hermes wakes Sol only for a real candidate, and no polling or open-ended goal continuation is introduced.

If Codex requires the durable goal's internal status to remain `blocked` to suppress automatic continuation, keep that internal value; it must not appear in the user-visible report. Do not add a new persisted state solely for presentation.

- [ ] **Step 3: Update the one-paragraph Sol contract**

Tell Sol to emit the exact readable sentence only when no eligible review exists. Do not expose enum names, packet IDs, or transport terminology in the task summary.

- [ ] **Step 4: Run focused verification**

```bash
uv run pytest \
  tests/test_verdicts.py \
  tests/test_codex_merger.py \
  tests/test_merger_prompt.py \
  tests/test_merger_turns.py -q
```

- [ ] **Step 5: Validate in the visible Codex task**

Complete one merger turn with an empty queue. The task summary must read `Review queue empty — waiting for the next Hermes assignment.` and must wake normally when the next candidate arrives.

## Task 1: Record the baseline without adding telemetry

**Files:**

- Read: existing Hermes event journal and resource samples
- Read: PR2 Fable transcript
- Read: PR2 Git and GitHub history
- Update: INFRA-215 experiment comment

- [ ] **Step 1: Freeze the measurement window**

Record UTC start/end timestamps, PR2 session ID, branch heads, issues worked, and the commands used to derive every count. Do not paste transcript prose or raw event payloads into Linear.

- [ ] **Step 2: Calculate the scorecard**

Count candidates and merges by durable transition, shell/tool categories from the transcript, lane starts/completions from existing child events, context from the client display, and memory from `resource_samples`.

- [ ] **Step 3: Publish one compact baseline comment**

Use a table with baseline values, known uncertainty, and the next single experiment. Do not add a new database table or receipt format.

## Task 2: Serialize typechecking while preserving implementation concurrency

Run this in two stages: first as a lead behavior trial, then as a mechanical hook only if the behavior trial is insufficient or requires operator correction.

See finding 4 in "2026-09-07 user-supplied efficiency findings and trials" below for a proposed, unmeasured refinement: return typecheck ownership to the producing lane instead of a later repair lane, while keeping the one-at-a-time host-wide permit.

### Stage A: behavior-only trial

**Files:**

- Modify: `prompts/claude-lead.md`
- Test: live PR2 transcript and process observation

- [ ] **Step 1: Set the trial rule**

Children may implement, inspect, and run focused non-typecheck tests concurrently. They must return typecheck commands to the lead. The lead runs one typecheck at a time after compatible changes land.

- [ ] **Step 2: Run one candidate window**

Observe process starts rather than trusting agent prose. Record maximum concurrent typechecks, peak managed RSS, available memory, candidate duration, and idle lane time.

- [ ] **Step 3: Decide**

Keep the prompt-only rule if there are zero overlaps and no operator correction. Otherwise implement Stage B.

### Stage B: host-wide mechanical permit

**Files:**

- Create: `src/hermes_orchestrator/typecheck_gate.py`
- Modify: `src/hermes_orchestrator/cli.py`
- Modify: `src/hermes_orchestrator/hook_install.py`
- Test: `tests/test_typecheck_gate.py`
- Test: `tests/test_hook_install.py`

- [ ] **Step 1: Write failing classifier tests**

Cover package scripts containing `typecheck` or `type-check`, standalone `tsc`, and unrelated Bash commands. The classifier may conservatively serialize a false positive, but must not miss the real PR2 commands.

- [ ] **Step 2: Implement the smallest classifier**

```python
def is_typecheck_command(command: str) -> bool:
    """Return whether a managed Bash command consumes the typecheck permit."""
```

Do not build a general command-resource language.

- [ ] **Step 3: Write failing lock-lifetime tests**

Prove two typecheck wrappers never overlap, unrelated Bash commands can overlap, stdout/stderr and exit status pass through unchanged, and process termination releases the permit.

- [ ] **Step 4: Implement one host-wide file lock**

Use an OS advisory lock under the Harness state directory. The wrapper process must hold the lock for the entire child command and rely on process exit for crash-safe release.

- [ ] **Step 5: Update Bash `PreToolUse` input**

When a managed profile submits a typecheck, return `updatedInput` that executes the original command through the stable Harness wrapper. Do not reject the command, poll the database, or require a separate confirmation.

- [ ] **Step 6: Run focused verification**

```bash
uv run pytest tests/test_typecheck_gate.py tests/test_hook_install.py -q
```

- [ ] **Step 7: Run one live contention trial**

Start two legitimate PR2 typecheck requests from different managed children. Confirm the second waits without consuming its full Node heap and begins after the first exits.

## Task 3: Test automatic six-lane refill

**Files:**

- Modify only if the live trial fails: `src/hermes_orchestrator/project_driver.py`
- Modify only if the live trial fails: `src/hermes_orchestrator/lead_children.py`
- Test only if modified: `tests/test_project_driver.py`
- Test only if modified: `tests/test_lead_children.py`

- [ ] **Step 1: Prepare six genuinely independent PR2 lanes**

Each lane must name its issue/plan task, owned files or interface boundary, completion condition, and whether it needs the serial typecheck permit. Do not split one shared-file edit into artificial parallel work.

- [ ] **Step 2: Start the managed trial**

With green resource pressure and six ready lanes, expect four to six active implementation children without an operator prompt. The exact count may fall when memory headroom says fewer are safe.

- [ ] **Step 3: Exercise refill**

Complete two children at different times while ready work remains. Each completion should trigger a durable capacity refresh and refill within two minutes.

- [ ] **Step 4: Fix only an observed failure**

If refill does not happen, add a failing test for the exact missed event or stale capacity value, then make the smallest change in `project_driver.py` or `lead_children.py`.

```bash
uv run pytest tests/test_project_driver.py tests/test_lead_children.py -q
```

## Task 4: Test issue-sized worktrees and candidate cadence

**Files:**

- Update: PR2 Linear plan
- Use: one issue worktree per independently shippable unit
- No Harness code change expected

- [ ] **Step 1: Split remaining umbrella work before dispatch**

Convert independently shippable OLD-3041 plan tasks into separate Linear issues with explicit dependencies. Keep tightly coupled edits together. Do not manufacture issues for individual files or tests.

- [ ] **Step 2: Give every issue its own writer boundary**

Launch each ready issue in its own worktree. Never allow concurrent writers in the same worktree.

- [ ] **Step 3: Submit at the cohesive-unit boundary**

Fable submits a clean candidate when that issue or plan task is complete. It continues other issue work while Sol reviews instead of waiting or accumulating Tasks 4–6 into one candidate.

- [ ] **Step 4: Measure one three-candidate sequence**

Targets:

- candidate submission within 45 minutes of the last required child completing;
- Sol idle for less than 10 minutes while a valid candidate is ready;
- no correction or lease state for one issue blocks unrelated issue work.

## Task 5: Test lead ergonomics before building more CLI

**Files:**

- Modify first: `prompts/claude-lead.md`
- Modify only if the trial fails: `src/hermes_orchestrator/work_context.py`
- Modify only if the trial fails: `src/hermes_orchestrator/cli.py`
- Test only if modified: `tests/test_work_context.py`
- Test only if modified: `tests/test_cli.py`

- [ ] **Step 1: Run the one-read rule**

At turn start, Fable gets current issue, active children, completed returns, review state, resource pressure, and next recommended action from one `work-context` read. It must not query Harness SQLite directly or inspect Harness source/processes during ordinary PR2 implementation.

- [ ] **Step 2: Measure one candidate**

Count discovery plus Harness-control shell calls. The target is eight or fewer before candidate submission, excluding actual implementation, Git, and verification commands.

- [ ] **Step 3: Add a typed command only if needed**

If the threshold fails because `work-context` omits a specific value, add that value there. If a multi-step delegation sequence itself remains failure-prone, add one atomic typed delegation operation. Do not add both, and do not expose raw database structure.

- [ ] **Step 4: Verify the exact addition**

```bash
uv run pytest tests/test_work_context.py tests/test_cli.py -q
```

## Task 6: Test commit-ready child returns

**Files:**

- Modify: `prompts/claude-lead.md`
- Modify if needed: child brief rendered by `src/hermes_orchestrator/lead_children.py`
- Test if modified: `tests/test_lead_children.py`

- [ ] **Step 1: Give each child an isolated issue worktree and acceptance command**

The child owns that worktree until it returns a clean, focused commit or a concrete blocker. The lead must not manually reconstruct the child's edits from a shared tree.

- [ ] **Step 2: Run three child returns**

The lead performs one bounded diff review and integrates or rejects each return. Measure lead shell calls and elapsed settlement time.

- [ ] **Step 3: Retain only if returns are actually cheaper**

Success requires no shared-tree write conflict and a 50% reduction in lead inspection/commit commands compared with the baseline pattern.

## Task 7: Test an earlier context boundary

**Files:**

- Modify: `config/policies.yaml`
- Test: `tests/test_context.py`
- Test: live managed rotation

- [ ] **Step 1: Choose the candidate boundary first**

Rotate at a clean candidate/issue boundary when possible. If the lead reaches 250k displayed tokens first, prepare and execute the normal managed handoff instead of waiting for the existing high percentage threshold.

- [ ] **Step 2: Add or adjust the policy without a new state machine**

Use the existing context and lead-rotation mechanisms. Do not add a second rotation controller.

- [ ] **Step 3: Run focused tests**

```bash
uv run pytest tests/test_context.py -q
```

- [ ] **Step 4: Run one live rotation**

Success requires the replacement to start the recorded next action within five minutes, retain visibility of active children and candidates, and require no operator input.

## Task 8: Run the combined PR2 validation

**Files:**

- Update: INFRA-215 experiment comment
- Update: this plan's retained-settings table

- [ ] **Step 1: Freeze the retained treatment**

Combine only experiments that independently passed. Record the prompt revision, policy values, Harness commit, model/profile, and PR2 issue set.

- [ ] **Step 2: Observe three ordinary PR2 candidates**

Do not inject artificial failures. Include normal review, CI, and at least one child-capacity refill.

- [ ] **Step 3: Compare with baseline**

Publish primary outcomes, efficiency measures, and guardrails. Mark workload differences explicitly.

- [ ] **Step 4: Keep winners, revert losers**

Any failed experiment becomes a concise Linear follow-up containing the observed evidence and smallest next hypothesis. Do not block PR2 on that follow-up.

- [ ] **Step 5: Close the throughput slice**

Declare this plan successful when three consecutive candidates complete without capacity prompts, unmanaged children, concurrent typechecks, inactive-cell bypass, or red-memory interruption, and at least one retention threshold is met.

## 2026-09-07 user-supplied efficiency findings and trials

Source: INFRA-215 comment 93bddd6a. These are reported observations and proposals supplied by the user, **not verified benchmarks**. Each finding below is one candidate trial under the operating rules above (rule 2: one variable per trial; rule 7: use existing telemetry; rule 8: a failed trial rolls back). Every trial's status is "proposed, unmeasured" until it runs.

### Finding 1: separate test concurrency from typecheck serialization

- **Observation (as reported):** the loan unit suite ran approximately 25 minutes with one Vitest worker after a prior tsc memory incident caused blanket single-threading.
- **Single variable:** `test_worker_cap` (test/Vitest concurrency), held independent of `serialized_command_classes` (which still serializes `typecheck` host-wide). The host-wide rule stays "one tsc at a time," not blanket single-threading of everything.
- **Measurement:** trial four Vitest workers on the same suite and record measured peak memory, wall-clock duration, and correctness (pass/fail parity with the one-worker run), from process/resource telemetry already sampled (operating rule 7). The approximately 7-minute duration is an estimate only, not a claim, until measured this way.
- **Guardrail(s):** resource admission still applies — no run may push available memory past the configured red boundary; a run that trips resource admission fails the trial and reverts to a lower worker count.
- **Retention threshold reference:** the plan's Retention threshold (25% lower candidate cycle time, 50% fewer discovery/control shell calls, or automatic lane refill within two minutes on 90%+ of completions) applies to the candidate this suite gates, not to the suite run in isolation.
- **Status:** proposed, unmeasured.

### Finding 2: reuse a pristine rehearsal database template

- **Observation (as reported):** two rehearsals of approximately 7 minutes each spent most of their time restoring a 2.4 GB dump.
- **Single variable:** `rehearsal_database` (`restore` today vs. `template-clone`, i.e. a restored-but-unhydrated template database cloned per run with `CREATE DATABASE ... TEMPLATE`).
- **Measurement:** record dump identity, schema identity, and template identity alongside every timing; measure restore time vs. clone time vs. total rehearsal-phase time separately, from existing rehearsal logs/timestamps (operating rule 7). No seconds-long-clone claim is retained without this measurement.
- **Guardrail(s):** confirm the template is unmodified and has no active connections at clone time; invalidate the template on any source-dump or schema change; never reuse a hydrated (already-run-against) target as if it were pristine.
- **Retention threshold reference:** plan Retention threshold, measured against rehearsal-phase duration specifically.
- **Status:** proposed, unmeasured.

### Finding 3: realistic-fixture checks in lane briefs

- **Observation (as reported):** a mocked projection omitted an id, a mocked application hid Date fields, and identical-identity fixtures hid a pin-linkage mismatch — three defects that mocks did not expose.
- **Single variable:** `fixture_realism` (mock-only today vs. `schema-shaped`, i.e. requiring at least one helper test that runs the real projection/application against a schema-shaped fixture).
- **Measurement:** count defects of this class (missing id, missing Date field, identity-linkage mismatch) caught before vs. after the requirement, from existing PR review/correction history (operating rule 7) rather than a new defect-tracking mechanism.
- **Guardrail(s):** the added test must exercise the actual boundary (real projection/application code), not mirror the existing mock; fixtures must cover distinct linked identities, required ids, and Date-bearing fields where relevant.
- **Retention threshold reference:** plan Retention threshold, plus the existing non-negotiable guardrail against increased review correction rounds.
- **Status:** proposed, unmeasured.

### Finding 4: return typecheck ownership to the producing lane

- **Observation (as reported):** nine lanes accumulated approximately 20 type errors that needed a separate repair lane to resolve.
- **Single variable:** `typecheck_ownership` (`producing-lane`: each lane requests the host-wide serialized-command permit after its own edits, runs its own check against its own worktree, and fixes its own failures before returning commit-ready, instead of deferring to a later repair lane).
- **Measurement:** measure permit queue time and integration rework (corrections needed after candidate submission) as two separate figures, from the existing typecheck-gate/permit telemetry and Git/GitHub correction history (operating rule 7). Bind each typecheck result to the tested revision (commit SHA) so a pass cannot be attributed to a later, different revision.
- **Guardrail(s):** the existing Task 2 non-negotiable guardrail (no concurrent typecheck processes on the host) is unchanged; this finding only changes who runs the check, not the one-at-a-time serialization.
- **Retention threshold reference:** plan Retention threshold, specifically "50% fewer discovery/control shell calls per candidate" and reduced integration rework.
- **Status:** proposed, unmeasured. Cross-referenced from Task 2 above.

### Finding 5: keep coupled edits together

- **Observation (as reported):** five corrections in one file were completed in a single lane; splitting a router from its coordinator across lanes took three passes to reconcile.
- **Single variable:** `coupled_edits` (`single-owner`: shared-file or otherwise coupled changes get one owner in fewer, larger slices; independent-file work stays maximally concurrent).
- **Measurement:** compare pass/round-trip count for coupled work items split across lanes vs. kept in one lane, from existing child-return and correction history (operating rule 7).
- **Guardrail(s):** do not reduce independent-file concurrency to enforce this — the change targets only genuinely coupled (shared-file or interface-coordinated) work, consistent with Task 4's "never allow concurrent writers in the same worktree" and "do not manufacture issues for individual files."
- **Retention threshold reference:** plan Retention threshold; workload mix note applies (record issue/candidate unit beside every measurement).
- **Status:** proposed, unmeasured.

### Finding 6: enforce explicit-file formatting

- **Observation (as reported):** a broad Biome directory invocation reformatted (and cost) an integration helpers file, requiring a re-fixture.
- **Single variable:** `formatting_scope` (`explicit-files`: formatters run only against explicitly named files, never a directory target).
- **Measurement:** count formatter-caused unintended-file incidents before vs. after, from existing transcript/Git-diff history (operating rule 7); evaluate whether a managed command wrapper/gate that rejects directory targets before mutation is warranted, with staged-file checks used only as verification (a pre-commit hook alone cannot recover arguments after the formatter has already run, so it is not sufficient on its own). Any such wrapper must cover bypass forms of the actual formatter launcher, not just its most common invocation.
- **Guardrail(s):** brief-level explicit-file-only guidance stays in force regardless of whether a mechanical gate is added; no directory-target formatter invocation is retained as acceptable.
- **Retention threshold reference:** plan Retention threshold; the existing non-negotiable guardrail against user-visible product regressions covers accidental reformatting/data loss from this class of incident.
- **Status:** proposed, unmeasured.

### Cross-cutting requirements for all six trials

Every trial above must retain, alongside its measurement: the exact software revision under test, immutable identity of the role-package/policy/experiment in effect, the workload and outcomes observed, and no more than one primary variable per comparison (or an explicitly labelled bundle when more than one changes together). These trials do not relax any roadmap guardrail or pause PR2 delivery; they run against ordinary PR2 work per operating rule 1.

## Retained-settings table

Fill this table as experiments complete; it is the sole configuration summary for the run.

| Experiment | Result | Retained value or behavior | Evidence link |
| --- | --- | --- | --- |
| Managed PR2 cell | Pending | — | — |
| Typecheck serialization | Pending | — | — |
| Lane refill | Pending | — | — |
| Candidate cadence | Pending | — | — |
| Lead ergonomics | Pending | — | — |
| Commit-ready returns | Pending | — | — |
| Context boundary | Pending | — | — |
| Test worker concurrency (finding 1) | not yet measured | — | — |
| Rehearsal database template (finding 2) | not yet measured | — | — |
| Realistic-fixture checks (finding 3) | not yet measured | — | — |
| Typecheck ownership by producing lane (finding 4) | not yet measured | — | — |
| Coupled-edit single ownership (finding 5) | not yet measured | — | — |
| Explicit-file formatting enforcement (finding 6) | not yet measured | — | — |

## Known repository baseline

Before this document was added, `uv run pytest -q` on `origin/main` produced `4 failed, 4161 passed, 3 skipped`. The four existing failures are CI-ledger acceptance tests:

- `tests/integration/test_codex_merge_acceptance.py::test_prior_ci_failure_blocks_intake_with_critical_packet`
- `tests/integration/test_fable_ready_acceptance.py::test_next_wake_reconciles_prior_ci_once_and_failure_blocks_intake`
- `tests/integration/test_fable_ready_acceptance.py::test_stale_rework_rejected_at_intake_leaves_the_ledger_failed`
- `tests/integration/test_fable_ready_acceptance.py::test_pr_change_after_admission_rejects_and_leaves_the_failure`

These failures are not a reason to stop the PR2 experiments, but any implementation task must run its focused tests and must not increase the baseline failure count.
