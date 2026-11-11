"""058: app databases per build worktree (spec 2026-11-11-058-app-databases).

A template DB on the local Postgres is built from the repo's own migrations
and seed scripts (`refresh`: `app_db.seed`, run in a fresh checkout of the
default branch), or restored from a dump file the operator passes; never a
copy of production or staging data. Each build worktree gets
`CREATE DATABASE "<SB_DB_NAME>" TEMPLATE "<template>"` (`create`), a fresh
copy on `reset`, and `drop` when the task closes (`on_close`) or the
workspace sweep finds it closed.

Runs in the daemon or the CLI, outside the sandbox: hooks and checks are
offline and cannot reach a host Postgres. Postgres is the operator's `psql`
and `pg_restore`, argv only (never a shell), every identifier checked against
[a-z0-9_] and quoted. SQLite stays on the caller's thread (the event loop);
each Postgres step runs in a worker thread.

Every Postgres step is bracketed by rows (D4): a row is written in its middle
state (`creating`, `restoring`, `dropping`) in one transaction that checks
what authorises it, then Postgres runs, then the row is settled. A crash
leaves the middle state; the next `reset`, `drop` or sweep redoes the step
from its start (each starts with `DROP DATABASE IF EXISTS`).

Errors shown to anyone are a short reason class (`reason_of`), never the
server's text.
"""

import asyncio
import hashlib
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

from switchboard.config import AppDbConfig, AppDbSeedStep, Config, RepoConfig
from switchboard.core.service import Core, NotFound
from switchboard.core.workspace_env import slug_for

log = logging.getLogger(__name__)

PG_NAME_MAX = 63
LABEL_RE = re.compile(r"[a-z0-9_]{1,24}")
_IDENT = re.compile(r"[a-z0-9_]{1,63}")
SQL_TIMEOUT = 600.0
RESTORE_TIMEOUT = 3 * 3600.0
CLOSED = ("done", "cancelled")


class AppDbRefused(Exception):
    """Nothing was written; the text names the command that clears it."""


class AppDbError(Exception):
    """Postgres failed; the text is a short reason class (`reason_of`)."""

    def __init__(self, op: str, reason: str) -> None:
        super().__init__(f"{op} failed: {reason}")
        self.op = op
        self.reason = reason
        self.log_path: Path | None = None  # a refresh's seed output


@dataclass(frozen=True)
class AppDb:
    task_id: str
    repo: str
    db_name: str
    template_label: str
    state: str
    url: str


@dataclass(frozen=True)
class Template:
    repo: str
    label: str
    db_name: str
    state: str
    pinned: bool
    current: bool
    created_at: str
    in_use: int
    source: str = "seed"  # seed | dump
    source_ref: str = ""  # the seeded commit, or the dump's sha256


# --- Postgres -------------------------------------------------------------------


_PG_REDIRECT_ENV = frozenset(
    {"PGHOST", "PGHOSTADDR", "PGDATABASE", "PGSERVICE", "PGSERVICEFILE", "PGOPTIONS"}
)


# A seed step's environment is an allowlist (review I1): the few variables a
# toolchain needs to start, plus the template's own DB variables that Core
# sets. Nothing else of the daemon's environment reaches it, so no database
# URL, PG* login or credential it happens to carry (a prod copy's) can.
SEED_ENV_PASS = frozenset({"PATH", "HOME", "LANG", "TMPDIR", "TMP", "TEMP"})


def seed_env(db_vars: dict[str, str]) -> dict[str, str]:
    """The whole environment of a seed step: SEED_ENV_PASS from the daemon's,
    then `db_vars` (DATABASE_URL, SB_APP_DB_URL, SB_DB_NAME), then
    PGCONNECT_TIMEOUT."""
    env = {k: v for k, v in os.environ.items() if k in SEED_ENV_PASS}
    env.update(db_vars)
    env["PGCONNECT_TIMEOUT"] = "10"
    return env


