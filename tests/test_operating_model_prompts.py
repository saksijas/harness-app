"""INFRA-407: the Builder and Reviewer role packages state the operating
model, and the review contract carries the simple-and-repairable standard.

The clauses are pinned on the prompt assets themselves and on the RESOLVED
role packages (``SeatPackageBinder.bind_seat``), because the package -- the
role prompt plus the embedded review contract -- is what a seat receives.
A role package is content-addressed: its hash is derived from this text,
so no hash is pinned anywhere and none needs updating when the text
changes.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from hermes_orchestrator.config import load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.role_packages import RolePackageStore
from hermes_orchestrator.runtime import resolve_prompt_file
from hermes_orchestrator.seat_packages import SeatPackageBinder

REPO_ROOT = Path(__file__).resolve().parents[1]
PROMPTS = REPO_ROOT / "prompts"

BUILDER_CLAUSES = (
    "the operating model (infra-407): you orchestrate, the reviewer integrates",
    "use all your sub-agent slots (six by default) for parallelizable work",
    "select authorized graph-ready nodes from work-context yourself",
    "if a candidate submit returns a blocked or refused intake outcome, "
    "report it once and continue with the next node",
    "orchestrate rather than doing single items directly while slots sit idle",
    "within the scope the operator approved, select authorized graph-ready "
    "nodes from work-context yourself",
    "never open a pull request, never wait on a pull request, and never "
    "sequence work around one",
    "submit finished work to the queue and assume the reviewer stacks it, "
    "resolves merge and ci problems, and merges",
    "never a reason to hold, reorder or delay your next node",
)

REVIEWER_CLAUSES = (
    "the operating model (infra-407): you own the single-pull-request stack "
    "and the candidate queue, and merge and ci repair are yours",
    "the builder submits finished work to the queue and moves on, and is "
    "never made to wait on a pull request, on ci or on you",
    "which is a correction and not a wait",
    "simple-and-repairable-by-agents standard in section 5 of the review contract",
)

STANDARD_CLAUSES = (
    "one standard: simple and repairable by agents",
    "(a) a fail-closed state with no supported clearing command an agent can "
    "run from source-of-truth evidence",
    "(b) a refusal that should be queueing or waiting instead",
    "(c) layered guards for cases that cannot occur",
    "one simple check beats layers of guards",
    "prefer the correction that deletes a check to the one that adds another",
    "prefers an existing pattern already proven in the codebase",
    "records what it searched and what it found",
    "approving a new mechanism with no recorded search is itself a finding",
)


def _normalized(text: str) -> str:
    return " ".join(text.split()).lower()


def _assert_clauses(text: str, clauses: tuple[str, ...]) -> None:
    normalized = _normalized(text)
    for clause in clauses:
        assert clause in normalized, clause


# INFRA-395 correction 5688ee45, packet 2. The Coordinator's pane is
# launched with ``HERMES_ORCH_SEAT`` set, so
# ``orchestrator-workspace adopt-binding`` refuses from it every time
# (``orchestrator_pane_marked``) -- the prompt must not instruct an
# action that is a guaranteed refusal whose fence is cleared only by
# stopping the daemon.
COORDINATOR_BINDING_DRIFT_CLAUSES = (
    "your action is to report the drift and raise it as an operator decision",
    "it is an operator-run action, from a shell outside this pane, with the "
    "daemon stopped -- never yours",
    "never run it, and never stop the daemon to make it run",
    "is not one of these: it is not yours to run at all, with or without an ask",
)

COORDINATOR_FORBIDDEN_CLAUSES = (
    "operator- or coordinator-initiated",
    "only run it when an operator has asked for the adoption",
    "a routine self-service action",
)


@pytest.mark.parametrize("name", ["claude-coordinator.md", "hermes-orchestrator.md"])
def test_coordinator_prompt_names_the_sanctioned_checkout_commands(
    name: str,
) -> None:
    """INFRA-558 correction 1b6bfb08 packet 3: the Coordinator never
    creates a checkout itself, but its prompt still names the three
    sanctioned commands -- the same vocabulary a checkout-guard refusal
    uses -- rather than leaving the prohibition unnamed."""

    raw = (PROMPTS / name).read_text(encoding="utf-8")
    _assert_clauses(
        raw,
        (
            "`target-issue`",
            "`scratch-worktree add`",
            "`artifact-dir`",
            "sanctioned ways any seat creates a checkout",
        ),
    )


def test_coordinator_prompt_never_initiates_its_own_adopt_binding() -> None:
    raw = (PROMPTS / "claude-coordinator.md").read_text(encoding="utf-8")
    _assert_clauses(raw, COORDINATOR_BINDING_DRIFT_CLAUSES)
    normalized = _normalized(raw)
    for clause in COORDINATOR_FORBIDDEN_CLAUSES:
        assert clause not in normalized, clause


def test_builder_prompt_states_the_operating_model() -> None:
    _assert_clauses(
        (PROMPTS / "claude-lead.md").read_text(encoding="utf-8"), BUILDER_CLAUSES
    )


@pytest.mark.parametrize("name", ["codex-merger.md", "claude-merger.md"])
def test_reviewer_prompts_state_the_operating_model(name: str) -> None:
    raw = (PROMPTS / name).read_text(encoding="utf-8")
    _assert_clauses(raw, REVIEWER_CLAUSES)
    # Its own closing paragraph, apart from every other addendum.
    closing = raw.rstrip("\n").split("\n\n")[-1]
    assert closing.startswith("The operating model (INFRA-407):")


@pytest.mark.parametrize(
    "path", [REPO_ROOT / "docs" / "review-contract.md", PROMPTS / "review-contract.md"]
)
def test_review_contract_carries_the_repairable_standard(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    section = text[text.index("## 5. What the Merger does with it") :]
    section = section.split("\n## ")[0]
    _assert_clauses(section, STANDARD_CLAUSES)


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "packages.db")
    try:
        yield value
    finally:
        value.close()


def _resolved_instructions(
    configured_repo: tuple[Path, Path],
    database: Database,
    role: str,
    roles_yaml: str | None = None,
) -> str:
    repo_root, state_dir = configured_repo
    for asset in PROMPTS.glob("*.md"):
        shutil.copyfile(asset, repo_root / "prompts" / asset.name)
    if roles_yaml is not None:
        (repo_root / "config" / "roles.yaml").write_text(roles_yaml, encoding="utf-8")
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store,
        settings=load_settings(repo_root, state_dir),
        prompt_resolver=resolve_prompt_file,
    )
    result = binder.bind_seat(f"seat-{role}", 1, "demo", role)  # type: ignore[arg-type]
    assert result is not None
    snapshot = store.snapshot(result.content_hash)
    assert snapshot is not None
    # The binding mechanism: the hash IS the content, never a pinned value.
    assert (
        hashlib.sha256(snapshot.canonical_json.encode("utf-8")).hexdigest()
        == result.content_hash
    )
    return str(json.loads(snapshot.canonical_json)["instructions"])


def test_resolved_builder_package_carries_the_model_and_the_standard(
    configured_repo: tuple[Path, Path], database: Database
) -> None:
    instructions = _resolved_instructions(configured_repo, database, "implementer")
    _assert_clauses(instructions, BUILDER_CLAUSES + STANDARD_CLAUSES)


@pytest.mark.parametrize(
    "roles_yaml",
    [
        None,
        "projects:\n  demo:\n    merger:\n      runtime: claude-code\n"
        "      model: claude-fable-5-1\n",
    ],
    ids=["codex", "claude-code"],
)
def test_resolved_reviewer_package_carries_the_model_and_the_standard(
    configured_repo: tuple[Path, Path], database: Database, roles_yaml: str | None
) -> None:
    instructions = _resolved_instructions(
        configured_repo, database, "merger", roles_yaml
    )
    _assert_clauses(instructions, REVIEWER_CLAUSES + STANDARD_CLAUSES)
