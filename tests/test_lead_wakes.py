from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.intent_revision import (
    work_ready_graph_eligibility,
    work_ready_issue_ids,
    work_ready_revision,
)
from hermes_orchestrator.lead_wakes import (
    WAKE_SCHEMA_VERSION,
    LeadTerminalWakes,
    TerminalWake,
    TerminalWakeInput,
    seat_is_idle,
)
from hermes_orchestrator.native_intent import record_prompt_submitted
from hermes_orchestrator.project_work_graph import WorkGraphStore
from hermes_orchestrator.subagent_packets import SubagentPackets
from hermes_orchestrator.system_winddown import (
    complete_resume,
    request_resume,
    request_wind_down,
)

SESSION_ID = UUID("11111111-1111-4111-8111-111111111111")


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def build_wakes(
    database: Database, *, ids: Iterator[str] | None = None
) -> LeadTerminalWakes:
    generator = ids or iter(f"wake-{index}" for index in range(1, 100))
    return LeadTerminalWakes(
        database=database,
        events=EventStore(database),
        now=lambda: datetime(2026, 8, 28, 12, 0, tzinfo=UTC),
        ids=lambda: next(generator),
    )


def completed_turn(**overrides: object) -> TerminalWakeInput:
    fields: dict[str, object] = {
        "project_key": "demo",
        "issue_id": "INFRA-181",
        "cell_id": "cell-demo",
        "session_id": SESSION_ID,
        "profile_alias": "max-a",
        "turn_key": "evt-terminal-1",
        "kind": "completed",
        "reason": "turn_completed",
    }
    fields.update(overrides)
    return TerminalWakeInput(**fields)  # type: ignore[arg-type]


def wake_events(database: Database, event_type: str) -> list[str]:
    rows = database.execute(
        "SELECT aggregate_id FROM events WHERE event_type = ? ORDER BY sequence",
        (event_type,),
    ).fetchall()
    return [str(row["aggregate_id"]) for row in rows]


