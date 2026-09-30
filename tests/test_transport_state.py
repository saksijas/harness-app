"""INFRA-280: the shared transport-state vocabulary.

Two kinds of guarantee are exercised here, both against real
``Database`` fixtures rather than re-implemented in isolation:

* The vocabulary in ``transport_state`` matches the live DB schema --
  equal to the one CHECK constraint that exists (``lead_assignments``),
  and the documented absence of one for the other two tables
  (``wake_deliveries``, ``lead_terminal_wakes``).
* The shared "occupies its seat/reviewer" and "is offerable" predicates
  agree with what the real decision code -- ``codex_merger.
  _reviewer_is_held``/``_other_custody_exists``, ``lead_intake.
  LeadIntakePoll.next_offer``, and ``channel_hub.ChannelHub.
  publish_pending`` -- actually does, for every state each table's
  literal vocabulary can hold.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.channel_hub import ChannelCapabilities, ChannelHub
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.codex_merger import _other_custody_exists, _reviewer_is_held
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_intake import LeadIntakePoll
from hermes_orchestrator.transport_state import (
    LEAD_ASSIGNMENT_STATES,
    LEAD_TERMINAL_WAKE_STATES,
    WAKE_DELIVERY_CUSTODY_STATES,
    LeadAssignmentState,
    LeadTerminalWakeState,
    WakeDeliveryState,
    lead_assignment_is_offerable,
    lead_terminal_wake_is_offerable,
    wake_delivery_holds_reviewer,
)

NOW = datetime(2026, 9, 15, 12, tzinfo=UTC)
STAMP = NOW.isoformat()
PAST = "2026-09-15T11:00:00+00:00"
FUTURE = "2026-09-15T13:00:00+00:00"
SESSION = "11111111-2222-4333-8444-555555555555"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


# ---------------------------------------------------------------------------
# Vocabulary vs. the live schema
# ---------------------------------------------------------------------------


def _check_states(database: Database, table: str) -> frozenset[str] | None:
    """The value list of a ``state TEXT NOT NULL CHECK (state IN (...))``
    column off the live ``CREATE TABLE`` SQL for ``table``, or ``None``
    if that table's ``state`` column carries no CHECK at all."""

    sql = database.scalar(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    )
    assert sql is not None, f"no such table: {table}"
    match = re.search(
        r"state\s+TEXT\s+NOT\s+NULL\s+CHECK\s*\(\s*state\s+IN\s*\(([^)]*)\)",
        str(sql),
    )
    if match is None:
        return None
    return frozenset(item.strip().strip("'") for item in match.group(1).split(","))


def test_lead_assignment_vocabulary_matches_the_live_check_constraint(
    database: Database,
) -> None:
    """``migrations/0039_lead_assignments.sql``'s CHECK is the one DB-level
    constraint among the delivery-state trio; ``LeadAssignmentState`` must
    stay exactly equal to it, or a future migration edit silently diverges
    from this shared vocabulary without the suite catching it."""

    checked = _check_states(database, "lead_assignments")
    assert checked == LEAD_ASSIGNMENT_STATES
    assert checked == frozenset({"published", "acknowledged", "superseded"})


def test_wake_deliveries_and_lead_terminal_wakes_carry_no_check_constraint(
    database: Database,
) -> None:
    """Documented fact, not an oversight: unlike ``lead_assignments``,
    neither table's origin migration (0004, 0023) ever added a CHECK on
    ``state``, and no later migration in this tree adds one either.
    ``transport_state``'s vocabulary for these two tables is therefore
    enforced only by this module and by every writer routing through its
    constants -- never by SQLite itself. Proven directly: the live schema
    accepts a state string outside either enum's vocabulary with no error."""

    assert _check_states(database, "wake_deliveries") is None
    assert _check_states(database, "lead_terminal_wakes") is None
    assert frozenset(
        {"pending", "signaled", "delivered", "superseded"}
    ) == LEAD_TERMINAL_WAKE_STATES
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, attempts, "
            "created_at, updated_at) VALUES ("
            "'demo', 'evt-vocab', 'FABLE_READY', 'ENG-1', "
            f"'{'a' * 40}', '{'b' * 40}', 'branch', '/m.json', "
            f"'{'c' * 64}', 0, 0, 0, 0, 0, 'not-a-real-state', 0, ?, ?)",
            (STAMP, STAMP),
        )
    assert (
        database.scalar(
            "SELECT state FROM wake_deliveries WHERE event_id = 'evt-vocab'"
        )
        == "not-a-real-state"
    )


# ---------------------------------------------------------------------------
# codex_merger._reviewer_is_held / _other_custody_exists
# ---------------------------------------------------------------------------


