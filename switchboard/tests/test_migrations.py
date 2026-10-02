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
    broken = [(1, ("CREATE TABLE b (x INTEGER)", "ALTER TABLE b ADD COLUMN x TEXT"))]
    with pytest.raises(sqlite3.OperationalError):
        migrate(conn, broken)  # duplicate column: second statement fails
    assert schema_version(conn) == 0
    assert not conn.in_transaction
    tables = {
        r["name"]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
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
