from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.intent_revision import (
    AGENT_REPORT,
    ASSIGNMENT_READY,
    CHILD_NOTIFICATION_EVENT,
    CONTROL_READY,
    CORRECTION_READY,
    GENERATED,
    HELD_PAUSED_EVENT,
    HELD_SYSTEM_EVENT,
    HELD_UNRECONCILED_EVENT,
    HUMAN,
    HUMAN_INPUT_EVENT,
    NON_CONTINUABLE_ISSUE_STATES,
    STALE_SUPERSEDED_EVENT,
    UNKNOWN,
    WORK_READY,
    HumanOrigin,
    admit_continuation,
    classify_instruction_provenance,
    combined_revision,
    directive_origin,
    human_origins,
    issue_intent,
    latest_human_input,
    latest_human_origin,
    newer_human_origins,
    seat_intent,
    stale_continuations,
    unreconciled_inputs,
    work_ready_issue_ids,
    work_ready_revision,
)
from hermes_orchestrator.lead_wakes import LeadTerminalWakes, TerminalWakeInput
from hermes_orchestrator.native_intent import record_prompt_submitted
from hermes_orchestrator.system_winddown import (
    complete_resume,
    request_resume,
    request_wind_down,
)

NOW = "2026-09-13T00:00:00+00:00"
PROJECT = "demo"
CELL = "cell-1"
SESSION = "11111111-1111-4111-8111-111111111111"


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


@pytest.fixture
def control(database: Database, events: EventStore) -> ControlOperations:
    return ControlOperations(database, events=events)


@pytest.fixture
def wakes(database: Database, events: EventStore) -> LeadTerminalWakes:
    return LeadTerminalWakes(
        database=database,
        events=events,
        now=lambda: datetime(2026, 9, 13, tzinfo=UTC),
    )


def _admit_issue(
    database: Database,
    issue_id: str,
    *,
    project_key: str = PROJECT,
    instruction_id: str | None = None,
    state: str = "in_development",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES (?, ?, 1, ?, ?, 1, 0, ?, ?)",
            (
                issue_id,
                project_key,
                state,
                instruction_id or f"instr-{issue_id}",
                NOW,
                NOW,
            ),
        )


def _assign_issue(
    database: Database,
    assignment_id: str,
    issue_id: str,
    *,
    project_key: str = PROJECT,
    cell_id: str = CELL,
    session_id: str = SESSION,
    instruction_id: str | None = None,
    instruction_body: str | None = None,
    instruction_provenance: str | None = None,
    state: str = "acknowledged",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, cell_id, "
            "session_id, profile_alias, instruction_id, queue_transition, "
            "state, created_at, updated_at, acknowledged_at, instruction_body, "
            "instruction_provenance) VALUES "
            "(?, 1, ?, ?, ?, ?, 'max-a', ?, 'queued->in_development', ?, ?, "
            "?, ?, ?, ?)",
            (
                assignment_id,
                project_key,
                issue_id,
                cell_id,
                session_id,
                instruction_id or f"instr-{issue_id}",
                state,
                NOW,
                NOW,
                NOW,
                instruction_body,
                instruction_provenance,
            ),
        )


def _add_pending_correction(
    database: Database, correction_id: str, issue_id: str, *, project_key: str = PROJECT
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_corrections("
            "correction_id, project_key, issue_id, source, repository, branch, "
            "pr_number, reviewed_sha, packets_json, state, created_at) VALUES "
            "(?, ?, ?, 'review', 'owner/demo', 'issue/X', 1, 'deadbeef', '[]', "
            "'pending', ?)",
            (correction_id, project_key, issue_id, NOW),
        )


def _pause_project(
    database: Database, *, project_key: str = PROJECT, reason: str = "incident"
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_pauses(project_key, reason, actor, paused_at) "
            "VALUES (?, ?, 'operator', ?)",
            (project_key, reason, NOW),
        )


def _wind_down(
    database: Database,
    events: EventStore,
    *,
    reason: str = "shift over",
) -> None:
    request_wind_down(database, events=events, actor="operator", reason=reason)


def _resume(database: Database, events: EventStore) -> None:
    request_resume(database, events=events, actor="operator", reason="back online")
    complete_resume(database, events=events)


def _seed_children(
    database: Database, session_id: str, rows: tuple[tuple[str, str], ...]
) -> None:
    with database.transaction() as connection:
        for child_id, state in rows:
            connection.execute(
                "INSERT INTO lead_children("
                "session_id, child_id, state, started_at, completed_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    session_id,
                    child_id,
                    state,
                    NOW,
                    NOW if state == "completed" else None,
                ),
            )


def _seed_lease(
    database: Database,
    lease_id: str,
    issue_id: str,
    *,
    project_key: str = PROJECT,
    submitted_candidate_sha: str | None = None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, remote, "
            "state, submitted_candidate_sha, acquired_at, updated_at) VALUES "
            "(?, ?, ?, '/repo', ?, ?, 'origin', 'active', ?, ?, ?)",
            (
                lease_id,
                project_key,
                issue_id,
                f"/repo-worktrees/{issue_id}",
                f"issue/{issue_id}",
                submitted_candidate_sha,
                NOW,
                NOW,
            ),
        )


def _seed_bound_cell(
    database: Database,
    *,
    cell_id: str = CELL,
    session_id: str = SESSION,
    project_key: str = PROJECT,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES (?, ?, 'active', 'max-a', ?, ?, ?)",
            (cell_id, project_key, session_id, NOW, NOW),
        )


def _event_count(database: Database, event_type: str, aggregate_id: str) -> int:
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ? AND aggregate_id = ?",
            (event_type, aggregate_id),
        )
    )


# --- a. classify_instruction_provenance -------------------------------------


def test_classify_instruction_provenance() -> None:
    # A durably recorded provenance always wins, whatever the body says.
    assert classify_instruction_provenance(HUMAN, "Automatic dispatch of X") == HUMAN
    assert classify_instruction_provenance(GENERATED, "Fix the bug.") == GENERATED
    assert classify_instruction_provenance(AGENT_REPORT, "anything") == AGENT_REPORT
    # An explicit recorded "unknown" stays unknown, whatever the body says.
    assert classify_instruction_provenance(UNKNOWN, "Fix the bug.") == UNKNOWN
    # A legacy NULL is classified on read CONSERVATIVELY (Sol correction
    # 07bc9554 C04): only the deterministic automatic-dispatch body is
    # ever "generated"; every other legacy body -- even non-empty,
    # operator-looking text -- is "unknown", never "human". "human" is
    # earned only by an authenticated origin boundary (an approved
    # operator decision or a native UserPromptSubmit), never derived
    # from text shape or non-emptiness -- because ``target-issue`` is
    # also an agent lead action and copied report/tool text must never
    # acquire user authority.
    assert classify_instruction_provenance(None, "Automatic dispatch of X") == GENERATED
    assert classify_instruction_provenance(None, "Fix the failing test.") == UNKNOWN
    assert (
        classify_instruction_provenance(None, "target-issue INFRA-9 --instruction X")
        == UNKNOWN
    )
    assert classify_instruction_provenance(None, None) == UNKNOWN
    assert classify_instruction_provenance(None, "   ") == UNKNOWN


# --- b. issue_intent ---------------------------------------------------------


def test_issue_intent_none_for_unadmitted_issue(database: Database) -> None:
    assert (
        issue_intent(database, project_key=PROJECT, issue_id="GHOST", session_id=None)
        is None
    )


def test_issue_intent_is_deterministic(database: Database) -> None:
    _admit_issue(database, "A")
    first = issue_intent(database, project_key=PROJECT, issue_id="A", session_id=None)
    second = issue_intent(database, project_key=PROJECT, issue_id="A", session_id=None)
    assert first is not None
    assert second is not None
    assert first.revision == second.revision


def test_issue_intent_changes_with_admitted_instruction_id(database: Database) -> None:
    _admit_issue(database, "A", instruction_id="instr-1")
    before = issue_intent(database, project_key=PROJECT, issue_id="A", session_id=None)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET instruction_id = 'instr-2' WHERE issue_id = 'A'"
        )
    after = issue_intent(database, project_key=PROJECT, issue_id="A", session_id=None)
    assert before is not None
    assert after is not None
    assert before.revision != after.revision


def test_issue_intent_changes_with_live_assignment_instruction_body(
    database: Database,
) -> None:
    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A", instruction_body="Do the first thing.")
    before = issue_intent(
        database, project_key=PROJECT, issue_id="A", session_id=SESSION
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET instruction_body = 'Do another thing.' "
            "WHERE assignment_id = 'asn-A'"
        )
    after = issue_intent(
        database, project_key=PROJECT, issue_id="A", session_id=SESSION
    )
    assert before is not None
    assert after is not None
    assert before.revision != after.revision


def test_issue_intent_changes_with_pending_correction(database: Database) -> None:
    _admit_issue(database, "A")
    before = issue_intent(database, project_key=PROJECT, issue_id="A", session_id=None)
    _add_pending_correction(database, "corr-1", "A")
    after = issue_intent(database, project_key=PROJECT, issue_id="A", session_id=None)
    assert before is not None
    assert after is not None
    assert before.revision != after.revision
    assert after.pending_corrections == ("corr-1",)


def test_issue_intent_changes_with_project_pause(database: Database) -> None:
    _admit_issue(database, "A")
    before = issue_intent(database, project_key=PROJECT, issue_id="A", session_id=None)
    _pause_project(database)
    after = issue_intent(database, project_key=PROJECT, issue_id="A", session_id=None)
    assert before is not None
    assert after is not None
    assert before.revision != after.revision
    assert after.project_paused is True
    assert after.continuable is False


def test_issue_intent_changes_with_issue_state(database: Database) -> None:
    _admit_issue(database, "A", state="in_development")
    before = issue_intent(database, project_key=PROJECT, issue_id="A", session_id=None)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'review' WHERE issue_id = 'A'"
        )
    after = issue_intent(database, project_key=PROJECT, issue_id="A", session_id=None)
    assert before is not None
    assert after is not None
    assert before.revision != after.revision


def test_issue_intent_unaffected_by_a_superseded_assignment(
    database: Database,
) -> None:
    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    before = issue_intent(
        database, project_key=PROJECT, issue_id="A", session_id=SESSION
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, cell_id, "
            "session_id, profile_alias, instruction_id, queue_transition, "
            "state, created_at, updated_at, acknowledged_at) VALUES "
            "('asn-old', 1, ?, 'A', ?, ?, 'max-a', 'instr-old', "
            "'queued->in_development', 'superseded', ?, ?, ?)",
            (PROJECT, CELL, SESSION, NOW, NOW, NOW),
        )
    after = issue_intent(
        database, project_key=PROJECT, issue_id="A", session_id=SESSION
    )
    assert before is not None
    assert after is not None
    assert before.revision == after.revision


