"""INFRA-551: the post-merge A/B comparison rides the CI ledger.

Every scenario drives the real daemon entry point
(``CiSettlementTick.tick_project``) over the real migrated database from
``Acceptance``, with a real git checkout whose commits are the merge
shas (distinct from the PR head shas) and tiny python scripts standing
in for ``pnpm ab:capture`` / ``pnpm ab:diff``. The child runner is the
real ``python -m hermes_orchestrator.post_merge_ab`` process.
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from hermes_orchestrator.ci_settlement import CiSettlementTick
from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.config import PostMergeAbConfig, ProjectConfig
from hermes_orchestrator.merge import ProvenMerge
from hermes_orchestrator.post_merge_ab import (
    CODE_ATTEMPTS_EXHAUSTED,
    CODE_NOT_CONFIGURED,
    CODE_NOT_EXHAUSTED,
    FINISHED,
    HELD_HOST_PRESSURE,
    HELD_PAUSED,
    LEASE_KIND,
    RETRY_GRANTED,
    SPAWNED,
    STARTED,
    PostMergeAbRefused,
    PostMergeAbRunner,
    _Run,
)
from tests.integration.test_codex_merge_acceptance import (
    NOW,
    PROJECTS,
    REPOSITORY,
    Acceptance,
)
from tests.test_ci_settlement import FakeCiRepairPort, FakeDeliveryPort

CAPTURE = """
import os, pathlib, subprocess, sys, time
root = pathlib.Path(sys.argv[1])
head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True,
                      text=True, check=True).stdout.strip()
with (root / "captured.log").open("a") as log:
    log.write(f"{sys.argv[2]} {head} {sys.argv[3]}\\n")
mode = (root / "capture.mode").read_text().strip()
if mode == "needdeps" and not pathlib.Path("node_modules/tsx/cli.mjs").exists():
    print("sh: tsx: command not found", file=sys.stderr)
    sys.exit(127)
if mode == "sleep":
    (root / "capture.pid").write_text(str(os.getpid()))
    time.sleep(30)
if mode == "gate":
    end = time.monotonic() + 30
    while not (root / "release").exists() and time.monotonic() < end:
        time.sleep(0.05)
print("> jo-loans@1.0.0 ab:capture")
if mode == "wrongsha":
    print("captured_sha=" + "0" * 40)
elif mode == "json":
    print('{"arm": "cand", "sha": "' + head + '"}')
elif mode != "nosha":
    print("captured_sha=" + head)
sys.exit(0)
"""

DIFF = """
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
report_path = sys.argv[2] if len(sys.argv) > 2 else None
mode = (root / "diff.mode").read_text().strip()
BANNER = "\\n> jo-loans@1.0.0 ab:diff /repo\\n> tsx scripts/ab/diff.ts --json\\n"
LIFECYCLE = " ELIFECYCLE  Command failed with exit code 1."

def emit(report, code, noisy=False):
    if report_path is not None:
        pathlib.Path(report_path).write_text(json.dumps(report))
        print(BANNER + "wrote " + report_path)
    else:
        if noisy:
            print(BANNER)
            print(json.dumps(report, indent=2))
            print(LIFECYCLE)
        else:
            print(json.dumps(report))
    sys.exit(code)

if mode == "pass":
    emit({"regressions": 0, "compared": 12}, 0)
if mode == "regress":
    emit({"regressions": 3, "examples": ["loan_status_drift"]}, 1)
if mode == "noisy":
    emit({"regressions": 2, "examples": [{"class": "loan_status_drift"}]}, 1, True)
if mode == "huge":
    emit({"regressions": 1, "examples": ["x" * 64] * 5000}, 1, True)
if mode == "error":
    emit({"error": "reference arm r-2026-09 not found"}, 1, True)
if mode == "zero":
    emit({"regressions": 0}, 1, True)
