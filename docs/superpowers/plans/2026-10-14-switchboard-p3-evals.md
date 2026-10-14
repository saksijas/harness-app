# Switchboard Phase 3 (private evals) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One command re-runs real work on the code under test and says whether a change made Switchboard **better, worse, or not clearly different**. It covers two kinds:
- **delivery evals:** a past task, re-done from its start commit and judged by hidden acceptance tests;
- **review evals:** a past PR, re-reviewed blind and judged against the real human review comments.

The first set is **built from git history**, so the operator doesn't need to run the harness first.

**Architecture:**
- **A headless eval instance** runs in-process from the checkout under test, on a throwaway state dir. This is the 008 draft's Option B. It is a real delivery engine cut off at three boundaries:
  - a mirror that holds only `start_sha`'s ancestors;
  - a login-only `gh` runner;
  - an `EvalCapture` publish step that records the candidate SHA instead of pushing.
- **A driver plays the operator** with a fixed answer policy.
- **Scoring** runs hidden acceptance commands in the offline validation sandbox.
- **Storage:** results are files under `<db dir>/evals/`, with **no migration**. Prompt digests are added to existing run events.

**Tech Stack:** Python 3.13 + uv, the existing workflow engine and validation sandbox, `gh` (read-only, for harvesting), `claude_agent_sdk` (only the review-eval judge, tool-less), pytest E2E worlds.

**Spec:**
- Roadmap Phase 3: items **008** (private evals) and **CC5** (the control-center eval method), in [`../followups/README.md`](../followups/README.md).
- The 008 draft [`followups/2026-10-07-followup-008-private-evals-draft.md`](followups/2026-10-07-followup-008-private-evals-draft.md): its §2 Option B, §3 design (task format, scoring, metrics, answer policy, fingerprint, comparison, local-only, gate, CLI) and §4 failure list are this plan's design.
- The operator (2026-10-14): "I will run it [the harness] after evals are done". That is why the first set comes from git history.

Paths: `sb/` = `switchboard/src/switchboard/`, `tests/` = `switchboard/tests/`.

## Global Constraints

- **Never publishes:** in an eval instance, `gh` answers only the login check (everything else fails loudly), publish is `EvalCapture`, and there is no Telegram, Linear, web or orchestrator. **It never writes the live state database or live worktrees.** A test asserts the live db's mtime and row counts are unchanged after a run.
- **No solution leaks:** the agent's workspace can reach only `start_sha` and its ancestors. Hidden acceptance files (`accept/`) are never in the workspace. Review evals never see the PR's later comments, reviews or commits. Runs that read them are flagged **contaminated** and excluded.
- **Quota only on request:** `eval run` prints the task count and an estimate, and needs `--yes`. There is no scheduler, and no 5a or 004 job may start an eval. The default is `--parallel 1`, and it warns when the live daemon has active runs.
- **Local only:** results go to `<db dir>/evals/` (or `settings.eval_dir`), never uploaded. Harvesting reads GitHub through the Phase 2a read-only `gh` layer (`sb/prwatch/gh_reads.py` patterns) and writes nothing to GitHub.
- **No migration:** prompt digests ride on existing `run.*` event payloads. Outcome tables are derived at read time.
- **Testing (AGENTS.md):** E2E with fake runtimes and a fixture repo whose history holds start and solution commits. `P3World` lives in `tests/e2e/p3_harness.py` (Task 1). Artifacts are `p3_*.e2e.json`. Failure modes come first, from draft §4.
- **The judge (review evals) uses one model-call helper:** `sb/core/model_call.py`, created here if Phase 5a hasn't landed it yet, with Phase 2a's judge moved onto it with no behaviour change. It is tool-less, with no settings. Reference calibration is a stored file, never live.
- **Fences:** `# P3 Task <n>`. **Commit trailer:** the implementing model's own line.

## Review Focus