def test_issue_intent_unaffected_by_handoffs_control_ops_and_wake_reason(
    database: Database, events: EventStore, control: ControlOperations
) -> None:
    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    before = issue_intent(
        database, project_key=PROJECT, issue_id="A", session_id=SESSION
    )

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO handoffs("
            "handoff_id, cell_id, state, document_json, markdown, created_at, "
            "updated_at) VALUES ('handoff-1', ?, 'acknowledged', '{}', '# h', "
            "?, ?)",
            (CELL, NOW, NOW),
        )
    control.record(
        kind="daemon.restarted",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        result={"restarts": 1},
    )
    wakes = LeadTerminalWakes(
        database=database, events=events, now=lambda: datetime(2026, 9, 13, tzinfo=UTC)
    )
    wake = wakes.commit(
        TerminalWakeInput(
            project_key=PROJECT,
            issue_id="A",
            cell_id=CELL,
            session_id=UUID(SESSION),
            profile_alias="max-a",
            turn_key="completed-1",
            kind="completed",
            reason="turn_completed",
        )
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_terminal_wakes SET reason = 'a whole new reason text' "
            "WHERE wake_id = ?",
            (wake.wake_id,),
        )

    after = issue_intent(
        database, project_key=PROJECT, issue_id="A", session_id=SESSION
    )
    assert before is not None
    assert after is not None
    assert before.revision == after.revision


def test_issue_intent_no_epoch_when_session_none(database: Database) -> None:
    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    intent = issue_intent(database, project_key=PROJECT, issue_id="A", session_id=None)
    assert intent is not None
    assert intent.assignment_id is None
    assert intent.provenance == UNKNOWN


@pytest.mark.parametrize("state", sorted(NON_CONTINUABLE_ISSUE_STATES))
def test_issue_intent_continuable_false_for_non_continuable_states(
    database: Database, state: str
) -> None:
    _admit_issue(database, "A", state=state)
    intent = issue_intent(database, project_key=PROJECT, issue_id="A", session_id=None)
    assert intent is not None
    assert intent.continuable is False


# --- c. seat_intent ----------------------------------------------------------


def test_seat_intent_combines_exactly_the_seats_live_assignments(
    database: Database,
) -> None:
    _admit_issue(database, "A")
    _admit_issue(database, "B")
    _assign_issue(database, "asn-A", "A")
    _assign_issue(database, "asn-B", "B")
    # A different cell/session's assignment must never participate.
    _admit_issue(database, "C")
    other_session = "22222222-2222-4222-8222-222222222222"
    _assign_issue(
        database, "asn-C", "C", cell_id="cell-other", session_id=other_session
    )

    intent = seat_intent(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    )
    assert {issue.issue_id for issue in intent.issues} == {"A", "B"}

    again = seat_intent(database, project_key=PROJECT, cell_id=CELL, session_id=SESSION)
    assert intent.revision == again.revision

    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET instruction_body = 'changed' "
            "WHERE assignment_id = 'asn-A'"
        )
    changed = seat_intent(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    )
    assert changed.revision != intent.revision


def test_seat_intent_revision_changes_with_pause(database: Database) -> None:
    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    before = seat_intent(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    )
    _pause_project(database)
    after = seat_intent(database, project_key=PROJECT, cell_id=CELL, session_id=SESSION)
    assert before.revision != after.revision
    assert after.project_paused is True


def _record_human_input(
    database: Database, events: EventStore, session_id: str = SESSION
) -> str:
    """The exact durable shape ``native_intent.record_prompt_submitted``
    journals for an authenticated human prompt (identity/digest only,
    never the text) -- inserted directly here since this module tests
    ``intent_revision`` in isolation from the native hook boundary."""

    with database.transaction() as connection:
        event_id = events.append(
            connection,
            EventInput(
                event_type=HUMAN_INPUT_EVENT,
                aggregate_type="lead_session",
                aggregate_id=session_id,
                payload={"prompt_sha256": "deadbeef", "length": 12},
            ),
        )
    return str(getattr(event_id, "event_id", event_id))


def test_seat_intent_revision_changes_with_a_human_prompt(
    database: Database, events: EventStore
) -> None:
    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    before = seat_intent(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    )
    assert before.latest_human_input is None

    event_id = _record_human_input(database, events)

    after = seat_intent(database, project_key=PROJECT, cell_id=CELL, session_id=SESSION)
    assert after.revision != before.revision
    assert after.latest_human_input is not None
    assert after.latest_human_input["event_id"] == event_id


def test_work_ready_revision_changes_with_a_human_prompt(
    database: Database, events: EventStore
) -> None:
    _admit_issue(database, "A")
    before = work_ready_revision(
        database, project_key=PROJECT, session_id=SESSION, issue_ids=["A"]
    )
    _record_human_input(database, events)
    after = work_ready_revision(
        database, project_key=PROJECT, session_id=SESSION, issue_ids=["A"]
    )
    assert before != after

    # A different session's own work_ready_revision is unaffected.
    other_session = "22222222-2222-4222-8222-222222222222"
    unaffected_before = work_ready_revision(
        database, project_key=PROJECT, session_id=other_session, issue_ids=["A"]
    )
    _record_human_input(database, events, session_id=SESSION)
    unaffected_after = work_ready_revision(
        database, project_key=PROJECT, session_id=other_session, issue_ids=["A"]
    )
    assert unaffected_before == unaffected_after


# --- d. work_ready_revision / work_ready_issue_ids ---------------------------


def test_work_ready_issue_ids_parses_the_work_ready_turn_key() -> None:
    assert work_ready_issue_ids("work-ready:A,B#deadbeef", "ignored") == ("A", "B")


def test_work_ready_issue_ids_falls_back_to_the_issue_id_column() -> None:
    assert work_ready_issue_ids("continue-work:X:req", "X") == ("X",)


def test_work_ready_revision_marks_a_missing_issue(database: Database) -> None:
    _admit_issue(database, "A")
    present = work_ready_revision(
        database, project_key=PROJECT, session_id=SESSION, issue_ids=["A"]
    )
    with_missing = work_ready_revision(
        database, project_key=PROJECT, session_id=SESSION, issue_ids=["A", "GHOST"]
    )
    assert present != with_missing
    only_missing = work_ready_revision(
        database, project_key=PROJECT, session_id=SESSION, issue_ids=["GHOST"]
    )
    # ``work_ready_revision`` folds in the seat's newest human-input
    # marker alongside the combined per-issue revisions (Sol correction
    # 07bc9554 C05), so it is no longer exactly ``combined_revision`` of
    # the bare per-issue list -- but it is still fully deterministic for
    # an unchanged input (no human input recorded for this session).
    again = work_ready_revision(
        database, project_key=PROJECT, session_id=SESSION, issue_ids=["GHOST"]
    )
    assert only_missing == again
    assert only_missing != combined_revision(["missing:GHOST"])


# --- e. admit_continuation ----------------------------------------------------


def test_admit_continuation_correction_ready_always_delivers_even_paused(
    database: Database, events: EventStore
) -> None:
    _pause_project(database)
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=CORRECTION_READY,
            packet_id="corr-1",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.deliverable


def test_admit_continuation_assignment_ready_delivers_when_not_paused(
    database: Database, events: EventStore
) -> None:
    _admit_issue(database, "A")
    _assign_issue(database, "asn-1", "A", state="published")
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=ASSIGNMENT_READY,
            packet_id="asn-1",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.deliverable