print("Traceback: boom")
sys.exit(2)
"""


@dataclass
class Clock:
    at: datetime

    def __call__(self) -> datetime:
        return self.at


@dataclass
class Harness:
    acceptance: Acceptance
    runner: PostMergeAbRunner
    tick: CiSettlementTick
    repairs: FakeCiRepairPort
    root: Path
    commits: list[str]
    clock: Clock

    def mode(self, *, capture: str = "ok", diff: str = "pass") -> None:
        (self.root / "capture.mode").write_text(capture)
        (self.root / "diff.mode").write_text(diff)

    def merge(self, index: int, *, project_key: str = "demo") -> str:
        merge_sha = self.commits[index]
        self.acceptance.window.record_merge(
            ProvenMerge(
                project_key=project_key,
                repository=REPOSITORY,
                pr_number=100 + index,
                candidate_sha=f"{index:x}ead".ljust(40, "f"),
                candidate_branch=f"feature/pr-{100 + index}",
                merge_sha=merge_sha,
                integration_branch="main",
                relation="reviewed_tree_equivalent",
            )
        )
        return merge_sha

    async def pass_(self, project_key: str = "demo") -> Any:
        return await self.tick.tick_project(project_key)

    def captured(self) -> list[str]:
        path = self.root / "captured.log"
        if not path.exists():
            return []
        return [line.split()[0] for line in path.read_text().splitlines()]

    def captured_checkouts(self) -> list[str]:
        path = self.root / "captured.log"
        return [line.split()[2] for line in path.read_text().splitlines()]

    def events(self, event_type: str) -> list[dict[str, Any]]:
        rows = self.acceptance.database.execute(
            "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
            (event_type,),
        ).fetchall()
        return [json.loads(str(row["payload_json"])) for row in rows]

    def state(self, merge_sha: str) -> str:
        row = self.acceptance.database.execute(
            "SELECT state FROM ci_merge_ledger WHERE merge_sha = ?", (merge_sha,)
        ).fetchone()
        return str(row["state"])


def _git(cwd: Path, *words: str) -> str:
    return subprocess.run(
        ["git", *words], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def _checkout(path: Path, count: int) -> list[str]:
    path.mkdir()
    _git(path, "init", "--quiet", "--initial-branch", "main")
    _git(path, "config", "user.email", "ab@example.invalid")
    _git(path, "config", "user.name", "A/B test")
    commits = []
    for index in range(count):
        (path / "file.txt").write_text(f"{index}\n")
        _git(path, "add", "file.txt")
        _git(path, "commit", "--quiet", "-m", f"merge {index}")
        commits.append(_git(path, "rev-parse", "HEAD"))
    return commits


def _config(root: Path, **overrides: Any) -> PostMergeAbConfig:
    values: dict[str, Any] = {
        "checkout": root / "checkout",
        "capture_argv": (
            sys.executable,
            str(root / "capture.py"),
            str(root),
            "{merge_sha}",
            "{checkout}",
        ),
        "diff_argv": (sys.executable, str(root / "diff.py"), str(root)),
        "timeout_seconds": 30,
        "max_attempts": 2,
    }
    values.update(overrides)
    return PostMergeAbConfig(**values)


def _harness(
    tmp_path: Path, *, enabled: bool = True, others: tuple[str, ...] = (), **config
) -> Harness:
    root = tmp_path / "ab"
    root.mkdir()
    (root / "capture.py").write_text(CAPTURE)
    (root / "diff.py").write_text(DIFF)
    commits = _checkout(root / "checkout", 6)
    acceptance = Acceptance(tmp_path)
    project = PROJECTS["demo"]
    if enabled:
        project = project.model_copy(update={"post_merge_ab": _config(root, **config)})
    projects = {"demo": project}
    for other in others:
        projects[other] = project
    clock = Clock(NOW)
    runner = PostMergeAbRunner(
        database=acceptance.database,
        window=acceptance.window,
        projects=projects,
        run_root=tmp_path / "state" / "post-merge-ab",
        now=clock,
    )
    repairs = FakeCiRepairPort()
    tick = CiSettlementTick(
        projects=projects,
        window=acceptance.window,
        reviews=acceptance.service,
        repairs=repairs,
        delivery=FakeDeliveryPort(),
        ci_policy=lambda _project_key: "circleci",
        now=clock,
        post_merge_ab=runner,
    )
    harness = Harness(acceptance, runner, tick, repairs, root, commits, clock)
    harness.mode()
    return harness


def _green(harness: Harness, *merge_shas: str) -> None:
    for merge_sha in merge_shas:
        harness.acceptance.ci.results[merge_sha] = CiCheck(
            outcome="success", reason="all workflows succeeded"
        )


def _leases(harness: Harness) -> list[dict[str, Any]]:
    rows = harness.acceptance.database.execute(
        "SELECT * FROM process_leases WHERE kind = ? ORDER BY rowid",
        (LEASE_KIND,),
    ).fetchall()
    return [dict(row) for row in rows]


def _no_result_runner(harness: Harness) -> str:
    """A stand-in wrapper that lives long enough to be leased, then
    exits writing no result (``/usr/bin/true`` exits before it can be)."""

    path = harness.root / "no-result.sh"
    path.write_text("#!/bin/sh\nsleep 1\nexit 0\n")
    path.chmod(0o755)
    return str(path)


def _wait_pid(path: Path) -> int:
    import time

    end = time.monotonic() + 20
    while not path.exists() and time.monotonic() < end:
        time.sleep(0.05)
    return int(path.read_text())


# -- config ------------------------------------------------------------------


def test_post_merge_ab_is_optional_and_off_by_default() -> None:
    assert PROJECTS["demo"].post_merge_ab is None
    with pytest.raises(ValidationError, match="extra"):
        PostMergeAbConfig(
            checkout=Path("/x"), capture_argv=("a",), diff_argv=("b",), bogus=1
        )
    with pytest.raises(ValidationError):
        PostMergeAbConfig(checkout=Path("/x"), capture_argv=(), diff_argv=("b",))


def test_post_merge_ab_needs_ci_custody_to_route_through() -> None:
    with pytest.raises(ValidationError, match="INFRA-551"):
        ProjectConfig(
            linear_team="t",
            repo_path=Path("/repo"),
            integration_branch="main",
            github_repo="o/r",
            ci="none",
            post_merge_ab={
                "checkout": "/ab",
                "capture_argv": ["pnpm", "ab:capture"],
                "diff_argv": ["pnpm", "ab:diff"],
            },
        )


# -- feature off -------------------------------------------------------------


@pytest.mark.asyncio
async def test_feature_off_runs_nothing(tmp_path: Path) -> None:
    harness = _harness(tmp_path, enabled=False)
    harness.merge(0)
    report = await harness.pass_()
    assert report.post_merge_ab is None
    assert harness.events(STARTED) == []
    assert not (tmp_path / "state" / "post-merge-ab").exists()
    assert harness.captured() == []


# -- pass --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pass_records_passed_for_the_ab_authority(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    merge_sha = harness.merge(0)
    first = await harness.pass_()
    assert first.post_merge_ab.started == merge_sha
    harness.runner.join(60)
    second = await harness.pass_()
    assert second.post_merge_ab.recorded == ((merge_sha, "passed"),)
    [finished] = harness.events(FINISHED)
    assert finished["outcome"] == "passed"
    assert finished["report"] == {"regressions": 0, "compared": 12}
    assert finished["failure_recorded"] is False
    # The pass is its own authority's result: the ledger row is still
    # decided by the CI authorities, and nothing is routed.
    assert harness.state(merge_sha) == "unresolved"
    assert harness.repairs.register_calls == []
    # The checkout really ran the merge sha, and never runs it again.
    assert harness.captured() == [merge_sha]
    third = await harness.pass_()
    assert third.post_merge_ab.started is None
    assert len(harness.events(STARTED)) == 1


# -- regression --------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("ci", ["green", "pending"])
async def test_regression_produces_ci_repair_work(tmp_path: Path, ci: str) -> None:
    harness = _harness(tmp_path)
    harness.mode(diff="regress")
    merge_sha = harness.merge(0)
    if ci == "green":
        _green(harness, merge_sha)
    await harness.pass_()
    assert harness.state(merge_sha) == ("resolved" if ci == "green" else "unresolved")
    harness.runner.join(60)
    report = await harness.pass_()
    assert report.post_merge_ab.recorded == ((merge_sha, "regressed"),)
    assert report.post_merge_ab.routed == (merge_sha,)
    assert harness.state(merge_sha) == "failed"
    # The SAME pass registered the ordinary CI repair for it.
    assert ("demo", merge_sha) in harness.repairs.wakes
    packet = harness.repairs.wakes[("demo", merge_sha)].packet
    assert "post-merge A/B comparison" in packet.evidence
    assert "loan_status_drift" in packet.evidence
    row = harness.acceptance.database.execute(
        "SELECT packet_json FROM ci_merge_ledger WHERE merge_sha = ?", (merge_sha,)
    ).fetchone()
    stored = json.loads(str(row["packet_json"]))
    assert stored["failure_signature"]["authority"] == "post_merge_ab"
    if ci == "pending":
        # CircleCI never reported: it stays pending on the failure.
        assert stored["pending_authorities"] == ["circleci"]
    else:
        assert "pending_authorities" not in stored
    [recorded] = harness.events("ci_window.origin_failure_recorded")
    assert recorded["provider"] == "post_merge_ab"


@pytest.mark.asyncio
async def test_non_json_diff_failure_is_errored_not_a_regression(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path)
    harness.mode(diff="garbage")
    merge_sha = harness.merge(0)
    await harness.pass_()
    harness.runner.join(60)
    report = await harness.pass_()
    assert report.post_merge_ab.recorded == ((merge_sha, "errored"),)
    assert harness.state(merge_sha) == "unresolved"
    assert harness.repairs.register_calls == []


# -- collapse ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_pending_merges_collapse_to_the_newest_head(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    a, b, c = harness.merge(0), harness.merge(1), harness.merge(2)
    report = await harness.pass_()
    assert report.post_merge_ab.started == c
    assert report.post_merge_ab.covers == (b, a)
    harness.runner.join(60)
    await harness.pass_()
    await harness.pass_()
    assert harness.captured() == [c]
    assert [p["merge_sha"] for p in harness.events(STARTED)] == [c]


@pytest.mark.asyncio
async def test_merges_landing_mid_run_collapse_to_the_newest(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    harness.mode(capture="gate")
    a = harness.merge(0)
    assert (await harness.pass_()).post_merge_ab.started == a
    b, c = harness.merge(1), harness.merge(2)
    # One run at a time: the in-flight run holds the slot.
    busy = await harness.pass_()
    assert busy.post_merge_ab.running == a
    assert busy.post_merge_ab.started is None
    (harness.root / "release").write_text("go")
    harness.runner.join(60)
    report = await harness.pass_()
    assert report.post_merge_ab.recorded == ((a, "passed"),)
    assert report.post_merge_ab.started == c
    assert report.post_merge_ab.covers == (b,)
    harness.runner.join(60)
    await harness.pass_()
    assert harness.captured() == [a, c]
    assert [p["merge_sha"] for p in harness.events(STARTED)] == [a, c]


@pytest.mark.asyncio
async def test_one_run_at_a_time_across_projects(tmp_path: Path) -> None:
    harness = _harness(tmp_path, others=("other",))
    harness.mode(capture="gate")
    demo = harness.merge(0)
    other = harness.merge(1, project_key="other")
    assert (await harness.pass_()).post_merge_ab.started == demo
    report = await harness.pass_("other")
    assert report.post_merge_ab.started is None
    assert report.post_merge_ab.running == demo
    (harness.root / "release").write_text("go")
    harness.runner.join(60)
    await harness.pass_("demo")
    after = await harness.pass_("other")
    assert after.post_merge_ab.started == other
    harness.runner.join(60)
    await harness.pass_("other")
    assert [p["merge_sha"] for p in harness.events(STARTED)] == [demo, other]


# -- timeout, retry bound, clearing command ----------------------------------


@pytest.mark.asyncio
async def test_timeout_is_errored_retried_bounded_then_cleared(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, timeout_seconds=1, max_attempts=2)
    harness.mode(capture="sleep")
    merge_sha = harness.merge(0)
    await harness.pass_()
    harness.runner.join(60)
    report = await harness.pass_()
    assert report.post_merge_ab.recorded == ((merge_sha, "errored"),)
    [finished] = harness.events(FINISHED)
    assert finished["timed_out"] is True
    assert finished["reason"] == "timed out"
    # Errored is never a regression: nothing routed, row untouched.
    assert harness.state(merge_sha) == "unresolved"
    assert harness.repairs.register_calls == []
    # Bounded retry: not before the backoff ...
    assert report.post_merge_ab.started is None
    harness.clock.at += timedelta(minutes=6)
    retry = await harness.pass_()
    assert retry.post_merge_ab.started == merge_sha
    harness.runner.join(60)
    await harness.pass_()
    harness.clock.at += timedelta(minutes=6)
    # ... and not beyond max_attempts: a typed refusal with a clear.
    exhausted = await harness.pass_()
    assert exhausted.post_merge_ab.refusal == (merge_sha, CODE_ATTEMPTS_EXHAUSTED)
    assert len(harness.events(STARTED)) == 2
    # The clearing command grants a fresh set of attempts, once.
    harness.mode()
    assert harness.runner.grant_retry("demo", merge_sha)["granted"] is True
    assert harness.runner.grant_retry("demo", merge_sha)["replayed"] is True
    assert len(harness.events(RETRY_GRANTED)) == 1
    again = await harness.pass_()
    assert again.post_merge_ab.started == merge_sha
    harness.runner.join(60)
    done = await harness.pass_()
    assert done.post_merge_ab.recorded == ((merge_sha, "passed"),)


@pytest.mark.asyncio
async def test_retry_is_refused_unless_exhausted(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    merge_sha = harness.merge(0)
    with pytest.raises(PostMergeAbRefused) as refused:
        harness.runner.grant_retry("demo", merge_sha)
    assert refused.value.code == CODE_NOT_EXHAUSTED
    with pytest.raises(PostMergeAbRefused) as unknown:
        harness.runner.grant_retry("nope", merge_sha)
    assert unknown.value.code == CODE_NOT_CONFIGURED
    assert harness.events(RETRY_GRANTED) == []


@pytest.mark.asyncio
async def test_lost_runner_is_errored_after_its_lease(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    # A runner that exits without writing any result.
    harness.runner._python = _no_result_runner(harness)
    merge_sha = harness.merge(0)
    await harness.pass_()
    harness.runner.join(30)
    held = await harness.pass_()
    assert held.post_merge_ab.recorded == ()
    harness.clock.at += timedelta(seconds=30 + 121)
    report = await harness.pass_()
    assert report.post_merge_ab.recorded == ((merge_sha, "errored"),)
    [finished] = harness.events(FINISHED)
    assert finished["reason"].startswith("runner lost")
    # Its lease ended as a natural exit (reaped), never signalled.
    [lease] = _leases(harness)
    assert (lease["state"], lease["stop_reason"]) == ("stopped", "exited")


# -- replay and crash recovery -----------------------------------------------


@pytest.mark.asyncio
async def test_replay_is_a_no_op_and_a_restart_records_once(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    harness.mode(diff="regress")
    merge_sha = harness.merge(0)
    await harness.pass_()
    harness.runner.join(60)
    # Crash between run completion and record: the daemon restarts with
    # a fresh runner (no child handles) and records from the result file.
    restarted = PostMergeAbRunner(
        database=harness.acceptance.database,
        window=harness.acceptance.window,
        projects=harness.runner._projects,
        run_root=tmp_path / "state" / "post-merge-ab",
        now=harness.clock,
    )
    harness.tick._post_merge_ab = restarted
    report = await harness.pass_()
    assert report.post_merge_ab.recorded == ((merge_sha, "regressed"),)
    [started] = harness.events(STARTED)
    run = _Run(
        run_id=started["run_id"],
        project_key="demo",
        merge_sha=merge_sha,
        run_dir=Path(started["run_dir"]),
        deadline=datetime.fromisoformat(started["deadline"]),
    )
    result = json.loads((run.run_dir / "result.json").read_text())
    sequence = harness.acceptance.database.execute(
        "SELECT MAX(sequence) FROM events"
    ).fetchone()[0]
    # Replaying the same result -- by either runner -- writes nothing.
    assert restarted._record(run, result) is None
    assert harness.runner._record(run, result) is None
    again = await harness.pass_()
    assert again.post_merge_ab.recorded == ()
    assert again.post_merge_ab.started is None
    assert (
        harness.acceptance.database.execute(
            "SELECT MAX(sequence) FROM events"
        ).fetchone()[0]
        == sequence
    )
    assert len(harness.events(FINISHED)) == 1
    assert len(harness.events("ci_window.origin_failure_recorded")) == 1
    assert harness.state(merge_sha) == "failed"


@pytest.mark.asyncio
async def test_a_result_for_another_merge_is_errored(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    harness.mode(diff="regress")
    merge_sha = harness.merge(0)
    await harness.pass_()
    harness.runner.join(60)
    [started] = harness.events(STARTED)
    result_path = Path(started["run_dir"]) / "result.json"
    result = json.loads(result_path.read_text())
    result["head_sha"] = harness.commits[3]
    result_path.write_text(json.dumps(result))
    report = await harness.pass_()
    assert report.post_merge_ab.recorded == ((merge_sha, "errored"),)
    assert harness.state(merge_sha) == "unresolved"
    assert harness.repairs.register_calls == []


# -- the clearing command through the real CLI -------------------------------


def test_retry_cli_resolves_config_and_refuses_with_a_registered_clear(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    import hermes_orchestrator.cli as cli_module
    from hermes_orchestrator.config import load_settings
    from tests.test_cli import base_arguments, invoke

    repo_root, _state_dir = configured_repo
    projects = repo_root / "config" / "projects.yaml"
    projects.write_text(
        projects.read_text()
        + "    post_merge_ab:\n"
        + "      checkout: ../ab-checkout\n"
        + "      capture_argv: [pnpm, 'ab:capture']\n"
        + "      diff_argv: [pnpm, 'ab:diff', --json]\n"
    )
    settings = load_settings(repo_root)
    assert settings.projects["demo"].post_merge_ab.checkout == (
        repo_root.resolve().parent / "ab-checkout"
    )
    assert invoke([*base_arguments(configured_repo), "init"]).exit_code == 0
    monkeypatch.setattr(
        cli_module,
        "_open_merge_flow",
        lambda settings, runtime: SimpleNamespace(window=None),
    )
    result = invoke(
        [
            *base_arguments(configured_repo),
            "post-merge-ab-retry",
            "--project",
            "demo",
            "--merge-sha",
            "a" * 40,
            "--json",
        ]
    )
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["code"] == CODE_NOT_EXHAUSTED
    assert payload["refusal"]["code"] == CODE_NOT_EXHAUSTED
    assert payload["refusal"]["clear"].startswith("retry after ")


# -- critic findings: supersession, report parsing, capture identity ---------


async def _run_once(harness: Harness, project_key: str = "demo") -> Any:
    """Start (this pass), finish, and record (the next pass) one run."""

    await harness.pass_(project_key)
    harness.runner.join(60)
    return await harness.pass_(project_key)


@pytest.mark.asyncio
async def test_a_newer_head_supersedes_a_regression_only_once_its_ab_passed(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path)
    harness.mode(diff="regress")
    a = harness.merge(0)
    _green(harness, a)
    await harness.pass_()
    b = harness.merge(1)  # lands mid-run; its CI is still pending
    harness.runner.join(60)
    report = await harness.pass_()
    assert report.post_merge_ab.recorded == ((a, "regressed"),)
    # A newer unresolved head with no A/B pass of its own does NOT
    # supersede the regression: A stays failed and is really repaired.
    assert harness.state(a) == "failed"
    assert ("demo", a) in harness.repairs.wakes
    assert report.post_merge_ab.failure_recorded == (a,)
    assert report.post_merge_ab.routed == (a,)
    assert report.registered_repairs == (a,)
    # B's own run started in the same pass (A is a failed ancestor).
    assert report.post_merge_ab.started == b
    [_, b_started] = harness.events(STARTED)
    assert b_started["ancestors"] == [a]
    # B's own run regresses too: still no supersede.
    harness.runner.join(60)
    still = await harness.pass_()
    assert still.post_merge_ab.recorded == ((b, "regressed"),)
    assert harness.state(a) == "failed"
    # A later head whose A/B passed AND contains A supersedes it.
    harness.mode(diff="pass")
    c = harness.merge(2)
    fixed = await _run_once(harness)
    assert fixed.post_merge_ab.recorded == ((c, "passed"),)
    finished = harness.events(FINISHED)[-1]
    assert finished["contains"] == [b, a]
    assert harness.state(a) == "corrected"
    # Intake settles the oldest failed row per pass; B follows next pass.
    await harness.pass_()
    assert harness.state(b) == "corrected"


@pytest.mark.asyncio
async def test_a_passed_head_that_does_not_contain_the_regression_never_supersedes(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path)
    harness.mode(diff="regress")
    # The failed merge is commit 2; the newer ledger row is commit 1, an
    # ANCESTOR of it -- it never contained the regressed code.
    a = harness.merge(2)
    await _run_once(harness)
    assert harness.state(a) == "failed"
    harness.mode(diff="pass")
    b = harness.merge(1)
    report = await _run_once(harness)
    assert report.post_merge_ab.recorded == ((b, "passed"),)
    assert harness.events(FINISHED)[-1]["contains"] == []
    assert harness.state(a) == "failed"
    assert ("demo", a) in harness.repairs.wakes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "outcome"),
    [
        ("noisy", "regressed"),
        ("huge", "regressed"),
        ("error", "errored"),
        ("zero", "errored"),
        ("garbage", "errored"),
    ],
)
async def test_the_diff_report_is_found_in_noisy_pnpm_output(
    tmp_path: Path, mode: str, outcome: str
) -> None:
    harness = _harness(tmp_path)
    harness.mode(diff=mode)
    merge_sha = harness.merge(0)
    report = await _run_once(harness)
    assert report.post_merge_ab.recorded == ((merge_sha, outcome),)
    [finished] = harness.events(FINISHED)
    if outcome == "regressed":
        assert harness.state(merge_sha) == "failed"
        assert ("demo", merge_sha) in harness.repairs.wakes
    else:
        assert harness.state(merge_sha) == "unresolved"
        assert harness.repairs.register_calls == []
    if mode == "error":
        assert "reference arm r-2026-09 not found" in finished["reason"]
    if mode == "zero":
        assert "counts no regressions" in finished["reason"]


@pytest.mark.asyncio
async def test_the_diff_report_is_read_whole_from_the_report_path(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ab"
    harness = _harness(
        tmp_path,
        diff_argv=(sys.executable, str(root / "diff.py"), str(root), "{report_path}"),
    )
    harness.mode(diff="huge")
    merge_sha = harness.merge(0)
    report = await _run_once(harness)
    assert report.post_merge_ab.recorded == ((merge_sha, "regressed"),)
    [started] = harness.events(STARTED)
    written = Path(started["run_dir"]) / "diff-report.json"
    assert written.stat().st_size > 300 * 1024
    [finished] = harness.events(FINISHED)
    assert finished["reason"] == "post-merge A/B diff reported 1 regression(s)"
    assert "truncated" in finished["report"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("capture", "outcome"),
    [("json", "passed"), ("wrongsha", "errored"), ("nosha", "errored")],
)
async def test_the_capture_must_echo_the_merge_sha(
    tmp_path: Path, capture: str, outcome: str
) -> None:
    harness = _harness(tmp_path)
    harness.mode(capture=capture)
    merge_sha = harness.merge(0)
    report = await _run_once(harness)
    assert report.post_merge_ab.recorded == ((merge_sha, outcome),)
    [finished] = harness.events(FINISHED)
    if capture == "wrongsha":
        assert finished["reason"].startswith("ab:capture captured '0000")
    if capture == "nosha":
        assert finished["reason"].startswith("ab:capture did not echo")
    # ``{merge_sha}`` and ``{checkout}`` were substituted into the argv.
    assert harness.captured() == [merge_sha]
    assert harness.captured_checkouts() == [str(harness.root / "checkout")]


@pytest.mark.asyncio
async def test_the_checkout_is_cleaned_except_the_output_root(tmp_path: Path) -> None:
    harness = _harness(tmp_path, output_root="arms")
    checkout = harness.root / "checkout"
    (checkout / "stale.txt").write_text("left by an earlier run")
    (checkout / "arms").mkdir()
    (checkout / "arms" / "reference.json").write_text("{}")
    merge_sha = harness.merge(0)
    report = await _run_once(harness)
    assert report.post_merge_ab.recorded == ((merge_sha, "passed"),)
    assert not (checkout / "stale.txt").exists()
    assert (checkout / "arms" / "reference.json").exists()
    with pytest.raises(ValidationError):
        _config(harness.root, output_root="../outside")


@pytest.mark.asyncio
async def test_the_repair_packet_names_the_covered_merge_range(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path)
    a = harness.merge(0)
    await _run_once(harness)
    harness.mode(diff="regress")
    b, c, d = harness.merge(1), harness.merge(2), harness.merge(3)
    report = await _run_once(harness)
    assert report.post_merge_ab.recorded == ((d, "regressed"),)
    packet = harness.repairs.wakes[("demo", d)].packet
    assert (
        f"A/B covers 3 merge(s) after {a[:12]} through {d[:12]}: "
        f"{b[:12]}, {c[:12]}, {d[:12]}"
    ) in packet.evidence
    [_, started] = harness.events(STARTED)
    assert started["baseline"] == a
    assert started["covers"] == [c, b]


@pytest.mark.asyncio
async def test_exhaustion_is_journalled_once_and_surfaced_by_stuck(
    tmp_path: Path,
) -> None:
    from hermes_orchestrator import explain
    from hermes_orchestrator.post_merge_ab import EXHAUSTED

    harness = _harness(tmp_path, max_attempts=1)
    harness.mode(diff="garbage")
    merge_sha = harness.merge(0)
    await _run_once(harness)
    harness.clock.at += timedelta(minutes=6)
    for _ in range(3):
        refused = await harness.pass_()
        assert refused.post_merge_ab.refusal == (merge_sha, CODE_ATTEMPTS_EXHAUSTED)
    [exhausted] = harness.events(EXHAUSTED)
    assert exhausted["attempts"] == 1
    assert exhausted["grants"] == 0

    def stuck() -> list[explain.StuckItem]:
        board = explain.build_board(
            harness.acceptance.database, "demo", now=harness.clock.at, slot_limit=6
        )
        return [
            item
            for item in explain.stuck_items(board)
            if item.code == CODE_ATTEMPTS_EXHAUSTED
        ]

    [item] = stuck()
    assert item.identity == merge_sha
    assert item.clear.endswith(
        f"post-merge-ab-retry --project demo --merge-sha {merge_sha}"
    )
    assert "FENCE post_merge_ab_exhausted" in explain.render_board(
        explain.build_board(
            harness.acceptance.database, "demo", now=harness.clock.at, slot_limit=6
        )
    )
    # The clear lifts the fence; a second exhaustion journals once more.
    harness.runner.grant_retry("demo", merge_sha)
    assert stuck() == []
    await _run_once(harness)
    harness.clock.at += timedelta(minutes=6)
    await harness.pass_()
    await harness.pass_()
    assert [e["grants"] for e in harness.events(EXHAUSTED)] == [0, 1]
    assert len(stuck()) == 1
    # A newer merge lifts it too: the exhausted merge is no longer run.
    harness.merge(1)
    assert stuck() == []


def _gone(pid: int) -> bool:
    import psutil

    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


@pytest.mark.asyncio
async def test_a_restarted_runner_kills_the_orphaned_run_after_its_lease(
    tmp_path: Path,
) -> None:
    import time

    harness = _harness(tmp_path)
    harness.mode(capture="sleep")
    merge_sha = harness.merge(0)
    await harness.pass_()
    pid_file = harness.root / "capture.pid"
    end = time.monotonic() + 20
    while not pid_file.exists() and time.monotonic() < end:
        time.sleep(0.05)
    capture_pid = int(pid_file.read_text())
    assert not _gone(capture_pid)
    # The daemon restarts: the new runner holds no child handle.
    restarted = PostMergeAbRunner(
        database=harness.acceptance.database,
        window=harness.acceptance.window,
        projects=harness.runner._projects,
        run_root=tmp_path / "state" / "post-merge-ab",
        now=harness.clock,
    )
    harness.tick._post_merge_ab = restarted
    harness.clock.at += timedelta(seconds=30 + 121)
    report = await harness.pass_()
    assert report.post_merge_ab.recorded == ((merge_sha, "errored"),)
    harness.runner.join(10)  # reap the killed wrapper
    end = time.monotonic() + 10
    while not _gone(capture_pid) and time.monotonic() < end:
        time.sleep(0.05)
    assert _gone(capture_pid)
    # The stop went through the registry, against the recorded lease.
    [lease] = _leases(harness)
    assert lease["state"] == "stopped"
    assert lease["stop_reason"] in ("terminated", "killed")
    assert lease["stop_checkpoint_id"].startswith("post_merge_ab.deadline:")


@pytest.mark.asyncio
async def test_a_reused_pid_is_never_signalled(tmp_path: Path) -> None:
    """The lease's recorded identity no longer matches the pid (a reuse,
    simulated by moving the recorded create_time): the deadline stop is
    ``pid_reused`` and sends NO signal; the run is recorded lost."""

    import os
    import signal

    harness = _harness(tmp_path)
    harness.mode(capture="sleep")
    merge_sha = harness.merge(0)
    await harness.pass_()
    capture_pid = _wait_pid(harness.root / "capture.pid")
    [lease] = _leases(harness)
    wrapper_pid = int(lease["pid"])
    try:
        harness.acceptance.database.execute(
            "UPDATE process_leases SET create_time = create_time - 5 "
            "WHERE lease_id = ?",
            (lease["lease_id"],),
        )
        harness.clock.at += timedelta(seconds=30 + 121)
        report = await harness.pass_()
        assert report.post_merge_ab.recorded == ((merge_sha, "errored"),)
        [after] = _leases(harness)
        assert (after["state"], after["stop_reason"]) == ("expired", "pid_reused")
        assert after["last_signal"] is None
        assert not _gone(wrapper_pid)
        assert not _gone(capture_pid)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(wrapper_pid, signal.SIGKILL)
        harness.runner.join(10)


@pytest.mark.asyncio
async def test_a_removed_config_never_holds_the_host_wide_slot(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, others=("other",))
    harness.mode(capture="gate", diff="regress")
    other = harness.merge(1, project_key="other")
    assert (await harness.pass_("other")).post_merge_ab.started == other
    # The operator removes ``other``'s post_merge_ab; the daemon restarts
    # and never steps ``other`` again.
    projects = {
        "demo": harness.runner._projects["demo"],
        "other": PROJECTS["demo"],
    }
    restarted = PostMergeAbRunner(
        database=harness.acceptance.database,
        window=harness.acceptance.window,
        projects=projects,
        run_root=tmp_path / "state" / "post-merge-ab",
        now=harness.clock,
    )
    harness.tick._post_merge_ab = restarted
    demo = harness.merge(0)
    held = await harness.pass_("demo")
    assert held.post_merge_ab.running == other
    (harness.root / "release").write_text("go")
    harness.runner.join(60)
    freed = await harness.pass_("demo")
    # Its run is settled by demo's step (recorded, never routed) ...
    [finished] = harness.events(FINISHED)
    assert finished["merge_sha"] == other
    assert finished["outcome"] == "regressed"
    assert "no longer configures post_merge_ab" in finished["reason"]
    assert finished["failure_recorded"] is False
    assert harness.state(other) == "unresolved"
    assert freed.post_merge_ab.recorded == ()
    # ... and demo's own run takes the slot at once.
    assert freed.post_merge_ab.started == demo
    restarted.join(60)


@pytest.mark.asyncio
async def test_a_removed_config_run_with_no_result_is_lease_expired(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, others=("other",))
    harness.runner._python = _no_result_runner(harness)  # no result
    other = harness.merge(1, project_key="other")
    await harness.pass_("other")
    harness.runner.join(10)
    restarted = PostMergeAbRunner(
        database=harness.acceptance.database,
        window=harness.acceptance.window,
        projects={"demo": harness.runner._projects["demo"], "other": PROJECTS["demo"]},
        run_root=tmp_path / "state" / "post-merge-ab",
        now=harness.clock,
    )
    harness.tick._post_merge_ab = restarted
    demo = harness.merge(0)
    assert (await harness.pass_("demo")).post_merge_ab.running == other
    harness.clock.at += timedelta(seconds=30 + 121)
    freed = await harness.pass_("demo")
    [finished] = harness.events(FINISHED)
    assert finished["merge_sha"] == other
    assert finished["reason"].startswith("runner lost")
    assert freed.post_merge_ab.started == demo
    restarted.join(60)


# -- correction 27ef2793 ------------------------------------------------------


@pytest.mark.asyncio
async def test_ignored_dependencies_survive_the_per_run_clean(tmp_path: Path) -> None:
    """Packet 1: ``git clean -fdq`` (no ``-x``) keeps the ignored
    ``node_modules/`` a one-time install left, through the real child,
    on every run -- while an untracked leftover is still removed."""

    harness = _harness(tmp_path)
    harness.mode(capture="needdeps")
    checkout = harness.root / "checkout"
    (checkout / ".git" / "info" / "exclude").write_text("node_modules/\n")
    tsx = checkout / "node_modules" / "tsx" / "cli.mjs"
    tsx.parent.mkdir(parents=True)
    tsx.write_text("// installed once\n")
    first = harness.merge(0)
    report = await _run_once(harness)
    assert report.post_merge_ab.recorded == ((first, "passed"),)
    (checkout / "stale.txt").write_text("left by an earlier run")
    second = harness.merge(1)
    report = await _run_once(harness)
    assert report.post_merge_ab.recorded == ((second, "passed"),)
    assert tsx.read_text() == "// installed once\n"
    assert not (checkout / "stale.txt").exists()
    assert harness.captured() == [first, second]


@pytest.mark.asyncio
async def test_a_checkout_inside_another_repository_is_refused_untouched(
    tmp_path: Path,
) -> None:
    """Packet 2: a checkout that is a plain folder inside another repo
    is errored by the real child BEFORE any git mutation: the enclosing
    tree's head and its uncommitted edit survive."""

    enclosing = tmp_path / "enclosing"
    enclosing.mkdir()
    _git(enclosing, "init", "--quiet", "--initial-branch", "main")
    _git(enclosing, "config", "user.email", "ab@example.invalid")
    _git(enclosing, "config", "user.name", "A/B test")
    (enclosing / "notes.txt").write_text("committed\n")
    (enclosing / "sub").mkdir()
    (enclosing / "sub" / "keep.txt").write_text("tracked\n")
    _git(enclosing, "add", "-A")
    _git(enclosing, "commit", "--quiet", "-m", "enclosing")
    head = _git(enclosing, "rev-parse", "HEAD")
    (enclosing / "notes.txt").write_text("uncommitted edit\n")
    (enclosing / "sub" / "untracked.txt").write_text("mine\n")
    harness = _harness(tmp_path, checkout=enclosing / "sub")
    merge_sha = harness.merge(0)
    report = await _run_once(harness)
    assert report.post_merge_ab.recorded == ((merge_sha, "errored"),)
    [finished] = harness.events(FINISHED)
    assert finished["reason"].startswith(
        "the A/B checkout is not the root of its own git worktree"
    )
    assert _git(enclosing, "rev-parse", "HEAD") == head
    assert (enclosing / "notes.txt").read_text() == "uncommitted edit\n"
    assert (enclosing / "sub" / "untracked.txt").read_text() == "mine\n"
    assert _git(enclosing, "symbolic-ref", "--short", "HEAD") == "main"
    assert harness.captured() == []