1. **A leak that makes a task look solved:** future commits through `--all` refs, the object store or reflogs; the overlay copied into the workspace; a review eval that reads the PR's later comments. Pinned in Task 3 (`test_workspace_sees_only_ancestors`) and Task 7 (`test_contaminated_review_excluded`).
2. **An accidental publish or a write to live state.** Pinned in Task 3 (`test_eval_instance_cannot_publish_or_touch_live`).
3. **Noise read as signal:** two identical runs (A/A) must come out "no clear change", and fewer than 10 paired tasks must come out "insufficient evidence". Pinned in Task 6 (`test_labels`).
4. **Runaway cost:** a run with no caps, a stuck task, or a laptop sleeping mid-run. Expected: a per-task budget, a per-run `--max-usd`, and `--resume` that finishes the same results. Pinned in Task 5 (`test_caps_and_resume`).
5. **Harvested tasks that can't be scored:** old dependencies that won't install offline, PRs with no tests, or flaky tests. Expected: the harvester rejects them with a reason, and only tasks whose hidden tests fail at `start_sha` and pass at the merge commit are accepted. Pinned in Task 2 (`test_harvest_keeps_only_scoreable`).

---

## Decisions (made for this plan; change any)

| # | Question (draft §7) | Pick |
| --- | --- | --- |
| E1 | Where does the set live? | `evals/` in each repo the operator allows (harness-app first). A repo flag `evals: local` keeps a private repo's set in `<db dir>/evals/sets/<alias>/` instead, never committed |
| E2 | Auto-approve the plan gate in evals? | Yes (`by: eval`). Plan quality is judged by the outcome |
| E3 | Repeats for gate runs | 1. The noise floor comes from an A/A pair, and `--repeat 2` is for milestone runs |
| E4 | Run beside the live daemon? | Allowed, with a warning and `--parallel 1`. `--exclusive` refuses while live runs are active |
| E5 | Personas | Seeded from `personas_seed.yaml`. `--personas-from-live` copies live rows read-only |
| E6 | Gate | Advisory: a review-checklist item plus `eval cite`. It becomes blocking only after 3 stable A/A runs |
| E7 | Cost ceiling | `--max-usd` (default 20.00 per run). The run stops cleanly when reached and marks the rest `not_run` |
| E8 | Harvest source | Merged PRs in an allowed repo. The brief is the PR title and body (cleaned and fenced), or the linked issue. `start_sha` is the merge's first parent. The hidden tests are the test files the PR added or changed. The **acceptance rule**: they fail at `start_sha` and pass at the merge |
| E9 | Review-eval reference | The human review comments on the PR at the time of its first review (comments, reviews and inline threads before the head moved). The real PR's later fixes help classify each comment as a real issue (fixed) or a dismissed one |

## File map

| File | Task |
| --- | --- |
| `sb/evals/{__init__,taskset}.py`, `sb/evals/cli.py`, `sb/cli.py` (`eval` group), `tests/e2e/p3_harness.py` | 1 |
| `sb/evals/harvest.py` | 2 |
| `sb/evals/{mirror,instance,capture}.py` | 3 |
| `sb/evals/{answers,score}.py` | 4 |
| `sb/evals/{fingerprint,ledger,runner}.py` | 5 |
| `sb/evals/{compare,report}.py` | 6 |
| `sb/evals/review/{__init__,replay,contamination,match,judge}.py`, `sb/core/model_call.py` | 7 |
| `sb/core/runs.py` / `sb/workflow/agent_steps.py` (the prompt digest on run events), `sb/evals/outcomes.py` | 8 |
| `evals/` in harness-app (first set), docs, the review checklist | 9 |

## Waves

A: 1. B: 2, 3 (each needs 1). C: 4 (3), 5 (3), 8 (1). D: 6 (5), 7 (3, 5). E: 9 (2, 6, 7).

This phase runs beside Phase 2b and 2e. It shares only `sb/cli.py` (a fenced group) and run-event payloads (Task 8). Sizes: T1 M, T2 L, T3 L, T4 M, T5 M, T6 M, T7 L, T8 S, T9 M, final review. Weight 22 + 4 = 26.

---

### Task 1: Task set format, `eval check`, `P3World`

