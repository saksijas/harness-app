"""Migration 31 (051 Task 1): chat sessions (spec 2026-11-03-051 §3).

Failure modes, written before the code (AGENTS.md):
1. a fresh database does not reach 31, or has no `chat_sessions` table, no
   `messages.chat_session_id`, or no current session;
2. a 30 database loses a row, or its chat messages are not filed under
   `cs_legacy`, or a non-chat row (`core_to_user`) is filed;
3. the brain's stored session id and account are not carried into
   `cs_legacy`, so the next message would start a new conversation (D4);
4. a database with no chat messages has no session at all, so the first
   message has nowhere to go (§9);
5. `cs_legacy` is retitled from its first message (it is named "Before
   sessions" on purpose).
"""

import sqlite3

from switchboard.core import migrations
from switchboard.core.migrations import LATEST_VERSION, migrate, schema_version
from switchboard.core.store import SCHEMA


def db_at_version(tmp_path, version: int) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "s.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= version])
    assert schema_version(conn) == version
    return conn


def to_31(conn) -> None:
    assert migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= 31]) == 31


def msg(conn, mid: str, direction: str, at: str, text: str = "hi") -> None:
    conn.execute(
        "INSERT INTO messages (id, direction, channel, text, created_at)"
        " VALUES (?, ?, 'web', ?, ?)",
        (mid, direction, text, at),
    )


def kv(conn, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, 'n')", (key, value)
    )


def kv_get(conn, key: str) -> str | None:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def test_latest_version_is_at_least_31():
    assert LATEST_VERSION >= 31
    assert 31 in [v for v, _ in migrations.MIGRATIONS]


def test_a_30_database_files_its_chat_under_cs_legacy(tmp_path):
    conn = db_at_version(tmp_path, 30)
    msg(conn, "m1", "user_to_orch", "2026-11-01T10:00:00+00:00", "first ask")
    msg(conn, "m2", "orch_to_user", "2026-11-01T10:01:00+00:00")
    msg(conn, "m3", "core_to_user", "2026-11-01T10:02:00+00:00")
    kv(conn, "orchestrator.session_id", "sid-old")
    kv(conn, "orchestrator.session_account", "claude-b")
    before = [tuple(r) for r in conn.execute("SELECT * FROM messages ORDER BY rowid")]
    to_31(conn)
    after = conn.execute(
        "SELECT id, direction, text, chat_session_id FROM messages ORDER BY rowid"
    ).fetchall()
    assert [tuple(r)[:-1] for r in after] == [(b[0], b[1], b[3]) for b in before]
    assert [r["chat_session_id"] for r in after] == ["cs_legacy", "cs_legacy", None]
    row = conn.execute("SELECT * FROM chat_sessions").fetchall()
    assert len(row) == 1
    s = row[0]
    assert s["id"] == "cs_legacy" and s["title"] == "Before sessions"
    assert s["title_set"] == 1
    assert (s["runtime_session_id"], s["account"]) == ("sid-old", "claude-b")
    assert s["started_at"] == "2026-11-01T10:00:00+00:00"
    assert s["last_at"] == "2026-11-01T10:01:00+00:00"
    assert s["archived_at"] is None
    assert kv_get(conn, "chat.current_session") == "cs_legacy"
    # the brain's mirror is untouched
    assert kv_get(conn, "orchestrator.session_id") == "sid-old"


def test_an_empty_database_still_gets_a_current_cs_legacy(tmp_path):
    conn = db_at_version(tmp_path, 30)
    to_31(conn)
    s = conn.execute("SELECT * FROM chat_sessions").fetchone()
    assert s["id"] == "cs_legacy" and s["runtime_session_id"] is None
    assert s["started_at"] and s["last_at"] == s["started_at"]
    assert kv_get(conn, "chat.current_session") == "cs_legacy"


def test_a_fresh_database_reaches_31(tmp_path):
    conn = db_at_version(tmp_path, 31)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
    assert "chat_session_id" in cols
    idx = {r["name"] for r in conn.execute("PRAGMA index_list(messages)")}
    assert "messages_chat_session" in idx
