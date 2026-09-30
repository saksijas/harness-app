"""INFRA-563 slice A: one open response-watchdog decision per
(raiser, seat, session, issue, condition), resolved by the harness with a
receipt once that condition clears.

Every test drives the real entry points -- ``ResponseWatchdog.tick()``
and the daemon's own ``_run_daemon`` maintenance tick wired to it --
against a migrated database (``Database.open``) with distinct session
and issue ids. Fixtures and seeding helpers are the reviewed ones from
``tests/test_response_watchdog.py``.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

import tests.test_response_watchdog as _watchdog_suite
from hermes_orchestrator.cells import ProjectCellService
from hermes_orchestrator.cli import _run_daemon
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.db import Database
from hermes_orchestrator.operator_decisions import (
    DecisionRefused,
    OperatorDecisions,
)
from hermes_orchestrator.profiles import ProfileRegistry
from hermes_orchestrator.response_watchdog import (
    ResponseWatchdog,
    condition_request_key,
    correlation_id_for_channel_event,
)
from tests.test_account_switch import (
    FakeBarrier,
    FakeCredentialStore,
    _seed_switchable_cell,
)
from tests.test_cli import FakeService
from tests.test_cmux_surfaces import FRESH
from tests.test_response_watchdog import (
    CELL_ID,
    DEADLINE_SECONDS,
    NOW,
    PAST_PUBLISHED_AT,
    PROJECT_KEY,
    SESSION_ID,
    UNRELATED_SCREEN,
    Clock,
    FakePort,
    _make_watchdog,
    _seed_control_delivery,
    _seed_seat,
)

# The reviewed pytest fixtures of the watchdog suite, re-bound here by
# name so pytest registers them for this module.
database = _watchdog_suite.database
registry = _watchdog_suite.registry
bindings = _watchdog_suite.bindings
queue = _watchdog_suite.queue
cell_service = _watchdog_suite.cell_service

ISSUE_ID = "DEMO-101"
OTHER_CELL_ID = "cell-other"
OTHER_PROJECT_KEY = "other"
OTHER_SESSION_ID = "22222222-2222-4222-8222-222222222222"
OTHER_ISSUE_ID = "OTHER-202"
REPLACEMENT_SESSION_ID = "33333333-3333-4333-8333-333333333333"


class _SwitchableLoginProbe:
    def __init__(self, logged_in: bool = True) -> None:
        self.value = logged_in

    def logged_in(self, profile_alias: str) -> bool:
        return self.value


def _seed_issue(
    database: Database,
    *,
    issue_id: str = ISSUE_ID,
    project_key: str = PROJECT_KEY,
    cell_id: str = CELL_ID,
    session_id: str = SESSION_ID,
    state: str = "in_development",
) -> None:
    """The admitted issue plus the (acknowledged) assignment through
    which the watchdog's best-effort issue lookup names it."""

    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, state) "
            "VALUES (?, ?, 1, ?)",
            (issue_id, project_key, state),
        )
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, cell_id, "
            "session_id, profile_alias, instruction_id, queue_transition, "
            "state, created_at, updated_at, acknowledged_at) "
            "VALUES (?, 1, ?, ?, ?, ?, 'max-a', ?, 'none', 'acknowledged', "
            "?, ?, ?)",
            (
                f"asg-{issue_id}",
                project_key,
                issue_id,
                cell_id,
                session_id,
                f"ins-{issue_id}",
                stamp,
                stamp,
                stamp,
            ),
        )


def _watchdog(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    *,
    clock: Clock,
    screen: str = UNRELATED_SCREEN,
    login_probe: _SwitchableLoginProbe | None = None,
) -> ResponseWatchdog:
    return _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=FakePort(screen=screen),
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
        now=clock,
        login_probe=login_probe or _SwitchableLoginProbe(),
    )


def _deliver(
    database: Database,
    name: str,
    *,
    minutes_later: int = 0,
    cell_id: str = CELL_ID,
    session_id: str = SESSION_ID,
) -> str:
    _seed_control_delivery(
        database,
        event_id=f"evt-{name}",
        operation_id=name.ljust(32, "0"),
        published_at=PAST_PUBLISHED_AT + timedelta(minutes=minutes_later),
        cell_id=cell_id,
        session_id=session_id,
    )
    return f"evt-{name}"


def _pending(database: Database) -> list[dict[str, str]]:
    rows = database.execute(
        "SELECT decision_id, request_key, category, session_id, issue_id "
        "FROM operator_decisions WHERE status = 'pending' ORDER BY rowid"
    ).fetchall()
    return [dict(row) for row in rows]


