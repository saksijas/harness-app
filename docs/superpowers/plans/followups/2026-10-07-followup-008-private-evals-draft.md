<!-- Recovered draft. A Switchboard plan-mode run wrote this to its worktree's .switchboard/plan.md; the worktree was removed, and the text was recovered from the run's final message. Not reviewed. -->

# Brainstorm + plan followup 008: private evals

Task t_ef899b6e12d7 · done

I didn't write a plan file. You first asked for `.switchboard/plan.md`, but your later message said to stay read-only, so the whole design and plan are below. The superpowers brainstorming and writing-plans skills aren't installed in this session, so I followed their structure by hand.

# Follow-up 008: Private evals (design and plan)

## 1. Problem

The operator dropped SWE-bench Verified. There is no repeatable way to tell whether a change to prompts, the harness, personas or runtimes made deliveries better or worse. 008 asks for:
- a private set of 20–50 real Switchboard tasks, each with an acceptance check;
- one command that re-runs the set, records results per task and compares them with the last run;
- results that stay local, with live quota spent only when the operator starts a run;
- prompt and harness PRs (including 009's) that cite the eval delta.

What the repo already has:
- **The method, already argued through.** `docs/superpowers/reference/harness/docs/evals-and-baselines/infra-305-baseline.md` covers fixed start commits, a development/held-out split with a digest, config fingerprints, matched trials and an "insufficient evidence" rule. 016 item 9 says to take those rules and skip the Harness fixtures.
- **The numbers.** M4R's usage records (`core/usage.py`: `task_budgets` for agent seconds, tokens, cost and `cost_complete`) give time and cost. `workflows.cycles_used` and `rebuilds_used` give correction cycles. Steps, stalls and questions give the rest.
- **Ways to swap in eval behaviour without changing the delivery path:**
  - `engine.runners[kind]` can be replaced (`workflow/engine.py:570`, "tests replace `runners[kind]`").
  - `engine.gh_runner` can be injected (`workflow/intake.py:575`).
  - The remote-gitconfig `url.insteadOf` trick that E2E already uses to reach a local bare "GitHub".

**The key constraint.** An eval must run the candidate code (the PR branch), not the live daemon's `main`. So evals can't run as tasks inside the live daemon.

## 2. Options

| | Option | For | Against |
|---|---|---|---|
| A | Eval tasks as tagged deliveries in the live daemon | Shares capacity and the dashboard | Measures `main`, not the candidate. Mixes eval rows into the live database. Risks a real publish |
| B | **A separate, headless eval instance run in-process from the checkout**, with its own throwaway state dir. It is a real delivery engine, cut off at the outside boundaries | Measures exactly the code under test. Uses the real delivery recipe. Nothing in it can publish. Recovery after a crash works as usual | Shares accounts with the live daemon. Needs a small "eval instance" builder |
| C | A new workflow kind `eval` with its own recipe | Explicit | Kinds can't run M4's core steps today (`_perform_kind` raises on `RunCoreStep`), so it means engine changes. The eval recipe could drift from the delivery recipe |

**Recommendation: B.** Each eval task is a normal `deliver` workflow in the eval instance: plan → plan gate → build → freeze → validate → review → publish. Three boundaries are swapped, and the delivery code itself is unchanged:

1. **Remote.** Each task's repo is a clean clone whose "origin" is reached through `url.insteadOf`. It points to a local bare mirror that holds only the ancestors of `start_sha`. Admission's `fetch_target` therefore pins the start SHA by itself, and no future commits (which would contain the solution) are reachable.
2. **GitHub.** `gh_runner` answers only the login check, with a fixed login. Every other gh call fails loudly, so an accidental publish is impossible rather than just unlikely.
3. **Publish.** `engine.runners["publish"]` is an `EvalCapture` step. It records the candidate SHA locally and ends the step `published`, so the workflow ends `delivered` with no push.

A driver plays the operator, following a fixed answer policy (§3.4). After each workflow ends, the driver scores the latest candidate against hidden acceptance checks in the same offline sandbox that validation uses. Option C stays as the fallback if the spike shows swap 3 can't work.

## 3. Design

### 3.1 Task set format

The set is versioned and reviewed through PRs. It lives at `evals/` in harness-app by default, and `--set PATH` points elsewhere.

```
evals/set.yaml          # name, version, split_frozen_at, held_out_digest, gate_paths, defaults (budget caps, personas)
evals/tasks/<id>/task.yaml
evals/tasks/<id>/accept/  # hidden overlay: tests and artifacts the agent never sees
```

`task.yaml` fields:
- `id`, `repo` (a registered alias that the mirror is built from), `start_sha` (40 hex), `split` (`dev` | `held_out`), `difficulty`, `source` (provenance, for example "PR #21, M4R Task 6")
- `brief` (written from the plan task, never from the diff)
- `validation.commands` (what the builder's own validate step runs, visible to the agent)
- `accept.commands` and `accept.done` (prose: what counts as done)
- optional `budget`, `personas`, `answers` (for example `agent_config_gate: approve`), `nondeterminism`

**Digests.**
- Task digest: canonical `task.yaml` plus the overlay files.
- Set digest: over all task digests.
- `held_out_digest`: over the held-out task digests. `eval check` and `eval run` refuse when it changed after `split_frozen_at`, as in 305.

**Initial set (assumption): about 24 tasks.**
- About 16 harness-app tasks taken from M4R, M4S and M5 plan tasks. The hidden acceptance is the E2E scenario and artifact the original commit added.
- About 4 tasks from review-fix commits.
- About 4 jo-loans tasks, if allowed (open question 1).
- A mix of S, M and L sizes. About a third held out. No task that needs live Telegram, GitHub or Linear.

### 3.2 Scoring an attempt

The driver scores every attempt, whatever its terminal status:
- It makes a scratch worktree from the candidate SHA, taken from the mirror and never from the agent's workspace.
- It copies `accept/` over it and runs `accept.commands` in the validation sandbox, offline as in M4S.
- **passed** means every required command exits 0.

Outcomes:
- `passed`
- `failed_acceptance`
- `not_delivered:<cap|cycle_cap|manual|cancelled|gated>` (a draft left at the cycle cap is still scored)
- `infra` (sandbox or launch errors; reported, and excluded from paired comparisons)

### 3.3 Metrics per attempt (one `results.jsonl` row)

All numbers come from recorded rows, never from agent text, following the ledger rule:
- outcome and the result of each accept command
- review verdict
- `cycles_used`, fix-ups, rebuilds, plan revisions
- operator questions, stalls and restarts
- agent minutes, wall minutes and capacity-wait minutes
- tokens, cost and `cost_complete`
- models, runtimes and accounts used
- workflow id and instance path, for drill-down

### 3.4 Answer policy (driver as operator)

| Question | Answer |
|---|---|
| Plan gate | Approve (`by: eval`) |
| Agent-config gate | Per the task's `answers`, default refuse, which gives outcome `gated` |
| Routine or decision question | Fixed text: "No operator is available during this eval; decide and state your assumption." Counted |
| Cap question | Stop, giving outcome `cap` |
| Failure question | Stop, recording the failure kind |

The eval instance has no orchestrator, Telegram, Linear or web, and no intake source other than an `EvalSource`.

### 3.5 Fingerprint (`run.json`)

- Switchboard version, checkout git SHA and a dirty flag
- separate digests for the package code, `workflow/prompts` with schemas, and the persona rows in use (seeded from `personas_seed.yaml`, or `--personas-from-live`, which copies the live rows read-only)
- runtime binary versions and model ids
- a normalized digest of the relevant settings (delivery caps, budget, egress)
- the per-task budget
- the set and held-out digests

**Comparison key.** The fingerprint minus timestamps. A changed budget makes two runs not comparable.

### 3.6 Comparison and report

`eval report <run> --against <run|last>`. By default it compares with the last finished run on the same split.

- **Pairing.** Tasks are paired only when their task digests are equal, and the report says which tasks were dropped.
- **Per-task table.** Outcome flips, cycles, agent minutes and cost, each with its delta.
- **Totals.**
  - pass rate (x/N)
  - flips as +a/−b, with a sign-test p-value
  - median deltas for cycles, minutes and cost
  - which fingerprint parts changed
- **Verdict label.** `better`, `worse`, `no clear change` or `insufficient evidence`. The last applies below 10 paired tasks, or when more than 20% of tasks are infra. Lower cost never counts as better if the pass rate dropped.
- **Noise floor.** If an A/A run (two runs on identical config, to measure plain run-to-run noise) exists for the set, the report shows its flip count.
- **Format.** Markdown, laid out like `ledger.md`.

### 3.7 Local only, and runs only when started

- **Results location.** `<db dir>/evals/`, following the `validation_log_dir` default pattern, or `settings.eval_dir`:
  - `ledger.jsonl`: the append-only index of runs
  - `runs/<id>/{run.json, results.jsonl, report.md, instance/}`
- **Nothing starts by itself.** No scheduler, and no 003/004 job may start an eval.
- **Explicit start.** `eval run` prints the task count and an estimate from the previous run's medians, and needs `--yes` (or an interactive yes).
- **Server mode.** Runs as the daemon user, e.g. `sudo -u switchboard uv run switchboard eval run --config /etc/switchboard` from the candidate checkout.

### 3.8 Gate

- `switchboard eval cite <run>` prints an "Eval delta" block: the run and against-run ids, the code SHA and prompt digest, the set digest and the summary line.
- harness-app's review checklist gets one item. A PR that touches `gate_paths` must carry an Eval delta block whose code SHA equals the PR head. The default `gate_paths` are `workflow/prompts/**`, `workflow/prompting.py`, `personas_seed.yaml`, `runtimes/**`, `AGENTS.md`, `CLAUDE.md` and skills.
- 009 later attaches the block automatically.
- There is no CI here, so the gate is enforced in review.

### 3.9 CLI

| Command | What it does | Spends quota? |
|---|---|---|
| `eval check` | Validates the set | No |
| `eval fingerprint` | Prints the fingerprint of the current checkout | No |
| `eval run [--split dev\|held_out\|all] [--tasks …] [--repeat N] [--parallel N] [--yes] [--resume RUN]` | Runs the set | Yes |
| `eval report` | Compares two runs | No |
| `eval list` | Lists runs | No |
| `eval cite` | Prints the Eval delta block | No |

On any refusal, every command prints one line and exits 2, like `workflow_cli.py`.

### 3.10 Acceptance criteria

1. `eval check` validates the set: schema, the start SHA exists in the repo, overlay paths stay inside the task, and the held-out digest is unchanged.
2. One command, `eval run --yes`, runs the chosen split, writes `results.jsonl`, `report.md` and a ledger line, and `--resume` finishes an interrupted run.
3. Every attempt records outcome, cycles, agent and wall time, tokens, cost (and whether it is complete), and questions.
4. Reports compare with the last comparable run, show flips, the sign test and the label, and name the changed fingerprint parts.
5. Isolation:
   - No network use beyond the agent runtimes.
   - No gh call except the login check, and no push.
   - No Telegram, Linear or web clients are built.
   - No write to the live state database.
6. The agent's workspace can't reach commits after `start_sha` or the overlay files.
7. Nothing runs without an explicit command and `--yes`.
8. The gate checklist item and `eval cite` exist and are documented. 008 moves to `planned` in the README index.
9. The first real set exists, with 20–50 tasks, and one A/A run has measured the noise floor.

## 4. Ways it could fail (written down before any code, per AGENTS.md)

- **Solution leaks.** Future history reaches the workspace through a shared object store, `--all` refs or the account's memory. Overlay files reach the workspace.
- **Publish leaks.** A publish or Linear write-back happens anyway, or the eval instance touches the live database or live worktrees.
- **Account collisions.** An eval run and the live daemon on the same accounts, with capacity not seeing the other side.
- **Noise read as signal.** Run-to-run noise mistaken for an effect, or the prompts tuned on the held-out tasks.
- **Task rot.** Old SHAs whose dependencies can't be installed offline in the sandbox.
- **Runaway cost.** A run with no caps.
- **Interrupted runs.** Laptop sleep, or an instance left running.
- **Result-format drift.** Old result rows becoming unreadable after a format change. Rows carry a format version.
- **Mismatched comparisons.** Comparing runs with different budgets or task digests.

## 5. Implementation plan

Working name **M6E**; you can rename it. Fences read `# M6E Task n`. Tests are E2E under `switchboard/tests/e2e/` with a new `m6e_harness.py` world built on `m4_harness.World`. It uses fake runtimes, a fixture repo whose history holds a start commit and a later solution commit, the socket guard, and deterministic artifacts `artifacts/m6e_*.e2e.json`.

**Wave 0**
- **Task 0, spike (S).** Prove each swap in a throwaway world, as a note for the execution record:
  - (a) the `engine.runners["publish"]` override ends a delivery `delivered` with no push;
  - (b) the login-only `gh_runner` passes `_check_github`;
  - (c) a truncated mirror plus `insteadOf` passes `slug_for`, `repo_guard` and `fetch_target`, and `refuse_shallow` is fine because the clone keeps full history;
  - (d) harness-app at an older SHA validates offline.

  If (a) fails, switch to Option C for Task 5.

**Wave 1 (parallel)**
- **Task 1: task set (M).** `src/switchboard/evals/{__init__,taskset}.py` and `eval_cli.py` (`check`), plus a fenced `cli.py` hook. E2E `test_m6e_taskset.py`: a good set passes, held-out tampering is refused, a bad SHA and an escaping overlay are refused, and nothing is spent.
- **Task 2: fingerprint (S).** `evals/fingerprint.py` and `eval fingerprint`. E2E: changing a prompt file changes only the prompts digest. Artifact.
- **Task 3: mirror and clone (M).** `evals/mirror.py`: a bare mirror built by fetching `<sha>:refs/heads/<default>`, a clone for the RepoConfig path, and the `remote.gitconfig` mapping. E2E `test_m6e_isolation.py`: the workspace's `rev-list --all` is a subset of the ancestors of `start_sha`.
- **Task 4: results ledger (S).** `evals/ledger.py`: run dir layout, `run.json`, `results.jsonl`, the `ledger.jsonl` index and the format version. E2E is covered through Task 8.

**Wave 2**
- **Task 5: eval instance (L; needs 1 and 3).** `evals/instance.py` builds a Config from the live config:
  - keeps accounts, runtimes, budget and egress;
  - uses its own state dir and the eval repos;
  - turns off Telegram, Linear, web and the orchestrator;
  - installs the login-only gh runner and `EvalCapture` (`evals/capture.py`);
  - registers `EvalSource`;
  - starts and stops Core and the engine headless.

  E2E: gh calls are only `login`, the bare remote gets no push, and the socket guard sees no other traffic.
- **Task 6: answer policy (M; needs 5).** `evals/answers.py`. E2E: a decision question gets the fixed text and is counted, a cap question ends `cap`, and the agent-config gate is refused with outcome `gated`.
- **Task 7: scoring (M; needs 1 and 3).** `evals/score.py` reuses `workflow/validation.py`'s sandbox runner with the accept commands. E2E: the overlay never appears in the agent's workspace.

**Wave 3**
- **Task 8: `eval run` (L; needs 4–7).** `evals/runner.py`: confirmation and estimate, admitting tasks through `admit_delivery` with source `eval`, `--parallel`, `--split`, `--tasks`, `--repeat` and `--resume`. E2E `test_m6e_run.py` with 3 fixture tasks (one passes; one passes visible validation but fails the hidden check; one hits the cycle cap):
  - artifact `m6e_run.e2e.json`;
  - a crash mid-build followed by `--resume` gives the same results;
  - without `--yes`, nothing starts (the fake runtime records no start).
- **Task 9: compare, report and cite (M; needs 8).** `evals/compare.py`, `evals/report.py`, and `eval report`, `list` and `cite`. E2E `test_m6e_compare.py`: a second run with a changed prompt flips one task, giving `+1/−0` and "insufficient evidence". Artifacts: `m6e_compare.e2e.json` and a golden `report.md`.

**Wave 4**
- **Task 10: first real set (L, mostly curation).** `evals/` in harness-app with about 24 tasks; `eval check` passes; the operator reviews the briefs.
- **Task 10b, live (operator-started).** One dev run, then an A/A rerun to measure noise. Results go into the execution record.
- **Task 11: docs and gate (S).**
  - Docs: an "Evals" section in `deploy/README.md`, a short section in `HOW-IT-WORKS.md`, the review checklist item and a CHANGELOG entry.
  - Follow-ups: 008 moves to `planned (M6E)` in `followups/README.md`.
  - Ledger: an estimate line in `ledger.md`, written before work starts.
  - A doc test, `test_docs_m6e.py`.
- **Task 12: doctor (S).** Three new doctor lines: the eval dir is writable and not inside a repo, no eval instance is left running, and the set check is listed.

**Ledger estimate:** 14 tasks (0–12 plus 10b), 5 waves, about 4–5 h of active build time. The live runs (10b) are extra, probably several hours each; the first run will give the real number.

**Main risks:**
- **Swap 3 (publish) not working.** Task 0 checks it first.
- **Offline dependencies at old SHAs.** Also checked in Task 0. Fallback: only pick start SHAs whose lockfile matches a cached environment.
- **Quota clashes with live work.** Default `--parallel 1`, plus a warning when the live daemon has active runs.
- **Noise.** The A/A run, plus a label that defaults to insufficient evidence.

## 6. Assumptions

- Option B, with the plan gate auto-approved. Plan quality is judged only by the final outcome.
- The set lives in harness-app `evals/`. Results go to `<db dir>/evals/`.
- About 24 tasks, about a third held out. Gate runs use the dev split and one repeat; held-out runs are kept for milestone checks.
- Personas are seeded from `personas_seed.yaml` by default.
- The gate is a review checklist item, not a blocking CI check.

## 7. Open questions

1. Where should the task set live, and may jo-loans code go into harness-app's `evals/`, or should it be a local-only set?
2. Is auto-approving the plan gate acceptable for evals?
3. For gate runs, one repeat or two? Is the "better/worse" threshold right?
4. Can evals run while the live daemon works on the same accounts, or should `eval run` refuse while live runs are active?
5. Should personas come from the seed file or from the live database?
6. Should the gate stay advisory in review or become blocking?
7. Milestone name and its order against 007 and 009?
8. Later: should the operator be able to start evals from the phone (an orchestrator tool) and get a Telegram summary?
9. Should there be a cost ceiling per eval run, and how much?
