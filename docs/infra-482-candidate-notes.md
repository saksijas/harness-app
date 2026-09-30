# INFRA-482 candidate notes: stale-copy refusal and `env`

Per `docs/review-contract.md`. Two changed operations; only the cases that
can occur are listed.

## (a) The one executable path: no new launcher

The wrapper the issue asks for already exists. `deploy/launchd.render_bootstrap`
renders it, `deploy-install` installs it at `<state-dir>/bin/hermes-orchestrator`,
and `hook_install.stable_launcher_path` spells that path once. It reads
`<state-dir>/runtimes/ACTIVE` and execs `uv run --project "$ACTIVE"
hermes-orchestrator`. When there is no ACTIVE it falls back to the config
clone. The launchd jobs, installed hooks and route wrappers already call
it. This candidate does not change the rendered script. A change would
alter `bootstrap_identity`, and the installed launcher would then fail
deploy-status and uninstall until someone reran deploy-install. The
refusal and `env` both name this launcher. They get the path from
`db.stable_launcher_for`, which delegates to `stable_launcher_path`.

## (b) `Database.open`: stale-copy refusal

- **Entry point.** `Database.open`, which every CLI command, the daemon and
  every hook use to open state. `_refuse_stale_runtime(connection,
  resolved)` is called inside the existing `try`, but only on the
  non-live-or-migrating path (`if live and not migrate_live: ... else:
  _refuse_stale_runtime(...); database._apply_migrations()`). It does
  **not** run on the live, non-migrating branch: that branch owns its own
  "database ahead of the active runtime" handling (today the generic
  `LiveDatabaseRefused("Live schema differs ...")`; INFRA-536, in
  progress, changes that branch to wait for ACTIVE to flip and raise
  `ActivationSettled` for the CLI to re-exec). Running
  `_refuse_stale_runtime` unconditionally, before that `if`, would have
  pre-empted INFRA-536's activation window with the wrong typed refusal;
  it now only ever fires for a non-live database or an explicit
  `migrate_live=True` open.
- **State change.** None. It only reads `schema_migrations` through
  `_recorded_versions`. It does not call `_applied_versions`, so the
  concurrency tests' hook on that method sees no extra call.
- **Identity check.** `max(schema_migrations)` of the target database
  against `bundled_migration_max()`, which is the highest `NNNN_*.sql` in
  this code's own `_MIGRATIONS_DIR`. It refuses only when the database is
  strictly ahead. A database that is missing a lower version (INFRA-349
  parallel numbering) still goes through the existing runner or the
  live-mode subset check, unchanged.