def test_admit_continuation_assignment_ready_held_when_paused(
    database: Database, events: EventStore
) -> None:
    _admit_issue(database, "A")
    _assign_issue(database, "asn-1", "A", state="published")
    _pause_project(database, reason="incident-x")
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=ASSIGNMENT_READY,
            packet_id="asn-1",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "held"
    assert "incident-x" in outcome.reason
    assert _event_count(database, HELD_PAUSED_EVENT, "asn-1") == 1
    assert database.scalar("SELECT COUNT(*) FROM channel_events") == 0
    assert database.scalar("SELECT COUNT(*) FROM lead_intake_deliveries") == 0

    with database.transaction() as connection:
        outcome2 = admit_continuation(
            connection,
            events=events,
            kind=ASSIGNMENT_READY,
            packet_id="asn-1",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome2.outcome == "held"
    assert _event_count(database, HELD_PAUSED_EVENT, "asn-1") == 1


def test_admit_continuation_assignment_ready_held_when_system_held(
    database: Database, events: EventStore
) -> None:
    """INFRA-330: checked BEFORE the project-pause check, for the exact
    same kinds -- ``held`` with the system-hold reason, journaling
    :data:`HELD_SYSTEM_EVENT` (never :data:`HELD_PAUSED_EVENT`) at most
    once per packet, and delivering once the resume completes."""

    _admit_issue(database, "A")
    _assign_issue(database, "asn-1", "A", state="published")
    _wind_down(database, events, reason="shift over")

    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=ASSIGNMENT_READY,
            packet_id="asn-1",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "held"
    assert "shift over" in outcome.reason
    assert _event_count(database, HELD_SYSTEM_EVENT, "asn-1") == 1
    assert _event_count(database, HELD_PAUSED_EVENT, "asn-1") == 0

    with database.transaction() as connection:
        outcome2 = admit_continuation(
            connection,
            events=events,
            kind=ASSIGNMENT_READY,
            packet_id="asn-1",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome2.outcome == "held"
    assert _event_count(database, HELD_SYSTEM_EVENT, "asn-1") == 1

    _resume(database, events)
    with database.transaction() as connection:
        outcome3 = admit_continuation(
            connection,
            events=events,
            kind=ASSIGNMENT_READY,
            packet_id="asn-1",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome3.deliverable


@pytest.mark.parametrize(
    "state",
    ["acknowledged", "superseded", "missing"],
)
def test_admit_continuation_assignment_ready_stale_when_source_not_published(
    database: Database, events: EventStore, state: str
) -> None:
    """Correction 86cf9b6c C02: a source ``lead_assignments`` row that is
    missing or already terminal (acknowledged/superseded) is never an
    admission no-op -- it is ``stale`` naming what state it is in, with
    zero writes (no supersede, no event, no held marker)."""

    _admit_issue(database, "A")
    if state != "missing":
        _assign_issue(database, "asn-1", "A", state=state)
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=ASSIGNMENT_READY,
            packet_id="asn-1",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "stale"
    expected_reason = (
        "source packet missing"
        if state == "missing"
        else f"source packet already {state}"
    )
    assert outcome.reason == expected_reason
    assert database.scalar("SELECT COUNT(*) FROM events") == 0
    assert database.scalar("SELECT COUNT(*) FROM channel_events") == 0
    assert database.scalar("SELECT COUNT(*) FROM lead_intake_deliveries") == 0
    if state != "missing":
        row = database.execute(
            "SELECT state FROM lead_assignments WHERE assignment_id = 'asn-1'"
        ).fetchone()
        assert str(row["state"]) == state


def test_admit_continuation_assignment_ready_held_when_unreconciled_input(
    database: Database, events: EventStore
) -> None:
    """Correction 393f72d5 C05-A: a published assignment epoch is
    ordinary continuation too -- a native human prompt awaiting
    reconciliation holds it exactly like it holds a WORK_READY wake or
    a children.* receipt, with a single ``continuation.held_
    unreconciled`` journal entry per packet."""

    _admit_issue(database, "A")
    _assign_issue(database, "asn-1", "A", state="published")
    _seed_bound_cell(database)
    receipt = record_prompt_submitted(
        database, session_id=SESSION, prompt="stop; wrong approach", events=events
    )
    assert receipt.kind == "human"
    assert receipt.operation_id is not None

    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=ASSIGNMENT_READY,
            packet_id="asn-1",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "held"
    assert outcome.reason.startswith("native human input awaiting reconciliation")
    assert receipt.operation_id in outcome.reason
    assert _event_count(database, HELD_UNRECONCILED_EVENT, "asn-1") == 1
    row = database.execute(
        "SELECT state FROM lead_assignments WHERE assignment_id = 'asn-1'"
    ).fetchone()
    assert str(row["state"]) == "published"

    # Repeating admission journals no second event for the same packet.
    with database.transaction() as connection:
        outcome2 = admit_continuation(
            connection,
            events=events,
            kind=ASSIGNMENT_READY,
            packet_id="asn-1",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome2.outcome == "held"
    assert _event_count(database, HELD_UNRECONCILED_EVENT, "asn-1") == 1


def test_admit_continuation_assignment_ready_delivers_after_reconciliation(
    database: Database, events: EventStore, control: ControlOperations
) -> None:
    """Once ``ControlOperations.acknowledge`` reconciles the input, the
    same assignment epoch -- untouched throughout, never reset or
    re-minted -- delivers."""

    _admit_issue(database, "A")
    _assign_issue(database, "asn-1", "A", state="published")
    _seed_bound_cell(database)
    receipt = record_prompt_submitted(
        database, session_id=SESSION, prompt="stop; wrong approach", events=events
    )
    assert receipt.operation_id is not None

    with database.transaction() as connection:
        fenced = admit_continuation(
            connection,
            events=events,
            kind=ASSIGNMENT_READY,
            packet_id="asn-1",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert fenced.outcome == "held"

    assert control.acknowledge(receipt.operation_id, session_id=SESSION) is True
    assert unreconciled_inputs(database._connection, SESSION) == ()

    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=ASSIGNMENT_READY,
            packet_id="asn-1",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.deliverable
    row = database.execute(
        "SELECT state FROM lead_assignments WHERE assignment_id = 'asn-1'"
    ).fetchone()
    assert str(row["state"]) == "published"


def test_admit_continuation_assignment_ready_pause_wins_over_unreconciled_input(
    database: Database, events: EventStore
) -> None:
    """``admit_continuation`` checks the pause before the unreconciled-
    input fence: with both a project pause AND an unresolved native
    prompt present, the outcome is held for the pause reason, and only
    ``HELD_PAUSED_EVENT`` (never ``HELD_UNRECONCILED_EVENT``) is
    journaled."""

    _admit_issue(database, "A")
    _assign_issue(database, "asn-1", "A", state="published")
    _seed_bound_cell(database)
    _pause_project(database, reason="incident-x")
    receipt = record_prompt_submitted(
        database, session_id=SESSION, prompt="stop; wrong approach", events=events
    )
    assert receipt.operation_id is not None

    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=ASSIGNMENT_READY,
            packet_id="asn-1",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "held"
    assert "incident-x" in outcome.reason
    assert not outcome.reason.startswith("native human input")
    assert _event_count(database, HELD_PAUSED_EVENT, "asn-1") == 1
    assert _event_count(database, HELD_UNRECONCILED_EVENT, "asn-1") == 0


@pytest.mark.parametrize("state", ["acknowledged", "superseded", "missing"])
def test_admit_continuation_assignment_ready_terminal_still_stale_under_unreconciled_input(  # noqa: E501
    database: Database, events: EventStore, state: str
) -> None:
    """A missing/terminal source assignment refuses ``stale`` BEFORE the
    unreconciled-input fence is even consulted -- an unresolved native
    prompt never turns a terminal source into a hold."""

    _admit_issue(database, "A")
    if state != "missing":
        _assign_issue(database, "asn-1", "A", state=state)
    _seed_bound_cell(database)
    record_prompt_submitted(
        database, session_id=SESSION, prompt="irrelevant to this check", events=events
    )

    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=ASSIGNMENT_READY,
            packet_id="asn-1",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "stale"
    expected_reason = (
        "source packet missing"
        if state == "missing"
        else f"source packet already {state}"
    )
    assert outcome.reason == expected_reason
    assert _event_count(database, HELD_UNRECONCILED_EVENT, "asn-1") == 0


def test_admit_continuation_work_ready_unstamped_delivers(
    database: Database, events: EventStore, wakes: LeadTerminalWakes
) -> None:
    _admit_issue(database, "A")
    wake = wakes.commit(
        TerminalWakeInput(
            project_key=PROJECT,
            issue_id="A",
            cell_id=CELL,
            session_id=UUID(SESSION),
            profile_alias="max-a",
            turn_key="work-ready:A#unstamped",
            kind="work_ready",
            reason="1 admitted issue(s) runnable now: A",
        )
    )
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=WORK_READY,
            packet_id=wake.wake_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "deliver"
    assert outcome.reason == "unstamped wake"


def test_admit_continuation_work_ready_stamped_current_delivers(
    database: Database, events: EventStore, wakes: LeadTerminalWakes
) -> None:
    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    revision = work_ready_revision(
        database, project_key=PROJECT, session_id=SESSION, issue_ids=["A"]
    )
    wake = wakes.commit(
        TerminalWakeInput(
            project_key=PROJECT,
            issue_id="A",
            cell_id=CELL,
            session_id=UUID(SESSION),
            profile_alias="max-a",
            turn_key=f"work-ready:A#{revision[:16]}",
            kind="work_ready",
            reason="1 admitted issue(s) runnable now: A",
            intent_revision=revision,
        )
    )
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=WORK_READY,
            packet_id=wake.wake_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "deliver"
    assert outcome.reason == "current"
    assert outcome.stamped == revision
    assert outcome.current == revision
    row = database.execute(
        "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?", (wake.wake_id,)
    ).fetchone()
    assert str(row["state"]) == "pending"


def test_admit_continuation_work_ready_stale_is_superseded_and_journals_once(
    database: Database, events: EventStore, wakes: LeadTerminalWakes
) -> None:
    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    stale_revision = "stale-revision-0000000000000000000000000000000000000000"
    wake = wakes.commit(
        TerminalWakeInput(
            project_key=PROJECT,
            issue_id="A",
            cell_id=CELL,
            session_id=UUID(SESSION),
            profile_alias="max-a",
            turn_key="work-ready:A#stalestamp",
            kind="work_ready",
            reason="1 admitted issue(s) runnable now: A",
            intent_revision=stale_revision,
        )
    )
    current = work_ready_revision(
        database, project_key=PROJECT, session_id=SESSION, issue_ids=["A"]
    )
    assert current != stale_revision

    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=WORK_READY,
            packet_id=wake.wake_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "stale"
    assert outcome.stamped == stale_revision
    assert outcome.current == current
    assert outcome.reason == "intent revision changed since the wake was committed"
    assert outcome.detail["issue_ids"] == ["A"]

    row = database.execute(
        "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?", (wake.wake_id,)
    ).fetchone()
    assert str(row["state"]) == "superseded"
    assert _event_count(database, STALE_SUPERSEDED_EVENT, wake.wake_id) == 1
    payload_row = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? AND aggregate_id = ?",
        (STALE_SUPERSEDED_EVENT, wake.wake_id),
    ).fetchone()
    payload = json.loads(str(payload_row["payload_json"]))
    assert payload["stamped_revision"] == stale_revision
    assert payload["current_revision"] == current
    assert payload["issue_ids"] == ["A"]

    # A second call on the now-superseded (no longer pending) wake is
    # ``stale`` terminal -- correction 86cf9b6c C02: an already-terminal
    # source is never an admission no-op "deliver", and nothing more is
    # written (no second supersede, no second event).
    with database.transaction() as connection:
        outcome2 = admit_continuation(
            connection,
            events=events,
            kind=WORK_READY,
            packet_id=wake.wake_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome2.outcome == "stale"
    assert outcome2.reason == "source packet already superseded"
    assert _event_count(database, STALE_SUPERSEDED_EVENT, wake.wake_id) == 1


def test_admit_continuation_work_ready_issue_done_is_stale_naming_issue(
    database: Database, events: EventStore, wakes: LeadTerminalWakes
) -> None:
    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    revision = work_ready_revision(
        database, project_key=PROJECT, session_id=SESSION, issue_ids=["A"]
    )
    wake = wakes.commit(
        TerminalWakeInput(
            project_key=PROJECT,
            issue_id="A",
            cell_id=CELL,
            session_id=UUID(SESSION),
            profile_alias="max-a",
            turn_key=f"work-ready:A#{revision[:16]}",
            kind="work_ready",
            reason="1 admitted issue(s) runnable now: A",
            intent_revision=revision,
        )
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = 'A'"
        )
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=WORK_READY,
            packet_id=wake.wake_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "stale"
    assert "no longer continuable" in outcome.reason
    assert "A" in outcome.reason


def test_admit_continuation_work_ready_paused_is_held(
    database: Database, events: EventStore, wakes: LeadTerminalWakes
) -> None:
    _admit_issue(database, "A")
    wake = wakes.commit(
        TerminalWakeInput(
            project_key=PROJECT,
            issue_id="A",
            cell_id=CELL,
            session_id=UUID(SESSION),
            profile_alias="max-a",
            turn_key="work-ready:A#anything",
            kind="work_ready",
            reason="1 admitted issue(s) runnable now: A",
        )
    )
    _pause_project(database)
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=WORK_READY,
            packet_id=wake.wake_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "held"
    row = database.execute(
        "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?", (wake.wake_id,)
    ).fetchone()
    assert str(row["state"]) == "pending"


def test_admit_continuation_work_ready_held_when_system_held(
    database: Database, events: EventStore, wakes: LeadTerminalWakes
) -> None:
    """INFRA-330: checked BEFORE the project-pause check -- ``held``
    with the system-hold reason, journaling :data:`HELD_SYSTEM_EVENT`
    once, and delivering once the resume completes (the wake stays
    pending throughout, exactly like a project-pause hold)."""

    _admit_issue(database, "A")
    wake = wakes.commit(
        TerminalWakeInput(
            project_key=PROJECT,
            issue_id="A",
            cell_id=CELL,
            session_id=UUID(SESSION),
            profile_alias="max-a",
            turn_key="work-ready:A#anything",
            kind="work_ready",
            reason="1 admitted issue(s) runnable now: A",
        )
    )
    _wind_down(database, events, reason="shift over")
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=WORK_READY,
            packet_id=wake.wake_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "held"
    assert "shift over" in outcome.reason
    assert _event_count(database, HELD_SYSTEM_EVENT, wake.wake_id) == 1
    row = database.execute(
        "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?", (wake.wake_id,)
    ).fetchone()
    assert str(row["state"]) == "pending"

    _resume(database, events)
    with database.transaction() as connection:
        outcome2 = admit_continuation(
            connection,
            events=events,
            kind=WORK_READY,
            packet_id=wake.wake_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome2.deliverable


def test_admit_continuation_control_ready_review_settled_delivers_untouched(
    database: Database, events: EventStore, control: ControlOperations
) -> None:
    op = control.record(
        kind="review.settled",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        result={"outcome": "merged"},
    )
    assert op is not None
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=op.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "deliver"
    row = database.execute(
        "SELECT state, result_json FROM control_operations WHERE operation_id = ?",
        (op.operation_id,),
    ).fetchone()
    assert str(row["state"]) == "published"
    assert json.loads(str(row["result_json"])) == {"outcome": "merged"}


def test_admit_continuation_control_ready_children_completed_unstamped_delivers(
    database: Database, events: EventStore, control: ControlOperations
) -> None:
    op = control.record(
        kind="children.completed",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        result={"replay_count": 0},
    )
    assert op is not None
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=op.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "deliver"
    assert outcome.reason == "unstamped receipt"


def test_admit_continuation_correction_ready_delivers_while_system_held(
    database: Database, events: EventStore
) -> None:
    """INFRA-330: a correction is the human input that MOVES the
    revision -- it must still deliver while the system is held, exactly
    as it does while a project is paused, so the operator's own
    correction is never itself gated by the hold it may be resolving."""

    _wind_down(database, events, reason="shift over")
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=CORRECTION_READY,
            packet_id="corr-1",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.deliverable


def test_admit_continuation_control_ready_review_settled_delivers_while_system_held(
    database: Database, events: EventStore, control: ControlOperations
) -> None:
    """INFRA-330: a non-continuation receipt (never gated) still
    delivers while the system is held -- the operator must be able to
    read verdicts and receipts while off."""

    op = control.record(
        kind="review.settled",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        result={"outcome": "merged"},
    )
    assert op is not None
    _wind_down(database, events, reason="shift over")
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=op.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "deliver"


def test_admit_continuation_control_ready_children_completed_held_when_system_held(
    database: Database, events: EventStore, control: ControlOperations
) -> None:
    """INFRA-330: a ``children.*`` continuation is held exactly like
    WORK_READY/ASSIGNMENT_READY -- one :data:`HELD_SYSTEM_EVENT` per
    packet, and it delivers once the resume completes."""

    op = control.record(
        kind="children.completed",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        result={"replay_count": 0},
    )
    assert op is not None
    _wind_down(database, events, reason="shift over")
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=op.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "held"
    assert "shift over" in outcome.reason
    assert _event_count(database, HELD_SYSTEM_EVENT, op.operation_id) == 1
    row = database.execute(
        "SELECT state FROM control_operations WHERE operation_id = ?",
        (op.operation_id,),
    ).fetchone()
    assert str(row["state"]) == "published"

    _resume(database, events)
    with database.transaction() as connection:
        outcome2 = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=op.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome2.outcome == "deliver"


def test_admit_continuation_control_ready_children_completed_stamped_current(
    database: Database, events: EventStore, control: ControlOperations
) -> None:
    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    current = seat_intent(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    ).revision
    op = control.record(
        kind="children.completed",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        result={"replay_count": 1, "intent_revision": current},
    )
    assert op is not None
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=op.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "deliver"
    assert outcome.reason == "current"


def test_admit_continuation_control_ready_children_completed_stale_reminted(
    database: Database, events: EventStore, control: ControlOperations
) -> None:
    """INFRA-340: a single stale ``children.*`` receipt is still
    superseded and refreshed, but the refresh is now always the ONE
    coalesced ``children.completed`` SUMMARY shape (completed/
    outstanding counts, known child ids, ``refreshed_from`` as a list)
    -- not a copy of the stale receipt's own result -- and its dedup
    key is keyed by seat + revision, not by the superseded receipt's
    own dedup key."""

    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    stale_rev = "stale-seat-rev-000000000000000000000000000000000000000000"
    op = control.record(
        kind="children.completed",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        dedup_key="children.completed:custom",
        result={"replay_count": 2, "intent_revision": stale_rev},
    )
    assert op is not None
    current = seat_intent(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    ).revision
    assert current != stale_rev

    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=op.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
            control=control,
        )
    assert outcome.outcome == "stale"
    assert outcome.stamped == stale_rev
    assert outcome.current == current
    assert outcome.refreshed_operation_id is not None

    original = control.get(op.operation_id)
    assert original.state == "superseded"

    refreshed = control.get(outcome.refreshed_operation_id)
    assert refreshed.kind == "children.completed"
    assert refreshed.state == "published"
    assert refreshed.result["completed_children"] == 0
    assert refreshed.result["outstanding_children"] == 0
    assert refreshed.result["child_ids"] == []
    assert refreshed.result["intent_revision"] == current
    assert refreshed.result["refreshed_from"] == [op.operation_id]
    assert refreshed.dedup_key == f"children.completed:summary:{SESSION}:{current[:16]}"

    assert _event_count(database, STALE_SUPERSEDED_EVENT, op.operation_id) == 1


def test_resumed_child_partitions_consistently_across_both_consumers(
    database: Database, events: EventStore, control: ControlOperations
) -> None:
    """Merger packet P8 (correction d1dc74cc): a RESUMED child --
    execution 1 ``completed``, execution 2 ``started`` -- must appear
    ONCE, as outstanding, never ALSO as completed, in BOTH consumers of
    the child-state partition: the ``children.completed`` summary
    (:func:`_supersede_stale_children_receipts`, reached through
    ``admit_continuation``) and the orientation projection
    (:func:`stale_continuations`). Once execution 2 itself settles, the
    child flips to completed-once in both places, and the counts
    always agree between them. Replaying the same admission a second
    time over identical state stays stable."""

    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    _seed_bound_cell(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, execution, "
            "state, started_at, completed_at) VALUES "
            "(?, 'child-resumed', 1, 'completed', ?, ?)",
            (SESSION, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, execution, "
            "state, started_at, completed_at) VALUES "
            "(?, 'child-resumed', 2, 'started', ?, NULL)",
            (SESSION, NOW),
        )

    stale_rev = "stale-p8-rev-00000000000000000000000000000000000000000000"
    op = control.record(
        kind="children.completed",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        dedup_key="children.completed:hist-p8",
        result={"intent_revision": stale_rev},
    )
    assert op is not None

    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=op.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
            control=control,
        )
    assert outcome.outcome == "stale"
    assert outcome.refreshed_operation_id is not None
    summary = control.get(outcome.refreshed_operation_id)
    # Outstanding once, completed never -- the pre-correction defect
    # independently computed both lists and concatenated them, so a
    # resumed child appeared in BOTH.
    assert summary.result["completed_children"] == 0
    assert summary.result["outstanding_children"] == 1
    assert summary.result["child_ids"] == ["child-resumed"]

    projection = stale_continuations(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    )
    assert len(projection) == 1
    assert projection[0]["effects"]["children_in_flight"] == ["child-resumed"]
    assert projection[0]["effects"]["children_completed"] == []

    # Settle execution 2: the child now appears ONCE, as completed.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_children SET state = 'completed', completed_at = ? "
            "WHERE session_id = ? AND child_id = 'child-resumed' "
            "AND execution = 2",
            (NOW, SESSION),
        )
    # A genuinely NEW admission cycle needs a genuinely NEW seat intent
    # revision, or the coalescing summary's own dedup key (keyed by
    # seat + revision, exactly like the burst test above) refuses to
    # remint over identical durable state -- a human input's hold/
    # acknowledge cycle is the ordinary way that revision moves.
    receipt = record_prompt_submitted(
        database, session_id=SESSION, prompt="unrelated note", events=events
    )
    assert receipt.operation_id is not None
    assert control.acknowledge(receipt.operation_id, session_id=SESSION) is True
    op2 = control.record(
        kind="children.completed",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        dedup_key="children.completed:hist-p8-2",
        result={"intent_revision": stale_rev},
    )
    assert op2 is not None

    with database.transaction() as connection:
        outcome2 = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=op2.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
            control=control,
        )
    assert outcome2.outcome == "stale"
    assert outcome2.refreshed_operation_id is not None
    summary2 = control.get(outcome2.refreshed_operation_id)
    assert summary2.result["completed_children"] == 1
    assert summary2.result["outstanding_children"] == 0
    assert summary2.result["child_ids"] == ["child-resumed"]

    projection_2 = stale_continuations(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    )
    latest = projection_2[0]
    assert latest["effects"]["children_in_flight"] == []
    assert latest["effects"]["children_completed"] == ["child-resumed"]

    # Replay: re-admitting the same now-superseded receipt a second
    # time over identical durable state is stable -- refused, no drift.
    with database.transaction() as connection:
        replay = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=op2.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
            control=control,
        )
    assert replay.outcome == "stale"
    assert replay.reason == "source packet already superseded"
    assert replay.refreshed_operation_id is None


def test_admit_continuation_control_ready_children_completed_stale_without_control(
    database: Database, events: EventStore, control: ControlOperations
) -> None:
    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    stale_rev = "another-stale-seat-revision-00000000000000000000000000000000"
    op = control.record(
        kind="children.completed",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        result={"replay_count": 3, "intent_revision": stale_rev},
    )
    assert op is not None
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=op.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "stale"
    assert outcome.refreshed_operation_id is None
    original = control.get(op.operation_id)
    assert original.state == "superseded"


def test_admit_continuation_control_ready_cancelled_only_seat_is_stale_without_remint(
    database: Database, events: EventStore, control: ControlOperations
) -> None:
    """Sol correction 07bc9554 C03: a ``children.*`` receipt separates
    the fact (the child rows, the receipt's own result) from the
    AUTHORITY to reactivate the lead -- a seat whose every assignment is
    cancelled gets no deliverable receipt, stamped or not, and no
    re-mint. The refusal names the non-continuable issue."""

    _admit_issue(database, "A", state="cancelled")
    _assign_issue(database, "asn-A", "A")
    op = control.record(
        kind="children.completed",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        result={"replay_count": 1},
    )
    assert op is not None
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=op.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
            control=control,
        )
    assert outcome.outcome == "stale"
    assert outcome.refreshed_operation_id is None
    assert "no continuable intent" in outcome.reason
    assert "A" in outcome.reason
    original = control.get(op.operation_id)
    assert original.state == "superseded"
    # No re-mint at all: exactly the one children.* row still exists.
    remaining = database.scalar(
        "SELECT COUNT(*) FROM control_operations WHERE kind = 'children.completed'"
    )
    assert int(remaining) == 1


def test_admit_continuation_control_ready_repeated_admission_cannot_refresh_a_cancelled_receipt(  # noqa: E501
    database: Database, events: EventStore, control: ControlOperations
) -> None:
    """Sol correction 07bc9554 C03 / 86cf9b6c C02: once a cancelled-only
    seat's receipt is superseded, a SECOND admission call on the same
    packet can never refresh it into deliverability -- it is no longer
    ``published``, so admission reports the terminal source (``stale``:
    "source packet already superseded") and writes nothing."""

    _admit_issue(database, "A", state="cancelled")
    _assign_issue(database, "asn-A", "A")
    op = control.record(
        kind="children.completed",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        result={"replay_count": 1},
    )
    assert op is not None
    with database.transaction() as connection:
        first = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=op.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
            control=control,
        )
    assert first.outcome == "stale"
    assert _event_count(database, STALE_SUPERSEDED_EVENT, op.operation_id) == 1

    with database.transaction() as connection:
        second = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=op.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
            control=control,
        )
    assert second.outcome == "stale"
    assert second.reason == "source packet already superseded"
    # Repeating admission never mints a second supersession event or a
    # refreshed receipt: the packet stays exactly where the first call
    # left it.
    assert _event_count(database, STALE_SUPERSEDED_EVENT, op.operation_id) == 1
    remaining = database.scalar(
        "SELECT COUNT(*) FROM control_operations WHERE kind = 'children.completed'"
    )
    assert int(remaining) == 1
    assert control.get(op.operation_id).state == "superseded"


