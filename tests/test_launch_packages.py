"""Materialize a bound role-package snapshot into a launch-ready command
input (INFRA-215, role-packages plan Task 3).

``LaunchPackageMaterializer`` is the launch-consumption seam between the
immutable, content-addressed package store (``role_packages.py``, Task 1)
and seat-provisioning binder (``seat_packages.py``, Task 2) and the
command grammar (``cmux_surfaces.classic_resume_command`` /
``classic_channel_command``) that finally hands a provider its exact
instructions and model.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path

import pytest

from hermes_orchestrator.config import Settings, load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.launch_packages import (
    MODEL_PATTERN,
    LaunchPackageError,
    LaunchPackageMaterializer,
    render_instructions_document,
)
from hermes_orchestrator.role_packages import (
    RolePackageSource,
    RolePackageStore,
    resolve_snapshot,
)
from hermes_orchestrator.runtime import resolve_prompt_file
from hermes_orchestrator.seat_packages import (
    TEMPLATE_UNRESOLVED,
    ReplacementTemplateRefused,
    SeatPackageBinder,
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


@pytest.fixture
def materializer(
    store: RolePackageStore, settings: Settings
) -> LaunchPackageMaterializer:
    return LaunchPackageMaterializer(store, root=settings.state_dir / "packages")


# ---------------------------------------------------------------------------
# Resolution: a bound implementer generation materializes to a LaunchPackage
# ---------------------------------------------------------------------------


def test_for_seat_materializes_the_bound_instructions_and_model(
    binder: SeatPackageBinder,
    materializer: LaunchPackageMaterializer,
    settings: Settings,
) -> None:
    bound = binder.bind_seat("cell-1", 1, "demo", "implementer")
    assert bound is not None

    package = materializer.for_seat("cell-1", 1)

    assert package.content_hash == bound.content_hash
    assert package.role == "implementer"
    assert package.runtime == "claude-code"
    assert package.model == "fable"
    expected_path = (
        settings.state_dir / "packages" / bound.content_hash / "instructions.md"
    )
    assert package.instructions_path == expected_path
    prompt_text = (settings.repo_root / "prompts" / "claude-lead.md").read_text(
        encoding="utf-8"
    )
    # The rendered document is the exact instructions text PLUS a
    # deterministic section carrying the goal and ordered required/
    # optional skills -- an unconfigured implementer binding renders
    # empty sections, but they are still present, byte-exact.
    expected_document = render_instructions_document(
        prompt_text, goal="", required_skills=(), optional_skills=()
    )
    assert package.instructions_path.read_text(encoding="utf-8") == expected_document
    assert prompt_text in expected_document
    assert "(none configured)" in expected_document


def test_configured_goal_and_ordered_skills_render_into_the_document(
    configured_repo: tuple[Path, Path], database: Database
) -> None:
    """The rendered document is what a classic seat's system prompt is
    actually extended with -- so a configured goal and ordered skill
    manifest must appear in it verbatim and in their exact bound order,
    not merely as metadata on the resolved :class:`LaunchPackage`.
    """

    repo_root, state_dir = configured_repo
    (repo_root / "config" / "roles.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    implementer:\n"
        "      required_skills: [superpowers:testing, superpowers:git]\n"
        "      optional_skills: [superpowers:refactor]\n"
        "      goal: ship the demo slice\n",
        encoding="utf-8",
    )
    settings = load_settings(repo_root, state_dir)
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )
    materializer = LaunchPackageMaterializer(
        store, root=settings.state_dir / "packages"
    )

    bound = binder.bind_seat("cell-goal", 1, "demo", "implementer")
    assert bound is not None

    package = materializer.for_seat("cell-goal", 1)

    assert package.goal == "ship the demo slice"
    assert package.required_skills == (
        "superpowers:testing",
        "superpowers:git",
    )
    assert package.optional_skills == ("superpowers:refactor",)
    assert package.capabilities == (
        "structured-control",
        "subagents",
        "interactive-visibility",
        "git-write",
        # INFRA-393 Slice 3: claude-code's adapter capabilities are a
        # per-RUNTIME fact (not per-role) and now also declare "merge"
        # -- the Claude merger role is rolled out on this runtime too.
        "merge",
    )

    document = package.instructions_path.read_text(encoding="utf-8")
    prompt_text = (settings.repo_root / "prompts" / "claude-lead.md").read_text(
        encoding="utf-8"
    )
    assert document == render_instructions_document(
        prompt_text,
        goal="ship the demo slice",
        required_skills=("superpowers:testing", "superpowers:git"),
        optional_skills=("superpowers:refactor",),
    )
    # Ordered, not merely present: skill 1 precedes skill 2 in the
    # rendered text exactly as bound.
    assert document.index("1. superpowers:testing") < document.index(
        "2. superpowers:git"
    )
    assert "ship the demo slice" in document
    assert "1. superpowers:refactor" in document


def test_render_instructions_document_is_a_pure_deterministic_function() -> None:
    first = render_instructions_document(
        "# instructions\n",
        goal="g",
        required_skills=("a", "b"),
        optional_skills=("c",),
    )
    second = render_instructions_document(
        "# instructions\n",
        goal="g",
        required_skills=("a", "b"),
        optional_skills=("c",),
    )
    reordered = render_instructions_document(
        "# instructions\n",
        goal="g",
        required_skills=("b", "a"),
        optional_skills=("c",),
    )

    assert first == second
    assert first != reordered
    assert "# instructions" in first
    assert "## Goal" in first and "g" in first
    assert "1. a" in first and "2. b" in first


def test_orchestrator_package_resolves_the_hermes_runtime(
    configured_repo: tuple[Path, Path],
    database: Database,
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
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )
    materializer = LaunchPackageMaterializer(
        store, root=settings.state_dir / "packages"
    )

    bound = binder.bind_seat("orchestrator", 1, "", "orchestrator")
    assert bound is not None

    package = materializer.for_seat("orchestrator", 1)

    assert package.role == "orchestrator"
    assert package.runtime == "hermes"
    assert package.model == "gpt-5.6-sol"
    assert package.provider is None
    expected_document = render_instructions_document(
        "# claude-orchestrator.md\n\nOrchestrator instructions.\n",
        goal="",
        required_skills=(),
        optional_skills=(),
    )
    assert package.instructions_path.read_text(encoding="utf-8") == expected_document
    # A hermes-runtime package additionally materializes the SAME
    # document under AGENTS.md -- the installed Hermes Agent CLI's
    # documented, supported instructions mechanism (auto-injected from
    # the session's working directory; there is no chat-level
    # system-prompt flag).
    assert package.agents_path is not None
    assert package.agents_path.parent == package.instructions_path.parent
    assert package.agents_path.name == "AGENTS.md"
    assert package.agents_path.read_text(encoding="utf-8") == expected_document


def test_implementer_package_has_no_agents_md(
    binder: SeatPackageBinder, materializer: LaunchPackageMaterializer
) -> None:
    """Only a hermes-runtime package materializes AGENTS.md -- a
    claude-code package has no use for it and gets none."""

    binder.bind_seat("cell-1", 1, "demo", "implementer")
    package = materializer.for_seat("cell-1", 1)
    assert package.runtime == "claude-code"
    assert package.agents_path is None


def test_provider_surfaces_when_the_binding_declares_one(
    store: RolePackageStore, materializer: LaunchPackageMaterializer
) -> None:
    """No role input schema exposes a ``provider`` field yet (defense
    in depth, forward-compatible): constructed directly through the
    same real ``RolePackageSource``/``resolve_snapshot`` Task 1
    provides, bypassing only the upstream binding-construction schema,
    to prove this launch boundary surfaces one when the binding data
    itself carries one.
    """

    source = RolePackageSource(
        package_id="portfolio-orchestrator-v1",
        role="orchestrator",
        instructions="# hermes orchestrator\n",
        required_skills=(),
        optional_skills=(),
        goal="",
        policy={},
        binding={
            "runtime": "hermes",
            "model": "gpt-5.6-sol",
            "provider": "openrouter",
            "capabilities": ["structured-control"],
        },
    )
    snapshot = resolve_snapshot(source)
    store.store(snapshot)
    store.bind("orchestrator", 1, snapshot)

    package = materializer.for_seat("orchestrator", 1)
    assert package.provider == "openrouter"


def test_role_binding_provider_flows_through_snapshot_and_pane_command(
    store: RolePackageStore, materializer: LaunchPackageMaterializer
) -> None:
    """End-to-end (INFRA-215 Slice A, alternate-provider canary):
    ``role_bindings.RoleBinding.provider`` -> a ``RolePackageSource``
    built the way ``seat_packages.SeatPackageBinder.bind_seat`` will
    build one once it passes ``provider=binding.provider`` (see the
    caveat on ``RolePackageSource.provider``) -> ``resolve_snapshot`` ->
    this materializer -> ``orchestrator_workspace.hermes_pane_command``
    actually emitting ``--provider copilot`` on the composed command
    line. Proves the whole pipeline this slice wires, not just one seam
    of it.
    """

    from hermes_orchestrator.orchestrator_workspace import hermes_pane_command
    from hermes_orchestrator.role_bindings import RoleBinding

    binding = RoleBinding(
        role="orchestrator",
        runtime="hermes",
        model="gpt-5.6-sol",
        role_package="portfolio-orchestrator-v1",
        provider="copilot",
    )

    source = RolePackageSource(
        package_id=binding.role_package,
        role=binding.role,
        instructions="# hermes orchestrator\n",
        required_skills=binding.required_skills,
        optional_skills=binding.optional_skills,
        goal=binding.goal or "",
        policy={},
        binding={
            "runtime": binding.runtime,
            "model": binding.model,
            "capabilities": list(binding.capabilities),
            "max_slices": binding.max_slices,
        },
        provider=binding.provider,
    )
    snapshot = resolve_snapshot(source)
    store.store(snapshot)
    store.bind("orchestrator-canary", 1, snapshot)

    package = materializer.for_seat("orchestrator-canary", 1)
    assert package.provider == "copilot"
    assert package.runtime == "hermes"

    command = hermes_pane_command("orch", package=package)
    assert "--provider copilot" in command


# ---------------------------------------------------------------------------
# Installed Hermes Agent loader compatibility (real, read-only import) --
# argv and materialized bytes alone do not prove the immutable
# instructions/goal/ordered skills reach the provider's system prompt
# intact: the installed loader (agent/prompt_builder.py) merges/truncates
# context files and can, in the wrong directory shape, silently drop or
# cut them. These tests exercise the REAL installed loader function
# (``build_context_files_prompt``, its module-level, no-leading-
# underscore entry point for turning a working directory into the
# "Project Context" section of the system prompt) against a materialized
# package, and skip cleanly if the installed checkout is unavailable on
# this machine.
# ---------------------------------------------------------------------------


def _load_installed_hermes_prompt_builder():
    hermes_agent_root = Path("/Users/josystem/.hermes/hermes-agent")
    if not hermes_agent_root.is_dir():
        pytest.skip("installed Hermes Agent checkout not found")
    import sys

    inserted = str(hermes_agent_root) not in sys.path
    if inserted:
        sys.path.insert(0, str(hermes_agent_root))
    try:
        from agent import prompt_builder  # type: ignore[import-not-found]

        return prompt_builder
    except Exception as error:  # pragma: no cover -- environment dependent
        pytest.skip(f"installed Hermes Agent prompt_builder unavailable: {error}")


def test_real_installed_hermes_loader_receives_the_bound_document_intact_and_ordered(
    configured_repo: tuple[Path, Path], database: Database
) -> None:
    """The installed Hermes Agent's own context-file loader --
    ``build_context_files_prompt`` -- is what actually turns
    ``--in <dir>`` into "Project Context" text inside the system
    prompt. Pointed at a real materialized package directory, its
    output must carry the exact instructions, the ordered required
    skills, the ordered optional skills, and the goal -- not just the
    bytes on disk or the argv naming the directory.
    """

    prompt_builder = _load_installed_hermes_prompt_builder()

    repo_root, state_dir = configured_repo
    (repo_root / "config" / "roles.yaml").write_text(
        "orchestrator:\n"
        "  prompt_file: claude-orchestrator.md\n"
        "  required_skills: [superpowers:testing, superpowers:git]\n"
        "  optional_skills: [superpowers:refactor]\n"
        "  goal: keep the fleet healthy\n",
        encoding="utf-8",
    )
    (repo_root / "prompts" / "claude-orchestrator.md").write_text(
        "# claude-orchestrator.md\n\nOrchestrator instructions.\n",
        encoding="utf-8",
    )
    settings = load_settings(repo_root, state_dir)
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )
    bound = binder.bind_seat("orchestrator", 1, "", "orchestrator")
    assert bound is not None
    materializer = LaunchPackageMaterializer(
        store, root=settings.state_dir / "packages"
    )
    package = materializer.for_seat("orchestrator", 1)
    assert package.agents_path is not None

    prompt = prompt_builder.build_context_files_prompt(
        cwd=str(package.agents_path.parent),
        skip_soul=True,
        allow_install_tree_fallback=True,
    )

    assert "Orchestrator instructions." in prompt
    assert "keep the fleet healthy" in prompt
    assert "superpowers:refactor" in prompt
    assert prompt.index("superpowers:testing") < prompt.index("superpowers:git")
    assert prompt.index("superpowers:git") < prompt.index("superpowers:refactor")


def test_real_installed_hermes_loader_confirms_the_shadowing_precondition(
    tmp_path: Path,
) -> None:
    """Proves the concern :func:`_context_shadow` refuses on is real:
    the SAME installed loader, pointed at a package directory nested
    under a git repository whose root carries its own large
    ``AGENTS.md``, silently drops the head of our own document once
    the merged, re-truncated budget is exceeded -- and our own
    ``_context_shadow`` detects exactly this shape.
    """

    prompt_builder = _load_installed_hermes_prompt_builder()
    from hermes_orchestrator.launch_packages import _context_shadow

    shadow_root = tmp_path / "shadow-repo"
    (shadow_root / ".git").mkdir(parents=True)
    (shadow_root / "AGENTS.md").write_text("R" * 18000, encoding="utf-8")
    package_dir = shadow_root / "packages" / "abc123"
    package_dir.mkdir(parents=True)
    document = "START_MARKER\n\n" + ("x" * 6000) + "\n\nGOAL_MARKER\n"
    (package_dir / "AGENTS.md").write_text(document, encoding="utf-8")

    prompt = prompt_builder.build_context_files_prompt(
        cwd=str(package_dir), skip_soul=True, allow_install_tree_fallback=True
    )

    # The real risk this materializer refuses on: our own content's
    # head is silently cut once merged with the ancestor's.
    assert "START_MARKER" not in prompt
    assert "GOAL_MARKER" in prompt
    assert _context_shadow(package_dir) == shadow_root


# ---------------------------------------------------------------------------
# Context shadowing and truncation: fail closed, nothing materialized
# ---------------------------------------------------------------------------


def _bind_orchestrator_with_instructions(
    configured_repo: tuple[Path, Path],
    database: Database,
    instructions: str,
) -> tuple[Settings, RolePackageStore]:
    repo_root, state_dir = configured_repo
    (repo_root / "config" / "roles.yaml").write_text(
        "orchestrator:\n  prompt_file: claude-orchestrator.md\n",
        encoding="utf-8",
    )
    (repo_root / "prompts" / "claude-orchestrator.md").write_text(
        instructions, encoding="utf-8"
    )
    settings = load_settings(repo_root, state_dir)
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )
    bound = binder.bind_seat("orchestrator", 1, "", "orchestrator")
    assert bound is not None
    return settings, store


@pytest.mark.parametrize(
    "shadowing_name", ["AGENTS.md", "AGENTS.override.md", ".hermes.md"]
)
def test_context_shadowed_by_ancestor_refuses_closed_with_no_mutation(
    configured_repo: tuple[Path, Path],
    database: Database,
    tmp_path: Path,
    shadowing_name: str,
) -> None:
    instructions = "# claude-orchestrator.md\n\nOrchestrator instructions.\n"
    _settings, store = _bind_orchestrator_with_instructions(
        configured_repo, database, instructions
    )
    shadow_root = tmp_path / f"shadow-{shadowing_name}"
    (shadow_root / "packages").mkdir(parents=True)
    (shadow_root / ".git").mkdir()
    (shadow_root / shadowing_name).write_text("shadow content\n", encoding="utf-8")

    materializer = LaunchPackageMaterializer(store, root=shadow_root / "packages")

    with pytest.raises(LaunchPackageError) as excinfo:
        materializer.for_seat("orchestrator", 1)
    assert excinfo.value.reason == "orchestrator_context_shadowed"
    assert list((shadow_root / "packages").rglob("*")) == []


def test_context_not_shadowed_by_an_unrelated_ancestor_git_repo(
    configured_repo: tuple[Path, Path],
    database: Database,
    tmp_path: Path,
) -> None:
    """A git root above the package directory is not, by itself, a
    shadow -- only an ancestor that actually carries one of the
    loader's own discovered filenames is (verified above against the
    real loader)."""

    instructions = "# claude-orchestrator.md\n\nOrchestrator instructions.\n"
    _settings, store = _bind_orchestrator_with_instructions(
        configured_repo, database, instructions
    )
    unrelated_root = tmp_path / "unrelated-repo"
    (unrelated_root / "packages").mkdir(parents=True)
    (unrelated_root / ".git").mkdir()

    materializer = LaunchPackageMaterializer(store, root=unrelated_root / "packages")

    package = materializer.for_seat("orchestrator", 1)
    assert package.agents_path is not None
    assert package.agents_path.is_file()


@pytest.mark.parametrize(
    "loader_visible_name",
    [
        ".hermes.md",
        "HERMES.md",
        "AGENTS.override.md",
        "agents.md",
        "CLAUDE.md",
        "claude.md",
        ".cursorrules",
    ],
)
def test_own_directory_shadow_refuses_each_loader_visible_filename(
    configured_repo: tuple[Path, Path],
    database: Database,
    loader_visible_name: str,
) -> None:
    """Real-loader regression: every filename the installed loader can
    read from a SINGLE directory -- enumerated from
    ``build_context_files_prompt`` and every ``_load_*`` helper in the
    installed ``agent/prompt_builder.py`` (``.hermes.md``/``HERMES.md``,
    ``AGENTS.override.md``/``agents.md``, ``CLAUDE.md``/``claude.md``,
    ``.cursorrules``) -- found in the package directory itself refuses
    ``orchestrator_context_shadowed`` BEFORE this materializer ever
    writes into that directory, regardless of git-repo membership (an
    isolated, non-git package directory is still exactly the loader's
    own single-directory chain). The shadowing file is seeded into the
    not-yet-materialized directory (rather than added alongside an
    already-written ``AGENTS.md``) so this test's outcome never depends
    on this filesystem's case sensitivity -- ``agents.md`` and
    ``AGENTS.md`` address the identical path on this environment's
    default case-insensitive filesystem, so seeding it FIRST is the
    only way to observe it as a distinct pre-existing entry rather
    than an overwrite of our own file.
    """

    _load_installed_hermes_prompt_builder()  # skip if unavailable

    instructions = "# claude-orchestrator.md\n\nOrchestrator instructions.\n"
    settings, store = _bind_orchestrator_with_instructions(
        configured_repo, database, instructions
    )
    bound = store.bound("orchestrator", 1)
    assert bound is not None
    directory = settings.state_dir / "packages" / bound.content_hash
    directory.mkdir(parents=True)
    (directory / loader_visible_name).write_text(
        "SHADOW_MARKER\n", encoding="utf-8"
    )

    materializer = LaunchPackageMaterializer(
        store, root=settings.state_dir / "packages"
    )

    with pytest.raises(LaunchPackageError) as excinfo:
        materializer.for_seat("orchestrator", 1)
    assert excinfo.value.reason == "orchestrator_context_shadowed"
    # Fail closed: this materializer never wrote its own files into a
    # directory it determined was shadowed.
    assert not (directory / "instructions.md").exists()


def test_own_directory_shadow_clears_once_the_offending_file_is_removed(
    configured_repo: tuple[Path, Path], database: Database
) -> None:
    """The verified ``AGENTS.md`` alone -- with the shadowing file
    removed again -- materializes and passes cleanly; the refusal
    tracks the directory's actual current contents, not a sticky
    verdict."""

    _load_installed_hermes_prompt_builder()  # skip if unavailable

    instructions = "# claude-orchestrator.md\n\nOrchestrator instructions.\n"
    settings, store = _bind_orchestrator_with_instructions(
        configured_repo, database, instructions
    )
    bound = store.bound("orchestrator", 1)
    assert bound is not None
    directory = settings.state_dir / "packages" / bound.content_hash
    directory.mkdir(parents=True)
    offender = directory / "AGENTS.override.md"
    offender.write_text("SHADOW_MARKER\n", encoding="utf-8")

    materializer = LaunchPackageMaterializer(
        store, root=settings.state_dir / "packages"
    )
    with pytest.raises(LaunchPackageError) as excinfo:
        materializer.for_seat("orchestrator", 1)
    assert excinfo.value.reason == "orchestrator_context_shadowed"

    offender.unlink()
    package = materializer.for_seat("orchestrator", 1)
    assert package.agents_path is not None
    assert package.agents_path.read_text(encoding="utf-8") == (
        render_instructions_document(
            instructions, goal="", required_skills=(), optional_skills=()
        )
    )


def test_real_installed_hermes_loader_confirms_own_directory_precedence(
    configured_repo: tuple[Path, Path], database: Database
) -> None:
    """Confirms, against the real installed loader, that at least one
    representative name from each of its own precedence tiers
    (``.hermes.md`` short-circuits everything; ``AGENTS.override.md``
    wins over ``AGENTS.md`` within one directory) actually changes what
    reaches the provider when placed alongside our verified
    ``AGENTS.md`` -- justifying why :func:`_own_directory_shadow`
    refuses on presence alone rather than trying to reason about
    whether a given co-resident file is currently "dormant"."""

    prompt_builder = _load_installed_hermes_prompt_builder()

    instructions = "# claude-orchestrator.md\n\nORIGINAL_MARKER instructions.\n"
    settings, store = _bind_orchestrator_with_instructions(
        configured_repo, database, instructions
    )
    materializer = LaunchPackageMaterializer(
        store, root=settings.state_dir / "packages"
    )
    package = materializer.for_seat("orchestrator", 1)
    directory = package.agents_path.parent

    baseline = prompt_builder.build_context_files_prompt(
        cwd=str(directory), skip_soul=True, allow_install_tree_fallback=True
    )
    assert "ORIGINAL_MARKER" in baseline

    (directory / ".hermes.md").write_text(
        "HERMES_MD_MARKER\n", encoding="utf-8"
    )
    shadowed = prompt_builder.build_context_files_prompt(
        cwd=str(directory), skip_soul=True, allow_install_tree_fallback=True
    )
    assert "HERMES_MD_MARKER" in shadowed
    assert "ORIGINAL_MARKER" not in shadowed
    (directory / ".hermes.md").unlink()

    (directory / "AGENTS.override.md").write_text(
        "OVERRIDE_MARKER\n", encoding="utf-8"
    )
    overridden = prompt_builder.build_context_files_prompt(
        cwd=str(directory), skip_soul=True, allow_install_tree_fallback=True
    )
    assert "OVERRIDE_MARKER" in overridden
    assert "ORIGINAL_MARKER" not in overridden


def test_context_truncated_by_oversized_document_refuses_closed_with_no_mutation(
    configured_repo: tuple[Path, Path],
    database: Database,
) -> None:
    settings, store = _bind_orchestrator_with_instructions(
        configured_repo, database, "# huge\n\n" + ("x" * 25_000) + "\n"
    )
    materializer = LaunchPackageMaterializer(
        store, root=settings.state_dir / "packages"
    )

    with pytest.raises(LaunchPackageError) as excinfo:
        materializer.for_seat("orchestrator", 1)
    assert excinfo.value.reason == "orchestrator_context_truncated"
    assert list((settings.state_dir / "packages").rglob("*")) == []


# ---------------------------------------------------------------------------
# Write-once materialization and tamper refusal
# ---------------------------------------------------------------------------


def test_for_seat_is_write_once_and_reuses_the_same_file(
    binder: SeatPackageBinder, materializer: LaunchPackageMaterializer
) -> None:
    binder.bind_seat("cell-1", 1, "demo", "implementer")

    first = materializer.for_seat("cell-1", 1)
    written_at = first.instructions_path.stat().st_mtime_ns
    original_bytes = first.instructions_path.read_bytes()

    second = materializer.for_seat("cell-1", 1)

    assert second.instructions_path == first.instructions_path
    assert second.instructions_path.stat().st_mtime_ns == written_at
    assert second.instructions_path.read_bytes() == original_bytes


def test_tampered_materialized_file_is_refused(
    binder: SeatPackageBinder, materializer: LaunchPackageMaterializer
) -> None:
    binder.bind_seat("cell-1", 1, "demo", "implementer")
    first = materializer.for_seat("cell-1", 1)

    first.instructions_path.write_text("tampered content", encoding="utf-8")

    with pytest.raises(LaunchPackageError) as excinfo:
        materializer.for_seat("cell-1", 1)
    assert excinfo.value.reason == "materialized_package_tampered"


# ---------------------------------------------------------------------------
# Failure reasons
# ---------------------------------------------------------------------------


def test_unbound_seat_raises_seat_unbound(
    materializer: LaunchPackageMaterializer,
) -> None:
    with pytest.raises(LaunchPackageError) as excinfo:
        materializer.for_seat("cell-never-bound", 1)
    assert excinfo.value.reason == "seat_unbound"


def test_missing_snapshot_raises_snapshot_missing(
    database: Database, materializer: LaunchPackageMaterializer
) -> None:
    """A durable-state inconsistency that should never happen in
    practice: a ``seat_package_bindings`` row referencing a content hash
    with no snapshot row. ``RolePackageStore.bind`` always stores the
    snapshot first (same transaction), so this is constructed directly,
    with the schema's foreign key toggled off just for this one insert
    -- SQLite requires that outside any transaction to take effect.
    """

    connection = database._connection
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        with database.transaction() as txn:
            txn.execute(
                "INSERT INTO seat_package_bindings("
                "seat_id, generation, content_hash, bound_at"
                ") VALUES (?, ?, ?, ?)",
                ("cell-orphan", 1, "0" * 64, "2026-01-01T00:00:00+00:00"),
            )
    finally:
        connection.execute("PRAGMA foreign_keys = ON")

    with pytest.raises(LaunchPackageError) as excinfo:
        materializer.for_seat("cell-orphan", 1)
    assert excinfo.value.reason == "snapshot_missing"


def test_tampered_canonical_json_refuses_for_an_implementer_seat(
    binder: SeatPackageBinder,
    materializer: LaunchPackageMaterializer,
    database: Database,
    settings: Settings,
) -> None:
    """INFRA-215 integrity fix (mirrors
    ``CodexMerger._resolve_bound_contract``): a
    ``role_package_snapshots.canonical_json`` value tampered in place --
    its own ``content_hash`` primary-key column left untouched -- must
    refuse with ``snapshot_hash_mismatch``, never silently materialize
    and launch the changed model/instructions under the OLD trusted
    identity. Refuses with NO materialized file at all."""

    bound = binder.bind_seat("cell-1", 1, "demo", "implementer")
    assert bound is not None

    with database.transaction() as connection:
        connection.execute(
            "UPDATE role_package_snapshots SET canonical_json = "
            "'{\"schema\": 1, \"role\": \"implementer\", "
            "\"instructions\": \"tampered\", \"binding\": "
            "{\"runtime\": \"claude-code\", \"model\": \"tampered-model\"}}'"
        )

    with pytest.raises(LaunchPackageError) as excinfo:
        materializer.for_seat("cell-1", 1)
    assert excinfo.value.reason == "snapshot_hash_mismatch"

    # No materialized file was ever written for this (or any) hash.
    packages_root = settings.state_dir / "packages"
    assert not packages_root.exists() or not any(packages_root.iterdir())


def test_tampered_canonical_json_refuses_for_the_orchestrator_seat(
    configured_repo: tuple[Path, Path],
    database: Database,
) -> None:
    """The same integrity check, for the orchestrator seat -- proving
    it is not an implementer-only defense."""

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
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )
    materializer = LaunchPackageMaterializer(
        store, root=settings.state_dir / "packages"
    )

    bound = binder.bind_seat("orchestrator", 1, "", "orchestrator")
    assert bound is not None

    with database.transaction() as connection:
        connection.execute(
            "UPDATE role_package_snapshots SET canonical_json = "
            "'{\"schema\": 1, \"role\": \"orchestrator\", "
            "\"instructions\": \"tampered\", \"binding\": "
            "{\"runtime\": \"hermes\", \"model\": \"tampered-model\"}}'"
        )

    with pytest.raises(LaunchPackageError) as excinfo:
        materializer.for_seat("orchestrator", 1)
    assert excinfo.value.reason == "snapshot_hash_mismatch"

    packages_root = settings.state_dir / "packages"
    assert not packages_root.exists() or not any(packages_root.iterdir())


def test_malformed_and_hash_invalid_snapshot_fails_as_hash_mismatch_before_parsing(
    binder: SeatPackageBinder,
    materializer: LaunchPackageMaterializer,
    database: Database,
    settings: Settings,
) -> None:
    """INFRA-215 ordering fix: the sha256 recompute-and-compare runs
    BEFORE ``canonical_json`` is ever parsed as JSON. A payload that is
    BOTH malformed AND hash-invalid -- the overwhelmingly common
    shape any tampering produces, since changing the bytes at all
    changes their sha256 -- must fail as ``snapshot_hash_mismatch``,
    never reaching (or leaking through) JSON parsing to report
    ``snapshot_unparseable`` instead. No materialized file either."""

    bound = binder.bind_seat("cell-1", 1, "demo", "implementer")
    assert bound is not None

    with database.transaction() as connection:
        connection.execute(
            "UPDATE role_package_snapshots SET canonical_json = 'not json'"
        )

    with pytest.raises(LaunchPackageError) as excinfo:
        materializer.for_seat("cell-1", 1)
    assert excinfo.value.reason == "snapshot_hash_mismatch"

    packages_root = settings.state_dir / "packages"
    assert not packages_root.exists() or not any(packages_root.iterdir())


def test_malformed_but_hash_valid_snapshot_refuses_with_snapshot_unparseable(
    binder: SeatPackageBinder,
    materializer: LaunchPackageMaterializer,
    database: Database,
    settings: Settings,
) -> None:
    """``snapshot_unparseable`` is reachable ONLY for a row whose
    ``canonical_json`` genuinely hashes to its own declared
    ``content_hash`` (so the integrity check above passes) but was
    never valid JSON in the first place -- a durable-state corruption
    distinct from tampering, e.g. a bug elsewhere writing bad content
    with a self-consistent hash. Constructed here by computing the
    REAL sha256 of the malformed text and storing that as the row's
    own (and the binding's) content_hash -- never a chosen/forged
    hash, since finding a sha256 preimage for an ARBITRARY existing
    hash is infeasible."""

    bound = binder.bind_seat("cell-1", 1, "demo", "implementer")
    assert bound is not None

    malformed = "not json"
    self_consistent_hash = hashlib.sha256(malformed.encode("utf-8")).hexdigest()
    connection = database._connection
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        with database.transaction() as txn:
            txn.execute(
                "UPDATE role_package_snapshots SET canonical_json = ?, "
                "content_hash = ? WHERE content_hash = ?",
                (malformed, self_consistent_hash, bound.content_hash),
            )
            txn.execute(
                "UPDATE seat_package_bindings SET content_hash = ? "
                "WHERE seat_id = ? AND generation = ?",
                (self_consistent_hash, "cell-1", 1),
            )
    finally:
        connection.execute("PRAGMA foreign_keys = ON")

    with pytest.raises(LaunchPackageError) as excinfo:
        materializer.for_seat("cell-1", 1)
    assert excinfo.value.reason == "snapshot_unparseable"

    packages_root = settings.state_dir / "packages"
    assert not packages_root.exists() or not any(packages_root.iterdir())


def test_unsupported_runtime_adapter_for_implementer_fails_closed(
    store: RolePackageStore, materializer: LaunchPackageMaterializer
) -> None:
    """``role_bindings.RoleBinding`` itself refuses to bind the
    implementer role to a runtime whose adapter lacks the
    ``subagents`` capability it requires (every adapter except
    ``claude-code``) -- so this constructs the bound package directly
    through the same real ``RolePackageSource``/``resolve_snapshot``
    Task 1 provides, bypassing only the upstream binding-construction
    validation, to prove THIS launch boundary's own defense-in-depth
    check independently.
    """

    source = RolePackageSource(
        package_id="project-implementer-v1",
        role="implementer",
        instructions="# codex implementer\n",
        required_skills=(),
        optional_skills=(),
        goal="",
        policy={},
        binding={
            "runtime": "codex",
            "model": "fable",
            "capabilities": ["structured-control", "git-write", "merge"],
            "max_slices": 6,
        },
    )
    snapshot = resolve_snapshot(source)
    store.store(snapshot)
    store.bind("cell-codex", 1, snapshot)

    with pytest.raises(LaunchPackageError) as excinfo:
        materializer.for_seat("cell-codex", 1)
    assert excinfo.value.reason == "unsupported_runtime_adapter:codex"


def test_invalid_model_fails_closed(
    configured_repo: tuple[Path, Path], database: Database
) -> None:
    repo_root, state_dir = configured_repo
    (repo_root / "config" / "roles.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    implementer:\n"
        "      model: 'not a valid model!'\n",
        encoding="utf-8",
    )
    settings = load_settings(repo_root, state_dir)
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )
    materializer = LaunchPackageMaterializer(
        store, root=settings.state_dir / "packages"
    )

    bound = binder.bind_seat("cell-bad-model", 1, "demo", "implementer")
    assert bound is not None

    with pytest.raises(LaunchPackageError) as excinfo:
        materializer.for_seat("cell-bad-model", 1)
    assert excinfo.value.reason == "model_invalid"


def test_model_pattern_matches_the_launch_grammars_expectations() -> None:
    assert MODEL_PATTERN.fullmatch("fable")
    assert MODEL_PATTERN.fullmatch("gpt-5.6-sol")
    assert MODEL_PATTERN.fullmatch("claude-opus-4.5")
    assert not MODEL_PATTERN.fullmatch("not a valid model!")
    assert not MODEL_PATTERN.fullmatch("")


# ---------------------------------------------------------------------------
# INFRA-295: preview -- the same resolution/validation as ``for_seat``,
# without materializing anything.
# ---------------------------------------------------------------------------


def test_preview_matches_the_materialized_path_and_model_without_writing(
    store: RolePackageStore,
    binder: SeatPackageBinder,
    materializer: LaunchPackageMaterializer,
    settings: Settings,
) -> None:
    bound = binder.bind_seat("cell-1", 1, "demo", "implementer")
    assert bound is not None
    snapshot = store.snapshot(bound.content_hash)
    assert snapshot is not None

    preview = materializer.preview(snapshot)

    expected_path = (
        settings.state_dir / "packages" / bound.content_hash / "instructions.md"
    )
    assert preview.instructions_path == expected_path
    assert preview.instructions_path == materializer.instructions_path_for(
        bound.content_hash
    )
    assert preview.model == "fable"
    assert preview.content_hash == bound.content_hash
    assert preview.role == "implementer"
    assert preview.runtime == "claude-code"
    # Nothing was materialized: neither the instructions file nor its
    # content-hash directory exists.
    assert not preview.instructions_path.exists()
    assert not preview.instructions_path.parent.exists()


def test_preview_raises_for_an_invalid_model_exactly_like_for_seat(
    configured_repo: tuple[Path, Path], database: Database
) -> None:
    repo_root, state_dir = configured_repo
    (repo_root / "config" / "roles.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    implementer:\n"
        "      model: 'not a valid model!'\n",
        encoding="utf-8",
    )
    settings = load_settings(repo_root, state_dir)
    store = RolePackageStore(database)
    binder = SeatPackageBinder(
        store, settings=settings, prompt_resolver=resolve_prompt_file
    )
    materializer = LaunchPackageMaterializer(
        store, root=settings.state_dir / "packages"
    )

    bound = binder.bind_seat("cell-bad-model", 1, "demo", "implementer")
    assert bound is not None
    snapshot = store.snapshot(bound.content_hash)
    assert snapshot is not None

    with pytest.raises(LaunchPackageError) as preview_excinfo:
        materializer.preview(snapshot)
    assert preview_excinfo.value.reason == "model_invalid"

    with pytest.raises(LaunchPackageError) as for_seat_excinfo:
        materializer.for_seat("cell-bad-model", 1)
    assert for_seat_excinfo.value.reason == "model_invalid"
    assert not (settings.state_dir / "packages").exists()


def test_preview_raises_for_an_unsupported_runtime_exactly_like_for_seat(
    store: RolePackageStore, materializer: LaunchPackageMaterializer
) -> None:
    source = RolePackageSource(
        package_id="project-implementer-v1",
        role="implementer",
        instructions="# codex implementer\n",
        required_skills=(),
        optional_skills=(),
        goal="",
        policy={},
        binding={
            "runtime": "codex",
            "model": "fable",
            "capabilities": ["structured-control", "git-write", "merge"],
            "max_slices": 6,
        },
    )
    snapshot = resolve_snapshot(source)
    store.store(snapshot)
    store.bind("cell-codex", 1, snapshot)

    with pytest.raises(LaunchPackageError) as preview_excinfo:
        materializer.preview(snapshot)
    assert preview_excinfo.value.reason == "unsupported_runtime_adapter:codex"

    with pytest.raises(LaunchPackageError) as for_seat_excinfo:
        materializer.for_seat("cell-codex", 1)
    assert for_seat_excinfo.value.reason == "unsupported_runtime_adapter:codex"


# ---------------------------------------------------------------------------
# INFRA-302: resolving a package by content hash alone, with no seat/
# generation binding -- the staged visible-takeover launch consumes the
# replacement's package this way, before any ``seat_package_bindings`` row
# for it exists.
# ---------------------------------------------------------------------------


def test_for_hash_materializes_the_same_package_as_for_seat(
    binder: SeatPackageBinder, materializer: LaunchPackageMaterializer
) -> None:
    bound = binder.bind_seat("cell-1", 1, "demo", "implementer")
    assert bound is not None

    by_seat = materializer.for_seat("cell-1", 1)
    by_hash = materializer.for_hash(bound.content_hash)

    assert by_hash == by_seat


def test_for_hash_raises_snapshot_missing_for_an_unknown_hash(
    materializer: LaunchPackageMaterializer,
) -> None:
    with pytest.raises(LaunchPackageError) as excinfo:
        materializer.for_hash("f" * 64)
    assert excinfo.value.reason == "snapshot_missing"


def test_for_hash_needs_no_prior_binding(
    store: RolePackageStore, materializer: LaunchPackageMaterializer
) -> None:
    """The snapshot alone is enough -- ``for_hash`` never consults
    ``seat_package_bindings`` -- so a package can be materialized for a
    staged takeover's launch before the cell transfer that will
    eventually bind it to a real seat generation ever commits."""

    source = RolePackageSource(
        package_id="project-implementer-v1",
        role="implementer",
        instructions="# never-bound implementer\n",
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
    snapshot = resolve_snapshot(source)
    store.store(snapshot)

    package = materializer.for_hash(snapshot.content_hash)

    assert package.content_hash == snapshot.content_hash
    assert package.model == "fable"
    assert package.instructions_path.read_text(encoding="utf-8").startswith(
        "# never-bound implementer"
    )


# ---------------------------------------------------------------------------
# INFRA-302: FrozenReplacementPackages -- the durable carrier a staged
# takeover's preflight freezes the replacement's package into, and its
# actual launch reads back unchanged.
# ---------------------------------------------------------------------------


def test_frozen_replacement_packages_round_trips_and_freezes_once(
    database: Database,
) -> None:
    """INFRA-302 packet 5: a repeat ``freeze`` for the SAME staged
    takeover never silently overwrites the frozen row -- an existing
    row is returned unchanged, whatever a later preview now resolves
    to, unless the caller explicitly passes ``force=True`` (the one
    supported way to replace it, safe only before anything launched
    under the stale identity; see ``CmuxLeadSeater.
    preflight_resume_command``, which is the actual caller that
    decides when ``force`` is safe)."""

    from hermes_orchestrator.launch_packages import (
        FrozenReplacementPackages,
        LaunchPackagePreview,
    )

    frozen = FrozenReplacementPackages(database)
    assert frozen.get("cell-1", "session-1") is None

    first_preview = LaunchPackagePreview(
        content_hash="a" * 64,
        role="implementer",
        runtime="claude-code",
        model="fable",
        instructions_path=Path("/state/packages/" + "a" * 64 + "/instructions.md"),
    )
    frozen.freeze(
        cell_id="cell-1",
        session_id="session-1",
        project_key="demo",
        role="implementer",
        preview=first_preview,
    )
    row = frozen.get("cell-1", "session-1")
    assert row is not None
    assert row.content_hash == "a" * 64
    assert row.model == "fable"
    assert row.instructions_path == first_preview.instructions_path

    # A second preflight for the SAME staged takeover, resolving to a
    # DIFFERENT package, leaves the already-frozen row untouched --
    # freeze-once, not overwrite-in-place.
    second_preview = LaunchPackagePreview(
        content_hash="b" * 64,
        role="implementer",
        runtime="claude-code",
        model="opus",
        instructions_path=Path("/state/packages/" + "b" * 64 + "/instructions.md"),
    )
    unchanged = frozen.freeze(
        cell_id="cell-1",
        session_id="session-1",
        project_key="demo",
        role="implementer",
        preview=second_preview,
    )
    assert unchanged.content_hash == "a" * 64
    row = frozen.get("cell-1", "session-1")
    assert row is not None
    assert row.content_hash == "a" * 64
    assert row.model == "fable"

    # A repeat freeze that resolves to the SAME already-frozen hash is
    # an idempotent no-op, returning the existing row.
    idempotent = frozen.freeze(
        cell_id="cell-1",
        session_id="session-1",
        project_key="demo",
        role="implementer",
        preview=first_preview,
    )
    assert idempotent.content_hash == "a" * 64
    assert idempotent.frozen_at == row.frozen_at

    # ``force=True`` is the one supported way to explicitly replace an
    # already-frozen row -- safe only before anything launched under
    # the stale identity (the caller's decision, not this store's).
    replaced = frozen.freeze(
        cell_id="cell-1",
        session_id="session-1",
        project_key="demo",
        role="implementer",
        preview=second_preview,
        force=True,
    )
    assert replaced.content_hash == "b" * 64
    row = frozen.get("cell-1", "session-1")
    assert row is not None
    assert row.content_hash == "b" * 64
    assert row.model == "opus"

    # A different session for the same cell is a different staged
    # takeover attempt with its own row.
    assert frozen.get("cell-1", "session-2") is None


# ---------------------------------------------------------------------------
# INFRA-579 S7: a rotation replacement launches from the CURRENT role
# template, never the retiring generation's bound snapshot.
# ---------------------------------------------------------------------------


def test_replacement_uses_the_current_template_not_the_bound_snapshot(
    configured_repo: tuple[Path, Path],
    database: Database,
    store: RolePackageStore,
    binder: SeatPackageBinder,
    materializer: LaunchPackageMaterializer,
) -> None:
    retiring = binder.bind_seat("cell-1", 1, "demo", "implementer")
    assert retiring is not None
    assert materializer.for_seat("cell-1", 1).model == "fable"
    retiring_snapshot = store.snapshot(retiring.content_hash)

    repo_root, state_dir = configured_repo
    (repo_root / "config" / "roles.yaml").write_text(
        "projects:\n  demo:\n    implementer:\n      model: claude-opus-4.5\n",
        encoding="utf-8",
    )
    current = SeatPackageBinder(
        store,
        settings=load_settings(repo_root, state_dir),
        prompt_resolver=resolve_prompt_file,
    )

    replacement = current.preview_replacement_snapshot("demo", "implementer")

    assert replacement is not None
    assert replacement.content_hash != retiring.content_hash
    assert materializer.preview(replacement).model == "claude-opus-4.5"
    # The retiring generation's bound snapshot is untouched.
    assert store.snapshot(retiring.content_hash) == retiring_snapshot
    assert materializer.for_seat("cell-1", 1).model == "fable"
    assert (
        database.execute(
            "SELECT content_hash FROM seat_package_bindings "
            "WHERE seat_id = 'cell-1' AND generation = 1"
        ).fetchone()[0]
        == retiring.content_hash
    )


def test_unresolvable_replacement_template_refuses_template_unresolved(
    configured_repo: tuple[Path, Path],
    binder: SeatPackageBinder,
    materializer: LaunchPackageMaterializer,
) -> None:
    assert binder.bind_seat("cell-1", 1, "demo", "implementer") is not None
    repo_root, _ = configured_repo
    (repo_root / "prompts" / "claude-lead.md").unlink()

    with pytest.raises(ReplacementTemplateRefused) as excinfo:
        binder.preview_replacement_snapshot("demo", "implementer")

    assert excinfo.value.code == TEMPLATE_UNRESOLVED == "template_unresolved"
    assert isinstance(excinfo.value.__cause__, FileNotFoundError)
    # No silent fallback: the incumbent's bound package is still its own.
    assert materializer.for_seat("cell-1", 1).model == "fable"


def test_a_storage_error_during_replacement_preview_is_not_template_unresolved(
    configured_repo: tuple[Path, Path],
    binder: SeatPackageBinder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INFRA-579 critique item 8: only the template's own failure shapes
    map to ``template_unresolved``; a ``sqlite3`` error from the profile
    read (or any other transient fault) propagates unchanged."""

    import sqlite3

    def locked(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(binder, "_selection", locked)

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        binder.preview_replacement_snapshot("demo", "implementer")