- **Refusal.** `StaleRuntimeRefused(LiveDatabaseRefused)` with
  `reason = "stale_runtime_copy"`, carrying `bundled_max`, `database_max`
  and `launcher`. The message names `<state-dir>/bin/hermes-orchestrator`
  only when that launcher `is_file()`; a state dir with no deployed
  launcher gets version-numbered advice instead ("use a checkout that
  ships migration N or later") rather than naming a path that is not
  actually there. Either way it also suggests `env`. Nothing is written,
  and the connection is closed by the existing `except BaseException`. On
  a live database, a copy that is not the ACTIVE runtime is still refused
  before SQLite connects, by `_live_database_mode`; that message
  unconditionally names the launcher (it is a separate refusal, about
  candidate-vs-ACTIVE identity, not migration staleness, so it is out of
  scope for the `is_file()` gating).
- **Recovery.** Rerun the command through the named launcher, or, if none
  is named, through a checkout new enough to ship the required migration.
- **Cases.** Stale input, launcher installed:
  `test_state_dir_one_migration_ahead_refuses_naming_the_launcher`. Stale
  input, no launcher installed:
  `test_state_dir_one_migration_ahead_without_a_launcher_advises_a_newer_checkout`
  asserts `refusal.launcher is None` and the path string is absent from
  the message. Both check the typed refusal and zero writes. Live,
  non-migrating branch, database ahead:
  `test_live_non_migrating_open_with_db_ahead_does_not_raise_stale_runtime_refused`
  asserts today's existing `LiveDatabaseRefused` fires and it is *not* a
  `StaleRuntimeRefused` -- this is the case INFRA-536 will change later,
  left untouched here. Normal success:
  `test_database_at_the_bundled_max_still_opens`. Follow-on transition:
  runtime-activate opens with `migrate_live=True` from a checkout at or
  ahead of live, so it passes. Activating an older checkout over a newer
  schema now refuses at open. It was already unactivatable (reactivate's
  schema check). Replay, competing mutation and interrupted external
  action cannot happen because nothing is written.

## (c) `hermes-orchestrator env`

- **Entry point.** `cli._main` dispatches `env` to `cli._env`. That is two
  added lines in the dispatch chain. `main()` startup is untouched.
- **State change.** None. It reads `runtimes/ACTIVE`, `RUNTIME_SHA`, and the
  installed launcher text, and opens `state.db` with `mode=ro`
  (`db.read_schema_version`). It does not call `load_settings` or
  `Database.open`, so a stale or refused copy can still report.
- **Output.** `--json` gives a JSON object; without it, `key: value` lines.
  The fields are `active_runtime`, `runtime_sha`, `launcher`,
  `launcher_exists`, `config_root`, `state_dir`, `schema_version`,
  `bundled_migration_max`, `running_code`, `running_active_runtime` and
  `stale`. `config_root` is parsed from the installed launcher's
  `PROJECT="..."` line, which is the config clone that deploy-render
  rendered. It is not taken from this invocation's `--repo-root`. In human
  mode, a stale copy also writes a `stale_runtime_copy` line naming the
  launcher to stderr. The exit code is 0.
- **Cases.** Normal success, through `cli.main` and the installed console
  script subprocess: `test_env_through_the_cli_entry_point` and
  `test_env_through_the_installed_console_script`, which also check zero
  writes. `test_env_with_no_deployment_reports_absences` covers a state
  dir with no deployment.

## Prompts

`prompts/claude-coordinator.md` no longer hardcodes `REPO_ROOT` and
`STATE_DIR`. It had `/Users/josystem/hermes-orchestrator`, which is not
the daemon's config root. It now says to take both from `"$LAUNCHER" env
--json`. The merger prompts and the lead prompt point at `env` for the
same paths.

## Not in this candidate (live host, handled by the lead)

- Removing the config root's `.venv`. Deleting it is acceptance item 1.
  It is a live host change and is intentionally not done here. Nothing
  under `~/.local/share/hermes-orchestrator` is modified.
- The hand-installed hot-fix `~/.local/bin/hermes-orchestrator` (execs
  `$ACTIVE/.venv/bin/hermes-orchestrator`) says to delete it once the
  durable version lands. The durable path is
  `<state-dir>/bin/hermes-orchestrator`. Whether to keep the
  `~/.local/bin` alias is the lead's call.
## `env`'s `checkouts` drift report

`_env` now also reports each named checkout's drift from `origin/main`
under `report["checkouts"]`, keyed by role: `config_root` and
`active_runtime`. For a role whose path is unknown (no launcher parses
to a `config_root`, no `ACTIVE` runtime recorded) the entry is `None`.
Otherwise it is `{path, head, ahead, behind}`, built by
`cli._checkout_drift`:

- `head` is `git rev-parse HEAD` in that checkout.
- `ahead`/`behind` come from a single
  `git rev-list --left-right --count origin/main...HEAD`: the left
  (`origin/main`-only) count is `behind`, the right (`HEAD`-only) count
  is `ahead`.
- Both commands run with `cwd=path`, a 10s timeout, and never fetch --
  `origin/main` must already be resolvable locally. Any failure (not a
  git checkout, no local `origin/main`, git missing, timeout) reports
  `head`/`ahead`/`behind` as `None` rather than raising; `path` is
  still populated whenever the role's location itself is known. `env`
  still exits 0 in every case.

Covered by `test_env_json_reports_ahead_behind_for_a_git_config_root`,
`test_env_json_reports_null_drift_for_a_non_git_config_root`, and the
existing `_assert_env_report`/`test_env_with_no_deployment_reports_absences`
cases, which check the null-path and no-role-known shapes too.
