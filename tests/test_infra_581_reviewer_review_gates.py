"""INFRA-581: the standard Reviewer contract must carry the operator's
current review rules, so that a freshly launched Reviewer applies them
with no Coordinator brief.

Resolves a Reviewer seat's role package / system prompt through the real
production entry point a seat launch uses --
``SeatPackageBinder._resolve_snapshot`` (exercised here through its public
read-only wrapper, ``preview_snapshot``, which ``bind_seat`` -- the
provisioning call the runtime actually makes at seat launch -- documents
as resolving through the identical live-configuration read; see
``seat_packages.SeatPackageBinder.bind_seat``'s docstring). This is the
same helper ``tests/test_review_contract.py`` uses to prove the packaged
review contract rides a fresh launch, so this test proves the INFRA-581
rules ride it the same way, for both Reviewer runtimes (codex and
claude-code) that ``prompts/codex-merger.md``/``prompts/claude-merger.md``
back.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from hermes_orchestrator.config import Settings, load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.role_packages import RolePackageStore
from hermes_orchestrator.runtime import resolve_prompt_file
from hermes_orchestrator.seat_packages import REVIEW_GATES_MARKER, SeatPackageBinder

ROOT = Path(__file__).resolve().parents[1]

#: Key phrases from each of the five INFRA-581 rules. Rules 1, 3 and 5 are
#: unconditional contract prose; rules 2 and 4 are data-driven (the
#: fixed lead-in sentence is unconditional, the per-project detail is
#: composed separately -- see ``REVIEW_GATES_MARKER`` assertions below).
RULE_1_CI_GREEN = (
    "CI green on the exact head: never send an approve verdict through "
    "submit-review, and never run aggregate-pr land, unless the pull "
    "request head's blocking CI workflow is reported green for the "
    "EXACT sha under review"
)
RULE_2_E2E_GATE_LEADIN = (
    "Project end-to-end check: when this project declares an "
    "end-to-end check, it is named below in this contract's own "
    "per-project addendum"
)
RULE_3_NO_SILENT_REMOVAL = (
    "No silent capability removal: read the diff for any user-facing "
    "control, edit path, route, or API field it removes"
)
RULE_4_TARGET_DOCS_LEADIN = (
    "Target documents: when this project declares target documents, "
    "they are likewise named below"
)
# Rule 5 is per runtime (INFRA-584): a claude-code seat holds seat
# packets -- possibly several at once -- and works every packet
# review-context lists, in order; a Codex App-Server seat holds none.
RULE_5_SEAT_START = {
    "claude_code_settings": (
        "Seat start: on launch, run review-context exactly once, "
        "packet-fetch every packet it names, review them in the listed "
        "order (a CI repair first), and otherwise wait for the next wake, "
        "without polling"
    ),
    "codex_settings": (
        "Seat start: on launch, run review-context exactly once, "
        "packet-fetch and review any packet it names as pending, and "
        "otherwise wait for the next wake, without polling"
    ),
}

ALL_RULES = (
    RULE_1_CI_GREEN,
    RULE_2_E2E_GATE_LEADIN,
    RULE_3_NO_SILENT_REMOVAL,
    RULE_4_TARGET_DOCS_LEADIN,
)


def _normalized(text: str) -> str:
    return " ".join(text.split())


def _instructions(snapshot: object) -> str:
    """The resolved, human-readable launch text carried by a
    :class:`~hermes_orchestrator.role_packages.RolePackageSnapshot` --
    exactly what a launched seat's system prompt is, decoded from the
    snapshot's canonical JSON payload the same way
    ``tests/test_seat_packages.py`` and ``tests/test_review_contract.py``
    already do."""

    payload = json.loads(snapshot.canonical_json)  # type: ignore[attr-defined]
    instructions = payload["instructions"]
    assert isinstance(instructions, str)
    return instructions


def _config_root(tmp_path: Path, *, roles_yaml: str | None) -> tuple[Path, Path]:
    """A config root carrying the REAL shipped prompt assets -- exactly
    ``tests/test_review_contract.py``'s ``_orchestrator_config_root``, so
    this test resolves the same files a live deployment ships, not a
    fixture's stand-in text."""

    repo_root = tmp_path / "orchestrator"
    (repo_root / "config").mkdir(parents=True)
    (repo_root / "config" / "projects.yaml").write_text(
        "projects:\n"
        "  demo-with-gates:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n"
        "    review_e2e_check: \"nightly-e2e -- the full checkout rehearsal\"\n"
        "    review_target_documents:\n"
        "      - docs/target-a.md\n"
        "      - docs/target-b.md\n"
        "  demo-bare:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo-bare\n",
        encoding="utf-8",
    )
    (repo_root / "config" / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    if roles_yaml is not None:
        (repo_root / "config" / "roles.yaml").write_text(
            roles_yaml, encoding="utf-8"
        )
    shutil.copytree(ROOT / "prompts", repo_root / "prompts")
    return repo_root, tmp_path / "state"


@pytest.fixture
def claude_code_settings(tmp_path: Path) -> Settings:
    """Both projects' merger bound to the claude-code runtime, so
    ``prompts/claude-merger.md`` (the claude-code merger) is resolved."""

    repo_root, state_dir = _config_root(
        tmp_path,
        roles_yaml=(
            "projects:\n"
            "  demo-with-gates:\n"
            "    merger:\n"
            "      runtime: claude-code\n"
            "      model: claude-fable-5-1\n"
            "  demo-bare:\n"
            "    merger:\n"
            "      runtime: claude-code\n"
            "      model: claude-fable-5-1\n"
        ),
    )
    return load_settings(repo_root, state_dir)


@pytest.fixture
def codex_settings(tmp_path: Path) -> Settings:
    """No roles.yaml override: the merger role's durable default runtime
    is codex, so ``prompts/codex-merger.md`` is resolved."""

    repo_root, state_dir = _config_root(tmp_path, roles_yaml=None)
    return load_settings(repo_root, state_dir)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "seat-package-state.db")
    try:
        yield value
    finally:
        value.close()


