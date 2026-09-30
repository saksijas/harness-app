"""INFRA-250: production-composed proof of the Photon ``orchestrator`` route.

Unlike ``tests/remote/test_orchestrator_route.py`` (which proves the
CONSUMER/CONTEXT identity split and real delivery through
``OrchestratorSurfaceWakeTransport``/``LeadWakeDelivery``), this module
proves the OTHER half of the same feature: the Photon gateway's own
process-local wiring in ``build_photon_dependencies`` -- exactly as
``cli.py``'s ``photon-gateway`` command composes it -- reading the
Orchestrator consumer identity STRICTLY from ``settings.hermes.wake_target``
(never a lifecycle, which this process never owns) and durably recording
receipt through the SAME ``OrchestratorInstructions`` the daemon uses,
without ever attempting delivery itself.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.config import (
    HermesRuntimeConfig,
    HermesWakeTarget,
    PolicyConfig,
    ProjectConfig,
    Settings,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.remote.photon import (
    NOT_AUTHORIZED_REPLY,
    OPERATOR_NUMBER_ACCOUNT,
    PHOTON_SERVICE,
    SENDER_SIGNING_ACCOUNT,
)
from hermes_orchestrator.remote.serve import (
    build_photon_dependencies,
    run_photon_gateway,
)
from tests.remote.test_auth import FakeKeychain
from tests.remote.test_photon_runner import (
    OPERATOR_NUMBER,
    SIGNING_SECRET,
    FakeTransport,
    envelope,
)

CONTEXT_SESSION = "44444444-4444-4444-8444-444444444444"
INSTRUCTION_TEXT = "Please rebase the wiring branch"
ORCHESTRATOR_SESSION = "orch-main"
STALE_ORCHESTRATOR_SESSION = "orch-stale"
_ORCHESTRATOR_OWNER_UNAVAILABLE_REPLY = (
    "Orchestrator owner is unavailable or ambiguous; instruction refused."
)


@pytest.fixture
def database(tmp_path: Path):
    opened = Database.open(tmp_path / "state.db")
    yield opened
    opened.close()


@pytest.fixture
def playbook_path(tmp_path: Path) -> Path:
    return tmp_path / "playbooks.yaml"


@pytest.fixture
def keychain() -> FakeKeychain:
    fake = FakeKeychain()
    fake.create(PHOTON_SERVICE, OPERATOR_NUMBER_ACCOUNT, OPERATOR_NUMBER)
    fake.create(PHOTON_SERVICE, SENDER_SIGNING_ACCOUNT, SIGNING_SECRET)
    return fake


def _project_config(tmp_path: Path) -> ProjectConfig:
    return ProjectConfig(
        linear_team="infrastructure",
        repo_path=tmp_path / "repo",
        integration_branch="main",
        github_repo="owner/pr2",
    )


def _settings(
    tmp_path: Path, *, wake_target: HermesWakeTarget | None
) -> Settings:
    hermes = (
        HermesRuntimeConfig(wake_target=wake_target)
        if wake_target is not None
        else None
    )
    return Settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={"pr2": _project_config(tmp_path)},
        policy=PolicyConfig(),
        hermes=hermes,
    )


def _settings_with_orchestrator_route(tmp_path: Path) -> Settings:
    return _settings(
        tmp_path,
        wake_target=HermesWakeTarget(
            kind="orchestrator-surface", session_name=ORCHESTRATOR_SESSION
        ),
    )


def seed_active_cell(database: Database, *, project_key: str = "pr2") -> None:
    """A single ACTIVE development cell -- the project's lead CONTEXT."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, lane_role, "
            "state, profile_alias, session_id, created_at, updated_at) "
            "VALUES ('cell-pr2', ?, 'development', 'active', 'max-a', "
            "?, '2026-09-01T00:00:00+00:00', '2026-09-01T00:00:00+00:00')",
            (project_key, CONTEXT_SESSION),
        )


