# INFRA-551 candidate notes: post-merge A/B comparison on the CI ledger

## Problem

PR2 (`pr2-reboot` in jo-loans) wants an A/B comparison after every merge
to its integration branch: `pnpm ab:capture` produces the candidate arm,
and `pnpm ab:diff --ref <arm> --cand <arm> --json` exits non-zero on any
regression. The comparison must never gate a merge (optimistic CI). A
regression must reach the existing CI repair path: a Reviewer fix when
bounded, otherwise the Builder. The jo-loans commands (1ALL-3649) are
still being built, so the harness side takes the argv from config, and
the tests use fake python scripts.

## What changed

1. **Config** (`config.PostMergeAbConfig`, `ProjectConfig.post_merge_ab`).
   An optional key that is off by default (`None`). It uses
   `extra="forbid"`, like every other key added after a runtime, so the
   operator sets it only once the runtime that carries it is active.
   - Fields: `checkout` (a dedicated harness-owned clone),
     `capture_argv`, `diff_argv`, `timeout_seconds` (default 3600),
     `max_attempts` (default 3) and `output_root` (default `None`: a
     relative path inside the checkout that `git clean` also keeps when
     it is untracked but not ignored, e.g. the arms directory; absolute
     paths and `..` are refused).
   - Argv placeholders: `{merge_sha}`, `{checkout}` and `{report_path}`
     (`<run_dir>/diff-report.json`).
   - `load_settings` resolves a relative `checkout` against the config
     root, like `repo_path`, and refuses a checkout equal to or inside
     ANY project's `repo_path` (checked after every project is loaded).
   - A model validator refuses `post_merge_ab` with `ci: none`. That
     project has no ledger custody (its rows resolve as
     `ci_not_configured`), so there would be nowhere to route a
     regression.
   - Example for jo-loans once 1ALL-3649 lands (`pnpm -s` keeps pnpm's
     own banner and lifecycle lines off stdout):
     `capture_argv: [pnpm, -s, "ab:capture", --arm, <id>, --sha, "{merge_sha}", --worktree, "{checkout}"]`,
     `diff_argv: [pnpm, -s, "ab:diff", --ref, <ref arm>, --cand, <id>, --json, --out, "{report_path}"]`.
   - **Provisioning (correction 27ef2793 packet 3).** Create the
     checkout with the CLI, the only INFRA-558 route:
     `hermes-orchestrator scratch-worktree add --project P --name ab-checkout --branch ab/checkout`
     (any branch; the runner detaches it at each merge sha). Then set
     `post_merge_ab.checkout` to the path it prints. Once configured,
     the path is protected by the worktree sweep's own rule
     (`post_merge_ab_checkout`, next to INFRA-428's `review_cwd`): the
     untracked and unregistered sweeps, the `worktree-cleanup` report,
     `scratch-worktree remove` and the stray report all leave it alone,
     even after its branch reaches the integration branch. It must be
     the root of its own worktree; `load_settings` refuses one inside a
     `repo_path`, and the child refuses one that is not a git toplevel.
   - **Dependencies (packet 1).** The per-run clean is `git clean -fdq`
     WITHOUT `-x`: ignored files survive, so install once, by hand, in
     the checkout (`pnpm install --frozen-lockfile`). A lockfile change
     between merges is not reinstalled automatically; when that
     matters, make the capture do it:
     `capture_argv: [sh, -c, 'pnpm install --frozen-lockfile --silent >&2 && pnpm -s ab:capture --arm <id> --sha "$1" --worktree "$2"', sh, "{merge_sha}", "{checkout}"]`
     (install output goes to stderr, so the sha echo on stdout stays
     clean).

   **Asks of 1ALL-3649** (jo-loans is not edited by this candidate):
   - `ab:capture` takes a sha-pinned candidate arm (`--sha`,
     `--worktree`) and echoes the sha it captured, either as a
     `captured_sha=<sha>` line or as the `"sha"` key of its last JSON
     object on stdout. The harness errors the run when the echo is
     missing or differs from the merge sha.
   - `ab:diff --json` writes its report to a file path argument (the
     harness passes `{report_path}`), so the report is read whole and
     never mixed with pnpm output.
   - A regression is a non-zero exit AND a report whose `regressions`
     count is above zero. A tool failure prints `{"error": "..."}` (or no
     report) and is errored, never a regression.
2. **The runner** (`post_merge_ab.PostMergeAbRunner`) and its child
   (`python -m hermes_orchestrator.post_merge_ab <spec.json>`).
3. **Ledger hook** (`ci_window`).
   - `ProvenOriginFailure` gains `provider` (default
     `github_pull_request`, so INFRA-550 is unchanged).
     `record_origin_failure_in` journals `proof.provider`.
   - `prove_post_merge_ab_regression_in` builds the proof for provider
     `post_merge_ab`, and `_PROVIDER_LABELS` gains its label.
4. **Tick** (`CiSettlementTick.tick_project`).
   - The A/B step runs first, then the unchanged ledger pass (now
     `_tick_project_ledger`).
   - A regression recorded by the step is registered for CI repair in the
     same pass. The step reports `failure_recorded` (rows it moved to
     `failed`); the tick sets `routed` afterwards, only for merges whose
     CI repair wake is really registered.
   - The report gains `post_merge_ab` (a `PostMergeAbStep`), so
     `ci-settle --json` shows it.
5. **Composition** (`merge_flow.build_merge_flow`). The runner is
   composed only when some project configures `post_merge_ab`, with run
   dirs under `<state_dir>/post-merge-ab/<run_id>`.
6. **Clearing command.**
   `hermes-orchestrator post-merge-ab-retry --project P --merge-sha M [--json]`.
7. **Refusals** (`refusals.py`, `len(REFUSALS)` 43 → 46):
   - `post_merge_ab_attempts_exhausted`: clear is `post-merge-ab-retry`.
   - `post_merge_ab_not_configured`: retry after the config is added.
   - `post_merge_ab_not_exhausted`: retry after the merge's attempts are
     exhausted.

### Where A/B state lives: one ledger, no migration

A/B is **not** added to `_KNOWN_AUTHORITIES`.

- `_reconcile` resolves a row only when every configured authority
  succeeds. An hour-long A/B authority would hold rows unresolved, fill
  the `max_unresolved` window and gate intake, which is the opposite of
  optimistic CI.
- Instead the A/B result is journalled on the ledger's own aggregate
  (`aggregate_type='ci_merge_ledger'`, `aggregate_id=<merge_sha>`,
  `project_key` in the payload). It uses these event types:
  - `ci_window.post_merge_ab_started`, with id
    `event:post_merge_ab.started:<run_id>`;
  - `ci_window.post_merge_ab_finished`, with id
    `event:post_merge_ab.finished:<run_id>`;
  - `ci_window.post_merge_ab_spawned`, with id
    `event:post_merge_ab.spawned:<run_id>` (the process-lease binding);
  - `ci_window.post_merge_ab_retry_granted`;
  - `ci_window.post_merge_ab_attempts_exhausted`, with id
    `event:post_merge_ab.exhausted:<project>:<merge>:<grants>` (once per
    merge and grant).
- A regression is written into the ledger row itself: the row moves to
  `failed` with provider `post_merge_ab`, as the ordinary failure packet.
  So there is no second ledger.
- No migration is needed: `tests/test_db.py` stays at schema 135. A
  migration would have taken 0136, which INFRA-559 also claims.

## Operation contract

### Start a run (`PostMergeAbRunner.step` → `_maybe_start`, called from `CiSettlementTick.tick_project`)

- **Entry point.** Two callers:
  - the daemon's `merge_flow.ci_settlement.tick()`;
  - `hermes-orchestrator ci-settle --project P`, which may spawn a
    detached run. The next tick records it from the result file.
- **State change.**
  - One IMMEDIATE transaction appends `post_merge_ab_started`. Its
    payload holds `run_id`, `attempt`, `run_dir`, `deadline`, `covers`,
    `baseline` (the newest row that already had a run) and `ancestors`
    (failed older rows on the branch, at most 50).
  - **Start gate (packet 4).** Just before that append, still inside
    the transaction and after every settle of the step: if
    `system_winddown.execution_allowed` is false the step returns
    `held="paused"`; if `resources.host_pressure_hold` names a hold it
    returns `held="host_pressure"`. Either is a WAIT with zero writes
    (no event, no refusal); the next eligible tick starts the run.
    Result recording and lost-runner settlement are not gated.
  - After commit, it writes `spec.json` and spawns the child with
    `Popen` (new session, DEVNULL stdin, output to `runner.log`, and an
    env whose `PYTHONPATH` is prefixed with the absolute source root
    `Path(__file__).resolve().parents[1]`, so a relative `PYTHONPATH`
    never breaks the child, whose cwd is the run dir).
  - **Process lease (packet 5).** In ONE transaction the wrapper is
    registered with `ProcessRegistry.register_on` as a lease of kind
    `post_merge_ab` (`pid`, `pgid == pid`, `worker_id = run_id`,
    `project_key`, `cwd = checkout`) and the binding event
    `ci_window.post_merge_ab_spawned`
    (`event:post_merge_ab.spawned:<run_id>`, payload `lease_id`, `pid`)
    is appended -- the runtime applier's shape
    (`post_merge.PostMergeAdvance._bind_spawned_applier`). No new kind
    registration or migration is needed: `process_leases.kind` is free
    text. The lease is wind-down remaining work like every other.
  - The daemon tick never waits on the child.
  - **Failures (packet 6 M1).** Only mkdir/spec/log/`Popen` sit in the
    `OSError` handler: a failure there has no child and records
    `spawn failed`. If the lease binding fails after `Popen`, the new
    group is SIGKILLed through the still-unreaped handle (the applier's
    `_terminate_group`) and waited, THEN the run is recorded errored
    `runner could not be registered: <Type>`, so the slot never frees
    while a child runs.
- **Identity.**
  - The target is the newest ledger row (by rowid) of the project on its
    integration branch.
  - The claim holds only when all of these are true:
    - no started run has a finished event, host-wide (see below);
    - the target has no `passed`/`regressed` result since the last retry
      grant;
    - fewer than `max_attempts` started runs exist since that grant;
    - the retry backoff (5 minutes) has passed since the last errored
      finish.
- **Collapse to the newest head.**
  - Only the newest row is ever run. Older rows that never got a run
    (newer than the newest row that did) are listed in `covers` and are
    never run on their own.
  - A merge that lands while a run is in flight waits for the slot, then
    the newest row at that moment is run.
  - An older A/B failure is superseded only through INFRA-550's
    named-check rule, extended rather than duplicated:
    `_named_failed_checks` reads a `post_merge_ab` failure as the named
    check `ab:diff`, and `_newer_head_passes_failed_checks` accepts a
    successor for that check only when the successor has its own
    `post_merge_ab_finished` event with `outcome: passed` whose
    `contains` lists the failed merge. The child fills `contains` with
    `git merge-base --is-ancestor` over the claim's `ancestors`.
    Serialisation means an earlier failure is always recorded before the
    next claim, so it is always among the ancestors.
  - So a merge that lands while a regressing run is in flight no longer
    swallows the regression: the failed row stays `failed`, its repair
    is registered, and it is closed either by the repair or by a later
    head whose A/B run passed on top of it.
  - Intake settles one failed row per pass, oldest first (unchanged), so
    several superseded failures close over consecutive passes.
- **Serialisation.**
  - "Running" means a started event with no finished event, read from
    the events table inside the claim transaction. `BEGIN IMMEDIATE`
    makes check-then-append atomic, so two daemons or a `ci-settle` next
    to the daemon cannot both claim.
  - "Host-wide" is therefore state-database-wide. One host has one live
    database.
- **Competing mutation.** A concurrent claimer is serialised by the
  IMMEDIATE lock. The loser sees the winner's started event and reports
  `running`.
- **Refusal.** When attempts are exhausted, the step reports
  `refusal=(merge_sha, "post_merge_ab_attempts_exhausted")`. Its only
  write is the once-per-(merge, grant) `post_merge_ab_attempts_exhausted`
  event; later passes write nothing. `explain` shows it as the project
  fence `post_merge_ab_exhausted` and `stuck` lists it with the clear
  `post-merge-ab-retry --project P --merge-sha M`, until a grant or a
  newer merge lifts it. The fence blocks no issues.
- **Intake blocking is a deliberate choice.** A regression blocks
  intake only through the existing CI failure custody (the `failed` row
  and its repair), exactly like a CI failure. It is post-merge, so the
  merge itself is never gated.

### The child (`post_merge_ab.main` / `run_spec`)

- One deadline (`timeout_seconds`) covers the whole run: git, capture and
  diff.
- **Checkout identity first (packet 2).** Before any other git command
  it runs `git rev-parse --show-toplevel` in the checkout and refuses
  (errored "the A/B checkout is not the root of its own git worktree",
  zero git mutations) unless it resolves to exactly the checkout. A
  plain folder inside another repository would otherwise have git walk
  up and force-checkout and clean the enclosing tree. The child's env
  drops `GIT_DIR`/`GIT_WORK_TREE`/`GIT_INDEX_FILE`/`GIT_COMMON_DIR` so
  nothing inherited redirects git either.
- It confirms the commit is present (`git cat-file -e`, else
  `git fetch origin <branch>`), then runs
  `git checkout --detach --force <sha>` and `git clean -fdq` (excluding
  `output_root` when set). **No `-x` (packet 1):** untracked leftovers
  go, ignored files (`node_modules/`, a build cache) stay. A stale
  ignored build output can therefore persist between runs; the capture
  owns rebuilding what it needs.
- **Head identity:** it checks `git rev-parse HEAD == merge_sha`, else
  the run is errored. It then computes `contains` for the claim's
  `ancestors`.
- It runs capture, then diff. Each runs in the wrapper's own process
  group (the lease's group), so a registry stop of the lease reaches
  them. On the internal deadline the command's own tree (read live via
  psutil through the unreaped handle) is SIGKILLed, never the group,
  which would kill the wrapper before it writes its result. The
  environment carries `HERMES_AB_MERGE_SHA`. Stdout goes to a file in the run dir, read back
  up to 16 MB.
- **Capture identity:** the captured sha (`captured_sha=` line, else the
  `"sha"` of the last JSON object) must equal the merge sha, else
  errored.
- **The report:** read whole from `{report_path}` when `diff_argv` names
  it (a stale file is removed first). Otherwise it is the last complete
  top-level JSON object on stdout, so pnpm banners and lifecycle lines
  around it do not matter.
- Result rules:
  - diff exit 0 → `passed` (errored if the report counts regressions);
  - diff non-zero with a report whose `regressions` > 0 → `regressed`,
    with the report attached;
  - anything else → `errored`: no report, an `{"error": ...}` report, a
    report counting no regressions, a capture failure, the timeout
    (`timed_out: true`) and a crash (caught, so a result is always
    written).
- `result.json` is written atomically (tmp file, then `os.replace`). It
  stays the one handoff from child to runner.

### Record a result (`PostMergeAbRunner._settle` → `_record`)

- **Entry point.** The same tick step, before any new claim.
- **State change.** One IMMEDIATE transaction:
  - It checks that the run's started event exists and that its finished
    event does not.
  - For `regressed`, it calls `prove_post_merge_ab_regression_in` and
    then `record_origin_failure_in` on the same connection. That CASes
    the row from `unresolved` or `resolved` to `failed` with the standard
    failure packet (`failure_signature.authority = post_merge_ab`) and
    journals `ci_window.origin_failure_recorded` with provider
    `post_merge_ab`.
  - From `unresolved`, every configured authority is recorded in
    `pending_authorities`, so `read_late_failures` keeps reading them
    (the INFRA-550 shape).
  - It appends `post_merge_ab_finished` with `outcome`, `reason`,
    `exit_code`, `timed_out`, a bounded `report`, `failure_recorded`,
    `contains`, `covers` and `baseline`.
  - The failure packet's evidence names the covered merge range
    ("A/B covers N merge(s) after <baseline> through <merge>: ...", at
    most 12 shas listed), so the repairer knows which merges to bisect.
  - The ledger pass that follows in the same tick then does:
    `failed_items` → `register_ci_repair` → `_route_to_builder`
    (Reviewer or Builder, unchanged).
- **A pass** records `outcome: passed` for the A/B authority only. The
  row's own state is still decided by the CI authorities.
- **Identity checks.**
  - The result's `run_id` and `merge_sha` must equal the claimed run's.
  - A `passed` or `regressed` result must carry
    `head_sha == merge_sha`.
  - Any mismatch records `errored` and routes nothing.
- **Replay.** A second read of the same `result.json`, by the same or a
  restarted runner, finds the finished event and writes nothing. The
  finished event id is deterministic per run, so a replay can never
  append a duplicate.
- **Crash between run completion and record.** The result file persists
  in the run dir. After a daemon restart, a fresh runner (with no child
  handles) finds the started-without-finished run and records it from
  the file.
- **Lease end.** After a result is recorded, the run's lease (found via
  the `post_merge_ab_spawned` binding and checked to name exactly this
  run: kind, `worker_id`, `project_key`) is ended: `mark_exited` when
  the wrapper is gone, else an identity-checked `request_stop` with
  checkpoint `post_merge_ab.finished:<run_id>`. A reaped child is also
  marked exited on the next step.
