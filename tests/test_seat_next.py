"""INFRA-599: ``hermes-orchestrator next`` -- one command for any offer.

Every test drives ``cli.main`` against a schema-shaped temporary state
database (distinct ids, real datetimes). ``--repo-root`` names an empty
temporary directory, so no project config (live or otherwise) is ever
loaded.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.channel_hub import CHANNEL_EVENT_FALLBACK_SECONDS
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_assignments import ASSIGNMENT_READY
from hermes_orchestrator.lead_intake import PACKET_READY
from hermes_orchestrator.refusals import REFUSALS
from tests.test_cli import invoke
from tests.test_lead_intake import (
    ASSIGNMENT_ID,
    CORRECTION_ID,
    FALLBACK_COMPOSED_ISSUE,
    NOW,
    OPERATION_ID,
    OTHER_SESSION,
    SEAT_PACKET_ID,
    SESSION,
    WAKE_ID,
    compose_fallback_target,
    seed_active_cell,
    seed_assignment,
    seed_channel_event,
    seed_fallback_composable_target,
    seed_seat_packet,
)

LAUNCHER = "hermes-orchestrator"
REFILL_PACKET = "f" * 32
REVIEWER_SESSION = "77777777-7777-4777-8777-777777777777"


@pytest.fixture(autouse=True)
def _not_a_sub_agent(monkeypatch) -> None:
    """The suite may itself run under a sub-agent; start from a lead."""

    monkeypatch.delenv("CLAUDE_CODE_CHILD_SESSION", raising=False)


@pytest.fixture
def state(tmp_path: Path) -> tuple[Path, Path]:
    """``(repo_root, state_dir)`` -- an empty config root and a fresh
    state directory."""

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    return repo_root, state_dir


def _open(state: tuple[Path, Path]) -> Database:
    return Database.open(state[1] / "state.db")


def _seed(state: tuple[Path, Path], *seeders) -> None:
    database = _open(state)
    try:
        for seeder in seeders:
            seeder(database)
    finally:
        database.close()


def _run(state: tuple[Path, Path], *arguments: str):
    repo_root, state_dir = state
    return invoke(
        ["--repo-root", str(repo_root), "--state-dir", str(state_dir), *arguments]
    )


def _next(
    state: tuple[Path, Path],
    session: str = SESSION,
    *,
    as_json: bool = True,
    offer: str | None = None,
):
    arguments = ["next", "--session", session]
    if offer is not None:
        arguments += ["--offer", offer]
    if as_json:
        arguments.append("--json")
    return _run(state, *arguments)


def _snapshot(state: tuple[Path, Path]) -> dict[str, list[tuple]]:
    """Every row of every table, for a "wrote nothing" assertion."""

    connection = sqlite3.connect(state[1] / "state.db")
    try:
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        return {
            table: sorted(
                connection.execute(f'SELECT * FROM "{table}"').fetchall(), key=repr
            )
            for table in tables
        }
    finally:
        connection.close()


def _scalar(state: tuple[Path, Path], sql: str, *params: object) -> object:
    database = _open(state)
    try:
        return database.scalar(sql, params)
    finally:
        database.close()


def _delivery(state: tuple[Path, Path], packet_id: str) -> tuple[str, str | None]:
    database = _open(state)
    try:
        row = database.execute(
            "SELECT state, offer_token FROM lead_intake_deliveries "
            "WHERE packet_id = ? AND session_id = ?",
            (packet_id, SESSION),
        ).fetchone()
    finally:
        database.close()
    assert row is not None
    return str(row["state"]), row["offer_token"]


def _stop_offer(state: tuple[Path, Path]) -> str:
    """Run the Stop hook's own ``intake-poll`` and return its reason."""

    poll = _run(state, "intake-poll", "--session", SESSION)
    assert poll.exit_code == 0, poll.stderr
    return json.loads(poll.stdout)["reason"]


def _assert_replay_is_a_no_op(state: tuple[Path, Path]) -> None:
    before = _snapshot(state)
    again = _next(state)
    assert again.exit_code == 0, again.stderr
    payload = json.loads(again.stdout)
    assert payload["outcome"] == "nothing"
    assert payload["next"] == "nothing to do"
    assert payload["acknowledged"] is False
    assert _snapshot(state) == before
    human = _next(state, as_json=False)
    assert human.exit_code == 0
    assert human.stdout.strip().endswith("next: nothing to do")