def seed_active_orchestrator(
    database: Database,
    *,
    session_id: str | None = ORCHESTRATOR_SESSION,
    workspace_uuid: str = "ws-orch",
    surface_uuid: str = "surface-orch",
):
    """A single ACTIVE orchestrator cmux_surface_bindings row.

    ``bind_orchestrator`` never sets ``session_id`` itself (a bind can
    still leave it ``NULL``); this seeds the durable session identity
    directly onto the row so the production route's owner proof
    (``resolve_orchestrator_owner``) can find it, exactly the shape
    the daemon's own lifecycle would write once it carries the
    Hermes session name durably.
    """

    events = EventStore(database)
    bindings = CmuxSurfaceBindings(database=database, events=events)
    binding = bindings.bind_orchestrator(
        CmuxSurfaceRef(workspace_uuid=workspace_uuid, surface_uuid=surface_uuid)
    )
    if session_id is not None:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE cmux_surface_bindings SET session_id = ? "
                "WHERE binding_id = ?",
                (session_id, binding.binding_id),
            )
        binding = bindings.get(binding.binding_id)
    return binding


def _control_rows(database: Database) -> list:
    return database.execute(
        "SELECT * FROM control_operations WHERE kind = 'operator.instruction'"
    ).fetchall()


def _wake_rows(database: Database) -> list:
    return database.execute(
        "SELECT * FROM lead_terminal_wakes WHERE kind = 'operator_instruction'"
    ).fetchall()


def test_authorized_instruction_is_durably_received_but_not_delivered(
    database: Database, keychain: FakeKeychain, playbook_path: Path, tmp_path: Path
) -> None:
    seed_active_cell(database)
    binding = seed_active_orchestrator(database)
    dependencies = build_photon_dependencies(
        database=database,
        github_repos={"pr2": "owner/pr2"},
        playbook_path=playbook_path,
        secret_store=keychain,
        commands_enabled=True,
        settings=_settings_with_orchestrator_route(tmp_path),
    )
    transport = FakeTransport(
        [envelope(f"orchestrator pr2 {INSTRUCTION_TEXT}", message_id="msg-1")]
    )

    run_photon_gateway(dependencies, transport, telemetry_enabled=False)

    _, reply = transport.sent[0]
    assert reply.text.startswith("Received instruction")
    assert INSTRUCTION_TEXT not in reply.text
    assert f"orchestrator {ORCHESTRATOR_SESSION}" in reply.text
    assert f"gen {binding.generation}" in reply.text

    control_rows = _control_rows(database)
    assert len(control_rows) == 1
    control_row = control_rows[0]
    assert control_row["project_key"] == "pr2"
    assert control_row["cell_id"] == "cell-pr2"
    assert control_row["session_id"] == CONTEXT_SESSION

    wake_rows = _wake_rows(database)
    assert len(wake_rows) == 1
    wake_row = wake_rows[0]
    assert wake_row["cell_id"] == "cell-pr2"
    assert wake_row["session_id"] == CONTEXT_SESSION
    # The gateway itself never delivers -- delivery is the daemon's
    # LeadWakeDelivery, a wholly separate process from this gateway.
    assert wake_row["state"] == "pending"

    # The instruction text and every reply are never journaled.
    events = EventStore(database).list_after(0)
    for event in events:
        assert INSTRUCTION_TEXT not in str(event.payload)
        assert INSTRUCTION_TEXT not in str(event.event_type)


def test_redelivered_message_id_reports_already_received_with_no_second_row(
    database: Database, keychain: FakeKeychain, playbook_path: Path, tmp_path: Path
) -> None:
    seed_active_cell(database)
    seed_active_orchestrator(database)
    dependencies = build_photon_dependencies(
        database=database,
        github_repos={"pr2": "owner/pr2"},
        playbook_path=playbook_path,
        secret_store=keychain,
        commands_enabled=True,
        settings=_settings_with_orchestrator_route(tmp_path),
    )
    first_transport = FakeTransport(
        [envelope(f"orchestrator pr2 {INSTRUCTION_TEXT}", message_id="msg-1")]
    )
    run_photon_gateway(dependencies, first_transport, telemetry_enabled=False)
    assert _control_rows(database) and _wake_rows(database)

    second_transport = FakeTransport(
        [envelope(f"orchestrator pr2 {INSTRUCTION_TEXT}", message_id="msg-1")]
    )
    run_photon_gateway(dependencies, second_transport, telemetry_enabled=False)

    _, reply = second_transport.sent[0]
    assert "already received" in reply.text
    assert INSTRUCTION_TEXT not in reply.text
    assert len(_control_rows(database)) == 1
    assert len(_wake_rows(database)) == 1


