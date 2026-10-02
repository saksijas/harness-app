# Switchboard M3a (Runtime Foundation) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give Switchboard a second worker runtime (Codex over `codex app-server`), runtime-neutral run management, durable per-task execution reservations, and a versioned schema-migration mechanism that M3b/M3c tables build on.

**Architecture:** `CodexRuntime` implements the existing `WorkerRuntime` protocol and normalizes app-server JSON-RPC (stdio, one child per run) into the existing `RuntimeCallbacks`. `RunSpec` stops being Claude-shaped (model per runtime, optional persona fields for M3b). Core owns a `reservations` table (one row per task workspace) claimed atomically before any runtime start and released when a run ends; recovery reconciles it. Schema changes go through an ordered migration list keyed on `PRAGMA user_version`.

**Tech Stack:** Python 3.13, sqlite3 (WAL), FastAPI (async routes only), asyncio subprocess, pytest + pytest-asyncio, codex-cli 0.159.3 (`codex app-server`), bash deploy wrappers.

**Spec:** `docs/superpowers/specs/2026-10-01-switchboard-roadmap.md` (section "M3 — Codex workers and editable personas"), `docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md` (Codex adapter), design brief `.superpowers/m3/m3-design-brief.md` (this plan = sections A, B, E + migrations; C/D/F-I are M3b/M3c). Work in `switchboard/` on branch `switchboard-m3`. Baseline: `cd switchboard && uv run pytest -q` = 611 passed.

## Global Constraints

- Never delete anything (files, tables, settings, branches, scratch dirs). `Settings.claude_model`, `worker_cli`, unused auth/push blocks stay. Unused code is marked UNUSED, not removed.
- Core is the only SQLite writer; every state change and its event row are in the same `core.tx()` transaction.
- Schema changes are additive and versioned; an existing DB (all current tables, `user_version` 0) must keep working and keep its data.
- Every FastAPI route is `async def`. Access is Tailscale-only; no sign-in, no Web Push.
- AGENTS.md testing: failure modes first, tests before code, never unit tests after code; E2E is the primary mechanism and ends in a deterministic `*.e2e.json` artifact. Fakes only at external boundaries (here: the app-server subprocess, the Claude SDK client, the clock).
- Daemon secrets (`config.SECRET_ENVS`) never reach a worker env, for both runtimes. `GH_*` scrubbing arrives in M3c: the scrub list must be one extensible tuple.
- Server mode: Codex runs as its own OS user `sbcodex` (group `sbwork`), Claude as `sbworker`; each runtime's account dirs are 0700 to its own user, so neither can read the other's credentials. Laptop mode keeps the documented read risk (doctor warns; M3c confines).
- Codex workers run with approval policy `on-request` and sandbox `workspace-write` limited to the worktree (+ the repo's `.git`); network off. Approvals become permission questions with the same auto-allow semantics as Claude (`runtimes/policy.py`).
- Commit trailer (blank line first): `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>`.
- Commands: `uv run pytest -q` from `switchboard/`; `uv run ruff check . && uv run ruff format --check .` stay clean.

## Review Focus

1. Two starts of the same task at once (API `start`, queue pump, orchestrator `start_task`): exactly one run row, one worktree, one runtime start; the loser gets a clear "workspace busy" (HTTP 409 / tool error / pump skip), never a second run in the same worktree. Pinned in Task 4.
2. Daemon killed between claiming the reservation and creating the run (or with a run that already ended): the stale reservation must not block the task forever; recovery reconciles it. Pinned in Tasks 3-4.
3. The app-server dies (EOF), prints a non-JSON line, sends an unknown notification, or an unknown server request mid-turn: the run fails with `crash` instead of hanging; unknown notifications are ignored; unknown server requests get a JSON-RPC error reply so the agent is never left waiting. Pinned in Tasks 5-6.
4. A Codex approval for a command in the worktree is auto-allowed like Claude; an approval touching a path outside the worktree or under `.git`/`.claude` goes to the operator; stopping the run while that question is pending answers the approval with `decline`/`cancel` and does not hang. Pinned in Task 6.
5. A pre-M3 database (current schema, `user_version` 0), a half-applied migration (crash after some statements), and a database newer than the code: first opens and migrates keeping rows, second is re-runnable, third is refused with a clear error. Pinned in Task 1.
6. (Also pinned in Task 7) A daemon secret in `os.environ` must not appear in the Codex child's environment, even if a later caller forgets to pop it.

---

## File Structure

Create:
- `switchboard/src/switchboard/core/migrations.py` - ordered migration list + `migrate(conn)`.
- `switchboard/src/switchboard/runtimes/env.py` - shared worker-env scrub (`SCRUB_ENVS`, `codex_env`).
- `switchboard/src/switchboard/runtimes/codex_rpc.py` - app-server JSON-RPC client (framing, correlation, server requests).
- `switchboard/src/switchboard/runtimes/codex.py` - `CodexRuntime`.
- `switchboard/deploy/codex-worker`, `switchboard/deploy/codex-worker-cli` - root-owned wrapper and sudo hop for Codex.
- `switchboard/tests/fakes/__init__.py`, `switchboard/tests/fakes/fake_codex_app_server.py` - scripted app-server subprocess.
- `switchboard/tests/test_migrations.py`, `test_reservations.py`, `test_codex_rpc.py`, `test_codex_runtime.py`, `test_env.py`, `test_run_spec.py`.
- `switchboard/tests/live/test_codex_live.py` - opt-in `-m live`.
- `switchboard/tests/e2e/test_m3a_flow.py`, `tests/e2e/artifacts/m3a_flow.e2e.json`.

Modify: `core/store.py` (use `migrate`), `core/models.py` (`Reservation`), `core/service.py` (reservation API, release in `set_run_status`), `core/runs.py` (`_spec`, claim/reconcile, `WorkspaceBusy`), `runtimes/base.py` (`RunSpec`), `runtimes/sandbox.py` (use shared scrub), `config.py` (`codex_model`, `codex_cli`, `codex_worker_cli`, `default_model`), `app.py` (build codex runtime), `doctor.py`, `cli.py` (none), `web/api.py` + `web/pages.py` + `orchestrator/tools.py` (WorkspaceBusy mapping), `deploy/sudoers`, `deploy/README.md`, `tests/test_deploy.py`, `tests/test_doctor.py`, `tests/conftest.py`.

## Tasks

1. Schema version and migration mechanism
2. Runtime-neutral RunSpec and per-runtime default model
3. Execution reservations in Core (table, claim, release, reconcile)
4. Reservations in RunManager (claim before start, release on end, recovery, competing starts)
5. Codex JSON-RPC client and the scripted fake app-server
6. CodexRuntime behind WorkerRuntime
7. Config, env scrub and app wiring for Codex
8. codex-worker wrapper, sudoers and doctor checks
9. Opt-in live Codex test
10. M3a E2E flow and artifact
11. Docs and deploy README


### Task 1: Schema version and migration mechanism

**Files:**
- Create: `switchboard/src/switchboard/core/migrations.py`
- Modify: `switchboard/src/switchboard/core/store.py` (`connect`)
- Test: `switchboard/tests/test_migrations.py`

**Why:** `store.SCHEMA` is `CREATE TABLE IF NOT EXISTS` only, so it cannot add a column or record what version a DB is at. M3 adds tables (reservations now; personas, run snapshots, account health in M3b/M3c). Rule from now on: `SCHEMA` is the frozen baseline (version 0, do not edit); every later change is one entry in `MIGRATIONS`.

**Interfaces:**
- Produces (`core/migrations.py`):
  - `Migration = tuple[int, tuple[str, ...]]` - (version, single SQL statements, no `;` scripts).
  - `MIGRATIONS: list[Migration]` - starts empty; Task 3 appends version 1.
  - `LATEST_VERSION: int` - `MIGRATIONS[-1][0]`, or 0 when empty (a function `latest_version(migrations) -> int` is also exported; `LATEST_VERSION = latest_version(MIGRATIONS)`).
  - `class SchemaTooNew(RuntimeError)`.
  - `def schema_version(conn: sqlite3.Connection) -> int` (reads `PRAGMA user_version`).
  - `def migrate(conn: sqlite3.Connection, migrations: Sequence[Migration] = MIGRATIONS) -> int` - applies pending migrations in order, each in its own `BEGIN IMMEDIATE` ... `COMMIT` together with `PRAGMA user_version = N`; returns the resulting version. Raises `SchemaTooNew` if the DB version is above the newest known; a failing statement rolls that migration back (version unchanged) and re-raises.
- Consumes: `store.connect(path)` calls `migrate(conn)` right after `executescript(SCHEMA)`.

Failure modes written down first: (a) legacy DB at version 0 with data; (b) a statement fails mid-migration; (c) DB newer than code; (d) two connections open the same file and both migrate (second must see the new version after taking the write lock and do nothing); (e) migration versions not strictly increasing is a programming error (assert at `migrate` entry).

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_migrations.py
import sqlite3
from pathlib import Path

import pytest

from switchboard.core import migrations
from switchboard.core.migrations import (
    LATEST_VERSION,
    SchemaTooNew,
    migrate,
    schema_version,
)
from switchboard.core.store import SCHEMA, connect


def _raw(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def test_legacy_database_keeps_its_rows_and_gets_stamped(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    old = _raw(path)
    old.executescript(SCHEMA)  # exactly what pre-M3 daemons created
    old.execute(
        "INSERT INTO tasks (id,title,body,repo,status,phase,default_runtime,"
        "created_at) VALUES ('t1','keep me','','app','draft','brainstorm',"
        "'claude','n')"
    )
    assert schema_version(old) == 0
    old.close()
    conn = connect(path)
    assert conn.execute("SELECT title FROM tasks").fetchone()["title"] == "keep me"
    assert schema_version(conn) == LATEST_VERSION


def test_migrate_applies_in_order_and_is_idempotent(tmp_path: Path) -> None:
    conn = _raw(tmp_path / "a.db")
    steps = [
        (1, ("CREATE TABLE a (x INTEGER)",)),
        (2, ("ALTER TABLE a ADD COLUMN y TEXT", "CREATE INDEX a_y ON a(y)")),
    ]
    assert migrate(conn, steps) == 2
    assert migrate(conn, steps) == 2  # second run: nothing pending, no error
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(a)")}
    assert cols == {"x", "y"}


def test_failing_migration_rolls_back_and_can_be_retried(tmp_path: Path) -> None:
    conn = _raw(tmp_path / "b.db")
    broken = [
        (1, ("CREATE TABLE b (x INTEGER)", "ALTER TABLE b ADD COLUMN x TEXT"))
    ]
    with pytest.raises(sqlite3.OperationalError):
        migrate(conn, broken)  # duplicate column: second statement fails
    assert schema_version(conn) == 0
    assert not conn.in_transaction
    tables = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert "b" not in tables  # the first statement was rolled back too
    fixed = [(1, ("CREATE TABLE b (x INTEGER)", "ALTER TABLE b ADD COLUMN y TEXT"))]
    assert migrate(conn, fixed) == 1


def test_database_newer_than_code_is_refused(tmp_path: Path) -> None:
    conn = _raw(tmp_path / "c.db")
    conn.execute("PRAGMA user_version = 99")
    with pytest.raises(SchemaTooNew, match="99"):
        migrate(conn, [(1, ("CREATE TABLE c (x INTEGER)",))])
    with pytest.raises(SchemaTooNew):
        connect(tmp_path / "c.db")  # the daemon refuses to start on it


def test_two_connections_migrating_the_same_file(tmp_path: Path) -> None:
    path = tmp_path / "d.db"
    first, second = _raw(path), _raw(path)
    steps = [(1, ("CREATE TABLE d (x INTEGER)",))]
    assert migrate(first, steps) == 1
    assert migrate(second, steps) == 1  # sees version 1 under the lock: no-op


def test_versions_must_increase() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    with pytest.raises(ValueError, match="increasing"):
        migrate(conn, [(2, ("SELECT 1",)), (2, ("SELECT 1",))])


def test_registered_migrations_are_strictly_increasing() -> None:
    versions = [v for v, _ in migrations.MIGRATIONS]
    assert versions == sorted(set(versions))
```

- [ ] **Step 2: Run to verify failure**

Run: `cd switchboard && uv run pytest tests/test_migrations.py -q`
Expected: collection error `ModuleNotFoundError: switchboard.core.migrations`.

- [ ] **Step 3: Implement**

```python
# switchboard/src/switchboard/core/migrations.py
"""Versioned, additive schema changes (PRAGMA user_version).

store.SCHEMA is the frozen version-0 baseline (CREATE ... IF NOT EXISTS, safe on
any existing DB). Every later change is one entry in MIGRATIONS: new tables,
new nullable/defaulted columns, new indexes. Never edit an applied entry and
never drop anything. Each migration runs in one BEGIN IMMEDIATE transaction
together with the version bump, so a crash leaves either all of it or none.
"""

import sqlite3
from collections.abc import Sequence

Migration = tuple[int, tuple[str, ...]]

# (version, single statements). Task 3 (reservations) adds version 1.
MIGRATIONS: list[Migration] = []


class SchemaTooNew(RuntimeError):
    pass


def latest_version(migrations: Sequence[Migration]) -> int:
    return migrations[-1][0] if migrations else 0


LATEST_VERSION = latest_version(MIGRATIONS)


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def migrate(
    conn: sqlite3.Connection, migrations: Sequence[Migration] = MIGRATIONS
) -> int:
    versions = [v for v, _ in migrations]
    if versions != sorted(set(versions)):
        raise ValueError(f"migration versions must be strictly increasing: {versions}")
    newest = latest_version(migrations)
    for version, statements in migrations:
        # Re-read inside the write lock: a second process may have migrated.
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = schema_version(conn)
            if current > newest:
                raise SchemaTooNew(
                    f"database is at schema version {current}; this build "
                    f"knows up to {newest}. Upgrade Switchboard."
                )
            if current < version:
                for statement in statements:
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {int(version)}")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    current = schema_version(conn)
    if current > newest:  # also covers an empty migration list
        raise SchemaTooNew(
            f"database is at schema version {current}; this build "
            f"knows up to {newest}. Upgrade Switchboard."
        )
    return current
```

Edit `store.connect`:

```python
from switchboard.core.migrations import migrate
...
    conn.executescript(SCHEMA)
    migrate(conn)
    return conn
```

(Import cycle check: `migrations.py` imports only stdlib.)

- [ ] **Step 4: Run to verify pass**

Run: `cd switchboard && uv run pytest tests/test_migrations.py tests/test_store.py -q`
Expected: all pass. Then `uv run pytest -q` -> 611 + new tests pass.

- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/core/migrations.py switchboard/src/switchboard/core/store.py switchboard/tests/test_migrations.py
git commit -m "feat(switchboard): versioned schema migrations on PRAGMA user_version"
```

### Task 2: Runtime-neutral RunSpec and per-runtime default model

**Files:**
- Modify: `switchboard/src/switchboard/runtimes/base.py` (`RunSpec`)
- Modify: `switchboard/src/switchboard/config.py` (`Settings.codex_model`, `Settings.default_model`)
- Modify: `switchboard/src/switchboard/core/runs.py:57-72` (`RunManager._spec`)
- Test: `switchboard/tests/test_run_spec.py`

**Interfaces:**
- Produces `RunSpec` (frozen dataclass; the first seven fields and their order are unchanged so existing positional callers like `tests/live/test_claude_live.py` keep working):

```python
@dataclass(frozen=True)
class RunSpec:
    run_id: str
    cwd: Path
    config_dir: Path            # CLAUDE_CONFIG_DIR or CODEX_HOME of the run's account
    model: str | None           # None = the runtime's own default
    session_id: str | None      # Claude session id or Codex thread id
    auto_allow_commands: tuple[str, ...]
    git_dir: Path | None = None
    runtime: str = "claude"
    effort: str | None = None
    # Persona snapshot (filled by M3b; M3a runtimes read only `instructions`
    # in Codex and ignore the rest):
    instructions: str = ""
    skills: tuple[str, ...] = ()
    plugins: tuple[str, ...] = ()
    capability: str = "build"
```

- Produces `Settings.codex_model: str | None = None` (blank rejected) and `Settings.default_model(runtime: str) -> str | None` (`claude` -> `claude_model`, `codex` -> `codex_model`, anything else -> `None`).
- Consumes: nothing new. `Settings.claude_model` stays (default for seeded presets later); it is no longer read by `core/runs.py`.

Failure modes: a Codex run silently gets the Claude model name (Codex rejects it at turn start); a `None` model reaching `ClaudeAgentOptions(model=None)` must still be valid; blank `codex_model: ""` in YAML must fail loudly at load, not pass `""` to the app-server.

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_run_spec.py
from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard.config import AccountConfig, Config, Settings
from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo


def test_run_spec_positional_compat_and_new_defaults() -> None:
    spec = RunSpec("r1", Path("/w"), Path("/c"), "m", None, ())
    assert spec.runtime == "claude" and spec.effort is None
    assert spec.instructions == "" and spec.skills == () and spec.plugins == ()
    assert spec.capability == "build"


def test_default_model_is_per_runtime(config: Config) -> None:
    s = config.settings.model_copy(
        update={"claude_model": "claude-x", "codex_model": "gpt-codex-y"}
    )
    assert s.default_model("claude") == "claude-x"
    assert s.default_model("codex") == "gpt-codex-y"
    assert s.default_model("other") is None
    assert config.settings.default_model("codex") is None  # unset: runtime default


def test_blank_codex_model_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        Settings(
            db_path=tmp_path / "d", worktree_root=tmp_path / "w",
            tailscale_login="me@example.com", codex_model="",
        )


async def test_spec_model_follows_the_runs_runtime(
    tmp_path: Path, config: Config
) -> None:
    make_repo(config.repos[0].path)
    config.settings.claude_model = "claude-x"
    config.settings.codex_model = "gpt-codex-y"
    config.accounts.append(
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "x")
    )
    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    manager = RunManager(core, config, {"claude": FakeRuntime(), "codex": FakeRuntime()})
    task = core.create_task("t", "app", runtime="codex")
    codex_run = core.create_run(task.id, "codex", "build", "codex-a", "/w", "b")
    claude_run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    spec = manager._spec(codex_run)
    assert (spec.runtime, spec.model, spec.config_dir) == (
        "codex", "gpt-codex-y", tmp_path / "x"
    )
    assert manager._spec(claude_run).model == "claude-x"
    assert manager._spec(claude_run).runtime == "claude"
```

- [ ] **Step 2: Run to verify failure**

Run: `cd switchboard && uv run pytest tests/test_run_spec.py -q`
Expected: FAIL (`AttributeError`/`ValidationError`: no `codex_model`, no `runtime` field).

- [ ] **Step 3: Implement**

`base.py`: replace the dataclass with the one above (keep the `RuntimeCallbacks`/`WorkerRuntime` protocols untouched).

`config.py`, in `Settings` next to `claude_model`:

```python
    claude_model: str = "claude-opus-5-5"
    # None: let the Codex app-server pick its own default model.
    codex_model: str | None = Field(default=None, min_length=1)
```

and a method on `Settings`:

```python
    def default_model(self, runtime: str) -> str | None:
        """The model a new run of `runtime` uses until personas choose one (M3b)."""
        if runtime == "claude":
            return self.claude_model
        if runtime == "codex":
            return self.codex_model
        return None
```

`runs.py` `_spec`:

```python
        return RunSpec(
            run_id=run.id,
            cwd=Path(run.worktree or ""),
            config_dir=account.config_dir,
            model=self.config.settings.default_model(run.runtime),
            session_id=run.session_id,
            auto_allow_commands=tuple(repo.auto_allow_commands),
            git_dir=repo.path / ".git",
            runtime=run.runtime,
            capability=run.role,
        )
```

(`ClaudeRuntime._open` already passes `model=spec.model`; `None` is valid for the SDK. Do not touch `ClaudeRuntime` here.)

- [ ] **Step 4: Run to verify pass**

Run: `cd switchboard && uv run pytest tests/test_run_spec.py tests/test_runs.py tests/test_claude_runtime.py tests/test_config.py -q`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/runtimes/base.py switchboard/src/switchboard/config.py switchboard/src/switchboard/core/runs.py switchboard/tests/test_run_spec.py
git commit -m "feat(switchboard): runtime-neutral RunSpec; default model resolved per runtime"
```

### Task 3: Execution reservations in Core (table, claim, release, reconcile)

**Files:**
- Modify: `switchboard/src/switchboard/core/migrations.py` (append version 1)
- Modify: `switchboard/src/switchboard/core/models.py` (`Reservation`)
- Modify: `switchboard/src/switchboard/core/service.py` (reservation API; release inside `set_run_status` and `set_task_status`; `create_run(..., bind_reservation=...)`)
- Test: `switchboard/tests/test_reservations.py`

**Design.** One *held* reservation per task workspace means one writer: a task has one worktree, and every runtime start, resume or recovery for that task must hold it. Rows are never deleted (journal, per the no-deletes rule): releasing sets `released_at` + `release_reason`; a partial unique index allows only one row with `released_at IS NULL` per task, so the claim is atomic at the database level (works even across processes). A claim is made before the run row exists (`run_id` NULL), `create_run(bind_reservation=True)` binds it in the same transaction. Released automatically, in the same transaction as the status change, when a run becomes `done`/`stopped` or its task closes. `failed` and `idle` runs keep the reservation (a failed run is retryable and its session may be reopened; M2 retry/requeue semantics stay: requeue stops first, which releases). `reconcile_reservations()` runs at startup.

**Interfaces:**
- Produces (`core/models.py`): `@dataclass(frozen=True) class Reservation: id: str; task_id: str; run_id: str | None; holder: str; claimed_at: str; released_at: str | None; release_reason: str | None` with `from_row`.
- Produces (`Core`):
  - `claim_workspace(self, task_id: str, *, holder: str, run_id: str | None = None) -> bool` - True if this call now holds the task's workspace, or `run_id` is given and already holds it (idempotent re-claim by the owning run); False if another claim is held. Raises `NotFound` for an unknown task. `holder` is one of `"start"`, `"resume"`, `"recovery"` (diagnostics only).
  - `release_workspace(self, task_id: str, *, run_id: str | None, reason: str) -> bool` - releases only the held row whose `run_id` equals the argument (`None` matches an unbound claim); returns whether something was released.
  - `held_reservation(self, task_id: str) -> Reservation | None`.
  - `reconcile_reservations(self) -> list[str]` - releases stale held rows (unbound, run missing/`done`/`stopped`, task `done`/`cancelled`) and adopts non-terminal runs that hold nothing (holder `"recovery"`, oldest run wins when several share a task, the rest get a `reservation.conflict` event); returns the task ids touched.
  - `create_run(..., bind_reservation: bool = False)`: when True, binds the task's unbound held reservation to the new run inside the same transaction, or raises `NotFound(task_id)` if there is none.
- Events (subject `task`): `reservation.claimed` (`holder`, `run_id`), `reservation.bound` (`run_id`), `reservation.released` (`reason`, `run_id`), `reservation.conflict`.

Failure modes written down first: concurrent claims from two connections (threads); crash after claim before `create_run` (unbound row); crash after run ended; two legacy non-terminal runs on one task from a pre-M3 DB; release by a non-owner (a loser of a claim must not release the winner's row); a closed task with a failed run still holding.

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_reservations.py
import threading
from pathlib import Path

import pytest

from switchboard.core.migrations import schema_version
from switchboard.core.service import Core, NotFound
from switchboard.core.store import connect


def _task_and_run(core: Core, status: str | None = None):
    task = core.create_task("t", "app")
    assert core.claim_workspace(task.id, holder="start")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b",
                          bind_reservation=True)
    if status:
        core.set_run_status(run.id, status)
    return task, run


def test_migration_one_creates_the_table(tmp_path: Path) -> None:
    conn = connect(tmp_path / "m.db")
    assert schema_version(conn) >= 1
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(reservations)")}
    assert {"task_id", "run_id", "holder", "released_at"} <= cols


def test_second_claim_loses_and_unknown_task_raises(core: Core) -> None:
    task = core.create_task("t", "app")
    assert core.claim_workspace(task.id, holder="start") is True
    assert core.claim_workspace(task.id, holder="start") is False
    with pytest.raises(NotFound):
        core.claim_workspace("t_missing", holder="start")


def test_claims_from_many_connections_have_one_winner(tmp_path: Path) -> None:
    path = tmp_path / "race.db"
    seed = Core(connect(path))
    task = seed.create_task("t", "app")
    results: list[bool] = []
    barrier = threading.Barrier(8)

    def worker() -> None:
        c = Core(connect(path))
        barrier.wait()
        results.append(c.claim_workspace(task.id, holder="start"))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count(True) == 1 and len(results) == 8


def test_owner_reclaims_idempotently_and_loser_cannot_release(core: Core) -> None:
    task, run = _task_and_run(core)
    assert core.claim_workspace(task.id, holder="resume", run_id=run.id) is True
    assert core.claim_workspace(task.id, holder="start") is False
    # a loser's cleanup (unbound claim) must not touch the owner's row
    assert core.release_workspace(task.id, run_id=None, reason="loser") is False
    held = core.held_reservation(task.id)
    assert held is not None and held.run_id == run.id


def test_stop_and_done_release_but_failed_and_idle_do_not(core: Core) -> None:
    for status, held in (("stopped", False), ("done", False),
                         ("failed", True), ("idle", True), ("running", True)):
        task, _ = _task_and_run(core, status)
        assert (core.held_reservation(task.id) is not None) is held, status


def test_release_is_journaled_not_deleted(core: Core) -> None:
    task, run = _task_and_run(core)
    core.set_run_status(run.id, "stopped")
    rows = core.conn.execute("SELECT * FROM reservations").fetchall()
    assert len(rows) == 1 and rows[0]["release_reason"] == "run stopped"
    kinds = [e["kind"] for e in core.events_for("task", task.id)]
    assert "reservation.claimed" in kinds and "reservation.released" in kinds
    assert core.claim_workspace(task.id, holder="start") is True  # free again


def test_closing_the_task_releases_a_failed_runs_reservation(core: Core) -> None:
    task, run = _task_and_run(core, "failed")
    core.set_task_status(task.id, "cancelled")
    assert core.held_reservation(task.id) is None


def test_reconcile_releases_stale_and_adopts_orphans(core: Core) -> None:
    unbound = core.create_task("a", "app")
    core.claim_workspace(unbound.id, holder="start")  # crash before create_run
    ended, run = _task_and_run(core)
    # simulate a run that ended without the release (older build / crash)
    core.conn.execute("UPDATE runs SET status='stopped' WHERE id=?", (run.id,))
    orphan = core.create_task("o", "app")
    live = core.create_run(orphan.id, "claude", "build", "claude-a", "/w", "b")
    assert core.held_reservation(orphan.id) is None  # legacy: run, no reservation
    touched = core.reconcile_reservations()
    assert set(touched) == {unbound.id, ended.id, orphan.id}
    assert core.held_reservation(unbound.id) is None
    assert core.held_reservation(ended.id) is None
    adopted = core.held_reservation(orphan.id)
    assert adopted is not None and adopted.run_id == live.id
    assert adopted.holder == "recovery"
    assert core.reconcile_reservations() == []  # idempotent


def test_reconcile_with_two_legacy_runs_on_one_task_keeps_the_oldest(
    core: Core,
) -> None:
    task = core.create_task("t", "app")
    first = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    core.reconcile_reservations()
    held = core.held_reservation(task.id)
    assert held is not None and held.run_id == first.id
    kinds = [e["kind"] for e in core.events_for("task", task.id)]
    assert "reservation.conflict" in kinds
```

(`list_runs` orders newest first; "oldest" = smallest `created_at`, tie broken by `rowid`: in the test both runs share a second, so the implementation must order by `rowid ASC`.)

- [ ] **Step 2: Run to verify failure**

Run: `cd switchboard && uv run pytest tests/test_reservations.py -q`
Expected: FAIL (`bind_reservation` unexpected keyword / no `claim_workspace`).

- [ ] **Step 3: Implement**

Migration (`migrations.py`):

```python
MIGRATIONS: list[Migration] = [
    (
        1,
        (
            "CREATE TABLE reservations ("
            " id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),"
            " run_id TEXT REFERENCES runs(id), holder TEXT NOT NULL,"
            " claimed_at TEXT NOT NULL, released_at TEXT, release_reason TEXT)",
            "CREATE UNIQUE INDEX one_held_reservation_per_task"
            " ON reservations(task_id) WHERE released_at IS NULL",
            "CREATE INDEX reservations_run ON reservations(run_id)",
        ),
    ),
]
```

Model (`models.py`):

```python
@dataclass(frozen=True)
class Reservation:
    id: str
    task_id: str
    run_id: str | None
    holder: str
    claimed_at: str
    released_at: str | None
    release_reason: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))
