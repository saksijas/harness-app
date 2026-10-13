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

## Rules for every recipe

- **Idempotent.** The sweep can run `before_remove` again after a crash, and `after_create` may be retried. Use `--if-exists`, `|| true` on teardown and "create only if missing" on setup.
- **Hooks cannot keep a server running.** Core kills the hook's and the check's process group when the command ends. Start servers from the agent's own commands or inside the check command, on `$SB_PORT_BASE`.
- **Hooks are argv, not shell strings.** Use `["sh", "-c", "..."]` when you need `$SB_DB_NAME`.
- **No hard-coded ports.** Doctor warns on `localhost:5432`, `--port 8080` and `-p 80:80`.
- **Secrets stay out.** `workspace.copy` takes non-secret files such as `.env.test`; doctor warns on `.env`, keys and anything named `secret` or `credential`.
- **Pair setup with teardown.** An `after_create` without a `before_remove` is a doctor WARN.

## SQLite: a copy per delivery

```yaml
hooks:
  - name: db-up
    phase: after_create
    run: ["sh", "-c", "cp -n db/template.sqlite \"db/$SB_DB_NAME.sqlite\""]
  - name: db-down
    phase: before_remove
    run: ["sh", "-c", "rm -f \"db/$SB_DB_NAME.sqlite\""]
```

Point the app at `db/$SB_DB_NAME.sqlite`.

## Postgres: a database from a template

```yaml
hooks:
  - name: pg-up
    phase: after_create
    run: ["sh", "-c", "dropdb --if-exists \"$SB_DB_NAME\" && createdb -T app_template \"$SB_DB_NAME\""]
  - name: pg-down
    phase: before_remove
    fatal: false
    run: ["sh", "-c", "dropdb --if-exists \"$SB_DB_NAME\""]
```

The server must be reachable from the hook (hooks run offline: a local socket or loopback works).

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

Publish ports as `${SB_PORT_BASE}:80` in the compose file, never fixed numbers.

## Ports: a block of ten

Use `$SB_PORT_BASE` for the first service, `$((SB_PORT_BASE + 1))` for the next, up to `+9`:

```yaml
validation:
  commands:
    - name: e2e
      run: ["sh", "-c", "PORT=$SB_PORT_BASE npm run e2e"]
```

## When a resource can't be split

Set `concurrency: serial` on the repo in `repos.yaml`. A second delivery is admitted, then held at its first agent step ("repo <alias> is serial; delivery <title> is open") and starts by itself when the first closes.

## Doctor

`switchboard doctor` prints WARN lines `isolation copy|port|teardown <alias>` for a secret in the copy list, a hard-coded port in a hook or check, and an `after_create` hook without a `before_remove`.
