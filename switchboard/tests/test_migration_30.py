"""Migration 30 (047 Task 1): the jam tables (spec 2026-11-03-jam-design §3,
plan decision D2), additive, no backfill.

Failure modes, written before the code (AGENTS.md):
1. a fresh database does not reach 30, or misses one of `jams`,
   `jam_messages`, `jam_outputs`, `jam_distils`;
2. a 29 database is not upgradable, or loses a table or a row on the way;
3. two jams share one task, or an output version is stored twice;
4. a second open (`requested`) distil is stored for one jam, so two drafts
   would be written from one click;
5. a kind other than spec, note, roadmap, or a status other than draft,
   published, sent, is stored.
"""

import sqlite3

import pytest

from switchboard.core import migrations
from switchboard.core.migrations import LATEST_VERSION, migrate, schema_version
from switchboard.core.store import SCHEMA

JAM_TABLES = {"jams", "jam_messages", "jam_outputs", "jam_distils"}


def db_at_version(tmp_path, version: int) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "s.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= version])
    assert schema_version(conn) == version
    return conn


def tables(conn) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    return {r["name"] for r in rows}


def dump(conn, table: str) -> list[tuple]:
    return [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def seed(conn) -> None:
    conn.execute(
        "INSERT INTO tasks (id, title, body, repo, status, phase,"
        " default_runtime, created_at) VALUES"
        " ('t1', 'keep', '', 'app', 'active', 'brainstorm', 'claude', 'n')"
    )


def jam(conn, jam_id: str = "j1", task: str = "t1") -> None:
    conn.execute(
        "INSERT INTO jams (jam_id, task_id, repo, title, base_sha, created_at,"
        " last_active_at) VALUES (?, ?, 'app', 'Idea', ?, 'n', 'n')",
        (jam_id, task, "a" * 40),
    )


def output(conn, version: int = 1, kind: str = "spec", status: str = "draft") -> None:
    conn.execute(
        "INSERT INTO jam_outputs (output_id, jam_id, kind, version, title, slug,"
        " markdown, status, created_at) VALUES ('o1', 'j1', ?, ?, 'T', 'tee',"
        " '# T', ?, 'n')",
        (kind, version, status),
    )


def distil(conn, distil_id: str, state: str = "requested") -> None:
    conn.execute(
        "INSERT INTO jam_distils (id, jam_id, kind, state, attempts, created_at)"
        " VALUES (?, 'j1', 'spec', ?, 0, 'n')",
        (distil_id, state),
    )


def test_latest_version_is_30():
    assert LATEST_VERSION >= 30
    assert 30 in [v for v, _ in migrations.MIGRATIONS]


def test_a_fresh_database_reaches_30_with_the_tables(tmp_path):
    conn = db_at_version(tmp_path, 30)
    assert tables(conn) >= JAM_TABLES


def test_a_29_database_upgrades_and_keeps_everything(tmp_path):
    conn = db_at_version(tmp_path, 29)
    assert not JAM_TABLES & tables(conn)
    seed(conn)
    before = {t: dump(conn, t) for t in tables(conn)}
    assert migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= 30]) == 30
    assert tables(conn) == set(before) | JAM_TABLES
    assert {t: dump(conn, t) for t in before} == before
    for t in JAM_TABLES:
        assert dump(conn, t) == []


def test_keys_and_checks_hold(tmp_path):
    conn = db_at_version(tmp_path, 30)
    seed(conn)
    jam(conn)
    with pytest.raises(sqlite3.IntegrityError):  # one jam per task
        jam(conn, "j2", "t1")
    output(conn, 1)
    output(conn, 2)
    with pytest.raises(sqlite3.IntegrityError):  # one row per version
        output(conn, 2)
    with pytest.raises(sqlite3.IntegrityError):
        output(conn, 3, kind="brief")
    with pytest.raises(sqlite3.IntegrityError):
        output(conn, 4, status="merged")
    distil(conn, "d1")
    with pytest.raises(sqlite3.IntegrityError):  # one open distil per jam
        distil(conn, "d2")
    distil(conn, "d3", state="done")
    distil(conn, "d4", state="failed")