def _seed_team(database: Database, project_key: str, *, state: str) -> None:
    """A minimal ``project_teams`` row (INFRA-331): only the columns
    ``project_is_decommissioned`` and its live/retired predicates read."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_teams(project_key, generation, state, "
            "repo_path, integration_branch, created_at, updated_at) "
            "VALUES (?, 1, ?, '/repo', 'main', ?, ?)",
            (
                project_key,
                state,
                "2026-08-28T12:00:00+00:00",
                "2026-08-28T12:00:00+00:00",
            ),
        )


def test_commit_refuses_for_a_decommissioned_project(database: Database) -> None:
    """INFRA-331: a project whose only ``project_teams`` row is retired
    (no live team) refuses a fresh wake before any write."""

    _seed_team(database, "gone", state="retired")
    wakes = build_wakes(database)

    with pytest.raises(ValueError, match="decommissioned"):
        wakes.commit(completed_turn(project_key="gone"))

    assert (
        database.scalar(
            "SELECT COUNT(*) FROM lead_terminal_wakes WHERE project_key = 'gone'"
        )
        == 0
    )


def test_commit_proceeds_with_a_live_team(database: Database) -> None:
    """INFRA-331: a live (non-retired) team row is not a decommission;
    the wake commits exactly as before the guard existed."""

    _seed_team(database, "live-proj", state="ready")
    wakes = build_wakes(database)

    wake = wakes.commit(completed_turn(project_key="live-proj"))

    assert wake.state == "pending"


def test_completed_turn_commits_one_durable_deduplicated_wake(
    database: Database,
) -> None:
    wakes = build_wakes(database)
    first = wakes.commit(completed_turn())
    duplicate = wakes.commit(completed_turn())

    assert first.wake_id == duplicate.wake_id
    assert first.state == "pending"
    assert first.schema_version == WAKE_SCHEMA_VERSION
    assert first.kind == "completed"
    assert first.session_id == str(SESSION_ID)
    rows = database.execute("SELECT * FROM lead_terminal_wakes").fetchall()
    assert len(rows) == 1
    assert wake_events(database, "lead_wake.committed") == [first.wake_id]


def test_same_turn_distinct_kind_commits_a_second_wake(database: Database) -> None:
    wakes = build_wakes(database)
    completed = wakes.commit(completed_turn())
    capped = wakes.commit(
        completed_turn(
            kind="provider_capped",
            reason="subscription_limit:fable",
            reset_at="2026-08-28T13:00:00+00:00",
        )
    )

    assert completed.wake_id != capped.wake_id
    assert capped.reset_at == "2026-08-28T13:00:00+00:00"
    assert len(wakes.pending("demo")) == 2


def test_commit_rejects_an_unknown_kind(database: Database) -> None:
    wakes = build_wakes(database)
    with pytest.raises(ValueError):
        wakes.commit(completed_turn(kind="celebrated"))


def test_decision_resolved_is_an_accepted_kind(database: Database) -> None:
    """INFRA-224: an operator resolution is a terminal boundary for
    whichever lane paused on it, so ``decision_resolved`` is a WAKE_KINDS
    member accepted by ``commit`` like every other terminal kind."""

    wakes = build_wakes(database)

    wake = wakes.commit(
        completed_turn(
            kind="decision_resolved",
            turn_key="decision:dec-1",
            reason="decision dec-1 resolved approved: go ahead (next: resume)",
        )
    )

    assert wake.kind == "decision_resolved"
    assert wake.state == "pending"
    assert len(wakes.pending("demo")) == 1


def test_decision_resolved_commit_dedups_on_the_same_turn_key(
    database: Database,
) -> None:
    wakes = build_wakes(database)

    first = wakes.commit(
        completed_turn(kind="decision_resolved", turn_key="decision:dec-1")
    )
    duplicate = wakes.commit(
        completed_turn(
            kind="decision_resolved",
            turn_key="decision:dec-1",
            reason="a second, differently worded resolution attempt",
        )
    )

    assert first.wake_id == duplicate.wake_id
    assert duplicate.reason == first.reason
    assert len(wakes.pending("demo")) == 1
    assert wake_events(database, "lead_wake.committed") == [first.wake_id]


def test_operator_instruction_is_an_accepted_kind(database: Database) -> None:
    """INFRA-250: an authenticated operator instruction is a terminal
    wake kind like every other, reaching the bound seat's pane through
    the same outbox."""

    wakes = build_wakes(database)

    wake = wakes.commit(
        completed_turn(
            issue_id="instruction:abcd1234",
            kind="operator_instruction",
            turn_key="operator-instruction:abcd1234",
            reason="operator instruction abcd1234 for demo (4 chars, sha deadbeef)",
        )
    )

    assert wake.kind == "operator_instruction"
    assert wake.state == "pending"
    assert len(wakes.pending("demo")) == 1


def test_find_returns_the_row_for_one_exact_turn_identity(
    database: Database,
) -> None:
    wakes = build_wakes(database)
    committed = wakes.commit(
        completed_turn(
            issue_id="instruction:abcd1234",
            kind="operator_instruction",
            turn_key="operator-instruction:abcd1234",
        )
    )

    found = wakes.find(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        turn_key="operator-instruction:abcd1234",
        kind="operator_instruction",
    )

    assert found is not None
    assert found.wake_id == committed.wake_id
    assert (
        wakes.find(
            project_key="demo",
            cell_id="cell-demo",
            session_id=str(SESSION_ID),
            turn_key="operator-instruction:no-such-id",
            kind="operator_instruction",
        )
        is None
    )


def test_commit_signals_each_new_wake_exactly_once(database: Database) -> None:
    wakes = build_wakes(database)
    delivered: list[TerminalWake] = []
    wakes.subscribe(delivered.append)

    first = wakes.commit(completed_turn())
    wakes.commit(completed_turn())

    assert [wake.wake_id for wake in delivered] == [first.wake_id]
    # The signal fires only after the durable commit: the row already exists.
    assert delivered[0].state == "pending"
    assert len(wakes.pending("demo")) == 1


def test_listener_failure_does_not_lose_the_durable_wake(
    database: Database,
) -> None:
    wakes = build_wakes(database)

    def explode(wake: TerminalWake) -> None:
        raise RuntimeError("delivery target is unavailable")

    wakes.subscribe(explode)
    wake = wakes.commit(completed_turn())

    assert wake.state == "pending"
    assert [pending.wake_id for pending in wakes.replay_undelivered()] == [
        wake.wake_id
    ]


def test_undelivered_wake_replays_after_restart_exactly_once(
    tmp_path: Path,
) -> None:
    first_database = Database.open(tmp_path / "state.db")
    try:
        wakes = build_wakes(first_database)
        committed = wakes.commit(completed_turn())
    finally:
        first_database.close()

    reopened = Database.open(tmp_path / "state.db")
    try:
        replayer = build_wakes(reopened)
        replayed = replayer.replay_undelivered()
        assert [wake.wake_id for wake in replayed] == [committed.wake_id]

        delivered = replayer.mark_delivered(committed.wake_id)
        assert delivered.state == "delivered"
        assert delivered.delivered_at is not None
        assert replayer.replay_undelivered() == ()
        assert wake_events(reopened, "lead_wake.delivered") == [committed.wake_id]
    finally:
        reopened.close()


def test_mark_delivered_is_idempotent(database: Database) -> None:
    wakes = build_wakes(database)
    wake = wakes.commit(completed_turn())

    first = wakes.mark_delivered(wake.wake_id)
    second = wakes.mark_delivered(wake.wake_id)

    assert first.state == second.state == "delivered"
    assert first.delivered_at == second.delivered_at
    assert wake_events(database, "lead_wake.delivered") == [wake.wake_id]


def test_mark_delivered_rejects_an_unknown_wake(database: Database) -> None:
    wakes = build_wakes(database)
    with pytest.raises(KeyError):
        wakes.mark_delivered("wake-missing")


def backdate_signal(
    database: Database,
    wake_id: str,
    *,
    seconds_ago: float,
    event_type: str = "lead_wake.signaled",
) -> None:
    """Move a signal-ish event's ``occurred_at`` into the past.

    ``mark_signaled``/``mark_resignaled`` journal against real wall-clock
    time (``EventInput.occurred_at``'s own default), not the injectable
    fake clock this file's fixtures use for the outbox rows themselves --
    so ``awaiting_ack`` tests must age the event directly.
    """

    stamp = (datetime.now(UTC) - timedelta(seconds=seconds_ago)).isoformat()
    database.execute(
        "UPDATE events SET occurred_at = ? "
        "WHERE event_type = ? AND aggregate_id = ?",
        (stamp, event_type, wake_id),
    )


def test_mark_signaled_moves_pending_to_signaled_with_event(
    database: Database,
) -> None:
    wakes = build_wakes(database)
    wake = wakes.commit(completed_turn())

    signaled = wakes.mark_signaled(wake.wake_id, consumer_ref="cmux:ws/surf:orch")

    assert signaled.state == "signaled"
    assert signaled.delivered_at is None
    events = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND aggregate_id = ?",
        ("lead_wake.signaled", wake.wake_id),
    ).fetchall()
    assert len(events) == 1
    payload = json.loads(events[0]["payload_json"])
    assert payload == {"consumer_ref": "cmux:ws/surf:orch"}


def test_mark_signaled_is_a_noop_outside_pending(database: Database) -> None:
    wakes = build_wakes(database)
    wake = wakes.commit(completed_turn())
    delivered = wakes.mark_delivered(wake.wake_id)

    unchanged = wakes.mark_signaled(wake.wake_id, consumer_ref="cmux:x")

    assert unchanged.state == delivered.state == "delivered"
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?",
            ("lead_wake.signaled",),
        )
        == 0
    )


def test_mark_delivered_accepts_a_signaled_wake_and_records_consumer(
    database: Database,
) -> None:
    wakes = build_wakes(database)
    wake = wakes.commit(completed_turn())
    wakes.mark_signaled(wake.wake_id, consumer_ref="cmux:ws/surf:orch")

    delivered = wakes.mark_delivered(wake.wake_id, consumer="cmux:ws/surf:orch")

    assert delivered.state == "delivered"
    assert delivered.delivered_at is not None
    payload = json.loads(
        database.execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "AND aggregate_id = ?",
            ("lead_wake.delivered", wake.wake_id),
        ).fetchone()["payload_json"]
    )
    assert payload == {"consumer": "cmux:ws/surf:orch"}


def test_signaled_lists_only_signaled_rows(database: Database) -> None:
    wakes = build_wakes(database)
    pending_wake = wakes.commit(completed_turn())
    signaled_wake = wakes.commit(completed_turn(turn_key="evt-terminal-2"))
    wakes.mark_signaled(signaled_wake.wake_id, consumer_ref="cmux:x")

    assert [item.wake_id for item in wakes.pending()] == [pending_wake.wake_id]
    assert [item.wake_id for item in wakes.signaled()] == [signaled_wake.wake_id]


def test_replay_undelivered_includes_signaled_rows(database: Database) -> None:
    wakes = build_wakes(database)
    pending_wake = wakes.commit(completed_turn())
    signaled_wake = wakes.commit(completed_turn(turn_key="evt-terminal-2"))
    wakes.mark_signaled(signaled_wake.wake_id, consumer_ref="cmux:x")

    replayed = {item.wake_id for item in wakes.replay_undelivered()}

    assert replayed == {pending_wake.wake_id, signaled_wake.wake_id}


def test_awaiting_ack_derives_from_the_signaled_event_age(
    database: Database,
) -> None:
    wakes = build_wakes(database)
    fresh = wakes.commit(completed_turn())
    stale = wakes.commit(completed_turn(turn_key="evt-terminal-2"))
    wakes.mark_signaled(fresh.wake_id, consumer_ref="cmux:x")
    wakes.mark_signaled(stale.wake_id, consumer_ref="cmux:x")
    backdate_signal(database, stale.wake_id, seconds_ago=120)

    overdue = wakes.awaiting_ack(older_than_seconds=60)

    assert [item.wake_id for item in overdue] == [stale.wake_id]


def test_awaiting_ack_ignores_pending_and_delivered_rows(
    database: Database,
) -> None:
    wakes = build_wakes(database)
    pending_wake = wakes.commit(completed_turn())
    delivered_wake = wakes.commit(completed_turn(turn_key="evt-terminal-2"))
    wakes.mark_delivered(delivered_wake.wake_id)
    backdate_signal(
        database,
        pending_wake.wake_id,
        seconds_ago=999,
        event_type="lead_wake.committed",
    )
    backdate_signal(
        database,
        delivered_wake.wake_id,
        seconds_ago=999,
        event_type="lead_wake.delivered",
    )

    assert wakes.awaiting_ack(older_than_seconds=1) == ()


def test_mark_resignaled_repairs_without_leaving_it_re_eligible_immediately(
    database: Database,
) -> None:
    wakes = build_wakes(database)
    wake = wakes.commit(completed_turn())
    wakes.mark_signaled(wake.wake_id, consumer_ref="cmux:x")
    backdate_signal(database, wake.wake_id, seconds_ago=120)
    assert [item.wake_id for item in wakes.awaiting_ack(older_than_seconds=60)] == [
        wake.wake_id
    ]

    resignaled = wakes.mark_resignaled(wake.wake_id, consumer_ref="cmux:x")

    assert resignaled.state == "signaled"
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'lead_wake.resignaled' "
            "AND aggregate_id = ?",
            (wake.wake_id,),
        )
        == 1
    )
    # The repair's own fresh event resets the age clock: the same row is
    # not immediately re-eligible for another resignal.
    assert wakes.awaiting_ack(older_than_seconds=60) == ()


def test_mark_resignaled_is_a_noop_outside_signaled(database: Database) -> None:
    wakes = build_wakes(database)
    wake = wakes.commit(completed_turn())

    unchanged = wakes.mark_resignaled(wake.wake_id, consumer_ref="cmux:x")

    assert unchanged.state == "pending"
    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'lead_wake.resignaled'"
        )
        == 0
    )


def test_pending_filters_by_project(database: Database) -> None:
    wakes = build_wakes(database)
    demo = wakes.commit(completed_turn())
    wakes.commit(
        completed_turn(project_key="other", cell_id="cell-other", turn_key="evt-9")
    )

    assert [wake.wake_id for wake in wakes.pending("demo")] == [demo.wake_id]
    assert len(wakes.pending()) == 2


class RecordingTransport:
    """Async delivery transport with scriptable per-call outcomes."""

    def __init__(self, outcomes: list[bool] | None = None) -> None:
        self.delivered: list[str] = []
        self.outcomes = outcomes

    async def __call__(self, wake: TerminalWake) -> bool:
        outcome = True if not self.outcomes else self.outcomes.pop(0)
        if outcome:
            self.delivered.append(wake.wake_id)
        return outcome


@pytest.mark.asyncio
async def test_commit_sets_the_delivery_signal(database: Database) -> None:
    from hermes_orchestrator.lead_wakes import LeadWakeDelivery

    wakes = build_wakes(database)
    delivery = LeadWakeDelivery(wakes)

    assert not delivery.signal.is_set()
    wakes.commit(completed_turn())
    assert delivery.signal.is_set()


@pytest.mark.asyncio
async def test_drain_delivers_pending_wakes_and_acknowledges(
    database: Database,
) -> None:
    from hermes_orchestrator.lead_wakes import LeadWakeDelivery

    wakes = build_wakes(database)
    transport = RecordingTransport()
    delivery = LeadWakeDelivery(wakes, transport=transport)
    first = wakes.commit(completed_turn())
    second = wakes.commit(completed_turn(turn_key="evt-terminal-2"))

    delivered = await delivery.drain()

    assert delivered == (first.wake_id, second.wake_id)
    assert not delivery.signal.is_set()
    assert wakes.pending() == ()
    assert await delivery.drain() == ()


@pytest.mark.asyncio
async def test_drain_without_transport_keeps_rows_pending(
    database: Database,
) -> None:
    from hermes_orchestrator.lead_wakes import LeadWakeDelivery

    wakes = build_wakes(database)
    delivery = LeadWakeDelivery(wakes)
    wake = wakes.commit(completed_turn())

    assert await delivery.drain() == ()
    assert not delivery.signal.is_set()
    assert [pending.wake_id for pending in wakes.pending()] == [wake.wake_id]


@pytest.mark.asyncio
async def test_failed_transport_leaves_the_row_pending_for_retry(
    database: Database,
) -> None:
    from hermes_orchestrator.lead_wakes import LeadWakeDelivery

    wakes = build_wakes(database)
    transport = RecordingTransport(outcomes=[False, True])
    delivery = LeadWakeDelivery(wakes, transport=transport)
    wake = wakes.commit(completed_turn())

    assert await delivery.drain() == ()
    assert [pending.wake_id for pending in wakes.pending()] == [wake.wake_id]
    assert await delivery.drain() == (wake.wake_id,)
    assert wakes.pending() == ()


@pytest.mark.asyncio
async def test_replay_startup_signals_undelivered_rows_once(
    tmp_path: Path,
) -> None:
    from hermes_orchestrator.lead_wakes import LeadWakeDelivery

    first_database = Database.open(tmp_path / "state.db")
    try:
        build_wakes(first_database).commit(completed_turn())
    finally:
        first_database.close()

    reopened = Database.open(tmp_path / "state.db")
    try:
        wakes = build_wakes(reopened)
        transport = RecordingTransport()
        delivery = LeadWakeDelivery(wakes, transport=transport)

        assert delivery.replay_startup() == 1
        assert delivery.signal.is_set()
        assert len(await delivery.drain()) == 1
        assert delivery.replay_startup() == 0
        assert not delivery.signal.is_set()
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_blocked_and_capped_commits_do_not_arm_the_signal(
    database: Database,
) -> None:
    from hermes_orchestrator.lead_wakes import LeadWakeDelivery

    wakes = build_wakes(database)
    delivery = LeadWakeDelivery(wakes)

    wakes.commit(completed_turn(kind="blocked", reason="start_unconfirmed"))
    wakes.commit(
        completed_turn(
            kind="provider_capped",
            reason="subscription_limit:fable",
            turn_key="evt-terminal-2",
        )
    )

    # A fast-failing lead start must keep the supervisor interval as its
    # retry backoff; only forward progress ends the wait early.
    assert not delivery.signal.is_set()
    assert len(wakes.pending()) == 2
    wakes.commit(completed_turn(turn_key="evt-terminal-3"))
    assert delivery.signal.is_set()


@pytest.mark.asyncio
async def test_raising_transport_ends_the_pass_without_escaping(
    database: Database,
) -> None:
    from hermes_orchestrator.lead_wakes import LeadWakeDelivery

    wakes = build_wakes(database)

    async def explode(wake: TerminalWake) -> bool:
        raise RuntimeError("transport is down")

    delivery = LeadWakeDelivery(wakes, transport=explode)
    wake = wakes.commit(completed_turn())

    assert await delivery.drain() == ()
    assert [pending.wake_id for pending in wakes.pending()] == [wake.wake_id]


class RefTransport:
    """Async transport that proves a specific consumer ref (INFRA-181)."""

    def __init__(self, ref: str | None = "cmux:ws/surf:orch") -> None:
        self.ref = ref
        self.calls: list[str] = []

    async def __call__(self, wake: TerminalWake) -> str | None:
        self.calls.append(wake.wake_id)
        return self.ref


@pytest.mark.asyncio
async def test_drain_with_require_ack_marks_signaled_not_delivered(
    database: Database,
) -> None:
    from hermes_orchestrator.lead_wakes import LeadWakeDelivery

    wakes = build_wakes(database)
    transport = RefTransport()
    delivery = LeadWakeDelivery(wakes, transport=transport, require_ack=True)
    wake = wakes.commit(completed_turn())

    delivered = await delivery.drain()

    assert delivered == (wake.wake_id,)
    assert wakes.get(wake.wake_id).state == "signaled"
    assert wakes.pending() == ()


@pytest.mark.asyncio
async def test_drain_legacy_bool_transport_wraps_to_the_command_consumer_ref(
    database: Database,
) -> None:
    from hermes_orchestrator.lead_wakes import LeadWakeDelivery

    wakes = build_wakes(database)
    transport = RecordingTransport()
    delivery = LeadWakeDelivery(wakes, transport=transport)
    wake = wakes.commit(completed_turn())

    assert await delivery.drain() == (wake.wake_id,)
    assert wakes.get(wake.wake_id).state == "delivered"
    payload = json.loads(
        database.execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "AND aggregate_id = ?",
            ("lead_wake.delivered", wake.wake_id),
        ).fetchone()["payload_json"]
    )
    assert payload == {"consumer": "command"}


@pytest.mark.asyncio
async def test_drain_resignals_an_overdue_signaled_row_once(
    database: Database,
) -> None:
    from hermes_orchestrator.lead_wakes import LeadWakeDelivery

    wakes = build_wakes(database)
    transport = RefTransport()
    delivery = LeadWakeDelivery(
        wakes,
        transport=transport,
        require_ack=True,
        resignal_after_seconds=60,
    )
    wake = wakes.commit(completed_turn())
    wakes.mark_signaled(wake.wake_id, consumer_ref="cmux:ws/surf:orch")
    backdate_signal(database, wake.wake_id, seconds_ago=120)

    delivered = await delivery.drain()

    # The row was already signaled, not fresh pending: drain's return
    # tuple names only rows that reached a terminal state THIS call.
    assert delivered == ()
    assert transport.calls == [wake.wake_id]
    assert wakes.get(wake.wake_id).state == "signaled"
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'lead_wake.resignaled' AND aggregate_id = ?",
            (wake.wake_id,),
        )
        == 1
    )
    # Not overdue again immediately after its own repair.
    assert wakes.awaiting_ack(older_than_seconds=60) == ()

    # A second drain within the backoff window does not resignal again.
    await delivery.drain()
    assert transport.calls == [wake.wake_id]
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'lead_wake.resignaled' AND aggregate_id = ?",
            (wake.wake_id,),
        )
        == 1
    )


@pytest.mark.asyncio
async def test_drain_does_not_resignal_a_recently_signaled_row(
    database: Database,
) -> None:
    from hermes_orchestrator.lead_wakes import LeadWakeDelivery

    wakes = build_wakes(database)
    transport = RefTransport()
    delivery = LeadWakeDelivery(
        wakes,
        transport=transport,
        require_ack=True,
        resignal_after_seconds=300,
    )
    wake = wakes.commit(completed_turn())
    wakes.mark_signaled(wake.wake_id, consumer_ref="cmux:ws/surf:orch")

    await delivery.drain()

    assert transport.calls == []
    assert wakes.get(wake.wake_id).state == "signaled"


class FakeNotifyProcess:
    """Scriptable stand-in for the spawned Hermes consumer command."""

    def __init__(self, *, returncode: int = 0, hang: bool = False) -> None:
        self.returncode = returncode
        self._hang = hang
        self.stdin_payload: bytes | None = None
        self.killed = False

    async def communicate(
        self, data: bytes | None = None
    ) -> tuple[bytes, bytes]:
        self.stdin_payload = data
        if self._hang:
            import asyncio

            await asyncio.sleep(3600)
        return b"", b""

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        return self.returncode


def notify_factory(process: FakeNotifyProcess) -> tuple[object, list[tuple]]:
    calls: list[tuple] = []

    async def factory(*argv: str, **kwargs: object) -> FakeNotifyProcess:
        calls.append(argv)
        return process

    return factory, calls


@pytest.mark.asyncio
async def test_command_transport_pushes_wake_id_and_accepts_zero_exit(
    database: Database,
) -> None:
    import json

    from hermes_orchestrator.lead_wakes import CommandWakeTransport

    wake = build_wakes(database).commit(completed_turn())
    process = FakeNotifyProcess(returncode=0)
    factory, calls = notify_factory(process)
    transport = CommandWakeTransport(
        ("hermes-notify", "--wake"), process_factory=factory
    )

    assert await transport(wake) is True
    assert calls == [("hermes-notify", "--wake")]
    assert process.stdin_payload is not None
    payload = json.loads(process.stdin_payload.decode("utf-8"))
    # wake_id is the consumer's idempotency key; the payload carries
    # orchestration metadata only.
    assert payload["wake_id"] == wake.wake_id
    assert payload["kind"] == "completed"
    assert payload["turn_key"] == "evt-terminal-1"
    assert set(payload) == set(wake.as_dict())


@pytest.mark.asyncio
async def test_command_transport_rejects_nonzero_exit(
    database: Database,
) -> None:
    from hermes_orchestrator.lead_wakes import CommandWakeTransport

    wake = build_wakes(database).commit(completed_turn())
    factory, _ = notify_factory(FakeNotifyProcess(returncode=1))
    transport = CommandWakeTransport(("hermes-notify",), process_factory=factory)

    assert await transport(wake) is False


@pytest.mark.asyncio
async def test_command_transport_timeout_kills_and_reports_unaccepted(
    database: Database,
) -> None:
    from hermes_orchestrator.lead_wakes import CommandWakeTransport

    wake = build_wakes(database).commit(completed_turn())
    process = FakeNotifyProcess(hang=True)
    factory, _ = notify_factory(process)
    transport = CommandWakeTransport(
        ("hermes-notify",), process_factory=factory, timeout_seconds=0.01
    )

    assert await transport(wake) is False
    assert process.killed


def test_command_transport_requires_a_command() -> None:
    from hermes_orchestrator.lead_wakes import CommandWakeTransport

    with pytest.raises(ValueError):
        CommandWakeTransport(())
    with pytest.raises(ValueError):
        CommandWakeTransport(("hermes-notify",), timeout_seconds=0)


WAKE_NOW = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)


STOPPED_AT = (WAKE_NOW + timedelta(minutes=1)).isoformat()


def seed_work_ready(database: Database, **overrides: object) -> None:
    """An ACTIVE development seat, IDLE by its own durable proof (its
    latest assignment acknowledged, no child or continuation
    outstanding), one queued admitted issue, and a fresh green resource
    sample: every predicate of ``commit_work_ready`` satisfied."""

    now = WAKE_NOW.isoformat()
    seed: dict[str, object] = {
        "lane_role": "development",
        "cell_state": "active",
        "assignment_state": "acknowledged",
        "issue_id": "INFRA-211",
        "priority": 1,
        "dependency_ready": 1,
        "pressure": "green",
        # A Stop strictly newer than the acknowledgement above is the
        # only positive proof the turn ended; None models a foreground
        # turn still running.
        "stopped_at": STOPPED_AT,
    }
    seed.update(overrides)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, lane_role, state, "
            "profile_alias, session_id, created_at, updated_at) VALUES "
            "('cell-demo', 'demo', ?, ?, 'max-a', ?, ?, ?)",
            (seed["lane_role"], seed["cell_state"], str(SESSION_ID), now, now),
        )
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, state, "
            "instruction_id, dependency_ready, overlap_risk, admitted_at, "
            "updated_at) VALUES (?, 'demo', ?, 'queued', 'chat-1', ?, 0, ?, ?)",
            (seed["issue_id"], seed["priority"], seed["dependency_ready"], now, now),
        )
        connection.execute(
            "INSERT INTO lead_assignments(assignment_id, schema_version, "
            "project_key, issue_id, cell_id, session_id, profile_alias, "
            "instruction_id, queue_transition, state, created_at, updated_at, "
            "acknowledged_at) VALUES ('assign-prior', 1, 'demo', 'INFRA-210', "
            "'cell-demo', ?, 'max-a', 'chat-0', 'queued->in_development', ?, "
            "?, ?, ?)",
            (
                str(SESSION_ID),
                seed["assignment_state"],
                now,
                now,
                # A published packet is handed over but NOT yet consumed,
                # so it carries no acknowledgement stamp.
                now if seed["assignment_state"] == "acknowledged" else None,
            ),
        )
        connection.execute(
            "INSERT INTO resource_samples(sample_id, sampled_at, pressure, "
            "available_memory_bytes, total_memory_bytes, swap_used_bytes, "
            "load_one, logical_cpus, disk_json, managed_rss_bytes) "
            "VALUES ('sample-1', ?, ?, 1, 2, 0, 0.1, 8, '{}', 0)",
            (now, seed["pressure"]),
        )
        if seed["stopped_at"] is not None:
            connection.execute(
                "INSERT INTO events(event_id, event_type, aggregate_type, "
                "aggregate_id, occurred_at, actor, payload_json) VALUES "
                "('evt-stop', 'lead_turn.stopped', 'lead_session', ?, ?, "
                "'lead', '{}')",
                (str(SESSION_ID), seed["stopped_at"]),
            )




def test_an_idle_seat_with_runnable_work_wakes_exactly_once(
    database: Database,
) -> None:
    """Every other kind fires because a turn ENDED, so an idle seat was
    never told safe work remained. The turn key is the runnable SET, so
    re-evaluating an unchanged condition commits nothing."""

    seed_work_ready(database)
    wakes = build_wakes(database)

    first = wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6)
    again = wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6)

    assert first is not None
    assert first.kind == "work_ready"
    assert again is not None
    assert again.wake_id == first.wake_id
    assert wake_events(database, "lead_wake.committed") == ["wake-1"]


def test_work_ready_wake_lists_every_runnable_issue_up_to_headroom(
    database: Database,
) -> None:
    """INFRA-215: an idle seat with more admitted runnable work than one
    lane can hold is told about EVERY issue safe to pick up right now,
    capped at the development-lane headroom -- not merely the first
    runnable issue it finds."""

    seed_work_ready(database, issue_id="INFRA-211")
    now = WAKE_NOW.isoformat()
    with database.transaction() as connection:
        # Six more queued, dependency-ready issues -- seven runnable in
        # total together with INFRA-211 above.
        for index in range(212, 218):
            connection.execute(
                "INSERT INTO admitted_issues(issue_id, project_key, "
                "priority, state, instruction_id, dependency_ready, "
                "overlap_risk, admitted_at, updated_at) VALUES "
                "(?, 'demo', 1, 'queued', ?, 1, 0, ?, ?)",
                (f"INFRA-{index}", f"chat-{index}", now, now),
            )
        # One issue already occupying a Builder worker slot: headroom is
        # therefore 6 - 1 = 5, strictly less than the 7 runnable issues.
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, "
            "priority, state, instruction_id, dependency_ready, "
            "overlap_risk, admitted_at, updated_at) VALUES "
            "('INFRA-200', 'demo', 1, 'in_development', 'chat-200', 1, 0, "
            "?, ?)",
            (now, now),
        )
        connection.execute(
            "INSERT INTO work_claims("
            "claim_id, project_key, issue_id, cell_id, role, child_lane, "
            "state, opened_at, updated_at) VALUES "
            "('claim-200', 'demo', 'INFRA-200', 'cell-demo', 'development', "
            "'', 'active', ?, ?)",
            (now, now),
        )
        # INFRA-359: worker capacity is now purely per-EXECUTION -- a
        # live ``lead_children`` row for the seat's own (only active)
        # session is what actually consumes the slot the lead wake's
        # headroom must see; the work claim above is retention only.
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, execution, "
            "state, started_at, completed_at, tool_use_id) VALUES "
            "(?, 'child-200', 1, 'started', ?, NULL, NULL)",
            (str(SESSION_ID), now),
        )
    wakes = build_wakes(database)

    wake = wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6)

    assert wake is not None
    assert wake.kind == "work_ready"
    expected = ("INFRA-211", "INFRA-212", "INFRA-213", "INFRA-214", "INFRA-215")
    assert wake.issue_id == expected[0]
    assert work_ready_issue_ids(wake.turn_key, wake.issue_id) == expected


def test_a_paused_project_never_gets_an_automatic_work_ready_wake(
    database: Database,
) -> None:
    """INFRA-327: a durable operator pause is checked AFTER the cell/idle
    predicates and before anything is stamped or committed -- no wake, no
    row, no event."""

    seed_work_ready(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_pauses(project_key, reason, actor, paused_at) "
            "VALUES ('demo', 'operator halt', 'operator', ?)",
            (WAKE_NOW.isoformat(),),
        )
    wakes = build_wakes(database)

    assert wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6) is None
    assert wake_events(database, "lead_wake.committed") == []


def test_system_held_never_gets_an_automatic_work_ready_wake(
    database: Database,
) -> None:
    """INFRA-330: a durable system wind-down/off holds this automatic
    replenishment wake exactly like a project pause does -- checked
    right after it, before anything is stamped or committed."""

    seed_work_ready(database)
    request_wind_down(
        database,
        events=EventStore(database),
        actor="operator",
        reason="shift over",
    )
    wakes = build_wakes(database)

    assert wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6) is None
    assert wake_events(database, "lead_wake.committed") == []


def test_system_held_wake_commits_once_resumed(database: Database) -> None:
    """The same held seat gets its automatic replenishment wake back
    once ``request_resume`` + ``complete_resume`` settle the durable row
    back to ``on`` -- no operator pause or other durable state is
    touched by wind-down/resume, so the seat's own predicates are
    exactly as they were."""

    seed_work_ready(database)
    events = EventStore(database)
    request_wind_down(database, events=events, actor="operator", reason="shift over")
    wakes = build_wakes(database)
    assert wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6) is None

    request_resume(database, events=events, actor="operator", reason="back online")
    complete_resume(database, events=events)

    wake = wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6)
    assert wake is not None
    assert wake.kind == "work_ready"


def test_committed_work_ready_wake_carries_the_stamped_revision(
    database: Database,
) -> None:
    """The committed wake's ``intent_revision`` equals
    :func:`work_ready_revision` over the runnable set, and the turn key
    is ``work-ready:<ids>#<rev[:16]>-<graph fingerprint[:12]>`` (INFRA-
    340: the graph-eligibility fingerprint is folded in alongside the
    intent revision, so the turn key alone still dedupes both axes)."""

    seed_work_ready(database)
    wakes = build_wakes(database)

    wake = wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6)

    assert wake is not None
    expected_revision = work_ready_revision(
        database,
        project_key="demo",
        session_id=str(SESSION_ID),
        issue_ids=("INFRA-211",),
    )
    _eligible, expected_fingerprint = work_ready_graph_eligibility(
        database,
        project_key="demo",
        issue_ids=("INFRA-211",),
        now=WAKE_NOW,
        slot_limit=6,
    )
    assert wake.intent_revision == expected_revision
    assert wake.turn_key == (
        f"work-ready:INFRA-211#{expected_revision[:16]}-{expected_fingerprint[:12]}"
    )


def test_a_revision_change_re_commits_a_new_wake_while_unchanged_dedups(
    database: Database,
) -> None:
    """INFRA-215's dedup-on-unchanged-set behavior still holds, but
    INFRA-327 layers the intent revision on top: once the revision moves
    (here, the admitted instruction changes) the SAME runnable set is a
    NEW turn identity and a second, distinct wake is committed."""

    seed_work_ready(database)
    wakes = build_wakes(database)

    first = wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6)
    assert first is not None

    unchanged = wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6)
    assert unchanged is not None
    assert unchanged.wake_id == first.wake_id

    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET instruction_id = 'chat-1-revised' "
            "WHERE issue_id = 'INFRA-211' AND project_key = 'demo'",
        )

    second = wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6)

    assert second is not None
    assert second.wake_id != first.wake_id
    assert second.intent_revision != first.intent_revision


def _seed_graph_parked_issue(
    database: Database, *, blocked_issue: str, blocking_issue: str
) -> None:
    """``blocked_issue`` (already admitted ``queued``/``dependency_ready``
    by the caller, e.g. via ``seed_work_ready``) durable-graph-parks on
    ``blocking_issue`` through a real ``work_edges`` prerequisite --
    exactly the September finding's shape (339 resource-blocked by
    338): ``admitted_issues.dependency_ready`` is a queue-only flag with
    no notion of this edge at all, so only the graph parks it."""

    now = WAKE_NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state, instruction_id, dependency_ready, overlap_risk, "
            "admitted_at, updated_at) VALUES (?, 'demo', 1, "
            "'in_development', ?, 1, 0, ?, ?)",
            (blocking_issue, f"chat-{blocking_issue}", now, now),
        )
    WorkGraphStore(database, events=EventStore(database)).upsert_edge(
        from_node=f"issue:{blocking_issue}",
        to_node=f"issue:{blocked_issue}",
        project_key="demo",
    )


def test_a_graph_parked_issue_never_gets_a_work_ready_wake(
    database: Database,
) -> None:
    """INFRA-340: the observed generation58 mismatch -- 339 was
    resource-blocked by 338 in the graph, yet terminal wakes repeatedly
    called it runnable from queue rank. Sharing the graph's own
    eligibility predicate means repeated ticks against the unchanged
    park commit NOTHING: no row, no event, however many times this
    runs."""

    seed_work_ready(database, issue_id="INFRA-339")
    _seed_graph_parked_issue(
        database, blocked_issue="INFRA-339", blocking_issue="INFRA-338"
    )
    wakes = build_wakes(database)

    assert wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6) is None
    assert wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6) is None
    assert wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6) is None
    assert wake_events(database, "lead_wake.committed") == []


def test_releasing_the_graph_park_produces_exactly_one_wake(
    database: Database,
) -> None:
    """The blocking prerequisite settling (338 -> done) releases the
    graph park and produces exactly one ``work_ready`` wake -- a
    release produces one useful wake, never a backlog."""

    seed_work_ready(database, issue_id="INFRA-339")
    _seed_graph_parked_issue(
        database, blocked_issue="INFRA-339", blocking_issue="INFRA-338"
    )
    wakes = build_wakes(database)
    assert wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6) is None

    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' "
            "WHERE issue_id = 'INFRA-338' AND project_key = 'demo'",
        )

    wake = wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6)

    assert wake is not None
    assert wake.kind == "work_ready"
    assert work_ready_issue_ids(wake.turn_key, wake.issue_id) == ("INFRA-339",)
    assert wake_events(database, "lead_wake.committed") == [wake.wake_id]


def test_replaying_the_release_tick_produces_no_further_wake(
    database: Database,
) -> None:
    """Replay does not spam: re-running the tick after the release
    already committed re-evaluates the identical graph state and
    dedups onto the existing turn identity -- no second row, no second
    event."""

    seed_work_ready(database, issue_id="INFRA-339")
    _seed_graph_parked_issue(
        database, blocked_issue="INFRA-339", blocking_issue="INFRA-338"
    )
    wakes = build_wakes(database)
    assert wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6) is None
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' "
            "WHERE issue_id = 'INFRA-338' AND project_key = 'demo'",
        )
    first = wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6)
    assert first is not None

    replay = wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6)

    assert replay is not None
    assert replay.wake_id == first.wake_id
    assert wake_events(database, "lead_wake.committed") == [first.wake_id]


def test_an_unchanged_fingerprint_survives_a_database_reopen(
    database: Database,
) -> None:
    """INFRA-340: the graph-eligibility fingerprint is a pure function
    of durable rows, never process-local memory -- a parked issue
    re-evaluated after the ``Database`` itself is closed and reopened
    (restart consistency) still commits nothing."""

    seed_work_ready(database, issue_id="INFRA-339")
    _seed_graph_parked_issue(
        database, blocked_issue="INFRA-339", blocking_issue="INFRA-338"
    )
    wakes = build_wakes(database)
    assert wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6) is None

    path = database.path
    database.close()
    reopened = Database.open(path)
    try:
        reopened_wakes = build_wakes(reopened)
        assert reopened_wakes.commit_work_ready("demo", freshness_minutes=5,
            slot_limit=6,
        ) is None
        assert wake_events(reopened, "lead_wake.committed") == []
    finally:
        reopened.close()


def _start_a_child(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, state, started_at) "
            "VALUES (?, 'child-1', 'started', ?)",
            (str(SESSION_ID), WAKE_NOW.isoformat()),
        )


def _promise_a_continuation(database: Database) -> None:
    now = WAKE_NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_continuations(continuation_id, session_id, "
            "project_key, cell_id, condition, state, created_at, updated_at) "
            "VALUES ('cont-1', ?, 'demo', 'cell-demo', '1 outstanding', "
            "'waiting', ?, ?)",
            (str(SESSION_ID), now, now),
        )


def test_an_active_foreground_turn_is_never_treated_as_idle(
    database: Database,
) -> None:
    """Sol acce71fc: a lead running its OWN turn has an acknowledged
    assignment and zero child/continuation rows -- the same durable
    shape as an idle seat, because those tables track only background
    work around Stop. Without a Stop newer than that turn's start,
    nothing may be committed."""

    seed_work_ready(database, stopped_at=None)
    wakes = build_wakes(database)

    assert wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6) is None
    assert wake_events(database, "lead_wake.committed") == []


def test_the_same_turn_wakes_once_after_it_reaches_stop(
    database: Database,
) -> None:
    """The other half: once that identical seat records the existing
    unconditional Stop, the otherwise-unchanged runnable work commits
    and delivers exactly one wake."""

    seed_work_ready(database)
    wakes = build_wakes(database)

    wake = wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6)

    assert wake is not None
    assert wake.kind == "work_ready"
    assert wake_events(database, "lead_wake.committed") == [wake.wake_id]


# Sol 6c08a91e: a channel event created BEFORE the Stop in
# ``seed_work_ready``, so only its durable publication/acknowledgement
# transition can order it after that Stop.
CHANNEL_CONSUMED_AT = (WAKE_NOW + timedelta(minutes=2)).isoformat()
STOPPED_AGAIN_AT = (WAKE_NOW + timedelta(minutes=3)).isoformat()


def _seed_channel_event(
    database: Database,
    *,
    state: str,
    published_at: str | None = None,
    acked_at: str | None = None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_events(event_id, kind, packet_id, cell_id, "
            "session_id, state, attempts, created_at, updated_at, "
            "published_at, acked_at) VALUES ('chan-1', "
            "'HERMES_CORRECTION_READY', 'packet-1', 'cell-demo', ?, ?, 1, "
            "?, ?, ?, ?)",
            (
                str(SESSION_ID),
                state,
                WAKE_NOW.isoformat(),
                acked_at or published_at or WAKE_NOW.isoformat(),
                published_at,
                acked_at,
            ),
        )


def _record_a_newer_stop(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO events(event_id, event_type, aggregate_type, "
            "aggregate_id, occurred_at, actor, payload_json) VALUES "
            "('evt-stop-2', 'lead_turn.stopped', 'lead_session', ?, ?, "
            "'lead', '{}')",
            (str(SESSION_ID), STOPPED_AGAIN_AT),
        )


def test_a_channel_event_published_after_stop_keeps_the_seat_busy(
    database: Database,
) -> None:
    """Sol 6c08a91e: ``created_at`` is when the row was written, not
    when the input reached a lead. An event created before the last
    Stop but PUBLISHED after it starts a turn that Stop cannot have
    ended, so ordering by creation let a stale Stop look newest while a
    live turn ran."""

    seed_work_ready(database)
    _seed_channel_event(
        database, state="published", published_at=CHANNEL_CONSUMED_AT
    )
    wakes = build_wakes(database)

    assert wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6) is None
    assert wake_events(database, "lead_wake.committed") == []


def test_an_acknowledged_channel_event_keeps_the_seat_busy(
    database: Database,
) -> None:
    """Acknowledgement is what hands the packet to a foreground turn,
    yet it used to drop the event out of a ``state = 'published'``
    query at exactly that moment -- erasing the newest turn start on
    the strongest evidence one had occurred. It stays authoritative
    until a Stop newer than the acknowledgement arrives."""

    seed_work_ready(database)
    _seed_channel_event(database, state="acked", acked_at=CHANNEL_CONSUMED_AT)
    wakes = build_wakes(database)

    assert wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6) is None
    assert wake_events(database, "lead_wake.committed") == []


def test_a_stop_newer_than_the_acknowledgement_wakes_once(
    database: Database,
) -> None:
    """The other half: the otherwise-identical seat, once it records a
    Stop newer than that acknowledgement, is genuinely idle and commits
    exactly one ``work_ready`` wake."""

    seed_work_ready(database)
    _seed_channel_event(database, state="acked", acked_at=CHANNEL_CONSUMED_AT)
    _record_a_newer_stop(database)
    wakes = build_wakes(database)

    wake = wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6)

    assert wake is not None
    assert wake.kind == "work_ready"
    assert wake_events(database, "lead_wake.committed") == [wake.wake_id]


def test_an_unacknowledged_published_assignment_blocks_the_wake(
    database: Database,
) -> None:
    """Sol 3c73856e: a ``published`` assignment is work already handed
    to this lead and not yet consumed. Until it is acknowledged it
    contributes no start timestamp, and neither does its channel event
    while that event is still ``pending`` -- so an OLDER Stop won the
    ordering and a second ``work_ready`` landed on a seat that already
    held unconsumed work."""

    seed_work_ready(database, assignment_state="published")
    _seed_channel_event(database, state="pending")
    wakes = build_wakes(database)

    assert wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6) is None
    assert wake_events(database, "lead_wake.committed") == []


def _insert_published_assignment(
    database: Database, *, assignment_id: str, issue_id: str
) -> None:
    now = WAKE_NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments(assignment_id, schema_version, "
            "project_key, issue_id, cell_id, session_id, profile_alias, "
            "instruction_id, queue_transition, state, created_at, "
            "updated_at, acknowledged_at) VALUES (?, 1, 'demo', ?, "
            "'cell-demo', ?, 'max-a', 'chat-x', 'queued->in_development', "
            "'published', ?, ?, NULL)",
            (assignment_id, issue_id, str(SESSION_ID), now, now),
        )


def _insert_a_stop(database: Database, *, event_id: str, occurred_at: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO events(event_id, event_type, aggregate_type, "
            "aggregate_id, occurred_at, actor, payload_json) VALUES "
            "(?, 'lead_turn.stopped', 'lead_session', ?, ?, 'lead', '{}')",
            (event_id, str(SESSION_ID), occurred_at),
        )


def _insert_fallback_marker(
    database: Database, *, event_type: str, aggregate_id: str, occurred_at: str
) -> None:
    """A channel hub fallback marker (signalled or refused), journaled
    exactly the way ``ChannelHub._record_fallback_done`` does -- keyed
    by the channel event's own id as ``aggregate_id`` and stamped from
    an explicit, test-controlled ``occurred_at`` rather than the wall
    clock."""

    events = EventStore(database)
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type=event_type,
                aggregate_type="channel_event",
                aggregate_id=aggregate_id,
                payload={},
                occurred_at=occurred_at,
            ),
        )


def test_excluding_the_candidate_assignment_lets_an_idle_seat_prove_idle(
    database: Database,
) -> None:
    """INFRA-245: for a HERMES_ASSIGNMENT_READY event, the still
    ``published`` row IS the candidate assignment itself -- the
    unconditional existence check would always find its own row and
    return False before the comparison ever ran. Excluding that one
    assignment via ``exclude_assignment_id`` lets a seat with no other
    unconsumed work prove idle from the Stop alone."""

    _insert_published_assignment(
        database, assignment_id="assign-candidate", issue_id="INFRA-245"
    )
    _insert_a_stop(database, event_id="evt-stop-1", occurred_at=WAKE_NOW.isoformat())

    assert (
        seat_is_idle(
            database,
            str(SESSION_ID),
            exclude_assignment_id="assign-candidate",
        )
        is True
    )
    # Without the exclusion, the same row fails the seat closed --
    # this is exactly the pre-INFRA-245 behavior every OTHER caller
    # still relies on.
    assert seat_is_idle(database, str(SESSION_ID)) is False


def test_seat_is_idle_accepts_a_raw_connection(
    database: Database,
) -> None:
    """INFRA-245 (Sol correction): ``ChannelHub._claim_fallback`` must
    re-prove idleness on the SAME connection that holds its ``BEGIN
    IMMEDIATE`` write lock, not on a second connection through
    ``Database`` -- a second connection's read could race a write that
    lands between the proof and the claim. ``seat_is_idle`` therefore
    must accept a raw ``sqlite3.Connection`` (the type ``Database.
    transaction()`` yields) exactly as it accepts a ``Database``, and
    return the identical answer for the identical evidence."""

    _insert_published_assignment(
        database, assignment_id="assign-candidate", issue_id="INFRA-245"
    )
    _insert_a_stop(database, event_id="evt-stop-1", occurred_at=WAKE_NOW.isoformat())

    with database.transaction() as connection:
        assert (
            seat_is_idle(
                connection,
                str(SESSION_ID),
                exclude_assignment_id="assign-candidate",
            )
            is True
        )
        assert seat_is_idle(connection, str(SESSION_ID)) is False


def test_excluding_one_assignment_still_fails_closed_on_another_published_assignment(
    database: Database,
) -> None:
    """Excluding the candidate's own assignment must not blind the
    predicate to a genuinely different published assignment on the
    same session -- every OTHER published assignment still fails the
    seat closed."""

    _insert_published_assignment(
        database, assignment_id="assign-candidate", issue_id="INFRA-245"
    )
    _insert_published_assignment(
        database, assignment_id="assign-other", issue_id="INFRA-209"
    )
    _insert_a_stop(database, event_id="evt-stop-1", occurred_at=WAKE_NOW.isoformat())

    assert (
        seat_is_idle(
            database,
            str(SESSION_ID),
            exclude_assignment_id="assign-candidate",
        )
        is False
    )


def test_seat_is_idle_excludes_a_set_of_stalled_assignments_and_events(
    database: Database,
) -> None:
    """INFRA-245: the channel hub's fallback must weigh SEVERAL stalled
    packets in the same session against each other -- e.g. two stalled
    assignments, or a stalled assignment plus a stalled channel event
    -- so each one's own still-``published``/``pending`` row must not
    count as proof another stalled packet already reached a live turn.
    The plural ``exclude_assignment_ids``/``exclude_channel_event_ids``
    sets generalize the singular exclusions above: excluding the WHOLE
    stalled set lets an otherwise-idle seat prove idle, while a
    genuinely different, NON-excluded assignment or channel event still
    fails the seat closed."""

    _insert_published_assignment(
        database, assignment_id="assign-1", issue_id="INFRA-245-a"
    )
    _insert_published_assignment(
        database, assignment_id="assign-2", issue_id="INFRA-245-b"
    )
    # Newer than the Stop below, so this channel event alone is
    # genuine busy evidence unless it is excluded too.
    _seed_channel_event(
        database,
        state="published",
        published_at=(WAKE_NOW + timedelta(minutes=1)).isoformat(),
    )
    _insert_a_stop(database, event_id="evt-stop-1", occurred_at=WAKE_NOW.isoformat())

    # Excluding the whole stalled set (both assignments and the
    # channel event) proves the seat idle.
    assert (
        seat_is_idle(
            database,
            str(SESSION_ID),
            exclude_assignment_ids={"assign-1", "assign-2"},
            exclude_channel_event_ids={"chan-1"},
        )
        is True
    )

    # Excluding only ONE of the two stalled assignments still fails
    # closed on the other.
    assert (
        seat_is_idle(
            database,
            str(SESSION_ID),
            exclude_assignment_ids={"assign-1"},
            exclude_channel_event_ids={"chan-1"},
        )
        is False
    )

    # Excluding both assignments but NOT the stalled channel event
    # still fails closed on that genuinely newer publication.
    assert (
        seat_is_idle(
            database,
            str(SESSION_ID),
            exclude_assignment_ids={"assign-1", "assign-2"},
        )
        is False
    )


def test_seat_is_idle_counts_an_excluded_event_once_it_is_acked(
    database: Database,
) -> None:
    """INFRA-245 (Sol correction): a caller's exclusion set is a
    SNAPSHOT of ids taken once, up front. It must not entitle the
    predicate to suppress a row's evidence forever -- only while that
    row is STILL ``published``. Once the same id's row is acknowledged
    (proof of a genuinely new active turn), the exclusion must stop
    applying and its ``acked_at`` must count toward the started MAX,
    even though the id remains in ``exclude_channel_event_ids``."""

    _insert_a_stop(database, event_id="evt-stop-1", occurred_at=WAKE_NOW.isoformat())
    # Acked strictly AFTER the Stop -- durable proof of a new turn.
    _seed_channel_event(
        database,
        state="acked",
        acked_at=(WAKE_NOW + timedelta(minutes=1)).isoformat(),
    )

    # The exclusion must NOT suppress the now-acked row's evidence:
    # the seat is busy despite "chan-1" being in the exclusion set.
    assert (
        seat_is_idle(
            database, str(SESSION_ID), exclude_channel_event_ids={"chan-1"}
        )
        is False
    )

    # Sanity/contrast: while the SAME id's row is still published (not
    # yet acked), the exclusion DOES apply and the seat proves idle.
    with database.transaction() as connection:
        connection.execute("DELETE FROM channel_events WHERE event_id = 'chan-1'")
    _seed_channel_event(
        database, state="published", published_at=WAKE_NOW.isoformat()
    )
    assert (
        seat_is_idle(
            database, str(SESSION_ID), exclude_channel_event_ids={"chan-1"}
        )
        is True
    )


def test_seat_is_idle_treats_a_signalled_published_event_as_a_turn_start(
    database: Database,
) -> None:
    """INFRA-245 (Sol correction): a successful bounded fallback signal
    is turn-START evidence in its own right, and it must NEVER be
    hidden by the very exclusion set the channel hub's fallback scan
    uses to keep several stalled packets of one session from proving
    each other busy. ``chan-1`` here stands in for the earlier
    candidate the hub already signalled -- its own channel-events row
    is excluded (exactly as the hub excludes every stalled candidate's
    row from every OTHER candidate's idleness check), yet the
    ``channel_event.fallback_signalled`` marker still counts."""

    _insert_a_stop(database, event_id="evt-stop-1", occurred_at=WAKE_NOW.isoformat())
    _seed_channel_event(database, state="published", published_at=WAKE_NOW.isoformat())
    _insert_fallback_marker(
        database,
        event_type="channel_event.fallback_signalled",
        aggregate_id="chan-1",
        occurred_at=(WAKE_NOW + timedelta(minutes=1)).isoformat(),
    )

    # Even with "chan-1" excluded from the ordinary channel-events
    # evidence, the signal itself -- newer than the Stop -- proves the
    # seat busy.
    assert (
        seat_is_idle(
            database, str(SESSION_ID), exclude_channel_event_ids={"chan-1"}
        )
        is False
    )

    # Contrast: with no signal recorded at all, the same exclusion
    # correctly proves the seat idle.
    with database.transaction() as connection:
        connection.execute(
            "DELETE FROM events WHERE event_type = 'channel_event.fallback_signalled'"
        )
    assert (
        seat_is_idle(
            database, str(SESSION_ID), exclude_channel_event_ids={"chan-1"}
        )
        is True
    )


def test_seat_is_idle_ignores_a_refused_fallback(database: Database) -> None:
    """A refused send never reached a live turn and must contribute NO
    start evidence -- it releases the seat for the next stalled
    candidate rather than standing as busy evidence like a genuine
    signal does."""

    _insert_a_stop(database, event_id="evt-stop-1", occurred_at=WAKE_NOW.isoformat())
    _seed_channel_event(database, state="published", published_at=WAKE_NOW.isoformat())
    _insert_fallback_marker(
        database,
        event_type="channel_event.fallback_refused",
        aggregate_id="chan-1",
        occurred_at=(WAKE_NOW + timedelta(minutes=1)).isoformat(),
    )

    assert (
        seat_is_idle(
            database, str(SESSION_ID), exclude_channel_event_ids={"chan-1"}
        )
        is True
    )


def test_seat_is_idle_counts_any_signalled_attempt_of_a_published_event(
    database: Database,
) -> None:
    """INFRA-245 (Sol correction, packet 1): ``seat_is_idle`` briefly
    compared a ``channel_event.fallback_signalled`` marker's own
    ``payload_json.attempt`` against the channel event's CURRENT
    attempt (the count of ``channel_event.fallback_renewed`` markers),
    and discarded any marker whose attempt fell short. If a stale
    expired attempt is merely paused (not dead) and genuinely lands
    its terminal injection after a later scan already renewed the
    claim as a newer attempt, that filter threw away real turn-start
    evidence. A signalled marker for ANY attempt of a still-published
    channel event must count -- including a marker whose attempt
    number is far behind the event's current renewal count, and a
    legacy marker with no ``attempt`` key in its payload at all."""

    _insert_a_stop(database, event_id="evt-stop-1", occurred_at=WAKE_NOW.isoformat())
    _seed_channel_event(database, state="published", published_at=WAKE_NOW.isoformat())
    # Three renewals already happened (current attempt would be 3),
    # but the signalled marker below carries a much older attempt (0)
    # -- exactly the shape a stale, merely-delayed attempt's real,
    # late-arriving success would take.
    events = EventStore(database)
    with database.transaction() as connection:
        for attempt_no in (1, 2, 3):
            events.append(
                connection,
                EventInput(
                    event_type="channel_event.fallback_renewed",
                    aggregate_type="channel_event",
                    aggregate_id="chan-1",
                    payload={"attempt": attempt_no},
                    occurred_at=WAKE_NOW.isoformat(),
                ),
            )
        events.append(
            connection,
            EventInput(
                event_type="channel_event.fallback_signalled",
                aggregate_type="channel_event",
                aggregate_id="chan-1",
                payload={"attempt": 0},
                occurred_at=(WAKE_NOW + timedelta(minutes=1)).isoformat(),
            ),
        )

    # The stale attempt-0 marker still counts as turn-start evidence
    # even though it is nowhere near the current attempt (3).
    assert (
        seat_is_idle(
            database, str(SESSION_ID), exclude_channel_event_ids={"chan-1"}
        )
        is False
    )

    # A legacy marker with no "attempt" key in its payload at all
    # counts identically.
    with database.transaction() as connection:
        connection.execute(
            "DELETE FROM events WHERE event_type = "
            "'channel_event.fallback_signalled'"
        )
        events.append(
            connection,
            EventInput(
                event_type="channel_event.fallback_signalled",
                aggregate_type="channel_event",
                aggregate_id="chan-1",
                payload={},
                occurred_at=(WAKE_NOW + timedelta(minutes=1)).isoformat(),
            ),
        )
    assert (
        seat_is_idle(
            database, str(SESSION_ID), exclude_channel_event_ids={"chan-1"}
        )
        is False
    )


def test_an_acknowledged_assignment_and_newer_stop_wakes_once(
    database: Database,
) -> None:
    """The other half: once that same assignment is acknowledged and
    the foreground turn it started reaches a Stop newer than the
    consumption, the otherwise-identical runnable work commits and
    delivers exactly one wake."""

    seed_work_ready(database, assignment_state="acknowledged")
    _seed_channel_event(database, state="acked", acked_at=CHANNEL_CONSUMED_AT)
    _record_a_newer_stop(database)
    wakes = build_wakes(database)

    wake = wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6)

    assert wake is not None
    assert wake.kind == "work_ready"
    assert wake_events(database, "lead_wake.committed") == [wake.wake_id]


# Older than the assignment `seed_work_ready` writes, so recency
# ordering puts this one second and a LIMIT 1 guard never sees it.
ASSIGNED_EARLIER_AT = (WAKE_NOW - timedelta(minutes=1)).isoformat()


def _seed_an_older_assignment(
    database: Database, *, state: str, acknowledged_at: str | None = None
) -> None:
    """A second LIVE assignment on the same session, for a different
    issue. ``lead_assignments_live`` is unique by ``(issue_id,
    session_id)``, so this is an ordinary multi-lane seat, not a
    conflict with the row ``seed_work_ready`` already wrote."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments(assignment_id, schema_version, "
            "project_key, issue_id, cell_id, session_id, profile_alias, "
            "instruction_id, queue_transition, state, created_at, "
            "updated_at, acknowledged_at) VALUES ('assign-older', 1, "
            "'demo', 'INFRA-209', 'cell-demo', ?, 'max-a', 'chat-x', "
            "'queued->in_development', ?, ?, ?, ?)",
            (
                str(SESSION_ID),
                state,
                ASSIGNED_EARLIER_AT,
                acknowledged_at or ASSIGNED_EARLIER_AT,
                acknowledged_at,
            ),
        )