def test_unauthorized_sender_is_refused_and_records_nothing(
    database: Database, keychain: FakeKeychain, playbook_path: Path, tmp_path: Path
) -> None:
    seed_active_cell(database)
    dependencies = build_photon_dependencies(
        database=database,
        github_repos={"pr2": "owner/pr2"},
        playbook_path=playbook_path,
        secret_store=keychain,
        commands_enabled=True,
        settings=_settings_with_orchestrator_route(tmp_path),
    )
    transport = FakeTransport(
        [
            envelope(
                f"orchestrator pr2 {INSTRUCTION_TEXT}",
                sender="+15550000000",
                message_id="msg-1",
            )
        ]
    )

    run_photon_gateway(dependencies, transport, telemetry_enabled=False)

    _, reply = transport.sent[0]
    assert reply.text == NOT_AUTHORIZED_REPLY
    assert _control_rows(database) == []
    assert _wake_rows(database) == []


def test_settings_without_wake_target_reply_not_configured(
    database: Database, keychain: FakeKeychain, playbook_path: Path, tmp_path: Path
) -> None:
    seed_active_cell(database)
    dependencies = build_photon_dependencies(
        database=database,
        github_repos={"pr2": "owner/pr2"},
        playbook_path=playbook_path,
        secret_store=keychain,
        commands_enabled=True,
        settings=_settings(tmp_path, wake_target=None),
    )
    transport = FakeTransport(
        [envelope(f"orchestrator pr2 {INSTRUCTION_TEXT}", message_id="msg-1")]
    )

    run_photon_gateway(dependencies, transport, telemetry_enabled=False)

    _, reply = transport.sent[0]
    assert reply.text == "Orchestrator route is not configured on this gateway."
    assert _control_rows(database) == []
    assert _wake_rows(database) == []


def test_project_without_active_cell_is_refused(
    database: Database, keychain: FakeKeychain, playbook_path: Path, tmp_path: Path
) -> None:
    # No seed_active_cell call: "pr2" has no active development cell.
    dependencies = build_photon_dependencies(
        database=database,
        github_repos={"pr2": "owner/pr2"},
        playbook_path=playbook_path,
        secret_store=keychain,
        commands_enabled=True,
        settings=_settings_with_orchestrator_route(tmp_path),
    )
    transport = FakeTransport(
        [envelope(f"orchestrator pr2 {INSTRUCTION_TEXT}", message_id="msg-1")]
    )

    run_photon_gateway(dependencies, transport, telemetry_enabled=False)

    _, reply = transport.sent[0]
    assert reply.text == (
        "Project pr2 has no active development seat; instruction refused."
    )
    assert _control_rows(database) == []
    assert _wake_rows(database) == []


# --- INFRA-250 Sol correction 34fc7619: the production Photon route must
# bind receipt to the CURRENT exact, unambiguous global Orchestrator
# owner and refuse a stale or ambiguous owner identity before persisting
# an instruction or claiming receipt. ---------------------------------


def test_stale_configured_orchestrator_session_is_refused_with_zero_rows(
    database: Database, keychain: FakeKeychain, playbook_path: Path, tmp_path: Path
) -> None:
    seed_active_cell(database)
    # The live Orchestrator's durable session identity is
    # ORCHESTRATOR_SESSION, but this gateway's own configuration still
    # names STALE_ORCHESTRATOR_SESSION -- exactly the drift the
    # correction requires refusing rather than delivering-blind.
    seed_active_orchestrator(database, session_id=ORCHESTRATOR_SESSION)
    dependencies = build_photon_dependencies(
        database=database,
        github_repos={"pr2": "owner/pr2"},
        playbook_path=playbook_path,
        secret_store=keychain,
        commands_enabled=True,
        settings=_settings(
            tmp_path,
            wake_target=HermesWakeTarget(
                kind="orchestrator-surface",
                session_name=STALE_ORCHESTRATOR_SESSION,
            ),
        ),
    )
    transport = FakeTransport(
        [envelope(f"orchestrator pr2 {INSTRUCTION_TEXT}", message_id="msg-1")]
    )

    run_photon_gateway(dependencies, transport, telemetry_enabled=False)

    _, reply = transport.sent[0]
    assert reply.text == _ORCHESTRATOR_OWNER_UNAVAILABLE_REPLY
    assert INSTRUCTION_TEXT not in reply.text
    assert _control_rows(database) == []
    assert _wake_rows(database) == []


