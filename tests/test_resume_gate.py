"""The SendMessage PreToolUse resume gate (correction d1dc74cc,
``docs/infra-359-active-workers.md`` section 7.1 "Resume").

Every :func:`~hermes_orchestrator.resume_gate.decide_resume` case named
in the review contract (``docs/review-contract.md``) that applies to
this operation: normal success, duplicate/replay, stale/foreign
identity, an already-running child, the configured cap, and a
competing mutation."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.resume_gate import ResumeDecision, decide_resume

NOW = datetime(2026, 9, 16, 12, tzinfo=UTC)
SESSION = "11111111-2222-4333-8444-555555555555"
FOREIGN_SESSION = "99999999-9999-4999-8999-999999999999"
CHILD = "a9fec22336141123b"
CELL = "cell-infra-359"
PROJECT = "demo"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def fixed_limit(limit: int):
    def _limit_for(_project_key: str) -> int:
        return limit

    return _limit_for


def seed_active_cell(
    database: Database,
    *,
    session_id: str = SESSION,
    cell_id: str = CELL,
    project_key: str = PROJECT,
    state: str = "active",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES (?, ?, ?, 'max-c', ?, ?, ?)",
            (
                cell_id,
                project_key,
                state,
                session_id,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def seed_execution(
    database: Database,
    *,
    session_id: str = SESSION,
    child_id: str = CHILD,
    execution: int,
    state: str,
    tool_use_id: str | None = None,
    stop_observed: int = 1,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children("
            "session_id, child_id, execution, state, started_at, "
            "completed_at, tool_use_id, stop_observed) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                child_id,
                execution,
                state,
                NOW.isoformat(),
                NOW.isoformat() if state == "completed" else None,
                tool_use_id,
                stop_observed,
            ),
        )


def durable_snapshot(database: Database) -> dict[str, list[tuple[object, ...]]]:
    """Every row of every table -- 'zero writes' is proved, not assumed."""

    tables = [
        str(row[0])
        for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    return {
        table: sorted(
            (
                tuple(row)
                for row in database.execute(f"SELECT * FROM {table}").fetchall()
            ),
            key=repr,
        )
        for table in tables
    }


def event_count(database: Database, event_type: str) -> int:
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ?", (event_type,)
        )
    )


def test_an_unmanaged_session_is_inert(database: Database) -> None:
    """No active ``project_cells`` row bound to this session at all --
    the hook must stay inert exactly like ``child_started`` is for an
    ordinary human session."""

    before = durable_snapshot(database)

    decision = decide_resume(
        database,
        session_id=SESSION,
        tool_use_id="toolu_resume_1",
        target=CHILD,
        limit_for=fixed_limit(6),
        now=NOW,
    )

    assert decision == ResumeDecision(
        allowed=True,
        reason="unmanaged_session",
        reserved=False,
        child_id=None,
        execution=None,
    )
    assert durable_snapshot(database) == before


def test_a_stale_foreign_session_is_also_unmanaged(database: Database) -> None:
    """A session id that names no ``project_cells`` row at all (a stale
    or foreign identity) is indistinguishable from an ordinary unmanaged
    session -- both are inert, zero writes."""

    seed_active_cell(database)
    before = durable_snapshot(database)

    decision = decide_resume(
        database,
        session_id=FOREIGN_SESSION,
        tool_use_id="toolu_resume_1",
        target=CHILD,
        limit_for=fixed_limit(6),
        now=NOW,
    )

    assert decision.allowed is True
    assert decision.reason == "unmanaged_session"
    assert durable_snapshot(database) == before


def test_a_target_naming_no_managed_child_is_allowed_with_zero_writes(
    database: Database,
) -> None:
    """``target`` (SendMessage's ``to``) naming ``main``, a teammate, or
    any cross-session name that has no ``lead_children`` row at all in
    this session is allowed through untouched."""

    seed_active_cell(database)
    before = durable_snapshot(database)

    decision = decide_resume(
        database,
        session_id=SESSION,
        tool_use_id="toolu_resume_1",
        target="main",
        limit_for=fixed_limit(6),
        now=NOW,
    )

    assert decision == ResumeDecision(
        allowed=True,
        reason="not_a_managed_child",
        reserved=False,
        child_id=None,
        execution=None,
    )
    assert durable_snapshot(database) == before


def test_deactivating_the_cell_refuses_a_later_resume_as_stale(
    database: Database, tmp_path: Path
) -> None:
    """Correction 138928fb (P2): a second connection retires the
    session's cell before the gate runs -- the exact same active-cell
    predicate every lead hook shares reads the CURRENT state inside its
    own transaction, so ``_bound_cell`` returns no row. But this session
    was demonstrably managed (a ``lead_children`` row still names it, and
    the retired ``project_cells`` row still names it too), so the gate
    must refuse a FORMERLY managed session as ``stale_managed_session``,
    not silently allow it through as ``unmanaged_session`` (the prior
    defect: a stale identity could ride an ``allowed=True`` resume past
    whatever cap check the -- now wrong or nonexistent -- project would
    otherwise have run). Zero writes either way."""

    seed_active_cell(database)
    seed_execution(database, execution=1, state="completed")

    other = Database.open(tmp_path / "state.db")
    try:
        with other.transaction() as connection:
            connection.execute(
                "UPDATE project_cells SET state = 'retired' "
                "WHERE cell_id = ?",
                (CELL,),
            )
    finally:
        other.close()

    before = durable_snapshot(database)
    decision = decide_resume(
        database,
        session_id=SESSION,
        tool_use_id="toolu_resume_2",
        target=CHILD,
        limit_for=fixed_limit(6),
        now=NOW,
    )

    assert decision == ResumeDecision(
        allowed=False,
        reason="stale_managed_session",
        reserved=False,
        child_id=None,
        execution=None,
    )
    assert durable_snapshot(database) == before


def test_a_replaced_cell_with_no_child_history_is_also_stale(
    database: Database,
) -> None:
    """The ``project_cells`` row alone (no ``lead_children`` row at all
    yet) is enough to prove the session was managed once -- a cell
    retired (or replaced by a new cell row) before this child ever
    started is still a stale identity, never an unmanaged one."""

    seed_active_cell(database, state="retired")
    before = durable_snapshot(database)

    decision = decide_resume(
        database,
        session_id=SESSION,
        tool_use_id="toolu_resume_1",
        target=CHILD,
        limit_for=fixed_limit(6),
        now=NOW,
    )

    assert decision == ResumeDecision(
        allowed=False,
        reason="stale_managed_session",
        reserved=False,
        child_id=None,
        execution=None,
    )
    assert durable_snapshot(database) == before


def test_a_reservation_held_by_a_different_invocation_refuses(
    database: Database,
) -> None:
    """Correction 138928fb (P2): T1 reserves execution 2; a DIFFERENT
    invocation T2 is presented before SubagentStart ever consumes the
    reservation -- refused, typed ``reservation_held_by_other_invocation``,
    zero writes (never treated as replay just because SOME reservation
    exists for the child). Presenting the ORIGINAL T1 again is the exact
    replay it always was."""

    seed_active_cell(database)
    seed_execution(database, execution=1, state="completed")
    seed_execution(
        database,
        execution=2,
        state="reserved",
        tool_use_id="toolu_resume_t1",
    )
    before = durable_snapshot(database)

    other_invocation = decide_resume(
        database,
        session_id=SESSION,
        tool_use_id="toolu_resume_t2",
        target=CHILD,
        limit_for=fixed_limit(6),
        now=NOW,
    )
    assert other_invocation == ResumeDecision(
        allowed=False,
        reason="reservation_held_by_other_invocation",
        reserved=False,
        child_id=CHILD,
        execution=2,
    )
    assert durable_snapshot(database) == before

    replay = decide_resume(
        database,
        session_id=SESSION,
        tool_use_id="toolu_resume_t1",
        target=CHILD,
        limit_for=fixed_limit(6),
        now=NOW,
    )
    assert replay == ResumeDecision(
        allowed=True,
        reason="replay",
        reserved=False,
        child_id=CHILD,
        execution=2,
    )
    assert durable_snapshot(database) == before


def test_with_one_free_slot_it_reserves_the_next_execution(
    database: Database,
) -> None:
    """Normal success: the child's prior execution already completed,
    one slot is free -- the resume inserts execution 2 in state
    ``reserved``, bound to the SendMessage call's own ``tool_use_id``,
    and appends exactly one ``lead_child.resume_reserved`` event."""

    seed_active_cell(database)
    seed_execution(database, execution=1, state="completed")

    decision = decide_resume(
        database,
        session_id=SESSION,
        tool_use_id="toolu_resume_1",
        target=CHILD,
        limit_for=fixed_limit(1),
        now=NOW,
    )

    assert decision.allowed is True
    assert decision.reserved is True
    assert decision.reason == "reserved"
    assert decision.child_id == CHILD
    assert decision.execution == 2

    row = database.execute(
        "SELECT session_id, child_id, execution, state, started_at, "
        "completed_at, tool_use_id, stop_observed FROM lead_children "
        "WHERE execution = 2"
    ).fetchone()
    assert tuple(row) == (
        SESSION,
        CHILD,
        2,
        "reserved",
        NOW.isoformat(),
        None,
        "toolu_resume_1",
        1,
    )
    assert event_count(database, "lead_child.resume_reserved") == 1
    events = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'lead_child.resume_reserved'"
    ).fetchall()
    assert len(events) == 1


def test_a_replayed_identical_payload_is_a_structural_no_op(
    database: Database,
) -> None:
    """The exact same SendMessage delivered twice (Claude Code retry,
    or a re-delivered hook) commits nothing the second time -- the
    ``reserved`` row from the first call satisfies the replay check
    before any write is attempted."""

    seed_active_cell(database)
    seed_execution(database, execution=1, state="completed")

    first = decide_resume(
        database,
        session_id=SESSION,
        tool_use_id="toolu_resume_1",
        target=CHILD,
        limit_for=fixed_limit(1),
        now=NOW,
    )
    assert first.reserved is True
    after_first = durable_snapshot(database)

    second = decide_resume(
        database,
        session_id=SESSION,
        tool_use_id="toolu_resume_1",
        target=CHILD,
        limit_for=fixed_limit(1),
        now=NOW,
    )

    assert second.allowed is True
    assert second.reason == "replay"
    assert second.reserved is False
    assert second.execution == 2
    assert durable_snapshot(database) == after_first


def test_a_replay_after_start_is_also_a_no_op(database: Database) -> None:
    """Once ``SubagentStart`` has already moved the row to ``started``
    (a separate slice's concern, simulated here directly), a
    re-delivered identical SendMessage payload is still recognized as
    replay by its bound ``tool_use_id`` -- never re-reserved, and never
    mistaken for a NEW resume of a running child."""

    seed_active_cell(database)
    seed_execution(
        database,
        execution=1,
        state="started",
        tool_use_id="toolu_resume_1",
    )
    before = durable_snapshot(database)

    decision = decide_resume(
        database,
        session_id=SESSION,
        tool_use_id="toolu_resume_1",
        target=CHILD,
        limit_for=fixed_limit(1),
        now=NOW,
    )

    assert decision.allowed is True
    assert decision.reason == "replay"
    assert decision.reserved is False
    assert durable_snapshot(database) == before


def test_a_child_currently_running_is_allowed_and_journaled_without_a_row(
    database: Database,
) -> None:
    """The child has an open ``started`` execution under a DIFFERENT
    invocation -- the message reaches a running child, so no
    reservation is written; one ``lead_child.resume_unreserved`` event
    makes the decision durably visible."""

    seed_active_cell(database)
    seed_execution(
        database, execution=1, state="started", tool_use_id="toolu_launch"
    )
    before_children = durable_snapshot(database)["lead_children"]

    decision = decide_resume(
        database,
        session_id=SESSION,
        tool_use_id="toolu_resume_new",
        target=CHILD,
        limit_for=fixed_limit(6),
        now=NOW,
    )

    assert decision.allowed is True
    assert decision.reason == "child_running"
    assert decision.reserved is False
    assert decision.execution == 1
    assert durable_snapshot(database)["lead_children"] == before_children
    assert event_count(database, "lead_child.resume_unreserved") == 1


def test_the_configured_cap_refuses_with_zero_writes(database: Database) -> None:
    """The project is already at its configured limit (a DIFFERENT
    child's live execution) -- the resume refuses with the same typed
    reason ``subagent_packets._reserve_in`` uses, and nothing is
    written: the count and the CAS run in the SAME transaction."""

    seed_active_cell(database)
    seed_execution(database, child_id="other-child", execution=1, state="started")
    seed_execution(database, execution=1, state="completed")
    before = durable_snapshot(database)

    decision = decide_resume(
        database,
        session_id=SESSION,
        tool_use_id="toolu_resume_1",
        target=CHILD,
        limit_for=fixed_limit(1),
        now=NOW,
    )

    assert decision == ResumeDecision(
        allowed=False,
        reason="active child limit reached (1)",
        reserved=False,
        child_id=CHILD,
        execution=None,
    )
    assert durable_snapshot(database) == before


def test_two_connections_racing_the_same_resume_reserve_exactly_once(
    tmp_path: Path,
) -> None:
    """Competing mutation: two connections deliver the SAME SendMessage
    resume (the natural Claude Code retry shape -- identical session,
    child, and ``tool_use_id``) at once. ``BEGIN IMMEDIATE`` serializes
    them; migration 0113's partial unique indexes (at most one
    ``reserved`` row per child) make the loser's outcome an ordinary
    replay, never a constraint-violation exception, and exactly one
    execution is reserved."""

    db_path = tmp_path / "state.db"
    seed = Database.open(db_path)
    try:
        seed_active_cell(seed)
        seed_execution(seed, execution=1, state="completed")
    finally:
        seed.close()

    results: list[ResumeDecision] = []
    errors: list[BaseException] = []
    lock = threading.Lock()
    start = threading.Barrier(2)

    def worker() -> None:
        thread_database = Database.open(db_path)
        try:
            start.wait()
            decision = decide_resume(
                thread_database,
                session_id=SESSION,
                tool_use_id="toolu_resume_race",
                target=CHILD,
                limit_for=fixed_limit(1),
                now=NOW,
            )
            with lock:
                results.append(decision)
        except BaseException as error:  # pragma: no cover - failure path
            with lock:
                errors.append(error)
        finally:
            thread_database.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, errors
    assert len(results) == 2
    assert all(result.allowed for result in results)
    reserved = [result for result in results if result.reserved]
    replayed = [result for result in results if result.reason == "replay"]
    assert len(reserved) == 1
    assert len(replayed) == 1

    verify = Database.open(db_path)
    try:
        rows = verify.execute(
            "SELECT child_id, execution FROM lead_children WHERE state = 'reserved'"
        ).fetchall()
        assert len(rows) == 1
        assert event_count(verify, "lead_child.resume_reserved") == 1
    finally:
        verify.close()


def test_two_connections_racing_the_last_slot_for_different_children(
    tmp_path: Path,
) -> None:
    """Competing mutation, project-wide: two connections race the
    project's last configured slot resuming TWO DIFFERENT children at
    once. Both run ``decide_resume``'s single ``BEGIN IMMEDIATE``
    transaction, which re-proves ``active_workers(project).count``
    (``execution_occupancy.ACTIVE_EXECUTION_STATES`` now includes
    ``reserved`` -- section 7.3's formula) against the SAME resolved
    limit before writing, so ``BEGIN IMMEDIATE`` serialization makes the
    second racer's re-proof observe the first racer's already-committed
    reservation. Exactly one of the two children ends up reserved.
    """

    db_path = tmp_path / "state.db"
    seed = Database.open(db_path)
    try:
        seed_active_cell(seed)
        seed_execution(seed, child_id="child-a", execution=1, state="completed")
        seed_execution(seed, child_id="child-b", execution=1, state="completed")
    finally:
        seed.close()

    results: list[ResumeDecision] = []
    errors: list[BaseException] = []
    lock = threading.Lock()
    start = threading.Barrier(2)

    def worker(child_id: str, tool_use_id: str) -> None:
        thread_database = Database.open(db_path)
        try:
            start.wait()
            decision = decide_resume(
                thread_database,
                session_id=SESSION,
                tool_use_id=tool_use_id,
                target=child_id,
                limit_for=fixed_limit(1),
                now=NOW,
            )
            with lock:
                results.append(decision)
        except BaseException as error:  # pragma: no cover - failure path
            with lock:
                errors.append(error)
        finally:
            thread_database.close()

    threads = [
        threading.Thread(target=worker, args=("child-a", "toolu_race_a")),
        threading.Thread(target=worker, args=("child-b", "toolu_race_b")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, errors
    assert len(results) == 2
    reserved = [result for result in results if result.reserved]
    refused = [result for result in results if not result.allowed]
    assert len(reserved) == 1
    assert len(refused) == 1
    assert refused[0].reason == "active child limit reached (1)"

    verify = Database.open(db_path)
    try:
        reserved_rows = verify.execute(
            "SELECT child_id FROM lead_children WHERE state = 'reserved'"
        ).fetchall()
    finally:
        verify.close()
    assert len(reserved_rows) == 1
    assert str(reserved_rows[0]["child_id"]) in {"child-a", "child-b"}
