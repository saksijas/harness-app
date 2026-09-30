"""INFRA-330 unit tests: durable system wind-down and explicit resume.

Every transition in ``hermes_orchestrator.system_winddown`` is exercised
against a real :class:`~hermes_orchestrator.db.Database` (never mocked
out) so the single ``system_operating_state`` row, its CAS semantics,
and the journaled ``system.*`` events are proven against the actual
schema (migration 0100), not a stand-in.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.system_winddown import (
    BLOCKED_EVENT,
    FORCE_STOP_EVENT,
    RESUME_REQUESTED_EVENT,
    RESUMED_EVENT,
    SAFELY_OFF_EVENT,
    WIND_DOWN_REQUESTED_EVENT,
    WINDING_DOWN_EVENT,
    advance_wind_down,
    complete_resume,
    current_system_state,
    force_stop,
    request_resume,
    request_wind_down,
    system_status,
)

ACTOR = "operator"
REASON = "scheduled maintenance"
STAMP = "2026-09-14T00:00:00+00:00"


# --- fixtures -----------------------------------------------------------


def _open(tmp_path: Path) -> tuple[Database, EventStore]:
    database = Database.open(tmp_path / "state.db")
    return database, EventStore(database)


def _reopen(tmp_path: Path) -> tuple[Database, EventStore]:
    database = Database.open(tmp_path / "state.db")
    return database, EventStore(database)


def _event_count(database: Database, event_type: str) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?", (event_type,)
        )
    )


def _snapshot(
    database: Database, table: str, order_by: str
) -> list[tuple[object, ...]]:
    return [
        tuple(row)
        for row in database.execute(
            f"SELECT * FROM {table} ORDER BY {order_by}"
        ).fetchall()
    ]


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
    """A minimal double for ``system_winddown._Processes``.

    ``request_stop`` mutates the live ``active()`` set so a caller that
    (like :func:`~hermes_orchestrator.system_winddown.force_stop`) reads
    ``active()`` again afterward sees a confirmed stop actually leave the
    set, while an unconfirmed kill stays in it -- matching a real
    process registry's own honesty.
    """

    def __init__(
        self,
        active: tuple[_FakeLease, ...] = (),
        orphans: list[object] | None = None,
        expired: list[str] | None = None,
        stop_results: dict[str, _StopResult] | None = None,
    ) -> None:
        self._active: dict[str, _FakeLease] = {
            lease.lease_id: lease for lease in active
        }
        self._orphans = list(orphans or [])
        self._expired = list(expired or [])
        self._stop_results = dict(stop_results or {})
        self.stop_calls: list[tuple[str, str]] = []

    def active(self, project_key: str | None = None) -> tuple[_FakeLease, ...]:
        return tuple(self._active.values())

    def expire_dead(self) -> list[str]:
        return self._expired

    def find_orphans(self) -> list[object]:
        return self._orphans

    def request_stop(self, lease_id: str, checkpoint_id: str) -> _StopResult:
        self.stop_calls.append((lease_id, checkpoint_id))
        result = self._stop_results[lease_id]
        if result.outcome in ("terminated", "killed"):
            self._active.pop(lease_id, None)
        return result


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


def _seed_child(
    database: Database,
    *,
    session_id: str,
    child_id: str = "child-1",
    state: str = "started",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, state, "
            "started_at) VALUES (?, ?, ?, ?)",
            (session_id, child_id, state, STAMP),
        )


def _seed_process_lease(
    database: Database,
    *,
    lease_id: str,
    project_key: str = "demo",
    state: str = "active",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO process_leases(lease_id, worker_id, project_key, "
            "kind, pid, pgid, executable, cwd, create_time, state, "
            "acquired_at, updated_at) VALUES (?, NULL, ?, 'claude_lead', "
            "111, 111, 'claude', '/work', 1.0, ?, ?, ?)",
            (lease_id, project_key, state, STAMP, STAMP),
        )


def _seed_review(
    database: Database,
    *,
    review_id: str = "review-1",
    project_key: str = "demo",
    issue_id: str = "ENG-1",
    state: str = "submitted",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews(review_id, project_key, issue_id, "
            "event_id, repository, branch, pr_number, reviewed_sha, "
            "state, created_at, updated_at) VALUES (?, ?, ?, 'evt-1', "
            "'org/repo', 'feature/x', 1, 'sha1', ?, ?, ?)",
            (review_id, project_key, issue_id, state, STAMP, STAMP),
        )


def _seed_correction(
    database: Database,
    *,
    correction_id: str = "correction-1",
    project_key: str = "demo",
    issue_id: str = "ENG-1",
    state: str = "pending",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_corrections(correction_id, project_key, "
            "issue_id, source, repository, branch, pr_number, "
            "reviewed_sha, packets_json, state, created_at) VALUES "
            "(?, ?, ?, 'reviewer', 'org/repo', 'feature/x', 1, 'sha1', "
            "'[]', ?, ?)",
            (correction_id, project_key, issue_id, state, STAMP),
        )


def _seed_settlement(
    database: Database,
    *,
    settlement_id: str = "settlement-1",
    project_key: str = "demo",
    issue_id: str = "ENG-1",
    state: str = "merging",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO merge_settlements(settlement_id, project_key, "
            "issue_id, event_id, repository, branch, pr_number, "
            "base_sha, candidate_sha, thread_id, thread_generation, "
            "manifest_version, path, state, created_at, updated_at) "
            "VALUES (?, ?, ?, 'evt-1', 'org/repo', 'feature/x', 1, "
            "'base1', 'cand1', 'thread-1', 1, 1, 'guarded', ?, ?, ?)",
            (settlement_id, project_key, issue_id, state, STAMP, STAMP),
        )


def _seed_external_effect(
    database: Database,
    *,
    effect_id: str = "effect-1",
    adapter: str = "linear",
    operation: str = "update_status",
    state: str = "pending",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO external_effects(effect_id, adapter, operation, "
            "target, state, request_json, created_at, updated_at) VALUES "
            "(?, ?, ?, 'ENG-1', ?, '{}', ?, ?)",
            (effect_id, adapter, operation, state, STAMP, STAMP),
        )


def _seed_project_pause(database: Database, *, project_key: str = "other") -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_pauses(project_key, reason, actor, "
            "paused_at) VALUES (?, 'human hold', 'operator', ?)",
            (project_key, STAMP),
        )


def _seed_admitted_issue(
    database: Database, *, issue_id: str = "ENG-2", project_key: str = "demo"
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state, instruction_id, dependency_ready) VALUES "
            "(?, ?, 3, 'in_development', 'instr-2', 1)",
            (issue_id, project_key),
        )


def _seed_lead_assignment(
    database: Database,
    *,
    assignment_id: str = "assign-1",
    project_key: str = "demo",
    issue_id: str = "ENG-1",
    cell_id: str = "cell-1",
    session_id: str = "session-1",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments(assignment_id, schema_version, "
            "project_key, issue_id, cell_id, session_id, profile_alias, "
            "instruction_id, queue_transition, state, created_at, "
            "updated_at) VALUES (?, 1, ?, ?, ?, ?, 'max-a', 'instr-1', "
            "'queue-1', 'published', ?, ?)",
            (
                assignment_id,
                project_key,
                issue_id,
                cell_id,
                session_id,
                STAMP,
                STAMP,
            ),
        )


# --- request_wind_down ---------------------------------------------------


def test_request_wind_down_persists_intent_before_anything_else(
    tmp_path: Path,
) -> None:
    database, events = _open(tmp_path)
    try:
        state = request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        assert state.intent == "off"
        assert state.phase == "winding_down"
        assert state.execution_allowed is False
        # The row exists immediately, not merely in the returned object.
        row = database.execute(
            "SELECT intent, phase, requested_by, reason FROM "
            "system_operating_state WHERE state_id = 1"
        ).fetchone()
        assert row is not None
        assert str(row["intent"]) == "off"
        assert str(row["phase"]) == "winding_down"
        assert str(row["requested_by"]) == ACTOR
        assert str(row["reason"]) == REASON
        assert _event_count(database, WIND_DOWN_REQUESTED_EVENT) == 1
    finally:
        database.close()


def test_request_wind_down_is_idempotent(tmp_path: Path) -> None:
    database, events = _open(tmp_path)
    try:
        first = request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        second = request_wind_down(
            database, events=events, actor="someone-else", reason="ignored"
        )
        assert second.intent == "off"
        assert second.requested_by == first.requested_by == ACTOR
        assert second.reason == first.reason == REASON
        assert _event_count(database, WIND_DOWN_REQUESTED_EVENT) == 1

        # force may be RAISED on a repeat...
        raised = request_wind_down(
            database, events=events, actor=ACTOR, reason=REASON, force=True
        )
        assert raised.force is True
        assert _event_count(database, FORCE_STOP_EVENT) == 1
        # ...but a repeat with force=True again writes nothing new.
        raised_again = request_wind_down(
            database, events=events, actor=ACTOR, reason=REASON, force=True
        )
        assert raised_again.force is True
        assert _event_count(database, FORCE_STOP_EVENT) == 1
    finally:
        database.close()


# --- advance_wind_down: one remaining kind at a time ----------------------


def test_advance_wind_down_child_started_keeps_winding_down(tmp_path: Path) -> None:
    database, events = _open(tmp_path)
    try:
        _seed_live_seat(database, cell_id="cell-1", session_id="session-1")
        _seed_child(database, session_id="session-1", child_id="child-1")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        state = advance_wind_down(database, events=events)
        assert state.phase == "winding_down"
        assert [(item.kind, item.identity) for item in state.remaining] == [
            ("child", "child-1")
        ]
        # request_wind_down already set the phase to "winding_down"; this
        # pass did not CHANGE phase, so it journals nothing further.
        assert _event_count(database, WINDING_DOWN_EVENT) == 0
    finally:
        database.close()


def test_advance_wind_down_journals_winding_down_only_on_a_real_transition(
    tmp_path: Path,
) -> None:
    """``WINDING_DOWN_EVENT`` is journaled exactly when the phase actually
    moves TO ``winding_down`` (e.g. a blocking process lease clears) --
    never on a pass that leaves the phase unchanged."""

    database, events = _open(tmp_path)
    try:
        _seed_live_seat(database, cell_id="cell-1", session_id="session-1")
        _seed_child(database, session_id="session-1", child_id="child-1")
        _seed_process_lease(database, lease_id="lease-blocking", state="active")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)

        blocked = advance_wind_down(database, events=events)
        assert blocked.phase == "blocked"
        assert {item.kind for item in blocked.remaining} == {"child", "process"}
        assert _event_count(database, BLOCKED_EVENT) == 1
        assert _event_count(database, WINDING_DOWN_EVENT) == 0

        # The blocking process lease clears; only the (non-blocking)
        # child remains, so the phase moves back to "winding_down" --
        # a real transition, journaled exactly once.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE process_leases SET state = 'stopped' "
                "WHERE lease_id = 'lease-blocking'"
            )
        resumed = advance_wind_down(database, events=events)
        assert resumed.phase == "winding_down"
        assert [item.kind for item in resumed.remaining] == ["child"]
        assert _event_count(database, WINDING_DOWN_EVENT) == 1

        # A further pass with nothing changed journals nothing new.
        advance_wind_down(database, events=events)
        assert _event_count(database, WINDING_DOWN_EVENT) == 1
    finally:
        database.close()


def test_advance_wind_down_process_active_via_fake_registry_blocks(
    tmp_path: Path,
) -> None:
    database, events = _open(tmp_path)
    try:
        processes = _FakeProcesses(active=(_FakeLease(lease_id="lease-a"),))
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        state = advance_wind_down(database, events=events, processes=processes)
        assert state.phase == "blocked"
        assert [(item.kind, item.identity) for item in state.remaining] == [
            ("process", "lease-a")
        ]
        assert _event_count(database, BLOCKED_EVENT) == 1
    finally:
        database.close()


def test_advance_wind_down_process_active_via_raw_row_blocks(tmp_path: Path) -> None:
    database, events = _open(tmp_path)
    try:
        _seed_process_lease(database, lease_id="lease-b", state="active")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        # No ``processes`` kwarg: falls back to reading process_leases.
        state = advance_wind_down(database, events=events)
        assert state.phase == "blocked"
        assert [(item.kind, item.identity) for item in state.remaining] == [
            ("process", "lease-b")
        ]
    finally:
        database.close()


def test_advance_wind_down_worktree_without_checkpoint_safety(
    tmp_path: Path,
) -> None:
    database, events = _open(tmp_path)
    try:
        _seed_live_seat(database, cell_id="cell-1", session_id="session-1")
        _seed_worktree_lease(database, lease_id="wt-1", issue_id="ENG-1")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        state = advance_wind_down(database, events=events)
        assert state.phase == "winding_down"
        assert [(item.kind, item.identity) for item in state.remaining] == [
            ("worktree", "wt-1")
        ]
    finally:
        database.close()


def test_advance_wind_down_worktree_with_checkpoint_safety_is_not_remaining(
    tmp_path: Path,
) -> None:
    database, events = _open(tmp_path)
    try:
        _seed_live_seat(database, cell_id="cell-1", session_id="session-1")
        _seed_worktree_lease(database, lease_id="wt-1", issue_id="ENG-1")
        _seed_checkpoint_safety(database, cell_id="cell-1", session_id="session-1")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        state = advance_wind_down(database, events=events)
        assert state.phase == "off"
        assert state.remaining == ()
    finally:
        database.close()


def test_advance_wind_down_non_terminal_review_keeps_winding_down(
    tmp_path: Path,
) -> None:
    database, events = _open(tmp_path)
    try:
        _seed_review(database, state="submitted")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        state = advance_wind_down(database, events=events)
        assert state.phase == "winding_down"
        assert [(item.kind, item.identity) for item in state.remaining] == [
            ("review", "review-1")
        ]
    finally:
        database.close()


@pytest.mark.parametrize("review_state", ["corrections_required", "merged"])
def test_advance_wind_down_preserves_queued_corrections_for_resume(
    tmp_path: Path,
    review_state: str,
) -> None:
    database, events = _open(tmp_path)
    try:
        _seed_review(database, state=review_state)
        _seed_correction(database, state="pending")
        before = {
            t: _snapshot(database, t, k)
            for t, k in (
                ("reviews", "review_id"),
                ("lead_corrections", "correction_id"),
            )
        }
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        assert advance_wind_down(database, events=events).phase == "off"
        database.close()
        database, events = _reopen(tmp_path)
        assert not current_system_state(database).execution_allowed
        request_resume(database, events=events, actor=ACTOR, reason="resume")
        assert complete_resume(database, events=events).phase == "on"
        assert {
            t: _snapshot(database, t, k)
            for t, k in (
                ("reviews", "review_id"),
                ("lead_corrections", "correction_id"),
            )
        } == before
    finally:
        database.close()


def test_advance_wind_down_merging_settlement_blocks(tmp_path: Path) -> None:
    database, events = _open(tmp_path)
    try:
        _seed_settlement(database, state="merging")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        state = advance_wind_down(database, events=events)
        assert state.phase == "blocked"
        assert [(item.kind, item.identity) for item in state.remaining] == [
            ("settlement", "settlement-1")
        ]
    finally:
        database.close()


def test_advance_wind_down_pending_external_effect_blocks(tmp_path: Path) -> None:
    database, events = _open(tmp_path)
    try:
        _seed_external_effect(database, state="pending")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        state = advance_wind_down(database, events=events)
        assert state.phase == "blocked"
        assert [(item.kind, item.identity) for item in state.remaining] == [
            ("external_effect", "effect-1")
        ]
    finally:
        database.close()


def test_advance_wind_down_empty_settles_off_with_one_event(tmp_path: Path) -> None:
    database, events = _open(tmp_path)
    try:
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        state = advance_wind_down(database, events=events)
        assert state.phase == "off"
        assert state.remaining == ()
        assert state.settled_at is not None
        assert _event_count(database, SAFELY_OFF_EVENT) == 1

        # Repeating once already off writes no second event.
        again = advance_wind_down(database, events=events)
        assert again.phase == "off"
        assert _event_count(database, SAFELY_OFF_EVENT) == 1
    finally:
        database.close()


def test_advance_wind_down_never_reports_off_while_an_item_persists(
    tmp_path: Path,
) -> None:
    """A timeout, or any number of passes, is never reported as safely
    off while the inventory is non-empty -- only an empty inventory
    earns ``off``."""

    database, events = _open(tmp_path)
    try:
        _seed_settlement(database, state="merging")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        state = None
        for _ in range(5):
            state = advance_wind_down(database, events=events)
            assert state.phase == "blocked"
            assert [item.kind for item in state.remaining] == ["settlement"]
            assert state.settled_at is None
        assert state is not None
    finally:
        database.close()


# --- force_stop ------------------------------------------------------------


def test_force_stop_records_uncertain_effects_and_blocks(tmp_path: Path) -> None:
    database, events = _open(tmp_path)
    try:
        processes = _FakeProcesses(
            active=(_FakeLease(lease_id="lease-a"), _FakeLease(lease_id="lease-b")),
            stop_results={
                "lease-a": _StopResult(exited=True, outcome="terminated"),
                "lease-b": _StopResult(exited=False, outcome="kill_unconfirmed"),
            },
        )
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        state = force_stop(
            database,
            events=events,
            processes=processes,
            actor=ACTOR,
            checkpoint_id="ckpt-1",
        )
        assert sorted(processes.stop_calls) == [
            ("lease-a", "ckpt-1"),
            ("lease-b", "ckpt-1"),
        ]
        assert _event_count(database, FORCE_STOP_EVENT) == 1
        outcomes = {
            item["identity"]: item for item in state.receipt["force_stop_outcomes"]
        }
        assert outcomes["lease-a"]["uncertain"] is False
        assert outcomes["lease-b"]["uncertain"] is True
        # lease-a's confirmed stop left the registry's active set; only
        # lease-b (the unconfirmed kill) remains, so the final honest
        # pass over the ACTUAL registry state is still blocked.
        assert state.phase == "blocked"
        assert any(item.kind == "process" for item in state.remaining)
    finally:
        database.close()


def test_force_stop_never_fabricates_off_while_uncertain(tmp_path: Path) -> None:
    database, events = _open(tmp_path)
    try:
        processes = _FakeProcesses(
            active=(_FakeLease(lease_id="lease-stuck"),),
            stop_results={
                "lease-stuck": _StopResult(exited=False, outcome="kill_unconfirmed"),
            },
        )
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        for _ in range(3):
            state = force_stop(
                database,
                events=events,
                processes=processes,
                actor=ACTOR,
                checkpoint_id="ckpt-1",
            )
            assert state.phase == "blocked"
            assert state.settled_at is None
    finally:
        database.close()


def test_force_stop_terminated_and_killed_are_honest_stops(tmp_path: Path) -> None:
    """When every owned lease stops cleanly, the receipt records
    ``terminated``/``killed`` as stops (never uncertain) and the
    follow-on honest pass -- not force_stop itself -- is what may settle
    the row ``off``."""

    database, events = _open(tmp_path)
    try:
        processes = _FakeProcesses(
            active=(_FakeLease(lease_id="lease-a"), _FakeLease(lease_id="lease-b")),
            stop_results={
                "lease-a": _StopResult(exited=True, outcome="terminated"),
                "lease-b": _StopResult(exited=True, outcome="killed"),
            },
        )
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        state = force_stop(
            database,
            events=events,
            processes=processes,
            actor=ACTOR,
            checkpoint_id="ckpt-1",
        )
        outcomes = {
            item["identity"]: item for item in state.receipt["force_stop_outcomes"]
        }
        assert outcomes["lease-a"] == {
            "kind": "process",
            "identity": "lease-a",
            "detail": "force stop outcome: terminated",
            "uncertain": False,
        }
        assert outcomes["lease-b"]["uncertain"] is False
        assert state.phase == "off"
        assert state.remaining == ()
        assert state.settled_at is not None
    finally:
        database.close()


# --- request_resume / complete_resume --------------------------------------


def test_request_resume_holds_execution_until_complete(tmp_path: Path) -> None:
    database, events = _open(tmp_path)
    try:
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        advance_wind_down(database, events=events)  # settles off
        state = request_resume(database, events=events, actor=ACTOR, reason="reopening")
        assert state.intent == "on"
        assert state.phase == "resuming"
        assert state.execution_allowed is False
        assert _event_count(database, RESUME_REQUESTED_EVENT) == 1

        again = request_resume(database, events=events, actor=ACTOR, reason="reopening")
        assert again.intent == "on"
        assert _event_count(database, RESUME_REQUESTED_EVENT) == 1
    finally:
        database.close()


def test_complete_resume_blocks_on_orphans(tmp_path: Path) -> None:
    database, events = _open(tmp_path)
    try:
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        advance_wind_down(database, events=events)
        request_resume(database, events=events, actor=ACTOR, reason="reopen")
        processes = _FakeProcesses(orphans=[_FakeLease(lease_id="orphan-1")])
        state = complete_resume(database, events=events, processes=processes)
        assert state.intent == "on"
        assert state.phase == "resuming"
        assert [(item.kind, item.identity) for item in state.remaining] == [
            ("process", "orphan-1")
        ]
        assert state.remaining[0].uncertain is True
        assert _event_count(database, RESUMED_EVENT) == 0
    finally:
        database.close()


def test_complete_resume_blocks_on_pending_external_effects(
    tmp_path: Path,
) -> None:
    database, events = _open(tmp_path)
    try:
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        advance_wind_down(database, events=events)
        request_resume(database, events=events, actor=ACTOR, reason="reopen")
        _seed_external_effect(database, effect_id="effect-9", state="pending")
        state = complete_resume(database, events=events)
        assert state.phase == "resuming"
        assert [(item.kind, item.identity) for item in state.remaining] == [
            ("external_effect", "effect-9")
        ]
        assert _event_count(database, RESUMED_EVENT) == 0
    finally:
        database.close()


def test_complete_resume_settles_on_when_clear_and_expires_dead_leases(
    tmp_path: Path,
) -> None:
    database, events = _open(tmp_path)
    try:
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        advance_wind_down(database, events=events)
        request_resume(database, events=events, actor=ACTOR, reason="reopen")
        processes = _FakeProcesses(expired=["lease-dead-1"])
        state = complete_resume(database, events=events, processes=processes)
        assert state.intent == "on"
        assert state.phase == "on"
        assert state.execution_allowed is True
        assert state.remaining == ()
        assert state.receipt["expired_process_leases"] == ["lease-dead-1"]
        assert _event_count(database, RESUMED_EVENT) == 1

        again = complete_resume(database, events=events, processes=processes)
        assert again.phase == "on"
        assert _event_count(database, RESUMED_EVENT) == 1
    finally:
        database.close()


def test_complete_resume_writes_nothing_to_the_snapshot_tables(
    tmp_path: Path,
) -> None:
    """``complete_resume`` reconciles processes and external effects
    only -- issue pauses, admitted issues, assignments and worktree
    leases are read (nowhere), let alone written."""

    database, events = _open(tmp_path)
    try:
        _seed_live_seat(database, cell_id="cell-1", session_id="session-1")
        _seed_project_pause(database, project_key="other-project")
        _seed_admitted_issue(database, issue_id="ENG-2", project_key="demo")
        _seed_lead_assignment(database, assignment_id="assign-1")
        _seed_worktree_lease(database, lease_id="wt-1", issue_id="ENG-1")

        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        advance_wind_down(database, events=events)
        request_resume(database, events=events, actor=ACTOR, reason="reopen")

        before = {
            "project_pauses": _snapshot(database, "project_pauses", "project_key"),
            "admitted_issues": _snapshot(database, "admitted_issues", "issue_id"),
            "lead_assignments": _snapshot(
                database, "lead_assignments", "assignment_id"
            ),
            "worktree_leases": _snapshot(database, "worktree_leases", "lease_id"),
        }
        state = complete_resume(database, events=events)
        assert state.phase == "on"
        after = {
            "project_pauses": _snapshot(database, "project_pauses", "project_key"),
            "admitted_issues": _snapshot(database, "admitted_issues", "issue_id"),
            "lead_assignments": _snapshot(
                database, "lead_assignments", "assignment_id"
            ),
            "worktree_leases": _snapshot(database, "worktree_leases", "lease_id"),
        }
        assert after == before
    finally:
        database.close()


# --- interrupted transitions -------------------------------------------


def test_wind_down_request_and_advance_survive_a_close_and_reopen(
    tmp_path: Path,
) -> None:
    database, events = _open(tmp_path)
    request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
    database.close()

    reopened, events2 = _reopen(tmp_path)
    try:
        state = current_system_state(reopened._connection)
        assert state.intent == "off"
        assert state.phase == "winding_down"
        assert (
            reopened.scalar(
                "SELECT count(*) FROM events WHERE event_type = ?",
                (WIND_DOWN_REQUESTED_EVENT,),
            )
            == 1
        )
        final = advance_wind_down(reopened, events=events2)
        assert final.phase == "off"
        assert final.settled_at is not None
    finally:
        reopened.close()


def test_resume_request_and_complete_survive_a_close_and_reopen(
    tmp_path: Path,
) -> None:
    database, events = _open(tmp_path)
    request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
    advance_wind_down(database, events=events)
    request_resume(database, events=events, actor=ACTOR, reason="reopen")
    database.close()

    reopened, events2 = _reopen(tmp_path)
    try:
        state = current_system_state(reopened._connection)
        assert state.intent == "on"
        assert state.phase == "resuming"
        assert "resume_requested_at" in state.receipt
        final = complete_resume(reopened, events=events2)
        assert final.intent == "on"
        assert final.phase == "on"
        assert (
            reopened.scalar(
                "SELECT count(*) FROM events WHERE event_type = ?",
                (RESUMED_EVENT,),
            )
            == 1
        )
    finally:
        reopened.close()


# --- system_status is read-only ------------------------------------------


def test_system_status_never_writes(tmp_path: Path) -> None:
    database, events = _open(tmp_path)
    try:
        _seed_live_seat(database, cell_id="cell-1", session_id="session-1")
        _seed_child(database, session_id="session-1", child_id="child-1")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)

        before = database._connection.total_changes
        status = system_status(database._connection)
        after = database._connection.total_changes
        assert after == before
        assert status.state.phase == "winding_down"
        assert [item.kind for item in status.remaining_now] == ["child"]

        # Reading it repeatedly is still a no-op, even once settled.
        advance_wind_down(database, events=events)
        before = database._connection.total_changes
        system_status(database._connection)
        after = database._connection.total_changes
        assert after == before
    finally:
        database.close()


@pytest.mark.parametrize(
    "activation_state, expected",
    [
        ("refused", "off"),
        ("verified", "off"),
        ("rolled_back", "off"),
        ("intended", "blocked"),
        ("activated", "blocked"),
        ("restarted", "blocked"),
        ("ambiguous", "blocked"),
    ],
)
def test_activation_inventory_requires_a_proven_terminal_outcome(
    tmp_path: Path,
    activation_state: str,
    expected: str,
) -> None:
    database, events = _open(tmp_path)
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO activation_applies(apply_id, target_checkout, state, "
                "created_at, updated_at) VALUES ('old-apply', '/old', ?, ?, ?)",
                (activation_state, STAMP, STAMP),
            )
        before = _snapshot(database, "activation_applies", "apply_id")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        assert advance_wind_down(database, events=events).phase == expected
        assert _snapshot(database, "activation_applies", "apply_id") == before
    finally:
        database.close()


@pytest.mark.parametrize("alive", [False, True])
def test_wind_down_reconciles_actual_process_identity_before_inventory(
    tmp_path: Path,
    alive: bool,
) -> None:
    from hermes_orchestrator.processes import ProcessRegistry
    from tests.test_processes import FakeInfo, FakeOs, registered_lease

    database, events = _open(tmp_path)
    try:
        info = FakeInfo(create_times={120: 1000.0}, running={120})
        os_port = FakeOs(groups={120: 120}, info=info)
        registry = ProcessRegistry(database, events, os_port=os_port, info=info)
        lease = registered_lease(registry)
        if not alive:
            info.running.clear()
            info.create_times.clear()
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        state = advance_wind_down(database, events=events, processes=registry)
        assert state.phase == ("blocked" if alive else "off")
        assert state.receipt["expired_process_leases"] == (
            [] if alive else [lease.lease_id]
        )
        assert os_port.killpg_calls == []
    finally:
        database.close()


@pytest.mark.parametrize(
    "operation, expected", [("project", "off"), ("publish", "blocked")]
)
def test_pending_projection_is_preserved_across_off_and_resume(
    tmp_path: Path,
    operation: str,
    expected: str,
) -> None:
    database, events = _open(tmp_path)
    try:
        _seed_external_effect(database, adapter="linear", operation=operation)
        before = _snapshot(database, "external_effects", "effect_id")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        assert advance_wind_down(database, events=events).phase == expected
        request_resume(database, events=events, actor=ACTOR, reason="resume")
        assert complete_resume(database, events=events).phase == (
            "on" if expected == "off" else "resuming"
        )
        assert _snapshot(database, "external_effects", "effect_id") == before
    finally:
        database.close()


@pytest.mark.parametrize(
    "proof", ["exact", "wrong_generation", "wrong_path", "old", "active"]
)
def test_historical_restart_requires_supersession_and_matching_start_proof(
    tmp_path: Path,
    proof: str,
) -> None:
    from hermes_orchestrator.events import EventInput

    database, events = _open(tmp_path)
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO runtime_activations VALUES "
                "('activation', 1, 19, '/runtime/bin', '/runtime', "
                "'sha', 101, ?, NULL, ?, ?)",
                ("active" if proof == "active" else "superseded", STAMP, STAMP),
            )
            connection.execute(
                "INSERT INTO runtime_activations VALUES "
                "('successor', 1, 20, '/runtime/bin', '/runtime', 'sha2', "
                "101, ?, NULL, ?, ?)",
                ("superseded" if proof == "active" else "active", STAMP, STAMP),
            )
            connection.execute(
                "INSERT INTO activation_applies(apply_id, target_checkout, "
                "target_generation, state, created_at, updated_at) "
                "VALUES ('successor', '/source2', 20, 'verified', ?, ?)",
                (STAMP, STAMP),
            )
            connection.execute(
                "INSERT INTO activation_applies(apply_id, target_checkout, "
                "target_generation, state, created_at, updated_at) "
                "VALUES ('apply', '/source', 19, 'restarted', ?, ?)",
                (STAMP, STAMP),
            )
            events.append(
                connection,
                EventInput(
                    event_type="daemon.started",
                    aggregate_type="runtime",
                    aggregate_id="19",
                    correlation_id="apply",
                    payload={
                        "activation_generation": 18
                        if proof == "wrong_generation"
                        else 20,
                        "checkout_root": "/wrong"
                        if proof == "wrong_path"
                        else "/runtime",
                        "binary_path": "/runtime/bin",
                    },
                ),
            )
            if proof == "old":
                connection.execute("UPDATE events SET occurred_at = '2020-01-01'")
        before = _snapshot(database, "activation_applies", "apply_id")
        request_wind_down(database, events=events, actor=ACTOR, reason=REASON)
        assert advance_wind_down(database, events=events).phase == (
            "off" if proof == "exact" else "blocked"
        )
        assert _snapshot(database, "activation_applies", "apply_id") == before
    finally:
        database.close()
