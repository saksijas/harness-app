from pathlib import Path

import pytest
from pydantic import ValidationError

from hermes_orchestrator.config import (
    PolicyConfig,
    ProjectExperiment,
    ThroughputPolicy,
    load_settings,
)
from hermes_orchestrator.role_topology import DesiredTopology


def test_loads_registered_project(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  polysizer:\n"
        "    linear_team: ENG\n"
        "    repo_path: /tmp/polysizer\n"
        "    integration_branch: polysizer-refactor-2\n"
        "    github_repo: owner/polysizer\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.projects["polysizer"].integration_branch == (
        "polysizer-refactor-2"
    )
    assert settings.policy.max_unresolved_ci_merges == 2
    assert settings.state_dir == tmp_path / "state"
    assert settings.projects["polysizer"].lead_worktree is None


# --- deprecated, accepted-and-ignored fields (INFRA-532 correction eca56ce7) -


def test_own_pull_request_authors_still_loads_and_is_ignored(
    tmp_path: Path,
) -> None:
    """A config still setting this field must keep loading (INFRA-532).

    The field was deleted from ``ProjectConfig`` by 6d610474 while
    ``ProjectConfig`` forbids extra keys, so any existing
    ``projects.yaml`` naming it (the live daemon config sets it to
    ``["j-paterson"]`` for two projects) would fail every settings load
    with ``extra_forbidden``. It must be accepted and its value is not
    read anywhere -- ownership is decided by the durable
    ``harness_opened`` predicate in ``pull_request_ownership.py``.
    """
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  polysizer:\n"
        "    linear_team: ENG\n"
        "    repo_path: /tmp/polysizer\n"
        "    integration_branch: polysizer-refactor-2\n"
        "    github_repo: owner/polysizer\n"
        "    own_pull_request_authors: [j-paterson]\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.projects["polysizer"].own_pull_request_authors == (
        "j-paterson",
    )


# --- optimistic CI merge window cap (INFRA-508) -----------------------------


def test_max_unresolved_ci_merges_accepts_a_raised_cap(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  polysizer:\n"
        "    linear_team: ENG\n"
        "    repo_path: /tmp/polysizer\n"
        "    integration_branch: polysizer-refactor-2\n"
        "    github_repo: owner/polysizer\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 8\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.policy.max_unresolved_ci_merges == 8


def test_max_unresolved_ci_merges_rejects_non_positive_values() -> None:
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"max_unresolved_ci_merges": 0})
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"max_unresolved_ci_merges": -1})


def test_loads_project_with_a_dedicated_lead_worktree(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  polysizer:\n"
        "    linear_team: ENG\n"
        "    repo_path: /tmp/polysizer\n"
        "    lead_worktree: /tmp/polysizer-lead\n"
        "    integration_branch: polysizer-refactor-2\n"
        "    github_repo: owner/polysizer\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.projects["polysizer"].lead_worktree == Path(
        "/tmp/polysizer-lead"
    )


