"""INFRA-376: the correction outbox ack is an atomic, replay-safe transition.

Every test drives the production ``hermes-command ack_correction`` entry
point (``cli._hermes_handlers`` behind ``HermesCommandService``), each
composed on its own ``Database.open`` handle -- a real, independent
``sqlite3.Connection`` over the same file, as two ``hermes-command``
processes would be. The identity check (declared count + payload digest)
and the ``pending -> acknowledged`` compare-and-set run inside one
``BEGIN IMMEDIATE``; only the winner writes the transition and its
``lead_correction.acknowledged`` event.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hermes_orchestrator.cli import _hermes_handlers
from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.hermes_tools import HermesCommandService
from hermes_orchestrator.lead_intake import LeadIntakeRouter
from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.stalls import ScheduledResets
from hermes_orchestrator.subagent_packets import SubagentPackets
from hermes_orchestrator.verdicts import CorrectionPacket
from tests.test_lead_intake import RecordingPort, transport

PROJECT = "proj-376"
ISSUE_ID = "ENG-3761"
CORRECTION_ID = "376c0e7a" + "1" * 24
SESSION_ID = "37600000-0000-4000-8000-00000000c5e5"
CELL_ID = "cell-376"
REVIEWED_SHA = "7" * 40
NOW = "2026-09-24T12:00:00+00:00"
LEAD = CmuxSurfaceRef(
    workspace_uuid="37611111-1111-4111-8111-111111111111",
    surface_uuid="37622222-2222-4222-8222-222222222222",
)
ACKNOWLEDGED_EVENT = "lead_correction.acknowledged"


class SimulatedCrash(RuntimeError):
    """Raised mid-transaction: the process dies before COMMIT."""


class ProcessDied(BaseException):
    """Raised after COMMIT: escapes ``notify``'s ``except Exception``."""


@dataclass
class Lead:
    """One production-composed ``hermes-command`` process."""

    database: Database
    events: EventStore
    outbox: LeadCorrectionOutbox
    service: HermesCommandService

    def ack(self, *, observed_count: int, payload_sha256: str) -> Any:
        return self.service.execute(
            {
                "intent": "ack_correction",
                "correction_id": CORRECTION_ID,
                "observed_count": observed_count,
                "payload_sha256": payload_sha256,
            }
        )

    def fetch(self) -> dict[str, Any]:
        result = self.service.execute(
            {"intent": "fetch_correction", "correction_id": CORRECTION_ID}
        )
        assert result.code == "accepted"
        return dict(result.state)


def compose(db_path: Path) -> Lead:
    database = Database.open(db_path)
    events = EventStore(database)
    queue = QueueService(database, events, {PROJECT})
    runtime = SimpleNamespace(
        database=database,
        queue=queue,
        cells=None,
        resets=ScheduledResets(database, events),
    )
    outbox = LeadCorrectionOutbox(
        database=database,
        events=events,
        project_for_issue=lambda issue_id: PROJECT,
        ids=lambda: CORRECTION_ID,
    )
    handlers = _hermes_handlers(
        SimpleNamespace(repo_root=db_path.parent),
        runtime,  # type: ignore[arg-type]
        outbox,
        SubagentPackets(database, events=events),
    )
    return Lead(
        database, events, outbox, HermesCommandService(queue, handlers=handlers)
    )


def findings() -> tuple[CorrectionPacket, ...]:
    return tuple(
        CorrectionPacket(
            severity=severity,
            repository="j-paterson/proj-376",
            branch="feature/eng-3761",
            pr_number=376,
            reviewed_sha=REVIEWED_SHA,
            evidence=f"{marker}: reviewer evidence",
            acceptance_criterion=f"{marker} regression test",
            required_correction=f"correct {marker}",
            required_tests=(f"test_{marker}",),
        )
        for severity, marker in (("Critical", "f1"), ("Important", "f2"))
    )


def ack_event_count(database: Database) -> int:
    return int(
        database.scalar(  # type: ignore[arg-type]
            "SELECT count(*) FROM events WHERE event_type = ?",
            (ACKNOWLEDGED_EVENT,),
        )
    )


def durable_snapshot(database: Database) -> tuple[object, ...]:
    """Everything an ack or its replay could write."""

    row = database.execute(
        "SELECT state, acknowledged_at FROM lead_corrections WHERE correction_id = ?",
        (CORRECTION_ID,),
    ).fetchone()
    return (
        row["state"],
        row["acknowledged_at"],
        database.scalar("SELECT count(*) FROM events"),
        database.scalar("SELECT max(sequence) FROM events"),
        database.scalar("SELECT count(*) FROM lead_intake_deliveries"),
    )


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "state.db"


