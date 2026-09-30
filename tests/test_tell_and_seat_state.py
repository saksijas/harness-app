"""INFRA-546: ``tell`` and ``seat-state`` against a real migrated schema.

``tell`` is an ergonomic wrapper around the exact same durable
``coordinator.instruction`` control-operation packet ``lead-instruct``
already creates (see ``cli._lead_instruct``); these tests prove the
wrapper's own additions -- seat-alias resolution, replay-is-a-no-op
dedup, a long multi-line body stored intact, and refusal with zero
writes on an unknown or ambiguous seat -- without re-proving the
delivery/ack mechanism ``tests/test_lead_binding_heal.py`` already
covers end to end.

``seat-state`` is pure read: every fixture asserts the row counts (and,
for the two identity refusals, that NOTHING changed) before and after.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from tests.test_cli import base_arguments, invoke
from tests.test_explain import STAMP, _admit, _cell, _claim

#: Turn-journal instants for the fixtures: T1 < T2 < T3.
T1 = "2026-09-25T09:35:54+00:00"
T2 = "2026-09-25T09:40:10+00:00"
T3 = "2026-09-25T09:45:00+00:00"

OTHER = "other"


def _lead_children(db: Database, session_id: str, child_id: str, state: str) -> None:
    db.execute(
        "INSERT INTO lead_children(session_id, child_id, state, started_at, "
        "completed_at) VALUES (?, ?, ?, ?, ?)",
        (
            session_id,
            child_id,
            state,
            STAMP,
            STAMP if state == "completed" else None,
        ),
    )


def _turn(db: Database, session_id: str, event_type: str, at: str) -> None:
    """One turn-journal record (``lead_turn.stopped`` or a
    ``lead_prompt.submitted`` turn start) for ``session_id`` -- the rows
    ``lead_wakes.seat_is_idle`` compares."""

    with db.transaction() as connection:
        EventStore(db).append(
            connection,
            EventInput(
                event_type=event_type,
                aggregate_type="lead_session",
                aggregate_id=session_id,
                actor="lead",
                payload={"session_id": session_id},
                occurred_at=at,
            ),
        )


def _context(db: Database, session_id: str, last_percent: float) -> None:
    db.execute(
        "INSERT INTO context_evidence(worker_id, last_percent, compactions, "
        "rapid_refills, context_errors, warnings, active_hours, state, "
        "reasons_json, updated_at) VALUES (?, ?, 0, 0, 0, 0, 0, 'ok', '[]', ?)",
        (session_id, last_percent, STAMP),
    )


@pytest.fixture
def seats(configured_repo: tuple[Path, Path]) -> tuple[Path, Path]:
    repo, state_dir = configured_repo
    database = Database.open(state_dir / "state.db")
    try:
        # demo has both lanes live: an idle development seat and an
        # idle harness seat -- a bare "demo" is ambiguous between them.
        _cell(database, "cell-dev", "max-a", lane="development")
        _cell(database, "cell-harness", "max-b", lane="harness")
        # other's development seat shares the bare lane-role "development"
        # with demo's -- a bare "development" (no --project) is ambiguous.
        # Inserted directly (not via ``_cell``, which always uses
        # ``test_explain.PROJECT`` = "demo") since demo already holds the
        # one live (project_key, lane_role) = (demo, development) row and
        # the CHECK/UNIQUE constraint would reject a same-project insert
        # even if it were corrected by a later UPDATE.
        database.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at, lane_role) "
            "VALUES (?, ?, 'active', ?, ?, ?, ?, ?)",
            (
                "cell-other",
                OTHER,
                "max-c",
                "session-cell-other",
                STAMP,
                STAMP,
                "development",
            ),
        )
    finally:
        database.close()
    return repo, state_dir


def _counts(database: Database) -> tuple[int, int, int]:
    return (
        int(database.scalar("SELECT COUNT(*) FROM control_operations") or 0),
        int(database.scalar("SELECT COUNT(*) FROM events") or 0),
        int(database.scalar("SELECT COUNT(*) FROM project_cells") or 0),
    )


# -- tell --------------------------------------------------------------------


def test_tell_creates_exactly_one_instruction_for_the_resolved_session(
    seats: tuple[Path, Path],
) -> None:
    base = base_arguments(seats)
    result = invoke(
        [*base, "tell", "demo:development", "check the CI ledger", "--json"]
    )
    assert result.exit_code == 0, result.stderr

    body = json.loads(result.stdout)
    assert body["status"] == "queued"
    assert body["session"] == "session-cell-dev"
    assert body["project"] == "demo"
    assert body["lane"] == "development"

    _repo, state_dir = seats
    database = Database.open(state_dir / "state.db")
    try:
        rows = database.execute(
            "SELECT operation_id, session_id, kind FROM control_operations "
            "WHERE kind = 'coordinator.instruction'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["session_id"] == "session-cell-dev"
        assert rows[0]["operation_id"] == body["packet"]
    finally:
        database.close()


def test_a_replayed_tell_is_a_no_op(seats: tuple[Path, Path]) -> None:
    base = base_arguments(seats)
    text = "hold the branch, I'm reviewing"
    first = invoke([*base, "tell", "session-cell-dev", text, "--json"])
    assert first.exit_code == 0, first.stderr

    first_body = json.loads(first.stdout)
    assert first_body["status"] == "queued"

    second = invoke([*base, "tell", "session-cell-dev", text, "--json"])
    assert second.exit_code == 0, second.stderr
    second_body = json.loads(second.stdout)
    assert second_body["status"] == "already_queued"
    assert second_body["packet"] == first_body["packet"]

    _repo, state_dir = seats
    database = Database.open(state_dir / "state.db")
    try:
        count = database.scalar(
            "SELECT COUNT(*) FROM control_operations WHERE kind = "
            "'coordinator.instruction'"
        )
        assert count == 1
    finally:
        database.close()


def test_an_unknown_seat_is_refused_with_zero_writes(
    seats: tuple[Path, Path],
) -> None:
    _repo, state_dir = seats
    database = Database.open(state_dir / "state.db")
    try:
        before = _counts(database)
    finally:
        database.close()

    base = base_arguments(seats)
    result = invoke([*base, "tell", "no-such-seat", "hello", "--json"])
    assert result.exit_code == 1

    body = json.loads(result.stdout)
    assert body["error"] == "seat_alias_unknown"

    database = Database.open(state_dir / "state.db")
    try:
        after = _counts(database)
    finally:
        database.close()
    assert before == after


def test_an_ambiguous_alias_is_refused_with_zero_writes(
    seats: tuple[Path, Path],
) -> None:
    _repo, state_dir = seats
    database = Database.open(state_dir / "state.db")
    try:
        before = _counts(database)
    finally:
        database.close()

    base = base_arguments(seats)
    # "demo" alone names two live lanes (development and harness).
    result = invoke([*base, "tell", "demo", "hello", "--json"])
    assert result.exit_code == 1

    body = json.loads(result.stdout)
    assert body["error"] == "seat_alias_ambiguous"
    assert sorted(body["candidates"]) == ["demo:development", "demo:harness"]

    # A bare lane role with no --project is ambiguous across projects too.
    cross_project = invoke([*base, "tell", "development", "hello", "--json"])
    assert cross_project.exit_code == 1
    assert json.loads(cross_project.stdout)["error"] == "seat_alias_ambiguous"

    database = Database.open(state_dir / "state.db")
    try:
        after = _counts(database)
    finally:
        database.close()
    assert before == after


def test_a_long_multiline_message_is_stored_intact(
    seats: tuple[Path, Path],
) -> None:
    text = "\n".join(f"line {i}: {'x' * 40}" for i in range(150))
    assert len(text) < 8000
    base = base_arguments(seats)
    result = invoke([*base, "tell", "demo:harness", text, "--json"])
    assert result.exit_code == 0, result.stderr

    _repo, state_dir = seats
    database = Database.open(state_dir / "state.db")
    try:
        stored = database.scalar(
            "SELECT result_json FROM control_operations WHERE kind = "
            "'coordinator.instruction'"
        )
    finally:
        database.close()

    assert json.loads(str(stored))["text"] == text


def test_tell_body_never_references_cmux(
    seats: tuple[Path, Path],
) -> None:
    """Sanity guard for the "never types into a pane" contract: ``tell``
    never imports or reaches for ``cmux`` at all."""

    import hermes_orchestrator.cli as cli_module

    source = Path(cli_module.__file__).read_text(encoding="utf-8")
    start = source.index("def _tell(")
    end = source.index("def _seat_state(")
    body = source[start:end]
    assert "cmux" not in body


# -- seat-state ----------------------------------------------------------------


def test_seat_state_is_correct_on_a_fixture_with_children_and_a_binding(
    seats: tuple[Path, Path],
) -> None:
    _repo, state_dir = seats
    database = Database.open(state_dir / "state.db")
    try:
        _admit(database, "DEMO-1", "in_development")
        _claim(database, "claim-1", "DEMO-1", "cell-dev", "development")
        _lead_children(database, "session-cell-dev", "child-1", "started")
        _lead_children(database, "session-cell-dev", "child-2", "started")
        _lead_children(database, "session-cell-dev", "child-3", "completed")
        _context(database, "session-cell-dev", 62.0)
    finally:
        database.close()

    base = base_arguments(seats)
    result = invoke([*base, "seat-state", "demo:development", "--json"])
    assert result.exit_code == 0, result.stderr

    body = json.loads(result.stdout)
    # No Stop was ever journaled: the seat is not proven idle.
    assert body["status"] == "busy"
    assert body["claims"] == 1
    assert body["decisions"] == []
    assert body["active_children"] == 2
    assert body["context_left_percent"] == 38.0
    assert body["account"] == "max-a"
    assert body["session"] == "session-cell-dev"
    assert body["project"] == "demo"
    assert body["lane"] == "development"


def test_seat_state_reports_waiting_and_unknown_fields(
    seats: tuple[Path, Path],
) -> None:
    """The harness seat has no claim (not busy), no context-evidence row
    (context unknown) and no profile alias override beyond its seeded
    one -- but a pending, lead-actionable instruction makes it
    "waiting" rather than "idle"."""

    from hermes_orchestrator.control_operations import ControlOperations
    from hermes_orchestrator.events import EventStore

    _repo, state_dir = seats
    database = Database.open(state_dir / "state.db")
    try:
        operations = ControlOperations(database, events=EventStore(database))
        operations.record(
            kind="coordinator.instruction",
            project_key="demo",
            cell_id="cell-harness",
            session_id="session-cell-harness",
            result={"text": "stand by", "requester": {"role": "coordinator"}},
            dedup_key="coordinator.instruction:cell-harness:standby",
        )
        # The seat's last turn stopped: idle by the turn journal.
        _turn(database, "session-cell-harness", "lead_prompt.submitted", T1)
        _turn(database, "session-cell-harness", "lead_turn.stopped", T2)
    finally:
        database.close()

    base = base_arguments(seats)
    result = invoke([*base, "seat-state", "demo:harness", "--json"])
    assert result.exit_code == 0, result.stderr

    body = json.loads(result.stdout)
    assert body["status"] == "waiting"
    assert body["active_children"] == 0
    assert body["context_left_percent"] == "unknown"


def test_seat_state_writes_nothing(seats: tuple[Path, Path]) -> None:
    _repo, state_dir = seats
    database = Database.open(state_dir / "state.db")
    try:
        _admit(database, "DEMO-2", "in_development")
        _claim(database, "claim-2", "DEMO-2", "cell-dev", "development")
        _lead_children(database, "session-cell-dev", "child-1", "started")
        _context(database, "session-cell-dev", 10.0)
        before = {
            name: database.scalar(f"SELECT COUNT(*) FROM {name}")
            for name in (
                "project_cells",
                "work_claims",
                "lead_children",
                "context_evidence",
                "control_operations",
                "events",
            )
        }
    finally:
        database.close()

    base = base_arguments(seats)
    result = invoke([*base, "seat-state", "demo:development", "--json"])
    assert result.exit_code == 0, result.stderr

    database = Database.open(state_dir / "state.db")
    try:
        after = {
            name: database.scalar(f"SELECT COUNT(*) FROM {name}")
            for name in before
        }
    finally:
        database.close()
    assert before == after


def test_seat_state_unknown_and_ambiguous_seat_refusals(
    seats: tuple[Path, Path],
) -> None:
    base = base_arguments(seats)
    unknown = invoke([*base, "seat-state", "no-such-seat", "--json"])
    assert unknown.exit_code == 1

    assert json.loads(unknown.stdout)["error"] == "seat_alias_unknown"

    ambiguous = invoke([*base, "seat-state", "demo", "--json"])
    assert ambiguous.exit_code == 1
    assert json.loads(ambiguous.stdout)["error"] == "seat_alias_ambiguous"


# -- INFRA-546 review corrections ---------------------------------------------


def test_tell_resolves_a_profile_alias(seats: tuple[Path, Path]) -> None:
    """S6: a seat's profile alias (``max-c``) names it directly."""

    base = base_arguments(seats)
    result = invoke([*base, "tell", "max-c", "rebase onto main", "--json"])
    assert result.exit_code == 0, result.stderr
    body = json.loads(result.stdout)
    assert body["session"] == "session-cell-other"
    assert body["project"] == OTHER


