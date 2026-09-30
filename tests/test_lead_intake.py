from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.channel_hub import (
    CHANNEL_EVENT_FALLBACK_SECONDS,
    ChannelRegistrationStatus,
    channel_registration_status,
)
from hermes_orchestrator.cmux import CmuxSurfaceRef, CmuxUnavailable
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.intent_revision import (
    STALE_SUPERSEDED_EVENT,
    unreconciled_inputs,
    work_ready_revision,
)
from hermes_orchestrator.issue_targeting import (
    TargetActivationRefused,
    compose_issue_target,
)
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.lead_intake import (
    CHANNEL_IN_FLIGHT_REASON,
    CHANNEL_NOT_REGISTERED_REASON,
    INTAKE_ENVELOPE_PATTERN,
    PACKET_READY,
    WORK_READY,
    IntakeNoOffer,
    IntakeOffer,
    IntakeRefused,
    LeadIntakePoll,
    LeadIntakeRouter,
    LeadIntakeTransport,
)
from hermes_orchestrator.native_intent import record_prompt_submitted
from hermes_orchestrator.terminal_ownership import settle_issue_ownership_in
from hermes_orchestrator.work_claims import WorkClaims
from hermes_orchestrator.worktrees import WorktreeLeases

NOW = datetime(2026, 8, 28, 12, tzinfo=UTC)
SESSION = "99999999-9999-4999-8999-999999999999"
OTHER_SESSION = "88888888-8888-4888-8888-888888888888"
LEAD = CmuxSurfaceRef(
    workspace_uuid="33333333-3333-4333-8333-333333333333",
    surface_uuid="33333333-3333-4333-8333-444444444444",
)
WAKE_ID = "a" * 32
CORRECTION_ID = "b" * 32
ASSIGNMENT_ID = "c" * 32
OPERATION_ID = "d" * 32


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def bindings(database: Database) -> CmuxSurfaceBindings:
    return CmuxSurfaceBindings(database=database, events=EventStore(database))


class RecordingPort:
    """Records the bounded signal plus the supplemental metadata."""

    def __init__(self) -> None:
        self.signals: list[tuple[CmuxSurfaceRef, str]] = []
        self.statuses: list[tuple[str, str, str]] = []
        self.notifications: list[tuple[str, str, str]] = []
        self.alive = True
        self.probe_error: Exception | None = None
        self.signal_error: Exception | None = None
        # INFRA-370 correction 034ca33a P4: the fake pane a claim replay
        # reads back for the envelope's own stable marker. Only a call
        # that actually reaches ``self.signals`` (cmux "accepting" it)
        # ever appends to it -- mirroring that the screen, not the call
        # being made, is the only authoritative acceptance evidence.
        self.screen = ""
        self.screen_reads = 0
        self.read_screen_error: Exception | None = None
        # The FIRST ``deliver_intake_envelope`` call raises strictly
        # before cmux accepts anything (nothing appended to
        # ``signals``/``screen``); every later call behaves normally.
        self.crash_before_accept = False

    async def surface_alive(self, ref: CmuxSurfaceRef) -> bool:
        if self.probe_error is not None:
            raise self.probe_error
        return self.alive

    async def read_screen(self, ref: CmuxSurfaceRef, *, lines: int = 60) -> str:
        self.screen_reads += 1
        if self.read_screen_error is not None:
            raise self.read_screen_error
        return self.screen

    async def deliver_intake_envelope(
        self, ref: CmuxSurfaceRef, envelope: str
    ) -> None:
        from hermes_orchestrator.cmux import INTAKE_SIGNAL_PATTERN

        if self.signal_error is not None:
            raise self.signal_error
        # The adapter-side grammar is the last line of defence; the
        # transport must never hand it anything else.
        assert INTAKE_SIGNAL_PATTERN.fullmatch(envelope)
        if self.crash_before_accept:
            self.crash_before_accept = False
            raise RuntimeError("crashed before cmux accepted the envelope")
        self.signals.append((ref, envelope))
        self.screen += envelope

    async def set_status(
        self, workspace_uuid: str, key: str, value: str
    ) -> None:
        self.statuses.append((workspace_uuid, key, value))

    async def notify(
        self, workspace_uuid: str, title: str, body: str
    ) -> None:
        self.notifications.append((workspace_uuid, title, body))


def seed_packets(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_terminal_wakes("
            "wake_id, schema_version, project_key, issue_id, cell_id, "
            "session_id, profile_alias, turn_key, kind, reason, state, "
            "created_at) VALUES (?, 1, 'demo', 'ENG-9', 'cell-demo', ?, "
            "'max-a', 'turn-1', 'completed', 'turn completed', "
            # INFRA-238: 'pending', matching test_channel_hub.py's own
            # seed_packets -- the wake must still be a genuinely
            # offerable candidate (next_offer now filters on this exact
            # state, Part 1a), not pre-consumed by construction.
            "'pending', ?)",
            (WAKE_ID, SESSION, NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO lead_corrections("
            "correction_id, project_key, issue_id, source, repository, "
            "branch, pr_number, reviewed_sha, packets_json, state, "
            "created_at) VALUES (?, 'demo', 'ENG-9', 'codex_review', "
            "'owner/demo', 'feature/x', 7, 'abc', '[]', 'pending', ?)",
            (CORRECTION_ID, NOW.isoformat()),
        )


def seed_active_cell(database: Database, *, register_channel: bool = True) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES "
            "('cell-demo', 'demo', 'active', 'max-a', ?, ?, ?)",
            (SESSION, NOW.isoformat(), NOW.isoformat()),
        )
    # INFRA-278 (Slice B): active-channel health is now a hard
    # precondition for the poll's own claim -- every existing test in
    # this module that exercises ``LeadIntakePoll.next_offer`` wants
    # the ordinary "channel is healthy" case, so this seeds one active
    # registration by default. The new precondition tests below pass
    # ``register_channel=False`` and seed their own
    # ``channel_registrations`` row (or none at all) explicitly.
    if register_channel:
        seed_channel_registration(database)


def seed_channel_registration(
    database: Database,
    *,
    session_id: str = SESSION,
    cell_id: str = "cell-demo",
    state: str = "active",
    close_reason: str | None = None,
    generation: int = 1,
    registration_id: str = "reg-demo",
    connected_at: str | None = None,
) -> None:
    """One durable ``channel_registrations`` row, active by default.

    A non-``active`` ``state`` (``superseded`` / ``closed``) is stamped
    with ``closed_at`` and the given ``close_reason``, mirroring how
    ``ChannelHub`` itself always closes a row in the same transaction
    it stamps the reason -- never one without the other.
    """

    stamp = connected_at or NOW.isoformat()
    closed_at = None if state == "active" else NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, "
            "profile_alias, generation, state, connected_at, closed_at, "
            "close_reason) VALUES (?, 'demo', ?, ?, 'max-a', ?, ?, ?, ?, ?)",
            (
                registration_id,
                cell_id,
                session_id,
                generation,
                state,
                stamp,
                closed_at,
                close_reason,
            ),
        )


def seat(bindings: CmuxSurfaceBindings, *, classic: bool = True) -> object:
    binding = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        ref=LEAD,
    )
    if classic:
        bindings.record_classic(binding.binding_id, SESSION)
    return binding


def _always_active_channel_status(
    _connection: object, *, cell_id: str, session_id: str
) -> ChannelRegistrationStatus:
    """A permissive fake reader for every ``LeadIntakeTransport`` test
    in this module that predates packet 5's active-channel claim gate
    and is not itself about that gate -- the announcement mechanics
    (dedup, races, notify failures, refusals) these tests exercise are
    orthogonal to channel-registration health. Packet 5's own
    ``TestChannelGatedClaims`` below constructs ``LeadIntakeTransport``
    directly, without this override, to exercise the REAL production
    default (``channel_hub.channel_registration_status``)."""

    return ChannelRegistrationStatus(
        active=True,
        registration_id="reg-fake",
        generation=1,
        peer_pid=None,
        registered_at=NOW.isoformat(),
        closed_at=None,
        close_reason=None,
        reason="CHANNEL_ACTIVE",
    )


def transport(
    database: Database,
    bindings: CmuxSurfaceBindings,
    port: RecordingPort,
    **kwargs: object,
) -> LeadIntakeTransport:
    kwargs.setdefault("channel_status", _always_active_channel_status)
    return LeadIntakeTransport(
        database=database, bindings=bindings, port=port, **kwargs
    )


def delivery_rows(database: Database) -> list[tuple[str, str, int]]:
    rows = database.execute(
        "SELECT kind, state, attempts FROM lead_intake_deliveries "
        "ORDER BY rowid"
    ).fetchall()
    return [
        (str(r["kind"]), str(r["state"]), int(r["attempts"])) for r in rows
    ]


DELIVER_KWARGS = dict(
    kind=WORK_READY,
    packet_id=WAKE_ID,
    cell_id="cell-demo",
    session_id=SESSION,
)