def test_config_load_refuses_a_checkout_inside_a_repo_path(
    configured_repo: tuple[Path, Path],
) -> None:
    """Packet 2: config load refuses a checkout equal to or inside ANY
    project's ``repo_path`` (here the project's own)."""

    from hermes_orchestrator.config import load_settings

    repo_root, _state_dir = configured_repo
    projects = repo_root / "config" / "projects.yaml"
    original = projects.read_text()
    for checkout in ("ab-checkout", "nested/ab", "."):
        projects.write_text(
            original
            + "    post_merge_ab:\n"
            + f"      checkout: {checkout}\n"
            + "      capture_argv: [pnpm, 'ab:capture']\n"
            + "      diff_argv: [pnpm, 'ab:diff']\n"
        )
        with pytest.raises(ValueError, match=r"post_merge_ab\.checkout"):
            load_settings(repo_root)


@pytest.mark.asyncio
async def test_no_run_starts_while_wound_down_until_resume(tmp_path: Path) -> None:
    """Packet 4: the start waits (typed ``paused``, zero writes) while
    the system is wound down, and starts on the first pass after
    resume."""

    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.system_winddown import (
        complete_resume,
        request_resume,
        request_wind_down,
    )

    harness = _harness(tmp_path)
    database = harness.acceptance.database
    events = EventStore(database)
    request_wind_down(database, events=events, actor="operator", reason="off")
    merge_sha = harness.merge(0)
    sequence = database.execute("SELECT MAX(sequence) FROM events").fetchone()[0]
    held = await harness.pass_()
    assert held.post_merge_ab.held == HELD_PAUSED
    assert held.post_merge_ab.started is None
    assert harness.events(STARTED) == []
    assert _leases(harness) == []
    ab_writes = database.execute(
        "SELECT COUNT(*) FROM events WHERE sequence > ? AND event_type LIKE ?",
        (sequence, "ci_window.post_merge_ab%"),
    ).fetchone()[0]
    assert ab_writes == 0
    request_resume(database, events=events, actor="operator", reason="on")
    complete_resume(database, events=events)
    resumed = await harness.pass_()
    assert resumed.post_merge_ab.held is None
    assert resumed.post_merge_ab.started == merge_sha
    harness.runner.join(60)
    await harness.pass_()


