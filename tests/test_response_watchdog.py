"""INFRA-370: ResponseWatchdog -- the "latest user-approved detection"
MVP over a durably delivered control message.

Every fake here is a NON-secret double (obviously-fake tokens/emails),
never touching the live state dir. ``AccountSwitch`` itself is driven
through the exact fake ports ``tests/test_account_switch.py`` already
built and reviewed (``FakeCredentialStore``/``FakeBarrier``/
``FakeAccountIdentity``/``_succeeding_barrier``/``_seat_credential``/
``_dest_credential``/``_default_identity``/``_seed_capacity_observation``/
``_seed_switchable_cell``/``_seed_child``), imported rather than
reinvented, per the lead brief.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.account_switch import (
    AccountSwitchOutcome,
    AccountSwitchRefused,
    AuthStatus,
    open_switch_for_cell,
)
from hermes_orchestrator.cells import ProfileCapacityEvidence, ProjectCellService
from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.control_operations import CONTROL_READY
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.lead_intake import CORRECTION_READY, ManualIntakeSignal
from hermes_orchestrator.operator_decisions import OperatorDecisions
from hermes_orchestrator.profiles import (
    ProfilePool,
    ProfileRegistry,
    capacity_model_for_limit_kind,
)
from hermes_orchestrator.provider_routes import (
    SESSION_CAP_FALLBACK,
    SESSION_WINDOW_MAX,
)
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.response_watchdog import (
    RESPONSE_WATCHDOG_LOGIN_PROBE_TIMEOUT_SECONDS,
    RESPONSE_WATCHDOG_MAX_EXTENSIONS,
    BarrierSeatLoginProbe,
    ResponseWatchdog,
    ResponseWatchdogRefused,
    SeatLoginProbe,
    _seat_snapshot_on,
    build_response_watchdog,
    correlation_id_for_channel_event,
    remediation_id_for,
)
from tests.test_account_switch import (
    DEST_REFRESH,
    DEST_TOKEN,
    SEAT_REFRESH,
    SEAT_TOKEN,
    FakeAccountIdentity,
    FakeBarrier,
    FakeCredentialStore,
    _dest_credential,
    _make_switch,
    _seat_credential,
    _seed_capacity_observation,
    _seed_child,
    _seed_switchable_cell,
    _succeeding_barrier,
)
from tests.test_cells import RecordingLinear, RecordingRunner
from tests.test_cmux_surfaces import LEAD

NOW = datetime(2026, 9, 17, 12, 0, tzinfo=UTC)
SESSION_ID = "11111111-1111-4111-8111-111111111111"
CELL_ID = "cell-demo"
PROJECT_KEY = "demo"

DEADLINE_SECONDS = 60.0
EXTENSION_SECONDS = 60.0

MONTHLY_SPEND_SCREEN = (
    "some earlier harmless output\n"
    "\n"
    "You've hit your monthly spend limit · your weekly limit "
    "resets Sep 19 at 3pm"
)
FABLE_SCREEN = (
    "some earlier harmless output\n"
    "\n"
    "You've reached your Fable limit. Resets 3:00pm (America/Los_Angeles)."
)
UNRELATED_SCREEN = "Fetching the latest updates...\nStill working on it."
QUOTED_SCREEN = (
    "⏺ Relaying the operator's earlier message for context:\n"
    "You've reached your Fable limit."
)


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def registry(tmp_path: Path) -> ProfileRegistry:
    path = tmp_path / "profiles.yaml"
    path.write_text(
        "profiles:\n"
        "  - alias: max-a\n"
        f"    config_dir: {tmp_path / '.claude-max-a'}\n"
        "  - alias: max-b\n"
        f"    config_dir: {tmp_path / '.claude-max-b'}\n"
        "  - alias: max-c\n"
        f"    config_dir: {tmp_path / '.claude-max-c'}\n"
        "  - alias: max-d\n"
        f"    config_dir: {tmp_path / '.claude-max-d'}\n",
        encoding="utf-8",
    )
    return ProfileRegistry.load(path)


@pytest.fixture
def bindings(database: Database) -> CmuxSurfaceBindings:
    return CmuxSurfaceBindings(database=database, events=EventStore(database))


@pytest.fixture
def queue(database: Database) -> QueueService:
    return QueueService(database, EventStore(database), {PROJECT_KEY})


@pytest.fixture
def cell_service(
    database: Database,
    queue: QueueService,
    registry: ProfileRegistry,
    tmp_path: Path,
) -> ProjectCellService:
    """A minimal, real ``ProjectCellService`` -- only
    ``record_provider_limit_observation_in`` (a pure DB write) is
    exercised by these tests; ``queue``/``runner``/``linear`` are never
    driven."""

    return ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=ProfilePool(registry, now=lambda: NOW),
        runner=RecordingRunner(),
        linear=RecordingLinear(),
        project_paths={PROJECT_KEY: tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: CELL_ID,
        now=lambda: NOW,
    )


class FakePort:
    """A minimal ``CmuxControlPort`` double: only the three members this
    watchdog (and, through ``ManualIntakeSignal``, the intake transport)
    actually calls -- ``read_screen``, ``surface_alive``,
    ``deliver_intake_envelope``."""

    def __init__(
        self,
        *,
        screen: str = "",
        alive: bool = True,
        forbid_reads: bool = False,
        crash_after_envelope: bool = False,
        crash_before_accept: bool = False,
    ) -> None:
        self.screen = screen
        self.alive = alive
        self.forbid_reads = forbid_reads
        self.crash_after_envelope = crash_after_envelope
        # INFRA-370 correction 034ca33a P4: the FIRST
        # ``deliver_intake_envelope`` call raises strictly BEFORE cmux
        # ever accepts anything (no envelope reaches the pane, the
        # screen is never updated); every later call behaves normally.
        # This is the exact gap the correction found: an ``attempted``
        # row proves only that this boundary was entered, never that
        # cmux accepted the envelope.
        self.crash_before_accept = crash_before_accept
        self.screen_reads = 0
        self.envelopes: list[tuple[CmuxSurfaceRef, str]] = []
        self.accepted_envelopes = 0

    async def read_screen(self, ref: CmuxSurfaceRef, *, lines: int = 60) -> str:
        assert not self.forbid_reads, f"pane {ref} must never be read"
        self.screen_reads += 1
        return self.screen

    async def surface_alive(self, ref: CmuxSurfaceRef) -> bool:
        return self.alive

    async def deliver_intake_envelope(self, ref: CmuxSurfaceRef, envelope: str) -> None:
        self.envelopes.append((ref, envelope))
        if self.crash_before_accept:
            self.crash_before_accept = False
            raise SimulatedCrash("crashed before cmux accepted the envelope")
        # cmux accepted the envelope. This -- not the call being made at
        # all -- is the only authoritative acceptance evidence, so the
        # fake pane now actually carries the envelope's own stable
        # marker, exactly as a real terminal would.
        self.screen += envelope
        self.accepted_envelopes += 1
        if self.crash_after_envelope:
            # cmux accepted the envelope; the process dies before any
            # OTHER receipt (the intake row, ``retry_nudged``) commits.
            raise SimulatedCrash("crashed after cmux accepted the envelope")


class SimulatedCrash(RuntimeError):
    """A process death injected between a durable write and its follow-on
    effect (never a typed refusal the watchdog would catch)."""


class FakeManualIntakeCrashBeforeTyping:
    """A ``manual_intake`` double for ``_maybe_nudge``'s own claim/replay
    logic, isolated from ``ManualIntakeSignal``'s DB-backed dedup
    boundary: the FIRST call raises a bare process-death exception
    strictly before anything is ever "typed" (no envelope, no receipt
    of any kind lands anywhere); every later call succeeds and records
    the envelope it would have typed. This proves ``_maybe_nudge``
    replays a pending claim by actually re-entering the delivery
    boundary -- never by assuming, from the claim alone, that a send
    was already attempted."""

    def __init__(self) -> None:
        self._crash_next = True
        self.calls: list[dict[str, object]] = []

    async def send(
        self,
        *,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        claim_id: str | None = None,
    ) -> str:
        if self._crash_next:
            self._crash_next = False
            raise SimulatedCrash("crashed before ManualIntakeSignal.send typed")
        self.calls.append(
            dict(
                kind=kind,
                packet_id=packet_id,
                cell_id=cell_id,
                session_id=session_id,
                claim_id=claim_id,
            )
        )
        return f"{kind} {packet_id}"


# --------------------------------------------------------------------------
# Seeding helpers
# --------------------------------------------------------------------------


def _seed_channel_event(
    database: Database,
    *,
    event_id: str,
    kind: str,
    packet_id: str,
    cell_id: str = CELL_ID,
    session_id: str = SESSION_ID,
    published_at: datetime,
) -> None:
    stamp = published_at.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_events("
            "event_id, kind, packet_id, cell_id, session_id, state, "
            "attempts, created_at, updated_at, published_at) "
            "VALUES (?, ?, ?, ?, ?, 'published', 1, ?, ?, ?)",
            (event_id, kind, packet_id, cell_id, session_id, stamp, stamp, stamp),
        )


def _seed_control_operation(
    database: Database,
    *,
    operation_id: str,
    project_key: str = PROJECT_KEY,
    cell_id: str = CELL_ID,
    session_id: str = SESSION_ID,
    created_at: datetime,
    acknowledged: bool = False,
) -> None:
    stamp = created_at.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO control_operations("
            "operation_id, schema_version, kind, project_key, cell_id, "
            "session_id, dedup_key, result_json, state, created_at, "
            "updated_at, acknowledged_at) "
            "VALUES (?, 1, 'recovery', ?, ?, ?, ?, '{}', ?, ?, ?, ?)",
            (
                operation_id,
                project_key,
                cell_id,
                session_id,
                f"dedup-{operation_id}",
                "acknowledged" if acknowledged else "published",
                stamp,
                stamp,
                stamp if acknowledged else None,
            ),
        )


def _seed_control_delivery(
    database: Database,
    *,
    event_id: str,
    operation_id: str,
    published_at: datetime,
    acknowledged: bool = False,
    cell_id: str = CELL_ID,
    session_id: str = SESSION_ID,
) -> None:
    """A durably delivered control-operation packet: the transport
    (``channel_events``) row plus the per-kind (``control_operations``)
    row it correlates to."""

    _seed_control_operation(
        database,
        operation_id=operation_id,
        created_at=published_at,
        acknowledged=acknowledged,
        cell_id=cell_id,
        session_id=session_id,
    )
    _seed_channel_event(
        database,
        event_id=event_id,
        kind=CONTROL_READY,
        packet_id=operation_id,
        published_at=published_at,
        cell_id=cell_id,
        session_id=session_id,
    )


def _all_event_count(database: Database) -> int:
    return int(database.scalar("SELECT count(*) FROM events"))


def _watchdog_event_count(database: Database) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM events WHERE aggregate_type = 'response_watchdog'"
        )
    )


def _capacity_observation_count(database: Database, *, profile_alias: str) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM profile_capacity_observations "
            "WHERE profile_alias = ? AND source = 'provider_limit'",
            (profile_alias,),
        )
    )


def _operator_decision_count(database: Database) -> int:
    return int(database.scalar("SELECT count(*) FROM operator_decisions"))


def _channel_event_state(database: Database, event_id: str) -> str:
    row = database.execute(
        "SELECT state FROM channel_events WHERE event_id = ?", (event_id,)
    ).fetchone()
    assert row is not None
    return str(row["state"])


# --------------------------------------------------------------------------
# Watchdog construction
# --------------------------------------------------------------------------


class Clock:
    """A mutable, advanceable test clock -- ``AccountSwitch`` itself
    stays pinned to the fixed ``NOW`` (nothing in these tests advances
    it anywhere near a real boundary: token expiry and capacity
    freshness both have hours-to-days of margin), but the watchdog's
    own deadline/backoff gating needs real time to pass."""

    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += timedelta(seconds=seconds)


#: INFRA-382-on-402: the committed fixture's captured banner quotes
#: 1:50pm America/Chicago, 6h50m after this module's frozen ``NOW``
#: (7:00am there) -- further ahead than any real session window, so the
#: ONE session policy (``provider_routes.session_reset_horizon``) records
#: the flat ``SESSION_CAP_FALLBACK`` hour instead. The bug INFRA-382
#: found (a stale banner acquiring a ~22h "capped" row) is therefore
#: impossible by construction, not by refusing the read:
#: :func:`_assert_session_horizon` pins that property for EVERY session
#: case below.
FIXTURE_SESSION_RESETS_AT = NOW + SESSION_CAP_FALLBACK


def _assert_session_horizon(resets_at: datetime, *, now: datetime = NOW) -> None:
    """A session cap's recorded horizon is never a weekly/day-long one:
    at most one session window away, always."""

    assert resets_at > now
    assert resets_at - now <= SESSION_WINDOW_MAX


def _make_watchdog(
    database: Database,
    registry: ProfileRegistry,
    *,
    bindings: CmuxSurfaceBindings,
    port: FakePort,
    cells: ProjectCellService,
    credential_store: FakeCredentialStore,
    barrier: FakeBarrier,
    account_identity: FakeAccountIdentity | None = None,
    manual_intake: ManualIntakeSignal | None = None,
    operator_decisions: OperatorDecisions | None = None,
    nonce: str = "wd-nonce",
    deadline_seconds: float = DEADLINE_SECONDS,
    extension_seconds: float = EXTENSION_SECONDS,
    max_extensions: int = RESPONSE_WATCHDOG_MAX_EXTENSIONS,
    capacity_wait_seconds: float = DEADLINE_SECONDS,
    now: Callable[[], datetime] | None = None,
    login_probe: SeatLoginProbe | None = None,
) -> ResponseWatchdog:
    clock = now or (lambda: NOW)
    account_switch = _make_switch(
        database,
        registry,
        credential_store=credential_store,
        barrier=barrier,
        account_identity=account_identity,
        now=NOW,
        nonce=nonce,
    )
    pool = ProfilePool(
        registry, now=clock, capacity_evidence=ProfileCapacityEvidence(database)
    )
    return ResponseWatchdog(
        database,
        events=EventStore(database),
        bindings=bindings,
        port=port,
        pool=pool,
        cells=cells,
        account_switch=account_switch,
        manual_intake=manual_intake
        or ManualIntakeSignal(database=database, bindings=bindings, port=port),
        operator_decisions=operator_decisions or OperatorDecisions(database, now=clock),
        deadline_seconds=deadline_seconds,
        extension_seconds=extension_seconds,
        max_extensions=max_extensions,
        capacity_wait_seconds=capacity_wait_seconds,
        now=clock,
        # INFRA-388 slice D: the production probe over the SAME fake
        # barrier the switch uses (its structured ``auth_status``).
        login_probe=login_probe
        or BarrierSeatLoginProbe(barrier, registry, base_env={}),
    )


def _seed_seat(database: Database, *, profile_alias: str = "max-a") -> int:
    """A switchable active seat plus its bound live lead surface,
    exactly what ``AccountSwitch._prove_seat``/the watchdog's own
    ``_seat_identity`` both require -- plus the classic-seat evidence
    ``ManualIntakeSignal.send`` requires before it ever types into a
    pane."""

    generation = _seed_switchable_cell(
        database,
        cell_id=CELL_ID,
        project_key=PROJECT_KEY,
        profile_alias=profile_alias,
        session_id=SESSION_ID,
        state="active",
        ref=LEAD,
    )
    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    lead = bindings.active_lead(CELL_ID)
    assert lead is not None
    bindings.record_classic(lead.binding_id, SESSION_ID)
    return generation


PAST_PUBLISHED_AT = NOW - timedelta(seconds=DEADLINE_SECONDS + 30)


# --------------------------------------------------------------------------
# 1. correlated ack before deadline -> no inspection, zero writes
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ack_before_deadline_is_a_zero_write_noop(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-1",
        operation_id="1" * 32,
        published_at=PAST_PUBLISHED_AT,
        # The per-kind row is already acknowledged even though the
        # transport row is still 'published' -- exactly the decoupled
        # shape a correction's own two-step ack can leave, generalized
        # here through control_operations for a simple, deterministic
        # seed.
        acknowledged=True,
    )
    port = FakePort(screen="irrelevant")
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    before = _all_event_count(database)
    result = await watchdog.tick()
    assert result == ()
    assert _all_event_count(database) == before
    assert port.screen_reads == 0
    assert _operator_decision_count(database) == 0


# --------------------------------------------------------------------------
# 2. busy worker -> extended, no screen read
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_busy_worker_extends_without_reading_screen(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-2",
        operation_id="2" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_child(
        database,
        session_id=SESSION_ID,
        child_id="child-busy",
        state="started",
    )
    port = FakePort(screen="You've reached your Fable limit.")
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    result = await watchdog.tick()
    assert result == (correlation_id_for_channel_event("evt-2"),)
    assert port.screen_reads == 0
    events = database.execute(
        "SELECT payload_json FROM events WHERE aggregate_type = 'response_watchdog'"
    ).fetchall()
    assert len(events) == 1
    import json as _json

    payload = _json.loads(events[0]["payload_json"])
    assert payload["outcome"] == "extended"
    assert payload["next_deadline_at"] is not None


# --------------------------------------------------------------------------
# 3. monthly-spend text -> limit_kind monthly_spend, resets_at NULL,
#    switch executed, nudge once
# --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("session_cap", [False, True])
async def test_monthly_spend_limit_switches_and_nudges_once(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    session_cap: bool,
) -> None:
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-3",
        operation_id="3" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    credential_store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    barrier = _succeeding_barrier(
        registry.get("max-a").config_dir, registry.get("max-b").config_dir
    )
    screen = (
        (
            Path(__file__).parent
            / "fixtures/watchdog/session-limit-with-agent-footer.txt"
        ).read_text()
        if session_cap
        else MONTHLY_SPEND_SCREEN
    )
    port = FakePort(screen=screen, alive=True)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=credential_store,
        barrier=barrier,
    )

    # Phase 1: inspect -> 'limit'.
    result = await watchdog.tick()
    assert result == (correlation_id_for_channel_event("evt-3"),)
    assert port.screen_reads == 1
    row = database.execute(
        "SELECT state, resets_at, limit_kind FROM profile_capacity_observations "
        "WHERE profile_alias = 'max-a' AND source = 'provider_limit' "
        "ORDER BY observation_id DESC LIMIT 1"
    ).fetchone()
    assert row is not None
    assert row["limit_kind"] == ("session" if session_cap else "monthly_spend")
    if session_cap:
        assert datetime.fromisoformat(row["resets_at"]) == FIXTURE_SESSION_RESETS_AT
        _assert_session_horizon(datetime.fromisoformat(row["resets_at"]))
    else:
        assert row["resets_at"] is None
    assert _capacity_observation_count(database, profile_alias="max-a") == 1

    # Phase 2: attempt_switch -> 'switched'.
    result = await watchdog.tick()
    assert result == (correlation_id_for_channel_event("evt-3"),)

    # Phase 3: nudge -> 'retry_nudged', exactly once.
    result = await watchdog.tick()
    assert result == (correlation_id_for_channel_event("evt-3"),)
    assert len(port.envelopes) == 1

    # A further tick is terminal: no second nudge, no new writes.
    before = _all_event_count(database)
    result = await watchdog.tick()
    assert result == ()
    assert _all_event_count(database) == before
    assert len(port.envelopes) == 1

    # Screen was read exactly once across the whole flow.
    assert port.screen_reads == 1


# --------------------------------------------------------------------------
# INFRA-382 Sol correction 64d8dfec packet 2: a native session cap is its
# own durable capacity dimension (profiles.capacity_model_for_limit_kind),
# so it never overwrites -- and its own expiry never clears -- an
# independently active account-level cap on the SAME profile. These two
# tests are the ONLY ones in this file packet 2 owns; every assertion
# below drives ResponseWatchdog.tick() -- record_provider_limit_
# observation_in's real production caller -- and then re-proves
# admission through brand-new ProfilePool/ProfileCapacityEvidence
# instances built fresh from the same on-disk database (never the
# watchdog's own pool), so the result is proven to come from durable
# state, not a live process's cache -- a "restart".
# --------------------------------------------------------------------------


class TestSessionCapIsAnIndependentDurableDimension:
    @pytest.mark.asyncio
    async def test_session_cap_never_supersedes_a_live_weekly_fable_cap(
        self,
        database: Database,
        registry: ProfileRegistry,
        bindings: CmuxSurfaceBindings,
        cell_service: ProjectCellService,
    ) -> None:
        _seed_seat(database)
        _seed_control_delivery(
            database,
            event_id="evt-session-over-weekly",
            operation_id="a" * 32,
            published_at=PAST_PUBLISHED_AT,
        )
        weekly_reset = NOW + timedelta(days=5)
        _seed_capacity_observation(
            database,
            "max-a",
            state="capped",
            observed_at=NOW - timedelta(hours=1),
            resets_at=weekly_reset,
            limit_kind="fable",
        )
        _seed_capacity_observation(
            database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
        )
        credential_store = FakeCredentialStore(
            {
                registry.get("max-a").config_dir: _seat_credential(),
                registry.get("max-b").config_dir: _dest_credential(),
            }
        )
        barrier = _succeeding_barrier(
            registry.get("max-a").config_dir, registry.get("max-b").config_dir
        )
        screen = (
            Path(__file__).parent
            / "fixtures/watchdog/session-limit-with-agent-footer.txt"
        ).read_text()
        port = FakePort(screen=screen, alive=True)
        watchdog = _make_watchdog(
            database,
            registry,
            bindings=bindings,
            port=port,
            cells=cell_service,
            credential_store=credential_store,
            barrier=barrier,
        )

        # Phase 1: the real entry point -- the watchdog's own pane read
        # and compare-and-set write -- records the session observation.
        result = await watchdog.tick()
        assert result == (correlation_id_for_channel_event("evt-session-over-weekly"),)

        session_model = capacity_model_for_limit_kind("fable", "session")
        assert session_model == "fable:session"
        session_row = database.execute(
            "SELECT model, state, resets_at, limit_kind FROM "
            "profile_capacity_observations WHERE profile_alias = 'max-a' "
            "AND model = ? ORDER BY observation_id DESC LIMIT 1",
            (session_model,),
        ).fetchone()
        assert session_row is not None
        assert session_row["limit_kind"] == "session"
        session_resets_at = datetime.fromisoformat(session_row["resets_at"])
        assert session_resets_at == FIXTURE_SESSION_RESETS_AT
        _assert_session_horizon(session_resets_at)

        # The pre-existing weekly-Fable row's OWN slot (model='fable')
        # is untouched -- the session write landed in its own slot, it
        # never became the newest row of the weekly-Fable slot.
        fable_row = database.execute(
            "SELECT state, resets_at, limit_kind FROM profile_capacity_observations "
            "WHERE profile_alias = 'max-a' AND model = 'fable' "
            "ORDER BY observation_id DESC LIMIT 1"
        ).fetchone()
        assert fable_row["state"] == "capped"
        assert fable_row["limit_kind"] == "fable"
        assert datetime.fromisoformat(fable_row["resets_at"]) == weekly_reset

        def _assert_refused_on_weekly_cap(now_value: datetime) -> None:
            # A brand-new ProfilePool/ProfileCapacityEvidence pair, read
            # fresh from the database -- never the watchdog's own pool
            # -- so this proves durable state, not in-memory caching.
            fresh_pool = ProfilePool(
                registry,
                now=lambda: now_value,
                capacity_evidence=ProfileCapacityEvidence(database),
            )
            refusal_text = fresh_pool.durable_cap_refusal("max-a", now_value)
            assert refusal_text is not None
            assert "fable-capped until" in refusal_text
            # INFRA-510: the account switch no longer judges destinations
            # on the Fable family (all-models meters only), so only the
            # pool's refusal is asserted here.

        # Immediately after the tick: both the session and weekly caps
        # are live -- the weekly cap alone already refuses.
        _assert_refused_on_weekly_cap(NOW)

        # Advance PAST ONLY the session reset: the weekly cap still has
        # five days left, so admission stays refused on it, unaffected
        # by the session dimension's own, unrelated expiry.
        _assert_refused_on_weekly_cap(session_resets_at + timedelta(minutes=5))

    @pytest.mark.asyncio
    async def test_session_cap_and_its_expiry_never_clear_monthly_spend_cap(
        self,
        database: Database,
        registry: ProfileRegistry,
        bindings: CmuxSurfaceBindings,
        cell_service: ProjectCellService,
    ) -> None:
        _seed_seat(database)
        _seed_control_delivery(
            database,
            event_id="evt-session-over-monthly",
            operation_id="b" * 32,
            published_at=PAST_PUBLISHED_AT,
        )
        _seed_capacity_observation(
            database,
            "max-a",
            state="capped",
            observed_at=NOW - timedelta(hours=1),
            resets_at=None,
            limit_kind="monthly_spend",
        )
        _seed_capacity_observation(
            database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
        )
        credential_store = FakeCredentialStore(
            {
                registry.get("max-a").config_dir: _seat_credential(),
                registry.get("max-b").config_dir: _dest_credential(),
            }
        )
        barrier = _succeeding_barrier(
            registry.get("max-a").config_dir, registry.get("max-b").config_dir
        )
        screen = (
            Path(__file__).parent
            / "fixtures/watchdog/session-limit-with-agent-footer.txt"
        ).read_text()
        port = FakePort(screen=screen, alive=True)
        watchdog = _make_watchdog(
            database,
            registry,
            bindings=bindings,
            port=port,
            cells=cell_service,
            credential_store=credential_store,
            barrier=barrier,
        )

        result = await watchdog.tick()
        assert result == (correlation_id_for_channel_event("evt-session-over-monthly"),)

        session_model = capacity_model_for_limit_kind("fable", "session")
        session_row = database.execute(
            "SELECT state, resets_at, limit_kind FROM profile_capacity_observations "
            "WHERE profile_alias = 'max-a' AND model = ? "
            "ORDER BY observation_id DESC LIMIT 1",
            (session_model,),
        ).fetchone()
        assert session_row is not None
        assert session_row["limit_kind"] == "session"
        session_resets_at = datetime.fromisoformat(session_row["resets_at"])
        assert session_resets_at == FIXTURE_SESSION_RESETS_AT
        _assert_session_horizon(session_resets_at)

        # The horizonless monthly-spend row is untouched: still capped,
        # still no resets_at, still its own limit_kind -- the newer
        # session row (a later observation_id) never became its slot's
        # newest row, because it was never written to that slot.
        monthly_row = database.execute(
            "SELECT state, resets_at, limit_kind FROM profile_capacity_observations "
            "WHERE profile_alias = 'max-a' AND model = 'fable' "
            "ORDER BY observation_id DESC LIMIT 1"
        ).fetchone()
        assert monthly_row["state"] == "capped"
        assert monthly_row["resets_at"] is None
        assert monthly_row["limit_kind"] == "monthly_spend"

        def _assert_refused_on_monthly_spend(now_value: datetime) -> None:
            fresh_pool = ProfilePool(
                registry,
                now=lambda: now_value,
                capacity_evidence=ProfileCapacityEvidence(database),
            )
            refusal_text = fresh_pool.durable_cap_refusal("max-a", now_value)
            assert refusal_text is not None
            assert "monthly-spend capped" in refusal_text
            # INFRA-510 (Merger 11276617 P3): the account switch's own
            # destination admission still refuses a live monthly-spend
            # cap -- it is not one of the all-models usage meters.
            account_switch = watchdog._account_switch
            account_switch._now = lambda: now_value  # type: ignore[method-assign]
            with pytest.raises(AccountSwitchRefused) as switch_refusal:
                account_switch._check_destination_admissible("max-b", "max-a")
            assert switch_refusal.value.reason == "destination_capped"
            assert "monthly-spend capped" in str(switch_refusal.value)

        # Immediately after the tick, and again once the session cap's
        # OWN horizon has passed: the horizonless monthly-spend cap
        # never had a horizon to begin with, so neither the session
        # observation's arrival nor its own expiry ever clears it --
        # only a newer authoritative 'available' observation on the
        # monthly-spend family's own slot could.
        _assert_refused_on_monthly_spend(NOW)
        _assert_refused_on_monthly_spend(session_resets_at + timedelta(minutes=5))


# --------------------------------------------------------------------------
# 4. fable weekly text -> fable kind with parsed reset
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fable_limit_records_parsed_reset(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-4",
        operation_id="4" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=FABLE_SCREEN)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    result = await watchdog.tick()
    assert result == (correlation_id_for_channel_event("evt-4"),)
    row = database.execute(
        "SELECT resets_at, limit_kind FROM profile_capacity_observations "
        "WHERE profile_alias = 'max-a' AND source = 'provider_limit' "
        "ORDER BY observation_id DESC LIMIT 1"
    ).fetchone()
    assert row is not None
    assert row["limit_kind"] == "fable"
    assert row["resets_at"] is not None
    # The parsed reset is 3pm Los Angeles time on the observed day (or
    # the next day, if already past) -- never the fallback 7-day cap.
    resets_at = datetime.fromisoformat(row["resets_at"])
    assert resets_at - NOW < timedelta(days=1)


# --------------------------------------------------------------------------
# 4b. INFRA-382 packet 1 correction: the native session footer's
#     currentness proof, integrated with the structural parser, through
#     the real ResponseWatchdog.tick entry point.
# --------------------------------------------------------------------------

_FOOTER_RULE = "─" * 20


def _footer_block(clock: str = "1:50pm") -> str:
    return (
        f"{_FOOTER_RULE}\n"
        "❯ \n"  # noqa: RUF001
        f"{_FOOTER_RULE}\n"
        f"⚠ Usage limit reached · continuing automatically at {clock} · esc to cancel\n"
        "⚠ /usage-credits to continue now\n"
    )


def _native_session_line(clock: str = "1:50pm", zone: str = "America/Chicago") -> str:
    return f"  ⎿  You've hit your session limit · resets {clock} ({zone})\n"


async def _tick_and_assert_uncertain_zero_effects(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    *,
    screen: str,
    event_id: str,
) -> None:
    """Shared assertion for every P1/P3 fail-closed scenario below: one
    operator decision, zero capacity/switch/nudge effects, and a
    terminal second tick that raises no duplicate decision -- the
    contract's own "existing uncertain/operator-decision path with
    zero capacity observation" for every one of these."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id=event_id,
        operation_id=event_id.ljust(32, "0"),
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=screen)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    result = await watchdog.tick()
    assert result == (correlation_id_for_channel_event(event_id),)
    assert _operator_decision_count(database) == 1
    assert _capacity_observation_count(database, profile_alias="max-a") == 0

    result = await watchdog.tick()
    assert result == ()
    assert _operator_decision_count(database) == 1
    assert _capacity_observation_count(database, profile_alias="max-a") == 0

    # Restart recovery: a fresh watchdog instance over the same
    # database never repeats or converts this into a new decision.
    watchdog_after_restart = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=FakePort(screen=screen),
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    result = await watchdog_after_restart.tick()
    assert result == ()
    assert _operator_decision_count(database) == 1
    assert _capacity_observation_count(database, profile_alias="max-a") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prefix",
    [
        "❯ Please inspect this pasted terminal screen:\n",  # noqa: RUF001
        "⏺ Here is the captured terminal footer:\n",
    ],
)
async def test_watchdog_refuses_a_session_footer_wrapped_in_an_open_quotation(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    prefix: str,
) -> None:
    await _tick_and_assert_uncertain_zero_effects(
        database,
        registry,
        bindings,
        cell_service,
        screen=prefix + _footer_block(),
        event_id="evt-p1a",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "newer_work",
    [
        "⏺ Continued after reset; actively working now.\n",
        "Build completed successfully.\n",
    ],
)
async def test_watchdog_treats_a_superseded_session_footer_as_historical(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    newer_work: str,
) -> None:
    await _tick_and_assert_uncertain_zero_effects(
        database,
        registry,
        bindings,
        cell_service,
        screen=_native_session_line() + "\n" + _footer_block() + "\n" + newer_work,
        event_id="evt-p1b",
    )