def _decision(database: Database, decision_id: str) -> dict[str, str]:
    row = database.execute(
        "SELECT status, actor, answer FROM operator_decisions WHERE decision_id = ?",
        (decision_id,),
    ).fetchone()
    assert row is not None
    return dict(row)


def _receipts(database: Database) -> list[dict[str, object]]:
    rows = database.execute(
        "SELECT aggregate_id, correlation_id, actor, payload_json FROM events "
        "WHERE event_type = 'operator_decision.auto_resolved' ORDER BY sequence"
    ).fetchall()
    return [
        {
            "decision_id": row["aggregate_id"],
            "correlation_id": row["correlation_id"],
            "actor": row["actor"],
            **json.loads(row["payload_json"]),
        }
        for row in rows
    ]


def _held_decision(database: Database, event_id: str) -> str | None:
    row = database.execute(
        "SELECT payload_json FROM events WHERE aggregate_type = "
        "'response_watchdog' AND aggregate_id = ? ORDER BY sequence DESC "
        "LIMIT 1",
        (correlation_id_for_channel_event(event_id),),
    ).fetchone()
    return None if row is None else json.loads(row["payload_json"]).get("decision_id")


def _latest_outcome(database: Database, event_id: str) -> str | None:
    row = database.execute(
        "SELECT payload_json FROM events WHERE aggregate_type = "
        "'response_watchdog' AND aggregate_id = ? ORDER BY sequence DESC "
        "LIMIT 1",
        (correlation_id_for_channel_event(event_id),),
    ).fetchone()
    return None if row is None else json.loads(row["payload_json"])["outcome"]


def _acknowledge(database: Database, name: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE control_operations SET state = 'acknowledged', "
            "acknowledged_at = ? WHERE operation_id = ?",
            (NOW.isoformat(), name.ljust(32, "0")),
        )


def _seed_other_seat(database: Database) -> None:
    _seed_switchable_cell(
        database,
        cell_id=OTHER_CELL_ID,
        project_key=OTHER_PROJECT_KEY,
        profile_alias="max-b",
        session_id=OTHER_SESSION_ID,
        state="active",
        ref=FRESH,
        binding_ids="binding-other",
    )
    _seed_issue(
        database,
        issue_id=OTHER_ISSUE_ID,
        project_key=OTHER_PROJECT_KEY,
        cell_id=OTHER_CELL_ID,
        session_id=OTHER_SESSION_ID,
    )