@pytest.mark.asyncio
async def test_no_run_starts_under_a_host_pressure_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hermes_orchestrator import resources

    harness = _harness(tmp_path)
    monkeypatch.setattr(resources, "live_os_memory_pressure", lambda: "critical")
    merge_sha = harness.merge(0)
    held = await harness.pass_()
    assert held.post_merge_ab.held == HELD_HOST_PRESSURE
    assert harness.events(STARTED) == []
    monkeypatch.setattr(resources, "live_os_memory_pressure", lambda: None)
    started = await harness.pass_()
    assert started.post_merge_ab.started == merge_sha
    harness.runner.join(60)
    await harness.pass_()


@pytest.mark.asyncio
async def test_a_running_run_is_still_recorded_while_wound_down(
    tmp_path: Path,
) -> None:
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.system_winddown import request_wind_down

    harness = _harness(tmp_path)
    harness.mode(capture="gate", diff="regress")
    a = harness.merge(0)
    assert (await harness.pass_()).post_merge_ab.started == a
    request_wind_down(
        harness.acceptance.database,
        events=EventStore(harness.acceptance.database),
        actor="operator",
        reason="off",
    )
    b = harness.merge(1)
    (harness.root / "release").write_text("go")
    harness.runner.join(60)
    report = await harness.pass_()
    # The result is recorded and routed; only b's START waits.
    assert report.post_merge_ab.recorded == ((a, "regressed"),)
    assert harness.state(a) == "failed"
    assert report.post_merge_ab.held == HELD_PAUSED
    assert [p["merge_sha"] for p in harness.events(STARTED)] == [a]
    assert b not in {p["merge_sha"] for p in harness.events(STARTED)}