@pytest.mark.asyncio
async def test_watchdog_refuses_a_session_footer_with_conflicting_reset_clock(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    screen = (
        _native_session_line(clock="2:50pm") + "\n" + _footer_block(clock="1:50pm")
    )
    await _tick_and_assert_uncertain_zero_effects(
        database,
        registry,
        bindings,
        cell_service,
        screen=screen,
        event_id="evt-p1c",
    )


@pytest.mark.asyncio
async def test_watchdog_records_the_newest_fable_outcome_before_a_session_footer(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """P1 family precedence through the real entry point: a newer Fable
    outcome before the footer wins outright over the session family."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-p1d",
        operation_id="p1d".ljust(32, "0"),
        published_at=PAST_PUBLISHED_AT,
    )
    screen = (
        _native_session_line()
        + "\n"
        + "You've reached your Fable limit.\n\n"
        + _footer_block()
    )
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=FakePort(screen=screen),
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    result = await watchdog.tick()
    assert result == (correlation_id_for_channel_event("evt-p1d"),)
    row = database.execute(
        "SELECT resets_at, limit_kind FROM profile_capacity_observations "
        "WHERE profile_alias = 'max-a' AND source = 'provider_limit' "
        "ORDER BY observation_id DESC LIMIT 1"
    ).fetchone()
    assert row is not None
    assert row["limit_kind"] == "fable"
    # No exact reset in the text: the horizonless generic-Fable fallback
    # applies, never the session family's own (absent) reset.
    resets_at = datetime.fromisoformat(row["resets_at"])
    assert resets_at - NOW < timedelta(days=8)
    assert resets_at - NOW > timedelta(days=6)
    assert _capacity_observation_count(database, profile_alias="max-a") == 1


@pytest.mark.asyncio
async def test_watchdog_records_the_newest_monthly_spend_outcome_before_a_footer(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """P1 family precedence, the horizonless family: a newer monthly-
    spend outcome before the footer wins outright and stays
    horizonless -- its own text names a session-reset clock that must
    never be mistaken for a monthly-spend reset (there is none)."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-p1e",
        operation_id="p1e".ljust(32, "0"),
        published_at=PAST_PUBLISHED_AT,
    )
    screen = (
        _native_session_line() + "\n" + MONTHLY_SPEND_SCREEN + "\n\n" + _footer_block()
    )
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=FakePort(screen=screen),
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    result = await watchdog.tick()
    assert result == (correlation_id_for_channel_event("evt-p1e"),)
    row = database.execute(
        "SELECT resets_at, limit_kind FROM profile_capacity_observations "
        "WHERE profile_alias = 'max-a' AND source = 'provider_limit' "
        "ORDER BY observation_id DESC LIMIT 1"
    ).fetchone()
    assert row is not None
    assert row["limit_kind"] == "monthly_spend"
    assert row["resets_at"] is None
    assert _capacity_observation_count(database, profile_alias="max-a") == 1


@pytest.mark.asyncio
async def test_watchdog_selects_the_current_footer_over_a_historical_one(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """P1: a historical footer followed by a genuinely current one
    records the CURRENT footer's own cross-validated reset, never the
    earlier one -- through the real entry point."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-p1f",
        operation_id="p1f".ljust(32, "0"),
        published_at=PAST_PUBLISHED_AT,
    )
    # Both clocks sit inside SESSION_WINDOW_MAX of NOW (7:00am
    # America/Chicago), so the recorded horizon is the footer's own
    # quoted reset, not the clamp -- which is what makes "the CURRENT
    # footer's reset" observable at all.
    screen = (
        _native_session_line(clock="9:50am")
        + "\n"
        + _footer_block(clock="9:50am")
        + "\n⏺ Continued after reset; actively working now.\n\n"
        + _native_session_line(clock="10:50am")
        + "\n"
        + _footer_block(clock="10:50am")
    )
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=FakePort(screen=screen),
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    result = await watchdog.tick()
    assert result == (correlation_id_for_channel_event("evt-p1f"),)
    row = database.execute(
        "SELECT resets_at, limit_kind FROM profile_capacity_observations "
        "WHERE profile_alias = 'max-a' AND source = 'provider_limit' "
        "ORDER BY observation_id DESC LIMIT 1"
    ).fetchone()
    assert row is not None
    assert row["limit_kind"] == "session"
    # 10:50am America/Chicago (CDT, UTC-5) on the observed day.
    assert datetime.fromisoformat(row["resets_at"]) == NOW.replace(hour=15, minute=50)
    _assert_session_horizon(datetime.fromisoformat(row["resets_at"]))
    assert _capacity_observation_count(database, profile_alias="max-a") == 1


# --------------------------------------------------------------------------
# 4b2. INFRA-382 correction 423324f1 packet 1: ONE shared quote/fence/
#      current-tail proof, and a native marker is never an unconditional
#      quotation closer -- through the real entry point.
# --------------------------------------------------------------------------


def _fixture_pre_footer_text() -> str:
    """The COMPLETE committed fixture's OWN real content strictly
    before its fixed five-line native footer -- see the identical
    helper and rationale in ``tests/test_seat_capacity.py``."""

    fixture = (
        Path(__file__).parent
        / "fixtures/watchdog/session-limit-with-agent-footer.txt"
    ).read_text()
    lines = fixture.splitlines(keepends=True)
    for index, raw in enumerate(lines):
        stripped = raw.strip()
        if len(stripped) >= 10 and set(stripped) == {"─"}:
            return "".join(lines[:index])
    raise AssertionError("fixture footer rule not found")  # pragma: no cover


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prefix",
    [
        "❯ Please inspect this pasted terminal screen:\n",  # noqa: RUF001
        "⏺ Here is the captured terminal footer:\n",
    ],
)
async def test_watchdog_refuses_a_wrapped_footer_with_real_evidence_present(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    prefix: str,
) -> None:
    """P1: unlike ``prefix + _footer_block()`` alone, a genuine native
    session outcome sits right before the wrapped footer here -- still
    refused, never let through by an unconditional native-marker
    close."""

    await _tick_and_assert_uncertain_zero_effects(
        database,
        registry,
        bindings,
        cell_service,
        screen=prefix + _native_session_line() + _footer_block(),
        event_id="evt-p1g",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prefix",
    [
        "❯ Please inspect this pasted terminal screen:\n",  # noqa: RUF001
        "⏺ Here is the captured terminal footer:\n",
    ],
)
async def test_watchdog_refuses_the_complete_fixtures_footer_when_wrapped(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    prefix: str,
) -> None:
    """P1, the strongest form: the COMPLETE committed fixture's own
    rich, already-resolved pre-footer history precedes a FRESH footer
    wrapped in an open draft/explanation -- refused, never a fall-
    through to the real history's own (now historical) outcome."""

    await _tick_and_assert_uncertain_zero_effects(
        database,
        registry,
        bindings,
        cell_service,
        screen=_fixture_pre_footer_text() + prefix + _footer_block(),
        event_id="evt-p1h",
    )


def _complete_fixture_text() -> str:
    """The COMPLETE committed fixture, byte-identical and unmodified,
    footer and all -- see the identical helper and rationale in
    ``tests/test_seat_capacity.py``."""

    return (
        Path(__file__).parent
        / "fixtures/watchdog/session-limit-with-agent-footer.txt"
    ).read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prefix",
    [
        "❯ Please inspect this pasted terminal screen:\n",  # noqa: RUF001
        "⏺ Here is the captured terminal footer:\n",
    ],
)
async def test_watchdog_refuses_when_prefixed_onto_the_complete_fixture(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    prefix: str,
) -> None:
    """P1 follow-up (top-lock rule): the previously-unsolved caveat --
    an open draft/explanation prepended BEFORE the COMPLETE, byte-
    identical, unmodified fixture (its own footer, internal native
    markers, and real submitted-prompt/reply pair all in place) -- now
    refuses through the real entry point, never leaking the fixture's
    own (real) session outcome through the wrapper."""

    await _tick_and_assert_uncertain_zero_effects(
        database,
        registry,
        bindings,
        cell_service,
        screen=prefix + _complete_fixture_text(),
        event_id="evt-p1k",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "quoted_literal",
    [
        "You've reached your Fable limit.",
        "You've hit your monthly spend limit · your session limit resets "
        "4:00pm (America/Chicago)",
    ],
)
async def test_watchdog_quoted_family_literal_never_wins_over_real_outcome(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    quoted_literal: str,
) -> None:
    """P1: a real native session outcome, an assistant's open quotation
    of a monthly-spend or Fable literal, a genuine native status line,
    then the current footer -- the quoted family never wins; the real
    (earlier) session outcome is recorded instead."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-p1i",
        operation_id="p1i".ljust(32, "0"),
        published_at=PAST_PUBLISHED_AT,
    )
    screen = (
        _native_session_line(clock="9:50am")
        + "\n"
        + "⏺ Here is the pasted output for context:\n"
        + quoted_literal
        + "\n\n"
        + "✻ Cooked for 1s · done 12:32 PM · 4 shells still running\n"
        + "\n"
        + _footer_block(clock="9:50am")
    )
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=FakePort(screen=screen),
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    result = await watchdog.tick()
    assert result == (correlation_id_for_channel_event("evt-p1i"),)
    row = database.execute(
        "SELECT resets_at, limit_kind FROM profile_capacity_observations "
        "WHERE profile_alias = 'max-a' AND source = 'provider_limit' "
        "ORDER BY observation_id DESC LIMIT 1"
    ).fetchone()
    assert row is not None
    assert row["limit_kind"] == "session"
    assert datetime.fromisoformat(row["resets_at"]) == NOW.replace(hour=14, minute=50)
    _assert_session_horizon(datetime.fromisoformat(row["resets_at"]))
    assert _capacity_observation_count(database, profile_alias="max-a") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "single_token_reply",
    [
        "⏺ Done\n",
        "⏺ Rebased\n",
    ],
)
async def test_watchdog_single_token_assistant_reply_never_mistaken_for_branch(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    single_token_reply: str,
) -> None:
    """P1: a single-token assistant reply shares the branch indicator's
    own glyph and shape, but never its fixed position (directly after
    the bypass-permission line) -- with no bypass line preceding it,
    it is newer work, making the footer historical."""

    await _tick_and_assert_uncertain_zero_effects(
        database,
        registry,
        bindings,
        cell_service,
        screen=_native_session_line() + "\n" + _footer_block() + single_token_reply,
        event_id="evt-p1j",
    )


# --------------------------------------------------------------------------
# 4c. INFRA-382-on-402: the ONE session horizon policy through the real
#     ResponseWatchdog.tick entry point. INFRA-382 packets 3/4 solved
#     the stale-banner bug (an elapsed session clock rolling forward to
#     "tomorrow" -- a false ~22h50m cap) by failing closed to
#     ``uncertain``; INFRA-402 solves the SAME bug by bounding the
#     horizon to the session window, so every case below stays a
#     recorded limit with a horizon at most one session window away and
#     files no operator decision.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_watchdog_session_cap_immediately_before_reset_records_exact_horizon(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """P3: a session clock genuinely still ahead of ``now`` -- one
    minute before its own reset -- records the exact UTC horizon and
    proceeds through the ordinary limit flow, never a fallback."""

    my_now = datetime(2026, 9, 17, 18, 49, tzinfo=UTC)  # 1:49pm America/Chicago
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-p3a",
        operation_id="p3a".ljust(32, "0"),
        published_at=my_now - timedelta(seconds=DEADLINE_SECONDS + 30),
    )
    screen = "You've hit your session limit · resets 1:50pm (America/Chicago)"
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=FakePort(screen=screen),
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
        now=lambda: my_now,
    )
    result = await watchdog.tick()
    assert result == (correlation_id_for_channel_event("evt-p3a"),)
    row = database.execute(
        "SELECT resets_at, limit_kind FROM profile_capacity_observations "
        "WHERE profile_alias = 'max-a' AND source = 'provider_limit' "
        "ORDER BY observation_id DESC LIMIT 1"
    ).fetchone()
    assert row is not None
    assert row["limit_kind"] == "session"
    assert datetime.fromisoformat(row["resets_at"]) == datetime(
        2026, 9, 17, 18, 50, tzinfo=UTC
    )
    _assert_session_horizon(datetime.fromisoformat(row["resets_at"]), now=my_now)
    assert _capacity_observation_count(database, profile_alias="max-a") == 1
    assert _operator_decision_count(database) == 0


async def _tick_and_assert_clamped_session_cap(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    *,
    screen: str,
    event_id: str,
    my_now: datetime,
) -> None:
    """Shared assertion for every session banner whose quoted reset is
    stale (outside the session window): ONE capacity observation on the flat
    ``SESSION_CAP_FALLBACK`` hour (never a next-day or weekly horizon),
    no operator decision at all, and a replay-safe second tick."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id=event_id,
        operation_id=event_id.replace("-", "").ljust(32, "0")[:32],
        published_at=my_now - timedelta(seconds=DEADLINE_SECONDS + 30),
    )
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=FakePort(screen=screen),
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
        now=lambda: my_now,
    )
    result = await watchdog.tick()
    assert result == (correlation_id_for_channel_event(event_id),)
    row = database.execute(
        "SELECT resets_at, limit_kind FROM profile_capacity_observations "
        "WHERE profile_alias = 'max-a' AND source = 'provider_limit' "
        "ORDER BY observation_id DESC LIMIT 1"
    ).fetchone()
    assert row is not None
    assert row["limit_kind"] == "session"
    recorded = datetime.fromisoformat(row["resets_at"])
    assert recorded == my_now + SESSION_CAP_FALLBACK
    _assert_session_horizon(recorded, now=my_now)
    assert _capacity_observation_count(database, profile_alias="max-a") == 1
    assert _operator_decision_count(database) == 0

    # Replay: the second tick moves the flow on (switch/capacity_wait),
    # and never writes a second, later-dated capacity observation.
    await watchdog.tick()
    assert _capacity_observation_count(database, profile_alias="max-a") == 1
    assert _operator_decision_count(database) == 0


@pytest.mark.asyncio
async def test_watchdog_session_cap_immediately_after_reset_clamps_to_one_hour(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """The bug INFRA-382 packet 3 found, under INFRA-402's policy: a
    session clock one minute PAST its own reset re-reads as "tomorrow"
    (the false ~24h cap), which is outside the session window, so the
    cap is recorded on the flat hour instead. The banner is still a
    limit -- no operator decision, no lost tick."""

    await _tick_and_assert_clamped_session_cap(
        database,
        registry,
        bindings,
        cell_service,
        screen="You've hit your session limit · resets 1:50pm (America/Chicago)",
        event_id="evt-p3b",
        # 1:51pm America/Chicago, one minute past the quoted reset.
        my_now=datetime(2026, 9, 17, 18, 51, tzinfo=UTC),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "my_now",
    [
        datetime(2026, 9, 17, 17, 6, tzinfo=UTC),  # 12:06pm America/Chicago
        datetime(2026, 9, 17, 18, 0, tzinfo=UTC),  # 1:00pm America/Chicago
        datetime(2026, 9, 17, 23, 0, tzinfo=UTC),  # 6:00pm America/Chicago
    ],
)
async def test_watchdog_session_cap_stale_daytime_clock_clamps_to_one_hour(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    my_now: datetime,
) -> None:
    """P4's case: a stale DAYTIME clock (12:06pm, 1pm, 6pm) read against
    a quoted "resets 12:05am" re-reads as 12:05am TOMORROW -- ~11 to
    ~18 hours away, far outside any session window -- so it takes the
    flat hour, never that false "tomorrow" cap."""

    await _tick_and_assert_clamped_session_cap(
        database,
        registry,
        bindings,
        cell_service,
        screen="You've hit your session limit · resets 12:05am (America/Chicago)",
        event_id="evt-p4a",
        my_now=my_now,
    )


@pytest.mark.asyncio
async def test_watchdog_session_cap_future_reset_across_local_midnight(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """P3: a legitimate midnight-rollover reading -- 11:57pm America/
    Chicago, an 8-minute-away reset quoted as 12:05am -- still resolves
    to its exact UTC horizon on the FOLLOWING local date, not refused
    as "elapsed"."""

    my_now = datetime(2026, 9, 18, 4, 57, tzinfo=UTC)  # 11:57pm Chicago, Sept 17
    screen = "You've hit your session limit · resets 12:05am (America/Chicago)"
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-p3c",
        operation_id="p3c".ljust(32, "0"),
        published_at=my_now - timedelta(seconds=DEADLINE_SECONDS + 30),
    )
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=FakePort(screen=screen),
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
        now=lambda: my_now,
    )
    result = await watchdog.tick()
    assert result == (correlation_id_for_channel_event("evt-p3c"),)
    row = database.execute(
        "SELECT resets_at, limit_kind FROM profile_capacity_observations "
        "WHERE profile_alias = 'max-a' AND source = 'provider_limit' "
        "ORDER BY observation_id DESC LIMIT 1"
    ).fetchone()
    assert row is not None
    assert row["limit_kind"] == "session"
    assert datetime.fromisoformat(row["resets_at"]) == datetime(
        2026, 9, 18, 5, 5, tzinfo=UTC
    )
    _assert_session_horizon(datetime.fromisoformat(row["resets_at"]), now=my_now)
    assert _operator_decision_count(database) == 0


@pytest.mark.asyncio
async def test_watchdog_session_cap_unknown_zone_is_uncertain(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """A zone ``zoneinfo`` cannot resolve quotes no usable instant. The
    banner classifies as a session limit, but INFRA-382's acceptance is
    that a missing reset does not rotate: one operator decision, no
    capacity row, no switch."""

    await _tick_and_assert_uncertain_zero_effects(
        database,
        registry,
        bindings,
        cell_service,
        screen="You've hit your session limit · resets 1:50pm (Mars/Olympus)",
        event_id="evt-p3d",
    )
    assert _count_events(database, event_type="account_switch.begun") == 0
    assert (
        _count_events(database, event_type="response_watchdog.switch_intended") == 0
    )


# --------------------------------------------------------------------------
# 5. unrelated/quoted output -> uncertain, one operator decision, no
#    switch, no observation
# --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("screen", [UNRELATED_SCREEN, QUOTED_SCREEN])
async def test_unclear_pane_output_raises_operator_decision_once(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    screen: str,
) -> None:
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-5",
        operation_id="5" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=screen)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    result = await watchdog.tick()
    assert result == (correlation_id_for_channel_event("evt-5"),)
    assert _operator_decision_count(database) == 1
    assert _capacity_observation_count(database, profile_alias="max-a") == 0

    # A second tick is terminal: no second operator decision.
    result = await watchdog.tick()
    assert result == ()
    assert _operator_decision_count(database) == 1


