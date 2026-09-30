"""Tests for the packet ``retire``/``adopt`` ledger operations (INFRA-349).

Production motive: a Builder created planned packet 0ec224d5... for
issue 1ALL-3046, but the native child started WITHOUT the packet ever
being reserved (no invocation binding), and the issue stayed queued.
``SubagentPackets.reject`` only accepts ``returned``/``reserved`` and
``expire_orphans`` only handles ``reserved`` -- a ``planned`` packet
that is obsolete, or one whose invocation already runs, had no
truthful supported operation. This module tests the two new explicit
ledger operations that close that gap:

* :meth:`~hermes_orchestrator.subagent_packets.SubagentPackets.retire`
  -- CAS ``planned`` -> ``rejected`` for a packet that was never
  reserved/bound to an invocation (asserts nothing about whether a
  native child ever launched).
* :meth:`~hermes_orchestrator.subagent_packets.SubagentPackets.adopt`
  -- CAS ``planned`` -> ``reserved``, binding an ALREADY-RUNNING
  invocation to its packet.

and the ``retire_packet``/``adopt_packet`` hermes-command surface
(``RetirePacketCommand``/``AdoptPacketCommand`` in
``hermes_orchestrator.hermes_tools``).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from hermes_orchestrator.cli import _hermes_handlers
from hermes_orchestrator.coordinator_actions import (
    CoordinatorActionRequest,
    request_coordinator_action,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.dispatch_metrics import DispatchMetrics
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.execution_occupancy import active_workers
from hermes_orchestrator.hermes_tools import (
    _ALLOWED_INTENTS,
    AdoptPacketCommand,
    HermesCommandService,
    RetirePacketCommand,
)
from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.operator_decisions import OperatorDecisions
from hermes_orchestrator.project_pauses import ProjectPauses
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.subagent_packets import (
    PacketRefused,
    SubagentPacket,
    SubagentPackets,
)
from hermes_orchestrator.system_winddown import request_wind_down

NOW = datetime(2026, 9, 15, 12, tzinfo=UTC)
SESSION_A = "11111111-2222-4333-8444-555555555555"
SESSION_B = "66666666-7777-4888-9999-aaaaaaaaaaaa"
TOOL_USE_A = "tool-use-a"
TOOL_USE_B = "tool-use-b"
PROJECT_KEY = "demo"
CELL_ID = "cell-demo"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture(autouse=True)
def _default_active_cell(database: Database) -> None:
    """INFRA-359 (correction d1dc74cc, P1): ``_reserve_in`` now refuses
    to create a reservation unless the packet's exact ``(cell_id,
    session_id)`` is an ACTIVE ``project_cells`` row of the same
    project -- the ordinary production precondition every real
    reservation already has. This module's ``create()`` helper always
    plans against ``cell_id="cell-demo"``/``project_key="demo"``, and
    most tests reserve/adopt under the default ``session_id=
    SESSION_A``; seeding that one active cell for every test (see
    :func:`seed_active_cell` below) keeps the pre-existing reserve/
    adopt call sites in this module valid without touching each one
    individually."""

    seed_active_cell(database)


@pytest.fixture
def packets(database: Database) -> SubagentPackets:
    # Every fixture-created packet here uses a fake, non-existent
    # worktree ("/work/demo"), so the real changed_paths reader is
    # never exercised by this module -- ``retire``/``adopt`` do not
    # touch settle()/accept()'s boundary machinery at all.
    return SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        changed_paths=lambda worktree: frozenset(),
    )


def create(
    packets: SubagentPackets,
    *,
    issue_id: str = "INFRA-349",
    session_id: str = SESSION_A,
    depends_on: tuple[str, ...] = (),
    allowed_files: tuple[str, ...] = ("src/hermes_orchestrator/foo.py",),
    worktree: str = "/work/demo",
) -> SubagentPacket:
    return packets.create(
        issue_id=issue_id,
        project_key="demo",
        cell_id="cell-demo",
        session_id=session_id,
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=allowed_files,
        worktree=worktree,
        depends_on=depends_on,
        red_test="tests/test_foo.py::test_red",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )


def events_of(database: Database, event_type: str) -> list[str]:
    rows = database.execute(
        "SELECT aggregate_id FROM events WHERE event_type = ?",
        (event_type,),
    ).fetchall()
    return [str(row["aggregate_id"]) for row in rows]


def event_payloads(database: Database, event_type: str) -> list[dict[str, Any]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "ORDER BY sequence ASC",
        (event_type,),
    ).fetchall()
    return [json.loads(str(row["payload_json"])) for row in rows]


def row_snapshot(database: Database, packet_id: str) -> dict[str, Any]:
    """Every durable column of one packet's row, as a plain dict --
    the full-row equality check the zero-writes refusal tests need."""

    row = database.execute(
        "SELECT * FROM subagent_packets WHERE packet_id = ?",
        (packet_id,),
    ).fetchone()
    assert row is not None
    return dict(row)


def all_event_rows(database: Database) -> list[tuple[str, str, str]]:
    """Every durable event as ``(event_type, aggregate_id, payload_json)``
    -- used to prove a refused transition journaled NOTHING new."""

    rows = database.execute(
        "SELECT event_type, aggregate_id, payload_json FROM events "
        "ORDER BY sequence ASC"
    ).fetchall()
    return [
        (str(row["event_type"]), str(row["aggregate_id"]), str(row["payload_json"]))
        for row in rows
    ]


def all_dispatch_window_rows(database: Database) -> list[dict[str, Any]]:
    """Every durable ``dispatch_windows`` row -- used alongside
    :func:`all_event_rows`/:func:`row_snapshot` to prove a refused
    command-level ``adopt_packet`` call left the dispatch-window ledger
    untouched too, not just the packet and event ledgers."""

    rows = database.execute(
        "SELECT * FROM dispatch_windows ORDER BY window_id ASC"
    ).fetchall()
    return [dict(row) for row in rows]


# --- command-level adopt_packet (INFRA-349 Sol correction 042423cd) -------
#
# Sol's finding: ``cli.py``'s ``adopt_packet`` handler invoked
# ``SubagentPackets.adopt`` with no ``guard``/``after`` at all -- a
# documented "human pre-check" stood in for the atomic reservation
# authority (execution identity, wind-down/pause, coordinator-action,
# graph dispatch eligibility) an ordinary launch-time reservation
# proves. The correction wires the SAME module-level predicate
# (``packet_admission.reservation_guard_in``) and window-close
# (``packet_admission.close_dispatch_window_in``) onto ``adopt``'s own
# transaction. These tests exercise the REAL ``adopt_packet`` handler
# returned by ``cli._hermes_handlers`` (not a fake), through a
# ``runtime`` real enough for it to construct -- the same pattern
# ``tests/test_cli.py``'s ``_runtime_like``/``_reconcile_input_handler``
# use for other hermes-command handlers.


def seed_active_cell(
    database: Database,
    *,
    session_id: str = SESSION_A,
    cell_id: str = CELL_ID,
    project_key: str = PROJECT_KEY,
) -> None:
    # INFRA-359: ``INSERT OR IGNORE`` because the module's autouse
    # ``_default_active_cell`` fixture already seeds this exact default
    # cell for every test -- a test that calls this again with the same
    # defaults (or after the default was already seeded) is a no-op,
    # not a primary-key collision.
    with database.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES (?, ?, 'active', 'max-c', ?, ?, ?)",
            (cell_id, project_key, session_id, NOW.isoformat(), NOW.isoformat()),
        )


def seed_admitted_issue(
    database: Database,
    *,
    issue_id: str,
    project_key: str = PROJECT_KEY,
    state: str = "in_development",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT OR REPLACE INTO admitted_issues("
            "issue_id, project_key, priority, state, admitted_at, "
            "updated_at) VALUES (?, ?, 1, ?, ?, ?)",
            (issue_id, project_key, state, NOW.isoformat(), NOW.isoformat()),
        )


def _command_runtime(database: Database) -> Any:
    """A ``runtime`` real enough for ``cli._hermes_handlers`` to
    construct: it eagerly builds a ``PlaybookService`` (needs
    ``settings.repo_root``) and a ``_remedy_executor`` (needs
    ``runtime.cells``/``.queue``/``.database``/``.resets``) -- none of
    which the ``adopt_packet`` handler itself touches, but all of which
    must exist for ``_hermes_handlers`` to be built at all. Mirrors
    ``tests/test_cli.py``'s ``_runtime_like``."""

    from hermes_orchestrator.stalls import ScheduledResets

    events = EventStore(database)
    queue = QueueService(database, events, {PROJECT_KEY})
    return SimpleNamespace(
        database=database,
        queue=queue,
        cells=None,
        resets=ScheduledResets(database, events),
    )