@pytest.mark.asyncio
async def test_a_spawned_run_is_a_live_process_lease(tmp_path: Path) -> None:
    """Packet 5: the wrapper is registered as a ``post_merge_ab`` lease
    with its exact pid/pgid, bound to the run by a journalled event;
    its natural exit ends the lease."""

    import os

    harness = _harness(tmp_path)
    harness.mode(capture="gate")
    merge_sha = harness.merge(0)
    await harness.pass_()
    [started] = harness.events(STARTED)
    [lease] = _leases(harness)
    [spawned] = harness.events(SPAWNED)
    assert lease["state"] == "active"
    assert lease["worker_id"] == started["run_id"]
    assert lease["project_key"] == "demo"
    assert lease["pgid"] == lease["pid"]
    assert os.getpgid(int(lease["pid"])) == int(lease["pid"])
    assert lease["cwd"] == str(harness.root / "checkout")
    assert spawned["lease_id"] == lease["lease_id"]
    assert spawned["pid"] == lease["pid"]
    assert spawned["run_id"] == started["run_id"]
    snapshot = harness.runner._processes.snapshot(lease["lease_id"])
    assert snapshot.alive and snapshot.identity_valid
    (harness.root / "release").write_text("go")
    harness.runner.join(60)
    report = await harness.pass_()
    assert report.post_merge_ab.recorded == ((merge_sha, "passed"),)
    [ended] = _leases(harness)
    assert (ended["state"], ended["stop_reason"]) == ("stopped", "exited")
    assert ended["last_signal"] is None


