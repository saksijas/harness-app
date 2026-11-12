# Isolation cookbook

Worktrees isolate files only. Two deliveries on one repo can still collide on a port, a database or a compose stack. Core gives every workspace hook, check and agent these variables, and each delivery gets its own values:

| Variable | Meaning |
| --- | --- |
| `SB_RUN_SLUG` | Short name safe for databases (`[a-z0-9_]`, at most 48 characters) |
| `SB_WORKTREE` | The delivery's worktree (for checks: the check checkout) |
| `SB_REPO_ROOT` | The repo's root |
| `SB_DB_NAME` | A database name unique to the delivery |
| `COMPOSE_PROJECT_NAME` | `sb-<slug>`, for `docker compose` |
| `SB_PORT_BASE` | First port of a leased block of 10 (`SB_PORT_BASE` to `SB_PORT_BASE+9`) |

The port block is leased per task from `port_range` (default 20000-29999) and freed when the task closes. When the range is full the delivery waits ("waiting for a free port block"). Core removes leftovers at startup and every 10 minutes.

Evals lease from their own `eval_port_range` (default 30000-30999), because an eval instance has its own database and cannot see the live daemon's leases. The two ranges must never overlap: config loading refuses an overlap, so if you move `port_range`, move `eval_port_range` clear of it.

## Rules for every recipe

- **Idempotent.** The sweep can run `before_remove` again after a crash, and `after_create` may be retried. Use `--if-exists`, `|| true` on teardown and "create only if missing" on setup.
- **Hooks cannot keep a server running.** Core kills the hook's and the check's process group when the command ends. Start servers from the agent's own commands or inside the check command, on `$SB_PORT_BASE`.
- **Hooks are argv, not shell strings.** Use `["sh", "-c", "..."]` when you need `$SB_DB_NAME`.
- **No hard-coded ports.** Doctor warns on `localhost:5432`, `--port 8080` and `-p 80:80`.
- **Secrets stay out.** `workspace.copy` takes non-secret files such as `.env.test`; doctor warns on `.env`, keys and anything named `secret` or `credential`.
- **Pair setup with teardown.** An `after_create` without a `before_remove` is a doctor WARN.

## Where a database can and can't be reached

Hooks and validation commands run offline under M4S, and nothing the operator sets opens the network (`network: true` is refused). On the Linux server they run under bubblewrap with `--unshare-net`, so 127.0.0.1 is their own empty loopback; `/run`, `/var/run` and the other daemon socket directories are masked and `/tmp` is private, so a host database's Unix socket is not there either. The macOS laptop sandbox denies the network too (`(deny network*)`), and under that rule even binding a Unix socket fails (`Operation not permitted`), so no database server can run inside a hook or check there. So **a database server on the host or on another machine is not reachable from a hook or a check.** Use a file database, or (Linux only) start a server inside the command. On the macOS laptop runner SQLite is the only option.

## Postgres on the host: let Core make the database (058)

A host Postgres is out of reach of hooks and checks, but not of Core. Give the repo an `app_db` in `repos.yaml` and Core makes `$SB_DB_NAME` on it per build worktree, copied from a template it builds from the repo's own migrations and seed scripts (seeded test data, never a prod or staging copy), and drops it when the task closes:

```yaml
app_db:
  admin_url: postgresql://postgres@127.0.0.1:5432/postgres   # no password: ~/.pgpass
  seed:                     # argv lists, run in a fresh checkout of default_branch
    - run: [pnpm, --filter, "@jo/database", db:migrate:deploy]
    - run: [pnpm, --filter, "@jo/database-scripts", db:seed]
```

Then `switchboard appdb refresh <alias>` once (and again after the seeds change); each step sees `DATABASE_URL` naming the template, never a URL from the daemon's environment. `--dump FILE` restores a file instead, an opt-in for a synthetic or anonymised dump. The agent's app points at `postgresql://<host>:<port>/$SB_DB_NAME`; say the host in the repo's `agent_notes` or `.env.test`. Checks still cannot reach it: use the recipes below for them.

## SQLite: a copy per delivery

```yaml
hooks:
  - name: db-up
    phase: after_create
    run: ["sh", "-c", "rm -f \"db/$SB_DB_NAME.sqlite\" && cp db/template.sqlite \"db/$SB_DB_NAME.sqlite\""]
  - name: db-down
    phase: before_remove
    fatal: false
    run: ["sh", "-c", "rm -f \"db/$SB_DB_NAME.sqlite\""]
```

Point the app at `db/$SB_DB_NAME.sqlite`. The `rm -f` first makes a retry after a crash start clean.

## Postgres: a throwaway cluster inside the check command (Linux only)

Not available on the macOS laptop runner (see above); use the SQLite recipe there. Start the server, run the tests and stop it in the same command, with the data directory and socket in a short private directory and the port from the lease. The process group is killed when the command ends, so stop it yourself first.

```yaml
validation:
  commands:
    - name: e2e
      run:
        - sh
        - -c
        - |
          set -e
          D=$(mktemp -d /tmp/sbpg.XXXXXX)
          trap 'pg_ctl -D "$D" -m immediate stop >/dev/null 2>&1 || true; rm -rf "$D"' EXIT
          initdb -D "$D" -A trust >/dev/null
          pg_ctl -D "$D" -w -o "-p $SB_PORT_BASE -k \"$D\" -c listen_addresses=''" start
          createdb -h "$D" -p "$SB_PORT_BASE" "$SB_DB_NAME"
          PGHOST="$D" PGPORT="$SB_PORT_BASE" PGDATABASE="$SB_DB_NAME" npm run e2e
```

Postgres must be installed where the check runs. The directory is made under `/tmp` (private to the command on Linux) because a Unix socket path over 103 bytes is rejected, and `$TMPDIR` inside the checkout is longer. `createdb -T <template>` against a **host** Postgres does not work under M4S, for the reasons above; a template is only useful inside the cluster you started yourself.

## Docker compose: a project per delivery

Needs Docker access; not available inside offline validation (M4S). Use it from hooks only where the Docker socket is acceptable to you.

```yaml
hooks:
  - name: stack-up
    phase: after_create
    run: ["sh", "-c", "docker compose -p \"$COMPOSE_PROJECT_NAME\" up -d --wait"]
  - name: stack-down
    phase: before_remove
    fatal: false
    run: ["sh", "-c", "docker compose -p \"$COMPOSE_PROJECT_NAME\" down -v || true"]
```

Containers outlive the hook because the Docker daemon owns them, not the hook's process group, so the `before_remove` teardown is the only thing that stops them. Publish ports as `${SB_PORT_BASE}:80` in the compose file, never fixed numbers.

## Ports: a block of ten

Use `$SB_PORT_BASE` for the first service, `$((SB_PORT_BASE + 1))` for the next, up to `+9`:

```yaml
validation:
  commands:
    - name: e2e
      run: ["sh", "-c", "PORT=\"$SB_PORT_BASE\" npm run e2e"]
```

## When a resource can't be split

Set `concurrency: serial` on the repo in `repos.yaml`. A second delivery is admitted, then held at its first agent step ("repo <alias> is serial; delivery <title> is open") and starts by itself when the first closes.

## Doctor

`switchboard doctor` prints WARN lines `isolation copy|port|teardown <alias>` for a secret in the copy list, a hard-coded port in a hook or check, and an `after_create` hook without a `before_remove`.
