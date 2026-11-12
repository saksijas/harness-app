# 058 App databases per worktree

**Date:** 2026-11-11. **Roadmap:** 058 (072 builds on it). **Operator:** build it, no approval round; the 2026-11-04 decisions and infra#1 were not available, so this spec makes them (see [Assumptions](#assumptions)). **Data source, decided by the operator on 2026-11-11 (PR #218): seeded test data.** The template is built from the repo's own migrations and seed scripts, never from a prod or staging dump, so no real customer data reaches agents or 072's screenshots (D9, D12). **Migration:** 53 (47 to 49 went to 033, 075d and 077; 50 and 51 to 081 and 086; 52 is 087's).

## Problem

A builder that runs the app (jo-loans: Postgres, Prisma) needs a database with realistic data. Today each task gets a database *name* (`SB_DB_NAME`, roadmap 018), but nothing makes the database: the cookbook's recipes are a SQLite copy or a throwaway cluster inside one check command, and `createdb -T <template>` against the host Postgres is out of reach of a hook or a check (they run offline). So builders share one local database, or build their own by hand.

## The flow

```
the repo's migrations + seeds  --refresh-->  template DB  --create (TEMPLATE copy)-->  one DB per task
  (app_db.seed, default branch)               sbt_<alias>_<label>                       <SB_DB_NAME>
```

1. **The seed steps** are the repo's own migrate and seed commands, listed in `repos.yaml` (`app_db.seed`). The data is the repo's test fixtures. Switchboard never connects to staging or production, and no prod or staging copy is a source.
2. **Refresh** creates an empty **template DB** on the operator's local Postgres, runs the seed steps against it in a fresh checkout of the default branch, marks it `IS_TEMPLATE true, ALLOW_CONNECTIONS false`, and makes it the repo's current template. (`--dump FILE` restores a file instead: an opt-in, not the default.)
3. **Create** gives a task its own DB with `CREATE DATABASE "<SB_DB_NAME>" TEMPLATE "<template>"`: a file-level copy, seconds even for a large DB, no restore.
4. **Drop** happens when the task closes, and the workspace sweep retries it after a crash.

## Decisions

**D1. Config** (`repos.yaml`, per repo, operator only; `add_repo` never writes it):

```yaml
app_db:
  admin_url: postgresql://postgres@127.0.0.1:5432/postgres
  bin_dir: /opt/homebrew/opt/postgresql@17/bin   # optional; else PATH
  create_on_start: true                           # default true
  seed:                                           # the repo's migrations and seeds, in order
    - run: [pnpm, --filter, "@jo/database", db:migrate:deploy]
    - run: [pnpm, --filter, "@jo/database-scripts", db:seed]
      cwd: .                                      # optional, inside the checkout
      timeout_seconds: 3600                       # optional, default 1800
```

`seed` is at most 10 steps; each `run` is an argv list (never a shell string, the `hooks:` rule), `cwd` a relative path inside the checkout.

`admin_url` is a `postgresql://` URL to a role that may `CREATE DATABASE`. It may not carry a password (config load refuses one): use `~/.pgpass`, `PGPASSFILE` or trust auth, as the rest of Switchboard keeps secrets out of `repos.yaml`. Its host must be a local address (`localhost`, `127.0.0.1`, `::1`, or a Unix socket directory); a remote host is refused, so a typo can never point Switchboard at a shared or staging server. Its query may carry only `host`, `port`, `user`, `sslmode`, `connect_timeout` and `application_name`: libpq's `hostaddr`, `dbname`, `service` and `options` (or any other key) would move the connection, so they are refused. The Postgres tools run without `PGHOST`, `PGHOSTADDR`, `PGDATABASE`, `PGSERVICE`, `PGSERVICEFILE` and `PGOPTIONS` from Core's environment.

**D2. Where it runs: in the daemon, outside the sandbox.** Hooks and checks run offline (M4S) and cannot reach a host Postgres (the isolation cookbook). Create, reset, drop and refresh are daemon or CLI operations that run the operator's `psql` and `pg_restore` as the daemon user, with argv lists (never a shell), `-X` (no `.psqlrc`), `ON_ERROR_STOP=1` and `PGCONNECT_TIMEOUT=10`. Identifiers are checked against `[a-z0-9_]` and quoted; no value from an agent reaches SQL.

