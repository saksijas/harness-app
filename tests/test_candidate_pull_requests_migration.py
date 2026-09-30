"""INFRA-381 correction af0d84c0, packet 1: the forward migration (0121)
that carries a database already at the reviewed, pre-correction schema-120
shape (migration 0120, restored to its exact reviewed SHA 53573118 text by
this same correction) onto the corrected publication schema packets 3
(custody binding) and 5 (base_ref identity) already assumed was live.

Sol's diagnosis: 0120 originally declared the custody columns and the
widened five-column ``UNIQUE`` key inside its own
``CREATE TABLE IF NOT EXISTS`` -- a database that had already recorded
schema 120 under the ORIGINAL reviewed four-column shape never saw that
edit (``IF NOT EXISTS`` skips a table that already exists), so
``PullPublicationJournal`` reads failed with
``OperationalError: no such column: custody_kind`` and a same-head,
different-base resubmission collided anonymously with the wrong row. This
module proves the three required scenarios:

1. :func:`test_legacy_schema_120_rows_survive_the_upgrade_with_corrected_columns`
   -- a database at the EXACT reviewed SHA 53573118 shape, with
   representative rows across every state, upgrades atomically and every
   row/claim/reason/response/identity survives with the corrected columns.
2. ``test_same_head_different_base_is_unambiguous_and_same_base_replay_
   is_one_effect`` -- after that upgrade, the real
   ``PullPublicationJournal.claim``/``get_by_identity`` (from
   ``github.py``, unmodified) prove two unambiguous rows for two bases
   and a one-row/one-effect same-base replay across a restart.
3. :func:`test_malformed_legacy_table_refuses_startup_with_zero_writes`
   -- an intentionally malformed legacy table refuses closed with a typed,
   stable diagnostic, no schema/data change, and no recorded 121.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

import hermes_orchestrator.db
from hermes_orchestrator.db import Database, MigrationIncompatible
from hermes_orchestrator.github import (
    PublicationInFlight,
    PullPublicationJournal,
)

_MIGRATIONS_DIR = Path(hermes_orchestrator.db.__file__).with_name("migrations")

#: Byte-for-byte the reviewed SHA 53573118 shape -- the correction restored
#: 0120's own file to this exact text, so building a "legacy" database from
#: the shipped file IS building it from the reviewed commit.
_MIGRATION_0120 = _MIGRATIONS_DIR / "0120_candidate_pull_requests.sql"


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
    migrations directory itself rather than a hand-maintained literal --
    124 was correct before INFRA-388's 0127
    (``credential_invocation_fences``) and INFRA-393's 0128 advanced it
    further, with INFRA-386's 0126 merging below that maximum afterwards
    (0125 is a permanent gap -- INFRA-385's correction deleted its
    migration)."""

    return max(
        int(path.name.split("_", maxsplit=1)[0])
        for path in _MIGRATIONS_DIR.glob("[0-9][0-9][0-9][0-9]_*.sql")
    )


def _build_legacy_schema_120_database(
    database_path: Path, rows: tuple[dict[str, Any], ...] = ()
) -> None:
    """A database at the EXACT reviewed SHA 53573118 schema-120 shape:
    every migration through 119 (real, shipped), then 0120's own file
    (restored to that exact reviewed text) applied verbatim -- never the
    corrected in-place shape -- with ``rows`` inserted directly against
    the reviewed four-column-unique, no-custody-column table."""

    connection = sqlite3.connect(database_path)
    try:
        _apply_shipped_migrations_through(connection, 119)
        connection.executescript(_MIGRATION_0120.read_text(encoding="utf-8"))
        for row in rows:
            connection.execute(
                "INSERT INTO candidate_pull_requests("
                "publication_id, project_key, repository, head_ref, "
                "head_sha, base_ref, first_event_id, state, pr_number, "
                "reason, claim_token, claim_expires_at, request_json, "
                "response_json, created_at, updated_at"
                ") VALUES (:publication_id, :project_key, :repository, "
                ":head_ref, :head_sha, :base_ref, :first_event_id, :state, "
                ":pr_number, :reason, :claim_token, :claim_expires_at, "
                ":request_json, :response_json, :created_at, :updated_at)",
                row,
            )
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


_STAMP = "2026-06-01T00:00:00+00:00"

