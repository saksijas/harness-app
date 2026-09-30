"""INFRA-330 correction (Sol packets 1 and 3): authority-of-evidence and
authority-of-operation tests for ``hermes_orchestrator.system_winddown``.

Kept separate from ``test_system_winddown.py`` (which already covers the
base wind-down/resume state machine) so these two correction slices --
the exact checkpoint-safety predicate for the ``worktree`` remaining-work
item, and the durable claim/version fence around :func:`force_stop` --
stay easy to find and review on their own.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.system_winddown import (
    FORCE_STOP_EVENT,
    FORCE_STOP_SUPERSEDED_EVENT,
    advance_wind_down,
    complete_resume,
    current_system_state,
    force_stop,
    request_resume,
    request_wind_down,
)

ACTOR = "operator"
REASON = "scheduled maintenance"
STAMP = "2026-09-14T00:00:00+00:00"


# --- fixtures -----------------------------------------------------------


def _open(tmp_path: Path) -> tuple[Database, EventStore]:
    database = Database.open(tmp_path / "state.db")
    return database, EventStore(database)


def _event_payloads(events: EventStore, event_type: str) -> list[dict]:
    return [
        record.payload
        for record in events.list_after(0)
        if record.event_type == event_type
    ]


def _seed_live_seat(
    database: Database,
    *,
    project_key: str = "demo",
    issue_id: str = "ENG-1",
    cell_id: str = "cell-1",
    session_id: str = "session-1",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at, lane_role) "
            "VALUES (?, ?, 'active', 'max-a', ?, ?, ?, 'development')",
            (cell_id, project_key, session_id, STAMP, STAMP),
        )
        connection.execute(
            "INSERT INTO work_claims(claim_id, project_key, issue_id, "
            "cell_id, role, state, opened_at, updated_at) VALUES "
            "(?, ?, ?, ?, 'development', 'active', ?, ?)",
            (f"claim-{cell_id}", project_key, issue_id, cell_id, STAMP, STAMP),
        )


def _seed_worktree_lease(
    database: Database,
    *,
    lease_id: str,
    project_key: str = "demo",
    issue_id: str = "ENG-1",
    state: str = "active",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases(lease_id, project_key, issue_id, "
            "repo_path, path, branch, remote, state, acquired_at, "
            "updated_at) VALUES (?, ?, ?, '/repo', '/work', 'feature/x', "
            "'origin', ?, ?, ?)",
            (lease_id, project_key, issue_id, state, STAMP, STAMP),
        )


def _seed_checkpoint_safety(
    database: Database, *, cell_id: str, session_id: str
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO checkpoint_safety(cell_id, session_id, state, "
            "boundary_kind, evidence_id, recorded_at) VALUES "
            "(?, ?, 'safe', 'checkpoint', 'evidence-1', ?)",
            (cell_id, session_id, STAMP),
        )


def _seed_invalidated_checkpoint_safety(
    database: Database, *, cell_id: str, session_id: str, reason: str
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO checkpoint_safety(cell_id, session_id, state, "
            "boundary_kind, evidence_id, recorded_at, invalidated_at, "
            "invalidation_reason) VALUES (?, ?, 'invalidated', "
            "'checkpoint', 'evidence-1', ?, ?, ?)",
            (cell_id, session_id, STAMP, STAMP, reason),
        )


def _inject_stale_force_stop_claim(
    database: Database, *, operation_id: str, pid: int = 4_000_000
) -> None:
    """Simulate a crashed force-stop operation: a claim durably on the
    row that its caller never came back to clear, recording an owner
    pid. Whether the claim still owns anything is decided ONLY by the
    injected liveness probe (``process_alive``), never by its age."""

    with database.transaction() as connection:
        row = connection.execute(
            "SELECT receipt_json FROM system_operating_state WHERE state_id = 1"
        ).fetchone()
        receipt = json.loads(str(row["receipt_json"]))
        receipt["force_stop_operation"] = {
            "operation_id": operation_id,
            "actor": "crashed-caller",
            "claimed_at": "2020-01-01T00:00:00+00:00",
            "pid": pid,
            "bound_version": 1,
        }
        connection.execute(
            "UPDATE system_operating_state SET receipt_json = ? WHERE state_id = 1",
            (json.dumps(receipt),),
        )


@dataclass(frozen=True, slots=True)
class _FakeLease:
    lease_id: str
    kind: str = "claude_lead"
    state: str = "active"


@dataclass(frozen=True, slots=True)
class _StopResult:
    exited: bool
    outcome: str


class _FakeProcesses:
    """A minimal double for ``system_winddown._Processes`` (mirrors the
    one in ``test_system_winddown.py``): ``request_stop`` mutates the
    live ``active()`` set so a confirmed stop actually leaves it."""

    def __init__(
        self,
        active: tuple[_FakeLease, ...] = (),
        stop_results: dict[str, _StopResult] | None = None,
    ) -> None:
        self._active: dict[str, _FakeLease] = {
            lease.lease_id: lease for lease in active
        }
        self._stop_results = dict(stop_results or {})
        self.stop_calls: list[tuple[str, str]] = []

    def active(self, project_key: str | None = None) -> tuple[_FakeLease, ...]:
        return tuple(self._active.values())

    def expire_dead(self) -> list[str]:
        return []

    def find_orphans(self) -> list[object]:
        return []

    def request_stop(self, lease_id: str, checkpoint_id: str) -> _StopResult:
        self.stop_calls.append((lease_id, checkpoint_id))
        result = self._stop_results[lease_id]
        if result.outcome in ("terminated", "killed"):
            self._active.pop(lease_id, None)
        return result


# --- Packet 1: checkpoint-safety evidence must be current ---------------


def test_invalidated_checkpoint_evidence_blocks_safely_off(tmp_path: Path) -> None:
    """Evidence exists but was invalidated (e.g. new work opened after
    the checkpoint was recorded): the worktree lease still counts as
    remaining and safely-off is never reported."""

    database, events = _open(tmp_path)
    try:
        _seed_live_seat(database, cell_id="cell-1", session_id="session-1")
        _seed_worktree_lease(database, lease_id="wt-1", issue_id="ENG-1")
        _seed_invalidated_checkpoint_safety(
            database,
            cell_id="cell-1",
            session_id="session-1",
            reason="new_lease_opened",
        )
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        state = advance_wind_down(database, events=events)
        assert state.phase == "winding_down"
        assert [(item.kind, item.identity) for item in state.remaining] == [
            ("worktree", "wt-1")
        ]
        assert "invalidated" in state.remaining[0].detail
        assert "new_lease_opened" in state.remaining[0].detail

        # Never reported safely off while the invalidated evidence
        # stands, no matter how many passes run.
        for _ in range(3):
            again = advance_wind_down(database, events=events)
            assert again.phase == "winding_down"
            assert again.settled_at is None
    finally:
        database.close()


def test_checkpoint_evidence_must_match_the_exact_current_session(
    tmp_path: Path,
) -> None:
    """Safe evidence bound to a DIFFERENT (stale) session never retires
    the blocker; fresh safe evidence for the exact current session
    does."""

    database, events = _open(tmp_path)
    try:
        _seed_live_seat(database, cell_id="cell-1", session_id="session-2")
        _seed_worktree_lease(database, lease_id="wt-1", issue_id="ENG-1")
        _seed_checkpoint_safety(database, cell_id="cell-1", session_id="session-1")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        stale = advance_wind_down(database, events=events)
        assert stale.phase == "winding_down"
        assert [(item.kind, item.identity) for item in stale.remaining] == [
            ("worktree", "wt-1")
        ]
        assert "another session" in stale.remaining[0].detail

        # Fresh evidence for the EXACT current session (session-2)
        # retires it.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE checkpoint_safety SET session_id = 'session-2' "
                "WHERE cell_id = 'cell-1'"
            )
        fresh = advance_wind_down(database, events=events)
        assert fresh.phase == "off"
        assert fresh.remaining == ()
    finally:
        database.close()


def test_missing_checkpoint_evidence_still_blocks(tmp_path: Path) -> None:
    """No evidence at all (the pre-correction default case) still
    blocks, with a detail distinguishing it from invalidated/stale."""

    database, events = _open(tmp_path)
    try:
        _seed_live_seat(database, cell_id="cell-1", session_id="session-1")
        _seed_worktree_lease(database, lease_id="wt-1", issue_id="ENG-1")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        state = advance_wind_down(database, events=events)
        assert state.phase == "winding_down"
        assert "no checkpoint safety evidence" in state.remaining[0].detail
    finally:
        database.close()


# --- Packet 3: durable force-stop authority ------------------------------


def test_resume_during_in_flight_force_stop_is_refused(tmp_path: Path) -> None:
    """A resume attempted while a force-stop claim is unexpired is
    refused with a clear error, and the in-flight stop remains
    authoritative -- intent never flips to ``on`` underneath it."""

    class _ResumeRacingProcesses(_FakeProcesses):
        def __init__(self, *, database: Database, events: EventStore, **kwargs):
            super().__init__(**kwargs)
            self._database = database
            self._events = events
            self.resume_error: Exception | None = None
            self._attempted = False

        def request_stop(self, lease_id: str, checkpoint_id: str) -> _StopResult:
            if lease_id == "lease-a" and not self._attempted:
                self._attempted = True
                try:
                    request_resume(
                        self._database,
                        events=self._events,
                        actor="rando",
                        reason="operator wants back on now",
                    )
                except Exception as error:  # captured for asserts below
                    self.resume_error = error
            return super().request_stop(lease_id, checkpoint_id)

    database, events = _open(tmp_path)
    try:
        processes = _ResumeRacingProcesses(
            active=(_FakeLease(lease_id="lease-a"), _FakeLease(lease_id="lease-b")),
            stop_results={
                "lease-a": _StopResult(exited=True, outcome="terminated"),
                "lease-b": _StopResult(exited=True, outcome="terminated"),
            },
            database=database,
            events=events,
        )
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        state = force_stop(
            database,
            events=events,
            processes=processes,
            actor=ACTOR,
            checkpoint_id="ckpt-1",
        )
        assert isinstance(processes.resume_error, ValueError)
        assert "in progress" in str(processes.resume_error)
        assert sorted(processes.stop_calls) == [
            ("lease-a", "ckpt-1"),
            ("lease-b", "ckpt-1"),
        ]
        assert state.phase == "off"
        assert current_system_state(database._connection).intent == "off"
        assert _event_payloads(events, FORCE_STOP_SUPERSEDED_EVENT) == []
    finally:
        database.close()


def test_new_off_on_off_generation_gets_a_new_operation_id_and_version(
    tmp_path: Path,
) -> None:
    """A fresh wind-down/force-stop cycle after a completed resume
    produces a new operation id and strictly higher versions -- an old
    operation's identity can never be mistaken for the new one."""

    database, events = _open(tmp_path)
    try:
        processes = _FakeProcesses(
            active=(_FakeLease(lease_id="lease-a"),),
            stop_results={"lease-a": _StopResult(exited=True, outcome="terminated")},
        )
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        first_state = force_stop(
            database,
            events=events,
            processes=processes,
            actor=ACTOR,
            checkpoint_id="ckpt-1",
        )
        first_events = _event_payloads(events, FORCE_STOP_EVENT)
        assert len(first_events) == 1
        first_operation_id = first_events[0]["operation_id"]
        first_version = first_state.version

        request_resume(database, events=events, actor=ACTOR, reason="reopen")
        complete_resume(database, events=events, processes=processes)
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        advance_wind_down(database, events=events)

        processes2 = _FakeProcesses(
            active=(_FakeLease(lease_id="lease-b"),),
            stop_results={"lease-b": _StopResult(exited=True, outcome="terminated")},
        )
        second_state = force_stop(
            database,
            events=events,
            processes=processes2,
            actor=ACTOR,
            checkpoint_id="ckpt-2",
        )
        second_events = _event_payloads(events, FORCE_STOP_EVENT)
        assert len(second_events) == 2
        second_operation_id = second_events[1]["operation_id"]
        assert second_operation_id != first_operation_id
        assert second_state.version > first_version
    finally:
        database.close()


