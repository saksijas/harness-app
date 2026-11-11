# 058 App databases per worktree

**Date:** 2026-11-11. **Roadmap:** 058 (072 builds on it). **Operator:** build it, no approval round; the 2026-11-04 decisions and infra#1 were not available, so this spec makes them (see [Assumptions](#assumptions)). **Migration:** 48 (47 is reserved for 033).

## Problem

A builder that runs the app (jo-loans: Postgres, Prisma) needs a database with realistic data. Today each task gets a database *name* (`SB_DB_NAME`, roadmap 018), but nothing makes the database: the cookbook's recipes are a SQLite copy or a throwaway cluster inside one check command, and `createdb -T <template>` against the host Postgres is out of reach of a hook or a check (they run offline). So builders share one local database, or hydrate their own from staging by hand, which is slow and touches staging.

## The flow

```
staging dump file  --refresh-->  template DB  --create (TEMPLATE copy)-->  one DB per task
  (operator's)                    sbt_<alias>_<label>                       <SB_DB_NAME>
```

1. **A dump** (`pg_dump -Fc`, a directory dump, or a plain `.sql`) is made by the operator or their infra job. Switchboard never connects to staging or production.
2. **Refresh** restores it into a new **template DB** on the operator's local Postgres, marks it `IS_TEMPLATE true, ALLOW_CONNECTIONS false`, and makes it the repo's current template.
3. **Create** gives a task its own DB with `CREATE DATABASE "<SB_DB_NAME>" TEMPLATE "<template>"`: a file-level copy, seconds even for a large DB, no restore.
4. **Drop** happens when the task closes, and the workspace sweep retries it after a crash.

## Decisions

**D1. Config** (`repos.yaml`, per repo, operator only; `add_repo` never writes it):

```yaml
app_db:
  admin_url: postgresql://postgres@127.0.0.1:5432/postgres
  bin_dir: /opt/homebrew/opt/postgresql@17/bin   # optional; else PATH
  create_on_start: true                           # default true
```

`admin_url` is a `postgresql://` URL to a role that may `CREATE DATABASE`. It may not carry a password (config load refuses one): use `~/.pgpass`, `PGPASSFILE` or trust auth, as the rest of Switchboard keeps secrets out of `repos.yaml`. Its host must be a local address (`localhost`, `127.0.0.1`, `::1`, or a Unix socket directory); a remote host is refused, so a typo can never point Switchboard at a shared or staging server. Its query may carry only `host`, `port`, `user`, `sslmode`, `connect_timeout` and `application_name`: libpq's `hostaddr`, `dbname`, `service` and `options` (or any other key) would move the connection, so they are refused. The Postgres tools run without `PGHOST`, `PGHOSTADDR`, `PGDATABASE`, `PGSERVICE`, `PGSERVICEFILE` and `PGOPTIONS` from Core's environment.

**D2. Where it runs: in the daemon, outside the sandbox.** Hooks and checks run offline (M4S) and cannot reach a host Postgres (the isolation cookbook). Create, reset, drop and refresh are daemon or CLI operations that run the operator's `psql` and `pg_restore` as the daemon user, with argv lists (never a shell), `-X` (no `.psqlrc`), `ON_ERROR_STOP=1` and `PGCONNECT_TIMEOUT=10`. Identifiers are checked against `[a-z0-9_]` and quoted; no value from an agent reaches SQL.

**D3. Names.**
- The task DB is the task's `SB_DB_NAME` (`workspace_env.slug_for`: `sb_<alias>_<task id>`, at most 48 characters, inside Postgres's 63). The agent already has `SB_DB_NAME`, so the app's own `DATABASE_URL` can name it; the host and port are the operator's (`agent_notes`, `.env.test`).
- A template is `sbt_<alias>_<label>`, with the alias cut so the name fits 63. `label` is `[a-z0-9_]{1,24}`: given (a pinned baseline such as `v1_4_0`), or `s<YYYYMMDDHHMMSS>` (UTC) for a staging snapshot.
- A composed task's build agents each have their own task id, so each build worktree gets its own DB.

**D4. Durable state** (migration 48). Postgres alone cannot say which DB belongs to which task (the alias may be cut in a slug, and other DBs live on the server), so the linkage is stored:
- `app_db_templates(id, repo, label, db_name UNIQUE, pinned, current, state ∈ restoring|ready|dropping, dump_name, dump_sha256, created_at, updated_at)`, `UNIQUE(repo, label)`, at most one `current = 1` per repo (partial unique index).
- `app_dbs(task_id PK, repo, db_name UNIQUE, template_id → app_db_templates, state ∈ creating|ready|dropping, created_at, updated_at)`.