def adopt_packet_handler(
    database: Database, packets: SubagentPackets, *, repo_root: Path
) -> Callable[[Any], dict[str, Any]]:
    """The REAL ``adopt_packet`` handler wired by ``_hermes_handlers``,
    against ``packets`` (the SAME instance the test's own assertions
    read) and a minimal but real ``runtime``/``settings``."""

    runtime = _command_runtime(database)
    events = EventStore(database)
    handlers = _hermes_handlers(
        SimpleNamespace(repo_root=repo_root),
        runtime,
        LeadCorrectionOutbox(
            database=database,
            events=events,
            project_for_issue=lambda issue_id: PROJECT_KEY,
        ),
        packets,
    )
    return handlers["adopt_packet"]


def adopt_command(
    *,
    packet_id: str,
    tool_use_id: str = TOOL_USE_A,
    reason: str = "native child already running",
) -> AdoptPacketCommand:
    return AdoptPacketCommand(
        intent="adopt_packet",
        packet_id=packet_id,
        tool_use_id=tool_use_id,
        reason=reason,
    )


class TestAdoptPacketCommandSharesReservationAuthority:
    """Command-level composed tests (INFRA-349 Sol correction 042423cd):
    the real ``adopt_packet`` handler must refuse exactly like an
    ordinary launch-time reservation would, with zero packet/event/
    dispatch-window writes, and a successful adoption must close an
    open dispatch window on the SAME transaction as the reservation."""

    def test_refuses_a_terminal_parent_issue_with_zero_writes(
        self, database: Database, packets: SubagentPackets, tmp_path: Path
    ) -> None:
        seed_active_cell(database)
        seed_admitted_issue(
            database, issue_id="INFRA-349-terminal", state="done"
        )
        packet = create(packets, issue_id="INFRA-349-terminal")
        # INFRA-359 (correction 9ed4d43f, P4/9.4): adoption now REQUIRES
        # a live ``started`` execution bound to the adopted
        # ``tool_use_id`` as a precondition -- seed one so this test
        # reaches the guard-driven refusal it actually exercises,
        # instead of refusing earlier on the live-pairing precondition.
        _seed_started_execution(
            database, child_id="terminal-child", tool_use_id=TOOL_USE_A
        )
        handler = adopt_packet_handler(database, packets, repo_root=tmp_path)

        before_row = row_snapshot(database, packet.packet_id)
        before_events = all_event_rows(database)
        before_windows = all_dispatch_window_rows(database)

        with pytest.raises(PacketRefused, match="scope_required: issue_terminal"):
            handler(adopt_command(packet_id=packet.packet_id))

        assert row_snapshot(database, packet.packet_id) == before_row
        assert all_event_rows(database) == before_events
        assert all_dispatch_window_rows(database) == before_windows
        assert packets.get(packet.packet_id).state == "planned"

    def test_refuses_system_wind_down_with_zero_writes(
        self, database: Database, packets: SubagentPackets, tmp_path: Path
    ) -> None:
        seed_active_cell(database)
        seed_admitted_issue(database, issue_id="INFRA-349-winddown")
        packet = create(packets, issue_id="INFRA-349-winddown")
        _seed_started_execution(
            database, child_id="winddown-child", tool_use_id=TOOL_USE_A
        )
        events = EventStore(database)
        request_wind_down(
            database,
            events=events,
            actor="operator",
            reason="testing wind-down",
            now=lambda: NOW,
        )
        handler = adopt_packet_handler(database, packets, repo_root=tmp_path)

        before_row = row_snapshot(database, packet.packet_id)
        before_events = all_event_rows(database)
        before_windows = all_dispatch_window_rows(database)

        with pytest.raises(PacketRefused, match="system_held:"):
            handler(adopt_command(packet_id=packet.packet_id))

        assert row_snapshot(database, packet.packet_id) == before_row
        assert all_event_rows(database) == before_events
        assert all_dispatch_window_rows(database) == before_windows
        assert packets.get(packet.packet_id).state == "planned"

    def test_refuses_a_paused_project_with_zero_writes(
        self, database: Database, packets: SubagentPackets, tmp_path: Path
    ) -> None:
        seed_active_cell(database)
        seed_admitted_issue(database, issue_id="INFRA-349-paused")
        packet = create(packets, issue_id="INFRA-349-paused")
        _seed_started_execution(
            database, child_id="paused-child", tool_use_id=TOOL_USE_A
        )
        ProjectPauses(database, events=EventStore(database), now=lambda: NOW).pause(
            PROJECT_KEY, reason="operator hold", actor="operator"
        )
        handler = adopt_packet_handler(database, packets, repo_root=tmp_path)

        before_row = row_snapshot(database, packet.packet_id)
        before_events = all_event_rows(database)
        before_windows = all_dispatch_window_rows(database)

        with pytest.raises(PacketRefused, match="project_paused: operator hold"):
            handler(adopt_command(packet_id=packet.packet_id))

        assert row_snapshot(database, packet.packet_id) == before_row
        assert all_event_rows(database) == before_events
        assert all_dispatch_window_rows(database) == before_windows
        assert packets.get(packet.packet_id).state == "planned"

    def test_refuses_an_exact_pending_coordinator_action_with_zero_writes(
        self, database: Database, packets: SubagentPackets, tmp_path: Path
    ) -> None:
        seed_active_cell(database)
        seed_admitted_issue(database, issue_id="INFRA-349-pending")
        packet = create(packets, issue_id="INFRA-349-pending")
        _seed_started_execution(
            database, child_id="pending-child", tool_use_id=TOOL_USE_A
        )
        events = EventStore(database)
        decisions = OperatorDecisions(database, now=lambda: NOW)
        wakes = LeadTerminalWakes(database=database, events=events, now=lambda: NOW)
        created = request_coordinator_action(
            database,
            decisions=decisions,
            inbox_wakes=wakes,
            events=events,
            request=CoordinatorActionRequest(
                project_key=PROJECT_KEY,
                issue_id="INFRA-349-pending",
                requesting_role="builder",
                cell_id=CELL_ID,
                session_id=SESSION_A,
                blocker_code="graph_unavailable",
                detail="graph selection failed: boom",
                work_ref=packet.packet_id,
                suggested_next_action="retry once resolved",
            ),
        )
        handler = adopt_packet_handler(database, packets, repo_root=tmp_path)

        before_row = row_snapshot(database, packet.packet_id)
        before_events = all_event_rows(database)
        before_windows = all_dispatch_window_rows(database)

        with pytest.raises(
            PacketRefused,
            match=f"coordinator_action_pending: decision {created.decision_id}",
        ):
            handler(adopt_command(packet_id=packet.packet_id))

        assert row_snapshot(database, packet.packet_id) == before_row
        assert all_event_rows(database) == before_events
        assert all_dispatch_window_rows(database) == before_windows
        assert packets.get(packet.packet_id).state == "planned"

    def test_refuses_a_graph_claim_conflict_with_zero_writes(
        self, database: Database, packets: SubagentPackets, tmp_path: Path
    ) -> None:
        seed_active_cell(database)
        seed_admitted_issue(database, issue_id="INFRA-349-running")
        seed_admitted_issue(database, issue_id="INFRA-349-candidate")
        running = create(
            packets,
            issue_id="INFRA-349-running",
            allowed_files=("src/hermes_orchestrator/shared.py",),
        )
        packets.reserve(
            running.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A
        )
        candidate = create(
            packets,
            issue_id="INFRA-349-candidate",
            allowed_files=("src/hermes_orchestrator/shared.py",),
        )
        _seed_started_execution(
            database, child_id="conflict-child", tool_use_id=TOOL_USE_B
        )
        handler = adopt_packet_handler(database, packets, repo_root=tmp_path)

        before_row = row_snapshot(database, candidate.packet_id)
        before_events = all_event_rows(database)
        before_windows = all_dispatch_window_rows(database)

        with pytest.raises(PacketRefused, match="conflict with running packet"):
            handler(
                adopt_command(
                    packet_id=candidate.packet_id, tool_use_id=TOOL_USE_B
                )
            )

        assert row_snapshot(database, candidate.packet_id) == before_row
        assert all_event_rows(database) == before_events
        assert all_dispatch_window_rows(database) == before_windows
        assert packets.get(candidate.packet_id).state == "planned"
        assert packets.get(running.packet_id).state == "reserved"

    def test_adoption_shares_the_guard_and_closes_the_dispatch_window(
        self, database: Database, packets: SubagentPackets, tmp_path: Path
    ) -> None:
        """The success case: the shared reservation guard passes, the
        adoption's CAS lands, and the cell's open dispatch window
        closes -- all on the SAME transaction (INFRA-349 correction's
        "reservation and dispatch-window state must commit together")."""

        seed_active_cell(database)
        seed_admitted_issue(database, issue_id="INFRA-349-live")
        packet = create(packets, issue_id="INFRA-349-live")
        metrics = DispatchMetrics(
            database, events=EventStore(database), now=lambda: NOW
        )
        window = metrics.open_window(
            project_key=PROJECT_KEY,
            cell_id=CELL_ID,
            session_id=SESSION_A,
            opened_by="child.completed",
            opened_ref="agent-1",
        )
        _seed_started_execution(
            database, child_id="live-child", tool_use_id=TOOL_USE_A
        )
        handler = adopt_packet_handler(database, packets, repo_root=tmp_path)

        result = handler(adopt_command(packet_id=packet.packet_id))

        assert result["state"] == "reserved"
        adopted = packets.get(packet.packet_id)
        assert adopted.state == "reserved"
        assert events_of(database, "subagent_packet.reserved") == [packet.packet_id]
        assert events_of(database, "subagent_packet.adopted") == [packet.packet_id]

        # The dispatch window this cell had open is now closed, by this
        # SAME adoption, in the SAME transaction as the reservation.
        assert metrics.open_for_cell(CELL_ID) is None
        closed = metrics.get(window.window_id)
        assert closed.closed_by == "packet.reserved"
        assert closed.closed_ref == packet.packet_id

    def test_adopt_at_the_exact_cap_through_the_production_handler_with_the_matching_invocation_succeeds(  # noqa: E501
        self, database: Database, packets: SubagentPackets, tmp_path: Path
    ) -> None:
        """INFRA-359 (correction 138928fb, P4/8.5): the Merger's packet
        P4 regression, fixed -- the REAL ``adopt_packet`` handler now
        threads ``adopting=(packet_id, tool_use_id)`` into
        ``reservation_guard_in``, which proves the zero-delta pairing
        in ``build_graph`` too, not only in ``_reserve_in``. At the
        exact cap (five reserved packets bound to distinct invocations
        plus one ``started`` execution bound to ``T``, all in this
        session), adopting the planned packet with ``tool_use_id=T``
        succeeds THROUGH THE PRODUCTION HANDLER (not just the bare
        ``SubagentPackets.adopt`` core), and ``active_workers.count``
        is unchanged before and after."""

        from hermes_orchestrator.subagent_packets import MAX_ACTIVE_CHILDREN

        seed_active_cell(database)
        seed_admitted_issue(database, issue_id="INFRA-359-cap-match")
        for index in range(MAX_ACTIVE_CHILDREN - 1):
            filler = create(
                packets,
                issue_id=f"INFRA-359-cap-match-filler-{index}",
                allowed_files=(f"src/hermes_orchestrator/filler-{index}.py",),
                worktree=f"/work/cap-match-filler-{index}",
            )
            packets.reserve(
                filler.packet_id,
                session_id=SESSION_A,
                tool_use_id=f"cap-match-filler-{index}",
            )
        _seed_started_execution(
            database, child_id="cap-match-child", tool_use_id="cap-match-tool-use"
        )
        to_adopt = create(
            packets,
            issue_id="INFRA-359-cap-match",
            allowed_files=("src/hermes_orchestrator/cap-match-target.py",),
            worktree="/work/cap-match-target",
        )

        before = active_workers(database, project_key=PROJECT_KEY)
        assert before.count == MAX_ACTIVE_CHILDREN

        handler = adopt_packet_handler(database, packets, repo_root=tmp_path)
        result = handler(
            adopt_command(
                packet_id=to_adopt.packet_id, tool_use_id="cap-match-tool-use"
            )
        )

        assert result["state"] == "reserved"
        assert packets.get(to_adopt.packet_id).state == "reserved"
        after = active_workers(database, project_key=PROJECT_KEY)
        assert after.count == MAX_ACTIVE_CHILDREN

    def test_adopt_refuses_when_the_paired_execution_completes_before_the_handler_call(
        self, database: Database, packets: SubagentPackets, tmp_path: Path
    ) -> None:
        """The Merger's exact P4 regression (correction 9ed4d43f):
        "In SubagentPackets._reserve_in, a matching started execution
        only controls whether capacity enforcement is skipped; when
        that execution completes before the adoption transaction,
        adoption falls back to ordinary below-cap reservation."
        Reproduced literally -- five reserved packets plus a ``started``
        execution bound to ``T``, all in the active cell/session (the
        exact 6/6 cap) -- ``T`` is completed on a SECOND, independent
        connection to the SAME database file BEFORE the production
        ``adopt_packet`` handler call. The fix (INFRA-359, P4/9.4)
        makes the live pairing a PRECONDITION re-proven on the
        adoption's own transaction: the handler must refuse typed
        ``"adopt refused"`` with byte-for-byte zero packet/event/
        dispatch-window writes -- never silently admitting a seventh
        worker for an invocation that had already stopped."""

        from hermes_orchestrator.subagent_packets import MAX_ACTIVE_CHILDREN

        seed_active_cell(database)
        seed_admitted_issue(database, issue_id="INFRA-359-completed-before-adopt")
        for index in range(MAX_ACTIVE_CHILDREN - 1):
            filler = create(
                packets,
                issue_id=f"INFRA-359-completed-before-adopt-filler-{index}",
                allowed_files=(f"src/hermes_orchestrator/cba-filler-{index}.py",),
                worktree=f"/work/cba-filler-{index}",
            )
            packets.reserve(
                filler.packet_id,
                session_id=SESSION_A,
                tool_use_id=f"cba-filler-{index}",
            )
        _seed_started_execution(
            database, child_id="cba-child", tool_use_id="cba-tool-use"
        )
        to_adopt = create(
            packets,
            issue_id="INFRA-359-completed-before-adopt",
            allowed_files=("src/hermes_orchestrator/cba-target.py",),
            worktree="/work/cba-target",
        )

        before = active_workers(database, project_key=PROJECT_KEY)
        assert before.count == MAX_ACTIVE_CHILDREN

        # T completes on a SECOND, independent connection to the SAME
        # database file, before the handler call -- this frees one
        # slot (occupancy drops to five), exactly the below-cap window
        # the Merger's regression exploited.
        second_connection = Database.open(tmp_path / "state.db")
        try:
            with second_connection.transaction() as connection:
                connection.execute(
                    "UPDATE lead_children SET state = 'completed', "
                    "completed_at = ? WHERE session_id = ? AND "
                    "tool_use_id = 'cba-tool-use'",
                    (NOW.isoformat(), SESSION_A),
                )
        finally:
            second_connection.close()

        after_completion = active_workers(database, project_key=PROJECT_KEY)
        assert after_completion.count == MAX_ACTIVE_CHILDREN - 1

        before_row = row_snapshot(database, to_adopt.packet_id)
        before_events = all_event_rows(database)
        before_windows = all_dispatch_window_rows(database)

        handler = adopt_packet_handler(database, packets, repo_root=tmp_path)
        with pytest.raises(PacketRefused, match="adopt refused"):
            handler(
                adopt_command(
                    packet_id=to_adopt.packet_id, tool_use_id="cba-tool-use"
                )
            )

        assert row_snapshot(database, to_adopt.packet_id) == before_row
        assert all_event_rows(database) == before_events
        assert all_dispatch_window_rows(database) == before_windows
        assert packets.get(to_adopt.packet_id).state == "planned"
        after = active_workers(database, project_key=PROJECT_KEY)
        assert after.count == MAX_ACTIVE_CHILDREN - 1

    def test_adopt_at_the_exact_cap_through_the_production_handler_with_a_different_invocation_refuses_with_zero_writes(  # noqa: E501
        self, database: Database, packets: SubagentPackets, tmp_path: Path
    ) -> None:
        """The SAME exact cap, but the invocation being adopted has no
        matching ``started`` execution to pair with -- INFRA-359
        (correction 9ed4d43f, P4/9.4): the live pairing is now an
        ADOPTION PRECONDITION, so this refuses on that precondition
        (typed ``"adopt refused"``, from ``_reserve_in``'s own check,
        which runs before capacity is even consulted) with zero
        packet/event/dispatch-window writes -- never falling back to an
        ordinary below-cap-style reservation attempt."""

        from hermes_orchestrator.subagent_packets import MAX_ACTIVE_CHILDREN

        seed_active_cell(database)
        seed_admitted_issue(database, issue_id="INFRA-359-cap-mismatch")
        for index in range(MAX_ACTIVE_CHILDREN - 1):
            filler = create(
                packets,
                issue_id=f"INFRA-359-cap-mismatch-filler-{index}",
                allowed_files=(
                    f"src/hermes_orchestrator/mismatch-filler-{index}.py",
                ),
                worktree=f"/work/cap-mismatch-filler-{index}",
            )
            packets.reserve(
                filler.packet_id,
                session_id=SESSION_A,
                tool_use_id=f"cap-mismatch-filler-{index}",
            )
        _seed_started_execution(
            database,
            child_id="cap-mismatch-child",
            tool_use_id="cap-mismatch-bound-tool-use",
        )
        to_adopt = create(
            packets,
            issue_id="INFRA-359-cap-mismatch",
            allowed_files=("src/hermes_orchestrator/cap-mismatch-target.py",),
            worktree="/work/cap-mismatch-target",
        )

        before = active_workers(database, project_key=PROJECT_KEY)
        assert before.count == MAX_ACTIVE_CHILDREN
        before_row = row_snapshot(database, to_adopt.packet_id)
        before_events = all_event_rows(database)
        before_windows = all_dispatch_window_rows(database)

        handler = adopt_packet_handler(database, packets, repo_root=tmp_path)
        # "unbound" for an adoption means an invocation this session has
        # no matching ``started`` execution for (the command model
        # requires a non-empty ``tool_use_id``, so a truly empty one is
        # never a production shape) -- exercised here with a distinct
        # invocation id no execution is bound to.
        with pytest.raises(PacketRefused, match="adopt refused"):
            handler(
                adopt_command(
                    packet_id=to_adopt.packet_id,
                    tool_use_id="cap-mismatch-a-different-invocation",
                )
            )

        assert row_snapshot(database, to_adopt.packet_id) == before_row
        assert all_event_rows(database) == before_events
        assert all_dispatch_window_rows(database) == before_windows
        assert packets.get(to_adopt.packet_id).state == "planned"
        after = active_workers(database, project_key=PROJECT_KEY)
        assert after.count == MAX_ACTIVE_CHILDREN

    def test_adopt_race_cell_replaced_on_a_second_connection_refuses_with_zero_writes(
        self, database: Database, packets: SubagentPackets, tmp_path: Path
    ) -> None:
        """A genuine two-connection race: the project's cell is
        REPLACED (the old one fails, a new one for the SAME project
        takes over) on a SECOND, independent connection to the SAME
        database file, after the adoption target was set up (a
        ``started`` execution bound to ``T``, otherwise a textbook
        zero-delta pairing) but before the production handler's own
        ``adopt`` transaction runs. The handler re-derives
        ``(cell_id, session_id)`` for the issue fresh
        (``_active_cell_for_issue``) on every call -- it resolves the
        NEW cell/session, which the packet was never bound to, so
        ``_reserve_in``'s own session identity check (ahead of the
        zero-delta exemption and the graph guard) refuses the
        transaction with zero writes, even though the invocation
        identity would otherwise have qualified for the exemption on
        the packet's ORIGINAL session."""

        seed_active_cell(database)
        seed_admitted_issue(database, issue_id="INFRA-359-race-cell")
        to_adopt = create(packets, issue_id="INFRA-359-race-cell")
        _seed_started_execution(
            database, child_id="race-child", tool_use_id="race-tool-use"
        )

        second_connection = Database.open(tmp_path / "state.db")
        try:
            with second_connection.transaction() as connection:
                connection.execute(
                    "UPDATE project_cells SET state = 'failed' "
                    "WHERE cell_id = ?",
                    (CELL_ID,),
                )
                connection.execute(
                    "INSERT INTO project_cells(cell_id, project_key, "
                    "state, profile_alias, session_id, created_at, "
                    "updated_at) VALUES (?, ?, 'active', 'max-c', ?, ?, ?)",
                    (
                        "cell-race-replacement",
                        PROJECT_KEY,
                        "77777777-8888-4999-a999-bbbbbbbbbbbb",
                        NOW.isoformat(),
                        NOW.isoformat(),
                    ),
                )
        finally:
            second_connection.close()

        before_row = row_snapshot(database, to_adopt.packet_id)
        before_events = all_event_rows(database)
        before_windows = all_dispatch_window_rows(database)

        handler = adopt_packet_handler(database, packets, repo_root=tmp_path)
        with pytest.raises(PacketRefused, match="bound to a different session"):
            handler(
                adopt_command(
                    packet_id=to_adopt.packet_id, tool_use_id="race-tool-use"
                )
            )

        assert row_snapshot(database, to_adopt.packet_id) == before_row
        assert all_event_rows(database) == before_events
        assert all_dispatch_window_rows(database) == before_windows
        assert packets.get(to_adopt.packet_id).state == "planned"


