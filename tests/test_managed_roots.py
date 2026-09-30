"""Verify ``managed_layout_roots``/``in_layout`` (INFRA-558 correction
1b6bfb08 packet 1): the ONE shared definition of "in layout"
``checkout_guard`` and the stray report both import, so the two can
never disagree about what the harness itself manages.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_orchestrator import worktrees
from hermes_orchestrator.config import load_settings
from hermes_orchestrator.managed_roots import (
    LIVE_LEASE_STATES,
    in_layout,
    managed_layout_roots,
)


def _write_projects(tmp_path: Path, body: str) -> None:
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config/projects.yaml").write_text(body, encoding="utf-8")
    (tmp_path / "config/policies.yaml").write_text(
        "mode: observe\n", encoding="utf-8"
    )


def test_managed_layout_roots_covers_every_projects_yaml_root(
    tmp_path: Path,
) -> None:
    """Two projects with DISTINCT roots -- one configures a shared
    ``worktree_root`` (its resolved parent is the harness layout root),
    one configures none -- so every source :func:`managed_layout_roots`
    reads off ``ProjectConfig`` is exercised at least once. The
    project without a ``worktree_root`` contributes NO parent-directory
    root (critique M1): its legacy issue-worktree root and its
    ``project_worktree_root`` fallback are both ``repo_path.parent``."""

    shared_worktrees = tmp_path / "Work" / "harness" / "worktrees"
    alpha_repo = tmp_path / "checkouts" / "alpha"
    alpha_lead = tmp_path / "checkouts" / "alpha-lead"
    beta_repo = tmp_path / "checkouts" / "beta"
    state_dir = tmp_path / "state"

    _write_projects(
        tmp_path,
        "projects:\n"
        "  alpha:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {alpha_repo}\n"
        f"    lead_worktree: {alpha_lead}\n"
        f"    worktree_root: {shared_worktrees}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/alpha\n"
        "  beta:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {beta_repo}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/beta\n",
    )

    settings = load_settings(tmp_path, state_dir)
    roots = managed_layout_roots(settings)

    alpha = settings.projects["alpha"]
    beta = settings.projects["beta"]

    assert state_dir.resolve(strict=False) in roots
    # The shared harness layout root (worktree_root.parent), which a
    # second project configuring the same worktree_root must not
    # duplicate.
    assert shared_worktrees.parent.resolve(strict=False) in roots

    for project in (alpha, beta):
        for path in (
            project.repo_path,
            project.lead_cwd,
            project.scratch_worktree_root,
            project.review_lane_cwd,
            project.artifact_root,
        ):
            assert path.resolve(strict=False) in roots, path
    assert alpha.project_worktree_root.resolve(strict=False) in roots

    # Never the directory the checkouts sit in.
    for project in (alpha, beta):
        legacy = project.legacy_issue_worktree_root.resolve(strict=False)
        assert legacy not in roots
    assert beta.project_worktree_root.resolve(strict=False) not in roots
    assert not in_layout(beta_repo.parent / "beta-issue-ENG-9", roots)

    assert len(roots) == len(set(roots))


def test_in_layout_true_inside_a_root_false_outside_every_root(
    tmp_path: Path,
) -> None:
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    roots = (root_a, root_b)

    assert in_layout(root_a, roots) is True
    assert in_layout(root_a / "child" / "grandchild", roots) is True
    assert in_layout(root_b, roots) is True
    assert in_layout(tmp_path / "elsewhere", roots) is False


def test_managed_layout_roots_with_no_projects_still_returns_state_dir(
    tmp_path: Path,
) -> None:
    _write_projects(tmp_path, "projects: {}\n")
    state_dir = tmp_path / "state"

    settings = load_settings(tmp_path, state_dir)
    roots = managed_layout_roots(settings)

    assert roots == (state_dir.resolve(strict=False),)


def _production_projects(tmp_path: Path, home: Path) -> None:
    """The live host's shape: ``repo_path`` directly under ``~`` and
    under ``~/Work``, a lead checkout beside it, and one project with a
    shared ``worktree_root`` plus one without."""

    _write_projects(
        tmp_path,
        "projects:\n"
        "  agent-orchestration:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {home / 'hermes-orchestrator'}\n"
        f"    lead_worktree: {home / 'hermes-orchestrator-live'}\n"
        f"    worktree_root: {home / 'Work' / 'harness' / 'worktrees'}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n"
        "  pr2-reboot:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {home / 'Work' / 'jo-loans'}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/jo-loans\n",
    )


def test_no_root_is_home_an_ancestor_of_home_or_a_checkouts_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique M1: on a production-shaped host ``repo_path.parent`` is
    ``~`` (and ``~/Work``), and a project with no ``worktree_root``
    derives its project root from that same parent. None of those, nor
    ``$HOME`` or any ancestor of it, may ever become a root."""

    home = tmp_path / "home"
    (home / "Work").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    _production_projects(tmp_path, home)

    roots = managed_layout_roots(load_settings(tmp_path, tmp_path / "state"))

    resolved_home = home.resolve()
    assert resolved_home not in roots
    assert (resolved_home / "Work") not in roots
    assert not any(root in resolved_home.parents for root in roots)
    for stray in (
        home / "Work" / "golden-corpus2",
        home / "hermes-orchestrator-issue-INFRA-999",
        home / "Work" / "jo-loans-issue-1ALL-3025",
    ):
        assert not in_layout(stray, roots), stray
    assert in_layout(home / "hermes-orchestrator-live" / "tests", roots)
    assert in_layout(home / "Work" / "jo-loans" / "src", roots)
    assert in_layout(home / "Work" / "harness" / "worktrees" / "x", roots)