#: One representative legacy row per durable state 0120's own CHECK
#: constraint already accepted (the state list never changed between the
#: reviewed and corrected shapes) -- distinct ``head_sha`` per row so none
#: collide under either the old four-column or the new five-column key.
_LEGACY_ROWS: tuple[dict[str, Any], ...] = (
    {
        "publication_id": "pub-pending",
        "project_key": "demo",
        "repository": "acme/widgets",
        "head_ref": "feature/pending",
        "head_sha": "a" * 40,
        "base_ref": "main",
        "first_event_id": "event-pending",
        "state": "pending",
        "pr_number": None,
        "reason": None,
        "claim_token": "claim-pending",
        "claim_expires_at": "2026-06-01T00:05:00+00:00",
        "request_json": json.dumps(
            {
                "head_ref": "feature/pending",
                "base_ref": "main",
                "head_sha": "a" * 40,
                "title": "Pending candidate",
                "body": "Not yet attempted.",
            },
            sort_keys=True,
        ),
        "response_json": None,
        "created_at": _STAMP,
        "updated_at": _STAMP,
    },
    {
        "publication_id": "pub-attempted",
        "project_key": "demo",
        "repository": "acme/widgets",
        "head_ref": "feature/attempted",
        "head_sha": "b" * 40,
        "base_ref": "main",
        "first_event_id": "event-attempted",
        "state": "attempted",
        "pr_number": None,
        "reason": None,
        "claim_token": "claim-attempted",
        "claim_expires_at": "2026-06-01T00:05:00+00:00",
        "request_json": json.dumps(
            {
                "head_ref": "feature/attempted",
                "base_ref": "main",
                "head_sha": "b" * 40,
                "title": "Attempted candidate",
                "body": "Crossed the POST boundary.",
            },
            sort_keys=True,
        ),
        "response_json": None,
        "created_at": _STAMP,
        "updated_at": _STAMP,
    },
    {
        "publication_id": "pub-published",
        "project_key": "demo",
        "repository": "acme/widgets",
        "head_ref": "feature/published",
        "head_sha": "c" * 40,
        "base_ref": "main",
        "first_event_id": "event-published",
        "state": "published",
        "pr_number": 42,
        "reason": None,
        "claim_token": None,
        "claim_expires_at": None,
        "request_json": json.dumps(
            {
                "head_ref": "feature/published",
                "base_ref": "main",
                "head_sha": "c" * 40,
                "title": "Published candidate",
                "body": "Landed a real pull request.",
            },
            sort_keys=True,
        ),
        "response_json": json.dumps({"number": 42, "state": "open"}, sort_keys=True),
        "created_at": _STAMP,
        "updated_at": _STAMP,
    },
    {
        "publication_id": "pub-refused",
        "project_key": "demo",
        "repository": "acme/widgets",
        "head_ref": "feature/refused",
        "head_sha": "d" * 40,
        "base_ref": "main",
        "first_event_id": "event-refused",
        "state": "refused",
        "pr_number": None,
        "reason": "base mismatch discovered on GitHub",
        "claim_token": None,
        "claim_expires_at": None,
        "request_json": json.dumps(
            {
                "head_ref": "feature/refused",
                "base_ref": "main",
                "head_sha": "d" * 40,
                "title": "Refused candidate",
                "body": "Permanently refused.",
            },
            sort_keys=True,
        ),
        "response_json": None,
        "created_at": _STAMP,
        "updated_at": _STAMP,
    },
    {
        "publication_id": "pub-awaiting",
        "project_key": "demo",
        "repository": "acme/widgets",
        "head_ref": "feature/awaiting",
        "head_sha": "e" * 40,
        "base_ref": "main",
        "first_event_id": "event-awaiting",
        "state": "awaiting_integration_binding",
        "pr_number": None,
        "reason": "stacked behind the sole open aggregate pull request",
        "claim_token": None,
        "claim_expires_at": None,
        "request_json": json.dumps(
            {
                "head_ref": "feature/awaiting",
                "base_ref": "main",
                "head_sha": "e" * 40,
                "title": "Awaiting-binding candidate",
                "body": "Stacked, needs no pull request of its own.",
            },
            sort_keys=True,
        ),
        "response_json": None,
        "created_at": _STAMP,
        "updated_at": _STAMP,
    },
)


