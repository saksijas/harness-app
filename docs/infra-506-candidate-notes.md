# INFRA-506 candidate: a rollback names its probe, and one re-attempt command

INFRA-492's merge (`84193f71`) activated at 04:58:13Z on 2026-09-23. It
rolled back to `4af8d974` at 04:59:37Z, and the reason recorded was only
"the new runtime never reported healthy". This candidate makes two
changes:

1. A self-host rollback's reason names the failing health probe.
2. `runtime-activate --apply --merge-sha SHA` is the one supported way to
   re-attempt a failed merge activation. The runbook is
   `docs/operations/runtime-reattempt.md`.

## Why `84193f71` rolled back (evidence, read-only)

These facts come from the live `state.db`, opened read-only. The
`activation_applies` row is `63589ff6…` and the intent is
`activate:84193f71…`. The applier log is
`logs/runtime-applier-84193f71….log`.

| Generation | kickstart → `console.started` | `reconciliation.started` → `.completed` | `daemon.started` |
| --- | --- | --- | --- |
| 185 (`5ebad531`) | 2s | 13s | yes |
| 186 (`4af8d974`) | 3s | 19s | yes |
| **187 (`84193f71`)** | **18s** (04:58:13 → 04:58:31) | **started 04:58:33, never completed** | **none** |
| 188 (rollback to `4af8d974`) | 3s | 31s | yes (05:00:15) |
| 189 (`110714c6`) to 191 | 2–3s | 13–17s | yes |

The daemon journals `daemon.started` only after its startup
reconciliation pass completes. The stages are sqlite, process leases,
worker sessions, worktrees, GitHub, CircleCI, Linear and admission. The
apply probe waits 60s (`APPLY_VERIFY_TIMEOUT_SECONDS`) from just before
the kickstart for both `daemon.started` and `console.started` at the
exact generation.

Generation 187 lost 18s before its console came up, which is about 6×
the usual. Its reconciliation then ran more than 40s without finishing.
The probe expired about 60s after the restart, and the applier rolled
back. The rollback's own reconciliation also took 31s, against a usual
13–19s, so the host or the external stages were slow at that moment.

There was nothing wrong with the `84193f71` code:

- The daemon's launchd stderr log has no line naming the `84193f71`
  runtime. It has 270 lines naming `4af8d974`, `110714c6` or
  `f6c76b42`. So no crash traceback was logged.
- The live config loads under that sha.
- `110714c6` has `84193f71` as its parent. It activated healthy as
  generation 189 at 05:03:29Z, with reconciliation taking 13s.