# --- retire() -----------------------------------------------------------


def test_retire_planned_succeeds_and_journals_the_event(
    packets: SubagentPackets, database: Database
) -> None:
    packet = create(packets)

    retired = packets.retire(packet.packet_id, reason="scope superseded")

    assert retired.state == "rejected"
    assert events_of(database, "subagent_packet.retired") == [packet.packet_id]
    payloads = event_payloads(database, "subagent_packet.retired")
    assert payloads == [
        {
            "reason": "scope superseded",
            "retired_from": "planned",
            "never_reserved": True,
        }
    ]
    # retire() never emits a rejected event -- it is a distinct
    # terminal transition from reject()'s.
    assert events_of(database, "subagent_packet.rejected") == []


def test_retire_records_observed_invocation_without_claiming_child_never_ran(
    packets: SubagentPackets, database: Database
) -> None:
    """Sol correction (INFRA-349 packet 2, review of candidate be1caed):
    a planned packet's own ``retire`` proves only that IT was never
    reserved/bound to an invocation -- never that no native child
    launched. This is the motivating case made concrete: a native
    child is KNOWN to have started against this packet's issue without
    ever reserving it (the packet stayed ``planned``, exactly the
    ``0ec224d5903747578b56ca1b8ba16da3`` live-PR2 shape). Retirement
    must still succeed, and the event must record the known unbound
    invocation informationally, WITHOUT emitting or documenting any
    "never launched" claim anywhere in its payload."""

    packet = create(packets)

    before_row = row_snapshot(database, packet.packet_id)
    before_events = all_event_rows(database)

    retired = packets.retire(
        packet.packet_id,
        reason="native child toolu_known ran unbound; retiring the stale plan",
        observed_invocation="toolu_known",
    )

    assert retired.state == "rejected"

    payloads = event_payloads(database, "subagent_packet.retired")
    assert payloads == [
        {
            "reason": "native child toolu_known ran unbound; retiring the stale plan",
            "retired_from": "planned",
            "never_reserved": True,
            "observed_unbound_invocation": "toolu_known",
        }
    ]
    # No key or text anywhere in the payload claims the child never
    # ran/launched -- only that this packet was never reserved/bound.
    payload = payloads[0]
    assert all("launch" not in str(key).lower() for key in payload)
    assert all("launch" not in str(value).lower() for value in payload.values())

    # The whole ledger+events dump shows exactly the CAS row change
    # (state -> rejected, updated_at bumped) plus that one new event --
    # nothing else moved.
    after_row = row_snapshot(database, packet.packet_id)
    assert after_row["packet_id"] == before_row["packet_id"]
    changed_columns = {
        key for key in after_row if after_row[key] != before_row[key]
    }
    # The fixture's frozen ``now()`` means ``updated_at`` is stamped
    # with the same value it already had -- only ``state`` visibly
    # changes for this CAS.
    assert changed_columns == {"state"}
    assert after_row["state"] == "rejected"

    after_events = all_event_rows(database)
    new_events = [event for event in after_events if event not in before_events]
    assert len(after_events) == len(before_events) + 1
    assert new_events == [
        (
            "subagent_packet.retired",
            packet.packet_id,
            json.dumps(
                {
                    "reason": (
                        "native child toolu_known ran unbound; "
                        "retiring the stale plan"
                    ),
                    "retired_from": "planned",
                    "never_reserved": True,
                    "observed_unbound_invocation": "toolu_known",
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
        )
    ]


@pytest.mark.parametrize(
    "outcome",
    ["reserved", "returned", "accepted"],
)
def test_retire_refuses_non_planned_states_with_zero_writes(
    packets: SubagentPackets, database: Database, outcome: str
) -> None:
    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)
    if outcome in ("returned", "accepted"):
        packets.settle(packet.packet_id, outcome="completed", tool_use_id=TOOL_USE_A)
    if outcome == "accepted":
        packets.accept(packet.packet_id, evidence={"diff": "ok"})

    before_row = row_snapshot(database, packet.packet_id)
    before_events = all_event_rows(database)

    with pytest.raises(PacketRefused, match="not retirable"):
        packets.retire(packet.packet_id, reason="too late")

    assert row_snapshot(database, packet.packet_id) == before_row
    assert all_event_rows(database) == before_events
    assert events_of(database, "subagent_packet.retired") == []
    # The state truly still matches what this parametrization set up.
    assert packets.get(packet.packet_id).state == outcome


def test_retire_refuses_unknown_packet_with_zero_writes(
    packets: SubagentPackets, database: Database
) -> None:
    before_events = all_event_rows(database)

    with pytest.raises(PacketRefused, match="not retirable"):
        packets.retire("does-not-exist", reason="never existed")

    assert all_event_rows(database) == before_events


def test_retire_is_not_idempotent_a_second_retire_refuses(
    packets: SubagentPackets, database: Database
) -> None:
    """Documented idempotency contract: retiring an already-retired
    packet refuses -- it is ``rejected``, no longer ``planned`` -- with
    the exact same shape as any other non-planned refusal, and journals
    no second ``subagent_packet.retired`` event."""

    packet = create(packets)
    packets.retire(packet.packet_id, reason="first retirement")

    before_row = row_snapshot(database, packet.packet_id)
    before_events = all_event_rows(database)

    with pytest.raises(PacketRefused, match="not retirable"):
        packets.retire(packet.packet_id, reason="second retirement")

    assert row_snapshot(database, packet.packet_id) == before_row
    assert all_event_rows(database) == before_events
    assert events_of(database, "subagent_packet.retired") == [packet.packet_id]


def test_retire_never_touches_a_reject_eligible_packet(
    packets: SubagentPackets, database: Database
) -> None:
    """A reserved/returned packet must still go through ``reject`` --
    ``retire`` refuses it, and ``reject`` (unchanged) still accepts it."""

    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)

    with pytest.raises(PacketRefused):
        packets.retire(packet.packet_id, reason="wrong operation")

    rejected = packets.reject(packet.packet_id, reason="scope creep")
    assert rejected.state == "rejected"
    assert events_of(database, "subagent_packet.rejected") == [packet.packet_id]


