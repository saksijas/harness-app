"""Bind an immutable role-package snapshot at seat provisioning/rotation
(INFRA-215, role-packages plan Task 2, seat half).

``SeatPackageBinder.bind_seat`` is the seat-provisioning glue between the
neutral role bindings (``role_bindings.RoleBindingsConfig.resolve``), the
durable prompt-asset resolver (``runtime.resolve_prompt_file``), and the
immutable content-addressed package store (``role_packages.py``, Task 1).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_merger import MERGER_GOAL
from hermes_orchestrator.config import Settings, load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.role_packages import (
    RolePackageConflict,
    RolePackageSource,
    RolePackageStore,
    resolve_snapshot,
)
from hermes_orchestrator.runtime import resolve_prompt_file
from hermes_orchestrator.seat_packages import (
    CHECKLIST_POINTER_MARKER,
    CHECKLIST_ROOT,
    LONG_WAIT_GUIDANCE_MARKER,
    REVIEW_CONTRACT_MARKER,
    REVIEW_CONTRACT_PROMPT_FILE,
    SeatPackageBinder,
)

_STAMP = "2026-09-07T00:00:00+00:00"


def _seed_cell(
    database: Database,
    *,
    cell_id: str,
    project_key: str = "demo",
    lane_role: str = "development",
    cell_state: str = "active",
    session_id: str | None = None,
) -> None:
    """Seed one live ``project_cells`` row (INFRA-219 lane-scoped)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at"
            ") VALUES (?, ?, ?, 'max-a', ?, ?, ?, ?)",
            (
                cell_id,
                project_key,
                cell_state,
                session_id or f"session-{cell_id}",
                lane_role,
                _STAMP,
                _STAMP,
            ),
        )


def _seed_worker_binding(
    database: Database,
    *,
    cell_id: str,
    generation: int = 1,
    state: str = "active",
    session_id: str | None = None,
) -> None:
    """Seed one ``worker_bindings`` row -- the durable ``(cell_id,
    generation)`` identity ``adopt_active_seats`` joins ``project_cells``
    through."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "cmux_surface_uuid, state, bound_at, retired_at, retired_reason"
            ") VALUES (?, ?, ?, ?, 'max-a', NULL, ?, ?, NULL, NULL)",
            (
                f"binding-{cell_id}-{generation}",
                cell_id,
                generation,
                session_id or f"session-{cell_id}",
                state,
                _STAMP,
            ),
        )


def _seed_active_cell(
    database: Database,
    *,
    cell_id: str,
    project_key: str = "demo",
    lane_role: str = "development",
    generation: int = 1,
    binding_state: str = "active",
) -> None:
    """One live ``project_cells`` row plus its matching ``worker_bindings``
    row -- exactly the join ``adopt_active_seats`` reads."""

    _seed_cell(database, cell_id=cell_id, project_key=project_key, lane_role=lane_role)
    _seed_worker_binding(
        database, cell_id=cell_id, generation=generation, state=binding_state
    )


def _seed_reviewer_channel(
    database: Database,
    *,
    project_key: str = "demo",
    thread_id: str,
    generation: int = 1,
    state: str = "ready",
) -> None:
    """Seed one live ``reviewer_channels`` row -- the per-project merger
    thread identity ``adopt_active_seats`` adopts at its own live
    ``(thread_id, generation)`` pair."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?)",
            (project_key, thread_id, generation, state, _STAMP, _STAMP),
        )


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def store(database: Database) -> RolePackageStore:
    return RolePackageStore(database)


@pytest.fixture
def settings(configured_repo: tuple[Path, Path]) -> Settings:
    repo_root, state_dir = configured_repo
    return load_settings(repo_root, state_dir)


@pytest.fixture
def binder(store: RolePackageStore, settings: Settings) -> SeatPackageBinder:
    return SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )


def _expected_implementer_source(
    settings: Settings, repo_root: Path
) -> RolePackageSource:
    binding = settings.roles.resolve("demo", "implementer")
    prompt_path = repo_root / "prompts" / "claude-lead.md"
    instructions = prompt_path.read_text(encoding="utf-8")
    return RolePackageSource(
        package_id=binding.role_package,
        role="implementer",
        instructions=instructions,
        required_skills=(),
        optional_skills=(),
        goal="",
        policy=settings.policy.throughput.model_dump(),
        binding={
            "runtime": binding.runtime,
            "model": binding.model,
            "capabilities": list(binding.capabilities),
            "max_slices": binding.max_slices,
        },
    )


def _expected_merger_source(settings: Settings, repo_root: Path) -> RolePackageSource:
    binding = settings.roles.resolve("demo", "merger")
    prompt_path = repo_root / "prompts" / "codex-merger.md"
    instructions = prompt_path.read_text(encoding="utf-8")
    return RolePackageSource(
        package_id=binding.role_package,
        role="merger",
        instructions=instructions,
        required_skills=(),
        optional_skills=(),
        goal=MERGER_GOAL,
        policy=settings.policy.throughput.model_dump(),
        binding={
            "runtime": binding.runtime,
            "model": binding.model,
            "capabilities": list(binding.capabilities),
            "max_slices": binding.max_slices,
        },
    )


# ---------------------------------------------------------------------------
# First provision
# ---------------------------------------------------------------------------


def test_first_provision_binds_generation_1_with_expected_hash(
    binder: SeatPackageBinder,
    store: RolePackageStore,
    settings: Settings,
    configured_repo: tuple[Path, Path],
) -> None:
    repo_root, _ = configured_repo
    result = binder.bind_seat("cell-1", 1, "demo", "implementer")

    assert result is not None
    assert result.seat_id == "cell-1"
    assert result.generation == 1

    expected = resolve_snapshot(_expected_implementer_source(settings, repo_root))
    assert result.content_hash == expected.content_hash
    assert store.snapshot(expected.content_hash) == expected


def test_merger_role_uses_codex_merger_prompt_and_merger_goal(
    binder: SeatPackageBinder,
    store: RolePackageStore,
    settings: Settings,
) -> None:
    result = binder.bind_seat("cell-merger-1", 1, "demo", "merger")

    assert result is not None
    snapshot = store.snapshot(result.content_hash)
    assert snapshot is not None
    # The goal text is embedded verbatim in the canonical JSON payload.
    payload = json.loads(snapshot.canonical_json)
    assert payload["goal"] == MERGER_GOAL
    binding = settings.roles.resolve("demo", "merger")
    assert payload["package_id"] == binding.role_package
    assert payload["binding"]["runtime"] == "codex"


def test_merger_role_uses_claude_merger_prompt_when_bound_to_claude_code(
    configured_repo: tuple[Path, Path], store: RolePackageStore
) -> None:
    """INFRA-393 S4: the merger role's durable default prompt is now
    keyed on its CURRENTLY configured runtime -- a project's merger
    bound to claude-code resolves ``prompts/claude-merger.md``, never
    the codex-pinned default, with no explicit ``prompt_file`` override
    needed."""

    repo_root, state_dir = configured_repo
    (repo_root / "config" / "roles.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    merger:\n"
        "      runtime: claude-code\n"
        "      model: claude-fable-5-1\n",
        encoding="utf-8",
    )
    settings = load_settings(repo_root, state_dir)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )

    result = binder.bind_seat("cell-merger-1", 1, "demo", "merger")

    assert result is not None
    snapshot = store.snapshot(result.content_hash)
    assert snapshot is not None
    payload = json.loads(snapshot.canonical_json)
    expected_instructions = (repo_root / "prompts" / "claude-merger.md").read_text(
        encoding="utf-8"
    )
    assert payload["instructions"].startswith(expected_instructions)
    assert payload["binding"]["runtime"] == "claude-code"


# ---------------------------------------------------------------------------
# Per-project review checklist pointer (INFRA-541)
# ---------------------------------------------------------------------------


