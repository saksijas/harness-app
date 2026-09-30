from pathlib import Path

import pytest
import yaml

from hermes_orchestrator.assignment_kinds import (
    HARNESS_VALIDATION,
    PRODUCT_IMPLEMENTATION,
)
from hermes_orchestrator.role_bindings import RoleBindingsConfig
from hermes_orchestrator.role_topology import (
    TOPOLOGY_VERSION,
    DesiredTopology,
    RoleAssignment,
    RoleTemplate,
    TopologyError,
    WorkspaceIdentity,
    load_topology,
    render_topology_yaml,
    to_role_bindings,
    topology_from_legacy_defaults,
)

EXAMPLE_PATH = (
    Path(__file__).resolve().parents[1] / "config" / "roles.topology.example.yaml"
)

# The example file assigns roles to all three live projects (INFRA-254
# production correction: harness-lab is declared explicitly, matching
# config/roles.yaml); the hand-written minimal fixture below only ever
# assigns "agent-orchestration", so its tests use MINIMAL_PROJECTS to
# avoid spurious "missing required role" diagnostics for a project the
# fixture never mentions.
KNOWN_PROJECTS = ("agent-orchestration", "pr2", "harness-lab")
MINIMAL_PROJECTS = ("agent-orchestration",)
#: INFRA-417: the projects the committed ``config/roles.yaml`` assigns.
COMMITTED_TOPOLOGY_PROJECTS = (
    "agent-orchestration",
    "harness-runtime-environments",
    "harness-delivery-migration",
    "harness-lab",
    "pr2-reboot",
)
KNOWN_PROFILES = ("max-a", "max-b", "max-c", "max-d")
#: INFRA-476: ``opus`` joins the known tiers -- the committed
#: ``config/roles.yaml`` puts every implementer template on it.
KNOWN_TIERS = ("haiku", "sonnet", "opus", "fable")
KNOWN_PACKAGES = (
    "portfolio-orchestrator-v1",
    "project-implementer-v1",
    "harness-lead-v1",
    "bounded-merger-v1",
)
KNOWN_POLICIES = ("throughput",)


def _load(path: Path, **overrides: object) -> DesiredTopology:
    kwargs: dict[str, object] = {
        "known_projects": MINIMAL_PROJECTS,
        "known_profiles": KNOWN_PROFILES,
        "known_tiers": KNOWN_TIERS,
        "known_packages": KNOWN_PACKAGES,
        "known_policies": KNOWN_POLICIES,
    }
    kwargs.update(overrides)
    return load_topology(path, **kwargs)  # type: ignore[arg-type]


def _load_example(path: Path, **overrides: object) -> DesiredTopology:
    kwargs: dict[str, object] = {"known_projects": KNOWN_PROJECTS}
    kwargs.update(overrides)
    return _load(path, **kwargs)


def _write(tmp_path: Path, document: dict, name: str = "roles.topology.yaml") -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(document, sort_keys=False))
    return path


def _document_with_harness() -> dict:
    """The minimal document plus an explicit harness-lead assignment,
    for the INFRA-270 assignment-kinds tests below."""

    document = _minimal_valid_document()
    document["templates"]["harness-lead"] = {
        "kind": "harness",
        "purpose": "Harness lead",
        "runtime": "claude-code",
        "model": "fable",
        "visible_panel": True,
        "role_package": "harness-lead-v1",
        "wake_route": "channel",
    }
    document["assignments"].append(
        {
            "project": "agent-orchestration",
            "role": "harness-lead",
            "required": False,
            "lane_role": "harness",
        }
    )
    return document


def _minimal_valid_document() -> dict:
    return {
        "version": TOPOLOGY_VERSION,
        "templates": {
            "orchestrator": {
                "kind": "orchestrator",
                "purpose": "Global portfolio orchestrator",
                "runtime": "hermes",
                "model": "gpt-5.6-sol",
                "visible_panel": True,
                "role_package": "portfolio-orchestrator-v1",
                "wake_route": "orchestrator-surface",
            },
            "implementer": {
                "kind": "implementer",
                "purpose": "Implementer",
                "runtime": "claude-code",
                "model": "fable",
                "visible_panel": True,
                "role_package": "project-implementer-v1",
                "wake_route": "channel",
            },
            "merger": {
                "kind": "merger",
                "purpose": "Merger",
                "runtime": "codex",
                "model": "gpt-5.6-sol",
                "visible_panel": True,
                "role_package": "bounded-merger-v1",
                "wake_route": "none",
            },
        },
        "assignments": [
            {
                "project": None,
                "role": "orchestrator",
                "required": True,
                "lane_role": "orchestrator",
            },
            {
                "project": "agent-orchestration",
                "role": "implementer",
                "required": True,
                "lane_role": "development",
            },
            {
                "project": "agent-orchestration",
                "role": "merger",
                "required": True,
                "lane_role": "merger",
            },
        ],
    }


# ---------------------------------------------------------------------
# Example file: loads, and round-trips through render_topology_yaml.
# ---------------------------------------------------------------------


def test_example_file_loads_successfully() -> None:
    topology = _load_example(EXAMPLE_PATH)

    assert topology.version == TOPOLOGY_VERSION
    assert set(topology.templates) == {
        "orchestrator",
        "implementer",
        "harness-lead",
        "merger",
        # Codex seats: the same three seat roles on codex-cli.
        "codex-implementer",
        "codex-harness-lead",
        "codex-merger",
    }
    assert len(topology.assignments) == 10
    assert topology.for_project("agent-orchestration")
    assert topology.for_project("harness-lab")
    assert topology.global_roles()[0].kind == "orchestrator"
    # Every assignment in the example file is declared explicitly --
    # `defaults:` exists there for the next unlisted project, not as a
    # substitute for these three already-known ones.
    assert not any(a.derived for a in topology.assignments)


