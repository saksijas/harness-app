"""INFRA-597: a pane input is settled once the turn that received it ran.

A prompt typed into a seat's pane mints a ``lead_input.received``
operation at ``UserPromptSubmit``. Before this change every such record
was offered back through the Stop hook as ``HERMES_CONTROL_READY``, one
blocking Stop per record, and ``intake-fetch`` refused it. These tests
drive the real boundaries: the ``UserPromptSubmit`` recorder
(``native_intent.handle_hook_payload``, what ``cmux-hook`` calls), the
``intake-poll`` and ``stop-callback`` Stop hooks and ``intake-fetch``
through ``cli.main``, against a migrated state database.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path

import pytest

from hermes_orchestrator import cli as cli_module
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.intent_revision import unreconciled_inputs
from hermes_orchestrator.native_intent import (
    SEEN_BY_TURN_DISPOSITION,
    SUPERSEDED_DISPOSITION,
    handle_hook_payload,
    settle_seen_inputs,
)
from tests.test_cli import (
    _FakeHookStdin,
    _seed_idle_dispatch,
    _write_fake_cmux_bin,
    base_arguments,
    invoke,
)
from tests.test_lead_intake import SESSION

SUCCESSOR = "12345678-1234-4234-8234-123456789abc"


def _state_db(configured_repo: tuple[Path, Path]) -> Database:
    return Database.open(configured_repo[1] / "state.db")


def _seed(configured_repo: tuple[Path, Path]) -> None:
    # A bound 'demo' cell (cell-demo / max-a / SESSION) with an active
    # channel registration and no admitted issue, so the idle dispatch
    # composes nothing and the only candidate is the pane input.
    _seed_idle_dispatch(configured_repo[1], with_issue=False, pressure=None)


def _type_prompt(database: Database, session: str, prompt: str) -> str:
    receipt = handle_hook_payload(
        database,
        json.dumps(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": session,
                "prompt": prompt,
            }
        ).encode("utf-8"),
    )
    assert receipt is not None and receipt.kind == "human", receipt
    assert receipt.operation_id is not None
    return receipt.operation_id


def _stop(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    session: str = SESSION,
) -> dict[str, object] | None:
    """One Stop through the real ``intake-poll`` hook; the block decision
    or ``None`` for a silent allow."""

    monkeypatch.setattr(
        cli_module.sys,
        "stdin",
        StringIO(json.dumps({"session_id": session, "hook_event_name": "Stop"})),
    )
    result = invoke([*base_arguments(configured_repo), "intake-poll"])
    assert result.exit_code == 0, result.stderr
    return json.loads(result.stdout) if result.stdout.strip() else None


def _op_state(database: Database, operation_id: str) -> str:
    return str(
        database.scalar(
            "SELECT state FROM control_operations WHERE operation_id = ?",
            (operation_id,),
        )
    )


def _seen_receipts(database: Database, operation_id: str) -> list[dict[str, object]]:
    return [
        json.loads(str(row["payload_json"]))
        for row in database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'lead_input.reconciled' AND aggregate_id = ? ORDER BY sequence",
            (operation_id,),
        ).fetchall()
    ]


def _journal_old_stop(database: Database, session: str) -> None:
    """The ``lead_turn.stopped`` event the Stop hook has always journaled,
    written directly: the shape a backlog minted before this change has
    (Stops recorded, nothing settled)."""

    events = EventStore(database)
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="lead_turn.stopped",
                aggregate_type="lead_session",
                aggregate_id=session,
                actor="lead",
                payload={},
            ),
        )


def _rotate_to_successor(database: Database) -> None:
    """The rotation transfer's own shape: swap the cell's session and
    carry its seat-following rows in the same transaction, then give the
    successor its own active channel registration."""

    now = datetime.now(UTC).isoformat()
    control = ControlOperations(database, events=EventStore(database))
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET session_id = ?, updated_at = ? "
            "WHERE cell_id = 'cell-demo'",
            (SUCCESSOR, now),
        )
        control.readdress_to_session_in(
            connection, cell_id="cell-demo", session_id=SUCCESSOR
        )
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, "
            "profile_alias, generation, state, connected_at"
            ") VALUES (?, 'demo', 'cell-demo', ?, 'max-a', 2, 'active', ?)",
            (f"registration-{SUCCESSOR}", SUCCESSOR, now),
        )


def test_prompt_followed_by_its_turn_is_settled_and_never_offered(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(configured_repo)
    database = _state_db(configured_repo)
    try:
        operation_id = _type_prompt(database, SESSION, "use the other table")
        assert unreconciled_inputs(database, SESSION) == (operation_id,)
    finally:
        database.close()

    assert _stop(configured_repo, monkeypatch) is None

    database = _state_db(configured_repo)
    try:
        assert _op_state(database, operation_id) == "acknowledged"
        assert unreconciled_inputs(database, SESSION) == ()
        [receipt] = _seen_receipts(database, operation_id)
        stop_event_id = database.scalar(
            "SELECT event_id FROM events WHERE event_type = "
            "'lead_turn.stopped' AND aggregate_id = ?",
            (SESSION,),
        )
        input_event_id = database.scalar(
            "SELECT event_id FROM events WHERE event_type = "
            "'lead_prompt.submitted' AND aggregate_id = ?",
            (SESSION,),
        )
        assert receipt == {
            "session_id": SESSION,
            "cell_id": "cell-demo",
            "project_key": "demo",
            "disposition": SEEN_BY_TURN_DISPOSITION,
            "input_event_id": str(input_event_id),
            "received_by_session_id": SESSION,
            "stop_event_id": str(stop_event_id),
        }
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM lead_intake_deliveries WHERE packet_id = ?",
                (operation_id,),
            )
            == 0
        )
    finally:
        database.close()

    # Replay: a further Stop offers nothing and writes no second receipt.
    assert _stop(configured_repo, monkeypatch) is None
    database = _state_db(configured_repo)
    try:
        assert len(_seen_receipts(database, operation_id)) == 1
        assert settle_seen_inputs(database, session_id=SESSION) == ()
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = "
                "'control_operation.acknowledged' AND aggregate_id = ?",
                (operation_id,),
            )
            == 1
        )
    finally:
        database.close()


def test_a_prompt_typed_after_the_stop_stays_published_until_its_own_turn(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attribution is by journal order on the receiving session: a Stop
    older than the prompt proves nothing about it."""

    _seed(configured_repo)
    database = _state_db(configured_repo)
    try:
        _journal_old_stop(database, SESSION)
        operation_id = _type_prompt(database, SESSION, "and then this")
        assert settle_seen_inputs(database, session_id=SESSION) == ()
        assert _op_state(database, operation_id) == "published"
        assert _seen_receipts(database, operation_id) == []
    finally:
        database.close()