# --------------------------------------------------------------------------
# 6. restart recovery: a second instance re-running tick never repeats
#    an inspection, a switch, or a nudge
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restart_recovery_never_repeats_a_completed_delivery(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-6",
        operation_id="6" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    credential_store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    barrier = _succeeding_barrier(
        registry.get("max-a").config_dir, registry.get("max-b").config_dir
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    first = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=credential_store,
        barrier=barrier,
    )
    for _ in range(3):
        await first.tick()
    assert len(port.envelopes) == 1
    before = _all_event_count(database)

    # A brand-new instance over the SAME database, standing in for a
    # daemon restart.
    second = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=credential_store,
        barrier=barrier,
    )
    result = await second.tick()
    assert result == ()
    assert _all_event_count(database) == before
    assert len(port.envelopes) == 1


# --------------------------------------------------------------------------
# 7. late ack after inspection but before nudge -> no nudge
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_late_ack_before_nudge_refuses_the_nudge(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    operation_id = "7" * 32
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-7",
        operation_id=operation_id,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    credential_store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    barrier = _succeeding_barrier(
        registry.get("max-a").config_dir, registry.get("max-b").config_dir
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=credential_store,
        barrier=barrier,
    )
    await watchdog.tick()  # -> limit
    await watchdog.tick()  # -> switched

    # The lead acknowledges the control operation through its own
    # ordinary path before the watchdog's next tick reaches the nudge.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE control_operations SET state = 'acknowledged', "
            "acknowledged_at = ? WHERE operation_id = ?",
            (NOW.isoformat(), operation_id),
        )

    before = _all_event_count(database)
    result = await watchdog.tick()
    assert result == ()
    assert port.envelopes == []
    assert _all_event_count(database) == before


# --------------------------------------------------------------------------
# 8. no eligible destination -> capacity_wait, delivery stays unacked,
#    no operator-owned rows mutated
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_eligible_destination_persists_capacity_wait(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-8",
        operation_id="8" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    # No capacity evidence at all for max-b/max-c/max-d: every
    # candidate refuses "no current fable capacity evidence".
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    await watchdog.tick()  # -> limit
    operator_before = _operator_decision_count(database)
    result = await watchdog.tick()  # -> capacity_wait
    assert result == (correlation_id_for_channel_event("evt-8"),)
    assert _channel_event_state(database, "evt-8") == "published"
    assert _operator_decision_count(database) == operator_before

    payload_row = database.execute(
        "SELECT payload_json FROM events WHERE aggregate_type = "
        "'response_watchdog' ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    import json as _json

    assert _json.loads(payload_row["payload_json"])["outcome"] == "capacity_wait"

    # Not yet due for re-evaluation (the clock never advanced): a
    # further tick writes nothing more.
    before = _all_event_count(database)
    result = await watchdog.tick()
    assert result == ()
    assert _all_event_count(database) == before


# --------------------------------------------------------------------------
# 8b. capacity_wait re-evaluated before its next deadline -> zero writes
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_capacity_wait_reevaluated_before_deadline_is_zero_write(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-8b",
        operation_id="b" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    clock = Clock(NOW)
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
        capacity_wait_seconds=DEADLINE_SECONDS,
        now=clock,
    )
    await watchdog.tick()  # -> limit
    result = await watchdog.tick()  # -> capacity_wait (no destination at all)
    assert result == (correlation_id_for_channel_event("evt-8b"),)

    # Still well short of the capacity_wait deadline: zero writes, and
    # the destination search is not even re-run (nothing to observe
    # either way, but the point is the gate gets there first).
    clock.advance(DEADLINE_SECONDS / 2)
    before = _all_event_count(database)
    result = await watchdog.tick()
    assert result == ()
    assert _all_event_count(database) == before


# --------------------------------------------------------------------------
# 8c. capacity_wait recovers once a destination gains capacity: one
#     switch, one nudge, zero duplicate rows
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_capacity_wait_recovers_once_a_destination_gains_capacity(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    operation_id = "c" * 32
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-8c",
        operation_id=operation_id,
        published_at=PAST_PUBLISHED_AT,
    )
    clock = Clock(NOW)
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    # Seeded from the start: an eligible destination's credentials are
    # never why no destination is found here (no capacity observation
    # exists for max-b/max-c/max-d yet) -- only capacity evidence is
    # what changes below.
    credential_store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    barrier = _succeeding_barrier(
        registry.get("max-a").config_dir, registry.get("max-b").config_dir
    )
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=credential_store,
        barrier=barrier,
        capacity_wait_seconds=DEADLINE_SECONDS,
        now=clock,
    )
    await watchdog.tick()  # -> limit
    result = await watchdog.tick()  # -> capacity_wait: no destination yet
    assert result == (correlation_id_for_channel_event("evt-8c"),)
    capacity_wait_events_before = database.execute(
        "SELECT count(*) FROM events WHERE aggregate_type = "
        "'response_watchdog' AND json_extract(payload_json, '$.outcome') "
        "= 'capacity_wait'"
    ).fetchone()[0]
    assert capacity_wait_events_before == 1

    # Not yet due: re-evaluating early is still a zero-write no-op, even
    # though a destination could in principle already be picked.
    clock.advance(DEADLINE_SECONDS / 2)
    before = _all_event_count(database)
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before

    # A destination now gains capacity, and enough time passes for the
    # capacity_wait backoff to be due again.
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=clock.value
    )
    clock.advance(DEADLINE_SECONDS / 2 + 1)

    result = await watchdog.tick()  # destination search only -> switched
    assert result == (correlation_id_for_channel_event("evt-8c"),)
    result = await watchdog.tick()  # -> retry_nudged
    assert result == (correlation_id_for_channel_event("evt-8c"),)
    assert len(port.envelopes) == 1

    # No screen re-read, no duplicate capacity observation, exactly one
    # switched/one retry_nudged/no more than the original capacity_wait
    # rows -- the destination search never re-classifies the pane.
    assert port.screen_reads == 1
    assert _capacity_observation_count(database, profile_alias="max-a") == 1
    import json as _json

    outcomes = [
        _json.loads(row["payload_json"])["outcome"]
        for row in database.execute(
            "SELECT payload_json FROM events WHERE aggregate_type = "
            "'response_watchdog' ORDER BY sequence"
        ).fetchall()
    ]
    assert outcomes == [
        "limit",
        "capacity_wait",
        "switch_intended",
        "switched",
        "nudge_intended",
        "retry_nudged",
    ]

    # Terminal now: a further tick writes nothing more.
    before = _all_event_count(database)
    result = await watchdog.tick()
    assert result == ()
    assert _all_event_count(database) == before


# --------------------------------------------------------------------------
# 8d. INFRA-382 correction 423324f1 packet 5: a valid session-limit
#     footer with no distinct admitted switch destination -- advancing
#     past BOTH the session's own resets_at horizon AND the
#     capacity_wait backoff deadline still routes the next due tick to
#     _attempt_switch alone (eligible_switch_destinations never admits
#     the source alias itself). This pins the CURRENT lifecycle: one
#     more bounded capacity_wait, zero envelopes/nudges, no switch
#     intent -- the outstanding packet is NOT nudged on the source's
#     own reset by the watchdog. See docs/operations/provider-caps.md.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_cap_with_no_destination_keeps_recording_capacity_wait(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-8d",
        operation_id="d" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    clock = Clock(NOW)
    # No capacity evidence at all for max-b/max-c/max-d: every candidate
    # refuses "no current fable capacity evidence" -- there is no
    # distinct admitted destination, exactly section 8's setup, now
    # under a real session-limit footer instead of a monthly-spend cap.
    screen = (
        Path(__file__).parent
        / "fixtures/watchdog/session-limit-with-agent-footer.txt"
    ).read_text()
    port = FakePort(screen=screen, alive=True)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
        capacity_wait_seconds=DEADLINE_SECONDS,
        now=clock,
    )

    result = await watchdog.tick()  # -> limit
    assert result == (correlation_id_for_channel_event("evt-8d"),)
    row = database.execute(
        "SELECT resets_at, limit_kind FROM profile_capacity_observations "
        "WHERE profile_alias = 'max-a' AND source = 'provider_limit' "
        "ORDER BY observation_id DESC LIMIT 1"
    ).fetchone()
    assert row is not None
    assert row["limit_kind"] == "session"
    session_resets_at = datetime.fromisoformat(row["resets_at"])
    assert session_resets_at == FIXTURE_SESSION_RESETS_AT
    _assert_session_horizon(session_resets_at)

    result = await watchdog.tick()  # -> capacity_wait: no distinct destination
    assert result == (correlation_id_for_channel_event("evt-8d"),)

    import json as _json

    def _outcomes() -> list[str]:
        return [
            _json.loads(r["payload_json"])["outcome"]
            for r in database.execute(
                "SELECT payload_json FROM events WHERE aggregate_type = "
                "'response_watchdog' ORDER BY sequence"
            ).fetchall()
        ]

    assert _outcomes() == ["limit", "capacity_wait"]

    # Advance past BOTH the session's own resets_at horizon and the
    # capacity_wait backoff deadline in one step.
    clock.value = session_resets_at + timedelta(minutes=5)
    before = _all_event_count(database)
    result = await watchdog.tick()
    assert result == (correlation_id_for_channel_event("evt-8d"),)
    assert _all_event_count(database) == before + 1

    # The exact implemented outcome: a SECOND capacity_wait, never a
    # nudge and never a switch intent -- the session's own reset
    # passing is not, by itself, a recovery path the watchdog acts on
    # when no distinct account has capacity.
    assert _outcomes() == ["limit", "capacity_wait", "capacity_wait"]
    assert port.envelopes == []
    assert _channel_event_state(database, "evt-8d") == "published"

    # Screen was read exactly once across the whole flow: the second
    # capacity_wait comes from re-running the destination search alone,
    # never a second pane classification.
    assert port.screen_reads == 1


# --------------------------------------------------------------------------
# 9. open switch already on the cell -> tick waits with zero writes
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_open_switch_on_cell_waits_with_zero_writes(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    worker_generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-9",
        operation_id="9" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    await watchdog.tick()  # -> limit

    # An open switch already exists for this cell -- e.g. a crash-
    # interrupted attempt from an earlier tick -- but its destination
    # (max-c) carries no capacity evidence at all, so resuming it
    # refuses ``destination_capacity_unknown`` at ``verify_destination``'s
    # very first check: zero writes, by that phase's own construction.
    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type="account_switch.begun",
                aggregate_type="account_switch",
                aggregate_id="open-switch-1",
                payload={
                    "cell_id": CELL_ID,
                    "session_id": SESSION_ID,
                    "worker_generation": worker_generation,
                    "source_alias": "max-a",
                    "destination_alias": "max-c",
                    "nonce": "open-nonce",
                },
            ),
        )

    before = _all_event_count(database)
    result = await watchdog.tick()
    assert result == ()
    assert _all_event_count(database) == before


# --------------------------------------------------------------------------
# 10. the wiring factory composes from production types
# --------------------------------------------------------------------------


def test_build_response_watchdog_composes_production_types(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    tmp_path: Path,
) -> None:
    from hermes_orchestrator.account_switch import (
        AccountSwitch,
        ClaudeAuthStatusIdentity,
        ClaudeJsonUsageCache,
        SecurityCommandCredentialStore,
    )
    from hermes_orchestrator.cmux_surfaces import CmuxAdoptionBarrier

    port = FakePort()
    decisions = OperatorDecisions(database, now=lambda: NOW)
    accounts_path = tmp_path / "accounts.yaml"
    accounts_path.write_text(
        "accounts:\n"
        "  - alias: max-b\n"
        f"    config_dir: {tmp_path / '.claude-accounts' / 'max-b'}\n",
        encoding="utf-8",
    )
    watchdog = build_response_watchdog(
        database,
        bindings=bindings,
        port=port,
        registry=registry,
        cells=cell_service,
        operator_decisions=decisions,
        now=lambda: NOW,
        accounts_path=accounts_path,
    )
    assert isinstance(watchdog, ResponseWatchdog)
    assert isinstance(watchdog._account_switch, AccountSwitch)
    assert isinstance(watchdog._pool, ProfilePool)
    assert isinstance(watchdog._manual_intake, ManualIntakeSignal)
    assert watchdog._operator_decisions is decisions
    account_switch = watchdog._account_switch
    assert isinstance(account_switch._credential_store, SecurityCommandCredentialStore)
    assert isinstance(account_switch._account_identity, ClaudeAuthStatusIdentity)
    assert isinstance(account_switch._barrier, CmuxAdoptionBarrier)
    assert isinstance(account_switch._usage_cache, ClaudeJsonUsageCache)
    # INFRA-388: the canonical registry reaches the composed switch, and
    # the slice D login probe is the SAME barrier the switch uses.
    assert [a.alias for a in account_switch._accounts.accounts] == ["max-b"]
    assert account_switch._accounts.seats is registry
    assert isinstance(watchdog._login_probe, BarrierSeatLoginProbe)
    assert watchdog._login_probe.barrier is account_switch._barrier
    # Sol correction 71a462c7 packet 6: the default bounded probe
    # timeout reaches the composed watchdog untouched.
    assert (
        watchdog._login_probe_timeout_seconds
        == RESPONSE_WATCHDOG_LOGIN_PROBE_TIMEOUT_SECONDS
    )
    # No accounts file: an empty registry, still composed.
    absent = build_response_watchdog(
        database,
        bindings=bindings,
        port=port,
        registry=registry,
        cells=cell_service,
        accounts_path=tmp_path / "missing-accounts.yaml",
    )
    assert absent._account_switch._accounts.accounts == ()


# --------------------------------------------------------------------------
# Extra: no regression on AccountSwitch's own refusal typing when this
# module drives it (exercised indirectly above, asserted directly here).
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_attempt_switch_skips_a_candidate_that_refuses(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """max-b is capped (refuses); max-c has fresh available evidence
    and is chosen instead -- proving destination iteration continues
    past a typed refusal rather than stopping at the first candidate."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-skip",
        operation_id="a" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database,
        "max-b",
        state="capped",
        observed_at=NOW - timedelta(hours=1),
        resets_at=NOW + timedelta(days=1),
    )
    _seed_capacity_observation(
        database, "max-c", state="available", observed_at=NOW - timedelta(hours=1)
    )
    credential_store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-c").config_dir: _dest_credential(),
        }
    )
    barrier = _succeeding_barrier(
        registry.get("max-a").config_dir, registry.get("max-c").config_dir
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=credential_store,
        barrier=barrier,
    )
    await watchdog.tick()  # -> limit
    await watchdog.tick()  # -> switched (onto max-c, skipping capped max-b)
    payload_row = database.execute(
        "SELECT payload_json FROM events WHERE aggregate_type = "
        "'response_watchdog' ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    import json as _json

    payload = _json.loads(payload_row["payload_json"])
    assert payload["outcome"] == "switched"
    assert payload["destination_alias"] == "max-c"




# --------------------------------------------------------------------------
# Critique follow-up: every phase write is a compare-and-set, not merely
# an ack recheck -- two writers racing from the same "no prior events"
# snapshot must produce exactly one durable outcome, never two.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_race_record_limit_is_a_true_compare_and_set(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """Two callers that both read "no prior response_watchdog events"
    (``known_count=0``) and both try to record the SAME ``limit``
    outcome: only the first commits a capacity observation and an
    event; the second's compare-and-set catches the now-stale snapshot
    and writes nothing -- reproducing, then closing, the double-write
    the critique found (``_record_limit`` used to re-check only the
    semantic ack)."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-race-limit",
        operation_id="e" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    correlation_id = correlation_id_for_channel_event("evt-race-limit")
    call_kwargs = dict(
        correlation_id=correlation_id,
        event_id="evt-race-limit",
        kind=CONTROL_READY,
        packet_id="e" * 32,
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        published_at=PAST_PUBLISHED_AT,
        now=NOW,
        limit_kind="monthly_spend",
        detail="You've hit your monthly spend limit",
        resets_at=None,
        seat=_seat_snapshot_on(database, CELL_ID, SESSION_ID),
        known_count=0,
    )

    first = watchdog._record_limit(**call_kwargs)
    assert first == correlation_id
    second = watchdog._record_limit(**call_kwargs)
    assert second is None

    assert _capacity_observation_count(database, profile_alias="max-a") == 1
    limit_events = database.execute(
        "SELECT count(*) FROM events WHERE aggregate_type = "
        "'response_watchdog' AND json_extract(payload_json, '$.outcome') "
        "= 'limit'"
    ).fetchone()[0]
    assert limit_events == 1


@pytest.mark.asyncio
async def test_race_switched_is_a_true_compare_and_set(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """A second call from the SAME stale snapshot as a first, already-
    committed ``switched`` outcome must never execute a second switch:
    the early compare-and-set at the top of ``_attempt_switch`` refuses
    before ``AccountSwitch.execute``/``resume`` is even called."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-race-switch",
        operation_id="f" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    credential_store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    barrier = _succeeding_barrier(
        registry.get("max-a").config_dir, registry.get("max-b").config_dir
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=credential_store,
        barrier=barrier,
    )
    await watchdog.tick()  # -> limit (one response_watchdog event)
    correlation_id = correlation_id_for_channel_event("evt-race-switch")
    call_kwargs = dict(
        correlation_id=correlation_id,
        event_id="evt-race-switch",
        kind=CONTROL_READY,
        packet_id="f" * 32,
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        published_at=PAST_PUBLISHED_AT,
        known_count=1,
    )

    account_switch_events_before = int(
        database.scalar(
            "SELECT count(*) FROM events WHERE aggregate_type = 'account_switch'"
        )
    )
    first = await watchdog._attempt_switch(**call_kwargs)
    assert first == correlation_id
    account_switch_events_after_first = int(
        database.scalar(
            "SELECT count(*) FROM events WHERE aggregate_type = 'account_switch'"
        )
    )
    assert account_switch_events_after_first > account_switch_events_before

    # A second caller from the SAME (now stale) known_count=1 snapshot.
    second = await watchdog._attempt_switch(**call_kwargs)
    assert second is None
    assert (
        int(
            database.scalar(
                "SELECT count(*) FROM events WHERE aggregate_type = 'account_switch'"
            )
        )
        == account_switch_events_after_first
    )
    # No second (open) switch was begun for this cell.
    assert open_switch_for_cell(database, CELL_ID) is None

    switched_events = database.execute(
        "SELECT count(*) FROM events WHERE aggregate_type = "
        "'response_watchdog' AND json_extract(payload_json, '$.outcome') "
        "= 'switched'"
    ).fetchone()[0]
    assert switched_events == 1


@pytest.mark.asyncio
async def test_race_nudge_is_a_true_compare_and_set(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """A second call from the SAME stale snapshot as a first, already-
    committed ``retry_nudged`` outcome must never re-type into the
    pane: the early compare-and-set refuses before
    ``ManualIntakeSignal.send`` is even called."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-race-nudge",
        operation_id="1a" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    credential_store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    barrier = _succeeding_barrier(
        registry.get("max-a").config_dir, registry.get("max-b").config_dir
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=credential_store,
        barrier=barrier,
    )
    await watchdog.tick()  # -> limit
    await watchdog.tick()  # -> switch_intended + switched (three events)
    correlation_id = correlation_id_for_channel_event("evt-race-nudge")
    call_kwargs = dict(
        correlation_id=correlation_id,
        event_id="evt-race-nudge",
        kind=CONTROL_READY,
        packet_id="1a" * 16,
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        published_at=PAST_PUBLISHED_AT,
        known_count=3,
    )

    first = await watchdog._maybe_nudge(**call_kwargs)
    assert first == correlation_id
    assert len(port.envelopes) == 1

    second = await watchdog._maybe_nudge(**call_kwargs)
    assert second is None
    assert len(port.envelopes) == 1

    nudge_events = database.execute(
        "SELECT count(*) FROM events WHERE aggregate_type = "
        "'response_watchdog' AND json_extract(payload_json, '$.outcome') "
        "= 'retry_nudged'"
    ).fetchone()[0]
    assert nudge_events == 1


@pytest.mark.asyncio
async def test_competing_switch_during_destination_loop_skips_capacity_wait(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """A competing switch opens for this exact cell AFTER
    ``_attempt_switch``'s own ``open_switch_for_cell`` snapshot but
    DURING the destination loop (simulated here by injecting it as a
    side effect of the first candidate's own ``execute`` call, the
    exact point ``AccountSwitch._begin`` re-reads ``open_switch_for_cell``
    fresh, inside its own transaction). The resulting
    ``switch_in_progress`` refusal must stop the loop immediately --
    never exhaust every candidate and wrongly declare ``capacity_wait``
    while another switch is plainly in flight."""

    worker_generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-competing",
        operation_id="2b" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    credential_store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    barrier = _succeeding_barrier(
        registry.get("max-a").config_dir, registry.get("max-b").config_dir
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=credential_store,
        barrier=barrier,
    )
    await watchdog.tick()  # -> limit

    real_execute = watchdog._account_switch.execute
    injected = {"done": False}

    async def _execute_with_competing_switch(**kwargs: object) -> object:
        if not injected["done"]:
            injected["done"] = True
            with database.transaction() as connection:
                EventStore(database).append(
                    connection,
                    EventInput(
                        event_type="account_switch.begun",
                        aggregate_type="account_switch",
                        aggregate_id="competing-switch-1",
                        payload={
                            "cell_id": CELL_ID,
                            "session_id": SESSION_ID,
                            "worker_generation": worker_generation,
                            "source_alias": "max-a",
                            "destination_alias": "max-b",
                            "nonce": "competing-nonce",
                        },
                    ),
                )
        return await real_execute(**kwargs)

    watchdog._account_switch.execute = _execute_with_competing_switch

    before = _all_event_count(database)
    # attempt_switch: the write-ahead intent commits first (one
    # remediation event plus one delivery outcome), then execute()
    # refuses switch_in_progress.
    result = await watchdog.tick()
    assert result == (correlation_id_for_channel_event("evt-competing"),)

    # The intent pair and the injected competing ``account_switch.begun``
    # landed -- no ``capacity_wait`` (nor ``switched``) response_watchdog
    # event, no further account_switch writes from the refused attempt.
    assert _all_event_count(database) == before + 3
    outcomes = database.execute(
        "SELECT json_extract(payload_json, '$.outcome') FROM events "
        "WHERE aggregate_type = 'response_watchdog' ORDER BY sequence"
    ).fetchall()
    assert [row[0] for row in outcomes] == ["limit", "switch_intended"]
    assert open_switch_for_cell(database, CELL_ID) == "competing-switch-1"


async def _granted_watchdog_at_its_limit(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> tuple[ResponseWatchdog, list[str]]:
    """A granted cell (account ``max-c``) at its usage limit, one real
    eligible switch destination (``max-b``) available, after the first
    tick (``limit``). Returns the watchdog and the list of destinations
    ``AccountSwitch.execute`` was asked for."""

    from tests.test_account_grant import record_grant

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-grant",
        operation_id="9" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    # A real eligible destination -- so the proof is never "no
    # destination was found".
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    record_grant(
        database,
        project_key=PROJECT_KEY,
        cell_id=CELL_ID,
        role="builder",
        account_alias="max-c",
        target="cell",
        previous_account_alias=None,
    )
    credential_store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    barrier = _succeeding_barrier(
        registry.get("max-a").config_dir, registry.get("max-b").config_dir
    )
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=FakePort(screen=MONTHLY_SPEND_SCREEN),
        cells=cell_service,
        credential_store=credential_store,
        barrier=barrier,
    )
    await watchdog.tick()  # -> limit

    real_execute = watchdog._account_switch.execute
    attempted: list[str] = []

    async def _counting_execute(**kwargs: object) -> object:
        attempted.append(str(kwargs["destination_alias"]))
        return await real_execute(**kwargs)

    watchdog._account_switch.execute = _counting_execute  # type: ignore[method-assign]
    return watchdog, attempted


def _watchdog_payloads(database: Database) -> list[dict[str, object]]:
    import json as _json

    rows = database.execute(
        "SELECT payload_json FROM events WHERE aggregate_type = "
        "'response_watchdog' ORDER BY sequence"
    ).fetchall()
    return [_json.loads(row[0]) for row in rows]


def _account_switch_writes(database: Database) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM events WHERE aggregate_type = 'account_switch'"
        )
    )


def _assert_the_grant_wait_names_its_real_clears(payload: dict[str, object]) -> None:
    assert payload["outcome"] == "capacity_wait"
    assert payload["reason"] == "cell_has_grant"
    detail = str(payload["detail"])
    assert "granted account 'max-c'" in detail
    # The real clears -- there is no revoke.
    assert "usage limit resets" in detail
    assert "grant --project demo --cell cell-demo --account" in detail
    assert "rotate-lead --cell cell-demo" in detail
    assert "revoke" not in detail
    assert "no eligible switch destination" not in detail


@pytest.mark.asyncio
async def test_a_granted_cell_at_its_limit_waits_without_a_switch_intent(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """Correction 760829dc packets 2 and 8, through the real ``tick``:

    * the limit observation is recorded for the GRANTED account (the
      account whose usage the seat actually spent), never the seat
      profile's own login (``max-a``);
    * the watchdog checks the grant BEFORE writing ``switch_intended``:
      one ``capacity_wait`` naming the grant and its real clears, no
      switch intent, no ``AccountSwitch.execute`` call, no
      ``account_switch`` write."""

    watchdog, attempted = await _granted_watchdog_at_its_limit(
        database, registry, bindings, cell_service
    )
    observed = database.execute(
        "SELECT profile_alias, limit_kind FROM profile_capacity_observations "
        "WHERE source = 'provider_limit' ORDER BY observation_id"
    ).fetchall()
    assert [row["profile_alias"] for row in observed] == ["max-c"]
    switch_writes_before = _account_switch_writes(database)

    result = await watchdog.tick()

    assert result == (correlation_id_for_channel_event("evt-grant"),)
    assert attempted == []
    payloads = _watchdog_payloads(database)
    assert [p["outcome"] for p in payloads] == ["limit", "capacity_wait"]
    _assert_the_grant_wait_names_its_real_clears(payloads[-1])
    assert _account_switch_writes(database) == switch_writes_before
    assert open_switch_for_cell(database, CELL_ID) is None


@pytest.mark.asyncio
async def test_a_grant_recorded_after_the_pre_check_stops_after_one_attempt(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The race fallback: a grant the watchdog's pre-check did not see
    (simulated by the pre-check reading no grant) is still refused by
    ``AccountSwitch.execute`` (``cell_has_grant``, before the fence, zero
    writes), and the watchdog stops after that ONE attempt with the same
    capacity wait -- never trying every destination for a reason that is
    a cell fact."""

    from hermes_orchestrator import response_watchdog

    watchdog, attempted = await _granted_watchdog_at_its_limit(
        database, registry, bindings, cell_service
    )
    monkeypatch.setattr(response_watchdog, "current_grant", lambda *_args: None)
    switch_writes_before = _account_switch_writes(database)

    result = await watchdog.tick()

    assert result == (correlation_id_for_channel_event("evt-grant"),)
    assert attempted == ["max-b"]
    payloads = _watchdog_payloads(database)
    assert [p["outcome"] for p in payloads] == [
        "limit",
        "switch_intended",
        "capacity_wait",
    ]
    _assert_the_grant_wait_names_its_real_clears(payloads[-1])
    assert _account_switch_writes(database) == switch_writes_before
    assert open_switch_for_cell(database, CELL_ID) is None


@pytest.mark.asyncio
async def test_an_ungranted_cell_records_its_limit_on_its_seat_profile(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """Packet 2's control: with no grant the observation keeps the seat
    profile's alias, exactly as before INFRA-587."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-plain",
        operation_id="8" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=FakePort(screen=MONTHLY_SPEND_SCREEN),
        cells=cell_service,
        credential_store=FakeCredentialStore({}),
        barrier=_succeeding_barrier(
            registry.get("max-a").config_dir, registry.get("max-b").config_dir
        ),
    )

    await watchdog.tick()  # -> limit

    observed = database.execute(
        "SELECT profile_alias FROM profile_capacity_observations "
        "WHERE source = 'provider_limit'"
    ).fetchall()
    assert [row["profile_alias"] for row in observed] == ["max-a"]


# --------------------------------------------------------------------------
# Correction da84180a, packets 5-7: seeding helpers
# --------------------------------------------------------------------------


REPLACEMENT_SESSION_ID = "22222222-2222-4222-8222-222222222222"


def _seed_correction_delivery(
    database: Database,
    *,
    event_id: str,
    correction_id: str,
    published_at: datetime,
    transport_state: str = "published",
) -> None:
    """A durably delivered correction: the ``lead_corrections`` semantic
    row (never acknowledged) plus its exact ``channel_events`` delivery
    in ``transport_state``."""

    stamp = published_at.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_corrections("
            "correction_id, project_key, issue_id, source, repository, branch, "
            "pr_number, reviewed_sha, packets_json, state, created_at) "
            "VALUES (?, ?, 'INFRA-370', 'merger', 'org/repo', 'feature', 1, "
            "'0' * 40, '[]', 'pending', ?)",
            (correction_id, PROJECT_KEY, stamp),
        )
        connection.execute(
            "INSERT INTO channel_events("
            "event_id, kind, packet_id, cell_id, session_id, state, "
            "attempts, created_at, updated_at, published_at, acked_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)",
            (
                event_id,
                CORRECTION_READY,
                correction_id,
                CELL_ID,
                SESSION_ID,
                transport_state,
                stamp,
                stamp,
                stamp,
                stamp if transport_state == "acked" else None,
            ),
        )


def _outcomes(database: Database, correlation_id: str | None = None) -> list[str]:
    sql = (
        "SELECT json_extract(payload_json, '$.outcome') AS outcome FROM events "
        "WHERE aggregate_type = 'response_watchdog'"
    )
    params: tuple[str, ...] = ()
    if correlation_id is not None:
        sql += " AND aggregate_id = ?"
        params = (correlation_id,)
    rows = database.execute(sql + " ORDER BY sequence", params).fetchall()
    return [str(row["outcome"]) for row in rows]


def _count_events(database: Database, *, event_type: str) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?", (event_type,)
        )
    )