# --- adopt() --------------------------------------------------------------


def test_adopt_planned_reserves_with_both_events_and_the_adopted_payload(
    packets: SubagentPackets, database: Database
) -> None:
    packet = create(packets)
    # INFRA-359 (correction 9ed4d43f, P4/9.4): the live pairing is now
    # an adoption precondition -- seed the ``started`` execution
    # ``adopt`` is truthfully binding.
    _seed_started_execution(database, child_id="plain-child", tool_use_id=TOOL_USE_A)

    adopted = packets.adopt(
        packet.packet_id,
        session_id=SESSION_A,
        tool_use_id=TOOL_USE_A,
        reason="native child already running",
    )

    assert adopted.state == "reserved"
    assert adopted.reserved_blobs is not None

    reserved_payloads = event_payloads(database, "subagent_packet.reserved")
    assert reserved_payloads == [
        {
            "session_id": SESSION_A,
            "tool_use_id": TOOL_USE_A,
            "measured_files": len(adopted.reserved_blobs),
            "adopted": True,
            "adoption_reason": "native child already running",
        }
    ]

    adopted_payloads = event_payloads(database, "subagent_packet.adopted")
    assert adopted_payloads == [
        {
            "tool_use_id": TOOL_USE_A,
            "reason": "native child already running",
            "measured_after_launch": True,
        }
    ]
    assert events_of(database, "subagent_packet.reserved") == [packet.packet_id]
    assert events_of(database, "subagent_packet.adopted") == [packet.packet_id]


