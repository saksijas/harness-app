"""INFRA-387 correction f880c28f, packets 1 and 2: the version-122
compatibility step that must preflight ``github_merge_effect_inclusions``
(and its ``effect_id`` index) before migration 0122's own ``CREATE TABLE IF
NOT EXISTS``/``CREATE INDEX IF NOT EXISTS`` ever runs, and the explicit
``NOT NULL`` on ``included_effect_id``.

Sol's diagnosis: migration 0122 uses ``IF NOT EXISTS`` for both the table
and the index but registered no version-122 compatibility step. Starting
from accepted schema 121, pre-creating ``github_merge_effect_inclusions``
with only ``included_effect_id``/``effect_id`` columns, then calling
``Database.open``, silently recorded schema version 122 and reported
``PRAGMA integrity_check = 'ok'`` while leaving that two-column table
intact -- the first production-shaped ``SELECT`` then fails with
``OperationalError: no such column: review_id``. This module proves the
required scenarios: a partial pre-existing table refuses closed with zero
writes, a wrong same-named index (and an unrelated extra attached object)
refuses closed the same way, the complete accepted shape (table AND index)
is pinned and a clean upgrade/replay/rollback/competing-opener sequence
still converges, and ``included_effect_id`` is enforced NOT NULL by SQLite
itself on a fresh schema-122 database.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest

import hermes_orchestrator.db
from hermes_orchestrator.db import Database, MigrationIncompatible

_MIGRATIONS_DIR = Path(hermes_orchestrator.db.__file__).with_name("migrations")

_TABLE = "github_merge_effect_inclusions"
_INDEX = "github_merge_effect_inclusions_effect_idx"


def _apply_shipped_migrations_through(
    connection: sqlite3.Connection, max_version: int
) -> None:
    for migration_path in sorted(_MIGRATIONS_DIR.glob("[0-9][0-9][0-9][0-9]_*.sql")):
        version = int(migration_path.name.split("_", maxsplit=1)[0])
        if version > max_version:
            continue
        connection.executescript(migration_path.read_text(encoding="utf-8"))


def _max_migration_version() -> int:
    """Sol correction 0f0fd0fc packet 2 (Important): the accepted schema
    maximum a full ``Database.open`` installs, derived from the
    migrations directory itself (the highest ``NNNN_*.sql`` file number)
    rather than a hand-maintained literal -- 124 was correct before
    INFRA-388's 0127 (``credential_invocation_fences``) and INFRA-393's
    0128 advanced it further, with INFRA-386's 0126 merging below that
    maximum afterwards (0125 is a permanent gap -- INFRA-385's correction
    deleted its migration); deriving it here keeps every assertion below
    correct across any future migration too."""

    return max(
        int(path.name.split("_", maxsplit=1)[0])
        for path in _MIGRATIONS_DIR.glob("[0-9][0-9][0-9][0-9]_*.sql")
    )


def _build_schema_121_database(database_path: Path) -> None:
    """Accepted lineage through 121 (correction af0d84c0's own custody
    rebuild of ``candidate_pull_requests``) -- ``github_merge_effect_
    inclusions`` does not exist yet; 0122 has not run."""

    connection = sqlite3.connect(database_path)
    try:
        _apply_shipped_migrations_through(connection, 121)
        connection.commit()
    finally:
        connection.close()


def _schema_snapshot(connection: sqlite3.Connection) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        )
    ]


def _ledger(connection: sqlite3.Connection) -> list[tuple[int, str]]:
    return [
        (int(row[0]), str(row[1]))
        for row in connection.execute(
            "SELECT version, applied_at FROM schema_migrations ORDER BY version"
        )
    ]


def _assert_refuses_with_zero_writes(
    database_path: Path, *, expect_in_message: tuple[str, ...]
) -> None:
    """``Database.open`` raises :class:`MigrationIncompatible` naming
    every string in ``expect_in_message``, leaves the schema/ledger/rows
    byte-identical, records no version-122 row, and refuses identically
    on replay -- zero writes both times."""

    verify = sqlite3.connect(database_path)
    try:
        before_schema = _schema_snapshot(verify)
        before_ledger = _ledger(verify)
        before_rows = verify.execute(f"SELECT * FROM {_TABLE}").fetchall()
    finally:
        verify.close()

    with pytest.raises(MigrationIncompatible) as raised:
        Database.open(database_path)
    message = str(raised.value)
    for expected in expect_in_message:
        assert expected in message

    after = sqlite3.connect(database_path)
    try:
        assert _schema_snapshot(after) == before_schema
        assert _ledger(after) == before_ledger
        assert after.execute(f"SELECT * FROM {_TABLE}").fetchall() == before_rows
        assert (
            after.execute(
                "SELECT count(*) FROM schema_migrations WHERE version = 122"
            ).fetchone()[0]
            == 0
        )
        assert after.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        after.close()

    # Replay is not silently "fixed": the same typed refusal recurs, still
    # with zero writes.
    with pytest.raises(MigrationIncompatible):
        Database.open(database_path)
    replay_check = sqlite3.connect(database_path)
    try:
        assert _ledger(replay_check) == before_ledger
        assert (
            replay_check.execute(f"SELECT * FROM {_TABLE}").fetchall() == before_rows
        )
    finally:
        replay_check.close()


def test_partial_table_refuses_startup_with_zero_writes(tmp_path: Path) -> None:
    """Required test (1): starting from accepted schema 121, pre-create a
    partial ``github_merge_effect_inclusions`` table (only
    ``included_effect_id``/``effect_id``, exactly the live PR2 diagnosis),
    call ``Database.open``, and assert typed ``MigrationIncompatible``,
    byte-identical schema/data, and no version-122 ledger row."""

    database_path = tmp_path / "state.db"
    _build_schema_121_database(database_path)
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(
            f"""
            CREATE TABLE {_TABLE} (
                included_effect_id TEXT PRIMARY KEY,
                effect_id TEXT NOT NULL
            );
            INSERT INTO {_TABLE}(included_effect_id, effect_id)
            VALUES ('merge:review-partial', 'merge:review:founder');
            """
        )
        connection.commit()
    finally:
        connection.close()

    _assert_refuses_with_zero_writes(
        database_path, expect_in_message=(_TABLE, "0122")
    )


def test_wrong_same_named_index_refuses_startup_with_zero_writes(
    tmp_path: Path,
) -> None:
    """Required test (2a): starting from accepted schema 121, pre-create
    the COMPLETE accepted table but a wrong same-named
    ``github_merge_effect_inclusions_effect_idx`` (indexing the wrong
    column), call ``Database.open``, and assert the same typed zero-write
    refusal."""

    database_path = tmp_path / "state.db"
    _build_schema_121_database(database_path)
    connection = sqlite3.connect(database_path)
    try:
        # The exact accepted table shape, straight from 0122's own file.
        script = (_MIGRATIONS_DIR / "0122_merge_effect_inclusions.sql").read_text(
            encoding="utf-8"
        )
        create_table = script.split("CREATE INDEX", maxsplit=1)[0].split(
            "BEGIN IMMEDIATE;", maxsplit=1
        )[1]
        # Strip the leading comment block so executescript sees only the
        # CREATE TABLE statement.
        create_table = create_table[create_table.index("CREATE TABLE") :]
        connection.executescript(create_table)
        connection.execute(
            f"CREATE INDEX {_INDEX} ON {_TABLE}(review_id)"
        )
        connection.commit()
    finally:
        connection.close()

    _assert_refuses_with_zero_writes(
        database_path, expect_in_message=(_TABLE, "0122", _INDEX)
    )


def test_extra_attached_index_refuses_startup_with_zero_writes(
    tmp_path: Path,
) -> None:
    """Required test (2b): the complete accepted table AND its accepted
    index both pre-exist, but an unexpected extra index is also attached
    to the table -- refuses the same way, naming the extra object,
    exactly mirroring ``candidate_pull_requests``' own extra-attached-
    object coverage (INFRA-381 correction af9d1ca3)."""

    database_path = tmp_path / "state.db"
    _build_schema_121_database(database_path)
    connection = sqlite3.connect(database_path)
    try:
        script = (_MIGRATIONS_DIR / "0122_merge_effect_inclusions.sql").read_text(
            encoding="utf-8"
        )
        # Everything between BEGIN IMMEDIATE and the ledger INSERT: the
        # accepted CREATE TABLE and CREATE INDEX, verbatim.
        body = script.split("BEGIN IMMEDIATE;", maxsplit=1)[1]
        body = body.split("INSERT INTO schema_migrations", maxsplit=1)[0]
        connection.executescript(body)
        connection.execute(
            f"CREATE INDEX {_TABLE}_extra_idx ON {_TABLE}(review_id)"
        )
        connection.commit()
    finally:
        connection.close()

    _assert_refuses_with_zero_writes(
        database_path, expect_in_message=(_TABLE, "0122", f"{_TABLE}_extra_idx")
    )


def test_extra_attached_trigger_refuses_startup_with_zero_writes(
    tmp_path: Path,
) -> None:
    """Same coverage as the extra-index variant, for a trigger."""

    database_path = tmp_path / "state.db"
    _build_schema_121_database(database_path)
    connection = sqlite3.connect(database_path)
    try:
        script = (_MIGRATIONS_DIR / "0122_merge_effect_inclusions.sql").read_text(
            encoding="utf-8"
        )
        body = script.split("BEGIN IMMEDIATE;", maxsplit=1)[1]
        body = body.split("INSERT INTO schema_migrations", maxsplit=1)[0]
        connection.executescript(body)
        connection.executescript(
            f"""
            CREATE TRIGGER {_TABLE}_extra_trigger
            AFTER UPDATE ON {_TABLE}
            BEGIN
                SELECT 1;
            END;
            """
        )
        connection.commit()
    finally:
        connection.close()

    _assert_refuses_with_zero_writes(
        database_path,
        expect_in_message=(_TABLE, "0122", f"{_TABLE}_extra_trigger"),
    )


def test_conflicting_index_name_on_a_different_table_refuses_startup(
    tmp_path: Path,
) -> None:
    """Robustness beyond the two required scenarios: an index literally
    named ``github_merge_effect_inclusions_effect_idx`` already exists,
    but attached to a WHOLLY UNRELATED table (the inclusions table itself
    absent). ``CREATE INDEX IF NOT EXISTS`` is a global no-op against any
    existing object of that name, wherever it lives, so 0122 would
    silently finish without ever creating the intended index. This must
    refuse the same way, not certify schema 122."""

    database_path = tmp_path / "state.db"
    _build_schema_121_database(database_path)
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(
            f"""
            CREATE TABLE unrelated_table (effect_id TEXT NOT NULL);
            CREATE INDEX {_INDEX} ON unrelated_table(effect_id);
            """
        )
        connection.commit()
    finally:
        connection.close()

    verify = sqlite3.connect(database_path)
    try:
        before_schema = _schema_snapshot(verify)
        before_ledger = _ledger(verify)
    finally:
        verify.close()

    with pytest.raises(MigrationIncompatible) as raised:
        Database.open(database_path)
    message = str(raised.value)
    assert _TABLE in message
    assert "0122" in message

    after = sqlite3.connect(database_path)
    try:
        assert _schema_snapshot(after) == before_schema
        assert _ledger(after) == before_ledger
        assert (
            after.execute(
                "SELECT count(*) FROM schema_migrations WHERE version = 122"
            ).fetchone()[0]
            == 0
        )
    finally:
        after.close()


def test_clean_upgrade_replay_and_rollback_converge(tmp_path: Path) -> None:
    """Required test (3): pin the complete accepted table and index
    shapes, then re-run clean upgrade, replay, and rollback coverage.

    Clean upgrade: nothing pre-exists at schema 121, ``Database.open``
    creates exactly the accepted shape (proving the pinned fingerprint
    in ``hermes_orchestrator.db`` matches what 0122's own file installs,
    since the compatibility step's :func:`_expected_shapes` call would
    itself raise on a mismatch). Replay: reopening makes zero further
    writes. Rollback: the compatibility step's own refusal path (proven
    by the other tests in this module) never leaves a partial DDL change
    behind, i.e. the SAME database that refused above (test coverage) is
    exactly restorable to a clean schema-121 state and THEN upgrades
    normally once the offending object is removed -- proving the refusal
    was a true no-op rollback, not merely "no error propagated"."""

    database_path = tmp_path / "state.db"
    _build_schema_121_database(database_path)

    database = Database.open(database_path)
    try:
        assert database.schema_version() == _max_migration_version()
        assert database.scalar("PRAGMA integrity_check") == "ok"
        table_columns = [
            (row["name"], row["notnull"], row["pk"])
            for row in database.execute(f"PRAGMA table_info({_TABLE})")
        ]
        assert ("included_effect_id", 1, 1) in table_columns
        assert database.scalar(
            "SELECT count(*) FROM sqlite_master WHERE type = 'index' "
            f"AND name = '{_INDEX}'"
        ) == 1
    finally:
        database.close()

    # Replay: reopening a schema-125 database makes zero further writes.
    connection = sqlite3.connect(database_path)
    try:
        before_schema = _schema_snapshot(connection)
        before_ledger = _ledger(connection)
    finally:
        connection.close()
    reopened = Database.open(database_path)
    try:
        assert reopened.schema_version() == _max_migration_version()
        assert reopened._connection.total_changes == 0
        assert _schema_snapshot(reopened._connection) == before_schema
        assert _ledger(reopened._connection) == before_ledger
    finally:
        reopened.close()

    # Rollback: build a SEPARATE database with a partial table, prove the
    # refusal leaves it exactly as found (no partial DDL), then delete
    # the offending object by hand and prove the SAME database now
    # upgrades cleanly through the untouched compatibility step -- the
    # refusal was a genuine no-op, not a partial mutation that happened
    # not to raise further.
    rollback_path = tmp_path / "rollback.db"
    _build_schema_121_database(rollback_path)
    connection = sqlite3.connect(rollback_path)
    try:
        connection.execute(
            f"CREATE TABLE {_TABLE} (included_effect_id TEXT PRIMARY KEY, "
            f"effect_id TEXT NOT NULL)"
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(MigrationIncompatible):
        Database.open(rollback_path)
    repair = sqlite3.connect(rollback_path)
    try:
        repair.execute(f"DROP TABLE {_TABLE}")
        repair.commit()
    finally:
        repair.close()
    repaired = Database.open(rollback_path)
    try:
        assert repaired.schema_version() == _max_migration_version()
        assert repaired.scalar("PRAGMA integrity_check") == "ok"
    finally:
        repaired.close()


def test_competing_opens_converge_on_one_schema_125(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Required test (3), competing-opener coverage: two ``Database.open``
    calls synchronized at the ledger snapshot, both starting from clean
    accepted schema 121 (nothing pre-exists), converge on ONE committed
    version-122 row and the identical accepted shape -- never a doubled
    or partially-applied create -- reusing the existing harness style
    from ``test_concurrent_opens_converge_on_one_migration_0120_commit``
    (``tests/test_db.py``)."""

    database_path = tmp_path / "state.db"
    _build_schema_121_database(database_path)
    warmup = sqlite3.connect(database_path)
    try:
        warmup.execute("PRAGMA journal_mode = WAL")
    finally:
        warmup.close()

    original_applied_versions = Database._applied_versions
    barrier = threading.Barrier(2)

    def synced_applied_versions(self: Database) -> set[int]:
        versions = original_applied_versions(self)
        barrier.wait(timeout=10)
        return versions

    monkeypatch.setattr(Database, "_applied_versions", synced_applied_versions)

    results: list[dict[str, object] | None] = [None, None]
    errors: list[BaseException | None] = [None, None]

    def worker(index: int) -> None:
        try:
            database = Database.open(database_path)
            try:
                results[index] = {
                    "schema_version": database.schema_version(),
                    "integrity_check": database.scalar("PRAGMA integrity_check"),
                    "version_122_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 122"
                    ),
                    "schema": _schema_snapshot(database._connection),
                }
            finally:
                database.close()
        except BaseException as error:
            errors[index] = error

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    monkeypatch.setattr(Database, "_applied_versions", original_applied_versions)

    assert errors == [None, None], errors
    assert results[0] is not None and results[1] is not None
    assert results[0]["schema_version"] == _max_migration_version()
    assert results[1]["schema_version"] == _max_migration_version()
    assert results[0]["integrity_check"] == "ok"
    assert results[1]["integrity_check"] == "ok"
    assert results[0]["version_122_count"] == 1
    assert results[1]["version_122_count"] == 1
    assert results[0]["schema"] == results[1]["schema"]

    reopened = Database.open(database_path)
    try:
        assert reopened._connection.total_changes == 0
        assert reopened.schema_version() == _max_migration_version()
    finally:
        reopened.close()