def test_an_older_published_assignment_is_not_hidden_by_a_newer_ack(
    database: Database,
) -> None:
    """Sol 62424477: one session holds several live assignments at once,
    so asking only for its NEWEST row let a newer acknowledged
    assignment hide an older still-unconsumed published packet, and the
    seat looked idle while holding work it had never taken up."""

    seed_work_ready(database, assignment_state="acknowledged")
    _seed_an_older_assignment(database, state="published")
    wakes = build_wakes(database)

    assert wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6) is None
    assert wake_events(database, "lead_wake.committed") == []


def test_every_live_assignment_acknowledged_then_a_newer_stop_wakes_once(
    database: Database,
) -> None:
    """The other half: with no published assignment left anywhere on the
    session and a Stop newer than EVERY consumption timestamp, the
    otherwise-identical runnable work commits exactly one wake."""

    seed_work_ready(database, assignment_state="acknowledged")
    _seed_an_older_assignment(
        database, state="acknowledged", acknowledged_at=CHANNEL_CONSUMED_AT
    )
    _record_a_newer_stop(database)
    wakes = build_wakes(database)

    wake = wakes.commit_work_ready("demo", freshness_minutes=5, slot_limit=6)

    assert wake is not None
    assert wake.kind == "work_ready"
    assert wake_events(database, "lead_wake.committed") == [wake.wake_id]


