"""The harness seat session -> runtime-native session map (Codex seats).

See ``docs/superpowers/specs/2026-09-29-codex-lead-seats-design.md``,
slice 2, and migration ``0141``. A Codex seat's ``SessionStart`` hook
reports the session id Codex minted; :func:`record_session_start` stores
it against the harness seat UUID the pane exported as
``HARNESS_SEAT_SESSION``, and :func:`native_session_for` hands it to the
resume command.
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime
from typing import Literal

from hermes_orchestrator.events import EventInput, EventStore

RecordOutcome = Literal["recorded", "unchanged", "replaced", "resume_mismatch"]

#: Journaled when a resume reports a native id other than the recorded
#: one: the seat is not running the session the harness thinks it is.
RESUME_MISMATCH_EVENT = "seat_native_session.resume_mismatch"
REPLACED_EVENT = "seat_native_session.replaced"


def _canonical(value: str) -> str:
    return str(uuid.UUID(str(value)))


def record_session_start(
    connection: sqlite3.Connection,
    events: EventStore,
    *,
    seat_session: str,
    runtime: str,
    native_session: str,
    source: str | None,
    transcript_path: str | None,
    now: datetime,
) -> RecordOutcome:
    """Record one ``SessionStart`` report, inside the caller's transaction.

    - no row: recorded;
    - same native id: unchanged (the path is refreshed);
    - different native id on a fresh ``startup``: replaced and journaled
      -- a deliberate fresh relaunch of the seat;
    - different native id on anything else (``resume``): journaled as a
      mismatch and NOT written, so the recorded session stays the one
      the harness resumes.
    """

    seat = _canonical(seat_session)
    native = _canonical(native_session)
    stamp = now.isoformat()
    row = connection.execute(
        "SELECT native_session FROM seat_native_sessions WHERE seat_session = ?",
        (seat,),
    ).fetchone()
    if row is None:
        connection.execute(
            "INSERT INTO seat_native_sessions(seat_session, runtime, "
            "native_session, transcript_path, recorded_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (seat, runtime, native, transcript_path, stamp, stamp),
        )
        return "recorded"
    recorded = str(row[0])
    if recorded == native:
        connection.execute(
            "UPDATE seat_native_sessions SET transcript_path = ?, updated_at = ? "
            "WHERE seat_session = ?",
            (transcript_path, stamp, seat),
        )
        return "unchanged"
    payload = {
        "seat_session": seat,
        "runtime": runtime,
        "recorded_native_session": recorded,
        "reported_native_session": native,
        "source": source,
    }
    if source != "startup":
        events.append(
            connection,
            EventInput(RESUME_MISMATCH_EVENT, "seat_session", seat, payload),
        )
        return "resume_mismatch"
    connection.execute(
        "UPDATE seat_native_sessions SET runtime = ?, native_session = ?, "
        "transcript_path = ?, updated_at = ? WHERE seat_session = ?",
        (runtime, native, transcript_path, stamp, seat),
    )
    events.append(connection, EventInput(REPLACED_EVENT, "seat_session", seat, payload))
    return "replaced"


def native_session_for(connection: sqlite3.Connection, seat_session: str) -> str | None:
    """The native session id recorded for ``seat_session``, if any."""

    row = connection.execute(
        "SELECT native_session FROM seat_native_sessions WHERE seat_session = ?",
        (_canonical(seat_session),),
    ).fetchone()
    return None if row is None else str(row[0])


def forget(connection: sqlite3.Connection, seat_session: str) -> None:
    """Drop a retired seat's row."""

    connection.execute(
        "DELETE FROM seat_native_sessions WHERE seat_session = ?",
        (_canonical(seat_session),),
    )


def codex_launch_argv(
    connection: sqlite3.Connection, executable: str, seat_session: str
) -> list[str]:
    """The pane argv for a Codex seat: ``resume <native id>`` when this
    seat's SessionStart hook recorded one, else a fresh start -- the
    Codex counterpart of choosing ``--resume`` over ``--session-id``
    when a Claude seat's transcript exists."""

    from hermes_orchestrator.codex_seat import seat_command

    return seat_command(
        executable,
        seat_session,
        native_session=native_session_for(connection, seat_session),
    )
