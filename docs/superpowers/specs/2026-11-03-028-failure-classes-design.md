# 028: Failures classified against the base commit

**Date:** 2026-11-03. **Status:** spec written by the agent under the operator's standing approval to work autonomously (no live review). **Roadmap:** item 028 in `docs/superpowers/followups/README.md`.

## 1. Problem

When a required check fails, Core cannot tell whether the candidate broke it or the base was already red. The builder then spends turns on failures it did not cause, and the reviewer and the operator see noise.

## 2. Where checks run today (what changed since the item was written)

The item was written against Deliver, whose validate step (`workflow/validation.run_validation`) wrote `validations` and `validation_receipts` and fed the correction prompt. 031 replaced Deliver with composed workflows (`compose/`): `run_validation` has no caller left, and there is no Core correction prompt and no Core review gate on checks. The orchestrator drives the task through its tools and decides when to re-brief a builder or spawn a reviewer.

The one place Core still runs a repository's configured validation commands is the **`test` helper kind** (`helpers/test_kind.py`, P2c Task 4): an agent (a builder, a reviewer, a plain task's run) asks for a `test` helper; Core runs every configured command, offline, in the sandbox runner, in a detached checkout of the agent's latest commit, and answers the agent with one line per command plus the tail of the first failure. That answer is what the builder fixes from, what a reviewer reads, and what the orchestrator sees in agent summaries.

So 028 lands in the `test` helper. The item's three outcomes map like this:

| Item says | Here |
|---|---|
| Only regressions go into the correction prompt | The `test` helper's answer names only regressions as failures to fix; inherited, flaky and broken-command failures are marked as notes, "not yours to fix". |
| Only regressions block the review | The answer's verdict line is `Regressions: N` (0 means the checks are clean for this change). No Core gate exists to change. |
| Notes to reviewer and operator | The reviewer reads the same answer. The operator gets one notice per repo per base SHA for inherited failures, and one per repo, command and base SHA for a broken command. |
| Receipts record the class and the base result | A new table `check_classes` holds, per failed required command of a `test` request: the class, the head, base and confirm exit codes, the base SHA and the failing test ids. Base results are kept in `base_checks`. |
| "inherited: N failures" on the task page | The task page's helper card shows the counts for a `test` request ("Inherited: 2 · Flaky: 1"). |

## 3. Classification

For each **required** command that fails at the head (exit code not 0, or timed out):

1. **Base run.** Core runs the same command once at the base SHA, in the same runner (same sandbox, offline), in a second detached checkout. The base result is cached per (repo, base SHA, command digest) in `base_checks`, so a builder that asks for `test` five times pays for the base run once.
2. Classes, in this order:
   - **broken command:** the command cannot run at the base either: the base run's preflight or launch fails (`SandboxRefusal`, `OSError`, preflight not 0), or both runs are environment failures (`validation.environment_failure`: exit 126/127, exit 64, a command-level permission denial);
   - **inherited:** the base fails *the same way* (§3.1);
   - **regression:** the base passes, and a **confirming re-run** at the head fails again; or the base fails differently (§3.1);
   - **flaky:** the base passes and the confirming re-run at the head passes.
3. An optional command's failure is not classified; its line says `(optional)`.
4. No base: when Core cannot find a base SHA, or the base is the head, the failure is **unclassified** and reads as today (a failure to fix).

### 3.1 "The same way"

- Both timed out: the same way.
- Otherwise the exit codes must be equal.
- When failing test ids can be read from **both** outputs (§3.2), every head id must be among the base's ids. Head ids the base does not have make it a **regression**, and the answer lists those new ids; the ids both share are listed as inherited.
- When ids cannot be read from both, equal exit codes are enough.

### 3.2 Failing test ids

Parsed from the output tail Core already keeps (the last 200 lines, 64 KB), never from the full log. Formats read: pytest (`FAILED path::name`), Go (`--- FAIL: TestX`), cargo (`test name ... FAILED`), vitest (`FAIL file > name` and `× name`), jest (`● Suite › name`). Ids are text the candidate's command printed: each is cut to 200 characters, kept to printable characters, at most 50 per command, and they reach the agent only inside the helper's fenced result. They are recorded as `parsed` (not measured) and never enter a validation receipt hash.

## 4. Base SHA

The commit the agent's branch started from:
1. a composed agent: its `compose_agents.checkout_ref`;
2. else the task's workflow `start_sha`;
3. else the merge-base of the head and the repo's default branch (`repo_instructions.manual_base`).

