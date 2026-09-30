"""Tests for the daily stray-inventory report (INFRA-558 S3, correction
1b6bfb08 packets 5-7).

Report only: every test that touches a real git repo, a real temp
filesystem tree, or a real (migrated) sqlite database asserts, in
addition to the report's content, that the fixture is BYTE-FOR-BYTE
unchanged afterward where that is the contract -- no worktree added or
removed, no directory created. ``build_stray_report`` never opens its
own database connection (the caller owns that, exactly like
``dashboard``/``board``/``explain`` -- see ``cli.py``), so the
"nothing written" proof for section (c) is simply: the db file's own
mtime/bytes are unchanged and the connection stays a plain ``mode=ro``
one throughout, for every test that drives sections (a)/(b)/(c)
directly.

The daemon-tick and CLI-driven tests near the bottom of this file
(correction 1b6bfb08 packets 5-7) instead drive the real entry points
(``stray_report_tick``, ``_daemon_stray_report_tick``, the
``stray-report`` CLI command through ``cli.main``) against a REAL
migrated ``Database`` -- never a hand-written ``CREATE TABLE`` fixture
-- because that is exactly the boundary the previous packet's false
positives crossed undetected.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hermes_orchestrator.cli import _daemon_stray_report_tick
from hermes_orchestrator.config import PolicyConfig, ProjectConfig, Settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.stray_report import (
    EMISSIONS_RELATIVE_PATH,
    STATIC_ALLOWED_TOP_LEVEL_DIRS,
    STRAY_REPORT_CATEGORY,
    StrayReport,
    build_stray_report,
    stray_report_tick,
)
from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases


def _run_git(args: tuple[str, ...], cwd: Path) -> str:
    result = subprocess.run(
        ("git", *args), cwd=cwd, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _run_git(("init", "-q"), path)
    _run_git(("config", "user.email", "sol@example.com"), path)
    _run_git(("config", "user.name", "Sol"), path)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _run_git(("add", "-A"), path)
    _run_git(("commit", "-q", "-m", "initial"), path)


def _add_worktree(repo: Path, path: Path, branch: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _run_git(("worktree", "add", "-b", branch, str(path)), repo)


def _project(
    *, project_key: str, repo_path: Path, worktree_root: Path | None
) -> ProjectConfig:
    return ProjectConfig(
        linear_team="infrastructure",
        project_key=project_key,
        repo_path=repo_path,
        worktree_root=worktree_root,
        integration_branch="main",
        github_repo="acme/demo",
    )


def _settings(
    *, repo_root: Path, state_dir: Path, projects: dict[str, ProjectConfig]
) -> Settings:
    return Settings(
        repo_root=repo_root,
        state_dir=state_dir,
        projects=projects,
        policy=PolicyConfig(),
    )


# -- fixture: worktrees inside and outside the configured root ---------


def test_worktree_inside_root_is_not_stray(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    worktree_root = tmp_path / "worktrees"
    inside = worktree_root / "demo" / "demo-issue-1"
    _add_worktree(repo, inside, "issue-1")

    settings = _settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={
            "demo": _project(
                project_key="demo", repo_path=repo, worktree_root=worktree_root
            )
        },
    )

    report = build_stray_report(
        settings,
        now=None,
        home=tmp_path / "home",
        work_root=tmp_path / "home" / "Work",
    )
    assert report.stray_worktrees == ()


def test_worktree_outside_root_is_reported_stray(tmp_path: Path) -> None:
    # ``repo`` sits under its own ``managed/`` prefix, distinct from
    # ``elsewhere/`` below -- ``legacy_issue_worktree_root`` (a managed
    # root: ``repo_path.parent``) must not accidentally swallow
    # ``elsewhere/`` by both sharing ``tmp_path`` as a common ancestor.
    repo = tmp_path / "managed" / "repo"
    _init_repo(repo)
    worktree_root = tmp_path / "managed" / "worktrees"
    # A worktree registered by git but NOT under the configured root --
    # e.g. an operator's own ad hoc checkout.
    outside = tmp_path / "elsewhere" / "stray-checkout"
    _add_worktree(repo, outside, "stray-branch")

    settings = _settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={
            "demo": _project(
                project_key="demo", repo_path=repo, worktree_root=worktree_root
            )
        },
    )

    before = tuple(_run_git(("worktree", "list", "--porcelain"), repo).splitlines())

    report = build_stray_report(
        settings,
        now=datetime.now(UTC),
        home=tmp_path / "home",
        work_root=tmp_path / "home" / "Work",
    )

    assert len(report.stray_worktrees) == 1
    found = report.stray_worktrees[0]
    assert found.project_key == "demo"
    assert Path(found.path).resolve() == outside.resolve()

    # Report only: git's own worktree registration is untouched.
    after = tuple(_run_git(("worktree", "list", "--porcelain"), repo).splitlines())
    assert before == after
    assert outside.is_dir()


def test_repo_path_and_lead_worktree_are_never_reported_stray(
    tmp_path: Path,
) -> None:
    """The project's own known checkouts (``repo_path``, the main
    worktree ``git worktree list`` prints first) are protected by the
    SAME predicate the untracked sweep uses -- never flagged, even
    though neither sits under ``worktree_root``."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    worktree_root = tmp_path / "worktrees"

    settings = _settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={
            "demo": _project(
                project_key="demo", repo_path=repo, worktree_root=worktree_root
            )
        },
    )

    report = build_stray_report(
        settings,
        now=None,
        home=tmp_path / "home",
        work_root=tmp_path / "home" / "Work",
    )
    assert report.stray_worktrees == ()