def test_admit_continuation_control_ready_mixed_seat_still_delivers(
    database: Database, events: EventStore, control: ControlOperations
) -> None:
    """Sol correction 07bc9554 C03: a seat carrying one cancelled AND
    one still-continuable assignment still delivers a ``children.*``
    receipt -- the lead re-orients through work-context, which marks
    only the cancelled issue non-continuable."""

    _admit_issue(database, "A", state="cancelled")
    _admit_issue(database, "B", state="in_development")
    _assign_issue(database, "asn-A", "A")
    _assign_issue(database, "asn-B", "B")
    op = control.record(
        kind="children.completed",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        result={"replay_count": 1},
    )
    assert op is not None
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=op.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
            control=control,
        )
    assert outcome.outcome == "deliver"
    assert outcome.reason == "unstamped receipt"
    assert control.get(op.operation_id).state == "published"


def test_admit_continuation_unknown_kind_delivers(
    database: Database, events: EventStore
) -> None:
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind="SOMETHING_ELSE",
            packet_id="whatever",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "deliver"


# --- e2. admit_continuation: the unreconciled-input fence ---------------------


def test_admit_continuation_work_ready_current_held_when_unreconciled_input(
    database: Database, events: EventStore, wakes: LeadTerminalWakes
) -> None:
    """Correction 86cf9b6c C05: a native human prompt awaiting
    reconciliation fences a CURRENTLY-stamped wake too -- it is
    ``held``, not delivered, with a single ``continuation.held_
    unreconciled`` journal entry, and the wake stays ``pending``."""

    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    _seed_bound_cell(database)
    revision = work_ready_revision(
        database, project_key=PROJECT, session_id=SESSION, issue_ids=["A"]
    )
    wake = wakes.commit(
        TerminalWakeInput(
            project_key=PROJECT,
            issue_id="A",
            cell_id=CELL,
            session_id=UUID(SESSION),
            profile_alias="max-a",
            turn_key=f"work-ready:A#{revision[:16]}",
            kind="work_ready",
            reason="1 admitted issue(s) runnable now: A",
            intent_revision=revision,
        )
    )
    receipt = record_prompt_submitted(
        database, session_id=SESSION, prompt="stop retrying", events=events
    )
    assert receipt.kind == "human"
    assert receipt.operation_id is not None

    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=WORK_READY,
            packet_id=wake.wake_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "held"
    assert outcome.reason.startswith("native human input awaiting reconciliation")
    assert receipt.operation_id in outcome.reason
    assert _event_count(database, HELD_UNRECONCILED_EVENT, wake.wake_id) == 1
    row = database.execute(
        "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?", (wake.wake_id,)
    ).fetchone()
    assert str(row["state"]) == "pending"

    # Repeating admission journals no second event.
    with database.transaction() as connection:
        outcome2 = admit_continuation(
            connection,
            events=events,
            kind=WORK_READY,
            packet_id=wake.wake_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome2.outcome == "held"
    assert _event_count(database, HELD_UNRECONCILED_EVENT, wake.wake_id) == 1


def test_admit_continuation_readiness_wakes_deliver_under_unreconciled_input(
    database: Database, events: EventStore, wakes: LeadTerminalWakes
) -> None:
    """INFRA-467: the unreconciled-input fence lets exactly the three
    decision-record wake kinds through -- ``decision_resolved``,
    ``coordinator_action`` and ``operator_instruction`` -- because each
    carries no authority to start work and names no work.

    The live shape this reproduces (cell fcf9f909, 2026-09-22): one
    native prompt recorded at 06:04:07Z stayed ``published`` for nine
    hours while the lead sat idle, and every ``coordinator_action`` /
    ``decision_resolved`` wake minted for that session in between was
    held here -- six of them. What the fence cost was the seat's
    notification: nothing outside the seat could see it was fenced
    (``dashboard_sources`` does not treat ``lead_input.received`` as
    attention-worthy, and ``continuation_fenced`` reads authenticate the
    calling session), so nobody ran the clearing command that existed.

    ``operator_instruction`` is the most human-authoritative wake in
    ``lead_wakes.WAKE_KINDS`` and satisfies the property outright: its
    wake carries the ``instruction:<op8>`` sentinel because a
    project-level instruction names no Linear issue at all. Every wake
    below is committed through the real ``LeadTerminalWakes.commit``
    against the same fenced seat, so the only thing that separates them
    is the wake kind."""

    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    # A still-offerable epoch on a second issue: the fence's own subject.
    _admit_issue(database, "B")
    _assign_issue(database, "asn-B", "B", state="published")
    _seed_bound_cell(database)

    def _commit(kind: str, turn_key: str, reason: str, issue_id: str = "A") -> str:
        return wakes.commit(
            TerminalWakeInput(
                project_key=PROJECT,
                issue_id=issue_id,
                cell_id=CELL,
                session_id=UUID(SESSION),
                profile_alias="max-a",
                turn_key=turn_key,
                kind=kind,
                reason=reason,
            )
        ).wake_id

    # Live turn-key shapes: ``decision:`` plus the FULL decision uuid for
    # a resolution, the BARE decision uuid for a coordinator action
    # (``lead_wakes.commit_coordinator_action_in``).
    decision_wake = _commit(
        "decision_resolved",
        "decision:ef1e4d75-fdd9-4fb3-841a-432199e1072d",
        "decision ef1e4d75-fdd9-4fb3-841a-432199e1072d resolved approved: "
        "option 1: integrate on the founder shape first",
    )
    coordinator_wake = _commit(
        "coordinator_action",
        "2c2acc84-f0a4-4779-83ef-38b4006f8e00",
        "merger blocked on A (fable_ready-a-426da1727360): graph_blocked "
        "-- decision 2c2acc84 awaiting coordinator action",
    )
    # INFRA-250's wake, with the sentinel issue id a project-level
    # instruction actually carries (``remote.orchestrator_instructions``).
    instruction_wake = _commit(
        "operator_instruction",
        "operator-instruction:4b1f0c72",
        "operator instruction 4b1f0c72 for demo -> orchestrator lead",
        issue_id="instruction:4b1f0c72",
    )
    revision = work_ready_revision(
        database, project_key=PROJECT, session_id=SESSION, issue_ids=["A"]
    )
    work_wake = wakes.commit(
        TerminalWakeInput(
            project_key=PROJECT,
            issue_id="A",
            cell_id=CELL,
            session_id=UUID(SESSION),
            profile_alias="max-a",
            turn_key=f"work-ready:A#{revision[:16]}",
            kind="work_ready",
            reason="1 admitted issue(s) runnable now: A",
            intent_revision=revision,
        )
    ).wake_id

    receipt = record_prompt_submitted(
        database, session_id=SESSION, prompt="hold off on INFRA-9", events=events
    )
    assert receipt.operation_id is not None
    assert unreconciled_inputs(database._connection, SESSION) == (
        receipt.operation_id,
    )

    def _admit(wake_id: str) -> object:
        with database.transaction() as connection:
            return admit_continuation(
                connection,
                events=events,
                kind=WORK_READY,
                packet_id=wake_id,
                project_key=PROJECT,
                cell_id=CELL,
                session_id=SESSION,
            )

    for wake_id in (decision_wake, coordinator_wake, instruction_wake):
        outcome = _admit(wake_id)
        assert outcome.outcome == "deliver"
        assert _event_count(database, HELD_UNRECONCILED_EVENT, wake_id) == 0
    # The set is the property, not the enumeration: a turn-boundary
    # signal about the seat's OWN work stays fenced even though it, too,
    # names no work to start.
    handoff_wake = _commit(
        "handoff_required", "handoff:A#1", "handoff required for A"
    )
    handoff = _admit(handoff_wake)
    assert handoff.outcome == "held"
    assert _event_count(database, HELD_UNRECONCILED_EVENT, handoff_wake) == 1

    # The work-authority wake is still fenced, and the assignment packet
    # -- the authority correction 393f72d5 C05-A is actually about --
    # with it.
    held = _admit(work_wake)
    assert held.outcome == "held"
    assert held.reason.startswith("native human input awaiting reconciliation")
    assert _event_count(database, HELD_UNRECONCILED_EVENT, work_wake) == 1
    with database.transaction() as connection:
        assignment = admit_continuation(
            connection,
            events=events,
            kind=ASSIGNMENT_READY,
            packet_id="asn-B",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert assignment.outcome == "held"
    assert _event_count(database, HELD_UNRECONCILED_EVENT, "asn-B") == 1


def test_admit_continuation_terminal_boundary_kinds_stay_fenced_under_unreconciled_input(  # noqa: E501
    database: Database, events: EventStore, wakes: LeadTerminalWakes
) -> None:
    """INFRA-489 (review finding on 0157e7fc): ``DECISION_RECORD_WAKE_
    KINDS`` is an ADMITTED set -- every ``lead_terminal_wakes.kind`` NOT
    in it stays fenced -- so an exemption list with no negative cases is
    how the next kind leaks across. ``completed``, ``provider_capped``
    and ``blocked`` are turn-boundary signals about the seat's own work,
    exactly like ``handoff_required`` (already covered above): each
    names no NEW work, yet each still carries the CURRENT turn's own
    conclusion, which is precisely what the fence must hold back from an
    idle seat until it has reconciled the newer human input."""

    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    _seed_bound_cell(database)
    receipt = record_prompt_submitted(
        database, session_id=SESSION, prompt="wait, hold on", events=events
    )
    assert receipt.operation_id is not None

    for index, kind in enumerate(("completed", "provider_capped", "blocked")):
        wake = wakes.commit(
            TerminalWakeInput(
                project_key=PROJECT,
                issue_id="A",
                cell_id=CELL,
                session_id=UUID(SESSION),
                profile_alias="max-a",
                turn_key=f"{kind}:A#{index}",
                kind=kind,
                reason=f"turn ended: {kind}",
            )
        )
        with database.transaction() as connection:
            outcome = admit_continuation(
                connection,
                events=events,
                kind=WORK_READY,
                packet_id=wake.wake_id,
                project_key=PROJECT,
                cell_id=CELL,
                session_id=SESSION,
            )
        assert outcome.outcome == "held", kind
        assert outcome.reason.startswith(
            "native human input awaiting reconciliation"
        ), kind
        assert _event_count(database, HELD_UNRECONCILED_EVENT, wake.wake_id) == 1
        row = database.execute(
            "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
            (wake.wake_id,),
        ).fetchone()
        assert str(row["state"]) == "pending", kind


def test_admit_continuation_children_completed_current_held_when_unreconciled(
    database: Database, events: EventStore, control: ControlOperations
) -> None:
    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    _seed_bound_cell(database)
    current = seat_intent(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    ).revision
    op = control.record(
        kind="children.completed",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        result={"replay_count": 1, "intent_revision": current},
    )
    assert op is not None
    record_prompt_submitted(
        database, session_id=SESSION, prompt="hold on", events=events
    )

    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=op.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
            control=control,
        )
    assert outcome.outcome == "held"
    # No supersede, no re-mint: the receipt is untouched and still the
    # only children.completed row.
    assert control.get(op.operation_id).state == "published"
    remaining = database.scalar(
        "SELECT COUNT(*) FROM control_operations WHERE kind = 'children.completed'"
    )
    assert int(remaining) == 1


def test_admit_continuation_children_completed_stale_held_when_unreconciled(
    database: Database, events: EventStore, control: ControlOperations
) -> None:
    """A STALE receipt is fenced identically to a current one -- the
    unreconciled human input is checked before staleness, so a stale
    receipt under the fence is held, never superseded or re-minted."""

    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    _seed_bound_cell(database)
    stale_rev = "stale-under-fence-00000000000000000000000000000000000000000"
    op = control.record(
        kind="children.completed",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        result={"replay_count": 1, "intent_revision": stale_rev},
    )
    assert op is not None
    record_prompt_submitted(
        database, session_id=SESSION, prompt="hold on again", events=events
    )

    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=op.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
            control=control,
        )
    assert outcome.outcome == "held"
    assert control.get(op.operation_id).state == "published"
    remaining = database.scalar(
        "SELECT COUNT(*) FROM control_operations WHERE kind = 'children.completed'"
    )
    assert int(remaining) == 1