def test_lead_cwd_prefers_the_dedicated_lead_worktree(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  polysizer:\n"
        "    linear_team: ENG\n"
        "    repo_path: /tmp/polysizer\n"
        "    lead_worktree: /tmp/polysizer-lead\n"
        "    integration_branch: polysizer-refactor-2\n"
        "    github_repo: owner/polysizer\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.projects["polysizer"].lead_cwd == Path("/tmp/polysizer-lead")


def test_lead_cwd_falls_back_to_repo_path_without_a_lead_worktree(
    tmp_path: Path,
) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  polysizer:\n"
        "    linear_team: ENG\n"
        "    repo_path: /tmp/polysizer\n"
        "    integration_branch: polysizer-refactor-2\n"
        "    github_repo: owner/polysizer\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.projects["polysizer"].lead_cwd == Path("/tmp/polysizer")


def test_resolves_relative_project_path_from_repo_root(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  orchestrator:\n"
        "    linear_team: infrastructure\n"
        "    repo_path: .\n"
        "    integration_branch: main\n"
        "    github_repo: owner/orchestrator\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.projects["orchestrator"].repo_path == tmp_path


def test_worktree_root_defaults_to_repo_path_parent(tmp_path: Path) -> None:
    # INFRA-385: every pre-existing configuration (no ``worktree_root``
    # key at all) must keep deriving new issue worktrees beside
    # ``repo_path``, byte-for-byte.
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  polysizer:\n"
        "    linear_team: ENG\n"
        "    repo_path: /tmp/polysizer\n"
        "    integration_branch: polysizer-refactor-2\n"
        "    github_repo: owner/polysizer\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    project = settings.projects["polysizer"]
    assert project.worktree_root is None
    assert project.issue_worktree_root == Path("/tmp/polysizer").parent
    assert project.legacy_issue_worktree_root == Path("/tmp/polysizer").parent


def test_configured_worktree_root_is_resolved_and_used(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    worktree_root = tmp_path / "harness-worktrees"
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  polysizer:\n"
        "    linear_team: ENG\n"
        "    repo_path: /tmp/polysizer\n"
        f"    worktree_root: {worktree_root}\n"
        "    integration_branch: polysizer-refactor-2\n"
        "    github_repo: owner/polysizer\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    project = settings.projects["polysizer"]
    assert project.worktree_root == worktree_root
    # INFRA-428: ``worktree_root`` is the SHARED harness worktrees root;
    # this project's own folder under it is named for its registry
    # alias, so the derived issue root is ``<root>/<alias>``.
    assert project.project_key == "polysizer"
    assert project.issue_worktree_root == worktree_root / "polysizer"
    # The legacy default stays available and unchanged, regardless of
    # the configured root, so an existing lease at the old path can
    # still be recognized (``worktrees.validate_issue_worktree_lease``).
    assert project.legacy_issue_worktree_root == Path("/tmp/polysizer").parent


def test_relative_worktree_root_resolves_against_the_config_root(
    tmp_path: Path,
) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  orchestrator:\n"
        "    linear_team: infrastructure\n"
        "    repo_path: repo\n"
        "    worktree_root: harness-worktrees\n"
        "    integration_branch: main\n"
        "    github_repo: owner/orchestrator\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text("mode: observe\n", encoding="utf-8")

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.projects["orchestrator"].repo_path == tmp_path / "repo"
    assert settings.projects["orchestrator"].worktree_root == (
        tmp_path / "harness-worktrees"
    )


def test_worktree_root_equal_to_repo_path_is_refused(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        "    repo_path: /tmp/demo\n"
        "    worktree_root: /tmp/demo\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text("mode: observe\n", encoding="utf-8")

    with pytest.raises(ValueError, match=r"demo.*worktree_root"):
        load_settings(tmp_path, tmp_path / "state")


def test_worktree_root_inside_repo_path_is_refused(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        "    repo_path: /tmp/demo\n"
        "    worktree_root: /tmp/demo/nested\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text("mode: observe\n", encoding="utf-8")

    with pytest.raises(ValueError, match=r"demo.*worktree_root"):
        load_settings(tmp_path, tmp_path / "state")


def test_an_absolute_worktree_root_is_resolved_before_the_disjointness_check(
    tmp_path: Path,
) -> None:
    """INFRA-385 critique #2, N4. An ABSOLUTE configured ``worktree_root``
    was handed to the disjointness validator exactly as written, and that
    validator is purely lexical, so ``/tmp/roots/../demo/nested`` --
    which resolves INSIDE ``repo_path`` -- passed every check and
    defeated the invariant the validator's own docstring claims
    ("already absolute and resolved")."""

    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        "    repo_path: /tmp/demo\n"
        "    worktree_root: /tmp/roots/../demo/nested\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text("mode: observe\n", encoding="utf-8")

    with pytest.raises(ValueError, match=r"demo.*worktree_root"):
        load_settings(tmp_path, tmp_path / "state")


def test_repo_path_inside_worktree_root_is_refused(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        "    repo_path: /tmp/roots/demo\n"
        "    worktree_root: /tmp/roots\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text("mode: observe\n", encoding="utf-8")

    with pytest.raises(ValueError, match=r"demo.*repo_path"):
        load_settings(tmp_path, tmp_path / "state")


# -- INFRA-428: one folder per project, keyed by the registry alias ---------


def _write_projects(tmp_path: Path, body: str) -> None:
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config/projects.yaml").write_text(body, encoding="utf-8")
    (tmp_path / "config/policies.yaml").write_text("mode: observe\n", encoding="utf-8")


def test_projects_sharing_one_repo_path_derive_distinct_issue_worktrees(
    tmp_path: Path,
) -> None:
    """INFRA-428, the defect. ``worktrees.dedicated_issue_path`` derives
    the lane's directory NAME from ``repo_path.name`` alone, so the
    three live projects that share ``/Users/josystem/hermes-orchestrator``
    derived one identical path for one issue id. Both projects here
    name the SAME shared ``worktree_root`` -- the natural configuration,
    and the one that would still collide if the root were the whole
    answer -- and still get different lanes, because the registry alias
    is appended by ``issue_worktree_root``."""

    from hermes_orchestrator.worktrees import dedicated_issue_path

    shared_repo = tmp_path / "hermes-orchestrator"
    shared_root = tmp_path / "Work/harness/worktrees"
    _write_projects(
        tmp_path,
        "projects:\n"
        "  agent-orchestration:\n"
        "    linear_team: infrastructure\n"
        f"    repo_path: {shared_repo}\n"
        f"    worktree_root: {shared_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n"
        "  harness-runtime-environments:\n"
        "    linear_team: infrastructure\n"
        f"    repo_path: {shared_repo}\n"
        f"    worktree_root: {shared_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    first = settings.projects["agent-orchestration"]
    second = settings.projects["harness-runtime-environments"]
    assert first.repo_path == second.repo_path
    assert first.worktree_root == second.worktree_root

    first_path = dedicated_issue_path(
        first.repo_path, "INFRA-428", worktree_root=first.issue_worktree_root
    )
    second_path = dedicated_issue_path(
        second.repo_path, "INFRA-428", worktree_root=second.issue_worktree_root
    )

    assert first_path != second_path
    assert first_path == (
        shared_root / "agent-orchestration/hermes-orchestrator-issue-INFRA-428"
    )
    assert second_path == (
        shared_root
        / "harness-runtime-environments/hermes-orchestrator-issue-INFRA-428"
    )
    # Only the parent differs: the derived directory name is untouched,
    # so relocating a lane under a configured root stays a pure parent
    # change and never a rename (INFRA-385's invariant).
    assert first_path.name == second_path.name


def test_the_same_shared_root_is_still_one_folder_per_project(
    tmp_path: Path,
) -> None:
    """INFRA-428 (b): a project with a configured root gets its
    worktrees under that root -- inside its own folder, named for its
    alias, which is where slices B and E put the review lane checkout
    and the live lead checkout too."""

    shared_root = tmp_path / "Work/harness/worktrees"
    _write_projects(
        tmp_path,
        "projects:\n"
        "  polysizer:\n"
        "    linear_team: ENG\n"
        "    repo_path: /tmp/polysizer\n"
        f"    worktree_root: {shared_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/polysizer\n",
    )

    project = load_settings(tmp_path, tmp_path / "state").projects["polysizer"]

    assert project.issue_worktree_root == shared_root / "polysizer"
    assert project.issue_worktree_root.is_relative_to(shared_root)


def test_no_configured_root_keeps_the_legacy_path_so_nothing_leased_moves(
    tmp_path: Path,
) -> None:
    """INFRA-428 (c). All 39 non-reclaimed live leases sit at the legacy
    ``repo_path.parent`` root. A project that configures nothing keeps
    deriving exactly that path, byte-for-byte, so no already-leased lane
    is moved or invalidated by this slice."""

    from hermes_orchestrator.worktrees import dedicated_issue_path

    _write_projects(
        tmp_path,
        "projects:\n"
        "  agent-orchestration:\n"
        "    linear_team: infrastructure\n"
        "    repo_path: /Users/josystem/hermes-orchestrator\n"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n",
    )

    project = load_settings(tmp_path, tmp_path / "state").projects[
        "agent-orchestration"
    ]

    assert project.project_key == "agent-orchestration"
    assert project.worktree_root is None
    assert project.issue_worktree_root == project.legacy_issue_worktree_root
    assert project.issue_worktree_root == Path("/Users/josystem")
    assert dedicated_issue_path(
        project.repo_path, "INFRA-428", worktree_root=project.issue_worktree_root
    ) == Path("/Users/josystem/hermes-orchestrator-issue-INFRA-428")


def test_project_key_written_in_yaml_is_overwritten_by_the_registry_alias(
    tmp_path: Path,
) -> None:
    """``project_key`` is derived, not authored. A value written in the
    file is silently replaced by the mapping key rather than refused --
    there is no new fail-closed state here to clear."""

    _write_projects(
        tmp_path,
        "projects:\n"
        "  polysizer:\n"
        "    linear_team: ENG\n"
        "    project_key: somebody-elses-project\n"
        "    repo_path: /tmp/polysizer\n"
        f"    worktree_root: {tmp_path / 'roots'}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/polysizer\n",
    )

    project = load_settings(tmp_path, tmp_path / "state").projects["polysizer"]

    assert project.project_key == "polysizer"
    assert project.issue_worktree_root == tmp_path / "roots/polysizer"


def test_a_traversing_alias_cannot_derive_a_root_inside_repo_path(
    tmp_path: Path,
) -> None:
    """INFRA-428 critique F3. The alias is joined as a path SEGMENT and
    nothing normalises it, so an alias containing ``..`` moves the
    derived root somewhere the configured root never pointed. Here the
    configured root is a clean sibling of ``repo_path`` -- disjoint by
    every test INFRA-385 wrote -- and the alias walks the derived root
    back INSIDE the stable primary checkout, which is the single thing
    ``validate_worktree_root_disjoint_from_repo_path`` exists to
    prevent. ``load_settings`` runs that EXISTING check against the
    path it actually derives, so this is refused at load."""

    repo_path = tmp_path / "proj/hermes-orchestrator"
    shared_root = tmp_path / "proj/lanes"
    _write_projects(
        tmp_path,
        "projects:\n"
        '  "../hermes-orchestrator/lanes":\n'
        "    linear_team: infrastructure\n"
        f"    repo_path: {repo_path}\n"
        f"    worktree_root: {shared_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n",
    )

    # The bare configured root passes the pre-INFRA-428 check: it is a
    # sibling of repo_path, not equal to it, not inside it, and does not
    # contain it. Only the DERIVED root violates the invariant.
    assert not shared_root.is_relative_to(repo_path)
    assert not repo_path.is_relative_to(shared_root)

    with pytest.raises(ValueError, match=r"worktree_root must not be inside"):
        load_settings(tmp_path, tmp_path / "state")


def test_a_plain_alias_under_a_disjoint_root_still_loads(tmp_path: Path) -> None:
    """The companion to the test above: re-pointing the disjointness
    check at ``<worktree_root>/<alias>`` must not turn the ordinary
    configuration -- a plain alias under a root that is a sibling of
    ``repo_path`` -- into a new load-time refusal."""

    repo_path = tmp_path / "proj/hermes-orchestrator"
    shared_root = tmp_path / "proj/lanes"
    _write_projects(
        tmp_path,
        "projects:\n"
        "  agent-orchestration:\n"
        "    linear_team: infrastructure\n"
        f"    repo_path: {repo_path}\n"
        f"    worktree_root: {shared_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n",
    )

    project = load_settings(tmp_path, tmp_path / "state").projects[
        "agent-orchestration"
    ]

    assert project.issue_worktree_root == shared_root / "agent-orchestration"
    assert not project.issue_worktree_root.is_relative_to(repo_path)


# -- INFRA-428 slice C: the project's owned scratch root ------------------


def test_a_configured_worktree_root_gives_the_project_an_owned_scratch_root(
    tmp_path: Path,
) -> None:
    """INFRA-428 slice C. The scratch root is DERIVED from the same
    ``worktree_root`` slice A turned on, not from a second configuration
    key: the shared ``.../harness/worktrees`` root has a ``.../harness/
    scratch`` sibling, and each project owns its own folder under it.
    That is exactly the ``Work/harness/scratch/<project>`` layout the
    issue asks for, with no configuration beyond the one line slice A's
    notes already tell the operator to add."""

    shared_root = tmp_path / "Work/harness/worktrees"
    _write_projects(
        tmp_path,
        "projects:\n"
        "  agent-orchestration:\n"
        "    linear_team: infrastructure\n"
        "    repo_path: /Users/josystem/hermes-orchestrator\n"
        f"    worktree_root: {shared_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n",
    )

    project = load_settings(tmp_path, tmp_path / "state").projects[
        "agent-orchestration"
    ]

    assert project.scratch_worktree_root == (
        tmp_path / "Work/harness/scratch/agent-orchestration"
    )
    # Scratch and issue lanes are siblings, never nested: a scratch
    # checkout is not an issue lane and can never hold that lane's lease.
    assert not project.scratch_worktree_root.is_relative_to(
        project.issue_worktree_root
    )
    assert not project.scratch_worktree_root.is_relative_to(project.repo_path)


def test_projects_sharing_one_repo_path_get_distinct_scratch_roots(
    tmp_path: Path,
) -> None:
    """The same collision proof slice A wrote for issue lanes, for
    scratch: this host registers three projects against ONE
    ``repo_path``, so a root that did not carry the alias would give
    them one shared scratch folder in which two identically named
    checkouts collide."""

    shared_root = tmp_path / "Work/harness/worktrees"
    _write_projects(
        tmp_path,
        "projects:\n"
        "  agent-orchestration:\n"
        "    linear_team: infrastructure\n"
        "    repo_path: /Users/josystem/hermes-orchestrator\n"
        f"    worktree_root: {shared_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n"
        "  harness-runtime-environments:\n"
        "    linear_team: infrastructure\n"
        "    repo_path: /Users/josystem/hermes-orchestrator\n"
        f"    worktree_root: {shared_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n",
    )

    projects = load_settings(tmp_path, tmp_path / "state").projects

    first = projects["agent-orchestration"].scratch_worktree_root
    second = projects["harness-runtime-environments"].scratch_worktree_root
    assert first != second
    assert first.parent == second.parent


def test_no_configured_root_keeps_the_scratch_root_beside_the_legacy_lanes(
    tmp_path: Path,
) -> None:
    """INFRA-428 slice C, the unconfigured case -- which is EVERY
    project on this host today (slice A's notes: neither live registry
    sets ``worktree_root``). With no shared root to hang a sibling from,
    the scratch root sits beside the legacy ``<repo>-issue-<ID>`` lanes
    at ``repo_path.parent``, in the same shape. Configuring
    ``worktree_root`` later moves only NEW checkouts: nothing durable
    stores this path, it is re-derived at every call."""

    _write_projects(
        tmp_path,
        "projects:\n"
        "  agent-orchestration:\n"
        "    linear_team: infrastructure\n"
        "    repo_path: /Users/josystem/hermes-orchestrator\n"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n",
    )

    project = load_settings(tmp_path, tmp_path / "state").projects[
        "agent-orchestration"
    ]

    assert project.worktree_root is None
    assert project.scratch_worktree_root == Path(
        "/Users/josystem/hermes-orchestrator-scratch/agent-orchestration"
    )
    assert project.scratch_worktree_root.parent.parent == (
        project.legacy_issue_worktree_root
    )


def test_a_configured_worktree_root_gives_the_project_an_owned_artifact_root(
    tmp_path: Path,
) -> None:
    """INFRA-558 correction 1b6bfb08 packet 4. ``artifact_root`` is a
    SIBLING of the configured ``worktree_root``, exactly like
    ``scratch_worktree_root`` -- nesting it directly under
    ``worktree_root`` (the predecessor shape) shared a directory level
    with every project's own worktree folder, so a project literally
    keyed ``artifacts`` would have collided with it."""

    shared_root = tmp_path / "Work/harness/worktrees"
    _write_projects(
        tmp_path,
        "projects:\n"
        "  agent-orchestration:\n"
        "    linear_team: infrastructure\n"
        "    repo_path: /Users/josystem/hermes-orchestrator\n"
        f"    worktree_root: {shared_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n",
    )

    project = load_settings(tmp_path, tmp_path / "state").projects[
        "agent-orchestration"
    ]

    assert project.artifact_root == (
        shared_root.parent / "artifacts" / "agent-orchestration"
    )
    assert not project.artifact_root.is_relative_to(shared_root)
    assert project.artifact_root.parent.parent == shared_root.parent


def test_no_configured_root_keeps_the_artifact_root_beside_the_legacy_lanes(
    tmp_path: Path,
) -> None:
    _write_projects(
        tmp_path,
        "projects:\n"
        "  agent-orchestration:\n"
        "    linear_team: infrastructure\n"
        "    repo_path: /Users/josystem/hermes-orchestrator\n"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n",
    )

    project = load_settings(tmp_path, tmp_path / "state").projects[
        "agent-orchestration"
    ]

    assert project.worktree_root is None
    assert project.artifact_root == Path(
        "/Users/josystem/hermes-orchestrator-artifacts/agent-orchestration"
    )
    assert project.artifact_root.parent.parent == (
        project.legacy_issue_worktree_root
    )


def test_rejects_secret_like_project_keys(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n  demo:\n    token: secret\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="secret-like"):
        load_settings(tmp_path, tmp_path / "state")


def test_active_local_policy_requires_complete_linear_routing(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: engineering\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    (config / "policies.local.yaml").write_text(
        "mode: active\n",
        encoding="utf-8",
    )
    (config / "linear.yaml").write_text(
        "assignee_ids:\n"
        "  operator: user-operator\n"
        "  ryan: user-ryan\n"
        "teams:\n"
        "  engineering:\n"
        "    team_id: team-engineering\n"
        "    status_ids:\n"
        "      Todo: state-todo\n"
        "      In Development: state-development\n"
        "      Review: state-review\n"
        "      QA: state-qa\n"
        "      Done: state-done\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.policy.mode == "active"
    assert settings.linear is not None
    assert settings.linear.teams["engineering"].status_ids.review == "state-review"


def test_active_mode_fails_closed_without_linear_routing(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "projects.yaml").write_text("projects: {}\n", encoding="utf-8")
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    (config / "policies.local.yaml").write_text(
        "mode: active\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=r"linear\.yaml"):
        load_settings(tmp_path, tmp_path / "state")


def test_active_linear_routing_requires_both_assignees(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "projects.yaml").write_text("projects: {}\n", encoding="utf-8")
    (config / "policies.yaml").write_text("mode: active\n", encoding="utf-8")
    (config / "linear.yaml").write_text(
        "assignee_ids: {operator: user-operator}\n"
        "teams:\n"
        "  engineering:\n"
        "    team_id: team-engineering\n"
        "    status_ids:\n"
        "      Todo: state-todo\n"
        "      In Development: state-development\n"
        "      Review: state-review\n"
        "      QA: state-qa\n"
        "      Done: state-done\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="at least 2 items"):
        load_settings(tmp_path, tmp_path / "state")


def test_linear_team_without_qa_state_loads_non_qa_routing(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  orchestrator:\n"
        "    linear_team: infrastructure\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/orchestrator\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    (config / "linear.yaml").write_text(
        "assignee_ids:\n"
        "  operator: user-operator\n"
        "  ryan: user-ryan\n"
        "teams:\n"
        "  infrastructure:\n"
        "    team_id: team-infrastructure\n"
        "    status_ids:\n"
        "      Todo: state-todo\n"
        "      In Development: state-progress\n"
        "      Review: state-review\n"
        "      Done: state-done\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.linear is not None
    statuses = settings.linear.teams["infrastructure"].status_ids.as_mapping()
    assert statuses == {
        "Todo": "state-todo",
        "In Development": "state-progress",
        "Review": "state-review",
        "Done": "state-done",
    }


def test_project_ci_policy_is_explicit_and_closed(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    base = (
        "    linear_team: ENG\n"
        "    repo_path: /tmp/x\n"
        "    integration_branch: main\n"
        "    github_repo: owner/x\n"
    )
    (tmp_path / "config/projects.yaml").write_text(
        f"projects:\n  quiet:\n{base}    ci: none\n  strict:\n{base}",
        encoding="utf-8",
    )
    settings = load_settings(tmp_path, tmp_path / "state")
    assert settings.projects["quiet"].ci == "none"
    assert settings.projects["strict"].ci == "circleci"

    (tmp_path / "config/projects.yaml").write_text(
        f"projects:\n  odd:\n{base}    ci: github\n", encoding="utf-8"
    )
    with pytest.raises(ValueError):
        load_settings(tmp_path, tmp_path / "state")


def test_ci_authorities_default_derives_from_legacy_ci_field(
    tmp_path: Path,
) -> None:
    """INFRA-333: an unset ``ci_authorities`` mirrors ``ci`` exactly."""

    (tmp_path / "config").mkdir()
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    base = (
        "    linear_team: ENG\n"
        "    repo_path: /tmp/x\n"
        "    integration_branch: main\n"
        "    github_repo: owner/x\n"
    )
    (tmp_path / "config/projects.yaml").write_text(
        f"projects:\n  quiet:\n{base}    ci: none\n  strict:\n{base}",
        encoding="utf-8",
    )
    settings = load_settings(tmp_path, tmp_path / "state")
    assert settings.projects["quiet"].ci_authorities == ()
    assert settings.projects["strict"].ci_authorities == ("circleci",)


def test_ci_authorities_parses_an_explicit_set_including_github_actions(
    tmp_path: Path,
) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    base = (
        "    linear_team: ENG\n"
        "    repo_path: /tmp/x\n"
        "    integration_branch: main\n"
        "    github_repo: owner/x\n"
    )
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        f"  both:\n{base}"
        "    ci_authorities: [circleci, github_actions]\n",
        encoding="utf-8",
    )
    settings = load_settings(tmp_path, tmp_path / "state")
    assert settings.projects["both"].ci_authorities == (
        "circleci",
        "github_actions",
    )
    # ``ci`` keeps its default ("circleci") -- consistent, since
    # "circleci" is among the declared authorities.
    assert settings.projects["both"].ci == "circleci"


def test_ci_authorities_parses_github_pull_request_beside_circleci(
    tmp_path: Path,
) -> None:
    """INFRA-550: the PR-checks authority is an opt-in ``ci_authorities``
    member next to CircleCI (the pr2-reboot activation shape)."""

    (tmp_path / "config").mkdir()
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    base = (
        "    linear_team: ENG\n"
        "    repo_path: /tmp/x\n"
        "    integration_branch: main\n"
        "    github_repo: owner/x\n"
    )
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        f"  pr:\n{base}"
        "    ci: circleci\n"
        "    ci_authorities: [circleci, github_pull_request]\n"
        "    ci_non_blocking_workflows:\n"
        '      - "Destroy Preview Environments"\n',
        encoding="utf-8",
    )
    settings = load_settings(tmp_path, tmp_path / "state")
    assert settings.projects["pr"].ci_authorities == (
        "circleci",
        "github_pull_request",
    )
    assert settings.projects["pr"].ci_non_blocking_workflows == (
        "Destroy Preview Environments",
    )


def test_ci_non_blocking_workflows_defaults_to_empty(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        "    repo_path: /tmp/x\n"
        "    integration_branch: main\n"
        "    github_repo: owner/x\n",
        encoding="utf-8",
    )
    settings = load_settings(tmp_path, tmp_path / "state")
    assert settings.projects["demo"].ci_non_blocking_workflows == ()


def test_ci_non_blocking_workflows_parses_a_declared_list(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  pr2-reboot:\n"
        "    linear_team: ENG\n"
        "    repo_path: /tmp/pr2\n"
        "    integration_branch: main\n"
        "    github_repo: owner/pr2-reboot\n"
        "    ci_non_blocking_workflows:\n"
        '      - "Preview Deployment (Mission Control)"\n',
        encoding="utf-8",
    )
    settings = load_settings(tmp_path, tmp_path / "state")
    assert settings.projects["pr2-reboot"].ci_non_blocking_workflows == (
        "Preview Deployment (Mission Control)",
    )


def test_ci_authorities_github_only_is_refused_pending_agnostic_custody(
    tmp_path: Path,
) -> None:
    """INFRA-333 bounded fix: ``ci: none`` + a GitHub-only authority set.

    is refused at load time rather than accepted. Every
    ``ci_policy(...) == "circleci"`` custody gate (reviews.py,
    reconcile.py) is still keyed on the legacy ``ci`` field alone, so a
    project declaring only ``github_actions`` as an authority would
    settle its review at merge time and lose post-merge acceptance --
    this is refused, named for INFRA-333, until custody itself reads
    ``ci_authorities``.
    """

    (tmp_path / "config").mkdir()
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    base = (
        "    linear_team: ENG\n"
        "    repo_path: /tmp/x\n"
        "    integration_branch: main\n"
        "    github_repo: owner/x\n"
    )
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        f"  gha_only:\n{base}"
        "    ci: none\n"
        "    ci_authorities: [github_actions]\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="INFRA-333"):
        load_settings(tmp_path, tmp_path / "state")


def test_ci_authorities_contradicting_legacy_ci_is_refused(
    tmp_path: Path,
) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    base = (
        "    linear_team: ENG\n"
        "    repo_path: /tmp/x\n"
        "    integration_branch: main\n"
        "    github_repo: owner/x\n"
    )
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        f"  bad:\n{base}"
        "    ci: none\n"
        "    ci_authorities: [circleci]\n",
        encoding="utf-8",
    )
    # A non-empty ci_authorities with ci: none is refused by the
    # INFRA-333 bounded-fix check before the older agreement check is
    # even reached.
    with pytest.raises(ValueError, match="INFRA-333"):
        load_settings(tmp_path, tmp_path / "state")

    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        f"  bad2:\n{base}"
        "    ci: circleci\n"
        "    ci_authorities: [github_actions]\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="ci must be 'none'"):
        load_settings(tmp_path, tmp_path / "state")


def test_ci_authorities_rejects_an_unknown_authority_name(
    tmp_path: Path,
) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  odd:\n"
        "    linear_team: ENG\n"
        "    repo_path: /tmp/x\n"
        "    integration_branch: main\n"
        "    github_repo: owner/x\n"
        "    ci_authorities: [jenkins]\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        load_settings(tmp_path, tmp_path / "state")


def test_self_host_defaults_false_and_parses_true(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    base = (
        "    linear_team: ENG\n"
        "    repo_path: /tmp/x\n"
        "    integration_branch: main\n"
        "    github_repo: owner/x\n"
    )
    (tmp_path / "config/projects.yaml").write_text(
        f"projects:\n  quiet:\n{base}  loud:\n{base}    self_host: true\n",
        encoding="utf-8",
    )
    settings = load_settings(tmp_path, tmp_path / "state")
    assert settings.projects["quiet"].self_host is False
    assert settings.projects["loud"].self_host is True


def test_long_wait_child_guidance_defaults_false_and_parses_true(
    tmp_path: Path,
) -> None:
    """INFRA-554: the opt-in long-wait child guidance flag defaults
    ``False`` for every existing project and parses ``True`` only when a
    project sets it explicitly."""

    (tmp_path / "config").mkdir()
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    base = (
        "    linear_team: ENG\n"
        "    repo_path: /tmp/x\n"
        "    integration_branch: main\n"
        "    github_repo: owner/x\n"
    )
    (tmp_path / "config/projects.yaml").write_text(
        f"projects:\n  quiet:\n{base}  loud:\n{base}"
        "    long_wait_child_guidance: true\n",
        encoding="utf-8",
    )
    settings = load_settings(tmp_path, tmp_path / "state")
    assert settings.projects["quiet"].long_wait_child_guidance is False
    assert settings.projects["loud"].long_wait_child_guidance is True


def test_project_config_still_forbids_unknown_fields(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\n", encoding="utf-8"
    )
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        "    repo_path: /tmp/demo\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n"
        "    unexpected_field: true\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        load_settings(tmp_path, tmp_path / "state")


def _write_minimal_config(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        "    repo_path: /tmp/demo\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\n", encoding="utf-8"
    )


def test_hermes_wake_command_loads_from_config(tmp_path: Path) -> None:
    _write_minimal_config(tmp_path)
    (tmp_path / "config/hermes.yaml").write_text(
        "wake_command:\n  - /usr/local/bin/hermes-notify\n  - --wake\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.hermes is not None
    assert settings.hermes.wake_command == [
        "/usr/local/bin/hermes-notify",
        "--wake",
    ]


def test_absent_hermes_config_leaves_direct_delivery_off(
    tmp_path: Path,
) -> None:
    _write_minimal_config(tmp_path)

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.hermes is None


def test_hermes_wake_command_must_not_be_empty(tmp_path: Path) -> None:
    _write_minimal_config(tmp_path)
    (tmp_path / "config/hermes.yaml").write_text(
        "wake_command: []\n", encoding="utf-8"
    )

    with pytest.raises(ValueError):
        load_settings(tmp_path, tmp_path / "state")


def test_legacy_wake_command_only_resolves_to_a_command_target(
    tmp_path: Path,
) -> None:
    # INFRA-181: byte-compatible resolution for existing deployments --
    # a bare wake_command with no wake_target resolves to a "command"
    # target with require_ack False, so today's exit-zero-is-delivery
    # contract is unchanged.
    _write_minimal_config(tmp_path)
    (tmp_path / "config/hermes.yaml").write_text(
        "wake_command:\n  - /usr/local/bin/hermes-notify\n", encoding="utf-8"
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.hermes is not None
    target = settings.hermes.wake_target
    assert target is not None
    assert target.kind == "command"
    assert target.require_ack is False
    assert target.session_name is None
    assert target.resignal_after_seconds == 300


def test_orchestrator_surface_wake_target_defaults(tmp_path: Path) -> None:
    _write_minimal_config(tmp_path)
    (tmp_path / "config/hermes.yaml").write_text(
        "wake_target:\n  kind: orchestrator-surface\n", encoding="utf-8"
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.hermes is not None
    assert settings.hermes.wake_command is None
    target = settings.hermes.wake_target
    assert target is not None
    assert target.kind == "orchestrator-surface"
    assert target.require_ack is True
    assert target.session_name is None
    assert target.resignal_after_seconds == 300


def test_orchestrator_surface_wake_target_accepts_overrides(
    tmp_path: Path,
) -> None:
    _write_minimal_config(tmp_path)
    (tmp_path / "config/hermes.yaml").write_text(
        "wake_target:\n"
        "  kind: orchestrator-surface\n"
        "  session_name: orch\n"
        "  require_ack: false\n"
        "  resignal_after_seconds: 60\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    target = settings.hermes.wake_target
    assert target.session_name == "orch"
    assert target.require_ack is False
    assert target.resignal_after_seconds == 60


def test_command_wake_target_requires_wake_command(tmp_path: Path) -> None:
    _write_minimal_config(tmp_path)
    (tmp_path / "config/hermes.yaml").write_text(
        "wake_target:\n  kind: command\n", encoding="utf-8"
    )

    with pytest.raises(ValueError):
        load_settings(tmp_path, tmp_path / "state")


def test_wake_target_rejects_a_bad_session_name(tmp_path: Path) -> None:
    _write_minimal_config(tmp_path)
    (tmp_path / "config/hermes.yaml").write_text(
        "wake_target:\n"
        "  kind: orchestrator-surface\n"
        "  session_name: 'has a space'\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError):
        load_settings(tmp_path, tmp_path / "state")


def test_hermes_config_requires_wake_command_or_wake_target(
    tmp_path: Path,
) -> None:
    _write_minimal_config(tmp_path)
    (tmp_path / "config/hermes.yaml").write_text("", encoding="utf-8")

    with pytest.raises(ValueError):
        load_settings(tmp_path, tmp_path / "state")


def test_cmux_cli_loads_from_optional_config(tmp_path: Path) -> None:
    _write_minimal_config(tmp_path)
    (tmp_path / "config/cmux.yaml").write_text(
        "cli:\n  - /Applications/cmux.app/Contents/Resources/bin/cmux\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.cmux is not None
    assert settings.cmux.cli == [
        "/Applications/cmux.app/Contents/Resources/bin/cmux"
    ]


def test_absent_cmux_config_disables_terminal_visibility(
    tmp_path: Path,
) -> None:
    _write_minimal_config(tmp_path)

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.cmux is None


def test_cmux_config_rejects_unknown_or_secret_like_keys(
    tmp_path: Path,
) -> None:
    _write_minimal_config(tmp_path)
    (tmp_path / "config/cmux.yaml").write_text(
        "cli:\n  - cmux\nsocket_password: nope\n", encoding="utf-8"
    )

    with pytest.raises(ValueError):
        load_settings(tmp_path, tmp_path / "state")


def test_project_path_resolving_to_an_issue_worktree_is_refused(
    tmp_path: Path,
) -> None:
    # A linked git worktree is exactly the checkout that issue cleanup
    # later removes; pinning the durable project path (lead cwd, cmux
    # workspace cwd, resource sampling target) to it must fail closed
    # at settings load, keeping the stable checkout the only anchor.
    from tests.test_migration_env import make_linked_worktree

    _, linked = make_linked_worktree(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {linked}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="worktree"):
        load_settings(tmp_path, tmp_path / "state")


def test_the_stable_primary_checkout_is_accepted(tmp_path: Path) -> None:
    from tests.test_migration_env import make_linked_worktree

    primary, _ = make_linked_worktree(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {primary}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\n", encoding="utf-8"
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.projects["demo"].repo_path == primary


# --- resource_sample_freshness_minutes (INFRA-199 Finding 2) ---------------


def test_resource_sample_freshness_minutes_default(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\n", encoding="utf-8"
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    # Tight enough that a stalled sampler cannot keep authorizing new
    # work, loose enough to absorb a couple of missed ~30s ticks — a
    # small multiple of the sampling cadence, far short of the 24h
    # retention window.
    assert settings.policy.resource_sample_freshness_minutes == 5


def test_resource_sample_freshness_minutes_is_configurable(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nresource_sample_freshness_minutes: 2\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.policy.resource_sample_freshness_minutes == 2


def test_resource_sample_freshness_minutes_rejects_out_of_range_values() -> None:
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"resource_sample_freshness_minutes": 0})
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"resource_sample_freshness_minutes": 61})


# --- scratch_start_head_window_minutes (INFRA-585) --------------------------


def test_scratch_start_head_window_minutes_defaults_to_60() -> None:
    assert PolicyConfig().scratch_start_head_window_minutes == 60


def test_scratch_start_head_window_minutes_is_configurable() -> None:
    policy = PolicyConfig.model_validate({"scratch_start_head_window_minutes": 15})
    assert policy.scratch_start_head_window_minutes == 15


def test_scratch_start_head_window_minutes_rejects_out_of_range_values() -> None:
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"scratch_start_head_window_minutes": 0})
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"scratch_start_head_window_minutes": 10081})


# --- target_ack_timeout_minutes (INFRA-593) ---------------------------------


def test_target_ack_timeout_minutes_defaults_to_30() -> None:
    assert PolicyConfig().target_ack_timeout_minutes == 30


def test_target_ack_timeout_minutes_is_configurable() -> None:
    policy = PolicyConfig.model_validate({"target_ack_timeout_minutes": 90})
    assert policy.target_ack_timeout_minutes == 90


def test_target_ack_timeout_minutes_rejects_out_of_range_values() -> None:
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"target_ack_timeout_minutes": 0})
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"target_ack_timeout_minutes": 1441})


# --- channel retention policy (INFRA-255) -----------------------------------


def test_channel_retention_hours_defaults_to_24() -> None:
    policy = PolicyConfig()

    assert policy.channel_retention_hours == 24


def test_channel_retention_batch_defaults_to_5000() -> None:
    policy = PolicyConfig()

    assert policy.channel_retention_batch == 5000


def test_channel_retention_hours_is_configurable(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nchannel_retention_hours: 48\nchannel_retention_batch: 250\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.policy.channel_retention_hours == 48
    assert settings.policy.channel_retention_batch == 250


def test_channel_retention_hours_rejects_out_of_range_values() -> None:
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"channel_retention_hours": 0})
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"channel_retention_hours": 169})


def test_channel_retention_batch_rejects_out_of_range_values() -> None:
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"channel_retention_batch": 99})
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"channel_retention_batch": 100_001})


# --- worker strict MCP config (INFRA-556 Token S4) --------------------------


def test_worker_strict_mcp_config_defaults_false() -> None:
    policy = PolicyConfig()

    assert policy.worker_strict_mcp_config is False


def test_worker_strict_mcp_config_is_configurable(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nworker_strict_mcp_config: true\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.policy.worker_strict_mcp_config is True


def test_worker_strict_mcp_config_rejects_non_bool_values() -> None:
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"worker_strict_mcp_config": "yes-please"})