- **Runner lost.** No result file by `deadline` means `timeout` plus a
  2-minute grace. The runner then:
  - stops the lease through `ProcessRegistry.request_stop` (checkpoint
    `post_merge_ab.deadline:<run_id>`), even with no child handle (a
    restarted daemon): a durable claim, identity (create_time and
    group) re-validated before every signal, SIGTERM to the group, then
    SIGKILL after the grace. A reused pid is never signalled: the lease
    ends `expired`/`pid_reused`;
  - only when the stop proves the tree exited (or the lease had already
    ended) records `errored` with the reason "runner lost". A blocked or
    unconfirmed stop keeps the slot held and is retried next step. A
    late result file is ignored after that.
- **Host-wide settle.** Every step settles every project's running runs,
  not only its own. A run of a project whose `post_merge_ab` config was
  removed is still recorded (a regression is journalled as "not routed:
  the project no longer configures post_merge_ab", with no ledger write)
  or lease-expired, so it can never hold the host-wide slot.
- **Competing mutation.** If the CI reconcile moved the row to `failed`
  or `corrected` first, the proof is `None`. The finished event records
  the regression with `failure_recorded: false`, and the row keeps its existing
  failure. The regression is not added to that row's packet. The newest
  head's own run finds it again after the repair merge.
- **Errored runs** are never regressions. They are retried after the
  backoff, up to `max_attempts`, and then refused.

### Clear exhaustion (`hermes-orchestrator post-merge-ab-retry`, `PostMergeAbRunner.grant_retry`)

- **State change.** One IMMEDIATE transaction appends
  `post_merge_ab_retry_granted`. The attempt count restarts after it, and
  the next tick runs the merge again.
- **Identity.** `--merge-sha` must be the project's newest row. Its
  attempts since the last grant must be `>= max_attempts`, and each of
  them must be finished `errored`.
- **Replay.** If the last A/B event for that merge is already a grant,
  the command answers `replayed: true` and writes nothing.
- **Grant id (packet 6 M2).** `event:post_merge_ab.retry_granted:<project>:<merge>:<n>`,
  so two projects on one repo/branch granting the same merge never
  collide. `_covers`' "already ran" lookup is scoped by `project_key`
  too, so one project's run of a shared sha is never another's
  baseline.
- **Refusals** (zero writes, JSON carries `code` plus the registry's
  `refusal` key):
  - `post_merge_ab_not_configured`;
  - `post_merge_ab_not_exhausted`, which covers a merge that is not
    newest, is still retrying, or already passed or regressed.

## Analogous mechanisms searched (review contract section 5)

- **Out-of-band failure into the ledger.**
  - `CiWindow.record_postmerge_failure`: INFRA-361 aggregate
    verification, provider `postmerge_verification`. It only accepts
    `unresolved`.
  - INFRA-550's `ProvenOriginFailure` / `record_origin_failure_in`
    accepts both `unresolved` and `resolved` on the caller's connection.
  - The A/B regression reuses the latter by adding a `provider` field
    rather than writing a third writer. It needs the `resolved` →
    `failed` case, because CI usually resolves the row before an
    hour-long A/B finishes.
- **Ledger authority.** Searched `_KNOWN_AUTHORITIES` / `_reconcile`. It
  was rejected because it gates resolution (see above).
- **Subprocess spawn.**
  - `post_merge.py` uses `asyncio.create_subprocess_exec` and waits on
    the child.
  - Process identity is the ONE registry every managed child uses:
    `processes.ProcessRegistry`, registered with `register_on` in the
    same transaction as the binding event, exactly as the runtime
    applier does (`post_merge.PostMergeAdvance._bind_spawned_applier`,
    and the CLI launcher at `cli.py` ~16529). The earlier
    `wrapper.json`/`command.json` identity files are gone.
  - A detached `Popen`, reaped on later ticks, is the smallest pattern
    that never blocks the tick.
- **Start gating.** `system_winddown.execution_allowed` ("the ONE
  predicate every automatic start/restart path consults") and
  `resources.host_pressure_hold` (INFRA-477), the same pair other
  spawners consult.
- **Sweep protection.** INFRA-428's `review_cwd` slot in
  `worktrees.protected_worktree_paths`; the A/B checkout gets the next
  slot, threaded to every caller.
- **Retry bound and clear.** Searched the stuck/refusal registry
  (INFRA-544) and gave the refusal a registered clear command.
- **A live runner across a daemon restart.** The wrapper outlives the
  daemon by design, so a restarted daemon's fresh `ProcessRegistry`
  lists it in `find_orphans()`, and `Reconciler._stage_process_leases`
  would record a blocking `orphan_process` that closes startup
  admission. Searched `reconcile.py` for an existing excusal and found
  the runtime applier's exact-binding one, `_expected_applier_lease`
  (Sol corrections e716a420 / c5600e31 / 57c46faa). That same stage now
  also calls `_expected_post_merge_ab_lease`, which applies the same
  rule: the lease is excused, as an info `expected_post_merge_ab_lease`
  finding, only if all of these hold:
  - its kind is `post_merge_ab` and it is still `active`;
  - its `event:post_merge_ab.spawned:<run_id>` binding names this exact
    lease_id and project_key;
  - that run has its started event and no finished event.

  Any other lease stays a blocking orphan. That includes a mismatched
  binding, a `stopping` lease, and a finished run.
  `OrchestratorService._reconcile_process_leases` is not changed. It
  runs only when no `Reconciler` is wired, and the runtime always wires
  one (`runtime.py` ~1914). The applier excusal is not mirrored there
  either.

## Tests

`tests/test_post_merge_ab.py` has 44 tests. They drive
`CiSettlementTick.tick_project` over the migrated `Acceptance` database,
using a real git checkout whose commits are the merge shas (distinct from
the PR head shas), the real child process, and fake capture and diff
scripts.

| Case | Test |
| --- | --- |
| Feature off, no runs | `test_feature_off_runs_nothing` |
| Normal success (pass recorded for the A/B authority) | `test_pass_records_passed_for_the_ab_authority` |
| Regression produces CI repair work (row resolved or pending) | `test_regression_produces_ci_repair_work[green\|pending]` |
| Non-JSON failure is errored, not a regression | `test_non_json_diff_failure_is_errored_not_a_regression` |
| Collapse to newest head (backlog) | `test_pending_merges_collapse_to_the_newest_head` |
| Collapse while a run is in flight | `test_merges_landing_mid_run_collapse_to_the_newest` |
| One run at a time across projects | `test_one_run_at_a_time_across_projects` |
| Timeout is errored, bounded retry, exhaustion refusal, clear, replayed clear | `test_timeout_is_errored_retried_bounded_then_cleared` |
| Clear refused with zero writes | `test_retry_is_refused_unless_exhausted` |
| Lost runner | `test_lost_runner_is_errored_after_its_lease` |
| Replay no-op, and crash/restart records once | `test_replay_is_a_no_op_and_a_restart_records_once` |
| Stale head identity | `test_a_result_for_another_merge_is_errored` |
| Config shape | `test_post_merge_ab_is_optional_and_off_by_default`, `test_post_merge_ab_needs_ci_custody_to_route_through` |
| Real CLI, config resolution, refusal JSON | `test_retry_cli_resolves_config_and_refuses_with_a_registered_clear` |
| M1: a head landing mid-run does not supersede; repair registered, `routed` set; a later passed containing head does | `test_a_newer_head_supersedes_a_regression_only_once_its_ab_passed` |
| M1: a passed head that does not contain the failure never supersedes | `test_a_passed_head_that_does_not_contain_the_regression_never_supersedes` |
| M2: noisy stdout, huge, error report, zero regressions, no JSON | `test_the_diff_report_is_found_in_noisy_pnpm_output[...]` |
| M2: report read whole from `{report_path}` (> 256 KB) | `test_the_diff_report_is_read_whole_from_the_report_path` |
| S1: capture sha echo (line, JSON, wrong, missing) and placeholders | `test_the_capture_must_echo_the_merge_sha[...]` |
| S1: `git clean` keeps only `output_root`; `output_root` validation | `test_the_checkout_is_cleaned_except_the_output_root` |
| S2: exhaustion journalled once per grant, shown by explain/stuck, lifted by a grant or newer merge | `test_exhaustion_is_journalled_once_and_surfaced_by_stuck` |
| S3: a restarted runner kills the orphaned capture group | `test_a_restarted_runner_kills_the_orphaned_run_after_its_lease` |
| S3 / packet 5: a reused pid (lease create time mismatch) is never signalled; lease ends `pid_reused` | `test_a_reused_pid_is_never_signalled` |
| S4: repair evidence names the covered range | `test_the_repair_packet_names_the_covered_merge_range` |
| S5: a removed-config run is settled host-wide (result or lease) | `test_a_removed_config_never_holds_the_host_wide_slot`, `test_a_removed_config_run_with_no_result_is_lease_expired` |
| Packet 1: an ignored `node_modules/` survives every run's clean (real child); an untracked leftover does not | `test_ignored_dependencies_survive_the_per_run_clean` |
| Packet 2: a checkout that is a subfolder of another repo is errored; the enclosing head and uncommitted edit survive | `test_a_checkout_inside_another_repository_is_refused_untouched` |
| Packet 2: config load refuses a checkout inside (or equal to) a `repo_path` | `test_config_load_refuses_a_checkout_inside_a_repo_path` |
| Packet 3: a nominated scratch worktree that is the A/B checkout is not reclaimed | `tests/integration/test_worktree_cleanup.py::test_a_scratch_checkout_that_is_the_post_merge_ab_checkout_is_never_swept`, `tests/test_worktrees.py::test_the_untracked_sweep_protects_every_post_merge_ab_checkout` |
| Packet 4: no start while wound down, a start after resume; no start under host pressure; a running run is still recorded while wound down | `test_no_run_starts_while_wound_down_until_resume`, `test_no_run_starts_under_a_host_pressure_hold`, `test_a_running_run_is_still_recorded_while_wound_down` |
| Packet 5: a spawned run is a live lease with its pid/pgid and binding; natural exit ends it | `test_a_spawned_run_is_a_live_process_lease` |
| Packet 5: deadline expiry stops the tree through the registry; the lease ends | `test_the_deadline_stops_the_tree_through_the_registry`, `test_a_restarted_runner_kills_the_orphaned_run_after_its_lease` |
| Packet 6 M1: a post-`Popen` failure leaves no orphan while the slot is free | `test_a_failed_lease_binding_leaves_no_orphan` |
| Packet 6 M2: two projects on one repo/branch with the same merge shas keep separate baselines and grants | `test_two_projects_on_one_branch_never_share_a_merge_run` |
| Packet 6 M3: the suite passes with a relative `PYTHONPATH=src` | the whole file, run with `PYTHONPATH=src` |
| Critic 1: a daemon restart mid-run (a fresh registry plus `Reconciler._stage_process_leases`) produces no blocking finding | `test_a_restart_mid_run_keeps_startup_admission_open` |
| Critic 1: a mismatched binding, a `stopping` lease, or a finished run is still a blocking `orphan_process` | `test_an_unbound_or_finished_ab_lease_still_blocks_startup` |
| Critic 2: the child's own timeout kills a reparented `(sleep &)` in the wrapper's group | `test_an_in_child_timeout_kills_reparented_group_members` |

## Skipped cases and why

- **Competing mutation with two connections.** The claim and the record
  are single `BEGIN IMMEDIATE` transactions whose check is inside the
  transaction, so the case is covered by construction. It was not
  separately tested with two `Database` handles.
- **Interrupted external action (push, merge).** The operation has no
  external write. The only effect is the local child process, and the
  crash/restart case above covers it.

## Caveats

- "Host-wide" means per state database.
- Supersede candidates are still only `unresolved` successor rows,
  mirroring INFRA-550. A successor that CI already resolved never
  supersedes; the regression is closed by its repair binding instead.
- `contains` is proven only over at most 50 failed ancestors recorded at
  claim time.
- A daemon crash in the window between `Popen` and the lease-binding
  commit leaves an unleased child. The runtime applier treats an unbound
  claim as ambiguous; this runner handles it differently. The run is
  recorded "runner lost" at its deadline, which frees the slot, and the
  unleased child still enforces its own `timeout_seconds` on the capture
  and diff commands, so it does not run unbounded. This runner never
  signals it, because it has no lease to stop it through.
- A deadline stop that never proves exit keeps holding the host-wide
  slot. `request_stop` either raises `StopBlocked` or returns
  `exited=False` (`kill_unconfirmed`, `stop_in_progress`,
  `stop_owned_elsewhere`), and the lease stays `stopping`. Every later
  tick's `_settle` retries the same identity-checked
  `ProcessRegistry.request_stop(lease_id, "post_merge_ab.deadline:<run_id>")`,
  which is the registry's own recovery path, and records "runner lost"
  once exit is proven. The same applies after a result is recorded if
  `_end_lease` cannot prove exit, although that case no longer holds the
  slot. There is no `stuck` item for this, because no operator clear
  command for process leases exists and adding one is out of scope.
  Startup reconciliation reports it and keeps admission closed:
  - a still-live `stopping` lease is a blocking `orphan_process` (it is
    never excused);
  - otherwise it is a blocking `incomplete_stop`.

  The clear for both is the recommended action they carry: resume the
  stop through `ProcessRegistry.request_stop` with the recorded
  checkpoint. The A/B step does this itself on its next tick.
- The installed dependencies are not refreshed automatically (see
  Provisioning); a lockfile change needs the `sh -c` capture form or a
  manual reinstall.
- Run dirs (`spec.json`, `result.json`, logs) are not pruned.
- The checkout is `--force` checked out, so it must be dedicated.
  `load_settings` refuses any path at or inside a `repo_path`, and the
  child refuses anything that is not a git toplevel; neither can prove
  nobody edits a separate clone by hand.
- The retry backoff (5 minutes) and lease grace (2 minutes) are module
  constants, not config keys.
