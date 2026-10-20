"""attachments Task 1: migration 21, the chat's attachments table.

Failure modes pinned here (written before the code, AGENTS.md):
1. a version-20 database holding messages loses or changes a row, or an
   existing table or index changes its definition, when it migrates to 21;
   the new table starts non-empty; `user_version` is not 21;
2. the table has other columns than the plan's, or no `message_id` index;
3. a kind outside image/pdf/text/binary, or an attachment naming a message
   that does not exist, is accepted (foreign keys on);
4. a second run is not a no-op; a database at 22 (a future build) is not
   refused (`SchemaTooNew`);
5. the attachments migration is not 21 (Pair mode took 20).
"""

import sqlite3

import pytest

from switchboard.core.migrations import MIGRATIONS, SchemaTooNew, migrate
from switchboard.core.store import SCHEMA

NOW = "2026-10-05T09:00:00+00:00"
COLUMNS = [
    "id", "message_id", "name", "media_type", "kind", "size", "sha256",
    "created_at",
]  # fmt: skip


def _upto(n: int):
    return [m for m in MIGRATIONS if m[0] <= n]


def _raw(path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _objects(conn) -> dict[str, str | None]:
    return {
        r["name"]: r["sql"]
        for r in conn.execute("SELECT name, sql FROM sqlite_master ORDER BY name")
    }


def _insert(conn, att_id: str, message_id: str | None, kind: str = "image") -> None:
    conn.execute(
        "INSERT INTO attachments (id, message_id, name, media_type, kind, size,"
        " sha256, created_at) VALUES (?, ?, 'a.png', 'image/png', ?, 1, 'h', ?)",
        (att_id, message_id, kind, NOW),
    )


def test_version_20_database_migrates_to_21_intact(tmp_path):
    version = next(
        v for v, stmts in MIGRATIONS if any("TABLE attachments" in s for s in stmts)
    )
    assert version == 21  # (5)
    path = tmp_path / "s.db"
    conn = _raw(path)
    conn.executescript(SCHEMA)
    assert migrate(conn, _upto(20)) == 20
    conn.execute(
        "INSERT INTO messages (id, direction, channel, text, created_at)"
        " VALUES ('m_1', 'user_to_orch', 'api', 'hi', ?)",
        (NOW,),
    )
    rows = [tuple(r) for r in conn.execute("SELECT * FROM messages")]
    before = _objects(conn)
    # (1)
    assert migrate(conn, _upto(21)) == 21
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 21
    assert [tuple(r) for r in conn.execute("SELECT * FROM messages")] == rows
    after = _objects(conn)
    assert {k: after[k] for k in before} == before
    added = {k for k in set(after) - set(before) if not k.startswith("sqlite_")}
    assert added == {"attachments", "attachments_message"}
    assert conn.execute("SELECT COUNT(*) FROM attachments").fetchone()[0] == 0
    # (2)
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(attachments)")]
    assert cols == COLUMNS
    # (3) staged (NULL) and sent rows are fine; a bad kind or message is not.
    _insert(conn, "a_1", None)
    _insert(conn, "a_2", "m_1", "binary")
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, "a_3", None, "video")
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, "a_4", "m_nope")
    # (4)
    assert migrate(conn, _upto(21)) == 21
    conn.execute("PRAGMA user_version = 22")
    with pytest.raises(SchemaTooNew):
        migrate(conn, _upto(21))
    conn.close()
