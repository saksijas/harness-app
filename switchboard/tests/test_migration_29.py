"""Migration 29 (stacked PRs Task 1): `compose_prs`, a composed task's PRs in
stack order (spec 2026-10-29-stacked-prs), additive, no backfill.

Failure modes:
1. a fresh database does not reach 29, or has no `compose_prs`;
2. a 28 database is not upgradable, or loses a table, an index or a row on
   the way (a composed task's `pr_url`/`pr_number` included);
3. the columns or the primary key (task_id, position) differ from the plan:
   two rows at one position, or two rows with one head, are stored;
4. a position below 1 is stored;
5. the migration backfills rows (a legacy task's one PR is read by
   `records.pr_stack`, never copied).
"""

import sqlite3

import pytest

from switchboard.core import migrations
from switchboard.core.migrations import LATEST_VERSION, migrate, schema_version
from switchboard.core.store import SCHEMA

COLUMNS = [
    "task_id", "position", "head", "base", "number", "url", "head_sha", "draft",
    "created_at", "retargeted_at",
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


def dump(conn, table: str) -> list[tuple]:
    return [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def seed(conn) -> None:
    conn.execute(
        "INSERT INTO tasks (id, title, body, repo, status, phase,"
        " default_runtime, created_at) VALUES"
        " ('t1', 'keep', '', 'app', 'active', 'brainstorm', 'claude', 'n')"
    )
    conn.execute(
        "INSERT INTO composed_tasks (task_id, goal, branch, pr_url, pr_number,"
        " updated_at) VALUES ('t1', 'g', 'sb/t1',"
        " 'https://github.com/o/r/pull/7', 7, 'n')"
    )


INSERT = (
    "INSERT INTO compose_prs (task_id, position, head, base, number, url,"
    " head_sha, draft, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'n')"
)


def row(position: int, head: str, base: str = "main") -> tuple:
    return ("t1", position, head, base, position, f"u{position}", "a" * 40)


def test_latest_version_is_29():
    assert LATEST_VERSION >= 29
    assert 29 in [v for v, _ in migrations.MIGRATIONS]


def test_a_fresh_database_reaches_29_with_the_table(tmp_path):
    conn = db_at_version(tmp_path, 29)
    cols = conn.execute("PRAGMA table_info(compose_prs)").fetchall()
    assert [c["name"] for c in cols] == COLUMNS
    assert [c["name"] for c in sorted(cols, key=lambda c: c["pk"]) if c["pk"]] == [
        "task_id",
        "position",
    ]


def test_a_28_database_upgrades_and_keeps_everything_without_backfill(tmp_path):
    conn = db_at_version(tmp_path, 28)
    assert "compose_prs" not in tables(conn)
    seed(conn)
    before = {t: dump(conn, t) for t in tables(conn)}
    assert migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= 29]) == 29
    assert tables(conn) == set(before) | {"compose_prs"}
    assert {t: dump(conn, t) for t in before} == before
    assert dump(conn, "compose_prs") == []  # no backfill


def test_the_keys_and_the_position_check_hold(tmp_path):
    conn = db_at_version(tmp_path, 29)
    seed(conn)
    conn.execute(INSERT, row(1, "sb/t1"))
    conn.execute(INSERT, row(2, "sb/t1-api", "sb/t1"))
    with pytest.raises(sqlite3.IntegrityError):  # one row per position
        conn.execute(INSERT, row(2, "sb/t1-ui", "sb/t1"))
    with pytest.raises(sqlite3.IntegrityError):  # one row per head
        conn.execute(INSERT, row(3, "sb/t1-api", "sb/t1"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(INSERT, row(0, "sb/t1-zero"))
