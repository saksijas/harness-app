# Switchboard M1: Core, Claude worker, web inbox — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A task created from the CLI or the web runs as a Claude Agent SDK session in its own git worktree; its questions and permission requests appear in a web inbox, are answered there, and the run continues; follow-ups and restart recovery work.

**Architecture:** One asyncio process. `core` (SQLite store + service + capacity + worktrees) is the only writer of state. `RunManager` bridges core and `WorkerRuntime` adapters: a runtime's question callback stores a `questions` row and awaits an `asyncio.Future` that the answer path resolves. FastAPI serves a JSON API and Jinja pages that call the same `RunManager` methods.

**Tech Stack:** Python 3.13, uv, pytest + pytest-asyncio, ruff, FastAPI, Jinja2, PyYAML, pydantic, claude-agent-sdk 0.2.162, sqlite3 (stdlib).

**Spec:** `docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md` (milestone M1).

## Global Constraints

- All code lives under `switchboard/` with its own `pyproject.toml`; nothing imports `hermes_orchestrator`.
- Python `>=3.13,<3.14`; ruff `target-version = "py313"`, `line-length = 88`, lint `["E", "F", "I", "UP", "B", "SIM", "RUF"]`.
- Only `core.service` writes to SQLite. Channels and runtimes call service or `RunManager` methods.
- Every state transition writes an `events` row in the same transaction.
- Answers are compare-and-set on `status = 'pending'`; the second answer gets `AlreadyAnswered`.
- A run has at most one pending question (enforced by a partial unique index).
- Web and API requests must carry `Tailscale-User-Login` equal to `settings.tailscale_login`; otherwise 403.
- Default worker model: `claude-opus-5-5` (configurable in `switchboard.yaml`).
- Run commands from `switchboard/`: `uv run pytest`, `uv run ruff check .`.

## Review Focus

1. Double answer (two taps, web + API at once): the second must get HTTP 409 with who answered first, and the run must receive exactly one answer. → Task 4 and Task 10 tests.
2. Restart while a run is `waiting`: the question stays answerable, and answering it resumes the session with the question and answer restated. → Task 8 test.
3. Auto-allow bypass: a Bash command with an allowed prefix but a shell metacharacter (`uv run pytest; rm -rf ~`) or an Edit outside the worktree must become a permission question, not run. → Task 9 tests.
4. No capacity: starting a task when the account or global cap is full queues it instead of failing, and it starts when a run goes idle. → Task 5 and Task 7 tests.
5. Unknown or already-closed ids in the API (`/api/questions/nope/answer`, stop on a stopped run) return 404/409, never 500. → Task 10 tests.

---

## File structure

```text
switchboard/
  pyproject.toml
  config.example/switchboard.yaml, accounts.yaml, repos.yaml
  src/switchboard/
    __init__.py
    config.py            # YAML → pydantic Config
    core/
      __init__.py
      store.py           # connect(), schema, new_id(), utcnow()
      models.py          # Task, Run, Question dataclasses + enums
      service.py         # Core: all transitions, events
      capacity.py        # account sync, account pick, global slot, next queued
      worktrees.py       # git worktree create/release per task
      runs.py            # RunManager: runtime callbacks, answers, queue pump, stalls, recovery
    runtimes/
      __init__.py
      base.py            # RunSpec, RuntimeCallbacks, WorkerRuntime protocols
      fake.py            # FakeRuntime for tests
      policy.py          # auto-allow policy
      claude.py          # ClaudeRuntime (Agent SDK)
    web/
      __init__.py
      auth.py            # Tailscale login dependency
      answers.py         # form → answer dict
      api.py             # JSON API router
      pages.py           # HTML routes
      templates/base.html, inbox.html, question.html, run.html, task.html, new_task.html
    app.py               # build_app(), lifespan: recover + ticker
    cli.py               # `switchboard serve`, `switchboard task add`
  tests/
    conftest.py
    test_config.py, test_store.py, test_service_tasks.py, test_service_questions.py,
    test_capacity.py, test_worktrees.py, test_runs.py, test_recovery.py,
    test_policy.py, test_claude_runtime.py, test_api.py, test_pages.py, test_cli.py
    live/test_claude_live.py
```

---

### Task 1: Project scaffold and config

**Files:**
- Create: `switchboard/pyproject.toml`, `switchboard/src/switchboard/__init__.py`, `switchboard/src/switchboard/config.py`, `switchboard/config.example/{switchboard,accounts,repos}.yaml`, `switchboard/tests/conftest.py`
- Test: `switchboard/tests/test_config.py`

**Interfaces:**
- Produces: `load_config(config_dir: Path) -> Config`; `Config.settings: Settings`, `Config.accounts: list[AccountConfig]`, `Config.repos: list[RepoConfig]`, `Config.repo(alias: str) -> RepoConfig` (raises `KeyError`).

- [ ] **Step 1: Create `switchboard/pyproject.toml`**

```toml
[project]
name = "switchboard"
version = "0.1.0"
description = "Phone-first orchestration of Claude and Codex coding agents"
requires-python = ">=3.13,<3.14"
dependencies = [
  "claude-agent-sdk==0.2.162",
  "fastapi==0.133.1",
  "jinja2==3.1.6",
  "pydantic==2.13.4",
  "python-multipart==0.0.32",
  "PyYAML==6.0.3",
  "uvicorn==0.41.0",
]

[project.scripts]
switchboard = "switchboard.cli:main"

[dependency-groups]
dev = ["httpx==0.28.1", "pytest==9.1.1", "pytest-asyncio==1.3.0", "ruff==0.15.10"]

[build-system]
requires = ["setuptools>=75"]
build-backend = "setuptools.build_meta"

[tool.setuptools.packages.find]
where = ["src"]

[tool.setuptools.package-data]
switchboard = ["web/templates/*.html"]

[tool.pytest.ini_options]
testpaths = ["tests"]
asyncio_mode = "auto"
markers = ["live: talks to real agent runtimes (opt-in: -m live)"]
addopts = "-m 'not live'"

[tool.ruff]
target-version = "py313"
line-length = 88

[tool.ruff.lint]
select = ["E", "F", "I", "UP", "B", "SIM", "RUF"]
```

`src/switchboard/__init__.py` is empty.

- [ ] **Step 2: Write the failing test** `tests/test_config.py`

```python
from pathlib import Path

import pytest

from switchboard.config import load_config


def write(d: Path, name: str, text: str) -> None:
    (d / name).write_text(text)


def test_load_config(tmp_path: Path) -> None:
    write(tmp_path, "switchboard.yaml", """
db_path: /var/lib/sb/sb.db
worktree_root: /var/lib/sb/worktrees
tailscale_login: me@example.com
max_concurrent_runs: 3
""")
    write(tmp_path, "accounts.yaml", """
accounts:
  - {alias: claude-a, provider: claude, config_dir: /home/sb/.claude-a}
""")
    write(tmp_path, "repos.yaml", """
repos:
  - alias: app
    path: /srv/app
    auto_allow_commands: ["uv run pytest"]
""")
    cfg = load_config(tmp_path)
    assert cfg.settings.max_concurrent_runs == 3
    assert cfg.settings.stall_minutes == 20
    assert cfg.settings.claude_model == "claude-opus-5-5"
    assert cfg.accounts[0].max_runs == 1
    assert cfg.repo("app").default_branch == "main"
    assert cfg.repo("app").auto_allow_commands == ["uv run pytest"]
    with pytest.raises(KeyError):
        cfg.repo("missing")
```

- [ ] **Step 3: Run it to verify it fails**

Run: `cd switchboard && uv sync && uv run pytest tests/test_config.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'switchboard.config'`

- [ ] **Step 4: Implement `src/switchboard/config.py`**

```python
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field


class AccountConfig(BaseModel):
    alias: str
    provider: Literal["claude", "codex"]
    config_dir: Path
    max_runs: int = 1


class RepoConfig(BaseModel):
    alias: str
    path: Path
    default_branch: str = "main"
    linear_team: str | None = None
    auto_allow_commands: list[str] = Field(default_factory=list)


class Settings(BaseModel):
    db_path: Path
    worktree_root: Path
    tailscale_login: str
    max_concurrent_runs: int = 2
    stall_minutes: int = 20
    claude_model: str = "claude-opus-5-5"
    bind_host: str = "127.0.0.1"
    bind_port: int = 8700


class Config(BaseModel):
    settings: Settings
    accounts: list[AccountConfig]
    repos: list[RepoConfig]

    def repo(self, alias: str) -> RepoConfig:
        for repo in self.repos:
            if repo.alias == alias:
                return repo
        raise KeyError(alias)


def _read(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text()) or {}


def load_config(config_dir: Path) -> Config:
    return Config(
        settings=Settings(**_read(config_dir / "switchboard.yaml")),
        accounts=_read(config_dir / "accounts.yaml").get("accounts", []),
        repos=_read(config_dir / "repos.yaml").get("repos", []),
    )
```

Also create `config.example/` with the three YAML files from the test (use placeholder paths such as `/var/lib/switchboard`), and `tests/conftest.py`:

```python
from pathlib import Path

import pytest

from switchboard.config import AccountConfig, Config, RepoConfig, Settings


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(
        settings=Settings(
            db_path=tmp_path / "sb.db",
            worktree_root=tmp_path / "worktrees",
            tailscale_login="me@example.com",
            max_concurrent_runs=2,
        ),
        accounts=[
            AccountConfig(alias="claude-a", provider="claude", config_dir=tmp_path / "ca"),
            AccountConfig(alias="claude-b", provider="claude", config_dir=tmp_path / "cb"),
        ],
        repos=[RepoConfig(alias="app", path=tmp_path / "repo",
                          auto_allow_commands=["uv run pytest", "git status"])],
    )
```

- [ ] **Step 5: Run tests and lint**

Run: `uv run pytest tests/test_config.py -v && uv run ruff check .`
Expected: PASS, no lint errors.

- [ ] **Step 6: Commit**

```bash
git add switchboard
git commit -m "feat(switchboard): scaffold project and config loading"
```

---

### Task 2: Store and models

**Files:**
- Create: `src/switchboard/core/__init__.py` (empty), `src/switchboard/core/store.py`, `src/switchboard/core/models.py`
- Test: `tests/test_store.py`

**Interfaces:**
- Produces: `connect(path: Path | str) -> sqlite3.Connection` (schema applied, `row_factory = sqlite3.Row`, WAL, foreign keys on); `new_id(prefix: str) -> str`; `utcnow() -> datetime` (aware UTC); `iso(dt: datetime) -> str`.
- Produces dataclasses `Task`, `Run`, `Question` with `from_row(row) -> Self`, and constants `ACTIVE_RUN_STATUSES = ("starting", "running", "waiting")`.

- [ ] **Step 1: Write the failing test** `tests/test_store.py`

```python
import sqlite3

import pytest

from switchboard.core.store import connect, new_id


def test_schema_and_pending_uniqueness(tmp_path):
    conn = connect(tmp_path / "db.sqlite")
    names = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"tasks", "runs", "questions", "messages", "accounts", "events"} <= names
    conn.execute("INSERT INTO tasks (id,title,body,repo,status,phase,default_runtime,"
                 "created_at) VALUES ('t1','x','','app','draft','brainstorm','claude','n')")
    conn.execute("INSERT INTO runs (id,task_id,runtime,role,status,last_activity_at,"
                 "created_at) VALUES ('r1','t1','claude','build','running','n','n')")
    sql = ("INSERT INTO questions (id,run_id,kind,body_json,status,created_at) "
           "VALUES (?, 'r1', 'decision', '{}', 'pending', 'n')")
    conn.execute(sql, ("q1",))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql, ("q2",))


def test_new_id_prefix():
    a, b = new_id("t"), new_id("t")
    assert a.startswith("t_") and a != b
```

- [ ] **Step 2: Run to verify it fails**