def _seed_active_development_cell(
    database: Database, *, cell_id: str = "cell-demo", project_key: str = "demo"
) -> None:
    now = WAKE_NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, lane_role, "
            "state, profile_alias, session_id, created_at, updated_at) "
            "VALUES (?, ?, 'development', 'active', 'max-a', ?, ?, ?)",
            (cell_id, project_key, str(SESSION_ID), now, now),
        )


def _make_packets(database: Database) -> SubagentPackets:
    return SubagentPackets(database, events=EventStore(database), now=lambda: WAKE_NOW)


def _create_packet(
    packets: SubagentPackets,
    *,
    issue_id: str,
    allowed_files: tuple[str, ...],
    cell_id: str = "cell-demo",
    depends_on: tuple[str, ...] = (),
):
    return packets.create(
        issue_id=issue_id,
        project_key="demo",
        cell_id=cell_id,
        session_id=str(SESSION_ID),
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=allowed_files,
        worktree="/work/demo",
        depends_on=depends_on,
        red_test="tests/test_packet.py::test_red",
        verification=("uv run pytest tests/test_packet.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )


def _seed_a_released_dependent(
    database: Database, *, issue_id: str = "INFRA-260"
) -> str:
    """A dependency + dependent packet pair with the dependency already
    ``accepted`` -- the dependent is a genuinely released ``planned``
    packet. Returns the dependent's packet id."""

    packets = _make_packets(database)
    dependency = _create_packet(
        packets, issue_id=issue_id, allowed_files=("src/hermes_orchestrator/dep.py",)
    )
    dependent = _create_packet(
        packets,
        issue_id=issue_id,
        allowed_files=("src/hermes_orchestrator/dependent.py",),
        depends_on=(dependency.packet_id,),
    )
    packets.reserve(
        dependency.packet_id, session_id=str(SESSION_ID), tool_use_id="tool-dep"
    )
    packets.settle(
        dependency.packet_id, outcome="completed", tool_use_id="tool-dep"
    )
    packets.accept(dependency.packet_id, evidence={"diff_scope": ["dep.py"]})
    return dependent.packet_id


def test_commit_packets_released_wakes_once_per_released_packet(
    database: Database,
) -> None:
    """INFRA-253: the dependency-release watchdog sweep wakes an idle
    seat once per released packet, keyed so a repeated sweep against an
    unchanged ledger recommits nothing."""

    _seed_active_development_cell(database)
    _insert_a_stop(database, event_id="evt-stop-packets", occurred_at=STOPPED_AT)
    dependent_id = _seed_a_released_dependent(database)
    wakes = build_wakes(database)

    first = wakes.commit_packets_released("demo")

    assert len(first) == 1
    assert first[0].kind == "work_ready"
    assert first[0].turn_key == f"packet-ready:{dependent_id}"
    assert first[0].issue_id == "INFRA-260"
    assert wake_events(database, "lead_wake.committed") == [first[0].wake_id]

    again = wakes.commit_packets_released("demo")

    assert again == ()
    assert wake_events(database, "lead_wake.committed") == [first[0].wake_id]


def test_commit_packets_released_is_silent_for_a_busy_seat(
    database: Database,
) -> None:
    """A turn started after the last Stop is not idle -- the released
    packet is left for that turn's own reservation to discover."""

    _seed_active_development_cell(database)
    _insert_a_stop(
        database, event_id="evt-stop-packets", occurred_at=WAKE_NOW.isoformat()
    )
    started_after_stop = (WAKE_NOW + timedelta(minutes=1)).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments(assignment_id, schema_version, "
            "project_key, issue_id, cell_id, session_id, profile_alias, "
            "instruction_id, queue_transition, state, created_at, "
            "updated_at, acknowledged_at) VALUES ('assign-busy-packets', 1, "
            "'demo', 'INFRA-259', 'cell-demo', ?, 'max-a', 'chat-259', "
            "'queued->in_development', 'acknowledged', ?, ?, ?)",
            (
                str(SESSION_ID),
                started_after_stop,
                started_after_stop,
                started_after_stop,
            ),
        )
    _seed_a_released_dependent(database)
    wakes = build_wakes(database)

    assert wakes.commit_packets_released("demo") == ()
    assert wake_events(database, "lead_wake.committed") == []


def test_commit_packets_released_ignores_a_dependency_free_packet(
    database: Database,
) -> None:
    """A ``planned`` packet with no dependencies was always launchable
    -- it is never surfaced as a dependency-release wake."""

    _seed_active_development_cell(database)
    _insert_a_stop(database, event_id="evt-stop-packets", occurred_at=STOPPED_AT)
    packets = _make_packets(database)
    _create_packet(
        packets,
        issue_id="INFRA-261",
        allowed_files=("src/hermes_orchestrator/free.py",),
    )
    wakes = build_wakes(database)

    assert wakes.commit_packets_released("demo") == ()
    assert wake_events(database, "lead_wake.committed") == []


# --- INFRA-313: the slot-refill directive (commit_slot_refill) ------------
#
# Every case below runs through the production entry point
# ``LeadTerminalWakes.commit_slot_refill`` against a real ``Database``;
# the graph verdict it narrows is asserted through the SAME
# ``scheduler.graph_snapshot`` the method itself calls.


def _seed_slot_refill_scene(
    database: Database,
    *,
    started_children: int = 1,
    issue_id: str = "INFRA-313",
) -> str:
    """An idle ACTIVE development seat, its parent issue in development,
    ``started_children`` unbound live executions (each one a Builder
    worker), and ONE planned, dependency-free packet of this cell.
    Returns the packet id."""

    _seed_active_development_cell(database)
    _insert_a_stop(database, event_id="evt-stop-313", occurred_at=STOPPED_AT)
    now = WAKE_NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state, instruction_id, dependency_ready, overlap_risk, "
            "admitted_at, updated_at) VALUES (?, 'demo', 1, "
            "'in_development', 'chat-313', 1, 0, ?, ?)",
            (issue_id, now, now),
        )
        for index in range(1, started_children + 1):
            connection.execute(
                "INSERT INTO lead_children(session_id, child_id, state, "
                "started_at) VALUES (?, ?, 'started', ?)",
                (str(SESSION_ID), f"child-{index}", now),
            )
    packet = _create_packet(
        _make_packets(database),
        issue_id=issue_id,
        allowed_files=("src/hermes_orchestrator/slot_refill.py",),
    )
    return packet.packet_id


def _settle_child(database: Database, child_id: str, *, completed_at: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_children SET state = 'completed', completed_at = ? "
            "WHERE session_id = ? AND child_id = ? AND state = 'started'",
            (completed_at, str(SESSION_ID), child_id),
        )


def _packet_parked_reason(
    database: Database, packet_id: str, *, slot_limit: int
) -> str | None:
    from hermes_orchestrator.scheduler import graph_snapshot

    graph, _selection = graph_snapshot(
        database, "demo", now=WAKE_NOW, slot_limit=slot_limit
    )
    for node in graph.nodes:
        if node.node_id == f"packet:{packet_id}":
            return node.parked_reason
    raise AssertionError(f"packet:{packet_id} is not in the graph")


def _slot_refill_rows(database: Database) -> list[tuple[str, str, str]]:
    rows = database.execute(
        "SELECT turn_key, issue_id, state FROM lead_terminal_wakes "
        "WHERE turn_key LIKE 'slot-refill:%' ORDER BY created_at, rowid"
    ).fetchall()
    return [(str(r["turn_key"]), str(r["issue_id"]), str(r["state"])) for r in rows]


def test_slot_refill_wakes_once_when_a_parked_packet_becomes_selected(
    database: Database,
) -> None:
    """INFRA-313 normal case: with every slot taken the graph parks the
    cell's planned, dependency-free packet "child slots exhausted
    (1/1)" and the sweep is silent; the moment the execution settles
    and frees the slot, exactly ONE ``work_ready`` wake is committed
    whose turn key names the packet node and whose reason names the
    exact ``packet:<id>`` marker the launch gate accepts and the
    execution that freed the slot."""

    packet_id = _seed_slot_refill_scene(database, started_children=1)
    wakes = build_wakes(database)

    assert _packet_parked_reason(database, packet_id, slot_limit=1) == (
        "child slots exhausted (1/1)"
    )
    assert wakes.commit_slot_refill("demo", slot_limit=1, freed_by="child-1") == ()
    assert wake_events(database, "lead_wake.committed") == []

    _settle_child(database, "child-1", completed_at=STOPPED_AT)
    assert _packet_parked_reason(database, packet_id, slot_limit=1) is None

    minted = wakes.commit_slot_refill("demo", slot_limit=1, freed_by="child-1")

    assert len(minted) == 1
    wake = minted[0]
    assert wake.kind == "work_ready"
    assert wake.issue_id == "INFRA-313"
    assert wake.cell_id == "cell-demo"
    assert wake.turn_key == f"slot-refill:packet:{packet_id}#1"
    assert f"packet:{packet_id}" in wake.reason
    assert "slot freed by child-1" in wake.reason
    assert wake.intent_revision is None
    assert wake_events(database, "lead_wake.committed") == [wake.wake_id]
    assert _slot_refill_rows(database) == [(wake.turn_key, "INFRA-313", "pending")]


def test_slot_refill_replay_is_zero_write_including_across_a_reopen(
    database: Database,
) -> None:
    """Replay: re-running the sweep against an unchanged graph -- from
    any of its three sites, and after the database is closed and
    reopened -- dedups on the turn-identity index: no row, no event."""

    _seed_slot_refill_scene(database, started_children=1)
    _settle_child(database, "child-1", completed_at=STOPPED_AT)
    wakes = build_wakes(database)
    first = wakes.commit_slot_refill("demo", slot_limit=1, freed_by="child-1")
    assert len(first) == 1

    assert wakes.commit_slot_refill("demo", slot_limit=1, freed_by="daemon tick") == ()
    assert wakes.commit_slot_refill("demo", slot_limit=1) == ()
    assert wake_events(database, "lead_wake.committed") == [first[0].wake_id]

    path = database.path
    database.close()
    reopened = Database.open(path)
    try:
        assert build_wakes(reopened).commit_slot_refill("demo", slot_limit=1) == ()
        assert wake_events(reopened, "lead_wake.committed") == [first[0].wake_id]
        assert len(_slot_refill_rows(reopened)) == 1
    finally:
        reopened.close()


def test_slot_refill_is_silent_for_a_busy_seat(database: Database) -> None:
    """A seat that started a turn after its last Stop is not idle -- the
    freed slot is left for that turn's own reservation (the receipt
    already names the selection) and the Stop boundary re-sweeps."""

    _seed_slot_refill_scene(database, started_children=1)
    _settle_child(database, "child-1", completed_at=STOPPED_AT)
    started_after_stop = (WAKE_NOW + timedelta(minutes=5)).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments(assignment_id, schema_version, "
            "project_key, issue_id, cell_id, session_id, profile_alias, "
            "instruction_id, queue_transition, state, created_at, "
            "updated_at, acknowledged_at) VALUES ('assign-busy-313', 1, "
            "'demo', 'INFRA-299', 'cell-demo', ?, 'max-a', 'chat-299', "
            "'queued->in_development', 'acknowledged', ?, ?, ?)",
            (
                str(SESSION_ID),
                started_after_stop,
                started_after_stop,
                started_after_stop,
            ),
        )

    assert build_wakes(database).commit_slot_refill("demo", slot_limit=1) == ()
    assert _slot_refill_rows(database) == []


def test_slot_refill_is_held_by_a_pause_and_by_a_system_hold(
    database: Database,
) -> None:
    """Paused project / system wind-down: zero rows, exactly the two
    guards ``commit_work_ready`` applies; the wake returns once the
    system is resumed."""

    _seed_slot_refill_scene(database, started_children=1)
    _settle_child(database, "child-1", completed_at=STOPPED_AT)
    events = EventStore(database)
    wakes = build_wakes(database)

    request_wind_down(database, events=events, actor="operator", reason="off")
    assert wakes.commit_slot_refill("demo", slot_limit=1) == ()
    request_resume(database, events=events, actor="operator", reason="on")
    complete_resume(database, events=events)

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_pauses(project_key, reason, actor, paused_at) "
            "VALUES ('demo', 'operator halt', 'operator', ?)",
            (WAKE_NOW.isoformat(),),
        )
    assert wakes.commit_slot_refill("demo", slot_limit=1) == ()
    assert _slot_refill_rows(database) == []
    with database.transaction() as connection:
        connection.execute("DELETE FROM project_pauses WHERE project_key = 'demo'")

    assert len(wakes.commit_slot_refill("demo", slot_limit=1)) == 1