def test_a_worktree_root_whose_parent_is_a_checkouts_parent_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The backstop is by shape, not by property: a ``worktree_root``
    of ``~/Work/wt`` would make ``~/Work`` the harness layout root --
    also the directory ``~/Work/jo-loans`` sits in -- so it is dropped,
    while the project's own folder under it stays."""

    home = tmp_path / "home"
    (home / "Work").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    _write_projects(
        tmp_path,
        "projects:\n"
        "  loans:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {home / 'Work' / 'jo-loans'}\n"
        f"    worktree_root: {home / 'Work' / 'wt'}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/jo-loans\n",
    )

    roots = managed_layout_roots(load_settings(tmp_path, tmp_path / "state"))

    assert (home / "Work").resolve() not in roots
    assert (home / "Work" / "wt" / "loans").resolve() in roots


def test_a_relocated_lead_keeps_its_project_folder_as_a_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-558 part 5 moves lead checkouts INTO the project's folder
    under the harness root; that folder is then a checkout's parent,
    but inside the harness layout, so it stays a root."""

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    worktree_root = home / "Work" / "harness" / "worktrees"
    _write_projects(
        tmp_path,
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {home / 'demo'}\n"
        f"    lead_worktree: {worktree_root / 'demo' / 'demo-lead'}\n"
        f"    worktree_root: {worktree_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
    )

    roots = managed_layout_roots(load_settings(tmp_path, tmp_path / "state"))

    assert (worktree_root / "demo").resolve() in roots


def test_leased_paths_join_the_roots_and_live_states_match_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A legacy lane is in layout exactly while a live lease holds it;
    the lease states this module reads are the lifecycle module's."""

    home = tmp_path / "home"
    (home / "Work").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    _production_projects(tmp_path, home)
    settings = load_settings(tmp_path, tmp_path / "state")
    leased = home / "hermes-orchestrator-issue-INFRA-9"

    assert not in_layout(leased / "tests", managed_layout_roots(settings))
    roots = managed_layout_roots(settings, leased_paths=(leased,))
    assert in_layout(leased / "tests", roots)
    assert not in_layout(home / "hermes-orchestrator-issue-INFRA-10", roots)
    # A lease row naming a too-broad path never widens the roots.
    assert home.resolve() not in managed_layout_roots(
        settings, leased_paths=(home,)
    )

    assert LIVE_LEASE_STATES == worktrees.LIVE_LEASE_STATES
