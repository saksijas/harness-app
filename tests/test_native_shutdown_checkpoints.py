"""Native Stop receipts settle shutdown without completing or publishing work."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_orchestrator.checkpoints import CheckpointSafetyStore
from hermes_orchestrator.cli import _child_event, _intake_poll_decision
from hermes_orchestrator.events import EventInput
from hermes_orchestrator.system_winddown import (
    advance_wind_down,
    request_wind_down,
    system_status,
)
from tests.test_system_winddown import (
    ACTOR,
    REASON,
    _open,
    _seed_child,
    _seed_live_seat,
    _seed_worktree_lease,
    _snapshot,
)


def record(events, database, kind, session="session-1"):
    with database.transaction() as connection:
        return events.append(
            connection,
            EventInput(
                event_type=kind,
                aggregate_type="lead_session",
                aggregate_id=session,
                payload={},
            ),
        )


def setup(tmp_path):
    database, events = _open(tmp_path)
    _seed_live_seat(database)
    _seed_worktree_lease(database, lease_id="lease-1")
    return database, events


def test_already_idle_native_seat_gets_repeat_safe_checkpoint(tmp_path: Path):
    database, events = setup(tmp_path)
    try:
        record(events, database, "lead_prompt.submitted")
        stop = record(events, database, "lead_turn.stopped")
        before = _snapshot(database, "worktree_leases", "lease_id")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        assert advance_wind_down(database, events=events).phase == "off"
        safety = CheckpointSafetyStore(database, events).current("cell-1", "session-1")
        assert safety is not None
        assert safety.evidence_id == stop.event_id
        advance_wind_down(database, events=events)
        assert (
            database.scalar(
                "SELECT count(*) FROM events WHERE event_type='checkpoint_safety.safe'"
            )
            == 1
        )
        assert _snapshot(database, "worktree_leases", "lease_id") == before
    finally:
        database.close()


@pytest.mark.parametrize(
    "blocker",
    ["no_stop", "human", "signal", "child", "rebound", "invalidated", "older_cell"],
)
def test_native_checkpoint_refuses_unproven_boundaries(tmp_path: Path, blocker: str):
    database, events = setup(tmp_path)
    try:
        if blocker != "no_stop":
            record(events, database, "lead_turn.stopped")
        if blocker in ("human", "signal"):
            record(
                events,
                database,
                "lead_prompt.submitted" if blocker == "human" else "lead_prompt.signal",
            )
        if blocker == "child":
            _seed_child(database, session_id="session-1", child_id="child-1")
        if blocker == "rebound":
            with database.transaction() as connection:
                connection.execute("UPDATE project_cells SET session_id='session-2'")
        if blocker == "older_cell":
            with database.transaction() as connection:
                connection.execute("UPDATE project_cells SET created_at='2999-01-01'")
        if blocker == "invalidated":
            safety = CheckpointSafetyStore(database, events)
            safety.mark_safe(
                "cell-1", "session-1", boundary_kind="checkpoint", evidence_id="old"
            )
            safety.invalidate("cell-1", reason="new_lease_opened")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        assert advance_wind_down(database, events=events).phase != "off"
        assert (
            CheckpointSafetyStore(database, events).current("cell-1", "session-1")
            is None
        )
    finally:
        database.close()


@pytest.mark.parametrize(
    "kind",
    [
        "lead_prompt.submitted",
        "lead_prompt.signal",
        "session.started",
        "session.resumed",
        "context.compacted",
    ],
)
def test_new_prompt_invalidates_native_checkpoint_and_new_stop_repairs_it(
    tmp_path: Path, kind: str
):
    database, events = setup(tmp_path)
    try:
        record(events, database, "lead_turn.stopped")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        assert advance_wind_down(database, events=events).phase == "off"
        record(events, database, kind)
        assert (
            CheckpointSafetyStore(database, events).current("cell-1", "session-1")
            is None
        )
        assert system_status(database).remaining_now
        assert advance_wind_down(database, events=events).phase == "winding_down"
        record(events, database, "lead_turn.stopped")
        assert advance_wind_down(database, events=events).phase == "off"
    finally:
        database.close()


def test_real_native_stop_hook_records_checkpoint_with_daemon_off(tmp_path: Path):
    database, events = setup(tmp_path)
    request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
    database.close()
    _intake_poll_decision(
        SimpleNamespace(session=None, state_dir=tmp_path, repo_root=tmp_path),
        payload=json.dumps(
            {"session_id": "session-1", "hook_event_name": "Stop"}
        ).encode(),
    )
    database, events = _open(tmp_path)
    try:
        assert system_status(database).state.phase == "off"
        assert (
            CheckpointSafetyStore(database, events).current("cell-1", "session-1")
            is not None
        )
    finally:
        database.close()


def test_last_child_stop_completes_native_checkpoint(tmp_path: Path):
    database, events = setup(tmp_path)
    try:
        record(events, database, "lead_turn.stopped")
        _seed_child(database, session_id="session-1", child_id="child-1")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        assert advance_wind_down(database, events=events).phase != "off"
    finally:
        database.close()
    assert (
        _child_event(
            SimpleNamespace(
                session="session-1",
                child="child-1",
                state_dir=tmp_path,
                repo_root=tmp_path,
            ),
            completed=True,
        )
        == 0
    )
    database, events = _open(tmp_path)
    try:
        assert system_status(database).state.phase == "off"
    finally:
        database.close()


def test_same_session_rebound_back_to_persistent_cell_requires_new_stop(tmp_path: Path):
    database, events = setup(tmp_path)
    try:
        record(events, database, "lead_turn.stopped")
        with database.transaction() as connection:
            connection.execute(
                "UPDATE project_cells SET session_id='session-2', updated_at=?",
                (datetime.now(UTC).isoformat(),),
            )
            connection.execute(
                "UPDATE project_cells SET session_id='session-1', updated_at=?",
                (datetime.now(UTC).isoformat(),),
            )
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        assert advance_wind_down(database, events=events).phase == "winding_down"
        assert (
            CheckpointSafetyStore(database, events).current("cell-1", "session-1")
            is None
        )
        record(events, database, "lead_turn.stopped")
        assert advance_wind_down(database, events=events).phase == "off"
    finally:
        database.close()