def test_adopt_without_a_live_pairing_refuses_at_the_cap_regardless_of_capacity(
    packets: SubagentPackets, database: Database
) -> None:
    """INFRA-359 (correction 9ed4d43f, P4/9.4): the live pairing is now
    an ADOPTION PRECONDITION, proven inside ``_reserve_in`` before
    capacity is even consulted -- an adoption with no matching
    ``started`` execution refuses typed ``"adopt refused"`` with zero
    writes, at the exact six-active-child cap.

    INFRA-359 (correction d1dc74cc, P1): the fixture's six filler
    reservations only COUNT toward ``active_workers`` because the
    module's autouse ``_default_active_cell`` fixture seeds an ACTIVE
    ``cell-demo``/SESSION_A cell -- ``active_workers`` ignores a
    reservation whose cell is not active, so without that seeded cell
    these six reservations would count as zero."""

    from hermes_orchestrator.subagent_packets import MAX_ACTIVE_CHILDREN

    for index in range(MAX_ACTIVE_CHILDREN):
        filler = create(packets, issue_id=f"INFRA-349-filler-{index}")
        packets.reserve(
            filler.packet_id, session_id=SESSION_A, tool_use_id=f"filler-{index}"
        )

    overflow = create(packets, issue_id="INFRA-349-overflow")
    before_events = all_event_rows(database)

    with pytest.raises(PacketRefused, match="adopt refused"):
        packets.adopt(
            overflow.packet_id,
            session_id=SESSION_A,
            tool_use_id="overflow-tool-use",
            reason="already running but no capacity",
        )

    assert all_event_rows(database) == before_events
    assert packets.get(overflow.packet_id).state == "planned"


