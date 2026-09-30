"""Tests for the durable managed-launch log (INFRA-291, reviewer
correction packet 4)."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.managed_launches import (
    MANAGED_HOOKS_DISABLED_VALUE,
    active_lead_binding_matches_in,
    associate_seat_pid,
    lead_seat_row,
    newest_launch,
    record_managed_launch,
    settings_sha256,
)

CELL = "cell-1"
SESSION = "session-1"
# The failed-launch reseat's replacement session/profile (INFRA-302
# reopened) -- never the incumbent's own.
SESSION_2 = "session-2"
BINDING_CREATED_AT = "2026-01-01T00:00:00+00:00"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def events(database: Database) -> EventStore:
    return EventStore(database)


def association_event_count(database: Database) -> int:
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'managed_launch.seat_pid_associated'"
        )
    )


def total_event_count(database: Database) -> int:
    return int(database.scalar("SELECT COUNT(*) FROM events"))


def managed_launch_rows(database: Database) -> list[tuple[object, ...]]:
    """Every ``managed_launches`` column, for every row, in a stable
    order -- a byte-identical before/after snapshot proves a refused
    ``associate_seat_pid`` call wrote nothing at all, not merely that
    the one field it might have touched was untouched."""

    rows = database.execute(
        "SELECT * FROM managed_launches ORDER BY rowid"
    ).fetchall()
    return [tuple(row) for row in rows]


def insert_binding(
    database: Database,
    *,
    binding_id: str,
    role: str = "lead",
    cell_id: str | None = CELL,
    session_id: str | None = SESSION,
    generation: int = 1,
    state: str = "active",
    project_key: str | None = "demo",
    profile_alias: str | None = "max-a",
    workspace_uuid: str = "workspace-1",
    surface_uuid: str = "surface-1",
) -> None:
    """Seed one real ``cmux_surface_bindings`` row (migrations
    0025/0026/0056) -- the durable evidence
    :func:`active_lead_binding_matches_in` reads. A direct-INSERT
    pattern rather than going through
    ``CmuxSurfaceBindings.bind_lead``, since several tests here need
    non-active states (``closed``, ``stale``) and an ``orchestrator``
    role that ``bind_lead`` itself never produces.
    """

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO cmux_surface_bindings("
            "binding_id, role, project_key, cell_id, session_id, "
            "profile_alias, workspace_uuid, surface_uuid, generation, "
            "state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                binding_id,
                role,
                project_key,
                cell_id,
                session_id,
                profile_alias,
                workspace_uuid,
                surface_uuid,
                generation,
                state,
                BINDING_CREATED_AT,
                BINDING_CREATED_AT,
            ),
        )


def insert_failed_launch_reseat(
    database: Database,
    *,
    reseat_id: str,
    cell_id: str = CELL,
    project_key: str = "demo",
    issue_id: str = "issue-1",
    incumbent_session_id: str = SESSION,
    incumbent_profile_alias: str = "max-a",
    incumbent_generation: int = 1,
    replacement_session_id: str = SESSION_2,
    replacement_profile_alias: str = "max-b",
    assignment_id: str = "assignment-1",
    state: str = "staged",
) -> None:
    """Seed one real ``failed_launch_reseats`` row (migration 0096) --
    the durable authority ``STAGED_REPLACEMENT_SQL``'s reseat clause
    reads. Deliberately writes NO handoff and NO permit: a failed-launch
    reseat is never a handoff (INFRA-302 reopened)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO failed_launch_reseats("
            "reseat_id, project_key, cell_id, issue_id, "
            "incumbent_session_id, incumbent_profile_alias, "
            "incumbent_generation, replacement_session_id, "
            "replacement_profile_alias, assignment_id, state, "
            "created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                reseat_id,
                project_key,
                cell_id,
                issue_id,
                incumbent_session_id,
                incumbent_profile_alias,
                incumbent_generation,
                replacement_session_id,
                replacement_profile_alias,
                assignment_id,
                state,
                BINDING_CREATED_AT,
                BINDING_CREATED_AT,
            ),
        )


def test_settings_sha256_is_none_for_a_missing_file(tmp_path: Path) -> None:
    assert settings_sha256(tmp_path / "does-not-exist.json") is None


