# INFRA-559 candidate notes: the daemon is the one background system

Before this change the host ran four launchd jobs: the daemon
(`com.<operator>.hermes-orchestrator`), the console
(`com.<operator>.hermes-operations`, `serve-console`), `usage-census`
(`com.<operator>.usage-census`, every 900 s) and `token-cost`
(`com.<operator>.token-cost`, daily 23:51). This candidate adds one
optional collaborator on `_run_daemon` (`background_jobs_tick`), called
in the existing `_maintenance` pass under the same `suppress(Exception)`
guard. It does not add a parallel scheduler. All three non-daemon labels
become daemon-owned: two jobs and a supervised console. INFRA-439's
in-process `token_cost_tick` collaborator is deleted (correction
9be48d14, packet 3). Token-cost is now the `token-cost` job
(`daily_at: "23:51"`). It runs `harness token-cost --record` as a child
with a timeout, so there is one scheduling mechanism, not two.

## What changed

- `config/jobs.yaml` is new and optional. When it is absent, nothing
  changes: `_daemon_background_jobs_tick` returns `None` and no
  collaborator is wired. The models (`background_jobs.py`) are
  `extra="forbid"`. An invalid file never fails `Settings`. It is
  reported as `jobs_error` and printed at daemon start, and the daemon
  runs with no jobs. Old runtimes never read the file.
  ```yaml
  jobs:
    - name: usage-census
      command: [/usr/bin/python3, /ops/usage-census.py]
      interval_seconds: 900        # or: daily_at: "23:51" (local time)
      timeout_seconds: 840
      working_directory: /ops      # optional
      environment: {PATH: /usr/bin:/bin}   # optional
  console:                         # optional: supervise serve-console
    command: [/path/to/harness, serve-console, --port, "8787"]
    backoff_initial_seconds: 5
    backoff_max_seconds: 300
  ```
- Migration `0136_background_jobs.sql` adds one `background_jobs` row per
  job. The row holds kind, schedule, next run, run count, last start and
  finish, outcome, exit status, running pid and create time, deadline, and
  consecutive failures. The live schema is 135, so this is the next
  number. No other branch or main carries a 0136 (checked with
  `git ls-tree` across all local and remote refs).
- Each job logs to `state_dir/jobs/<name>/output.log`, which is rotated
  once to `output.log.1` past 5 MiB.
- `board` (text and JSON) and `explain job <name>` show each job's last
  run, exit status and next run. Every row, token-cost included, is read
  from `background_jobs`. There is no synthetic row.
  - A row whose job is no longer in `config/jobs.yaml` is marked
    `(not configured in config/jobs.yaml)`.
  - An invalid `jobs.yaml` shows a `jobs_error:` line (JSON
    `"jobs_error"`).
  - The board resolves `config/` from the installed launcher's `PROJECT=`
    root, the same root the daemon loads. It falls back to `--repo-root`
    only when there is no launcher.
  - Tests: `test_board_marks_unconfigured_rows_and_shows_the_jobs_error`,
    `test_board_reads_the_launchers_config_root_not_the_cwd` and
    `test_board_shows_token_cost_from_its_job_row_only`.
- `harness token-cost [--record] [--window-hours H] [--json]` and
  `harness token-census ...` are new subcommands.
  - `token-cost --record` is the job's entry point. It calls the
    INFRA-439 `token_cost_tick`, whose 23h30m self-gate keeps a replayed
    or manual run from appending twice.
  - `token-census` reuses INFRA-555's `token_census` argument parser
    unchanged.
- `jobs migrate-launchd --dry-run|--apply` is new (`jobs_migration.py`).
- `_fleet_kickstart` (runtime activation) skips `com.<operator>.hermes-operations`
  once `launchctl print` proves that label is not loaded (exit 113). Without
  this skip, activation's `kickstart -k` of a retired label would fail with
  `check=True`.