def test_example_file_round_trips_through_render(tmp_path: Path) -> None:
    topology = _load_example(EXAMPLE_PATH)

    rendered = render_topology_yaml(topology)
    reloaded_path = tmp_path / "reloaded.yaml"
    reloaded_path.write_text(rendered)
    reloaded = _load_example(reloaded_path)

    assert reloaded == topology
    # Deterministic: rendering twice produces byte-identical output.
    assert render_topology_yaml(topology) == rendered


# ---------------------------------------------------------------------
# Fail-closed validation: each diagnostic category.
# ---------------------------------------------------------------------


def test_unknown_kind_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["orchestrator"]["kind"] = "wizard"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any("templates.orchestrator.kind" in d for d in excinfo.value.diagnostics)
    assert any("unknown kind" in d for d in excinfo.value.diagnostics)


def test_kind_lane_role_mismatch_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["assignments"][1]["lane_role"] = "harness"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "assignments[1].lane_role" in d and "does not match" in d
        for d in excinfo.value.diagnostics
    )


def test_unknown_template_reference_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["assignments"][1]["role"] = "ghost-role"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "assignments[1].role" in d and "unknown template reference" in d
        for d in excinfo.value.diagnostics
    )


def test_duplicate_ownership_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["assignments"].append(
        {
            "project": "agent-orchestration",
            "role": "implementer",
            "required": True,
            "lane_role": "development",
        }
    )

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any("duplicate ownership" in d for d in excinfo.value.diagnostics)


def test_unknown_project_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["assignments"][1]["project"] = "not-a-real-project"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "assignments[1].project" in d and "unknown project" in d
        for d in excinfo.value.diagnostics
    )


def test_null_project_on_non_orchestrator_kind_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["assignments"][1]["project"] = None

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "assignments[1].project" in d and "required for kind" in d
        for d in excinfo.value.diagnostics
    )


def test_missing_role_package_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    del document["templates"]["merger"]["role_package"]

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.merger.role_package" in d and "required" in d
        for d in excinfo.value.diagnostics
    )


def test_unknown_role_package_is_rejected_when_known_packages_given(
    tmp_path: Path,
) -> None:
    document = _minimal_valid_document()
    document["templates"]["merger"]["role_package"] = "totally-unknown-package"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.merger.role_package" in d and "unknown role package" in d
        for d in excinfo.value.diagnostics
    )


def test_unknown_role_package_is_ignored_when_known_packages_is_none(
    tmp_path: Path,
) -> None:
    document = _minimal_valid_document()
    document["templates"]["merger"]["role_package"] = "totally-unknown-package"

    topology = _load(_write(tmp_path, document), known_packages=None)

    assert topology.templates["merger"].role_package == "totally-unknown-package"


def test_missing_policy_ref_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["implementer"]["policy_ref"] = "no-such-policy"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.implementer.policy_ref" in d and "unknown policy" in d
        for d in excinfo.value.diagnostics
    )


def test_provider_only_valid_for_hermes_runtime(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["implementer"]["provider"] = "copilot"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.implementer.provider" in d and "only valid for runtime" in d
        for d in excinfo.value.diagnostics
    )


def test_unknown_runtime_adapter_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["merger"]["runtime"] = "carrier-pigeon"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.merger.runtime" in d and "unknown runtime adapter" in d
        for d in excinfo.value.diagnostics
    )


def test_runtime_missing_required_kind_capability_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["merger"]["runtime"] = "hermes"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.merger.runtime" in d and "does not provide capability" in d
        for d in excinfo.value.diagnostics
    )


def test_invalid_profile_constraint_pattern_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["implementer"]["profile_constraint"] = "MAX-A"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.implementer.profile_constraint" in d and "invalid profile" in d
        for d in excinfo.value.diagnostics
    )


def test_unknown_exact_profile_constraint_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["implementer"]["profile_constraint"] = "max-z"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.implementer.profile_constraint" in d and "unknown profile" in d
        for d in excinfo.value.diagnostics
    )


def test_glob_profile_constraint_is_accepted_without_known_profiles_membership(
    tmp_path: Path,
) -> None:
    document = _minimal_valid_document()
    document["templates"]["implementer"]["profile_constraint"] = "max-*"

    topology = _load(_write(tmp_path, document))

    assert topology.templates["implementer"].profile_constraint == "max-*"


def test_unsupported_wake_route_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["merger"]["wake_route"] = "carrier-pigeon"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.merger.wake_route" in d and "unsupported wake route" in d
        for d in excinfo.value.diagnostics
    )


def test_orchestrator_surface_wake_route_on_non_orchestrator_kind_is_rejected(
    tmp_path: Path,
) -> None:
    document = _minimal_valid_document()
    document["templates"]["merger"]["wake_route"] = "orchestrator-surface"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.merger.wake_route" in d and "only valid for kind" in d
        for d in excinfo.value.diagnostics
    )


def test_dependency_cycle_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["implementer"]["depends_on"] = ["merger"]
    document["templates"]["merger"]["depends_on"] = ["implementer"]

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any("dependency cycle" in d for d in excinfo.value.diagnostics)