@pytest.mark.asyncio
async def test_the_deadline_stops_the_tree_through_the_registry(
    tmp_path: Path,
) -> None:
    """Packet 5: past the lease the SAME runner stops the wrapper's
    group through ``request_stop`` (the capture command is in it), the
    lease ends ``stopped``, and only then is the run recorded lost."""

    import time

    harness = _harness(tmp_path)
    harness.mode(capture="sleep")
    merge_sha = harness.merge(0)
    await harness.pass_()
    capture_pid = _wait_pid(harness.root / "capture.pid")
    [lease] = _leases(harness)
    harness.clock.at += timedelta(seconds=30 + 121)
    report = await harness.pass_()
    assert report.post_merge_ab.recorded == ((merge_sha, "errored"),)
    [finished] = harness.events(FINISHED)
    assert finished["reason"].startswith("runner lost")
    [stopped] = _leases(harness)
    assert stopped["lease_id"] == lease["lease_id"]
    assert stopped["state"] == "stopped"
    assert stopped["stop_reason"] in ("terminated", "killed")
    assert stopped["stop_checkpoint_id"] == (
        f"post_merge_ab.deadline:{stopped['worker_id']}"
    )
    end = time.monotonic() + 10
    while not (_gone(capture_pid) and _gone(int(lease["pid"]))):
        assert time.monotonic() < end
        time.sleep(0.05)
    assert harness.runner._processes.active() == ()


