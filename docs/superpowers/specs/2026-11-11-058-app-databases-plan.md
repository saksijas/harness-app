# 058 App databases per worktree: implementation plan

**Goal:** a cheap Postgres database per build worktree, copied from a template built from the repo's own migrations and seed scripts (seeded test data); create, reset, drop and connection info as one small module 072 builds on.

**Spec:** `docs/superpowers/specs/2026-11-11-058-app-databases-design.md`. The plan lives beside it (plan files go under `docs/superpowers/specs/` for composed tasks).

**Requirement (not a defect):** roadmap 058. The task DB name already exists (`SB_DB_NAME`); nothing creates or drops the database.

## Task 1 (one task: the files are coupled through the migration and the lifecycle calls)

1. **E2E first**, `switchboard/tests/e2e/test_058_app_databases.py` on `M4RWorld`, with `FakePostgres` (a catalog at the `psql`/`pg_restore` subprocess boundary, enforcing: one name once, a template with connections cannot be copied, `IF EXISTS`, `IS_TEMPLATE` before a drop):
   - refresh runs the `app_db.seed` steps in a fresh checkout of the default branch → a ready current template, `IS_TEMPLATE`, no connections; uncommitted files and the daemon's `DATABASE_URL` never reach it; a failing step leaves nothing but its log;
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
3. `config.py`: `AppDbConfig` (`admin_url`, `bin_dir`, `create_on_start`, `seed`: argv steps), `RepoConfig.app_db`; refuse a password and a non-local host. Fenced `# 058 Task 1`.
4. `core/migrations.py`: migration 53, `app_db_templates` and `app_dbs`.
5. `core/app_db.py`: the interface of the spec, `PgClient` (argv-only subprocesses), the row brackets.
6. Lifecycle, fenced `# 058 Task 1`: `core/runs.py` (create after a manual task's or a build agent's new worktree; drop in `close_task`), `core/workspace_sweep.py` (closed tasks with a row).
7. `app_db_cli.py` + `cli.py` (`switchboard appdb ...`).
8. Docs: HOW-IT-WORKS short section, isolation cookbook pointer, roadmap 058 → built.

Tests: the new E2E and unit file, then `uv run sb-test touched`.

## Decisions

- **2026-11-11, operator (PR #218): seeded test data.** The template is built from the repo's own migrations and seed scripts, never a prod or staging dump; no real customer data reaches agents or 072's screenshots. Implemented as spec D9 and D12: `app_db.seed` in `repos.yaml` (operator config, argv steps), `switchboard appdb refresh <alias>` seeds by default, `--dump FILE` is an opt-in. No `jo_prod_copy_*` source existed in this repo's code; the staging-dump wording in the spec, plan, HOW-IT-WORKS, the roadmap, the cookbook and the module docstrings was replaced.
- **Where the seeds run** (made by the agent, undoable): a detached checkout of the default branch's commit in the state dir, not the operator's clone, so an uncommitted edit, an untracked `.env` (jo-loans' `dotenv -e .env.local`) or an agent's branch never decides the data. Precedent: `worktrees.add_detached` for plan, check and review workspaces. Cost: the steps must install what they need (`pnpm install` as a first step).
- **Seed environment** (review I1, 2026-11-11): an allowlist (`seed_env`): `PATH`, `HOME`, `LANG`, the `TMPDIR` family, and the template's `DATABASE_URL`, `SB_APP_DB_URL`, `SB_DB_NAME`, `PGCONNECT_TIMEOUT`. A first version used a denylist of URL-shaped names, which missed `PGUSER`/`PGPASSWORD`/`PGPORT` and names like `POSTGRES_PRISMA_URL`.
- **Seed base from GitHub** (review C1, 2026-11-11): the seeded commit is fetched with `gitops.fetch_target` (the `_pair_base` precedent), never read from `refs/heads/<default>`, which a sandboxed agent can move; seeding needs the repo's `github:` and the daemon's GitHub login.
- **Migration renumbered 48 → 50 → 53** at the merges of `main` (033, 075d and 077 took 47 to 49; 081 and 086 took 50 and 51; 087 takes 52; 2026-11-12, the controller); the template columns `dump_name`/`dump_sha256` became `source`/`source_name`/`source_ref`. The migration had never shipped, so it was edited, not added to.
- **`after_restore` follow-up dropped:** the seed steps are the migrations.

## Risks

`runs.py`, `workspace_sweep.py`, `config.py`, `cli.py` and `migrations.py` are shared files: each edit is a fenced block. Postgres work is blocking and runs in a thread. A failure at start or close never blocks the task (D10).

```switchboard-tasks
- id: 058
  title: App databases per worktree
  files: [switchboard/src/switchboard/core/app_db.py, switchboard/src/switchboard/app_db_cli.py, switchboard/src/switchboard/cli.py, switchboard/src/switchboard/config.py, switchboard/src/switchboard/core/migrations.py, switchboard/src/switchboard/core/runs.py, switchboard/src/switchboard/core/workspace_sweep.py, switchboard/tests/e2e/test_058_app_databases.py, switchboard/tests/test_058_app_db_pg.py, HOW-IT-WORKS.md, docs/superpowers/reference/isolation-cookbook.md, docs/superpowers/followups/README.md]
  depends: []
```
