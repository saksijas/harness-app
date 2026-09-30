"""INFRA-591: a missing project path pauses only that project and never
reads as 0 bytes of free disk.

Driven through the real entry points: ``open_runtime`` (daemon
startup), the runtime's ``service.start``/``service.tick`` (the
resource sampler, the durable sample, planning), ``read_host_pressure``
(the child-launch hold) and ``explain.load_project_facts`` (the
``explain``/``board`` projection).
"""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from hermes_orchestrator.config import load_settings
from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.explain import (
    build_board,
    explain_issue,
    render_board,
    render_issue,
)
from hermes_orchestrator.project_pauses import (
    PROJECT_PATH_PAUSE_ACTOR,
    read_pause,
)
from hermes_orchestrator.resources import (
    PressureLevel,
    ResourceSampler,
    read_host_pressure,
)
from hermes_orchestrator.runtime import open_runtime
from tests.test_runtime import EligibleProfileCommand, FakeKeychain, active_repo

_GIB = 1024**3


def _two_project_repo(tmp_path: Path) -> tuple[Path, Path, Path]:
    """``active_repo``'s ``demo`` project plus a second ``lab`` project
    with its own repository folder (distinct keys, paths, Linear
    teams and GitHub repos), calibrated thresholds so the sample
    classifies."""

    repo_root, state_dir = active_repo(tmp_path)
    lab = tmp_path / "lab-repo"
    lab.mkdir()
    config = repo_root / "config"
    projects = (config / "projects.yaml").read_text(encoding="utf-8")
    (config / "projects.yaml").write_text(
        projects + "  lab:\n"
        "    linear_team: laboratory\n"
        f"    repo_path: {lab}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/lab\n",
        encoding="utf-8",
    )
    linear = (config / "linear.yaml").read_text(encoding="utf-8")
    (config / "linear.yaml").write_text(
        linear + "  laboratory:\n"
        "    team_id: team-laboratory\n"
        "    status_ids:\n"
        "      Todo: lab-todo\n"
        "      In Development: lab-development\n"
        "      Review: lab-review\n"
        "      QA: lab-qa\n"
        "      Done: lab-done\n",
        encoding="utf-8",
    )
    (config / "policies.local.yaml").write_text(
        "mode: active\n"
        "resource_thresholds:\n"
        "  calibrated: true\n"
        "  yellow_available_memory_gib: 4\n"
        "  red_available_memory_gib: 2\n"
        "  yellow_available_disk_gib: 16\n"
        "  red_available_disk_gib: 8\n",
        encoding="utf-8",
    )
    return repo_root, state_dir, lab


class _Psutil:
    def virtual_memory(self) -> SimpleNamespace:
        return SimpleNamespace(available=32 * _GIB, total=64 * _GIB)

    def swap_memory(self) -> SimpleNamespace:
        return SimpleNamespace(used=0)

    def getloadavg(self) -> tuple[float, float, float]:
        return (1.0, 1.0, 1.0)

    def cpu_count(self, logical: bool = True) -> int:
        return 8


def _disk_usage(path: Path) -> SimpleNamespace:
    # The real call's failure mode for a missing path.
    if not path.exists():
        raise FileNotFoundError(path)
    return SimpleNamespace(free=51 * _GIB)


def _admit(runtime, issue_id: str, project_key: str) -> None:
    runtime.queue.admit(
        AdmissionRequest(
            issue_id=issue_id,
            project_key=project_key,
            linear_priority=2,
            admitted_by="operator",
            instruction_id=f"chat-{issue_id}",
        )
    )


def _path_events(runtime) -> list[tuple[str, str, str]]:
    rows = runtime.database.execute(
        "SELECT event_type, aggregate_id, actor FROM events "
        "WHERE event_type IN ('project.paused', 'project.resumed') "
        "ORDER BY rowid"
    ).fetchall()
    return [(r["event_type"], r["aggregate_id"], r["actor"]) for r in rows]