def test_included_effect_id_is_not_null_on_a_fresh_schema_125_database(
    tmp_path: Path,
) -> None:
    """Required test for packet 2: on a fresh schema-122 database,
    ``PRAGMA table_info`` reports ``included_effect_id`` NOT NULL, and a
    direct insert with ``included_effect_id = NULL`` raises
    ``sqlite3.IntegrityError``."""

    database_path = tmp_path / "state.db"
    database = Database.open(database_path)
    try:
        assert database.schema_version() == _max_migration_version()
        columns = {
            row["name"]: row["notnull"]
            for row in database.execute(f"PRAGMA table_info({_TABLE})")
        }
        assert columns["included_effect_id"] == 1

        with (
            pytest.raises(sqlite3.IntegrityError),
            database.transaction() as connection,
        ):
            connection.execute(
                f"INSERT INTO {_TABLE}("
                "included_effect_id, review_id, effect_id, "
                "founder_review_id, project_key, issue_id, repository, "
                "pr_number, submitted_sha, effect_head_sha, head_ref, "
                "base_ref, merge_method, merge_sha, relation, "
                "recorded_at"
                ") VALUES (NULL, 'review-null', 'merge:review:founder', "
                "'founder-review', 'demo', 'INFRA-1', 'acme/widgets', "
                "1, 'aaaa', 'bbbb', 'feature/x', 'main', 'squash', "
                "'cccc', 'ancestor', '2026-06-01T00:00:00+00:00')"
            )
    finally:
        database.close()

    # The failed insert above must not have left a stray committed row.
    reopened = Database.open(database_path)
    try:
        assert (
            reopened.scalar(f"SELECT count(*) FROM {_TABLE}") == 0
        )
    finally:
        reopened.close()