def _switching_watchdog(
    database: Database,
    registry: ProfileRegistry,
    *,
    bindings: CmuxSurfaceBindings,
    port: FakePort,
    cells: ProjectCellService,
    manual_intake: object | None = None,
    now: Callable[[], datetime] | None = None,
) -> ResponseWatchdog:
    """A watchdog whose ``AccountSwitch`` can really complete a switch
    from max-a onto max-b (credentials, barrier and capacity evidence
    all seeded)."""

    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    credential_store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    barrier = _succeeding_barrier(
        registry.get("max-a").config_dir, registry.get("max-b").config_dir
    )
    return _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cells,
        credential_store=credential_store,
        barrier=barrier,
        manual_intake=manual_intake,
        now=now,
    )


def _rebind_cell_to(database: Database, session_id: str) -> None:
    """Rebind the cell's ONE active lead surface to another session --
    what a replacement seat leaves durable for ``active_lead(cell)``."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE cmux_surface_bindings SET session_id = ? "
            "WHERE role = 'lead' AND cell_id = ? AND state = 'active'",
            (session_id, CELL_ID),
        )


def _complete_switch_out_of_band(
    database: Database, *, switch_id: str, worker_generation: int
) -> None:
    """An in-place account switch for the cell that some other writer
    completed durably (its ``begun`` and ``completed`` journal rows),
    moving the seat's account epoch."""

    store = EventStore(database)
    with database.transaction() as connection:
        store.append(
            connection,
            EventInput(
                event_type="account_switch.begun",
                aggregate_type="account_switch",
                aggregate_id=switch_id,
                payload={
                    "cell_id": CELL_ID,
                    "session_id": SESSION_ID,
                    "worker_generation": worker_generation,
                    "source_alias": "max-a",
                    "destination_alias": "max-b",
                    "nonce": f"{switch_id}-nonce",
                },
            ),
        )
        store.append(
            connection,
            EventInput(
                event_type="account_switch.completed",
                aggregate_type="account_switch",
                aggregate_id=switch_id,
                payload={
                    "seat_alias": "max-a",
                    "destination_alias": "max-b",
                    "cell_id": CELL_ID,
                },
            ),
        )


# --------------------------------------------------------------------------
# Packet 5: semantic eligibility
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transport_acked_correction_is_recovered_until_semantically_acked(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProfileRegistry,
) -> None:
    """ChannelHub moved the HERMES_CORRECTION_READY transport row to
    ``acked`` but the correction itself was never fetched
    (``lead_corrections.acknowledged_at`` stays NULL): tick still
    recovers it. Once the semantic row acknowledges, zero writes."""

    correction_id = "a1" * 16
    _seed_seat(database)
    _seed_correction_delivery(
        database,
        event_id="evt-corr-acked",
        correction_id=correction_id,
        published_at=PAST_PUBLISHED_AT,
        transport_state="acked",
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    correlation_id = correlation_id_for_channel_event("evt-corr-acked")

    result = await watchdog.tick()
    assert result == (correlation_id,)
    assert port.screen_reads == 1
    assert _outcomes(database, correlation_id) == ["limit"]
    assert _capacity_observation_count(database, profile_alias="max-a") == 1
    assert _channel_event_state(database, "evt-corr-acked") == "acked"

    # The semantic acknowledgement lands: the delivery leaves the
    # watchdog's eligible set entirely -- no switch, no writes.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_corrections SET acknowledged_at = ?, state = 'acknowledged' "
            "WHERE correction_id = ?",
            (NOW.isoformat(), correction_id),
        )
    before = _all_event_count(database)
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before
    assert port.screen_reads == 1