@pytest.mark.asyncio
async def test_a_failed_lease_binding_leaves_no_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Packet 6 M1: ``Popen`` succeeded but the lease could not be
    bound. The exact new group is stopped BEFORE the run is recorded
    errored, so the slot is free with nothing left running."""

    import time

    harness = _harness(tmp_path)
    harness.mode(capture="sleep")
    spawned: list[int] = []

    def refuse(connection: Any, request: Any) -> Any:
        spawned.append(request.pid)
        # Let the wrapper reach its capture command first.
        _wait_pid(harness.root / "capture.pid")
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(harness.runner._processes, "register_on", refuse)
    merge_sha = harness.merge(0)
    report = await harness.pass_()
    assert report.post_merge_ab.started is None
    [finished] = harness.events(FINISHED)
    assert finished["merge_sha"] == merge_sha
    assert finished["reason"] == "runner could not be registered: RuntimeError"
    [wrapper_pid] = spawned
    capture_pid = int((harness.root / "capture.pid").read_text())
    end = time.monotonic() + 10
    while not (_gone(wrapper_pid) and _gone(capture_pid)):
        assert time.monotonic() < end
        time.sleep(0.05)
    assert harness.runner._running(None) == []
    assert _leases(harness) == []
    assert harness.events(SPAWNED) == []


@pytest.mark.asyncio
async def test_two_projects_on_one_branch_never_share_a_merge_run(
    tmp_path: Path,
) -> None:
    """Packet 6 M2: two projects on the same repo/branch recording the
    same merge shas keep separate baselines and separate retry grants."""

    harness = _harness(tmp_path, others=("other",), max_attempts=1)
    a = harness.merge(0)
    await _run_once(harness, "demo")
    # other records the SAME merge shas on the same repo/branch.
    b, c = harness.commits[1], harness.commits[2]
    for index in (0, 1, 2):
        harness.merge(index, project_key="other")
    report = await _run_once(harness, "other")
    assert report.post_merge_ab.recorded == ((c, "passed"),)
    [_, other_started] = harness.events(STARTED)
    assert other_started["project_key"] == "other"
    # demo's run of a is not other's: a is covered, not other's baseline.
    assert other_started["covers"] == [b, a]
    assert other_started["baseline"] is None
    # Retry grants on one sha by both projects are distinct events.
    harness.mode(diff="garbage")
    d = harness.merge(3)
    harness.merge(3, project_key="other")
    await _run_once(harness, "demo")
    await _run_once(harness, "other")
    assert harness.runner.grant_retry("demo", d)["granted"] is True
    assert harness.runner.grant_retry("other", d)["granted"] is True
    assert sorted(g["project_key"] for g in harness.events(RETRY_GRANTED)) == [
        "demo",
        "other",
    ]


class _FreshRegistry:
    """A restarted daemon's registry view: nothing owned, so every live
    lease is a ``find_orphans`` result; ``rewrite`` alters what it sees."""

    def __init__(self, harness: Harness, rewrite: Any = None) -> None:
        from hermes_orchestrator.events import EventStore
        from hermes_orchestrator.processes import ProcessRegistry

        database = harness.acceptance.database
        self._registry = ProcessRegistry(database, EventStore(database))
        self._rewrite = rewrite

    def expire_dead(self) -> list[str]:
        return []

    def find_orphans(self) -> list[Any]:
        orphans = self._registry.find_orphans()
        if self._rewrite is None:
            return orphans
        return [self._rewrite(lease) for lease in orphans]


def _restart_findings(harness: Harness, rewrite: Any = None) -> list[Any]:
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.reconcile import Reconciler

    database = harness.acceptance.database
    findings: list[Any] = []
    Reconciler(
        database, EventStore(database), processes=_FreshRegistry(harness, rewrite)
    )._stage_process_leases(findings)
    return findings


@pytest.mark.asyncio
async def test_a_restart_mid_run_keeps_startup_admission_open(
    tmp_path: Path,
) -> None:
    """Critic finding 1: the live wrapper survives a daemon restart by
    design. The restarted daemon's startup reconciliation sees it as an
    orphan, but its exact binding (spawned event naming this lease and
    project, run started and not finished) excuses it: no blocking
    finding closes admission."""

    harness = _harness(tmp_path)
    harness.mode(capture="gate")
    harness.merge(0)
    await harness.pass_()
    try:
        [lease] = _leases(harness)
        assert lease["state"] == "active"
        findings = _restart_findings(harness)
        assert [f for f in findings if f.severity == "blocking"] == []
        [expected] = [f for f in findings if f.kind == "expected_post_merge_ab_lease"]
        assert expected.aggregate_id == lease["lease_id"]
        assert expected.severity == "info"
    finally:
        (harness.root / "release").write_text("go")
        harness.runner.join(60)


@pytest.mark.asyncio
async def test_an_unbound_or_finished_ab_lease_still_blocks_startup(
    tmp_path: Path,
) -> None:
    """Only the exact binding excuses: a lease whose binding names
    another project or lease, a ``stopping`` lease (a deadline stop that
    never proved exit), or one whose run already has its result, stays a
    blocking ``orphan_process``."""

    import dataclasses

    from hermes_orchestrator.events import EventInput, EventStore

    harness = _harness(tmp_path)
    harness.mode(capture="gate")
    merge_sha = harness.merge(0)
    await harness.pass_()
    try:
        [lease] = _leases(harness)

        def blocking(findings: list[Any]) -> list[str]:
            return [
                f"{f.kind}:{f.aggregate_id}"
                for f in findings
                if f.severity == "blocking"
            ]

        orphan = [f"orphan_process:{lease['lease_id']}"]
        for rewrite in (
            lambda found: dataclasses.replace(found, project_key="other"),
            lambda found: dataclasses.replace(found, lease_id="lease-other"),
            lambda found: dataclasses.replace(found, worker_id="run-other"),
            lambda found: dataclasses.replace(found, state="stopping"),
        ):
            findings = _restart_findings(harness, rewrite)
            assert len(blocking(findings)) == 1
            assert blocking(findings)[0].startswith("orphan_process:")
        # The run's result is recorded while the wrapper still lives.
        [started] = harness.events(STARTED)
        database = harness.acceptance.database
        with database.transaction() as connection:
            EventStore(database).append(
                connection,
                EventInput(
                    event_type=FINISHED,
                    aggregate_type="ci_merge_ledger",
                    aggregate_id=merge_sha,
                    event_id=f"event:post_merge_ab.finished:{started['run_id']}",
                    payload={"run_id": started["run_id"], "outcome": "errored"},
                ),
            )
        assert blocking(_restart_findings(harness)) == orphan
    finally:
        (harness.root / "release").write_text("go")
        harness.runner.join(60)


_TIMEOUT_CHILD = """
import os, sys, time
from pathlib import Path
from hermes_orchestrator.post_merge_ab import _Deadline, _run
run_dir = Path(sys.argv[1])
try:
    _run(["sh", "-c", "(sleep 317 &) ; sleep 318"], cwd=str(run_dir),
         deadline=time.monotonic() + 1.5, run_dir=run_dir, stdout=None,
         env=os.environ)
except _Deadline:
    print("deadline")
"""


def test_an_in_child_timeout_kills_reparented_group_members(tmp_path: Path) -> None:
    """Critic finding 2: ``(sleep 317 &)`` is reparented away from the
    command's tree but stays in the wrapper's process group; the child's
    own timeout kills it too, sparing only the wrapper. The wrapper is
    its own session leader here, as the real runner spawns it."""

    import os
    import signal
    import time

    import psutil

    def stray(group: int) -> list[psutil.Process]:
        found = []
        for process in psutil.process_iter(["cmdline"]):
            with contextlib.suppress(psutil.Error, ProcessLookupError):
                if (
                    process.info["cmdline"] == ["sleep", "317"]
                    and os.getpgid(process.pid) == group
                    and process.status() != psutil.STATUS_ZOMBIE
                ):
                    found.append(process)
        return found

    child = subprocess.Popen(
        [sys.executable, "-c", _TIMEOUT_CHILD, str(tmp_path)],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, _ = child.communicate(timeout=30)
        assert out.strip() == "deadline"
        end = time.monotonic() + 5
        while stray(child.pid) and time.monotonic() < end:
            time.sleep(0.05)
        assert stray(child.pid) == []
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(child.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=5)