def test_settings_sha256_is_stable_for_identical_content(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("{}", encoding="utf-8")
    first = settings_sha256(path)
    second = settings_sha256(path)
    assert first is not None
    assert first == second


def test_settings_sha256_changes_when_content_changes(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("{}", encoding="utf-8")
    before = settings_sha256(path)
    path.write_text('{"changed": true}', encoding="utf-8")
    after = settings_sha256(path)
    assert before != after


def test_record_managed_launch_persists_every_field(
    database: Database, tmp_path: Path
) -> None:
    settings_path = tmp_path / "settings.json"
    settings_path.write_text("{}", encoding="utf-8")

    record = record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        settings_sha256=settings_sha256(settings_path),
        env={
            "CMUX_CLAUDE_HOOKS_DISABLED": "1",
            "CMUX_CLAUDE_HOOK_CMUX_BIN": "/opt/cmux/bin/cmux",
        },
        now=lambda: datetime(2026, 1, 1, tzinfo=UTC),
        ids=lambda: "fixed-launch-id",
    )

    assert record.launch_id == "fixed-launch-id"
    assert record.cell_id == CELL
    assert record.session_id == SESSION
    assert record.generation == 1
    assert record.seat_pid is None
    assert record.settings_sha256 == settings_sha256(settings_path)
    assert record.hooks_disabled_env == MANAGED_HOOKS_DISABLED_VALUE
    assert record.cmux_hook_bin_env == "/opt/cmux/bin/cmux"
    assert record.launched_at == "2026-01-01T00:00:00+00:00"

    readback = newest_launch(
        database, cell_id=CELL, session_id=SESSION, generation=1
    )
    assert readback == record


def test_record_managed_launch_with_a_confirmed_pid(
    database: Database, tmp_path: Path
) -> None:
    settings_path = tmp_path / "settings.json"
    settings_path.write_text("{}", encoding="utf-8")

    record = record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=2,
        settings_sha256=settings_sha256(settings_path),
        env={"CMUX_CLAUDE_HOOKS_DISABLED": "1"},
        seat_pid=4242,
    )

    assert record.seat_pid == 4242
    readback = newest_launch(
        database, cell_id=CELL, session_id=SESSION, generation=2
    )
    assert readback is not None
    assert readback.seat_pid == 4242


def test_newest_launch_is_none_when_never_recorded(database: Database) -> None:
    assert (
        newest_launch(database, cell_id=CELL, session_id=SESSION, generation=1)
        is None
    )


def test_newest_launch_is_the_most_recent_of_several_rows(
    database: Database, tmp_path: Path
) -> None:
    settings_path = tmp_path / "settings.json"
    settings_path.write_text("{}", encoding="utf-8")

    record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        settings_sha256=settings_sha256(settings_path),
        env={"CMUX_CLAUDE_HOOKS_DISABLED": "1"},
        seat_pid=1111,
        now=lambda: datetime(2026, 1, 1, tzinfo=UTC),
        ids=lambda: "launch-old",
    )
    record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        settings_sha256=settings_sha256(settings_path),
        env={"CMUX_CLAUDE_HOOKS_DISABLED": "1"},
        seat_pid=2222,
        now=lambda: datetime(2026, 1, 2, tzinfo=UTC),
        ids=lambda: "launch-new",
    )

    readback = newest_launch(
        database, cell_id=CELL, session_id=SESSION, generation=1
    )
    assert readback is not None
    assert readback.launch_id == "launch-new"
    assert readback.seat_pid == 2222


def test_newest_launch_scoped_to_the_exact_generation(
    database: Database, tmp_path: Path
) -> None:
    settings_path = tmp_path / "settings.json"
    settings_path.write_text("{}", encoding="utf-8")

    record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        settings_sha256=settings_sha256(settings_path),
        env={"CMUX_CLAUDE_HOOKS_DISABLED": "1"},
        seat_pid=1111,
    )
    record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=2,
        settings_sha256=settings_sha256(settings_path),
        env={"CMUX_CLAUDE_HOOKS_DISABLED": "1"},
        seat_pid=2222,
    )

    gen1 = newest_launch(database, cell_id=CELL, session_id=SESSION, generation=1)
    gen2 = newest_launch(database, cell_id=CELL, session_id=SESSION, generation=2)
    assert gen1 is not None and gen1.seat_pid == 1111
    assert gen2 is not None and gen2.seat_pid == 2222


# -- associate_seat_pid (INFRA-263 reopened) ------------------------------