def _binder(settings: Settings, database: Database) -> SeatPackageBinder:
    """Exactly what ``runtime.open_runtime`` and
    ``merge_flow.build_merge_flow`` compose for a live Reviewer seat --
    the real prompt resolver, no stand-in."""

    store = RolePackageStore(database)
    return SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )


@pytest.mark.parametrize(
    "settings_fixture", ["claude_code_settings", "codex_settings"]
)
def test_reviewer_launch_text_carries_every_infra_581_rule(
    settings_fixture: str, database: Database, request: pytest.FixtureRequest
) -> None:
    """Both Reviewer runtimes -- the claude-code merger
    (``prompts/claude-merger.md``) and the codex merger
    (``prompts/codex-merger.md``, what the live topology uses) -- resolve
    launch text carrying all five INFRA-581 rules, with no Coordinator
    brief involved."""

    settings: Settings = request.getfixturevalue(settings_fixture)
    binder = _binder(settings, database)

    snapshot = binder.preview_snapshot("demo-with-gates", "merger")

    assert snapshot is not None
    instructions = _normalized(_instructions(snapshot))
    for rule in (*ALL_RULES, RULE_5_SEAT_START[settings_fixture]):
        assert _normalized(rule) in instructions, rule


@pytest.mark.parametrize(
    "settings_fixture", ["claude_code_settings", "codex_settings"]
)
def test_project_with_declared_gates_renders_them(
    settings_fixture: str, database: Database, request: pytest.FixtureRequest
) -> None:
    """A project that declares ``review_e2e_check``/
    ``review_target_documents`` gets a rendered "Project review gates"
    section naming them (INFRA-581 rules 2 and 4 made data-driven)."""

    settings: Settings = request.getfixturevalue(settings_fixture)
    binder = _binder(settings, database)

    snapshot = binder.preview_snapshot("demo-with-gates", "merger")

    assert snapshot is not None
    instructions = _instructions(snapshot)
    assert REVIEW_GATES_MARKER in instructions
    assert "nightly-e2e -- the full checkout rehearsal" in instructions
    assert "docs/target-a.md, docs/target-b.md" in instructions


@pytest.mark.parametrize(
    "settings_fixture", ["claude_code_settings", "codex_settings"]
)
def test_project_without_declared_gates_renders_nothing(
    settings_fixture: str, database: Database, request: pytest.FixtureRequest
) -> None:
    """A project that declares neither field gets no "Project review
    gates" section at all -- the rule stays generic prose for it, exactly
    as the shared contract states, with no per-project detail invented."""

    settings: Settings = request.getfixturevalue(settings_fixture)
    binder = _binder(settings, database)

    snapshot = binder.preview_snapshot("demo-bare", "merger")

    assert snapshot is not None
    assert REVIEW_GATES_MARKER not in _instructions(snapshot)