def test_admit_continuation_terminal_source_precedes_the_unreconciled_fence(
    database: Database, events: EventStore
) -> None:
    """A missing/terminal source packet is refused BEFORE the fence is
    even consulted -- correction 86cf9b6c C02's terminal-source check
    runs first for every gated kind."""

    _seed_bound_cell(database)
    record_prompt_submitted(
        database, session_id=SESSION, prompt="irrelevant to this check", events=events
    )
    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=WORK_READY,
            packet_id="ghost-wake",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "stale"
    assert outcome.reason == "source packet missing"

    with database.transaction() as connection:
        outcome2 = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id="ghost-op",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome2.outcome == "stale"
    assert outcome2.reason == "source packet missing"


def test_admit_continuation_unreconciled_fence_lifts_after_acknowledge(
    database: Database, events: EventStore, control: ControlOperations
) -> None:
    """Reconciliation = acknowledging the ``lead_input.received`` op
    (``ControlOperations.acknowledge``). Once lifted: a stale receipt
    supersedes and re-mints (the seat is still continuable), and a
    current receipt delivers."""

    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    _seed_bound_cell(database)
    stale_rev = "stale-before-ack-000000000000000000000000000000000000000000"
    stale_op = control.record(
        kind="children.completed",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        dedup_key="children.completed:stale-case",
        result={"replay_count": 1, "intent_revision": stale_rev},
    )
    assert stale_op is not None
    receipt = record_prompt_submitted(
        database, session_id=SESSION, prompt="use a different approach", events=events
    )
    assert receipt.operation_id is not None

    # Fenced while the input op is still published.
    with database.transaction() as connection:
        fenced = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=stale_op.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
            control=control,
        )
    assert fenced.outcome == "held"
    assert control.get(stale_op.operation_id).state == "published"

    # Reconciliation lifts the fence.
    assert control.acknowledge(receipt.operation_id, session_id=SESSION) is True
    assert unreconciled_inputs(database._connection, SESSION) == ()

    current = seat_intent(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    ).revision
    with database.transaction() as connection:
        after_ack = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=stale_op.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
            control=control,
        )
    assert after_ack.outcome == "stale"
    assert after_ack.refreshed_operation_id is not None
    assert control.get(stale_op.operation_id).state == "superseded"
    refreshed = control.get(after_ack.refreshed_operation_id)
    assert refreshed.state == "published"
    assert refreshed.result["intent_revision"] == current

    # A current-stamped receipt delivers once the fence is lifted.
    current_op = control.record(
        kind="children.completed",
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        dedup_key="children.completed:current-case",
        result={"replay_count": 2, "intent_revision": current},
    )
    assert current_op is not None
    with database.transaction() as connection:
        deliver = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=current_op.operation_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
            control=control,
        )
    assert deliver.outcome == "deliver"