def test_legacy_schema_120_rows_survive_the_upgrade_with_corrected_columns(
    tmp_path: Path,
) -> None:
    """Acceptance: "A database at the exact reviewed pre-correction
    schema-120 shape upgrades atomically to the corrected publication
    schema before any corrected runtime query executes. Existing rows and
    their publication identities are preserved; all custody-binding
    columns exist[...]"

    Builds a database at the EXACT reviewed SHA 53573118 shape (0120's own
    restored file, applied verbatim -- not the corrected in-place shape)
    with one representative row per durable state (pending, attempted,
    published, refused, awaiting-compatible), opens it through the
    PRODUCTION migration runner (``Database.open``), and proves every row
    survives verbatim -- identity, claim, reason, response data -- with
    every corrected custody column present and NULL (no legacy row could
    ever have carried custody data: the columns did not exist yet), and
    the widened five-column ``UNIQUE`` key in place."""

    database_path = tmp_path / "state.db"
    _build_legacy_schema_120_database(database_path, _LEGACY_ROWS)

    # Sanity: the fixture really is the OLD reviewed shape before we ever
    # touch the production runner.
    raw = sqlite3.connect(database_path)
    try:
        assert raw.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0] == 120
        legacy_columns = {row[1] for row in raw.execute(
            "PRAGMA table_info(candidate_pull_requests)"
        )}
        assert "custody_kind" not in legacy_columns
        assert raw.execute(
            "SELECT count(*) FROM candidate_pull_requests"
        ).fetchone()[0] == len(_LEGACY_ROWS)
    finally:
        raw.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == _max_migration_version()
        assert database.scalar("PRAGMA integrity_check") == "ok"

        columns = {
            row["name"]
            for row in database.execute("PRAGMA table_info(candidate_pull_requests)")
        }
        for custody_column in (
            "custody_kind",
            "custody_table",
            "custody_pr_number",
            "custody_designation_revision",
            "custody_tracked_head",
            "custody_repository",
            "custody_branch",
            "custody_id",
        ):
            assert custody_column in columns

        # The widened natural key is live: a fresh insert at the SAME
        # (project_key, repository, head_ref, head_sha) but a DIFFERENT
        # base_ref must succeed (it would have collided under the old
        # four-column key had the rebuild not widened it).
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO candidate_pull_requests("
                "publication_id, project_key, repository, head_ref, "
                "head_sha, base_ref, first_event_id, state, pr_number, "
                "reason, request_json, created_at, updated_at) VALUES "
                "('pub-pending-other-base', 'demo', 'acme/widgets', "
                "'feature/pending', ?, 'develop', 'event-pending-2', "
                "'pending', NULL, NULL, '{}', ?, ?)",
                ("a" * 40, _STAMP, _STAMP),
            )

        journal = PullPublicationJournal(database)
        for row in _LEGACY_ROWS:
            publication = journal.get(row["publication_id"])
            assert publication is not None
            assert publication.project_key == row["project_key"]
            assert publication.repository == row["repository"]
            assert publication.head_ref == row["head_ref"]
            assert publication.head_sha == row["head_sha"]
            assert publication.base_ref == row["base_ref"]
            assert publication.first_event_id == row["first_event_id"]
            assert publication.state == row["state"]
            assert publication.pr_number == row["pr_number"]
            assert publication.reason == row["reason"]
            assert publication.request == json.loads(row["request_json"])
            expected_response = (
                json.loads(row["response_json"])
                if row["response_json"] is not None
                else None
            )
            assert publication.response == expected_response
            assert publication.claim_token == row["claim_token"]
            assert publication.claim_expires_at == row["claim_expires_at"]
            # No legacy row could ever have carried custody data.
            assert publication.custody_kind is None
            assert publication.custody_table is None
            assert publication.custody_pr_number is None
            assert publication.custody_designation_revision is None
            assert publication.custody_tracked_head is None
            assert publication.custody_repository is None
            assert publication.custody_branch is None
            assert publication.custody_id is None

        assert database.scalar(
            "SELECT count(*) FROM candidate_pull_requests"
        ) == len(_LEGACY_ROWS) + 1
    finally:
        database.close()


