import hashlib
import json
import re
import shutil
import sqlite3
import threading
import time
from pathlib import Path

import pytest

import hermes_orchestrator.db
from hermes_orchestrator.db import Database
from hermes_orchestrator.execution_occupancy import resolve_slot_limit

MIGRATIONS = Path("src/hermes_orchestrator/migrations")


def _max_migration_version() -> int:
    """Derive the current schema version from the migrations directory
    itself (the highest ``NNNN_*.sql`` file number) instead of a
    hand-maintained literal, matching ``_max_migration_version`` in
    ``tests/test_legacy_upgrade.py`` -- so this assertion stays
    correct across every future migration without a follow-up edit."""

    return max(
        int(path.name.split("_", maxsplit=1)[0])
        for path in MIGRATIONS.glob("[0-9][0-9][0-9][0-9]_*.sql")
    )


def _migration_versions_from(n: int) -> list[int]:
    """Return the sorted versions of migration files numbered >= n,
    read from the MIGRATIONS directory, so real gaps fall out naturally."""
    versions = [
        int(path.name.split("_", maxsplit=1)[0])
        for path in MIGRATIONS.glob("[0-9][0-9][0-9][0-9]_*.sql")
        if int(path.name.split("_", maxsplit=1)[0]) >= n
    ]
    return sorted(versions)


CURRENT_SCHEMA = _max_migration_version()


def test_database_applies_migration_once(tmp_path: Path) -> None:
    database_path = tmp_path / "state.db"

    database = Database.open(database_path)
    assert database.schema_version() == CURRENT_SCHEMA
    database.close()

    reopened = Database.open(database_path)
    try:
        assert reopened.schema_version() == CURRENT_SCHEMA
        assert reopened.scalar("PRAGMA integrity_check") == "ok"
        assert reopened.scalar("PRAGMA foreign_keys") == 1
        assert reopened.scalar("PRAGMA journal_mode") == "wal"
        assert reopened.scalar("PRAGMA busy_timeout") == 30_000
    finally:
        reopened.close()


def test_migration_0057_backfills_legacy_harness_bindings(tmp_path: Path) -> None:
    database_path = tmp_path / "state.db"
    migrations = Path(hermes_orchestrator.db.__file__).with_name("migrations")
    connection = sqlite3.connect(database_path)
    try:
        for migration_path in sorted(migrations.glob("[0-9][0-9][0-9][0-9]_*.sql")):
            version = int(migration_path.name.split("_", maxsplit=1)[0])
            if version > 56:
                continue
            connection.executescript(migration_path.read_text(encoding="utf-8"))
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, profile_alias, "
            "session_id, created_at, updated_at, lane_role) VALUES "
            "('harness-cell', 'demo', 'active', 'max-d', 'session-live', "
            "'2026-09-01T00:00:00+00:00', '2026-09-01T00:00:00+00:00', 'harness')"
        )
        for binding_id, state, session_id in (
            ("incumbent", "stale", "session-live"),
            ("failed-successor", "lost", "session-live"),
            ("old-session", "closed", "session-old"),
        ):
            connection.execute(
                "INSERT INTO cmux_surface_bindings("
                "binding_id, role, project_key, cell_id, session_id, profile_alias, "
                "workspace_uuid, surface_uuid, generation, state, created_at, "
                "updated_at, lane_role) VALUES (?, 'lead', 'demo', 'harness-cell', "
                "?, 'max-d', ?, ?, 1, ?, '2026-09-01T00:00:00+00:00', "
                "'2026-09-01T00:00:00+00:00', 'development')",
                (
                    binding_id,
                    session_id,
                    f"workspace-{binding_id}",
                    f"surface-{binding_id}",
                    state,
                ),
            )
        connection.commit()
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        rows = database.execute(
            "SELECT binding_id, lane_role FROM cmux_surface_bindings "
            "ORDER BY binding_id"
        ).fetchall()
        assert [(str(row["binding_id"]), str(row["lane_role"])) for row in rows] == [
            ("failed-successor", "harness"),
            ("incumbent", "harness"),
            ("old-session", "development"),
        ]
    finally:
        database.close()


def test_migration_0050_pins_the_capacity_observation_table(
    tmp_path: Path,
) -> None:
    # INFRA-197 correction C2: durable fable-capacity evidence. Current
    # evidence per (profile_alias, model) is the newest row; the shape is
    # pinned so the fail-closed selection gate can rely on it.
    database = Database.open(tmp_path / "state.db")
    try:
        columns = {
            str(row["name"]): (str(row["type"]), int(row["notnull"]))
            for row in database.execute(
                "PRAGMA table_info(profile_capacity_observations)"
            ).fetchall()
        }
        assert columns == {
            "observation_id": ("INTEGER", 0),
            "profile_alias": ("TEXT", 1),
            "model": ("TEXT", 1),
            "state": ("TEXT", 1),
            "source": ("TEXT", 1),
            "observed_at": ("TEXT", 1),
            "resets_at": ("TEXT", 0),
            "detail": ("TEXT", 0),
            # INFRA-180 (migration 0065): the additive cap family column.
            "limit_kind": ("TEXT", 0),
            # INFRA-586 (migration 0139): the additive account/percentage
            # columns.
            "account_alias": ("TEXT", 0),
            "used_percent": ("REAL", 0),
        }
        with database.transaction() as connection:
            with_horizon = (
                "INSERT INTO profile_capacity_observations("
                "profile_alias, model, state, source, observed_at, resets_at"
                ") VALUES ('max-a', 'fable', ?, 'provider_limit', "
                "'2026-08-26T00:00:00+00:00', '2026-09-02T00:00:00+00:00')"
            )
            connection.execute(with_horizon.replace("?", "'capped'"))
        try:
            with database.transaction() as connection:
                connection.execute(with_horizon.replace("?", "'exhausted'"))
            raise AssertionError("state outside available/capped was accepted")
        except sqlite3.IntegrityError:
            pass
    finally:
        database.close()


def test_migration_0050_applies_on_a_schema_49_database(tmp_path: Path) -> None:
    # A live database left at the pre-correction schema (49) must upgrade
    # additively: no existing table is altered, only the new one appears.
    database_path = tmp_path / "state.db"
    migrations = Path(hermes_orchestrator.db.__file__).with_name("migrations")
    connection = sqlite3.connect(database_path)
    try:
        for migration_path in sorted(migrations.glob("[0-9][0-9][0-9][0-9]_*.sql")):
            version = int(migration_path.name.split("_", maxsplit=1)[0])
            if version >= 50:
                continue
            connection.executescript(migration_path.read_text(encoding="utf-8"))
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        assert (
            database.scalar(
                "SELECT count(*) FROM sqlite_master "
                "WHERE type = 'table' AND name = 'profile_capacity_observations'"
            )
            == 1
        )
    finally:
        database.close()


def test_migration_0051_pins_handoff_replacement_identity(tmp_path: Path) -> None:
    # Sol correction b4b545f3 P2: rotation recovery reconstructs the exact
    # replacement identities persisted at acknowledgement, so the handoffs
    # row carries the selected profile alongside the selected session.
    database = Database.open(tmp_path / "state.db")
    try:
        columns = {
            str(row["name"]): (str(row["type"]), int(row["notnull"]))
            for row in database.execute("PRAGMA table_info(handoffs)").fetchall()
        }
        assert columns == {
            "handoff_id": ("TEXT", 0),
            "cell_id": ("TEXT", 1),
            "state": ("TEXT", 1),
            "document_json": ("TEXT", 1),
            "markdown": ("TEXT", 1),
            "replacement_session_id": ("TEXT", 0),
            "restated_next_action": ("TEXT", 0),
            "created_at": ("TEXT", 1),
            "updated_at": ("TEXT", 1),
            "replacement_profile_alias": ("TEXT", 0),
            # INFRA-184 (reopened): what the replacement actually began in
            # its first turn, persisted with the acknowledgement.
            "first_action_started": ("TEXT", 0),
            "first_action_observed": ("TEXT", 0),
        }
    finally:
        database.close()


def test_migration_0051_applies_on_a_schema_50_database(tmp_path: Path) -> None:
    # A live database left at schema 50 must upgrade additively, keeping
    # every acknowledged handoff row (its new column simply reads NULL).
    database_path = tmp_path / "state.db"
    migrations = Path(hermes_orchestrator.db.__file__).with_name("migrations")
    connection = sqlite3.connect(database_path)
    try:
        for migration_path in sorted(migrations.glob("[0-9][0-9][0-9][0-9]_*.sql")):
            version = int(migration_path.name.split("_", maxsplit=1)[0])
            if version >= 51:
                continue
            connection.executescript(migration_path.read_text(encoding="utf-8"))
        connection.executescript(
            "INSERT INTO handoffs("
            "handoff_id, cell_id, state, document_json, markdown, "
            "replacement_session_id, restated_next_action, created_at, updated_at"
            ") VALUES ('handoff-legacy', 'cell-demo', 'acknowledged', '{}', '# h', "
            "'22222222-2222-4222-8222-222222222222', 'Run the failing test.', "
            "'2026-08-26T12:00:00+00:00', '2026-08-26T12:00:00+00:00');"
        )
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        row = database.execute(
            "SELECT state, replacement_session_id, replacement_profile_alias "
            "FROM handoffs WHERE handoff_id = 'handoff-legacy'"
        ).fetchone()
        assert str(row["state"]) == "acknowledged"
        assert str(row["replacement_session_id"]).startswith("22222222")
        assert row["replacement_profile_alias"] is None
    finally:
        database.close()


def test_migration_0052_pins_the_submitted_verdicts_table(tmp_path: Path) -> None:
    # Operator correction ec1f6bdf: the explicit Sol submit-review boundary
    # persists each bound verdict exactly once. event_id is the CAS key,
    # the state enum is closed, and the shape is pinned so idempotent
    # duplicate detection can rely on it.
    database = Database.open(tmp_path / "state.db")
    try:
        columns = {
            str(row["name"]): (str(row["type"]), int(row["notnull"]))
            for row in database.execute(
                "PRAGMA table_info(submitted_verdicts)"
            ).fetchall()
        }
        assert columns == {
            "event_id": ("TEXT", 1),
            "project_key": ("TEXT", 1),
            "issue_id": ("TEXT", 1),
            "candidate_sha": ("TEXT", 1),
            "reviewed_thread_id": ("TEXT", 1),
            "reviewed_generation": ("INTEGER", 1),
            "verdict_json": ("TEXT", 1),
            "state": ("TEXT", 1),
            "result_json": ("TEXT", 0),
            "created_at": ("TEXT", 1),
            "updated_at": ("TEXT", 1),
        }
        def insert(event_id: str, state: str) -> str:
            return (
                "INSERT INTO submitted_verdicts("
                "event_id, project_key, issue_id, candidate_sha, "
                "reviewed_thread_id, reviewed_generation, verdict_json, "
                f"state, created_at, updated_at) VALUES ('{event_id}', "
                f"'demo', 'ENG-9', 'aa', 'thr', 1, '{{}}', '{state}', "
                "'2026-08-28T12:00:00+00:00', '2026-08-28T12:00:00+00:00')"
            )

        with database.transaction() as connection:
            connection.execute(insert("evt-1", "submitted"))
        violations = (
            insert("evt-1", "settled"),  # duplicate event: the CAS key holds
            insert("evt-2", "pending"),  # state outside the closed enum
        )
        for violating in violations:
            try:
                with database.transaction() as connection:
                    connection.execute(violating)
                raise AssertionError("constraint violation was accepted")
            except sqlite3.IntegrityError:
                pass
    finally:
        database.close()


def test_migration_0052_applies_on_a_schema_51_database(tmp_path: Path) -> None:
    # A live database left at schema 51 must upgrade additively: no
    # existing table is altered, only the new table appears.
    database_path = tmp_path / "state.db"
    migrations = Path(hermes_orchestrator.db.__file__).with_name("migrations")
    connection = sqlite3.connect(database_path)
    try:
        for migration_path in sorted(migrations.glob("[0-9][0-9][0-9][0-9]_*.sql")):
            version = int(migration_path.name.split("_", maxsplit=1)[0])
            if version >= 52:
                continue
            connection.executescript(migration_path.read_text(encoding="utf-8"))
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        assert (
            database.scalar(
                "SELECT count(*) FROM sqlite_master "
                "WHERE type = 'table' AND name = 'submitted_verdicts'"
            )
            == 1
        )
    finally:
        database.close()


# --- INFRA-320 activation compatibility: schema 93 -> 94 -> 95 ---------------


def _max_shipped_version() -> int:
    """The highest version the shipped lineage carries.

    Probe fixtures in this suite are numbered 9xxx -- outside the real
    migration range forever -- so a test that needs "the probe is the
    only pending version" stages every shipped migration and never has
    to name a number that a later real migration will claim.
    """

    migrations = Path(hermes_orchestrator.db.__file__).with_name("migrations")
    return max(
        int(path.name.split("_", maxsplit=1)[0])
        for path in migrations.glob("[0-9][0-9][0-9][0-9]_*.sql")
    )


def _apply_through(database_path: Path, last_version: int) -> None:
    """Stage a database exactly as accepted lineage leaves it at
    ``last_version``: every migration up to and including that version,
    applied verbatim, nothing beyond."""

    migrations = Path(hermes_orchestrator.db.__file__).with_name("migrations")
    connection = sqlite3.connect(database_path)
    try:
        for migration_path in sorted(migrations.glob("[0-9][0-9][0-9][0-9]_*.sql")):
            version = int(migration_path.name.split("_", maxsplit=1)[0])
            if version > last_version:
                continue
            connection.executescript(migration_path.read_text(encoding="utf-8"))
    finally:
        connection.close()


def _columns(database: Database, table: str) -> list[str]:
    return [
        str(row["name"])
        for row in database._connection.execute(f"PRAGMA table_info('{table}')")
    ]


def test_migration_0094_pins_unavailable_sol_replacements(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        assert database.scalar(
            "SELECT count(*) FROM sqlite_master WHERE type = 'table' "
            "AND name = 'unavailable_sol_replacements'"
        ) == 1
        assert database.scalar(
            "SELECT count(*) FROM sqlite_master WHERE type = 'index' "
            "AND name = 'unavailable_sol_replacements_open_project'"
        ) == 1
        assert _columns(database, "unavailable_sol_replacements") == [
            "attempt_id",
            "project_key",
            "event_id",
            "candidate_sha",
            "issue_id",
            "lease_id",
            "old_thread_id",
            "old_generation",
            "old_team_generation",
            "model",
            "provider",
            "package_hash",
            "new_thread_id",
            "phase",
            "superseded_by",
            "created_at",
            "updated_at",
        ]
    finally:
        database.close()


def test_migration_0095_pins_writer_freeze_tables_and_permit_columns(
    tmp_path: Path,
) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        for name, kind in (
            ("managed_writer_operations", "table"),
            ("managed_writer_operations_active_session", "index"),
            ("managed_writer_freezes", "table"),
            ("managed_writer_freezes_live_cell", "index"),
        ):
            assert database.scalar(
                "SELECT count(*) FROM sqlite_master WHERE type = ? AND name = ?",
                (kind, name),
            ) == 1, name
        assert _columns(database, "managed_writer_freezes")[-3:] == [
            "frozen_at",
            "settled_at",
            "settle_reason",
        ]
        # The live schema-95 database's three nullable permit columns.
        assert _columns(database, "handoff_execution_permits")[-3:] == [
            "adapter_name",
            "enforcement_ready_at",
            "first_action_class",
        ]
    finally:
        database.close()


def test_migrations_0094_and_0095_apply_additively_on_a_schema_93_database(
    tmp_path: Path,
) -> None:
    """Accepted lineage left at 93 upgrades 93 -> 94 -> 95 in order, adding
    only the new objects and columns; nothing existing is rewritten."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 93)
    connection = sqlite3.connect(database_path)
    try:
        before = {
            (row[0], row[1]): " ".join(row[2].split())
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
        assert connection.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0] == 93
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        assert [
            int(row["version"])
            for row in database._connection.execute(
                "SELECT version FROM schema_migrations WHERE version >= 93 "
                "ORDER BY version"
            )
        ] == _migration_versions_from(93)
        after = {
            (row["type"], row["name"]): " ".join(row["sql"].split())
            for row in database._connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        database.close()
    added = set(after) - set(before)
    assert added >= {
        ("table", "unavailable_sol_replacements"),
        ("index", "unavailable_sol_replacements_open_project"),
        ("table", "managed_writer_operations"),
        ("index", "managed_writer_operations_active_session"),
        ("table", "managed_writer_freezes"),
        ("index", "managed_writer_freezes_live_cell"),
        # INFRA-302 (reopened): 0096 rides the same additive upgrade.
        ("table", "failed_launch_reseats"),
        ("index", "failed_launch_reseats_live_cell"),
        ("index", "failed_launch_reseats_live_replacement"),
        # INFRA-322: 0097 rides the same additive upgrade.
        ("table", "lead_child_invocations"),
        ("index", "lead_child_invocations_tool_use"),
        # INFRA-327: 0098 adds no table or index of its own -- only the
        # three nullable columns reflected in `changed` below.
        # INFRA-330: 0100 rides the same additive upgrade. 0101 (the
        # same correction slice) only ALTERs this table to add `version`,
        # so it stays in `added` rather than appearing in `changed` below.
        ("table", "system_operating_state"),
        ("table", "work_node_bindings"),
        ("table", "work_graph_repair"),
        # INFRA-336 (migration 0104): the constant-cost repair watermark
        # replaces ``work_graph_dirty`` (created in 0103, dropped here --
        # absent from `after`, so it is not listed as added) with a
        # ``checked_sequence``-ordered index; 0103's own columns on
        # ``work_node_bindings``/``work_graph_repair`` are additive ALTERs
        # on tables that are themselves new since 93, so they stay in
        # `added` above rather than appearing in `changed` below.
        ("index", "work_node_bindings_checked"),
        # INFRA-331: 0105 (renumbered from 0099 after the rebase onto
        # main's 0100-0104 lineage) rides the same additive upgrade (its
        # UNIQUE(project_key, generation) autoindex has NULL sql and is
        # excluded by the sqlite_master filter above).
        ("table", "project_decommissions"),
        # INFRA-339 packet 3 (migration 0106, Sol correction 03f54358):
        # the candidate-identity lookup index on verification_receipts.
        # The ADD COLUMN itself is an ALTER on a pre-existing table, so it
        # appears in `changed` below, not here.
        ("index", "verification_receipts_gate_candidate"),
        # INFRA-340 (migration 0107): additive attempt ledger for a same-sha
        # candidate re-emission under a newer runtime.
        ("table", "candidate_provenance_attempts"),
        ("index", "candidate_provenance_attempts_candidate_idx"),
        # INFRA-280 (migration 0108): no table or index of its own --
        # it only backfills `work_edges` DATA rows from each packet's
        # `depends_on_json`, so it adds nothing to this DDL-only diff.
        # INFRA-349 (Sol correction 518079a3, migration 0109): the new
        # partial UNIQUE index enforcing at most one `kind='parent'`
        # edge per child node. `work_edges` itself is a pre-existing
        # object whose DDL text changes (new PRIMARY KEY) -- it lands
        # in `changed` below, not here.
        ("index", "work_edges_single_parent_idx"),
        # INFRA-288 (migration 0110): the aggregate-PR designation and
        # stack-membership tables. `reviews` gains `stack_state`/
        # `aggregate_pr_number` by ALTER TABLE, so it appears in
        # `changed` below, not here.
        ("table", "aggregate_pull_requests"),
        ("table", "aggregate_stack_members"),
        ("index", "aggregate_stack_members_pr_idx"),
        ("index", "aggregate_stack_members_review_idx"),
        # INFRA-361 (Sol correction 0d222b2c packet 1, migration 0112):
        # the founding merge gate's exact-head evidence ledger and its
        # durable merge-intent ledger, with the partial unique index that
        # allows at most ONE live intent per aggregate pull request.
        # INFRA-375 correction da7d3bf4's own 0119 ALTERs this
        # ALSO-new ``aggregate_merge_intents`` table to add
        # ``custody_id``, so it contributes no further entry here.
        ("table", "aggregate_merge_evidence"),
        ("table", "aggregate_merge_intents"),
        ("index", "aggregate_merge_intents_live_idx"),
        ("index", "aggregate_merge_intents_merge_idx"),
        # INFRA-349 (Sol correction a08be9ae, migration 0111): the index
        # the per-ISSUE execution-claim exclusivity probe reads.
        # ``external_effects`` itself only gains two nullable columns by
        # ALTER TABLE, so it lands in `changed` below, not here.
        ("index", "external_effects_claim_idx"),
        # INFRA-359 (migration 0113): one lead_children row per execution; the
        # live-set index and the one-execution-per-invocation partial unique
        # index. Correction 138928fb (migration 0114) rebuilds the table a
        # second time to add the resume-reservation state and its
        # ``lead_children_reserved`` unique index; the object names added by
        # this two-step lineage are unchanged from before the correction.
        ("index", "lead_children_live"),
        ("index", "lead_children_invocation"),
        ("index", "lead_children_reserved"),
        # INFRA-350 (migration 0115): the durable per-journal identity
        # row -- one journal_id, minted by the migration itself, never
        # by application code.
        ("table", "journal_identity"),
        # correction 56b3ed15 (reverting f73d2036 DESIGN 3's own
        # ``journal_prune_set``, a range-membership-only list with NO
        # digest binding): ``ChannelRetention.sweep`` writes ONE
        # exact-digest proof row per pruned event here, in the same
        # transaction as each deletion, retiring rows once
        # ``pruned_at + CURSOR_LIFETIME_SECONDS < now`` (correction
        # 26da4f3's own original per-row shape, reinstated).
        ("table", "journal_prune_proofs"),
        # INFRA-364 (migration 0116, renumbered at integration with
        # INFRA-350's own 0115 above): the ci-repair custody table and
        # its at-most-one-live-row-per-project index. INFRA-375's 0117
        # rides the same additive upgrade, only ALTERing this
        # ALSO-new table to add ``escalated_wake_merge_sha`` -- so it
        # contributes no further entry here.
        ("table", "ci_repair_custody"),
        ("index", "ci_repair_custody_live_idx"),
        ("index", "ci_repair_custody_pr_idx"),
        # INFRA-381 (migration 0120): the durable per-candidate GitHub
        # pull-request publication journal and its project/state index.
        ("table", "candidate_pull_requests"),
        ("index", "candidate_pull_requests_project_state_idx"),
        # INFRA-387 (migration 0122): the durable included-review ->
        # founder merge-effect link and its effect index.
        ("table", "github_merge_effect_inclusions"),
        ("index", "github_merge_effect_inclusions_effect_idx"),
        # INFRA-371 correction 18656c91 P3 (migration 0123, renumbered
        # from 0122 after INFRA-387 claimed it): one new partial index
        # per table (``worktree_identity IS NULL``) so a bounded
        # backfill/repair batch is an index range scan, never a
        # full table scan. The ``worktree_identity`` column itself is an
        # ALTER on the pre-existing ``worktree_leases``/
        # ``subagent_packets`` tables, so those land in `changed` below.
        ("index", "worktree_leases_identity_pending_idx"),
        ("index", "worktree_leases_identity_pending_project_idx"),
        ("index", "subagent_packets_identity_pending_idx"),
        ("index", "subagent_packets_identity_pending_project_idx"),
        ("index", "subagent_packets_project_state_idx"),
        # Correction 97071647 (P3): a covering composite index per table
        # for the legacy claims_json conversion's own historical-
        # uniqueness lookup, plus a VIRTUAL generated
        # ``claims_worktree_pending`` column and its partial index on
        # ``work_nodes``/``work_node_bindings`` so the standalone
        # repair's third batch is an index range scan too.
        ("index", "worktree_leases_project_path_idx"),
        ("index", "subagent_packets_project_worktree_idx"),
        ("index", "work_nodes_worktree_pending_idx"),
        ("index", "work_node_bindings_worktree_pending_idx"),
        # Correction 4bb79c5b (P2): a project-keyed partial index on
        # ``work_nodes`` for the scoped third-batch select/count, plus
        # a plain (project_key, node_id) index driving the bindings
        # discovery query outside the repair's own write lock.
        ("index", "work_nodes_worktree_pending_project_idx"),
        ("index", "work_nodes_project_node_idx"),
        # Correction 3f756037 (P3): ``work_node_bindings`` now durably
        # carries its own ``project_key`` column with a matching
        # partial index, so a project-scoped binding discovery seeks
        # directly into its own pending rows instead of joining
        # through ``work_nodes``.
        ("index", "work_node_bindings_worktree_pending_project_idx"),
        # Correction 3f756037 (P2): the canonical ``checkout_key``
        # comparison column per table, plus its keyed and
        # not-yet-keyed partial indexes.
        ("index", "worktree_leases_checkout_key_idx"),
        ("index", "worktree_leases_checkout_key_pending_idx"),
        ("index", "subagent_packets_checkout_key_idx"),
        ("index", "subagent_packets_checkout_key_pending_idx"),
        # INFRA-371 correction 34c0d70b (migration 0124, Sol packet 6): the
        # indexed identity_reseeded dedupe projection, one row per
        # reseeded identity (its PRIMARY KEY is the lookup).
        ("table", "worktree_identity_reseeds"),
        # INFRA-386 (migration 0126): the cleanup request queue's own
        # partial index; its columns ALTER the pre-existing
        # ``worktree_leases``, counted in the changed set below.
        ("index", "worktree_leases_cleanup_requested_idx"),
        # Sol correction c7fe139d (migration 0127): the durable
        # invocation fence table and its two partial indexes.
        ("table", "credential_invocation_fences"),
        ("index", "credential_invocation_fences_active_alias"),
        ("index", "credential_invocation_fences_active_config_dir"),
        # INFRA-393 slice 2 (migration 0128): the durable seat-packets
        # table and its three indexes (seat/generation/state liveness,
        # session/packet lookup, and the receipt-id admission lookup).
        ("table", "seat_packets"),
        ("index", "seat_packets_seat_state_idx"),
        ("index", "seat_packets_session_idx"),
        ("index", "seat_packets_receipt_idx"),
        # INFRA-429 (migration 0130): the (event_type, aggregate_id,
        # sequence) index on ``events`` -- the only object 0130 adds.
        ("index", "events_type_aggregate_idx"),
        # INFRA-353 (migration 0132): the dashboard project registry
        # and its idempotency-keyed operation journal.
        ("table", "project_registrations"),
        ("table", "project_operations"),
        ("index", "project_operations_by_project"),
        ("table", "profile_revisions"),
        ("table", "profile_rollouts"),
        ("index", "profile_rollouts_scope"),
        ("index", "profile_rollouts_one_revert"),
        ("table", "profile_duo_pins"),
        # Correction 3e61578c packet 4: the durable no-op-apply idempotency
        # journal, added to this same (unreleased) migration 0134.
        ("table", "profile_noop_applies"),
        # INFRA-559 (migration 0136): the daemon job table.
        ("table", "background_jobs"),
    }
    changed = {key for key in set(before) & set(after) if before[key] != after[key]}
    assert changed == {
        ("table", "handoff_execution_permits"),
        # INFRA-386 (migration 0126): cleanup_requested_at/cleanup_reason/
        # cleanup_attempts/cleanup_last_reason/cleanup_next_after/
        # retained_kind/retained_ref added by ALTER TABLE.
        ("table", "worktree_leases"),
        # INFRA-349 (migration 0109): work_edges is rebuilt with
        # PRIMARY KEY (from_node, to_node, kind) instead of
        # (from_node, to_node) -- a SQLite table rebuild, so its DDL
        # text changes even though every column and every row it held
        # is preserved verbatim.
        ("table", "work_edges"),
        # INFRA-327 (migration 0098): additive ALTER TABLE columns on
        # three pre-existing tables, not a new object.
        ("table", "lead_assignments"),
        ("table", "lead_terminal_wakes"),
        ("table", "lead_continuations"),
        # INFRA-339 packet 3 (migration 0106): candidate_sha added by
        # ALTER TABLE, not a new object.
        ("table", "verification_receipts"),
        # INFRA-288 (migration 0110): stack_state/aggregate_pr_number
        # added by ALTER TABLE, not a new object. INFRA-375's 0118 (Sol
        # correction 558fe7f6 packet 1) ALTERs it again to add
        # ``custody_id``, so it contributes no further entry here.
        ("table", "reviews"),
        # INFRA-288, Sol correction b0507ba1 packet 2: 0110 also ALTERs
        # wake_deliveries with the three nullable columns that make the
        # stack admission binding durable at admission. INFRA-375's 0118
        # ALTERs it again to add ``stack_aggregate_custody_id``, so it
        # contributes no further entry here.
        ("table", "wake_deliveries"),
        # INFRA-349 (migration 0111): claim_owner/claim_expires_at added
        # by ALTER TABLE, not a new object.
        ("table", "external_effects"),
        # INFRA-359 (migration 0113): lead_children is rebuilt with
        # PRIMARY KEY (session_id, child_id, execution) instead of
        # (session_id, child_id) -- a SQLite table rebuild, so its DDL
        # text changes even though every column and every row it held
        # is preserved verbatim (as execution 1 of each child). Correction
        # 138928fb (migration 0114) rebuilds it again to widen the state
        # CHECK to include ``reserved``; still one entry here since only
        # the FINAL shape is compared against the schema-93 baseline.
        ("table", "lead_children"),
        # INFRA-371 correction db630835 (migration 0122, renumbered at
        # each integration with INFRA-364's 0116, INFRA-375's
        # 0117/0118/0119, and INFRA-381's 0120/0121): the nullable,
        # typed ``worktree_identity`` column added by ALTER TABLE to
        # both ``worktree_leases`` and ``subagent_packets``, not a new
        # object.
        ("table", "worktree_leases"),
        ("table", "subagent_packets"),
        # Correction 97071647 (P3): ``work_nodes`` predates schema 93
        # (migration 0070) and gains the VIRTUAL generated
        # ``claims_worktree_pending`` column by ALTER TABLE, not a new
        # object -- unlike ``work_node_bindings`` (migration 0103, AFTER
        # this baseline), which is entirely new between 93 and 120 and
        # so already lands in ``added`` above, already carrying the new
        # column in its one-and-only DDL text.
        ("table", "work_nodes"),
        # INFRA-393 slice 2 (migration 0128): channel_events and
        # lead_intake_deliveries are both rebuilt to widen their ``kind``
        # CHECK to admit ``HARNESS_PACKET_READY``, so their DDL text
        # changes even though every row they held is preserved verbatim.
        ("table", "channel_events"),
        ("table", "lead_intake_deliveries"),
        # INFRA-396 (migration 0129): the three lane_role CHECK
        # constraints are dropped so a ``review`` lane may exist, by
        # SQLite table rebuild -- every column, default, other CHECK,
        # index and row is preserved verbatim, so only the DDL text of
        # these three pre-existing tables changes.
        ("table", "profile_leases"),
        ("table", "cmux_surface_bindings"),
        ("table", "cmux_activation_intents"),
        # INFRA-526 (migration 0135): project_teams is rebuilt to widen
        # its state CHECK to admit builder_bound/reviewer_bound -- every
        # column, default, index and row is preserved verbatim, so only
        # its DDL text changes.
        ("table", "project_teams"),
        # INFRA-586 (migration 0139): profile_capacity_observations is
        # rebuilt to widen its source CHECK to admit usage_census and add
        # the nullable account_alias/used_percent columns -- every
        # column, other CHECK, index and row is preserved verbatim, so
        # only its DDL text changes.
        ("table", "profile_capacity_observations"),
    }


def test_schema_101_reclassifies_codex_model_provider_as_unproven(
    tmp_path: Path,
) -> None:
    """0102 separates ChatGPT account auth from the thread provider."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 101)
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, model, provider, "
            "model_verified_at, created_at, updated_at) VALUES "
            "('demo', 'thread-sol', 1, 'ready', 'gpt-5.6-sol', 'chatgpt', "
            "'2026-09-10T20:01:59+00:00', '2026-09-10T20:01:58+00:00', "
            "'2026-09-10T20:01:59+00:00')"
        )
        connection.execute(
            "INSERT INTO project_teams("
            "project_key, generation, state, repo_path, integration_branch, "
            "sol_thread_id, sol_generation, sol_model, sol_provider, "
            "created_at, updated_at) VALUES "
            "('demo', 1, 'sol_bound', '/repo/demo', 'main', 'thread-sol', 1, "
            "'gpt-5.6-sol', 'chatgpt', '2026-09-10T20:01:59+00:00', "
            "'2026-09-10T20:01:59+00:00')"
        )
        connection.commit()
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        channel = database.execute(
            "SELECT model, provider, model_verified_at FROM reviewer_channels "
            "WHERE project_key = 'demo'"
        ).fetchone()
        assert channel is not None
        assert tuple(channel) == (None, None, None)
        assert database.scalar(
            "SELECT sol_provider FROM project_teams WHERE project_key = 'demo'"
        ) == "openai"
        assert database.schema_version() == CURRENT_SCHEMA
    finally:
        database.close()


def test_a_schema_114_database_applies_0115_0116_and_0118_additively(
    tmp_path: Path,
) -> None:
    """INFRA-350 / INFRA-364 / INFRA-375 / INFRA-371: a production-shaped
    database at the former accepted maximum 114 upgrades to 120 with
    exactly six additive migrations -- 0115 adds only the new
    ``journal_identity`` table (one row, minted by the migration itself,
    including a ``signing_key`` column) and the new, empty
    ``journal_prune_proofs`` table; 0116 adds only the new
    ``ci_repair_custody`` table and its two indexes; 0117 (INFRA-375)
    adds a single nullable ``escalated_wake_merge_sha`` column onto that
    ALSO-new ``ci_repair_custody`` table; 0118 (INFRA-375, Sol correction
    558fe7f6 packet 1) ALTERs the PRE-EXISTING ``reviews``/
    ``wake_deliveries`` tables to add ``custody_id``/
    ``stack_aggregate_custody_id``; 0119 (INFRA-375 correction da7d3bf4)
    ALTERs the PRE-EXISTING ``aggregate_merge_intents`` table to add
    ``custody_id`` -- so 0117, 0118 and 0119 contribute no new object of
    their own to this set; 0120 (INFRA-371's migration, renumbered at
    integration first with INFRA-364's 0116, then with INFRA-375's own
    0117, and finally with INFRA-375's own 0118/0119) adds the nullable
    ``worktree_identity`` column to ``worktree_leases`` and
    ``subagent_packets`` PLUS one new partial index per table (correction
    18656c91 P3) -- and no other existing object's DDL text changes.

    See ``test_a_schema_115_database_applies_0116_additively``,
    ``test_a_schema_116_database_applies_0117_additively``,
    ``test_a_schema_117_database_applies_0118_additively``,
    ``test_a_schema_118_database_applies_0119_additively``, and
    ``test_a_schema_119_database_applies_0120_additively`` below for the
    isolated single-migration proof of each step, staged from a database
    already at 115, 116, 117, and 118 respectively."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 114)
    connection = sqlite3.connect(database_path)
    try:
        before = {
            (row[0], row[1]): " ".join(row[2].split())
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        assert [
            int(row["version"])
            for row in database._connection.execute(
                "SELECT version FROM schema_migrations WHERE version >= 114 "
                "ORDER BY version"
            )
        ] == _migration_versions_from(114)
        after = {
            (row["type"], row["name"]): " ".join(row["sql"].split())
            for row in database._connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        database.close()
    assert set(after) - set(before) >= {
        ("table", "journal_identity"),
        ("table", "journal_prune_proofs"),
        ("table", "ci_repair_custody"),
        ("index", "ci_repair_custody_live_idx"),
        ("index", "ci_repair_custody_pr_idx"),
        # INFRA-381 (migration 0120): the durable per-candidate GitHub
        # pull-request publication journal and its project/state index.
        ("table", "candidate_pull_requests"),
        ("index", "candidate_pull_requests_project_state_idx"),
        # INFRA-387 (migration 0122): the durable included-review ->
        # founder merge-effect link and its effect index.
        ("table", "github_merge_effect_inclusions"),
        ("index", "github_merge_effect_inclusions_effect_idx"),
        # INFRA-371 correction 18656c91 P3 (migration 0123, renumbered
        # from 0122 after INFRA-387 claimed it):
        ("index", "worktree_leases_identity_pending_idx"),
        ("index", "worktree_leases_identity_pending_project_idx"),
        ("index", "subagent_packets_identity_pending_idx"),
        ("index", "subagent_packets_identity_pending_project_idx"),
        ("index", "subagent_packets_project_state_idx"),
        # Correction 97071647 (P3): a covering composite index per table
        # for the legacy claims_json conversion's own historical-
        # uniqueness lookup, plus a VIRTUAL generated
        # ``claims_worktree_pending`` column and its partial index on
        # ``work_nodes``/``work_node_bindings`` so the standalone
        # repair's third batch is an index range scan too.
        ("index", "worktree_leases_project_path_idx"),
        ("index", "subagent_packets_project_worktree_idx"),
        ("index", "work_nodes_worktree_pending_idx"),
        ("index", "work_node_bindings_worktree_pending_idx"),
        # Correction 4bb79c5b (P2): a project-keyed partial index on
        # ``work_nodes`` for the scoped third-batch select/count, plus
        # a plain (project_key, node_id) index driving the bindings
        # discovery query outside the repair's own write lock.
        ("index", "work_nodes_worktree_pending_project_idx"),
        ("index", "work_nodes_project_node_idx"),
        # Correction 3f756037 (P3): ``work_node_bindings`` now durably
        # carries its own ``project_key`` column with a matching
        # partial index, so a project-scoped binding discovery seeks
        # directly into its own pending rows instead of joining
        # through ``work_nodes``.
        ("index", "work_node_bindings_worktree_pending_project_idx"),
        # Correction 3f756037 (P2): the canonical ``checkout_key``
        # comparison column per table, plus its keyed and
        # not-yet-keyed partial indexes.
        ("index", "worktree_leases_checkout_key_idx"),
        ("index", "worktree_leases_checkout_key_pending_idx"),
        ("index", "subagent_packets_checkout_key_idx"),
        ("index", "subagent_packets_checkout_key_pending_idx"),
        # INFRA-371 correction 34c0d70b (migration 0124, Sol packet 6): the
        # indexed identity_reseeded dedupe projection, one row per
        # reseeded identity (its PRIMARY KEY is the lookup).
        ("table", "worktree_identity_reseeds"),
        # INFRA-386 (migration 0126): the cleanup request queue's own
        # partial index; its columns ALTER the pre-existing
        # ``worktree_leases``, counted in the changed set below.
        ("index", "worktree_leases_cleanup_requested_idx"),
        # Sol correction c7fe139d (migration 0127): the durable
        # invocation fence table and its two partial indexes.
        ("table", "credential_invocation_fences"),
        ("index", "credential_invocation_fences_active_alias"),
        ("index", "credential_invocation_fences_active_config_dir"),
        # INFRA-393 slice 2 (migration 0128): the durable seat-packets
        # table and its three indexes (seat/generation/state liveness,
        # session/packet lookup, and the receipt-id admission lookup).
        ("table", "seat_packets"),
        ("index", "seat_packets_seat_state_idx"),
        ("index", "seat_packets_session_idx"),
        ("index", "seat_packets_receipt_idx"),
        # INFRA-429 (migration 0130): the (event_type, aggregate_id,
        # sequence) index on ``events`` -- the only object 0130 adds.
        ("index", "events_type_aggregate_idx"),
        # INFRA-353 (migration 0132): the dashboard project registry
        # and its idempotency-keyed operation journal.
        ("table", "project_registrations"),
        ("table", "project_operations"),
        ("index", "project_operations_by_project"),
        ("table", "profile_revisions"),
        ("table", "profile_rollouts"),
        ("index", "profile_rollouts_scope"),
        ("index", "profile_rollouts_one_revert"),
        ("table", "profile_duo_pins"),
        # Correction 3e61578c packet 4: the durable no-op-apply idempotency
        # journal, added to this same (unreleased) migration 0134.
        ("table", "profile_noop_applies"),
        # INFRA-559 (migration 0136): the daemon job table.
        ("table", "background_jobs"),
    }
    # INFRA-375's own 0118 (Sol correction 558fe7f6 packet 1) also
    # cascades in from this same ``Database.open`` -- it ALTERs the
    # PRE-EXISTING ``reviews``/``wake_deliveries`` tables (both already
    # present at schema 114) to add ``custody_id``/
    # ``stack_aggregate_custody_id``, so it changes two existing objects'
    # DDL text rather than contributing a new one above. INFRA-375
    # correction da7d3bf4's own 0119 ALTERs the PRE-EXISTING
    # ``aggregate_merge_intents`` table (present since schema 112) to add
    # ``custody_id``, so it changes a third existing object's DDL text.
    # INFRA-381's own 0120 adds only the new table above, so it changes
    # no further existing object's DDL text. INFRA-386's own 0126 ALTERs
    # the PRE-EXISTING ``worktree_leases`` table (present since schema 93)
    # to add its seven request/retention columns, a fourth.
    assert {
        key for key in set(before) & set(after) if before[key] != after[key]
    } == {
        ("table", "reviews"),
        ("table", "wake_deliveries"),
        ("table", "aggregate_merge_intents"),
        ("table", "worktree_leases"),
        ("table", "subagent_packets"),
        # Correction 97071647 (P3): ``work_nodes``/``work_node_bindings``
        # both predate this baseline and gain a VIRTUAL generated
        # ``claims_worktree_pending`` column by ALTER TABLE, not a new
        # object.
        ("table", "work_nodes"),
        ("table", "work_node_bindings"),
        ("table", "channel_events"),
        ("table", "lead_intake_deliveries"),
    # INFRA-396 (migration 0129): the three lane_role CHECK constraints
    # are dropped so a ``review`` lane may exist, by SQLite table
    # rebuild -- every column, default, other CHECK, index and row is
    # preserved verbatim, so only these three pre-existing tables' DDL
    # text changes.
    ("table", "profile_leases"),
    ("table", "cmux_surface_bindings"),
    ("table", "cmux_activation_intents"),
    # INFRA-445 slice A (migration 0131): ``aggregate_pull_requests``
    # gains ``authority_kind``/``integration_seed_sha`` by ALTER, and
    # ``aggregate_stack_members`` is rebuilt to widen its ``state``
    # CHECK with 'excluded' (and to drop the dead
    # ``needs_renewed_review`` column). Both predate this baseline, so
    # only their DDL text changes.
    ("table", "aggregate_pull_requests"),
    ("table", "aggregate_stack_members"),
    # INFRA-526 (migration 0135): project_teams is rebuilt to widen its
    # state CHECK to admit builder_bound/reviewer_bound -- every column,
    # default, index and row is preserved verbatim, so only its DDL
    # text changes.
    ("table", "project_teams"),
    # INFRA-586 (migration 0139): profile_capacity_observations is
    # rebuilt to widen its source CHECK to admit usage_census and add
    # the nullable account_alias/used_percent columns -- every column,
    # other CHECK, index and row is preserved verbatim, so only its DDL
    # text changes.
    ("table", "profile_capacity_observations"),
    }


def test_a_schema_115_database_applies_0116_additively(
    tmp_path: Path,
) -> None:
    """INFRA-364: a production-shaped database at the accepted maximum
    established by INFRA-350's 0115 (``journal_identity`` /
    ``journal_prune_proofs``) upgrades to 116 with exactly one additive
    migration -- only the new ``ci_repair_custody`` table and its two
    indexes (the at-most-one-live-row-per-project partial unique index
    and the ``(project_key, pr_number)`` lookup index) appear, and no
    existing object's DDL text -- including 0115's own -- changes.

    INFRA-375's 0117 (a single nullable ``escalated_wake_merge_sha``
    column on the ALSO-new ``ci_repair_custody`` table) and INFRA-371's
    0118 both also cascade in from this same ``Database.open`` (each an
    ordinary pending migration too); 0118 adds its own nullable
    ``worktree_identity`` column to the ALREADY-existing
    ``worktree_leases``/``subagent_packets`` tables -- so those two,
    unlike 0115's and 0116's own objects, DO change DDL text in this
    same call; see ``test_a_schema_116_database_applies_0117_additively``
    and ``test_a_schema_117_database_applies_0118_additively`` below for
    the isolated single-migration proof of just 0117 and just 0118,
    staged from a database already at 116 and at 117 respectively."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 115)
    connection = sqlite3.connect(database_path)
    try:
        before = {
            (row[0], row[1]): " ".join(row[2].split())
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        assert [
            int(row["version"])
            for row in database._connection.execute(
                "SELECT version FROM schema_migrations WHERE version >= 115 "
                "ORDER BY version"
            )
        ] == _migration_versions_from(115)
        after = {
            (row["type"], row["name"]): " ".join(row["sql"].split())
            for row in database._connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        database.close()
    # 0117 (INFRA-375) also cascades in from this same ``Database.open``
    # -- an additive column on the ALSO-new ``ci_repair_custody`` table
    # below, so it contributes no further distinct object to this set;
    # see ``test_a_schema_116_database_applies_0117_additively`` below
    # for the isolated single-migration proof of just 0117, staged from
    # a database already at 116. INFRA-381's own 0120 also cascades in,
    # contributing the new ``candidate_pull_requests`` table and its
    # index, and INFRA-371's renumbered 0123 also cascades in,
    # contributing the nullable ``worktree_identity`` column and its
    # partial indexes on ``worktree_leases``/``subagent_packets``.
    assert set(after) - set(before) >= {
        ("table", "ci_repair_custody"),
        ("index", "ci_repair_custody_live_idx"),
        ("index", "ci_repair_custody_pr_idx"),
        ("table", "candidate_pull_requests"),
        ("index", "candidate_pull_requests_project_state_idx"),
        # INFRA-387 (migration 0122): the durable included-review ->
        # founder merge-effect link and its effect index.
        ("table", "github_merge_effect_inclusions"),
        ("index", "github_merge_effect_inclusions_effect_idx"),
        ("index", "worktree_leases_identity_pending_idx"),
        ("index", "worktree_leases_identity_pending_project_idx"),
        ("index", "subagent_packets_identity_pending_idx"),
        ("index", "subagent_packets_identity_pending_project_idx"),
        ("index", "subagent_packets_project_state_idx"),
        # Correction 97071647 (P3): a covering composite index per table
        # for the legacy claims_json conversion's own historical-
        # uniqueness lookup, plus a VIRTUAL generated
        # ``claims_worktree_pending`` column and its partial index on
        # ``work_nodes``/``work_node_bindings`` so the standalone
        # repair's third batch is an index range scan too.
        ("index", "worktree_leases_project_path_idx"),
        ("index", "subagent_packets_project_worktree_idx"),
        ("index", "work_nodes_worktree_pending_idx"),
        ("index", "work_node_bindings_worktree_pending_idx"),
        # Correction 4bb79c5b (P2): a project-keyed partial index on
        # ``work_nodes`` for the scoped third-batch select/count, plus
        # a plain (project_key, node_id) index driving the bindings
        # discovery query outside the repair's own write lock.
        ("index", "work_nodes_worktree_pending_project_idx"),
        ("index", "work_nodes_project_node_idx"),
        # Correction 3f756037 (P3): ``work_node_bindings`` now durably
        # carries its own ``project_key`` column with a matching
        # partial index, so a project-scoped binding discovery seeks
        # directly into its own pending rows instead of joining
        # through ``work_nodes``.
        ("index", "work_node_bindings_worktree_pending_project_idx"),
        # Correction 3f756037 (P2): the canonical ``checkout_key``
        # comparison column per table, plus its keyed and
        # not-yet-keyed partial indexes.
        ("index", "worktree_leases_checkout_key_idx"),
        ("index", "worktree_leases_checkout_key_pending_idx"),
        ("index", "subagent_packets_checkout_key_idx"),
        ("index", "subagent_packets_checkout_key_pending_idx"),
        # INFRA-371 correction 34c0d70b (migration 0124, Sol packet 6): the
        # indexed identity_reseeded dedupe projection, one row per
        # reseeded identity (its PRIMARY KEY is the lookup).
        ("table", "worktree_identity_reseeds"),
        # INFRA-386 (migration 0126): the cleanup request queue's own
        # partial index; its columns ALTER the pre-existing
        # ``worktree_leases``, counted in the changed set below.
        ("index", "worktree_leases_cleanup_requested_idx"),
        # Sol correction c7fe139d (migration 0127): the durable
        # invocation fence table and its two partial indexes.
        ("table", "credential_invocation_fences"),
        ("index", "credential_invocation_fences_active_alias"),
        ("index", "credential_invocation_fences_active_config_dir"),
        # INFRA-393 slice 2 (migration 0128): the durable seat-packets
        # table and its three indexes (seat/generation/state liveness,
        # session/packet lookup, and the receipt-id admission lookup).
        ("table", "seat_packets"),
        ("index", "seat_packets_seat_state_idx"),
        ("index", "seat_packets_session_idx"),
        ("index", "seat_packets_receipt_idx"),
        # INFRA-429 (migration 0130): the (event_type, aggregate_id,
        # sequence) index on ``events`` -- the only object 0130 adds.
        ("index", "events_type_aggregate_idx"),
        # INFRA-353 (migration 0132): the dashboard project registry
        # and its idempotency-keyed operation journal.
        ("table", "project_registrations"),
        ("table", "project_operations"),
        ("index", "project_operations_by_project"),
        ("table", "profile_revisions"),
        ("table", "profile_rollouts"),
        ("index", "profile_rollouts_scope"),
        ("index", "profile_rollouts_one_revert"),
        ("table", "profile_duo_pins"),
        # Correction 3e61578c packet 4: the durable no-op-apply idempotency
        # journal, added to this same (unreleased) migration 0134.
        ("table", "profile_noop_applies"),
        # INFRA-559 (migration 0136): the daemon job table.
        ("table", "background_jobs"),
    }
    # 0118 (INFRA-375, Sol correction 558fe7f6 packet 1) also cascades in
    # from this same ``Database.open`` -- it ALTERs the PRE-EXISTING
    # ``reviews``/``wake_deliveries`` tables (both already present at
    # schema 115), so it changes two existing objects' DDL text rather
    # than contributing a new one above. 0119 (INFRA-375 correction
    # da7d3bf4) also cascades in, ALTERing the PRE-EXISTING
    # ``aggregate_merge_intents`` table (present since schema 112).
    # INFRA-386's 0126 also ALTERs the pre-existing ``worktree_leases``.
    assert {
        key for key in set(before) & set(after) if before[key] != after[key]
    } == {
        ("table", "reviews"),
        ("table", "wake_deliveries"),
        ("table", "aggregate_merge_intents"),
        ("table", "worktree_leases"),
        ("table", "subagent_packets"),
        # Correction 97071647 (P3): ``work_nodes``/``work_node_bindings``
        # both predate this baseline and gain a VIRTUAL generated
        # ``claims_worktree_pending`` column by ALTER TABLE, not a new
        # object.
        ("table", "work_nodes"),
        ("table", "work_node_bindings"),
        ("table", "channel_events"),
        ("table", "lead_intake_deliveries"),
    # INFRA-396 (migration 0129): the three lane_role CHECK constraints
    # are dropped so a ``review`` lane may exist, by SQLite table
    # rebuild -- every column, default, other CHECK, index and row is
    # preserved verbatim, so only these three pre-existing tables' DDL
    # text changes.
    ("table", "profile_leases"),
    ("table", "cmux_surface_bindings"),
    ("table", "cmux_activation_intents"),
    # INFRA-445 slice A (migration 0131): ``aggregate_pull_requests``
    # gains ``authority_kind``/``integration_seed_sha`` by ALTER, and
    # ``aggregate_stack_members`` is rebuilt to widen its ``state``
    # CHECK with 'excluded' (and to drop the dead
    # ``needs_renewed_review`` column). Both predate this baseline, so
    # only their DDL text changes.
    ("table", "aggregate_pull_requests"),
    ("table", "aggregate_stack_members"),
    # INFRA-526 (migration 0135): project_teams is rebuilt to widen its
    # state CHECK to admit builder_bound/reviewer_bound -- every column,
    # default, index and row is preserved verbatim, so only its DDL
    # text changes.
    ("table", "project_teams"),
    # INFRA-586 (migration 0139): profile_capacity_observations is
    # rebuilt to widen its source CHECK to admit usage_census and add
    # the nullable account_alias/used_percent columns -- every column,
    # other CHECK, index and row is preserved verbatim, so only its
    # DDL text changes.
    ("table", "profile_capacity_observations"),
    }


def test_a_schema_116_database_applies_0117_additively(
    tmp_path: Path,
) -> None:
    """INFRA-375: a production-shaped database at the accepted maximum
    established by INFRA-364's 0116 (``ci_repair_custody``) upgrades to
    117 with exactly one additive migration -- a single new nullable
    ``escalated_wake_merge_sha`` column on the EXISTING
    ``ci_repair_custody`` table (no new table or index), and no other
    object's DDL text changes.

    This replaces what used to be
    ``test_a_schema_116_database_opens_with_zero_migrations_and_no_writes``:
    with 0117 now a real migration file on disk,
    :meth:`Database._apply_migrations` (which walks every unapplied
    migration file in the migrations directory, never a hardcoded
    maximum) applies it the moment a 116 database is opened, so "opens
    with zero migrations and no writes" no longer holds at 116 -- that
    no-op-reopen property belonged to 117 only until INFRA-375's own 0118
    shipped too, then 118 only until correction da7d3bf4's own 0119
    shipped, then 119 only until INFRA-381's own 0120 shipped, then 120
    only until correction af0d84c0's own 0121 shipped, then 121 only until
    INFRA-387's own 0122 shipped, then 122 only until INFRA-371's
    renumbered 0123 shipped, then 123 only until INFRA-371 correction
    34c0d70b's own 0124 shipped, then 124 only until INFRA-386's own 0126
    shipped, then 126 only until Sol correction c7fe139d's own 0127,
    INFRA-393 slice 2's own 0128 and INFRA-396's own 0129 shipped; it now
    belongs to 129, the current accepted maximum (see
    ``test_a_schema_129_database_opens_with_zero_migrations_and_no_writes``
    below), and this test takes over 116's role of proving the additive
    upgrade onto it, exactly mirroring
    ``test_a_schema_115_database_applies_0116_additively`` one version
    up."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 116)
    connection = sqlite3.connect(database_path)
    try:
        before = {
            (row[0], row[1]): " ".join(row[2].split())
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        assert [
            int(row["version"])
            for row in database._connection.execute(
                "SELECT version FROM schema_migrations WHERE version >= 116 "
                "ORDER BY version"
            )
        ] == _migration_versions_from(116)
        columns = {
            row["name"]
            for row in database._connection.execute(
                "PRAGMA table_info(ci_repair_custody)"
            )
        }
        assert "escalated_wake_merge_sha" in columns
        after = {
            (row["type"], row["name"]): " ".join(row["sql"].split())
            for row in database._connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        database.close()
    # 0118 (INFRA-375, Sol correction 558fe7f6 packet 1) also cascades in
    # from this same ``Database.open`` -- it ALTERs the PRE-EXISTING
    # ``reviews``/``wake_deliveries`` tables (unrelated to
    # ``ci_repair_custody``), so it contributes no new object above.
    # 0119 (INFRA-375 correction da7d3bf4) also cascades in, ALTERing
    # the PRE-EXISTING ``aggregate_merge_intents`` table. INFRA-381's own
    # 0120 also cascades in, contributing the new
    # ``candidate_pull_requests`` table and its index -- unrelated to
    # ``ci_repair_custody``, so it does not touch the columns asserted
    # above. INFRA-387's own 0122 also cascades in, contributing the new
    # ``github_merge_effect_inclusions`` table and its index. 0123
    # (INFRA-371, renumbered) also cascades in, adding the nullable
    # ``worktree_identity`` column and one partial index to
    # ``worktree_leases`` and ``subagent_packets`` -- new objects, so
    # they show up in ``added`` below rather than ``changed``. INFRA-386's
    # own 0126 also cascades in: one new partial index on the
    # ALSO-pre-existing ``worktree_leases``, which gains that migration's
    # columns by ALTER TABLE.
    assert set(after) - set(before) >= {
        ("table", "candidate_pull_requests"),
        ("index", "candidate_pull_requests_project_state_idx"),
        # INFRA-387 (migration 0122): the durable included-review ->
        # founder merge-effect link and its effect index.
        ("table", "github_merge_effect_inclusions"),
        ("index", "github_merge_effect_inclusions_effect_idx"),
        ("index", "worktree_leases_identity_pending_idx"),
        ("index", "worktree_leases_identity_pending_project_idx"),
        ("index", "subagent_packets_identity_pending_idx"),
        ("index", "subagent_packets_identity_pending_project_idx"),
        ("index", "subagent_packets_project_state_idx"),
        # Correction 97071647 (P3): a covering composite index per table
        # for the legacy claims_json conversion's own historical-
        # uniqueness lookup, plus a VIRTUAL generated
        # ``claims_worktree_pending`` column and its partial index on
        # ``work_nodes``/``work_node_bindings`` so the standalone
        # repair's third batch is an index range scan too.
        ("index", "worktree_leases_project_path_idx"),
        ("index", "subagent_packets_project_worktree_idx"),
        ("index", "work_nodes_worktree_pending_idx"),
        ("index", "work_node_bindings_worktree_pending_idx"),
        # Correction 4bb79c5b (P2): a project-keyed partial index on
        # ``work_nodes`` for the scoped third-batch select/count, plus
        # a plain (project_key, node_id) index driving the bindings
        # discovery query outside the repair's own write lock.
        ("index", "work_nodes_worktree_pending_project_idx"),
        ("index", "work_nodes_project_node_idx"),
        # Correction 3f756037 (P3): ``work_node_bindings`` now durably
        # carries its own ``project_key`` column with a matching
        # partial index, so a project-scoped binding discovery seeks
        # directly into its own pending rows instead of joining
        # through ``work_nodes``.
        ("index", "work_node_bindings_worktree_pending_project_idx"),
        # Correction 3f756037 (P2): the canonical ``checkout_key``
        # comparison column per table, plus its keyed and
        # not-yet-keyed partial indexes.
        ("index", "worktree_leases_checkout_key_idx"),
        ("index", "worktree_leases_checkout_key_pending_idx"),
        ("index", "subagent_packets_checkout_key_idx"),
        ("index", "subagent_packets_checkout_key_pending_idx"),
        # INFRA-371 correction 34c0d70b (migration 0124, Sol packet 6): the
        # indexed identity_reseeded dedupe projection, one row per
        # reseeded identity (its PRIMARY KEY is the lookup).
        ("table", "worktree_identity_reseeds"),
        # INFRA-386 (migration 0126): the cleanup request queue's own
        # partial index; its columns ALTER the pre-existing
        # ``worktree_leases``, counted in the changed set below.
        ("index", "worktree_leases_cleanup_requested_idx"),
        # Sol correction c7fe139d (migration 0127): the durable
        # invocation fence table and its two partial indexes.
        ("table", "credential_invocation_fences"),
        ("index", "credential_invocation_fences_active_alias"),
        ("index", "credential_invocation_fences_active_config_dir"),
        # INFRA-393 slice 2 (migration 0128): the durable seat-packets
        # table and its three indexes (seat/generation/state liveness,
        # session/packet lookup, and the receipt-id admission lookup).
        ("table", "seat_packets"),
        ("index", "seat_packets_seat_state_idx"),
        ("index", "seat_packets_session_idx"),
        ("index", "seat_packets_receipt_idx"),
        # INFRA-429 (migration 0130): the (event_type, aggregate_id,
        # sequence) index on ``events`` -- the only object 0130 adds.
        ("index", "events_type_aggregate_idx"),
        # INFRA-353 (migration 0132): the dashboard project registry
        # and its idempotency-keyed operation journal.
        ("table", "project_registrations"),
        ("table", "project_operations"),
        ("index", "project_operations_by_project"),
        ("table", "profile_revisions"),
        ("table", "profile_rollouts"),
        ("index", "profile_rollouts_scope"),
        ("index", "profile_rollouts_one_revert"),
        ("table", "profile_duo_pins"),
        # Correction 3e61578c packet 4: the durable no-op-apply idempotency
        # journal, added to this same (unreleased) migration 0134.
        ("table", "profile_noop_applies"),
        # INFRA-559 (migration 0136): the daemon job table.
        ("table", "background_jobs"),
    }
    assert {
        key for key in set(before) & set(after) if before[key] != after[key]
    } == {
        ("table", "ci_repair_custody"),
        ("table", "reviews"),
        ("table", "wake_deliveries"),
        ("table", "aggregate_merge_intents"),
        ("table", "worktree_leases"),
        ("table", "subagent_packets"),
        # Correction 97071647 (P3): ``work_nodes``/``work_node_bindings``
        # both predate this baseline and gain a VIRTUAL generated
        # ``claims_worktree_pending`` column by ALTER TABLE, not a new
        # object.
        ("table", "work_nodes"),
        ("table", "work_node_bindings"),
        ("table", "channel_events"),
        ("table", "lead_intake_deliveries"),
    # INFRA-396 (migration 0129): the three lane_role CHECK constraints
    # are dropped so a ``review`` lane may exist, by SQLite table
    # rebuild -- every column, default, other CHECK, index and row is
    # preserved verbatim, so only these three pre-existing tables' DDL
    # text changes.
    ("table", "profile_leases"),
    ("table", "cmux_surface_bindings"),
    ("table", "cmux_activation_intents"),
    # INFRA-445 slice A (migration 0131): ``aggregate_pull_requests``
    # gains ``authority_kind``/``integration_seed_sha`` by ALTER, and
    # ``aggregate_stack_members`` is rebuilt to widen its ``state``
    # CHECK with 'excluded' (and to drop the dead
    # ``needs_renewed_review`` column). Both predate this baseline, so
    # only their DDL text changes.
    ("table", "aggregate_pull_requests"),
    ("table", "aggregate_stack_members"),
    # INFRA-526 (migration 0135): project_teams is rebuilt to widen its
    # state CHECK to admit builder_bound/reviewer_bound -- every column,
    # default, index and row is preserved verbatim, so only its DDL
    # text changes.
    ("table", "project_teams"),
    # INFRA-586 (migration 0139): profile_capacity_observations is
    # rebuilt to widen its source CHECK to admit usage_census and add
    # the nullable account_alias/used_percent columns -- every column,
    # other CHECK, index and row is preserved verbatim, so only its
    # DDL text changes.
    ("table", "profile_capacity_observations"),
    }


def test_a_schema_117_database_applies_0118_additively(
    tmp_path: Path,
) -> None:
    """INFRA-375 (Sol correction 558fe7f6 packet 1): a production-shaped
    database at the accepted maximum established by INFRA-375's own 0117
    (``escalated_wake_merge_sha`` on ``ci_repair_custody``) upgrades to
    118 with exactly one additive migration -- two single nullable
    columns, ``custody_id`` on the EXISTING ``reviews`` table and
    ``stack_aggregate_custody_id`` on the EXISTING ``wake_deliveries``
    table (no new table or index), and no other object's DDL text
    changes. This mirrors ``test_a_schema_116_database_applies_0117_additively``
    one version up."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 117)
    connection = sqlite3.connect(database_path)
    try:
        before = {
            (row[0], row[1]): " ".join(row[2].split())
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        assert [
            int(row["version"])
            for row in database._connection.execute(
                "SELECT version FROM schema_migrations WHERE version >= 117 "
                "ORDER BY version"
            )
        ] == _migration_versions_from(117)
        review_columns = {
            row["name"]
            for row in database._connection.execute("PRAGMA table_info(reviews)")
        }
        wake_columns = {
            row["name"]
            for row in database._connection.execute(
                "PRAGMA table_info(wake_deliveries)"
            )
        }
        assert "custody_id" in review_columns
        assert "stack_aggregate_custody_id" in wake_columns
        after = {
            (row["type"], row["name"]): " ".join(row["sql"].split())
            for row in database._connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        database.close()
    # INFRA-375 correction da7d3bf4's own 0119 also cascades in from this
    # same ``Database.open`` -- it ALTERs the PRE-EXISTING
    # ``aggregate_merge_intents`` table (present since schema 112) to add
    # ``custody_id``, so it changes a third existing object's DDL text
    # rather than contributing a new one above. INFRA-381's own 0120 also
    # cascades in, contributing the new ``candidate_pull_requests`` table
    # and its index. INFRA-371's renumbered 0123 also cascades in,
    # adding the nullable ``worktree_identity`` column and one new
    # partial index to ``worktree_leases`` and ``subagent_packets``.
    # and its index. INFRA-387's own 0122 also cascades in: the new
    # ``github_merge_effect_inclusions`` table and its effect index.
    # INFRA-386's own 0126 also cascades in: one new partial index on the
    # ALSO-pre-existing ``worktree_leases`` table, whose own new columns
    # make it a fourth changed existing object.
    assert set(after) - set(before) >= {
        ("table", "candidate_pull_requests"),
        ("index", "candidate_pull_requests_project_state_idx"),
        # INFRA-387 (migration 0122): the durable included-review ->
        # founder merge-effect link and its effect index.
        ("table", "github_merge_effect_inclusions"),
        ("index", "github_merge_effect_inclusions_effect_idx"),
        ("index", "worktree_leases_identity_pending_idx"),
        ("index", "worktree_leases_identity_pending_project_idx"),
        ("index", "subagent_packets_identity_pending_idx"),
        ("index", "subagent_packets_identity_pending_project_idx"),
        ("index", "subagent_packets_project_state_idx"),
        # Correction 97071647 (P3): a covering composite index per table
        # for the legacy claims_json conversion's own historical-
        # uniqueness lookup, plus a VIRTUAL generated
        # ``claims_worktree_pending`` column and its partial index on
        # ``work_nodes``/``work_node_bindings`` so the standalone
        # repair's third batch is an index range scan too.
        ("index", "worktree_leases_project_path_idx"),
        ("index", "subagent_packets_project_worktree_idx"),
        ("index", "work_nodes_worktree_pending_idx"),
        ("index", "work_node_bindings_worktree_pending_idx"),
        # Correction 4bb79c5b (P2): a project-keyed partial index on
        # ``work_nodes`` for the scoped third-batch select/count, plus
        # a plain (project_key, node_id) index driving the bindings
        # discovery query outside the repair's own write lock.
        ("index", "work_nodes_worktree_pending_project_idx"),
        ("index", "work_nodes_project_node_idx"),
        # Correction 3f756037 (P3): ``work_node_bindings`` now durably
        # carries its own ``project_key`` column with a matching
        # partial index, so a project-scoped binding discovery seeks
        # directly into its own pending rows instead of joining
        # through ``work_nodes``.
        ("index", "work_node_bindings_worktree_pending_project_idx"),
        # Correction 3f756037 (P2): the canonical ``checkout_key``
        # comparison column per table, plus its keyed and
        # not-yet-keyed partial indexes.
        ("index", "worktree_leases_checkout_key_idx"),
        ("index", "worktree_leases_checkout_key_pending_idx"),
        ("index", "subagent_packets_checkout_key_idx"),
        ("index", "subagent_packets_checkout_key_pending_idx"),
        # INFRA-371 correction 34c0d70b (migration 0124, Sol packet 6): the
        # indexed identity_reseeded dedupe projection, one row per
        # reseeded identity (its PRIMARY KEY is the lookup).
        ("table", "worktree_identity_reseeds"),
        # INFRA-386 (migration 0126): the cleanup request queue's own
        # partial index; its columns ALTER the pre-existing
        # ``worktree_leases``, counted in the changed set below.
        ("index", "worktree_leases_cleanup_requested_idx"),
        # Sol correction c7fe139d (migration 0127): the durable
        # invocation fence table and its two partial indexes.
        ("table", "credential_invocation_fences"),
        ("index", "credential_invocation_fences_active_alias"),
        ("index", "credential_invocation_fences_active_config_dir"),
        # INFRA-393 slice 2 (migration 0128): the durable seat-packets
        # table and its three indexes (seat/generation/state liveness,
        # session/packet lookup, and the receipt-id admission lookup).
        ("table", "seat_packets"),
        ("index", "seat_packets_seat_state_idx"),
        ("index", "seat_packets_session_idx"),
        ("index", "seat_packets_receipt_idx"),
        # INFRA-429 (migration 0130): the (event_type, aggregate_id,
        # sequence) index on ``events`` -- the only object 0130 adds.
        ("index", "events_type_aggregate_idx"),
        # INFRA-353 (migration 0132): the dashboard project registry
        # and its idempotency-keyed operation journal.
        ("table", "project_registrations"),
        ("table", "project_operations"),
        ("index", "project_operations_by_project"),
        ("table", "profile_revisions"),
        ("table", "profile_rollouts"),
        ("index", "profile_rollouts_scope"),
        ("index", "profile_rollouts_one_revert"),
        ("table", "profile_duo_pins"),
        # Correction 3e61578c packet 4: the durable no-op-apply idempotency
        # journal, added to this same (unreleased) migration 0134.
        ("table", "profile_noop_applies"),
        # INFRA-559 (migration 0136): the daemon job table.
        ("table", "background_jobs"),
    }
    assert {
        key for key in set(before) & set(after) if before[key] != after[key]
    } == {
        ("table", "reviews"),
        ("table", "wake_deliveries"),
        ("table", "aggregate_merge_intents"),
        ("table", "worktree_leases"),
        ("table", "subagent_packets"),
        # Correction 97071647 (P3): ``work_nodes``/``work_node_bindings``
        # both predate this baseline and gain a VIRTUAL generated
        # ``claims_worktree_pending`` column by ALTER TABLE, not a new
        # object.
        ("table", "work_nodes"),
        ("table", "work_node_bindings"),
        ("table", "channel_events"),
        ("table", "lead_intake_deliveries"),
    # INFRA-396 (migration 0129): the three lane_role CHECK constraints
    # are dropped so a ``review`` lane may exist, by SQLite table
    # rebuild -- every column, default, other CHECK, index and row is
    # preserved verbatim, so only these three pre-existing tables' DDL
    # text changes.
    ("table", "profile_leases"),
    ("table", "cmux_surface_bindings"),
    ("table", "cmux_activation_intents"),
    # INFRA-445 slice A (migration 0131): ``aggregate_pull_requests``
    # gains ``authority_kind``/``integration_seed_sha`` by ALTER, and
    # ``aggregate_stack_members`` is rebuilt to widen its ``state``
    # CHECK with 'excluded' (and to drop the dead
    # ``needs_renewed_review`` column). Both predate this baseline, so
    # only their DDL text changes.
    ("table", "aggregate_pull_requests"),
    ("table", "aggregate_stack_members"),
    # INFRA-526 (migration 0135): project_teams is rebuilt to widen its
    # state CHECK to admit builder_bound/reviewer_bound -- every column,
    # default, index and row is preserved verbatim, so only its DDL
    # text changes.
    ("table", "project_teams"),
    # INFRA-586 (migration 0139): profile_capacity_observations is
    # rebuilt to widen its source CHECK to admit usage_census and add
    # the nullable account_alias/used_percent columns -- every column,
    # other CHECK, index and row is preserved verbatim, so only its
    # DDL text changes.
    ("table", "profile_capacity_observations"),
    }


def test_a_schema_118_database_applies_0119_additively(
    tmp_path: Path,
) -> None:
    """INFRA-375 correction da7d3bf4: a production-shaped database at the
    accepted maximum established by INFRA-375's own 0118 (``custody_id``
    on ``reviews``, ``stack_aggregate_custody_id`` on ``wake_deliveries``)
    upgrades to 119 with exactly one additive migration -- a single
    nullable ``custody_id`` column on the EXISTING ``aggregate_merge_intents``
    table (no new table or index), and no other object's DDL text
    changes. This mirrors ``test_a_schema_117_database_applies_0118_additively``
    one version up: the durable repair-custody attempt identity a
    ``ci-repair-merged`` landing authorization is now proven against, in
    addition to founding review/candidate/head/revision identity."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 118)
    connection = sqlite3.connect(database_path)
    try:
        before = {
            (row[0], row[1]): " ".join(row[2].split())
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        assert [
            int(row["version"])
            for row in database._connection.execute(
                "SELECT version FROM schema_migrations WHERE version >= 118 "
                "ORDER BY version"
            )
        ] == _migration_versions_from(118)
        intent_columns = {
            row["name"]
            for row in database._connection.execute(
                "PRAGMA table_info(aggregate_merge_intents)"
            )
        }
        assert "custody_id" in intent_columns
        after = {
            (row["type"], row["name"]): " ".join(row["sql"].split())
            for row in database._connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        database.close()
    # INFRA-381's own 0120 also cascades in from this same
    # ``Database.open`` -- unrelated to ``aggregate_merge_intents``, it
    # contributes the new ``candidate_pull_requests`` table and its
    # index. INFRA-371's renumbered 0123 also cascades in from this same
    # ``Database.open``, adding the nullable ``worktree_identity`` column
    # and one new partial index to ``worktree_leases`` and
    # ``subagent_packets``.
    # index. INFRA-387's own 0122 also cascades in: the new
    # ``github_merge_effect_inclusions`` table and its effect index.
    # INFRA-386's own 0126 also cascades in from this same
    # ``Database.open`` -- one new partial index on the ALSO-pre-existing
    # ``worktree_leases`` table, whose own new columns make it a second
    # changed existing object.
    assert set(after) - set(before) >= {
        ("table", "candidate_pull_requests"),
        ("index", "candidate_pull_requests_project_state_idx"),
        # INFRA-387 (migration 0122): the durable included-review ->
        # founder merge-effect link and its effect index.
        ("table", "github_merge_effect_inclusions"),
        ("index", "github_merge_effect_inclusions_effect_idx"),
        ("index", "worktree_leases_identity_pending_idx"),
        ("index", "worktree_leases_identity_pending_project_idx"),
        ("index", "subagent_packets_identity_pending_idx"),
        ("index", "subagent_packets_identity_pending_project_idx"),
        ("index", "subagent_packets_project_state_idx"),
        # Correction 97071647 (P3): a covering composite index per table
        # for the legacy claims_json conversion's own historical-
        # uniqueness lookup, plus a VIRTUAL generated
        # ``claims_worktree_pending`` column and its partial index on
        # ``work_nodes``/``work_node_bindings`` so the standalone
        # repair's third batch is an index range scan too.
        ("index", "worktree_leases_project_path_idx"),
        ("index", "subagent_packets_project_worktree_idx"),
        ("index", "work_nodes_worktree_pending_idx"),
        ("index", "work_node_bindings_worktree_pending_idx"),
        # Correction 4bb79c5b (P2): a project-keyed partial index on
        # ``work_nodes`` for the scoped third-batch select/count, plus
        # a plain (project_key, node_id) index driving the bindings
        # discovery query outside the repair's own write lock.
        ("index", "work_nodes_worktree_pending_project_idx"),
        ("index", "work_nodes_project_node_idx"),
        # Correction 3f756037 (P3): ``work_node_bindings`` now durably
        # carries its own ``project_key`` column with a matching
        # partial index, so a project-scoped binding discovery seeks
        # directly into its own pending rows instead of joining
        # through ``work_nodes``.
        ("index", "work_node_bindings_worktree_pending_project_idx"),
        # Correction 3f756037 (P2): the canonical ``checkout_key``
        # comparison column per table, plus its keyed and
        # not-yet-keyed partial indexes.
        ("index", "worktree_leases_checkout_key_idx"),
        ("index", "worktree_leases_checkout_key_pending_idx"),
        ("index", "subagent_packets_checkout_key_idx"),
        ("index", "subagent_packets_checkout_key_pending_idx"),
        # INFRA-371 correction 34c0d70b (migration 0124, Sol packet 6): the
        # indexed identity_reseeded dedupe projection, one row per
        # reseeded identity (its PRIMARY KEY is the lookup).
        ("table", "worktree_identity_reseeds"),
        # INFRA-386 (migration 0126): the cleanup request queue's own
        # partial index; its columns ALTER the pre-existing
        # ``worktree_leases``, counted in the changed set below.
        ("index", "worktree_leases_cleanup_requested_idx"),
        # Sol correction c7fe139d (migration 0127): the durable
        # invocation fence table and its two partial indexes.
        ("table", "credential_invocation_fences"),
        ("index", "credential_invocation_fences_active_alias"),
        ("index", "credential_invocation_fences_active_config_dir"),
        # INFRA-393 slice 2 (migration 0128): the durable seat-packets
        # table and its three indexes (seat/generation/state liveness,
        # session/packet lookup, and the receipt-id admission lookup).
        ("table", "seat_packets"),
        ("index", "seat_packets_seat_state_idx"),
        ("index", "seat_packets_session_idx"),
        ("index", "seat_packets_receipt_idx"),
        # INFRA-429 (migration 0130): the (event_type, aggregate_id,
        # sequence) index on ``events`` -- the only object 0130 adds.
        ("index", "events_type_aggregate_idx"),
        # INFRA-353 (migration 0132): the dashboard project registry
        # and its idempotency-keyed operation journal.
        ("table", "project_registrations"),
        ("table", "project_operations"),
        ("index", "project_operations_by_project"),
        ("table", "profile_revisions"),
        ("table", "profile_rollouts"),
        ("index", "profile_rollouts_scope"),
        ("index", "profile_rollouts_one_revert"),
        ("table", "profile_duo_pins"),
        # Correction 3e61578c packet 4: the durable no-op-apply idempotency
        # journal, added to this same (unreleased) migration 0134.
        ("table", "profile_noop_applies"),
        # INFRA-559 (migration 0136): the daemon job table.
        ("table", "background_jobs"),
    }
    assert {
        key for key in set(before) & set(after) if before[key] != after[key]
    } == {
        ("table", "aggregate_merge_intents"),
        ("table", "worktree_leases"),
        ("table", "subagent_packets"),
        # Correction 97071647 (P3): ``work_nodes``/``work_node_bindings``
        # both predate this baseline and gain a VIRTUAL generated
        # ``claims_worktree_pending`` column by ALTER TABLE, not a new
        # object.
        ("table", "work_nodes"),
        ("table", "work_node_bindings"),
        ("table", "channel_events"),
        ("table", "lead_intake_deliveries"),
    # INFRA-396 (migration 0129): the three lane_role CHECK constraints
    # are dropped so a ``review`` lane may exist, by SQLite table
    # rebuild -- every column, default, other CHECK, index and row is
    # preserved verbatim, so only these three pre-existing tables' DDL
    # text changes.
    ("table", "profile_leases"),
    ("table", "cmux_surface_bindings"),
    ("table", "cmux_activation_intents"),
    # INFRA-445 slice A (migration 0131): ``aggregate_pull_requests``
    # gains ``authority_kind``/``integration_seed_sha`` by ALTER, and
    # ``aggregate_stack_members`` is rebuilt to widen its ``state``
    # CHECK with 'excluded' (and to drop the dead
    # ``needs_renewed_review`` column). Both predate this baseline, so
    # only their DDL text changes.
    ("table", "aggregate_pull_requests"),
    ("table", "aggregate_stack_members"),
    # INFRA-526 (migration 0135): project_teams is rebuilt to widen its
    # state CHECK to admit builder_bound/reviewer_bound -- every column,
    # default, index and row is preserved verbatim, so only its DDL
    # text changes.
    ("table", "project_teams"),
    # INFRA-586 (migration 0139): profile_capacity_observations is
    # rebuilt to widen its source CHECK to admit usage_census and add
    # the nullable account_alias/used_percent columns -- every column,
    # other CHECK, index and row is preserved verbatim, so only its
    # DDL text changes.
    ("table", "profile_capacity_observations"),
    }


def test_a_schema_119_database_applies_0120_additively(
    tmp_path: Path,
) -> None:
    """INFRA-381: a production-shaped database at the accepted maximum
    established by correction da7d3bf4's own 0119 (``custody_id`` on
    ``aggregate_merge_intents``) upgrades to 120 with exactly one
    additive migration -- the new ``candidate_pull_requests`` table (the
    durable per-candidate GitHub pull-request publication journal) and
    its ``(project_key, state)`` lookup index, and no existing object's
    DDL text changes. This mirrors
    ``test_a_schema_118_database_applies_0119_additively`` one version
    up. Correction af0d84c0's own 0121 (the custody-upgrade rebuild of
    that same table), INFRA-387's own 0122 (the new
    ``github_merge_effect_inclusions`` table), and INFRA-371's renumbered
    0123 (the nullable ``worktree_identity`` column and its partial
    indexes on ``worktree_leases``/``subagent_packets``), correction
    34c0d70b's own 0124 (the ``worktree_identity_reseeds`` reseed-dedupe
    projection), and INFRA-386's own 0126 (the worktree cleanup request
    queue) all cascade in from this same ``Database.open`` too, since
    nothing bounds the upgrade to a single version."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 119)
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO worktree_leases(lease_id, project_key, issue_id, "
            "repo_path, path, branch, remote, state, acquired_at, updated_at) "
            "VALUES ('old', 'demo', 'ENG-1', '/repo', '/repo/lane', 'b', 'origin', "
            "'active', 't', 't')"
        )
        connection.commit()
        before = {
            (row[0], row[1]): " ".join(row[2].split())
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        assert [
            int(row["version"])
            for row in database._connection.execute(
                "SELECT version FROM schema_migrations WHERE version >= 119 "
                "ORDER BY version"
            )
        ] == _migration_versions_from(119)
        columns = {
            row["name"]
            for row in database._connection.execute(
                "PRAGMA table_info(candidate_pull_requests)"
            )
        }
        assert "publication_id" in columns
        assert "claim_token" in columns
        for table in ("worktree_leases", "subagent_packets"):
            assert _columns(database, table).count("worktree_identity") == 1
        assert database.scalar(
            "SELECT worktree_identity FROM worktree_leases WHERE lease_id = 'old'"
        ) is None
        after = {
            (row["type"], row["name"]): " ".join(row["sql"].split())
            for row in database._connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        database.close()
    assert set(after) - set(before) >= {
        ("table", "candidate_pull_requests"),
        ("index", "candidate_pull_requests_project_state_idx"),
        # INFRA-387 (migration 0122): the durable included-review ->
        # founder merge-effect link and its effect index.
        ("table", "github_merge_effect_inclusions"),
        ("index", "github_merge_effect_inclusions_effect_idx"),
        ("index", "worktree_leases_identity_pending_idx"),
        ("index", "worktree_leases_identity_pending_project_idx"),
        ("index", "subagent_packets_identity_pending_idx"),
        ("index", "subagent_packets_identity_pending_project_idx"),
        ("index", "subagent_packets_project_state_idx"),
        # Correction 97071647 (P3): a covering composite index per table
        # for the legacy claims_json conversion's own historical-
        # uniqueness lookup, plus a VIRTUAL generated
        # ``claims_worktree_pending`` column and its partial index on
        # ``work_nodes``/``work_node_bindings`` so the standalone
        # repair's third batch is an index range scan too.
        ("index", "worktree_leases_project_path_idx"),
        ("index", "subagent_packets_project_worktree_idx"),
        ("index", "work_nodes_worktree_pending_idx"),
        ("index", "work_node_bindings_worktree_pending_idx"),
        # Correction 4bb79c5b (P2): a project-keyed partial index on
        # ``work_nodes`` for the scoped third-batch select/count, plus
        # a plain (project_key, node_id) index driving the bindings
        # discovery query outside the repair's own write lock.
        ("index", "work_nodes_worktree_pending_project_idx"),
        ("index", "work_nodes_project_node_idx"),
        # Correction 3f756037 (P3): ``work_node_bindings`` now durably
        # carries its own ``project_key`` column with a matching
        # partial index, so a project-scoped binding discovery seeks
        # directly into its own pending rows instead of joining
        # through ``work_nodes``.
        ("index", "work_node_bindings_worktree_pending_project_idx"),
        # Correction 3f756037 (P2): the canonical ``checkout_key``
        # comparison column per table, plus its keyed and
        # not-yet-keyed partial indexes.
        ("index", "worktree_leases_checkout_key_idx"),
        ("index", "worktree_leases_checkout_key_pending_idx"),
        ("index", "subagent_packets_checkout_key_idx"),
        ("index", "subagent_packets_checkout_key_pending_idx"),
        # INFRA-371 correction 34c0d70b (migration 0124, Sol packet 6): the
        # indexed identity_reseeded dedupe projection, one row per
        # reseeded identity (its PRIMARY KEY is the lookup).
        ("table", "worktree_identity_reseeds"),
        # INFRA-386 (migration 0126): the cleanup request queue's own
        # partial index; its columns ALTER the pre-existing
        # ``worktree_leases``, counted in the changed set below.
        ("index", "worktree_leases_cleanup_requested_idx"),
        # Sol correction c7fe139d (migration 0127): the durable
        # invocation fence table and its two partial indexes.
        ("table", "credential_invocation_fences"),
        ("index", "credential_invocation_fences_active_alias"),
        ("index", "credential_invocation_fences_active_config_dir"),
        # INFRA-393 slice 2 (migration 0128): the durable seat-packets
        # table and its three indexes (seat/generation/state liveness,
        # session/packet lookup, and the receipt-id admission lookup).
        ("table", "seat_packets"),
        ("index", "seat_packets_seat_state_idx"),
        ("index", "seat_packets_session_idx"),
        ("index", "seat_packets_receipt_idx"),
        # INFRA-429 (migration 0130): the (event_type, aggregate_id,
        # sequence) index on ``events`` -- the only object 0130 adds.
        ("index", "events_type_aggregate_idx"),
        # INFRA-353 (migration 0132): the dashboard project registry
        # and its idempotency-keyed operation journal.
        ("table", "project_registrations"),
        ("table", "project_operations"),
        ("index", "project_operations_by_project"),
        ("table", "profile_revisions"),
        ("table", "profile_rollouts"),
        ("index", "profile_rollouts_scope"),
        ("index", "profile_rollouts_one_revert"),
        ("table", "profile_duo_pins"),
        # Correction 3e61578c packet 4: the durable no-op-apply idempotency
        # journal, added to this same (unreleased) migration 0134.
        ("table", "profile_noop_applies"),
        # INFRA-559 (migration 0136): the daemon job table.
        ("table", "background_jobs"),
    }
    assert {
        key for key in set(before) & set(after) if before[key] != after[key]
    } == {
        ("table", "worktree_leases"),
        ("table", "subagent_packets"),
        ("table", "work_nodes"),
        ("table", "work_node_bindings"),
        ("table", "channel_events"),
        ("table", "lead_intake_deliveries"),
    # INFRA-396 (migration 0129): the three lane_role CHECK constraints
    # are dropped so a ``review`` lane may exist, by SQLite table
    # rebuild -- every column, default, other CHECK, index and row is
    # preserved verbatim, so only these three pre-existing tables' DDL
    # text changes.
    ("table", "profile_leases"),
    ("table", "cmux_surface_bindings"),
    ("table", "cmux_activation_intents"),
    # INFRA-445 slice A (migration 0131): ``aggregate_pull_requests``
    # gains ``authority_kind``/``integration_seed_sha`` by ALTER, and
    # ``aggregate_stack_members`` is rebuilt to widen its ``state``
    # CHECK with 'excluded' (and to drop the dead
    # ``needs_renewed_review`` column). Both predate this baseline, so
    # only their DDL text changes.
    ("table", "aggregate_pull_requests"),
    ("table", "aggregate_stack_members"),
    # INFRA-526 (migration 0135): project_teams is rebuilt to widen its
    # state CHECK to admit builder_bound/reviewer_bound -- every column,
    # default, index and row is preserved verbatim, so only its DDL
    # text changes.
    ("table", "project_teams"),
    # INFRA-586 (migration 0139): profile_capacity_observations is
    # rebuilt to widen its source CHECK to admit usage_census and add
    # the nullable account_alias/used_percent columns -- every column,
    # other CHECK, index and row is preserved verbatim, so only its
    # DDL text changes.
    ("table", "profile_capacity_observations"),
    }


def test_a_schema_121_database_applies_0122_additively(
    tmp_path: Path,
) -> None:
    """INFRA-387: a production-shaped database at the accepted maximum
    established by correction af0d84c0's own 0121 upgrades to 122 with
    exactly one additive migration -- the new
    ``github_merge_effect_inclusions`` table (the durable included-review
    -> founder merge-effect link) and its ``effect_id`` index, and no
    existing object's DDL text changes. This mirrors
    ``test_a_schema_119_database_applies_0120_additively`` two versions
    up. INFRA-371's renumbered 0123 (the nullable ``worktree_identity``
    column and its partial indexes on ``worktree_leases``/
    ``subagent_packets``), INFRA-371 correction 34c0d70b's own 0124 (the
    ``worktree_identity_reseeds`` reseed-dedupe projection), INFRA-385's
    own 0126 (the worktree cleanup request queue) all also cascade in
    from this same ``Database.open`` too, since nothing bounds the
    upgrade to a single version."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 121)
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO worktree_leases(lease_id, project_key, issue_id, "
            "repo_path, path, branch, remote, state, acquired_at, updated_at) "
            "VALUES ('old', 'demo', 'ENG-1', '/repo', '/repo/lane', 'b', 'origin', "
            "'active', 't', 't')"
        )
        connection.commit()
        before = {
            (row[0], row[1]): " ".join(row[2].split())
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        assert [
            int(row["version"])
            for row in database._connection.execute(
                "SELECT version FROM schema_migrations WHERE version >= 121 "
                "ORDER BY version"
            )
        ] == _migration_versions_from(121)
        columns = {
            row["name"]
            for row in database._connection.execute(
                "PRAGMA table_info(github_merge_effect_inclusions)"
            )
        }
        assert {"included_effect_id", "review_id", "effect_id", "merge_sha"} <= columns
        for table in ("worktree_leases", "subagent_packets"):
            assert _columns(database, table).count("worktree_identity") == 1
        assert database.scalar(
            "SELECT worktree_identity FROM worktree_leases WHERE lease_id = 'old'"
        ) is None
        after = {
            (row["type"], row["name"]): " ".join(row["sql"].split())
            for row in database._connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        database.close()
    assert set(after) - set(before) >= {
        ("table", "github_merge_effect_inclusions"),
        ("index", "github_merge_effect_inclusions_effect_idx"),
        # INFRA-371 correction 18656c91 P3 (migration 0123, renumbered
        # from 0122 after INFRA-387 claimed it):
        ("index", "worktree_leases_identity_pending_idx"),
        ("index", "worktree_leases_identity_pending_project_idx"),
        ("index", "subagent_packets_identity_pending_idx"),
        ("index", "subagent_packets_identity_pending_project_idx"),
        ("index", "subagent_packets_project_state_idx"),
        # Correction 97071647 (P3): a covering composite index per table
        # for the legacy claims_json conversion's own historical-
        # uniqueness lookup, plus a VIRTUAL generated
        # ``claims_worktree_pending`` column and its partial index on
        # ``work_nodes``/``work_node_bindings`` so the standalone
        # repair's third batch is an index range scan too.
        ("index", "worktree_leases_project_path_idx"),
        ("index", "subagent_packets_project_worktree_idx"),
        ("index", "work_nodes_worktree_pending_idx"),
        ("index", "work_node_bindings_worktree_pending_idx"),
        # Correction 4bb79c5b (P2): a project-keyed partial index on
        # ``work_nodes`` for the scoped third-batch select/count, plus
        # a plain (project_key, node_id) index driving the bindings
        # discovery query outside the repair's own write lock.
        ("index", "work_nodes_worktree_pending_project_idx"),
        ("index", "work_nodes_project_node_idx"),
        # Correction 3f756037 (P3): ``work_node_bindings`` now durably
        # carries its own ``project_key`` column with a matching
        # partial index, so a project-scoped binding discovery seeks
        # directly into its own pending rows instead of joining
        # through ``work_nodes``.
        ("index", "work_node_bindings_worktree_pending_project_idx"),
        # Correction 3f756037 (P2): the canonical ``checkout_key``
        # comparison column per table, plus its keyed and
        # not-yet-keyed partial indexes.
        ("index", "worktree_leases_checkout_key_idx"),
        ("index", "worktree_leases_checkout_key_pending_idx"),
        ("index", "subagent_packets_checkout_key_idx"),
        ("index", "subagent_packets_checkout_key_pending_idx"),
        # INFRA-371 correction 34c0d70b (migration 0124, Sol packet 6): the
        # indexed identity_reseeded dedupe projection, one row per
        # reseeded identity (its PRIMARY KEY is the lookup).
        ("table", "worktree_identity_reseeds"),
        # INFRA-386 (migration 0126): the cleanup request queue's own
        # partial index; its columns ALTER the pre-existing
        # ``worktree_leases``, counted in the changed set below.
        ("index", "worktree_leases_cleanup_requested_idx"),
        # Sol correction c7fe139d (migration 0127): the durable
        # invocation fence table and its two partial indexes.
        ("table", "credential_invocation_fences"),
        ("index", "credential_invocation_fences_active_alias"),
        ("index", "credential_invocation_fences_active_config_dir"),
        # INFRA-393 slice 2 (migration 0128): the durable seat-packets
        # table and its three indexes (seat/generation/state liveness,
        # session/packet lookup, and the receipt-id admission lookup).
        ("table", "seat_packets"),
        ("index", "seat_packets_seat_state_idx"),
        ("index", "seat_packets_session_idx"),
        ("index", "seat_packets_receipt_idx"),
        # INFRA-429 (migration 0130): the (event_type, aggregate_id,
        # sequence) index on ``events`` -- the only object 0130 adds.
        ("index", "events_type_aggregate_idx"),
        # INFRA-353 (migration 0132): the dashboard project registry
        # and its idempotency-keyed operation journal.
        ("table", "project_registrations"),
        ("table", "project_operations"),
        ("index", "project_operations_by_project"),
        ("table", "profile_revisions"),
        ("table", "profile_rollouts"),
        ("index", "profile_rollouts_scope"),
        ("index", "profile_rollouts_one_revert"),
        ("table", "profile_duo_pins"),
        # Correction 3e61578c packet 4: the durable no-op-apply idempotency
        # journal, added to this same (unreleased) migration 0134.
        ("table", "profile_noop_applies"),
        # INFRA-559 (migration 0136): the daemon job table.
        ("table", "background_jobs"),
    }
    assert {
        key for key in set(before) & set(after) if before[key] != after[key]
    } == {
        ("table", "worktree_leases"),
        ("table", "subagent_packets"),
        ("table", "work_nodes"),
        ("table", "work_node_bindings"),
        ("table", "channel_events"),
        ("table", "lead_intake_deliveries"),
    # INFRA-396 (migration 0129): the three lane_role CHECK constraints
    # are dropped so a ``review`` lane may exist, by SQLite table
    # rebuild -- every column, default, other CHECK, index and row is
    # preserved verbatim, so only these three pre-existing tables' DDL
    # text changes.
    ("table", "profile_leases"),
    ("table", "cmux_surface_bindings"),
    ("table", "cmux_activation_intents"),
    # INFRA-445 slice A (migration 0131): ``aggregate_pull_requests``
    # gains ``authority_kind``/``integration_seed_sha`` by ALTER, and
    # ``aggregate_stack_members`` is rebuilt to widen its ``state``
    # CHECK with 'excluded' (and to drop the dead
    # ``needs_renewed_review`` column). Both predate this baseline, so
    # only their DDL text changes.
    ("table", "aggregate_pull_requests"),
    ("table", "aggregate_stack_members"),
    # INFRA-526 (migration 0135): project_teams is rebuilt to widen its
    # state CHECK to admit builder_bound/reviewer_bound -- every column,
    # default, index and row is preserved verbatim, so only its DDL
    # text changes.
    ("table", "project_teams"),
    # INFRA-586 (migration 0139): profile_capacity_observations is
    # rebuilt to widen its source CHECK to admit usage_census and add
    # the nullable account_alias/used_percent columns -- every column,
    # other CHECK, index and row is preserved verbatim, so only its
    # DDL text changes.
    ("table", "profile_capacity_observations"),
    }


def test_a_schema_122_database_applies_0123_additively(
    tmp_path: Path,
) -> None:
    """INFRA-371 correction db630835 (migration renumbered to 0123 at
    integration with INFRA-387's own 0122): a production-shaped database
    at the accepted maximum established by INFRA-387's own 0122 (the new
    ``github_merge_effect_inclusions`` table) upgrades to 123 with
    exactly one additive migration -- a nullable ``worktree_identity
    TEXT`` column on ``worktree_leases`` and on ``subagent_packets``,
    PLUS one new partial index per table (correction 18656c91 P3:
    ``worktree_identity IS NULL``, so a bounded backfill/repair batch's
    ``SELECT ... LIMIT`` is an index range scan, never a full table scan)
    -- no other DDL change, every existing row untouched (its new column
    NULL, the compatibility backfill's "pre-correction row" marker).

    This replaces what used to be
    ``test_a_schema_122_database_opens_with_zero_migrations_and_no_writes``:
    with 0123 now a real migration file on disk (renumbered off of 0122
    once INFRA-387 claimed that number first), "opens with zero
    migrations and no writes" no longer holds at 122. INFRA-371
    correction 34c0d70b's own 0124, INFRA-386's own 0126, Sol correction
    c7fe139d's own 0127, INFRA-393 slice 2's own 0128 and INFRA-396's own
    0129 all also cascade in from this same ``Database.open``, so the
    no-op-reopen property moves all the way to 129, the current accepted
    maximum (see
    ``test_a_schema_129_database_opens_with_zero_migrations_and_no_writes``
    below), and this test takes over 122's role of proving the additive
    upgrade onto it."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 122)
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO worktree_leases(lease_id, project_key, issue_id, "
            "repo_path, path, branch, remote, state, acquired_at, updated_at) "
            "VALUES ('old', 'demo', 'ENG-1', '/repo', '/repo/lane', 'b', 'origin', "
            "'active', 't', 't')"
        )
        connection.commit()
        before = {
            (row[0], row[1]): " ".join(row[2].split())
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        assert [
            int(row["version"])
            for row in database._connection.execute(
                "SELECT version FROM schema_migrations WHERE version >= 122 "
                "ORDER BY version"
            )
        ] == _migration_versions_from(122)
        after = {
            (row["type"], row["name"]): " ".join(row["sql"].split())
            for row in database._connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
        for table in ("worktree_leases", "subagent_packets"):
            assert _columns(database, table).count("worktree_identity") == 1
        assert database.scalar(
            "SELECT worktree_identity FROM worktree_leases WHERE lease_id = 'old'"
        ) is None
    finally:
        database.close()
    assert set(after) - set(before) >= {
        ("index", "worktree_leases_identity_pending_idx"),
        ("index", "worktree_leases_identity_pending_project_idx"),
        ("index", "subagent_packets_identity_pending_idx"),
        ("index", "subagent_packets_identity_pending_project_idx"),
        ("index", "subagent_packets_project_state_idx"),
        # Correction 97071647 (P3): a covering composite index per table
        # for the legacy claims_json conversion's own historical-
        # uniqueness lookup, plus a VIRTUAL generated
        # ``claims_worktree_pending`` column and its partial index on
        # ``work_nodes``/``work_node_bindings`` so the standalone
        # repair's third batch is an index range scan too.
        ("index", "worktree_leases_project_path_idx"),
        ("index", "subagent_packets_project_worktree_idx"),
        ("index", "work_nodes_worktree_pending_idx"),
        ("index", "work_node_bindings_worktree_pending_idx"),
        # Correction 4bb79c5b (P2): a project-keyed partial index on
        # ``work_nodes`` for the scoped third-batch select/count, plus
        # a plain (project_key, node_id) index driving the bindings
        # discovery query outside the repair's own write lock.
        ("index", "work_nodes_worktree_pending_project_idx"),
        ("index", "work_nodes_project_node_idx"),
        # Correction 3f756037 (P3): ``work_node_bindings`` now durably
        # carries its own ``project_key`` column with a matching
        # partial index, so a project-scoped binding discovery seeks
        # directly into its own pending rows instead of joining
        # through ``work_nodes``.
        ("index", "work_node_bindings_worktree_pending_project_idx"),
        # Correction 3f756037 (P2): the canonical ``checkout_key``
        # comparison column per table, plus its keyed and
        # not-yet-keyed partial indexes.
        ("index", "worktree_leases_checkout_key_idx"),
        ("index", "worktree_leases_checkout_key_pending_idx"),
        ("index", "subagent_packets_checkout_key_idx"),
        ("index", "subagent_packets_checkout_key_pending_idx"),
        # INFRA-371 correction 34c0d70b (migration 0124, Sol packet 6): the
        # indexed identity_reseeded dedupe projection, one row per
        # reseeded identity (its PRIMARY KEY is the lookup).
        ("table", "worktree_identity_reseeds"),
        # INFRA-386 (migration 0126): the cleanup request queue's own
        # partial index; its columns ALTER the pre-existing
        # ``worktree_leases``, counted in the changed set below.
        ("index", "worktree_leases_cleanup_requested_idx"),
        # Sol correction c7fe139d (migration 0127): the durable
        # invocation fence table and its two partial indexes.
        ("table", "credential_invocation_fences"),
        ("index", "credential_invocation_fences_active_alias"),
        ("index", "credential_invocation_fences_active_config_dir"),
        # INFRA-393 slice 2 (migration 0128): the durable seat-packets
        # table and its three indexes (seat/generation/state liveness,
        # session/packet lookup, and the receipt-id admission lookup).
        ("table", "seat_packets"),
        ("index", "seat_packets_seat_state_idx"),
        ("index", "seat_packets_session_idx"),
        ("index", "seat_packets_receipt_idx"),
        # INFRA-429 (migration 0130): the (event_type, aggregate_id,
        # sequence) index on ``events`` -- the only object 0130 adds.
        ("index", "events_type_aggregate_idx"),
        # INFRA-353 (migration 0132): the dashboard project registry
        # and its idempotency-keyed operation journal.
        ("table", "project_registrations"),
        ("table", "project_operations"),
        ("index", "project_operations_by_project"),
        ("table", "profile_revisions"),
        ("table", "profile_rollouts"),
        ("index", "profile_rollouts_scope"),
        ("index", "profile_rollouts_one_revert"),
        ("table", "profile_duo_pins"),
        # Correction 3e61578c packet 4: the durable no-op-apply idempotency
        # journal, added to this same (unreleased) migration 0134.
        ("table", "profile_noop_applies"),
        # INFRA-559 (migration 0136): the daemon job table.
        ("table", "background_jobs"),
    }
    assert {
        key for key in set(before) & set(after) if before[key] != after[key]
    } == {
        ("table", "worktree_leases"),
        ("table", "subagent_packets"),
        ("table", "work_nodes"),
        ("table", "work_node_bindings"),
        ("table", "channel_events"),
        ("table", "lead_intake_deliveries"),
    # INFRA-396 (migration 0129): the three lane_role CHECK constraints
    # are dropped so a ``review`` lane may exist, by SQLite table
    # rebuild -- every column, default, other CHECK, index and row is
    # preserved verbatim, so only these three pre-existing tables' DDL
    # text changes.
    ("table", "profile_leases"),
    ("table", "cmux_surface_bindings"),
    ("table", "cmux_activation_intents"),
    # INFRA-445 slice A (migration 0131): ``aggregate_pull_requests``
    # gains ``authority_kind``/``integration_seed_sha`` by ALTER, and
    # ``aggregate_stack_members`` is rebuilt to widen its ``state``
    # CHECK with 'excluded' (and to drop the dead
    # ``needs_renewed_review`` column). Both predate this baseline, so
    # only their DDL text changes.
    ("table", "aggregate_pull_requests"),
    ("table", "aggregate_stack_members"),
    # INFRA-526 (migration 0135): project_teams is rebuilt to widen its
    # state CHECK to admit builder_bound/reviewer_bound -- every column,
    # default, index and row is preserved verbatim, so only its DDL
    # text changes.
    ("table", "project_teams"),
    # INFRA-586 (migration 0139): profile_capacity_observations is
    # rebuilt to widen its source CHECK to admit usage_census and add
    # the nullable account_alias/used_percent columns -- every column,
    # other CHECK, index and row is preserved verbatim, so only its
    # DDL text changes.
    ("table", "profile_capacity_observations"),
    }


def test_a_schema_126_database_applies_0127_additively(
    tmp_path: Path,
) -> None:
    """Sol correction c7fe139d (migration 0127, renumbered past
    INFRA-386's 0126): a production-shaped database at the prior accepted
    maximum -- INFRA-386's own 0126 (the worktree cleanup request queue
    on ``worktree_leases``), which landed on top of INFRA-371 correction
    34c0d70b's 0124 once the two branches were integrated --
    upgrades to 127 with exactly one additive migration -- the new
    ``credential_invocation_fences`` table (the durable invocation fence
    every Hermes-side identity writer checks before reassigning an alias
    binding or a config-directory fingerprint a native
    credential-renewal invocation was validated against) and its two
    partial indexes -- no other DDL change, nothing existing rewritten.

    This replaces what used to be
    ``test_a_schema_126_database_opens_with_zero_migrations_and_no_writes``
    (itself the successor of the 124 one): with 0127 now a real migration
    file on disk, "opens with zero migrations and no writes" no longer
    holds at 126 -- that no-op-reopen property moved to 127, then to 128
    with INFRA-393's 0128, to 129 with INFRA-396's 0129, to 130 with
    INFRA-429's 0130, and to 131 with INFRA-445 slice A's 0131, the
    accepted maximum (see
    ``test_a_schema_131_database_opens_with_zero_migrations_and_no_writes``
    below), and this test takes over 126's role of proving the additive
    upgrade onto it."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 126)
    connection = sqlite3.connect(database_path)
    try:
        before = {
            (row[0], row[1]): " ".join(row[2].split())
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
        before_ledger = connection.execute(
            "SELECT version, applied_at FROM schema_migrations ORDER BY version"
        ).fetchall()
    finally:
        connection.close()

    # 0127 is applied ALONE, verbatim: with INFRA-393's 0128 on disk,
    # ``Database.open`` would run both, and this test is about 0127 only
    # (``test_migration_0128_...`` below proves the open from 124).
    migration = next(
        Path(hermes_orchestrator.db.__file__)
        .with_name("migrations")
        .glob("0127_*.sql")
    )
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        connection.executescript(migration.read_text(encoding="utf-8"))
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        # 0127 only CREATEs (a table and two partial indexes) plus its
        # own ledger INSERT -- the single write ``total_changes`` counts.
        assert connection.total_changes == 1
        assert [
            int(row["version"])
            for row in connection.execute(
                "SELECT version FROM schema_migrations WHERE version >= 124 "
                "ORDER BY version"
            )
        ] == [124, 126, 127]
        after = {
            (row["type"], row["name"]): " ".join(row["sql"].split())
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
        after_ledger = [
            tuple(row)
            for row in connection.execute(
                "SELECT version, applied_at FROM schema_migrations "
                "ORDER BY version"
            )
        ]
        assert {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE tbl_name = "
                "'credential_invocation_fences' AND name NOT LIKE 'sqlite_%'"
            )
        } == {
            "credential_invocation_fences",
            "credential_invocation_fences_active_alias",
            "credential_invocation_fences_active_config_dir",
        }
    finally:
        connection.close()
    assert set(after) - set(before) >= {
        ("table", "credential_invocation_fences"),
        ("index", "credential_invocation_fences_active_alias"),
        ("index", "credential_invocation_fences_active_config_dir"),
    }
    assert after_ledger[:-1] == before_ledger
    assert after_ledger[-1][0] == 127


def test_migration_0128_creates_seat_packets_and_admits_harness_packet_ready(
    tmp_path: Path,
) -> None:
    """INFRA-393 slice 2: a database left at the former accepted maximum
    (124, INFRA-371 correction 34c0d70b's own ``worktree_identity_reseeds``)
    upgrades additively through 0128 -- the new ``seat_packets`` table
    (with its three indexes) appears, and ``channel_events``/
    ``lead_intake_deliveries`` are rebuilt (a SQLite table rebuild, so
    their DDL text changes even though every row they held is preserved)
    to widen their ``kind`` CHECK to admit ``HARNESS_PACKET_READY`` --
    deliberately the operator's corrected system name (Harness, not
    Hermes), alongside the four untouched legacy ``HERMES_`` kinds."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 124)
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO channel_events(event_id, kind, packet_id, cell_id, "
            "session_id, state, attempts, created_at, updated_at) VALUES "
            "('evt-pre128', 'HERMES_WORK_READY', ?, 'cell-1', "
            "'sess-1', 'pending', 0, '2026-09-20T00:00:00+00:00', "
            "'2026-09-20T00:00:00+00:00')",
            ("a" * 32,),
        )
        connection.commit()
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        # INFRA-386's own 0126 and Sol correction c7fe139d's 0127 both
        # apply in the same open -- the runner applies the versions
        # present, set-wise (0125 is a permanent gap).
        assert [
            int(row["version"])
            for row in database.execute(
                "SELECT version FROM schema_migrations WHERE version >= 124 "
                "ORDER BY version"
            ).fetchall()
        ] == _migration_versions_from(124)
        assert database.scalar(
            "SELECT count(*) FROM sqlite_master WHERE type = 'table' "
            "AND name = 'seat_packets'"
        ) == 1
        index_names = {
            str(row["name"])
            for row in database.execute(
                "SELECT name FROM sqlite_master WHERE tbl_name = 'seat_packets' "
                "AND type = 'index' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        assert index_names == {
            "seat_packets_seat_state_idx",
            "seat_packets_session_idx",
            "seat_packets_receipt_idx",
        }
        # The pre-128 row survives the rebuild verbatim.
        assert database.scalar(
            "SELECT state FROM channel_events WHERE event_id = 'evt-pre128'"
        ) == "pending"

        # The rebuilt CHECK admits the new kind (with its own, independent
        # seat_packets row to satisfy no foreign key -- there is none, but
        # a durable packet_id is still exactly 32 hex).
        with database.transaction() as write:
            write.execute(
                "INSERT INTO seat_packets(packet_id, packet_type, "
                "project_key, role, seat_id, seat_generation, session_id, "
                "subject_ref, dispatch_key, body, body_sha256, state, "
                "created_at) VALUES (?, 'review', 'demo', 'merger', "
                "'cell-1', 1, 'sess-1', 'demo/merger/cell-1@1:sess-1', "
                "'dispatch-1', 'body', 'sha', 'published', "
                "'2026-09-20T00:00:00+00:00')",
                ("b" * 32,),
            )
            write.execute(
                "INSERT INTO channel_events(event_id, kind, packet_id, "
                "cell_id, session_id, state, attempts, created_at, "
                "updated_at) VALUES ('evt-harness', 'HARNESS_PACKET_READY', "
                "?, 'cell-1', 'sess-1', 'pending', 0, "
                "'2026-09-20T00:00:00+00:00', '2026-09-20T00:00:00+00:00')",
                ("b" * 32,),
            )
            write.execute(
                "INSERT INTO lead_intake_deliveries(delivery_id, kind, "
                "packet_id, cell_id, session_id, surface_uuid, state, "
                "attempts, claimed_at, updated_at) VALUES ('di-harness', "
                "'HARNESS_PACKET_READY', ?, 'cell-1', 'sess-1', 'surf-1', "
                "'claimed', 0, '2026-09-20T00:00:00+00:00', "
                "'2026-09-20T00:00:00+00:00')",
                ("b" * 32,),
            )

        # The rebuilt CHECK still rejects an unknown kind -- zero writes,
        # both tables.
        with (
            pytest.raises(sqlite3.IntegrityError),
            database.transaction() as write,
        ):
            write.execute(
                "INSERT INTO channel_events(event_id, kind, packet_id, "
                "cell_id, session_id, state, attempts, created_at, "
                "updated_at) VALUES ('evt-bogus', 'BOGUS_KIND', ?, "
                "'cell-1', 'sess-1', 'pending', 0, "
                "'2026-09-20T00:00:00+00:00', '2026-09-20T00:00:00+00:00')",
                ("c" * 32,),
            )
        assert (
            database.scalar(
                "SELECT count(*) FROM channel_events WHERE event_id = 'evt-bogus'"
            )
            == 0
        )
        with (
            pytest.raises(sqlite3.IntegrityError),
            database.transaction() as write,
        ):
            write.execute(
                "INSERT INTO lead_intake_deliveries(delivery_id, kind, "
                "packet_id, cell_id, session_id, surface_uuid, state, "
                "attempts, claimed_at, updated_at) VALUES ('di-bogus', "
                "'BOGUS_KIND', ?, 'cell-1', 'sess-1', 'surf-1', 'claimed', "
                "0, '2026-09-20T00:00:00+00:00', '2026-09-20T00:00:00+00:00')",
                ("c" * 32,),
            )
        assert (
            database.scalar(
                "SELECT count(*) FROM lead_intake_deliveries "
                "WHERE delivery_id = 'di-bogus'"
            )
            == 0
        )
    finally:
        database.close()


def test_a_main_lineage_130_database_applies_0126_additively(
    tmp_path: Path,
) -> None:
    """INFRA-386 merges AFTER Sol correction c7fe139d's 0127, INFRA-393
    slice 2's 0128, INFRA-396's 0129, INFRA-429's 0130 and INFRA-445
    slice A's 0131: a live database carrying every shipped migration BUT
    this lane's own 0126 -- ..., 124, 127, 128, 129, 130, 131 -- is
    exactly what tracking main leaves behind when this lane lands last.
    (0125 was INFRA-385's relocation-claim migration; that lane's
    correction deleted it, so 0125 is a PERMANENT gap in the lineage,
    never a pending version.)
    The runner applies every migration file whose version is not yet
    recorded (never only ``version > max``), so such a database takes
    exactly one migration --
    the lower-numbered 0126 -- additively: the seven nullable/defaulted
    cleanup-request and retention columns on ``worktree_leases`` and
    their partial index, one ledger row, nothing else rewritten, and
    ``schema_version()`` still 131. This takes over the additive-upgrade
    half of the lane's former schema-126 pin (its no-op-reopen half is
    ``test_a_schema_131_database_opens_with_zero_migrations_and_no_writes``
    below)."""

    migrations = Path(hermes_orchestrator.db.__file__).with_name("migrations")
    database_path = tmp_path / "state.db"
    connection = sqlite3.connect(database_path)
    try:
        for migration_path in sorted(migrations.glob("[0-9][0-9][0-9][0-9]_*.sql")):
            if migration_path.name.startswith("0126_"):
                continue
            connection.executescript(migration_path.read_text(encoding="utf-8"))
        before = {
            (row[0], row[1]): " ".join(row[2].split())
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
        before_ledger = connection.execute(
            "SELECT version, applied_at FROM schema_migrations ORDER BY version"
        ).fetchall()
        # This test deliberately skips 0126, so it checks a historical state
        # where only 0125 and 0126 are missing. The last rows should be the
        # versions from 124 onwards (excluding 125 and 126), dynamically sized.
        expected_versions = [v for v in _migration_versions_from(124) if v != 126]
        tail = [row[0] for row in before_ledger][-len(expected_versions):]
        assert tail == expected_versions
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        # 0126 only ALTERs and CREATEs an index; its own ledger INSERT is
        # the single write ``total_changes`` counts.
        assert database._connection.total_changes == 1
        after = {
            (row["type"], row["name"]): " ".join(row["sql"].split())
            for row in database._connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
        after_ledger = [
            tuple(row)
            for row in database._connection.execute(
                "SELECT version, applied_at FROM schema_migrations "
                "ORDER BY version"
            )
        ]
    finally:
        database.close()
    assert set(after) - set(before) >= {
        ("index", "worktree_leases_cleanup_requested_idx"),
    }
    assert {
        key for key in set(before) & set(after) if before[key] != after[key]
    } == {("table", "worktree_leases")}
    assert [row[0] for row in after_ledger][-12:] == _migration_versions_from(124)[-12:]
    assert [row for row in after_ledger if row[0] != 126] == [
        tuple(row) for row in before_ledger
    ]

    reopened = Database.open(database_path)
    try:
        assert reopened.schema_version() == CURRENT_SCHEMA
        assert reopened._connection.total_changes == 0
    finally:
        reopened.close()


def test_a_schema_131_database_opens_with_zero_migrations_and_no_writes(
    tmp_path: Path,
) -> None:
    """A production-shaped database already at the accepted maximum opens
    with no migration and no write of any kind: the ledger, schema, and
    ``total_changes`` are exactly as found. Sol correction c7fe139d's own
    0127 (the ``credential_invocation_fences`` table) moved the accepted
    maximum this proves against from 124 to 127, INFRA-393 slice 2's
    0128 (the durable ``seat_packets`` table and the ``channel_events``/
    ``lead_intake_deliveries`` CHECK widening for ``HARNESS_PACKET_READY``)
    moved it to 128, INFRA-396's 0129 (dropping the ``lane_role`` CHECK
    constraints so a ``review`` lane may exist) moved it to 129,
    INFRA-429's 0130 (the ``events_type_aggregate_idx`` index) moved it
    to 130, and INFRA-445 slice A's 0131 (the integration authority
    columns and the ``aggregate_stack_members`` rebuild) moves it to
    131. INFRA-386's own 0126 (the worktree cleanup request queue and
    the retention evidence columns on ``worktree_leases``) merges after
    0127/0128/0129/0130 and so sits BELOW that maximum; the runner
    applies every version not yet recorded rather than only
    ``version > max``, so this test -- staged through 131 -- includes it,
    and it subsumes this lane's former
    ``test_a_schema_126_database_opens_with_zero_migrations_and_no_writes``.
    0125 is a permanent gap (INFRA-385's correction deleted it). The
    no-op-reopen property itself is unchanged."""

    database_path = tmp_path / "state.db"
    # INFRA-353's 0132 (``project_registrations``/``project_operations``)
    # moved the accepted maximum to 132, and INFRA-352's 0133 (the
    # ``work_nodes`` task plan columns) moved it to 133, INFRA-513's
    # 0134 (instance profile revisions/rollouts) moved it to 134, and
    # INFRA-526's 0135 (project_teams rebuild widening the ``state``
    # CHECK to admit ``builder_bound``/``reviewer_bound``) moved it to
    # 135, and INFRA-559's 0136 (``background_jobs``) moves it to 136.
    # Apply through current schema to avoid breakage when new migrations are added.
    _apply_through(database_path, CURRENT_SCHEMA)
    connection = sqlite3.connect(database_path)
    try:
        before_schema = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        before_ledger = connection.execute(
            "SELECT version, applied_at FROM schema_migrations ORDER BY version"
        ).fetchall()
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database._connection.total_changes == 0
        assert [
            tuple(row)
            for row in database._connection.execute(
                "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
            )
        ] == before_schema
        assert [
            tuple(row)
            for row in database._connection.execute(
                "SELECT version, applied_at FROM schema_migrations "
                "ORDER BY version"
            )
        ] == before_ledger
    finally:
        database.close()


def test_a_fresh_database_open_close_reopen_preserves_ci_repair_custody_shape(
    tmp_path: Path,
) -> None:
    """Compat pin (schema 123, this main -- INFRA-381's own additive
    ``candidate_pull_requests`` table moved the accepted maximum here
    from correction da7d3bf4's own 119, correction af0d84c0's own 0121
    (custody rebuild) moved it to 121, INFRA-387's own 0122 (the new
    ``github_merge_effect_inclusions`` table) moved it to 122, and
    INFRA-371's renumbered 0123 moved it to 123): building a database
    from NOTHING through the normal application path -- ``Database.open``
    on a path that does not yet exist, which runs every migration through
    0123 in file order via :meth:`Database._apply_migrations` -- then
    closing and reopening with ``Database.open`` again converges cleanly
    a second time: ``schema_version()`` reads 123 both times, no
    exception is raised on the reopen (the reopen's own snapshot in
    :meth:`Database._applied_versions` already lists every version
    through 123, so the loop at db.py:486 (``if version not in
    applied``) finds nothing left to run), and the ``ci_repair_custody``
    table's and both its indexes' ``sqlite_master`` DDL text is
    byte-identical before and after the reopen -- the reopen writes
    nothing to this table's shape, exactly as it writes nothing to any
    other already-applied migration's shape (0123 does not touch
    ``ci_repair_custody`` at all)."""

    database_path = tmp_path / "state.db"

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        before = {
            (row["type"], row["name"]): " ".join(row["sql"].split())
            for row in database._connection.execute(
                "SELECT type, name, sql FROM sqlite_master "
                "WHERE name IN "
                "('ci_repair_custody', 'ci_repair_custody_live_idx', "
                "'ci_repair_custody_pr_idx')"
            )
        }
    finally:
        database.close()

    assert set(before) == {
        ("table", "ci_repair_custody"),
        ("index", "ci_repair_custody_live_idx"),
        ("index", "ci_repair_custody_pr_idx"),
    }

    reopened = Database.open(database_path)
    try:
        assert reopened.schema_version() == CURRENT_SCHEMA
        assert reopened._connection.total_changes == 0
        after = {
            (row["type"], row["name"]): " ".join(row["sql"].split())
            for row in reopened._connection.execute(
                "SELECT type, name, sql FROM sqlite_master "
                "WHERE name IN "
                "('ci_repair_custody', 'ci_repair_custody_live_idx', "
                "'ci_repair_custody_pr_idx')"
            )
        }
    finally:
        reopened.close()

    assert after == before


def test_a_schema_115_database_with_0116_applied_manually_converges_on_reopen(
    tmp_path: Path,
) -> None:
    """Compat pin (schema 123, this main -- INFRA-381's own additive
    ``candidate_pull_requests`` table moved the accepted maximum here
    from INFRA-364's 116, correction af0d84c0's own 0121 (custody
    rebuild) moved it to 121, INFRA-387's own 0122 (the new
    ``github_merge_effect_inclusions`` table) moved it to 122, and
    INFRA-371's renumbered 0123 moved it to 123): reproduces the
    LIVE database's own history, not a ``Database.open``-driven upgrade --
    an operator migrated a schema-115 database to 116 by running the
    ``0116_ci_repair_custody.sql`` file's contents directly (exactly the
    bytes this main now carries, md5 8ee1aade865917a7a17cf686840976cf),
    the same way ``_apply_through`` below stages every other version:
    raw ``sqlite3`` ``executescript``, not the application. That file's
    own last statement is ``INSERT INTO schema_migrations(version,
    applied_at) VALUES (116, ...)`` (its ``BEGIN IMMEDIATE``/``COMMIT``
    make the whole script one transaction), so the manual run leaves
    ``schema_migrations`` already carrying a version-116 row -- identical
    to what ``Database._apply_migrations`` itself would have committed.

    A subsequent ``Database.open`` must converge without error and
    without a duplicate-table failure. It does, and not through the
    migration's ``IF NOT EXISTS`` race tolerance (db.py's convergence
    handler at line 499 only catches ``sqlite3.IntegrityError`` naming
    ``schema_migrations.version`` from a script THIS PROCESS ran): the
    manual run already leaves version 116 in
    :meth:`Database._applied_versions`'s snapshot, so ``_apply_migrations``'s
    loop (db.py:486, ``if version not in applied``) finds 116 already
    applied and never re-runs the migration script at all -- no DDL
    statement, guarded or not, executes a second time. The version-116
    custody-lineage recovery step
    (:meth:`Database._recover_custody_lineage_recorded_as_116`) runs
    first and only reads, since the journal objects are already
    present from ``_apply_through(database_path, 115)`` and the manually
    applied custody table matches the pinned 116 fingerprint exactly --
    the escalated column does not exist yet at that point. INFRA-375's
    0118, correction da7d3bf4's own 0119, INFRA-381's own 0120,
    correction af0d84c0's own 0121, INFRA-387's own 0122 and INFRA-371's
    renumbered 0123 are still unapplied on this database, though, so the
    loop then takes 0117 the ordinary way: a single additive ``ALTER
    TABLE ci_repair_custody ADD COLUMN escalated_wake_merge_sha`` plus
    its own ledger row, then 0118 and 0119 each add their own unrelated
    column and ledger row, INFRA-381's own 0120 adds the unrelated new
    ``candidate_pull_requests`` table, correction af0d84c0's own 0121
    rebuilds that same table, INFRA-387's own 0122 adds the unrelated new
    ``github_merge_effect_inclusions`` table, and INFRA-371's renumbered
    0123 adds the unrelated nullable ``worktree_identity`` column and its
    partial indexes, all written on this same ``Database.open`` call.
    The ``ci_repair_custody`` table therefore gains that column (its two
    indexes are untouched) and the database ends at 123, not a
    zero-write 116."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 115)

    migration_116 = (
        Path(hermes_orchestrator.db.__file__)
        .with_name("migrations")
        / "0116_ci_repair_custody.sql"
    )
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(migration_116.read_text(encoding="utf-8"))
        assert connection.execute(
            "SELECT count(*) FROM schema_migrations WHERE version = 116"
        ).fetchone()[0] == 1
        before = {
            (row[0], row[1]): " ".join(row[2].split())
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master "
                "WHERE name IN "
                "('ci_repair_custody', 'ci_repair_custody_live_idx', "
                "'ci_repair_custody_pr_idx')"
            )
        }
    finally:
        connection.close()

    assert set(before) == {
        ("table", "ci_repair_custody"),
        ("index", "ci_repair_custody_live_idx"),
        ("index", "ci_repair_custody_pr_idx"),
    }

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        assert database.scalar(
            "SELECT count(*) FROM schema_migrations WHERE version = 116"
        ) == 1
        assert database.scalar(
            "SELECT count(*) FROM schema_migrations WHERE version = 117"
        ) == 1
        assert database.scalar(
            "SELECT count(*) FROM schema_migrations WHERE version = 118"
        ) == 1
        assert database.scalar(
            "SELECT count(*) FROM schema_migrations WHERE version = 119"
        ) == 1
        assert database.scalar(
            "SELECT count(*) FROM schema_migrations WHERE version = 120"
        ) == 1
        assert database.scalar(
            "SELECT count(*) FROM schema_migrations WHERE version = 121"
        ) == 1
        assert database.scalar(
            "SELECT count(*) FROM schema_migrations WHERE version = 122"
        ) == 1
        assert database.scalar(
            "SELECT count(*) FROM schema_migrations WHERE version = 123"
        ) == 1
        columns = {
            row["name"]
            for row in database._connection.execute(
                "PRAGMA table_info(ci_repair_custody)"
            )
        }
        assert "escalated_wake_merge_sha" in columns
        after = {
            (row["type"], row["name"]): " ".join(row["sql"].split())
            for row in database._connection.execute(
                "SELECT type, name, sql FROM sqlite_master "
                "WHERE name IN "
                "('ci_repair_custody', 'ci_repair_custody_live_idx', "
                "'ci_repair_custody_pr_idx')"
            )
        }
    finally:
        database.close()

    # 0117's additive column changes only the table's own DDL text; both
    # indexes -- untouched by an ``ADD COLUMN`` -- stay byte-identical to
    # what the manual 116 run created. 0118, 0119 and 0120 never touch
    # ``ci_repair_custody`` at all.
    assert {key for key in before if key[0] == "index"} == {
        key for key in after if key[0] == "index"
    }
    assert {key: after[key] for key in after if key[0] == "index"} == {
        key: before[key] for key in before if key[0] == "index"
    }
    assert (
        after[("table", "ci_repair_custody")]
        != before[("table", "ci_repair_custody")]
    )


def test_migration_0115_journal_identity_is_minted_once_and_never_by_application(
    tmp_path: Path,
) -> None:
    """INFRA-350 (migration 0115): ``journal_identity`` holds exactly one
    durable row, minted ONLY by the migration itself
    (``journal_id = lower(hex(randomblob(16)))``, ``signing_key =
    lower(hex(randomblob(32)))``, correction 56b3ed15's HMAC signing
    secret), never by application code -- which only ever reads it --
    preserved byte-for-byte across ordinary events, a close/reopen, and
    a second, independent run of the migration's own idempotent
    statements. Correction 56b3ed15's sibling ``journal_prune_proofs``
    table (reverting f73d2036's own ``journal_prune_set``) exists from
    the same migration and is EMPTY at migration -- only
    ``ChannelRetention.sweep`` ever writes to it, never the migration
    itself."""

    database_path = tmp_path / "state.db"
    database = Database.open(database_path)
    try:
        rows = database.execute(
            "SELECT journal_id, signing_key, created_at FROM journal_identity"
        ).fetchall()
        assert len(rows) == 1
        journal_id = str(rows[0]["journal_id"])
        signing_key = str(rows[0]["signing_key"])
        created_at = str(rows[0]["created_at"])
        assert len(journal_id) == 32
        assert journal_id == journal_id.lower()
        int(journal_id, 16)  # exactly 32 lowercase hex characters
        assert len(signing_key) == 64
        assert signing_key == signing_key.lower()
        int(signing_key, 16)  # exactly 64 lowercase hex characters
        assert signing_key != journal_id
        assert created_at  # a non-empty durable timestamp

        # ``journal_prune_proofs`` exists (migration 0115, correction
        # 56b3ed15, reverting f73d2036's own ``journal_prune_set``) and
        # is EMPTY at migration -- it is populated only by
        # ``ChannelRetention.sweep``, never by the migration itself.
        assert (
            database.scalar(
                "SELECT count(*) FROM sqlite_master WHERE type = 'table' "
                "AND name = 'journal_prune_proofs'"
            )
            == 1
        )
        assert database.scalar("SELECT count(*) FROM journal_prune_proofs") == 0

        # Preserved across an ordinary application write (an event) in
        # the SAME database.
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO events(event_id, occurred_at, event_type, "
                "aggregate_type, aggregate_id, correlation_id, actor, "
                "payload_json) VALUES ('evt-journal-identity-1', ?, "
                "'test.event', 'test', 'agg-1', NULL, 'test', '{}')",
                (created_at,),
            )
        after_events = database.execute(
            "SELECT journal_id, signing_key, created_at FROM journal_identity"
        ).fetchall()
        assert len(after_events) == 1
        assert str(after_events[0]["journal_id"]) == journal_id
        assert str(after_events[0]["signing_key"]) == signing_key
        assert str(after_events[0]["created_at"]) == created_at
    finally:
        database.close()

    # Preserved across a close/reopen -- ``Database.open`` re-applies
    # nothing once already at the accepted maximum.
    reopened = Database.open(database_path)
    try:
        rows = reopened.execute(
            "SELECT journal_id, signing_key, created_at FROM journal_identity"
        ).fetchall()
        assert len(rows) == 1
        assert str(rows[0]["journal_id"]) == journal_id
        assert str(rows[0]["signing_key"]) == signing_key
        assert str(rows[0]["created_at"]) == created_at
    finally:
        reopened.close()

    # Preserved across a SECOND, independent run of the migration's own
    # FULL script -- reproducing exactly the "loser re-runs after the
    # winner already committed" recovery
    # ``Database._apply_migrations`` performs (db.py ~444-500; see
    # ``test_concurrent_opens_converge_on_one_migration_0123_commit``
    # (renamed at integration with INFRA-364's renumbered 0116, then
    # retargeted again at INFRA-375's 0117, then again at INFRA-375's own
    # 0118, then again at correction da7d3bf4's own 0119, then again at
    # INFRA-381's own 0120, then again at correction af0d84c0's own 0121,
    # then again at INFRA-387's own 0122, then again at INFRA-371's own
    # migration renumbered to 0123) for the threaded version of this
    # same race). ``INSERT OR
    # IGNORE
    # ... randomblob(16)`` is NOT idempotent taken in isolation -- a
    # replayed insert mints a FRESH random value that never collides
    # with the already-committed row, so it is not ignored on its own.
    # Its idempotency comes entirely from running inside the SAME
    # transaction as the migration's own trailing
    # ``schema_migrations`` insert: that insert collides (version 115
    # already recorded) and raises, and the whole transaction --
    # including the just-inserted duplicate ``journal_identity`` row --
    # rolls back together. Proving that requires replaying the WHOLE
    # script, not just its ``journal_identity`` statements.
    migration_path = (
        Path(hermes_orchestrator.db.__file__).with_name("migrations")
        / "0115_journal_identity.sql"
    )
    raw_connection = sqlite3.connect(database_path)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="schema_migrations"):
            raw_connection.executescript(
                migration_path.read_text(encoding="utf-8")
            )
        raw_connection.execute("ROLLBACK")
        rows = raw_connection.execute(
            "SELECT journal_id, signing_key, created_at FROM journal_identity"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0][0] == journal_id
        assert rows[0][1] == signing_key
        assert rows[0][2] == created_at
    finally:
        raw_connection.close()

    # Never inserted by application code: no ``.py`` file in this
    # checkout's ``src`` mentions both ``journal_identity`` and
    # ``insert`` on the same line -- the migration is the SOLE writer,
    # and application code (``remote/views.py``'s ``_journal_identity``)
    # only ever reads the row.
    src_root = Path(hermes_orchestrator.db.__file__).resolve().parents[1]
    offending = [
        python_path
        for python_path in src_root.rglob("*.py")
        for line in python_path.read_text(encoding="utf-8").splitlines()
        if "journal_identity" in line and "insert" in line.lower()
    ]
    assert offending == []


def test_migration_0107_backfills_attempt_one_from_existing_provenance(
    tmp_path: Path,
) -> None:
    """Sol correction e64b01cc: migration 0107 originally created
    ``candidate_provenance_attempts`` empty, with no backfill from the
    pre-existing ``candidate_provenance`` rows it is meant to extend --
    on an upgraded (not freshly bootstrapped) production database, a
    canonical row captured before 107 produced zero attempt rows,
    contradicting ``RolePackageStore.attempts``' guarantee that the
    original capture is attempt one. A pre-0107 database seeded with an
    existing ``candidate_provenance`` row must see it recovered as
    ``attempts()``'s first entry as soon as 107 applies -- before any
    retry -- and a fresh retry afterward must append rather than
    rewrite it."""

    from datetime import UTC, datetime

    from hermes_orchestrator.role_packages import RolePackageStore

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 106)
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO candidate_provenance("
            "project_key, issue_id, candidate_sha, event_id, "
            "implementer_seat_id, implementer_generation, "
            "implementer_package_hash, merger_thread_id, merger_generation, "
            "merger_package_hash, software_revision, policy_hash, "
            "experiment_id, variant_id, capture_state, captured_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "demo",
                "INFRA-1",
                "a" * 40,
                "evt-original",
                "cell-1",
                1,
                None,
                "thr_sol",
                1,
                None,
                "c90655a",
                "policy-1",
                "exp-1",
                "variant-a",
                "partial",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        connection.commit()
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        # The backfilled row lands with the ORIGINAL captured_at as its
        # recorded_at -- it is attempt one, not a fabricated "now".
        assert database.scalar(
            "SELECT count(*) FROM candidate_provenance_attempts "
            "WHERE project_key = 'demo' AND issue_id = 'INFRA-1' "
            "AND candidate_sha = ?",
            ("a" * 40,),
        ) == 1

        store = RolePackageStore(
            database, now=lambda: datetime(2026, 9, 15, tzinfo=UTC)
        )
        attempts = store.attempts("a" * 40, "demo", "INFRA-1")
        assert [attempt.event_id for attempt in attempts] == ["evt-original"]
        assert attempts[0].software_revision == "c90655a"
        assert attempts[0].recorded_at == "2026-01-01T00:00:00+00:00"

        # A fresh same-sha, same-implementer retry appends -- it never
        # rewrites the backfilled original.
        store.record_provenance(
            candidate_sha="a" * 40,
            project_key="demo",
            issue_id="INFRA-1",
            event_id="evt-retry",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            software_revision="fc677d6",
        )
        after = store.attempts("a" * 40, "demo", "INFRA-1")
        assert [attempt.event_id for attempt in after] == [
            "evt-original",
            "evt-retry",
        ]
        assert after[0].recorded_at == "2026-01-01T00:00:00+00:00"
        assert after[1].software_revision == "fc677d6"
    finally:
        database.close()


# --- INFRA-280 (migration 0108): packet depends_on -> work_edges backfill ---


def _insert_packet_at_107(
    connection: sqlite3.Connection,
    *,
    packet_id: str,
    depends_on: list[str],
    issue_id: str = "INFRA-280",
    project_key: str = "demo",
    created_at: str = "2026-09-01T00:00:00+00:00",
    worktree: str = "/tmp/wt",
) -> None:
    """A schema-107-shaped ``subagent_packets`` row -- ``depends_on_json``
    is the ONLY prerequisite representation a pre-108 database has.
    ``worktree`` defaults to a fixed, never-materialized path (fine for
    every caller that never compares worktree identity); a caller that
    DOES needs an actually-existing directory of its own (INFRA-371
    correction db630835: an existing non-git directory now backfills to
    a provable ``wt:path:`` identity, not ``wt:legacy:``) passes one
    explicitly."""

    connection.execute(
        "INSERT INTO subagent_packets(packet_id, issue_id, project_key, "
        "cell_id, session_id, generation, model_tier, effort, "
        "allowed_files_json, worktree, depends_on_json, red_test, "
        "verification_json, invariants, resource_note, state, "
        "created_at, updated_at) VALUES (?, ?, ?, 'cell-1', 'session-1', "
        "1, 'sonnet', 'medium', '[]', ?, ?, 'test_x', '[]', "
        "'inv', 'note', 'planned', ?, ?)",
        (
            packet_id,
            issue_id,
            project_key,
            worktree,
            json.dumps(depends_on),
            created_at,
            created_at,
        ),
    )


def _seed_active_cell(
    database: Database,
    *,
    cell_id: str = "cell-1",
    project_key: str = "demo",
    session_id: str = "session-1",
    stamp: str = "2026-09-01T00:00:00+00:00",
) -> None:
    """INFRA-359 (correction d1dc74cc, P1): ``SubagentPackets._reserve_in``
    now refuses a reservation unless the packet's exact ``(cell_id,
    session_id)`` is an ACTIVE ``project_cells`` row of the same
    project. ``_insert_packet_at_107`` writes packets bound to
    ``cell_id='cell-1'``/``session_id='session-1'``/
    ``project_key='demo'`` by default -- this seeds exactly that row
    so a post-108 ``SubagentPackets.reserve`` call against one of
    those packets stays refused only for the reason the test actually
    means to prove (an unaccepted dependency), not a missing cell."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO project_cells(cell_id, project_key, "
            "state, profile_alias, session_id, created_at, updated_at) "
            "VALUES (?, ?, 'active', 'max-a', ?, ?, ?)",
            (cell_id, project_key, session_id, stamp, stamp),
        )


_EXPECTED_0108_EDGES = {
    ("packet:pkt-a", "packet:pkt-b", "prerequisite"),
    ("packet:pkt-a", "packet:pkt-c", "prerequisite"),
    ("packet:pkt-b", "packet:pkt-c", "prerequisite"),
}


def test_migration_0108_adds_no_schema_objects_only_backfills_edges(
    tmp_path: Path,
) -> None:
    """INFRA-280: 0108 changes no table or index shape -- it only
    backfills ``work_edges`` DATA rows from each packet's
    ``depends_on_json``. A schema-107 database's ``sqlite_master`` DDL
    is byte-for-byte unchanged after upgrading to 108 alone.

    INFRA-349 (Sol correction 518079a3, packet 2): this test isolates
    108's OWN effect with ``_apply_through`` (raw ``executescript``,
    stopping exactly at 108) rather than ``Database.open`` -- opening
    the database now also applies 109, which DELIBERATELY does rebuild
    ``work_edges``'s schema, and that is proven separately by
    :func:`test_migration_0110_rebuilds_work_edges_key_and_preserves_rows`
    below."""

    before_path = tmp_path / "before.db"
    _apply_through(before_path, 107)
    connection = sqlite3.connect(before_path)
    try:
        before = {
            (row[0], row[1]): " ".join(row[2].split())
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        connection.close()

    # Applied directly (not via ``Database.open``, which now also applies
    # 0110 on top): this isolates exactly 0108's own DDL effect, byte for
    # byte, unaffected by whatever accepted lineage adds afterward.
    migrations_dir = Path(hermes_orchestrator.db.__file__).with_name("migrations")
    migration_0108 = next(migrations_dir.glob("0108_*.sql"))
    connection = sqlite3.connect(before_path)
    try:
        connection.executescript(migration_0108.read_text(encoding="utf-8"))
        after = {
            (row[0], row[1]): " ".join(row[2].split())
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        connection.close()
    assert after == before


def test_migration_0108_backfills_work_edges_from_depends_on_json(
    tmp_path: Path,
) -> None:
    """INFRA-280: every existing packet's ``depends_on_json`` entries
    become ``work_edges`` rows (kind='prerequisite',
    from_node/to_node='packet:<id>') so a database upgraded from 107 --
    not freshly bootstrapped -- keeps every historical dependency
    visible to :func:`~hermes_orchestrator.project_work_graph.build_graph`
    even though new packets stop writing the column (see
    ``SubagentPackets.create``)."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 107)
    connection = sqlite3.connect(database_path)
    try:
        _insert_packet_at_107(connection, packet_id="pkt-a", depends_on=[])
        _insert_packet_at_107(
            connection, packet_id="pkt-b", depends_on=["pkt-a"]
        )
        _insert_packet_at_107(
            connection, packet_id="pkt-c", depends_on=["pkt-a", "pkt-b"]
        )
        connection.commit()
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        edges = {
            (str(row["from_node"]), str(row["to_node"]), str(row["kind"]))
            for row in database.execute(
                "SELECT from_node, to_node, kind FROM work_edges "
                "WHERE project_key = 'demo'"
            ).fetchall()
        }
    finally:
        database.close()
    assert edges == _EXPECTED_0108_EDGES


def test_migration_0108_backfill_resumes_cleanly_after_interruption(
    tmp_path: Path,
) -> None:
    """INFRA-280: the backfill's ``INSERT OR IGNORE`` makes a partial run
    resumable. Simulated here as the most realistic interruption shape
    for a single-transaction migration: a database whose backfill
    INSERT already ran once (e.g. a prior attempt at this exact
    migration) but whose ledger row for 108 never committed --
    re-applying the full migration must neither raise a duplicate-key
    error nor double any edge, and must still advance the ledger to
    108."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 107)
    connection = sqlite3.connect(database_path)
    try:
        _insert_packet_at_107(connection, packet_id="pkt-a", depends_on=[])
        _insert_packet_at_107(
            connection, packet_id="pkt-b", depends_on=["pkt-a"]
        )
        _insert_packet_at_107(
            connection, packet_id="pkt-c", depends_on=["pkt-a", "pkt-b"]
        )
        connection.commit()
    finally:
        connection.close()

    interrupted_path = tmp_path / "interrupted.db"
    shutil.copy2(database_path, interrupted_path)

    # The "crash": the backfill INSERT already ran and committed, but
    # the migration's own ledger row (108) never did -- exactly what a
    # process killed between the backfill write and the final COMMIT
    # would leave behind for a resumed run to find.
    interrupted_connection = sqlite3.connect(interrupted_path)
    try:
        interrupted_connection.execute(
            "INSERT OR IGNORE INTO work_edges "
            "(from_node, to_node, project_key, kind, created_at) "
            "SELECT 'packet:' || dependency.value, "
            "'packet:' || subagent_packets.packet_id, "
            "subagent_packets.project_key, 'prerequisite', "
            "subagent_packets.created_at "
            "FROM subagent_packets, "
            "json_each(subagent_packets.depends_on_json) AS dependency "
            "WHERE json_valid(subagent_packets.depends_on_json) "
            "AND dependency.value IS NOT NULL AND dependency.value != ''"
        )
        interrupted_connection.commit()
        assert (
            interrupted_connection.execute(
                "SELECT max(version) FROM schema_migrations"
            ).fetchone()[0]
            == 107
        )
        assert (
            interrupted_connection.execute(
                "SELECT count(*) FROM work_edges WHERE project_key = 'demo'"
            ).fetchone()[0]
            == 3
        )
    finally:
        interrupted_connection.close()

    resumed = Database.open(interrupted_path)
    try:
        assert resumed.schema_version() == CURRENT_SCHEMA
        edges = {
            (str(row["from_node"]), str(row["to_node"]), str(row["kind"]))
            for row in resumed.execute(
                "SELECT from_node, to_node, kind FROM work_edges "
                "WHERE project_key = 'demo'"
            ).fetchall()
        }
    finally:
        resumed.close()
    assert edges == _EXPECTED_0108_EDGES
    # Never doubled: the resumed migration's own INSERT OR IGNORE was a
    # no-op for every edge the "interrupted" run had already committed.
    verify_connection = sqlite3.connect(interrupted_path)
    try:
        assert (
            verify_connection.execute(
                "SELECT count(*) FROM work_edges WHERE project_key = 'demo'"
            ).fetchone()[0]
            == 3
        )
    finally:
        verify_connection.close()


# --- Sol correction 3039b114 (INFRA-280 packet 3 rework): 0108 --------------
# same-endpoint collision / cross-project refusal -----------------------------


def test_migration_0108_same_project_pre_existing_prerequisite_edge_needs_no_translation(  # noqa: E501
    tmp_path: Path,
) -> None:
    """A pre-108 database can already hold a ``work_edges`` row for the
    exact ``packet:<dependency> -> packet:<dependent>`` pair 0108's
    backfill is about to derive from ``depends_on_json`` -- written
    earlier by ``WorkGraphStore.upsert_edge_in`` under its default
    ``kind='prerequisite'``, back when packet readiness still came
    entirely from the column. That is the SAME meaning a packet
    dependency edge uses -- there is only one durable prerequisite
    meaning -- so the version-108 compatibility step
    (``db._refuse_cross_project_packet_dependency_edges``) needs no
    kind translation for a SAME-PROJECT row: 0108's own
    ``INSERT OR IGNORE`` is correctly a no-op for it, one canonical row
    survives untouched, and ``build_graph``, ``SubagentPackets.reserve``,
    and ``work_context`` all observe the identical dependency and stay
    blocked identically until it is accepted."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 107)
    # INFRA-371 correction db630835: an ACTUALLY EXISTING (if non-git)
    # worktree directory, so first-read backfill gives each packet a
    # provable typed ``wt:path:`` identity rather than the fundamentally
    # unprovable ``wt:legacy:`` this test is not about.
    worktree = tmp_path / "wt"
    worktree.mkdir()
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state) VALUES ('INFRA-280', 'demo', 1, 'in_development')"
        )
        _insert_packet_at_107(
            connection, packet_id="pkt-a", depends_on=[], worktree=str(worktree)
        )
        _insert_packet_at_107(
            connection,
            packet_id="pkt-b",
            depends_on=["pkt-a"],
            worktree=str(worktree),
        )
        # The pre-existing edge a plain WorkGraphStore.upsert_edge_in
        # caller would already have written under its own default
        # kind -- same endpoint pair the 108 backfill derives from
        # pkt-b's depends_on_json, same project.
        connection.execute(
            "INSERT INTO work_edges "
            "(from_node, to_node, project_key, kind, created_at) "
            "VALUES ('packet:pkt-a', 'packet:pkt-b', 'demo', "
            "'prerequisite', '2026-08-15T00:00:00+00:00')"
        )
        connection.commit()
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        edge_rows = database.execute(
            "SELECT project_key, kind, created_at FROM work_edges "
            "WHERE from_node = 'packet:pkt-a' AND to_node = 'packet:pkt-b'"
        ).fetchall()
        # One canonical row -- needing no kind translation, never
        # duplicated by the migration's own INSERT OR IGNORE running
        # afterwards.
        assert len(edge_rows) == 1
        assert str(edge_rows[0]["kind"]) == "prerequisite"
        # Project ownership preserved -- never silently moved.
        assert str(edge_rows[0]["project_key"]) == "demo"
        # The pre-existing row's own created_at survives untouched
        # (it is not rewritten to the packet's created_at the way a
        # fresh backfill row would be).
        assert (
            str(edge_rows[0]["created_at"]) == "2026-08-15T00:00:00+00:00"
        )

        from datetime import UTC, datetime

        from hermes_orchestrator.events import EventStore
        from hermes_orchestrator.project_work_graph import (
            build_graph,
            packet_node_id,
        )
        from hermes_orchestrator.subagent_packets import (
            PacketRefused,
            SubagentPackets,
        )
        from hermes_orchestrator.work_context import _packet_dependency_ids

        now = datetime(2026, 9, 1, tzinfo=UTC)

        # Reader 1: build_graph -- reads every work_edges row regardless
        # of kind, so it was never at risk here; proven to still agree.
        graph = build_graph(
            database, "demo", now=now, slot_limit=resolve_slot_limit()
        )
        successor_id = packet_node_id("pkt-b")
        node = next(n for n in graph.nodes if n.node_id == successor_id)
        assert node.dependency_ready is False
        assert node.parked_reason == "waiting on packet:pkt-a"
        assert node.prerequisites == (packet_node_id("pkt-a"),)

        # Reader 2: work_context -- filters on endpoint prefixes and
        # project ownership, not kind, so the pre-existing
        # kind='prerequisite' row is visible with no translation.
        assert _packet_dependency_ids(database, "pkt-b", "demo") == ["pkt-a"]

        # Reader 3: SubagentPackets.reserve -- same predicate, gated by
        # an explicit accepted-dependency CAS guard. Refused while
        # pkt-a is not yet accepted...
        packets = SubagentPackets(
            database,
            events=EventStore(database),
            now=lambda: now,
            changed_paths=lambda worktree: frozenset(),
        )
        _seed_active_cell(database)
        with pytest.raises(PacketRefused, match="pkt-a"):
            packets.reserve(
                "pkt-b", session_id="session-1", tool_use_id="tool-use-1"
            )

        # ...and, once pkt-a is accepted, every reader converges on
        # "ready": build_graph reports dependency_ready, and reserve()
        # (the durable CAS every real caller goes through) succeeds.
        with database.transaction() as write_connection:
            write_connection.execute(
                "UPDATE subagent_packets SET state = 'accepted' "
                "WHERE packet_id = 'pkt-a'"
            )
        # INFRA-371 correction 18656c91 (P2/P3): a graph READ never
        # backfills any more (build_graph is a pure read) -- these two
        # packets were inserted directly at schema 107, before the
        # identity write boundary ever ran for them, so their
        # ``worktree_identity`` stays NULL until the explicit, standalone
        # maintenance operation converts it. Both packets share the
        # SAME existing (if non-git) ``worktree`` directory, so this one
        # bounded repair call gives each its identical, provable
        # ``wt:phys:`` identity -- exactly the durable remediation a real
        # deployment runs, never a build_graph side effect.
        from hermes_orchestrator.graph_lifecycle import repair_worktree_identities

        repair_worktree_identities(database, project_key="demo")
        graph_after = build_graph(
            database, "demo", now=now, slot_limit=resolve_slot_limit()
        )
        node_after = next(
            n for n in graph_after.nodes if n.node_id == successor_id
        )
        assert node_after.dependency_ready is True
        assert node_after.parked_reason is None
        reserved = packets.reserve(
            "pkt-b", session_id="session-1", tool_use_id="tool-use-1"
        )
        assert reserved.state == "reserved"
    finally:
        database.close()


def test_migration_0108_refuses_a_cross_project_same_endpoint_collision(
    tmp_path: Path,
) -> None:
    """A ``work_edges`` row for the exact endpoint pair 0108's backfill
    would derive, but owned by a DIFFERENT project than the packet
    that declares the dependency, is a genuine ownership conflict --
    the backfill's ``INSERT OR IGNORE`` would silently skip it (leaving
    the other project's row untouched), permanently hiding the
    dependency from ``SubagentPackets``/``work_context``, since nothing
    else ever writes that exact key again. The whole 108 upgrade must
    refuse explicitly, before any row anywhere is written, leaving the
    database exactly as found."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 107)
    connection = sqlite3.connect(database_path)
    try:
        _insert_packet_at_107(
            connection,
            packet_id="pkt-a",
            depends_on=[],
            project_key="demo",
        )
        _insert_packet_at_107(
            connection,
            packet_id="pkt-b",
            depends_on=["pkt-a"],
            project_key="demo",
        )
        connection.execute(
            "INSERT INTO work_edges "
            "(from_node, to_node, project_key, kind, created_at) "
            "VALUES ('packet:pkt-a', 'packet:pkt-b', 'other-project', "
            "'prerequisite', '2026-08-15T00:00:00+00:00')"
        )
        connection.commit()
        before_schema = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        before_ledger = connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()
        before_edge = connection.execute(
            "SELECT project_key, kind, created_at FROM work_edges "
            "WHERE from_node = 'packet:pkt-a' AND to_node = 'packet:pkt-b'"
        ).fetchall()
    finally:
        connection.close()

    from hermes_orchestrator.db import MigrationIncompatible

    with pytest.raises(
        MigrationIncompatible, match="owned by another project"
    ):
        Database.open(database_path)

    connection = sqlite3.connect(database_path)
    try:
        assert (
            connection.execute(
                "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
            ).fetchall()
            == before_schema
        )
        assert (
            connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
            == before_ledger
        )
        assert (
            connection.execute("SELECT max(version) FROM schema_migrations")
            .fetchone()[0]
            == 107
        )
        # The conflicting row is completely untouched -- still owned by
        # the other project, still under its original kind -- neither
        # moved nor silently reclassified.
        assert (
            connection.execute(
                "SELECT project_key, kind, created_at FROM work_edges "
                "WHERE from_node = 'packet:pkt-a' "
                "AND to_node = 'packet:pkt-b'"
            ).fetchall()
            == before_edge
        )
    finally:
        connection.close()


# --- INFRA-349 (Sol correction 518079a3, packet 2): 0109 --------------------
# work_edges identity moves to (from_node, to_node, kind).


def test_migration_0109_rebuilds_work_edges_key_and_preserves_rows(
    tmp_path: Path,
) -> None:
    """Migration 0109 rebuilds ``work_edges`` (SQLite requires a table
    rebuild to change a PRIMARY KEY) onto
    ``PRIMARY KEY (from_node, to_node, kind)`` and adds a partial
    UNIQUE index enforcing at most one ``kind='parent'`` edge per
    ``from_node``. Every pre-109 row -- of every kind -- is preserved
    verbatim: no row is dropped, merged, or has any column changed."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 108)
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            # Sol correction 819f87ec (packet 1, Important): the 0109
            # compatibility step now validates a SINGLETON kind='parent'
            # row too (not only duplicate groups), which requires a
            # resolvable ``subagent_packets`` row to confirm ownership
            # -- seeded here so this row is a valid, canonical,
            # correctly-owned singleton and the rebuild proceeds,
            # exactly as this test's own "every row preserved verbatim"
            # purpose requires.
            _seed_pre_109_packet(connection, packet_id="pkt-a", issue_id="INFRA-1")
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES ('packet:pkt-a', 'issue:INFRA-1', 'demo', "
                "'parent', 't1')"
            )
            connection.execute(
                "INSERT INTO work_edges "
                "(from_node, to_node, project_key, kind, created_at) "
                "VALUES ('issue:INFRA-2', 'issue:INFRA-3', 'demo', "
                "'prerequisite', 't2')"
            )
        before_rows = sorted(
            tuple(row)
            for row in connection.execute(
                "SELECT from_node, to_node, project_key, kind, created_at "
                "FROM work_edges"
            )
        )
        assert len(before_rows) == 2
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        after_rows = sorted(
            tuple(row)
            for row in database._connection.execute(
                "SELECT from_node, to_node, project_key, kind, created_at "
                "FROM work_edges"
            )
        )
        assert after_rows == before_rows
        table_sql = str(
            database.scalar(
                "SELECT sql FROM sqlite_master WHERE type = 'table' "
                "AND name = 'work_edges'"
            )
        )
        assert "PRIMARY KEY (from_node, to_node, kind)" in " ".join(
            table_sql.split()
        )
        index_sql = database.scalar(
            "SELECT sql FROM sqlite_master WHERE type = 'index' "
            "AND name = 'work_edges_single_parent_idx'"
        )
        assert index_sql is not None
        assert "kind = 'parent'" in " ".join(str(index_sql).split())
        # The pre-existing project index survives the rebuild unchanged.
        assert (
            database.scalar(
                "SELECT sql FROM sqlite_master WHERE type = 'index' "
                "AND name = 'work_edges_project_idx'"
            )
            == "CREATE INDEX work_edges_project_idx ON work_edges(project_key)"
        )
    finally:
        database.close()


def _seed_pre_109_packet(
    connection: sqlite3.Connection,
    *,
    packet_id: str,
    issue_id: str,
    project_key: str = "demo",
    created_at: str = "2026-09-01T00:00:00+00:00",
) -> None:
    """A schema-108-shaped ``subagent_packets`` row -- the packet's own
    durable identity migration 0109's compatibility step resolves a
    duplicate-parent group's canonical row from."""

    connection.execute(
        "INSERT INTO subagent_packets(packet_id, issue_id, project_key, "
        "cell_id, session_id, generation, model_tier, effort, "
        "allowed_files_json, worktree, depends_on_json, red_test, "
        "verification_json, invariants, resource_note, state, "
        "created_at, updated_at) VALUES (?, ?, ?, 'cell-1', 'session-1', "
        "1, 'sonnet', 'medium', '[]', '/tmp/wt', '[]', 'test_x', '[]', "
        "'inv', 'note', 'planned', ?, ?)",
        (packet_id, issue_id, project_key, created_at, created_at),
    )


def _seed_pre_109_parent_edge(
    connection: sqlite3.Connection,
    *,
    from_node: str,
    to_node: str,
    project_key: str = "demo",
    created_at: str,
) -> None:
    """A ``kind='parent'`` ``work_edges`` row exactly as the pre-109
    supported ``WorkGraphStore.upsert_edge_in`` would have written it --
    under the OLD ``(from_node, to_node)`` key, each such pair is an
    independent, individually-legal write; nothing in the old supported
    store's own ownership check ever considered a SECOND ``to_node`` for
    the same ``from_node`` a conflict."""

    connection.execute(
        "INSERT INTO work_edges "
        "(from_node, to_node, project_key, kind, created_at) "
        "VALUES (?, ?, ?, 'parent', ?)",
        (from_node, to_node, project_key, created_at),
    )


def test_migration_0109_deterministically_resolves_duplicate_historical_parents(
    tmp_path: Path,
) -> None:
    """Sol correction 518079a3 (INFRA-349 packet 3): a pre-109 database
    can legally hold two ``kind='parent'`` rows for the same
    ``from_node`` -- the old key was ``(from_node, to_node)`` alone, and
    the old supported ``WorkGraphStore.upsert_edge_in`` checked/upserted
    each endpoint pair (same child, distinct parent) independently, so
    staging this through that old supported semantics (two direct,
    individually-legal pre-109 writes, exactly as the old store would
    have produced) is not synthetic corruption. The version-109
    compatibility step must resolve the canonical parent from the
    packet's own durable identity (``subagent_packets.issue_id``), keep
    ONLY that row, quarantine the other durably as an ``events`` row,
    and let the 109 upgrade -- including the new single-parent unique
    index -- complete, rather than raising a raw
    ``sqlite3.IntegrityError`` out of the table rebuild."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 108)
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            _seed_pre_109_packet(connection, packet_id="pkt-a", issue_id="INFRA-1")
            # The canonical fact -- matches the packet's own declared
            # parent issue.
            _seed_pre_109_parent_edge(
                connection,
                from_node="packet:pkt-a",
                to_node="issue:INFRA-1",
                created_at="t1",
            )
            # A historical duplicate for the SAME child, a DIFFERENT
            # parent endpoint -- exactly the shape the old
            # ``(from_node, to_node)`` key never refused.
            _seed_pre_109_parent_edge(
                connection,
                from_node="packet:pkt-a",
                to_node="issue:INFRA-2",
                created_at="t2",
            )
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"

        # Only the canonical row survives, under the packet's own
        # declared parent issue.
        parent_rows = database.execute(
            "SELECT from_node, to_node, project_key, created_at "
            "FROM work_edges WHERE from_node = 'packet:pkt-a' AND kind = 'parent'"
        ).fetchall()
        assert len(parent_rows) == 1
        assert str(parent_rows[0]["to_node"]) == "issue:INFRA-1"
        assert str(parent_rows[0]["project_key"]) == "demo"
        assert str(parent_rows[0]["created_at"]) == "t1"

        # The discarded duplicate is durably recorded, never silently
        # lost.
        quarantine_events = database.execute(
            "SELECT aggregate_id, payload_json FROM events "
            "WHERE event_type = 'work_graph.parent_fact_quarantined'"
        ).fetchall()
        assert len(quarantine_events) == 1
        assert str(quarantine_events[0]["aggregate_id"]) == (
            "packet:pkt-a->issue:INFRA-2"
        )
        payload = json.loads(str(quarantine_events[0]["payload_json"]))
        assert payload == {
            "from_node": "packet:pkt-a",
            "to_node": "issue:INFRA-2",
            "project_key": "demo",
        }

        # The single-parent unique index installed cleanly -- the
        # duplicate that would have violated it is gone before the
        # index is ever created.
        index_sql = database.scalar(
            "SELECT sql FROM sqlite_master WHERE type = 'index' "
            "AND name = 'work_edges_single_parent_idx'"
        )
        assert index_sql is not None
    finally:
        database.close()


def test_migration_0109_refuses_genuinely_ambiguous_duplicate_parents(
    tmp_path: Path,
) -> None:
    """Sol correction 518079a3 (INFRA-349 packet 3): when NEITHER of a
    duplicate group's rows matches the packet's own declared parent
    issue, the migration has no deterministic way to pick one -- it
    must raise the typed, actionable ``MigrationBlocked`` (naming the
    ``from_node`` and every one of its rows) BEFORE the table rebuild
    ever starts, so ``Database.open`` fails with that domain error
    rather than a raw ``sqlite3.IntegrityError``, and the database is
    left completely unchanged -- still at schema 108, every row exactly
    as staged."""

    from hermes_orchestrator.db import MigrationBlocked

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 108)
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            _seed_pre_109_packet(connection, packet_id="pkt-b", issue_id="INFRA-5")
            # Neither row names the packet's own declared parent
            # (issue:INFRA-5) -- genuinely ambiguous, not resolvable.
            _seed_pre_109_parent_edge(
                connection,
                from_node="packet:pkt-b",
                to_node="issue:INFRA-6",
                created_at="t1",
            )
            _seed_pre_109_parent_edge(
                connection,
                from_node="packet:pkt-b",
                to_node="issue:INFRA-7",
                created_at="t2",
            )
        before_rows = sorted(
            tuple(row)
            for row in connection.execute(
                "SELECT from_node, to_node, project_key, kind, created_at "
                "FROM work_edges"
            )
        )
    finally:
        connection.close()

    with pytest.raises(MigrationBlocked, match="packet:pkt-b"):
        Database.open(database_path)

    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        assert (
            connection.execute(
                "SELECT max(version) FROM schema_migrations"
            ).fetchone()[0]
            == 108
        )
        after_rows = sorted(
            tuple(row)
            for row in connection.execute(
                "SELECT from_node, to_node, project_key, kind, created_at "
                "FROM work_edges"
            )
        )
        assert after_rows == before_rows
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM events "
                "WHERE event_type = 'work_graph.parent_fact_quarantined'"
            ).fetchone()[0]
            == 0
        )
    finally:
        connection.close()


def test_migration_0109_refuses_a_foreign_owned_canonical_parent_row(
    tmp_path: Path,
) -> None:
    """Sol correction 69e54e2a (INFRA-349 packet 2, Important), required
    test (2): matching the packet's own declared parent issue is not
    proof of OWNERSHIP -- issue:/packet: node ids are shared grammar
    across projects, so a foreign project can already durably hold a
    row that merely LOOKS canonical (right ``to_node``, wrong
    ``project_key``). ``MigrationBlocked`` must be raised before any
    mutation, the database must stay at schema 108 with every row
    byte-for-byte unchanged, and zero quarantine events recorded."""

    from hermes_orchestrator.db import MigrationBlocked

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 108)
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            _seed_pre_109_packet(
                connection,
                packet_id="pkt-c",
                issue_id="INFRA-9",
                project_key="demo",
            )
            # Looks canonical (matches the packet's own declared parent
            # issue) but is durably owned by a DIFFERENT project.
            _seed_pre_109_parent_edge(
                connection,
                from_node="packet:pkt-c",
                to_node="issue:INFRA-9",
                project_key="foreign",
                created_at="t1",
            )
            # A second row for the same child -- required for this
            # duplicate-parent group to even be considered by the
            # compatibility step.
            _seed_pre_109_parent_edge(
                connection,
                from_node="packet:pkt-c",
                to_node="issue:INFRA-99",
                project_key="demo",
                created_at="t2",
            )
        before_rows = sorted(
            tuple(row)
            for row in connection.execute(
                "SELECT from_node, to_node, project_key, kind, created_at "
                "FROM work_edges"
            )
        )
    finally:
        connection.close()

    with pytest.raises(MigrationBlocked, match="packet:pkt-c"):
        Database.open(database_path)

    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        assert (
            connection.execute(
                "SELECT max(version) FROM schema_migrations"
            ).fetchone()[0]
            == 108
        )
        after_rows = sorted(
            tuple(row)
            for row in connection.execute(
                "SELECT from_node, to_node, project_key, kind, created_at "
                "FROM work_edges"
            )
        )
        assert after_rows == before_rows
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM events "
                "WHERE event_type = 'work_graph.parent_fact_quarantined'"
            ).fetchone()[0]
            == 0
        )
    finally:
        connection.close()


def test_migration_0109_refuses_a_foreign_owned_singleton_parent_row(
    tmp_path: Path,
) -> None:
    """Sol correction 819f87ec (packet 1, Important), required test (3):
    the version-109 compatibility step previously only scanned
    ``from_node`` GROUPS with more than one ``kind='parent'`` row
    (``GROUP BY from_node HAVING COUNT(*) > 1``) -- a packet carrying
    exactly ONE such row, owned by a different project than the
    packet's own, was invisible to it entirely and the 109 upgrade
    (including the single-parent unique index) completed successfully
    while silently retaining the foreign owner forever; migration
    0109's own rebuild never re-derives ownership from anything. This
    is exactly as much a silent ownership defect as a duplicate group
    is -- there is no second, same-``from_node`` candidate for this
    step to prefer instead, so it must raise ``MigrationBlocked`` before
    any mutation rather than attempt a deterministic repair (discarding
    the only row would silently delete the packet's sole parent fact;
    keeping it would silently keep the wrong owner). The database must
    stay at schema 108 with every row byte-for-byte unchanged and zero
    quarantine events recorded."""

    from hermes_orchestrator.db import MigrationBlocked

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 108)
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            _seed_pre_109_packet(
                connection,
                packet_id="pkt-d",
                issue_id="INFRA-10",
                project_key="demo",
            )
            # The packet's ONLY kind='parent' row -- right to_node,
            # wrong project. No duplicate sibling exists for this
            # from_node at all.
            _seed_pre_109_parent_edge(
                connection,
                from_node="packet:pkt-d",
                to_node="issue:INFRA-10",
                project_key="foreign",
                created_at="t1",
            )
        before_rows = sorted(
            tuple(row)
            for row in connection.execute(
                "SELECT from_node, to_node, project_key, kind, created_at "
                "FROM work_edges"
            )
        )
    finally:
        connection.close()

    with pytest.raises(MigrationBlocked, match="packet:pkt-d"):
        Database.open(database_path)

    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        assert (
            connection.execute(
                "SELECT max(version) FROM schema_migrations"
            ).fetchone()[0]
            == 108
        )
        after_rows = sorted(
            tuple(row)
            for row in connection.execute(
                "SELECT from_node, to_node, project_key, kind, created_at "
                "FROM work_edges"
            )
        )
        assert after_rows == before_rows
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM events "
                "WHERE event_type = 'work_graph.parent_fact_quarantined'"
            ).fetchone()[0]
            == 0
        )
    finally:
        connection.close()


def test_migration_0109_accepts_a_valid_singleton_parent_row(
    tmp_path: Path,
) -> None:
    """Sol correction 819f87ec (packet 1, Important): a singleton
    ``kind='parent'`` row that already correctly names the packet's own
    declared parent issue AND is owned by the packet's own project must
    upgrade cleanly -- the new singleton validation only ever refuses a
    MISMATCH; it never touches (deletes, or quarantines) an
    already-canonical row, and the ordinary, overwhelmingly common case
    (a schema-108 database whose parent facts are all correct) takes
    zero action beyond the schema rebuild itself."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 108)
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            _seed_pre_109_packet(
                connection,
                packet_id="pkt-e",
                issue_id="INFRA-11",
                project_key="demo",
            )
            _seed_pre_109_parent_edge(
                connection,
                from_node="packet:pkt-e",
                to_node="issue:INFRA-11",
                project_key="demo",
                created_at="t1",
            )
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"

        parent_rows = database.execute(
            "SELECT from_node, to_node, project_key, created_at "
            "FROM work_edges WHERE from_node = 'packet:pkt-e' AND kind = 'parent'"
        ).fetchall()
        assert len(parent_rows) == 1
        assert str(parent_rows[0]["to_node"]) == "issue:INFRA-11"
        assert str(parent_rows[0]["project_key"]) == "demo"
        assert str(parent_rows[0]["created_at"]) == "t1"

        # No quarantine event for a row that was never touched.
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM events "
                "WHERE event_type = 'work_graph.parent_fact_quarantined'"
            )
            == 0
        )
    finally:
        database.close()


def test_migration_0096_pins_failed_launch_reseats(tmp_path: Path) -> None:
    """INFRA-302 (reopened): the failed-launch reseat authority table and
    its two live-uniqueness indexes, applied additively on a schema-95
    database (the live shape, emergency permit columns already present)
    with every earlier object untouched."""

    database_path = tmp_path / "state.db"
    _stage_emergency_predecessor(database_path, 93)
    _apply_through_open = Database.open(database_path)
    _apply_through_open.close()
    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0] == CURRENT_SCHEMA
        names = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE tbl_name = "
                "'failed_launch_reseats' AND name NOT LIKE 'sqlite_%'"
            )
        }
        assert names == {
            "failed_launch_reseats",
            "failed_launch_reseats_live_cell",
            "failed_launch_reseats_live_replacement",
        }
        columns = [
            str(row[1])
            for row in connection.execute("PRAGMA table_info('failed_launch_reseats')")
        ]
        assert columns == [
            "reseat_id",
            "project_key",
            "cell_id",
            "issue_id",
            "lane_role",
            "incumbent_session_id",
            "incumbent_profile_alias",
            "incumbent_generation",
            "replacement_session_id",
            "replacement_profile_alias",
            "assignment_id",
            "successor_assignment_id",
            "work_claim_id",
            "worktree_lease_id",
            "package_hash",
            "capped_until",
            "replacement_observation_id",
            "staged_binding_id",
            "state",
            "created_at",
            "updated_at",
            "transferred_at",
            "completed_at",
            "abandon_reason",
        ]
        # Emergency-84 permit columns survive untouched beside the new table.
        assert _permit_columns(connection)[-3:] == [
            "adapter_name",
            "enforcement_ready_at",
            "first_action_class",
        ]
        # Live uniqueness: one live reseat per cell and per replacement alias.
        connection.execute(
            "INSERT INTO failed_launch_reseats(reseat_id, project_key, cell_id, "
            "issue_id, incumbent_session_id, incumbent_profile_alias, "
            "incumbent_generation, replacement_session_id, "
            "replacement_profile_alias, assignment_id, state, created_at, "
            "updated_at) VALUES ('r1', 'p', 'cell-1', 'ENG-1', 's1', 'max-a', 1, "
            "'s2', 'max-d', 'a1', 'staged', 't', 't')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO failed_launch_reseats(reseat_id, project_key, "
                "cell_id, issue_id, incumbent_session_id, "
                "incumbent_profile_alias, incumbent_generation, "
                "replacement_session_id, replacement_profile_alias, "
                "assignment_id, state, created_at, updated_at) VALUES ('r2', "
                "'q', 'cell-2', 'ENG-2', 's3', 'max-b', 1, 's4', 'max-d', 'a2', "
                "'staged', 't', 't')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO failed_launch_reseats(reseat_id, project_key, "
                "cell_id, issue_id, incumbent_session_id, "
                "incumbent_profile_alias, incumbent_generation, "
                "replacement_session_id, replacement_profile_alias, "
                "assignment_id, state, created_at, updated_at) VALUES ('r3', "
                "'p', 'cell-1', 'ENG-1', 's1', 'max-a', 1, 's5', 'max-e', 'a1', "
                "'transferred', 't', 't')"
            )
        # A completed reseat frees both uniqueness slots.
        connection.execute(
            "UPDATE failed_launch_reseats SET state = 'completed' "
            "WHERE reseat_id = 'r1'"
        )
        connection.execute(
            "INSERT INTO failed_launch_reseats(reseat_id, project_key, cell_id, "
            "issue_id, incumbent_session_id, incumbent_profile_alias, "
            "incumbent_generation, replacement_session_id, "
            "replacement_profile_alias, assignment_id, state, created_at, "
            "updated_at) VALUES ('r4', 'q', 'cell-2', 'ENG-2', 's3', 'max-b', 1, "
            "'s4', 'max-d', 'a2', 'staged', 't', 't')"
        )
    finally:
        connection.close()


def test_migration_0097_pins_lead_child_invocations(tmp_path: Path) -> None:
    """INFRA-322 (Sol correction 8e5d1413): the evidenced lifecycle-agent-id
    -> invocation-tool-use-id binding table and its lookup index, applied
    additively on a schema-95 database (the live shape, emergency permit
    columns already present) with every earlier object untouched."""

    database_path = tmp_path / "state.db"
    _stage_emergency_predecessor(database_path, 93)
    _apply_through_open = Database.open(database_path)
    _apply_through_open.close()
    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0] == CURRENT_SCHEMA
        names = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE tbl_name = "
                "'lead_child_invocations' AND name NOT LIKE 'sqlite_%'"
            )
        }
        assert names == {
            "lead_child_invocations",
            "lead_child_invocations_tool_use",
        }
        columns = [
            str(row[1])
            for row in connection.execute(
                "PRAGMA table_info('lead_child_invocations')"
            )
        ]
        assert columns == [
            "session_id",
            "child_id",
            "tool_use_id",
            "source",
            "bound_at",
        ]
        # Emergency-84 permit columns survive untouched beside the new table.
        assert _permit_columns(connection)[-3:] == [
            "adapter_name",
            "enforcement_ready_at",
            "first_action_class",
        ]
        connection.execute(
            "INSERT INTO lead_child_invocations(session_id, child_id, "
            "tool_use_id, source, bound_at) VALUES "
            "('s1', 'agent-1', 'toolu_1', 'launch_result', 't')"
        )
        # The same (session, child, tool_use_id) triple can never repeat.
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO lead_child_invocations(session_id, child_id, "
                "tool_use_id, source, bound_at) VALUES "
                "('s1', 'agent-1', 'toolu_1', 'notification', 't2')"
            )
        # A source outside the two accepted values is refused.
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO lead_child_invocations(session_id, child_id, "
                "tool_use_id, source, bound_at) VALUES "
                "('s1', 'agent-2', 'toolu_2', 'guessed', 't')"
            )
        # A second distinct tool_use_id for the SAME child is allowed at
        # the schema level -- ambiguity is a durable-ledger concept
        # (LeadChildTracker.bind_invocations), not a schema constraint.
        connection.execute(
            "INSERT INTO lead_child_invocations(session_id, child_id, "
            "tool_use_id, source, bound_at) VALUES "
            "('s1', 'agent-1', 'toolu_1b', 'notification', 't3')"
        )
    finally:
        connection.close()


def test_migration_0098_pins_intent_revision_columns(tmp_path: Path) -> None:
    """INFRA-327: the intent-revision carry columns -- lead_assignments.
    instruction_provenance, lead_terminal_wakes.intent_revision, and
    lead_continuations.intent_revision -- are each additive: TEXT,
    nullable, with no default. No new table or index."""

    database = Database.open(tmp_path / "state.db")
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        for table, column in (
            ("lead_assignments", "instruction_provenance"),
            ("lead_terminal_wakes", "intent_revision"),
            ("lead_continuations", "intent_revision"),
        ):
            row = next(
                row
                for row in database.execute(
                    f"PRAGMA table_info({table})"
                ).fetchall()
                if str(row["name"]) == column
            )
            assert str(row["type"]) == "TEXT", (table, column)
            assert int(row["notnull"]) == 0, (table, column)
            assert row["dflt_value"] is None, (table, column)
    finally:
        database.close()


def test_migration_0098_applies_on_a_schema_97_database(tmp_path: Path) -> None:
    """A live database left at schema 97 upgrades additively: the three
    new columns appear on their respective tables and an existing
    ``lead_assignments`` row is preserved unchanged, with NULL in the
    new column."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 97)
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO lead_assignments(assignment_id, schema_version, "
            "project_key, issue_id, cell_id, session_id, profile_alias, "
            "instruction_id, queue_transition, state, created_at, "
            "updated_at) VALUES ('assign-97', 1, 'demo', 'ENG-1', "
            "'cell-1', 'session-1', 'max-a', 'instr-1', 'queue-1', "
            "'published', '2026-09-01T00:00:00+00:00', "
            "'2026-09-01T00:00:00+00:00')"
        )
        connection.commit()
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        for table, column in (
            ("lead_assignments", "instruction_provenance"),
            ("lead_terminal_wakes", "intent_revision"),
            ("lead_continuations", "intent_revision"),
        ):
            assert column in _columns(database, table), (table, column)
        row = database.execute(
            "SELECT assignment_id, project_key, issue_id, state, "
            "instruction_provenance FROM lead_assignments "
            "WHERE assignment_id = 'assign-97'"
        ).fetchone()
        assert str(row["assignment_id"]) == "assign-97"
        assert str(row["project_key"]) == "demo"
        assert str(row["issue_id"]) == "ENG-1"
        assert str(row["state"]) == "published"
        assert row["instruction_provenance"] is None
    finally:
        database.close()


def test_migration_0100_pins_system_operating_state(tmp_path: Path) -> None:
    """INFRA-330: the single durable wind-down/resume record. One row
    (``state_id = 1``), an ``intent`` enum closed to ``on``/``off``, and a
    ``phase`` enum closed to the five documented phases. A fresh database
    also carries 0101's additive ``version`` column (checked here too,
    since ``Database.open`` always applies the full accepted lineage)."""

    database = Database.open(tmp_path / "state.db")
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert (
            database.scalar(
                "SELECT count(*) FROM sqlite_master "
                "WHERE type = 'table' AND name = 'system_operating_state'"
            )
            == 1
        )
        columns = {
            str(row["name"]): (str(row["type"]), int(row["notnull"]))
            for row in database.execute(
                "PRAGMA table_info(system_operating_state)"
            ).fetchall()
        }
        assert columns == {
            "state_id": ("INTEGER", 0),
            "intent": ("TEXT", 1),
            "phase": ("TEXT", 1),
            "force": ("INTEGER", 1),
            "requested_by": ("TEXT", 1),
            "reason": ("TEXT", 1),
            "remaining_json": ("TEXT", 1),
            "receipt_json": ("TEXT", 1),
            "requested_at": ("TEXT", 1),
            "updated_at": ("TEXT", 1),
            "settled_at": ("TEXT", 0),
            # INFRA-330 correction (migration 0101): the version fence
            # `force_stop` binds its claim and its final CAS to.
            "version": ("INTEGER", 1),
        }

        def insert(state_id: int, intent: str, phase: str) -> str:
            return (
                "INSERT INTO system_operating_state("
                "state_id, intent, phase, force, requested_by, reason, "
                "remaining_json, receipt_json, requested_at, updated_at) "
                f"VALUES ({state_id}, '{intent}', '{phase}', 0, 'operator', "
                "'because', '[]', '{}', '2026-09-14T00:00:00+00:00', "
                "'2026-09-14T00:00:00+00:00')"
            )

        with database.transaction() as connection:
            connection.execute(insert(1, "off", "winding_down"))
        # A second row (any other state_id) violates the CHECK (state_id = 1).
        try:
            with database.transaction() as connection:
                connection.execute(insert(2, "off", "winding_down"))
            raise AssertionError("state_id outside {1} was accepted")
        except sqlite3.IntegrityError:
            pass
        # An intent outside the closed enum is refused.
        try:
            with database.transaction() as connection:
                connection.execute(
                    "UPDATE system_operating_state SET intent = 'maybe' "
                    "WHERE state_id = 1"
                )
            raise AssertionError("intent outside on/off was accepted")
        except sqlite3.IntegrityError:
            pass
        # A phase outside the closed enum is refused.
        try:
            with database.transaction() as connection:
                connection.execute(
                    "UPDATE system_operating_state SET phase = 'sleeping' "
                    "WHERE state_id = 1"
                )
            raise AssertionError(
                "phase outside the five documented phases was accepted"
            )
        except sqlite3.IntegrityError:
            pass
        for phase in ("on", "winding_down", "off", "blocked", "resuming"):
            with database.transaction() as connection:
                connection.execute(
                    "UPDATE system_operating_state SET phase = ? WHERE state_id = 1",
                    (phase,),
                )
    finally:
        database.close()


def test_migration_0105_pins_project_decommissions(tmp_path: Path) -> None:
    """INFRA-331: one durable receipt row per project-duo decommission,
    keyed uniquely by (project_key, generation), with a closed state
    enum. (Renumbered from 0099 to 0105 when the branch rebased onto
    main's 0100-0104 lineage, which had already claimed 0099 as an
    intentionally-omitted version.)"""

    database = Database.open(tmp_path / "state.db")
    try:
        assert database.scalar(
            "SELECT count(*) FROM sqlite_master WHERE type = 'table' "
            "AND name = 'project_decommissions'"
        ) == 1
        assert _columns(database, "project_decommissions") == [
            "decommission_id",
            "project_key",
            "generation",
            "state",
            "evidence_json",
            "summary_json",
            "external_json",
            "created_at",
            "updated_at",
        ]

        def insert(decommission_id: str, project_key: str, generation: int,
                    state: str) -> str:
            return (
                "INSERT INTO project_decommissions(decommission_id, "
                "project_key, generation, state, evidence_json, summary_json, "
                f"external_json, created_at, updated_at) VALUES ('{decommission_id}', "
                f"'{project_key}', {generation}, '{state}', '{{}}', '{{}}', '[]', "
                "'2026-09-14T00:00:00+00:00', '2026-09-14T00:00:00+00:00')"
            )

        with database.transaction() as connection:
            connection.execute(insert("dc-1", "rt", 1, "committed"))
        # The state enum is closed to committed/partial/closed.
        with (
            pytest.raises(sqlite3.IntegrityError),
            database.transaction() as connection,
        ):
            connection.execute(insert("dc-2", "rt", 2, "decommissioned"))
        # (project_key, generation) is unique: a second row for the same
        # duo generation is refused even with a different primary key.
        with (
            pytest.raises(sqlite3.IntegrityError),
            database.transaction() as connection,
        ):
            connection.execute(insert("dc-3", "rt", 1, "closed"))
        # A different generation of the same project is fine.
        with database.transaction() as connection:
            connection.execute(insert("dc-4", "rt", 2, "partial"))
    finally:
        database.close()


def test_migration_0105_applies_on_a_schema_104_database(tmp_path: Path) -> None:
    """Sol correction 782ff58d: an existing database staged exactly at
    current main's accepted maximum (104, INFRA-336's repair watermark)
    upgrades additively through INFRA-331's renumbered 0105 migration,
    which is the first thing to add ``project_decommissions`` -- the
    table must be entirely absent before the upgrade and present with
    the max advanced to 106 (this checkout's accepted maximum, one past
    0105 itself) after it."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 104)
    connection = sqlite3.connect(database_path)
    try:
        assert (
            connection.execute(
                "SELECT max(version) FROM schema_migrations"
            ).fetchone()[0]
            == 104
        )
        assert (
            connection.execute(
                "SELECT count(*) FROM sqlite_master WHERE type = 'table' "
                "AND name = 'project_decommissions'"
            ).fetchone()[0]
            == 0
        )
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert (
            database.scalar(
                "SELECT count(*) FROM sqlite_master WHERE type = 'table' "
                "AND name = 'project_decommissions'"
            )
            == 1
        )
    finally:
        database.close()


def test_migration_0106_leaves_a_legacy_verification_binding_untouched(
    tmp_path: Path,
) -> None:
    """Sol correction 9422976a: 0106 adds ``candidate_sha`` only to
    ``verification_receipts`` -- it must never touch a
    ``verification_receipt`` policy already stored in
    ``work_node_bindings.completion_json`` at schema 105. A binding built
    at 105 with the 7 pre-candidate keys (no ``candidate_sha`` at all)
    upgrades additively: the row, and its ``completion_json`` content,
    come through byte-for-byte unchanged -- schema 106 is purely additive
    on ``verification_receipts``, never a migration of stored policy
    documents (see ``graph_lifecycle._verification_policy``, which
    recognizes this exact shape at READ time instead)."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 105)
    legacy_completion_json = (
        '{"command":"pytest -q","dependency_hash":"' + "b" * 64 + '",'
        '"dirty_patch_hash":"","gate_id":"gate-legacy",'
        '"kind":"verification_receipt","runner_fingerprint":"runner-fp",'
        '"tree_hash":"' + "a" * 40 + '"}'
    )
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO work_nodes(node_id, schema_version, project_key, kind, "
            "issue_id, title, deliverable, authorized, optional, state, "
            "owner_role, claims_json, parked_reason, created_at, updated_at) "
            "VALUES ('roadmap:legacy', 1, 'demo', 'roadmap', NULL, 'Gate', "
            "NULL, 1, 0, 'planned', NULL, '[]', NULL, "
            "'2026-08-28T12:00:00+00:00', '2026-08-28T12:00:00+00:00')"
        )
        connection.execute(
            "INSERT INTO work_node_bindings(node_id, execution_node, "
            "completion_json, revision, updated_at, scope_hash, "
            "checked_sequence, claims_json) VALUES ('roadmap:legacy', "
            "'verification:gate-legacy', ?, 1, "
            "'2026-08-28T12:00:00+00:00', 'scope-hash-1', 0, '[]')",
            (legacy_completion_json,),
        )
        connection.commit()
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        row = database.execute(
            "SELECT completion_json, revision, scope_hash FROM work_node_bindings "
            "WHERE node_id='roadmap:legacy'"
        ).fetchone()
        assert row["completion_json"] == legacy_completion_json
        assert "candidate_sha" not in row["completion_json"]
        assert row["revision"] == 1
        assert row["scope_hash"] == "scope-hash-1"
        assert (
            database.scalar(
                "SELECT count(*) FROM pragma_table_info('work_node_bindings') "
                "WHERE name='candidate_sha'"
            )
            == 0
        )
    finally:
        database.close()


def test_accepted_lineage_reports_migration_maximum_131() -> None:
    """The activation boundary refuses a checkout whose migration maximum
    differs from the live schema; accepted lineage now reads 128 (INFRA-330
    adds 0100 on top of INFRA-327's 0098, this correction slice adds 0101
    on top of that, the Codex provider correction follows in 0102, the
    graph lifecycle in 0103, INFRA-336's repair watermark in 0104,
    INFRA-331's project-decommission table in 0105, INFRA-339 packet 3's
    candidate-identity correction follows as 0106, INFRA-340's same-sha
    attempt ledger as 0107, INFRA-288's aggregate-PR stack tables as 0110,
    INFRA-361's aggregate merge gate (evidence + merge intent) as 0112, and
    INFRA-359's per-execution lead_children rows as 0113 -- 0099 is
    intentionally skipped (claimed and then vacated) so the ledger omits
    it; 0111 is INFRA-349's external-effect claims. Correction 138928fb
    restores 0113 as immutable history (byte-for-byte the reviewed
    aaa5f9f content, no ``reserved`` state) and adds the forward migration
    0114, which rebuilds ``lead_children`` with the resume-reservation
    state and its unique index. INFRA-350's ``journal_identity`` durable
    per-journal identity row rides on top of that as 0115 -- migration
    history is never edited in place, only ever extended. At integration
    with INFRA-364, its own migration (independently developed against
    the same former maximum, 114) is renumbered from its branch-local
    0115 to 0116 so it lands strictly after 0115 rather than colliding
    with it: the durable ci-repair custody table and its two indexes.
    INFRA-375 extends that lineage additively as 0117: a single nullable
    ``escalated_wake_merge_sha`` column on the same table. Sol correction
    558fe7f6 packet 1 extends it once more as 0118: two nullable columns,
    ``reviews.custody_id`` and ``wake_deliveries.stack_aggregate_custody_id``,
    the durable custody-attempt identity a stack admission binding is
    proven against. Correction da7d3bf4 extends it once more as 0119: a
    single nullable ``custody_id`` column on ``aggregate_merge_intents``,
    the durable repair-custody attempt identity a ``ci-repair-merged``
    landing authorization is now proven against. INFRA-381 extends it once
    more as 0120: the new ``candidate_pull_requests`` table (the durable
    per-candidate GitHub pull-request publication journal) and its
    ``(project_key, state)`` index. Correction af0d84c0 extends it once
    more as 0121: a forward migration that rebuilds
    ``candidate_pull_requests`` onto the corrected custody schema 0120
    was restored to its exact reviewed pre-correction shape for --
    widening its natural key to include ``base_ref`` and adding the
    custody-binding columns ``PullPublicationJournal`` requires. INFRA-387
    extends it once more as 0122: the new ``github_merge_effect_inclusions``
    table (the durable link from an approved, included review to the
    completed merge effect its founder review owns) and its ``effect_id``
    index. INFRA-371 correction db630835's typed ``worktree_identity``
    columns on ``worktree_leases``/``subagent_packets`` (also
    independently developed against the same former maximum, 114) is
    renumbered at each integration in turn -- 0117 (after INFRA-364's
    0116), then 0118 once INFRA-375's OWN independently developed 0117
    claimed 117 first on main, then 120 once INFRA-375's own 0118 and
    0119 claimed both of those numbers too, then 122 once INFRA-381's own
    0120 and correction af0d84c0's own 0121 claimed both of those numbers
    in turn, and finally 123 once INFRA-387's own 0122 claimed that
    number too -- landing at the next free number, 123, with no gap left
    in the lineage. INFRA-371 correction 34c0d70b (Sol packet 6) extends
    it once more as 0124: the ``worktree_identity_reseeds`` projection,
    the indexed durable authority for ``identity_reseeded`` event
    deduplication. INFRA-386 extends it once more as 0126: the worktree
    cleanup request queue (seven nullable/defaulted columns on
    ``worktree_leases`` and one partial index); it was developed in
    parallel with INFRA-385 against the same former maximum and took the
    number after INFRA-385's 0125. That 0125 is now a PERMANENT gap:
    INFRA-385's correction deleted the migration and moved the relocation
    claim onto the pre-existing ``cleanup_owner``/``cleanup_claimed_at``
    boundary, so no file ever claims 125 again. Sol correction c7fe139d
    extends it once more as 0127: the ``credential_invocation_fences``
    table (the durable invocation fence every Hermes-side identity writer
    checks inside its own write transaction before reassigning an alias
    binding or a config-directory fingerprint a native credential-renewal
    invocation was validated against) and its two partial indexes -- it
    merged to main before 0126 did, so that is the later-merged LOWER
    number here. INFRA-393 slice 2 ("packets and adapter") extends
    it once more as 0128, the durable ``seat_packets`` table and the
    ``channel_events``/``lead_intake_deliveries`` CHECK widening that
    admits ``HARNESS_PACKET_READY``. Out-of-order numbering is tolerated
    by the runner, which applies every migration file whose version is not
    yet recorded, never only ``version > max``."""

    from hermes_orchestrator.activation import checkout_migration_max

    checkout_root = Path(hermes_orchestrator.db.__file__).resolve().parents[2]
    assert checkout_migration_max(checkout_root) == CURRENT_SCHEMA
    migrations = Path(hermes_orchestrator.db.__file__).with_name("migrations")
    versions = sorted(
        int(path.name.split("_", maxsplit=1)[0])
        for path in migrations.glob("[0-9][0-9][0-9][0-9]_*.sql")
    )
    assert versions[-27:] == _migration_versions_from(109)[-27:]
    assert 99 not in versions
    assert 125 not in versions
    assert 126 in versions
    assert len(versions) == len(set(versions))


def test_a_lower_numbered_migration_merged_later_still_applies(tmp_path: Path) -> None:
    """INFRA-349: two candidates developed in parallel each add a migration
    off the same main; whichever merges second carries a version LOWER
    than one already applied on a database that took the first. The
    runner applies every migration file whose version is not yet recorded
    in ``schema_migrations`` (in file order), never only ``version > max``,
    so the later-merged lower number is not skipped forever."""

    migrations = Path(hermes_orchestrator.db.__file__).with_name("migrations")
    # INFRA-381 shipped the real 0120 (``candidate_pull_requests``),
    # correction af0d84c0 shipped the real 0121 (its custody upgrade),
    # INFRA-387 shipped the real 0122 (``github_merge_effect_inclusions``),
    # and INFRA-371 shipped the real 0123 (worktree identity, renumbered
    # at integration with INFRA-375/INFRA-381/INFRA-387), and INFRA-445
    # slice A shipped the real 0131 (the aggregate integration
    # authority), and INFRA-353 shipped the real 0132 (the project
    # registry). Parallel lanes keep claiming the next free slot, so the
    # probe pair now sits far outside the real range (9133 below 9150,
    # beside the lock-timeout fixture's 9132) and can never collide -- the
    # scenario proven (a later-merged lower version still applies) is
    # unchanged.
    probe = migrations / "9133_probe_lower_number_applies.sql"
    higher_version_probe = migrations / "9150_probe_higher_number_placeholder.sql"
    assert not probe.exists()
    assert not higher_version_probe.exists()
    database = Database.open(tmp_path / "state.db")
    try:
        with database.transaction() as connection:
            # Simulate a database that already took a HIGHER version.
            connection.execute(
                "INSERT INTO schema_migrations(version, applied_at) "
                "VALUES (9150, CURRENT_TIMESTAMP)"
            )
    finally:
        database.close()
    # The recorded-116 boundary (downstream-integration correction)
    # independently reconstructs the custody objects' expected shape at
    # the ledger's own highest recorded version, so the simulated
    # higher version above needs its own migration file present on the
    # next open -- even one, like this placeholder, that never touches
    # custody at all. Written only now (after 9150 is already recorded
    # above), never applied for real, so it never collides with that
    # manual ledger row.
    higher_version_probe.write_text(
        "BEGIN IMMEDIATE;\n"
        "CREATE TABLE probe_9150_placeholder (id INTEGER PRIMARY KEY);\n"
        "INSERT INTO schema_migrations(version, applied_at) "
        "VALUES (9150, CURRENT_TIMESTAMP);\n"
        "COMMIT;\n",
        encoding="utf-8",
    )
    try:
        probe.write_text(
            "BEGIN IMMEDIATE;\n"
            "CREATE TABLE probe_9133 (id INTEGER PRIMARY KEY);\n"
            "INSERT INTO schema_migrations(version, applied_at) "
            "VALUES (9133, CURRENT_TIMESTAMP);\n"
            "COMMIT;\n",
            encoding="utf-8",
        )
        try:
            reopened = Database.open(tmp_path / "state.db")
            try:
                assert reopened.scalar(
                    "SELECT count(*) FROM sqlite_master WHERE name='probe_9133'"
                ) == 1
                assert reopened.scalar(
                    "SELECT count(*) FROM schema_migrations WHERE version=9133"
                ) == 1
                assert reopened.schema_version() == 9150
            finally:
                reopened.close()
            # Replay: already recorded, applied exactly once.
            again = Database.open(tmp_path / "state.db")
            try:
                assert again.scalar(
                    "SELECT count(*) FROM schema_migrations WHERE version=9133"
                ) == 1
            finally:
                again.close()
        finally:
            probe.unlink()
    finally:
        higher_version_probe.unlink()


# --- Sol 30cf7b7d: supported emergency predecessors converge on schema 95 ----

_EMERGENCY_84 = """
BEGIN IMMEDIATE;
ALTER TABLE handoff_execution_permits ADD COLUMN adapter_name TEXT;
ALTER TABLE handoff_execution_permits ADD COLUMN enforcement_ready_at TEXT;
ALTER TABLE handoff_execution_permits ADD COLUMN first_action_class TEXT;
INSERT INTO schema_migrations(version, applied_at)
VALUES (84, '2026-09-10 20:00:41');
COMMIT;
"""


def _permit_columns(connection: sqlite3.Connection) -> list[str]:
    return [
        str(row[1])
        for row in connection.execute("PRAGMA table_info('handoff_execution_permits')")
    ]


def _stage_emergency_predecessor(database_path: Path, accepted_version: int) -> None:
    """Accepted lineage through ``accepted_version`` PLUS the emergency
    runtime's own migration 84 (its three permit columns and its ledger row
    84, which production still carries)."""

    _apply_through(database_path, accepted_version)
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(_EMERGENCY_84)
        assert connection.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0] == accepted_version
        assert _permit_columns(connection)[-3:] == [
            "adapter_name",
            "enforcement_ready_at",
            "first_action_class",
        ]
    finally:
        connection.close()


def _seed_permit_row(database_path: Path) -> None:
    """One permit row carrying values in the carried columns, so the upgrade
    provably preserves data rather than rebuilding the table."""

    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO handoff_execution_permits("
            "permit_id, handoff_id, cell_id, project_key, incumbent_session_id, "
            "replacement_session_id, replacement_profile_alias, state, "
            "issued_at, expires_at, adapter_name, enforcement_ready_at, "
            "first_action_class) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "permit-84",
                "handoff-84",
                "cell-84",
                "demo",
                "incumbent-84",
                "replacement-84",
                "max-b",
                "consumed",
                "2026-09-10T20:00:00+00:00",
                "2026-09-10T21:00:00+00:00",
                "claude-code",
                "2026-09-10T20:01:00+00:00",
                "tool",
            ),
        )
        connection.commit()
    finally:
        connection.close()


def test_schema_93_with_emergency_84_columns_upgrades_to_95_preserving_values(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "state.db"
    _stage_emergency_predecessor(database_path, 93)
    _seed_permit_row(database_path)

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        assert _permit_columns(database._connection).count("adapter_name") == 1
        assert [
            int(row["version"])
            for row in database._connection.execute(
                "SELECT version FROM schema_migrations "
                "WHERE version IN (84, 93, 94, 95) ORDER BY version"
            )
        ] == [84, 93, 94, 95]
        row = database._connection.execute(
            "SELECT adapter_name, enforcement_ready_at, first_action_class "
            "FROM handoff_execution_permits"
        ).fetchone()
        assert tuple(row) == ("claude-code", "2026-09-10T20:01:00+00:00", "tool")
        for name in ("managed_writer_operations", "managed_writer_freezes"):
            assert database.scalar(
                "SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name = ?",
                (name,),
            ) == 1
    finally:
        database.close()


def test_schema_94_with_emergency_84_columns_upgrades_to_95(tmp_path: Path) -> None:
    database_path = tmp_path / "state.db"
    _stage_emergency_predecessor(database_path, 94)

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        assert _permit_columns(database._connection).count("first_action_class") == 1
    finally:
        database.close()


def test_incompatible_existing_permit_column_refuses_before_any_write(
    tmp_path: Path,
) -> None:
    """An already-present column with a different definition is never
    altered or duplicated: the upgrade refuses at the version-95 step with
    the ledger, the table, and 0094's objects exactly as found."""

    from hermes_orchestrator.db import MigrationIncompatible

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 94)
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(
            "ALTER TABLE handoff_execution_permits "
            "ADD COLUMN adapter_name INTEGER NOT NULL DEFAULT 0;"
        )
        before_schema = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        before_ledger = connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()
    finally:
        connection.close()

    with pytest.raises(MigrationIncompatible, match="adapter_name already exists"):
        Database.open(database_path)

    connection = sqlite3.connect(database_path)
    try:
        assert connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall() == before_schema
        assert connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall() == before_ledger
        assert connection.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0] == 94
        assert "enforcement_ready_at" not in _permit_columns(connection)
    finally:
        connection.close()


def test_emergency_predecessor_and_fresh_lineage_converge_on_one_permit_shape(
    tmp_path: Path,
) -> None:
    fresh = Database.open(tmp_path / "fresh.db")
    try:
        fresh_columns = [
            tuple(row)
            for row in fresh._connection.execute(
                "PRAGMA table_info('handoff_execution_permits')"
            )
        ]
    finally:
        fresh.close()
    upgraded_path = tmp_path / "emergency.db"
    _stage_emergency_predecessor(upgraded_path, 93)
    upgraded = Database.open(upgraded_path)
    try:
        assert [
            tuple(row)
            for row in upgraded._connection.execute(
                "PRAGMA table_info('handoff_execution_permits')"
            )
        ] == fresh_columns
        assert upgraded.schema_version() == CURRENT_SCHEMA
    finally:
        upgraded.close()


def test_migration_0110_pins_the_aggregate_pull_requests_table(
    tmp_path: Path,
) -> None:
    """INFRA-288: one row per project designating its aggregate PR.

    ``project_key`` is the PK (one designation per project); ``state`` is
    a closed enum; ``revision`` is the CAS anchor every ``stack`` call
    must pin.
    """

    database = Database.open(tmp_path / "state.db")
    try:
        columns = {
            str(row["name"]): (str(row["type"]), int(row["notnull"]))
            for row in database.execute(
                "PRAGMA table_info(aggregate_pull_requests)"
            ).fetchall()
        }
        assert columns == {
            "project_key": ("TEXT", 0),
            "repository": ("TEXT", 1),
            "pr_number": ("INTEGER", 1),
            "branch": ("TEXT", 1),
            "base_branch": ("TEXT", 1),
            "head_sha": ("TEXT", 1),
            "revision": ("INTEGER", 1),
            # Sol correction 23a25779 packet 2: the DESIGNATION revision
            # is distinct from the head-publication revision above.
            "designation_revision": ("INTEGER", 1),
            "designated_at": ("TEXT", 1),
            "designated_by": ("TEXT", 1),
            "state": ("TEXT", 1),
            "updated_at": ("TEXT", 1),
            # packet 1: the explicit founding-review identity.
            "founding_review_id": ("TEXT", 0),
            # Sol correction b0507ba1 packet 1: the founding CANDIDATE
            # sha bound by an early designate (before any review row
            # exists for it), and the exact combined head that
            # ``aggregate-pr finalize`` authorized for the founding merge.
            "founding_candidate_sha": ("TEXT", 0),
            "finalized_head_sha": ("TEXT", 0),
            # packet 3: the durable combined-head publication intent.
            "intent_state": ("TEXT", 1),
            "intent_prior_head_sha": ("TEXT", 0),
            "intent_head_sha": ("TEXT", 0),
            "intent_candidate_sha": ("TEXT", 0),
            "intent_review_id": ("TEXT", 0),
            "intent_renewed_review_id": ("TEXT", 0),
            "intent_created_at": ("TEXT", 0),
            # packet 4: the founding merge's landing proof.
            "landed_merge_sha": ("TEXT", 0),
            "landed_combined_head_sha": ("TEXT", 0),
            "landed_relation": ("TEXT", 0),
            # INFRA-445 slice A (migration 0131): WHO authorizes this
            # designation's combined head, and the empty seed commit the
            # Reviewer-owned integration branch was opened at. Both are
            # additive ALTERs; ``authority_kind`` is NOT NULL DEFAULT
            # 'founder', so every row written before 0131 reads exactly
            # as it always did.
            "authority_kind": ("TEXT", 1),
            "integration_seed_sha": ("TEXT", 0),
        }

        def insert(project_key: str, state: str) -> str:
            head_sha = "aa" + "0" * 38
            return (
                "INSERT INTO aggregate_pull_requests(project_key, "
                "repository, pr_number, branch, base_branch, head_sha, "
                "revision, designated_at, designated_by, state, "
                f"updated_at) VALUES ('{project_key}', 'owner/demo', 3605, "
                f"'feature/1ALL-3276', 'main', '{head_sha}', 1, "
                "'2026-09-10T00:00:00+00:00', 'operator', "
                f"'{state}', '2026-09-10T00:00:00+00:00')"
            )

        with database.transaction() as connection:
            connection.execute(insert("demo", "accepting"))
        # Sol correction b0507ba1 packet 1: 'finalizing' and 'settling'
        # are both inside the closed lifecycle enum.
        with database.transaction() as connection:
            connection.execute(insert("finalizing-project", "finalizing"))
        with database.transaction() as connection:
            connection.execute(insert("settling-project", "settling"))
        violations = (
            insert("demo", "accepting"),  # duplicate PK: one row per project
            insert("other", "pending"),  # state outside the closed enum
            # the pre-correction 'open' state is no longer in the enum
            insert("legacy", "open"),
            # the publication intent state is a closed enum too
            insert("intent-project", "accepting").replace(
                "state, updated_at) VALUES", "state, intent_state, updated_at"
                ") VALUES"
            ).replace(
                "'accepting', '2026-09-10T00:00:00+00:00')",
                "'accepting', 'invented', '2026-09-10T00:00:00+00:00')",
            ),
        )
        for violating in violations:
            try:
                with database.transaction() as connection:
                    connection.execute(violating)
                raise AssertionError("constraint violation was accepted")
            except sqlite3.IntegrityError:
                pass
    finally:
        database.close()


def test_migration_0110_pins_the_aggregate_stack_members_table(
    tmp_path: Path,
) -> None:
    """INFRA-288: one row per (project, aggregate PR, candidate).

    ``incorporation_kind`` and ``state`` are closed enums; the composite
    PK forbids stacking the same candidate onto the same PR twice.
    """

    database = Database.open(tmp_path / "state.db")
    try:
        columns = {
            str(row["name"]): (str(row["type"]), int(row["notnull"]))
            for row in database.execute(
                "PRAGMA table_info(aggregate_stack_members)"
            ).fetchall()
        }
        assert columns == {
            "project_key": ("TEXT", 1),
            "pr_number": ("INTEGER", 1),
            "candidate_sha": ("TEXT", 1),
            "issue_id": ("TEXT", 1),
            "review_id": ("TEXT", 1),
            "stacked_head_sha": ("TEXT", 1),
            "position": ("INTEGER", 1),
            "incorporation_kind": ("TEXT", 1),
            # INFRA-445 slice A (migration 0131): ``needs_renewed_review``
            # is gone -- slice D deleted its last reader and left the
            # physical column for 0131's table rebuild, which the widened
            # ``state`` CHECK needed anyway.
            "state": ("TEXT", 1),
            # Sol correction 23a25779 packet 3: the renewed candidate
            # that superseded this member, written exactly once.
            "superseded_by_candidate_sha": ("TEXT", 0),
            "stacked_at": ("TEXT", 1),
            "updated_at": ("TEXT", 1),
        }

        def insert(candidate_sha: str, kind: str, state: str) -> str:
            stacked_head_sha = "bb" + "0" * 38
            return (
                "INSERT INTO aggregate_stack_members(project_key, "
                "pr_number, candidate_sha, issue_id, review_id, "
                "stacked_head_sha, position, incorporation_kind, "
                "state, stacked_at, updated_at) "
                f"VALUES ('demo', 3605, '{candidate_sha}', 'ENG-1', "
                f"'review:demo:evt-1', '{stacked_head_sha}', 1, '{kind}', "
                f"'{state}', '2026-09-10T00:00:00+00:00', "
                "'2026-09-10T00:00:00+00:00')"
            )

        with database.transaction() as connection:
            connection.execute(insert("cc" + "0" * 38, "ancestor", "stacked"))
        violations = (
            # duplicate (project, pr, candidate): the composite PK holds
            insert("cc" + "0" * 38, "ancestor", "stacked"),
            # incorporation_kind outside the closed enum
            insert("dd" + "0" * 38, "invented", "stacked"),
            # state outside the closed enum
            insert("ee" + "0" * 38, "ancestor", "pending"),
        )
        # INFRA-445 slice A (migration 0131): 'excluded' -- the terminal a
        # member reaches when the Reviewer drops it from a combined head
        # and returns it to its Builder -- is INSIDE the widened enum.
        with database.transaction() as connection:
            connection.execute(insert("ff" + "0" * 38, "ancestor", "excluded"))
        for violating in violations:
            try:
                with database.transaction() as connection:
                    connection.execute(violating)
                raise AssertionError("constraint violation was accepted")
            except sqlite3.IntegrityError:
                pass
    finally:
        database.close()


def test_migration_0110_adds_reviews_stack_columns_nullable(
    tmp_path: Path,
) -> None:
    """``stack_state``/``aggregate_pr_number``/``aggregate_revision``
    default NULL: an ordinary, non-stacked review row is entirely
    unaffected by this migration."""

    database = Database.open(tmp_path / "state.db")
    try:
        columns = {
            str(row["name"]): (str(row["type"]), int(row["notnull"]))
            for row in database.execute("PRAGMA table_info(reviews)").fetchall()
        }
        assert columns["stack_state"] == ("TEXT", 0)
        assert columns["aggregate_pr_number"] == ("INTEGER", 0)
        # Sol correction 23a25779 packet 2: the admission binding's
        # designation revision, persisted on the review row itself.
        assert columns["aggregate_revision"] == ("INTEGER", 0)
    finally:
        database.close()


def test_migration_0110_applies_additively_on_a_schema_109_database(
    tmp_path: Path,
) -> None:
    """A live database left at schema 109 upgrades to the head additively.

    ``Database.open`` applies the whole remaining lineage, so this now
    spans 0110 AND INFRA-349's 0111: only the new tables, the new index,
    and the new nullable columns appear, and nothing existing is
    rewritten apart from the tables those columns were added to."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 109)
    connection = sqlite3.connect(database_path)
    try:
        before = {
            (row[0], row[1]): " ".join(row[2].split())
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        after = {
            (row["type"], row["name"]): " ".join(row["sql"].split())
            for row in database._connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        database.close()
    added = set(after) - set(before)
    assert added >= {
        ("table", "aggregate_pull_requests"),
        ("table", "aggregate_stack_members"),
        ("index", "aggregate_stack_members_pr_idx"),
        ("index", "aggregate_stack_members_review_idx"),
        # INFRA-361 (Sol correction 0d222b2c packet 1): 0112 rides the
        # same additive upgrade with the founding merge gate's evidence
        # and merge-intent ledgers.
        ("table", "aggregate_merge_evidence"),
        ("table", "aggregate_merge_intents"),
        ("index", "aggregate_merge_intents_live_idx"),
        ("index", "aggregate_merge_intents_merge_idx"),
        # INFRA-349 (0111): the per-issue execution-claim probe's index.
        ("index", "external_effects_claim_idx"),
        # INFRA-359 (migration 0113): one lead_children row per execution; the
        # live-set index and the one-execution-per-invocation partial unique index.
        ("index", "lead_children_live"),
        ("index", "lead_children_invocation"),
        ("index", "lead_children_reserved"),
        # INFRA-350 (migration 0115): the durable per-journal identity
        # row -- one journal_id, minted by the migration itself, never
        # by application code.
        ("table", "journal_identity"),
        ("table", "journal_prune_proofs"),
        # INFRA-364 (migration 0116, renumbered on top of 350's 0115):
        # the ci-repair custody table and its at-most-one-live-row-
        # per-project index. INFRA-375's 0117 rides the same additive
        # upgrade, only ALTERing this ALSO-new table, so it contributes
        # no further entry here.
        ("table", "ci_repair_custody"),
        ("index", "ci_repair_custody_live_idx"),
        ("index", "ci_repair_custody_pr_idx"),
        # INFRA-381 (migration 0120): the durable per-candidate GitHub
        # pull-request publication journal and its project/state index.
        ("table", "candidate_pull_requests"),
        ("index", "candidate_pull_requests_project_state_idx"),
        # INFRA-387 (migration 0122): the durable included-review ->
        # founder merge-effect link and its effect index.
        ("table", "github_merge_effect_inclusions"),
        ("index", "github_merge_effect_inclusions_effect_idx"),
        # INFRA-371 correction 18656c91 P3 (migration 0123): one partial
        # index per table on ``worktree_identity IS NULL``.
        ("index", "worktree_leases_identity_pending_idx"),
        ("index", "worktree_leases_identity_pending_project_idx"),
        ("index", "subagent_packets_identity_pending_idx"),
        ("index", "subagent_packets_identity_pending_project_idx"),
        ("index", "subagent_packets_project_state_idx"),
        # Correction 97071647 (P3): a covering composite index per table
        # for the legacy claims_json conversion's own historical-
        # uniqueness lookup, plus a VIRTUAL generated
        # ``claims_worktree_pending`` column and its partial index on
        # ``work_nodes``/``work_node_bindings`` so the standalone
        # repair's third batch is an index range scan too.
        ("index", "worktree_leases_project_path_idx"),
        ("index", "subagent_packets_project_worktree_idx"),
        ("index", "work_nodes_worktree_pending_idx"),
        ("index", "work_node_bindings_worktree_pending_idx"),
        # Correction 4bb79c5b (P2): a project-keyed partial index on
        # ``work_nodes`` for the scoped third-batch select/count, plus
        # a plain (project_key, node_id) index driving the bindings
        # discovery query outside the repair's own write lock.
        ("index", "work_nodes_worktree_pending_project_idx"),
        ("index", "work_nodes_project_node_idx"),
        # Correction 3f756037 (P3): ``work_node_bindings`` now durably
        # carries its own ``project_key`` column with a matching
        # partial index, so a project-scoped binding discovery seeks
        # directly into its own pending rows instead of joining
        # through ``work_nodes``.
        ("index", "work_node_bindings_worktree_pending_project_idx"),
        # Correction 3f756037 (P2): the canonical ``checkout_key``
        # comparison column per table, plus its keyed and
        # not-yet-keyed partial indexes.
        ("index", "worktree_leases_checkout_key_idx"),
        ("index", "worktree_leases_checkout_key_pending_idx"),
        ("index", "subagent_packets_checkout_key_idx"),
        ("index", "subagent_packets_checkout_key_pending_idx"),
        # INFRA-371 correction 34c0d70b (migration 0124, Sol packet 6): the
        # indexed identity_reseeded dedupe projection, one row per
        # reseeded identity (its PRIMARY KEY is the lookup).
        ("table", "worktree_identity_reseeds"),
        # INFRA-386 (migration 0126): the cleanup request queue's own
        # partial index; its columns ALTER the pre-existing
        # ``worktree_leases``, counted in the changed set below.
        ("index", "worktree_leases_cleanup_requested_idx"),
        # Sol correction c7fe139d (migration 0127): the durable
        # invocation fence table and its two partial indexes.
        ("table", "credential_invocation_fences"),
        ("index", "credential_invocation_fences_active_alias"),
        ("index", "credential_invocation_fences_active_config_dir"),
        # INFRA-393 slice 2 (migration 0128): the durable seat-packets
        # table and its three indexes (seat/generation/state liveness,
        # session/packet lookup, and the receipt-id admission lookup).
        ("table", "seat_packets"),
        ("index", "seat_packets_seat_state_idx"),
        ("index", "seat_packets_session_idx"),
        ("index", "seat_packets_receipt_idx"),
        # INFRA-429 (migration 0130): the (event_type, aggregate_id,
        # sequence) index on ``events`` -- the only object 0130 adds.
        ("index", "events_type_aggregate_idx"),
        # INFRA-353 (migration 0132): the dashboard project registry
        # and its idempotency-keyed operation journal.
        ("table", "project_registrations"),
        ("table", "project_operations"),
        ("index", "project_operations_by_project"),
        ("table", "profile_revisions"),
        ("table", "profile_rollouts"),
        ("index", "profile_rollouts_scope"),
        ("index", "profile_rollouts_one_revert"),
        ("table", "profile_duo_pins"),
        # Correction 3e61578c packet 4: the durable no-op-apply idempotency
        # journal, added to this same (unreleased) migration 0134.
        ("table", "profile_noop_applies"),
        # INFRA-559 (migration 0136): the daemon job table.
        ("table", "background_jobs"),
    }
    changed = {key for key in set(before) & set(after) if before[key] != after[key]}
    # Sol correction b0507ba1 packet 2: ``wake_deliveries`` also gains
    # three nullable columns -- the durable stack admission binding,
    # written by the very transaction that admits the wake. INFRA-375's
    # 0118 (Sol correction 558fe7f6 packet 1) ALTERs both ``reviews`` and
    # ``wake_deliveries`` again to add ``custody_id``/
    # ``stack_aggregate_custody_id``, so neither contributes a further
    # entry here.
    # INFRA-349 (0111): ``external_effects`` gains the two nullable
    # execution-claim columns in the same additive way.
    # INFRA-359 (0113): ``lead_children`` is rebuilt with a new primary key.
    # INFRA-371 (migration 0123): ``worktree_leases``/``subagent_packets``
    # each gain the nullable typed ``worktree_identity`` column,
    # and INFRA-386's own 0126 ALTERs ``worktree_leases`` once more for
    # its request/retention columns -- still one changed-object entry.
    assert changed == {
        ("table", "reviews"),
        ("table", "wake_deliveries"),
        ("table", "external_effects"),
        ("table", "lead_children"),
        ("table", "worktree_leases"),
        ("table", "subagent_packets"),
        # Correction 97071647 (P3): ``work_nodes``/``work_node_bindings``
        # both predate this baseline and gain a VIRTUAL generated
        # ``claims_worktree_pending`` column by ALTER TABLE, not a new
        # object.
        ("table", "work_nodes"),
        ("table", "work_node_bindings"),
        ("table", "channel_events"),
        ("table", "lead_intake_deliveries"),
        # INFRA-396 (migration 0129): the three lane_role CHECK
        # constraints are dropped so a ``review`` lane may exist, by
        # SQLite table rebuild -- every column, default, other CHECK,
        # index and row is preserved verbatim, so only the DDL text of
        # these three pre-existing tables changes.
        ("table", "profile_leases"),
        ("table", "cmux_surface_bindings"),
        ("table", "cmux_activation_intents"),
        # INFRA-526 (migration 0135): project_teams is rebuilt to widen
        # its state CHECK to admit builder_bound/reviewer_bound -- every
        # column, default, index and row is preserved verbatim, so only
        # its DDL text changes.
        ("table", "project_teams"),
        # INFRA-586 (migration 0139): profile_capacity_observations is
        # rebuilt to widen its source CHECK to admit usage_census and add
        # the nullable account_alias/used_percent columns -- every column,
        # other CHECK, index and row is preserved verbatim, so only its
        # DDL text changes.
        ("table", "profile_capacity_observations"),
    }


def test_migration_0111_pins_the_external_effect_claim_columns(
    tmp_path: Path,
) -> None:
    """INFRA-349 (Sol correction a08be9ae packet 2): the durable EXECUTION
    CLAIM on the Linear projection journal. Two nullable columns on the
    existing ``external_effects`` row -- no new table, no second registry
    -- plus the index the per-ISSUE exclusivity probe reads."""

    database = Database.open(tmp_path / "state.db")
    try:
        # 0111-0131 all apply here.
        assert database.schema_version() == CURRENT_SCHEMA
        columns = _columns(database, "external_effects")
        assert columns == [
            "effect_id",
            "adapter",
            "operation",
            "target",
            "state",
            "request_json",
            "response_json",
            "created_at",
            "updated_at",
            "claim_owner",
            "claim_expires_at",
        ]
        # Both are nullable and default to "unclaimed", so every row that
        # predates this migration is immediately claimable.
        notnull = {
            str(row["name"]): (int(row["notnull"]), row["dflt_value"])
            for row in database._connection.execute(
                "PRAGMA table_info('external_effects')"
            )
        }
        assert notnull["claim_owner"] == (0, None)
        assert notnull["claim_expires_at"] == (0, None)
        indexes = {
            str(row[0])
            for row in database._connection.execute(
                "SELECT name FROM sqlite_master WHERE tbl_name = "
                "'external_effects' AND type = 'index' "
                "AND name NOT LIKE 'sqlite_%'"
            )
        }
        assert indexes == {"external_effects_claim_idx"}
    finally:
        database.close()


def test_migration_0111_applies_additively_on_a_schema_110_database(
    tmp_path: Path,
) -> None:
    """A live database left at schema 110 upgrades 110 -> 111 additively:
    only the two nullable claim columns and their index appear, and the
    only object rewritten is ``external_effects`` itself."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 110)
    connection = sqlite3.connect(database_path)
    try:
        before = {
            (row[0], row[1]): " ".join(row[2].split())
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
        rows_before = connection.execute(
            "SELECT count(*) FROM schema_migrations"
        ).fetchone()[0]
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        # 0111, 0112, 0113, 0114, 0115, 0116, 0117, 0118, 0119, 0120, 0121,
        # 0122, 0123, 0124, INFRA-386's own 0126, Sol correction
        # c7fe139d's own 0127, INFRA-393 slice 2's own 0128, INFRA-396's
        # own 0129, INFRA-429's own 0130 and INFRA-445 slice A's own 0131
        # all apply here (0125 is a permanent gap -- INFRA-385's
        # correction deleted that migration).
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        assert (
            database.scalar("SELECT count(*) FROM schema_migrations")
            # 0111-0124 and 0126 onwards all apply here; the count is dynamic
            # based on available migrations, so gaps like 0125 fall out naturally.
            == rows_before + len(_migration_versions_from(111))
        )
        after = {
            (row["type"], row["name"]): " ".join(row["sql"].split())
            for row in database._connection.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"
            )
        }
    finally:
        database.close()

    assert set(after) - set(before) >= {
        ("index", "external_effects_claim_idx"),
        # 0112 (INFRA-361) rides the same additive upgrade on this branch.
        ("table", "aggregate_merge_evidence"),
        ("table", "aggregate_merge_intents"),
        ("index", "aggregate_merge_intents_live_idx"),
        ("index", "aggregate_merge_intents_merge_idx"),
        # INFRA-359 (migration 0113): one lead_children row per execution; the
        # live-set index and the one-execution-per-invocation partial unique
        # index. Correction 138928fb (migration 0114) rebuilds the table a
        # second time to add the resume-reservation state and its
        # ``lead_children_reserved`` unique index.
        ("index", "lead_children_live"),
        ("index", "lead_children_invocation"),
        ("index", "lead_children_reserved"),
        # INFRA-350 (migration 0115): the durable per-journal identity
        # row -- one journal_id, minted by the migration itself, never
        # by application code.
        ("table", "journal_identity"),
        ("table", "journal_prune_proofs"),
        # INFRA-364 (migration 0116, renumbered on top of 350's 0115):
        # the ci-repair custody table and its at-most-one-live-row-
        # per-project index. INFRA-375's 0117 rides the same additive
        # upgrade, only ALTERing this ALSO-new table, so it contributes
        # no further entry here.
        ("table", "ci_repair_custody"),
        ("index", "ci_repair_custody_live_idx"),
        ("index", "ci_repair_custody_pr_idx"),
        # INFRA-381 (migration 0120): the durable per-candidate GitHub
        # pull-request publication journal and its project/state index.
        ("table", "candidate_pull_requests"),
        ("index", "candidate_pull_requests_project_state_idx"),
        # INFRA-387 (migration 0122): the durable included-review ->
        # founder merge-effect link and its effect index.
        ("table", "github_merge_effect_inclusions"),
        ("index", "github_merge_effect_inclusions_effect_idx"),
        # INFRA-371 correction 18656c91 P3 (migration 0123): one partial
        # index per table on ``worktree_identity IS NULL``.
        ("index", "worktree_leases_identity_pending_idx"),
        ("index", "worktree_leases_identity_pending_project_idx"),
        ("index", "subagent_packets_identity_pending_idx"),
        ("index", "subagent_packets_identity_pending_project_idx"),
        ("index", "subagent_packets_project_state_idx"),
        # Correction 97071647 (P3): a covering composite index per table
        # for the legacy claims_json conversion's own historical-
        # uniqueness lookup, plus a VIRTUAL generated
        # ``claims_worktree_pending`` column and its partial index on
        # ``work_nodes``/``work_node_bindings`` so the standalone
        # repair's third batch is an index range scan too.
        ("index", "worktree_leases_project_path_idx"),
        ("index", "subagent_packets_project_worktree_idx"),
        ("index", "work_nodes_worktree_pending_idx"),
        ("index", "work_node_bindings_worktree_pending_idx"),
        # Correction 4bb79c5b (P2): a project-keyed partial index on
        # ``work_nodes`` for the scoped third-batch select/count, plus
        # a plain (project_key, node_id) index driving the bindings
        # discovery query outside the repair's own write lock.
        ("index", "work_nodes_worktree_pending_project_idx"),
        ("index", "work_nodes_project_node_idx"),
        # Correction 3f756037 (P3): ``work_node_bindings`` now durably
        # carries its own ``project_key`` column with a matching
        # partial index, so a project-scoped binding discovery seeks
        # directly into its own pending rows instead of joining
        # through ``work_nodes``.
        ("index", "work_node_bindings_worktree_pending_project_idx"),
        # Correction 3f756037 (P2): the canonical ``checkout_key``
        # comparison column per table, plus its keyed and
        # not-yet-keyed partial indexes.
        ("index", "worktree_leases_checkout_key_idx"),
        ("index", "worktree_leases_checkout_key_pending_idx"),
        ("index", "subagent_packets_checkout_key_idx"),
        ("index", "subagent_packets_checkout_key_pending_idx"),
        # INFRA-371 correction 34c0d70b (migration 0124, Sol packet 6): the
        # indexed identity_reseeded dedupe projection, one row per
        # reseeded identity (its PRIMARY KEY is the lookup).
        ("table", "worktree_identity_reseeds"),
        # INFRA-386 (migration 0126): the cleanup request queue's own
        # partial index; its columns ALTER the pre-existing
        # ``worktree_leases``, counted in the changed set below.
        ("index", "worktree_leases_cleanup_requested_idx"),
        # Sol correction c7fe139d (migration 0127): the durable
        # invocation fence table and its two partial indexes.
        ("table", "credential_invocation_fences"),
        ("index", "credential_invocation_fences_active_alias"),
        ("index", "credential_invocation_fences_active_config_dir"),
        # INFRA-393 slice 2 (migration 0128): the durable seat-packets
        # table and its three indexes (seat/generation/state liveness,
        # session/packet lookup, and the receipt-id admission lookup).
        ("table", "seat_packets"),
        ("index", "seat_packets_seat_state_idx"),
        ("index", "seat_packets_session_idx"),
        ("index", "seat_packets_receipt_idx"),
        # INFRA-429 (migration 0130): the (event_type, aggregate_id,
        # sequence) index on ``events`` -- the only object 0130 adds.
        ("index", "events_type_aggregate_idx"),
        # INFRA-353 (migration 0132): the dashboard project registry
        # and its idempotency-keyed operation journal.
        ("table", "project_registrations"),
        ("table", "project_operations"),
        ("index", "project_operations_by_project"),
        ("table", "profile_revisions"),
        ("table", "profile_rollouts"),
        ("index", "profile_rollouts_scope"),
        ("index", "profile_rollouts_one_revert"),
        ("table", "profile_duo_pins"),
        # Correction 3e61578c packet 4: the durable no-op-apply idempotency
        # journal, added to this same (unreleased) migration 0134.
        ("table", "profile_noop_applies"),
        # INFRA-559 (migration 0136): the daemon job table.
        ("table", "background_jobs"),
    }
    changed = {key for key in set(before) & set(after) if before[key] != after[key]}
    assert changed == {
        ("table", "external_effects"),
        # INFRA-359 (migration 0113, then again by 0114): ``lead_children``
        # is rebuilt with a new primary key (session_id, child_id,
        # execution) instead of (session_id, child_id), so its DDL text
        # changes; 0114 rebuilds it a second time to widen the ``state``
        # CHECK, so only the final shape is compared here.
        ("table", "lead_children"),
        # INFRA-375's own 0118 (Sol correction 558fe7f6 packet 1) ALTERs
        # the pre-existing ``reviews``/``wake_deliveries`` tables (both
        # already present at schema 110) to add ``custody_id``/
        # ``stack_aggregate_custody_id``. 0119 (correction da7d3bf4)
        # ALTERs ``aggregate_merge_intents`` to add its own ``custody_id``
        # (already new at this schema, so it stays in ``added`` above).
        # INFRA-371 (migration 0123): ``worktree_leases``/
        # ``subagent_packets`` each gain the nullable typed
        # ``worktree_identity`` column.
        ("table", "reviews"),
        ("table", "wake_deliveries"),
        # INFRA-386 (0126): ``worktree_leases`` gains its request/retention
        # columns by ALTER TABLE too.
        ("table", "worktree_leases"),
        ("table", "subagent_packets"),
        # Correction 97071647 (P3): ``work_nodes``/``work_node_bindings``
        # both predate this baseline and gain a VIRTUAL generated
        # ``claims_worktree_pending`` column by ALTER TABLE, not a new
        # object.
        ("table", "work_nodes"),
        ("table", "work_node_bindings"),
        ("table", "channel_events"),
        ("table", "lead_intake_deliveries"),
        # INFRA-396 (migration 0129): the three lane_role CHECK
        # constraints are dropped so a ``review`` lane may exist, by
        # SQLite table rebuild -- every column, default, other CHECK,
        # index and row is preserved verbatim, so only the DDL text of
        # these three pre-existing tables changes.
        ("table", "profile_leases"),
        ("table", "cmux_surface_bindings"),
        ("table", "cmux_activation_intents"),
        # INFRA-445 slice A (migration 0131): both aggregate tables
        # predate this baseline (0110), so the two new columns on
        # ``aggregate_pull_requests`` and the
        # ``aggregate_stack_members`` rebuild only change DDL text.
        ("table", "aggregate_pull_requests"),
        ("table", "aggregate_stack_members"),
        # INFRA-526 (migration 0135): project_teams is rebuilt to widen
        # its state CHECK to admit builder_bound/reviewer_bound -- every
        # column, default, index and row is preserved verbatim, so only
        # its DDL text changes.
        ("table", "project_teams"),
        # INFRA-586 (migration 0139): profile_capacity_observations is
        # rebuilt to widen its source CHECK to admit usage_census and add
        # the nullable account_alias/used_percent columns -- every column,
        # other CHECK, index and row is preserved verbatim, so only its
        # DDL text changes.
        ("table", "profile_capacity_observations"),
    }


def test_migration_0113_backfills_only_sole_unshared_invocations(
    tmp_path: Path,
) -> None:
    """INFRA-359 (pre-submission critique finding 1): the 0113 backfill
    binds a legacy ``lead_children`` row to an invocation ONLY when the
    evidence ledger names exactly one invocation for that child and no
    other child in the session names the same one. The shared-invocation
    shape migration 0097 documents as real ambiguity must leave BOTH rows
    unbound, so the partial unique index can never refuse the migration;
    a child with two evidenced invocations stays unbound too, and every
    legacy row becomes execution 1 with ``stop_observed = 1``."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 112)
    connection = sqlite3.connect(database_path)
    try:
        started = "2026-09-16T00:00:00+00:00"
        rows = [
            ("s1", "sole", "completed", started, "2026-09-16T00:01:00+00:00"),
            ("s1", "twice", "completed", started, "2026-09-16T00:02:00+00:00"),
            ("s1", "shared-a", "started", started, None),
            ("s1", "shared-b", "completed", started, "2026-09-16T00:03:00+00:00"),
            ("s2", "other", "started", started, None),
        ]
        connection.executemany(
            "INSERT INTO lead_children(session_id, child_id, state, started_at, "
            "completed_at) VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        invocations = [
            ("s1", "sole", "toolu_sole", "launch_result"),
            ("s1", "twice", "toolu_twice_1", "launch_result"),
            ("s1", "twice", "toolu_twice_2", "notification"),
            ("s1", "shared-a", "toolu_shared", "launch_result"),
            ("s1", "shared-b", "toolu_shared", "notification"),
            # The same invocation id in ANOTHER session is not sharing.
            ("s2", "other", "toolu_sole", "launch_result"),
        ]
        connection.executemany(
            "INSERT INTO lead_child_invocations(session_id, child_id, tool_use_id, "
            "source, bound_at) VALUES (?, ?, ?, ?, '2026-09-16T00:00:30+00:00')",
            invocations,
        )
        connection.commit()
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        migrated = {
            (str(row["session_id"]), str(row["child_id"])): (
                int(row["execution"]),
                str(row["state"]),
                row["tool_use_id"],
                int(row["stop_observed"]),
            )
            for row in database._connection.execute(
                "SELECT session_id, child_id, execution, state, tool_use_id, "
                "stop_observed FROM lead_children"
            )
        }
    finally:
        database.close()
    assert migrated == {
        ("s1", "sole"): (1, "completed", "toolu_sole", 1),
        ("s1", "twice"): (1, "completed", None, 1),
        ("s1", "shared-a"): (1, "started", None, 1),
        ("s1", "shared-b"): (1, "completed", None, 1),
        ("s2", "other"): (1, "started", "toolu_sole", 1),
    }


# --- INFRA-359 correction 138928fb: migration 0114 rebuilds lead_children --


def _seed_former_0113_lead_children(database_path: Path) -> None:
    """Stage a database exactly as the REVIEWED, immutable 0113 leaves it
    (no ``reserved`` state, no ``lead_children_reserved`` index -- the
    live Hermes database's exact shape) with a few executions: distinct
    bound tool-use ids, and one still unbound (NULL), matching the
    backfill's documented "stays NULL" case."""

    _apply_through(database_path, 113)
    connection = sqlite3.connect(database_path)
    try:
        started = "2026-09-16T00:00:00+00:00"
        connection.executemany(
            "INSERT INTO lead_children(session_id, child_id, execution, state, "
            "started_at, completed_at, tool_use_id, stop_observed) VALUES "
            "(?, ?, 1, ?, ?, ?, ?, 1)",
            [
                ("s1", "c1", "completed", started, "2026-09-16T00:01:00+00:00",
                 "toolu_c1"),
                ("s1", "c2", "completed", started, "2026-09-16T00:02:00+00:00",
                 "toolu_c2"),
                ("s1", "c3", "started", started, None, None),
            ],
        )
        connection.commit()
    finally:
        connection.close()


def test_migration_0114_adds_reserved_state_on_a_former_0113_database(
    tmp_path: Path,
) -> None:
    """The Merger's packet (correction 138928fb): 0113 is restored
    immutable, byte-for-byte the reviewed aaa5f9f content -- the exact
    shape the live Hermes database already applied, with the OLD CHECK
    (``state IN ('started', 'completed')``) and no reservation index. On
    such a database, ``Database.open`` now finds 0114 unapplied and
    upgrades it: the accepted maximum becomes 114, both new-shape
    invariants exist as real sqlite objects, and a resume reservation
    -- the write ``ResumeGate.decide_resume`` performs -- can now be
    inserted without the ``IntegrityError`` the old CHECK constraint
    raised."""

    database_path = tmp_path / "state.db"
    _seed_former_0113_lead_children(database_path)

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        index_names = {
            str(row["name"])
            for row in database.execute(
                "SELECT name FROM sqlite_master WHERE tbl_name = 'lead_children' "
                "AND type = 'index' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        assert index_names == {
            "lead_children_live",
            "lead_children_invocation",
            "lead_children_reserved",
        }

        # A resume reservation -- exactly ResumeGate.decide_resume's write
        # -- now succeeds where the former 0113 CHECK constraint refused it.
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_children(session_id, child_id, execution, "
                "state, started_at, tool_use_id, stop_observed) VALUES "
                "('s1', 'c1', 2, 'reserved', '2026-09-16T00:05:00+00:00', "
                "'toolu_c1_resume', 1)"
            )

        # lead_children_reserved: at most one reserved execution per child.
        with (
            pytest.raises(sqlite3.IntegrityError),
            database.transaction() as connection,
        ):
            connection.execute(
                "INSERT INTO lead_children(session_id, child_id, execution, "
                "state, started_at, tool_use_id, stop_observed) VALUES "
                "('s1', 'c1', 3, 'reserved', '2026-09-16T00:06:00+00:00', "
                "'toolu_c1_resume_2', 1)"
            )

        # lead_children_invocation: at most one execution per tool_use_id
        # in a session, reservations included.
        with (
            pytest.raises(sqlite3.IntegrityError),
            database.transaction() as connection,
        ):
            connection.execute(
                "INSERT INTO lead_children(session_id, child_id, execution, "
                "state, started_at, tool_use_id, stop_observed) VALUES "
                "('s1', 'c2', 2, 'reserved', '2026-09-16T00:07:00+00:00', "
                "'toolu_c1_resume', 1)"
            )
    finally:
        database.close()


def test_migration_0114_reopen_of_the_upgraded_database_writes_nothing(
    tmp_path: Path,
) -> None:
    """Replay is exact: reopening a database this test already upgraded
    from the former 0113 to 114 applies no further migration, writes
    nothing, and leaves every execution row -- including each bound or
    unbound ``tool_use_id`` -- exactly as the upgrade left it."""

    database_path = tmp_path / "state.db"
    _seed_former_0113_lead_children(database_path)

    upgraded = Database.open(database_path)
    try:
        assert upgraded.schema_version() == CURRENT_SCHEMA
        rows_after_upgrade = [
            tuple(row)
            for row in upgraded.execute(
                "SELECT session_id, child_id, execution, state, tool_use_id, "
                "stop_observed FROM lead_children ORDER BY session_id, child_id"
            ).fetchall()
        ]
        ledger_after_upgrade = [
            tuple(row)
            for row in upgraded.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
    finally:
        upgraded.close()

    reopened = Database.open(database_path)
    try:
        assert reopened.schema_version() == CURRENT_SCHEMA
        assert reopened._connection.total_changes == 0
        assert [
            tuple(row)
            for row in reopened.execute(
                "SELECT session_id, child_id, execution, state, tool_use_id, "
                "stop_observed FROM lead_children ORDER BY session_id, child_id"
            ).fetchall()
        ] == rows_after_upgrade
        assert [
            tuple(row)
            for row in reopened.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
        ] == ledger_after_upgrade
    finally:
        reopened.close()


def test_migration_0114_matches_a_fresh_installs_lead_children_shape(
    tmp_path: Path,
) -> None:
    """0114 applies both to a database that recorded the former 0113 and
    to a fresh install that runs 0113 then 0114 back to back; both paths
    must converge on the identical ``lead_children`` table and index
    definitions -- normalised sql text compared, not just names."""

    upgraded_path = tmp_path / "upgraded.db"
    _seed_former_0113_lead_children(upgraded_path)
    upgraded = Database.open(upgraded_path)
    try:
        upgraded_shape = {
            (str(row["type"]), str(row["name"])): " ".join(str(row["sql"]).split())
            for row in upgraded.execute(
                "SELECT type, name, sql FROM sqlite_master "
                "WHERE tbl_name = 'lead_children' AND sql IS NOT NULL"
            ).fetchall()
        }
    finally:
        upgraded.close()

    fresh = Database.open(tmp_path / "fresh.db")
    try:
        fresh_shape = {
            (str(row["type"]), str(row["name"])): " ".join(str(row["sql"]).split())
            for row in fresh.execute(
                "SELECT type, name, sql FROM sqlite_master "
                "WHERE tbl_name = 'lead_children' AND sql IS NOT NULL"
            ).fetchall()
        }
    finally:
        fresh.close()

    assert set(upgraded_shape) == {
        ("table", "lead_children"),
        ("index", "lead_children_live"),
        ("index", "lead_children_invocation"),
        ("index", "lead_children_reserved"),
    }
    assert upgraded_shape == fresh_shape


# --- INFRA-359 correction 9ed4d43f (P1): convergent migration application --


def _lead_children_snapshot(database: Database) -> tuple[
    list[tuple[object, ...]], set[tuple[str, str]]
]:
    rows = [
        tuple(row)
        for row in database.execute(
            "SELECT session_id, child_id, execution, state, tool_use_id, "
            "stop_observed FROM lead_children ORDER BY session_id, child_id, "
            "execution"
        ).fetchall()
    ]
    indexes = {
        (str(row["type"]), str(row["name"]))
        for row in database.execute(
            "SELECT type, name FROM sqlite_master "
            "WHERE tbl_name = 'lead_children' AND sql IS NOT NULL"
        ).fetchall()
    }
    return rows, indexes


def test_concurrent_opens_converge_on_one_migration_0123_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Merger's packet (correction 9ed4d43f, P1, against 94df376):
    ``Database._apply_migrations`` snapshots ``schema_migrations`` before
    any migration script takes its own write boundary, so two
    synchronized opens both see 114, 115, 116, 117, 118, 119, (INFRA-381)
    120, (correction af0d84c0) 121, (INFRA-387) 122 AND (INFRA-371) 123 as
    unapplied. Both
    must converge on exactly one committed version-114 row, one
    committed version-115 row, one committed version-116 row, one
    committed version-117 row, one committed version-118 row, one
    committed version-119 row, one committed version-120 row, one
    committed version-121 row, one committed version-122 row, and one
    committed version-123 row, both callers must get back a usable
    ``Database`` at schema 123, and the
    final ``lead_children`` table must equal what a single, uncontested
    upgrade produces -- never a partially-applied or doubled rebuild.

    INFRA-350 (migration 0115): ``journal_identity`` already uses
    ``CREATE TABLE IF NOT EXISTS``/``INSERT OR IGNORE`` (the same
    tolerance this test's own docstring names for 0113/0114's rebuild
    shape), so the loser of the race re-runs a no-op table create and
    row insert and only its own final ledger insert collides -- this
    proves that convergence holds at the new accepted maximum too, not
    only that the migration was written with the intent.

    INFRA-364 (migration 0116, renumbered at integration from its
    branch-local 0115 so it lands after 350's own 0115 rather than
    colliding with it): a PLAIN ``CREATE TABLE``/``CREATE UNIQUE INDEX``
    -- unlike 0113/0114's drop-then-rebuild-then-rename dance -- fails
    the loser with ``sqlite3.OperationalError: table ... already exists``
    when it re-runs the whole script after the winner already committed
    it, which is not the ``IntegrityError`` on ``schema_migrations.
    version`` the convergence handler recognizes, so it used to
    propagate unhandled. 0116 uses ``CREATE TABLE IF NOT EXISTS``/
    ``CREATE UNIQUE INDEX IF NOT EXISTS`` so the loser's DDL is a no-op
    and only its final ledger insert collides, exactly like every other
    converging migration -- including 0115 immediately below it.

    INFRA-375 (migration 0117): a single ``ALTER TABLE ci_repair_custody
    ADD COLUMN escalated_wake_merge_sha`` -- a bare, non-idempotent
    ``ADD COLUMN`` with no pure-SQL guard, so the loser would, absent
    INFRA-364's per-version ``BEGIN IMMEDIATE`` and re-read under that
    lock, re-run the whole script after the winner already committed it
    and fail with ``sqlite3.OperationalError: duplicate column name``
    before it ever reaches the ledger insert this handler recognizes.

    INFRA-375, Sol correction 558fe7f6 packet 1 (migration 0118): two
    more bare ``ALTER TABLE ... ADD COLUMN`` statements, on
    ``wake_deliveries`` and ``reviews`` -- this test's own retarget
    proves the identical convergence holds one migration further, on
    tables far older and busier than ``ci_repair_custody``.

    Correction da7d3bf4 (migration 0119): one more bare ``ALTER TABLE
    aggregate_merge_intents ADD COLUMN custody_id`` -- this test's own
    retarget proves the identical convergence holds one migration
    further still.

    INFRA-381 (migration 0120): a brand-new ``candidate_pull_requests``
    table and its ``(project_key, state)`` index, using ``CREATE TABLE IF
    NOT EXISTS``/``CREATE INDEX IF NOT EXISTS`` exactly like 0116's own
    plain create -- this test's own fourth retarget proves the identical
    convergence holds for a genuinely new object once again, not only for
    an additive column.

    Correction af0d84c0 (migration 0121): a full drop-create-rename
    rebuild of ``candidate_pull_requests`` itself (widening its
    ``UNIQUE`` key and adding the custody columns) -- unlike every
    migration above, re-running this script's DDL a second time would
    fail outright (there is no table left named
    ``candidate_pull_requests`` for a second ``INSERT ... SELECT`` to
    read from once the winner has already renamed it away). This test's
    own fifth retarget proves the SAME guarantee that makes every other
    migration above converge also protects a real rebuild: the loser's
    re-read of ``schema_migrations`` UNDER its own ``BEGIN IMMEDIATE``
    finds version 121 already recorded before the version's
    compatibility step or a single statement of 0121's script ever runs
    a second time, so it rolls back its own no-op attempt and adopts the
    winner's committed rebuild instead -- never re-executing the DROP.

    INFRA-387 (migration 0122): a brand-new
    ``github_merge_effect_inclusions`` table and its ``effect_id`` index,
    using ``CREATE TABLE IF NOT EXISTS``/``CREATE INDEX IF NOT EXISTS``
    exactly like 0116's and 0120's own plain creates -- this test's own
    sixth retarget proves the identical convergence holds for a second
    genuinely new object.

    INFRA-371 correction db630835 (migration renumbered at each
    integration in turn: first to 0117, then to 0118 once INFRA-375's
    own 0117 claimed that number first on main, then to 0120 once
    INFRA-375's own 0118 and 0119 claimed both of those numbers too,
    then to 0122 once INFRA-381's own 0120 and correction af0d84c0's own
    0121 claimed both of those numbers in turn, and finally to 0123 once
    INFRA-387's own 0122 claimed that number too): 0123 is ALSO a bare
    ``ALTER TABLE ... ADD COLUMN`` on ``worktree_leases`` and on
    ``subagent_packets`` -- SQLite has no ``ADD COLUMN IF NOT EXISTS``
    and no pure-SQL ``PRAGMA table_info`` guard, so before INFRA-364 the
    LOSER of this exact race would have re-run the ``ADD COLUMN`` after
    the winner committed it and failed with ``sqlite3.OperationalError:
    duplicate column name`` (see the retired
    ``test_migration_0116_bare_add_column_is_not_replay_safe_known_limitation``,
    a KNOWN LIMITATION on the pre-INFRA-364 base). INFRA-364's runner now
    takes its own ``BEGIN IMMEDIATE`` per version and re-reads
    ``schema_migrations`` under that lock before running the version's
    script, so the loser sees each version already recorded and never
    re-executes any ``ADD COLUMN`` at all -- this test's own seventh
    retarget proves that fix converges FIVE bare, non-idempotent ``ADD
    COLUMN`` migrations (plus two genuinely new objects and one full
    rebuild) back to back, exactly like every ``IF NOT EXISTS`` one
    above them, with zero errors on either racer.
    """

    database_path = tmp_path / "state.db"
    _seed_former_0113_lead_children(database_path)
    # Pre-enable WAL so the two racers below contend only on the exact
    # migration-commit boundary this test targets. Switching journal mode
    # itself takes a brief exclusive lock, and ``Database.open`` sets
    # ``busy_timeout`` only AFTER that switch -- two connections racing
    # the mode change (unrelated to this fix) can otherwise fail with a
    # plain "database is locked" before either reaches the migration loop.
    warmup = sqlite3.connect(database_path)
    try:
        warmup.execute("PRAGMA journal_mode = WAL")
    finally:
        warmup.close()

    # A single-upgrade reference, built from an identical seed, to prove
    # the racing pair converges on the SAME shape and not merely "some"
    # valid shape.
    reference_path = tmp_path / "reference.db"
    _seed_former_0113_lead_children(reference_path)
    reference = Database.open(reference_path)
    try:
        reference_rows, reference_indexes = _lead_children_snapshot(reference)
    finally:
        reference.close()

    original_applied_versions = Database._applied_versions
    barrier = threading.Barrier(2)

    def synced_applied_versions(self: Database) -> set[int]:
        versions = original_applied_versions(self)
        barrier.wait(timeout=10)
        return versions

    monkeypatch.setattr(Database, "_applied_versions", synced_applied_versions)

    # Each racer's Database (and its sqlite3 connection) is thread-owned:
    # every use of it, including the closing one, must happen on the
    # thread that opened it. Only plain, thread-independent results cross
    # back to the main thread for comparison.
    results: list[dict[str, object] | None] = [None, None]
    errors: list[BaseException | None] = [None, None]

    def worker(index: int) -> None:
        try:
            database = Database.open(database_path)
            try:
                rows, indexes = _lead_children_snapshot(database)
                results[index] = {
                    "schema_version": database.schema_version(),
                    "integrity_check": database.scalar("PRAGMA integrity_check"),
                    "version_114_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 114"
                    ),
                    "version_115_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 115"
                    ),
                    "version_116_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 116"
                    ),
                    "version_117_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 117"
                    ),
                    "version_118_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 118"
                    ),
                    "version_119_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 119"
                    ),
                    "version_120_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 120"
                    ),
                    "version_121_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 121"
                    ),
                    "version_122_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 122"
                    ),
                    "version_123_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 123"
                    ),
                    "version_124_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 124"
                    ),
                    "version_126_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 126"
                    ),
                    "journal_id_count": database.scalar(
                        "SELECT count(*) FROM journal_identity"
                    ),
                    "rows": rows,
                    "indexes": indexes,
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

    assert errors == [None, None], errors
    for result in results:
        assert result is not None
        assert result["schema_version"] == CURRENT_SCHEMA
        assert result["integrity_check"] == "ok"
        assert result["version_114_count"] == 1
        assert result["version_115_count"] == 1
        assert result["version_116_count"] == 1
        assert result["version_117_count"] == 1
        assert result["version_118_count"] == 1
        assert result["version_119_count"] == 1
        assert result["version_120_count"] == 1
        assert result["version_121_count"] == 1
        assert result["version_122_count"] == 1
        assert result["version_123_count"] == 1
        assert result["version_124_count"] == 1
        # INFRA-386 (migration 0126): seven more bare ``ALTER TABLE
        # worktree_leases ADD COLUMN`` statements plus one partial index --
        # the same convergence, one migration further.
        assert result["version_126_count"] == 1
        assert result["journal_id_count"] == 1
        assert result["rows"] == reference_rows
        assert result["indexes"] == reference_indexes

    # Both racers converged cleanly; a fresh open (no racer left to
    # synchronize with: restore the real ``_applied_versions`` first)
    # confirms every one of 117's, 118's, 119's, 120's, 121's, 122's and
    # 123's own migration landed exactly once, not doubled and not
    # missing.
    monkeypatch.setattr(Database, "_applied_versions", original_applied_versions)
    confirmed = Database.open(database_path)
    try:
        for table in ("worktree_leases", "subagent_packets"):
            assert _columns(confirmed, table).count("worktree_identity") == 1
        assert _columns(confirmed, "ci_repair_custody").count(
            "escalated_wake_merge_sha"
        ) == 1
        assert _columns(confirmed, "reviews").count("custody_id") == 1
        assert _columns(confirmed, "wake_deliveries").count(
            "stack_aggregate_custody_id"
        ) == 1
        assert _columns(confirmed, "aggregate_merge_intents").count(
            "custody_id"
        ) == 1
    finally:
        confirmed.close()


def test_apply_migrations_reraises_uniqueness_error_without_a_competing_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A genuinely broken 0114 -- no competing committer left the
    version-114 row behind -- must not be swallowed: ``Database.open``
    raises the original ``IntegrityError`` and records nothing as
    applied."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 113)

    original_read_text = Path.read_text

    def fake_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self.name == "0114_lead_child_reserved_executions.sql":
            raise sqlite3.IntegrityError(
                "UNIQUE constraint failed: schema_migrations.version"
            )
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)

    with pytest.raises(sqlite3.IntegrityError, match=r"schema_migrations\.version"):
        Database.open(database_path)

    connection = sqlite3.connect(database_path)
    try:
        applied = {
            row[0]
            for row in connection.execute("SELECT version FROM schema_migrations")
        }
    finally:
        connection.close()
    assert 114 not in applied
    assert max(applied) == 113


def test_apply_migrations_propagates_unrelated_operational_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error that is not the exact converging uniqueness failure --
    here a plain ``sqlite3.OperationalError`` -- is never treated as a
    competing commit; it propagates unchanged."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 113)

    original_read_text = Path.read_text

    def fake_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self.name == "0114_lead_child_reserved_executions.sql":
            raise sqlite3.OperationalError("disk I/O error")
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)

    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        Database.open(database_path)

    connection = sqlite3.connect(database_path)
    try:
        applied = {
            row[0]
            for row in connection.execute("SELECT version FROM schema_migrations")
        }
    finally:
        connection.close()
    assert 114 not in applied
    assert max(applied) == 113


# INFRA-371 correction db630835's own bare-``ADD COLUMN`` convergence
# proof (formerly ``test_migration_0116_bare_add_column_is_not_replay_safe_
# known_limitation``, a KNOWN LIMITATION test pinning a raw, out-of-band
# re-execution failure on the pre-INFRA-364 base) is retired: at this
# integration, INFRA-364's runner-side guard (re-reading
# ``schema_migrations`` under its own ``BEGIN IMMEDIATE`` before running a
# version's script) makes the real concurrent-open race converge cleanly
# for 0118's bare ``ALTER TABLE ... ADD COLUMN`` too -- see
# ``test_concurrent_opens_converge_on_one_migration_0118_commit`` above,
# which now proves the passing case directly with two real racing threads
# instead of documenting the failure.


# --- INFRA-364 (Sol correction 624cc649): custody lineage identity and 0116 --

_FIXTURES = Path(__file__).with_name("fixtures")
#: Exact bytes of INFRA-364 commit 5640397's
#: ``src/hermes_orchestrator/migrations/0115_ci_repair_custody.sql`` -- the
#: custody schema shipped under version number 115 -- frozen as an
#: independent fixture.
_HISTORICAL_0115_CUSTODY = _FIXTURES / "historical_0115_ci_repair_custody.sql"
_HISTORICAL_0115_CUSTODY_SHA256 = (
    "9b035e57d24e68b3d872306aef94d1f5b2edfcda523520099627059b0965ee05"
)
#: The shipped ``0116_ci_repair_custody.sql`` (md5 8ee1aade865917a7a17cf686840976cf).
_MIGRATION_0116_SHA256 = (
    "b403f24cf719e65d4a50018d5af0431788d153aebe80f95ea477ded2ad7a3887"
)
#: Independent oracle for the accepted custody schema's durable identity:
#: computed from the HISTORICAL fixture's DDL (not from the candidate 0116)
#: and pinned here as a literal; ``db._CI_REPAIR_CUSTODY_SHAPE_SHA256`` must
#: equal it, and so must every database the runner certifies at 116.
_CUSTODY_SCHEMA_FINGERPRINT = (
    "76790d7792f37bf9b30f62ddea9b701c34fddafbb0f130c6d41b6ee161626198"
)
_JOURNAL_SCHEMA_FINGERPRINT = (
    "ea730f540ae5932155627ef6201c900859efc8c6aa918e05f248605183627966"
)
_EQUIVALENT_CUSTODY_SCHEMA = _FIXTURES / "ci_repair_custody_equivalent_schema.sql"
_CUSTODY_OBJECTS = (
    "ci_repair_custody",
    "ci_repair_custody_live_idx",
    "ci_repair_custody_pr_idx",
)
_JOURNAL_OBJECTS = ("journal_identity", "journal_prune_proofs")
_RECONCILED_EVENT = "schema.journal_identity_reconciled"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _schema_snapshot(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    return [
        tuple(row)
        for row in connection.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
        )
    ]


def _ledger(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    return [
        tuple(row)
        for row in connection.execute(
            "SELECT version, applied_at FROM schema_migrations ORDER BY version"
        )
    ]


def _present(connection: sqlite3.Connection, names: tuple[str, ...]) -> set[str]:
    placeholders = ",".join("?" for _ in names)
    return {
        str(row[0])
        for row in connection.execute(
            f"SELECT name FROM sqlite_master WHERE name IN ({placeholders})", names
        )
    }


def _fingerprint(connection: sqlite3.Connection, names: tuple[str, ...]) -> str:
    return hermes_orchestrator.db._shape_fingerprint(
        {name: hermes_orchestrator.db._object_shape(connection, name) for name in names}
    )


def _reconciled_events(connection: sqlite3.Connection) -> list[dict[str, object]]:
    return [
        json.loads(str(row[0]))
        for row in connection.execute(
            "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
            (_RECONCILED_EVENT,),
        )
    ]


def _stage_historical_custody_lineage(database_path: Path) -> None:
    """Accepted lineage through 114, then commit 5640397's custody schema
    applied AS VERSION 115 -- the hazardous lineage: ledger says 115, the
    three custody objects exist, neither journal table does."""

    assert _sha256(_HISTORICAL_0115_CUSTODY) == _HISTORICAL_0115_CUSTODY_SHA256
    _apply_through(database_path, 114)
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(_HISTORICAL_0115_CUSTODY.read_text(encoding="utf-8"))
        assert connection.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0] == 115
        assert _present(connection, _CUSTODY_OBJECTS) == set(_CUSTODY_OBJECTS)
        assert _present(connection, _JOURNAL_OBJECTS) == set()
        assert _fingerprint(connection, _CUSTODY_OBJECTS) == _CUSTODY_SCHEMA_FINGERPRINT
    finally:
        connection.close()


def _record_defective_116(database_path: Path) -> None:
    """What the former version-keyed runner left behind on the historical
    lineage: 0116 ran as an ``IF NOT EXISTS`` no-op and certified 116 with
    the journal tables still absent."""

    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) "
            "VALUES (116, '2026-09-16 22:20:00')"
        )
        connection.commit()
    finally:
        connection.close()


def _assert_complete_accepted_schema(database: Database) -> None:
    """INFRA-371 (integration with INFRA-364/INFRA-375/INFRA-381/
    INFRA-385/INFRA-386): ``Database.open`` never stops applying at 116 --
    it walks every migration file on disk, so any database it opens
    converges all the way to the current accepted maximum, 128, not 116.
    The custody fingerprint is no longer the frozen 0116-only pin either:
    117's additive ``escalated_wake_merge_sha`` column changes
    ``ci_repair_custody``'s own DDL text, so the expected shape is
    reconstructed the same way the runner's own recorded-116 boundary
    proves it (:func:`hermes_orchestrator.db._custody_shapes_at_recorded_max`
    applied to this database's own recorded versions), never re-pinned as
    a second literal that could silently drift from the runner's. Sol
    correction 558fe7f6 packet 1's own 0118 rides the same additive
    upgrade but never touches ``ci_repair_custody`` at all -- it ALTERs
    ``wake_deliveries``/``reviews`` instead -- correction da7d3bf4's own
    0119 likewise never touches it -- it ALTERs
    ``aggregate_merge_intents`` instead -- INFRA-381's own 0120 likewise
    never touches it -- it only creates the new
    ``candidate_pull_requests`` table -- correction af0d84c0's own 0121
    rebuilds that same table, still unrelated to custody or the journal
    -- INFRA-387's own 0122 likewise never touches it -- it only creates
    the new ``github_merge_effect_inclusions`` table -- INFRA-371's
    renumbered 0123 and its own correction 34c0d70b's 0124 only touch
    ``worktree_leases``/``subagent_packets`` and add
    ``worktree_identity_reseeds`` (never ``ci_repair_custody`` or the
    journal objects) -- and INFRA-386's own 0126 likewise never touches
    it -- it only ALTERs ``worktree_leases`` again -- so none of these
    changes anything but the accepted maximum this proves against, never
    the custody fingerprint reconstruction."""

    connection = database._connection
    assert database.schema_version() == CURRENT_SCHEMA
    assert database.scalar("PRAGMA integrity_check") == "ok"
    assert _present(connection, _CUSTODY_OBJECTS) == set(_CUSTODY_OBJECTS)
    assert _present(connection, _JOURNAL_OBJECTS) == set(_JOURNAL_OBJECTS)
    expected_custody_shapes = hermes_orchestrator.db._custody_shapes_at_recorded_max(
        hermes_orchestrator.db._recorded_versions(connection)
    )
    assert _fingerprint(
        connection, _CUSTODY_OBJECTS
    ) == hermes_orchestrator.db._shape_fingerprint(expected_custody_shapes)
    assert _fingerprint(connection, _JOURNAL_OBJECTS) == _JOURNAL_SCHEMA_FINGERPRINT
    assert database.scalar("SELECT count(*) FROM journal_identity") == 1
    assert database.scalar(
        "SELECT count(*) FROM schema_migrations "
        "WHERE version IN "
        "(115, 116, 117, 118, 119, 120, 121, 122, 123, 124, 126)"
    ) == 11


def test_historical_custody_lineage_recorded_as_115_reconciles_journal_before_116(
    tmp_path: Path,
) -> None:
    """Packet 1, case 1: a database that applied commit 5640397's custody
    schema as version 115 opens through ``Database.open`` and ends with
    the COMPLETE accepted schema -- journal identity (minted once) and
    custody, both matching their pinned fingerprints -- with the repair
    journaled as one ``events`` row and version 116 recorded only after
    the journal objects exist. Replay writes nothing."""

    database_path = tmp_path / "state.db"
    _stage_historical_custody_lineage(database_path)

    database = Database.open(database_path)
    try:
        _assert_complete_accepted_schema(database)
        assert [int(row[0]) for row in database._connection.execute(
            "SELECT version FROM schema_migrations WHERE version >= 114 "
            "ORDER BY version"
        )] == _migration_versions_from(114)
        events = _reconciled_events(database._connection)
        assert len(events) == 1
        assert events[0] == {
            "recorded_version": 115,
            "historical_migration": "0115_ci_repair_custody.sql",
            "installed": list(_JOURNAL_OBJECTS),
            "installed_from": "0115_journal_identity.sql",
            "journal_fingerprint": _JOURNAL_SCHEMA_FINGERPRINT,
            "custody_fingerprint": _CUSTODY_SCHEMA_FINGERPRINT,
        }
        assert database.scalar(
            "SELECT actor FROM events WHERE event_type = ?", (_RECONCILED_EVENT,)
        ) == "migration:0116"
        journal_id = database.scalar("SELECT journal_id FROM journal_identity")
        schema = _schema_snapshot(database._connection)
        ledger = _ledger(database._connection)
    finally:
        database.close()

    reopened = Database.open(database_path)
    try:
        assert reopened._connection.total_changes == 0
        _assert_complete_accepted_schema(reopened)
        assert _schema_snapshot(reopened._connection) == schema
        assert _ledger(reopened._connection) == ledger
        assert reopened.scalar("SELECT journal_id FROM journal_identity") == journal_id
        assert len(_reconciled_events(reopened._connection)) == 1
    finally:
        reopened.close()


@pytest.mark.parametrize(
    ("variant", "ddl"),
    [
        (
            "custody_partially_present",
            "DROP INDEX ci_repair_custody_pr_idx;",
        ),
        (
            "journal_partially_present",
            "CREATE TABLE journal_identity (journal_id TEXT NOT NULL PRIMARY KEY, "
            "signing_key TEXT NOT NULL, created_at TEXT NOT NULL);",
        ),
        (
            "custody_drifted_without_journal",
            "DROP INDEX ci_repair_custody_live_idx; "
            "CREATE UNIQUE INDEX ci_repair_custody_live_idx ON ci_repair_custody"
            "(project_key) WHERE state = 'accepting';",
        ),
    ],
)
def test_unclassifiable_recorded_115_refuses_with_typed_error_and_zero_writes(
    tmp_path: Path, variant: str, ddl: str
) -> None:
    """Packet 1, case 1 (refusal half): a recorded 115 whose schema
    identifies NEITHER lineage -- custody objects only partially present,
    a journal object partially present, or custody drifted from the
    pinned identity with no journal -- refuses with the typed
    ``MigrationLineageAmbiguous`` (reason ``migration_lineage_ambiguous``)
    before any committed schema or version change."""

    from hermes_orchestrator.db import MigrationBlocked, MigrationLineageAmbiguous

    database_path = tmp_path / "state.db"
    _stage_historical_custody_lineage(database_path)
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(ddl)
        before_schema = _schema_snapshot(connection)
        before_ledger = _ledger(connection)
    finally:
        connection.close()

    with pytest.raises(MigrationLineageAmbiguous) as raised:
        Database.open(database_path)
    assert isinstance(raised.value, MigrationBlocked)
    assert raised.value.reason == "migration_lineage_ambiguous"
    assert "migration_lineage_ambiguous" in str(raised.value)

    connection = sqlite3.connect(database_path)
    try:
        assert _schema_snapshot(connection) == before_schema, variant
        assert _ledger(connection) == before_ledger
        assert connection.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0] == 115
        assert _reconciled_events(connection) == []
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        connection.close()


def test_defective_116_on_historical_lineage_recovers_deterministically(
    tmp_path: Path,
) -> None:
    """Packet 1, case 2: the historical lineage that ALREADY recorded a
    defective 116 (journal absent, custody present, ledger says 116) gets
    the explicit forward recovery on open: the journal objects are
    installed, the repair is journaled once, and the already-recorded
    115/116 ledger rows are left exactly as recorded (never edited).
    INFRA-375's real, shipped 0117, its own 0118 (Sol correction
    558fe7f6 packet 1), correction da7d3bf4's own 0119, INFRA-381's own
    0120, correction af0d84c0's own 0121, and INFRA-371's real, shipped,
    renumbered 0123 are still unapplied, though, and legitimately follow
    in the SAME open as ordinary pending migrations, each adding its own
    ledger row -- so a second open, with nothing left pending, is the
    true zero-write replay."""

    database_path = tmp_path / "state.db"
    _stage_historical_custody_lineage(database_path)
    _record_defective_116(database_path)
    connection = sqlite3.connect(database_path)
    try:
        before_ledger = _ledger(connection)
        assert [row[0] for row in before_ledger][-2:] == [115, 116]
    finally:
        connection.close()

    first = Database.open(database_path)
    try:
        _assert_complete_accepted_schema(first)
        after_ledger = _ledger(first._connection)
        # The recorded 115/116 rows are untouched; 117's, 118's, 119's,
        # 120's, 121's, 122's, 123's, 124's, INFRA-386's own 0126's, Sol
        # correction c7fe139d's own 0127's, INFRA-393 slice 2's own
        # 0128's, INFRA-396's own 0129's, INFRA-429's own 0130's and
        # INFRA-445 slice A's own 0131's rows are the only additions,
        # applied as ordinary pending migrations after the recovery step
        # (which never touches schema_migrations).
        # INFRA-353's own 0132 row is the fifteenth, INFRA-352's own 0133
        # the sixteenth, INFRA-513's own 0134 the seventeenth, and
        # INFRA-526's own 0135 (project_teams rebuild, copying zero rows
        # here) the eighteenth, and INFRA-559's own 0136 the nineteenth.
        # Further migrations add more rows dynamically.
        migration_count = len(_migration_versions_from(117))
        assert after_ledger[:-migration_count] == before_ledger
        assert [
            row[0] for row in after_ledger[-migration_count:]
        ] == _migration_versions_from(117)
        events = _reconciled_events(first._connection)
        assert len(events) == 1
        assert events[0]["recorded_version"] == 115
        assert events[0]["installed"] == list(_JOURNAL_OBJECTS)
        assert first.scalar(
            "SELECT actor FROM events WHERE event_type = ?", (_RECONCILED_EVENT,)
        ) == "migration:0116-recovery"
        journal_id = first.scalar("SELECT journal_id FROM journal_identity")
        schema = _schema_snapshot(first._connection)
    finally:
        first.close()

    second = Database.open(database_path)
    try:
        assert second._connection.total_changes == 0
        _assert_complete_accepted_schema(second)
        assert _schema_snapshot(second._connection) == schema
        assert _ledger(second._connection) == after_ledger
        assert second.scalar("SELECT journal_id FROM journal_identity") == journal_id
        assert len(_reconciled_events(second._connection)) == 1
    finally:
        second.close()


def test_defective_116_with_unclassifiable_schema_refuses_and_edits_nothing(
    tmp_path: Path,
) -> None:
    """The recovery classifies by durable identity too: a recorded 116 with
    the journal absent AND a custody object missing refuses with the typed
    error, and neither the ledger nor the schema changes."""

    from hermes_orchestrator.db import MigrationLineageAmbiguous

    database_path = tmp_path / "state.db"
    _stage_historical_custody_lineage(database_path)
    _record_defective_116(database_path)
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript("DROP INDEX ci_repair_custody_live_idx;")
        before_schema = _schema_snapshot(connection)
        before_ledger = _ledger(connection)
    finally:
        connection.close()

    with pytest.raises(MigrationLineageAmbiguous):
        Database.open(database_path)

    connection = sqlite3.connect(database_path)
    try:
        assert _schema_snapshot(connection) == before_schema
        assert _ledger(connection) == before_ledger
        assert _reconciled_events(connection) == []
    finally:
        connection.close()


# --- correction f3e78db2: custody identity is proven at the recorded-116 ----
# --- boundary too, regardless of journal completeness -----------------------


def test_recorded_116_with_incompatible_custody_table_refuses_with_zero_writes(
    tmp_path: Path,
) -> None:
    """Unresolved remainder of Sol packet 2: a database on the ACCEPTED
    journal lineage that already recorded 116 (journal objects complete)
    but whose ``ci_repair_custody`` table was later recreated with a
    different, incompatible shape -- three plain columns, not the
    accepted schema -- refuses through ``Database.open`` with the typed
    ``MigrationIncompatible`` and zero committed change: the schema and
    ledger are byte-for-byte exactly as found. Journal completeness
    suppresses the repair write, never the custody identity check."""

    from hermes_orchestrator.db import MigrationIncompatible

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 116)
    connection = sqlite3.connect(database_path)
    try:
        assert _present(connection, _JOURNAL_OBJECTS) == set(_JOURNAL_OBJECTS)
        connection.executescript(
            "DROP TABLE ci_repair_custody; "
            "CREATE TABLE ci_repair_custody (project_key TEXT, pr_number INTEGER, "
            "state TEXT);"
        )
        before_schema = _schema_snapshot(connection)
        before_ledger = _ledger(connection)
        before_master = connection.execute(
            "SELECT type, name, tbl_name, rootpage, sql FROM sqlite_master "
            "ORDER BY type, name"
        ).fetchall()
    finally:
        connection.close()

    with pytest.raises(MigrationIncompatible, match="ci_repair_custody columns"):
        Database.open(database_path)

    connection = sqlite3.connect(database_path)
    try:
        assert connection.total_changes == 0
        assert _schema_snapshot(connection) == before_schema
        assert _ledger(connection) == before_ledger
        assert connection.execute(
            "SELECT type, name, tbl_name, rootpage, sql FROM sqlite_master "
            "ORDER BY type, name"
        ).fetchall() == before_master
        assert connection.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0] == 116
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("variant", "ddl", "reason"),
    [
        (
            "wrong_ownership",
            "CREATE TABLE custody_shadow (project_key TEXT NOT NULL, state TEXT); "
            "DROP INDEX ci_repair_custody_live_idx; "
            "CREATE UNIQUE INDEX ci_repair_custody_live_idx ON custody_shadow"
            "(project_key) WHERE state IN ('accepting', 'finalizing');",
            "is owned by table 'custody_shadow'",
        ),
        (
            "wrong_uniqueness",
            "DROP INDEX ci_repair_custody_live_idx; "
            "CREATE INDEX ci_repair_custody_live_idx ON ci_repair_custody"
            "(project_key) WHERE state IN ('accepting', 'finalizing');",
            "ci_repair_custody_live_idx uniqueness is 0",
        ),
        (
            "wrong_partial_predicate",
            "DROP INDEX ci_repair_custody_live_idx; "
            "CREATE UNIQUE INDEX ci_repair_custody_live_idx ON ci_repair_custody"
            "(project_key) WHERE state = 'accepting';",
            "ci_repair_custody_live_idx definition",
        ),
    ],
)
def test_recorded_116_with_incompatible_custody_index_refuses_with_zero_writes(
    tmp_path: Path, variant: str, ddl: str, reason: str
) -> None:
    """Same remainder, for a custody INDEX: a database on the accepted
    journal lineage that already recorded 116 has
    ``ci_repair_custody_live_idx`` recreated outside the runner -- wrong
    owning table, wrong uniqueness, or (Sol's exact reproduction) the
    wrong partial predicate ``WHERE state = 'accepting'`` instead of the
    accepted ``WHERE state IN ('accepting', 'finalizing')`` -- and
    ``Database.open`` refuses with the typed ``MigrationIncompatible``,
    zero committed change, schema and ledger exactly as found."""

    from hermes_orchestrator.db import MigrationIncompatible

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 116)
    connection = sqlite3.connect(database_path)
    try:
        assert _present(connection, _JOURNAL_OBJECTS) == set(_JOURNAL_OBJECTS)
        connection.executescript(ddl)
        before_schema = _schema_snapshot(connection)
        before_ledger = _ledger(connection)
    finally:
        connection.close()

    with pytest.raises(MigrationIncompatible, match=re.escape(reason)):
        Database.open(database_path)

    connection = sqlite3.connect(database_path)
    try:
        assert connection.total_changes == 0
        assert _schema_snapshot(connection) == before_schema, variant
        assert _ledger(connection) == before_ledger
        assert connection.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0] == 116
    finally:
        connection.close()


def test_recorded_116_missing_ci_repair_custody_table_refuses_with_zero_writes(
    tmp_path: Path,
) -> None:
    """Correction e88410da (Sol f3e78db2's recorded-116 remainder): at the
    recorded-116 boundary, completeness is itself part of identity, not
    only equivalence of what happens to be present. A database on the
    accepted journal lineage that already recorded 116 but is missing the
    ``ci_repair_custody`` table outright refuses through ``Database.open``
    with the typed ``MigrationIncompatible`` and zero committed change --
    schema and ledger are byte-for-byte exactly as found -- because no
    migration follows this boundary to create the missing object. The
    pending-116 path (migration 0116 itself, before it has run) is
    untouched and still creates genuinely absent custody objects, proven
    by ``test_a_schema_115_database_applies_0116_additively``."""

    from hermes_orchestrator.db import MigrationIncompatible

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 116)
    connection = sqlite3.connect(database_path)
    try:
        assert _present(connection, _JOURNAL_OBJECTS) == set(_JOURNAL_OBJECTS)
        assert _present(connection, _CUSTODY_OBJECTS) == set(_CUSTODY_OBJECTS)
        connection.executescript("DROP TABLE ci_repair_custody;")
        before_schema = _schema_snapshot(connection)
        before_ledger = _ledger(connection)
        before_master = connection.execute(
            "SELECT type, name, tbl_name, rootpage, sql FROM sqlite_master "
            "ORDER BY type, name"
        ).fetchall()
    finally:
        connection.close()

    with pytest.raises(MigrationIncompatible, match="ci_repair_custody"):
        Database.open(database_path)

    connection = sqlite3.connect(database_path)
    try:
        assert connection.total_changes == 0
        assert _schema_snapshot(connection) == before_schema
        assert _ledger(connection) == before_ledger
        assert connection.execute(
            "SELECT type, name, tbl_name, rootpage, sql FROM sqlite_master "
            "ORDER BY type, name"
        ).fetchall() == before_master
        assert connection.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0] == 116
    finally:
        connection.close()


@pytest.mark.parametrize(
    "missing_index", ["ci_repair_custody_live_idx", "ci_repair_custody_pr_idx"]
)
def test_recorded_116_missing_custody_index_refuses_with_zero_writes(
    tmp_path: Path, missing_index: str
) -> None:
    """Same remainder, independently for each custody index: dropping
    ``ci_repair_custody_live_idx`` or ``ci_repair_custody_pr_idx`` from an
    otherwise exact journal-complete recorded-116 database refuses through
    ``Database.open`` with the same typed, zero-write
    ``MigrationIncompatible`` -- an absent index is exactly as refused as
    a present-but-drifted one."""

    from hermes_orchestrator.db import MigrationIncompatible

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 116)
    connection = sqlite3.connect(database_path)
    try:
        assert _present(connection, _JOURNAL_OBJECTS) == set(_JOURNAL_OBJECTS)
        assert _present(connection, _CUSTODY_OBJECTS) == set(_CUSTODY_OBJECTS)
        connection.executescript(f"DROP INDEX {missing_index};")
        before_schema = _schema_snapshot(connection)
        before_ledger = _ledger(connection)
    finally:
        connection.close()

    with pytest.raises(MigrationIncompatible, match=re.escape(missing_index)):
        Database.open(database_path)

    connection = sqlite3.connect(database_path)
    try:
        assert connection.total_changes == 0
        assert _schema_snapshot(connection) == before_schema, missing_index
        assert _ledger(connection) == before_ledger
        assert connection.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0] == 116
    finally:
        connection.close()


def test_recorded_116_with_exact_custody_fingerprint_replays_with_zero_writes(
    tmp_path: Path,
) -> None:
    """The compatible half of the same remainder: a database already
    recorded at 116 on the accepted journal lineage, with custody objects
    exactly matching the pinned independent fingerprint, opens through
    ``Database.open`` with the recorded-116 boundary itself writing
    nothing -- the recorded-116 boundary proves custody identity on every
    open, not only when a repair is needed, and an exact match writes
    nothing there. INFRA-375's real, shipped 0117, its own 0118 (Sol
    correction 558fe7f6 packet 1), correction da7d3bf4's own 0119,
    INFRA-381's own 0120, correction af0d84c0's own 0121, INFRA-387's own
    0122, INFRA-371's real, shipped, renumbered 0123, its own correction
    34c0d70b's 0124, INFRA-386's own 0126, Sol correction c7fe139d's own
    0127, INFRA-393 slice 2's own 0128, INFRA-396's own 0129, INFRA-429's
    own 0130 and INFRA-445 slice A's own 0131 are all still unapplied,
    though, and legitimately apply right after as ordinary pending
    migrations in the SAME open call, so this open's only writes are
    0117's, 0118's, 0119's, 0120's, 0121's, 0122's, 0123's, 0124's,
    0126's, 0127's, 0128's, 0129's, 0130's and 0131's own ledger inserts
    (0121's own
    INSERT ... SELECT rebuild copies zero rows -- candidate_pull_requests
    is still empty at this point in every historical lineage this suite
    builds; 0124's own INSERT ... SELECT backfill copies zero rows
    likewise, since no identity_reseeded event exists yet); a later
    reopen, with nothing left pending, is the true zero-write replay."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 116)
    connection = sqlite3.connect(database_path)
    try:
        before_ledger = _ledger(connection)
        assert _fingerprint(connection, _CUSTODY_OBJECTS) == _CUSTODY_SCHEMA_FINGERPRINT
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        # The recorded-116 boundary itself contributes zero writes; the
        # fourteen writes here are 0117's, 0118's, 0119's, 0120's,
        # 0121's, 0122's, 0123's, 0124's, INFRA-386's own 0126's, Sol
        # correction c7fe139d's own 0127's, INFRA-393 slice 2's own
        # 0128's, INFRA-396's own 0129's, INFRA-429's own 0130's and
        # INFRA-445 slice A's own 0131's ledger inserts (0121's own
        # INSERT ... SELECT rebuild copies zero rows -- candidate_pull_requests
        # is still empty at this point in every historical lineage this
        # suite builds -- and 0124's own INSERT ... SELECT backfill
        # copies zero rows likewise, since no identity_reseeded event
        # exists yet; 0126 only ALTERs and CREATEs an index, 0127 and
        # 0130 only CREATE, 0128's and 0129's table rebuilds copy zero
        # rows, as does 0131's own ``aggregate_stack_members`` rebuild).
        # INFRA-353's own 0132 adds the fifteenth ledger insert and
        # INFRA-352's own 0133 (ALTERs only) the sixteenth; INFRA-513's
        # own 0134 (DDL only) the seventeenth; INFRA-526's own 0135
        # (project_teams rebuild, copying zero rows here) the eighteenth;
        # INFRA-559's own 0136 (DDL only) the nineteenth. Further
        # migrations add more changes dynamically.
        assert database._connection.total_changes == len(_migration_versions_from(117))
        _assert_complete_accepted_schema(database)
        assert [row[0] for row in _ledger(database._connection)] == [
            row[0] for row in before_ledger
        ] + _migration_versions_from(117)
        after_schema = _schema_snapshot(database._connection)
        after_ledger = _ledger(database._connection)
    finally:
        database.close()

    reopened = Database.open(database_path)
    try:
        assert reopened._connection.total_changes == 0
        assert _schema_snapshot(reopened._connection) == after_schema
        assert _ledger(reopened._connection) == after_ledger
    finally:
        reopened.close()


# --- Downstream-integration correction: recorded-116 boundary proves ------
# --- custody identity at the ledger's own highest recorded version, -------
# --- never frozen at 0116 ---------------------------------------------------


def _raw_columns(connection: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")]


def test_recorded_117_custody_column_addition_replays_with_zero_writes(
    tmp_path: Path,
) -> None:
    """Downstream-integration defect: a legitimately shipped migration
    after 116 that evolves ``ci_repair_custody`` -- INFRA-375's real,
    shipped ``0117_ci_repair_custody_escalated_origin.sql``
    (``ALTER TABLE ... ADD COLUMN escalated_wake_merge_sha``), applied
    exactly like any other migration through ``_MIGRATIONS_DIR`` -- must
    not make every later ``Database.open`` refuse ``MigrationIncompatible``
    forever: the recorded-116 boundary now proves custody identity
    against the shape expected at the ledger's own highest recorded
    version (117 here), not frozen at 116, so a database that genuinely
    applied 117 replays the custody boundary itself with zero writes.
    INFRA-375's own 0118 (Sol correction 558fe7f6 packet 1 -- unrelated
    to ``ci_repair_custody``, it ALTERs ``wake_deliveries``/``reviews``
    for the durable custody-attempt binding), correction da7d3bf4's own
    0119 (likewise unrelated -- it ALTERs ``aggregate_merge_intents``),
    INFRA-381's own 0120 (likewise unrelated -- it only creates the new
    ``candidate_pull_requests`` table), correction af0d84c0's own 0121
    (rebuilds that same table onto its corrected shape, copying zero
    rows since it is still empty), INFRA-387's own 0122 (likewise
    unrelated -- it only creates the new
    ``github_merge_effect_inclusions`` table), INFRA-371's real,
    shipped, renumbered 0123 and its own correction 34c0d70b's 0124
    (likewise unrelated -- they ALTER
    ``worktree_leases``/``subagent_packets`` and add
    ``worktree_identity_reseeds``), INFRA-386's own 0126 (likewise
    unrelated -- it only ALTERs ``worktree_leases``), Sol correction
    c7fe139d's own 0127, INFRA-393 slice 2's own 0128, INFRA-396's own
    0129, INFRA-429's own 0130 and INFRA-445 slice A's own 0131 are
    still unapplied at 117, though, and legitimately follow right after
    as ordinary pending migrations in the SAME open, so this open's
    only writes are 0118's, 0119's, 0120's, 0121's, 0122's, 0123's,
    0124's, 0126's, 0127's, 0128's, 0129's, 0130's and 0131's own
    ledger inserts; a later reopen, with nothing left pending, is the
    true zero-write replay."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 117)
    connection = sqlite3.connect(database_path)
    try:
        assert (
            connection.execute(
                "SELECT max(version) FROM schema_migrations"
            ).fetchone()[0]
            == 117
        )
        assert "escalated_wake_merge_sha" in _raw_columns(
            connection, "ci_repair_custody"
        )
        before_ledger = _ledger(connection)
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        # The recorded-116/117 custody boundary itself contributes zero
        # writes; the thirteen writes here are 0118's, 0119's, 0120's,
        # 0121's, 0122's, 0123's, 0124's, INFRA-386's own 0126's, Sol
        # correction c7fe139d's own 0127's, INFRA-393 slice 2's own
        # 0128's, INFRA-396's own 0129's, INFRA-429's own 0130's and
        # INFRA-445 slice A's own 0131's ledger inserts.
        # INFRA-353's own 0132 adds the fourteenth ledger insert and
        # INFRA-352's own 0133 the fifteenth; INFRA-513's 0134 the
        # sixteenth; INFRA-526's own 0135 (project_teams rebuild,
        # copying zero rows here) the seventeenth; INFRA-559's own 0136
        # (DDL only) the eighteenth. Further migrations add more changes
        # dynamically.
        assert database._connection.total_changes == len(_migration_versions_from(118))
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        assert [row[0] for row in _ledger(database._connection)] == [
            row[0] for row in before_ledger
        ] + _migration_versions_from(118)
        after_schema = _schema_snapshot(database._connection)
        after_ledger = _ledger(database._connection)
    finally:
        database.close()

    reopened = Database.open(database_path)
    try:
        assert reopened._connection.total_changes == 0
        assert _schema_snapshot(reopened._connection) == after_schema
        assert _ledger(reopened._connection) == after_ledger
    finally:
        reopened.close()


def test_recorded_117_with_dropped_custody_column_refuses_with_zero_writes(
    tmp_path: Path,
) -> None:
    """The drift half of the same correction: a database recorded at 117
    (the real, shipped 0117 legitimately ran, adding
    ``escalated_wake_merge_sha``) whose ``ci_repair_custody`` table is
    later altered back to drop that exact column -- the live shape drifts
    from what version 117 itself installs -- refuses through
    ``Database.open`` with the typed ``MigrationIncompatible`` and zero
    committed change: the recorded-116 boundary compares against the 117
    shape, not the 116 shape, so this is caught as drift rather than
    silently accepted as "still equal to 116"."""

    from hermes_orchestrator.db import MigrationIncompatible

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 117)
    connection = sqlite3.connect(database_path)
    try:
        assert "escalated_wake_merge_sha" in _raw_columns(
            connection, "ci_repair_custody"
        )
        connection.executescript(
            "ALTER TABLE ci_repair_custody DROP COLUMN escalated_wake_merge_sha;"
        )
        assert "escalated_wake_merge_sha" not in _raw_columns(
            connection, "ci_repair_custody"
        )
        before_schema = _schema_snapshot(connection)
        before_ledger = _ledger(connection)
    finally:
        connection.close()

    with pytest.raises(MigrationIncompatible, match="ci_repair_custody columns"):
        Database.open(database_path)

    connection = sqlite3.connect(database_path)
    try:
        assert connection.total_changes == 0
        assert _schema_snapshot(connection) == before_schema
        assert _ledger(connection) == before_ledger
        assert (
            connection.execute(
                "SELECT max(version) FROM schema_migrations"
            ).fetchone()[0]
            == 117
        )
    finally:
        connection.close()


def test_recorded_117_with_missing_migration_file_refuses_typed_zero_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version the ledger records past 116, but whose migration file is
    absent from the migrations directory, cannot have its expected shape
    reconstructed at all -- ``Database.open`` refuses with the typed,
    zero-write ``MigrationLineageAmbiguous`` rather than silently
    comparing against 0116 (which would wrongly accept a live schema the
    ledger claims moved on) or crashing uninformatively."""

    from hermes_orchestrator.db import MigrationLineageAmbiguous

    shipped = Path(hermes_orchestrator.db.__file__).with_name("migrations")
    lineage = tmp_path / "migrations"
    shutil.copytree(shipped, lineage)
    # Deliberately remove the real, shipped 0117 file from this lineage
    # copy -- INFRA-375 ships it in ``_MIGRATIONS_DIR`` for real, but this
    # test needs the ledger to record 117 with no migration file behind
    # it at all.
    (lineage / "0117_ci_repair_custody_escalated_origin.sql").unlink()
    monkeypatch.setattr(hermes_orchestrator.db, "_MIGRATIONS_DIR", lineage)

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 116)
    connection = sqlite3.connect(database_path)
    try:
        # Record 117 in the ledger without ever running its migration --
        # exactly what an absent file downstream would leave behind.
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) "
            "VALUES (117, '2026-09-17 00:00:00')"
        )
        connection.commit()
        before_schema = _schema_snapshot(connection)
        before_ledger = _ledger(connection)
    finally:
        connection.close()

    with pytest.raises(MigrationLineageAmbiguous) as raised:
        Database.open(database_path)
    assert raised.value.reason == "migration_lineage_ambiguous"
    assert "117" in str(raised.value)

    connection = sqlite3.connect(database_path)
    try:
        assert connection.total_changes == 0
        assert _schema_snapshot(connection) == before_schema
        assert _ledger(connection) == before_ledger
        assert (
            connection.execute(
                "SELECT max(version) FROM schema_migrations"
            ).fetchone()[0]
            == 117
        )
    finally:
        connection.close()


@pytest.mark.parametrize("staging", ["recorded_115_only", "recorded_116_defective"])
def test_competing_opens_through_the_compatibility_path_converge_on_one_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, staging: str
) -> None:
    """Packet 1, case 3: two ``Database.open`` calls synchronized at the
    ledger snapshot, both on the historical lineage (before 116 is
    recorded, and with the defective 116 already recorded), converge on
    ONE complete accepted schema: one journal identity row, one 116 row,
    one reconciliation event, no partial DDL, and a later reopen writes
    nothing."""

    database_path = tmp_path / "state.db"
    _stage_historical_custody_lineage(database_path)
    if staging == "recorded_116_defective":
        _record_defective_116(database_path)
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
                _assert_complete_accepted_schema(database)
                results[index] = {
                    "schema": _schema_snapshot(database._connection),
                    "ledger": _ledger(database._connection),
                    "journal_id": database.scalar(
                        "SELECT journal_id FROM journal_identity"
                    ),
                    "version_116_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 116"
                    ),
                    "events": len(_reconciled_events(database._connection)),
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

    assert errors == [None, None], errors
    assert results[0] is not None and results[1] is not None
    assert results[0] == results[1]
    assert results[0]["version_116_count"] == 1
    assert results[0]["events"] == 1

    monkeypatch.setattr(Database, "_applied_versions", original_applied_versions)
    reopened = Database.open(database_path)
    try:
        assert reopened._connection.total_changes == 0
        _assert_complete_accepted_schema(reopened)
        assert _schema_snapshot(reopened._connection) == results[0]["schema"]
        assert _ledger(reopened._connection) == results[0]["ledger"]
    finally:
        reopened.close()


def _stage_equivalent_custody_schema(
    database_path: Path, *, indexes: bool = True
) -> None:
    """Accepted lineage through 115 (journal present), then the
    independently written equivalent custody schema pre-created outside
    the runner: the table, and optionally both indexes."""

    _apply_through(database_path, 115)
    statements = hermes_orchestrator.db._migration_statements(
        _EQUIVALENT_CUSTODY_SCHEMA.read_text(encoding="utf-8")
    )
    assert len(statements) == 3
    connection = sqlite3.connect(database_path)
    try:
        for statement in statements if indexes else statements[:1]:
            connection.execute(statement)
        connection.commit()
    finally:
        connection.close()


def test_equivalent_preinstalled_custody_schema_converges_with_only_the_ledger_write(
    tmp_path: Path,
) -> None:
    """Packet 2, case 1: custody objects pre-created from an independently
    frozen, textually different but equivalent schema are accepted -- the
    version-116 ledger row is the only write that boundary makes, and the
    pre-created objects keep their own DDL text (0116's ``IF NOT EXISTS``
    no-ops on them). INFRA-375's real, shipped 0117, its own 0118 (Sol
    correction 558fe7f6 packet 1), correction da7d3bf4's own 0119,
    INFRA-381's own 0120, correction af0d84c0's own 0121, INFRA-387's own
    0122, INFRA-371's real, shipped, renumbered 0123, its own correction
    34c0d70b's 0124, INFRA-386's own 0126, Sol correction c7fe139d's own
    0127, INFRA-393 slice 2's own 0128, INFRA-396's own 0129, INFRA-429's
    own 0130 and INFRA-445 slice A's own 0131 are still unapplied,
    though, and legitimately follow in the SAME open, each adding its own
    column(s)/table and ledger row -- so this open's total writes are
    those fifteen ledger inserts (116's ledger row plus 117's, 118's,
    119's, 120's, 121's, 122's, 123's, 124's, 126's, 127's, 128's,
    129's, 130's and 131's own; every
    ``ALTER TABLE``/``CREATE TABLE``/``CREATE INDEX`` is
    DDL, not counted by ``total_changes``, and 121's own ``INSERT ...
    SELECT`` rebuild copies zero rows since ``candidate_pull_requests`` is
    still empty at this point), and a later reopen, with nothing left
    pending, is a true zero-write replay."""

    database_path = tmp_path / "state.db"
    _stage_equivalent_custody_schema(database_path)
    connection = sqlite3.connect(database_path)
    try:
        assert _fingerprint(connection, _CUSTODY_OBJECTS) == _CUSTODY_SCHEMA_FINGERPRINT
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        # Correction 34c0d70b: 0124's own ledger row is the ninth;
        # INFRA-386's own 0126 ledger row is the tenth; Sol correction
        # c7fe139d's own 0127 ledger row is the eleventh, INFRA-393
        # slice 2's own 0128 ledger row the twelfth, INFRA-396's own
        # 0129 ledger row the thirteenth, INFRA-429's own 0130 ledger
        # row the fourteenth and INFRA-445 slice A's own 0131 ledger
        # row the fifteenth; INFRA-353's own 0132 ledger row the sixteenth;
        # INFRA-352's own 0133 ledger row the seventeenth; INFRA-513's
        # own 0134 ledger row the eighteenth; INFRA-526's own 0135
        # (project_teams rebuild, copying zero rows here) the nineteenth;
        # INFRA-559's own 0136 (DDL only) the twentieth. Further
        # migrations add more changes dynamically.
        assert database._connection.total_changes == len(_migration_versions_from(116))
        _assert_complete_accepted_schema(database)
        assert _reconciled_events(database._connection) == []
        schema = _schema_snapshot(database._connection)
    finally:
        database.close()

    reopened = Database.open(database_path)
    try:
        assert reopened._connection.total_changes == 0
        assert _schema_snapshot(reopened._connection) == schema
    finally:
        reopened.close()


def test_incompatible_preinstalled_custody_table_refuses_with_zero_writes(
    tmp_path: Path,
) -> None:
    """Packet 2, case 2: a same-named ``ci_repair_custody`` table with a
    different shape -- which 0116's ``IF NOT EXISTS`` would silently keep
    -- refuses with the typed ``MigrationIncompatible`` and no committed
    schema or version change."""

    from hermes_orchestrator.db import MigrationIncompatible

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 115)
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(
            "CREATE TABLE ci_repair_custody (project_key TEXT, pr_number INTEGER, "
            "state TEXT);"
        )
        before_schema = _schema_snapshot(connection)
        before_ledger = _ledger(connection)
    finally:
        connection.close()

    with pytest.raises(MigrationIncompatible, match="ci_repair_custody columns"):
        Database.open(database_path)

    connection = sqlite3.connect(database_path)
    try:
        assert _schema_snapshot(connection) == before_schema
        assert _ledger(connection) == before_ledger
        assert connection.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0] == 115
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("variant", "ddl", "reason"),
    [
        (
            "wrong_ownership",
            "CREATE TABLE custody_shadow (project_key TEXT NOT NULL, state TEXT); "
            "CREATE UNIQUE INDEX ci_repair_custody_live_idx ON custody_shadow"
            "(project_key) WHERE state IN ('accepting', 'finalizing');",
            "is owned by table 'custody_shadow'",
        ),
        (
            "wrong_uniqueness",
            "CREATE INDEX ci_repair_custody_live_idx ON ci_repair_custody"
            "(project_key) WHERE state IN ('accepting', 'finalizing');",
            "ci_repair_custody_live_idx uniqueness is 0",
        ),
        (
            "wrong_columns",
            "CREATE INDEX ci_repair_custody_pr_idx ON ci_repair_custody"
            "(project_key);",
            "ci_repair_custody_pr_idx indexed columns are",
        ),
        (
            "missing_partial_predicate",
            "CREATE UNIQUE INDEX ci_repair_custody_live_idx ON ci_repair_custody"
            "(project_key);",
            "ci_repair_custody_live_idx partial flag is 0",
        ),
        (
            "wrong_partial_predicate",
            "CREATE UNIQUE INDEX ci_repair_custody_live_idx ON ci_repair_custody"
            "(project_key) WHERE state = 'accepting';",
            "ci_repair_custody_live_idx definition",
        ),
    ],
)
def test_incompatible_preinstalled_custody_index_refuses_atomically(
    tmp_path: Path, variant: str, ddl: str, reason: str
) -> None:
    """Packet 2, case 3: a same-named index with the wrong owning table,
    the wrong uniqueness, the wrong indexed columns, no partial predicate,
    or a different partial predicate each refuse atomically with the typed
    error; the pre-created equivalent table, the offending index and the
    ledger are all exactly as found."""

    from hermes_orchestrator.db import MigrationIncompatible

    database_path = tmp_path / "state.db"
    _stage_equivalent_custody_schema(database_path, indexes=False)
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(ddl)
        before_schema = _schema_snapshot(connection)
        before_ledger = _ledger(connection)
    finally:
        connection.close()

    with pytest.raises(MigrationIncompatible, match=re.escape(reason)):
        Database.open(database_path)

    connection = sqlite3.connect(database_path)
    try:
        assert _schema_snapshot(connection) == before_schema, variant
        assert _ledger(connection) == before_ledger
        assert connection.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0] == 115
        assert "ci_repair_custody_pr_idx" not in _present(
            connection, _CUSTODY_OBJECTS
        ) or variant == "wrong_columns"
    finally:
        connection.close()


def test_migration_0116_digest_and_custody_fingerprint_are_pinned_across_paths(
    tmp_path: Path,
) -> None:
    """Packet 2, case 4: the shipped 0116's content digest and the
    independent schema fingerprint are pinned literals here; the runner's
    own pinned constants equal them; and the same fingerprint holds on a
    clean upgrade, an equivalent preinstall, a replay, and the historical
    lineage (the concurrent-open test above asserts it on both racers)."""

    migration_116 = (
        Path(hermes_orchestrator.db.__file__).with_name("migrations")
        / "0116_ci_repair_custody.sql"
    )
    assert _sha256(migration_116) == _MIGRATION_0116_SHA256
    assert hashlib.md5(migration_116.read_bytes()).hexdigest() == (
        "8ee1aade865917a7a17cf686840976cf"
    )
    assert _sha256(_HISTORICAL_0115_CUSTODY) == _HISTORICAL_0115_CUSTODY_SHA256
    assert hermes_orchestrator.db._CI_REPAIR_CUSTODY_SHAPE_SHA256 == (
        _CUSTODY_SCHEMA_FINGERPRINT
    )
    assert hermes_orchestrator.db._JOURNAL_IDENTITY_SHAPE_SHA256 == (
        _JOURNAL_SCHEMA_FINGERPRINT
    )

    clean = Database.open(tmp_path / "clean.db")
    try:
        _assert_complete_accepted_schema(clean)
        clean_schema = _schema_snapshot(clean._connection)
    finally:
        clean.close()

    replay = Database.open(tmp_path / "clean.db")
    try:
        assert replay._connection.total_changes == 0
        _assert_complete_accepted_schema(replay)
        assert _schema_snapshot(replay._connection) == clean_schema
    finally:
        replay.close()

    equivalent_path = tmp_path / "equivalent.db"
    _stage_equivalent_custody_schema(equivalent_path)
    equivalent = Database.open(equivalent_path)
    try:
        _assert_complete_accepted_schema(equivalent)
    finally:
        equivalent.close()

    historical_path = tmp_path / "historical.db"
    _stage_historical_custody_lineage(historical_path)
    historical = Database.open(historical_path)
    try:
        _assert_complete_accepted_schema(historical)
    finally:
        historical.close()


def test_competing_opens_never_reexecute_a_bare_add_column_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner re-reads ``schema_migrations`` AFTER taking its own
    ``BEGIN IMMEDIATE`` write lock, so a losing concurrent opener never
    re-executes an already-applied script. Proven with a probe migration
    (``tests/fixtures/0117_bare_add_column_probe.sql``) whose bare
    ``ALTER TABLE ... ADD COLUMN`` fails with ``duplicate column name``
    on re-execution -- long before the ledger insert the IntegrityError
    branch converges on could ever collide. Two synchronized opens both
    succeed, one version-117 row is recorded, and the column exists
    exactly once. INFRA-375's own 0118 (Sol correction 558fe7f6 packet 1),
    correction da7d3bf4's own 0119, INFRA-381's own 0120, correction
    af0d84c0's own 0121, INFRA-387's own 0122, and INFRA-371's real,
    shipped, renumbered 0123 are each unrelated to ``ci_repair_custody``
    and sort after the probe's masked real 117, so they legitimately
    apply too in the same open, each adding its own ledger row."""

    probe = _FIXTURES / "0117_bare_add_column_probe.sql"
    shipped = Path(hermes_orchestrator.db.__file__).with_name("migrations")
    lineage = tmp_path / "migrations"
    shutil.copytree(shipped, lineage)
    shutil.copy2(probe, lineage / probe.name)
    monkeypatch.setattr(hermes_orchestrator.db, "_MIGRATIONS_DIR", lineage)

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 116)
    warmup = sqlite3.connect(database_path)
    try:
        warmup.execute("PRAGMA journal_mode = WAL")
    finally:
        warmup.close()

    # The hazard itself: raw re-execution of the probe fails on the column,
    # not on the ledger.
    hazard_path = tmp_path / "hazard.db"
    _apply_through(hazard_path, 116)
    hazard = sqlite3.connect(hazard_path)
    try:
        hazard.executescript(probe.read_text(encoding="utf-8"))
        with pytest.raises(sqlite3.OperationalError, match="duplicate column name"):
            hazard.executescript(probe.read_text(encoding="utf-8"))
    finally:
        hazard.close()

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
                    "version_117_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 117"
                    ),
                    "version_118_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 118"
                    ),
                    "version_119_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 119"
                    ),
                    "version_120_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 120"
                    ),
                    "version_121_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 121"
                    ),
                    "version_122_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 122"
                    ),
                    "version_123_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 123"
                    ),
                    "version_124_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 124"
                    ),

                    "version_126_count": database.scalar(
                        "SELECT count(*) FROM schema_migrations WHERE version = 126"
                    ),
                    "probe_columns": _columns(database, "ci_repair_custody").count(
                        "probe_escalated_origin"
                    ),
                    "integrity_check": database.scalar("PRAGMA integrity_check"),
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

    assert errors == [None, None], errors
    for result in results:
        assert result == {
            "schema_version": CURRENT_SCHEMA,
            "version_117_count": 1,
            "version_118_count": 1,
            "version_119_count": 1,
            "version_120_count": 1,
            "version_121_count": 1,
            "version_122_count": 1,
            "version_123_count": 1,
            "version_124_count": 1,
            "version_126_count": 1,
            "probe_columns": 1,
            "integrity_check": "ok",
        }


# --- INFRA-364: typed lock-wait refusal and ROLLBACK translation ------------


def test_open_raises_typed_lock_timeout_and_retry_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``Database.open`` raises the typed, retryable
    :class:`MigrationLockTimeout` instead of letting a raw
    ``sqlite3.OperationalError`` propagate when a competing connection
    still holds the write lock past the (injected, short)
    ``busy_timeout_ms`` on the runner's own ``BEGIN IMMEDIATE`` -- zero
    writes, since the failed ``BEGIN IMMEDIATE`` never opened a
    transaction. Releasing the competing lock and retrying then
    succeeds, applying the pending version exactly once."""

    from hermes_orchestrator.db import MigrationBlocked, MigrationLockTimeout

    probe = _FIXTURES / "9132_lock_timeout_probe.sql"
    shipped = Path(hermes_orchestrator.db.__file__).with_name("migrations")
    lineage = tmp_path / "migrations"
    shutil.copytree(shipped, lineage)
    shutil.copy2(probe, lineage / probe.name)
    monkeypatch.setattr(hermes_orchestrator.db, "_MIGRATIONS_DIR", lineage)

    database_path = tmp_path / "state.db"
    # Stage the whole accepted lineage, so the ONLY pending version left
    # when the lineage copy adds the probe is the probe's own -- otherwise
    # a real migration, sorting first, would be the one blocked. The probe
    # is numbered 9132, outside the real migration range: it sorts last
    # and still parses as a version, so no real migration can ever collide
    # with it and this fixture never has to be renumbered again (it
    # already moved 0130 -> 0132 once).
    shipped_max = _max_shipped_version()
    _apply_through(database_path, shipped_max)
    warmup = sqlite3.connect(database_path)
    try:
        warmup.execute("PRAGMA journal_mode = WAL")
    finally:
        warmup.close()

    connection = sqlite3.connect(database_path)
    try:
        before_ledger = _ledger(connection)
        before_schema = _schema_snapshot(connection)
    finally:
        connection.close()

    # Hold the write lock from a second, independent connection -- long
    # enough for the small injected busy_timeout below to elapse, but
    # short enough not to slow the suite (well under 1s of actual wait).
    holder = sqlite3.connect(database_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    holder.execute("CREATE TABLE lock_holder_probe(x INTEGER)")
    try:
        with pytest.raises(MigrationLockTimeout) as raised:
            Database.open(database_path, busy_timeout_ms=100)
        assert isinstance(raised.value, MigrationBlocked)
        assert raised.value.reason == "migration_lock_timeout"
        assert raised.value.version == 9132
        assert "9132" in str(raised.value)
    finally:
        holder.execute("ROLLBACK")
        holder.close()

    connection = sqlite3.connect(database_path)
    try:
        assert _ledger(connection) == before_ledger
        assert _schema_snapshot(connection) == before_schema
        assert connection.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0] == shipped_max
    finally:
        connection.close()

    retried = Database.open(database_path)
    try:
        assert retried.schema_version() == 9132
        assert retried.scalar("PRAGMA integrity_check") == "ok"
        assert (
            retried.scalar(
                "SELECT count(*) FROM schema_migrations WHERE version = 130"
            )
            == 1
        )
    finally:
        retried.close()


def test_rollback_to_savepoint_retains_sqlite_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shipped = Path(hermes_orchestrator.db.__file__).with_name("migrations")
    lineage = tmp_path / "migrations"
    shutil.copytree(shipped, lineage)
    # This probe moved 0122 -> 0123 -> 0125 as real migrations claimed
    # each number in turn. 9125 ends that: outside the real migration
    # range it sorts LAST (so it is the final version this open applies)
    # and still parses, so no real migration can ever collide with it.
    (lineage / "9125_savepoint_probe.sql").write_text(
        "BEGIN IMMEDIATE; SAVEPOINT p; CREATE TABLE discarded(id INTEGER); "
        "ROLLBACK TO p; RELEASE p; CREATE TABLE retained(id INTEGER); "
        "INSERT INTO schema_migrations(version, applied_at) "
        "VALUES (9125, CURRENT_TIMESTAMP); COMMIT;"
    )
    monkeypatch.setattr(hermes_orchestrator.db, "_MIGRATIONS_DIR", lineage)

    # Every real, shipped migration is copied into ``lineage`` too and
    # applies in the same open; the 9125 probe sorts after all of them, so
    # the accepted maximum this proves against is the probe's own version.
    database = Database.open(tmp_path / "state.db")
    try:
        assert database.schema_version() == 9125
        assert _present(database._connection, ("discarded", "retained")) == {
            "retained"
        }
    finally:
        database.close()


def test_bare_rollback_in_migration_script_translates_and_refuses_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A migration script issuing a bare ``ROLLBACK`` (fixture
    ``tests/fixtures/9126_bare_rollback_probe.sql``) is translated to
    unwind exactly its own savepoint, never the runner's outer
    transaction: the runner's ``BEGIN IMMEDIATE`` transaction rolls back
    as a whole (via the typed refusal below), so the probe's own
    ``CREATE TABLE`` is undone AND the version is never recorded in
    ``schema_migrations`` -- a script that rolls itself back must not
    count as applied (INFRA-364)."""

    from hermes_orchestrator.db import MigrationBlocked, MigrationSelfRolledBack

    probe = _FIXTURES / "9126_bare_rollback_probe.sql"
    shipped = Path(hermes_orchestrator.db.__file__).with_name("migrations")
    lineage = tmp_path / "migrations"
    shutil.copytree(shipped, lineage)
    shutil.copy2(probe, lineage / probe.name)
    monkeypatch.setattr(hermes_orchestrator.db, "_MIGRATIONS_DIR", lineage)

    database_path = tmp_path / "state.db"
    # Stage the whole accepted lineage, so the ONLY pending version left
    # when the lineage copy adds the probe is the probe's own. The fixture
    # was renumbered 0123 -> 0124 -> 0126 as real migrations claimed each
    # number in turn; 9126 ends that: it is outside the real migration
    # range, sorts last and still parses, so no real migration can ever
    # collide with it.
    shipped_max = _max_shipped_version()
    _apply_through(database_path, shipped_max)
    connection = sqlite3.connect(database_path)
    try:
        before_ledger = _ledger(connection)
        before_schema = _schema_snapshot(connection)
    finally:
        connection.close()

    with pytest.raises(MigrationSelfRolledBack) as raised:
        Database.open(database_path)
    assert isinstance(raised.value, MigrationBlocked)
    assert raised.value.reason == "migration_self_rolled_back"
    assert raised.value.version == 9126
    assert "9126" in str(raised.value)

    connection = sqlite3.connect(database_path)
    try:
        # The outer runner transaction is unaffected by the translated
        # ROLLBACK: the whole attempt (including the probe's own CREATE
        # TABLE, undone by the translated ROLLBACK TO SAVEPOINT) rolls
        # back together, exactly as it started.
        assert _schema_snapshot(connection) == before_schema
        assert _present(connection, ("probe_rollback_ledger",)) == set()
        # The ledger insert for that version is NOT recorded: a
        # self-rolled-back script never counts as applied.
        assert _ledger(connection) == before_ledger
        assert connection.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0] == shipped_max
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        connection.close()

    # Replay is not silently "fixed": the same script raises the same
    # typed refusal again, still with zero writes.
    with pytest.raises(MigrationSelfRolledBack):
        Database.open(database_path)
    connection = sqlite3.connect(database_path)
    try:
        assert _ledger(connection) == before_ledger
    finally:
        connection.close()


def test_shipped_migrations_never_issue_a_bare_rollback() -> None:
    """None of the accepted, shipped migration scripts rely on
    :func:`hermes_orchestrator.db._within_runner_transaction`'s ``ROLLBACK``
    translation -- confirmed structurally (every statement's head),
    not just by grep, so the translation added for INFRA-364 changes
    nothing about how the real lineage applies."""

    migrations = Path(hermes_orchestrator.db.__file__).with_name("migrations")
    for migration_path in sorted(migrations.glob("[0-9][0-9][0-9][0-9]_*.sql")):
        script = migration_path.read_text(encoding="utf-8")
        for statement in hermes_orchestrator.db._migration_statements(script):
            assert (
                hermes_orchestrator.db._statement_head(statement) != "ROLLBACK"
            ), migration_path.name


def test_migration_0129_admits_a_review_lane_and_preserves_every_row(
    tmp_path: Path,
) -> None:
    """INFRA-396 (managed review lane): on a copy of a schema-128
    database carrying real ``lane_role`` rows, 0129 drops the
    ``lane_role`` CHECK on ``profile_leases``,
    ``cmux_surface_bindings`` and ``cmux_activation_intents`` -- every
    existing row survives verbatim, every index survives, and a
    ``review`` row (which the 0055/0056 CHECK rejected outright) now
    inserts.
    """

    predecessor = tmp_path / "before.db"
    _apply_through(predecessor, 128)
    connection = sqlite3.connect(predecessor)
    try:
        connection.execute(
            "INSERT INTO profile_leases(profile_alias, project_key, state, "
            "acquired_at, cooldown_until, lane_role) VALUES "
            "('max-a', 'demo', 'active', '2026-09-20T00:00:00+00:00', NULL, "
            "'development')"
        )
        connection.execute(
            "INSERT INTO profile_leases(profile_alias, project_key, state, "
            "acquired_at, cooldown_until, lane_role) VALUES "
            "('max-b', 'demo', 'capped', '2026-09-20T00:00:00+00:00', "
            "'2026-09-21T00:00:00+00:00', 'harness')"
        )
        connection.execute(
            "INSERT INTO cmux_surface_bindings(binding_id, role, project_key, "
            "cell_id, session_id, profile_alias, workspace_uuid, surface_uuid, "
            "generation, state, created_at, updated_at, lane_role) VALUES "
            "('binding-dev', 'lead', 'demo', 'cell-dev', 'session-dev', "
            "'max-a', 'workspace-dev', 'surface-dev', 3, 'active', "
            "'2026-09-20T00:00:00+00:00', '2026-09-20T00:00:00+00:00', "
            "'development')"
        )
        connection.execute(
            "INSERT INTO cmux_activation_intents(intent_id, project_key, "
            "cell_id, session_id, profile_alias, state, binding_id, "
            "created_at, updated_at, lane_role) VALUES "
            "('intent-harness', 'demo', 'cell-harness', 'session-harness', "
            "'max-b', 'pending', NULL, '2026-09-20T00:00:00+00:00', "
            "'2026-09-20T00:00:00+00:00', 'harness')"
        )
        connection.commit()
        before = {
            table: connection.execute(
                f"SELECT * FROM {table} ORDER BY rowid"
            ).fetchall()
            for table in (
                "profile_leases",
                "cmux_surface_bindings",
                "cmux_activation_intents",
            )
        }
        before_indexes = {
            (str(row[0]), str(row[1]))
            for row in connection.execute(
                "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index' "
                "AND sql IS NOT NULL AND tbl_name IN "
                "('profile_leases', 'cmux_surface_bindings', "
                "'cmux_activation_intents')"
            )
        }
        # The pre-0129 CHECK is what makes the review lane unwritable.
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO profile_leases(profile_alias, project_key, state, "
                "acquired_at, lane_role) VALUES "
                "('max-c', 'demo', 'active', '2026-09-20T00:00:00+00:00', "
                "'review')"
            )
        connection.rollback()
    finally:
        connection.close()

    upgraded_path = tmp_path / "state.db"
    shutil.copy2(predecessor, upgraded_path)
    database = Database.open(upgraded_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        for table, rows in before.items():
            assert [
                tuple(row)
                for row in database._connection.execute(
                    f"SELECT * FROM {table} ORDER BY rowid"
                )
            ] == [tuple(row) for row in rows]
        assert {
            (str(row["name"]), str(row["tbl_name"]))
            for row in database._connection.execute(
                "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index' "
                "AND sql IS NOT NULL AND tbl_name IN "
                "('profile_leases', 'cmux_surface_bindings', "
                "'cmux_activation_intents')"
            )
        } == before_indexes
        # Every lane_role CHECK is gone: a review lane now exists on all
        # three tables, in one transaction.
        with database.transaction() as open_connection:
            open_connection.execute(
                "INSERT INTO profile_leases(profile_alias, project_key, state, "
                "acquired_at, lane_role) VALUES "
                "('max-c', 'demo', 'active', '2026-09-20T00:00:00+00:00', "
                "'review')"
            )
            open_connection.execute(
                "INSERT INTO cmux_surface_bindings(binding_id, role, "
                "project_key, cell_id, session_id, profile_alias, "
                "workspace_uuid, surface_uuid, generation, state, created_at, "
                "updated_at, lane_role) VALUES "
                "('binding-review', 'lead', 'demo', 'reviewer-seat:demo', "
                "'session-review', 'max-c', 'workspace-review', "
                "'surface-review', 1, 'active', '2026-09-20T00:00:00+00:00', "
                "'2026-09-20T00:00:00+00:00', 'review')"
            )
            open_connection.execute(
                "INSERT INTO cmux_activation_intents(intent_id, project_key, "
                "cell_id, session_id, profile_alias, state, binding_id, "
                "created_at, updated_at, lane_role) VALUES "
                "('intent-review', 'demo', 'reviewer-seat:demo', "
                "'session-review', 'max-c', 'pending', NULL, "
                "'2026-09-20T00:00:00+00:00', '2026-09-20T00:00:00+00:00', "
                "'review')"
            )
        # The unique indexes the rebuild recreated still bind: one lease
        # per (project, lane) and one active lead binding per (cell, lane).
        with (
            pytest.raises(sqlite3.IntegrityError),
            database.transaction() as open_connection,
        ):
            open_connection.execute(
                "INSERT INTO profile_leases(profile_alias, project_key, "
                "state, acquired_at, lane_role) VALUES "
                "('max-d', 'demo', 'active', "
                "'2026-09-20T00:00:00+00:00', 'review')"
            )
        # The OTHER CHECKs the rebuild preserved still bind.
        with (
            pytest.raises(sqlite3.IntegrityError),
            database.transaction() as open_connection,
        ):
            open_connection.execute(
                "INSERT INTO cmux_surface_bindings(binding_id, role, "
                "project_key, cell_id, session_id, profile_alias, "
                "workspace_uuid, surface_uuid, generation, state, "
                "created_at, updated_at, lane_role) VALUES "
                "('binding-bad', 'lead', NULL, NULL, NULL, NULL, 'w', "
                "'s', 1, 'active', '2026-09-20T00:00:00+00:00', "
                "'2026-09-20T00:00:00+00:00', 'review')"
            )
        # The column default survives the rebuild.
        with database.transaction() as open_connection:
            open_connection.execute(
                "INSERT INTO profile_leases(profile_alias, project_key, state, "
                "acquired_at) VALUES "
                "('max-e', 'other', 'active', '2026-09-20T00:00:00+00:00')"
            )
        assert (
            database.scalar(
                "SELECT lane_role FROM profile_leases WHERE profile_alias = ?",
                ("max-e",),
            )
            == "development"
        )
    finally:
        database.close()


# INFRA-407: a contended ``BEGIN IMMEDIATE`` waits for the writer.


def _hold_write_lock(
    database_path: Path, held: threading.Event, hold_seconds: float
) -> None:
    """A second real connection, on its own thread, that takes the write
    lock, signals, holds it for ``hold_seconds`` and commits."""

    holder = sqlite3.connect(database_path, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("CREATE TABLE IF NOT EXISTS busy_probe(x INTEGER)")
        holder.execute("INSERT INTO busy_probe VALUES (1)")
        held.set()
        time.sleep(hold_seconds)
        holder.execute("COMMIT")
    finally:
        holder.close()


def test_contended_begin_immediate_waits_for_the_writer(tmp_path: Path) -> None:
    database_path = tmp_path / "state.db"
    database = Database.open(database_path, busy_timeout_ms=10_000)
    held = threading.Event()
    writer = threading.Thread(
        target=_hold_write_lock, args=(database_path, held, 0.6)
    )
    writer.start()
    try:
        assert held.wait(10)
        started = time.monotonic()
        with database.transaction() as connection:
            waited = time.monotonic() - started
            # The writer's row is visible: this transaction began AFTER
            # the writer committed, not beside it.
            assert connection.execute(
                "SELECT count(*) FROM busy_probe"
            ).fetchone()[0] == 1
            connection.execute("INSERT INTO busy_probe VALUES (2)")
        assert 0.3 < waited < 10
        assert database.scalar("SELECT count(*) FROM busy_probe") == 2
    finally:
        writer.join()
        database.close()


def test_contended_begin_immediate_fails_only_after_the_timeout(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "state.db"
    database = Database.open(database_path, busy_timeout_ms=300)
    held = threading.Event()
    writer = threading.Thread(
        target=_hold_write_lock, args=(database_path, held, 1.5)
    )
    writer.start()
    try:
        assert held.wait(10)
        started = time.monotonic()
        with (
            pytest.raises(sqlite3.OperationalError, match="database is locked"),
            database.transaction(),
        ):
            pass
        waited = time.monotonic() - started
        assert 0.25 <= waited < 1.4
        assert not database._connection.in_transaction
    finally:
        writer.join()
    try:
        # The writer released: the same connection now simply succeeds.
        with database.transaction() as connection:
            connection.execute("INSERT INTO busy_probe VALUES (3)")
        assert database.scalar("SELECT count(*) FROM busy_probe") == 2
    finally:
        database.close()


def test_busy_timeout_default_and_environment_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hermes_orchestrator.db import (
        BUSY_TIMEOUT_ENV,
        DEFAULT_BUSY_TIMEOUT_MS,
        resolve_busy_timeout_ms,
    )

    assert BUSY_TIMEOUT_ENV == "HARNESS_DB_BUSY_TIMEOUT_MS"
    assert DEFAULT_BUSY_TIMEOUT_MS == 30_000
    monkeypatch.delenv(BUSY_TIMEOUT_ENV, raising=False)
    assert resolve_busy_timeout_ms() == 30_000
    for unusable in ("", "soon", "-5", "1.5", "\u00b2"):
        monkeypatch.setenv(BUSY_TIMEOUT_ENV, unusable)
        assert resolve_busy_timeout_ms() == 30_000
    monkeypatch.setenv(BUSY_TIMEOUT_ENV, "99999999999999")
    assert resolve_busy_timeout_ms() == 600_000
    monkeypatch.setenv(BUSY_TIMEOUT_ENV, "0")
    assert resolve_busy_timeout_ms() == 0
    monkeypatch.setenv(BUSY_TIMEOUT_ENV, "1200")
    assert resolve_busy_timeout_ms() == 1200
    database = Database.open(tmp_path / "state.db")
    try:
        assert database.scalar("PRAGMA busy_timeout") == 1200
    finally:
        database.close()


# --- INFRA-429: migration 0130 adopts the live hand-created index ----------

#: The accepted definition of the index migration 0130 installs, normalised
#: the way ``sqlite_master`` stores it. Pinned here so a later edit to the
#: migration's column list is a test failure rather than a silent plan
#: regression.
_EVENTS_TYPE_AGGREGATE_SQL = (
    "CREATE INDEX events_type_aggregate_idx "
    "ON events(event_type, aggregate_id, sequence)"
)


def _events_indexes(connection: sqlite3.Connection) -> list[tuple[str, str]]:
    return [
        (str(row[0]), " ".join(str(row[1]).split()))
        for row in connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'index' "
            "AND tbl_name = 'events' AND sql IS NOT NULL ORDER BY name"
        )
    ]


def test_migration_0130_creates_the_events_type_aggregate_index(
    tmp_path: Path,
) -> None:
    """A fresh database gets exactly the index the live database already
    carries, under exactly that name and with exactly that column list and
    order -- the two must match for 0130 to ADOPT the live one."""

    database = Database.open(tmp_path / "state.db")
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert _events_indexes(database._connection) == [
            ("events_aggregate_idx", "CREATE INDEX events_aggregate_idx "
             "ON events(aggregate_type, aggregate_id, sequence)"),
            ("events_type_aggregate_idx", _EVENTS_TYPE_AGGREGATE_SQL),
        ]
        # The point of the index: an idempotence probe that names an
        # event_type and an aggregate_id but no aggregate_type used to
        # plan as ``SCAN events``.
        plan = " ".join(
            str(row[3])
            for row in database._connection.execute(
                "EXPLAIN QUERY PLAN SELECT 1 FROM events "
                "WHERE event_type = ? AND aggregate_id = ? LIMIT 1",
                ("merge.advanced", "rv-1"),
            )
        )
        assert "events_type_aggregate_idx" in plan
        assert "SCAN events" not in plan
    finally:
        database.close()


def test_migration_0130_adopts_an_identically_defined_existing_index(
    tmp_path: Path,
) -> None:
    """The LIVE database already carries ``events_type_aggregate_idx``,
    hand-created as a repair before this migration existed. 0130 uses
    ``CREATE INDEX IF NOT EXISTS`` with that exact name and column list, so
    applying it there ADOPTS the existing index instead of failing with
    ``index events_type_aggregate_idx already exists``: the statement is a
    no-op, exactly one index of that name remains, its definition is
    untouched, and the ONLY write is 0130's own ledger insert."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 129)
    connection = sqlite3.connect(database_path)
    try:
        # Byte-for-byte what the live repair ran.
        connection.execute(
            "CREATE INDEX events_type_aggregate_idx "
            "ON events(event_type, aggregate_id, sequence)"
        )
        connection.commit()
        before_ledger = _ledger(connection)
        before_indexes = _events_indexes(connection)
    finally:
        connection.close()
    assert [name for name, _ in before_indexes] == [
        "events_aggregate_idx",
        "events_type_aggregate_idx",
    ]

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        # Two writes: 0130's ledger row and INFRA-445 slice A's own
        # 0131 ledger row (its ``aggregate_stack_members`` rebuild
        # copies zero rows on this lineage). The CREATE INDEX itself
        # did nothing. INFRA-353's own 0132 ledger row is the third,
        # INFRA-352's own 0133 ledger row the fourth, INFRA-513's own
        # 0134 ledger row the fifth, INFRA-526's own 0135 (project_teams
        # rebuild, copying zero rows here) the sixth, INFRA-559's own
        # 0136 (DDL only) the seventh. Further migrations add more writes.
        assert database._connection.total_changes == len(_migration_versions_from(130))
        assert _events_indexes(database._connection) == before_indexes
        assert [row[0] for row in _ledger(database._connection)] == [
            row[0] for row in before_ledger
        ] + _migration_versions_from(130)
        assert database.scalar("PRAGMA integrity_check") == "ok"
    finally:
        database.close()

    reopened = Database.open(database_path)
    try:
        assert reopened._connection.total_changes == 0
        assert _events_indexes(reopened._connection) == before_indexes
    finally:
        reopened.close()


def test_migration_0130_silently_keeps_a_differently_defined_existing_index(
    tmp_path: Path,
) -> None:
    """The honest limit of ``IF NOT EXISTS``: it matches on NAME alone. A
    database carrying an index called ``events_type_aggregate_idx`` with a
    DIFFERENT column list keeps that wrong index -- the migration succeeds,
    records 130, and the per-tick probes plan against the wrong index. No
    runtime machinery guards this (nothing in the product ever creates that
    name except 0130 and the one live repair 0130 was written to adopt);
    this test is where the behaviour is pinned, together with the supported
    clearing command an operator runs if it is ever hit:

        DROP INDEX events_type_aggregate_idx;
        DELETE FROM schema_migrations WHERE version = 130;

    then reopen -- 0130 is pending again and installs the accepted
    definition."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 129)
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "CREATE INDEX events_type_aggregate_idx ON events(aggregate_id)"
        )
        connection.commit()
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        # It applies -- IF NOT EXISTS does not compare definitions.
        assert database.schema_version() == CURRENT_SCHEMA
        installed = dict(_events_indexes(database._connection))
        assert installed["events_type_aggregate_idx"] == (
            "CREATE INDEX events_type_aggregate_idx ON events(aggregate_id)"
        )
        # Detected here, and only here: the definition is NOT the accepted
        # one, so the index 0130 exists for is not actually present.
        assert installed["events_type_aggregate_idx"] != (
            _EVENTS_TYPE_AGGREGATE_SQL
        )
    finally:
        database.close()

    # The clearing command in the docstring converges on the accepted shape.
    connection = sqlite3.connect(database_path)
    try:
        connection.execute("DROP INDEX events_type_aggregate_idx")
        connection.execute("DELETE FROM schema_migrations WHERE version = 130")
        connection.commit()
    finally:
        connection.close()

    repaired = Database.open(database_path)
    try:
        assert repaired.schema_version() == CURRENT_SCHEMA
        assert dict(_events_indexes(repaired._connection))[
            "events_type_aggregate_idx"
        ] == _EVENTS_TYPE_AGGREGATE_SQL
    finally:
        repaired.close()


def test_migration_0131_keeps_the_pr2_reboot_founder_row_byte_identical(
    tmp_path: Path,
) -> None:
    """INFRA-445 slice A: a schema-130 database carrying the ONE aggregate
    that exists in production -- ``pr2-reboot``/3605, closed, landed
    ``combined_tree_equivalent``, three ``integrated`` members -- upgrades
    to 0131 with every pre-existing column of every row unchanged.

    ``aggregate_pull_requests`` only gains two columns, read back as
    ``authority_kind='founder'`` and ``integration_seed_sha`` NULL. The
    ``aggregate_stack_members`` rebuild copies every row, and every column
    it keeps is equal; the only difference is the dropped
    ``needs_renewed_review``, which was 0 on every row."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 130)
    head = "29" + "0" * 38
    landed = "2970b0ae" + "0" * 32
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO aggregate_pull_requests(project_key, repository, "
            "pr_number, branch, base_branch, head_sha, revision, "
            "designation_revision, designated_at, designated_by, state, "
            "updated_at, founding_review_id, founding_candidate_sha, "
            "finalized_head_sha, intent_state, landed_merge_sha, "
            "landed_combined_head_sha, landed_relation) VALUES "
            "('pr2-reboot', 'owner/jo-loans', 3605, 'feature/1ALL-3276', "
            "'main', ?, 4, 1, '2026-09-10T00:00:00+00:00', 'operator', "
            "'closed', '2026-09-12T00:00:00+00:00', "
            "'review:pr2-reboot:evt-3276', ?, ?, 'none', ?, ?, "
            "'combined_tree_equivalent')",
            (head, "a" * 40, head, landed, head),
        )
        for position, issue in enumerate(("1ALL-3148", "1ALL-3046", "1ALL-3033"), 1):
            connection.execute(
                "INSERT INTO aggregate_stack_members(project_key, pr_number, "
                "candidate_sha, issue_id, review_id, stacked_head_sha, "
                "position, incorporation_kind, needs_renewed_review, state, "
                "superseded_by_candidate_sha, stacked_at, updated_at) VALUES "
                "('pr2-reboot', 3605, ?, ?, ?, ?, ?, 'ancestor', 0, "
                "'integrated', NULL, '2026-09-11T00:00:00+00:00', "
                "'2026-09-12T00:00:00+00:00')",
                (
                    f"{position}" * 40,
                    issue,
                    f"review:pr2-reboot:evt-{issue}",
                    head,
                    position,
                ),
            )
        connection.commit()
        connection.row_factory = sqlite3.Row
        aggregate_before = dict(
            connection.execute("SELECT * FROM aggregate_pull_requests").fetchone()
        )
        members_before = [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM aggregate_stack_members ORDER BY position"
            )
        ]
    finally:
        connection.close()
    assert {member["needs_renewed_review"] for member in members_before} == {0}

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        aggregate_after = dict(
            database.execute("SELECT * FROM aggregate_pull_requests").fetchone()
        )
        members_after = [
            dict(row)
            for row in database.execute(
                "SELECT * FROM aggregate_stack_members ORDER BY position"
            )
        ]
    finally:
        database.close()

    assert aggregate_after == {
        **aggregate_before,
        "authority_kind": "founder",
        "integration_seed_sha": None,
    }
    assert members_after == [
        {key: value for key, value in member.items() if key != "needs_renewed_review"}
        for member in members_before
    ]


# --- INFRA-526 (INFRA-400 slice 5, state B): 0135 -----------------------
# project_teams CHECK widens to admit the role-named half-bound states.


def test_migration_0135_widens_check_and_preserves_rows(tmp_path: Path) -> None:
    """Migration 0135 rebuilds ``project_teams`` (SQLite requires a table
    rebuild to change a CHECK) so the ``state`` CHECK admits
    ``builder_bound`` / ``reviewer_bound`` alongside the seven values
    migration 0058 already allowed. Every pre-135 row is preserved
    verbatim -- across every state, including the two half-bound legacy
    spellings -- and the rebuild leaves no ``project_teams_0135``
    scratch table behind."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 134)
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            rows = [
                (
                    "proj-ready",
                    1,
                    "ready",
                    "/repo/proj-ready",
                    "main",
                    "cell-ready",
                    "sess-ready",
                    "max-c",
                    1,
                    "thread-ready",
                    1,
                    "gpt-5-codex",
                    "openai",
                    "reason-ready",
                    "t1",
                    "t2",
                    "t3",
                ),
                (
                    "proj-fable",
                    1,
                    "fable_bound",
                    "/repo/proj-fable",
                    "main",
                    "cell-fable",
                    "sess-fable",
                    "max-c",
                    1,
                    "thread-fable",
                    1,
                    "gpt-5-codex",
                    "openai",
                    "reason-fable",
                    "t4",
                    "t5",
                    "t6",
                ),
                (
                    "proj-sol",
                    1,
                    "sol_bound",
                    "/repo/proj-sol",
                    "main",
                    "cell-sol",
                    "sess-sol",
                    "max-c",
                    1,
                    "thread-sol",
                    1,
                    "gpt-5-codex",
                    "openai",
                    "reason-sol",
                    "t7",
                    "t8",
                    "t9",
                ),
                (
                    "proj-retired",
                    1,
                    "retired",
                    "/repo/proj-retired",
                    "main",
                    "cell-retired",
                    "sess-retired",
                    "max-c",
                    1,
                    "thread-retired",
                    1,
                    "gpt-5-codex",
                    "openai",
                    "reason-retired",
                    "t10",
                    "t11",
                    "t12",
                ),
                (
                    "proj-superseded",
                    1,
                    "superseded",
                    "/repo/proj-superseded",
                    "main",
                    "cell-superseded",
                    "sess-superseded",
                    "max-c",
                    1,
                    "thread-superseded",
                    1,
                    "gpt-5-codex",
                    "openai",
                    "reason-superseded",
                    "t13",
                    "t14",
                    "t15",
                ),
            ]
            connection.executemany(
                "INSERT INTO project_teams(project_key, generation, state, "
                "repo_path, integration_branch, fable_cell_id, "
                "fable_session_id, fable_profile_alias, fable_generation, "
                "sol_thread_id, sol_generation, sol_model, sol_provider, "
                "reason, created_at, updated_at, retired_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        before_rows = sorted(
            tuple(row)
            for row in connection.execute(
                "SELECT project_key, generation, state, repo_path, "
                "integration_branch, fable_cell_id, fable_session_id, "
                "fable_profile_alias, fable_generation, sol_thread_id, "
                "sol_generation, sol_model, sol_provider, reason, "
                "created_at, updated_at, retired_at FROM project_teams"
            )
        )
        assert len(before_rows) == 5
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.scalar("PRAGMA integrity_check") == "ok"
        after_rows = sorted(
            tuple(row)
            for row in database._connection.execute(
                "SELECT project_key, generation, state, repo_path, "
                "integration_branch, fable_cell_id, fable_session_id, "
                "fable_profile_alias, fable_generation, sol_thread_id, "
                "sol_generation, sol_model, sol_provider, reason, "
                "created_at, updated_at, retired_at FROM project_teams"
            )
        )
        assert after_rows == before_rows

        index_sql = database.scalar(
            "SELECT sql FROM sqlite_master WHERE type = 'index' "
            "AND name = 'one_live_team_per_project'"
        )
        assert index_sql is not None
        assert "state NOT IN ('superseded', 'retired')" in " ".join(
            str(index_sql).split()
        )
        assert (
            database.scalar(
                "SELECT count(*) FROM sqlite_master WHERE type = 'table' "
                "AND name = 'project_teams_0135'"
            )
            == 0
        )

        with database.transaction() as conn:
            conn.execute(
                "INSERT INTO project_teams(project_key, generation, state, "
                "repo_path, integration_branch, created_at, updated_at) "
                "VALUES ('proj-builder', 1, 'builder_bound', '/repo', "
                "'main', 't16', 't17')"
            )

        with pytest.raises(sqlite3.IntegrityError), database.transaction() as conn:
            conn.execute(
                "INSERT INTO project_teams(project_key, generation, state, "
                "repo_path, integration_branch, created_at, updated_at) "
                "VALUES ('proj-bogus', 1, 'not_a_real_state', '/repo', "
                "'main', 't18', 't19')"
            )

        final_rows = sorted(
            tuple(row)
            for row in database._connection.execute(
                "SELECT project_key, generation, state, repo_path, "
                "integration_branch, fable_cell_id, fable_session_id, "
                "fable_profile_alias, fable_generation, sol_thread_id, "
                "sol_generation, sol_model, sol_provider, reason, "
                "created_at, updated_at, retired_at FROM project_teams "
                "WHERE project_key != 'proj-builder'"
            )
        )
    finally:
        database.close()

    # Replay: reopening an already-135 database runs no migration file
    # above 135 (nothing to apply) and every row -- including the one
    # ``builder_bound`` insert made above -- is untouched.
    reopened = Database.open(database_path)
    try:
        assert reopened.schema_version() == CURRENT_SCHEMA
        assert (
            sorted(
                tuple(row)
                for row in reopened._connection.execute(
                    "SELECT project_key, generation, state, repo_path, "
                    "integration_branch, fable_cell_id, fable_session_id, "
                    "fable_profile_alias, fable_generation, sol_thread_id, "
                    "sol_generation, sol_model, sol_provider, reason, "
                    "created_at, updated_at, retired_at FROM project_teams "
                    "WHERE project_key != 'proj-builder'"
                )
            )
            == final_rows
        )
        assert (
            reopened.scalar(
                "SELECT state FROM project_teams WHERE project_key = 'proj-builder'"
            )
            == "builder_bound"
        )
    finally:
        reopened.close()


def test_migration_0137_keeps_the_profile_rollouts_high_water_mark(
    tmp_path: Path,
) -> None:
    """INFRA-515: 0137 rebuilds ``profile_rollouts`` by copy. The copy
    alone would set the new table's AUTOINCREMENT mark to its highest
    SURVIVING id; the old table's higher mark is carried over, so an id
    once issued (here 2, whose row is gone) is never issued again."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 136)
    connection = sqlite3.connect(database_path)
    try:
        for key in ("rollout-a", "rollout-b"):
            connection.execute(
                "INSERT INTO profile_rollouts(idempotency_key, scope, action, "
                "state, requested_by, created_at, updated_at) VALUES "
                "(?, 'future_workers', 'apply', 'pending', 'operator', "
                "'2026-09-25T00:00:00+00:00', '2026-09-25T00:00:00+00:00')",
                (key,),
            )
        connection.execute("DELETE FROM profile_rollouts WHERE rollout_id = 2")
        connection.commit()
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.scalar(
            "SELECT seq FROM sqlite_sequence WHERE name = 'profile_rollouts'"
        ) == 2
        assert database.scalar(
            "SELECT COUNT(*) FROM sqlite_sequence "
            "WHERE name = 'profile_rollouts_0137_old'"
        ) == 0
        with database.transaction() as write:
            cursor = write.execute(
                "INSERT INTO profile_rollouts(idempotency_key, scope, action, "
                "state, requested_by, created_at, updated_at) VALUES "
                "('rollout-c', 'future_workers', 'apply', 'pending', "
                "'operator', '2026-09-25T00:00:00+00:00', "
                "'2026-09-25T00:00:00+00:00')"
            )
            assert cursor.lastrowid == 3
    finally:
        database.close()


def test_migration_0138_keeps_every_rollout_row_and_admits_the_orchestrator(
    tmp_path: Path,
) -> None:
    """INFRA-516: 0138 rebuilds ``profile_rollouts`` again. A
    ``selected_workers`` row (every INFRA-515 column), a broadcast row and
    the AUTOINCREMENT mark survive; the ``orchestrator_replacement`` scope,
    its ``orchestrator`` target and the supervisor journal are admitted
    for that scope only."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 137)
    stamp = "2026-09-25T00:00:00+00:00"
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO profile_rollouts(idempotency_key, scope, action, "
            "state, requested_by, created_at, updated_at) VALUES "
            "('broadcast', 'future_workers', 'apply', 'pending', 'operator', "
            "?, ?)",
            (stamp, stamp),
        )
        connection.execute(
            "INSERT INTO profile_rollouts(idempotency_key, scope, action, "
            "state, failure_reason, requested_by, created_at, updated_at, "
            "request_key, target_project_key, target_role, target_seat_id, "
            "target_generation, target_session_id, owner_note) VALUES "
            "('req#w', 'selected_workers', 'apply', 'failed', 'owner_error', "
            "'operator', ?, ?, 'req', 'alpha', 'implementer', 'cell-1', 4, "
            "'session-4', 'boom')",
            (stamp, stamp),
        )
        connection.execute(
            "INSERT INTO profile_rollouts(idempotency_key, scope, action, "
            "state, requested_by, created_at, updated_at) VALUES "
            "('gone', 'future_workers', 'apply', 'pending', 'operator', ?, ?)",
            (stamp, stamp),
        )
        connection.execute("DELETE FROM profile_rollouts WHERE rollout_id = 3")
        connection.commit()
        before = connection.execute(
            "SELECT rollout_id, idempotency_key, scope, state, failure_reason, "
            "request_key, target_project_key, target_role, target_seat_id, "
            "target_generation, target_session_id, owner_note "
            "FROM profile_rollouts ORDER BY rollout_id"
        ).fetchall()
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() >= 138
        after = [
            tuple(row)
            for row in database.execute(
                "SELECT rollout_id, idempotency_key, scope, state, "
                "failure_reason, request_key, target_project_key, target_role, "
                "target_seat_id, target_generation, target_session_id, "
                "owner_note FROM profile_rollouts ORDER BY rollout_id"
            ).fetchall()
        ]
        assert after == [tuple(row) for row in before]
        assert database.scalar(
            "SELECT count(*) FROM sqlite_master WHERE name LIKE '%0138_old'"
        ) == 0

        def insert(scope: str, role: str | None, step: str | None) -> int:
            with database.transaction() as write:
                cursor = write.execute(
                    "INSERT INTO profile_rollouts(idempotency_key, scope, "
                    "action, state, requested_by, created_at, updated_at, "
                    "target_project_key, target_role, target_seat_id, "
                    "target_generation, supervisor_step, supervisor_step_at) "
                    "VALUES (?, ?, 'apply', 'pending', 'operator', ?, ?, "
                    "?, ?, ?, ?, ?, ?)",
                    (
                        f"{scope}-{role}-{step}",
                        scope,
                        stamp,
                        stamp,
                        None if role is None else "",
                        role,
                        None if role is None else "orchestrator",
                        None if role is None else 1,
                        step,
                        None if step is None else stamp,
                    ),
                )
                return int(cursor.lastrowid or 0)

        # The mark carried: id 3 (deleted) is never reissued.
        assert insert("orchestrator_replacement", "orchestrator", "adopting") == 4
        for bad in (
            ("selected_workers", "orchestrator", None),
            ("orchestrator_replacement", "implementer", None),
            ("orchestrator_replacement", None, None),
            ("future_workers", None, "adopting"),
            # Only the daemon tick's two steps exist.
            ("orchestrator_replacement", "orchestrator", "stopping"),
        ):
            with pytest.raises(sqlite3.IntegrityError):
                insert(*bad)
        with pytest.raises(sqlite3.IntegrityError), database.transaction() as w:
            w.execute(
                "UPDATE profile_rollouts SET state = 'done' WHERE rollout_id = 4"
            )
        with database.transaction() as w:
            w.execute(
                "UPDATE profile_rollouts SET state = 'done', "
                "supervisor_step = NULL, supervisor_step_at = NULL "
                "WHERE rollout_id = 4"
            )
    finally:
        database.close()


def test_migration_0139_preserves_rows_and_adds_account_columns(
    tmp_path: Path,
) -> None:
    """INFRA-586 (D4, S587-B): a database left at schema 138 with
    existing ``profile_capacity_observations`` rows upgrades additively --
    every row survives, reading NULL for both new columns -- and the
    fresh columns are usable (and range-checked) going forward. The
    migration rebuilds the table to widen the ``source`` CHECK for the
    usage census's own ``usage_census`` source; that CHECK still refuses
    an unknown source."""

    database_path = tmp_path / "state.db"
    _apply_through(database_path, 138)
    stamp = "2026-09-26T00:00:00+00:00"
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at, resets_at, "
            "detail, limit_kind) VALUES "
            "('max-a', 'fable', 'capped', 'provider_limit', ?, ?, "
            "'weekly cap', 'fable')",
            (stamp, "2026-10-03T00:00:00+00:00"),
        )
        connection.execute(
            "INSERT INTO profile_capacity_observations("
            "profile_alias, model, state, source, observed_at) VALUES "
            "('max-b', 'fable', 'available', 'operator_attestation', ?)",
            (stamp,),
        )
        connection.commit()
        before = connection.execute(
            "SELECT observation_id, profile_alias, model, state, source, "
            "observed_at, resets_at, detail, limit_kind "
            "FROM profile_capacity_observations ORDER BY observation_id"
        ).fetchall()
    finally:
        connection.close()

    database = Database.open(database_path)
    try:
        assert database.schema_version() == CURRENT_SCHEMA
        assert database.schema_version() >= 139
        rows = database.execute(
            "SELECT observation_id, profile_alias, model, state, source, "
            "observed_at, resets_at, detail, limit_kind, account_alias, "
            "used_percent FROM profile_capacity_observations "
            "ORDER BY observation_id"
        ).fetchall()
        assert [tuple(row)[:9] for row in rows] == [tuple(row) for row in before]
        # Every pre-0139 row reads NULL for both new columns.
        assert [(row["account_alias"], row["used_percent"]) for row in rows] == [
            (None, None),
            (None, None),
        ]

        with database.transaction() as write:
            write.execute(
                "INSERT INTO profile_capacity_observations("
                "profile_alias, model, state, source, observed_at, "
                "account_alias, used_percent) VALUES "
                "('max-c', 'fable', 'available', 'usage_census', ?, "
                "'acct-1', 42.5)",
                (stamp,),
            )
        written = database.execute(
            "SELECT account_alias, used_percent "
            "FROM profile_capacity_observations WHERE profile_alias = 'max-c'"
        ).fetchone()
        assert written["account_alias"] == "acct-1"
        assert written["used_percent"] == 42.5

        # The widened CHECK admits the census's own source but still
        # refuses one it does not name.
        with pytest.raises(sqlite3.IntegrityError), database.transaction() as write:
            write.execute(
                "INSERT INTO profile_capacity_observations("
                "profile_alias, model, state, source, observed_at) "
                "VALUES ('max-g', 'fable', 'available', 'bogus_source', ?)",
                (stamp,),
            )

        for bad_percent in (-1, 100.1):
            with (
                pytest.raises(sqlite3.IntegrityError),
                database.transaction() as write,
            ):
                write.execute(
                    "INSERT INTO profile_capacity_observations("
                    "profile_alias, model, state, source, observed_at, "
                    "used_percent) VALUES "
                    "('max-d', 'fable', 'available', 'usage_census', "
                    "?, ?)",
                    (stamp, bad_percent),
                )

        # The boundary values are accepted, and NULL is unaffected by the
        # CHECK (used before and after this migration).
        with database.transaction() as write:
            write.execute(
                "INSERT INTO profile_capacity_observations("
                "profile_alias, model, state, source, observed_at, "
                "used_percent) VALUES "
                "('max-e', 'fable', 'available', 'usage_census', ?, 0)",
                (stamp,),
            )
            write.execute(
                "INSERT INTO profile_capacity_observations("
                "profile_alias, model, state, source, observed_at, "
                "used_percent) VALUES "
                "('max-f', 'fable', 'available', 'usage_census', ?, 100)",
                (stamp,),
            )
    finally:
        database.close()
