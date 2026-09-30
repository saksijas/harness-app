"""INFRA-393 Slice 3 (S3): :class:`ClaudeMergerDelivery`.

Drives the real class, a real :class:`SeatReviewerChannels`, a real
:class:`~hermes_orchestrator.claude_seat_adapter.ClaudeCodeSeatAdapter`
over the real migrated ``seat_packets`` schema (migration 0128), and a
real, migrated :class:`Database` -- proving design section (c) O1's
shared preflight claim, identity checks, replay/crash rules, and O3's
``channel_receipt`` admission commit against the SAME schema and
adapter production code actually runs (INFRA-393 S4 integration
repair: the original slice's own in-test fake created a second,
colliding ``seat_packets`` table and diverged from the real adapter's
``deliver``/``admission`` signatures).

:class:`RealSeatPort` is a thin RECORDING wrapper around the real
adapter (it only adds ``deliver_calls`` bookkeeping and one optional
fault-injection hook for the ``seat_delivery_failed`` case, which the
real adapter itself cannot exercise since it never raises on a
well-formed call) -- never a duplicate implementation of the port's
own logic.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.agent_seat_port import SeatAdmission, SeatPacket, SeatRef
from hermes_orchestrator.claude_merger_delivery import (
    CI_REPAIR_PACKET_TYPE,
    REVIEW_WAKE_PACKET_TYPE,
    ClaudeMergerDelivery,
    SeatThreadReports,
    render_contract_header,
    seat_ref_from_active_binding,
)
from hermes_orchestrator.claude_seat_adapter import (
    ClaudeCodeSeatAdapter,
    SeatAdapterRefused,
)
from hermes_orchestrator.codex_merger import MERGER_CONTRACT_VERSION
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.coordinator_actions import merger_delivery_hook
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_outbox import packet_to_dict
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.manifests import (
    MANIFEST_VERSION,
    CandidateManifest,
    WakeEvent,
    wake_event_for,
    write_manifest,
)
from hermes_orchestrator.merge_flow import _pending_merger_coordinator_action
from hermes_orchestrator.operator_decisions import OperatorDecisions
from hermes_orchestrator.reviewer_channel_store import (
    BoundSeat,
    SeatReviewerChannels,
)
from hermes_orchestrator.role_packages import (
    RolePackageSource,
    RolePackageStore,
    resolve_snapshot,
)
from hermes_orchestrator.verdicts import CorrectionPacket

NOW = datetime(2026, 9, 20, 12, 0, tzinfo=UTC)
PROJECT = "demo"
CANDIDATE = "1" * 40
BASE = "2" * 40


class _ClaudeBinding:
    runtime = "claude-code"
    model = "claude-fable-5-1"
    provider: str | None = None


# -- manifest / wake-event helpers (mirrors tests/test_codex_queue.py) ------


def candidate_manifest(
    event_id: str = "evt-1", candidate_sha: str = CANDIDATE
) -> CandidateManifest:
    return CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=event_id,
        status="FABLE_READY",
        candidate_sha=candidate_sha,
        base_sha=BASE,
        branch="feature/eng-9",
        linear_issues=("ENG-9",),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "142 passed"),),
        blockers=(),
        created_at="2026-08-28T12:00:00+00:00",
    )


def wake_event(
    root: Path, event_id: str = "evt-1", candidate_sha: str = CANDIDATE
) -> WakeEvent:
    manifest = candidate_manifest(event_id, candidate_sha)
    path = root / f"{event_id}.json"
    if not path.exists():
        write_manifest(root, manifest, head_sha=candidate_sha)
    return wake_event_for(manifest, path)


# -- fixtures ----------------------------------------------------------------


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database.open(tmp_path / "state.db")
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def manifest_root(tmp_path: Path) -> Path:
    root = tmp_path / "manifests"
    root.mkdir()
    return root


@pytest.fixture
def project_config() -> ProjectConfig:
    return ProjectConfig(
        linear_team="ENG",
        repo_path=Path("/tmp/demo-repo"),
        integration_branch="main",
        github_repo="owner/demo",
    )


class RealSeatPort:
    """A thin RECORDING wrapper around the real
    :class:`~hermes_orchestrator.claude_seat_adapter.ClaudeCodeSeatAdapter`,
    over the SAME migrated ``seat_packets`` schema (migration 0128)
    ``Database.open`` already applied -- never a second, colliding
    in-test table. It adds exactly two things the real adapter itself
    has no reason to expose: a ``deliver_calls`` list for assertions,
    and ``fail_deliver`` -- a ONE-SHOT fault-injection hook for the
    ``seat_delivery_failed`` case (a live transport failure the real
    adapter, which only ever fails on a malformed call, cannot
    otherwise be made to raise): the next ``deliver`` raises it and the
    hook clears itself, so the retry reaches the real adapter.
    """

    def __init__(
        self,
        database: Database,
        *,
        now: datetime = NOW,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._adapter = ClaudeCodeSeatAdapter(
            database, EventStore(database), now=clock or (lambda: now)
        )
        #: Every call that reached the port, including the idempotent
        #: redelivery of an existing receipt's own key (C2).
        self.deliver_calls: list[SeatPacket] = []
        #: Only the calls that wrote a NEW ``seat_packets`` row.
        self.written: list[SeatPacket] = []
        self.fail_deliver: Exception | None = None
        self.retire_next_delivery = False
        #: One-shot: runs just before the next ``admission`` read, i.e.
        #: between the tick's seat check and its admission commit.
        self.before_admission: Callable[[], None] | None = None

    def attach(self, ref: SeatRef, *, role_package: str) -> SeatRef:
        raise NotImplementedError("not exercised by this deliverer")

    def deliver(
        self, ref: SeatRef, packet: SeatPacket, *, connection: Any = None
    ) -> str:
        if self.fail_deliver is not None:
            error, self.fail_deliver = self.fail_deliver, None
            raise error
        self.deliver_calls.append(packet)
        if self._adapter.packet_state(packet.dispatch_key[:32]) is None:
            self.written.append(packet)
        packet_id = self._adapter.deliver(ref, packet, connection=connection)
        if self.retire_next_delivery:
            # One-shot: the packet is retired in the SAME transaction it
            # was written in, i.e. before the deliverer reconciles it.
            self.retire_next_delivery = False
            self._adapter.supersede(packet_id, connection=connection)
        return packet_id

    def admission(self, packet_id: str) -> SeatAdmission | None:
        if self.before_admission is not None:
            hook, self.before_admission = self.before_admission, None
            hook()
        return self._adapter.admission(packet_id)

    def packet_state(self, packet_id: str) -> str | None:
        return self._adapter.packet_state(packet_id)

    def superseded_count(self, **identity: str) -> int:
        return self._adapter.superseded_count(**identity)

    def supersede(self, packet_id: str, *, connection: Any = None) -> None:
        self._adapter.supersede(packet_id, connection=connection)

    def supersede_received(
        self, packet_id: str, *, dispatch_key: str, detail: str, connection: Any
    ) -> bool:
        return self._adapter.supersede_received(
            packet_id, dispatch_key=dispatch_key, detail=detail, connection=connection
        )

    def activity(self, ref: SeatRef) -> Any:
        raise NotImplementedError("not exercised by this deliverer")

    def rotate(self, ref: SeatRef) -> SeatRef:
        raise NotImplementedError("not exercised by this deliverer")

    # -- test-only simulation of a seat's O2 fetch --------------------------

    def simulate_receipt(self, dispatch_key: str, *, session_id: str) -> None:
        """Drive the seat side of a fetch through the REAL adapter's own
        ``receive`` -- the exact O2 engine, not a hand-rolled UPDATE --
        so the resulting ``received_digest`` is provably the sha256 of
        the exact stored body, matching ``wake_input_digest``'s own
        algorithm rather than a caller-supplied stand-in.
        """

        packet_id = dispatch_key[:32]
        self._adapter.receive(session_id, packet_id)

    def state_of(self, dispatch_key: str) -> str | None:
        row = self._database.execute(
            "SELECT state FROM seat_packets WHERE dispatch_key = ?",
            (dispatch_key,),
        ).fetchone()
        return None if row is None else str(row["state"])

    def packet_count(self) -> int:
        return int(self._database.scalar("SELECT count(*) FROM seat_packets"))


async def _bound_channels(
    database: Database,
    project_config: ProjectConfig,
    *,
    cell_id: str = "cell-reviewer",
    generation: int = 1,
    session_id: str = "sess-1",
    clock: Callable[[], datetime] | None = None,
) -> SeatReviewerChannels:
    channels = SeatReviewerChannels(
        database=database,
        projects={PROJECT: project_config},
        now=clock or (lambda: NOW),
        merger_binding=lambda project_key: _ClaudeBinding(),
    )
    seat_ref = SeatRef(
        "claude-code", PROJECT, "merger", cell_id, generation, session_id
    )
    await channels.ensure_thread(PROJECT, seat_ref=seat_ref)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, state, bound_at) "
            "VALUES (?, ?, ?, ?, 'max-a', 'active', ?)",
            (
                f"wb-{cell_id}-{generation}",
                cell_id,
                generation,
                session_id,
                NOW.isoformat(),
            ),
        )
    return channels


def _delivery(
    database: Database,
    channels: SeatReviewerChannels,
    seat_port: RealSeatPort,
    manifest_root: Path,
    *,
    seat_ref_for: Any = None,
    clock: Callable[[], datetime] | None = None,
    **wiring: Any,
) -> ClaudeMergerDelivery:
    resolver = seat_ref_for or seat_ref_from_active_binding(
        channels, database, runtime="claude-code"
    )
    return ClaudeMergerDelivery(
        channels=channels,
        seat_port=seat_port,
        database=database,
        manifest_root=manifest_root,
        seat_ref_for=resolver,
        now=clock or (lambda: NOW),
        **wiring,
    )


def _dump(database: Database, table: str) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in database.execute(f"SELECT * FROM {table} ORDER BY rowid")
    ]


def _event_total(database: Database) -> int:
    return int(database.scalar("SELECT count(*) FROM events"))


def _wake_row(database: Database, event_id: str = "evt-1") -> Any:
    return database.execute(
        "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
        (PROJECT, event_id),
    ).fetchone()


def _seed_worker_binding(
    database: Database, *, cell_id: str, generation: int, session_id: str
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired' "
            "WHERE cell_id = ? AND state = 'active'",
            (cell_id,),
        )
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, state, bound_at) "
            "VALUES (?, ?, ?, ?, 'max-a', 'active', ?)",
            (
                f"wb-{cell_id}-{generation}",
                cell_id,
                generation,
                session_id,
                NOW.isoformat(),
            ),
        )


def _seed_development_cell(database: Database) -> None:
    """The project's active development cell -- the (context-only) lane
    ``request_merger_coordinator_action`` files a decision against."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, lane_role, created_at, updated_at) "
            "VALUES ('cell-dev', ?, 'active', 'max-b', "
            "'44444444-4444-4444-8444-444444444444', 'development', ?, ?)",
            (PROJECT, NOW.isoformat(), NOW.isoformat()),
        )