def _seed_wake(reason: str, *, kind: str = "work_ready"):
    def seed(database: Database) -> None:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_terminal_wakes("
                "wake_id, schema_version, project_key, issue_id, cell_id, "
                "session_id, profile_alias, turn_key, kind, reason, state, "
                "created_at) VALUES (?, 1, 'demo', 'ENG-9', 'cell-demo', ?, "
                "'max-a', 'turn-7', ?, ?, 'pending', ?)",
                (WAKE_ID, SESSION, kind, reason, NOW.isoformat()),
            )

    return seed


def _seed_control(kind: str, result: dict[str, object]):
    def seed(database: Database) -> None:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO control_operations("
                "operation_id, schema_version, kind, project_key, cell_id, "
                "session_id, dedup_key, result_json, reason, state, "
                "created_at, updated_at, acknowledged_at) VALUES "
                "(?, 1, ?, 'demo', 'cell-demo', ?, ?, ?, NULL, 'published', "
                "?, ?, NULL)",
                (
                    OPERATION_ID,
                    kind,
                    SESSION,
                    f"{kind}:{OPERATION_ID}",
                    json.dumps(result),
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )

    return seed


def _seed_correction(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_corrections("
            "correction_id, project_key, issue_id, source, repository, "
            "branch, pr_number, reviewed_sha, packets_json, state, "
            "created_at) VALUES (?, 'demo', 'ENG-9', 'codex_review', "
            "'owner/demo', 'feature/eng-9', 7, ?, '[]', 'pending', ?)",
            (CORRECTION_ID, "1" * 40, NOW.isoformat()),
        )


def _seed_worker_binding(cell_id: str, session_id: str):
    def seed(database: Database) -> None:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO worker_bindings("
                "binding_id, cell_id, generation, session_id, profile_alias, "
                "state, bound_at) VALUES (?, ?, 1, ?, 'max-a', 'active', ?)",
                (f"binding-{cell_id}", cell_id, session_id, NOW.isoformat()),
            )

    return seed


# -- the offer text ---------------------------------------------------------


def test_the_stop_hook_offer_names_exactly_the_one_command(state) -> None:
    _seed(state, seed_active_cell, seed_assignment)

    reason = _stop_offer(state)

    token = re.search(r"Harness intake offer ([0-9a-f]{32})", reason).group(1)
    commands = re.findall(r"`([^`]*)`", reason)
    assert commands == [f"{LAUNCHER} next --session {SESSION} --offer {token}"]
    for stale in ("intake-ack", "intake-fetch", "packet-fetch", "retrieve this packet"):
        assert stale not in reason


# -- each offer kind in one call -------------------------------------------


@pytest.mark.parametrize("after_stop_offer", [True, False])
def test_an_assignment_is_taken_in_one_call(state, after_stop_offer: bool) -> None:
    _seed(state, seed_active_cell, seed_assignment)
    if after_stop_offer:
        _stop_offer(state)

    result = _next(state)

    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["outcome"] == "taken"
    assert payload["kind"] == "assignment"
    assert payload["packet_id"] == ASSIGNMENT_ID
    assert payload["acknowledged"] is True
    assert payload["content"]["issue_id"] == "ENG-9"
    assert payload["body"] == "chat-ENG-9"
    assert f"`{LAUNCHER} candidate submit ENG-9`" in payload["next"]
    assert (
        _scalar(
            state,
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            ASSIGNMENT_ID,
        )
        == "acknowledged"
    )
    assert _delivery(state, ASSIGNMENT_ID) == ("delivered", None)
    _assert_replay_is_a_no_op(state)


def test_the_human_output_is_a_short_summary_and_the_next_command(state) -> None:
    _seed(state, seed_active_cell, seed_assignment)

    result = _next(state, as_json=False)

    assert result.exit_code == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert len(lines) <= 5
    assert lines[0].startswith(f"assignment {ASSIGNMENT_ID}: ENG-9")
    assert lines[-2] == "acknowledged."
    assert lines[-1].startswith("next: ")
    assert "candidate submit ENG-9" in lines[-1]


def test_a_slot_refill_work_offer_names_the_packet_to_launch(state) -> None:
    reason = (
        "slot freed by ENG-3: Port the parser selected for issue ENG-9; "
        f"launch with packet:{REFILL_PACKET}"
    )
    _seed(state, seed_active_cell, _seed_wake(reason))

    payload = json.loads(_next(state).stdout)

    assert payload["outcome"] == "taken"
    assert payload["kind"] == "work"
    assert payload["content"]["issue_id"] == "ENG-9"
    assert f"packet:{REFILL_PACKET}" in payload["next"]
    assert (
        _scalar(
            state, "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?", WAKE_ID
        )
        == "delivered"
    )
    _assert_replay_is_a_no_op(state)


def test_a_graph_selected_work_offer_names_target_issue(state) -> None:
    reason = "slot freed by ENG-3: issue ENG-9 graph-selected and unassigned"
    _seed(state, seed_active_cell, _seed_wake(reason))

    payload = json.loads(_next(state).stdout)

    assert payload["kind"] == "work"
    assert (
        f"`{LAUNCHER} target-issue ENG-9 --project demo --cell cell-demo "
        f"--session {SESSION} --instruction '{reason}'`"
    ) in payload["next"]
    _assert_replay_is_a_no_op(state)


def test_a_decision_record_wake_is_a_record_with_nothing_to_do(state) -> None:
    _seed(
        state,
        seed_active_cell,
        _seed_wake("operator decided: keep going", kind="decision_resolved"),
    )

    payload = json.loads(_next(state).stdout)

    assert payload["outcome"] == "taken"
    assert payload["kind"] == "record"
    assert payload["next"] == "nothing to do"
    assert "issue_id" not in payload["content"]


def test_a_coordinator_instruction_is_read_and_confirmed_in_one_call(state) -> None:
    text = "Pause ENG-9 after the current child and report its status."
    _seed(
        state,
        seed_active_cell,
        _seed_control(
            "coordinator.instruction", {"text": text, "requester": "coordinator"}
        ),
    )

    result = _next(state, as_json=False)

    assert result.exit_code == 0, result.stderr
    assert text in result.stdout
    assert "next: follow the instruction above" in result.stdout
    assert (
        _scalar(
            state,
            "SELECT state FROM control_operations WHERE operation_id = ?",
            OPERATION_ID,
        )
        == "acknowledged"
    )
    _assert_replay_is_a_no_op(state)


def test_a_children_completed_control_is_summarised_and_confirmed(state) -> None:
    # ``children.refill`` is natively notified and never offered at the
    # Stop boundary; ``children.completed`` is the offered children kind.
    _seed(
        state,
        seed_active_cell,
        _seed_control(
            "children.completed",
            {"issue_id": "ENG-9", "completed_children": 2, "outstanding_children": 0},
        ),
    )

    payload = json.loads(_next(state).stdout)

    assert payload["outcome"] == "taken", payload
    assert payload["kind"] == "control"
    assert "children.completed" in payload["summary"]
    assert (
        _scalar(
            state,
            "SELECT state FROM control_operations WHERE operation_id = ?",
            OPERATION_ID,
        )
        == "acknowledged"
    )
    _assert_replay_is_a_no_op(state)


def test_a_correction_offer_names_its_fetch(state) -> None:
    _seed(state, seed_active_cell, _seed_correction)

    payload = json.loads(_next(state).stdout)

    assert payload["outcome"] == "taken"
    assert payload["kind"] == "correction"
    assert payload["packet_id"] == CORRECTION_ID
    assert '"intent":"fetch_correction"' in payload["next"]
    assert CORRECTION_ID in payload["next"]
    _assert_replay_is_a_no_op(state)


def test_a_seat_packet_is_received_once_by_the_packet_fetch_engine(state) -> None:
    _seed(
        state,
        seed_active_cell,
        _seed_worker_binding("cell-demo", SESSION),
        seed_seat_packet,
    )
    _stop_offer(state)

    payload = json.loads(_next(state).stdout)

    assert payload["outcome"] == "taken"
    assert payload["kind"] == "packet"
    assert payload["body"] == "body"
    assert (
        _scalar(
            state, "SELECT state FROM seat_packets WHERE packet_id = ?", SEAT_PACKET_ID
        )
        == "received"
    )
    assert _delivery(state, SEAT_PACKET_ID)[0] == "delivered"
    assert (
        _scalar(
            state,
            "SELECT COUNT(*) FROM events WHERE event_type = 'seat_packet.received'",
        )
        == 1
    )
    _assert_replay_is_a_no_op(state)


def test_a_reviewer_pane_echo_seat_packet_is_taken_without_a_cell(state) -> None:
    def seed(database: Database) -> None:
        seed_seat_packet(database, cell_id="review-seat", session_id=REVIEWER_SESSION)

    _seed(state, _seed_worker_binding("review-seat", REVIEWER_SESSION), seed)

    payload = json.loads(_next(state, REVIEWER_SESSION).stdout)

    assert payload["outcome"] == "taken"
    assert payload["kind"] == "packet"
    before = _snapshot(state)
    again = json.loads(_next(state, REVIEWER_SESSION).stdout)
    assert again["outcome"] == "nothing"
    assert _snapshot(state) == before


# -- refusals ---------------------------------------------------------------


def _seed_composed_target(state: tuple[Path, Path], tmp_path: Path) -> str:
    database = _open(state)
    try:
        seed_active_cell(database)
        seed_fallback_composable_target(database)
        repo = tmp_path / "project"
        repo.mkdir()
        composed = compose_fallback_target(
            database, events=EventStore(database), repo=repo
        )
        return str(composed.assignment.assignment_id)
    finally:
        database.close()


def _fill_worker_slots(state: tuple[Path, Path], count: int = 6) -> None:
    database = _open(state)
    try:
        with database.transaction() as connection:
            for index in range(count):
                connection.execute(
                    "INSERT INTO lead_children(session_id, child_id, execution, "
                    "state, started_at, stop_observed) VALUES "
                    "(?, ?, ?, 'started', ?, 0)",
                    (
                        SESSION,
                        f"agent-{index}",
                        f"execution-{index}",
                        datetime.now(UTC).isoformat(),
                    ),
                )
    finally:
        database.close()


def test_a_refused_activation_leaves_the_offer_pending_and_names_the_blocker(
    state, tmp_path: Path
) -> None:
    assignment_id = _seed_composed_target(state, tmp_path)
    reason = _stop_offer(state)
    token = re.search(r"Harness intake offer ([0-9a-f]{32})", reason).group(1)
    # The hold lands after the offer: the Stop hook stays quiet under a hold.
    _hold_execution(state)
    before = _snapshot(state)

    result = _next(state)

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["outcome"] == "refused"
    assert payload["refused"] == "offer_activation_refused"
    assert payload["acknowledged"] is False
    assert payload["blocker"]["reason"] == "system_hold"
    assert "maintenance window" in payload["blocker"]["detail"]
    assert f"`{LAUNCHER} next --session {SESSION}`" in payload["clear"]
    assert payload["refusal"]["code"] == "offer_activation_refused"
    # The offer is still pending under the same token, and nothing at
    # all was written.
    assert _delivery(state, assignment_id) == ("offered", token)
    assert _snapshot(state) == before

    human = _next(state, as_json=False)
    assert human.exit_code == 1
    assert "blocker: execution is held: " in human.stdout
    assert "not acknowledged; the offer stays pending." in human.stdout
    assert _snapshot(state) == before


def test_full_worker_slots_never_refuse_the_acknowledgement(
    state, tmp_path: Path
) -> None:
    """INFRA-593: activation re-proves graph ELIGIBILITY, not the paced
    selection, so a composed target's ACK activates while every worker
    slot is full -- worker headroom is never an activation blocker."""

    _seed_composed_target(state, tmp_path)
    _fill_worker_slots(state)
    _stop_offer(state)

    result = _next(state)

    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["acknowledged"] is True
    assert "refused" not in payload or payload["refused"] is None


def test_a_refused_activation_on_a_reclaiming_lease_names_a_blocker(
    state, tmp_path: Path
) -> None:
    assignment_id = _seed_composed_target(state, tmp_path)
    database = _open(state)
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE worktree_leases SET state = 'reclaiming' WHERE issue_id = ?",
                (FALLBACK_COMPOSED_ISSUE,),
            )
    finally:
        database.close()
    before = _snapshot(state)

    result = _next(state)

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["refused"] == "offer_activation_refused"
    assert payload["blocker"]["detail"]
    assert payload["blocker"]["clear"]
    delivered_state, token = _delivery(state, assignment_id)
    assert delivered_state == "offered" and token
    # Only the offer lease itself (what ``intake-poll`` writes) moved.
    after = _snapshot(state)
    changed = {table for table in after if after[table] != before.get(table)}
    assert changed <= {"lead_intake_deliveries"}


def test_a_wrong_session_is_refused_with_zero_writes(state) -> None:
    _seed(state, seed_active_cell, seed_assignment)
    _stop_offer(state)
    before = _snapshot(state)

    result = _next(state, OTHER_SESSION)

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["refused"] == "next_session_unbound"
    assert payload["refusal"]["code"] == "next_session_unbound"
    assert _snapshot(state) == before
    human = _next(state, OTHER_SESSION, as_json=False)
    assert human.exit_code == 1
    assert human.stdout.startswith("next refused: ")
    assert _snapshot(state) == before
    # The right session still takes the untouched offer.
    assert json.loads(_next(state).stdout)["outcome"] == "taken"


def test_the_session_defaults_from_the_environment(state, monkeypatch) -> None:
    _seed(state, seed_active_cell, seed_assignment)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SESSION)

    result = _run(state, "next", "--json")

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout)["session"] == SESSION


