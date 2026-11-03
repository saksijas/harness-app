"""Migration 34 (028 Task 2): `base_checks` and `check_classes` (spec
2026-11-03-028 §7), additive, no backfill. 33 is 049's (open PRs).

Failure modes, written before the code (AGENTS.md):
1. a fresh database does not reach 34, or misses one of the two tables;
2. a 32 database loses a row on the way;
3. a class other than the five, or a base status other than ran / broken,
   is stored; one (repo, base, command) or (helper, seq) is stored twice.
"""

import sqlite3

import pytest

from switchboard.core import migrations
from switchboard.core.migrations import LATEST_VERSION, migrate, schema_version
from switchboard.core.store import SCHEMA

NEW = {"base_checks", "check_classes"}


def at(tmp_path, version: int) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "s.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= version])
    return conn


def tables(conn) -> set[str]:
    return {r["name"] for r in conn.execute("SELECT name FROM sqlite_master")}


def columns(conn, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def helper(conn) -> None:
    conn.execute(
        "INSERT INTO tasks (id, title, body, repo, status, phase,"
        " default_runtime, created_at) VALUES"
        " ('t1', 'keep', '', 'app', 'active', 'brainstorm', 'claude', 'n')"
    )
    conn.execute(
        "INSERT INTO helper_requests (id, parent_task_id, parent_run_id, kind,"
        " brief, state, created_at, updated_at)"
        " VALUES ('h1', 't1', 'r1', 'test', 'b', 'running', 'n', 'n')"
    )


def klass(conn, seq: int, cls: str) -> None:
    conn.execute(
        "INSERT INTO check_classes (helper_id, seq, name, head_sha, class,"
        " head_exit, head_timed_out, created_at)"
        " VALUES ('h1', ?, 'unit', 'abc', ?, 1, 0, 'n')",
        (seq, cls),
    )


def base(conn, status: str = "ran") -> None:
    conn.execute(
        "INSERT INTO base_checks (repo, base_sha, cmd_digest, name, status,"
        " exit_code, timed_out, at) VALUES ('app', 'b', 'd', 'unit', ?, 1, 0, 'n')",
        (status,),
    )


def test_latest_version_has_34():
    assert LATEST_VERSION >= 34
    assert 34 in [v for v, _ in migrations.MIGRATIONS]


def test_upgrade_adds_the_tables_and_keeps_rows(tmp_path):
    conn = at(tmp_path, 32)
    assert not NEW & tables(conn)
    helper(conn)
    migrate(conn)
    assert schema_version(conn) == LATEST_VERSION
    assert tables(conn) >= NEW
    assert conn.execute("SELECT COUNT(*) FROM helper_requests").fetchone()[0] == 1
    assert {
        "repo", "base_sha", "cmd_digest", "name", "status", "exit_code",
        "timed_out", "env_cause", "failing_ids_json", "output_sha256",
        "duration_ms", "at",
    } <= columns(conn, "base_checks")  # fmt: skip
    assert {
        "helper_id", "seq", "name", "head_sha", "base_sha", "class",
        "head_exit", "head_timed_out", "base_exit", "confirm_exit",
        "new_ids_json", "shared_ids_json", "created_at",
    } <= columns(conn, "check_classes")  # fmt: skip


def test_fresh_database_reaches_latest(tmp_path):
    conn = at(tmp_path, LATEST_VERSION)
    assert tables(conn) >= NEW


@pytest.mark.parametrize(
    "cls", ["regression", "inherited", "flaky", "broken", "unclassified"]
)
def test_the_five_classes_store(tmp_path, cls):
    conn = at(tmp_path, LATEST_VERSION)
    helper(conn)
    klass(conn, 1, cls)


def test_bad_class_and_status_and_duplicates_refused(tmp_path):
    conn = at(tmp_path, LATEST_VERSION)
    helper(conn)
    with pytest.raises(sqlite3.IntegrityError):
        klass(conn, 1, "mystery")
    klass(conn, 1, "inherited")
    with pytest.raises(sqlite3.IntegrityError):
        klass(conn, 1, "regression")
    with pytest.raises(sqlite3.IntegrityError):
        base(conn, "skipped")
    base(conn)
    with pytest.raises(sqlite3.IntegrityError):
        base(conn)
