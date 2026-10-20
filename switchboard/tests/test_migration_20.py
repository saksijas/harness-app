"""Migration 20 (Pair Task 1): additive, with its guards.

Failure modes: the migration is not additive (a 19 database loses rows or is
not upgradable), an index or CHECK is missing (two open interrupts for one
task; a bad sender), a workflow cannot hold a second pair_state.
"""

import sqlite3
from pathlib import Path

import pytest

from switchboard.core import migrations
from switchboard.core.migrations import migrate, schema_version
from switchboard.core.store import SCHEMA


def db_at_version(tmp_path: Path, version: int) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "s.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= version])
    assert schema_version(conn) == version
    return conn


def tables(conn: sqlite3.Connection) -> set[str]:
    return {
        r["name"]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def insert_item(conn, *, task="t1", decision="interrupt", key="k1", closed=None):
    conn.execute(
        "INSERT INTO attention_items(id, task_id, event_kind, key, decision,"
        " blocking, seeded, silent, closed_at, created_at)"
        " VALUES (?,?,?,?,?,0,0,0,?,'n')",
        (f"a-{key}", task, "x", key, decision, closed),
    )


def test_migration_20_from_19_adds_pair_and_attention_tables(tmp_path):
    conn = db_at_version(tmp_path, 19)
    conn.execute(
        "INSERT INTO tasks (id,title,body,repo,status,phase,default_runtime,"
        "created_at) VALUES ('t1','keep','','app','draft','brainstorm','claude','n')"
    )
    assert "acknowledged_at" not in columns(conn, "tasks")
    # up to 20 only: 21 is attachments
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= 20])
    assert schema_version(conn) == 20
    assert {"pair_state", "pair_messages", "attention_items", "blocker_keys"} <= tables(
        conn
    )
    assert "acknowledged_at" in columns(conn, "tasks")
    assert conn.execute("SELECT title FROM tasks").fetchone()["title"] == "keep"
    assert {"approved_round", "pushback_round", "done_failures", "pr_url"} <= columns(
        conn, "pair_state"
    )


def test_one_open_interrupt_per_task(tmp_path):
    conn = db_at_version(tmp_path, 20)
    insert_item(conn, task="t1", decision="interrupt")
    with pytest.raises(sqlite3.IntegrityError):
        insert_item(conn, task="t1", decision="interrupt", key="k2")
    insert_item(conn, task="t1", decision="unread", key="k3")  # not an interrupt
    insert_item(conn, task="t2", decision="interrupt", key="k4")  # another task
    conn.execute("UPDATE attention_items SET closed_at='n' WHERE key='k1'")
    insert_item(conn, task="t1", decision="interrupt", key="k5")  # k1 is closed
    with pytest.raises(sqlite3.IntegrityError):  # key is unique
        insert_item(conn, task="t9", decision="drop", key="k3")
    insert_item(conn, task=None, decision="interrupt", key="n1")  # no task: free
    insert_item(conn, task=None, decision="interrupt", key="n2")


def test_pair_messages_checks_and_seq_unique(tmp_path):
    conn = db_at_version(tmp_path, 20)

    def msg(seq, sender="author", recipient="reviewer", kind="message", verdict=None):
        conn.execute(
            "INSERT INTO pair_messages(id, workflow_id, seq, phase, round, sender,"
            " recipient, kind, verdict, text, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,'n')",
            (
                f"m{seq}{sender}{kind}",
                "w1",
                seq,
                "plan",
                1,
                sender,
                recipient,
                kind,
                verdict,
                "hi",
            ),
        )

    msg(1)
    with pytest.raises(sqlite3.IntegrityError):
        msg(1)  # (workflow_id, seq) unique
    with pytest.raises(sqlite3.IntegrityError):
        msg(2, sender="robot")
    with pytest.raises(sqlite3.IntegrityError):
        msg(3, verdict="maybe")
    msg(4, kind="verdict", verdict="approve")


# final review M1: the Decisions read (`decisions_api._SQL`) searches a
# partial index of its two event kinds, never the whole `events` table.
# Ways it can fail: no index fits the query (a SCAN of every event plus a
# temp B-tree for the ORDER BY, growing with every `run.tool`); the index is
# made at startup instead of in migration 20, so a 19 database upgraded to
# 20 lacks it; the query's WHERE does not imply the index's, so SQLite never
# picks it; the tie-break query (`e.at <= ?`) still scans.
def test_decisions_read_uses_its_partial_index(tmp_path):
    from switchboard.web import decisions_api

    conn = db_at_version(tmp_path, 19)
    # a released 19 database upgraded: the index comes with 20 (21 is attachments)
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= 20])
    assert schema_version(conn) == 20
    names = {
        r["name"]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
    }
    assert "events_decisions" in names
    tie = decisions_api._SQL.replace("e.at < ?", "e.at <= ?")
    for sql, args in ((decisions_api._SQL, (None, None, 50)), (tie, ("n", "n", 50))):
        details = [
            r["detail"] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, args)
        ]
        on_events = [d for d in details if d.split()[1:2] == ["e"]]
        assert on_events, details
        assert all("USING INDEX events_decisions" in d for d in on_events), details
        assert not any("TEMP B-TREE" in d for d in details), details