def test_a_name_that_is_both_a_project_and_an_alias_is_ambiguous(
    seats: tuple[Path, Path],
) -> None:
    """S6: the alias and project-key matches are taken together, so a
    name that is one seat's alias and another's project refuses
    ``seat_alias_ambiguous`` with zero writes rather than picking one."""

    _repo, state_dir = seats
    database = Database.open(state_dir / "state.db")
    try:
        # cell-other's alias becomes "demo" -- the project key of two
        # other live seats.
        database.execute(
            "UPDATE project_cells SET profile_alias = 'demo' "
            "WHERE cell_id = 'cell-other'"
        )
        before = _counts(database)
    finally:
        database.close()

    result = invoke([*base_arguments(seats), "tell", "demo", "hi", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"] == "seat_alias_ambiguous"

    database = Database.open(state_dir / "state.db")
    try:
        assert _counts(database) == before
    finally:
        database.close()


def test_tell_and_lead_instruct_share_one_packet_and_strip_text(
    seats: tuple[Path, Path],
) -> None:
    """S1: ``tell`` and ``lead-instruct`` enqueue through one helper. The
    same text to the same seat is one packet; the text is stripped before
    it is hashed and stored."""

    base = base_arguments(seats)
    told = invoke([*base, "tell", "demo:development", "  ship it  \n", "--json"])
    assert told.exit_code == 0, told.stderr
    told_body = json.loads(told.stdout)
    assert told_body["status"] == "queued"

    instructed = invoke(
        [*base, "lead-instruct", "--project", "demo", "--text", "ship it", "--json"]
    )
    assert instructed.exit_code == 0, instructed.stderr
    instructed_body = json.loads(instructed.stdout)
    assert instructed_body["status"] == "already_queued"
    assert instructed_body["packet"] == told_body["packet"]

    _repo, state_dir = seats
    database = Database.open(state_dir / "state.db")
    try:
        rows = database.execute(
            "SELECT result_json FROM control_operations "
            "WHERE kind = 'coordinator.instruction'"
        ).fetchall()
    finally:
        database.close()
    assert len(rows) == 1
    assert json.loads(str(rows[0]["result_json"]))["text"] == "ship it"


def test_seat_state_account_follows_a_completed_account_switch(
    seats: tuple[Path, Path],
) -> None:
    """S3: the account is the latest ``account_switch.bound`` destination
    for the seat's alias, not the cell's profile alias."""

    from hermes_orchestrator.events import EventInput, EventStore

    _repo, state_dir = seats
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            EventStore(database).append(
                connection,
                EventInput(
                    event_type="account_switch.bound",
                    aggregate_type="account_switch",
                    aggregate_id="switch-546",
                    payload={
                        "seat_alias": "max-a",
                        "destination_kind": "seat",
                        "destination_alias": "max-c",
                    },
                ),
            )
    finally:
        database.close()

    base = base_arguments(seats)
    switched = invoke([*base, "seat-state", "demo:development", "--json"])
    assert switched.exit_code == 0, switched.stderr
    assert json.loads(switched.stdout)["account"] == "max-c"

    unswitched = invoke([*base, "seat-state", "demo:harness", "--json"])
    assert unswitched.exit_code == 0, unswitched.stderr
    assert json.loads(unswitched.stdout)["account"] == "max-b"


# -- correction db8ffa36 ------------------------------------------------------


def _instructions(state_dir: Path) -> list[dict[str, object]]:
    database = Database.open(state_dir / "state.db")
    try:
        return [
            dict(row)
            for row in database.execute(
                "SELECT operation_id, session_id, state FROM control_operations "
                "WHERE kind = 'coordinator.instruction' ORDER BY rowid"
            ).fetchall()
        ]
    finally:
        database.close()


def _ack(state_dir: Path, packet: str, session_id: str) -> None:
    database = Database.open(state_dir / "state.db")
    try:
        assert ControlOperations(database, events=EventStore(database)).acknowledge(
            packet, session_id=session_id
        )
    finally:
        database.close()


def test_a_seat_holding_a_claim_is_idle_once_its_last_turn_stopped(
    seats: tuple[Path, Path],
) -> None:
    """Packet 1: an active claim is assigned work, not activity. The turn
    journal decides: a Stop newer than the last turn start is idle, and a
    newer turn start makes it busy again. Claims stay a separate count."""

    _repo, state_dir = seats
    database = Database.open(state_dir / "state.db")
    try:
        _admit(database, "DEMO-21", "in_development")
        _admit(database, "DEMO-22", "in_development")
        _claim(database, "claim-21", "DEMO-21", "cell-dev", "development")
        _claim(database, "claim-22", "DEMO-22", "cell-dev", "development")
        _turn(database, "session-cell-dev", "lead_prompt.submitted", T1)
        _turn(database, "session-cell-dev", "lead_turn.stopped", T2)
    finally:
        database.close()

    base = base_arguments(seats)
    idle = invoke([*base, "seat-state", "demo:development", "--json"])
    assert idle.exit_code == 0, idle.stderr
    body = json.loads(idle.stdout)
    assert body["status"] == "idle"
    assert body["claims"] == 2

    database = Database.open(state_dir / "state.db")
    try:
        _turn(database, "session-cell-dev", "lead_prompt.submitted", T3)
    finally:
        database.close()
    busy = invoke([*base, "seat-state", "demo:development", "--json"])
    assert json.loads(busy.stdout)["status"] == "busy"
    assert json.loads(busy.stdout)["claims"] == 2


def test_seat_state_and_explain_agree_on_account_and_busy_after_a_switch(
    seats: tuple[Path, Path],
) -> None:
    """Packet 1: seat-state and explain/board read one seat fact. After an
    ``account_switch.bound`` moving max-a's seat to max-c, both report
    max-c (explain used to show the profile alias), and both report the
    same busy value."""

    _repo, state_dir = seats
    database = Database.open(state_dir / "state.db")
    try:
        _admit(database, "DEMO-31", "in_development")
        _claim(database, "claim-31", "DEMO-31", "cell-dev", "development")
        _turn(database, "session-cell-dev", "lead_prompt.submitted", T1)
        _turn(database, "session-cell-dev", "lead_turn.stopped", T2)
        with database.transaction() as connection:
            EventStore(database).append(
                connection,
                EventInput(
                    event_type="account_switch.bound",
                    aggregate_type="account_switch",
                    aggregate_id="switch-db8f",
                    payload={
                        "seat_alias": "max-a",
                        "destination_kind": "seat",
                        "destination_alias": "max-c",
                    },
                ),
            )
    finally:
        database.close()

    base = base_arguments(seats)
    seat = json.loads(
        invoke([*base, "seat-state", "demo:development", "--json"]).stdout
    )
    board_result = invoke([*base, "board", "--project", "demo", "--json"])
    assert board_result.exit_code == 0, board_result.stderr
    [board] = json.loads(board_result.stdout)
    board_seat = {entry["cell_id"]: entry for entry in board["seats"]}["cell-dev"]
    explained = invoke([*base, "explain", "issue", "DEMO-31", "--json"])
    assert explained.exit_code == 0, explained.stderr
    [claim] = json.loads(explained.stdout)["claims"]

    assert seat["account"] == "max-c"
    assert board_seat["account"] == seat["account"]
    assert claim["seat"]["account"] == seat["account"]
    assert seat["status"] == "idle"
    assert board_seat["busy"] is False
    assert claim["seat"]["busy"] is False
    assert board_seat["claims"] == seat["claims"] == 1


def test_seat_state_shows_a_pending_seat_decision(
    seats: tuple[Path, Path],
) -> None:
    """Packet 1 (review contract section 5): a logged-out seat's pending
    operator decision is shown on seat-state, with its answer command,
    exactly as board shows it."""

    _repo, state_dir = seats
    database = Database.open(state_dir / "state.db")
    try:
        database.execute(
            "INSERT INTO operator_decisions(decision_id, issue_id, project_key, "
            "cell_id, session_id, actor, choice, status, recorded_at, category, "
            "question) VALUES (?, ?, 'demo', 'cell-dev', 'session-cell-dev', "
            "'Coordinator', 'pending', 'pending', ?, ?, ?)",
            (
                "d1" * 16,
                "DEMO-41",
                STAMP,
                "response_watchdog_login_expired",
                "seat max-a is logged out",
            ),
        )
    finally:
        database.close()

    base = base_arguments(seats)
    result = invoke([*base, "seat-state", "demo:development", "--json"])
    assert result.exit_code == 0, result.stderr
    [decision] = json.loads(result.stdout)["decisions"]
    assert decision["decision_id"] == "d1" * 16
    assert decision["category"] == "response_watchdog_login_expired"
    assert decision["question"] == "seat max-a is logged out"
    assert ("d1" * 16) in decision["answer"]

    [board] = json.loads(
        invoke([*base, "board", "--project", "demo", "--json"]).stdout
    )
    board_seat = {entry["cell_id"]: entry for entry in board["seats"]}["cell-dev"]
    assert [d["decision_id"] for d in board_seat["decisions"]] == ["d1" * 16]

    human = invoke([*base, "seat-state", "demo:development"])
    assert f"Decision {('d1' * 16)[:12]} pending" in human.stdout


def test_a_rotated_cell_with_an_instruction_on_its_old_session_is_waiting(
    seats: tuple[Path, Path],
) -> None:
    """Packet 6(c): an instruction still addressed to the cell's
    predecessor session (not yet re-addressed by a Stop-hook poll) is the
    seat's pending work -- seat-state reports waiting and moves nothing."""

    _repo, state_dir = seats
    database = Database.open(state_dir / "state.db")
    try:
        ControlOperations(database, events=EventStore(database)).record(
            kind="coordinator.instruction",
            project_key="demo",
            cell_id="cell-harness",
            session_id="session-harness-predecessor",
            result={"text": "rebase first", "requester": {"role": "coordinator"}},
            dedup_key="coordinator.instruction:cell-harness:rebase",
        )
        _turn(database, "session-cell-harness", "lead_prompt.submitted", T1)
        _turn(database, "session-cell-harness", "lead_turn.stopped", T2)
    finally:
        database.close()

    base = base_arguments(seats)
    result = invoke([*base, "seat-state", "demo:harness", "--json"])
    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "waiting"
    [row] = _instructions(state_dir)
    assert row["session_id"] == "session-harness-predecessor"
    assert row["state"] == "published"


def test_a_keyed_tell_replayed_after_its_ack_is_already_acknowledged(
    seats: tuple[Path, Path],
) -> None:
    """Packet 2: ``tell --key`` is one packet for good. After the ack the
    same command replays ``already_acknowledged`` with the same packet id
    and writes no new row."""

    _repo, state_dir = seats
    base = base_arguments(seats)
    command = [*base, "tell", "demo:development", "X", "--key", "k1", "--json"]
    first = json.loads(invoke(command).stdout)
    assert first["status"] == "queued"
    _ack(state_dir, str(first["packet"]), "session-cell-dev")

    replay = invoke(command)
    assert replay.exit_code == 0, replay.stderr
    body = json.loads(replay.stdout)
    assert body["status"] == "already_acknowledged"
    assert body["packet"] == first["packet"]
    rows = _instructions(state_dir)
    assert [row["operation_id"] for row in rows] == [first["packet"]]
    assert rows[0]["state"] == "acknowledged"

    # A different key is a deliberate repeat: a new packet.
    other = json.loads(
        invoke(
            [*base, "tell", "demo:development", "X", "--key", "k2", "--json"]
        ).stdout
    )
    assert other["status"] == "queued"
    assert other["packet"] != first["packet"]


def test_tell_wait_ack_reports_acknowledged_once_acked(
    seats: tuple[Path, Path],
) -> None:
    """Packet 2: ``--wait-ack`` polls durable state only and returns
    ``acknowledged`` once the lead acks the packet mid-wait."""

    import threading
    import time

    _repo, state_dir = seats
    done = threading.Event()

    def _lead_acks() -> None:
        deadline = time.monotonic() + 20
        while not done.is_set() and time.monotonic() < deadline:
            rows = _instructions(state_dir)
            if rows:
                _ack(state_dir, str(rows[0]["operation_id"]), "session-cell-dev")
                return
            time.sleep(0.05)

    lead = threading.Thread(target=_lead_acks)
    lead.start()
    try:
        result = invoke(
            [
                *base_arguments(seats),
                "tell",
                "demo:development",
                "ack me",
                "--wait-ack",
                "20",
                "--json",
            ]
        )
    finally:
        done.set()
        lead.join()
    assert result.exit_code == 0, result.stderr
    body = json.loads(result.stdout)
    assert body["status"] == "queued"
    assert body["ack"] == "acknowledged"
    [row] = _instructions(state_dir)
    assert row["operation_id"] == body["packet"]
    assert row["state"] == "acknowledged"


def test_tell_wait_ack_reports_pending_after_the_deadline(
    seats: tuple[Path, Path],
) -> None:
    """Packet 2: with no ack, ``--wait-ack`` returns ``pending`` at its
    deadline and never re-sends."""

    _repo, state_dir = seats
    result = invoke(
        [
            *base_arguments(seats),
            "tell",
            "demo:development",
            "nobody acks this",
            "--wait-ack",
            "0.3",
            "--json",
        ]
    )
    assert result.exit_code == 0, result.stderr
    body = json.loads(result.stdout)
    assert body["ack"] == "pending"
    [row] = _instructions(state_dir)
    assert row["operation_id"] == body["packet"]
    assert row["state"] == "published"


def test_tell_wait_ack_reports_superseded_once_superseded_mid_wait(
    seats: tuple[Path, Path],
) -> None:
    """The critic's INFRA-546 finding: ``control_operations.state`` (the
    migration 0040 CHECK) has exactly one terminal state besides
    ``acknowledged`` -- ``superseded`` (there is no ``cancelled`` state
    for this table). A superseded packet is never going to be
    acknowledged, so ``--wait-ack`` must report ``superseded`` as soon
    as it observes it, instead of polling all the way to its deadline
    and misreporting a dead packet as ``pending``."""

    import threading
    import time

    _repo, state_dir = seats
    done = threading.Event()

    def _supersede_it() -> None:
        deadline = time.monotonic() + 20
        while not done.is_set() and time.monotonic() < deadline:
            rows = _instructions(state_dir)
            if rows:
                database = Database.open(state_dir / "state.db")
                try:
                    with database.transaction() as connection:
                        connection.execute(
                            "UPDATE control_operations SET state = "
                            "'superseded' WHERE operation_id = ?",
                            (rows[0]["operation_id"],),
                        )
                finally:
                    database.close()
                return
            time.sleep(0.05)

    watcher = threading.Thread(target=_supersede_it)
    watcher.start()
    started = time.monotonic()
    try:
        result = invoke(
            [
                *base_arguments(seats),
                "tell",
                "demo:development",
                "supersede me",
                "--wait-ack",
                "20",
                "--json",
            ]
        )
    finally:
        done.set()
        watcher.join()
    elapsed = time.monotonic() - started

    assert result.exit_code == 0, result.stderr
    body = json.loads(result.stdout)
    assert body["status"] == "queued"
    assert body["ack"] == "superseded"
    [row] = _instructions(state_dir)
    assert row["operation_id"] == body["packet"]
    assert row["state"] == "superseded"
    assert elapsed < 15, f"waited {elapsed}s: did not stop early on superseded"


def test_poll_tell_ack_returns_superseded_without_waiting_the_deadline(
    seats: tuple[Path, Path],
) -> None:
    """Direct unit coverage of ``cli._poll_tell_ack``: a packet already
    ``superseded`` at the first read returns immediately, not ``pending``
    after the full deadline."""

    import time

    import hermes_orchestrator.cli as cli_module

    _repo, state_dir = seats
    database = Database.open(state_dir / "state.db")
    try:
        operations = ControlOperations(database, events=EventStore(database))
        outcome = operations.enqueue_instruction(
            project_key="demo",
            cell_id="cell-dev",
            session_id="session-cell-dev",
            text="X",
            via="tell",
            dedup_key="direct-supersede-test",
            reason="test",
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE control_operations SET state = 'superseded' "
                "WHERE operation_id = ?",
                (outcome.packet,),
            )
        started = time.monotonic()
        state = cli_module._poll_tell_ack(
            database, str(outcome.packet), deadline_seconds=20
        )
        elapsed = time.monotonic() - started
    finally:
        database.close()

    assert state == "superseded"
    assert elapsed < 5, f"waited {elapsed}s: did not stop early on superseded"


def test_seat_refusals_clear_with_a_seat_listing_not_the_failed_command(
    seats: tuple[Path, Path],
) -> None:
    """Packet 6(d): the clear names a command that lists live seats and
    the text is command-neutral (seat-state reuses the codes)."""

    base = base_arguments(seats)
    for command in ("tell", "seat-state"):
        args = [*base, command, "no-such-seat"]
        if command == "tell":
            args.append("hello")
        body = json.loads(invoke([*args, "--json"]).stdout)
        refusal = body["refusal"]
        assert refusal["code"] == "seat_alias_unknown"
        assert "tell" not in refusal["clear"]
        assert "board" in refusal["clear"]
        assert "sent" not in refusal["meaning"]