def test_concurrent_force_stop_callers_are_refused_not_duplicated(
    tmp_path: Path,
) -> None:
    """A second, concurrent force-stop caller (even reentrant, mid-loop
    of the first) is refused outright; each lease is asked to stop
    exactly once."""

    class _ReentrantProcesses(_FakeProcesses):
        def __init__(self, *, database: Database, events: EventStore, **kwargs):
            super().__init__(**kwargs)
            self._database = database
            self._events = events
            self.reentrant_error: Exception | None = None
            self._attempted = False

        def request_stop(self, lease_id: str, checkpoint_id: str) -> _StopResult:
            if not self._attempted:
                self._attempted = True
                try:
                    force_stop(
                        self._database,
                        events=self._events,
                        processes=self,
                        actor="intruder",
                        checkpoint_id="ckpt-intruder",
                    )
                except Exception as error:
                    self.reentrant_error = error
            return super().request_stop(lease_id, checkpoint_id)

    database, events = _open(tmp_path)
    try:
        processes = _ReentrantProcesses(
            active=(_FakeLease(lease_id="lease-a"), _FakeLease(lease_id="lease-b")),
            stop_results={
                "lease-a": _StopResult(exited=True, outcome="terminated"),
                "lease-b": _StopResult(exited=True, outcome="terminated"),
            },
            database=database,
            events=events,
        )
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        force_stop(
            database,
            events=events,
            processes=processes,
            actor=ACTOR,
            checkpoint_id="ckpt-1",
        )
        assert isinstance(processes.reentrant_error, ValueError)
        assert "already in progress" in str(processes.reentrant_error)
        assert sorted(processes.stop_calls) == [
            ("lease-a", "ckpt-1"),
            ("lease-b", "ckpt-1"),
        ]
    finally:
        database.close()