def test_associate_seat_pid_fills_a_null_pid_and_journals_one_event(
    database: Database, events: EventStore
) -> None:
    record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        settings_sha256=None,
        env={},
        ids=lambda: "launch-null-pid",
    )
    insert_binding(database, binding_id="binding-null-pid")

    associated = associate_seat_pid(
        database,
        events=events,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        seat_pid=4242,
        evidence="rotation:live_claude_root",
        binding_id="binding-null-pid",
    )

    assert associated is not None
    assert associated.launch_id == "launch-null-pid"
    assert associated.seat_pid == 4242
    readback = newest_launch(database, cell_id=CELL, session_id=SESSION, generation=1)
    assert readback is not None
    assert readback.seat_pid == 4242
    assert association_event_count(database) == 1
    payload = json.loads(
        str(
            database.scalar(
                "SELECT payload_json FROM events "
                "WHERE event_type = 'managed_launch.seat_pid_associated'"
            )
        )
    )
    assert payload["cell_id"] == CELL
    assert payload["session_id"] == SESSION
    assert payload["generation"] == 1
    assert payload["seat_pid"] == 4242
    assert payload["evidence"] == "rotation:live_claude_root"


def test_associate_seat_pid_a_second_identical_association_is_a_no_write_no_op(
    database: Database, events: EventStore
) -> None:
    record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        settings_sha256=None,
        env={},
    )
    insert_binding(database, binding_id="binding-idempotent")
    first = associate_seat_pid(
        database,
        events=events,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        seat_pid=4242,
        evidence="rotation:live_claude_root",
        binding_id="binding-idempotent",
    )
    assert first is not None
    assert association_event_count(database) == 1

    second = associate_seat_pid(
        database,
        events=events,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        seat_pid=4242,
        evidence="rotation:live_claude_root",
        binding_id="binding-idempotent",
    )

    assert second is not None
    assert second.seat_pid == 4242
    # No second event -- the row already named this exact pid.
    assert association_event_count(database) == 1


def test_associate_seat_pid_a_different_pid_is_refused_with_no_write(
    database: Database, events: EventStore
) -> None:
    record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        settings_sha256=None,
        env={},
        seat_pid=1111,
    )
    insert_binding(database, binding_id="binding-different-pid")

    result = associate_seat_pid(
        database,
        events=events,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        seat_pid=4242,
        evidence="rotation:live_claude_root",
        binding_id="binding-different-pid",
    )

    assert result is None
    readback = newest_launch(database, cell_id=CELL, session_id=SESSION, generation=1)
    assert readback is not None
    # The row's own already-recorded pid is untouched.
    assert readback.seat_pid == 1111
    assert association_event_count(database) == 0


def test_associate_seat_pid_with_no_row_returns_none(
    database: Database, events: EventStore
) -> None:
    insert_binding(database, binding_id="binding-no-launch-row")

    result = associate_seat_pid(
        database,
        events=events,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        seat_pid=4242,
        evidence="rotation:live_claude_root",
        binding_id="binding-no-launch-row",
    )

    assert result is None
    assert association_event_count(database) == 0


def test_associate_seat_pid_rejects_a_non_positive_pid(
    database: Database, events: EventStore
) -> None:
    record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        settings_sha256=None,
        env={},
    )
    insert_binding(database, binding_id="binding-non-positive-pid")

    with pytest.raises(ValueError):
        associate_seat_pid(
            database,
            events=events,
            cell_id=CELL,
            session_id=SESSION,
            generation=1,
            seat_pid=0,
            evidence="rotation:live_claude_root",
            binding_id="binding-non-positive-pid",
        )

    assert association_event_count(database) == 0
    readback = newest_launch(database, cell_id=CELL, session_id=SESSION, generation=1)
    assert readback is not None
    assert readback.seat_pid is None


# -- associate_seat_pid binding-guard refusals (reviewer correction ------
# -- 60fa01a0) -- every one of these proves the ENTIRE managed_launches
# -- table and the events table are left byte-for-byte unchanged, not
# -- merely that the one row/field a naive check might inspect is
# -- unchanged.


@pytest.mark.parametrize("state", ["closed", "stale"])
def test_associate_seat_pid_refuses_a_binding_that_is_not_active(
    database: Database, events: EventStore, state: str
) -> None:
    record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        settings_sha256=None,
        env={},
    )
    binding_id = f"binding-{state}"
    insert_binding(database, binding_id=binding_id, state=state)
    rows_before = managed_launch_rows(database)
    events_before = total_event_count(database)

    result = associate_seat_pid(
        database,
        events=events,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        seat_pid=4242,
        evidence="rotation:live_claude_root",
        binding_id=binding_id,
    )

    assert result is None
    assert managed_launch_rows(database) == rows_before
    assert total_event_count(database) == events_before


