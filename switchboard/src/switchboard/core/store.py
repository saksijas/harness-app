import contextlib
import secrets  # M4L wave-1 fixes (I4)
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path

from switchboard.core.migrations import migrate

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
CREATE INDEX IF NOT EXISTS messages_external ON messages(channel, external_id);
CREATE TABLE IF NOT EXISTS kv (
  key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY, email TEXT NOT NULL,
  created_at TEXT NOT NULL, expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS push_subscriptions (
  id TEXT PRIMARY KEY, endpoint TEXT NOT NULL UNIQUE, p256dh TEXT NOT NULL,
  auth TEXT NOT NULL, created_at TEXT NOT NULL
);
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
    migrate(conn)
    conn.executescript(READ_INDEXES)  # Pair Task 21
    ensure_install_secret(conn)  # M4L wave-1 fixes (I4)
    return conn


# Pair Task 21: indexes the Feed reads by (no migration: the pair-mode plan
# has exactly one, 20; an index is additive, so it is created at connect, as
# SCHEMA's are). A task's items newest first, every item by time, and the
# `task.worktree` events by time, and the open Unread items (`unread_tasks`,
# the badge); the partial ones hold nothing else.
READ_INDEXES = """
CREATE INDEX IF NOT EXISTS attention_items_task_created
  ON attention_items(task_id, created_at);
CREATE INDEX IF NOT EXISTS attention_items_created ON attention_items(created_at);
CREATE INDEX IF NOT EXISTS attention_items_unread ON attention_items(task_id)
  WHERE decision = 'unread' AND closed_at IS NULL;
CREATE INDEX IF NOT EXISTS events_task_worktree
  ON events(at) WHERE subject_type = 'task' AND kind = 'task.worktree';
"""
# end Pair Task 21


def checkpoint_passive(conn: sqlite3.Connection) -> None:
    """Merge the WAL into the database file as far as the readers allow.
    Called right after a write that `switchboard doctor` reads from the file
    alone (it opens the database `immutable=1`, so it cannot see the WAL):
    an MCP pin, a trusted `.git/config` hash. PASSIVE never waits for a
    reader or a writer. Best effort: a failure is not the write's failure.
    Not inside a transaction."""
    with contextlib.suppress(sqlite3.Error):
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()


# M4L wave-1 fixes (I4)
INSTALL_SECRET_KEY = "install_secret"


def ensure_install_secret(conn: sqlite3.Connection) -> None:
    """One 32-byte random secret per install (kv `install_secret`, hex),
    made the first time the database is opened and never changed: the key
    for ids others must not predict (Linear comment ids). INSERT OR IGNORE,
    so a second process opening the database keeps the first one's."""
    conn.execute(
        "INSERT OR IGNORE INTO kv (key, value, updated_at) VALUES (?,?,?)",
        (INSTALL_SECRET_KEY, secrets.token_hex(32), iso(utcnow())),
    )


# end M4L wave-1 fixes (I4)
