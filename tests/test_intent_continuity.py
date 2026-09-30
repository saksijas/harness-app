"""INFRA-327 end-to-end regression slice: the CURRENT user intent must
survive automatic goal continuation, compaction, and restart.

Each test below reproduces the issue's own "September 13" shape at the
durable Hermes boundary (the live journal holds no dedicated evidence
of that day's incident -- see ``docs/infra-327-current-intent.md``):
an older running goal persists after a human correction, a pause, a
cancellation, or a restart changes the controlling objective, and an
automatic continuation must never resume the obsolete one. Every test
seeds real database rows and drives the real code paths in
``intent_revision``, ``assignment_supersede``, ``lead_wakes``,
``lead_children``, ``lead_intake``, ``work_context``, and ``cli`` --
no mocks of the database; fakes only where the neighbouring test files
already use them for cmux/channel transports.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path

import pytest

import hermes_orchestrator.cli as cli_module
from hermes_orchestrator.assignment_supersede import (
    AssignmentReplayHolds,
    SupersedeRefused,
    supersede_with_corrected_instruction,
)
from hermes_orchestrator.channel_hub import ChannelCapabilities
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings, CmuxSurfaceRef
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.intent_revision import (
    ASSIGNMENT_READY,
    CONTROL_READY,
    HELD_PAUSED_EVENT,
    HELD_UNRECONCILED_EVENT,
    STALE_SUPERSEDED_EVENT,
    WORK_READY,
    admit_continuation,
    issue_intent,
    seat_intent,
    stale_continuations,
    unreconciled_inputs,
    work_ready_revision,
)
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.lead_children import LeadChildTracker
from hermes_orchestrator.lead_intake import LeadIntakePoll
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.native_intent import record_prompt_submitted
from hermes_orchestrator.operator_decisions import OperatorDecisions
from hermes_orchestrator.project_pauses import ProjectPauses
from hermes_orchestrator.work_context import work_context
from hermes_orchestrator.worktrees import WorktreeLeases
from tests.test_assignment_supersede import (
    PACKAGE_HASH,
    _seed_binding,
    _seed_cell,
    _seed_work_claim,
    _seed_worktree_lease,
)
from tests.test_channel_hub import (
    Sidecar,
    hub_for,
    issued_capability,
    register_message,
    seed_channel_event,
)
from tests.test_cli import (
    CliResult,
    _continue_work_command,
    _continue_work_handler,
    _extract_offer,
    _FakeHookStdin,
    _idle_dispatch_counts,
    _idle_dispatch_target_details,
    _IdleLinear,
    _patch_idle_linear,
    _poll_at_idle_boundary,
    _runtime_like,
    _seed_idle_dispatch,
    _spy_stop_composers,
    _write_fake_cmux_bin,
    base_arguments,
    invoke,
)
from tests.test_lead_intake import (
    ASSIGNMENT_ID as HELD_ASSIGNMENT_ID,
)
from tests.test_lead_intake import (
    CORRECTION_ID as HELD_CORRECTION_ID,
)
from tests.test_lead_intake import (
    NOW as HELD_NOW,
)
from tests.test_lead_intake import (
    OPERATION_ID as HELD_OPERATION_ID,
)
from tests.test_lead_intake import (
    SESSION as HELD_SESSION,
)
from tests.test_lead_intake import (
    SESSION as IDLE_SESSION,
)
from tests.test_lead_intake import (
    WAKE_ID as HELD_WAKE_ID,
)
from tests.test_lead_intake import (
    seed_active_cell,
    seed_assignment,
    seed_channel_registration,
    seed_control_operation,
    seed_work_ready_wake,
)
from tests.test_lead_wakes import (
    SESSION_ID as WAKES_SESSION_ID,
)
from tests.test_lead_wakes import (
    WAKE_NOW,
    build_wakes,
    seed_work_ready,
)

PROJECT = "demo"


def _open(path: Path) -> Database:
    return Database.open(path)


async def _drive_children_admission_through_hub(
    db_path: Path,
    *,
    cell_id: str,
    session_id: str,
    project_key: str,
    mixed_issue_id: str,
) -> None:
    """Sol correction 07bc9554 C03, driven through the real
    ``ChannelHub`` (not a direct DB write): a ``children.*`` receipt
    for a seat whose only assignment is cancelled is refused both by a
    fresh ``publish`` and by a reconnect ``_replay`` of an already
    durably-queued row -- no bytes either way -- while a FRESH receipt,
    once the seat also carries a continuable assignment (a mixed
    seat), delivers normally.

    Two FRESH (still ``published``) receipts are minted here, inside
    this hub-driving call, one per sub-boundary: admission's own
    ``CONTROL_READY`` gate only arbitrates a receipt that is still
    ``published`` at the moment of delivery -- once a call has already
    superseded one (exactly like a stale ``WORK_READY`` wake), a LATER
    delivery attempt for that same, now-non-``published`` id is no
    longer a gated continuation at all and would simply forward it, so
    each sub-boundary here gets its own never-before-touched receipt.
    """

    database = Database.open(db_path)
    try:
        control = ControlOperations(database, events=EventStore(database))
        publish_op = control.record(
            kind="children.completed",
            project_key=project_key,
            cell_id=cell_id,
            session_id=session_id,
            result={"child_id": "child-hub-publish", "outstanding": 0, "completed": 1},
            dedup_key=f"children.completed:{session_id}:hub-publish",
        )
        replay_op = control.record(
            kind="children.completed",
            project_key=project_key,
            cell_id=cell_id,
            session_id=session_id,
            result={"child_id": "child-hub-replay", "outstanding": 0, "completed": 1},
            dedup_key=f"children.completed:{session_id}:hub-replay",
        )
        assert publish_op is not None and replay_op is not None

        bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
        capabilities = ChannelCapabilities(
            database=database, state_dir=db_path.parent / "channel-caps"
        )
        bindings.bind_lead(
            project_key=project_key,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias="max-d",
            ref=CmuxSurfaceRef(workspace_uuid="9" * 8, surface_uuid="4" * 8),
        )
        binding = bindings.active_lead(cell_id)
        assert binding is not None
        bindings.record_classic(binding.binding_id, session_id)

        with tempfile.TemporaryDirectory() as short:
            socket_path = Path(short) / "hub.sock"
            hub = hub_for(database, bindings, capabilities, socket_path)
            await hub.start()
            try:
                # (i) a fresh ``publish`` of the cancelled-only seat's
                # own receipt is refused: no bytes.
                sidecar = await Sidecar.connect(hub.socket_path)
                await sidecar.send(
                    register_message(
                        issued_capability(capabilities, session_id),
                        session_id=session_id,
                        cell_id=cell_id,
                        profile="max-d",
                    )
                )
                assert await sidecar.receive() == {"op": "registered", "proto": 1}
                status = await hub.publish(
                    kind="HERMES_CONTROL_READY",
                    packet_id=publish_op.operation_id,
                    cell_id=cell_id,
                    session_id=session_id,
                )
                assert status == "superseded"
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)

                # (ii) a SECOND, still-``published`` cancelled-only
                # receipt, already durably queued as a ``channel_events``
                # row (a genuine race -- queued before this seat's only
                # assignment was cancelled), replayed on reconnect: also
                # refused, no bytes. ``seed_channel_event`` (imported from
                # ``tests.test_channel_hub``) hardcodes its OWN module's
                # ``cell_id`` ("cell-demo"), so this row is written
                # directly with the exact ``cell_id`` admission must
                # resolve this seat against.
                stamp_now = datetime.now(UTC).isoformat()
                with database.transaction() as connection:
                    connection.execute(
                        "INSERT INTO channel_events("
                        "event_id, kind, packet_id, cell_id, session_id, "
                        "state, attempts, created_at, updated_at, "
                        "published_at) VALUES (?, 'HERMES_CONTROL_READY', "
                        "?, ?, ?, 'pending', 1, ?, ?, ?)",
                        (
                            "event-9401-cancelled-replay",
                            replay_op.operation_id,
                            cell_id,
                            session_id,
                            stamp_now,
                            stamp_now,
                            stamp_now,
                        ),
                    )
                second = await Sidecar.connect(hub.socket_path)
                await second.send(
                    register_message(
                        issued_capability(capabilities, session_id),
                        session_id=session_id,
                        cell_id=cell_id,
                        profile="max-d",
                    )
                )
                assert await second.receive() == {"op": "registered", "proto": 1}
                await sidecar.expect_closed()
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(second.reader.readline(), timeout=0.3)
                event_row = database.execute(
                    "SELECT state FROM channel_events WHERE event_id = ?",
                    ("event-9401-cancelled-replay",),
                ).fetchone()
                assert str(event_row["state"]) == "superseded"

                # (iii) mixed seat: a fresh, continuable assignment
                # alongside the still-cancelled one -- a NEW receipt
                # DOES deliver.
                stamp = datetime.now(UTC).isoformat()
                with database.transaction() as connection:
                    connection.execute(
                        "INSERT INTO admitted_issues("
                        "issue_id, project_key, priority, state, "
                        "instruction_id, dependency_ready, overlap_risk, "
                        "admitted_at, updated_at) VALUES (?, ?, 1, "
                        "'in_development', ?, 1, 0, ?, ?)",
                        (
                            mixed_issue_id,
                            project_key,
                            f"chat-{mixed_issue_id}",
                            stamp,
                            stamp,
                        ),
                    )
                    connection.execute(
                        "INSERT INTO lead_assignments("
                        "assignment_id, schema_version, project_key, "
                        "issue_id, cell_id, session_id, profile_alias, "
                        "instruction_id, queue_transition, state, "
                        "created_at, updated_at, acknowledged_at) VALUES "
                        "(?, 1, ?, ?, ?, ?, 'max-d', ?, "
                        "'queued->in_development', 'acknowledged', ?, ?, ?)",
                        (
                            f"asn-{mixed_issue_id}",
                            project_key,
                            mixed_issue_id,
                            cell_id,
                            session_id,
                            f"chat-{mixed_issue_id}",
                            stamp,
                            stamp,
                            stamp,
                        ),
                    )
                control = ControlOperations(database, events=EventStore(database))
                mixed_op = control.record(
                    kind="children.completed",
                    project_key=project_key,
                    cell_id=cell_id,
                    session_id=session_id,
                    result={
                        "child_id": "child-9401-mixed",
                        "outstanding": 0,
                        "completed": 1,
                    },
                )
                assert mixed_op is not None
                status2 = await hub.publish(
                    kind="HERMES_CONTROL_READY",
                    packet_id=mixed_op.operation_id,
                    cell_id=cell_id,
                    session_id=session_id,
                )
                delivered = await second.receive()
                assert status2 == "published"
                assert delivered["packet_id"] == mixed_op.operation_id
                await second.close()
            finally:
                await hub.stop()
    finally:
        database.close()


async def _drive_hub_through_stale_replay_and_fresh_delivery(
    state_dir: Path,
    *,
    cell_id: str,
    session_id: str,
    stale_wake_id: str,
    fresh_operation_id: str,
) -> None:
    """Sol correction 07bc9554 (C02/C03 continuity check, driven through
    the real ``ChannelHub``, not a direct DB write): a stale
    continuation already durably queued as a ``channel_events`` row
    before a correction landed must never be resurrected by a
    reconnect ``_replay`` -- it is superseded and sends no bytes --
    while a genuinely current receipt still delivers through the same
    hub's ``publish``. Opens its own ``Database``/``ChannelHub``
    against the same on-disk state the rest of the test just
    committed.
    """

    database = Database.open(state_dir / "state.db")
    try:
        bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
        capabilities = ChannelCapabilities(
            database=database, state_dir=state_dir / "channel-caps"
        )
        bindings.bind_lead(
            project_key=PROJECT,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias="max-a",
            ref=CmuxSurfaceRef(workspace_uuid="w" * 8, surface_uuid="s" * 8),
        )
        binding = bindings.active_lead(cell_id)
        assert binding is not None
        bindings.record_classic(binding.binding_id, session_id)

        # This row simulates a genuine race: it was durably enqueued
        # while the wake was still current, and only afterward did the
        # correction land -- so only a reconnect ``_replay``, never a
        # fresh ``publish``, is what must catch and supersede it.
        seed_channel_event(
            database,
            event_id="event-9001-stale-replay",
            kind="HERMES_WORK_READY",
            packet_id=stale_wake_id,
            session_id=session_id,
            state="pending",
            stamp=datetime.now(UTC),
        )

        with tempfile.TemporaryDirectory() as short:
            socket_path = Path(short) / "hub.sock"
            hub = hub_for(database, bindings, capabilities, socket_path)
            await hub.start()
            try:
                sidecar = await Sidecar.connect(hub.socket_path)
                await sidecar.send(
                    register_message(
                        issued_capability(capabilities, session_id),
                        session_id=session_id,
                        cell_id=cell_id,
                        profile="max-a",
                    )
                )
                reply = await sidecar.receive()
                assert reply == {"op": "registered", "proto": 1}

                # The reconnect's own ``_replay`` re-runs admission on
                # the durable row and finds it stale: no bytes reach
                # this sidecar.
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)

                event_row = database.execute(
                    "SELECT state FROM channel_events WHERE event_id = ?",
                    ("event-9001-stale-replay",),
                ).fetchone()
                assert str(event_row["state"]) == "superseded"

                # The fresh, current-revision receipt DOES deliver.
                status = await hub.publish(
                    kind="HERMES_CONTROL_READY",
                    packet_id=fresh_operation_id,
                    cell_id=cell_id,
                    session_id=session_id,
                )
                delivered = await sidecar.receive()
                assert status == "published"
                assert delivered["packet_id"] == fresh_operation_id
                await sidecar.close()
            finally:
                await hub.stop()
    finally:
        database.close()


def _latest_checkpoint_payload(database: Database, lease_id: str) -> dict:
    row = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'worktree.checkpointed' AND aggregate_id = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (lease_id,),
    ).fetchone()
    assert row is not None
    return json.loads(str(row["payload_json"]))


async def _drive_hub_through_held_replay(
    state_dir: Path,
    *,
    cell_id: str,
    session_id: str,
    held_wake_id: str,
) -> None:
    """The unreconciled-input fence (Sol correction 86cf9b6c C05),
    driven through the real ``ChannelHub`` reconnect ``_replay``
    boundary: a pending channel event for a wake the fence is holding
    sends zero bytes, the row stays ``pending`` (never superseded --
    there is nothing wrong with the wake itself, only an unresolved
    human correction blocking it), and a ``channel.send_refused``
    breadcrumb naming the ``held`` outcome is journaled.
    """

    database = Database.open(state_dir / "state.db")
    try:
        bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
        capabilities = ChannelCapabilities(
            database=database, state_dir=state_dir / "channel-caps-held"
        )
        bindings.bind_lead(
            project_key=PROJECT,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias="max-a",
            # Same ref the later stale-replay hub-driving call binds --
            # a second ``bind_lead`` for the same cell/session with a
            # DIFFERENT ref would conflict; matching lets it converge
            # on the same existing row.
            ref=CmuxSurfaceRef(workspace_uuid="w" * 8, surface_uuid="s" * 8),
        )
        binding = bindings.active_lead(cell_id)
        assert binding is not None
        bindings.record_classic(binding.binding_id, session_id)

        seed_channel_event(
            database,
            event_id="event-9001-held-replay",
            kind="HERMES_WORK_READY",
            packet_id=held_wake_id,
            session_id=session_id,
            state="pending",
            stamp=datetime.now(UTC),
        )

        with tempfile.TemporaryDirectory() as short:
            socket_path = Path(short) / "hub-held.sock"
            hub = hub_for(database, bindings, capabilities, socket_path)
            await hub.start()
            try:
                sidecar = await Sidecar.connect(hub.socket_path)
                await sidecar.send(
                    register_message(
                        issued_capability(capabilities, session_id),
                        session_id=session_id,
                        cell_id=cell_id,
                        profile="max-a",
                    )
                )
                reply = await sidecar.receive()
                assert reply == {"op": "registered", "proto": 1}

                # Registration's own replay pass re-runs admission on
                # this pending row and finds it HELD: nothing reaches
                # this sidecar.
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(sidecar.reader.readline(), timeout=0.3)

                event_row = database.execute(
                    "SELECT state FROM channel_events WHERE event_id = ?",
                    ("event-9001-held-replay",),
                ).fetchone()
                assert str(event_row["state"]) == "pending"
                refusal = database.execute(
                    "SELECT payload_json FROM events WHERE event_type = "
                    "'channel.send_refused' AND aggregate_id = ?",
                    ("event-9001-held-replay",),
                ).fetchone()
                assert refusal is not None
                payload = json.loads(str(refusal["payload_json"]))
                assert payload["outcome"] == "held"
                await sidecar.close()
            finally:
                await hub.stop()
    finally:
        database.close()


# ---------------------------------------------------------------------
# 1. The named September 13 sequence.
# ---------------------------------------------------------------------


def test_september_13_stale_goal_sequence_cannot_resume_superseded_work(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The issue's own sequence, reproduced through the REAL native and
    CLI boundaries (Sol correction 393f72d5): a bound seat is assigned
    instruction A through the ordinary Stop-hook idle-dispatch path
    (``compose_issue_target``, ``"generated"`` provenance -- never
    human from the start), and the lead ACKNOWLEDGES it through the
    real intake path (``LeadIntakePoll.acknowledge`` with the offer
    token the idle boundary itself minted, which runs
    ``acknowledge_target_in`` and activates the issue) -- so the
    running goal this test corrects is a genuinely RUNNING
    (``acknowledged``) epoch, not a merely-published one. Only THEN do
    two background children start; its turn stops with both
    outstanding (a waiting continuation stamped R1) and a daemon-style
    ``work_ready`` wake is stamped at the same R1 moment. The human
    correction then arrives in real steps: a ``UserPromptSubmit`` hook
    payload through ``cmux-hook`` journals the native human-input
    boundary; a ``SessionStart source=compact`` hook payload through
    ``cmux-hook`` journals the compaction boundary; the database is
    closed and reopened (a restart); the children complete while every
    old continuation this seat carries is HELD (the wake through both
    ``next_offer`` and a ``ChannelHub`` reconnect replay, the child
    receipt after ``child_completed``) -- zero bytes, zero offers.
    Correction 393f72d5 C05-B's RUNNING-assignment route is then
    exercised directly: ``assignment-supersede --native-input <event
    id>`` against the ACKNOWLEDGED packet A, with NO PRIOR
    ``assignment-hold`` at all -- the identities are re-proven exactly
    as for a held published packet, the predecessor is CAS-superseded
    from ``acknowledged`` (the journal names ``predecessor_state:
    "acknowledged"``), and the in-flight/completed child identities are
    byte-identical before and after. ``hermes-command reconcile_input``
    then lifts the fence: the fresh epoch B offers/publishes, the
    obsolete assignment A and the R1-stamped wake can never be offered
    again -- through ``LeadIntakePoll.next_offer`` and through
    ``ChannelHub``'s own ``publish``/``_replay`` boundary -- and the
    old child receipt is superseded and re-minted under the current
    revision. Orientation (``work_context``) and the worktree
    checkpoint receipt both report the corrected owner/revision (the
    checkpoint payload differs before/after; the owner session does
    not). A second, independent scenario on its own seat proves the
    same supersession for the daemon's own ``work_ready`` replenishment
    wake.
    """

    _repo_root, state_dir = configured_repo
    CELL_1 = "cell-demo"  # fixed by ``_seed_idle_dispatch``
    ISSUE_1 = "INFRA-9"  # fixed by ``_seed_idle_dispatch``
    CHILD_A = "child-9001-a"
    CHILD_B = "child-9001-b"
    NOW_C = datetime(2026, 9, 13, 9, 10, tzinfo=UTC)

    # --- a. instruction A: a GENERATED dispatch through the real
    # Stop-hook idle-dispatch boundary (``compose_issue_target``) --
    # never human-authored from the start.
    _seed_idle_dispatch(state_dir)
    linear = _IdleLinear()
    _patch_idle_linear(monkeypatch, linear)
    first = _poll_at_idle_boundary(configured_repo, monkeypatch)
    assert first.exit_code == 0
    reason = json.loads(first.stdout)["reason"]
    assert "HERMES_ASSIGNMENT_READY" in reason
    packet_a_id, offer_token_a = _extract_offer(reason)

    database = Database.open(state_dir / "state.db")
    try:
        provenance_a = database.scalar(
            "SELECT instruction_provenance FROM lead_assignments "
            "WHERE assignment_id = ?",
            (packet_a_id,),
        )
        assert provenance_a == "generated"  # the idle dispatcher stamps this durably

        # --- a2. the lead ACKNOWLEDGES the composed target through the
        # REAL intake path -- ``LeadIntakePoll.acknowledge`` with the
        # offer token the idle boundary itself minted, which runs
        # ``acknowledge_target_in`` and activates the issue -- BEFORE
        # any child starts. The running goal this test later corrects
        # is a genuinely ACKNOWLEDGED epoch, never a merely-published
        # one: correction 393f72d5 C05-B's running-assignment path is
        # only exercised for real when the predecessor is actually
        # running.
        ack_poll = LeadIntakePoll(database=database, now=lambda: NOW_C)
        assert ack_poll.acknowledge(
            session_id=IDLE_SESSION,
            packet_id=packet_a_id,
            offer_token=offer_token_a,
        )
        assignment_state_a = database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (packet_a_id,),
        )
        assert str(assignment_state_a) == "acknowledged"
        issue_state_a = database.scalar(
            "SELECT state FROM admitted_issues WHERE issue_id = ?", (ISSUE_1,)
        )
        assert str(issue_state_a) == "in_development"

        intent_a = issue_intent(
            database, project_key=PROJECT, issue_id=ISSUE_1, session_id=IDLE_SESSION
        )
        assert intent_a is not None and intent_a.provenance == "generated"

        # The idle boundary's own poll already claimed/offered packet A,
        # and the ACK above just delivered it -- snapshotted here
        # (AFTER that genuine acknowledgement) so later steps can prove
        # the correction produces no NEW delivery attempt for it.
        delivery_a_before = database.execute(
            "SELECT state, attempts, offer_token, claimed_at, updated_at "
            "FROM lead_intake_deliveries WHERE packet_id = ?",
            (packet_a_id,),
        ).fetchall()
        delivery_a_before_snapshot = [dict(row) for row in delivery_a_before]

        # --- b. the lead's turn stops with two background children
        # outstanding: a waiting continuation stamped with R1.
        events = EventStore(database)
        control = ControlOperations(database, events=events)
        tracker = LeadChildTracker(database, control=control, events=events)
        assert tracker.child_started(IDLE_SESSION, CHILD_A) is True
        assert tracker.child_started(IDLE_SESSION, CHILD_B) is True
        continuation = tracker.record_turn_stop(IDLE_SESSION)
        assert continuation is not None
        r1 = seat_intent(
            database, project_key=PROJECT, cell_id=CELL_1, session_id=IDLE_SESSION
        ).revision
        assert continuation.intent_revision == r1

        # A daemon ``work_ready``-style wake for the SAME issue, stamped
        # at the same R1 moment -- the second automatic continuation
        # this exact seat is carrying when the correction lands.
        stale_wake_id = "9001" * 8
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_terminal_wakes("
                "wake_id, schema_version, project_key, issue_id, cell_id, "
                "session_id, profile_alias, turn_key, kind, reason, state, "
                "created_at, intent_revision) VALUES (?, 1, ?, ?, ?, ?, "
                "'max-a', ?, 'completed', 'turn completed', 'pending', ?, ?)",
                (
                    stale_wake_id,
                    PROJECT,
                    ISSUE_1,
                    CELL_1,
                    IDLE_SESSION,
                    f"work-ready:{ISSUE_1}#{r1[:16]}",
                    datetime.now(UTC).isoformat(),
                    r1,
                ),
            )
    finally:
        database.close()

    # --- b2. a worktree-lease checkpoint of the ORIGINAL epoch, taken
    # before any correction -- the "before" side of step (g)'s stamp
    # comparison.
    database = Database.open(state_dir / "state.db")
    try:
        lease_id = database.scalar(
            "SELECT worktree_lease_id FROM lead_assignments WHERE assignment_id = ?",
            (packet_a_id,),
        )
        assert lease_id is not None
        leases = WorktreeLeases(database, events=EventStore(database))
        leases.record_checkpoint(
            lease_id, checkpoint_id="chk-9001-before", sha="c" * 40, message=None
        )
        payload_before = _latest_checkpoint_payload(database, lease_id)
        assert payload_before["owner_session_id"] == IDLE_SESSION
        assert payload_before["assignment_id"] == packet_a_id
    finally:
        database.close()

    # --- b. the human correction arrives in the seat's own pane, as a
    # REAL ``UserPromptSubmit`` hook payload through the self-gating
    # ``cmux-hook`` adapter (a fake cmux binary stands in for the real
    # one; forwarding is untouched). This is the ONLY authenticated
    # origin for the correction in this sequence -- no
    # ``OperatorDecisions`` row is ever raised.
    record_dir = state_dir / "cmux-records"
    cmux_bin = state_dir / "fake-cmux"
    _write_fake_cmux_bin(cmux_bin, record_dir)
    monkeypatch.setenv("CMUX_CLAUDE_HOOKS_DISABLED", "1")

    def _run_hook(payload: bytes, *event_args: str) -> CliResult:
        monkeypatch.setattr(cli_module.sys, "stdin", _FakeHookStdin(payload))
        result = invoke(
            [
                *base_arguments(configured_repo),
                "cmux-hook",
                "--timeout",
                "5",
                "--cmux-bin",
                str(cmux_bin),
                "--",
                *event_args,
            ]
        )
        assert result.exit_code == 0, result.stderr
        return result

    corrected_prompt = "stop; use exponential backoff instead, never a naive retry"
    prompt_payload = json.dumps(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": IDLE_SESSION,
            "prompt": corrected_prompt,
        }
    ).encode("utf-8")
    _run_hook(prompt_payload, "claude", "prompt-submit")

    database = Database.open(state_dir / "state.db")
    try:
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM events WHERE event_type = "
                    "'lead_prompt.submitted' AND aggregate_id = ?",
                    (IDLE_SESSION,),
                )
            )
            == 1
        )
        prompt_event_id = database.scalar(
            "SELECT event_id FROM events WHERE event_type = "
            "'lead_prompt.submitted' AND aggregate_id = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (IDLE_SESSION,),
        )
        assert prompt_event_id is not None
        # The native hook boundary also minted the durable
        # reconciliation handle: a published ``lead_input.received`` op
        # for this session (Sol correction 86cf9b6c C05).
        input_op_id = database.scalar(
            "SELECT operation_id FROM control_operations WHERE kind = "
            "'lead_input.received' AND session_id = ? AND state = "
            "'published'",
            (IDLE_SESSION,),
        )
        assert input_op_id is not None
        assert unreconciled_inputs(database._connection, IDLE_SESSION) == (
            str(input_op_id),
        )
    finally:
        database.close()

    # --- c. compaction arrives as a real ``SessionStart
    # source=compact`` hook payload through ``cmux-hook``, then the
    # database is closed and reopened -- a restart -- before anything
    # else happens.
    compact_payload = json.dumps(
        {
            "hook_event_name": "SessionStart",
            "session_id": IDLE_SESSION,
            "source": "compact",
        }
    ).encode("utf-8")
    _run_hook(compact_payload, "claude", "session-start")

    database = Database.open(state_dir / "state.db")
    try:
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM events WHERE event_type = "
                    "'context.compacted' AND aggregate_id = ?",
                    (IDLE_SESSION,),
                )
            )
            == 1
        )

        # --- d. every OLD continuation this seat is carrying is HELD --
        # never delivered, never re-minted -- while the human prompt
        # awaits reconciliation. The ``lead_input.received`` receipt
        # ITSELF is not a gated continuation (only WORK_READY and
        # children.* are) -- it is an ordinary lead-actionable receipt,
        # so the fallback poll offers exactly (and only) THAT: never
        # the stamped wake below. It is deliberately left un-acked here
        # (see the SRC DEFECT noted in the final report: an ordinary
        # transport ACK of this receipt silently satisfies
        # ``unreconciled_inputs`` without ever verifying a disposition
        # through ``reconcile_input`` -- acking it here would defeat
        # the very fence this step proves).
        events = EventStore(database)
        poll = LeadIntakePoll(database=database, now=lambda: NOW_C)
        pre_reconcile_offer = poll.next_offer(IDLE_SESSION)
        assert pre_reconcile_offer is not None
        assert pre_reconcile_offer.kind == "HERMES_CONTROL_READY"
        assert pre_reconcile_offer.packet_id == str(input_op_id)

        with database.transaction() as connection:
            held_wake_admission = admit_continuation(
                connection,
                events=events,
                kind=WORK_READY,
                packet_id=stale_wake_id,
                project_key=PROJECT,
                cell_id=CELL_1,
                session_id=IDLE_SESSION,
            )
        assert held_wake_admission.outcome == "held"
        wake_row = database.execute(
            "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
            (stale_wake_id,),
        ).fetchone()
        # Held, not superseded: the wake stays pending for a later pass.
        assert str(wake_row["state"]) == "pending"
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM events WHERE event_type = ? "
                    "AND aggregate_id = ?",
                    (HELD_UNRECONCILED_EVENT, stale_wake_id),
                )
            )
            == 1
        )

        # The children complete WHILE the fence is up: the receipt IS
        # recorded (the fact is never lost -- it is stamped at RECORD
        # time with whatever the seat revision is right now), but
        # admission HOLDS it -- no supersede, no re-mint, not offered.
        control = ControlOperations(database, events=events)
        tracker_after = LeadChildTracker(
            database, control=control, events=events, now=lambda: NOW_C
        )
        refill_op = tracker_after.child_completed(IDLE_SESSION, CHILD_A)
        assert refill_op is not None
        assert refill_op.kind == "children.refill"
        completion_op = tracker_after.child_completed(IDLE_SESSION, CHILD_B)
        assert completion_op is not None
        assert completion_op.kind == "children.completed"

        with database.transaction() as connection:
            held_admission = admit_continuation(
                connection,
                events=events,
                kind=CONTROL_READY,
                packet_id=completion_op.operation_id,
                project_key=PROJECT,
                cell_id=CELL_1,
                session_id=IDLE_SESSION,
                control=control,
            )
        assert held_admission.outcome == "held"
        assert control.get(completion_op.operation_id).state == "published"
        remaining_receipts = database.scalar(
            "SELECT COUNT(*) FROM control_operations WHERE kind = "
            "'children.completed'"
        )
        assert int(remaining_receipts) == 1  # no re-mint while fenced
    finally:
        database.close()

    # ``ChannelHub``'s own reconnect ``_replay`` boundary holds the SAME
    # wake identically: zero bytes, the row stays pending, and a
    # ``channel.send_refused`` breadcrumb is journaled.
    asyncio.run(
        _drive_hub_through_held_replay(
            state_dir,
            cell_id=CELL_1,
            session_id=IDLE_SESSION,
            held_wake_id=stale_wake_id,
        )
    )

    # --- e. the lead reconciles through the SUPPORTED path: correction
    # 393f72d5 C05-B's RUNNING-assignment route -- packet A is already
    # ``acknowledged`` (step a2), so ``assignment-supersede
    # --native-input`` naming the EXACT recorded prompt event (never an
    # ``OperatorDecisions`` row) is called directly, with NO PRIOR
    # ``assignment-hold`` at all: an authenticated origin re-proves the
    # identities and CAS-supersedes the acknowledged epoch outright.
    # Then ``hermes-command reconcile_input`` lifts the fence.
    database = Database.open(state_dir / "state.db")
    try:
        children_before_supersede = [
            dict(row)
            for row in database.execute(
                "SELECT * FROM lead_children WHERE session_id = ? "
                "ORDER BY child_id",
                (IDLE_SESSION,),
            ).fetchall()
        ]
    finally:
        database.close()
    assert {row["child_id"] for row in children_before_supersede} == {
        CHILD_A,
        CHILD_B,
    }

    supersede_result = invoke(
        [
            *base_arguments(configured_repo),
            "assignment-supersede",
            "--assignment",
            packet_a_id,
            "--session",
            IDLE_SESSION,
            "--instruction",
            corrected_prompt,
            "--reason",
            "operator correction: retries must back off",
            "--native-input",
            str(prompt_event_id),
            "--json",
        ]
    )
    assert supersede_result.exit_code == 0, supersede_result.stderr
    supersede_payload = json.loads(supersede_result.stdout)
    assert supersede_payload["kind"] == "superseded"
    packet_b_id = supersede_payload["successor_assignment_id"]
    assert packet_b_id is not None
    assert packet_b_id != packet_a_id

    database = Database.open(state_dir / "state.db")
    try:
        predecessor_state_after = database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (packet_a_id,),
        )
        assert str(predecessor_state_after) == "superseded"
        correction_payload = json.loads(
            str(
                database.scalar(
                    "SELECT payload_json FROM events WHERE event_type = "
                    "'assignment.superseded_with_correction' AND "
                    "aggregate_id = ? ORDER BY sequence DESC LIMIT 1",
                    (packet_a_id,),
                )
            )
        )
        # The running path leaves durable proof it ran: no hold was
        # ever placed or released for packet A, and the journal names
        # the predecessor's state as it actually was.
        assert correction_payload["predecessor_state"] == "acknowledged"
        assert correction_payload["successor_assignment_id"] == packet_b_id
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM assignment_replay_holds "
                "WHERE assignment_id = ?",
                (packet_a_id,),
            )
            == 0
        )

        provenance_b = database.scalar(
            "SELECT instruction_provenance FROM lead_assignments "
            "WHERE assignment_id = ?",
            (packet_b_id,),
        )
        assert str(provenance_b) == "human"
        body_b = database.scalar(
            "SELECT instruction_body FROM lead_assignments WHERE assignment_id = ?",
            (packet_b_id,),
        )
        assert str(body_b) == corrected_prompt

        # In-flight/completed child identities are untouched by the
        # running-assignment supersede -- byte-identical rows.
        children_after_supersede = [
            dict(row)
            for row in database.execute(
                "SELECT * FROM lead_children WHERE session_id = ? "
                "ORDER BY child_id",
                (IDLE_SESSION,),
            ).fetchall()
        ]
        assert children_after_supersede == children_before_supersede

        # The fence is STILL up: the native-input supersede alone does
        # not acknowledge the ``lead_input.received`` op.
        assert unreconciled_inputs(database._connection, IDLE_SESSION) == (
            str(input_op_id),
        )
    finally:
        database.close()

    reconcile_request = json.dumps(
        {
            "intent": "reconcile_input",
            "operation_id": str(input_op_id),
            "session_id": IDLE_SESSION,
            "disposition": "superseded",
            "reference": packet_b_id,
        }
    )
    reconcile_result = invoke(
        [
            *base_arguments(configured_repo),
            "hermes-command",
            "--json",
            reconcile_request,
        ]
    )
    assert reconcile_result.exit_code == 0, reconcile_result.stderr
    reconcile_payload = json.loads(reconcile_result.stdout)
    assert reconcile_payload["code"] == "accepted"
    assert reconcile_payload["state"]["unreconciled_inputs"] == []

    database = Database.open(state_dir / "state.db")
    try:
        assert unreconciled_inputs(database._connection, IDLE_SESSION) == ()
        # Tidy up the earlier informational offer's own delivery row
        # (``lead_intake_deliveries`` allows at most one outstanding
        # offer per session): ``reconcile_input`` above is what ACTUALLY
        # lifted the fence (``unreconciled_inputs`` is already empty,
        # asserted above); this transport-level ack is a harmless,
        # redundant tidy of an already-settled control operation, not a
        # second route to reconciliation.
        cleanup_poll = LeadIntakePoll(database=database, now=lambda: NOW_C)
        assert cleanup_poll.acknowledge(
            session_id=IDLE_SESSION,
            packet_id=str(input_op_id),
            offer_token=pre_reconcile_offer.offer_token,
        )
        r2 = seat_intent(
            database, project_key=PROJECT, cell_id=CELL_1, session_id=IDLE_SESSION
        ).revision
        assert r2 != r1
        # The held-replay hub-driving call above stopped its OWN hub,
        # closing the channel registration it opened (``hub_stopped``)
        # -- ``next_offer``'s hard "channel is healthy" precondition
        # needs a fresh active row to keep exercising the fallback poll
        # below.
        seed_channel_registration(
            database,
            session_id=IDLE_SESSION,
            cell_id=CELL_1,
            registration_id="reg-9001-restored",
            # Newer than the held-replay hub's own real-wall-clock
            # registration (which it closed on ``hub.stop()``) so this
            # row -- ordered by ``connected_at`` -- wins as the newest.
            connected_at=datetime.now(UTC).isoformat(),
        )
        # ``channel_registration_status`` also requires the row's
        # ``hub_incarnation_id`` to match the newest recorded
        # incarnation (a dead hub's own "active" row is otherwise
        # ``CHANNEL_ORPHANED``) -- ``seed_channel_registration`` leaves
        # it NULL, so it is stamped directly here.
        newest_incarnation = database.scalar(
            "SELECT hub_incarnation_id FROM channel_hub_incarnations "
            "ORDER BY started_at DESC, rowid DESC LIMIT 1"
        )
        if newest_incarnation is not None:
            with database.transaction() as connection:
                connection.execute(
                    "UPDATE channel_registrations SET hub_incarnation_id = ? "
                    "WHERE registration_id = 'reg-9001-restored'",
                    (newest_incarnation,),
                )
        # The per-issue revision (what ``work_context`` reports under
        # each assignment's own "intent") is a distinct digest from the
        # seat-wide one above, but moves for the identical reason.
        issue_r2 = issue_intent(
            database, project_key=PROJECT, issue_id=ISSUE_1, session_id=IDLE_SESSION
        ).revision
        assert issue_r2 != intent_a.revision

        # --- f. the fence is lifted: the OLD wake is now superseded
        # (stale -- its stamp no longer matches the current revision),
        # never delivered, through the fallback poll; what IS offered
        # is the fresh epoch B, never a packet naming A.
        poll = LeadIntakePoll(database=database, now=lambda: NOW_C)
        offer = poll.next_offer(IDLE_SESSION)
        assert offer is not None
        assert offer.kind == "HERMES_ASSIGNMENT_READY"
        assert offer.packet_id == packet_b_id
        assert offer.packet_id != packet_a_id
        # No NEW delivery attempt for A: its own delivery row(s) are
        # byte-identical to the snapshot taken right after it was first
        # offered, before the correction ever landed.
        delivery_a_after = database.execute(
            "SELECT state, attempts, offer_token, claimed_at, updated_at "
            "FROM lead_intake_deliveries WHERE packet_id = ?",
            (packet_a_id,),
        ).fetchall()
        assert [dict(row) for row in delivery_a_after] == delivery_a_before_snapshot

        stale_wake_row = database.execute(
            "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?", (stale_wake_id,)
        ).fetchone()
        assert str(stale_wake_row["state"]) == "superseded"
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM events WHERE event_type = ? "
                    "AND aggregate_id = ?",
                    (STALE_SUPERSEDED_EVENT, stale_wake_id),
                )
            )
            == 1
        )

        # The OLD child receipt is superseded and RE-MINTED under the
        # CURRENT seat revision -- the fact of both children completing
        # is never lost, and the lead learns it under the intent it is
        # actually bound to now. The ``next_offer`` call above already
        # ran admission over EVERY candidate in creation order (the
        # completion receipt is older than packet B) while sifting
        # through to the winning offer, so the supersede-and-remint
        # already happened as a side effect of that single call -- a
        # SECOND admission attempt on the now-superseded original would
        # itself be a terminal no-op (correction 86cf9b6c C02), so the
        # re-mint is read back directly instead of re-triggered.
        events = EventStore(database)
        control = ControlOperations(database, events=events)
        assert control.get(completion_op.operation_id).state == "superseded"
        refreshed_row = database.execute(
            "SELECT operation_id, state, result_json FROM control_operations "
            "WHERE kind = 'children.completed' AND operation_id != ?",
            (completion_op.operation_id,),
        ).fetchone()
        assert refreshed_row is not None
        assert str(refreshed_row["state"]) == "published"
        refreshed_result = json.loads(str(refreshed_row["result_json"]))
        assert refreshed_result["refreshed_from"] == completion_op.operation_id
        assert refreshed_result["intent_revision"] == r2
        refreshed_operation_id = str(refreshed_row["operation_id"])
    finally:
        database.close()

    # The re-minted receipt DOES deliver, through the real
    # ``ChannelHub``: a SECOND, still-``pending`` R1-stamped wake (the
    # first is already superseded above) with a ``channel_events`` row
    # seeded exactly as if it had already been durably queued (a
    # genuine race -- queued before the correction landed), then
    # reconnect -- ``_replay`` re-runs admission on the SAME row and
    # must supersede it, sending no bytes; the FRESH receipt (stamped
    # with the current seat revision) IS delivered on its own
    # ``publish`` call.
    stale_wake_id_2 = "9002" * 8
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_terminal_wakes("
                "wake_id, schema_version, project_key, issue_id, cell_id, "
                "session_id, profile_alias, turn_key, kind, reason, state, "
                "created_at, intent_revision) VALUES (?, 1, ?, ?, ?, ?, "
                "'max-a', ?, 'completed', 'turn completed', 'pending', ?, ?)",
                (
                    stale_wake_id_2,
                    PROJECT,
                    ISSUE_1,
                    CELL_1,
                    IDLE_SESSION,
                    f"work-ready:{ISSUE_1}#{r1[:16]}-2",
                    datetime.now(UTC).isoformat(),
                    r1,
                ),
            )
    finally:
        database.close()

    asyncio.run(
        _drive_hub_through_stale_replay_and_fresh_delivery(
            state_dir,
            cell_id=CELL_1,
            session_id=IDLE_SESSION,
            stale_wake_id=stale_wake_id_2,
            fresh_operation_id=refreshed_operation_id,
        )
    )

    database = Database.open(state_dir / "state.db")
    try:
        # orientation reports the current epoch, its human provenance,
        # the newest human input, the last compaction, and the stale
        # continuation with its ORIGINAL effects (both children
        # completed, never undone).
        context = work_context(database, IDLE_SESSION, cell_id=CELL_1)
        assert context is not None
        matches = [a for a in context["assignments"] if a["issue_id"] == ISSUE_1]
        assert len(matches) == 1
        assert matches[0]["intent"]["revision"] == issue_r2
        assert matches[0]["provenance"] == "human"
        assert matches[0]["instruction"] == corrected_prompt
        assert context["intent"]["latest_human_input"] is not None
        assert context["intent"]["last_compaction"] is not None
        assert context["intent"]["last_compaction"]["source"] == "compact"
        stale = context["intent"]["stale_continuations"]
        assert len(stale) >= 1
        matching_stale = [
            entry
            for entry in stale
            if entry["issues"] and entry["issues"][0]["issue_id"] == ISSUE_1
        ]
        assert matching_stale
        effects = matching_stale[0]["effects"]
        assert set(effects["children_completed"]) == {CHILD_A, CHILD_B}
        assert effects["children_in_flight"] == []
        assert effects["undone"] == []

        # --- g. the checkpoint stamp moved: a DIFFERENT
        # intent_revision/seat_revision than the pre-correction
        # checkpoint, with the SAME owner session (the seat never
        # changed -- only what it is bound to).
        leases = WorktreeLeases(database, events=EventStore(database))
        leases.record_checkpoint(
            lease_id,
            checkpoint_id="chk-9001-after",
            sha="d" * 40,
            message="checkpoint",
        )
        payload_after = _latest_checkpoint_payload(database, lease_id)
        assert payload_after["owner_session_id"] == IDLE_SESSION
        assert payload_after["owner_session_id"] == payload_before["owner_session_id"]
        assert payload_after["intent_revision"] != payload_before["intent_revision"]
        assert payload_after["seat_revision"] != payload_before["seat_revision"]
    finally:
        database.close()

    # --- a SECOND, independent scenario: the daemon's own
    # work_ready replenishment wake for a second queued issue, stamped
    # BEFORE a correction, is superseded (never offered) once the
    # correction moves the revision, and a fresh commit afterwards
    # mints a NEW wake under a distinct turn key and revision. Kept on
    # its own database so its lane-headroom/ranking math is never
    # perturbed by the first scenario's own occupied issue.
    ISSUE_2 = "INFRA-9002"
    database_e = _open(tmp_path / "second" / "state.db")
    try:
        seed_work_ready(database_e, issue_id=ISSUE_2)
        seed_channel_registration(
            database_e,
            session_id=str(WAKES_SESSION_ID),
            cell_id="cell-demo",
            registration_id="reg-9002",
        )
        # Real 32-hex wake ids: ``next_offer``'s envelope pattern
        # refuses ``build_wakes``'s default short ids outright.
        wakes = build_wakes(
            database_e, ids=iter(f"{index:032x}" for index in range(1, 100))
        )
        wake_before = wakes.commit_work_ready(PROJECT, freshness_minutes=5)
        assert wake_before is not None
        revision_before = wake_before.intent_revision

        correction_id_2 = "f" * 32
        with database_e.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_corrections("
                "correction_id, project_key, issue_id, source, repository, "
                "branch, pr_number, reviewed_sha, packets_json, state, "
                "created_at) VALUES (?, ?, ?, 'operator', 'owner/demo', "
                "'feature/x', 1, 'deadbeef', '[]', 'pending', ?)",
                (
                    correction_id_2,
                    PROJECT,
                    ISSUE_2,
                    # Strictly newer than the wake's own created_at so
                    # ``next_offer``'s sort tries the (now-stale) wake
                    # FIRST -- superseding it -- before falling through
                    # to this correction in the very same poll call.
                    (WAKE_NOW + timedelta(seconds=1)).isoformat(),
                ),
            )

        poll_e = LeadIntakePoll(database=database_e, now=lambda: WAKE_NOW)
        offer_e = poll_e.next_offer(str(WAKES_SESSION_ID))
        assert offer_e is not None
        assert offer_e.kind == "HERMES_CORRECTION_READY"
        assert offer_e.packet_id == correction_id_2

        wake_row = database_e.execute(
            "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
            (wake_before.wake_id,),
        ).fetchone()
        assert str(wake_row["state"]) == "superseded"
        stale_count_e = database_e.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ? AND aggregate_id = ?",
            (STALE_SUPERSEDED_EVENT, wake_before.wake_id),
        )
        assert int(stale_count_e) == 1

        wake_after = wakes.commit_work_ready(PROJECT, freshness_minutes=5)
        assert wake_after is not None
        assert wake_after.wake_id != wake_before.wake_id
        assert wake_after.turn_key != wake_before.turn_key
        assert wake_after.intent_revision != revision_before
    finally:
        database_e.close()