def test_no_resolvable_session_is_refused(state, monkeypatch, tmp_path) -> None:
    _seed(state, seed_active_cell)
    for name in (
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_SESSION_ID",
        "CMUX_WORKSPACE_ID",
        "CMUX_SURFACE_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    before = _snapshot(state)

    result = _run(state, "next", "--json")

    assert result.exit_code == 1
    assert json.loads(result.stdout)["refused"] == "next_session_unresolved"
    assert _snapshot(state) == before


def test_a_channel_in_flight_packet_names_the_channel_ack_and_writes_nothing(
    state,
) -> None:
    def fresh_event(database: Database) -> None:
        seed_channel_event(
            database,
            kind=ASSIGNMENT_READY,
            packet_id=ASSIGNMENT_ID,
            published_at=datetime.now(UTC),
            event_id="channel-event-599",
        )

    _seed(state, seed_active_cell, seed_assignment, fresh_event)
    before = _snapshot(state)

    payload = json.loads(_next(state).stdout)

    assert payload["outcome"] == "waiting"
    assert payload["kind"] == "assignment"
    assert payload["acknowledged"] is False
    assert (
        'hermes_acknowledge_intake {"packet_id":"'
        + ASSIGNMENT_ID
        + '","event_id":"channel-event-599"}'
    ) in payload["next"]
    assert _snapshot(state) == before


def test_nothing_on_offer_prints_nothing_to_do(state) -> None:
    _seed(state, seed_active_cell)
    before = _snapshot(state)

    result = _next(state, as_json=False)

    assert result.exit_code == 0
    assert result.stdout.strip().splitlines() == [
        "nothing is on offer for this session",
        "next: nothing to do",
    ]
    assert _snapshot(state) == before


# -- the kept commands point at ``next`` ------------------------------------


def test_intake_fetch_of_a_work_wake_refuses_and_names_next(state) -> None:
    _seed(state, seed_active_cell, _seed_wake("turn completed"))

    result = _run(state, "intake-fetch", "--session", SESSION, "--packet", WAKE_ID)

    assert result.exit_code == 1
    assert "no assignment packet is bound to this session" in result.stderr
    assert f"use `{LAUNCHER} next --session {SESSION}` instead" in result.stderr


def test_packet_fetch_and_intake_ack_refusals_name_next(state) -> None:
    _seed(state, seed_active_cell)

    fetched = _run(state, "packet-fetch", "--session", SESSION, "--packet", WAKE_ID)
    acked = _run(
        state,
        "intake-ack",
        "--session",
        SESSION,
        "--packet",
        WAKE_ID,
        "--offer",
        "0" * 32,
    )

    assert fetched.exit_code == 1
    assert "packet_not_found" in fetched.stdout
    assert f"use `{LAUNCHER} next --session {SESSION}` instead" in fetched.stdout
    assert acked.exit_code == 1
    assert f"use `{LAUNCHER} next --session {SESSION}` instead" in acked.stderr


def test_the_next_refusal_codes_are_registered() -> None:
    for code in (
        "next_session_unresolved",
        "next_session_unbound",
        "offer_activation_refused",
        "offer_held",
        "next_offer_mismatch",
    ):
        assert code in REFUSALS


def test_packet_ready_offers_are_never_double_acknowledged(state) -> None:
    """A seat packet's offer is settled by ``receive`` alone: exactly one
    delivery row moves to delivered and one receipt event is written."""

    _seed(
        state,
        seed_active_cell,
        _seed_worker_binding("cell-demo", SESSION),
        seed_seat_packet,
    )
    _stop_offer(state)
    _next(state)
    database = _open(state)
    try:
        rows = database.execute(
            "SELECT state FROM lead_intake_deliveries WHERE kind = ?",
            (PACKET_READY,),
        ).fetchall()
    finally:
        database.close()
    assert [str(row["state"]) for row in rows] == ["delivered"]


# -- critique fixes ---------------------------------------------------------


def _token(reason: str) -> str:
    return re.search(r"Harness intake offer ([0-9a-f]{32})", reason).group(1)


def _execute(state: tuple[Path, Path], sql: str, *params: object) -> None:
    database = _open(state)
    try:
        with database.transaction() as connection:
            connection.execute(sql, params)
    finally:
        database.close()


def _hold_execution(state: tuple[Path, Path]) -> None:
    stamp = datetime.now(UTC).isoformat()
    _execute(
        state,
        "INSERT INTO system_operating_state(state_id, intent, phase, force, "
        "requested_by, reason, remaining_json, receipt_json, requested_at, "
        "updated_at, settled_at, version) VALUES (1, 'off', 'winding_down', 0, "
        "'operator', 'maintenance window', '[]', '{}', ?, ?, NULL, 1)",
        stamp,
        stamp,
    )


def test_a_sub_agent_never_defaults_to_the_lead_session(state, monkeypatch) -> None:
    _seed(state, seed_active_cell, seed_assignment)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SESSION)
    monkeypatch.setenv("CLAUDE_CODE_CHILD_SESSION", "1")
    before = _snapshot(state)

    result = _run(state, "next", "--json")

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["refused"] == "next_session_unresolved"
    assert "sub-agent" in payload["message"]
    assert _snapshot(state) == before
    # An explicit --session is still honoured.
    assert json.loads(_next(state).stdout)["outcome"] == "taken"