def test_unknown_depends_on_reference_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["implementer"]["depends_on"] = ["ghost-template"]

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.implementer.depends_on" in d and "unknown template" in d
        for d in excinfo.value.diagnostics
    )


def test_incompatible_exclusive_claims_are_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["implementer"]["claims"] = ["exclusive:merge-queue"]
    document["templates"]["merger"]["claims"] = ["exclusive:merge-queue"]

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "claims" in d and "exclusive:merge-queue" in d and "conflicts with" in d
        for d in excinfo.value.diagnostics
    )


def test_secret_like_key_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["merger"]["api_key"] = "whatever"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.merger.api_key" in d and "secret-like key" in d
        for d in excinfo.value.diagnostics
    )


def test_secret_shaped_value_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["merger"]["goal"] = "abcdef0123456789abcdef0123456789"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.merger.goal" in d and "secret or session id" in d
        for d in excinfo.value.diagnostics
    )


def test_uuid_shaped_value_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["merger"]["goal"] = "5b1b2c3d-4e5f-6789-abcd-ef0123456789"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.merger.goal" in d and "secret or session id" in d
        for d in excinfo.value.diagnostics
    )


def test_project_missing_required_merger_kind_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["assignments"] = [
        a for a in document["assignments"] if a.get("lane_role") != "merger"
    ]

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "agent-orchestration" in d and "merger" in d and "missing required" in d
        for d in excinfo.value.diagnostics
    )


def test_project_omitting_optional_harness_role_is_fine(tmp_path: Path) -> None:
    # The minimal document never declares a harness-lead assignment at
    # all; it must still load cleanly.
    document = _minimal_valid_document()

    topology = _load(_write(tmp_path, document))

    assert not any(a.kind == "harness" for a in topology.assignments)


def test_all_diagnostics_are_reported_together(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["orchestrator"]["kind"] = "wizard"
    document["templates"]["merger"]["runtime"] = "carrier-pigeon"
    document["assignments"][1]["project"] = "not-a-real-project"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    diagnostics = excinfo.value.diagnostics
    assert len(diagnostics) >= 3
    assert any("templates.orchestrator.kind" in d for d in diagnostics)
    assert any("templates.merger.runtime" in d for d in diagnostics)
    assert any("assignments[1].project" in d for d in diagnostics)


# ---------------------------------------------------------------------
# INFRA-254 production correction: completeness by derivation via a
# top-level `defaults:` mapping.
# ---------------------------------------------------------------------


def test_defaults_derive_complete_assignments_for_a_project_with_none(
    tmp_path: Path,
) -> None:
    document = _minimal_valid_document()
    document["defaults"] = {"implementer": "implementer", "merger": "merger"}

    topology = _load(
        _write(tmp_path, document),
        known_projects=("agent-orchestration", "pr2"),
    )

    pr2_assignments = {a.kind: a for a in topology.for_project("pr2")}
    assert set(pr2_assignments) == {"implementer", "merger"}
    assert pr2_assignments["implementer"].role == "implementer"
    assert pr2_assignments["implementer"].lane_role == "development"
    assert pr2_assignments["implementer"].required is True
    assert pr2_assignments["merger"].role == "merger"
    assert pr2_assignments["merger"].lane_role == "merger"
    assert pr2_assignments["merger"].required is True


def test_derived_assignments_have_the_derived_flag_set(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["defaults"] = {"implementer": "implementer", "merger": "merger"}

    topology = _load(
        _write(tmp_path, document),
        known_projects=("agent-orchestration", "pr2"),
    )

    explicit = topology.for_project("agent-orchestration")
    derived = topology.for_project("pr2")
    assert explicit and all(a.derived is False for a in explicit)
    assert derived and all(a.derived is True for a in derived)


def test_explicit_assignment_wins_over_a_default(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["merger-b"] = dict(document["templates"]["merger"])
    document["templates"]["merger-b"]["purpose"] = "Alternate merger"
    document["defaults"] = {"merger": "merger-b"}

    topology = _load(_write(tmp_path, document))

    ao_assignments = topology.for_project("agent-orchestration")
    merger_assignments = [a for a in ao_assignments if a.kind == "merger"]
    assert len(merger_assignments) == 1
    assert merger_assignments[0].role == "merger"
    assert merger_assignments[0].derived is False


def test_missing_default_and_missing_explicit_still_diagnoses(
    tmp_path: Path,
) -> None:
    document = _minimal_valid_document()
    document["defaults"] = {"implementer": "implementer"}
    document["assignments"] = [
        a for a in document["assignments"] if a.get("lane_role") != "merger"
    ]

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "agent-orchestration" in d and "merger" in d and "missing required" in d
        for d in excinfo.value.diagnostics
    )
    assert not any(
        "implementer" in d and "missing required" in d
        for d in excinfo.value.diagnostics
    )


def test_unknown_default_kind_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["defaults"] = {"orchestrator": "orchestrator"}

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "defaults.orchestrator" in d and "unknown default kind" in d
        for d in excinfo.value.diagnostics
    )


def test_unknown_default_template_reference_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["defaults"] = {"merger": "ghost-template"}

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "defaults.merger" in d and "unknown template reference" in d
        for d in excinfo.value.diagnostics
    )


def test_default_kind_mismatch_is_rejected(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["defaults"] = {"merger": "implementer"}

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "defaults.merger" in d and "has kind 'implementer'" in d
        for d in excinfo.value.diagnostics
    )