# --------------------------------------------------------------------------
# 1. dedupe at the source
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_repeated_watchdog_looks_produce_exactly_one_open_decision(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """The live shape: the same unacknowledged seat is looked at for
    delivery after delivery. Every look lands on ONE pending row keyed
    by the condition, never a row per delivery; a replayed look (a
    later tick, or a restarted watchdog) is a zero-row refresh."""

    _seed_seat(database)
    _seed_issue(database)
    clock = Clock(NOW)
    events = [_deliver(database, "a")]
    watchdog = _watchdog(database, registry, bindings, cell_service, clock=clock)

    assert await watchdog.tick() == (correlation_id_for_channel_event(events[0]),)
    for index, name in enumerate(("b", "c", "d"), start=1):
        events.append(_deliver(database, name, minutes_later=index))
        clock.advance(DEADLINE_SECONDS + 120)
        if name == "c":
            # Correction e8be1591 packet 4(5): a NEW assignment to the
            # same stuck seat changes the seat's newest issue; the key
            # must not follow it, or this look would raise a duplicate.
            _seed_issue(database, issue_id="DEMO-102")
        await watchdog.tick()

    pending = _pending(database)
    assert len(pending) == 1
    only = pending[0]
    assert only["category"] == "response_watchdog_uncertain"
    assert only["session_id"] == SESSION_ID
    assert only["issue_id"] == ISSUE_ID
    # A control delivery names no issue of its own: the key is the seat's.
    assert only["request_key"] == condition_request_key(
        "uncertain", cell_id=CELL_ID, session_id=SESSION_ID, issue_id=None
    )
    assert {_held_decision(database, event) for event in events} == {
        only["decision_id"]
    }
    # Critique S4: the shared row now describes every delivery it holds,
    # and its reject option says it applies to all of them.
    stored = OperatorDecisions(database).get(only["decision_id"])
    assert "held_deliveries=4" in stored.facts
    (packets,) = [f for f in stored.facts if f.startswith("held_packet_ids=")]
    assert len(packets.removeprefix("held_packet_ids=").split(",")) == 4
    (reject,) = [o for o in stored.options if o.label.startswith("Reject")]
    assert reject.label.endswith("(applies to all 4 held deliveries)")

    # Replayed looks: the same watchdog again, then a restarted one.
    total = database.scalar("SELECT count(*) FROM operator_decisions")
    assert await watchdog.tick() == ()
    restarted = _watchdog(database, registry, bindings, cell_service, clock=clock)
    assert await restarted.tick() == ()
    assert database.scalar("SELECT count(*) FROM operator_decisions") == total == 1
    assert _receipts(database) == []


# --------------------------------------------------------------------------
# 2. auto-resolve with a receipt
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_decision_auto_resolves_when_the_session_is_replaced(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    _seed_seat(database)
    _seed_issue(database)
    clock = Clock(NOW)
    _deliver(database, "a")
    watchdog = _watchdog(database, registry, bindings, cell_service, clock=clock)
    await watchdog.tick()
    (decision,) = _pending(database)

    # A tick while the session still seats the cell resolves nothing.
    await watchdog.tick()
    assert _pending(database) == [decision]

    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET session_id = ? WHERE cell_id = ?",
            (REPLACEMENT_SESSION_ID, CELL_ID),
        )
    clock.advance(30)
    await watchdog.tick()

    assert _pending(database) == []
    resolved = _decision(database, decision["decision_id"])
    assert resolved["status"] == "rejected"
    assert resolved["actor"] == "harness"
    assert "replaced or ended" in resolved["answer"]
    (receipt,) = _receipts(database)
    assert receipt["decision_id"] == decision["decision_id"]
    assert receipt["correlation_id"] == decision["request_key"]
    assert receipt["actor"] == "harness"
    assert receipt["reason"] == "session_ended"
    assert receipt["session_id"] == SESSION_ID
    assert receipt["issue_id"] == ISSUE_ID

    # Replay: nothing pending, zero new receipts.
    await watchdog.tick()
    assert len(_receipts(database)) == 1


@pytest.mark.asyncio
async def test_a_terminal_issue_settles_only_an_unheld_decision(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """Through the DAEMON's own maintenance tick, wired to the real
    watchdog the way production wires ``_response_watchdog_tick``.
    Critique M1: a terminal issue never withdraws a decision a live
    delivery still holds (that would decline the delivery); once the
    message is acknowledged the decision settles with the more specific
    ``issue_terminal`` receipt."""

    _seed_seat(database)
    _seed_issue(database)
    clock = Clock(NOW)
    event_id = _deliver(database, "a")
    watchdog = _watchdog(database, registry, bindings, cell_service, clock=clock)

    await _run_daemon(
        FakeService(), once=True, interval=60, response_watchdog_tick=watchdog.tick
    )
    (decision,) = _pending(database)

    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = ?",
            (ISSUE_ID,),
        )
    await _run_daemon(
        FakeService(), once=True, interval=60, response_watchdog_tick=watchdog.tick
    )
    assert _pending(database) == [decision]
    assert _receipts(database) == []
    assert _latest_outcome(database, event_id) == "uncertain"

    _acknowledge(database, "a")
    await _run_daemon(
        FakeService(), once=True, interval=60, response_watchdog_tick=watchdog.tick
    )
    assert _pending(database) == []
    resolved = _decision(database, decision["decision_id"])
    assert (resolved["status"], resolved["actor"]) == ("rejected", "harness")
    (receipt,) = _receipts(database)
    assert receipt["reason"] == "issue_terminal"
    assert receipt["issue_id"] == ISSUE_ID


@pytest.mark.asyncio
async def test_a_seat_scoped_decision_survives_the_guessed_issue_being_done(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """Critique M1: a ``login_expired`` decision carries the seat's newest
    assignment as its issue only as a guess. That issue finishing says
    nothing about the logged-out seat: the decision stays pending and
    the delivery it holds is never declined. Its key names the seat, not
    the issue (critique N1)."""

    _seed_seat(database)
    _seed_issue(database)
    clock = Clock(NOW)
    probe = _SwitchableLoginProbe(logged_in=False)
    watchdog = _watchdog(
        database, registry, bindings, cell_service, clock=clock, login_probe=probe
    )
    event_id = _deliver(database, "a")
    await watchdog.tick()
    (decision,) = _pending(database)
    assert decision["category"] == "response_watchdog_login_expired"
    assert decision["issue_id"] == ISSUE_ID
    assert decision["request_key"] == condition_request_key(
        "login_expired", cell_id=CELL_ID, session_id=SESSION_ID, issue_id=None
    )
    assert ISSUE_ID not in decision["request_key"]

    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = ?",
            (ISSUE_ID,),
        )
    clock.advance(30)
    await watchdog.tick()
    await watchdog.tick()

    assert _pending(database) == [decision]
    assert _receipts(database) == []
    assert _latest_outcome(database, event_id) == "login_expired"
    assert _held_decision(database, event_id) == decision["decision_id"]


@pytest.mark.asyncio
async def test_other_condition_and_other_session_are_neither_merged_nor_resolved(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """Three open decisions that must stay three: ``login_expired`` and
    ``uncertain`` on the same seat (different conditions) and
    ``uncertain`` on another cell's session. Acknowledging the message
    one of them held resolves exactly that one; replacing the first
    session never touches the other session's decision."""

    _seed_seat(database)
    _seed_issue(database)
    _seed_other_seat(database)
    clock = Clock(NOW)
    probe = _SwitchableLoginProbe(logged_in=False)
    watchdog = _watchdog(
        database, registry, bindings, cell_service, clock=clock, login_probe=probe
    )

    first = _deliver(database, "a")
    await watchdog.tick()
    probe.value = True
    second = _deliver(database, "b", minutes_later=1)
    other = _deliver(
        database,
        "o",
        minutes_later=1,
        cell_id=OTHER_CELL_ID,
        session_id=OTHER_SESSION_ID,
    )
    clock.advance(DEADLINE_SECONDS + 120)
    await watchdog.tick()

    pending = {
        row["category"] + "|" + row["session_id"]: row for row in _pending(database)
    }
    assert set(pending) == {
        f"response_watchdog_login_expired|{SESSION_ID}",
        f"response_watchdog_uncertain|{SESSION_ID}",
        f"response_watchdog_uncertain|{OTHER_SESSION_ID}",
    }
    login = pending[f"response_watchdog_login_expired|{SESSION_ID}"]
    uncertain = pending[f"response_watchdog_uncertain|{SESSION_ID}"]
    foreign = pending[f"response_watchdog_uncertain|{OTHER_SESSION_ID}"]
    assert foreign["issue_id"] == OTHER_ISSUE_ID
    assert _held_decision(database, first) == login["decision_id"]
    assert _held_decision(database, second) == uncertain["decision_id"]
    assert _held_decision(database, other) == foreign["decision_id"]

    # The message the uncertain decision held is acknowledged: exactly
    # that decision settles.
    _acknowledge(database, "b")
    await watchdog.tick()
    assert {row["decision_id"] for row in _pending(database)} == {
        login["decision_id"],
        foreign["decision_id"],
    }
    (receipt,) = _receipts(database)
    assert receipt["decision_id"] == uncertain["decision_id"]
    assert receipt["reason"] == "message_acknowledged"

    # The first session is replaced: its own decision settles, the
    # other session's does not.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET session_id = ? WHERE cell_id = ?",
            (REPLACEMENT_SESSION_ID, CELL_ID),
        )
    await watchdog.tick()
    assert [row["decision_id"] for row in _pending(database)] == [
        foreign["decision_id"]
    ]
    assert [receipt["reason"] for receipt in _receipts(database)] == [
        "message_acknowledged",
        "session_ended",
    ]


@pytest.mark.asyncio
async def test_a_competing_operator_resolve_wins_and_the_sweep_writes_nothing(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    _seed_seat(database)
    _seed_issue(database)
    clock = Clock(NOW)
    _deliver(database, "a")
    watchdog = _watchdog(database, registry, bindings, cell_service, clock=clock)
    await watchdog.tick()
    (decision,) = _pending(database)

    decisions = OperatorDecisions(database, now=clock)
    decisions.resolve(
        decision["decision_id"],
        status="approved",
        answer="look again",
        source_message="operator: approve",
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = ?",
            (ISSUE_ID,),
        )
        # The CAS itself: a row that already left pending is untouched.
        assert not decisions.withdraw_request_in(
            connection,
            decision_id=decision["decision_id"],
            category="response_watchdog_uncertain",
            answer="withdrawn by the harness: late",
        )
    assert watchdog.settle_moot_decisions() == ()
    assert _decision(database, decision["decision_id"])["status"] == "approved"
    assert _receipts(database) == []

    # And an authority category outside the watchdog's own is refused.
    with pytest.raises(DecisionRefused), database.transaction() as connection:
        decisions.withdraw_request_in(
            connection,
            decision_id=decision["decision_id"],
            category="authority",
            answer="withdrawn",
        )