- Five typed refusals are new: `jobs_config_invalid`,
  `launchd_plist_unsupported`, `jobs_entry_conflict`,
  `launchctl_bootout_failed` and `jobs_config_root_unproven`.
  `REFUSALS` goes from 48 (origin/main at the 8e313644 merge) to 53.
  **Pre-submit critic follow-up:** `jobs_config_root_unproven` covered
  three distinct causes with one clear that only actually cleared one of
  them (a plain re-run refused again for the other two). Split into
  `jobs_config_root_unproven` (a different root — clear: re-run with
  `--repo-root {config_root}`), `jobs_config_dir_missing` (the right
  root, no `config/` yet — clear: create it, then re-run) and
  `jobs_launcher_unrendered` (no `PROJECT=` line at all — clear:
  `deploy-install --execute` re-renders the launcher). `REFUSALS` is 55.

## Operation 1: scheduled job tick

- **Entry point.** `_run_daemon` → `_maintenance` → `background_jobs_tick`
  (= `JobRunner.tick`). It is composed in the production daemon command
  by `_daemon_background_jobs_tick(settings, runtime.database)`. It also
  runs once at daemon start.
- **State change.**
  - Before spawning, a run is claimed in one CAS UPDATE on
    `background_jobs`. The claim sets:
    - `last_outcome='running'`;
    - `run_count+1`;
    - `next_run_at = next_run_after(job, now)`;
    - `running_deadline_at = now + timeout`.
  - After `Popen`, the pid and its process create time are recorded.
  - When the child exits, the run is settled `exited` with its exit
    status. When the deadline passes, the process group gets SIGKILL and
    the run is settled `timed_out`. When the spawn raises, the run is
    settled `spawn_failed`.
  - The child runs in its own session (`start_new_session=True`), so the
    timeout kill reaches its whole group.
  - The tick only polls (`Popen.poll`). It never waits on a child: a
    killed child is reaped on a later tick.
  - When the leader exits normally, whatever is left in its process group
    (a backgrounded grandchild) is killed with `killpg` only. It never
    falls back to a plain `kill` of the now-free leader pid. A group id
    cannot be reused while a member is alive.
- **Identity checks.**
  - The claim compares `run_count` and the exact `next_run_at` it read,
    and requires `last_outcome != 'running'`. Every settle is a CAS on
    `(name, run_count, last_outcome='running')`. A second daemon or a
    stale runner loses the CAS and does nothing.
  - A survivor is recognised only by pid plus `create_time`, through
    `processes.PsutilProcessInfo.is_running` / `.create_time`: the
    harness's existing identity check, with zombies excluded. A recycled
    pid is never adopted or killed.
- **Restart and replay.**
  - The next run is always computed from durable state.
    - An interval run is due at the last claim plus the interval.
    - A daily run is due at the first local `HH:MM` strictly after the
      last claim.
  - A restart inside the interval does not re-run the job. After downtime
    spanning several slots, the job runs exactly once to catch up and is
    rescheduled from that run.
  - A new job runs on the first tick if it is interval-based. A daily job
    waits for its next time.
  - If the schedule changes, `next_run_at` is recomputed from the durable
    `last_started_at`.
  - A child that is still running when the daemon restarts is adopted.
    Its deadline is still enforced, and it is not spawned again.
  - Recovery runs on **every tick**, not once per daemon start
    (correction S1). Any `running` row this runner does not track is
    handled the same way:
    - it is adopted when its pid and create time are alive;
    - otherwise it is settled `lost`;
    - a row for a job no longer configured is always settled `lost`.

    A row is left `running` when a settle or pid-record write raised
    (for example, a busy database), when a previous daemon left it, or
    when the claim-to-pid window crashed. Such a row therefore recovers
    on the next tick; it cannot wedge its job until a restart.
- **Crash between spawn and the durable record.** The claim commits
  before the spawn. If the daemon dies between claim and pid record, the
  row stays `running` with a null pid. The next daemon settles it `lost`
  and does not re-run that slot, so each slot runs at most once. The
  cost: an orphan child from that window, if it exists, runs without a
  timeout (it is in its own session, so a daemon stop does not kill it).
  If the pid-record UPDATE itself raises after a successful spawn, the
  runner kills the child before re-raising, so no untracked child is
  left. A scheduled job's whole group is killed. The console shares the
  daemon's group, so only the console itself is killed.
  A child that exits while it is adopted also settles `lost`, because its
  exit status is unknowable to a non-parent.
