"""Migration 28 (workspace Task 1): `run_transcript`, the per-run transcript
(spec 2026-10-28-workspace-ui §2.1), additive.

Failure modes:
1. a fresh database does not reach 28, or has no `run_transcript`;
2. a 27 database (main's, with the Pair tables already dropped) is not
   upgradable, or loses a table, an index or a row on the way;
3. the table's columns, its primary key (run_id, seq) or its `kind` CHECK
   differ from the plan's: a second row with one (run_id, seq) or a kind
   outside the set is stored;
4. the tool index is missing (a result's lookup of its call scans the run).
"""

import sqlite3

import pytest

from switchboard.core import migrations
from switchboard.core.migrations import LATEST_VERSION, migrate, schema_version
from switchboard.core.store import SCHEMA

COLUMNS = [
    "run_id", "seq", "at", "kind", "source", "tool", "tool_id", "is_error",
    "body", "body_bytes",
]  # fmt: skip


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


def indexes(conn) -> dict[str, str]:
    rows = conn.execute(
        "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index'"
        " AND name NOT LIKE 'sqlite_autoindex%'"
    )
    return {r["name"]: r["tbl_name"] for r in rows}


def dump(conn, table: str) -> list[tuple]:
    return [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def seed(conn) -> None:
    conn.execute(
        "INSERT INTO tasks (id, title, body, repo, status, phase,"
        " default_runtime, created_at) VALUES"
        " ('t1', 'keep', '', 'app', 'active', 'brainstorm', 'claude', 'n')"
    )
    conn.execute(
        "INSERT INTO runs (id, task_id, runtime, role, status,"
        " last_activity_at, created_at) VALUES"
        " ('r1', 't1', 'claude', 'build', 'running', 'n', 'n')"
    )


def row(seq: int = 1, kind: str = "assistant") -> tuple:
    return ("r1", seq, "n", kind, None, None, None, None, "hi", 2)


INSERT = (
    "INSERT INTO run_transcript (run_id, seq, at, kind, source, tool, tool_id,"
    " is_error, body, body_bytes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def test_latest_version_is_28():
    # stacked PRs Task 1: 28 stays; migration 29 (compose_prs) follows it
    assert LATEST_VERSION >= 28
    assert 28 in [v for v, _ in migrations.MIGRATIONS]


def test_a_fresh_database_reaches_28_with_the_table(tmp_path):
    conn = sqlite3.connect(tmp_path / "fresh.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    assert migrate(conn) == LATEST_VERSION
    assert "run_transcript" in tables(conn)
    cols = conn.execute("PRAGMA table_info(run_transcript)").fetchall()
    assert [c["name"] for c in cols] == COLUMNS
    assert [c["name"] for c in cols if c["pk"]] == ["run_id", "seq"]
    assert indexes(conn)["run_transcript_tool"] == "run_transcript"


def test_a_27_database_upgrades_and_keeps_everything(tmp_path):
    conn = db_at_version(tmp_path, 27)
    assert "run_transcript" not in tables(conn)
    seed(conn)
    before_tables = tables(conn)
    before_indexes = indexes(conn)
    before_rows = {t: dump(conn, t) for t in before_tables}

    assert migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= 28]) == 28
    assert schema_version(conn) == 28
    assert tables(conn) == before_tables | {"run_transcript"}
    assert indexes(conn) == {**before_indexes, "run_transcript_tool": "run_transcript"}
    assert {t: dump(conn, t) for t in before_tables} == before_rows
    conn.execute(INSERT, row())
    assert dump(conn, "run_transcript") == [row()]


def test_the_key_and_the_kind_check_hold(tmp_path):
    conn = db_at_version(tmp_path, 28)
    seed(conn)
    conn.execute(INSERT, row(1))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(INSERT, row(1))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(INSERT, row(2, "thought"))
    for seq, kind in enumerate(
        ("user", "assistant", "tool_use", "tool_result", "system"), start=2
    ):
        conn.execute(INSERT, row(seq, kind))