def _write_checklist(repo_root: Path, project_key: str, body: str = "- item\n") -> None:
    checklists = repo_root / CHECKLIST_ROOT
    checklists.mkdir(parents=True, exist_ok=True)
    (checklists / f"{project_key}.md").write_text(body, encoding="utf-8")


def test_claude_reviewer_launch_text_includes_the_checklist_pointer(
    configured_repo: tuple[Path, Path], store: RolePackageStore
) -> None:
    """A freshly launched Claude Reviewer (merger, claude-code runtime)
    seat's rendered instructions name the checked-in per-project review
    checklist, so the Reviewer reads it before recording a verdict."""

    repo_root, state_dir = configured_repo
    (repo_root / "config" / "roles.yaml").write_text(
        "projects:\n"
        "  agent-orchestration:\n"
        "    merger:\n"
        "      runtime: claude-code\n"
        "      model: claude-fable-5-1\n",
        encoding="utf-8",
    )
    _write_checklist(repo_root, "agent-orchestration")
    settings = load_settings(repo_root, state_dir)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )

    result = binder.bind_seat("cell-reviewer-1", 1, "agent-orchestration", "merger")

    assert result is not None
    snapshot = store.snapshot(result.content_hash)
    assert snapshot is not None
    payload = json.loads(snapshot.canonical_json)
    assert CHECKLIST_POINTER_MARKER in payload["instructions"]
    assert (
        f"`{(repo_root / CHECKLIST_ROOT / 'agent-orchestration.md').resolve()}`"
        in payload["instructions"]
    )


def test_claude_reviewer_launch_text_states_the_infra_549_reviewer_fix_scope(
    configured_repo: tuple[Path, Path], store: RolePackageStore
) -> None:
    """INFRA-549 (operator decision): the Claude Reviewer seat's rendered
    launch text (``prompts/claude-merger.md``) states the narrowed
    reviewer-fix scope -- a stated, choice-free pricing or migration
    logic fix stays eligible, only database-structure (DDL) changes
    among the returned categories are named, and focused tests (not the
    post-merge PR2 rehearsal) are the whole verification."""

    repo_root, state_dir = configured_repo
    real_prompt = (
        Path(__file__).parent.parent / "prompts" / "claude-merger.md"
    ).read_text(encoding="utf-8")
    (repo_root / "prompts" / "claude-merger.md").write_text(
        real_prompt, encoding="utf-8"
    )
    (repo_root / "config" / "roles.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    merger:\n"
        "      runtime: claude-code\n"
        "      model: claude-fable-5-1\n",
        encoding="utf-8",
    )
    settings = load_settings(repo_root, state_dir)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )

    result = binder.bind_seat("cell-reviewer-1", 1, "demo", "merger")

    assert result is not None
    snapshot = store.snapshot(result.content_hash)
    assert snapshot is not None
    payload = json.loads(snapshot.canonical_json)
    instructions = " ".join(str(payload["instructions"]).split())
    assert (
        "this includes a migration or pricing finding whose exact fix is "
        "stated with no choice left open and that changes logic, not "
        "database structure, proven by focused tests"
    ) in instructions
    assert "database-structure (DDL)" in instructions
    assert "pricing or economics" not in instructions
    assert (
        "the roughly fifty-minute PR2 rehearsal against a copy of "
        "production is not rerun before merge, only after, and any "
        "failure there is fixed forward"
    ) in instructions


def test_builder_lead_launch_text_includes_the_checklist_pointer(
    configured_repo: tuple[Path, Path], store: RolePackageStore
) -> None:
    """The Builder lead's own resolved instructions carry the same
    pointer, so every pre-submission critique brief it composes can
    name the project's checklist (INFRA-541)."""

    repo_root, state_dir = configured_repo
    _write_checklist(repo_root, "agent-orchestration")
    settings = load_settings(repo_root, state_dir)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )

    result = binder.bind_seat("cell-lead-1", 1, "agent-orchestration", "implementer")

    assert result is not None
    snapshot = store.snapshot(result.content_hash)
    assert snapshot is not None
    payload = json.loads(snapshot.canonical_json)
    assert CHECKLIST_POINTER_MARKER in payload["instructions"]
    assert (
        f"`{(repo_root / CHECKLIST_ROOT / 'agent-orchestration.md').resolve()}`"
        in payload["instructions"]
    )


def test_a_project_with_no_checklist_file_gets_no_pointer_and_still_launches(
    binder: SeatPackageBinder, store: RolePackageStore
) -> None:
    """No checked-in checklist for a project (``demo``, the default
    fixture project) is never a resolution failure: the seat launches
    normally with no pointer line and no empty section appended."""

    implementer = binder.bind_seat("cell-lead-2", 1, "demo", "implementer")
    merger = binder.bind_seat("cell-reviewer-2", 1, "demo", "merger")

    assert implementer is not None
    assert merger is not None
    for result in (implementer, merger):
        snapshot = store.snapshot(result.content_hash)
        assert snapshot is not None
        payload = json.loads(snapshot.canonical_json)
        assert CHECKLIST_POINTER_MARKER not in payload["instructions"]


# ---------------------------------------------------------------------------
# Long-wait child guidance (INFRA-554, Token S2 -- opt-in)
# ---------------------------------------------------------------------------


def _write_projects_yaml_with_guidance(
    repo_root: Path, *, project_key: str = "demo", enabled: bool = True
) -> None:
    """Rewrite ``config/projects.yaml`` for one project, exactly as
    :func:`tests.conftest.configured_repo` wrote it, plus (or without)
    the INFRA-554 opt-in flag."""

    flag_line = (
        "    long_wait_child_guidance: true\n" if enabled else ""
    )
    (repo_root / "config" / "projects.yaml").write_text(
        "projects:\n"
        f"  {project_key}:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {repo_root}\n"
        "    integration_branch: main\n"
        f"    github_repo: owner/{project_key}\n"
        f"{flag_line}",
        encoding="utf-8",
    )


def test_flag_off_leaves_builder_lead_launch_text_and_hash_unchanged(
    binder: SeatPackageBinder,
    store: RolePackageStore,
    settings: Settings,
    configured_repo: tuple[Path, Path],
) -> None:
    """With the project's ``long_wait_child_guidance`` flag left at its
    default (``False``), the Builder/lead's resolved instructions carry
    no guidance line and the package content hash is byte-for-byte the
    pre-INFRA-554 resolution."""

    repo_root, _ = configured_repo
    result = binder.bind_seat("cell-lead-off", 1, "demo", "implementer")

    assert result is not None
    snapshot = store.snapshot(result.content_hash)
    assert snapshot is not None
    payload = json.loads(snapshot.canonical_json)
    assert LONG_WAIT_GUIDANCE_MARKER not in payload["instructions"]

    expected = resolve_snapshot(_expected_implementer_source(settings, repo_root))
    assert result.content_hash == expected.content_hash


def test_flag_on_composes_the_guidance_line_for_the_builder_lead_only(
    configured_repo: tuple[Path, Path], store: RolePackageStore
) -> None:
    """A project that opts in gets the guidance line on its Builder/lead
    launch text; the Reviewer (merger) package is untouched (INFRA-554,
    Token S2)."""

    repo_root, state_dir = configured_repo
    _write_projects_yaml_with_guidance(repo_root)
    settings = load_settings(repo_root, state_dir)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )

    implementer = binder.bind_seat("cell-lead-on", 1, "demo", "implementer")
    merger = binder.bind_seat("cell-reviewer-on", 1, "demo", "merger")

    assert implementer is not None
    assert merger is not None
    implementer_snapshot = store.snapshot(implementer.content_hash)
    merger_snapshot = store.snapshot(merger.content_hash)
    assert implementer_snapshot is not None
    assert merger_snapshot is not None
    implementer_payload = json.loads(implementer_snapshot.canonical_json)
    merger_payload = json.loads(merger_snapshot.canonical_json)

    assert LONG_WAIT_GUIDANCE_MARKER in implementer_payload["instructions"]
    assert LONG_WAIT_GUIDANCE_MARKER not in merger_payload["instructions"]