def test_input_reconciled_first_is_left_to_the_lead(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Competing mutation: a ``reconcile_input``-style acknowledgement
    that lands first wins; the Stop writes nothing for that operation."""

    _seed(configured_repo)
    database = _state_db(configured_repo)
    try:
        operation_id = _type_prompt(database, SESSION, "pause the parser work")
        assert ControlOperations(database, events=EventStore(database)).acknowledge(
            operation_id, session_id=SESSION
        )
    finally:
        database.close()

    assert _stop(configured_repo, monkeypatch) is None
    database = _state_db(configured_repo)
    try:
        assert _seen_receipts(database, operation_id) == []
    finally:
        database.close()


def test_unattributable_prompt_is_offered_once_and_fetchable(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prompt the predecessor session received but never ran a turn
    for is carried to the successor by rotation: no turn of its receiving
    session ran, so it is offered -- once -- and ``intake-fetch`` returns
    its record instead of refusing."""

    _seed(configured_repo)
    database = _state_db(configured_repo)
    try:
        operation_id = _type_prompt(database, SESSION, "stop, wrong branch")
        _rotate_to_successor(database)
        assert unreconciled_inputs(database, SUCCESSOR) == (operation_id,)
    finally:
        database.close()

    decision = _stop(configured_repo, monkeypatch, session=SUCCESSOR)
    assert decision is not None and decision["decision"] == "block"
    assert f"HERMES_CONTROL_READY {operation_id}" in str(decision["reason"])

    fetched = invoke(
        [
            *base_arguments(configured_repo),
            "intake-fetch",
            "--session",
            SUCCESSOR,
            "--packet",
            operation_id,
        ]
    )
    assert fetched.exit_code == 0, fetched.stderr
    record = json.loads(fetched.stdout)
    database = _state_db(configured_repo)
    try:
        input_event_id = database.scalar(
            "SELECT event_id FROM events WHERE event_type = "
            "'lead_prompt.submitted' AND aggregate_id = ?",
            (SESSION,),
        )
    finally:
        database.close()
    assert record["packet"] == operation_id
    assert record["kind"] == "lead_input.received"
    assert record["session"] == SUCCESSOR
    assert record["state"] == "published"
    assert record["input_event_id"] == str(input_event_id)
    assert record["length"] == len("stop, wrong branch")
    assert "stop, wrong branch" not in fetched.stdout  # never the text

    # A foreign session is still refused, with nothing written.
    foreign = invoke(
        [
            *base_arguments(configured_repo),
            "intake-fetch",
            "--session",
            SESSION,
            "--packet",
            operation_id,
        ]
    )
    assert foreign.exit_code == 1
    assert "no pane input record is bound to this session" in foreign.stderr

    # The second Stop does not re-offer it (the first offer was never
    # even acknowledged), and it stays for reconcile_input.
    assert _stop(configured_repo, monkeypatch, session=SUCCESSOR) is None
    database = _state_db(configured_repo)
    try:
        assert _op_state(database, operation_id) == "published"
        assert unreconciled_inputs(database, SUCCESSOR) == (operation_id,)
        assert _seen_receipts(database, operation_id) == []
    finally:
        database.close()


def test_outage_backlog_never_blocks_one_stop_per_record(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The daemon-outage shape: N prompts each followed by a journaled
    Stop, nothing settled. The next composite ``stop-callback`` settles
    all of them in one pass and blocks zero times."""

    _seed(configured_repo)
    count = 7
    database = _state_db(configured_repo)
    try:
        operation_ids = []
        for index in range(count):
            operation_ids.append(
                _type_prompt(database, SESSION, f"backlog prompt {index}")
            )
            _journal_old_stop(database, SESSION)
        assert len(unreconciled_inputs(database, SESSION)) == count
    finally:
        database.close()

    record_dir = tmp_path / "cmux-records"
    cmux_bin = tmp_path / "cmux"
    _write_fake_cmux_bin(cmux_bin, record_dir)
    monkeypatch.delenv("CMUX_CLAUDE_HOOK_CMUX_BIN", raising=False)
    monkeypatch.delenv("CMUX_BUNDLED_CLI_PATH", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CMUX_CLAUDE_HOOKS_DISABLED", "1")
    blocks = 0
    for _ in range(count):
        monkeypatch.setattr(
            cli_module.sys,
            "stdin",
            _FakeHookStdin(
                json.dumps({"session_id": SESSION, "hook_event_name": "Stop"}).encode(
                    "utf-8"
                )
            ),
        )
        result = invoke(
            [
                *base_arguments(configured_repo),
                "stop-callback",
                "--cmux-bin",
                str(cmux_bin),
            ]
        )
        assert result.exit_code == 0, result.stderr
        if result.stdout.strip() and json.loads(result.stdout).get("decision") == (
            "block"
        ):
            blocks += 1
    assert blocks == 0

    database = _state_db(configured_repo)
    try:
        assert unreconciled_inputs(database, SESSION) == ()
        for operation_id in operation_ids:
            [receipt] = _seen_receipts(database, operation_id)
            assert receipt["disposition"] == SEEN_BY_TURN_DISPOSITION
    finally:
        database.close()


def test_unattributable_backlog_offers_only_the_newest_once(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(configured_repo)
    database = _state_db(configured_repo)
    try:
        operation_ids = [
            _type_prompt(database, SESSION, f"unrun prompt {index}")
            for index in range(5)
        ]
        _rotate_to_successor(database)
    finally:
        database.close()

    decisions = [
        _stop(configured_repo, monkeypatch, session=SUCCESSOR) for _ in range(5)
    ]
    blocks = [decision for decision in decisions if decision is not None]
    assert len(blocks) == 1
    assert f"HERMES_CONTROL_READY {operation_ids[-1]}" in str(blocks[0]["reason"])
    database = _state_db(configured_repo)
    try:
        # Every one stays for the operator's reconcile_input path.
        assert unreconciled_inputs(database, SUCCESSOR) == tuple(operation_ids)
    finally:
        database.close()


def _reconcile(
    configured_repo: tuple[Path, Path],
    operation_id: str,
    session: str,
    disposition: str = "no_change",
) -> dict[str, object]:
    """One ``reconcile_input`` through the real ``hermes-command``."""

    request = json.dumps(
        {
            "intent": "reconcile_input",
            "operation_id": operation_id,
            "session_id": session,
            "disposition": disposition,
        }
    )
    result = invoke(
        [*base_arguments(configured_repo), "hermes-command", "--json", request]
    )
    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["code"] == "accepted", payload
    return payload["state"]


def _event_count(database: Database) -> int:
    return int(database.scalar("SELECT count(*) FROM events"))


def test_newer_seen_input_supersedes_a_carried_backlog_in_the_same_stop(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique F2 (auto path): inputs a rotation carried to the successor
    no turn of theirs ran. The successor's own prompt, settled at its
    Stop, supersedes every one of them in that same transaction -- none
    comes back one per reconcile."""

    _seed(configured_repo)
    database = _state_db(configured_repo)
    try:
        carried = [
            _type_prompt(database, SESSION, f"carried prompt {index}")
            for index in range(3)
        ]
        _rotate_to_successor(database)
        own = _type_prompt(database, SUCCESSOR, "the successor's own prompt")
    finally:
        database.close()

    assert _stop(configured_repo, monkeypatch, session=SUCCESSOR) is None
    database = _state_db(configured_repo)
    try:
        assert unreconciled_inputs(database, SUCCESSOR) == ()
        assert _op_state(database, own) == "acknowledged"
        assert [r["disposition"] for r in _seen_receipts(database, own)] == [
            SEEN_BY_TURN_DISPOSITION
        ]
        own_event = json.loads(
            str(
                database.scalar(
                    "SELECT result_json FROM control_operations WHERE operation_id = ?",
                    (own,),
                )
            )
        )["input_event_id"]
        for operation_id in carried:
            assert _op_state(database, operation_id) == "acknowledged"
            (receipt,) = _seen_receipts(database, operation_id)
            assert receipt["disposition"] == SUPERSEDED_DISPOSITION
            assert receipt["session_id"] == SUCCESSOR
            assert receipt["superseded_by_operation_id"] == own
            assert receipt["superseded_by_event_id"] == own_event
        # One transaction: the four settles' eight events are contiguous.
        marks = ",".join("?" * 4)
        sequences = [
            int(row["sequence"])
            for row in database.execute(
                "SELECT sequence FROM events WHERE event_type IN "
                "('control_operation.acknowledged', 'lead_input.reconciled') "
                f"AND aggregate_id IN ({marks}) ORDER BY sequence",
                (*carried, own),
            ).fetchall()
        ]
        assert len(sequences) == 8
        assert sequences[-1] - sequences[0] == 7
    finally:
        database.close()

    # Replay: nothing further to settle or write.
    database = _state_db(configured_repo)
    try:
        before = _event_count(database)
        assert settle_seen_inputs(database, session_id=SUCCESSOR) == ()
        assert _event_count(database) == before
    finally:
        database.close()


def test_reconciling_the_newest_carried_input_supersedes_the_older_ones(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique F2 (reconcile path): the lead's ``reconcile_input`` on the
    newest carried input settles every older carried input as
    ``superseded`` in the same call, through the same CAS."""

    _seed(configured_repo)
    database = _state_db(configured_repo)
    try:
        carried = [
            _type_prompt(database, SESSION, f"carried prompt {index}")
            for index in range(3)
        ]
        _rotate_to_successor(database)
    finally:
        database.close()

    state = _reconcile(configured_repo, carried[-1], SUCCESSOR)
    assert state["disposition"] == "no_change"
    assert state["superseded_older_inputs"] == carried[:-1]
    assert state["unreconciled_inputs"] == []
    database = _state_db(configured_repo)
    try:
        for operation_id in carried[:-1]:
            (receipt,) = _seen_receipts(database, operation_id)
            assert receipt["disposition"] == SUPERSEDED_DISPOSITION
            assert receipt["superseded_by_operation_id"] == carried[-1]
    finally:
        database.close()

    # A superseded older input reports its receipt for a non-controlling
    # disposition, and still refuses to be the basis of 'superseded'.
    stale = _reconcile(configured_repo, carried[0], SUCCESSOR, "stale")
    assert stale["disposition"] == SUPERSEDED_DISPOSITION
    assert stale["already_settled"] is True
    refused = invoke(
        [
            *base_arguments(configured_repo),
            "hermes-command",
            "--json",
            json.dumps(
                {
                    "intent": "reconcile_input",
                    "operation_id": carried[0],
                    "session_id": SUCCESSOR,
                    "disposition": "superseded",
                    "reference": "assignment-anything",
                }
            ),
        ]
    )
    assert json.loads(refused.stdout)["code"] == "rejected"

    # The offer loop has nothing left to show one per Stop.
    assert _stop(configured_repo, monkeypatch, session=SUCCESSOR) is None


def test_reconcile_after_auto_settle_reports_the_existing_receipt(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique F4: ``reconcile_input`` on an input its own Stop already
    settled is an idempotent no-op reporting the ``seen_by_turn``
    receipt -- never a refusal, never a second write. A different
    session still refuses."""

    _seed(configured_repo)
    database = _state_db(configured_repo)
    try:
        operation_id = _type_prompt(database, SESSION, "use the other table")
    finally:
        database.close()
    assert _stop(configured_repo, monkeypatch) is None

    database = _state_db(configured_repo)
    try:
        receipt_event_id = str(
            database.scalar(
                "SELECT event_id FROM events WHERE event_type = "
                "'lead_input.reconciled' AND aggregate_id = ?",
                (operation_id,),
            )
        )
        before = _event_count(database)
    finally:
        database.close()

    for _attempt in range(2):
        state = _reconcile(configured_repo, operation_id, SESSION)
        assert state["disposition"] == SEEN_BY_TURN_DISPOSITION
        assert state["requested_disposition"] == "no_change"
        assert state["already_settled"] is True
        assert state["receipt_event_id"] == receipt_event_id
        assert state["unreconciled_inputs"] == []

    request = json.dumps(
        {
            "intent": "reconcile_input",
            "operation_id": operation_id,
            "session_id": SUCCESSOR,
            "disposition": "no_change",
        }
    )
    refused = invoke(
        [*base_arguments(configured_repo), "hermes-command", "--json", request]
    )
    assert json.loads(refused.stdout)["code"] != "accepted"

    database = _state_db(configured_repo)
    try:
        assert _event_count(database) == before
    finally:
        database.close()


def test_stop_settle_failure_writes_one_stderr_diagnostic(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique F5: a settle exception on the Stop path never fails the
    hook, and leaves exactly one stderr line naming the session."""

    import hermes_orchestrator.native_intent as native_intent

    _seed(configured_repo)

    real = native_intent.settle_seen_inputs
    calls: list[int] = []

    def boom(*args: object, **kwargs: object) -> tuple[str, ...]:
        # Only the Stop path's own call (the first) fails; the offer
        # loop's later call runs for real.
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("disk is gone")
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(native_intent, "settle_seen_inputs", boom)
    monkeypatch.setattr(
        cli_module.sys,
        "stdin",
        StringIO(json.dumps({"session_id": SESSION, "hook_event_name": "Stop"})),
    )
    result = invoke([*base_arguments(configured_repo), "intake-poll"])
    assert result.exit_code == 0
    lines = [
        line
        for line in result.stderr.splitlines()
        if "pane-input settle failed" in line
    ]
    assert lines == [
        f"intake-poll: pane-input settle failed for session {SESSION}: "
        "RuntimeError: disk is gone"
    ]