**Interfaces:**
- **Format:** draft §3.1, exactly: `evals/set.yaml` (`name`, `version`, `split_frozen_at`, `held_out_digest`, `gate_paths`, `defaults`) and `evals/tasks/<id>/task.yaml` (`id`, `kind: delivery|review`, `repo`, `start_sha`, `split`, `difficulty`, `source`, `brief`, `validation.commands`, `accept.commands`, `accept.done`, optional `budget`, `answers`). A `review` task has `pr: {slug, number, head_sha, reference_file}` instead of `accept`.
- **Digests:** the task digest is over the canonical `task.yaml` plus the overlay files. The set digest is over the task digests. `held_out_digest` is over the held-out tasks. `check` and `run` refuse a changed held-out digest after `split_frozen_at`.
- **Loading:** `load_set(path) -> EvalSet`, `check(set, repos) -> list[Problem]`. Problems: bad schema, a `start_sha` that isn't in the repo, an overlay path that escapes the task dir, held-out tampering, a duplicate id.
- **CLI:** `switchboard eval check [--set PATH]`. It exits 2 with one line per problem.
- **`P3World`:**
  - a fixture repo with commits `c0` (start) and `c1` (solution adds a function plus a test);
  - fake runtimes with scripted builders;
  - `set_dir`;
  - `live_db_snapshot()`.

- [ ] Scenario `test_p3_taskset`: a good set passes; held-out tampering, a bad SHA and an escaping overlay are each refused with a reason; nothing is spent (fake runtime starts == 0). RED, implement, run with artifacts, then without. Commit.

### Task 2: Harvest tasks from git history (E8)