Run: `uv run pytest tests/test_store.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement `core/store.py`**

```python
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '',
  repo TEXT NOT NULL, linear_id TEXT, parent_id TEXT REFERENCES tasks(id),
  status TEXT NOT NULL, queue_pos INTEGER, phase TEXT NOT NULL,
  default_runtime TEXT NOT NULL, worktree TEXT, branch TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
  runtime TEXT NOT NULL, role TEXT NOT NULL, account TEXT, worktree TEXT,
  branch TEXT, session_id TEXT, status TEXT NOT NULL,
  last_activity_at TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS questions (
  id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
  kind TEXT NOT NULL, body_json TEXT NOT NULL, status TEXT NOT NULL,
  answer_json TEXT, answered_by TEXT, answered_via TEXT, answered_at TEXT,
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_question_per_run
  ON questions(run_id) WHERE status = 'pending';
CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY, direction TEXT NOT NULL, channel TEXT NOT NULL,
  text TEXT NOT NULL, question_id TEXT, external_id TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS accounts (
  alias TEXT PRIMARY KEY, provider TEXT NOT NULL, config_dir TEXT NOT NULL,
  max_runs INTEGER NOT NULL, cooldown_until TEXT, usable INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL,
  subject_type TEXT NOT NULL, subject_id TEXT NOT NULL,
  kind TEXT NOT NULL, data_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_subject ON events(subject_type, subject_id, id);
"""


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def connect(path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    return conn
```

Note: the task row carries `worktree` and `branch` because worktrees are per task (spec: `core.worktrees`).

- [ ] **Step 4: Implement `core/models.py`**

```python
import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Self

ACTIVE_RUN_STATUSES = ("starting", "running", "waiting")
USER_ONLY_KINDS = ("permission", "approval", "decision", "failure")


@dataclass(frozen=True)
class Task:
    id: str
    title: str
    body: str
    repo: str
    linear_id: str | None
    parent_id: str | None
    status: str
    queue_pos: int | None
    phase: str
    default_runtime: str
    worktree: str | None
    branch: str | None
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


@dataclass(frozen=True)
class Run:
    id: str
    task_id: str
    runtime: str
    role: str
    account: str | None
    worktree: str | None
    branch: str | None
    session_id: str | None
    status: str
    last_activity_at: str
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


@dataclass(frozen=True)
class Question:
    id: str
    run_id: str
    kind: str
    body: dict[str, Any]
    status: str
    answer: dict[str, Any] | None
    answered_by: str | None
    answered_via: str | None
    answered_at: str | None
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        d = dict(row)
        d["body"] = json.loads(d.pop("body_json"))
        raw = d.pop("answer_json")
        d["answer"] = json.loads(raw) if raw else None
        return cls(**d)
```

- [ ] **Step 5: Run tests** — `uv run pytest tests/test_store.py -v` → PASS

- [ ] **Step 6: Commit** — `git add switchboard && git commit -m "feat(switchboard): sqlite store and models"`

---

### Task 3: Core service — tasks and events

**Files:**
- Create: `src/switchboard/core/service.py`
- Test: `tests/test_service_tasks.py`

**Interfaces:**
- Consumes: `connect`, `new_id`, `utcnow`, `iso`, `Task`.
- Produces class `Core(conn: sqlite3.Connection, clock: Callable[[], datetime] = utcnow)` with:
  - `create_task(title: str, repo: str, *, body: str = "", linear_id: str | None = None, runtime: str = "claude", queued: bool = False) -> Task`
  - `get_task(task_id: str) -> Task` (raises `NotFound`)
  - `list_tasks(statuses: tuple[str, ...] | None = None) -> list[Task]`
  - `queue_task(task_id: str) -> Task` (appends at the end of the queue)
  - `reorder_queue(task_ids: list[str]) -> None`
  - `set_task_status(task_id: str, status: str) -> Task`
  - `set_task_worktree(task_id: str, worktree: str, branch: str) -> Task`
  - `events_for(subject_type: str, subject_id: str) -> list[dict]`
  - context manager `tx()` wrapping `BEGIN IMMEDIATE`/`COMMIT`/`ROLLBACK`
  - `_event(subject_type, subject_id, kind, **data)` (internal)
- Produces exception `NotFound(Exception)`.

- [ ] **Step 1: Write the failing test** `tests/test_service_tasks.py`

```python
import pytest

from switchboard.core.service import Core, NotFound
from switchboard.core.store import connect


@pytest.fixture
def core(tmp_path):
    return Core(connect(tmp_path / "db.sqlite"))


def test_create_draft_and_queued(core):
    draft = core.create_task("Draft", "app")
    queued = core.create_task("Queued", "app", queued=True)
    assert draft.status == "draft" and draft.queue_pos is None
    assert queued.status == "queued" and queued.queue_pos == 1
    assert core.events_for("task", draft.id)[0]["kind"] == "task.created"


def test_queue_appends_and_reorder(core):
    a = core.create_task("A", "app", queued=True)
    b = core.create_task("B", "app")
    b = core.queue_task(b.id)
    assert b.queue_pos == 2
    core.reorder_queue([b.id, a.id])
    assert core.get_task(b.id).queue_pos == 1
    assert core.get_task(a.id).queue_pos == 2


def test_get_missing_raises(core):
    with pytest.raises(NotFound):
        core.get_task("t_nope")
```

- [ ] **Step 2: Run to verify it fails** — `uv run pytest tests/test_service_tasks.py -v` → FAIL (`ModuleNotFoundError`)

- [ ] **Step 3: Implement `core/service.py` (tasks part)**

```python
import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from switchboard.core.models import Task
from switchboard.core.store import iso, new_id, utcnow


class NotFound(Exception):
    pass


class Core:
    def __init__(
        self, conn: sqlite3.Connection, clock: Callable[[], datetime] = utcnow
    ) -> None:
        self.conn = conn
        self.clock = clock

    def now(self) -> str:
        return iso(self.clock())

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def _event(self, subject_type: str, subject_id: str, kind: str, **data: Any) -> None:
        self.conn.execute(
            "INSERT INTO events (at, subject_type, subject_id, kind, data_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (self.now(), subject_type, subject_id, kind, json.dumps(data, sort_keys=True)),
        )

    def events_for(self, subject_type: str, subject_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT at, kind, data_json FROM events WHERE subject_type = ? "
            "AND subject_id = ? ORDER BY id",
            (subject_type, subject_id),
        )
        return [{"at": r["at"], "kind": r["kind"], **json.loads(r["data_json"])}
                for r in rows]

    # --- tasks -----------------------------------------------------------

    def _next_queue_pos(self) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(MAX(queue_pos), 0) + 1 AS pos FROM tasks "
            "WHERE status = 'queued'"
        ).fetchone()
        return int(row["pos"])

    def create_task(
        self,
        title: str,
        repo: str,
        *,
        body: str = "",
        linear_id: str | None = None,
        runtime: str = "claude",
        queued: bool = False,
    ) -> Task:
        task_id = new_id("t")
        with self.tx():
            pos = self._next_queue_pos() if queued else None
            self.conn.execute(
                "INSERT INTO tasks (id, title, body, repo, linear_id, status, queue_pos,"
                " phase, default_runtime, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (task_id, title, body, repo, linear_id,
                 "queued" if queued else "draft", pos, "brainstorm", runtime,
                 self.now()),
            )
            self._event("task", task_id, "task.created", title=title, queued=queued)
        return self.get_task(task_id)

    def get_task(self, task_id: str) -> Task:
        row = self.conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise NotFound(task_id)
        return Task.from_row(row)

    def list_tasks(self, statuses: tuple[str, ...] | None = None) -> list[Task]:
        if statuses:
            marks = ",".join("?" * len(statuses))
            rows = self.conn.execute(
                f"SELECT * FROM tasks WHERE status IN ({marks}) "
                "ORDER BY queue_pos IS NULL, queue_pos, created_at", statuses)
        else:
            rows = self.conn.execute("SELECT * FROM tasks ORDER BY created_at DESC")
        return [Task.from_row(r) for r in rows]

    def queue_task(self, task_id: str) -> Task:
        self.get_task(task_id)
        with self.tx():
            self.conn.execute(
                "UPDATE tasks SET status = 'queued', queue_pos = ? WHERE id = ?",
                (self._next_queue_pos(), task_id))
            self._event("task", task_id, "task.queued")
        return self.get_task(task_id)

    def reorder_queue(self, task_ids: list[str]) -> None:
        with self.tx():
            for pos, task_id in enumerate(task_ids, start=1):
                self.conn.execute(
                    "UPDATE tasks SET queue_pos = ? WHERE id = ? AND status = 'queued'",
                    (pos, task_id))
            self._event("queue", "queue", "queue.reordered", order=task_ids)

    def set_task_status(self, task_id: str, status: str) -> Task:
        self.get_task(task_id)
        with self.tx():
            pos_sql = "" if status == "queued" else ", queue_pos = NULL"
            self.conn.execute(
                f"UPDATE tasks SET status = ?{pos_sql} WHERE id = ?", (status, task_id))
            self._event("task", task_id, "task.status", status=status)
        return self.get_task(task_id)

    def set_task_worktree(self, task_id: str, worktree: str, branch: str) -> Task:
        with self.tx():
            self.conn.execute(
                "UPDATE tasks SET worktree = ?, branch = ? WHERE id = ?",
                (worktree, branch, task_id))
            self._event("task", task_id, "task.worktree", worktree=worktree,
                        branch=branch)
        return self.get_task(task_id)
```

- [ ] **Step 4: Run tests** — `uv run pytest tests/test_service_tasks.py -v` → PASS

- [ ] **Step 5: Commit** — `git commit -am "feat(switchboard): core task service with events"` (add new files first with `git add switchboard`)

---

### Task 4: Core service — runs and questions

**Files:**
- Modify: `src/switchboard/core/service.py` (append methods)
- Test: `tests/test_service_questions.py`

**Interfaces:**
- Consumes: `Core`, `Run`, `Question`, `ACTIVE_RUN_STATUSES`.
- Produces on `Core`:
  - `create_run(task_id: str, runtime: str, role: str, account: str, worktree: str, branch: str) -> Run` (status `starting`; task → `active`)
  - `get_run(run_id: str) -> Run`; `list_runs(*, task_id: str | None = None, statuses: tuple[str, ...] | None = None) -> list[Run]`
  - `set_run_status(run_id: str, status: str, **data) -> Run`; `set_session(run_id: str, session_id: str) -> None`; `touch_run(run_id: str) -> None`
  - `record_run_message(run_id: str, text: str) -> None` (event `run.message`, touches run)
  - `raise_question(run_id: str, kind: str, body: dict) -> Question` (run → `waiting`)
  - `answer_question(question_id: str, answer: dict, *, by: str, via: str) -> Question` (CAS; run `waiting` → `running`; raises `AlreadyAnswered`)
  - `cancel_question(question_id: str) -> None`
  - `get_question(question_id: str) -> Question`; `pending_questions() -> list[Question]` (oldest first); `pending_question_for(run_id: str) -> Question | None`
- Produces exception `AlreadyAnswered(Exception)` with attributes `question: Question`.

- [ ] **Step 1: Write the failing test** `tests/test_service_questions.py`

```python
import pytest

from switchboard.core.service import AlreadyAnswered, Core
from switchboard.core.store import connect


@pytest.fixture
def core(tmp_path):
    return Core(connect(tmp_path / "db.sqlite"))


@pytest.fixture
def run(core):
    task = core.create_task("T", "app")
    return core.create_run(task.id, "claude", "build", "claude-a", "/wt", "sb/x")


def test_create_run_activates_task(core, run):
    assert run.status == "starting"
    assert core.get_task(run.task_id).status == "active"


def test_question_blocks_and_answer_resumes(core, run):
    core.set_run_status(run.id, "running")
    q = core.raise_question(run.id, "decision", {"questions": []})
    assert core.get_run(run.id).status == "waiting"
    assert core.pending_questions() == [q]
    answered = core.answer_question(q.id, {"answers": {}}, by="user", via="web")
    assert answered.status == "answered" and answered.answered_via == "web"
    assert core.get_run(run.id).status == "running"
    assert core.pending_questions() == []


def test_second_answer_rejected(core, run):
    q = core.raise_question(run.id, "permission", {"tool": "Bash"})
    core.answer_question(q.id, {"allow": True}, by="user", via="web")
    with pytest.raises(AlreadyAnswered) as err:
        core.answer_question(q.id, {"allow": False}, by="user", via="api")
    assert err.value.question.answered_via == "web"
    assert core.get_question(q.id).answer == {"allow": True}


def test_cancelled_question_cannot_be_answered(core, run):
    q = core.raise_question(run.id, "decision", {})
    core.cancel_question(q.id)
    with pytest.raises(AlreadyAnswered):
        core.answer_question(q.id, {}, by="user", via="web")
```

- [ ] **Step 2: Run to verify it fails** — FAIL with `ImportError: cannot import name 'AlreadyAnswered'`

- [ ] **Step 3: Implement** — add to `core/service.py` (import `Run`, `Question` from models):

```python
class AlreadyAnswered(Exception):
    def __init__(self, question: "Question") -> None:
        super().__init__(f"{question.id} is {question.status}")
        self.question = question
```

and these `Core` methods:

```python
    # --- runs ------------------------------------------------------------

    def create_run(
        self, task_id: str, runtime: str, role: str, account: str,
        worktree: str, branch: str,
    ) -> Run:
        self.get_task(task_id)
        run_id = new_id("r")
        now = self.now()
        with self.tx():
            self.conn.execute(
                "INSERT INTO runs (id, task_id, runtime, role, account, worktree, branch,"
                " status, last_activity_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (run_id, task_id, runtime, role, account, worktree, branch,
                 "starting", now, now))
            self.conn.execute(
                "UPDATE tasks SET status = 'active', queue_pos = NULL WHERE id = ?",
                (task_id,))
            self._event("run", run_id, "run.created", task_id=task_id,
                        runtime=runtime, role=role, account=account)
            self._event("task", task_id, "task.status", status="active")
        return self.get_run(run_id)

    def get_run(self, run_id: str) -> Run:
        row = self.conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise NotFound(run_id)
        return Run.from_row(row)

    def list_runs(
        self, *, task_id: str | None = None, statuses: tuple[str, ...] | None = None
    ) -> list[Run]:
        sql, args = "SELECT * FROM runs WHERE 1=1", []
        if task_id:
            sql += " AND task_id = ?"
            args.append(task_id)
        if statuses:
            sql += f" AND status IN ({','.join('?' * len(statuses))})"
            args.extend(statuses)
        rows = self.conn.execute(sql + " ORDER BY created_at DESC", args)
        return [Run.from_row(r) for r in rows]

    def set_run_status(self, run_id: str, status: str, **data: Any) -> Run:
        self.get_run(run_id)
        with self.tx():
            self.conn.execute(
                "UPDATE runs SET status = ?, last_activity_at = ? WHERE id = ?",
                (status, self.now(), run_id))
            self._event("run", run_id, "run.status", status=status, **data)
        return self.get_run(run_id)

    def set_session(self, run_id: str, session_id: str) -> None:
        with self.tx():
            self.conn.execute(
                "UPDATE runs SET session_id = ? WHERE id = ?", (session_id, run_id))
            self._event("run", run_id, "run.session", session_id=session_id)

    def touch_run(self, run_id: str) -> None:
        self.conn.execute(
            "UPDATE runs SET last_activity_at = ? WHERE id = ?", (self.now(), run_id))

    def record_run_message(self, run_id: str, text: str) -> None:
        with self.tx():
            self.conn.execute(
                "UPDATE runs SET last_activity_at = ? WHERE id = ?",
                (self.now(), run_id))
            self._event("run", run_id, "run.message", text=text)

    # --- questions -------------------------------------------------------

    def raise_question(self, run_id: str, kind: str, body: dict[str, Any]) -> Question:
        self.get_run(run_id)
        question_id = new_id("q")
        with self.tx():
            self.conn.execute(
                "INSERT INTO questions (id, run_id, kind, body_json, status, created_at)"
                " VALUES (?,?,?,?, 'pending', ?)",
                (question_id, run_id, kind, json.dumps(body), self.now()))
            self.conn.execute(
                "UPDATE runs SET status = 'waiting', last_activity_at = ? WHERE id = ?",
                (self.now(), run_id))
            self._event("question", question_id, "question.raised", run_id=run_id,
                        kind=kind)
            self._event("run", run_id, "run.status", status="waiting",
                        question_id=question_id)
        return self.get_question(question_id)

    def answer_question(
        self, question_id: str, answer: dict[str, Any], *, by: str, via: str
    ) -> Question:
        question = self.get_question(question_id)
        with self.tx():
            cur = self.conn.execute(
                "UPDATE questions SET status = 'answered', answer_json = ?,"
                " answered_by = ?, answered_via = ?, answered_at = ?"
                " WHERE id = ? AND status = 'pending'",
                (json.dumps(answer), by, via, self.now(), question_id))
            if cur.rowcount == 1:
                self.conn.execute(
                    "UPDATE runs SET status = 'running', last_activity_at = ?"
                    " WHERE id = ? AND status = 'waiting'",
                    (self.now(), question.run_id))
                self._event("question", question_id, "question.answered", by=by,
                            via=via)
        if cur.rowcount != 1:
            raise AlreadyAnswered(self.get_question(question_id))
        return self.get_question(question_id)

    def cancel_question(self, question_id: str) -> None:
        with self.tx():
            self.conn.execute(
                "UPDATE questions SET status = 'cancelled' WHERE id = ?"
                " AND status = 'pending'", (question_id,))
            self._event("question", question_id, "question.cancelled")

    def get_question(self, question_id: str) -> Question:
        row = self.conn.execute(
            "SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()
        if row is None:
            raise NotFound(question_id)
        return Question.from_row(row)

    def pending_questions(self) -> list[Question]:
        rows = self.conn.execute(
            "SELECT * FROM questions WHERE status = 'pending' ORDER BY created_at, id")
        return [Question.from_row(r) for r in rows]

    def pending_question_for(self, run_id: str) -> Question | None:
        row = self.conn.execute(
            "SELECT * FROM questions WHERE run_id = ? AND status = 'pending'",
            (run_id,)).fetchone()
        return Question.from_row(row) if row else None
```

- [ ] **Step 4: Run tests** — `uv run pytest tests/test_service_questions.py tests/test_service_tasks.py -v` → PASS

- [ ] **Step 5: Commit** — `git add switchboard && git commit -m "feat(switchboard): runs and compare-and-set questions"`

---

### Task 5: Capacity

**Files:**
- Create: `src/switchboard/core/capacity.py`
- Test: `tests/test_capacity.py`

**Interfaces:**
- Consumes: `Core`, `AccountConfig`, `ACTIVE_RUN_STATUSES`.
- Produces:
  - `sync_accounts(core: Core, accounts: list[AccountConfig]) -> None` (upsert; keeps `usable`/`cooldown_until`)
  - `pick_account(core: Core, provider: str) -> str | None`
  - `has_global_slot(core: Core, max_concurrent: int) -> bool`
  - `next_queued_task(core: Core) -> Task | None`
  - `set_cooldown(core: Core, alias: str, until: datetime) -> None`; `mark_unusable(core: Core, alias: str) -> None`

- [ ] **Step 1: Write the failing test** `tests/test_capacity.py`

```python
from datetime import timedelta

import pytest

from switchboard.core import capacity
from switchboard.core.service import Core
from switchboard.core.store import connect


@pytest.fixture
def core(tmp_path, config):
    c = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(c, config.accounts)
    return c


def busy(core, account):
    t = core.create_task("T", "app")
    return core.create_run(t.id, "claude", "build", account, "/wt", "b")


def test_pick_free_account_in_alias_order(core):
    assert capacity.pick_account(core, "claude") == "claude-a"
    busy(core, "claude-a")
    assert capacity.pick_account(core, "claude") == "claude-b"
    busy(core, "claude-b")
    assert capacity.pick_account(core, "claude") is None
    assert capacity.pick_account(core, "codex") is None


def test_idle_run_frees_account(core):
    run = busy(core, "claude-a")
    core.set_run_status(run.id, "idle")
    assert capacity.pick_account(core, "claude") == "claude-a"


def test_cooldown_and_unusable_skip(core):
    capacity.set_cooldown(core, "claude-a", core.clock() + timedelta(minutes=5))
    capacity.mark_unusable(core, "claude-b")
    assert capacity.pick_account(core, "claude") is None


def test_global_slot(core):
    assert capacity.has_global_slot(core, 1)
    busy(core, "claude-a")
    assert not capacity.has_global_slot(core, 1)


def test_next_queued_by_position(core):
    core.create_task("draft", "app")
    a = core.create_task("A", "app", queued=True)
    b = core.create_task("B", "app", queued=True)
    core.reorder_queue([b.id, a.id])
    assert capacity.next_queued_task(core).id == b.id
```

- [ ] **Step 2: Run to verify it fails** — FAIL (`ImportError`)

- [ ] **Step 3: Implement `core/capacity.py`**

```python
from datetime import datetime

from switchboard.config import AccountConfig
from switchboard.core.models import ACTIVE_RUN_STATUSES, Task
from switchboard.core.service import Core
from switchboard.core.store import iso

_ACTIVE = ",".join(f"'{s}'" for s in ACTIVE_RUN_STATUSES)


def sync_accounts(core: Core, accounts: list[AccountConfig]) -> None:
    with core.tx():
        for a in accounts:
            core.conn.execute(
                "INSERT INTO accounts (alias, provider, config_dir, max_runs)"
                " VALUES (?,?,?,?) ON CONFLICT(alias) DO UPDATE SET"
                " provider = excluded.provider, config_dir = excluded.config_dir,"
                " max_runs = excluded.max_runs",
                (a.alias, a.provider, str(a.config_dir), a.max_runs))


def pick_account(core: Core, provider: str) -> str | None:
    row = core.conn.execute(
        f"""
        SELECT a.alias FROM accounts a
        WHERE a.provider = ? AND a.usable = 1
          AND (a.cooldown_until IS NULL OR a.cooldown_until <= ?)
          AND (SELECT COUNT(*) FROM runs r
               WHERE r.account = a.alias AND r.status IN ({_ACTIVE})) < a.max_runs
        ORDER BY a.alias LIMIT 1
        """,
        (provider, core.now()),
    ).fetchone()
    return row["alias"] if row else None


def has_global_slot(core: Core, max_concurrent: int) -> bool:
    row = core.conn.execute(
        f"SELECT COUNT(*) AS n FROM runs WHERE status IN ({_ACTIVE})").fetchone()
    return int(row["n"]) < max_concurrent


def next_queued_task(core: Core) -> Task | None:
    tasks = core.list_tasks(("queued",))
    return tasks[0] if tasks else None


def set_cooldown(core: Core, alias: str, until: datetime) -> None:
    with core.tx():
        core.conn.execute(
            "UPDATE accounts SET cooldown_until = ? WHERE alias = ?", (iso(until), alias))
        core._event("account", alias, "account.cooldown", until=iso(until))


def mark_unusable(core: Core, alias: str) -> None:
    with core.tx():
        core.conn.execute("UPDATE accounts SET usable = 0 WHERE alias = ?", (alias,))
        core._event("account", alias, "account.unusable")
```

- [ ] **Step 4: Run tests** — `uv run pytest tests/test_capacity.py -v` → PASS

- [ ] **Step 5: Commit** — `git add switchboard && git commit -m "feat(switchboard): account capacity and queue selection"`

---

### Task 6: Worktrees

**Files:**
- Create: `src/switchboard/core/worktrees.py`
- Test: `tests/test_worktrees.py`

**Interfaces:**
- Consumes: `RepoConfig`.
- Produces:
  - `ensure_worktree(repo: RepoConfig, root: Path, task_id: str) -> tuple[Path, str]` — returns `(path, branch)`; branch `sb/<task_id>`; path `root/<repo.alias>/<task_id>`; idempotent (existing path is returned as is; existing branch is checked out rather than recreated).
  - `release_worktree(repo: RepoConfig, path: Path) -> None` — `git worktree remove --force`; branch kept; missing path is a no-op.
  - `WorktreeError(Exception)`.

- [ ] **Step 1: Write the failing test** `tests/test_worktrees.py`

```python
import subprocess

from switchboard.config import RepoConfig
from switchboard.core.worktrees import ensure_worktree, release_worktree


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def make_repo(path):
    path.mkdir()
    git("init", "-b", "main", cwd=path)
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "--allow-empty",
        "-m", "init", cwd=path)
    return RepoConfig(alias="app", path=path)


def test_create_reuse_release(tmp_path):
    repo = make_repo(tmp_path / "repo")
    root = tmp_path / "wt"
    path, branch = ensure_worktree(repo, root, "t_1")
    assert branch == "sb/t_1" and path == root / "app" / "t_1"
    assert git("branch", "--show-current", cwd=path) == "sb/t_1"
    assert ensure_worktree(repo, root, "t_1") == (path, branch)
    release_worktree(repo, path)
    assert not path.exists()
    assert "sb/t_1" in git("branch", "--list", "sb/t_1", cwd=repo.path)
    path2, _ = ensure_worktree(repo, root, "t_1")   # branch exists, re-attached
    assert git("branch", "--show-current", cwd=path2) == "sb/t_1"
    release_worktree(repo, path2)
    release_worktree(repo, path2)                    # no-op
```

- [ ] **Step 2: Run to verify it fails** — FAIL (`ModuleNotFoundError`)

- [ ] **Step 3: Implement `core/worktrees.py`**

```python
import subprocess
from pathlib import Path

from switchboard.config import RepoConfig


class WorktreeError(Exception):
    pass


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise WorktreeError(proc.stderr.strip() or f"git {' '.join(args)} failed")
    return proc.stdout.strip()


def ensure_worktree(repo: RepoConfig, root: Path, task_id: str) -> tuple[Path, str]:
    branch = f"sb/{task_id}"
    path = root / repo.alias / task_id
    if path.exists():
        return path, branch
    path.parent.mkdir(parents=True, exist_ok=True)
    if _git(repo.path, "branch", "--list", branch):
        _git(repo.path, "worktree", "add", str(path), branch)
    else:
        _git(repo.path, "worktree", "add", "-b", branch, str(path),
             repo.default_branch)
    return path, branch


def release_worktree(repo: RepoConfig, path: Path) -> None:
    if not path.exists():
        return
    _git(repo.path, "worktree", "remove", "--force", str(path))
```

- [ ] **Step 4: Run tests** — `uv run pytest tests/test_worktrees.py -v` → PASS

- [ ] **Step 5: Commit** — `git add switchboard && git commit -m "feat(switchboard): per-task git worktrees"`

---

### Task 7: Runtime interface, FakeRuntime, RunManager

**Files:**
- Create: `src/switchboard/runtimes/__init__.py` (empty), `src/switchboard/runtimes/base.py`, `src/switchboard/runtimes/fake.py`, `src/switchboard/core/runs.py`
- Test: `tests/test_runs.py`

**Interfaces:**
- Produces in `runtimes/base.py`:

```python
@dataclass(frozen=True)
class RunSpec:
    run_id: str
    cwd: Path
    config_dir: Path
    model: str
    session_id: str | None
    auto_allow_commands: tuple[str, ...]

class RuntimeCallbacks(Protocol):
    async def session_started(self, run_id: str, session_id: str) -> None: ...
    async def message(self, run_id: str, text: str) -> None: ...
    async def question(self, run_id: str, kind: str, body: dict[str, Any]) -> dict[str, Any]: ...
    async def turn_finished(self, run_id: str, summary: str) -> None: ...
    async def failed(self, run_id: str, error_kind: str, detail: str) -> None: ...

class WorkerRuntime(Protocol):
    async def start(self, spec: RunSpec, prompt: str) -> None: ...
    async def resume(self, spec: RunSpec, prompt: str) -> None: ...
    async def send(self, run_id: str, text: str, mode: Literal["queue", "interrupt"]) -> None: ...
    async def interrupt(self, run_id: str) -> None: ...
    async def close(self, run_id: str) -> None: ...
    def has_session(self, run_id: str) -> bool: ...
```

`start`/`resume` must return once the session is open and the prompt is sent (they do not wait for the turn to end).

- Produces `FakeRuntime` (test double) with `callbacks` attribute set after construction, lists `started`, `resumed`, `sent`, `closed`, and helper `ask(run_id, kind, body) -> asyncio.Task[dict]`.
- Produces in `core/runs.py` class `RunManager(core: Core, config: Config, runtimes: dict[str, WorkerRuntime])` implementing `RuntimeCallbacks`, plus:
  - `async start_task(task_id: str, *, runtime: str | None = None, role: str = "build", prompt: str | None = None) -> Run | None` (None = queued for lack of capacity)
  - `async answer(question_id: str, answer: dict, *, by: str = "user", via: str) -> Question` (raises `AlreadyAnswered`, `NotFound`)
  - `async send(run_id: str, text: str, mode: Literal["queue", "interrupt"] = "queue") -> None` (raises `RunClosed` for `done`/`stopped`)
  - `async stop(run_id: str) -> Run`
  - `async close_task(task_id: str, status: Literal["done", "cancelled"]) -> Task`
  - `async pump_queue() -> list[Run]`
  - `async check_stalls() -> list[str]` (run ids marked stalled)
  - `async recover() -> None` (Task 8)
  - `listeners: list[Callable[[str, dict], Awaitable[None]]]` — called with `("question", {"question_id": ...})` etc.; M2's Telegram channel subscribes here.
- Produces `RunClosed(Exception)`; `build_prompt(task: Task) -> str`.
- `failed()` closes the runtime session before raising the `failure` question, so `retry` always goes through `WorkerRuntime.resume`.

- [ ] **Step 1: Implement `runtimes/base.py`** with exactly the code in the Interfaces block above (plus imports: `from dataclasses import dataclass`, `from pathlib import Path`, `from typing import Any, Literal, Protocol`).

- [ ] **Step 2: Implement `runtimes/fake.py`**

```python
import asyncio
from typing import Any, Literal

from switchboard.runtimes.base import RunSpec, RuntimeCallbacks


class FakeRuntime:
    def __init__(self) -> None:
        self.callbacks: RuntimeCallbacks | None = None
        self.started: list[tuple[RunSpec, str]] = []
        self.resumed: list[tuple[RunSpec, str]] = []
        self.sent: list[tuple[str, str, str]] = []
        self.closed: list[str] = []
        self.interrupted: list[str] = []
        self._live: set[str] = set()

    async def start(self, spec: RunSpec, prompt: str) -> None:
        self.started.append((spec, prompt))
        self._live.add(spec.run_id)
        assert self.callbacks
        await self.callbacks.session_started(spec.run_id, f"sess-{spec.run_id}")

    async def resume(self, spec: RunSpec, prompt: str) -> None:
        self.resumed.append((spec, prompt))
        self._live.add(spec.run_id)

    async def send(
        self, run_id: str, text: str, mode: Literal["queue", "interrupt"]
    ) -> None:
        self.sent.append((run_id, text, mode))

    async def interrupt(self, run_id: str) -> None:
        self.interrupted.append(run_id)

    async def close(self, run_id: str) -> None:
        self.closed.append(run_id)
        self._live.discard(run_id)

    def has_session(self, run_id: str) -> bool:
        return run_id in self._live

    def ask(self, run_id: str, kind: str, body: dict[str, Any]) -> asyncio.Task:
        assert self.callbacks
        return asyncio.create_task(self.callbacks.question(run_id, kind, body))
```

- [ ] **Step 3: Write the failing test** `tests/test_runs.py`

```python
import asyncio
from datetime import timedelta
from pathlib import Path

import pytest

from switchboard.core import capacity
from switchboard.core.runs import RunClosed, RunManager
from switchboard.core.service import AlreadyAnswered, Core
from switchboard.core.store import connect, utcnow
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo


class Clock:
    def __init__(self):
        self.t = utcnow()

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path, config):
    make_repo(config.repos[0].path)
    clock = Clock()
    core = Core(connect(tmp_path / "db.sqlite"), clock=clock)
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})
    fake.callbacks = manager
    return core, manager, fake, clock


async def test_start_creates_worktree_and_session(env):
    core, manager, fake, _ = env
    task = core.create_task("Fix bug", "app", body="details")
    run = await manager.start_task(task.id)
    assert run is not None
    spec, prompt = fake.started[0]
    assert spec.cwd.exists() and "Fix bug" in prompt and "details" in prompt
    assert spec.auto_allow_commands == ("uv run pytest", "git status")
    run = core.get_run(run.id)
    assert run.status == "running" and run.session_id == f"sess-{run.id}"
    assert core.get_task(task.id).branch == f"sb/{task.id}"


async def test_question_round_trip_and_double_answer(env):
    core, manager, fake, _ = env
    seen = []

    async def listener(kind, data):
        seen.append((kind, data))

    manager.listeners.append(listener)
    run = await manager.start_task(core.create_task("T", "app").id)
    pending = fake.ask(run.id, "decision", {"questions": [{"question": "A or B?"}]})
    await asyncio.sleep(0)
    [q] = core.pending_questions()
    assert seen == [("question", {"question_id": q.id})]
    await manager.answer(q.id, {"answers": {"A or B?": "A"}}, via="web")
    assert await pending == {"answers": {"A or B?": "A"}}
    with pytest.raises(AlreadyAnswered):
        await manager.answer(q.id, {"answers": {"A or B?": "B"}}, via="api")


async def test_no_capacity_queues_then_pump_starts(env):
    core, manager, fake, _ = env
    manager.config.settings.max_concurrent_runs = 1
    first = await manager.start_task(core.create_task("A", "app").id)
    second_task = core.create_task("B", "app")
    assert await manager.start_task(second_task.id) is None
    assert core.get_task(second_task.id).status == "queued"
    await manager.turn_finished(first.id, "done")
    assert core.get_run(first.id).status == "idle"
    assert core.get_task(second_task.id).status == "active"
    assert len(fake.started) == 2


async def test_follow_up_on_idle_run_and_closed_run(env):
    core, manager, fake, _ = env
    run = await manager.start_task(core.create_task("T", "app").id)
    await manager.turn_finished(run.id, "done")
    await manager.send(run.id, "now add tests")
    assert fake.sent[-1] == (run.id, "now add tests", "queue")
    assert core.get_run(run.id).status == "running"
    await manager.stop(run.id)
    assert fake.closed == [run.id]
    with pytest.raises(RunClosed):
        await manager.send(run.id, "more")


async def test_stall_raises_failure_question(env):
    core, manager, _, clock = env
    run = await manager.start_task(core.create_task("T", "app").id)
    clock.t += timedelta(minutes=21)
    assert await manager.check_stalls() == [run.id]
    q = core.pending_question_for(run.id)
    assert q.kind == "failure" and q.body["error_kind"] == "stalled"
    assert core.get_run(run.id).status == "waiting"


async def test_failure_retry_resumes(env):
    core, manager, fake, _ = env
    run = await manager.start_task(core.create_task("T", "app").id)
    await manager.failed(run.id, "crash", "boom")
    q = core.pending_question_for(run.id)
    await manager.answer(q.id, {"action": "retry"}, via="web")
    assert fake.resumed[-1][1].startswith("The previous attempt failed")


async def test_close_task_releases_worktree(env):
    core, manager, fake, _ = env
    task = core.create_task("T", "app")
    run = await manager.start_task(task.id)
    await manager.close_task(task.id, "done")
    assert core.get_task(task.id).status == "done"
    assert core.get_run(run.id).status == "stopped"
    assert fake.closed == [run.id]
    assert not Path(core.get_task(task.id).worktree).exists()
```

Add an empty `tests/__init__.py` so `from tests.test_worktrees import make_repo` resolves.

- [ ] **Step 4: Run to verify it fails** — `uv run pytest tests/test_runs.py -v` → FAIL (`ModuleNotFoundError: switchboard.core.runs`)

- [ ] **Step 5: Implement `core/runs.py`**

```python
import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from switchboard.config import Config
from switchboard.core import capacity, worktrees
from switchboard.core.models import Question, Run, Task
from switchboard.core.service import Core
from switchboard.runtimes.base import RunSpec, WorkerRuntime

Listener = Callable[[str, dict[str, Any]], Awaitable[None]]


class RunClosed(Exception):
    pass


def build_prompt(task: Task) -> str:
    parts = [f"# Task: {task.title}"]
    if task.linear_id:
        parts.append(f"Linear issue: {task.linear_id}")
    if task.body:
        parts.append(task.body)
    parts.append(
        "Work in the current directory (a git worktree on its own branch). "
        "Commit your work with clear messages. Ask with AskUserQuestion when a "
        "product decision is needed. When finished, summarize what you changed.")
    return "\n\n".join(parts)


class RunManager:
    def __init__(
        self, core: Core, config: Config, runtimes: dict[str, WorkerRuntime]
    ) -> None:
        self.core = core
        self.config = config
        self.runtimes = runtimes
        self.listeners: list[Listener] = []
        self._waiters: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._pump_lock = asyncio.Lock()

    # --- helpers ---------------------------------------------------------

    async def _notify(self, kind: str, data: dict[str, Any]) -> None:
        for listener in self.listeners:
            await listener(kind, data)

    def _spec(self, run: Run) -> RunSpec:
        task = self.core.get_task(run.task_id)
        account = next(a for a in self.config.accounts if a.alias == run.account)
        return RunSpec(
            run_id=run.id,
            cwd=Path(run.worktree or ""),
            config_dir=account.config_dir,
            model=self.config.settings.claude_model,
            session_id=run.session_id,
            auto_allow_commands=tuple(self.config.repo(task.repo).auto_allow_commands),
        )

    async def _resume(self, run: Run, prompt: str) -> None:
        runtime = self.runtimes[run.runtime]
        self.core.set_run_status(run.id, "running")
        if runtime.has_session(run.id):
            await runtime.send(run.id, prompt, "queue")
        else:
            await runtime.resume(self._spec(run), prompt)

    # --- starting --------------------------------------------------------

    async def start_task(
        self,
        task_id: str,
        *,
        runtime: str | None = None,
        role: str = "build",
        prompt: str | None = None,
    ) -> Run | None:
        task = self.core.get_task(task_id)
        runtime = runtime or task.default_runtime
        account = capacity.pick_account(self.core, runtime)
        if account is None or not capacity.has_global_slot(
            self.core, self.config.settings.max_concurrent_runs
        ):
            if task.status != "queued":
                self.core.queue_task(task_id)
            return None
        repo = self.config.repo(task.repo)
        path, branch = worktrees.ensure_worktree(
            repo, self.config.settings.worktree_root, task.id)
        self.core.set_task_worktree(task.id, str(path), branch)
        run = self.core.create_run(task.id, runtime, role, account, str(path), branch)
        self.core.set_run_status(run.id, "running")
        run = self.core.get_run(run.id)
        try:
            await self.runtimes[runtime].start(self._spec(run), prompt or build_prompt(task))
        except Exception as exc:  # runtime could not open a session
            await self.failed(run.id, "crash", str(exc))
        return self.core.get_run(run.id)

    async def pump_queue(self) -> list[Run]:
        started: list[Run] = []
        async with self._pump_lock:
            while (task := capacity.next_queued_task(self.core)) is not None:
                run = await self.start_task(task.id)
                if run is None:
                    break
                started.append(run)
        return started

    # --- RuntimeCallbacks ------------------------------------------------

    async def session_started(self, run_id: str, session_id: str) -> None:
        if self.core.get_run(run_id).session_id != session_id:
            self.core.set_session(run_id, session_id)

    async def message(self, run_id: str, text: str) -> None:
        self.core.record_run_message(run_id, text)

    async def question(
        self, run_id: str, kind: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        q = self.core.raise_question(run_id, kind, body)
        future: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future())
        self._waiters[q.id] = future
        await self._notify("question", {"question_id": q.id})
        try:
            return await future
        finally:
            self._waiters.pop(q.id, None)

    async def turn_finished(self, run_id: str, summary: str) -> None:
        self.core.set_run_status(run_id, "idle", summary=summary[:2000])
        await self._notify("run_idle", {"run_id": run_id})
        await self.pump_queue()

    async def failed(self, run_id: str, error_kind: str, detail: str) -> None:
        run = self.core.get_run(run_id)
        if error_kind == "rate_limit" and run.account:
            capacity.set_cooldown(
                self.core, run.account, self.core.clock() + timedelta(minutes=30))
        if error_kind == "auth" and run.account:
            capacity.mark_unusable(self.core, run.account)
        # A failed session is dead or hung; retry reopens it by session_id.
        await self.runtimes[run.runtime].close(run_id)
        self.core.set_run_status(run_id, "failed", error_kind=error_kind)
        if (pending := self.core.pending_question_for(run_id)) is not None:
            self.core.cancel_question(pending.id)
        q = self.core.raise_question(
            run_id, "failure",
            {"error_kind": error_kind, "detail": detail[:2000],
             "actions": ["retry", "requeue", "stop"]})
        await self._notify("question", {"question_id": q.id})

    # --- operator actions ------------------------------------------------

    async def answer(
        self, question_id: str, answer: dict[str, Any], *, by: str = "user", via: str
    ) -> Question:
        q = self.core.answer_question(question_id, answer, by=by, via=via)
        if q.kind == "failure":
            await self._apply_failure_action(q)
            return q
        waiter = self._waiters.get(question_id)
        if waiter is not None and not waiter.done():
            waiter.set_result(answer)
        else:  # the session that asked is gone (restart): restate and resume
            run = self.core.get_run(q.run_id)
            await self._resume(run, (
                "Before an interruption you asked:\n"
                f"{q.body}\n\nThe answer is:\n{answer}\n\nContinue from there."))
        return q

    async def _apply_failure_action(self, q: Question) -> None:
        action = (q.answer or {}).get("action")
        run = self.core.get_run(q.run_id)
        if action == "retry":
            await self._resume(run, (
                "The previous attempt failed "
                f"({q.body.get('error_kind')}: {q.body.get('detail')}). "
                "Check the state of the worktree and continue the task."))
        elif action == "requeue":
            await self.stop(run.id)
            self.core.queue_task(run.task_id)
            await self.pump_queue()
        else:
            await self.stop(run.id)

    async def send(
        self, run_id: str, text: str, mode: Literal["queue", "interrupt"] = "queue"
    ) -> None:
        run = self.core.get_run(run_id)
        if run.status in ("done", "stopped"):
            raise RunClosed(run_id)
        runtime = self.runtimes[run.runtime]
        if run.status == "idle":
            self.core.set_run_status(run_id, "running")
        if runtime.has_session(run_id):
            await runtime.send(run_id, text, mode)
        else:
            await runtime.resume(self._spec(run), text)
        self.core.record_run_message(run_id, f"[operator] {text}")

    async def stop(self, run_id: str) -> Run:
        run = self.core.get_run(run_id)
        if run.status in ("done", "stopped"):
            return run
        if (pending := self.core.pending_question_for(run_id)) is not None:
            self.core.cancel_question(pending.id)
            waiter = self._waiters.get(pending.id)
            if waiter is not None and not waiter.done():
                waiter.cancel()
        await self.runtimes[run.runtime].close(run_id)
        return self.core.set_run_status(run_id, "stopped")

    async def close_task(
        self, task_id: str, status: Literal["done", "cancelled"]
    ) -> Task:
        task = self.core.get_task(task_id)
        for run in self.core.list_runs(task_id=task_id):
            if run.status not in ("done", "stopped", "failed"):
                await self.stop(run.id)
        if task.worktree:
            worktrees.release_worktree(self.config.repo(task.repo), Path(task.worktree))
        return self.core.set_task_status(task_id, status)

    async def check_stalls(self) -> list[str]:
        limit = self.core.clock() - timedelta(minutes=self.config.settings.stall_minutes)
        stalled = [
            r.id for r in self.core.list_runs(statuses=("running",))
            if datetime.fromisoformat(r.last_activity_at) < limit
        ]
        for run_id in stalled:
            await self.failed(run_id, "stalled", "no activity from the agent")
        return stalled
```

- [ ] **Step 6: Run tests** — `uv run pytest tests/test_runs.py -v` → PASS

- [ ] **Step 7: Commit** — `git add switchboard && git commit -m "feat(switchboard): run manager with question futures, queue pump and stalls"`

---

### Task 8: Restart recovery

**Files:**
- Modify: `src/switchboard/core/runs.py` (add `recover`)
- Test: `tests/test_recovery.py`

**Interfaces:**
- Produces `RunManager.recover() -> None`: runs in `starting`/`running` with a `session_id` → `_resume(run, RESTART_PROMPT)`; without `session_id` → `failed(run.id, "crash", "daemon restarted before the session started")`. `waiting` runs are left alone (their question stays answerable; `answer()` resumes them because no waiter exists). `idle` runs untouched.

- [ ] **Step 1: Write the failing test** `tests/test_recovery.py`

```python
import pytest

from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo


@pytest.fixture
def db_path(tmp_path, config):
    make_repo(config.repos[0].path)
    return tmp_path / "db.sqlite"


def boot(db_path, config):
    core = Core(connect(db_path))
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})
    fake.callbacks = manager
    return core, manager, fake


async def test_waiting_run_resumes_when_answered_after_restart(db_path, config):
    core, manager, fake = boot(db_path, config)
    run = await manager.start_task(core.create_task("T", "app").id)
    fake.ask(run.id, "decision", {"questions": [{"question": "A or B?"}]})
    import asyncio
    await asyncio.sleep(0)
    [q] = core.pending_questions()

    core2, manager2, fake2 = boot(db_path, config)   # simulated restart
    await manager2.recover()
    assert fake2.resumed == []                        # waiting run not resumed yet
    await manager2.answer(q.id, {"answers": {"A or B?": "B"}}, via="web")
    spec, prompt = fake2.resumed[0]
    assert spec.session_id == f"sess-{run.id}"
    assert "A or B?" in prompt and "'B'" in prompt
    assert core2.get_run(run.id).status == "running"


async def test_running_run_resumed_on_boot(db_path, config):
    core, manager, _ = boot(db_path, config)
    run = await manager.start_task(core.create_task("T", "app").id)
    core2, manager2, fake2 = boot(db_path, config)
    await manager2.recover()
    assert fake2.resumed[0][1].startswith("The daemon restarted")


async def test_run_without_session_fails_on_boot(db_path, config):
    core, _, _ = boot(db_path, config)
    task = core.create_task("T", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/wt", "b")
    core2, manager2, _ = boot(db_path, config)
    await manager2.recover()
    assert core2.get_run(run.id).status == "failed"
    assert core2.pending_question_for(run.id).kind == "failure"
```

- [ ] **Step 2: Run to verify it fails** — FAIL with `AttributeError: 'RunManager' object has no attribute 'recover'`

- [ ] **Step 3: Implement** — add to `RunManager`:

```python
    RESTART_PROMPT = (
        "The daemon restarted and your previous turn was interrupted. "
        "Check the state of the worktree and continue the task.")

    async def recover(self) -> None:
        for run in self.core.list_runs(statuses=("starting", "running")):
            if run.session_id:
                await self._resume(run, self.RESTART_PROMPT)
            else:
                await self.failed(
                    run.id, "crash", "daemon restarted before the session started")
```

- [ ] **Step 4: Run tests** — `uv run pytest tests/test_recovery.py tests/test_runs.py -v` → PASS

- [ ] **Step 5: Commit** — `git add switchboard && git commit -m "feat(switchboard): restart recovery"`

---

### Task 9: Auto-allow policy and Claude runtime

**Files:**
- Create: `src/switchboard/runtimes/policy.py`, `src/switchboard/runtimes/claude.py`, `tests/live/__init__.py`, `tests/live/test_claude_live.py`
- Test: `tests/test_policy.py`, `tests/test_claude_runtime.py`

**Interfaces:**
- Produces `is_auto_allowed(tool_name: str, tool_input: dict, cwd: Path, commands: tuple[str, ...]) -> bool`.
- Produces `ClaudeRuntime(client_factory: Callable[[ClaudeAgentOptions], Any] = ClaudeSDKClient)` implementing `WorkerRuntime`; `callbacks` attribute set after construction (same as `FakeRuntime`).
- AskUserQuestion answers: the `decision` question body is `{"questions": tool_input["questions"]}`; the answer dict is `{"answers": {<question text>: <label or free text>}}`; the runtime returns `PermissionResultAllow(updated_input={**tool_input, "answers": answer["answers"]})`.
- Permission answers: `{"allow": bool, "message"?: str}`.

- [ ] **Step 1: Write the failing policy test** `tests/test_policy.py`

```python
from pathlib import Path

from switchboard.runtimes.policy import is_auto_allowed

CWD = Path("/wt/app/t_1")
CMDS = ("uv run pytest", "git status")


def test_read_only_tools_allowed():
    assert is_auto_allowed("Grep", {"pattern": "x"}, CWD, CMDS)
    assert is_auto_allowed("Read", {"file_path": "/wt/app/t_1/a.py"}, CWD, CMDS)


def test_edits_inside_worktree_only():
    assert is_auto_allowed("Edit", {"file_path": "/wt/app/t_1/a.py"}, CWD, CMDS)
    assert is_auto_allowed("Write", {"file_path": "src/b.py"}, CWD, CMDS)
    assert not is_auto_allowed("Edit", {"file_path": "/etc/passwd"}, CWD, CMDS)
    assert not is_auto_allowed("Write", {"file_path": "../../x"}, CWD, CMDS)
    assert not is_auto_allowed("Read", {"file_path": "/home/me/.ssh/id_rsa"}, CWD, CMDS)


def test_bash_prefix_without_metacharacters():
    assert is_auto_allowed("Bash", {"command": "uv run pytest -q"}, CWD, CMDS)
    assert is_auto_allowed("Bash", {"command": "git status"}, CWD, CMDS)
    assert not is_auto_allowed("Bash", {"command": "git statusx"}, CWD, CMDS)
    assert not is_auto_allowed("Bash", {"command": "uv run pytest; rm -rf ~"}, CWD, CMDS)
    assert not is_auto_allowed("Bash", {"command": "uv run pytest $(curl x)"}, CWD, CMDS)
    assert not is_auto_allowed("Bash", {"command": "git push"}, CWD, CMDS)


def test_unknown_tools_ask():
    assert not is_auto_allowed("WebFetch", {"url": "https://x"}, CWD, CMDS)
```

- [ ] **Step 2: Run to verify it fails** — FAIL (`ModuleNotFoundError`)

- [ ] **Step 3: Implement `runtimes/policy.py`**

```python
from pathlib import Path
from typing import Any

READ_TOOLS = {"Read", "Glob", "Grep", "LS", "TodoWrite"}
EDIT_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}
PATH_KEYS = ("file_path", "notebook_path", "path")
SHELL_META = set(";&|`$<>\n\\")


def _inside(cwd: Path, raw: str) -> bool:
    target = (cwd / raw).resolve() if not Path(raw).is_absolute() else Path(raw).resolve()
    return target.is_relative_to(cwd.resolve())


def is_auto_allowed(
    tool_name: str, tool_input: dict[str, Any], cwd: Path, commands: tuple[str, ...]
) -> bool:
    if tool_name in READ_TOOLS | EDIT_TOOLS:
        paths = [tool_input[k] for k in PATH_KEYS if isinstance(tool_input.get(k), str)]
        return all(_inside(cwd, p) for p in paths)
    if tool_name == "Bash":
        command = str(tool_input.get("command", "")).strip()
        if any(ch in SHELL_META for ch in command):
            return False
        return any(command == c or command.startswith(c + " ") for c in commands)
    return False
```

- [ ] **Step 4: Run policy tests** — `uv run pytest tests/test_policy.py -v` → PASS

- [ ] **Step 5: Write the failing runtime test** `tests/test_claude_runtime.py` (uses a fake SDK client; no network)

```python
import asyncio
from pathlib import Path

from claude_agent_sdk import (
    AssistantMessage,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolPermissionContext,
)

from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.claude import ClaudeRuntime


class FakeClient:
    instances: list["FakeClient"] = []

    def __init__(self, options):
        self.options = options
        self.queries: list[str] = []
        self.interrupted = False
        self.inbox: asyncio.Queue = asyncio.Queue()
        FakeClient.instances.append(self)

    async def connect(self):
        pass

    async def disconnect(self):
        await self.inbox.put(None)

    async def query(self, prompt):
        self.queries.append(prompt)

    async def interrupt(self):
        self.interrupted = True

    async def receive_messages(self):
        while (msg := await self.inbox.get()) is not None:
            yield msg


class Recorder:
    def __init__(self):
        self.events = []
        self.answer = {}

    async def session_started(self, run_id, session_id):
        self.events.append(("session", session_id))

    async def message(self, run_id, text):
        self.events.append(("message", text))

    async def question(self, run_id, kind, body):
        self.events.append(("question", kind, body))
        return self.answer

    async def turn_finished(self, run_id, summary):
        self.events.append(("finished", summary))

    async def failed(self, run_id, error_kind, detail):
        self.events.append(("failed", error_kind))


def spec(tmp_path: Path) -> RunSpec:
    return RunSpec(run_id="r_1", cwd=tmp_path, config_dir=tmp_path / "cfg",
                   model="claude-opus-5-5", session_id=None,
                   auto_allow_commands=("uv run pytest",))


def result(**kw):
    base = dict(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                num_turns=1, session_id="s-1", result="all done")
    base.update(kw)
    return ResultMessage(**base)


async def start(tmp_path):
    FakeClient.instances.clear()
    rec = Recorder()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = rec
    await rt.start(spec(tmp_path), "do it")
    return rt, rec, FakeClient.instances[0]


async def test_options_and_stream(tmp_path):
    rt, rec, client = await start(tmp_path)
    assert client.options.cwd == tmp_path
    assert client.options.env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "cfg")
    assert client.options.model == "claude-opus-5-5"
    assert client.queries == ["do it"]
    await client.inbox.put(SystemMessage(subtype="init", data={"session_id": "s-1"}))
    await client.inbox.put(AssistantMessage(content=[TextBlock(text="working")],
                                            model="m"))
    await client.inbox.put(result())
    await asyncio.sleep(0.01)
    assert rec.events == [("session", "s-1"), ("message", "working"),
                          ("finished", "all done")]
    await rt.close("r_1")
    assert not rt.has_session("r_1")


async def test_rate_limit_result_reports_failure(tmp_path):
    rt, rec, client = await start(tmp_path)

    async def failed_and_close(run_id, error_kind, detail):
        rec.events.append(("failed", error_kind))
        await rt.close(run_id)             # what RunManager.failed does
        rec.events.append(("closed",))

    rec.failed = failed_and_close
    await client.inbox.put(result(is_error=True, api_error_status=429, result="limit"))
    await asyncio.sleep(0.01)
    assert rec.events[-2:] == [("failed", "rate_limit"), ("closed",)]
    assert not rt.has_session("r_1")


async def test_permission_callback(tmp_path):
    rt, rec, client = await start(tmp_path)
    can_use = client.options.can_use_tool
    ctx = ToolPermissionContext(tool_use_id="tu_1", title="Run git push")
    allowed = await can_use("Bash", {"command": "uv run pytest"}, ctx)
    assert isinstance(allowed, PermissionResultAllow)
    assert rec.events == []                       # auto-allowed: no question
    rec.answer = {"allow": False, "message": "no pushing"}
    denied = await can_use("Bash", {"command": "git push"}, ctx)
    assert isinstance(denied, PermissionResultDeny) and denied.message == "no pushing"
    assert rec.events[-1][:2] == ("question", "permission")


async def test_ask_user_question(tmp_path):
    rt, rec, client = await start(tmp_path)
    qs = [{"question": "A or B?", "header": "Pick", "multiSelect": False,
           "options": [{"label": "A", "description": ""},
                       {"label": "B", "description": ""}]}]
    rec.answer = {"answers": {"A or B?": "B"}}
    res = await client.options.can_use_tool(
        "AskUserQuestion", {"questions": qs}, ToolPermissionContext(tool_use_id="t"))
    assert rec.events[-1] == ("question", "decision", {"questions": qs})
    assert res.updated_input == {"questions": qs, "answers": {"A or B?": "B"}}


async def test_send_interrupt_mode(tmp_path):
    rt, rec, client = await start(tmp_path)
    await rt.send("r_1", "stop and use X", "interrupt")
    assert client.interrupted and client.queries[-1] == "stop and use X"
```

- [ ] **Step 6: Run to verify it fails** — FAIL (`ModuleNotFoundError: switchboard.runtimes.claude`)

- [ ] **Step 7: Implement `runtimes/claude.py`**

```python
import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any, Literal

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolPermissionContext,
)

from switchboard.runtimes.base import RunSpec, RuntimeCallbacks
from switchboard.runtimes.policy import is_auto_allowed


@dataclass
class _Session:
    client: Any
    pump: asyncio.Task[None]


def _error_kind(msg: ResultMessage) -> str:
    if msg.api_error_status == 429:
        return "rate_limit"
    if msg.api_error_status in (401, 403):
        return "auth"
    return "crash"


class ClaudeRuntime:
    def __init__(
        self, client_factory: Callable[..., Any] = ClaudeSDKClient
    ) -> None:
        self.client_factory = client_factory
        self.callbacks: RuntimeCallbacks | None = None
        self._sessions: dict[str, _Session] = {}

    def has_session(self, run_id: str) -> bool:
        return run_id in self._sessions

    async def start(self, spec: RunSpec, prompt: str) -> None:
        await self._open(spec, resume=None)
        await self._sessions[spec.run_id].client.query(prompt)

    async def resume(self, spec: RunSpec, prompt: str) -> None:
        await self._open(spec, resume=spec.session_id)
        await self._sessions[spec.run_id].client.query(prompt)

    async def send(
        self, run_id: str, text: str, mode: Literal["queue", "interrupt"]
    ) -> None:
        client = self._sessions[run_id].client
        if mode == "interrupt":
            await client.interrupt()
        await client.query(text)

    async def interrupt(self, run_id: str) -> None:
        await self._sessions[run_id].client.interrupt()

    async def close(self, run_id: str) -> None:
        session = self._sessions.pop(run_id, None)
        if session is None:
            return
        await session.client.disconnect()
        # close() can be reached from inside the pump (pump -> failed -> close);
        # disconnecting ends the stream, and cancelling ourselves would abort
        # the failure handling mid-way.
        if session.pump is not asyncio.current_task():
            session.pump.cancel()

    async def _open(self, spec: RunSpec, resume: str | None) -> None:
        if spec.run_id in self._sessions:
            return
        options = ClaudeAgentOptions(
            cwd=spec.cwd,
            env={"CLAUDE_CONFIG_DIR": str(spec.config_dir)},
            model=spec.model,
            resume=resume,
            permission_mode="default",
            setting_sources=["project"],
            can_use_tool=partial(self._can_use_tool, spec),
        )
        client = self.client_factory(options=options)
        await client.connect()
        pump = asyncio.create_task(self._pump(spec.run_id, client))
        self._sessions[spec.run_id] = _Session(client=client, pump=pump)

    async def _pump(self, run_id: str, client: Any) -> None:
        assert self.callbacks
        cb = self.callbacks
        try:
            async for msg in client.receive_messages():
                if isinstance(msg, SystemMessage) and msg.subtype == "init":
                    if sid := msg.data.get("session_id"):
                        await cb.session_started(run_id, sid)
                elif isinstance(msg, AssistantMessage):
                    text = "".join(
                        b.text for b in msg.content if isinstance(b, TextBlock))
                    if text:
                        await cb.message(run_id, text)
                elif isinstance(msg, ResultMessage):
                    await cb.session_started(run_id, msg.session_id)
                    if msg.is_error:
                        await cb.failed(run_id, _error_kind(msg), msg.result or "")
                    else:
                        await cb.turn_finished(run_id, msg.result or "")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._sessions.pop(run_id, None)
            await cb.failed(run_id, "crash", repr(exc))

    async def _can_use_tool(
        self,
        spec: RunSpec,
        tool_name: str,
        tool_input: dict[str, Any],
        context: ToolPermissionContext,
    ) -> PermissionResultAllow | PermissionResultDeny:
        assert self.callbacks
        if tool_name == "AskUserQuestion":
            answer = await self.callbacks.question(
                spec.run_id, "decision", {"questions": tool_input.get("questions", [])})
            return PermissionResultAllow(
                updated_input={**tool_input, "answers": answer.get("answers", {})})
        if is_auto_allowed(tool_name, tool_input, spec.cwd, spec.auto_allow_commands):
            return PermissionResultAllow()
        answer = await self.callbacks.question(
            spec.run_id, "permission",
            {"tool": tool_name, "input": tool_input, "title": context.title})
        if answer.get("allow"):
            return PermissionResultAllow()
        return PermissionResultDeny(message=answer.get("message", "Denied by operator"))
```

- [ ] **Step 8: Run unit tests** — `uv run pytest tests/test_claude_runtime.py tests/test_policy.py -v` → PASS. If a message class constructor in the test rejects a keyword (SDK dataclass fields differ), fix the test fixture to the SDK's actual field names (`python -c "import claude_agent_sdk, dataclasses; print([f.name for f in dataclasses.fields(claude_agent_sdk.AssistantMessage)])"`), not the runtime.

- [ ] **Step 9: Write the live smoke test** `tests/live/test_claude_live.py` (opt-in; verifies the AskUserQuestion answer format against the real CLI)

```python
import asyncio
import os
from pathlib import Path

import pytest

from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.claude import ClaudeRuntime

pytestmark = pytest.mark.live


class Answering:
    def __init__(self):
        self.finished = asyncio.Event()
        self.questions = []
        self.summary = ""

    async def session_started(self, run_id, session_id): ...
    async def message(self, run_id, text): ...

    async def question(self, run_id, kind, body):
        self.questions.append((kind, body))
        if kind == "decision":
            q = body["questions"][0]
            return {"answers": {q["question"]: q["options"][1]["label"]}}
        return {"allow": True}

    async def turn_finished(self, run_id, summary):
        self.summary = summary
        self.finished.set()

    async def failed(self, run_id, error_kind, detail):
        raise AssertionError(f"{error_kind}: {detail}")


async def test_ask_user_question_round_trip(tmp_path):
    config_dir = Path(os.environ["SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR"])
    rec = Answering()
    rt = ClaudeRuntime()
    rt.callbacks = rec
    spec = RunSpec("r_live", tmp_path, config_dir, "claude-opus-5-5", None, ())
    await rt.start(spec, (
        "Use the AskUserQuestion tool once to ask me to pick between 'red' and "
        "'blue' (in that order), then reply with only the colour I picked."))
    await asyncio.wait_for(rec.finished.wait(), timeout=180)
    await rt.close("r_live")
    assert rec.questions and rec.questions[0][0] == "decision"
    assert "blue" in rec.summary.lower()
```

Run manually once: `SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR=~/.claude uv run pytest -m live -v`
Expected: PASS. If it fails because the model does not see the answer, inspect the SDK's AskUserQuestion docs (`code.claude.com/docs/en/agent-sdk`, "user input") and adjust only the `updated_input` shape in `_can_use_tool` and its unit test.

- [ ] **Step 10: Commit** — `git add switchboard && git commit -m "feat(switchboard): Claude Agent SDK runtime with auto-allow policy"`

---

### Task 10: JSON API

**Files:**
- Create: `src/switchboard/web/__init__.py` (empty), `src/switchboard/web/auth.py`, `src/switchboard/web/api.py`
- Test: `tests/test_api.py`

**Interfaces:**
- Consumes: `RunManager`, `Core`, `AlreadyAnswered`, `NotFound`, `RunClosed`.
- Produces `require_login(settings: Settings) -> Callable` (FastAPI dependency factory) and `api_router(manager: RunManager) -> APIRouter` mounted at `/api`.
- Responses: `GET /api/inbox` → `{"questions": [...], "runs": [...]}`; `POST /api/tasks` body `{"title", "repo", "body"?, "runtime"?, "start"?: bool}` → task JSON (201); `GET /api/tasks`; `GET /api/tasks/{id}` → task + runs + events; `GET /api/questions/{id}`; `POST /api/questions/{id}/answer` body `{"answer": {...}}` → question JSON, 409 `{"detail": {"answered_by", "answered_via"}}` if already answered; `GET /api/runs/{id}` → run + last 50 events; `POST /api/runs/{id}/send` body `{"text", "mode"?}` (409 if closed); `POST /api/runs/{id}/stop`; `POST /api/tasks/{id}/close` body `{"status": "done"|"cancelled"}`. Unknown ids → 404.

- [ ] **Step 1: Write the failing test** `tests/test_api.py`

```python
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.api import api_router
from tests.test_worktrees import make_repo

H = {"Tailscale-User-Login": "me@example.com"}


@pytest.fixture
def env(tmp_path, config):
    make_repo(config.repos[0].path)
    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})
    fake.callbacks = manager
    app = FastAPI()
    app.include_router(api_router(manager), prefix="/api")
    return TestClient(app), core, manager, fake


def test_login_required(env):
    client, *_ = env
    assert client.get("/api/inbox").status_code == 403
    assert client.get("/api/inbox", headers={"Tailscale-User-Login": "x@y"}).status_code == 403
    assert client.get("/api/inbox", headers=H).status_code == 200


def test_create_and_start_task(env):
    client, core, _, fake = env
    r = client.post("/api/tasks", headers=H,
                    json={"title": "Fix", "repo": "app", "start": True})
    assert r.status_code == 201
    task = client.get(f"/api/tasks/{r.json()['id']}", headers=H).json()
    assert task["status"] == "active" and len(task["runs"]) == 1


def test_answer_then_conflict(env):
    client, core, _, fake = env
    r = client.post("/api/tasks", headers=H,
                    json={"title": "T", "repo": "app", "start": True})
    run_id = client.get(f"/api/tasks/{r.json()['id']}", headers=H).json()["runs"][0]["id"]
    q = core.raise_question(run_id, "permission", {"tool": "Bash"})
    ok = client.post(f"/api/questions/{q.id}/answer", headers=H,
                     json={"answer": {"allow": True}})
    assert ok.status_code == 200 and ok.json()["status"] == "answered"
    again = client.post(f"/api/questions/{q.id}/answer", headers=H,
                        json={"answer": {"allow": False}})
    assert again.status_code == 409
    assert again.json()["detail"]["answered_via"] == "api"


def test_unknown_ids_and_closed_runs(env):
    client, core, *_ = env
    assert client.post("/api/questions/q_nope/answer", headers=H,
                       json={"answer": {}}).status_code == 404
    assert client.get("/api/runs/r_nope", headers=H).status_code == 404
    r = client.post("/api/tasks", headers=H,
                    json={"title": "T", "repo": "app", "start": True})
    run_id = client.get(f"/api/tasks/{r.json()['id']}", headers=H).json()["runs"][0]["id"]
    assert client.post(f"/api/runs/{run_id}/stop", headers=H).status_code == 200
    assert client.post(f"/api/runs/{run_id}/send", headers=H,
                       json={"text": "x"}).status_code == 409


def test_unknown_repo_is_422(env):
    client, *_ = env
    r = client.post("/api/tasks", headers=H, json={"title": "T", "repo": "nope"})
    assert r.status_code == 422
```

The conflict test raises the question directly in core (no live waiter), which is the post-restart path: the first answer resumes the run through the runtime, and the second gets 409.

- [ ] **Step 2: Run to verify it fails** — FAIL (`ModuleNotFoundError: switchboard.web.api`)

- [ ] **Step 3: Implement `web/auth.py`**

```python
from collections.abc import Callable

from fastapi import Header, HTTPException

from switchboard.config import Settings


def require_login(settings: Settings) -> Callable[[str | None], None]:
    def dependency(
        tailscale_user_login: str | None = Header(default=None),
    ) -> None:
        if tailscale_user_login != settings.tailscale_login:
            raise HTTPException(status_code=403, detail="forbidden")

    return dependency
```

- [ ] **Step 4: Implement `web/api.py`**

```python
from dataclasses import asdict
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from switchboard.core.runs import RunClosed, RunManager
from switchboard.core.service import AlreadyAnswered, NotFound
from switchboard.web.auth import require_login


class NewTask(BaseModel):
    title: str
    repo: str
    body: str = ""
    runtime: Literal["claude", "codex"] = "claude"
    start: bool = False


class AnswerBody(BaseModel):
    answer: dict[str, Any]


class SendBody(BaseModel):
    text: str
    mode: Literal["queue", "interrupt"] = "queue"


class CloseBody(BaseModel):
    status: Literal["done", "cancelled"]


def api_router(manager: RunManager) -> APIRouter:
    core = manager.core
    router = APIRouter(dependencies=[Depends(require_login(manager.config.settings))])

    def found(fn, *args):
        try:
            return fn(*args)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {exc}") from exc

    @router.get("/inbox")
    def inbox() -> dict[str, Any]:
        return {
            "questions": [asdict(q) for q in core.pending_questions()],
            "runs": [asdict(r) for r in core.list_runs()[:50]],
        }

    @router.get("/tasks")
    def tasks() -> list[dict[str, Any]]:
        return [asdict(t) for t in core.list_tasks()]

    @router.post("/tasks", status_code=201)
    async def create_task(body: NewTask) -> dict[str, Any]:
        try:
            manager.config.repo(body.repo)
        except KeyError as exc:
            raise HTTPException(422, f"unknown repo {body.repo}") from exc
        task = core.create_task(body.title, body.repo, body=body.body,
                                runtime=body.runtime)
        if body.start:
            await manager.start_task(task.id)
        return asdict(core.get_task(task.id))

    @router.get("/tasks/{task_id}")
    def task(task_id: str) -> dict[str, Any]:
        t = found(core.get_task, task_id)
        return {**asdict(t),
                "runs": [asdict(r) for r in core.list_runs(task_id=task_id)],
                "events": core.events_for("task", task_id)}

    @router.post("/tasks/{task_id}/close")
    async def close_task(task_id: str, body: CloseBody) -> dict[str, Any]:
        found(core.get_task, task_id)
        return asdict(await manager.close_task(task_id, body.status))

    @router.get("/questions/{question_id}")
    def question(question_id: str) -> dict[str, Any]:
        return asdict(found(core.get_question, question_id))

    @router.post("/questions/{question_id}/answer")
    async def answer(question_id: str, body: AnswerBody) -> dict[str, Any]:
        found(core.get_question, question_id)
        try:
            q = await manager.answer(question_id, body.answer, via="api")
        except AlreadyAnswered as exc:
            raise HTTPException(409, {
                "answered_by": exc.question.answered_by,
                "answered_via": exc.question.answered_via,
                "status": exc.question.status}) from exc
        return asdict(q)

    @router.get("/runs/{run_id}")
    def run(run_id: str) -> dict[str, Any]:
        r = found(core.get_run, run_id)
        return {**asdict(r), "events": core.events_for("run", run_id)[-50:]}

    @router.post("/runs/{run_id}/send")
    async def send(run_id: str, body: SendBody) -> dict[str, str]:
        found(core.get_run, run_id)
        try:
            await manager.send(run_id, body.text, body.mode)
        except RunClosed as exc:
            raise HTTPException(409, "run is closed") from exc
        return {"status": "sent"}

    @router.post("/runs/{run_id}/stop")
    async def stop(run_id: str) -> dict[str, Any]:
        found(core.get_run, run_id)
        return asdict(await manager.stop(run_id))

    return router
```

- [ ] **Step 5: Run tests** — `uv run pytest tests/test_api.py -v` → PASS

- [ ] **Step 6: Commit** — `git add switchboard && git commit -m "feat(switchboard): JSON API with tailscale login check"`

---

### Task 11: Web pages

**Files:**
- Create: `src/switchboard/web/answers.py`, `src/switchboard/web/pages.py`, `src/switchboard/web/templates/{base,inbox,question,run,task,new_task}.html`
- Test: `tests/test_pages.py`

**Interfaces:**
- Produces `form_to_answer(question: Question, form: Mapping[str, str]) -> dict[str, Any]`:
  - `permission` / `approval`: form `decision=allow|deny`, optional `message` → `{"allow": bool, "message": str}`
  - `decision`: for question index `i`, field `q{i}` (chosen label) or `q{i}_other` (free text, wins when non-empty) → `{"answers": {question_text: value}}`
  - `failure`: form `action=retry|requeue|stop` → `{"action": action}`
- Produces `pages_router(manager: RunManager) -> APIRouter` (same login dependency) with `GET /`, `GET /q/{id}`, `POST /q/{id}`, `GET /run/{id}`, `POST /run/{id}/send`, `POST /run/{id}/stop`, `GET /task/{id}`, `GET /new`, `POST /new`. POST routes redirect with 303.

- [ ] **Step 1: Write the failing test** `tests/test_pages.py`

```python
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.answers import form_to_answer
from switchboard.web.pages import pages_router
from tests.test_worktrees import make_repo

H = {"Tailscale-User-Login": "me@example.com"}


@pytest.fixture
def env(tmp_path, config):
    make_repo(config.repos[0].path)
    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})
    fake.callbacks = manager
    app = FastAPI()
    app.include_router(pages_router(manager))
    return TestClient(app, follow_redirects=False), core


def test_form_to_answer_decision_prefers_other(env):
    _, core = env
    task = core.create_task("T", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/wt", "b")
    q = core.raise_question(run.id, "decision", {"questions": [
        {"question": "Colour?", "options": [{"label": "red"}, {"label": "blue"}]},
        {"question": "Size?", "options": [{"label": "S"}]}]})
    assert form_to_answer(q, {"q0": "blue", "q1": "S", "q1_other": "XL"}) == {
        "answers": {"Colour?": "blue", "Size?": "XL"}}


def test_new_task_flow_and_answer_page(env):
    client, core = env
    r = client.post("/new", headers=H, data={"title": "Fix", "repo": "app",
                                             "body": "", "start": "on"})
    assert r.status_code == 303
    task = core.list_tasks()[0]
    run = core.list_runs(task_id=task.id)[0]
    q = core.raise_question(run.id, "permission",
                            {"tool": "Bash", "input": {"command": "git push"},
                             "title": "Run git push"})
    page = client.get("/", headers=H)
    assert "Run git push" in page.text
    assert client.get(f"/q/{q.id}", headers=H).status_code == 200
    r = client.post(f"/q/{q.id}", headers=H, data={"decision": "deny"})
    assert r.status_code == 303
    assert core.get_question(q.id).answer == {"allow": False, "message": ""}
    again = client.post(f"/q/{q.id}", headers=H, data={"decision": "allow"})
    assert again.status_code == 409 and "already answered" in again.text


def test_pages_require_login(env):
    client, _ = env
    assert client.get("/").status_code == 403
```

- [ ] **Step 2: Run to verify it fails** — FAIL (`ModuleNotFoundError`)

- [ ] **Step 3: Implement `web/answers.py`**

```python
from collections.abc import Mapping
from typing import Any

from switchboard.core.models import Question


def form_to_answer(question: Question, form: Mapping[str, str]) -> dict[str, Any]:
    if question.kind in ("permission", "approval"):
        return {"allow": form.get("decision") == "allow",
                "message": form.get("message", "")}
    if question.kind == "failure":
        return {"action": form.get("action", "stop")}
    answers: dict[str, str] = {}
    for i, q in enumerate(question.body.get("questions", [])):
        other = form.get(f"q{i}_other", "").strip()
        answers[q["question"]] = other or form.get(f"q{i}", "")
    return {"answers": answers}
```

- [ ] **Step 4: Implement `web/pages.py`**

```python
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from switchboard.core.runs import RunClosed, RunManager
from switchboard.core.service import AlreadyAnswered, NotFound
from switchboard.web.answers import form_to_answer
from switchboard.web.auth import require_login

TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")


def pages_router(manager: RunManager) -> APIRouter:
    core = manager.core
    router = APIRouter(dependencies=[Depends(require_login(manager.config.settings))])

    def found(fn, *args):
        try:
            return fn(*args)
        except NotFound as exc:
            raise HTTPException(404, "not found") from exc

    def render(request: Request, name: str, status: int = 200, **ctx) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(request, name, ctx, status_code=status)

    @router.get("/", response_class=HTMLResponse)
    def inbox(request: Request) -> HTMLResponse:
        return render(request, "inbox.html", questions=core.pending_questions(),
                      runs=core.list_runs()[:30], tasks=core.list_tasks()[:30])

    @router.get("/q/{question_id}", response_class=HTMLResponse)
    def question(request: Request, question_id: str) -> HTMLResponse:
        q = found(core.get_question, question_id)
        run = core.get_run(q.run_id)
        context = [e for e in core.events_for("run", run.id)
                   if e["kind"] == "run.message"][-5:]
        return render(request, "question.html", q=q, run=run,
                      task=core.get_task(run.task_id), context=context)

    @router.post("/q/{question_id}")
    async def answer(request: Request, question_id: str) -> HTMLResponse:
        q = found(core.get_question, question_id)
        form = {k: str(v) for k, v in (await request.form()).items()}
        try:
            await manager.answer(question_id, form_to_answer(q, form), via="web")
        except AlreadyAnswered as exc:
            return render(request, "question.html", status=409, q=exc.question,
                          run=core.get_run(q.run_id), task=None, context=[],
                          error=f"already answered by {exc.question.answered_by} "
                                f"via {exc.question.answered_via}")
        return RedirectResponse("/", status_code=303)

    @router.get("/run/{run_id}", response_class=HTMLResponse)
    def run(request: Request, run_id: str) -> HTMLResponse:
        r = found(core.get_run, run_id)
        return render(request, "run.html", run=r, task=core.get_task(r.task_id),
                      events=core.events_for("run", run_id)[-40:],
                      pending=core.pending_question_for(run_id))

    @router.post("/run/{run_id}/send")
    async def send(run_id: str, text: str = Form(...),
                   mode: str = Form("queue")) -> RedirectResponse:
        found(core.get_run, run_id)
        try:
            await manager.send(run_id, text, "interrupt" if mode == "interrupt" else "queue")
        except RunClosed as exc:
            raise HTTPException(409, "run is closed") from exc
        return RedirectResponse(f"/run/{run_id}", status_code=303)

    @router.post("/run/{run_id}/stop")
    async def stop(run_id: str) -> RedirectResponse:
        found(core.get_run, run_id)
        await manager.stop(run_id)
        return RedirectResponse(f"/run/{run_id}", status_code=303)

    @router.get("/task/{task_id}", response_class=HTMLResponse)
    def task(request: Request, task_id: str) -> HTMLResponse:
        t = found(core.get_task, task_id)
        return render(request, "task.html", task=t,
                      runs=core.list_runs(task_id=task_id),
                      events=core.events_for("task", task_id))

    @router.get("/new", response_class=HTMLResponse)
    def new_form(request: Request) -> HTMLResponse:
        return render(request, "new_task.html", repos=manager.config.repos)

    @router.post("/new")
    async def new(title: str = Form(...), repo: str = Form(...), body: str = Form(""),
                  start: str | None = Form(None)) -> RedirectResponse:
        try:
            manager.config.repo(repo)
        except KeyError as exc:
            raise HTTPException(422, "unknown repo") from exc
        task = core.create_task(title, repo, body=body)
        if start:
            await manager.start_task(task.id)
        return RedirectResponse(f"/task/{task.id}", status_code=303)

    return router
```

- [ ] **Step 5: Create templates.** Mobile-first, no JS framework, no external assets.

`base.html`:

```html
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{% block title %}Switchboard{% endblock %}</title>
<style>
  :root { --bg:#fff; --fg:#111; --muted:#666; --line:#ddd; --accent:#2457d6; }
  @media (prefers-color-scheme: dark) {
    :root { --bg:#111; --fg:#eee; --muted:#999; --line:#333; --accent:#7aa2ff; } }
  body { background:var(--bg); color:var(--fg); font:16px/1.45 system-ui, sans-serif;
         margin:0 auto; max-width:720px; padding:12px 16px 48px; }
  a { color:var(--accent); } .muted { color:var(--muted); font-size:14px; }
  .card { border:1px solid var(--line); border-radius:10px; padding:12px; margin:10px 0; }
  button, input[type=submit] { font-size:16px; padding:10px 14px; margin:4px 4px 4px 0;
         border-radius:8px; border:1px solid var(--line); background:var(--bg); color:var(--fg); }
  textarea, input[type=text], select { width:100%; box-sizing:border-box; font-size:16px;
         padding:8px; border-radius:8px; border:1px solid var(--line);
         background:var(--bg); color:var(--fg); }
  pre { white-space:pre-wrap; word-break:break-word; font-size:14px; }
  .error { color:#c33; }
</style>
</head>
<body>
<nav><a href="/">Inbox</a> · <a href="/new">New task</a></nav>
{% block body %}{% endblock %}
</body>
</html>
```

`inbox.html`:

```html
{% extends "base.html" %}
{% block body %}
<h2>Waiting on you ({{ questions|length }})</h2>
{% for q in questions %}
<div class="card">
  <div class="muted">{{ q.kind }} · {{ q.created_at }}</div>
  <a href="/q/{{ q.id }}">
    {{ q.body.title or q.body.get('error_kind') or (q.body.questions[0].question if q.body.questions else q.id) }}
  </a>
</div>
{% else %}<p class="muted">Nothing waiting.</p>{% endfor %}
<h2>Runs</h2>
{% for r in runs %}
<div class="card"><a href="/run/{{ r.id }}">{{ r.id }}</a>
  <span class="muted">{{ r.runtime }} · {{ r.status }} · task <a href="/task/{{ r.task_id }}">{{ r.task_id }}</a></span></div>
{% endfor %}
<h2>Tasks</h2>
{% for t in tasks %}
<div class="card"><a href="/task/{{ t.id }}">{{ t.title }}</a> <span class="muted">{{ t.status }}</span></div>
{% endfor %}
{% endblock %}
```

`question.html`:

```html
{% extends "base.html" %}
{% block body %}
{% if error %}<p class="error">{{ error }}</p>{% endif %}
<p class="muted">{{ q.kind }} · run <a href="/run/{{ run.id }}">{{ run.id }}</a>{% if task %} · {{ task.title }}{% endif %}</p>
{% for m in context %}<pre class="muted">{{ m.text[:600] }}</pre>{% endfor %}
{% if q.status != 'pending' %}
  <p>Answered by {{ q.answered_by }} via {{ q.answered_via }}.</p>
{% else %}
<form method="post">
  {% if q.kind in ('permission', 'approval') %}
    <h3>{{ q.body.title or q.body.tool }}</h3>
    <pre>{{ q.body.input | tojson(indent=2) }}</pre>
    <input type="text" name="message" placeholder="Reason (optional)">
    <button name="decision" value="allow">Allow</button>
    <button name="decision" value="deny">Deny</button>
  {% elif q.kind == 'failure' %}
    <h3>Run failed: {{ q.body.error_kind }}</h3>
    <pre>{{ q.body.detail }}</pre>
    {% for a in q.body.actions %}<button name="action" value="{{ a }}">{{ a }}</button>{% endfor %}
  {% else %}
    {% for item in q.body.questions %}{% set i = loop.index0 %}
      <h3>{{ item.question }}</h3>
      {% for opt in item.options %}
        <label><input type="radio" name="q{{ i }}" value="{{ opt.label }}"> {{ opt.label }}
          <span class="muted">{{ opt.description }}</span></label><br>
      {% endfor %}
      <input type="text" name="q{{ i }}_other" placeholder="Other answer">
    {% endfor %}
    <input type="submit" value="Answer">
  {% endif %}
</form>
{% endif %}
{% endblock %}
```

`run.html`:

```html
{% extends "base.html" %}
{% block body %}
<h2>{{ task.title }}</h2>
<p class="muted">{{ run.runtime }} · {{ run.status }} · {{ run.branch }} · {{ run.account }}</p>
{% if pending %}<p><a href="/q/{{ pending.id }}">Pending {{ pending.kind }} question</a></p>{% endif %}
{% for e in events %}
  <div class="card"><div class="muted">{{ e.at }} · {{ e.kind }}</div>
  {% if e.text %}<pre>{{ e.text[:2000] }}</pre>{% endif %}</div>
{% endfor %}
<form method="post" action="/run/{{ run.id }}/send">
  <textarea name="text" rows="3" placeholder="Follow-up or steering"></textarea>
  <button name="mode" value="queue">Send</button>
  <button name="mode" value="interrupt">Interrupt and send</button>
</form>
<form method="post" action="/run/{{ run.id }}/stop"><button>Stop run</button></form>
{% endblock %}
```

`task.html`:

```html
{% extends "base.html" %}
{% block body %}
<h2>{{ task.title }}</h2>
<p class="muted">{{ task.status }} · {{ task.repo }} · {{ task.branch or 'no branch yet' }}</p>
<pre>{{ task.body }}</pre>
<h3>Runs</h3>
{% for r in runs %}<div class="card"><a href="/run/{{ r.id }}">{{ r.id }}</a> <span class="muted">{{ r.status }}</span></div>{% endfor %}
<h3>Timeline</h3>
{% for e in events %}<div class="muted">{{ e.at }} · {{ e.kind }}</div>{% endfor %}
{% endblock %}
```

`new_task.html`:

```html
{% extends "base.html" %}
{% block body %}
<h2>New task</h2>
<form method="post">
  <input type="text" name="title" placeholder="Title" required>
  <select name="repo">{% for r in repos %}<option>{{ r.alias }}</option>{% endfor %}</select>
  <textarea name="body" rows="6" placeholder="What should the agent do?"></textarea>
  <label><input type="checkbox" name="start" checked> Start now</label><br>
  <input type="submit" value="Create">
</form>
{% endblock %}
```

- [ ] **Step 6: Run tests** — `uv run pytest tests/test_pages.py -v` → PASS

- [ ] **Step 7: Commit** — `git add switchboard && git commit -m "feat(switchboard): phone web pages for inbox, questions, runs and tasks"`

---

### Task 12: App wiring and CLI

**Files:**
- Create: `src/switchboard/app.py`, `src/switchboard/cli.py`
- Test: `tests/test_cli.py`

**Interfaces:**
- Produces `build(config: Config, runtimes: dict[str, Any] | None = None) -> tuple[FastAPI, RunManager]`; lifespan runs `manager.recover()` then a ticker every `TICK_SECONDS = 10` calling `pump_queue()` and `check_stalls()`.
- Produces CLI `main(argv: list[str] | None = None) -> int` with subcommands `serve --config DIR` and `task add --config DIR --repo R --title T [--body B] [--queue]` (prints the task id).

- [ ] **Step 1: Write the failing test** `tests/test_cli.py`

```python
import yaml
from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.cli import main
from switchboard.config import load_config
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo


def write_config(tmp_path):
    d = tmp_path / "cfg"
    d.mkdir()
    (d / "switchboard.yaml").write_text(yaml.safe_dump({
        "db_path": str(tmp_path / "sb.db"), "worktree_root": str(tmp_path / "wt"),
        "tailscale_login": "me@example.com"}))
    (d / "accounts.yaml").write_text(yaml.safe_dump({"accounts": [
        {"alias": "claude-a", "provider": "claude", "config_dir": str(tmp_path)}]}))
    (d / "repos.yaml").write_text(yaml.safe_dump({"repos": [
        {"alias": "app", "path": str(tmp_path / "repo")}]}))
    make_repo(tmp_path / "repo")
    return d


def test_task_add_then_daemon_starts_it(tmp_path, capsys):
    cfg_dir = write_config(tmp_path)
    assert main(["task", "add", "--config", str(cfg_dir), "--repo", "app",
                 "--title", "From CLI", "--queue"]) == 0
    task_id = capsys.readouterr().out.strip()
    fake = FakeRuntime()
    app, manager = build(load_config(cfg_dir), runtimes={"claude": fake})
    fake.callbacks = manager
    with TestClient(app):            # lifespan: recover + first tick
        pass
    core = Core(connect(tmp_path / "sb.db"))
    assert core.get_task(task_id).status == "active"
    assert fake.started[0][1].startswith("# Task: From CLI")
```

- [ ] **Step 2: Run to verify it fails** — FAIL (`ModuleNotFoundError: switchboard.app`)

- [ ] **Step 3: Implement `app.py`**

```python
import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI

from switchboard.config import Config
from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.web.api import api_router
from switchboard.web.pages import pages_router

TICK_SECONDS = 10


def build(
    config: Config, runtimes: dict[str, Any] | None = None
) -> tuple[FastAPI, RunManager]:
    config.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    core = Core(connect(config.settings.db_path))
    capacity.sync_accounts(core, config.accounts)
    if runtimes is None:
        from switchboard.runtimes.claude import ClaudeRuntime

        runtimes = {"claude": ClaudeRuntime()}
    manager = RunManager(core, config, runtimes)
    for runtime in runtimes.values():
        runtime.callbacks = manager

    async def tick_forever() -> None:
        while True:
            await asyncio.sleep(TICK_SECONDS)
            await manager.pump_queue()
            await manager.check_stalls()

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await manager.recover()
        await manager.pump_queue()
        ticker = asyncio.create_task(tick_forever())
        yield
        ticker.cancel()

    app = FastAPI(title="Switchboard", lifespan=lifespan)
    app.include_router(api_router(manager), prefix="/api")
    app.include_router(pages_router(manager))
    return app, manager
```

- [ ] **Step 4: Implement `cli.py`**

```python
import argparse
import sys
from pathlib import Path

from switchboard.config import load_config
from switchboard.core.service import Core
from switchboard.core.store import connect


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="switchboard")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--config", type=Path, required=True)
    task = sub.add_parser("task").add_subparsers(dest="task_command", required=True)
    add = task.add_parser("add")
    add.add_argument("--config", type=Path, required=True)
    add.add_argument("--repo", required=True)
    add.add_argument("--title", required=True)
    add.add_argument("--body", default="")
    add.add_argument("--queue", action="store_true")
    args = parser.parse_args(argv)
    config = load_config(args.config)

    if args.command == "serve":
        import uvicorn

        from switchboard.app import build

        app, _ = build(config)
        uvicorn.run(app, host=config.settings.bind_host, port=config.settings.bind_port)
        return 0

    try:
        config.repo(args.repo)
    except KeyError:
        print(f"unknown repo: {args.repo}", file=sys.stderr)
        return 2
    config.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    core = Core(connect(config.settings.db_path))
    task_row = core.create_task(args.title, args.repo, body=args.body, queued=args.queue)
    print(task_row.id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 5: Run the full suite and lint**

Run: `uv run pytest -v && uv run ruff check .`
Expected: all tests PASS (live tests deselected), no lint errors.

- [ ] **Step 6: Manual end-to-end check on this Mac**

```bash
cd switchboard
cp -r config.example /tmp/sb-config    # edit paths: db, worktree_root, repo path, account config_dir
uv run switchboard serve --config /tmp/sb-config &
curl -s -H 'Tailscale-User-Login: <your login>' localhost:8700/api/inbox
```

Open `http://localhost:8700/new` through a browser extension or `tailscale serve` that sets the header, create a small task in a scratch repo ("add a README line, ask me which wording first"), answer the question on `/q/<id>`, and confirm the run reaches `idle` and the commit exists on `sb/<task_id>`.

- [ ] **Step 7: Commit** — `git add switchboard && git commit -m "feat(switchboard): app wiring, ticker and CLI"`

---

## Self-review notes

- Spec coverage (M1 rows): scaffold (T1), store/service/capacity/worktrees (T2–T6), FakeRuntime + manager (T7), restart recovery (T8), Claude adapter + auto-allow (T9), JSON API (T10), pages (T11), CLI + wiring (T12). Telegram, orchestrator, Codex, Linear, recipe and PRs are M2–M4 and intentionally absent; `RunManager.listeners` is the M2 hook for Telegram.
- Question kinds `approval` and `routine` exist in the schema and answer forms but have no producer until M3/M4.
- Types used across tasks: `RunSpec` fields (`run_id, cwd, config_dir, model, session_id, auto_allow_commands`) are identical in T7, T9 and tests; `RunManager.answer(question_id, answer, *, by, via)` is the only answer entry point for API, pages and tests.
