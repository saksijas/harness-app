"""Verify ``restart-stalled-lead``'s ordered preconditions and its
exact-session-only respawn/verify path (INFRA-261 operator-corrected
contract).

Every refusal must journal exactly one ``lead_restart.refused`` event
and call the cmux port zero times -- :class:`FakePort` raises on any
method other than ``respawn_surface``, so a stray call fails the test
loudly rather than silently."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import hermes_orchestrator.lead_restart as lead_restart_module
from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxBinding, CmuxSurfaceBindings
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.hook_adoption import HookAdoptionState
from hermes_orchestrator.lead_children import (
    ChildFirstRefused,
    LeadChildTracker,
    RestartClaimHeld,
)
from hermes_orchestrator.lead_restart import (
    RestartRefused,
    RestartReport,
    RestartStalledLead,
    SurfaceResumeUnreadable,
    _command_from_resume_payload,
    _root_pid,
    _validate_resume_command,
    build_cli_resume_reader,
    default_root_probe,
    production_evidence_source,
)
from hermes_orchestrator.process_identity import ProcessCandidate
from hermes_orchestrator.stalls import StallDetector, StallEvidence
from hermes_orchestrator.system_winddown import (
    complete_resume,
    request_resume,
    request_wind_down,
)

NOW = datetime(2026, 9, 7, 12, 0, 0, tzinfo=UTC)
CELL = "cell-demo"
SESSION = "99999999-9999-4999-8999-999999999999"
OTHER_SESSION = "88888888-8888-4888-8888-888888888888"
REF = CmuxSurfaceRef(
    workspace_uuid="11111111-1111-4111-8111-111111111111",
    surface_uuid="11111111-1111-4111-8111-222222222222",
)
STORED_COMMAND = f"claude --resume {SESSION}"

#: Dead process, long quiet stretch -- the only shape
#: ``production_evidence_source`` can ever call genuinely stalled, and
#: sufficient corroboration for ``StallDetector`` on its own.
STALLED_EVIDENCE = StallEvidence(no_material_change_seconds=1800, process_alive=False)
NOT_STALLED_EVIDENCE = StallEvidence()


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def bindings(database: Database) -> CmuxSurfaceBindings:
    return CmuxSurfaceBindings(
        database=database, events=EventStore(database), now=lambda: NOW
    )


def bind_lead(
    bindings: CmuxSurfaceBindings,
    *,
    session_id: str = SESSION,
    cell_id: str = CELL,
    ref: CmuxSurfaceRef = REF,
) -> CmuxBinding:
    return bindings.bind_lead(
        project_key="demo",
        cell_id=cell_id,
        session_id=session_id,
        profile_alias="max-a",
        ref=ref,
    )


def seed_active_cell(
    database: Database, *, session_id: str = SESSION, cell_id: str = CELL
) -> None:
    """A ``project_cells`` row a REAL ``LeadChildTracker.child_started``
    needs to admit a row (``_bound_cell``'s predicate) -- distinct from
    :func:`bind_lead`'s ``cmux_surface_bindings`` row, exactly as
    ``tests/test_lead_children.py``'s own ``seed_active_cell`` seeds
    it."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES (?, 'demo', "
            "'active', 'max-a', ?, ?, ?)",
            (cell_id, session_id, NOW.isoformat(), NOW.isoformat()),
        )