def test_derived_assignments_round_trip_through_render(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["defaults"] = {"implementer": "implementer", "merger": "merger"}

    topology = _load(
        _write(tmp_path, document),
        known_projects=("agent-orchestration", "pr2"),
    )
    assert any(a.derived for a in topology.assignments)

    rendered = render_topology_yaml(topology)
    # The derived pr2 assignments are not written out explicitly -- only
    # `defaults:` plus the explicit agent-orchestration assignments are.
    rendered_document = yaml.safe_load(rendered)
    assert "defaults" in rendered_document
    assert all(a["project"] != "pr2" for a in rendered_document["assignments"])

    reloaded_path = tmp_path / "reloaded.yaml"
    reloaded_path.write_text(rendered)
    reloaded = _load(
        reloaded_path, known_projects=("agent-orchestration", "pr2")
    )

    assert reloaded == topology
    assert render_topology_yaml(topology) == rendered


# ---------------------------------------------------------------------
# Migration parity: legacy defaults expressed as a topology resolve
# identically to today's untouched RoleBindingsConfig.
# ---------------------------------------------------------------------


def test_legacy_defaults_topology_matches_untouched_role_bindings_config() -> None:
    topology = topology_from_legacy_defaults(["agent-orchestration", "pr2"])
    bindings = to_role_bindings(topology)
    legacy = RoleBindingsConfig()

    for project in ("agent-orchestration", "pr2"):
        for role in ("implementer", "merger"):
            assert bindings.resolve(project, role) == legacy.resolve(project, role)

    assert bindings.resolve(None, "orchestrator") == legacy.resolve(
        None, "orchestrator"
    )


def test_legacy_topology_still_declares_the_optional_harness_lane() -> None:
    topology = topology_from_legacy_defaults(["agent-orchestration"])

    harness_assignments = [
        a
        for a in topology.for_project("agent-orchestration")
        if a.kind == "harness"
    ]
    assert len(harness_assignments) == 1
    assert harness_assignments[0].required is False
    assert harness_assignments[0].lane_role == "harness"


# ---------------------------------------------------------------------
# Visible panel requirement: every required role holder has a
# user-visible panel (INFRA-254 operator requirement).
# ---------------------------------------------------------------------


def test_every_required_assignment_resolves_to_visible_panel() -> None:
    """Every role template for a required kind (implementer, merger) or
    structural kinds (orchestrator, harness) must declare visible_panel: true.
    Load config/roles.yaml and assert that every assignment resolves to a
    visible panel, specifically including the merger every project is
    assigned.

    INFRA-417: the committed file mirrors the daemon config root -- its
    own project registry, and every merger on the ``claude-merger``
    (claude-code) template, whose user-visible panel is its review seat."""

    roles_yaml_path = Path(__file__).resolve().parents[1] / "config" / "roles.yaml"
    topology = _load_example(
        roles_yaml_path, known_projects=COMMITTED_TOPOLOGY_PROJECTS
    )

    # Every assignment (explicit and derived) must resolve to a template
    # with visible_panel: true.
    for assignment in topology.assignments:
        template = topology.templates[assignment.role]
        assert template.visible_panel, (
            f"Assignment {assignment.role} (kind={assignment.kind}) "
            f"must have visible_panel: true"
        )

    # Every project's merger is the claude-code template, never Codex.
    mergers = [a for a in topology.assignments if a.kind == "merger"]
    assert {a.project_key for a in mergers} == set(COMMITTED_TOPOLOGY_PROJECTS)
    assert {a.role for a in mergers} == {"claude-merger"}
    assert topology.templates["claude-merger"].runtime == "claude-code"
    assert topology.templates["claude-merger"].visible_panel


def test_committed_topology_puts_every_implementer_template_on_opus() -> None:
    """INFRA-476 (operator policy, 2026-09-22): "Fable should only be
    used for implementation plans. Opus and below should be used for
    implementation". Every template that lands implementation -- the
    Builder lead (``implementer``), the PR2 lead
    (``pr2-reboot-implementer``) and the harness lead (``harness-lead``)
    -- declares both the launch ``model`` and the ``model_tier`` as
    ``opus``, so a rotation or relaunch puts the seat back on Opus
    instead of undoing an operator's in-pane ``/model`` switch.

    The merger/reviewer templates are asserted UNCHANGED in the same
    test: Fable is still what reviews and merges."""

    roles_yaml_path = Path(__file__).resolve().parents[1] / "config" / "roles.yaml"
    topology = _load_example(
        roles_yaml_path, known_projects=COMMITTED_TOPOLOGY_PROJECTS
    )

    implementer_templates = (
        "implementer",
        "pr2-reboot-implementer",
        "harness-lead",
    )
    for name in implementer_templates:
        template = topology.templates[name]
        assert template.runtime == "claude-code", name
        assert template.model == "opus", name
        assert template.model_tier == "opus", name

    # Every template of an implementing kind is covered above: nothing
    # that lands code is left behind on Fable.
    assert {
        name
        for name, template in topology.templates.items()
        if template.kind in {"implementer", "harness"}
    } == set(implementer_templates)

    # Merger/reviewer: unchanged, still Fable (and the surviving Codex
    # template still Sol).
    assert topology.templates["claude-merger"].model == "claude-fable-5-1"
    assert topology.templates["claude-merger"].model_tier is None
    assert topology.templates["merger"].model == "gpt-5.6-sol"
    assert topology.templates["merger"].model_tier is None


def test_a_template_on_a_tier_the_config_does_not_define_is_diagnosed(
    tmp_path: Path,
) -> None:
    """INFRA-476: the exact failure this issue started from -- a template
    naming a tier the config root's ``model-tiers.yaml`` does not define
    is diagnosed BY NAME, naming the template and the tier, rather than
    passing or failing silently."""

    document = _minimal_valid_document()
    document["templates"]["implementer"]["model_tier"] = "opus"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document), known_tiers=("haiku", "sonnet", "fable"))

    assert any(
        "templates.implementer.model_tier" in diagnostic
        and "unknown model tier 'opus'" in diagnostic
        for diagnostic in excinfo.value.diagnostics
    ), excinfo.value.diagnostics