# --- Coordinator context ceiling (INFRA-553 Token S1) -----------------------


def test_coordinator_context_ceiling_defaults_false() -> None:
    policy = PolicyConfig()

    assert policy.coordinator_context_ceiling is False


def test_coordinator_context_ceiling_is_configurable(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\ncoordinator_context_ceiling: true\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.policy.coordinator_context_ceiling is True


def test_coordinator_context_ceiling_rejects_non_bool_values() -> None:
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"coordinator_context_ceiling": "yes-please"})


def test_coordinator_context_ceiling_is_independent_of_lead_ceiling() -> None:
    """The new flag only decides whether the Coordinator's separate
    launch boundary carries a ceiling at all -- the ceiling VALUE
    itself is still ``lead_context_ceiling_tokens`` (INFRA-436), shared
    with the Builder. Toggling the new flag must never change that
    value."""

    off = PolicyConfig(coordinator_context_ceiling=False)
    on = PolicyConfig(coordinator_context_ceiling=True)

    assert off.lead_context_ceiling_tokens == on.lead_context_ceiling_tokens


# --- role drift reconciler opt-in (INFRA-579 S10) ----------------------------


def test_role_drift_reconcile_defaults_to_no_project() -> None:
    assert PolicyConfig().role_drift_reconcile == ()
    # Backward compatible: the old ``false`` still means "off everywhere".
    assert PolicyConfig(role_drift_reconcile=False).role_drift_reconcile == ()