**D3. Names.**
- The task DB is the task's `SB_DB_NAME` (`workspace_env.slug_for`: `sb_<alias>_<task id>`, at most 48 characters, inside Postgres's 63). The agent already has `SB_DB_NAME`, so the app's own `DATABASE_URL` can name it; the host and port are the operator's (`agent_notes`, `.env.test`).
- A template is `sbt_<alias>_<label>`, with the alias cut so the name fits 63. `label` is `[a-z0-9_]{1,24}`: given (a pinned baseline such as `v1_4_0`), or `s<YYYYMMDDHHMMSS>` (UTC) for a snapshot of the current seeds.
- A composed task's build agents each have their own task id, so each build worktree gets its own DB.

**D4. Durable state** (migration 53). Postgres alone cannot say which DB belongs to which task (the alias may be cut in a slug, and other DBs live on the server), so the linkage is stored:
- `app_db_templates(id, repo, label, db_name UNIQUE, pinned, current, state ∈ restoring|ready|dropping, source ∈ seed|dump, source_name (the default branch, or the dump's file name), source_ref (the seeded commit, or the dump's sha256), created_at, updated_at)`, `UNIQUE(repo, label)`, at most one `current = 1` per repo (partial unique index).
- `app_dbs(task_id PK, repo, db_name UNIQUE, template_id → app_db_templates, state ∈ creating|ready|dropping, created_at, updated_at)`.

Every Postgres step is bracketed by rows: the row is written (`creating`, `restoring`, `dropping`) in one transaction that also checks what authorises it, then Postgres runs, then the row is settled. A crash leaves a row in a middle state, and the next call or the sweep redoes the step from the start (each step is idempotent: `DROP DATABASE IF EXISTS ... WITH (FORCE)` first).

**D5. Create** (`app_db.create(core, config, task_id, baseline=None)`).
- Refused, writing nothing: the repo has no `app_db`; the task is closed; the repo has no ready template (`switchboard appdb refresh <alias>`); the baseline label is unknown or not ready.
- An existing `ready` row on the same template is returned as is. On another template it is refused (`switchboard appdb reset <task> --baseline <label>`).
- A row left `creating` or `dropping` (a crash, or another create in flight) is refused: `switchboard appdb reset <task>` redoes the copy, `drop` removes it. So two creates never race on one DB.
- In one transaction: the task is re-read (still open), the template row must be `ready`, and the `app_dbs` row is written `creating`. Then `DROP DATABASE IF EXISTS` and `CREATE DATABASE ... TEMPLATE`. Then `ready`, with event `app_db.created`.
- A Postgres failure deletes the row (best-effort drop of a half-made DB first), records `app_db.failed {op, reason}` with a short reason class (never raw server text), and raises `AppDbError`.

**D6. Reset** (`reset(..., baseline=None)`): a fresh copy, of the current template or the named baseline. Refused when the task has no DB (`create` first) or is closed. The row moves `ready → creating` by compare-and-set with the new template id, then drop and create, then `ready` (`app_db.reset`). A failure leaves the row `creating`; the next reset redoes it. Reset takes a `creating` row too (crash recovery).

**D7. Drop** (`drop(core, config, task_id) -> bool`): the row moves to `dropping`, then `DROP DATABASE IF EXISTS ... WITH (FORCE)`, then the row is deleted (`app_db.dropped`). False when the task has no DB. A failure keeps the `dropping` row for the sweep and raises.

**D8. Connection info** (`info(core, config, task_id) -> AppDb | None`): `task_id, db_name, template_label, state, url`. `url` is `admin_url` with its database replaced by the task's, and any query `dbname` dropped; it has no password, by D1.