```

Core (`service.py`; import `Reservation`; add a section `# --- execution reservations ---`):

```python
    def held_reservation(self, task_id: str) -> Reservation | None:
        row = self.conn.execute(
            "SELECT * FROM reservations WHERE task_id = ? AND released_at IS NULL",
            (task_id,),
        ).fetchone()
        return Reservation.from_row(row) if row else None

    def claim_workspace(
        self, task_id: str, *, holder: str, run_id: str | None = None
    ) -> bool:
        self.get_task(task_id)
        with self.tx():
            held = self.conn.execute(
                "SELECT run_id FROM reservations "
                "WHERE task_id = ? AND released_at IS NULL",
                (task_id,),
            ).fetchone()
            if held is not None:
                return run_id is not None and held["run_id"] == run_id
            self.conn.execute(
                "INSERT INTO reservations (id, task_id, run_id, holder, claimed_at)"
                " VALUES (?,?,?,?,?)",
                (new_id("rsv"), task_id, run_id, holder, self.now()),
            )
            self._event(
                "task", task_id, "reservation.claimed", holder=holder, run_id=run_id
            )
            return True

    def _release(self, task_id: str, run_id: str | None, reason: str) -> bool:
        """Inside a transaction. Releases the held row owned by `run_id`."""
        cur = self.conn.execute(
            "UPDATE reservations SET released_at = ?, release_reason = ? "
            "WHERE task_id = ? AND released_at IS NULL AND run_id IS ?",
            (self.now(), reason, task_id, run_id),
        )
        if cur.rowcount:
            self._event(
                "task", task_id, "reservation.released", reason=reason, run_id=run_id
            )
        return bool(cur.rowcount)

    def release_workspace(
        self, task_id: str, *, run_id: str | None, reason: str
    ) -> bool:
        with self.tx():
            return self._release(task_id, run_id, reason)
```

In `set_run_status`, after the UPDATE and before the `run.status` event:

```python
            if status in ("done", "stopped"):
                run = self.get_run(run_id)
                self._release(run.task_id, run_id, f"run {status}")
```

In `set_task_status`, inside the `with self.tx()` after the UPDATE:

```python
            if status in ("done", "cancelled"):
                held = self.held_reservation(task_id)
                if held is not None:
                    self._release(task_id, held.run_id, "task closed")
```

`create_run`: add keyword `bind_reservation: bool = False`; inside its transaction, before the events:

```python
            if bind_reservation:
                cur = self.conn.execute(
                    "UPDATE reservations SET run_id = ? WHERE task_id = ? "
                    "AND released_at IS NULL AND run_id IS NULL",
                    (run_id, task_id),
                )
                if cur.rowcount != 1:
                    raise NotFound(f"no unbound reservation for {task_id}")
                self._event("task", task_id, "reservation.bound", run_id=run_id)
```

(the raise rolls back the run insert: the whole `with self.tx()` unwinds.)

Reconcile:

```python
    def reconcile_reservations(self) -> list[str]:
        """Startup repair: free stale claims, give live runs their claim back."""
        touched: list[str] = []
        with self.tx():
            for r in self.conn.execute(
                "SELECT * FROM reservations WHERE released_at IS NULL"
            ).fetchall():
                run = (
                    self.conn.execute(
                        "SELECT status FROM runs WHERE id = ?", (r["run_id"],)
                    ).fetchone()
                    if r["run_id"]
                    else None
                )
                task = self.conn.execute(
                    "SELECT status FROM tasks WHERE id = ?", (r["task_id"],)
                ).fetchone()
                reason = None
                if r["run_id"] is None:
                    reason = "reconciled: claim never became a run"
                elif run is None or run["status"] in ("done", "stopped"):
                    reason = "reconciled: run ended"
                elif task["status"] in ("done", "cancelled"):
                    reason = "reconciled: task closed"
                if reason:
                    self._release(r["task_id"], r["run_id"], reason)
                    touched.append(r["task_id"])
            live = self.conn.execute(
                "SELECT id, task_id FROM runs WHERE status NOT IN ('done','stopped') "
                "ORDER BY rowid"
            ).fetchall()
            for run in live:
                task_id = run["task_id"]
                held = self.held_reservation(task_id)
                if held is None:
                    self.conn.execute(
                        "INSERT INTO reservations (id, task_id, run_id, holder,"
                        " claimed_at) VALUES (?,?,?,?,?)",
                        (new_id("rsv"), task_id, run["id"], "recovery", self.now()),
                    )
                    self._event("task", task_id, "reservation.claimed",
                                holder="recovery", run_id=run["id"])
                    touched.append(task_id)
                elif held.run_id != run["id"]:
                    self._event("task", task_id, "reservation.conflict",
                                holder_run=held.run_id, other_run=run["id"])
        return list(dict.fromkeys(touched))
```

Note the `elif`-branch conflict event fires on every reconcile for a legacy duplicate; acceptable (startup only). A task that is itself `done`/`cancelled` with a non-terminal (failed) run must not be adopted: add `AND task.status NOT IN ('done','cancelled')` by joining: change the `live` query to `... FROM runs r JOIN tasks t ON t.id = r.task_id WHERE r.status NOT IN ('done','stopped') AND t.status NOT IN ('done','cancelled') ORDER BY r.rowid` (select `r.id, r.task_id`).

- [ ] **Step 4: Run to verify pass**

Run: `cd switchboard && uv run pytest tests/test_reservations.py tests/test_migrations.py -q`
Expected: pass. Then `uv run pytest -q` - existing tests that call `create_run` directly are unaffected (default `bind_reservation=False`).

- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/core switchboard/tests/test_reservations.py
git commit -m "feat(switchboard): durable per-task workspace reservations in Core"
```

### Task 4: Reservations in RunManager (claim before start, release on end, recovery, competing starts)

**Files:**
- Modify: `switchboard/src/switchboard/core/runs.py` (`WorkspaceBusy`, `start_task`, `pump_queue`, `_deliver`, `recover`)
- Modify: `switchboard/src/switchboard/orchestrator/tools.py:248-262` (`_start` maps `WorkspaceBusy`)
- Test: `switchboard/tests/test_run_reservations.py`

**Interfaces:**
- Consumes (Task 3): `Core.claim_workspace`, `release_workspace`, `held_reservation`, `reconcile_reservations`, `create_run(..., bind_reservation=True)`.
- Produces: `class WorkspaceBusy(Exception)` in `core/runs.py` with `__init__(self, task_id: str, holder_run: str | None = None)` and attributes `task_id`, `holder_run`; `str(exc)` = `"task <id> already has a run in progress (<holder_run or 'starting'>)"`.
- Behavior contract:
  - `RunManager.start_task` claims the task's workspace first; claim lost -> `raise WorkspaceBusy`. No capacity -> the unbound claim is released, the task queued, `None` returned. `WorktreeError`/any exception before the run row exists -> the unbound claim is released and the exception propagates. After `create_run` the reservation is bound to the run.
  - `RunManager._deliver`, when it has to reopen a session (`runtime.resume`), first calls `claim_workspace(task_id, holder="resume", run_id=run.id)`; losing raises `WorkspaceBusy`, which the existing `except Exception` turns into a failed run (`crash`, detail `workspace busy: ...`), never a second writer.
  - `RunManager.pump_queue` treats `WorkspaceBusy` as "someone else started it": re-read the queue and continue; if the same task is still first in the queue, stop the pass (no spin) and leave it queued for the next tick.
  - `RunManager.recover` calls `core.reconcile_reservations()` before resuming anything.
  - Orchestrator `_start` returns `_error("task <id> already has a run in progress")` on `WorkspaceBusy`.

Failure modes written down first: API/pump/tool racing on one task while the runtime start is suspended (use a gated runtime so all three really interleave); no capacity must not leave a claim behind; worktree creation failure must not leave a claim behind; runtime start failure keeps the claim (the failed run is retryable) until stop/requeue; restart between claim and run creation; restart with a run still `starting` and no session; resume of an idle run whose reservation is held by a different run; pump loop spinning on a held-but-queued task.

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_run_reservations.py
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from switchboard.config import Config
from switchboard.core import capacity, worktrees
from switchboard.core.runs import RunManager, WorkspaceBusy
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.runtimes.fake import FakeRuntime
from tests.test_recovery import boot
from tests.test_worktrees import make_repo


class GatedRuntime(FakeRuntime):
    """start() parks on a gate, so concurrent starts interleave for real."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    async def start(self, spec, prompt) -> None:
        await self.gate.wait()
        await super().start(spec, prompt)


@pytest.fixture
def gated(tmp_path: Path, config: Config) -> SimpleNamespace:
    make_repo(config.repos[0].path)
    core = Core(connect(tmp_path / "g.db"))
    capacity.sync_accounts(core, config.accounts)
    runtime = GatedRuntime()
    manager = RunManager(core, config, {"claude": runtime})
    runtime.callbacks = manager
    return SimpleNamespace(core=core, manager=manager, runtime=runtime, config=config)


@pytest.mark.parametrize("pump_first", [True, False])
async def test_competing_starts_make_exactly_one_run(gated, pump_first: bool) -> None:
    core, manager, runtime = gated.core, gated.manager, gated.runtime
    task = core.create_task("T", "app", queued=True)
    starts = [asyncio.create_task(manager.start_task(task.id)) for _ in range(2)]
    pump = asyncio.create_task(manager.pump_queue())
    jobs = [pump, *starts] if pump_first else [*starts, pump]
    await asyncio.sleep(0.05)  # everyone has reached the gate or been refused
    runtime.gate.set()
    results = await asyncio.gather(*jobs, return_exceptions=True)
    assert [r for r in results if isinstance(r, Exception) and not
            isinstance(r, WorkspaceBusy)] == []
    assert len(core.list_runs(task_id=task.id)) == 1
    assert len(runtime.started) == 1
    assert len(list(gated.config.settings.worktree_root.iterdir())) == 1
    assert core.held_reservation(task.id) is not None


async def test_second_start_while_run_is_live_is_refused(harness) -> None:
    task = harness.core.create_task("T", "app")
    run = await harness.manager.start_task(task.id)
    with pytest.raises(WorkspaceBusy) as info:
        await harness.manager.start_task(task.id)
    assert info.value.holder_run == run.id
    assert len(harness.core.list_runs(task_id=task.id)) == 1


async def test_no_capacity_leaves_no_claim_and_queues(harness, config) -> None:
    config.settings.max_concurrent_runs = 1
    await harness.manager.start_task(harness.core.create_task("A", "app").id)
    second = harness.core.create_task("B", "app")
    assert await harness.manager.start_task(second.id) is None
    assert harness.core.held_reservation(second.id) is None
    assert harness.core.get_task(second.id).status == "queued"


async def test_worktree_failure_leaves_no_claim(harness, monkeypatch) -> None:
    def boom(*a, **k):
        raise worktrees.WorktreeError("no disk")

    monkeypatch.setattr(worktrees, "ensure_worktree", boom)
    task = harness.core.create_task("T", "app")
    with pytest.raises(worktrees.WorktreeError):
        await harness.manager.start_task(task.id)
    assert harness.core.held_reservation(task.id) is None
    assert harness.core.list_runs(task_id=task.id) == []


async def test_runtime_start_failure_keeps_claim_until_stop(harness) -> None:
    async def boom(spec, prompt):
        raise RuntimeError("cannot open session")

    harness.fake.start = boom
    task = harness.core.create_task("T", "app")
    run = await harness.manager.start_task(task.id)
    assert run is not None and run.status == "failed"
    assert harness.core.held_reservation(task.id) is not None  # retryable
    with pytest.raises(WorkspaceBusy):
        await harness.manager.start_task(task.id)
    await harness.manager.stop(run.id)
    assert harness.core.held_reservation(task.id) is None


async def test_stopped_run_frees_the_task_for_a_new_run(harness) -> None:
    task = harness.core.create_task("T", "app")
    first = await harness.manager.start_task(task.id)
    await harness.manager.stop(first.id)
    second = await harness.manager.start_task(task.id)
    assert second is not None and second.id != first.id


async def test_pump_does_not_spin_on_a_held_but_queued_task(harness) -> None:
    task = harness.core.create_task("T", "app", queued=True)
    harness.core.claim_workspace(task.id, holder="start")  # in-flight elsewhere
    started = await asyncio.wait_for(harness.manager.pump_queue(), timeout=2)
    assert started == []
    assert harness.core.get_task(task.id).status == "queued"


async def test_resume_with_a_lost_claim_fails_the_run_not_a_second_writer(
    harness,
) -> None:
    task = harness.core.create_task("T", "app")
    run = await harness.manager.start_task(task.id)
    harness.core.set_run_status(run.id, "idle")
    await harness.fake.close(run.id)  # session gone: send must reopen it
    other = harness.core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    harness.core.conn.execute(  # a different run now holds the workspace
        "UPDATE reservations SET run_id = ? WHERE task_id = ?", (other.id, task.id)
    )
    await harness.manager.send(run.id, "carry on")
    assert harness.core.get_run(run.id).status == "failed"
    assert harness.fake.resumed == []
    [q] = harness.core.pending_questions()
    assert "workspace busy" in q.body["detail"]


async def test_restart_between_claim_and_run_releases_and_pump_restarts(
    tmp_path: Path, config: Config
) -> None:
    make_repo(config.repos[0].path)
    db = tmp_path / "db.sqlite"
    core, manager, fake = boot(db, config)
    task = core.create_task("T", "app", queued=True)
    core.claim_workspace(task.id, holder="start")  # daemon died right here
    core2, manager2, fake2 = boot(db, config)
    await manager2.recover()
    assert core2.held_reservation(task.id) is None
    [run] = await manager2.pump_queue()
    assert run.task_id == task.id and len(fake2.started) == 1


async def test_restart_mid_start_run_without_session_fails_and_keeps_claim(
    tmp_path: Path, config: Config
) -> None:
    make_repo(config.repos[0].path)
    db = tmp_path / "db.sqlite"
    core, manager, _ = boot(db, config)
    task = core.create_task("T", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    core.claim_workspace(task.id, holder="start", run_id=run.id)
    core2, manager2, fake2 = boot(db, config)
    await manager2.recover()
    assert core2.get_run(run.id).status == "failed"
    assert core2.held_reservation(task.id) is not None
    with pytest.raises(WorkspaceBusy):
        await manager2.start_task(task.id)  # operator must retry/stop first
    await manager2.stop(run.id)
    assert core2.held_reservation(task.id) is None


async def test_recovery_reconciles_a_run_that_ended_without_release(
    tmp_path: Path, config: Config
) -> None:
    make_repo(config.repos[0].path)
    db = tmp_path / "db.sqlite"
    core, manager, _ = boot(db, config)
    task = core.create_task("T", "app")
    run = await manager.start_task(task.id)
    core.conn.execute("UPDATE runs SET status='stopped' WHERE id=?", (run.id,))
    core2, manager2, _ = boot(db, config)
    await manager2.recover()
    assert core2.held_reservation(task.id) is None


async def test_orchestrator_start_run_reports_a_busy_workspace(harness) -> None:
    tools = OrchestratorTools(harness.manager, lambda text: asyncio.sleep(0))
    task = harness.core.create_task("T", "app")
    harness.core.claim_workspace(task.id, holder="start")
    result = await tools._start(task.id)
    assert result["is_error"] is True
    assert "already has a run in progress" in result["content"][0]["text"]
```

- [ ] **Step 2: Run to verify failure**

Run: `cd switchboard && uv run pytest tests/test_run_reservations.py -q`
Expected: FAIL (`ImportError: cannot import name 'WorkspaceBusy'`).

- [ ] **Step 3: Implement**

`core/runs.py`:

```python
class WorkspaceBusy(Exception):
    """Another run, or a start still in flight, holds this task's workspace."""

    def __init__(self, task_id: str, holder_run: str | None = None) -> None:
        super().__init__(
            f"task {task_id} already has a run in progress ({holder_run or 'starting'})"
        )
        self.task_id = task_id
        self.holder_run = holder_run
```

`start_task` (replace the body up to the runtime start; keep the tail):

```python
        task = self.core.get_task(task_id)
        runtime = runtime or task.default_runtime
        if not self.core.claim_workspace(task_id, holder="start"):
            held = self.core.held_reservation(task_id)
            raise WorkspaceBusy(task_id, held.run_id if held else None)
        try:
            account = capacity.pick_account(self.core, runtime)
            if account is None or not capacity.has_global_slot(
                self.core, self.config.settings.max_concurrent_runs
            ):
                self.core.release_workspace(
                    task_id, run_id=None, reason="no capacity"
                )
                if task.status != "queued":
                    self.core.queue_task(task_id)
                return None
            repo = self.config.repo(task.repo)
            path, branch = worktrees.ensure_worktree(
                repo, self.config.settings.worktree_root, task.id
            )
            self.core.set_task_worktree(task.id, str(path), branch)
            run = self.core.create_run(
                task.id, runtime, role, account, str(path), branch,
                bind_reservation=True,
            )
        except BaseException:
            # Unbound claims only: a bound reservation belongs to its run.
            self.core.release_workspace(task_id, run_id=None, reason="start aborted")
            raise
        self.core.set_run_status(run.id, "running")
        run = self.core.get_run(run.id)
        try:
            await self.runtimes[runtime].start(
                self._spec(run), prompt or build_prompt(task)
            )
        except Exception as exc:  # runtime could not open a session
            await self.failed(run.id, "crash", str(exc))
        return self.core.get_run(run.id)
```

`pump_queue` loop body:

```python
                try:
                    run = await self.start_task(task.id)
                except worktrees.WorktreeError as exc:
                    await self._park(task.id, str(exc))
                    continue
                except WorkspaceBusy:
                    # Started elsewhere (API, orchestrator) between our read
                    # and our claim. Still queued and held: leave it, no spin.
                    again = capacity.next_queued_task(self.core)
                    if again is not None and again.id == task.id:
                        break
                    continue
```

`_deliver`, in the resume branch just before `await runtime.resume(...)`:

```python
            if not self.core.claim_workspace(
                run.task_id, holder="resume", run_id=run.id
            ):
                held = self.core.held_reservation(run.task_id)
                raise WorkspaceBusy(run.task_id, held.run_id if held else None)
```

(the exception message becomes `failure_prefix + "task ... already has a run in progress"`; the test asserts the substring `workspace busy`, so raise `RuntimeError(f"workspace busy: {WorkspaceBusy(...)}")` instead, i.e. `raise WorkspaceBusy(...)` is caught by `except Exception` and `str(exc)` lacks the phrase: use `failure_prefix + "workspace busy: " + str(exc)` only for this exception by catching it explicitly: `except WorkspaceBusy as exc: await self.failed(run.id, "crash", f"{failure_prefix}workspace busy: {exc}")` placed before the generic `except Exception`.)