**Interfaces:**
- `harvest(repo_alias, *, since, limit, kinds) -> HarvestReport`, which lists merged PRs. It uses the `gh` read layer with a new allowlist shape, `pr list --state merged --json number,title,body,mergeCommit,baseRefName,files,mergedAt --limit N` (fenced in an `evals` allowlist module, not 2a's).
- For each **delivery** candidate:
  1. `start_sha` = the merge's first parent;
  2. the hidden tests = the PR's added or changed test files (paths under `tests/`, `*_test.*`, `*.test.*`, `test_*.py`);
  3. `accept.commands` = the repo's configured test runner over exactly those files.

  **Validate:** in the offline sandbox, the commands fail at `start_sha` + overlay and pass at the merge commit. Otherwise reject with a reason: `no_tests`, `passes_at_start`, `fails_at_merge`, `offline_install_failed` or `flaky` (3 runs disagree).
- For each **review** candidate (PRs with ≥ 1 human review comment):
  - `pr.head_sha` = the head at the first review;
  - the reference file = those comments, normalized as `{id, path, line, body, author, outcome: fixed|dismissed|unknown}`;
  - the outcome comes from whether a later commit touched that region, or the thread was resolved.
- The brief is the PR title and body with HTML comments removed, closing words broken, and at most 4,000 chars. It is written to `task.yaml` inside a fence marker. Operator review comes next.
- **Output:** candidates written to `<set>/candidates/<id>/` plus `harvest-report.md`. `switchboard eval accept <id>...` moves chosen candidates into `tasks/`, and nothing enters the set without it.
- **CLI:** `switchboard eval harvest --repo <alias> [--since 180d] [--limit 60] [--kinds delivery,review]`.

- [ ] Scenarios: `test_harvest_keeps_only_scoreable` (fixture PRs: a good one, one with no tests, one that passes at start, one flaky → exactly one kept, and three rejected with reasons); a review candidate's reference has the right outcomes; harvest makes no GitHub write (the fake `forbidden` is empty). Commit.

### Task 3: Mirror, eval instance, capture (draft §2 Option B, Tasks 0, 3 and 5)

**Interfaces:**
- **Spike first:** the draft's Task 0 (a)–(d) as a scenario note. If the publish override fails, record it and use the fallback (a dedicated `eval` workflow kind) under a ruling.
- `build_mirror(repo, start_sha, dest) -> Path` makes a bare repo holding only `start_sha` and its ancestors (fetch `<sha>:refs/heads/<default>`), with no other refs and no reflog. `clone_for_eval(mirror, dest) -> Path` plus a `url.insteadOf` gitconfig.
- `EvalInstance(config, *, state_dir, repos, budget)` is an async context manager. It builds a Config from the live one (accounts, runtimes, budget and egress kept; its own state dir; Telegram, Linear, web and orchestrator off), installs the login-only gh runner and `EvalCapture`, registers `EvalSource`, and starts and stops Core and the engine headless.
- `EvalCapture` records the candidate SHA in `capture.json` and ends publish `succeeded`, with no push.

- [ ] Scenarios: `test_workspace_sees_only_ancestors` (`rev-list --all` in the agent's workspace ⊆ the ancestors of `start_sha`; `c1` is unreachable; no `accept/` path exists); `test_eval_instance_cannot_publish_or_touch_live` (gh calls == [login]; the bare remote has no new refs; the live db snapshot is unchanged; the socket guard sees no other traffic). Commit.

### Task 4: Answer policy and scoring (draft §3.2–3.4)

**Interfaces:**
- `answers.py` holds the table in draft §3.4 exactly. Decision questions get the fixed text `"No operator is available during this eval; decide and state your assumption."` and are counted.
- `score(task, candidate_sha, sandbox) -> Score`: a scratch worktree from the **mirror's** copy of the candidate, never the agent's workspace, plus the overlay, then `accept.commands` in the offline sandbox.
- Outcomes are exactly the draft's: `passed`, `failed_acceptance`, `not_delivered:<cap|cycle_cap|manual|cancelled|gated>`, `infra`.

- [ ] Scenarios:
  - three fixture tasks: one passes, one passes the visible validation but fails the hidden tests, and one hits the cycle cap;
  - a decision question gets the fixed text and is counted;
  - the agent-config gate is refused → `gated`.

  Commit.

### Task 5: Fingerprint, ledger, `eval run` (draft §3.5, §3.7, Tasks 2, 4 and 8)

**Interfaces:**
- **Fingerprint:** draft §3.5 exactly. `prompts_digest` covers `workflow/prompts/**`, `workflow/prompting.py` and the persona rows in use. The comparison key is the fingerprint minus timestamps.
- **Ledger:** `<eval_dir>/ledger.jsonl`, plus `runs/<id>/{run.json, results.jsonl, report.md, instance/}`. Rows carry `format: 1`.
- **CLI:** `switchboard eval run [--split dev|held_out|all] [--tasks …] [--repeat N] [--parallel N] [--max-usd X] [--exclusive] [--yes] [--resume RUN]`. It prints the count and an estimate from the last run's medians, and refuses without `--yes`.
- **Rows:** each `results.jsonl` row has the draft §3.3 metrics, all from recorded rows.

- [ ] Scenarios:
  - `test_caps_and_resume`: a per-task budget stop gives `not_delivered:cap`; `--max-usd` reached gives `not_run` for the rest; a crash mid-build plus `--resume` gives the same results;
  - without `--yes`, nothing starts;
  - a prompt-file change changes only `prompts_digest`.

  Commit.

### Task 6: Compare, report, cite (draft §3.6, §3.8)

**Interfaces:**
- `compare(a, b) -> Comparison`:
  - pairs tasks by equal task digest, listing the dropped ones;
  - counts flips `+a/−b` with a sign-test p-value;
  - reports the median deltas;
  - lists the changed fingerprint parts;
  - adds the noise floor from the latest A/A pair when one exists.
- **Label:** `better | worse | no clear change | insufficient evidence`. It is `insufficient` under 10 paired tasks or when more than 20% are infra. Lower cost never counts as better when the pass rate dropped.
- **CLI:** `switchboard eval report <run> [--against <run|last>]`, `eval list`, and `eval cite <run>`, which prints the "Eval delta" block from draft §3.8.

- [ ] Scenario `test_labels`: an A/A pair → "no clear change"; a changed prompt flipping 1 of 3 → "insufficient evidence"; a synthetic 12-task pair with +6/−0 → "better"; a cost drop with a pass-rate drop → not "better". A golden `report.md` artifact. Commit.

### Task 7: Review evals (CC5)

**Interfaces:**
- **`replay`:** runs the M4 **review step only** on an eval instance at `pr.head_sha`, with the PR's diff against its base, the review prompt and personas under test, and no access to the PR's later state.
- **`contamination`:** scans the review run's transcript and tool calls. Any read of the PR's comments, reviews or later commits (a `gh pr view --comments` call, an API path for comments, a fetch of `refs/pull/*`, or a file under `.git` holding later objects) marks the run `contaminated`. It doesn't count.
- **`match`:** code proposes candidate pairs (each finding against each reference comment with the same file and line within 12, or text similarity ≥ 0.3).
- **`judge`:** a tool-less cheap model decides each pair `same | different`, with both texts fenced.
  - **Calibration:** `evals/review/calibration.jsonl` holds 60 pairs labelled once by a stronger model, offline and stored. The judge must agree on ≥ 85% before its numbers are used, otherwise the report says "judge uncalibrated".
- **Metrics per PR:**
  - **recall** of `fixed` reference comments;
  - **false-alarm rate**: findings with no match that a human didn't raise. This is shown, not scored as wrong, because reviewers can be right where humans were silent;
  - **matches on dismissed comments**: shown separately.
- **Reporting:** results join `results.jsonl` with `kind: review`, and the report gets a review section.

- [ ] Scenarios: `test_contaminated_review_excluded` (a scripted reviewer that reads comments → excluded); recall and false alarms on a 3-PR fixture with a scripted judge; the calibration gate refuses use below 85% agreement. Commit.

### Task 8: Prompt labels and outcome tables in the product (P3.4)

**Interfaces:**
- Every agent run's `run.started` event payload gains `prompt_digest` (same as the fingerprint's `prompts_digest`) and `persona_digest`.
- `outcomes.py`: `review_outcomes(core, *, since) -> list[{prompt_digest, finding, outcome: posted|dismissed|fixed}]` is derived at read time:
  - **posted:** delivery review packets that went into a correction;
  - **fixed:** a correction resolved it;
  - **dismissed:** the operator overrode it, or the re-review dropped it.
- **CLI:** `switchboard eval outcomes [--since 30d] [--by prompt]` prints the table per prompt digest (P3.5's CLI half; the dashboard view comes after Phase 2e).

- [ ] Scenarios: the digest appears on run events; a delivery with one correction gives the right posted/fixed rows; the digest changes when a prompt file changes. Run the M4 E2E suites whose artifacts include `run.started`, and refresh them in this commit. Commit.

### Task 9: The first real set, the baseline, docs

- [ ] **Step 1:** harvest harness-app. Target 16–30 delivery tasks and 6–10 review tasks, about a third held out, with the split frozen. The operator approves `eval accept` on the shortlist; the controller prepares the shortlist and a reviewer agent checks each brief for leaks.
- [ ] **Step 2 (live, operator-started):** one dev run on `main`, then an A/A rerun. Results go into the execution record as the **baseline**.
- [ ] **Step 3:** docs:
  - HOW-IT-WORKS "Evals" section;
  - the review checklist item (PRs touching `gate_paths` carry an Eval delta block);
  - roadmap: delete 008 and CC5, add a Done line, add Phase 0 item **L-P3** (a baseline exists and A/A shows "no clear change"), add placeholder **026 — Phase 3 leftovers**.

  Commit.

---

## Self-review

- **Draft coverage:** §3.1 (Task 1), §3.2–3.4 (Task 4), §3.5 and §3.7 (Task 5), §3.6 and §3.8 (Task 6), §3.9 (Tasks 1, 2, 5, 6, 8), §3.10 (AC1–8 across Tasks 1–6, AC9 in Task 9). CC5 (Task 7). P3.1 (Tasks 2 and 9), P3.2 (Task 7), P3.3 (Task 7's judge and calibration), P3.4 (Task 8), P3.5 (Task 8's CLI; UI later).
- **Failure list (draft §4):** leaks (Task 3, 7); publish (Task 3); collisions (E4, Task 5); noise (Task 6); task rot (Task 2's offline rule); runaway cost (Task 5); interrupted runs (`--resume`); format drift (`format: 1`); mismatched comparisons (pairing by digest).
- **No migration.**