def _coordinator_wiring(database: Database) -> dict[str, Any]:
    """EXACTLY the three values ``merge_flow.build_codex_merger_stack``
    wires into ``CodexQueueDelivery`` -- the production hook, the
    production pending-action reader, the production provenance gate."""

    events = EventStore(database)
    return {
        "coordinator_action": merger_delivery_hook(
            database,
            decisions=OperatorDecisions(database, now=lambda: NOW),
            inbox_wakes=LeadTerminalWakes(database=database, events=events),
            events=events,
        ),
        "pending_coordinator_action": (
            lambda project_key, issue_id, event_id: (
                _pending_merger_coordinator_action(
                    database, project_key, issue_id, event_id
                )
            )
        ),
        "provenance_gate": RolePackageStore(database).implementer_blocker,
    }


def _seed_complete_provenance(database: Database, event: WakeEvent) -> None:
    """The candidate's immutable implementer identity, written through
    the real ``RolePackageStore`` (a bound package snapshot, then the
    provenance row that names its hash) -- complete, so the production
    provenance gate lets this wake through."""

    store = RolePackageStore(database, now=lambda: NOW)
    snapshot = resolve_snapshot(
        RolePackageSource(
            package_id="implementer-v1",
            role="implementer",
            instructions="Build the change.",
            required_skills=(),
            optional_skills=(),
            goal="Deliver the issue.",
            policy={},
            binding={"runtime": "claude-code", "model": "claude-fable-5"},
        )
    )
    store.bind("cell-dev", 1, snapshot)
    store.record_provenance(
        candidate_sha=event.candidate_sha,
        project_key=PROJECT,
        issue_id=event.issue_id,
        event_id=event.event_id,
        implementer_seat_id="cell-dev",
        implementer_generation=1,
        implementer_package_hash=snapshot.content_hash,
    )


def _coordinator_decisions(database: Database) -> list[Any]:
    return database.execute(
        "SELECT * FROM operator_decisions WHERE category = 'coordinator_action' "
        "ORDER BY rowid"
    ).fetchall()