def test_zero_active_orchestrator_owners_is_refused_with_zero_rows(
    database: Database, keychain: FakeKeychain, playbook_path: Path, tmp_path: Path
) -> None:
    seed_active_cell(database)
    # No seed_active_orchestrator call at all: the daemon has no live
    # Orchestrator workspace bound.
    dependencies = build_photon_dependencies(
        database=database,
        github_repos={"pr2": "owner/pr2"},
        playbook_path=playbook_path,
        secret_store=keychain,
        commands_enabled=True,
        settings=_settings_with_orchestrator_route(tmp_path),
    )
    transport = FakeTransport(
        [envelope(f"orchestrator pr2 {INSTRUCTION_TEXT}", message_id="msg-1")]
    )

    run_photon_gateway(dependencies, transport, telemetry_enabled=False)

    _, reply = transport.sent[0]
    assert reply.text == _ORCHESTRATOR_OWNER_UNAVAILABLE_REPLY
    assert _control_rows(database) == []
    assert _wake_rows(database) == []


def test_multiple_orchestrator_bindings_refuses_but_resolver_ignores_non_active_ones(
    database: Database, keychain: FakeKeychain, playbook_path: Path, tmp_path: Path
) -> None:
    """A retired (non-active) duplicate binding must never itself cause
    an ambiguity refusal -- only a second row that is ALSO
    ``state='active'`` would, and the schema's own partial unique index
    (``cmux_bindings_single_active_orchestrator``, migration 0025)
    already makes that state unreachable through the real bind/replace
    API. This proves the resolver reads (and succeeds against) only the
    single live active row, filtering out a stale/closed sibling
    exactly as a genuine second active owner would instead be refused.
    """

    seed_active_cell(database)
    events = EventStore(database)
    bindings = CmuxSurfaceBindings(database=database, events=events)
    first = bindings.bind_orchestrator(
        CmuxSurfaceRef(workspace_uuid="ws-orch-1", surface_uuid="surface-orch-1")
    )
    # Retires `first` to 'stale' and activates a distinct successor
    # generation/binding_id -- a durable non-active duplicate row that
    # must never itself count as a second owner.
    second = bindings.replace(
        first.binding_id,
        CmuxSurfaceRef(workspace_uuid="ws-orch-2", surface_uuid="surface-orch-2"),
        reason="rebuilt",
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE cmux_surface_bindings SET session_id = ? WHERE binding_id = ?",
            (ORCHESTRATOR_SESSION, second.binding_id),
        )
    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM cmux_surface_bindings "
            "WHERE role = 'orchestrator'"
        ).fetchone()["n"]
        == 2
    )
    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM cmux_surface_bindings "
            "WHERE role = 'orchestrator' AND state = 'active'"
        ).fetchone()["n"]
        == 1
    )

    dependencies = build_photon_dependencies(
        database=database,
        github_repos={"pr2": "owner/pr2"},
        playbook_path=playbook_path,
        secret_store=keychain,
        commands_enabled=True,
        settings=_settings_with_orchestrator_route(tmp_path),
    )
    transport = FakeTransport(
        [envelope(f"orchestrator pr2 {INSTRUCTION_TEXT}", message_id="msg-1")]
    )

    run_photon_gateway(dependencies, transport, telemetry_enabled=False)

    _, reply = transport.sent[0]
    assert reply.text.startswith("Received instruction")
    assert f"gen {second.generation}" in reply.text
    assert len(_control_rows(database)) == 1
    assert len(_wake_rows(database)) == 1


