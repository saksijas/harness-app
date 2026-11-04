"""Migration 36 (052 Task 2): `crew_sessions`, additive.

Ways it can fail: a fresh database misses the table; a 35 database loses
rows on the way; a session row for a run that does not exist is stored."""

import sqlite3

import pytest

from switchboard.core import migrations
from switchboard.core.migrations import LATEST_VERSION, migrate, schema_version
from switchboard.core.store import SCHEMA


def at(tmp_path, version: int) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "s.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= version])
    return conn


def test_latest_has_36():
    assert 36 in [v for v, _ in migrations.MIGRATIONS]
    assert LATEST_VERSION >= 36


def test_upgrade_from_35_keeps_rows_and_adds_the_table(tmp_path):
    conn = at(tmp_path, 35)
    gate = conn.execute("SELECT COUNT(*) FROM gate_checks").fetchone()[0]
    migrate(conn)
    assert schema_version(conn) == LATEST_VERSION
    assert conn.execute("SELECT COUNT(*) FROM gate_checks").fetchone()[0] == gate
    cols = [r[1] for r in conn.execute("PRAGMA table_info(crew_sessions)")]
    assert cols == ["run_id", "session_id", "role", "account", "joined_at",
                    "stop_code", "stop_note", "stopped_at"]  # fmt: skip


def test_a_session_needs_its_run(tmp_path):
    conn = at(tmp_path, LATEST_VERSION)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO crew_sessions (run_id, session_id, role, account,"
            " joined_at) VALUES ('r_none', 'builder-1', 'builder', 'a', 'n')"
        )