def test_a_required_kind_template_without_a_visible_panel_is_diagnosed(
    tmp_path: Path,
) -> None:
    """Templates for required kinds (implementer, merger) and structural
    kinds (orchestrator, harness) without visible_panel: true get diagnosed."""

    document = _minimal_valid_document()
    # Mark the merger template (a required kind) as not visible.
    document["templates"]["merger"]["visible_panel"] = False

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.merger" in d and "visible_panel: true" in d
        for d in excinfo.value.diagnostics
    )


# ---------------------------------------------------------------------
# Alternate-provider orchestrator template: data-only, no runtime branch.
# ---------------------------------------------------------------------


def test_alternate_provider_orchestrator_maps_via_data_only(
    configured_repo: tuple[Path, Path],
) -> None:
    """INFRA-254 acceptance (Sol correction e15b10eb): an alternate
    provider is configured purely as topology data, resolves to a
    RoleBinding carrying ``provider="copilot"``, freezes into a
    provider-DISTINCT immutable seat-package hash, and reaches the existing
    Hermes launch path as ``--provider copilot`` -- with no
    provider-specific runtime branching anywhere on that path."""

    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.db import Database
    from hermes_orchestrator.launch_packages import LaunchPackageMaterializer
    from hermes_orchestrator.orchestrator_workspace import hermes_pane_command
    from hermes_orchestrator.role_packages import RolePackageStore
    from hermes_orchestrator.seat_packages import SeatPackageBinder

    def _topology(provider: str | None) -> DesiredTopology:
        template = RoleTemplate(
            name="orchestrator-copilot",
            kind="orchestrator",
            purpose="Global portfolio orchestrator (Copilot-backed canary)",
            runtime="hermes",
            model="gpt-5.6-sol",
            role_package="portfolio-orchestrator-v1",
            provider=provider,
            prompt_file="hermes-orchestrator-canary.md",
            visible_panel=True,
            wake_route="orchestrator-surface",
        )
        assignment = RoleAssignment(
            project_key=None,
            role="orchestrator-copilot",
            kind="orchestrator",
            required=True,
            lane_role="orchestrator",
        )
        return DesiredTopology(
            version=TOPOLOGY_VERSION,
            templates={"orchestrator-copilot": template},
            assignments=(assignment,),
        )

    copilot = to_role_bindings(_topology("copilot")).resolve(None, "orchestrator")
    plain = to_role_bindings(_topology(None)).resolve(None, "orchestrator")
    assert copilot.provider == "copilot"
    assert plain.provider is None
    assert copilot.model_copy(update={"provider": None}) == plain

    # Frozen identity: the same template with and without the provider
    # binds to two different immutable package hashes.
    repo_root, state_dir = configured_repo
    (repo_root / "prompts").mkdir(exist_ok=True)
    (repo_root / "prompts" / "hermes-orchestrator-canary.md").write_text(
        "canary\n", encoding="utf-8"
    )
    settings = load_settings(repo_root, state_dir)
    database = Database.open(state_dir / "state.db")
    try:
        store = RolePackageStore(database)

        def _resolver(name: str, *, repo_root: Path, state_dir: Path) -> Path:
            return repo_root / "prompts" / name

        hashes = {}
        for label, provider in (("plain", None), ("copilot", "copilot")):
            bound_settings = settings.model_copy(
                update={"roles": to_role_bindings(_topology(provider))}
            )
            binding = SeatPackageBinder(
                store, settings=bound_settings, prompt_resolver=_resolver
            ).bind_seat(f"orch-{label}", 1, "", "orchestrator")
            assert binding is not None
            hashes[label] = binding.content_hash
        assert hashes["plain"] != hashes["copilot"]

        # Launch consumption: the materialized package carries the provider
        # and the existing pane command emits it, unchanged code path.
        package = LaunchPackageMaterializer(
            store, root=state_dir / "packages"
        ).for_seat("orch-copilot", 1)
        assert package is not None and package.provider == "copilot"
        command = hermes_pane_command("hermes-canary", package=package)
        assert "--provider copilot" in command
        plain_package = LaunchPackageMaterializer(
            store, root=state_dir / "packages"
        ).for_seat("orch-plain", 1)
        assert plain_package is not None and plain_package.provider is None
        plain_command = hermes_pane_command("hermes-canary", package=plain_package)
        assert "--provider" not in plain_command
    finally:
        database.close()


# ---------------------------------------------------------------------
# INFRA-270: per-template assignment kinds, and the authorization
# lookup ``target_harness_followup`` gates on.
# ---------------------------------------------------------------------


def test_assignment_kinds_parses_explicit_list(tmp_path: Path) -> None:
    document = _document_with_harness()
    document["templates"]["harness-lead"]["assignment_kinds"] = ["harness_validation"]

    topology = _load(_write(tmp_path, document))

    assert topology.templates["harness-lead"].assignment_kinds == (
        HARNESS_VALIDATION,
    )