def test_slot_refill_is_held_by_unreconciled_input(database: Database) -> None:
    """INFRA-489: the wake this method commits is ``kind="work_ready"``,
    which ``intent_revision.admit_continuation`` fences by design while a
    native human input on the seat's session awaits reconciliation -- it
    names work and carries the authority to start it, unlike the three
    decision-record kinds INFRA-467 exempts. Minting it anyway would
    leave a ``pending`` row admission can never deliver until something
    else gives the seat a turn, so this method takes the same early
    refusal ``cli._dispatch_idle_lead`` already takes for an ordinary
    automatic dispatch: zero rows while the fence is up, and a fresh,
    immediately-deliverable directive once the seat reconciles."""

    _seed_slot_refill_scene(database, started_children=1)
    _settle_child(database, "child-1", completed_at=STOPPED_AT)
    events = EventStore(database)
    control = ControlOperations(database, events=events)
    wakes = build_wakes(database)

    receipt = record_prompt_submitted(
        database,
        session_id=str(SESSION_ID),
        prompt="hold on",
        events=events,
        # Before ``STOPPED_AT`` (the scene's own Stop, set up by
        # ``_seed_slot_refill_scene``): the prompt is turn-start
        # evidence too (``seat_is_idle``), and this test means to
        # exercise the NEW unreconciled-input guard specifically, not
        # accidentally flip the seat busy.
        now=lambda: WAKE_NOW,
    )
    assert receipt.operation_id is not None

    assert wakes.commit_slot_refill("demo", slot_limit=1) == ()
    assert _slot_refill_rows(database) == []
    assert wake_events(database, "lead_wake.committed") == []

    assert control.acknowledge(receipt.operation_id, session_id=str(SESSION_ID)) is True

    minted = wakes.commit_slot_refill("demo", slot_limit=1)
    assert len(minted) == 1
    assert minted[0].kind == "work_ready"
    assert _slot_refill_rows(database) == [
        (minted[0].turn_key, "INFRA-313", "pending")
    ]