def _run(
    argv: list[str],
    timeout: float,
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """The one subprocess boundary (tests replace it): (exit, stdout, stderr).
    `cwd` and `env` (the whole environment, `seed_env`) are a seed step's;
    without `env`, a Postgres tool gets the daemon's minus the PG redirects."""
    if env is None:
        # admin_url alone names the server and database: no PG* default moves it.
        env = {k: v for k, v in os.environ.items() if k not in _PG_REDIRECT_ENV}
        env["PGCONNECT_TIMEOUT"] = "10"
    proc = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        cwd=cwd,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


_REASONS = (
    ("is being accessed by other users", "template busy"),
    ("already exists", "already exists"),
    ("cannot drop a template database", "is a template"),
    ("does not exist", "missing"),
    ("could not connect", "server unreachable"),
    ("connection to server", "server unreachable"),
    ("connection refused", "server unreachable"),
    ("timeout expired", "server unreachable"),
    ("authentication failed", "permission denied"),
    ("permission denied", "permission denied"),
    ("must be owner", "permission denied"),
    ('syntax error at or near "with"', "server too old"),
    ("no space left", "disk full"),
)


def reason_of(stderr: str) -> str:
    low = stderr.lower()
    return next((r for needle, r in _REASONS if needle in low), "failed")


class PgFailed(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def ident(name: str) -> str:
    """`"name"`, for a name Core made; anything else is a bug (ValueError)."""
    if not _IDENT.fullmatch(name):
        raise ValueError(f"not a Core database name: {name!r}")
    return f'"{name}"'


class PgClient:
    """The statements Core sends, through `_run` (blocking: call it in a
    thread)."""

    def __init__(self, cfg: AppDbConfig) -> None:
        self.cfg = cfg

    def _tool(self, name: str) -> str:
        return str(Path(self.cfg.bin_dir) / name) if self.cfg.bin_dir else name

    def url(self, db: str | None = None) -> str:
        """`admin_url`, on database `db` when given."""
        if db is None:
            return self.cfg.admin_url
        ident(db)
        u = urlsplit(self.cfg.admin_url)
        # A query dbname would win over the path: never keep one (the other
        # parts keep their spelling).
        query = "&".join(
            p for p in u.query.split("&") if unquote(p.partition("=")[0]) != "dbname"
        )
        return urlunsplit((u.scheme, u.netloc, f"/{db}", query, u.fragment))

    def _go(self, argv: list[str], timeout: float) -> str:
        try:
            code, out, err = _run(argv, timeout)
        except FileNotFoundError:
            raise PgFailed("postgres tools not found") from None
        except subprocess.TimeoutExpired:
            raise PgFailed("timed out") from None
        if code != 0:
            raise PgFailed(reason_of(err))
        return out

    def sql(self, stmt: str, timeout: float = SQL_TIMEOUT) -> str:
        argv = [self._tool("psql"), "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1"]
        return self._go([*argv, "-d", self.url(), "-c", stmt], timeout)

    def exists(self, db: str) -> bool:
        ident(db)
        out = self.sql(f"SELECT 1 FROM pg_database WHERE datname = '{db}'")
        return out.strip() == "1"

    def drop(self, db: str) -> None:
        """Gone, whatever it was: a template is unmarked first."""
        if self.exists(db):
            self.sql(
                f"ALTER DATABASE {ident(db)} WITH IS_TEMPLATE false"
                " ALLOW_CONNECTIONS true"
            )
        self.sql(f"DROP DATABASE IF EXISTS {ident(db)} WITH (FORCE)")

    def drop_plain(self, db: str) -> None:
        """A task DB (never a template)."""
        self.sql(f"DROP DATABASE IF EXISTS {ident(db)} WITH (FORCE)")

    def create_from(self, db: str, template: str) -> None:
        self.sql(f"CREATE DATABASE {ident(db)} TEMPLATE {ident(template)}")

    def create_empty(self, db: str) -> None:
        self.sql(f"CREATE DATABASE {ident(db)}")

    def restore(self, db: str, dump: Path) -> None:
        if dump.suffix == ".sql":
            argv = [self._tool("psql"), "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1"]
            argv += ["-d", self.url(db), "-f", str(dump)]
        else:
            argv = [self._tool("pg_restore"), "--no-owner", "--no-acl"]
            argv += ["--exit-on-error", "-d", self.url(db), str(dump)]
        self._go(argv, RESTORE_TIMEOUT)

    def seed(
        self, db: str, checkout: Path, steps: list[AppDbSeedStep], log_path: Path
    ) -> None:
        """The repo's migrations and seeds, in order, against `db`: each step
        sees DATABASE_URL (and SB_APP_DB_URL) naming it, SB_DB_NAME its name,
        and no database URL from the daemon's environment. The output goes to
        `log_path` (the state dir); the reason is the step and its exit,
        never the output."""
        ident(db)
        url = self.url(db)
        env = seed_env({"DATABASE_URL": url, "SB_APP_DB_URL": url, "SB_DB_NAME": db})
        root = checkout.resolve()
        with log_path.open("w", encoding="utf-8") as log_f:
            os.chmod(log_path, 0o600)
            for n, step in enumerate(steps, 1):
                cwd = (root / step.cwd).resolve()
                if cwd != root and root not in cwd.parents:
                    raise PgFailed(f"seed step {n}: cwd outside the checkout")
                log_f.write(f"$ {' '.join(step.run)}  (cwd {step.cwd})\n")
                try:
                    code, out, err = _run(
                        step.run, step.timeout_seconds, cwd=cwd, env=env
                    )
                except FileNotFoundError:
                    raise PgFailed(f"seed step {n}: command not found") from None
                except subprocess.TimeoutExpired:
                    raise PgFailed(f"seed step {n}: timed out") from None
                log_f.write(out[-65536:] + err[-65536:] + f"\n[exit {code}]\n")
                log_f.flush()
                if code != 0:
                    raise PgFailed(f"seed step {n}: exit {code}")

    def seal(self, db: str) -> None:
        """A template nobody connects to, so a copy never meets a session."""
        self.sql(
            f"ALTER DATABASE {ident(db)} WITH IS_TEMPLATE true ALLOW_CONNECTIONS false"
        )


async def _pg(fn: Any, *args: Any) -> None:
    await asyncio.to_thread(fn, *args)


# --- names ------------------------------------------------------------------------


def template_name(alias: str, label: str) -> str:
    """`sbt_<alias>_<label>`, the alias cut to fit 63; the label never is."""
    clean = slug_for(alias, "x")  # sb_<alias>_x: the slug's alias rule
    part = clean.removeprefix("sb_").removesuffix("_x")
    room = PG_NAME_MAX - len("sbt_") - len(label) - 1
    part = part[: max(room, 0)].strip("_")
    return f"sbt_{part}_{label}" if part else f"sbt_{label}"


def _stamp(core: Core) -> str:
    return "s" + core.clock().strftime("%Y%m%d%H%M%S")


# --- reads ------------------------------------------------------------------------


def _cfg(config: Config, alias: str) -> tuple[RepoConfig, AppDbConfig]:
    try:
        repo = config.repo(alias)
    except KeyError:
        raise AppDbRefused(f"repo {alias!r} is not registered") from None
    if repo.app_db is None:
        raise AppDbRefused(
            f"repo {alias} has no app_db in repos.yaml; add app_db.admin_url"
            " and restart the daemon"
        )
    return repo, repo.app_db


def _row(core: Core, task_id: str) -> Any:
    return core.conn.execute(
        "SELECT d.*, t.label FROM app_dbs d JOIN app_db_templates t"
        " ON t.id = d.template_id WHERE d.task_id = ?",
        (task_id,),
    ).fetchone()


def _app_db(core: Core, config: Config, row: Any) -> AppDb:
    url = ""
    try:
        _, cfg = _cfg(config, row["repo"])
        url = PgClient(cfg).url(row["db_name"])
    except AppDbRefused:
        pass
    return AppDb(
        task_id=row["task_id"],
        repo=row["repo"],
        db_name=row["db_name"],
        template_label=row["label"],
        state=row["state"],
        url=url,
    )


def info(core: Core, config: Config, task_id: str) -> AppDb | None:
    """The task's DB and how to reach it (no password: D1), or None."""
    row = _row(core, task_id)
    return _app_db(core, config, row) if row is not None else None


def templates(core: Core, alias: str) -> list[Template]:
    rows = core.conn.execute(
        "SELECT t.*, (SELECT COUNT(*) FROM app_dbs d WHERE d.template_id = t.id)"
        " AS in_use FROM app_db_templates t WHERE t.repo = ? ORDER BY t.id",
        (alias,),
    ).fetchall()
    return [
        Template(
            repo=r["repo"],
            label=r["label"],
            db_name=r["db_name"],
            state=r["state"],
            pinned=bool(r["pinned"]),
            current=bool(r["current"]),
            created_at=r["created_at"],
            in_use=int(r["in_use"]),
            source=r["source"],
            source_ref=r["source_ref"],
        )
        for r in rows
    ]


def _template_tx(
    core: Core, alias: str, baseline: str | None, seeded_only: bool = False
) -> Any:
    """The ready template a copy is made from (inside the caller's tx).
    `seeded_only`: one built from the repo's seeds, never a dump (072's E2E
    run, whose screenshots leave the machine)."""
    if baseline is None:
        row = core.conn.execute(
            "SELECT * FROM app_db_templates WHERE repo = ? AND current = 1",
            (alias,),
        ).fetchone()
        if row is None:
            raise AppDbRefused(
                f"repo {alias} has no current template; run `switchboard appdb"
                f" refresh {alias}` (or --label L --current for a baseline)"
            )
    else:
        row = core.conn.execute(
            "SELECT * FROM app_db_templates WHERE repo = ? AND label = ?",
            (alias, baseline),
        ).fetchone()
        if row is None:
            raise AppDbRefused(
                f"repo {alias} has no template {baseline!r}; see `switchboard"
                f" appdb templates {alias}`"
            )
    if row["state"] != "ready":
        raise AppDbRefused(
            f"template {row['label']} of {alias} is {row['state']}; see"
            f" `switchboard appdb templates {alias}`"
        )
    if seeded_only and row["source"] != "seed":
        raise AppDbRefused(
            f"template {row['label']} of {alias} was restored from a dump, not"
            f" seeded; run `switchboard appdb refresh {alias}`"
            + (f" --label {baseline}" if baseline else "")
        )
    return row


def _open_task(core: Core, task_id: str) -> Any:
    try:
        task = core.get_task(task_id)
    except NotFound:
        raise AppDbRefused(f"task {task_id} does not exist") from None
    if task.status in CLOSED:
        raise AppDbRefused(f"task {task_id} is closed ({task.status})")
    return task


def _failed(core: Core, task_id: str, op: str, reason: str) -> None:
    core.record_event("task", task_id, "app_db.failed", op=op, reason=reason)


# --- create, reset, drop ----------------------------------------------------------


async def create(
    core: Core,
    config: Config,
    task_id: str,
    *,
    baseline: str | None = None,
    seeded_only: bool = False,
) -> AppDb:
    """The task's DB, copied from the current template or `baseline`. An
    existing ready DB is returned as is (on another baseline: refused, use
    `reset`). `seeded_only`: refused unless the template was seeded."""
    task = _open_task(core, task_id)
    repo, cfg = _cfg(config, task.repo)
    db = slug_for(repo.alias, task.id)
    with core.tx():
        task = _open_task(core, task_id)  # again, under the write lock
        tpl = _template_tx(core, repo.alias, baseline, seeded_only)
        have = _row(core, task_id)
        if have is not None:
            if have["state"] == "ready" and (
                baseline is None or have["template_id"] == tpl["id"]
            ):
                return _app_db(core, config, have)
            if have["state"] == "ready":
                raise AppDbRefused(
                    f"task {task_id} has a DB from {have['label']}; run"
                    f" `switchboard appdb reset {task_id} --baseline {baseline}`"
                )
            raise AppDbRefused(
                f"the DB of task {task_id} is {have['state']}; run `switchboard"
                f" appdb reset {task_id}` (or `drop`)"
            )
        now = core.now()
        core.conn.execute(
            "INSERT INTO app_dbs (task_id, repo, db_name, template_id, state,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, 'creating', ?, ?)",
            (task_id, repo.alias, db, tpl["id"], now, now),
        )
    return await _copy(core, config, cfg, task_id, db, tpl, "create")


async def reset(
    core: Core, config: Config, task_id: str, *, baseline: str | None = None
) -> AppDb:
    """A fresh copy of the current template or `baseline` (also redoes a
    create or reset a crash left `creating`)."""
    task = _open_task(core, task_id)
    repo, cfg = _cfg(config, task.repo)
    with core.tx():
        _open_task(core, task_id)
        have = _row(core, task_id)
        if have is None:
            raise AppDbRefused(
                f"task {task_id} has no DB; run `switchboard appdb create {task_id}`"
            )
        if have["state"] == "dropping":
            raise AppDbRefused(
                f"the DB of task {task_id} is being dropped; run `switchboard"
                f" appdb drop {task_id}`, then create"
            )
        tpl = _template_tx(core, repo.alias, baseline)
        cur = core.conn.execute(
            "UPDATE app_dbs SET state = 'creating', template_id = ?, updated_at = ?"
            " WHERE task_id = ? AND state = ?",
            (tpl["id"], core.now(), task_id, have["state"]),
        )
        assert cur.rowcount == 1
    return await _copy(core, config, cfg, task_id, have["db_name"], tpl, "reset")


async def _copy(
    core: Core,
    config: Config,
    cfg: AppDbConfig,
    task_id: str,
    db: str,
    tpl: Any,
    op: str,
) -> AppDb:
    pg = PgClient(cfg)
    try:
        await _pg(pg.drop_plain, db)
        await _pg(pg.create_from, db, tpl["db_name"])
    except PgFailed as exc:
        if op == "create":
            # nothing is left: the half-made DB (best effort) and the row
            try:
                await _pg(pg.drop_plain, db)
            except PgFailed:
                log.warning("task %s: dropping half-made DB %s failed", task_id, db)
            with core.tx():
                core.conn.execute(
                    "DELETE FROM app_dbs WHERE task_id = ? AND state = 'creating'"
                    " AND template_id = ?",
                    (task_id, tpl["id"]),
                )
        _failed(core, task_id, op, exc.reason)
        raise AppDbError(op, exc.reason) from None
    with core.tx():
        cur = core.conn.execute(
            "UPDATE app_dbs SET state = 'ready', updated_at = ? WHERE task_id = ?"
            " AND state = 'creating' AND template_id = ?",
            (core.now(), task_id, tpl["id"]),
        )
        if cur.rowcount != 1:  # a concurrent reset or drop moved it on
            raise AppDbError(op, "changed meanwhile")
        kind = "app_db.created" if op == "create" else "app_db.reset"
        core._event("task", task_id, kind, db_name=db, template=tpl["label"])
    got = info(core, config, task_id)
    assert got is not None
    return got


async def drop(core: Core, config: Config, task_id: str) -> bool:
    """The task's DB is gone: True, or False when it had none. A failure
    keeps the `dropping` row for the sweep and raises AppDbError."""
    with core.tx():
        have = _row(core, task_id)
        if have is None:
            return False
        core.conn.execute(
            "UPDATE app_dbs SET state = 'dropping', updated_at = ? WHERE task_id = ?",
            (core.now(), task_id),
        )
    try:
        _, cfg = _cfg(config, have["repo"])
    except AppDbRefused:
        _failed(core, task_id, "drop", "no app_db config")
        raise AppDbError("drop", "no app_db config") from None
    try:
        await _pg(PgClient(cfg).drop_plain, have["db_name"])
    except PgFailed as exc:
        _failed(core, task_id, "drop", exc.reason)
        raise AppDbError("drop", exc.reason) from None
    with core.tx():
        core.conn.execute(
            "DELETE FROM app_dbs WHERE task_id = ? AND state = 'dropping'", (task_id,)
        )
        core._event("task", task_id, "app_db.dropped", db_name=have["db_name"])
    return True


# --- templates ----------------------------------------------------------------------


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _dump_ok(dump: Path) -> Path:
    try:
        real = dump.resolve(strict=True)
    except (OSError, RuntimeError):
        raise AppDbRefused(f"dump {dump} does not exist") from None
    if real.is_dir():
        if not (real / "toc.dat").is_file():
            raise AppDbRefused(f"dump {dump} is a directory without toc.dat")
    elif not real.is_file() or not os.access(real, os.R_OK):
        raise AppDbRefused(f"dump {dump} is not a readable file")
    return real


class _Source:
    """Where a template's data comes from: the repo's seed steps in a fresh
    checkout of its default branch, or a dump file the operator passed."""

    def __init__(self, kind: str, name: str, ref: str) -> None:
        self.kind, self.name, self.ref = kind, name, ref


def _state_dir(config: Config) -> Path:
    """`<state>/app_db` (0700): seed checkouts and their logs."""
    d = config.settings.db_path.parent / "app_db"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d


def _seed_paths(config: Config, name: str) -> tuple[Path, Path]:
    d = _state_dir(config)
    return d / f"{name}.checkout", d / f"{name}.seed.log"


def _seed_base(config: Config, repo: RepoConfig) -> str:
    """The commit seeds run from: the default branch as GitHub has it, read by
    `gitops.fetch_target` (ls-remote, then that exact commit fetched into
    Core's own ref), as `runs._pair_base` does. Never a local ref: a
    sandboxed agent can move refs/heads/<default>, and the seed steps run
    unsandboxed (review C1). Blocking."""
    from switchboard.core.github import github_auth
    from switchboard.workflow import gitops

    auth = github_auth(config)
    if auth is None or not repo.github:
        raise AppDbRefused(
            f"repo {repo.alias} needs `github:` in repos.yaml and the daemon's"
            " GitHub login (switchboard github login) to seed: the seeds run"
            f" from {repo.default_branch} as GitHub has it"
        )
    try:
        remote = gitops.remote_auth(auth, config.settings.db_path.parent)
        return gitops.fetch_target(
            remote, repo, repo.github, repo.default_branch
        ).target_sha
    except Exception as exc:
        log.warning("repo %s: fetching the seed base failed: %s", repo.alias, exc)
        raise AppDbRefused(
            f"could not fetch {repo.default_branch} of {repo.alias} from GitHub;"
            " check `switchboard github status` and retry"
        ) from None


def _seed_checkout(repo: RepoConfig, path: Path, sha: str, guard: str | None) -> None:
    from switchboard.core import worktrees

    if os.path.lexists(path):  # a crash left one: never reuse it
        _seed_release(repo, path)
    worktrees.add_detached(repo, path, sha, git_config=guard)


def _seed_release(repo: RepoConfig, path: Path) -> None:
    from switchboard.core import worktrees

    if path.is_symlink():
        path.unlink()
        return
    try:
        worktrees.release_worktree(repo, path)
    except Exception:
        log.warning("seed checkout %s: git worktree remove failed", path)
    shutil.rmtree(path, ignore_errors=True)


async def refresh(
    core: Core,
    config: Config,
    alias: str,
    dump: Path | None = None,
    *,
    label: str | None = None,
    current: bool | None = None,
) -> Template:
    """A new template. By default it is built from the repo's own migrations
    and seed scripts (`app_db.seed`) in a fresh checkout of the default
    branch; `dump` restores an operator-provided file instead. No label: a
    snapshot, made current, older unused snapshots pruned. A label: a pinned
    baseline, current only with `current=True`."""
    repo, cfg = _cfg(config, alias)
    pinned = label is not None
    if label is not None and not LABEL_RE.fullmatch(label):
        raise AppDbRefused(
            f"label {label[:40]!r} must be 1-24 of [a-z0-9_] (e.g. v1_4_0)"
        )
    real: Path | None = None
    guard: str | None = None
    if dump is not None:
        real = _dump_ok(dump)
        digest = await asyncio.to_thread(
            lambda: "dir" if real.is_dir() else _sha256(real)
        )
        source = _Source("dump", dump.name[:200], digest)
    else:
        if not cfg.seed:
            raise AppDbRefused(
                f"repo {alias} has no app_db.seed in repos.yaml; add the repo's"
                " migrate and seed commands there (or pass --dump FILE)"
            )
        from switchboard.core import worktrees

        try:
            guard = await worktrees.guard_git_config(core, repo, config)
        except worktrees.WorktreeError as exc:
            raise AppDbRefused(str(exc)) from None
        sha = await asyncio.to_thread(_seed_base, config, repo)
        source = _Source("seed", repo.default_branch[:200], sha)
    label = label or _stamp(core)
    make_current = (not pinned) if current is None else current
    name = template_name(repo.alias, label)
    with core.tx():
        if core.conn.execute(
            "SELECT 1 FROM app_db_templates WHERE repo = ? AND label = ?"
            " OR db_name = ?",
            (repo.alias, label, name),
        ).fetchone():
            raise AppDbRefused(
                f"repo {alias} already has template {label}; pass another --label"
            )
        now = core.now()
        tid = core.conn.execute(
            "INSERT INTO app_db_templates (repo, label, db_name, pinned, current,"
            " state, source, source_name, source_ref, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, 0, 'restoring', ?, ?, ?, ?, ?)",
            (repo.alias, label, name, int(pinned), source.kind, source.name,
             source.ref, now, now),
        ).lastrowid  # fmt: skip
    pg = PgClient(cfg)
    checkout, log_path = _seed_paths(config, name)
    try:
        await _pg(pg.drop, name)
        await _pg(pg.create_empty, name)
        if real is not None:
            await _pg(pg.restore, name, real)
        else:
            try:
                await asyncio.to_thread(
                    _seed_checkout, repo, checkout, source.ref, guard
                )
            except Exception:
                log.exception("repo %s: the seed checkout failed", alias)
                raise PgFailed("seed checkout failed") from None
            await _pg(pg.seed, name, checkout, list(cfg.seed), log_path)
        await _pg(pg.seal, name)
    except PgFailed as exc:
        try:
            await _pg(pg.drop, name)
        except PgFailed:
            log.warning("template %s: dropping the half-built DB failed", name)
        with core.tx():
            core.conn.execute(
                "DELETE FROM app_db_templates WHERE id = ? AND state = 'restoring'",
                (tid,),
            )
            core._event("repo", alias, "app_db.failed", op="refresh", reason=exc.reason)
        err = AppDbError("refresh", exc.reason)
        err.log_path = log_path if log_path.exists() else None
        raise err from None
    finally:
        if real is None:
            await asyncio.to_thread(_seed_release, repo, checkout)
    with core.tx():
        if make_current:
            core.conn.execute(
                "UPDATE app_db_templates SET current = 0 WHERE repo = ?", (alias,)
            )
        core.conn.execute(
            "UPDATE app_db_templates SET state = 'ready', current = ?,"
            " updated_at = ? WHERE id = ?",
            (int(make_current), core.now(), tid),
        )
        core._event(
            "repo", alias, "app_db.template_ready", label=label, db_name=name,
            current=make_current, pinned=pinned, source=source.kind,
            source_ref=source.ref[:40],
        )  # fmt: skip
    if make_current:
        try:
            await prune(core, config, alias)
        except AppDbError:
            log.warning("repo %s: pruning old templates failed", alias)
    return next(t for t in templates(core, alias) if t.label == label)


async def prune(
    core: Core, config: Config, alias: str, *, label: str | None = None
) -> list[str]:
    """Drop unused templates: every unpinned, non-current one, or the one
    named `label` (pinned too). Never one a task DB came from: the check and
    the move to `dropping` are one transaction. The dropped names."""
    _, cfg = _cfg(config, alias)
    unused = (
        " AND current = 0 AND NOT EXISTS"
        " (SELECT 1 FROM app_dbs d WHERE d.template_id = app_db_templates.id)"
    )
    with core.tx():
        if label is not None:
            row = core.conn.execute(
                "SELECT * FROM app_db_templates WHERE repo = ? AND label = ?",
                (alias, label),
            ).fetchone()
            if row is None:
                raise AppDbRefused(f"repo {alias} has no template {label!r}")
            cur = core.conn.execute(
                "UPDATE app_db_templates SET state = 'dropping', updated_at = ?"
                " WHERE id = ?" + unused,
                (core.now(), row["id"]),
            )
            if cur.rowcount != 1:
                raise AppDbRefused(
                    f"template {label} of {alias} is current or in use; reset or"
                    " drop the task DBs from it first"
                )
            ids = [row["id"]]
        else:
            ids = [
                r["id"]
                for r in core.conn.execute(
                    "SELECT id FROM app_db_templates WHERE repo = ? AND ("
                    "  (pinned = 0 AND state = 'ready') OR state = 'dropping')"
                    + unused,
                    (alias,),
                )
            ]
            for i in ids:
                core.conn.execute(
                    "UPDATE app_db_templates SET state = 'dropping', updated_at = ?"
                    " WHERE id = ?",
                    (core.now(), i),
                )
    pg = PgClient(cfg)
    dropped: list[str] = []
    for i in ids:
        name = core.conn.execute(
            "SELECT db_name FROM app_db_templates WHERE id = ?", (i,)
        ).fetchone()["db_name"]
        try:
            await _pg(pg.drop, name)
        except PgFailed as exc:
            core.record_event(
                "repo", alias, "app_db.failed", op="prune", reason=exc.reason
            )
            raise AppDbError("prune", exc.reason) from None
        with core.tx():
            core.conn.execute(
                "DELETE FROM app_db_templates WHERE id = ? AND state = 'dropping'",
                (i,),
            )
            core._event("repo", alias, "app_db.template_dropped", db_name=name)
        dropped.append(name)
    return dropped


# --- the lifecycle (never raise) -------------------------------------------------


async def on_start(core: Core, config: Config, task_id: str) -> None:
    """A new build worktree: its DB, when the repo wants one at start and has
    a current template. A failure is its `app_db.failed` event; the run goes
    on without a DB."""
    try:
        task = core.get_task(task_id)
        repo = config.repo(task.repo)
        if repo.app_db is None or not repo.app_db.create_on_start:
            return
        if _row(core, task_id) is not None:
            return
        if not core.conn.execute(
            "SELECT 1 FROM app_db_templates WHERE repo = ? AND current = 1"
            " AND state = 'ready'",
            (repo.alias,),
        ).fetchone():
            return
        await create(core, config, task_id)
    except (AppDbRefused, AppDbError) as exc:
        log.info("task %s: no app DB at start (%s)", task_id, exc)
    except Exception:
        log.exception("task %s: creating the app DB failed", task_id)


async def on_close(core: Core, config: Config, task_id: str) -> bool:
    """A closing task's DB is dropped: True when nothing is left. A failure
    leaves the `dropping` row for the workspace sweep."""
    try:
        await drop(core, config, task_id)
        return True
    except AppDbError as exc:
        log.warning("task %s: dropping its app DB failed (%s)", task_id, exc)
    except Exception:
        log.exception("task %s: dropping its app DB failed", task_id)
    return False


def has_db(core: Core, task_id: str) -> bool:
    return (
        core.conn.execute(
            "SELECT 1 FROM app_dbs WHERE task_id = ?", (task_id,)
        ).fetchone()
        is not None
    )