def _role_drift_repo(tmp_path: Path, value: str) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n"
        "  other:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/other\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        f"mode: observe\nrole_drift_reconcile: {value}\n",
        encoding="utf-8",
    )


def test_role_drift_reconcile_is_opted_into_per_project(tmp_path: Path) -> None:
    """INFRA-579 S10 (correction e677d58a packet 2): the reconciler is
    opt-in PER PROJECT -- the policy lists the project keys it drives."""

    _role_drift_repo(tmp_path, "[demo]")

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.policy.role_drift_reconcile == ("demo",)


def test_role_drift_reconcile_refuses_an_unregistered_project(
    tmp_path: Path,
) -> None:
    _role_drift_repo(tmp_path, "[demo, typo]")

    with pytest.raises(ValueError, match=r"role_drift_reconcile.*typo"):
        load_settings(tmp_path, tmp_path / "state")


def test_role_drift_reconcile_refuses_the_old_global_true(tmp_path: Path) -> None:
    """``true`` would silently enable every project; it is refused with
    the per-project form named, never guessed."""

    _role_drift_repo(tmp_path, "true")

    with pytest.raises(
        ValueError, match=r"per project.*role_drift_reconcile: \[demo\]"
    ):
        load_settings(tmp_path, tmp_path / "state")


def test_role_drift_reconcile_rejects_non_list_values() -> None:
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"role_drift_reconcile": "yes-please"})


# --- throughput policy as data (INFRA-215 controls plan Task 2) ------------


def test_throughput_policy_defaults() -> None:
    policy = PolicyConfig()
    assert policy.throughput.max_slices == 6
    assert policy.throughput.refill_on_child_completion is True
    assert policy.throughput.candidate_cadence == "issue-sized"
    assert policy.throughput.candidate_max_hold_minutes == 60
    assert policy.throughput.lead_context_read == "one-read"
    assert policy.throughput.child_return == "commit-ready"
    assert policy.throughput.rotate_context_tokens == 250_000
    assert policy.throughput.serialized_command_classes == ("typecheck",)


def test_throughput_policy_round_trips_through_load_settings(
    tmp_path: Path,
) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\n"
        "throughput:\n"
        "  max_slices: 4\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.policy.throughput.max_slices == 4
    # Untouched fields keep their defaults.
    assert settings.policy.throughput.refill_on_child_completion is True
    assert settings.policy.throughput.serialized_command_classes == (
        "typecheck",
    )


def test_throughput_policy_rejects_max_slices_above_the_contract_cap() -> None:
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"throughput": {"max_slices": 7}})


def test_throughput_policy_forbids_unknown_keys() -> None:
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"throughput": {"unexpected_field": True}})


def test_throughput_policy_rejects_empty_serialized_command_class() -> None:
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate(
            {"throughput": {"serialized_command_classes": [""]}}
        )
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate(
            {"throughput": {"serialized_command_classes": ["Typecheck"]}}
        )


def test_throughput_policy_is_a_standalone_pydantic_model() -> None:
    policy = ThroughputPolicy()
    assert policy.max_slices == 6


# --- PR2 efficiency findings (INFRA-215 comment 93bddd6a, 2026-09-07) ------


def test_throughput_policy_efficiency_finding_defaults() -> None:
    policy = PolicyConfig()
    assert policy.throughput.test_worker_cap == 4
    assert policy.throughput.typecheck_ownership == "producing-lane"
    assert policy.throughput.fixture_realism == "schema-shaped"
    assert policy.throughput.coupled_edits == "single-owner"
    assert policy.throughput.formatting_scope == "explicit-files"
    assert policy.throughput.rehearsal_database == "restore"


def test_throughput_policy_efficiency_findings_round_trip_through_load_settings(
    tmp_path: Path,
) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\n"
        "throughput:\n"
        "  test_worker_cap: 8\n"
        "  rehearsal_database: template-clone\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.policy.throughput.test_worker_cap == 8
    assert settings.policy.throughput.rehearsal_database == "template-clone"
    # Untouched fields keep their defaults.
    assert settings.policy.throughput.typecheck_ownership == "producing-lane"
    assert settings.policy.throughput.fixture_realism == "schema-shaped"
    assert settings.policy.throughput.coupled_edits == "single-owner"
    assert settings.policy.throughput.formatting_scope == "explicit-files"


def test_throughput_policy_rejects_test_worker_cap_zero() -> None:
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"throughput": {"test_worker_cap": 0}})


def test_throughput_policy_rejects_unknown_rehearsal_database_literal() -> None:
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate(
            {"throughput": {"rehearsal_database": "snapshot"}}
        )


# --- policy.experiments (INFRA-215) ---------------------------------------


def test_experiments_config_defaults_to_empty() -> None:
    policy = PolicyConfig()
    assert policy.experiments == {}


def test_experiments_config_round_trips_through_load_settings_for_two_projects(
    tmp_path: Path,
) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  polysizer:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path / 'polysizer'}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/polysizer\n"
        "  agent-orchestration:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path / 'agent-orchestration'}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/agent-orchestration\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\n"
        "experiments:\n"
        "  polysizer:\n"
        "    experiment_id: pr2-throughput\n"
        "    variant_id: variant-a\n"
        "  agent-orchestration:\n"
        "    experiment_id: pr2-throughput\n"
        "    variant_id: variant-b\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.policy.experiments["polysizer"] == ProjectExperiment(
        experiment_id="pr2-throughput", variant_id="variant-a"
    )
    assert settings.policy.experiments["agent-orchestration"] == ProjectExperiment(
        experiment_id="pr2-throughput", variant_id="variant-b"
    )


def test_experiments_config_refuses_an_unregistered_project(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  polysizer:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path / 'polysizer'}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/polysizer\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\n"
        "experiments:\n"
        "  no-such-project:\n"
        "    experiment_id: pr2-throughput\n"
        "    variant_id: variant-a\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="no-such-project"):
        load_settings(tmp_path, tmp_path / "state")