- **Refusal.** None at tick time. The tick is best-effort maintenance. Spawn errors become a durable `spawn_failed` outcome,
  and the job is not retried until its next slot.
- **Tests** (`tests/test_background_jobs.py`):
  - `test_a_hung_job_is_killed_at_its_timeout_and_the_tick_never_waits`
    asserts that each tick takes under 1 to 2 s against a child that
    sleeps for 120 s.
  - `test_interval_job_neither_double_runs_nor_skips_across_a_restart`
    covers the restart, the single catch-up and the log count.
  - `test_a_restart_adopts_a_running_child_instead_of_spawning_another`.
  - `test_a_crash_between_claim_and_pid_record_is_lost_not_rerun`.
  - `test_a_spawn_failure_is_recorded_and_waits_for_the_next_slot`.
  - `test_a_busy_settle_never_wedges_the_job` (S1). A settle that raises
    `database is locked` leaves the row `running`. The next tick settles
    it `lost` with no restart, and the job runs again at its next slot.
  - `test_a_failed_pid_record_kills_the_child_before_raising` (S1).
  - `test_a_grandchild_dies_with_its_exited_job` (N1).
  - `test_daily_schedule_uses_the_local_wall_clock` and
    `test_daily_job_waits_for_its_time_then_catches_up_once`.
  - `test_a_schedule_change_recomputes_from_the_durable_last_run`.
  - `test_the_daemon_maintenance_pass_calls_the_job_tick`, which goes
    through `_run_daemon`.
  - `test_the_daemon_no_longer_calls_token_cost_in_process`: there is no
    `token_cost_tick` parameter and no `_daemon_token_cost_tick`, and a
    daemon tick never calls it.
  - `test_the_token_cost_command_records_once_per_day` and
    `test_the_token_census_command_passes_its_arguments`.
- **Cases skipped.**
  - Stale input: there is no caller-supplied revision.
  - Competing mutation: covered by the CAS predicates and not
    separately tested with two connections. Only one daemon holds the
    daemon lock.

## Operation 2: console supervision

- **Entry point.** The same `JobRunner.tick`, via `_supervise_console`,
  when `console:` is configured.
- **State change.**
  - The console row (`kind='supervised'`) is claimed and spawned like a
    scheduled job, but in the daemon's own process group
    (`start_new_session=False`). When launchd stops or restarts the
    daemon, it kills the console with it, just as it did as a separate
    job.
  - On exit, the row is settled `exited` with the exit status, and
    `next_run_at` becomes the restart time:
    - The backoff is `min(max, initial * 2**(failures-1))`.
    - Failures reset once the console has stayed up for at least 300 s.
- **Identity checks.** Same pid plus create-time identity as for
  scheduled jobs.
- **Restart and replay.**
  - A new daemon generation never adopts a console left by the previous
    one. If such a console is alive, the new daemon:
    1. sends it SIGTERM;
    2. settles its row `replaced`;
    3. waits for it to exit (SIGKILL after 10 s);
    4. starts its own.
  - So `serve-console` always journals `console.started` itself
    (`RuntimeActivator.confirm_startup`) for the generation being
    activated.
  - The first job tick runs at daemon start, before cmux reconciliation.
    This is so that confirmation lands inside activation's 60 s verify
    window.
- **Crash between spawn and the durable record.** The row is left
  `running` with a null pid. The next daemon settles it `lost` and starts
  a fresh console. An orphan console from that window would fail to bind
  its port and exit. The new one restarts with backoff until the port is
  free.
- **Refusal.** None. A spawn error is `spawn_failed` and backs off.
- **Tests.**
  - `test_the_console_is_restarted_with_backoff_after_it_exits` checks
    the exit status, a 5 s then 10 s backoff, two starts and the log.
  - `test_a_restarted_daemon_replaces_the_previous_console`.

## Operation 3: `jobs migrate-launchd`

- **Entry point.** `harness jobs migrate-launchd --dry-run|--apply
  [--launch-agents-dir DIR] [--json]` → `cli._jobs` →
  `jobs_migration.prove_config_root`, then `plan_migration` /
  `apply_migration`. The launchctl runner is `cli._jobs_launchctl_runner`
  (`/bin/launchctl`). Tests replace it with a fake.