@pytest.mark.asyncio
async def test_delivery_for_replaced_session_never_reads_replacement_pane(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """A delivery bound to session A while the cell's active lead
    surface is now session B's: B's pane is never read and no
    watchdog, decision or capacity row is written."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-replaced",
        operation_id="d" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    _rebind_cell_to(database, REPLACEMENT_SESSION_ID)
    port = FakePort(screen=UNRELATED_SCREEN, forbid_reads=True)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    before = _all_event_count(database)
    assert await watchdog.tick() == ()
    assert port.screen_reads == 0
    assert _all_event_count(database) == before
    assert _watchdog_event_count(database) == 0
    assert _operator_decision_count(database) == 0
    assert _capacity_observation_count(database, profile_alias="max-a") == 0


@pytest.mark.asyncio
async def test_record_limit_refuses_after_account_epoch_moved_on_second_connection(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """The seat snapshot taken before the pane read carries the account
    epoch; an in-place switch completed on a SECOND connection between
    that read and ``_record_limit``'s commit makes the observation
    transaction's compare-and-set refuse with zero writes."""

    worker_generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-epoch",
        operation_id="e1" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=FakePort(screen=MONTHLY_SPEND_SCREEN),
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    seat = _seat_snapshot_on(database, CELL_ID, SESSION_ID)
    assert seat is not None
    assert seat.account_epoch == "initial"

    other = Database.open(database.path)
    try:
        _complete_switch_out_of_band(
            other, switch_id="epoch-switch-1", worker_generation=worker_generation
        )
    finally:
        other.close()
    before = _all_event_count(database)
    correlation_id = correlation_id_for_channel_event("evt-epoch")
    result = watchdog._record_limit(
        correlation_id=correlation_id,
        event_id="evt-epoch",
        kind=CONTROL_READY,
        packet_id="e1" * 16,
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        published_at=PAST_PUBLISHED_AT,
        now=NOW,
        limit_kind="monthly_spend",
        detail="You've hit your monthly spend limit",
        resets_at=None,
        seat=seat,
        known_count=0,
    )
    assert result is None
    assert _all_event_count(database) == before
    assert _watchdog_event_count(database) == 0
    assert _capacity_observation_count(database, profile_alias="max-a") == 0
    fresh = _seat_snapshot_on(database, CELL_ID, SESSION_ID)
    assert fresh is not None
    assert fresh.account_epoch == "completed:epoch-switch-1"


# --------------------------------------------------------------------------
# Packet 6: write-ahead intents
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_crash_after_switch_completed_replays_to_one_switched_outcome(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """``AccountSwitch.execute`` durably completes, then the process
    dies before the ``switched`` outcome commits. Replay recognizes
    that exact completed switch through the seat's account epoch and
    the pending intent: at most one ``switched``, one nudge, and no
    second switch."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-crash-switch",
        operation_id="c1" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    first = _switching_watchdog(
        database, registry, bindings=bindings, port=port, cells=cell_service
    )
    correlation_id = correlation_id_for_channel_event("evt-crash-switch")
    assert await first.tick() == (correlation_id,)  # -> limit

    real_execute = first._account_switch.execute

    async def _execute_then_crash(**kwargs: object) -> object:
        await real_execute(**kwargs)
        raise SimulatedCrash("crashed after account_switch.completed")

    first._account_switch.execute = _execute_then_crash
    with pytest.raises(SimulatedCrash):
        await first.tick()
    assert _outcomes(database, correlation_id) == ["limit", "switch_intended"]
    assert _count_events(database, event_type="account_switch.completed") == 1
    assert _count_events(database, event_type="response_watchdog.switch_intended") == 1
    assert _count_events(database, event_type="response_watchdog.switch_settled") == 0

    # A fresh instance over the same database replays.
    second = _switching_watchdog(
        database, registry, bindings=bindings, port=port, cells=cell_service
    )
    assert await second.tick() == (correlation_id,)
    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "switched",
    ]
    assert _count_events(database, event_type="account_switch.begun") == 1
    assert _count_events(database, event_type="response_watchdog.switch_settled") == 1
    assert open_switch_for_cell(database, CELL_ID) is None
    switched = database.execute(
        "SELECT payload_json FROM events WHERE aggregate_type = 'response_watchdog' "
        "AND json_extract(payload_json, '$.outcome') = 'switched'"
    ).fetchone()
    import json as _json

    payload = _json.loads(str(switched["payload_json"]))
    completed = database.execute(
        "SELECT aggregate_id FROM events WHERE event_type = 'account_switch.completed'"
    ).fetchone()
    assert payload["switch_id"] == str(completed["aggregate_id"])

    assert await second.tick() == (correlation_id,)  # -> nudge once
    assert len(port.envelopes) == 1
    before = _all_event_count(database)
    assert await second.tick() == ()
    assert _all_event_count(database) == before
    assert len(port.envelopes) == 1
    assert _count_events(database, event_type="account_switch.begun") == 1


@pytest.mark.asyncio
async def test_two_overdue_deliveries_share_one_switch_remediation(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """Two overdue deliveries for the same capped seat and account
    epoch: ONE switch remediation (one intent, one ``account_switch``
    begun), one retry per still-unprocessed packet, no second hop."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-shared-a",
        operation_id="a" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_control_delivery(
        database,
        event_id="evt-shared-b",
        operation_id="b" * 32,
        published_at=PAST_PUBLISHED_AT + timedelta(seconds=1),
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog = _switching_watchdog(
        database, registry, bindings=bindings, port=port, cells=cell_service
    )
    corr_a = correlation_id_for_channel_event("evt-shared-a")
    corr_b = correlation_id_for_channel_event("evt-shared-b")

    assert await watchdog.tick() == (corr_a, corr_b)  # both -> limit
    assert await watchdog.tick() == (corr_a, corr_b)  # one switch, both switched
    assert _count_events(database, event_type="account_switch.begun") == 1
    assert _count_events(database, event_type="response_watchdog.switch_intended") == 1
    assert _count_events(database, event_type="response_watchdog.switch_settled") == 1
    assert _outcomes(database, corr_a) == ["limit", "switch_intended", "switched"]
    assert _outcomes(database, corr_b) == ["limit", "switched"]
    switch_ids = {
        str(row[0])
        for row in database.execute(
            "SELECT json_extract(payload_json, '$.switch_id') FROM events "
            "WHERE aggregate_type = 'response_watchdog' "
            "AND json_extract(payload_json, '$.outcome') = 'switched'"
        ).fetchall()
    }
    assert len(switch_ids) == 1

    assert await watchdog.tick() == (corr_a, corr_b)  # one retry per packet
    assert sorted(envelope.strip() for _ref, envelope in port.envelopes) == sorted(
        [f"{CONTROL_READY} {'a' * 32}", f"{CONTROL_READY} {'b' * 32}"]
    )
    before = _all_event_count(database)
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before
    assert _count_events(database, event_type="account_switch.begun") == 1


@pytest.mark.asyncio
async def test_crash_after_envelope_accepted_never_resends(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """cmux accepts the envelope, then the process dies before either
    receipt (the intake row or ``retry_nudged``) commits. Replay finds
    the pending claim and settles it without a second envelope.

    INFRA-370 correction f53b8ff7 P4: ``ManualIntakeSignal.send`` now
    writes a durable ``attempted`` row for the claim BEFORE it types,
    so this exact crash -- after cmux accepts the envelope, before any
    OTHER receipt commits -- leaves recoverable evidence of its own
    instead of nothing. That row is what lets replay settle without
    ever re-typing, rather than the two of them merely coinciding by
    accident.

    INFRA-370 correction 034ca33a P4: the ``attempted`` row alone was
    never actually proof of that -- it is written identically whether
    or not cmux ever accepted anything. Replay now confirms via the
    pane's own envelope marker before it may skip resending, so THIS
    exact crash (cmux genuinely accepted before the process died)
    resolves to a positively confirmed receipt, not merely an
    unconfirmed non-resend."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-crash-nudge",
        operation_id="c2" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN, crash_after_envelope=True)
    first = _switching_watchdog(
        database, registry, bindings=bindings, port=port, cells=cell_service
    )
    correlation_id = correlation_id_for_channel_event("evt-crash-nudge")
    await first.tick()  # -> limit
    await first.tick()  # -> switch_intended, switched
    with pytest.raises(SimulatedCrash):
        await first.tick()
    assert len(port.envelopes) == 1
    outcomes_after_crash = _outcomes(database, correlation_id)
    assert outcomes_after_crash[-1] == "nudge_intended"
    claim_row = database.execute(
        "SELECT delivery_id, state FROM lead_intake_deliveries WHERE packet_id = ?",
        ("c2" * 16,),
    ).fetchone()
    assert claim_row is not None
    assert str(claim_row["state"]) == "attempted"
    import json as _json_before

    intent_payload = _json_before.loads(
        str(
            database.execute(
                "SELECT payload_json FROM events WHERE aggregate_type = "
                "'response_watchdog' AND aggregate_id = ? ORDER BY sequence DESC "
                "LIMIT 1",
                (correlation_id,),
            ).fetchone()["payload_json"]
        )
    )
    claimed_event = database.execute(
        "SELECT payload_json FROM events WHERE aggregate_type = "
        "'lead_intake_delivery' AND aggregate_id = ? AND event_type = "
        "'lead_intake.nudge_claimed'",
        (str(claim_row["delivery_id"]),),
    ).fetchone()
    assert claimed_event is not None
    claimed_payload = _json_before.loads(str(claimed_event["payload_json"]))
    assert claimed_payload["claim_id"] == intent_payload["nudge_claim_id"]

    port.crash_after_envelope = False
    second = _switching_watchdog(
        database, registry, bindings=bindings, port=port, cells=cell_service
    )
    assert await second.tick() == (correlation_id,)
    assert len(port.envelopes) == 1
    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "switched",
        "nudge_intended",
        "retry_nudged",
    ]
    import json as _json

    payload = _json.loads(
        str(
            database.execute(
                "SELECT payload_json FROM events WHERE aggregate_type = "
                "'response_watchdog' AND aggregate_id = ? ORDER BY sequence DESC "
                "LIMIT 1",
                (correlation_id,),
            ).fetchone()["payload_json"]
        )
    )
    # The pane's own marker (appended when cmux accepted the envelope,
    # not merely when the call was made) is authoritative proof: the
    # replay confirms it and reports a genuine receipt, never a bare
    # "never re-sent" guess.
    assert payload["receipt_observed"] is True
    before = _all_event_count(database)
    assert await second.tick() == ()
    assert _all_event_count(database) == before
    assert len(port.envelopes) == 1


@pytest.mark.asyncio
async def test_crash_before_send_entered_replays_to_exactly_one_envelope(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """INFRA-370 correction f53b8ff7 P4 (the actual defect): a crash
    between the ``nudge_intended`` commit and ``ManualIntakeSignal.send``
    ever being ENTERED must not be misread, on replay, as a send that
    already happened. Nothing was typed and nothing was recorded, so
    replay must actually attempt delivery under the same claim -- never
    settle a terminal ``retry_nudged`` claiming an envelope that was
    never sent."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-crash-before-send",
        operation_id="d3" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    fake_intake = FakeManualIntakeCrashBeforeTyping()
    first = _switching_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        manual_intake=fake_intake,
    )
    correlation_id = correlation_id_for_channel_event("evt-crash-before-send")
    await first.tick()  # -> limit
    await first.tick()  # -> switch_intended, switched
    with pytest.raises(SimulatedCrash):
        await first.tick()
    assert fake_intake.calls == []
    assert _outcomes(database, correlation_id)[-1] == "nudge_intended"

    second = _switching_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        manual_intake=fake_intake,
    )
    assert await second.tick() == (correlation_id,)
    assert len(fake_intake.calls) == 1
    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "switched",
        "nudge_intended",
        "retry_nudged",
    ]

    before = _all_event_count(database)
    assert await second.tick() == ()
    assert _all_event_count(database) == before
    assert len(fake_intake.calls) == 1


@pytest.mark.asyncio
async def test_crash_between_attempted_commit_and_cmux_acceptance_replays_once(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """INFRA-370 correction 034ca33a P4 (the actual defect, reproduced
    through the real production boundary): ``ManualIntakeSignal.send``
    commits ``attempted``/``nudge_claimed`` BEFORE the transport call,
    then the transport itself raises strictly before cmux accepts
    anything -- no envelope reaches the pane. The old dedup treated the
    attempted row plus its claim event as proof enough and returned
    success on replay without ever calling the transport again
    (transport_calls=1, accepted=0). Replay must instead re-enter the
    boundary and actually deliver -- exactly one accepted envelope, one
    settled receipt, across both calls."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-crash-before-accept",
        operation_id="e4" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN, crash_before_accept=True)
    first = _switching_watchdog(
        database, registry, bindings=bindings, port=port, cells=cell_service
    )
    correlation_id = correlation_id_for_channel_event("evt-crash-before-accept")
    await first.tick()  # -> limit
    await first.tick()  # -> switch_intended, switched
    with pytest.raises(SimulatedCrash):
        await first.tick()
    assert len(port.envelopes) == 1
    assert port.accepted_envelopes == 0
    outcomes_after_crash = _outcomes(database, correlation_id)
    assert outcomes_after_crash[-1] == "nudge_intended"
    claim_row = database.execute(
        "SELECT delivery_id, state FROM lead_intake_deliveries WHERE packet_id = ?",
        ("e4" * 16,),
    ).fetchone()
    assert claim_row is not None
    assert str(claim_row["state"]) == "attempted"

    second = _switching_watchdog(
        database, registry, bindings=bindings, port=port, cells=cell_service
    )
    assert await second.tick() == (correlation_id,)
    # Two transport calls total (one crashed before acceptance, one
    # accepted), but exactly ONE accepted envelope ever reached cmux.
    assert len(port.envelopes) == 2
    assert port.accepted_envelopes == 1
    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "switched",
        "nudge_intended",
        "retry_nudged",
    ]
    import json as _json

    payload = _json.loads(
        str(
            database.execute(
                "SELECT payload_json FROM events WHERE aggregate_type = "
                "'response_watchdog' AND aggregate_id = ? ORDER BY sequence DESC "
                "LIMIT 1",
                (correlation_id,),
            ).fetchone()["payload_json"]
        )
    )
    assert payload["receipt_observed"] is True
    claim_row = database.execute(
        "SELECT state FROM lead_intake_deliveries WHERE packet_id = ?",
        ("e4" * 16,),
    ).fetchone()
    assert str(claim_row["state"]) == "announced"

    before = _all_event_count(database)
    assert await second.tick() == ()
    assert _all_event_count(database) == before
    assert len(port.envelopes) == 2
    assert port.accepted_envelopes == 1


@pytest.mark.asyncio
async def test_two_connections_racing_the_nudge_claim_send_one_envelope(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """Two callers on two connections, released by a barrier from the
    SAME snapshot: exactly one claim commits, one envelope is typed,
    and the durable receipts converge on one ``retry_nudged``."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-race-2conn",
        operation_id="2c" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog = _switching_watchdog(
        database, registry, bindings=bindings, port=port, cells=cell_service
    )
    await watchdog.tick()  # -> limit
    await watchdog.tick()  # -> switch_intended, switched
    correlation_id = correlation_id_for_channel_event("evt-race-2conn")
    known_count = _watchdog_event_count(database)
    assert known_count == 3

    barrier = threading.Barrier(2)
    results: dict[str, object] = {}

    def _caller(name: str) -> None:
        own = Database.open(database.path)
        try:
            own_watchdog = _make_watchdog(
                own,
                registry,
                bindings=CmuxSurfaceBindings(database=own, events=EventStore(own)),
                port=port,
                cells=cell_service,
                credential_store=FakeCredentialStore(),
                barrier=FakeBarrier(),
            )
            barrier.wait(timeout=10)
            results[name] = asyncio.run(
                own_watchdog._maybe_nudge(
                    correlation_id=correlation_id,
                    event_id="evt-race-2conn",
                    kind=CONTROL_READY,
                    packet_id="2c" * 16,
                    cell_id=CELL_ID,
                    session_id=SESSION_ID,
                    published_at=PAST_PUBLISHED_AT,
                    known_count=known_count,
                )
            )
        except BaseException as error:  # pragma: no cover - surfaced below
            results[name] = error
        finally:
            own.close()

    threads = [threading.Thread(target=_caller, args=(n,)) for n in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(isinstance(v, BaseException) for v in results.values()), results
    assert sorted(results.values(), key=lambda v: v is None) == [correlation_id, None]
    assert len(port.envelopes) == 1
    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "switched",
        "nudge_intended",
        "retry_nudged",
    ]


# --------------------------------------------------------------------------
# INFRA-376 slice B: EventStore.for_aggregate/require_revision, exercised
# through two-connection races on the write-ahead intent and the
# capacity-wait CAS, plus a crash inside the atomic capacity+limit write.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_connections_racing_switch_intent_commit_one_intent(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """Two overdue deliveries for the same capped seat, each on its own
    connection, racing ``_record_switch_intent`` for the SAME
    remediation from the SAME limit snapshot: exactly one commits the
    write-ahead intent -- INFRA-376 slice B routes the CAS
    (``_remediation_events_on``) through the shared
    ``EventStore.for_aggregate`` reader, re-read inside this same
    ``BEGIN IMMEDIATE`` -- and the other's transaction sees the now
    non-empty remediation aggregate and refuses, writing nothing:
    never a duplicate intent for one epoch."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-race-intent-a",
        operation_id="a" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_control_delivery(
        database,
        event_id="evt-race-intent-b",
        operation_id="b" * 32,
        published_at=PAST_PUBLISHED_AT + timedelta(seconds=1),
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    corr_a = correlation_id_for_channel_event("evt-race-intent-a")
    corr_b = correlation_id_for_channel_event("evt-race-intent-b")
    assert await watchdog.tick() == (corr_a, corr_b)  # both -> limit
    assert _outcomes(database, corr_a) == ["limit"]
    assert _outcomes(database, corr_b) == ["limit"]

    seat = _seat_snapshot_on(database, CELL_ID, SESSION_ID)
    assert seat is not None
    remediation_id = remediation_id_for(
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        worker_generation=seat.worker_generation,
        source_alias=seat.profile_alias,
        account_epoch=seat.account_epoch,
    )

    deliveries = {
        "a": (corr_a, "evt-race-intent-a", "a" * 32),
        "b": (corr_b, "evt-race-intent-b", "b" * 32),
    }
    barrier = threading.Barrier(2)
    results: dict[str, object] = {}

    def _caller(name: str) -> None:
        own = Database.open(database.path)
        try:
            own_watchdog = _make_watchdog(
                own,
                registry,
                bindings=CmuxSurfaceBindings(database=own, events=EventStore(own)),
                port=port,
                cells=cell_service,
                credential_store=FakeCredentialStore(),
                barrier=FakeBarrier(),
            )
            correlation_id, event_id, packet_id = deliveries[name]
            barrier.wait(timeout=10)
            results[name] = own_watchdog._record_switch_intent(
                correlation_id=correlation_id,
                event_id=event_id,
                kind=CONTROL_READY,
                packet_id=packet_id,
                cell_id=CELL_ID,
                session_id=SESSION_ID,
                published_at=PAST_PUBLISHED_AT,
                known_count=1,
                seat=seat,
                remediation_id=remediation_id,
            )
        except BaseException as error:  # pragma: no cover - surfaced below
            results[name] = error
        finally:
            own.close()

    threads = [threading.Thread(target=_caller, args=(n,)) for n in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(isinstance(v, BaseException) for v in results.values()), results
    assert sorted(results.values()) == [False, True]
    winner = "a" if results["a"] else "b"
    loser = "b" if winner == "a" else "a"
    assert _outcomes(database, deliveries[winner][0]) == ["limit", "switch_intended"]
    assert _outcomes(database, deliveries[loser][0]) == ["limit"]
    assert _count_events(database, event_type="response_watchdog.switch_intended") == 1


@pytest.mark.asyncio
async def test_competing_switch_on_second_connection_never_records_capacity_wait(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """A competing switch commits, on a second connection, exactly in
    the gap between this delivery's destination search and its own
    ``capacity_wait`` commit: ``_record_capacity_wait`` re-reads
    ``open_switch_for_cell_in`` inside its own transaction and refuses,
    zero writes -- never a stale ``capacity_wait`` beside a switch
    already in flight. The very next tick then resumes that same open
    switch instead of starting a fresh one (the follow-on transition)."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-race-capacity",
        operation_id="e" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    correlation_id = correlation_id_for_channel_event("evt-race-capacity")
    assert await watchdog.tick() == (correlation_id,)  # -> limit
    watchdog_events_before = _watchdog_event_count(database)

    competing_switch_id = "competing-switch"
    real_destinations = watchdog._pool.eligible_switch_destinations

    def _open_competing_switch_then_search(
        source_alias: str, *, now: datetime
    ) -> tuple[str, ...]:
        # A second writer -- a different watchdog instance, or an
        # operator -- opens a switch for this cell in the exact window
        # between this call's destination search and the commit below.
        other = Database.open(database.path)
        try:
            store = EventStore(other)
            with other.transaction() as connection:
                store.append(
                    connection,
                    EventInput(
                        event_type="account_switch.begun",
                        aggregate_type="account_switch",
                        aggregate_id=competing_switch_id,
                        payload={
                            "cell_id": CELL_ID,
                            "session_id": SESSION_ID,
                            "worker_generation": 1,
                            "source_alias": "max-a",
                            "destination_alias": "max-b",
                            "nonce": f"{competing_switch_id}-nonce",
                        },
                    ),
                )
        finally:
            other.close()
        return real_destinations(source_alias, now=now)

    watchdog._pool.eligible_switch_destinations = _open_competing_switch_then_search
    assert await watchdog.tick() == ()
    assert _watchdog_event_count(database) == watchdog_events_before
    assert _outcomes(database, correlation_id) == ["limit"]
    assert open_switch_for_cell(database, CELL_ID) == competing_switch_id

    watchdog._pool.eligible_switch_destinations = real_destinations
    resumed = AccountSwitchOutcome(
        ok=True,
        switch_id=competing_switch_id,
        phase="completed",
        seat_alias="max-a",
        destination_alias="max-b",
        cell_id=CELL_ID,
        replay=False,
        detail="resumed the competing switch",
    )

    async def _resume_competing(switch_id: str) -> AccountSwitchOutcome:
        assert switch_id == competing_switch_id
        return resumed

    watchdog._account_switch.resume = _resume_competing
    assert await watchdog.tick() == (correlation_id,)
    assert _outcomes(database, correlation_id) == ["limit", "switched"]
    import json as _json

    switched = database.execute(
        "SELECT payload_json FROM events WHERE aggregate_type = 'response_watchdog' "
        "AND json_extract(payload_json, '$.outcome') = 'switched'"
    ).fetchone()
    payload = _json.loads(str(switched["payload_json"]))
    assert payload["switch_id"] == competing_switch_id
    assert payload["remediation_id"] is None
    assert payload["shared"] is True


@pytest.mark.asyncio
async def test_crash_inside_record_limit_leaves_no_capacity_row_and_no_event(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """A crash immediately after the capacity observation writes, but
    before the ``limit`` event appends, inside ONE transaction:
    ``Database.transaction``'s rollback-on-exception undoes BOTH
    together, never leaving an orphaned capacity row with no matching
    event (or vice versa) for the next tick to trip over. Replay then
    records exactly one of each."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-crash-limit",
        operation_id="d" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    real_record = cell_service.record_provider_limit_observation_in

    def _record_then_crash(connection: object, **kwargs: object) -> None:
        real_record(connection, **kwargs)  # type: ignore[arg-type]
        raise SimulatedCrash("crashed after the capacity row, before the event")

    cell_service.record_provider_limit_observation_in = _record_then_crash  # type: ignore[method-assign]
    before_events = _all_event_count(database)
    with pytest.raises(SimulatedCrash):
        await watchdog.tick()
    assert _all_event_count(database) == before_events
    assert _capacity_observation_count(database, profile_alias="max-a") == 0

    cell_service.record_provider_limit_observation_in = real_record  # type: ignore[method-assign]
    correlation_id = correlation_id_for_channel_event("evt-crash-limit")
    assert await watchdog.tick() == (correlation_id,)
    assert _outcomes(database, correlation_id) == ["limit"]
    assert _capacity_observation_count(database, profile_alias="max-a") == 1


# --------------------------------------------------------------------------
# Packet 7: uncertain recovery
# --------------------------------------------------------------------------


def _pending_decision_id(database: Database) -> str:
    row = database.execute(
        "SELECT decision_id FROM operator_decisions WHERE status = 'pending'"
    ).fetchone()
    assert row is not None
    return str(row["decision_id"])


@pytest.mark.asyncio
async def test_resolved_decision_rearms_once_and_progresses(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """Record uncertain; the unresolved decision stays fail-closed
    (typed refusal, zero writes); resolve it to wait/retry; recognizable
    cap evidence then yields one ``rearmed`` and normal progress with
    no duplicate decision. The rearm itself is idempotent on replay."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-rearm",
        operation_id="7a" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=UNRELATED_SCREEN)
    watchdog = _switching_watchdog(
        database, registry, bindings=bindings, port=port, cells=cell_service
    )
    correlation_id = correlation_id_for_channel_event("evt-rearm")
    assert await watchdog.tick() == (correlation_id,)  # -> uncertain
    assert _operator_decision_count(database) == 1
    decision_id = _pending_decision_id(database)

    before = _all_event_count(database)
    assert await watchdog.tick() == ()
    with pytest.raises(ResponseWatchdogRefused) as refused:
        watchdog.rearm_after_decision(event_id="evt-rearm", decision_id=decision_id)
    assert refused.value.reason == "decision_pending"
    assert _all_event_count(database) == before
    assert port.screen_reads == 1

    OperatorDecisions(database, now=lambda: NOW).resolve(
        decision_id,
        status="approved",
        answer="wait and retry",
        source_message="operator: look again",
    )
    port.screen = MONTHLY_SPEND_SCREEN
    assert await watchdog.tick() == (correlation_id,)  # -> rearmed (tick-driven)
    assert _outcomes(database, correlation_id) == ["uncertain", "rearmed"]
    assert port.screen_reads == 1
    assert await watchdog.tick() == (correlation_id,)  # -> limit
    assert port.screen_reads == 2
    assert _outcomes(database, correlation_id) == ["uncertain", "rearmed", "limit"]
    assert _operator_decision_count(database) == 1
    assert _capacity_observation_count(database, profile_alias="max-a") == 1

    # Replaying the exact resolution is an idempotent zero-write success.
    before = _all_event_count(database)
    assert (
        watchdog.rearm_after_decision(event_id="evt-rearm", decision_id=decision_id)
        == correlation_id
    )
    assert _all_event_count(database) == before

    # Normal progress continues: switch, then one nudge, then terminal.
    assert await watchdog.tick() == (correlation_id,)
    assert await watchdog.tick() == (correlation_id,)
    assert len(port.envelopes) == 1
    assert _outcomes(database, correlation_id)[-1] == "retry_nudged"
    assert _operator_decision_count(database) == 1


@pytest.mark.asyncio
async def test_rearm_refuses_typed_and_zero_write_after_seat_or_delivery_changed(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-rearm-stale",
        operation_id="7b" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=UNRELATED_SCREEN)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    correlation_id = correlation_id_for_channel_event("evt-rearm-stale")
    assert await watchdog.tick() == (correlation_id,)  # -> uncertain
    decision_id = _pending_decision_id(database)
    OperatorDecisions(database, now=lambda: NOW).resolve(
        decision_id,
        status="approved",
        answer="wait and retry",
        source_message="operator: look again",
    )
    before = _all_event_count(database)

    # The seat identity changed: the cell is rebound to a replacement.
    _rebind_cell_to(database, REPLACEMENT_SESSION_ID)
    with pytest.raises(ResponseWatchdogRefused) as refused:
        watchdog.rearm_after_decision(
            event_id="evt-rearm-stale", decision_id=decision_id
        )
    assert refused.value.reason == "seat_changed"
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before
    assert port.screen_reads == 1

    # The delivery identity changed: the channel event was superseded.
    _rebind_cell_to(database, SESSION_ID)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE channel_events SET state = 'superseded' WHERE event_id = ?",
            ("evt-rearm-stale",),
        )
    with pytest.raises(ResponseWatchdogRefused) as refused:
        watchdog.rearm_after_decision(
            event_id="evt-rearm-stale", decision_id=decision_id
        )
    assert refused.value.reason == "delivery_superseded"
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before

    # A decision that never bound this delivery is refused too.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE channel_events SET state = 'published' WHERE event_id = ?",
            ("evt-rearm-stale",),
        )
    with pytest.raises(ResponseWatchdogRefused) as refused:
        watchdog.rearm_after_decision(
            event_id="evt-rearm-stale", decision_id="not-this-decision"
        )
    assert refused.value.reason == "decision_mismatch"
    assert _all_event_count(database) == before

    # With everything restored, the same resolution proceeds exactly once.
    assert (
        watchdog.rearm_after_decision(
            event_id="evt-rearm-stale", decision_id=decision_id
        )
        == correlation_id
    )
    assert _outcomes(database, correlation_id) == ["uncertain", "rearmed"]


@pytest.mark.asyncio
async def test_rejected_decision_closes_the_delivery_terminally(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-declined",
        operation_id="7c" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=UNRELATED_SCREEN)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    correlation_id = correlation_id_for_channel_event("evt-declined")
    assert await watchdog.tick() == (correlation_id,)
    decision_id = _pending_decision_id(database)
    OperatorDecisions(database, now=lambda: NOW).resolve(
        decision_id,
        status="rejected",
        answer="I will handle this session by hand",
        source_message="operator: no automatic recovery",
    )
    assert await watchdog.tick() == (correlation_id,)
    assert _outcomes(database, correlation_id) == ["uncertain", "operator_declined"]
    before = _all_event_count(database)
    port.screen = MONTHLY_SPEND_SCREEN
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before
    assert port.screen_reads == 1


# --------------------------------------------------------------------------
# Packet 6, F3/F6: barrier failure -> TERMINAL abandoned (bounded retry)
# --------------------------------------------------------------------------
#
# The sibling change to ``account_switch.py`` (landed on this same
# branch, not touched by this slice) makes a barrier failure (or a
# same-account usage-cache match) with a VERIFIED rollback restore
# TERMINAL in the SAME operation: ``AccountSwitch`` itself journals
# ``account_switch.abandoned`` (payload ``reason: "barrier_failed"`` or
# ``"same_account"``, plus a fine-grained ``barrier_reason``) and RAISES
# ``AccountSwitchRefused`` with ``.terminal == "abandoned"`` and
# ``.switch_id`` set -- never a returned outcome. A restore that has not
# yet verified instead leaves ``AccountSwitchRefused("rollback_restore_
# failed", ...)`` with ``.terminal is None`` (still pending, the switch
# stays open). A THIRD reason, ``deadline_exhausted`` (the shared
# per-attempt ``Deadline`` expired inside a port call), makes zero
# writes at all and also carries ``.terminal is None`` -- the switch is
# left at whatever phase it last durably reached. This fake double codes
# to exactly that contract -- it is a substitute for ``AccountSwitch``,
# never the real class -- and journals real ``account_switch.begun``/
# ``.abandoned``/``.completed``/``.rollback_restore_failed`` events so
# the watchdog's own epoch derivation (``completed|abandoned``) and
# ``open_switch_for_cell`` observe exactly what the real class would
# leave durable.


@dataclass(frozen=True, slots=True)
class _FakeSwitchOutcome:
    ok: bool
    switch_id: str
    phase: str
    seat_alias: str
    destination_alias: str
    cell_id: str
    replay: bool
    detail: str


class _TerminalAccountSwitchRefused(AccountSwitchRefused):
    """``AccountSwitchRefused`` plus the sibling's own two extra
    attributes: ``terminal`` (``"abandoned"`` or ``None``) and
    ``switch_id`` (always set once a switch has begun)."""

    def __init__(
        self, reason: str, detail: str, *, terminal: str | None, switch_id: str
    ) -> None:
        super().__init__(reason, detail)
        self.terminal = terminal
        self.switch_id = switch_id


class _OriginAccountSwitchRefused(AccountSwitchRefused):
    """Sol correction b1781394 packet 5: a test-only stand-in for M1's
    real ``AccountSwitchRefused.origin`` field. ``account_switch.
    AccountSwitchRefused.__init__`` does not accept ``origin`` yet, so
    this sets it via a local subclass exactly as the sibling contract
    (``docs/infra-388-watchdog-login-expiry.md``) documents doing until
    M1 lands; production code reads it back with
    ``getattr(refused, "origin", None)``. ``detail`` is deliberately
    free-form in every test that uses this -- the whole point of packet
    5 is that ``origin`` alone drives routing, never ``detail``
    wording."""

    def __init__(
        self,
        reason: str,
        detail: str,
        *,
        origin: str | None,
        switch_id: str | None = None,
        terminal: str | None = None,
    ) -> None:
        super().__init__(reason, detail, switch_id=switch_id, terminal=terminal)
        self.origin = origin


class _AbandoningAccountSwitch:
    """Destinations in ``abandon_destinations`` raise a TERMINAL
    ``AccountSwitchRefused`` (``.terminal == "abandoned"``, reason
    ``barrier_failed``) after journaling ``account_switch.abandoned``.
    Destinations in ``hold_destinations`` journal ``account_switch.
    rollback_restore_failed`` and raise with ``.terminal is None``.
    Destinations in ``deadline_destinations`` raise ``deadline_exhausted``
    (``.terminal is None``) with ZERO writes -- the switch stays at
    whatever it last durably reached. INFRA-388: destinations in
    ``login_destinations`` journal ``account_switch.superseded_by_login``
    plus ``account_switch.abandoned`` (reason
    ``seat_store_changed_by_login``) and raise that reason with
    ``.terminal == "abandoned"`` (the sibling's exact contract for a
    verified manual login found mid-switch; with
    ``crash_after_supersede`` the process dies right after that journal,
    before the watchdog's own commit); destinations in
    ``refuse_destinations`` raise the mapped reason BEFORE the fence
    with ZERO writes (``.terminal is None``, no ``switch_id``) -- the
    shape of ``alias_reassigned``/``canonical_store_protected``/
    ``account_identity_unverified`` refused in ``execute``'s read-only
    pre-checks. Every other destination completes."""

    def __init__(
        self,
        database: Database,
        events: EventStore,
        *,
        worker_generation: int,
        abandon_destinations: frozenset[str] = frozenset(),
        hold_destinations: frozenset[str] = frozenset(),
        deadline_destinations: frozenset[str] = frozenset(),
        login_destinations: frozenset[str] = frozenset(),
        refuse_destinations: dict[str, str] | None = None,
        crash_after_supersede: bool = False,
        seat_grant_revoked_destinations: frozenset[str] = frozenset(),
        source_grant_revoked_destinations: frozenset[str] = frozenset(),
        destination_grant_revoked_destinations: frozenset[str] = frozenset(),
        unknown_origin_grant_revoked_destinations: frozenset[str] = frozenset(),
        crash_after_begin_destinations: frozenset[str] = frozenset(),
        crash_before_begin_destinations: frozenset[str] = frozenset(),
    ) -> None:
        self._database = database
        self._events = events
        self._worker_generation = worker_generation
        self._abandon_destinations = abandon_destinations
        self._hold_destinations = hold_destinations
        self._deadline_destinations = deadline_destinations
        self._login_destinations = login_destinations
        self._refuse_destinations = dict(refuse_destinations or {})
        self._crash_after_supersede = crash_after_supersede
        self._seat_grant_revoked_destinations = seat_grant_revoked_destinations
        self._source_grant_revoked_destinations = source_grant_revoked_destinations
        self._destination_grant_revoked_destinations = (
            destination_grant_revoked_destinations
        )
        self._unknown_origin_grant_revoked_destinations = (
            unknown_origin_grant_revoked_destinations
        )
        self._crash_after_begin_destinations = crash_after_begin_destinations
        self._crash_before_begin_destinations = crash_before_begin_destinations
        self._counter = 0
        self.execute_calls: list[str] = []
        self.resume_calls: list[str] = []

    def _begin(
        self,
        *,
        cell_id: str,
        session_id: str,
        source_alias: str,
        destination_alias: str,
    ) -> str:
        self._counter += 1
        switch_id = f"fake-switch-{self._counter}"
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="account_switch.begun",
                    aggregate_type="account_switch",
                    aggregate_id=switch_id,
                    payload={
                        "cell_id": cell_id,
                        "session_id": session_id,
                        "worker_generation": self._worker_generation,
                        "source_alias": source_alias,
                        "destination_alias": destination_alias,
                    },
                ),
            )
        return switch_id

    def _begun_payload(self, switch_id: str) -> dict[str, object]:
        import json as _json

        row = self._database.execute(
            "SELECT payload_json FROM events WHERE aggregate_type = 'account_switch' "
            "AND event_type = 'account_switch.begun' AND aggregate_id = ?",
            (switch_id,),
        ).fetchone()
        assert row is not None
        return dict(_json.loads(str(row["payload_json"])))

    async def execute(
        self,
        *,
        cell_id: str,
        session_id: str,
        worker_generation: int,
        source_alias: str,
        destination_alias: str,
    ) -> _FakeSwitchOutcome:
        self.execute_calls.append(destination_alias)
        if destination_alias in self._crash_before_begin_destinations:
            # Sol correction 71a462c7 packet 6 test double: the process
            # dies the instant ``execute`` is entered -- nothing is
            # EVER journaled by the switch for this attempt (no
            # ``account_switch.begun``). The next tick's replay finds
            # the write-ahead intent durable but ``begun_id`` still
            # ``None``.
            raise SimulatedCrash("crashed before account_switch.begun")
        if destination_alias in self._refuse_destinations:
            # Refused by ``execute``'s read-only pre-checks: no ``begun``
            # row, no fenced cell, nothing journaled.
            raise AccountSwitchRefused(
                self._refuse_destinations[destination_alias],
                "fake pre-fence refusal; nothing was written",
            )
        switch_id = self._begin(
            cell_id=cell_id,
            session_id=session_id,
            source_alias=source_alias,
            destination_alias=destination_alias,
        )
        if destination_alias in self._crash_after_begin_destinations:
            # Sol correction 71a462c7 packet 6 test double: the process
            # dies right after ``account_switch.begun`` landed --
            # nothing else is ever journaled for this switch. The next
            # tick's ``_switch_begun_after`` finds exactly this ``begun``
            # row and would resume it.
            raise SimulatedCrash("crashed right after account_switch.begun")
        return self._settle(switch_id, source_alias, destination_alias, cell_id)

    async def resume(self, switch_id: str) -> _FakeSwitchOutcome:
        self.resume_calls.append(switch_id)
        payload = self._begun_payload(switch_id)
        return self._settle(
            switch_id,
            str(payload["source_alias"]),
            str(payload["destination_alias"]),
            str(payload["cell_id"]),
        )

    def _settle(
        self, switch_id: str, source_alias: str, destination_alias: str, cell_id: str
    ) -> _FakeSwitchOutcome:
        if destination_alias in self._seat_grant_revoked_destinations:
            # Sol correction 71a462c7 packet 6, re-routed by b1781394
            # packet 5: the sibling's own identity-verification phase
            # raised ``grant_revoked`` for the SEAT's store (never a
            # terminal, ``switch_id`` unset by that raise site --
            # exactly ``account_switch.py``'s real shape); the switch is
            # left open at ``begun``, nothing else written. ``origin``
            # is ``"seat"``, but the DETAIL wording deliberately leads
            # with "destination" -- the former string-parsing classifier
            # would have misrouted this as destination-side; typed
            # ``origin`` routing must not care.
            raise _OriginAccountSwitchRefused(
                "grant_revoked",
                f"destination-shaped diagnostic text naming {destination_alias!r} "
                f"first, even though this is actually seat {source_alias!r}'s "
                "own store: a fresh native probe reports it logged out; its "
                "grant is revoked; nothing was written or deleted",
                origin="seat",
            )
        if destination_alias in self._source_grant_revoked_destinations:
            # Sol correction b1781394 packet 5's own trigger case: the
            # full-credential SOURCE store -- the seat's own account's
            # canonical/preserved grant -- is revoked. ``origin`` is
            # ``"source"``, routed to the SAME ``login_expired`` path as
            # ``"seat"``. The detail wording opens with "the full-
            # credential source", the EXACT wording the correction
            # names as the one the former ``_grant_revoked_is_seat_side``
            # string parser misrouted (it does not start with "seat").
            raise _OriginAccountSwitchRefused(
                "grant_revoked",
                "the full-credential source (seat "
                f"{source_alias!r}'s own preserved account) reports it "
                "logged out on a fresh native probe: its grant is revoked; "
                "nothing was written or deleted",
                origin="source",
            )
        if destination_alias in self._destination_grant_revoked_destinations:
            # Destination-side: ``origin`` is ``"destination"``, but the
            # DETAIL wording deliberately leads with "the seat's store"
            # -- misleading wording that must stay a plain destination-
            # scoped skip anyway, never routed to ``login_expired``,
            # because routing reads ``origin`` alone.
            raise _OriginAccountSwitchRefused(
                "grant_revoked",
                f"the seat's own text naming {source_alias!r} first, even "
                f"though this is actually destination {destination_alias!r}'s "
                "credential store: it holds neither an access nor a refresh "
                "token (a revoked or blanked grant); nothing was written or "
                "deleted",
                origin="destination",
            )
        if destination_alias in self._unknown_origin_grant_revoked_destinations:
            # No ``origin`` attribute at all -- exactly what every real
            # ``AccountSwitch`` raise site looks like today, before M1
            # lands the field. Must fail closed to the SAME
            # ``login_expired``-style hold as a proven seat/source
            # revocation, never destination-scoped, never
            # ``capacity_wait``.
            raise AccountSwitchRefused(
                "grant_revoked",
                "an origin-less refusal with arbitrary wording that names "
                "neither a seat nor a destination",
            )
        if destination_alias in self._deadline_destinations:
            # Zero writes: the shared deadline expired inside a port
            # call, before any new durable fact about this switch.
            raise _TerminalAccountSwitchRefused(
                "deadline_exhausted",
                "the shared deadline expired before this attempt finished",
                terminal=None,
                switch_id=switch_id,
            )
        if destination_alias in self._hold_destinations:
            with self._database.transaction() as connection:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="account_switch.rollback_restore_failed",
                        aggregate_type="account_switch",
                        aggregate_id=switch_id,
                        payload={
                            "seat_alias": source_alias,
                            "destination_alias": destination_alias,
                            "failure": "boom",
                        },
                    ),
                )
            raise _TerminalAccountSwitchRefused(
                "rollback_restore_failed",
                "the preserved credential could not be restored",
                terminal=None,
                switch_id=switch_id,
            )
        if destination_alias in self._login_destinations:
            with self._database.transaction() as connection:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="account_switch.superseded_by_login",
                        aggregate_type="account_switch",
                        aggregate_id=switch_id,
                        payload={
                            "seat_alias": source_alias,
                            "destination_alias": destination_alias,
                            "destination_kind": "seat",
                            "context": "adopt_intent",
                        },
                    ),
                )
                self._events.append(
                    connection,
                    EventInput(
                        event_type="account_switch.abandoned",
                        aggregate_type="account_switch",
                        aggregate_id=switch_id,
                        payload={
                            "cell_id": cell_id,
                            "seat_alias": source_alias,
                            "destination_alias": destination_alias,
                            "by": "account_switch",
                            "reason": "seat_store_changed_by_login",
                        },
                    ),
                )
            if self._crash_after_supersede:
                self._crash_after_supersede = False
                raise SimulatedCrash("crashed after the login supersede journal")
            raise _TerminalAccountSwitchRefused(
                "seat_store_changed_by_login",
                "a verified manual login superseded this switch",
                terminal="abandoned",
                switch_id=switch_id,
            )
        if destination_alias in self._abandon_destinations:
            with self._database.transaction() as connection:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="account_switch.abandoned",
                        aggregate_type="account_switch",
                        aggregate_id=switch_id,
                        payload={
                            "cell_id": cell_id,
                            "seat_alias": source_alias,
                            "destination_alias": destination_alias,
                            "by": "watchdog",
                            "reason": "barrier_failed",
                            "barrier_reason": "auth_status_unhealthy",
                        },
                    ),
                )
            raise _TerminalAccountSwitchRefused(
                "barrier_failed",
                "the adoption barrier failed; the seat's preserved "
                "credential was restored",
                terminal="abandoned",
                switch_id=switch_id,
            )
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="account_switch.completed",
                    aggregate_type="account_switch",
                    aggregate_id=switch_id,
                    payload={
                        "seat_alias": source_alias,
                        "destination_alias": destination_alias,
                        "cell_id": cell_id,
                    },
                ),
            )
        return _FakeSwitchOutcome(
            ok=True,
            switch_id=switch_id,
            phase="completed",
            seat_alias=source_alias,
            destination_alias=destination_alias,
            cell_id=cell_id,
            replay=False,
            detail="switched",
        )


def _abandoning_watchdog(
    database: Database,
    registry: ProfileRegistry,
    *,
    bindings: CmuxSurfaceBindings,
    port: FakePort,
    cells: ProjectCellService,
    worker_generation: int,
    abandon_destinations: frozenset[str] = frozenset(),
    hold_destinations: frozenset[str] = frozenset(),
    deadline_destinations: frozenset[str] = frozenset(),
    login_destinations: frozenset[str] = frozenset(),
    refuse_destinations: dict[str, str] | None = None,
    crash_after_supersede: bool = False,
    seat_grant_revoked_destinations: frozenset[str] = frozenset(),
    source_grant_revoked_destinations: frozenset[str] = frozenset(),
    destination_grant_revoked_destinations: frozenset[str] = frozenset(),
    unknown_origin_grant_revoked_destinations: frozenset[str] = frozenset(),
    crash_after_begin_destinations: frozenset[str] = frozenset(),
    crash_before_begin_destinations: frozenset[str] = frozenset(),
    capacity_wait_seconds: float = DEADLINE_SECONDS,
    now: Callable[[], datetime] | None = None,
    login_probe: SeatLoginProbe | None = None,
) -> tuple[ResponseWatchdog, _AbandoningAccountSwitch]:
    clock = now or (lambda: NOW)
    events = EventStore(database)
    fake_switch = _AbandoningAccountSwitch(
        database,
        events,
        worker_generation=worker_generation,
        abandon_destinations=abandon_destinations,
        hold_destinations=hold_destinations,
        deadline_destinations=deadline_destinations,
        login_destinations=login_destinations,
        refuse_destinations=refuse_destinations,
        crash_after_supersede=crash_after_supersede,
        seat_grant_revoked_destinations=seat_grant_revoked_destinations,
        source_grant_revoked_destinations=source_grant_revoked_destinations,
        destination_grant_revoked_destinations=destination_grant_revoked_destinations,
        unknown_origin_grant_revoked_destinations=(
            unknown_origin_grant_revoked_destinations
        ),
        crash_after_begin_destinations=crash_after_begin_destinations,
        crash_before_begin_destinations=crash_before_begin_destinations,
    )
    pool = ProfilePool(
        registry, now=clock, capacity_evidence=ProfileCapacityEvidence(database)
    )
    watchdog = ResponseWatchdog(
        database,
        events=events,
        bindings=bindings,
        port=port,
        pool=pool,
        cells=cells,
        account_switch=fake_switch,  # type: ignore[arg-type]
        manual_intake=ManualIntakeSignal(
            database=database, bindings=bindings, port=port
        ),
        operator_decisions=OperatorDecisions(database, now=clock),
        deadline_seconds=DEADLINE_SECONDS,
        extension_seconds=EXTENSION_SECONDS,
        max_extensions=RESPONSE_WATCHDOG_MAX_EXTENSIONS,
        capacity_wait_seconds=capacity_wait_seconds,
        now=clock,
        login_probe=login_probe,
    )
    return watchdog, fake_switch


def _remediation_event_types(database: Database, remediation_id: str) -> list[str]:
    rows = database.execute(
        "SELECT event_type FROM events WHERE aggregate_type = "
        "'response_watchdog_remediation' AND aggregate_id = ? ORDER BY sequence",
        (remediation_id,),
    ).fetchall()
    return [str(row["event_type"]) for row in rows]


@pytest.mark.asyncio
async def test_barrier_failure_abandons_then_tries_next_then_exhausts(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """Every destination's barrier fails and rolls back cleanly: each
    abandonment settles its own remediation exactly once (F3(a)/F6),
    the very next tick tries the next untried destination exactly once
    (F3(b)), and once both eligible destinations are exhausted the
    watchdog records a typed ``capacity_wait`` -- never a second
    attempt on either destination, never an unbounded resume/rollback
    cycle (F3)."""

    generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-abandon",
        operation_id="ab" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    _seed_capacity_observation(
        database, "max-c", state="available", observed_at=NOW - timedelta(hours=1)
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog, fake_switch = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        abandon_destinations=frozenset({"max-b", "max-c"}),
    )
    correlation_id = correlation_id_for_channel_event("evt-abandon")

    assert await watchdog.tick() == (correlation_id,)  # -> limit
    # -> switch_intended, switch_abandoned (max-b)
    assert await watchdog.tick() == (correlation_id,)
    # -> switch_intended, switch_abandoned (max-c)
    assert await watchdog.tick() == (correlation_id,)
    assert await watchdog.tick() == (correlation_id,)  # -> capacity_wait: exhausted

    assert fake_switch.execute_calls == ["max-b", "max-c"]
    assert fake_switch.resume_calls == []
    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "switch_abandoned",
        "switch_intended",
        "switch_abandoned",
        "capacity_wait",
    ]

    r0 = remediation_id_for(
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        account_epoch="initial",
    )
    r1 = remediation_id_for(
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        account_epoch="abandoned:fake-switch-1",
    )
    assert _remediation_event_types(database, r0) == [
        "response_watchdog.switch_intended",
        "response_watchdog.switch_settled",
    ]
    assert _remediation_event_types(database, r1) == [
        "response_watchdog.switch_intended",
        "response_watchdog.switch_settled",
    ]
    assert _count_events(database, event_type="response_watchdog.switch_settled") == 2
    assert open_switch_for_cell(database, CELL_ID) is None

    # A further tick (deadline not yet due) is a zero-write no-op.
    before = _all_event_count(database)
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before


@pytest.mark.asyncio
async def test_replay_between_abandoned_and_settle_writes_one_settle_event(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """``AccountSwitch`` durably abandons (barrier failed, rollback
    restored), then the process dies before the watchdog's own
    ``switch_abandoned``/``switch_settled`` commits. Replay recognizes
    the abandonment through the seat's ``abandoned:<switch_id>`` epoch
    and settles the pending intent exactly once -- without calling
    ``execute``/``resume`` again."""

    generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-crash-abandon",
        operation_id="ca" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog, fake_switch = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        abandon_destinations=frozenset({"max-b"}),
    )
    correlation_id = correlation_id_for_channel_event("evt-crash-abandon")

    assert await watchdog.tick() == (correlation_id,)  # -> limit

    class _SimulatedCrash(RuntimeError):
        pass

    async def _execute_then_crash(**kwargs: object) -> object:
        # Journal exactly what the real (and this fake's own) abandon
        # path durably commits -- ``account_switch.begun`` then
        # ``.abandoned`` -- then crash before ``AccountSwitch`` itself
        # ever raises back to the caller: the durable fact lands, but
        # this watchdog never sees the exception (nor writes its own
        # ``switch_abandoned``/``switch_settled``) this tick.
        destination_alias = str(kwargs["destination_alias"])
        fake_switch.execute_calls.append(destination_alias)
        switch_id = fake_switch._begin(
            cell_id=str(kwargs["cell_id"]),
            session_id=str(kwargs["session_id"]),
            source_alias=str(kwargs["source_alias"]),
            destination_alias=destination_alias,
        )
        with database.transaction() as connection:
            EventStore(database).append(
                connection,
                EventInput(
                    event_type="account_switch.abandoned",
                    aggregate_type="account_switch",
                    aggregate_id=switch_id,
                    payload={
                        "cell_id": str(kwargs["cell_id"]),
                        "seat_alias": str(kwargs["source_alias"]),
                        "destination_alias": destination_alias,
                        "by": "watchdog",
                        "reason": "barrier_failed",
                    },
                ),
            )
        raise _SimulatedCrash("crashed after account_switch.abandoned")

    fake_switch.execute = _execute_then_crash  # type: ignore[assignment]
    with pytest.raises(_SimulatedCrash):
        await watchdog.tick()

    assert _outcomes(database, correlation_id) == ["limit", "switch_intended"]
    assert _count_events(database, event_type="account_switch.abandoned") == 1
    assert _count_events(database, event_type="response_watchdog.switch_settled") == 0

    # Replay: a fresh tick over the same durable state, no further
    # execute()/resume() call needed -- the epoch-moved path settles it.
    result = await watchdog.tick()
    assert result == (correlation_id,)
    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "switch_abandoned",
    ]
    assert _count_events(database, event_type="response_watchdog.switch_settled") == 1
    assert fake_switch.execute_calls == ["max-b"]
    assert fake_switch.resume_calls == []

    # A second replay from the same settled state writes nothing more
    # for this destination's own settlement (a fresh intent for the
    # next destination is a separate, later tick).
    settled = database.execute(
        "SELECT payload_json FROM events WHERE aggregate_type = 'response_watchdog' "
        "AND json_extract(payload_json, '$.outcome') = 'switch_abandoned'"
    ).fetchone()
    import json as _json

    payload = _json.loads(str(settled["payload_json"]))
    assert payload["reason"] == "barrier_failed"
    assert payload["destination_alias"] == "max-b"


@pytest.mark.asyncio
async def test_rollback_restore_failed_holds_with_zero_external_effects(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """``rollback_restore_failed`` is a held cell (F3(c)): one typed
    ``switch_held`` outcome, the switch stays open (never abandoned,
    never resumed again), and three further ticks past the backoff
    deadline make zero additional ``execute``/``resume`` calls -- the
    durable recheck reads the unchanged ``account_switch`` event log
    instead."""

    generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-held",
        operation_id="he" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    clock = Clock(NOW)
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog, fake_switch = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        hold_destinations=frozenset({"max-b"}),
        capacity_wait_seconds=DEADLINE_SECONDS,
        now=clock,
    )
    correlation_id = correlation_id_for_channel_event("evt-held")

    assert await watchdog.tick() == (correlation_id,)  # -> limit
    result = await watchdog.tick()  # -> switch_intended, switch_held
    assert result == (correlation_id,)
    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "switch_held",
    ]
    assert fake_switch.execute_calls == ["max-b"]
    assert fake_switch.resume_calls == []
    assert open_switch_for_cell(database, CELL_ID) is not None
    assert _count_events(database, event_type="response_watchdog.switch_settled") == 0

    for _ in range(3):
        clock.advance(DEADLINE_SECONDS + 1)
        before = _all_event_count(database)
        result = await watchdog.tick()
        assert result == ()
        assert _all_event_count(database) == before

    assert fake_switch.execute_calls == ["max-b"]
    assert fake_switch.resume_calls == []
    assert open_switch_for_cell(database, CELL_ID) is not None
    assert _count_events(database, event_type="response_watchdog.switch_settled") == 0


@pytest.mark.asyncio
async def test_deadline_exhausted_holds_with_zero_writes_and_zero_external_effects(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """``deadline_exhausted`` (the shared per-attempt ``Deadline``
    expired inside a port call) is a held cell exactly like
    ``rollback_restore_failed``, even though it makes ZERO writes to
    ``account_switch`` at all: the switch stays at its last durable
    phase (``begun``), one typed ``switch_held`` outcome is recorded,
    and further ticks make zero additional ``execute``/``resume``
    calls."""

    generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-deadline",
        operation_id="de" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    clock = Clock(NOW)
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog, fake_switch = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        deadline_destinations=frozenset({"max-b"}),
        capacity_wait_seconds=DEADLINE_SECONDS,
        now=clock,
    )
    correlation_id = correlation_id_for_channel_event("evt-deadline")

    assert await watchdog.tick() == (correlation_id,)  # -> limit
    result = await watchdog.tick()  # -> switch_intended, switch_held
    assert result == (correlation_id,)
    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "switch_held",
    ]
    assert fake_switch.execute_calls == ["max-b"]
    assert fake_switch.resume_calls == []
    # Zero writes beyond the ``begun`` event the fake's own ``execute``
    # unconditionally journals before it ever checks the deadline.
    assert _count_events(database, event_type="account_switch.begun") == 1
    assert (
        _count_events(database, event_type="account_switch.rollback_restore_failed")
        == 0
    )
    assert _count_events(database, event_type="account_switch.abandoned") == 0
    assert open_switch_for_cell(database, CELL_ID) is not None
    assert _count_events(database, event_type="response_watchdog.switch_settled") == 0

    for _ in range(3):
        clock.advance(DEADLINE_SECONDS + 1)
        before = _all_event_count(database)
        result = await watchdog.tick()
        assert result == ()
        assert _all_event_count(database) == before

    assert fake_switch.execute_calls == ["max-b"]
    assert fake_switch.resume_calls == []
    assert open_switch_for_cell(database, CELL_ID) is not None


# --- INFRA-393 slice 2: HARNESS_PACKET_READY (ClaudeCodeSeatAdapter) -------
#
# The watchdog's own copy of the packet-source table (``_PACKET_SOURCES``,
# mirroring ``lead_intake._PACKET_SOURCES`` one-for-one) now also covers
# a dispatched seat packet: outstanding exactly while its own
# ``seat_packets.state`` is 'published', settled once
# ``ClaudeCodeSeatAdapter.receive`` moves it to 'received'. Deliberately
# ``HARNESS_``, not ``HERMES_`` -- the operator's corrected system name --
# alongside the four untouched legacy ``HERMES_`` kinds this module
# otherwise tests throughout.


def _seed_seat_packet(
    database: Database,
    *,
    packet_id: str,
    cell_id: str = CELL_ID,
    session_id: str = SESSION_ID,
    state: str = "published",
    created_at: datetime,
) -> None:
    stamp = created_at.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO seat_packets(packet_id, packet_type, project_key, "
            "role, seat_id, seat_generation, session_id, subject_ref, "
            "dispatch_key, body, body_sha256, state, created_at) VALUES "
            "(?, 'review', ?, 'merger', ?, 1, ?, 'subject', ?, 'body', "
            "'sha', ?, ?)",
            (
                packet_id,
                PROJECT_KEY,
                cell_id,
                session_id,
                packet_id + "0" * 8,
                state,
                stamp,
            ),
        )


def test_packet_ready_is_in_the_watchdogs_own_packet_sources() -> None:
    from hermes_orchestrator.lead_intake import PACKET_READY
    from hermes_orchestrator.response_watchdog import _PACKET_SOURCES

    assert PACKET_READY in _PACKET_SOURCES
    table, column, predicate = _PACKET_SOURCES[PACKET_READY]
    assert table == "seat_packets"
    assert column == "packet_id"
    assert predicate == "packet.state = 'published'"


def test_watchdog_sees_an_outstanding_published_seat_packet(
    database: Database,
) -> None:
    from hermes_orchestrator.lead_intake import PACKET_READY
    from hermes_orchestrator.response_watchdog import _packet_outstanding_on

    packet_id = "f" * 32
    _seed_seat_packet(database, packet_id=packet_id, created_at=NOW)
    _seed_channel_event(
        database,
        event_id="evt-393",
        kind=PACKET_READY,
        packet_id=packet_id,
        published_at=NOW,
    )

    assert _packet_outstanding_on(database, PACKET_READY, packet_id) is True

    rows = database.execute(
        "SELECT kind, packet_id, cell_id, session_id "
        "FROM channel_events WHERE kind = ?",
        (PACKET_READY,),
    ).fetchall()
    assert [
        (r["kind"], r["packet_id"], r["cell_id"], r["session_id"]) for r in rows
    ] == [(PACKET_READY, packet_id, CELL_ID, SESSION_ID)]


def test_watchdog_no_longer_sees_a_received_seat_packet_as_outstanding(
    database: Database,
) -> None:
    from hermes_orchestrator.lead_intake import PACKET_READY
    from hermes_orchestrator.response_watchdog import _packet_outstanding_on

    packet_id = "1" * 32
    _seed_seat_packet(
        database, packet_id=packet_id, state="received", created_at=NOW
    )

    assert _packet_outstanding_on(database, PACKET_READY, packet_id) is False


def test_watchdogs_outstanding_deliveries_sql_includes_a_published_seat_packet(
    database: Database,
) -> None:
    from hermes_orchestrator.lead_intake import PACKET_READY
    from hermes_orchestrator.response_watchdog import _OUTSTANDING_DELIVERIES_SQL

    packet_id = "2" * 32
    _seed_seat_packet(database, packet_id=packet_id, created_at=NOW)
    _seed_channel_event(
        database,
        event_id="evt-394",
        kind=PACKET_READY,
        packet_id=packet_id,
        published_at=NOW,
    )

    rows = database.execute(_OUTSTANDING_DELIVERIES_SQL).fetchall()

    assert [
        (r["kind"], r["packet_id"]) for r in rows
    ] == [(PACKET_READY, packet_id)]


# --------------------------------------------------------------------------
# INFRA-388 slice D: login expiry and the new AccountSwitch refusals
# --------------------------------------------------------------------------

LOGGED_IN = AuthStatus(
    logged_in=True,
    auth_method="claude.ai",
    api_provider="firstParty",
    subscription_type="max",
)
LOGGED_OUT = AuthStatus(
    logged_in=False, auth_method=None, api_provider=None, subscription_type=None
)


class _TogglingBarrier:
    """The ``_succeeding_barrier`` double with a MUTABLE structured
    ``auth_status`` answer (``status``): the watchdog's login probe reads
    exactly this result and nothing else. Everything the switch itself
    needs (poll catch-up, inference) is delegated unchanged."""

    def __init__(self, inner: FakeBarrier) -> None:
        self._inner = inner
        self.status = LOGGED_IN
        self.auth_status_calls: list[dict[str, str]] = []

    def observe_wait(self, seconds: float) -> None:
        self._inner.observe_wait(seconds)

    def auth_status(self, profile_env: dict[str, str]) -> AuthStatus:
        self.auth_status_calls.append(dict(profile_env))
        return self.status

    async def bounded_inference(
        self, pane_ref: CmuxSurfaceRef, *, deadline: object = None
    ) -> str:
        return await self._inner.bounded_inference(pane_ref, deadline=deadline)

    @property
    def bounded_calls(self) -> list[CmuxSurfaceRef]:
        return self._inner.bounded_calls


def _last_watchdog_payload(
    database: Database, correlation_id: str
) -> dict[str, object]:
    import json as _json

    row = database.execute(
        "SELECT payload_json FROM events WHERE aggregate_type = 'response_watchdog' "
        "AND aggregate_id = ? ORDER BY sequence DESC LIMIT 1",
        (correlation_id,),
    ).fetchone()
    assert row is not None
    return dict(_json.loads(str(row["payload_json"])))


def _decision_rows(database: Database) -> list[tuple[str, str]]:
    rows = database.execute(
        "SELECT category, status FROM operator_decisions ORDER BY rowid"
    ).fetchall()
    return [(str(row["category"]), str(row["status"])) for row in rows]


def _resolve(database: Database, decision_id: str, status: str) -> None:
    OperatorDecisions(database, now=lambda: NOW).resolve(
        decision_id,
        status=status,
        answer="operator answer",
        source_message="operator: resolved",
    )


def _all_payload_text(database: Database) -> str:
    rows = database.execute("SELECT payload_json FROM events").fetchall()
    return "\n".join(str(row["payload_json"]) for row in rows)


@pytest.mark.asyncio
async def test_logged_out_seat_records_login_expired_without_capacity_row_or_switch(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """A seat whose native login has expired yields ONE durable
    ``login_expired`` outcome (seat alias only) and ONE operator
    decision: no pane classification, no capacity observation, no
    switch intent, no ``AccountSwitch`` call -- login expiry is never a
    usage limit, whatever the pane shows. The delivery then stays
    fail-closed on the decision; approving it once the seat is logged in
    again re-arms one ordinary inspection.

    The logged-out pane RENDERING is deliberately NOT fabricated here:
    the pane carries a usage-limit line, and the login state comes from
    the barrier's STRUCTURED ``auth_status`` result (a fake barrier
    answering ``logged_in=False``) -- the only evidence the watchdog
    consults. A live capture of what a logged-out seat actually renders
    is still owed (INFRA-388 V0); it must never become a parser input."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-login",
        operation_id="c1" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    seat_dir = registry.get("max-a").config_dir
    credential_store = FakeCredentialStore(
        {
            seat_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    barrier = _TogglingBarrier(
        _succeeding_barrier(seat_dir, registry.get("max-b").config_dir)
    )
    barrier.status = LOGGED_OUT
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=credential_store,
        barrier=barrier,  # type: ignore[arg-type]
    )
    correlation_id = correlation_id_for_channel_event("evt-login")
    seat = _seat_snapshot_on(database, CELL_ID, SESSION_ID)
    assert seat is not None
    before = _all_event_count(database)

    assert await watchdog.tick() == (correlation_id,)

    assert _outcomes(database, correlation_id) == ["login_expired"]
    assert _all_event_count(database) == before + 1
    assert port.screen_reads == 0
    assert _capacity_observation_count(database, profile_alias="max-a") == 0
    assert (
        int(database.scalar("SELECT count(*) FROM profile_capacity_observations"))
        == 1
    )
    assert _count_events(database, event_type="response_watchdog.switch_intended") == 0
    assert _count_events(database, event_type="account_switch.begun") == 0
    assert barrier.auth_status_calls == [{"CLAUDE_CONFIG_DIR": str(seat_dir)}]
    assert barrier.bounded_calls == []
    assert credential_store.write_calls == []
    assert _decision_rows(database) == [("response_watchdog_login_expired", "pending")]
    decision_id = _pending_decision_id(database)
    assert _last_watchdog_payload(database, correlation_id) == {
        "event_id": "evt-login",
        "kind": CONTROL_READY,
        "packet_id": "c1" * 16,
        "cell_id": CELL_ID,
        "session_id": SESSION_ID,
        "published_at": PAST_PUBLISHED_AT.isoformat(),
        "outcome": "login_expired",
        "limit_kind": None,
        "next_deadline_at": None,
        "detail": (
            "seat max-a is not logged in; no capacity observation was recorded "
            "and no switch was intended"
        ),
        "decision_id": decision_id,
        "seat_alias": "max-a",
        "seat": seat.as_payload(),
        "account_epoch": "initial",
        "remediation_id": None,
        "origin": None,
    }
    text = _all_payload_text(database)
    for secret in (SEAT_TOKEN, SEAT_REFRESH, DEST_TOKEN, DEST_REFRESH):
        assert secret not in text
    assert "example.invalid" not in text

    # Pending decision: zero writes, no second probe, no second decision.
    before = _all_event_count(database)
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before
    assert len(barrier.auth_status_calls) == 1
    assert _decision_rows(database) == [("response_watchdog_login_expired", "pending")]

    # The operator logs the seat back in and approves: one ``rearmed``,
    # then the ordinary inspection classifies the pane (capacity row
    # now), switches, and nudges exactly once.
    barrier.status = LOGGED_IN
    _resolve(database, decision_id, "approved")
    assert await watchdog.tick() == (correlation_id,)  # -> rearmed
    assert await watchdog.tick() == (correlation_id,)  # -> limit
    assert _outcomes(database, correlation_id) == ["login_expired", "rearmed", "limit"]
    assert port.screen_reads == 1
    assert _capacity_observation_count(database, profile_alias="max-a") == 1
    assert await watchdog.tick() == (correlation_id,)  # -> switched
    assert await watchdog.tick() == (correlation_id,)  # -> retry_nudged
    assert _outcomes(database, correlation_id) == [
        "login_expired",
        "rearmed",
        "limit",
        "switch_intended",
        "switched",
        "nudge_intended",
        "retry_nudged",
    ]
    assert len(port.envelopes) == 1
    assert _decision_rows(database) == [("response_watchdog_login_expired", "approved")]


@pytest.mark.asyncio
async def test_login_expiry_after_the_limit_is_caught_before_the_switch_intent(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """The cap was observed while the seat was logged in (``limit`` and
    its capacity row); the login expires before the switch phase. The
    probe runs BEFORE ``switch_intended`` is committed: ``login_expired``
    with the remediation named, no intent, no ``begun`` row, no second
    capacity row, one decision; a rejection closes the delivery
    ``operator_declined`` with nothing automatic ever again."""

    generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-login-2",
        operation_id="c2" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    seat_dir = registry.get("max-a").config_dir
    credential_store = FakeCredentialStore(
        {
            seat_dir: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    barrier = _TogglingBarrier(
        _succeeding_barrier(seat_dir, registry.get("max-b").config_dir)
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=credential_store,
        barrier=barrier,  # type: ignore[arg-type]
    )
    correlation_id = correlation_id_for_channel_event("evt-login-2")

    assert await watchdog.tick() == (correlation_id,)  # -> limit
    assert _capacity_observation_count(database, profile_alias="max-a") == 1
    assert barrier.auth_status_calls == [{"CLAUDE_CONFIG_DIR": str(seat_dir)}]

    barrier.status = LOGGED_OUT
    before = _all_event_count(database)
    assert await watchdog.tick() == (correlation_id,)  # -> login_expired

    assert _outcomes(database, correlation_id) == ["limit", "login_expired"]
    assert _all_event_count(database) == before + 1
    assert _count_events(database, event_type="response_watchdog.switch_intended") == 0
    assert _count_events(database, event_type="account_switch.begun") == 0
    assert _capacity_observation_count(database, profile_alias="max-a") == 1
    assert len(barrier.auth_status_calls) == 2
    assert credential_store.write_calls == []
    payload = _last_watchdog_payload(database, correlation_id)
    assert payload["remediation_id"] == remediation_id_for(
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        account_epoch="initial",
    )
    assert (payload["seat_alias"], payload["account_epoch"]) == ("max-a", "initial")
    assert _decision_rows(database) == [("response_watchdog_login_expired", "pending")]
    decision_id = _pending_decision_id(database)

    before = _all_event_count(database)
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before

    _resolve(database, decision_id, "rejected")
    assert await watchdog.tick() == (correlation_id,)  # -> operator_declined
    assert _outcomes(database, correlation_id) == [
        "limit",
        "login_expired",
        "operator_declined",
    ]
    before = _all_event_count(database)
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before
    assert len(barrier.auth_status_calls) == 2
    assert port.envelopes == []


@pytest.mark.asyncio
async def test_login_supersede_settles_the_remediation_without_retry_or_decision(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """``seat_store_changed_by_login`` (``terminal="abandoned"``): the
    switch found a VERIFIED manual login and superseded itself. The
    intent is settled ``superseded_by_login`` exactly once, the outcome
    records the sibling's own ``abandoned:`` epoch, NO decision is
    raised and NO other destination is tried (max-c stays eligible and
    untouched); the seat continues on its verified login and the
    still-unprocessed message gets exactly one nudge."""

    generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-super",
        operation_id="c3" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    for alias in ("max-b", "max-c"):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(hours=1)
        )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog, fake_switch = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        login_destinations=frozenset({"max-b"}),
    )
    correlation_id = correlation_id_for_channel_event("evt-super")
    r0 = remediation_id_for(
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        account_epoch="initial",
    )

    assert await watchdog.tick() == (correlation_id,)  # -> limit
    assert await watchdog.tick() == (correlation_id,)  # -> intent, superseded

    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "superseded_by_login",
    ]
    assert fake_switch.execute_calls == ["max-b"]
    assert fake_switch.resume_calls == []
    assert _remediation_event_types(database, r0) == [
        "response_watchdog.switch_intended",
        "response_watchdog.switch_settled",
    ]
    settled = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'response_watchdog.switch_settled'"
    ).fetchall()
    import json as _json

    assert [_json.loads(str(row["payload_json"])) for row in settled] == [
        {
            "remediation_id": r0,
            "switch_id": "fake-switch-1",
            "phase": "superseded_by_login",
            "settled_by": correlation_id,
        }
    ]
    payload = _last_watchdog_payload(database, correlation_id)
    assert {
        key: payload[key]
        for key in (
            "outcome",
            "switch_id",
            "seat_alias",
            "destination_alias",
            "remediation_id",
            "shared",
            "terminal",
            "reason",
            "account_epoch",
        )
    } == {
        "outcome": "superseded_by_login",
        "switch_id": "fake-switch-1",
        "seat_alias": "max-a",
        "destination_alias": "max-b",
        "remediation_id": r0,
        "shared": False,
        "terminal": "abandoned",
        "reason": "seat_store_changed_by_login",
        "account_epoch": "abandoned:fake-switch-1",
    }
    assert _decision_rows(database) == []
    assert open_switch_for_cell(database, CELL_ID) is None
    assert _count_events(database, event_type="account_switch.abandoned") == 1

    # Next phase: exactly one nudge, then terminal -- never a retry.
    assert await watchdog.tick() == (correlation_id,)  # -> retry_nudged
    assert _outcomes(database, correlation_id)[-1] == "retry_nudged"
    assert len(port.envelopes) == 1
    before = _all_event_count(database)
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before
    assert fake_switch.execute_calls == ["max-b"]
    assert _decision_rows(database) == []


@pytest.mark.asyncio
async def test_replay_after_login_supersede_attributes_the_epoch_once(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """Crash between the sibling's supersede journal (``superseded_by_
    login`` + ``abandoned`` with reason ``seat_store_changed_by_login``)
    and the watchdog's own commit: the next tick attributes the moved
    ``abandoned:`` epoch from the journaled reason as ONE
    ``superseded_by_login`` outcome with ONE settlement -- never as a
    ``switch_abandoned`` that would try the next destination."""

    generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-super-crash",
        operation_id="c4" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    for alias in ("max-b", "max-c"):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(hours=1)
        )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog, fake_switch = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        login_destinations=frozenset({"max-b"}),
        crash_after_supersede=True,
    )
    correlation_id = correlation_id_for_channel_event("evt-super-crash")
    r0 = remediation_id_for(
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        account_epoch="initial",
    )

    assert await watchdog.tick() == (correlation_id,)  # -> limit
    with pytest.raises(SimulatedCrash):
        await watchdog.tick()  # intent committed, sibling journaled, crash
    assert _outcomes(database, correlation_id) == ["limit", "switch_intended"]
    assert _remediation_event_types(database, r0) == [
        "response_watchdog.switch_intended"
    ]

    # Restart: a fresh instance sees the moved epoch and its reason.
    watchdog, fake_switch_2 = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        login_destinations=frozenset({"max-b"}),
    )
    assert await watchdog.tick() == (correlation_id,)

    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "superseded_by_login",
    ]
    payload = _last_watchdog_payload(database, correlation_id)
    assert (payload["shared"], payload["account_epoch"], payload["switch_id"]) == (
        True,
        "abandoned:fake-switch-1",
        "fake-switch-1",
    )
    assert _remediation_event_types(database, r0) == [
        "response_watchdog.switch_intended",
        "response_watchdog.switch_settled",
    ]
    assert fake_switch.execute_calls == ["max-b"]
    assert fake_switch_2.execute_calls == [] and fake_switch_2.resume_calls == []
    assert _decision_rows(database) == []

    # Replay of the replay: nudge once, then nothing.
    assert await watchdog.tick() == (correlation_id,)  # -> retry_nudged
    before = _all_event_count(database)
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before
    assert (
        _count_events(database, event_type="response_watchdog.switch_settled") == 1
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "canonical_store_protected",
        "alias_reassigned",
        "canonical_credential_incomplete",
    ],
)
async def test_destination_refusal_raises_one_decision_and_is_never_retried(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    reason: str,
) -> None:
    """``canonical_store_protected`` / ``alias_reassigned`` on max-b:
    one ``destination_refused`` outcome, ONE operator decision, max-b
    recorded as tried; nothing automatic happens while the decision is
    pending (max-c stays untouched). After the operator approves, the
    re-armed inspection proceeds to the NEXT destination (max-c) and
    never touches max-b again; the decision count stays one."""

    generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-dest",
        operation_id="c5" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    for alias in ("max-b", "max-c"):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(hours=1)
        )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog, fake_switch = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        refuse_destinations={"max-b": reason},
    )
    correlation_id = correlation_id_for_channel_event("evt-dest")
    r0 = remediation_id_for(
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        account_epoch="initial",
    )
    seat = _seat_snapshot_on(database, CELL_ID, SESSION_ID)
    assert seat is not None

    assert await watchdog.tick() == (correlation_id,)  # -> limit
    assert await watchdog.tick() == (correlation_id,)  # -> intent, refused

    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "destination_refused",
    ]
    assert fake_switch.execute_calls == ["max-b"]
    assert _count_events(database, event_type="account_switch.begun") == 0
    assert _decision_rows(database) == [
        ("response_watchdog_destination_refused", "pending")
    ]
    decision_id = _pending_decision_id(database)
    payload = _last_watchdog_payload(database, correlation_id)
    assert {
        key: payload[key]
        for key in (
            "decision_id",
            "switch_id",
            "seat_alias",
            "destination_alias",
            "remediation_id",
            "reason",
            "seat",
            "account_epoch",
            "attempted_destinations",
            "next_deadline_at",
        )
    } == {
        "decision_id": decision_id,
        "switch_id": "unknown",
        "seat_alias": "max-a",
        "destination_alias": "max-b",
        "remediation_id": r0,
        "reason": reason,
        "seat": seat.as_payload(),
        "account_epoch": "initial",
        "attempted_destinations": ["max-b"],
        "next_deadline_at": None,
    }
    # The intent stays pending (nothing settled it) and nothing is
    # retried while the decision is pending.
    assert _remediation_event_types(database, r0) == [
        "response_watchdog.switch_intended"
    ]
    before = _all_event_count(database)
    assert await watchdog.tick() == ()
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before
    assert fake_switch.execute_calls == ["max-b"]

    _resolve(database, decision_id, "approved")
    assert await watchdog.tick() == (correlation_id,)  # -> rearmed
    assert await watchdog.tick() == (correlation_id,)  # -> limit
    assert await watchdog.tick() == (correlation_id,)  # -> joined, switched (max-c)
    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "destination_refused",
        "rearmed",
        "limit",
        "switch_intended",
        "switched",
    ]
    assert fake_switch.execute_calls == ["max-b", "max-c"]
    switched = _last_watchdog_payload(database, correlation_id)
    assert switched["destination_alias"] == "max-c"
    assert _remediation_event_types(database, r0) == [
        "response_watchdog.switch_intended",
        "response_watchdog.switch_settled",
    ]
    assert _decision_rows(database) == [
        ("response_watchdog_destination_refused", "approved")
    ]