def test_experiments_config_rejects_the_reserved_ordinary_experiment_id() -> None:
    with pytest.raises(ValidationError):
        ProjectExperiment(experiment_id="ordinary", variant_id="variant-a")


def test_experiments_config_rejects_the_reserved_ordinary_variant_id() -> None:
    with pytest.raises(ValidationError):
        ProjectExperiment(experiment_id="pr2-throughput", variant_id="baseline")


def test_experiments_config_rejects_a_malformed_id() -> None:
    with pytest.raises(ValidationError):
        ProjectExperiment(experiment_id="not a valid id", variant_id="variant-a")
    with pytest.raises(ValidationError):
        ProjectExperiment(experiment_id="", variant_id="variant-a")
    with pytest.raises(ValidationError):
        ProjectExperiment(experiment_id="pr2-throughput", variant_id="")


def test_experiments_config_forbids_unknown_keys() -> None:
    with pytest.raises(ValidationError):
        ProjectExperiment.model_validate(
            {
                "experiment_id": "pr2-throughput",
                "variant_id": "variant-a",
                "unexpected_field": True,
            }
        )


def _minimal_repo(tmp_path: Path) -> Path:
    config = tmp_path / "config"
    config.mkdir()
    (config / "projects.yaml").write_text("projects: {}\n", encoding="utf-8")
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    return tmp_path


def test_settings_resolve_legacy_role_bindings_without_roles_yaml(
    tmp_path: Path,
) -> None:
    settings = load_settings(_minimal_repo(tmp_path))

    implementer = settings.roles.resolve("pr2", "implementer")
    assert implementer.runtime == "claude-code"
    assert implementer.max_slices == 6
    assert settings.roles.resolve(None, "orchestrator").runtime == "hermes"
    assert settings.roles.resolve("pr2", "merger").runtime == "codex"


def test_settings_load_per_project_role_overrides_from_roles_yaml(
    tmp_path: Path,
) -> None:
    repo = _minimal_repo(tmp_path)
    (repo / "config/roles.yaml").write_text(
        "projects:\n  pr2:\n    merger:\n      model: gpt-5.6-mini\n"
        "  demo:\n    implementer:\n      model: opus\n      max_slices: 2\n",
        encoding="utf-8",
    )

    settings = load_settings(repo)

    assert settings.roles.resolve("pr2", "merger").model == "gpt-5.6-mini"
    assert settings.roles.resolve("demo", "implementer").model == "opus"
    assert settings.roles.resolve("demo", "implementer").max_slices == 2
    # An unmentioned project keeps the legacy defaults.
    assert settings.roles.resolve("other", "merger").model == "gpt-5.6-sol"


