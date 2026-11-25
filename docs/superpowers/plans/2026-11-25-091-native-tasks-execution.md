# 091 Native tasks: execution record

**Plan:** `2026-11-25-091-native-tasks.md`. **Spec:** `../specs/2026-11-25-091-native-tasks-design.md`.
**Branch:** `091/build`, from `75567d3a` (main + the spec/plan commit, PR #266).
**Built:** 2026-11-25, 18:10–23:15, subagent-driven: one implementer per task, a task
review after each, fix rounds, a full-suite gate per wave, one whole-branch review and
one fix wave. 9 tasks, 4 waves, 93 files, about 11,600 lines added.

## What was built

| Task | What | Fix rounds | Commits |
|---|---|---|---|
| 1 | The native lane: `task_mode`, `native:` config, migration 58, `RunSpec.native_lane`, the lane's launch options, `NativeWorld` | 1 (`change_config` must refuse the native keys) | `8ae5363a`, `31d99792` |
| 2 | The original checkout's `.claude` linked into the worktree; user skills, hooks and named plugins added to the run's account | 1 | `b3568d92`, `5b33a054` |
| 3 | The session publishes itself under the floor: a command reader on the Pair guard (native mode) plus a `pre-push` hook per worktree; PR recording | 5 (cap) | `83e392cb` … `70482786` |
| 4 | `park`, one nudge, "stopped without a reason" | 0 | `6d58cd00` |
| 5 | Wakes: reviews, plan approval, CI, conflicts, merges; closing | 2 | `9b0813a8`, `e311352b`, `448a9c0e` |
| 6 | Phase on the card and in the operator's `status` read; four notices | 1 | `1c446f67`, `555519da` |
| 7 | Orchestrator hand-off: native admission on every path, `create_issue`, `reviewers`, compose tools refuse; Linear keys may start with a digit | 2 | `2c66b155`, `d5b94756`, `29ce6b24` |
| 8 | One Slack ping per reviewer per PR (migration 59 stores the PR title) | 2 | `5f0cac09`, `f06e5d31`, `cd7c2baa` |
| 9 | Docs and config examples | 1 | `210b4d9c`, `e9ca3aa9` |
| Final | Whole-branch review fix wave: C1, C2, I1–I7, N1–N3 | 1 + a short follow-up | `a0d45ac5` … `fb411ba4` |

## Deviations from the plan

- **The floor (Task 3).** The plan's hand-written command reader was bypassed four ways in
  real git. It was rebuilt on `runtimes/pair_guard.py` (allowlists), then narrowed to deny
  publishes only, then the push rules moved into a `pre-push` hook that git runs with the
  exact refs it sends. The reader is the first line and still owns merges.
- **PR ownership** comes from a file the hook writes (`<hooks dir>/pushed`), not from the
  reader: a branch created and pushed in one line was otherwise never recorded.
- **Credentials:** native git keeps the operator's credential helper; config writes are
  limited to `branch.<b>.remote|merge`; remote edits are refused.
- **Linear:** every issue-key pattern accepts a leading digit (`1ALL-4708`); before this,
  the operator's own team broke issue reads, the label intake and `create_issue`.
- **Closing** counts implementation PRs only; a wake never restarts a run the operator
  stopped; the session's own PR comments never wake it.
- **GraphQL** mutations in the lane are an allow-list of eight, read by a tokenizer.

## Review findings and their fixes

- Per-task reviews: Task 3's five rounds found the reader bypasses (comment quotes, glob
  refspecs, `heads/main`, push config, aliases, a branch switch or commit earlier in the
  line, a movable scan base, three hook-off routes). Task 7's found the `1ALL` bug.
  Task 5's found a self-wake loop and an operator-stop resume. Task 6's found that the
  operator's chat could not see the phase.
- Final review (Ready with fixes): C1 `env -i` dropped the hook pin; C2 the one-line
  branch-and-push lost the PR; I1 `~` paths never expanded (every launch refused); I2 a
  failed start reported as started; I3 git and a fetch on the event loop; I4 the label
  intake started sessions the operator did not start; I5 read-only lines refused; I6
  silent parks; I7 the docs understated the trust boundary. All fixed. Its re-review found
  N1 (the fix wave's GraphQL deny-list reopened commits to main and merges) and N2 (a false
  "needs you" on every success); both fixed and re-checked.

## Gates

| Gate | Head | Result |
|---|---|---|
| Wave 2 (partial) | `02018111` | 4 failed / 11,529 passed; fixed (`bf131ea9`): one caused by 091, three pre-existing |
| Wave 2 | `fe23f5b3` | 1 failed / 11,684 passed: pre-existing flake, fixed (`5237c34b`) |
| Wave 3 | `44414fbb` | 3 failed / 11,724 passed: two docs (fixed by Task 9), one pre-existing flake fixed (`19deb9ff`) |
| Final | `e9ca3aa9` | 2 failed / 11,739 passed: load-sensitive (see below) |
| Final 2 | `b0896da4` | 2 failed / 11,797 passed: chrome screenshot (pre-existing), scout flake fixed (`f282cf19`) |
| Final 3 | `fb411ba4` | see the PR description |

Flakes found and fixed at their cause, all pre-existing on the base: `test_p5a_proposals`,
`test_p5a_schedule`, `test_repo_registry` process group (cause unconfirmed), `test_088_crew_inbox`,
`test_p5a_scout`. Still open: `test_mockup_render_chrome::test_a_real_browser` (fails on
the base too) and `test_088_crew_host` (1 in 18 on the branch, 0 in 10 on the base; no
cause found).

## Open items

- **Before switching jo-loans:** protect `main` so the operator's own login cannot bypass
  it; set absolute `agent_setup_from` / `native.user_setup_from`; `reviewers` and their
  Slack matches; `native.agent_reviewers` with the reviewer's real login; the daemon's
  `SSH_AUTH_SOCK` and `PATH` (rtk, gh); the jo-loans `linear` MCP server signed in under
  the Switchboard account.
- **Live proof** (Task 9 Step 4) on one small real ticket: not done.
- **Follow-ups** are listed in `docs/superpowers/followups/README.md` ("091 follow-ups") and
  in the PR description.