def test_force_stop_detects_a_hijacked_claim_and_stops_without_rewriting(
    tmp_path: Path,
) -> None:
    """If the claim this operation is relying on is no longer its own
    by the time it reaches the next lease (simulating a takeover after
    an unnoticed TTL expiry or a crash+fresh-claim), it stops issuing
    further destructive effects immediately, journals exactly what it
    did and did not stop, and leaves the newer claim's row untouched."""

    class _ClaimHijackProcesses(_FakeProcesses):
        def __init__(self, *, database: Database, **kwargs):
            super().__init__(**kwargs)
            self._database = database

        def request_stop(self, lease_id: str, checkpoint_id: str) -> _StopResult:
            if lease_id == "lease-a":
                with self._database.transaction() as connection:
                    row = connection.execute(
                        "SELECT receipt_json FROM system_operating_state "
                        "WHERE state_id = 1"
                    ).fetchone()
                    receipt = json.loads(str(row["receipt_json"]))
                    receipt["force_stop_operation"] = {
                        "operation_id": "hijacker",
                        "actor": "someone-else",
                        "claimed_at": "2099-01-01T00:00:00+00:00",
                        "bound_version": 999,
                    }
                    connection.execute(
                        "UPDATE system_operating_state SET receipt_json = ? "
                        "WHERE state_id = 1",
                        (json.dumps(receipt),),
                    )
            return super().request_stop(lease_id, checkpoint_id)

    database, events = _open(tmp_path)
    try:
        processes = _ClaimHijackProcesses(
            active=(_FakeLease(lease_id="lease-a"), _FakeLease(lease_id="lease-b")),
            stop_results={
                "lease-a": _StopResult(exited=True, outcome="terminated"),
                "lease-b": _StopResult(exited=True, outcome="terminated"),
            },
            database=database,
        )
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        state = force_stop(
            database,
            events=events,
            processes=processes,
            actor=ACTOR,
            checkpoint_id="ckpt-1",
        )
        assert processes.stop_calls == [("lease-a", "ckpt-1")]
        payloads = _event_payloads(events, FORCE_STOP_SUPERSEDED_EVENT)
        assert len(payloads) == 1
        assert payloads[0]["not_attempted"] == ["lease-b"]
        assert [item["identity"] for item in payloads[0]["stopped"]] == ["lease-a"]
        assert _event_payloads(events, FORCE_STOP_EVENT) == []
        current = current_system_state(database._connection)
        assert current.force_stop_operation is not None
        assert current.force_stop_operation["operation_id"] == "hijacker"
        assert state.force_stop_operation is not None
        assert state.force_stop_operation["operation_id"] == "hijacker"
    finally:
        database.close()