def test_missing_project_path_pauses_only_that_project_and_resumes_itself(
    tmp_path: Path,
) -> None:
    repo_root, state_dir, lab = _two_project_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    shutil.rmtree(lab)

    # Daemon startup: no ValueError for the missing path.
    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        pause = read_pause(runtime.database, "lab")
        assert pause is not None
        assert pause.actor == PROJECT_PATH_PAUSE_ACTOR
        assert pause.reason.startswith(f"project_path_missing: {lab} ")
        assert read_pause(runtime.database, "demo") is None
        assert _path_events(runtime) == [
            ("project.paused", "lab", PROJECT_PATH_PAUSE_ACTOR)
        ]

        # The real sampler over the real repository map: the missing
        # project reads unknown (null), never 0, and the band is the
        # one the readable targets give.
        runtime.service._sampler._psutil = _Psutil()
        runtime.service._sampler._disk_usage = _disk_usage
        runtime.service._sampler._memory_pressure = lambda: None
        _admit(runtime, "ENG-1", "demo")
        _admit(runtime, "LAB-1", "lab")

        # explain/board: the missing project reads paused with the reason.
        now = datetime.now(UTC)
        board = render_board(
            build_board(runtime.database, "lab", now=now, slot_limit=1)
        )
        assert "project_path_missing" in board
        lab_issue = explain_issue(runtime.database, "LAB-1", now=now, slot_limit=1)
        assert lab_issue.next.code == "project_paused"
        # Reviewer-fix (INFRA-591): the next action never names ``resume``
        # for the daemon's own path pause -- the next tick would undo it.
        assert '"intent": "resume"' not in lab_issue.next.reason
        assert lab_issue.next.command is None
        assert "repo_path" in lab_issue.next.reason
        assert "project_path_missing" in render_issue(lab_issue)
        demo_issue = explain_issue(runtime.database, "ENG-1", now=now, slot_limit=1)
        assert demo_issue.next.code != "project_paused"
        assert "project_path_missing" not in render_board(
            build_board(runtime.database, "demo", now=now, slot_limit=1)
        )
        runtime.service.start()
        tick = runtime.service.tick()
        assert tick.snapshot.disk_free_bytes["lab"] is None
        assert tick.snapshot.disk_free_bytes["demo"] == 51 * _GIB
        assert tick.snapshot.pressure is PressureLevel.GREEN
        row = runtime.database.execute(
            "SELECT disk_json, pressure FROM resource_samples "
            "ORDER BY sampled_at DESC LIMIT 1"
        ).fetchone()
        assert json.loads(row["disk_json"])["lab"] is None
        assert row["pressure"] == "green"
        hold = read_host_pressure(
            runtime.database,
            now=tick.snapshot.sampled_at + timedelta(seconds=1),
            policy=settings.policy,
            os_pressure=lambda: None,
        )
        assert hold.held is None and hold.disk_low is None

        # The other project dispatches; the missing one plans nothing.
        planned = {action.issue_id for action in tick.planned_actions}
        assert "ENG-1" in planned
        assert "LAB-1" not in planned

        # Replay: a second tick with the path still missing writes no
        # new pause event.
        runtime.service.tick()
        assert _path_events(runtime) == [
            ("project.paused", "lab", PROJECT_PATH_PAUSE_ACTOR)
        ]

        # Path restored: the next tick lifts the pause, no hand step.
        lab.mkdir()
        restored = runtime.service.tick()
        assert read_pause(runtime.database, "lab") is None
        assert _path_events(runtime) == [
            ("project.paused", "lab", PROJECT_PATH_PAUSE_ACTOR),
            ("project.resumed", "lab", PROJECT_PATH_PAUSE_ACTOR),
        ]
        assert restored.snapshot.disk_free_bytes["lab"] == 51 * _GIB
        assert "LAB-1" in {a.issue_id for a in restored.planned_actions}

        # Replay after resume writes nothing new either.
        runtime.service.tick()
        assert len(_path_events(runtime)) == 2
    finally:
        runtime.close()


def test_operator_resume_while_path_missing_is_repaused_once_next_tick(
    tmp_path: Path,
) -> None:
    """INFRA-591 fix 2: an operator's ``resume`` while the path is still
    missing is not pinned open by any special-case -- it succeeds like
    any other resume (``resume_in`` never gates on who paused), and the
    very next tick's reconciliation sees the still-missing path and
    re-pauses it, exactly once, never a duplicate."""

    repo_root, state_dir, lab = _two_project_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    shutil.rmtree(lab)
    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        assert _path_events(runtime) == [
            ("project.paused", "lab", PROJECT_PATH_PAUSE_ACTOR)
        ]
        pauses = runtime.project_pauses
        assert pauses is not None

        resumed = pauses.resume("lab", actor="operator")
        assert resumed is not None and resumed.actor == PROJECT_PATH_PAUSE_ACTOR
        assert read_pause(runtime.database, "lab") is None

        # The path is still gone, so the very next tick re-pauses it --
        # exactly one new event, never a duplicate.
        runtime.service.start()
        runtime.service.tick()
        pause = read_pause(runtime.database, "lab")
        assert pause is not None and pause.actor == PROJECT_PATH_PAUSE_ACTOR
        assert _path_events(runtime) == [
            ("project.paused", "lab", PROJECT_PATH_PAUSE_ACTOR),
            ("project.resumed", "lab", "operator"),
            ("project.paused", "lab", PROJECT_PATH_PAUSE_ACTOR),
        ]

        # A second tick with the path still missing writes nothing more.
        runtime.service.tick()
        assert len(_path_events(runtime)) == 3
    finally:
        runtime.close()


def test_path_reconcile_never_lifts_an_operator_pause(tmp_path: Path) -> None:
    repo_root, state_dir, lab = _two_project_repo(tmp_path)
    settings = load_settings(repo_root, state_dir)
    runtime = open_runtime(
        settings,
        enable_live=True,
        profile_command=EligibleProfileCommand(),
        keychain=FakeKeychain(),
        base_env={},
    )
    try:
        pauses = runtime.project_pauses
        assert pauses is not None
        pauses.pause("lab", reason="operator hold", actor="operator")
        shutil.rmtree(lab)
        result = pauses.reconcile_project_paths({"lab": lab})
        assert result.paused == () and result.resumed == ()
        lab.mkdir()
        result = pauses.reconcile_project_paths({"lab": lab})
        assert result.resumed == ()
        kept = read_pause(runtime.database, "lab")
        assert kept is not None and kept.actor == "operator"
    finally:
        runtime.close()


def test_unreadable_target_is_unknown_and_ignored_by_the_red_floor() -> None:
    sampler = ResourceSampler(
        psutil_module=_Psutil(),
        policy=load_policy_calibrated(),
        repository_paths={
            "present": Path("/"),
            "gone": Path("/nonexistent/infra-591"),
        },
        disk_usage=_disk_usage,
    )
    snapshot = sampler.sample()
    assert snapshot.disk_free_bytes["gone"] is None
    assert snapshot.pressure is PressureLevel.GREEN


def load_policy_calibrated():
    from hermes_orchestrator.config import PolicyConfig, ResourcePolicy

    return PolicyConfig(
        resource_thresholds=ResourcePolicy(
            calibrated=True,
            yellow_available_memory_gib=4,
            red_available_memory_gib=2,
            yellow_available_disk_gib=16,
            red_available_disk_gib=8,
        )
    )