@pytest.fixture
def delivered(db_path: Path) -> Iterator[dict[str, Any]]:
    """One committed pending correction plus its complete fetch."""

    lead = compose(db_path)
    try:
        lead.outbox.deliver(ISSUE_ID, findings())
        document = lead.fetch()
    finally:
        lead.database.close()
    assert document["declared_count"] == 2
    yield document


def seat_the_lead(database: Database) -> CmuxSurfaceBindings:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at) "
            "VALUES (?, ?, 'active', 'max-a', ?, ?, ?)",
            (CELL_ID, PROJECT, SESSION_ID, NOW, NOW),
        )
    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    binding = bindings.bind_lead(
        project_key=PROJECT,
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        profile_alias="max-a",
        ref=LEAD,
    )
    bindings.record_classic(binding.binding_id, SESSION_ID)
    return bindings


def test_two_connections_acknowledging_one_correction_commit_one_event(
    db_path: Path, delivered: dict[str, Any]
) -> None:
    """Competing acks on two independent connections: exactly one
    ``pending -> acknowledged`` transition and one event; the loser
    reports the already-recorded outcome with ``acknowledged_now``
    False."""

    barrier = threading.Barrier(2)
    results: list[Any] = [None, None]
    errors: list[BaseException] = []

    def attempt(index: int) -> None:
        lead = compose(db_path)
        try:
            barrier.wait(timeout=5)
            results[index] = lead.ack(
                observed_count=delivered["declared_count"],
                payload_sha256=delivered["payload_sha256"],
            )
        except BaseException as error:  # pragma: no cover - surfaced below
            errors.append(error)
        finally:
            lead.database.close()

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert [r.code for r in results] == ["accepted", "accepted"]
    assert sorted(r.state["acknowledged_now"] for r in results) == [False, True]
    assert {r.state["state"] for r in results} == {"acknowledged"}

    verify = Database.open(db_path)
    try:
        assert ack_event_count(verify) == 1
        assert (
            verify.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (CORRECTION_ID,),
            )
            == "acknowledged"
        )
    finally:
        verify.close()


def test_ack_started_while_a_winner_holds_the_write_lock_reports_its_outcome(
    db_path: Path, delivered: dict[str, Any]
) -> None:
    """Deterministic interleave of the race above: the winner has run
    the transition on connection B but not committed; connection A's ack
    begins then, waits on ``BEGIN IMMEDIATE``, and -- because its
    identity read happens inside that transaction -- sees the committed
    acknowledgement and writes nothing."""

    winner = compose(db_path)
    started = threading.Event()
    loser_result: list[Any] = []

    def loser() -> None:
        lead = compose(db_path)
        try:
            started.set()
            loser_result.append(
                lead.ack(
                    observed_count=delivered["declared_count"],
                    payload_sha256=delivered["payload_sha256"],
                )
            )
        finally:
            lead.database.close()

    try:
        with winner.database.transaction() as connection:
            assert winner.outbox.acknowledge_in(
                connection,
                CORRECTION_ID,
                observed_count=delivered["declared_count"],
                payload_sha256=delivered["payload_sha256"],
            )
            thread = threading.Thread(target=loser)
            thread.start()
            assert started.wait(timeout=5)
            # Give the loser time to reach BEGIN IMMEDIATE and block.
            thread.join(timeout=0.3)
            assert thread.is_alive()
        thread.join(timeout=30)
        assert not thread.is_alive()
        assert loser_result[0].code == "accepted"
        assert loser_result[0].state["acknowledged_now"] is False
        assert ack_event_count(winner.database) == 1
    finally:
        winner.database.close()


def test_same_identity_replay_is_harmless_and_reports_not_acknowledged_now(
    db_path: Path, delivered: dict[str, Any]
) -> None:
    lead = compose(db_path)
    try:
        first = lead.ack(
            observed_count=delivered["declared_count"],
            payload_sha256=delivered["payload_sha256"],
        )
        assert first.code == "accepted"
        assert first.state["acknowledged_now"] is True
        after_first = durable_snapshot(lead.database)

        replay = lead.ack(
            observed_count=delivered["declared_count"],
            payload_sha256=delivered["payload_sha256"],
        )
        assert replay.code == "accepted"
        assert replay.state["acknowledged_now"] is False
        # The response only differs in acknowledged_now.
        assert {**replay.state, "acknowledged_now": True} == first.state
        assert durable_snapshot(lead.database) == after_first
        assert ack_event_count(lead.database) == 1

        # A replay under a DIFFERENT identity still refuses, zero writes.
        wrong = lead.ack(
            observed_count=delivered["declared_count"] - 1,
            payload_sha256=delivered["payload_sha256"],
        )
        assert wrong.code == "rejected"
        assert "declares 2 packets" in str(wrong.state["reason"])
        assert durable_snapshot(lead.database) == after_first
    finally:
        lead.database.close()