@pytest.mark.asyncio
async def test_delivery_signals_the_surface_with_supplemental_metadata(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_packets(database)
    seat(bindings)
    port = RecordingPort()

    outcome = await transport(database, bindings, port).deliver(
        **DELIVER_KWARGS
    )

    assert outcome.status == "announced"
    envelope = f"HERMES_WORK_READY {WAKE_ID}"
    # The automatic path announces with metadata only and never types.
    assert port.signals == []
    assert port.statuses == [(LEAD.workspace_uuid, "intake", envelope)]
    assert port.notifications == [
        (LEAD.workspace_uuid, "Harness intake pending", envelope)
    ]
    assert delivery_rows(database) == [(WORK_READY, "announced", 1)]


@pytest.mark.asyncio
async def test_router_performs_zero_interactive_sends(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    # Sol's staged-draft proofs, by construction: whatever the target
    # prompt buffer holds — a focused draft, an unfocused draft, or
    # nothing — a router tick performs zero interactive sends, so any
    # draft is preserved byte-for-byte. Only metadata announcements
    # happen, one per packet.
    seed_packets(database)
    seed_active_cell(database)
    seat(bindings)
    port = RecordingPort()
    router = LeadIntakeRouter(
        database=database, transport=transport(database, bindings, port)
    )

    announced = await router.tick()

    assert sorted(announced) == sorted([CORRECTION_ID, WAKE_ID])
    assert port.signals == []
    assert len(port.statuses) == 2
    assert len(port.notifications) == 2


@pytest.mark.asyncio
async def test_failed_metadata_announcement_stays_uncertain(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_packets(database)
    seat(bindings)

    class FailingNotify(RecordingPort):
        async def notify(self, workspace_uuid, title, body):  # type: ignore[no-untyped-def]
            raise CmuxUnavailable("cmux command timed out")

    outcome = await transport(
        database, bindings, FailingNotify()
    ).deliver(**DELIVER_KWARGS)

    assert outcome.status == "attempt_failed"
    assert delivery_rows(database) == [(WORK_READY, "attempted", 1)]


@pytest.mark.asyncio
async def test_post_stop_race_wakes_through_polling_not_injection(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    # The live acceptance race: the lead's final scan is empty, the
    # lead goes idle, and only then does a correction commit. The
    # automatic wake is announcement plus the lead's own poll — never
    # prompt injection — and restart never duplicates effective intake.
    seed_active_cell(database)
    seat(bindings)
    port = RecordingPort()
    router = LeadIntakeRouter(
        database=database, transport=transport(database, bindings, port)
    )
    assert await router.tick() == ()

    seed_packets(database)
    announced = await router.tick()
    assert sorted(announced) == sorted([CORRECTION_ID, WAKE_ID])
    assert port.signals == []

    # The lead drains through the offer/ack poll at its next boundary.
    poll = LeadIntakePoll(database=database)
    drained = []
    while (offer := poll.next_offer(SESSION)) is not None:
        assert poll.acknowledge(
            session_id=SESSION,
            packet_id=offer.packet_id,
            offer_token=offer.offer_token,
        )
        drained.append(offer.packet_id)
    assert sorted(drained) == sorted([CORRECTION_ID, WAKE_ID])

    # Restart: a fresh router derives everything from durable state,
    # re-announces nothing, and still types nothing.
    restarted = LeadIntakeRouter(
        database=database, transport=transport(database, bindings, port)
    )
    assert await restarted.tick() == ()
    assert port.signals == []


def seed_assignment(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at) VALUES (?, 1, 'demo', 'ENG-9', "
            "'cell-demo', ?, 'max-b', 'chat-ENG-9', "
            "'queued->in_development', 'published', ?, ?, NULL)",
            (ASSIGNMENT_ID, SESSION, NOW.isoformat(), NOW.isoformat()),
        )


def test_the_poll_offers_a_published_assignment_and_ack_settles_it(
    database: Database,
) -> None:
    """INFRA-195: the fallback drain offers the assignment envelope,
    and the lead's exact acknowledgement settles both the delivery row
    and the assignment ledger in one transaction."""

    seed_active_cell(database)
    seed_assignment(database)
    poll = LeadIntakePoll(database=database)

    offer = poll.next_offer(SESSION)

    assert offer is not None
    assert offer.kind == "HERMES_ASSIGNMENT_READY"
    assert offer.envelope == f"HERMES_ASSIGNMENT_READY {ASSIGNMENT_ID}"
    assert poll.acknowledge(
        session_id=SESSION,
        packet_id=offer.packet_id,
        offer_token=offer.offer_token,
    )
    state = database.scalar(
        "SELECT state FROM lead_assignments WHERE assignment_id = ?",
        (ASSIGNMENT_ID,),
    )
    assert str(state) == "acknowledged"
    # Settled means gone: nothing further is offered.
    assert poll.next_offer(SESSION) is None


def test_next_offer_never_offers_a_held_assignment(database: Database) -> None:
    """INFRA-297 packet 3: a packet under an unreleased replay hold is
    treated exactly like one that is not pending -- never offered --
    while an unrelated candidate still offers and drains normally."""

    from hermes_orchestrator.assignment_supersede import AssignmentReplayHolds

    seed_active_cell(database)
    seed_assignment(database)
    unheld_id = "d" * 32
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at) VALUES (?, 1, 'demo', 'ENG-10', "
            "'cell-demo', ?, 'max-b', 'chat-ENG-10', "
            "'queued->in_development', 'published', ?, ?, NULL)",
            (unheld_id, SESSION, NOW.isoformat(), NOW.isoformat()),
        )
    holds = AssignmentReplayHolds(database, events=EventStore(database))
    holds.hold(assignment_id=ASSIGNMENT_ID, session_id=SESSION, reason="stale")
    poll = LeadIntakePoll(database=database)

    offer = poll.next_offer(SESSION)

    assert offer is not None
    assert offer.packet_id == unheld_id
    assert poll.acknowledge(
        session_id=SESSION,
        packet_id=offer.packet_id,
        offer_token=offer.offer_token,
    )
    # The unrelated candidate is drained; the held one never surfaces,
    # even once it is the only assignment left.
    assert poll.next_offer(SESSION) is None


def test_next_offer_never_offers_a_terminal_source_even_with_stray_rows(
    database: Database,
) -> None:
    """Correction 86cf9b6c C02: a packet whose SOURCE (the durable
    ``lead_terminal_wakes`` row, here) is already terminal is never a
    candidate at all -- ``next_offer``'s own candidate SQL filters on
    the source's own live state, so it drops out regardless of a
    stray, stale ``lead_intake_deliveries`` or ``channel_events`` row
    left over for it."""

    seed_active_cell(database)
    seed_packets(database)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_terminal_wakes SET state = 'superseded' "
            "WHERE wake_id = ?",
            (WAKE_ID,),
        )
        connection.execute(
            "INSERT INTO lead_intake_deliveries("
            "delivery_id, kind, packet_id, cell_id, session_id, "
            "surface_uuid, state, attempts, claimed_at, updated_at) "
            "VALUES ('stray-delivery', 'HERMES_WORK_READY', ?, "
            "'cell-demo', ?, '', 'offered', 1, ?, ?)",
            (WAKE_ID, SESSION, NOW.isoformat(), NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO channel_events("
            "event_id, kind, packet_id, cell_id, session_id, state, "
            "attempts, created_at, updated_at) VALUES ('stray-event', "
            "'HERMES_WORK_READY', ?, 'cell-demo', ?, 'pending', 1, ?, ?)",
            (WAKE_ID, SESSION, NOW.isoformat(), NOW.isoformat()),
        )

    poll = LeadIntakePoll(database=database, now=lambda: NOW)
    offer = poll.next_offer(SESSION)

    assert offer is not None
    assert offer.kind == "HERMES_CORRECTION_READY"
    assert offer.packet_id == CORRECTION_ID
    assert offer.packet_id != WAKE_ID


def test_next_offer_never_offers_a_held_unreconciled_wake_and_offers_after_acknowledge(
    database: Database,
) -> None:
    """Correction 86cf9b6c C05: while a native human prompt's
    ``lead_input.received`` op is published for this seat, the
    fallback poll never offers the seat's stamped ``WORK_READY`` wake
    -- it is held, stays ``pending``, never delivered -- and the wake
    delivers normally once the input op is acknowledged
    (reconciled)."""

    seed_active_cell(database)
    seed_admitted_issue(database)
    events = EventStore(database)
    # The human prompt is recorded FIRST -- the wake below is stamped
    # with the CURRENT revision (which already folds in this exact
    # human-input marker), so once the fence lifts it is genuinely
    # current, not merely no-longer-fenced-but-stale.
    receipt = record_prompt_submitted(
        database,
        session_id=SESSION,
        prompt="stop; use a different approach",
        events=events,
    )
    assert receipt.kind == "human"
    assert receipt.operation_id is not None
    with database.transaction() as connection:
        revision = work_ready_revision(
            connection, project_key="demo", session_id=SESSION, issue_ids=("ENG-9",)
        )
    seed_work_ready_wake_stamped(
        database,
        wake_id=WAKE_ID,
        turn_key=f"work-ready:ENG-9#{revision[:16]}",
        intent_revision=revision,
    )

    poll = LeadIntakePoll(database=database, now=lambda: NOW)
    offer = poll.next_offer(SESSION)
    # The ONLY thing offerable while fenced is the informational
    # ``lead_input.received`` receipt itself -- never the wake.
    assert offer is not None
    assert offer.packet_id == receipt.operation_id
    assert offer.packet_id != WAKE_ID
    wake_row = database.execute(
        "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?", (WAKE_ID,)
    ).fetchone()
    assert str(wake_row["state"]) == "pending"

    control = ControlOperations(database, events=events)
    assert control.acknowledge(receipt.operation_id, session_id=SESSION) is True

    after = poll.next_offer(SESSION)
    assert after is not None
    assert after.kind == "HERMES_WORK_READY"
    assert after.packet_id == WAKE_ID


def test_a_decision_record_wake_is_not_acked_as_work_through_the_fallback(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-467 correction 000b5367 packet 1: the Stop-hook fallback is
    the SECOND delivery path for a wake, beside the channel wire that
    ``test_channel_hub``'s ``test_a_decision_record_wake_is_not_a_work_
    instruction`` pins. A ``coordinator_action`` wake admitted under an
    unreconciled human input, offered by the real ``intake-poll`` and
    confirmed by the real ``intake-ack``, must NOT come back as
    ``kind: "work"`` carrying its row's Linear issue id -- the lead
    contract answers that shape with ``target-issue``. It is confirmed
    as a ``record`` with no issue id, and the fence stays up."""

    import re
    from contextlib import redirect_stderr, redirect_stdout
    from io import StringIO
    from uuid import UUID

    from hermes_orchestrator.cli import main
    from hermes_orchestrator.lead_wakes import LeadTerminalWakes, TerminalWakeInput

    def invoke(arguments: list[str]) -> tuple[int, str]:
        stdout = StringIO()
        try:
            with redirect_stdout(stdout), redirect_stderr(StringIO()):
                code = main(["--state-dir", str(tmp_path), *arguments])
        except SystemExit as error:
            code = int(error.code or 0)
        return code, stdout.getvalue()

    seed_active_cell(database)
    events = EventStore(database)
    receipt = record_prompt_submitted(
        database,
        session_id=SESSION,
        prompt="hold INFRA-386; do not integrate it yet",
        events=events,
    )
    assert receipt.kind == "human" and receipt.operation_id is not None
    # The live shape: a bare decision uuid turn key, the Merger's
    # blocked-issue reason, and the lane issue on the row.
    wake_id = LeadTerminalWakes(database=database, events=events).commit(
        TerminalWakeInput(
            project_key="demo",
            issue_id="INFRA-386",
            cell_id="cell-demo",
            session_id=UUID(SESSION),
            profile_alias="max-a",
            turn_key="8078f79f-4c1b-4f55-9d0e-3a1f1c3b2d11",
            kind="coordinator_action",
            reason=(
                "merger blocked on INFRA-386: graph_blocked -- decision "
                "8078f79f awaiting coordinator action"
            ),
        )
    ).wake_id

    offered: dict[str, str] = {}
    for _ in range(4):
        code, out = invoke(["intake-poll", "--session", SESSION])
        assert code == 0
        if not out:
            break
        match = re.search(
            r"(HERMES_\w+) ([0-9a-f]{32}) — Harness intake offer ([0-9a-f]{32})",
            json.loads(out)["reason"],
        )
        assert match is not None
        offered[match.group(2)] = match.group(3)
    # The fence admits this wake kind: the fallback offers it.
    assert wake_id in offered

    code, out = invoke(
        [
            "intake-ack",
            "--session",
            SESSION,
            "--packet",
            wake_id,
            "--offer",
            offered[wake_id],
        ]
    )
    assert code == 0
    confirmed = json.loads(out)
    assert confirmed["confirmed"] == wake_id
    assert confirmed["kind"] == "record"
    assert "work" not in confirmed
    assert "issue_id" not in confirmed["record"]
    assert "INFRA-386" not in json.dumps(
        {key: value for key, value in confirmed["record"].items() if key != "reason"}
    )
    assert confirmed["record"]["wake_kind"] == "coordinator_action"
    state = database.execute(
        "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?", (wake_id,)
    ).fetchone()
    assert str(state["state"]) == "delivered"
    # Confirming the record reconciled nothing: the human is still owed.
    assert unreconciled_inputs(database, SESSION) == (receipt.operation_id,)


def test_next_offer_never_offers_a_held_unreconciled_assignment_and_offers_after_acknowledge(  # noqa: E501
    database: Database,
) -> None:
    """Correction 393f72d5 C05-A: a published assignment epoch is
    ordinary continuation too -- while a native human prompt's
    ``lead_input.received`` op is published for this seat, the
    fallback poll never offers it, but the ``lead_input.received``
    CONTROL packet itself IS still offered while fenced (the lead must
    be able to receive the input at all). The assignment offers
    normally once the input is reconciled."""

    seed_active_cell(database)
    seed_assignment(database)
    events = EventStore(database)
    receipt = record_prompt_submitted(
        database,
        session_id=SESSION,
        prompt="stop; use a different approach",
        events=events,
    )
    assert receipt.kind == "human"
    assert receipt.operation_id is not None

    poll = LeadIntakePoll(database=database, now=lambda: NOW)
    offer = poll.next_offer(SESSION)
    # The ONLY thing offerable while fenced is the informational
    # ``lead_input.received`` receipt itself -- never the assignment.
    assert offer is not None
    assert offer.packet_id == receipt.operation_id
    assert offer.packet_id != ASSIGNMENT_ID
    assignment_row = database.execute(
        "SELECT state FROM lead_assignments WHERE assignment_id = ?",
        (ASSIGNMENT_ID,),
    ).fetchone()
    assert str(assignment_row["state"]) == "published"
    assert poll.acknowledge(
        session_id=SESSION,
        packet_id=offer.packet_id,
        offer_token=offer.offer_token,
    )
    # The lead_input.received offer is a read receipt only -- the
    # operation stays published, the fence stays up, and the
    # assignment still does not offer.
    op_row = database.execute(
        "SELECT state FROM control_operations WHERE operation_id = ?",
        (receipt.operation_id,),
    ).fetchone()
    assert str(op_row["state"]) == "published"
    assert receipt.operation_id in unreconciled_inputs(database._connection, SESSION)
    assert poll.next_offer(SESSION) is None

    control = ControlOperations(database, events=events)
    assert control.acknowledge(receipt.operation_id, session_id=SESSION) is True

    after = poll.next_offer(SESSION)
    assert after is not None
    assert after.kind == "HERMES_ASSIGNMENT_READY"
    assert after.packet_id == ASSIGNMENT_ID


def test_acknowledge_refuses_a_pre_existing_offer_once_held(
    database: Database,
) -> None:
    """A fallback offer leased BEFORE the operator placed the hold must
    still be refused at acknowledgement time, with zero writes: the
    delivery stays exactly 'offered' and the assignment ledger stays
    'published', so a later release+supersede can retry cleanly."""

    from hermes_orchestrator.assignment_supersede import AssignmentReplayHolds

    seed_active_cell(database)
    seed_assignment(database)
    poll = LeadIntakePoll(database=database)
    offer = poll.next_offer(SESSION)
    assert offer is not None and offer.packet_id == ASSIGNMENT_ID

    holds = AssignmentReplayHolds(database, events=EventStore(database))
    holds.hold(assignment_id=ASSIGNMENT_ID, session_id=SESSION, reason="stale")

    with pytest.raises(IntakeRefused, match="assignment_held"):
        poll.acknowledge(
            session_id=SESSION,
            packet_id=offer.packet_id,
            offer_token=offer.offer_token,
        )

    delivery_state = database.scalar(
        "SELECT state FROM lead_intake_deliveries WHERE packet_id = ?",
        (ASSIGNMENT_ID,),
    )
    assert str(delivery_state) == "offered"
    assignment_state = database.scalar(
        "SELECT state FROM lead_assignments WHERE assignment_id = ?",
        (ASSIGNMENT_ID,),
    )
    assert str(assignment_state) == "published"


def test_the_poll_offers_a_control_operation_and_ack_settles_it(
    database: Database,
) -> None:
    seed_active_cell(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, cell_id, "
            "session_id, dedup_key, result_json, reason, state, "
            "created_at, updated_at, acknowledged_at) VALUES "
            "(?, 1, 'children.completed', 'demo', 'cell-demo', ?, "
            "'children.completed:' || ?, '{\"issue_id\": \"ENG-9\"}', NULL, "
            "'published', ?, ?, NULL)",
            (OPERATION_ID, SESSION, SESSION, NOW.isoformat(), NOW.isoformat()),
        )
    poll = LeadIntakePoll(database=database)

    offer = poll.next_offer(SESSION)

    assert offer is not None
    assert offer.envelope == f"HERMES_CONTROL_READY {OPERATION_ID}"
    assert poll.acknowledge(
        session_id=SESSION,
        packet_id=offer.packet_id,
        offer_token=offer.offer_token,
    )
    state = database.scalar(
        "SELECT state FROM control_operations WHERE operation_id = ?",
        (OPERATION_ID,),
    )
    assert str(state) == "acknowledged"
    assert poll.next_offer(SESSION) is None


def test_the_poll_offers_a_terminal_outcome_and_only_consume_clears_work_context(
    database: Database,
) -> None:
    """INFRA-252: a durable ``review.settled`` receipt reaches the lead
    through the exact same ``HERMES_CONTROL_READY``/``intake-ack``
    path as any other control operation. That TRANSPORT envelope ACK
    settles delivery only -- ``work_context(...,
        slot_limits=lambda _p: 6,
    )["terminal_outcomes"]``
    (the resume/reconcile read a lead that missed the wake uses) keeps
    reporting it (now ``state: "acknowledged"``) until the implementer
    durably confirms it acted on the outcome via
    ``ControlOperations.consume_outcome`` (Sol semantic-consumption
    correction)."""

    from hermes_orchestrator.control_operations import ControlOperations
    from hermes_orchestrator.work_context import work_context

    seed_active_cell(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, cell_id, "
            "session_id, dedup_key, result_json, reason, state, "
            "created_at, updated_at, acknowledged_at) VALUES "
            "(?, 1, 'review.settled', 'demo', 'cell-demo', ?, "
            "'review.settled:review:demo:evt-1', "
            "'{\"issue_id\": \"ENG-9\", \"outcome\": \"merged\"}', NULL, "
            "'published', ?, ?, NULL)",
            (OPERATION_ID, SESSION, NOW.isoformat(), NOW.isoformat()),
        )
    poll = LeadIntakePoll(database=database)

    # Before acknowledgement, the resume/reconcile read still surfaces
    # it -- a lead resuming (or one that just missed the wake) sees it
    # on its next turn even without the poll.
    before = work_context(database, SESSION, cell_id="cell-demo",
        slot_limits=lambda _p: 6,
    )
    assert before is not None
    assert [item["operation_id"] for item in before["terminal_outcomes"]] == [
        OPERATION_ID
    ]
    assert before["terminal_outcomes"][0]["state"] == "published"

    offer = poll.next_offer(SESSION)

    assert offer is not None
    assert offer.kind == "HERMES_CONTROL_READY"
    assert offer.envelope == f"HERMES_CONTROL_READY {OPERATION_ID}"
    assert poll.acknowledge(
        session_id=SESSION,
        packet_id=offer.packet_id,
        offer_token=offer.offer_token,
    )
    state = database.scalar(
        "SELECT state FROM control_operations WHERE operation_id = ?",
        (OPERATION_ID,),
    )
    assert str(state) == "acknowledged"
    assert poll.next_offer(SESSION) is None

    # The transport ACK alone changes nothing about visibility here --
    # only its reported ``state`` moves to ``"acknowledged"``.
    still = work_context(database, SESSION, cell_id="cell-demo",
        slot_limits=lambda _p: 6,
    )
    assert still is not None
    assert [item["operation_id"] for item in still["terminal_outcomes"]] == [
        OPERATION_ID
    ]
    assert still["terminal_outcomes"][0]["state"] == "acknowledged"

    operations = ControlOperations(database, events=EventStore(database))
    assert operations.consume_outcome(OPERATION_ID, session_id=SESSION)

    after = work_context(database, SESSION, cell_id="cell-demo",
        slot_limits=lambda _p: 6,
    )
    assert after is not None
    assert after["terminal_outcomes"] == []


def test_the_poll_never_offers_a_maintenance_receipt(
    database: Database,
) -> None:
    """INFRA-201: a SILENT maintenance receipt is never offered through
    the poll. INFRA-219 (Sol correction 14bd0c17) narrowed that set --
    the runtime-lifecycle kinds ARE offered now -- so this uses a kind
    that is still genuinely silent churn.

    Original wording: a maintenance receipt is never offered through the
    Stop-hook poll; it is settled silently by
    ``settle_maintenance_for_session`` instead."""

    seed_active_cell(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, cell_id, "
            "session_id, dedup_key, result_json, reason, state, "
            "created_at, updated_at, acknowledged_at) VALUES "
            "(?, 1, 'intake.dedup_repaired', 'demo', 'cell-demo', ?, "
            "'intake.dedup_repaired:' || ?, '{\"replay_count\": 0}', NULL, "
            "'published', ?, ?, NULL)",
            (OPERATION_ID, SESSION, SESSION, NOW.isoformat(), NOW.isoformat()),
        )
    poll = LeadIntakePoll(database=database)

    assert poll.next_offer(SESSION) is None

    operations = ControlOperations(database, events=EventStore(database))
    settled = operations.settle_maintenance_for_session(SESSION)

    assert settled == (OPERATION_ID,)
    state = database.scalar(
        "SELECT state FROM control_operations WHERE operation_id = ?",
        (OPERATION_ID,),
    )
    assert str(state) == "acknowledged"


@pytest.mark.asyncio
async def test_the_router_announces_a_published_assignment_once(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_active_cell(database)
    seed_assignment(database)
    seat(bindings)
    port = RecordingPort()
    router = LeadIntakeRouter(
        database=database, transport=transport(database, bindings, port)
    )

    announced = await router.tick()

    assert ASSIGNMENT_ID in announced
    assert ASSIGNMENT_ID not in await router.tick()


@pytest.mark.asyncio
async def test_the_router_never_announces_a_maintenance_receipt(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-201: a maintenance receipt is never announced on the
    seat while an actionable one is."""

    seed_active_cell(database)
    seat(bindings)
    maintenance_id = "e" * 32
    actionable_id = "f" * 32
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, cell_id, "
            "session_id, dedup_key, result_json, reason, state, "
            "created_at, updated_at, acknowledged_at) VALUES "
            "(?, 1, 'intake.dedup_repaired', 'demo', 'cell-demo', ?, "
            "'intake.dedup_repaired:' || ?, '{\"interval_seconds\": 30}', "
            "NULL, 'published', ?, ?, NULL)",
            (
                maintenance_id,
                SESSION,
                SESSION,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, cell_id, "
            "session_id, dedup_key, result_json, reason, state, "
            "created_at, updated_at, acknowledged_at) VALUES "
            "(?, 1, 'children.completed', 'demo', 'cell-demo', ?, "
            "'children.completed:' || ?, '{\"issue_id\": \"ENG-9\"}', "
            "NULL, 'published', ?, ?, NULL)",
            (
                actionable_id,
                SESSION,
                SESSION,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
    port = RecordingPort()
    router = LeadIntakeRouter(
        database=database, transport=transport(database, bindings, port)
    )

    announced = await router.tick()

    assert actionable_id in announced
    assert maintenance_id not in announced


@pytest.mark.asyncio
async def test_repeated_announcement_is_deduplicated_durably(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_packets(database)
    seat(bindings)
    port = RecordingPort()
    lane = transport(database, bindings, port)

    first = await lane.deliver(**DELIVER_KWARGS)
    second = await lane.deliver(**DELIVER_KWARGS)

    assert first.status == "announced"
    assert second.status == "deduplicated"
    assert len(port.notifications) == 1


@pytest.mark.asyncio
async def test_unknown_packets_and_kinds_are_refused(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_packets(database)
    seat(bindings)
    port = RecordingPort()
    lane = transport(database, bindings, port)

    with pytest.raises(IntakeRefused, match="only HERMES"):
        await lane.deliver(
            kind="HERMES_RUN_ANYTHING",
            packet_id=WAKE_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )
    with pytest.raises(IntakeRefused, match="32-hex"):
        await lane.deliver(
            kind=WORK_READY,
            packet_id="not-a-packet",
            cell_id="cell-demo",
            session_id=SESSION,
        )
    with pytest.raises(IntakeRefused, match="no durable packet"):
        await lane.deliver(
            kind=WORK_READY,
            packet_id="c" * 32,
            cell_id="cell-demo",
            session_id=SESSION,
        )
    # A correction id is not announceable as a work envelope: the id
    # must exist in the exact durable table its kind names.
    with pytest.raises(IntakeRefused, match="no durable packet"):
        await lane.deliver(
            kind=WORK_READY,
            packet_id=CORRECTION_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )
    assert port.notifications == []


@pytest.mark.asyncio
async def test_stale_mismatched_and_nonclassic_bindings_are_refused(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_packets(database)
    port = RecordingPort()
    lane = transport(database, bindings, port)

    with pytest.raises(IntakeRefused, match="no active seat"):
        await lane.deliver(**DELIVER_KWARGS)

    binding = seat(bindings, classic=False)
    with pytest.raises(IntakeRefused, match="different session"):
        await lane.deliver(
            kind=WORK_READY,
            packet_id=WAKE_ID,
            cell_id="cell-demo",
            session_id=OTHER_SESSION,
        )
    with pytest.raises(IntakeRefused, match="non-classic"):
        await lane.deliver(**DELIVER_KWARGS)
    bindings.record_classic(binding.binding_id, SESSION)
    port.alive = False
    with pytest.raises(IntakeRefused, match="no longer live"):
        await lane.deliver(**DELIVER_KWARGS)
    assert port.notifications == []
    assert port.statuses == []


@pytest.mark.asyncio
async def test_racing_announcements_produce_one_external_effect(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    import asyncio

    seed_packets(database)
    seat(bindings)

    class HoldingPort(RecordingPort):
        def __init__(self) -> None:
            super().__init__()
            self.gate = asyncio.Event()

        async def set_status(self, workspace_uuid, key, value):  # type: ignore[no-untyped-def]
            await self.gate.wait()
            await super().set_status(workspace_uuid, key, value)

    port = HoldingPort()
    lane = transport(database, bindings, port)

    first = asyncio.ensure_future(lane.deliver(**DELIVER_KWARGS))
    await asyncio.sleep(0)
    second = await lane.deliver(**DELIVER_KWARGS)
    port.gate.set()
    first_result = await first

    assert second.status == "pending"
    assert first_result.status == "announced"
    assert len(port.notifications) == 1


@pytest.mark.asyncio
async def test_uncertain_attempt_stays_durable_and_retries_after_window(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_packets(database)
    seat(bindings)

    class FailingNotifyPort(RecordingPort):
        async def notify(self, workspace_uuid, title, body):  # type: ignore[no-untyped-def]
            raise CmuxUnavailable("cmux command timed out")

    failing = transport(
        database, bindings, FailingNotifyPort(), now=lambda: NOW
    )
    outcome = await failing.deliver(**DELIVER_KWARGS)
    assert outcome.status == "attempt_failed"
    assert delivery_rows(database) == [(WORK_READY, "attempted", 1)]

    # Inside the retry window another announcer does nothing external.
    held = await failing.deliver(**DELIVER_KWARGS)
    assert held.status == "pending"

    # After the window the retry repeats the harmless metadata and
    # completes.
    port = RecordingPort()
    later = transport(
        database,
        bindings,
        port,
        now=lambda: NOW + timedelta(seconds=120),
    )
    result = await later.deliver(**DELIVER_KWARGS)
    assert result.status == "announced"
    assert delivery_rows(database) == [(WORK_READY, "announced", 2)]


@pytest.mark.asyncio
async def test_probe_failures_are_contained_and_recovery_announces_once(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_packets(database)
    seed_active_cell(database)
    seat(bindings)
    port = RecordingPort()
    port.probe_error = CmuxUnavailable("cmux command timed out")
    router = LeadIntakeRouter(
        database=database, transport=transport(database, bindings, port)
    )

    assert await router.tick() == ()
    assert port.notifications == []
    assert delivery_rows(database) == []

    port.probe_error = None
    announced = await router.tick()
    assert sorted(announced) == sorted([CORRECTION_ID, WAKE_ID])
    assert await router.tick() == ()
    assert len(port.notifications) == 2


@pytest.mark.asyncio
async def test_restart_between_publication_and_announcement_recovers(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_packets(database)
    seed_active_cell(database)
    seat(bindings)
    port = RecordingPort()
    restarted = LeadIntakeRouter(
        database=database, transport=transport(database, bindings, port)
    )

    announced = await restarted.tick()

    assert sorted(announced) == sorted([CORRECTION_ID, WAKE_ID])


@pytest.mark.asyncio
async def test_refused_seats_retain_pending_packets(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_packets(database)
    seed_active_cell(database)
    port = RecordingPort()
    router = LeadIntakeRouter(
        database=database, transport=transport(database, bindings, port)
    )

    assert await router.tick() == ()
    assert port.notifications == []

    binding = seat(bindings, classic=False)
    assert await router.tick() == ()

    bindings.record_classic(binding.binding_id, SESSION)
    announced = await router.tick()
    assert sorted(announced) == sorted([CORRECTION_ID, WAKE_ID])


class TestActiveChannelIsAHardPreconditionForClaimingIntake:
    """INFRA-278 (Slice B): ``LeadIntakePoll`` -- the Stop-hook fallback
    drain used by ``intake-poll``/``intake-ack`` -- must never turn a
    pending event into an offered delivery for a session whose exact
    (cell, session) has no active ``channel_registrations`` row. The
    event stays durably pending and unclaimed; the poll instead
    returns a typed :class:`IntakeNoOffer` so the hook can print
    exactly why, instead of a silent nothing.
    """

    def test_a_never_registered_session_leaves_the_assignment_unclaimed(
        self, database: Database
    ) -> None:
        seed_active_cell(database, register_channel=False)
        seed_assignment(database)
        poll = LeadIntakePoll(database=database)

        result = poll.next_offer(SESSION)

        assert isinstance(result, IntakeNoOffer)
        assert result.reason == CHANNEL_NOT_REGISTERED_REASON
        assert result.close_reason is None
        assert result.pending_count == 1
        # Unclaimed: no delivery row was ever created for this packet.
        assert delivery_rows(database) == []
        state = database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (ASSIGNMENT_ID,),
        )
        assert str(state) == "published"

    def test_the_newest_close_reason_surfaces_for_a_closed_registration(
        self, database: Database
    ) -> None:
        seed_active_cell(database, register_channel=False)
        seed_channel_registration(
            database, state="closed", close_reason="hub_stopped"
        )
        seed_assignment(database)
        poll = LeadIntakePoll(database=database)

        result = poll.next_offer(SESSION)

        assert isinstance(result, IntakeNoOffer)
        assert result.reason == CHANNEL_NOT_REGISTERED_REASON
        assert result.close_reason == "hub_stopped"
        assert delivery_rows(database) == []

    def test_the_same_poll_offers_it_once_the_registration_is_active(
        self, database: Database
    ) -> None:
        seed_active_cell(database, register_channel=False)
        seed_assignment(database)
        poll = LeadIntakePoll(database=database)

        blocked = poll.next_offer(SESSION)
        assert isinstance(blocked, IntakeNoOffer)

        seed_channel_registration(database)
        offer = poll.next_offer(SESSION)

        assert isinstance(offer, IntakeOffer)
        assert offer.packet_id == ASSIGNMENT_ID
        assert offer.envelope == f"HERMES_ASSIGNMENT_READY {ASSIGNMENT_ID}"

    def test_the_check_and_the_claim_are_atomic_within_one_transaction(
        self, database: Database
    ) -> None:
        """A registration closed exactly when the claim's own
        transaction checks it must be honoured by that SAME claim --
        there is no earlier, separate read the closer could race
        against. The injected ``channel_status`` reader below performs
        the close on the very connection ``_acquire`` is about to
        claim through, proving the check that decides the claim is the
        live, in-transaction state, never a stale value read before
        the transaction opened.
        """

        seed_active_cell(database)
        seed_assignment(database)
        closed_during_check = {"value": False}

        def racing_status(
            connection: object, *, cell_id: str, session_id: str
        ) -> ChannelRegistrationStatus:
            if not closed_during_check["value"]:
                closed_during_check["value"] = True
                connection.execute(  # type: ignore[attr-defined]
                    "UPDATE channel_registrations SET state = 'closed', "
                    "closed_at = ?, close_reason = 'hub_stopped' "
                    "WHERE session_id = ? AND state = 'active'",
                    (NOW.isoformat(), session_id),
                )
            return channel_registration_status(
                connection, cell_id=cell_id, session_id=session_id  # type: ignore[arg-type]
            )

        poll = LeadIntakePoll(database=database, channel_status=racing_status)

        result = poll.next_offer(SESSION)

        assert closed_during_check["value"] is True
        assert isinstance(result, IntakeNoOffer)
        assert result.close_reason == "hub_stopped"
        assert delivery_rows(database) == []


class TestOfferAcknowledgementLease:
    def poll(
        self, database: Database, **kwargs: object
    ) -> LeadIntakePoll:
        return LeadIntakePoll(database=database, **kwargs)

    def test_only_one_poll_owns_an_offer_at_a_time(
        self, database: Database
    ) -> None:
        seed_packets(database)
        seed_active_cell(database)
        poll = self.poll(database)

        first = poll.next_offer(SESSION)
        second = poll.next_offer(SESSION)
        third = poll.next_offer(SESSION)

        # Two packets exist, so two racing polls each lease a distinct
        # one; a third finds every offer owned and gets nothing. No
        # packet is ever offered to two owners inside a lease.
        assert first is not None and second is not None
        assert first.packet_id != second.packet_id
        assert INTAKE_ENVELOPE_PATTERN.fullmatch(first.envelope)
        assert third is None
        states = [row[1] for row in delivery_rows(database)]
        assert states == ["offered", "offered"]

    def test_offer_without_acknowledgement_is_never_delivered(
        self, database: Database
    ) -> None:
        # A crash after the offer transaction, a broken stdout pipe, or
        # a hook-host rejection all look identical: the offer was
        # leased but never acknowledged. Nothing is delivered.
        seed_packets(database)
        seed_active_cell(database)
        poll = self.poll(database, now=lambda: NOW)

        offer = poll.next_offer(SESSION)

        assert offer is not None
        assert "delivered" not in [
            row[1] for row in delivery_rows(database)
        ]

    def test_expired_offer_is_recovered_under_a_fresh_token(
        self, database: Database
    ) -> None:
        seed_packets(database)
        seed_active_cell(database)
        early = self.poll(database, now=lambda: NOW)
        lost = early.next_offer(SESSION)
        assert lost is not None

        # Within the lease the packet stays owned.
        held = self.poll(database, now=lambda: NOW).next_offer(SESSION)
        assert held is None or held.packet_id != lost.packet_id

        # After expiry (a restart later), the packet is re-offered
        # under a fresh token; the lost token is dead.
        later = self.poll(
            database, now=lambda: NOW + timedelta(seconds=600)
        )
        recovered = later.next_offer(SESSION)
        assert recovered is not None
        assert recovered.packet_id in (lost.packet_id, held and held.packet_id)
        assert recovered.offer_token != lost.offer_token
        assert (
            later.acknowledge(
                session_id=SESSION,
                packet_id=lost.packet_id,
                offer_token=lost.offer_token,
            )
            is False
        )

    def test_exact_acknowledgement_delivers_and_polls_skip_it(
        self, database: Database
    ) -> None:
        seed_packets(database)
        seed_active_cell(database)
        poll = self.poll(database)

        offer = poll.next_offer(SESSION)
        assert offer is not None
        accepted = poll.acknowledge(
            session_id=SESSION,
            packet_id=offer.packet_id,
            offer_token=offer.offer_token,
        )

        assert accepted is True
        remaining = poll.next_offer(SESSION)
        assert remaining is None or remaining.packet_id != offer.packet_id
        row = database.execute(
            "SELECT state, offer_token FROM lead_intake_deliveries "
            "WHERE packet_id = ?",
            (offer.packet_id,),
        ).fetchone()
        assert str(row["state"]) == "delivered"
        assert row["offer_token"] is None

    def test_invalid_acknowledgements_change_nothing(
        self, database: Database
    ) -> None:
        seed_packets(database)
        seed_active_cell(database)
        poll = self.poll(database)
        offer = poll.next_offer(SESSION)
        assert offer is not None

        # Foreign session, wrong packet, unknown token: all rejected.
        assert not poll.acknowledge(
            session_id=OTHER_SESSION,
            packet_id=offer.packet_id,
            offer_token=offer.offer_token,
        )
        assert not poll.acknowledge(
            session_id=SESSION,
            packet_id="f" * 32,
            offer_token=offer.offer_token,
        )
        assert not poll.acknowledge(
            session_id=SESSION,
            packet_id=offer.packet_id,
            offer_token="0" * 32,
        )
        # The real acknowledgement still works exactly once; a
        # duplicate is rejected.
        assert poll.acknowledge(
            session_id=SESSION,
            packet_id=offer.packet_id,
            offer_token=offer.offer_token,
        )
        assert not poll.acknowledge(
            session_id=SESSION,
            packet_id=offer.packet_id,
            offer_token=offer.offer_token,
        )

    def test_superseded_rows_are_never_offered_or_acknowledged(
        self, database: Database
    ) -> None:
        seed_packets(database)
        seed_active_cell(database)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_intake_deliveries("
                "delivery_id, kind, packet_id, cell_id, session_id, "
                "surface_uuid, state, attempts, claimed_at, updated_at) "
                "VALUES ('backfill', 'HERMES_WORK_READY', ?, "
                "'cell-demo', ?, '', 'superseded', 0, ?, ?)",
                (WAKE_ID, SESSION, NOW.isoformat(), NOW.isoformat()),
            )
        poll = self.poll(database)

        offer = poll.next_offer(SESSION)

        assert offer is not None
        assert offer.packet_id == CORRECTION_ID
        assert not poll.acknowledge(
            session_id=SESSION,
            packet_id=WAKE_ID,
            offer_token="0" * 32,
        )

    def test_announced_rows_are_offerable_and_announcer_backs_off(
        self, database: Database
    ) -> None:
        seed_packets(database)
        seed_active_cell(database)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_intake_deliveries("
                "delivery_id, kind, packet_id, cell_id, session_id, "
                "surface_uuid, state, attempts, claimed_at, updated_at) "
                "VALUES ('announced-row', 'HERMES_WORK_READY', ?, "
                "'cell-demo', ?, '', 'announced', 1, ?, ?)",
                (WAKE_ID, SESSION, NOW.isoformat(), NOW.isoformat()),
            )
        poll = self.poll(database)

        offers = {
            offer.packet_id
            for offer in (
                poll.next_offer(SESSION),
                poll.next_offer(SESSION),
            )
            if offer is not None
        }

        assert offers == {CORRECTION_ID, WAKE_ID}
        row = database.execute(
            "SELECT state FROM lead_intake_deliveries "
            "WHERE delivery_id = 'announced-row'"
        ).fetchone()
        assert str(row["state"]) == "offered"


def test_the_lead_contract_documents_the_signal_protocol() -> None:
    from pathlib import Path as _Path

    contract = (
        _Path(__file__).parent.parent / "prompts" / "claude-lead.md"
    ).read_text()

    # Signals are wake-only; SQLite is authoritative; the Stop-hook
    # offer flow is the fallback, not the primary wake.
    assert "HERMES_CORRECTION_READY <id>" in contract
    assert "HERMES_WORK_READY <id>" in contract
    assert "HERMES_ASSIGNMENT_READY <id>" in contract
    assert "intake-ack" in contract
    assert "returns the complete assignment" in contract
    assert "signal only" in contract
    assert "only the durable SQLite record is" in contract
    assert "fallback" in contract


class TestManualEmergencySignal:
    """The operator-only bounded cmux signal (emergency recovery)."""

    def signal(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        port: RecordingPort,
    ):
        from hermes_orchestrator.lead_intake import ManualIntakeSignal

        return ManualIntakeSignal(
            database=database, bindings=bindings, port=port
        )

    @pytest.mark.asyncio
    async def test_an_unknown_kind_is_refused_by_naming_every_legal_kind(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        """INFRA-419 correction 267a7c2e P3: the refusal still said only
        two kinds existed long after three more were added, so an agent
        reading it would have concluded the packet signal it had just
        been told to run could not exist. Both refusals are now named
        from ``_PACKET_SOURCES`` itself."""

        from hermes_orchestrator.lead_intake import _PACKET_SOURCES

        seed_packets(database)
        seed_active_cell(database)
        seat(bindings)
        port = RecordingPort()

        with pytest.raises(IntakeRefused) as refusal:
            await self.signal(database, bindings, port).send(
                kind="HERMES_RUN_ANYTHING",
                packet_id=WAKE_ID,
                cell_id="cell-demo",
                session_id=SESSION,
            )

        assert len(_PACKET_SOURCES) == 5
        for kind in _PACKET_SOURCES:
            assert kind in str(refusal.value)
        assert port.notifications == [] and port.signals == []

    @pytest.mark.asyncio
    async def test_operator_signal_sends_one_bounded_envelope(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        seed_packets(database)
        seed_active_cell(database)
        seat(bindings)
        port = RecordingPort()

        envelope = await self.signal(database, bindings, port).send(
            kind=WORK_READY,
            packet_id=WAKE_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )

        assert envelope == f"HERMES_WORK_READY {WAKE_ID}"
        assert port.signals == [(LEAD, envelope + "\n")]
        # The manual signal records into the same durable machine, so
        # the automatic announcer never re-announces it.
        assert delivery_rows(database) == [(WORK_READY, "announced", 1)]
        router = LeadIntakeRouter(
            database=database,
            transport=transport(database, bindings, port),
        )
        # Only the correction remains to announce; the signalled wake
        # is deduplicated.
        announced = await router.tick()
        assert announced == (CORRECTION_ID,)
        assert len(port.signals) == 1

    @pytest.mark.asyncio
    async def test_manual_signal_fails_closed_everywhere(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        seed_packets(database)
        port = RecordingPort()
        lane = self.signal(database, bindings, port)

        with pytest.raises(IntakeRefused, match="no active seat"):
            await lane.send(
                kind=WORK_READY,
                packet_id=WAKE_ID,
                cell_id="cell-demo",
                session_id=SESSION,
            )
        binding = seat(bindings, classic=False)
        with pytest.raises(IntakeRefused, match="non-classic"):
            await lane.send(
                kind=WORK_READY,
                packet_id=WAKE_ID,
                cell_id="cell-demo",
                session_id=SESSION,
            )
        bindings.record_classic(binding.binding_id, SESSION)
        with pytest.raises(IntakeRefused, match="no durable packet"):
            await lane.send(
                kind=WORK_READY,
                packet_id="c" * 32,
                cell_id="cell-demo",
                session_id=SESSION,
            )
        port.alive = False
        with pytest.raises(IntakeRefused, match="no longer live"):
            await lane.send(
                kind=WORK_READY,
                packet_id=WAKE_ID,
                cell_id="cell-demo",
                session_id=SESSION,
            )
        assert port.signals == []

    @pytest.mark.asyncio
    async def test_consumed_packets_are_never_resignalled(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        seed_packets(database)
        seed_active_cell(database)
        seat(bindings)
        port = RecordingPort()
        poll = LeadIntakePoll(database=database)
        offer = poll.next_offer(SESSION)
        while offer is not None and offer.packet_id != WAKE_ID:
            offer = poll.next_offer(SESSION)
        assert offer is not None
        assert poll.acknowledge(
            session_id=SESSION,
            packet_id=WAKE_ID,
            offer_token=offer.offer_token,
        )

        with pytest.raises(IntakeRefused, match="already consumed"):
            await self.signal(database, bindings, port).send(
                kind=WORK_READY,
                packet_id=WAKE_ID,
                cell_id="cell-demo",
                session_id=SESSION,
            )
        assert port.signals == []

    @pytest.mark.asyncio
    async def test_claim_id_dedups_a_replayed_send(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        """INFRA-370 correction f53b8ff7 P4: ``send`` carries an
        optional stable ``claim_id`` through the delivery boundary,
        recorded (no schema change) as a ``lead_intake.nudge_claimed``
        event on the ``lead_intake_delivery`` aggregate for the row's
        own ``delivery_id``. A replayed call under the SAME claim id --
        the caller not knowing whether its own prior call actually
        typed -- must never type a second envelope; the event plus the
        row's non-terminal state is the boundary's own dedup evidence
        in place of a pane read. A DIFFERENT claim id (a genuinely new
        attempt) still sends."""

        seed_packets(database)
        seed_active_cell(database)
        seat(bindings)
        port = RecordingPort()
        lane = self.signal(database, bindings, port)

        def claimed_ids(delivery_id: str) -> list[str]:
            rows = database.execute(
                "SELECT payload_json FROM events WHERE aggregate_type = "
                "'lead_intake_delivery' AND aggregate_id = ? AND "
                "event_type = 'lead_intake.nudge_claimed' ORDER BY sequence",
                (delivery_id,),
            ).fetchall()
            return [json.loads(str(r["payload_json"]))["claim_id"] for r in rows]

        first = await lane.send(
            kind=WORK_READY,
            packet_id=WAKE_ID,
            cell_id="cell-demo",
            session_id=SESSION,
            claim_id="claim-1",
        )
        assert port.signals == [(LEAD, first + "\n")]
        row = database.execute(
            "SELECT delivery_id, state, attempts FROM "
            "lead_intake_deliveries WHERE packet_id = ?",
            (WAKE_ID,),
        ).fetchone()
        assert str(row["state"]) == "announced"
        assert int(row["attempts"]) == 1
        delivery_id = str(row["delivery_id"])
        assert claimed_ids(delivery_id) == ["claim-1"]

        # Replay under the SAME claim: no second envelope, no new write.
        second = await lane.send(
            kind=WORK_READY,
            packet_id=WAKE_ID,
            cell_id="cell-demo",
            session_id=SESSION,
            claim_id="claim-1",
        )
        assert second == first
        assert port.signals == [(LEAD, first + "\n")]
        row = database.execute(
            "SELECT attempts FROM lead_intake_deliveries "
            "WHERE packet_id = ?",
            (WAKE_ID,),
        ).fetchone()
        assert int(row["attempts"]) == 1
        assert claimed_ids(delivery_id) == ["claim-1"]

        # A genuinely new claim (a later, distinct nudge attempt) sends
        # again -- the dedup is per claim, never a permanent latch on
        # the packet.
        await lane.send(
            kind=WORK_READY,
            packet_id=WAKE_ID,
            cell_id="cell-demo",
            session_id=SESSION,
            claim_id="claim-2",
        )
        assert len(port.signals) == 2
        row = database.execute(
            "SELECT state, attempts FROM lead_intake_deliveries "
            "WHERE packet_id = ?",
            (WAKE_ID,),
        ).fetchone()
        assert str(row["state"]) == "announced"
        assert int(row["attempts"]) == 2
        assert claimed_ids(delivery_id) == ["claim-1", "claim-2"]

    @pytest.mark.asyncio
    async def test_crash_before_cmux_accepts_replays_to_exactly_one_envelope(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        """INFRA-370 correction 034ca33a P4 (the actual defect): the
        ``attempted`` row plus its ``nudge_claimed`` event prove only
        that this claim reached the delivery boundary, never that cmux
        accepted the envelope. A transport that raises BEFORE accepting
        leaves the row ``attempted`` with nothing on the pane; a replay
        under the SAME claim must genuinely resend -- never return
        success from the row/event alone (the exact reproduction: first
        call transport_calls=1/accepted=0, a naive replay used to
        return success anyway)."""

        seed_packets(database)
        seed_active_cell(database)
        seat(bindings)
        port = RecordingPort()
        port.crash_before_accept = True
        lane = self.signal(database, bindings, port)

        with pytest.raises(RuntimeError, match="crashed before cmux accepted"):
            await lane.send(
                kind=WORK_READY,
                packet_id=WAKE_ID,
                cell_id="cell-demo",
                session_id=SESSION,
                claim_id="claim-1",
            )
        assert port.signals == []
        row = database.execute(
            "SELECT state, attempts FROM lead_intake_deliveries "
            "WHERE packet_id = ?",
            (WAKE_ID,),
        ).fetchone()
        assert str(row["state"]) == "attempted"
        assert int(row["attempts"]) == 1

        # Replay under the SAME claim: cmux never accepted anything, so
        # exactly one send is still owed.
        second = await lane.send(
            kind=WORK_READY,
            packet_id=WAKE_ID,
            cell_id="cell-demo",
            session_id=SESSION,
            claim_id="claim-1",
        )
        assert second == f"HERMES_WORK_READY {WAKE_ID}"
        assert port.signals == [(LEAD, second + "\n")]
        row = database.execute(
            "SELECT state, attempts FROM lead_intake_deliveries "
            "WHERE packet_id = ?",
            (WAKE_ID,),
        ).fetchone()
        assert str(row["state"]) == "announced"
        assert int(row["attempts"]) == 1

        # A further replay under the SAME claim now finds the marker
        # on the pane and never re-sends.
        third = await lane.send(
            kind=WORK_READY,
            packet_id=WAKE_ID,
            cell_id="cell-demo",
            session_id=SESSION,
            claim_id="claim-1",
        )
        assert third == second
        assert port.signals == [(LEAD, second + "\n")]

    @pytest.mark.asyncio
    async def test_pending_claim_refuses_without_sending_when_pane_unreadable(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        """INFRA-370 correction 034ca33a P4: when neither outcome can
        be proven -- the pane itself cannot be read -- replay must
        refuse, typed, rather than guess either way. Nothing is sent
        and the row stays ``attempted`` for the next tick to retry."""

        seed_packets(database)
        seed_active_cell(database)
        seat(bindings)
        port = RecordingPort()
        port.crash_before_accept = True
        lane = self.signal(database, bindings, port)

        with pytest.raises(RuntimeError):
            await lane.send(
                kind=WORK_READY,
                packet_id=WAKE_ID,
                cell_id="cell-demo",
                session_id=SESSION,
                claim_id="claim-1",
            )

        port.read_screen_error = RuntimeError("cmux is unavailable")
        with pytest.raises(IntakeRefused, match="cmux was unavailable"):
            await lane.send(
                kind=WORK_READY,
                packet_id=WAKE_ID,
                cell_id="cell-demo",
                session_id=SESSION,
                claim_id="claim-1",
            )
        assert port.signals == []
        row = database.execute(
            "SELECT state, attempts FROM lead_intake_deliveries "
            "WHERE packet_id = ?",
            (WAKE_ID,),
        ).fetchone()
        assert str(row["state"]) == "attempted"
        assert int(row["attempts"]) == 1

        # Once the pane is readable again and still shows no marker,
        # the claim resolves by sending exactly once.
        port.read_screen_error = None
        third = await lane.send(
            kind=WORK_READY,
            packet_id=WAKE_ID,
            cell_id="cell-demo",
            session_id=SESSION,
            claim_id="claim-1",
        )
        assert port.signals == [(LEAD, third + "\n")]
        row = database.execute(
            "SELECT state FROM lead_intake_deliveries WHERE packet_id = ?",
            (WAKE_ID,),
        ).fetchone()
        assert str(row["state"]) == "announced"

    @pytest.mark.asyncio
    async def test_two_concurrent_replayers_of_one_pending_claim_send_one_envelope(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        """Two independent replayers of the SAME pending claim -- two
        different processes both re-entering the exact boundary a
        crash left behind -- must still send at most one envelope
        overall: the row's own compare-and-swap lock (INFRA-370
        correction 034ca33a P4) serializes the send, never the caller."""

        import asyncio
        import threading

        from hermes_orchestrator.lead_intake import ManualIntakeSignal

        seed_packets(database)
        seed_active_cell(database)
        seat(bindings)
        port = RecordingPort()
        port.crash_before_accept = True
        lane = self.signal(database, bindings, port)

        # Seed the exact boundary a real crash leaves: 'attempted' plus
        # its nudge_claimed event, cmux never having accepted anything.
        with pytest.raises(RuntimeError):
            await lane.send(
                kind=WORK_READY,
                packet_id=WAKE_ID,
                cell_id="cell-demo",
                session_id=SESSION,
                claim_id="claim-1",
            )
        assert port.signals == []

        envelope = f"HERMES_WORK_READY {WAKE_ID}"
        barrier = threading.Barrier(2)
        results: dict[str, object] = {}

        def _replay(name: str) -> None:
            own = Database.open(database.path)
            try:
                own_bindings = CmuxSurfaceBindings(
                    database=own, events=EventStore(own)
                )
                own_lane = ManualIntakeSignal(
                    database=own, bindings=own_bindings, port=port
                )
                barrier.wait(timeout=10)
                results[name] = asyncio.run(
                    own_lane.send(
                        kind=WORK_READY,
                        packet_id=WAKE_ID,
                        cell_id="cell-demo",
                        session_id=SESSION,
                        claim_id="claim-1",
                    )
                )
            except BaseException as error:  # pragma: no cover - surfaced below
                results[name] = error
            finally:
                own.close()

        threads = [
            threading.Thread(target=_replay, args=(name,))
            for name in ("a", "b")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        # Exactly one envelope ever reached cmux; the other caller
        # either converged on that same terminal result or was refused
        # the race -- never a second send.
        assert port.signals == [(LEAD, envelope + "\n")]
        assert len(results) == 2
        for value in results.values():
            if isinstance(value, BaseException):
                assert isinstance(value, IntakeRefused), value
            else:
                assert value == envelope
        row = database.execute(
            "SELECT state, attempts FROM lead_intake_deliveries "
            "WHERE packet_id = ?",
            (WAKE_ID,),
        ).fetchone()
        assert str(row["state"]) == "announced"
        assert int(row["attempts"]) == 1

    @pytest.mark.asyncio
    async def test_original_in_flight_send_blocks_a_concurrent_replay(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        """INFRA-370 correction 5c858a2a P2 (the actual defect): the
        earlier fix (034ca33a P4) serialized replay-vs-replay sends on
        the row's own ``offer_token`` lock, but the ORIGINAL sender
        never took that same lock before its own transport call. While
        the original's ``deliver_intake_envelope`` was genuinely still
        in flight, a replay under the identical claim id saw the
        just-committed ``attempted`` row plus its ``nudge_claimed``
        event, read an empty pane, and (finding the lock unowned)
        raced the original into cmux -- two accepted envelopes for one
        claim. One durable claim must now span the original sender and
        every replay: acquire the SAME lock in the SAME transaction
        that records ``attempted``/``nudge_claimed``, before the first
        transport call."""

        import asyncio
        import threading

        from hermes_orchestrator.lead_intake import ManualIntakeSignal

        seed_packets(database)
        seed_active_cell(database)
        seat(bindings)

        class GatedPort(RecordingPort):
            """Blocks the ORIGINAL sender's transport call strictly
            after the attempted/nudge_claimed commit has already
            landed, until the test releases ``gate``."""

            def __init__(self) -> None:
                super().__init__()
                self.gate = threading.Event()
                self.entered = threading.Event()
                self.transport_calls = 0

            async def deliver_intake_envelope(self, ref, envelope):  # type: ignore[no-untyped-def]
                self.transport_calls += 1
                self.entered.set()
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, self.gate.wait)
                await super().deliver_intake_envelope(ref, envelope)

        port = GatedPort()
        results: dict[str, object] = {}

        def _original() -> None:
            # A ``sqlite3`` connection is thread-affine (INFRA-370's own
            # same-thread guard), so the original sender -- run on a
            # separate OS thread to genuinely overlap the replay below
            # -- opens and uses its OWN connection to the same durable
            # file, exactly like a second process would.
            own = Database.open(database.path)
            try:
                own_bindings = CmuxSurfaceBindings(
                    database=own, events=EventStore(own)
                )
                own_lane = ManualIntakeSignal(
                    database=own, bindings=own_bindings, port=port
                )
                results["original"] = asyncio.run(
                    own_lane.send(
                        kind=WORK_READY,
                        packet_id=WAKE_ID,
                        cell_id="cell-demo",
                        session_id=SESSION,
                        claim_id="claim-1",
                    )
                )
            except BaseException as error:  # pragma: no cover - surfaced below
                results["original"] = error
            finally:
                own.close()

        original_thread = threading.Thread(target=_original)
        original_thread.start()
        assert port.entered.wait(timeout=10)

        # The original sender's attempted/nudge_claimed commit already
        # landed durably; its own transport call is genuinely in
        # flight (blocked on the gate), not merely about to start.
        row = database.execute(
            "SELECT state, attempts FROM lead_intake_deliveries "
            "WHERE packet_id = ?",
            (WAKE_ID,),
        ).fetchone()
        assert str(row["state"]) == "attempted"
        assert int(row["attempts"]) == 1

        lane = self.signal(database, bindings, port)
        with pytest.raises(
            IntakeRefused, match="another replay is already resolving"
        ):
            await lane.send(
                kind=WORK_READY,
                packet_id=WAKE_ID,
                cell_id="cell-demo",
                session_id=SESSION,
                claim_id="claim-1",
            )

        # The replay's refusal never touched the transport: the
        # original's own call is still the only one that ever started.
        assert port.transport_calls == 1
        assert port.signals == []

        port.gate.set()
        original_thread.join(timeout=10)

        envelope = f"HERMES_WORK_READY {WAKE_ID}"
        assert results["original"] == envelope
        assert port.signals == [(LEAD, envelope + "\n")]
        assert port.transport_calls == 1
        row = database.execute(
            "SELECT state, attempts, offer_token FROM "
            "lead_intake_deliveries WHERE packet_id = ?",
            (WAKE_ID,),
        ).fetchone()
        assert str(row["state"]) == "announced"
        assert int(row["attempts"]) == 1
        assert row["offer_token"] is None

    @pytest.mark.asyncio
    async def test_two_concurrent_first_sends_converge_on_one_authoritative_delivery(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        """INFRA-370 correction 29ec193a P2 (the actual defect): the
        first-attempt path read the row OUTSIDE any transaction, then
        ran ``INSERT OR IGNORE`` with a freshly minted delivery_id and
        lock token without checking whether the insert actually
        landed. Two concurrent FIRST calls that both observe no row
        (barrier held open until both have made that pre-read) raced
        past that gap: the winner's INSERT landed, but the loser's
        ``INSERT OR IGNORE`` was a silent no-op and it carried on
        regardless -- appending its own ``nudge_claimed`` event under a
        delivery_id that named no row, and sending a second envelope.
        The fix is a checked compare-and-set: only
        ``cursor.rowcount == 1`` earns the claim event and the
        transport call; the loser discards its identity outright and
        resolves against the authoritative row through the SAME
        pending-claim path a replay already uses."""

        import asyncio
        import threading

        from hermes_orchestrator.lead_intake import ManualIntakeSignal

        seed_packets(database)
        seed_active_cell(database)
        seat(bindings)

        class GatedAlivePort(RecordingPort):
            """Releases both racing callers' liveness check together --
            strictly after each has already made its own pre-read --
            so neither observes the other's write."""

            def __init__(self) -> None:
                super().__init__()
                self.barrier = threading.Barrier(2)

            async def surface_alive(self, ref: CmuxSurfaceRef) -> bool:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(
                    None, lambda: self.barrier.wait(timeout=10)
                )
                return await super().surface_alive(ref)

        port = GatedAlivePort()
        results: dict[str, object] = {}

        def _send(name: str, claim_id: str) -> None:
            own = Database.open(database.path)
            try:
                own_bindings = CmuxSurfaceBindings(
                    database=own, events=EventStore(own)
                )
                own_lane = ManualIntakeSignal(
                    database=own, bindings=own_bindings, port=port
                )
                results[name] = asyncio.run(
                    own_lane.send(
                        kind=WORK_READY,
                        packet_id=WAKE_ID,
                        cell_id="cell-demo",
                        session_id=SESSION,
                        claim_id=claim_id,
                    )
                )
            except BaseException as error:  # pragma: no cover
                results[name] = error
            finally:
                own.close()

        threads = [
            threading.Thread(target=_send, args=("a", "claim-a")),
            threading.Thread(target=_send, args=("b", "claim-b")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        envelope = f"HERMES_WORK_READY {WAKE_ID}"
        # Exactly one envelope ever reached cmux, from exactly one
        # authoritative row, regardless of which caller physically won.
        assert port.signals == [(LEAD, envelope + "\n")]
        assert len(results) == 2
        for value in results.values():
            if isinstance(value, BaseException):
                assert isinstance(value, IntakeRefused), value
            else:
                assert value == envelope
        rows = database.execute(
            "SELECT delivery_id, state, attempts FROM "
            "lead_intake_deliveries WHERE packet_id = ?",
            (WAKE_ID,),
        ).fetchall()
        assert len(rows) == 1
        assert str(rows[0]["state"]) == "announced"
        assert int(rows[0]["attempts"]) == 1
        claim_events = database.execute(
            "SELECT payload_json FROM events WHERE aggregate_type = "
            "'lead_intake_delivery' AND event_type = "
            "'lead_intake.nudge_claimed' AND aggregate_id = ?",
            (str(rows[0]["delivery_id"]),),
        ).fetchall()
        assert len(claim_events) == 1

    @pytest.mark.asyncio
    async def test_advancing_an_existing_row_for_a_new_claim_serializes_the_race(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        """The same checked compare-and-set applies when an EXISTING
        row is advanced for a new claim, never only to the fresh-row
        insert (INFRA-370 correction 29ec193a P2): the UPDATE guards on
        the EXACT prior snapshot it read (state and offer_token), so
        two callers racing to open a new claim on the same
        already-``announced`` row cannot both believe they advanced
        it."""

        import asyncio
        import threading

        from hermes_orchestrator.lead_intake import ManualIntakeSignal

        seed_packets(database)
        seed_active_cell(database)
        seat(bindings)
        setup_port = RecordingPort()
        lane = self.signal(database, bindings, setup_port)

        # Seed an already-``announced`` row from a prior, distinct claim.
        first = await lane.send(
            kind=WORK_READY,
            packet_id=WAKE_ID,
            cell_id="cell-demo",
            session_id=SESSION,
            claim_id="claim-0",
        )
        assert setup_port.signals == [(LEAD, first + "\n")]

        class GatedAlivePort(RecordingPort):
            def __init__(self) -> None:
                super().__init__()
                self.barrier = threading.Barrier(2)
                # Share the exact durable pane state the seeded send
                # already produced, so this port's own bookkeeping
                # (signals/screen) continues from it.
                self.signals = setup_port.signals
                self.screen = setup_port.screen

            async def surface_alive(self, ref: CmuxSurfaceRef) -> bool:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(
                    None, lambda: self.barrier.wait(timeout=10)
                )
                return True

        port = GatedAlivePort()
        before = len(port.signals)
        results: dict[str, object] = {}

        def _send(name: str, claim_id: str) -> None:
            own = Database.open(database.path)
            try:
                own_bindings = CmuxSurfaceBindings(
                    database=own, events=EventStore(own)
                )
                own_lane = ManualIntakeSignal(
                    database=own, bindings=own_bindings, port=port
                )
                results[name] = asyncio.run(
                    own_lane.send(
                        kind=WORK_READY,
                        packet_id=WAKE_ID,
                        cell_id="cell-demo",
                        session_id=SESSION,
                        claim_id=claim_id,
                    )
                )
            except BaseException as error:  # pragma: no cover
                results[name] = error
            finally:
                own.close()

        threads = [
            threading.Thread(target=_send, args=("a", "claim-a")),
            threading.Thread(target=_send, args=("b", "claim-b")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        envelope = first
        assert len(results) == 2
        for value in results.values():
            if isinstance(value, BaseException):
                assert isinstance(value, IntakeRefused), value
            else:
                assert value == envelope
        # Exactly one of the two racing claims actually advanced the
        # row -- never both, and never a duplicate send.
        assert len(port.signals) - before == 1
        row = database.execute(
            "SELECT delivery_id, state, attempts FROM "
            "lead_intake_deliveries WHERE packet_id = ?",
            (WAKE_ID,),
        ).fetchone()
        assert str(row["state"]) == "announced"
        assert int(row["attempts"]) == 2
        claim_ids = [
            json.loads(str(r["payload_json"]))["claim_id"]
            for r in database.execute(
                "SELECT payload_json FROM events WHERE aggregate_type = "
                "'lead_intake_delivery' AND event_type = "
                "'lead_intake.nudge_claimed' AND aggregate_id = ? "
                "ORDER BY sequence",
                (str(row["delivery_id"]),),
            ).fetchall()
        ]
        assert claim_ids[0] == "claim-0"
        assert len(claim_ids) == 2
        assert claim_ids[1] in ("claim-a", "claim-b")


@pytest.mark.asyncio
async def test_the_router_fails_closed_residual_deliveries(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """A non-terminal delivery row whose packet was consumed through
    another path is durable residue: the tick supersedes it against
    the packet ledger so it can never be offered again."""

    seed_active_cell(database)
    seed_assignment(database)
    seat(bindings)
    port = RecordingPort()
    router = LeadIntakeRouter(
        database=database, transport=transport(database, bindings, port)
    )
    assert ASSIGNMENT_ID in await router.tick()  # row becomes 'announced'
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET state = 'acknowledged' "
            "WHERE assignment_id = ?",
            (ASSIGNMENT_ID,),
        )

    await router.tick()

    state = database.scalar(
        "SELECT state FROM lead_intake_deliveries WHERE packet_id = ?",
        (ASSIGNMENT_ID,),
    )
    assert str(state) == "superseded"
    assert LeadIntakePoll(database=database).next_offer(SESSION) is None


def test_runtime_lifecycle_receipts_are_silent_maintenance(
    database: Database,
) -> None:
    """Restart/re-register/replay never changes Fable's next action."""

    seed_active_cell(database)
    operations = ControlOperations(database, events=EventStore(database))
    lifecycle = (
        ("daemon.restarted", "a" * 32),
        ("channel.reregistered", "b" * 32),
        ("channel.replayed", "c" * 32),
    )
    for kind, operation_id in lifecycle:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO control_operations("
                "operation_id, schema_version, kind, project_key, cell_id, "
                "session_id, dedup_key, result_json, reason, state, "
                "created_at, updated_at, acknowledged_at) VALUES "
                "(?, 1, ?, 'demo', 'cell-demo', ?, ? || ':' || ?, "
                "'{\"activation\": {\"git_sha\": \"8ac98e27\"}}', NULL, "
                "'published', ?, ?, NULL)",
                (
                    operation_id,
                    kind,
                    SESSION,
                    kind,
                    SESSION,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
    poll = LeadIntakePoll(database=database)
    assert poll.next_offer(SESSION) is None
    assert poll.next_offer(OTHER_SESSION) is None
    assert set(operations.settle_maintenance_for_session(SESSION)) == {
        operation_id for _, operation_id in lifecycle
    }


def channel_hub_for(database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path):
    """A minimal ChannelHub usable for its synchronous ``_acknowledge``
    only -- no socket is ever started, matching the issue's explicit
    "call the hub's acknowledge function ... " option for exercising
    the real INFRA-238 channel-confirmation code path from here."""

    from hermes_orchestrator.channel_hub import ChannelCapabilities, ChannelHub

    return ChannelHub(
        database=database,
        bindings=bindings,
        capabilities=ChannelCapabilities(
            database=database, state_dir=tmp_path / "channel-state"
        ),
        socket_path=tmp_path / "hub.sock",
    )


class TestChannelConfirmationCoalescesWithTheFallbackOffer:
    """INFRA-238 Part 1: a channel confirmation and the Stop-hook
    fallback offer must converge on exactly one effective intake,
    whichever order they race in."""

    def test_channel_confirmed_packet_is_never_offered_by_the_next_stop_hook_poll(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        seed_active_cell(database)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_terminal_wakes("
                "wake_id, schema_version, project_key, issue_id, cell_id, "
                "session_id, profile_alias, turn_key, kind, reason, "
                "state, created_at) VALUES (?, 1, 'demo', 'ENG-9', "
                "'cell-demo', ?, 'max-a', 'turn-1', 'work_ready', "
                "'runnable now', 'pending', ?)",
                (WAKE_ID, SESSION, NOW.isoformat()),
            )
            # A leased-but-unacknowledged offer -- the exact race the
            # issue calls out: the Stop hook already leased this
            # packet moments before the channel confirmation lands.
            connection.execute(
                "INSERT INTO lead_intake_deliveries("
                "delivery_id, kind, packet_id, cell_id, session_id, "
                "surface_uuid, state, attempts, offer_token, "
                "offered_at, claimed_at, updated_at) VALUES "
                "('leased-row', ?, ?, 'cell-demo', ?, '', 'offered', "
                "0, 'stale-token', ?, ?, ?)",
                (
                    WORK_READY,
                    WAKE_ID,
                    SESSION,
                    NOW.isoformat(),
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
            connection.execute(
                "INSERT INTO channel_events("
                "event_id, kind, packet_id, cell_id, session_id, state, "
                "attempts, created_at, updated_at, published_at) VALUES "
                "('event-1', ?, ?, 'cell-demo', ?, 'published', 1, "
                "?, ?, ?)",
                (
                    WORK_READY,
                    WAKE_ID,
                    SESSION,
                    NOW.isoformat(),
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )

        hub = channel_hub_for(database, bindings, tmp_path)
        result = hub._acknowledge(
            SESSION,
            {
                "event_id": "event-1",
                "packet_id": WAKE_ID,
                "session_id": SESSION,
            },
        )

        assert result["op"] == "ack_ok"
        assert (
            database.scalar(
                "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
                (WAKE_ID,),
            )
            == "delivered"
        )
        # (b): the leased offer row is superseded in the same
        # transaction -- it can never be redeemed after the fact.
        assert (
            database.scalar(
                "SELECT state FROM lead_intake_deliveries "
                "WHERE delivery_id = 'leased-row'",
            )
            == "superseded"
        )
        assert (
            LeadIntakePoll(database=database).acknowledge(
                session_id=SESSION,
                packet_id=WAKE_ID,
                offer_token="stale-token",
            )
            is False
        )
        # (a): the very next Stop-hook poll finds nothing to offer.
        assert LeadIntakePoll(database=database).next_offer(SESSION) is None

    def test_offer_acknowledged_then_a_later_channel_confirm_is_a_no_op(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """The reverse order: the lead's own offer/ack settles the
        packet first; a channel confirmation that arrives afterward
        changes nothing further and never errors."""

        seed_active_cell(database)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_terminal_wakes("
                "wake_id, schema_version, project_key, issue_id, cell_id, "
                "session_id, profile_alias, turn_key, kind, reason, "
                "state, created_at) VALUES (?, 1, 'demo', 'ENG-9', "
                "'cell-demo', ?, 'max-a', 'turn-1', 'work_ready', "
                "'runnable now', 'pending', ?)",
                (WAKE_ID, SESSION, NOW.isoformat()),
            )

        poll = LeadIntakePoll(database=database)
        offer = poll.next_offer(SESSION)
        assert offer is not None and offer.packet_id == WAKE_ID
        assert poll.acknowledge(
            session_id=SESSION,
            packet_id=WAKE_ID,
            offer_token=offer.offer_token,
        )
        assert (
            database.scalar(
                "SELECT state FROM lead_intake_deliveries "
                "WHERE kind = ? AND packet_id = ? AND session_id = ?",
                (WORK_READY, WAKE_ID, SESSION),
            )
            == "delivered"
        )

        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO channel_events("
                "event_id, kind, packet_id, cell_id, session_id, state, "
                "attempts, created_at, updated_at, published_at) VALUES "
                "('event-1', ?, ?, 'cell-demo', ?, 'published', 1, "
                "?, ?, ?)",
                (
                    WORK_READY,
                    WAKE_ID,
                    SESSION,
                    NOW.isoformat(),
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
        hub = channel_hub_for(database, bindings, tmp_path)

        result = hub._acknowledge(
            SESSION,
            {
                "event_id": "event-1",
                "packet_id": WAKE_ID,
                "session_id": SESSION,
            },
        )

        # No error, and the already-delivered delivery row is untouched.
        assert result["op"] == "ack_ok"
        assert (
            database.scalar(
                "SELECT state FROM lead_intake_deliveries "
                "WHERE kind = ? AND packet_id = ? AND session_id = ?",
                (WORK_READY, WAKE_ID, SESSION),
            )
            == "delivered"
        )
        assert poll.next_offer(SESSION) is None

    def test_an_unconfirmed_work_ready_wake_is_still_offered_by_the_poll(
        self, database: Database
    ) -> None:
        """Fallback delivery is preserved: with no channel confirmation
        at all, the poll still offers the pending wake normally."""

        seed_active_cell(database)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_terminal_wakes("
                "wake_id, schema_version, project_key, issue_id, cell_id, "
                "session_id, profile_alias, turn_key, kind, reason, "
                "state, created_at) VALUES (?, 1, 'demo', 'ENG-9', "
                "'cell-demo', ?, 'max-a', 'turn-1', 'work_ready', "
                "'runnable now', 'pending', ?)",
                (WAKE_ID, SESSION, NOW.isoformat()),
            )

        offer = LeadIntakePoll(database=database).next_offer(SESSION)

        assert offer is not None
        assert offer.envelope == f"HERMES_WORK_READY {WAKE_ID}"


def wake_delivered_event_count(database: Database, wake_id: str) -> int:
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'lead_wake.delivered' AND aggregate_id = ?",
            (wake_id,),
        )
    )


def seed_work_ready_wake(database: Database, *, state: str = "pending") -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_terminal_wakes("
            "wake_id, schema_version, project_key, issue_id, cell_id, "
            "session_id, profile_alias, turn_key, kind, reason, "
            "state, created_at) VALUES (?, 1, 'demo', 'ENG-9', "
            "'cell-demo', ?, 'max-a', 'turn-1', 'completed', "
            "'turn completed', ?, ?)",
            (WAKE_ID, SESSION, state, NOW.isoformat()),
        )


class TestFallbackAckConvergesTheSourceWakeAndChannelEvent:
    """INFRA-187: the fallback ``intake-ack`` path must leave the same
    durable state behind as the primary channel-ack path -- the source
    wake settled to ``delivered`` and its ``channel_events`` row
    settled to ``acked`` -- so the two paths never diverge."""

    def _seed_split_channel_event(self, database: Database) -> None:
        # INFRA-291 (Slice C): stale (older than the shared fallback
        # bound), never fresh -- a FRESH ``published`` row is now
        # exactly what ``CHANNEL_IN_FLIGHT_REASON`` holds the fallback
        # off from claiming at all (see
        # ``TestChannelInFlightGatesTheFallbackOffer``). This class
        # exercises the case that gate deliberately still lets through:
        # the channel's own delivery has gone stale, so the fallback
        # wins the claim and must settle the channel event itself.
        stale_published_at = NOW - timedelta(
            seconds=CHANNEL_EVENT_FALLBACK_SECONDS + 1
        )
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO channel_events("
                "event_id, kind, packet_id, cell_id, session_id, state, "
                "attempts, created_at, updated_at, published_at) VALUES "
                "('event-1', ?, ?, 'cell-demo', ?, 'published', 1, "
                "?, ?, ?)",
                (
                    WORK_READY,
                    WAKE_ID,
                    SESSION,
                    NOW.isoformat(),
                    NOW.isoformat(),
                    stale_published_at.isoformat(),
                ),
            )

    def test_acknowledge_settles_the_source_wake_and_channel_event(
        self, database: Database
    ) -> None:
        seed_active_cell(database)
        seed_work_ready_wake(database)
        self._seed_split_channel_event(database)
        poll = LeadIntakePoll(database=database, now=lambda: NOW)

        offer = poll.next_offer(SESSION)
        assert offer is not None and offer.packet_id == WAKE_ID
        accepted = poll.acknowledge(
            session_id=SESSION,
            packet_id=WAKE_ID,
            offer_token=offer.offer_token,
        )

        assert accepted is True
        wake_row = database.execute(
            "SELECT state, delivered_at FROM lead_terminal_wakes "
            "WHERE wake_id = ?",
            (WAKE_ID,),
        ).fetchone()
        assert str(wake_row["state"]) == "delivered"
        assert wake_row["delivered_at"] is not None
        channel_row = database.execute(
            "SELECT state, acked_at FROM channel_events "
            "WHERE event_id = 'event-1'",
        ).fetchone()
        assert str(channel_row["state"]) == "acked"
        assert channel_row["acked_at"] is not None
        assert wake_delivered_event_count(database, WAKE_ID) == 1

    def test_a_duplicate_acknowledge_changes_nothing_and_appends_no_event(
        self, database: Database
    ) -> None:
        seed_active_cell(database)
        seed_work_ready_wake(database)
        self._seed_split_channel_event(database)
        poll = LeadIntakePoll(database=database, now=lambda: NOW)
        offer = poll.next_offer(SESSION)
        assert offer is not None
        assert poll.acknowledge(
            session_id=SESSION,
            packet_id=WAKE_ID,
            offer_token=offer.offer_token,
        )
        wake_after_first = database.execute(
            "SELECT state, delivered_at FROM lead_terminal_wakes "
            "WHERE wake_id = ?",
            (WAKE_ID,),
        ).fetchone()
        channel_after_first = database.execute(
            "SELECT state, acked_at FROM channel_events "
            "WHERE event_id = 'event-1'",
        ).fetchone()

        # The offer token is single-use, so a second acknowledge with the
        # same (now stale) token is refused outright -- the durable
        # exactly-once guarantee this whole handshake rests on.
        repeated = poll.acknowledge(
            session_id=SESSION,
            packet_id=WAKE_ID,
            offer_token=offer.offer_token,
        )

        assert repeated is False
        wake_after_second = database.execute(
            "SELECT state, delivered_at FROM lead_terminal_wakes "
            "WHERE wake_id = ?",
            (WAKE_ID,),
        ).fetchone()
        channel_after_second = database.execute(
            "SELECT state, acked_at FROM channel_events "
            "WHERE event_id = 'event-1'",
        ).fetchone()
        assert tuple(wake_after_second) == tuple(wake_after_first)
        assert tuple(channel_after_second) == tuple(channel_after_first)
        assert wake_delivered_event_count(database, WAKE_ID) == 1


def seed_channel_event(
    database: Database,
    *,
    kind: str,
    packet_id: str,
    session_id: str = SESSION,
    cell_id: str = "cell-demo",
    state: str = "published",
    published_at: datetime | None = NOW,
    event_id: str = "channel-event-1",
) -> None:
    """One durable ``channel_events`` row, mirroring exactly what
    ``ChannelHub.publish`` itself would have written -- either fresh
    (``published_at`` recent) to exercise the in-flight gate, or stale
    (``published_at`` older than ``CHANNEL_EVENT_FALLBACK_SECONDS``) to
    exercise the fallback's own escalation path instead."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_events("
            "event_id, kind, packet_id, cell_id, session_id, state, "
            "attempts, created_at, updated_at, published_at) VALUES "
            "(?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
            (
                event_id,
                kind,
                packet_id,
                cell_id,
                session_id,
                state,
                NOW.isoformat(),
                NOW.isoformat(),
                None if published_at is None else published_at.isoformat(),
            ),
        )


def seed_control_operation(
    database: Database,
    *,
    operation_id: str = OPERATION_ID,
    session_id: str = SESSION,
    state: str = "published",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, cell_id, "
            "session_id, dedup_key, result_json, reason, state, "
            "created_at, updated_at, acknowledged_at) VALUES "
            "(?, 1, 'children.completed', 'demo', 'cell-demo', ?, "
            "'children.completed:' || ?, '{\"issue_id\": \"ENG-9\"}', NULL, "
            "?, ?, ?, NULL)",
            (
                operation_id,
                session_id,
                session_id,
                state,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


# (kind, packet id, seed-source, ack-state-table, ack-state-column)
# used by ``TestChannelInFlightGatesTheFallbackOffer`` to exercise the
# gate identically for assignment, correction, control, and a
# child-refill (``HERMES_WORK_READY``) work wake -- the four kinds
# ``LeadIntakePoll.next_offer`` ever offers.
def _seed_source_for_kind(database: Database, kind: str) -> str:
    if kind == WORK_READY:
        seed_work_ready_wake(database)
        return WAKE_ID
    if kind == "HERMES_CORRECTION_READY":
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_corrections("
                "correction_id, project_key, issue_id, source, repository, "
                "branch, pr_number, reviewed_sha, packets_json, state, "
                "created_at) VALUES (?, 'demo', 'ENG-9', 'codex_review', "
                "'owner/demo', 'feature/x', 7, 'abc', '[]', 'pending', ?)",
                (CORRECTION_ID, NOW.isoformat()),
            )
        return CORRECTION_ID
    if kind == "HERMES_ASSIGNMENT_READY":
        seed_assignment(database)
        return ASSIGNMENT_ID
    if kind == "HERMES_CONTROL_READY":
        seed_control_operation(database)
        return OPERATION_ID
    raise AssertionError(f"unhandled kind: {kind}")


class TestChannelInFlightGatesTheFallbackOffer:
    """INFRA-291 (Slice C): a live, unexpired ``channel_events`` row
    for the exact same source event holds the Stop-hook fallback off
    entirely -- ``allow``/``channel_in_flight``, never a ``block``
    offer for the event the dedicated channel already owns."""

    @pytest.mark.parametrize(
        "kind",
        [
            WORK_READY,
            "HERMES_CORRECTION_READY",
            "HERMES_ASSIGNMENT_READY",
            "HERMES_CONTROL_READY",
        ],
    )
    def test_in_flight_channel_event_blocks_the_fallback_without_claiming(
        self,
        database: Database,
        kind: str,
    ) -> None:
        seed_active_cell(database)
        packet_id = _seed_source_for_kind(database, kind)
        seed_channel_event(
            database, kind=kind, packet_id=packet_id, published_at=NOW
        )
        poll = LeadIntakePoll(database=database, now=lambda: NOW)

        result = poll.next_offer(SESSION)

        assert isinstance(result, IntakeNoOffer)
        assert result.reason == CHANNEL_IN_FLIGHT_REASON
        assert result.close_reason is None
        assert result.pending_count == 1
        # The fallback must not even claim the row while the channel
        # owns it -- no ``lead_intake_deliveries`` row exists at all,
        # not merely one left unoffered.
        assert delivery_rows(database) == []

    @pytest.mark.parametrize(
        "kind",
        [WORK_READY, "HERMES_ASSIGNMENT_READY", "HERMES_CONTROL_READY"],
    )
    def test_channel_ack_settles_the_source_and_the_next_poll_offers_nothing(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
        kind: str,
    ) -> None:
        """Exercised for work/assignment/control only -- the three
        kinds whose OWN ledger (``lead_terminal_wakes``,
        ``lead_assignments``, ``control_operations``) the channel's
        ack itself settles to a non-``pending``/``published`` state, so
        a re-poll's candidate query no longer matches it at all. A
        correction's OWN resolution (``LeadCorrections.confirm_fetch``,
        in ``lead_outbox.py``) is a separate, later step the lead takes
        after reading the packet -- neither the channel's ack nor the
        fallback's ever touches ``lead_corrections.state`` -- so it is
        deliberately excluded here; that dedup instead rests entirely
        on the ``lead_intake_deliveries`` row's own terminal state,
        which only exists once something has actually claimed it."""

        seed_active_cell(database)
        packet_id = _seed_source_for_kind(database, kind)
        seed_channel_event(
            database, kind=kind, packet_id=packet_id, published_at=NOW
        )
        poll = LeadIntakePoll(database=database, now=lambda: NOW)
        blocked = poll.next_offer(SESSION)
        assert isinstance(blocked, IntakeNoOffer)
        assert blocked.reason == CHANNEL_IN_FLIGHT_REASON

        # The channel's own ack settles the source; the very next poll
        # (drawing from durable state, no memory of the refusal above)
        # finds nothing left to offer.
        hub = channel_hub_for(database, bindings, tmp_path)
        ack = hub._acknowledge(
            SESSION,
            {
                "event_id": "channel-event-1",
                "packet_id": packet_id,
                "session_id": SESSION,
            },
        )
        assert ack["op"] == "ack_ok"

        assert poll.next_offer(SESSION) is None
        assert delivery_rows(database) == []

    def test_no_channel_event_at_all_still_falls_back_normally(
        self, database: Database
    ) -> None:
        """The documented caveat: a source published while no channel
        event was ever created for it (e.g. it was announced before
        any channel registered) is not "in flight" -- the channel will
        never carry it until a replay, so the fallback still offers it
        exactly as before."""

        seed_active_cell(database)
        seed_work_ready_wake(database)

        offer = LeadIntakePoll(database=database, now=lambda: NOW).next_offer(
            SESSION
        )

        assert offer is not None
        assert offer.packet_id == WAKE_ID

    def test_a_pending_unset_channel_event_does_not_block_the_fallback(
        self, database: Database
    ) -> None:
        """A ``channel_events`` row that was written but never actually
        sent (``state = 'pending'`` -- no live writer was connected
        when ``publish()`` ran) has not put anything "in flight" from
        the sidecar's perspective either; the fallback may still act."""

        seed_active_cell(database)
        seed_work_ready_wake(database)
        seed_channel_event(
            database, kind=WORK_READY, packet_id=WAKE_ID, state="pending"
        )

        offer = LeadIntakePoll(database=database, now=lambda: NOW).next_offer(
            SESSION
        )

        assert offer is not None
        assert offer.packet_id == WAKE_ID


class TestStaleChannelEventStillFallsBackOnce:
    """A ``channel_events`` row that has gone stale beyond the SAME
    bound (``CHANNEL_EVENT_FALLBACK_SECONDS``) the daemon-side stalled
    fallback uses is no longer "the channel's to deliver" -- the
    Stop-hook fallback offers it exactly once, and re-polling before
    that lease expires never starts a second, competing lease (no
    repeated-offer loop)."""

    def test_stale_event_is_offered_once_and_a_duplicate_poll_does_not_repeat(
        self, database: Database
    ) -> None:
        seed_active_cell(database)
        seed_work_ready_wake(database)
        stale_published_at = NOW - timedelta(
            seconds=CHANNEL_EVENT_FALLBACK_SECONDS + 1
        )
        seed_channel_event(
            database,
            kind=WORK_READY,
            packet_id=WAKE_ID,
            published_at=stale_published_at,
        )
        poll = LeadIntakePoll(database=database, now=lambda: NOW)

        first = poll.next_offer(SESSION)
        assert first is not None
        assert first.packet_id == WAKE_ID

        # A duplicate poll before the offer's own lease expires never
        # grants a second, competing lease -- and the durable row keeps
        # exactly the first offer's token, proving no repeated-offer
        # loop occurred underneath.
        second = poll.next_offer(SESSION)
        assert second is None
        row = database.execute(
            "SELECT offer_token FROM lead_intake_deliveries "
            "WHERE kind = ? AND packet_id = ? AND session_id = ?",
            (WORK_READY, WAKE_ID, SESSION),
        ).fetchone()
        assert str(row["offer_token"]) == first.offer_token


class TestFallbackAckSettlesAStillLiveChannelEvent:
    """INFRA-291 (Slice C): the explicit reverse of ``ChannelHub.
    _acknowledge``'s own supersede -- once the Stop-hook fallback wins
    a stale channel event and the lead acknowledges it, the matching
    ``channel_events`` row is itself settled in the SAME transaction,
    so a later channel-side ack attempt for that exact event is a
    no-op: no second ACK is ever recorded, either direction."""

    def test_fallback_ack_settles_the_channel_event_and_a_later_channel_ack_is_a_no_op(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        seed_active_cell(database)
        seed_work_ready_wake(database)
        stale_published_at = NOW - timedelta(
            seconds=CHANNEL_EVENT_FALLBACK_SECONDS + 1
        )
        seed_channel_event(
            database,
            kind=WORK_READY,
            packet_id=WAKE_ID,
            published_at=stale_published_at,
        )
        poll = LeadIntakePoll(database=database, now=lambda: NOW)

        offer = poll.next_offer(SESSION)
        assert offer is not None and offer.packet_id == WAKE_ID
        assert poll.acknowledge(
            session_id=SESSION,
            packet_id=WAKE_ID,
            offer_token=offer.offer_token,
        )

        settled = database.execute(
            "SELECT state, acked_at FROM channel_events "
            "WHERE event_id = 'channel-event-1'"
        ).fetchone()
        assert str(settled["state"]) == "acked"
        assert settled["acked_at"] is not None

        # A later replay would only ever re-send a row still
        # ``pending``/``published`` (``ChannelHub._replay``'s own
        # query) -- this row no longer qualifies, so it is never
        # handed back to a reconnecting sidecar. A genuine sidecar ack
        # attempt for it now (simulating exactly such a stale replay)
        # is refused outright: no second ACK is recorded.
        hub = channel_hub_for(database, bindings, tmp_path)
        late_ack = hub._acknowledge(
            SESSION,
            {
                "event_id": "channel-event-1",
                "packet_id": WAKE_ID,
                "session_id": SESSION,
            },
        )
        assert late_ack["op"] == "ack_refused"
        unchanged = database.execute(
            "SELECT state, acked_at FROM channel_events "
            "WHERE event_id = 'channel-event-1'"
        ).fetchone()
        assert tuple(unchanged) == tuple(settled)

    def test_channel_ack_then_a_late_fallback_ack_is_superseded_not_double_settled(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
    ) -> None:
        """The reverse race for a non-work-ready kind: the fallback
        already leased the offer (a stale channel event let it win),
        but before the lead acknowledges, the channel itself confirms
        first. The lease is superseded and the late fallback ack is
        refused -- never a double settlement."""

        seed_active_cell(database)
        seed_assignment(database)
        stale_published_at = NOW - timedelta(
            seconds=CHANNEL_EVENT_FALLBACK_SECONDS + 1
        )
        seed_channel_event(
            database,
            kind="HERMES_ASSIGNMENT_READY",
            packet_id=ASSIGNMENT_ID,
            published_at=stale_published_at,
        )
        poll = LeadIntakePoll(database=database, now=lambda: NOW)

        offer = poll.next_offer(SESSION)
        assert offer is not None and offer.packet_id == ASSIGNMENT_ID

        hub = channel_hub_for(database, bindings, tmp_path)
        ack = hub._acknowledge(
            SESSION,
            {
                "event_id": "channel-event-1",
                "packet_id": ASSIGNMENT_ID,
                "session_id": SESSION,
            },
        )
        assert ack["op"] == "ack_ok"
        assert (
            str(
                database.scalar(
                    "SELECT state FROM lead_assignments "
                    "WHERE assignment_id = ?",
                    (ASSIGNMENT_ID,),
                )
            )
            == "acknowledged"
        )
        superseded = database.scalar(
            "SELECT state FROM lead_intake_deliveries "
            "WHERE kind = ? AND packet_id = ? AND session_id = ?",
            ("HERMES_ASSIGNMENT_READY", ASSIGNMENT_ID, SESSION),
        )
        assert str(superseded) == "superseded"

        late_fallback_ack = poll.acknowledge(
            session_id=SESSION,
            packet_id=ASSIGNMENT_ID,
            offer_token=offer.offer_token,
        )
        assert late_fallback_ack is False
        assert (
            str(
                database.scalar(
                    "SELECT state FROM lead_assignments "
                    "WHERE assignment_id = ?",
                    (ASSIGNMENT_ID,),
                )
            )
            == "acknowledged"
        )
        assert poll.next_offer(SESSION) is None


def test_no_work_at_all_returns_none(database: Database) -> None:
    """The ordinary allow case: an active cell/channel with genuinely
    nothing pending or claimable returns bare ``None``, never a typed
    refusal."""

    seed_active_cell(database)

    assert LeadIntakePoll(database=database, now=lambda: NOW).next_offer(
        SESSION
    ) is None


class TestReconcileSplitDeliveries:
    """INFRA-187: rows split before the fix -- the delivery already
    ``delivered`` but the source wake still ``pending`` and/or its
    channel event still ``published`` -- are healed by the very next
    Stop-hook poll, with no new command and no polling loop."""

    def _seed_split_row(self, database: Database) -> None:
        seed_active_cell(database)
        seed_work_ready_wake(database)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_intake_deliveries("
                "delivery_id, kind, packet_id, cell_id, session_id, "
                "surface_uuid, state, attempts, claimed_at, updated_at, "
                "delivered_at) VALUES ('split-row', ?, ?, 'cell-demo', "
                "?, '', 'delivered', 1, ?, ?, ?)",
                (
                    WORK_READY,
                    WAKE_ID,
                    SESSION,
                    NOW.isoformat(),
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
            connection.execute(
                "INSERT INTO channel_events("
                "event_id, kind, packet_id, cell_id, session_id, state, "
                "attempts, created_at, updated_at, published_at) VALUES "
                "('event-1', ?, ?, 'cell-demo', ?, 'published', 1, "
                "?, ?, ?)",
                (
                    WORK_READY,
                    WAKE_ID,
                    SESSION,
                    NOW.isoformat(),
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )

    def test_reconcile_heals_a_delivery_split_before_the_fix(
        self, database: Database
    ) -> None:
        self._seed_split_row(database)
        poll = LeadIntakePoll(database=database, now=lambda: NOW)

        healed = poll.reconcile_split_deliveries(SESSION)

        assert healed == 1
        assert (
            database.scalar(
                "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
                (WAKE_ID,),
            )
            == "delivered"
        )
        assert (
            database.scalar(
                "SELECT state FROM channel_events WHERE event_id = 'event-1'"
            )
            == "acked"
        )
        assert wake_delivered_event_count(database, WAKE_ID) == 1

        # Idempotent: a second pass over already-converged state heals
        # nothing further and appends no second event.
        assert poll.reconcile_split_deliveries(SESSION) == 0
        assert wake_delivered_event_count(database, WAKE_ID) == 1

    def test_the_next_stop_hook_poll_heals_the_split_with_no_new_command(
        self, database: Database
    ) -> None:
        self._seed_split_row(database)
        poll = LeadIntakePoll(database=database, now=lambda: NOW)

        # The split delivery is already 'delivered', so it is never
        # re-offered -- the poll just needs to leave durable state
        # converged as a side effect of being asked at all.
        assert poll.next_offer(SESSION) is None

        assert (
            database.scalar(
                "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
                (WAKE_ID,),
            )
            == "delivered"
        )
        assert (
            database.scalar(
                "SELECT state FROM channel_events WHERE event_id = 'event-1'"
            )
            == "acked"
        )


@pytest.mark.asyncio
class TestChannelGatedClaims:
    """Reviewer correction (packet 5): every automatic intake claim or
    takeover -- correction, work, assignment, and control alike --
    requires the exact active channel, checked in the SAME transaction
    as the claim. Exercised here through the REAL production
    router/transport wiring (``LeadIntakeRouter`` -> a
    ``LeadIntakeTransport`` built with no override, exactly as
    ``runtime.py`` assembles them) and the REAL default channel-status
    reader -- never the permissive fake this module's other,
    pre-existing tests use for unrelated announcement mechanics.
    """

    def _seed_all_four_kinds(self, database: Database) -> None:
        seed_packets(database)  # HERMES_WORK_READY + HERMES_CORRECTION_READY
        seed_assignment(database)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO control_operations("
                "operation_id, schema_version, kind, project_key, cell_id, "
                "session_id, dedup_key, result_json, reason, state, "
                "created_at, updated_at, acknowledged_at) VALUES "
                "(?, 1, 'children.completed', 'demo', 'cell-demo', ?, "
                "'children.completed:' || ?, '{\"issue_id\": \"ENG-9\"}', "
                "NULL, 'published', ?, ?, NULL)",
                (OPERATION_ID, SESSION, SESSION, NOW.isoformat(), NOW.isoformat()),
            )

    async def test_no_channel_yields_no_claim_or_announcement_for_any_kind(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        seed_active_cell(database, register_channel=False)
        self._seed_all_four_kinds(database)
        seat(bindings)
        port = RecordingPort()
        production_transport = LeadIntakeTransport(
            database=database, bindings=bindings, port=port
        )
        router = LeadIntakeRouter(database=database, transport=production_transport)

        announced = await router.tick()

        assert announced == ()
        assert delivery_rows(database) == []
        assert port.statuses == []
        assert port.notifications == []

    async def test_a_closed_channel_also_yields_no_claim_or_announcement(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        seed_active_cell(database, register_channel=False)
        seed_channel_registration(
            database, state="closed", close_reason="hub_stopped"
        )
        self._seed_all_four_kinds(database)
        seat(bindings)
        port = RecordingPort()
        production_transport = LeadIntakeTransport(
            database=database, bindings=bindings, port=port
        )
        router = LeadIntakeRouter(database=database, transport=production_transport)

        announced = await router.tick()

        assert announced == ()
        assert delivery_rows(database) == []
        assert port.statuses == []
        assert port.notifications == []

    async def test_reconnecting_the_exact_channel_permits_one_claim_publication_and_settlement(  # noqa: E501
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        seed_active_cell(database, register_channel=False)
        self._seed_all_four_kinds(database)
        seat(bindings)
        port = RecordingPort()
        production_transport = LeadIntakeTransport(
            database=database, bindings=bindings, port=port
        )
        router = LeadIntakeRouter(database=database, transport=production_transport)

        assert await router.tick() == ()
        assert delivery_rows(database) == []

        # The exact channel reconnects.
        seed_channel_registration(database)

        announced = await router.tick()
        assert sorted(announced) == sorted(
            [CORRECTION_ID, WAKE_ID, ASSIGNMENT_ID, OPERATION_ID]
        )
        # Idempotent: nothing left to (re-)claim on a later pass.
        assert await router.tick() == ()

        # Semantic fetch/ACK: the lead-owned poll drains each envelope,
        # and its coupled settlement (assignment/control ledger, or
        # the wake plus its channel event) lands together with the
        # delivery row's own compare-and-swap.
        poll = LeadIntakePoll(database=database)
        drained: list[str] = []
        for _ in range(4):
            offer = poll.next_offer(SESSION)
            assert offer is not None
            assert poll.acknowledge(
                session_id=SESSION,
                packet_id=offer.packet_id,
                offer_token=offer.offer_token,
            )
            drained.append(offer.packet_id)
        assert sorted(drained) == sorted(
            [CORRECTION_ID, WAKE_ID, ASSIGNMENT_ID, OPERATION_ID]
        )
        assert poll.next_offer(SESSION) is None

        assert (
            str(
                database.scalar(
                    "SELECT state FROM lead_assignments "
                    "WHERE assignment_id = ?",
                    (ASSIGNMENT_ID,),
                )
            )
            == "acknowledged"
        )
        assert (
            str(
                database.scalar(
                    "SELECT state FROM control_operations "
                    "WHERE operation_id = ?",
                    (OPERATION_ID,),
                )
            )
            == "acknowledged"
        )
        assert (
            str(
                database.scalar(
                    "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
                    (WAKE_ID,),
                )
            )
            == "delivered"
        )
        assert (
            str(
                database.scalar(
                    "SELECT state FROM lead_corrections "
                    "WHERE correction_id = ?",
                    (CORRECTION_ID,),
                )
            )
            == "pending"
        )

    async def test_interleaved_closure_before_claim_yields_no_claim(
        self, database: Database, bindings: CmuxSurfaceBindings
    ) -> None:
        """The channel is genuinely active when ``deliver`` starts --
        it closes deterministically right as the claim's own
        transaction would otherwise take it, simulating the exact
        window between an ordinary read and the claim CAS. The claim
        gate, checked on the SAME connection inside that transaction,
        catches it: no delivery row is created."""

        seed_active_cell(database)  # an active channel registration by default
        seed_packets(database)
        seat(bindings)
        port = RecordingPort()

        def close_then_read(
            connection: object, *, cell_id: str, session_id: str
        ) -> ChannelRegistrationStatus:
            connection.execute(  # type: ignore[attr-defined]
                "UPDATE channel_registrations SET state = 'closed', "
                "closed_at = ?, close_reason = 'disconnected' "
                "WHERE session_id = ? AND state = 'active'",
                (NOW.isoformat(), session_id),
            )
            return channel_registration_status(
                connection, cell_id=cell_id, session_id=session_id  # type: ignore[arg-type]
            )

        production_transport = LeadIntakeTransport(
            database=database,
            bindings=bindings,
            port=port,
            channel_status=close_then_read,
        )

        outcome = await production_transport.deliver(**DELIVER_KWARGS)

        assert outcome.status == "pending"
        assert outcome.reason == CHANNEL_NOT_REGISTERED_REASON
        assert delivery_rows(database) == []
        assert port.statuses == []
        assert port.notifications == []


# ---------------------------------------------------------------------------
# INFRA-294: the fallback (Stop-hook poll) ACK of a composed target
# activates it -- ``LeadIntakePoll.acknowledge`` runs the identical
# ACK-gated activation ``ChannelHub._acknowledge`` runs, inside the same
# delivery-CAS transaction.
# ---------------------------------------------------------------------------

FALLBACK_COMPOSED_ISSUE = "INFRA-177"
FALLBACK_COMPOSED_PACKAGE = (
    "9f6f0c47f4a0e9dcbb2e6cdb0e9c5eeb5e4b2a8f0f3f7a9c1c9d0a4c9f0e6b71"
)
# Sol correction 5f7de24f packet 2: a distinct immutable package
# snapshot used by the seat-drift regression tests below to prove a
# CHANGED (not merely removed) package binding is refused too.
OTHER_FALLBACK_COMPOSED_PACKAGE = (
    "ec83679a3a9a0848fd15e8a88d10d006aa0055e90d86b01b159ffec40518515d"
)


class _FakeGit:
    """The worktree primitives ``prepare_issue_worktree`` needs -- copied
    from ``test_issue_target_transition.py`` (INFRA-294) rather than
    imported, per that module's own seeding-shape note."""

    def __init__(self) -> None:
        self.registered: list[str] = []
        self.created: list[tuple[Path, str, str]] = []
        self.branches: dict[str, str] = {}

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]:
        return tuple(self.registered)

    def branch(self, path: Path) -> str | None:
        return self.branches.get(str(path.resolve()))

    def local_branch_exists(self, repo_path: Path, branch: str) -> bool:
        return False

    def fetch(self, repo_path: Path, remote: str, branch: str) -> None:
        pass

    def worktree_add_new_branch(
        self, repo_path: Path, path: Path, branch: str, start_point: str
    ) -> None:
        self.created.append((path, branch, start_point))
        path.mkdir(parents=True, exist_ok=True)
        self.registered.append(str(path.resolve()))
        self.branches[str(path.resolve())] = branch

    def worktree_add_branch(self, repo_path: Path, path: Path, branch: str) -> None:
        raise AssertionError("no local branch exists in these tests")


def seed_fallback_composable_target(
    database: Database, *, issue_id: str = FALLBACK_COMPOSED_ISSUE
) -> None:
    """A queued admitted issue plus an active development profile
    lease, worker binding, and bound package -- everything
    ``compose_issue_target`` needs on top of ``seed_active_cell``'s
    ``project_cells`` row (INFRA-294; mirrors the seeding shape in
    ``test_issue_target_transition.py``, adapted to this module's own
    cell/profile ('cell-demo'/'max-a') and ``SESSION``)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at) "
            "VALUES (?, 'demo', 2, 'queued', ?, 1, 0, ?, ?)",
            (issue_id, f"instr-{issue_id}", NOW.isoformat(), NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO profile_leases("
            "profile_alias, project_key, state, lane_role, acquired_at) "
            "VALUES ('max-a', 'demo', 'active', 'development', ?)",
            (NOW.isoformat(),),
        )
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "state, bound_at) VALUES ('binding-1', 'cell-demo', 1, ?, "
            "'max-a', 'active', ?)",
            (SESSION, NOW.isoformat()),
        )
        connection.execute(
            "INSERT OR IGNORE INTO role_package_snapshots("
            "content_hash, package_id, role, canonical_json, created_at) "
            "VALUES (?, 'project-implementer-v1', 'implementer', '{}', ?)",
            (FALLBACK_COMPOSED_PACKAGE, NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at) VALUES "
            "('cell-demo', 1, ?, ?)",
            (FALLBACK_COMPOSED_PACKAGE, NOW.isoformat()),
        )


def compose_fallback_target(
    database: Database,
    *,
    events: EventStore,
    repo: Path,
    issue_id: str = FALLBACK_COMPOSED_ISSUE,
    instruction: str = "compose a fallback target",
) -> object:
    assignments = LeadAssignments(database, events=events)
    leases = WorktreeLeases(database, events)
    return compose_issue_target(
        database,
        events=events,
        assignments=assignments,
        leases=leases,
        git=_FakeGit(),
        issue_id=issue_id,
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        instruction=instruction,
        known_projects={"demo"},
        repo_path=repo,
        slot_limit=6,
    )


def _issue_state(database: Database, issue_id: str) -> str:
    return str(
        database.scalar(
            "SELECT state FROM admitted_issues WHERE issue_id = ?", (issue_id,)
        )
    )


def _assignment_state(database: Database, assignment_id: str) -> str:
    return str(
        database.scalar(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (assignment_id,),
        )
    )


def _delivery_row(
    database: Database, *, packet_id: str, session_id: str = SESSION
) -> object:
    return database.execute(
        "SELECT state, offer_token FROM lead_intake_deliveries "
        "WHERE packet_id = ? AND session_id = ?",
        (packet_id, session_id),
    ).fetchone()


def _issue_started_count(database: Database, issue_id: str) -> int:
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'issue.started' AND aggregate_id = ?",
            (issue_id,),
        )
    )


def _in_development_effect_count(database: Database, effect_id: str) -> int:
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM external_effects WHERE effect_id = ?",
            (effect_id,),
        )
    )


# ---------------------------------------------------------------------------
# Sol correction 5f7de24f packet 2: ``acknowledge_target_in`` re-proves the
# exact composed identity -- the seat's package binding, its worker
# binding's live generation/session, and the issue's own admitted-or-in-
# development lifecycle -- INSIDE the receipt transaction, on the caller's
# own connection. Each pair below drives the database into exactly one of
# those drifted shapes after ``compose_issue_target`` published the packet,
# and back again, so the fallback ACK regression and its recovery can share
# one test body -- mirroring ``test_channel_hub.py``'s channel-path cases.
# ---------------------------------------------------------------------------


def _break_package_binding_removed(database: Database, composed: object) -> None:
    with database.transaction() as connection:
        connection.execute(
            "DELETE FROM seat_package_bindings "
            "WHERE seat_id = 'cell-demo' AND generation = 1"
        )


def _restore_package_binding_removed(database: Database, composed: object) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at) VALUES "
            "('cell-demo', 1, ?, ?)",
            (FALLBACK_COMPOSED_PACKAGE, NOW.isoformat()),
        )


def _break_package_binding_changed(database: Database, composed: object) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO role_package_snapshots("
            "content_hash, package_id, role, canonical_json, created_at) "
            "VALUES (?, 'project-implementer-v1', 'implementer', '{}', ?)",
            (OTHER_FALLBACK_COMPOSED_PACKAGE, NOW.isoformat()),
        )
        connection.execute(
            "UPDATE seat_package_bindings SET content_hash = ? "
            "WHERE seat_id = 'cell-demo' AND generation = 1",
            (OTHER_FALLBACK_COMPOSED_PACKAGE,),
        )


def _restore_package_binding_changed(database: Database, composed: object) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE seat_package_bindings SET content_hash = ? "
            "WHERE seat_id = 'cell-demo' AND generation = 1",
            (FALLBACK_COMPOSED_PACKAGE,),
        )


def _break_worker_binding_retired(database: Database, composed: object) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired', retired_at = ? "
            "WHERE cell_id = 'cell-demo' AND generation = 1",
            (NOW.isoformat(),),
        )


def _restore_worker_binding_retired(database: Database, composed: object) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'active', retired_at = NULL, "
            "retired_reason = NULL WHERE cell_id = 'cell-demo' AND generation = 1"
        )


def _break_worker_binding_rotated(database: Database, composed: object) -> None:
    """Retire generation 1 (the ORIGINAL session's binding) and seat a
    NEW active generation 2 naming a DIFFERENT session -- a genuine
    rotation, never a mere retirement. Generation 2 is bound to the
    SAME package, so only the seat's session identity differs -- the
    original session's ACK must still be refused."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired', retired_at = ? "
            "WHERE cell_id = 'cell-demo' AND generation = 1",
            (NOW.isoformat(),),
        )
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "state, bound_at) VALUES ('binding-2', 'cell-demo', 2, ?, "
            "'max-a', 'active', ?)",
            (OTHER_SESSION, NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at) VALUES "
            "('cell-demo', 2, ?, ?)",
            (FALLBACK_COMPOSED_PACKAGE, NOW.isoformat()),
        )


def _restore_worker_binding_rotated(database: Database, composed: object) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired', retired_at = ? "
            "WHERE cell_id = 'cell-demo' AND generation = 2",
            (NOW.isoformat(),),
        )
        connection.execute(
            "UPDATE worker_bindings SET state = 'active', retired_at = NULL "
            "WHERE cell_id = 'cell-demo' AND generation = 1"
        )


def _break_worker_binding_regenerated_same_session(
    database: Database, composed: object
) -> None:
    """Retire generation 1 and seat a NEW active generation 2 for the
    SAME session and the SAME package -- the seat relaunched (or was
    re-seated) without changing session identity or package at all.
    The packet's frozen ``seat_generation`` (1, from compose time) no
    longer equals the cell's live generation (2), so the ACK must
    still be refused purely on the generation mismatch -- session and
    package alone are not a sufficient proof of identity."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired', retired_at = ? "
            "WHERE cell_id = 'cell-demo' AND generation = 1",
            (NOW.isoformat(),),
        )
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "state, bound_at) VALUES ('binding-2', 'cell-demo', 2, ?, "
            "'max-a', 'active', ?)",
            (SESSION, NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at) VALUES "
            "('cell-demo', 2, ?, ?)",
            (FALLBACK_COMPOSED_PACKAGE, NOW.isoformat()),
        )


def _break_issue_done(database: Database, composed: object) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = ?",
            (FALLBACK_COMPOSED_ISSUE,),
        )


def _break_issue_review(database: Database, composed: object) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'review' WHERE issue_id = ?",
            (FALLBACK_COMPOSED_ISSUE,),
        )


def _restore_issue_queued(database: Database, composed: object) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'queued' WHERE issue_id = ?",
            (FALLBACK_COMPOSED_ISSUE,),
        )


def _break_in_development_lease_reclaiming(
    database: Database, composed: object
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'in_development' "
            "WHERE issue_id = ?",
            (FALLBACK_COMPOSED_ISSUE,),
        )
        connection.execute(
            "UPDATE worktree_leases SET state = 'reclaiming' WHERE lease_id = ?",
            (composed.lease.lease_id,),
        )


def _break_in_development_lease_reclaimed(
    database: Database, composed: object
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'in_development' "
            "WHERE issue_id = ?",
            (FALLBACK_COMPOSED_ISSUE,),
        )
        connection.execute(
            "UPDATE worktree_leases SET state = 'reclaimed' WHERE lease_id = ?",
            (composed.lease.lease_id,),
        )


def _restore_lease_active(database: Database, composed: object) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state = 'active' WHERE lease_id = ?",
            (composed.lease.lease_id,),
        )


@pytest.mark.parametrize(
    ("break_state", "restore_state"),
    [
        pytest.param(
            _break_package_binding_removed,
            _restore_package_binding_removed,
            id="package_binding_removed",
        ),
        pytest.param(
            _break_package_binding_changed,
            _restore_package_binding_changed,
            id="package_binding_changed",
        ),
        pytest.param(
            _break_worker_binding_retired,
            _restore_worker_binding_retired,
            id="worker_binding_retired",
        ),
        pytest.param(
            _break_worker_binding_rotated,
            _restore_worker_binding_rotated,
            id="worker_binding_rotated",
        ),
    ],
)
def test_fallback_ack_of_a_composed_target_refuses_on_stale_seat_or_issue_state(
    database: Database,
    tmp_path: Path,
    break_state: object,
    restore_state: object,
) -> None:
    """Sol correction 5f7de24f packet 2: every predicate
    ``acknowledge_target_in`` re-proves inside the receipt transaction
    -- the seat's package binding and its worker binding's live
    generation/session -- refuses the fallback ACK with zero writes
    when it drifts after ``compose_issue_target`` published the
    packet, and a subsequent ACK converges exactly once once the
    exact composed state is restored.

    INFRA-493: a drifted ISSUE state (``done``, ``review``, ...) is
    NOT parametrized here any more -- unlike a stale seat/package
    proof (always transiently recoverable), the issue's own state
    leaving admitted-or-in-development is TERMINAL for this composed
    target and now retires the offer instead of leaving it retryable.
    See ``test_fallback_ack_of_a_composed_target_retires_the_offer_
    when_the_issue_has_settled`` below for that shape."""

    events = EventStore(database)
    seed_active_cell(database)
    seed_fallback_composable_target(database)
    repo = tmp_path / "project"
    repo.mkdir()
    composed = compose_fallback_target(database, events=events, repo=repo)
    assignment_id = composed.assignment.assignment_id
    effect_id = f"linear:{FALLBACK_COMPOSED_ISSUE}:in-development:{assignment_id}"

    break_state(database, composed)
    issue_state_before_ack = _issue_state(database, FALLBACK_COMPOSED_ISSUE)

    projected: list[tuple[str, str]] = []

    def projector(issue_id: str, activation_key: str) -> None:
        projected.append((issue_id, activation_key))

    poll = LeadIntakePoll(database=database, target_projector=projector)
    offer = poll.next_offer(SESSION)
    assert offer is not None
    assert offer.packet_id == assignment_id

    with pytest.raises(TargetActivationRefused):
        poll.acknowledge(
            session_id=SESSION,
            packet_id=assignment_id,
            offer_token=offer.offer_token,
        )

    delivery = _delivery_row(database, packet_id=assignment_id)
    assert delivery is not None
    assert str(delivery["state"]) == "offered"
    assert str(delivery["offer_token"]) == offer.offer_token
    assert _assignment_state(database, assignment_id) == "published"
    assert _issue_state(database, FALLBACK_COMPOSED_ISSUE) == issue_state_before_ack
    assert _issue_started_count(database, FALLBACK_COMPOSED_ISSUE) == 0
    assert _in_development_effect_count(database, effect_id) == 0
    assert projected == []

    restore_state(database, composed)

    assert poll.acknowledge(
        session_id=SESSION, packet_id=assignment_id, offer_token=offer.offer_token
    )

    assert _assignment_state(database, assignment_id) == "acknowledged"
    assert _issue_state(database, FALLBACK_COMPOSED_ISSUE) == "in_development"
    assert _issue_started_count(database, FALLBACK_COMPOSED_ISSUE) == 1
    assert _in_development_effect_count(database, effect_id) == 1
    delivered = _delivery_row(database, packet_id=assignment_id)
    assert delivered is not None
    assert str(delivered["state"]) == "delivered"
    assert projected == [(FALLBACK_COMPOSED_ISSUE, assignment_id)]


@pytest.mark.parametrize(
    "break_state",
    [
        pytest.param(_break_issue_done, id="issue_moved_to_done"),
    ],
)
def test_fallback_ack_of_a_composed_target_retires_the_offer_when_the_issue_has_settled(
    database: Database,
    tmp_path: Path,
    break_state: object,
) -> None:
    """INFRA-493: an issue that reached ``done``/``cancelled`` (or
    whose ``admitted_issues`` row is gone outright) by SOME OTHER route
    is settled FOR GOOD -- nothing will ever run
    ``terminal_ownership.settle_issue_ownership_in`` for it again, so
    the refused fallback ACK retires the offer itself, in the SAME
    refusal path: the assignment moves ``published`` -> ``superseded``
    (``LeadAssignments.retire_terminal_in``, journaling
    ``assignment.retired_terminal``, the identical mechanism a merge
    settle already uses) and this delivery's own ``offered`` row
    supersedes with it -- so neither a restored issue state nor a
    fresh poll ever resurfaces it; a new composed target is the only
    way this issue gets a live assignment again.

    Pre-submit correction: an issue merely ``review``/``qa``/
    ``post_merge_acceptance`` is deliberately NOT covered here --
    settlement HASN'T run yet for those and still WILL, so retiring
    early there would strand the assignment's own work claim forever
    (settlement only closes a claim belonging to a LIVE assignment).
    See ``test_fallback_ack_refusal_while_in_review_leaves_settlement_
    to_retire_it`` below for that shape and its own claim-closing
    proof."""

    events = EventStore(database)
    seed_active_cell(database)
    seed_fallback_composable_target(database)
    repo = tmp_path / "project"
    repo.mkdir()
    composed = compose_fallback_target(database, events=events, repo=repo)
    assignment_id = composed.assignment.assignment_id
    effect_id = f"linear:{FALLBACK_COMPOSED_ISSUE}:in-development:{assignment_id}"

    break_state(database, composed)

    poll = LeadIntakePoll(database=database)
    offer = poll.next_offer(SESSION)
    assert offer is not None
    assert offer.packet_id == assignment_id

    with pytest.raises(TargetActivationRefused):
        poll.acknowledge(
            session_id=SESSION,
            packet_id=assignment_id,
            offer_token=offer.offer_token,
        )

    delivery = _delivery_row(database, packet_id=assignment_id)
    assert delivery is not None
    assert str(delivery["state"]) == "superseded"
    assert _assignment_state(database, assignment_id) == "superseded"
    assert _issue_started_count(database, FALLBACK_COMPOSED_ISSUE) == 0
    assert _in_development_effect_count(database, effect_id) == 0
    assert (
        int(
            database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = "
                "'assignment.retired_terminal' AND aggregate_id = ?",
                (assignment_id,),
            )
        )
        == 1
    )

    # Restoring the issue to a workable state does not resurrect a
    # retired offer -- the SAME token is no longer a live CAS target,
    # and a fresh poll finds nothing left to offer for it either.
    _restore_issue_queued(database, composed)
    assert not poll.acknowledge(
        session_id=SESSION, packet_id=assignment_id, offer_token=offer.offer_token
    )
    assert poll.next_offer(SESSION) is None


def _seed_review_merged_and_settled(
    database: Database, *, issue_id: str = FALLBACK_COMPOSED_ISSUE, settled_at: str
) -> None:
    """Minimal ``reviews``/``merge_settlements`` pair proving one
    review merged and settled for ``issue_id`` -- the exact shape
    ``terminal_ownership.settle_issue_ownership_in`` (via
    ``_resolve_terminal_review``) requires to settle it for real.
    Copied (not imported) from ``tests/test_terminal_ownership.py``'s
    own ``_seed_review``/``_seed_settlement``, scoped to this module's
    own project/issue, per this file's established "copy the seeding
    shape rather than cross-import a sibling test module" convention
    (see ``_FakeGit``'s own docstring above).

    ``settled_at`` becomes ``merge_settlements.updated_at`` -- the
    epoch cutoff ``settle_issue_ownership_in`` reads as ``settled_at``
    -- and MUST be at or after the composed assignment's own real
    (wall-clock) ``created_at``, or the assignment reads as a
    continuation of a settlement that predates it rather than the
    settled candidate's own epoch, and nothing is retired."""

    now = NOW.isoformat()
    database.execute(
        "INSERT INTO reviews("
        "review_id, project_key, issue_id, event_id, repository, branch, "
        "pr_number, reviewed_sha, state, merge_sha, reason, "
        "projection_json, created_at, updated_at"
        ") VALUES ('review-infra-493', 'demo', ?, 'event-infra-493', "
        "'org/repo', 'branch-1', 1, 'deadbeef', 'merged', ?, NULL, NULL, "
        "?, ?)",
        (issue_id, "d" * 40, now, now),
    )
    database.execute(
        "INSERT INTO merge_settlements("
        "settlement_id, project_key, issue_id, event_id, repository, "
        "branch, pr_number, base_sha, candidate_sha, thread_id, "
        "thread_generation, manifest_version, path, state, merge_sha, "
        "created_at, updated_at"
        ") VALUES ('review-infra-493', 'demo', ?, "
        "'event-settle-infra-493', 'org/repo', 'branch-1', 1, ?, "
        "'deadbeef', 'thread-infra-493', 1, 1, 'guarded', 'settled', "
        "?, ?, ?)",
        (issue_id, "b" * 40, "d" * 40, now, settled_at),
    )


def test_fallback_ack_refusal_while_in_review_leaves_settlement_to_retire_it(
    database: Database, tmp_path: Path
) -> None:
    """Pre-submit correction (HIGH): the refused fallback ACK must NOT
    retire an assignment while its issue is merely ``review`` --
    ``terminal_ownership.settle_issue_ownership_in`` hasn't run yet for
    this issue and still will, and it is the ONLY thing that ever
    closes a live assignment's ``work_claim_id``
    (``WorkClaims.close_in``), scoped to a LIVE (``published``/
    ``acknowledged``) assignment. Retiring the assignment here first
    would leave its claim referenced-but-never-retired, which
    settlement's own disposition permanently skips closing. This test
    proves both halves: the refusal changes nothing, and settlement
    -- run afterwards, exactly as it would once the review is proven
    merged -- still finds and closes the untouched assignment and its
    claim."""

    events = EventStore(database)
    seed_active_cell(database)
    seed_fallback_composable_target(database)
    repo = tmp_path / "project"
    repo.mkdir()
    composed = compose_fallback_target(database, events=events, repo=repo)
    assignment_id = composed.assignment.assignment_id
    claim_id = composed.claim_id

    _break_issue_review(database, composed)

    poll = LeadIntakePoll(database=database)
    offer = poll.next_offer(SESSION)
    assert offer is not None
    assert offer.packet_id == assignment_id

    with pytest.raises(TargetActivationRefused):
        poll.acknowledge(
            session_id=SESSION,
            packet_id=assignment_id,
            offer_token=offer.offer_token,
        )

    # Nothing retired: the offer stays exactly offered/retryable, the
    # assignment stays published, and its claim stays active -- the
    # SAME zero-writes shape every transient refusal already had.
    delivery = _delivery_row(database, packet_id=assignment_id)
    assert delivery is not None
    assert str(delivery["state"]) == "offered"
    assert str(delivery["offer_token"]) == offer.offer_token
    assert _assignment_state(database, assignment_id) == "published"
    assert (
        database.scalar(
            "SELECT state FROM work_claims WHERE claim_id = ?", (claim_id,)
        )
        == "active"
    )
    assert (
        int(
            database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = "
                "'assignment.retired_terminal' AND aggregate_id = ?",
                (assignment_id,),
            )
        )
        == 0
    )

    # Settlement -- exactly as it runs once the review is proven
    # merged -- still finds this untouched LIVE assignment and closes
    # both it and its claim: nothing was stranded. ``settled_at`` is
    # pinned to the assignment's own real (wall-clock) ``created_at``
    # so it reads as the settled candidate's own epoch, never a
    # continuation.
    settled_at = str(
        database.scalar(
            "SELECT created_at FROM lead_assignments WHERE assignment_id = ?",
            (assignment_id,),
        )
    )
    _seed_review_merged_and_settled(database, settled_at=settled_at)
    assignments = LeadAssignments(database, events=events)
    claims = WorkClaims(database, events=events)
    with database.transaction() as connection:
        result = settle_issue_ownership_in(
            connection,
            events=events,
            assignments=assignments,
            claims=claims,
            project_key="demo",
            issue_id=FALLBACK_COMPOSED_ISSUE,
            review_id=None,
            now=NOW,
            close_claims=True,
        )

    assert result.kind == "settled"
    assert result.retired_assignments == (assignment_id,)
    assert result.closed_claims == (claim_id,)
    assert _assignment_state(database, assignment_id) == "superseded"
    assert (
        database.scalar(
            "SELECT state FROM work_claims WHERE claim_id = ?", (claim_id,)
        )
        == "closed"
    )


def test_fallback_ack_refuses_when_seat_generation_no_longer_matches(
    database: Database, tmp_path: Path
) -> None:
    """Sol correction 5f7de24f packet 2: the packet's frozen
    ``seat_generation`` must equal the cell's ACTIVE worker binding's
    generation, not merely its session id and package -- a seat that
    relaunched to a NEW generation while keeping the SAME session id
    and the SAME bound package must still refuse a packet composed
    against the PRIOR generation."""

    events = EventStore(database)
    seed_active_cell(database)
    seed_fallback_composable_target(database)
    repo = tmp_path / "project"
    repo.mkdir()
    composed = compose_fallback_target(database, events=events, repo=repo)
    assignment_id = composed.assignment.assignment_id
    assert composed.assignment.seat_generation == 1
    effect_id = f"linear:{FALLBACK_COMPOSED_ISSUE}:in-development:{assignment_id}"

    _break_worker_binding_regenerated_same_session(database, composed)

    projected: list[tuple[str, str]] = []

    def projector(issue_id: str, activation_key: str) -> None:
        projected.append((issue_id, activation_key))

    poll = LeadIntakePoll(database=database, target_projector=projector)
    offer = poll.next_offer(SESSION)
    assert offer is not None
    assert offer.packet_id == assignment_id

    with pytest.raises(TargetActivationRefused, match="seat generation"):
        poll.acknowledge(
            session_id=SESSION,
            packet_id=assignment_id,
            offer_token=offer.offer_token,
        )

    delivery = _delivery_row(database, packet_id=assignment_id)
    assert delivery is not None
    assert str(delivery["state"]) == "offered"
    assert str(delivery["offer_token"]) == offer.offer_token
    assert _assignment_state(database, assignment_id) == "published"
    assert _issue_state(database, FALLBACK_COMPOSED_ISSUE) == "queued"
    assert _issue_started_count(database, FALLBACK_COMPOSED_ISSUE) == 0
    assert _in_development_effect_count(database, effect_id) == 0
    assert projected == []

    _restore_worker_binding_rotated(database, composed)

    assert poll.acknowledge(
        session_id=SESSION, packet_id=assignment_id, offer_token=offer.offer_token
    )

    assert _assignment_state(database, assignment_id) == "acknowledged"
    assert _issue_state(database, FALLBACK_COMPOSED_ISSUE) == "in_development"
    assert _issue_started_count(database, FALLBACK_COMPOSED_ISSUE) == 1
    assert _in_development_effect_count(database, effect_id) == 1
    delivered = _delivery_row(database, packet_id=assignment_id)
    assert delivered is not None
    assert str(delivered["state"]) == "delivered"
    assert projected == [(FALLBACK_COMPOSED_ISSUE, assignment_id)]


@pytest.mark.parametrize(
    "break_state",
    [
        pytest.param(_break_in_development_lease_reclaiming, id="lease_reclaiming"),
        pytest.param(_break_in_development_lease_reclaimed, id="lease_reclaimed"),
    ],
)
def test_fallback_ack_of_an_in_development_issue_refuses_on_an_unattachable_lease(
    database: Database, tmp_path: Path, break_state: object
) -> None:
    """An issue independently moved to ``in_development`` still gates
    its composed packet's fallback ACK on the packet's EXACT lease
    being attachable (``worktrees.ATTACHABLE_LEASE_STATES``): neither
    ``reclaiming`` nor ``reclaimed`` may ever activate, or replay, the
    issue. Once the lease is restored, the ACK converges as an
    idempotent REPLAY -- no ``issue.started`` is ever emitted, since
    the issue never left ``in_development`` (Sol correction 5f7de24f
    packet 2)."""

    events = EventStore(database)
    seed_active_cell(database)
    seed_fallback_composable_target(database)
    repo = tmp_path / "project"
    repo.mkdir()
    composed = compose_fallback_target(database, events=events, repo=repo)
    assignment_id = composed.assignment.assignment_id
    effect_id = f"linear:{FALLBACK_COMPOSED_ISSUE}:in-development:{assignment_id}"

    break_state(database, composed)

    projected: list[tuple[str, str]] = []

    def projector(issue_id: str, activation_key: str) -> None:
        projected.append((issue_id, activation_key))

    poll = LeadIntakePoll(database=database, target_projector=projector)
    offer = poll.next_offer(SESSION)
    assert offer is not None
    assert offer.packet_id == assignment_id

    with pytest.raises(TargetActivationRefused):
        poll.acknowledge(
            session_id=SESSION,
            packet_id=assignment_id,
            offer_token=offer.offer_token,
        )

    delivery = _delivery_row(database, packet_id=assignment_id)
    assert delivery is not None
    assert str(delivery["state"]) == "offered"
    assert str(delivery["offer_token"]) == offer.offer_token
    assert _assignment_state(database, assignment_id) == "published"
    assert _issue_state(database, FALLBACK_COMPOSED_ISSUE) == "in_development"
    assert _issue_started_count(database, FALLBACK_COMPOSED_ISSUE) == 0
    assert _in_development_effect_count(database, effect_id) == 0
    assert projected == []

    _restore_lease_active(database, composed)

    assert poll.acknowledge(
        session_id=SESSION, packet_id=assignment_id, offer_token=offer.offer_token
    )

    assert _assignment_state(database, assignment_id) == "acknowledged"
    assert _issue_state(database, FALLBACK_COMPOSED_ISSUE) == "in_development"
    assert _issue_started_count(database, FALLBACK_COMPOSED_ISSUE) == 0
    # Unlike ``issue.started`` (never re-emitted for a replay), the
    # activation-keyed ``In Development`` projection effect is opened
    # unconditionally by ``_activate_issue_body`` on every successful
    # activation, replay included -- this is the FIRST activation
    # attempt that ever reached that point (every earlier attempt was
    # refused before ``activate_admitted_issue_in`` ran at all), so
    # exactly one pending effect row now exists.
    assert _in_development_effect_count(database, effect_id) == 1
    delivered = _delivery_row(database, packet_id=assignment_id)
    assert delivered is not None
    assert str(delivered["state"]) == "delivered"
    assert projected == [(FALLBACK_COMPOSED_ISSUE, assignment_id)]


def test_fallback_ack_of_a_composed_target_activates_atomically_exactly_once(
    database: Database, tmp_path: Path
) -> None:
    events = EventStore(database)
    seed_active_cell(database)  # an active channel registration by default
    seed_fallback_composable_target(database)
    repo = tmp_path / "project"
    repo.mkdir()
    composed = compose_fallback_target(database, events=events, repo=repo)
    assignment_id = composed.assignment.assignment_id
    effect_id = f"linear:{FALLBACK_COMPOSED_ISSUE}:in-development:{assignment_id}"

    projected: list[tuple[str, str]] = []

    def projector(issue_id: str, activation_key: str) -> None:
        projected.append((issue_id, activation_key))

    poll = LeadIntakePoll(database=database, target_projector=projector)

    offer = poll.next_offer(SESSION)
    assert offer is not None
    assert offer.kind == "HERMES_ASSIGNMENT_READY"
    assert offer.packet_id == assignment_id

    assert poll.acknowledge(
        session_id=SESSION, packet_id=assignment_id, offer_token=offer.offer_token
    )

    assert _issue_state(database, FALLBACK_COMPOSED_ISSUE) == "in_development"
    assert _assignment_state(database, assignment_id) == "acknowledged"
    assert _issue_started_count(database, FALLBACK_COMPOSED_ISSUE) == 1
    assert _in_development_effect_count(database, effect_id) == 1
    delivered = _delivery_row(database, packet_id=assignment_id)
    assert delivered is not None
    assert str(delivered["state"]) == "delivered"
    assert projected == [(FALLBACK_COMPOSED_ISSUE, assignment_id)]

    # A duplicate ack under the SAME (now-cleared) token is refused/no-op:
    # none of the above moves.
    assert not poll.acknowledge(
        session_id=SESSION, packet_id=assignment_id, offer_token=offer.offer_token
    )
    assert _issue_state(database, FALLBACK_COMPOSED_ISSUE) == "in_development"
    assert _assignment_state(database, assignment_id) == "acknowledged"
    assert _issue_started_count(database, FALLBACK_COMPOSED_ISSUE) == 1
    assert _in_development_effect_count(database, effect_id) == 1
    assert projected == [(FALLBACK_COMPOSED_ISSUE, assignment_id)]


def test_fallback_ack_refused_activation_leaves_offer_and_packet_deliverable(
    database: Database, tmp_path: Path
) -> None:
    events = EventStore(database)
    seed_active_cell(database)
    seed_fallback_composable_target(database)
    repo = tmp_path / "project"
    repo.mkdir()
    composed = compose_fallback_target(database, events=events, repo=repo)
    assignment_id = composed.assignment.assignment_id
    lease_id = composed.lease.lease_id
    effect_id = f"linear:{FALLBACK_COMPOSED_ISSUE}:in-development:{assignment_id}"

    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state = 'reclaiming' WHERE lease_id = ?",
            (lease_id,),
        )

    projected: list[tuple[str, str]] = []

    def projector(issue_id: str, activation_key: str) -> None:
        projected.append((issue_id, activation_key))

    poll = LeadIntakePoll(database=database, target_projector=projector)
    offer = poll.next_offer(SESSION)
    assert offer is not None
    assert offer.packet_id == assignment_id

    with pytest.raises(TargetActivationRefused):
        poll.acknowledge(
            session_id=SESSION,
            packet_id=assignment_id,
            offer_token=offer.offer_token,
        )

    delivery = _delivery_row(database, packet_id=assignment_id)
    assert delivery is not None
    assert str(delivery["state"]) == "offered"
    assert str(delivery["offer_token"]) == offer.offer_token
    assert _assignment_state(database, assignment_id) == "published"
    assert _issue_state(database, FALLBACK_COMPOSED_ISSUE) == "queued"
    assert _issue_started_count(database, FALLBACK_COMPOSED_ISSUE) == 0
    assert _in_development_effect_count(database, effect_id) == 0
    assert projected == []

    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state = 'active' WHERE lease_id = ?",
            (lease_id,),
        )

    assert poll.acknowledge(
        session_id=SESSION, packet_id=assignment_id, offer_token=offer.offer_token
    )

    assert _issue_state(database, FALLBACK_COMPOSED_ISSUE) == "in_development"
    assert _assignment_state(database, assignment_id) == "acknowledged"
    assert _issue_started_count(database, FALLBACK_COMPOSED_ISSUE) == 1
    assert _in_development_effect_count(database, effect_id) == 1
    delivered = _delivery_row(database, packet_id=assignment_id)
    assert delivered is not None
    assert str(delivered["state"]) == "delivered"
    assert projected == [(FALLBACK_COMPOSED_ISSUE, assignment_id)]


def test_fallback_ack_of_a_null_lease_packet_raises_and_changes_nothing(
    database: Database,
) -> None:
    """A legacy, package-bearing packet with NO ``worktree_lease_id``
    (INFRA-294's other historical invalid shape) never transitions a
    queued issue -- the fallback ACK raises and the delivery CAS
    unwinds with it."""

    events = EventStore(database)
    seed_active_cell(database)
    issue_id = "INFRA-178"
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at) "
            "VALUES (?, 'demo', 2, 'queued', ?, 1, 0, ?, ?)",
            (issue_id, f"instr-{issue_id}", NOW.isoformat(), NOW.isoformat()),
        )
    assignments = LeadAssignments(database, events=events)
    with database.transaction() as connection:
        published = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id=issue_id,
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-a",
            instruction_id=f"instr-{issue_id}",
            queue_transition="queued->in_development",
            package_hash=FALLBACK_COMPOSED_PACKAGE,
            instruction_body="legacy packet, no lease",
        )
    assert published is not None
    assert published.worktree_lease_id is None
    assignment_id = published.assignment_id

    projected: list[tuple[str, str]] = []

    def projector(issue_id_arg: str, activation_key: str) -> None:
        projected.append((issue_id_arg, activation_key))

    poll = LeadIntakePoll(database=database, target_projector=projector)
    offer = poll.next_offer(SESSION)
    assert offer is not None
    assert offer.packet_id == assignment_id

    with pytest.raises(TargetActivationRefused, match="names no worktree lease"):
        poll.acknowledge(
            session_id=SESSION,
            packet_id=assignment_id,
            offer_token=offer.offer_token,
        )

    delivery = _delivery_row(database, packet_id=assignment_id)
    assert delivery is not None
    assert str(delivery["state"]) == "offered"
    assert str(delivery["offer_token"]) == offer.offer_token
    assert _assignment_state(database, assignment_id) == "published"
    assert _issue_state(database, issue_id) == "queued"
    assert projected == []


def test_fallback_ack_of_a_null_lease_packet_for_an_in_development_issue_raises(
    database: Database,
) -> None:
    """The NULL-lease refusal in ``acknowledge_target_in`` is
    UNCONDITIONAL on the issue's state -- never merely a "queued issue"
    guard. A legacy, package-bearing packet with no
    ``worktree_lease_id`` is refused even when the issue it names is
    ALREADY ``in_development`` (a replay shape): a lease-less packet is
    never acknowledged as a development target, replay included."""

    events = EventStore(database)
    seed_active_cell(database)
    issue_id = "INFRA-179"
    seed_fallback_composable_target(database, issue_id=issue_id)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'in_development' "
            "WHERE issue_id = ?",
            (issue_id,),
        )
    assignments = LeadAssignments(database, events=events)
    with database.transaction() as connection:
        published = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id=issue_id,
            cell_id="cell-demo",
            session_id=SESSION,
            profile_alias="max-a",
            instruction_id=f"instr-{issue_id}",
            queue_transition="queued->in_development",
            package_hash=FALLBACK_COMPOSED_PACKAGE,
            instruction_body="legacy packet, no lease, issue already in development",
        )
    assert published is not None
    assert published.worktree_lease_id is None
    assignment_id = published.assignment_id
    effect_id = f"linear:{issue_id}:in-development:{assignment_id}"

    projected: list[tuple[str, str]] = []

    def projector(issue_id_arg: str, activation_key: str) -> None:
        projected.append((issue_id_arg, activation_key))

    poll = LeadIntakePoll(database=database, target_projector=projector)
    offer = poll.next_offer(SESSION)
    assert offer is not None
    assert offer.packet_id == assignment_id

    with pytest.raises(TargetActivationRefused, match="names no worktree lease"):
        poll.acknowledge(
            session_id=SESSION,
            packet_id=assignment_id,
            offer_token=offer.offer_token,
        )

    delivery = _delivery_row(database, packet_id=assignment_id)
    assert delivery is not None
    assert str(delivery["state"]) == "offered"
    assert str(delivery["offer_token"]) == offer.offer_token
    assert _assignment_state(database, assignment_id) == "published"
    assert _issue_state(database, issue_id) == "in_development"
    assert _issue_started_count(database, issue_id) == 0
    assert _in_development_effect_count(database, effect_id) == 0
    assert projected == []


def seed_admitted_issue(
    database: Database,
    *,
    issue_id: str = "ENG-9",
    project_key: str = "demo",
    state: str = "queued",
    instruction_id: str | None = None,
) -> None:
    """A minimal ``admitted_issues`` row -- everything ``issue_intent``
    needs to compute a real revision for one issue (INFRA-327)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at) "
            "VALUES (?, ?, 2, ?, ?, 1, 0, ?, ?)",
            (
                issue_id,
                project_key,
                state,
                instruction_id or f"instr-{issue_id}",
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def seed_work_ready_wake_stamped(
    database: Database,
    *,
    wake_id: str,
    turn_key: str,
    issue_id: str = "ENG-9",
    intent_revision: str | None,
    state: str = "pending",
    session_id: str = SESSION,
    cell_id: str = "cell-demo",
    project_key: str = "demo",
) -> None:
    """A ``lead_terminal_wakes`` row with an explicit (possibly ``None``)
    ``intent_revision`` stamp (INFRA-327)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_terminal_wakes("
            "wake_id, schema_version, project_key, issue_id, cell_id, "
            "session_id, profile_alias, turn_key, kind, reason, "
            "state, created_at, intent_revision) VALUES (?, 1, ?, ?, "
            "?, ?, 'max-a', ?, 'completed', 'turn completed', ?, ?, ?)",
            (
                wake_id,
                project_key,
                issue_id,
                cell_id,
                session_id,
                turn_key,
                state,
                NOW.isoformat(),
                intent_revision,
            ),
        )


def seed_control_operation_stamped(
    database: Database,
    *,
    operation_id: str,
    result: dict[str, object],
    session_id: str = SESSION,
    project_key: str = "demo",
    cell_id: str = "cell-demo",
    kind: str = "children.completed",
    dedup_key: str | None = None,
    state: str = "published",
) -> None:
    """A ``control_operations`` row carrying an explicit ``result_json``
    (INFRA-327: used to stamp/omit ``intent_revision``)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, cell_id, "
            "session_id, dedup_key, result_json, reason, state, "
            "created_at, updated_at, acknowledged_at) VALUES "
            "(?, 1, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, NULL)",
            (
                operation_id,
                kind,
                project_key,
                cell_id,
                session_id,
                dedup_key or f"{kind}:{session_id}",
                json.dumps(result),
                state,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


class TestInfra327AdmitContinuationGatesTheFallbackOffer:
    """INFRA-327: ``LeadIntakePoll._acquire`` runs ``admit_continuation``
    on the SAME claim connection, inside the SAME transaction as the
    claim write, so a stale-stamped continuation is superseded (or a
    ``children.*`` receipt refreshed) and a paused project's gated
    continuations are held -- atomically with the claim, never offered
    to the lead."""

    def test_a_stale_stamped_wake_is_superseded_not_offered_and_an_unstamped_sibling_is(
        self, database: Database
    ) -> None:
        seed_active_cell(database)
        seed_admitted_issue(database)
        stale_wake_id = "e" * 32
        fresh_wake_id = "f" * 32
        seed_work_ready_wake_stamped(
            database,
            wake_id=stale_wake_id,
            turn_key="turn-stale",
            intent_revision="stale" * 8,
        )
        seed_work_ready_wake_stamped(
            database,
            wake_id=fresh_wake_id,
            turn_key="turn-fresh",
            intent_revision=None,
        )

        offer = LeadIntakePoll(database=database, now=lambda: NOW).next_offer(SESSION)

        # The stale-stamped wake drops out silently; the unstamped
        # sibling for the same seat is offered instead.
        assert offer is not None
        assert offer.kind == WORK_READY
        assert offer.packet_id == fresh_wake_id

        wake_row = database.execute(
            "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
            (stale_wake_id,),
        ).fetchone()
        assert str(wake_row["state"]) == "superseded"
        event_count = database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ? "
            "AND aggregate_id = ?",
            (STALE_SUPERSEDED_EVENT, stale_wake_id),
        )
        assert int(event_count) == 1
        # Never claimed: no lead_intake_deliveries row for the stale
        # packet at all -- the transaction still committed the
        # supersession and the event, but the claim write never ran.
        assert _delivery_row(database, packet_id=stale_wake_id) is None

    def test_a_wake_stamped_with_the_current_revision_is_offered_normally(
        self, database: Database
    ) -> None:
        seed_active_cell(database)
        seed_admitted_issue(database)
        with database.transaction() as connection:
            current = work_ready_revision(
                connection,
                project_key="demo",
                session_id=SESSION,
                issue_ids=("ENG-9",),
            )
        seed_work_ready_wake_stamped(
            database,
            wake_id=WAKE_ID,
            turn_key="turn-1",
            intent_revision=current,
        )

        offer = LeadIntakePoll(database=database, now=lambda: NOW).next_offer(SESSION)

        assert offer is not None
        assert offer.kind == WORK_READY
        assert offer.packet_id == WAKE_ID
        wake_row = database.execute(
            "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?",
            (WAKE_ID,),
        ).fetchone()
        # Only offered (leased), never superseded.
        assert str(wake_row["state"]) == "pending"

    def test_paused_project_holds_work_ready_assignment_children_not_correction(
        self, database: Database
    ) -> None:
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
                (CORRECTION_ID, NOW.isoformat()),
            )
            connection.execute(
                "INSERT INTO project_pauses("
                "project_key, reason, actor, paused_at) "
                "VALUES ('demo', 'operator pause', 'operator', ?)",
                (NOW.isoformat(),),
            )

        poll = LeadIntakePoll(database=database, now=lambda: NOW)
        offer = poll.next_offer(SESSION)

        # Only the correction is offerable while the project is paused.
        assert offer is not None
        assert offer.kind == "HERMES_CORRECTION_READY"
        assert offer.packet_id == CORRECTION_ID
        assert poll.acknowledge(
            session_id=SESSION,
            packet_id=CORRECTION_ID,
            offer_token=offer.offer_token,
        )
        assert poll.next_offer(SESSION) is None

        # Lifting the pause makes every held packet offerable again.
        with database.transaction() as connection:
            connection.execute(
                "DELETE FROM project_pauses WHERE project_key = 'demo'"
            )

        offered_kinds: set[str] = set()
        while (offer := poll.next_offer(SESSION)) is not None:
            offered_kinds.add(offer.kind)
            assert poll.acknowledge(
                session_id=SESSION,
                packet_id=offer.packet_id,
                offer_token=offer.offer_token,
            )
        assert offered_kinds == {
            WORK_READY,
            "HERMES_ASSIGNMENT_READY",
            "HERMES_CONTROL_READY",
        }

    def test_a_stale_stamped_children_completed_op_is_superseded_and_refreshed(
        self, database: Database
    ) -> None:
        seed_active_cell(database)
        seed_control_operation_stamped(
            database,
            operation_id=OPERATION_ID,
            result={"issue_id": "ENG-9", "intent_revision": "stale" * 8},
        )

        first = LeadIntakePoll(database=database, now=lambda: NOW).next_offer(SESSION)
        # The only candidate is stale-superseded, not offered.
        assert first is None

        old_row = database.execute(
            "SELECT state FROM control_operations WHERE operation_id = ?",
            (OPERATION_ID,),
        ).fetchone()
        assert str(old_row["state"]) == "superseded"

        refreshed = database.execute(
            "SELECT operation_id, kind, state, result_json "
            "FROM control_operations WHERE operation_id != ?",
            (OPERATION_ID,),
        ).fetchone()
        assert refreshed is not None
        assert str(refreshed["kind"]) == "children.completed"
        assert str(refreshed["state"]) == "published"
        refreshed_result = json.loads(str(refreshed["result_json"]))
        # INFRA-340: the coalesced summary lists every superseded receipt.
        assert refreshed_result["refreshed_from"] == [OPERATION_ID]

        # The next poll offers the refreshed op instead.
        second = LeadIntakePoll(database=database, now=lambda: NOW).next_offer(SESSION)
        assert second is not None
        assert second.kind == "HERMES_CONTROL_READY"
        assert second.packet_id == str(refreshed["operation_id"])

    def test_transport_ack_of_a_native_input_receipt_does_not_lift_the_fence(
        self, database: Database
    ) -> None:
        """Correction 86cf9b6c C05, transport-ack shape: ``poll.
        acknowledge`` settling the Stop-hook DELIVERY of a
        ``lead_input.received`` receipt (``LeadIntakePoll.
        acknowledge``'s own ``kind != 'lead_input.received'`` guard) is
        a read receipt, not a reconciliation -- the operation stays
        ``published``, ``unreconciled_inputs`` still names it, and the
        seat's current-stamped ``WORK_READY`` wake stays held. Only
        ``ControlOperations.acknowledge`` (the verified
        ``reconcile_input`` path) lifts the fence."""

        seed_active_cell(database)
        seed_admitted_issue(database)
        events = EventStore(database)
        receipt = record_prompt_submitted(
            database,
            session_id=SESSION,
            prompt="stop; use a different approach",
            events=events,
        )
        assert receipt.kind == "human"
        assert receipt.operation_id is not None
        with database.transaction() as connection:
            revision = work_ready_revision(
                connection, project_key="demo", session_id=SESSION, issue_ids=("ENG-9",)
            )
        seed_work_ready_wake_stamped(
            database,
            wake_id=WAKE_ID,
            turn_key=f"work-ready:ENG-9#{revision[:16]}",
            intent_revision=revision,
        )

        poll = LeadIntakePoll(database=database, now=lambda: NOW)
        offer = poll.next_offer(SESSION)
        assert offer is not None
        assert offer.kind == "HERMES_CONTROL_READY"
        assert offer.packet_id == receipt.operation_id

        # The lead's own Stop-hook offer/ack settles the DELIVERY --
        # but never the reconciliation.
        assert poll.acknowledge(
            session_id=SESSION,
            packet_id=receipt.operation_id,
            offer_token=offer.offer_token,
        )
        delivery = _delivery_row(database, packet_id=receipt.operation_id)
        assert delivery is not None
        assert str(delivery["state"]) == "delivered"

        op_row = database.execute(
            "SELECT state FROM control_operations WHERE operation_id = ?",
            (receipt.operation_id,),
        ).fetchone()
        assert str(op_row["state"]) == "published"
        with database.transaction() as connection:
            assert receipt.operation_id in unreconciled_inputs(connection, SESSION)

        # The wake is still fenced: already-delivered receipt has
        # nothing left to offer, and the wake itself is held.
        assert poll.next_offer(SESSION) is None
        wake_row = database.execute(
            "SELECT state FROM lead_terminal_wakes WHERE wake_id = ?", (WAKE_ID,)
        ).fetchone()
        assert str(wake_row["state"]) == "pending"

        control = ControlOperations(database, events=events)
        assert control.acknowledge(receipt.operation_id, session_id=SESSION) is True
        op_row_after = database.execute(
            "SELECT state FROM control_operations WHERE operation_id = ?",
            (receipt.operation_id,),
        ).fetchone()
        assert str(op_row_after["state"]) == "acknowledged"

        after = poll.next_offer(SESSION)
        assert after is not None
        assert after.kind == WORK_READY
        assert after.packet_id == WAKE_ID

    def test_transport_ack_of_a_children_completed_op_still_settles_it(
        self, database: Database
    ) -> None:
        """The ``kind != 'lead_input.received'`` guard in
        ``LeadIntakePoll.acknowledge`` is kind-specific: an ordinary
        ``children.completed`` receipt's ``HERMES_CONTROL_READY``
        Stop-hook ack still settles its operation to
        ``acknowledged``."""

        seed_active_cell(database)
        seed_control_operation(database)

        poll = LeadIntakePoll(database=database, now=lambda: NOW)
        offer = poll.next_offer(SESSION)
        assert offer is not None
        assert offer.kind == "HERMES_CONTROL_READY"
        assert offer.packet_id == OPERATION_ID

        assert poll.acknowledge(
            session_id=SESSION,
            packet_id=OPERATION_ID,
            offer_token=offer.offer_token,
        )
        op_row = database.execute(
            "SELECT state FROM control_operations WHERE operation_id = ?",
            (OPERATION_ID,),
        ).fetchone()
        assert str(op_row["state"]) == "acknowledged"


# --- INFRA-393 slice 2: HARNESS_PACKET_READY (ClaudeCodeSeatAdapter) -------
#
# The generic dispatch every kind above already shares --
# ``_PACKET_SOURCES.get(kind)`` inside ``LeadIntakeTransport.deliver``,
# and ``INTAKE_ENVELOPE_PATTERN`` -- now also admits the durable seat
# packet ``ClaudeCodeSeatAdapter.deliver`` (claude_seat_adapter.py)
# inserts into ``seat_packets``. Deliberately ``HARNESS_``, not
# ``HERMES_`` -- the operator's corrected system name -- alongside the
# four untouched legacy ``HERMES_`` kinds tested throughout this file.

SEAT_PACKET_ID = "e" * 32


def seed_seat_packet(
    database: Database,
    *,
    packet_id: str = SEAT_PACKET_ID,
    cell_id: str = "cell-demo",
    session_id: str = SESSION,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO seat_packets(packet_id, packet_type, project_key, "
            "role, seat_id, seat_generation, session_id, subject_ref, "
            "dispatch_key, body, body_sha256, state, created_at) VALUES "
            "(?, 'review', 'demo', 'merger', ?, 1, ?, 'subject', "
            "?, 'body', 'sha', 'published', ?)",
            (
                packet_id,
                cell_id,
                session_id,
                packet_id + "0" * 8,
                NOW.isoformat(),
            ),
        )


def test_intake_envelope_pattern_admits_harness_packet_ready() -> None:
    envelope = f"{PACKET_READY} {SEAT_PACKET_ID}"
    assert INTAKE_ENVELOPE_PATTERN.fullmatch(envelope)


def test_intake_envelope_pattern_still_refuses_an_unknown_kind() -> None:
    assert INTAKE_ENVELOPE_PATTERN.fullmatch(f"BOGUS_KIND {SEAT_PACKET_ID}") is None


@pytest.mark.asyncio
async def test_transport_announces_a_seat_packet_from_its_own_source_table(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_active_cell(database)
    seed_seat_packet(database)
    seat(bindings)
    port = RecordingPort()

    outcome = await transport(database, bindings, port).deliver(
        kind=PACKET_READY,
        packet_id=SEAT_PACKET_ID,
        cell_id="cell-demo",
        session_id=SESSION,
    )

    assert outcome.status == "announced"
    envelope = f"HARNESS_PACKET_READY {SEAT_PACKET_ID}"
    assert port.statuses == [(LEAD.workspace_uuid, "intake", envelope)]
    assert delivery_rows(database) == [(PACKET_READY, "announced", 1)]


@pytest.mark.asyncio
async def test_transport_refuses_a_seat_packet_id_with_no_durable_row(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    seed_active_cell(database)
    seat(bindings)
    port = RecordingPort()

    with pytest.raises(IntakeRefused):
        await transport(database, bindings, port).deliver(
            kind=PACKET_READY,
            packet_id=SEAT_PACKET_ID,
            cell_id="cell-demo",
            session_id=SESSION,
        )


# --- INFRA-393 S4 integration repair: the fifth ``next_offer`` site --------
#
# The packet slice (S2) wired ``HARNESS_PACKET_READY`` into
# ``INTAKE_ENVELOPE_PATTERN`` and ``_PACKET_SOURCES`` (the announcement
# path, exercised above), but never added seat-packet candidate
# discovery to ``LeadIntakePoll.next_offer`` -- so a stalled control
# channel had no Stop-hook fallback offer for a published seat packet
# at all. These tests prove the reconciled candidate query.


def test_the_poll_offers_a_published_seat_packet_and_ack_settles_it(
    database: Database,
) -> None:
    """The Stop-hook fallback offers a ``published`` seat packet
    exactly like the other four kinds, and the lead's acknowledgement
    settles the delivery row (and any channel event) in one
    transaction -- the packet's OWN ``seat_packets`` row is untouched
    by this fallback ack; only the dedicated ``packet-fetch`` CLI
    (``ClaudeCodeSeatAdapter.receive``) moves it to ``received``."""

    seed_active_cell(database)
    seed_seat_packet(database)
    poll = LeadIntakePoll(database=database)

    offer = poll.next_offer(SESSION)

    assert offer is not None
    assert offer.kind == PACKET_READY
    assert offer.packet_id == SEAT_PACKET_ID
    assert offer.envelope == f"HARNESS_PACKET_READY {SEAT_PACKET_ID}"
    assert poll.acknowledge(
        session_id=SESSION,
        packet_id=SEAT_PACKET_ID,
        offer_token=offer.offer_token,
    )
    delivery_row = database.execute(
        "SELECT state FROM lead_intake_deliveries WHERE kind = ? "
        "AND packet_id = ? AND session_id = ?",
        (PACKET_READY, SEAT_PACKET_ID, SESSION),
    ).fetchone()
    assert str(delivery_row["state"]) == "delivered"
    packet_row = database.execute(
        "SELECT state FROM seat_packets WHERE packet_id = ?",
        (SEAT_PACKET_ID,),
    ).fetchone()
    assert str(packet_row["state"]) == "published"

    # Never re-offered once acknowledged.
    assert poll.next_offer(SESSION) is None


def test_the_poll_never_offers_a_received_or_superseded_seat_packet(
    database: Database,
) -> None:
    seed_active_cell(database)
    seed_seat_packet(database, packet_id="e" * 32)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE seat_packets SET state = 'received' WHERE packet_id = ?",
            ("e" * 32,),
        )
    seed_seat_packet(database, packet_id="f" * 32)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE seat_packets SET state = 'superseded' WHERE packet_id = ?",
            ("f" * 32,),
        )
    poll = LeadIntakePoll(database=database)

    assert poll.next_offer(SESSION) is None


def test_a_channel_delivered_instruction_is_readable_before_any_ack(
    tmp_path: Path,
) -> None:
    """INFRA-421 correction a3492c1f (packet 1): on the HEALTHY path a
    coordinator instruction must be readable.

    With a registered channel the hub PUSHES the packet as a
    ``channel_events`` row whose wire detail carries no text, and no
    ``lead_intake_deliveries`` offer row is ever written. Requiring one
    made a registered-channel lead the ONLY lead that could not read
    its own instruction (``intake-fetch`` exited 1 with "has not been
    offered yet", and the Stop-boundary fallback answered
    ``channel_in_flight``). The rule applied here is the assignment
    fetch's own -- a ``channel_events`` row for this exact kind, packet
    and session in ``cli._CHANNEL_DELIVERED_STATES`` -- and no
    ``--offer`` token exists on that path.
    """

    from hermes_orchestrator.cli import _CHANNEL_DELIVERED_STATES
    from tests.test_cli import invoke

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    database = Database.open(state_dir / "state.db")
    try:
        seed_active_cell(database, register_channel=True)
    finally:
        database.close()
    base = ["--state-dir", str(state_dir)]
    text = "Merge PR2 only after the reviewer's third finding is closed."

    queued = invoke(
        [*base, "lead-instruct", "--project", "demo", "--text", text, "--json"]
    )
    assert queued.exit_code == 0, queued.stderr
    packet_id = str(json.loads(queued.stdout)["packet"])

    # A channel notice that has NOT actually been sent proves nothing:
    # ``pending`` is deliberately outside _CHANNEL_DELIVERED_STATES.
    database = Database.open(state_dir / "state.db")
    try:
        assert "pending" not in _CHANNEL_DELIVERED_STATES
        seed_channel_event(
            database,
            kind="HERMES_CONTROL_READY",
            packet_id=packet_id,
            state="pending",
        )
    finally:
        database.close()
    unsent = invoke(
        [*base, "intake-fetch", "--session", SESSION, "--packet", packet_id]
    )
    assert unsent.exit_code == 1
    assert "has not been offered yet" in unsent.stderr

    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE channel_events SET state = 'published' WHERE packet_id = ?",
                (packet_id,),
            )
    finally:
        database.close()

    fetched = invoke(
        [*base, "intake-fetch", "--session", SESSION, "--packet", packet_id]
    )
    assert fetched.exit_code == 0, fetched.stderr
    body = json.loads(fetched.stdout)
    assert body["instruction"] == text
    assert body["kind"] == "coordinator.instruction"
    assert body["session"] == SESSION
    assert body["requester"] == {"role": "coordinator", "via": "lead-instruct"}

    # Zero state change: the fetch neither acknowledges nor consumes it.
    database = Database.open(state_dir / "state.db")
    try:
        assert (
            database.scalar(
                "SELECT state FROM control_operations WHERE operation_id = ?",
                (packet_id,),
            )
            == "published"
        )
        assert (
            database.scalar(
                "SELECT COUNT(*) FROM lead_intake_deliveries WHERE packet_id = ?",
                (packet_id,),
            )
            == 0
        )
    finally:
        database.close()

    # Any other session still fails closed on the channel path.
    other = invoke(
        [*base, "intake-fetch", "--session", OTHER_SESSION, "--packet", packet_id]
    )
    assert other.exit_code == 1
    assert "no instruction packet is bound to this session" in other.stderr