def test_flag_off_explicitly_matches_flag_absent(
    configured_repo: tuple[Path, Path], store: RolePackageStore
) -> None:
    """``long_wait_child_guidance: false`` resolves identically to the
    key being absent entirely -- the flag has one meaningful state."""

    repo_root, state_dir = configured_repo
    _write_projects_yaml_with_guidance(repo_root, enabled=False)
    settings = load_settings(repo_root, state_dir)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )

    result = binder.bind_seat("cell-lead-explicit-off", 1, "demo", "implementer")

    assert result is not None
    snapshot = store.snapshot(result.content_hash)
    assert snapshot is not None
    payload = json.loads(snapshot.canonical_json)
    assert LONG_WAIT_GUIDANCE_MARKER not in payload["instructions"]


# ---------------------------------------------------------------------------
# Idempotence
# ---------------------------------------------------------------------------


def test_second_call_same_generation_is_idempotent(binder: SeatPackageBinder) -> None:
    first = binder.bind_seat("cell-1", 1, "demo", "implementer")
    second = binder.bind_seat("cell-1", 1, "demo", "implementer")
    assert first == second


# ---------------------------------------------------------------------------
# Rotation
# ---------------------------------------------------------------------------


def test_rotation_binds_generation_2_and_history_shows_both(
    binder: SeatPackageBinder, store: RolePackageStore
) -> None:
    first = binder.bind_seat("cell-1", 1, "demo", "implementer")
    second = binder.bind_seat("cell-1", 2, "demo", "implementer")

    assert first is not None
    assert second is not None
    assert first.generation == 1
    assert second.generation == 2
    # Same prompt content on the branch, so rotation to an unchanged
    # source resolves to the SAME package hash -- generations may share
    # a hash; what matters is the (seat_id, generation) pair being
    # recorded, which history() below confirms.
    assert first.content_hash == second.content_hash

    history = store.history("cell-1")
    assert [entry.generation for entry in history] == [1, 2]


def test_changed_prompt_file_changes_hash_only_at_next_generation(
    binder: SeatPackageBinder,
    store: RolePackageStore,
    configured_repo: tuple[Path, Path],
) -> None:
    repo_root, _ = configured_repo
    prompt_path = repo_root / "prompts" / "claude-lead.md"

    first = binder.bind_seat("cell-1", 1, "demo", "implementer")
    assert first is not None

    prompt_path.write_text(
        "# claude-lead.md\n\nRevised instructions.\n", encoding="utf-8"
    )

    second = binder.bind_seat("cell-1", 2, "demo", "implementer")
    assert second is not None
    assert second.content_hash != first.content_hash

    # The earlier generation's binding is untouched by the later edit.
    assert store.bound("cell-1", 1) == first


# ---------------------------------------------------------------------------
# Missing prompt file: attribution failure must not block provisioning
# ---------------------------------------------------------------------------


