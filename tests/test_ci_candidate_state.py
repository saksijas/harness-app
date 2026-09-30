"""INFRA-620 slice 1: the per-candidate CI state and ``ci.ignore_checks``.

Every scenario drives the real entry points: the lifecycle through the
``Acceptance`` merge flow (``ReviewService.complete_review``), CI through
the daemon's CI settlement tick (``CiSettlementTick.tick_project`` ->
``CiWindow.reconcile_at_intake``) with the real GitHub check adapters
parsing GitHub REST ``check_runs[]`` payloads from a scripted transport
(no network), and the state through the real ``explain issue --json``
and ``board --json`` CLI.

``ci.ignore_checks`` is the existing per-project
``ci_non_blocking_workflows`` list (INFRA-509/550): shown, never waited
on. INFRA-620 extends it to the merge-sha ``github_actions`` authority
and makes the ignored checks visible in the recorded reason.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.ci_settlement import CiSettlementTick
from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.cli import main as cli_main
from hermes_orchestrator.github import (
    GitHubActionsClient,
    GitHubActionsStatusAdapter,
    GitHubResponse,
)
from hermes_orchestrator.operator_decisions import (
    DecisionOption,
    DecisionRequest,
    OperatorDecisions,
)
from tests.integration.test_codex_merge_acceptance import (
    NOW,
    PROJECTS,
    REPOSITORY,
    Acceptance,
    merge_sha_for,
)
from tests.test_ci_settlement import FakeCiRepairPort, FakeDeliveryPort
from tests.test_ci_window_pull_request_checks import (
    AUTO_APPROVE_PREVIEWS,
    DESTROY_PREVIEWS,
    MISSION_CONTROL,
    ScriptedGitHub,
    _compare,
    _compare_path,
    _run,
    _runs_path,
    _wire,
)
from tests.test_reviews import _assign, _register_lease

ISSUE = "ACC-6201"
HEAD = "620a01".ljust(40, "1")
PR = 16201
REPAIR_ISSUE = "ACC-6202"
REPAIR_HEAD = "620b02".ljust(40, "2")
REPAIR_PR = 16202


def _configure(tmp_path: Path, authorities: str) -> Path:
    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    (config / "projects.yaml").write_text(
        "projects:\n  demo:\n    linear_team: ENG\n    repo_path: "
        + str(tmp_path)
        + "\n    integration_branch: main\n    github_repo: "
        + REPOSITORY
        + f"\n    ci_authorities: [{authorities}]\n"
        "    ci_non_blocking_workflows:\n"
        f'      - "{MISSION_CONTROL}"\n'
        f'      - "{DESTROY_PREVIEWS}"\n'
        f'      - "{AUTO_APPROVE_PREVIEWS}"\n',
        encoding="utf-8",
    )
    return tmp_path / "state"


def _cli_json(tmp_path: Path, capsys: pytest.CaptureFixture[str], *args: str) -> Any:
    capsys.readouterr()
    code = cli_main(
        ["--repo-root", str(tmp_path), "--state-dir", str(tmp_path / "state"), *args]
    )
    assert code == 0
    return json.loads(capsys.readouterr().out)


def _ci_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], issue_id: str = ISSUE
) -> dict[str, Any] | None:
    return _cli_json(tmp_path, capsys, "explain", "issue", issue_id, "--json")[
        "ci_state"
    ]


def _board_ci_states(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> dict[str, str | None]:
    board = _cli_json(tmp_path, capsys, "board", "--project", "demo", "--json")[0]
    return {
        row["issue_id"]: row["ci_state"]
        for rows in board["sections"].values()
        for row in rows
    }


def _checks(head_sha: str, **results: tuple[str, str | None]) -> GitHubResponse:
    """A GitHub REST ``check_runs[]`` page for ``head_sha``: each keyword
    is one check run named ``name`` with ``(status, conclusion)``."""

    runs = [
        _run(
            int(head_sha[:4], 16) * 10 + index,
            name,
            head_sha,
            conclusion,
            status=status,
            suite=9100 + index,
        )
        for index, (name, (status, conclusion)) in enumerate(results.items())
    ]
    return GitHubResponse(200, {"total_count": len(runs), "check_runs": runs})


def _pr_checks(head_sha: str, *, required: tuple[str, str | None]) -> GitHubResponse:
    """The required ``Checks`` job plus the three non-blocking previews:
    one failed, one still running, one green."""

    return _checks(
        head_sha,
        **{
            "Checks": required,
            DESTROY_PREVIEWS: ("completed", "failure"),
            AUTO_APPROVE_PREVIEWS: ("in_progress", None),
            MISSION_CONTROL: ("completed", "success"),
        },
    )


def _green_branch(harness: Acceptance, merge_sha: str) -> None:
    harness.ci.results[merge_sha] = CiCheck(
        outcome="success", reason="all workflows succeeded"
    )


def _ledger(harness: Acceptance, merge_sha: str) -> tuple[str, str | None]:
    row = harness.database.execute(
        "SELECT state, reason FROM ci_merge_ledger WHERE merge_sha = ?",
        (merge_sha,),
    ).fetchone()
    return str(row["state"]), row["reason"]


def _snapshot(harness: Acceptance) -> tuple[int, list[tuple[Any, ...]]]:
    events = harness.database.scalar("SELECT COUNT(*) FROM events")
    rows = harness.database.execute(
        "SELECT * FROM ci_merge_ledger ORDER BY rowid"
    ).fetchall()
    return int(events), [tuple(row) for row in rows]


@pytest.fixture
def harness(tmp_path: Path) -> Any:
    _configure(tmp_path, "circleci, github_pull_request")
    acceptance = Acceptance(tmp_path / "state")
    try:
        yield acceptance
    finally:
        acceptance.close()


async def _to_ci_watching(
    harness: Acceptance, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> str:
    """working -> pr_open -> ci_watching for ``ISSUE``; returns its merge."""

    _assign(harness, issue_id=ISSUE)
    _register_lease(harness, issue_id=ISSUE, submitted_candidate_sha=None)
    state = _ci_state(tmp_path, capsys)
    assert state is not None and state["state"] == "working"

    with harness.database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET submitted_candidate_sha = ? WHERE issue_id = ?",
            (HEAD, ISSUE),
        )
    harness.publish(ISSUE, HEAD, pr_number=PR, branch=f"feature/{ISSUE.lower()}")
    state = _ci_state(tmp_path, capsys)
    assert state == {
        "state": "pr_open",
        "detail": "pull request open; its CI is read once merged",
        "pr_number": PR,
        "merge_sha": None,
    }

    outcome = await harness.submit(ISSUE, sha=HEAD, pr_number=PR)
    assert outcome.state == "merged"
    merge_sha = str(outcome.merge_sha)
    assert merge_sha == merge_sha_for(HEAD)
    _green_branch(harness, merge_sha)
    state = _ci_state(tmp_path, capsys)
    assert state is not None
    assert state["state"] == "ci_watching"
    assert state["merge_sha"] == merge_sha
    return merge_sha


@pytest.mark.asyncio
async def test_lifecycle_to_done_waits_only_on_counted_checks_and_shows_ignored(
    harness: Acceptance, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Normal success and replay: a pending required check keeps the
    candidate ``ci_watching``; once it passes the merge settles ``done``
    although one ignored check failed and one is still running, and the
    recorded reason names both. A replayed tick writes nothing."""

    github = ScriptedGitHub()
    tick, repairs = _wire(harness, github)
    merge_sha = await _to_ci_watching(harness, tmp_path, capsys)

    github.responses[_runs_path(HEAD)] = _pr_checks(
        HEAD, required=("in_progress", None)
    )
    await tick.tick_project("demo")
    assert _ledger(harness, merge_sha)[0] == "unresolved"
    assert _ci_state(tmp_path, capsys)["state"] == "ci_watching"  # type: ignore[index]

    github.responses[_runs_path(HEAD)] = _pr_checks(
        HEAD, required=("completed", "success")
    )
    report = await tick.tick_project("demo")
    assert merge_sha in report.resolved
    state, reason = _ledger(harness, merge_sha)
    assert state == "resolved"
    assert reason is not None
    assert (
        f"(non-blocking, not waited on: {DESTROY_PREVIEWS} failure, "
        f"{AUTO_APPROVE_PREVIEWS} in_progress)"
    ) in reason
    # A green ignored check is not noise in the reason.
    assert MISSION_CONTROL not in reason
    assert repairs.register_calls == []

    ci_state = _ci_state(tmp_path, capsys)
    assert ci_state is not None
    assert ci_state["state"] == "done"
    assert DESTROY_PREVIEWS in ci_state["detail"]

    # Replay: nothing new is read into the ledger, and the state holds.
    before = _snapshot(harness)
    replay = await tick.tick_project("demo")
    assert replay.resolved == ()
    assert _snapshot(harness) == before
    assert _ci_state(tmp_path, capsys) == ci_state