# ---------------------------------------------------------------------------
# INFRA-395 (critiques I2/I3): with ``managed: false`` the daemon has RETIRED
# the orchestrator binding, so there is no durable owner row left to prove --
# the owner is the topology's own configured unmanaged ``session``.
# ---------------------------------------------------------------------------


def _unmanaged_settings(
    tmp_path: Path, *, session: str | None, wake_session: str = ORCHESTRATOR_SESSION
) -> Settings:
    from hermes_orchestrator.role_topology import load_topology

    session_line = f"    session: {session}\n" if session is not None else ""
    path = tmp_path / "roles.unmanaged.yaml"
    path.write_text(
        "version: 2\n"
        "templates:\n"
        "  orchestrator:\n"
        "    kind: orchestrator\n"
        "    purpose: Global portfolio orchestrator\n"
        "    runtime: hermes\n"
        "    model: gpt-5.6-sol\n"
        "    visible_panel: true\n"
        "    role_package: portfolio-orchestrator-v1\n"
        "    wake_route: orchestrator-surface\n"
        "assignments:\n"
        "  - project: null\n"
        "    role: orchestrator\n"
        "    required: true\n"
        "    lane_role: orchestrator\n"
        "    managed: false\n" + session_line,
        encoding="utf-8",
    )
    topology = load_topology(
        path,
        known_projects=(),
        known_profiles=(),
        known_tiers=(),
        known_packages=None,
        known_policies=(),
    )
    settings = _settings(
        tmp_path,
        wake_target=HermesWakeTarget(
            kind="orchestrator-surface", session_name=wake_session
        ),
    )
    return settings.model_copy(update={"topology": topology})


def test_unmanaged_orchestrator_instruction_is_received_with_no_active_binding(
    database: Database, keychain: FakeKeychain, playbook_path: Path, tmp_path: Path
) -> None:
    seed_active_cell(database)
    # No orchestrator binding at all: retired by the unmanaged daemon.
    dependencies = build_photon_dependencies(
        database=database,
        github_repos={"pr2": "owner/pr2"},
        playbook_path=playbook_path,
        secret_store=keychain,
        commands_enabled=True,
        settings=_unmanaged_settings(tmp_path, session=ORCHESTRATOR_SESSION),
    )
    transport = FakeTransport(
        [envelope(f"orchestrator pr2 {INSTRUCTION_TEXT}", message_id="msg-1")]
    )

    run_photon_gateway(dependencies, transport, telemetry_enabled=False)

    _, reply = transport.sent[0]
    assert reply.text.startswith("Received instruction")
    assert f"orchestrator {ORCHESTRATOR_SESSION}" in reply.text
    [control_row] = _control_rows(database)
    assert control_row["project_key"] == "pr2"
    assert len(_wake_rows(database)) == 1


@pytest.mark.parametrize(
    ("session", "wake_session"),
    [(None, ORCHESTRATOR_SESSION), (ORCHESTRATOR_SESSION, STALE_ORCHESTRATOR_SESSION)],
    ids=["no-session-declared", "wake-target-disagrees"],
)
def test_unmanaged_orchestrator_instruction_refuses_an_unproven_identity(
    database: Database,
    keychain: FakeKeychain,
    playbook_path: Path,
    tmp_path: Path,
    session: str | None,
    wake_session: str,
) -> None:
    seed_active_cell(database)
    dependencies = build_photon_dependencies(
        database=database,
        github_repos={"pr2": "owner/pr2"},
        playbook_path=playbook_path,
        secret_store=keychain,
        commands_enabled=True,
        settings=_unmanaged_settings(
            tmp_path, session=session, wake_session=wake_session
        ),
    )
    transport = FakeTransport(
        [envelope(f"orchestrator pr2 {INSTRUCTION_TEXT}", message_id="msg-1")]
    )

    run_photon_gateway(dependencies, transport, telemetry_enabled=False)

    _, reply = transport.sent[0]
    assert reply.text == _ORCHESTRATOR_OWNER_UNAVAILABLE_REPLY
    assert _control_rows(database) == []
    assert _wake_rows(database) == []