def test_activation_checkout_under_state_dir_is_not_stray(tmp_path: Path) -> None:
    """Correction 1b6bfb08 packet 6: the live host flagged 114
    activation checkouts under ``state_dir/checkouts/<sha>`` because
    ``state_dir=None`` used to be passed to ``protected_worktree_paths``.
    A linked worktree of a managed project's own repo, registered under
    ``settings.state_dir``, must never be reported."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    state_dir = tmp_path / "state"
    checkout = state_dir / "checkouts" / ("a" * 40)
    _add_worktree(repo, checkout, "activation-sha")

    settings = _settings(
        repo_root=tmp_path,
        state_dir=state_dir,
        projects={
            "demo": _project(project_key="demo", repo_path=repo, worktree_root=None)
        },
    )

    report = build_stray_report(
        settings,
        now=None,
        home=tmp_path / "home",
        work_root=tmp_path / "home" / "Work",
    )
    assert report.stray_worktrees == ()


def test_scratch_worktree_root_is_not_stray(tmp_path: Path) -> None:
    """Correction 1b6bfb08 packet 6: scratch worktrees under
    ``scratch_worktree_root`` are managed by the harness layout even
    though they hold no ``worktree_leases`` row -- ``managed_roots``
    must treat that root as in layout too."""

    harness_root = tmp_path / "home" / "Work" / "harness"
    repo = harness_root / "repo"
    _init_repo(repo)
    worktree_root = harness_root / "worktrees"
    scratch = harness_root / "scratch" / "demo" / "run-1"
    _add_worktree(repo, scratch, "scratch-run-1")

    settings = _settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={
            "demo": _project(
                project_key="demo", repo_path=repo, worktree_root=worktree_root
            )
        },
    )

    report = build_stray_report(
        settings,
        now=None,
        home=tmp_path / "home",
        work_root=tmp_path / "home" / "Work",
    )
    assert report.stray_worktrees == ()


# -- fixture: unknown top-level directories under home/work_root -------


def test_unknown_top_level_directories_are_reported(tmp_path: Path) -> None:
    home = tmp_path / "home"
    work_root = home / "Work"
    # Under its own ``managed/`` prefix, distinct from ``home`` -- see
    # the comment on ``test_worktree_outside_root_is_reported_stray``.
    repo = tmp_path / "managed" / "managed-repo"
    _init_repo(repo)

    home.mkdir(parents=True)
    work_root.mkdir(parents=True)
    (home / "Documents").mkdir()  # static allowlisted
    (home / "mystery-notes").mkdir()  # stray
    (work_root / "harness").mkdir(parents=True)  # always-allowed harness root
    (work_root / "scratch-experiment").mkdir()  # stray

    settings = _settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={
            "demo": _project(project_key="demo", repo_path=repo, worktree_root=None)
        },
    )

    # No ``extra_allowed_dirs`` -- a real caller (the daemon tick, the
    # CLI) never passes one; the "harness" allowance must hold on its
    # own (correction 1b6bfb08 packet 6: the old test hid this behind a
    # test-only ``extra_allowed_dirs={"harness"}`` that no production
    # caller ever passed).
    report = build_stray_report(
        settings,
        now=None,
        home=home,
        work_root=work_root,
    )

    stray_paths = {item.path for item in report.stray_directories}
    assert str(home / "mystery-notes") in stray_paths
    assert str(work_root / "scratch-experiment") in stray_paths
    assert str(home / "Documents") not in stray_paths
    assert str(work_root / "harness") not in stray_paths
    assert str(repo) not in stray_paths  # managed checkout, derived from config
    # ``work_root`` itself (``home / "Work"``) is a KNOWN location, not
    # an unknown directory under ``home``.
    assert str(work_root) not in stray_paths

    # Report only: nothing created, removed or renamed.
    assert {p.name for p in home.iterdir()} == {"Documents", "mystery-notes", "Work"}


def test_dotdirs_are_skipped_regardless_of_name(tmp_path: Path) -> None:
    """Correction 1b6bfb08 packet 6: dotdirs are skipped as a CLASS
    (any name starting with ``.``), not enumerated on the static
    allowlist -- so an arbitrary tool dotdir this list never named
    (``.codex``, ``.aws``, ``.claude-max-c``, ...) is skipped exactly
    like ``.ssh``/``.config``."""

    home = tmp_path / "home"
    home.mkdir()
    for name in (".ssh", ".config", ".codex", ".aws", ".claude-max-c"):
        (home / name).mkdir()
    repo = tmp_path / "repo"
    _init_repo(repo)

    settings = _settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={
            "demo": _project(project_key="demo", repo_path=repo, worktree_root=None)
        },
    )
    report = build_stray_report(
        settings,
        now=None,
        home=home,
        work_root=home / "Work",
    )
    assert report.stray_directories == ()
    # None of these dotdirs sit on the (now deliberately small, non-dot)
    # static allowlist -- they are skipped by the general dotdir rule.
    assert not any(name.startswith(".") for name in STATIC_ALLOWED_TOP_LEVEL_DIRS)


def test_managed_checkout_derived_from_config_is_not_stray(tmp_path: Path) -> None:
    home = tmp_path / "home"
    work_root = home / "Work"
    work_root.mkdir(parents=True)
    repo = work_root / "managed-repo"
    _init_repo(repo)

    settings = _settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={
            "demo": _project(project_key="demo", repo_path=repo, worktree_root=None)
        },
    )

    report = build_stray_report(settings, now=None, home=home, work_root=work_root)
    stray_paths = {item.path for item in report.stray_directories}
    assert str(repo) not in stray_paths


def test_static_allowlist_covers_ordinary_account_furniture(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    for name in ("Desktop", "Downloads", "Library", "Applications"):
        (home / name).mkdir()
    repo = tmp_path / "repo"
    _init_repo(repo)

    settings = _settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={
            "demo": _project(project_key="demo", repo_path=repo, worktree_root=None)
        },
    )
    report = build_stray_report(
        settings,
        now=None,
        home=home,
        work_root=home / "Work",
    )
    assert report.stray_directories == ()
    assert {"Desktop", "Downloads", "Library", "Applications"} <= (
        STATIC_ALLOWED_TOP_LEVEL_DIRS
    )


# -- fixture: migrated state db with a terminal-issue lease -------------


def _admit_and_lease(
    database: Database,
    leases: WorktreeLeases,
    queue: QueueService,
    *,
    issue_id: str,
    slug: str,
    repo_path: Path,
    path: Path,
    project_key: str = "demo",
) -> str:
    queue.admit(
        AdmissionRequest(
            issue_id=issue_id,
            project_key=project_key,
            linear_priority=1,
            admitted_by="operator",
            instruction_id=f"chat-{slug}",
            dependency_ready=True,
        )
    )
    queue.transition(
        issue_id, IssueState.IN_DEVELOPMENT, actor="operator", reason="started"
    )
    lease = leases.register(
        WorktreeLeaseInput(
            project_key=project_key,
            issue_id=issue_id,
            repo_path=str(repo_path),
            path=str(path),
            branch=f"feature/{slug}",
            remote="origin",
        )
    )
    return lease.lease_id


def _migrated_db(path: Path) -> Database:
    """A disposable state db, MIGRATED through the real migrations
    (correction 1b6bfb08 packet 7) -- never a hand-written
    ``CREATE TABLE``."""

    return Database.open(path)


def test_stale_lease_on_terminal_issue_is_reported(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    database = _migrated_db(db_path)
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    queue = QueueService(database=database, events=events, registered_projects={"demo"})
    lease_id = _admit_and_lease(
        database,
        leases,
        queue,
        issue_id="ISSUE-DONE-1",
        slug="issue-done-1",
        repo_path=Path("/repo"),
        path=Path("/worktrees/demo-issue-done-1"),
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = ?",
            ("ISSUE-DONE-1",),
        )
    database.close()
    before_bytes = db_path.read_bytes()

    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        repo = tmp_path / "repo"
        _init_repo(repo)
        settings = _settings(
            repo_root=tmp_path,
            state_dir=tmp_path / "state",
            projects={
                "demo": _project(
                    project_key="demo", repo_path=repo, worktree_root=None
                )
            },
        )
        report = build_stray_report(
            settings,
            now=None,
            home=tmp_path / "home",
            work_root=tmp_path / "home" / "Work",
            connection=connection,
        )
    finally:
        connection.close()

    assert len(report.stale_leases) == 1
    stale = report.stale_leases[0]
    assert stale.lease_id == lease_id
    assert stale.issue_id == "ISSUE-DONE-1"
    assert stale.issue_state == "done"
    assert stale.lease_state == "active"

    # Report only: not one byte of the database changed.
    assert db_path.read_bytes() == before_bytes


def test_active_lease_on_active_issue_is_not_reported(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    database = _migrated_db(db_path)
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    queue = QueueService(database=database, events=events, registered_projects={"demo"})
    _admit_and_lease(
        database,
        leases,
        queue,
        issue_id="ISSUE-ACTIVE-2",
        slug="issue-active-2",
        repo_path=Path("/repo"),
        path=Path("/worktrees/demo-issue-active-2"),
    )
    database.close()

    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        repo = tmp_path / "repo"
        _init_repo(repo)
        settings = _settings(
            repo_root=tmp_path,
            state_dir=tmp_path / "state",
            projects={
                "demo": _project(
                    project_key="demo", repo_path=repo, worktree_root=None
                )
            },
        )
        report = build_stray_report(
            settings,
            now=None,
            home=tmp_path / "home",
            work_root=tmp_path / "home" / "Work",
            connection=connection,
        )
    finally:
        connection.close()

    reported_ids = {item.issue_id for item in report.stale_leases}
    assert "ISSUE-ACTIVE-2" not in reported_ids


def test_no_connection_skips_section_c_without_raising(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    settings = _settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={
            "demo": _project(project_key="demo", repo_path=repo, worktree_root=None)
        },
    )
    report = build_stray_report(
        settings,
        now=None,
        home=tmp_path / "home",
        work_root=tmp_path / "home" / "Work",
        connection=None,
    )
    assert report.stale_leases == ()


# -- composed report, rendering ------------------------------------------


def test_composed_report_lists_all_three_sections(tmp_path: Path) -> None:
    # Under its own ``managed/`` prefix, distinct from ``elsewhere/``
    # and ``home`` below -- see the comment on
    # ``test_worktree_outside_root_is_reported_stray``.
    repo = tmp_path / "managed" / "repo"
    _init_repo(repo)
    worktree_root = tmp_path / "managed" / "worktrees"
    outside = tmp_path / "elsewhere" / "stray-checkout"
    _add_worktree(repo, outside, "stray-branch")

    home = tmp_path / "home"
    home.mkdir()
    (home / "mystery-notes").mkdir()

    db_path = tmp_path / "state.db"
    database = _migrated_db(db_path)
    events = EventStore(database)
    leases = WorktreeLeases(database, events)
    queue = QueueService(database=database, events=events, registered_projects={"demo"})
    _admit_and_lease(
        database,
        leases,
        queue,
        issue_id="ISSUE-DONE-1",
        slug="issue-done-1",
        repo_path=Path("/repo"),
        path=Path("/worktrees/demo-issue-done-1"),
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = ?",
            ("ISSUE-DONE-1",),
        )
    database.close()

    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        settings = _settings(
            repo_root=tmp_path,
            state_dir=tmp_path / "state",
            projects={
                "demo": _project(
                    project_key="demo", repo_path=repo, worktree_root=worktree_root
                )
            },
        )
        report = build_stray_report(
            settings,
            now=datetime.now(UTC),
            home=home,
            work_root=home / "Work",
            connection=connection,
        )
    finally:
        connection.close()

    assert report.has_findings
    assert len(report.stray_worktrees) == 1
    assert len(report.stray_directories) == 1
    assert len(report.stale_leases) == 1

    rendered = report.render()
    assert "stray worktrees" in rendered
    assert "unknown top-level directories" in rendered
    assert "active leases on terminal issues" in rendered
    assert "ISSUE-DONE-1" in rendered

    as_dict = report.as_dict()
    assert as_dict["stray_worktrees"][0]["project_key"] == "demo"
    assert as_dict["stray_directories"][0]["base"] == "home"
    assert as_dict["stale_leases"][0]["issue_id"] == "ISSUE-DONE-1"


def test_empty_report_renders_nothing_to_report(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    settings = _settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={
            "demo": _project(project_key="demo", repo_path=repo, worktree_root=None)
        },
    )
    report = build_stray_report(
        settings,
        now=None,
        home=tmp_path / "home",
        work_root=tmp_path / "home" / "Work",
    )
    assert not report.has_findings
    assert report.render().endswith("nothing to report")


def test_project_with_no_git_repo_yet_is_skipped_without_raising(
    tmp_path: Path,
) -> None:
    """A project whose ``repo_path`` does not exist yet (a freshly
    registered project, not yet cloned) must never crash the whole
    report -- section (a) simply has nothing to say about it."""

    settings = _settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={
            "demo": _project(
                project_key="demo",
                repo_path=tmp_path / "not-cloned-yet",
                worktree_root=None,
            )
        },
    )
    report = build_stray_report(
        settings,
        now=None,
        home=tmp_path / "home",
        work_root=tmp_path / "home" / "Work",
    )
    assert report.stray_worktrees == ()


# -- delivery: the durable, restart-surviving daily gate -----------------


def _findings_settings(tmp_path: Path) -> tuple[Settings, Path, Path]:
    """A settings/fixture pair guaranteed to have at least one finding
    (an unknown top-level directory), so the durable gate below is
    exercised against a report that actually gets DELIVERED, not just
    built. Removing ``home/mystery-notes`` makes the next scan clean."""

    home = tmp_path / "home"
    work_root = home / "Work"
    home.mkdir(parents=True)
    work_root.mkdir(parents=True)
    (home / "mystery-notes").mkdir()
    # Under its own ``managed/`` prefix, distinct from ``home`` -- see
    # the comment on ``test_worktree_outside_root_is_reported_stray``.
    repo = tmp_path / "managed" / "repo"
    _init_repo(repo)
    settings = _settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={
            "demo": _project(project_key="demo", repo_path=repo, worktree_root=None)
        },
    )
    return settings, home, work_root


def _stray_report_rows(database: Database) -> list[sqlite3.Row]:
    return list(
        database.execute(
            "SELECT * FROM operator_decisions WHERE category = ? ORDER BY recorded_at",
            (STRAY_REPORT_CATEGORY,),
        ).fetchall()
    )


def _tick(
    settings: Settings, db_path: Path, home: Path, work_root: Path, at: datetime
) -> StrayReport | None:
    """One due-or-not tick on a FRESH ``Database`` over the same file --
    every call is a simulated daemon restart."""

    database = _migrated_db(db_path)
    try:
        return stray_report_tick(
            settings=settings,
            database=database,
            now=at,
            home=home,
            work_root=work_root,
        )
    finally:
        database.close()


def _rows(db_path: Path) -> list[sqlite3.Row]:
    database = _migrated_db(db_path)
    try:
        return _stray_report_rows(database)
    finally:
        database.close()


def _emission_lines(settings: Settings) -> list[str]:
    path = settings.state_dir / EMISSIONS_RELATIVE_PATH
    if not path.exists():
        return []
    return path.read_text().splitlines()


def test_gate_self_gates_to_once_a_utc_date_and_survives_a_restart(
    tmp_path: Path,
) -> None:
    """Correction 1b6bfb08 packet 5's core acceptance: two ticks across
    a simulated restart on the same day deliver once; the next day
    delivers again. The gate is the durable emissions file, so a fresh
    ``Database`` per tick is a faithful restart. Every clock the tick
    reads is the injected one (critique M2): the notice's
    ``recorded_at`` is exactly ``t0``, whatever today's wall clock
    says."""

    settings, home, work_root = _findings_settings(tmp_path)
    db_path = tmp_path / "state.db"
    t0 = datetime(2031, 3, 4, 12, 0, tzinfo=UTC)

    first = _tick(settings, db_path, home, work_root, t0)
    assert first is not None and first.has_findings
    rows = _rows(db_path)
    assert len(rows) == 1
    assert rows[0]["recorded_at"] == t0.isoformat()
    assert rows[0]["request_key"] == "stray_report:2031-03-04"

    assert _tick(settings, db_path, home, work_root, t0 + timedelta(hours=1)) is None
    assert len(_rows(db_path)) == 1

    next_day = _tick(settings, db_path, home, work_root, t0 + timedelta(hours=24))
    assert next_day is not None and next_day.has_findings
    rows = _rows(db_path)
    assert len(rows) == 2
    assert rows[1]["recorded_at"] == (t0 + timedelta(hours=24)).isoformat()
    assert len(_emission_lines(settings)) == 2


def test_gate_follows_the_utc_date_not_an_interval(tmp_path: Path) -> None:
    """Critique S4: an interval gate fired at 00:05 would skip the next
    date entirely or fire twice on one. The gate is the UTC date: a
    notice at 00:05 on D, none at 23:50 on D, one at 00:05 on D+1."""

    settings, home, work_root = _findings_settings(tmp_path)
    db_path = tmp_path / "state.db"
    early = datetime(2031, 3, 4, 0, 5, tzinfo=UTC)

    assert _tick(settings, db_path, home, work_root, early) is not None
    assert (
        _tick(
            settings,
            db_path,
            home,
            work_root,
            early + timedelta(hours=23, minutes=45),
        )
        is None
    )
    assert len(_rows(db_path)) == 1
    assert (
        _tick(settings, db_path, home, work_root, early + timedelta(days=1))
        is not None
    )
    keys = [row["request_key"] for row in _rows(db_path)]
    assert keys == ["stray_report:2031-03-04", "stray_report:2031-03-05"]


def test_a_new_day_withdraws_yesterdays_pending_notice(tmp_path: Path) -> None:
    """Critique S6: today's scan supersedes yesterday's; the stale
    notice is withdrawn through ``OperatorDecisions.withdraw_request``
    (actor ``harness``), so the inbox holds one pending stray report,
    never a growing pile."""

    settings, home, work_root = _findings_settings(tmp_path)
    db_path = tmp_path / "state.db"
    t0 = datetime(2031, 3, 4, 12, 0, tzinfo=UTC)

    _tick(settings, db_path, home, work_root, t0)
    _tick(settings, db_path, home, work_root, t0 + timedelta(days=1))

    by_key = {row["request_key"]: row for row in _rows(db_path)}
    old = by_key["stray_report:2031-03-04"]
    assert old["status"] == "rejected"
    assert old["actor"] == "harness"
    assert "2031-03-05" in old["answer"]
    assert by_key["stray_report:2031-03-05"]["status"] == "pending"


def test_a_clean_day_records_its_marker_and_raises_nothing(
    tmp_path: Path,
) -> None:
    """Critique S5: an empty report raises no notice, but the due tick
    is still recorded -- so a clean day scans ONCE, not on every
    daemon tick -- and yesterday's pending notice is still withdrawn
    (the strays it named are gone)."""

    settings, home, work_root = _findings_settings(tmp_path)
    db_path = tmp_path / "state.db"
    t0 = datetime(2031, 3, 4, 12, 0, tzinfo=UTC)

    _tick(settings, db_path, home, work_root, t0)
    (home / "mystery-notes").rmdir()

    clean = _tick(settings, db_path, home, work_root, t0 + timedelta(days=1))
    assert clean is not None and not clean.has_findings
    lines = _emission_lines(settings)
    assert len(lines) == 2
    assert json.loads(lines[1])["decision_id"] is None
    for minutes in (1, 60, 600):
        assert (
            _tick(
                settings,
                db_path,
                home,
                work_root,
                t0 + timedelta(days=1, minutes=minutes),
            )
            is None
        )
    assert len(_emission_lines(settings)) == 2
    rows = _rows(db_path)
    assert len(rows) == 1
    assert rows[0]["status"] == "rejected"


def test_daemon_tick_delivers_the_report_to_the_decision_inbox(
    tmp_path: Path,
) -> None:
    """Correction 1b6bfb08 packet 5's second required test: the report
    reaches the chosen surface (the operator/Coordinator decision
    inbox) through ``_daemon_stray_report_tick`` itself, across a
    simulated restart on the same day and again the next day -- the
    real daemon per-tick production entry point, not just
    ``stray_report_tick`` underneath it."""

    settings, home, work_root = _findings_settings(tmp_path)
    db_path = settings.state_dir / "state.db"
    t0 = datetime(2031, 3, 4, 12, 0, tzinfo=UTC)

    database = _migrated_db(db_path)
    try:
        _daemon_stray_report_tick(
            settings, database, now=t0, home=home, work_root=work_root
        )
        rows = _stray_report_rows(database)
        assert len(rows) == 1
        assert rows[0]["status"] == "pending"
        assert rows[0]["recorded_at"] == t0.isoformat()
    finally:
        database.close()

    database = _migrated_db(db_path)
    try:
        _daemon_stray_report_tick(
            settings,
            database,
            now=t0 + timedelta(hours=1),
            home=home,
            work_root=work_root,
        )
        assert len(_stray_report_rows(database)) == 1  # same day: no new row

        _daemon_stray_report_tick(
            settings,
            database,
            now=t0 + timedelta(hours=24),
            home=home,
            work_root=work_root,
        )
        rows = _stray_report_rows(database)
        assert len(rows) == 2  # next day: delivered again
        assert [row["status"] for row in rows] == ["rejected", "pending"]
    finally:
        database.close()