**Root cause:** the fixed 60s health window was too tight for a slow
startup. `daemon.started` is gated behind a full reconciliation pass,
and on this attempt that pass did not finish in time. The window was
not raised here, because the issue asks for the diagnosis and a
re-attempt, not a policy change. The new probe detail (see "Newest
startup milestone" below) makes this case self-evident the next time it
happens.

Two current live facts, which are not changed here:

- The live runtime is now `f6c76b42`, generation 191. It contains
  INFRA-492.
- `activate:84193f71` is still `rolled_back`, and INFRA-492's review has
  `merge.successor_pending` with no `merge.advanced`. So its successor
  release is stranded. The daemon's containment release
  (`predates_active_generation`) only applies to merges with no intent
  row. Running the new command for `84193f71` settles that intent
  `verified` ("contained in active generation…") with no restart, and
  the daemon's next tick then releases the successor. That operator step
  is left for the Coordinator. It was not run against the live install.

## Changed operation 1: the rollback reason (`ActivationApplier`)

- **Entry point.** `runtime-activate --apply` (`cli._runtime_apply`,
  also spawned by `PostMergeAdvance._spawn_applier`) calls
  `ActivationApplier.apply`, then `_restart_and_verify`, then
  `_await_services`.
- **State change.** There are no new rows or columns. The `reason` text
  of the `activation_applies` row changes on `rolled_back` and on the
  two ambiguous-after-probe paths. The `ApplyReport.reason` text, which
  is printed as JSON into the applier log, changes too. A timed-out
  probe now yields the following, and
  `RuntimeActivator.describe_service_probe` and `startup_milestone` do
  the reading:
  - the services and event types it waited for;
  - the exact generation;
  - the window start;
  - the timeout and poll interval;
  - for each service, the newest `<service>.started` in the window
    (generation, pid and time, or "none");
  - the newest `reconciliation.*` milestone.
  A kickstart failure keeps its own "target fleet restart failed: …"
  text. The rolled-back reason reads `generation R restored prior
  identity P; target generation T (<sha>) failed: <probe>`.
- **Identity checks, retry, refusal.** Unchanged. The probe is still
  `find_service_start` at the exact generation. The detail is read only
  after the probe has already failed.
- **Crash between swap and probe.** Unchanged: the row stays
  `activated` or `restarted`, and post-merge resolves it as before.
- **Tests.**
  `test_activation.py::TestApplyProtocol::test_a_dead_new_runtime_rolls_back_with_proof`
  checks the report and journal text.
  `test_runtime_reattempt.py::test_a_reattempt_that_rolls_back_names_the_failing_probe`
  runs through the CLI with the 60s window.

## Changed operation 2: `runtime-activate --apply --merge-sha SHA`

- **Entry point.** The existing `runtime-activate` CLI, which dispatches
  to `cli._runtime_reattempt`. No parallel command was added. The
  operator runs it the way the post-merge advance spawns the applier:
  `uv run --project <state>/checkouts/<sha> hermes-orchestrator
  --repo-root <stable primary> --state-dir <state> runtime-activate
  --apply --merge-sha <sha>`. This explains both hand-run failures from
  the issue:
  - "no readable git HEAD" came from running the ACTIVE exported
    artifact, which has no `.git`.
  - "repo_path resolves to a linked git worktree" came from
    `--repo-root` defaulting to the current directory, which was the
    linked `checkouts/<sha>`.

  The artifact refusal now names the supported invocation.
- **State change.** After the apply, `settle_merge_intent` does one
  compare-and-set on `activation_applies[activate:<sha>]`:
  `UPDATE … WHERE apply_id = ? AND state = <observed>`. In the same
  transaction it writes an `activation.<state>` event with
  `{"reason", "reattempt": true}`. The new state is the applier's
  outcome, `verified` or `rolled_back`. The reason is
  `reattempt:applier:<apply_id>`. A `verified` intent is exactly what
  `PostMergeAdvance._recover_verified_successor_releases` and
  `reconcile_missing_outcomes` already scan. So the successor release
  and the `merge.activated` receipt follow on the daemon's next tick,
  and nothing new is added for them. The apply itself is the unchanged
  journaled applier (activate, restart, probe, then verify or roll
  back).
- **Identity checks, all before any write:**
  - The intent `activate:<sha>` exists, and the sha is a full 40-hex
    value.
  - The intent state is `rolled_back`, `refused` or `ambiguous`.
    `verified` is a replay. `intended`, `activated` and `restarted` are
    refused because the daemon owns them.
  - `HEAD` of the process's own code checkout equals `<sha>` exactly.
  - No other `activate:*` intent is `intended`, `activated` or
    `restarted`, and no live `runtime_applier` lease exists for any sha.
  - Containment against the active runtime's exact `git_sha` uses
    `post_merge.proven_in_active_generation`. That helper was extracted
    from `PostMergeAdvance._proven_in_active_generation`, which now
    delegates to it, so there is one containment rule. If the sha is not
    contained, it must descend from the active sha, or the command
    refuses.
- **Concurrency (critique F1).** Four mechanisms keep appliers one at a
  time:
  - After the pre-checks, the re-attempt registers its own
    `runtime_applier` process lease: this pid and pgid, `worker_id` set
    to the sha, and the review's `project_key` (or `operator` when there
    is no review). It re-checks that no other applier is live, and
    releases the lease with `mark_exited` when the apply ends.
  - `PostMergeAdvance._unbound_applier_running` now counts any live
    `runtime_applier` that is not the intent's own bound lease,
    whatever its sha. The tick therefore never spawns beside an operator
    re-attempt, or beside another merge's applier.
  - `ActivationApplier.apply` takes `expected_active_id`, and so do
    `activate_artifact` and `_record_attempt`. It is the `activation_id`
    the ancestry was proven against. The swap transaction compares it
    with the current active row and raises `ActivationRefused("the
    active runtime changed during the activation …")` instead of
    superseding a newer runtime. That is the one check that closes the
    warm-takes-minutes window. The daemon-spawned applier passes
    nothing, so it is unchanged.
  - Two operators racing between their pre-checks and lease
    registration each see the other's lease on re-check and refuse,
    which fails closed.