def test_associate_seat_pid_refuses_an_active_binding_for_a_different_session(
    database: Database, events: EventStore
) -> None:
    record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        settings_sha256=None,
        env={},
    )
    insert_binding(
        database,
        binding_id="binding-other-session",
        session_id="session-other",
    )
    rows_before = managed_launch_rows(database)
    events_before = total_event_count(database)

    result = associate_seat_pid(
        database,
        events=events,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        seat_pid=4242,
        evidence="rotation:live_claude_root",
        binding_id="binding-other-session",
    )

    assert result is None
    assert managed_launch_rows(database) == rows_before
    assert total_event_count(database) == events_before


def test_associate_seat_pid_refuses_an_active_binding_for_a_different_cell(
    database: Database, events: EventStore
) -> None:
    record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        settings_sha256=None,
        env={},
    )
    insert_binding(
        database,
        binding_id="binding-other-cell",
        cell_id="cell-other",
    )
    rows_before = managed_launch_rows(database)
    events_before = total_event_count(database)

    result = associate_seat_pid(
        database,
        events=events,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        seat_pid=4242,
        evidence="rotation:live_claude_root",
        binding_id="binding-other-cell",
    )

    assert result is None
    assert managed_launch_rows(database) == rows_before
    assert total_event_count(database) == events_before


def test_associate_seat_pid_refuses_an_active_binding_for_a_different_generation(
    database: Database, events: EventStore
) -> None:
    record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        settings_sha256=None,
        env={},
    )
    insert_binding(
        database,
        binding_id="binding-other-generation",
        generation=2,
    )
    rows_before = managed_launch_rows(database)
    events_before = total_event_count(database)

    result = associate_seat_pid(
        database,
        events=events,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        seat_pid=4242,
        evidence="rotation:live_claude_root",
        binding_id="binding-other-generation",
    )

    assert result is None
    assert managed_launch_rows(database) == rows_before
    assert total_event_count(database) == events_before


def test_associate_seat_pid_refuses_an_active_orchestrator_role_binding(
    database: Database, events: EventStore
) -> None:
    """The CHECK grammar (migration 0025) only forces project_key/
    cell_id/session_id/profile_alias non-null when role='lead' -- it
    never forbids an 'orchestrator' row from also carrying them, and
    the single-active-orchestrator partial unique index (on ``role``
    alone) permits exactly one such active row. So this binding can
    match every other dimension exactly and isolate role as the sole
    reason ``active_lead_binding_matches_in`` refuses it.
    """

    record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        settings_sha256=None,
        env={},
    )
    insert_binding(
        database,
        binding_id="binding-orchestrator",
        role="orchestrator",
    )
    rows_before = managed_launch_rows(database)
    events_before = total_event_count(database)

    result = associate_seat_pid(
        database,
        events=events,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        seat_pid=4242,
        evidence="rotation:live_claude_root",
        binding_id="binding-orchestrator",
    )

    assert result is None
    assert managed_launch_rows(database) == rows_before
    assert total_event_count(database) == events_before


def test_associate_seat_pid_refuses_a_binding_id_that_does_not_exist(
    database: Database, events: EventStore
) -> None:
    record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        settings_sha256=None,
        env={},
    )
    rows_before = managed_launch_rows(database)
    events_before = total_event_count(database)

    result = associate_seat_pid(
        database,
        events=events,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        seat_pid=4242,
        evidence="rotation:live_claude_root",
        binding_id="binding-does-not-exist",
    )

    assert result is None
    assert managed_launch_rows(database) == rows_before
    assert total_event_count(database) == events_before


def test_associate_seat_pid_empty_binding_id_raises_before_any_write(
    database: Database, events: EventStore
) -> None:
    record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        settings_sha256=None,
        env={},
    )
    rows_before = managed_launch_rows(database)
    events_before = total_event_count(database)

    with pytest.raises(ValueError):
        associate_seat_pid(
            database,
            events=events,
            cell_id=CELL,
            session_id=SESSION,
            generation=1,
            seat_pid=4242,
            evidence="rotation:live_claude_root",
            binding_id="",
        )

    assert managed_launch_rows(database) == rows_before
    assert total_event_count(database) == events_before