Every Postgres step is bracketed by rows: the row is written (`creating`, `restoring`, `dropping`) in one transaction that also checks what authorises it, then Postgres runs, then the row is settled. A crash leaves a row in a middle state, and the next call or the sweep redoes the step from the start (each step is idempotent: `DROP DATABASE IF EXISTS ... WITH (FORCE)` first).

**D5. Create** (`app_db.create(core, config, task_id, baseline=None)`).
- Refused, writing nothing: the repo has no `app_db`; the task is closed; the repo has no ready template (`switchboard appdb refresh <alias> --dump FILE`); the baseline label is unknown or not ready.
- An existing `ready` row on the same template is returned as is. On another template it is refused (`switchboard appdb reset <task> --baseline <label>`).
- A row left `creating` or `dropping` (a crash, or another create in flight) is refused: `switchboard appdb reset <task>` redoes the copy, `drop` removes it. So two creates never race on one DB.
- In one transaction: the task is re-read (still open), the template row must be `ready`, and the `app_dbs` row is written `creating`. Then `DROP DATABASE IF EXISTS` and `CREATE DATABASE ... TEMPLATE`. Then `ready`, with event `app_db.created`.
- A Postgres failure deletes the row (best-effort drop of a half-made DB first), records `app_db.failed {op, reason}` with a short reason class (never raw server text), and raises `AppDbError`.

**D6. Reset** (`reset(..., baseline=None)`): a fresh copy, of the current template or the named baseline. Refused when the task has no DB (`create` first) or is closed. The row moves `ready → creating` by compare-and-set with the new template id, then drop and create, then `ready` (`app_db.reset`). A failure leaves the row `creating`; the next reset redoes it. Reset takes a `creating` row too (crash recovery).

**D7. Drop** (`drop(core, config, task_id) -> bool`): the row moves to `dropping`, then `DROP DATABASE IF EXISTS ... WITH (FORCE)`, then the row is deleted (`app_db.dropped`). False when the task has no DB. A failure keeps the `dropping` row for the sweep and raises.

**D8. Connection info** (`info(core, config, task_id) -> AppDb | None`): `task_id, db_name, template_label, state, url`. `url` is `admin_url` with its database replaced by the task's, and any query `dbname` dropped; it has no password, by D1.

**D9. Refresh** (`refresh(core, config, alias, dump, *, label=None) -> Template`).
- Refused, writing nothing: no `app_db`; the dump is not a readable regular file; the label is taken or malformed.
- Row `restoring`, then `CREATE DATABASE`, restore (`pg_restore --no-owner --no-acl --exit-on-error -d`, or `psql -f` for `.sql`), `ALTER DATABASE ... IS_TEMPLATE true ALLOW_CONNECTIONS false`, then `ready` (`app_db.template_ready`). A failure drops the half-restored DB and deletes the row.
- A refresh with no label becomes the repo's `current` template; with a label it is a pinned baseline and never current (072 asks for it by name). `--current` makes a labelled one current too.
- After a new current template, older unpinned, non-current templates that no `app_dbs` row uses are dropped (`prune`); the "unused" check and the move to `dropping` are one transaction, so a create that took the template first keeps it. Running task DBs keep their copy: a refresh never touches a task DB; `reset` moves a task to the new data.

**D10. When it runs by itself.**
- **Start:** when a build worktree is first made (a manual code task's start, a composed build agent's start) and the repo's `app_db.create_on_start` is on and a ready template exists, Core calls `create`. A failure never blocks the run: it is the `app_db.failed` event, and the agent can still run without a DB.
- **Close:** `RunManager.close_task` calls `drop` after the `before_remove` hooks. A failure never keeps the task open.
- **Sweep:** `workspace_sweep` also takes closed tasks that still have an `app_dbs` row, drops them, and retries next time on a failure.