def test_older_native_input_cannot_replace_a_newer_reconciled_instruction(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Correction 393f72d5 C04/C05-A: freshness is enforced against the
    session's own newest ``lead_prompt.submitted`` event, never
    creation order of ``reconcile_input`` calls. Two native prompts
    land through the real ``cmux-hook`` boundary, A then B; B corrects
    the running (acknowledged) assignment through the RUNNING path and
    is reconciled. A later attempt to correct with the now-stale A is
    refused ``PROVENANCE_STALE`` by the CLI (exit 1, zero writes),
    ``reconcile_input superseded`` for A is refused (no live successor
    was ever recorded from A's own event), and only ``reconcile_input
    stale`` settles it. After a restart the live human epoch is still
    B's successor and no input is left unreconciled."""

    _repo_root, state_dir = configured_repo
    ISSUE_1 = "INFRA-9"  # fixed by ``_seed_idle_dispatch``

    _seed_idle_dispatch(state_dir)
    linear = _IdleLinear()
    _patch_idle_linear(monkeypatch, linear)
    first = _poll_at_idle_boundary(configured_repo, monkeypatch)
    assert first.exit_code == 0
    reason = json.loads(first.stdout)["reason"]
    assert "HERMES_ASSIGNMENT_READY" in reason
    packet_a_id, offer_token_a = _extract_offer(reason)

    # The running goal this test corrects is a genuinely ACKNOWLEDGED
    # epoch (correction 393f72d5 C05-B's running path).
    database = Database.open(state_dir / "state.db")
    try:
        ack_poll = LeadIntakePoll(database=database)
        assert ack_poll.acknowledge(
            session_id=IDLE_SESSION,
            packet_id=packet_a_id,
            offer_token=offer_token_a,
        )
    finally:
        database.close()

    record_dir = state_dir / "cmux-records"
    cmux_bin = state_dir / "fake-cmux"
    _write_fake_cmux_bin(cmux_bin, record_dir)
    monkeypatch.setenv("CMUX_CLAUDE_HOOKS_DISABLED", "1")

    def _run_hook(payload: bytes, *event_args: str) -> CliResult:
        monkeypatch.setattr(cli_module.sys, "stdin", _FakeHookStdin(payload))
        result = invoke(
            [
                *base_arguments(configured_repo),
                "cmux-hook",
                "--timeout",
                "5",
                "--cmux-bin",
                str(cmux_bin),
                "--",
                *event_args,
            ]
        )
        assert result.exit_code == 0, result.stderr
        return result

    prompt_a = "use exponential backoff, not a naive retry"
    prompt_b = "actually just disable retries entirely"
    for prompt in (prompt_a, prompt_b):
        _run_hook(
            json.dumps(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": IDLE_SESSION,
                    "prompt": prompt,
                }
            ).encode("utf-8"),
            "claude",
            "prompt-submit",
        )

    database = Database.open(state_dir / "state.db")
    try:
        prompt_events = database.execute(
            "SELECT event_id FROM events WHERE event_type = "
            "'lead_prompt.submitted' AND aggregate_id = ? ORDER BY sequence ASC",
            (IDLE_SESSION,),
        ).fetchall()
        assert len(prompt_events) == 2
        event_a_id = str(prompt_events[0]["event_id"])
        event_b_id = str(prompt_events[1]["event_id"])

        op_rows = database.execute(
            "SELECT operation_id, result_json FROM control_operations "
            "WHERE kind = 'lead_input.received' AND session_id = ? "
            "AND state = 'published' ORDER BY created_at ASC, rowid ASC",
            (IDLE_SESSION,),
        ).fetchall()
        assert len(op_rows) == 2
        by_event = {
            json.loads(str(row["result_json"]))["input_event_id"]: str(
                row["operation_id"]
            )
            for row in op_rows
        }
        op_a_id = by_event[event_a_id]
        op_b_id = by_event[event_b_id]
        assert unreconciled_inputs(database._connection, IDLE_SESSION) == (
            op_a_id,
            op_b_id,
        )
    finally:
        database.close()

    # B is the newest input -- it corrects the running assignment
    # directly, through the running path (no prior hold).
    supersede_b = invoke(
        [
            *base_arguments(configured_repo),
            "assignment-supersede",
            "--assignment",
            packet_a_id,
            "--session",
            IDLE_SESSION,
            "--instruction",
            prompt_b,
            "--reason",
            "operator correction: disable retries",
            "--native-input",
            event_b_id,
            "--json",
        ]
    )
    assert supersede_b.exit_code == 0, supersede_b.stderr
    packet_b_id = json.loads(supersede_b.stdout)["successor_assignment_id"]
    assert packet_b_id is not None

    reconcile_b = invoke(
        [
            *base_arguments(configured_repo),
            "hermes-command",
            "--json",
            json.dumps(
                {
                    "intent": "reconcile_input",
                    "operation_id": op_b_id,
                    "session_id": IDLE_SESSION,
                    "disposition": "superseded",
                    "reference": packet_b_id,
                }
            ),
        ]
    )
    assert reconcile_b.exit_code == 0, reconcile_b.stderr
    assert json.loads(reconcile_b.stdout)["code"] == "accepted"

    # A durable replay hold on the now-live epoch B, exactly the
    # ordinary published-packet route -- proving freshness is enforced
    # independent of hold vs. running-path branch: A is refused for
    # being stale no matter which branch reaches the check.
    hold_b = invoke(
        [
            *base_arguments(configured_repo),
            "assignment-hold",
            "--assignment",
            packet_b_id,
            "--session",
            IDLE_SESSION,
            "--reason",
            "test: attempt a stale correction",
            "--json",
        ]
    )
    assert hold_b.exit_code == 0, hold_b.stderr

    supersede_a = invoke(
        [
            *base_arguments(configured_repo),
            "assignment-supersede",
            "--assignment",
            packet_b_id,
            "--session",
            IDLE_SESSION,
            "--instruction",
            prompt_a,
            "--reason",
            "stale attempt",
            "--native-input",
            event_a_id,
            "--json",
        ]
    )
    assert supersede_a.exit_code == 1
    refused_payload = json.loads(supersede_a.stdout)
    assert refused_payload["refused"] == "PROVENANCE_STALE"

    database = Database.open(state_dir / "state.db")
    try:
        # Zero writes from the refused attempt: B is still the only
        # live epoch, unsuperseded.
        live_rows = database.execute(
            "SELECT assignment_id, state FROM lead_assignments "
            "WHERE issue_id = ? AND session_id = ? AND state != 'superseded'",
            (ISSUE_1, IDLE_SESSION),
        ).fetchall()
        assert [str(row["assignment_id"]) for row in live_rows] == [packet_b_id]
    finally:
        database.close()

    # 'superseded' for A is refused too: no live human-provenance
    # successor was ever recorded FROM native input A.
    reconcile_a_superseded = invoke(
        [
            *base_arguments(configured_repo),
            "hermes-command",
            "--json",
            json.dumps(
                {
                    "intent": "reconcile_input",
                    "operation_id": op_a_id,
                    "session_id": IDLE_SESSION,
                    "disposition": "superseded",
                    "reference": packet_b_id,
                }
            ),
        ]
    )
    assert reconcile_a_superseded.exit_code == 0, reconcile_a_superseded.stderr
    assert json.loads(reconcile_a_superseded.stdout)["code"] == "rejected"

    # 'stale' for A succeeds: a newer human input (B) has since
    # replaced it.
    reconcile_a_stale = invoke(
        [
            *base_arguments(configured_repo),
            "hermes-command",
            "--json",
            json.dumps(
                {
                    "intent": "reconcile_input",
                    "operation_id": op_a_id,
                    "session_id": IDLE_SESSION,
                    "disposition": "stale",
                }
            ),
        ]
    )
    assert reconcile_a_stale.exit_code == 0, reconcile_a_stale.stderr
    stale_payload = json.loads(reconcile_a_stale.stdout)
    assert stale_payload["code"] == "accepted"
    assert stale_payload["state"]["superseded_by_event_id"] == event_b_id

    # After a restart, the live human epoch is still B's successor and
    # nothing is left unreconciled.
    database = Database.open(state_dir / "state.db")
    try:
        assert unreconciled_inputs(database._connection, IDLE_SESSION) == ()
        live_epoch = database.execute(
            "SELECT assignment_id, instruction_provenance, instruction_body "
            "FROM lead_assignments WHERE issue_id = ? AND session_id = ? "
            "AND state != 'superseded' ORDER BY created_at DESC LIMIT 1",
            (ISSUE_1, IDLE_SESSION),
        ).fetchone()
        assert live_epoch is not None
        assert str(live_epoch["assignment_id"]) == packet_b_id
        assert str(live_epoch["instruction_provenance"]) == "human"
        assert str(live_epoch["instruction_body"]) == prompt_b
    finally:
        database.close()


def test_old_native_prompt_cannot_overwrite_newer_approved_decision(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sol correction dac20966, end to end: an approved operator decision
    is the controlling human origin exactly like a later native prompt
    would be -- the two streams are compared on one shared axis, not
    each against only itself.

    A running (acknowledged, through the real intake path) assignment
    is corrected by a native prompt A through ``cmux-hook``; an
    approved decision B is then applied LATER (through the real
    ``OperatorDecisions`` API) via ``assignment-supersede --operator-
    decision`` on the ACKNOWLEDGED packet -- the running path, no
    prior hold. ``reconcile_input superseded`` for A is refused (no
    live successor was ever recorded from A's own event);
    ``reconcile_input stale`` for A succeeds, journaling B's own
    decision id as ``superseded_by_event_id`` -- and, in the same
    move, lifts A's own unreconciled-input fence, which is what makes
    B's successor deliverable at all: admission
    (``LeadIntakePoll.next_offer``) is checked right there, and B's
    own ``ASSIGNMENT_READY`` successor is what it delivers. ONLY THEN
    does this test place a durable replay hold on B and attempt to
    reinstate the now-obsolete A (``assignment-supersede --native-
    input``) against B's successor -- refused ``PROVENANCE_STALE`` by
    the CLI (exit 1, zero writes; the hold is deliberately never
    released afterward, since the correction it guards against
    fails). After a restart the live directive is still B's successor
    and ``work_context`` reports B's body.
    """

    _repo_root, state_dir = configured_repo
    ISSUE_1 = "INFRA-9"  # fixed by ``_seed_idle_dispatch``

    _seed_idle_dispatch(state_dir)
    linear = _IdleLinear()
    _patch_idle_linear(monkeypatch, linear)
    first = _poll_at_idle_boundary(configured_repo, monkeypatch)
    assert first.exit_code == 0
    reason = json.loads(first.stdout)["reason"]
    assert "HERMES_ASSIGNMENT_READY" in reason
    packet_a_id, offer_token_a = _extract_offer(reason)

    # The running goal this test corrects is a genuinely ACKNOWLEDGED
    # epoch (correction 393f72d5 C05-B's running path).
    database = Database.open(state_dir / "state.db")
    try:
        ack_poll = LeadIntakePoll(database=database)
        assert ack_poll.acknowledge(
            session_id=IDLE_SESSION,
            packet_id=packet_a_id,
            offer_token=offer_token_a,
        )
    finally:
        database.close()

    record_dir = state_dir / "cmux-records"
    cmux_bin = state_dir / "fake-cmux"
    _write_fake_cmux_bin(cmux_bin, record_dir)
    monkeypatch.setenv("CMUX_CLAUDE_HOOKS_DISABLED", "1")

    prompt_a = "use exponential backoff, not a naive retry"
    payload = json.dumps(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": IDLE_SESSION,
            "prompt": prompt_a,
        }
    ).encode("utf-8")
    monkeypatch.setattr(cli_module.sys, "stdin", _FakeHookStdin(payload))
    hook_result = invoke(
        [
            *base_arguments(configured_repo),
            "cmux-hook",
            "--timeout",
            "5",
            "--cmux-bin",
            str(cmux_bin),
            "--",
            "claude",
            "prompt-submit",
        ]
    )
    assert hook_result.exit_code == 0, hook_result.stderr

    database = Database.open(state_dir / "state.db")
    try:
        event_a_row = database.execute(
            "SELECT event_id, occurred_at FROM events WHERE event_type = "
            "'lead_prompt.submitted' AND aggregate_id = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (IDLE_SESSION,),
        ).fetchone()
        assert event_a_row is not None
        event_a_id = str(event_a_row["event_id"])
        occurred_at_a = datetime.fromisoformat(str(event_a_row["occurred_at"]))

        op_a_row = database.execute(
            "SELECT operation_id FROM control_operations WHERE kind = "
            "'lead_input.received' AND session_id = ? AND state = 'published'",
            (IDLE_SESSION,),
        ).fetchone()
        assert op_a_row is not None
        op_a_id = str(op_a_row["operation_id"])
    finally:
        database.close()

    # Decision B: approved LATER than A -- through the real
    # ``OperatorDecisions`` API, driven to a time strictly after A's
    # own recorded ``occurred_at`` (read back, then offset forward) so
    # ordering is deterministic rather than wall-clock luck.
    prompt_b = "actually just disable retries entirely"
    database = Database.open(state_dir / "state.db")
    try:
        decisions = OperatorDecisions(
            database, now=lambda: occurred_at_a + timedelta(minutes=5)
        )
        decisions.record_pending(
            decision_id="decision-b",
            issue_id=ISSUE_1,
            project_key="demo",
            cell_id="cell-demo",
            session_id=IDLE_SESSION,
            choice="disable retries",
        )
        decisions.resolve(
            "decision-b",
            status="approved",
            answer=prompt_b,
            source_message="operator approved disabling retries",
        )
    finally:
        database.close()

    # B corrects the running (acknowledged) assignment through the CLI
    # ``--operator-decision`` route -- no prior hold, the running path.
    supersede_b = invoke(
        [
            *base_arguments(configured_repo),
            "assignment-supersede",
            "--assignment",
            packet_a_id,
            "--session",
            IDLE_SESSION,
            "--instruction",
            prompt_b,
            "--reason",
            "operator correction: disable retries",
            "--operator-decision",
            "decision-b",
            "--json",
        ]
    )
    assert supersede_b.exit_code == 0, supersede_b.stderr
    packet_b_id = json.loads(supersede_b.stdout)["successor_assignment_id"]
    assert packet_b_id is not None

    # 'superseded' for A is refused: no live human-provenance successor
    # was ever recorded FROM native input A (only B, via the decision,
    # ever corrected the running assignment).
    reconcile_a_superseded = invoke(
        [
            *base_arguments(configured_repo),
            "hermes-command",
            "--json",
            json.dumps(
                {
                    "intent": "reconcile_input",
                    "operation_id": op_a_id,
                    "session_id": IDLE_SESSION,
                    "disposition": "superseded",
                    "reference": packet_b_id,
                }
            ),
        ]
    )
    assert reconcile_a_superseded.exit_code == 0, reconcile_a_superseded.stderr
    assert json.loads(reconcile_a_superseded.stdout)["code"] == "rejected"

    # 'stale' for A succeeds: a newer human origin (the approved
    # decision B) has since replaced it -- journaled by B's own
    # decision id, not an event id. This also acknowledges A's own
    # control op, lifting the seat's unreconciled-input fence.
    reconcile_a_stale = invoke(
        [
            *base_arguments(configured_repo),
            "hermes-command",
            "--json",
            json.dumps(
                {
                    "intent": "reconcile_input",
                    "operation_id": op_a_id,
                    "session_id": IDLE_SESSION,
                    "disposition": "stale",
                }
            ),
        ]
    )
    assert reconcile_a_stale.exit_code == 0, reconcile_a_stale.stderr
    stale_payload = json.loads(reconcile_a_stale.stdout)
    assert stale_payload["code"] == "accepted"
    assert stale_payload["state"]["superseded_by_event_id"] == "decision-b"

    # Admission delivers B's own ``ASSIGNMENT_READY`` successor --
    # only now, once A's fence is lifted: while any native input for
    # this seat is unreconciled, ``admit_continuation`` holds every
    # ``ASSIGNMENT_READY`` packet, including a fresh corrected
    # successor (correction 393f72d5 C05-A) -- so this could not have
    # delivered any earlier. This is checked BEFORE the replay hold
    # below, which this test deliberately never releases, since the
    # correction attempt it guards against fails.
    database = Database.open(state_dir / "state.db")
    try:
        offer = LeadIntakePoll(database=database).next_offer(IDLE_SESSION)
        assert offer is not None
        assert offer.kind == ASSIGNMENT_READY
        assert offer.packet_id == packet_b_id
    finally:
        database.close()

    # A durable replay hold on the now-live epoch B, the ordinary
    # published-packet route -- proving the cross-stream freshness
    # check is enforced independent of hold vs. running-path branch.
    hold_b = invoke(
        [
            *base_arguments(configured_repo),
            "assignment-hold",
            "--assignment",
            packet_b_id,
            "--session",
            IDLE_SESSION,
            "--reason",
            "test: attempt a stale correction",
            "--json",
        ]
    )
    assert hold_b.exit_code == 0, hold_b.stderr

    supersede_a = invoke(
        [
            *base_arguments(configured_repo),
            "assignment-supersede",
            "--assignment",
            packet_b_id,
            "--session",
            IDLE_SESSION,
            "--instruction",
            prompt_a,
            "--reason",
            "stale attempt",
            "--native-input",
            event_a_id,
            "--json",
        ]
    )
    assert supersede_a.exit_code == 1
    refused_payload = json.loads(supersede_a.stdout)
    assert refused_payload["refused"] == "PROVENANCE_STALE"

    database = Database.open(state_dir / "state.db")
    try:
        # Zero writes from the refused attempt: B is still the only
        # live epoch, unsuperseded.
        live_rows = database.execute(
            "SELECT assignment_id, state FROM lead_assignments "
            "WHERE issue_id = ? AND session_id = ? AND state != 'superseded'",
            (ISSUE_1, IDLE_SESSION),
        ).fetchall()
        assert [str(row["assignment_id"]) for row in live_rows] == [packet_b_id]
    finally:
        database.close()

    # After a restart, the live directive is still B's successor,
    # ``work_context`` reports B's body, and admission delivers B's
    # own ``ASSIGNMENT_READY`` successor.
    database = Database.open(state_dir / "state.db")
    try:
        assert unreconciled_inputs(database._connection, IDLE_SESSION) == ()
        live_epoch = database.execute(
            "SELECT assignment_id, instruction_provenance, instruction_body "
            "FROM lead_assignments WHERE issue_id = ? AND session_id = ? "
            "AND state != 'superseded' ORDER BY created_at DESC LIMIT 1",
            (ISSUE_1, IDLE_SESSION),
        ).fetchone()
        assert live_epoch is not None
        assert str(live_epoch["assignment_id"]) == packet_b_id
        assert str(live_epoch["instruction_provenance"]) == "human"
        assert str(live_epoch["instruction_body"]) == prompt_b

        context_payload = work_context(database, IDLE_SESSION, cell_id="cell-demo")
        assert context_payload is not None
        live_assignments = [
            entry
            for entry in context_payload["assignments"]
            if entry["state"] != "superseded"
        ]
        assert len(live_assignments) == 1
        assert live_assignments[0]["assignment_id"] == packet_b_id
        assert live_assignments[0]["instruction"] == prompt_b
    finally:
        database.close()


def test_idle_dispatch_settles_own_session_input_at_its_stop_and_composes_nothing_then(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Correction 393f72d5 C05-A, restated for INFRA-597 (operator
    ruling on critique F1): a native human input the seat's OWN session
    received is settled (``seen_by_turn``) at its own turn's Stop, and
    that SAME Stop composes and launches nothing -- no idle dispatch,
    no released-packet sweep, no slot refill, not even for a fresh
    candidate. The next Stop composes normally."""

    _repo_root, state_dir = configured_repo

    _seed_idle_dispatch(state_dir)
    linear = _IdleLinear()
    _patch_idle_linear(monkeypatch, linear)

    database = Database.open(state_dir / "state.db")
    try:
        receipt = record_prompt_submitted(
            database,
            session_id=IDLE_SESSION,
            prompt="stop; hold everything",
            events=EventStore(database),
        )
        assert receipt.kind == "human"
        assert receipt.operation_id is not None
        assert unreconciled_inputs(database._connection, IDLE_SESSION) == (
            str(receipt.operation_id),
        )
    finally:
        database.close()

    calls = _spy_stop_composers(monkeypatch)
    result = _poll_at_idle_boundary(configured_repo, monkeypatch)
    assert result.exit_code == 0

    database = Database.open(state_dir / "state.db")
    try:
        assert unreconciled_inputs(database._connection, IDLE_SESSION) == ()
        dispositions = [
            json.loads(str(row["payload_json"]))["disposition"]
            for row in database.execute(
                "SELECT payload_json FROM events WHERE event_type = "
                "'lead_input.reconciled' AND aggregate_id = ?",
                (str(receipt.operation_id),),
            ).fetchall()
        ]
    finally:
        database.close()
    assert dispositions == ["seen_by_turn"]
    assert set(calls.values()) == {0}
    assert _idle_dispatch_counts(state_dir) == (0, 0, "queued")
    assert "HERMES_ASSIGNMENT_READY" not in result.stdout

    second = _poll_at_idle_boundary(configured_repo, monkeypatch)
    assert second.exit_code == 0
    assert "HERMES_ASSIGNMENT_READY" in json.loads(second.stdout)["reason"]
    assert set(calls.values()) == {1}
    _started_after, assigned_after, issue_state_after = _idle_dispatch_counts(state_dir)
    assert assigned_after == 1
    assert issue_state_after == "queued"  # not yet ACKed


def test_idle_dispatch_composes_nothing_while_carried_native_input_is_unreconciled(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Correction 393f72d5 C05-A: ``cli._dispatch_idle_lead`` composes
    NOTHING for a seat carrying an unreconciled native human input --
    not even a fresh candidate it has never seen before -- until the
    lead reconciles it. Reuses the idle-dispatch scaffolding
    ``test_september_13_stale_goal_sequence_cannot_resume_superseded_work``
    already drives (``_seed_idle_dispatch`` / ``_poll_at_idle_boundary``
    from ``tests.test_cli``). INFRA-597: the input is one a rotation
    carried to the seat before any turn ran it."""

    _repo_root, state_dir = configured_repo

    _seed_idle_dispatch(state_dir)
    linear = _IdleLinear()
    _patch_idle_linear(monkeypatch, linear)

    # INFRA-597: an input the seat's own turn ran is settled at that
    # turn's Stop, so the fence is proven with the input that stays
    # unreconciled -- one typed to the predecessor seat and carried to
    # IDLE_SESSION by the rotation before any turn ran it.
    predecessor = "88888888-8888-4888-8888-888888888888"
    database = Database.open(state_dir / "state.db")
    try:
        events = EventStore(database)
        with database.transaction() as connection:
            connection.execute(
                "UPDATE project_cells SET session_id = ? WHERE cell_id = 'cell-demo'",
                (predecessor,),
            )
        receipt = record_prompt_submitted(
            database,
            session_id=predecessor,
            prompt="stop; hold everything",
            events=events,
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE project_cells SET session_id = ? WHERE cell_id = 'cell-demo'",
                (IDLE_SESSION,),
            )
            ControlOperations(database, events=events).readdress_to_session_in(
                connection, cell_id="cell-demo", session_id=IDLE_SESSION
            )
        assert receipt.kind == "human"
        assert receipt.operation_id is not None
        assert unreconciled_inputs(database._connection, IDLE_SESSION) == (
            str(receipt.operation_id),
        )
    finally:
        database.close()

    result = _poll_at_idle_boundary(configured_repo, monkeypatch)
    assert result.exit_code == 0

    started, assigned, issue_state = _idle_dispatch_counts(state_dir)
    # No candidate was ever composed: zero ``issue.started`` events,
    # zero ``lead_assignments`` rows, and the admitted issue is
    # untouched -- still 'queued'.
    assert started == 0
    assert assigned == 0
    assert issue_state == "queued"

    # The ONLY thing offerable -- through this SAME poll call, which
    # already claimed it -- is the informational ``lead_input.received``
    # receipt itself.
    reason = json.loads(result.stdout)["reason"]
    assert "HERMES_CONTROL_READY" in reason
    offered_packet_id, _offer_token = _extract_offer(reason)
    assert offered_packet_id == str(receipt.operation_id)

    # Reconciling lifts the fence: the NEXT idle-dispatch pass now
    # composes normally.
    reconcile_request = json.dumps(
        {
            "intent": "reconcile_input",
            "operation_id": str(receipt.operation_id),
            "session_id": IDLE_SESSION,
            "disposition": "no_change",
        }
    )
    reconcile_result = invoke(
        [
            *base_arguments(configured_repo),
            "hermes-command",
            "--json",
            reconcile_request,
        ]
    )
    assert reconcile_result.exit_code == 0, reconcile_result.stderr
    assert json.loads(reconcile_result.stdout)["code"] == "accepted"

    database = Database.open(state_dir / "state.db")
    try:
        assert unreconciled_inputs(database._connection, IDLE_SESSION) == ()
    finally:
        database.close()

    second = _poll_at_idle_boundary(configured_repo, monkeypatch)
    assert second.exit_code == 0
    second_reason = json.loads(second.stdout)["reason"]
    assert "HERMES_ASSIGNMENT_READY" in second_reason
    _started_after, assigned_after, issue_state_after = _idle_dispatch_counts(state_dir)
    assert assigned_after == 1
    assert issue_state_after == "queued"  # not yet ACKed


# ---------------------------------------------------------------------
# 2. A correction racing a queued wake.
# ---------------------------------------------------------------------


def test_correction_racing_a_queued_wake_loses_to_the_claim_transaction_or_supersedes_it(  # noqa: E501
    tmp_path: Path,
) -> None:
    """A ``work_ready`` wake already leased as an offer keeps its
    lease against a correction that lands mid-flight -- the SECOND
    poll must not re-offer it while the lease is unexpired -- but once
    the lease's TTL has passed, admission re-runs and supersedes the
    now-stale wake instead of ever re-offering it."""

    ISSUE = "INFRA-9201"
    database = _open(tmp_path / "state.db")
    try:
        seed_work_ready(database, issue_id=ISSUE)
        seed_channel_registration(
            database, session_id=str(WAKES_SESSION_ID), cell_id="cell-demo"
        )
        # Real 32-hex wake ids: ``next_offer``'s envelope pattern
        # refuses ``build_wakes``'s default short ids outright.
        wakes = build_wakes(
            database, ids=iter(f"{index:032x}" for index in range(1, 100))
        )
        wake = wakes.commit_work_ready(PROJECT, freshness_minutes=5)
        assert wake is not None

        clock = {"now": WAKE_NOW}
        poll = LeadIntakePoll(
            database=database, now=lambda: clock["now"], offer_ttl_seconds=60.0
        )

        # (i) poll -> offered.
        first = poll.next_offer(str(WAKES_SESSION_ID))
        assert first is not None
        assert first.kind == "HERMES_WORK_READY"
        assert first.packet_id == wake.wake_id

        # (ii) a pending correction lands; the revision moves.
        correction_id = "2222" * 8
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_corrections("
                "correction_id, project_key, issue_id, source, repository, "
                "branch, pr_number, reviewed_sha, packets_json, state, "
                "created_at) VALUES (?, ?, ?, 'operator', 'owner/demo', "
                "'feature/x', 3, 'deadbeef', '[]', 'pending', ?)",
                (correction_id, PROJECT, ISSUE, clock["now"].isoformat()),
            )

        # (iii) a second poll for the same still-offered packet does
        # not re-offer it -- the unexpired lease has exactly one owner
        # already; the correction is offered instead.
        second = poll.next_offer(str(WAKES_SESSION_ID))
        assert second is not None
        assert not (
            second.kind == "HERMES_WORK_READY" and second.packet_id == wake.wake_id
        )
        assert second.kind == "HERMES_CORRECTION_READY"
        assert second.packet_id == correction_id
        # Settle the correction so it can never again win the single
        # offer ahead of the wake once its own lease also outlives the
        # TTL below -- isolating the wake's own admission outcome.
        assert poll.acknowledge(
            session_id=str(WAKES_SESSION_ID),
            packet_id=correction_id,
            offer_token=second.offer_token,
        )

        # Once the offer's TTL has expired, admission re-runs on the
        # SAME claim transaction and supersedes the now-stale wake
        # instead of ever re-offering it.
        clock["now"] = WAKE_NOW + timedelta(seconds=61)
        third = poll.next_offer(str(WAKES_SESSION_ID))
        assert not (
            third is not None
            and third.kind == "HERMES_WORK_READY"
            and third.packet_id == wake.wake_id
        )
        wake_row = database.execute(
            "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
            (wake.wake_id,),
        ).fetchone()
        assert str(wake_row["state"]) == "superseded"
        stale_count = database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ? AND aggregate_id = ?",
            (STALE_SUPERSEDED_EVENT, wake.wake_id),
        )
        assert int(stale_count) == 1
    finally:
        database.close()


# ---------------------------------------------------------------------
# 3. A pause survives restart.
# ---------------------------------------------------------------------


def test_pause_survives_restart_and_blocks_every_automatic_continuation_until_resume(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A durable ``project_pauses`` row survives a full process restart
    (close then reopen the SAME database file) and blocks every
    automatic continuation path -- ``commit_work_ready``, the fallback
    poll's offer, ``continue_work``, and the Stop-hook idle dispatch --
    while a pending correction is still delivered. Resuming makes
    every held packet offerable again and lets ``commit_work_ready``
    mint a fresh wake."""

    repo_root, state_dir = configured_repo
    db_path = state_dir / "state.db"

    CELL_9301 = "cell-9301"
    SESSION_9301 = "93010000-9301-4930-8930-000000009301"
    ISSUE_9301 = "INFRA-9301"
    PROJECT_9301 = "demo2"

    # A second configured project for the commit_work_ready / idle-
    # dispatch half of this scenario -- kept off the "demo" project's
    # own single development-lane cell entirely, so its idleness and
    # lane-occupancy math is never confounded by the "held packets"
    # fixture's own unconsumed assignment.
    (repo_root / "config" / "projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {repo_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n"
        f"  {PROJECT_9301}:\n"
        "    linear_team: ENG2\n"
        f"    repo_path: {repo_root}\n"
        "    integration_branch: main\n"
        f"    github_repo: owner/{PROJECT_9301}\n",
        encoding="utf-8",
    )

    database = _open(db_path)

    try:
        # The "held packets" scenario: an unstamped work_ready wake, a
        # published assignment, and an unstamped children.completed
        # receipt -- the exact fixture the existing
        # ``test_paused_project_holds_work_ready_assignment_children_not_correction``
        # already proves is offerable while unpaused.
        seed_active_cell(database)
        seed_work_ready_wake(database)
        seed_assignment(database)
        seed_control_operation(database)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_corrections("
                "correction_id, project_key, issue_id, source, repository, "
                "branch, pr_number, reviewed_sha, packets_json, state, "
                "created_at) VALUES (?, 'demo', 'ENG-9', 'codex_review', "
                "'owner/demo', 'feature/x', 7, 'abc', '[]', 'pending', ?)",
                (HELD_CORRECTION_ID, HELD_NOW.isoformat()),
            )
            # A distinct development seat with a genuinely dispatchable
            # queued issue, for the commit_work_ready / idle-dispatch
            # halves of this scenario.
            connection.execute(
                "INSERT INTO project_cells("
                "cell_id, project_key, state, profile_alias, session_id, "
                "lane_role, created_at, updated_at) VALUES "
                "(?, ?, 'active', 'max-b', ?, 'development', ?, ?)",
                (
                    CELL_9301,
                    PROJECT_9301,
                    SESSION_9301,
                    HELD_NOW.isoformat(),
                    HELD_NOW.isoformat(),
                ),
            )
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, instruction_id, "
                "dependency_ready, overlap_risk, admitted_at, updated_at) "
                "VALUES (?, ?, 1, 'queued', 'chat-9301', 1, 0, ?, ?)",
                (ISSUE_9301, PROJECT_9301, HELD_NOW.isoformat(), HELD_NOW.isoformat()),
            )
            connection.execute(
                "INSERT INTO resource_samples("
                "sample_id, sampled_at, pressure, available_memory_bytes, "
                "total_memory_bytes, swap_used_bytes, load_one, "
                "logical_cpus, disk_json, managed_rss_bytes) VALUES "
                "('sample-9301', ?, 'green', 1, 2, 0, 0.1, 8, '{}', 0)",
                (HELD_NOW.isoformat(),),
            )
            connection.execute(
                "INSERT INTO events(event_id, event_type, aggregate_type, "
                "aggregate_id, occurred_at, actor, payload_json) VALUES "
                "('evt-stop-9301', 'lead_turn.stopped', 'lead_session', ?, "
                "?, 'lead', '{}')",
                (SESSION_9301, HELD_NOW.isoformat()),
            )

        # The pause itself arrives through the native operator boundary
        # -- ``hermes-command`` -- never a direct ``ProjectPauses`` call.
        database.close()
        for project_key in ("demo", PROJECT_9301):
            pause_request = json.dumps(
                {
                    "intent": "pause",
                    "project_key": project_key,
                    "reason": "operator hold pending review",
                }
            )
            pause_result = invoke(
                [
                    *base_arguments((repo_root, state_dir)),
                    "hermes-command",
                    "--json",
                    pause_request,
                ]
            )
            assert pause_result.exit_code == 0, pause_result.stderr
            assert json.loads(pause_result.stdout)["code"] == "accepted"

        # Restart: reopen from the SAME path.
        database = _open(db_path)

        wakes = LeadTerminalWakes(
            database=database, events=EventStore(database), now=lambda: HELD_NOW
        )
        assert wakes.commit_work_ready(PROJECT_9301, freshness_minutes=5) is None

        poll = LeadIntakePoll(database=database, now=lambda: HELD_NOW)
        offer = poll.next_offer(HELD_SESSION)
        assert offer is not None
        assert offer.kind == "HERMES_CORRECTION_READY"
        assert offer.packet_id == HELD_CORRECTION_ID
        assert poll.acknowledge(
            session_id=HELD_SESSION,
            packet_id=HELD_CORRECTION_ID,
            offer_token=offer.offer_token,
        )
        assert poll.next_offer(HELD_SESSION) is None

        wake_row = database.execute(
            "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
            (HELD_WAKE_ID,),
        ).fetchone()
        assert str(wake_row["state"]) == "pending"
        assignment_row = database.execute(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (HELD_ASSIGNMENT_ID,),
        ).fetchone()
        assert str(assignment_row["state"]) == "published"
        op_row = database.execute(
            "SELECT state FROM control_operations WHERE operation_id = ?",
            (HELD_OPERATION_ID,),
        ).fetchone()
        assert str(op_row["state"]) == "published"
        for packet_id in (HELD_WAKE_ID, HELD_ASSIGNMENT_ID, HELD_OPERATION_ID):
            delivery = database.execute(
                "SELECT 1 FROM lead_intake_deliveries WHERE packet_id = ?",
                (packet_id,),
            ).fetchone()
            assert delivery is None
        held_events = database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ?",
            (HELD_PAUSED_EVENT,),
        )
        assert int(held_events) >= 3

        # continue_work refuses outright, naming the pause.
        runtime = _runtime_like(state_dir)
        handler = _continue_work_handler(runtime, state_dir)
        with pytest.raises(ValueError, match="is paused"):
            handler(_continue_work_command(issue_id=ISSUE_9301))

        # The Stop-hook idle boundary composes no new dispatch for the
        # otherwise-runnable queued issue while paused.
        before_assignments = database.scalar(
            "SELECT COUNT(*) FROM lead_assignments WHERE issue_id = ?",
            (ISSUE_9301,),
        )
        monkeypatch.setattr(
            sys,
            "stdin",
            StringIO(
                json.dumps({"session_id": SESSION_9301, "hook_event_name": "Stop"})
            ),
        )
        stop_result: CliResult = invoke(
            [*base_arguments((repo_root, state_dir)), "intake-poll"]
        )
        assert stop_result.exit_code == 0
        assert stop_result.stdout.strip() == ""
        after_assignments = database.scalar(
            "SELECT COUNT(*) FROM lead_assignments WHERE issue_id = ?",
            (ISSUE_9301,),
        )
        assert after_assignments == before_assignments
        issue_state = database.scalar(
            "SELECT state FROM admitted_issues WHERE issue_id = ?", (ISSUE_9301,)
        )
        assert str(issue_state) == "queued"

        # Resume, restart again, and every held packet is offerable;
        # commit_work_ready mints a fresh wake.
        resumer = ProjectPauses(database, events=EventStore(database))
        resumer.resume("demo", actor="operator:jesse")
        resumer.resume(PROJECT_9301, actor="operator:jesse")
        database.close()
        database = _open(db_path)

        poll_after = LeadIntakePoll(database=database, now=lambda: HELD_NOW)
        offered_kinds: set[str] = set()
        while (resumed_offer := poll_after.next_offer(HELD_SESSION)) is not None:
            offered_kinds.add(resumed_offer.kind)
            assert poll_after.acknowledge(
                session_id=HELD_SESSION,
                packet_id=resumed_offer.packet_id,
                offer_token=resumed_offer.offer_token,
            )
        assert offered_kinds == {
            "HERMES_WORK_READY",
            "HERMES_ASSIGNMENT_READY",
            "HERMES_CONTROL_READY",
        }

        wakes_after = LeadTerminalWakes(
            database=database, events=EventStore(database), now=lambda: HELD_NOW
        )
        minted = wakes_after.commit_work_ready(PROJECT_9301, freshness_minutes=5)
        assert minted is not None
        assert minted.kind == "work_ready"
    finally:
        database.close()


# ---------------------------------------------------------------------
# 4. Cancellation stops future work, never undoes completed effects.
# ---------------------------------------------------------------------


def test_cancellation_stops_future_work_without_undoing_completed_effects(
    tmp_path: Path,
) -> None:
    """Cancelling the admitted issue (direct UPDATE -- there is no
    cancel command) makes a stamped ``work_ready`` wake for it
    unresumable, and the orientation projection reports both the
    completed and the in-flight child exactly as they durably are,
    never as undone."""

    CELL_4 = "cell-9401"
    SESSION_4 = "94010000-9401-4940-8940-000000009401"
    ISSUE_4 = "INFRA-9401"
    CHILD_DONE = "child-9401-done"
    CHILD_LIVE = "child-9401-live"
    WAKE_4 = "9401" * 8
    NOW_4 = datetime(2026, 9, 13, 11, 0, tzinfo=UTC)
    ORIGINAL_SHA = "c" * 40

    # A SECOND seat (its own cell/session) also carrying a live
    # assignment to the SAME issue -- independent of ``CHILD_LIVE``
    # above (which deliberately never completes) -- so a genuine
    # ``children.refill``/``children.completed`` pair can be produced
    # through the real ``LeadChildTracker`` both BEFORE and AFTER the
    # cancellation, and delivered (or refused) through actual
    # ``LeadIntakePoll``/``ChannelHub`` admission.
    CELL_4B = "cell-9402"
    SESSION_4B = "94020000-9402-4940-8940-000000009402"
    CHILD_REFILL = "child-9401-refill"
    CHILD_COMPLETE = "child-9401-complete"
    MIXED_ISSUE_4 = "INFRA-9403"

    database = _open(tmp_path / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells("
                "cell_id, project_key, state, profile_alias, session_id, "
                "created_at, updated_at) VALUES (?, ?, 'active', 'max-d', "
                "?, ?, ?)",
                (CELL_4, PROJECT, SESSION_4, NOW_4.isoformat(), NOW_4.isoformat()),
            )
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, instruction_id, "
                "dependency_ready, overlap_risk, admitted_at, updated_at) "
                "VALUES (?, ?, 1, 'in_development', 'chat-9401', 1, 0, ?, ?)",
                (ISSUE_4, PROJECT, NOW_4.isoformat(), NOW_4.isoformat()),
            )
            connection.execute(
                "INSERT INTO lead_children("
                "session_id, child_id, state, started_at, completed_at) "
                "VALUES (?, ?, 'completed', ?, ?), (?, ?, 'started', ?, NULL)",
                (
                    SESSION_4,
                    CHILD_DONE,
                    NOW_4.isoformat(),
                    NOW_4.isoformat(),
                    SESSION_4,
                    CHILD_LIVE,
                    NOW_4.isoformat(),
                ),
            )
            connection.execute(
                "INSERT INTO worktree_leases("
                "lease_id, project_key, issue_id, repo_path, path, branch, "
                "remote, state, writer_role, cleanup_owner, "
                "submitted_candidate_sha, acquired_at, updated_at) VALUES "
                "('lease-9401', ?, ?, '/repo', '/repo/wt-9401', "
                "'issue/INFRA-9401', 'origin', 'active', 'fable', NULL, "
                "?, ?, ?)",
                (PROJECT, ISSUE_4, ORIGINAL_SHA, NOW_4.isoformat(), NOW_4.isoformat()),
            )
            connection.execute(
                "INSERT INTO project_cells("
                "cell_id, project_key, state, profile_alias, session_id, "
                "lane_role, created_at, updated_at) VALUES (?, ?, 'active', "
                "'max-d', ?, 'harness', ?, ?)",
                (CELL_4B, PROJECT, SESSION_4B, NOW_4.isoformat(), NOW_4.isoformat()),
            )
            connection.execute(
                "INSERT INTO lead_assignments("
                "assignment_id, schema_version, project_key, issue_id, "
                "cell_id, session_id, profile_alias, instruction_id, "
                "queue_transition, state, created_at, updated_at, "
                "acknowledged_at) VALUES ('asn-9401-b', 1, ?, ?, ?, ?, "
                "'max-d', 'chat-9401', 'queued->in_development', "
                "'acknowledged', ?, ?, ?)",
                (
                    PROJECT,
                    ISSUE_4,
                    CELL_4B,
                    SESSION_4B,
                    NOW_4.isoformat(),
                    NOW_4.isoformat(),
                    NOW_4.isoformat(),
                ),
            )
        seed_channel_registration(
            database, session_id=SESSION_4B, cell_id=CELL_4B, registration_id="reg-9402"
        )

        revision_before = work_ready_revision(
            database, project_key=PROJECT, session_id=SESSION_4, issue_ids=(ISSUE_4,)
        )
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_terminal_wakes("
                "wake_id, schema_version, project_key, issue_id, cell_id, "
                "session_id, profile_alias, turn_key, kind, reason, state, "
                "created_at, intent_revision) VALUES (?, 1, ?, ?, ?, ?, "
                "'max-d', ?, 'completed', 'turn completed', 'pending', ?, ?)",
                (
                    WAKE_4,
                    PROJECT,
                    ISSUE_4,
                    CELL_4,
                    SESSION_4,
                    f"work-ready:{ISSUE_4}#{revision_before[:16]}",
                    NOW_4.isoformat(),
                    revision_before,
                ),
            )
        seed_channel_registration(
            database, session_id=SESSION_4, cell_id=CELL_4, registration_id="reg-9401"
        )

        # The second seat's own waiting continuation: two fresh
        # children, created while ISSUE_4 is STILL continuable.
        events_4b = EventStore(database)
        control_4b = ControlOperations(database, events=events_4b, now=lambda: NOW_4)
        tracker_4b = LeadChildTracker(
            database, control=control_4b, events=events_4b, now=lambda: NOW_4
        )
        assert tracker_4b.child_started(SESSION_4B, CHILD_REFILL) is True
        assert tracker_4b.child_started(SESSION_4B, CHILD_COMPLETE) is True
        assert tracker_4b.record_turn_stop(SESSION_4B) is not None

        # A ``children.refill`` receipt created BEFORE cancellation
        # (one child settles; the other is still outstanding).
        refill_op = tracker_4b.child_completed(SESSION_4B, CHILD_REFILL)
        assert refill_op is not None
        assert refill_op.kind == "children.refill"

        # There is no cancel command: a direct UPDATE is the durable
        # shape a real cancellation leaves behind.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET state = 'cancelled', updated_at = ? "
                "WHERE issue_id = ?",
                (NOW_4.isoformat(), ISSUE_4),
            )

        # A ``children.completed`` receipt created AFTER cancellation
        # (the last outstanding child settles).
        completion_op = tracker_4b.child_completed(SESSION_4B, CHILD_COMPLETE)
        assert completion_op is not None
        assert completion_op.kind == "children.completed"

        # Neither receipt can deliver through the real fallback poll:
        # the seat's only assignment (ISSUE_4) is now cancelled, so the
        # completion is superseded. INFRA-437: the refill is never
        # offered at all -- it stays durable until the seat's own Stop
        # hook settles it silently (``settle_maintenance_for_session``).
        poll_4b = LeadIntakePoll(database=database, now=lambda: NOW_4)
        assert poll_4b.next_offer(SESSION_4B) is None
        assert (
            database.scalar(
                "SELECT state FROM control_operations WHERE operation_id = ?",
                (completion_op.operation_id,),
            )
            == "superseded"
        )
        assert (
            database.scalar(
                "SELECT state FROM control_operations WHERE operation_id = ?",
                (refill_op.operation_id,),
            )
            == "published"
        )
        # No re-mint at all: exactly the two receipts this scenario
        # created still exist for this seat -- never a third, refreshed
        # one.
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM control_operations WHERE session_id = ?",
                    (SESSION_4B,),
                )
            )
            == 2
        )

        # A database reopen (restart), then a REPEATED admission
        # attempt: still nothing deliverable, still no re-mint.
        database.close()
        database = _open(tmp_path / "state.db")
        poll_4b_after_reopen = LeadIntakePoll(database=database, now=lambda: NOW_4)
        assert poll_4b_after_reopen.next_offer(SESSION_4B) is None
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM control_operations WHERE session_id = ?",
                    (SESSION_4B,),
                )
            )
            == 2
        )

        # Child identities and completion evidence are retained
        # unconditionally: both ``lead_children`` rows for the second
        # seat are exactly 'completed', and ``stale_continuations``
        # lists them under this seat's own refused continuation.
        children_4b = database.execute(
            "SELECT child_id, state FROM lead_children WHERE session_id = ? "
            "ORDER BY child_id",
            (SESSION_4B,),
        ).fetchall()
        assert {str(r["child_id"]): str(r["state"]) for r in children_4b} == {
            CHILD_REFILL: "completed",
            CHILD_COMPLETE: "completed",
        }
        stale_4b = stale_continuations(
            database, project_key=PROJECT, cell_id=CELL_4B, session_id=SESSION_4B
        )
        assert stale_4b
        stale_children = set()
        for entry in stale_4b:
            stale_children |= set(entry["effects"]["children_completed"])
        assert {CHILD_REFILL, CHILD_COMPLETE} <= stale_children

        poll = LeadIntakePoll(database=database, now=lambda: NOW_4)
        offer = poll.next_offer(SESSION_4)
        assert offer is None

        wake_row = database.execute(
            "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?", (WAKE_4,)
        ).fetchone()
        assert str(wake_row["state"]) == "superseded"
        stale_row = database.execute(
            "SELECT payload_json FROM events WHERE event_type = ? AND aggregate_id = ?",
            (STALE_SUPERSEDED_EVENT, WAKE_4),
        ).fetchone()
        assert stale_row is not None
        payload = json.loads(str(stale_row["payload_json"]))
        assert ISSUE_4 in payload["reason"]

        entries = stale_continuations(
            database, project_key=PROJECT, cell_id=CELL_4, session_id=SESSION_4
        )
        assert len(entries) == 1
        entry = entries[0]
        assert entry["issues"][0]["issue_id"] == ISSUE_4
        assert entry["effects"]["children_completed"] == [CHILD_DONE]
        assert entry["effects"]["children_in_flight"] == [CHILD_LIVE]
        assert entry["effects"]["undone"] == []

        # Nothing about the durable effects themselves was mutated.
        child_rows = database.execute(
            "SELECT child_id, state FROM lead_children WHERE session_id = ? "
            "ORDER BY child_id",
            (SESSION_4,),
        ).fetchall()
        assert {str(row["child_id"]): str(row["state"]) for row in child_rows} == {
            CHILD_DONE: "completed",
            CHILD_LIVE: "started",
        }
        lease_sha = database.scalar(
            "SELECT submitted_candidate_sha FROM worktree_leases "
            "WHERE lease_id = 'lease-9401'"
        )
        assert lease_sha == ORIGINAL_SHA
    finally:
        database.close()

    # Through the real ``ChannelHub``, on the second seat (run last: a
    # live hub's own startup closes every OTHER session's channel
    # registration it does not itself own, which would otherwise
    # perturb the first seat's own delivery checks above): neither a
    # fresh ``publish`` nor a reconnect ``_replay`` of a cancelled-
    # only-seat receipt sends a single byte, while a mixed seat (adding
    # a continuable sibling assignment) still delivers a NEW receipt.
    asyncio.run(
        _drive_children_admission_through_hub(
            tmp_path / "state.db",
            cell_id=CELL_4B,
            session_id=SESSION_4B,
            project_key=PROJECT,
            mixed_issue_id=MIXED_ISSUE_4,
        )
    )