def test_same_head_different_base_is_unambiguous_and_same_base_replay_is_one_effect(
    tmp_path: Path,
) -> None:
    """Acceptance: "[...] the natural key includes base_ref; same-base
    replay remains one row/effect; same-head/different-base claims are
    unambiguous."

    After the schema-120-to-121 upgrade, the real
    ``PullPublicationJournal.claim``/``get_by_identity`` (from
    ``github.py``, unmodified signatures) prove: (1) the identical head
    proposed at two different bases (A and B) mints two distinct,
    unambiguous rows; (2) completing base A's publication and then
    replaying the identical claim for base A -- across a full database
    close/reopen ("restart") -- adopts the SAME row and appends no second
    ``candidate.pull_request_published`` event; base B's own row is
    untouched throughout."""

    database_path = tmp_path / "state.db"
    _build_legacy_schema_120_database(database_path)

    database = Database.open(database_path)
    try:
        assert database.schema_version() == _max_migration_version()
        journal = PullPublicationJournal(database, lease_seconds=300)

        project_key, repository, head_ref, head_sha = (
            "demo",
            "acme/widgets",
            "feature/shared-head",
            "f" * 40,
        )
        request_a = {
            "head_ref": head_ref,
            "base_ref": "release/a",
            "head_sha": head_sha,
            "title": "Candidate against base A",
            "body": "First submission.",
        }
        request_b = {
            "head_ref": head_ref,
            "base_ref": "release/b",
            "head_sha": head_sha,
            "title": "Candidate against base B",
            "body": "Second submission, different base.",
        }

        claim_a = journal.claim(
            project_key,
            repository,
            head_ref,
            head_sha,
            base_ref="release/a",
            first_event_id="event-a",
            request=request_a,
        )
        claim_b = journal.claim(
            project_key,
            repository,
            head_ref,
            head_sha,
            base_ref="release/b",
            first_event_id="event-b",
            request=request_b,
        )

        assert claim_a.token is not None
        assert claim_b.token is not None
        # Two unambiguous, distinct rows -- never one anonymous row that
        # can only ever report the first base's own outcome.
        assert claim_a.publication.publication_id != claim_b.publication.publication_id
        assert claim_a.publication.base_ref == "release/a"
        assert claim_b.publication.base_ref == "release/b"

        by_identity_a = journal.get_by_identity(
            project_key, repository, head_ref, head_sha, "release/a"
        )
        by_identity_b = journal.get_by_identity(
            project_key, repository, head_ref, head_sha, "release/b"
        )
        assert by_identity_a is not None
        assert by_identity_b is not None
        assert by_identity_a.publication_id == claim_a.publication.publication_id
        assert by_identity_b.publication_id == claim_b.publication.publication_id

        # Publish base A's candidate for real: one external effect (the
        # journal event) plus the terminal row write.
        journal.mark_attempted(claim_a.publication.publication_id, token=claim_a.token)
        journal.complete(
            claim_a.publication.publication_id,
            token=claim_a.token,
            pr_number=101,
            response={"number": 101, "state": "open"},
        )

        def published_event_count() -> int:
            return int(
                database.scalar(
                    "SELECT count(*) FROM events WHERE event_type = "
                    "'candidate.pull_request_published' AND aggregate_id = ?",
                    (claim_a.publication.publication_id,),
                )
            )

        def row_count(base_ref: str) -> int:
            return int(
                database.scalar(
                    "SELECT count(*) FROM candidate_pull_requests WHERE "
                    "project_key = ? AND repository = ? AND head_ref = ? "
                    "AND head_sha = ? AND base_ref = ?",
                    (project_key, repository, head_ref, head_sha, base_ref),
                )
            )

        assert published_event_count() == 1
        assert row_count("release/a") == 1
        assert row_count("release/b") == 1
    finally:
        database.close()

    # "Across restart": close and reopen the database file from scratch.
    reopened = Database.open(database_path)
    try:
        assert reopened.schema_version() == _max_migration_version()
        replay_journal = PullPublicationJournal(reopened, lease_seconds=300)

        replay = replay_journal.claim(
            project_key,
            repository,
            head_ref,
            head_sha,
            base_ref="release/a",
            first_event_id="event-a-retry",
            request=request_a,
        )
        # Adopted, not re-created: a 'published' row is handed back for
        # adoption with no token and no mutation.
        assert replay.token is None
        assert replay.publication.publication_id == claim_a.publication.publication_id
        assert replay.publication.state == "published"
        assert replay.publication.pr_number == 101

        assert int(
            reopened.scalar(
                "SELECT count(*) FROM events WHERE event_type = "
                "'candidate.pull_request_published' AND aggregate_id = ?",
                (claim_a.publication.publication_id,),
            )
        ) == 1
        assert int(
            reopened.scalar(
                "SELECT count(*) FROM candidate_pull_requests WHERE "
                "project_key = ? AND repository = ? AND head_ref = ? "
                "AND head_sha = ? AND base_ref = ?",
                (project_key, repository, head_ref, head_sha, "release/a"),
            )
        ) == 1
        # Base B's own row is untouched by the replay.
        by_identity_b_after = replay_journal.get_by_identity(
            project_key, repository, head_ref, head_sha, "release/b"
        )
        assert by_identity_b_after is not None
        assert by_identity_b_after.publication_id == claim_b.publication.publication_id
        assert by_identity_b_after.state == "pending"
    finally:
        reopened.close()


