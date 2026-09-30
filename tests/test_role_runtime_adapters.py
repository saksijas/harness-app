"""INFRA-393 Slice 2: the one role-runtime adapter registry.

Proves three things: (1) the registry resolves today's exactly-three
registered pairs and raises a typed, actionable refusal for anything
else; (2) ``codex_desktop_ipc.OwnerTurnStarter`` structurally satisfies
the new :class:`ReviewerSeatPort`; (3) the "config flip" story at the
validation layer -- registering a brand-new fake runtime for the
``merger`` role kind makes topology validation, launch-package support,
and duo-check identity all accept it, while an unregistered runtime
fails all three consistently.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator import duo_check
from hermes_orchestrator.codex_desktop_ipc import OwnerTurnStarter
from hermes_orchestrator.db import Database
from hermes_orchestrator.launch_packages import _materializable_adapter
from hermes_orchestrator.reviewer_seat_port import ReviewerSeatPort
from hermes_orchestrator.role_bindings import RoleBinding
from hermes_orchestrator.role_runtime_adapters import (
    IdentityPolicy,
    LaunchPolicy,
    RoleRuntimeAdapter,
    RoleRuntimeUnsupported,
    capabilities_for_runtime,
    known_runtimes,
    registered,
    resolve,
)
from tests.test_role_topology import (
    KNOWN_PACKAGES,
    KNOWN_POLICIES,
    KNOWN_PROFILES,
    KNOWN_TIERS,
    MINIMAL_PROJECTS,
    TopologyError,
    _minimal_valid_document,
    _write,
    load_topology,
)

STAMP = datetime(2026, 9, 20, tzinfo=UTC).isoformat()
PROJECT = "demo"

FAKE_MERGER_ADAPTER = RoleRuntimeAdapter(
    role_kind="merger",
    runtime="fake",
    capabilities=("structured-control", "git-write", "merge"),
    identity_policy=IdentityPolicy(),
    launch=LaunchPolicy(
        materializable=True, prompt_delivery_mode="appended_system_prompt"
    ),
    factory_hook="build_fake_merger_stack",
)


# -- Registry resolution ------------------------------------------------


def test_resolve_returns_the_three_registered_pairs() -> None:
    orchestrator = resolve("orchestrator", "hermes")
    implementer = resolve("implementer", "claude-code")
    merger = resolve("merger", "codex")

    assert orchestrator.capabilities == ("structured-control", "background-turns")
    assert implementer.capabilities == (
        "structured-control",
        "subagents",
        "interactive-visibility",
        "git-write",
        # INFRA-393 Slice 3: claude-code's own adapter capabilities now
        # also declare "merge" (the Claude merger role is rolled out on
        # this runtime too) -- capabilities are a per-RUNTIME fact, so
        # the implementer view of the same adapter carries it as well.
        "merge",
    )
    assert merger.capabilities == (
        "structured-control",
        "git-write",
        "merge",
        "interactive-visibility",
    )
    assert merger.identity_policy == IdentityPolicy(
        required_provider="openai", required_model="gpt-5.6-sol"
    )
    assert merger.launch == LaunchPolicy(
        materializable=False, prompt_delivery_mode=None
    )
    assert merger.factory_hook == "build_codex_merger_stack"
    assert orchestrator.launch.materializable
    assert orchestrator.launch.prompt_delivery_mode == "agents_md"
    assert implementer.launch.prompt_delivery_mode == "appended_system_prompt"


def test_resolve_raises_typed_refusal_listing_registered_runtimes() -> None:
    with pytest.raises(RoleRuntimeUnsupported) as excinfo:
        resolve("merger", "carrier-pigeon")

    error = excinfo.value
    assert error.role_kind == "merger"
    assert error.runtime == "carrier-pigeon"
    # INFRA-393 Slice 3: the merger role is now also enabled on
    # claude-code, so both it and codex are named in the refusal.
    assert error.registered == ("claude-code", "codex", "codex-cli")
    assert "carrier-pigeon" in str(error)
    assert "codex" in str(error)


def test_resolve_refusal_lists_only_the_named_kinds_runtimes() -> None:
    # ``hermes`` IS registered, just not for ``implementer`` -- the
    # refusal's ``registered`` list is scoped to the kind asked about.
    with pytest.raises(RoleRuntimeUnsupported) as excinfo:
        resolve("implementer", "hermes")

    assert excinfo.value.registered == ("claude-code", "codex-cli")


def test_known_runtimes_and_capabilities_for_runtime() -> None:
    assert known_runtimes() == {"hermes", "claude-code", "codex", "codex-cli"}
    assert (
        capabilities_for_runtime("codex") == resolve("merger", "codex").capabilities
    )
    assert capabilities_for_runtime("nonexistent") is None


# -- ReviewerSeatPort structural conformance -----------------------------


def test_owner_turn_starter_satisfies_reviewer_seat_port() -> None:
    starter = OwnerTurnStarter(Path("/tmp/does-not-matter.sock"))
    assert isinstance(starter, ReviewerSeatPort)


# -- The "config flip" proof at the validation layer ----------------------


@pytest.fixture
def fake_merger_registered() -> Iterator[RoleRuntimeAdapter]:
    with registered(FAKE_MERGER_ADAPTER) as adapter:
        yield adapter


def test_role_binding_accepts_registered_fake_merger_runtime(
    fake_merger_registered: RoleRuntimeAdapter,
) -> None:
    binding = RoleBinding(
        role="merger",
        runtime="fake",
        model="fake-model",
        role_package="bounded-merger-v1",
    )
    assert binding.capabilities == FAKE_MERGER_ADAPTER.capabilities


def test_role_binding_rejects_unregistered_fake_merger_runtime() -> None:
    with pytest.raises(ValueError, match="unknown runtime adapter"):
        RoleBinding(
            role="merger",
            runtime="fake",
            model="fake-model",
            role_package="bounded-merger-v1",
        )


def _topology_kwargs() -> dict[str, object]:
    return {
        "known_projects": MINIMAL_PROJECTS,
        "known_profiles": KNOWN_PROFILES,
        "known_tiers": KNOWN_TIERS,
        "known_packages": KNOWN_PACKAGES,
        "known_policies": KNOWN_POLICIES,
    }


def test_topology_validation_accepts_registered_fake_merger_runtime(
    tmp_path: Path, fake_merger_registered: RoleRuntimeAdapter
) -> None:
    document = _minimal_valid_document()
    document["templates"]["merger"]["runtime"] = "fake"

    # Does not raise: an adapter is registered for ("merger", "fake")
    # and it declares every capability the merger kind requires.
    load_topology(_write(tmp_path, document), **_topology_kwargs())  # type: ignore[arg-type]


def test_topology_validation_rejects_unregistered_fake_merger_runtime(
    tmp_path: Path,
) -> None:
    document = _minimal_valid_document()
    document["templates"]["merger"]["runtime"] = "fake"

    with pytest.raises(TopologyError) as excinfo:
        load_topology(_write(tmp_path, document), **_topology_kwargs())  # type: ignore[arg-type]

    assert any(
        "templates.merger.runtime" in d and "unknown runtime adapter" in d
        for d in excinfo.value.diagnostics
    )


def test_launch_package_support_accepts_registered_fake_merger_runtime(
    fake_merger_registered: RoleRuntimeAdapter,
) -> None:
    adapter = _materializable_adapter("merger", "fake")
    assert adapter is not None
    assert adapter.launch.materializable


def test_launch_package_support_rejects_unregistered_fake_merger_runtime() -> None:
    assert _materializable_adapter("merger", "fake") is None


def _seed_merger_channel(database: Database, *, runtime: str) -> None:
    package = json.dumps(
        {
            "binding": {
                "runtime": runtime,
                "model": "fake-model",
                "provider": "irrelevant",
            }
        }
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO role_package_snapshots(content_hash, package_id, role, "
            "canonical_json, created_at) VALUES ('fake-hash', 'fake-package', "
            "'merger', ?, ?)",
            (package, STAMP),
        )
        connection.execute(
            "INSERT INTO reviewer_channels(project_key, thread_id, generation, "
            "state, integration_branch, created_at, updated_at, model, provider, "
            "model_verified_at, contract_version) VALUES "
            "(?, 'thread-fake', 1, 'ready', 'main', ?, ?, 'fake-model', "
            "'irrelevant', ?, 'fif-1')",
            (PROJECT, STAMP, STAMP, STAMP),
        )
        connection.execute(
            "INSERT INTO seat_package_bindings(seat_id, generation, content_hash, "
            "bound_at) VALUES ('thread-fake', 1, 'fake-hash', ?)",
            (STAMP,),
        )


def test_duo_check_merger_identity_accepts_registered_fake_merger_runtime(
    tmp_path: Path, fake_merger_registered: RoleRuntimeAdapter
) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        _seed_merger_channel(database, runtime="fake")
        check, evidence = duo_check._merger_identity(database, PROJECT)
    finally:
        database.close()

    assert check.status == "PASS"
    assert evidence is not None


def test_duo_check_merger_identity_rejects_unregistered_fake_merger_runtime(
    tmp_path: Path,
) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        _seed_merger_channel(database, runtime="fake")
        check, _evidence = duo_check._merger_identity(database, PROJECT)
    finally:
        database.close()

    assert check.status == "FAIL"
