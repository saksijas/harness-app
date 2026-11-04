"""Migration 32 (048 Task 1): the agent registry tables (spec
2026-11-03-048-050 §3.2), additive, no backfill.

Failure modes, written before the code (AGENTS.md):
1. a fresh database does not reach 32, or misses `agent_sessions` or
   `agent_transcript`;
2. an older database loses a table or a row on the way;
3. a status other than running, done, failed, or a transcript kind other
   than the run transcript's five, is stored; one seq is stored twice.
"""

import sqlite3

import pytest

from switchboard.core import migrations
from switchboard.core.migrations import LATEST_VERSION, migrate, schema_version
from switchboard.core.store import SCHEMA

NEW = {"agent_sessions", "agent_transcript"}


def at(tmp_path, version: int) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "s.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= version])
    return conn


def tables(conn) -> set[str]:
    return {r["name"] for r in conn.execute("SELECT name FROM sqlite_master")}


def session(conn, sid: str = "ag_1", status: str = "running") -> None:
    conn.execute(
        "INSERT INTO agent_sessions (id, kind, label, status, started_at)"
        " VALUES (?, 'orchestrator', 'Orchestrator chat', ?, 'n')",
        (sid, status),
    )


def line(conn, seq: int, kind: str = "assistant") -> None:
    conn.execute(
        "INSERT INTO agent_transcript (agent_id, seq, at, kind, body, body_bytes)"
        " VALUES ('ag_1', ?, 'n', ?, 'hi', 2)",
        (seq, kind),
    )


def test_latest_version_has_32():
    assert LATEST_VERSION >= 32
    assert 32 in [v for v, _ in migrations.MIGRATIONS]


def test_upgrade_keeps_everything_and_adds_the_tables(tmp_path):
    conn = at(tmp_path, 30)
    assert not NEW & tables(conn)
    conn.execute(
        "INSERT INTO tasks (id, title, body, repo, status, phase,"
        " default_runtime, created_at) VALUES"
        " ('t1', 'keep', '', 'app', 'active', 'brainstorm', 'claude', 'n')"
    )
    before = [tuple(r) for r in conn.execute("SELECT * FROM tasks")]
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= 32])
    assert schema_version(conn) == 32
    assert tables(conn) >= NEW
    assert {"agent_sessions_started", "agent_sessions_parent"} <= tables(conn)
    assert [tuple(r) for r in conn.execute("SELECT * FROM tasks")] == before


def test_checks_hold(tmp_path):
    conn = at(tmp_path, 32)
    session(conn)
    row = conn.execute("SELECT * FROM agent_sessions").fetchone()
    assert (row["short"], row["last_line"], row["ended_at"]) == (0, "", None)
    with pytest.raises(sqlite3.IntegrityError):
        session(conn, "ag_2", status="stopped")
    line(conn, 1)
    with pytest.raises(sqlite3.IntegrityError):  # one row per seq
        line(conn, 1)
    with pytest.raises(sqlite3.IntegrityError):
        line(conn, 2, kind="thinking")