@pytest.mark.asyncio
async def test_red_checks_move_to_ci_fixing_and_a_green_successor_to_done(
    harness: Acceptance, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Follow-on transition: a failing required check makes the candidate
    ``ci_fixing`` naming the job (an ignored failure never does); a later
    merge that passes the same check closes the red run, and the first
    candidate reaches ``done``."""

    github = ScriptedGitHub()
    tick, repairs = _wire(harness, github)
    merge_sha = await _to_ci_watching(harness, tmp_path, capsys)

    github.responses[_runs_path(HEAD)] = _pr_checks(
        HEAD, required=("completed", "failure")
    )
    report = await tick.tick_project("demo")
    assert report.failed == (merge_sha,)
    assert repairs.register_calls == [("demo", merge_sha)]
    ci_state = _ci_state(tmp_path, capsys)
    assert ci_state is not None
    assert ci_state["state"] == "ci_fixing"
    assert ci_state["detail"] == (f"integration CI red since {merge_sha[:12]} (Checks)")
    assert _board_ci_states(tmp_path, capsys)[ISSUE] == "ci_fixing"

    # The repair lands as another candidate whose head contains the red
    # merge and passes ``Checks``.
    _assign(harness, issue_id=REPAIR_ISSUE)
    _register_lease(harness, issue_id=REPAIR_ISSUE, submitted_candidate_sha=REPAIR_HEAD)
    github.responses[_runs_path(REPAIR_HEAD)] = _pr_checks(
        REPAIR_HEAD, required=("completed", "success")
    )
    github.responses[_compare_path(merge_sha, REPAIR_HEAD)] = _compare("ahead")
    outcome = await harness.submit(REPAIR_ISSUE, sha=REPAIR_HEAD, pr_number=REPAIR_PR)
    repair_merge = str(outcome.merge_sha)
    _green_branch(harness, repair_merge)
    await tick.tick_project("demo")

    assert _ledger(harness, merge_sha)[0] == "corrected"
    assert _ledger(harness, repair_merge)[0] == "resolved"
    first = _ci_state(tmp_path, capsys)
    assert first is not None and first["state"] == "done"
    repair = _ci_state(tmp_path, capsys, REPAIR_ISSUE)
    assert repair is not None and repair["state"] == "done"


def test_an_open_operator_decision_is_needs_input_until_answered(
    harness: Acceptance, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A gating operator decision on a live candidate outranks every CI
    state; answering it returns the candidate to where it was."""

    _assign(harness, issue_id=ISSUE)
    _register_lease(harness, issue_id=ISSUE, submitted_candidate_sha=HEAD)
    harness.publish(ISSUE, HEAD, pr_number=PR, branch=f"feature/{ISSUE.lower()}")
    assert _ci_state(tmp_path, capsys)["state"] == "pr_open"  # type: ignore[index]

    decisions = OperatorDecisions(harness.database, now=lambda: NOW)
    decision, _created = decisions.raise_request(
        DecisionRequest(
            issue_id=ISSUE,
            project_key="demo",
            cell_id="cell-demo",
            session_id="session-demo",
            requesting_role="builder",
            question="Approve the preview reset?",
            authority_reason="external write",
            facts=("preview hold waiting",),
            options=(DecisionOption("approve", "resets the preview DB"),),
            recommendation="approve",
            delay_impact="preview stays held",
            paused_scope="this issue",
        )
    )
    state = _ci_state(tmp_path, capsys)
    assert state is not None
    assert state["state"] == "needs_input"
    assert decision.decision_id[:12] in state["detail"]

    decisions.resolve(
        decision.decision_id,
        status="approved",
        answer="approve",
        source_message="operator: approve",
    )
    state = _ci_state(tmp_path, capsys)
    assert state is not None and state["state"] == "pr_open"


@pytest.mark.asyncio
async def test_merge_sha_github_actions_authority_ignores_declared_checks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """INFRA-620 extension: the ``github_actions`` authority (the merge
    sha's own check runs) honours ``ci_non_blocking_workflows``: a failed
    and a queued ignored check neither fail nor hold the merge."""

    _configure(tmp_path, "circleci, github_actions")
    harness = Acceptance(tmp_path / "state")
    try:
        github = ScriptedGitHub()
        authorities = ("circleci", "github_actions")
        harness.window._github_status = GitHubActionsStatusAdapter(
            GitHubActionsClient(transport=github),
            non_blocking_checks=lambda repository: (
                frozenset({DESTROY_PREVIEWS, AUTO_APPROVE_PREVIEWS})
                if repository == REPOSITORY
                else frozenset()
            ),
        )
        harness.window._ci_policy = lambda _project_key: authorities
        harness.service.ci_policy = lambda _project_key: authorities
        tick = CiSettlementTick(
            projects=PROJECTS,
            window=harness.window,
            reviews=harness.service,
            repairs=FakeCiRepairPort(),
            delivery=FakeDeliveryPort(),
            ci_policy=lambda _project_key: authorities,
            now=lambda: NOW,
        )
        _assign(harness, issue_id=ISSUE)
        _register_lease(harness, issue_id=ISSUE, submitted_candidate_sha=HEAD)
        outcome = await harness.submit(ISSUE, sha=HEAD, pr_number=PR)
        merge_sha = str(outcome.merge_sha)
        _green_branch(harness, merge_sha)
        github.responses[_runs_path(merge_sha)] = _checks(
            merge_sha,
            **{
                "test": ("completed", "success"),
                DESTROY_PREVIEWS: ("completed", "failure"),
                AUTO_APPROVE_PREVIEWS: ("queued", None),
            },
        )
        await tick.tick_project("demo")

        state, reason = _ledger(harness, merge_sha)
        assert state == "resolved"
        assert reason is not None
        assert "all check runs succeeded (non-blocking, not waited on: " in reason
        ci_state = _ci_state(tmp_path, capsys)
        assert ci_state is not None and ci_state["state"] == "done"
    finally:
        harness.close()


def test_build_merge_flow_wires_ignored_checks_into_github_actions(
    tmp_path: Path,
) -> None:
    """The production composition hands the ``github_actions`` adapter
    every declaring project's names on the repository, merged."""

    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.db import Database
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.merge_flow import DeferredCollaborator, build_merge_flow
    from hermes_orchestrator.queue import QueueService
    from tests.test_merge_flow import _NullLinear

    class _Keychain:
        def read(self, service: str, account: str) -> str:
            return "fake-token"

    config = tmp_path / "config"
    config.mkdir()
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts/codex-merger.md").write_text("# merger\n", encoding="utf-8")
    base = (
        "    linear_team: engineering\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        f"    github_repo: {REPOSITORY}\n"
        "    ci: circleci\n"
    )
    (config / "projects.yaml").write_text(
        "projects:\n"
        f"  demo:\n{base}"
        "    ci_authorities: [circleci, github_actions]\n"
        "    ci_non_blocking_workflows:\n"
        f'      - "{DESTROY_PREVIEWS}"\n'
        f"  sibling:\n{base}"
        "    ci_authorities: [circleci, github_actions]\n"
        "    ci_non_blocking_workflows:\n"
        f'      - "{AUTO_APPROVE_PREVIEWS}"\n'
        f"  unrelated:\n{base}"
        "    ci_non_blocking_workflows:\n"
        '      - "test"\n',
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    settings = load_settings(tmp_path, tmp_path / "state")
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(settings.state_dir / "state.db")
    try:
        events = EventStore(database)
        flow = build_merge_flow(
            settings,
            database=database,
            events=events,
            queue=QueueService(database, events, settings.projects),
            linear=_NullLinear(),
            keychain=_Keychain(),
            base_env={},
        )
        port = flow.window._github_status
        assert isinstance(port, DeferredCollaborator)
        adapter = port._resolve()
        assert isinstance(adapter, GitHubActionsStatusAdapter)
        assert adapter._non_blocking_checks(REPOSITORY) == frozenset(
            {DESTROY_PREVIEWS, AUTO_APPROVE_PREVIEWS}
        )
        assert adapter._non_blocking_checks("owner/other") == frozenset()
    finally:
        database.close()