def test_missing_prompt_file_returns_none_and_logs_to_stderr(
    binder: SeatPackageBinder,
    configured_repo: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_root, _ = configured_repo
    (repo_root / "prompts" / "claude-lead.md").unlink()

    result = binder.bind_seat("cell-1", 1, "demo", "implementer")

    assert result is None
    captured = capsys.readouterr()
    assert "cell-1" in captured.err
    assert "implementer" in captured.err


# ---------------------------------------------------------------------------
# Conflict: NOT swallowed
# ---------------------------------------------------------------------------


def test_conflicting_rebind_raises_role_package_conflict(
    binder: SeatPackageBinder,
    configured_repo: tuple[Path, Path],
) -> None:
    repo_root, _ = configured_repo
    prompt_path = repo_root / "prompts" / "claude-lead.md"

    first = binder.bind_seat("cell-1", 1, "demo", "implementer")
    assert first is not None

    prompt_path.write_text(
        "# claude-lead.md\n\nA different package entirely.\n", encoding="utf-8"
    )

    with pytest.raises(RolePackageConflict):
        binder.bind_seat("cell-1", 1, "demo", "implementer")


# ---------------------------------------------------------------------------
# INFRA-302 packet 5: ``content_hash=`` proves a staged takeover's frozen
# replacement package before a transfer may treat the takeover as complete.
# ---------------------------------------------------------------------------


def test_bind_seat_with_a_stored_content_hash_binds_it_directly(
    binder: SeatPackageBinder,
    store: RolePackageStore,
) -> None:
    """A ``content_hash`` already in ``role_package_snapshots`` (a
    staged takeover's package, materialized/stored at staging) binds
    directly -- never re-resolving live configuration."""

    resolved = binder.bind_seat("cell-1", 1, "demo", "implementer")
    assert resolved is not None

    bound = binder.bind_seat(
        "cell-1", 2, "demo", "implementer", content_hash=resolved.content_hash
    )
    assert bound is not None
    assert bound.content_hash == resolved.content_hash
    assert bound.generation == 2
    assert store.bound("cell-1", 2) == bound


def test_bind_seat_raises_frozen_package_not_stored_for_an_unstored_hash(
    binder: SeatPackageBinder,
) -> None:
    """A ``content_hash`` that was never durably stored -- the exact
    shape a staged takeover's frozen row would carry had its own
    materialization step been skipped, or had it been overwritten by
    a since-refused drift -- refuses loudly instead of silently
    binding nothing, so a caller that must PROVE the binding before
    completing a transfer can catch it and refuse."""

    from hermes_orchestrator.seat_packages import FrozenPackageNotStored

    with pytest.raises(FrozenPackageNotStored):
        binder.bind_seat(
            "cell-1", 1, "demo", "implementer", content_hash="c" * 64
        )


def test_bind_seat_with_content_hash_still_raises_role_package_conflict(
    binder: SeatPackageBinder,
) -> None:
    """Binding an already-bound generation to a DIFFERENT stored hash
    via ``content_hash=`` is still the same bounded-transition
    violation ``RolePackageConflict`` guards elsewhere -- never
    downgraded to ``FrozenPackageNotStored`` or silently accepted."""

    first = binder.bind_seat("cell-1", 1, "demo", "implementer")
    assert first is not None

    other_source = RolePackageSource(
        package_id="other-package",
        role="implementer",
        instructions="# a genuinely different package\n",
        required_skills=(),
        optional_skills=(),
        goal="",
        policy={},
        binding={
            "runtime": "claude-code",
            "model": "fable",
            "capabilities": [],
            "max_slices": 6,
        },
    )
    other_snapshot = resolve_snapshot(other_source)
    binder._store.store(other_snapshot)

    with pytest.raises(RolePackageConflict):
        binder.bind_seat(
            "cell-1", 1, "demo", "implementer", content_hash=other_snapshot.content_hash
        )


# ---------------------------------------------------------------------------
# Configurable role inputs (operator item 4): prompt_file, required_skills,
# optional_skills, goal are real inputs the resolved snapshot is built
# from, not metadata-only labels.
# ---------------------------------------------------------------------------


def test_default_implementer_and_merger_snapshot_hashes_are_unchanged(
    binder: SeatPackageBinder,
    settings: Settings,
    configured_repo: tuple[Path, Path],
) -> None:
    """Regression pin: an unconfigured role binding must still resolve to
    the exact snapshot hash it resolved to before prompt file / skills /
    goal became configurable data -- otherwise an existing active seat
    would silently rebind to a "new" package on its next rotation.
    """
    repo_root, _ = configured_repo

    implementer_result = binder.bind_seat(
        "cell-golden-impl", 1, "demo", "implementer"
    )
    merger_result = binder.bind_seat("cell-golden-merger", 1, "demo", "merger")

    assert implementer_result is not None
    assert merger_result is not None
    expected_implementer = resolve_snapshot(
        _expected_implementer_source(settings, repo_root)
    )
    expected_merger = resolve_snapshot(_expected_merger_source(settings, repo_root))
    assert implementer_result.content_hash == expected_implementer.content_hash
    assert merger_result.content_hash == expected_merger.content_hash


def test_configured_prompt_file_skills_and_goal_are_read_into_snapshot(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    repo_root, state_dir = configured_repo
    (repo_root / "config" / "roles.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    implementer:\n"
        "      prompt_file: custom-lead.md\n"
        "      required_skills: [superpowers:testing]\n"
        "      optional_skills: [superpowers:refactor]\n"
        "      goal: ship the demo slice\n",
        encoding="utf-8",
    )
    (repo_root / "prompts" / "custom-lead.md").write_text(
        "# custom-lead.md\n\nCustom instructions.\n", encoding="utf-8"
    )
    settings = load_settings(repo_root, state_dir)

    database = Database.open(tmp_path / "custom-lead-state.db")
    try:
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )

        result = binder.bind_seat("cell-custom", 1, "demo", "implementer")

        assert result is not None
        snapshot = store.snapshot(result.content_hash)
        assert snapshot is not None
        payload = json.loads(snapshot.canonical_json)
        assert payload["instructions"] == (
            "# custom-lead.md\n\nCustom instructions.\n"
        )
        assert payload["required_skills"] == ["superpowers:testing"]
        assert payload["optional_skills"] == ["superpowers:refactor"]
        assert payload["goal"] == "ship the demo slice"
    finally:
        database.close()


def test_orchestrator_default_prompt_asset_resolves(tmp_path: Path) -> None:
    """INFRA-260: ``prompts/hermes-orchestrator.md`` is a real, shipped
    durable prompt asset -- ``resolve_prompt_file`` (the exact resolver
    ``SeatPackageBinder`` is wired with) finds it in the committed
    checkout, the same way it already finds ``claude-lead.md`` and
    ``codex-merger.md``."""

    repo_root = Path(__file__).resolve().parents[1]

    resolved = resolve_prompt_file(
        "hermes-orchestrator.md", repo_root=repo_root, state_dir=tmp_path
    )

    assert resolved.is_file()
    assert resolved.read_text(encoding="utf-8").strip()


def test_orchestrator_default_prompt_identifies_as_global_nous_not_the_merger() -> None:
    """INFRA-260 correction 2: ``config/roles.yaml`` defines the single
    global orchestrator as the Nous Hermes Agent session, while
    ``prompts/codex-merger.md`` already defines the Merger (formerly
    "Sol"; INFRA-522 display-text rename) as the distinct,
    project-scoped merger holding that project's sole
    integration/merge authority. The global orchestrator's own default
    prompt asset must identify itself as Nous -- the global/portfolio
    orchestrator -- never as the Merger, and must never claim the
    Merger's sole merge/integration authority as its own; it only
    dispatches and coordinates project-scoped work, routing candidates
    to each project's merger and reading back their verdicts."""

    repo_root = Path(__file__).resolve().parents[1]
    text = (repo_root / "prompts" / "hermes-orchestrator.md").read_text(
        encoding="utf-8"
    )

    assert "Nous" in text
    assert "global orchestrator" in text or "portfolio orchestrator" in text

    assert "You are the Merger" not in text

    # Never claims the project merger's sole merge/integration
    # authority as its own -- the contract must instead say that
    # authority stays with the project merger (the Merger): "the Merger
    # alone holds that project's sole integration and merge authority",
    # never "You are the sole integration writer, merge authority" (the
    # first-person claim ``prompts/codex-merger.md`` makes for the
    # Merger).
    assert "you are the sole" not in text.lower()
    assert "your own merge authority" not in text.lower()
    assert "the merger alone holds" in text.lower() and "merge authority" in text
    assert "you never claim the merger" in text.lower()
    assert "you never review, integrate, or merge" in text.lower()


def test_orchestrator_without_configured_prompt_file_binds_the_durable_default(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    """INFRA-260: a genuinely unconfigured orchestrator binding (no
    ``roles.orchestrator.prompt_file``, no ``config/roles.yaml`` at
    all) no longer refuses -- ``_PROMPT_FILES["orchestrator"]`` now
    names a durable default prompt asset, exactly like the
    implementer/merger roles already had, so ``bind_seat`` resolves
    and binds it instead of returning ``None``."""

    repo_root, state_dir = configured_repo
    (repo_root / "prompts" / "hermes-orchestrator.md").write_text(
        "# hermes-orchestrator.md\n\nDurable default orchestrator instructions.\n",
        encoding="utf-8",
    )
    settings = load_settings(repo_root, state_dir)
    assert settings.roles.orchestrator is None

    database = Database.open(tmp_path / "orchestrator-default-state.db")
    try:
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )

        result = binder.bind_seat("cell-orchestrator", 1, "demo", "orchestrator")

        assert result is not None
        snapshot = store.snapshot(result.content_hash)
        assert snapshot is not None
        payload = json.loads(snapshot.canonical_json)
        assert payload["instructions"] == (
            "# hermes-orchestrator.md\n\n"
            "Durable default orchestrator instructions.\n"
        )
        assert payload["package_id"] == "portfolio-orchestrator-v1"
    finally:
        database.close()


def test_orchestrator_with_configured_prompt_file_succeeds(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    repo_root, state_dir = configured_repo
    (repo_root / "config" / "roles.yaml").write_text(
        "orchestrator:\n  prompt_file: claude-orchestrator.md\n",
        encoding="utf-8",
    )
    (repo_root / "prompts" / "claude-orchestrator.md").write_text(
        "# claude-orchestrator.md\n\nOrchestrator instructions.\n",
        encoding="utf-8",
    )
    settings = load_settings(repo_root, state_dir)

    database = Database.open(tmp_path / "orchestrator-ok-state.db")
    try:
        store = RolePackageStore(database)
        binder = SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )

        result = binder.bind_seat("cell-orchestrator-ok", 1, "demo", "orchestrator")

        assert result is not None
        snapshot = store.snapshot(result.content_hash)
        assert snapshot is not None
        payload = json.loads(snapshot.canonical_json)
        assert payload["instructions"] == (
            "# claude-orchestrator.md\n\nOrchestrator instructions.\n"
        )
        assert payload["role"] == "orchestrator"
        assert payload["goal"] == ""
    finally:
        database.close()


# ---------------------------------------------------------------------------
# Restart reconciliation: adopt_active_seats (INFRA-215, operator audit
# 83f0d202) -- every currently active seat was bound before this module's
# code was deployed, so it carries no snapshot or seat-generation binding
# at all until a reconciliation pass adopts it.
# ---------------------------------------------------------------------------


def test_adopt_active_seats_binds_development_cell_and_merger_skips_harness(
    binder: SeatPackageBinder,
    store: RolePackageStore,
    database: Database,
    settings: Settings,
    configured_repo: tuple[Path, Path],
) -> None:
    repo_root, _ = configured_repo
    _seed_active_cell(database, cell_id="cell-impl", lane_role="development")
    _seed_active_cell(database, cell_id="cell-harness", lane_role="harness")
    _seed_reviewer_channel(database, thread_id="thr-live")

    report = binder.adopt_active_seats(database)

    expected_implementer = resolve_snapshot(
        _expected_implementer_source(settings, repo_root)
    )
    expected_merger = resolve_snapshot(_expected_merger_source(settings, repo_root))

    assert set(report.adopted) == {
        ("cell-impl", 1, "implementer", expected_implementer.content_hash),
        ("thr-live", 1, "merger", expected_merger.content_hash),
    }
    assert report.already_bound == 0
    assert report.skipped == (
        ("cell-harness", 1, "harness lane has no role package"),
    )

    implementer_binding = store.bound("cell-impl", 1)
    assert implementer_binding is not None
    assert implementer_binding.content_hash == expected_implementer.content_hash

    merger_binding = store.bound("thr-live", 1)
    assert merger_binding is not None
    assert merger_binding.content_hash == expected_merger.content_hash

    # The harness lane never resolves to a bound generation at all.
    assert store.bound("cell-harness", 1) is None


def test_second_adopt_pass_is_idempotent(
    binder: SeatPackageBinder, database: Database
) -> None:
    _seed_active_cell(database, cell_id="cell-impl", lane_role="development")
    _seed_active_cell(database, cell_id="cell-harness", lane_role="harness")
    _seed_reviewer_channel(database, thread_id="thr-live")

    first = binder.adopt_active_seats(database)
    second = binder.adopt_active_seats(database)

    assert len(first.adopted) == 2
    assert second.adopted == ()
    assert second.already_bound == 2
    assert second.skipped == first.skipped == (
        ("cell-harness", 1, "harness lane has no role package"),
    )


def test_retired_worker_binding_is_ignored(
    binder: SeatPackageBinder, store: RolePackageStore, database: Database
) -> None:
    _seed_active_cell(
        database,
        cell_id="cell-retired",
        lane_role="development",
        binding_state="retired",
    )

    report = binder.adopt_active_seats(database)

    assert report.adopted == ()
    assert report.already_bound == 0
    assert report.skipped == ()
    assert store.bound("cell-retired", 1) is None


def test_preexisting_binding_is_left_untouched_and_counts_as_already_bound(
    binder: SeatPackageBinder, store: RolePackageStore, database: Database
) -> None:
    _seed_active_cell(database, cell_id="cell-pre", lane_role="development")
    pre_bound = binder.bind_seat("cell-pre", 1, "demo", "implementer")
    assert pre_bound is not None

    report = binder.adopt_active_seats(database)

    assert report.adopted == ()
    assert report.already_bound == 1
    assert report.skipped == ()
    # Untouched: the exact same binding (including its original
    # ``bound_at``) still reads back -- adoption never rewrites a row
    # that already exists.
    assert store.bound("cell-pre", 1) == pre_bound


def test_adopted_content_hash_matches_a_fresh_bind_seat_for_the_same_inputs(
    binder: SeatPackageBinder,
    database: Database,
    settings: Settings,
    tmp_path: Path,
) -> None:
    """Immutability check: adoption must reuse ``bind_seat`` verbatim,
    never a parallel reimplementation that could drift from it -- so the
    hash it adopts for a seat must equal what an entirely independent
    ``bind_seat`` call, on its own fresh database, computes for the same
    ``(seat_id, generation, project_key, role)`` inputs."""

    _seed_active_cell(database, cell_id="cell-check", lane_role="development")

    report = binder.adopt_active_seats(database)
    [entry] = [item for item in report.adopted if item[0] == "cell-check"]
    _, _, _, adopted_hash = entry

    fresh_database = Database.open(tmp_path / "fresh-bind-seat-state.db")
    try:
        fresh_binder = SeatPackageBinder(
            RolePackageStore(fresh_database),
            settings=settings,
            prompt_resolver=resolve_prompt_file,
        )
        fresh_result = fresh_binder.bind_seat("cell-check", 1, "demo", "implementer")
        assert fresh_result is not None
        assert fresh_result.content_hash == adopted_hash
    finally:
        fresh_database.close()


def test_bind_seat_carries_the_bindings_provider_into_the_snapshot(
    store: RolePackageStore, settings: Settings, tmp_path: Path
) -> None:
    """INFRA-215 Slice A: an orchestrator binding with ``provider: copilot``
    binds to a snapshot whose hash and binding payload carry that provider,
    and a provider-less binding keeps the provider-less hash."""

    from hermes_orchestrator.role_bindings import RoleBinding

    prompt = tmp_path / "orch.md"
    prompt.write_text("orchestrate\n", encoding="utf-8")

    def _resolver(name: str, *, repo_root: Path, state_dir: Path) -> Path:
        return prompt

    def _with(provider: str | None) -> Settings:
        binding = RoleBinding(
            role="orchestrator",
            runtime="hermes",
            model="gpt-5.6-sol",
            role_package="canary-orchestrator-v1",
            prompt_file="orch.md",
            provider=provider,
        )
        roles = settings.roles.model_copy(update={"orchestrator": binding})
        return settings.model_copy(update={"roles": roles})

    plain = SeatPackageBinder(
        store, settings=_with(None), prompt_resolver=_resolver
    ).bind_seat("orch-a", 1, "", "orchestrator")
    bound = SeatPackageBinder(
        store, settings=_with("copilot"), prompt_resolver=_resolver
    ).bind_seat("orch-b", 1, "", "orchestrator")
    assert plain is not None and bound is not None
    assert plain.content_hash != bound.content_hash
    snapshot = store.snapshot(bound.content_hash)
    assert snapshot is not None
    assert json.loads(snapshot.canonical_json)["binding"]["provider"] == "copilot"


def test_policy_change_never_mutates_a_bound_snapshot_and_rehashes_the_next_generation(
    store: RolePackageStore, settings: Settings, database: Database
) -> None:
    """INFRA-254 (restore-per-rehearsal fix): flipping the frozen throughput
    policy (rehearsal_database restore -> template-clone) leaves every
    already-bound generation on its original immutable snapshot -- the
    adoption sweep treats a bound generation as a read, and a direct rebind
    of the same generation to the new hash is refused loudly rather than
    rewriting history -- while a NEW generation binds to the new hash."""

    from hermes_orchestrator.role_packages import RolePackageConflict

    _seed_active_cell(database, cell_id="cell-x", project_key="demo")
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )
    first = binder.adopt_active_seats(database)
    assert [(a[0], a[1]) for a in first.adopted] == [("cell-x", 1)]
    original = store.bound("cell-x", 1).content_hash
    assert (
        json.loads(store.snapshot(original).canonical_json)["policy"][
            "rehearsal_database"
        ]
        == "restore"
    )

    flipped = settings.policy.throughput.model_copy(
        update={"rehearsal_database": "template-clone"}
    )
    changed = settings.model_copy(
        update={"policy": settings.policy.model_copy(update={"throughput": flipped})}
    )
    rebinder = SeatPackageBinder(
        store, settings=changed, prompt_resolver=resolve_prompt_file
    )
    # Adoption of an already-bound generation is a read: nothing rebinds.
    again = rebinder.adopt_active_seats(database)
    assert again.adopted == () and again.already_bound == 1
    assert store.bound("cell-x", 1).content_hash == original
    # A direct same-generation rebind to the new hash is refused loudly.
    with pytest.raises(RolePackageConflict):
        rebinder.bind_seat("cell-x", 1, "demo", "implementer")
    assert store.bound("cell-x", 1).content_hash == original
    # The next generation binds to the new immutable snapshot.
    successor = rebinder.bind_seat("cell-x", 2, "demo", "implementer")
    assert successor is not None
    assert successor.content_hash != original
    assert (
        json.loads(store.snapshot(successor.content_hash).canonical_json)[
            "policy"
        ]["rehearsal_database"]
        == "template-clone"
    )


