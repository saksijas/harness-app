# INFRA-536 candidate notes: no stalled seats in the runtime activation window

## The window

`runtime-activate --apply` (`_runtime_apply`) migrates the live database
first (`Database.open(..., migrate_live=True)`). `ActivationApplier.apply`
then journals its `activation_applies` row as `intended`, builds and
proves the new artifact (`_warm_artifact`), and only then
`_commit_active_artifact` flips `runtimes/ACTIVE`. For those ~15-20s the
live schema is N+1 while ACTIVE still names the runtime shipping N, and
every command that runtime serves was refused with
`Live schema differs from the active runtime; explicit runtime-activate
required`. Agents read that as operator-only and stalled.

## Design

1. **Startup check.** `cli._reexec_before_activation_window` is the first
   statement of `main()`, before argparse, stdin or any other I/O, so an
   exec strands nothing (a hook's stdin payload is still unread). It
   reads `schema_migrations` and `activation_applies` in one `mode=ro`
   SQLite connection (never `Database.open`, never a write) and:
   - returns at once, doing nothing, unless ALL of these hold:
     - argv names a subcommand (not a bare `--help`/`-h`) that is not
       exempt (`runtime-activate`, `init`, `config-adopt`, `verify*`,
       `deploy-render`, `deploy-serve-enable`);
     - this process's code lives under `<state_dir>/runtimes/` (a
       deployed runtime). Worktree or candidate code keeps the existing
       `Candidate code cannot open deployed state` refusal, unchanged;
     - the live schema has versions this process's own migrations
       directory does not ship. This is what keeps `_warm_artifact`'s
       `--help` proof, run from the new artifact before the flip,
       running as the new artifact;
     - ACTIVE resolves;
   - execs through the installed launcher (`<state_dir>/bin/hermes-orchestrator`,
     which re-reads ACTIVE), or `uv run --project <ACTIVE>` if no
     launcher, once ACTIVE's shipped migrations cover the live schema;
   - otherwise waits, polling every 1s, only while the live schema is
     strictly ahead of ACTIVE's non-empty shipped set AND an applier's
     `intended` row (`apply_id` not `activate:%`) is under 900s old.
     The wait is bounded to 60s, or 20s for the hook subcommands (inside
     the 30s `REVIEW_GATE_TIMEOUT`). On timeout it falls through to
     ordinary dispatch.
   - A `HERMES_ACTIVATION_REEXEC` guard is set just before exec and
     popped by the next check, so the exec'd process never loops.
2. **Refusal text.** `Database.open` still refuses at once (it never
   waits). Its live-schema refusals now name the retry path and keep
   the phrase `explicit runtime-activate` for the persistent case:
   - live ahead of this runtime: `...a runtime activation may still be
     in progress: retry the same command in a few seconds. If it
     persists, an explicit runtime-activate is required`;
   - any other difference: `...if a runtime activation is in progress,
     retry the command in a few seconds, otherwise an explicit
     runtime-activate is required`.
3. `db.shipped_migration_versions(dir)` is the one migrations-glob
   helper, used by `Database.open` and the startup check.

## Review contract section 1

### CLI startup check (`cli.main` -> `_reexec_before_activation_window`)

- **Entry point.** Every `hermes-orchestrator` invocation, including the
  Claude Code hooks bound to the installed launcher.
- **State change and side effects.** None durable: one read-only SQLite
  connection, then at most one `os.execv`. Sets the guard variable only
  immediately before exec.
- **Identity and revision checks.** Coverage is by migration version
  sets: this process's own `migrations/` directory, and
  `<ACTIVE>/src/hermes_orchestrator/migrations`, against the applied
  `schema_migrations` versions. "In progress" is the applier's own
  `intended` row, journaled before the artifact build and the ACTIVE
  flip. It is not the newest `runtime_activations` state, which read
  `failed` after an earlier failure and `active` after a killed applier.
- **Retry and recovery.** A retry after a failed activation waits on the
  new applier's fresh `intended` row. A killed applier's `intended` row
  stops counting after 900s. A re-exec'd process skips the check once.
- **Refusal behavior.** The check never refuses. On any ambiguity or
  timeout it falls through, and `Database.open`'s refusal (below)
  fires with zero writes.

### `Database.open` live-schema refusal

- **Entry point.** `Database.open(path)` on the deployed state db
  without `migrate_live`, reached by every command.
- **State change and side effects.** None; the refusal is raised before
  any write (tests snapshot the db).
- **Identity and revision checks.** Unchanged: shipped vs applied
  migration versions.
- **Retry and recovery.** The text names the retry; `runtime-activate`
  remains the recovery when it persists.
- **Refusal behavior.** `LiveDatabaseRefused`, zero writes; only the
  message changed.

## Section 2 cases

| Case | Test (`tests/test_cli_activation_reexec.py` unless noted) |
| --- | --- |
| Normal success (issue acceptance: N+1 applied, ACTIVE=N, then flip) | `test_activation_window_then_flip_execs` |
| Already settled, stale runtime | `test_settled_execs_through_the_installed_launcher`, `..._falls_back_to_uv_run_...` |
| Exec before stdin read or db write | `test_main_execs_before_any_stdin_read_or_durable_write` |
| Replay (re-exec'd process) | `test_guard_env_var_is_popped_not_merely_read` |
| New artifact's `--help` proof | `test_new_artifact_help_proof_is_never_redirected` |
| Worktree code, exempt command, no deployed state | `test_worktree_code_is_never_redirected`, `test_exempt_command_...`, `test_no_live_state_dir_...` |
| Retry after a failed attempt | `test_retry_after_failed_attempt_waits_on_the_new_intent` |
| No applier / killed applier | `test_no_fresh_applier_refuses_without_waiting` |
| Unresolvable ACTIVE | `test_unresolvable_active_does_not_wait` |
| Wait bounds | `test_wait_bounds_by_command_kind` (injected clock) |
| Refusal text | `tests/test_live_database.py::test_activation_window_refuses_immediately_and_names_retry_path` |

Skipped cases:

- **Competing mutation.** The check writes nothing, so there is no
  compare-and-set to race.
- **Interrupted external action.** The only external effect is `execv`,
  which either replaces the process or returns and falls through.
- **Follow-on lifecycle transition.** Activation itself is unchanged.
- **Plain `runtime-activate` without `--apply`.** It journals no
  `activation_applies` row, so its window has no in-progress signal;
  callers get the immediate retry-naming refusal rather than a wait.
- **The milliseconds between the migration commit and the `intended`
  journal write.** Same outcome: the immediate retry-naming refusal.
