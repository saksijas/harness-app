"""INFRA-254 Merger correction 45eff5e6: an invalid version-2
``config/roles.yaml`` durably receipts one actionable
``config.topology_invalid`` control operation per active project cell,
never duplicates it across unchanged ticks or a restart, supersedes it
when the diagnostics change, and settles it once the topology becomes
valid again -- all while ``load_settings`` keeps running on legacy
role defaults, exactly as INFRA-254 (d991ff4) already made it do.
"""

from __future__ import annotations

import json
from pathlib import Path

from hermes_orchestrator.config import load_settings
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.role_bindings import RoleBindingsConfig
from hermes_orchestrator.topology_attention import (
    TOPOLOGY_INVALID_KIND,
    TopologyAttention,
)

_INVALID_TOPOLOGY_YAML = """\
version: 2
templates:
  merger:
    kind: merger
    purpose: Bounded merger/reviewer
    runtime: codex
    model: gpt-5.6-sol
    role_package: bounded-merger-v1
    wake_route: none
assignments:
  - project: ghost-project
    role: merger
    required: true
    lane_role: merger
"""

_CELL_ID = "cell-1"
_PROJECT_KEY = "demo"
_SESSION_ID = "session-1"


def _seed_active_cell(
    database: Database,
    *,
    cell_id: str = _CELL_ID,
    project_key: str = _PROJECT_KEY,
    session_id: str = _SESSION_ID,
) -> None:
    """A minimal active development-lane cell (mirrors the shape used
    by ``tests/test_dashboard_sources.py``'s ``_insert_cell`` and
    ``tests/test_runtime.py``'s ``seed_live_fable_cell``)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at"
            ") VALUES (?, ?, 'active', 'max-a', ?, 'development', ?, ?)",
            (
                cell_id,
                project_key,
                session_id,
                "2026-09-07T00:00:00+00:00",
                "2026-09-07T00:00:00+00:00",
            ),
        )


def _build(tmp_path: Path) -> tuple[Database, TopologyAttention]:
    database = Database.open(tmp_path / "state.db")
    control = ControlOperations(database, events=EventStore(database))
    return database, TopologyAttention(database, control)


def _published_rows(database: Database) -> list:
    return database.execute(
        "SELECT operation_id, session_id, dedup_key, result_json, state "
        "FROM control_operations WHERE kind = ? AND state = 'published'",
        (TOPOLOGY_INVALID_KIND,),
    ).fetchall()


def _all_rows(database: Database) -> list:
    return database.execute(
        "SELECT operation_id, session_id, dedup_key, result_json, state "
        "FROM control_operations WHERE kind = ?",
        (TOPOLOGY_INVALID_KIND,),
    ).fetchall()


def test_invalid_topology_records_one_durable_receipt_daemon_stays_up(
    tmp_path: Path, configured_repo: tuple[Path, Path]
) -> None:
    repo_root, _state_dir = configured_repo
    (repo_root / "config/roles.yaml").write_text(
        _INVALID_TOPOLOGY_YAML, encoding="utf-8"
    )

    settings = load_settings(repo_root)

    # d991ff4's fail-OPEN behavior: never raises, legacy defaults stay
    # in effect, and every diagnostic lands on topology_error.
    assert settings.topology_error is not None
    legacy = RoleBindingsConfig()
    assert settings.roles.resolve(None, "orchestrator") == legacy.resolve(
        None, "orchestrator"
    )

    database, attention = _build(tmp_path)
    _seed_active_cell(database)

    result = attention.reconcile(settings.topology_error)

    assert len(result.recorded) == 1
    rows = _published_rows(database)
    assert len(rows) == 1
    row = rows[0]
    assert row["session_id"] == _SESSION_ID
    assert row["state"] == "published"
    result_json = json.loads(row["result_json"])
    assert result_json["diagnostics"] == settings.topology_error
    database.close()


def test_unchanged_ticks_and_restart_record_no_duplicate(
    tmp_path: Path, configured_repo: tuple[Path, Path]
) -> None:
    repo_root, _state_dir = configured_repo
    (repo_root / "config/roles.yaml").write_text(
        _INVALID_TOPOLOGY_YAML, encoding="utf-8"
    )
    settings = load_settings(repo_root)
    assert settings.topology_error is not None

    database, attention = _build(tmp_path)
    _seed_active_cell(database)

    attention.reconcile(settings.topology_error)
    attention.reconcile(settings.topology_error)
    attention.reconcile(settings.topology_error)
    assert len(_published_rows(database)) == 1

    # A fresh TopologyAttention instance simulates a daemon restart --
    # the dedup key alone (not any in-memory state) must keep this an
    # idempotent no-op.
    control = ControlOperations(database, events=EventStore(database))
    restarted = TopologyAttention(database, control)
    restarted.reconcile(settings.topology_error)

    assert len(_published_rows(database)) == 1
    database.close()


def test_changed_diagnostics_supersede_the_prior_receipt(
    tmp_path: Path, configured_repo: tuple[Path, Path]
) -> None:
    repo_root, _state_dir = configured_repo
    (repo_root / "config/roles.yaml").write_text(
        _INVALID_TOPOLOGY_YAML, encoding="utf-8"
    )
    settings = load_settings(repo_root)
    assert settings.topology_error is not None

    database, attention = _build(tmp_path)
    _seed_active_cell(database)

    attention.reconcile(settings.topology_error)
    first_rows = _published_rows(database)
    assert len(first_rows) == 1
    first_operation_id = first_rows[0]["operation_id"]

    attention.reconcile("a completely different diagnostic string")

    published = _published_rows(database)
    assert len(published) == 1
    assert published[0]["operation_id"] != first_operation_id

    all_rows = {row["operation_id"]: row["state"] for row in _all_rows(database)}
    assert all_rows[first_operation_id] == "superseded"
    database.close()


def test_valid_topology_settles_the_receipt(
    tmp_path: Path, configured_repo: tuple[Path, Path]
) -> None:
    repo_root, _state_dir = configured_repo
    (repo_root / "config/roles.yaml").write_text(
        _INVALID_TOPOLOGY_YAML, encoding="utf-8"
    )
    settings = load_settings(repo_root)
    assert settings.topology_error is not None

    database, attention = _build(tmp_path)
    _seed_active_cell(database)
    attention.reconcile(settings.topology_error)
    assert len(_published_rows(database)) == 1

    result = attention.reconcile(None)

    assert len(_published_rows(database)) == 0
    assert len(result.superseded) == 1
    settled_row = _all_rows(database)[0]
    assert settled_row["state"] == "superseded"
    assert (
        json.loads(settled_row["result_json"])["diagnostics"]
        == settings.topology_error
    )
    database.close()