def test_dead_owner_force_stop_claim_is_released_to_a_new_force_stop(
    tmp_path: Path,
) -> None:
    """A claim left behind by a crashed caller -- its recorded pid is
    proven dead by the liveness probe -- no longer fences a new force
    stop. Its age plays no part."""

    database, events = _open(tmp_path)
    try:
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        advance_wind_down(database, events=events)
        _inject_stale_force_stop_claim(database, operation_id="crashed-op")

        processes = _FakeProcesses(
            active=(_FakeLease(lease_id="lease-a"),),
            stop_results={"lease-a": _StopResult(exited=True, outcome="terminated")},
        )
        state = force_stop(
            database,
            events=events,
            processes=processes,
            actor=ACTOR,
            checkpoint_id="ckpt-1",
            process_alive=lambda pid: False,
        )
        assert state.phase == "off"
        outcomes = _event_payloads(events, FORCE_STOP_EVENT)
        assert outcomes[-1]["operation_id"] != "crashed-op"
    finally:
        database.close()


def test_old_claim_with_a_live_owner_still_fences_force_stop_and_resume(
    tmp_path: Path,
) -> None:
    """Elapsed time is never authority: a years-old claim whose owner
    process is still alive keeps refusing both a new force stop (no
    duplicate destructive effect) and a resume."""

    database, events = _open(tmp_path)
    try:
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        advance_wind_down(database, events=events)
        _inject_stale_force_stop_claim(database, operation_id="hung-op")
        processes = _FakeProcesses(
            active=(_FakeLease(lease_id="lease-a"),),
            stop_results={"lease-a": _StopResult(exited=True, outcome="terminated")},
        )
        with pytest.raises(ValueError, match="hung-op"):
            force_stop(
                database,
                events=events,
                processes=processes,
                actor=ACTOR,
                checkpoint_id="ckpt-1",
                process_alive=lambda pid: True,
            )
        assert processes.stop_calls == []
        with pytest.raises(ValueError, match="hung-op"):
            request_resume(
                database,
                events=events,
                actor=ACTOR,
                reason="reopen",
                process_alive=lambda pid: True,
            )
        with database.transaction() as connection:
            assert current_system_state(connection).intent == "off"
    finally:
        database.close()