class FakePort:
    """Records ``respawn_surface`` calls; any other attribute access
    yields a callable that raises -- proving a bare or additional cmux
    call never happens on this path."""

    def __init__(self) -> None:
        self.respawn_calls: list[tuple[CmuxSurfaceRef, str]] = []

    async def respawn_surface(self, ref: CmuxSurfaceRef, command: str) -> None:
        self.respawn_calls.append((ref, command))

    def __getattr__(self, name: str) -> Any:
        def _forbidden(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError(f"unexpected cmux port call: {name!r}")

        return _forbidden


class FakeChildren:
    """A fake ``LeadChildTracker`` restart-claim seam. ``active=True``
    reproduces the ``children_active`` refusal; ``claim_held=True``
    reproduces a concurrent restart already holding the claim
    (``restart_in_progress``). ``released`` records every
    ``release_restart_claim`` call (session_id, claim_token, outcome)
    so a test can assert the claim is always released, with the right
    outcome, on every exit path.

    ``renew_results`` (INFRA-261 packet 1, Sol correction b0e470e9)
    scripts successive :meth:`renew_restart_claim` calls -- by default
    every renewal succeeds (``True``), matching a live, healthy claim;
    passing e.g. ``[False]`` makes the FIRST renewal (the explicit
    safety renewal ``RestartStalledLead.run`` takes immediately before
    the destructive respawn) report the claim lost. Exhausting the
    list repeats its last value.
    """

    def __init__(
        self,
        *,
        active: bool = False,
        claim_held: bool = False,
        renew_results: list[bool] | None = None,
    ) -> None:
        self.calls: list[tuple[str, str]] = []
        self.released: list[tuple[str, str, str]] = []
        self.renew_calls: list[tuple[str, str]] = []
        self._active = active
        self._claim_held = claim_held
        self._renew_results = renew_results
        self._token_counter = 0

    def acquire_restart_claim(
        self, session_id: str, *, cell_id: str, lease_seconds: float = 60.0
    ) -> str:
        self.calls.append((session_id, cell_id))
        if self._active:
            raise ChildFirstRefused(
                session_id=session_id,
                action="restart-stalled-lead",
                child_ids=("child-a",),
            )
        if self._claim_held:
            raise RestartClaimHeld(session_id)
        self._token_counter += 1
        return f"claim-{self._token_counter}"

    def renew_restart_claim(
        self, session_id: str, claim_token: str, *, lease_seconds: float = 60.0
    ) -> bool:
        self.renew_calls.append((session_id, claim_token))
        if self._renew_results is None:
            return True
        index = min(len(self.renew_calls) - 1, len(self._renew_results) - 1)
        return self._renew_results[index]

    def release_restart_claim(
        self, session_id: str, claim_token: str, *, outcome: str
    ) -> None:
        self.released.append((session_id, claim_token, outcome))


async def fake_sleep(_seconds: float) -> None:
    return None


def event_rows(database: Database) -> list[tuple[str, dict[str, Any]]]:
    rows = database.execute(
        "SELECT event_type, payload_json FROM events "
        "WHERE aggregate_type = 'project_cell' ORDER BY sequence"
    ).fetchall()
    return [(str(row["event_type"]), json.loads(row["payload_json"])) for row in rows]


def insert_registration(
    database: Database,
    *,
    session_id: str,
    connected_at: datetime,
    state: str = "active",
    registration_id: str | None = None,
    cell_id: str = CELL,
    generation: int = 1,
    peer_pid: int | None = None,
    seat_pid: int | None = None,
) -> None:
    """Durably record one ``channel_registrations`` row, exactly as the
    hermes-control sidecar does on registration (migration
    0033_channel_hub.sql; ``peer_pid`` and ``seat_pid`` added by
    migration 0072_channel_registration_peer_pid.sql, INFRA-261 packet
    2, Sol corrections b0e470e9 and 96edd345)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, "
            "profile_alias, generation, state, connected_at, peer_pid, "
            "seat_pid"
            ") VALUES (?, 'demo', ?, ?, 'max-a', ?, ?, ?, ?, ?)",
            (
                registration_id or f"reg-{connected_at.isoformat()}-{state}",
                cell_id,
                session_id,
                generation,
                state,
                connected_at.isoformat(),
                peer_pid,
                seat_pid,
            ),
        )


def make_operation(
    database: Database,
    bindings: CmuxSurfaceBindings,
    port: FakePort,
    *,
    evidence: StallEvidence = STALLED_EVIDENCE,
    children: FakeChildren | None = None,
    resume_reader: Callable[[CmuxSurfaceRef], str | None] | None = None,
    root_probe: Callable[[str], object | None] | None = None,
    now: Callable[[], datetime] | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    hook_adoption_probe: Callable[[str, str], Any] | None = None,
    require_stalled: bool = True,
    managed_launch_recorder: (
        Callable[[str, str, int, int | None, Any], None] | None
    ) = None,
    managed_launch_evidence: (
        Callable[[str, str, int], tuple[str | None, dict[str, str]] | None] | None
    ) = None,
    seat_credential_prefix: Callable[[str], tuple[str, ...] | None] | None = None,
) -> RestartStalledLead:
    return RestartStalledLead(
        database,
        bindings,
        port,
        evidence_source=lambda _binding: evidence,
        children=children if children is not None else FakeChildren(),
        resume_reader=resume_reader or (lambda _ref: STORED_COMMAND),
        root_probe=root_probe or (lambda _session_id: None),
        now=now or (lambda: NOW),
        sleep=sleep or fake_sleep,
        hook_adoption_probe=hook_adoption_probe,
        require_stalled=require_stalled,
        managed_launch_recorder=managed_launch_recorder,
        managed_launch_evidence=managed_launch_evidence,
        seat_credential_prefix=seat_credential_prefix,
    )


def fake_hook_adoption_probe(
    *, adopted: bool, reason: str = "HOOKS_ADOPTED", diagnostics: tuple[str, ...] = ()
) -> Callable[[str, str], HookAdoptionState]:
    """A ``HookAdoptionProbe`` test double -- ``hook_install``'s own
    ``effective_hook_registration``/``verify_managed_registration``
    contract has not landed in this worktree yet (see
    ``tests/test_hook_adoption.py``), so this returns an already-built
    :class:`HookAdoptionState` directly rather than resolving one
    through the real settings.json/database machinery, which
    ``test_hook_adoption.py`` already covers in full."""

    def _probe(project_key: str, session_id: str) -> HookAdoptionState:
        assert project_key == "demo"
        assert session_id == SESSION
        return HookAdoptionState(
            settings_registration=None,
            settings_diagnostics=diagnostics,
            channel=None,
            seat_launched_at=None,
            settings_mtime=None,
            adopted=adopted,
            reason=reason,
        )

    return _probe


# --- ordered refusals: zero port calls, exactly one refused event -----


@pytest.mark.asyncio
async def test_refuses_before_terminating_when_the_stored_resume_command_is_missing(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    bind_lead(bindings)
    port = FakePort()
    operation = make_operation(database, bindings, port, resume_reader=lambda _r: None)

    with pytest.raises(RestartRefused) as excinfo:
        await operation.run(CELL)

    assert excinfo.value.reason == "resume_command_missing"
    assert port.respawn_calls == []
    rows = event_rows(database)
    assert [event_type for event_type, _ in rows] == [
        "lead_restart.claim_acquired",
        "lead_restart.refused",
        "lead_restart.claim_released",
    ]
    assert rows[1][1]["reason"] == "resume_command_missing"
    assert rows[1][1]["session_id"] == SESSION
    assert rows[2][1]["outcome"] == "refused:resume_command_missing"


@pytest.mark.asyncio
async def test_refuses_before_terminating_when_the_stored_resume_command_is_empty(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    bind_lead(bindings)
    port = FakePort()
    operation = make_operation(database, bindings, port, resume_reader=lambda _r: "")

    with pytest.raises(RestartRefused) as excinfo:
        await operation.run(CELL)

    assert excinfo.value.reason == "resume_command_missing"
    assert port.respawn_calls == []


@pytest.mark.parametrize(
    "bad_command",
    [
        f"claude --resume {SESSION}\nextra line",
        f"not-claude --resume {SESSION}",
        f"claude --resume {OTHER_SESSION}",
        "claude --session-id " + SESSION,
    ],
    ids=["two_line", "non_claude", "other_session", "wrong_flag"],
)
@pytest.mark.asyncio
async def test_refuses_before_terminating_when_the_stored_resume_command_is_invalid(
    database: Database, bindings: CmuxSurfaceBindings, bad_command: str
) -> None:
    bind_lead(bindings)
    port = FakePort()
    operation = make_operation(
        database, bindings, port, resume_reader=lambda _r: bad_command
    )

    with pytest.raises(RestartRefused) as excinfo:
        await operation.run(CELL)

    assert excinfo.value.reason == "resume_command_invalid"
    assert port.respawn_calls == []
    assert [event_type for event_type, _ in event_rows(database)] == [
        "lead_restart.claim_acquired",
        "lead_restart.refused",
        "lead_restart.claim_released",
    ]


@pytest.mark.asyncio
async def test_refuses_before_terminating_when_the_stored_resume_command_is_unreadable(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    bind_lead(bindings)
    port = FakePort()

    def _raise(_ref: CmuxSurfaceRef) -> str | None:
        raise RuntimeError("cmux is unreachable")

    operation = make_operation(database, bindings, port, resume_reader=_raise)

    with pytest.raises(RestartRefused) as excinfo:
        await operation.run(CELL)

    assert excinfo.value.reason == "resume_command_unreadable"
    assert port.respawn_calls == []
    assert [event_type for event_type, _ in event_rows(database)] == [
        "lead_restart.claim_acquired",
        "lead_restart.refused",
        "lead_restart.claim_released",
    ]


@pytest.mark.asyncio
async def test_refuses_when_not_stalled(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    bind_lead(bindings)
    port = FakePort()
    operation = make_operation(database, bindings, port, evidence=NOT_STALLED_EVIDENCE)

    with pytest.raises(RestartRefused) as excinfo:
        await operation.run(CELL)

    assert excinfo.value.reason == "not_stalled"
    assert port.respawn_calls == []
    assert [event_type for event_type, _ in event_rows(database)] == [
        "lead_restart.claim_acquired",
        "lead_restart.refused",
        "lead_restart.claim_released",
    ]


@pytest.mark.asyncio
async def test_refuses_when_no_active_lead(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    port = FakePort()
    operation = make_operation(database, bindings, port)

    with pytest.raises(RestartRefused) as excinfo:
        await operation.run(CELL)

    assert excinfo.value.reason == "no_active_lead"
    assert port.respawn_calls == []
    rows = event_rows(database)
    assert [event_type for event_type, _ in rows] == ["lead_restart.refused"]
    assert rows[0][1]["session_id"] is None


@pytest.mark.asyncio
async def test_refuses_when_children_are_active(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    bind_lead(bindings)
    port = FakePort()
    operation = make_operation(
        database, bindings, port, children=FakeChildren(active=True)
    )

    with pytest.raises(RestartRefused) as excinfo:
        await operation.run(CELL)

    assert excinfo.value.reason == "children_active"
    assert port.respawn_calls == []
    assert [event_type for event_type, _ in event_rows(database)] == [
        "lead_restart.refused"
    ]


@pytest.mark.asyncio
async def test_refuses_respawn_while_system_wound_down(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-330: the respawn refuses, zero-write on the launch side,
    while the durable system operating state is not "on", and proceeds
    once the operator explicitly resumes."""

    bind_lead(bindings)
    port = FakePort()
    events = EventStore(database)
    request_wind_down(database, events=events, actor="operator", reason="test off")

    operation = make_operation(database, bindings, port)
    with pytest.raises(RestartRefused) as excinfo:
        await operation.run(CELL, wait_seconds=0)

    assert excinfo.value.reason == "system_held"
    assert "winding_down" in excinfo.value.detail
    assert port.respawn_calls == []
    rows = event_rows(database)
    assert [event_type for event_type, _ in rows] == [
        "lead_restart.claim_acquired",
        "lead_restart.claim_renewed",
        "lead_restart.refused",
        "lead_restart.claim_released",
    ]
    assert rows[2][1]["reason"] == "system_held"
    assert rows[3][1]["outcome"] == "refused:system_held"

    request_resume(database, events=events, actor="operator", reason="test on")
    complete_resume(database, events=events)

    resumed_operation = make_operation(database, bindings, port)
    report = await resumed_operation.run(CELL, wait_seconds=0)
    assert isinstance(report, RestartReport)
    assert port.respawn_calls == [(REF, STORED_COMMAND)]


@pytest.mark.asyncio
async def test_refuses_restart_in_progress_without_any_io(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """A second concurrent ``run`` for the SAME session refuses
    ``restart_in_progress`` before any I/O -- no resume read, no
    respawn -- exactly like every other precondition refusal."""

    bind_lead(bindings)
    port = FakePort()

    def _forbidden_resume_reader(_ref: CmuxSurfaceRef) -> str | None:
        raise AssertionError("resume_reader must not be called")

    operation = make_operation(
        database,
        bindings,
        port,
        children=FakeChildren(claim_held=True),
        resume_reader=_forbidden_resume_reader,
    )

    with pytest.raises(RestartRefused) as excinfo:
        await operation.run(CELL)

    assert excinfo.value.reason == "restart_in_progress"
    assert port.respawn_calls == []
    assert [event_type for event_type, _ in event_rows(database)] == [
        "lead_restart.refused"
    ]


# --- the atomic claim closes the child-first race (INFRA-261 packet 1,
# Sol correction 520a8ff2): a REAL LeadChildTracker (never a fake) is
# used for both orderings below, since the whole point is that the
# claim and the active-children read share one predicate and one
# transaction with the child-start side. ---------------------------


def real_tracker(database: Database) -> LeadChildTracker:
    control = ControlOperations(database, events=EventStore(database), now=lambda: NOW)
    return LeadChildTracker(database, control=control, now=lambda: NOW)


@pytest.mark.asyncio
async def test_a_child_start_racing_the_respawn_window_loses_to_the_claim(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Reproduces Sol's evidence (lead_restart.py:418-429): the ONLY
    active-child check used to run well before the destructive
    respawn, leaving a window for a managed child to start and commit
    in between. The injection point is the resume_reader seam --
    called after the claim is atomically acquired, before
    ``respawn_surface`` -- exactly where a concurrent SubagentStart
    would land. Exactly one side must win: the child start refuses
    (returns False, no ``lead_children`` row) and the restart proceeds
    to a normal respawn."""

    seed_active_cell(database)
    bind_lead(bindings)
    tracker = real_tracker(database)
    port = FakePort()
    child_start_result: list[bool] = []

    def _resume_reader_racing_a_child_start(_ref: CmuxSurfaceRef) -> str:
        # The claim is already 'held' by the time this seam runs (it
        # is only ever called after ``acquire_restart_claim`` returns)
        # -- a child trying to start here must lose to it.
        child_start_result.append(tracker.child_started(SESSION, "child-race"))
        return STORED_COMMAND

    operation = make_operation(
        database,
        bindings,
        port,
        children=tracker,
        resume_reader=_resume_reader_racing_a_child_start,
        root_probe=lambda _s: None,
    )

    await operation.run(CELL, wait_seconds=0)

    assert child_start_result == [False]
    assert (
        database.execute(
            "SELECT 1 FROM lead_children WHERE session_id = ? AND child_id = ?",
            (SESSION, "child-race"),
        ).fetchone()
        is None
    )
    assert port.respawn_calls == [(REF, STORED_COMMAND)]
    rows = event_rows(database)
    assert "lead_restart.respawned" in [event_type for event_type, _ in rows]
    claim_acquired = [
        payload for event_type, payload in rows
        if event_type == "lead_restart.claim_acquired"
    ]
    assert len(claim_acquired) == 1
    all_events = EventStore(database).list_after(0)
    refused = [
        record.payload
        for record in all_events
        if record.event_type == "lead_child.start_refused"
    ]
    assert refused == [
        {
            "session_id": SESSION,
            "child_id": "child-race",
            "reason": "restart_claim_held",
            "claim_token": claim_acquired[0]["claim_token"],
        }
    ]


@pytest.mark.asyncio
async def test_a_child_started_before_the_claim_refuses_children_active(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Mirror ordering: a managed child that started (and committed)
    BEFORE this attempt's claim acquisition must make the claim's own
    active-children read see it -- the restart refuses
    ``children_active`` and ``respawn_surface`` is never called."""

    seed_active_cell(database)
    bind_lead(bindings)
    tracker = real_tracker(database)
    assert tracker.child_started(SESSION, "child-already-running") is True

    port = FakePort()
    operation = make_operation(database, bindings, port, children=tracker)

    with pytest.raises(RestartRefused) as excinfo:
        await operation.run(CELL)

    assert excinfo.value.reason == "children_active"
    assert port.respawn_calls == []
    assert (
        database.execute(
            "SELECT 1 FROM lead_restart_claims WHERE session_id = ?",
            (SESSION,),
        ).fetchone()
        is None
    )


# --- the claim is a renewable owner lease held for the WHOLE lifetime
# of a running restart (INFRA-261 packet 1, Sol correction b0e470e9) --


@pytest.mark.asyncio
async def test_the_claim_stays_live_across_a_long_running_restart_via_heartbeat_renewal(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Reproduces Sol's evidence: the OLD fixed 900s expiry was not
    tied to the live owner, and a restart's own claim is held across
    evidence collection, the resume read, the respawn, and the entire
    reconnect wait -- all of which can genuinely run long. With a fake
    clock that ADVANCES purely through the heartbeat's own renewal
    ticks, and the operation held open for a SIMULATED 30 minutes (far
    beyond the old fixed bound) by blocking ``respawn_surface`` on an
    ``asyncio.Event``, the claim must stay LIVE throughout: a real
    ``child_started`` call keeps refusing, and a competing
    ``acquire_restart_claim`` keeps raising ``RestartClaimHeld``."""

    seed_active_cell(database)
    bind_lead(bindings)
    clock = {"value": NOW}
    control = ControlOperations(
        database, events=EventStore(database), now=lambda: clock["value"]
    )
    tracker = LeadChildTracker(database, control=control, now=lambda: clock["value"])
    event = asyncio.Event()

    class BlockingPort(FakePort):
        async def respawn_surface(
            self, ref: CmuxSurfaceRef, command: str
        ) -> None:
            await event.wait()
            await super().respawn_surface(ref, command)

    async def _advancing_sleep(seconds: float) -> None:
        clock["value"] = clock["value"] + timedelta(seconds=seconds)
        await asyncio.sleep(0)

    port = BlockingPort()
    operation = RestartStalledLead(
        database,
        bindings,
        port,
        evidence_source=lambda _binding: STALLED_EVIDENCE,
        children=tracker,
        resume_reader=lambda _ref: STORED_COMMAND,
        root_probe=lambda _s: None,
        now=lambda: clock["value"],
        sleep=_advancing_sleep,
        lease_seconds=60.0,
        renewal_interval_seconds=15.0,
    )

    task = asyncio.create_task(operation.run(CELL, wait_seconds=0))

    target = NOW + timedelta(minutes=30)
    for _ in range(20000):
        if clock["value"] >= target:
            break
        await asyncio.sleep(0)
    else:
        raise AssertionError(
            "the heartbeat never advanced the clock far enough"
        )

    # The lease has been renewed many times over by now (30 simulated
    # minutes at a 15s cadence); it must still be LIVE.
    assert tracker.child_started(SESSION, "child-race") is False
    other_tracker = LeadChildTracker(
        database, control=control, now=lambda: clock["value"]
    )
    with pytest.raises(RestartClaimHeld):
        other_tracker.acquire_restart_claim(SESSION, cell_id=CELL)

    event.set()
    report = await task

    assert report.verified is False  # wait_seconds=0: no polling iterations
    assert port.respawn_calls == [(REF, STORED_COMMAND)]


@pytest.mark.asyncio
async def test_claim_lost_before_respawn_refuses_and_never_calls_respawn_surface(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Sol correction b0e470e9: if the claim is lost -- here, released
    out from under this attempt by a SECOND tracker, exactly as a
    competing recovery or an operator intervention would -- after it
    was acquired but before the destructive respawn is issued, the
    operation must refuse ``claim_lost`` rather than proceed. The theft
    is injected through the ``resume_reader`` seam (a synchronous call
    that always runs, deterministically, after the claim is held and
    before the explicit pre-respawn renewal check) -- the identical
    injection point ``test_a_child_start_racing_the_respawn_window_
    loses_to_the_claim`` above uses for the child-start race."""

    seed_active_cell(database)
    bind_lead(bindings)
    tracker = real_tracker(database)
    port = FakePort()

    def _resume_reader_that_loses_the_claim(_ref: CmuxSurfaceRef) -> str:
        row = database.execute(
            "SELECT claim_token FROM lead_restart_claims WHERE session_id = ?",
            (SESSION,),
        ).fetchone()
        assert row is not None
        thief = real_tracker(database)
        thief.release_restart_claim(
            SESSION, str(row["claim_token"]), outcome="stolen-for-test"
        )
        return STORED_COMMAND

    operation = make_operation(
        database,
        bindings,
        port,
        children=tracker,
        resume_reader=_resume_reader_that_loses_the_claim,
    )

    with pytest.raises(RestartRefused) as excinfo:
        await operation.run(CELL, wait_seconds=0)

    assert excinfo.value.reason == "claim_lost"
    assert port.respawn_calls == []
    rows = event_rows(database)
    assert [event_type for event_type, _ in rows] == [
        "lead_restart.claim_acquired",
        "lead_restart.refused",
        "lead_restart.claim_released",
    ]
    assert rows[1][1]["reason"] == "claim_lost"
    assert rows[2][1]["outcome"] == "refused:claim_lost"


@pytest.mark.asyncio
async def test_an_expired_claim_refuses_claim_lost_and_never_respawns(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Correction 96edd345 (packet 1): if THIS attempt's own owner is
    paused (a scheduling stall) past its own lease's expiry BEFORE the
    explicit pre-respawn safety renewal ever runs, the claim is no
    longer provably exclusive -- a managed child that starts during
    that gap must be admitted (``child_started`` correctly treats the
    row as dead once ``expires_at`` has passed), and the attempt must
    refuse ``claim_lost`` rather than proceed to a destructive respawn
    of a lead that is now running an active child. The pause is
    injected through the ``resume_reader`` seam (the identical
    deterministic injection point the theft/race tests above use),
    advancing a shared clock past the lease's own ``expires_at``
    before the explicit renewal checkpoint is ever reached. The SAME
    ``renew_restart_claim`` call the background heartbeat would make
    at that exact paused moment is also exercised directly here and
    must likewise return ``False`` without pushing ``expires_at``
    forward -- proving the CAS, not merely the caller, refuses to
    revive an expired token."""

    seed_active_cell(database)
    bind_lead(bindings)
    clock = {"value": NOW}
    control = ControlOperations(
        database, events=EventStore(database), now=lambda: clock["value"]
    )
    tracker = LeadChildTracker(database, control=control, now=lambda: clock["value"])
    port = FakePort()
    child_start_result: list[bool] = []
    heartbeat_style_renewal: list[bool] = []

    def _resume_reader_that_pauses_past_expiry(_ref: CmuxSurfaceRef) -> str:
        row = database.execute(
            "SELECT claim_token, expires_at FROM lead_restart_claims "
            "WHERE session_id = ?",
            (SESSION,),
        ).fetchone()
        assert row is not None
        original_expires_at = str(row["expires_at"])
        claim_token = str(row["claim_token"])
        # The owning process is paused -- neither the background
        # heartbeat nor anything else runs -- for longer than its own
        # 60s lease.
        clock["value"] = clock["value"] + timedelta(seconds=61)
        child_start_result.append(tracker.child_started(SESSION, "child-in-gap"))
        # What the background heartbeat's OWN renewal (the identical
        # ``renew_restart_claim`` call) would find if it got a chance
        # to run right now: the lease has already lapsed, so it must
        # report loss and must not push ``expires_at`` forward.
        heartbeat_style_renewal.append(
            tracker.renew_restart_claim(SESSION, claim_token, lease_seconds=60.0)
        )
        after_row = database.execute(
            "SELECT expires_at, state FROM lead_restart_claims "
            "WHERE session_id = ?",
            (SESSION,),
        ).fetchone()
        assert after_row is not None
        assert str(after_row["expires_at"]) == original_expires_at
        assert str(after_row["state"]) == "held"
        return STORED_COMMAND

    operation = RestartStalledLead(
        database,
        bindings,
        port,
        evidence_source=lambda _binding: STALLED_EVIDENCE,
        children=tracker,
        resume_reader=_resume_reader_that_pauses_past_expiry,
        root_probe=lambda _s: None,
        now=lambda: clock["value"],
        sleep=fake_sleep,
        lease_seconds=60.0,
        renewal_interval_seconds=15.0,
    )

    with pytest.raises(RestartRefused) as excinfo:
        await operation.run(CELL, wait_seconds=0)

    assert excinfo.value.reason == "claim_lost"
    assert child_start_result == [True]
    assert heartbeat_style_renewal == [False]
    assert port.respawn_calls == []
    assert (
        database.execute(
            "SELECT 1 FROM lead_children WHERE session_id = ? AND child_id = ?",
            (SESSION, "child-in-gap"),
        ).fetchone()
        is not None
    )
    rows = event_rows(database)
    assert [event_type for event_type, _ in rows] == [
        "lead_restart.claim_acquired",
        "lead_restart.refused",
        "lead_restart.claim_released",
    ]
    assert rows[1][1]["reason"] == "claim_lost"
    assert rows[2][1]["outcome"] == "refused:claim_lost"


# --- respawn + verification --------------------------------------------


def root(pid: int) -> ProcessCandidate:
    """A minimal fake live claude root -- only ``pid`` is ever read by
    verification (via :func:`_root_pid`); ``ppid``/``argv`` are
    unused filler."""

    return ProcessCandidate(pid=pid, ppid=0, argv=())


@pytest.mark.asyncio
async def test_happy_path_respawns_the_stored_command_and_verifies(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    bind_lead(bindings)
    port = FakePort()
    probe_calls = {"count": 0}

    def _root_probe(_session_id: str) -> object | None:
        # Call #1 (incumbent, pre-respawn): the PROVEN incumbent root
        # (pid 4242) -- Sol correction fe950d6b: an unprovable incumbent
        # keeps the whole run unverified, so positive verification
        # requires this identity. Every call after (the poll, and the
        # final diagnostic process_seen read) sees the genuine
        # replacement's different root.
        probe_calls["count"] += 1
        if probe_calls["count"] == 1:
            return root(4242)
        return root(9001)

    async def _sleep_and_register(_seconds: float) -> None:
        insert_registration(
            database,
            session_id=SESSION,
            connected_at=NOW + timedelta(seconds=1),
            peer_pid=4001,
            seat_pid=9001,
        )

    operation = make_operation(
        database,
        bindings,
        port,
        sleep=_sleep_and_register,
        root_probe=_root_probe,
    )

    report = await operation.run(CELL, wait_seconds=5)

    assert isinstance(report, RestartReport)
    assert report.verified is True
    assert report.session_id == SESSION
    assert report.cell_id == CELL
    assert report.diagnosis_reason == "agent_uncertainty"
    assert report.command_sha256 == hashlib.sha256(
        STORED_COMMAND.encode("utf-8")
    ).hexdigest()
    assert report.verified_registration_id == "reg-2026-09-07T12:00:01+00:00-active"
    assert report.verified_peer_pid == 4001
    assert report.verified_seat_pid == 9001
    assert port.respawn_calls == [(REF, STORED_COMMAND)]
    rows = event_rows(database)
    assert [event_type for event_type, _ in rows] == [
        "lead_restart.claim_acquired",
        # INFRA-261 packet 1 (Sol correction b0e470e9): the explicit
        # safety renewal taken immediately before the respawn call.
        "lead_restart.claim_renewed",
        "lead_restart.respawned",
        "lead_restart.verified",
        "lead_restart.claim_released",
    ]
    verified_payload = rows[3][1]
    assert verified_payload["registration_id"] == report.verified_registration_id
    assert verified_payload["peer_pid"] == report.verified_peer_pid
    assert verified_payload["seat_pid"] == report.verified_seat_pid
    assert verified_payload["replacement_pid"] == 9001
    assert verified_payload["incumbent_pid"] == 4242
    assert rows[4][1]["outcome"] == "verified"


# --- INFRA-291 (slice D): the hook-adoption read-back after a verified
# reconnection -- ``hooks_adopted`` stays ``None`` (no claim either
# way) unless a probe is configured, so every test above this section
# (none of which configures one) is unaffected. -------------------------


@pytest.mark.asyncio
async def test_verified_reconnection_with_hooks_adopted_stays_plain_verified(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    bind_lead(bindings)
    port = FakePort()
    probe_calls = {"count": 0}

    def _root_probe(_session_id: str) -> object | None:
        probe_calls["count"] += 1
        if probe_calls["count"] == 1:
            return root(4242)
        return root(9001)

    async def _sleep_and_register(_seconds: float) -> None:
        insert_registration(
            database,
            session_id=SESSION,
            connected_at=NOW + timedelta(seconds=1),
            peer_pid=4001,
            seat_pid=9001,
        )

    operation = make_operation(
        database,
        bindings,
        port,
        sleep=_sleep_and_register,
        root_probe=_root_probe,
        hook_adoption_probe=fake_hook_adoption_probe(adopted=True),
    )

    report = await operation.run(CELL, wait_seconds=5)

    assert report.verified is True
    assert report.hooks_adopted is True
    assert report.hook_adoption_reason == "HOOKS_ADOPTED"
    assert report.hook_adoption_diagnostics == ()
    assert port.respawn_calls == [(REF, STORED_COMMAND)]
    rows = event_rows(database)
    assert [event_type for event_type, _ in rows] == [
        "lead_restart.claim_acquired",
        "lead_restart.claim_renewed",
        "lead_restart.respawned",
        "lead_restart.verified",
        "lead_restart.claim_released",
    ]
    assert rows[4][1]["outcome"] == "verified"


@pytest.mark.asyncio
async def test_verified_reconnection_hooks_not_adopted_is_typed_no_second_respawn(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """A causally-proven reconnection (``verified`` stays ``True`` --
    that proof is orthogonal to hook adoption) whose read-back reports
    the Seat predates the merged settings journals the distinct
    ``lead_restart.verified_hooks_not_adopted`` event instead of
    ``lead_restart.verified``, and never calls ``respawn_surface`` a
    second time to try to fix it."""

    bind_lead(bindings)
    port = FakePort()
    probe_calls = {"count": 0}

    def _root_probe(_session_id: str) -> object | None:
        probe_calls["count"] += 1
        if probe_calls["count"] == 1:
            return root(4242)
        return root(9001)

    async def _sleep_and_register(_seconds: float) -> None:
        insert_registration(
            database,
            session_id=SESSION,
            connected_at=NOW + timedelta(seconds=1),
            peer_pid=4001,
            seat_pid=9001,
        )

    operation = make_operation(
        database,
        bindings,
        port,
        sleep=_sleep_and_register,
        root_probe=_root_probe,
        hook_adoption_probe=fake_hook_adoption_probe(
            adopted=False,
            reason="SEAT_PREDATES_SETTINGS",
            diagnostics=(),
        ),
    )

    report = await operation.run(CELL, wait_seconds=5)

    assert report.verified is True
    assert report.hooks_adopted is False
    assert report.hook_adoption_reason == "SEAT_PREDATES_SETTINGS"
    # exactly one respawn -- the typed non-adoption outcome is never a
    # trigger for a second, automatic respawn attempt.
    assert port.respawn_calls == [(REF, STORED_COMMAND)]
    rows = event_rows(database)
    assert [event_type for event_type, _ in rows] == [
        "lead_restart.claim_acquired",
        "lead_restart.claim_renewed",
        "lead_restart.respawned",
        "lead_restart.verified_hooks_not_adopted",
        "lead_restart.claim_released",
    ]
    assert rows[4][1]["outcome"] == "verified_hooks_not_adopted"
    not_adopted_payload = rows[3][1]
    assert not_adopted_payload["hook_adoption_reason"] == "SEAT_PREDATES_SETTINGS"
    assert not_adopted_payload["hook_adoption_diagnostics"] == []


@pytest.mark.asyncio
async def test_verified_reconnection_without_a_probe_leaves_hooks_adopted_unset(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """The pre-slice-D default (no ``hook_adoption_probe`` configured):
    ``hooks_adopted`` stays ``None`` (no claim either way) and the
    plain ``lead_restart.verified`` outcome is unchanged."""

    bind_lead(bindings)
    port = FakePort()
    probe_calls = {"count": 0}

    def _root_probe(_session_id: str) -> object | None:
        probe_calls["count"] += 1
        if probe_calls["count"] == 1:
            return root(4242)
        return root(9001)

    async def _sleep_and_register(_seconds: float) -> None:
        insert_registration(
            database,
            session_id=SESSION,
            connected_at=NOW + timedelta(seconds=1),
            peer_pid=4001,
            seat_pid=9001,
        )

    operation = make_operation(
        database,
        bindings,
        port,
        sleep=_sleep_and_register,
        root_probe=_root_probe,
    )

    report = await operation.run(CELL, wait_seconds=5)

    assert report.verified is True
    assert report.hooks_adopted is None
    assert report.hook_adoption_reason is None
    assert report.hook_adoption_diagnostics == ()
    assert [event_type for event_type, _ in event_rows(database)] == [
        "lead_restart.claim_acquired",
        "lead_restart.claim_renewed",
        "lead_restart.respawned",
        "lead_restart.verified",
        "lead_restart.claim_released",
    ]


@pytest.mark.asyncio
async def test_registration_connected_before_respawn_does_not_verify(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    bind_lead(bindings)
    insert_registration(
        database, session_id=SESSION, connected_at=NOW - timedelta(seconds=10)
    )
    port = FakePort()
    sleep_calls = []

    async def _counted_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    operation = make_operation(
        database,
        bindings,
        port,
        sleep=_counted_sleep,
        root_probe=lambda _s: None,
    )

    report = await operation.run(CELL, wait_seconds=2)

    assert report.verified is False
    assert report.verified_at is None
    assert report.verified_registration_id is None
    assert len(sleep_calls) == 2
    assert port.respawn_calls == [(REF, STORED_COMMAND)]
    assert [event_type for event_type, _ in event_rows(database)] == [
        "lead_restart.claim_acquired",
        "lead_restart.claim_renewed",
        "lead_restart.respawned",
        "lead_restart.unverified",
        "lead_restart.claim_released",
    ]


@pytest.mark.asyncio
async def test_live_root_without_a_new_registration_does_not_verify(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    bind_lead(bindings)
    port = FakePort()

    operation = make_operation(
        database,
        bindings,
        port,
        sleep=fake_sleep,
        root_probe=lambda _s: root(9001),
    )

    report = await operation.run(CELL, wait_seconds=2)

    assert report.verified is False
    assert report.process_seen is True
    assert port.respawn_calls == [(REF, STORED_COMMAND)]
    rows = event_rows(database)
    assert [event_type for event_type, _ in rows] == [
        "lead_restart.claim_acquired",
        "lead_restart.claim_renewed",
        "lead_restart.respawned",
        "lead_restart.unverified",
        "lead_restart.claim_released",
    ]
    assert rows[3][1]["process_seen"] is True
    assert rows[4][1]["outcome"] == "unverified"


# --- verification must positively correlate to the LIVE root this
# operation itself observes before and after the respawn, never to
# history (INFRA-261 packet 2, Sol correction 96edd345, superseding a
# pid-novelty-against-history rule migration 0072's own NULL-filled
# historical rows made trivially satisfiable) ---------------------------

FOREIGN_CELL = "cell-foreign"


@pytest.mark.asyncio
async def test_a_registration_for_a_foreign_cell_or_generation_never_verifies(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Sol's evidence: the old predicate filtered only by session_id,
    active state, and the watermark -- an active row for the SAME
    session under another cell, or another generation, inserted after
    the watermark, made ``verified=True``. Verification must be pinned
    to the restarted binding's own exact (cell_id, session_id,
    generation) -- proven here even though both foreign rows carry a
    ``seat_pid`` that matches the live replacement root exactly, so the
    failure is provably the cell/generation scoping, not the seat-pid
    correlation."""

    bind_lead(bindings)
    port = FakePort()
    inserted = False

    async def _sleep_and_register_foreign(_seconds: float) -> None:
        nonlocal inserted
        if inserted:
            return
        inserted = True
        insert_registration(
            database,
            session_id=SESSION,
            connected_at=NOW + timedelta(seconds=1),
            cell_id=FOREIGN_CELL,
            generation=1,
            registration_id="reg-foreign-cell",
            peer_pid=5001,
            seat_pid=9001,
        )
        insert_registration(
            database,
            session_id=SESSION,
            connected_at=NOW + timedelta(seconds=1),
            cell_id=CELL,
            generation=99,
            registration_id="reg-foreign-generation",
            peer_pid=5002,
            seat_pid=9001,
        )

    operation = make_operation(
        database,
        bindings,
        port,
        sleep=_sleep_and_register_foreign,
        root_probe=lambda _s: root(9001),
    )

    report = await operation.run(CELL, wait_seconds=2)

    assert report.verified is False
    assert report.verified_at is None
    assert report.verified_registration_id is None
    assert report.verified_peer_pid is None
    assert report.verified_seat_pid is None


@pytest.mark.asyncio
async def test_a_pre_upgrade_incumbent_with_null_identity_never_verifies(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-261 packet 2 correction 96edd345: migration 0072 leaves
    BOTH ``peer_pid`` and ``seat_pid`` NULL on every pre-existing row.
    The OLD pid-novelty-against-history rule treated that empty set as
    "nothing to exclude", so a delayed incumbent whose historical
    registration predates the upgrade could reconnect with a newly
    non-null pid that is trivially "absent from history" and be
    falsely verified right after the schema-70-to-72 upgrade. The fix
    correlates POSITIVELY against the live root this operation itself
    observes: the SAME incumbent process (root pid 4242, observed
    identically before AND after the respawn) never verifies, even
    though its OWN reconnection now carries a freshly non-null
    ``peer_pid``/``seat_pid`` that never appears anywhere in history."""

    bind_lead(bindings)
    insert_registration(
        database,
        session_id=SESSION,
        connected_at=NOW - timedelta(seconds=5),
        registration_id="reg-schema-70-incumbent",
        peer_pid=None,
        seat_pid=None,
    )
    port = FakePort()
    inserted = False

    async def _sleep_and_reconnect(_seconds: float) -> None:
        nonlocal inserted
        if inserted:
            return
        inserted = True
        insert_registration(
            database,
            session_id=SESSION,
            connected_at=NOW + timedelta(seconds=1),
            registration_id="reg-post-upgrade-reconnect",
            peer_pid=555,
            seat_pid=4242,
        )

    operation = make_operation(
        database,
        bindings,
        port,
        sleep=_sleep_and_reconnect,
        # The SAME live root (pid 4242), before AND after the
        # respawn -- the respawn never actually produced a new root.
        root_probe=lambda _s: root(4242),
    )

    report = await operation.run(CELL, wait_seconds=2)

    assert report.verified is False
    assert report.verified_registration_id is None
    assert report.verified_peer_pid is None
    assert report.verified_seat_pid is None


@pytest.mark.asyncio
async def test_a_matching_seat_pid_never_verifies_under_root_ambiguity(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """The ambiguity sentinel (``True``, from ``default_root_probe``)
    never verifies even when a registration's own ``seat_pid`` would
    otherwise match some genuine pid -- an ambiguous root carries no
    pid at all, so nothing can ever be positively correlated to it."""

    bind_lead(bindings)
    port = FakePort()
    inserted = False

    async def _sleep_and_register(_seconds: float) -> None:
        nonlocal inserted
        if inserted:
            return
        inserted = True
        insert_registration(
            database,
            session_id=SESSION,
            connected_at=NOW + timedelta(seconds=1),
            registration_id="reg-ambiguous-root",
            peer_pid=888,
            seat_pid=9001,
        )

    operation = make_operation(
        database,
        bindings,
        port,
        sleep=_sleep_and_register,
        root_probe=lambda _s: True,
    )

    report = await operation.run(CELL, wait_seconds=2)

    assert report.verified is False
    assert report.verified_registration_id is None
    assert report.verified_peer_pid is None
    assert report.verified_seat_pid is None


@pytest.mark.asyncio
async def test_a_registration_with_a_null_peer_pid_never_verifies(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """A row that never carries a peer_pid (the hub could not prove
    one for that connection) must never verify -- fail closed -- and is
    counted in the unverified journal's diagnostic
    ``uncorrelated_registrations``."""

    bind_lead(bindings)
    port = FakePort()
    inserted = False

    async def _sleep_and_register_null_pid(_seconds: float) -> None:
        nonlocal inserted
        if inserted:
            return
        inserted = True
        insert_registration(
            database,
            session_id=SESSION,
            connected_at=NOW + timedelta(seconds=1),
            registration_id="reg-null-pid",
        )

    operation = make_operation(
        database,
        bindings,
        port,
        sleep=_sleep_and_register_null_pid,
        root_probe=lambda _s: None,
    )

    report = await operation.run(CELL, wait_seconds=2)

    assert report.verified is False
    assert report.verified_registration_id is None
    assert report.verified_peer_pid is None
    assert report.verified_seat_pid is None
    unverified_payloads = [
        payload
        for event_type, payload in event_rows(database)
        if event_type == "lead_restart.unverified"
    ]
    assert unverified_payloads == [
        {
            "cell_id": CELL,
            "session_id": SESSION,
            "generation": 1,
            "process_seen": False,
            "uncorrelated_registrations": 1,
            "incumbent_identity_unprovable": True,
        }
    ]


@pytest.mark.asyncio
async def test_a_registration_with_a_null_seat_pid_never_verifies(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """A row with a proven ``peer_pid`` but no derivable ``seat_pid``
    (the hub could not read the peer's parent) must never verify --
    fail closed -- exactly like a NULL ``peer_pid``, even when a live
    root with a matching pid is genuinely observed."""

    bind_lead(bindings)
    port = FakePort()
    inserted = False

    async def _sleep_and_register_null_seat_pid(_seconds: float) -> None:
        nonlocal inserted
        if inserted:
            return
        inserted = True
        insert_registration(
            database,
            session_id=SESSION,
            connected_at=NOW + timedelta(seconds=1),
            registration_id="reg-null-seat-pid",
            peer_pid=888,
            seat_pid=None,
        )

    operation = make_operation(
        database,
        bindings,
        port,
        sleep=_sleep_and_register_null_seat_pid,
        root_probe=lambda _s: root(888),
    )

    report = await operation.run(CELL, wait_seconds=2)

    assert report.verified is False
    assert report.verified_registration_id is None
    assert report.verified_seat_pid is None
    unverified_payloads = [
        payload
        for event_type, payload in event_rows(database)
        if event_type == "lead_restart.unverified"
    ]
    assert unverified_payloads == [
        {
            "cell_id": CELL,
            "session_id": SESSION,
            "generation": 1,
            "process_seen": True,
            "uncorrelated_registrations": 1,
            "incumbent_identity_unprovable": False,
        }
    ]


@pytest.mark.asyncio
async def test_a_causally_correlated_registration_verifies_though_respawn_returns_late(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-261 packet 2 (Sol correction 96edd345, superseding
    b0e470e9's own peer-pid-history mechanism): the watermark used to
    be stamped AFTER ``respawn_surface`` returned, so a legitimate
    exact cell/session/generation replacement that registered WHILE
    the respawn command was still in flight (T+1) -- before the port
    returned (T+2) -- was reported unverified. This test drives a
    clock that genuinely ADVANCES between the registration and the
    respawn's return: the genuine replacement registers at T+1 with
    ``peer_pid`` 777 and ``seat_pid`` 9001, and the live root the
    operation observes only starts reporting pid 9001 once the
    respawn has actually been issued (T+2) -- proving the positive
    launch-correlation rule verifies it on the very first poll
    regardless of the in-flight timing."""

    bind_lead(bindings)
    event = asyncio.Event()
    clock = {"value": NOW}

    class BlockingPort(FakePort):
        async def respawn_surface(
            self, ref: CmuxSurfaceRef, command: str
        ) -> None:
            await event.wait()
            await super().respawn_surface(ref, command)

    async def _cooperative_sleep(_seconds: float) -> None:
        # A GENUINE (if zero-delay) suspension point -- unlike
        # ``fake_sleep``, this actually yields to the event loop, which
        # this test needs since it blocks ``respawn_surface`` on a real
        # ``asyncio.Event`` (letting the background claim-renewal
        # heartbeat interleave safely rather than starving the loop).
        await asyncio.sleep(0)

    def _root_probe(_session_id: str) -> object | None:
        # Before the respawn has genuinely been issued (T+2) the
        # INCUMBENT capture (taken before the respawn, at T+0) observes
        # the proven incumbent root (pid 4242); from T+2 the genuine
        # replacement's different root is live.
        if clock["value"] >= NOW + timedelta(seconds=2):
            return root(9001)
        return root(4242)

    port = BlockingPort()
    operation = make_operation(
        database,
        bindings,
        port,
        now=lambda: clock["value"],
        sleep=_cooperative_sleep,
        root_probe=_root_probe,
    )

    task = asyncio.create_task(operation.run(CELL, wait_seconds=2))
    for _ in range(5):
        await asyncio.sleep(0)

    # T+1: the replacement registers under a NEW peer_pid/seat_pid
    # while the respawn command is still blocked.
    clock["value"] = NOW + timedelta(seconds=1)
    insert_registration(
        database,
        session_id=SESSION,
        connected_at=clock["value"],
        registration_id="reg-replacement",
        peer_pid=777,
        seat_pid=9001,
    )

    # T+2: the respawn command finally returns, and the live root the
    # operation observes changes to pid 9001.
    clock["value"] = NOW + timedelta(seconds=2)
    event.set()

    report = await task

    assert report.verified is True
    assert report.verified_registration_id == "reg-replacement"
    assert report.verified_peer_pid == 777
    assert report.verified_seat_pid == 9001
    assert report.respawned_at == (NOW + timedelta(seconds=2)).isoformat()
    assert port.respawn_calls == [(REF, STORED_COMMAND)]

    verified_events = [
        payload
        for event_type, payload in event_rows(database)
        if event_type == "lead_restart.verified"
    ]
    assert len(verified_events) == 1
    assert verified_events[0]["registration_id"] == "reg-replacement"
    assert verified_events[0]["peer_pid"] == 777
    assert verified_events[0]["seat_pid"] == 9001
    assert verified_events[0]["replacement_pid"] == 9001
    assert verified_events[0]["incumbent_pid"] == 4242


@pytest.mark.asyncio
async def test_fake_port_raises_on_any_method_other_than_respawn_surface() -> None:
    port = FakePort()
    with pytest.raises(AssertionError):
        await port.surface_alive(REF)
    with pytest.raises(AssertionError):
        await port.set_surface_resume(REF, STORED_COMMAND)


# --- ``_root_pid`` (INFRA-261 packet 2, Sol correction 96edd345) -------


def test_root_pid_reads_a_real_candidates_own_pid() -> None:
    assert _root_pid(root(4242)) == 4242


def test_root_pid_treats_no_root_as_no_pid() -> None:
    assert _root_pid(None) is None


def test_root_pid_treats_ambiguity_as_no_pid() -> None:
    assert _root_pid(True) is None


# --- module hygiene: no reconstruction fallback, no bare respawn ------


def test_source_never_references_forbidden_reconstruction_paths() -> None:
    source = Path(inspect.getsourcefile(lead_restart_module)).read_text(  # type: ignore[arg-type]
        encoding="utf-8"
    )
    for forbidden in (
        "classic_resume_command",
        "classic_channel_command",
        "respawn-pane",
    ):
        assert forbidden not in source


# --- command validation --------------------------------------------------


def test_validate_resume_command_accepts_the_exact_stored_shape() -> None:
    assert _validate_resume_command(STORED_COMMAND, SESSION) is True


@pytest.mark.parametrize(
    "command",
    [
        f"claude --resume {SESSION}\nextra",
        f"not-claude --resume {SESSION}",
        f"claude --resume {OTHER_SESSION}",
        "claude --session-id " + SESSION,
        "",
        "x" * 501,
    ],
)
def test_validate_resume_command_rejects_everything_else(command: str) -> None:
    assert _validate_resume_command(command, SESSION) is False


# --- production evidence source ------------------------------------------


def test_production_evidence_source_reports_a_dead_quiet_process_as_corroborated(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    binding = bind_lead(bindings)
    source = production_evidence_source(
        database, root_probe=lambda _s: None, now=lambda: NOW + timedelta(hours=1)
    )

    evidence = source(binding)

    assert evidence.process_alive is False
    assert evidence.output_activity is False
    assert evidence.no_material_change_seconds >= 3600
    diagnosis = StallDetector(inactivity_seconds=900).evaluate(evidence)
    assert diagnosis is not None and diagnosis.reason == "agent_uncertainty"


def test_production_evidence_source_sees_recent_registration_activity(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    binding = bind_lead(bindings)
    insert_registration(
        database, session_id=SESSION, connected_at=NOW - timedelta(seconds=30)
    )
    source = production_evidence_source(
        database, root_probe=lambda _s: None, now=lambda: NOW
    )

    evidence = source(binding)

    assert evidence.output_activity is True
    assert evidence.no_material_change_seconds == 30


def test_production_evidence_source_live_process_never_diagnoses_stalled(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """``resource_activity`` is hardcoded True (no cheap signal wired),
    so a live process can only ever be diagnosed stalled through
    ``process_alive=False`` -- documented conservatism, checked here."""

    binding = bind_lead(bindings)
    source = production_evidence_source(
        database, root_probe=lambda _s: object(), now=lambda: NOW + timedelta(hours=1)
    )

    evidence = source(binding)
    assert evidence.process_alive is True
    diagnosis = StallDetector(inactivity_seconds=900).evaluate(evidence)
    assert diagnosis is None


def test_default_root_probe_treats_ambiguity_as_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hermes_orchestrator.process_identity import ClaudeRootAmbiguous

    def _raise_ambiguous(_session_id: str) -> None:
        raise ClaudeRootAmbiguous(SESSION, ())

    monkeypatch.setattr(lead_restart_module, "live_claude_root", _raise_ambiguous)

    assert default_root_probe(SESSION) is True


# --- CLI resume reader JSON parsing ---------------------------------------


def test_command_from_resume_payload_reads_a_shell_string() -> None:
    assert _command_from_resume_payload({"shell": STORED_COMMAND}) == STORED_COMMAND
    assert _command_from_resume_payload({"command": STORED_COMMAND}) == STORED_COMMAND


def test_command_from_resume_payload_joins_an_argv_list() -> None:
    payload = {"argv": ["claude", "--resume", SESSION]}
    assert _command_from_resume_payload(payload) == STORED_COMMAND


def test_command_from_resume_payload_reads_a_nested_binding() -> None:
    payload = {"resume": {"shell": STORED_COMMAND}}
    assert _command_from_resume_payload(payload) == STORED_COMMAND


def test_command_from_resume_payload_reads_the_live_cmux_shape() -> None:
    payload = {
        "cleared": False,
        "resume_binding": {"command": STORED_COMMAND},
        "surface_ref": "surface:4",
    }
    assert _command_from_resume_payload(payload) == STORED_COMMAND


@pytest.mark.parametrize("payload", [None, {}, {"shell": ""}, {"argv": []}])
def test_command_from_resume_payload_treats_empty_shapes_as_missing(
    payload: object,
) -> None:
    assert _command_from_resume_payload(payload) is None


def test_command_from_resume_payload_rejects_an_unexpected_shape() -> None:
    with pytest.raises(SurfaceResumeUnreadable):
        _command_from_resume_payload([STORED_COMMAND])


def test_build_cli_resume_reader_parses_a_successful_json_response() -> None:
    class _Result:
        returncode = 0
        stdout = json.dumps({"shell": STORED_COMMAND})
        stderr = ""

    reader = build_cli_resume_reader(
        ["cmux"], runner=lambda _argv: _Result()  # type: ignore[arg-type]
    )

    assert reader(REF) == STORED_COMMAND


def test_build_cli_resume_reader_raises_on_a_nonzero_exit() -> None:
    class _Result:
        returncode = 1
        stdout = ""
        stderr = "no such surface"

    reader = build_cli_resume_reader(
        ["cmux"], runner=lambda _argv: _Result()  # type: ignore[arg-type]
    )

    with pytest.raises(SurfaceResumeUnreadable):
        reader(REF)


def test_build_cli_resume_reader_raises_on_invalid_json() -> None:
    class _Result:
        returncode = 0
        stdout = "not json"
        stderr = ""

    reader = build_cli_resume_reader(
        ["cmux"], runner=lambda _argv: _Result()  # type: ignore[arg-type]
    )

    with pytest.raises(SurfaceResumeUnreadable):
        reader(REF)


def test_build_cli_resume_reader_returns_none_for_empty_stdout() -> None:
    class _Result:
        returncode = 0
        stdout = "  "
        stderr = ""

    reader = build_cli_resume_reader(
        ["cmux"], runner=lambda _argv: _Result()  # type: ignore[arg-type]
    )

    assert reader(REF) is None


def test_build_cli_resume_reader_builds_the_exact_get_argv() -> None:
    seen: list[list[str]] = []

    class _Result:
        returncode = 0
        stdout = "null"
        stderr = ""

    def _runner(argv: list[str]) -> _Result:
        seen.append(argv)
        return _Result()

    reader = build_cli_resume_reader(["cmux"], runner=_runner)  # type: ignore[arg-type]
    assert reader(REF) is None
    assert seen == [
        [
            "cmux",
            "surface",
            "resume",
            "get",
            "--json",
            "--workspace",
            REF.workspace_uuid,
            "--surface",
            REF.surface_uuid,
        ]
    ]


@pytest.mark.asyncio
async def test_an_unprovable_incumbent_identity_keeps_the_run_unverified(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Sol correction fe950d6b (Important): when the pre-respawn root
    probe returns ``None`` (incumbent identity unprovable), a later
    active exact-scope registration whose ``seat_pid`` matches the
    now-visible root must NOT verify -- that root may simply be the
    delayed incumbent becoming observable. The run stays unverified
    and says why."""

    bind_lead(bindings)
    port = FakePort()
    observations = {"count": 0}
    inserted = False

    def _probe(_session_id: str) -> object | None:
        observations["count"] += 1
        # First observation is the pre-respawn one: unprovable.
        if observations["count"] == 1:
            return None
        # Afterwards the (delayed) incumbent root becomes visible.
        return root(4242)

    async def _sleep_and_reconnect(_seconds: float) -> None:
        nonlocal inserted
        if inserted:
            return
        inserted = True
        insert_registration(
            database,
            session_id=SESSION,
            connected_at=NOW + timedelta(seconds=1),
            registration_id="reg-delayed-incumbent",
            peer_pid=555,
            seat_pid=4242,
        )

    operation = make_operation(
        database,
        bindings,
        port,
        sleep=_sleep_and_reconnect,
        root_probe=_probe,
    )

    report = await operation.run(CELL, wait_seconds=3)

    assert port.respawn_calls == [(REF, STORED_COMMAND)]
    assert report.verified is False
    assert report.verified_registration_id is None
    assert report.verified_seat_pid is None
    unverified = [
        payload
        for event_type, payload in event_rows(database)
        if event_type == "lead_restart.unverified"
    ]
    assert len(unverified) == 1
    assert unverified[0]["incumbent_identity_unprovable"] is True
    assert unverified[0]["uncorrelated_registrations"] == 1


# --- Reviewer correction (packet 4): require_stalled=False (the
# AdoptHooks configuration) and managed_launch_recorder ------------------


def test_require_stalled_false_refuses_a_genuinely_stalled_seat(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """The AdoptHooks configuration INVERTS the corroborated-stall
    check: a Seat the detector DOES corroborate stalled refuses
    ``seat_is_stalled`` rather than proceeding -- that Seat must go
    through restart-stalled-lead instead."""

    bind_lead(bindings)
    port = FakePort()
    operation = make_operation(
        database, bindings, port, evidence=STALLED_EVIDENCE, require_stalled=False
    )

    with pytest.raises(RestartRefused) as excinfo:
        asyncio.run(operation.run(CELL, wait_seconds=1))

    assert excinfo.value.reason == "seat_is_stalled"
    assert port.respawn_calls == []


@pytest.mark.asyncio
async def test_require_stalled_false_proceeds_for_a_healthy_seat(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """The inverse of the above: a HEALTHY Seat (the detector finds no
    corroborated stall) is exactly what ``require_stalled=False`` is
    for -- the respawn proceeds, and ``diagnosis_reason`` reads
    ``"healthy"`` rather than a stall reason (there is none)."""

    bind_lead(bindings)
    port = FakePort()
    operation = make_operation(
        database,
        bindings,
        port,
        evidence=NOT_STALLED_EVIDENCE,
        require_stalled=False,
        root_probe=lambda _session_id: root(9001),
    )

    report = await operation.run(CELL, wait_seconds=0)

    assert report.diagnosis_reason == "healthy"
    assert port.respawn_calls == [(REF, STORED_COMMAND)]


@pytest.mark.asyncio
async def test_managed_launch_recorder_called_after_a_verified_respawn(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """A causally-verified respawn calls ``managed_launch_recorder``
    with the exact (cell, session, generation, verified pid) BEFORE
    the hook-adoption read-back -- so a real probe reading it back
    sees the just-recorded launch, never ``LAUNCH_NOT_RECORDED``."""

    bind_lead(bindings)
    port = FakePort()
    probe_calls = {"count": 0}

    def _root_probe(_session_id: str) -> object | None:
        probe_calls["count"] += 1
        return root(4242) if probe_calls["count"] == 1 else root(9001)

    async def _sleep_and_register(_seconds: float) -> None:
        insert_registration(
            database,
            session_id=SESSION,
            connected_at=NOW + timedelta(seconds=1),
            peer_pid=4001,
            seat_pid=9001,
        )

    recorded: list[tuple[str, str, int, int | None]] = []

    def _recorder(
        cell_id: str,
        session_id: str,
        generation: int,
        seat_pid: int | None,
        evidence: object,
    ) -> None:
        recorded.append((cell_id, session_id, generation, seat_pid))

    operation = make_operation(
        database,
        bindings,
        port,
        sleep=_sleep_and_register,
        root_probe=_root_probe,
        managed_launch_recorder=_recorder,
    )

    report = await operation.run(CELL, wait_seconds=5)

    assert report.verified is True
    assert recorded == [(CELL, SESSION, 1, 9001)]


@pytest.mark.asyncio
async def test_managed_launch_recorder_failure_never_breaks_a_verified_restart(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Best-effort: a recorder that raises never turns an otherwise-
    verified restart into a failure."""

    bind_lead(bindings)
    port = FakePort()
    probe_calls = {"count": 0}

    def _root_probe(_session_id: str) -> object | None:
        probe_calls["count"] += 1
        return root(4242) if probe_calls["count"] == 1 else root(9001)

    async def _sleep_and_register(_seconds: float) -> None:
        insert_registration(
            database,
            session_id=SESSION,
            connected_at=NOW + timedelta(seconds=1),
            peer_pid=4001,
            seat_pid=9001,
        )

    def _broken_recorder(
        cell_id: str,
        session_id: str,
        generation: int,
        seat_pid: int | None,
        evidence: object,
    ) -> None:
        raise RuntimeError("boom")

    operation = make_operation(
        database,
        bindings,
        port,
        sleep=_sleep_and_register,
        root_probe=_root_probe,
        managed_launch_recorder=_broken_recorder,
    )

    report = await operation.run(CELL, wait_seconds=5)

    assert report.verified is True


@pytest.mark.asyncio
async def test_real_composed_hook_adoption_probe_and_recorder_end_to_end(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """Reviewer correction (packet 4): exercise the REAL production
    factories -- ``production_hook_adoption_probe`` and
    ``production_managed_launch_recorder`` composed with a REAL
    ``ProfileRegistry`` and a REAL settings.json on disk -- rather than
    only the injected ``fake_hook_adoption_probe`` test double every
    other test in this module uses. The managed_launches row this
    verified respawn itself records is exactly what makes the
    real-composed read-back adopt."""

    from hermes_orchestrator.hook_install import HookCommandSet, HookInstaller
    from hermes_orchestrator.lead_restart import (
        production_hook_adoption_probe,
        production_managed_launch_evidence,
        production_managed_launch_recorder,
    )
    from hermes_orchestrator.profiles import ProfileRegistry

    config_dir = tmp_path / "max-a-config"
    config_dir.mkdir()
    settings_path = config_dir / "settings.json"
    # A genuinely valid managed settings.json -- not merely "{}" --
    # so ``verify_managed_registration`` reports no diagnostics and
    # the causal hash/pid checks are what this test actually exercises.
    HookInstaller(
        profiles={"max-a": config_dir},
        managed=True,
        commands=HookCommandSet(
            stop="hermes-orchestrator stop-callback",
            subagent_stop="hermes-orchestrator child-stop",
            child_start="hermes-orchestrator child-start",
            cmux_hook="hermes-orchestrator",
        ),
    ).install()
    document = "profiles:\n" + "".join(
        f"  - alias: max-{slot}\n"
        f"    config_dir: "
        f"{config_dir if slot == 'a' else tmp_path / f'max-{slot}-config'}\n"
        for slot in "abcd"
    )
    (tmp_path / "profiles.yaml").write_text(document, encoding="utf-8")
    registry = ProfileRegistry.load(tmp_path / "profiles.yaml")

    bind_lead(bindings)
    port = FakePort()
    probe_calls = {"count": 0}

    def _root_probe(_session_id: str) -> object | None:
        probe_calls["count"] += 1
        return root(4242) if probe_calls["count"] == 1 else root(9001)

    async def _sleep_and_register(_seconds: float) -> None:
        insert_registration(
            database,
            session_id=SESSION,
            connected_at=NOW + timedelta(seconds=1),
            peer_pid=4001,
            seat_pid=9001,
        )

    operation = make_operation(
        database,
        bindings,
        port,
        sleep=_sleep_and_register,
        root_probe=_root_probe,
        hook_adoption_probe=production_hook_adoption_probe(database, registry),
        managed_launch_recorder=production_managed_launch_recorder(database),
        # Reviewer correction (5c86b7d6 packet 3): the REAL evidence
        # builder, resolving a real absolute "configured cmux CLI" --
        # proves the respawn actually carries the managed env prefix,
        # never merely that the launch record CLAIMS it did.
        managed_launch_evidence=production_managed_launch_evidence(
            database, registry, cmux_cli="/opt/cmux/bin/cmux"
        ),
    )

    report = await operation.run(CELL, wait_seconds=5)

    assert report.verified is True
    assert report.hooks_adopted is True
    assert report.hook_adoption_reason == "HOOKS_ADOPTED"
    # The actual replacement command sent to the port carries the
    # managed prefix -- upgraded from the plain ``STORED_COMMAND`` the
    # fake resume reader returned.
    [(_ref, sent_command)] = port.respawn_calls
    assert sent_command.startswith(
        "env CMUX_CLAUDE_HOOKS_DISABLED=1 "
        "CMUX_CLAUDE_HOOK_CMUX_BIN=/opt/cmux/bin/cmux "
        "VITEST_BROWSER_TRACE=off claude --resume"
    )

    # A settings rewrite AFTER this verified respawn, with no further
    # relaunch, must make the causal probe stop reporting adopted --
    # proving the real read-back is genuinely hash-driven, not merely
    # trusting the report's own snapshot. Still a STRUCTURALLY VALID
    # managed settings document (a harmless top-level key added), so
    # this exercises the hash comparison specifically, never
    # SETTINGS_INVALID.
    import json as _json

    from hermes_orchestrator.hook_adoption import SEAT_PREDATES_SETTINGS

    rewritten = _json.loads(settings_path.read_text(encoding="utf-8"))
    rewritten["theme"] = "dark"
    settings_path.write_text(_json.dumps(rewritten), encoding="utf-8")

    later = production_hook_adoption_probe(database, registry)("demo", SESSION)
    assert later.adopted is False
    assert later.reason == SEAT_PREDATES_SETTINGS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lane_role", "stored_lane", "expected_lane"),
    [
        ("review", " HARNESS_LANE_ROLE=review", " HARNESS_LANE_ROLE=review"),
        # The stored command predates the lane token (a seat launched
        # before INFRA-398): the binding row's own lane restores it.
        ("review", "", " HARNESS_LANE_ROLE=review"),
        ("development", "", ""),
    ],
)
async def test_production_respawn_keeps_the_binding_rows_lane(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    lane_role: str,
    stored_lane: str,
    expected_lane: str,
) -> None:
    """INFRA-398 (second critique A2): the production evidence builder
    reads the lane from the same binding row it reads the profile from,
    so a respawned review seat keeps ``HARNESS_LANE_ROLE=review`` in its
    evidence env, in the command sent, and in the recorded launch row.
    A development row's env, command and row are exactly what they were
    before the lane existed."""

    from hermes_orchestrator.lead_restart import (
        production_managed_launch_evidence,
        production_managed_launch_recorder,
    )
    from hermes_orchestrator.managed_launches import newest_launch
    from hermes_orchestrator.profiles import ProfileRegistry

    config_dir = tmp_path / "max-a-config"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text("{}", encoding="utf-8")
    document = "profiles:\n" + "".join(
        f"  - alias: max-{slot}\n"
        f"    config_dir: "
        f"{config_dir if slot == 'a' else tmp_path / f'max-{slot}-config'}\n"
        for slot in "abcd"
    )
    (tmp_path / "profiles.yaml").write_text(document, encoding="utf-8")
    registry = ProfileRegistry.load(tmp_path / "profiles.yaml")

    binding = bindings.bind_lead(
        project_key="demo",
        cell_id=CELL,
        session_id=SESSION,
        profile_alias="max-a",
        ref=REF,
        lane_role=lane_role,
    )
    evidence = production_managed_launch_evidence(
        database, registry, cmux_cli="/opt/cmux/bin/cmux"
    )

    resolved = evidence(CELL, SESSION, binding.generation)
    assert resolved is not None
    expected_env = {
        "CLAUDE_CONFIG_DIR": str(config_dir),
        "CMUX_CLAUDE_HOOKS_DISABLED": "1",
        "CMUX_CLAUDE_HOOK_CMUX_BIN": "/opt/cmux/bin/cmux",
        "VITEST_BROWSER_TRACE": "off",
    }
    if expected_lane:
        expected_env["HARNESS_LANE_ROLE"] = "review"
    assert dict(resolved[1]) == expected_env

    managed = (
        "env CMUX_CLAUDE_HOOKS_DISABLED=1 "
        "CMUX_CLAUDE_HOOK_CMUX_BIN=/opt/cmux/bin/cmux"
    )
    port = FakePort()
    probe_calls = {"count": 0}

    def _root_probe(_session_id: str) -> object | None:
        probe_calls["count"] += 1
        return root(4242) if probe_calls["count"] == 1 else root(9001)

    async def _sleep_and_register(_seconds: float) -> None:
        insert_registration(
            database,
            session_id=SESSION,
            connected_at=NOW + timedelta(seconds=1),
            peer_pid=4001,
            seat_pid=9001,
        )

    operation = make_operation(
        database,
        bindings,
        port,
        sleep=_sleep_and_register,
        root_probe=_root_probe,
        resume_reader=lambda _ref: f"{managed}{stored_lane} {STORED_COMMAND}",
        managed_launch_recorder=production_managed_launch_recorder(database),
        managed_launch_evidence=evidence,
    )

    report = await operation.run(CELL, wait_seconds=5)

    assert report.verified is True
    # INFRA-610: the respawn keeps the launch env override, last.
    expected_command = (
        f"{managed}{expected_lane} VITEST_BROWSER_TRACE=off {STORED_COMMAND}"
    )
    assert port.respawn_calls == [(REF, expected_command)]
    launch = newest_launch(
        database, cell_id=CELL, session_id=SESSION, generation=binding.generation
    )
    assert launch is not None
    assert launch.command == expected_command


@pytest.mark.asyncio
async def test_settings_rewritten_during_the_reconnect_wait_is_never_certified_adopted(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """Reviewer correction (5c86b7d6 packet 3): a settings.json rewrite
    that happens AFTER the respawn but BEFORE this operation's own
    internal registration/read-back (mid reconnect-wait) must never be
    certified adopted -- the ``managed_launches`` row this respawn
    records carries the settings hash read ONCE, before the respawn,
    never a hash re-read afterward. The recorded hash is therefore the
    PRE-rewrite bytes; the CURRENT hash (rewritten) differs, so the
    read-back this same ``run()`` call performs internally reports
    ``hooks_adopted=False``/``SEAT_PREDATES_SETTINGS`` -- never
    ``True`` from a stale or re-read hash."""

    from hermes_orchestrator.hook_adoption import SEAT_PREDATES_SETTINGS
    from hermes_orchestrator.hook_install import HookCommandSet, HookInstaller
    from hermes_orchestrator.lead_restart import (
        production_hook_adoption_probe,
        production_managed_launch_evidence,
        production_managed_launch_recorder,
    )
    from hermes_orchestrator.profiles import ProfileRegistry

    config_dir = tmp_path / "max-a-config"
    config_dir.mkdir()
    settings_path = config_dir / "settings.json"
    HookInstaller(
        profiles={"max-a": config_dir},
        managed=True,
        commands=HookCommandSet(
            stop="hermes-orchestrator stop-callback",
            subagent_stop="hermes-orchestrator child-stop",
            child_start="hermes-orchestrator child-start",
            cmux_hook="hermes-orchestrator",
        ),
    ).install()
    document = "profiles:\n" + "".join(
        f"  - alias: max-{slot}\n"
        f"    config_dir: "
        f"{config_dir if slot == 'a' else tmp_path / f'max-{slot}-config'}\n"
        for slot in "abcd"
    )
    (tmp_path / "profiles.yaml").write_text(document, encoding="utf-8")
    registry = ProfileRegistry.load(tmp_path / "profiles.yaml")

    bind_lead(bindings)
    port = FakePort()
    probe_calls = {"count": 0}

    def _root_probe(_session_id: str) -> object | None:
        probe_calls["count"] += 1
        return root(4242) if probe_calls["count"] == 1 else root(9001)

    rewritten_once = {"done": False}

    async def _sleep_rewrite_then_register(_seconds: float) -> None:
        # The concurrent settings rewrite -- landing AFTER the respawn
        # already read/hashed settings.json (inside
        # ``production_managed_launch_evidence``, called before
        # ``respawn_surface``) but BEFORE this operation's own
        # internal reconnection/read-back completes.
        if not rewritten_once["done"]:
            rewritten_once["done"] = True
            import json as _json

            document_json = _json.loads(settings_path.read_text(encoding="utf-8"))
            document_json["theme"] = "dark"
            settings_path.write_text(_json.dumps(document_json), encoding="utf-8")
        insert_registration(
            database,
            session_id=SESSION,
            connected_at=NOW + timedelta(seconds=1),
            peer_pid=4001,
            seat_pid=9001,
        )

    operation = make_operation(
        database,
        bindings,
        port,
        sleep=_sleep_rewrite_then_register,
        root_probe=_root_probe,
        hook_adoption_probe=production_hook_adoption_probe(database, registry),
        managed_launch_recorder=production_managed_launch_recorder(database),
        managed_launch_evidence=production_managed_launch_evidence(
            database, registry, cmux_cli="/opt/cmux/bin/cmux"
        ),
    )

    report = await operation.run(CELL, wait_seconds=5)

    assert report.verified is True
    assert report.hooks_adopted is False
    assert report.hook_adoption_reason == SEAT_PREDATES_SETTINGS

    # The durable row itself proves WHICH bytes it recorded: the
    # PRE-rewrite hash, never the current (rewritten) one.
    from hermes_orchestrator.managed_launches import newest_launch, settings_sha256

    binding = bindings.active_lead(CELL)
    assert binding is not None
    launch = newest_launch(
        database, cell_id=CELL, session_id=SESSION, generation=binding.generation
    )
    assert launch is not None
    assert launch.settings_sha256 != settings_sha256(settings_path)


@pytest.mark.asyncio
async def test_old_plain_stored_command_is_upgraded_or_refused_never_silently_sent(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Reviewer correction (5c86b7d6 packet 3): an old surface whose
    cmux-stored resume command is still the plain pre-correction shape
    (``claude --resume <session>``, no managed env prefix at all) must
    never simply be resent unchanged once a ``managed_launch_evidence``
    builder is configured -- the actual replacement command sent to
    the port either carries the managed prefix, or the operation
    refuses with a typed reason and never claims a verified/adopted
    outcome. This is the exact reviewer reproduction: a stored plain
    command must not silently persist through a "managed" restart."""

    bind_lead(bindings)
    port = FakePort()

    def _root_probe(_session_id: str) -> object | None:
        return root(4242)

    async def _sleep_never_registers(_seconds: float) -> None:
        return None

    # An evidence builder that cannot resolve a profile for this exact
    # binding -- e.g. a stale/unknown profile alias -- so no safe
    # prefix can ever be built; the operation must fail closed rather
    # than send ``STORED_COMMAND`` (plain) while claiming success.
    def _unresolvable_evidence(
        _cell_id: str, _session_id: str, _generation: int
    ) -> tuple[str | None, dict[str, str]] | None:
        return None

    operation = make_operation(
        database,
        bindings,
        port,
        sleep=_sleep_never_registers,
        root_probe=_root_probe,
        managed_launch_evidence=_unresolvable_evidence,
    )

    with pytest.raises(RestartRefused) as excinfo:
        await operation.run(CELL, wait_seconds=1)

    assert excinfo.value.reason == "managed_env_unavailable"
    # No respawn was ever issued with the plain, unupgraded command.
    assert port.respawn_calls == []


# --- INFRA-295: the derived respawn/resume bound, exercised through
# --- ``_validate_resume_command`` ----------------------------------------
#
# ``_validate_resume_command`` imports and reuses ``cmux._RESPAWN_COMMAND``
# directly, so this module's bound can never drift from ``cmux``'s. These
# tests prove the exact live 553-character composed command is accepted
# for its own session and refused for anything else -- and, per the
# issue, that satisfying the bound alone (e.g. a merely-long printable
# string) is NOT sufficient: the ``claude ... --resume <session>``
# structure is what actually admits a command.

_INFRA_295_PACKAGE_HASH = (
    "65e102ab6fe366a089a6bbca014971a7f7569452d78b4596b234392f9f0c6438"
)


def _composed_resume_command(session: str) -> str:
    """The managed env prefix plus the classic channel resume command,
    built from f-strings around a session id -- the same shape as the
    live 553-character command the Harness composes (see
    ``test_cmux.py``'s ``_live_composed_resume_command``), re-sessioned
    for this module's own ``SESSION``/``OTHER_SESSION`` constants."""

    from hermes_orchestrator.cmux import CHANNEL_ENTRY, SKIP_PERMISSIONS_FLAG

    instructions = (
        "/Users/josystem/.local/share/hermes-orchestrator/packages/"
        f"{_INFRA_295_PACKAGE_HASH}/instructions.md"
    )
    mcp_config = (
        "/Users/josystem/.local/share/hermes-orchestrator/channels/"
        f"{session}.mcp.json"
    )
    return (
        "env CMUX_CLAUDE_HOOKS_DISABLED=1 "
        "CMUX_CLAUDE_HOOK_CMUX_BIN=/Applications/cmux.app/Contents/Resources/bin/cmux "
        f"claude --resume {session} {SKIP_PERMISSIONS_FLAG} "
        "--model fable "
        f"--append-system-prompt-file {instructions} "
        f"--mcp-config {mcp_config} "
        f"--dangerously-load-development-channels {CHANNEL_ENTRY}"
    )


def test_validate_resume_command_accepts_the_exact_553_character_composed_command() -> (
    None
):
    from hermes_orchestrator.channel_names import (
        CHANNEL_ENTRY,
        LEGACY_CHANNEL_ENTRY,
    )

    command = _composed_resume_command(SESSION)

    # INFRA-394: 553 characters while the channel presented as
    # ``server:hermes-control``; the Harness spelling is one longer.
    assert len(command) == 553 + (len(CHANNEL_ENTRY) - len(LEGACY_CHANNEL_ENTRY))
    assert _validate_resume_command(command, SESSION) is True


def test_validate_resume_command_rejects_the_553_command_for_another_session() -> (
    None
):
    command = _composed_resume_command(SESSION)

    assert _validate_resume_command(command, OTHER_SESSION) is False


def test_validate_resume_command_rejects_the_553_command_with_a_newline() -> None:
    command = _composed_resume_command(SESSION)
    with_newline = command[:10] + "\n" + command[10:]

    assert _validate_resume_command(with_newline, SESSION) is False


def test_validate_resume_command_rejects_over_the_bound() -> None:
    from hermes_orchestrator.cmux import RESPAWN_COMMAND_MAX_LENGTH

    over_bound = "x" * (RESPAWN_COMMAND_MAX_LENGTH + 1)

    assert _validate_resume_command(over_bound, SESSION) is False


def test_validate_resume_command_rejects_a_641_character_printable_junk_string() -> (
    None
):
    """The issue's emergency bound is 640; a 641-character command is
    comfortably inside the real (derived, >640) structural bound, so if
    length alone admitted commands this would wrongly pass. It must
    still be refused because it is not the ``claude ... --resume
    <session>`` shape."""

    junk = "y" * 641

    assert _validate_resume_command(junk, SESSION) is False


def test_validate_resume_command_accepts_a_deep_multi_segment_prompt_path() -> None:
    """``MAX_COMMAND_PATH_LENGTH`` is now the platform absolute-path
    bound (``PATH_MAX``, 1024 on macOS), not a per-component limit, so
    a real deep ``.../packages/<64hex>/instructions.md`` path (300+
    characters across many nested segments) stays admissible."""

    from hermes_orchestrator.cmux import SKIP_PERMISSIONS_FLAG

    prefix = "/Users/josystem/.local/share/hermes-orchestrator/" + "/".join(
        f"deeply-nested-directory-segment-{i:03d}" for i in range(5)
    )
    instructions = (
        f"{prefix}/packages/{_INFRA_295_PACKAGE_HASH}/instructions.md"
    )
    assert len(instructions) >= 300

    command = (
        f"claude --resume {SESSION} {SKIP_PERMISSIONS_FLAG} "
        f"--append-system-prompt-file {instructions}"
    )

    assert _validate_resume_command(command, SESSION) is True


def test_resume_command_grammar_accepts_bare_or_anchored_absolute_claude() -> None:
    """INFRA-299: the launch token may be the bare ``claude`` the managed
    launch composes or an absolute ``.../claude`` path (restore-channel's
    normalized, canonically proven executable); a relative path or any
    other basename refuses."""

    from hermes_orchestrator.lead_restart import _validate_resume_command

    tail = f"--resume {SESSION} --dangerously-skip-permissions"
    assert _validate_resume_command(f"claude {tail}", SESSION)
    assert _validate_resume_command(f"/Users/x/.local/bin/claude {tail}", SESSION)
    assert _validate_resume_command(
        "env CMUX_CLAUDE_HOOKS_DISABLED=1 CMUX_CLAUDE_HOOK_CMUX_BIN=/opt/cmux "
        f"/Users/x/.local/bin/claude {tail}",
        SESSION,
    )
    assert not _validate_resume_command(f"bin/claude {tail}", SESSION)
    assert not _validate_resume_command(
        f"/Users/x/.local/bin/claude_fake {tail}", SESSION
    )
    assert not _validate_resume_command(f"/usr/bin/python3 {tail}", SESSION)


# --- INFRA-587: a granted cell restarts behind its credential wrapper --


def _wrapper(tmp: Path, cell_id: str = CELL) -> tuple[str, ...]:
    from hermes_orchestrator.cmux import seat_credential_prefix

    return seat_credential_prefix(
        repo_root=tmp / "repo",
        state_dir=tmp / "state",
        cell_id=cell_id,
        grant_id="01234567-89ab-7cde-8f01-23456789abcd",
        launch_id="none",
    )


@pytest.mark.asyncio
async def test_a_granted_cell_restarts_behind_its_seat_credential_wrapper(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    import shlex

    bind_lead(bindings)
    port = FakePort()
    wrapper = _wrapper(tmp_path)
    operation = make_operation(
        database,
        bindings,
        port,
        root_probe=lambda _session: root(4242),
        seat_credential_prefix=lambda cell: wrapper if cell == CELL else None,
    )

    await operation.run(CELL, wait_seconds=1)

    [(_, command)] = port.respawn_calls
    assert command == shlex.join([*wrapper, "claude", "--resume", SESSION])


@pytest.mark.asyncio
async def test_an_already_wrapped_stored_command_is_not_wrapped_twice(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    import shlex

    bind_lead(bindings)
    port = FakePort()
    wrapper = _wrapper(tmp_path)
    stored = shlex.join([*wrapper, "claude", "--resume", SESSION])
    operation = make_operation(
        database,
        bindings,
        port,
        resume_reader=lambda _ref: stored,
        root_probe=lambda _session: root(4242),
        seat_credential_prefix=lambda _cell: wrapper,
    )

    await operation.run(CELL, wait_seconds=1)

    assert [command for _, command in port.respawn_calls] == [stored]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["other_cell_wrapper", "resolver_raises"])
async def test_a_granted_cell_that_cannot_carry_its_wrapper_refuses(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path, failure: str
) -> None:
    import shlex

    bind_lead(bindings)
    port = FakePort()
    other = _wrapper(tmp_path, "cell-other")
    stored = shlex.join([*other, "claude", "--resume", SESSION])

    def resolver(_cell: str) -> tuple[str, ...]:
        if failure == "resolver_raises":
            raise OSError("state database missing")
        return _wrapper(tmp_path)

    operation = make_operation(
        database,
        bindings,
        port,
        resume_reader=(
            (lambda _ref: stored)
            if failure == "other_cell_wrapper"
            else (lambda _ref: STORED_COMMAND)
        ),
        seat_credential_prefix=resolver,
    )

    with pytest.raises(RestartRefused) as excinfo:
        await operation.run(CELL, wait_seconds=1)

    assert excinfo.value.reason == "grant_pending_relaunch"
    assert port.respawn_calls == []