def test_assignment_kinds_default_by_template_kind(tmp_path: Path) -> None:
    """No explicit ``assignment_kinds:`` -- defaulted purely from
    ``kind``: implementer -> product_implementation, harness ->
    harness_validation, every other kind -> nothing."""

    document = _document_with_harness()

    topology = _load(_write(tmp_path, document))

    assert topology.templates["implementer"].assignment_kinds == (
        PRODUCT_IMPLEMENTATION,
    )
    assert topology.templates["harness-lead"].assignment_kinds == (
        HARNESS_VALIDATION,
    )
    assert topology.templates["orchestrator"].assignment_kinds == ()
    assert topology.templates["merger"].assignment_kinds == ()


def test_assignment_kinds_unknown_entry_is_diagnosed(tmp_path: Path) -> None:
    document = _document_with_harness()
    document["templates"]["harness-lead"]["assignment_kinds"] = ["bogus_kind"]

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.harness-lead.assignment_kinds" in d
        and "unknown assignment kind" in d
        for d in excinfo.value.diagnostics
    )


def test_assignment_kinds_non_list_is_diagnosed(tmp_path: Path) -> None:
    document = _document_with_harness()
    document["templates"]["harness-lead"]["assignment_kinds"] = "harness_validation"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.harness-lead.assignment_kinds" in d and "must be a list" in d
        for d in excinfo.value.diagnostics
    )


def test_authorized_assignment_kinds_for_project_with_harness_assignment(
    tmp_path: Path,
) -> None:
    document = _document_with_harness()

    topology = _load(_write(tmp_path, document))

    assert topology.authorized_assignment_kinds(
        "agent-orchestration", "harness"
    ) == (HARNESS_VALIDATION,)
    assert (
        topology.role_package_for_lane("agent-orchestration", "harness")
        == "harness-lead-v1"
    )
    assert topology.authorized_assignment_kinds(
        "agent-orchestration", "development"
    ) == (PRODUCT_IMPLEMENTATION,)


def test_authorized_assignment_kinds_for_project_without_harness_assignment(
    tmp_path: Path,
) -> None:
    """A project with no harness assignment at all: the lookup never
    raises, and returns an empty tuple/``None`` rather than guessing."""

    document = _minimal_valid_document()

    topology = _load(_write(tmp_path, document))

    assert topology.authorized_assignment_kinds("agent-orchestration", "harness") == ()
    assert topology.role_package_for_lane("agent-orchestration", "harness") is None


# ---------------------------------------------------------------------
# INFRA-287: Coordinator workspace identity (``templates.<name>.workspace``)
# ---------------------------------------------------------------------


def _workspace_block() -> dict:
    return {
        "name": "harness-architecture-coordinator",
        "session_name": "harness-architecture-coordinator",
        "title": "Harness Architecture Coordinator",
    }


def test_workspace_block_parses_on_orchestrator_template(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["orchestrator"]["workspace"] = _workspace_block()

    topology = _load(_write(tmp_path, document))

    assert topology.templates["orchestrator"].workspace == WorkspaceIdentity(
        name="harness-architecture-coordinator",
        session_name="harness-architecture-coordinator",
        title="Harness Architecture Coordinator",
    )
    # Every other template is unaffected.
    assert topology.templates["implementer"].workspace is None
    assert topology.templates["merger"].workspace is None


def test_workspace_block_missing_key_is_diagnosed(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    block = _workspace_block()
    del block["title"]
    document["templates"]["orchestrator"]["workspace"] = block

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.orchestrator.workspace.title" in d and "required" in d
        for d in excinfo.value.diagnostics
    )


def test_workspace_block_unknown_key_is_diagnosed(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    block = _workspace_block()
    block["extra_field"] = "surprise"
    document["templates"]["orchestrator"]["workspace"] = block

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.orchestrator.workspace.extra_field" in d and "unknown" in d
        for d in excinfo.value.diagnostics
    )


@pytest.mark.parametrize("bad_value", ["", "has spaces", "-leading-dash", "a" * 65])
def test_workspace_block_bad_name_grammar_is_diagnosed(
    tmp_path: Path, bad_value: str
) -> None:
    document = _minimal_valid_document()
    block = _workspace_block()
    block["name"] = bad_value
    document["templates"]["orchestrator"]["workspace"] = block

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.orchestrator.workspace.name" in d and "bounded token" in d
        for d in excinfo.value.diagnostics
    )


def test_workspace_block_bad_session_name_grammar_is_diagnosed(
    tmp_path: Path,
) -> None:
    document = _minimal_valid_document()
    block = _workspace_block()
    block["session_name"] = "has spaces"
    document["templates"]["orchestrator"]["workspace"] = block

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.orchestrator.workspace.session_name" in d
        and "bounded token" in d
        for d in excinfo.value.diagnostics
    )


@pytest.mark.parametrize(
    "bad_title",
    ["", "a" * 81, "  leading space", "trailing space  ", "line\nbreak"],
)
def test_workspace_block_bad_title_is_diagnosed(
    tmp_path: Path, bad_title: str
) -> None:
    document = _minimal_valid_document()
    block = _workspace_block()
    block["title"] = bad_title
    document["templates"]["orchestrator"]["workspace"] = block

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.orchestrator.workspace.title" in d
        for d in excinfo.value.diagnostics
    )


