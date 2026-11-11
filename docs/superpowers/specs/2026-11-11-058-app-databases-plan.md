# 058 App databases per worktree: implementation plan

**Goal:** a cheap Postgres database per build worktree, copied from a template restored from a staging dump; create, reset, drop and connection info as one small module 072 builds on.

**Spec:** `docs/superpowers/specs/2026-11-11-058-app-databases-design.md`. The plan lives beside it (plan files go under `docs/superpowers/specs/` for composed tasks).

**Requirement (not a defect):** roadmap 058. The task DB name already exists (`SB_DB_NAME`); nothing creates or drops the database.

## Task 1 (one task: the files are coupled through the migration and the lifecycle calls)

1. **E2E first**, `switchboard/tests/e2e/test_058_app_databases.py` on `M4RWorld`, with `FakePostgres` (a catalog at the `psql`/`pg_restore` subprocess boundary, enforcing: one name once, a template with connections cannot be copied, `IF EXISTS`, `IS_TEMPLATE` before a drop):
   - refresh → a ready current template, `IS_TEMPLATE`, no connections;
   - two manual tasks start → two DBs named by their `SB_DB_NAME`, copied from the template;
   - `info` gives the URL with no password; `reset` makes a fresh copy;
   - close drops the DB and the row; a failing drop at close is swept at the next start, once;
   - a second refresh becomes current and prunes the old template only when no task uses it;
   - a baseline label: `create --baseline`, never current, never auto-pruned;
   - refusals (no template, closed task, unknown baseline, a taken label) write nothing;
   - a Postgres failure in create deletes the row and records `app_db.failed` with a reason class;
   - the CLI's `appdb templates` and `appdb info`.
   - Artifact `switchboard/tests/e2e/artifacts/058_app_databases.e2e.json`.
2. `switchboard/tests/test_058_app_db_pg.py`: the real tools on a throwaway `initdb` cluster; skip when it cannot start.
3. `config.py`: `AppDbConfig` (`admin_url`, `bin_dir`, `create_on_start`), `RepoConfig.app_db`; refuse a password and a non-local host. Fenced `# 058 Task 1`.
4. `core/migrations.py`: migration 45, `app_db_templates` and `app_dbs`.
5. `core/app_db.py`: the interface of the spec, `PgClient` (argv-only subprocesses), the row brackets.
6. Lifecycle, fenced `# 058 Task 1`: `core/runs.py` (create after a manual task's or a build agent's new worktree; drop in `close_task`), `core/workspace_sweep.py` (closed tasks with a row).
7. `app_db_cli.py` + `cli.py` (`switchboard appdb ...`).
8. Docs: HOW-IT-WORKS short section, isolation cookbook pointer, roadmap 058 → built.

Tests: the new E2E and unit file, then `uv run sb-test touched`.

## Risks

`runs.py`, `workspace_sweep.py`, `config.py`, `cli.py` and `migrations.py` are shared files: each edit is a fenced block. Postgres work is blocking and runs in a thread. A failure at start or close never blocks the task (D10).

```switchboard-tasks
- id: 058
  title: App databases per worktree
  files: [switchboard/src/switchboard/core/app_db.py, switchboard/src/switchboard/app_db_cli.py, switchboard/src/switchboard/cli.py, switchboard/src/switchboard/config.py, switchboard/src/switchboard/core/migrations.py, switchboard/src/switchboard/core/runs.py, switchboard/src/switchboard/core/workspace_sweep.py, switchboard/tests/e2e/test_058_app_databases.py, switchboard/tests/test_058_app_db_pg.py, HOW-IT-WORKS.md, docs/superpowers/reference/isolation-cookbook.md, docs/superpowers/followups/README.md]
  depends: []
```
