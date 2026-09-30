"""INFRA-287: ``coordinator_identity.resolve_coordinator_identity`` is the
ONE place either launch boundary (the daemon's ``runtime.open_runtime``,
and the manual ``orchestrator-workspace ensure|smoke`` CLI command)
derives the Coordinator workspace identity. These tests exercise the
resolver directly, independent of either boundary's own composition."""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_orchestrator.config import PolicyConfig, Settings
from hermes_orchestrator.coordinator_identity import (
    LEGACY_WORKSPACE_NAME,
    LEGACY_WORKSPACE_TITLE,
    CoordinatorIdentityConflict,
    ResolvedCoordinatorIdentity,
    resolve_coordinator_identity,
)
from hermes_orchestrator.role_topology import WorkspaceIdentity


def _settings(*, coordinator_workspace: WorkspaceIdentity | None = None) -> Settings:
    return Settings(
        repo_root=Path("/tmp/repo"),
        state_dir=Path("/tmp/repo/state"),
        projects={},
        policy=PolicyConfig(),
        coordinator_workspace=coordinator_workspace,
    )


_CONFIGURED = WorkspaceIdentity(
    name="harness-architecture-coordinator",
    session_name="harness-architecture-coordinator",
    title="Harness Architecture Coordinator",
)


def test_legacy_defaults_are_byte_identical_to_todays_hard_coded_defaults() -> None:
    """The exact strings ``OrchestratorWorkspaceLifecycle.__init__`` and
    the pre-INFRA-287 CLI argparse defaults hard-coded."""

    assert LEGACY_WORKSPACE_NAME == "orchestrator"
    assert LEGACY_WORKSPACE_TITLE == "Orchestrator"


def test_unconfigured_with_no_overrides_resolves_to_legacy_defaults() -> None:
    settings = _settings()

    identity = resolve_coordinator_identity(settings)

    assert identity == ResolvedCoordinatorIdentity(
        name="orchestrator",
        session_name="orchestrator",
        title="Orchestrator",
        configured=False,
    )


def test_unconfigured_session_name_defaults_to_the_resolved_name() -> None:
    settings = _settings()

    identity = resolve_coordinator_identity(settings, name="custom-name")

    assert identity.name == "custom-name"
    assert identity.session_name == "custom-name"
    assert identity.title == "Orchestrator"
    assert identity.configured is False


def test_unconfigured_honors_every_explicit_override() -> None:
    settings = _settings()

    identity = resolve_coordinator_identity(
        settings,
        name="custom-name",
        title="Custom Title",
        session_name="custom-session",
    )

    assert identity == ResolvedCoordinatorIdentity(
        name="custom-name",
        session_name="custom-session",
        title="Custom Title",
        configured=False,
    )


@pytest.mark.parametrize("bad_name", ["has spaces", "-leading-dash"])
def test_unconfigured_bad_name_grammar_raises(bad_name: str) -> None:
    # An empty string is falsy -- ``name or LEGACY_WORKSPACE_NAME`` treats
    # it exactly like ``None`` (not requested), so it falls back to the
    # legacy default rather than failing the grammar check.
    settings = _settings()

    with pytest.raises(CoordinatorIdentityConflict):
        resolve_coordinator_identity(settings, name=bad_name)


def test_unconfigured_bad_session_name_grammar_raises() -> None:
    settings = _settings()

    with pytest.raises(CoordinatorIdentityConflict):
        resolve_coordinator_identity(settings, session_name="has spaces")


def test_configured_with_no_overrides_resolves_to_the_configured_identity() -> None:
    settings = _settings(coordinator_workspace=_CONFIGURED)

    identity = resolve_coordinator_identity(settings)

    assert identity == ResolvedCoordinatorIdentity(
        name="harness-architecture-coordinator",
        session_name="harness-architecture-coordinator",
        title="Harness Architecture Coordinator",
        configured=True,
    )


def test_configured_with_matching_overrides_resolves_cleanly() -> None:
    settings = _settings(coordinator_workspace=_CONFIGURED)

    identity = resolve_coordinator_identity(
        settings,
        name="harness-architecture-coordinator",
        title="Harness Architecture Coordinator",
        session_name="harness-architecture-coordinator",
    )

    assert identity.configured is True
    assert identity.name == "harness-architecture-coordinator"


def test_configured_with_a_differing_name_override_raises_naming_the_field() -> None:
    settings = _settings(coordinator_workspace=_CONFIGURED)

    with pytest.raises(CoordinatorIdentityConflict) as excinfo:
        resolve_coordinator_identity(settings, name="something-else")

    message = str(excinfo.value)
    assert "name" in message
    assert "harness-architecture-coordinator" in message
    assert "something-else" in message


def test_configured_with_a_differing_title_override_raises_naming_the_field() -> None:
    settings = _settings(coordinator_workspace=_CONFIGURED)

    with pytest.raises(CoordinatorIdentityConflict) as excinfo:
        resolve_coordinator_identity(settings, title="Something Else")

    message = str(excinfo.value)
    assert "title" in message
    assert "Harness Architecture Coordinator" in message
    assert "Something Else" in message


def test_configured_with_a_differing_session_name_override_raises_naming_field() -> (
    None
):
    settings = _settings(coordinator_workspace=_CONFIGURED)

    with pytest.raises(CoordinatorIdentityConflict) as excinfo:
        resolve_coordinator_identity(settings, session_name="something-else")

    message = str(excinfo.value)
    assert "session_name" in message
    assert "harness-architecture-coordinator" in message
    assert "something-else" in message


def test_configured_with_every_field_differing_names_every_field() -> None:
    settings = _settings(coordinator_workspace=_CONFIGURED)

    with pytest.raises(CoordinatorIdentityConflict) as excinfo:
        resolve_coordinator_identity(
            settings,
            name="other-name",
            title="Other Title",
            session_name="other-session",
        )

    message = str(excinfo.value)
    assert "name" in message
    assert "title" in message
    assert "session_name" in message


def test_resolved_identity_as_dict() -> None:
    identity = ResolvedCoordinatorIdentity(
        name="orchestrator",
        session_name="orchestrator",
        title="Orchestrator",
        configured=False,
    )

    assert identity.as_dict() == {
        "name": "orchestrator",
        "session_name": "orchestrator",
        "title": "Orchestrator",
        "configured": False,
    }