# ---------------------------------------------------------------------
# 5. Agent reports never move the revision.
# ---------------------------------------------------------------------


def test_agent_reports_never_move_the_revision_and_are_labelled(
    tmp_path: Path,
) -> None:
    """A handoff document and a terminal-outcome receipt are reports
    FROM the agent, never a user instruction: both are labelled
    ``"agent_report"`` in orientation, and inserting or later editing
    either one never moves the seat's or the assignment's intent
    revision."""

    SESSION_5 = "11111111-1111-4111-8111-111111111111"
    CELL_5 = "cell-9501"
    ISSUE_5 = "INFRA-9501"
    NOW_5 = "2026-09-13T12:00:00+00:00"

    database = _open(tmp_path / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells("
                "cell_id, project_key, state, profile_alias, session_id, "
                "created_at, updated_at) VALUES (?, ?, 'active', 'max-a', "
                "?, ?, ?)",
                (CELL_5, PROJECT, SESSION_5, NOW_5, NOW_5),
            )
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, instruction_id, "
                "dependency_ready, overlap_risk, admitted_at, updated_at) "
                "VALUES (?, ?, 2, 'in_development', 'instr-9501', 1, 0, "
                "?, ?)",
                (ISSUE_5, PROJECT, NOW_5, NOW_5),
            )
            connection.execute(
                "INSERT INTO lead_assignments("
                "assignment_id, schema_version, project_key, issue_id, "
                "cell_id, session_id, profile_alias, instruction_id, "
                "queue_transition, state, created_at, updated_at, "
                "acknowledged_at) VALUES ('asn-9501', 1, ?, ?, ?, ?, "
                "'max-a', 'instr-9501', 'queued->in_development', "
                "'acknowledged', ?, ?, ?)",
                (PROJECT, ISSUE_5, CELL_5, SESSION_5, NOW_5, NOW_5, NOW_5),
            )

        before = work_context(database, SESSION_5)
        assert before is not None
        assert before["handoff"] is None
        assert before["terminal_outcomes"] == []
        before_assignment_revision = before["assignments"][0]["intent"]["revision"]
        before_seat_revision = before["intent"]["seat_revision"]
        before_direct_revision = seat_intent(
            database, project_key=PROJECT, cell_id=CELL_5, session_id=SESSION_5
        ).revision
        assert before_direct_revision == before_seat_revision

        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO handoffs("
                "handoff_id, cell_id, state, document_json, markdown, "
                "replacement_session_id, restated_next_action, created_at, "
                "updated_at) VALUES ('handoff-9501', ?, 'acknowledged', "
                "'{}', '# handoff', ?, 'keep going on INFRA-9501', ?, ?)",
                (CELL_5, SESSION_5, NOW_5, NOW_5),
            )
        operations = ControlOperations(database, events=EventStore(database))
        settled = operations.record(
            kind="review.settled",
            project_key=PROJECT,
            cell_id=CELL_5,
            session_id=SESSION_5,
            result={
                "issue_id": ISSUE_5,
                "review_id": "review:demo:evt-9501",
                "outcome": "merged",
            },
            dedup_key="review.settled:review:demo:evt-9501",
        )
        assert settled is not None

        after = work_context(database, SESSION_5)
        assert after is not None
        assert after["handoff"] is not None
        assert after["handoff"]["provenance"] == "agent_report"
        assert after["terminal_outcomes"]
        assert all(
            outcome["provenance"] == "agent_report"
            for outcome in after["terminal_outcomes"]
        )
        assert (
            after["assignments"][0]["intent"]["revision"] == before_assignment_revision
        )
        assert after["intent"]["seat_revision"] == before_seat_revision

        # Editing either report afterwards still moves nothing.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE handoffs SET markdown = '# handoff v2', updated_at = ? "
                "WHERE handoff_id = 'handoff-9501'",
                (NOW_5,),
            )
            connection.execute(
                "UPDATE control_operations SET result_json = ? WHERE operation_id = ?",
                (
                    json.dumps(
                        {
                            "issue_id": ISSUE_5,
                            "review_id": "review:demo:evt-9501",
                            "outcome": "merged",
                            "note": "edited after the fact",
                        }
                    ),
                    settled.operation_id,
                ),
            )
        edited = work_context(database, SESSION_5)
        assert edited is not None
        assert (
            edited["assignments"][0]["intent"]["revision"] == before_assignment_revision
        )
        assert edited["intent"]["seat_revision"] == before_seat_revision
        after_direct_revision = seat_intent(
            database, project_key=PROJECT, cell_id=CELL_5, session_id=SESSION_5
        ).revision
        assert after_direct_revision == before_direct_revision
    finally:
        database.close()