def test_settings_reject_role_bindings_missing_required_capabilities(
    tmp_path: Path,
) -> None:
    repo = _minimal_repo(tmp_path)
    (repo / "config/roles.yaml").write_text(
        "projects:\n  pr2:\n    merger:\n      runtime: hermes\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=r"merge|git-write"):
        load_settings(repo)


def test_settings_load_role_prompt_file_skills_and_goal_from_roles_yaml(
    tmp_path: Path,
) -> None:
    repo = _minimal_repo(tmp_path)
    (repo / "config/roles.yaml").write_text(
        "orchestrator:\n"
        "  prompt_file: claude-orchestrator.md\n"
        "  required_skills: [superpowers:portfolio]\n"
        "  goal: keep every lane moving\n"
        "projects:\n"
        "  pr2:\n"
        "    implementer:\n"
        "      prompt_file: custom-lead.md\n"
        "      required_skills: [superpowers:testing]\n"
        "      optional_skills: [superpowers:refactor]\n"
        "      goal: ship the pr2 slice\n",
        encoding="utf-8",
    )

    settings = load_settings(repo)

    implementer = settings.roles.resolve("pr2", "implementer")
    assert implementer.prompt_file == "custom-lead.md"
    assert implementer.required_skills == ("superpowers:testing",)
    assert implementer.optional_skills == ("superpowers:refactor",)
    assert implementer.goal == "ship the pr2 slice"

    orchestrator = settings.roles.resolve(None, "orchestrator")
    assert orchestrator.prompt_file == "claude-orchestrator.md"
    assert orchestrator.required_skills == ("superpowers:portfolio",)
    assert orchestrator.goal == "keep every lane moving"

    # An unmentioned project keeps the unconfigured defaults.
    other = settings.roles.resolve("other", "implementer")
    assert other.prompt_file is None
    assert other.required_skills == ()
    assert other.goal is None


def test_settings_without_roles_yaml_leaves_new_role_inputs_unconfigured(
    tmp_path: Path,
) -> None:
    settings = load_settings(_minimal_repo(tmp_path))

    implementer = settings.roles.resolve("pr2", "implementer")
    merger = settings.roles.resolve("pr2", "merger")
    orchestrator = settings.roles.resolve(None, "orchestrator")

    for binding in (implementer, merger, orchestrator):
        assert binding.prompt_file is None
        assert binding.required_skills == ()
        assert binding.optional_skills == ()
        assert binding.goal is None


def test_settings_reject_role_bindings_with_duplicate_skill(
    tmp_path: Path,
) -> None:
    repo = _minimal_repo(tmp_path)
    (repo / "config/roles.yaml").write_text(
        "projects:\n"
        "  pr2:\n"
        "    implementer:\n"
        "      required_skills: [superpowers:testing, superpowers:testing]\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="duplicates"):
        load_settings(repo)


def test_settings_reject_role_bindings_with_bad_prompt_file_path(
    tmp_path: Path,
) -> None:
    repo = _minimal_repo(tmp_path)
    (repo / "config/roles.yaml").write_text(
        "projects:\n"
        "  pr2:\n"
        "    implementer:\n"
        "      prompt_file: ../escape.md\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="prompt_file"):
        load_settings(repo)


# --- INFRA-254: version-2 declarative role topology ------------------


def _topology_repo(tmp_path: Path) -> Path:
    """A minimal repo registering both live projects (agent-orchestration,
    pr2) -- the exact pair the shipped ``config/roles.yaml`` assigns
    roles to."""

    config = tmp_path / "config"
    config.mkdir()
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  agent-orchestration:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/agent-orchestration\n"
        "  pr2:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/pr2\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    return tmp_path


_TOPOLOGY_TEMPLATES = """\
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
    purpose: Project development lead/Implementer
    runtime: claude-code
    model: fable
    model_tier: fable
    profile_constraint: "max-*"
    max_children: 6
    max_slices: 6
    visible_panel: true
    role_package: project-implementer-v1
    policy_ref: throughput
    wake_route: channel
  harness-lead:
    kind: harness
    purpose: Harness/test lead
    runtime: claude-code
    model: fable
    model_tier: fable
    profile_constraint: "max-*"
    max_children: 6
    max_slices: 6
    visible_panel: true
    role_package: harness-lead-v1
    policy_ref: throughput
    wake_route: channel
  merger:
    kind: merger
    purpose: Bounded merger/reviewer
    runtime: codex
    model: gpt-5.6-sol
    visible_panel: true
    role_package: bounded-merger-v1
    wake_route: none
    claims: [exclusive:merge-queue]
"""

_TOPOLOGY_ASSIGNMENTS = """\
assignments:
  - project: null
    role: orchestrator
    required: true
    lane_role: orchestrator
  - project: agent-orchestration
    role: implementer
    required: true
    lane_role: development
  - project: agent-orchestration
    role: harness-lead
    required: false
    lane_role: harness
  - project: agent-orchestration
    role: merger
    required: true
    lane_role: merger
  - project: pr2
    role: implementer
    required: true
    lane_role: development
  - project: pr2
    role: harness-lead
    required: false
    lane_role: harness
  - project: pr2
    role: merger
    required: true
    lane_role: merger
"""

TOPOLOGY_YAML = "version: 2\n" + _TOPOLOGY_TEMPLATES + _TOPOLOGY_ASSIGNMENTS


def test_settings_loads_version2_topology_with_legacy_default_parity(
    tmp_path: Path,
) -> None:
    """INFRA-254 parity requirement: shipping the version-2 topology must
    never change live behavior -- every resolved binding stays exactly
    the legacy default for orchestrator/implementer/merger."""

    from hermes_orchestrator.role_bindings import RoleBindingsConfig

    repo = _topology_repo(tmp_path)
    (repo / "config/roles.yaml").write_text(TOPOLOGY_YAML, encoding="utf-8")

    settings = load_settings(repo)

    assert isinstance(settings.topology, DesiredTopology)
    legacy = RoleBindingsConfig()
    assert settings.roles.resolve(None, "orchestrator") == legacy.resolve(
        None, "orchestrator"
    )
    for project in ("agent-orchestration", "pr2"):
        assert settings.roles.resolve(project, "implementer") == legacy.resolve(
            project, "implementer"
        )
        assert settings.roles.resolve(project, "merger") == legacy.resolve(
            project, "merger"
        )


def test_settings_version2_topology_never_raises_and_falls_back_to_legacy(
    tmp_path: Path,
) -> None:
    """INFRA-254 production correction (2026-09-07 21:20Z incident): a
    broken version-2 ``config/roles.yaml`` must never take
    ``load_settings`` down -- it falls back to the untouched legacy
    ``RoleBindingsConfig()`` defaults, leaves ``Settings.topology`` unset,
    and records every diagnostic (collected together, never one at a
    time) on ``Settings.topology_error`` for callers to surface loudly."""

    from hermes_orchestrator.role_bindings import RoleBindingsConfig

    repo = _topology_repo(tmp_path)
    broken = (
        "version: 2\n"
        "templates:\n"
        "  merger:\n"
        "    kind: merger\n"
        "    purpose: Bounded merger/reviewer\n"
        "    runtime: codex\n"
        "    model: gpt-5.6-sol\n"
        "    role_package: bounded-merger-v1\n"
        "    wake_route: none\n"
        "assignments:\n"
        "  - project: ghost-project\n"
        "    role: merger\n"
        "    required: true\n"
        "    lane_role: merger\n"
    )
    (repo / "config/roles.yaml").write_text(broken, encoding="utf-8")

    settings = load_settings(repo)

    assert settings.topology is None
    assert settings.topology_error is not None
    assert "unknown project 'ghost-project'" in settings.topology_error
    assert "agent-orchestration" in settings.topology_error
    assert "implementer" in settings.topology_error
    assert "pr2" in settings.topology_error
    assert "merger" in settings.topology_error

    legacy = RoleBindingsConfig()
    assert settings.roles.resolve(None, "orchestrator") == legacy.resolve(
        None, "orchestrator"
    )
    for project in ("agent-orchestration", "pr2"):
        assert settings.roles.resolve(project, "implementer") == legacy.resolve(
            project, "implementer"
        )
        assert settings.roles.resolve(project, "merger") == legacy.resolve(
            project, "merger"
        )


#: INFRA-417: the projects the committed ``config/roles.yaml`` assigns --
#: the daemon config root's project registry.
_COMMITTED_TOPOLOGY_PROJECTS = (
    "agent-orchestration",
    "harness-runtime-environments",
    "harness-delivery-migration",
    "harness-lab",
    "pr2-reboot",
)


def test_settings_production_shaped_committed_roles_yaml_covers_harness_lab(
    tmp_path: Path,
) -> None:
    """The COMMITTED ``config/roles.yaml`` (read from the repo, not a
    copy) must load cleanly against the production-shaped combination
    that took the daemon down on 2026-09-07 21:20Z: a ``projects.yaml``
    naming every project the file assigns, harness-lab included.

    INFRA-417: the committed file mirrors the daemon config root -- five
    projects, one implementer template pinned to the ``max-d`` profile
    alias, and every merger on the ``claude-merger`` (claude-code)
    template. The Codex merger template survives unused."""

    from hermes_orchestrator.role_bindings import RoleBindingsConfig

    repo = tmp_path
    config = repo / "config"
    config.mkdir()
    (config / "projects.yaml").write_text(
        "projects:\n"
        + "".join(
            f"  {alias}:\n"
            "    linear_team: ENG\n"
            f"    repo_path: {tmp_path}\n"
            "    integration_branch: main\n"
            f"    github_repo: owner/{alias}\n"
            for alias in _COMMITTED_TOPOLOGY_PROJECTS
        ),
        encoding="utf-8",
    )
    (config / "profiles.yaml").write_text(
        "profiles:\n"
        "  - alias: max-d\n"
        f"    config_dir: {tmp_path / 'claude-max-d'}\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")

    committed_roles = (
        Path(__file__).resolve().parents[1] / "config" / "roles.yaml"
    )
    (config / "roles.yaml").write_text(
        committed_roles.read_text(encoding="utf-8"), encoding="utf-8"
    )

    settings = load_settings(repo)

    assert settings.topology_error is None
    assert isinstance(settings.topology, DesiredTopology)
    assert settings.topology.for_project("harness-lab")

    # INFRA-287: the committed file's operator-approved Coordinator
    # workspace identity resolves, and never disturbs the byte-for-byte
    # legacy parity this test already asserted before this field
    # existed (``to_role_bindings`` ignores ``workspace:`` entirely).
    assert settings.coordinator_workspace is not None
    assert settings.coordinator_workspace.name == "harness-architecture-coordinator"
    assert (
        settings.coordinator_workspace.session_name
        == "harness-architecture-coordinator"
    )
    assert settings.coordinator_workspace.title == "Harness Architecture Coordinator"

    legacy = RoleBindingsConfig()
    assert settings.roles.resolve(None, "orchestrator") == legacy.resolve(
        None, "orchestrator"
    )
    for project in _COMMITTED_TOPOLOGY_PROJECTS:
        if project != "pr2-reboot":
            # INFRA-476: the implementer template is on ``opus`` now, so
            # the launch model is the ONE field that deliberately
            # departs from the legacy facade's ``fable`` default (which
            # is untouched -- an unconfigured deployment keeps resolving
            # exactly what it always did). Everything else must still
            # match field for field.
            implementer = settings.roles.resolve(project, "implementer")
            legacy_implementer = legacy.resolve(project, "implementer")
            assert implementer.model == "opus"
            assert legacy_implementer.model == "fable"
            assert implementer == legacy_implementer.model_copy(
                update={"model": "opus"}
            )
        # INFRA-417: Codex is gone -- no project's merger resolves to the
        # legacy Codex default any more.
        merger = settings.roles.resolve(project, "merger")
        assert (merger.runtime, merger.model) == ("claude-code", "claude-fable-5-1")
        assert merger != legacy.resolve(project, "merger")


def test_settings_invalid_version2_topology_names_harness_lab_and_falls_back(
    tmp_path: Path,
) -> None:
    """Reproduces the 2026-09-07 21:20Z incident directly: a version-2
    topology that never heard of ``harness-lab`` (no ``defaults:``,
    no explicit assignment for it) deployed into a config root whose
    ``projects.yaml`` configures it. ``load_settings`` must not raise --
    ``topology_error`` names harness-lab and roles still resolve to
    legacy defaults everywhere."""

    from hermes_orchestrator.role_bindings import RoleBindingsConfig

    repo = _topology_repo(tmp_path)
    (repo / "config/projects.yaml").write_text(
        "projects:\n"
        "  agent-orchestration:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/agent-orchestration\n"
        "  pr2:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/pr2\n"
        "  harness-lab:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/harness-lab\n",
        encoding="utf-8",
    )
    # No `defaults:` and no harness-lab assignments -- exactly the
    # pre-correction shape that took the daemon down.
    (repo / "config/roles.yaml").write_text(TOPOLOGY_YAML, encoding="utf-8")

    settings = load_settings(repo)

    assert settings.topology is None
    assert settings.topology_error is not None
    assert "harness-lab" in settings.topology_error
    assert "missing required role kind" in settings.topology_error

    legacy = RoleBindingsConfig()
    for project in ("agent-orchestration", "pr2", "harness-lab"):
        assert settings.roles.resolve(project, "implementer") == legacy.resolve(
            project, "implementer"
        )
        assert settings.roles.resolve(project, "merger") == legacy.resolve(
            project, "merger"
        )


def test_settings_legacy_roles_yaml_still_leaves_topology_none(
    tmp_path: Path,
) -> None:
    """A legacy (version-1) ``config/roles.yaml`` keeps ``Settings.topology``
    ``None`` and resolves role bindings byte-identically to before."""

    repo = _minimal_repo(tmp_path)
    (repo / "config/roles.yaml").write_text(
        "projects:\n  pr2:\n    merger:\n      model: gpt-5.6-mini\n",
        encoding="utf-8",
    )

    settings = load_settings(repo)

    assert settings.topology is None
    assert settings.roles.resolve("pr2", "merger").model == "gpt-5.6-mini"


# --- INFRA-287: coordinator workspace identity ------------------------


def _topology_yaml_with_orchestrator_workspace(workspace_yaml: str) -> str:
    """``TOPOLOGY_YAML``'s orchestrator template plus an inline
    ``workspace:`` block, spliced in right after its ``wake_route:``
    line (the only occurrence of that exact line in the fixture)."""

    marker = "    wake_route: orchestrator-surface\n"
    assert _TOPOLOGY_TEMPLATES.count(marker) == 1
    templates = _TOPOLOGY_TEMPLATES.replace(marker, marker + workspace_yaml, 1)
    return "version: 2\n" + templates + _TOPOLOGY_ASSIGNMENTS


_WORKSPACE_YAML = (
    "    workspace:\n"
    "      name: harness-architecture-coordinator\n"
    "      session_name: harness-architecture-coordinator\n"
    "      title: Harness Architecture Coordinator\n"
)


def test_settings_coordinator_workspace_resolves_from_configured_topology(
    tmp_path: Path,
) -> None:
    from hermes_orchestrator.role_topology import WorkspaceIdentity

    repo = _topology_repo(tmp_path)
    (repo / "config/roles.yaml").write_text(
        _topology_yaml_with_orchestrator_workspace(_WORKSPACE_YAML),
        encoding="utf-8",
    )

    settings = load_settings(repo)

    assert settings.topology_error is None
    assert settings.coordinator_workspace == WorkspaceIdentity(
        name="harness-architecture-coordinator",
        session_name="harness-architecture-coordinator",
        title="Harness Architecture Coordinator",
    )


def test_settings_coordinator_workspace_none_without_a_workspace_block(
    tmp_path: Path,
) -> None:
    repo = _topology_repo(tmp_path)
    (repo / "config/roles.yaml").write_text(TOPOLOGY_YAML, encoding="utf-8")

    settings = load_settings(repo)

    assert settings.topology_error is None
    assert settings.coordinator_workspace is None


def test_settings_malformed_workspace_block_raises_instead_of_falling_back(
    tmp_path: Path,
) -> None:
    """Unlike every OTHER kind of version-2 topology mistake (which
    falls back to legacy defaults and records ``topology_error``), a
    ``workspace:`` block that fails validation must never be silently
    replaced by the legacy ``orchestrator`` default -- ``load_settings``
    raises outright, carrying the diagnostics."""

    repo = _topology_repo(tmp_path)
    malformed_workspace_yaml = (
        "    workspace:\n"
        "      name: harness-architecture-coordinator\n"
        "      session_name: harness-architecture-coordinator\n"
        # title omitted -- malformed.
    )
    (repo / "config/roles.yaml").write_text(
        _topology_yaml_with_orchestrator_workspace(malformed_workspace_yaml),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Coordinator workspace identity"):
        load_settings(repo)


def test_settings_explicit_null_workspace_raises_instead_of_falling_back(
    tmp_path: Path,
) -> None:
    """An explicit ``workspace: null`` on the orchestrator template must
    fail closed through ``load_settings`` -- the same as any other
    malformed explicit ``workspace:`` block -- rather than being treated
    as a genuine omission and silently returning
    ``coordinator_workspace=None`` (Reviewer correction 2dc3c5a3,
    packet 2)."""

    repo = _topology_repo(tmp_path)
    (repo / "config/roles.yaml").write_text(
        _topology_yaml_with_orchestrator_workspace("    workspace:\n"),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Coordinator workspace identity"):
        load_settings(repo)


def test_settings_empty_workspace_block_raises_instead_of_falling_back(
    tmp_path: Path,
) -> None:
    """An explicit empty ``workspace: {}`` block must likewise fail
    closed rather than fall back to legacy defaults."""

    repo = _topology_repo(tmp_path)
    (repo / "config/roles.yaml").write_text(
        _topology_yaml_with_orchestrator_workspace("    workspace: {}\n"),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Coordinator workspace identity"):
        load_settings(repo)


def test_settings_non_orchestrator_explicit_null_workspace_raises(
    tmp_path: Path,
) -> None:
    """A present ``workspace`` key -- even an explicit ``null`` -- on a
    non-orchestrator template also fails closed through
    ``load_settings``, rather than being silently ignored."""

    repo = _topology_repo(tmp_path)
    marker = "    wake_route: channel\n"
    assert _TOPOLOGY_TEMPLATES.count(marker) == 2
    templates = _TOPOLOGY_TEMPLATES.replace(
        marker, marker + "    workspace:\n", 1
    )
    (repo / "config/roles.yaml").write_text(
        "version: 2\n" + templates + _TOPOLOGY_ASSIGNMENTS,
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Coordinator workspace identity"):
        load_settings(repo)


def test_settings_genuine_omission_keeps_legacy_defaults(tmp_path: Path) -> None:
    """A topology with no ``workspace:`` key anywhere keeps
    ``coordinator_workspace=None`` and loads cleanly -- genuine key
    absence is not conflated with an explicit malformed value."""

    repo = _topology_repo(tmp_path)
    (repo / "config/roles.yaml").write_text(TOPOLOGY_YAML, encoding="utf-8")

    settings = load_settings(repo)

    assert settings.topology_error is None
    assert settings.coordinator_workspace is None


def test_conflicting_orchestrator_workspace_identities_raises(tmp_path: Path) -> None:
    """Two global orchestrator assignments naming templates with
    DIFFERENT configured workspace identities is ambiguous and must
    raise rather than silently pick one.

    ``role_topology.load_topology`` itself already limits a valid
    topology to at most one global orchestrator assignment (every
    ``project: null`` assignment shares the single ``(None,
    "orchestrator")`` lane-ownership key, so a second one is always a
    "duplicate ownership" diagnostic) -- this test exercises
    ``config._coordinator_workspace_from_topology`` directly, against a
    hand-built ``DesiredTopology`` that bypasses that YAML-level
    validation, so the defensive check stays covered even though it is
    unreachable through ``load_settings`` today."""

    from hermes_orchestrator.config import _coordinator_workspace_from_topology
    from hermes_orchestrator.role_topology import (
        RoleAssignment,
        RoleTemplate,
        WorkspaceIdentity,
    )

    templates = {
        "orchestrator": RoleTemplate(
            name="orchestrator",
            kind="orchestrator",
            purpose="Global portfolio orchestrator",
            runtime="hermes",
            model="gpt-5.6-sol",
            role_package="portfolio-orchestrator-v1",
            visible_panel=True,
            wake_route="orchestrator-surface",
            workspace=WorkspaceIdentity(
                name="harness-architecture-coordinator",
                session_name="harness-architecture-coordinator",
                title="Harness Architecture Coordinator",
            ),
        ),
        "orchestrator-second": RoleTemplate(
            name="orchestrator-second",
            kind="orchestrator",
            purpose="Second global orchestrator",
            runtime="hermes",
            model="gpt-5.6-sol",
            role_package="portfolio-orchestrator-v1",
            visible_panel=True,
            wake_route="orchestrator-surface",
            workspace=WorkspaceIdentity(
                name="a-different-coordinator",
                session_name="a-different-coordinator",
                title="A Different Coordinator",
            ),
        ),
    }
    topology = DesiredTopology(
        version=2,
        templates=templates,
        assignments=(
            RoleAssignment(
                project_key=None,
                role="orchestrator",
                kind="orchestrator",
                required=True,
                lane_role="orchestrator",
            ),
            RoleAssignment(
                project_key=None,
                role="orchestrator-second",
                kind="orchestrator",
                required=True,
                lane_role="orchestrator",
            ),
        ),
    )

    with pytest.raises(
        ValueError, match="conflicting configured Coordinator workspace identities"
    ):
        _coordinator_workspace_from_topology(topology)


def test_settings_wake_target_session_name_conflicts_with_configured_workspace(
    tmp_path: Path,
) -> None:
    repo = _topology_repo(tmp_path)
    (repo / "config/roles.yaml").write_text(
        _topology_yaml_with_orchestrator_workspace(_WORKSPACE_YAML),
        encoding="utf-8",
    )
    (repo / "config/hermes.yaml").write_text(
        "wake_target:\n"
        "  kind: orchestrator-surface\n"
        "  session_name: some-other-session\n",
        encoding="utf-8",
    )

    with pytest.raises(
        ValueError,
        match="conflicts with the configured Coordinator workspace session",
    ):
        load_settings(repo)


def test_settings_wake_target_session_name_matching_configured_workspace_is_fine(
    tmp_path: Path,
) -> None:
    repo = _topology_repo(tmp_path)
    (repo / "config/roles.yaml").write_text(
        _topology_yaml_with_orchestrator_workspace(_WORKSPACE_YAML),
        encoding="utf-8",
    )
    (repo / "config/hermes.yaml").write_text(
        "wake_target:\n"
        "  kind: orchestrator-surface\n"
        "  session_name: harness-architecture-coordinator\n",
        encoding="utf-8",
    )

    settings = load_settings(repo)

    assert settings.coordinator_workspace is not None
    assert settings.hermes is not None
    assert settings.hermes.wake_target is not None
    assert (
        settings.hermes.wake_target.session_name
        == settings.coordinator_workspace.session_name
    )


def test_effective_config_snapshot_reads_back_hashes_policy_and_topology(
    tmp_path: Path,
) -> None:
    """INFRA-276: the startup read-back names every config file by
    exact content hash and the effective experiment cohort."""

    import hashlib

    from hermes_orchestrator.config import (
        EFFECTIVE_CONFIG_SCHEMA_VERSION,
        config_file_hashes,
        effective_config_snapshot,
    )

    config = tmp_path / "config"
    config.mkdir()
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  agent-orchestration:\n"
        "    linear_team: INFRA\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/harness\n",
        encoding="utf-8",
    )
    policies = (
        "mode: observe\n"
        "experiments:\n"
        "  agent-orchestration:\n"
        "    experiment_id: infra-262-lane-intent\n"
        "    variant_id: treatment\n"
    )
    (config / "policies.yaml").write_text(policies, encoding="utf-8")
    (config / "policies.local.yaml").write_text("mode: observe\n", encoding="utf-8")
    nested = config / "packages"
    nested.mkdir()
    (nested / "note.yaml").write_text("x: 1\n", encoding="utf-8")

    settings = load_settings(tmp_path)
    snapshot = effective_config_snapshot(settings)

    assert snapshot["schema_version"] == EFFECTIVE_CONFIG_SCHEMA_VERSION
    assert snapshot["repo_root"] == str(tmp_path.resolve())
    assert snapshot["hashes"] == config_file_hashes(tmp_path)
    assert set(snapshot["hashes"]) == {
        "config/policies.local.yaml",
        "config/policies.yaml",
        "config/projects.yaml",
        "config/packages/note.yaml",
    }
    assert (
        snapshot["hashes"]["config/policies.yaml"]
        == hashlib.sha256(policies.encode("utf-8")).hexdigest()
    )
    assert snapshot["policy"] == {
        "mode": "observe",
        "experiments": {
            "agent-orchestration": {
                "experiment_id": "infra-262-lane-intent",
                "variant_id": "treatment",
            }
        },
    }
    assert snapshot["topology"] == {
        "version": None,
        "error": None,
        "templates": [],
        "assignments": [],
    }
    # The read-back must survive the events journal's JSON encoding.
    import json

    assert json.loads(json.dumps(snapshot)) == snapshot


def test_effective_config_snapshot_carries_a_loaded_topology(
    tmp_path: Path,
) -> None:
    from hermes_orchestrator.config import effective_config_snapshot

    repo = _topology_repo(tmp_path)
    (repo / "config/roles.yaml").write_text(TOPOLOGY_YAML, encoding="utf-8")

    settings = load_settings(repo)
    snapshot = effective_config_snapshot(settings)

    assert settings.topology_error is None, settings.topology_error
    assert snapshot["topology"]["version"] == 2
    assert snapshot["topology"]["error"] is None
    assert snapshot["topology"]["templates"] == [
        "harness-lead",
        "implementer",
        "merger",
        "orchestrator",
    ]
    kinds = {
        (entry["project_key"], entry["kind"], entry["lane_role"])
        for entry in snapshot["topology"]["assignments"]
    }
    assert ("agent-orchestration", "implementer", "development") in kinds
    assert ("pr2", "merger", "merger") in kinds
    assert (None, "orchestrator", "orchestrator") in kinds
    assert "config/roles.yaml" in snapshot["hashes"]


def _preview_projects(tmp_path: Path, block: str) -> Path:
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    base = (
        "    linear_team: ENG\n"
        "    repo_path: /tmp/x\n"
        "    integration_branch: main\n"
        "    github_repo: owner/x\n"
    )
    (tmp_path / "config/projects.yaml").write_text(
        f"projects:\n  demo:\n{base}{block}", encoding="utf-8"
    )
    return tmp_path


def test_preview_defaults_to_none_and_parses_a_real_provider(tmp_path: Path) -> None:
    """INFRA-361 (Sol correction e2327a29 packet 1).

    The default is byte-compatible with every existing configuration --
    no preview obligation at all -- and a project that declares one must
    name the REAL provider its exact-head evidence is read from.
    """

    settings = load_settings(_preview_projects(tmp_path, ""), tmp_path / "state")
    assert settings.projects["demo"].preview == "none"

    settings = load_settings(
        _preview_projects(
            tmp_path,
            "    preview:\n"
            "      provider: github_deployment\n"
            "      environment: staging-preview\n",
        ),
        tmp_path / "state",
    )
    preview = settings.projects["demo"].preview
    assert preview.provider == "github_deployment"
    assert preview.environment == "staging-preview"

    settings = load_settings(
        _preview_projects(
            tmp_path,
            "    preview:\n"
            "      provider: github_status\n"
            "      context: preview/vercel\n",
        ),
        tmp_path / "state",
    )
    preview = settings.projects["demo"].preview
    assert preview.provider == "github_status"
    assert preview.context == "preview/vercel"

    # The explicit opt-out still parses, unchanged.
    settings = load_settings(
        _preview_projects(tmp_path, "    preview: none\n"), tmp_path / "state"
    )
    assert settings.projects["demo"].preview == "none"


@pytest.mark.parametrize(
    "block",
    [
        # The retired bare literal: a declared obligation with no provider,
        # whose only reachable outcome was 'unavailable'.
        "    preview: required\n",
        "    preview:\n      provider: vercel\n",
        # A status provider with no context has no question to ask.
        "    preview:\n      provider: github_status\n",
        "    preview:\n      provider: github_status\n      context: '  '\n",
        # A deployment provider with no environment, likewise.
        "    preview:\n"
        "      provider: github_deployment\n"
        "      environment: ''\n",
        # And a provider handed the OTHER provider's field.
        "    preview:\n"
        "      provider: github_deployment\n"
        "      context: preview/vercel\n",
        "    preview:\n      provider: github_deployment\n      region: iad1\n",
    ],
)
def test_preview_provider_validation_fails_closed(
    tmp_path: Path, block: str
) -> None:
    """A preview obligation nobody can answer never loads.

    Sol correction e2327a29 packet 1: the point of naming the provider in
    the same field that declares the obligation is that there is no
    parseable configuration in which a project owes preview evidence with
    no reachable success. Each of these is refused at load time.
    """

    with pytest.raises((ValueError, ValidationError)):
        load_settings(_preview_projects(tmp_path, block), tmp_path / "state")
# -- INFRA-349: the OPTIONAL, source-only Backlog status id -------------


def test_linear_status_ids_omit_backlog_by_default() -> None:
    """Leaving Backlog unset is fully supported: an unconfigured
    planning state is recognised from its workflow-state type instead
    (see ``hermes_orchestrator.linear``), so ``as_mapping`` exposes
    exactly the pre-INFRA-349 labels."""

    from hermes_orchestrator.config import LinearStatusIds

    statuses = LinearStatusIds.model_validate(
        {
            "Todo": "state-todo",
            "In Development": "state-progress",
            "Review": "state-review",
            "Done": "state-done",
        }
    )

    assert statuses.backlog is None
    assert statuses.as_mapping() == {
        "Todo": "state-todo",
        "In Development": "state-progress",
        "Review": "state-review",
        "Done": "state-done",
    }


def test_linear_status_ids_expose_a_configured_backlog_id(tmp_path: Path) -> None:
    """A team MAY declare its initial planning state's id under the
    "Backlog" alias; ``as_mapping`` then carries it, so
    ``LinearClient._logical_status`` matches it by exact id."""

    config = tmp_path / "config"
    config.mkdir()
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  orchestrator:\n"
        "    linear_team: infrastructure\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/orchestrator\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    (config / "linear.yaml").write_text(
        "assignee_ids:\n"
        "  operator: user-operator\n"
        "  ryan: user-ryan\n"
        "teams:\n"
        "  infrastructure:\n"
        "    team_id: team-infrastructure\n"
        "    status_ids:\n"
        "      Backlog: 61378307-656e-47e9-922d-91224c3e8d84\n"
        "      Todo: state-todo\n"
        "      In Development: state-progress\n"
        "      Review: state-review\n"
        "      Done: state-done\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.linear is not None
    statuses = settings.linear.teams["infrastructure"].status_ids
    assert statuses.backlog == "61378307-656e-47e9-922d-91224c3e8d84"
    assert statuses.as_mapping() == {
        "Backlog": "61378307-656e-47e9-922d-91224c3e8d84",
        "Todo": "state-todo",
        "In Development": "state-progress",
        "Review": "state-review",
        "Done": "state-done",
    }


def test_linear_status_ids_refuse_an_empty_backlog_id() -> None:
    """Declared means declared: a blank id is a configuration defect,
    not an implicit "unset"."""

    from hermes_orchestrator.config import LinearStatusIds

    with pytest.raises(ValidationError):
        LinearStatusIds.model_validate(
            {
                "Backlog": "",
                "Todo": "state-todo",
                "In Development": "state-progress",
                "Review": "state-review",
                "Done": "state-done",
            }
        )


# --- INFRA-296: verification admission knob and classification bounds -----


def test_verification_admission_defaults_to_serialized() -> None:
    policy = PolicyConfig()
    assert policy.throughput.verification_admission == "serialized"
    classification = policy.throughput.verification_classification
    assert classification.light_rss_gib == 1.0
    assert classification.light_process_cap == 8
    assert classification.heavy_rss_gib == 2.0
    assert classification.min_light_runs == 20


def test_verification_admission_accepts_resource_classified_as_data() -> None:
    policy = PolicyConfig.model_validate(
        {
            "throughput": {
                "verification_admission": "resource_classified",
                "verification_classification": {
                    "light_rss_gib": 0.5,
                    "light_process_cap": 4,
                    "heavy_rss_gib": 3.0,
                    "min_light_runs": 5,
                },
            }
        }
    )
    assert policy.throughput.verification_admission == "resource_classified"
    assert policy.throughput.verification_classification.min_light_runs == 5


@pytest.mark.parametrize(
    "throughput",
    [
        {"verification_admission": "concurrent"},
        {"verification_classification": {"light_rss_gib": 0}},
        {"verification_classification": {"light_process_cap": 0}},
        {"verification_classification": {"min_light_runs": 0}},
        {"verification_classification": {"unexpected": 1}},
        # The heavy bound can never sit below the light bound.
        {"verification_classification": {"light_rss_gib": 3.0, "heavy_rss_gib": 2.0}},
    ],
)
def test_verification_classification_rejects_invalid_values(throughput) -> None:
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"throughput": throughput})


# --- INFRA-296 correction 77c0baea packet 6: finite RSS bounds only -------


@pytest.mark.parametrize("non_finite", [float("nan"), float("inf"), float("-inf")])
def test_verification_classification_rejects_non_finite_light_rss_gib(
    non_finite: float,
) -> None:
    from hermes_orchestrator.config import VerificationClassification

    with pytest.raises(ValidationError):
        VerificationClassification.model_validate({"light_rss_gib": non_finite})


@pytest.mark.parametrize("non_finite", [float("nan"), float("inf"), float("-inf")])
def test_verification_classification_rejects_non_finite_heavy_rss_gib(
    non_finite: float,
) -> None:
    from hermes_orchestrator.config import VerificationClassification

    with pytest.raises(ValidationError):
        VerificationClassification.model_validate({"heavy_rss_gib": non_finite})


@pytest.mark.parametrize("non_finite", [float("nan"), float("inf"), float("-inf")])
def test_verification_classification_rejects_non_finite_via_policy_config(
    non_finite: float,
) -> None:
    """The same rejection applies composed through PolicyConfig, the path
    ``load_settings`` actually exercises when parsing a YAML file."""

    with pytest.raises(ValidationError):
        PolicyConfig.model_validate(
            {
                "throughput": {
                    "verification_classification": {"heavy_rss_gib": non_finite},
                }
            }
        )


def test_verification_classification_ordering_still_applies_after_finiteness() -> None:
    """Finiteness is checked at the field level before the ``after``
    model validator runs; a finite-but-invalid ordering must still be
    rejected by ``_heavy_bound_not_below_light``, not silently accepted
    because the finiteness gate passed."""

    from hermes_orchestrator.config import VerificationClassification

    with pytest.raises(ValidationError, match="heavy_rss_gib must be at least"):
        VerificationClassification.model_validate(
            {"light_rss_gib": 3.0, "heavy_rss_gib": 2.0}
        )


@pytest.mark.parametrize(
    ("light_rss_gib", "heavy_rss_gib"),
    [
        # Smallest sensible positive light bound, paired with a much
        # larger heavy bound.
        (1e-6, 1e6),
        # Equal-scale bounds: heavy == light is permitted (the ordering
        # validator only rejects heavy < light).
        (1.0, 1.0),
        # A "largest sensible" finite pair well clear of the overflow
        # this correction guards against.
        (500.0, 1000.0),
    ],
)
def test_verification_classification_accepts_finite_boundary_values(
    light_rss_gib: float, heavy_rss_gib: float
) -> None:
    from hermes_orchestrator.config import VerificationClassification

    classification = VerificationClassification.model_validate(
        {"light_rss_gib": light_rss_gib, "heavy_rss_gib": heavy_rss_gib}
    )
    assert classification.light_rss_gib == light_rss_gib
    assert classification.heavy_rss_gib == heavy_rss_gib


def test_verification_classification_rejects_inf_smuggled_through_yaml(
    tmp_path: Path,
) -> None:
    """PyYAML's safe_load resolves ``.inf``/``.nan`` scalars to Python
    ``float('inf')``/``float('nan')`` (YAML 1.1 core schema), so a policy
    file must not be able to smuggle a non-finite bound past the model
    just because it came from YAML rather than a Python literal."""

    import yaml

    from hermes_orchestrator.config import VerificationClassification

    loaded = yaml.safe_load("heavy_rss_gib: .inf\n")
    assert loaded["heavy_rss_gib"] == float("inf")

    with pytest.raises(ValidationError):
        VerificationClassification.model_validate(loaded)


# --- INFRA-296 correction 4e219aa4 packet 5: bound huge finite values -----


@pytest.mark.parametrize("field", ["light_rss_gib", "heavy_rss_gib"])
@pytest.mark.parametrize("huge_finite", [1e300, 1e308])
def test_verification_classification_rejects_huge_finite_values(
    field: str, huge_finite: float
) -> None:
    """``allow_inf_nan=False`` (packet 6 of correction 77c0baea) only
    rejects NaN and the two infinities. A huge but technically finite
    value -- ``1e300``, ``1e308`` -- still validated under that fix
    alone, then overflowed ``float(value) * _GIB`` to ``inf`` inside
    ``ClassificationBounds.from_policy``, where ``int(inf)`` raised an
    unhandled ``OverflowError``. This must now be refused here, as a
    typed ``pydantic.ValidationError``, before that conversion is ever
    attempted."""

    from hermes_orchestrator.config import VerificationClassification

    with pytest.raises(ValidationError):
        VerificationClassification.model_validate({field: huge_finite})


@pytest.mark.parametrize("field", ["light_rss_gib", "heavy_rss_gib"])
def test_verification_classification_rejects_first_value_above_the_bound(
    field: str,
) -> None:
    from hermes_orchestrator.config import _MAX_RSS_GIB, VerificationClassification

    with pytest.raises(ValidationError):
        VerificationClassification.model_validate(
            {field: _MAX_RSS_GIB + 1}
        )


def test_verification_classification_accepts_the_maximum_bound_value() -> None:
    """The documented ceiling itself must still validate -- the bound is
    inclusive (``le``, not ``lt``)."""

    from hermes_orchestrator.config import _MAX_RSS_GIB, VerificationClassification

    classification = VerificationClassification.model_validate(
        {"light_rss_gib": _MAX_RSS_GIB, "heavy_rss_gib": _MAX_RSS_GIB}
    )
    assert classification.light_rss_gib == _MAX_RSS_GIB
    assert classification.heavy_rss_gib == _MAX_RSS_GIB


def test_verification_classification_maximum_bound_composes_without_overflow() -> None:
    """The accepted ceiling must convert cleanly through
    ``ClassificationBounds.from_policy`` -- the exact boundary this
    correction guards, proven from the configuration side without
    importing ``command_permits`` here (that composition is covered by
    ``tests/test_command_permit_config_composition.py``)."""

    from hermes_orchestrator.config import _MAX_RSS_GIB, VerificationClassification

    classification = VerificationClassification.model_validate(
        {"light_rss_gib": _MAX_RSS_GIB, "heavy_rss_gib": _MAX_RSS_GIB}
    )
    _GIB = 1024**3
    light_bytes = int(float(classification.light_rss_gib) * _GIB)
    heavy_bytes = int(float(classification.heavy_rss_gib) * _GIB)
    assert light_bytes == _MAX_RSS_GIB * _GIB
    assert heavy_bytes == _MAX_RSS_GIB * _GIB


# --- INFRA-428 slice B: the review lane's checkout in the project folder ---


def _slice_b_settings(
    tmp_path: Path, *, worktree_root: str | None
) -> object:
    """Two projects sharing ONE ``repo_path`` -- the live host's shape --
    loaded through the real ``load_settings``, with or without the
    shared root configured."""

    repo = tmp_path / "hermes-orchestrator"
    repo.mkdir(parents=True, exist_ok=True)
    root_line = "" if worktree_root is None else f"    worktree_root: {worktree_root}\n"
    config_root = tmp_path / "config-root"
    (config_root / "config").mkdir(parents=True, exist_ok=True)
    (config_root / "config/projects.yaml").write_text(
        "projects:\n"
        "  agent-orchestration:\n"
        "    linear_team: infrastructure\n"
        f"    repo_path: {repo}\n"
        f"{root_line}"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n"
        "  harness-runtime-environments:\n"
        "    linear_team: infrastructure\n"
        f"    repo_path: {repo}\n"
        f"{root_line}"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n",
        encoding="utf-8",
    )
    (config_root / "config/policies.yaml").write_text(
        "mode: observe\n", encoding="utf-8"
    )
    return load_settings(config_root, tmp_path / "state")


def test_review_lane_cwd_is_repo_path_until_a_project_folder_is_configured(
    tmp_path: Path,
) -> None:
    """INFRA-428 slice B ships as a production no-op, exactly like slice
    A. With no ``worktree_root`` -- the state of both live registries on
    this host -- the Reviewer's cwd is ``repo_path``, byte-for-byte what
    INFRA-396 shipped. Nothing is created, nothing moves, and in
    particular nothing new appears at ``repo_path.parent``, which is
    ``~`` here and is precisely what the issue exists to stop."""

    settings = _slice_b_settings(tmp_path, worktree_root=None)

    for alias in ("agent-orchestration", "harness-runtime-environments"):
        project = settings.projects[alias]
        assert project.review_lane_cwd == project.repo_path


def test_review_lane_cwd_lands_beside_the_issue_lanes_in_the_project_folder(
    tmp_path: Path,
) -> None:
    """The issue's outcome: one folder per project, holding both the
    Builder's issue lanes and the Reviewer's checkout. The review
    checkout's PARENT is the project folder every issue lane derives
    under, and its name follows ``dedicated_issue_path``'s convention."""

    from hermes_orchestrator.worktrees import dedicated_issue_path

    shared_root = tmp_path / "Work/harness/worktrees"
    settings = _slice_b_settings(tmp_path, worktree_root=str(shared_root))
    project = settings.projects["agent-orchestration"]

    assert project.review_lane_cwd == (
        shared_root / "agent-orchestration/hermes-orchestrator-review"
    )
    lane = dedicated_issue_path(
        project.repo_path, "INFRA-428", worktree_root=project.issue_worktree_root
    )
    assert lane.parent == project.review_lane_cwd.parent
    assert lane.parent == shared_root / "agent-orchestration"
    # And it is NOT the repository root any more -- the move this slice
    # exists to make.
    assert project.review_lane_cwd != project.repo_path


def test_two_projects_on_one_repo_path_get_distinct_review_checkouts(
    tmp_path: Path,
) -> None:
    """The collision slice A closed for issue lanes closes for the
    review lane too, and for the same reason: the derived NAME is
    identical for two projects that share a ``repo_path``, so only the
    project folder can tell the two Reviewers' checkouts apart. Deriving
    ``review_lane_cwd`` from ``repo_path`` directly would have given the
    two projects one checkout between them."""

    shared_root = tmp_path / "Work/harness/worktrees"
    settings = _slice_b_settings(tmp_path, worktree_root=str(shared_root))

    first = settings.projects["agent-orchestration"].review_lane_cwd
    second = settings.projects["harness-runtime-environments"].review_lane_cwd
    assert first != second
    assert first.name == second.name
    assert first.parent != second.parent


def test_issue_worktree_root_is_an_alias_of_the_project_worktree_root(
    tmp_path: Path,
) -> None:
    """INFRA-428 slice B's naming decision: the folder holds more than
    issue lanes now, so ``project_worktree_root`` is the property and
    ``issue_worktree_root`` is its alias -- the SAME path, configured or
    not, so no call site had to change to keep working."""

    shared_root = tmp_path / "Work/harness/worktrees"
    configured = _slice_b_settings(tmp_path / "with", worktree_root=str(shared_root))
    plain = _slice_b_settings(tmp_path / "without", worktree_root=None)

    for settings in (configured, plain):
        project = settings.projects["agent-orchestration"]
        assert project.issue_worktree_root == project.project_worktree_root


# --- runtime retention (INFRA-585 S4: bounded deploy retention) ------------


def test_runtime_retention_keep_generations_defaults_to_2() -> None:
    policy = PolicyConfig()

    assert policy.runtime_retention.keep_generations == 2


def test_runtime_retention_keep_generations_rejects_out_of_range_values() -> None:
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"runtime_retention": {"keep_generations": 0}})
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"runtime_retention": {"keep_generations": 21}})


def test_runtime_retention_forbids_unknown_keys() -> None:
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate({"runtime_retention": {"unexpected_field": True}})


def test_runtime_retention_round_trips_through_load_settings(
    tmp_path: Path,
) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config/projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\nruntime_retention:\n  keep_generations: 5\n",
        encoding="utf-8",
    )

    settings = load_settings(tmp_path, tmp_path / "state")

    assert settings.policy.runtime_retention.keep_generations == 5