# ---------------------------------------------------------------------------
# INFRA-295: preview_snapshot -- the exact snapshot bind_seat would bind,
# computed with no store or bind write.
# ---------------------------------------------------------------------------


def test_preview_snapshot_matches_what_bind_seat_then_binds(
    binder: SeatPackageBinder,
    store: RolePackageStore,
) -> None:
    previewed = binder.preview_snapshot("demo", "implementer")
    assert previewed is not None

    bound = binder.bind_seat("cell-1", 1, "demo", "implementer")
    assert bound is not None

    assert previewed.content_hash == bound.content_hash
    assert previewed == store.snapshot(bound.content_hash)


def test_preview_snapshot_stores_and_binds_nothing(
    binder: SeatPackageBinder,
    database: Database,
) -> None:
    previewed = binder.preview_snapshot("demo", "implementer")
    assert previewed is not None

    assert (
        database.execute("SELECT COUNT(*) FROM role_package_snapshots").fetchone()[0]
        == 0
    )
    assert (
        database.execute("SELECT COUNT(*) FROM seat_package_bindings").fetchone()[0]
        == 0
    )


def test_preview_snapshot_propagates_a_missing_prompt_file_unlike_bind_seat(
    binder: SeatPackageBinder,
    configured_repo: tuple[Path, Path],
    database: Database,
) -> None:
    """``preview_snapshot`` calls ``_resolve_snapshot`` directly, with
    none of ``bind_seat``'s broad ``except Exception`` backstop (that
    backstop exists because binding provenance metadata must never be
    the reason a seat fails to come up -- see ``bind_seat``'s
    docstring; a preflight composing a REPLACEMENT launch command has
    the opposite requirement: it must fail closed, not silently
    downgrade). So a missing prompt file -- one of the ``None`` cases
    ``bind_seat`` itself reports -- RAISES through ``preview_snapshot``
    instead of returning ``None``. Pinned here so this asymmetry from
    the docstring's own "the same cases bind_seat reports" claim can
    never silently drift further."""

    repo_root, _ = configured_repo
    (repo_root / "prompts" / "claude-lead.md").unlink()

    with pytest.raises(FileNotFoundError):
        binder.preview_snapshot("demo", "implementer")

    result = binder.bind_seat("cell-1", 1, "demo", "implementer")
    assert result is None
    assert (
        database.execute("SELECT COUNT(*) FROM role_package_snapshots").fetchone()[0]
        == 0
    )