def _insert_wake_delivery(
    database: Database,
    *,
    event_id: str,
    state: str,
    claim_expires_at: str | None,
) -> None:
    candidate_sha = hashlib.sha256(event_id.encode()).hexdigest()[:40]
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, claim_expires_at, "
            "attempts, created_at, updated_at) VALUES (?, ?, "
            f"'FABLE_READY', 'ENG-1', ?, '{'b' * 40}', 'branch', "
            f"'/m.json', '{'c' * 64}', 0, 0, 0, 0, 0, ?, ?, 0, ?, ?)",
            (
                "demo",
                event_id,
                candidate_sha,
                state,
                claim_expires_at,
                STAMP,
                STAMP,
            ),
        )


@pytest.mark.parametrize(
    "state,claim_expires_at",
    [
        (WakeDeliveryState.PENDING, None),
        (WakeDeliveryState.CLAIMED, None),
        (WakeDeliveryState.CLAIMED, PAST),
        (WakeDeliveryState.CLAIMED, FUTURE),
        (WakeDeliveryState.DELIVERED, None),
        (WakeDeliveryState.ADMITTED, None),
        (WakeDeliveryState.COMPLETED, None),
        (WakeDeliveryState.DEFERRED, None),
        (WakeDeliveryState.REJECTED, None),
        (WakeDeliveryState.STALLED, None),
        (WakeDeliveryState.REVIEW_HELD, None),
        (WakeDeliveryState.PUBLICATION_REFUSED, None),
    ],
)
def test_reviewer_is_held_agrees_with_the_shared_predicate(
    database: Database, state: str, claim_expires_at: str | None
) -> None:
    """Drives the real ``codex_merger._reviewer_is_held`` (SQL) against a
    real row and compares it to ``transport_state.
    wake_delivery_holds_reviewer`` (pure Python) -- they must always
    agree, for every state ``wake_deliveries.state`` can actually hold."""

    _insert_wake_delivery(
        database, event_id="other", state=state, claim_expires_at=claim_expires_at
    )
    with database.transaction() as connection:
        actual = _reviewer_is_held(
            connection, "demo", except_event_id="self", stamp=STAMP
        )
    expected = wake_delivery_holds_reviewer(
        state, claim_expires_at=claim_expires_at, stamp=STAMP
    )
    assert actual is expected


def test_reviewer_is_held_never_counts_its_own_row(database: Database) -> None:
    """INFRA-221: a wake never blocks itself -- its own reopen and
    re-claim must still work, no matter its current state."""

    _insert_wake_delivery(
        database, event_id="self", state=WakeDeliveryState.DELIVERED,
        claim_expires_at=None,
    )
    with database.transaction() as connection:
        assert (
            _reviewer_is_held(connection, "demo", except_event_id="self", stamp=STAMP)
            is False
        )


@pytest.mark.parametrize("state", sorted(WakeDeliveryState))
def test_other_custody_exists_agrees_with_the_shared_custody_set(
    database: Database, state: str
) -> None:
    """``_other_custody_exists`` counts ANY claim (live, expired, or
    undated) plus ``delivered``/``admitted`` -- deliberately wider than
    ``_reviewer_is_held``'s "currently held" set. Verified directly
    against ``transport_state.WAKE_DELIVERY_CUSTODY_STATES`` for every
    state the column can hold, regardless of ``claim_expires_at``."""

    _insert_wake_delivery(
        database, event_id="other", state=state, claim_expires_at=None
    )
    with database.transaction() as connection:
        actual = _other_custody_exists(connection, "demo", event_id="self")
    assert actual is (state in WAKE_DELIVERY_CUSTODY_STATES)


# ---------------------------------------------------------------------------
# lead_intake.LeadIntakePoll.next_offer -- the offerable set
# ---------------------------------------------------------------------------


def _seed_active_cell(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES "
            "('cell-demo', 'demo', 'active', 'max-a', ?, ?, ?)",
            (SESSION, STAMP, STAMP),
        )
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, "
            "profile_alias, generation, state, connected_at, closed_at, "
            "close_reason) VALUES ('reg-demo', 'demo', 'cell-demo', ?, "
            "'max-a', 1, 'active', ?, NULL, NULL)",
            (SESSION, STAMP),
        )


@pytest.mark.parametrize("state", sorted(LeadTerminalWakeState))
def test_next_offer_offers_a_wake_iff_the_shared_predicate_says_so(
    database: Database, state: str
) -> None:
    _seed_active_cell(database)
    wake_id = "a" * 32
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_terminal_wakes("
            "wake_id, schema_version, project_key, issue_id, cell_id, "
            "session_id, profile_alias, turn_key, kind, reason, state, "
            "created_at) VALUES (?, 1, 'demo', 'ENG-1', 'cell-demo', ?, "
            "'max-a', 'turn-1', 'completed', 'turn completed', ?, ?)",
            (wake_id, SESSION, state, STAMP),
        )
    offer = LeadIntakePoll(database=database).next_offer(SESSION)
    offered = offer is not None and getattr(offer, "packet_id", None) == wake_id
    assert offered is lead_terminal_wake_is_offerable(state)