def test_malformed_legacy_table_refuses_startup_with_zero_writes(
    tmp_path: Path,
) -> None:
    """Acceptance: "Any impossible or ambiguous legacy shape refuses
    startup with a stable diagnostic and no partial schema/data change."

    A ``candidate_pull_requests`` table recorded as schema 120 but that
    does not match the reviewed shape byte-for-byte (here: missing the
    ``first_event_id`` column and the widened index -- a shape no
    legitimate application of 0120 could ever produce, whether hand-
    tampered or a prior interrupted attempt at this exact upgrade)
    refuses closed with the typed :class:`MigrationIncompatible`, leaves
    the schema and every row exactly as found, records no successor
    version, and refuses identically on replay."""

    database_path = tmp_path / "state.db"
    connection = sqlite3.connect(database_path)
    try:
        _apply_shipped_migrations_through(connection, 119)
        # Hand-craft an impossible legacy shape: a same-named table that
        # is missing first_event_id and the lookup index the reviewed
        # 0120 always installs together with the table, then still
        # record 120 as applied -- exactly the "recorded 120 but the
        # object is not the accepted shape" ambiguity 0121's
        # compatibility step must refuse, never silently accept.
        connection.executescript(
            """
            CREATE TABLE candidate_pull_requests (
                publication_id TEXT NOT NULL,
                project_key TEXT NOT NULL,
                repository TEXT NOT NULL,
                head_ref TEXT NOT NULL,
                head_sha TEXT NOT NULL,
                base_ref TEXT NOT NULL,
                state TEXT NOT NULL,
                pr_number INTEGER,
                reason TEXT,
                claim_token TEXT,
                claim_expires_at TEXT,
                request_json TEXT NOT NULL,
                response_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (publication_id),
                UNIQUE (project_key, repository, head_ref, head_sha)
            );
            INSERT INTO candidate_pull_requests(
                publication_id, project_key, repository, head_ref,
                head_sha, base_ref, state, pr_number, reason, claim_token,
                claim_expires_at, request_json, response_json, created_at,
                updated_at
            ) VALUES (
                'pub-malformed', 'demo', 'acme/widgets', 'feature/x',
                'deadbeef', 'main', 'pending', NULL, NULL, NULL, NULL,
                '{}', NULL, '2026-06-01T00:00:00+00:00',
                '2026-06-01T00:00:00+00:00'
            );
            INSERT INTO schema_migrations(version, applied_at)
            VALUES (120, '2026-06-01T00:00:00+00:00');
            """
        )
        connection.commit()
    finally:
        connection.close()

    verify = sqlite3.connect(database_path)
    try:
        before_schema = _schema_snapshot(verify)
        before_ledger = _ledger(verify)
        before_rows = verify.execute(
            "SELECT * FROM candidate_pull_requests"
        ).fetchall()
    finally:
        verify.close()

    with pytest.raises(MigrationIncompatible) as raised:
        Database.open(database_path)
    assert "candidate_pull_requests" in str(raised.value)
    assert "0121" in str(raised.value)

    after = sqlite3.connect(database_path)
    try:
        assert _schema_snapshot(after) == before_schema
        assert _ledger(after) == before_ledger
        assert after.execute(
            "SELECT * FROM candidate_pull_requests"
        ).fetchall() == before_rows
        assert after.execute(
            "SELECT count(*) FROM schema_migrations WHERE version = 121"
        ).fetchone()[0] == 0
        assert after.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        # No scratch rebuild table was ever created or left behind.
        assert after.execute(
            "SELECT count(*) FROM sqlite_master WHERE name = "
            "'candidate_pull_requests_0121'"
        ).fetchone()[0] == 0
    finally:
        after.close()

    # Replay is not silently "fixed": the same typed refusal recurs, still
    # with zero writes.
    with pytest.raises(MigrationIncompatible):
        Database.open(database_path)
    replay_check = sqlite3.connect(database_path)
    try:
        assert _ledger(replay_check) == before_ledger
    finally:
        replay_check.close()