def test_slot_refill_refuses_typed_for_a_decommissioned_project(
    database: Database,
) -> None:
    """Typed refusal: a decommissioned project refuses before any wake
    row is written (the shared ``_commit_reporting_insert`` guard)."""

    _seed_slot_refill_scene(database, started_children=1)
    _settle_child(database, "child-1", completed_at=STOPPED_AT)
    _seed_team(database, "demo", state="retired")

    with pytest.raises(ValueError, match="decommissioned"):
        build_wakes(database).commit_slot_refill("demo", slot_limit=1)
    assert _slot_refill_rows(database) == []


def test_slot_refill_supersedes_a_stale_directive_once_the_packet_is_reserved(
    database: Database,
) -> None:
    """Stale: the lead reserves the named packet through the gate before
    the directive is delivered. The next sweep finds the node no longer
    selected, CAS-supersedes the undelivered wake (one
    ``continuation.stale_superseded`` event) and mints nothing -- the
    lead is never told to launch the same packet twice."""

    packet_id = _seed_slot_refill_scene(database, started_children=1)
    _settle_child(database, "child-1", completed_at=STOPPED_AT)
    wakes = build_wakes(database)
    minted = wakes.commit_slot_refill("demo", slot_limit=1, freed_by="child-1")
    assert len(minted) == 1

    _make_packets(database).reserve(
        packet_id, session_id=str(SESSION_ID), tool_use_id="toolu-313", limit=1
    )

    assert wakes.commit_slot_refill("demo", slot_limit=1) == ()
    assert _slot_refill_rows(database) == [
        (minted[0].turn_key, "INFRA-313", "superseded")
    ]
    assert wake_events(database, "continuation.stale_superseded") == [
        minted[0].wake_id
    ]
    # Replay of the stale sweep: nothing further to supersede.
    assert wakes.commit_slot_refill("demo", slot_limit=1) == ()
    assert wake_events(database, "continuation.stale_superseded") == [
        minted[0].wake_id
    ]