- **Config-root proof (packet 2).** Before any read of plists or any
  effect, `_jobs` reads the installed launcher
  (`<state_dir>/bin/hermes-orchestrator`) and takes its first `PROJECT=`
  line. This is the root the daemon loads `config/` from, parsed with the
  same `_LAUNCHER_CONFIG_ROOT` regex `env` uses. The command refuses one
  of three typed codes, each with its own clear (pre-submit critic
  follow-up — the original single `jobs_config_root_unproven` code
  covered all three, but its one clear, a plain re-run, only actually
  cleared the first):
  - `--repo-root` resolves to a different path than the launcher's
    `PROJECT=` → `jobs_config_root_unproven`; clear: re-run with
    `--repo-root {config_root}` (the launcher's real root).
  - that root has no `config/` directory yet → `jobs_config_dir_missing`;
    clear: create `{config_root}/config`, then re-run.
  - the launcher has no `PROJECT=` line at all → `jobs_launcher_unrendered`;
    clear: `deploy-install --execute` re-renders the launcher (the config
    root cannot be compared to anything, so there is nothing to re-run
    with until it is).

  Without this proof, a `jobs.yaml` written under the wrong root would
  leave the retired jobs unscheduled while the daemon reads a config
  that has no entries. The refusal happens before plan, launchctl, move
  or write. Job commands are built from the same proven root and state
  dir: `<launcher> --repo-root R --state-dir S <subcommand>`.
- **State change.**
  - **Dry-run** reads the three plists and the current `jobs.yaml`, then
    prints the plan and the resulting config. It writes nothing and makes
    no launchctl call.
  - **Plan source.** The plan reads each plist from LaunchAgents or,
    once an earlier apply has moved it, from
    `state_dir/jobs/launchd-retired/`. Each step reports a `location` of
    `launch_agents`, `retired` or `absent`.
  - **Apply** takes the same plan, then:
    1. For each plist still in LaunchAgents:
       1. Runs `launchctl print gui/<uid>/<label>`.
       2. If the label is loaded (exit 0), runs `launchctl bootout`.
          Exit 113 means it is not loaded.
       3. Moves the plist to `launchd-retired/`. It is moved, not
          deleted, so rollback is a copy back.
    2. Only when every label is retired, writes `config/jobs.yaml`
       atomically (temporary file, then `os.replace`), and only if it
       changed.
  - **Why this order (correction S2).** Runtime activation restarts the
    daemon on every merge. If the config were written first, a partial
    failure would leave a `jobs.yaml` entry beside a still-loaded launchd
    job, and the next activation would run both. With the config written
    last, the worst partial state is "some labels retired, no config
    yet". Then those jobs are not running until the re-run, but nothing
    runs twice.
  - **Dropped plist keys (N5).** Keys other than `Label`,
    `ProgramArguments`/`Program`, `StartInterval`/`StartCalendarInterval`,
    `WorkingDirectory` and `EnvironmentVariables` are dropped, not
    refused. The daemon supervises, schedules and logs itself, so keys
    like these have no job equivalent:
    - `KeepAlive`, `RunAtLoad`, `ExitTimeOut`;
    - `ProcessType`, `SoftResourceLimits`, `ThrottleInterval`;
    - `StandardOutPath` and `StandardErrorPath`.

    The token-cost step also drops `ProgramArguments`, because its
    script is retired with the plist. Each step lists the dropped keys
    under `dropped`, and the text output prints them. The tests assert
    the exact dropped sets against fixtures shaped like the three live
    plists (packet 4f).
  - What each plist becomes:

    | Plist | Result |
    | --- | --- |
    | `com.<operator>.usage-census` | the `usage-census` job, with the plist's argv, working directory and environment. Timeout is `interval - 60` (minimum 60). |
    | `com.<operator>.hermes-operations` | the `console:` entry |
    | `com.<operator>.token-cost` | the `token-cost` job: `<launcher> --repo-root R --state-dir S token-cost --record --window-hours <plist's window, default 24>` on the plist's `StartCalendarInterval` (daily 23:51), timeout 3600 s |
    | (no plist) | the INFRA-555 `token-census` job, added when absent: `<launcher> ... token-census --out S/usage/token-latest.md --db S/state.db --projects-config R/config/projects.yaml`, daily 23:55, timeout 3600 s. An existing `token-census` entry is kept as the operator wrote it (`status: kept`). |

  - The daemon's own plist is never touched.
- **Identity checks.**
  - An existing `jobs.yaml` entry with the same name and a different
    definition refuses `jobs_entry_conflict` before any write. An
    identical entry is accepted as already migrated.
  - A plist that cannot be translated refuses `launchd_plist_unsupported`:
    it is unreadable, has no `ProgramArguments`/`Program`, or has a
    schedule that is neither `StartInterval` nor a daily
    `StartCalendarInterval {Hour, Minute}`. Other keys are dropped and
    reported, as described above.
  - Environment keys that look like secrets are refused rather than
    copied into config.
  - An existing `jobs.yaml` that does not parse refuses
    `jobs_config_invalid`.
- **Restart and replay.**
  - Apply is idempotent. After a full apply, a second apply reads every
    plan from the retired copies (`already_retired`), finds the config
    unchanged, runs no launchctl command and writes no file.
  - After a partial apply (the first label retired, the second bootout
    failed), no `jobs.yaml` exists. The re-run reads the retired label's
    plan from `launchd-retired/`, boots out the rest, then writes the
    same config a clean apply would.
- **Crash between an external action and the durable write.** If apply
  dies after a bootout or move but before the config write, the effect
  is the partial state above: those jobs are stopped and the config is
  not yet written. The re-run converges. No state exists in which both
  launchd and the daemon run the same job.
- **Refusal.** The result is `launchctl_bootout_failed` when:
  - `launchctl bootout` exits non-zero;
  - `print` returns anything but 0 or 113;
  - `launchctl` does not finish within 90 s (`subprocess.TimeoutExpired`
    is caught and converted, N3);
  - `launchctl` cannot be run at all (an `OSError` from
    `subprocess.run`, packet 4b);
  - the move of an unloaded plist into `launchd-retired/` raises an
    `OSError` (packet 4b). The label is unloaded, and its plist is left
    in place.

  In each case:
  - that plist and every later one stay in place;
  - no config is written;
  - the command exits 1 with
    `{"refused": code, "detail": ..., "refusal": refusal_payload(code)}`.
    The text output prints `refused: ...` and a `clear:` line (packet
    4c).

  `jobs_config_root_unproven` and every other refusal happen before any
  effect.
- **Tests.**
  - `test_migrate_launchd_dry_run_writes_nothing` takes a byte snapshot
    of the LaunchAgents and config dirs, checks for no `state_dir/jobs`
    and asserts zero launchctl calls.
  - `test_migrate_launchd_apply_writes_entries_and_retires_the_plists`
    covers:
    - the entries;
    - bootout only for loaded labels;
    - token-cost and token-census as jobs;
    - plists moved;
    - `load_settings` reading the result;
    - replay as a no-op.
  - `test_migrate_launchd_refusals` checks that a conflict writes
    nothing, and that a bootout failure leaves the plist, writes no
    config, and a replay converges.
  - `test_a_partial_apply_writes_no_config_and_a_rerun_converges` (S2):
    bootout #2 fails, no `jobs.yaml` exists, and the re-run converges.
  - `test_a_hung_launchctl_is_the_typed_refusal` (N3).
  - `test_an_oserror_from_launchctl_is_the_typed_refusal_payload` and
    `test_a_failed_plist_move_is_the_typed_refusal_and_a_rerun_converges`
    (packet 4b).
  - `test_migrate_launchd_plan_over_production_shaped_plists` (packet
    4f) asserts the dropped-key sets.
  - `test_apply_refuses_an_unproven_config_root_with_zero_effects`,
    parametrized over `no_config_dir`, `not_the_live_root` and
    `no_launcher` (packet 2). It snapshots LaunchAgents and the state and
    config dirs before and after, and asserts zero launchctl calls.
  - `test_an_operator_token_census_entry_is_kept`.
  - The apply test compares the written `jobs.yaml` to the whole
    expected live-shaped config:
    - usage-census;
    - the console with its full argv;
    - token-cost;
    - token-census.
  - The partial-apply test re-runs from the proven live root.
  - `test_fleet_kickstart_skips_a_retired_operations_label`.

## Analogous mechanisms searched

- `_run_daemon`'s optional collaborators (`child_reconciliation`,
  `stray_report_tick`) were followed exactly: an optional collaborator,
  `suppress`, and inclusion in the all-None maintenance check. INFRA-439's
  `token_cost_tick` collaborator used the same shape. It is deleted
  rather than kept beside the job, which would be a second
  representation of one schedule (review contract §5).