def test_claim_without_a_recorded_owner_pid_fails_closed(tmp_path: Path) -> None:
    """An owner that cannot be identified cannot be proven dead, so the
    claim is honoured (honest uncertainty) rather than stolen."""

    database, events = _open(tmp_path)
    try:
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        advance_wind_down(database, events=events)
        with database.transaction() as connection:
            row = connection.execute(
                "SELECT receipt_json FROM system_operating_state WHERE state_id = 1"
            ).fetchone()
            receipt = json.loads(str(row["receipt_json"]))
            receipt["force_stop_operation"] = {
                "operation_id": "anonymous-op",
                "actor": "unknown",
                "claimed_at": "2020-01-01T00:00:00+00:00",
                "bound_version": 1,
            }
            connection.execute(
                "UPDATE system_operating_state SET receipt_json = ? WHERE state_id = 1",
                (json.dumps(receipt),),
            )
        with pytest.raises(ValueError, match="anonymous-op"):
            request_resume(
                database,
                events=events,
                actor=ACTOR,
                reason="reopen",
                process_alive=lambda pid: False,
            )
    finally:
        database.close()


def test_dead_owner_force_stop_claim_does_not_block_resume(tmp_path: Path) -> None:
    """The same abandoned claim, owner proven dead, does not block a
    resume either."""

    database, events = _open(tmp_path)
    try:
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        advance_wind_down(database, events=events)
        _inject_stale_force_stop_claim(database, operation_id="crashed-op")

        state = request_resume(
            database,
            events=events,
            actor=ACTOR,
            reason="reopen",
            process_alive=lambda pid: False,
        )
        assert state.intent == "on"
    finally:
        database.close()


def test_version_increments_on_every_write(tmp_path: Path) -> None:
    database, events = _open(tmp_path)
    try:
        assert current_system_state(database._connection).version == 0
        state = request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        assert state.version == 1
        state = advance_wind_down(database, events=events)
        assert state.version == 2
        state = request_resume(database, events=events, actor=ACTOR, reason="reopen")
        assert state.version == 3
        state = complete_resume(database, events=events)
        assert state.version == 4
    finally:
        database.close()