# ---------------------------------------------------------------------------
# INFRA-304 (Sol correction f522683d, packet 1): the operative review
# contract is a packaged asset embedded into BOTH contract-bearing roles'
# resolved instructions, adopted only at a bounded transition.
# ---------------------------------------------------------------------------

PACKAGED_REVIEW_CONTRACT = (
    Path(__file__).parent.parent / "prompts" / REVIEW_CONTRACT_PROMPT_FILE
).read_text(encoding="utf-8")


def _ship_review_contract(repo_root: Path) -> None:
    """Put the real shipped asset where ``resolve_prompt_file`` finds it."""

    (repo_root / "prompts" / REVIEW_CONTRACT_PROMPT_FILE).write_text(
        PACKAGED_REVIEW_CONTRACT, encoding="utf-8"
    )


def _instructions(store: RolePackageStore, content_hash: str) -> str:
    snapshot = store.snapshot(content_hash)
    assert snapshot is not None
    return str(json.loads(snapshot.canonical_json)["instructions"])


def test_both_contract_bearing_roles_embed_the_packaged_review_contract(
    binder: SeatPackageBinder,
    store: RolePackageStore,
    configured_repo: tuple[Path, Path],
) -> None:
    """The one canonical contract reaches the Implementer's lead prompt and
    the Merger's prompt through the SAME existing package resolution -- no
    second delivery path, no relative link into a worker's checkout."""

    repo_root, _ = configured_repo
    _ship_review_contract(repo_root)

    implementer = binder.bind_seat("cell-embed", 1, "demo", "implementer")
    merger = binder.bind_seat("thr-embed", 1, "demo", "merger")
    assert implementer is not None and merger is not None

    for result, prompt_name in (
        (implementer, "claude-lead.md"),
        (merger, "codex-merger.md"),
    ):
        instructions = _instructions(store, result.content_hash)
        # The role prompt comes first, verbatim, then the contract.
        assert instructions.startswith(f"# {prompt_name}")
        assert REVIEW_CONTRACT_MARKER in instructions
        assert PACKAGED_REVIEW_CONTRACT.strip() in instructions


def test_the_orchestrator_package_never_embeds_the_review_contract(
    binder: SeatPackageBinder,
    store: RolePackageStore,
    configured_repo: tuple[Path, Path],
) -> None:
    """The orchestrator neither writes candidates nor reviews them, so the
    contract is not part of its operative role text -- and its package hash
    is therefore completely unaffected by shipping the asset."""

    repo_root, _ = configured_repo
    (repo_root / "prompts" / "hermes-orchestrator.md").write_text(
        "# hermes-orchestrator.md\n", encoding="utf-8"
    )
    before = binder.preview_snapshot("demo", "orchestrator")
    _ship_review_contract(repo_root)
    after = binder.preview_snapshot("demo", "orchestrator")

    assert before is not None and after is not None
    assert before.content_hash == after.content_hash
    assert REVIEW_CONTRACT_MARKER not in str(
        json.loads(after.canonical_json)["instructions"]
    )