- `env`'s launcher `PROJECT=` parse (`_LAUNCHER_CONFIG_ROOT`) is reused
  through one helper, `_launcher_config_root`, by `env`, `jobs` and
  `board`.
- `deploy/launchd.py` renders the four plists. It is left in place so the
  migration can be rolled back.
- `_fleet_kickstart` and `ActivationApplier(verify_services=("daemon",
  "console"))`: the console still confirms `console.started`, so
  verification is unchanged.
- **Process identity (correction S4).** `processes.py` already has
  `PsutilProcessInfo`, the harness's (pid, create_time) identity:
  `create_time(pid)` and `is_running(pid, create_time)`, with zombies
  excluded. The runner now uses it (injectable as `process_info`) in
  place of its own `process_created`/`same_process`, which are deleted.
  It is imported lazily, because `processes` imports `db` and
  `background_jobs` is imported by `config`.
  - Group kill: `processes.py` kills by the lease's recorded `pgid`
    through `ProcessRegistry`/`StdOsPort.killpg`. That is bound to the
    `process_leases` table and its stop-evidence gates, and nothing
    equivalent exists for a bare pid. So `_kill_group` stays, together
    with the new `_kill_leftover_group`, which only calls `killpg`.
- **Activation restart hint (S5).** The `runtime reattempt` refusal
  (`_runtime_activate`) used to name both kickstart labels. When
  `jobs.yaml` has a `console:` entry, it now names only the daemon label,
  because the daemon restart restarts the console. Without that entry
  the hint is unchanged.
  (`test_the_restart_hint_names_the_operations_label_only_without_a_console_job`
  in `tests/test_runtime_reattempt.py`.)
