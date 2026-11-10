"""Migration 38 (056 Task 1): `agent_usage`, additive.

Ways it can fail: a fresh database misses the table; a 37 database loses
agent sessions on the way."""

import sqlite3

from switchboard.core import migrations
from switchboard.core.migrations import LATEST_VERSION, migrate, schema_version
from switchboard.core.store import SCHEMA


def at(tmp_path, version: int) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "s.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= version])
    return conn


def test_latest_has_38():
    assert 38 in [v for v, _ in migrations.MIGRATIONS]
    assert LATEST_VERSION >= 38


def test_upgrade_from_37_keeps_sessions(tmp_path):
    conn = at(tmp_path, 37)
    conn.execute(
        "INSERT INTO agent_sessions(id, kind, label, status, started_at)"
        " VALUES ('ag_1', 'ask', 'Ask', 'done', 't')"
    )
    migrate(conn)
    assert schema_version(conn) == LATEST_VERSION
    assert conn.execute("SELECT COUNT(*) FROM agent_sessions").fetchone()[0] == 1
    cols = [r[1] for r in conn.execute("PRAGMA table_info(agent_usage)")]
    assert cols == ["id", "agent_id", "kind", "label", "task_id", "repo", "account",
                    "model", "input_tokens", "output_tokens", "cache_read_tokens",
                    "cache_write_tokens", "cost_usd", "source", "at"]  # fmt: skip