def test_the_stop_hook_command_binds_its_exact_offer(state) -> None:
    _seed(state, seed_active_cell, seed_assignment)
    token = _token(_stop_offer(state))

    payload = json.loads(_next(state, offer=token).stdout)

    assert payload["outcome"] == "taken"
    assert payload["packet_id"] == ASSIGNMENT_ID
    assert _delivery(state, ASSIGNMENT_ID) == ("delivered", None)


def test_a_mismatched_offer_token_is_refused_with_zero_writes(state) -> None:
    _seed(state, seed_active_cell, seed_assignment)
    token = _token(_stop_offer(state))
    before = _snapshot(state)

    result = _next(state, offer="0" * 32)

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["refused"] == "next_offer_mismatch"
    assert payload["refusal"]["code"] == "next_offer_mismatch"
    assert _snapshot(state) == before
    assert _delivery(state, ASSIGNMENT_ID) == ("offered", token)
    # Replaying the Stop-hook line after it was taken refuses too.
    assert json.loads(_next(state, offer=token).stdout)["outcome"] == "taken"
    replay = _next(state, offer=token)
    assert replay.exit_code == 1
    assert json.loads(replay.stdout)["refused"] == "next_offer_mismatch"


def test_an_expired_offer_is_re_leased_through_the_channel_check(state) -> None:
    _seed(state, seed_active_cell, seed_assignment)
    token = _token(_stop_offer(state))
    expired = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    _execute(
        state,
        "UPDATE lead_intake_deliveries SET offered_at = ? WHERE packet_id = ?",
        expired,
        ASSIGNMENT_ID,
    )

    def fresh_event(database: Database) -> None:
        seed_channel_event(
            database,
            kind=ASSIGNMENT_READY,
            packet_id=ASSIGNMENT_ID,
            published_at=datetime.now(UTC),
            event_id="channel-event-expired",
        )

    _seed(state, fresh_event)

    payload = json.loads(_next(state).stdout)

    # The expired lease is not reused: ``next_offer`` saw the channel
    # owns the packet now, so nothing was acknowledged.
    assert payload["outcome"] == "waiting"
    assert payload["acknowledged"] is False
    assert _delivery(state, ASSIGNMENT_ID) == ("offered", token)