def test_workspace_block_explicit_null_is_diagnosed_on_orchestrator(
    tmp_path: Path,
) -> None:
    """An explicit ``workspace: null`` must fail closed, not silently
    fall back to ``workspace=None`` the way genuine key omission does
    (Reviewer correction 2dc3c5a3, packet 2)."""

    document = _minimal_valid_document()
    document["templates"]["orchestrator"]["workspace"] = None

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.orchestrator.workspace" in d
        and "must be a mapping with name, session_name and title" in d
        for d in excinfo.value.diagnostics
    )


def test_workspace_block_empty_mapping_is_diagnosed_on_orchestrator(
    tmp_path: Path,
) -> None:
    """An explicit ``workspace: {}`` block must also fail closed."""

    document = _minimal_valid_document()
    document["templates"]["orchestrator"]["workspace"] = {}

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.orchestrator.workspace" in d
        and "must be a mapping with name, session_name and title" in d
        for d in excinfo.value.diagnostics
    )


@pytest.mark.parametrize("bad_value", [["a", "list"], "a bare string"])
def test_workspace_block_wrong_type_is_diagnosed_on_orchestrator(
    tmp_path: Path, bad_value: object
) -> None:
    """A list or a bare string in place of the mapping must also fail
    closed with the same diagnostic as null/empty."""

    document = _minimal_valid_document()
    document["templates"]["orchestrator"]["workspace"] = bad_value

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.orchestrator.workspace" in d
        and "must be a mapping with name, session_name and title" in d
        for d in excinfo.value.diagnostics
    )


def test_workspace_block_explicit_null_is_diagnosed_on_non_orchestrator(
    tmp_path: Path,
) -> None:
    """A present ``workspace`` key -- even an explicit ``null`` -- on a
    non-orchestrator template must still yield the "only valid on kind
    orchestrator" diagnostic, not be silently treated as absent."""

    document = _minimal_valid_document()
    document["templates"]["implementer"]["workspace"] = None

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.implementer.workspace" in d and "only valid for kind" in d
        for d in excinfo.value.diagnostics
    )


def test_workspace_block_empty_mapping_is_diagnosed_on_non_orchestrator(
    tmp_path: Path,
) -> None:
    """A present but empty ``workspace: {}`` block on a non-orchestrator
    template is likewise rejected as "only valid on kind orchestrator",
    not the mapping-shape diagnostic -- the kind check runs first."""

    document = _minimal_valid_document()
    document["templates"]["implementer"]["workspace"] = {}

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.implementer.workspace" in d and "only valid for kind" in d
        for d in excinfo.value.diagnostics
    )


def test_workspace_block_genuine_omission_keeps_default(tmp_path: Path) -> None:
    """A template with no ``workspace`` key at all (the common case)
    keeps ``workspace=None`` -- only an explicitly present key is
    validated at all."""

    document = _minimal_valid_document()
    assert "workspace" not in document["templates"]["orchestrator"]

    topology = _load(_write(tmp_path, document))

    assert topology.templates["orchestrator"].workspace is None


def test_workspace_block_only_valid_on_orchestrator_kind(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["implementer"]["workspace"] = _workspace_block()

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.implementer.workspace" in d and "only valid for kind" in d
        for d in excinfo.value.diagnostics
    )


def test_workspace_block_round_trips_through_render(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["orchestrator"]["workspace"] = _workspace_block()

    topology = _load(_write(tmp_path, document))
    rendered_path = _write(
        tmp_path,
        yaml.safe_load(render_topology_yaml(topology)),
        name="roles.topology.rendered.yaml",
    )
    reloaded = _load(rendered_path)

    assert reloaded.templates["orchestrator"].workspace == WorkspaceIdentity(
        name="harness-architecture-coordinator",
        session_name="harness-architecture-coordinator",
        title="Harness Architecture Coordinator",
    )


# --- INFRA-393 "Coordinator on the claude-code runtime": unattended, ------
# --- profile, and managed -------------------------------------------------


def _claude_orchestrator_document() -> dict:
    document = _minimal_valid_document()
    document["templates"]["orchestrator"]["runtime"] = "claude-code"
    document["templates"]["orchestrator"]["model"] = "fable"
    document["templates"]["orchestrator"]["profile"] = "max-a"
    return document


def test_orchestrator_runtime_claude_code_accepted(tmp_path: Path) -> None:
    document = _claude_orchestrator_document()

    topology = _load(_write(tmp_path, document))

    assert topology.templates["orchestrator"].runtime == "claude-code"
    assert topology.templates["orchestrator"].profile == "max-a"
    assert topology.templates["orchestrator"].unattended is False


def test_unattended_true_parses_on_orchestrator_template(tmp_path: Path) -> None:
    document = _claude_orchestrator_document()
    document["templates"]["orchestrator"]["unattended"] = True

    topology = _load(_write(tmp_path, document))

    assert topology.templates["orchestrator"].unattended is True
    assert topology.templates["implementer"].unattended is False


def test_unattended_only_valid_on_orchestrator_kind(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["implementer"]["unattended"] = True

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.implementer.unattended" in d and "only valid for kind" in d
        for d in excinfo.value.diagnostics
    )


def test_unattended_wrong_type_is_diagnosed(tmp_path: Path) -> None:
    document = _claude_orchestrator_document()
    document["templates"]["orchestrator"]["unattended"] = "yes"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.orchestrator.unattended" in d and "boolean" in d
        for d in excinfo.value.diagnostics
    )


def test_profile_only_valid_on_orchestrator_kind(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["implementer"]["profile"] = "max-a"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.implementer.profile" in d and "only valid for kind" in d
        for d in excinfo.value.diagnostics
    )


