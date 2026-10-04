"""Versioned, additive schema changes (PRAGMA user_version).

store.SCHEMA is the frozen version-0 baseline (CREATE ... IF NOT EXISTS, safe on
any existing DB). Every later change is one entry in MIGRATIONS: new tables,
new nullable/defaulted columns, new indexes. Never edit an applied entry and
never drop anything. Each migration runs in one BEGIN IMMEDIATE transaction
together with the version bump, so a crash leaves either all of it or none.
"""

import sqlite3
from collections.abc import Sequence

Migration = tuple[int, tuple[str, ...]]

# (version, single statements).
MIGRATIONS: list[Migration] = [
    (
        1,
        (
            "CREATE TABLE reservations ("
            " id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),"
            " run_id TEXT REFERENCES runs(id), holder TEXT NOT NULL,"
            " claimed_at TEXT NOT NULL, released_at TEXT, release_reason TEXT)",
            "CREATE UNIQUE INDEX one_held_reservation_per_task"
            " ON reservations(task_id) WHERE released_at IS NULL",
            "CREATE INDEX reservations_run ON reservations(run_id)",
        ),
    ),
    (
        # M3b: personas, task mode/persona, per-run persona and setup snapshots.
        2,
        (
            "CREATE TABLE personas ("
            " id TEXT PRIMARY KEY, name TEXT NOT NULL,"
            " description TEXT NOT NULL DEFAULT '',"
            " role TEXT NOT NULL, runtime TEXT NOT NULL, model TEXT, effort TEXT,"
            " instructions TEXT NOT NULL DEFAULT '',"
            " skills_json TEXT NOT NULL DEFAULT '[]',"
            " plugins_json TEXT NOT NULL DEFAULT '[]', capability TEXT NOT NULL,"
            " accounts_json TEXT NOT NULL DEFAULT '[]', seed_key TEXT,"
            " archived INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL)",
            "CREATE UNIQUE INDEX personas_name_ci ON personas(lower(name))",
            "CREATE UNIQUE INDEX personas_seed_key ON personas(seed_key)"
            " WHERE seed_key IS NOT NULL",
            "ALTER TABLE tasks ADD COLUMN mode TEXT NOT NULL DEFAULT 'code'",
            "ALTER TABLE tasks ADD COLUMN persona_id TEXT",
            "ALTER TABLE runs ADD COLUMN persona_json TEXT",
            "ALTER TABLE runs ADD COLUMN setup_json TEXT",
        ),
    ),
    (
        # M3c: account health, fingerprint, operator disable, typed cooldown,
        # last usage. Existing accounts read as health 'unknown', not disabled.
        3,
        (
            "ALTER TABLE accounts ADD COLUMN fingerprint TEXT",
            "ALTER TABLE accounts ADD COLUMN drift_fingerprint TEXT",
            "ALTER TABLE accounts ADD COLUMN health TEXT NOT NULL DEFAULT 'unknown'",
            "ALTER TABLE accounts ADD COLUMN health_detail TEXT",
            "ALTER TABLE accounts ADD COLUMN health_at TEXT",
            "ALTER TABLE accounts ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE accounts ADD COLUMN cooldown_kind TEXT",
            "ALTER TABLE accounts ADD COLUMN cooldown_reason TEXT",
            "ALTER TABLE accounts ADD COLUMN usage_json TEXT",
            "ALTER TABLE accounts ADD COLUMN usage_at TEXT",
        ),
    ),
]


class SchemaTooNew(RuntimeError):
    pass


def latest_version(migrations: Sequence[Migration]) -> int:
    return migrations[-1][0] if migrations else 0


LATEST_VERSION = latest_version(MIGRATIONS)


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _too_new(current: int, newest: int) -> SchemaTooNew:
    return SchemaTooNew(
        f"database is at schema version {current}; this build "
        f"knows up to {newest}. Upgrade Switchboard."
    )


def migrate(
    conn: sqlite3.Connection, migrations: Sequence[Migration] = MIGRATIONS
) -> int:
    versions = [v for v, _ in migrations]
    if versions != sorted(set(versions)):
        raise ValueError(f"migration versions must be strictly increasing: {versions}")
    newest = latest_version(migrations)
    for version, statements in migrations:
        # Re-read inside the write lock: a second process may have migrated.
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = schema_version(conn)
            if current > newest:
                raise _too_new(current, newest)
            if current < version:
                for statement in statements:
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {int(version)}")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    current = schema_version(conn)
    if current > newest:  # also covers an empty migration list
        raise _too_new(current, newest)
    return current
