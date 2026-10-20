"""Migration 22 (Connectors Task 3): additive, with its guards.

Failure modes: the migration is not additive (a 21 database loses rows or is
not upgradable); a status outside pending/allowed/denied/expired is stored;
the table has a column that could hold the call's input; the pending index
is missing (the start-up expiry scans every approval).
"""

import sqlite3

import pytest

from switchboard.core import migrations
from switchboard.core.migrations import migrate, schema_version
from switchboard.core.store import SCHEMA


def db_at_version(tmp_path, version: int) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "s.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= version])
    assert schema_version(conn) == version
    return conn


def insert(conn, status: str, ident: str = "ca_1") -> None:
    conn.execute(
        "INSERT INTO connector_approvals (id, tool, connector, input_sha256,"
        " status, created_at) VALUES (?, 't', 'Linear', ?, ?, 'n')",
        (ident, "0" * 64, status),
    )


def test_migration_22_from_21_adds_connector_approvals(tmp_path):
    conn = db_at_version(tmp_path, 21)
    conn.execute(
        "INSERT INTO tasks (id,title,body,repo,status,phase,default_runtime,"
        "created_at) VALUES ('t1','keep','','app','draft','brainstorm','claude','n')"
    )
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= 22])
    assert schema_version(conn) == 22
    assert conn.execute("SELECT title FROM tasks").fetchone()["title"] == "keep"
    info = conn.execute("PRAGMA table_info(connector_approvals)")
    columns = {r["name"] for r in info}
    assert columns == {
        "id", "tool", "connector", "input_sha256", "status", "created_at",
        "answered_at", "answered_by", "via",
    }  # fmt: skip
    indexes = {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
            " AND tbl_name='connector_approvals'"
        )
    }
    assert "connector_approvals_pending" in indexes


@pytest.mark.parametrize("status", ["pending", "allowed", "denied", "expired"])
def test_known_statuses(tmp_path, status):
    conn = db_at_version(tmp_path, 22)
    insert(conn, status)


@pytest.mark.parametrize("status", ["", "Allowed", "approved", "always"])
def test_other_statuses_are_refused(tmp_path, status):
    conn = db_at_version(tmp_path, 22)
    with pytest.raises(sqlite3.IntegrityError):
        insert(conn, status)