@pytest.mark.parametrize("seed_completed", [True, False])
def test_adopt_without_a_live_pairing_refuses_below_the_cap_too(
    packets: SubagentPackets, database: Database, seed_completed: bool
) -> None:
    """INFRA-359 (correction 9ed4d43f, P4/9.4): the Merger's exact
    regression -- ``T`` completing (or never existing) before the
    adoption transaction must refuse REGARDLESS of available capacity,
    never falling back to an ordinary below-cap reservation that would
    silently admit a worker for an invocation that already stopped
    contributing to ``active_workers``. Only ONE filler reservation is
    seeded here (well under the cap), so a below-cap fallback would
    otherwise have succeeded under the pre-correction behavior."""

    filler = create(packets, issue_id="INFRA-349-below-cap-filler")
    packets.reserve(
        filler.packet_id, session_id=SESSION_A, tool_use_id="below-cap-filler"
    )
    if seed_completed:
        _seed_started_execution(
            database, child_id="below-cap-child", tool_use_id="below-cap-tool-use"
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE lead_children SET state = 'completed', "
                "completed_at = ? WHERE child_id = 'below-cap-child'",
                (NOW.isoformat(),),
            )

    overflow = create(packets, issue_id="INFRA-349-below-cap-overflow")
    before_row = row_snapshot(database, overflow.packet_id)
    before_events = all_event_rows(database)
    before = active_workers(database, project_key=PROJECT_KEY)

    with pytest.raises(PacketRefused, match="adopt refused"):
        packets.adopt(
            overflow.packet_id,
            session_id=SESSION_A,
            tool_use_id="below-cap-tool-use",
            reason="completed or missing execution, well under the cap",
        )

    assert row_snapshot(database, overflow.packet_id) == before_row
    assert all_event_rows(database) == before_events
    assert packets.get(overflow.packet_id).state == "planned"
    after = active_workers(database, project_key=PROJECT_KEY)
    assert after.count == before.count


def _seed_started_execution(
    database: Database,
    *,
    session_id: str = SESSION_A,
    child_id: str,
    tool_use_id: str,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, execution, "
            "state, started_at, completed_at, tool_use_id) VALUES "
            "(?, ?, 1, 'started', ?, NULL, ?)",
            (session_id, child_id, NOW.isoformat(), tool_use_id),
        )


def test_adopt_at_the_exact_cap_with_a_matching_live_execution_succeeds(
    packets: SubagentPackets, database: Database
) -> None:
    """INFRA-359 (correction d1dc74cc, 7.4): at the exact cap, adopting
    a packet whose ``tool_use_id`` names an EXECUTION already running
    in this session is a ZERO-DELTA pairing -- the capacity check is
    skipped entirely, and occupancy is unchanged by the adoption
    (before and after, exactly six workers)."""

    from hermes_orchestrator.subagent_packets import MAX_ACTIVE_CHILDREN

    for index in range(MAX_ACTIVE_CHILDREN - 1):
        filler = create(packets, issue_id=f"INFRA-349-zd-filler-{index}")
        packets.reserve(
            filler.packet_id, session_id=SESSION_A, tool_use_id=f"zd-filler-{index}"
        )
    # A sixth, already-counted worker: a live execution with NO packet
    # of its own.
    _seed_started_execution(
        database, child_id="zd-child", tool_use_id="shared-tool-use"
    )

    before = active_workers(database, project_key=PROJECT_KEY)
    assert before.count == MAX_ACTIVE_CHILDREN

    to_adopt = create(packets, issue_id="INFRA-349-zd-adopt")
    adopted = packets.adopt(
        to_adopt.packet_id,
        session_id=SESSION_A,
        tool_use_id="shared-tool-use",
        reason="native child already running, at the exact cap",
    )

    assert adopted.state == "reserved"
    after = active_workers(database, project_key=PROJECT_KEY)
    assert after.count == MAX_ACTIVE_CHILDREN