# ---------------------------------------------------------------------
# 6. The ordinary path: native Stop hook, unperturbed.
# ---------------------------------------------------------------------


def test_ordinary_continuation_still_flows_through_the_native_stop_hook_path(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The positive path is unchanged: a bound seat with a queued,
    dependency-ready issue and a fresh resource sample gets an
    automatic, ``"generated"``-provenance assignment composed at its
    Stop boundary, offered through the fallback poll, and a repeated
    Stop before any acknowledgement composes nothing new."""

    _repo_root, state_dir = configured_repo
    _seed_idle_dispatch(state_dir)
    linear = _IdleLinear()
    _patch_idle_linear(monkeypatch, linear)

    first = _poll_at_idle_boundary(configured_repo, monkeypatch)
    assert first.exit_code == 0
    reason = json.loads(first.stdout)["reason"]
    assert "HERMES_ASSIGNMENT_READY" in reason
    packet_id, _token = _extract_offer(reason)
    assert _idle_dispatch_counts(state_dir) == (0, 1, "queued")

    details = _idle_dispatch_target_details(state_dir)
    assert details["instruction_body"] is not None
    assert details["instruction_body"].startswith("Automatic dispatch of ")

    database = Database.open(state_dir / "state.db")
    try:
        provenance = database.scalar(
            "SELECT instruction_provenance FROM lead_assignments "
            "WHERE issue_id = 'INFRA-9' ORDER BY rowid DESC LIMIT 1"
        )
        assert str(provenance) == "generated"
    finally:
        database.close()

    # A Hermes wake envelope typed into the pane -- the exact offer
    # this test just retrieved -- is a ``UserPromptSubmit`` through the
    # real ``cmux-hook`` boundary too, but it is a SIGNAL (generated),
    # never human input: it moves no revision, and the offer it names
    # is still deliverable afterward exactly as before.
    from tests.test_lead_intake import SESSION as _IDLE_SESSION_FOR_SIGNAL

    database = Database.open(state_dir / "state.db")
    try:
        seat_revision_before_signal = seat_intent(
            database,
            project_key=PROJECT,
            cell_id="cell-demo",
            session_id=_IDLE_SESSION_FOR_SIGNAL,
        ).revision
    finally:
        database.close()

    record_dir = state_dir / "cmux-records"
    cmux_bin = state_dir / "fake-cmux"
    _write_fake_cmux_bin(cmux_bin, record_dir)
    monkeypatch.setenv("CMUX_CLAUDE_HOOKS_DISABLED", "1")
    signal_payload = json.dumps(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": _IDLE_SESSION_FOR_SIGNAL,
            "prompt": f"HERMES_ASSIGNMENT_READY {packet_id}",
        }
    ).encode("utf-8")
    monkeypatch.setattr(cli_module.sys, "stdin", _FakeHookStdin(signal_payload))
    signal_result = invoke(
        [
            *base_arguments(configured_repo),
            "cmux-hook",
            "--timeout",
            "5",
            "--cmux-bin",
            str(cmux_bin),
            "--",
            "claude",
            "prompt-submit",
        ]
    )
    assert signal_result.exit_code == 0, signal_result.stderr

    database = Database.open(state_dir / "state.db")
    try:
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM events WHERE event_type = "
                    "'lead_prompt.signal' AND aggregate_id = ?",
                    (_IDLE_SESSION_FOR_SIGNAL,),
                )
            )
            == 1
        )
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM events WHERE event_type = "
                    "'lead_prompt.submitted' AND aggregate_id = ?",
                    (_IDLE_SESSION_FOR_SIGNAL,),
                )
            )
            == 0
        )
        seat_revision_after_signal = seat_intent(
            database,
            project_key=PROJECT,
            cell_id="cell-demo",
            session_id=_IDLE_SESSION_FOR_SIGNAL,
        ).revision
        assert seat_revision_after_signal == seat_revision_before_signal

        # Delivery is unaffected by the signal: the exact offer this
        # test retrieved from the first Stop is still live and
        # unsuperseded -- the signal never touched it.
        assert (
            database.scalar(
                "SELECT state FROM lead_assignments WHERE assignment_id = ?",
                (packet_id,),
            )
            == "published"
        )
        delivery_state = database.scalar(
            "SELECT state FROM lead_intake_deliveries WHERE packet_id = ? "
            "AND offer_token = ?",
            (packet_id, _token),
        )
        assert delivery_state == "offered"
    finally:
        database.close()

    # A repeated Stop before any acknowledgement composes nothing new:
    # ``compose_issue_target`` retries onto its own live epoch (no
    # second assignment), and the first offer's own lease is still
    # unexpired, so the fallback stays silent rather than re-leasing
    # the packet this test already retrieved above.
    second = _poll_at_idle_boundary(configured_repo, monkeypatch)
    assert second.exit_code == 0
    assert second.stdout.strip() == ""
    assert _idle_dispatch_counts(state_dir) == (0, 1, "queued")
    assert linear.targets == []
    assert packet_id  # the packet this test retrieved from the first Stop


# ---------------------------------------------------------------------
# 7. Text shape never yields human; distinct provenance survives reopen.
# ---------------------------------------------------------------------


def test_agent_issued_target_issue_and_copied_report_text_never_become_human(
    tmp_path: Path,
) -> None:
    """Sol correction 07bc9554 C04: text shape and non-emptiness never
    yield ``"human"`` provenance. An agent-reachable path
    (``target-issue``, a harness follow-up -- ``issue_targeting.
    _targeting_provenance``) can assert only ``"generated"`` or an
    explicit ``"unknown"``; claiming ``"human"`` is refused outright, at
    that exact boundary. A legacy row whose body merely LOOKS operator-
    authored (a copied report, an explicit ``target-issue``-composed
    instruction) reads ``"unknown"`` on read, never ``"human"``. The
    one authenticated human correction (``assignment-supersede
    --operator-decision``, an approved real ``operator_decisions``
    row) and the deterministic generated dispatch keep DISTINCT
    provenance after a database reopen and in ``work_context``.
    """

    from hermes_orchestrator.intent_revision import GENERATED, HUMAN, UNKNOWN
    from hermes_orchestrator.issue_targeting import _targeting_provenance

    # An agent-reachable targeting path can never claim human
    # provenance outright -- refused at the boundary itself.
    with pytest.raises(ValueError, match="never records human"):
        _targeting_provenance("do the thing an operator would ask for", HUMAN)
    # It CAN assert "generated" or an explicit "unknown", verbatim.
    assert _targeting_provenance("Automatic dispatch of X", GENERATED) == GENERATED
    assert _targeting_provenance("Fix the bug.", UNKNOWN) == UNKNOWN
    # Falling back to body classification (no caller-asserted value):
    # even text that LOOKS operator-authored -- a copied report, an
    # explicit ``target-issue`` invocation's own instruction text -- is
    # "unknown", never "human".
    assert (
        _targeting_provenance(
            "target-issue INFRA-9601 --instruction 'ship the hotfix now'", None
        )
        == UNKNOWN
    )
    assert (
        _targeting_provenance(
            "Handoff report: implementation complete, all tests green", None
        )
        == UNKNOWN
    )

    CELL_6 = "cell-9601"
    SESSION_6 = "11111111-1111-4111-8111-111111111111"
    ISSUE_GENERATED = "INFRA-9601"
    ISSUE_HUMAN = "INFRA-9602"
    NOW_6 = datetime(2026, 9, 13, 13, 0, tzinfo=UTC)
    LATER_6 = datetime(2026, 9, 13, 13, 5, tzinfo=UTC)

    database = _open(tmp_path / "state.db")
    try:
        events = EventStore(database)
        assignments = LeadAssignments(database, events=events, now=lambda: NOW_6)

        _seed_cell(database, cell_id=CELL_6, project_key=PROJECT, session_id=SESSION_6)
        _seed_binding(
            database, cell_id=CELL_6, session_id=SESSION_6, package_hash=PACKAGE_HASH
        )
        with database.transaction() as connection:
            for issue_id, instruction_id in (
                (ISSUE_GENERATED, "chat-9601"),
                (ISSUE_HUMAN, "chat-9602"),
            ):
                connection.execute(
                    "INSERT INTO admitted_issues("
                    "issue_id, project_key, priority, state, instruction_id, "
                    "dependency_ready, overlap_risk, admitted_at, updated_at) "
                    "VALUES (?, ?, 2, 'in_development', ?, 1, 0, ?, ?)",
                    (
                        issue_id,
                        PROJECT,
                        instruction_id,
                        NOW_6.isoformat(),
                        NOW_6.isoformat(),
                    ),
                )
        claim_g = "claim-9601"
        lease_g = "lease-9601"
        claim_h = "claim-9602"
        lease_h = "lease-9602"
        _seed_work_claim(
            database,
            claim_id=claim_g,
            cell_id=CELL_6,
            issue_id=ISSUE_GENERATED,
            project_key=PROJECT,
        )
        _seed_worktree_lease(
            database, lease_id=lease_g, issue_id=ISSUE_GENERATED, project_key=PROJECT
        )
        _seed_work_claim(
            database,
            claim_id=claim_h,
            cell_id=CELL_6,
            issue_id=ISSUE_HUMAN,
            project_key=PROJECT,
        )
        # ``_seed_worktree_lease`` hardcodes a single ``path``, so a
        # second lease for a different issue in this same test is
        # written directly instead of colliding on it.
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO worktree_leases("
                "lease_id, project_key, issue_id, repo_path, path, branch, "
                "remote, state, writer_role, cleanup_owner, acquired_at, "
                "updated_at) VALUES (?, ?, ?, '/repo', '/repo/wt-9602', "
                "'feature/y', 'origin', 'active', 'fable', NULL, ?, ?)",
                (lease_h, PROJECT, ISSUE_HUMAN, NOW_6.isoformat(), NOW_6.isoformat()),
            )

        # The generated epoch: exactly the deterministic body a real
        # idle dispatch composes, published with the SAME provenance
        # ``_targeting_provenance`` asserts for it.
        with database.transaction() as connection:
            packet_g = assignments.publish_in(
                connection,
                project_key=PROJECT,
                issue_id=ISSUE_GENERATED,
                cell_id=CELL_6,
                session_id=SESSION_6,
                profile_alias="max-c",
                instruction_id="chat-9601",
                queue_transition="queued->in_development",
                package_hash=PACKAGE_HASH,
                instruction_body="Automatic dispatch of INFRA-9601",
                worktree_lease_id=lease_g,
                seat_generation=1,
                work_claim_id=claim_g,
                instruction_provenance=_targeting_provenance(
                    "Automatic dispatch of INFRA-9601", GENERATED
                ),
            )
        assert packet_g is not None

        # An initial CLI-typed correction with no verified origin:
        # published "unknown" -- never guessed "human" from its text,
        # even though the text itself looks like an operator wrote it.
        with database.transaction() as connection:
            packet_h0 = assignments.publish_in(
                connection,
                project_key=PROJECT,
                issue_id=ISSUE_HUMAN,
                cell_id=CELL_6,
                session_id=SESSION_6,
                profile_alias="max-c",
                instruction_id="chat-9602",
                queue_transition="queued->in_development",
                package_hash=PACKAGE_HASH,
                instruction_body="Use exponential backoff, never a naive retry",
                worktree_lease_id=lease_h,
                seat_generation=1,
                work_claim_id=claim_h,
                instruction_provenance="unknown",
            )
        assert packet_h0 is not None
        intent_h0 = issue_intent(
            database, project_key=PROJECT, issue_id=ISSUE_HUMAN, session_id=SESSION_6
        )
        assert intent_h0 is not None and intent_h0.provenance == "unknown"

        # The authenticated human correction: hold, an approved
        # operator decision through the real API, then supersede.
        holds = AssignmentReplayHolds(database, events=events, now=lambda: LATER_6)
        holds.hold(
            assignment_id=packet_h0.assignment_id,
            session_id=SESSION_6,
            reason="operator correction: retries must back off",
        )
        decisions = OperatorDecisions(database, now=lambda: LATER_6)
        decisions.record_pending(
            decision_id="decision-9602",
            issue_id=ISSUE_HUMAN,
            project_key=PROJECT,
            cell_id=CELL_6,
            session_id=SESSION_6,
            choice="use exponential backoff, never a naive retry",
        )
        # Sol correction 86cf9b6c (packet C04): naming the right project,
        # cell and issue is never enough by itself -- the approved
        # decision's own ANSWER (or CHOICE, or a matching
        # ``receipt_sha256``) must equal the exact corrected instruction
        # text being published, content-BOUND, not just identity
        # membership.
        corrected_instruction = (
            "Instruction B: use exponential backoff, never a naive retry"
        )
        decisions.resolve(
            "decision-9602",
            status="approved",
            answer=corrected_instruction,
            source_message="operator approved the correction",
        )

        # An approved decision naming the SAME project/cell/issue/session
        # but whose approved text is unrelated to the correction never
        # authorizes it -- refused outright, zero writes, never guessed
        # "human" from the operator's replacement text.
        decisions.record_pending(
            decision_id="decision-9602-unrelated",
            issue_id=ISSUE_HUMAN,
            project_key=PROJECT,
            cell_id=CELL_6,
            session_id=SESSION_6,
            choice="use Python for this issue",
        )
        decisions.resolve(
            "decision-9602-unrelated",
            status="approved",
            answer="yes, use Python for this issue",
            source_message="operator approved an unrelated choice",
        )
        with pytest.raises(SupersedeRefused, match="PROVENANCE_UNVERIFIED"):
            supersede_with_corrected_instruction(
                database,
                events=events,
                assignments=assignments,
                assignment_id=packet_h0.assignment_id,
                session_id=SESSION_6,
                instruction=corrected_instruction,
                reason="operator correction: retries must back off",
                now=lambda: LATER_6,
                operator_decision_id="decision-9602-unrelated",
            )
        # Zero writes: the packet is still held under its ORIGINAL id,
        # never superseded by the refused attempt above.
        still_held = database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (packet_h0.assignment_id,),
        )
        assert str(still_held) == "published"

        outcome = supersede_with_corrected_instruction(
            database,
            events=events,
            assignments=assignments,
            assignment_id=packet_h0.assignment_id,
            session_id=SESSION_6,
            instruction=corrected_instruction,
            reason="operator correction: retries must back off",
            now=lambda: LATER_6,
            operator_decision_id="decision-9602",
        )
        assert outcome.kind == "superseded"
        packet_h_id = outcome.successor_assignment_id
        assert packet_h_id is not None
    finally:
        database.close()

    # A database reopen (restart): the two epochs' provenance is
    # exactly as durable and DISTINCT as it was before.
    database = _open(tmp_path / "state.db")
    try:
        intent_g = issue_intent(
            database,
            project_key=PROJECT,
            issue_id=ISSUE_GENERATED,
            session_id=SESSION_6,
        )
        intent_h = issue_intent(
            database, project_key=PROJECT, issue_id=ISSUE_HUMAN, session_id=SESSION_6
        )
        assert intent_g is not None and intent_g.provenance == "generated"
        assert intent_h is not None and intent_h.provenance == "human"
        assert intent_g.provenance != intent_h.provenance

        work = work_context(database, SESSION_6, cell_id=CELL_6)
        assert work is not None
        by_issue = {a["issue_id"]: a for a in work["assignments"]}
        assert by_issue[ISSUE_GENERATED]["provenance"] == "generated"
        assert by_issue[ISSUE_HUMAN]["provenance"] == "human"
        assert (
            by_issue[ISSUE_GENERATED]["provenance"]
            != by_issue[ISSUE_HUMAN]["provenance"]
        )
        assert by_issue[ISSUE_HUMAN]["assignment_id"] == packet_h_id
    finally:
        database.close()