def test_an_expired_offer_is_re_leased_under_a_new_token(state) -> None:
    _seed(state, seed_active_cell, seed_assignment)
    token = _token(_stop_offer(state))
    _execute(
        state,
        "UPDATE lead_intake_deliveries SET offered_at = ? WHERE packet_id = ?",
        (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        ASSIGNMENT_ID,
    )

    payload = json.loads(_next(state).stdout)

    assert payload["outcome"] == "taken"
    assert _delivery(state, ASSIGNMENT_ID) == ("delivered", None)
    # The old token names no lease any more.
    assert json.loads(_next(state, offer=token).stdout)["refused"] == (
        "next_offer_mismatch"
    )


def test_a_fresh_activation_under_a_system_hold_names_the_hold(
    state, tmp_path: Path
) -> None:
    assignment_id = _seed_composed_target(state, tmp_path)
    token = _token(_stop_offer(state))
    # The hold lands after the offer: the Stop hook stays quiet under a hold.
    _hold_execution(state)
    before = _snapshot(state)

    payload = json.loads(_next(state).stdout)

    assert payload["refused"] == "offer_activation_refused"
    assert payload["blocker"]["reason"] == "system_hold"
    assert "maintenance window" in payload["blocker"]["detail"]
    assert _delivery(state, assignment_id) == ("offered", token)
    assert _snapshot(state) == before


def test_a_replay_under_a_system_hold_reports_the_real_reason(
    state, tmp_path: Path
) -> None:
    assignment_id = _seed_composed_target(state, tmp_path)
    _execute(
        state,
        "UPDATE admitted_issues SET state = 'in_development' WHERE issue_id = ?",
        FALLBACK_COMPOSED_ISSUE,
    )
    _execute(
        state,
        "UPDATE worktree_leases SET state = 'reclaiming' WHERE issue_id = ?",
        FALLBACK_COMPOSED_ISSUE,
    )
    _stop_offer(state)
    _hold_execution(state)
    before = _snapshot(state)

    result = _next(state)

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["refused"] == "offer_activation_refused"
    # A replay is exempt from the hold: the real blocker is the lease,
    # printed verbatim, never "execution is held".
    assert payload["blocker"]["reason"] == "activation_refused"
    assert "held" not in payload["blocker"]["detail"]
    assert "attachable worktree lease" in payload["blocker"]["detail"]
    assert _delivery(state, assignment_id)[0] == "offered"
    assert _snapshot(state) == before


def test_a_retired_offer_reports_nothing_to_do(state, tmp_path: Path) -> None:
    assignment_id = _seed_composed_target(state, tmp_path)
    _stop_offer(state)
    _execute(
        state,
        "UPDATE admitted_issues SET state = 'done' WHERE issue_id = ?",
        FALLBACK_COMPOSED_ISSUE,
    )

    result = _next(state)

    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["outcome"] == "nothing"
    assert payload["next"] == "nothing to do"
    assert "retired" in payload["summary"]
    assert _delivery(state, assignment_id)[0] == "superseded"


def test_a_stale_channel_event_is_never_named_as_the_channel_ack(state) -> None:
    stale_at = datetime.now(UTC) - timedelta(
        seconds=CHANNEL_EVENT_FALLBACK_SECONDS + 60
    )

    def events(database: Database) -> None:
        seed_channel_event(
            database,
            kind=ASSIGNMENT_READY,
            packet_id="a" * 32,
            published_at=stale_at,
            event_id="channel-event-stale",
        )
        seed_channel_event(
            database,
            kind=ASSIGNMENT_READY,
            packet_id=ASSIGNMENT_ID,
            published_at=datetime.now(UTC),
            event_id="channel-event-fresh",
        )

    _seed(state, seed_active_cell, seed_assignment, events)

    payload = json.loads(_next(state).stdout)

    assert payload["outcome"] == "waiting"
    assert payload["packet_id"] == ASSIGNMENT_ID
    assert "channel-event-fresh" in payload["next"]
    assert "channel-event-stale" not in payload["next"]
