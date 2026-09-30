"""Codex seats slice 5: a project's lanes assigned to the codex-cli
templates validate, resolve and seat on Codex accounts."""

from __future__ import annotations

from pathlib import Path

from hermes_orchestrator.profiles import AccountRequirement
from hermes_orchestrator.role_topology import LaneAccountRequirements, to_role_bindings
from hermes_orchestrator.runtime_adapters import (
    account_provider_for_runtime,
    resolve_role,
)
from hermes_orchestrator.seat_packages import _default_prompt_file
from tests.test_role_topology import (
    EXAMPLE_PATH,
    _load,
    _minimal_valid_document,
    _write,
)

REPO = Path(__file__).resolve().parents[1]


def test_codex_cli_serves_both_seat_roles_on_codex_accounts() -> None:
    assert resolve_role("implementer", "codex-cli").account_provider == "codex"
    assert resolve_role("merger", "codex-cli").account_provider == "codex"
    # The desktop App Server merger is a different runtime, unchanged.
    assert account_provider_for_runtime("codex") == "codex"
    assert resolve_role("merger", "codex").materializable_roles == frozenset()


def test_codex_prompts_resolve_and_exist() -> None:
    assert _default_prompt_file("implementer", "codex-cli") == "codex-lead.md"
    assert _default_prompt_file("merger", "codex-cli") == "claude-merger.md"
    # The desktop merger keeps its own prompt.
    assert _default_prompt_file("merger", "codex") == "codex-merger.md"
    lead = (REPO / "prompts" / "codex-lead.md").read_text()
    assert "multi-agent" in lead
    assert "subagent_type" not in lead and "Agent tool" not in lead


def test_a_codex_topology_validates_and_routes_lanes_to_codex(tmp_path: Path) -> None:
    import yaml

    example = yaml.safe_load(EXAMPLE_PATH.read_text())
    document = _minimal_valid_document()
    for name in ("codex-implementer", "codex-merger"):
        document["templates"][name] = example["templates"][name]
    for assignment in document["assignments"]:
        if assignment.get("role") == "implementer":
            assignment["role"] = "codex-implementer"
        elif assignment.get("role") == "merger":
            assignment["role"] = "codex-merger"
    del document["templates"]["implementer"]
    del document["templates"]["merger"]
    document.pop("defaults", None)

    topology = _load(_write(tmp_path, document))

    [project] = {a.project_key for a in topology.assignments if a.project_key}
    bindings = to_role_bindings(topology).projects[project]
    assert bindings.implementer is not None
    assert bindings.implementer.runtime == "codex-cli"
    assert bindings.implementer.model == "gpt-6-astra"
    lanes = LaneAccountRequirements(topology)
    assert lanes.requirement(project, "development") == AccountRequirement("codex")
    assert lanes.requirement(project, "review") == AccountRequirement("codex")
