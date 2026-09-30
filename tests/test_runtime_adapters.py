"""INFRA-393 Slice 3, S1 ("registry and port"): the runtime-keyed
adapter registry (``runtime_adapters.py``) and the
``role_runtime_adapters.py`` façade rebuilt over it.

Proves, per the operator's September 20 correction ("an adapter for
each model/harness regardless of the role that agent is occupying"):

1. The façade's answer for every (role, runtime) pair, over the three
   roles ``role_runtime_adapters.resolve`` has ever been called with,
   is byte-identical to the pre-change (Slice 2) registry's answer --
   success with the same capabilities/identity policy/factory hook/
   launch policy, or the same typed refusal.
2. The new, runtime-keyed ``resolve_role``'s typed refusal lists
   exactly the runtimes enabled for the asked role.
3. ``role_bindings.ROLE_REQUIRED_CAPABILITIES`` and
   ``role_topology.KIND_REQUIRED_CAPABILITIES``, now derived aliases of
   ``runtime_adapters.ROLE_REQUIREMENTS``, equal the exact literal
   tables they replaced.
4. One adapter, registered for two different roles at once, satisfies
   ``RoleBinding``, topology validation, launch-package support, and
   duo-check for BOTH roles -- "one adapter per runtime, any role" at
   the validation layer.
5. Enabling a role on a runtime that lacks the capability it requires
   still refuses.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator import (
    duo_check,
    role_bindings,
    role_runtime_adapters,
    role_topology,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.launch_packages import _materializable_adapter
from hermes_orchestrator.role_bindings import RoleBinding
from hermes_orchestrator.runtime_adapters import (
    ROLE_REQUIREMENTS,
    RoleRuntimeUnsupported,
    RuntimeAdapter,
    adapter_for,
    capabilities_for_runtime,
    known_runtimes,
    registered,
    resolve_role,
)
from tests.test_role_topology import (
    KNOWN_PACKAGES,
    KNOWN_POLICIES,
    KNOWN_PROFILES,
    KNOWN_TIERS,
    MINIMAL_PROJECTS,
    _minimal_valid_document,
    _write,
    load_topology,
)

STAMP = datetime(2026, 9, 20, tzinfo=UTC).isoformat()
PROJECT = "demo"

# The (role, runtime) pairs role_runtime_adapters.resolve actually
# supports -- pinned so a regression in the registry data is caught
# even if the façade's resolve() logic is otherwise correct.
#
# INFRA-393 Slice 3: ``("merger", "claude-code")`` joins this set here
# -- the Claude merger is now rolled out on claude-code (design section
# (a) item 1) -- while the original three (role, runtime) pairs this
# set named before that change stay registered exactly as they were.
#
# INFRA-393 "Coordinator on the claude-code runtime": ``("orchestrator",
# "claude-code")`` joins this set too -- the operator's September 20
# correction ("the coordinator runs as a Claude Code session outside
# the hermes runtime... Supported form: the orchestrator role on the
# claude-code runtime adapter") is exactly this enablement. ``hermes``
# stays registered for ``orchestrator`` unchanged (byte-identical
# hermes behavior is required by this same slice).
_PRE_CHANGE_REGISTERED = {
    ("orchestrator", "hermes"),
    ("orchestrator", "claude-code"),
    ("implementer", "claude-code"),
    ("merger", "codex"),
    ("merger", "claude-code"),
    # Codex seats: the managed Codex CLI pane serves both seat roles.
    ("implementer", "codex-cli"),
    ("merger", "codex-cli"),
}

_ROLES = ("orchestrator", "implementer", "merger")
_RUNTIMES = ("hermes", "claude-code", "codex", "codex-cli")


# -- Runtime-level facts, unchanged -------------------------------------


def test_known_runtimes_unchanged() -> None:
    assert known_runtimes() == {"hermes", "claude-code", "codex", "codex-cli"}


def test_adapter_for_unknown_runtime_is_none() -> None:
    assert adapter_for("nonexistent") is None
    assert capabilities_for_runtime("nonexistent") is None


# -- Façade equivalence for every (role, runtime) pair -------------------


@pytest.mark.parametrize("runtime", _RUNTIMES)
@pytest.mark.parametrize("role", _ROLES)
def test_facade_matches_pre_change_registry_for_every_pair(
    role: str, runtime: str
) -> None:
    if (role, runtime) not in _PRE_CHANGE_REGISTERED:
        with pytest.raises(RoleRuntimeUnsupported) as excinfo:
            role_runtime_adapters.resolve(role, runtime)
        assert excinfo.value.role_kind == role
        assert excinfo.value.runtime == runtime
        expected_registered = tuple(
            sorted(rt for (rk, rt) in _PRE_CHANGE_REGISTERED if rk == role)
        )
        assert excinfo.value.registered == expected_registered
        return

    adapter = role_runtime_adapters.resolve(role, runtime)
    assert adapter.role_kind == role
    assert adapter.runtime == runtime
    assert adapter.capabilities == capabilities_for_runtime(runtime)

    if (role, runtime) == ("orchestrator", "hermes"):
        assert adapter.capabilities == ("structured-control", "background-turns")
        assert adapter.identity_policy == role_runtime_adapters.IdentityPolicy()
        assert adapter.launch == role_runtime_adapters.LaunchPolicy(
            materializable=True, prompt_delivery_mode="agents_md"
        )
        assert adapter.factory_hook is None
    elif (role, runtime) == ("implementer", "claude-code"):
        assert adapter.capabilities == (
            "structured-control",
            "subagents",
            "interactive-visibility",
            "git-write",
            "merge",
        )
        assert adapter.identity_policy == role_runtime_adapters.IdentityPolicy()
        assert adapter.launch == role_runtime_adapters.LaunchPolicy(
            materializable=True, prompt_delivery_mode="appended_system_prompt"
        )
        assert adapter.factory_hook is None
    elif (role, runtime) == ("merger", "claude-code"):
        # INFRA-393 Slice 3 enabled it as an interim UNMANAGED seat;
        # INFRA-495 makes it materializable: the managed review lane
        # launches the Reviewer from its materialized merger package
        # through the same appended-system-prompt delivery as an
        # implementer. Still no model pin.
        assert adapter.capabilities == (
            "structured-control",
            "subagents",
            "interactive-visibility",
            "git-write",
            "merge",
        )
        assert adapter.identity_policy == role_runtime_adapters.IdentityPolicy()
        assert adapter.launch == role_runtime_adapters.LaunchPolicy(
            materializable=True, prompt_delivery_mode="appended_system_prompt"
        )
        assert adapter.factory_hook == "build_claude_merger_stack"
    elif (role, runtime) == ("orchestrator", "claude-code"):
        # INFRA-393 "Coordinator on the claude-code runtime": enabled
        # AND materializable through launch_packages.py (the pane
        # command this slice adds drives it through the same managed
        # OrchestratorWorkspaceLifecycle the hermes coordinator uses),
        # no model pin, prompt delivered as an appended system prompt
        # (never AGENTS.md auto-injection -- that mechanism is
        # hermes-only). No new capability: ROLE_REQUIREMENTS names only
        # ``structured-control``, already declared by claude-code.
        assert adapter.capabilities == (
            "structured-control",
            "subagents",
            "interactive-visibility",
            "git-write",
            "merge",
        )
        assert adapter.identity_policy == role_runtime_adapters.IdentityPolicy()
        assert adapter.launch == role_runtime_adapters.LaunchPolicy(
            materializable=True, prompt_delivery_mode="appended_system_prompt"
        )
        assert adapter.factory_hook is None
    elif runtime == "codex-cli":
        # Codex seats: a managed Codex CLI pane on a ``provider: codex``
        # account, serving both seat roles; the Reviewer uses the
        # runtime-neutral seat-based merger stack.
        assert adapter.capabilities == (
            "structured-control",
            "subagents",
            "interactive-visibility",
            "git-write",
            "merge",
        )
        assert adapter.identity_policy == role_runtime_adapters.IdentityPolicy()
        assert adapter.launch == role_runtime_adapters.LaunchPolicy(
            materializable=True, prompt_delivery_mode="appended_system_prompt"
        )
        assert adapter.factory_hook == (
            "build_claude_merger_stack" if role == "merger" else None
        )
    else:
        assert (role, runtime) == ("merger", "codex")
        assert adapter.capabilities == (
            "structured-control",
            "git-write",
            "merge",
            "interactive-visibility",
        )
        assert adapter.identity_policy == role_runtime_adapters.IdentityPolicy(
            required_provider="openai", required_model="gpt-5.6-sol"
        )
        assert adapter.launch == role_runtime_adapters.LaunchPolicy(
            materializable=False, prompt_delivery_mode=None
        )
        assert adapter.factory_hook == "build_codex_merger_stack"


# -- The new runtime-keyed resolve_role's typed refusal -------------------


def test_resolve_role_raises_typed_refusal_listing_enabled_runtimes() -> None:
    with pytest.raises(RoleRuntimeUnsupported) as excinfo:
        resolve_role("merger", "carrier-pigeon")

    error = excinfo.value
    assert error.role_kind == "merger"
    assert error.runtime == "carrier-pigeon"
    assert error.registered == ("claude-code", "codex", "codex-cli")
    assert "carrier-pigeon" in str(error)
    assert "codex" in str(error)


def test_resolve_role_refusal_scoped_to_the_named_role() -> None:
    with pytest.raises(RoleRuntimeUnsupported) as excinfo:
        resolve_role("implementer", "hermes")

    assert excinfo.value.registered == ("claude-code", "codex-cli")


def test_resolve_role_succeeds_for_the_three_registered_roles() -> None:
    assert resolve_role("orchestrator", "hermes").runtime == "hermes"
    assert resolve_role("implementer", "claude-code").runtime == "claude-code"
    assert resolve_role("merger", "codex").runtime == "codex"


# -- Derived aliases pin the exact pre-change literal tables --------------


def test_role_bindings_derived_alias_matches_old_literal_table() -> None:
    assert role_bindings.ROLE_REQUIRED_CAPABILITIES == {
        "orchestrator": ("structured-control",),
        "implementer": ("structured-control", "subagents"),
        "merger": ("structured-control", "git-write", "merge"),
    }


def test_role_topology_derived_alias_matches_old_literal_table() -> None:
    assert role_topology.KIND_REQUIRED_CAPABILITIES == {
        "orchestrator": ("structured-control",),
        "implementer": ("structured-control", "subagents"),
        "harness": ("structured-control", "subagents"),
        "merger": ("structured-control", "git-write", "merge"),
    }


def test_role_requirements_is_the_single_source_for_both_derived_tables() -> None:
    assert set(ROLE_REQUIREMENTS) == {
        "orchestrator",
        "implementer",
        "harness",
        "merger",
    }
    for role, requirement in ROLE_REQUIREMENTS.items():
        assert (
            requirement.required_capabilities
            == role_topology.KIND_REQUIRED_CAPABILITIES[role]
        )
    for role in ("orchestrator", "implementer", "merger"):
        assert (
            ROLE_REQUIREMENTS[role].required_capabilities
            == role_bindings.ROLE_REQUIRED_CAPABILITIES[role]
        )


# -- "One adapter per runtime, any role" at the validation layer ----------

FAKE_MULTI_ROLE_ADAPTER = RuntimeAdapter(
    runtime="fake-multi",
    capabilities=("structured-control", "git-write", "merge", "background-turns"),
    provider=None,
    prompt_delivery_mode="appended_system_prompt",
    model_pins={},
    roles_enabled=frozenset({"merger", "orchestrator"}),
    role_factories={"merger": "build_fake_merger_stack"},
    materializable_roles=frozenset({"merger", "orchestrator"}),
)


@pytest.fixture
def fake_multi_role_registered() -> Iterator[RuntimeAdapter]:
    with registered(FAKE_MULTI_ROLE_ADAPTER) as adapter:
        yield adapter


def _topology_kwargs() -> dict[str, object]:
    return {
        "known_projects": MINIMAL_PROJECTS,
        "known_profiles": KNOWN_PROFILES,
        "known_tiers": KNOWN_TIERS,
        "known_packages": KNOWN_PACKAGES,
        "known_policies": KNOWN_POLICIES,
    }


def test_one_adapter_serves_role_binding_for_merger(
    fake_multi_role_registered: RuntimeAdapter,
) -> None:
    binding = RoleBinding(
        role="merger",
        runtime="fake-multi",
        model="fake-model",
        role_package="bounded-merger-v1",
    )
    assert binding.capabilities == FAKE_MULTI_ROLE_ADAPTER.capabilities


def test_one_adapter_serves_role_binding_for_orchestrator(
    fake_multi_role_registered: RuntimeAdapter,
) -> None:
    binding = RoleBinding(
        role="orchestrator",
        runtime="fake-multi",
        model="fake-model",
        role_package="portfolio-orchestrator-v1",
    )
    assert binding.capabilities == FAKE_MULTI_ROLE_ADAPTER.capabilities


def test_one_adapter_serves_topology_validation_for_merger_kind(
    tmp_path: Path, fake_multi_role_registered: RuntimeAdapter
) -> None:
    document = _minimal_valid_document()
    document["templates"]["merger"]["runtime"] = "fake-multi"

    load_topology(_write(tmp_path, document), **_topology_kwargs())  # type: ignore[arg-type]


def test_one_adapter_serves_topology_validation_for_orchestrator_kind(
    tmp_path: Path, fake_multi_role_registered: RuntimeAdapter
) -> None:
    document = _minimal_valid_document()
    document["templates"]["orchestrator"]["runtime"] = "fake-multi"

    load_topology(_write(tmp_path, document), **_topology_kwargs())  # type: ignore[arg-type]


def test_one_adapter_serves_launch_package_support_for_both_roles(
    fake_multi_role_registered: RuntimeAdapter,
) -> None:
    merger_adapter = _materializable_adapter("merger", "fake-multi")
    orchestrator_adapter = _materializable_adapter("orchestrator", "fake-multi")

    assert merger_adapter is not None
    assert merger_adapter.launch.materializable
    assert orchestrator_adapter is not None
    assert orchestrator_adapter.launch.materializable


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
            "canonical_json, created_at) VALUES ('fake-multi-hash', "
            "'fake-multi-package', 'merger', ?, ?)",
            (package, STAMP),
        )
        connection.execute(
            "INSERT INTO reviewer_channels(project_key, thread_id, generation, "
            "state, integration_branch, created_at, updated_at, model, provider, "
            "model_verified_at, contract_version) VALUES "
            "(?, 'thread-fake-multi', 1, 'ready', 'main', ?, ?, 'fake-model', "
            "'irrelevant', ?, 'fif-1')",
            (PROJECT, STAMP, STAMP, STAMP),
        )
        connection.execute(
            "INSERT INTO seat_package_bindings(seat_id, generation, content_hash, "
            "bound_at) VALUES ('thread-fake-multi', 1, 'fake-multi-hash', ?)",
            (STAMP,),
        )


def test_one_adapter_serves_duo_check_merger_identity(
    tmp_path: Path, fake_multi_role_registered: RuntimeAdapter
) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        _seed_merger_channel(database, runtime="fake-multi")
        check, evidence = duo_check._merger_identity(database, PROJECT)
    finally:
        database.close()

    assert check.status == "PASS"
    assert evidence is not None


# -- Enabling a role without the required capability still refuses --------

FAKE_UNDERCAPABLE_MERGER_ADAPTER = RuntimeAdapter(
    runtime="fake-undercapable",
    # Missing "merge" -- the merger role's third required capability.
    capabilities=("structured-control", "git-write"),
    provider=None,
    prompt_delivery_mode=None,
    model_pins={},
    roles_enabled=frozenset({"merger"}),
    role_factories={},
    materializable_roles=frozenset(),
)


def test_enabling_a_role_without_required_capability_still_refuses() -> None:
    with registered(FAKE_UNDERCAPABLE_MERGER_ADAPTER):
        # capabilities_for_runtime resolves fine -- the runtime IS
        # registered -- but resolve_role refuses because the enabled
        # role's required capabilities are not a subset of what this
        # runtime declares.
        assert capabilities_for_runtime("fake-undercapable") == (
            "structured-control",
            "git-write",
        )

        with pytest.raises(RoleRuntimeUnsupported) as excinfo:
            resolve_role("merger", "fake-undercapable")
        # The refusal's suggestion list is scoped to "enabled for this
        # role" (roles_enabled membership), not "enabled AND itself
        # capable" -- fake-undercapable is listed even though it is the
        # very runtime that just failed the capability check, alongside
        # claude-code and codex, which do satisfy it.
        assert excinfo.value.registered == (
            "claude-code",
            "codex",
            "codex-cli",
            "fake-undercapable",
        )

        with pytest.raises(RoleRuntimeUnsupported):
            role_runtime_adapters.resolve("merger", "fake-undercapable")

        # RoleBinding's own (independent) capability gate also refuses
        # for the same reason -- the runtime is known, but the role's
        # required capability is not declared.
        with pytest.raises(ValueError, match="requires capability 'merge'"):
            RoleBinding(
                role="merger",
                runtime="fake-undercapable",
                model="fake-model",
                role_package="bounded-merger-v1",
            )
