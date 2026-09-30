"""INFRA-558 correction 1b6bfb08 packet 7: the stray-inventory report,
driven through the REAL entry point (the ``stray-report`` CLI command,
via ``cli.main``) against a MIGRATED disposable state db and a
production-shaped fixture home -- not ``build_stray_report`` called
directly, and not a hand-written ``CREATE TABLE`` fixture. This is
exactly the boundary the previous packet's false positives crossed
undetected (correction evidence: 119 false "strays" on the live host,
buried among 64 unknown top-level directories).

The fixture home reproduces the live-host shape (critique M1): the
agent-orchestration checkout at ``~/hermes-orchestrator`` with its lead
checkout ``~/hermes-orchestrator-live`` beside it and a shared
``worktree_root`` under ``~/Work/harness``, plus a second project whose
checkout is ``~/Work/jo-loans`` with no ``worktree_root`` -- so both
``~`` and ``~/Work`` are a ``repo_path.parent``, and neither may count
as managed. Around them: dotdirs, ``Library``, real git worktrees under
``state_dir/checkouts/<sha>``, the project's scratch and issue-lane
roots, and a LEASED legacy lane ``~/hermes-orchestrator-issue-INFRA-9``
on a non-terminal issue (all managed, none reported); the four NAMED
strays from the correction's acceptance list; and a done issue whose
lease is still active (the one case section (c) must catch).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.worktrees import WorktreeLeases
from tests.test_cli import invoke
from tests.test_stray_report import _add_worktree, _admit_and_lease, _init_repo


def _write_config(
    config_root: Path, *, home: Path, worktree_root: Path
) -> None:
    config = config_root / "config"
    config.mkdir(parents=True)
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  agent-orchestration:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {home / 'hermes-orchestrator'}\n"
        f"    lead_worktree: {home / 'hermes-orchestrator-live'}\n"
        f"    worktree_root: {worktree_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n"
        "  pr2-reboot:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {home / 'Work' / 'jo-loans'}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/jo-loans\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n",
        encoding="utf-8",
    )
    prompts = config_root / "prompts"
    prompts.mkdir(exist_ok=True)
    for name in (
        "claude-lead.md",
        "claude-harness.md",
        "codex-merger.md",
        "claude-merger.md",
    ):
        (prompts / name).write_text(f"# {name}\n", encoding="utf-8")


class _Fixture:
    """The production-shaped home + migrated state db, built once and
    handed to every assertion below."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.home = tmp_path / "home"
        self.work_root = self.home / "Work"
        self.harness_root = self.work_root / "harness"
        self.repo = self.home / "hermes-orchestrator"
        self.lead = self.home / "hermes-orchestrator-live"
        self.loans = self.work_root / "jo-loans"
        self.worktree_root = self.harness_root / "worktrees"
        self.state_dir = tmp_path / "state"
        self.config_root = tmp_path / "config-root"

        _init_repo(self.repo)
        _init_repo(self.loans)
        _add_worktree(self.repo, self.lead, "lead")
        _write_config(
            self.config_root, home=self.home, worktree_root=self.worktree_root
        )

        # -- dotdirs and static-allowed furniture: never reported -----
        for name in (".claude", ".ssh", ".aws", ".claude-max-c"):
            (self.home / name).mkdir()
        (self.home / "Library").mkdir()

        # -- managed, real git worktrees: never reported ---------------
        # the project's own current issue lane
        _add_worktree(
            self.repo,
            self.worktree_root / "agent-orchestration" / "hermes-orchestrator-eng-1",
            "issue-eng-1",
        )
        # an activation checkout under state_dir (evidence: 114 of these)
        self.checkout_sha = "b" * 40
        _add_worktree(
            self.repo,
            self.state_dir / "checkouts" / self.checkout_sha,
            "activation-checkout",
        )
        # a scratch worktree under the harness's own scratch root
        _add_worktree(
            self.repo,
            self.harness_root / "scratch" / "agent-orchestration" / "run-1",
            "scratch-run-1",
        )
        # a LEASED legacy lane beside the checkout: in layout because
        # its live lease holds it, so neither section (a) nor (b) lists
        # it (critique M1)
        self.leased_lane = self.home / "hermes-orchestrator-issue-INFRA-9"
        _add_worktree(self.repo, self.leased_lane, "feature/infra-9")

        # -- the four named strays from the correction's own acceptance
        #    list: legacy-shaped names, but no lease holds them -------
        self.named_strays = (
            self.home / "hermes-orchestrator-issue-INFRA-379",
            self.work_root / "jo-loans-issue-1ALL-3025",
            self.work_root / "golden-corpus",
            self.work_root / "review-channels-stack",
        )
        for stray in self.named_strays:
            stray.mkdir(parents=True)

        # -- the migrated state db: a done issue's still-active lease
        #    (must be listed) and the leased lane's non-terminal lease
        #    (must never be listed) -----------------------------------
        self.db_path = self.state_dir / "state.db"
        database = Database.open(self.db_path)
        events = EventStore(database)
        leases = WorktreeLeases(database, events)
        queue = QueueService(
            database=database,
            events=events,
            registered_projects={"agent-orchestration", "pr2-reboot"},
        )
        self.done_lease_id = _admit_and_lease(
            database,
            leases,
            queue,
            issue_id="ENG-DONE-1",
            slug="done-1",
            repo_path=self.repo,
            path=self.worktree_root
            / "agent-orchestration"
            / "hermes-orchestrator-eng-done-1",
            project_key="agent-orchestration",
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET state = 'done' WHERE issue_id = ?",
                ("ENG-DONE-1",),
            )
        self.open_lease_id = _admit_and_lease(
            database,
            leases,
            queue,
            issue_id="INFRA-9",
            slug="infra-9",
            repo_path=self.repo,
            path=self.leased_lane,
            project_key="agent-orchestration",
        )
        database.close()

    def base_arguments(self) -> list[str]:
        return [
            "--repo-root",
            str(self.config_root),
            "--state-dir",
            str(self.state_dir),
        ]


