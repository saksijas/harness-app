"""Tests for ``adopt-hooks`` -- the supported causally-verified
relaunch transition for a HEALTHY, not-yet-adopted managed classic lead
(INFRA-291, reviewer correction packet 4)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxBinding, CmuxSurfaceBindings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.hook_adoption import HookAdoptionState
from hermes_orchestrator.hook_install import HookRegistration
from hermes_orchestrator.hook_relaunch import (
    ADOPT_HOOKS_REFUSAL_REASONS,
    AdoptHooks,
    AdoptHooksRefused,
    adopt_hooks_command,
)
from hermes_orchestrator.stalls import StallEvidence
from hermes_orchestrator.system_winddown import (
    complete_resume,
    request_resume,
    request_wind_down,
)
from tests.test_lead_restart import FakeChildren, FakePort, root

NOW = datetime(2026, 9, 8, 12, 0, 0, tzinfo=UTC)
CELL = "cell-demo"
SESSION = "99999999-9999-4999-8999-999999999999"
REF = CmuxSurfaceRef(
    workspace_uuid="11111111-1111-4111-8111-111111111111",
    surface_uuid="11111111-1111-4111-8111-222222222222",
)
STORED_COMMAND = f"claude --resume {SESSION}"
STALLED_EVIDENCE = StallEvidence(no_material_change_seconds=1800, process_alive=False)
HEALTHY_EVIDENCE = StallEvidence()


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


def bind_lead(bindings: CmuxSurfaceBindings) -> CmuxBinding:
    return bindings.bind_lead(
        project_key="demo",
        cell_id=CELL,
        session_id=SESSION,
        profile_alias="max-a",
        ref=REF,
    )


def fake_state(*, adopted: bool, reason: str) -> HookAdoptionState:
    return HookAdoptionState(
        settings_registration=HookRegistration(
            stop_callbacks=(), events={}, preferred_notif_channel=None
        ),
        settings_diagnostics=() if reason != "SETTINGS_INVALID" else ("bad",),
        channel=None,
        seat_launched_at=None,
        settings_mtime=None,
        adopted=adopted,
        reason=reason,
    )


def make_adopt_hooks(
    database: Database,
    bindings: CmuxSurfaceBindings,
    port: FakePort,
    *,
    evidence: StallEvidence = HEALTHY_EVIDENCE,
    hook_adoption_probe,
    children: FakeChildren | None = None,
    root_probe=None,
    sleep=None,
    resume_reader=None,
) -> AdoptHooks:
    async def _default_sleep(_seconds: float) -> None:
        return None

    return AdoptHooks(
        database,
        bindings,
        port,
        evidence_source=lambda _binding: evidence,
        children=children if children is not None else FakeChildren(),
        resume_reader=resume_reader or (lambda _ref: STORED_COMMAND),
        root_probe=root_probe or (lambda _session_id: None),
        now=lambda: NOW,
        sleep=sleep or _default_sleep,
        hook_adoption_probe=hook_adoption_probe,
    )


def test_adopt_hooks_command_argv_shape() -> None:
    assert adopt_hooks_command("demo", SESSION) == [
        "hermes-orchestrator",
        "adopt-hooks",
        "--project",
        "demo",
        "--session",
        SESSION,
    ]


def test_refuses_no_active_lead(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    port = FakePort()
    operation = make_adopt_hooks(
        database,
        bindings,
        port,
        hook_adoption_probe=lambda _p, _s: fake_state(adopted=False, reason="X"),
    )

    with pytest.raises(AdoptHooksRefused) as excinfo:
        asyncio.run(operation.run(CELL, wait_seconds=1))

    assert excinfo.value.reason == "no_active_lead"
    assert port.respawn_calls == []


def test_refuses_already_adopted(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    bind_lead(bindings)
    port = FakePort()
    operation = make_adopt_hooks(
        database,
        bindings,
        port,
        hook_adoption_probe=lambda _p, _s: fake_state(
            adopted=True, reason="HOOKS_ADOPTED"
        ),
    )

    with pytest.raises(AdoptHooksRefused) as excinfo:
        asyncio.run(operation.run(CELL, wait_seconds=1))

    assert excinfo.value.reason == "already_adopted"
    # Nothing was ever touched -- never even the child/lease machinery.
    assert port.respawn_calls == []


def test_refuses_settings_invalid_without_ever_respawning(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    bind_lead(bindings)
    port = FakePort()
    operation = make_adopt_hooks(
        database,
        bindings,
        port,
        hook_adoption_probe=lambda _p, _s: fake_state(
            adopted=False, reason="SETTINGS_INVALID"
        ),
    )

    with pytest.raises(AdoptHooksRefused) as excinfo:
        asyncio.run(operation.run(CELL, wait_seconds=1))

    assert excinfo.value.reason == "settings_invalid"
    assert port.respawn_calls == []


def test_refuses_a_genuinely_stalled_seat_naming_seat_is_stalled(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """adopt-hooks is for a HEALTHY Seat only -- a corroborated stall
    must go through restart-stalled-lead instead; the ordered
    child/lease claim IS taken here (the shared machinery evaluates
    the stall precondition after acquiring it), unlike the two
    adopt-hooks-specific preconditions above."""

    bind_lead(bindings)
    port = FakePort()
    operation = make_adopt_hooks(
        database,
        bindings,
        port,
        evidence=STALLED_EVIDENCE,
        hook_adoption_probe=lambda _p, _s: fake_state(
            adopted=False, reason="SEAT_PREDATES_SETTINGS"
        ),
    )

    with pytest.raises(AdoptHooksRefused) as excinfo:
        asyncio.run(operation.run(CELL, wait_seconds=1))

    assert excinfo.value.reason == "seat_is_stalled"
    assert excinfo.value.reason in ADOPT_HOOKS_REFUSAL_REASONS
    assert port.respawn_calls == []


def test_refuses_children_active_delegated_from_the_shared_machinery(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """The child-first claim IS taken by the shared machinery (after
    both adopt-hooks-specific preconditions above already passed), and
    an active managed child refuses it exactly like restart-stalled-
    lead's own ``children_active`` refusal -- reused verbatim, never
    reimplemented."""

    bind_lead(bindings)
    port = FakePort()
    operation = make_adopt_hooks(
        database,
        bindings,
        port,
        hook_adoption_probe=lambda _p, _s: fake_state(
            adopted=False, reason="SEAT_PREDATES_SETTINGS"
        ),
        children=FakeChildren(active=True),
    )

    with pytest.raises(AdoptHooksRefused) as excinfo:
        asyncio.run(operation.run(CELL, wait_seconds=1))

    assert excinfo.value.reason == "children_active"
    assert port.respawn_calls == []


@pytest.mark.parametrize(
    ("resume_reader", "expected_reason"),
    [
        (lambda _ref: None, "resume_command_missing"),
        (lambda _ref: "", "resume_command_missing"),
        (
            lambda _ref: (_ for _ in ()).throw(RuntimeError("cmux exploded")),
            "resume_command_unreadable",
        ),
        (lambda _ref: "rm -rf /", "resume_command_invalid"),
    ],
    ids=["missing", "empty", "unreadable", "invalid"],
)
def test_refuses_fail_closed_for_every_unusable_stored_resume_command(
    database: Database,
    bindings: CmuxSurfaceBindings,
    resume_reader,
    expected_reason: str,
) -> None:
    """INFRA-291 continuation: ``adopt-hooks`` never claims success and
    never falls back to a plain relaunch for a missing, empty,
    unreadable, or invalid stored resume command -- it refuses fail-
    closed, typed exactly, with no cmux mutation (``respawn_calls``
    stays empty) and no ``managed_launches`` row recorded. This is the
    SAME shared ``lead_restart`` resume-read/validate step
    ``restart-stalled-lead`` itself uses (see
    ``test_lead_restart.py``'s own
    ``test_refuses_before_terminating_when_the_stored_resume_command_
    is_*`` tests) -- exercised here through ``AdoptHooks``'s own
    ``require_stalled=False`` configuration to prove the fail-closed
    behavior holds for THIS transition too, never just the one it
    reuses machinery from."""

    bind_lead(bindings)
    port = FakePort()
    operation = make_adopt_hooks(
        database,
        bindings,
        port,
        hook_adoption_probe=lambda _p, _s: fake_state(
            adopted=False, reason="SEAT_PREDATES_SETTINGS"
        ),
        resume_reader=resume_reader,
    )

    with pytest.raises(AdoptHooksRefused) as excinfo:
        asyncio.run(operation.run(CELL, wait_seconds=1))

    assert excinfo.value.reason == expected_reason
    assert excinfo.value.reason in ADOPT_HOOKS_REFUSAL_REASONS
    # Fail-closed: no cmux mutation and no durable launch record.
    assert port.respawn_calls == []
    assert (
        database.execute("SELECT COUNT(*) AS n FROM managed_launches").fetchone()[
            "n"
        ]
        == 0
    )


@pytest.mark.asyncio
async def test_refuses_respawn_while_system_wound_down(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """INFRA-330: ``AdoptHooks`` inherits ``lead_restart``'s gate
    verbatim -- it shares the exact respawn call -- so a durably wound-
    down system refuses zero-write on the launch side, and the same
    transition proceeds once the operator explicitly resumes."""

    bind_lead(bindings)
    port = FakePort()
    events = EventStore(database)
    request_wind_down(database, events=events, actor="operator", reason="test off")

    operation = make_adopt_hooks(
        database,
        bindings,
        port,
        hook_adoption_probe=lambda _p, _s: fake_state(
            adopted=False, reason="SEAT_PREDATES_SETTINGS"
        ),
    )

    with pytest.raises(AdoptHooksRefused) as excinfo:
        await operation.run(CELL, wait_seconds=0)

    assert excinfo.value.reason == "system_held"
    assert excinfo.value.reason in ADOPT_HOOKS_REFUSAL_REASONS
    assert "winding_down" in excinfo.value.detail
    assert port.respawn_calls == []

    request_resume(database, events=events, actor="operator", reason="test on")
    complete_resume(database, events=events)

    resumed = make_adopt_hooks(
        database,
        bindings,
        port,
        hook_adoption_probe=lambda _p, _s: fake_state(
            adopted=False, reason="SEAT_PREDATES_SETTINGS"
        ),
    )
    report = await resumed.run(CELL, wait_seconds=0)
    assert port.respawn_calls == [(REF, STORED_COMMAND)]
    assert report.diagnosis_reason == "healthy"


@pytest.mark.asyncio
async def test_healthy_not_adopted_seat_respawns_and_records_the_launch(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """The success path: a healthy, not-yet-adopted Seat is respawned
    through the SAME machinery restart-stalled-lead uses, and the
    resulting report carries the causal read-back."""

    bind_lead(bindings)
    port = FakePort()
    probe_states = iter(
        [
            fake_state(adopted=False, reason="SEAT_PREDATES_SETTINGS"),
            fake_state(adopted=True, reason="HOOKS_ADOPTED"),
        ]
    )
    recorded: list[tuple[str, str, int, int | None]] = []

    def _hook_adoption_probe(_project_key: str, _session_id: str) -> HookAdoptionState:
        return next(probe_states)

    probe_calls = {"count": 0}

    def _root_probe(_session_id: str) -> object | None:
        probe_calls["count"] += 1
        return root(4242) if probe_calls["count"] == 1 else root(9001)

    async def _sleep_and_register(_seconds: float) -> None:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO channel_registrations("
                "registration_id, project_key, cell_id, session_id, "
                "profile_alias, generation, state, connected_at, peer_pid, "
                "seat_pid) VALUES ('reg-1', 'demo', ?, ?, 'max-a', 1, "
                "'active', ?, 4001, 9001)",
                (CELL, SESSION, NOW.isoformat()),
            )

    def _recorder(
        cell_id: str,
        session_id: str,
        generation: int,
        seat_pid: int | None,
        evidence: object,
    ) -> None:
        recorded.append((cell_id, session_id, generation, seat_pid))

    operation = AdoptHooks(
        database,
        bindings,
        port,
        evidence_source=lambda _binding: HEALTHY_EVIDENCE,
        children=FakeChildren(),
        resume_reader=lambda _ref: STORED_COMMAND,
        root_probe=_root_probe,
        now=lambda: NOW,
        sleep=_sleep_and_register,
        hook_adoption_probe=_hook_adoption_probe,
        managed_launch_recorder=_recorder,
    )

    report = await operation.run(CELL, wait_seconds=5)

    assert report.verified is True
    assert report.diagnosis_reason == "healthy"
    assert report.hooks_adopted is True
    # No ``managed_launch_evidence`` builder was configured -- the
    # stored command is respawned unchanged, exactly as before this
    # correction.
    assert port.respawn_calls == [(REF, STORED_COMMAND)]
    assert recorded == [(CELL, SESSION, 1, 9001)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lane_role", "lane_token"),
    [("review", " HARNESS_LANE_ROLE=review"), ("development", "")],
)
async def test_adopt_hooks_respawn_keeps_the_binding_rows_lane(
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    lane_role: str,
    lane_token: str,
) -> None:
    """INFRA-398 (second critique A2): ``adopt-hooks`` is the rollout
    step after ``hooks-install``. With the production evidence builder
    and recorder it wires, a review seat's respawn command and recorded
    launch row keep ``HARNESS_LANE_ROLE=review``; a development seat's
    are exactly what they were before the lane existed."""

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
    managed = (
        "env CMUX_CLAUDE_HOOKS_DISABLED=1 "
        "CMUX_CLAUDE_HOOK_CMUX_BIN=/opt/cmux/bin/cmux"
    )
    port = FakePort()
    probe_states = iter(
        [
            fake_state(adopted=False, reason="SEAT_PREDATES_SETTINGS"),
            fake_state(adopted=True, reason="HOOKS_ADOPTED"),
        ]
    )
    probe_calls = {"count": 0}

    def _root_probe(_session_id: str) -> object | None:
        probe_calls["count"] += 1
        return root(4242) if probe_calls["count"] == 1 else root(9001)

    async def _sleep_and_register(_seconds: float) -> None:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO channel_registrations("
                "registration_id, project_key, cell_id, session_id, "
                "profile_alias, generation, state, connected_at, peer_pid, "
                "seat_pid) VALUES ('reg-1', 'demo', ?, ?, 'max-a', 1, "
                "'active', ?, 4001, 9001)",
                (CELL, SESSION, NOW.isoformat()),
            )

    operation = AdoptHooks(
        database,
        bindings,
        port,
        evidence_source=lambda _binding: HEALTHY_EVIDENCE,
        children=FakeChildren(),
        resume_reader=lambda _ref: f"{managed}{lane_token} {STORED_COMMAND}",
        root_probe=_root_probe,
        now=lambda: NOW,
        sleep=_sleep_and_register,
        hook_adoption_probe=lambda _p, _s: next(probe_states),
        managed_launch_recorder=production_managed_launch_recorder(database),
        managed_launch_evidence=production_managed_launch_evidence(
            database, registry, cmux_cli="/opt/cmux/bin/cmux"
        ),
    )

    report = await operation.run(CELL, wait_seconds=5)

    assert report.verified is True
    expected_command = f"{managed}{lane_token} {STORED_COMMAND}"
    assert port.respawn_calls == [(REF, expected_command)]
    launch = newest_launch(
        database, cell_id=CELL, session_id=SESSION, generation=binding.generation
    )
    assert launch is not None
    assert launch.command == expected_command