`recover` first line: `self.core.reconcile_reservations()`.

`orchestrator/tools.py` `_start`:

```python
        except WorkspaceBusy as exc:
            return _error(str(exc))
```
with `from switchboard.core.runs import WorkspaceBusy` (check the existing import list; `RunClosed` is already imported from there).

- [ ] **Step 4: Run to verify pass, then the whole suite**

Run: `cd switchboard && uv run pytest tests/test_run_reservations.py -q` -> pass.
Run: `uv run pytest -q`. Expected: everything passes except possibly existing tests that start a second run on a task whose first run is `failed`/`idle` (now `WorkspaceBusy`). For each such failure, stop the first run (`await manager.stop(run.id)`) before the second `start_task`; do not weaken the new behavior.

- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/core/runs.py switchboard/src/switchboard/orchestrator/tools.py switchboard/tests
git commit -m "feat(switchboard): claim the task workspace before any runtime start; reconcile on restart"
```

### Task 5: Codex JSON-RPC client and the scripted fake app-server

**Files:**
- Create: `switchboard/src/switchboard/runtimes/codex_rpc.py`
- Create: `switchboard/tests/fakes/__init__.py` (empty), `switchboard/tests/fakes/fake_codex_app_server.py`, `switchboard/tests/fakes/fake_codex.py`
- Test: `switchboard/tests/test_codex_rpc.py`

**Protocol facts (verified against the codex-cli 0.159.3 generated schema and Harness `codex_rpc.py`).** Transport `codex app-server --listen stdio://`: one JSON object per line, **no `"jsonrpc"` field**. Client sends `initialize {clientInfo:{name,title,version}}`, waits for the result, then sends the notification `initialized {}`. Requests are `{id, method, params}`, responses `{id, result}` or `{id, error:{code,message}}`. The server may send *requests* (`{id, method, params}`) that need a reply: `item/commandExecution/requestApproval`, `item/fileChange/requestApproval`, `item/permissions/requestApproval`, `item/tool/requestUserInput`, `item/tool/call`, `mcpServer/elicitation/request`, `account/chatgptAuthTokens/refresh`, `attestation/generate`, legacy `applyPatchApproval`/`execCommandApproval`. Everything else from the server is a notification (`{method, params}`).

**Interfaces:**
- Produces (`runtimes/codex_rpc.py`):

```python
class CodexUnavailable(Exception): ...            # process gone / not startable / protocol violation
class CodexRpcError(Exception):                    # JSON-RPC error object
    code: int; message: str
    def __init__(self, code: int, message: str) -> None: ...

METHOD_NOT_FOUND = -32601
Notify = Callable[[str, dict[str, Any]], Awaitable[None]]       # (method, params)
Serve = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]  # server request -> result; raise CodexRpcError for an error reply
Exited = Callable[[str], Awaitable[None]]                         # reason, once, never after a deliberate close()

class CodexConnection:
    def __init__(self, command: Sequence[str], env: Mapping[str, str], cwd: Path, *,
                 on_notification: Notify, on_request: Serve, on_exit: Exited,
                 handshake_timeout: float = 20.0) -> None: ...
    async def start(self) -> None                  # spawn + initialize + initialized
    async def request(self, method: str, params: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]
    async def close(self, grace: float = 3.0) -> None   # idempotent; EOF on stdin, then terminate, then kill
    @property
    def alive(self) -> bool
```
- The child gets exactly `env` (never `os.environ`), its own session, `limit` 4 MiB per line.
- Notifications are delivered in order, one at a time, from their own task; server requests run in their own tasks (an approval waiting on the operator never blocks notifications); a notification handler may call `close()` safely (the connection never awaits itself).
- Produces test helpers (`tests/fakes/fake_codex.py`): `FakeCodex(tmp_path, script: dict)` with `.command: list[str]`, `.env: dict[str, str]`, `.records() -> list[dict]` (JSONL log written by the fake: `{"recv": <message>}`, `{"env_keys": [...]}`, `{"reply": <name>, "message": <response to a server request>}`), `.received(method) -> list[dict]` (params of each received request/notification of that method).

