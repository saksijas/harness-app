"""Codex seats slice 2: harness seat session -> native session id."""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.codex_seat import SEAT_SESSION_ENV
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.seat_native_sessions import (
    REPLACED_EVENT,
    RESUME_MISMATCH_EVENT,
    forget,
    native_session_for,
    record_session_start,
)
from tests.test_cli import invoke

SEAT = "11111111-2222-3333-4444-555555555555"
FIRST = "01a0ee35-6849-7351-912d-2b945ff3e760"
SECOND = "01a0ee38-1b13-7db3-b343-2050f0e4756e"
NOW = datetime(2026, 9, 29, tzinfo=UTC)


@pytest.fixture
def database(tmp_path: Path) -> Database:
    db = Database.open(tmp_path / "state.db")
    yield db
    db.close()


def _record(database: Database, native: str, source: str | None) -> str:
    with database.transaction() as connection:
        return record_session_start(
            connection,
            EventStore(database),
            seat_session=SEAT.upper(),
            runtime="codex",
            native_session=native,
            source=source,
            transcript_path=f"/rollouts/{native}.jsonl",
            now=NOW,
        )


def _events(database: Database) -> list[str]:
    with database.transaction() as connection:
        return [
            str(row[0])
            for row in connection.execute(
                "SELECT event_type FROM events WHERE aggregate_id = ?", (SEAT,)
            )
        ]


def _native(database: Database) -> str | None:
    with database.transaction() as connection:
        return native_session_for(connection, SEAT)


def test_first_start_records_and_resume_of_it_is_unchanged(
    database: Database,
) -> None:
    assert _native(database) is None
    assert _record(database, FIRST, "startup") == "recorded"
    assert _record(database, FIRST, "resume") == "unchanged"
    assert _native(database) == FIRST
    assert _events(database) == []


def test_resume_as_another_session_is_journaled_never_written(
    database: Database,
) -> None:
    _record(database, FIRST, "startup")

    assert _record(database, SECOND, "resume") == "resume_mismatch"

    assert _native(database) == FIRST
    assert _events(database) == [RESUME_MISMATCH_EVENT]


def test_fresh_startup_replaces_and_is_journaled(database: Database) -> None:
    _record(database, FIRST, "startup")

    assert _record(database, SECOND, "startup") == "replaced"

    assert _native(database) == SECOND
    assert _events(database) == [REPLACED_EVENT]


def test_forget_drops_the_row(database: Database) -> None:
    _record(database, FIRST, "startup")
    with database.transaction() as connection:
        forget(connection, SEAT)
    assert _native(database) is None


def _hook(
    state_dir: Path, monkeypatch: pytest.MonkeyPatch, payload: object
) -> tuple[int, str, str]:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    result = invoke(["--state-dir", str(state_dir), "hook", "seat-session-start"])
    return result.exit_code, result.stdout, result.stderr


def test_hook_records_from_the_sessionstart_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setenv(SEAT_SESSION_ENV, SEAT)

    code, stdout, _ = _hook(
        state_dir,
        monkeypatch,
        {
            "hook_event_name": "SessionStart",
            "session_id": FIRST,
            "source": "startup",
            "transcript_path": "/rollouts/x.jsonl",
        },
    )

    assert (code, stdout) == (0, "")
    database = Database.open(state_dir / "state.db")
    try:
        assert _native(database) == FIRST
    finally:
        database.close()


def test_hook_is_silent_outside_a_managed_seat_and_never_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.delenv(SEAT_SESSION_ENV, raising=False)

    assert _hook(state_dir, monkeypatch, {"session_id": FIRST}) == (0, "", "")
    assert not (state_dir / "state.db").exists()

    monkeypatch.setenv(SEAT_SESSION_ENV, SEAT)
    code, stdout, stderr = _hook(state_dir, monkeypatch, {"source": "startup"})
    assert (code, stdout) == (0, "")
    assert "not recorded" in stderr


def test_launch_argv_resumes_only_a_recorded_session(database: Database) -> None:
    from hermes_orchestrator.codex_seat import parse_seat_command
    from hermes_orchestrator.seat_native_sessions import codex_launch_argv

    with database.transaction() as connection:
        fresh = codex_launch_argv(connection, "/bin/codex", SEAT)
    _record(database, FIRST, "startup")
    with database.transaction() as connection:
        resumed = codex_launch_argv(connection, "/bin/codex", SEAT)

    assert parse_seat_command(fresh).native_session is None  # type: ignore[union-attr]
    assert parse_seat_command(resumed).native_session == FIRST  # type: ignore[union-attr]