**D11. CLI** (`switchboard appdb`, opens Core like `switchboard spend`; the state dir's owner only):

```
switchboard appdb refresh <alias> --dump FILE [--label L] [--current]
switchboard appdb templates <alias> [--json]
switchboard appdb create <task> [--baseline L] [--json]
switchboard appdb reset <task> [--baseline L] [--json]
switchboard appdb drop <task>
switchboard appdb info <task> [--json]
switchboard appdb prune <alias> [--label L]
```

A refusal is exit 2 with one line naming the command that clears it; a Postgres failure is exit 1.

## The interface 072 uses

`switchboard/src/switchboard/core/app_db.py`:

```python
async create(core, config, task_id, *, baseline: str | None = None) -> AppDb
async reset(core, config, task_id, *, baseline: str | None = None) -> AppDb
async drop(core, config, task_id) -> bool
info(core, config, task_id) -> AppDb | None
async refresh(core, config, alias, dump: Path, *, label=None, current=None) -> Template
templates(core, alias) -> list[Template]
async prune(core, config, alias, *, label=None) -> list[str]   # dropped template names

AppDb(task_id, repo, db_name, template_label, state, url)
Template(repo, label, db_name, state, pinned, current, created_at, in_use)
AppDbRefused(Exception)   # nothing written; str() names the command that clears it
AppDbError(Exception)     # Postgres failed; .op, .reason: a short class, never server text
```

Await them on the daemon's event loop: SQLite stays on the loop, and each Postgres step runs in a worker thread (`asyncio.to_thread`). The CLI runs them under `asyncio.run`. The one subprocess boundary is `app_db._run(argv, timeout)`; tests replace it (`FakePostgres` in the E2E). For 072's E2E proof stage:
- **The PR branch on a fresh DB:** `reset(task)` (or `create` for a task with none) before the browser walk, so the walk never meets data a builder changed.
- **The baseline slot:** the operator keeps a pinned template per release (`appdb refresh <alias> --dump release.dump --label v1_4_0`); 072 runs `create(baseline_task, baseline="v1_4_0")` for the task of its baseline checkout.
- **Cleanup:** none needed: closing the task drops its DB, and the sweep catches a crash.

## Assumptions

Made in place of the missing 2026-11-04 decisions and infra#1:
1. **The dump is a file the operator provides.** Switchboard never connects to staging or production and holds no staging credentials; how the dump is taken (a job in infra, `pg_dump` by hand, an anonymised export) is outside 058.
2. **One local Postgres per machine,** reached with an admin role without a password in config (D1). A remote `admin_url` is refused. Docker or a per-task cluster are not used: a template copy on one server is the cheap path.
3. **PII:** the dump's contents are the operator's responsibility; 072 masks PII in screenshots. 058 never copies the DB anywhere else.
4. **Migrations are the app's job.** A template is the dump as restored; a builder runs the branch's migrations against its own DB. No `after_restore` command (a named follow-up if the operator wants one).
5. **A refresh never touches running task DBs.** `reset` moves a task to the new data.
6. **On by default when configured:** a repo with `app_db` gets a DB per build worktree at start; `create_on_start: false` makes it on demand only.
7. **No new agent environment variable.** The DB name is `SB_DB_NAME`, already in every agent's env and on every deploy allow list (`IDENTITY_NAMES`); adding a URL variable would change `deploy/` and the sudoers lists for no new information.
8. **Old templates are pruned only when unused.** A pinned baseline goes only when the operator names it (`switchboard appdb prune <alias> --label L`), and never while a task DB uses it.

## Not changed

Hooks, checks and the sandbox: still offline, still no Postgres. `SB_DB_NAME`'s value. The cookbook's SQLite and per-check cluster recipes (still the way for checks).

## Tests

- E2E `tests/e2e/test_058_app_databases.py` on `M4RWorld`, with a fake Postgres at the subprocess boundary (a catalog of databases that enforces Postgres's rules: a template with connections cannot be copied, a name exists once, `IF EXISTS`): refresh → current template; a manual task's start creates its DB from it; a second task gets its own; reset; close drops; a failing drop is swept at the next start; a refresh prunes the unused old template and keeps the one a task still uses; refusals write nothing; a baseline. Artifacts `tests/e2e/artifacts/058_app_databases*.e2e.json`.
- `tests/test_058_app_db_pg.py`: the real `psql`/`pg_restore` path against a throwaway cluster (`initdb` in a temp dir); skipped where Postgres cannot start (the macOS agent sandbox denies shared memory).
- Config: `admin_url` with a password, a remote host or a query key outside D1's list (`hostaddr`, `dbname`, `service`, `options`) is refused.

## Risks

- `CREATE DATABASE ... TEMPLATE` fails while anything is connected to the template; `ALLOW_CONNECTIONS false` keeps it so, and the error is an `AppDbError` (`template busy`).
- Disk: each task DB is a full copy. Prune and the close-time drop bound it to the open tasks plus pinned baselines.
- `DROP DATABASE ... WITH (FORCE)` needs Postgres 13 or newer; older servers fail drop with `AppDbError` (`server too old`).