def test_a_missing_contract_asset_resolves_the_role_prompt_alone(
    binder: SeatPackageBinder,
    store: RolePackageStore,
    configured_repo: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A deployment that never shipped the asset still provisions seats:
    instruction composition is never the reason a seat fails to come up,
    and the resolved instructions are byte-identical to the role prompt --
    exactly what they were before the asset existed. The skip is reported
    loudly rather than silently."""

    repo_root, _ = configured_repo
    assert not (repo_root / "prompts" / REVIEW_CONTRACT_PROMPT_FILE).exists()

    result = binder.bind_seat("cell-no-asset", 1, "demo", "implementer")

    assert result is not None
    assert _instructions(store, result.content_hash) == (
        repo_root / "prompts" / "claude-lead.md"
    ).read_text(encoding="utf-8")
    assert REVIEW_CONTRACT_PROMPT_FILE in capsys.readouterr().err


def test_an_already_embedded_contract_is_never_embedded_twice(
    binder: SeatPackageBinder,
    store: RolePackageStore,
    configured_repo: tuple[Path, Path],
) -> None:
    """Composition is idempotent: a role prompt that already carries the
    contract (an operator inlined it) resolves to the prompt alone, so the
    package hash stays a pure function of the two assets."""

    repo_root, _ = configured_repo
    _ship_review_contract(repo_root)
    inlined = f"# inlined-lead.md\n\n{PACKAGED_REVIEW_CONTRACT}"
    (repo_root / "prompts" / "claude-lead.md").write_text(inlined, encoding="utf-8")

    result = binder.bind_seat("cell-inlined", 1, "demo", "implementer")

    assert result is not None
    assert _instructions(store, result.content_hash) == inlined


def test_a_busy_seat_is_not_restarted_and_adopts_only_at_the_next_generation(
    binder: SeatPackageBinder,
    store: RolePackageStore,
    database: Database,
    configured_repo: tuple[Path, Path],
) -> None:
    """INFRA-304 required test 3 (Implementer half): an ACTIVE seat bound
    before the contract asset shipped keeps running its own frozen package.
    Nothing restarts it, nothing rebinds its generation, and the
    desired-versus-delivered difference is only REPORTED -- from fields
    that already exist -- until its next ordinary replacement/resume binds
    a new generation."""

    repo_root, _ = configured_repo
    _seed_active_cell(database, cell_id="cell-busy")

    # Provisioned before the asset shipped.
    generation_one = binder.bind_seat("cell-busy", 1, "demo", "implementer")
    assert generation_one is not None
    assert REVIEW_CONTRACT_MARKER not in _instructions(
        store, generation_one.content_hash
    )

    # The asset ships underneath the live seat.
    _ship_review_contract(repo_root)

    def _seat_rows() -> list[tuple[Any, ...]]:
        return [
            tuple(row)
            for row in database.execute(
                "SELECT worker_bindings.cell_id, worker_bindings.generation, "
                "worker_bindings.state, worker_bindings.session_id, "
                "project_cells.state, project_cells.updated_at "
                "FROM worker_bindings JOIN project_cells "
                "ON project_cells.cell_id = worker_bindings.cell_id"
            ).fetchall()
        ]

    before = _seat_rows()

    # The difference is visible, and it is a report -- nothing is written.
    state = binder.adoption_state("demo", "implementer", "cell-busy", 1)
    assert state.delivered_content_hash == generation_one.content_hash
    assert state.desired_content_hash is not None
    assert state.desired_content_hash != generation_one.content_hash
    assert state.adopted is False
    assert _seat_rows() == before
    assert store.bound("cell-busy", 1).content_hash == generation_one.content_hash

    # The ordinary reconciliation pass leaves the live generation exactly
    # as it is: already bound, never re-bound, never woken.
    report = binder.adopt_active_seats(database)
    assert report.adopted == ()
    assert report.already_bound == 1
    assert _seat_rows() == before
    assert store.bound("cell-busy", 1).content_hash == generation_one.content_hash

    # Silently changing the running generation's behavior is impossible:
    # the bounded-transition guard refuses it loudly.
    with pytest.raises(RolePackageConflict):
        binder.bind_seat("cell-busy", 1, "demo", "implementer")
    assert store.bound("cell-busy", 1).content_hash == generation_one.content_hash

    # Replacement/resume is the one transition that adopts.
    generation_two = binder.bind_seat("cell-busy", 2, "demo", "implementer")
    assert generation_two is not None
    assert generation_two.content_hash == state.desired_content_hash
    assert REVIEW_CONTRACT_MARKER in _instructions(
        store, generation_two.content_hash
    )
    adopted = binder.adoption_state("demo", "implementer", "cell-busy", 2)
    assert adopted.adopted is True
    # History stays append-only: generation 1 is still exactly what it was.
    assert store.bound("cell-busy", 1).content_hash == generation_one.content_hash


def test_adoption_state_reports_an_unbound_seat_without_writing(
    binder: SeatPackageBinder,
    store: RolePackageStore,
    configured_repo: tuple[Path, Path],
) -> None:
    """A legacy/unmanaged generation has no delivered package at all, and
    asking about it binds and stores nothing."""

    repo_root, _ = configured_repo
    _ship_review_contract(repo_root)

    state = binder.adoption_state("demo", "implementer", "cell-unbound", 7)

    assert state.delivered_content_hash is None
    assert state.desired_content_hash is not None
    assert state.adopted is False
    assert store.bound("cell-unbound", 7) is None
    assert store.snapshot(state.desired_content_hash) is None


# ---------------------------------------------------------------------------
# Safe-continuation adoption (INFRA-304, Sol correction ce7bed08)
# ---------------------------------------------------------------------------


def _adoption_events(database: Database) -> list[dict[str, Any]]:
    from hermes_orchestrator.seat_packages import SEAT_PACKAGE_ADOPTED_EVENT

    return [
        json.loads(str(row["payload_json"]))
        for row in database.execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "ORDER BY sequence",
            (SEAT_PACKAGE_ADOPTED_EVENT,),
        ).fetchall()
    ]


def test_a_running_seat_adopts_at_a_continuation_without_a_new_generation(
    binder: SeatPackageBinder,
    store: RolePackageStore,
    database: Database,
    configured_repo: tuple[Path, Path],
) -> None:
    """Normal success: the session's live seat adopts the newly resolved
    package as an appended successor. Its generation is not incremented,
    its worker binding is not rebound, and its own immutable launch
    binding is byte-identical afterwards."""

    repo_root, _ = configured_repo
    _seed_active_cell(database, cell_id="cell-busy")
    launched = binder.bind_seat("cell-busy", 1, "demo", "implementer")
    assert launched is not None
    assert REVIEW_CONTRACT_MARKER not in _instructions(store, launched.content_hash)

    _ship_review_contract(repo_root)
    desired = binder.preview_snapshot("demo", "implementer")
    assert desired is not None

    report = binder.adopt_session_at_continuation(database, "session-cell-busy")

    assert report is not None
    assert report.seat_id == "cell-busy"
    assert report.generation == 1
    assert report.adopted is True
    assert report.desired_content_hash == desired.content_hash
    assert report.delivered_content_hash == desired.content_hash
    assert report.launch_content_hash == launched.content_hash
    assert store.bound("cell-busy", 1) == launched
    assert store.operative("cell-busy", 1).content_hash == desired.content_hash
    assert REVIEW_CONTRACT_MARKER in _instructions(store, desired.content_hash)
    # The seat itself is untouched: same generation, same session, and the
    # next real generation's binding namespace is still free.
    assert database.scalar(
        "SELECT generation FROM worker_bindings WHERE cell_id = 'cell-busy' "
        "AND state = 'active'"
    ) == 1
    assert store.bound("cell-busy", 2) is None
    assert _adoption_events(database) == [
        {
            "project_key": "demo",
            "cell_id": "cell-busy",
            "session_id": "session-cell-busy",
            "generation": 1,
            "role": "implementer",
            "launch_package_hash": launched.content_hash,
            "desired_package_hash": desired.content_hash,
            "delivered_package_hash": desired.content_hash,
        }
    ]


def test_a_replayed_continuation_adopts_and_journals_nothing_new(
    binder: SeatPackageBinder,
    store: RolePackageStore,
    database: Database,
    configured_repo: tuple[Path, Path],
) -> None:
    """Duplicate or replay: a second continuation that resolves the same
    package appends no row and journals no second entry. A continuation
    on a seat that is ALREADY at the resolved package journals nothing at
    all."""

    repo_root, _ = configured_repo
    _seed_active_cell(database, cell_id="cell-busy")
    _ship_review_contract(repo_root)
    launched = binder.bind_seat("cell-busy", 1, "demo", "implementer")
    assert launched is not None

    # Already operating under exactly the resolved package.
    first = binder.adopt_session_at_continuation(database, "session-cell-busy")
    assert first is not None
    assert first.adopted is True
    assert store.continuation_history("cell-busy", 1) == []
    assert _adoption_events(database) == []

    # Now the resolved package genuinely moves.
    (repo_root / "prompts" / "claude-lead.md").write_text(
        "# lead v2\n\nWrite the brief from the contract.\n", encoding="utf-8"
    )
    moved = binder.adopt_session_at_continuation(database, "session-cell-busy")
    assert moved is not None
    assert moved.delivered_content_hash != launched.content_hash
    assert len(store.continuation_history("cell-busy", 1)) == 1
    assert len(_adoption_events(database)) == 1

    replayed = binder.adopt_session_at_continuation(database, "session-cell-busy")
    assert replayed == moved
    assert len(store.continuation_history("cell-busy", 1)) == 1
    assert len(_adoption_events(database)) == 1


def test_a_continuation_for_an_unresolvable_seat_is_inert(
    binder: SeatPackageBinder,
    store: RolePackageStore,
    database: Database,
    configured_repo: tuple[Path, Path],
) -> None:
    """Stale input / refusal behavior: a session bound to nothing, a
    retired worker generation, and a harness-lane cell each answer
    ``None`` with zero writes -- there is no seat a continuation could
    truthfully adopt for."""

    repo_root, _ = configured_repo
    _ship_review_contract(repo_root)

    assert binder.adopt_session_at_continuation(database, "session-nobody") is None

    _seed_cell(database, cell_id="cell-retired")
    _seed_worker_binding(database, cell_id="cell-retired", state="retired")
    assert (
        binder.adopt_session_at_continuation(database, "session-cell-retired") is None
    )

    _seed_active_cell(database, cell_id="cell-harness", lane_role="harness")
    assert (
        binder.adopt_session_at_continuation(database, "session-cell-harness") is None
    )

    assert store.continuation_history("cell-retired", 1) == []
    assert store.continuation_history("cell-harness", 1) == []
    assert _adoption_events(database) == []


def test_a_continuation_that_cannot_resolve_reports_and_writes_nothing(
    binder: SeatPackageBinder,
    store: RolePackageStore,
    database: Database,
    configured_repo: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Refusal behavior: an unreadable role prompt is logged and answered
    with a ``None`` desired hash -- never an exception, and never a
    write. A continuation must never be the reason a running seat's next
    turn fails."""

    repo_root, _ = configured_repo
    _ship_review_contract(repo_root)
    _seed_active_cell(database, cell_id="cell-busy")
    launched = binder.bind_seat("cell-busy", 1, "demo", "implementer")
    assert launched is not None

    (repo_root / "prompts" / "claude-lead.md").unlink()

    report = binder.adopt_session_at_continuation(database, "session-cell-busy")

    assert report is not None
    assert report.desired_content_hash is None
    assert report.adopted is False
    # The seat keeps operating under exactly what it was launched with.
    assert report.delivered_content_hash == launched.content_hash
    assert report.launch_content_hash == launched.content_hash
    assert store.continuation_history("cell-busy", 1) == []
    assert _adoption_events(database) == []
    assert "did not complete" in capsys.readouterr().err


def test_a_continuation_never_affects_another_seat_or_generation(
    binder: SeatPackageBinder,
    store: RolePackageStore,
    database: Database,
    configured_repo: tuple[Path, Path],
) -> None:
    """Competing mutation: two live seats continue independently -- one
    adoption is never visible as the other seat's operative package, and
    a later replacement generation still binds its own resolution
    freely."""

    repo_root, _ = configured_repo
    _seed_active_cell(database, cell_id="cell-a")
    # A second live development lane needs its own project: one project
    # owns exactly one active development cell at a time.
    _seed_active_cell(database, cell_id="cell-b", project_key="other")
    first = binder.bind_seat("cell-a", 1, "demo", "implementer")
    second = binder.bind_seat("cell-b", 1, "other", "implementer")
    assert first is not None and second is not None

    _ship_review_contract(repo_root)
    adopted = binder.adopt_session_at_continuation(database, "session-cell-a")
    assert adopted is not None and adopted.adopted is True

    assert store.operative("cell-b", 1).content_hash == second.content_hash
    assert (
        binder.adoption_state("demo", "implementer", "cell-b", 1).adopted is False
    )

    # The seat's own next generation is unobstructed: it binds exactly
    # what it resolves, with no conflict from the continuation lineage.
    replacement = binder.bind_seat("cell-a", 2, "demo", "implementer")
    assert replacement is not None
    assert replacement.content_hash == adopted.delivered_content_hash
    assert store.bound("cell-a", 1).content_hash == first.content_hash


# ---------------------------------------------------------------------------
# INFRA-395 (critiques I1/I5): a claude-code Coordinator generation freezes
# its launch pins -- ``profile`` and ``unattended`` -- into the hashed
# ``binding`` material. Every other snapshot is byte for byte unchanged.
# ---------------------------------------------------------------------------


def _orchestrator_topology_yaml(
    *, runtime: str, extra: str = "", model: str = "claude-fable-5"
) -> str:
    return (
        "version: 2\n"
        "templates:\n"
        "  orchestrator:\n"
        "    kind: orchestrator\n"
        "    purpose: Global portfolio orchestrator\n"
        f"    runtime: {runtime}\n"
        f"    model: {model}\n"
        f"{extra}"
        "    visible_panel: true\n"
        "    role_package: portfolio-orchestrator-v1\n"
        "    wake_route: orchestrator-surface\n"
        "  implementer:\n"
        "    kind: implementer\n"
        "    purpose: Implementer\n"
        "    runtime: claude-code\n"
        "    model: fable\n"
        "    visible_panel: true\n"
        "    role_package: project-implementer-v1\n"
        "    wake_route: channel\n"
        "  merger:\n"
        "    kind: merger\n"
        "    purpose: Merger\n"
        "    runtime: codex\n"
        "    model: gpt-5.6-sol\n"
        "    visible_panel: true\n"
        "    role_package: bounded-merger-v1\n"
        "    wake_route: none\n"
        "assignments:\n"
        "  - project: null\n"
        "    role: orchestrator\n"
        "    required: true\n"
        "    lane_role: orchestrator\n"
        "  - project: demo\n"
        "    role: implementer\n"
        "    required: true\n"
        "    lane_role: development\n"
        "  - project: demo\n"
        "    role: merger\n"
        "    required: true\n"
        "    lane_role: merger\n"
    )


def _orchestrator_settings(
    configured_repo: tuple[Path, Path], roles_yaml: str
) -> Settings:
    repo_root, state_dir = configured_repo
    (repo_root / "config" / "profiles.yaml").write_text(
        "profiles:\n"
        f"  - {{alias: max-a, config_dir: {repo_root / 'max-a'}}}\n"
        f"  - {{alias: max-b, config_dir: {repo_root / 'max-b'}}}\n",
        encoding="utf-8",
    )
    for name in ("hermes-orchestrator.md", "claude-coordinator.md"):
        (repo_root / "prompts" / name).write_text(f"# {name}\n", encoding="utf-8")
    (repo_root / "config" / "roles.yaml").write_text(roles_yaml, encoding="utf-8")
    settings = load_settings(repo_root, state_dir)
    assert settings.topology_error is None
    return settings


def _orchestrator_binding_payload(
    store: RolePackageStore, settings: Settings
) -> tuple[str, dict]:
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )
    snapshot = binder.preview_snapshot("", "orchestrator")
    assert snapshot is not None
    return snapshot.content_hash, json.loads(snapshot.canonical_json)["binding"]