def test_slot_refill_nudges_each_node_once_until_it_is_reserved(
    database: Database,
) -> None:
    """INFRA-601 (replaces INFRA-313's "afresh for each freed slot"),
    deduped per target node (correction 62e69fab packet 3).
    (a) while the first directive is undelivered a further completion
    mints nothing; (b) once it is delivered and IGNORED, further
    completions, ticks and stop boundaries still mint nothing (the PR2
    lead was nudged 26 times with one stale selection); (c) a second
    planned packet entering the selection mints one row for IT only;
    (d) the selection shrinking back to the first packet mints nothing:
    its nudge still stands; (e) replay dedups."""

    packet_id = _seed_slot_refill_scene(database, started_children=2)
    wakes = build_wakes(database)
    assert _packet_parked_reason(database, packet_id, slot_limit=2) == (
        "child slots exhausted (2/2)"
    )
    _settle_child(database, "child-1", completed_at=STOPPED_AT)
    first = wakes.commit_slot_refill("demo", slot_limit=2, freed_by="child-1")
    assert [wake.turn_key for wake in first] == [
        f"slot-refill:packet:{packet_id}#1"
    ]

    # (a) a second completion while the first directive is in flight.
    later = (WAKE_NOW + timedelta(minutes=3)).isoformat()
    _settle_child(database, "child-2", completed_at=later)
    assert wakes.commit_slot_refill("demo", slot_limit=2, freed_by="child-2") == ()
    assert len(_slot_refill_rows(database)) == 1

    # (b) delivered and ignored: the same selection is never re-nudged.
    wakes.mark_delivered(first[0].wake_id, consumer="test")
    assert wakes.commit_slot_refill("demo", slot_limit=2, freed_by="child-2") == ()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, state, "
            "started_at) VALUES (?, 'child-3', 'started', ?)",
            (str(SESSION_ID), later),
        )
    latest = (WAKE_NOW + timedelta(minutes=4)).isoformat()
    _settle_child(database, "child-3", completed_at=latest)
    assert wakes.commit_slot_refill("demo", slot_limit=2, freed_by="child-3") == ()
    assert wakes.commit_slot_refill("demo", slot_limit=2) == ()
    assert _slot_refill_rows(database) == [
        (first[0].turn_key, "INFRA-313", "delivered")
    ]

    # (c) the selection changes: a second planned packet, on a second
    # in-development issue (no claim conflict), is selectable.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state, instruction_id, dependency_ready, overlap_risk, "
            "admitted_at, updated_at) VALUES ('INFRA-6013', 'demo', 1, "
            "'in_development', 'chat-6013', 1, 0, ?, ?)",
            (later, later),
        )
    other = _make_packets(database).create(
        issue_id="INFRA-6013",
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=("src/hermes_orchestrator/slot_refill_other.py",),
        worktree="/work/demo-6013",
        depends_on=(),
        red_test="tests/test_packet.py::test_red",
        verification=("uv run pytest tests/test_packet.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )
    changed = wakes.commit_slot_refill("demo", slot_limit=2, freed_by="child-3")
    assert [wake.turn_key for wake in changed] == [
        f"slot-refill:packet:{other.packet_id}#1"
    ]
    assert wakes.commit_slot_refill("demo", slot_limit=2) == ()
    for wake in changed:
        wakes.mark_delivered(wake.wake_id, consumer="test")

    # (d) back to the first selection: only the first packet is planned.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE subagent_packets SET state = 'rejected' WHERE packet_id = ?",
            (other.packet_id,),
        )
    assert wakes.commit_slot_refill("demo", slot_limit=2, freed_by="child-3") == ()
    # (e) replay dedups too.
    assert wakes.commit_slot_refill("demo", slot_limit=2) == ()
    assert len(_slot_refill_rows(database)) == 2


def test_slot_refill_renudges_a_selection_whose_only_nudge_was_superseded(
    database: Database,
) -> None:
    """INFRA-601 critique 2: {A} mints A#f; A is reserved, so the next
    sweep's empty selection supersedes A#f undelivered; the reservation
    is released and the selection is {A} again. The lead never saw A#f,
    so the same fingerprint must mint again -- a superseded row never
    mutes a selection."""

    packet_id = _seed_slot_refill_scene(database, started_children=1)
    _settle_child(database, "child-1", completed_at=STOPPED_AT)
    wakes = build_wakes(database)
    [first] = wakes.commit_slot_refill("demo", slot_limit=1, freed_by="child-1")
    assert first.turn_key == f"slot-refill:packet:{packet_id}#1"

    _make_packets(database).reserve(
        packet_id, session_id=str(SESSION_ID), tool_use_id="toolu-601", limit=1
    )
    assert wakes.commit_slot_refill("demo", slot_limit=1) == ()
    assert _slot_refill_rows(database) == [
        (first.turn_key, "INFRA-313", "superseded")
    ]
    # The reservation does not stand (the launch gate refused it): the
    # packet is planned again and the selection is {A} once more.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE subagent_packets SET state = 'planned', tool_use_id = NULL "
            "WHERE packet_id = ?",
            (packet_id,),
        )

    again = wakes.commit_slot_refill("demo", slot_limit=1)

    assert [wake.turn_key for wake in again] == [
        f"slot-refill:packet:{packet_id}#2"
    ]
    # The re-nudge is itself standing: a replay mints nothing more.
    assert wakes.commit_slot_refill("demo", slot_limit=1) == ()
    assert [row[2] for row in _slot_refill_rows(database)] == [
        "superseded",
        "pending",
    ]