**D9. Refresh** (`refresh(core, config, alias, dump=None, *, label=None, current=None) -> Template`).
- Refused, writing nothing: no `app_db`; no `dump` and no `app_db.seed` (the refusal names both); the repo has no `github:` or the daemon no GitHub login, or the fetch of the default branch fails; the repo's git config guard refuses; a `dump` that is not a readable regular file or a directory dump; the label is taken or malformed.
- **Seeded (the default).** Core reads the default branch's commit from GitHub with `gitops.fetch_target` (ls-remote, then that exact commit fetched into Core's own `refs/switchboard/target/<default>`, as `runs._pair_base` does), never from a local ref: a sandboxed agent can move the clone's `refs/heads/<default>`, and the seed steps run unsandboxed (review C1). It checks that commit out detached at `<state>/app_db/<template>.checkout` (`worktrees.add_detached`, after `guard_git_config`; a path left there is removed first, never reused). So the data comes from committed migrations and seeds only: not from an uncommitted edit, an untracked `.env` or an agent's branch. Row `restoring` (`source = 'seed'`, `source_ref` = that commit), then `CREATE DATABASE`, then each seed step in order, as the daemon user, outside the sandbox (it must reach the local Postgres), in `<checkout>/<cwd>`, with an allowlisted environment (`app_db.seed_env`, review I1): only `PATH`, `HOME`, `LANG`, `TMPDIR`, `TMP` and `TEMP` of the daemon's, plus `DATABASE_URL` and `SB_APP_DB_URL` set to the template's URL (no password, D1), `SB_DB_NAME` to its name and `PGCONNECT_TIMEOUT`. No other database URL, `PG*` login or credential of the daemon's environment reaches a step, so a step can only write the template. Each step's output goes to `<state>/app_db/<template>.seed.log` (0600); the reason class is `seed step N: exit C` (or `timed out`, `command not found`), never the output. Then `ALTER DATABASE ... IS_TEMPLATE true ALLOW_CONNECTIONS false`, then `ready` (`app_db.template_ready`, with `source` and `source_ref`). The checkout is removed whatever happened.
- **From a dump (opt-in).** `--dump FILE` (`pg_dump -Fc`, a directory dump, or `.sql`): row `restoring` (`source = 'dump'`, the file's sha256), `CREATE DATABASE`, restore (`pg_restore --no-owner --no-acl --exit-on-error -d`, or `psql -f` for `.sql`), seal, `ready`. Only for a synthetic or anonymised file: the operator's decision rules out a prod or staging copy.
- A failure drops the half-built DB and deletes the row (`app_db.failed {op: refresh, reason}`); the CLI prints the seed log's path.
- A refresh with no label becomes the repo's `current` template; with a label it is a pinned baseline and never current (072 asks for it by name). `--current` makes a labelled one current too.
- After a new current template, older unpinned, non-current templates that no `app_dbs` row uses are dropped (`prune`); the "unused" check and the move to `dropping` are one transaction, so a create that took the template first keeps it. Running task DBs keep their copy: a refresh never touches a task DB; `reset` moves a task to the new data.

**D10. When it runs by itself.**
- **Start:** when a build worktree is first made (a manual code task's start, a composed build agent's start) and the repo's `app_db.create_on_start` is on and a ready template exists, Core calls `create`. A failure never blocks the run: it is the `app_db.failed` event, and the agent can still run without a DB.
- **Close:** `RunManager.close_task` calls `drop` after the `before_remove` hooks. A failure never keeps the task open.
- **Sweep:** `workspace_sweep` also takes closed tasks that still have an `app_dbs` row, drops them, and retries next time on a failure.

**D11. CLI** (`switchboard appdb`, opens Core like `switchboard spend`; the state dir's owner only):

```
switchboard appdb refresh <alias> [--dump FILE] [--label L] [--current]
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
async create(core, config, task_id, *, baseline: str | None = None, seeded_only: bool = False) -> AppDb
async reset(core, config, task_id, *, baseline: str | None = None) -> AppDb
async drop(core, config, task_id) -> bool
info(core, config, task_id) -> AppDb | None
async refresh(core, config, alias, dump: Path | None = None, *, label=None, current=None) -> Template
templates(core, alias) -> list[Template]
async prune(core, config, alias, *, label=None) -> list[str]   # dropped template names

AppDb(task_id, repo, db_name, template_label, state, url)
Template(repo, label, db_name, state, pinned, current, created_at, in_use, source, source_ref)
AppDbRefused(Exception)   # nothing written; str() names the command that clears it
AppDbError(Exception)     # Postgres failed; .op, .reason: a short class, never server text
```

Await them on the daemon's event loop: SQLite stays on the loop, and each Postgres step runs in a worker thread (`asyncio.to_thread`). The CLI runs them under `asyncio.run`. The one subprocess boundary is `app_db._run(argv, timeout)`; tests replace it (`FakePostgres` in the E2E). For 072's E2E proof stage:
- **The PR branch on a fresh DB:** `reset(task)` (or `create` for a task with none) before the browser walk, so the walk never meets data a builder changed.
- **The baseline slot:** the operator keeps a pinned template per release, seeded while the default branch is at that release (`appdb refresh <alias> --label v1_4_0`); 072 runs `create(baseline_task, baseline="v1_4_0")` for the task of its baseline checkout.
- **Seeded only:** 072 passes `seeded_only=True`: a template restored with `--dump` is refused (`AppDbRefused`, naming `appdb refresh`), so a screenshot can only ever show seed fixtures.
- **Cleanup:** none needed: closing the task drops its DB, and the sweep catches a crash.

## D12. The data source (operator decision, 2026-11-11)

**Decision:** seeded test data. The template is built from the repo's own migrations and seed scripts (D9), not from a prod or staging dump. No real customer data may reach agents or 072's screenshots.
- `switchboard appdb refresh <alias>` builds `sbt_<alias>_<label>` by running the repo's migrations and seeds; the repo's `repos.yaml` entry supplies the commands (`app_db.seed`), operator config only (an agent, a repo file or the API cannot set them, the `hooks:` rule).
- `--dump FILE` stays as an option, never the default.
- No `jo_prod_copy_*` database (or any prod or staging copy) is a source anywhere in Switchboard.

## Assumptions

Made in place of the missing 2026-11-04 decisions and infra#1:
1. **Seeded, not dumped** (no longer an assumption: the operator decided it on 2026-11-11, D12). Switchboard never connects to staging or production and holds no staging credentials; the template's data is what the repo's own seed scripts write.
2. **One local Postgres per machine,** reached with an admin role without a password in config (D1). A remote `admin_url` is refused. Docker or a per-task cluster are not used: a template copy on one server is the cheap path.
3. **PII:** none by construction: a template holds the repo's seed fixtures (D12). 072 still masks PII-shaped text in screenshots as a second line. 058 never copies the DB anywhere else.
4. **The template is at the default branch's schema.** A builder whose branch adds migrations runs them against its own copy (the app's own migrate command); the template is rebuilt by the next refresh.
5. **A refresh never touches running task DBs.** `reset` moves a task to the new data.
6. **On by default when configured:** a repo with `app_db` gets a DB per build worktree at start; `create_on_start: false` makes it on demand only.
7. **No new agent environment variable.** The DB name is `SB_DB_NAME`, already in every agent's env and on every deploy allow list (`IDENTITY_NAMES`); adding a URL variable would change `deploy/` and the sudoers lists for no new information.
8. **Old templates are pruned only when unused.** A pinned baseline goes only when the operator names it (`switchboard appdb prune <alias> --label L`), and never while a task DB uses it.

## Not changed

Hooks, checks and the sandbox: still offline, still no Postgres. `SB_DB_NAME`'s value. The cookbook's SQLite and per-check cluster recipes (still the way for checks).

## Tests

- E2E `tests/e2e/test_058_app_databases.py` on `M4RWorld`, with a fake Postgres at the subprocess boundary (a catalog of databases that enforces Postgres's rules: a template with connections cannot be copied, a name exists once, `IF EXISTS`): refresh seeds the current template from the default branch's commit (an uncommitted seed edit, an untracked `.env` and the daemon's `DATABASE_URL` never reach it); a failing seed step leaves no template, no row and no checkout, its output only in the 0600 log; a refresh with neither `seed` nor `--dump` is refused; a manual task's start creates its DB from it; a second task gets its own; reset; close drops; a failing drop is swept at the next start; a refresh prunes the unused old template and keeps the one a task still uses; refusals write nothing; a baseline. Artifacts `tests/e2e/artifacts/058_app_databases*.e2e.json`.
- `tests/test_058_app_db_pg.py`: the real `psql`/`pg_restore` path and real seed steps (`psql -f` through `$DATABASE_URL`) against a throwaway cluster (`initdb` in a temp dir); skipped where Postgres cannot start (the macOS agent sandbox denies shared memory).
- Config: `admin_url` with a password, a remote host or a query key outside D1's list (`hostaddr`, `dbname`, `service`, `options`) is refused.

## Risks

- `CREATE DATABASE ... TEMPLATE` fails while anything is connected to the template; `ALLOW_CONNECTIONS false` keeps it so, and the error is an `AppDbError` (`template busy`).
- Disk: each task DB is a full copy. Prune and the close-time drop bound it to the open tasks plus pinned baselines.
- `DROP DATABASE ... WITH (FORCE)` needs Postgres 13 or newer; older servers fail drop with `AppDbError` (`server too old`).