def test_a_claude_code_orchestrator_snapshot_freezes_its_launch_pins(
    configured_repo: tuple[Path, Path], store: RolePackageStore
) -> None:
    settings = _orchestrator_settings(
        configured_repo,
        _orchestrator_topology_yaml(
            runtime="claude-code",
            extra="    profile: max-a\n    unattended: true\n",
        ),
    )

    _hash, binding = _orchestrator_binding_payload(store, settings)

    assert binding["runtime"] == "claude-code"
    assert (binding["profile"], binding["unattended"]) == ("max-a", True)


@pytest.mark.parametrize(
    "edited",
    [
        "    profile: max-b\n    unattended: true\n",
        "    profile: max-a\n",
    ],
    ids=["profile", "unattended"],
)
def test_a_launch_pin_edit_changes_the_desired_content_hash(
    configured_repo: tuple[Path, Path], store: RolePackageStore, edited: str
) -> None:
    """Critique I5: what ``adopt-binding`` and ``binding_drift`` compare
    is this hash, so a ``profile`` or ``unattended`` edit is visible."""

    original, _ = _orchestrator_binding_payload(
        store,
        _orchestrator_settings(
            configured_repo,
            _orchestrator_topology_yaml(
                runtime="claude-code",
                extra="    profile: max-a\n    unattended: true\n",
            ),
        ),
    )
    changed, _ = _orchestrator_binding_payload(
        store,
        _orchestrator_settings(
            configured_repo,
            _orchestrator_topology_yaml(runtime="claude-code", extra=edited),
        ),
    )

    assert changed != original


def test_a_hermes_orchestrator_snapshot_is_byte_for_byte_unchanged(
    configured_repo: tuple[Path, Path], store: RolePackageStore
) -> None:
    """The live hermes Coordinator's content hash must not move when
    this code deploys -- otherwise ``adopt-binding`` would report drift
    against an untouched topology. Even a hermes template that declares
    ``profile`` pins nothing."""

    plain_hash, plain = _orchestrator_binding_payload(
        store,
        _orchestrator_settings(
            configured_repo,
            _orchestrator_topology_yaml(runtime="hermes", model="gpt-5.6-sol"),
        ),
    )
    declared_hash, declared = _orchestrator_binding_payload(
        store,
        _orchestrator_settings(
            configured_repo,
            _orchestrator_topology_yaml(
                runtime="hermes", model="gpt-5.6-sol", extra="    profile: max-a\n"
            ),
        ),
    )

    assert set(plain) == {"runtime", "model", "capabilities", "max_slices"}
    assert declared == plain
    assert declared_hash == plain_hash