@pytest.mark.asyncio
async def test_account_identity_unverified_retries_once_then_raises_one_decision(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """``account_identity_unverified`` on the only eligible destination:
    attempt 1 records ``identity_unverified`` with a backoff deadline and
    NO decision; before the deadline nothing happens; after it the SAME
    destination is retried exactly once; attempt 2 raises ONE operator
    decision and holds the delivery. Zero ``begun`` rows throughout."""

    generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-unverified",
        operation_id="c6" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    clock = Clock(NOW)
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog, fake_switch = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        refuse_destinations={"max-b": "account_identity_unverified"},
        now=clock,
    )
    correlation_id = correlation_id_for_channel_event("evt-unverified")
    r0 = remediation_id_for(
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        account_epoch="initial",
    )

    assert await watchdog.tick() == (correlation_id,)  # -> limit
    assert await watchdog.tick() == (correlation_id,)  # -> intent, attempt 1

    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "identity_unverified",
    ]
    first = _last_watchdog_payload(database, correlation_id)
    assert (first["attempt"], first["decision_id"], first["destination_alias"]) == (
        1,
        None,
        "max-b",
    )
    assert first["next_deadline_at"] == (
        NOW + timedelta(seconds=DEADLINE_SECONDS)
    ).isoformat()
    assert (first["remediation_id"], first["reason"]) == (
        r0,
        "account_identity_unverified",
    )
    assert _decision_rows(database) == []
    assert fake_switch.execute_calls == ["max-b"]

    # Before the backoff deadline: zero writes, no retry.
    before = _all_event_count(database)
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before
    assert fake_switch.execute_calls == ["max-b"]

    clock.advance(DEADLINE_SECONDS + 1)
    assert await watchdog.tick() == (correlation_id,)  # -> attempt 2, decision

    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "identity_unverified",
        "identity_unverified",
    ]
    second = _last_watchdog_payload(database, correlation_id)
    decision_id = _pending_decision_id(database)
    assert (second["attempt"], second["decision_id"], second["next_deadline_at"]) == (
        2,
        decision_id,
        None,
    )
    assert _decision_rows(database) == [
        ("response_watchdog_identity_unverified", "pending")
    ]
    assert fake_switch.execute_calls == ["max-b", "max-b"]
    assert _count_events(database, event_type="account_switch.begun") == 0
    assert _remediation_event_types(database, r0) == [
        "response_watchdog.switch_intended"
    ]

    # Held: no third attempt however much time passes.
    clock.advance(DEADLINE_SECONDS * 10)
    before = _all_event_count(database)
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before
    assert fake_switch.execute_calls == ["max-b", "max-b"]
    assert _decision_rows(database) == [
        ("response_watchdog_identity_unverified", "pending")
    ]


