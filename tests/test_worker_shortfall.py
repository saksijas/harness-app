"""INFRA-606 outcome 3: active workers vs the lead's target, at Stop."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_orchestrator import worker_shortfall
from hermes_orchestrator.db import Database
from tests.test_cli import hook_invoke
from tests.test_project_work_graph import deliver_rework

SESSION = "22222222-3333-4444-8555-666666666666"


def _scene(tmp_path: Path) -> Path:
    """One active development cell for SESSION with one planned,
    dependency-free rework packet the graph selects (the real delivery
    path), and zero active workers."""

    state_dir = tmp_path / "state"
    state_dir.mkdir(exist_ok=True)
    database = Database.open(state_dir / "state.db")
    try:
        now = "2026-09-07T12:00:00+00:00"
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "profile_alias, session_id, lane_role, created_at, updated_at) "
                "VALUES ('cell-1', 'demo', 'active', 'max-a', ?, 'development', "
                "?, ?)",
                (SESSION, now, now),
            )
        deliver_rework(database, tmp_path, issue_id="INFRA-313")
    finally:
        database.close()
    return state_dir


def _events(state_dir: Path) -> list[dict]:
    database = Database.open(state_dir / "state.db")
    try:
        rows = database.execute(
            "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
            (worker_shortfall.EVENT,),
        ).fetchall()
    finally:
        database.close()
    return [json.loads(row["payload_json"]) for row in rows]


def _lead_stop(state_dir: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    result = hook_invoke(
        monkeypatch,
        ["--state-dir", str(state_dir), "intake-poll"],
        {"session_id": SESSION, "hook_event_name": "Stop"},
    )
    assert result.exit_code == 0, result.output
    if not result.stdout.strip():
        return ""
    return str(json.loads(result.stdout).get("reason", ""))


def test_a_shortfall_is_nudged_once_at_the_lead_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = _scene(tmp_path)

    first = _lead_stop(state_dir, monkeypatch)

    assert "HARNESS worker shortfall: 0/6 workers active in demo" in first
    assert "rework:corr-1" in first
    [recorded] = _events(state_dir)
    assert recorded["shortfall"] is True
    assert recorded["waiting"] == ["rework:corr-1"]
    # Still short: the next Stop is silent about it.
    assert "worker shortfall" not in _lead_stop(state_dir, monkeypatch)
    assert len(_events(state_dir)) == 1


def test_a_count_change_while_short_is_silent_and_a_new_episode_nudges(
    tmp_path: Path,
) -> None:
    """Keyed on short / not short: a different active/target count while
    still short says nothing; leaving and re-entering short nudges once."""

    state_dir = _scene(tmp_path)
    database = Database.open(state_dir / "state.db")
    try:
        assert worker_shortfall.check_at_stop(
            database, SESSION, slot_limit=lambda _p: 6
        )
        assert (
            worker_shortfall.check_at_stop(database, SESSION, slot_limit=lambda _p: 4)
            is None
        )
        # The work stops waiting (the packet is rejected): cleared, silent.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE subagent_packets SET state = 'rejected' "
                "WHERE packet_id = 'rework:corr-1'"
            )
        assert (
            worker_shortfall.check_at_stop(database, SESSION, slot_limit=lambda _p: 4)
            is None
        )
        # Work waits again: a new shortfall episode, one nudge.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE subagent_packets SET state = 'planned' "
                "WHERE packet_id = 'rework:corr-1'"
            )
        line = worker_shortfall.check_at_stop(
            database, SESSION, slot_limit=lambda _p: 4
        )
        assert line is not None and "0/4" in line
    finally:
        database.close()
    assert [event["shortfall"] for event in _events(state_dir)] == [
        True,
        False,
        True,
    ]


def test_no_waiting_work_is_no_shortfall(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "profile_alias, session_id, lane_role, created_at, updated_at) "
                "VALUES ('cell-1', 'demo', 'active', 'max-a', ?, 'development', "
                "'2026-09-07T12:00:00+00:00', '2026-09-07T12:00:00+00:00')",
                (SESSION,),
            )
        assert (
            worker_shortfall.check_at_stop(database, SESSION, slot_limit=lambda _p: 6)
            is None
        )
    finally:
        database.close()
    assert _events(state_dir) == []


def test_a_session_without_an_active_cell_is_inert(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        assert (
            worker_shortfall.check_at_stop(database, SESSION, slot_limit=lambda _p: 6)
            is None
        )
    finally:
        database.close()