@pytest.fixture
def fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Fixture:
    value = _Fixture(tmp_path)
    monkeypatch.setenv("HOME", str(value.home))
    return value


def test_stray_report_cli_lists_exactly_the_named_strays_and_done_lease(
    fixture: _Fixture,
) -> None:
    before_bytes = fixture.db_path.read_bytes()
    home_snapshot = sorted(p.name for p in fixture.home.iterdir())
    work_snapshot = sorted(p.name for p in fixture.work_root.iterdir())

    result = invoke([*fixture.base_arguments(), "stray-report", "--json"])
    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)

    stray_directory_paths = {item["path"] for item in payload["stray_directories"]}
    assert stray_directory_paths == {str(p) for p in fixture.named_strays}

    # Every git worktree in the fixture is managed or leased.
    assert payload["stray_worktrees"] == []

    stale_lease_issue_ids = {item["issue_id"] for item in payload["stale_leases"]}
    assert stale_lease_issue_ids == {"ENG-DONE-1"}
    stale = payload["stale_leases"][0]
    assert stale["lease_id"] == fixture.done_lease_id
    assert "INFRA-9" not in stale_lease_issue_ids
    assert str(fixture.leased_lane) not in stray_directory_paths

    # Report only: the on-demand CLI path never writes the state db or
    # touches the fixture home.
    assert fixture.db_path.read_bytes() == before_bytes
    assert sorted(p.name for p in fixture.home.iterdir()) == home_snapshot
    assert sorted(p.name for p in fixture.work_root.iterdir()) == work_snapshot


def test_stray_report_cli_human_render_names_the_done_issue(
    fixture: _Fixture,
) -> None:
    result = invoke([*fixture.base_arguments(), "stray-report"])
    assert result.exit_code == 0, result.stderr
    assert "ENG-DONE-1" in result.stdout
    assert "INFRA-9 " not in result.stdout
    assert str(fixture.leased_lane) not in result.stdout
    for stray in fixture.named_strays:
        assert str(stray) in result.stdout