def test_crash_between_ack_update_and_event_leaves_the_correction_pending(
    db_path: Path, delivered: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``pending -> acknowledged`` UPDATE has run; the event append
    dies before COMMIT. Nothing is partially recorded, and the next
    process acknowledges exactly once."""

    lead = compose(db_path)
    try:
        before = durable_snapshot(lead.database)

        def crash(*args: object, **kwargs: object) -> None:
            raise SimulatedCrash("process died before COMMIT")

        monkeypatch.setattr(lead.events, "append", crash)
        with pytest.raises(SimulatedCrash):
            lead.ack(
                observed_count=delivered["declared_count"],
                payload_sha256=delivered["payload_sha256"],
            )
        assert durable_snapshot(lead.database) == before
        assert before[:2] == ("pending", None)
        assert ack_event_count(lead.database) == 0
    finally:
        lead.database.close()

    restarted = compose(db_path)
    try:
        replay = restarted.ack(
            observed_count=delivered["declared_count"],
            payload_sha256=delivered["payload_sha256"],
        )
        assert replay.code == "accepted"
        assert replay.state["acknowledged_now"] is True
        assert ack_event_count(restarted.database) == 1
    finally:
        restarted.database.close()


@pytest.mark.asyncio
async def test_delivery_committed_before_a_crashed_notification_is_still_offered(
    db_path: Path,
) -> None:
    """``deliver`` commits, then the process dies inside the post-commit
    listener. After a restart the durable row is the truth: ``pending()``
    shows it, the intake router announces ``CORRECTION_READY`` exactly
    once, and the lead's ack through the entry point settles it."""

    def die(correction: object) -> None:
        raise ProcessDied("crashed after COMMIT, before notification")

    crashing = compose(db_path)
    crashing.outbox.subscribe(die)
    try:
        with pytest.raises(ProcessDied):
            crashing.outbox.deliver(ISSUE_ID, findings())
    finally:
        crashing.database.close()

    lead = compose(db_path)
    try:
        pending = lead.outbox.pending(PROJECT)
        assert [c.correction_id for c in pending] == [CORRECTION_ID]
        assert pending[0].issue_id == ISSUE_ID

        bindings = seat_the_lead(lead.database)
        port = RecordingPort()
        router = LeadIntakeRouter(
            database=lead.database,
            transport=transport(lead.database, bindings, port),
        )
        assert await router.tick() == (CORRECTION_ID,)
        assert await router.tick() == ()
        assert len(port.notifications) == 1

        document = lead.fetch()
        acked = lead.ack(
            observed_count=document["declared_count"],
            payload_sha256=document["payload_sha256"],
        )
        assert acked.state["acknowledged_now"] is True
        assert lead.outbox.pending(PROJECT) == ()
        assert await router.tick() == ()
        assert len(port.notifications) == 1
    finally:
        lead.database.close()


@pytest.mark.asyncio
async def test_lost_ack_response_replay_returns_the_acknowledged_record_unwritten(
    db_path: Path, delivered: dict[str, Any]
) -> None:
    """The ack committed but its response never reached the lead. The
    lead's retry -- a fresh ``hermes-command`` process -- gets the same
    acknowledged record, ``acknowledged_now`` False, and nothing is
    written or re-offered."""

    first_process = compose(db_path)
    try:
        bindings = seat_the_lead(first_process.database)
        port = RecordingPort()
        router = LeadIntakeRouter(
            database=first_process.database,
            transport=transport(first_process.database, bindings, port),
        )
        assert await router.tick() == (CORRECTION_ID,)
        lost = first_process.ack(
            observed_count=delivered["declared_count"],
            payload_sha256=delivered["payload_sha256"],
        )
        assert lost.state["acknowledged_now"] is True
        # The router's repair pass retires the consumed delivery row.
        assert await router.tick() == ()
        del lost  # the response is lost in transit
    finally:
        first_process.database.close()

    retry = compose(db_path)
    try:
        before = durable_snapshot(retry.database)
        replay = retry.ack(
            observed_count=delivered["declared_count"],
            payload_sha256=delivered["payload_sha256"],
        )
        assert replay.code == "accepted"
        assert replay.state["correction_id"] == CORRECTION_ID
        assert replay.state["state"] == "acknowledged"
        assert replay.state["acknowledged_now"] is False
        assert durable_snapshot(retry.database) == before
        assert ack_event_count(retry.database) == 1

        router = LeadIntakeRouter(
            database=retry.database,
            transport=transport(
                retry.database,
                CmuxSurfaceBindings(database=retry.database, events=retry.events),
                port,
            ),
        )
        assert await router.tick() == ()
        assert len(port.notifications) == 1
    finally:
        retry.database.close()
