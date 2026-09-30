"""INFRA-579 slice S9: ``roles validate`` reports each merger runtime's
declared parity features against the full known set
(``role_runtime_adapters.KNOWN_MERGER_FEATURES``), as a warning -- never
a failure, and never touching ``role_topology`` itself.
"""

from __future__ import annotations

import json
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path

from hermes_orchestrator.cli import main
from hermes_orchestrator.role_runtime_adapters import (
    KNOWN_MERGER_FEATURES,
    IdentityPolicy,
    LaunchPolicy,
    RoleRuntimeAdapter,
    registered,
)


@dataclass(frozen=True)
class _Result:
    exit_code: int
    stdout: str
    stderr: str


def _invoke(arguments: list[str]) -> _Result:
    stdout = StringIO()
    stderr = StringIO()
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = main(arguments)
    except SystemExit as error:
        exit_code = int(error.code)
    return _Result(exit_code, stdout.getvalue(), stderr.getvalue())


def _write_projects_file(path: Path, tmp_path: Path, *aliases: str) -> Path:
    lines = ["projects:\n"]
    for alias in aliases:
        lines.append(
            f"  {alias}:\n"
            "    linear_team: ENG\n"
            f"    repo_path: {tmp_path}\n"
            "    integration_branch: main\n"
            f"    github_repo: owner/{alias}\n"
        )
    path.write_text("".join(lines), encoding="utf-8")
    return path


#: A schema-shaped version-2 topology naming BOTH real merger runtimes:
#: ``codex`` (the codex review path, ``MergerSession``/``merge_flow.py``)
#: and ``claude-code`` (``SeatReviewDriver``). Two projects, one merger
#: assignment each, so both runtimes' templates are actually declared and
#: resolved -- not merely present but unused.
_TWO_RUNTIME_TOPOLOGY = """\
version: 2

templates:
  orchestrator:
    kind: orchestrator
    purpose: Global portfolio orchestrator
    runtime: hermes
    model: gpt-5.6-sol
    visible_panel: true
    role_package: portfolio-orchestrator-v1
    wake_route: orchestrator-surface

  implementer:
    kind: implementer
    purpose: Implementer
    runtime: claude-code
    model: fable
    visible_panel: true
    role_package: project-implementer-v1
    wake_route: channel

  codex-merger:
    kind: merger
    purpose: Bounded merger/reviewer on codex
    runtime: codex
    model: gpt-5.6-sol
    visible_panel: true
    role_package: bounded-merger-v1
    wake_route: none

  claude-merger:
    kind: merger
    purpose: Bounded merger/reviewer on Claude Code
    runtime: claude-code
    model: claude-fable-5-1
    visible_panel: true
    role_package: bounded-merger-v1
    wake_route: none

assignments:
  - project: null
    role: orchestrator
    required: true
    lane_role: orchestrator

  - project: demo-one
    role: implementer
    required: true
    lane_role: development
  - project: demo-one
    role: codex-merger
    required: true
    lane_role: merger

  - project: demo-two
    role: implementer
    required: true
    lane_role: development
  - project: demo-two
    role: claude-merger
    required: true
    lane_role: merger
"""