@pytest.mark.asyncio
async def test_credential_changed_since_probe_is_a_zero_write_cell_scoped_wait(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """``credential_changed_since_probe`` (Sol correction 71a462c7
    packet 2: the live store or its login artifact moved again between
    this step's own probe and its re-read) on the only eligible
    destination: a CELL-SCOPED wait exactly like
    ``seat_store_changed``/``store_in_use`` -- zero writes, no operator
    decision, no capacity row, the destination never recorded as tried
    -- retried every tick, never escalating to a decision however many
    ticks pass (unlike ``account_identity_unverified``), until the
    transient condition clears on its own."""

    generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-changed",
        operation_id="c7" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog, fake_switch = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        refuse_destinations={"max-b": "credential_changed_since_probe"},
    )
    correlation_id = correlation_id_for_channel_event("evt-changed")
    r0 = remediation_id_for(
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        account_epoch="initial",
    )
    assert await watchdog.tick() == (correlation_id,)  # -> limit

    # The pane classification itself is the ONE credential fact this
    # delivery ever records (the provider usage-limit observation); the
    # refusal that follows adds NOTHING further to this table.
    capacity_rows_before = int(
        database.scalar("SELECT count(*) FROM profile_capacity_observations")
    )
    assert await watchdog.tick() == (correlation_id,)  # -> intent, refused, waits

    assert _outcomes(database, correlation_id) == ["limit", "switch_intended"]
    assert fake_switch.execute_calls == ["max-b"]
    assert _decision_rows(database) == []
    assert (
        int(database.scalar("SELECT count(*) FROM profile_capacity_observations"))
        == capacity_rows_before
    )
    assert _remediation_event_types(database, r0) == [
        "response_watchdog.switch_intended"
    ]

    # Every later tick retries the SAME destination -- zero writes, no
    # decision, no escalation, however many ticks pass.
    for _ in range(3):
        before = _all_event_count(database)
        assert await watchdog.tick() == ()
        assert _all_event_count(database) == before
    assert fake_switch.execute_calls == ["max-b", "max-b", "max-b", "max-b"]
    assert _decision_rows(database) == []
    assert (
        int(database.scalar("SELECT count(*) FROM profile_capacity_observations"))
        == capacity_rows_before
    )

    # The transient condition clears (the native probe's own re-read
    # catches up): the very next tick, with no operator ever involved,
    # adopts the SAME destination and switches.
    fake_switch._refuse_destinations.pop("max-b")
    assert await watchdog.tick() == (correlation_id,)  # -> switched

    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "switched",
    ]
    assert fake_switch.execute_calls == ["max-b"] * 5
    assert _remediation_event_types(database, r0) == [
        "response_watchdog.switch_intended",
        "response_watchdog.switch_settled",
    ]
    assert _decision_rows(database) == []


# --------------------------------------------------------------------------
# Sol correction 71a462c7 packet 6: probe seat login on every path that can
# execute a pending switch, and route seat-side grant_revoked to
# login_expired instead of capacity_wait.
# --------------------------------------------------------------------------


class _SequencedLoginProbe:
    """Answers ``answers`` in order, one per call -- the only way to
    give TWO different login answers within a single ``tick()`` call
    (the pre-intent probe and the probe immediately before
    ``AccountSwitch.execute``/``resume`` are separate calls)."""

    def __init__(self, answers: list[bool]) -> None:
        self._answers = list(answers)
        self.calls: list[str] = []

    def logged_in(self, profile_alias: str) -> bool:
        self.calls.append(profile_alias)
        return self._answers.pop(0)