- `config/jobs.example.yaml` (N7) is checked by
  `test_the_checked_in_example_is_a_valid_jobs_table`.
- **Pre-submit critic follow-up.** `deploy/launchd.py:401-407` (`common`,
  inside the two-service builder) builds the exact same 5-element tuple
  `HarnessCommand.argv` does: `(launcher, "--repo-root", repo_root,
  "--state-dir", state_dir)`. Not reused: `common` is a private local in
  a `PurePosixPath`-typed deploy-time function (it renders plist
  `ProgramArguments` for a target that may not be this host), never
  exported, while `HarnessCommand` is local-`Path`-typed and execs a
  subprocess on this host right now. The only thing they share is five
  lines of string formatting with no behavior in common; importing
  `deploy.launchd` into `jobs_migration` to save that would couple two
  independently-shaped domains (install-time rendering vs. runtime
  child-process exec) for no real duplication risk -- a schedule or
  label change in one has nothing to say about the other. Left as two
  copies.

## INFRA-555 (per-task cost telemetry): scheduled by migrate-launchd

The issue says token-cost "absorbs INFRA-555". INFRA-555's code is
merged (`hermes_orchestrator.token_census`, which writes
`usage/token-latest.md`). Its daily run was left as an operator step that
was never done.

`jobs migrate-launchd` now adds a `token-census` job (daily 23:55, after
token-cost's 23:51). It runs through the launcher's new `token-census`
subcommand, so it needs no interpreter path. The two stay separate jobs,
because they write different files. An operator-written `token-census`
entry is kept unchanged.

## Caveats

- The daemon reads `jobs.yaml` only at start. A config change needs a
  daemon restart, which is what launchd behaviour was before as well.
- Job granularity is the daemon maintenance interval (about 30 s).
- Jobs are not gated by the inspection-only hold. This matches launchd
  today.
- A job that exits while it is adopted after a restart settles `lost`,
  with an unknown exit status.
- Board JSON repeats the global job list in every project's board dict.
- The deploy-rendered `harness` wrapper and the deploy inventory still
  name the operations label. The installed `~/.local/bin/harness` touches
  only the daemon label. A later cleanup can drop the operations,
  census and token-cost plists from `deploy/launchd.py` once the
  migration has run.
- The capability cards were regenerated (`python -m
  hermes_orchestrator.capabilities --write`). The `explain` line now
  reads `explain issue|job <issue_id|job_name>`, with the purpose
  "`issue`: one issue end to end ...; `job`: one background job's last
  run, exit status and next run" (packet 4e).
- **Token-cost gap.** From activation of this runtime until
  `migrate-launchd --apply` runs, no daemon code runs token-cost: the
  in-process tick is gone. The launchd `com.<operator>.token-cost` job
  keeps running it until the apply retires that label. If the plist is
  retired without the apply, or rolled back without re-bootstrapping it,
  token-cost does not run. Its self-gate makes the first job run after
  the gap safe.
- **Flaky test.** `test_a_restarted_daemon_replaces_the_previous_console`
  failed once in a combined run and passed in four of four
  whole-file runs. It is a timing-sensitive test in code this correction
  did not touch.
- `tests/test_cli.py`: the candidate and origin/main have the same 11
  failures (the candidate has 802 passed, main 803). The difference is
  the deleted `test_daemon_tick_calls_the_wired_token_cost_closure`.

## Operator steps for the live migration (the lead, after merge)

The launcher is the active runtime launcher. `--repo-root` must be the
root that launcher's `PROJECT=` line names, which `harness env` reports:
`/Users/<operator>/Work/hermes-start-lane-recovery`. Any other root refuses
`jobs_config_root_unproven` with zero effects.

1. Merge, then activate the runtime as usual. The daemon migrates the
   live db to schema 136. With no `jobs.yaml`, nothing else changes. Until
   step 3, token-cost keeps running under launchd (see Caveats).
2. Preview:
   `harness --repo-root /Users/<operator>/Work/hermes-start-lane-recovery jobs migrate-launchd --dry-run`
   Check that:
   - `usage-census` has the plist's argv and a 900 s interval;
   - `console` has the full `serve-console` argv;
   - `token-cost` is a `job` with `token-cost --record --window-hours 24`,
     daily 23:51;
   - `token-census` is `added`, daily 23:55.
3. Apply:
   `harness --repo-root /Users/<operator>/Work/hermes-start-lane-recovery jobs migrate-launchd --apply`
   This boots out the three labels, moves their plists to
   `<state_dir>/jobs/launchd-retired/`, and then writes `config/jobs.yaml`.
   On a `launchctl_bootout_failed` refusal, fix the cause named in
   `detail` and run the same command again. It converges, and no
   `jobs.yaml` exists until it does.
4. Restart the daemon so it loads `jobs.yaml`:
   `launchctl kickstart -k gui/$(id -u)/com.<operator>.hermes-orchestrator`
5. Verify:
   - `launchctl list | grep <operator>` shows only the orchestrator label.
   - `harness board` shows `Jobs (4)`, with no `jobs_error:` line and no
     `(not configured ...)` marks:
     - `console running pid …`;
     - `usage-census`, due immediately on first sighting;
     - `token-cost`, next run 23:51;
     - `token-census`, next run 23:55.
   - `harness explain job token-cost` shows the next run. After 23:51 it
     shows exit 0, and `<state_dir>/usage/token-history.jsonl` has a new
     line.
   - The console answers on its port.
   - `<state_dir>/jobs/<name>/output.log` is being written.
6. Rollback:
   1. Copy all three plists (usage-census, hermes-operations and
      token-cost) back from `<state_dir>/jobs/launchd-retired/` into
      `~/Library/LaunchAgents/`.
   2. Remove `config/jobs.yaml` (or its entries).
   3. Run `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<label>.plist`
      for each one.
   4. Kickstart the daemon.

   After rollback on this runtime, token-cost runs only if its plist is
   bootstrapped again, because the daemon no longer runs it in-process.
   `token-census` has no plist and stops. Schema 136 stays; an empty
   table is harmless.
