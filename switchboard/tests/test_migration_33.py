"""Migration 33 (049 Task 1): `mcp_installs` (spec 2026-11-03-049 §4),
additive, no backfill. The plan said 30; 30 to 32 were taken on main.

Failure modes, written before the code (AGENTS.md):
1. a fresh database does not reach 33 or misses `mcp_installs`;
2. a 32 database loses a row on the way;
3. a state or action outside the spec's is stored;
4. two open rows of one (scope, name) are stored.
"""

import sqlite3

import pytest

from switchboard.core import migrations
from switchboard.core.migrations import LATEST_VERSION, migrate, schema_version
from switchboard.core.store import SCHEMA


def at(tmp_path, version: int) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "s.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= version])
    return conn


def row(conn, rid: str, state: str = "ready", action: str = "install") -> None:
    conn.execute(
        "INSERT INTO mcp_installs (id, scope, name, action, definition_json,"
        " state, message_id, created_at) VALUES (?, '@orchestrator', 'sentry',"
        " ?, '{}', ?, 'm1', 'n')",
        (rid, action, state),
    )


def test_latest_version_has_33():
    assert LATEST_VERSION >= 33
    assert 33 in [v for v, _ in migrations.MIGRATIONS]


def test_upgrade_keeps_rows(tmp_path):
    conn = at(tmp_path, 32)
    conn.execute(
        "INSERT INTO tasks (id, title, body, repo, status, phase,"
        " default_runtime, created_at) VALUES"
        " ('t1', 'keep', '', 'app', 'active', 'brainstorm', 'claude', 'n')"
    )
    before = [tuple(r) for r in conn.execute("SELECT * FROM tasks")]
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= 33])
    assert schema_version(conn) == 33
    assert [tuple(r) for r in conn.execute("SELECT * FROM tasks")] == before
    row(conn, "mi_1")


def test_checks_and_open_index(tmp_path):
    conn = at(tmp_path, 33)
    row(conn, "mi_1", "ready")
    with pytest.raises(sqlite3.IntegrityError):
        row(conn, "mi_2", "failed")
    row(conn, "mi_3", "active")
    row(conn, "mi_4", "superseded")
    with pytest.raises(sqlite3.IntegrityError):
        row(conn, "mi_5", "bogus")
    with pytest.raises(sqlite3.IntegrityError):
        row(conn, "mi_6", "denied", action="upgrade")
