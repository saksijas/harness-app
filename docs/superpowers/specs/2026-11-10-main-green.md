# Main green (base main da96e3d2)

Status: approved; findings below (bisected). The plan lives under
`docs/superpowers/specs/`, the folder Core accepts at plan approval (the brief
named `plans/`).

## Approach (every group)

1. Reproduce the group's test file alone (`.venv/bin/python -m pytest FILE
   --timeout 90`, with GIT_DIR, GIT_COMMON_DIR and GIT_WORK_TREE unset).
2. Bisect in a throwaway worktree under `$TMPDIR` with `git bisect run` on
   that file only, and record the culprit PR for the PR body.
3. Fix the cause with the smallest change. No retries, no longer timeouts, no
   deleted or xfail'd tests. One commit per group, `uv run sb-test touched`
   after each.
4. One `uv run sb-test full` at the end: report its wall clock and results.

## Groups

0. **Sandbox test world** (found first, blocks every run here). Since 035
   (#203), `tests/conftest.py` makes the per-worker world under `/tmp`. The
   agent sandbox only allows writes to its own `$TMPDIR`, so pytest stops at
   configure with EPERM. Fix: fall back to the default temp dir when `/tmp`
   refuses. This is a conftest change, so the touched tier escalates (exit 3)
   and the full run covers it.
1. **Eval hangs** (`test_p3_eval_run.py` 6, `test_compose_eval.py` 5).
   Reproduced: `request_plan_approval` raises a WorktreeError ("commondir does
   not point at .git (planted?)") for the eval instance's agent worktree, so
   the B attempt never finishes and waits out its timeout. Cause and culprit:
   being bisected. `test_set_yaml_is_frozen...`: `switchboard/evals/set.yaml`
   was never committed (git log --all has no path). Since #115 (031 Task 12)
   the real set is the operator's job (harvest + accept, follow-up L-P3,
   HOW-IT-WORKS 4c). Building a set needs a decision from the operator; it is
   asked, not made up.
2. `test_p3_score.py` (10), `test_compose_invariants.py` (5),
   `test_compose_questions.py` (2, since #199), `test_anyrepo.py` (2),
   `test_skip_permissions.py` (2), `test_m4s_credential_canary.py` (1),
   `test_review_learning_world.py` (1). Reproduce and bisect each one.
3. `tests/test_validation.py` (6), `test_m5_harness_smoke::test_m5_socket_guard`:
   prove sandbox-only from the error (EPERM or a blocked syscall) and the
   code. Give the exact command to run outside the sandbox. Mark them only
   once that run confirms it.
4. ruff E501: `compose/finish.py:180`, `runtimes/policy.py` near 1231. Wrap
   the lines.

## PR split

One PR, `main green`, with one commit per group. Every group only touches
tests or small, separate fixes, so a merge is mechanical. If a group's fix
turns out to touch product behaviour widely, it moves to its own PR, and I
report that here.

## Risks

- The conftest fallback changes the socket-path length only under a sandbox
  (`$TMPDIR` there is short: `/tmp/claude-501`).
- If bisect runs land on a pre-#203 commit, those runs use a different test
  world; I note that wherever it matters.

## Findings (bisected; one commit each)

| Group | Cause | Culprit | Fix |
|---|---|---|---|
| sandbox test world | conftest mkdtemp under /tmp, EPERM in the agent sandbox | #203 | fall back to PYTEST_DEBUG_TEMPROOT |
| p3_eval_run (6) | 057 wake coalescing on a fixed clock: a held wake never fires | #175 | world takes LEGACY_WAKES (as test_compose_eval) |
| compose_eval set.yaml | the set was never committed (operator's L-P3) | #115 | open: operator decision |
| p3_score | ask_operator outside the operator's message needs why + recommendation | #122 | scripted ask gives them |
| anyrepo (2) | repo add writes code_graph: true | #176 | artifacts regenerated |
| skip_permissions composed | probe did not read waive_plan's user-message refusal | #183 | policy.NEEDS_USER_MESSAGE, read by scope_or_plan_refusal |
| skip_permissions connectors | wake_slim: no connectors in a task wake | #175 | world takes LEGACY_WAKES |
| compose_questions (2) | #199 fixes the plan folder at spawn; helper asserted the old rule | #199 | helper asserts #199's rule |
| compose_invariants (5) | agent's plain push is Core's under agents_push | #186 | hostile push is a force push (as #197) |
| review_learning | protocol manifest gained 3 rules | #182 | artifact regenerated |
| compose_doctor (2, not listed) | 3-arg _plan_refusal stub; #182's untrusted inputs | #176, #182 | stub takes landed; artifact |
| validation big_output | redact keeps 256 KiB; log fed 1 MiB pieces | #126 | pieces of at most REDACT_CAP (product fix) |
| ruff E501 | long lines | #195, #194 | wrapped |

Sandbox-only (not marked until the operator's run outside confirms):
test_validation macOS sandbox tests (5: sandbox-exec sandbox_apply EPERM, or
writes to /private/tmp), test_m5_socket_guard (AF_UNIX bind EPERM),
test_m4s_credential_canary (the real CLI's sandbox cannot listen on its
socket: EPERM).