# -- associate_seat_pid positive path with a matching active binding -----


def test_associate_seat_pid_writes_when_the_binding_is_active_and_matching(
    database: Database, events: EventStore
) -> None:
    record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        settings_sha256=None,
        env={},
        ids=lambda: "launch-matching-binding",
    )
    insert_binding(database, binding_id="binding-matching")

    first = associate_seat_pid(
        database,
        events=events,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        seat_pid=4242,
        evidence="rotation:live_claude_root",
        binding_id="binding-matching",
    )

    assert first is not None
    assert first.launch_id == "launch-matching-binding"
    assert first.seat_pid == 4242
    assert association_event_count(database) == 1
    payload = json.loads(
        str(
            database.scalar(
                "SELECT payload_json FROM events "
                "WHERE event_type = 'managed_launch.seat_pid_associated'"
            )
        )
    )
    assert payload["cell_id"] == CELL
    assert payload["session_id"] == SESSION
    assert payload["generation"] == 1
    assert payload["seat_pid"] == 4242
    assert payload["evidence"] == "rotation:live_claude_root"

    rows_after_first = managed_launch_rows(database)
    events_after_first = total_event_count(database)

    second = associate_seat_pid(
        database,
        events=events,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        seat_pid=4242,
        evidence="rotation:live_claude_root",
        binding_id="binding-matching",
    )

    assert second is not None
    assert second.seat_pid == 4242
    # No second write and no second event -- the row already named this
    # exact pid.
    assert managed_launch_rows(database) == rows_after_first
    assert total_event_count(database) == events_after_first
    assert association_event_count(database) == 1


# -- active_lead_binding_matches_in (unit) --------------------------------


def test_active_lead_binding_matches_in_true_for_the_active_matching_row(
    database: Database,
) -> None:
    insert_binding(database, binding_id="binding-match", generation=1)

    with database.transaction() as connection:
        assert (
            active_lead_binding_matches_in(
                connection,
                binding_id="binding-match",
                cell_id=CELL,
                session_id=SESSION,
                generation=1,
            )
            is True
        )


def test_active_lead_binding_matches_in_false_for_each_mismatch_dimension(
    database: Database,
) -> None:
    insert_binding(database, binding_id="binding-active", generation=1, state="active")
    insert_binding(database, binding_id="binding-closed", generation=1, state="closed")
    insert_binding(
        database,
        binding_id="binding-orchestrator-role",
        role="orchestrator",
        generation=1,
    )

    with database.transaction() as connection:
        # Wrong cell_id.
        assert (
            active_lead_binding_matches_in(
                connection,
                binding_id="binding-active",
                cell_id="cell-other",
                session_id=SESSION,
                generation=1,
            )
            is False
        )
        # Wrong session_id.
        assert (
            active_lead_binding_matches_in(
                connection,
                binding_id="binding-active",
                cell_id=CELL,
                session_id="session-other",
                generation=1,
            )
            is False
        )
        # Wrong generation.
        assert (
            active_lead_binding_matches_in(
                connection,
                binding_id="binding-active",
                cell_id=CELL,
                session_id=SESSION,
                generation=2,
            )
            is False
        )
        # Wrong state (closed, not active).
        assert (
            active_lead_binding_matches_in(
                connection,
                binding_id="binding-closed",
                cell_id=CELL,
                session_id=SESSION,
                generation=1,
            )
            is False
        )
        # Wrong role (orchestrator, not lead).
        assert (
            active_lead_binding_matches_in(
                connection,
                binding_id="binding-orchestrator-role",
                cell_id=CELL,
                session_id=SESSION,
                generation=1,
            )
            is False
        )
        # binding_id that does not exist at all.
        assert (
            active_lead_binding_matches_in(
                connection,
                binding_id="binding-does-not-exist",
                cell_id=CELL,
                session_id=SESSION,
                generation=1,
            )
            is False
        )
        # The row is still the active matching row when queried correctly.
        assert (
            active_lead_binding_matches_in(
                connection,
                binding_id="binding-active",
                cell_id=CELL,
                session_id=SESSION,
                generation=1,
            )
            is True
        )


# -- lead_seat_row / active_lead_binding_matches_in: failed-launch reseat --
# (INFRA-302 reopened, operator correction 2026-09-13) ---------------------