def test_profile_unknown_alias_is_diagnosed(tmp_path: Path) -> None:
    document = _claude_orchestrator_document()
    document["templates"]["orchestrator"]["profile"] = "max-z"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.orchestrator.profile" in d and "unknown profile" in d
        for d in excinfo.value.diagnostics
    )


def test_profile_rejects_glob_style_constraint(tmp_path: Path) -> None:
    document = _claude_orchestrator_document()
    document["templates"]["orchestrator"]["profile"] = "max-*"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.orchestrator.profile" in d and "exact profile alias" in d
        for d in excinfo.value.diagnostics
    )


def test_claude_code_orchestrator_requires_profile(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["templates"]["orchestrator"]["runtime"] = "claude-code"
    document["templates"]["orchestrator"]["model"] = "fable"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "templates.orchestrator.profile" in d and "must declare" in d
        for d in excinfo.value.diagnostics
    )


def test_hermes_orchestrator_never_requires_profile(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    assert "profile" not in document["templates"]["orchestrator"]

    topology = _load(_write(tmp_path, document))

    assert topology.templates["orchestrator"].profile is None


def test_unattended_and_profile_round_trip_through_render(tmp_path: Path) -> None:
    document = _claude_orchestrator_document()
    document["templates"]["orchestrator"]["unattended"] = True

    topology = _load(_write(tmp_path, document))
    rendered_path = _write(
        tmp_path,
        yaml.safe_load(render_topology_yaml(topology)),
        name="roles.topology.rendered.yaml",
    )
    reloaded = _load(rendered_path)

    assert reloaded.templates["orchestrator"].unattended is True
    assert reloaded.templates["orchestrator"].profile == "max-a"


def test_managed_false_parses_on_orchestrator_assignment(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["assignments"][0]["managed"] = False

    topology = _load(_write(tmp_path, document))

    orchestrator_assignment = next(
        a for a in topology.assignments if a.kind == "orchestrator"
    )
    assert orchestrator_assignment.managed is False


def test_managed_defaults_true(tmp_path: Path) -> None:
    document = _minimal_valid_document()

    topology = _load(_write(tmp_path, document))

    orchestrator_assignment = next(
        a for a in topology.assignments if a.kind == "orchestrator"
    )
    assert orchestrator_assignment.managed is True


def test_managed_only_valid_on_orchestrator_assignment(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["assignments"][1]["managed"] = False
    assert document["assignments"][1]["role"] == "implementer"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "assignments[1].managed" in d and "only valid" in d
        for d in excinfo.value.diagnostics
    )


def test_managed_wrong_type_is_diagnosed(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["assignments"][0]["managed"] = "false"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "assignments[0].managed" in d and "boolean" in d
        for d in excinfo.value.diagnostics
    )


def test_managed_false_round_trips_through_render(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["assignments"][0]["managed"] = False

    topology = _load(_write(tmp_path, document))
    rendered_path = _write(
        tmp_path,
        yaml.safe_load(render_topology_yaml(topology)),
        name="roles.topology.rendered.yaml",
    )
    reloaded = _load(rendered_path)

    orchestrator_assignment = next(
        a for a in reloaded.assignments if a.kind == "orchestrator"
    )
    assert orchestrator_assignment.managed is False


# --- INFRA-395 (critique I2): the unmanaged role's ``session`` ---------------


def test_unmanaged_session_parses_and_round_trips(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["assignments"][0]["managed"] = False
    document["assignments"][0]["session"] = "harness-coordinator"

    topology = _load(_write(tmp_path, document))

    assignment = topology.orchestrator_assignment()
    assert assignment is not None
    assert (assignment.managed, assignment.session) == (
        False,
        "harness-coordinator",
    )
    reloaded = _load(
        _write(
            tmp_path,
            yaml.safe_load(render_topology_yaml(topology)),
            name="roles.topology.rendered.yaml",
        )
    )
    assert reloaded.orchestrator_assignment() == assignment


def test_unmanaged_session_defaults_to_none(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["assignments"][0]["managed"] = False

    assignment = _load(_write(tmp_path, document)).orchestrator_assignment()

    assert assignment is not None and assignment.session is None


def test_session_requires_managed_false(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["assignments"][0]["session"] = "harness-coordinator"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "assignments[0].session" in d and "managed: false" in d
        for d in excinfo.value.diagnostics
    )


def test_session_only_valid_on_orchestrator_assignment(tmp_path: Path) -> None:
    document = _minimal_valid_document()
    document["assignments"][1]["session"] = "harness-coordinator"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "assignments[1].session" in d and "only valid" in d
        for d in excinfo.value.diagnostics
    )


@pytest.mark.parametrize(
    "bad_session",
    ["", "two words", "-leading", "semi;colon", 7, "x" * 65],
)
def test_session_must_be_one_bounded_token(
    tmp_path: Path, bad_session: object
) -> None:
    document = _minimal_valid_document()
    document["assignments"][0]["managed"] = False
    document["assignments"][0]["session"] = bad_session

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any(
        "assignments[0].session" in d and "bounded token" in d
        for d in excinfo.value.diagnostics
    )


def test_session_refuses_a_raw_session_id(tmp_path: Path) -> None:
    """A provider session UUID is never configuration."""

    document = _minimal_valid_document()
    document["assignments"][0]["managed"] = False
    document["assignments"][0]["session"] = "11111111-1111-4111-8111-111111111111"

    with pytest.raises(TopologyError) as excinfo:
        _load(_write(tmp_path, document))

    assert any("looks like a secret" in d for d in excinfo.value.diagnostics)
