"""Migration 37 (054 Task 4): `protocol_reviews`, additive.

Ways it can fail: a fresh database misses the table; a 36 database loses
rows on the way; one PR head is stored twice, or a state outside the five."""

import sqlite3

import pytest

from switchboard.core import migrations
from switchboard.core.migrations import LATEST_VERSION, migrate, schema_version
from switchboard.core.store import SCHEMA

ROW = ("INSERT INTO protocol_reviews(repo, number, head_sha, url, state, created_at,"
       " updated_at) VALUES ('o/r', 5, 'abc', 'u', ?, 't', 't')")  # fmt: skip


def at(tmp_path, version: int) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "s.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= version])
    return conn


def test_latest_has_37():
    assert 37 in [v for v, _ in migrations.MIGRATIONS]
    assert LATEST_VERSION >= 37


def test_upgrade_from_36_keeps_rows(tmp_path):
    conn = at(tmp_path, 36)
    checks = conn.execute("SELECT COUNT(*) FROM gate_checks").fetchone()[0]
    migrate(conn)
    assert schema_version(conn) == LATEST_VERSION
    assert conn.execute("SELECT COUNT(*) FROM gate_checks").fetchone()[0] == checks
    cols = [r[1] for r in conn.execute("PRAGMA table_info(protocol_reviews)")]
    assert cols == ["id", "repo", "number", "head_sha", "url", "state",
                    "result_json", "commented", "created_at", "updated_at"]  # fmt: skip


def test_one_row_per_head_and_known_states(tmp_path):
    conn = at(tmp_path, LATEST_VERSION)
    conn.execute(ROW, ("labelled",))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(ROW, ("done",))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(ROW.replace("'abc'", "'def'"), ("merged",))