def test_lead_seat_row_resolves_a_staged_failed_launch_reseat(
    database: Database,
) -> None:
    """A residual lead row is a staged replacement seat when a
    ``failed_launch_reseats`` row in state 'staged' names its exact
    cell/session/profile -- with NO handoff and NO permit present at
    all."""

    insert_binding(
        database,
        binding_id="binding-reseat",
        session_id=SESSION_2,
        profile_alias="max-b",
        state="residual",
        generation=2,
    )
    insert_failed_launch_reseat(database, reseat_id="reseat-1")

    with database.transaction() as connection:
        row = lead_seat_row(connection, CELL, SESSION_2)

    assert row is not None
    assert str(row["binding_id"]) == "binding-reseat"


@pytest.mark.parametrize("state", ["transferred", "completed", "abandoned"])
def test_lead_seat_row_ignores_a_reseat_not_in_staged_state(
    database: Database, state: str
) -> None:
    insert_binding(
        database,
        binding_id="binding-reseat",
        session_id=SESSION_2,
        profile_alias="max-b",
        state="residual",
        generation=2,
    )
    insert_failed_launch_reseat(database, reseat_id="reseat-1", state=state)

    with database.transaction() as connection:
        assert lead_seat_row(connection, CELL, SESSION_2) is None


def test_lead_seat_row_ignores_a_staged_reseat_naming_a_different_session(
    database: Database,
) -> None:
    insert_binding(
        database,
        binding_id="binding-reseat",
        session_id=SESSION_2,
        profile_alias="max-b",
        state="residual",
        generation=2,
    )
    insert_failed_launch_reseat(
        database,
        reseat_id="reseat-1",
        replacement_session_id="session-other",
    )

    with database.transaction() as connection:
        assert lead_seat_row(connection, CELL, SESSION_2) is None


def test_lead_seat_row_ignores_a_staged_reseat_naming_a_different_profile(
    database: Database,
) -> None:
    insert_binding(
        database,
        binding_id="binding-reseat",
        session_id=SESSION_2,
        profile_alias="max-b",
        state="residual",
        generation=2,
    )
    insert_failed_launch_reseat(
        database,
        reseat_id="reseat-1",
        replacement_profile_alias="max-other",
    )

    with database.transaction() as connection:
        assert lead_seat_row(connection, CELL, SESSION_2) is None


def test_lead_seat_row_ignores_a_staged_reseat_naming_a_different_cell(
    database: Database,
) -> None:
    insert_binding(
        database,
        binding_id="binding-reseat",
        session_id=SESSION_2,
        profile_alias="max-b",
        state="residual",
        generation=2,
    )
    insert_failed_launch_reseat(
        database,
        reseat_id="reseat-1",
        cell_id="cell-other",
    )

    with database.transaction() as connection:
        assert lead_seat_row(connection, CELL, SESSION_2) is None


def test_active_lead_binding_matches_in_true_for_a_reseat_staged_binding(
    database: Database,
) -> None:
    insert_binding(
        database,
        binding_id="binding-reseat",
        session_id=SESSION_2,
        profile_alias="max-b",
        state="residual",
        generation=2,
    )
    insert_failed_launch_reseat(database, reseat_id="reseat-1")

    with database.transaction() as connection:
        assert (
            active_lead_binding_matches_in(
                connection,
                binding_id="binding-reseat",
                cell_id=CELL,
                session_id=SESSION_2,
                generation=2,
            )
            is True
        )
        # Wrong generation.
        assert (
            active_lead_binding_matches_in(
                connection,
                binding_id="binding-reseat",
                cell_id=CELL,
                session_id=SESSION_2,
                generation=1,
            )
            is False
        )
        # Wrong binding id.
        assert (
            active_lead_binding_matches_in(
                connection,
                binding_id="binding-does-not-exist",
                cell_id=CELL,
                session_id=SESSION_2,
                generation=2,
            )
            is False
        )