def test_extra_attached_index_refuses_startup_with_zero_writes(
    tmp_path: Path,
) -> None:
    """INFRA-381 correction af9d1ca3 required test (1): "Create an exact
    reviewed schema-120 database, add an unexpected named index, open it
    through Database.open, and assert MigrationIncompatible, schema
    version 120, unchanged rows and definitions, and the index still
    present."

    Sol's regression: the original packet-1 compatibility step only read
    the two objects it already expected by name (the table and its own
    lookup index), so a reviewed schema-120 database carrying an
    additional, never-named index attached to ``candidate_pull_requests``
    passed unnoticed and 0121's ``DROP TABLE`` silently deleted it. This
    proves the corrected step inventories the COMPLETE attached-object
    set and refuses before that DROP -- before any write at all."""

    database_path = tmp_path / "state.db"
    _build_legacy_schema_120_database(database_path, _LEGACY_ROWS)
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "CREATE INDEX candidate_pull_requests_extra_idx "
            "ON candidate_pull_requests(state)"
        )
        connection.commit()
    finally:
        connection.close()

    verify = sqlite3.connect(database_path)
    try:
        before_schema = _schema_snapshot(verify)
        before_ledger = _ledger(verify)
        before_rows = verify.execute(
            "SELECT * FROM candidate_pull_requests"
        ).fetchall()
    finally:
        verify.close()

    with pytest.raises(MigrationIncompatible) as raised:
        Database.open(database_path)
    message = str(raised.value)
    assert "candidate_pull_requests" in message
    assert "0121" in message
    assert "candidate_pull_requests_extra_idx" in message

    after = sqlite3.connect(database_path)
    try:
        assert _schema_snapshot(after) == before_schema
        assert _ledger(after) == before_ledger
        assert (
            after.execute("SELECT * FROM candidate_pull_requests").fetchall()
            == before_rows
        )
        assert (
            after.execute(
                "SELECT count(*) FROM schema_migrations WHERE version = 121"
            ).fetchone()[0]
            == 0
        )
        assert (
            after.execute(
                "SELECT count(*) FROM sqlite_master WHERE type = 'index' "
                "AND name = 'candidate_pull_requests_extra_idx'"
            ).fetchone()[0]
            == 1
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
    finally:
        replay_check.close()


def test_extra_attached_trigger_refuses_startup_with_zero_writes(
    tmp_path: Path,
) -> None:
    """INFRA-381 correction af9d1ca3 required test (2): "Repeat with an
    unexpected trigger attached to candidate_pull_requests and assert the
    same zero-write refusal and stable diagnostic."

    Same regression as the index variant, proven for a trigger: SQLite
    reports a trigger's ``tbl_name`` as the table it is defined on, so
    :func:`hermes_orchestrator.db._attached_schema_objects` catches it the
    same way, before 0121's ``DROP TABLE`` would otherwise delete it
    unnoticed."""

    database_path = tmp_path / "state.db"
    _build_legacy_schema_120_database(database_path, _LEGACY_ROWS)
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(
            """
            CREATE TRIGGER candidate_pull_requests_extra_trigger
            AFTER UPDATE ON candidate_pull_requests
            BEGIN
                SELECT 1;
            END;
            """
        )
        connection.commit()
    finally:
        connection.close()

    verify = sqlite3.connect(database_path)
    try:
        before_schema = _schema_snapshot(verify)
        before_ledger = _ledger(verify)
        before_rows = verify.execute(
            "SELECT * FROM candidate_pull_requests"
        ).fetchall()
    finally:
        verify.close()

    with pytest.raises(MigrationIncompatible) as raised:
        Database.open(database_path)
    message = str(raised.value)
    assert "candidate_pull_requests" in message
    assert "0121" in message
    assert "candidate_pull_requests_extra_trigger" in message

    after = sqlite3.connect(database_path)
    try:
        assert _schema_snapshot(after) == before_schema
        assert _ledger(after) == before_ledger
        assert (
            after.execute("SELECT * FROM candidate_pull_requests").fetchall()
            == before_rows
        )
        assert (
            after.execute(
                "SELECT count(*) FROM schema_migrations WHERE version = 121"
            ).fetchone()[0]
            == 0
        )
        assert (
            after.execute(
                "SELECT count(*) FROM sqlite_master WHERE type = 'trigger' "
                "AND name = 'candidate_pull_requests_extra_trigger'"
            ).fetchone()[0]
            == 1
        )
        assert after.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        after.close()

    with pytest.raises(MigrationIncompatible):
        Database.open(database_path)
    replay_check = sqlite3.connect(database_path)
    try:
        assert _ledger(replay_check) == before_ledger
    finally:
        replay_check.close()


def test_publication_in_flight_is_refused_while_a_live_claim_is_held(
    tmp_path: Path,
) -> None:
    """Supporting proof, not itself one of the three required tests: a
    live (unexpired) claim on the upgraded schema still refuses a second
    competing claim closed via the real, unmodified
    :class:`PublicationInFlight`, exactly as it did before the custody
    columns existed -- the correction changes identity and custody, never
    the single-live-claim invariant."""

    database_path = tmp_path / "state.db"
    _build_legacy_schema_120_database(database_path)
    database = Database.open(database_path)
    try:
        journal = PullPublicationJournal(database, lease_seconds=300)
        request = {
            "head_ref": "feature/contested",
            "base_ref": "main",
            "head_sha": "9" * 40,
            "title": "Contested",
            "body": "body",
        }
        first = journal.claim(
            "demo",
            "acme/widgets",
            "feature/contested",
            "9" * 40,
            base_ref="main",
            first_event_id="event-first",
            request=request,
        )
        assert first.token is not None
        with pytest.raises(PublicationInFlight):
            journal.claim(
                "demo",
                "acme/widgets",
                "feature/contested",
                "9" * 40,
                base_ref="main",
                first_event_id="event-second",
                request=request,
            )
    finally:
        database.close()


def test_duplicate_identity_is_unrepresentable_under_the_widened_key(
    tmp_path: Path,
) -> None:
    """Supporting proof (not itself required): the widened five-column
    UNIQUE key the rebuild installs makes a duplicate identity
    unrepresentable at the database level -- a second insert at the
    IDENTICAL (project_key, repository, head_ref, head_sha, base_ref) is
    refused by SQLite itself, so ``get_by_identity``'s own ambiguity
    guard (Sol packet 5, :class:`GitHubError`) can never be reached
    through any legitimate write path once this migration has run -- it
    remains defense in depth for a row set no longer constructible via
    ``INSERT``."""

    database_path_dup = tmp_path / "duplicate.db"
    _build_legacy_schema_120_database(database_path_dup)
    duplicate_database = Database.open(database_path_dup)
    try:
        with duplicate_database.transaction() as connection:
            connection.execute(
                "INSERT INTO candidate_pull_requests("
                "publication_id, project_key, repository, head_ref, "
                "head_sha, base_ref, first_event_id, state, pr_number, "
                "reason, request_json, created_at, updated_at) VALUES "
                "('dup-1', 'demo', 'acme/widgets', 'feature/dup', "
                "'1234567890123456789012345678901234567890', 'main', "
                "'event', 'pending', NULL, NULL, '{}', "
                "'2026-06-01T00:00:00+00:00', '2026-06-01T00:00:00+00:00')"
            )
        with (
            pytest.raises(sqlite3.IntegrityError),
            duplicate_database.transaction() as connection,
        ):
            connection.execute(
                "INSERT INTO candidate_pull_requests("
                "publication_id, project_key, repository, head_ref, "
                "head_sha, base_ref, first_event_id, state, pr_number, "
                "reason, request_json, created_at, updated_at) VALUES "
                "('dup-2', 'demo', 'acme/widgets', 'feature/dup', "
                "'1234567890123456789012345678901234567890', 'main', "
                "'event', 'pending', NULL, NULL, '{}', "
                "'2026-06-01T00:00:00+00:00', "
                "'2026-06-01T00:00:00+00:00')"
            )
    finally:
        duplicate_database.close()