- **Containment always needs startup proof (Merger correction 39987817
  P1).** A contained sha settles `verified` only when both
  `daemon.started` and `console.started` for `current.generation` are
  journaled since `current.activated_at`. This applies whatever left
  that generation active:
  - a verified apply;
  - a crash between the swap and the probe, which leaves an
    `activated` or `restarted` row;
  - an apply that ended `ambiguous` on the target: no prior activation
    to roll back to, the prior no longer validating, or an unexpected
    failure after the swap.

  The last case is terminal, so no interrupted row exists. Before this
  fix it settled on ancestry alone, and the successor was then released
  onto an unhealthy runtime. Without the proof, the command refuses
  with zero writes. The refusal names the clearing step:
  `launchctl kickstart -k` of the orchestrator and operations jobs,
  then rerun.
- **In flight at the claim (P2).** The daemon binds its applier lease
  only after the OS spawn. So the in-flight-intent query and the
  live-applier check now run again after `registry.register`. A hit
  refuses, and `mark_exited` releases the lease in `finally`; nothing
  else is written. Both wait refusals now end with the runnable next
  step: rerun the same command once the listed rows are terminal. The
  read-only `sqlite3` query that lists those rows is included in the
  refusal.
- **Crash between swap and health probe (critique F2).** A crash can
  leave the target active with its applier row `activated` or
  `restarted` at `target_generation = current.generation`. Git
  containment alone no longer settles the intent. The command requires
  `find_service_start` proof for both `daemon` and `console` at that
  exact generation since the row's `created_at`. Without it, the
  command refuses, names the missing `<service>.started`, and writes
  nothing. With it, `settle_merge_intent(verify_apply_id=…)` journals
  the stuck row `verified` in the same transaction as the intent's
  compare-and-set. If either update loses, both roll back. That
  retires the row `system_winddown` would otherwise report forever. If
  the prior runtime is still active after a crash, the command simply
  re-attempts.
- **Replay.** A `verified` intent returns exit 0 with `replay: true` and
  writes nothing: no rows, no events, no restart. A `rolled_back`
  outcome leaves the intent re-attemptable, and its reason points at
  the newest applier row.
- **Lost settle (critique F3).** Both settle sites check the
  compare-and-set result. A lost settle prints `intent_settled: false`
  and exits 1. It never reports success.
- **Refusal.** The typed reason is printed with `state: "refused"` and
  exit 1. Every pre-claim refusal writes nothing: `activation_applies`,
  `runtime_activations` and the event count are unchanged, and no
  kickstart runs. A refused or ambiguous apply leaves its own applier
  journal row, which is the existing contract, and does not move the
  intent. `--merge-sha` without `--apply` exits 2.
- **Tests,** all in `tests/test_runtime_reattempt.py` and all through
  `cli.main`, except the tick test. The state DB and git checkouts are
  real. Only the fleet kickstart, the code-root resolution, artifact
  warming, the sidecar build and `time.sleep` are faked.
  - A healthy re-attempt settles the intent `verified` with the event,
    and a replay of it is a no-op.
  - A rolled-back re-attempt names its probe and leaves the intent
    re-attemptable.
  - A contained merge settles with no restart.
  - An apply left `ambiguous` on the target refuses with zero writes
    until a confirmed fleet start. After that start, it settles
    `verified`.
  - An intent that goes `intended` at registration time refuses the
    re-attempt. ACTIVE and `activate:<sha>` are unchanged, the lease is
    `stopped`, and no applier row is written.
  - A crash-left target refuses without startup proof and writes
    nothing. With proof, it settles the intent and the stuck row
    together.
  - An activation landing mid-warm is never swapped over. ACTIVE stays
    on it, the intent is unchanged, and the lease is released.
  - A lost settle reports `intent_settled: false`.
  - Six refusals each write nothing: wrong checkout, no intent,
    daemon-owned intent, another intent in flight, a non-descendant sha,
    and a live applier lease for another sha.
  - `--merge-sha` requires `--apply`.
  - `tests/test_post_merge.py::test_tick_never_spawns_beside_an_operator_applier_for_another_sha`
    checks that the tick does not spawn while a live `runtime_applier`
    lease for another sha exists.

## Skipped cases

- **A two-connection race on the intent CAS itself.** A lost CAS is
  covered by changing the intent during the apply. The single-statement
  `UPDATE … WHERE state = ?` is the existing `_mark_intent` pattern.
- **The existing mechanism search.** The settle reuses the shape of
  `PostMergeAdvance._mark_intent`, with an event named
  `activation.<state>`. Containment reuses the post-merge rule, now a
  shared helper. The claim reuses the existing `runtime_applier` process
  lease rather than adding a lock.

## Verification

- `uv run pytest tests/test_activation.py tests/test_runtime_reattempt.py tests/test_post_merge.py -q`
  gives 100 passed.
- `uv run ruff check` on the changed `.py` files passes.