class _RaisingLoginProbe:
    """A probe that always raises -- the existing ``claude auth
    status`` failure shape (a bad exit code, unparsable JSON, ...)."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def logged_in(self, profile_alias: str) -> bool:
        self.calls.append(profile_alias)
        raise RuntimeError("boom: native probe crashed")


class _BlockingLoginProbe:
    """Blocks for ``delay_seconds`` -- longer than the watchdog's own
    bounded probe timeout -- simulating a stuck native ``claude``
    process. ``profiles.py``'s own ``subprocess.run`` has no timeout of
    its own; this double stands in for exactly that gap, off the event
    loop through ``asyncio.to_thread`` same as production."""

    def __init__(self, delay_seconds: float) -> None:
        self._delay_seconds = delay_seconds
        self.calls: list[str] = []

    def logged_in(self, profile_alias: str) -> bool:
        self.calls.append(profile_alias)
        time.sleep(self._delay_seconds)
        return True


def _minimal_watchdog(
    database: Database,
    registry: ProfileRegistry,
    *,
    bindings: CmuxSurfaceBindings,
    port: FakePort,
    cells: ProjectCellService,
    login_probe: SeatLoginProbe,
    login_probe_timeout_seconds: float = RESPONSE_WATCHDOG_LOGIN_PROBE_TIMEOUT_SECONDS,
) -> ResponseWatchdog:
    """A watchdog whose ``AccountSwitch`` is never meant to be called --
    every test using this builder fails the delivery at (or before) the
    login probe, well before any switch phase. ``worker_generation=0``
    is a placeholder: nothing here ever reads it."""

    events = EventStore(database)
    return ResponseWatchdog(
        database,
        events=events,
        bindings=bindings,
        port=port,
        pool=ProfilePool(
            registry,
            now=lambda: NOW,
            capacity_evidence=ProfileCapacityEvidence(database),
        ),
        cells=cells,
        account_switch=_AbandoningAccountSwitch(  # type: ignore[arg-type]
            database, events, worker_generation=0
        ),
        manual_intake=ManualIntakeSignal(
            database=database, bindings=bindings, port=port
        ),
        operator_decisions=OperatorDecisions(database, now=lambda: NOW),
        deadline_seconds=DEADLINE_SECONDS,
        extension_seconds=EXTENSION_SECONDS,
        max_extensions=RESPONSE_WATCHDOG_MAX_EXTENSIONS,
        capacity_wait_seconds=DEADLINE_SECONDS,
        now=lambda: NOW,
        login_probe=login_probe,
        login_probe_timeout_seconds=login_probe_timeout_seconds,
    )


@pytest.mark.asyncio
async def test_seat_side_grant_revoked_during_execute_routes_to_login_expired(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """``AccountSwitch.execute`` raising ``grant_revoked`` with
    ``origin="seat"`` (Sol correction b1781394 packet 5: routed SOLELY
    from the typed ``origin``, never ``detail`` wording -- this
    refusal's own detail text is deliberately shaped to look
    destination-side, to prove routing ignores it) is routed to the
    SAME ``login_expired`` credential path as a probe-detected logout
    -- never ``capacity_wait``, and max-b is never recorded as a tried
    destination (a seat problem, not max-b's): the pending intent stays
    exactly as durable state shows it, unsettled. The journaled
    ``login_expired`` payload preserves ``origin`` verbatim (typed
    serialization)."""

    generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-seat-revoked",
        operation_id="cd" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    for alias in ("max-b", "max-c"):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(hours=1)
        )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog, fake_switch = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        seat_grant_revoked_destinations=frozenset({"max-b"}),
    )
    correlation_id = correlation_id_for_channel_event("evt-seat-revoked")
    r0 = remediation_id_for(
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        account_epoch="initial",
    )

    assert await watchdog.tick() == (correlation_id,)  # -> limit
    assert await watchdog.tick() == (correlation_id,)  # -> intent, login_expired

    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "login_expired",
    ]
    assert fake_switch.execute_calls == ["max-b"]
    assert fake_switch.resume_calls == []
    payload = _last_watchdog_payload(database, correlation_id)
    assert (payload["seat_alias"], payload["remediation_id"]) == ("max-a", r0)
    assert payload["origin"] == "seat"
    assert _decision_rows(database) == [
        ("response_watchdog_login_expired", "pending")
    ]
    # Never settled and max-b was never recorded as tried.
    assert _remediation_event_types(database, r0) == [
        "response_watchdog.switch_intended"
    ]
    assert _capacity_observation_count(database, profile_alias="max-a") == 1

    before = _all_event_count(database)
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before
    assert fake_switch.execute_calls == ["max-b"]


@pytest.mark.asyncio
async def test_source_side_grant_revoked_during_execute_routes_to_login_expired(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """Sol correction b1781394 packet 5's own trigger case:
    ``AccountSwitch.execute`` raising ``grant_revoked`` with
    ``origin="source"`` -- the seat's own full-credential SOURCE store
    (the seat's own account's canonical/preserved grant) -- is routed
    to the SAME ``login_expired`` path as ``origin="seat"``, exactly
    once, with no capacity observation. The detail text opens with
    "the full-credential source", the EXACT wording the correction
    names as the one the former string-parsing classifier misrouted
    (it does not start with "seat")."""

    generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-source-revoked",
        operation_id="d1" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    for alias in ("max-b", "max-c"):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(hours=1)
        )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog, fake_switch = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        source_grant_revoked_destinations=frozenset({"max-b"}),
    )
    correlation_id = correlation_id_for_channel_event("evt-source-revoked")
    r0 = remediation_id_for(
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        account_epoch="initial",
    )

    assert await watchdog.tick() == (correlation_id,)  # -> limit
    assert await watchdog.tick() == (correlation_id,)  # -> intent, login_expired

    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "login_expired",
    ]
    assert fake_switch.execute_calls == ["max-b"]
    assert fake_switch.resume_calls == []
    payload = _last_watchdog_payload(database, correlation_id)
    assert (payload["seat_alias"], payload["remediation_id"]) == ("max-a", r0)
    assert payload["origin"] == "source"
    assert _decision_rows(database) == [
        ("response_watchdog_login_expired", "pending")
    ]
    assert _remediation_event_types(database, r0) == [
        "response_watchdog.switch_intended"
    ]
    assert _capacity_observation_count(database, profile_alias="max-a") == 1


@pytest.mark.asyncio
async def test_unknown_origin_grant_revoked_fails_closed_never_capacity_wait(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """A ``grant_revoked`` refusal with no ``origin`` attribute at all
    (exactly what every real ``AccountSwitch`` raise site looks like
    today, before M1) is NEVER trusted enough to be treated as
    destination-scoped: it fails closed to the same ``login_expired``
    -style hold as a proven seat/source revocation -- one decision, no
    capacity row, no destination recorded as tried, and NEVER
    ``capacity_wait`` -- with the journaled ``origin`` recorded as the
    sentinel ``"origin_unknown"`` rather than a real origin."""

    generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-unknown-origin-revoked",
        operation_id="d2" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    for alias in ("max-b", "max-c"):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(hours=1)
        )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog, fake_switch = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        unknown_origin_grant_revoked_destinations=frozenset({"max-b"}),
    )
    correlation_id = correlation_id_for_channel_event("evt-unknown-origin-revoked")
    r0 = remediation_id_for(
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        account_epoch="initial",
    )

    assert await watchdog.tick() == (correlation_id,)  # -> limit
    assert await watchdog.tick() == (correlation_id,)  # -> intent, login_expired

    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "login_expired",
    ]
    assert fake_switch.execute_calls == ["max-b"]
    assert fake_switch.resume_calls == []
    payload = _last_watchdog_payload(database, correlation_id)
    assert (payload["seat_alias"], payload["remediation_id"]) == ("max-a", r0)
    assert payload["origin"] == "origin_unknown"
    assert _decision_rows(database) == [
        ("response_watchdog_login_expired", "pending")
    ]
    assert _remediation_event_types(database, r0) == [
        "response_watchdog.switch_intended"
    ]
    assert _capacity_observation_count(database, profile_alias="max-a") == 1

    before = _all_event_count(database)
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before
    assert fake_switch.execute_calls == ["max-b"]


@pytest.mark.asyncio
async def test_source_side_grant_revoked_on_resume_replay_records_login_expired_once(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """A pending switch (``account_switch.begun`` already durable, the
    process having crashed right after) is resumed on a LATER tick --
    the replay -- and ``resume`` itself raises ``grant_revoked`` with
    ``origin="source"``. This records ``login_expired`` exactly once,
    with NO ``capacity_wait`` ever recorded first, and never touches
    ``resume`` a second time."""

    generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-source-resume-revoked",
        operation_id="d3" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog, _fake_switch = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        crash_after_begin_destinations=frozenset({"max-b"}),
    )
    correlation_id = correlation_id_for_channel_event("evt-source-resume-revoked")

    assert await watchdog.tick() == (correlation_id,)  # -> limit
    with pytest.raises(SimulatedCrash):
        await watchdog.tick()  # intent + begun committed, then crash

    assert _outcomes(database, correlation_id) == ["limit", "switch_intended"]
    assert _count_events(database, event_type="account_switch.begun") == 1
    assert open_switch_for_cell(database, CELL_ID) is not None

    watchdog2, fake_switch_2 = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        source_grant_revoked_destinations=frozenset({"max-b"}),
    )
    assert await watchdog2.tick() == (correlation_id,)  # -> login_expired

    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "login_expired",
    ]
    assert fake_switch_2.execute_calls == []
    assert fake_switch_2.resume_calls == ["fake-switch-1"]
    payload = _last_watchdog_payload(database, correlation_id)
    assert payload["origin"] == "source"
    assert _decision_rows(database) == [
        ("response_watchdog_login_expired", "pending")
    ]
    # Never settled; the already-begun switch is untouched.
    assert open_switch_for_cell(database, CELL_ID) is not None
    assert _count_events(database, event_type="account_switch.begun") == 1

    # No capacity_wait was ever recorded, and a replay is zero-write.
    before = _all_event_count(database)
    assert await watchdog2.tick() == ()
    assert _all_event_count(database) == before


@pytest.mark.asyncio
async def test_destination_side_grant_revoked_stays_a_destination_skip(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """``grant_revoked`` for the DESTINATION's own store (the detail
    text leads with "destination") is an ordinary destination-scoped
    skip, exactly as before this correction: the next eligible
    destination is tried in the SAME tick, never routed to
    ``login_expired``, no decision raised."""

    generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-dest-revoked",
        operation_id="ce" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    for alias in ("max-b", "max-c"):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(hours=1)
        )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog, fake_switch = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        destination_grant_revoked_destinations=frozenset({"max-b"}),
    )
    correlation_id = correlation_id_for_channel_event("evt-dest-revoked")

    assert await watchdog.tick() == (correlation_id,)  # -> limit
    assert await watchdog.tick() == (correlation_id,)  # -> intent, switched (max-c)

    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "switched",
    ]
    assert fake_switch.execute_calls == ["max-b", "max-c"]
    assert fake_switch.resume_calls == []
    assert _decision_rows(database) == []


@pytest.mark.asyncio
async def test_seat_logout_between_pre_intent_probe_and_execute_records_login_expired(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """The pre-intent probe and the probe immediately before
    ``AccountSwitch.execute`` are TWO SEPARATE calls, even within the
    same tick: a seat that logs out in exactly that gap is caught by
    the second one instead of ever reaching ``execute`` -- the SAME
    credential path as any other logged-out-seat detection."""

    generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-gap",
        operation_id="ca" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    probe = _SequencedLoginProbe([True, True, False])
    watchdog, fake_switch = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        login_probe=probe,
    )
    correlation_id = correlation_id_for_channel_event("evt-gap")
    r0 = remediation_id_for(
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        account_epoch="initial",
    )

    assert await watchdog.tick() == (correlation_id,)  # -> limit
    assert await watchdog.tick() == (correlation_id,)  # -> intent, then login_expired

    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "login_expired",
    ]
    assert probe.calls == ["max-a", "max-a", "max-a"]
    assert fake_switch.execute_calls == []
    assert fake_switch.resume_calls == []
    assert _count_events(database, event_type="account_switch.begun") == 0
    assert _remediation_event_types(database, r0) == [
        "response_watchdog.switch_intended"
    ]
    payload = _last_watchdog_payload(database, correlation_id)
    assert (payload["seat_alias"], payload["remediation_id"]) == ("max-a", r0)
    assert _decision_rows(database) == [
        ("response_watchdog_login_expired", "pending")
    ]


@pytest.mark.asyncio
async def test_replay_after_switch_intended_with_seat_logout_records_one_login_expired(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """Crash the instant ``execute`` is entered -- ``account_switch``
    itself journals nothing -- then the seat logs out; a LATER tick (a
    fresh watchdog instance, simulating a restart) replays the durable
    ``switch_intended`` intent and finds ``begun_id`` still ``None``:
    exactly ONE ``login_expired`` outcome, no ``capacity_wait``, no new
    capacity observation, no switch ever begun."""

    generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-replay-logout",
        operation_id="cb" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog, fake_switch = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        crash_before_begin_destinations=frozenset({"max-b"}),
    )
    correlation_id = correlation_id_for_channel_event("evt-replay-logout")
    r0 = remediation_id_for(
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        worker_generation=generation,
        source_alias="max-a",
        account_epoch="initial",
    )

    assert await watchdog.tick() == (correlation_id,)  # -> limit
    with pytest.raises(SimulatedCrash):
        await watchdog.tick()  # intent committed, execute entered, crash

    assert _outcomes(database, correlation_id) == ["limit", "switch_intended"]
    assert _count_events(database, event_type="account_switch.begun") == 0
    assert fake_switch.execute_calls == ["max-b"]

    # Restart: a fresh watchdog instance, the seat now logged out.
    watchdog2, fake_switch_2 = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        login_probe=_SequencedLoginProbe([False]),
    )
    assert await watchdog2.tick() == (correlation_id,)  # -> login_expired

    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "login_expired",
    ]
    assert fake_switch_2.execute_calls == [] and fake_switch_2.resume_calls == []
    assert _count_events(database, event_type="account_switch.begun") == 0
    assert _remediation_event_types(database, r0) == [
        "response_watchdog.switch_intended"
    ]
    assert _capacity_observation_count(database, profile_alias="max-a") == 1
    assert _decision_rows(database) == [
        ("response_watchdog_login_expired", "pending")
    ]

    # Held on the decision: zero further writes.
    before = _all_event_count(database)
    assert await watchdog2.tick() == ()
    assert _all_event_count(database) == before


@pytest.mark.asyncio
async def test_replay_resume_of_an_already_begun_switch_probes_login_first(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """The switch already reached ``account_switch.begun`` before a
    crash; a LATER tick's replay would ordinarily ``resume`` it
    directly. Packet 6: the seat's login is probed FIRST -- a seat that
    logged out in the meantime is caught here instead of ever calling
    ``resume``, and the already-begun switch is left exactly as durable
    state shows it (an operator's own resume/abandon, or a later probe
    once the seat is live again, picks it up)."""

    generation = _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-resume-logout",
        operation_id="cc" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(hours=1)
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    watchdog, _fake_switch = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        crash_after_begin_destinations=frozenset({"max-b"}),
    )
    correlation_id = correlation_id_for_channel_event("evt-resume-logout")

    assert await watchdog.tick() == (correlation_id,)  # -> limit
    with pytest.raises(SimulatedCrash):
        await watchdog.tick()  # intent + begun committed, then crash

    assert _outcomes(database, correlation_id) == ["limit", "switch_intended"]
    assert _count_events(database, event_type="account_switch.begun") == 1
    assert open_switch_for_cell(database, CELL_ID) is not None

    watchdog2, fake_switch_2 = _abandoning_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        worker_generation=generation,
        login_probe=_SequencedLoginProbe([False]),
    )
    assert await watchdog2.tick() == (correlation_id,)  # -> login_expired

    assert _outcomes(database, correlation_id) == [
        "limit",
        "switch_intended",
        "login_expired",
    ]
    assert fake_switch_2.resume_calls == [] and fake_switch_2.execute_calls == []
    # The already-begun switch is untouched -- still open, exactly as
    # durable state left it.
    assert open_switch_for_cell(database, CELL_ID) is not None
    assert _count_events(database, event_type="account_switch.begun") == 1
    assert _decision_rows(database) == [
        ("response_watchdog_login_expired", "pending")
    ]


@pytest.mark.asyncio
async def test_raising_login_probe_is_a_bounded_zero_write_retry(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """A login probe that raises answers ``None`` (probe unavailable):
    zero writes this tick, retried next tick exactly like a failed pane
    read -- never an orphaned intent. Once the probe recovers, the very
    next tick proceeds normally, nothing orphaned by the failures."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-probe-raise",
        operation_id="cf" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    probe = _RaisingLoginProbe()
    watchdog = _minimal_watchdog(
        database, registry, bindings=bindings, port=port, cells=cell_service,
        login_probe=probe,
    )
    correlation_id = correlation_id_for_channel_event("evt-probe-raise")

    before = _all_event_count(database)
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before
    assert probe.calls == ["max-a"]
    assert port.screen_reads == 0
    assert _decision_rows(database) == []

    # Retried next tick: still raising, still zero writes.
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before
    assert len(probe.calls) == 2

    # Safe replay once the probe recovers: the ordinary pane
    # classification proceeds, nothing orphaned from the failures.
    watchdog._login_probe = _SequencedLoginProbe([True])
    assert await watchdog.tick() == (correlation_id,)
    assert _outcomes(database, correlation_id) == ["limit"]
    assert port.screen_reads == 1


@pytest.mark.asyncio
async def test_blocking_login_probe_is_bounded_by_its_own_timeout(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """The login probe is bounded by ``login_probe_timeout_seconds``
    INDEPENDENTLY of whatever bound (or lack of one) the probe's own
    subprocess call honours -- a stuck native ``claude`` process
    (``profiles.py``'s ``subprocess.run`` has none of its own) must
    never hang a maintenance tick. The tick returns well under the
    probe's own delay, with zero writes; the next tick, once the probe
    answers again, proceeds normally -- nothing orphaned."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-probe-block",
        operation_id="d0" * 16,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=MONTHLY_SPEND_SCREEN)
    probe = _BlockingLoginProbe(delay_seconds=0.5)
    watchdog = _minimal_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        login_probe=probe,
        login_probe_timeout_seconds=0.1,
    )
    correlation_id = correlation_id_for_channel_event("evt-probe-block")

    before = _all_event_count(database)
    started = time.monotonic()
    assert await watchdog.tick() == ()
    elapsed = time.monotonic() - started
    assert elapsed < 0.5  # bounded well under the probe's own delay
    assert _all_event_count(database) == before
    assert probe.calls == ["max-a"]
    assert _decision_rows(database) == []

    # Safe replay: once the probe answers promptly, the ordinary
    # inspection proceeds with nothing orphaned by the timeout.
    watchdog._login_probe = _SequencedLoginProbe([True])
    assert await watchdog.tick() == (correlation_id,)
    assert _outcomes(database, correlation_id) == ["limit"]
    assert port.screen_reads == 1


# --------------------------------------------------------------------------
# INFRA-402: current usage-limit banners take the limit path, never the
# uncertain decision; the uncertain decision itself is informational
# --------------------------------------------------------------------------

INFRA_402_MONTHLY_BANNER = (
    "You've hit your monthly spend limit · raise it at "
    "claude.ai/settings/usage?from=cc_cli_limit_message · your session "
    "limit resets 3:10pm (America/Chicago)"
)
INFRA_402_SESSION_BANNER = (
    "You've hit your session limit · resets 11:20am (America/Chicago)"
)
_INFRA_402_PANE_HEAD = "> continue with the correction\n\nWorking on it.\n\n"
_INFRA_402_PANE_TAIL = (
    "\n\n────────────\n❯ \n────────────\n  ? for shortcuts\n"  # noqa: RUF001
)
# NOW is 2026-09-17 12:00Z = 07:00 CDT: both clocks are later that local day.
_INFRA_402_MONTHLY_RESET = datetime(2026, 9, 17, 20, 10, tzinfo=UTC)
_INFRA_402_SESSION_RESET = datetime(2026, 9, 17, 16, 20, tzinfo=UTC)


INFRA_402_FULL_FLOW = [
    "limit",
    "switch_intended",
    "switched",
    "nudge_intended",
    "retry_nudged",
]


def _infra_402_limit_payloads(database: Database) -> list[dict[str, object]]:
    import json as _json

    rows = database.execute(
        "SELECT payload_json FROM events WHERE aggregate_type = 'response_watchdog' "
        "AND json_extract(payload_json, '$.outcome') = 'limit' ORDER BY sequence"
    ).fetchall()
    return [_json.loads(row["payload_json"]) for row in rows]


def _infra_402_capacity_rows(database: Database) -> list[tuple[object, ...]]:
    return [
        (row["limit_kind"], row["state"], row["resets_at"], row["detail"])
        for row in database.execute(
            "SELECT limit_kind, state, resets_at, detail "
            "FROM profile_capacity_observations WHERE profile_alias = 'max-a' "
            "AND source = 'provider_limit' ORDER BY observation_id"
        ).fetchall()
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rendered",
    [
        INFRA_402_MONTHLY_BANNER,
        # The same banner as a pane narrower than it renders it.
        "You've hit your monthly spend limit · raise it at\n"
        "claude.ai/settings/usage?from=cc_cli_limit_message · your session limit\n"
        "resets 3:10pm (America/Chicago)",
    ],
)
async def test_infra_402_monthly_banner_is_a_limit_with_its_reset_instant(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    rendered: str,
) -> None:
    """Through the real tick -> pane read path: the 2026-09-20 monthly
    banner is a ``monthly_spend`` limit, no operator decision is filed,
    the capacity row keeps the INFRA-180 horizonless shape, and the
    reset instant the banner quotes is stored (UTC) on the ``limit``
    outcome. The existing limit path then runs: one switch, one nudge."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-402-m",
        operation_id="c" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=_INFRA_402_PANE_HEAD + rendered + _INFRA_402_PANE_TAIL)
    watchdog = _switching_watchdog(
        database, registry, bindings=bindings, port=port, cells=cell_service
    )
    corr = correlation_id_for_channel_event("evt-402-m")

    assert await watchdog.tick() == (corr,)

    assert _operator_decision_count(database) == 0
    assert _infra_402_capacity_rows(database) == [
        ("monthly_spend", "capped", None, INFRA_402_MONTHLY_BANNER)
    ]
    (payload,) = _infra_402_limit_payloads(database)
    assert payload["limit_kind"] == "monthly_spend"
    assert payload["detail"] == INFRA_402_MONTHLY_BANNER
    assert payload["banner_resets_at"] == _INFRA_402_MONTHLY_RESET.isoformat()

    assert await watchdog.tick() == (corr,)  # the existing switch path
    assert await watchdog.tick() == (corr,)  # the existing single nudge
    assert _outcomes(database, corr) == INFRA_402_FULL_FLOW
    assert _count_events(database, event_type="account_switch.begun") == 1
    assert len(port.envelopes) == 1
    assert _operator_decision_count(database) == 0
    assert port.screen_reads == 1


@pytest.mark.asyncio
async def test_infra_402_session_banner_is_a_limit_until_its_quoted_reset(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-402-s",
        operation_id="d" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(
        screen=_INFRA_402_PANE_HEAD + INFRA_402_SESSION_BANNER + _INFRA_402_PANE_TAIL
    )
    watchdog = _switching_watchdog(
        database, registry, bindings=bindings, port=port, cells=cell_service
    )
    corr = correlation_id_for_channel_event("evt-402-s")

    assert await watchdog.tick() == (corr,)

    assert _operator_decision_count(database) == 0
    assert _infra_402_capacity_rows(database) == [
        (
            "session",
            "capped",
            _INFRA_402_SESSION_RESET.isoformat(),
            INFRA_402_SESSION_BANNER,
        )
    ]
    (payload,) = _infra_402_limit_payloads(database)
    assert payload["limit_kind"] == "session"
    assert payload["banner_resets_at"] == _INFRA_402_SESSION_RESET.isoformat()

    assert await watchdog.tick() == (corr,)
    assert _outcomes(database, corr)[:3] == ["limit", "switch_intended", "switched"]
    assert _count_events(database, event_type="account_switch.begun") == 1


@pytest.mark.asyncio
async def test_infra_402_a_stale_session_banner_never_becomes_a_day_long_cap(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """The tick lands ONE MINUTE AFTER the reset the banner quotes, with
    the banner still the pane's last row. The quote now reads as
    tomorrow's occurrence (kept as evidence on the event), but a session
    window is never longer than five hours, so the capacity horizon is
    the flat session hour from now -- not ~24 hours."""

    fixed = _INFRA_402_SESSION_RESET + timedelta(minutes=1)
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-402-stale",
        operation_id="c" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(
        screen=_INFRA_402_PANE_HEAD + INFRA_402_SESSION_BANNER + _INFRA_402_PANE_TAIL
    )
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
        now=lambda: fixed,
    )

    assert await watchdog.tick() == (
        correlation_id_for_channel_event("evt-402-stale"),
    )

    ((kind, state, resets_at, _detail),) = _infra_402_capacity_rows(database)
    assert (kind, state) == ("session", "capped")
    assert resets_at == (fixed + timedelta(hours=1)).isoformat()
    (payload,) = _infra_402_limit_payloads(database)
    assert payload["banner_resets_at"] == (
        _INFRA_402_SESSION_RESET + timedelta(days=1)
    ).isoformat()


@pytest.mark.asyncio
async def test_infra_402_banner_reset_crosses_the_day_boundary_on_a_fixed_clock(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """The watchdog's own clock reads 2026-09-21T01:00Z -- still 20:00
    on the 20th in Chicago. ``resets 9pm (America/Chicago)`` is one hour
    away, on the LOCAL calendar day, stored as 2026-09-21T02:00Z."""

    fixed = datetime(2026, 9, 21, 1, 0, tzinfo=UTC)
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-402-d",
        operation_id="e" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(
        screen=_INFRA_402_PANE_HEAD
        + "You've hit your session limit · resets 9pm (America/Chicago)"
    )
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
        now=lambda: fixed,
    )

    assert await watchdog.tick() == (correlation_id_for_channel_event("evt-402-d"),)

    expected = datetime(2026, 9, 21, 2, 0, tzinfo=UTC).isoformat()
    ((kind, state, resets_at, _detail),) = _infra_402_capacity_rows(database)
    assert (kind, state, resets_at) == ("session", "capped", expected)
    (payload,) = _infra_402_limit_payloads(database)
    assert payload["banner_resets_at"] == expected
    assert _operator_decision_count(database) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("banner", "kind", "row_resets_at"),
    [
        ("You've hit your monthly spend limit", "monthly_spend", None),
    ],
)
async def test_infra_402_a_banner_without_a_reset_time_is_still_a_limit(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    banner: str,
    kind: str,
    row_resets_at: str | None,
) -> None:
    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-402-n",
        operation_id="f" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=_INFRA_402_PANE_HEAD + banner + _INFRA_402_PANE_TAIL)
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=port,
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )

    assert await watchdog.tick() == (correlation_id_for_channel_event("evt-402-n"),)

    assert _infra_402_capacity_rows(database) == [
        (kind, "capped", row_resets_at, banner)
    ]
    (payload,) = _infra_402_limit_payloads(database)
    assert payload["limit_kind"] == kind
    assert payload["banner_resets_at"] is None
    assert _operator_decision_count(database) == 0


@pytest.mark.asyncio
async def test_infra_382_a_session_banner_without_a_reset_time_is_uncertain(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """INFRA-382 acceptance: "missing-reset cases do not rotate". A
    session banner that quotes no reset takes the uncertain path -- one
    operator decision, no ``limit`` outcome, no capacity row, no switch
    attempted -- exactly as main refused it."""

    await _tick_and_assert_uncertain_zero_effects(
        database,
        registry,
        bindings,
        cell_service,
        screen=_INFRA_402_PANE_HEAD
        + "You've hit your session limit"
        + _INFRA_402_PANE_TAIL,
        event_id="evt-382-n",
    )
    assert _infra_402_capacity_rows(database) == []
    assert _infra_402_limit_payloads(database) == []
    assert _count_events(database, event_type="account_switch.begun") == 0
    assert (
        _count_events(database, event_type="response_watchdog.switch_intended") == 0
    )


@pytest.mark.asyncio
async def test_infra_402_the_same_banner_in_the_same_epoch_is_one_remediation(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """Two overdue deliveries observe the same session banner in the
    same account epoch: ONE switch remediation, no decision, and once
    both are settled a further tick (the banner still on the pane)
    files nothing at all."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-402-a",
        operation_id="a" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    _seed_control_delivery(
        database,
        event_id="evt-402-b",
        operation_id="b" * 32,
        published_at=PAST_PUBLISHED_AT + timedelta(seconds=1),
    )
    port = FakePort(
        screen=_INFRA_402_PANE_HEAD + INFRA_402_SESSION_BANNER + _INFRA_402_PANE_TAIL
    )
    watchdog = _switching_watchdog(
        database, registry, bindings=bindings, port=port, cells=cell_service
    )
    corr_a = correlation_id_for_channel_event("evt-402-a")
    corr_b = correlation_id_for_channel_event("evt-402-b")

    assert await watchdog.tick() == (corr_a, corr_b)
    assert await watchdog.tick() == (corr_a, corr_b)
    assert _count_events(database, event_type="account_switch.begun") == 1
    assert _count_events(database, event_type="response_watchdog.switch_intended") == 1
    assert _count_events(database, event_type="response_watchdog.switch_settled") == 1
    assert _outcomes(database, corr_a) == ["limit", "switch_intended", "switched"]
    assert _outcomes(database, corr_b) == ["limit", "switched"]

    assert await watchdog.tick() == (corr_a, corr_b)  # one retry per packet
    before = _all_event_count(database)
    decisions_before = _operator_decision_count(database)
    rows_before = _infra_402_capacity_rows(database)
    assert await watchdog.tick() == ()
    assert _all_event_count(database) == before
    assert _operator_decision_count(database) == decisions_before == 0
    assert _infra_402_capacity_rows(database) == rows_before
    assert _count_events(database, event_type="account_switch.begun") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "screen",
    [
        # A task-notification summary quoting a child's banner.
        _INFRA_402_PANE_HEAD
        + "failed: Agent terminated early due to an API error: You've hit your "
        "session limit · resets 6:20pm",
        # The lead quoting the banner inside a paragraph of its own output.
        "⏺ The implementation child stopped. Its pane ended with\n"
        "You've hit your monthly spend limit · raise it at\n"
        "claude.ai/settings/usage?from=cc_cli_limit_message\n"
        "so I am re-dispatching it on another account.",
        "⏺ The implementation child stopped. Its pane ended with:\n\n"
        + INFRA_402_SESSION_BANNER,
        # A diff adding the banner as a fixture.
        _INFRA_402_PANE_HEAD + "+" + INFRA_402_SESSION_BANNER,
        _INFRA_402_PANE_HEAD + "```diff\n+" + INFRA_402_MONTHLY_BANNER + "\n```",
    ],
)
async def test_infra_402_a_banner_merely_mentioned_is_never_the_panes_own_limit(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
    screen: str,
) -> None:
    """Unchanged behaviour for anything that is not the pane's own
    outcome: the ``uncertain`` decision (now informational), no
    capacity row, no switch."""

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-402-q",
        operation_id="9" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    port = FakePort(screen=screen)
    watchdog = _switching_watchdog(
        database, registry, bindings=bindings, port=port, cells=cell_service
    )
    corr = correlation_id_for_channel_event("evt-402-q")

    assert await watchdog.tick() == (corr,)
    assert await watchdog.tick() == ()

    assert _outcomes(database, corr) == ["uncertain"]
    assert _capacity_observation_count(database, profile_alias="max-a") == 0
    assert _count_events(database, event_type="account_switch.begun") == 0
    assert _operator_decision_count(database) == 1


@pytest.mark.asyncio
async def test_infra_402_the_filed_uncertain_decision_is_not_a_gating_decision(
    database: Database,
    registry: ProfileRegistry,
    bindings: CmuxSurfaceBindings,
    cell_service: ProjectCellService,
) -> None:
    """The row the watchdog REALLY files carries the informational
    category, so the shared gate predicate never counts it -- while the
    watchdog's other decisions (a different category on the same issue)
    still do."""

    from hermes_orchestrator.operator_decisions import (
        NON_GATING_DECISION_CATEGORIES,
        issue_has_gating_pending_decision,
    )

    _seed_seat(database)
    _seed_control_delivery(
        database,
        event_id="evt-402-g",
        operation_id="8" * 32,
        published_at=PAST_PUBLISHED_AT,
    )
    watchdog = _make_watchdog(
        database,
        registry,
        bindings=bindings,
        port=FakePort(screen=UNRELATED_SCREEN),
        cells=cell_service,
        credential_store=FakeCredentialStore(),
        barrier=FakeBarrier(),
    )
    await watchdog.tick()

    row = database.execute(
        "SELECT issue_id, category, status FROM operator_decisions"
    ).fetchone()
    assert row["status"] == "pending"
    assert row["category"] in NON_GATING_DECISION_CATEGORIES
    assert issue_has_gating_pending_decision(database, str(row["issue_id"])) is False

    with database.transaction() as connection:
        connection.execute(
            "UPDATE operator_decisions SET category = "
            "'response_watchdog_login_expired'"
        )
    assert issue_has_gating_pending_decision(database, str(row["issue_id"])) is True
