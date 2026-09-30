"""Profile-pool rotation coverage.

INFRA-302 retired the headless replacement turn: a rotation now stages
its replacement mechanically through ``ProjectCellService.prepare_takeover``
(reserve a profile, mint a session, issue the first-turn execution permit,
acknowledge the handoff with both identities) and ``rotate`` only COMMITS
the transfer for a handoff ``prepare_takeover`` already acknowledged --
neither call ever starts or drives a replacement session. This module
covers: deriving the rotation kind (session vs. account) from the
episode's recorded cause; the fable-capacity-evidence and bootstrap gates
on ``reserve_replacement``; that an unacknowledged handoff never commits
a transfer and the incumbent is retired only after one does; the durable
first-turn permit ``prepare_takeover`` issues and ``rotate`` consumes,
including refusing recovery once that permit is revoked; and the exact
wording of a ``NO_REPLACEMENT_PROFILE_MESSAGE`` refusal. Coverage of the
staged-cmux-seat swap and the plain acknowledged-recovery paths lives in
``tests/test_cells.py``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from hermes_orchestrator.cells import (
    NO_REPLACEMENT_PROFILE_MESSAGE,
    ProjectCellService,
    RotationBlocked,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.handoff_permits import live_permit_for_replacement
from hermes_orchestrator.handoffs import HandoffService
from hermes_orchestrator.profiles import (
    CapacityObservation,
    ClaudeProfileProbe,
    ProfileBootstrap,
    ProfileHealth,
    ProfilePool,
    ProfileRegistry,
)
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.work_context import work_context
from tests.test_cells import (
    SESSION_ID,
    RecordingLinear,
    RecordingRunner,
    admit,
)
from tests.test_handoffs import valid_handoff


@pytest.mark.asyncio
async def test_old_lead_retires_only_after_acknowledgement(tmp_path: Path) -> None:
    config = tmp_path / "profiles.yaml"
    config.write_text(
        "profiles:\n"
        "  - {alias: max-a, config_dir: /tmp/max-a}\n"
        "  - {alias: max-b, config_dir: /tmp/max-b}\n"
        "  - {alias: max-c, config_dir: /tmp/max-c}\n"
        "  - {alias: max-d, config_dir: /tmp/max-d}\n",
        encoding="utf-8",
    )
    registry = ProfileRegistry.load(config)
    # This scenario seeds no capacity evidence on purpose: a pool built
    # WITHOUT a capacity-evidence port runs in the pre-INFRA-197-C2
    # as-today mode, where auth health alone admits a replacement. The
    # fail-closed capacity gate applies only once the port is injected.
    profiles = ProfilePool(registry)
    for profile in registry.profiles:
        profiles.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=datetime(2026, 8, 26, tzinfo=UTC),
            )
        )
    database = Database.open(tmp_path / "state.db")
    try:
        events = EventStore(database)
        queue = QueueService(database, events, {"demo"})
        runner = RecordingRunner()
        runner.database = database
        handoffs = HandoffService(database, handoff_ids=lambda: "handoff-1")
        cells = ProjectCellService(
            database=database,
            events=events,
            queue=queue,
            profiles=profiles,
            runner=runner,
            linear=RecordingLinear(),
            project_paths={"demo": tmp_path},
            session_ids=lambda: SESSION_ID,
            cell_ids=lambda: "cell-demo",
            handoffs=handoffs,
            replacement_session_ids=lambda: UUID(
                "22222222-2222-4222-8222-222222222222"
            ),
        )
        admit(queue, "ENG-9")
        await cells.dispatch("ENG-9")
        record = handoffs.submit(valid_handoff())

        # A submitted-but-unstaged handoff: rotate() refuses outright and
        # touches nothing -- rotate() no longer starts a runner turn at
        # all, so there is no "replacement start failed" case to port.
        with pytest.raises(RotationBlocked, match="is not acknowledged"):
            await cells.rotate("cell-demo", record.handoff_id)
        assert runner.retired_sessions == []
        assert database.scalar(
            "SELECT profile_alias FROM project_cells WHERE cell_id = 'cell-demo'"
        ) == "max-a"

        # prepare_takeover stages the replacement (reserves a profile,
        # mints a session, issues the permit, acknowledges the handoff)
        # WITHOUT starting or retiring anything.
        replacement_session, replacement_profile = cells.prepare_takeover(
            "cell-demo", record.handoff_id
        )
        assert replacement_profile == "max-b"
        assert runner.retired_sessions == []
        assert database.scalar(
            "SELECT profile_alias FROM project_cells WHERE cell_id = 'cell-demo'"
        ) == "max-a"

        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO profile_leases("
                "profile_alias, project_key, state, acquired_at"
                ") VALUES ('max-b', 'conflict', 'active', 'now')"
            )
        with pytest.raises(RotationBlocked, match="already holds a profile lease"):
            await cells.rotate("cell-demo", record.handoff_id)
        assert runner.retired_sessions == []
        assert profiles.acquire("demo").profile_alias == "max-a"
        assert database.scalar(
            "SELECT profile_alias FROM project_cells WHERE cell_id = 'cell-demo'"
        ) == "max-a"
        with database.transaction() as connection:
            connection.execute(
                "DELETE FROM profile_leases WHERE profile_alias = 'max-b'"
            )

        rotated = await cells.rotate("cell-demo", record.handoff_id)

        assert rotated.profile_alias == "max-b"
        assert rotated.session_id == replacement_session
        assert runner.retired_sessions == [SESSION_ID]
        acknowledged = handoffs.get(record.handoff_id)
        assert acknowledged.state == "acknowledged"
        assert acknowledged.replacement_session_id == replacement_session
        assert database.scalar(
            "SELECT profile_alias FROM project_cells WHERE cell_id = 'cell-demo'"
        ) == "max-b"
    finally:
        database.close()


@pytest.mark.asyncio
async def test_recovery_restores_pool_affinity_to_the_persisted_profile(
    tmp_path: Path,
) -> None:
    """Sol b4b545f3 P2: an acknowledged-but-untransferred rotation recovers
    on the persisted profile — never a fresh selection (which would order
    max-b first) — and leaves the pool's project affinity on that exact
    profile. A repeat call after the transfer is durable stays a no-op."""

    config = tmp_path / "profiles.yaml"
    config.write_text(
        "profiles:\n"
        "  - {alias: max-a, config_dir: /tmp/max-a}\n"
        "  - {alias: max-b, config_dir: /tmp/max-b}\n"
        "  - {alias: max-c, config_dir: /tmp/max-c}\n"
        "  - {alias: max-d, config_dir: /tmp/max-d}\n",
        encoding="utf-8",
    )
    registry = ProfileRegistry.load(config)
    profiles = ProfilePool(registry)
    for profile in registry.profiles:
        profiles.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=datetime(2026, 8, 26, tzinfo=UTC),
            )
        )
    database = Database.open(tmp_path / "state.db")
    try:
        events = EventStore(database)
        queue = QueueService(database, events, {"demo"})
        runner = RecordingRunner()
        runner.database = database
        handoffs = HandoffService(database, handoff_ids=lambda: "handoff-1")
        replacement_session = UUID("22222222-2222-4222-8222-222222222222")
        cells = ProjectCellService(
            database=database,
            events=events,
            queue=queue,
            profiles=profiles,
            runner=runner,
            linear=RecordingLinear(),
            project_paths={"demo": tmp_path},
            session_ids=lambda: SESSION_ID,
            cell_ids=lambda: "cell-demo",
            handoffs=handoffs,
            replacement_session_ids=lambda: replacement_session,
        )
        admit(queue, "ENG-9")
        await cells.dispatch("ENG-9")
        record = handoffs.submit(valid_handoff())
        handoffs.acknowledge(
            record.handoff_id,
            replacement_session,
            "Run the failing unit test and correct ENG-9.",
            profile_alias="max-c",
        )
        starts_after_dispatch = runner.start_count

        rotated = await cells.rotate("cell-demo", record.handoff_id)

        assert rotated.profile_alias == "max-c"
        assert rotated.session_id == replacement_session
        assert runner.start_count == starts_after_dispatch  # no ack turn re-run
        assert runner.retired_sessions == [SESSION_ID]
        assert profiles.acquire("demo").profile_alias == "max-c"
        assert database.scalar(
            "SELECT profile_alias FROM profile_leases WHERE project_key = 'demo'"
        ) == "max-c"

        again = await cells.rotate("cell-demo", record.handoff_id)

        assert again.session_id == replacement_session
        assert again.profile_alias == "max-c"
        assert database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'project_cell.rotated'"
        ) == 1
        assert profiles.acquire("demo").profile_alias == "max-c"
    finally:
        database.close()


# --- INFRA-197 correction C2: Fable-capacity evidence gates replacement ---
#
# Motivating incident: max-a was auth-healthy (first-party Max) while its
# weekly Fable usage sat at 100%. Auth health alone is not capacity
# evidence, so reserve_replacement must fail closed unless the candidate
# has a current, non-capped fable-capacity observation.

NOW = datetime(2026, 8, 26, 12, tzinfo=UTC)


class FakeCapacityEvidence:
    """In-memory capacity-evidence port for pool-level tests."""

    def __init__(self) -> None:
        self.observations: dict[tuple[str, str], CapacityObservation] = {}

    def record(self, observation: CapacityObservation) -> None:
        self.observations[(observation.profile_alias, observation.model)] = (
            observation
        )

    def latest(
        self, profile_alias: str, model: str
    ) -> CapacityObservation | None:
        return self.observations.get((profile_alias, model))


def _registry(tmp_path: Path) -> ProfileRegistry:
    config = tmp_path / "profiles.yaml"
    config.write_text(
        "profiles:\n"
        "  - {alias: max-a, config_dir: /tmp/max-a}\n"
        "  - {alias: max-b, config_dir: /tmp/max-b}\n"
        "  - {alias: max-c, config_dir: /tmp/max-c}\n"
        "  - {alias: max-d, config_dir: /tmp/max-d}\n",
        encoding="utf-8",
    )
    return ProfileRegistry.load(config)


def _gated_pool(
    tmp_path: Path,
    clock: list[datetime],
    evidence: FakeCapacityEvidence | None,
) -> ProfilePool:
    registry = _registry(tmp_path)
    pool = ProfilePool(
        registry,
        now=lambda: clock[0],
        capacity_evidence=evidence,
    )
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=clock[0],
            )
        )
    pool.restore("demo", "max-a", clock[0])
    return pool


def test_reserve_replacement_refuses_without_fable_capacity_evidence(
    tmp_path: Path,
) -> None:
    clock = [NOW]
    pool = _gated_pool(tmp_path, clock, FakeCapacityEvidence())

    reservation = pool.reserve_replacement("demo", "max-a")

    assert reservation is None
    assert pool.last_refusal is not None
    assert "no current fable capacity evidence" in pool.last_refusal
    assert "max-b" in pool.last_refusal


def test_fresh_available_observation_permits_replacement(tmp_path: Path) -> None:
    clock = [NOW]
    evidence = FakeCapacityEvidence()
    evidence.record(
        CapacityObservation(
            profile_alias="max-b",
            model="fable",
            state="available",
            source="operator_attestation",
            observed_at=NOW - timedelta(hours=1),
        )
    )
    pool = _gated_pool(tmp_path, clock, evidence)

    reservation = pool.reserve_replacement("demo", "max-a")

    assert reservation is not None
    assert reservation.profile_alias == "max-b"
    assert pool.last_refusal is None


def test_capped_observation_refuses_until_its_reset_horizon(
    tmp_path: Path,
) -> None:
    clock = [NOW]
    evidence = FakeCapacityEvidence()
    evidence.record(
        CapacityObservation(
            profile_alias="max-b",
            model="fable",
            state="capped",
            source="provider_limit",
            observed_at=NOW - timedelta(hours=1),
            resets_at=NOW + timedelta(hours=2),
        )
    )
    pool = _gated_pool(tmp_path, clock, evidence)

    assert pool.reserve_replacement("demo", "max-a") is None
    assert pool.last_refusal is not None
    assert "fable-capped until" in pool.last_refusal

    # Once the recorded horizon passes, the cap is stale: the budget has
    # cycled and the same observation now evidences availability.
    clock[0] = NOW + timedelta(hours=3)
    reservation = pool.reserve_replacement("demo", "max-a")
    assert reservation is not None
    assert reservation.profile_alias == "max-b"


def test_capped_observation_without_horizon_fails_closed(tmp_path: Path) -> None:
    clock = [NOW]
    evidence = FakeCapacityEvidence()
    evidence.record(
        CapacityObservation(
            profile_alias="max-b",
            model="fable",
            state="capped",
            source="operator_attestation",
            observed_at=NOW - timedelta(hours=1),
            resets_at=None,
        )
    )
    pool = _gated_pool(tmp_path, clock, evidence)

    # Even far beyond any weekly cycle, a horizonless cap only clears via
    # a newer observation: fail closed, and say what is needed.
    clock[0] = NOW + timedelta(days=30)
    assert pool.reserve_replacement("demo", "max-a") is None
    assert pool.last_refusal is not None
    assert "no reset horizon" in pool.last_refusal


def test_monthly_spend_observation_refuses_until_a_newer_available_observation(
    tmp_path: Path,
) -> None:
    clock = [NOW]
    evidence = FakeCapacityEvidence()
    evidence.record(
        CapacityObservation(
            profile_alias="max-b",
            model="fable",
            state="capped",
            source="provider_limit",
            observed_at=NOW - timedelta(hours=1),
            resets_at=None,
            limit_kind="monthly_spend",
        )
    )
    pool = _gated_pool(tmp_path, clock, evidence)

    # Even far beyond any weekly cycle (and with no horizon to wait
    # out), a monthly-spend cap only clears via a newer authoritative
    # provider observation: fail closed, and name the account action.
    clock[0] = NOW + timedelta(days=2)
    assert pool.reserve_replacement("demo", "max-a") is None
    assert pool.last_refusal is not None
    assert "monthly-spend capped" in pool.last_refusal
    assert "operator/account action required" in pool.last_refusal

    evidence.record(
        CapacityObservation(
            profile_alias="max-b",
            model="fable",
            state="available",
            source="provider_limit",
            observed_at=clock[0],
        )
    )
    reservation = pool.reserve_replacement("demo", "max-a")
    assert reservation is not None
    assert reservation.profile_alias == "max-b"
    assert pool.last_refusal is None


def test_stale_available_observation_is_not_current(tmp_path: Path) -> None:
    clock = [NOW]
    evidence = FakeCapacityEvidence()
    evidence.record(
        CapacityObservation(
            profile_alias="max-b",
            model="fable",
            state="available",
            source="operator_attestation",
            # Older than one full weekly Fable budget cycle: it says
            # nothing about the budget window running now.
            observed_at=NOW - timedelta(days=8),
        )
    )
    pool = _gated_pool(tmp_path, clock, evidence)

    assert pool.reserve_replacement("demo", "max-a") is None
    assert pool.last_refusal is not None
    assert "stale" in pool.last_refusal


def test_pool_without_capacity_port_behaves_as_today(tmp_path: Path) -> None:
    # Degrade-safe pin: un-migrated construction sites (runtime/CLI) keep
    # today's auth-health-only behavior until the later wiring packet.
    clock = [NOW]
    pool = _gated_pool(tmp_path, clock, None)

    reservation = pool.reserve_replacement("demo", "max-a")

    assert reservation is not None
    assert reservation.profile_alias == "max-b"


# --- INFRA-302 (reopened, operator correction 2026-09-13): first
# seating now applies the SAME strict capacity rule as
# reserve_replacement, and eligible_replacements gives a read-only
# survey of that rule. ---
#
# Motivating incident: INFRA-323 -- a brand-new Builder was seated on
# max-a before capacity was proven, and the account turned out capped
# for a week. "Before first seat launch, require fresh real-inference
# capacity for the selected alias."


def test_first_seating_refuses_an_alias_with_no_observation(tmp_path: Path) -> None:
    clock = [NOW]
    registry = _registry(tmp_path)
    pool = ProfilePool(
        registry, now=lambda: clock[0], capacity_evidence=FakeCapacityEvidence()
    )
    pool.record_health(
        ProfileHealth(
            profile_alias="max-a",
            eligible=True,
            reason="eligible",
            last_checked_at=clock[0],
        )
    )

    lease = pool.acquire("demo")

    assert lease is None
    assert pool.last_refusal is not None
    assert "no current fable capacity evidence" in pool.last_refusal
    assert "max-a" in pool.last_refusal


def test_first_seating_refuses_a_stale_available_observation(tmp_path: Path) -> None:
    clock = [NOW]
    registry = _registry(tmp_path)
    evidence = FakeCapacityEvidence()
    evidence.record(
        CapacityObservation(
            profile_alias="max-a",
            model="fable",
            state="available",
            source="operator_attestation",
            # Older than one full weekly Fable budget cycle.
            observed_at=NOW - timedelta(days=8),
        )
    )
    pool = ProfilePool(registry, now=lambda: clock[0], capacity_evidence=evidence)
    pool.record_health(
        ProfileHealth(
            profile_alias="max-a",
            eligible=True,
            reason="eligible",
            last_checked_at=clock[0],
        )
    )

    lease = pool.acquire("demo")

    assert lease is None
    assert pool.last_refusal is not None
    assert "stale" in pool.last_refusal


def test_first_seating_refuses_a_capped_alias_with_a_future_reset(
    tmp_path: Path,
) -> None:
    clock = [NOW]
    registry = _registry(tmp_path)
    evidence = FakeCapacityEvidence()
    resets_at = NOW + timedelta(hours=2)
    evidence.record(
        CapacityObservation(
            profile_alias="max-a",
            model="fable",
            state="capped",
            source="provider_limit",
            observed_at=NOW - timedelta(hours=1),
            resets_at=resets_at,
        )
    )
    pool = ProfilePool(registry, now=lambda: clock[0], capacity_evidence=evidence)
    pool.record_health(
        ProfileHealth(
            profile_alias="max-a",
            eligible=True,
            reason="eligible",
            last_checked_at=clock[0],
        )
    )

    lease = pool.acquire("demo")

    assert lease is None
    assert pool.last_refusal is not None
    assert "fable-capped until" in pool.last_refusal
    assert resets_at.isoformat() in pool.last_refusal


def test_first_seating_skips_earlier_entries_lacking_evidence(
    tmp_path: Path,
) -> None:
    clock = [NOW]
    registry = _registry(tmp_path)
    evidence = FakeCapacityEvidence()
    evidence.record(
        CapacityObservation(
            profile_alias="max-c",
            model="fable",
            state="available",
            source="operator_attestation",
            observed_at=NOW - timedelta(hours=1),
        )
    )
    pool = ProfilePool(registry, now=lambda: clock[0], capacity_evidence=evidence)
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=clock[0],
            )
        )

    lease = pool.acquire("demo")

    assert lease is not None
    assert lease.profile_alias == "max-c"
    # A successful seating resets last_refusal, exactly like a
    # successful reserve_replacement does -- it reports only a
    # terminal failure's evidence gaps, never a path that succeeded.
    assert pool.last_refusal is None


def test_first_seating_without_capacity_port_seats_on_auth_health_alone(
    tmp_path: Path,
) -> None:
    # Degrade-safe pin: an un-ported pool (no capacity_evidence) keeps
    # its exact historical auth-health-only first-seating behavior.
    clock = [NOW]
    registry = _registry(tmp_path)
    pool = ProfilePool(registry, now=lambda: clock[0])
    pool.record_health(
        ProfileHealth(
            profile_alias="max-a",
            eligible=True,
            reason="eligible",
            last_checked_at=clock[0],
        )
    )

    lease = pool.acquire("demo")

    assert lease is not None
    assert lease.profile_alias == "max-a"


def test_eligible_replacements_returns_the_unique_candidate(tmp_path: Path) -> None:
    clock = [NOW]
    evidence = FakeCapacityEvidence()
    evidence.record(
        CapacityObservation(
            profile_alias="max-b",
            model="fable",
            state="available",
            source="operator_attestation",
            observed_at=NOW - timedelta(hours=1),
        )
    )
    pool = _gated_pool(tmp_path, clock, evidence)

    result = pool.eligible_replacements("demo", "max-a")

    assert result == ("max-b",)
    assert pool.last_refusal is not None
    assert "max-c" in pool.last_refusal
    assert "max-d" in pool.last_refusal


def test_eligible_replacements_returns_multiple_in_registry_order(
    tmp_path: Path,
) -> None:
    clock = [NOW]
    evidence = FakeCapacityEvidence()
    # Recorded out of registry order on purpose: the result must still
    # come back in registry order (max-b before max-c).
    for alias in ("max-c", "max-b"):
        evidence.record(
            CapacityObservation(
                profile_alias=alias,
                model="fable",
                state="available",
                source="operator_attestation",
                observed_at=NOW - timedelta(hours=1),
            )
        )
    pool = _gated_pool(tmp_path, clock, evidence)

    result = pool.eligible_replacements("demo", "max-a")

    assert result == ("max-b", "max-c")


def test_eligible_replacements_with_none_eligible_names_each_gap(
    tmp_path: Path,
) -> None:
    clock = [NOW]
    pool = _gated_pool(tmp_path, clock, FakeCapacityEvidence())

    result = pool.eligible_replacements("demo", "max-a")

    assert result == ()
    assert pool.last_refusal is not None
    assert "max-b" in pool.last_refusal
    assert "max-c" in pool.last_refusal
    assert "max-d" in pool.last_refusal


def test_eligible_replacements_excludes_an_alias_leased_by_another_project(
    tmp_path: Path,
) -> None:
    clock = [NOW]
    evidence = FakeCapacityEvidence()
    for alias in ("max-b", "max-c"):
        evidence.record(
            CapacityObservation(
                profile_alias=alias,
                model="fable",
                state="available",
                source="operator_attestation",
                observed_at=NOW - timedelta(hours=1),
            )
        )
    pool = _gated_pool(tmp_path, clock, evidence)
    pool.restore("other", "max-b", clock[0])

    result = pool.eligible_replacements("demo", "max-a")

    assert result == ("max-c",)


def test_eligible_replacements_excludes_a_cooling_down_alias(tmp_path: Path) -> None:
    clock = [NOW]
    evidence = FakeCapacityEvidence()
    for alias in ("max-b", "max-c"):
        evidence.record(
            CapacityObservation(
                profile_alias=alias,
                model="fable",
                state="available",
                source="operator_attestation",
                observed_at=NOW - timedelta(hours=1),
            )
        )
    pool = _gated_pool(tmp_path, clock, evidence)
    pool.set_cooldown("max-b", NOW + timedelta(hours=1))

    result = pool.eligible_replacements("demo", "max-a")

    assert result == ("max-c",)


def test_eligible_replacements_does_not_mutate_pool_state(tmp_path: Path) -> None:
    clock = [NOW]
    evidence = FakeCapacityEvidence()
    evidence.record(
        CapacityObservation(
            profile_alias="max-b",
            model="fable",
            state="available",
            source="operator_attestation",
            observed_at=NOW - timedelta(hours=1),
        )
    )
    pool = _gated_pool(tmp_path, clock, evidence)

    first_survey = pool.eligible_replacements("demo", "max-a")
    second_survey = pool.eligible_replacements("demo", "max-a")

    assert first_survey == ("max-b",)
    assert second_survey == ("max-b",)

    # A following reserve_replacement still works (no reservation was
    # consumed by the survey).
    reservation = pool.reserve_replacement("demo", "max-a")
    assert reservation is not None
    assert reservation.profile_alias == "max-b"

    # A completely different project's acquire still sees max-c: the
    # survey neither leased it nor changed its occupancy.
    evidence.record(
        CapacityObservation(
            profile_alias="max-c",
            model="fable",
            state="available",
            source="operator_attestation",
            observed_at=NOW - timedelta(hours=1),
        )
    )
    other = pool.acquire("other")
    assert other is not None
    assert other.profile_alias == "max-c"


def test_durable_cap_refusal_matches_the_private_helper_for_a_capped_alias(
    tmp_path: Path,
) -> None:
    clock = [NOW]
    evidence = FakeCapacityEvidence()
    resets_at = NOW + timedelta(hours=2)
    evidence.record(
        CapacityObservation(
            profile_alias="max-a",
            model="fable",
            state="capped",
            source="provider_limit",
            observed_at=NOW - timedelta(hours=1),
            resets_at=resets_at,
        )
    )
    pool = ProfilePool(
        _registry(tmp_path), now=lambda: clock[0], capacity_evidence=evidence
    )

    direct = pool._durable_cap_refusal("max-a", clock[0])
    public = pool.durable_cap_refusal("max-a")

    assert public == direct
    assert public is not None
    assert "fable-capped until" in public


def test_durable_cap_refusal_is_none_for_fresh_available(tmp_path: Path) -> None:
    clock = [NOW]
    evidence = FakeCapacityEvidence()
    evidence.record(
        CapacityObservation(
            profile_alias="max-a",
            model="fable",
            state="available",
            source="operator_attestation",
            observed_at=NOW - timedelta(hours=1),
        )
    )
    pool = ProfilePool(
        _registry(tmp_path), now=lambda: clock[0], capacity_evidence=evidence
    )

    assert pool.durable_cap_refusal("max-a") is None


# --- INFRA-302 P2 (Sol correction f43f4cad): ReservationPort ---
#
# A live failed-launch reseat's replacement alias must be excluded from
# ordinary profile acquisition at the SAME authoritative boundaries a
# durable reservation is otherwise honored at, not only within the
# reseat module's own selection. ``acquire``, ``reserve_replacement``,
# and ``eligible_replacements`` all consult an optional
# ``ReservationPort`` at selection time; without one wired, behavior is
# unchanged.


class FakeReservations:
    """In-memory ``ReservationPort`` fake for pool-level tests."""

    def __init__(self, aliases: frozenset[str] = frozenset()) -> None:
        self._aliases = aliases

    def reserved_aliases(self) -> frozenset[str]:
        return self._aliases


def test_acquire_skips_a_reserved_alias_and_names_the_refusal(
    tmp_path: Path,
) -> None:
    clock = [NOW]
    evidence = FakeCapacityEvidence()
    for alias in ("max-a", "max-b"):
        evidence.record(
            CapacityObservation(
                profile_alias=alias,
                model="fable",
                state="available",
                source="operator_attestation",
                observed_at=NOW - timedelta(hours=1),
            )
        )
    registry = _registry(tmp_path)
    pool = ProfilePool(
        registry,
        now=lambda: clock[0],
        capacity_evidence=evidence,
        reservations=FakeReservations(frozenset({"max-a"})),
    )
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=clock[0],
            )
        )

    lease = pool.acquire("demo")

    assert lease is not None
    assert lease.profile_alias == "max-b"


def test_acquire_names_a_reserved_alias_when_it_is_the_only_candidate(
    tmp_path: Path,
) -> None:
    """``acquire`` returns on its first accepted candidate, so
    ``last_refusal`` only ever accumulates refusal text for candidates
    reached BEFORE that return (or when every candidate refuses).
    Isolate the reservation as the SOLE refusal reason -- every other
    alias already occupied -- so its exact wording lands on
    ``last_refusal``."""

    clock = [NOW]
    registry = _registry(tmp_path)
    pool = ProfilePool(
        registry,
        now=lambda: clock[0],
        reservations=FakeReservations(frozenset({"max-a"})),
    )
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=clock[0],
            )
        )
    pool.restore("other-b", "max-b", clock[0])
    pool.restore("other-c", "max-c", clock[0])
    pool.restore("other-d", "max-d", clock[0])

    lease = pool.acquire("demo")

    assert lease is None
    assert pool.last_refusal == "max-a: reserved by a live failed-launch reseat"


def test_reserve_replacement_skips_a_reserved_alias(tmp_path: Path) -> None:
    clock = [NOW]
    evidence = FakeCapacityEvidence()
    for alias in ("max-b", "max-c"):
        evidence.record(
            CapacityObservation(
                profile_alias=alias,
                model="fable",
                state="available",
                source="operator_attestation",
                observed_at=NOW - timedelta(hours=1),
            )
        )
    registry = _registry(tmp_path)
    pool = ProfilePool(
        registry,
        now=lambda: clock[0],
        capacity_evidence=evidence,
        reservations=FakeReservations(frozenset({"max-b"})),
    )
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=clock[0],
            )
        )
    pool.restore("demo", "max-a", clock[0])

    reservation = pool.reserve_replacement("demo", "max-a")

    assert reservation is not None
    assert reservation.profile_alias == "max-c"


def test_reserve_replacement_names_a_reserved_alias_when_it_is_the_only_candidate(
    tmp_path: Path,
) -> None:
    """Like ``acquire``, ``reserve_replacement`` returns on its first
    accepted candidate -- isolate the reservation as the SOLE refusal
    reason so its exact wording lands on ``last_refusal``."""

    clock = [NOW]
    registry = _registry(tmp_path)
    pool = ProfilePool(
        registry,
        now=lambda: clock[0],
        reservations=FakeReservations(frozenset({"max-b"})),
    )
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=clock[0],
            )
        )
    pool.restore("demo", "max-a", clock[0])
    pool.restore("other-c", "max-c", clock[0])
    pool.restore("other-d", "max-d", clock[0])

    reservation = pool.reserve_replacement("demo", "max-a")

    assert reservation is None
    assert pool.last_refusal == "max-b: reserved by a live failed-launch reseat"


def test_eligible_replacements_excludes_a_reserved_alias(tmp_path: Path) -> None:
    clock = [NOW]
    evidence = FakeCapacityEvidence()
    for alias in ("max-b", "max-c"):
        evidence.record(
            CapacityObservation(
                profile_alias=alias,
                model="fable",
                state="available",
                source="operator_attestation",
                observed_at=NOW - timedelta(hours=1),
            )
        )
    registry = _registry(tmp_path)
    pool = ProfilePool(
        registry,
        now=lambda: clock[0],
        capacity_evidence=evidence,
        reservations=FakeReservations(frozenset({"max-b"})),
    )
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=clock[0],
            )
        )
    pool.restore("demo", "max-a", clock[0])

    result = pool.eligible_replacements("demo", "max-a")

    assert result == ("max-c",)
    assert pool.last_refusal is not None
    assert "max-b: reserved by a live failed-launch reseat" in pool.last_refusal


def test_pool_without_reservation_port_ignores_a_reserved_alias(
    tmp_path: Path,
) -> None:
    """Without a ``ReservationPort`` wired, selection is byte-for-byte
    unchanged: nothing is ever skipped for this reason -- every
    construction site that predates INFRA-302 P2 keeps working."""

    clock = [NOW]
    evidence = FakeCapacityEvidence()
    for alias in ("max-a", "max-b"):
        evidence.record(
            CapacityObservation(
                profile_alias=alias,
                model="fable",
                state="available",
                source="operator_attestation",
                observed_at=NOW - timedelta(hours=1),
            )
        )
    registry = _registry(tmp_path)
    pool = ProfilePool(registry, now=lambda: clock[0], capacity_evidence=evidence)
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=clock[0],
            )
        )

    lease = pool.acquire("demo")

    assert lease is not None
    assert lease.profile_alias == "max-a"


def test_restore_is_not_blocked_by_a_reserved_alias(tmp_path: Path) -> None:
    """``restore`` rehydrates an already-durable lease unconditionally
    -- it is not a new allocation, so a wired ``ReservationPort`` naming
    the SAME alias must never block it (INFRA-302 P2)."""

    clock = [NOW]
    registry = _registry(tmp_path)
    pool = ProfilePool(
        registry,
        now=lambda: clock[0],
        reservations=FakeReservations(frozenset({"max-a"})),
    )

    lease = pool.restore("demo", "max-a", clock[0])

    assert lease.profile_alias == "max-a"


# --- INFRA-198 (Sol correction a06cbce0): bootstrap gates admission ---
#
# Motivating incident: Hermes selected profile max-a and Claude stopped
# first on the theme chooser and then on repository trust, because the
# profile had authentication but incomplete onboarding/project-trust
# state. Auth health alone is not readiness evidence, so a profile
# whose deterministic bootstrap has not completed must not be seated,
# exactly like a fable-capped candidate is skipped today.


class _AuthenticatedCommand:
    """A ``JsonCommand`` double that always reports first-party Max."""

    def run_json(
        self, command: list[str], env: dict[str, str]
    ) -> dict[str, object]:
        return {
            "loggedIn": True,
            "authMethod": "claude.ai",
            "apiProvider": "firstParty",
            "subscriptionType": "max",
        }


def _bootstrap_registry(tmp_path: Path) -> ProfileRegistry:
    config = tmp_path / "profiles.yaml"
    config.write_text(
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
    return ProfileRegistry.load(config)


def test_reserve_replacement_skips_an_uninitialized_profile_until_bootstrap_completes(
    tmp_path: Path,
) -> None:
    registry = _bootstrap_registry(tmp_path)
    bootstrap = ProfileBootstrap(registry, repo_paths=[tmp_path / "repo"])
    probe = ClaudeProfileProbe(
        registry, _AuthenticatedCommand(), base_env={}, bootstrap=bootstrap
    )

    # max-b is authenticated, but its .claude.json is unparseable, so its
    # bootstrap fails closed and it must never be seated.
    config_dir = registry.get("max-b").config_dir
    config_dir.mkdir(parents=True)
    (config_dir / ".claude.json").write_text("{not valid json", encoding="utf-8")

    pool = ProfilePool(registry, now=lambda: NOW)
    for profile in registry.profiles:
        pool.record_health(probe.check(profile.alias))
    pool.restore("demo", "max-a", NOW)

    reservation = pool.reserve_replacement("demo", "max-a")

    # max-b (next in scheduling order) is skipped for its unresolved
    # bootstrap; max-c is the first candidate whose bootstrap completed.
    assert reservation is not None
    assert reservation.profile_alias == "max-c"

    # An operator repairs max-b's file; the next probe cycle lets its
    # bootstrap complete and restores it as a seatable candidate.
    (config_dir / ".claude.json").write_text("{}", encoding="utf-8")
    pool.cancel_replacement("demo")
    pool.record_health(probe.check("max-b"))

    repaired_reservation = pool.reserve_replacement("demo", "max-a")

    assert repaired_reservation is not None
    assert repaired_reservation.profile_alias == "max-b"


def test_context_only_rotation_retains_the_incumbent_profile(
    tmp_path: Path,
) -> None:
    # A context-only (session-only) rotation keeps the same profile, so
    # it needs no new-capacity evidence and must not consume another
    # profile's occupancy.
    clock = [NOW]
    evidence = FakeCapacityEvidence()
    # INFRA-302: first seating is now capacity-gated too, so the next
    # project's acquire() needs fresh evidence on the alias it expects
    # to land on.
    evidence.record(
        CapacityObservation(
            profile_alias="max-b",
            model="fable",
            state="available",
            source="operator_attestation",
            observed_at=NOW - timedelta(hours=1),
        )
    )
    pool = _gated_pool(tmp_path, clock, evidence)

    retained = pool.reserve_context_only("demo")

    assert retained.profile_alias == "max-a"
    # No other profile's occupancy was consumed: the next project still
    # gets the first free slot.
    other = pool.acquire("other")
    assert other is not None
    assert other.profile_alias == "max-b"


def _rotation_kind_harness(
    tmp_path: Path,
    name: str,
    *,
    runner_factory: Callable[[], RecordingRunner] = RecordingRunner,
) -> tuple[Database, QueueService, ProjectCellService, HandoffService, RecordingRunner]:
    """An isolated cell/handoff/pool fixture set, in the style of
    ``test_old_lead_retires_only_after_acknowledgement``: a fresh
    profiles.yaml/state.db pair per ``name`` so two scenarios in one
    test never share durable state."""

    root = tmp_path / name
    root.mkdir()
    config = root / "profiles.yaml"
    config.write_text(
        "profiles:\n"
        "  - {alias: max-a, config_dir: /tmp/max-a}\n"
        "  - {alias: max-b, config_dir: /tmp/max-b}\n"
        "  - {alias: max-c, config_dir: /tmp/max-c}\n"
        "  - {alias: max-d, config_dir: /tmp/max-d}\n",
        encoding="utf-8",
    )
    registry = ProfileRegistry.load(config)
    profiles = ProfilePool(registry)
    for profile in registry.profiles:
        profiles.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=datetime(2026, 8, 26, tzinfo=UTC),
            )
        )
    database = Database.open(root / "state.db")
    events = EventStore(database)
    queue = QueueService(database, events, {"demo"})
    runner = runner_factory()
    runner.database = database
    handoffs = HandoffService(database, handoff_ids=lambda: "handoff-1")
    cells = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=RecordingLinear(),
        project_paths={"demo": root},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        handoffs=handoffs,
        replacement_session_ids=lambda: UUID(
            "22222222-2222-4222-8222-222222222222"
        ),
    )
    return database, queue, cells, handoffs, runner


@pytest.mark.asyncio
async def test_context_rotation_keeps_profile_and_provider_limit_switches_account(
    tmp_path: Path,
) -> None:
    """INFRA-184: the rotation kind is derived from the ``reason`` on the
    durable ``project_cell.handoff_required`` event that put the cell into
    its current handoff episode. A context-caused episode reuses the
    incumbent's own healthy profile (``reserve_context_only``) via
    ``prepare_takeover``; a provider-limit-caused episode switches to a
    genuinely different profile (``reserve_replacement``), exactly as
    before. INFRA-302: the rotation kind is now visible at the
    ``prepare_takeover`` boundary -- it mints the replacement identity
    and stages it, and ``rotate`` only commits it."""

    # Scenario A: a context-threshold cause keeps the incumbent's profile.
    database, queue, cells, handoffs, _runner = _rotation_kind_harness(
        tmp_path, "session"
    )
    try:
        admit(queue, "ENG-9")
        await cells.dispatch("ENG-9")
        assert cells.request_checkpoint("cell-demo", "context_rotation") is True
        record = handoffs.submit(valid_handoff())

        replacement_session, replacement_profile = cells.prepare_takeover(
            "cell-demo", record.handoff_id
        )
        assert replacement_profile == "max-a"

        rotated = await cells.rotate("cell-demo", record.handoff_id)

        assert rotated.profile_alias == "max-a"
        assert rotated.session_id == replacement_session
    finally:
        database.close()

    # Scenario B: a provider-limit cause switches to a different profile.
    database, queue, cells, handoffs, _runner = _rotation_kind_harness(
        tmp_path, "account"
    )
    try:
        admit(queue, "ENG-9")
        await cells.dispatch("ENG-9")
        assert cells.request_checkpoint("cell-demo", "subscription_limit") is True
        record = handoffs.submit(valid_handoff())

        replacement_session, replacement_profile = cells.prepare_takeover(
            "cell-demo", record.handoff_id
        )
        assert replacement_profile == "max-b"

        rotated = await cells.rotate("cell-demo", record.handoff_id)

        assert rotated.profile_alias == "max-b"
        assert rotated.session_id == replacement_session
    finally:
        database.close()


# test_session_rotation_escalates_to_account_on_provider_limit is retired
# (not ported): the old runner-driven retry loop that caught a
# same-profile attempt's OWN provider.limit and escalated to an account
# rotation mid-turn no longer exists. rotate() and prepare_takeover()
# never start or drive a replacement session, so a replacement now hits
# a provider limit (if at all) in its own VISIBLE staged/active seat,
# and that is ingested by the daemon's seat-capacity sweep like any
# other seat -- not by this service's rotation path.


# test_replacement_first_turn_plans_and_executes is retired (not
# ported): it exercised the removed headless first-turn prompt/runner
# machinery verbatim -- REPLACEMENT_FIRST_TURN_INSTRUCTION wording,
# runner.start_requests, the structured handoff.acknowledged output
# schema, and a stream-observed tool use backing the acknowledgement.
# prepare_takeover() never starts or drives a replacement session at
# all -- it reserves a profile, mints a session, issues the first-turn
# permit, and acknowledges the handoff directly -- so none of that
# prompt/schema/stream machinery has a counterpart to port.


@pytest.mark.asyncio
async def test_first_turn_runs_under_a_durable_permit_not_prompt_wording(
    tmp_path: Path,
) -> None:
    """INFRA-184 (reopened) / INFRA-302: after ``prepare_takeover`` stages
    a replacement but before ``rotate`` commits its transfer, the
    replacement is NOT yet the durable owner -- the incumbent stays
    current -- and the replacement's own ``work_context`` read is
    answered only by the permit ``prepare_takeover`` issued, never by
    prompt wording or any self-report. ``rotate`` then consumes exactly
    that permit."""

    database, queue, cells, handoffs, runner = _rotation_kind_harness(
        tmp_path, "permit-probe"
    )
    try:
        admit(queue, "ENG-9")
        await cells.dispatch("ENG-9")
        record = handoffs.submit(valid_handoff())

        replacement_session, _replacement_profile = cells.prepare_takeover(
            "cell-demo", record.handoff_id
        )

        context = work_context(database, str(replacement_session))
        assert context is not None
        assert context["session_id"] == str(replacement_session)
        assert context["cell_id"] == "cell-demo"
        incumbent_owner = database.scalar(
            "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
        )
        assert incumbent_owner == str(SESSION_ID)
        provisional = context["provisional_authority"]
        assert isinstance(provisional, dict)
        assert provisional["handoff_id"] == record.handoff_id
        assert provisional["incumbent_session_id"] == str(SESSION_ID)
        permit_id = provisional["permit_id"]
        assert database.scalar(
            "SELECT state FROM handoff_execution_permits WHERE permit_id = ?",
            (permit_id,),
        ) == "active"
        assert runner.start_count == 1  # only the incumbent's own dispatch turn

        await cells.rotate("cell-demo", record.handoff_id)

        assert database.scalar(
            "SELECT state FROM handoff_execution_permits WHERE permit_id = ?",
            (permit_id,),
        ) == "consumed"
        assert live_permit_for_replacement(
            database, str(replacement_session)
        ) is None
    finally:
        database.close()


# test_acknowledge_only_replacement_does_not_commit_rotation is retired
# (not ported): it drove the removed runner/stream first turn to prove a
# self-reported or child-only "acknowledgement" with no observed lead
# action could not back a transfer. prepare_takeover() never runs a
# replacement turn or reads its stream at all -- it acknowledges the
# handoff directly once the permit is issued -- so there is no
# acknowledge-only turn left to refuse.
#
# Also retired (not ported), for the same reason -- each drove the
# removed runner/stream first turn (a real ``ClaudeEventParser`` pass or
# a hand-built event sequence) to prove which OBSERVED tool use on the
# replacement's own stream could or could not back its acknowledgement:
# test_a_rejected_or_mismatched_tool_use_cannot_back_an_acknowledgement,
# test_a_denied_first_attempt_does_not_block_a_later_completed_action,
# test_a_completed_action_in_the_same_record_as_a_denied_one_transfers,
# test_a_record_with_no_completed_action_still_cannot_transfer, and
# test_read_only_bash_never_backs_an_acknowledgement. prepare_takeover()
# never starts a replacement session or reads its stream, so there is no
# observed-tool-use gate left for any of them to exercise.


@pytest.mark.asyncio
async def test_recovery_never_reruns_a_committed_first_action(
    tmp_path: Path,
) -> None:
    """INFRA-184 (reopened), regression 3: a rotation that durably
    acknowledged -- with the observed first-action proof -- and then
    crashed before its transfer committed is completed from the persisted
    identities with ZERO further runner turns, so the replacement's
    already-begun first action is never re-run and its proof is unchanged."""

    database, queue, cells, handoffs, runner = _rotation_kind_harness(
        tmp_path, "recover"
    )
    try:
        admit(queue, "ENG-9")
        await cells.dispatch("ENG-9")
        record = handoffs.submit(valid_handoff())
        replacement = UUID("22222222-2222-4222-8222-222222222222")
        proof = "toolu_first_action Bash: hermes-orchestrator candidate-ready"
        # The prior run issued the first-turn permit, observed the action,
        # durably acknowledged (same profile: a session-kind rotation),
        # then crashed before the transfer -- leaving the permit active.
        permit = cells._permits.issue(
            handoff_id=record.handoff_id,
            cell_id="cell-demo",
            project_key="demo",
            incumbent_session_id=str(SESSION_ID),
            replacement_session_id=str(replacement),
            replacement_profile_alias="max-a",
            worktree=None,
            head_sha=None,
            work_claim_id=database.scalar(
                "SELECT claim_id FROM work_claims WHERE cell_id = 'cell-demo' "
                "AND state = 'active'"
            ),
        )
        handoffs.acknowledge(
            record.handoff_id,
            replacement,
            "Run the failing unit test and correct ENG-9.",
            profile_alias="max-a",
            first_action_started="Ran the failing ENG-9 unit test.",
            first_action_observed=proof,
        )
        starts_before = runner.start_count
        row = handoffs.get(record.handoff_id)
        assert row.state == "acknowledged"

        await cells.rotate("cell-demo", record.handoff_id)

        assert runner.start_count == starts_before
        assert runner.resume_count == 0
        recovered = handoffs.get(record.handoff_id)
        assert recovered.state == "acknowledged"
        assert recovered.first_action_observed == proof
        assert recovered.first_action_started == "Ran the failing ENG-9 unit test."
        assert recovered.replacement_session_id == replacement
        assert database.scalar(
            "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
        ) == str(replacement)
        # The already-acknowledged permit was consumed by the recovery
        # transfer -- not re-issued, not re-run.
        consumed = cells._permits.get(permit.permit_id)
        assert consumed.state == "consumed"
        assert database.scalar(
            "SELECT COUNT(*) FROM handoff_execution_permits"
        ) == 1
    finally:
        database.close()


@pytest.mark.asyncio
async def test_recovery_refuses_after_a_post_acknowledgement_revocation(
    tmp_path: Path,
) -> None:
    """Sol correction 0f613d86 packet 3 / INFRA-302: a handoff can be
    acknowledged (via ``prepare_takeover``) while its first-turn permit
    is later revoked out from under it (e.g. an operator or expiry
    sweep) -- ``rotate`` must resolve that revoked permit by exact
    identity and refuse, never treat it as "no permit" and transfer
    through the legacy permit-free path."""

    database, queue, cells, handoffs, runner = _rotation_kind_harness(
        tmp_path, "revoked-permit"
    )
    try:
        admit(queue, "ENG-9")
        await cells.dispatch("ENG-9")
        record = handoffs.submit(valid_handoff())

        cells.prepare_takeover("cell-demo", record.handoff_id)
        permit = cells._permits.for_handoff(record.handoff_id)[0]
        assert permit.state == "active"
        cells._permits.revoke(permit.permit_id, reason="test revoked")

        assert handoffs.get(record.handoff_id).state == "acknowledged"
        starts = runner.start_count

        with pytest.raises(RotationBlocked, match="revoked"):
            await cells.rotate("cell-demo", record.handoff_id)

        assert runner.start_count == starts
        assert database.scalar(
            "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
        ) == str(SESSION_ID)
        assert cells._permits.get(permit.permit_id).state == "revoked"
    finally:
        database.close()


@pytest.mark.asyncio
async def test_recovery_refuses_a_missing_current_era_permit(
    tmp_path: Path,
) -> None:
    """A current-era acknowledgement (it carries first-action fields) whose
    permit rows are gone cannot take the permit-free path."""

    database, queue, cells, handoffs, runner = _rotation_kind_harness(
        tmp_path, "missing-permit"
    )
    try:
        admit(queue, "ENG-9")
        await cells.dispatch("ENG-9")
        record = handoffs.submit(valid_handoff())
        handoffs.acknowledge(
            record.handoff_id,
            UUID("22222222-2222-4222-8222-222222222222"),
            "Run the failing unit test and correct ENG-9.",
            profile_alias="max-a",
            first_action_started="Ran the failing ENG-9 unit test.",
            first_action_observed="Bash: hermes-orchestrator candidate-ready",
        )
        assert cells._permits.for_handoff(record.handoff_id) == []

        with pytest.raises(RotationBlocked, match="no first-turn execution permit"):
            await cells.rotate("cell-demo", record.handoff_id)

        assert runner.start_count == 1
        assert database.scalar(
            "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
        ) == str(SESSION_ID)
    finally:
        database.close()


@pytest.mark.asyncio
async def test_pre_migration_acknowledgement_recovers_on_the_compatibility_path(
    tmp_path: Path,
) -> None:
    """A genuine pre-migration acknowledgement -- no permit was ever issued
    for the handoff and the row carries no first-action fields -- follows
    the explicit permit-free compatibility path."""

    database, queue, cells, handoffs, runner = _rotation_kind_harness(
        tmp_path, "pre-migration"
    )
    try:
        admit(queue, "ENG-9")
        await cells.dispatch("ENG-9")
        record = handoffs.submit(valid_handoff())
        replacement = UUID("22222222-2222-4222-8222-222222222222")
        handoffs.acknowledge(
            record.handoff_id,
            replacement,
            "Run the failing unit test and correct ENG-9.",
            profile_alias="max-a",
        )

        await cells.rotate("cell-demo", record.handoff_id)

        assert runner.start_count == 1
        assert database.scalar(
            "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
        ) == str(replacement)
        assert cells._permits.for_handoff(record.handoff_id) == []
    finally:
        database.close()


@pytest.mark.asyncio
async def test_recovery_refuses_a_permit_issued_for_another_replacement(
    tmp_path: Path,
) -> None:
    """INFRA-184 (reopened): a foreign first-turn permit on the cell fails
    recovery closed -- zero transfer, the incumbent unchanged."""

    database, queue, cells, handoffs, runner = _rotation_kind_harness(
        tmp_path, "recover-foreign"
    )
    try:
        admit(queue, "ENG-9")
        await cells.dispatch("ENG-9")
        record = handoffs.submit(valid_handoff())
        replacement = UUID("22222222-2222-4222-8222-222222222222")
        foreign = cells._permits.issue(
            handoff_id=record.handoff_id,
            cell_id="cell-demo",
            project_key="demo",
            incumbent_session_id=str(SESSION_ID),
            replacement_session_id="33333333-3333-4333-8333-333333333333",
            replacement_profile_alias="max-a",
            worktree=None,
            head_sha=None,
            work_claim_id=database.scalar(
                "SELECT claim_id FROM work_claims WHERE cell_id = 'cell-demo' "
                "AND state = 'active'"
            ),
        )
        handoffs.acknowledge(
            record.handoff_id,
            replacement,
            "Run the failing unit test and correct ENG-9.",
            profile_alias="max-a",
            first_action_started="Ran the failing ENG-9 unit test.",
            first_action_observed=(
                "toolu_first_action Bash: hermes-orchestrator candidate-ready"
            ),
        )

        with pytest.raises(
            RotationBlocked, match="different cell, incumbent, or replacement"
        ):
            await cells.rotate("cell-demo", record.handoff_id)

        assert runner.start_count == 1
        assert database.scalar(
            "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
        ) == str(SESSION_ID)
        assert cells._permits.get(foreign.permit_id).state == "active"
    finally:
        database.close()


@pytest.mark.asyncio
async def test_rotation_blocked_message_names_the_evidence_gap(
    tmp_path: Path,
) -> None:
    """``prepare_takeover``'s ``NO_REPLACEMENT_PROFILE_MESSAGE`` refusal
    names the pool's exact evidence gap -- here, no fable capacity
    evidence at all for the next-in-order candidate."""

    registry = _registry(tmp_path)
    clock = [NOW]
    evidence = FakeCapacityEvidence()
    # INFRA-302: first seating is capacity-gated too, so max-a (the
    # alias dispatch is expected to land the incumbent on) needs fresh
    # evidence; the other three deliberately have none, so the later
    # replacement reservation still refuses on the evidence gap this
    # test asserts.
    evidence.record(
        CapacityObservation(
            profile_alias="max-a",
            model="fable",
            state="available",
            source="operator_attestation",
            observed_at=clock[0] - timedelta(hours=1),
        )
    )
    profiles = ProfilePool(
        registry,
        now=lambda: clock[0],
        capacity_evidence=evidence,
    )
    for profile in registry.profiles:
        profiles.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=clock[0],
            )
        )
    database = Database.open(tmp_path / "state.db")
    try:
        events = EventStore(database)
        queue = QueueService(database, events, {"demo"})
        runner = RecordingRunner()
        runner.database = database
        handoffs = HandoffService(database, handoff_ids=lambda: "handoff-1")
        cells = ProjectCellService(
            database=database,
            events=events,
            queue=queue,
            profiles=profiles,
            runner=runner,
            linear=RecordingLinear(),
            project_paths={"demo": tmp_path},
            session_ids=lambda: SESSION_ID,
            cell_ids=lambda: "cell-demo",
            now=lambda: clock[0],
            handoffs=handoffs,
        )
        admit(queue, "ENG-9")
        await cells.dispatch("ENG-9")
        record = handoffs.submit(valid_handoff())

        with pytest.raises(RotationBlocked) as excinfo:
            cells.prepare_takeover("cell-demo", record.handoff_id)

        message = str(excinfo.value)
        assert message.startswith(NO_REPLACEMENT_PROFILE_MESSAGE)
        assert "no current fable capacity evidence" in message
    finally:
        database.close()