## 5. What the agent is told

```
Regressions: 1. Inherited: 1 (fails the same way at base 1a2b3c4; not yours to fix). Flaky: 0.
unit: failed (exit 1, 3.2s) - regression: new failing tests tests/test_queue.py::test_409
lint: failed (exit 2, 0.4s) - inherited: fails the same way at base 1a2b3c4
docs: failed (exit 1, 0.2s) (optional)

Last 40 lines of unit:
...
```

The summary line comes first only when at least one required command failed. The tail is the first regression's (else the first unclassified failure's, else the first failure's). A flaky line reads `- flaky: passed on a re-run`; a broken line reads `- broken command: it cannot run at base 1a2b3c4 either; the operator fixes it in repos.yaml`.

## 6. Operator notes

- **Inherited:** a Core notice "The <repo> checks <names> fail at <sha7> (the base) too: work goes on, and agents are told they are not theirs to fix." Once per (repo, base SHA), by attention key `check_inherited:<repo>:<base sha>`. Attention kind `check.inherited`, **unread** (a badge, no push).
- **Broken command:** the existing config-error text (`validation.config_error`) when the output gives a cause, else "The <repo> check `<name>` can't run at <sha7> either. Fix it in the validator, then Retry." Once per (repo, command, base SHA), key `check_broken:<repo>:<name>:<base sha>`, attention kind `config_error` (an interrupt, as Pair Task 18 made it).

## 7. Records

Migration 30:
- `base_checks(repo, base_sha, cmd_digest, name, status, exit_code, timed_out, env_cause, failing_ids_json, output_sha256, duration_ms, at)`, primary key (repo, base_sha, cmd_digest). `status` is `ran` or `broken` (could not run).
- `check_classes(helper_id, seq, name, head_sha, base_sha, class, head_exit, head_timed_out, base_exit, confirm_exit, new_ids_json, shared_ids_json, created_at)`, primary key (helper_id, seq). `class` is one of `regression`, `inherited`, `flaky`, `broken`, `unclassified`.
- The `helper.test_finished` event gains `classes` (counts per class).
- `HelperOut` gains `classes: dict[str, int] | None` (only for `test`).

## 8. Cost and failure handling

- Extra runs happen only on a failed required command: one base run (cached) and at most one confirming head run.
- A base checkout that cannot be made, or a base run that raises, never fails the request: that command is `unclassified` and a warning is logged.
- The base checkout is removed after the request, like the head checkout; `recover_tests` sweeps `<id>.base` too.

## 9. Not in scope

- `run_validation` (no caller since 031) is left as it is.
- No Core gate on publishing by check results; the orchestrator's judgement stays as 031 made it.
- No skip or xfail lists; inherited failures are notes only.

## 10. Testing

- Unit: the classifier (pure: every class, the id rules, timeouts), the id parser per format, the base SHA resolution, the answer text.
- Integration (the existing `tests/e2e/test_p2c_test_kind.py` world): a repo whose base is red (inherited, with one operator notice for two requests), a regression (base passes, the re-run fails), a flaky command (fails once, then passes), a broken command (exit 127 at both), the base cache (one base run for two requests).
- Web: `HelperOut.classes` in the task's helper list; the card's counts line (vitest).

## Decisions made by the agent (operator may override)

1. **Landed in the `test` helper, not in `run_validation`.** Deliver is retired (031) and `run_validation` has no caller; the helper is the only place Core runs checks now.
2. **"Blocks review" becomes the answer's verdict line.** There is no Core review gate on checks in composed workflows; adding one is a separate decision.
3. **Same way = exit code, plus failing test ids when both outputs give them** (the open question's default). Head ids not seen at base make it a regression.
4. **Inherited failures raised once per repo per base SHA** (the open question's default), as an unread badge, not a push.
5. **Broken command raised as a config error interrupt**, once per repo, command and base SHA.
6. **Base results cached per (repo, base SHA, command digest).** A flaky base is read once; a re-run at base is not repeated.
7. **No confirming re-run when the base fails too.** Only a passing base calls for one (to tell regression from flaky).
8. **Base SHA:** composed agent's `checkout_ref`, else the workflow's `start_sha`, else merge-base with the default branch.
9. **Only required commands are classified**; optional failures are marked `(optional)`.
10. **Ids parsed from the kept tail only** (200 lines, 64 KB), capped, untrusted, never hashed into a receipt.