def test_record_managed_launch_persists_the_launch_owned_workspace_identity(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-319 (Sol correction C09): a managed launch owns the canonical
    cwd it launched into and, when the launch causally established one,
    the exact process incarnation -- the only durable evidence a later
    historical workspace reconciliation may use."""

    workspace = tmp_path / "workspace"
    workspace.mkdir()

    record = record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=7,
        settings_sha256=None,
        env={"CMUX_CLAUDE_HOOKS_DISABLED": "1"},
        command=f"claude --resume {SESSION}",
        launch_cwd=str(workspace),
        launch_pid=4242,
        launch_create_time=1700.5,
    )

    assert record.launch_cwd == str(workspace)
    assert record.launch_pid == 4242
    assert record.launch_create_time == 1700.5
    readback = newest_launch(
        database, cell_id=CELL, session_id=SESSION, generation=7
    )
    assert readback == record


def test_record_managed_launch_leaves_the_workspace_identity_null_by_default(
    database: Database,
) -> None:
    """A launch that established no workspace/process identity records
    honest NULLs -- never a manufactured placeholder a reconciliation
    could mistake for causal evidence."""

    record = record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=8,
        settings_sha256=None,
        env={"CMUX_CLAUDE_HOOKS_DISABLED": "1"},
    )

    assert (record.launch_cwd, record.launch_pid, record.launch_create_time) == (
        None,
        None,
        None,
    )
    row = database.execute(
        "SELECT launch_cwd, launch_pid, launch_create_time FROM managed_launches "
        "WHERE launch_id = ?",
        (record.launch_id,),
    ).fetchone()
    assert tuple(row) == (None, None, None)


def test_record_managed_launch_stores_only_the_boundary_frozen_workspace(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-319 (Sol correction C09 round 3): the launch-owned workspace
    is resolved and frozen BY THE LAUNCH BOUNDARY, before the launch;
    the recorder stores that canonical path exactly and never resolves
    anything itself. A path that is not already its own real path (a
    symlinked launch location) is refused outright rather than
    canonicalized at record time -- resolving late is what let a
    retargeted symlink record a workspace the process never ran in."""

    real = tmp_path / "workspace-real"
    other = tmp_path / "workspace-other"
    real.mkdir()
    other.mkdir()
    link = tmp_path / "workspace-link"
    link.symlink_to(real, target_is_directory=True)
    frozen = os.path.realpath(real)

    with pytest.raises(ValueError, match="frozen at the launch boundary"):
        record_managed_launch(
            database,
            cell_id=CELL,
            session_id=SESSION,
            generation=9,
            settings_sha256=None,
            env={"CMUX_CLAUDE_HOOKS_DISABLED": "1"},
            launch_cwd=str(link),
        )
    assert database.scalar("SELECT count(*) FROM managed_launches") == 0

    record = record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=9,
        settings_sha256=None,
        env={"CMUX_CLAUDE_HOOKS_DISABLED": "1"},
        launch_cwd=frozen,
    )
    link.unlink()
    link.symlink_to(other, target_is_directory=True)

    assert record.launch_cwd == frozen
    readback = newest_launch(
        database, cell_id=CELL, session_id=SESSION, generation=9
    )
    assert readback is not None
    assert readback.launch_cwd == frozen
    assert os.path.realpath(link) == os.path.realpath(other)


def test_associate_seat_pid_records_the_causal_process_incarnation(
    database: Database, events: EventStore
) -> None:
    """C09 round 2: the association IS where an asynchronous managed
    launch's incarnation becomes causally established -- it records the
    proven root's OS creation time alongside its pid, because only the
    pair identifies a process."""

    record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        settings_sha256=None,
        env={},
        ids=lambda: "launch-incarnation",
    )
    insert_binding(database, binding_id="binding-incarnation")

    associated = associate_seat_pid(
        database,
        events=events,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        seat_pid=4242,
        evidence="rotation:live_claude_root",
        binding_id="binding-incarnation",
        create_time=1700.5,
    )

    assert associated is not None
    assert (associated.launch_pid, associated.launch_create_time) == (4242, 1700.5)


def test_associate_seat_pid_leaves_an_unreadable_incarnation_unproven(
    database: Database, events: EventStore
) -> None:
    """A caller that could not read the root's creation time records
    NEITHER half: an unproven incarnation stays honestly unproven rather
    than becoming a pid a reconciliation could mistake for identity."""

    record_managed_launch(
        database,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        settings_sha256=None,
        env={},
        ids=lambda: "launch-unproven",
    )
    insert_binding(database, binding_id="binding-unproven")

    associated = associate_seat_pid(
        database,
        events=events,
        cell_id=CELL,
        session_id=SESSION,
        generation=1,
        seat_pid=4242,
        evidence="rotation:live_claude_root",
        binding_id="binding-unproven",
    )

    assert associated is not None
    assert associated.seat_pid == 4242
    assert (associated.launch_pid, associated.launch_create_time) == (None, None)
