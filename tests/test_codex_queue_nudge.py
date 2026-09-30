"""Codex seats: an idle Codex seat is woken through ``codex queue``."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_seat import (
    SEAT_SESSION_ENV,
    CodexQueueNudge,
    build_codex_queue_nudge,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.profiles import ProfileConfig, ProfileRegistry
from hermes_orchestrator.seat_native_sessions import record_session_start

SEAT = "abcdefab-1111-4111-8111-111111111111"
NATIVE = "01a0eec1-faec-76c3-a0ed-297971048259"
PACKET = "0123456789abcdef0123456789abcdef"
NOW = datetime(2026, 9, 29, tzinfo=UTC)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def _seed_cell(database: Database, alias: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at) "
            "VALUES ('cell-1', 'demo', 'active', ?, ?, ?, ?)",
            (alias, SEAT, NOW.isoformat(), NOW.isoformat()),
        )


def _record_native(database: Database) -> None:
    with database.transaction() as connection:
        record_session_start(
            connection,
            EventStore(database),
            seat_session=SEAT,
            runtime="codex",
            native_session=NATIVE,
            source="startup",
            transcript_path=None,
            now=NOW,
        )


class _Process:
    async def wait(self) -> int:
        return 0


def _nudge(database: Database, tmp_path: Path, calls: list[Any]) -> CodexQueueNudge:
    async def runner(*argv: str, **kwargs: Any) -> _Process:
        calls.append((argv, kwargs["env"]))
        return _Process()

    return CodexQueueNudge(
        database=database,
        codex_homes={"codex-a": tmp_path / "codex-a"},
        executable="/opt/codex",
        base_env={"PATH": "/bin", "CLAUDE_CONFIG_DIR": "/c"},
        runner=runner,
    )


def test_a_recorded_codex_seat_is_queued_its_envelope(
    database: Database, tmp_path: Path
) -> None:
    _seed_cell(database, "codex-a")
    _record_native(database)
    calls: list[Any] = []

    asyncio.run(_nudge(database, tmp_path, calls)("HARNESS_PACKET_READY", PACKET, SEAT))

    [(argv, env)] = calls
    assert argv == (
        "/opt/codex",
        "queue",
        "--thread",
        NATIVE,
        "--message",
        f"HARNESS_PACKET_READY {PACKET}",
    )
    assert env["CODEX_HOME"] == str(tmp_path / "codex-a")
    assert env[SEAT_SESSION_ENV] == SEAT
    assert "CLAUDE_CONFIG_DIR" not in env


def test_no_native_session_or_a_claude_account_is_never_nudged(
    database: Database, tmp_path: Path
) -> None:
    calls: list[Any] = []
    _seed_cell(database, "codex-a")
    asyncio.run(_nudge(database, tmp_path, calls)("HARNESS_PACKET_READY", PACKET, SEAT))
    assert calls == []

    with database.transaction() as connection:
        connection.execute("UPDATE project_cells SET profile_alias = 'max-a'")
    _record_native(database)
    asyncio.run(_nudge(database, tmp_path, calls)("HARNESS_PACKET_READY", PACKET, SEAT))
    assert calls == []


def test_factory_is_none_without_codex_slots(tmp_path: Path) -> None:
    registry = ProfileRegistry((ProfileConfig("max-a", tmp_path / "a"),))
    assert build_codex_queue_nudge(registry, database=object(), base_env={}) is None