def _second_slot_refill_packet(database: Database, *, at: str) -> str:
    """A second planned, dependency-free packet of this cell on its own
    in-development issue (no claim conflict with the scene's packet)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state, instruction_id, dependency_ready, overlap_risk, "
            "admitted_at, updated_at) VALUES ('INFRA-6021', 'demo', 1, "
            "'in_development', 'chat-6021', 1, 0, ?, ?)",
            (at, at),
        )
    return _make_packets(database).create(
        issue_id="INFRA-6021",
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=("src/hermes_orchestrator/slot_refill_churn.py",),
        worktree="/work/demo-6021",
        depends_on=(),
        red_test="tests/test_packet.py::test_red",
        verification=("uv run pytest tests/test_packet.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    ).packet_id


def test_slot_refill_under_headroom_churn_nudges_each_packet_once(
    database: Database,
) -> None:
    """Correction 62e69fab packet 3: two unchanging planned packets,
    ``slot_limit=3``, worker headroom alternating 1 <-> 2 over four
    cycles (a worker starts, then settles). The selected SET flips
    {A} <-> {A, B} every sweep; each packet is still nudged exactly once
    -- every nudge delivered and ignored, as in the PR2 lane."""

    first = _seed_slot_refill_scene(database, started_children=1)
    at = WAKE_NOW.isoformat()
    second = _second_slot_refill_packet(database, at=at)
    wakes = build_wakes(database)
    from hermes_orchestrator.scheduler import graph_snapshot

    selections: list[int] = []
    for cycle in range(4):
        for headroom in (2, 1):
            child = f"churn-{cycle}"
            if headroom == 1:
                with database.transaction() as connection:
                    connection.execute(
                        "INSERT INTO lead_children(session_id, child_id, "
                        "state, started_at) VALUES (?, ?, 'started', ?)",
                        (str(SESSION_ID), child, at),
                    )
            _graph, selection = graph_snapshot(
                database, "demo", now=WAKE_NOW, slot_limit=3
            )
            selections.append(len(selection.selected))
            for wake in wakes.commit_slot_refill("demo", slot_limit=3):
                wakes.mark_delivered(wake.wake_id, consumer="test")
            if headroom == 1:
                _settle_child(database, child, completed_at=at)

    # The selected set really churned between the two sizes.
    assert selections == [2, 1] * 4
    rows = _slot_refill_rows(database)
    assert sorted(turn_key for turn_key, _issue, _state in rows) == sorted(
        [f"slot-refill:packet:{first}#1", f"slot-refill:packet:{second}#1"]
    )
    assert {state for _key, _issue, state in rows} == {"delivered"}


def test_slot_refill_renudges_a_delivered_node_once_it_was_reserved(
    database: Database,
) -> None:
    """Correction 62e69fab packet 3: a node reserved after its (delivered)
    nudge and then selected again starts a new episode -- the
    ``subagent_packet.reserved`` event sequenced after the nudge's
    ``lead_wake.committed`` re-arms it. Replay of the new nudge dedups."""

    packet_id = _seed_slot_refill_scene(database, started_children=1)
    _settle_child(database, "child-1", completed_at=STOPPED_AT)
    wakes = build_wakes(database)
    [first] = wakes.commit_slot_refill("demo", slot_limit=1, freed_by="child-1")
    wakes.mark_delivered(first.wake_id, consumer="test")
    assert wakes.commit_slot_refill("demo", slot_limit=1) == ()

    _make_packets(database).reserve(
        packet_id, session_id=str(SESSION_ID), tool_use_id="toolu-6022", limit=1
    )
    assert wakes.commit_slot_refill("demo", slot_limit=1) == ()
    # The launch did not stand: the packet is planned and selected again.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE subagent_packets SET state = 'planned', tool_use_id = NULL "
            "WHERE packet_id = ?",
            (packet_id,),
        )

    again = wakes.commit_slot_refill("demo", slot_limit=1)

    assert [wake.turn_key for wake in again] == [
        f"slot-refill:packet:{packet_id}#2"
    ]
    assert wakes.commit_slot_refill("demo", slot_limit=1) == ()
    assert [row[2] for row in _slot_refill_rows(database)] == [
        "delivered",
        "pending",
    ]


def test_slot_refill_never_names_another_cells_packet(database: Database) -> None:
    """A planned packet some OTHER cell owns is that seat's to launch:
    even when the graph selects it, this cell gets no directive."""

    _seed_slot_refill_scene(database, started_children=0)
    packets = _make_packets(database)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE subagent_packets SET cell_id = 'cell-other', "
            "session_id = '99999999-9999-4999-8999-999999999999'"
        )
    from hermes_orchestrator.scheduler import graph_snapshot

    _graph, selection = graph_snapshot(database, "demo", now=WAKE_NOW, slot_limit=1)
    assert any(node.startswith("packet:") for node in selection.selected)
    assert packets.released_planned("cell-demo") == ()

    assert build_wakes(database).commit_slot_refill("demo", slot_limit=1) == ()
    assert _slot_refill_rows(database) == []


def test_slot_refill_names_a_selected_issue_only_when_no_live_assignment_covers_it(
    database: Database,
) -> None:
    """A graph-selected issue with no live ``lead_assignments`` row is a
    second target (``slot-refill:issue:<id>``); one already covered by
    a live (acknowledged) assignment is that assignment's to run and is
    never named again."""

    packet_id = _seed_slot_refill_scene(database, started_children=0)
    now = WAKE_NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state, instruction_id, dependency_ready, overlap_risk, "
            "admitted_at, updated_at) VALUES ('INFRA-314', 'demo', 2, "
            "'queued', 'chat-314', 1, 0, ?, ?)",
            (now, now),
        )
    wakes = build_wakes(database)

    minted = wakes.commit_slot_refill("demo", slot_limit=2, freed_by="daemon tick")

    assert [wake.turn_key.split("#", 1)[0] for wake in minted] == [
        f"slot-refill:packet:{packet_id}",
        "slot-refill:issue:INFRA-314",
    ]
    assert minted[1].issue_id == "INFRA-314"
    assert "graph-selected and unassigned" in minted[1].reason

    # A fresh scene where the issue IS covered by a live assignment.
    with database.transaction() as connection:
        connection.execute("DELETE FROM lead_terminal_wakes")
        connection.execute(
            "DELETE FROM events WHERE event_type = 'lead_wake.committed'"
        )
        connection.execute(
            "INSERT INTO lead_assignments(assignment_id, schema_version, "
            "project_key, issue_id, cell_id, session_id, profile_alias, "
            "instruction_id, queue_transition, state, created_at, "
            "updated_at, acknowledged_at) VALUES ('assign-314', 1, 'demo', "
            "'INFRA-314', 'cell-demo', ?, 'max-a', 'chat-314', "
            "'queued->in_development', 'acknowledged', ?, ?, ?)",
            (str(SESSION_ID), now, now, now),
        )
    covered = wakes.commit_slot_refill("demo", slot_limit=2)

    assert [wake.turn_key.split("#", 1)[0] for wake in covered] == [
        f"slot-refill:packet:{packet_id}"
    ]


def test_slot_refill_skips_a_packet_a_packet_ready_wake_already_names(
    database: Database,
) -> None:
    """A packet the dependency-release sweep already woke the seat for
    (``packet-ready:<id>`` still undelivered) is in flight -- no second
    directive for the same packet."""

    _seed_active_development_cell(database)
    _insert_a_stop(database, event_id="evt-stop-313b", occurred_at=STOPPED_AT)
    now = WAKE_NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state, instruction_id, dependency_ready, overlap_risk, "
            "admitted_at, updated_at) VALUES ('INFRA-260', 'demo', 1, "
            "'in_development', 'chat-260', 1, 0, ?, ?)",
            (now, now),
        )
    dependent_id = _seed_a_released_dependent(database)
    wakes = build_wakes(database)
    released = wakes.commit_packets_released("demo")
    assert [wake.turn_key for wake in released] == [f"packet-ready:{dependent_id}"]

    assert wakes.commit_slot_refill("demo", slot_limit=2) == ()
    assert _slot_refill_rows(database) == []


def test_the_mirrored_turn_start_identities_match_the_modules_that_own_them() -> None:
    """INFRA-419 correction 267a7c2e P2: ``seat_is_idle`` reads a
    seat-packet delivery kind and three ``UserPromptSubmit`` receipts
    whose owning modules (``lead_intake``, ``native_intent``) reach this
    one transitively, so the two identities are spelled here and pinned
    against their owners -- the exclusion, the SQL and the owner can
    never drift into silently matching nothing."""

    from hermes_orchestrator.lead_intake import PACKET_READY
    from hermes_orchestrator.lead_wakes import (
        PROMPT_SUBMITTED_EVENT_TYPES,
        SEAT_PACKET_READY_KIND,
        SEAT_PACKET_WAKE_SENT_EVENT,
    )
    from hermes_orchestrator.native_intent import (
        CHILD_NOTIFICATION_EVENT,
        HUMAN_INPUT_EVENT,
        SIGNAL_INPUT_EVENT,
    )
    from hermes_orchestrator.seat_packet_wakes import WAKE_SENT_EVENT

    assert SEAT_PACKET_READY_KIND == PACKET_READY
    assert WAKE_SENT_EVENT == SEAT_PACKET_WAKE_SENT_EVENT
    assert set(PROMPT_SUBMITTED_EVENT_TYPES) == {
        HUMAN_INPUT_EVENT,
        SIGNAL_INPUT_EVENT,
        CHILD_NOTIFICATION_EVENT,
    }