def test_validate_reports_missing_merger_features_per_runtime(
    tmp_path: Path, configured_repo: tuple[Path, Path]
) -> None:
    """Neither real merger runtime declares ``premerge_ci_gate`` on this
    branch (INFRA-579 slice S9 finding), so ``roles validate`` warns
    about both, by name, on stderr -- while still exiting 0 and leaving
    the JSON ``valid``/``diagnostics`` shape exactly as before, just with
    a new ``feature_gaps`` key."""

    repo_root, state_dir = configured_repo
    roles_file = tmp_path / "roles.yaml"
    roles_file.write_text(_TWO_RUNTIME_TOPOLOGY, encoding="utf-8")
    projects_file = _write_projects_file(
        tmp_path / "projects.yaml", tmp_path, "demo-one", "demo-two"
    )

    json_result = _invoke(
        [
            "--repo-root",
            str(repo_root),
            "--state-dir",
            str(state_dir),
            "roles",
            "validate",
            "--file",
            str(roles_file),
            "--projects-file",
            str(projects_file),
            "--json",
        ]
    )

    assert json_result.exit_code == 0, json_result.stderr
    payload = json.loads(json_result.stdout)
    assert payload["valid"] is True
    assert payload["diagnostics"] == []
    assert payload["feature_gaps"] == {
        "claude-code": ["premerge_ci_gate"],
        "codex": ["premerge_ci_gate"],
    }
    assert (
        "roles: merger runtime claude-code lacks: premerge_ci_gate"
        in json_result.stderr
    )
    assert (
        "roles: merger runtime codex lacks: premerge_ci_gate" in json_result.stderr
    )

    # The human (non-JSON) path carries the identical warnings, and the
    # exit code is unchanged by them either way.
    human_result = _invoke(
        [
            "--repo-root",
            str(repo_root),
            "--state-dir",
            str(state_dir),
            "roles",
            "validate",
            "--file",
            str(roles_file),
            "--projects-file",
            str(projects_file),
        ]
    )
    assert human_result.exit_code == 0, human_result.stderr
    assert "roles: valid (" in human_result.stdout
    assert (
        "roles: merger runtime claude-code lacks: premerge_ci_gate"
        in human_result.stderr
    )
    assert (
        "roles: merger runtime codex lacks: premerge_ci_gate" in human_result.stderr
    )


#: A schema-shaped version-2 topology whose ONLY merger runtime is a
#: fake, fully-featured one -- no real runtime declares
#: ``premerge_ci_gate`` yet, so a "no gap at all" topology can only be
#: proven with the same "config flip" test seam
#: ``test_role_runtime_adapters.py`` uses (:func:`registered`).
_FULL_PARITY_TOPOLOGY = """\
version: 2

templates:
  orchestrator:
    kind: orchestrator
    purpose: Global portfolio orchestrator
    runtime: hermes
    model: gpt-5.6-sol
    visible_panel: true
    role_package: portfolio-orchestrator-v1
    wake_route: orchestrator-surface

  implementer:
    kind: implementer
    purpose: Implementer
    runtime: claude-code
    model: fable
    visible_panel: true
    role_package: project-implementer-v1
    wake_route: channel

  fake-merger:
    kind: merger
    purpose: Fully parity-complete fake merger
    runtime: fake-full-parity
    model: gpt-5.6-sol
    visible_panel: true
    role_package: bounded-merger-v1
    wake_route: none

assignments:
  - project: null
    role: orchestrator
    required: true
    lane_role: orchestrator

  - project: demo-one
    role: implementer
    required: true
    lane_role: development
  - project: demo-one
    role: fake-merger
    required: true
    lane_role: merger
"""


def test_validate_reports_no_gap_when_a_runtime_declares_every_feature(
    tmp_path: Path, configured_repo: tuple[Path, Path]
) -> None:
    """A topology whose only merger runtime declares every known
    feature prints no warning at all and reports an empty
    ``feature_gaps`` -- no real runtime has ``premerge_ci_gate`` yet, so
    this is proven with a temporarily registered fake adapter (the same
    "config flip" test seam ``test_role_runtime_adapters.py`` uses)."""

    full_featured_adapter = RoleRuntimeAdapter(
        role_kind="merger",
        runtime="fake-full-parity",
        capabilities=("structured-control", "git-write", "merge"),
        identity_policy=IdentityPolicy(),
        launch=LaunchPolicy(
            materializable=True, prompt_delivery_mode="appended_system_prompt"
        ),
        factory_hook="build_fake_merger_stack",
        features=KNOWN_MERGER_FEATURES,
    )

    repo_root, state_dir = configured_repo
    roles_file = tmp_path / "roles.yaml"
    roles_file.write_text(_FULL_PARITY_TOPOLOGY, encoding="utf-8")
    projects_file = _write_projects_file(
        tmp_path / "projects.yaml", tmp_path, "demo-one"
    )

    with registered(full_featured_adapter):
        result = _invoke(
            [
                "--repo-root",
                str(repo_root),
                "--state-dir",
                str(state_dir),
                "roles",
                "validate",
                "--file",
                str(roles_file),
                "--projects-file",
                str(projects_file),
                "--json",
            ]
        )

    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["valid"] is True
    assert payload["feature_gaps"] == {}
    assert result.stderr == ""