def test_adopt_at_the_exact_cap_with_a_different_invocation_refuses_with_zero_writes(
    packets: SubagentPackets, database: Database
) -> None:
    """The SAME cap, but the invocation being adopted has no matching
    ``started`` execution to pair with (unbound, or simply a different
    id) -- INFRA-359 (correction 9ed4d43f, P4/9.4): the live pairing is
    a precondition, so this refuses typed ``"adopt refused"`` before
    capacity is even consulted, with zero writes."""

    from hermes_orchestrator.subagent_packets import MAX_ACTIVE_CHILDREN

    for index in range(MAX_ACTIVE_CHILDREN):
        filler = create(packets, issue_id=f"INFRA-349-zdr-filler-{index}")
        packets.reserve(
            filler.packet_id, session_id=SESSION_A, tool_use_id=f"zdr-filler-{index}"
        )

    to_adopt = create(packets, issue_id="INFRA-349-zdr-adopt")
    before_row = row_snapshot(database, to_adopt.packet_id)
    before_events = all_event_rows(database)

    with pytest.raises(PacketRefused, match="adopt refused"):
        packets.adopt(
            to_adopt.packet_id,
            session_id=SESSION_A,
            tool_use_id="no-matching-execution",
            reason="no live execution to pair with",
        )

    assert row_snapshot(database, to_adopt.packet_id) == before_row
    assert all_event_rows(database) == before_events
    assert packets.get(to_adopt.packet_id).state == "planned"


def test_adopt_cell_replacement_between_precheck_and_adopt_cannot_gain_the_exemption(
    packets: SubagentPackets, database: Database
) -> None:
    """The zero-delta exemption is checked AFTER the active-cell proof,
    never instead of it: a matching live execution that would
    otherwise qualify for the zero-delta exemption cannot rescue an
    adoption whose cell was deactivated between an earlier precheck and
    this call -- the CAS still refuses on the stale cell identity, with
    zero writes, before the exemption logic is even reached."""

    to_adopt = create(packets, issue_id="INFRA-349-cell-replaced")
    _seed_started_execution(
        database, child_id="cr-child", tool_use_id="cr-tool-use"
    )

    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET state = 'failed' WHERE cell_id = ?",
            (CELL_ID,),
        )

    before_row = row_snapshot(database, to_adopt.packet_id)
    before_events = all_event_rows(database)

    with pytest.raises(PacketRefused, match="cell is not active"):
        packets.adopt(
            to_adopt.packet_id,
            session_id=SESSION_A,
            tool_use_id="cr-tool-use",
            reason="cell replaced before adoption",
        )

    assert row_snapshot(database, to_adopt.packet_id) == before_row
    assert all_event_rows(database) == before_events
    assert packets.get(to_adopt.packet_id).state == "planned"


def test_adopt_refuses_foreign_session_with_zero_writes(
    packets: SubagentPackets, database: Database
) -> None:
    packet = create(packets, session_id=SESSION_A)
    before_row = row_snapshot(database, packet.packet_id)
    before_events = all_event_rows(database)

    with pytest.raises(PacketRefused, match="different session"):
        packets.adopt(
            packet.packet_id,
            session_id=SESSION_B,
            tool_use_id=TOOL_USE_A,
            reason="wrong lane",
        )

    assert row_snapshot(database, packet.packet_id) == before_row
    assert all_event_rows(database) == before_events


def test_adopt_refuses_non_planned_packet_with_zero_writes(
    packets: SubagentPackets, database: Database
) -> None:
    packet = create(packets)
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)
    # INFRA-359 (correction 9ed4d43f, P4/9.4): seed a live pairing for
    # TOOL_USE_B so this reaches the CAS's "not reservable" refusal
    # (the packet is no longer ``planned``) rather than refusing
    # earlier on the adoption precondition.
    _seed_started_execution(
        database, child_id="not-planned-child", tool_use_id=TOOL_USE_B
    )

    before_row = row_snapshot(database, packet.packet_id)
    before_events = all_event_rows(database)

    with pytest.raises(PacketRefused, match="not reservable"):
        packets.adopt(
            packet.packet_id,
            session_id=SESSION_A,
            tool_use_id=TOOL_USE_B,
            reason="already reserved once",
        )

    assert row_snapshot(database, packet.packet_id) == before_row
    assert all_event_rows(database) == before_events


def test_adopt_refuses_empty_tool_use_id_with_zero_writes(
    packets: SubagentPackets, database: Database
) -> None:
    packet = create(packets)
    before_row = row_snapshot(database, packet.packet_id)
    before_events = all_event_rows(database)

    with pytest.raises(PacketRefused, match="non-empty tool_use_id"):
        packets.adopt(
            packet.packet_id,
            session_id=SESSION_A,
            tool_use_id="",
            reason="missing invocation id",
        )

    assert row_snapshot(database, packet.packet_id) == before_row
    assert all_event_rows(database) == before_events


def test_adopt_refuses_a_tool_use_id_already_bound_to_a_reserved_packet(
    packets: SubagentPackets, database: Database
) -> None:
    """One invocation may own at most one live packet: a ``tool_use_id``
    already bound to a DIFFERENT packet that is still ``reserved`` (a
    live claim) refuses the adoption, with zero writes."""

    live = create(packets, issue_id="INFRA-349-live")
    packets.reserve(live.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)

    candidate = create(packets, issue_id="INFRA-349-candidate")
    before_row = row_snapshot(database, candidate.packet_id)
    before_events = all_event_rows(database)

    with pytest.raises(PacketRefused, match="already bound to packet"):
        packets.adopt(
            candidate.packet_id,
            session_id=SESSION_A,
            tool_use_id=TOOL_USE_A,
            reason="duplicate invocation",
        )

    assert row_snapshot(database, candidate.packet_id) == before_row
    assert all_event_rows(database) == before_events
    assert packets.get(live.packet_id).state == "reserved"


def test_adopt_refuses_a_tool_use_id_already_bound_to_a_returned_packet(
    packets: SubagentPackets, database: Database
) -> None:
    """A ``returned`` packet still holds its claim until
    accepted/rejected/failed -- exactly like ``PacketAdmission``'s own
    overlap rule already treats ``returned`` as still live."""

    settled = create(packets, issue_id="INFRA-349-settled")
    packets.reserve(settled.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)
    packets.settle(settled.packet_id, outcome="completed", tool_use_id=TOOL_USE_A)

    candidate = create(packets, issue_id="INFRA-349-candidate-2")

    with pytest.raises(PacketRefused, match="already bound to packet"):
        packets.adopt(
            candidate.packet_id,
            session_id=SESSION_A,
            tool_use_id=TOOL_USE_A,
            reason="duplicate invocation against a returned packet",
        )


def test_adopt_allows_a_tool_use_id_freed_by_a_terminal_settlement(
    packets: SubagentPackets, database: Database
) -> None:
    """A ``tool_use_id`` bound to a packet that is now ``failed``,
    ``rejected``, or ``accepted`` is no longer live -- adopting a new
    planned packet under the same ``tool_use_id`` is allowed."""

    failed = create(packets, issue_id="INFRA-349-failed")
    packets.reserve(failed.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)
    packets.settle(failed.packet_id, outcome="failed", tool_use_id=TOOL_USE_A)
    # INFRA-359 (correction 9ed4d43f, P4/9.4): the SAME tool_use_id is
    # now live again under a fresh execution (e.g. a retry) -- this is
    # what makes re-adopting it truthful under the live-pairing
    # precondition.
    _seed_started_execution(database, child_id="freed-child", tool_use_id=TOOL_USE_A)

    candidate = create(packets, issue_id="INFRA-349-candidate-3")

    adopted = packets.adopt(
        candidate.packet_id,
        session_id=SESSION_A,
        tool_use_id=TOOL_USE_A,
        reason="tool_use_id freed by a failed settlement",
    )
    assert adopted.state == "reserved"