def _seed_ci_repair(database: Database, merge_sha: str = "f" * 40) -> None:
    packet = CorrectionPacket(
        severity="Critical",
        repository="owner/demo",
        branch="feature/eng-9",
        pr_number=1,
        reviewed_sha=CANDIDATE,
        evidence="CI run 42 failed",
        acceptance_criterion="CI is green",
        required_correction="fix the lint error",
        required_tests=("uv run pytest -q",),
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, repository, "
            "pr_number, integration_branch, candidate_sha, candidate_branch, "
            "state, recorded_at, updated_at) "
            "VALUES (?, ?, 'owner/demo', 1, 'main', ?, 'feature/eng-9', "
            "'failed', ?, ?)",
            (PROJECT, merge_sha, CANDIDATE, NOW.isoformat(), NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO ci_repair_wakes(project_key, merge_sha, repository, "
            "pr_number, candidate_branch, candidate_sha, packet_json, "
            "state, created_at, updated_at) "
            "VALUES (?, ?, 'owner/demo', 1, 'feature/eng-9', ?, ?, "
            "'pending', ?, ?)",
            (
                PROJECT,
                merge_sha,
                CANDIDATE,
                json.dumps(packet_to_dict(packet), sort_keys=True),
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def _rendered(event: WakeEvent, generation: int) -> str:
    header = render_contract_header(MERGER_CONTRACT_VERSION)
    return f"{header}\n\n{event.render(generation)}"


# -- O1: shared preflight claim + identity + fresh dispatch -----------------


@pytest.mark.asyncio
async def test_deliver_dispatches_and_leaves_receipt_pending(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    delivery = _delivery(database, channels, seat_port, manifest_root)
    event = wake_event(manifest_root)

    result = await delivery.deliver(PROJECT, event)

    assert result.delivered is False
    assert result.reason == "seat_receipt_pending"
    assert len(seat_port.deliver_calls) == 1
    packet = seat_port.deliver_calls[0]
    assert packet.packet_type == REVIEW_WAKE_PACKET_TYPE
    assert packet.subject_ref == SeatRef(
        "claude-code", PROJECT, "merger", "cell-reviewer", 1, "sess-1"
    )
    assert packet.body == _rendered(event, 1)
    assert seat_port.state_of(packet.dispatch_key) == "published"
    # The claim was released back to pending (unproven yet) -- never
    # left holding a live claim with nothing to show for it, and never
    # marked delivered on the strength of an unfetched packet alone.
    row = database.execute(
        "SELECT state, claim_token FROM wake_deliveries WHERE project_key = ? "
        "AND event_id = ?",
        (PROJECT, event.event_id),
    ).fetchone()
    assert row["state"] == "pending"
    assert row["claim_token"] is None


@pytest.mark.asyncio
async def test_deliver_refuses_seat_unbound_with_zero_packet_writes(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    # No active worker_bindings row at all -> seat_ref_for resolves None.
    delivery = _delivery(
        database,
        channels,
        seat_port,
        manifest_root,
        seat_ref_for=lambda project_key: None,
    )
    event = wake_event(manifest_root)

    result = await delivery.deliver(PROJECT, event)

    assert result.delivered is False
    assert result.reason == "seat_unbound"
    assert seat_port.deliver_calls == []
    row = database.execute(
        "SELECT state, claim_token FROM wake_deliveries WHERE project_key = ? "
        "AND event_id = ?",
        (PROJECT, event.event_id),
    ).fetchone()
    assert row["state"] == "pending"
    assert row["claim_token"] is None


@pytest.mark.asyncio
async def test_deliver_refuses_seat_generation_stale_with_zero_packet_writes(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    stale_ref = SeatRef(
        "claude-code", PROJECT, "merger", "cell-reviewer", 99, "sess-x"
    )
    delivery = _delivery(
        database,
        channels,
        seat_port,
        manifest_root,
        seat_ref_for=lambda project_key: stale_ref,
    )
    event = wake_event(manifest_root)

    result = await delivery.deliver(PROJECT, event)

    assert result.delivered is False
    assert result.reason == "seat_generation_stale"
    assert seat_port.deliver_calls == []
    row = database.execute(
        "SELECT state FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
        (PROJECT, event.event_id),
    ).fetchone()
    assert row["state"] == "pending"


# -- O3: reconcile / commit via record_wake_delivery_success -----------------


@pytest.mark.asyncio
async def test_redelivery_reconciles_and_commits_channel_receipt_admission(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    delivery = _delivery(database, channels, seat_port, manifest_root)
    event = wake_event(manifest_root)

    first = await delivery.deliver(PROJECT, event)
    assert first.reason == "seat_receipt_pending"
    packet = seat_port.deliver_calls[0]
    seat_port.simulate_receipt(packet.dispatch_key, session_id="sess-1")

    second = await delivery.deliver(PROJECT, event)

    assert second.delivered is True
    assert second.reason == "channel_receipt_admitted"
    wake_row = database.execute(
        "SELECT state, admission_kind FROM wake_deliveries WHERE project_key = ? "
        "AND event_id = ?",
        (PROJECT, event.event_id),
    ).fetchone()
    assert wake_row["state"] == "delivered"
    assert wake_row["admission_kind"] == "channel_receipt"


@pytest.mark.asyncio
async def test_replay_of_an_already_delivered_wake_is_a_duplicate_no_op(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    delivery = _delivery(database, channels, seat_port, manifest_root)
    event = wake_event(manifest_root)
    await delivery.deliver(PROJECT, event)
    packet = seat_port.deliver_calls[0]
    seat_port.simulate_receipt(packet.dispatch_key, session_id="sess-1")
    await delivery.deliver(PROJECT, event)
    assert len(seat_port.written) == 1

    third = await delivery.deliver(PROJECT, event)

    assert third.delivered is True
    assert third.reason == "duplicate_delivered"
    # No new packet was ever sent for an already-delivered wake.
    assert len(seat_port.written) == 1
    assert seat_port.packet_count() == 1


@pytest.mark.asyncio
async def test_moved_binding_clears_receipt_and_supersedes_the_orphan_packet(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    delivery = _delivery(database, channels, seat_port, manifest_root)
    event = wake_event(manifest_root)
    await delivery.deliver(PROJECT, event)
    orphan_key = seat_port.deliver_calls[0].dispatch_key
    assert seat_port.state_of(orphan_key) == "published"

    # Rotate the reviewer channel onto a new seat generation -- the
    # existing dispatch receipt now names a STALE (thread_id, generation).
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired' WHERE cell_id = ? "
            "AND generation = 1",
            ("cell-reviewer",),
        )
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, state, bound_at) "
            "VALUES ('wb-cell-reviewer-2', 'cell-reviewer', 2, 'sess-2', "
            "'max-a', 'active', ?)",
            (NOW.isoformat(),),
        )
    channels.rotate_seat(
        PROJECT,
        expected_thread_id="cell-reviewer",
        expected_generation=1,
        seat_ref=SeatRef(
            "claude-code", PROJECT, "merger", "cell-reviewer", 2, "sess-2"
        ),
    )

    result = await delivery.deliver(PROJECT, event)

    assert seat_port.state_of(orphan_key) == "superseded"
    assert len(seat_port.deliver_calls) == 2
    new_packet = seat_port.deliver_calls[1]
    assert new_packet.subject_ref.generation == 2
    assert result.reason == "seat_receipt_pending"


# -- O3: inline reconciliation before submit-review --------------------------


@pytest.mark.asyncio
async def test_reconcile_dispatched_admission_commits_a_received_packet(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """INFRA-393 design section (c) O3: ``submit-review`` calls this
    inline, before ``MergerTurnService.submit_review`` runs, so a fast
    seat's already-received packet is admitted without waiting for the
    ordinary periodic tick."""

    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    delivery = _delivery(database, channels, seat_port, manifest_root)
    event = wake_event(manifest_root)
    first = await delivery.deliver(PROJECT, event)
    assert first.reason == "seat_receipt_pending"
    packet = seat_port.deliver_calls[0]
    seat_port.simulate_receipt(packet.dispatch_key, session_id="sess-1")

    committed = await delivery.reconcile_dispatched_admission(PROJECT, event.event_id)

    assert committed is True
    wake_row = database.execute(
        "SELECT state, admission_kind FROM wake_deliveries WHERE project_key = ? "
        "AND event_id = ?",
        (PROJECT, event.event_id),
    ).fetchone()
    assert wake_row["state"] == "delivered"
    assert wake_row["admission_kind"] == "channel_receipt"


@pytest.mark.asyncio
async def test_inline_reconcile_admits_a_received_packet_dispatched_with_a_drift_hint(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """INFRA-393 rehearsal finding: ``release_next_candidate`` dispatches
    the wake WITH the advisory administrative-drift hint, while the
    inline ``submit-review`` reconcile rebuilds the event from the
    durable row with none -- a different render of the SAME wake. The
    packet the seat durably received must be admitted, never cleared
    and replaced by a second packet ("no outstanding wake")."""

    from hermes_orchestrator.emission import wake_event_with_drift_hint
    from hermes_orchestrator.review_drift import DriftVerdict

    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    delivery = _delivery(database, channels, seat_port, manifest_root)
    event = wake_event(manifest_root)
    hinted = wake_event_with_drift_hint(
        event, DriftVerdict("administrative", "only docs changed", ("docs/a.md",))
    )
    assert hinted.render(1) != event.render(1)
    first = await delivery.deliver(PROJECT, hinted)
    assert first.reason == "seat_receipt_pending"
    packet = seat_port.deliver_calls[0]
    seat_port.simulate_receipt(packet.dispatch_key, session_id="sess-1")

    committed = await delivery.reconcile_dispatched_admission(PROJECT, event.event_id)

    assert committed is True
    # A matching receipt is always replayed through the port under its
    # own key (the interrupted-delivery repair); the adapter dedups, so
    # no second packet exists and every call carried the same key.
    assert {call.dispatch_key for call in seat_port.deliver_calls} == {
        packet.dispatch_key
    }
    assert database.scalar("SELECT count(*) FROM seat_packets") == 1
    wake_row = database.execute(
        "SELECT state, admission_kind, dispatch_key FROM wake_deliveries "
        "WHERE project_key = ? AND event_id = ?",
        (PROJECT, event.event_id),
    ).fetchone()
    assert wake_row["state"] == "delivered"
    assert wake_row["admission_kind"] == "channel_receipt"
    assert wake_row["dispatch_key"] == packet.dispatch_key


@pytest.mark.asyncio
async def test_a_changed_render_still_replaces_a_packet_the_seat_never_received(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """The guard above is scoped to a RECEIVED packet only: an
    unfetched dispatch whose render changed is still cleared and
    superseded by the fresh one, exactly as before."""

    from hermes_orchestrator.emission import wake_event_with_drift_hint
    from hermes_orchestrator.review_drift import DriftVerdict

    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    delivery = _delivery(database, channels, seat_port, manifest_root)
    event = wake_event(manifest_root)
    hinted = wake_event_with_drift_hint(
        event, DriftVerdict("administrative", "only docs changed", ("docs/a.md",))
    )
    await delivery.deliver(PROJECT, hinted)
    stale = seat_port.deliver_calls[0]

    second = await delivery.deliver(PROJECT, event)

    assert second.reason == "seat_receipt_pending"
    assert len(seat_port.deliver_calls) == 2
    assert seat_port.packet_state(stale.dispatch_key[:32]) == "superseded"
    fresh = seat_port.deliver_calls[-1]
    assert fresh.dispatch_key != stale.dispatch_key
    assert seat_port.packet_state(fresh.dispatch_key[:32]) == "published"


@pytest.mark.asyncio
async def test_reconcile_dispatched_admission_is_a_noop_before_receipt(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    delivery = _delivery(database, channels, seat_port, manifest_root)
    event = wake_event(manifest_root)
    # The first attempt's own reconcile fails (nothing received yet)
    # and releases the claim back to 'pending' -- record_wake_dispatch's
    # own retry contract -- but keeps the dispatch receipt intact.
    await delivery.deliver(PROJECT, event)

    committed = await delivery.reconcile_dispatched_admission(PROJECT, event.event_id)

    assert committed is False
    # Never re-dispatched a second packet just to check.
    assert len(seat_port.written) == 1
    assert seat_port.packet_count() == 1
    wake_row = database.execute(
        "SELECT state FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
        (PROJECT, event.event_id),
    ).fetchone()
    assert wake_row["state"] == "pending"


@pytest.mark.asyncio
async def test_reconcile_dispatched_admission_is_a_noop_with_no_dispatch_at_all(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    delivery = _delivery(database, channels, seat_port, manifest_root)

    committed = await delivery.reconcile_dispatched_admission(
        PROJECT, "evt-never-dispatched"
    )

    assert committed is False


# -- CI-repair parity ---------------------------------------------------------


@pytest.mark.asyncio
async def test_deliver_ci_repair_delivers_a_packet_and_marks_delivered(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    delivery = _delivery(database, channels, seat_port, manifest_root)
    packet = CorrectionPacket(
        severity="Critical",
        repository="owner/demo",
        branch="feature/eng-9",
        pr_number=1,
        reviewed_sha=CANDIDATE,
        evidence="CI run 42 failed",
        acceptance_criterion="CI is green",
        required_correction="fix the lint error",
        required_tests=("uv run pytest -q",),
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, repository, "
            "pr_number, integration_branch, candidate_sha, candidate_branch, "
            "state, recorded_at, updated_at) "
            "VALUES (?, ?, 'owner/demo', 1, 'main', ?, 'feature/eng-9', "
            "'failed', ?, ?)",
            (PROJECT, "f" * 40, CANDIDATE, NOW.isoformat(), NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO ci_repair_wakes(project_key, merge_sha, repository, "
            "pr_number, candidate_branch, candidate_sha, packet_json, "
            "state, created_at, updated_at) "
            "VALUES (?, ?, 'owner/demo', 1, 'feature/eng-9', ?, ?, "
            "'pending', ?, ?)",
            (
                PROJECT,
                "f" * 40,
                CANDIDATE,
                json.dumps(packet_to_dict(packet), sort_keys=True),
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
    wake = channels.ci_repair_wake(PROJECT, "f" * 40)
    assert wake is not None

    result = await delivery.deliver_ci_repair(PROJECT, wake)

    assert result.delivered is True
    assert len(seat_port.deliver_calls) == 1
    assert seat_port.deliver_calls[0].packet_type == CI_REPAIR_PACKET_TYPE
    delivered = channels.delivered_ci_repairs(PROJECT)
    assert len(delivered) == 1


@pytest.mark.asyncio
async def test_owner_endpoint_available_is_always_false(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    delivery = _delivery(database, channels, seat_port, manifest_root)
    assert delivery.owner_endpoint_available is False


# -- competing dispatch on two connections -----------------------------------


@pytest.mark.asyncio
async def test_competing_dispatch_on_two_connections_lets_one_win(
    tmp_path: Path, project_config: ProjectConfig, manifest_root: Path
) -> None:
    db_path = tmp_path / "state.db"
    database1 = Database.open(db_path)
    database2 = Database.open(db_path)
    try:
        channels1 = await _bound_channels(database1, project_config)
        seat_port = RealSeatPort(database1)
        event = wake_event(manifest_root)

        # database1 claims the wake directly.
        from hermes_orchestrator.manifests import read_manifest_snapshot

        manifest_snapshot = read_manifest_snapshot(
            Path(event.manifest_path),
            root=manifest_root,
            expected_digest=event.manifest_digest,
        )
        registration = channels1.register_wake(
            PROJECT, event, manifest=manifest_snapshot
        )
        assert registration.state == "pending"

        channels2 = SeatReviewerChannels(
            database=database2,
            projects={PROJECT: project_config},
            now=lambda: NOW,
            merger_binding=lambda project_key: _ClaudeBinding(),
        )
        delivery2 = _delivery(
            database2,
            channels2,
            seat_port,
            manifest_root,
            seat_ref_for=seat_ref_from_active_binding(
                channels2, database2, runtime="claude-code"
            ),
        )

        result = await delivery2.deliver(PROJECT, event)

        assert result.delivered is False
        assert result.reason == "delivery_in_flight"
        assert seat_port.deliver_calls == []
    finally:
        database1.close()
        database2.close()


# -- C2: an interrupted delivery converges on exactly one packet -------------


def _claim_and_receipt_without_packet(
    channels: SeatReviewerChannels, event: WakeEvent, manifest_root: Path
) -> str:
    """Stage EXACTLY what the pre-transaction deliverer left behind when
    it died between ``record_wake_dispatch`` and the port's ``deliver``:
    a committed receipt, no packet, the claim given back. Driven through
    the real store methods that code called, never a hand-written row.
    """

    from hermes_orchestrator.codex_merger import wake_input_digest
    from hermes_orchestrator.manifests import read_manifest_snapshot

    snapshot = read_manifest_snapshot(
        Path(event.manifest_path),
        root=manifest_root,
        expected_digest=event.manifest_digest,
    )
    registration = channels.register_wake(PROJECT, event, manifest=snapshot)
    assert registration.claim_token is not None
    receipt = channels.record_wake_dispatch(
        PROJECT,
        event.event_id,
        claim_token=registration.claim_token,
        thread_id="cell-reviewer",
        generation=1,
        input_digest=wake_input_digest(_rendered(event, 1)),
    )
    assert receipt is not None
    channels.record_wake_attempt_failed(
        PROJECT, event.event_id, claim_token=registration.claim_token
    )
    return receipt.dispatch_key


@pytest.mark.asyncio
async def test_a_receipt_with_no_packet_is_redelivered_under_its_own_key(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """C2: a matching receipt goes back through the port with ITS key
    before it is reconciled. Every retry converges on exactly one
    packet, and the seat's fetch then admits the wake -- the wake is
    never wedged on a receipt whose packet was never written."""

    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    delivery = _delivery(database, channels, seat_port, manifest_root)
    event = wake_event(manifest_root)
    receipt_key = _claim_and_receipt_without_packet(channels, event, manifest_root)
    assert seat_port.packet_count() == 0

    for _ in range(3):
        result = await delivery.deliver(PROJECT, event)
        assert result.reason == "seat_receipt_pending"

    assert seat_port.packet_count() == 1
    assert [packet.dispatch_key for packet in seat_port.written] == [receipt_key]
    assert _wake_row(database)["dispatch_key"] == receipt_key
    seat_port.simulate_receipt(receipt_key, session_id="sess-1")
    admitted = await delivery.deliver(PROJECT, event)
    assert admitted.delivered is True
    assert admitted.reason == "channel_receipt_admitted"


@pytest.mark.asyncio
async def test_a_failed_port_delivery_rolls_back_its_receipt_and_the_retry_sends_one(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """C2: receipt and packet are ONE transaction. The port raising
    (``database is locked``) leaves neither behind, the claim is given
    back, and the retry dispatches exactly one packet."""

    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    delivery = _delivery(database, channels, seat_port, manifest_root)
    event = wake_event(manifest_root)
    seat_port.fail_deliver = sqlite3.OperationalError("database is locked")

    failed = await delivery.deliver(PROJECT, event)

    assert failed.delivered is False
    assert failed.reason == "seat_delivery_failed"
    assert "database is locked" in (failed.detail or "")
    row = _wake_row(database)
    assert (row["state"], row["claim_token"], row["dispatch_key"]) == (
        "pending",
        None,
        None,
    )
    assert seat_port.packet_count() == 0
    assert _dump(database, "channel_events") == []

    retried = await delivery.deliver(PROJECT, event)
    again = await delivery.deliver(PROJECT, event)

    assert retried.reason == again.reason == "seat_receipt_pending"
    assert seat_port.packet_count() == 1
    seat_port.simulate_receipt(seat_port.written[0].dispatch_key, session_id="sess-1")
    admitted = await delivery.deliver(PROJECT, event)
    assert admitted.reason == "channel_receipt_admitted"


def test_two_connections_delivering_the_same_wake_write_exactly_one_packet(
    tmp_path: Path, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """Competing mutation: two deliverers on two connections race for
    the same pending wake. Whoever loses the claim refuses
    ``delivery_in_flight``; whoever follows the winner finds its receipt
    and redelivers its key as a no-op. Either way: ONE packet."""

    db_path = tmp_path / "state.db"
    seed = Database.open(db_path)
    try:
        asyncio.run(_bound_channels(seed, project_config))
    finally:
        seed.close()
    event = wake_event(manifest_root)
    results: list[Any] = [None, None]
    errors: list[BaseException | None] = [None, None]
    barrier = threading.Barrier(2)

    def worker(index: int) -> None:
        database = Database.open(db_path)
        try:
            channels = SeatReviewerChannels(
                database=database,
                projects={PROJECT: project_config},
                now=lambda: NOW,
                merger_binding=lambda project_key: _ClaudeBinding(),
            )
            delivery = _delivery(
                database, channels, RealSeatPort(database), manifest_root
            )
            barrier.wait(timeout=5)
            results[index] = asyncio.run(delivery.deliver(PROJECT, event))
        except BaseException as error:  # asserted below
            errors[index] = error
        finally:
            database.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == [None, None], errors
    reasons = sorted(result.reason for result in results)
    assert reasons in (
        ["delivery_in_flight", "seat_receipt_pending"],
        ["seat_receipt_pending", "seat_receipt_pending"],
    ), reasons
    verify = Database.open(db_path)
    try:
        assert verify.scalar("SELECT count(*) FROM seat_packets") == 1
        assert (
            verify.scalar(
                "SELECT count(*) FROM channel_events "
                "WHERE kind = 'HARNESS_PACKET_READY'"
            )
            == 1
        )
        assert (
            verify.scalar(
                "SELECT count(*) FROM events "
                "WHERE event_type = 'wake_admission.dispatched'"
            )
            == 1
        )
    finally:
        verify.close()


# -- C3: supersede is scoped, and a retired packet is replaced ---------------


@pytest.mark.asyncio
async def test_a_ci_repair_dispatch_never_retires_an_unfetched_review_packet(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """C3 (the critique's probe): with a candidate packet ``published``,
    a CI-repair dispatch leaves it alone. BOTH packets stay fetchable
    and the review wake still admits."""

    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    delivery = _delivery(database, channels, seat_port, manifest_root)
    event = wake_event(manifest_root)
    await delivery.deliver(PROJECT, event)
    review_key = seat_port.written[0].dispatch_key
    _seed_ci_repair(database)
    wake = channels.ci_repair_wake(PROJECT, "f" * 40)
    assert wake is not None

    repair = await delivery.deliver_ci_repair(PROJECT, wake)

    assert repair.delivered is True
    repair_key = seat_port.written[1].dispatch_key
    assert seat_port.state_of(review_key) == "published"
    assert seat_port.state_of(repair_key) == "published"
    seat_port.simulate_receipt(review_key, session_id="sess-1")
    seat_port.simulate_receipt(repair_key, session_id="sess-1")
    admitted = await delivery.deliver(PROJECT, event)
    assert admitted.reason == "channel_receipt_admitted"


@pytest.mark.asyncio
async def test_a_packet_retired_under_a_live_receipt_is_replaced_by_exactly_one(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """C3: a packet ``superseded`` under a matching receipt can never be
    fetched. The next ``deliver`` clears that receipt and dispatches
    exactly ONE replacement with a key and packet id of its own; later
    passes are stable; the replacement's fetch admits the wake."""

    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    delivery = _delivery(database, channels, seat_port, manifest_root)
    event = wake_event(manifest_root)
    await delivery.deliver(PROJECT, event)
    retired_key = seat_port.written[0].dispatch_key
    seat_port.supersede(retired_key[:32])
    assert seat_port.state_of(retired_key) == "superseded"

    replaced = await delivery.deliver(PROJECT, event)
    stable = await delivery.deliver(PROJECT, event)

    assert replaced.reason == stable.reason == "seat_receipt_pending"
    assert len(seat_port.written) == 2
    replacement = seat_port.written[1]
    assert replacement.dispatch_key[:32] != retired_key[:32]
    assert replacement.body == (
        f"{render_contract_header(MERGER_CONTRACT_VERSION, redispatch=1)}"
        f"\n\n{event.render(1)}"
    )
    assert seat_port.state_of(retired_key) == "superseded"
    assert seat_port.state_of(replacement.dispatch_key) == "published"
    assert _wake_row(database)["dispatch_key"] == replacement.dispatch_key
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'wake_admission.receipt_cleared'"
        )
        == 1
    )
    adapter = ClaudeCodeSeatAdapter(database, EventStore(database), now=lambda: NOW)
    with pytest.raises(SeatAdapterRefused) as refused:
        adapter.receive("sess-1", retired_key[:32])
    assert refused.value.reason == "packet_superseded"
    seat_port.simulate_receipt(replacement.dispatch_key, session_id="sess-1")
    admitted = await delivery.deliver(PROJECT, event)
    assert admitted.reason == "channel_receipt_admitted"


@pytest.mark.asyncio
async def test_a_packet_retired_before_reconcile_is_replaced_in_the_same_delivery(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """C3, ``_reconcile``'s own branch: the packet is already
    ``superseded`` when the receipt that matches it is reconciled. The
    claim is kept, the receipt is cleared, and exactly ONE replacement
    is dispatched -- inside this one ``deliver``."""

    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    delivery = _delivery(database, channels, seat_port, manifest_root)
    event = wake_event(manifest_root)
    seat_port.retire_next_delivery = True

    result = await delivery.deliver(PROJECT, event)

    assert result.reason == "seat_receipt_pending"
    states = [seat_port.state_of(packet.dispatch_key) for packet in seat_port.written]
    assert states == ["superseded", "published"]
    row = _wake_row(database)
    assert (row["state"], row["claim_token"], row["dispatch_key"]) == (
        "pending",
        None,
        seat_port.written[1].dispatch_key,
    )
    seat_port.simulate_receipt(seat_port.written[1].dispatch_key, session_id="sess-1")
    admitted = await delivery.deliver(PROJECT, event)
    assert admitted.reason == "channel_receipt_admitted"
    assert seat_port.packet_count() == 2


# -- INFRA-533: admission proves the packet that was SENT ---------------------


class _Clock:
    """A moving wall clock shared by the store, the adapter and the
    deliverer -- the fixed ``NOW`` every other test uses can never order
    a receipt's ``dispatched_at`` after its packet's ``received_at``."""

    def __init__(self) -> None:
        self.at = NOW

    def __call__(self) -> datetime:
        return self.at

    def advance(self, seconds: int) -> None:
        from datetime import timedelta

        self.at = self.at + timedelta(seconds=seconds)


async def _clocked(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> tuple[_Clock, SeatReviewerChannels, RealSeatPort, ClaudeMergerDelivery]:
    clock = _Clock()
    channels = await _bound_channels(database, project_config, clock=clock)
    seat_port = RealSeatPort(database, clock=clock)
    delivery = _delivery(database, channels, seat_port, manifest_root, clock=clock)
    return clock, channels, seat_port, delivery


def _foreign_receipt_clear(
    channels: SeatReviewerChannels, event: WakeEvent, manifest_root: Path
) -> None:
    """Stage what the 2026-09-23 INFRA-517 wake saw: ANOTHER deliverer
    (``codex_queue``, whose render never matches a Claude packet)
    claimed the row, cleared its dispatch receipt and gave the claim
    back -- after the seat had already received the packet. Driven
    through the real store methods that deliverer calls."""

    from hermes_orchestrator.manifests import read_manifest_snapshot

    snapshot = read_manifest_snapshot(
        Path(event.manifest_path),
        root=manifest_root,
        expected_digest=event.manifest_digest,
    )
    registration = channels.register_wake(PROJECT, event, manifest=snapshot)
    assert registration.claim_token is not None
    assert channels.clear_wake_dispatch(
        PROJECT, event.event_id, claim_token=registration.claim_token
    )
    channels.record_wake_attempt_failed(
        PROJECT, event.event_id, claim_token=registration.claim_token
    )


def _retry_pending_total(database: Database) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'wake_admission.retry_pending'"
        )
    )


@pytest.mark.asyncio
async def test_a_received_packet_is_admitted_after_its_receipt_was_cleared(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """INFRA-533 (the 735-attempt INFRA-517 wake): the seat received
    the packet, then a foreign clear dropped the receipt. The next tick
    re-records a receipt for the SAME packet (the render, hence the
    key, is unchanged). That receipt must name the moment the packet
    was actually dispatched -- a fresh ``dispatched_at`` after the
    packet's ``received_at`` made every admission ``admitted_before_
    dispatch`` and left the wake at ``seat_receipt_pending`` forever."""

    clock, channels, seat_port, delivery = await _clocked(
        database, project_config, manifest_root
    )
    event = wake_event(manifest_root)
    first = await delivery.deliver(PROJECT, event)
    assert first.reason == "seat_receipt_pending"
    packet = seat_port.written[0]
    clock.advance(7)
    seat_port.simulate_receipt(packet.dispatch_key, session_id="sess-1")
    clock.advance(28)
    _foreign_receipt_clear(channels, event, manifest_root)
    assert channels.wake_dispatch(PROJECT, event.event_id) is None
    clock.advance(43)
    pending_before = _retry_pending_total(database)

    result = await delivery.deliver(PROJECT, event)

    assert result.delivered is True
    assert result.reason == "channel_receipt_admitted"
    assert _retry_pending_total(database) == pending_before
    assert seat_port.packet_count() == 1
    assert seat_port.state_of(packet.dispatch_key) == "received"
    row = _wake_row(database)
    created_at = database.scalar(
        "SELECT created_at FROM seat_packets WHERE dispatch_key = ?",
        (packet.dispatch_key,),
    )
    assert (row["state"], row["admission_kind"], row["dispatch_key"]) == (
        "delivered",
        "channel_receipt",
        packet.dispatch_key,
    )
    assert row["dispatched_at"] == created_at


@pytest.mark.asyncio
async def test_a_render_that_changed_after_receipt_admits_the_dispatched_packet(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """INFRA-533 (1): the header a later tick renders differs from the
    one dispatched (here a contract-version bump between ticks). The
    seat received exactly what was dispatched, so that packet is
    admitted on the first tick -- no replacement, no retry loop."""

    clock, channels, seat_port, delivery = await _clocked(
        database, project_config, manifest_root
    )
    event = wake_event(manifest_root)
    await delivery.deliver(PROJECT, event)
    packet = seat_port.written[0]
    clock.advance(5)
    seat_port.simulate_receipt(packet.dispatch_key, session_id="sess-1")
    clock.advance(60)
    later = _delivery(
        database,
        channels,
        seat_port,
        manifest_root,
        clock=clock,
        contract_version="claude-merger-v-next",
    )
    pending_before = _retry_pending_total(database)

    result = await later.deliver(PROJECT, event)

    assert result.reason == "channel_receipt_admitted"
    assert _retry_pending_total(database) == pending_before
    assert len(seat_port.written) == 1
    assert _wake_row(database)["dispatch_key"] == packet.dispatch_key


@pytest.mark.asyncio
async def test_a_genuinely_changed_unreceived_packet_is_replaced_exactly_once(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """INFRA-533 (2): the body changed while the packet was still
    unfetched. It is superseded and replaced by exactly ONE packet
    (one ``receipt_cleared``), later ticks are stable, and the new
    packet's receipt admits the wake."""

    clock, channels, seat_port, delivery = await _clocked(
        database, project_config, manifest_root
    )
    event = wake_event(manifest_root)
    await delivery.deliver(PROJECT, event)
    stale = seat_port.written[0]
    clock.advance(30)
    later = _delivery(
        database,
        channels,
        seat_port,
        manifest_root,
        clock=clock,
        contract_version="claude-merger-v-next",
    )

    replaced = await later.deliver(PROJECT, event)
    clock.advance(30)
    stable = await later.deliver(PROJECT, event)

    assert replaced.reason == stable.reason == "seat_receipt_pending"
    assert len(seat_port.written) == 2
    fresh = seat_port.written[1]
    assert fresh.dispatch_key[:32] != stale.dispatch_key[:32]
    assert seat_port.state_of(stale.dispatch_key) == "superseded"
    assert seat_port.state_of(fresh.dispatch_key) == "published"
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'wake_admission.receipt_cleared'"
        )
        == 1
    )
    clock.advance(5)
    seat_port.simulate_receipt(fresh.dispatch_key, session_id="sess-1")
    clock.advance(5)
    admitted = await later.deliver(PROJECT, event)
    assert admitted.reason == "channel_receipt_admitted"
    assert _wake_row(database)["dispatch_key"] == fresh.dispatch_key
    assert seat_port.packet_count() == 2


@pytest.mark.asyncio
async def test_replaying_the_tick_after_admission_writes_nothing(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """INFRA-533 (3): once admitted, every later tick -- including the
    inline ``submit-review`` reconcile -- is a no-op: no packet, no
    receipt change, no event."""

    clock, channels, seat_port, delivery = await _clocked(
        database, project_config, manifest_root
    )
    event = wake_event(manifest_root)
    await delivery.deliver(PROJECT, event)
    packet = seat_port.written[0]
    clock.advance(5)
    seat_port.simulate_receipt(packet.dispatch_key, session_id="sess-1")
    clock.advance(5)
    _foreign_receipt_clear(channels, event, manifest_root)
    clock.advance(5)
    admitted = await delivery.deliver(PROJECT, event)
    assert admitted.reason == "channel_receipt_admitted"
    before = (
        _dump(database, "seat_packets"),
        _dump(database, "wake_deliveries"),
        _event_total(database),
    )

    clock.advance(60)
    replay = await delivery.deliver(PROJECT, event)
    inline = await delivery.reconcile_dispatched_admission(PROJECT, event.event_id)

    assert replay.reason == "duplicate_delivered"
    assert inline is False
    assert (
        _dump(database, "seat_packets"),
        _dump(database, "wake_deliveries"),
        _event_total(database),
    ) == before


async def _received_packet(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> tuple[
    _Clock,
    SeatReviewerChannels,
    RealSeatPort,
    ClaudeMergerDelivery,
    WakeEvent,
    SeatPacket,
]:
    """A deliverer with the production coordinator hook and provenance
    gate, whose first tick dispatched one packet that ``sess-1`` (the
    seat's active session) then received."""

    clock, channels, seat_port, _unused = await _clocked(
        database, project_config, manifest_root
    )
    _seed_development_cell(database)
    event = wake_event(manifest_root)
    _seed_complete_provenance(database, event)
    wiring = _coordinator_wiring(database)
    hooked = _delivery(
        database,
        channels,
        seat_port,
        manifest_root,
        clock=clock,
        coordinator_action=wiring["coordinator_action"],
        provenance_gate=wiring["provenance_gate"],
    )
    await hooked.deliver(PROJECT, event)
    packet = seat_port.written[0]
    clock.advance(5)
    seat_port.simulate_receipt(packet.dispatch_key, session_id="sess-1")
    clock.advance(5)
    return clock, channels, seat_port, hooked, event, packet


async def _received_by_a_previous_session(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> tuple[_Clock, RealSeatPort, ClaudeMergerDelivery, WakeEvent, SeatPacket]:
    """A SYNTHETIC durable admission defect: just before the admission
    commit, the received packet's recorded fetching session is rewritten
    to one that is not the seat's active session, so the in-transaction
    binding check refuses it as ``seat_packet_binding``. It stands in
    for every durable defect code (``admission_proof_defect`` codes,
    ``receipt_binding``) while leaving the channel and seat binding
    intact, so the replacement is deliverable in the same tick. It is
    NOT the Merger's real restart scenario -- see
    ``test_a_moved_seat_session_recovers_through_rotation``."""

    clock, _channels, seat_port, hooked, event, packet = await _received_packet(
        database, project_config, manifest_root
    )

    def _synthetic_session_defect() -> None:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE seat_packets SET session_id = 'sess-synthetic' "
                "WHERE dispatch_key = ?",
                (packet.dispatch_key,),
            )

    seat_port.before_admission = _synthetic_session_defect
    return clock, seat_port, hooked, event, packet


def _superseded_events(database: Database) -> list[dict[str, Any]]:
    return [
        json.loads(row["payload_json"])
        for row in database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'seat_packet.superseded' ORDER BY rowid"
        )
    ]


@pytest.mark.asyncio
async def test_a_received_packet_refused_by_its_binding_is_superseded_and_resent_once(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """INFRA-533 correction b9b76f90: a received packet that a durable
    binding defect refuses can never be admitted. One tick treats it as
    superseded -- the packet retired and the receipt cleared in one
    transaction -- and dispatches exactly one replacement under a new
    dispatch key (the redispatch count moved); the defect is named on
    the ``seat_packet.superseded`` event. Once the replacement is
    received, the next tick admits the wake."""

    clock, seat_port, hooked, event, packet = (
        await _received_by_a_previous_session(database, project_config, manifest_root)
    )

    result = await hooked.deliver(PROJECT, event)

    assert (result.delivered, result.reason) == (False, "seat_receipt_pending")
    assert seat_port.state_of(packet.dispatch_key) == "superseded"
    assert len(seat_port.written) == 2
    replacement = seat_port.written[1]
    assert replacement.dispatch_key != packet.dispatch_key
    assert "Redispatch 1:" in replacement.body
    assert seat_port.packet_count() == 2
    assert seat_port.state_of(replacement.dispatch_key) == "published"
    row = _wake_row(database)
    assert (row["state"], row["claim_token"], row["dispatch_key"]) == (
        "pending",
        None,
        replacement.dispatch_key,
    )
    assert _superseded_events(database) == [
        {
            "dispatch_key": packet.dispatch_key,
            "from_state": "received",
            "detail": "seat_packet_binding",
        }
    ]
    assert _coordinator_decisions(database) == []

    clock.advance(5)
    seat_port.simulate_receipt(replacement.dispatch_key, session_id="sess-1")
    clock.advance(5)
    admitted = await hooked.deliver(PROJECT, event)

    assert (admitted.delivered, admitted.reason) == (
        True,
        "channel_receipt_admitted",
    )
    row = _wake_row(database)
    assert (row["state"], row["dispatch_key"]) == (
        "delivered",
        replacement.dispatch_key,
    )
    assert seat_port.packet_count() == 2


def _wake_rows_but_attempts(database: Database) -> list[dict[str, Any]]:
    return [
        {key: row[key] for key in row.keys() if key != "attempts"}  # noqa: SIM118
        for row in database.execute("SELECT * FROM wake_deliveries ORDER BY rowid")
    ]


@pytest.mark.asyncio
async def test_replaying_the_tick_after_a_superseded_resend_writes_nothing(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """Replay: before the replacement is received, a second tick finds
    its own receipt and published packet unchanged -- no second
    replacement, no packet or receipt change, no event -- and reports
    ``seat_receipt_pending``. The one column that moves is the wake's
    ``attempts`` lease counter, which every ``seat_receipt_pending``
    tick bumps when it gives its claim back (unchanged behavior)."""

    _clock, seat_port, hooked, event, _packet = (
        await _received_by_a_previous_session(database, project_config, manifest_root)
    )
    first = await hooked.deliver(PROJECT, event)
    assert first.reason == "seat_receipt_pending"
    before = (
        _wake_rows_but_attempts(database),
        _dump(database, "seat_packets"),
        _event_total(database),
    )
    attempts = _wake_row(database)["attempts"]

    replay = await hooked.deliver(PROJECT, event)

    assert (replay.delivered, replay.reason) == (False, "seat_receipt_pending")
    assert (
        _wake_rows_but_attempts(database),
        _dump(database, "seat_packets"),
        _event_total(database),
    ) == before
    assert _wake_row(database)["attempts"] == attempts + 1
    assert len(seat_port.written) == 2


@pytest.mark.asyncio
async def test_a_moved_seat_session_recovers_through_rotation(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """The Merger's real scenario: the reviewer seat restarts (its cell
    gets a new active ``worker_bindings`` session) after it received
    the packet. Tick 1 retires the unadmittable packet, and its
    replacement to the old session fails ``seat_delivery_failed``
    (ordinary: no coordinator action). Tick 2 sees the seat is not the
    one the channel is bound to: ``seat_generation_stale``. After the
    supported ``rotate_seat``, the next tick dispatches a fresh packet
    to the new session, and once that is received the tick after it
    admits the wake."""

    clock, channels, seat_port, hooked, event, packet = await _received_packet(
        database, project_config, manifest_root
    )

    def _seat_restarts() -> None:
        _seed_worker_binding(
            database, cell_id="cell-reviewer", generation=2, session_id="sess-2"
        )

    seat_port.before_admission = _seat_restarts

    first = await hooked.deliver(PROJECT, event)

    assert (first.delivered, first.reason) == (False, "seat_delivery_failed")
    assert seat_port.state_of(packet.dispatch_key) == "superseded"
    assert seat_port.packet_count() == 1
    assert _superseded_events(database) == [
        {
            "dispatch_key": packet.dispatch_key,
            "from_state": "received",
            "detail": "seat_packet_binding",
        }
    ]
    row = _wake_row(database)
    assert (row["state"], row["claim_token"], row["dispatch_key"]) == (
        "pending",
        None,
        None,
    )
    assert _coordinator_decisions(database) == []

    clock.advance(5)
    stale = await hooked.deliver(PROJECT, event)
    assert (stale.delivered, stale.reason) == (False, "seat_generation_stale")
    assert seat_port.packet_count() == 1

    channels.rotate_seat(
        PROJECT,
        expected_thread_id="cell-reviewer",
        expected_generation=1,
        seat_ref=SeatRef(
            "claude-code", PROJECT, "merger", "cell-reviewer", 2, "sess-2"
        ),
    )
    clock.advance(5)
    dispatched = await hooked.deliver(PROJECT, event)

    assert (dispatched.delivered, dispatched.reason) == (
        False,
        "seat_receipt_pending",
    )
    assert seat_port.packet_count() == 2
    fresh = seat_port.written[-1]
    assert fresh.dispatch_key != packet.dispatch_key
    assert fresh.subject_ref.session_id == "sess-2"
    assert seat_port.state_of(fresh.dispatch_key) == "published"

    clock.advance(5)
    seat_port.simulate_receipt(fresh.dispatch_key, session_id="sess-2")
    clock.advance(5)
    admitted = await hooked.deliver(PROJECT, event)

    assert (admitted.delivered, admitted.reason) == (
        True,
        "channel_receipt_admitted",
    )
    row = _wake_row(database)
    assert (row["state"], row["dispatch_key"]) == (
        "delivered",
        fresh.dispatch_key,
    )


@pytest.mark.asyncio
async def test_a_transient_admission_cas_miss_defers_and_retires_nothing(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """The binding holds but another candidate holds the reviewer at
    the admission commit: ``admission_deferred`` (ordinary), the
    received packet stays ``received`` under its receipt, and no
    packet is retired or resent."""

    clock, _channels, seat_port, delivery = await _clocked(
        database, project_config, manifest_root
    )
    event = wake_event(manifest_root)
    await delivery.deliver(PROJECT, event)
    packet = seat_port.written[0]
    clock.advance(5)
    seat_port.simulate_receipt(packet.dispatch_key, session_id="sess-1")
    clock.advance(5)

    def _other_candidate_holds_reviewer() -> None:
        columns = [
            str(row["name"])
            for row in database.execute("PRAGMA table_info(wake_deliveries)")
        ]
        fixed = ("event_id", "state", "candidate_sha", "dispatch_key")
        rest = ", ".join(c for c in columns if c not in fixed)
        with database.transaction() as connection:
            connection.execute(
                f"INSERT INTO wake_deliveries({', '.join(fixed)}, {rest}) "
                f"SELECT 'evt-other', 'delivered', ?, NULL, {rest} "
                "FROM wake_deliveries WHERE event_id = 'evt-1'",
                ("3" * 40,),
            )

    seat_port.before_admission = _other_candidate_holds_reviewer

    deferred = await delivery.deliver(PROJECT, event)

    assert (deferred.delivered, deferred.reason, deferred.detail) == (
        False,
        "admission_deferred",
        None,
    )
    assert seat_port.state_of(packet.dispatch_key) == "received"
    assert seat_port.packet_count() == 1
    assert _wake_row(database)["dispatch_key"] == packet.dispatch_key
    assert _superseded_events(database) == []


@pytest.mark.asyncio
async def test_the_codex_deliverer_refuses_a_seat_channel_wake_with_zero_writes(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """INFRA-533 root cause: a single-runtime Codex stack handed a
    Claude seat's wake claimed it, re-rendered it in Codex form and
    cleared the receipt of a packet the seat had already received.
    ``CodexQueueDelivery.deliver`` now refuses ``seat_runtime_thread``
    before any claim or receipt read, writing nothing; the Claude
    deliverer then admits the received packet on its own receipt."""

    from hermes_orchestrator.codex_queue import CodexQueueDelivery

    clock, channels, seat_port, delivery = await _clocked(
        database, project_config, manifest_root
    )
    event = wake_event(manifest_root)
    await delivery.deliver(PROJECT, event)
    packet = seat_port.written[0]
    clock.advance(5)
    seat_port.simulate_receipt(packet.dispatch_key, session_id="sess-1")
    clock.advance(5)
    receipt = channels.wake_dispatch(PROJECT, event.event_id)
    before = (
        _dump(database, "wake_deliveries"),
        _dump(database, "seat_packets"),
        _event_total(database),
    )
    codex = CodexQueueDelivery(
        channels=channels, manifest_root=manifest_root, now=clock
    )

    refused = await codex.deliver(PROJECT, event)

    assert (refused.delivered, refused.reason) == (False, "seat_runtime_thread")
    assert refused.thread_id == "cell-reviewer"
    assert (
        _dump(database, "wake_deliveries"),
        _dump(database, "seat_packets"),
        _event_total(database),
    ) == before
    assert channels.wake_dispatch(PROJECT, event.event_id) == receipt
    admitted = await delivery.deliver(PROJECT, event)
    assert admitted.reason == "channel_receipt_admitted"


# -- I1: the CI-repair packet is publishable and bound to the seat -----------


@pytest.mark.asyncio
async def test_ci_repair_packet_id_is_publishable_and_a_rotation_gets_its_own_packet(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """I1: ``ci_repair_wakes.dispatch_key`` keeps ``ci-repair:<sha>``,
    while the SEAT packet's key is 64 hex binding project, merge sha,
    thread, generation and body -- so after a rotate and a reopen the
    new seat gets a packet of its own instead of a silent dedup."""

    merge_sha = "f" * 40
    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    delivery = _delivery(database, channels, seat_port, manifest_root)
    _seed_ci_repair(database, merge_sha)
    wake = channels.ci_repair_wake(PROJECT, merge_sha)
    assert wake is not None

    first = await delivery.deliver_ci_repair(PROJECT, wake)

    assert first.delivered is True
    first_packet = seat_port.written[0]
    assert re.fullmatch(r"[0-9a-f]{64}", first_packet.dispatch_key)
    receipt = database.execute(
        "SELECT dispatch_key FROM ci_repair_wakes WHERE merge_sha = ?", (merge_sha,)
    ).fetchone()
    assert receipt["dispatch_key"] == f"ci-repair:{merge_sha}"

    _seed_worker_binding(database, cell_id="cell-b", generation=1, session_id="sess-b")
    channels.rotate_seat(
        PROJECT,
        expected_thread_id="cell-reviewer",
        expected_generation=1,
        seat_ref=SeatRef("claude-code", PROJECT, "merger", "cell-b", 1, "sess-b"),
    )
    assert channels.reopen_ci_repair_for_live_binding(
        PROJECT, merge_sha, thread_id="cell-b", generation=2
    )
    reopened = channels.ci_repair_wake(PROJECT, merge_sha)
    assert reopened is not None

    second = await delivery.deliver_ci_repair(PROJECT, reopened)

    assert second.delivered is True
    assert len(seat_port.written) == 2
    second_packet = seat_port.written[1]
    assert second_packet.dispatch_key != first_packet.dispatch_key
    assert second_packet.subject_ref == SeatRef(
        "claude-code", PROJECT, "merger", "cell-b", 1, "sess-b"
    )
    # The retired seat's unfetched packet about the SAME repair is
    # retired with it; the new seat's is live and fetchable.
    assert seat_port.state_of(first_packet.dispatch_key) == "superseded"
    assert seat_port.state_of(second_packet.dispatch_key) == "published"
    assert await channels.thread_status("cell-b") == "idle"
    seat_port.simulate_receipt(second_packet.dispatch_key, session_id="sess-b")
    # M4: received AND its repair still open -> active; settled -> idle.
    assert await channels.thread_status("cell-b") == "active"
    with database.transaction() as connection:
        connection.execute(
            "UPDATE ci_repair_wakes SET state = 'repaired' WHERE merge_sha = ?",
            (merge_sha,),
        )
    assert await channels.thread_status("cell-b") == "idle"


@pytest.mark.asyncio
async def test_publish_pending_pushes_the_ci_repair_packet_to_the_live_seat(
    tmp_path: Path, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """I1: the real ``ChannelHub.publish_pending`` pushes the CI-repair
    packet to the seat's registered sidecar. Its old ``ci-repair:...``
    packet id raised ``ValueError`` out of ``publish`` instead."""

    import tempfile

    from hermes_orchestrator.channel_hub import ChannelCapabilities
    from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
    from tests.test_channel_hub import (
        LEAD,
        Sidecar,
        hub_for,
        issued_capability,
        register_message,
    )

    session = "12121212-3434-4565-8787-909090909090"
    database = Database.open(tmp_path / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "profile_alias, session_id, lane_role, created_at, updated_at) "
                "VALUES ('cell-reviewer', ?, 'active', 'max-a', ?, 'harness', ?, ?)",
                (PROJECT, session, NOW.isoformat(), NOW.isoformat()),
            )
        channels = await _bound_channels(
            database, project_config, session_id=session
        )
        bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
        binding = bindings.bind_lead(
            project_key=PROJECT,
            cell_id="cell-reviewer",
            session_id=session,
            profile_alias="max-a",
            ref=LEAD,
        )
        bindings.record_classic(binding.binding_id, session)
        capabilities = ChannelCapabilities(
            database=database, state_dir=tmp_path / "state"
        )
        seat_port = RealSeatPort(database)
        delivery = _delivery(database, channels, seat_port, manifest_root)
        _seed_ci_repair(database)
        wake = channels.ci_repair_wake(PROJECT, "f" * 40)
        assert wake is not None
        with tempfile.TemporaryDirectory() as short:
            hub = hub_for(database, bindings, capabilities, Path(short) / "hub.sock")
            await hub.start()
            try:
                sidecar = await Sidecar.connect(hub.socket_path)
                await sidecar.send(
                    register_message(
                        issued_capability(capabilities, session),
                        cell_id="cell-reviewer",
                        session_id=session,
                        profile="max-a",
                    )
                )
                assert await sidecar.receive() == {"op": "registered", "proto": 1}

                result = await delivery.deliver_ci_repair(PROJECT, wake)
                assert result.delivered is True
                packet_id = seat_port.written[0].dispatch_key[:32]

                published = await hub.publish_pending()

                assert published == (f"HARNESS_PACKET_READY {packet_id}",)
                pushed = await sidecar.receive()
                assert pushed["kind"] == "HARNESS_PACKET_READY"
                assert pushed["packet_id"] == packet_id
                assert pushed["session_id"] == session
                await sidecar.close()
            finally:
                await hub.stop()
    finally:
        database.close()


# -- I2: rotation by cell, the stale seat, and the wake the old seat held ----


@pytest.mark.asyncio
async def test_rotating_to_another_cell_redelivers_the_held_wake_to_the_new_seat(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """I2a + I2b: cell-A at channel generation 3, holding a DELIVERED
    wake, rotates onto cell-B at WORKER generation 1. The seat ref still
    resolves, the held wake is handed back, exactly one new packet goes
    to the new seat (the retired session cannot fetch it), the new
    seat's receipt admits it, and the row ``submit-review`` settles is
    bound to the new channel identity."""

    channels = await _bound_channels(
        database, project_config, cell_id="cell-a", generation=3, session_id="sess-a"
    )
    seat_port = RealSeatPort(database)
    resolver = seat_ref_from_active_binding(channels, database, runtime="claude-code")
    delivery = _delivery(
        database, channels, seat_port, manifest_root, seat_ref_for=resolver
    )
    event = wake_event(manifest_root)
    await delivery.deliver(PROJECT, event)
    old_key = seat_port.written[0].dispatch_key
    seat_port.simulate_receipt(old_key, session_id="sess-a")
    assert (await delivery.deliver(PROJECT, event)).reason == "channel_receipt_admitted"
    held = _wake_row(database)
    assert (held["state"], held["thread_id"], held["generation"]) == (
        "delivered",
        "cell-a",
        3,
    )

    _seed_worker_binding(database, cell_id="cell-b", generation=1, session_id="sess-b")
    new_seat = SeatRef("claude-code", PROJECT, "merger", "cell-b", 1, "sess-b")
    channel = channels.rotate_seat(
        PROJECT, expected_thread_id="cell-a", expected_generation=3, seat_ref=new_seat
    )

    assert (channel.thread_id, channel.generation, channel.state) == (
        "cell-b",
        4,
        "ready",
    )
    assert channels.bound_seat(PROJECT) == BoundSeat(PROJECT, "cell-b", 4, 1, "sess-b")
    assert resolver(PROJECT) == new_seat
    assert _wake_row(database)["state"] == "pending"

    dispatched = await delivery.deliver(PROJECT, event)

    assert dispatched.reason == "seat_receipt_pending"
    assert len(seat_port.written) == 2
    new_packet = seat_port.written[1]
    assert new_packet.subject_ref == new_seat
    assert new_packet.body == _rendered(event, 4)
    adapter = ClaudeCodeSeatAdapter(database, EventStore(database), now=lambda: NOW)
    with pytest.raises(SeatAdapterRefused) as refused:
        adapter.receive("sess-a", new_packet.dispatch_key[:32])
    assert refused.value.reason == "session_mismatch"
    seat_port.simulate_receipt(new_packet.dispatch_key, session_id="sess-b")
    admitted = await delivery.deliver(PROJECT, event)
    assert admitted.reason == "channel_receipt_admitted"
    settled_by = _wake_row(database)
    # Exactly what ``MergerTurnService.submit_review`` requires of the
    # new seat's submission: a ready channel whose (thread, generation)
    # the submission names, and this outstanding ``delivered`` wake.
    assert (
        settled_by["state"],
        settled_by["thread_id"],
        settled_by["generation"],
        settled_by["admission_kind"],
    ) == ("delivered", "cell-b", 4, "channel_receipt")
    assert seat_port.packet_count() == 2


@pytest.mark.asyncio
async def test_a_reseated_cell_without_a_rotate_is_stale_until_it_is_rotated(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """I2a: the active binding is resolved by cell, and the staleness
    check is the journaled bound seat -- the SAME cell re-seated at a
    new worker generation is ``seat_generation_stale`` (zero packets)
    until ``rotate_seat`` binds it."""

    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    delivery = _delivery(database, channels, seat_port, manifest_root)
    event = wake_event(manifest_root)
    _seed_worker_binding(
        database, cell_id="cell-reviewer", generation=2, session_id="sess-2"
    )

    stale = await delivery.deliver(PROJECT, event)

    assert stale.reason == "seat_generation_stale"
    assert seat_port.packet_count() == 0
    row = _wake_row(database)
    assert (row["state"], row["claim_token"], row["dispatch_key"]) == (
        "pending",
        None,
        None,
    )

    channels.rotate_seat(
        PROJECT,
        expected_thread_id="cell-reviewer",
        expected_generation=1,
        seat_ref=SeatRef(
            "claude-code", PROJECT, "merger", "cell-reviewer", 2, "sess-2"
        ),
    )
    dispatched = await delivery.deliver(PROJECT, event)
    assert dispatched.reason == "seat_receipt_pending"
    assert seat_port.written[0].subject_ref.session_id == "sess-2"


# -- I4: the shared provenance gate and coordinator-action lifecycle ---------


@pytest.mark.asyncio
async def test_partial_provenance_is_refused_before_any_claim_or_packet(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    _seed_development_cell(database)
    delivery = _delivery(
        database, channels, seat_port, manifest_root, **_coordinator_wiring(database)
    )
    event = wake_event(manifest_root)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO candidate_provenance(project_key, issue_id, "
            "candidate_sha, event_id, implementer_seat_id, "
            "implementer_generation, capture_state, captured_at) "
            "VALUES (?, ?, ?, ?, NULL, NULL, 'partial', ?)",
            (PROJECT, event.issue_id, event.candidate_sha, event.event_id,
             NOW.isoformat()),
        )
    before = {
        table: _dump(database, table)
        for table in ("seat_packets", "channel_events", "wake_deliveries")
    }

    refused = await delivery.deliver(PROJECT, event)

    assert refused.delivered is False
    assert refused.reason == "provenance_partial"
    assert seat_port.deliver_calls == []
    assert {
        table: _dump(database, table)
        for table in ("seat_packets", "channel_events", "wake_deliveries")
    } == before


@pytest.mark.asyncio
async def test_an_unbound_seat_files_exactly_one_coordinator_action(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """I4: through the PRODUCTION hook and reader. A wake refused
    ``seat_unbound`` files one coordinator action; the hook dedups a
    repeat refusal, and with the pending-action reader wired the wake is
    then refused ``coordinator_action_pending`` before anything is
    claimed. No packet is ever written."""

    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    _seed_development_cell(database)
    event = wake_event(manifest_root)
    _seed_complete_provenance(database, event)
    with database.transaction() as connection:
        connection.execute("UPDATE worker_bindings SET state = 'retired'")
    wiring = _coordinator_wiring(database)
    hook_only = _delivery(
        database,
        channels,
        seat_port,
        manifest_root,
        coordinator_action=wiring["coordinator_action"],
        provenance_gate=wiring["provenance_gate"],
    )

    first = await hook_only.deliver(PROJECT, event)
    second = await hook_only.deliver(PROJECT, event)

    assert first.reason == second.reason == "seat_unbound"
    decisions = _coordinator_decisions(database)
    assert len(decisions) == 1
    assert decisions[0]["status"] == "pending"
    assert decisions[0]["paused_scope"] == event.event_id

    gated = _delivery(database, channels, seat_port, manifest_root, **wiring)
    wakes_before = _dump(database, "wake_deliveries")
    held = await gated.deliver(PROJECT, event)

    assert held.reason == "coordinator_action_pending"
    assert _dump(database, "wake_deliveries") == wakes_before
    assert len(_coordinator_decisions(database)) == 1
    assert seat_port.packet_count() == 0


@pytest.mark.asyncio
async def test_a_transient_seat_delivery_failure_files_nothing_and_is_retried(
    database: Database, project_config: ProjectConfig, manifest_root: Path
) -> None:
    """A failed durable packet write (a busy database between the daemon,
    ``packet-fetch`` and ``submit-review`` processes is the common case)
    is an ordinary retryable wait: no coordinator decision is filed --
    a filed decision would hold the wake as ``coordinator_action_pending``
    for a condition that already cleared itself -- and the very next
    delivery pass publishes exactly one packet."""

    import sqlite3

    channels = await _bound_channels(database, project_config)
    seat_port = RealSeatPort(database)
    _seed_development_cell(database)
    event = wake_event(manifest_root)
    _seed_complete_provenance(database, event)
    wiring = _coordinator_wiring(database)
    delivery = _delivery(
        database,
        channels,
        seat_port,
        manifest_root,
        coordinator_action=wiring["coordinator_action"],
    )

    seat_port.fail_deliver = sqlite3.OperationalError("database is locked")
    failed = await delivery.deliver(PROJECT, event)
    assert failed.reason == "seat_delivery_failed"
    assert _coordinator_decisions(database) == []
    assert seat_port.packet_count() == 0

    seat_port.fail_deliver = None
    retried = await delivery.deliver(PROJECT, event)
    assert retried.reason == "seat_receipt_pending"
    assert _coordinator_decisions(database) == []
    assert seat_port.packet_count() == 1


# -- SeatThreadReports --------------------------------------------------------


@pytest.mark.asyncio
async def test_seat_thread_reports_reads_the_latest_review_reason(
    database: Database, project_config: ProjectConfig
) -> None:
    await _bound_channels(database, project_config)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
            "repository, branch, pr_number, reviewed_sha, state, reason, "
            "created_at, updated_at) VALUES ('r-1', ?, 'ENG-9', 'evt-1', "
            "'owner/demo', 'feature/eng-9', 1, ?, 'corrections_required', "
            "'fix the typo', ?, ?)",
            (PROJECT, CANDIDATE, NOW.isoformat(), NOW.isoformat()),
        )

    reports = SeatThreadReports(database)
    result = await reports.latest_report("cell-reviewer")

    assert result == "fix the typo"


def test_seat_thread_reports_none_for_an_unknown_thread(database: Database) -> None:
    reports = SeatThreadReports(database)
    assert _run(reports.latest_report("no-such-cell")) is None


def _run(coro: Any) -> Any:
    import asyncio

    return asyncio.run(coro)