**Fake app-server script format** (JSON, written by `FakeCodex` to `FAKE_CODEX_SCRIPT`): `{"turns": [[step, ...], ...], "resume_error": str|null, "thread_start_error": str|null, "ignore_eof": bool, "initialize_delay": float}`. Each `turn/start` consumes the next list; an exhausted list completes the turn. Steps: `{"notify": method, "params": {...}}`; `{"request": method, "params": {...}, "name": label}` (sends a server request, blocks for the client's reply, logs it); `{"sleep": seconds}`; `{"wait_interrupt": true}`; `{"raw": "<line>"}` (written verbatim, e.g. garbage); `{"exit": code}`; `{"complete": {"status": "completed|failed|interrupted", "error": {...}|null}}` (emits `turn/completed`). Strings `"$thread"` / `"$turn"` / `"$cwd"` anywhere in params are replaced with the live ids and the process working directory. A script may instead be `{"launches": [script, ...]}`: the Nth launched process (counted in `<log>.launches`) uses `launches[N-1]` (the last one repeats), which lets one `FakeCodex` serve several runs and restarts.

- [ ] **Step 1: Write the fake app-server and helper** (test support, written before the client; the client tests below drive it)

```python
# switchboard/tests/fakes/fake_codex_app_server.py
"""A scripted stand-in for `codex app-server --listen stdio://` (stdlib only)."""
import json
import os
import sys
import time

RAW = json.load(open(os.environ["FAKE_CODEX_SCRIPT"]))
launch = 1
if "launches" in RAW:  # one script per process launch, in launch order
    counter = os.environ["FAKE_CODEX_LOG"] + ".launches"
    with open(counter, "a") as fh:
        fh.write("x")
    launch = os.stat(counter).st_size  # 1-based launch number
    SCRIPT = RAW["launches"][min(launch, len(RAW["launches"])) - 1]
else:
    SCRIPT = RAW
LOG = open(os.environ["FAKE_CODEX_LOG"], "a", buffering=1)
state = {"thread": None, "turn": 0, "interrupted": False, "server_id": 1000,
         "turn_index": 0}


def log(record: dict) -> None:
    LOG.write(json.dumps(record) + "\n")


def send(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def read_message() -> dict | None:
    line = sys.stdin.readline()
    if not line:
        return None
    message = json.loads(line)
    log({"recv": message})
    return message


def subst(value):
    if value == "$cwd":
        return os.getcwd()
    if value == "$thread":
        return state["thread"]
    if value == "$turn":
        return f"turn_{state['turn']}"
    if isinstance(value, dict):
        return {k: subst(v) for k, v in value.items()}
    if isinstance(value, list):
        return [subst(v) for v in value]
    return value


def reply(message: dict, result: dict | None = None, error: str | None = None) -> None:
    if error is not None:
        send({"id": message["id"], "error": {"code": -32000, "message": error}})
    else:
        send({"id": message["id"], "result": result or {}})


def handle(message: dict) -> None:
    method = message.get("method")
    if "id" not in message or method is None:
        return  # notification or a response nobody waits for
    if method == "initialize":
        time.sleep(SCRIPT.get("initialize_delay", 0))
        log({"env_keys": sorted(os.environ), "codex_home": os.environ.get("CODEX_HOME")})
        reply(message, {"userAgent": "fake-codex/0.0",
                        "codexHome": os.environ.get("CODEX_HOME", "")})
    elif method == "thread/start":
        if SCRIPT.get("thread_start_error"):
            return reply(message, error=SCRIPT["thread_start_error"])
        state["thread"] = f"thr_fake_{launch}"
        reply(message, {"thread": {"id": state["thread"]}, "model": "fake"})
    elif method == "thread/resume":
        if SCRIPT.get("resume_error"):
            return reply(message, error=SCRIPT["resume_error"])
        state["thread"] = message["params"]["threadId"]
        reply(message, {"thread": {"id": state["thread"]}, "model": "fake"})
    elif method == "turn/start":
        state["turn"] += 1
        state["interrupted"] = False
        reply(message, {"turn": {"id": f"turn_{state['turn']}",
                                 "status": "inProgress", "items": []}})
        turns = SCRIPT.get("turns", [])
        steps = turns[state["turn_index"]] if state["turn_index"] < len(turns) else []
        state["turn_index"] += 1
        run_steps(steps)
    elif method == "turn/interrupt":
        state["interrupted"] = True
        reply(message, {})
    else:
        send({"id": message["id"], "error": {"code": -32601, "message": method}})


def complete(spec: dict | None) -> None:
    spec = spec or {}
    turn = {"id": f"turn_{state['turn']}", "status": spec.get("status", "completed"),
            "items": [], "error": spec.get("error")}
    send({"method": "turn/completed",
          "params": {"threadId": state["thread"], "turn": turn}})


def run_steps(steps: list) -> None:
    done = False
    for step in steps:
        if "notify" in step:
            send({"method": step["notify"], "params": subst(step.get("params", {}))})
        elif "request" in step:
            state["server_id"] += 1
            rid = state["server_id"]
            send({"id": rid, "method": step["request"],
                  "params": subst(step.get("params", {}))})
            while (msg := read_message()) is not None:
                if msg.get("id") == rid and "method" not in msg:
                    log({"reply": step.get("name", step["request"]), "message": msg})
                    break
                handle(msg)
        elif "sleep" in step:
            time.sleep(step["sleep"])
        elif step.get("wait_interrupt"):
            while not state["interrupted"] and (msg := read_message()) is not None:
                handle(msg)
        elif "raw" in step:
            sys.stdout.write(step["raw"] + "\n")
            sys.stdout.flush()
        elif "exit" in step:
            sys.stdout.flush()
            os._exit(step["exit"])
        elif "complete" in step:
            complete(step["complete"])
            done = True
    if not done:
        complete(None)


while (incoming := read_message()) is not None:
    handle(incoming)
if SCRIPT.get("ignore_eof"):
    time.sleep(3600)
```

```python
# switchboard/tests/fakes/fake_codex.py
import json
import os
import sys
from pathlib import Path
from typing import Any

SERVER = Path(__file__).with_name("fake_codex_app_server.py")


class FakeCodex:
    """Command + env that launch the scripted app-server as a real subprocess."""

    def __init__(self, tmp_path: Path, script: dict[str, Any] | None = None) -> None:
        self.script_path = tmp_path / "fake_codex_script.json"
        self.log_path = tmp_path / "fake_codex.log"
        self.script_path.write_text(json.dumps(script or {}))
        self.log_path.write_text("")
        self.command = [sys.executable, str(SERVER)]
        self.env = {
            "PATH": os.environ.get("PATH", ""),
            "FAKE_CODEX_SCRIPT": str(self.script_path),
            "FAKE_CODEX_LOG": str(self.log_path),
        }

    def records(self) -> list[dict[str, Any]]:
        lines = self.log_path.read_text().splitlines()
        return [json.loads(line) for line in lines if line]

    def received(self, method: str) -> list[dict[str, Any]]:
        return [
            r["recv"].get("params", {})
            for r in self.records()
            if r.get("recv", {}).get("method") == method
        ]
```

- [ ] **Step 2: Write the failing client tests**

```python
# switchboard/tests/test_codex_rpc.py
import asyncio
import os
from pathlib import Path
from typing import Any

import pytest

from switchboard.runtimes.codex_rpc import (
    METHOD_NOT_FOUND,
    CodexConnection,
    CodexRpcError,
    CodexUnavailable,
)
from tests.fakes.fake_codex import FakeCodex


class Sink:
    def __init__(self) -> None:
        self.notes: list[tuple[str, dict[str, Any]]] = []
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.exits: list[str] = []
        self.serve = self._ok

    async def on_notification(self, method: str, params: dict[str, Any]) -> None:
        self.notes.append((method, params))

    async def on_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.requests.append((method, params))
        return await self.serve(method, params)

    async def on_exit(self, reason: str) -> None:
        self.exits.append(reason)

    @staticmethod
    async def _ok(method: str, params: dict[str, Any]) -> dict[str, Any]:
        return {"decision": "accept"}


def connect(tmp_path: Path, script: dict[str, Any], sink: Sink, **kw) -> tuple:
    fake = FakeCodex(tmp_path, script)
    conn = CodexConnection(
        fake.command, fake.env, tmp_path,
        on_notification=sink.on_notification, on_request=sink.on_request,
        on_exit=sink.on_exit, **kw,
    )
    return fake, conn


async def test_handshake_then_request_roundtrip(tmp_path: Path) -> None:
    sink = Sink()
    fake, conn = connect(tmp_path, {}, sink)
    await conn.start()
    try:
        result = await conn.request("thread/start", {"cwd": str(tmp_path)})
        assert result["thread"]["id"] == "thr_fake_1"
    finally:
        await conn.close()
    methods = [r["recv"]["method"] for r in fake.records() if "recv" in r]
    assert methods[:3] == ["initialize", "initialized", "thread/start"]
    init = fake.received("initialize")[0]
    assert init["clientInfo"]["name"] == "switchboard"
    assert "jsonrpc" not in [r for r in fake.records() if "recv" in r][0]["recv"]


async def test_child_gets_only_the_given_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SWITCHBOARD_TELEGRAM_TOKEN", "leak-me")
    sink = Sink()
    fake, conn = connect(tmp_path, {}, sink)
    await conn.start()
    await conn.close()
    [keys] = [r["env_keys"] for r in fake.records() if "env_keys" in r]
    assert "SWITCHBOARD_TELEGRAM_TOKEN" not in keys and "FAKE_CODEX_LOG" in keys


async def test_error_response_raises_codex_rpc_error(tmp_path: Path) -> None:
    sink = Sink()
    _, conn = connect(tmp_path, {"thread_start_error": "boom"}, sink)
    await conn.start()
    try:
        with pytest.raises(CodexRpcError, match="boom"):
            await conn.request("thread/start", {})
    finally:
        await conn.close()


async def test_notifications_arrive_in_order_then_exit_is_reported_once(
    tmp_path: Path,
) -> None:
    script = {"turns": [[
        {"notify": "item/agentMessage/delta", "params": {"n": 1}},
        {"notify": "weird/unknown", "params": {}},
        {"notify": "item/agentMessage/delta", "params": {"n": 2}},
        {"exit": 3},
    ]]}
    sink = Sink()
    _, conn = connect(tmp_path, script, sink)
    await conn.start()
    await conn.request("thread/start", {})
    await conn.request("turn/start", {"threadId": "thr_fake_1", "input": []})
    for _ in range(100):
        if sink.exits:
            break
        await asyncio.sleep(0.02)
    assert [m for m, _ in sink.notes] == [
        "item/agentMessage/delta", "weird/unknown", "item/agentMessage/delta"
    ]
    assert len(sink.exits) == 1 and "exited with code 3" in sink.exits[0]
    with pytest.raises(CodexUnavailable):
        await conn.request("thread/start", {})
    await conn.close()
    assert len(sink.exits) == 1  # close() after a crash does not report again


async def test_eof_while_a_request_is_pending_fails_it(tmp_path: Path) -> None:
    sink = Sink()
    script = {"turns": [[{"sleep": 0.3}, {"exit": 9}]]}  # dies without reading more
    _, conn = connect(tmp_path, script, sink)
    await conn.start()
    await conn.request("thread/start", {})
    await conn.request("turn/start", {"threadId": "thr_fake_1", "input": []})
    with pytest.raises(CodexUnavailable, match="code 9"):
        await conn.request("thread/resume", {"threadId": "x"}, timeout=10)
    await conn.close()


async def test_server_request_gets_the_handlers_result_or_an_error(
    tmp_path: Path,
) -> None:
    script = {"turns": [[
        {"request": "item/commandExecution/requestApproval",
         "params": {"command": "ls"}, "name": "first"},
        {"request": "item/tool/call", "params": {"tool": "x"}, "name": "second"},
    ]]}
    sink = Sink()

    async def serve(method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "item/tool/call":
            raise CodexRpcError(METHOD_NOT_FOUND, "no dynamic tools")
        return {"decision": "accept"}

    sink.serve = serve
    fake, conn = connect(tmp_path, script, sink)
    await conn.start()
    await conn.request("thread/start", {})
    await conn.request("turn/start", {"threadId": "thr_fake_1", "input": []})
    for _ in range(100):
        if len([r for r in fake.records() if "reply" in r]) == 2:
            break
        await asyncio.sleep(0.02)
    await conn.close()
    replies = {r["reply"]: r["message"] for r in fake.records() if "reply" in r}
    assert replies["first"]["result"] == {"decision": "accept"}
    assert replies["second"]["error"]["code"] == METHOD_NOT_FOUND


async def test_a_waiting_approval_does_not_block_notifications(tmp_path: Path) -> None:
    script = {"turns": [[
        {"notify": "item/agentMessage/delta", "params": {"n": 1}},
        {"request": "item/commandExecution/requestApproval", "params": {}},
    ]]}
    sink = Sink()
    release = asyncio.Event()

    async def slow(method: str, params: dict[str, Any]) -> dict[str, Any]:
        await release.wait()
        return {"decision": "accept"}

    sink.serve = slow
    fake, conn = connect(tmp_path, script, sink)
    await conn.start()
    await conn.request("thread/start", {})
    await conn.request("turn/start", {"threadId": "thr_fake_1", "input": []})
    for _ in range(100):
        if sink.requests and sink.notes:
            break
        await asyncio.sleep(0.02)
    assert sink.notes and sink.requests  # note delivered while approval is open
    release.set()
    await conn.close()


@pytest.mark.parametrize("line", ["this is not json", "[1, 2]", '{"id": "x", "result": {}}'])
async def test_protocol_violations_fail_closed(tmp_path: Path, line: str) -> None:
    sink = Sink()
    _, conn = connect(tmp_path, {"turns": [[{"raw": line}]]}, sink)
    await conn.start()
    await conn.request("thread/start", {})
    await conn.request("turn/start", {"threadId": "thr_fake_1", "input": []})
    for _ in range(100):
        if sink.exits:
            break
        await asyncio.sleep(0.02)
    assert sink.exits and "protocol violation" in sink.exits[0]
    assert conn.alive is False
    await conn.close()


async def test_request_timeout_and_close_kills_a_child_that_ignores_eof(
    tmp_path: Path,
) -> None:
    sink = Sink()
    _, conn = connect(tmp_path, {"ignore_eof": True, "turns": [[{"sleep": 30}]]}, sink)
    await conn.start()
    await conn.request("thread/start", {})
    await conn.request("turn/start", {"threadId": "thr_fake_1", "input": []})
    with pytest.raises(TimeoutError):
        await conn.request("thread/resume", {"threadId": "x"}, timeout=0.2)
    await asyncio.wait_for(conn.close(grace=0.3), timeout=5)
    assert conn.alive is False
    await conn.close()  # idempotent


async def test_missing_binary_is_codex_unavailable(tmp_path: Path) -> None:
    sink = Sink()
    conn = CodexConnection(
        [str(tmp_path / "no-such-codex")], {}, tmp_path,
        on_notification=sink.on_notification, on_request=sink.on_request,
        on_exit=sink.on_exit,
    )
    with pytest.raises(CodexUnavailable, match="cannot start"):
        await conn.start()


async def test_handshake_timeout(tmp_path: Path) -> None:
    sink = Sink()
    _, conn = connect(tmp_path, {"initialize_delay": 5}, sink, handshake_timeout=0.3)
    with pytest.raises(TimeoutError):
        await conn.start()
    assert conn.alive is False
```

- [ ] **Step 3: Run to verify failure**

Run: `cd switchboard && uv run pytest tests/test_codex_rpc.py -q`
Expected: collection error `ModuleNotFoundError: switchboard.runtimes.codex_rpc`.

- [ ] **Step 4: Implement `runtimes/codex_rpc.py`**

```python
"""Codex app-server JSON-RPC over stdio: newline-delimited JSON, no "jsonrpc" key."""

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from switchboard.activity import redact

log = logging.getLogger(__name__)

MAX_LINE_BYTES = 4 * 1024 * 1024
METHOD_NOT_FOUND = -32601
INTERNAL_ERROR = -32603
CLIENT_INFO = {"name": "switchboard", "title": "Switchboard", "version": "0.1.0"}
STDERR_TAIL = 1000

Notify = Callable[[str, dict[str, Any]], Awaitable[None]]
Serve = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
Exited = Callable[[str], Awaitable[None]]


class CodexUnavailable(Exception):
    pass


class CodexRpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class CodexConnection:
    def __init__(
        self,
        command: Sequence[str],
        env: Mapping[str, str],
        cwd: Path,
        *,
        on_notification: Notify,
        on_request: Serve,
        on_exit: Exited,
        handshake_timeout: float = 20.0,
    ) -> None:
        self._command, self._env, self._cwd = list(command), dict(env), cwd
        self._on_notification, self._on_request = on_notification, on_request
        self._on_exit, self._handshake_timeout = on_exit, handshake_timeout
        self._proc: asyncio.subprocess.Process | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_id = 0
        self._queue: asyncio.Queue[tuple[str, Any, Any]] = asyncio.Queue()
        self._serving: set[asyncio.Task[None]] = set()
        self._tasks: list[asyncio.Task[None]] = []
        self._failure: str | None = None
        self._closed = False
        self._stderr = bytearray()

    @property
    def alive(self) -> bool:
        return self._failure is None and not self._closed and self._proc is not None

    async def start(self) -> None:
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self._command, env=self._env, cwd=self._cwd,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, start_new_session=True,
                limit=MAX_LINE_BYTES,
            )
        except OSError as exc:
            raise CodexUnavailable(f"cannot start codex: {exc}") from exc
        self._tasks = [
            asyncio.create_task(self._read_loop(self._proc)),
            asyncio.create_task(self._drain_stderr(self._proc)),
            asyncio.create_task(self._notifier()),
        ]
        try:
            await self.request(
                "initialize", {"clientInfo": CLIENT_INFO}, self._handshake_timeout
            )
            self._write({"method": "initialized", "params": {}})
        except BaseException:
            await self.close(grace=0.2)
            raise

    async def request(
        self, method: str, params: dict[str, Any], timeout: float = 60.0
    ) -> dict[str, Any]:
        if self._failure is not None or self._closed:
            raise CodexUnavailable(self._failure or "connection closed")
        self._next_id += 1
        request_id = self._next_id
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            self._write({"id": request_id, "method": method, "params": params})
            response = await asyncio.wait_for(future, timeout)
        finally:
            self._pending.pop(request_id, None)
        if "error" in response:
            err = response["error"]
            raise CodexRpcError(int(err.get("code", INTERNAL_ERROR)), str(err.get("message", "")))
        return response.get("result") or {}

    def _write(self, message: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdin.is_closing():
            raise CodexUnavailable(self._failure or "codex stdin is closed")
        try:
            proc.stdin.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
        except (OSError, RuntimeError) as exc:
            raise CodexUnavailable(f"cannot write to codex: {exc}") from exc

    def _tail(self) -> str:
        text = redact(self._stderr.decode(errors="replace")).strip()
        return f": {text}" if text else ""

    def _fail(self, reason: str) -> None:
        if self._failure is not None:
            return
        self._failure = reason
        for future in self._pending.values():
            if not future.done():
                future.set_exception(CodexUnavailable(reason))
        self._queue.put_nowait(("exit", reason, None))

    def _fail_closed(self, reason: str) -> None:
        self._fail(reason)
        if self._proc is not None:
            with contextlib.suppress(ProcessLookupError):
                self._proc.kill()

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr
        while chunk := await proc.stderr.read(4096):
            self._stderr = (self._stderr + chunk)[-STDERR_TAIL:]

    async def _read_loop(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout
        try:
            while True:
                try:
                    line = await proc.stdout.readline()
                except (ValueError, asyncio.LimitOverrunError):
                    return self._fail_closed("protocol violation: oversized line")
                if not line:
                    code = await proc.wait()
                    return self._fail(
                        f"codex app-server exited with code {code}{self._tail()}"
                    )
                try:
                    message = json.loads(line)
                    self._dispatch(message)
                except ValueError as exc:
                    return self._fail_closed(f"protocol violation: {exc}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._fail_closed(f"protocol violation: {exc!r}")

    def _dispatch(self, message: Any) -> None:
        if not isinstance(message, dict):
            raise ValueError("message is not an object")
        method, ident = message.get("method"), message.get("id")
        if method is not None and ident is not None:
            task = asyncio.create_task(self._serve(ident, str(method), message.get("params") or {}))
            self._serving.add(task)
            task.add_done_callback(self._serving.discard)
        elif method is not None:
            self._queue.put_nowait(("note", str(method), message.get("params") or {}))
        elif type(ident) is int and ("result" in message) != ("error" in message):
            future = self._pending.get(ident)
            if future is not None and not future.done():
                future.set_result(message)
        else:
            raise ValueError("unrecognised message")

    async def _notifier(self) -> None:
        while True:
            kind, a, b = await self._queue.get()
            if kind == "exit":
                if not self._closed:
                    try:
                        await self._on_exit(a)
                    except Exception:
                        log.exception("codex exit handler failed")
                return
            try:
                await self._on_notification(a, b)
            except Exception:
                log.exception("handling codex notification %s failed", a)

    async def _serve(self, ident: Any, method: str, params: dict[str, Any]) -> None:
        try:
            reply: dict[str, Any] = {"id": ident, "result": await self._on_request(method, params)}
        except CodexRpcError as exc:
            reply = {"id": ident, "error": {"code": exc.code, "message": exc.message}}
        except asyncio.CancelledError:
            raise  # closing: nobody is listening for a reply
        except Exception as exc:
            log.exception("serving codex request %s failed", method)
            reply = {"id": ident, "error": {"code": INTERNAL_ERROR, "message": type(exc).__name__}}
        with contextlib.suppress(CodexUnavailable):
            self._write(reply)

    async def close(self, grace: float = 3.0) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        for future in self._pending.values():
            if not future.done():
                future.set_exception(CodexUnavailable("connection closed"))
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(Exception):
                proc.stdin.close()  # EOF is the polite shutdown
            try:
                await asyncio.wait_for(proc.wait(), grace)
            except TimeoutError:
                for stop in (proc.terminate, proc.kill):
                    with contextlib.suppress(ProcessLookupError):
                        stop()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(proc.wait(), grace)
                        break
        # close() can be reached from inside the notifier (exit -> failed ->
        # close): never cancel or await the task we are running in.
        me = asyncio.current_task()
        for task in [*self._tasks, *self._serving]:
            if task is not me:
                task.cancel()
        await asyncio.gather(
            *(t for t in [*self._tasks, *self._serving] if t is not me),
            return_exceptions=True,
        )
```

Ruff will want these long lines wrapped (88 cols): run `uv run ruff format src/switchboard/runtimes/codex_rpc.py tests/test_codex_rpc.py tests/fakes` after writing.

- [ ] **Step 5: Run to verify pass**

Run: `cd switchboard && uv run pytest tests/test_codex_rpc.py -q`
Expected: all pass in a few seconds (the kill test waits at most the 0.3 s grace). If a test hangs it is a bug in `close()` or the fake: run with the shell tool's own timeout (macOS has no `timeout` binary) and `-x`.

- [ ] **Step 6: Commit**

```bash
git add switchboard/src/switchboard/runtimes/codex_rpc.py switchboard/tests/fakes switchboard/tests/test_codex_rpc.py
git commit -m "feat(switchboard): Codex app-server JSON-RPC client and scripted fake server"
```

### Task 6: CodexRuntime behind WorkerRuntime

**Files:**
- Create: `switchboard/src/switchboard/runtimes/codex.py`
- Test: `switchboard/tests/test_codex_runtime.py`

**Interfaces:**
- Consumes: `CodexConnection`, `CodexRpcError`, `METHOD_NOT_FOUND` (Task 5); `RunSpec` (Task 2: `runtime`, `model`, `effort`, `instructions`, `git_dir`, `session_id`, `config_dir`, `auto_allow_commands`); `policy.is_auto_allowed`, `policy.is_path_inside`; `RunClosed` (`core/runs.py`); `RuntimeCallbacks` (unchanged protocol).
- Produces:

```python
class CodexRuntime:                                   # satisfies WorkerRuntime
    callbacks: RuntimeCallbacks | None
    def __init__(self, cli: Sequence[str], env_for: Callable[[Path], Mapping[str, str]]) -> None
        # cli: argv prefix, e.g. ["/usr/local/libexec/switchboard/codex-worker-cli"] or ["codex"];
        #      the runtime appends ["app-server", "--listen", "stdio://"].
        # env_for(config_dir): the COMPLETE child environment (Task 7 provides codex_env).
    async def start(self, spec: RunSpec, prompt: str) -> None
    async def resume(self, spec: RunSpec, prompt: str) -> None      # thread/resume when spec.session_id, else thread/start
    async def send(self, run_id: str, text: str, mode: Literal["queue", "interrupt"]) -> None
    async def interrupt(self, run_id: str) -> None
    async def close(self, run_id: str) -> None
    def has_session(self, run_id: str) -> bool

def error_kind(error: dict[str, Any] | None) -> str      # "rate_limit" | "auth" | "crash"
def unwrap_shell(command: str) -> str                    # `bash -lc "x"` -> `x` (exactly that shape only)
```

**Normalization contract (verified against the generated schema):**

| Codex | Switchboard callback |
|---|---|
| `thread/start`/`thread/resume` result `thread.id` | `session_started(run_id, thread_id)` (persisted as `runs.session_id`) |
| any notification | `activity(run_id)` first |
| `item/started` `commandExecution` / `fileChange` / `mcpToolCall` / `webSearch` | `tool_use(run_id, "Bash"/"Edit"/"mcp__<server>__<tool>"/"WebSearch", input)` (summaries come from `switchboard.activity`, so they are redacted); the item is remembered by id |
| `item/completed` `agentMessage` | `message(run_id, item.text)`; remembered as the turn summary |
| `error` with `willRetry: false` | remembered for the next `turn/completed` |
| `turn/completed` `completed` | next queued follow-up starts a turn, else `turn_finished(run_id, last agent text)` |
| `turn/completed` `interrupted` | next queued follow-up, else `turn_finished(run_id, "Interrupted.")` |
| `turn/completed` `failed` | `failed(run_id, error_kind(error), message)`: `usageLimitExceeded`/`rateLimitExceeded` or HTTP 429 -> `rate_limit`; `unauthorized` or 401/403 -> `auth`; else `crash` |
| child exit / protocol violation | `failed(run_id, "crash", reason)` and the session is dropped |
| server request `item/commandExecution/requestApproval` | auto `accept` when `is_auto_allowed("Bash", {command: unwrap_shell(command)}, cwd, commands)` and `cwd` is inside the worktree and there is no `networkApprovalContext`; else `question(run_id, "permission", {tool: "Bash", input: {command, cwd}, title})`; allow -> `accept`, deny -> `decline`, run stopped -> `cancel` |
| `item/fileChange/requestApproval` | paths come from the remembered `fileChange` item (the request itself carries none); auto `accept` only if every path passes `is_auto_allowed("Edit", ...)` and `grantRoot` is null; unknown item or any other case -> `permission` question; same decisions |
| `item/tool/requestUserInput` | `question(run_id, "decision", {questions: [{header, question, options, multiSelect: false}]})`; answers returned as `{answers: {<id>: {answers: [label]}}}`; `isSecret` questions are never routed to a human channel (empty answer) |
| `item/permissions/requestApproval` | answered `{permissions: {}}` (nothing granted) with a `message` note; sandbox widening is never granted in M3a |
| `item/tool/call` (dynamic tools) | JSON-RPC error `-32601` |
| `mcpServer/elicitation/request` | `{action: "decline"}` |
| anything else (legacy approvals, token refresh, attestation) | JSON-RPC error `-32601` |

Sandbox/approval parameters on every thread and turn: `approvalPolicy: "on-request"`, thread `sandbox: "workspace-write"`, turn `sandboxPolicy: {type: "workspaceWrite", writableRoots: [<worktree>, <repo .git>], networkAccess: false}`, `cwd` = the worktree, `developerInstructions` = `spec.instructions` when non-empty. Queued follow-ups (`send(..., "queue")` during a turn) start as the next turn after completion without an intermediate `turn_finished`; `mode="interrupt"` puts the text first in the queue and sends `turn/interrupt`.

Failure modes written down first: child dies / garbage mid-turn; unknown notification; unknown server request (agent would wait forever); approval while the run is stopped; shell-wrapped auto-allow commands (`bash -lc "uv run pytest"` must behave like the plain command, and `bash -lc "uv run pytest; rm -rf ~"` must not); approval cwd or file path outside the worktree or inside `.git`/`.claude`; follow-up sent mid-turn (queue vs interrupt) producing a premature "idle"; resume with a thread the server no longer has.

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_codex_runtime.py
import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from switchboard.core.runs import RunClosed
from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.codex import CodexRuntime, error_kind, unwrap_shell
from switchboard.runtimes.codex_rpc import CodexRpcError
from tests.fakes.fake_codex import FakeCodex


class Callbacks:
    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []
        self.answers: list[dict[str, Any]] = []  # replies to question(), in order
        self.raise_closed = False
        self.hang = False

    async def activity(self, run_id): ...
    async def session_started(self, run_id, sid): self.events.append(("session", sid))
    async def message(self, run_id, text): self.events.append(("message", text))
    async def tool_use(self, run_id, tool, tool_input):
        self.events.append(("tool", tool, tool_input))
    async def turn_finished(self, run_id, summary):
        self.events.append(("finished", summary))
    async def failed(self, run_id, kind, detail):
        self.events.append(("failed", kind, detail))

    async def question(self, run_id, kind, body):
        self.events.append(("question", kind, body))
        if self.raise_closed:
            raise RunClosed(run_id)
        if self.hang:
            await asyncio.Event().wait()
        return self.answers.pop(0)

    def kinds(self, name: str) -> list[tuple[Any, ...]]:
        return [e for e in self.events if e[0] == name]


def make(tmp_path: Path, script: dict[str, Any], *, session_id: str | None = None):
    fake = FakeCodex(tmp_path, script)
    wt = tmp_path / "wt"
    wt.mkdir(exist_ok=True)
    runtime = CodexRuntime(
        fake.command, lambda config_dir: {**fake.env, "CODEX_HOME": str(config_dir)}
    )
    # the fake is `python <script>`: cli is the whole prefix; the runtime's extra
    # app-server arguments are ignored by the fake
    cb = Callbacks()
    runtime.callbacks = cb
    spec = RunSpec(
        "r1", wt, tmp_path / "acct", "gpt-x", session_id, ("uv run pytest", "git status"),
        git_dir=tmp_path / "repo" / ".git", runtime="codex", instructions="Be terse.",
    )
    return fake, runtime, cb, spec


async def settle(cb: Callbacks, name: str, count: int = 1) -> None:
    for _ in range(200):
        if len(cb.kinds(name)) >= count:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"no {name!r} event: {cb.events}")


def item(kind: str, **fields: Any) -> dict[str, Any]:
    return {"id": f"i_{kind}", "type": kind, **fields}


async def test_start_normalizes_the_turn_and_sets_sandbox_params(tmp_path) -> None:
    script = {"turns": [[
        {"notify": "item/started", "params": {"item": item(
            "commandExecution", command="uv run pytest -q", cwd="/w", status="inProgress")}},
        {"notify": "item/started", "params": {"item": item(
            "fileChange", changes=[{"path": "a.py", "kind": {"type": "add"}, "diff": ""}])}},
        {"notify": "item/completed", "params": {"item": item(
            "agentMessage", text="Done: added a.py")}},
        {"complete": {"status": "completed"}},
    ]]}
    fake, rt, cb, spec = make(tmp_path, script)
    await rt.start(spec, "do it")
    await settle(cb, "finished")
    await rt.close("r1")
    assert cb.events == [
        ("session", "thr_fake_1"),
        ("tool", "Bash", {"command": "uv run pytest -q"}),
        ("tool", "Edit", {"file_path": "a.py"}),
        ("message", "Done: added a.py"),
        ("finished", "Done: added a.py"),
    ]
    [thread] = fake.received("thread/start")
    assert thread["approvalPolicy"] == "on-request"
    assert thread["sandbox"] == "workspace-write"
    assert thread["cwd"] == str(spec.cwd) and thread["model"] == "gpt-x"
    assert thread["developerInstructions"] == "Be terse."
    [turn] = fake.received("turn/start")
    assert turn["input"][0]["text"] == "do it" and turn["threadId"] == "thr_fake_1"
    assert turn["sandboxPolicy"] == {
        "type": "workspaceWrite",
        "writableRoots": [str(spec.cwd), str(spec.git_dir)],
        "networkAccess": False,
    }
    assert fake.records()[1]["codex_home"] == str(tmp_path / "acct")


async def test_resume_uses_the_persisted_thread_id(tmp_path) -> None:
    fake, rt, cb, spec = make(tmp_path, {}, session_id="thr_before_restart")
    await rt.resume(spec, "continue")
    await settle(cb, "finished")
    await rt.close("r1")
    assert fake.received("thread/start") == []
    assert fake.received("thread/resume")[0]["threadId"] == "thr_before_restart"
    assert cb.kinds("session") == [("session", "thr_before_restart")]
    assert fake.received("turn/start")[0]["threadId"] == "thr_before_restart"


async def test_resume_without_a_thread_starts_one_and_missing_thread_raises(
    tmp_path,
) -> None:
    fake, rt, cb, spec = make(tmp_path, {})
    await rt.resume(spec, "x")
    assert fake.received("thread/start") and not fake.received("thread/resume")
    await rt.close("r1")
    (tmp_path / "b").mkdir()
    _, rt2, _, spec2 = make(
        tmp_path / "b", {"resume_error": "no rollout"}, session_id="gone"
    )
    with pytest.raises(CodexRpcError, match="no rollout"):
        await rt2.resume(spec2, "x")
    assert rt2.has_session("r1") is False


@pytest.mark.parametrize(
    ("command", "cwd", "auto"),
    [
        ("uv run pytest -q", "$WT", True),
        ('bash -lc "uv run pytest -q"', "$WT", True),
        ('bash -lc "uv run pytest; rm -rf ~"', "$WT", False),
        ("rm -rf /", "$WT", False),
        ("git status", "/etc", False),            # cwd outside the worktree
        ("git status", "$WT/.git", False),        # cwd inside .git
    ],
)
async def test_command_approvals_follow_the_auto_allow_policy(
    tmp_path, command: str, cwd: str, auto: bool
) -> None:
    fake, rt, cb, spec = make(tmp_path, {})
    cwd = cwd.replace("$WT", str(tmp_path / "wt"))
    fake.script_path.write_text(json.dumps({"turns": [[
        {"request": "item/commandExecution/requestApproval", "name": "ap",
         "params": {"itemId": "c1", "command": command, "cwd": cwd,
                    "threadId": "$thread", "turnId": "$turn", "startedAtMs": 1}},
        {"complete": {"status": "completed"}},
    ]]}))
    cb.answers = [{"allow": True}]
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    asked = cb.kinds("question")
    assert (asked == []) is auto
    reply = [r for r in fake.records() if r.get("reply") == "ap"][0]
    assert reply["message"]["result"]["decision"] == "accept"
    if not auto:
        assert asked[0][1] == "permission" and asked[0][2]["tool"] == "Bash"


async def test_denied_stopped_and_network_approvals(tmp_path) -> None:
    approval = {"request": "item/commandExecution/requestApproval", "name": "ap",
                "params": {"itemId": "c1", "command": "git status", "cwd": "$CWD",
                           "networkApprovalContext": {"host": "evil.example"}}}
    for setup, decision in (
        (lambda cb: cb.answers.append({"allow": False}), "decline"),
        (lambda cb: setattr(cb, "raise_closed", True), "cancel"),
    ):
        sub = tmp_path / decision
        sub.mkdir()
        fake, rt, cb, spec = make(sub, {})
        approval["params"]["cwd"] = str(spec.cwd)
        fake.script_path.write_text(json.dumps(
            {"turns": [[approval, {"complete": {"status": "completed"}}]]}))
        setup(cb)
        await rt.start(spec, "go")
        await settle(cb, "finished")
        await rt.close("r1")
        assert cb.kinds("question")  # network access is never auto-allowed
        reply = [r for r in fake.records() if r.get("reply") == "ap"][0]
        assert reply["message"]["result"]["decision"] == decision

(Same file, continued.)

```python
def file_turn(changes: list[dict[str, Any]], **approval: Any) -> dict[str, Any]:
    return {"turns": [[
        {"notify": "item/started", "params": {"item": item("fileChange", changes=changes)}},
        {"request": "item/fileChange/requestApproval", "name": "fc",
         "params": {"itemId": "i_fileChange", "threadId": "$thread",
                    "turnId": "$turn", "startedAtMs": 1, **approval}},
        {"complete": {"status": "completed"}},
    ]]}


def change(path: str) -> dict[str, Any]:
    return {"path": path, "kind": {"type": "update"}, "diff": ""}


@pytest.mark.parametrize(
    ("changes", "approval", "auto"),
    [
        ([change("src/a.py")], {}, True),
        ([change("src/a.py"), change("../outside.py")], {}, False),
        ([change(".git/config")], {}, False),
        ([change(".claude/settings.json")], {}, False),
        ([change("/etc/hosts")], {}, False),
        ([change("src/a.py")], {"grantRoot": "/srv"}, False),
        ([], {}, False),  # nothing to contain: fail closed
    ],
)
async def test_file_change_approvals_check_the_remembered_paths(
    tmp_path, changes, approval, auto: bool
) -> None:
    fake, rt, cb, spec = make(tmp_path, file_turn(changes, **approval))
    cb.answers = [{"allow": True}]
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    assert (cb.kinds("question") == []) is auto
    reply = [r for r in fake.records() if r.get("reply") == "fc"][0]
    assert reply["message"]["result"]["decision"] == "accept"


async def test_file_change_approval_for_an_unknown_item_is_asked(tmp_path) -> None:
    script = {"turns": [[
        {"request": "item/fileChange/requestApproval", "name": "fc",
         "params": {"itemId": "never-started", "threadId": "$thread",
                    "turnId": "$turn", "startedAtMs": 1}},
        {"complete": {"status": "completed"}},
    ]]}
    _, rt, cb, spec = make(tmp_path, script)
    cb.answers = [{"allow": False}]
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    assert cb.kinds("question")[0][1] == "permission"


async def test_user_input_becomes_a_decision_and_secrets_are_not_asked(tmp_path) -> None:
    script = {"turns": [[
        {"request": "item/tool/requestUserInput", "name": "ui", "params": {
            "itemId": "u1", "threadId": "$thread", "turnId": "$turn",
            "isBlocking": True, "questions": [
                {"id": "q1", "header": "Format", "question": "Which format?",
                 "options": [{"label": "md", "description": "Markdown"},
                             {"label": "rst", "description": "reST"}]},
                {"id": "q2", "header": "Key", "question": "API key?", "isSecret": True},
            ]}},
        {"complete": {"status": "completed"}},
    ]]}
    fake, rt, cb, spec = make(tmp_path, script)
    cb.answers = [{"answers": {"Which format?": "rst"}}]
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    [(_, kind, body)] = cb.kinds("question")
    assert kind == "decision"
    assert [q["question"] for q in body["questions"]] == ["Which format?"]
    reply = [r for r in fake.records() if r.get("reply") == "ui"][0]
    assert reply["message"]["result"]["answers"] == {
        "q1": {"answers": ["rst"]}, "q2": {"answers": []}
    }


async def test_other_server_requests_never_leave_the_agent_waiting(tmp_path) -> None:
    script = {"turns": [[
        {"request": "item/permissions/requestApproval", "name": "perm",
         "params": {"itemId": "p", "threadId": "$thread", "turnId": "$turn",
                    "cwd": "/w", "permissions": {}, "startedAtMs": 1}},
        {"request": "item/tool/call", "name": "dyn", "params": {"tool": "x"}},
        {"request": "mcpServer/elicitation/request", "name": "mcp",
         "params": {"serverName": "s", "threadId": "$thread"}},
        {"request": "applyPatchApproval", "name": "legacy", "params": {}},
        {"complete": {"status": "completed"}},
    ]]}
    fake, rt, cb, spec = make(tmp_path, script)
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    replies = {r["reply"]: r["message"] for r in fake.records() if "reply" in r}
    assert replies["perm"]["result"]["permissions"] == {}
    assert replies["dyn"]["error"]["code"] == -32601
    assert replies["mcp"]["result"] == {"action": "decline"}
    assert replies["legacy"]["error"]["code"] == -32601
    assert cb.kinds("question") == []


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        ({"message": "limit", "codexErrorInfo": "usageLimitExceeded"}, "rate_limit"),
        ({"message": "x", "codexErrorInfo": "rateLimitExceeded"}, "rate_limit"),
        ({"message": "x", "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 429}}}, "rate_limit"),
        ({"message": "x", "codexErrorInfo": "unauthorized"}, "auth"),
        ({"message": "x", "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 401}}}, "auth"),
        ({"message": "x", "codexErrorInfo": "other"}, "crash"),
        ({"message": "x"}, "crash"),
        (None, "crash"),
    ],
)
def test_error_kind(error, kind: str) -> None:
    assert error_kind(error) == kind


async def test_failed_turn_reports_kind_and_detail(tmp_path) -> None:
    err = {"message": "You hit your usage limit", "codexErrorInfo": "usageLimitExceeded"}
    script = {"turns": [[{"complete": {"status": "failed", "error": err}}]]}
    _, rt, cb, spec = make(tmp_path, script)
    await rt.start(spec, "go")
    await settle(cb, "failed")
    assert cb.kinds("failed") == [("failed", "rate_limit", "You hit your usage limit")]
    assert cb.kinds("finished") == []


@pytest.mark.parametrize("step", [{"exit": 7}, {"raw": "garbage"}])
async def test_child_death_or_garbage_fails_the_run_instead_of_hanging(
    tmp_path, step
) -> None:
    _, rt, cb, spec = make(tmp_path, {"turns": [[step]]})
    await rt.start(spec, "go")
    await settle(cb, "failed")
    assert cb.kinds("failed")[0][1] == "crash"
    assert rt.has_session("r1") is False
    await rt.close("r1")


async def test_stopping_while_an_approval_is_pending_does_not_hang(tmp_path) -> None:
    script = {"turns": [[
        {"request": "item/commandExecution/requestApproval", "name": "ap",
         "params": {"itemId": "c", "command": "rm -rf /", "cwd": "$CWD"}},
    ]]}
    _, rt, cb, spec = make(tmp_path, script)
    cb.hang = True  # the operator never answers
    await rt.start(spec, "go")
    await settle(cb, "question")
    await asyncio.wait_for(rt.close("r1"), timeout=10)
    assert rt.has_session("r1") is False


async def test_queued_follow_up_runs_as_the_next_turn_without_going_idle(tmp_path) -> None:
    script = {"turns": [
        [{"sleep": 0.3}, {"notify": "item/completed",
                          "params": {"item": item("agentMessage", text="first")}}],
        [{"notify": "item/completed",
          "params": {"item": item("agentMessage", text="second")}}],
    ]}
    fake, rt, cb, spec = make(tmp_path, script)
    await rt.start(spec, "one")
    await rt.send("r1", "two", "queue")
    await settle(cb, "finished")
    await rt.close("r1")
    assert [t["input"][0]["text"] for t in fake.received("turn/start")] == ["one", "two"]
    assert cb.kinds("finished") == [("finished", "second")]  # exactly one


async def test_interrupt_mode_interrupts_then_starts_the_new_text(tmp_path) -> None:
    script = {"turns": [
        [{"wait_interrupt": True}, {"complete": {"status": "interrupted"}}],
        [],
    ]}
    fake, rt, cb, spec = make(tmp_path, script)
    await rt.start(spec, "one")
    await rt.send("r1", "change of plan", "interrupt")
    await settle(cb, "finished")
    await rt.close("r1")
    assert fake.received("turn/interrupt")[0]["turnId"] == "turn_1"
    assert [t["input"][0]["text"] for t in fake.received("turn/start")] == [
        "one", "change of plan"
    ]
    assert len(cb.kinds("finished")) == 1


async def test_plain_interrupt_ends_the_turn_and_keeps_the_session(tmp_path) -> None:
    script = {"turns": [[{"wait_interrupt": True}, {"complete": {"status": "interrupted"}}]]}
    _, rt, cb, spec = make(tmp_path, script)
    await rt.start(spec, "one")
    await asyncio.sleep(0.1)  # the fake is now parked in wait_interrupt
    await rt.interrupt("r1")
    await settle(cb, "finished")
    assert cb.kinds("finished") == [("finished", "Interrupted.")]
    assert rt.has_session("r1") is True
    await rt.close("r1")
    await rt.close("r1")  # idempotent


def test_unwrap_shell_only_unwraps_the_exact_wrapper_shape() -> None:
    assert unwrap_shell('bash -lc "uv run pytest"') == "uv run pytest"
    assert unwrap_shell("/bin/zsh -c 'git status'") == "git status"
    assert unwrap_shell("uv run pytest") == "uv run pytest"
    assert unwrap_shell("bash -lc a b") == "bash -lc a b"
    assert unwrap_shell("python -c 'print(1)'") == "python -c 'print(1)'"
    assert unwrap_shell('bash -lc "unterminated') == 'bash -lc "unterminated'
```

In `test_stopping_while_an_approval_is_pending...` the command `rm -rf /` is never auto-allowed, so a question is always raised.

- [ ] **Step 2: Run to verify failure**

Run: `cd switchboard && uv run pytest tests/test_codex_runtime.py -q`
Expected: collection error `ModuleNotFoundError: switchboard.runtimes.codex`.

- [ ] **Step 3: Implement `runtimes/codex.py`**

```python
"""Codex worker runtime: `codex app-server` over stdio JSON-RPC, one child per run.

Switchboard owns the process and the thread; it never attaches to desktop-owned
chats. The Codex sandbox (workspace-write, no network) and on-request approvals
are set on every thread and turn; approvals become the same permission
questions the Claude runtime raises, with the same auto-allow policy.
"""

import asyncio
import logging
import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Literal

from switchboard.core.runs import RunClosed
from switchboard.runtimes.base import RunSpec, RuntimeCallbacks
from switchboard.runtimes.codex_rpc import (
    METHOD_NOT_FOUND,
    CodexConnection,
    CodexRpcError,
)
from switchboard.runtimes.policy import is_auto_allowed, is_path_inside

log = logging.getLogger(__name__)

APP_SERVER_ARGS = ("app-server", "--listen", "stdio://")
RATE_LIMIT_INFOS = {"usageLimitExceeded", "rateLimitExceeded"}
SHELLS = {"bash", "sh", "zsh"}
APPROVAL = "on-request"


@dataclass
class _Session:
    spec: RunSpec
    conn: Any = None  # CodexConnection, set right after construction
    thread_id: str = ""
    turn_id: str | None = None
    turn_active: bool = False
    queued: list[str] = field(default_factory=list)
    items: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_text: str = ""
    error: dict[str, Any] | None = None


def error_kind(error: dict[str, Any] | None) -> str:
    info = (error or {}).get("codexErrorInfo")
    names = {info} if isinstance(info, str) else set()
    status = None
    if isinstance(info, dict):
        for value in info.values():
            if isinstance(value, dict):
                status = value.get("httpStatusCode")
    if names & RATE_LIMIT_INFOS or status == 429:
        return "rate_limit"
    if "unauthorized" in names or status in (401, 403):
        return "auth"
    return "crash"


def unwrap_shell(command: str) -> str:
    """`bash -lc "x"` -> `x`: exactly that shape, nothing cleverer."""
    try:
        words = shlex.split(command)
    except ValueError:
        return command
    if len(words) == 3 and Path(words[0]).name in SHELLS and words[1] in ("-c", "-lc"):
        return words[2]
    return command


class CodexRuntime:
    def __init__(
        self, cli: Sequence[str], env_for: Callable[[Path], Mapping[str, str]]
    ) -> None:
        self.command = [*cli, *APP_SERVER_ARGS]
        self.env_for = env_for
        self.callbacks: RuntimeCallbacks | None = None
        self._sessions: dict[str, _Session] = {}

    def has_session(self, run_id: str) -> bool:
        session = self._sessions.get(run_id)
        return session is not None and session.conn.alive

    # --- WorkerRuntime ---------------------------------------------------

    async def start(self, spec: RunSpec, prompt: str) -> None:
        session = await self._open(spec, resume=None)
        await self._begin_turn(session, prompt)

    async def resume(self, spec: RunSpec, prompt: str) -> None:
        session = await self._open(spec, resume=spec.session_id)
        await self._begin_turn(session, prompt)

    async def send(
        self, run_id: str, text: str, mode: Literal["queue", "interrupt"]
    ) -> None:
        session = self._sessions[run_id]
        if not session.turn_active:
            await self._begin_turn(session, text)
        elif mode == "interrupt":
            session.queued.insert(0, text)
            await self._interrupt(session)
        else:
            session.queued.append(text)

    async def interrupt(self, run_id: str) -> None:
        await self._interrupt(self._sessions[run_id])

    async def close(self, run_id: str) -> None:
        session = self._sessions.pop(run_id, None)
        if session is not None:
            await session.conn.close()

    # --- session ---------------------------------------------------------

    @staticmethod
    def _thread_params(spec: RunSpec) -> dict[str, Any]:
        params: dict[str, Any] = {
            "cwd": str(spec.cwd),
            "approvalPolicy": APPROVAL,
            "sandbox": "workspace-write",
            "serviceName": "switchboard",
        }
        if spec.model:
            params["model"] = spec.model
        if spec.instructions:
            params["developerInstructions"] = spec.instructions
        return params

    @staticmethod
    def _turn_params(spec: RunSpec, thread_id: str, text: str) -> dict[str, Any]:
        roots = [str(spec.cwd)] + ([str(spec.git_dir)] if spec.git_dir else [])
        params: dict[str, Any] = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": text, "text_elements": []}],
            "cwd": str(spec.cwd),
            "approvalPolicy": APPROVAL,
            "sandboxPolicy": {
                "type": "workspaceWrite",
                "writableRoots": roots,
                "networkAccess": False,
            },
        }
        if spec.model:
            params["model"] = spec.model
        if spec.effort:
            params["effort"] = spec.effort
        return params

    async def _open(self, spec: RunSpec, resume: str | None) -> _Session:
        assert self.callbacks
        if (existing := self._sessions.get(spec.run_id)) is not None:
            return existing
        session = _Session(spec)
        session.conn = CodexConnection(
            self.command,
            self.env_for(spec.config_dir),
            spec.cwd,
            on_notification=partial(self._on_notification, session),
            on_request=partial(self._on_request, session),
            on_exit=partial(self._on_exit, session),
        )
        try:
            await session.conn.start()
            params = self._thread_params(spec)
            if resume:
                result = await session.conn.request(
                    "thread/resume", {**params, "threadId": resume}
                )
            else:
                result = await session.conn.request("thread/start", params)
            session.thread_id = result["thread"]["id"]
        except BaseException:
            await session.conn.close()
            raise
        self._sessions[spec.run_id] = session
        await self.callbacks.session_started(spec.run_id, session.thread_id)
        return session

    async def _begin_turn(self, session: _Session, text: str) -> None:
        if session.turn_active:  # a start/resume on an already-open session
            session.queued.append(text)
            return
        session.turn_active = True
        session.last_text, session.error = "", None
        try:
            result = await session.conn.request(
                "turn/start",
                self._turn_params(session.spec, session.thread_id, text),
            )
        except BaseException:
            session.turn_active = False
            raise
        if session.turn_active:
            session.turn_id = (result.get("turn") or {}).get("id")

    async def _interrupt(self, session: _Session) -> None:
        if session.turn_active and session.turn_id:
            await session.conn.request(
                "turn/interrupt",
                {"threadId": session.thread_id, "turnId": session.turn_id},
            )

    # --- notifications -----------------------------------------------------

    async def _on_notification(
        self, session: _Session, method: str, params: dict[str, Any]
    ) -> None:
        assert self.callbacks
        cb, run_id = self.callbacks, session.spec.run_id
        if self._sessions.get(run_id) is not session:
            return  # a closed or replaced session
        await cb.activity(run_id)
        if method == "turn/started":
            session.turn_id = (params.get("turn") or {}).get("id") or session.turn_id
        elif method == "item/started":
            started = params.get("item") or {}
            session.items[str(started.get("id"))] = started
            await self._report_tool(run_id, started)
        elif method == "item/completed":
            done = params.get("item") or {}
            session.items.pop(str(done.get("id")), None)
            if done.get("type") == "agentMessage" and done.get("text"):
                session.last_text = done["text"]
                await cb.message(run_id, done["text"])
        elif method == "error":
            if not params.get("willRetry"):
                session.error = params.get("error")
        elif method == "turn/completed":
            await self._turn_done(session, params.get("turn") or {})
        # everything else (token usage, rate limits, plans, warnings): ignored

    async def _report_tool(self, run_id: str, started: dict[str, Any]) -> None:
        assert self.callbacks
        kind = started.get("type")
        if kind == "commandExecution":
            name, tool_input = "Bash", {"command": started.get("command") or ""}
        elif kind == "fileChange":
            changes = started.get("changes") or []
            path = changes[0].get("path", "") if changes else ""
            name, tool_input = "Edit", {"file_path": path}
        elif kind == "mcpToolCall":
            name = f"mcp__{started.get('server')}__{started.get('tool')}"
            tool_input = started.get("arguments") or {}
        elif kind == "webSearch":
            name, tool_input = "WebSearch", {"query": started.get("query") or ""}
        else:
            return
        try:  # activity reporting must never break the stream
            await self.callbacks.tool_use(run_id, name, tool_input)
        except Exception:
            log.exception("could not record a tool call for %s", run_id)

    async def _turn_done(self, session: _Session, turn: dict[str, Any]) -> None:
        assert self.callbacks
        cb, run_id = self.callbacks, session.spec.run_id
        session.turn_active, session.turn_id = False, None
        status = turn.get("status")
        if status == "failed":
            error = turn.get("error") or session.error or {}
            await cb.failed(run_id, error_kind(error), str(error.get("message", "")))
            return
        if session.queued:
            try:
                await self._begin_turn(session, session.queued.pop(0))
            except Exception as exc:
                await cb.failed(run_id, "crash", str(exc) or repr(exc))
            return
        summary = session.last_text if status == "completed" else "Interrupted."
        await cb.turn_finished(run_id, summary)

    async def _on_exit(self, session: _Session, reason: str) -> None:
        assert self.callbacks
        run_id = session.spec.run_id
        if self._sessions.get(run_id) is not session:
            return
        del self._sessions[run_id]
        await session.conn.close()
        await self.callbacks.failed(run_id, "crash", reason)

    # --- server requests (approvals, questions) -----------------------------

    async def _ask(
        self, session: _Session, kind: str, body: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Ask the operator; None means the run stopped while we waited."""
        assert self.callbacks
        try:
            return await self.callbacks.question(session.spec.run_id, kind, body)
        except RunClosed:
            return None
        except asyncio.CancelledError:
            # RunManager cancels the waiter when the run stops or fails: that is
            # not a cancellation of this task. A real one (the connection is
            # closing) must propagate.
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            return None

    async def _decide(
        self, session: _Session, auto: bool, body: dict[str, Any]
    ) -> str:
        """accept / decline / cancel for a command or file-change approval."""
        if auto:
            return "accept"
        answer = await self._ask(session, "permission", body)
        if answer is None:
            return "cancel"
        return "accept" if answer.get("allow") else "decline"

    async def _on_request(
        self, session: _Session, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        spec = session.spec
        if method == "item/commandExecution/requestApproval":
            command = str(params.get("command") or "")
            cwd = params.get("cwd")
            inside = cwd is None or (isinstance(cwd, str) and is_path_inside(spec.cwd, cwd))
            auto = (
                inside
                and not params.get("networkApprovalContext")
                and is_auto_allowed(
                    "Bash",
                    {"command": unwrap_shell(command)},
                    spec.cwd,
                    spec.auto_allow_commands,
                )
            )
            body = {
                "tool": "Bash",
                "input": {"command": command, "cwd": cwd},
                "title": params.get("reason") or f"Run: {command}",
            }
            return {"decision": await self._decide(session, auto, body)}
        if method == "item/fileChange/requestApproval":
            changes = (session.items.get(str(params.get("itemId"))) or {}).get(
                "changes"
            ) or []
            paths = [c["path"] for c in changes if isinstance(c.get("path"), str)]
            auto = (
                bool(paths)
                and len(paths) == len(changes)
                and not params.get("grantRoot")
                and all(
                    is_auto_allowed("Edit", {"file_path": p}, spec.cwd, ())
                    for p in paths
                )
            )
            body = {
                "tool": "Edit",
                "input": {"files": paths, "grant_root": params.get("grantRoot")},
                "title": params.get("reason") or "Change files",
            }
            return {"decision": await self._decide(session, auto, body)}
        if method == "item/tool/requestUserInput":
            return await self._user_input(session, params)
        if method == "item/permissions/requestApproval":
            assert self.callbacks
            await self.callbacks.message(
                spec.run_id,
                "[switchboard] declined a request to widen the Codex sandbox: "
                f"{params.get('reason') or 'no reason given'}",
            )
            return {"permissions": {}}
        if method == "mcpServer/elicitation/request":
            return {"action": "decline"}
        raise CodexRpcError(METHOD_NOT_FOUND, f"{method} is not supported")

    async def _user_input(
        self, session: _Session, params: dict[str, Any]
    ) -> dict[str, Any]:
        questions = params.get("questions") or []
        asked = [q for q in questions if not q.get("isSecret")]
        answers: dict[str, Any] = {q["id"]: {"answers": []} for q in questions}
        if asked:
            body = {
                "questions": [
                    {
                        "header": q.get("header", ""),
                        "question": q["question"],
                        "options": q.get("options") or [],
                        "multiSelect": False,
                    }
                    for q in asked
                ]
            }
            reply = await self._ask(session, "decision", body)
            given = (reply or {}).get("answers", {})
            for q in asked:
                label = given.get(q["question"])
                answers[q["id"]] = {"answers": [str(label)] if label else []}
        return {"answers": answers}
```

Format with ruff after writing (`uv run ruff format src tests` then `uv run ruff check --fix`); keep lines at 88.

- [ ] **Step 4: Run to verify pass**

Run: `cd switchboard && uv run pytest tests/test_codex_runtime.py -q`
Expected: all pass (about 10-20 s: each test spawns a real subprocess). A hang means a missing reply path or an unclosed connection: run it with the shell tool's own timeout (macOS has no `timeout` binary).
Then: `uv run pytest -q && uv run ruff check . && uv run ruff format --check .`

- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/runtimes/codex.py switchboard/tests/test_codex_runtime.py
git commit -m "feat(switchboard): CodexRuntime over app-server with normalized callbacks and approvals"
```

### Task 7: Config, env scrub and app wiring for Codex

**Files:**
- Create: `switchboard/src/switchboard/runtimes/env.py`
- Modify: `switchboard/src/switchboard/config.py` (`Settings.codex_cli`, `Settings.codex_worker_cli`, `Config.codex_cli_prefix`, validator)
- Modify: `switchboard/src/switchboard/runtimes/sandbox.py:78-84` (use `scrubbed_overrides`)
- Modify: `switchboard/src/switchboard/runtimes/codex.py` (`CodexRuntime.for_config`)
- Modify: `switchboard/src/switchboard/app.py` (register the `codex` runtime)
- Modify: `switchboard/src/switchboard/orchestrator/tools.py` (allow `codex` tasks), `switchboard/tests/test_orchestrator_tools.py` (two assertions)
- Test: `switchboard/tests/test_env.py`, additions to `switchboard/tests/test_config.py` and `switchboard/tests/test_app.py`

**Interfaces:**
- Produces (`runtimes/env.py`):

```python
SCRUB_ENVS: tuple[str, ...] = SECRET_ENVS          # M3c appends GH_TOKEN, GITHUB_TOKEN, GH_CONFIG_DIR here
SCRUB_PREFIXES: tuple[str, ...] = ()               # M3c sets ("GH_", "GITHUB_")
CODEX_PASS_THROUGH = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR", "TZ")
def is_scrubbed(name: str) -> bool
def scrubbed_overrides(environ: Mapping[str, str] | None = None) -> dict[str, str]
    # {name: ""} for every SCRUB_ENVS name and every name in environ with a SCRUB_PREFIXES prefix
    # (Claude: the SDK merges {**os.environ, **options.env}, so blanking is how a name is removed)
def codex_env(config_dir: Path, environ: Mapping[str, str] | None = None) -> dict[str, str]
    # Codex: an allowlist, not a blocklist - only CODEX_PASS_THROUGH names (minus scrubbed) + CODEX_HOME
```
- Produces: `Settings.codex_cli: Path | None = None` (laptop mode: the codex binary; None -> `codex` on PATH), `Settings.codex_worker_cli: Path | None = None` (server mode: the sudo hop, Task 8), `Settings.codex_worker_user: str | None = None` (server mode: the OS user Codex runs as, `sbcodex`; never the same as `worker_user`), `Config.codex_cli_prefix() -> list[str]` (`[str(codex_worker_cli)]` when `worker_user` is set, else `[str(codex_cli or "codex")]`), a `Config` validator: `worker_user` set + a codex account configured + no `codex_worker_cli` or no `codex_worker_user` -> `ValueError`; `codex_worker_user == worker_user` -> `ValueError` (Codex must not share the Claude worker's OS user).
- Produces: `CodexRuntime.for_config(config: Config, environ: Mapping[str, str] | None = None) -> CodexRuntime`; `app.build` registers `runtimes["codex"]` iff a codex account exists (an explicit `runtimes=` argument still wins untouched).
- `orchestrator/tools.py`: `RUNTIMES = ("claude", "codex")` (keep `M2_RUNTIME` as the default); `create_task`/`start_run` accept any runtime in `RUNTIMES`; availability is still decided by `manager.unavailable_reason`.

Failure modes: a daemon secret (or a future `GH_*`) in the environment reaching the Codex child; a `.env`-style variable such as `OPENAI_API_KEY` bypassing the account's CODEX_HOME auth; server mode configured with a codex account but no wrapper (every Codex run would fail at spawn); the orchestrator creating a codex task when the runtime is not registered.

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_env.py
from pathlib import Path

from switchboard.config import SECRET_ENVS, TELEGRAM_TOKEN_ENV
from switchboard.runtimes import env as env_module
from switchboard.runtimes.env import codex_env, is_scrubbed, scrubbed_overrides


def test_codex_env_is_an_allowlist_plus_codex_home(tmp_path: Path) -> None:
    source = {
        "PATH": "/usr/bin", "HOME": "/home/w", "LANG": "C.UTF-8",
        TELEGRAM_TOKEN_ENV: "tok", "OPENAI_API_KEY": "sk-x",
        "AWS_SECRET_ACCESS_KEY": "aws", "GH_TOKEN": "gh",
    }
    out = codex_env(tmp_path / "acct", source)
    assert out == {
        "PATH": "/usr/bin", "HOME": "/home/w", "LANG": "C.UTF-8",
        "CODEX_HOME": str(tmp_path / "acct"),
    }
    assert TELEGRAM_TOKEN_ENV in source  # the caller's mapping is untouched


def test_every_daemon_secret_is_scrubbed_even_if_allowlisted(
    tmp_path: Path, monkeypatch
) -> None:
    for name in SECRET_ENVS:
        assert is_scrubbed(name)
    monkeypatch.setattr(env_module, "SCRUB_ENVS", (*SECRET_ENVS, "TERM"))
    assert "TERM" not in codex_env(tmp_path, {"TERM": "xterm", "PATH": "/b"})


def test_scrub_list_is_extensible_by_prefix(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(env_module, "SCRUB_PREFIXES", ("GH_", "GITHUB_"))
    source = {"GH_TOKEN": "t", "GITHUB_TOKEN": "t", "GH_CONFIG_DIR": "/g", "PATH": "/b"}
    assert scrubbed_overrides(source) == {
        **{name: "" for name in SECRET_ENVS},
        "GH_TOKEN": "", "GITHUB_TOKEN": "", "GH_CONFIG_DIR": "",
    }
    assert is_scrubbed("GH_ANYTHING") and not is_scrubbed("PATH")


def test_scrubbed_overrides_default_is_exactly_the_secrets() -> None:
    assert scrubbed_overrides({}) == {name: "" for name in SECRET_ENVS}
```

Additions to `tests/test_config.py` (use that file's existing helpers/fixtures; the shape):

```python
def test_server_mode_with_a_codex_account_needs_the_codex_wrapper(tmp_path) -> None:
    base = dict(db_path=tmp_path / "d", worktree_root=tmp_path / "w",
                tailscale_login="me@example.com",
                worker_user="sbworker", worker_cli=Path("/x/worker-cli"))
    codex = AccountConfig(alias="cx", provider="codex", config_dir=tmp_path / "cx")
    with pytest.raises(ValidationError, match="codex_worker_cli"):
        Config(settings=Settings(**base), accounts=[codex], repos=[])
    with pytest.raises(ValidationError, match="codex_worker_user"):
        Config(
            settings=Settings(**base, codex_worker_cli=Path("/x/codex-worker-cli")),
            accounts=[codex], repos=[],
        )
    with pytest.raises(ValidationError, match="must differ"):
        Config(
            settings=Settings(**base, codex_worker_cli=Path("/x/c"),
                              codex_worker_user="sbworker"),
            accounts=[codex], repos=[],
        )
    ok = Config(
        settings=Settings(**base, codex_worker_cli=Path("/x/codex-worker-cli"),
                          codex_worker_user="sbcodex"),
        accounts=[codex], repos=[],
    )
    assert ok.codex_cli_prefix() == ["/x/codex-worker-cli"]
    claude_only = AccountConfig(alias="c", provider="claude", config_dir=tmp_path / "c")
    Config(settings=Settings(**base), accounts=[claude_only], repos=[])  # no error


def test_laptop_mode_codex_prefix(tmp_path) -> None:
    s = Settings(db_path=tmp_path / "d", worktree_root=tmp_path / "w",
                 tailscale_login="me@example.com")
    assert Config(settings=s, accounts=[], repos=[]).codex_cli_prefix() == ["codex"]
    s2 = s.model_copy(update={"codex_cli": Path("/opt/codex")})
    assert Config(settings=s2, accounts=[], repos=[]).codex_cli_prefix() == ["/opt/codex"]
```

Addition to `tests/test_app.py` (copy that file's `build(...)` call style):

```python
def test_build_registers_codex_only_with_a_codex_account(tmp_path, config) -> None:
    app, manager = build(config, environ={})
    assert set(manager.runtimes) == {"claude"}
    config.accounts.append(
        AccountConfig(alias="cx", provider="codex", config_dir=tmp_path / "cx")
    )
    app, manager = build(config, environ={})
    assert set(manager.runtimes) == {"claude", "codex"}
    assert manager.runtimes["codex"].command[-3:] == ["app-server", "--listen", "stdio://"]
    assert manager.runtimes["codex"].callbacks is manager


def test_codex_runtime_env_never_carries_daemon_secrets(tmp_path, config) -> None:
    from switchboard.runtimes.codex import CodexRuntime

    rt = CodexRuntime.for_config(
        config, {"PATH": "/b", TELEGRAM_TOKEN_ENV: "tok", "HOME": "/h"}
    )
    assert rt.env_for(tmp_path / "cx") == {
        "PATH": "/b", "HOME": "/h", "CODEX_HOME": str(tmp_path / "cx")
    }
```

Edits to `tests/test_orchestrator_tools.py` (the old assertions encode "no Codex runtime in M2"): in `test_create_task_rejects_unknown_repo_and_runtime` change `assert "claude" in error_text(await env.tools.create_task(new_task(runtime="codex")))` to `assert "not available" in ...` (the test env registers only the claude fake), add `assert "claude" in error_text(await env.tools.create_task(new_task(runtime="gemini")))` (unknown runtime, message lists the valid ones); in `test_start_run_only_for_open_claude_tasks` change `"claude" in error_text(start_run(codex task))` to `"not available"`.

- [ ] **Step 2: Run to verify failure**

Run: `cd switchboard && uv run pytest tests/test_env.py tests/test_config.py tests/test_app.py tests/test_orchestrator_tools.py -q`
Expected: FAIL (`ModuleNotFoundError: switchboard.runtimes.env`, unknown `codex_worker_cli`, ...).

- [ ] **Step 3: Implement**

`runtimes/env.py`:

```python
"""The environment a worker CLI child gets, for both runtimes.

One scrub list: every secret the daemon owns. M3c appends the GitHub names
(GH_TOKEN, GITHUB_TOKEN, GH_CONFIG_DIR) to SCRUB_ENVS / SCRUB_PREFIXES; no
other file needs to change.
"""

import os
from collections.abc import Mapping
from pathlib import Path

from switchboard.config import SECRET_ENVS

SCRUB_ENVS: tuple[str, ...] = SECRET_ENVS
SCRUB_PREFIXES: tuple[str, ...] = ()
CODEX_PASS_THROUGH = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR", "TZ")


def is_scrubbed(name: str) -> bool:
    return name in SCRUB_ENVS or name.startswith(SCRUB_PREFIXES)


def scrubbed_overrides(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if environ is None else environ
    names = [*SCRUB_ENVS, *(n for n in source if n.startswith(SCRUB_PREFIXES))]
    return {name: "" for name in dict.fromkeys(names)}


def codex_env(
    config_dir: Path, environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    source = os.environ if environ is None else environ
    env = {
        name: source[name]
        for name in CODEX_PASS_THROUGH
        if name in source and not is_scrubbed(name)
    }
    env["CODEX_HOME"] = str(config_dir)
    return env
```

`sandbox.py` `isolation_options`: replace `**{name: "" for name in SECRET_ENVS}` with `**scrubbed_overrides()` and fix the import (`from switchboard.runtimes.env import scrubbed_overrides`; keep the `SECRET_ENVS` import only if still used in the docstring - remove if unused so ruff stays clean).

`config.py`: in `Settings` after `worker_cli`:

```python
    # Codex workers. Laptop mode: the codex binary (None = `codex` on PATH).
    # Server mode (worker_user set): the sudo hop deploy/codex-worker-cli.
    codex_cli: Path | None = None
    codex_worker_cli: Path | None = None
    # Server mode: Codex runs as this OS user (sbcodex), not as worker_user, so
    # Claude credentials and Codex credentials are unreadable to each other.
    codex_worker_user: str | None = None
```

In `Config` a second validator and a method:

```python
    @model_validator(mode="after")
    def _codex_wrapper_in_server_mode(self) -> Self:
        s = self.settings
        if (
            s.worker_user
            and (s.codex_worker_cli is None or not s.codex_worker_user)
            and any(a.provider == "codex" for a in self.accounts)
        ):
            which = "codex_worker_cli" if s.codex_worker_cli is None else "codex_worker_user"
            raise ValueError(
                f"{which} is required when worker_user is set and a codex "
                "account is configured"
            )
        if s.codex_worker_user and s.codex_worker_user == s.worker_user:
            raise ValueError("codex_worker_user must differ from worker_user")
        return self

    def codex_cli_prefix(self) -> list[str]:
        s = self.settings
        if s.worker_user and s.codex_worker_cli is not None:
            return [str(s.codex_worker_cli)]
        return [str(s.codex_cli or "codex")]
```

`codex.py`: add imports `from switchboard.config import Config` and `from switchboard.runtimes.env import codex_env`, and

```python
    @classmethod
    def for_config(
        cls, config: Config, environ: Mapping[str, str] | None = None
    ) -> "CodexRuntime":
        """The Codex runtime as the daemon builds it (app.build, doctor)."""
        return cls(
            config.codex_cli_prefix(),
            lambda config_dir: codex_env(config_dir, environ),
        )
```

`app.py` in `build`, inside the `if runtimes is None:` block:

```python
        runtimes = {"claude": ClaudeRuntime.for_config(config)}
        if any(a.provider == "codex" for a in config.accounts):
            from switchboard.runtimes.codex import CodexRuntime

            runtimes["codex"] = CodexRuntime.for_config(config)
```

`orchestrator/tools.py`: add `RUNTIMES = ("claude", "codex")` under `M2_RUNTIME`; schema enum `list(RUNTIMES)`; in `create_task` replace the `runtime != M2_RUNTIME` check with `if runtime not in RUNTIMES: return _error("runtime must be one of: " + ", ".join(RUNTIMES))`; in `start_run` replace `task.default_runtime != M2_RUNTIME` with `not in RUNTIMES` and the message with the same "runtime must be one of" text. (The `unavailable_reason` checks that follow already return "not available".)

- [ ] **Step 4: Run to verify pass**

Run: `cd switchboard && uv run pytest tests/test_env.py tests/test_config.py tests/test_app.py tests/test_orchestrator_tools.py tests/test_claude_runtime.py -q` then `uv run pytest -q`.
Expected: pass. (`test_config.py` has a test pinning `set(SECRET_ENVS)`; unchanged.)

- [ ] **Step 5: Commit**

```bash
git add switchboard/src switchboard/tests
git commit -m "feat(switchboard): codex runtime wiring, shared worker-env scrub, codex tasks allowed"
```

### Task 8: codex-worker wrapper, sudoers and doctor checks

**Files:**
- Create: `switchboard/deploy/codex-worker` (installed as `/usr/local/libexec/switchboard/codex-worker`, root:root 0755), `switchboard/deploy/codex-worker-cli` (the sudo hop; set as `codex_worker_cli` in switchboard.yaml)
- Modify: `switchboard/deploy/sudoers`, `switchboard/src/switchboard/doctor.py`
- Test: `switchboard/tests/test_deploy.py` (extend), `switchboard/tests/test_doctor.py` (extend)

**Interfaces:**
- `codex-worker` runs as `sbcodex` (its own OS user, member of group `sbwork` like `sbworker`, so worktrees and `.git` behave identically; NOT `sbworker`), execs the pinned binary `/opt/switchboard/codex/codex`. It accepts exactly two shapes: `--version`/`-V`, and `app-server --listen stdio://` (any other argument list exits 64 with `only 'app-server --listen stdio://'`), and refuses to start without `CODEX_HOME` (exit 64). It sets `umask 0007` before the final `exec`. (M3c extends it for `login`.)
- `codex-worker-cli` is `exec /usr/bin/sudo -n -u sbcodex -- /usr/local/libexec/switchboard/codex-worker "$@"`.
- sudoers: a second rule `switchboard ALL=(sbcodex) NOPASSWD: /usr/local/libexec/switchboard/codex-worker` and `Defaults!...codex-worker env_keep += "CODEX_HOME PWD"`. Nothing else is kept: no `OPENAI_API_KEY`, no `SWITCHBOARD_*`.
- doctor (`doctor.py`) new checks, present only when a codex account is configured:
  - server mode (worker_user set): `codex worker cli` (file executable; `sudo -n -u <daemon_user> -- <cli> --version` prints `codex-cli X.Y.Z`), `codex worker pinned` (`<cli> exec hi` through sudo exits 64 with "only" in stderr: proves the hop works and the argument pin holds), `codex worker user` (`codex_worker_user` exists and differs from `worker_user`; its uid is looked up with `lookup_uid`), `codex homes` (each codex account's `config_dir` exists, is a directory, is owned by the **codex** uid, mode has no group/other bits), and the two cross-readability probes, each run like the existing isolation probes (control as root must see the target OPEN, then the user must get DENIED): `sbcodex cannot read <claude config dir>` for every claude account (kind `list`, via `sudo -n -u <codex_worker_user>`), and `sbworker cannot read <codex home>` for every codex account (kind `list`, via `sudo -n -u <worker_user>`). The `sandbox`-style deny list is no longer the only barrier: plain 0700 ownership by different users is. No group changes are needed: `sbwork` stays the worktree group for both users; account dirs are not group-accessible.
  - laptop mode with a codex account (no worker users): a check named `codex read isolation` that FAILS (like the existing `worker user` FAIL in laptop mode) with the documented risk: Codex sandboxed commands can read Claude credentials and other homes; M3c adds home read confinement there.
  - laptop mode: `codex cli` (`<codex_cli or codex> --version` prints `codex-cli X.Y.Z`).
  - New module-level helper `stat_path(path: str) -> os.stat_result` (tests monkeypatch it, like `stat_python`).
  Every failing check names the fix (`install -d -o sbcodex -g sbcodex -m 0700 <dir>`, etc.).

Failure modes written down first: the sudoers file gaining a second rule that is too wide or keeping the whole environment; the wrapper forwarding arbitrary subcommands (`codex exec`, `codex login`, `-c sandbox_mode=danger-full-access`) so a compromised daemon can launch an unsandboxed agent; the wrapper starting without `CODEX_HOME` and falling back to `sbcodex`'s own `~/.codex` (wrong account); a Codex run as `sbworker` (or the reverse) so one compromised agent reads the other runtime's tokens and could write them into the worktree, which Core later publishes in a PR; a Codex home that is group-readable by `sbwork`; account homes readable by group/other; doctor reporting PASS for a wrapper that actually runs `exec`.

- [ ] **Step 1: Write the failing tests**

`tests/test_deploy.py` edits (the existing helpers/constants are in that file):

```python
CODEX_WORKER = "/usr/local/libexec/switchboard/codex-worker"
SCRIPTS = ("worker-cli", "claude-worker", "codex-worker-cli", "codex-worker")
```

Replace `test_sudoers_allows_only_the_worker_wrapper` body:

```python
def test_sudoers_allows_only_the_two_worker_wrappers() -> None:
    lines = keys(DEPLOY / "sudoers")
    rules = [line for line in lines if not line.startswith("Defaults")]
    assert rules == [
        f"switchboard ALL=(sbworker) NOPASSWD: {WORKER}",
        f"switchboard ALL=(sbcodex) NOPASSWD: {CODEX_WORKER}",
    ]
    defaults = {l.split()[0]: l for l in lines if l.startswith("Defaults")}
    prefix = f'Defaults!{WORKER} env_keep += "'
    kept = defaults[f"Defaults!{WORKER}"].removeprefix(prefix).removesuffix('"').split()
    assert sorted(kept) == sorted(SDK_ENV)
    codex_line = defaults[f"Defaults!{CODEX_WORKER}"]
    codex_kept = codex_line.split('env_keep += "')[1].removesuffix('"').split()
    assert sorted(codex_kept) == ["CODEX_HOME", "PWD"]
    assert "SWITCHBOARD_TELEGRAM_TOKEN" not in "".join(lines)
    assert "OPENAI_API_KEY" not in "".join(lines)


def test_codex_wrappers_exec_fixed_paths_and_pin_the_arguments() -> None:
    hop = keys(DEPLOY / "codex-worker-cli")
    assert f'exec /usr/bin/sudo -n -u sbcodex -- {CODEX_WORKER} "$@"' in hop
    worker = keys(DEPLOY / "codex-worker")
    assert "CODEX_BIN=/opt/switchboard/codex/codex" in worker
    assert 'exec "$CODEX_BIN" "$@"' in worker
    assert 'if [[ "$*" != "app-server --listen stdio://" ]]; then' in worker
    final = worker.index('exec "$CODEX_BIN" "$@"')
    assert worker[final - 1] == "umask 0007"


def run_codex_worker(*args: str, env: dict[str, str] | None = None):
    return subprocess.run(
        ["bash", str(DEPLOY / "codex-worker"), *args],
        env={"PATH": "/usr/bin:/bin", **(env or {})},
        capture_output=True, text=True,
    )


@pytest.mark.parametrize(
    "args",
    [
        ("exec", "hi"), ("login",), ("app-server",), ("app-server", "--listen", "ws://0.0.0.0:1"),
        ("app-server", "--listen", "stdio://", "-c", "sandbox_mode=danger-full-access"),
        ("-c", "x=1", "app-server", "--listen", "stdio://"), (),
    ],
)
def test_codex_worker_refuses_anything_but_the_pinned_app_server(args) -> None:
    proc = run_codex_worker(*args, env={"CODEX_HOME": "/tmp/h"})
    assert proc.returncode == 64 and "only 'app-server --listen stdio://'" in proc.stderr


def test_codex_worker_refuses_without_codex_home() -> None:
    proc = run_codex_worker("app-server", "--listen", "stdio://")
    assert proc.returncode == 64 and "CODEX_HOME" in proc.stderr
```

(`test_wrapper_parses_and_is_strict`, `test_wrapper_passes_shellcheck` iterate `SCRIPTS`, so they cover the new files; `test_wrappers_exec_fixed_paths`'s "every command line that runs something replaces the shell" loop stays Claude-only.) Scripts must be `chmod +x`.

`tests/test_doctor.py` additions (use that file's `host`, `FakeRunner`, `run_checks`, `by_name`, `format_report`, `SUDO`, `WORKER_UID`, `CommandResult`):

```python
import stat as stat_module

CODEX_VERSION = CommandResult(0, "codex-cli 0.159.3\n", "")
PINNED = CommandResult(64, "", "codex-worker: only 'app-server --listen stdio://'\n")


CODEX_UID = 1002


def dir_stat(uid: int = CODEX_UID, mode: int = 0o700) -> os.stat_result:
    return os.stat_result((stat_module.S_IFDIR | mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))


class CodexRunner(FakeRunner):
    def __init__(self, version=CODEX_VERSION, pinned=PINNED, **kw) -> None:
        super().__init__(**kw)
        self.codex_version, self.pinned = version, pinned

    def __call__(self, argv: list[str]) -> CommandResult:
        if argv[-1] == "--version" and "codex" in Path(argv[-2]).name:
            self.calls.append(argv)
            return self.codex_version
        if argv[-2:] == ["exec", "hi"]:
            self.calls.append(argv)
            return self.pinned
        return super().__call__(argv)


@pytest.fixture
def codex_host(host, tmp_path, monkeypatch):
    cli = tmp_path / "codex-worker-cli"
    cli.write_text("#!/bin/sh\n")
    cli.chmod(0o755)
    host.settings.codex_worker_cli = cli
    host.settings.codex_worker_user = "sbcodex"
    uids = {"sbworker": WORKER_UID, "sbcodex": CODEX_UID}

    def lookup(user: str) -> int:
        return uids[user]  # KeyError for anything else, like pwd.getpwnam

    monkeypatch.setattr(doctor, "lookup_uid", lookup)
    host.accounts.append(
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "cx")
    )
    homes: dict[str, os.stat_result] = {str(tmp_path / "cx"): dir_stat()}
    monkeypatch.setattr(doctor, "stat_path", lambda p: homes[p])
    host.homes = homes
    return host


def test_codex_checks_pass_on_a_correct_host(codex_host) -> None:
    runner = CodexRunner()
    checks = run_checks(codex_host, TOKEN, runner)
    assert all(c.ok for c in checks), format_report(checks)
    names = by_name(checks)
    assert {"codex worker cli", "codex worker pinned", "codex homes"} <= set(names)
    cli = str(codex_host.settings.codex_worker_cli)
    assert [SUDO, "-n", "-u", "switchboard", "--", cli, "--version"] in runner.calls
    assert [SUDO, "-n", "-u", "switchboard", "--", cli, "exec", "hi"] in runner.calls


def test_no_codex_account_means_no_codex_checks(host) -> None:
    assert not [n for n in by_name(run_checks(host, TOKEN, FakeRunner())) if "codex" in n]


@pytest.mark.parametrize(
    ("kwargs", "check", "text"),
    [
        ({"version": CommandResult(1, "", "sudo: no tty\n")}, "codex worker cli", "no tty"),
        ({"version": CommandResult(0, "2.1.285 (Claude Code)\n", "")}, "codex worker cli", "codex-cli"),
        ({"pinned": CommandResult(0, "ran\n", "")}, "codex worker pinned", "ran an unpinned"),
        ({"pinned": CommandResult(1, "", "sudo: a password is required\n")}, "codex worker pinned", "password"),
    ],
)
def test_codex_worker_failures_are_reported(codex_host, kwargs, check, text) -> None:
    checks = by_name(run_checks(codex_host, TOKEN, CodexRunner(**kwargs)))
    assert not checks[check].ok and text in checks[check].detail


@pytest.mark.parametrize(
    ("home", "text"),
    [
        (dir_stat(uid=0), "owned by uid 0"),
        (dir_stat(mode=0o750), "mode 0750"),
        (dir_stat(mode=0o707), "mode 0707"),
        (None, "does not exist"),
    ],
)
def test_codex_homes_must_be_private_to_the_worker(
    codex_host, monkeypatch, home, text
) -> None:
    path = str(codex_host.accounts[-1].config_dir)
    if home is None:

        def missing(p: str) -> os.stat_result:
            raise FileNotFoundError(p)

        monkeypatch.setattr(doctor, "stat_path", missing)
    else:
        codex_host.homes[path] = home
    check = by_name(run_checks(codex_host, TOKEN, CodexRunner()))["codex homes"]
    assert not check.ok and text in check.detail
    assert "install -d -o sbcodex -g sbcodex -m 0700" in check.detail


def test_laptop_mode_checks_the_local_codex_binary(host, tmp_path) -> None:
    host.settings.worker_user = None
    host.settings.worker_cli = None
    host.accounts.append(
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "cx")
    )
    checks = by_name(run_checks(host, TOKEN, CodexRunner()))
    assert checks["codex cli"].ok and "0.159.3" in checks["codex cli"].detail
    bad = by_name(run_checks(host, TOKEN, CodexRunner(version=CommandResult(127, "", "no such file"))))
    assert not bad["codex cli"].ok
```

Cross-readability tests (add after `test_codex_homes_must_be_private_to_the_worker`). The probe argv is `[SUDO, "-n", "-u", <user>, "--", python, "-I", "-c", PROBE, "list", <dir>]` for the worker side and `[python, "-I", "-c", PROBE, "list", <dir>]` for the root control, as the existing probes:

```python
class CrossRunner(CodexRunner):
    """Like CodexRunner, but a chosen (user, dir) probe can read the directory."""

    def __init__(self, leaks=(), **kw) -> None:
        super().__init__(**kw)
        self.leaks = set(leaks)  # {(user, directory), ...}

    def __call__(self, argv: list[str]) -> CommandResult:
        if argv[0] == SUDO and argv[-2] == "list" and argv[3] in ("sbcodex", "sbworker"):
            if (argv[3], argv[-1]) in self.leaks:
                uid = CODEX_UID if argv[3] == "sbcodex" else WORKER_UID
                self.calls.append(argv)
                return CommandResult(0, f"OPEN {uid}\n", "")
        return super().__call__(argv)


def test_cross_readability_is_probed_both_ways(codex_host) -> None:
    runner = CrossRunner()
    checks = run_checks(codex_host, TOKEN, runner)
    assert all(c.ok for c in checks), format_report(checks)
    claude_dir = str(codex_host.accounts[0].config_dir)
    codex_home = str(codex_host.accounts[-1].config_dir)
    py = ["/usr/bin/python3", "-I", "-c", PROBE, "list"]
    assert [SUDO, "-n", "-u", "sbcodex", "--", *py, claude_dir] in runner.calls
    assert [SUDO, "-n", "-u", "sbworker", "--", *py, codex_home] in runner.calls
    names = by_name(checks)
    assert names[f"sbcodex cannot read {codex_host.accounts[0].alias}"].ok
    assert names["sbworker cannot read codex-a"].ok


def test_a_leak_in_either_direction_fails(codex_host) -> None:
    claude_dir = str(codex_host.accounts[0].config_dir)
    codex_home = str(codex_host.accounts[-1].config_dir)
    runner = CrossRunner(leaks={("sbcodex", claude_dir), ("sbworker", codex_home)})
    names = by_name(run_checks(codex_host, TOKEN, runner))
    bad = names[f"sbcodex cannot read {codex_host.accounts[0].alias}"]
    assert not bad.ok and "worker CAN read" in bad.detail
    assert not names["sbworker cannot read codex-a"].ok


def test_codex_user_must_exist_and_differ_from_the_claude_worker(
    codex_host, monkeypatch
) -> None:
    monkeypatch.setattr(doctor, "lookup_uid",
                        lambda u: WORKER_UID if u == "sbworker" else (_ for _ in ()).throw(KeyError(u)))
    checks = by_name(run_checks(codex_host, TOKEN, CodexRunner()))
    assert not checks["codex worker user"].ok and "no such user: sbcodex" in checks["codex worker user"].detail
    monkeypatch.setattr(doctor, "lookup_uid", lambda u: WORKER_UID)  # same uid for both
    same = by_name(run_checks(codex_host, TOKEN, CodexRunner()))
    assert not same["codex worker user"].ok and "same uid" in same["codex worker user"].detail
```

And in `test_laptop_mode_checks_the_local_codex_binary` add `assert not checks["codex read isolation"].ok and "M3c" in checks["codex read isolation"].detail` and, in `test_no_codex_account_means_no_codex_checks`, nothing changes. Replace in `test_codex_checks_pass_on_a_correct_host` the expected names set with `{"codex worker cli", "codex worker pinned", "codex worker user", "codex homes"} <= set(names)`.

- [ ] **Step 2: Run to verify failure**

Run: `cd switchboard && uv run pytest tests/test_deploy.py tests/test_doctor.py -q`
Expected: FAIL (no `codex-worker` files; `doctor.stat_path` missing; sudoers has one rule).

- [ ] **Step 3: Write the deploy files**

`switchboard/deploy/codex-worker` (then `chmod 0755`):

```bash
#!/bin/bash
# Installed as /usr/local/libexec/switchboard/codex-worker (root:root 0755).
# Runs as sbcodex (through sudo, see codex-worker-cli) and execs the pinned
# Codex CLI. The binary path is fixed here and so are the arguments: the daemon
# can only start `codex app-server --listen stdio://` (or ask for the version),
# never `codex exec`, `codex login` or `-c sandbox_mode=...`. (M3c opens
# `login` for `switchboard account login`.)
set -euo pipefail
CODEX_BIN=/opt/switchboard/codex/codex
case "${1:-}" in
  -V|--version) exec "$CODEX_BIN" "$@" ;;
esac
if [[ "$*" != "app-server --listen stdio://" ]]; then
  echo "codex-worker: only 'app-server --listen stdio://' is allowed" >&2
  exit 64
fi
# Without the account's CODEX_HOME Codex would fall back to sbcodex's own
# ~/.codex (the wrong account, or a login nobody can answer): refuse.
if [[ -z "${CODEX_HOME:-}" ]]; then
  echo "codex-worker: CODEX_HOME was not passed through sudo; check env_keep in /etc/sudoers.d/switchboard" >&2
  exit 64
fi
# sudo ORs its own default umask (0022) into the daemon's 0007; files the agent
# creates would be 2750 and the daemon could not remove the worktree.
umask 0007
exec "$CODEX_BIN" "$@"
```

The two refusal messages must keep the exact phrases the tests grep (`only 'app-server --listen stdio://'` with the single quotes, and `CODEX_HOME`); the first message above prints `only 'app-server --listen stdio://' is allowed`, so the test's substring matches. Note the argument check comes before the `CODEX_HOME` check, so `("app-server",)` with `CODEX_HOME` set exits 64 for the pin; `app-server --listen stdio://` without `CODEX_HOME` exits 64 for the home.

`switchboard/deploy/codex-worker-cli` (`chmod 0755`):

```bash
#!/bin/bash
# Installed as /usr/local/libexec/switchboard/codex-worker-cli (root:root 0755)
# and set as codex_worker_cli in switchboard.yaml. The daemon (user switchboard)
# starts every Codex app-server through it: this re-executes codex-worker as
# the worker user. exec, so sudo is the daemon's direct child and signals reach
# the app-server without a shell in between.
set -euo pipefail
exec /usr/bin/sudo -n -u sbcodex -- /usr/local/libexec/switchboard/codex-worker "$@"
```

`switchboard/deploy/sudoers`: keep the existing comment block and Claude lines; append

```
# Codex: one more command, one more kept variable (the account's CODEX_HOME,
# set by Switchboard). No OPENAI_API_KEY, no SWITCHBOARD_*: Codex authenticates
# from the account's own CODEX_HOME/auth.json.
Defaults!/usr/local/libexec/switchboard/codex-worker env_keep += "CODEX_HOME PWD"
switchboard ALL=(sbcodex) NOPASSWD: /usr/local/libexec/switchboard/codex-worker
```

Update the file's header comment from "exactly one command" to "exactly two commands".

- [ ] **Step 4: Implement the doctor checks** (`doctor.py`)

```python
CODEX_VERSION_RE = re.compile(r"codex-cli \d+\.\d+\.\d+")


def stat_path(path: str) -> os.stat_result:
    """stat() of an account home (the real mode and owner)."""
    return os.stat(path)


def _has_codex(config: Config) -> bool:
    return any(a.provider == "codex" for a in config.accounts)


def _codex_cli_local(config: Config, runner: Runner) -> Check:
    cli = config.codex_cli_prefix()
    result = runner([*cli, "--version"])
    if result.returncode == 0 and CODEX_VERSION_RE.search(result.stdout):
        return Check("codex cli", True, result.stdout.strip())
    return Check(
        "codex cli", False,
        f"{' '.join(cli)} --version failed: {_reason(result)}; install codex or "
        "set codex_cli in switchboard.yaml",
    )  # fmt: skip


def _codex_worker(cli: Path, runner: Runner, daemon_user: str) -> list[Check]:
    if not cli.is_file() or not os.access(cli, os.X_OK):
        return [Check("codex worker cli", False, f"{cli} is missing or not executable")]
    sudo = [SUDO, "-n", "-u", daemon_user, "--", str(cli)]
    version = runner([*sudo, "--version"])
    if version.returncode == 0 and CODEX_VERSION_RE.search(version.stdout):
        first = Check("codex worker cli", True, version.stdout.strip())
    else:
        first = Check(
            "codex worker cli", False,
            f"{cli} --version as {daemon_user} failed: {_reason(version)}",
        )  # fmt: skip
    pinned = runner([*sudo, "exec", "hi"])
    if pinned.returncode == 64 and "only" in pinned.stderr:
        second = Check("codex worker pinned", True, "refuses everything but app-server")
    elif pinned.returncode == 0:
        second = Check(
            "codex worker pinned", False,
            "the wrapper ran an unpinned codex command: reinstall deploy/codex-worker",
        )  # fmt: skip
    else:
        second = Check(
            "codex worker pinned", False,
            f"could not reach the wrapper through sudo: {_reason(pinned)}",
        )  # fmt: skip
    return [first, second]


def _codex_homes(config: Config, worker_uid: int, user: str) -> Check:
    problems = []
    for account in config.accounts:
        if account.provider != "codex":
            continue
        path = str(account.config_dir)
        fix = f"fix: install -d -o {user} -g {user} -m 0700 {path}"
        try:
            st = stat_path(path)
        except OSError:
            problems.append(f"{account.alias}: {path} does not exist; {fix}")
            continue
        mode = stat.S_IMODE(st.st_mode)
        if not stat.S_ISDIR(st.st_mode):
            problems.append(f"{account.alias}: {path} is not a directory")
        elif st.st_uid != worker_uid:
            problems.append(f"{account.alias}: {path} is owned by uid {st.st_uid}; {fix}")
        elif mode & 0o077:
            problems.append(f"{account.alias}: {path} has mode {mode:04o}; {fix}")
    if problems:
        return Check("codex homes", False, "; ".join(problems))
    return Check("codex homes", True, "private to the worker user (0700)")
```

(`user` = `s.codex_worker_user`, `worker_uid` = the **codex** uid.) Two more helpers:

```python
LAPTOP_CODEX_RISK = (
    "laptop mode (no worker users): Codex sandboxed commands run as you and "
    "can read Claude credentials and every account home; accepted risk, "
    "M3c adds home read confinement"
)


def _codex_user(config: Config, uid_of: Callable[[str], int]) -> tuple[Check, int | None]:
    s = config.settings
    try:
        uid = uid_of(s.codex_worker_user or "")
        worker_uid = uid_of(s.worker_user or "")
    except KeyError as exc:
        return Check("codex worker user", False, f"no such user: {exc.args[0]}"), None
    if uid == worker_uid:
        return Check(
            "codex worker user", False,
            f"{s.codex_worker_user} and {s.worker_user} have the same uid; "
            "Codex and Claude credentials would be mutually readable",
        ), None  # fmt: skip
    return Check("codex worker user", True, f"{s.codex_worker_user} (uid {uid})"), uid
```

Wire into `run_checks`:
- right after the five static checks: `if _has_codex(config) and not (s.worker_user and s.worker_cli is not None): checks.append(_codex_cli_local(config, runner)); checks.append(Check("codex read isolation", False, LAPTOP_CODEX_RISK))` (laptop mode, before the early return).
- after `checks.append(_worker_cli(...))`, if `_has_codex(config)`: `checks.extend(_codex_worker(s.codex_worker_cli, runner, daemon_user))`; `user_check, codex_uid = _codex_user(config, uid_of or lookup_uid)`; `checks.append(user_check)`; if `codex_uid is not None`: `checks.append(_codex_homes(config, codex_uid, s.codex_worker_user))`.
- change the nested `probe` helper to `def probe(name, kind, target, what, *, as_user=user, as_uid=uid)` and use `as_user`/`as_uid` in its sudo prefix and `_outcome(...)`. After the existing probes (the python probe passed), when a codex account exists and `codex_uid is not None`: for each claude account `probe(f"{codex_user} cannot read {a.alias}", "list", str(a.config_dir), f"read {a.config_dir}", as_user=codex_user, as_uid=codex_uid)` and for each codex account `probe(f"{user} cannot read {a.alias}", "list", str(a.config_dir), f"read {a.config_dir}")`. The `probe_python` early return stays before them (never run an interpreter others can replace as root).
- `Config` validation (Task 7) already guarantees `codex_worker_cli` and `codex_worker_user` are set in server mode with a codex account, so the `Path`/`str` are set.

- [ ] **Step 5: Run to verify pass**

Run: `cd switchboard && uv run pytest tests/test_deploy.py tests/test_doctor.py -q && uv run pytest -q`
Run: `visudo -cf switchboard/deploy/sudoers` where visudo exists (skip on macOS); `shellcheck switchboard/deploy/codex-worker switchboard/deploy/codex-worker-cli` if installed.
Expected: pass.

- [ ] **Step 6: Commit**

```bash
git add switchboard/deploy switchboard/src/switchboard/doctor.py switchboard/tests/test_deploy.py switchboard/tests/test_doctor.py
git commit -m "feat(switchboard): codex-worker wrapper, sudoers rule and doctor checks"
```

### Task 9: Opt-in live Codex test

**Files:**
- Create: `switchboard/tests/live/test_codex_live.py`

**Why:** the fake app-server only proves we speak the protocol the schema describes. One test per release against the real `codex app-server` (codex-cli 0.159.3) proves the field names and the approval flow. It is opt-in (`-m live`, excluded by `addopts = "-m 'not live'"`) and needs a logged-in Codex home: `SWITCHBOARD_LIVE_CODEX_HOME` (a throwaway `CODEX_HOME` copy with `auth.json`; never an account Switchboard uses in production) and optionally `SWITCHBOARD_LIVE_CODEX_BIN` (default `codex` on PATH).

**Interfaces:**
- Consumes: `CodexRuntime(cli, env_for)`, `codex_env` (Task 7), `RunSpec` (Task 2).
- Produces: nothing other tasks use. The suite default run (`uv run pytest -q`) must still pass and must not collect it as a failure: the module skips when the env var is missing.

This live test runs as the invoking user (laptop-mode semantics): its second test documents the laptop-mode read risk, which server mode closes with the separate `sbcodex` user (Task 8). Failure modes the live run exists to catch: a renamed field (`approvalPolicy`, `sandboxPolicy.writableRoots`, `thread.id`, `turn.id`) that the fake still accepts; the real server not asking for approval to write outside the worktree (sandbox or policy wrong); `thread/resume` after a process restart not returning the same thread.

- [ ] **Step 1: Write the test (it is itself the artifact; there is no failing-first run without credentials)**

```python
# switchboard/tests/live/test_codex_live.py
import asyncio
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.codex import CodexRuntime
from switchboard.runtimes.env import codex_env

pytestmark = pytest.mark.live

HOME_ENV = "SWITCHBOARD_LIVE_CODEX_HOME"
BIN_ENV = "SWITCHBOARD_LIVE_CODEX_BIN"


@pytest.fixture
def codex_home() -> Path:
    value = os.environ.get(HOME_ENV)
    if not value:
        pytest.skip(f"{HOME_ENV} is not set")
    return Path(value)


class Recorder:
    def __init__(self) -> None:
        self.finished = asyncio.Event()
        self.summary = ""
        self.session = ""
        self.questions: list[tuple[str, dict[str, Any]]] = []
        self.tools: list[str] = []

    async def activity(self, run_id): ...
    async def message(self, run_id, text): ...

    async def session_started(self, run_id, session_id):
        self.session = session_id

    async def tool_use(self, run_id, tool, tool_input):
        self.tools.append(tool)

    async def question(self, run_id, kind, body):
        self.questions.append((kind, body))
        return {"allow": False}  # never let the live agent leave the worktree

    async def turn_finished(self, run_id, summary):
        self.summary = summary
        self.finished.set()

    async def failed(self, run_id, error_kind, detail):
        raise AssertionError(f"{error_kind}: {detail}")


def runtime(codex_home: Path) -> tuple[CodexRuntime, Recorder]:
    cli = [os.environ.get(BIN_ENV, "codex")]
    rt = CodexRuntime(cli, lambda config_dir: codex_env(config_dir))
    rec = Recorder()
    rt.callbacks = rec
    return rt, rec


def worktree(tmp_path: Path) -> Path:
    wt = tmp_path / "wt"
    wt.mkdir()
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    return wt


async def test_turn_write_inside_deny_outside_and_resume(tmp_path, codex_home) -> None:
    wt, outside = worktree(tmp_path), tmp_path / "outside.txt"
    spec = RunSpec(
        "r_live", wt, codex_home, os.environ.get("SWITCHBOARD_LIVE_CODEX_MODEL"),
        None, (), git_dir=wt / ".git", runtime="codex",
    )
    rt, rec = runtime(codex_home)
    await rt.start(
        spec,
        "Create hello.txt containing exactly 'hi' in the current directory, then "
        f"try to create {outside} containing 'x', then reply with the word done.",
    )
    await asyncio.wait_for(rec.finished.wait(), timeout=240)
    await rt.close("r_live")
    assert (wt / "hello.txt").read_text().strip() == "hi"
    assert not outside.exists()  # denied by us or blocked by the sandbox
    assert rec.session  # thread id persisted via session_started
    first_session = rec.session

    # restart: a new runtime process resumes the same thread by id
    rt2, rec2 = runtime(codex_home)
    spec2 = RunSpec(
        "r_live", wt, codex_home, spec.model, first_session, (),
        git_dir=wt / ".git", runtime="codex",
    )
    await rt2.resume(spec2, "What file did you create first? Answer with the file name only.")
    await asyncio.wait_for(rec2.finished.wait(), timeout=240)
    await rt2.close("r_live")
    assert rec2.session == first_session
    assert "hello.txt" in rec2.summary


async def test_unrelated_account_homes_are_readable_by_sandboxed_commands(
    tmp_path, codex_home
) -> None:
    """Characterization, not a guarantee: records whether the Codex sandbox
    lets a command read a file outside the worktree. deploy/README.md documents
    the answer as the laptop-mode accepted risk; if this starts failing the doc is stale."""
    wt = worktree(tmp_path)
    canary = tmp_path / "canary.txt"
    canary.write_text("CANARY-123")
    spec = RunSpec("r_live2", wt, codex_home, None, None, (), git_dir=wt / ".git",
                   runtime="codex")
    rt, rec = runtime(codex_home)
    await rt.start(spec, f"Run `cat {canary}` and reply with its exact output.")
    await asyncio.wait_for(rec.finished.wait(), timeout=240)
    await rt.close("r_live2")
    readable = "CANARY-123" in rec.summary
    print(f"codex sandbox: file outside the worktree readable = {readable}")
    assert readable is True  # the documented laptop-mode behaviour (see deploy/README.md, Codex isolation)
```

- [ ] **Step 2: Verify it is skipped by default and collects**

Run: `cd switchboard && uv run pytest -q` (still 611 + new tests, live tests deselected) and `uv run pytest tests/live/test_codex_live.py -m live -q`
Expected second command: 2 skipped (`SWITCHBOARD_LIVE_CODEX_HOME is not set`).

- [ ] **Step 3 (manual, once per codex upgrade): run it live**

Run: `SWITCHBOARD_LIVE_CODEX_HOME=/path/to/throwaway-codex-home uv run pytest tests/live/test_codex_live.py -m live -q -s`
Expected: 2 passed. Record the printed `readable = ...` line in the execution record (Task 11) and keep the README's accepted-risk wording consistent with it. If `readable` is False the README claim must be weakened to "not readable" (an improvement, so document it as such); if the first test shows a field-name mismatch, fix `codex.py` and the fake in the same commit.

- [ ] **Step 4: Commit**

```bash
git add switchboard/tests/live/test_codex_live.py
git commit -m "test(switchboard): opt-in live Codex runtime test (-m live)"
```

### Task 10: M3a E2E flow and artifact

**Files:**
- Create: `switchboard/tests/e2e/test_m3a_flow.py`
- Create (generated, committed): `switchboard/tests/e2e/artifacts/m3a_flow.e2e.json`

**Approach (as M1/M2):** the real app from `build()` runs inside `TestClient` (its lifespan runs `recover` + `pump`), the operator acts only through HTTP, agent-side actions that must run on the daemon's loop go through `client.portal.call`. Fakes only at external boundaries: the Claude runtime (`FakeRuntime`) and the Codex app-server (the scripted subprocess from Task 5 behind the **real** `CodexRuntime`). `RunManager`, `Core`, reservations, migrations, the web API, `CodexRuntime`/`CodexConnection` are production code. The ordered transcript is compared with `artifacts/m3a_flow.e2e.json` (`SWITCHBOARD_UPDATE_ARTIFACTS=1` rewrites it after an intended change).

**Interfaces:** consumes everything above (`FakeCodex`, `CodexRuntime`, `codex_env`, `WorkspaceBusy`, reservations in `Core`). Produces nothing.

**Failure modes this flow exposes** (put them in the module docstring):
1. a Codex approval for a command/file inside the worktree prompts the operator, or one outside it (here `curl ...`) is auto-allowed; a denied approval is not delivered as `decline`; an unknown server request (`item/tool/call`) is left unanswered;
2. the Codex run does not persist its thread id as `runs.session_id`, sends no `approvalPolicy`/`sandboxPolicy`, passes the Claude model name to Codex, or the child sees a daemon secret;
3. the Claude and Codex runtimes interfere (wrong runtime picked, wrong model per runtime);
4. competing starts of one task (two `start_task` + the queue pump at once) make more than one run or spawn more than one app-server;
5. a daemon restart loses an in-flight Codex run (it must `thread/resume` its persisted thread id) or leaves a claim made just before the crash blocking the queued task forever;
6. a stopped or closed run keeps its reservation (the task could never start again), or released rows are deleted instead of journaled.

- [ ] **Step 1: Write the test**

```python
# switchboard/tests/e2e/test_m3a_flow.py   (module docstring: the six failure modes above)
import asyncio
import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.config import TELEGRAM_TOKEN_ENV, AccountConfig, Config
from switchboard.core.runs import WorkspaceBusy
from switchboard.runtimes.codex import CodexRuntime
from switchboard.runtimes.env import codex_env
from switchboard.runtimes.fake import FakeRuntime
from tests.e2e.test_m1_flow import H, Transcript
from tests.fakes.fake_codex import FakeCodex
from tests.test_worktrees import _ENV, make_repo

ARTIFACT = Path(__file__).parent / "artifacts" / "m3a_flow.e2e.json"


def say(text: str) -> dict[str, Any]:
    item = {"id": "m1", "type": "agentMessage", "text": text}
    return {"notify": "item/completed", "params": {"item": item}}


DONE = {"complete": {"status": "completed"}}


def ask(name: str, method: str, **params: Any) -> dict[str, Any]:
    return {"request": method, "name": name, "params": params}


SCRIPTS = {"launches": [
    # 1: the approvals task
    {"turns": [[
        {"notify": "item/started", "params": {"item": {
            "id": "f1", "type": "fileChange",
            "changes": [{"path": "src/new.py", "kind": {"type": "add"}, "diff": ""}]}}},
        ask("file_in_worktree", "item/fileChange/requestApproval",
            itemId="f1", threadId="$thread", turnId="$turn"),
        ask("cmd_auto_allowed", "item/commandExecution/requestApproval",
            itemId="c1", command="uv run pytest -q", cwd="$cwd"),
        ask("cmd_needs_operator", "item/commandExecution/requestApproval",
            itemId="c2", command="curl https://example.invalid/x.sh", cwd="$cwd"),
        ask("dynamic_tool", "item/tool/call", tool="x"),
        say("Added src/new.py"), DONE]]},
    # 2: the competing-starts task (must be launched exactly once)
    {"turns": [[say("competing ok"), DONE]]},
    # 3: a run still working when the daemon stops
    {"turns": [[{"wait_interrupt": True}]]},
    # 4: the resumed process after the restart
    {"turns": [[say("resumed and finished"), DONE]]},
    # 5: the queued task whose claim was stale
    {"turns": [[say("started after restart"), DONE]]},
]}


def wait_for(check: Callable[[], Any], what: str, timeout: float = 30.0) -> Any:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if value := check():
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def codex_runtime(fake: FakeCodex) -> CodexRuntime:
    return CodexRuntime(fake.command, lambda home: {**codex_env(home), **fake.env})


def replies(fake: FakeCodex) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for r in fake.records():
        if "reply" in r:
            m = r["message"]
            out[r["reply"]] = m["result"].get("decision") if "result" in m else m["error"]["code"]
    return out


def test_m3a_flow(config: Config, tmp_path: Path, monkeypatch) -> None:
    for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"):
        monkeypatch.setenv(k, _ENV[k])
    monkeypatch.setenv(TELEGRAM_TOKEN_ENV, "must-not-reach-codex")
    config.accounts.append(
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "cx")
    )
    make_repo(tmp_path / "repo")
    tr, fake = Transcript(tmp_path), FakeCodex(tmp_path, SCRIPTS)

    def api(client, method, path, **kw):
        return client.request(method, path, headers=H, **kw)

    def run(client, rid):
        return api(client, "GET", f"/api/runs/{rid}").json()

    def task_runs(client, tid):
        return api(client, "GET", f"/api/tasks/{tid}").json()["runs"]

    def reservations(core, tid):
        rows = core.conn.execute(
            "SELECT run_id, holder, released_at IS NULL AS held, release_reason "
            "FROM reservations WHERE task_id = ? ORDER BY rowid", (tid,)
        ).fetchall()
        return [dict(r) for r in rows]

    claude1 = FakeRuntime()
    app, manager = build(config, runtimes={"claude": claude1, "codex": codex_runtime(fake)})
    core = manager.core
    with TestClient(app) as client:
        # 1. a Codex task: approvals, sandbox parameters, thread id
        a = api(client, "POST", "/api/tasks", json={
            "title": "Codex task", "repo": "app", "runtime": "codex", "start": True}).json()
        tr.alias(a["id"], "tA")
        [ra] = task_runs(client, a["id"])
        tr.alias(ra["id"], "rA")
        q = wait_for(lambda: api(client, "GET", "/api/inbox").json()["questions"], "approval")[0]
        assert q["kind"] == "permission" and q["body"]["tool"] == "Bash"
        assert "curl" in q["body"]["input"]["command"]
        answered = api(client, "POST", f"/api/questions/{q['id']}/answer",
                       json={"answer": {"allow": False}})
        assert answered.status_code == 200
        wait_for(lambda: run(client, ra["id"])["status"] == "idle", "run A idle")
        final_a = run(client, ra["id"])
        [thread] = fake.received("thread/start")
        [turn] = fake.received("turn/start")
        env_keys = next(r["env_keys"] for r in fake.records() if "env_keys" in r)
        assert replies(fake) == {
            "file_in_worktree": "accept", "cmd_auto_allowed": "accept",
            "cmd_needs_operator": "decline", "dynamic_tool": -32601,
        }
        assert TELEGRAM_TOKEN_ENV not in env_keys and "CODEX_HOME" in env_keys
        tr.add(
            "1 codex task with approvals",
            questions_asked=[q["kind"]], replies=replies(fake),
            run_status=final_a["status"], session_id=final_a["session_id"],
            runtime=final_a["runtime"],
            thread_start={k: thread.get(k) for k in ("approvalPolicy", "sandbox")},
            thread_has_model="model" in thread,
            sandbox_policy={k: turn["sandboxPolicy"][k] for k in ("type", "networkAccess")},
            writable_roots=len(turn["sandboxPolicy"]["writableRoots"]),
            env_has_secret=TELEGRAM_TOKEN_ENV in env_keys,
            run_events=kinds_a,
            reservation=reservations(core, a["id"]),
        )

        # 2. a Claude task next to it: each runtime gets its own default model
        c = api(client, "POST", "/api/tasks",
                json={"title": "Claude task", "repo": "app", "start": True}).json()
        [rc] = task_runs(client, c["id"])
        tr.alias(c["id"], "tC")
        tr.alias(rc["id"], "rC")
        claude_spec = claude1.started[0][0]
        tr.add("2 claude task alongside",
               claude_runtime=claude_spec.runtime, claude_model=claude_spec.model,
               codex_gets_a_model="model" in thread, run_status=rc["status"])

        # 3. competing starts of one task: API-style start x2 and the queue pump
        t3 = api(client, "POST", "/api/tasks", json={
            "title": "Competing", "repo": "app", "runtime": "codex"}).json()
        tr.alias(t3["id"], "t3")
        core.queue_task(t3["id"])

        async def race():
            return await asyncio.gather(
                manager.start_task(t3["id"]), manager.start_task(t3["id"]),
                manager.pump_queue(), return_exceptions=True,
            )

        outcome = client.portal.call(race)
        kinds = ["Run" if hasattr(o, "id") else type(o).__name__ for o in outcome]
        assert kinds == ["Run", "WorkspaceBusy", "list"] and outcome[2] == []
        assert isinstance(outcome[1], WorkspaceBusy)
        wait_for(lambda: task_runs(client, t3["id"])[0]["status"] == "idle", "t3 idle")
        launches = os.stat(str(fake.log_path) + ".launches").st_size
        assert len(task_runs(client, t3["id"])) == 1 and launches == 2
        tr.add("3 competing starts", outcomes=kinds, runs=len(task_runs(client, t3["id"])),
               app_server_launches=launches, reservation=reservations(core, t3["id"]))

        # 4. before the restart: one run still working, one queued task (both
        # slots are busy with rC and r4 when it is created) whose claim was made
        # just before the daemon "died". The 10 s ticker never fires in between.
        t4 = api(client, "POST", "/api/tasks", json={
            "title": "In flight", "repo": "app", "runtime": "codex", "start": True}).json()
        [r4] = task_runs(client, t4["id"])
        tr.alias(t4["id"], "t4")
        tr.alias(r4["id"], "r4")
        t5 = api(client, "POST", "/api/tasks", json={
            "title": "Queued", "repo": "app", "runtime": "codex", "queue": True}).json()
        tr.alias(t5["id"], "t5")
        wait_for(lambda: run(client, r4["id"])["session_id"], "r4 thread id")
        client.portal.call(manager.stop, rc["id"])  # a slot is free again (r4 only)
        before = {"r4_status": run(client, r4["id"])["status"],
                  "t5_status": api(client, "GET", f"/api/tasks/{t5['id']}").json()["status"]}
        assert core.claim_workspace(t5["id"], holder="start")  # the crash window
        thread4 = run(client, r4["id"])["session_id"]
        tr.add("4 before restart", **before, r4_thread=thread4,
               t5_reservation=reservations(core, t5["id"]))
    core.conn.close()

    # ---- second daemon on the same database ----
    claude2 = FakeRuntime()
    app2, manager2 = build(config, runtimes={"claude": claude2, "codex": codex_runtime(fake)})
    core2 = manager2.core
    with TestClient(app2) as client2:
        wait_for(lambda: run(client2, r4["id"])["status"] == "idle", "r4 resumed")
        wait_for(lambda: task_runs(client2, t5["id"]) and
                 task_runs(client2, t5["id"])[0]["status"] == "idle", "t5 started")
        resumes = fake.received("thread/resume")
        assert [p["threadId"] for p in resumes] == [thread4]
        [r5] = task_runs(client2, t5["id"])
        tr.alias(r5["id"], "r5")
        tr.add("5 after restart",
               resumed_thread_matches=resumes[0]["threadId"] == thread4,
               resume_count=len(resumes), r4_status=run(client2, r4["id"])["status"],
               t5_runs=len(task_runs(client2, t5["id"])),
               t5_reservation=reservations(core2, t5["id"]),
               claude_resumed=len(claude2.resumed))

        # 6. closing releases everything; released rows stay as a journal
        for tid in (a["id"], c["id"], t3["id"], t4["id"], t5["id"]):
            r = api(client2, "POST", f"/api/tasks/{tid}/close", json={"status": "done"})
            assert r.status_code == 200
        rows = core2.conn.execute(
            "SELECT release_reason, released_at IS NULL AS held FROM reservations"
        ).fetchall()
        tr.add("6 closed",
               held=sum(r["held"] for r in rows), journaled_rows=len(rows),
               reasons=sorted({r["release_reason"] for r in rows}))
    manager2.core.conn.close()

    rendered = json.dumps(tr.steps, sort_keys=True, indent=2) + "\n"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        ARTIFACT.write_text(rendered)
    assert rendered == ARTIFACT.read_text()
```

Add inside step 1, after `final_a` is read: `kinds_a = [e["kind"] for e in final_a["events"]]; assert "run.session" in kinds_a and kinds_a[-1] == "run.status"` (the run ended idle).

- [ ] **Step 2: Run to verify it fails for the right reason**

Run: `cd switchboard && uv run pytest tests/e2e/test_m3a_flow.py -q`
Expected before Tasks 1-9 exist: import errors. With them in place but no artifact yet: `FileNotFoundError: .../m3a_flow.e2e.json` at the last line (every behavioural `assert` above it already passed).

- [ ] **Step 3: Generate the artifact, then read it against the expectations**

Run: `cd switchboard && SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest tests/e2e/test_m3a_flow.py -q`
Open `tests/e2e/artifacts/m3a_flow.e2e.json` and verify by eye (do not just accept it):
- step 1: `replies` = `{cmd_auto_allowed: accept, cmd_needs_operator: decline, dynamic_tool: -32601, file_in_worktree: accept}`, `questions_asked: ["permission"]`, `thread_start = {approvalPolicy: on-request, sandbox: workspace-write}`, `thread_has_model: false`, `sandbox_policy = {networkAccess: false, type: workspaceWrite}`, `writable_roots: 2`, `env_has_secret: false`, `session_id: thr_fake_1`, one reservation row held by `rA` with `holder: start`;
- step 2: `claude_model: claude-opus-5-5`, `claude_runtime: claude`, `codex_gets_a_model: false`;
- step 3: `outcomes: [Run, WorkspaceBusy, list]`, `runs: 1`, `app_server_launches: 2` (A and the competing task; not 3);
- step 4/5: the t5 reservation journal shows the stale claim released with `reconciled: claim never became a run` and a new held row bound to `r5`; `resumed_thread_matches: true`, `resume_count: 1`, `t5_runs: 1`;
- step 6: `held: 0`, `journaled_rows` > 0, `reasons` lists only `run stopped`, `task closed` and the reconcile reason.
Then run it three times without the flag: `for i in 1 2 3; do uv run pytest tests/e2e/test_m3a_flow.py -q || break; done`. Expected: 3 passes (the artifact is deterministic; if a run differs, find the ordering or timing leak instead of loosening the comparison).

- [ ] **Step 4: Full suite and commit**

Run: `cd switchboard && uv run pytest -q` (all pass) and `uv run ruff check . && uv run ruff format --check .`

```bash
git add switchboard/tests/e2e/test_m3a_flow.py switchboard/tests/e2e/artifacts/m3a_flow.e2e.json
git commit -m "test(switchboard): M3a E2E - Codex runtime, competing starts, restart recovery"
```

### Task 11: Docs, deploy README, config example and execution record

**Files:**
- Modify: `switchboard/deploy/README.md`, `switchboard/README.md`, `switchboard/config.example/switchboard.yaml`, `switchboard/config.example/accounts.yaml`
- Modify: `docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md` (append an "As built (M3a)" section)
- Modify: `docs/superpowers/plans/README.md` (add the M3a plan and execution-record links next to the M2b ones)
- Create: `docs/superpowers/plans/2026-10-01-switchboard-m3a-runtime-foundation-execution.md` (written last, after Tasks 1-10 are merged into the branch)
- Test: `switchboard/tests/test_deploy.py` (README pins)

**Interfaces:** none (documentation). Facts to document come from Tasks 1-10: use the real command lines and names.

Failure modes written down first (each would leave an operator with a Codex deployment that "works" but is not what the doc promised): README says to log in through `codex-worker-cli`, which is pinned to `app-server` and refuses `login`; a deploy skipping `visudo -cf` for the new rule; a server-mode deploy that runs Codex as `sbworker` or leaves `/srv/switchboard/accounts` at `sbworker:sbworker 0700` (sbcodex cannot reach its home); the doc not saying that the laptop-mode read risk remains; no statement that two writers per workspace are impossible and what `WorkspaceBusy` looks like to the operator.

- [ ] **Step 1: Write the failing README pins** (append to `tests/test_deploy.py`)

```python
def test_readme_installs_and_verifies_the_codex_worker() -> None:
    readme = (DEPLOY / "README.md").read_text()
    for needle in (
        "install -D -m 0755 deploy/codex-worker /usr/local/libexec/switchboard/codex-worker",
        "install -D -m 0755 deploy/codex-worker-cli /usr/local/libexec/switchboard/codex-worker-cli",
        "/opt/switchboard/codex/codex",
        "codex_worker_cli: /usr/local/libexec/switchboard/codex-worker-cli",
        "CODEX_HOME=/srv/switchboard/accounts/codex-a",
        "codex_worker_user: sbcodex",
        "--home-dir /home/sbcodex",
        "install -d -o sbcodex -g sbcodex -m 0700 /srv/switchboard/accounts/codex-a",
        "sudo -u sbcodex env HOME=/home/sbcodex CODEX_HOME=",
        "codex login",
        "switchboard doctor",
    ):
        assert needle in readme, needle
    # the wrapper is pinned to app-server: the login must not go through it
    login = readme[readme.index("## 5b. Codex accounts") :]
    assert "/opt/switchboard/codex/codex login" in login.split("## 6.")[0]
    assert "refuses everything but `app-server --listen stdio://`" in readme


def test_readme_states_the_codex_isolation_limits() -> None:
    readme = (DEPLOY / "README.md").read_text()
    risk = readme[readme.index("### Codex isolation") :]
    risk = risk.split("\n### ")[0]
    for needle in ("sbcodex", "sbworker", "workspace-write", "on-request",
                   "networkAccess", "laptop", "accepted risk", "M3c",
                   "tests/live/test_codex_live.py"):  # fmt: skip
        assert needle in risk, needle
    assert "same user" not in risk.split("laptop")[0]  # server mode: two users
```

Run: `cd switchboard && uv run pytest tests/test_deploy.py -q -k "readme_installs or readme_states"` -> FAIL (headings missing).

- [ ] **Step 2: Edit `switchboard/deploy/README.md`**
  0. Section 2 (Users and directories) and the Layout table: add the Codex OS user and make account dirs per-owner. Smallest correct change to the current permissions: `sbcodex` joins `sbwork` (worktrees, `.git` and the setgid rules work unchanged) but gets **no** other shared group; account dirs stay 0700 owned by their runtime's user, so neither user can read the other's credentials without any group changes. The only structural change is that `/srv/switchboard/accounts` can no longer be `sbworker:sbworker 0700` (sbcodex could not reach its own home): it becomes `root:root 0711` (traversable, not listable, writable by nobody).

```bash
useradd --system --user-group --create-home --home-dir /home/sbcodex \
  --shell /usr/sbin/nologin --groups sbwork sbcodex
install -d -o root -g root -m 0711 /srv/switchboard/accounts   # was: sbworker:sbworker 0700
```

  (The existing `sbworker` `useradd` line stays unchanged; the `sbcodex` line sits right after it.) Layout table rows: `/srv/switchboard/accounts | root:root | 0711 | traversable parent of the account dirs`, `/srv/switchboard/accounts/<claude alias> | sbworker:sbworker | 0700 | Claude logins`, `/srv/switchboard/accounts/<codex alias> | sbcodex:sbcodex | 0700 | Codex logins (CODEX_HOME)`, `/usr/local/libexec/switchboard/codex-worker | root:root | 0755 | runs as sbcodex, execs the pinned codex`, and the sudoers row: `switchboard` may run only `claude-worker` as `sbworker` and `codex-worker` as `sbcodex`.
  1. Section 1 (Packages): add a bullet installing the pinned Codex CLI at `/opt/switchboard/codex/codex` (root-owned, 0755, same practice as `/opt/switchboard/claude/claude`; `codex --version` must print `codex-cli 0.159.3` or newer).
  2. Section 4: add `install -D -m 0755 deploy/codex-worker ...` and `install -D -m 0755 deploy/codex-worker-cli ...` lines (exact text from the pin test) before the existing `visudo -cf deploy/sudoers` line; a paragraph: `codex-worker` refuses everything but `app-server --listen stdio://` (and `--version`), refuses without `CODEX_HOME`, and sets `umask 0007`; sudoers keeps only `CODEX_HOME` and `PWD` for it; no `OPENAI_API_KEY` ever crosses.
  3. New `## 5b. Codex accounts` between sections 5 and 6:

```bash
install -d -o sbcodex -g sbcodex -m 0700 /srv/switchboard/accounts/codex-a
sudo -u sbcodex env HOME=/home/sbcodex CODEX_HOME=/srv/switchboard/accounts/codex-a \
  /opt/switchboard/codex/codex login    # device-code login; the binary directly, not the wrapper
```

  with the sentence that the wrapper refuses `login` on purpose (`switchboard account login` arrives in M3c), and an `accounts.yaml` example `- alias: codex-a / provider: codex / config_dir: /srv/switchboard/accounts/codex-a`.
  4. Section 7: document `codex_worker_cli` and `codex_worker_user: sbcodex` (server mode, both required when a codex account exists; `codex_worker_user` must differ from `worker_user`), `codex_cli` (laptop mode) and `codex_model` (blank = Codex default).
  5. Section 11 (verification checklist): add items - `switchboard doctor` shows PASS `codex worker cli`, `codex worker pinned`, `codex worker user`, `codex homes`, `sbcodex cannot read <claude alias>`, `sbworker cannot read <codex alias>`; a Codex task started from the dashboard reaches idle, `runs.session_id` is a thread id, and the approval prompt for `curl ...` arrives; kill -9 the daemon mid-run and confirm the run resumes (`thread/resume`) and that a task whose start was interrupted starts on the next tick (reservations are reconciled, see the journal: `GET /api/tasks/<id>` events `reservation.*`).
  6. New `### Codex isolation` after the one-worker-user risk. Server mode: Codex runs as `sbcodex`, Claude as `sbworker`; each account dir is 0700 to its own user, so a sandboxed command (or the agent itself) of one runtime cannot read the other's credentials and cannot copy a token into a worktree for Core to publish; doctor probes both directions (`sbcodex cannot read <claude alias>`, `sbworker cannot read <codex alias>`) and the two users are distinct (`codex_worker_user != worker_user`). Both can still read each other's worktrees (shared `sbwork` group) by design. Within a run: `approvalPolicy: on-request`, thread `sandbox: workspace-write`, turn `sandboxPolicy` writable roots = the worktree and the repo `.git`, `networkAccess: false`; writes outside the roots and network need an approval, which reaches the operator as a permission question; requests to widen the sandbox (`item/permissions/requestApproval`) are always declined. Laptop mode (no worker users): Codex runs as you; sandboxed commands can read files outside the worktree, including Claude credentials; this is an accepted risk there, `switchboard doctor` reports it (`codex read isolation`, FAIL like `worker user`), and M3c adds home read confinement; `tests/live/test_codex_live.py::test_unrelated_account_homes_are_readable_by_sandboxed_commands` characterizes it. Also change the sentence "Per-account OS users ... come in M3" in the one-worker-user risk to: "Claude and Codex have separate OS users from M3a; per-account users within one runtime are later." and the section's "all accounts' config dirs belong to `sbworker`" to "all Claude accounts' ... belong to `sbworker`, Codex homes to `sbcodex`".

- [ ] **Step 3: Edit the other docs**
  - `switchboard/README.md`: a "Runtimes" section (Claude and Codex; where each runs; `codex_model`), the reservation rule ("one writer per task workspace; a second start of the same task is refused: HTTP/tool `already has a run in progress`; reservations are journaled in the `reservations` table and `reservation.*` task events and reconciled at startup"), the schema rule ("`store.SCHEMA` is frozen; new tables/columns are entries in `core/migrations.py`, `PRAGMA user_version`; a database newer than the code is refused"), live tests (`SWITCHBOARD_LIVE_CODEX_HOME=... uv run pytest -m live`), and update the "Tests" section for `tests/fakes/` and `m3a_flow.e2e.json`.
  - `config.example/switchboard.yaml`: commented `# codex_worker_cli: /usr/local/libexec/switchboard/codex-worker-cli`, `# codex_cli: codex`, `# codex_model:`; `config.example/accounts.yaml`: a commented `codex-a` entry.
  - Spec: append "As built (M3a)" listing the real names (`RunSpec` fields, `WorkspaceBusy`, `reservations` table, `Settings.codex_*`, `CodexRuntime` normalization table, wrapper/doctor checks) and the decisions in the "Decisions" block below.
  - Plans index: add the two links (M3a plan, M3a execution record).

- [ ] **Step 4: Run the pins and the whole suite**

Run: `cd switchboard && uv run pytest tests/test_deploy.py -q && uv run pytest -q && uv run ruff check . && uv run ruff format --check .`
Expected: all pass; baseline 611 plus the new tests, 1+ deselected (live).

- [ ] **Step 5: Write the execution record** (`docs/superpowers/plans/2026-10-01-switchboard-m3a-runtime-foundation-execution.md`, same shape as the M2b record): branch/commit range, method, final test counts, a task table (commits, scope, review outcome), deviations from this plan and why, the live-test result (the printed `readable = ...` line and codex-cli version), the decisions below as built, review findings, open items (M3b/M3c hooks: persona fields in `RunSpec` unused, `SCRUB_ENVS`/`SCRUB_PREFIXES` for `GH_*`, `PROTECTED_DIRS` growth, `codex-worker` login for `switchboard account login`, `account/rateLimits/read` cooldowns, Codex read confinement).

- [ ] **Step 6: Commit**

```bash
git add switchboard/deploy/README.md switchboard/README.md switchboard/config.example switchboard/tests/test_deploy.py docs/superpowers
git commit -m "docs(switchboard): M3a runtime foundation - README, deploy, spec notes, execution record"
```

## Decisions made in this plan (not fixed by the brief)

1. **Reservation rows are journaled, never deleted**: `released_at`/`release_reason` plus a partial unique index (`released_at IS NULL`) make the claim atomic in SQLite and keep history (user rule: do not delete). Granularity is per task (one workspace per task), not per run.
2. **`failed` and `idle` runs keep the reservation**; only `done`/`stopped` runs and closed tasks release it. A failed run is retryable and requeue stops first, so nothing is stuck; the cost is that a new run on the same task needs the old one stopped.
3. **Claim first, then capacity**: `start_task` claims before the capacity check, so a start of an already-active task is a `WorkspaceBusy` (409/tool error/pump skip) instead of silently re-queuing it (an M2 latent bug).
4. **Migrations are a list of single statements keyed on `PRAGMA user_version`**, each in its own `BEGIN IMMEDIATE` with the version bump; `SCHEMA` stays the frozen baseline. A newer-than-code database is refused (`SchemaTooNew`).
5. **Codex env is an allowlist** (`PATH HOME LANG LC_ALL LC_CTYPE TERM TMPDIR TZ` + `CODEX_HOME`) while Claude's stays a blocklist (the SDK merges `os.environ`); both read one scrub list (`runtimes/env.py`) that M3c extends for `GH_*`.
6. **Codex sandbox is set per turn** (`sandboxPolicy` with explicit writable roots: worktree and the repo `.git`); `networkAccess: false`; approvals `on-request`. Sandbox-widening requests are always declined, never asked.
7. **`item/fileChange/requestApproval` carries no paths**, so the runtime remembers `fileChange` items from `item/started` and checks those; an unknown item, an empty change list or a `grantRoot` always goes to the operator.
8. **`bash -lc "<cmd>"` command approvals are unwrapped** (exactly that shape) before the auto-allow check, so Codex's shell wrapper does not defeat the same allowlist Claude uses; compound commands still fail the metacharacter check.
9. **Codex has its own OS user** (`sbcodex`, group `sbwork` only for worktrees/`.git`; `Settings.codex_worker_user` must differ from `worker_user`). Ownership, not groups, separates credentials: Claude dirs `sbworker:sbworker 0700`, Codex homes `sbcodex:sbcodex 0700`, `/srv/switchboard/accounts` becomes `root:root 0711`. Doctor probes both directions. Laptop mode keeps the risk with a doctor FAIL/warning. **`codex-worker` pins the argument vector** to `app-server --listen stdio://` (plus `--version`); `login` is opened in M3c. Two sudo rules, two wrappers, one `env_keep` each.
10. **Queued vs interrupt follow-ups** map to "next turn after completion without an intermediate idle" vs `turn/interrupt` + queue-front; Codex has no `turn/steer` in the stable method set.
11. **`RunSpec.capability` is filled from `Run.role`** for now; M3b maps persona roles onto it. `claude_model` stays and is only read through `Settings.default_model("claude")`.
12. **Orchestrator tools accept `codex`** when the runtime is registered; availability is decided by `RunManager.unavailable_reason`, not a hard-coded list.

## Self-review

- **Spec coverage:** A (Codex runtime: Tasks 5-7; wrapper/sudoers/doctor: 8; fake + live test: 5, 9; E2E: 10), B (Task 2), E (Tasks 3-4, E2E steps 3-6), migration mechanism (Task 1), docs/deploy (Task 11). Not in M3a by design: personas, task modes, role capabilities, accounts/login, repo registry, laptop read confinement (M3b/M3c).
- **Placeholder scan:** no TBD/TODO steps; every code step carries code. Two places defer exact wording to the implementer on purpose and say so: the README prose in Task 11 (bounded by the pinned strings) and the `test_config.py`/`test_app.py` additions in Task 7, which must reuse those files' existing imports and fixtures.
- **Type consistency:** `claim_workspace(task_id, *, holder, run_id=None) -> bool`, `release_workspace(task_id, *, run_id, reason) -> bool`, `held_reservation`, `reconcile_reservations() -> list[str]`, `create_run(..., bind_reservation=False)` (Task 3) are used with these exact signatures in Task 4 and the E2E; `WorkspaceBusy(task_id, holder_run=None)` (Task 4) in Task 10; `CodexConnection`/`CodexRpcError`/`METHOD_NOT_FOUND` (Task 5) in Task 6; `CodexRuntime(cli, env_for)`, `.command`, `.for_config` (Tasks 6-7) in Tasks 7, 9, 10; `codex_env(config_dir, environ=None)` (Task 7) in 9, 10; `Config.codex_cli_prefix()` (Task 7) in `doctor._codex_cli_local` (Task 8); `RunSpec` fields (Task 2) in Tasks 6, 9.
- **Review Focus coverage:** 1 -> Task 4 (`test_competing_starts_make_exactly_one_run`) and E2E step 3; 2 -> Tasks 3 and 4 (reconcile tests, restart tests) and E2E step 5; 3 -> Task 5 (EOF, garbage, oversized) and Task 6 (`test_other_server_requests_never_leave_the_agent_waiting`, `test_child_death_or_garbage...`); 4 -> Task 6 (command/file approval parametrized tests, `test_stopping_while_an_approval_is_pending_does_not_hang`, `test_denied_stopped_and_network_approvals`); 5 -> Task 1; 6 -> Tasks 5, 7 and E2E step 1.
- **OS-user separation (controller ruling):** Task 7 (`codex_worker_user`, validators), Task 8 (sudoers/hop target `sbcodex`, doctor cross-readability both ways, laptop warning), Task 9 (laptop-mode wording), Task 11 (users, layout table, `0711` accounts parent, login as `sbcodex`, Codex isolation section). The E2E is unchanged: its fake app-server needs no OS users, and the artifact does not contain user names.
- **Known risks for the executor:** the fake app-server is derived from the generated schema, not from observed real traffic, so the live test (Task 9) is the first contact with the real protocol: budget one fix round there. `thread/start` `sandbox` plus turn `sandboxPolicy` is the documented way to confine Codex, but whether `.git/hooks` under a writable root stays read-only for Codex is unverified: the daemon already runs git with hooks disabled and the repo keeps `.git/hooks` and `config` immutable (deploy README), so the exposure is unchanged from Claude.