@pytest.mark.parametrize("state", sorted(LeadAssignmentState))
def test_next_offer_offers_an_assignment_iff_the_shared_predicate_says_so(
    database: Database, state: str
) -> None:
    _seed_active_cell(database)
    assignment_id = "c" * 32
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at) VALUES (?, 1, 'demo', 'ENG-9', "
            "'cell-demo', ?, 'max-b', 'chat-ENG-9', "
            "'queued->in_development', ?, ?, ?, NULL)",
            (assignment_id, SESSION, state, STAMP, STAMP),
        )
    offer = LeadIntakePoll(database=database).next_offer(SESSION)
    offered = offer is not None and getattr(offer, "packet_id", None) == assignment_id
    assert offered is lead_assignment_is_offerable(state)


# ---------------------------------------------------------------------------
# channel_hub.ChannelHub.publish_pending -- the publishable set
# ---------------------------------------------------------------------------


@pytest.fixture
def bindings(database: Database) -> CmuxSurfaceBindings:
    return CmuxSurfaceBindings(database=database, events=EventStore(database))


@pytest.fixture
def capabilities(database: Database, tmp_path: Path) -> ChannelCapabilities:
    return ChannelCapabilities(database=database, state_dir=tmp_path / "state")


@pytest.fixture
def hub(
    database: Database,
    bindings: CmuxSurfaceBindings,
    capabilities: ChannelCapabilities,
    tmp_path: Path,
) -> ChannelHub:
    return ChannelHub(
        database=database,
        bindings=bindings,
        capabilities=capabilities,
        socket_path=tmp_path / "hub.sock",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("state", sorted(LeadTerminalWakeState))
async def test_publish_pending_publishes_a_wake_iff_the_shared_predicate_says_so(
    hub: ChannelHub,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    """Drives the real ``ChannelHub.publish_pending`` selection query
    (unmodified) against a real row of every ``lead_terminal_wakes``
    state; only the per-packet socket delivery (``publish``) is stubbed,
    since it is orthogonal to which rows the repair-then-select pass
    decides are still publishable."""

    published_packets: list[str] = []

    async def _fake_publish(
        self: ChannelHub, *, kind: str, packet_id: str, cell_id: str, session_id: str
    ) -> str:
        published_packets.append(packet_id)
        return "published"

    monkeypatch.setattr(ChannelHub, "publish", _fake_publish)
    wake_id = "a" * 32
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_terminal_wakes("
            "wake_id, schema_version, project_key, issue_id, cell_id, "
            "session_id, profile_alias, turn_key, kind, reason, state, "
            "created_at) VALUES (?, 1, 'demo', 'ENG-1', 'cell-demo', ?, "
            "'max-a', 'turn-1', 'completed', 'turn completed', ?, ?)",
            (wake_id, SESSION, state, STAMP),
        )
    await hub.publish_pending()
    assert (wake_id in published_packets) is lead_terminal_wake_is_offerable(state)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", sorted(LeadAssignmentState))
async def test_publish_pending_publishes_an_assignment_iff_the_shared_predicate_says_so(
    hub: ChannelHub,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    published_packets: list[str] = []

    async def _fake_publish(
        self: ChannelHub, *, kind: str, packet_id: str, cell_id: str, session_id: str
    ) -> str:
        published_packets.append(packet_id)
        return "published"

    monkeypatch.setattr(ChannelHub, "publish", _fake_publish)
    assignment_id = "c" * 32
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, "
            "cell_id, session_id, profile_alias, instruction_id, "
            "queue_transition, state, created_at, updated_at, "
            "acknowledged_at) VALUES (?, 1, 'demo', 'ENG-9', "
            "'cell-demo', ?, 'max-b', 'chat-ENG-9', "
            "'queued->in_development', ?, ?, ?, NULL)",
            (assignment_id, SESSION, state, STAMP, STAMP),
        )
    await hub.publish_pending()
    assert (assignment_id in published_packets) is lead_assignment_is_offerable(state)


# ---------------------------------------------------------------------------
# INFRA-584: the whole release order equals the one-at-a-time release order
# ---------------------------------------------------------------------------


def test_pending_wake_ids_in_release_order_equals_repeated_next_pending_wake_id(
    database: Database,
) -> None:
    """``pending_wake_ids_in_release_order`` is exactly the sequence
    ``next_pending_wake_id`` hands out with a growing skip list, on a
    mixed queue: priorities (and one issue with no ``admitted_issues``
    row), equal ``created_at`` tie-broken by rowid, a non-pending wake,
    another project's wake, a LATCHED identity-ambiguous wake that
    leads despite being the newest and lowest-priority one, and a wake
    whose ambiguity was cleared (so it keeps its ordinary place)."""

    from hermes_orchestrator.events import EventInput
    from hermes_orchestrator.transport_state import (
        WAKE_ADMISSION_IDENTITY_AMBIGUOUS,
        next_pending_wake_id,
        pending_wake_ids_in_release_order,
    )

    wakes = (
        # (project, event_id, issue, state, created_at)
        ("demo", "evt-p2-old", "ENG-2", "pending", "2026-09-15T10:00:00+00:00"),
        ("demo", "evt-p1-new", "ENG-1", "pending", "2026-09-15T10:05:00+00:00"),
        ("demo", "evt-none-a", "ENG-9", "pending", "2026-09-15T09:00:00+00:00"),
        ("demo", "evt-tie-1", "ENG-3", "pending", "2026-09-15T10:10:00+00:00"),
        ("demo", "evt-tie-2", "ENG-4", "pending", "2026-09-15T10:10:00+00:00"),
        ("demo", "evt-latched", "ENG-5", "pending", "2026-09-15T11:00:00+00:00"),
        ("demo", "evt-cleared", "ENG-6", "pending", "2026-09-15T10:20:00+00:00"),
        ("demo", "evt-done", "ENG-7", "completed", "2026-09-15T08:00:00+00:00"),
        ("other", "evt-other", "OTH-1", "pending", "2026-09-15T08:00:00+00:00"),
    )
    priorities = {
        "ENG-1": 1,
        "ENG-2": 2,
        "ENG-3": 3,
        "ENG-4": 3,
        "ENG-5": 5,
        "ENG-6": 3,
        "ENG-7": 1,
        "OTH-1": 1,
    }
    events = EventStore(database)
    with database.transaction() as connection:
        for issue_id, priority in priorities.items():
            connection.execute(
                "INSERT INTO admitted_issues(issue_id, project_key, priority, "
                "state) VALUES (?, ?, ?, 'in_review')",
                (issue_id, "other" if issue_id == "OTH-1" else "demo", priority),
            )
        for project_key, event_id, issue_id, state, created_at in wakes:
            connection.execute(
                "INSERT INTO wake_deliveries("
                "project_key, event_id, status, issue_id, candidate_sha, "
                "base_sha, branch, manifest_path, manifest_digest, "
                "manifest_device, manifest_inode, manifest_size, "
                "manifest_mtime_ns, manifest_mode, state, claim_expires_at, "
                "attempts, created_at, updated_at) VALUES (?, ?, "
                "'FABLE_READY', ?, ?, ?, 'branch', '/m.json', ?, "
                "0, 0, 0, 0, 0, ?, NULL, 0, ?, ?)",
                (
                    project_key,
                    event_id,
                    issue_id,
                    hashlib.sha256(event_id.encode()).hexdigest()[:40],
                    "b" * 40,
                    "c" * 64,
                    state,
                    created_at,
                    created_at,
                ),
            )
        journal = (
            (
                "evt-latched",
                "wake_admission.retry_pending",
                WAKE_ADMISSION_IDENTITY_AMBIGUOUS,
            ),
            ("evt-latched", "wake_admission.retry_pending", "owner_unreadable"),
            (
                "evt-cleared",
                "wake_admission.retry_pending",
                WAKE_ADMISSION_IDENTITY_AMBIGUOUS,
            ),
            ("evt-cleared", "wake_admission.committed", None),
        )
        for event_id, event_type, reason in journal:
            events.append(
                connection,
                EventInput(
                    event_type=event_type,
                    aggregate_type="wake_delivery",
                    aggregate_id=f"wake:demo:{event_id}",
                    payload={} if reason is None else {"reason": reason},
                ),
            )

    one_at_a_time: list[str] = []
    while (
        event_id := next_pending_wake_id(database, "demo", skip_event_ids=one_at_a_time)
    ) is not None:
        one_at_a_time.append(event_id)

    assert pending_wake_ids_in_release_order(database, "demo") == tuple(one_at_a_time)
    # The fixture exercises every ordering term, not a trivial order.
    assert one_at_a_time == [
        "evt-latched",
        "evt-p1-new",
        "evt-p2-old",
        "evt-tie-1",
        "evt-tie-2",
        "evt-cleared",
        "evt-none-a",
    ]