def test_adopt_runs_guard_and_after_hooks_like_reserve(
    packets: SubagentPackets, database: Database
) -> None:
    packet = create(packets)
    _seed_started_execution(database, child_id="guard-child", tool_use_id=TOOL_USE_A)
    guard_calls: list[bool] = []
    after_calls: list[bool] = []

    def guard(connection: object) -> str | None:
        guard_calls.append(True)
        return None

    def after(connection: object) -> None:
        after_calls.append(True)

    packets.adopt(
        packet.packet_id,
        session_id=SESSION_A,
        tool_use_id=TOOL_USE_A,
        reason="native child already running",
        guard=guard,
        after=after,
    )

    assert guard_calls == [True]
    assert after_calls == [True]


def test_adopt_guard_refusal_rolls_back_with_zero_writes(
    packets: SubagentPackets, database: Database
) -> None:
    packet = create(packets)
    _seed_started_execution(
        database, child_id="guard-refusal-child", tool_use_id=TOOL_USE_A
    )
    before_row = row_snapshot(database, packet.packet_id)
    before_events = all_event_rows(database)

    with pytest.raises(PacketRefused, match="scope_required"):
        packets.adopt(
            packet.packet_id,
            session_id=SESSION_A,
            tool_use_id=TOOL_USE_A,
            reason="native child already running",
            guard=lambda connection: "scope_required: issue_terminal",
        )

    assert row_snapshot(database, packet.packet_id) == before_row
    assert all_event_rows(database) == before_events


# --- hermes-command dispatch ----------------------------------------------


def test_retire_and_adopt_intents_are_registered() -> None:
    assert "retire_packet" in _ALLOWED_INTENTS
    assert "adopt_packet" in _ALLOWED_INTENTS


def test_retire_packet_command_model_parses_strictly() -> None:
    command = RetirePacketCommand(
        intent="retire_packet", packet_id="p-1", reason="scope superseded"
    )
    assert command.packet_id == "p-1"
    assert command.reason == "scope superseded"

    with pytest.raises(ValidationError):
        RetirePacketCommand(
            intent="retire_packet",
            packet_id="p-1",
            reason="scope superseded",
            extra_field="nope",
        )


def test_adopt_packet_command_model_parses_strictly() -> None:
    command = AdoptPacketCommand(
        intent="adopt_packet",
        packet_id="p-1",
        tool_use_id="toolu_015pcwRTegaBHLZ1PWfqddrV",
        reason="native child already running",
    )
    assert command.tool_use_id == "toolu_015pcwRTegaBHLZ1PWfqddrV"

    with pytest.raises(ValidationError):
        AdoptPacketCommand(
            intent="adopt_packet",
            packet_id="p-1",
            reason="missing tool_use_id",
        )


def test_retire_packet_intent_is_strict_and_routed(database: Database) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    seen: list[object] = []

    def retired(command: object) -> dict[str, object]:
        seen.append(command)
        return {"packet_id": command.packet_id, "state": "rejected"}  # type: ignore[attr-defined]

    service = HermesCommandService(queue, handlers={"retire_packet": retired})

    result = service.execute(
        {"intent": "retire_packet", "packet_id": "p-1", "reason": "scope superseded"}
    )

    assert result.code == "accepted"
    assert result.state == {"packet_id": "p-1", "state": "rejected"}
    assert seen[0].reason == "scope superseded"  # type: ignore[attr-defined]

    invalid = service.execute(
        {
            "intent": "retire_packet",
            "packet_id": "p-1",
            "reason": "scope superseded",
            "extra_field": "nope",
        }
    )
    assert invalid.code == "invalid_command"


def test_adopt_packet_intent_is_strict_and_routed(database: Database) -> None:
    queue = QueueService(database, EventStore(database), {"demo"})
    seen: list[object] = []

    def adopted(command: object) -> dict[str, object]:
        seen.append(command)
        return {"packet_id": command.packet_id, "state": "reserved"}  # type: ignore[attr-defined]

    service = HermesCommandService(queue, handlers={"adopt_packet": adopted})

    result = service.execute(
        {
            "intent": "adopt_packet",
            "packet_id": "p-1",
            "tool_use_id": "toolu_015pcwRTegaBHLZ1PWfqddrV",
            "reason": "native child already running",
        }
    )

    assert result.code == "accepted"
    assert result.state == {"packet_id": "p-1", "state": "reserved"}
    assert seen[0].tool_use_id == "toolu_015pcwRTegaBHLZ1PWfqddrV"  # type: ignore[attr-defined]

    missing_tool_use_id = service.execute(
        {
            "intent": "adopt_packet",
            "packet_id": "p-1",
            "reason": "native child already running",
        }
    )
    assert missing_tool_use_id.code == "invalid_command"


def test_retire_and_adopt_intents_surface_packet_refused_as_rejected(
    database: Database,
) -> None:
    """A ``PacketRefused`` raised by the real handler reaches the caller
    as an ordinary ``rejected`` result, exactly like every other packet
    intent (``PacketRefused`` subclasses ``ValueError``)."""

    queue = QueueService(database, EventStore(database), {"demo"})
    packets = SubagentPackets(
        database, events=EventStore(database), now=lambda: NOW
    )

    def retire_packet(command: object) -> dict[str, object]:
        packet = packets.retire(command.packet_id, reason=command.reason)  # type: ignore[attr-defined]
        return {"packet_id": packet.packet_id, "state": packet.state}

    def adopt_packet(command: object) -> dict[str, object]:
        packet = packets.adopt(
            command.packet_id,  # type: ignore[attr-defined]
            session_id=SESSION_A,
            tool_use_id=command.tool_use_id,  # type: ignore[attr-defined]
            reason=command.reason,  # type: ignore[attr-defined]
        )
        return {"packet_id": packet.packet_id, "state": packet.state}

    service = HermesCommandService(
        queue,
        handlers={"retire_packet": retire_packet, "adopt_packet": adopt_packet},
    )

    retire_result = service.execute(
        {
            "intent": "retire_packet",
            "packet_id": "does-not-exist",
            "reason": "never existed",
        }
    )
    assert retire_result.code == "rejected"
    assert "not retirable" in str(retire_result.state["reason"])

    packet = create(packets, issue_id="INFRA-349-dispatch")
    packets.reserve(packet.packet_id, session_id=SESSION_A, tool_use_id=TOOL_USE_A)
    # INFRA-359 (correction 9ed4d43f, P4/9.4): seed live pairings so
    # each adopt below reaches the refusal/success it actually tests
    # instead of refusing earlier on the adoption precondition.
    _seed_started_execution(database, child_id="dispatch-child", tool_use_id=TOOL_USE_B)
    _seed_started_execution(
        database,
        child_id="dispatch-live-child",
        tool_use_id="toolu_015pcwRTegaBHLZ1PWfqddrV",
    )

    adopt_result = service.execute(
        {
            "intent": "adopt_packet",
            "packet_id": packet.packet_id,
            "tool_use_id": TOOL_USE_B,
            "reason": "already reserved once",
        }
    )
    assert adopt_result.code == "rejected"
    assert "not reservable" in str(adopt_result.state["reason"])

    live = create(packets, issue_id="INFRA-349-dispatch-live")
    adopt_success = service.execute(
        {
            "intent": "adopt_packet",
            "packet_id": live.packet_id,
            "tool_use_id": "toolu_015pcwRTegaBHLZ1PWfqddrV",
            "reason": "native child already running",
        }
    )
    assert adopt_success.code == "accepted"
    assert adopt_success.state == {"packet_id": live.packet_id, "state": "reserved"}