def test_admit_continuation_coalesces_a_stale_children_burst_after_the_hold_clears(
    database: Database, events: EventStore, control: ControlOperations
) -> None:
    """INFRA-340: the September 07:20:10 shape -- seven older
    ``children.completed`` receipts held behind an unreconciled human
    input, released together once it is acknowledged. The old
    behavior reminted every stale receipt individually (seven refreshed
    receipts, eight ready notifications counting the D1 assignment).
    The fix mints exactly ONE current ``children.completed`` summary,
    supersedes the other six with no further remint (each still
    journals its own audit event), the D1 assignment still publishes
    on its own, and replaying the refresh afterwards publishes
    nothing new."""

    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    _admit_issue(database, "D1")
    _assign_issue(database, "asn-D1", "D1", state="published")
    _seed_bound_cell(database)
    _seed_children(
        database,
        SESSION,
        tuple((f"child-{index}", "completed") for index in range(7)),
    )

    stale_rev = "stale-burst-rev-00000000000000000000000000000000000000000"
    stale_ops = [
        control.record(
            kind="children.completed",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
            dedup_key=f"children.completed:hist-{index}",
            result={"replay_count": index, "intent_revision": stale_rev},
        )
        for index in range(7)
    ]
    assert all(op is not None for op in stale_ops)
    stale_ids = sorted(str(op.operation_id) for op in stale_ops)

    receipt = record_prompt_submitted(
        database, session_id=SESSION, prompt="hold everything", events=events
    )
    assert receipt.operation_id is not None

    # Every one of the eight (seven receipts + the D1 assignment) is
    # held while the human input is unreconciled -- nothing superseded,
    # nothing re-minted, nothing published early.
    for operation_id in stale_ids:
        with database.transaction() as connection:
            held = admit_continuation(
                connection,
                events=events,
                kind=CONTROL_READY,
                packet_id=operation_id,
                project_key=PROJECT,
                cell_id=CELL,
                session_id=SESSION,
                control=control,
            )
        assert held.outcome == "held"
    with database.transaction() as connection:
        assignment_held = admit_continuation(
            connection,
            events=events,
            kind=ASSIGNMENT_READY,
            packet_id="asn-D1",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert assignment_held.outcome == "held"

    # Clearing the hold: reconcile the human input.
    assert control.acknowledge(receipt.operation_id, session_id=SESSION) is True
    assert unreconciled_inputs(database._connection, SESSION) == ()
    current = seat_intent(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    ).revision
    assert current != stale_rev

    outcomes = []
    for operation_id in stale_ids:
        with database.transaction() as connection:
            outcome = admit_continuation(
                connection,
                events=events,
                kind=CONTROL_READY,
                packet_id=operation_id,
                project_key=PROJECT,
                cell_id=CELL,
                session_id=SESSION,
                control=control,
            )
        outcomes.append(outcome)

    # Exactly one call minted the summary; every other call in the same
    # sweep found its own row already superseded and wrote nothing new.
    refreshed_ids = {
        outcome.refreshed_operation_id
        for outcome in outcomes
        if outcome.refreshed_operation_id is not None
    }
    assert len(refreshed_ids) == 1
    summary_id = next(iter(refreshed_ids))
    assert all(outcome.outcome == "stale" for outcome in outcomes)

    # Every original receipt is superseded -- audit preserved, never
    # erased -- and each journaled its own supersession event.
    for operation_id in stale_ids:
        assert control.get(operation_id).state == "superseded"
        assert _event_count(database, STALE_SUPERSEDED_EVENT, operation_id) == 1

    # Exactly one current, actionable summary -- never a burst.
    summary = control.get(summary_id)
    assert summary.kind == "children.completed"
    assert summary.state == "published"
    assert summary.result["completed_children"] == 7
    assert summary.result["outstanding_children"] == 0
    assert summary.result["child_ids"] == [f"child-{index}" for index in range(7)]
    assert summary.result["intent_revision"] == current
    assert summary.result["refreshed_from"] == stale_ids
    published_children_completed = database.scalar(
        "SELECT COUNT(*) FROM control_operations WHERE kind = 'children.completed' "
        "AND state = 'published'"
    )
    assert int(published_children_completed) == 1

    # The D1 assignment publishes on its own once the fence lifts --
    # this coalescing never touches ASSIGNMENT_READY delivery.
    with database.transaction() as connection:
        assignment_delivered = admit_continuation(
            connection,
            events=events,
            kind=ASSIGNMENT_READY,
            packet_id="asn-D1",
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert assignment_delivered.outcome == "deliver"

    # Replaying the refresh (the tick runs again over identical durable
    # state) publishes nothing new: the superseded rows stay terminal,
    # and the summary itself -- now current -- simply delivers.
    for operation_id in stale_ids:
        with database.transaction() as connection:
            replay = admit_continuation(
                connection,
                events=events,
                kind=CONTROL_READY,
                packet_id=operation_id,
                project_key=PROJECT,
                cell_id=CELL,
                session_id=SESSION,
                control=control,
            )
        assert replay.outcome == "stale"
        assert replay.reason == "source packet already superseded"
        assert replay.refreshed_operation_id is None
    with database.transaction() as connection:
        summary_replay = admit_continuation(
            connection,
            events=events,
            kind=CONTROL_READY,
            packet_id=summary_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
            control=control,
        )
    assert summary_replay.outcome == "deliver"
    assert summary_replay.reason == "current"
    total_children_completed = database.scalar(
        "SELECT COUNT(*) FROM control_operations WHERE kind = 'children.completed'"
    )
    assert int(total_children_completed) == 8  # 7 superseded + 1 summary, never more
    for operation_id in stale_ids:
        assert _event_count(database, STALE_SUPERSEDED_EVENT, operation_id) == 1


def test_unreconciled_inputs_lists_ids_in_order(
    database: Database, events: EventStore
) -> None:
    _seed_bound_cell(database)
    first = record_prompt_submitted(
        database, session_id=SESSION, prompt="first correction", events=events
    )
    second = record_prompt_submitted(
        database, session_id=SESSION, prompt="second correction", events=events
    )
    assert first.operation_id is not None
    assert second.operation_id is not None
    with database.transaction() as connection:
        ids = unreconciled_inputs(connection, SESSION)
    assert ids == (first.operation_id, second.operation_id)


# --- f. stale_continuations ---------------------------------------------------


def test_stale_continuations_projects_the_seats_effects(
    database: Database, events: EventStore, wakes: LeadTerminalWakes
) -> None:
    _admit_issue(database, "A")
    _assign_issue(database, "asn-A", "A")
    wake = wakes.commit(
        TerminalWakeInput(
            project_key=PROJECT,
            issue_id="A",
            cell_id=CELL,
            session_id=UUID(SESSION),
            profile_alias="max-a",
            turn_key="work-ready:A#old",
            kind="work_ready",
            reason="1 admitted issue(s) runnable now: A",
            intent_revision="old-revision",
        )
    )
    _seed_children(
        database, SESSION, (("child-started", "started"), ("child-done", "completed"))
    )
    _seed_lease(database, "lease-A", "A", submitted_candidate_sha="deadbeefcafe")

    with database.transaction() as connection:
        outcome = admit_continuation(
            connection,
            events=events,
            kind=WORK_READY,
            packet_id=wake.wake_id,
            project_key=PROJECT,
            cell_id=CELL,
            session_id=SESSION,
        )
    assert outcome.outcome == "stale"

    total_before = database._connection.total_changes
    projection = stale_continuations(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    )
    assert database._connection.total_changes == total_before

    assert len(projection) == 1
    entry = projection[0]
    assert entry["issues"][0]["issue_id"] == "A"
    assert entry["issues"][0]["submitted_candidate_sha"] == "deadbeefcafe"
    assert entry["effects"]["children_in_flight"] == ["child-started"]
    assert entry["effects"]["children_completed"] == ["child-done"]
    assert entry["effects"]["undone"] == []

    # A different seat's event never shows up in this seat's projection.
    other = stale_continuations(
        database, project_key=PROJECT, cell_id="cell-other", session_id=SESSION
    )
    assert other == []


def test_stale_continuations_limit_is_respected(
    database: Database, events: EventStore, wakes: LeadTerminalWakes
) -> None:
    for index in range(3):
        issue_id = f"A{index}"
        _admit_issue(database, issue_id)
        _assign_issue(database, f"asn-{issue_id}", issue_id)
        wake = wakes.commit(
            TerminalWakeInput(
                project_key=PROJECT,
                issue_id=issue_id,
                cell_id=CELL,
                session_id=UUID(SESSION),
                profile_alias="max-a",
                turn_key=f"work-ready:{issue_id}#old{index}",
                kind="work_ready",
                reason="runnable",
                intent_revision=f"stale-{index}",
            )
        )
        with database.transaction() as connection:
            admit_continuation(
                connection,
                events=events,
                kind=WORK_READY,
                packet_id=wake.wake_id,
                project_key=PROJECT,
                cell_id=CELL,
                session_id=SESSION,
            )

    projection = stale_continuations(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION, limit=2
    )
    assert len(projection) == 2


# --- human_origins / latest_human_origin / newer_human_origins / --------
# --- directive_origin (Sol correction dac20966) --------------------------


def _native_origin_event(
    database: Database,
    events: EventStore,
    *,
    session_id: str = SESSION,
    occurred_at: str,
    prompt_sha256: str = "deadbeef",
) -> str:
    """A ``lead_prompt.submitted`` event with an explicitly controlled
    ``occurred_at`` -- so ordering across the native and decision
    streams is deterministic, not wall-clock luck."""

    with database.transaction() as connection:
        record = events.append(
            connection,
            EventInput(
                event_type=HUMAN_INPUT_EVENT,
                aggregate_type="lead_session",
                aggregate_id=session_id,
                payload={"prompt_sha256": prompt_sha256, "length": 12},
                occurred_at=occurred_at,
            ),
        )
    return str(record.event_id)


def _decision_origin_row(
    database: Database,
    *,
    decision_id: str,
    project_key: str = PROJECT,
    cell_id: str = CELL,
    session_id: str = SESSION,
    status: str = "approved",
    applied_at: str | None,
) -> None:
    """A bare ``operator_decisions`` row with an explicit ``status`` and
    ``applied_at`` -- inserted directly (not through the real API,
    which never lets ``applied_at`` be NULL for an approved row) so the
    defensive ``applied_at IS NOT NULL`` filter itself is exercised."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO operator_decisions("
            "decision_id, issue_id, project_key, cell_id, session_id, "
            "actor, choice, status, recorded_at, applied_at) VALUES "
            "(?, 'A', ?, ?, ?, 'operator', 'a choice', ?, ?, ?)",
            (
                decision_id,
                project_key,
                cell_id,
                session_id,
                status,
                NOW,
                applied_at,
            ),
        )


def test_human_origins_orders_natives_and_decisions_on_the_shared_axis(
    database: Database, events: EventStore
) -> None:
    event_1 = _native_origin_event(
        database, events, occurred_at="2026-09-09T12:00:00+00:00"
    )
    _decision_origin_row(
        database,
        decision_id="decision-mid",
        applied_at="2026-09-09T12:30:00+00:00",
    )
    event_3 = _native_origin_event(
        database, events, occurred_at="2026-09-09T13:00:00+00:00"
    )

    origins = human_origins(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    )

    assert [origin.identity for origin in origins] == [
        event_1,
        "decision-mid",
        event_3,
    ]
    assert [origin.kind for origin in origins] == ["native", "decision", "native"]


def test_human_origins_ties_broken_by_sequence_for_natives(
    database: Database, events: EventStore
) -> None:
    """Two native prompts recorded with the identical ``occurred_at``
    are still ordered -- by ``events.sequence`` (insertion order), the
    tie-breaker :class:`HumanOrigin` carries for exactly this case."""

    same_stamp = "2026-09-09T12:00:00+00:00"
    first = _native_origin_event(database, events, occurred_at=same_stamp)
    second = _native_origin_event(database, events, occurred_at=same_stamp)

    origins = human_origins(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    )

    assert [origin.identity for origin in origins] == [first, second]
    assert origins[0].sequence < origins[1].sequence


def test_human_origins_excludes_a_decision_with_null_applied_at(
    database: Database, events: EventStore
) -> None:
    _native_origin_event(database, events, occurred_at="2026-09-09T12:00:00+00:00")
    _decision_origin_row(
        database,
        decision_id="decision-unapplied",
        status="approved",
        applied_at=None,
    )

    origins = human_origins(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    )

    assert "decision-unapplied" not in [origin.identity for origin in origins]


def test_human_origins_excludes_a_pending_decision(
    database: Database, events: EventStore
) -> None:
    _decision_origin_row(
        database,
        decision_id="decision-pending",
        status="pending",
        applied_at=None,
    )

    origins = human_origins(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    )

    assert origins == ()


def test_human_origins_decision_excludes_other_sessions_cells_and_projects(
    database: Database, events: EventStore
) -> None:
    _decision_origin_row(
        database,
        decision_id="decision-other-session",
        session_id="99999999-9999-4999-8999-999999999999",
        applied_at="2026-09-09T12:00:00+00:00",
    )
    _decision_origin_row(
        database,
        decision_id="decision-other-cell",
        cell_id="cell-other",
        applied_at="2026-09-09T12:00:00+00:00",
    )
    _decision_origin_row(
        database,
        decision_id="decision-other-project",
        project_key="other-project",
        applied_at="2026-09-09T12:00:00+00:00",
    )

    origins = human_origins(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    )

    assert origins == ()


def test_human_origins_native_scoped_by_session_alone(
    database: Database, events: EventStore
) -> None:
    """A native prompt is keyed purely by ``aggregate_id`` (the session)
    -- unlike a decision, it carries no ``project_key``/``cell_id``
    columns of its own to filter on."""

    other_session = "99999999-9999-4999-8999-999999999999"
    _native_origin_event(
        database, events, session_id=other_session, occurred_at=NOW
    )

    origins = human_origins(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    )
    assert origins == ()

    other_origins = human_origins(
        database, project_key=PROJECT, cell_id=CELL, session_id=other_session
    )
    assert len(other_origins) == 1


def test_latest_human_origin_returns_none_then_the_newest(
    database: Database, events: EventStore
) -> None:
    assert (
        latest_human_origin(
            database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
        )
        is None
    )

    _native_origin_event(database, events, occurred_at="2026-09-09T12:00:00+00:00")
    _decision_origin_row(
        database,
        decision_id="decision-latest",
        applied_at="2026-09-09T13:00:00+00:00",
    )

    latest = latest_human_origin(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    )
    assert latest is not None
    assert latest.identity == "decision-latest"
    assert latest.kind == "decision"


def test_newer_human_origins_excludes_the_origin_itself(
    database: Database, events: EventStore
) -> None:
    event_1 = _native_origin_event(
        database, events, occurred_at="2026-09-09T12:00:00+00:00"
    )
    _decision_origin_row(
        database,
        decision_id="decision-mid",
        applied_at="2026-09-09T12:30:00+00:00",
    )
    event_3 = _native_origin_event(
        database, events, occurred_at="2026-09-09T13:00:00+00:00"
    )

    all_origins = human_origins(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    )
    middle = next(o for o in all_origins if o.identity == "decision-mid")
    newest = next(o for o in all_origins if o.identity == event_3)

    newer_than_middle = newer_human_origins(
        database,
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        than=middle,
    )
    assert [o.identity for o in newer_than_middle] == [event_3]
    assert middle.identity not in [o.identity for o in newer_than_middle]

    # The newest origin has nothing newer than itself -- and is never
    # reported as newer than itself.
    newer_than_newest = newer_human_origins(
        database,
        project_key=PROJECT,
        cell_id=CELL,
        session_id=SESSION,
        than=newest,
    )
    assert newer_than_newest == ()
    assert event_1  # the oldest origin, unused beyond seeding order


def test_directive_origin_reports_native_decision_and_none(
    database: Database, events: EventStore
) -> None:
    assert directive_origin(database, "no-such-successor") is None

    native_event = _native_origin_event(
        database, events, occurred_at="2026-09-09T12:00:00+00:00"
    )
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="assignment.superseded_with_correction",
                aggregate_type="lead_assignment",
                aggregate_id="predecessor-native",
                payload={
                    "successor_assignment_id": "successor-native",
                    "operator_decision_id": None,
                    "native_input_event_id": native_event,
                },
            ),
        )

    native_sequence = int(
        database.execute(
            "SELECT sequence FROM events WHERE event_id = ?", (native_event,)
        ).fetchone()["sequence"]
    )
    origin = directive_origin(database, "successor-native")
    assert origin == HumanOrigin(
        "native",
        native_event,
        "2026-09-09T12:00:00+00:00",
        native_sequence,
    )
    assert origin is not None and origin.kind == "native"

    _decision_origin_row(
        database,
        decision_id="decision-establishes",
        applied_at="2026-09-09T13:00:00+00:00",
    )
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="assignment.superseded_with_correction",
                aggregate_type="lead_assignment",
                aggregate_id="predecessor-decision",
                payload={
                    "successor_assignment_id": "successor-decision",
                    "operator_decision_id": "decision-establishes",
                    "native_input_event_id": None,
                },
            ),
        )

    decision_origin = directive_origin(database, "successor-decision")
    assert decision_origin == HumanOrigin(
        "decision", "decision-establishes", "2026-09-09T13:00:00+00:00", 0
    )


# --- INFRA-345: current-human projection excludes durably reclassified ---
# --- lead_prompt.submitted occurrences (latest_human_input/human_origins) -


def _reclassify(
    database: Database,
    events: EventStore,
    *,
    reclassified_event_id: str,
    session_id: str = SESSION,
    operation_id: str = "op-reclassify",
    occurred_at: str | None = None,
) -> None:
    """The exact durable shape ``native_intent.reconcile_child_notifications``
    journals when it proves a ``lead_prompt.submitted`` row generated: a
    ``lead_prompt.child_notification`` event whose payload names the
    original row's ``event_id`` in ``reclassified_from.event_id``
    (inserted directly here, mirroring ``_record_human_input`` above,
    to test ``intent_revision`` in isolation from the reconciliation
    boundary)."""

    payload: dict[str, object] = {
        "cell_id": CELL,
        "project_key": PROJECT,
        "tasks": [{"task_id": "t1", "status": "completed"}],
        "provenance": "transcript",
        "disposition": "generated_notice",
        "reclassified_from": {
            "event_id": reclassified_event_id,
            "operation_id": operation_id,
        },
        "transcript_occurrence": [0, "deadbeef"],
    }
    kwargs: dict[str, object] = {}
    if occurred_at is not None:
        kwargs["occurred_at"] = occurred_at
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type=CHILD_NOTIFICATION_EVENT,
                aggregate_type="lead_session",
                aggregate_id=session_id,
                payload=payload,
                **kwargs,
            ),
        )


def _untraced_child_notification(
    database: Database, events: EventStore, *, session_id: str = SESSION
) -> None:
    """A hook-time-trusted child-notification receipt -- classified
    directly at ``UserPromptSubmit`` time, never through reconciliation
    -- so its payload carries no ``reclassified_from`` at all. Proves
    such a receipt excludes nothing from the current-human projection."""

    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type=CHILD_NOTIFICATION_EVENT,
                aggregate_type="lead_session",
                aggregate_id=session_id,
                payload={
                    "cell_id": CELL,
                    "project_key": PROJECT,
                    "tasks": [{"task_id": "t1", "status": "completed"}],
                    "provenance": "hook",
                },
            ),
        )


def test_latest_human_input_excludes_the_reclassified_occurrence(
    database: Database, events: EventStore
) -> None:
    genuine = _record_human_input(database, events)
    generated = _record_human_input(database, events)
    assert latest_human_input(database, SESSION)["event_id"] == generated

    _reclassify(database, events, reclassified_event_id=generated)

    current = latest_human_input(database, SESSION)
    assert current is not None
    assert current["event_id"] == genuine


def test_latest_human_input_none_when_the_only_input_is_reclassified(
    database: Database, events: EventStore
) -> None:
    only = _record_human_input(database, events)
    _reclassify(database, events, reclassified_event_id=only)

    assert latest_human_input(database, SESSION) is None


def test_latest_human_input_genuine_inputs_remain_current_untouched(
    database: Database, events: EventStore
) -> None:
    """No reclassification anywhere -- every genuine human input is
    still reported exactly as before INFRA-345."""

    _record_human_input(database, events)
    newest = _record_human_input(database, events)

    current = latest_human_input(database, SESSION)
    assert current is not None
    assert current["event_id"] == newest


def test_latest_human_input_same_text_distinct_occurrence_stays_current(
    database: Database, events: EventStore
) -> None:
    """Exclusion is occurrence-keyed, never text-keyed: two submissions
    sharing the identical ``prompt_sha256`` are still two distinct
    ``event_id`` occurrences, and reclassifying the NEWER one must
    never fall back to treating the older, textually-identical, still-
    genuine row as excluded too."""

    older_genuine = _record_human_input(database, events)
    newer_generated = _record_human_input(database, events)
    assert older_genuine != newer_generated

    _reclassify(database, events, reclassified_event_id=newer_generated)

    current = latest_human_input(database, SESSION)
    assert current is not None
    assert current["event_id"] == older_genuine


def test_latest_human_input_untraced_child_notification_excludes_nothing(
    database: Database, events: EventStore
) -> None:
    genuine = _record_human_input(database, events)
    _untraced_child_notification(database, events)

    current = latest_human_input(database, SESSION)
    assert current is not None
    assert current["event_id"] == genuine


def test_human_origins_excludes_the_reclassified_native_occurrence(
    database: Database, events: EventStore
) -> None:
    genuine = _native_origin_event(
        database, events, occurred_at="2026-09-09T12:00:00+00:00"
    )
    generated = _native_origin_event(
        database, events, occurred_at="2026-09-09T13:00:00+00:00"
    )
    _reclassify(database, events, reclassified_event_id=generated)

    origins = human_origins(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    )
    assert [origin.identity for origin in origins] == [genuine]


def test_human_origins_same_text_distinct_occurrence_stays_current(
    database: Database, events: EventStore
) -> None:
    older_genuine = _native_origin_event(
        database,
        events,
        occurred_at="2026-09-09T12:00:00+00:00",
        prompt_sha256="samesame",
    )
    newer_generated = _native_origin_event(
        database,
        events,
        occurred_at="2026-09-09T13:00:00+00:00",
        prompt_sha256="samesame",
    )
    _reclassify(database, events, reclassified_event_id=newer_generated)

    origins = human_origins(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    )
    assert [origin.identity for origin in origins] == [older_genuine]


def test_human_origins_untraced_child_notification_excludes_nothing(
    database: Database, events: EventStore
) -> None:
    genuine = _native_origin_event(database, events, occurred_at=NOW)
    _untraced_child_notification(database, events)

    origins = human_origins(
        database, project_key=PROJECT, cell_id=CELL, session_id=SESSION
    )
    assert [origin.identity for origin in origins] == [genuine]


def test_human_origins_reclassification_scoped_to_its_own_session(
    database: Database, events: EventStore
) -> None:
    """A ``lead_prompt.child_notification`` naming an event_id belonging
    to a DIFFERENT session's row must never exclude that other
    session's genuine input -- the projection is scoped by
    ``aggregate_id`` on both sides of the exclusion, matching every
    other predicate in this module."""

    other_session = "99999999-9999-4999-8999-999999999999"
    other_genuine = _native_origin_event(
        database, events, session_id=other_session, occurred_at=NOW
    )
    # A same-shaped reclassification recorded against THIS session
    # names the OTHER session's event_id -- it must not reach across.
    _reclassify(
        database,
        events,
        reclassified_event_id=other_genuine,
        session_id=SESSION,
    )

    other_origins = human_origins(
        database, project_key=PROJECT, cell_id=CELL, session_id=other_session
    )
    assert [origin.identity for origin in other_origins] == [other_genuine]
